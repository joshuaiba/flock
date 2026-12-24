"""SAM.gov notices: solicitations -> opportunities, award notices -> announced_awards.

    uv run --env-file .env python -m pipeline.sources.sam_opportunities.run              # nightly
    uv run --env-file .env python -m pipeline.sources.sam_opportunities.run --catch-up   # 120 days
    ... --dry-run     fetch and count, write nothing to the database

No key, no quota and no model: the extract is structured. Solicitations are
judged by the classifier afterwards, like any other text.
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from collections import Counter
from datetime import UTC, date, datetime, timedelta

import psycopg

from pipeline import raw, stats
from pipeline.db import connect
from pipeline.load.postgres import LoadStats
from pipeline.sources.announced import load
from pipeline.sources.sam_opportunities import fetch, normalize

log = logging.getLogger(__name__)

NIGHTLY_DAYS = 10  # award notices stay in the active file about 15 days
CATCH_UP_DAYS = 120


def windows_follow_solicitations(conn: psycopg.Connection) -> bool:
    """Whether the signal windows still end on the newest record of any kind.

    Migration 009 ends every window on the newest award *or solicitation*.
    Solicitations are current and awards are 90 days behind, so loading them
    under that rule empties the 30 and 90-day award windows on the Forum. They
    are held back until signal_meta takes its day from awards alone."""
    row = conn.execute(
        "SELECT pg_get_viewdef(to_regclass('signal_meta')) WHERE to_regclass('signal_meta')"
        " IS NOT NULL"
    ).fetchone()
    as_of = row[0].split("AS as_of")[0] if row and row[0] else ""
    return bool(re.search(r"\bautonomy_opportunities\b", as_of))


def load_opportunities(
    conn: psycopg.Connection, items: list[normalize.Opportunity], fetched_at: datetime
) -> LoadStats:
    """Idempotent upserts. The agency is linked when we already hold it."""
    st = LoadStats()
    with conn.transaction():
        agencies = dict(
            conn.execute(
                "SELECT canonical_name, min(COALESCE(merged_into, id)) FROM organizations"
                " WHERE kind = 'agency' GROUP BY 1"
            ).fetchall()
        )
        for o in items:
            (inserted,) = conn.execute(
                """INSERT INTO opportunities (title, description, agency_id, posted_at, closes_at,
                                              url, source, source_id, fetched_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (source, source_id) DO UPDATE SET
                       title = EXCLUDED.title, description = EXCLUDED.description,
                       agency_id = COALESCE(EXCLUDED.agency_id, opportunities.agency_id),
                       posted_at = LEAST(opportunities.posted_at, EXCLUDED.posted_at),
                       closes_at = EXCLUDED.closes_at, url = EXCLUDED.url,
                       fetched_at = EXCLUDED.fetched_at
                   RETURNING (xmax = 0)""",
                (
                    o.title,
                    o.description,
                    agencies.get(o.agency_name),
                    o.posted_at,
                    o.closes_at,
                    o.url,
                    fetch.SOURCE,
                    o.source_id,
                    fetched_at,
                ),
            ).fetchone()
            st.record("opportunities", inserted)
    return st


def fetch_lines(since: date, today: date, archives: bool, counts: Counter) -> list[dict]:
    """Every relevant notice once; a notice can be in both kinds of file."""
    lines: dict[str, dict] = {}
    for url in fetch.urls(since, today, archives=archives):
        for line in fetch.fetch(url, since):
            counts["notices.defense"] += 1
            if normalize.relevant(line):
                lines.setdefault(line["notice_id"], line)
    counts["notices.kept"] = len(lines)
    return list(lines.values())


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--catch-up", action="store_true", help=f"the last {CATCH_UP_DAYS} days")
    p.add_argument("--days", type=int, help="how far back to look")
    p.add_argument("--dry-run", action="store_true", help="write nothing to the database")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    today, counts = date.today(), Counter()
    days = args.days or (CATCH_UP_DAYS if args.catch_up else NIGHTLY_DAYS)
    since = today - timedelta(days=days)
    # A longer look back is a different snapshot from the same day's nightly one.
    source = fetch.SOURCE if days <= NIGHTLY_DAYS else f"{fetch.SOURCE}-{days}d"
    path = raw.snapshot_path(source, today)
    if path.exists():
        log.info("reusing existing snapshot %s", path)
        lines = list(raw.read_snapshot(path))
    else:
        lines = fetch_lines(since, today, days > NIGHTLY_DAYS, counts)
        raw.write_snapshot(source, today, lines)

    now = datetime.now(UTC)
    opportunities = normalize.opportunities(lines)
    awards = normalize.award_notices(lines, now)
    out: dict = {
        "since": since.isoformat(),
        "solicitations": len(opportunities),
        "award_notices": len(awards),
        **counts,
    }
    if not args.dry_run:
        with connect() as conn:
            if windows_follow_solicitations(conn):
                log.error("solicitations not loaded: signal_meta still takes its day from them")
                out["solicitations.held"] = "signal windows would end on solicitations"
            else:
                out.update(load_opportunities(conn, opportunities, now))
            out.update(load.load(conn, awards))
            out.update(load.reconcile(conn))
    stats.emit(fetch.SOURCE, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
