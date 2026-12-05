import json
from datetime import date
from decimal import Decimal

import httpx
import pytest

from pipeline import raw
from pipeline.http import PoliteClient
from pipeline.load.postgres import load_awards
from pipeline.sources.usaspending import fetch, normalize, vehicles
from tests.conftest import FIXTURES

FIX = FIXTURES / "usaspending"


def recorded_pages():
    p1 = json.loads((FIX / "page1.json").read_text())
    p2 = json.loads((FIX / "page2.json").read_text())
    p2["page_metadata"]["hasNext"] = False  # end pagination after the recorded pages
    return {1: p1, 2: p2}


def fixture_transport(seen):
    pages = recorded_pages()

    def handler(req: httpx.Request):
        body = json.loads(req.content)
        seen.append(body)
        return httpx.Response(200, json=pages[body["page"]])

    return httpx.MockTransport(handler)


@pytest.fixture
def lines():
    seen = []
    client = PoliteClient(transport=fixture_transport(seen), sleep=lambda s: None)
    # Awards by keyword only: what the recorded pages answer.
    out = list(fetch.fetch(client, ["drone", "unmanned"], vehicles=False, today=date(2026, 11, 9)))
    return out, seen


def test_build_request_filters():
    req = fetch.build_request({"keywords": ["drone"]}, date(2026, 5, 13), date(2026, 11, 9), page=2)
    f = req["filters"]
    assert f["keywords"] == ["drone"]
    assert f["award_type_codes"] == ["A", "B", "C", "D"]
    assert f["agencies"] == [
        {"type": "awarding", "tier": "toptier", "name": "Department of Defense"}
    ]
    assert f["time_period"][0] == {
        "start_date": "2026-05-13",
        "end_date": "2026-11-09",
        "date_type": "date_signed",
    }
    assert req["limit"] == 100 and req["page"] == 2


def test_fetch_paginates_until_hasnext_false(lines):
    out, seen = lines
    assert [b["page"] for b in seen] == [1, 2]
    assert seen[0]["filters"]["time_period"][0]["start_date"] == "2026-05-13"  # 180-day lookback
    assert len(out) == 6
    assert {"fetched_at", "page", "window", "kind", "match", "record"} <= out[0].keys()
    assert {(line["kind"], line["match"]) for line in out} == {("award", "keywords")}


def test_build_request_for_vehicles_by_recipient():
    req = fetch.build_request(
        {"recipient_search_text": ["ANDURIL", "SHIELD AI"]},
        date(2026, 3, 1),
        date(2026, 4, 30),
        page=1,
        kind="vehicle",
    )
    f = req["filters"]
    assert f["recipient_search_text"] == ["ANDURIL", "SHIELD AI"]
    assert "keywords" not in f
    assert set(f["award_type_codes"]) == {
        "IDV_A",
        "IDV_B",
        "IDV_B_A",
        "IDV_B_B",
        "IDV_B_C",
        "IDV_C",
        "IDV_D",
        "IDV_E",
    }
    assert "Last Date to Order" in req["fields"]


def test_slices_cover_every_day_once_newest_first():
    start, end = date(2024, 1, 1), date(2026, 12, 5)
    got = fetch.slices(start, end)
    assert got[0][1] == end and got[-1][0] == start
    assert all((b - a).days <= fetch.SLICE_DAYS for a, b in got)
    # Each slice starts the day after the one before it ends: no gap, no overlap.
    for (newer_first, _), (_, older_last) in zip(got, got[1:], strict=False):
        assert (newer_first - older_last).days == 1
    assert sum((b - a).days + 1 for a, b in got) == (end - start).days + 1
    # The nightly lookback is one slice, as it was before slicing.
    assert fetch.slices(date(2026, 5, 13), date(2026, 11, 9)) == [
        (date(2026, 5, 13), date(2026, 11, 9))
    ]


def _empty_page(_req):
    return httpx.Response(200, json={"results": [], "page_metadata": {"hasNext": False}})


