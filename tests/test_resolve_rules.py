"""Merges and parent links decided without a model (pipeline/resolve/rules.py)."""

import io

import httpx
import pytest

from pipeline.http import PoliteClient
from pipeline.load.postgres import LoadStats, upsert_award
from pipeline.models import AwardRecord, OrgRef
from pipeline.resolve import apply, cli, recipients, rules, runner
from tests.resolve_helpers import award, count, dump, org

COSTA_MESA, ATLANTA, ENTERPRISE = "KC3CH2MSK7Q3", "T7XMQQPLGTJ1", "EPJXQLHEJ4Q7"
WATCH = ["ANDURIL", "AEROVIRONMENT", "BLUEHALO"]


class Site:
    """USAspending's recipient pages, from {uei: {...}}; anything else is a 404."""

    def __init__(self, pages=None, status=200):
        self.status, self.requests, self.pages = status, [], {}
        for uei, page in (pages or {}).items():
            self.add(uei, **page)

    def add(self, uei, name="X", level="C", parents=(), street=None, city="TOWN", state="CA"):
        parents = [{"parent_uei": u, "parent_name": n} for u, n in parents]
        first = parents[0] if parents else {"parent_uei": None, "parent_name": None}
        self.pages[f"{recipients.recipient_hash(uei)}-{level}"] = {
            "name": name,
            "uei": uei,
            "recipient_id": f"{recipients.recipient_hash(uei)}-{level}",
            **first,
            "parents": parents,
            "location": {
                "address_line1": street,
                "city_name": city,
                "state_code": state,
                "zip": "92626",
            },
        }

    def client(self):
        def handle(request):
            self.requests.append(str(request.url))
            key = request.url.path.rstrip("/").rsplit("/", 1)[-1]
            if self.status != 200:
                return httpx.Response(self.status, json={})
            page = self.pages.get(key)
            return httpx.Response(200 if page else 404, json=page or {"detail": "none"})

        return PoliteClient(
            transport=httpx.MockTransport(handle), max_retries=0, sleep=lambda s: None
        )


def plan(db, site=None, *, limit=100, **kwargs):
    lookups = recipients.Lookups(db, (site or Site()).client(), limit=limit)
    kwargs.setdefault("watchlist", WATCH)
    kwargs.setdefault("link_min_usd", 50)
    return rules.plan(db, lookups, **kwargs)


def merged(planned):
    return {(m.canonical_id, m.other_id): m.rule for m in planned.merges}


def test_the_recipient_id_is_derived_from_the_uei():
    # Both read off the live search on 2026-12-24.
    assert recipients.recipient_hash(COSTA_MESA) == "1869c03a-77bb-b66c-469b-988719bbec4c"
    assert recipients.recipient_hash("LALWKM623MU7") == "fe5032b4-c053-b1d1-c4c9-7d6d9e770723"


@pytest.mark.parametrize(
    "a, b, same",
    [
        ("AEROVIRONMENT, INC", "AeroVironment Inc.", True),
        ("LOCKHEED MARTIN CORP", "LOCKHEED MARTIN CORPORATION", True),
        ("GULF MASTER LLC", "GULF MASTER L.L.C", True),
        ("ARETE ASSOCIATES", "ARETE ASSOCIATES, INC", True),  # one states no form
        ("EMC INC", "EMC CORPORATION", False),
        ("KINETIC CONCEPTS LLC", "KINETIC CONCEPTS, INC.", False),
    ],
)
def test_legal_forms(a, b, same):
    assert rules.same_form(a, b) is same


def test_watchlisted_matches_whole_leading_words():
    assert rules.watchlisted("ANDURIL INDUSTRIES, INC.", WATCH)
    assert not rules.watchlisted("ANDURILSON LLC", WATCH)
    assert not rules.watchlisted("NORTH ANDURIL LLC", WATCH)


