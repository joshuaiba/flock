import io
import json
import zipfile
from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest

from pipeline import raw
from pipeline.http import PoliteClient
from pipeline.load.postgres import load_awards
from pipeline.sources.usaspending import fetch, normalize, run, transactions, vehicles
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
    # Two pages of the lookback's awards, two of the older ones changed in it.
    assert [b["page"] for b in seen] == [1, 2, 1, 2]
    assert seen[0]["filters"]["time_period"][0]["start_date"] == "2026-05-13"  # 180-day lookback
    assert len(out) == 12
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
    # 400 days is three slices of the keyword query for awards and two of the
    # others, which match less; each then asks once more for the awards signed
    # before the lookback and changed since.
    assert len(seen) == 13
    kinds = [
        ("vehicle" if "IDV_A" in b["filters"]["award_type_codes"] else "award",
         "recipients" if "recipient_search_text" in b["filters"] else "keywords")
        for b in seen
    ]  # fmt: skip
    assert kinds == (
        [("award", "keywords")] * 4
        + [("award", "recipients")] * 3
        + [("vehicle", "keywords")] * 3
        + [("vehicle", "recipients")] * 3
    )
    newest = seen[0]["filters"]["time_period"][0]
    assert newest["end_date"] == "2026-12-05"
    assert seen[2]["filters"]["time_period"][0]["start_date"] == "2025-10-31"  # 400 days back
    # No date_type: latest action on or after the start, signed by the end.
    assert seen[3]["filters"]["time_period"] == [
        {"start_date": "2025-10-31", "end_date": "2025-10-31"}
    ]
    # A long list of recipients is asked a few names at a time: the API refuses
    # a query that names too many.
    seen.clear()
    names = [f"COMPANY {i}" for i in range(fetch.RECIPIENT_BATCH * 2 + 3)]
    list(fetch.fetch(client, ["drone"], recipients=names, vehicles=False, today=date(2026, 12, 5)))
    asked = [b["filters"]["recipient_search_text"] for b in seen[2::2]]
    assert [len(a) for a in asked] == [fetch.RECIPIENT_BATCH, fetch.RECIPIENT_BATCH, 3]
    assert sum(asked, []) == names
    # So are keywords, more at a time.
    seen.clear()
    terms = [f"term {i}" for i in range(fetch.KEYWORD_BATCH + 1)]
    list(fetch.fetch(client, terms, vehicles=False, today=date(2026, 12, 5)))
    assert [len(b["filters"]["keywords"]) for b in seen[::2]] == [fetch.KEYWORD_BATCH, 1]
    # No recipients configured: no recipient queries at all.
    seen.clear()
    list(fetch.fetch(client, ["drone"], today=date(2026, 12, 5)))
    assert len(seen) == 4 and all("keywords" in b["filters"] for b in seen)


