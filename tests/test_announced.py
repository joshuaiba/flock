import json
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import psycopg
import pytest

from pipeline.extract.announced_award import ReportedAward, ReportedAwards
from pipeline.extract.contract_announcement import ContractAnnouncement
from pipeline.http import PoliteClient
from pipeline.load.postgres import LoadStats
from pipeline.sources.announced import facts, fetch, load, normalize, run
from pipeline.sources.announced.models import AnnouncedAward
from tests.conftest import FIXTURES
from tests.fakes import FakeProvider, text_of

POSTS = json.loads((FIXTURES / "announced" / "clearancejobs_posts.json").read_text())
CJ = fetch.outlets(["clearancejobs"])[0]
SCOOP = fetch.outlets(["defensescoop"])[0]
DAY = date(2026, 12, 18)

# Invented, in the shape of a press article.
ARTICLE = (
    "Army buys counter-drone kits. The Army on Dec. 16 awarded Anduril Industries a contract "
    "worth up to $1.8 billion over five years for counter-drone systems, officials said. "
    "The company raised $5 billion in June. The contract number is W912CH-27-D-A099."
)


# --- facts --------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("a $100,000,000 contract", [100_000_000]),
        ("nearly $1.8 billion, or $49.3M now", [1_800_000_000, 49_300_000]),
        ("a $20-million deal and $5bn", [20_000_000, 5_000_000_000]),
        ("A$5 million and 30 million units", []),
        ("$9,086,222 from $7,994,153", [9_086_222, 7_994_153]),
        ("$300 Marines", [300]),
    ],
)
def test_amounts(text, expected):
    assert [v for v, _, _ in facts.amounts(text)] == expected


def test_evidence_is_verbatim_and_states_the_value():
    value = Decimal(1_800_000_000)
    quote = "The Army on Dec. 16 awarded Anduril Industries a contract worth up to $1.8 billion"
    assert facts.evidence_for(ARTICLE, value, quote) == quote
    # A quote that is not in the text, or lacks the value, is replaced by one that does.
    for bad in ("Anduril got $1.8 billion from the Army", "officials said", None):
        found = facts.evidence_for(ARTICLE, value, bad)
        assert found in ARTICLE and "$1.8 billion" in found
    assert facts.evidence_for(ARTICLE, Decimal(2_000_000_000), quote) is None
    long = "word " * 400 + "worth $7 million in all. " + "word " * 400
    found = facts.evidence_for(long, Decimal(7_000_000))
    assert found in long and "$7 million" in found and len(found) <= facts.MAX_EVIDENCE


def test_evidence_is_the_one_sentence():
    text = (
        "Army buys. The Army on Dec. 16 awarded Anduril Industries Inc. $5 million. It raised "
        "$7 million in June. CX2 Inc., El Segundo, won $9 million (W912)."
    )
    assert [facts.evidence_for(text, Decimal(n * 10**6)) for n in (5, 7, 9)] == [
        "The Army on Dec. 16 awarded Anduril Industries Inc. $5 million.",
        "It raised $7 million in June.",
        "CX2 Inc., El Segundo, won $9 million (W912).",
    ]


def test_says_ceiling_of_a_value():
    base = "a $162.8 million contract worth up to 1.8 billion"
    assert facts.says_ceiling(base) and not facts.says_ceiling(base, Decimal(162_800_000))
    assert facts.says_ceiling("a deal worth up to $90 million", Decimal(90_000_000))
    assert facts.says_ceiling("a $500 million IDIQ contract", Decimal(500_000_000))


def test_mentions_ignores_suffixes_but_not_partial_names():
    assert facts.mentions("Shield AI, Inc. won", "Shield AI")
    assert not facts.mentions("Insituform won", "Insitu")
    assert not facts.mentions("anything", "")