@pytest.mark.db
def test_one_company_with_a_uei_per_site_becomes_one_row(db):
    small = org(db, "ACME SYSTEMS CORPORATION", uei="A" * 12)
    large = org(db, "ACME SYSTEMS CORP.", uei="B" * 12)
    other = org(db, "ACME ROOFING CORPORATION", uei="C" * 12)
    award(db, "1", recipient=large)
    parent = [("P" * 12, "ACME HOLDINGS")]
    site = Site({"A" * 12: {"parents": parent}, "B" * 12: {"parents": parent}})
    planned = plan(db, site)
    # The row with the money survives, so its page keeps its address.
    assert merged(planned) == {(large, small): "same_parent"}
    assert "ACME HOLDINGS" in planned.merges[0].reason

    before = dump(db)
    db.commit()
    assert rules.apply_plan(db, planned)["rule_merged"] == 1
    source, evidence, merge_id = db.execute(
        "SELECT decision_source, evidence, id FROM org_merges"
    ).fetchone()
    assert source == "rule" and evidence[0]["rule"] == "same_parent"
    assert evidence[0]["url"].startswith("https://www.usaspending.gov/recipient/")
    assert db.execute(
        "SELECT merged_into FROM organizations WHERE id = %s", (other,)
    ).fetchone() == (None,)

    # Undo puts everything back, and the rules do not redo it.
    apply.undo(db, merge_id)
    assert dump(db) == before
    again = plan(db, site)
    assert again.merges == [] and again.blocked == [(small, large, "ACME SYSTEMS CORP.")]


@pytest.mark.db
def test_a_name_alone_never_merges(db):
    a = org(db, "SUMMIT TECHNOLOGIES INC", uei="A" * 12)
    b = org(db, "SUMMIT TECHNOLOGIES, INC.", uei="B" * 12)
    c, d = org(db, "ANDURIL LLC", uei="C" * 12), org(db, "ANDURIL INC", uei="D" * 12)
    site = Site(
        {
            "A" * 12: {"parents": [("A" * 12, "SUMMIT TECHNOLOGIES INC")], "street": "1 ELM ST"},
            "B" * 12: {"parents": [("B" * 12, "SUMMIT TECHNOLOGIES, INC.")], "street": "9 OAK ST"},
        }
    )
    planned = plan(db, site)
    assert planned.merges == []  # and a different legal form is not saved by the watchlist
    assert planned.unexplained == [[a, b], [c, d]]


@pytest.mark.db
@pytest.mark.parametrize(
    "a, b, rule",
    [
        (
            {"parents": [("Q" * 12, "BIG HOLDINGS INC")]},
            {"parents": [("R" * 12, "BIG HOLDINGS, INC.")]},
            "parent_name",
        ),
        ({"street": "1 ELM STREET"}, {"street": "1 ELM ST"}, "same_address"),
        ({}, {"parents": [("A" * 12, "SUMMIT")]}, "same_parent"),  # one is the other's parent
    ],
)
def test_what_corroborates_a_name(db, a, b, rule):
    left = org(db, "SUMMIT TECHNOLOGIES INC", uei="A" * 12)
    right = org(db, "SUMMIT TECHNOLOGIES, INC.", uei="B" * 12)
    planned = plan(db, Site({"A" * 12: a, "B" * 12: b}))
    assert merged(planned) == {(left, right): rule}


@pytest.mark.db
def test_the_watchlist_joins_a_site_with_no_parent_on_file(db):
    """Anduril Atlanta, as USAspending has it: it names only itself as parent."""
    main = org(db, "ANDURIL INDUSTRIES, INC.", uei=COSTA_MESA)
    atlanta = org(db, "ANDURIL INDUSTRIES, INC.", uei=ATLANTA, source_id="atlanta")
    llc = org(db, "ANDURIL LLC", uei="JJP3TT4EA9G7")
    award(db, "1", recipient=main)
    site = Site(
        {
            COSTA_MESA: {"parents": [(ENTERPRISE, "ANDURIL INDUSTRIES  INC.")]},
            ATLANTA: {"level": "P", "parents": [(ATLANTA, "ANDURIL INDUSTRIES, INC.")]},
        }
    )
    planned = plan(db, site)
    assert merged(planned) == {(main, atlanta): "watchlist"}
    assert llc not in {m.other_id for m in planned.merges}


