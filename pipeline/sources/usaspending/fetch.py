"""Fetch DoD contract awards and contract vehicles from USAspending.

API: POST https://api.usaspending.gov/api/v2/search/spending_by_award/
Contract: usaspending-api/usaspending_api/api_contracts/contracts/v2/search/spending_by_award.md

Two things are matched, each as its own query:
- `keywords`: autonomy terms, OR'd, matched against the award's text.
- `recipients`: companies whose business is uncrewed and autonomous systems
  (config/keywords.yaml). Their awards are fetched whatever the description
  says, because the largest ones never use a keyword: Anduril's biggest orders
  read "ROADRUNNER, ANVIL AND QUASAR PACKAGES" and "CUXS HARDWARE". The
  classifier still decides what is kept.

And two kinds of record:
- awards: contracts and orders (type codes A-D), which carry obligated dollars.
- vehicles: IDVs (IDIQs, BOAs, BPAs), which carry no dollars of their own but
  set the ceiling their orders are placed under. Their ceilings come from the
  award-detail endpoint, in vehicles.py.

Behavior verified against the live API (2026-11-09, 2026-12-05):
- `keywords` are OR'd; multi-word terms match as phrases. A list of
  `recipient_search_text` is OR'd too, and matches on the recipient's name.
- `limit` max is 100; pagination via `page` + `page_metadata.hasNext`.
- A query returns at most 10,000 rows: page 101 of 100 comes back empty with
  hasNext false and no error. So the lookback is cut into slices of SLICE_DAYS,
  each far below that, and a slice that reaches the cap is an error, never a
  silently short answer.
- A query naming too many recipients is refused with an immediate 503 (58
  names: always; 20: sometimes; 10: never). So the recipients are asked
  RECIPIENT_BATCH at a time.
- IDVs take the same fields; "Last Date to Order" is theirs alone.
- No documented rate limit, so we stay sequential at ~1 req/s with backoff.
- DoD procurement data is published ~90 days after signing (DoD's FPDS
  reporting delay), so the most recent ~90 days are nearly empty. The nightly
  run looks back LOOKBACK_DAYS (180) and relies on idempotent upserts to pick
  up late records; a backfill passes a longer lookback.
- `date_type: date_signed` matches the day an award was signed. Left out, the
  start date is compared with the award's latest action and the end date with
  its signing, so start = end = D matches the awards signed by D and changed
  since (2026-12-24: 920 + 577 = the 1,497 with any action in the lookback).
  Those are asked for too: a contract signed years ago that got money last
  month would otherwise never be fetched, or keep the amount it had.
- Other transaction agreements (OTAs) are not here. The type codes the API
  accepts are contracts, IDVs, grants, loans and other assistance; it refuses
  any for an OTA (2026-12-24).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime, timedelta

from pipeline.http import PoliteClient

log = logging.getLogger(__name__)

SOURCE = "usaspending"
URL = "https://api.usaspending.gov/api/v2/search/spending_by_award/"
LOOKBACK_DAYS = 180
SLICE_DAYS = 180  # one keyword query for awards covers at most this many days
WIDE_SLICE_DAYS = 366  # the other queries match far fewer rows a day
PAGE_SIZE = 100
RESULT_CAP = 10_000  # rows one query can return, however many match
KEYWORD_BATCH = 25  # keywords per query, so a long list stays as quick as a short one
RECIPIENT_BATCH = 8  # recipient names per query; the API refuses long lists
CONTRACT_TYPE_CODES = ["A", "B", "C", "D"]  # BPA call, purchase order, delivery order, definitive
# GWAC, IDC (and its three forms: requirements, IDIQ, definite quantity), FSS, BOA, BPA
VEHICLE_TYPE_CODES = [
    "IDV_A",
    "IDV_B",
    "IDV_B_A",
    "IDV_B_B",
    "IDV_B_C",
    "IDV_C",
    "IDV_D",
    "IDV_E",
]
TYPE_CODES = {"award": CONTRACT_TYPE_CODES, "vehicle": VEHICLE_TYPE_CODES}
FIELDS = [
    "Award ID",
    "generated_internal_id",
    "Recipient Name",
    "Recipient UEI",
    "recipient_id",
    "Awarding Agency",
    "Awarding Agency Code",
    "Awarding Sub Agency",
    "Awarding Sub Agency Code",
    "Award Amount",
    "Description",
    "Base Obligation Date",
    "Start Date",
    "End Date",
    "Last Date to Order",
    "Last Modified Date",
    "Contract Award Type",
    "NAICS",
    "PSC",
]


class SliceTooLarge(RuntimeError):
    """A query matched more rows than the API will return; its slice must shrink."""


def build_request(
    match: dict[str, list[str]],
    start: date,
    end: date,
    page: int,
    *,
    kind: str = "award",
    signed: bool = True,
) -> dict:
    """One page of one query. `match` is {"keywords": [...]} or
    {"recipient_search_text": [...]}; `kind` picks awards or vehicles. With
    `signed`, those signed from `start` to `end`; without, those signed by
    `end` whose latest action is on or after `start`."""
    period = {"start_date": start.isoformat(), "end_date": end.isoformat()}
    if signed:
        period["date_type"] = "date_signed"
    return {
        "filters": {
            "award_type_codes": TYPE_CODES[kind],
            "agencies": [{"type": "awarding", "tier": "toptier", "name": "Department of Defense"}],
            **match,
            "time_period": [period],
        },
        "fields": FIELDS,
        "limit": PAGE_SIZE,
        "page": page,
        "sort": "Base Obligation Date",
        "order": "desc",
    }


def slices(start: date, end: date, days: int = SLICE_DAYS) -> list[tuple[date, date]]:
    """[start, end] cut into spans of at most `days` days, newest first, that
    neither overlap nor leave a day out."""
    out = []
    last = end
    while last >= start:
        first = max(start, last - timedelta(days=days))
        out.append((first, last))
        last = first - timedelta(days=1)
    return out


def _pages(
    client: PoliteClient,
    match: dict[str, list[str]],
    kind: str,
    start: date,
    end: date,
    max_pages: int | None,
    signed: bool,
) -> Iterator[dict]:
    page = 1
    while True:
        resp = client.post(
            URL, json=build_request(match, start, end, page, kind=kind, signed=signed)
        )
        resp.raise_for_status()
        body = resp.json()
        fetched_at = datetime.now(UTC).isoformat()
        for rec in body["results"]:
            yield {
                "fetched_at": fetched_at,
                "page": page,
                "window": [start.isoformat(), end.isoformat()],
                "kind": kind,
                "match": next(iter(match)),
                "record": rec,
            }
        if not body.get("page_metadata", {}).get("hasNext"):
            return
        if max_pages is not None and page >= max_pages:
            return
        if page * PAGE_SIZE >= RESULT_CAP:
            raise SliceTooLarge(
                f"{kind} {next(iter(match))} {start}..{end}: more than {RESULT_CAP} rows match;"
                " shorten SLICE_DAYS"
            )
        page += 1


def fetch(
    client: PoliteClient,
    keywords: Sequence[str],
    *,
    recipients: Sequence[str] = (),
    vehicles: bool = True,
    today: date | None = None,
    lookback_days: int = LOOKBACK_DAYS,
    carry_in: bool = True,
    max_pages: int | None = None,
) -> Iterator[dict]:
    """Yield raw snapshot lines: {fetched_at, page, window, kind, match, record}.

    Awards first, then vehicles; for each, the keyword queries (KEYWORD_BATCH
    terms each) and then the recipient queries (RECIPIENT_BATCH names each),
    slice by slice from the newest. With `carry_in`, last come the older ones
    that changed since the lookback began (their `window` is that one day,
    twice). A record matched twice is yielded twice: normalize() keeps the
    first."""
    end = today or date.today()
    start = end - timedelta(days=lookback_days)
    matches: list[dict[str, list[str]]] = [
        {field: list(terms[i : i + size])}
        for field, terms, size in (
            ("keywords", keywords, KEYWORD_BATCH),
            ("recipient_search_text", recipients, RECIPIENT_BATCH),
        )
        for i in range(0, len(terms), size)
    ]
    for kind in ("award", "vehicle") if vehicles else ("award",):
        counts: dict[str, int] = {}
        for match in matches:
            by = next(iter(match))
            days = SLICE_DAYS if kind == "award" and by == "keywords" else WIDE_SLICE_DAYS
            spans = [(first, last, True) for first, last in slices(start, end, days)]
            if carry_in:
                spans.append((start, start, False))
            for first, last, signed in spans:
                for line in _pages(client, match, kind, first, last, max_pages, signed):
                    counts[by] = counts.get(by, 0) + 1
                    yield line
        for by, n in counts.items():
            log.info("%s by %s: %d rows", kind, by, n)