def test_distinct_companies():
    names = ["DZYNE", "DZYNE Technologies", "Boeing Co.", "The Boeing Company", "L3 Harris"]
    assert facts.distinct_companies(names) == ["DZYNE Technologies", "Boeing Co.", "L3 Harris"]


@pytest.mark.parametrize(
    "written,key",
    [
        ("W912CH-27-D-A023", "W912CH27DA023"),
        ("FA8538-25-D-0003-P00002", "FA853825D0003"),
        ("N0001922C0048P00017", "N0001922C0048"),
        ("Modernized_Radios", None),
        (None, None),
    ],
)
def test_contract_key(written, key):
    assert facts.contract_key(written) == key


def test_changes_older_contract():
    assert facts.changes_older_contract("N0001922C0048P00017", DAY)
    assert facts.changes_older_contract("N6893619C0039", DAY)
    assert not facts.changes_older_contract("W912CH-27-D-A023", DAY)
    assert not facts.changes_older_contract("FA8651-26-F-B003", DAY)
    assert not facts.changes_older_contract(None, DAY)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("MQ-9A Reaper support", True),
        ("counter-unmanned aircraft systems", True),
        ("Unmanned Vehicle, Ground", True),
        ("Procurements from the Xinjiang Uyghur Autonomous Region", False),
        ("FAR 52.240-1: Prohibition on Unmanned Aircraft Systems Manufactured by foreign", False),
        ("Tube, UA collection; tomahawk warhead", False),
        ("USVs for the fleet", True),
    ],
)
def test_is_autonomy_text(text, expected):
    assert facts.is_autonomy_text(text) is expected


def test_watched_companies():
    assert facts.is_pure_play("ANDURIL INDUSTRIES, INC.") and facts.is_watched("Shield AI")
    assert facts.is_watched("The Boeing Co.") and not facts.is_pure_play("The Boeing Co.")
    assert not facts.is_watched("Bell Boeing Joint Project Office")
    assert not facts.is_watched("Schindler Elevator Corporation")
    assert facts.organization_name("Northrop Grumman Corp.") == (
        "NORTHROP GRUMMAN SYSTEMS CORPORATION"
    )
    assert facts.organization_name("Boeing Distribution") is None  # its own company


def test_date_in_text():
    wrong_year = date(2024, 12, 16)
    assert facts.date_in_text(ARTICLE, wrong_year, DAY) == date(2026, 12, 16)
    assert facts.date_in_text(ARTICLE, wrong_year, date(2027, 1, 5)) == date(2026, 12, 16)
    assert facts.date_in_text(ARTICLE, date(2026, 12, 1), DAY) is None  # not written
    assert facts.date_in_text(ARTICLE, wrong_year, date(2026, 12, 1)) is None  # in the future


@pytest.mark.parametrize(
    "evidence,old",
    [
        ("In May, the department awarded SpaceX a $2.3 billion contract", True),
        ("Earlier this year, the Pentagon awarded SpaceX", True),
        ("won in December 2024", True),
        ("Earlier this month, the Army awarded AeroVironment", False),
        ("awarded on Nov. 24 and worth up to $43 million", False),
        ("The Army may award $5 million in options", False),
    ],
)
def test_is_old_news(evidence, old):
    assert facts.is_old_news(evidence, DAY) is old


# --- fetch --------------------------------------------------------------------


def client(handler, seen=None):
    def h(req):
        if seen is not None:
            seen.append(req)
        return handler(req)

    return PoliteClient(transport=httpx.MockTransport(h), sleep=lambda s: None, max_retries=0)


def test_wordpress_outlet():
    seen = []

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /wp-admin/")
        return httpx.Response(200, json=POSTS)

    since = date(2026, 12, 23)
    articles = fetch.fetch_outlet(client(handler, seen), CJ, since)
    assert [a.key for a in articles] == [f"clearancejobs:{POSTS[0]['id']}"]  # the other is older
    query = seen[1].url.params
    assert query["search"] == '"Contracts Valued"' and query["after"].startswith("2026-12-22")
    assert seen[1].headers["User-Agent"].startswith("flock/")


