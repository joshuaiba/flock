"""Store announced contracts, and work out which are duplicates or superseded.

Nothing here writes to `awards` or creates an organization. A company name is
linked to an organization only when it equals a name we already hold, so press
spellings and one-off suppliers never become rows of their own.

`reconcile` runs after every load, over everything recent:

1. Duplicates. The same contract can be in DoD's announcement, a SAM.gov
   notice and several articles. Two rows are one contract when they share a
   contract number (for modifications and vehicles the value must agree too:
   one contract is modified many times and one vehicle has many orders), or,
   when at least one has no number, when they share a company and an agency and
   their values agree: within 60 days for the same figure, within 30 for one
   the press rounded by up to 2% ("nearly $16 million").
   The best source is kept: DoD's text, then SAM.gov, then the press, the
   earliest first.
2. Superseded. USAspending's record is matched by contract number (its id
   holds the PIID); failing a number, by company, agency, value within 2% and
   a signing date near the announcement. A modification, or an order announced
   under the number of an older contract, is only linked to that contract's
   record (award_id), not superseded: the record does not include it yet.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

import psycopg

from pipeline.load.postgres import LoadStats
from pipeline.resolve.candidates import normalize_name
from pipeline.sources.announced import facts
from pipeline.sources.announced.models import AnnouncedAward
from pipeline.sources.announced.normalize import Origin

ROUNDING = 0.02
SAME_NUMBER_DAYS = 60
SAME_VALUE_DAYS = 30
RECONCILE_DAYS = 240
ANY_AGENCY = "Department of Defense"  # "the Pentagon": it may be any of them
# Lower is better. Anything not listed is press.
SOURCE_RANK = {"dod_contracts": 0, "clearancejobs": 0, "sam_opportunities": 1}
PRESS = 2


def rank(source: str) -> int:
    return SOURCE_RANK.get(source, PRESS)


# --- organizations ------------------------------------------------------------


class OrgIndex:
    """Live company rows by normalized name. Where several registrations carry
    one name (Lockheed Martin has a dozen), the one with the most award dollars."""

    def __init__(self, conn: psycopg.Connection):
        self._ids: dict[str, int] = {}
        for org_id, name, aliases in conn.execute(
            """SELECT o.id, o.canonical_name, o.aliases FROM organizations o
               LEFT JOIN LATERAL (SELECT sum(a.amount) AS dollars FROM awards a
                                  WHERE a.recipient_id = o.id) d ON true
               WHERE o.kind = 'company' AND o.merged_into IS NULL
               ORDER BY d.dollars DESC NULLS LAST, o.id"""
        ):
            for n in (name, *aliases):
                self._ids.setdefault(normalize_name(n), org_id)

    def find(self, name: str) -> int | None:
        # DoD writes divisions and states after a comma: "Lockheed Martin Corp.,
        # Missiles and Fire Control".
        for candidate in (name, name.split(",")[0]):
            for known in (facts.organization_name(candidate), candidate):
                if known and (org_id := self._ids.get(normalize_name(known))):
                    return org_id
        return None


# --- storing ------------------------------------------------------------------


def upsert(conn: psycopg.Connection, a: AnnouncedAward, orgs: OrgIndex, stats: LoadStats) -> int:
    row = a.model_dump(exclude={"companies"})
    columns = list(row)
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in columns if c not in ("source", "source_id"))
    announced_id, inserted = conn.execute(
        f"""INSERT INTO announced_awards ({", ".join(columns)})
            VALUES ({", ".join(f"%({c})s" for c in columns)})
            ON CONFLICT (source, source_id) DO UPDATE SET {updates}
            RETURNING id, (xmax = 0)""",
        row,
    ).fetchone()
    stats.record("announced_awards", inserted)
    conn.execute("DELETE FROM announced_award_companies WHERE announced_id = %s", (announced_id,))
    for i, name in enumerate(a.companies):
        org_id = orgs.find(name)
        stats["companies.matched" if org_id else "companies.unmatched"] += 1
        conn.execute(
            "INSERT INTO announced_award_companies VALUES (%s, %s, %s, %s)",
            (announced_id, i, name, org_id),
        )
    return announced_id


def load(conn: psycopg.Connection, awards: Iterable[AnnouncedAward]) -> LoadStats:
    stats = LoadStats()
    with conn.transaction():
        orgs = OrgIndex(conn)
        for a in awards:
            upsert(conn, a, orgs, stats)
    return stats


def load_article(
    conn: psycopg.Connection,
    origin: Origin,
    awards: list[AnnouncedAward],
    *,
    text_hash: str,
    complete: bool = True,
    orgs: OrgIndex,
    stats: LoadStats,
) -> None:
    """Store an article's awards and mark it read, in one transaction.

    Awards an earlier reading found and this one did not are removed. When part
    of the article could not be read (`complete` false), nothing is removed and
    no hash is kept, so the next run reads it again."""
    with conn.transaction():
        for a in awards:
            upsert(conn, a, orgs, stats)
        if complete:
            conn.execute(
                "DELETE FROM announced_awards WHERE source = %s AND article_key = %s"
                " AND NOT (source_id = ANY(%s))",
                (origin.source, origin.article_key, [a.source_id for a in awards]),
            )
        conn.execute(
            """INSERT INTO announced_articles
                   (url, title, published_on, text_hash, items, source, source_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (source, source_id) DO UPDATE SET
                   url = EXCLUDED.url, title = EXCLUDED.title, text_hash = EXCLUDED.text_hash,
                   items = EXCLUDED.items, fetched_at = now()""",
            (
                origin.url,
                origin.title,
                origin.published_on,
                text_hash if complete else "",
                len(awards),
                origin.source,
                origin.article_key,
            ),
        )


def read_articles(conn: psycopg.Connection) -> dict[str, str]:
    """source_id -> text_hash of every article already read."""
    return dict(conn.execute("SELECT source_id, text_hash FROM announced_articles").fetchall())


# --- duplicates and supersession ----------------------------------------------


@dataclass
class Row:
    id: int
    source: str
    article_key: str
    day: date
    value: Decimal | None
    is_modification: bool
    keys: frozenset[str]
    names: frozenset[str] = field(default_factory=frozenset)  # normalized names and org ids
    agency: str = ANY_AGENCY


def is_vehicle(key: str) -> bool:
    """A DoD number whose instrument letter is an IDIQ's (D), a BPA's (A) or a BOA's (G)."""
    return len(key) == 13 and key[8] in "DAG"


def same_contract(a: Row, b: Row) -> bool:
    if a.article_key == b.article_key and a.source == b.source:
        return False  # one article lists different contracts
    days = abs((a.day - b.day).days)
    # Only the press rounds: two official figures 1% apart are two contracts.
    tolerance = ROUNDING if PRESS in (rank(a.source), rank(b.source)) else 0.001
    close = (
        a.value is not None
        and b.value is not None
        and facts.same_value(a.value, b.value, tolerance)
    )
    if shared := a.keys & b.keys:
        # One number covers many changes, and many orders under a vehicle.
        one_action = not (a.is_modification or b.is_modification or any(map(is_vehicle, shared)))
        return (close or one_action) and days <= SAME_NUMBER_DAYS
    if a.keys and b.keys:
        return False  # two numbers, two contracts
    same_agency = a.agency == b.agency or ANY_AGENCY in (a.agency, b.agency)
    # The very same figure is remembered longer than a rounded one.
    exact = close and facts.same_value(a.value, b.value)
    within = days <= (SAME_NUMBER_DAYS if exact else SAME_VALUE_DAYS)
    return close and same_agency and bool(a.names & b.names) and within


def find_duplicates(rows: list[Row]) -> dict[int, int]:
    """{id: id of the better row for the same contract}. Links are one step long."""
    kept: list[Row] = []
    out: dict[int, int] = {}
    for row in sorted(rows, key=lambda r: (rank(r.source), r.day, r.id)):
        match = next((k for k in kept if same_contract(k, row)), None)
        if match:
            out[row.id] = match.id
        else:
            kept.append(row)
    return out


def _recent(conn: psycopg.Connection, since: date) -> list[Row]:
    names: dict[int, set[str]] = defaultdict(set)
    for announced_id, name, org_id in conn.execute(
        """SELECT c.announced_id, c.name, COALESCE(o.merged_into, o.id)
           FROM announced_award_companies c JOIN announced_awards a ON a.id = c.announced_id
           LEFT JOIN organizations o ON o.id = c.org_id WHERE a.announced_on >= %s""",
        (since,),
    ):
        names[announced_id].add(normalize_name(name.split(",")[0]))
        if org_id:
            names[announced_id].add(f"org:{org_id}")
    return [
        Row(i, source, article, day, value, mod, frozenset(keys), frozenset(names[i]), agency)
        for i, source, article, day, value, mod, keys, agency in conn.execute(
            """SELECT id, source, article_key, announced_on, value, is_modification, contract_keys,
                      agency_name
               FROM announced_awards WHERE announced_on >= %s""",
            (since,),
        ).fetchall()
    ]


# An award's PIID, from USAspending's id: CONT_AWD_<PIID>_9700_<parent PIID>_9700
# or CONT_IDV_<PIID>_9700.
_BY_NUMBER = """
UPDATE announced_awards x SET
    award_id = m.award_id,
    superseded_by = CASE WHEN NOT x.is_modification AND m.signed_at >= x.announced_on - 60
                         THEN m.award_id END
FROM (
    SELECT DISTINCT ON (n.id) n.id, a.id AS award_id, a.signed_at
    FROM announced_awards n
    JOIN awards a ON a.source = 'usaspending'
                 AND upper(split_part(a.source_id, '_', 3)) = ANY(n.contract_keys)
    WHERE n.announced_on >= %(since)s AND n.contract_keys <> '{}'
    ORDER BY n.id, a.signed_at DESC NULLS LAST, a.id
) m
WHERE m.id = x.id
"""
_BY_VALUE = """
UPDATE announced_awards x SET award_id = m.award_id, superseded_by = m.award_id
FROM (
    SELECT DISTINCT ON (n.id) n.id, a.id AS award_id
    FROM announced_awards n
    JOIN announced_award_companies c ON c.announced_id = n.id
    JOIN organizations o ON o.id = c.org_id
    JOIN organizations r ON r.kind = 'company'
                        AND (r.id = COALESCE(o.merged_into, o.id)
                             OR upper(r.canonical_name) = upper(o.canonical_name))
    JOIN awards a ON a.source = 'usaspending' AND a.recipient_id = r.id
    LEFT JOIN organizations g ON g.id = a.agency_id
    WHERE n.announced_on >= %(since)s AND n.contract_keys = '{}' AND NOT n.is_modification
      AND (n.agency_name = %(any_agency)s OR g.id IS NULL OR g.canonical_name = n.agency_name)
      AND a.signed_at BETWEEN n.announced_on - 45 AND n.announced_on + 10
      AND abs(COALESCE(a.ceiling, a.amount) - n.value) <= n.value * %(rounding)s
    ORDER BY n.id, abs(COALESCE(a.ceiling, a.amount) - n.value), a.id
) m
WHERE m.id = x.id
"""


def reconcile(conn: psycopg.Connection, today: date | None = None) -> dict[str, int]:
    since = (today or date.today()) - timedelta(days=RECONCILE_DAYS)
    with conn.transaction():
        conn.execute(
            "UPDATE announced_awards SET duplicate_of = NULL, award_id = NULL,"
            " superseded_by = NULL WHERE announced_on >= %s",
            (since,),
        )
        rows = _recent(conn, since)
        duplicates = find_duplicates(rows)
        for row_id, better in duplicates.items():
            conn.execute(
                "UPDATE announced_awards SET duplicate_of = %s WHERE id = %s", (better, row_id)
            )
        params = {"since": since, "rounding": ROUNDING, "any_agency": ANY_AGENCY}
        conn.execute(_BY_NUMBER, params)
        conn.execute(_BY_VALUE, params)
        # A contract told twice is superseded whichever telling had the number.
        conn.execute(
            """UPDATE announced_awards k SET superseded_by = d.superseded_by,
                      award_id = COALESCE(k.award_id, d.award_id)
               FROM announced_awards d
               WHERE d.duplicate_of = k.id AND d.superseded_by IS NOT NULL
                 AND k.superseded_by IS NULL AND NOT k.is_modification"""
        )
        current, superseded = conn.execute(
            "SELECT (SELECT count(*) FROM announced_current),"
            " (SELECT count(*) FROM announced_awards WHERE superseded_by IS NOT NULL)"
        ).fetchone()
    return {"duplicates": len(duplicates), "superseded": superseded, "current": current}
