from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import httpx

log = logging.getLogger("docktarr.plex_api")


_ATTR_RE = re.compile(r'(\w+)="([^"]*)"')


@dataclass(frozen=True)
class PlexPreferences:
    token: str
    attrs: dict[str, str] = field(default_factory=dict)

    def get(self, key: str) -> str | None:
        return self.attrs.get(key)


def parse_preferences_xml(xml: str) -> PlexPreferences:
    """Parse Plex's Preferences.xml (flat attrs on <Preferences>). Tolerant to whitespace/newlines."""
    # Grab everything inside the first <Preferences ... /> or <Preferences ... >
    start = xml.find("<Preferences")
    if start < 0:
        raise ValueError("Preferences.xml missing <Preferences> tag")
    end = xml.find(">", start)
    if end < 0:
        raise ValueError("Preferences.xml malformed — no closing '>'")
    head = xml[start + len("<Preferences") : end]
    attrs = {m.group(1): m.group(2) for m in _ATTR_RE.finditer(head)}
    token = attrs.pop("PlexOnlineToken", "")
    return PlexPreferences(token=token, attrs=attrs)


class PlexClient:
    """Thin async Plex REST client. Base URL = http://host:32400."""

    def __init__(
        self, base_url: str, token: str, http: httpx.AsyncClient | None = None
    ):
        self._base = base_url.rstrip("/")
        self._token = token
        self._http = http or httpx.AsyncClient(timeout=30.0)

    async def library_sections(self) -> list[dict]:
        r = await self._http.get(
            f"{self._base}/library/sections", params={"X-Plex-Token": self._token}
        )
        r.raise_for_status()
        # Plex returns XML by default; expect caller to parse or request JSON via Accept header.
        return _parse_sections(r.text)

    async def refresh_section(self, section_id: int) -> int:
        r = await self._http.get(
            f"{self._base}/library/sections/{section_id}/refresh",
            params={"X-Plex-Token": self._token},
        )
        return r.status_code

    async def active_sessions(self) -> int:
        r = await self._http.get(
            f"{self._base}/status/sessions", params={"X-Plex-Token": self._token}
        )
        r.raise_for_status()
        m = re.search(r'size="(\d+)"', r.text)
        return int(m.group(1)) if m else 0

    async def set_preference(self, key: str, value: str) -> int:
        r = await self._http.put(
            f"{self._base}/:/prefs",
            params={key: value, "X-Plex-Token": self._token},
        )
        return r.status_code

    # --- Collection materialization (saga_collections, Precept 1) --------
    #
    # Plex's HTTP API speaks XML; we keep these helpers as thin wrappers that
    # return parsed dicts so the PlexProvider can stay declarative. All calls
    # request JSON via the Accept header where Plex honours it, but fall back
    # to XML parsing (Plex is inconsistent across endpoints/versions).

    def _params(self, **extra: str) -> dict[str, str]:
        return {"X-Plex-Token": self._token, **extra}

    async def movie_section_id(self, title: str) -> int | None:
        """Resolve a movie library section by its display title."""
        for sec in await self.library_sections():
            if sec.get("title") == title and sec.get("type") == "movie":
                key = sec.get("key")
                if key is not None:
                    return int(key)
        # Fall back to title-only match if type attr is absent in the XML.
        for sec in await self.library_sections():
            if sec.get("title") == title:
                key = sec.get("key")
                if key is not None:
                    return int(key)
        return None

    async def library_movies(self, section_id: int) -> list[dict]:
        """All movies in a section with their ratingKey + Guid list.

        Returns dicts: ``{"ratingKey": str, "title": str, "guids": [str...]}``
        where guids look like ``tmdb://295`` / ``imdb://tt0325980``. Used to
        match Radarr-owned movies to Plex items by TMDb/IMDb id.
        """
        r = await self._http.get(
            f"{self._base}/library/sections/{section_id}/all",
            params=self._params(includeGuids="1"),
            headers={"Accept": "application/json"},
        )
        r.raise_for_status()
        return _parse_movies(r.text, r.headers.get("content-type", ""))

    async def list_collections(self, section_id: int) -> list[dict]:
        """Existing collections in a section: ``{ratingKey, title}``."""
        r = await self._http.get(
            f"{self._base}/library/sections/{section_id}/collections",
            params=self._params(),
            headers={"Accept": "application/json"},
        )
        r.raise_for_status()
        return _parse_collections(r.text, r.headers.get("content-type", ""))

    async def create_collection(
        self, section_id: int, title: str, first_rating_key: str
    ) -> str | None:
        """Create a *static* collection seeded with one movie ratingKey.

        Plex creates a collection by POSTing a new collection item whose
        ``uri`` references one or more library items. We seed with the first
        owned movie, then add the rest via :meth:`add_to_collection`. Returns
        the new collection ratingKey (best-effort parse).
        """
        machine_id = await self._machine_identifier()
        uri = (
            f"server://{machine_id}/com.plexapp.plugins.library/library/metadata/"
            f"{first_rating_key}"
        )
        r = await self._http.post(
            f"{self._base}/library/collections",
            params=self._params(
                type="1",
                title=title,
                smart="0",
                sectionId=str(section_id),
                uri=uri,
            ),
            headers={"Accept": "application/json"},
        )
        r.raise_for_status()
        cols = _parse_collections(r.text, r.headers.get("content-type", ""))
        if cols:
            return cols[0].get("ratingKey")
        # Re-resolve by title if the create response was empty.
        for col in await self.list_collections(section_id):
            if col.get("title") == title:
                return col.get("ratingKey")
        return None

    async def collection_items(self, collection_rating_key: str) -> list[str]:
        """ratingKeys currently in a collection (for idempotent diffing)."""
        r = await self._http.get(
            f"{self._base}/library/collections/{collection_rating_key}/children",
            params=self._params(),
            headers={"Accept": "application/json"},
        )
        r.raise_for_status()
        return [
            m["ratingKey"]
            for m in _parse_movies(r.text, r.headers.get("content-type", ""))
            if m.get("ratingKey")
        ]

    async def add_to_collection(
        self, section_id: int, collection_rating_key: str, rating_keys: list[str]
    ) -> int:
        """Add library items (by ratingKey) to an existing collection."""
        if not rating_keys:
            return 0
        machine_id = await self._machine_identifier()
        ids = ",".join(rating_keys)
        uri = (
            f"server://{machine_id}/com.plexapp.plugins.library/library/metadata/{ids}"
        )
        r = await self._http.put(
            f"{self._base}/library/collections/{collection_rating_key}/items",
            params=self._params(uri=uri),
        )
        return r.status_code

    async def add_label(self, collection_rating_key: str, label: str) -> int:
        """Tag a collection with a label so docktarr knows it owns it.

        Used so hand-made collections (no label) are never clobbered.
        """
        r = await self._http.put(
            f"{self._base}/library/collections/{collection_rating_key}",
            params=self._params(**{"label[0].tag.tag": label, "type": "18"}),
        )
        return r.status_code

    async def _machine_identifier(self) -> str:
        if getattr(self, "_machine_id", None):
            return self._machine_id  # type: ignore[attr-defined]
        r = await self._http.get(
            f"{self._base}/", params=self._params(),
            headers={"Accept": "application/json"},
        )
        r.raise_for_status()
        m = re.search(r'machineIdentifier="([^"]+)"', r.text) or re.search(
            r'"machineIdentifier"\s*:\s*"([^"]+)"', r.text
        )
        self._machine_id = m.group(1) if m else ""  # type: ignore[attr-defined]
        return self._machine_id  # type: ignore[attr-defined]

    async def close(self):
        await self._http.aclose()