@pytest.mark.parametrize(
    "robots,why",
    [
        (httpx.Response(200, text="User-agent: *\nDisallow: /wp-json/"), "disallows"),
        (httpx.Response(200, text="User-agent: flock\nDisallow: /"), "disallows"),
        (httpx.Response(403), "403"),
    ],
)
def test_robots_are_obeyed(robots, why):
    seen = []
    with pytest.raises(fetch.OutletError, match=why):
        fetch.fetch_outlet(client(lambda r: robots, seen), SCOOP, DAY)
    assert len(seen) == 1  # nothing but robots.txt was asked for


def test_rss_outlet():
    xml = """<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>
      <item><title>New &amp; big</title><link>https://x.test/a-b/?utm=1</link>
        <pubDate>Fri, 18 Dec 2026 23:30:00 -0500</pubDate>
        <content:encoded><![CDATA[<p>Body</p>]]></content:encoded></item>
      <item><title>Old</title><link>https://x.test/old/</link>
        <pubDate>Fri, 04 Dec 2026 10:00:00 +0000</pubDate></item></channel></rss>"""
    outlet = fetch.Outlet(key="x", name="X", kind="rss", url="https://x.test/feed/")

    def handler(req):
        return (
            httpx.Response(404) if req.url.path == "/robots.txt" else httpx.Response(200, text=xml)
        )

    (a,) = fetch.fetch_outlet(client(handler), outlet, DAY)
    assert (a.key, a.title, a.html) == ("x:a-b", "New & big", "<p>Body</p>")
    assert a.published_on == date(2026, 12, 19)  # in UTC


def test_one_failing_outlet_does_not_stop_the_rest():
    def handler(req):
        if "clearancejobs" in req.url.host:
            return (
                httpx.Response(200, json=POSTS)
                if "wp-json" in str(req.url)
                else (httpx.Response(404))
            )
        return httpx.Response(403)

    counts = Counter()
    found = run.fetch_all(client(handler), [SCOOP, CJ], date(2026, 12, 1), False, counts)
    assert len(found) == 2 and counts["outlets.failed"] == 1 and counts["outlets.read"] == 1


# --- normalize ----------------------------------------------------------------


def origin(source="clearancejobs", article="clearancejobs:1", day=DAY):
    return normalize.Origin(
        source, article, "https://x.test/1", "Title", "X", day, datetime(2026, 12, 24, tzinfo=UTC),
        "fake:test",
    )  # fmt: skip


def paragraphs():
    return normalize.dod_paragraphs(POSTS[0]["content"]["rendered"])


def dod(**kw):
    return ContractAnnouncement.model_validate(
        {
            "awardees": [
                {
                    "contractor": "CX2 Inc.",
                    "location": None,
                    "contract_number": None,
                    "small_business": False,
                }
            ],
            "amount_usd": 100_000_000,
            "amount_type": "obligation",
            "contract_number": "W912CH-27-D-A023",
            "awarding_office": None,
            "description": "Counter-drone systems.",
            "completion_date": None,
            "is_modification": False,
            **kw,
        }
    )


def test_dod_paragraphs():
    paras = paragraphs()
    assert [(p.section, p.text.split(",")[0]) for p in paras] == [
        ("ARMY", "CX2 Inc."),
        ("ARMY", "M.A. Mortenson Co."),
        ("NAVY", "Microchip Technology Inc."),
        ("AIR FORCE", "Zone 5 Technologies LLC*"),
    ]
    assert [facts.might_matter(p.text) for p in paras] == [True, False, False, True]


