"""Tests for docktarr.saga_collections (movies-only v1).

Covered:
- saga discovery parsing (owned/missing split, title cleaning)
- threshold filtering
- grab-cap enforcement + deferred-list reporting (no silent truncation)
- monitor-only mode suppresses searches; full-auto fires them
- idempotent upsert (calling materialize twice doesn't duplicate)
- backfill-flag persistence across StateStore save/load
- graceful skip when a provider/server is unreachable (no crash)
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from docktarr.arrclient import ArrClient
from docktarr.config import ArrAppConfig
from docktarr.saga_collections import (
    SagaCollectionsConfig,
    SagaContext,
    backfill_acquisition,
    discover_sagas,
    is_backfill_done,
    mark_backfill_done,
    materialize,
    qualifying_sagas,
    run,
)
from docktarr.state import StateStore


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


def _collection(tmdb_id, title, owned, missing, *, monitored=False, col_id=1):
    movies = []
    for m in owned:
        movies.append(
            {
                "tmdbId": m[0],
                "title": m[1],
                "imdbId": m[2] if len(m) > 2 else None,
                "id": m[3] if len(m) > 3 else None,
                "movieFileId": 999,  # owned
                "releaseDate": m[4] if len(m) > 4 else None,
            }
        )
    for m in missing:
        movies.append(
            {
                "tmdbId": m[0],
                "title": m[1],
                "imdbId": m[2] if len(m) > 2 else None,
                "id": m[3] if len(m) > 3 else None,
                "movieFileId": 0,  # missing
                "releaseDate": m[4] if len(m) > 4 else None,
            }
        )
    return {
        "id": col_id,
        "tmdbId": tmdb_id,
        "title": title,
        "monitored": monitored,
        "movies": movies,
    }


class FakeRadarr:
    """Stands in for ArrClient with the saga-relevant surface."""

    def __init__(self, collections, *, fail_search=False):
        self._collections = collections
        self.updated: list[dict] = []
        self.searched: list[list[int]] = []
        self._fail_search = fail_search

    async def list_collections(self):
        return self._collections

    async def update_collection(self, payload):
        self.updated.append(payload)
        return payload

    async def movies_search(self, ids):
        if self._fail_search:
            raise httpx.ConnectError("radarr down")
        self.searched.append(list(ids))
        return {"id": 1}

    # quality-profile lookup hits radarr._client / radarr._url / _headers;
    # provide a stub client so _resolve_quality_profile_id no-ops cleanly.
    class _C:
        async def get(self, *a, **k):
            raise httpx.ConnectError("no profile endpoint in test")

    _client = _C()
    _url = "http://radarr"

    def _headers(self):
        return {}


class FakeProvider:
    """Records upserts; simulates idempotency via an in-memory store."""

    def __init__(self, name="fake", *, fail=False):
        self.name = name
        self._fail = fail
        self.calls: list[tuple[str, int]] = []
        self.store: dict[str, set] = {}
        self.closed = False

    async def find_item_by_ids(self, *, tmdb_id=None, imdb_id=None):
        return f"item-{tmdb_id}" if tmdb_id is not None else None

    async def upsert_collection(self, title, members):
        if self._fail:
            raise httpx.ConnectError(f"{self.name} unreachable")
        self.calls.append((title, len(members)))
        existing = self.store.setdefault(title, set())
        ids = {m["tmdb_id"] for m in members}
        created = title not in self.store or not existing
        to_add = ids - existing
        existing |= ids
        return {
            "provider": self.name,
            "title": title,
            "created": created,
            "added": len(to_add),
            "matched": len(ids),
            "unmatched": [],
        }

    async def close(self):
        self.closed = True


class FakeNotifier:
    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    async def emit(self, event, payload):
        self.events.append((event, payload))


def _cfg(**overrides):
    base = dict(
        enabled=True,
        threshold=1,
        acquisition_mode="monitor-only",
        max_grabs_per_run=20,
    )
    base.update(overrides)
    return SagaCollectionsConfig(**base)


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_discover_parses_owned_and_missing_and_cleans_title():
    radarr = FakeRadarr(
        [
            _collection(
                295,
                "Pirates of the Caribbean Collection",
                owned=[(1, "Curse of the Black Pearl", "tt0325980", 11)],
                missing=[(2, "Dead Man's Chest", "tt0383574", 12)],
            )
        ]
    )
    sagas = await discover_sagas(radarr)
    assert len(sagas) == 1
    s = sagas[0]
    assert s.title == "Pirates of the Caribbean"  # " Collection" stripped
    assert s.tmdb_collection_id == 295
    assert s.owned_count == 1
    assert s.owned_movies[0].imdb_id == "tt0325980"
    assert s.owned_movies[0].radarr_movie_id == 11
    assert len(s.missing_movies) == 1
    assert s.missing_movies[0].title == "Dead Man's Chest"


@pytest.mark.asyncio
async def test_discover_raises_on_radarr_unreachable():
    class Dead:
        async def list_collections(self):
            raise httpx.ConnectError("radarr down")

    with pytest.raises(httpx.ConnectError):
        await discover_sagas(Dead())


def test_threshold_filtering():
    from docktarr.saga_collections import Movie, Saga

    s1 = Saga(1, "A", owned_movies=[Movie(1, "a")], missing_movies=[])
    s2 = Saga(2, "B", owned_movies=[], missing_movies=[Movie(2, "b")])
    s3 = Saga(3, "C", owned_movies=[Movie(3, "c"), Movie(4, "d")], missing_movies=[])

    assert {s.title for s in qualifying_sagas([s1, s2, s3], 1)} == {"A", "C"}
    assert {s.title for s in qualifying_sagas([s1, s2, s3], 2)} == {"C"}


# ---------------------------------------------------------------------------
# Acquisition — grab cap, deferral, mode
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_grab_cap_enforced_and_deferred_reported():
    missing = [(100 + i, f"Movie {i:02d}", None, 200 + i, f"20{i:02d}-01-01") for i in range(25)]
    radarr = FakeRadarr(
        [_collection(1, "Big Saga", owned=[(1, "Owned", None, 1)], missing=missing)]
    )
    sagas = await discover_sagas(radarr)
    cfg = _cfg(acquisition_mode="full-auto", max_grabs_per_run=20)

    res = await backfill_acquisition(sagas, cfg, radarr)

    assert res.grabs_queued == 20
    assert len(res.queued_titles) == 20
    assert len(res.deferred_titles) == 5  # 25 missing - cap 20
    # nothing silently dropped: queued + deferred == all missing
    assert res.grabs_queued + len(res.deferred_titles) == 25
    # full-auto fired a single capped MoviesSearch batch
    assert res.searched is True
    assert len(radarr.searched) == 1
    assert len(radarr.searched[0]) == 20


@pytest.mark.asyncio
async def test_monitor_only_mode_suppresses_search_but_still_monitors():
    radarr = FakeRadarr(
        [
            _collection(
                1,
                "Saga",
                owned=[(1, "Owned", None, 1)],
                missing=[(2, "Missing", None, 2)],
                monitored=False,
            )
        ]
    )
    sagas = await discover_sagas(radarr)
    cfg = _cfg(acquisition_mode="monitor-only")

    res = await backfill_acquisition(sagas, cfg, radarr)

    assert res.searched is False
    assert radarr.searched == []  # no search fired
    assert res.grabs_queued == 1  # still computed + reported
    assert len(radarr.updated) == 1  # collection still flipped to monitored
    assert radarr.updated[0]["monitored"] is True
    assert radarr.updated[0]["monitorMovies"] is True


@pytest.mark.asyncio
async def test_dedupe_missing_across_sagas():
    # Same tmdb missing id appears in two collections — must search once.
    radarr = FakeRadarr(
        [
            _collection(1, "A", owned=[(1, "o1", None, 1)], missing=[(9, "Shared", None, 90)], col_id=1),
            _collection(2, "B", owned=[(2, "o2", None, 2)], missing=[(9, "Shared", None, 90)], col_id=2),
        ]
    )
    sagas = await discover_sagas(radarr)
    cfg = _cfg(acquisition_mode="full-auto")
    res = await backfill_acquisition(sagas, cfg, radarr)
    assert res.grabs_queued == 1
    assert radarr.searched[0] == [90]


@pytest.mark.asyncio
async def test_acquisition_search_failure_is_recorded_not_raised():
    radarr = FakeRadarr(
        [_collection(1, "A", owned=[(1, "o", None, 1)], missing=[(2, "m", None, 2)])],
        fail_search=True,
    )
    sagas = await discover_sagas(radarr)
    res = await backfill_acquisition(sagas, _cfg(acquisition_mode="full-auto"), radarr)
    assert res.searched is False
    assert res.error is not None


# ---------------------------------------------------------------------------
# Materialization — idempotency + graceful skip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_materialize_idempotent_second_pass_adds_nothing():
    from docktarr.saga_collections import Movie, Saga

    sagas = [
        Saga(1, "Pirates", owned_movies=[Movie(1, "a"), Movie(2, "b")], missing_movies=[])
    ]
    prov = FakeProvider("plex")
    cfg = _cfg()

    first = await materialize(sagas, [prov], cfg)
    assert first.collections_touched == 1
    assert first.upserts[0]["created"] is True
    assert first.upserts[0]["added"] == 2

    second = await materialize(sagas, [prov], cfg)
    assert second.collections_touched == 1
    assert second.upserts[0]["added"] == 0  # already present — no duplication


@pytest.mark.asyncio
async def test_materialize_skips_unreachable_provider_without_crashing():
    from docktarr.saga_collections import Movie, Saga

    sagas = [Saga(1, "Saga", owned_movies=[Movie(1, "a")], missing_movies=[])]
    good = FakeProvider("jellyfin")
    bad = FakeProvider("plex", fail=True)

    res = await materialize(sagas, [bad, good], cfg=_cfg())

    assert "plex" in res.skipped_providers
    assert res.errors  # captured, not raised
    # the healthy provider still materialized
    assert any(u["provider"] == "jellyfin" for u in res.upserts)


@pytest.mark.asyncio
async def test_materialize_skips_sagas_with_no_owned_members():
    from docktarr.saga_collections import Movie, Saga

    sagas = [Saga(1, "Empty", owned_movies=[], missing_movies=[Movie(2, "x")])]
    prov = FakeProvider()
    # threshold default 1 — this saga doesn't qualify anyway, but guard the
    # empty-members path too.
    res = await materialize(sagas, [prov], _cfg(threshold=0))
    assert res.collections_touched == 0
    assert prov.calls == []


# ---------------------------------------------------------------------------
# Backfill-flag persistence
# ---------------------------------------------------------------------------


def test_backfill_flag_persists_across_save_load(tmp_path):
    path = tmp_path / "state.json"
    store = StateStore(path)
    store.load()
    assert is_backfill_done(store) is False

    mark_backfill_done(store)
    assert is_backfill_done(store) is True
    store.save()

    reloaded = StateStore(path)
    reloaded.load()
    assert is_backfill_done(reloaded) is True


def test_backfill_helpers_tolerate_none_state():
    assert is_backfill_done(None) is False
    mark_backfill_done(None)  # must not raise


# ---------------------------------------------------------------------------
# run() orchestration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_full_cycle_persists_backfill_and_notifies(tmp_path):
    radarr = FakeRadarr(
        [
            _collection(
                295,
                "Pirates of the Caribbean Collection",
                owned=[(1, "Black Pearl", "tt0325980", 11)],
                missing=[(2, "Dead Man's Chest", "tt0383574", 12)],
            )
        ]
    )
    prov = FakeProvider("plex")
    notifier = FakeNotifier()
    store = StateStore(tmp_path / "state.json")
    store.load()
    ctx = SagaContext(
        radarr=radarr,
        providers=[prov],
        cfg=_cfg(acquisition_mode="monitor-only"),
        notifier=notifier,
        state=store,
    )

    summary = await run(ctx)

    assert summary["sagas_discovered"] == 1
    assert summary["sagas_qualified"] == 1
    assert summary["collections_touched"] == 1
    assert summary["searched"] is False  # monitor-only
    assert is_backfill_done(store) is True  # persisted
    assert any(e[0] == "saga_collections.summary" for e in notifier.events)


@pytest.mark.asyncio
async def test_run_disabled_short_circuits():
    notifier = FakeNotifier()
    ctx = SagaContext(
        radarr=FakeRadarr([]),
        providers=[],
        cfg=_cfg(enabled=False),
        notifier=notifier,
        state=None,
    )
    summary = await run(ctx)
    assert summary["enabled"] is False
    assert summary["sagas_discovered"] == 0
    assert notifier.events == []


@pytest.mark.asyncio
async def test_run_handles_radarr_outage_gracefully():
    class Dead:
        async def list_collections(self):
            raise httpx.ConnectError("radarr down")

    notifier = FakeNotifier()
    ctx = SagaContext(
        radarr=Dead(),
        providers=[FakeProvider()],
        cfg=_cfg(),
        notifier=notifier,
        state=None,
    )
    summary = await run(ctx)  # must not raise
    assert summary["errors"]
    assert any(e[0] == "saga_collections.summary" for e in notifier.events)
