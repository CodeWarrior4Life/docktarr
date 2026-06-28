"""Generic *arr API client for Sonarr/Radarr/Readarr queue management."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from docktarr.config import ArrAppConfig

log = logging.getLogger(__name__)


# Map qBit categories to arr app names
CATEGORY_MAP = {
    "tv-sonarr": "Sonarr",
    "sonarr": "Sonarr",
    "radarr": "Radarr",
    "lidarr": "Lidarr",
    "readarr": "Readarr",
    "bookshelf": "Bookshelf",
}


class ArrClient:
    def __init__(self, config: ArrAppConfig):
        self.name = config.name
        self.container_name = config.effective_container_name
        self._url = config.url
        self._api_key = config.api_key
        self._client = httpx.AsyncClient(timeout=15.0)

    def _headers(self) -> dict[str, str]:
        return {"X-Api-Key": self._api_key}

    def _api_version(self) -> str:
        """Sonarr/Radarr use v3, Readarr/Bookshelf use v1."""
        if self.name in ("Sonarr", "Radarr"):
            return "v3"
        return "v1"

    async def get_queue(self) -> list[dict]:
        """Get all queue items."""
        v = self._api_version()
        items = []
        page = 1
        while True:
            resp = await self._client.get(
                f"{self._url}/api/{v}/queue",
                params={"page": page, "pageSize": 100},
                headers=self._headers(),
            )
            resp.raise_for_status()
            data = resp.json()
            records = data.get("records", [])
            items.extend(records)
            if len(items) >= data.get("totalRecords", 0):
                break
            page += 1
        return items

    async def remove_and_blacklist(self, queue_id: int) -> bool:
        """Remove a queue item, blacklist the release, and trigger re-search."""
        v = self._api_version()
        try:
            resp = await self._client.delete(
                f"{self._url}/api/{v}/queue/{queue_id}",
                params={
                    "removeFromClient": "true",
                    "blocklist": "true",
                    "skipRedownload": "false",
                },
                headers=self._headers(),
            )
            return resp.status_code < 400
        except httpx.HTTPError as exc:
            log.warning(
                "Failed to remove queue item %d from %s: %s", queue_id, self.name, exc
            )
            return False

    async def list_commands(self) -> list[dict]:
        """GET ``/api/v{version}/command`` — Sonarr/Radarr task queue.

        Used by ``arr_command_queue`` to detect and drain runaway external-API
        search batches. Returns the raw list verbatim so the consumer can
        partition by ``status`` / ``trigger`` / ``name`` without losing fields.
        """
        v = self._api_version()
        resp = await self._client.get(
            f"{self._url}/api/{v}/command",
            headers=self._headers(),
        )
        resp.raise_for_status()
        data = resp.json()
        # The endpoint returns a bare list, not a {records: [...]} envelope.
        if isinstance(data, list):
            return data
        return data.get("records", [])

    async def list_scheduled_tasks(self) -> list[dict]:
        """GET ``/api/v{version}/system/task`` — Sonarr/Radarr task schedule.

        Used by :mod:`docktarr.arr_scheduler_health` as the **primary**
        signal for a wedged scheduler. Each entry exposes ``name``,
        ``interval`` (minutes), and ``lastExecution`` (ISO-8601 UTC); the
        liveness probe computes ``overdue_ratio`` and flags critical tasks
        that are running far past their declared cadence.
        """
        v = self._api_version()
        resp = await self._client.get(
            f"{self._url}/api/{v}/system/task",
            headers=self._headers(),
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list):
            return data
        return data.get("records", [])

    async def list_collections(self) -> list[dict]:
        """GET ``/api/v3/collection`` — Radarr's TMDb-collection list.

        Each entry carries ``tmdbId`` (the TMDb *collection* id), ``title``,
        ``monitored``, ``qualityProfileId``, ``rootFolderPath``,
        ``searchOnAdd`` and a ``movies`` list whose members each expose
        ``tmdbId`` (movie), ``title`` and a ``movieFileId`` (0/absent when the
        film is not yet owned). Used by :mod:`docktarr.saga_collections` to
        discover sagas. Radarr-only (v3); Sonarr has no equivalent.
        """
        resp = await self._client.get(
            f"{self._url}/api/v3/collection",
            headers=self._headers(),
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list):
            return data
        return data.get("records", [])

    async def get_collection(self, collection_id: int) -> dict:
        """GET ``/api/v3/collection/{id}`` — a single Radarr collection."""
        resp = await self._client.get(
            f"{self._url}/api/v3/collection/{collection_id}",
            headers=self._headers(),
        )
        resp.raise_for_status()
        return resp.json()

    async def update_collection(self, collection: dict) -> dict:
        """PUT ``/api/v3/collection/{id}`` — update a Radarr collection.

        Radarr's PUT expects the full collection resource back. Callers
        mutate a copy of the GET payload (e.g. set ``monitored: true``,
        ``monitorMovies: true``, ``qualityProfileId``, ``rootFolderPath``)
        and pass it here. Used to flip a saga to monitored so its missing
        members get added as monitored movie entries.
        """
        cid = collection["id"]
        resp = await self._client.put(
            f"{self._url}/api/v3/collection/{cid}",
            json=collection,
            headers=self._headers(),
        )
        resp.raise_for_status()
        return resp.json() if resp.content else collection

    async def movies_search(self, movie_ids: list[int]) -> dict:
        """POST ``/api/v3/command`` ``MoviesSearch`` for the given movie ids.

        Mirrors how Radarr's UI fires a batch search. The runaway-drain
        protection in :mod:`docktarr.arr_command_queue` watches the resulting
        command queue, so :mod:`docktarr.saga_collections` rate-limits the
        *size* of each batch (``max_grabs_per_run``) rather than firing
        per-movie commands.
        """
        resp = await self._client.post(
            f"{self._url}/api/v3/command",
            json={"name": "MoviesSearch", "movieIds": list(movie_ids)},
            headers=self._headers(),
        )
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    async def delete_command(self, command_id: int) -> None:
        """DELETE ``/api/v{version}/command/{id}`` — cancel a queued command.

        Used by ``arr_command_queue`` to drain stale ``trigger=unspecified``
        EpisodeSearch/SeasonSearch/MovieSearch batches that wedge the
        scheduler. Raises ``httpx.HTTPStatusError`` on non-2xx so the caller
        can record per-id failures.
        """
        v = self._api_version()
        resp = await self._client.delete(
            f"{self._url}/api/{v}/command/{command_id}",
            headers=self._headers(),
        )
        resp.raise_for_status()

    async def close(self) -> None:
        await self._client.aclose()
