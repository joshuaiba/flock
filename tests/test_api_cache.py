"""The API's response cache (pipeline/api/cache.py), its Cache-Control headers,
and the connections it keeps between requests (pipeline/api/conn.py)."""

from __future__ import annotations

import asyncio
import subprocess
import sys

import psycopg
import pytest
from fastapi.testclient import TestClient

from pipeline.api import cache, conn, seed
from pipeline.api.app import app, get_conn

NOON = 1_800_000_000 // 86400 * 86400 + 43200


@pytest.fixture
def clock(monkeypatch):
    now = [float(NOON)]
    monkeypatch.setattr(cache.time, "time", lambda: now[0])
    return now


@pytest.fixture
def cached(db, monkeypatch, clock):
    """A client with the cache on, and a list that grows with each database use."""
    seed.seed(db)
    monkeypatch.setattr(cache, "MAX_ENTRIES", 500)
    used = []

    def counted():
        used.append(1)
        return db

    app.dependency_overrides[get_conn] = counted
    yield TestClient(app, raise_server_exceptions=False), used
    app.dependency_overrides.clear()


def _directives(res) -> dict[str, str]:
    return dict(p.partition("=")[::2] for p in res.headers["cache-control"].split(", "))


def test_a_repeat_is_the_same_answer_without_the_database(cached, clock):
    client, used = cached
    first = client.get("/api/flows", params={"window": "90d"})
    assert first.headers["cache-control"] == (
        "public, max-age=300, s-maxage=14400, stale-while-revalidate=3600, stale-if-error=86400"
    )
    clock[0] += 3600
    again = client.get("/api/flows", params={"window": "90d"})
    assert again.content == first.content
    assert again.headers["content-type"] == first.headers["content-type"]
    # The CDN gets the hour that has passed taken off, so ages do not add up.
    assert _directives(again)["s-maxage"] == "10800"
    assert len(used) == 1
    clock[0] += 3 * 3600
    client.get("/api/flows", params={"window": "90d"})
    assert len(used) == 2


def test_nothing_is_fresh_past_midnight_utc(cached, clock):
    client, used = cached
    clock[0] = NOON + 43200 - 60
    got = _directives(client.get("/api/recent"))
    assert (got["max-age"], got["s-maxage"]) == ("60", "60")
    clock[0] += 61
    client.get("/api/recent")
    assert len(used) == 2


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        ("/api/flows?window=90d", "/api/flows?window=recent", True),
        ("/api/search?q=kestrel", "/api/search?q=%20KESTREL+", True),
        ("/api/vehicles?limit=5&tag=counter-uas", "/api/vehicles?tag=counter-uas&limit=5", True),
        ("/api/recent?limit=9&limit=5", "/api/recent?limit=5", True),
        ("/api/flows?window=90d", "/api/flows", False),
        ("/api/recent?limit=5", "/api/recent?limit=6", False),
    ],
)
def test_requests_share_an_entry_only_when_the_answer_is_the_same(cached, one, other, same):
    client, used = cached
    a, b = client.get(one), client.get(other)
    assert (len(used) == 1) is same
    cache.clear()
    fresh = client.get(other)
    assert b.content == fresh.content
    assert (a.content == fresh.content) is same


def test_a_search_that_is_too_long_is_still_an_error(cached):
    client, _ = cached
    assert client.get("/api/search", params={"q": "kestrel"}).status_code == 200
    assert client.get("/api/search", params={"q": "kestrel" + " " * 100}).status_code == 422


def test_errors_are_kept_briefly_or_not_at_all(cached, monkeypatch):
    client, used = cached
    for path, status in (
        ("/api/orgs/999999", 404),
        ("/api/nope", 404),
        ("/api/recent?limit=0", 422),
    ):
        res = client.get(path)
        assert res.status_code == status
        assert res.headers["cache-control"] == "public, max-age=60, s-maxage=600"
    before = len(used)
    client.get("/api/orgs/999999")
    assert len(used) == before + 1  # not held in this process

    def down():
        raise psycopg.OperationalError("down")

    app.dependency_overrides[get_conn] = down
    res = client.get("/api/summary")
    assert (res.status_code, res.text) == (500, "Internal Server Error")
    assert res.headers["cache-control"] == "no-store"


