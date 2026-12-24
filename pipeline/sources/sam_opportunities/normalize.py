"""SAM.gov notices -> solicitations (opportunities) and announced awards."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel

from pipeline.sources.announced import facts
from pipeline.sources.announced.models import AnnouncedAward
from pipeline.sources.sam_opportunities.fetch import SOURCE

DEMAND = {
    "Solicitation",
    "Combined Synopsis/Solicitation",
    "Presolicitation",
    "Sources Sought",
    "Special Notice",
}
MAX_DESCRIPTION = 2000
# A large company sells DoD thousands of rivets. Unless a notice is about
# autonomy, it is news from DoD's own announcement threshold up.
LARGE = Decimal("7500000")


class Opportunity(BaseModel):
    source_id: str
    title: str
    description: str | None
    agency_name: str | None
    posted_at: datetime
    closes_at: datetime | None
    url: str


def relevant(line: dict) -> bool:
    """Whether a notice is worth keeping in the raw snapshot."""
    if line["type"] == "Award Notice":
        return _award_is_ours(line, awardee(line["awardee"]), amount(line["award_amount"]))
    return line["type"] in DEMAND and _about_autonomy(line)


def _about_autonomy(line: dict) -> bool:
    return facts.is_autonomy_text(facts.clean(f"{line['title']} . {line['description']}"))


def _award_is_ours(line: dict, company: str | None, value: Decimal | None) -> bool:
    if not company:
        return False
    return (
        _about_autonomy(line)
        or facts.is_pure_play(company)
        or (facts.is_watched(company) and value is not None and value >= LARGE)
    )


def agency(line: dict) -> str | None:
    subtier = line["subtier"]
    return facts.agency(subtier) or facts.agency(line["office"]) or facts.agency(line["department"])


def _when(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text) if text else None
    except ValueError:
        return None


def amount(text: str) -> Decimal | None:
    try:
        value = Decimal(re.sub(r"[$,\s]", "", text))
    except InvalidOperation:
        return None
    # numeric(18, 2) holds 16 digits; a larger figure is a typing error, and
    # 999999999 is what offices enter when there is no figure.
    if not value.is_finite() or not 0 < value < Decimal("1e13"):
        return None
    return None if re.fullmatch(r"9{6,}", str(int(value))) else value


_SUFFIX = re.compile(
    r"^(.*?\b(?:inc|incorporated|llc|l\.l\.c|corp|corporation|company|co|ltd|limited|lp|l\.p)\b\.?)"
    r"(?=[\s,]|$)",
    re.I,
)


def awardee(text: str) -> str | None:
    """The company in an awardee field, which often runs on into its address:
    "RTX CORPORATION East Hartford CT 06118 USA"."""
    name = facts.clean(text)
    if m := _SUFFIX.match(name):
        name = m.group(1)
    else:
        name = re.sub(r",?\s+[A-Z]{2}\s+\d{5}.*$", "", name)
    return name.strip(" ,") or None


def excerpt(description: str) -> str | None:
    """The start of a description, reaching the first sentence that says why the
    notice was kept when that comes later."""
    text = facts.clean(re.sub(r"<[^>]+>", " ", description))
    if len(text) <= MAX_DESCRIPTION:
        return text or None
    head = text[: MAX_DESCRIPTION - 500]
    if not facts.is_autonomy_text(head):
        for m in re.finditer(r"[^.]+\.", text):
            if m.start() >= len(head) and facts.is_autonomy_text(m.group()):
                return f"{head} ... {m.group().strip()[:480]}"
    return head


def opportunities(lines: Iterable[dict]) -> list[Opportunity]:
    """One per solicitation number. A solicitation's notices (draft, amendments)
    each have an id of their own; the newest speaks, dated from the first."""
    out: dict[str, Opportunity] = {}
    for line in sorted(lines, key=lambda x: x["posted"]):
        posted = _when(line["posted"])
        if line["type"] not in DEMAND or posted is None or not _about_autonomy(line):
            continue
        number = re.sub(r"[^A-Z0-9]", "", line["solicitation_number"].upper())
        key = f"sol:{number}" if len(number) >= 6 else f"notice:{line['notice_id']}"
        first = out.get(key)
        out[key] = Opportunity(
            source_id=key,
            title=facts.clean(line["title"]),
            description=excerpt(line["description"]),
            agency_name=agency(line),
            posted_at=first.posted_at if first else posted,
            closes_at=_when(line["response_deadline"]),
            url=line["url"],
        )
    return list(out.values())


def award_notices(lines: Iterable[dict], fetched_at: datetime) -> list[AnnouncedAward]:
    """Award notices that are ours, one per contract number and value (notices are reposted)."""
    out: dict[str, AnnouncedAward] = {}
    for line in sorted(lines, key=lambda x: x["posted"]):
        if line["type"] != "Award Notice":
            continue
        company, value = awardee(line["awardee"]), amount(line["award_amount"])
        posted, awarded = _when(line["posted"]), _when(line["award_date"])
        if posted is None or not _award_is_ours(line, company, value):
            continue
        key = facts.contract_key(line["award_number"])
        text = facts.clean(f"{line['title']}. {re.sub(r'<[^>]+>', ' ', line['description'])}")
        value_type = "unstated"
        if value is not None:
            value_type = "ceiling" if facts.says_ceiling(text) else "contract_value"
        day = awarded.date() if awarded and awarded.date() <= posted.date() else None
        about = _about_autonomy(line) or facts.is_pure_play(company)
        # Offices also post orders under their contract's number, so the value is
        # part of what tells two awards apart.
        source_id = f"award:{key}:{value or 0:.0f}" if key else f"notice:{line['notice_id']}"
        first = out.get(source_id)
        stated = f"Award notice: {line['awardee']}; {line['award_number']}; ${value or 0:,.2f}"
        out[source_id] = AnnouncedAward(
            source=SOURCE,
            source_id=source_id,
            article_key=source_id,
            fetched_at=fetched_at,
            announced_on=first.announced_on if first else posted.date(),
            awarded_on=day,
            companies=[company],
            value=value,
            value_type=value_type,
            agency_name=agency(line) or "Department of Defense",
            description=facts.clean(line["title"]),
            contract_number=line["award_number"] or None,
            contract_keys=[key] if key else [],
            is_modification=facts.changes_older_contract(line["award_number"], posted.date()),
            is_autonomy=about,
            evidence=facts.clean(stated),
            title=facts.clean(line["title"]),
            url=line["url"],
            publisher="SAM.gov",
        )
    return list(out.values())