def _parse_sections(xml: str) -> list[dict]:
    out = []
    for m in re.finditer(r"<Directory\b([^>]*)/?>", xml):
        attrs = {a.group(1): a.group(2) for a in _ATTR_RE.finditer(m.group(1))}
        out.append(attrs)
    return out


def _is_json(content_type: str) -> bool:
    return "json" in content_type.lower()


def _parse_collections(body: str, content_type: str) -> list[dict]:
    """Parse a collections listing (JSON or XML) into {ratingKey,title}."""
    if _is_json(content_type):
        import json

        try:
            data = json.loads(body)
        except ValueError:
            return []
        items = data.get("MediaContainer", {}).get("Metadata", []) or []
        return [
            {"ratingKey": str(it.get("ratingKey")), "title": it.get("title")}
            for it in items
            if it.get("ratingKey") is not None
        ]
    out = []
    for m in re.finditer(r"<Directory\b([^>]*)/?>", body):
        attrs = {a.group(1): a.group(2) for a in _ATTR_RE.finditer(m.group(1))}
        if attrs.get("ratingKey"):
            out.append({"ratingKey": attrs["ratingKey"], "title": attrs.get("title")})
    return out


def _parse_movies(body: str, content_type: str) -> list[dict]:
    """Parse a movie/library listing into {ratingKey,title,guids[]}."""
    if _is_json(content_type):
        import json

        try:
            data = json.loads(body)
        except ValueError:
            return []
        items = data.get("MediaContainer", {}).get("Metadata", []) or []
        out = []
        for it in items:
            guids = [g.get("id") for g in (it.get("Guid") or []) if g.get("id")]
            primary = it.get("guid")
            if primary and primary not in guids:
                guids.append(primary)
            out.append(
                {
                    "ratingKey": str(it.get("ratingKey")),
                    "title": it.get("title"),
                    "guids": guids,
                }
            )
        return out
    # XML fallback — <Video ...> with nested <Guid id="tmdb://295"/> children.
    out = []
    for m in re.finditer(r"<Video\b([^>]*)>(.*?)</Video>|<Video\b([^>]*)/>",
                         body, re.DOTALL):
        head = m.group(1) or m.group(3) or ""
        inner = m.group(2) or ""
        attrs = {a.group(1): a.group(2) for a in _ATTR_RE.finditer(head)}
        guids = re.findall(r'<Guid\b[^>]*\bid="([^"]+)"', inner)
        primary = attrs.get("guid")
        if primary and primary not in guids:
            guids.append(primary)
        if attrs.get("ratingKey"):
            out.append(
                {
                    "ratingKey": attrs["ratingKey"],
                    "title": attrs.get("title"),
                    "guids": guids,
                }
            )
    return out