def test_fetch_asks_for_awards_and_vehicles_by_keyword_and_by_recipient():
    seen = []

    def handler(req: httpx.Request):
        seen.append(json.loads(req.content))
        return _empty_page(req)

    client = PoliteClient(transport=httpx.MockTransport(handler), sleep=lambda s: None)
    list(
        fetch.fetch(
            client, ["drone"], recipients=["ANDURIL"], today=date(2026, 12, 5), lookback_days=400
        )
    )
    # 400 days is three slices; four queries (2 kinds x 2 matches) each walk them.
    assert len(seen) == 12
    kinds = [
        ("vehicle" if "IDV_A" in b["filters"]["award_type_codes"] else "award",
         "recipients" if "recipient_search_text" in b["filters"] else "keywords")
        for b in seen
    ]  # fmt: skip
    assert kinds == (
        [("award", "keywords")] * 3
        + [("award", "recipients")] * 3
        + [("vehicle", "keywords")] * 3
        + [("vehicle", "recipients")] * 3
    )
    newest = seen[0]["filters"]["time_period"][0]
    assert newest["end_date"] == "2026-12-05"
    assert seen[2]["filters"]["time_period"][0]["start_date"] == "2025-10-31"  # 400 days back
    # A long list of recipients is asked a few names at a time: the API refuses
    # a query that names too many.
    seen.clear()
    names = [f"COMPANY {i}" for i in range(fetch.RECIPIENT_BATCH * 2 + 3)]
    list(fetch.fetch(client, ["drone"], recipients=names, vehicles=False, today=date(2026, 12, 5)))
    asked = [b["filters"]["recipient_search_text"] for b in seen[1:]]
    assert [len(a) for a in asked] == [fetch.RECIPIENT_BATCH, fetch.RECIPIENT_BATCH, 3]
    assert sum(asked, []) == names
    # No recipients configured: no recipient queries at all.
    seen.clear()
    list(fetch.fetch(client, ["drone"], today=date(2026, 12, 5)))
    assert len(seen) == 2 and all("keywords" in b["filters"] for b in seen)


def test_a_slice_that_reaches_the_api_cap_is_an_error_not_a_short_answer():
    def handler(req: httpx.Request):
        body = json.loads(req.content)
        rows = [{"generated_internal_id": f"X{body['page']}_{i}"} for i in range(100)]
        return httpx.Response(200, json={"results": rows, "page_metadata": {"hasNext": True}})

    client = PoliteClient(
        transport=httpx.MockTransport(handler), sleep=lambda s: None, min_interval=0
    )
    with pytest.raises(fetch.SliceTooLarge):
        list(fetch.fetch(client, ["drone"], vehicles=False, today=date(2026, 12, 5)))


def vehicle_lines():
    page = json.loads((FIX / "vehicles_page.json").read_text())
    return [
        {
            "fetched_at": "2026-12-05T09:00:00+00:00",
            "page": 1,
            "window": ["2026-03-01", "2026-04-30"],
            "kind": "vehicle",
            "match": "recipient_search_text",
            "record": rec,
        }
        for rec in page["results"]
    ]


def test_normalize_a_vehicle():
    got = {a.source_id: a for a in normalize.normalize(vehicle_lines())}
    v = got["CONT_IDV_W9128Z26DA001_9700"]
    assert v.kind == "vehicle"
    assert v.amount is None  # USAspending says 0: nothing is obligated on a vehicle
    assert v.signed_at == date(2026, 3, 13)
    assert v.ends_at == date(2036, 3, 12)
    assert v.recipient.canonical_name == "ANDURIL INDUSTRIES, INC."
    assert v.description.startswith("ANDURIL ENTERPRISE CONTRACT")
    assert v.url == "https://www.usaspending.gov/award/CONT_IDV_W9128Z26DA001_9700"


def test_vehicle_detail_gives_ceiling_orders_and_whether_it_is_shared():
    d = json.loads((FIX / "vehicle_details.json").read_text())
    one = vehicles.parse(**d["CONT_IDV_W9128Z26DA001_9700"])
    assert one == {
        "ceiling": Decimal("20000000000.0"),
        "ordered": Decimal("257665556.1"),
        "orders": 13,
        "ends_at": date(2036, 3, 12),
        "shared": False,
    }
    many = vehicles.parse(**d["CONT_IDV_N0002424D6306_9700"])
    assert many["shared"] is True and many["ceiling"] == Decimal("982100000.0")
    # "No ceiling" comes back as 0, and is no number at all.
    assert vehicles.parse({"base_and_all_options": 0}, {})["ceiling"] is None
    assert vehicles.parse({}, {}) == {
        "ceiling": None,
        "ordered": Decimal(0),
        "orders": 0,
        "ends_at": None,
        "shared": None,
    }


