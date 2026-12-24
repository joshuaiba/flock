"""SAM.gov contract notices from the daily public extract.

GSA publishes every notice as one CSV (sam.gov > Data Services > Contract
Opportunities), free to download with no key and no request quota, and with
the full description. The Opportunities API has neither: 10 requests a day on
a personal key, and a separate request per description. So this source does
not use SAM_API_KEY at all.

  ContractOpportunitiesFullCSV.csv     active notices, about 230 MB, rebuilt nightly
  FY<yyyy>_archived_opportunities.csv  archived ones by fiscal year, rebuilt weekly

An award notice leaves the active file about 15 days after it is posted, so a
nightly run needs only that file and a catch-up reads the archives too. Files
are sorted newest first (checked 2026-12-24), so a read stops once it is
safely past the first day wanted instead of downloading a whole year.

Rows carry contracting officers' names, emails and phone numbers; those
columns are dropped here and reach neither the snapshot nor the database.
"""

from __future__ import annotations

import csv
import io
import logging
from collections.abc import Iterable, Iterator
from datetime import date

import httpx

from pipeline.http import user_agent

log = logging.getLogger(__name__)

SOURCE = "sam_opportunities"
BASE = "https://s3.amazonaws.com/falextracts/Contract%20Opportunities"
ACTIVE_URL = f"{BASE}/datagov/ContractOpportunitiesFullCSV.csv"
ARCHIVE_URL = BASE + "/Archived%20Data/FY{year}_archived_opportunities.csv"

DEFENSE = "DEPT OF DEFENSE"
# Extract column -> our name.
COLUMNS = {
    "NoticeId": "notice_id",
    "Title": "title",
    "Sol#": "solicitation_number",
    "Department/Ind.Agency": "department",
    "Sub-Tier": "subtier",
    "Office": "office",
    "PostedDate": "posted",
    "Type": "type",
    "ResponseDeadLine": "response_deadline",
    "NaicsCode": "naics",
    "AwardNumber": "award_number",
    "AwardDate": "award_date",
    "Award$": "award_amount",
    "Awardee": "awardee",
    "Link": "url",
    "Description": "description",
}
# Rows older than the cutoff to read before believing the file is sorted.
PAST_CUTOFF = 2000


def fiscal_year(day: date) -> int:
    return day.year + (day.month >= 10)


def urls(since: date, today: date, *, archives: bool) -> list[str]:
    years = range(fiscal_year(since), fiscal_year(today) + 1) if archives else ()
    return [ACTIVE_URL, *(ARCHIVE_URL.format(year=y) for y in years)]


class _Stream(io.RawIOBase):
    """A readable file over an iterator of byte chunks, for csv to parse as it arrives."""

    def __init__(self, chunks: Iterable[bytes]):
        self._chunks, self._left = iter(chunks), b""

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        while not self._left:
            try:
                self._left = next(self._chunks)
            except StopIteration:
                return 0
        n = min(len(buffer), len(self._left))
        buffer[:n], self._left = self._left[:n], self._left[n:]
        return n


def parse(chunks: Iterable[bytes], since: date) -> Iterator[dict]:
    """Defense notices posted on or after `since`, without contact columns."""
    csv.field_size_limit(10_000_000)
    # The extract is Windows-1252, not UTF-8.
    text = io.TextIOWrapper(
        io.BufferedReader(_Stream(chunks), 1 << 20), encoding="cp1252", errors="replace", newline=""
    )
    reader = csv.DictReader(text)
    if missing := set(COLUMNS) - set(reader.fieldnames or ()):
        raise ValueError(f"SAM.gov extract has no column {', '.join(sorted(missing))}")
    cutoff, older = since.isoformat(), 0
    for row in reader:
        if (row["PostedDate"] or "")[:10] < cutoff:
            older += 1
            if older >= PAST_CUTOFF:
                return
            continue
        older = 0
        if row["Department/Ind.Agency"] == DEFENSE:
            yield {ours: (row[theirs] or "").strip() for theirs, ours in COLUMNS.items()}


def fetch(url: str, since: date, transport: httpx.BaseTransport | None = None) -> Iterator[dict]:
    """Stream one extract. PoliteClient reads whole responses, so this opens its
    own connection, with the same User-Agent; it is one request per file."""
    with (
        httpx.Client(
            headers={"User-Agent": user_agent()}, timeout=120, transport=transport
        ) as client,
        client.stream("GET", url) as resp,
    ):
        resp.raise_for_status()
        log.info("%s, updated %s", url.rsplit("/", 1)[1], resp.headers.get("last-modified"))
        yield from parse(resp.iter_bytes(1 << 20), since)
