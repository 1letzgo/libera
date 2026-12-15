"""Audiobookshelf: which library books are already on a connected Audiobookshelf server.

The server's book libraries are read into an in-memory set of ASINs, refreshed
periodically and on demand. A book counts as "in the library" only when its ASIN is
there: from Audiobookshelf's metadata or the "[ASIN]" in libera's own folder names.
There is no matching by title.

The URL and API token are saved in the settings table (ABS_URL/ABS_TOKEN in the
environment are the defaults). The token is never returned by the API.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx

from ..db import Database
from ..events import EventBus
from ..repositories import settings as settings_repo

log = logging.getLogger(__name__)

URL_KEY = "abs_url"
TOKEN_KEY = "abs_token"
SYNC_INTERVAL_S = 60  # the server is re-read every minute: one request per book library
# After libera finishes a download, Audiobookshelf needs a moment to scan the new folder.
AFTER_DOWNLOAD_S = (10, 30, 90, 300)
PAGE_SIZE = 1000
_ASIN_RE = re.compile(r"\[([0-9A-Z]{10})\]|\b(B0[0-9A-Z]{8})\b")  # "Title [ASIN]" folders, bare Audible ASINs


class AbsError(RuntimeError):
    pass




@dataclass
class AbsIndex:
    asins: set[str] = field(default_factory=set)
    count: int = 0

    def add(self, *, asin: str | None, path: str | None) -> None:
        self.count += 1
        if asin:
            self.asins.add(asin.strip().upper())
        for m in _ASIN_RE.finditer((path or "").upper()):
            self.asins.add(m.group(1) or m.group(2))

    def contains(self, audible_id: str | None) -> bool:
        return bool(audible_id) and audible_id.strip().upper() in self.asins


class AudiobookshelfService:
    def __init__(self, db: Database, events: EventBus, env: dict[str, str] | None = None,
                 transport: httpx.AsyncBaseTransport | None = None):
        self._db = db
        self._events = events
        env = os.environ if env is None else env
        self._env_url = env.get("ABS_URL", "")
        self._env_token = env.get("ABS_TOKEN", "")
        self._transport = transport  # tests
        self._index: AbsIndex | None = None
        self._synced_at: str | None = None
        self._error: str | None = None
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._watch_task: asyncio.Task | None = None
        self._followups: set[asyncio.Task] = set()
        self._library_ids: list[str] = []

    # --- configuration --------------------------------------------------------------------

    def _credentials(self) -> tuple[str, str]:
        with self._db.session() as s:
            url = settings_repo.get(s, URL_KEY)
            token = settings_repo.get(s, TOKEN_KEY)
        url = self._env_url if url is None else url
        token = self._env_token if token is None else token
        return url.strip().rstrip("/"), token.strip()

    @property
    def configured(self) -> bool:
        url, token = self._credentials()
        return bool(url and token)

    def status(self) -> dict[str, Any]:
        url, token = self._credentials()
        return {
            "configured": bool(url and token),
            "url": url,
            "token_set": bool(token),
            "synced_at": self._synced_at,
            "item_count": self._index.count if self._index else 0,
            "error": self._error,
            "syncing": self._lock.locked(),
        }

    def configure(self, url: str | None, token: str | None) -> None:
        """Save the URL and/or token; "" clears one. None leaves it unchanged."""
        if url is not None:
            url = url.strip().rstrip("/")
            if url and not re.match(r"^https?://", url):
                raise ValueError("URL must start with http:// or https://")
        with self._db.session() as s:
            if url is not None:
                settings_repo.set(s, URL_KEY, url)
            if token is not None:
                settings_repo.set(s, TOKEN_KEY, token.strip())
        if not self.configured:
            self._index, self._synced_at, self._error = None, None, None
            self._announce()

    # --- matching -------------------------------------------------------------------------

    def in_abs(self, audible_id: str | None) -> bool | None:
        """True/False once synced; None when no server is connected or it hasn't been read yet."""
        if self._index is None:
            return None
        return self._index.contains(audible_id)

    # --- sync -----------------------------------------------------------------------------

    async def sync(self, force_announce: bool = True) -> dict[str, Any]:
        """Read the server's book libraries into the index. Errors are kept in status()."""
        url, token = self._credentials()
        if not (url and token):
            raise AbsError("Audiobookshelf is not configured")
        async with self._lock:
            before = (self._index.asins if self._index else None, self._error)
            try:
                self._index = await self._fetch(url, token)
                self._synced_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
                self._error = None
                log.info("audiobookshelf: %d items indexed", self._index.count)
            except AbsError as e:
                self._error = str(e)
                log.warning("audiobookshelf sync failed: %s", e)
            changed = before != (self._index.asins if self._index else None, self._error)
        if changed or force_announce:
            self._announce()
        return self.status()

    async def _fetch(self, url: str, token: str) -> AbsIndex:
        headers = {"Authorization": f"Bearer {token}"}
        index = AbsIndex()
        library_ids: list[str] = []
        try:
            async with httpx.AsyncClient(base_url=url, headers=headers, timeout=30,
                                         transport=self._transport) as client:
                libs = await self._get(client, "/api/libraries")
                for lib in libs.get("libraries", []):
                    if lib.get("mediaType", "book") != "book":
                        continue
                    library_ids.append(lib["id"])
                    page = 0
                    while True:
                        data = await self._get(client, f"/api/libraries/{lib['id']}/items",
                                               params={"limit": PAGE_SIZE, "page": page, "minified": 1})
                        results = data.get("results", [])
                        for item in results:
                            meta = (item.get("media") or {}).get("metadata") or {}
                            index.add(asin=meta.get("asin"), path=item.get("relPath") or item.get("path"))
                        total = data.get("total", 0)
                        page += 1
                        if not results or page * PAGE_SIZE >= total:
                            break
        except httpx.HTTPError as e:
            raise AbsError(f"cannot reach Audiobookshelf: {e.__class__.__name__}") from e
        self._library_ids = library_ids
        return index

    async def _request_scan(self) -> None:
        """Ask Audiobookshelf to scan its book libraries now (needs an admin token; best effort)."""
        url, token = self._credentials()
        if not (url and token and self._library_ids):
            return
        try:
            async with httpx.AsyncClient(base_url=url, headers={"Authorization": f"Bearer {token}"},
                                         timeout=30, transport=self._transport) as client:
                for lib_id in self._library_ids:
                    r = await client.post(f"/api/libraries/{lib_id}/scan")
                    if r.status_code >= 400:
                        log.info("audiobookshelf scan of %s not started (%d)", lib_id, r.status_code)
        except httpx.HTTPError as e:
            log.info("audiobookshelf scan request failed: %s", e.__class__.__name__)

    async def _after_download(self) -> None:
        await self._request_scan()
        for delay in AFTER_DOWNLOAD_S:
            await asyncio.sleep(delay)
            if not self.configured:
                return
            await self.sync(force_announce=False)

    @staticmethod
    async def _get(client: httpx.AsyncClient, path: str, params: dict | None = None) -> dict:
        r = await client.get(path, params=params)
        if r.status_code in (401, 403):
            raise AbsError("Audiobookshelf rejected the API token")
        if r.status_code >= 400:
            raise AbsError(f"Audiobookshelf answered {r.status_code} for {path}")
        try:
            return r.json()
        except ValueError as e:
            raise AbsError("Audiobookshelf did not answer with JSON (wrong URL?)") from e

    def _announce(self) -> None:
        self._events.publish("abs.updated", "abs", self.status())

    # --- background refresh -----------------------------------------------------------------

    def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._task = loop.create_task(self._loop())
        self._watch_task = loop.create_task(self._watch_downloads())

    async def stop(self) -> None:
        for task in [self._task, self._watch_task, *self._followups]:
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    async def _watch_downloads(self) -> None:
        """A finished download lands in the folder Audiobookshelf watches: re-read it soon after."""
        with self._events.subscribe() as sub:
            while True:
                event = await sub.next()
                if event.type != "download.updated" or event.data.get("status") != "done":
                    continue
                if not self.configured:
                    continue
                task = asyncio.get_running_loop().create_task(self._after_download())
                self._followups.add(task)
                task.add_done_callback(self._followups.discard)

    async def _loop(self) -> None:
        while True:
            if self.configured:
                try:
                    await self.sync(force_announce=False)
                except Exception:  # never let the refresher die
                    log.exception("audiobookshelf refresh")
            await asyncio.sleep(SYNC_INTERVAL_S)
