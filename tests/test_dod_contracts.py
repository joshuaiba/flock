import json
from collections import Counter
from datetime import date, datetime

import httpx
import psycopg
import pytest

from pipeline.http import PoliteClient
from pipeline.sources.dod_contracts import fetch, normalize, run
from tests.conftest import FIXTURES
from tests.fakes import FakeProvider, text_of

FIX = FIXTURES / "dod_contracts"
JAN27 = (FIX / "article_4042540.html").read_text()


def test_parse_rss():
    articles = fetch.parse_rss((FIX / "rss.xml").read_text())
    assert len(articles) == 10
    a = articles[0]
    assert a.article_id == "4645461"
    assert a.url.startswith("https://www.war.gov/News/Contracts/Contract/Article/4645461/")
    assert a.announced_on == date(2026, 11, 9)


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Contracts For Jan. 27, 2025", date(2025, 1, 27)),
        ("Contracts for Sept. 3, 2026", date(2026, 9, 3)),
        ("Contracts for June 6, 2025", date(2025, 6, 6)),
        ("Something else", None),
    ],
)
def test_title_date(title, expected):
    assert fetch.title_date(title) == expected


def test_split_paragraphs_handles_sections_and_unclosed_p():
    paras = normalize.split_paragraphs(JAN27)
    assert len(paras) == 12  # 6 Air Force + 5 Navy + 1 DFAS; headers + footnote dropped
    assert [p.index for p in paras] == list(range(12))
    assert paras[0].section == "AIR FORCE"
    assert paras[0].text.startswith("General Electric Co., GE Edison Works, Cincinnati, Ohio")
    # unclosed <p>: first paragraph must not swallow the second
    assert "Raytheon" not in paras[0].text
    assert paras[6].section == "NAVY"
    assert paras[-1].section == "DEFENSE FINANCE AND ACCOUNTING SERVICE"
    assert "&amp;" not in paras[9].text and "Bayonne Dry Dock & Repair" in paras[10].text
    assert not any(p.text.startswith("*") for p in paras)


def test_second_fixture_splits():
    paras = normalize.split_paragraphs((FIX / "article_4208884.html").read_text())
    assert len(paras) == 13
    assert {p.section for p in paras} == {
        "ARMY",
        "NAVY",
        "DEFENSE ADVANCED RESEARCH PROJECTS AGENCY",
        "AIR FORCE",
    }


def test_page_meta():
    meta = normalize.page_meta(JAN27)
    assert fetch.article_id(meta["url"]) == "4042540"
    assert fetch.title_date(meta["title"]) == date(2025, 1, 27)


def _client(handler, seen):
    def h(req):
        seen.append(req)
        return handler(req)

    return PoliteClient(transport=httpx.MockTransport(h), sleep=lambda s: None, max_retries=0)


ARTICLE = fetch.Article(
    "4042540",
    "https://www.war.gov/News/Contracts/Contract/Article/4042540/x/",
    "Contracts For Jan. 27, 2025",
)


def test_blocked_without_unlocker_fails_loudly():
    seen = []
    client = _client(lambda r: httpx.Response(403, text="Access Denied"), seen)
    with pytest.raises(fetch.BlockedError, match="BRIGHTDATA_API_KEY"):
        fetch.fetch_article_html(client, ARTICLE, None)
    assert len(seen) == 1 and seen[0].headers["User-Agent"].startswith("flock/")


def test_unlocker_used_only_after_direct_403(monkeypatch):
    seen = []

    def handler(req):
        if req.url.host == "api.brightdata.com":
            return httpx.Response(200, text=JAN27)
        return httpx.Response(403)

    client = _client(handler, seen)
    monkeypatch.delenv("BRIGHTDATA_API_KEY", raising=False)
    assert fetch.BrightDataUnlocker.from_env(client) is None
    monkeypatch.setenv("BRIGHTDATA_API_KEY", "k")
    monkeypatch.setenv("BRIGHTDATA_ZONE", "z")
    html, via = fetch.fetch_article_html(client, ARTICLE, fetch.BrightDataUnlocker.from_env(client))
    assert via == "brightdata" and html == JAN27
    assert [r.url.host for r in seen] == ["www.war.gov", "api.brightdata.com"]
    bd = seen[1]
    assert bd.headers["Authorization"] == "Bearer k"
    assert (
        httpx.Request("POST", "x", json={"zone": "z", "url": ARTICLE.url, "format": "raw"}).content
        == bd.content
    )