@pytest.mark.db
def test_vehicles_load_beside_awards_and_only_kept_ones_are_looked_up(db, lines):
    out, _ = lines
    load_awards(db, list(normalize.normalize(out)) + list(normalize.normalize(vehicle_lines())))
    assert db.execute("SELECT kind, count(*) FROM awards GROUP BY 1 ORDER BY 1").fetchall() == [
        ("award", 6),
        ("vehicle", 4),
    ]
    # The classifier keeps the enterprise contract; nothing else is tagged.
    (root,) = db.execute(
        "INSERT INTO tags (slug, source, source_id) VALUES ('autonomy', 'taxonomy', 'autonomy')"
        " RETURNING id"
    ).fetchone()
    (vid,) = db.execute(
        "SELECT id FROM awards WHERE source_id = 'CONT_IDV_W9128Z26DA001_9700'"
    ).fetchone()
    db.execute(
        "INSERT INTO taggings (entity_type, entity_id, tag_id, source, source_id)"
        " VALUES ('award', %s, %s, 'test', 'v')",
        (vid, root),
    )
    db.commit()
    details = json.loads((FIX / "vehicle_details.json").read_text())
    asked = []

    def handler(req: httpx.Request):
        asked.append(req.url.path)
        gid = req.url.path.rstrip("/").rsplit("/", 1)[1]
        return httpx.Response(
            200, json=details[gid]["amounts" if "/idvs/amounts/" in req.url.path else "detail"]
        )

    client = PoliteClient(
        transport=httpx.MockTransport(handler), sleep=lambda s: None, min_interval=0
    )
    stats, raw_lines = vehicles.refresh(db, client)
    assert stats == {"due": 1, "updated": 1, "failed": 0, "with_ceiling": 1}
    assert asked == [
        "/api/v2/awards/CONT_IDV_W9128Z26DA001_9700/",
        "/api/v2/idvs/amounts/CONT_IDV_W9128Z26DA001_9700/",
    ]
    assert raw_lines[0]["source_id"] == "CONT_IDV_W9128Z26DA001_9700"
    assert db.execute(
        "SELECT ceiling, ordered, orders, ends_at, shared, amount FROM awards WHERE id = %s",
        (vid,),
    ).fetchone() == (
        Decimal("20000000000.00"),
        Decimal("257665556.10"),
        13,
        date(2036, 3, 12),
        False,
        None,
    )
    # Fresh figures are not fetched again, and a reload does not wipe them.
    assert vehicles.refresh(db, client)[0]["due"] == 0
    load_awards(db, list(normalize.normalize(vehicle_lines())))
    assert db.execute("SELECT ceiling FROM awards WHERE id = %s", (vid,)).fetchone()[0] == Decimal(
        "20000000000.00"
    )


def test_normalize_first_record(lines):
    out, _ = lines
    award = next(normalize.normalize(out))
    assert award.source == "usaspending"
    assert award.source_id == "CONT_AWD_W15P7T26F0230_9700_W15P7T23D0003_9700"
    assert award.amount == Decimal("224776.0")
    assert award.signed_at == date(2026, 8, 4)
    assert award.description == "PROCURE COMPACT TACTICAL DRONE"
    assert award.url.endswith(award.source_id)
    assert award.recipient.canonical_name == "LEIDOS, INC."
    assert award.recipient.uei == "UE9QJD4KK1L6"
    assert award.recipient.source_id == "uei:UE9QJD4KK1L6"
    assert award.agency.canonical_name == "Department of the Army"
    assert award.agency.parent.canonical_name == "Department of Defense"


def test_normalize_dedupes_repeated_rows(lines):
    out, _ = lines
    assert len(list(normalize.normalize(out + out[:2]))) == 6


def test_snapshot_is_immutable(tmp_path, monkeypatch, lines):
    monkeypatch.setenv("FLOCK_RAW_DIR", str(tmp_path))
    out, _ = lines
    path = raw.write_snapshot("usaspending", date(2026, 11, 9), out)
    assert path == tmp_path / "usaspending" / "2026-11-09.jsonl"
    assert list(raw.read_snapshot(path)) == json.loads(json.dumps(out))
    with pytest.raises(FileExistsError):
        raw.write_snapshot("usaspending", date(2026, 11, 9), out)


@pytest.mark.db
def test_load_is_idempotent(db, lines):
    out, _ = lines
    awards = list(normalize.normalize(out))

    first = load_awards(db, awards)
    assert first.inserted("awards") == 6
    # Leidos appears twice -> 5 distinct recipients + Army, Navy, DoD
    n_orgs = db.execute("SELECT count(*) FROM organizations").fetchone()[0]
    assert first.inserted("organizations") == n_orgs

    second = load_awards(db, awards)
    assert second.inserted("awards") == 0 and second["awards.updated"] == 6
    assert second.inserted("organizations") == 0 and second.inserted("edges") == 0
    assert db.execute("SELECT count(*) FROM awards").fetchone()[0] == 6

    part_of = db.execute(
        """SELECT s.canonical_name, d.canonical_name FROM edges e
           JOIN organizations s ON s.id = e.src_id JOIN organizations d ON d.id = e.dst_id
           WHERE e.rel = 'part_of' ORDER BY 1"""
    ).fetchall()
    assert ("Department of the Army", "Department of Defense") in part_of
