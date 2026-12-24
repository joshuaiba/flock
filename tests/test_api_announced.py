"""GET /api/announced: contracts announced but not on USAspending yet."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from pipeline.api.app import app, get_conn
from pipeline.sources.announced import load
from pipeline.sources.announced.models import AnnouncedAward

pytestmark = pytest.mark.db
TODAY = date.today()


def item(n: int, **kw) -> AnnouncedAward:
    base = {
        "source": "defensescoop",
        "source_id": f"defensescoop:{n}",
        "article_key": f"defensescoop:{n}",
        "fetched_at": datetime(2026, 12, 24, tzinfo=UTC),
        "announced_on": TODAY - timedelta(days=n),
        "companies": ["Anduril Industries"],
        "value": Decimal(n * 1_000_000),
        "value_type": "ceiling",
        "agency_name": "Department of the Army",
        "description": f"Item {n}",
        "evidence": f"worth ${n} million",
        "url": f"https://x.test/{n}",
        "publisher": "X",
        "is_autonomy": True,
    }
    return AnnouncedAward.model_validate({**base, **kw})


def add_org(db, name: str, merged_into: int | None = None) -> int:
    return db.execute(
        "INSERT INTO organizations (canonical_name, kind, source, source_id, merged_into)"
        " VALUES (%s, 'company', 'usaspending', %s, %s) RETURNING id",
        (name, f"{name}:{merged_into}", merged_into),
    ).fetchone()[0]


@pytest.fixture
def client(db):
    app.dependency_overrides[get_conn] = lambda: db
    yield TestClient(app)
    app.dependency_overrides.clear()


def get(client, **params):
    resp = client.get("/api/announced", params=params)
    assert resp.status_code == 200
    return resp.json()


def test_newest_first_with_what_each_figure_is(client, db):
    anduril = add_org(db, "ANDURIL INDUSTRIES, INC.")
    load.load(
        db,
        [
            item(2, companies=["Lockheed Martin Corp., Aeronautics", "Anduril Industries"]),
            item(1, value=None, value_type="unstated"),
            item(3, is_autonomy=False),
            item(200),  # too old to be news
        ],
    )
    rows = get(client)
    assert [r["description"] for r in rows] == ["Item 1", "Item 2", "Item 3"]
    assert rows[0]["value"] is None and rows[0]["value_type"] == "unstated"
    shared = rows[1]
    assert shared["value"] == 2_000_000 and shared["value_type"] == "ceiling"
    assert shared["shared"] is True and shared["agency_display_name"] == "Army"
    # Each company keeps its own link: the unknown one has none.
    assert [(c["display_name"], c["org_id"]) for c in shared["companies"]] == [
        ("Lockheed Martin", None),
        ("Anduril", anduril),
    ]
    assert shared["org_ids"] == [anduril] and shared["evidence"] == "worth $2 million"
    assert "company_org_ids" not in shared


def test_filters(client, db):
    old = add_org(db, "ANDURIL INDUSTRIES, INC.")
    load.load(db, [item(1), item(2, is_autonomy=False), item(3, companies=["Nobody LLC"])])
    live = add_org(db, "ANDURIL")
    db.execute("UPDATE organizations SET merged_into = %s WHERE id = %s", (live, old))
    assert len(get(client, limit=1)) == 1
    assert [r["description"] for r in get(client, autonomy="true")] == ["Item 1", "Item 3"]
    # A merged organization's announcements are the surviving one's, by either id.
    for org_id in (old, live):
        rows = get(client, org_id=org_id)
        assert [r["description"] for r in rows] == ["Item 1", "Item 2"]
        assert rows[0]["companies"][0]["org_id"] == live
    assert get(client, org_id=999_999) == []


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 101}, {"org_id": 0}, {"org_id": 2**31}])
def test_bad_parameters(client, params):
    assert client.get("/api/announced", params=params).status_code == 422


def test_empty_until_the_migration_is_applied(client, db):
    db.commit()
    db.execute("DROP VIEW announced_current")
    db.commit()
    assert get(client) == [] and get(client, org_id=1) == []
    assert client.get("/api/summary").status_code == 200  # the connection is still good


def test_a_failure_is_a_plain_503(client, db):
    db.execute("ALTER VIEW announced_current RENAME COLUMN evidence TO quote")
    db.commit()
    resp = client.get("/api/announced")  # an unhandled error would be raised here
    assert resp.status_code == 503 and resp.headers["cache-control"] == "no-store"


def test_announced_values_reach_no_other_figure(client, db):
    before = client.get("/api/summary").json()
    load.load(db, [item(1, value=Decimal(20_000_000_000))])
    db.commit()
    after = client.get("/api/summary").json()
    assert before["amount_total"] == after["amount_total"] == 0
    assert after["awards_total"] == 0