def test_from_dod_paragraph():
    a = normalize.from_dod_paragraph(paragraphs()[0], dod(), origin(), Counter())
    # The model called an IDIQ an obligation; the text says what it is.
    assert a.value == 100_000_000 and a.value_type == "ceiling"
    assert a.agency_name == "Department of the Army" and a.is_autonomy
    assert a.contract_keys == ["W912CH27DA023"] and a.companies == ["CX2 Inc."]
    assert a.evidence in paragraphs()[0].text and "$100,000,000" in a.evidence


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"amount_usd": 110_000_000}, "dropped.value_not_in_text"),
        ({"amount_usd": None}, "dropped.value_not_in_text"),
        (
            {
                "awardees": [
                    {
                        "contractor": "Anduril Industries",
                        "location": None,
                        "contract_number": None,
                        "small_business": False,
                    }
                ]
            },
            "dropped.company_not_in_text",
        ),
    ],
)
def test_unsupported_dod_facts_cost_the_item(change, reason):
    counts = Counter()
    assert normalize.from_dod_paragraph(paragraphs()[0], dod(**change), origin(), counts) is None
    assert counts == {reason: 1}


def test_invented_contract_number_is_blanked():
    a = normalize.from_dod_paragraph(
        paragraphs()[0], dod(contract_number="W912CH-27-D-A999"), origin(), Counter()
    )
    assert a.contract_number is None and a.contract_keys == []


def test_one_drone_maker_among_many_winners_is_not_autonomy():
    assert normalize._is_autonomy(["Anduril Industries"], "Engines")
    assert not normalize._is_autonomy(["Anduril Industries", "The Boeing Co."], "Engines")
    assert normalize._is_autonomy(["The Boeing Co."], "MQ-25 spares")


ORDER = (
    "Pratt & Whitney, East Hartford, Connecticut, has been awarded a $13,839,116 firm-fixed-price "
    "delivery order (FA8121-27-F-B012) issued against a basic ordering agreement "
    "(SPE4A1-26-G-0002) for turbine blades."
)


def test_awarded_order():
    assert facts.awarded_order(ORDER) == (True, "FA8121-27-F-B012")
    # The initial order of a new contract is not what was announced.
    idiq = paragraphs()[0].text + " An initial order (W912CH-27-F-A001) was placed."
    assert facts.awarded_order(idiq)[0] is False


def test_an_order_is_filed_under_its_own_number_and_value():
    awardee = {"contractor": "Pratt & Whitney", "location": None, "small_business": False}
    ext = dod(
        awardees=[{**awardee, "contract_number": None}],
        amount_usd=13_839_116,
        amount_type="ceiling",
        contract_number="SPE4A1-26-G-0002",
    )
    para = normalize.DodParagraph(ORDER, "AIR FORCE")
    a = normalize.from_dod_paragraph(para, ext, origin(), Counter())
    assert a.value_type == "contract_value" and a.contract_keys == ["FA812127FB012"]


def report(**kw):
    return ReportedAward.model_validate(
        {
            "companies": ["Anduril Industries"],
            "kind": "contract",
            "status": "awarded",
            "buyer_is_us_defense": True,
            "agency": "Army",
            "value_usd": 1.8e9,
            "value_type": "obligated",
            "awarded_on": "2026-12-16",
            "contract_number": "W912CH-27-D-A099",
            "description": "Counter-drone systems.",
            "quote": "made up",
            **kw,
        }
    )


def test_from_report():
    a = normalize.from_report(report(), ARTICLE, origin("defensescoop"), Counter())
    assert a.value_type == "ceiling"  # "up to", whatever the model said
    assert a.awarded_on == date(2026, 12, 16) and a.contract_keys == ["W912CH27DA099"]
    assert a.evidence in ARTICLE and a.is_autonomy and a.agency_name == "Department of the Army"


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"kind": "funding_round", "value_usd": 5e9}, "skipped.funding_round"),
        ({"status": "background"}, "skipped.not_a_new_defense_award"),
        ({"status": "planned"}, "skipped.not_a_new_defense_award"),
        ({"buyer_is_us_defense": False}, "skipped.not_a_new_defense_award"),
        ({"value_usd": 1.9e9}, "dropped.value_not_in_text"),
        ({"companies": ["Anduril Industries", "Shield AI"]}, "dropped.company_not_in_text"),
        ({"agency": "Navy"}, "dropped.no_agency"),
        ({"agency": None}, "dropped.no_agency"),
    ],
)
def test_reports_that_are_not_kept(change, reason):
    counts = Counter()
    assert normalize.from_report(report(**change), ARTICLE, origin(), counts) is None
    assert counts == {reason: 1}


