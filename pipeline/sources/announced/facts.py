"""Checks that an extracted fact is in the text it came from, and the rules that
decide which announced contracts are ours. Plain functions, no LLM.

A model reads the prose, but nothing it returns is stored on its word: the
company, the dollar value, the agency and the contract number must each be
found in the source text, and the stored evidence is a verbatim piece of it.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from functools import lru_cache
from html import unescape

from pipeline import config
from pipeline.extract.contract_announcement import normalize_contract_number
from pipeline.resolve.candidates import normalize_name

MAX_EVIDENCE = 400

_CHARS = str.maketrans(
    {
        **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"),
        **dict.fromkeys("\u2018\u2019\u02bc", "'"),
        **dict.fromkeys("\u201c\u201d", '"'),
        **dict.fromkeys("\u00a0\u2009\u202f\u200b", " "),
    }
)


def clean(text: str) -> str:
    """One line, with typographic dashes, quotes and spaces made plain."""
    return re.sub(r"\s+", " ", unescape(text).translate(_CHARS)).strip()


def html_blocks(html: str) -> list[tuple[str, str]]:
    """(tag, text) of each paragraph, heading and list item, in order."""
    html = re.sub(r"(?is)<(script|style|figure|figcaption)\b.*?</\1>", " ", html)
    blocks = re.findall(r"(?is)<(p|h[1-6]|li)\b[^>]*>(.*?)</\1>", html)
    out = [(tag.lower(), clean(re.sub(r"<[^>]+>", " ", body))) for tag, body in blocks]
    return [(tag, text) for tag, text in out if text]


# --- dollars ------------------------------------------------------------------

_SCALE = {"thousand": 3, "k": 3, "million": 6, "m": 6, "mn": 6, "billion": 9, "b": 9, "bn": 9}
_MONEY = re.compile(
    r"(?<![A-Za-z])\$\s?(\d[\d,]*(?:\.\d+)?)(?:[\s-]?(thousand|million|billion|mn|bn|[kmb])\b)?",
    re.I,
)


def amounts(text: str) -> list[tuple[Decimal, int, int]]:
    """Every US dollar amount written in `text`, with where it stands."""
    out = []
    for m in _MONEY.finditer(text):
        value = Decimal(m.group(1).replace(",", ""))
        out.append((value.scaleb(_SCALE.get((m.group(2) or "").lower(), 0)), m.start(), m.end()))
    return out


def same_value(a: Decimal, b: Decimal, tolerance: float = 0.001) -> bool:
    return abs(a - b) <= max(abs(a), abs(b)) * Decimal(str(tolerance))


_SENTENCE_END = re.compile(r"(?<=[a-z0-9)%\"'])[.!?][\"')]*\s+(?=[A-Z\"'])")
_ABBREVIATION = re.compile(
    r"\b(?:Inc|Corp|Co|Ltd|St|Ft|No|Dr|Gen|Lt|Col|"
    r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)$"
)


def _sentence_at(text: str, position: int) -> str:
    """The sentence of `text` that covers `position`."""
    start = 0
    for m in _SENTENCE_END.finditer(text):
        if _ABBREVIATION.search(text[max(0, m.start() - 6) : m.start()]):
            continue  # "Inc. Anduril", "Dec. 16"
        if m.end() > position:
            return text[start : m.end()].strip()
        start = m.end()
    return text[start:].strip()


def evidence_for(text: str, value: Decimal, quote: str | None = None) -> str | None:
    """A short verbatim piece of `text` that states `value`, or None if none does.

    The model's own quote is used when it is really in the text and states the
    value; otherwise the piece is cut from around the amount."""
    quote = clean(quote or "")
    stated = any(same_value(value, v) for v, _, _ in amounts(quote))
    if stated and len(quote) <= MAX_EVIDENCE and quote in text:
        return quote
    for v, start, end in amounts(text):
        if not same_value(value, v):
            continue
        sentence = _sentence_at(text, start)
        if len(sentence) <= MAX_EVIDENCE:
            return sentence
        if end <= MAX_EVIDENCE - 100:
            lo, hi = 0, MAX_EVIDENCE
        else:
            lo, hi = start - 220, end + 150
        lo = 0 if lo <= 0 else text.find(" ", lo) + 1
        hi = len(text) if hi >= len(text) else text.rfind(" ", end, hi)
        return text[lo : hi if hi > end else end].strip()
    return None


_CEILING = re.compile(
    r"ceiling|indefinite[- ]delivery|\bIDIQ\b|not[- ]to[- ]exceed|\bup to\b|as much as|maximum|"
    r"potential(?:ly)? (?:value|worth)|cumulative total",
    re.I,
)


def says_ceiling(text: str, value: Decimal | None = None) -> bool:
    """Whether a text speaks of a ceiling. Given a value, "up to" counts only
    before it: in "a $162.8 million contract worth up to 1.8 billion" the first
    figure is not the ceiling."""
    if value is not None and not re.search(r"ceiling|indefinite[- ]del|\bIDIQ\b", text, re.I):
        text = next((text[:start] for v, start, _ in amounts(text) if same_value(v, value)), text)
    return bool(_CEILING.search(text))


# "was awarded a $13,839,116 firm-fixed-price delivery order (FA8121-27-F-B012)
# issued against a basic ordering agreement (SPE4A1-26-G-0002)"
_ORDER = re.compile(r"\border \(([A-Z0-9-]{10,20})\)")
_AWARDED_ORDER = re.compile(
    r"\bawarded an? (?:(?!contract|agreement|modification)[^.()]|(?<=\d)\.(?=\d)){0,160}\border\b",
    re.I,
)


def awarded_order(text: str) -> tuple[bool, str | None]:
    """Whether a DoD paragraph announces an order, and the order's own number.

    An order names the agreement it is placed under too. Its value is the
    order's, not the agreement's ceiling, and so is the number to file it by."""
    head = text[:700]
    number = _ORDER.search(head)
    return bool(_AWARDED_ORDER.search(head)), number.group(1) if number else None


# --- names, agencies, contract numbers, dates ---------------------------------


def mentions(text: str, name: str) -> bool:
    """Whether `text` names this company, give or take legal suffixes and case."""
    wanted = normalize_name(clean(name))
    return bool(wanted) and f" {wanted} " in f" {normalize_name(text)} "


def distinct_companies(names: list[str]) -> list[str]:
    """The names, without repeats and without the short form of a fuller one:
    "DZYNE" and "DZYNE Technologies" are one winner, not a shared contract."""
    tokens = {n: tuple(normalize_name(clean(n)).split()) for n in names}
    out: dict[tuple[str, ...], str] = {}
    for name, mine in tokens.items():
        longer = any(len(t) > len(mine) and t[: len(mine)] == mine for t in tokens.values())
        if mine and not longer:
            out.setdefault(mine, name)
    return list(out.values())


# Canonical name (as USAspending writes it) and how a text may say it. Order
# matters: the first pattern found wins, so specific agencies come first.
_AGENCIES = [
    ("Defense Advanced Research Projects Agency", r"\bDARPA\b|defense advanced research projects"),
    ("Missile Defense Agency", r"missile defense agency|\bMDA\b"),
    ("U.S. Special Operations Command", r"special operations command|\b(?:US)?SOCOM\b"),
    ("Defense Logistics Agency", r"defense logistics agency|\bDLA\b"),
    ("Defense Information Systems Agency", r"defense information systems|\bDISA\b"),
    ("Defense Threat Reduction Agency", r"defense threat reduction|\bDTRA\b"),
    ("Defense Intelligence Agency", r"defense intelligence agency|\bDIA\b"),
    ("National Geospatial-Intelligence Agency", r"geospatial-intelligence agency|\bNGA\b"),
    ("Defense Health Agency", r"defense health agency"),
    ("Defense Contract Management Agency", r"defense contract management"),
    ("Defense Innovation Unit", r"defense innovation unit|\bDIU\b"),
    ("Washington Headquarters Services", r"washington headquarters service"),
    ("USTRANSCOM", r"transportation command|\bUSTRANSCOM\b"),
    ("U.S. Cyber Command", r"cyber command"),
    ("Department of the Air Force", r"air force|space force|space systems command|\bAFRL\b"),
    (
        "Department of the Navy",
        r"\bnavy\b|marine corps|\bmarines\b|\bnav(?:al|air|sea)\b",
    ),
    ("Department of the Army", r"\barmy\b"),
    ("Department of Defense", r"department of (?:defense|war)|pentagon|\bDOD\b|\bDOW\b"),
]
AGENCIES = [name for name, _ in _AGENCIES]


def agency(text: str | None) -> str | None:
    """The Defense agency a piece of text names, or None."""
    for name, pattern in _AGENCIES:
        if text and re.search(pattern, text, re.I):
            return name
    return None


def agency_stated(text: str, name: str) -> bool:
    return bool(re.search(dict(_AGENCIES).get(name, r"(?!)"), text, re.I))


# A DoD number: office (6), fiscal year (2), instrument letter, serial (4).
_DOD_PIID = re.compile(r"[A-Z0-9]{6}(\d\d)[A-Z][A-Z0-9]{4}")


def contract_key(number: str | None) -> str | None:
    """A contract number as letters and digits only, for matching: DoD writes
    W912CH-27-D-A023 and USAspending W912CH27DA023. A modification number run on
    to the end ("FA8538-25-D-0003-P00002") is not part of it."""
    found = normalize_contract_number(number or "")
    if not found:
        return None
    key = re.sub(r"[^A-Z0-9]", "", found.upper())
    piid = _DOD_PIID.match(key)
    return piid.group() if piid else key


def changes_older_contract(number: str | None, day: date) -> bool:
    """Whether a number is that of a contract from an earlier year, or carries a
    modification number: news about it is a change, not a new contract."""
    key = contract_key(number)
    piid = _DOD_PIID.fullmatch(key or "")
    if not piid:
        return False
    run_on = len(re.sub(r"[^A-Z0-9]", "", (number or "").upper())) > len(key)
    fiscal_year = (day.year + (day.month >= 10)) % 100
    return run_on or int(piid.group(1)) < fiscal_year - 1


def number_in_text(text: str, number: str | None) -> str | None:
    """The contract number, if the text really has it."""
    key = contract_key(number)
    if key and key in re.sub(r"[^A-Z0-9]", "", text.upper()):
        return normalize_contract_number(number)
    return None


_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


MAX_NEWS_DAYS = 60  # an award older than this is history by the time it is reported


def date_in_text(text: str, day: date | None, published: date) -> date | None:
    """The award's day, if the text writes that month and day ("Dec. 17",
    "17 December"). The year is worked out from the article's own date, since
    news rarely prints it and models guess it wrong."""
    if day is None:
        return None
    month, n = _MONTHS[day.month - 1] + r"[a-z]*\.?", rf"0?{day.day}(?:st|nd|rd|th)?\b"
    if not re.search(rf"\b{month}\s+{n}|\b{n}\s+{month}", text, re.I):
        return None
    for year in (published.year, published.year - 1):
        try:
            candidate = day.replace(year=year)
        except ValueError:  # 29 February
            continue
        if 0 <= (published - candidate).days <= MAX_NEWS_DAYS:
            return candidate
    return None


_LONG_AGO = re.compile(
    r"\b(?:earlier|previously|late|early) (?:this|last) year\b|\blast year\b", re.I
)
_IN_MONTH = re.compile(
    r"\b(?:in|since|on|last|during)\s+(?:early |late |mid-)?"
    r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b\.?(?:\s+(\d{4}))?",
    re.I,
)


def is_old_news(evidence: str, published: date) -> bool:
    """Whether the sentence that states an award places it well before the
    article: "In May, the department awarded SpaceX a $2.3 billion contract"."""
    if _LONG_AGO.search(evidence):
        return True
    for m in _IN_MONTH.finditer(evidence):
        month = _MONTHS.index(m.group(1).lower()) + 1
        year = int(m.group(2)) if m.group(2) else published.year - (month > published.month)
        if (published.year - year) * 12 + published.month - month > 1:
            return True
    return False


# --- which contracts are ours -------------------------------------------------


def _alternatives(terms: list[str]) -> str:
    # "MQ-9" also covers MQ-9A; a plain word must end where it ends.
    parts = [re.escape(t) + ("[A-Z]?" if t[-1].isdigit() else "s?") for t in terms]
    return r"(?<![\w-])(?:" + "|".join(sorted(parts, key=len, reverse=True)) + r")(?!\w)"


@lru_cache(maxsize=1)
def _autonomy() -> re.Pattern:
    terms = config.keywords("usaspending") + config.load_yaml("announcements.yaml")["programs"]
    return re.compile(_alternatives(terms), re.I)


# Phrases that hold a keyword and mean something else. FAR and DFARS clause
# lists are pasted into thousands of unrelated notices.
_FALSE_FRIENDS = re.compile(
    r"autonomous region|american security drone act[^.]{0,80}|"
    r"prohibition on (?:the )?(?:use|procurement|unmanned|operation)[^.;]{0,160}|"
    r"covered unmanned aircraft|52\.240-\d[^.;]{0,160}",
    re.I,
)


def is_autonomy_text(text: str) -> bool:
    return bool(_autonomy().search(_FALSE_FRIENDS.sub(" ", text)))


@lru_cache(maxsize=1)
def _pure_plays() -> list[str]:
    return [normalize_name(n) for n in config.recipients("usaspending")]


@lru_cache(maxsize=1)
def _heavy_hitters() -> dict[str, str | None]:
    rows = config.load_yaml("announcements.yaml")["companies"]
    return {normalize_name(r["match"]): r.get("org") for r in rows}


def _starts(name: str, prefixes) -> bool:
    n = normalize_name(name) + " "
    return any(n.startswith(p + " ") for p in prefixes)


def is_pure_play(name: str) -> bool:
    """A company whose business is uncrewed systems (usaspending_recipients)."""
    return _starts(name, _pure_plays())


def is_watched(name: str) -> bool:
    return is_pure_play(name) or _starts(name, _heavy_hitters())


def organization_name(name: str) -> str | None:
    """The organization we hold for a company the press names more briefly."""
    return _heavy_hitters().get(normalize_name(name))


def might_matter(text: str) -> bool:
    """A cheap test before a model is asked: money, and one of our subjects."""
    if not amounts(text):
        return False
    normalized = f" {normalize_name(text)} "
    return is_autonomy_text(text) or any(
        f" {n} " in normalized for n in [*_pure_plays(), *_heavy_hitters()]
    )
