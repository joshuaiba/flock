"""Each action on an award, with its own date and dollars, from USAspending.

    uv run python -m pipeline.sources.usaspending.transactions [--limit N] [--max-minutes M]

The search endpoint gives an award's obligations as one running total. The
windows need to know when each dollar was obligated: every action on the award
(the base award and its modifications) with its date, the dollars it obligated
(negative for a deobligation), its modification number and type. Two routes
give the same actions, under the same ids:

    POST /api/v2/transactions/            one award, answered at once
    POST /api/v2/download/transactions/   up to 500 awards by contract number,
                                          as a zipped CSV to collect minutes later

A few awards are asked one at a time. BULK_MIN or more go through the download,
BULK_SIZE to a file: a backfill is then about twenty downloads instead of
thousands of requests, some of which take the API half a minute. A download
matches the contract number alone, and an order written before 2018 can be
numbered just "0001", which matches thousands of others: those are always asked
one at a time, and so are the awards of a download that failed or left them out.

Only awards the classifier kept are looked up, so this runs after it. An award
is due when its actions were never fetched or its amount has changed since they
were; the largest go first. Each award or file is committed on its own, so a
run that stops (at --limit, at --max-minutes, or by a crash) loses nothing and
the next one carries on. Until an award's actions are loaded, all its dollars
count on the day it was signed (the award_obligations view, migrations/011).
"""

from __future__ import annotations

import argparse
import csv
import io
import logging
import time
import zipfile
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime
from decimal import Decimal

import psycopg

from pipeline import raw, stats
from pipeline.db import connect
from pipeline.extract.classifier import load_taxonomy
from pipeline.http import PoliteClient
from pipeline.load.postgres import LoadStats, replace_transactions
from pipeline.models import TransactionRecord
from pipeline.sources.usaspending.fetch import CONTRACT_TYPE_CODES, SOURCE

log = logging.getLogger(__name__)

API = "https://api.usaspending.gov/api/v2/"
SNAPSHOT = "usaspending_transactions"
PAGE_SIZE = 5000
BULK_MIN = 100
BULK_SIZE = 500
MIN_PIID = 13  # a full contract number; shorter ones are not unique
POLL_SECONDS = 10
DOWNLOAD_TIMEOUT = 1800  # seconds to wait for one file
# The earliest start date the API takes. Older actions are missing from a
# download, and the award then does not add up (see `unbalanced`).
EARLIEST = "2007-10-01"
CSV_COLUMNS = {  # download column -> the name /transactions/ uses
    "contract_award_unique_key": "award_id",
    "contract_transaction_unique_key": "id",
    "action_date": "action_date",
    "federal_action_obligation": "federal_action_obligation",
    "modification_number": "modification_number",
    "action_type_code": "action_type",
}
# This many awards failing one after another means the API is down, not that
# those awards are bad: stop, and leave the rest for the next run.
MAX_CONSECUTIVE_FAILURES = 5

DUE_SQL = """
SELECT a.id, a.source_id, a.amount
FROM awards a
WHERE a.kind = 'award' AND a.source = %(source)s
  AND EXISTS (
      SELECT 1 FROM taggings t JOIN tags g ON g.id = t.tag_id
      WHERE t.entity_type = 'award' AND t.entity_id = a.id AND g.slug = %(root)s
  )
  AND (a.transactions_fetched_at IS NULL OR a.transactions_amount IS DISTINCT FROM a.amount)
ORDER BY a.amount DESC NULLS LAST, a.id
"""


def fetch_award(client: PoliteClient, award_id: str) -> list[dict]:
    """Every action on one award, as the API gives them."""
    out: list[dict] = []
    page = 1
    while True:
        resp = client.post(
            API + "transactions/",
            json={
                "award_id": award_id,
                "limit": PAGE_SIZE,
                "page": page,
                "sort": "action_date",
                "order": "asc",
            },
        )
        resp.raise_for_status()
        body = resp.json()
        out += body["results"]
        if not body["page_metadata"]["hasNext"]:
            return out
        page += 1


