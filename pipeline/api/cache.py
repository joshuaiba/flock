"""Response caching: Vercel's CDN first, then this process.

The data changes once a night, so nearly every request is a repeat. Three
layers answer it, cheapest first:

    browser   max-age: BROWSER_SECONDS
    CDN       s-maxage: a repeat never invokes the function. Vercel removes the
              directive before the response reaches the browser. It keys on the
              URL as typed, and calls from the web service over its binding do
              not document any CDN cache.
    process   the finished bytes, on a warm instance: no Postgres, no JSON.

A body is served as fresh for at most FRESH_SECONDS after it was computed,
whichever layers it went through: a hit here tells the CDN only the time that is
left. The day turning over (UTC) also ends it, because "new today", "open" and
"days since" are worked out from the current date.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import parse_qsl

from pipeline.api import windows

# The nightly run ends whenever it ends, and nothing tells the CDN about it, so
# this is how late new data can show up.
FRESH_SECONDS = 4 * 3600
BROWSER_SECONDS = 300
# After that the first reader still gets the old copy at once while the CDN
# fetches a new one. Kept short: on a rarely read URL it adds to the delay.
STALE_SECONDS = 3600
# The CDN keeps serving the last good copy for a day when the API or its
# database is down.
STALE_ERROR_SECONDS = 86400
# Vercel's CDN stores 404s but never 422s; browsers go by max-age for both.
ERROR_CACHE = b"public, max-age=60, s-maxage=600"

MAX_ENTRIES = 500
MAX_BYTES = 32 * 1024 * 1024  # the largest body, all flows on record, is a few MB


@dataclass(frozen=True)
class Entry:
    headers: list[tuple[bytes, bytes]]
    body: bytes
    expires: float


_entries: OrderedDict[tuple, Entry] = OrderedDict()  # least recently used first
_bytes = 0
_pending: dict[tuple, asyncio.Event] = {}


def clear() -> None:
    global _bytes
    _entries.clear()
    _bytes = 0


def _key(path: str, query: str) -> tuple:
    """Requests with the same key get the same body, whatever order or spelling
    their parameters came in. Of a repeated parameter the last one counts, as in
    FastAPI."""
    params = dict(parse_qsl(query, keep_blank_values=True))
    if path == "/api/flows" and "window" in params:
        params["window"] = windows.canonical(params["window"]) or params["window"]
    # Search ignores outer spaces and case (ILIKE). Over 100 characters it is an
    # error, which must not be mistaken for the shorter query. Case is folded
    # for ASCII only: elsewhere Python and Postgres could disagree.
    if path == "/api/search" and len(q := params.get("q", "")) <= 100:
        params["q"] = q.strip().lower() if q.isascii() else q.strip()
    return (path, *sorted(params.items()))


def _find(key: tuple) -> Entry | None:
    entry = _entries.get(key)
    if entry is None or entry.expires - time.time() < 1:
        return None
    _entries.move_to_end(key)
    return entry


def _store(key: tuple, entry: Entry) -> None:
    global _bytes
    if old := _entries.pop(key, None):
        _bytes -= len(old.body)
    _entries[key] = entry
    _bytes += len(entry.body)
    while _entries and (len(_entries) > MAX_ENTRIES or _bytes > MAX_BYTES):
        _, gone = _entries.popitem(last=False)
        _bytes -= len(gone.body)


def _expiry(now: float) -> float:
    midnight = (now // 86400 + 1) * 86400  # the epoch's days are UTC days
    return min(now + FRESH_SECONDS, midnight)


def _cache_control(expires: float) -> bytes:
    left = max(1, int(expires - time.time()))
    return (
        f"public, max-age={min(BROWSER_SECONDS, left)}, s-maxage={left}, "
        f"stale-while-revalidate={STALE_SECONDS}, stale-if-error={STALE_ERROR_SECONDS}"
    ).encode()


async def _reply(send, status: int, headers: list, body: bytes, cache: bytes | None) -> None:
    if cache is not None:
        headers = [*headers, (b"cache-control", cache)]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class CacheMiddleware:
    """Answers repeated GETs from memory and sets Cache-Control on the rest.

    Plain ASGI, so a hit skips routing, validation and the thread pool. All of
    it runs on the event loop, so the module's dictionaries need no lock."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope["method"] != "GET":
            await self.app(scope, receive, send)
            return
        key = _key(scope["path"], scope["query_string"].decode("latin-1"))
        entry = _find(key)
        if entry is None and (running := _pending.get(key)):
            # The same request is being computed: wait for it. If it left
            # nothing in the cache (an error, say), compute our own.
            await running.wait()
            entry = _find(key)
        if entry is None:
            entry = await self._compute(key, scope, receive, send)
        if entry is not None:
            await _reply(send, 200, entry.headers, entry.body, _cache_control(entry.expires))

    async def _compute(self, key: tuple, scope, receive, send) -> Entry | None:
        """Run the app. A 200 is stored and returned; anything else is sent."""
        done = _pending.setdefault(key, asyncio.Event())
        status, headers, chunks = 0, [], []

        async def capture(message) -> None:
            nonlocal status, headers
            if message["type"] == "http.response.start":
                status, headers = message["status"], message["headers"]
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        now = time.time()  # before the queries: the body is at least this old
        try:
            await self.app(scope, receive, capture)
            body = b"".join(chunks)
            if status == 200:
                entry = Entry(headers, body, _expiry(now))
                # `since` is one reader's last visit: nobody else will ask for it.
                if "since" not in dict(key[1:]):
                    _store(key, entry)
                return entry
        finally:
            if _pending.get(key) is done:
                del _pending[key]
            done.set()
        cache = ERROR_CACHE if status in (404, 422) else b"no-store" if status >= 500 else None
        await _reply(send, status, headers, body, cache)
        return None