@pytest.mark.db
def test_a_recorded_non_match_keeps_whole_groups_apart(db):
    a = org(db, "ANDURIL INC", uei="A" * 12, source_id="a")
    b = org(db, "ANDURIL INC", uei="B" * 12, source_id="b")
    c = org(db, "ANDURIL INC", uei="C" * 12, source_id="c")
    award(db, "1", recipient=a)
    (run_id,) = db.execute(
        "INSERT INTO agent_runs (agent_name, model, status, started_at, finished_at)"
        " VALUES ('resolver', 'm', 'ok', now(), now()) RETURNING id"
    ).fetchone()
    apply._record_non_match(db, b, c, 0.9, "different UEIs", run_id)
    planned = plan(db)
    # a and b join; c may not follow a into a group that holds b.
    assert merged(planned) == {(a, b): "watchlist"}
    assert (b, c, "ANDURIL INC") in planned.blocked

    # The agent's word can be set aside on request, and then really merges.
    db.commit()
    planned = plan(db, override_agent=True)
    assert merged(planned) == {(a, b): "watchlist", (a, c): "watchlist"}
    db.commit()
    assert rules.apply_plan(db, planned) | {"failures": []} == {
        "rule_merged": 2,
        "parent_links": 0,
        "failed": 0,
        "failures": [],
    }


@pytest.mark.db
def test_a_persons_verdict_is_never_overridden(db):
    a = org(db, "ANDURIL INC", uei="A" * 12, source_id="a")
    b = org(db, "ANDURIL INC", uei="B" * 12, source_id="b")
    (run_id,) = db.execute(
        "INSERT INTO agent_runs (agent_name, model, status, started_at, finished_at)"
        " VALUES ('resolver', 'm', 'ok', now(), now()) RETURNING id"
    ).fetchone()
    (pending,) = db.execute(
        "INSERT INTO pending_merges (left_org_id, right_org_id, decision, agent_run_id)"
        " VALUES (%s, %s, 'unsure', %s) RETURNING id",
        (a, b, run_id),
    ).fetchone()
    apply.resolve_pending(db, pending, "rejected")
    assert plan(db, override_agent=True).merges == []


@pytest.mark.db
def test_a_row_with_only_a_name_joins_the_one_company_it_can_mean(db):
    main = org(db, "ANDURIL INDUSTRIES, INC.", uei=COSTA_MESA)
    named = org(db, "Anduril Industries Inc.", source="dod_contracts")
    stranger = org(db, "Summit Technologies Inc.", source="dod_contracts")
    org(db, "SUMMIT TECHNOLOGIES INC", uei="A" * 12)
    planned = plan(db)
    assert merged(planned) == {(main, named): "name_only"}
    assert stranger not in {m.other_id for m in planned.merges}


@pytest.mark.db
def test_a_subsidiary_is_linked_to_its_parent_not_merged(db):
    boeing = org(db, "THE BOEING COMPANY", uei="A" * 12)
    insitu = org(db, "INSITU, INC.", uei="B" * 12)
    tiny = org(db, "TINY SUBSIDIARY LLC", uei="C" * 12)
    sold = org(db, "TWICE SOLD INC", uei="D" * 12)
    award(db, "1", recipient=insitu)
    award(db, "2", recipient=sold)
    parent = {"parents": [("N" * 12, "THE BOEING COMPANY")]}  # a UEI we do not hold
    two = {"parents": [("N" * 12, "THE BOEING COMPANY"), ("M" * 12, "BATTELLE")]}
    planned = plan(db, Site({"B" * 12: parent, "C" * 12: parent, "D" * 12: two}))
    assert planned.merges == []
    assert [(x.child_id, x.parent_id) for x in planned.links] == [(insitu, boeing)]
    assert sold not in {x.child_id for x in planned.links}  # which owner is current?
    assert tiny not in {x.child_id for x in planned.links}  # too small to look up
    db.commit()
    rules.apply_plan(db, planned)
    rules.apply_plan(db, planned)  # idempotent
    assert db.execute(
        "SELECT src_id, rel, dst_id, source FROM edges WHERE src_type = 'organization'"
    ).fetchall() == [(insitu, "part_of", boeing, rules.EDGE_SOURCE)]
    # Its awards stay its own.
    assert count(db, "awards", "recipient_id = %s", (insitu,)) == 1


