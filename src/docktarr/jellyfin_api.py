"""Minimal Jellyfin client + a :class:`CollectionProvider` over BoxSets.

docktarr only needs a thin slice of the Jellyfin API to materialize saga
collections (Precept 1):

- authenticate with an API key via the ``X-Emby-Token`` header,
- find library movie items by their TMDb provider id,
- list existing BoxSets (collections),
- create a BoxSet (``POST /Collections?Name=...&Ids=...``) and add items to
  one (``POST /Collections/{id}/Items?Ids=...``).

Everything is async + httpx to match the rest of docktarr. The provider is
idempotent: a docktarr-owned BoxSet is diffed against the desired members and
only newcomers are added; hand-made BoxSets are never clobbered (we match our
own by exact title and only ever create / extend those).
"""

from __future__ import annotations

import logging

import httpx

log = logging.getLogger("docktarr.jellyfin_api")


class JellyfinClient:
    """Thin async Jellyfin REST client. Base URL = http://host:8096."""

    def __init__(
        self, base_url: str, api_key: str, http: httpx.AsyncClient | None = None
    ):
        self._base = base_url.rstrip("/")
        self._api_key = api_key
        self._http = http or httpx.AsyncClient(timeout=30.0)

    def _headers(self) -> dict[str, str]:
        return {"X-Emby-Token": self._api_key, "Accept": "application/json"}

    async def movies(self, *, library_name: str | None = None) -> list[dict]:
        """All movie items with their ProviderIds.

        Returns dicts ``{"Id": str, "Name": str, "ProviderIds": {...}}``.
        We ask for the whole Movie set across libraries and (optionally)
        filter to the configured library by ``library_name`` if Jellyfin
        reports a parent — but the ProviderId match is what actually pins a
        film, so the library filter is a nicety, not load-bearing.
        """
        params = {
            "IncludeItemTypes": "Movie",
            "Recursive": "true",
            "Fields": "ProviderIds",
        }
        resp = await self._http.get(
            f"{self._base}/Items", params=params, headers=self._headers()
        )
        resp.raise_for_status()
        items = resp.json().get("Items", [])
        return items

    async def list_collections(self) -> list[dict]:
        """All BoxSet (collection) items: ``{"Id", "Name"}``."""
        params = {
            "IncludeItemTypes": "BoxSet",
            "Recursive": "true",
        }
        resp = await self._http.get(
            f"{self._base}/Items", params=params, headers=self._headers()
        )
        resp.raise_for_status()
        return resp.json().get("Items", [])

    async def collection_items(self, collection_id: str) -> list[str]:
        """Item ids currently inside a BoxSet (for idempotent diffing)."""
        params = {"ParentId": collection_id, "Recursive": "true"}
        resp = await self._http.get(
            f"{self._base}/Items", params=params, headers=self._headers()
        )
        resp.raise_for_status()
        return [it["Id"] for it in resp.json().get("Items", []) if it.get("Id")]

    async def create_collection(self, name: str, item_ids: list[str]) -> str | None:
        """POST ``/Collections?Name=...&Ids=...`` — create a BoxSet.

        Returns the new collection id (``Id`` in the response body).
        """
        params = {"Name": name, "Ids": ",".join(item_ids)}
        resp = await self._http.post(
            f"{self._base}/Collections", params=params, headers=self._headers()
        )
        resp.raise_for_status()
        body = resp.json() if resp.content else {}
        return body.get("Id")

    async def add_to_collection(self, collection_id: str, item_ids: list[str]) -> int:
        """POST ``/Collections/{id}/Items?Ids=...`` — add items to a BoxSet."""
        if not item_ids:
            return 204
        params = {"Ids": ",".join(item_ids)}
        resp = await self._http.post(
            f"{self._base}/Collections/{collection_id}/Items",
            params=params,
            headers=self._headers(),
        )
        return resp.status_code

    async def close(self) -> None:
        await self._http.aclose()


def _provider_ids(item: dict) -> tuple[str | None, str | None]:
    """Case-insensitively pull (tmdb, imdb) out of an item's ProviderIds."""
    pids = item.get("ProviderIds") or {}
    tmdb = imdb = None
    for k, v in pids.items():
        kl = k.lower()
        if kl == "tmdb":
            tmdb = str(v)
        elif kl == "imdb":
            imdb = str(v)
    return tmdb, imdb


class JellyfinProvider:
    """:class:`~docktarr.saga_collections.CollectionProvider` over Jellyfin.

    Materializes saga collections as Jellyfin BoxSets from a saga's owned
    movie set, matched to library items by TMDb (falling back to IMDb)
    provider id. Idempotent and non-destructive — see module docstring.
    """

    name = "jellyfin"

    def __init__(self, client: "JellyfinClient", *, library: str, owned_tag: str):
        self._client = client
        self._library = library
        self._owned_tag = owned_tag  # naming marker; BoxSets have no labels API here
        self._index: dict[str, str] | None = None  # provider-id -> item Id
        self._collections: dict[str, str] | None = None  # name -> collection Id

    async def _ensure_index(self) -> dict[str, str]:
        if self._index is None:
            idx: dict[str, str] = {}
            for it in await self._client.movies(library_name=self._library):
                tmdb, imdb = _provider_ids(it)
                if tmdb:
                    idx[f"tmdb:{tmdb}"] = it["Id"]
                if imdb:
                    idx[f"imdb:{imdb}"] = it["Id"]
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

    async def upsert_collection(self, title: str, members: list[dict]) -> dict:
        item_ids: list[str] = []
        unmatched: list[str] = []
        for mv in members:
            iid = await self.find_item_by_ids(
                tmdb_id=mv.get("tmdb_id"), imdb_id=mv.get("imdb_id")
            )
            if iid:
                item_ids.append(iid)
            else:
                unmatched.append(mv.get("title") or str(mv.get("tmdb_id")))

        if not item_ids:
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
                c["Name"]: c["Id"]
                for c in await self._client.list_collections()
                if c.get("Name")
            }

        created = False
        col_id = self._collections.get(title)
        if col_id is None:
            col_id = await self._client.create_collection(title, item_ids)
            created = True
            if col_id:
                self._collections[title] = col_id

        if not col_id:
            log.warning("Jellyfin: could not resolve BoxSet id for %r", title)
            return {
                "provider": self.name,
                "title": title,
                "created": created,
                "added": 0,
                "matched": len(item_ids),
                "unmatched": unmatched,
            }

        if created:
            # The BoxSet was created already seeded with item_ids.
            added = len(item_ids)
        else:
            existing = set(await self._client.collection_items(col_id))
            to_add = [i for i in item_ids if i not in existing]
            if to_add:
                await self._client.add_to_collection(col_id, to_add)
            added = len(to_add)

        return {
            "provider": self.name,
            "title": title,
            "created": created,
            "added": added,
            "matched": len(item_ids),
            "unmatched": unmatched,
        }

    async def close(self) -> None:
        await self._client.close()
