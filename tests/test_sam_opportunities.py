import json
from collections import Counter
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import psycopg
import pytest

from pipeline.sources.sam_opportunities import fetch, normalize, run
from tests.conftest import FIXTURES

RAW = (FIXTURES / "sam_opportunities" / "extract.csv").read_bytes()
SINCE = date(2026, 9, 1)
NOW = datetime(2026, 12, 24, tzinfo=UTC)


def lines(since=SINCE):
    chunks = (RAW[i : i + 1000] for i in range(0, len(RAW), 1000))
    return list(fetch.parse(chunks, since))


def test_parse_keeps_defense_rows_and_drops_contacts():
    rows = lines()
    assert len(rows) == 9  # ten in the fixture, one of them Veterans Affairs
    assert set(rows[0]) == set(fetch.COLUMNS.values())
    assert "contact@example.mil" not in json.dumps([{**r, "description": ""} for r in rows])
    assert [r["posted"][:10] for r in lines(date(2026, 12, 20))] == ["2026-12-23"] * 3 + [
        "2026-12-22"
    ]


def test_parse_stops_past_the_cutoff(monkeypatch):
    monkeypatch.setattr(fetch, "PAST_CUTOFF", 2)
    served = []

    def chunks():
        for i in range(0, len(RAW), 500):
            served.append(i)
            yield RAW[i : i + 500]
        served.append("end")

    assert len(list(fetch.parse(chunks(), date(2026, 12, 20)))) == 4


def test_parse_fails_loudly_when_a_column_is_gone():
    with pytest.raises(ValueError, match=r"Award\$"):
        list(fetch.parse([RAW.replace(b'"Award$"', b'"Amount"', 1)], SINCE))


def test_urls():
    day = date(2026, 12, 24)
    assert fetch.urls(SINCE, day, archives=False) == [fetch.ACTIVE_URL]
    assert [u.rsplit("/", 1)[1][:6] for u in fetch.urls(SINCE, day, archives=True)[1:]] == [
        "FY2026",
        "FY2027",
    ]


def test_fetch_is_one_polite_request():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, content=RAW)

    rows = list(fetch.fetch(fetch.ACTIVE_URL, SINCE, httpx.MockTransport(handler)))
    assert len(rows) == 9 and len(seen) == 1
    assert seen[0].headers["User-Agent"].startswith("flock/") and "key" not in str(seen[0].url)


@pytest.mark.parametrize(
    "written,name",
    [
        ("RTX CORPORATION East Hartford CT 06118 USA", "RTX CORPORATION"),
        ("CARNEGIE ROBOTICS LLC Pittsburgh PA 15201 USA", "CARNEGIE ROBOTICS LLC"),
        ("GRIFFON AEROSPACE, INC. ", "GRIFFON AEROSPACE, INC."),
        ("Boeing Company, The MO 63134-1939 USA", "Boeing Company"),
        ("SOME LAB Dayton OH 45433 USA", "SOME LAB Dayton"),
        ("", None),
    ],
)
def test_awardee(written, name):
    assert normalize.awardee(written) == name


@pytest.mark.parametrize(
    "written,value",
    [
        ("15711445.50", Decimal("15711445.50")),
        ("$1,000", Decimal(1000)),
        ("0.00", None),
        ("999999999", None),
        ("See notice", None),
        ("", None),
        ("99999999999999999", None),
    ],
)
def test_amount(written, value):
    assert normalize.amount(written) == value


def test_award_notices():
    found = {a.contract_number: a for a in normalize.award_notices(lines(), NOW)}
    assert set(found) == {
        "FA811927DB001",  # posted twice, one row; kept for its size
        "N0001927G1005",
        "W912CH-27-D-A001",
        "N0001922C0048P00017",
        "W9128Z-26-D-A001",
    }  # the $350,000 of rivets and the jam nuts are not news
    anduril = found["W9128Z-26-D-A001"]
    assert anduril.value == Decimal("15711445.50") and anduril.is_autonomy
    assert anduril.companies == ["ANDURIL INDUSTRIES, INC."]
    assert anduril.source_id == "award:W9128Z26DA001:15711446"
    assert "15,711,445.50" in anduril.evidence
    boa = found["N0001927G1005"]
    assert boa.value is None and boa.value_type == "unstated"
    mq25 = found["N0001922C0048P00017"]
    assert mq25.is_modification and mq25.contract_keys == ["N0001922C0048"]
    assert not found["FA811927DB001"].is_autonomy


