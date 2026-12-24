"""Newly announced contracts: GET /api/announced.

Read from announced_current (migrations/013) and nothing else: contracts DoD,
SAM.gov or the press have announced and USAspending has not published yet.
There is no total here and must not be one. An announced value is a ceiling or
a face value, not dollars obligated, and `value_type` says which.
"""

from __future__ import annotations

import logging
from typing import Annotated

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query
from psycopg.rows import dict_row

from pipeline.api.conn import get_conn
from pipeline.api.names import display_name

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["announced"])

_SQL = """
SELECT id, announced_on, awarded_on, value, value_type, agency_name, description,
       contract_number, is_modification, is_autonomy, shared, companies, company_org_ids,
       org_ids, evidence, title, url, publisher, also_reported, award_id
FROM announced_current
WHERE (%(autonomy)s::boolean IS NULL OR is_autonomy = %(autonomy)s)
  AND (%(org)s::bigint IS NULL OR org_ids @> ARRAY[
          (SELECT COALESCE(merged_into, id) FROM organizations WHERE id = %(org)s)])
ORDER BY announced_on DESC, value DESC NULLS LAST, id DESC
LIMIT %(n)s
"""


def _company(name: str, org_id: int | None) -> dict:
    # DoD writes the division after a comma: "Lockheed Martin Corp., Lockheed
    # Martin Aeronautics Co.". The company is what comes first.
    return {
        "name": name,
        "display_name": display_name(name.split(",")[0].strip(), "company"),
        "org_id": org_id,
    }


def recent(
    conn: psycopg.Connection, *, limit: int, org_id: int | None = None, autonomy: bool | None = None
) -> list[dict]:
    """Newest first. Empty, not an error, while migration 013 is not applied:
    the site and the database are deployed separately."""
    try:
        with conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(_SQL, {"n": limit, "org": org_id, "autonomy": autonomy}).fetchall()
    except psycopg.errors.UndefinedTable:
        conn.rollback()
        return []
    for r in rows:
        r["value"] = float(r["value"]) if r["value"] is not None else None
        r["agency_display_name"] = display_name(r["agency_name"], "agency")
        ids = r.pop("company_org_ids")
        r["companies"] = [_company(n, i) for n, i in zip(r["companies"], ids, strict=True)]
    return rows


@router.get("/announced")
def announced(
    conn: Annotated[psycopg.Connection, Depends(get_conn)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    org_id: Annotated[int | None, Query(ge=1, le=2**31 - 1)] = None,
    autonomy: Annotated[
        bool | None, Query(description="Only autonomy contracts (true) or only others (false).")
    ] = None,
) -> list[dict]:
    """Contracts announced but not yet on USAspending, newest first. Their
    values are in no other figure of this API and must not be added up."""
    try:
        return recent(conn, limit=limit, org_id=org_id, autonomy=autonomy)
    except psycopg.Error as e:
        # A plain answer, not an unhandled error: after one of those the server
        # drops the connection, and the site's next request on it, for a part
        # of the page that is fine, fails too.
        log.exception("announced contracts could not be read")
        raise HTTPException(503, "announced contracts are unavailable") from e
