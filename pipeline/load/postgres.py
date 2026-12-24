"""Idempotent upserts keyed on (source, source_id).

Every upsert uses `RETURNING (xmax = 0)`, which is true only when the row was
freshly inserted. That lets each run report how many rows were genuinely new.

Entity resolution keeps a merged organization's row and points it at the
surviving one (organizations.merged_into). upsert_org still upserts the row it
finds by (source, source_id), then returns the live row's id, so awards and
edges written by a reload land on the canonical organization instead of
undoing the merge.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime

import psycopg
from psycopg.types.json import Jsonb

from pipeline.models import AwardRecord, OrgRef, TransactionRecord


class LoadStats(Counter):
    """Counts like {'awards.inserted': 3, 'awards.updated': 1}."""

    def record(self, table: str, inserted: bool) -> None:
        self[f"{table}.{'inserted' if inserted else 'updated'}"] += 1

    def inserted(self, table: str) -> int:
        return self[f"{table}.inserted"]


def upsert_org(conn: psycopg.Connection, org: OrgRef, stats: LoadStats) -> int:
    parent_id = upsert_org(conn, org.parent, stats) if org.parent else None
    aliases = sorted({a for a in org.aliases if a and a != org.canonical_name})
    org_id, inserted, merged_into = conn.execute(
        """
        INSERT INTO organizations (canonical_name, uei, aliases, kind, source, source_id)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (source, source_id) DO UPDATE SET
            uei = COALESCE(EXCLUDED.uei, organizations.uei),
            -- keep the first-seen canonical name; remember new spellings as aliases
            aliases = ARRAY(
                SELECT DISTINCT a FROM unnest(
                    organizations.aliases || EXCLUDED.aliases || EXCLUDED.canonical_name
                ) AS a
                WHERE a <> organizations.canonical_name
                ORDER BY a
            ),
            fetched_at = now()
        RETURNING id, (xmax = 0), merged_into
        """,
        (
            org.canonical_name,
            (org.uei or "").strip() or None,  # never store a blank UEI
            aliases,
            org.kind,
            org.source,
            org.source_id,
        ),
    ).fetchone()
    stats.record("organizations", inserted)
    if merged_into is not None:
        org_id = _canonical_org(conn, merged_into, [org.canonical_name, *aliases])
    if parent_id is not None and parent_id != org_id:
        upsert_edge(
            conn,
            ("organization", org_id, "part_of", "organization", parent_id),
            source=org.source,
            stats=stats,
        )
    return org_id


def _canonical_org(conn: psycopg.Connection, org_id: int, names: list[str]) -> int:
    """Follow merged_into to the live row and remember `names` there as aliases."""
    for _ in range(20):  # merges keep chains one hop long; bounded against cycles
        nxt = conn.execute(
            "SELECT merged_into FROM organizations WHERE id = %s", (org_id,)
        ).fetchone()[0]
        if nxt is None:
            break
        org_id = nxt
    conn.execute(
        """
        UPDATE organizations SET aliases = ARRAY(
            SELECT DISTINCT a FROM unnest(aliases || %(names)s::text[]) AS a
            WHERE a <> canonical_name ORDER BY a
        )
        WHERE id = %(id)s AND NOT (%(names)s::text[] <@ (aliases || canonical_name))
        """,
        {"id": org_id, "names": [n for n in names if n]},
    )
    return org_id


def upsert_edge(
    conn: psycopg.Connection,
    edge: tuple[str, int, str, str, int],
    *,
    source: str,
    stats: LoadStats,
    evidence_url: str | None = None,
    confidence: float | None = None,
) -> int:
    src_type, src_id, rel, dst_type, dst_id = edge
    source_id = f"{src_type}:{src_id}:{rel}:{dst_type}:{dst_id}"
    edge_id, inserted = conn.execute(
        """
        INSERT INTO edges (src_type, src_id, rel, dst_type, dst_id, evidence_url, confidence,
                           source, source_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (source, source_id) DO UPDATE SET
            evidence_url = COALESCE(EXCLUDED.evidence_url, edges.evidence_url),
            confidence = COALESCE(EXCLUDED.confidence, edges.confidence),
            fetched_at = now()
        RETURNING id, (xmax = 0)
        """,
        (src_type, src_id, rel, dst_type, dst_id, evidence_url, confidence, source, source_id),
    ).fetchone()
    stats.record("edges", inserted)
    return edge_id


def upsert_award(conn: psycopg.Connection, award: AwardRecord, stats: LoadStats) -> int:
    recipient_id = upsert_org(conn, award.recipient, stats) if award.recipient else None
    agency_id = upsert_org(conn, award.agency, stats) if award.agency else None
    award_id, inserted = conn.execute(
        """
        INSERT INTO awards (recipient_id, agency_id, amount, signed_at, description, url,
                            raw_text, extraction, extraction_model,
                            source, source_id, fetched_at, kind, ends_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (source, source_id) DO UPDATE SET
            recipient_id = EXCLUDED.recipient_id,
            agency_id = EXCLUDED.agency_id,
            amount = EXCLUDED.amount,
            signed_at = EXCLUDED.signed_at,
            kind = EXCLUDED.kind,
            ends_at = COALESCE(EXCLUDED.ends_at, awards.ends_at),
            description = EXCLUDED.description,
            url = EXCLUDED.url,
            raw_text = COALESCE(EXCLUDED.raw_text, awards.raw_text),
            extraction = COALESCE(EXCLUDED.extraction, awards.extraction),
            extraction_model = COALESCE(EXCLUDED.extraction_model, awards.extraction_model),
            fetched_at = EXCLUDED.fetched_at
        RETURNING id, (xmax = 0)
        """,
        (
            recipient_id,
            agency_id,
            award.amount,
            award.signed_at,
            award.description,
            award.url,
            award.raw_text,
            Jsonb(award.extraction) if award.extraction is not None else None,
            award.extraction_model,
            award.source,
            award.source_id,
            award.fetched_at or datetime.now(UTC),
            award.kind,
            award.ends_at,
        ),
    ).fetchone()
    stats.record("awards", inserted)
    for org in award.awardees:
        org_id = upsert_org(conn, org, stats)
        upsert_edge(
            conn,
            ("award", award_id, "awarded_to", "organization", org_id),
            source=award.source,
            stats=stats,
            evidence_url=award.url,
        )
    return award_id


def load_awards(conn: psycopg.Connection, awards: Iterable[AwardRecord]) -> LoadStats:
    """Upsert awards (and their orgs/edges) in one transaction."""
    stats = LoadStats()
    with conn.transaction():
        for award in awards:
            upsert_award(conn, award, stats)
    return stats


def replace_transactions(
    conn: psycopg.Connection,
    award_id: int,
    transactions: Sequence[TransactionRecord],
    stats: LoadStats,
) -> None:
    """Make `transactions` the award's actions: upsert them, and drop any stored
    one the source no longer lists (it withdraws and re-files actions). Also
    notes the award's amount now, which is how a later change is noticed."""
    with conn.transaction():
        dropped = conn.execute(
            "DELETE FROM award_transactions WHERE award_id = %s AND NOT (source_id = ANY(%s))",
            (award_id, [t.source_id for t in transactions]),
        ).rowcount
        stats["award_transactions.deleted"] += dropped
        for t in transactions:
            (inserted,) = conn.execute(
                """
                INSERT INTO award_transactions (award_id, action_date, amount, modification,
                                                action_type, source, source_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (source, source_id) DO UPDATE SET
                    award_id = EXCLUDED.award_id,
                    action_date = EXCLUDED.action_date,
                    amount = EXCLUDED.amount,
                    modification = EXCLUDED.modification,
                    action_type = EXCLUDED.action_type,
                    fetched_at = now()
                RETURNING (xmax = 0)
                """,
                (
                    award_id,
                    t.action_date,
                    t.amount,
                    t.modification,
                    t.action_type,
                    t.source,
                    t.source_id,
                ),
            ).fetchone()
            stats.record("award_transactions", inserted)
        conn.execute(
            "UPDATE awards SET transactions_fetched_at = now(), transactions_amount = amount"
            " WHERE id = %s",
            (award_id,),
        )