def test_direct_success_skips_unlocker():
    seen = []
    client = _client(lambda r: httpx.Response(200, text=JAN27), seen)
    unlocker = fetch.BrightDataUnlocker(client, "k", "z")
    assert fetch.fetch_article_html(client, ARTICLE, unlocker) == (JAN27, "direct")
    assert len(seen) == 1


def test_unlocker_error_is_blocked():
    client = _client(lambda r: httpx.Response(401, text="bad key"), [])
    with pytest.raises(fetch.BlockedError, match="401"):
        fetch.BrightDataUnlocker(client, "k", "z").fetch(ARTICLE.url)


def fake_extraction(prompt, info=None):
    if "Aktarius LLC" in prompt:  # multiple-award paragraph
        return {
            "awardees": [
                {
                    "contractor": "Aktarius LLC",
                    "location": "Panama City, Florida",
                    "contract_number": "FA4877-25-D-0008",
                    "small_business": False,
                },
                {
                    "contractor": "DAP Construction Management LLC",
                    "location": "Phoenix, Arizona",
                    "contract_number": "FA4877-25-D-0009",
                    "small_business": False,
                },
            ],
            "amount_usd": 350000000,
            "amount_type": "ceiling",
            "contract_number": None,
            "awarding_office": "Air Force Civil Engineer Center, Tyndall AFB, Florida",
            "description": "Construction program.",
            "completion_date": "2032-01-27",
            "is_modification": False,
        }
    name = text_of(prompt).split(",", 1)[0]
    return {
        "awardees": [
            {"contractor": name, "location": None, "contract_number": None, "small_business": False}
        ],
        "amount_usd": 1e7,
        "amount_type": "obligation",
        "contract_number": "FA8604-25-D-B001",
        "awarding_office": None,
        "description": "Stuff.",
        "completion_date": None,
        "is_modification": False,
    }


def _lines():
    return [run._line(ARTICLE, JAN27, "inbox")]


@pytest.mark.db
def test_announcements_are_stored_apart_from_awards(db, monkeypatch):
    provider = FakeProvider(fake_extraction)
    monkeypatch.setattr(run.llm, "get_provider", lambda: provider)
    monkeypatch.setattr(run.facts, "might_matter", lambda text: True)

    counts = Counter()
    out = run.load_articles(db, _lines(), counts)
    assert counts["extractions"] == 12 and len(provider.calls) == 12
    # The fake gives most paragraphs a $10M value their text does not state.
    assert out["announced_awards.inserted"] == 1 and counts["dropped.value_not_in_text"] == 11
    row = db.execute(
        "SELECT value, value_type, announced_on, agency_name, contract_keys, extraction_model"
        " FROM announced_awards"
    ).fetchone()
    assert row == (
        350_000_000,
        "ceiling",
        date(2025, 1, 27),
        "Department of the Air Force",
        ["FA487725D0008", "FA487725D0009"],
        "fake:test",
    )
    # A ceiling must never be counted as an award.
    assert db.execute("SELECT count(*) FROM awards").fetchone()[0] == 0
    assert run.loaded_article_ids(db) == {"4042540"}

    run.load_articles(db, _lines(), Counter())  # already read: no LLM calls
    assert len(provider.calls) == 12


@pytest.mark.db
def test_extraction_stops_when_the_model_is_exhausted(db, monkeypatch):
    """Out of credit after three paragraphs: no more requests, and the article
    is dropped whole so a later run redoes it instead of leaving it partial."""
    from pydantic_ai.exceptions import ModelHTTPError
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel

    from tests.fakes import first_user_prompt

    requests = []

    def respond(messages, info):
        requests.append(1)
        if len(requests) > 3:
            raise ModelHTTPError(402, "claude-haiku-5-5", {"error": {"type": "billing_error"}})
        return ModelResponse(
            parts=[TextPart(json.dumps(fake_extraction(first_user_prompt(messages))))]
        )

    provider = run.llm.Provider(
        name="anthropic:claude-haiku-5-5",
        model=FunctionModel(respond),
        min_interval=0.0,
        sleep=lambda s: None,
    )
    monkeypatch.setattr(run.llm, "get_provider", lambda: provider)
    second = {**_lines()[0], "article_id": "9999999"}

    monkeypatch.setattr(run.facts, "might_matter", lambda text: True)
    counts = Counter()
    out = run.load_articles(db, [*_lines(), second], counts)
    assert len(requests) == 4  # the second article is never started
    assert counts["extractions.failed"] == 1 and out["stopped"] == "model billing error"
    assert run.loaded_article_ids(db) == set()
    assert db.execute("SELECT count(*) FROM announced_awards").fetchone()[0] == 0