def notice(**kw):
    return {**dict.fromkeys(fetch.COLUMNS.values(), ""), "type": "Solicitation", **kw}


def test_opportunities_are_one_per_solicitation():
    first = notice(
        notice_id="1", title="Drone kits (draft)", type="Presolicitation", url="u1",
        solicitation_number="W911-26-R-0001", posted="2026-10-01 09:00:00",
        subtier="DEPT OF THE ARMY",
    )  # fmt: skip
    second = {
        **first, "notice_id": "2", "title": "Drone kits", "type": "Solicitation", "url": "u2",
        "solicitation_number": "W91126R0001", "posted": "2026-11-01 09:00:00",
        "response_deadline": "2026-12-01T17:00:00-05:00",
    }  # fmt: skip
    boots = notice(
        notice_id="3", title="Boots", posted="2026-11-02 09:00:00",
        description="Procurements from the Xinjiang Uyghur Autonomous Region",
    )  # fmt: skip
    (o,) = normalize.opportunities([second, boots, first])
    assert (o.title, o.url, o.source_id) == ("Drone kits", "u2", "sol:W91126R0001")
    assert o.posted_at == datetime(2026, 10, 1, 9) and o.closes_at.month == 12
    assert o.agency_name == "Department of the Army"


def test_excerpt_reaches_the_deciding_sentence():
    text = "Filler text here. " * 200 + "Support for unmanned aircraft. " + "More filler. " * 50
    out = normalize.excerpt(text)
    assert "unmanned aircraft" in out and len(out) <= normalize.MAX_DESCRIPTION + 10
    assert normalize.excerpt("") is None


@pytest.mark.db
@pytest.mark.parametrize("anchor,held", [("autonomy_opportunities", True), ("awards", False)])
def test_solicitations_wait_until_windows_ignore_them(db, anchor, held):
    """If signal_meta takes its day from solicitations, one current solicitation
    ends every award window there, 90 days past the newest award."""
    day = "day" if held else "signed_at"
    db.execute("DROP MATERIALIZED VIEW signal_meta CASCADE")
    db.execute(
        "CREATE MATERIALIZED VIEW signal_meta AS"
        f" SELECT (SELECT max({day}) FROM {anchor}) AS as_of,"
        " (SELECT count(*) FROM autonomy_opportunities) AS opportunities"
    )
    assert run.windows_follow_solicitations(db) is held


@pytest.mark.db
def test_solicitations_load_on_the_current_schema(db):
    """Migration 011 gives solicitations a window of their own (opps_as_of)."""
    assert run.windows_follow_solicitations(db) is False


@pytest.mark.db
@pytest.mark.parametrize("held", [True, False])
def test_main(db, tmp_path, monkeypatch, capsys, held):
    dsn = psycopg.conninfo.make_conninfo(db.info.dsn, password=db.info.password)
    agency = db.execute(
        "INSERT INTO organizations (canonical_name, kind, source, source_id)"
        " VALUES ('Department of the Air Force', 'agency', 'usaspending', 'a') RETURNING id"
    ).fetchone()[0]
    db.commit()
    monkeypatch.setenv("FLOCK_RAW_DIR", str(tmp_path))
    monkeypatch.setattr(run, "connect", lambda: psycopg.connect(dsn))
    monkeypatch.setattr(run, "windows_follow_solicitations", lambda conn: held)
    monkeypatch.setattr(
        run, "fetch_lines", lambda *a: [r for r in lines() if normalize.relevant(r)]
    )
    for _ in range(2):
        assert run.main([]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["announced_awards.updated"] == 5 and ("solicitations.held" in out) is held
    with psycopg.connect(dsn) as other:
        assert other.execute("SELECT count(*) FROM awards").fetchone()[0] == 0
        assert other.execute("SELECT count(*) FROM announced_current").fetchone()[0] >= 4
        rows = other.execute("SELECT source_id, agency_id FROM opportunities").fetchall()
    assert rows == ([] if held else [("sol:FA890326R0131", agency)])


def test_fetch_lines_counts_each_notice_once(monkeypatch):
    monkeypatch.setattr(fetch, "fetch", lambda url, since: iter(lines()))
    counts = Counter()
    got = run.fetch_lines(SINCE, date(2026, 12, 24), True, counts)
    assert len(got) == len({r["notice_id"] for r in got}) and counts["notices.defense"] == 27