# --- duplicates ---------------------------------------------------------------


def row(
    id, source="defensescoop", day=DAY, value=100, keys=(), names=("anduril",), mod=False, by="Army"
):
    return load.Row(
        id, source, f"{source}:{id}", day, Decimal(value) if value else None, mod,
        frozenset(keys), frozenset(names), by,
    )  # fmt: skip


def test_duplicates_prefer_the_better_source():
    rows = [
        row(1, value=100),
        row(2, "sam_opportunities", value=98, keys=["K1"]),
        row(3, "clearancejobs", value=98, keys=["K1"]),
        row(4, "twz", value=99),
    ]
    assert load.find_duplicates(rows) == {1: 3, 2: 3, 4: 3}


@pytest.mark.parametrize(
    "a,b,same",
    [
        (row(1, keys=["K"]), row(2, keys=["K"], value=500), True),  # one contract, two figures
        # Two orders under one vehicle, and one order told twice.
        (row(1, keys=["W9128Z26DA001"]), row(2, keys=["W9128Z26DA001"], value=500), False),
        (row(1, keys=["W9128Z26DA001"]), row(2, keys=["W9128Z26DA001"], value=101), True),
        (row(1, keys=["K"]), row(2, keys=["J"]), False),  # two contracts of equal value
        (row(1, keys=["K"], mod=True), row(2, keys=["K"], mod=True, value=50), False),
        (row(1, keys=["K"], mod=True), row(2, keys=["K"], mod=True), True),
        (row(1), row(2, value=106), False),
        (row(1), row(2, by="Navy"), False),
        (row(1), row(2, by=load.ANY_AGENCY), True),
        (row(1, "sam_opportunities", value=100), row(2, "sam_opportunities", value=103), False),
        (row(1), row(2, names=["shield ai"]), False),
        (row(1), row(2, day=date(2026, 11, 1)), True),  # the same figure, 47 days on
        (row(1), row(2, day=date(2026, 11, 1), value=99), False),
        (row(1), row(2, day=date(2026, 10, 1)), False),
        (row(1, value=None), row(2, value=None), False),
    ],
)
def test_same_contract(a, b, same):
    assert load.same_contract(a, b) is same


# --- database -----------------------------------------------------------------


def announced(**kw):
    base = {
        "source": "defensescoop",
        "source_id": "defensescoop:1:x",
        "article_key": "defensescoop:1",
        "fetched_at": datetime(2026, 12, 24, tzinfo=UTC),
        "announced_on": date.today(),
        "companies": ["Anduril Industries"],
        "value": Decimal(1000),
        "value_type": "ceiling",
        "agency_name": "Department of the Army",
        "description": "Drones",
        "evidence": "worth $1,000",
        "url": "https://x.test/1",
        "publisher": "X",
        "is_autonomy": True,
    }
    return AnnouncedAward.model_validate({**base, **kw})


def add_org(db, name, uei):
    return db.execute(
        "INSERT INTO organizations (canonical_name, kind, source, source_id)"
        " VALUES (%s, 'company', 'usaspending', %s) RETURNING id",
        (name, uei),
    ).fetchone()[0]


def add_award(db, org_id, piid, amount=1000, day=None, kind="AWD"):
    return db.execute(
        "INSERT INTO awards (recipient_id, amount, signed_at, source, source_id)"
        " VALUES (%s, %s, %s, 'usaspending', %s) RETURNING id",
        (org_id, amount, day or date.today(), f"CONT_{kind}_{piid}_9700_-NONE-_-NONE-"),
    ).fetchone()[0]


