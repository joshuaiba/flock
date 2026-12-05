"""Ceilings for contract vehicles, from USAspending's award-detail pages.

    uv run python -m pipeline.sources.usaspending.vehicles [--limit N] [--max-age-days D]

The search endpoint lists a vehicle (an IDIQ, BOA or BPA) with an amount of
zero: nothing is obligated on the vehicle itself. What makes it a headline is
on two other endpoints, one request each per vehicle:

    GET /api/v2/awards/<id>/         base_and_all_options: the ceiling, the most
                                     that may be ordered; the ordering period's
                                     end; single or multiple award
    GET /api/v2/idvs/amounts/<id>/   how many orders there are under it and what
                                     they have obligated so far

Verified against the live API on 2026-12-05: the Anduril Enterprise Contract
(W9128Z26DA001) has a $20B ceiling and $258M ordered on 13 orders.

Only vehicles the classifier kept are looked up, largest gaps first: those
never fetched, then the stalest. So this runs after the classifier, and a
vehicle's figures are at most `--max-age-days` old. A BOA "with no ceiling"
reports zero and is stored as no ceiling at all.
"""

from __future__ import annotations

import argparse
import logging
from datetime import UTC, date, datetime
from decimal import Decimal

import psycopg

from pipeline import raw, stats
from pipeline.db import connect
from pipeline.extract.classifier import load_taxonomy
from pipeline.http import PoliteClient
from pipeline.sources.usaspending.fetch import SOURCE

log = logging.getLogger(__name__)

DETAIL_URL = "https://api.usaspending.gov/api/v2/awards/{}/"
AMOUNTS_URL = "https://api.usaspending.gov/api/v2/idvs/amounts/{}/"
SNAPSHOT = "usaspending_vehicles"

DUE_SQL = """
SELECT a.id, a.source_id
FROM awards a
WHERE a.kind = 'vehicle' AND a.source = %(source)s
  AND EXISTS (
      SELECT 1 FROM taggings t JOIN tags g ON g.id = t.tag_id
      WHERE t.entity_type = 'award' AND t.entity_id = a.id AND g.slug = %(root)s
  )
  AND (a.detail_fetched_at IS NULL
       OR a.detail_fetched_at < now() - make_interval(days => %(max_age)s))
ORDER BY a.detail_fetched_at NULLS FIRST, a.id
LIMIT %(limit)s
"""


def _money(v) -> Decimal | None:
    return Decimal(str(v)) if v not in (None, "") else None


def parse(detail: dict, amounts: dict) -> dict:
    """What a vehicle's two detail answers say, as the columns they fill."""
    ceiling = _money(detail.get("base_and_all_options"))
    period = detail.get("period_of_performance") or {}
    contract = detail.get("latest_transaction_contract_data") or {}
    how = (contract.get("multiple_or_single_award_description") or "").upper()
    ordered = (_money(amounts.get("child_award_total_obligation")) or Decimal(0)) + (
        _money(amounts.get("grandchild_award_total_obligation")) or Decimal(0)
    )
    orders = int(amounts.get("child_award_count") or 0) + int(
        amounts.get("grandchild_award_count") or 0
    )
    ends = period.get("end_date")
    return {
        # "No ceiling" is reported as 0: that is the absence of a number, not $0.
        "ceiling": ceiling if ceiling and ceiling > 0 else None,
        "ordered": ordered,
        "orders": orders,
        "ends_at": date.fromisoformat(ends[:10]) if ends else None,
        "shared": True if "MULTIPLE" in how else False if "SINGLE" in how else None,
    }


def refresh(
    conn: psycopg.Connection, client: PoliteClient, *, limit: int = 500, max_age_days: int = 7
) -> tuple[dict, list[dict]]:
    """Fetch and store the detail of up to `limit` vehicles that are due.
    Returns (stats, raw snapshot lines)."""
    due = conn.execute(
        DUE_SQL,
        {"source": SOURCE, "root": load_taxonomy().root, "max_age": max_age_days, "limit": limit},
    ).fetchall()
    conn.commit()
    out = {"due": len(due), "updated": 0, "failed": 0, "with_ceiling": 0}
    lines: list[dict] = []
    for award_id, gid in due:
        try:
            detail = client.get(DETAIL_URL.format(gid))
            detail.raise_for_status()
            amounts = client.get(AMOUNTS_URL.format(gid))
            amounts.raise_for_status()
            detail_json, amounts_json = detail.json(), amounts.json()
            row = parse(detail_json, amounts_json)
        except Exception as e:  # one bad vehicle must not stop the rest
            log.error("vehicle %s failed: %s", gid, e)
            out["failed"] += 1
            continue
        lines.append(
            {
                "fetched_at": datetime.now(UTC).isoformat(),
                "source_id": gid,
                "detail": detail_json,
                "amounts": amounts_json,
            }
        )
        conn.execute(
            """UPDATE awards
               SET ceiling = %(ceiling)s, ordered = %(ordered)s, orders = %(orders)s,
                   ends_at = COALESCE(%(ends_at)s, ends_at), shared = %(shared)s,
                   detail_fetched_at = now()
               WHERE id = %(id)s""",
            {**row, "id": award_id},
        )
        conn.commit()
        out["updated"] += 1
        out["with_ceiling"] += row["ceiling"] is not None
    return out, lines


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--limit", type=int, default=500, help="max vehicles to look up this run")
    p.add_argument("--max-age-days", type=int, default=7, help="look a vehicle up again after")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    with connect() as conn, PoliteClient(min_interval=1.0) as client:
        out, lines = refresh(conn, client, limit=args.limit, max_age_days=args.max_age_days)
    if lines and not raw.snapshot_path(SNAPSHOT, date.today()).exists():
        out["snapshot"] = str(raw.write_snapshot(SNAPSHOT, date.today(), lines))
    stats.emit("vehicles", out)


if __name__ == "__main__":
    main()