def test_inbox_picks_up_saved_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "INBOX", tmp_path)
    (tmp_path / "saved.html").write_text(JAN27)
    (tmp_path / "junk.html").write_text("<html>nothing</html>")
    lines = run.inbox_lines(set())
    assert [ln["article_id"] for ln in lines] == ["4042540"]
    assert lines[0]["announced_on"] == "2025-01-27" and lines[0]["via"] == "inbox"
    assert run.inbox_lines({"4042540"}) == []


@pytest.mark.db
def test_main_commits_announcements_and_agent_runs(db, tmp_path, monkeypatch):
    """main() must leave its rows committed: visible to a new connection afterwards."""
    dsn = psycopg.conninfo.make_conninfo(db.info.dsn, password=db.info.password)
    monkeypatch.setenv("FLOCK_RAW_DIR", str(tmp_path / "raw"))
    monkeypatch.setattr(run, "connect", lambda: psycopg.connect(dsn))
    monkeypatch.setattr(run, "fetch_lines", lambda skip, max_articles, counts: _lines())
    monkeypatch.setattr(run.llm, "get_provider", lambda: FakeProvider(fake_extraction))
    monkeypatch.setattr(run.facts, "might_matter", lambda text: True)

    assert run.main([]) == 0

    with psycopg.connect(dsn) as other:
        assert other.execute("SELECT count(*) FROM announced_awards").fetchone()[0] == 1
        assert other.execute(
            "SELECT count(*), count(DISTINCT input_ref) FROM agent_runs"
            " WHERE agent_name = 'extract:ContractAnnouncement' AND status = 'ok'"
        ).fetchone() == (12, 12)
        assert other.execute(
            "SELECT count(*) FROM agent_runs WHERE input_ref LIKE '4042540:%'"
        ).fetchone() == (12,)


@pytest.mark.db
def test_main_skips_extraction_when_over_the_monthly_budget(db, tmp_path, monkeypatch, capsys):
    from datetime import UTC

    from pipeline.agents import settings as agent_settings
    from tests.test_costs import SONNET, spend

    dsn = psycopg.conninfo.make_conninfo(db.info.dsn, password=db.info.password)
    spend(db, "classifier", SONNET, 1_000_000, 0, at=datetime.now(UTC))  # $2 this month
    monkeypatch.setenv("MONTHLY_LLM_BUDGET_USD", "2")
    agent_settings.reset_settings()
    monkeypatch.setenv("FLOCK_RAW_DIR", str(tmp_path / "raw"))
    monkeypatch.setattr(run, "connect", lambda: psycopg.connect(dsn))
    monkeypatch.setattr(run, "fetch_lines", lambda skip, max_articles, counts: _lines())
    called = []
    monkeypatch.setattr(run.llm, "get_provider", lambda: called.append(1))

    assert run.main([]) == 0  # skipped, not failed
    emitted = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert emitted["over_budget"].startswith("monthly LLM budget reached")
    assert emitted["articles"] == 1 and "extractions" not in emitted and called == []
    with psycopg.connect(dsn) as other:
        assert other.execute("SELECT count(*) FROM announced_awards").fetchone()[0] == 0
        # Nothing loaded, so the article is not marked done: a later run extracts it.
        assert run.loaded_article_ids(other) == set()


def test_main_configures_tracing(tmp_path, monkeypatch):
    from pipeline.agents import tracing

    calls = []
    monkeypatch.setattr(tracing, "configure_tracing", lambda: calls.append("tracing") or False)
    monkeypatch.setenv("FLOCK_RAW_DIR", str(tmp_path / "raw"))
    monkeypatch.setattr(run, "fetch_lines", lambda skip, max_articles, counts: [])
    assert run.main(["--no-load"]) == 0
    assert calls == ["tracing"]