@pytest.mark.db
def test_a_nightly_reload_lands_on_the_merged_row(db):
    def load(uei, sid):
        ref = OrgRef(
            source="usaspending",
            source_id=f"uei:{uei}",
            canonical_name="ANDURIL INDUSTRIES, INC.",
            kind="company",
            uei=uei,
        )
        record = AwardRecord(
            source="usaspending", source_id=sid, fetched_at="2026-12-24T00:00:00Z", recipient=ref,
            amount=100,
        )  # fmt: skip
        return upsert_award(db, record, LoadStats())

    load(COSTA_MESA, "1")
    load(ATLANTA, "2")
    db.commit()
    rules.apply_plan(db, plan(db))
    for uei, sid in ((COSTA_MESA, "1"), (ATLANTA, "2"), (ATLANTA, "3")):
        load(uei, sid)
    assert db.execute("SELECT count(DISTINCT recipient_id), count(*) FROM awards").fetchone() == (
        1,
        3,
    )
    assert plan(db).merges == []


@pytest.mark.db
def test_lookups_are_cached_limited_and_give_up(db):
    for i, c in enumerate("ABCDE"):
        org(db, "SUMMIT TECHNOLOGIES INC", uei=c * 12, source_id=str(i))
    site = Site({c * 12: {} for c in "ABCDE"})
    planned = plan(db, site, limit=3)
    assert planned.lookups == 3 and planned.unanswered == 2
    assert plan(db, site, limit=3).lookups == 2  # the first three came from the cache

    down = Site(status=503)
    db.execute("DELETE FROM http_cache")
    planned = plan(db, down)
    assert len(down.requests) == recipients.Lookups.MAX_FAILURES and planned.unanswered == 5


@pytest.mark.db
def test_the_pass_merges_by_rule_before_the_agent(db):
    org(db, "ANDURIL INDUSTRIES, INC.", uei=COSTA_MESA)
    org(db, "ANDURIL INDUSTRIES, INC.", uei=ATLANTA, source_id="atlanta")
    db.commit()
    dry = runner.run(db, limit=0, dry_run=True, http=Site().client())
    assert dry["rule_merged"] == 1 and count(db, "org_merges") == 0
    stats = runner.run(db, limit=10, http=Site().client())  # needs no model
    assert stats["rule_merged"] == 1 and stats["candidates"] == 0 and stats["failed"] == 0


@pytest.mark.db
def test_a_broken_rules_step_does_not_sink_the_pass(db, monkeypatch):
    monkeypatch.setattr(rules, "plan", lambda *a, **k: 1 / 0)
    stats = runner.run(db, limit=0, http=Site().client())
    assert stats["failed"] == 1 and "ZeroDivisionError" in stats["failures"][0]["error"]


@pytest.mark.db
def test_the_rules_command(db):
    org(db, "ANDURIL INDUSTRIES, INC.", uei=COSTA_MESA)
    org(db, "ANDURIL INDUSTRIES, INC.", uei=ATLANTA, source_id="atlanta")
    db.commit()
    out = io.StringIO()
    args = {"conn": db, "stdout": out, "http": Site().client()}
    assert cli.main(["rules", "--dry-run"], **args) == 0
    assert "[watchlist]" in out.getvalue() and "DRY RUN" in out.getvalue()
    assert count(db, "org_merges") == 0
    assert cli.main(["rules"], **args) == 0
    assert "applied: 1 merges" in out.getvalue() and count(db, "org_merges") == 1
