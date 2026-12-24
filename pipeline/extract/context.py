"""What USAspending knows about an award beyond its description.

    uv run python -m pipeline.extract.context [--limit N] [--min-amount USD]

Many of the largest orders are described in three words. "CPU HARDWARE" and
"SIP FFP SERVICES" are counter-drone work for Special Operations Command, which
only the contract they were ordered under says ("PURCHASE SIP CUXS SYSTEMS
AND/OR SPARES"). "RETROFIT B9, B10, MB6P INTO THE IFC4.2 CONFIGURATION" is a
$220M order for the MQ-4C Triton, which its product code says ("UNMANNED
AIRCRAFT"). This fetches both and the classifier reads them (TEXTS_SQL there).

Runs before the classifier, over the awards whose verdict could change: every
one not judged yet, and those of at least --min-amount that were rejected or
kept with little confidence. Largest first; one row per award in
`award_context`, never asked for again.

The award search takes a list of award numbers, so a hundred awards cost one
request, and so do a hundred vehicles. (The award-detail page has the same
facts one award at a time, at ten seconds or more each on 2026-12-24.) An
order's id names its vehicle: CONT_AWD_<order>_<agency>_<vehicle>_<agency>.
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from collections.abc import Iterable
from datetime import date

import httpx
import psycopg

from pipeline import stats
from pipeline.db import connect
from pipeline.http import PoliteClient, redact_url

log = logging.getLogger(__name__)

SOURCE = "usaspending"
SEARCH_URL = "https://api.usaspending.gov/api/v2/search/spending_by_award/"
AWARD_TYPES = ["A", "B", "C", "D"]
VEHICLE_TYPES = [
    "IDV_A", "IDV_B", "IDV_B_A", "IDV_B_B", "IDV_B_C", "IDV_C", "IDV_D", "IDV_E",
]  # fmt: skip
EARLIEST = "2007-10-01"  # as far back as the search goes
BATCH = 50  # award numbers per request; a number can match a few awards
PAGE_SIZE = 100
MAX_PAGES = 3
# Orders were once numbered "0045" within their vehicle: such a number matches
# thousands of awards, so it is not searched for. The vehicle still is.
MIN_NUMBER_CHARS = 8
MIN_AMOUNT = 1_000_000
UNSURE_BELOW = 0.75  # a kept award under this confidence is worth another look
MAX_CHARS = 600
EXIT_ALL_FAILED = 2

_ORDER = re.compile(r"^CONT_AWD_([^_]+)_[^_]+_([^_]+)_([^_]+)$")

DUE_SQL = """
SELECT a.id, a.source_id
FROM awards a
LEFT JOIN classifications c
  ON c.entity_type = 'award' AND c.entity_id = a.id AND c.source = %(classifier)s
WHERE a.kind = 'award' AND a.source = %(source)s
  AND (c.id IS NULL
       OR (a.amount >= %(min_amount)s AND (NOT c.is_autonomy OR c.confidence < %(unsure)s)))
  AND NOT EXISTS (SELECT 1 FROM award_context x WHERE x.award_id = a.id)