def test_a_backfill_is_done_in_chunks_and_taken_up_where_it_stopped(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOCK_RAW_DIR", str(tmp_path))
    asked = []

    def fake_fetch(client, keywords, *, recipients, today, lookback_days, carry_in):
        if len(asked) == 2 and "fail" in state:
            raise RuntimeError("the API went away")
        asked.append((today - timedelta(days=lookback_days), today, carry_in))
        return []

    state = {"fail"}
    monkeypatch.setattr(run.fetch, "fetch", fake_fetch)
    days = 3 * 366 - 1  # three chunks
    with pytest.raises(RuntimeError):
        run.main(["--lookback-days", str(days), "--no-load"])
    state.clear()
    run.main(["--lookback-days", str(days), "--no-load"])
    today, first = date.today(), date.today() - timedelta(days=days)
    # The two finished chunks were not asked for again.
    assert [a[1] for a in asked] == [today, today - timedelta(366), today - timedelta(732)]
    assert asked[-1][0] == first
    # Every day once; only the oldest chunk brings in the older awards.
    assert all((a[0] - b[1]).days == 1 for a, b in zip(asked, asked[1:], strict=False))
    assert [a[2] for a in asked] == [False, False, True]
    # The nightly run of the same day is its own snapshot.
    run.main(["--no-load"])
    assert asked[-1] == (today - timedelta(days=180), today, True)
    # Elsewhere, with no snapshots, --until takes it up.
    monkeypatch.setenv("FLOCK_RAW_DIR", str(tmp_path / "elsewhere"))
    until = today - timedelta(days=732)
    run.main(["--lookback-days", str(days), "--until", str(until), "--no-load"])
    assert asked[-1] == (first, until, True) and len(asked) == 5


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


GID = "CONT_AWD_W15P7T26F0230_9700_W15P7T23D0003_9700"


def _action(n: int, day: str, amount, mod: str) -> dict:
    """A row as POST /api/v2/transactions/ gives it (fields we do not read left out)."""
    return {
        "id": f"CONT_TX_9700_9700_W15P7T26F0230_{mod}_W15P7T23D0003_0",
        "action_date": day,
        "action_type": None if n == 0 else "C",
        "modification_number": mod,
        "federal_action_obligation": amount,
    }


def _tagged(db, awards) -> dict[str, int]:
    """Load the recorded awards and have the classifier keep all but one."""
    load_awards(db, awards)
    (root,) = db.execute(
        "INSERT INTO tags (slug, source, source_id) VALUES ('autonomy', 'taxonomy', 'autonomy')"
        " RETURNING id"
    ).fetchone()
    ids = dict(db.execute("SELECT source_id, id FROM awards ORDER BY id").fetchall())
    for gid, award_id in list(ids.items())[:-1]:
        db.execute(
            "INSERT INTO taggings (entity_type, entity_id, tag_id, source, source_id)"
            " VALUES ('award', %s, %s, 'test', %s)",
            (award_id, root, gid),
        )
    db.commit()
    return ids


@pytest.mark.db
def test_transactions_are_stored_and_fetched_again_only_when_the_amount_changes(db, lines):
    awards = list(normalize.normalize(lines[0]))
    ids = _tagged(db, awards)
    answers = {GID: [_action(0, "2026-08-04", 224776.0, "0")]}
    asked = []

    def handler(req: httpx.Request):
        body = json.loads(req.content)
        asked.append(body["award_id"])
        return httpx.Response(
            200,
            json={
                "results": answers.get(body["award_id"], []),
                "page_metadata": {"hasNext": False},
            },
        )

    client = PoliteClient(
        transport=httpx.MockTransport(handler), sleep=lambda s: None, min_interval=0
    )
    # A run that stops at its limit leaves the rest to the next.
    first, _ = transactions.refresh(db, client, limit=2)
    assert (first["due"], first["updated"], first["left"]) == (5, 2, 3)
    rest, raw_lines = transactions.refresh(db, client)
    assert (rest["due"], rest["updated"], rest["left"]) == (3, 3, 0)
    assert len(raw_lines) == 3
    assert len(asked) == len(set(asked)) == 5  # the award the classifier dropped is not asked
    assert transactions.refresh(db, client)[0]["due"] == 0

    paid = "SELECT day, amount FROM award_obligations WHERE award_id = %s ORDER BY day"
    assert db.execute(paid, (ids[GID],)).fetchall() == [(date(2026, 8, 4), Decimal("224776.00"))]

    # A modification adds money and the search reports the new total.
    changed = [a.model_copy(update={"amount": Decimal("300000")})
               if a.source_id == GID else a for a in awards]  # fmt: skip
    load_awards(db, changed)
    # Before its actions are fetched, the money we cannot date is on the signing day.
    assert db.execute(paid, (ids[GID],)).fetchall() == [(date(2026, 8, 4), Decimal("300000.00"))]
    answers[GID] = [
        _action(0, "2026-08-04", 224776.0, "0"),
        _action(1, "2026-09-01", 100000.0, "P00001"),
        _action(2, "2026-09-10", -24776, "P00002"),
        _action(3, "2026-09-11", None, "P00003"),
    ]
    again, _ = transactions.refresh(db, client)
    assert (again["due"], again["updated"], again["unbalanced"]) == (1, 1, 0)
    assert again["award_transactions.inserted"] == 3
    assert db.execute(paid, (ids[GID],)).fetchall() == [
        (date(2026, 8, 4), Decimal("224776.00")),
        (date(2026, 9, 1), Decimal("100000.00")),
        (date(2026, 9, 10), Decimal("-24776.00")),
    ]

    # An action the source withdraws goes, and what is left unexplained is counted once.
    load_awards(db, awards)
    answers[GID] = answers[GID][:2]
    last, _ = transactions.refresh(db, client)
    assert last["award_transactions.deleted"] == 2 and last["unbalanced"] == 1
    assert db.execute(paid, (ids[GID],)).fetchall() == [
        (date(2026, 8, 4), Decimal("124776.00")),
        (date(2026, 9, 1), Decimal("100000.00")),
    ]


@pytest.mark.db
def test_a_transactions_run_is_bounded_and_gives_up_when_the_api_is_down(db, lines):
    _tagged(db, list(normalize.normalize(lines[0])))
    down = PoliteClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(500)),
        sleep=lambda s: None,
        min_interval=0,
        max_retries=0,
    )
    out, raw_lines = transactions.refresh(db, down)
    assert out["failed"] == transactions.MAX_CONSECUTIVE_FAILURES and "stopped" in out
    assert raw_lines == [] and out["left"] == 5
    ticks = iter([0, 0, 61])
    ok = PoliteClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200, json={"results": [], "page_metadata": {"hasNext": False}}
            )
        ),
        sleep=lambda s: None,
        min_interval=0,
    )
    out, _ = transactions.refresh(db, ok, max_seconds=60, clock=lambda: next(ticks))
    assert (out["updated"], out["stopped"]) == (1, "time limit")