@pytest.mark.db
def test_load_links_known_companies_and_creates_none(db):
    small = add_org(db, "ANDURIL INDUSTRIES, INC.", "uei:1")
    big = add_org(db, "ANDURIL INDUSTRIES, INC.", "uei:2")
    add_award(db, small, "W1", 10)
    add_award(db, big, "W2", 999)
    item = announced(companies=["Anduril Industries, Costa Mesa", "Nobody We Know LLC"])
    assert load.load(db, [item]).inserted("announced_awards") == 1
    assert load.load(db, [item]).inserted("announced_awards") == 0  # idempotent
    companies, org_ids, shared = db.execute(
        "SELECT companies, org_ids, shared FROM announced_current"
    ).fetchone()
    assert companies == ["Anduril Industries, Costa Mesa", "Nobody We Know LLC"]
    assert org_ids == [big] and shared
    assert db.execute("SELECT count(*) FROM organizations").fetchone()[0] == 2
    # Nothing announced is in the awards table or in anything built on it.
    assert db.execute("SELECT count(*), sum(amount) FROM awards").fetchone() == (2, 1009)


@pytest.mark.db
def test_superseded_by_number_and_by_value(db):
    org = add_org(db, "ANDURIL INDUSTRIES, INC.", "uei:1")
    load.load(
        db,
        [
            announced(source_id="a", article_key="a", contract_keys=["W912CH27DA023"]),
            announced(source_id="b", article_key="b", value=Decimal(77)),
            announced(
                source_id="c", article_key="c", contract_keys=["W912CH27DA023"],
                is_modification=True, value=Decimal(5), value_type="modification",
            ),
        ],
    )  # fmt: skip
    assert load.reconcile(db) == {"duplicates": 0, "superseded": 0, "current": 3}

    by_number = add_award(db, org, "W912CH27DA023", kind="IDV")
    by_value = add_award(db, org, "FA000027C0001", 76)
    assert load.reconcile(db) == {"duplicates": 0, "superseded": 2, "current": 1}
    rows = db.execute(
        "SELECT source_id, award_id, superseded_by FROM announced_awards ORDER BY 1"
    ).fetchall()
    # A modification points at its contract's record but is not in it yet.
    assert rows == [("a", by_number, by_number), ("b", by_value, by_value), ("c", by_number, None)]


@pytest.mark.db
def test_a_new_order_under_an_old_contract_is_not_superseded_by_it(db):
    """Anduril's $15.7M order was announced under the number of its $20B vehicle."""
    org = add_org(db, "ANDURIL INDUSTRIES, INC.", "uei:1")
    old = add_award(db, org, "W9128Z26DA001", day=date.today() - timedelta(days=200), kind="IDV")
    load.load(db, [announced(contract_keys=["W9128Z26DA001"])])
    assert load.reconcile(db)["current"] == 1
    assert db.execute("SELECT award_id FROM announced_current").fetchone() == (old,)


@pytest.mark.db
def test_duplicate_of_a_superseded_contract_supersedes_both(db):
    org = add_org(db, "ANDURIL INDUSTRIES, INC.", "uei:1")
    load.load(
        db,
        [
            announced(source="clearancejobs", source_id="d", article_key="d", value=Decimal(990)),
            announced(source_id="p", article_key="p", contract_keys=["W912CH27DA023"]),
        ],
    )
    assert load.reconcile(db)["duplicates"] == 1
    url = db.execute("SELECT also_reported FROM announced_current").fetchone()[0]
    assert url == ["https://x.test/1"]
    add_award(db, org, "W912CH27DA023", amount=1)  # its value alone would not match
    assert load.reconcile(db) == {"duplicates": 1, "superseded": 2, "current": 0}