def _extract_tmdb_imdb(guids: list[str]) -> tuple[str | None, str | None]:
    """Pull (tmdb_id, imdb_id) out of a Plex guid list."""
    tmdb = imdb = None
    for g in guids:
        if g.startswith("tmdb://"):
            tmdb = g[len("tmdb://") :]
        elif g.startswith("imdb://"):
            imdb = g[len("imdb://") :]
    return tmdb, imdb


class PlexProvider:
    """:class:`~docktarr.saga_collections.CollectionProvider` over Plex.

    Materializes static (explicit-membership) Plex Collections from a saga's
    owned movie set. Idempotent: an existing docktarr-owned collection is
    diffed against the desired members and only the newcomers are added; a
    collection that already matches is a no-op. Hand-made collections (those
    without the ``owned_tag`` label) are never touched — we always create our
    own and label it.
    """

    name = "plex"

    def __init__(self, client: "PlexClient", *, movie_section: str, owned_tag: str):
        self._client = client
        self._section_title = movie_section
        self._owned_tag = owned_tag
        self._section_id: int | None = None
        self._index: dict[str, str] | None = None  # tmdb/imdb id -> ratingKey
        self._collections: dict[str, str] | None = None  # title -> ratingKey

    async def _ensure_section(self) -> int:
        if self._section_id is None:
            sid = await self._client.movie_section_id(self._section_title)
            if sid is None:
                raise RuntimeError(
                    f"Plex movie section {self._section_title!r} not found"
                )
            self._section_id = sid
        return self._section_id

    async def _ensure_index(self) -> dict[str, str]:
        """Build a {provider-id -> ratingKey} map of the library, once per run."""
        if self._index is None:
            sid = await self._ensure_section()
            idx: dict[str, str] = {}
            for mv in await self._client.library_movies(sid):
                tmdb, imdb = _extract_tmdb_imdb(mv.get("guids", []))
                if tmdb:
                    idx[f"tmdb:{tmdb}"] = mv["ratingKey"]
                if imdb:
                    idx[f"imdb:{imdb}"] = mv["ratingKey"]
            self._index = idx
        return self._index

    async def find_item_by_ids(
        self, *, tmdb_id: str | int | None = None, imdb_id: str | None = None
    ) -> str | None:
        idx = await self._ensure_index()
        if tmdb_id is not None and f"tmdb:{tmdb_id}" in idx:
            return idx[f"tmdb:{tmdb_id}"]
        if imdb_id and f"imdb:{imdb_id}" in idx:
            return idx[f"imdb:{imdb_id}"]
        return None

    async def upsert_collection(
        self, title: str, members: list["dict"]
    ) -> dict:
        """Create/extend a static collection for ``members``.

        ``members`` are movie dicts carrying ``tmdb_id`` / ``imdb_id`` /
        ``title``. Returns a small summary dict for the run report.
        """
        sid = await self._ensure_section()
        rating_keys: list[str] = []
        unmatched: list[str] = []
        for mv in members:
            rk = await self.find_item_by_ids(
                tmdb_id=mv.get("tmdb_id"), imdb_id=mv.get("imdb_id")
            )
            if rk:
                rating_keys.append(rk)
            else:
                unmatched.append(mv.get("title") or str(mv.get("tmdb_id")))

        if not rating_keys:
            return {
                "provider": self.name,
                "title": title,
                "created": False,
                "added": 0,
                "matched": 0,
                "unmatched": unmatched,
            }

        if self._collections is None:
            self._collections = {
                c["title"]: c["ratingKey"]
                for c in await self._client.list_collections(sid)
                if c.get("title")
            }

        created = False
        col_rk = self._collections.get(title)
        if col_rk is None:
            col_rk = await self._client.create_collection(sid, title, rating_keys[0])
            created = True
            if col_rk:
                self._collections[title] = col_rk
                await self._client.add_label(col_rk, self._owned_tag)

        if not col_rk:
            log.warning("Plex: could not resolve collection ratingKey for %r", title)
            return {
                "provider": self.name,
                "title": title,
                "created": created,
                "added": 0,
                "matched": len(rating_keys),
                "unmatched": unmatched,
            }

        existing = set(await self._client.collection_items(col_rk))
        to_add = [rk for rk in rating_keys if rk not in existing]
        if to_add:
            await self._client.add_to_collection(sid, col_rk, to_add)

        return {
            "provider": self.name,
            "title": title,
            "created": created,
            "added": len(to_add),
            "matched": len(rating_keys),
            "unmatched": unmatched,
        }

    async def close(self) -> None:
        await self._client.close()