def _download(rows: list[tuple]) -> bytes:
    """The zip a transaction download gives: our columns, and an empty subawards file."""
    text = "\ufeff" + "\n".join(
        [",".join(transactions.CSV_COLUMNS), *(",".join(map(str, r)) for r in rows)]
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Contracts_PrimeTransactions_2026-12-24_H11M40S03_1.csv", text)
        z.writestr("Contracts_Subawards_2026-12-24_H11M40S10.csv", "")
    return buf.getvalue()


@pytest.mark.db
def test_many_awards_come_in_one_download_with_the_same_ids(db, lines, monkeypatch):
    awards = list(normalize.normalize(lines[0]))
    ids = _tagged(db, awards)
    kept = list(ids)[:-1]
    missing = next(g for g in kept if g != GID)
    monkeypatch.setattr(transactions, "BULK_MIN", 5)
    amount = {a.source_id: a.amount for a in awards}
    key = "9700_9700_W15P7T26F0230_{}_W15P7T23D0003_0"
    rows = [
        (g, f"x_{g}", "2026-08-04", amount[g], "0", "") for g in kept if g not in (GID, missing)
    ]
    rows += [
        (GID, key.format("0"), "2026-08-04", 324776, "0", ""),
        (GID, key.format("P00001"), "2026-09-01", -100000, "P00001", "C"),
        # Another award with the same contract number is not ours.
        ("CONT_AWD_W15P7T26F0230_4732_OTHER_4732", "y", "2026-08-05", 5, "0", ""),
    ]
    asked, state = [], {"polls": 0, "up": True}

    def handler(req: httpx.Request):
        path = req.url.path
        asked.append(path)
        if path.endswith("/download/transactions/"):
            body = json.loads(req.content)
            assert len(body["filters"]["award_ids"]) == 5
            assert body["columns"] == list(transactions.CSV_COLUMNS)
            return httpx.Response(200 if state["up"] else 500, json={"file_name": "f.zip"})
        if path.endswith("/download/status"):
            state["polls"] += 1
            done = state["polls"] > 2
            return httpx.Response(
                200,
                json={
                    "status": "finished" if done else "running",
                    "file_url": "https://files.usaspending.gov/f.zip",
                },
            )
        if path == "/f.zip":
            return httpx.Response(200, content=_download(rows))
        gid = json.loads(req.content)["award_id"]
        action = {**_action(0, "2026-08-04", float(amount[gid]), "0"), "id": f"cont_tx_{gid}"}
        return httpx.Response(200, json={"results": [action], "page_metadata": {"hasNext": False}})

    client = PoliteClient(
        transport=httpx.MockTransport(handler), sleep=lambda s: None, min_interval=0, max_retries=0
    )
    out, raw_lines = transactions.refresh(db, client, sleep=lambda s: None)
    assert (out["updated"], out["downloads"], out["unbalanced"], out["left"]) == (5, 1, 0, 0)
    assert state["polls"] == 3 and len(raw_lines) == 5
    assert asked[-1] == "/api/v2/transactions/" and asked.count(asked[-1]) == 1  # the missing one
    assert db.execute(
        "SELECT source_id, action_date, amount, action_type FROM award_transactions"
        " WHERE award_id = %s ORDER BY action_date",
        (ids[GID],),
    ).fetchall() == [
        (f"CONT_TX_{key.format('0')}", date(2026, 8, 4), Decimal("324776.00"), None),
        (f"CONT_TX_{key.format('P00001')}", date(2026, 9, 1), Decimal("-100000.00"), "C"),
    ]
    # Downloads down: the same awards one at a time, replacing what was there.
    db.execute("UPDATE awards SET transactions_fetched_at = NULL")
    db.commit()
    state["up"] = False
    out, _ = transactions.refresh(db, client, sleep=lambda s: None)
    assert (out["updated"], out["downloads"], out["downloads_failed"]) == (5, 0, 1)
    assert db.execute("SELECT count(*) FROM award_transactions").fetchone() == (5,)