ORDER BY a.amount DESC NULLS LAST, a.id
LIMIT %(limit)s
"""

# Vehicles some row we hold already describes.
KNOWN_SQL = """
SELECT source_id, description FROM awards
WHERE source = %(source)s AND source_id = ANY(%(ids)s) AND description IS NOT NULL
UNION
SELECT parent_source_id, parent_description FROM award_context
WHERE parent_source_id = ANY(%(ids)s) AND parent_description IS NOT NULL
"""


def _text(value) -> str | None:
    """Trimmed text; None for blanks and for the words that mean "none"."""
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return None if text.upper() in ("", "NONE", "N/A") else text[:MAX_CHARS]


def _described(value) -> str | None:
    """The description of a code: {"code": "1550", "description": "UNMANNED AIRCRAFT"}."""
    return _text(value.get("description")) if isinstance(value, dict) else None


def number_of(source_id: str) -> str | None:
    """The award number inside an award or vehicle id, if it is worth searching for."""
    parts = source_id.split("_")
    number = parts[2] if len(parts) > 2 else ""
    return number if len(number) >= MIN_NUMBER_CHARS else None


def vehicle_of(source_id: str) -> str | None:
    """The id of the vehicle an order was placed under, None for a contract of its own."""
    m = _ORDER.match(source_id)
    if m is None or m[2] == "-NONE-":
        return None
    return f"CONT_IDV_{m[2]}_{m[3]}"


def search(client: PoliteClient, ids: Iterable[str], types: list[str]) -> dict[str, dict]:
    """{id: row} for the ids found, asked for by award number."""
    wanted = set(ids)
    out: dict[str, dict] = {}
    numbers = sorted({n for n in map(number_of, wanted) if n})
    for page in range(1, MAX_PAGES + 1) if numbers else ():
        resp = client.post(
            SEARCH_URL,
            json={
                "filters": {
                    "award_type_codes": types,
                    "award_ids": numbers,
                    "time_period": [{"start_date": EARLIEST, "end_date": date.today().isoformat()}],
                },
                "fields": ["Award ID", "generated_internal_id", "Description", "NAICS", "PSC"],
                "limit": PAGE_SIZE,
                "page": page,
                "sort": "Award ID",
                "order": "desc",
            },
        )
        resp.raise_for_status()
        body = resp.json()
        for row in body["results"]:
            if row.get("generated_internal_id") in wanted:
                out[row["generated_internal_id"]] = row
        if not body.get("page_metadata", {}).get("hasNext") or len(out) == len(wanted):
            break
    return out


def _vehicles(conn: psycopg.Connection, client: PoliteClient, ids: set[str]) -> dict[str, str]:
    """{vehicle id: description}, from our own rows first."""
    known = dict(conn.execute(KNOWN_SQL, {"source": SOURCE, "ids": sorted(ids)}).fetchall())
    conn.commit()
    missing = ids - set(known)
    if missing:
        found = search(client, missing, VEHICLE_TYPES)
        known |= {i: row.get("Description") for i, row in found.items()}
    return {i: text for i, d in known.items() if (text := _text(d))}


def refresh(
    conn: psycopg.Connection,
    client: PoliteClient,
    *,
    limit: int,
    min_amount: float = MIN_AMOUNT,
) -> dict:
    """Fetch and store the context of up to `limit` awards. Commits per batch;
    a batch that fails is left for the next run."""
    from pipeline.extract.classifier import SOURCE as CLASSIFIER

    due = conn.execute(
        DUE_SQL,
        {
            "classifier": CLASSIFIER,
            "source": SOURCE,
            "min_amount": min_amount,
            "unsure": UNSURE_BELOW,
            "limit": limit,
        },
    ).fetchall()
    conn.commit()
    out = {"due": len(due), "stored": 0, "with_vehicle": 0, "with_code": 0, "failed": 0}
    for start in range(0, len(due), BATCH):
        batch = due[start : start + BATCH]
        parents = {source_id: vehicle_of(source_id) for _, source_id in batch}
        try:
            rows = search(client, parents, AWARD_TYPES)
            vehicles = _vehicles(conn, client, {p for p in parents.values() if p})
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            log.error("a batch of %d awards failed: %s", len(batch), redact_url(e))
            out["failed"] += len(batch)
            continue
        with conn.transaction():
            for award_id, source_id in batch:
                row, parent = rows.get(source_id, {}), parents[source_id]
                psc = _described(row.get("PSC"))
                conn.execute(
                    """INSERT INTO award_context (award_id, parent_source_id,
                                                  parent_description, psc, naics)
                       VALUES (%s, %s, %s, %s, %s) ON CONFLICT (award_id) DO NOTHING""",
                    (award_id, parent, vehicles.get(parent), psc, _described(row.get("NAICS"))),
                )
                out["stored"] += 1
                out["with_vehicle"] += parent in vehicles
                out["with_code"] += psc is not None
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--limit", type=int, default=2000, help="max awards to look up this run")
    p.add_argument(
        "--min-amount", type=float, default=MIN_AMOUNT, help="skip smaller awards already judged"
    )
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    with connect() as conn, PoliteClient(min_interval=1.0, max_retries=3) as client:
        out = refresh(conn, client, limit=args.limit, min_amount=args.min_amount)
    stats.emit("award_context", out)
    return EXIT_ALL_FAILED if out["failed"] and not out["stored"] else 0


if __name__ == "__main__":
    sys.exit(main())
