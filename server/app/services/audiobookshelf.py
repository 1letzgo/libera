"""Audiobookshelf: which library books are already on a connected Audiobookshelf server.

The server's book libraries are read into an in-memory index (ASINs, folder paths and
title/author keys), refreshed periodically and on demand. Books are matched by ASIN
(Audiobookshelf's metadata or the "[ASIN]" in libera's own folder names), and otherwise
by title plus first author.

The URL and API token are saved in the settings table (ABS_URL/ABS_TOKEN in the
environment are the defaults). The token is never returned by the API.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

import httpx

from ..db import Database
from ..events import EventBus
from ..repositories import settings as settings_repo

log = logging.getLogger(__name__)

URL_KEY = "abs_url"
TOKEN_KEY = "abs_token"
SYNC_INTERVAL_S = 30 * 60
PAGE_SIZE = 1000
_ASIN_RE = re.compile(r"\[([0-9A-Z]{10})\]|\b(B0[0-9A-Z]{8})\b")  # "Title [ASIN]" folders, bare Audible ASINs


class AbsError(RuntimeError):
    pass


def norm(text: str | None) -> str:
    """Lowercase letters and digits only, accents dropped, subtitle (after ':' or ' - ') cut off."""
    if not text:
        return ""
    text = re.split(r":| - | – ", text, maxsplit=1)[0]
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^0-9a-z]+", "", text.lower())


def author_key(name: str | None) -> str:
    """The author's last name, so "J. R. R. Tolkien" and "J.R.R. Tolkien" match."""
    if not name:
        return ""
    first = re.split(r",|&| and | und ", name, maxsplit=1)[0].strip()
    parts = first.split()
    return norm(parts[-1]) if parts else ""


@dataclass
class AbsIndex:
    asins: set[str] = field(default_factory=set)
    titles: set[tuple[str, str]] = field(default_factory=set)  # (title, author last name)
    title_only: set[str] = field(default_factory=set)  # items without an author
    count: int = 0

    def add(self, *, asin: str | None, title: str | None, author: str | None, path: str | None) -> None:
        self.count += 1
        if asin:
            self.asins.add(asin.strip().upper())
        for m in _ASIN_RE.finditer((path or "").upper()):
            self.asins.add(m.group(1) or m.group(2))
        t = norm(title)
        if t:
            a = author_key(author)
            if a:
                self.titles.add((t, a))
            else:
                self.title_only.add(t)

    def contains(self, audible_id: str | None, title: str | None, authors: Iterable[str]) -> bool:
        if audible_id and audible_id.upper() in self.asins:
            return True
        t = norm(title)
        if not t:
            return False
        if t in self.title_only:
            return True
        return any((t, author_key(a)) in self.titles for a in authors)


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

    def in_abs(self, audible_id: str | None, title: str | None, authors: Iterable[str]) -> bool | None:
        """True/False once synced; None when no server is connected or it hasn't been read yet."""
        if self._index is None:
            return None
        return self._index.contains(audible_id, title, authors)

    # --- sync -----------------------------------------------------------------------------

    async def sync(self) -> dict[str, Any]:
        """Read the server's book libraries into the index. Errors are kept in status()."""
        url, token = self._credentials()
        if not (url and token):
            raise AbsError("Audiobookshelf is not configured")
        async with self._lock:
            try:
                self._index = await self._fetch(url, token)
                self._synced_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
                self._error = None
                log.info("audiobookshelf: %d items indexed", self._index.count)
            except AbsError as e:
                self._error = str(e)
                log.warning("audiobookshelf sync failed: %s", e)
        self._announce()
        return self.status()

    async def _fetch(self, url: str, token: str) -> AbsIndex:
        headers = {"Authorization": f"Bearer {token}"}
        index = AbsIndex()
        try:
            async with httpx.AsyncClient(base_url=url, headers=headers, timeout=30,
                                         transport=self._transport) as client:
                libs = await self._get(client, "/api/libraries")
                for lib in libs.get("libraries", []):
                    if lib.get("mediaType", "book") != "book":
                        continue
                    page = 0
                    while True:
                        data = await self._get(client, f"/api/libraries/{lib['id']}/items",
                                               params={"limit": PAGE_SIZE, "page": page, "minified": 1})
                        results = data.get("results", [])
                        for item in results:
                            meta = (item.get("media") or {}).get("metadata") or {}
                            index.add(asin=meta.get("asin"), title=meta.get("title"),
                                      author=meta.get("authorName") or _first_author(meta),
                                      path=item.get("relPath") or item.get("path"))
                        total = data.get("total", 0)
                        page += 1
                        if not results or page * PAGE_SIZE >= total:
                            break
        except httpx.HTTPError as e:
            raise AbsError(f"cannot reach Audiobookshelf: {e.__class__.__name__}") from e
        return index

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
        self._task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while True:
            if self.configured:
                try:
                    await self.sync()
                except Exception:  # never let the refresher die
                    log.exception("audiobookshelf refresh")
            await asyncio.sleep(SYNC_INTERVAL_S)


def _first_author(meta: dict) -> str:
    authors = meta.get("authors") or []
    if authors and isinstance(authors[0], dict):
        return authors[0].get("name", "")
    return ""
