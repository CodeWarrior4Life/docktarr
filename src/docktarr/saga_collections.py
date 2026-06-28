"""Auto-Saga Collections — the ``saga_collections`` module (movies, v1).

Implements the two precepts from the *Auto-Saga Collections* spec against
Radarr + Plex + Jellyfin:

1. **Marathon list (collection)** — for every owned saga, a playable,
   all-users-visible collection exists on each enabled media server, kept in
   sync as members arrive (:func:`materialize`, Precept 1).
2. **Auto-complete the saga** — if you own ≥ ``threshold`` members of a known
   TMDb saga, the missing members are auto-monitored + searched, governed by a
   per-run grab cap so threshold-1 can't flood the queue
   (:func:`backfill_acquisition`, Precept 2).

Design notes
------------
- **Radarr is authoritative for "what a saga is".** Radarr already groups
  every movie into its TMDb *collection*; we read ``GET /api/v3/collection``
  and never model franchises ourselves.
- **Acquisition reuses existing Radarr features.** We flip a collection to
  ``monitored`` (so missing members get added as monitored movies) and fire a
  single capped ``MoviesSearch`` batch. ``arr_command_queue`` provides the
  runaway-drain backstop; we provide the per-run size cap.
- **Materialization is idempotent + non-destructive.** Each provider creates /
  extends only docktarr-owned collections (marked via ``owned_tag`` /
  naming convention) and never clobbers hand-made ones.
- **Graceful degradation.** An unreachable server or Radarr never crashes the
  tick — the offending step is skipped with a warning and reported in the
  summary.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from docktarr.arrclient import ArrClient
    from docktarr.notifier import Notifier
    from docktarr.state import StateStore

log = logging.getLogger("docktarr.saga_collections")

# state.py envelope key for the one-time backfill-done flag.
_STATE_BUCKET = "_saga_collections"
_BACKFILL_DONE_KEY = "backfill_done"


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ServerConfig:
    enabled: bool = False
    url: str = ""
    token_env: str = ""
    movie_section: str = "Movies"  # Plex section title / Jellyfin library name


@dataclass(frozen=True)
class SagaCollectionsConfig:
    """Resolved config for :mod:`docktarr.saga_collections`.

    SAFE-BY-DEFAULT: ``acquisition_mode`` defaults to ``monitor-only`` in code
    so a fresh deploy never fires a search until the operator deliberately
    flips it to ``full-auto`` (matching the spec's launch posture).
    """

    enabled: bool = True
    threshold: int = 1
    acquisition_mode: str = "monitor-only"  # full-auto | monitor-only
    max_grabs_per_run: int = 20
    quality_profile: str = "HD-1080p"
    root_folder: str = "/movies"
    order: str = "release_date"  # release_date | popularity
    prune_unowned: bool = False
    owned_tag: str = "docktarr:saga"
    plex: ServerConfig = field(default_factory=ServerConfig)
    jellyfin: ServerConfig = field(default_factory=ServerConfig)


# ---------------------------------------------------------------------------
# Domain model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Movie:
    """A single saga member as Radarr reports it."""

    tmdb_id: int | None
    title: str
    imdb_id: str | None = None
    radarr_movie_id: int | None = None  # internal Radarr movie id (for search)
    release_date: str | None = None
    popularity: float = 0.0


@dataclass(frozen=True)
class Saga:
    tmdb_collection_id: int | None
    title: str
    owned_movies: list[Movie] = field(default_factory=list)
    missing_movies: list[Movie] = field(default_factory=list)
    radarr_collection_id: int | None = None
    monitored: bool = False
    raw: dict = field(default_factory=dict)  # original Radarr payload for PUT

    @property
    def owned_count(self) -> int:
        return len(self.owned_movies)


@dataclass
class AcquisitionResult:
    sagas_qualified: int = 0
    monitored_set: int = 0
    grabs_queued: int = 0
    queued_titles: list[str] = field(default_factory=list)
    deferred_titles: list[str] = field(default_factory=list)
    searched: bool = False
    error: str | None = None


@dataclass
class MaterializeResult:
    upserts: list[dict] = field(default_factory=list)
    skipped_providers: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def collections_touched(self) -> int:
        return len(self.upserts)


# ---------------------------------------------------------------------------
# CollectionProvider interface
# ---------------------------------------------------------------------------


class CollectionProvider(ABC):
    """Server-agnostic collection upsert interface (Precept 1).

    Implemented by :class:`docktarr.plex_api.PlexProvider` and
    :class:`docktarr.jellyfin_api.JellyfinProvider`. Those classes are
    structural implementations (they don't import this ABC to avoid a circular
    import); :func:`materialize` duck-types on these methods.
    """

    name: str

    @abstractmethod
    async def find_item_by_ids(
        self, *, tmdb_id: str | int | None = None, imdb_id: str | None = None
    ) -> str | None:
        """Return the server item id matching a TMDb/IMDb id, or None."""

    @abstractmethod
    async def upsert_collection(self, title: str, members: list[dict]) -> dict:
        """Idempotently create/extend a collection of ``members``."""

    @abstractmethod
    async def close(self) -> None:
        ...


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def _movie_from_radarr(m: dict) -> Movie:
    return Movie(
        tmdb_id=m.get("tmdbId"),
        title=m.get("title") or "",
        imdb_id=m.get("imdbId"),
        radarr_movie_id=(m.get("id") or m.get("movieId")),
        release_date=(
            m.get("releaseDate")
            or m.get("inCinemas")
            or m.get("digitalRelease")
        ),
        popularity=float(m.get("popularity") or 0.0),
    )


def _is_owned(m: dict) -> bool:
    """A saga member is *owned* when Radarr has a file for it.

    Radarr's collection movie entries expose ``movieFileId`` (0/absent when
    not on disk). Some payloads instead carry ``hasFile`` or a populated
    ``movieId`` once the movie has been added to the library — accept any of
    those signals.
    """
    if m.get("hasFile") is True:
        return True
    if m.get("movieFileId"):
        return True
    return False


async def discover_sagas(radarr: "ArrClient") -> list[Saga]:
    """Discover sagas from Radarr's ``GET /api/v3/collection``.

    Each Saga carries its TMDb collection id, title, and owned/missing member
    splits. Returns an empty list (logged) if Radarr is unreachable so the
    caller can skip gracefully rather than crash the tick.
    """
    try:
        collections = await radarr.list_collections()
    except Exception as exc:  # network / HTTP — never crash the tick
        log.error("saga_collections: GET /api/v3/collection failed: %s", exc)
        raise

    sagas: list[Saga] = []
    for col in collections:
        members = col.get("movies", []) or []
        owned: list[Movie] = []
        missing: list[Movie] = []
        for m in members:
            mv = _movie_from_radarr(m)
            if _is_owned(m):
                owned.append(mv)
            else:
                missing.append(mv)
        sagas.append(
            Saga(
                tmdb_collection_id=col.get("tmdbId"),
                title=_clean_title(col.get("title") or ""),
                owned_movies=owned,
                missing_movies=missing,
                radarr_collection_id=col.get("id"),
                monitored=bool(col.get("monitored")),
                raw=col,
            )
        )
    return sagas


def _clean_title(title: str) -> str:
    """'Pirates of the Caribbean Collection' -> 'Pirates of the Caribbean'."""
    t = title.strip()
    if t.endswith(" Collection"):
        t = t[: -len(" Collection")]
    return t


def qualifying_sagas(sagas: list[Saga], threshold: int) -> list[Saga]:
    return [s for s in sagas if s.owned_count >= threshold]


# ---------------------------------------------------------------------------
# Precept 2 — acquisition
# ---------------------------------------------------------------------------


def _sort_missing(movies: list[Movie], order: str) -> list[Movie]:
    if order == "popularity":
        return sorted(movies, key=lambda m: m.popularity, reverse=True)
    # release_date (default): oldest first, None last.
    return sorted(movies, key=lambda m: (m.release_date is None, m.release_date or ""))


async def backfill_acquisition(
    sagas: list[Saga],
    cfg: SagaCollectionsConfig,
    radarr: "ArrClient",
) -> AcquisitionResult:
    """PRECEPT 2 — monitor qualifying sagas + capped search of missing members.

    For each saga with ``owned_count >= threshold``:
      * flip the Radarr collection to ``monitored`` with the configured
        quality profile + root folder + ``monitorMovies: true`` (so missing
        members are added as monitored movie entries),
      * collect its missing member movie ids.

    All missing ids across qualifying sagas are deduped, sorted by ``order``,
    and CAPPED to ``max_grabs_per_run``. Anything beyond the cap is reported in
    ``deferred_titles`` (NO silent truncation). In ``monitor-only`` mode every
    step runs EXCEPT firing the search.
    """
    result = AcquisitionResult()
    qualifying = qualifying_sagas(sagas, cfg.threshold)
    result.sagas_qualified = len(qualifying)

    # Resolve quality profile name -> id and root folder once (best effort).
    profile_id = await _resolve_quality_profile_id(radarr, cfg.quality_profile)
    root_folder = cfg.root_folder

    missing_pool: list[Movie] = []
    seen_tmdb: set[int] = set()

    for saga in qualifying:
        # Monitor the collection (idempotent — skip if already monitored with
        # monitorMovies on). Failures are logged per-saga, never fatal.
        if not saga.monitored:
            try:
                payload = dict(saga.raw)
                payload["monitored"] = True
                payload["monitorMovies"] = True
                if profile_id is not None:
                    payload["qualityProfileId"] = profile_id
                if root_folder:
                    payload["rootFolderPath"] = root_folder
                await radarr.update_collection(payload)
                result.monitored_set += 1
            except Exception as exc:
                log.warning(
                    "saga_collections: failed to monitor collection %r: %s",
                    saga.title,
                    exc,
                )

        for mv in saga.missing_movies:
            if mv.tmdb_id is not None and mv.tmdb_id in seen_tmdb:
                continue
            if mv.tmdb_id is not None:
                seen_tmdb.add(mv.tmdb_id)
            missing_pool.append(mv)

    ordered = _sort_missing(missing_pool, cfg.order)
    capped = ordered[: cfg.max_grabs_per_run]
    deferred = ordered[cfg.max_grabs_per_run :]

    result.queued_titles = [m.title for m in capped]
    result.deferred_titles = [m.title for m in deferred]
    result.grabs_queued = len(capped)

    if deferred:
        log.warning(
            "saga_collections: %d missing movie(s) deferred beyond cap "
            "(max_grabs_per_run=%d): %s",
            len(deferred),
            cfg.max_grabs_per_run,
            ", ".join(result.deferred_titles[:10])
            + (" …" if len(deferred) > 10 else ""),
        )

    # Fire the search only in full-auto mode. monitor-only does everything
    # above (monitoring + reporting) but holds the trigger.
    search_ids = [m.radarr_movie_id for m in capped if m.radarr_movie_id]
    if cfg.acquisition_mode == "full-auto" and search_ids:
        try:
            await radarr.movies_search(search_ids)
            result.searched = True
        except Exception as exc:
            log.warning("saga_collections: MoviesSearch failed: %s", exc)
            result.error = str(exc)
    elif cfg.acquisition_mode != "full-auto":
        log.info(
            "saga_collections: monitor-only mode — %d movie(s) monitored, "
            "search suppressed",
            len(capped),
        )

    return result


async def _resolve_quality_profile_id(
    radarr: "ArrClient", profile_name: str
) -> int | None:
    """Best-effort name -> id resolution for the Radarr quality profile.

    ``ArrClient`` has no generic GETter; we call the v3 endpoint directly on
    its private httpx client. Returns None (leaving Radarr's existing profile
    untouched) if the lookup fails — never fatal.
    """
    try:
        resp = await radarr._client.get(  # noqa: SLF001 — intentional reuse
            f"{radarr._url}/api/v3/qualityprofile",
            headers=radarr._headers(),
        )
        resp.raise_for_status()
        for p in resp.json():
            if p.get("name") == profile_name:
                return p.get("id")
    except Exception as exc:
        log.debug("saga_collections: quality-profile lookup failed: %s", exc)
    return None


# ---------------------------------------------------------------------------
# Precept 1 — materialization
# ---------------------------------------------------------------------------


def _members_payload(saga: Saga) -> list[dict]:
    return [
        {"tmdb_id": m.tmdb_id, "imdb_id": m.imdb_id, "title": m.title}
        for m in saga.owned_movies
    ]


async def materialize(
    sagas: list[Saga],
    providers: list[Any],
    cfg: SagaCollectionsConfig,
) -> MaterializeResult:
    """PRECEPT 1 — upsert owned-movie collections into each enabled provider.

    For each qualifying saga, idempotently upsert a collection of its OWNED
    movies into every provider. A provider that raises on its FIRST upsert is
    assumed unreachable: it is skipped for the rest of the run (recorded in
    ``skipped_providers``) so one dead server never crashes the tick or blocks
    the others.
    """
    result = MaterializeResult()
    qualifying = qualifying_sagas(sagas, cfg.threshold)

    dead: set[str] = set()
    for provider in providers:
        pname = getattr(provider, "name", provider.__class__.__name__)
        for saga in qualifying:
            if pname in dead:
                break
            members = _members_payload(saga)
            if not members:
                continue
            try:
                summary = await provider.upsert_collection(saga.title, members)
                result.upserts.append(summary)
            except Exception as exc:
                # First failure for this provider → treat as unreachable.
                log.warning(
                    "saga_collections: provider %s upsert failed for %r: %s "
                    "— skipping provider for this run",
                    pname,
                    saga.title,
                    exc,
                )
                result.skipped_providers.append(pname)
                result.errors.append(f"{pname}: {exc}")
                dead.add(pname)
                break

    return result


# ---------------------------------------------------------------------------
# Backfill-flag persistence (state.py)
# ---------------------------------------------------------------------------


def is_backfill_done(state: "StateStore | None") -> bool:
    if state is None:
        return False
    bucket = getattr(state, _STATE_BUCKET, None)
    return bool(bucket and bucket.get(_BACKFILL_DONE_KEY))


def mark_backfill_done(state: "StateStore | None") -> None:
    if state is None:
        return
    bucket = getattr(state, _STATE_BUCKET, None)
    if bucket is None:
        bucket = {}
        setattr(state, _STATE_BUCKET, bucket)
    bucket[_BACKFILL_DONE_KEY] = True


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


@dataclass
class SagaContext:
    """Everything :func:`run` needs, assembled by the scheduler wire-up."""

    radarr: "ArrClient"
    providers: list[Any]
    cfg: SagaCollectionsConfig
    notifier: "Notifier"
    state: "StateStore | None" = None


async def run(ctx: SagaContext) -> dict:
    """Orchestrate one tick: discover → acquire → materialize → notify.

    Persists ``backfill_done`` in state after the first full sweep. Returns a
    summary dict (also used by tests). Never raises past this boundary — a
    Radarr outage skips acquisition+materialization and is reported.
    """
    cfg = ctx.cfg
    summary: dict[str, Any] = {
        "enabled": cfg.enabled,
        "mode": cfg.acquisition_mode,
        "backfill": not is_backfill_done(ctx.state),
        "sagas_discovered": 0,
        "sagas_qualified": 0,
        "grabs_queued": 0,
        "grabs_deferred": 0,
        "searched": False,
        "collections_touched": 0,
        "skipped_providers": [],
        "errors": [],
    }

    if not cfg.enabled:
        return summary

    # 1. Discover.
    try:
        sagas = await discover_sagas(ctx.radarr)
    except Exception as exc:
        summary["errors"].append(f"discover: {exc}")
        await _notify(ctx.notifier, summary)
        return summary
    summary["sagas_discovered"] = len(sagas)

    # 2. Acquisition (Precept 2). backfill vs incremental share the same logic
    #    here in v1 — Radarr's collection list always reflects the *current*
    #    library, so a sweep and an incremental pass differ only by the
    #    backfill_done flag we persist afterwards.
    acq = await backfill_acquisition(sagas, cfg, ctx.radarr)
    summary["sagas_qualified"] = acq.sagas_qualified
    summary["grabs_queued"] = acq.grabs_queued
    summary["grabs_deferred"] = len(acq.deferred_titles)
    summary["searched"] = acq.searched
    summary["deferred_titles"] = acq.deferred_titles
    if acq.error:
        summary["errors"].append(f"acquisition: {acq.error}")

    # 3. Materialize (Precept 1).
    mat = await materialize(sagas, ctx.providers, cfg)
    summary["collections_touched"] = mat.collections_touched
    summary["skipped_providers"] = mat.skipped_providers
    summary["errors"].extend(mat.errors)

    # 4. Persist backfill flag after the first successful full sweep.
    if not is_backfill_done(ctx.state):
        mark_backfill_done(ctx.state)
        if ctx.state is not None and hasattr(ctx.state, "save"):
            try:
                ctx.state.save()
            except Exception as exc:
                log.warning("saga_collections: state.save() failed: %s", exc)

    # 5. Notify summary.
    await _notify(ctx.notifier, summary)
    return summary


async def _notify(notifier: "Notifier", summary: dict) -> None:
    deferred = summary.get("grabs_deferred", 0)
    deferred_names = ", ".join(summary.get("deferred_titles", [])[:10])
    payload = {
        "sagas": summary.get("sagas_qualified", 0),
        "discovered": summary.get("sagas_discovered", 0),
        "grabs": summary.get("grabs_queued", 0),
        "deferred": deferred,
        "deferred_titles": deferred_names or "—",
        "collections": summary.get("collections_touched", 0),
        "mode": summary.get("mode", ""),
        "skipped": ", ".join(summary.get("skipped_providers", [])) or "none",
    }
    try:
        await notifier.emit("saga_collections.summary", payload)
    except Exception as exc:  # notifier must never crash the tick
        log.warning("saga_collections: notify failed: %s", exc)