def test_a_readers_last_visit_is_not_held(cached):
    client, used = cached
    for _ in range(2):
        params = {"ids": "1", "since": "2026-01-01T00:00:00Z"}
        assert client.get("/api/signals/watchlist", params=params).status_code == 200
    assert len(used) == 2


def _entry(size: int) -> cache.Entry:
    return cache.Entry([], b"x" * size, NOON + 1000.0)


def test_the_cache_is_bounded_in_entries_and_bytes(monkeypatch, clock):
    monkeypatch.setattr(cache, "MAX_ENTRIES", 2)
    monkeypatch.setattr(cache, "MAX_BYTES", 100)
    cache._store(("a",), _entry(10))
    cache._store(("b",), _entry(10))
    assert cache._find(("a",))  # now the most recently used
    cache._store(("c",), _entry(10))
    assert cache._find(("b",)) is None and cache._find(("a",))
    cache._store(("d",), _entry(95))
    assert list(cache._entries) == [("d",)] and cache._bytes == 95
    cache._store(("d",), _entry(20))
    assert cache._bytes == 20
    cache._store(("e",), _entry(101))  # larger than the whole cache
    assert not cache._entries and cache._bytes == 0


@pytest.mark.parametrize("status", [200, 500])
def test_concurrent_requests_for_one_answer_compute_it_once(monkeypatch, status):
    monkeypatch.setattr(cache, "MAX_ENTRIES", 10)
    calls = []

    async def slow_app(scope, receive, send):
        calls.append(scope["path"])
        await asyncio.sleep(0.01)
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b"answer"})

    async def run() -> list:
        wrapped, sent = cache.CacheMiddleware(slow_app), []

        async def send(message) -> None:
            sent.append(message)

        scope = {"type": "http", "method": "GET", "path": "/x", "query_string": b""}
        await asyncio.gather(*(wrapped(scope, None, send) for _ in range(5)))
        return sent

    sent = asyncio.run(run())
    assert [m["body"] for m in sent if "body" in m] == [b"answer"] * 5
    # A failure is not shared: the others try for themselves.
    assert len(calls) == (1 if status == 200 else 5)
    assert not cache._pending


@pytest.fixture
def pooled(db, pg_server_dsn, monkeypatch):
    dsn = psycopg.conninfo.make_conninfo(pg_server_dsn, dbname=db.info.dbname)
    monkeypatch.setenv("DATABASE_URL", dsn)
    conn.close_idle()
    yield db
    conn.close_idle()


def _one_request():
    """The connection one request gets, given back afterwards."""
    dep = conn.get_conn()
    got = next(dep)
    pid = got.info.backend_pid
    dep.close()
    return got, pid


def test_connections_are_reused_and_stay_read_only(pooled):
    first, _ = _one_request()
    assert first.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    dep = conn.get_conn()
    again = next(dep)
    assert again is first and again.prepare_threshold is None
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        again.execute("CREATE TABLE nope (id int)")
    other, _ = _one_request()  # while the first is in use
    assert other is not first
    dep.close()  # the failed transaction is rolled back, not handed on
    assert _one_request()[0].execute("SELECT 1").fetchone() == (1,)


def test_a_dead_or_old_connection_is_replaced(pooled, monkeypatch):
    first, pid = _one_request()
    pooled.execute("SELECT pg_terminate_backend(%s)", (pid,))
    pooled.commit()
    second, _ = _one_request()
    assert second is not first and first.closed
    monkeypatch.setattr(conn, "MAX_IDLE_SECONDS", 0)
    third, _ = _one_request()
    assert third is not second and second.closed


def test_the_api_does_not_import_the_pipelines_heavy_packages():
    code = (
        "import sys, pipeline.api.app;"
        "print([m for m in ('pydantic_ai', 'anthropic', 'google.genai', 'httpx', 'logfire')"
        " if m in sys.modules])"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"