def fetch_bulk(
    client: PoliteClient,
    award_ids: list[str],
    *,
    today: date,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, list[dict]]:
    """Every action on many awards, by award id, through one download."""
    resp = client.post(
        API + "download/transactions/",
        json={
            "filters": {
                "award_ids": sorted({piid(i) for i in award_ids}),
                "award_type_codes": CONTRACT_TYPE_CODES,
                "time_period": [{"start_date": EARLIEST, "end_date": today.isoformat()}],
            },
            "columns": list(CSV_COLUMNS),
            "file_format": "csv",
        },
    )
    resp.raise_for_status()
    name = resp.json()["file_name"]
    for _ in range(DOWNLOAD_TIMEOUT // POLL_SECONDS):
        sleep(POLL_SECONDS)
        resp = client.get(API + "download/status", params={"file_name": name})
        resp.raise_for_status()
        status = resp.json()
        if status["status"] == "finished":
            break
        if status["status"] == "failed":
            raise RuntimeError(f"download {name} failed: {status.get('message')}")
    else:
        raise TimeoutError(f"download {name} not ready after {DOWNLOAD_TIMEOUT}s")
    resp = client.get(status["file_url"])
    resp.raise_for_status()

    wanted = set(award_ids)
    out: dict[str, list[dict]] = {}
    with zipfile.ZipFile(io.BytesIO(resp.content)) as z:
        for member in z.namelist():
            if "PrimeTransactions" not in member:
                continue  # the subawards file that comes with it
            with z.open(member) as f:
                for line in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")):
                    row = {ours: line[theirs] or None for theirs, ours in CSV_COLUMNS.items()}
                    award = row.pop("award_id")
                    if award in wanted:  # not another award with the same number
                        out.setdefault(award, []).append({**row, "id": f"CONT_TX_{row['id']}"})
    return out


def piid(award_id: str) -> str:
    """The contract number in "CONT_AWD_<number>_<agency>_<parent>_<agency>"."""
    return award_id.split("_")[2]


def parse(rows: Iterable[dict]) -> list[TransactionRecord]:
    """The API's rows as records, each action once (a page boundary can repeat one)."""
    out: dict[str, TransactionRecord] = {}
    for r in rows:
        out[r["id"].upper()] = TransactionRecord(
            source=SOURCE,
            source_id=r["id"].upper(),
            action_date=date.fromisoformat(r["action_date"][:10]),
            amount=Decimal(str(r["federal_action_obligation"] or 0)),
            modification=r.get("modification_number"),
            action_type=r.get("action_type"),
        )
    return list(out.values())


def refresh(
    conn: psycopg.Connection,
    client: PoliteClient,
    *,
    limit: int = 10_000,
    max_seconds: float | None = None,
    today: date | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[dict, list[dict]]:
    """Fetch and store the actions of up to `limit` awards that are due.
    Returns (stats, raw snapshot lines)."""
    due = conn.execute(DUE_SQL, {"source": SOURCE, "root": load_taxonomy().root}).fetchall()
    conn.commit()
    started = clock()
    st = LoadStats()
    out: dict = {
        "due": len(due),
        "updated": 0,
        "failed": 0,
        "unbalanced": 0,
        "downloads": 0,
        "downloads_failed": 0,
    }
    lines: list[dict] = []

    def out_of_time() -> bool:
        if max_seconds is None or clock() - started < max_seconds:
            return False
        out["stopped"] = "time limit"
        return True

    def store(award: tuple, rows: list[dict]) -> None:
        award_id, gid, amount = award
        actions = parse(rows)
        replace_transactions(conn, award_id, actions, st)
        lines.append({"fetched_at": datetime.now(UTC).isoformat(), "award": gid, "results": rows})
        out["updated"] += 1
        total = sum((t.amount for t in actions), Decimal(0))
        if amount is not None and total != amount:
            # The award changed upstream since we last read it, and the difference
            # counts on the day it was signed until the nightly search re-reads it.
            log.debug("%s: actions add up to %s, the award says %s", gid, total, amount)
            out["unbalanced"] += 1

    singles = due[:limit]
    bulk = [a for a in singles if len(piid(a[1])) >= MIN_PIID]
    if len(bulk) >= BULK_MIN:
        left_out = []
        for i in range(0, len(bulk), BULK_SIZE):
            if out_of_time():
                break
            batch = bulk[i : i + BULK_SIZE]
            try:
                found = fetch_bulk(
                    client, [a[1] for a in batch], today=today or date.today(), sleep=sleep
                )
            except Exception as e:  # ask for them one at a time, while there is time
                log.error("download of %d awards failed: %s", len(batch), e)
                out["downloads_failed"] += 1
                left_out += batch
                continue
            out["downloads"] += 1
            with conn.transaction():
                for award in batch:
                    if rows := found.get(award[1]):
                        store(award, rows)
                    else:
                        left_out.append(award)
            conn.commit()
            log.info("%d of %d awards", out["updated"], len(singles))
        singles = [a for a in singles if len(piid(a[1])) < MIN_PIID] + left_out

    failures = 0
    for award in singles:
        if "stopped" in out or out_of_time():
            break
        try:
            store(award, fetch_award(client, award[1]))
        except Exception as e:  # one bad award must not stop the rest
            conn.rollback()
            log.error("transactions of %s failed: %s", award[1], e)
            out["failed"] += 1
            failures += 1
            if failures >= MAX_CONSECUTIVE_FAILURES:
                out["stopped"] = f"{failures} awards in a row failed"
            continue
        failures = 0
        conn.commit()
    out["left"] = len(due) - out["updated"]
    return {**out, **st}, lines


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--limit", type=int, default=10_000, help="max awards to look up this run")
    p.add_argument(
        "--max-minutes",
        type=float,
        default=60,
        help="start nothing new after this long; what is left waits for the next run",
    )
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # a line per request is thousands
    with connect() as conn, PoliteClient(min_interval=1.0) as client:
        out, lines = refresh(
            conn,
            client,
            limit=args.limit,
            max_seconds=args.max_minutes * 60,
        )
    if lines and not raw.snapshot_path(SNAPSHOT, date.today()).exists():
        out["snapshot"] = str(raw.write_snapshot(SNAPSHOT, date.today(), lines))
    stats.emit("transactions", out)


if __name__ == "__main__":
    main()
