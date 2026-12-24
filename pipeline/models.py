"""Normalized records produced by sources and consumed by the loader.

These mirror migrations/ but reference related organizations by value
(OrgRef) rather than by database id; the loader resolves them to ids.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field


class OrgRef(BaseModel):
    source: str
    source_id: str
    canonical_name: str
    kind: Literal["company", "agency", "office"]
    uei: str | None = None
    aliases: list[str] = Field(default_factory=list)
    parent: OrgRef | None = None  # loader writes an (org, part_of, parent) edge


class AwardRecord(BaseModel):
    source: str
    source_id: str
    fetched_at: datetime
    # "vehicle": an IDIQ, BOA or BPA. It obligates nothing itself (amount is
    # None) and sets the ceiling its orders are placed under.
    kind: Literal["award", "vehicle"] = "award"
    recipient: OrgRef | None = None
    agency: OrgRef | None = None
    amount: Decimal | None = None
    signed_at: date | None = None
    ends_at: date | None = None  # a vehicle's last day to order
    description: str | None = None
    url: str | None = None
    # All awardees; the loader writes (award, awarded_to, org) edges for each.
    # `recipient` is set only when there is exactly one.
    awardees: list[OrgRef] = Field(default_factory=list)
    # For prose-extracted awards: source paragraph + validated LLM output.
    raw_text: str | None = None
    extraction: dict | None = None
    extraction_model: str | None = None


class TransactionRecord(BaseModel):
    """One action on an award: the base award or a modification."""

    source: str
    source_id: str
    action_date: date
    amount: Decimal  # dollars obligated by this action; negative when it takes money back
    modification: str | None = None
    action_type: str | None = None
