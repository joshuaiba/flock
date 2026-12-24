"""fetch -> raw snapshot -> normalize -> load, for USAspending.

uv run python -m pipeline.sources.usaspending.run [--lookback-days N] [--until DATE] [--no-load]

A lookback longer than CHUNK_DAYS (a backfill) is done in chunks of that many
days, newest first, each with a snapshot of its own and loaded before the next
is fetched. If it stops, run it again: on the same machine and day the finished
chunks are read from their snapshots; elsewhere, `--until` takes it up from the
day the last `chunk ... loaded` line names.
"""

from __future__ import annotations

import argparse
import logging
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from pipeline import config, raw, stats
from pipeline.db import connect
from pipeline.http import PoliteClient
from pipeline.load.postgres import load_awards
from pipeline.sources.usaspending import fetch, normalize

log = logging.getLogger(__name__)

CHUNK_DAYS = 365


def snapshot(
    start: date, end: date, *, today: date, carry_in: bool = True, nightly: bool = True
) -> tuple[Path, bool]:
    """The raw answers for awards signed from `start` to `end`, and whether they
    were fetched now. A backfill's chunks are kept apart from the nightly
    snapshot, so neither is mistaken for the other on the same day."""
    source = fetch.SOURCE if nightly else f"{fetch.SOURCE}-{start}-{end}"
    path = raw.snapshot_path(source, today)
    if path.exists():
        log.info("reusing existing snapshot %s", path)
        return path, False
    # A chunk is dozens of requests and keeps nothing until the last one
    # answers, so it waits out a bad few minutes (up to ~10) instead of failing.
    with PoliteClient(min_interval=1.0, max_retries=9) as client:
        lines = list(
            fetch.fetch(
                client,
                config.keywords(fetch.SOURCE),
                recipients=config.recipients(fetch.SOURCE),
                today=end,
                lookback_days=(end - start).days,
                carry_in=carry_in,
            )
        )
    return raw.write_snapshot(source, today, lines), True


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--lookback-days", type=int, default=fetch.LOOKBACK_DAYS)
    p.add_argument(
        "--until",
        type=date.fromisoformat,
        default=None,
        metavar="YYYY-MM-DD",
        help="last signing day to fetch, to take up a backfill (the lookback still counts"
        " back from today)",
    )
    p.add_argument("--no-load", action="store_true", help="fetch + snapshot only")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    today = date.today()
    first = today - timedelta(days=args.lookback_days)
    chunks = fetch.slices(first, args.until or today, CHUNK_DAYS)
    nightly = len(chunks) == 1 and args.until is None
    out: Counter = Counter()
    seen: set[str] = set()
    path, fetched = None, False
    for start, end in chunks:
        # Awards signed before the whole lookback and changed since come with the
        # oldest chunk; those signed inside it are in their own chunk.
        path, fetched = snapshot(start, end, today=today, carry_in=start == first, nightly=nightly)
        awards = list(normalize.normalize(raw.read_snapshot(path)))
        seen.update(a.source_id for a in awards)
        out["vehicles"] += sum(a.kind == "vehicle" for a in awards)
        if not args.no_load:
            with connect() as conn:
                out.update(load_awards(conn, awards))
        log.info(
            "chunk %s to %s %s: %d records",
            start,
            end,
            "fetched" if args.no_load else "loaded",
            len(awards),
        )
    stats.emit(
        "usaspending",
        {"snapshot": str(path), "fetched": fetched, "records": len(seen), **out},
    )


if __name__ == "__main__":
    main()
