"""Schema and instructions for finding newly announced contracts in a news article.

One article can report several contracts, or none. What the model returns is
checked against the article afterwards (pipeline.sources.announced.normalize):
a company, value or agency the text does not state costs the item, so the
model is told to copy and not to infer.

DoD's own announcement paragraphs use pipeline.extract.contract_announcement.
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field


class ReportedAward(BaseModel):
    companies: list[str] = Field(
        description="Every company that received this contract, named as the article names it."
    )
    kind: Literal[
        "contract",
        "order",
        "modification",
        "option",
        "other_transaction",
        "funding_round",
        "loan_or_investment",
        "acquisition",
        "subcontract",
        "foreign_military_sale",
        "other",
    ] = Field(
        description="What it is. 'contract', 'order', 'modification', 'option' and "
        "'other_transaction' (an OTA agreement) are government contracts. Money raised from "
        "investors, loans, company purchases and work for another company are not."
    )
    status: Literal["awarded", "planned", "background"] = Field(
        description="'awarded': this award is the news being reported. 'planned': expected, "
        "requested, competed for or proposed, not yet awarded. 'background': an older contract "
        "mentioned for context."
    )
    buyer_is_us_defense: bool = Field(
        description="True if the customer is the US Department of Defense (War) or one of its "
        "services, commands or agencies."
    )
    agency: str | None = Field(description="The buying service, command or agency, as written.")
    value_usd: float | None = Field(
        description="Dollar value of this award as a plain number; null if the article gives none."
    )
    value_type: Literal["contract_value", "ceiling", "modification", "option", "obligated"] = Field(
        description="'ceiling' if the value is a maximum ('up to', 'worth as much as', IDIQ); "
        "'modification' or 'option' if it is the value of that change only; 'obligated' only if "
        "the article says the money was obligated; otherwise 'contract_value'."
    )
    awarded_on: date | None = Field(
        description="Day of the award (ISO 8601), only if the article states the date."
    )
    contract_number: str | None = Field(description="Contract number as written, else null.")
    description: str = Field(
        description="One plain sentence, in your own words: what is being bought or done."
    )
    quote: str = Field(
        description="The one sentence of the article that states the award and its value, copied "
        "exactly, character for character."
    )


class ReportedAwards(BaseModel):
    awards: list[ReportedAward] = Field(
        description="Each award the article reports. Empty if it reports none."
    )


INSTRUCTIONS = """\
You find US defense contract awards reported in a news article or press release.
List each contract the article reports as awarded. Copy names, numbers and the
quote from the text; use null for anything it does not state, and never add
what you know from elsewhere. If one award is split between several companies
and only the total is given, list it once with all of them. Give a contract one
entry, with its full value: its base period or first order is not a second
award. An award from months before the article is background. A company's total
sales, a program's budget, a unit price and a company's valuation are not
contract values."""