@pytest.mark.db
def test_old_announcements_leave_the_view(db):
    load.load(db, [announced(announced_on=date(2026, 1, 1))])
    assert db.execute("SELECT count(*) FROM announced_current").fetchone()[0] == 0


@pytest.mark.db
def test_article_reload_drops_what_is_gone_unless_incomplete(db):
    orgs, st = load.OrgIndex(db), LoadStats()
    o = origin("defensescoop", "defensescoop:1")
    both = [announced(source_id="a"), announced(source_id="b", value=Decimal(5))]
    load.load_article(db, o, both, text_hash="h1", orgs=orgs, stats=st)
    load.load_article(db, o, both[:1], text_hash="h2", complete=False, orgs=orgs, stats=st)
    assert db.execute("SELECT count(*) FROM announced_awards").fetchone()[0] == 2
    assert load.read_articles(db) == {"defensescoop:1": ""}  # to be read again
    load.load_article(db, o, both[:1], text_hash="h2", orgs=orgs, stats=st)
    assert db.execute("SELECT count(*) FROM announced_awards").fetchone()[0] == 1
    assert load.read_articles(db) == {"defensescoop:1": "h2"}


def respond(prompt, info=None):
    text = text_of(prompt)
    name = text.split(",", 1)[0].strip("*")
    value = float(facts.amounts(text)[0][0])
    base = dod(amount_usd=value, contract_number=None, amount_type="ceiling").model_dump(
        mode="json"
    )
    base["awardees"][0]["contractor"] = name
    return base


@pytest.mark.db
def test_main_reads_each_article_once(db, tmp_path, monkeypatch, capsys):
    dsn = psycopg.conninfo.make_conninfo(db.info.dsn, password=db.info.password)
    provider = FakeProvider(respond)
    monkeypatch.setenv("FLOCK_RAW_DIR", str(tmp_path))
    monkeypatch.setattr(run, "connect", lambda: psycopg.connect(dsn))
    monkeypatch.setattr(run.llm, "get_provider", lambda: provider)
    monkeypatch.setattr(run, "fetch_all", lambda *a: fetch.parse_posts(CJ, POSTS))

    assert run.main([]) == 0
    first = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert first["awards.found"] == 3, first
    assert first["articles.read"] == 2 and first["current"] == 3
    assert len(provider.calls) == 3  # Mortenson and Microchip never reach the model
    (snapshot,) = tmp_path.glob("announced/*.jsonl")
    assert "firm-fixed-price, indefinite" in snapshot.read_text()  # evidence
    assert "html" not in json.loads(snapshot.read_text().splitlines()[0])

    assert run.main([]) == 0
    again = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert again["articles.already_read"] == 2 and len(provider.calls) == 3
    with psycopg.connect(dsn) as other:
        assert other.execute("SELECT count(*) FROM announced_awards").fetchone()[0] == 3
        assert other.execute("SELECT count(*) FROM awards").fetchone()[0] == 0
        assert other.execute("SELECT count(*) FROM agent_runs").fetchone()[0] == 3


@pytest.mark.db
def test_a_bounded_run_is_resumed_by_running_it_again(db, tmp_path, monkeypatch, capsys):
    dsn = psycopg.conninfo.make_conninfo(db.info.dsn, password=db.info.password)
    provider = FakeProvider(respond)
    monkeypatch.setenv("FLOCK_RAW_DIR", str(tmp_path))
    monkeypatch.setattr(run, "connect", lambda: psycopg.connect(dsn))
    monkeypatch.setattr(run.llm, "get_provider", lambda: provider)
    monkeypatch.setattr(run, "fetch_all", lambda *a: fetch.parse_posts(CJ, POSTS))

    def once():
        assert run.main(["--catch-up", "--max-calls", "1"]) == 0
        return json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    first = once()  # an article longer than the bound is still read whole
    assert first["articles.read"] == 1 and first["extractions"] == 2
    assert first["articles.left"] == 1 and first["stopped"].startswith("--max-calls 1")
    second = once()
    assert second["articles.read"] == 1 and second["articles.already_read"] == 1
    assert "stopped" not in second and "articles.left" not in second
    third = once()
    assert third["articles.already_read"] == 2 and len(provider.calls) == 3


