"""FastAPI app: read-only endpoints for the web UI.

    uv run --env-file .env uvicorn pipeline.api.app:app

Only GET routes exist, and every connection is opened read-only, so nothing
here can write to the database. Merge review and undo stay in the CLI.

This module is what a serverless instance imports on a cold start: keep the
pipeline's heavy packages (pydantic-ai, anthropic, httpx) out of its imports.
"""

from __future__ import annotations

from typing import Annotated

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import PlainTextResponse

from pipeline.api import announced, queries, signals, windows
from pipeline.api import flows as flow_queries
from pipeline.api.cache import CacheMiddleware
from pipeline.api.conn import get_conn

app = FastAPI(title="flock", docs_url="/api/docs", openapi_url="/api/openapi.json")
app.add_middleware(CacheMiddleware)

Conn = Annotated[psycopg.Connection, Depends(get_conn)]


@app.exception_handler(Exception)
def server_error(request, exc) -> PlainTextResponse:
    """FastAPI's own 500, which is sent from outside the middleware, plus the header."""
    return PlainTextResponse(
        "Internal Server Error", status_code=500, headers={"Cache-Control": "no-store"}
    )


@app.get("/api/summary")
def summary(conn: Conn) -> dict:
    return queries.summary(conn)


@app.get("/api/tags")
def tags() -> list[dict]:
    return queries.tags()


@app.get("/api/recent")
def recent(conn: Conn, limit: Annotated[int, Query(ge=1, le=200)] = 70) -> list[dict]:
    return queries.recent(conn, limit)


@app.get("/api/flows")
def flows(conn: Conn, window: str | None = None) -> dict:
    """Agencies, missions, companies and the dollar flows between them, for one
    window. Every window ends on the newest award on record (see
    pipeline/api/windows.py). Without `window`, the first window that holds an
    award is served."""
    if window is not None and windows.canonical(window) is None:
        raise HTTPException(422, f"window must be one of {', '.join(windows.KEYS)}")
    return flow_queries.flows(conn, window)


@app.get("/api/vehicles")
def vehicles(
    conn: Conn,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    tag: Annotated[str | None, Query(description="Category slug from /api/tags.")] = None,
) -> list[dict]:
    """The largest contract vehicles on record, by ceiling. A ceiling is the
    most that may be ordered, not money paid: see `ordered` for that."""
    if tag is not None and tag not in {t["slug"] for t in queries.tags()}:
        raise HTTPException(422, "unknown tag")
    return queries.vehicles(conn, limit=limit, tag=tag)


@app.get("/api/orgs/{org_id}")
def org(conn: Conn, org_id: int) -> dict:
    found = queries.org(conn, org_id)
    if found is None:
        raise HTTPException(404, "organization not found")
    return found


@app.get("/api/search")
def search(conn: Conn, q: Annotated[str, Query(max_length=100)] = "") -> list[dict]:
    return queries.search(conn, q)


@app.get("/api/digest")
def digest(conn: Conn) -> dict:
    return queries.digest(conn)


# Last: FastAPI prepares an included router's routes on the first request that
# gets as far as it, so on a cold start the routes above do not pay for these.
app.include_router(announced.router)
app.include_router(signals.router)
