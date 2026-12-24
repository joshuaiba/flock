"""Extracted announcements -> AnnouncedAward, keeping only what the text supports.

Two shapes come in: ContractAnnouncement (one DoD announcement paragraph) and
ReportedAward (one award in a news article). For both, an item is dropped when
its company, its dollar value or its agency is not in the text. A contract
number or date that is not in the text is only blanked.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from pipeline.extract.announced_award import ReportedAward
from pipeline.extract.contract_announcement import ContractAnnouncement
from pipeline.sources.announced import facts
from pipeline.sources.announced.models import AnnouncedAward

CONTRACT_KINDS = {"contract", "order", "modification", "option", "other_transaction"}


@dataclass(frozen=True)
class Origin:
    """Where a text came from, the same for every award in it."""

    source: str
    article_key: str
    url: str
    title: str
    publisher: str
    published_on: date
    fetched_at: datetime
    model: str


@dataclass(frozen=True)
class DodParagraph:
    text: str
    section: str | None  # "ARMY"

    @property
    def key(self) -> str:
        return hashlib.md5(self.text.encode()).hexdigest()[:10]


def dod_paragraphs(html: str) -> list[DodParagraph]:
    """The contract paragraphs of a reprinted DoD announcement: headings name the
    service, and a paragraph with no dollar amount is not a contract."""
    out: list[DodParagraph] = []
    section = None
    for tag, text in facts.html_blocks(html):
        heading = tag.startswith("h") or (text == text.upper() and len(text) < 100)
        if heading and not facts.amounts(text):
            section = text
        elif tag == "p" and facts.amounts(text) and re.search(r"\b(award|modif|contract)", text):
            out.append(DodParagraph(text=text, section=section))
    return out


def is_ours(companies: list[str], text: str) -> bool:
    return facts.is_autonomy_text(text) or any(map(facts.is_watched, companies))


def _is_autonomy(companies: list[str], text: str) -> bool:
    """What is bought says so, or everyone who won builds only uncrewed systems:
    one drone maker among 58 winners does not make an engine contract ours."""
    return facts.is_autonomy_text(text) or all(map(facts.is_pure_play, companies))


def from_dod_paragraph(
    para: DodParagraph, ext: ContractAnnouncement, origin: Origin, counts: Counter
) -> AnnouncedAward | None:
    """One announcement paragraph, or None if it is not ours or not supported."""
    companies = [a.contractor.strip(" *") for a in ext.awardees]
    companies = facts.distinct_companies([c for c in companies if facts.mentions(para.text, c)])
    if not companies:
        counts["dropped.company_not_in_text"] += 1
        return None
    value = Decimal(str(ext.amount_usd)) if ext.amount_usd else None
    evidence = facts.evidence_for(para.text, value) if value else None
    if evidence is None:
        counts["dropped.value_not_in_text"] += 1
        return None
    # The section heading is DoD's own statement of who is buying.
    section = para.section.title() if para.section else None
    agency = facts.agency(section) or section or facts.agency(para.text)
    if agency is None:
        counts["dropped.no_agency"] += 1
        return None
    is_order, order_number = facts.awarded_order(para.text)
    if ext.is_modification:
        value_type = "modification"
    elif is_order:
        value_type = "ceiling" if "not-to-exceed" in evidence.lower() else "contract_value"
    elif ext.amount_type == "ceiling" or facts.says_ceiling(evidence):
        value_type = "ceiling"
    else:
        # DoD's headline figure is the contract's value. What was obligated is
        # a separate, usually smaller, sum further down.
        value_type = "contract_value"
    if order_number and (is_order or ext.is_modification):
        numbers: list[str | None] = [order_number]
    else:
        numbers = [ext.contract_number, *(a.contract_number for a in ext.awardees)]
    numbers = [n for n in (facts.number_in_text(para.text, n) for n in numbers) if n]
    return AnnouncedAward(
        source=origin.source,
        source_id=f"{origin.article_key}:{para.key}",
        article_key=origin.article_key,
        fetched_at=origin.fetched_at,
        announced_on=origin.published_on,
        companies=companies,
        value=value,
        value_type=value_type,
        agency_name=agency,
        description=facts.clean(ext.description),
        contract_number=numbers[0] if numbers else None,
        contract_keys=sorted({facts.contract_key(n) for n in numbers}),
        is_modification=ext.is_modification,
        is_autonomy=_is_autonomy(companies, para.text),
        evidence=evidence,
        title=origin.title,
        url=origin.url,
        publisher=origin.publisher,
        extraction_model=origin.model,
    )


def from_report(
    item: ReportedAward, text: str, origin: Origin, counts: Counter
) -> AnnouncedAward | None:
    """One award reported in an article, or None if it is not a new US defense
    contract of ours or the article does not support it."""
    if item.kind not in CONTRACT_KINDS:
        counts[f"skipped.{item.kind}"] += 1
        return None
    if item.status != "awarded" or not item.buyer_is_us_defense:
        counts["skipped.not_a_new_defense_award"] += 1
        return None
    companies = facts.distinct_companies(item.companies)
    if not companies or not all(facts.mentions(text, c) for c in companies):
        counts["dropped.company_not_in_text"] += 1
        return None
    value = Decimal(str(item.value_usd)) if item.value_usd else None
    evidence = facts.evidence_for(text, value, item.quote) if value else None
    if evidence is None:
        counts["dropped.value_not_in_text"] += 1
        return None
    if facts.is_old_news(evidence, origin.published_on):
        counts["skipped.old_news"] += 1
        return None
    agency = facts.agency(item.agency)
    if agency is None or not facts.agency_stated(text, agency):
        counts["dropped.no_agency"] += 1
        return None
    subject = f"{item.description} {evidence}"
    if not is_ours(companies, subject):
        counts["skipped.not_ours"] += 1
        return None
    value_type = item.value_type
    if value_type == "obligated" and "obligat" not in evidence.lower():
        value_type = "contract_value"
    if value_type == "contract_value" and facts.says_ceiling(evidence, value):
        value_type = "ceiling"
    number = facts.number_in_text(text, item.contract_number)
    day = facts.date_in_text(text, item.awarded_on, origin.published_on)
    key = hashlib.md5(f"{sorted(companies)}|{value}".encode()).hexdigest()[:10]
    return AnnouncedAward(
        source=origin.source,
        source_id=f"{origin.article_key}:{key}",
        article_key=origin.article_key,
        fetched_at=origin.fetched_at,
        announced_on=origin.published_on,
        awarded_on=day,
        companies=companies,
        value=value,
        value_type=value_type,
        agency_name=agency,
        description=facts.clean(item.description),
        contract_number=number,
        contract_keys=[facts.contract_key(number)] if number else [],
        is_modification=item.kind == "modification",
        is_autonomy=_is_autonomy(companies, subject),
        evidence=evidence,
        title=origin.title,
        url=origin.url,
        publisher=origin.publisher,
        extraction_model=origin.model,
    )