@pytest.mark.parametrize("schema", [ContractAnnouncement, ReportedAwards])
def test_both_schemas_run_on_claude(schema, monkeypatch):
    """The nightly model is Claude Haiku. No network: the request Pydantic AI
    builds is caught, and a reply in the Messages API's shape is read back."""
    import httpx2  # the Anthropic SDK's client
    from pydantic_ai import models
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.providers.anthropic import AnthropicProvider

    if schema is ContractAnnouncement:
        answer = dod().model_dump(mode="json")
    else:
        answer = {"awards": [report().model_dump(mode="json")]}
    sent = []

    usage = {"input_tokens": 900, "output_tokens": 200}
    message = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5"}
    message |= {"content": [], "stop_reason": None, "stop_sequence": None, "usage": usage}
    block = {"type": "content_block_start", "index": 0}
    delta = {"type": "text_delta", "text": json.dumps(answer)}
    events = [
        {"type": "message_start", "message": message},
        {**block, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": usage,
        },
        {"type": "message_stop"},
    ]
    stream = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx2.Response(200, text=stream, headers={"content-type": "text/event-stream"})

    http = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    claude = AnthropicModel(
        "claude-haiku-5-5", provider=AnthropicProvider(api_key="test", http_client=http)
    )
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", True)  # to the transport above
    provider = run.llm.Provider(name="anthropic:claude-haiku-5-5", model=claude, min_interval=0)
    text = paragraphs()[0] if schema is ContractAnnouncement else ARTICLE
    counts = Counter()
    (award,), complete = run.extract_texts([text], origin("defensescoop"), provider, counts)
    assert complete and award.extraction_model == "anthropic:claude-haiku-5-5"

    (body,) = sent
    wanted = body["output_config"]["format"]
    assert body["model"] == "claude-haiku-5-5" and wanted["type"] == "json_schema"
    assert _closed(wanted["schema"])  # strict: Claude's decoding is held to it


def _closed(node) -> bool:
    """Every object in a schema forbids unknown properties and requires its own."""
    if isinstance(node, list):
        return all(map(_closed, node))
    if not isinstance(node, dict):
        return True
    if node.get("type") == "object" and (
        node.get("additionalProperties") is not False
        or set(node.get("required", [])) != set(node["properties"])
    ):
        return False
    return all(map(_closed, node.values()))


@pytest.mark.db
def test_a_refused_key_fails_the_step_and_marks_nothing_read(db, tmp_path, monkeypatch, capsys):
    from pydantic_ai.exceptions import ModelHTTPError
    from pydantic_ai.models.function import FunctionModel

    def refuse(messages, info):
        raise ModelHTTPError(402, "claude-haiku-5-5", {"error": {"type": "billing_error"}})

    dsn = psycopg.conninfo.make_conninfo(db.info.dsn, password=db.info.password)
    provider = run.llm.Provider(
        name="anthropic:claude-haiku-5-5", model=FunctionModel(refuse), min_interval=0
    )
    monkeypatch.setenv("FLOCK_RAW_DIR", str(tmp_path))
    monkeypatch.setattr(run, "connect", lambda: psycopg.connect(dsn))
    monkeypatch.setattr(run.llm, "get_provider", lambda: provider)
    monkeypatch.setattr(run, "fetch_all", lambda *a: fetch.parse_posts(CJ, POSTS))
    assert run.main([]) == 2
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["stopped"] == "model billing error" and out["extractions"] == 1
    with psycopg.connect(dsn) as other:
        assert other.execute("SELECT count(*) FROM announced_articles").fetchone()[0] == 0
