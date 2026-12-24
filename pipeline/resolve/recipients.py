"""What USAspending knows about one registration (UEI): its legal name, its
address and its parent companies. Deterministic, free, no key.

    profile = recipients.Lookups(cache_conn, http, limit=100).get("KC3CH2MSK7Q3")

Usually one request per UEI, cached in http_cache for 30 days. A UEI can
have a record as a child ("C"), standalone ("R") and as a parent ("P"); the
child record is preferred because it is the one that lists every parent the
registration has had. `parents` includes past ones (a company bought twice
lists all three owners) and the company itself; parent_uei is the one USAspending
puts first, which is not always the current one.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field

import httpx
import psycopg

from pipeline.agents.run_log import redact
from pipeline.http import PoliteClient
from pipeline.resolve import http_cache
from pipeline.resolve.tools import (
    USASPENDING_DETAIL_URL,
    USASPENDING_PAGE_URL,
    _address_line,
)

LEVELS = ("C", "R", "P")  # child, standalone, parent: the first that exists is used


class LookupFailed(Exception):
    """USAspending could not answer; says nothing about the company."""


@dataclass(frozen=True)
class Profile:
    uei: str
    name: str
    url: str  # the recipient's page on usaspending.gov
    parent_uei: str | None = None  # the first listed; may be the company itself
    parent_name: str | None = None
    parents: tuple[tuple[str, str], ...] = ()  # (uei, name) of every parent, past and present
    address: str | None = None
    state: str | None = None
    alternate_names: tuple[str, ...] = field(default=(), compare=False)

    @property
    def parent_ueis(self) -> frozenset[str]:
        return frozenset(uei for uei, _ in self.parents)


def _text(value) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def parse(uei: str, body: dict) -> Profile:
    loc = body.get("location") if isinstance(body.get("location"), dict) else {}
    raw = body.get("parents") if isinstance(body.get("parents"), list) else []
    parents = {
        p["parent_uei"].strip().upper(): _text(p.get("parent_name")) or ""
        for p in raw
        if isinstance(p, dict) and _text(p.get("parent_uei"))
    }
    parent_uei = _text(body.get("parent_uei"))
    parent_uei = parent_uei.upper() if parent_uei else None
    parent_name = _text(body.get("parent_name"))
    if parent_uei:
        parents.setdefault(parent_uei, parent_name or "")
    alternates = body.get("alternate_names")
    return Profile(
        uei=uei,
        name=_text(body.get("name")) or "",
        url=USASPENDING_PAGE_URL.format(body.get("recipient_id")),
        parent_uei=parent_uei,
        parent_name=parent_name,
        parents=tuple(sorted(parents.items())),
        address=_address_line(
            loc.get("address_line1"),
            loc.get("address_line2"),
            loc.get("city_name"),
            loc.get("state_code"),
            loc.get("zip"),
        ),
        state=_text(loc.get("state_code")),
        alternate_names=tuple(
            a for a in (alternates if isinstance(alternates, list) else []) if isinstance(a, str)
        ),
    )


def recipient_hash(uei: str) -> str:
    """USAspending's recipient id for a UEI, without its level suffix.

    It is the MD5 of "UEI-<uei>" written as a UUID (their recipient_hash;
    checked against the live search on 2026-12-24). Deriving it saves the
    recipient search, which takes about nine seconds a call."""
    return str(uuid.UUID(hashlib.md5(f"UEI-{uei}".encode()).hexdigest()))


class Lookups:
    """Profiles by UEI for one pass, sending at most `limit` requests.

    Cached answers are free and always served. Once the limit is reached, or
    USAspending has failed MAX_FAILURES times in a row, an uncached UEI raises
    LookupFailed without a request: the pass works with what it has, and the
    next night's asks for the rest.
    """

    MAX_FAILURES = 3

    def __init__(self, conn: psycopg.Connection, http: PoliteClient, *, limit: int):
        self.conn, self.http, self.limit = conn, http, limit
        self.sent = 0
        self._failures = 0
        self._seen: dict[str, Profile | None] = {}

    def _page(self, url: str) -> dict | None:
        """The recipient page's JSON; None if there is no such record."""
        resp = http_cache.cached(self.conn, "GET", url)
        if resp is None:
            if self.sent >= self.limit:
                raise LookupFailed(f"this pass's limit of {self.limit} lookups is reached")
            if self._failures >= self.MAX_FAILURES:
                raise LookupFailed("USAspending is not answering")
            self.sent += 1
            try:
                resp = http_cache.cached_request(self.conn, self.http, "GET", url)
            except httpx.HTTPError as e:
                self._failures += 1
                raise LookupFailed(f"{type(e).__name__}: {redact(str(e))}") from e
        if resp.status == 404:
            self._failures = 0
            return None
        if resp.status != 200 or not isinstance(resp.body, dict):
            self._failures += 1
            raise LookupFailed(f"USAspending returned HTTP {resp.status}")
        self._failures = 0
        return resp.body

    def get(self, uei: str) -> Profile | None:
        """The profile of a UEI; None if USAspending has no such recipient.
        Raises LookupFailed when it could not be asked."""
        if uei not in self._seen:
            base, found = recipient_hash(uei), None
            for level in LEVELS:
                body = self._page(USASPENDING_DETAIL_URL.format(f"{base}-{level}"))
                if body is not None:
                    found = parse(uei, body)
                    break
            self._seen[uei] = found
        return self._seen[uei]
