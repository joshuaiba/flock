"""An announced contract, as every announcement source hands it to the loader."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

ValueType = Literal["contract_value", "ceiling", "modification", "option", "obligated", "unstated"]


class AnnouncedAward(BaseModel):
    source: str
    source_id: str
    article_key: str  # the article or notice it was read from
    fetched_at: datetime
    announced_on: date
    awarded_on: date | None = None
    companies: list[str] = Field(min_length=1)
    value: Decimal | None = None
    value_type: ValueType
    agency_name: str
    description: str
    contract_number: str | None = None
    contract_keys: list[str] = Field(default_factory=list)
    is_modification: bool = False
    is_autonomy: bool = False
    evidence: str
    title: str | None = None
    url: str
    publisher: str
    extraction_model: str | None = None
