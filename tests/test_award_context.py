"""Facts about an award beyond its description (pipeline/extract/context.py)."""

import json

import httpx
import pytest

from pipeline.extract import context
from pipeline.http import PoliteClient

VEHICLE = "CONT_IDV_H9240222D0001_9700"
ORDER = "CONT_AWD_H9240222F0028_9700_H9240222D0001_9700"


def row(source_id, psc="HARDWARE, COMMERCIAL", description="x"):
    return {
        "generated_internal_id": source_id,
        "Description": description,
        "PSC": {"code": "0", "description": psc},
        "NAICS": {"code": "334511", "description": "SEARCH,  DETECTION"},
    }


def client(rows, seen, status=200):
    """The award search over `rows`, recording the award numbers of each request."""

    def handle(request):
        filters = json.loads(request.content)["filters"]
        seen.append(filters["award_ids"])
        kind = "CONT_IDV" if "IDV_A" in filters["award_type_codes"] else "CONT_AWD"
        found = [
            r
            for r in rows
            if r["generated_internal_id"].startswith(kind)
            and r["generated_internal_id"].split("_")[2] in filters["award_ids"]
        ]
        body = {"results": found, "page_metadata": {"hasNext": False}}
        return httpx.Response(status, json=body)

    return PoliteClient(transport=httpx.MockTransport(handle), max_retries=0, sleep=lambda s: None)


@pytest.mark.parametrize(
    "source_id, number, vehicle",
    [
        (ORDER, "H9240222F0028", VEHICLE),
        ("CONT_AWD_FA882321C0002_9700_-NONE-_-NONE-", "FA882321C0002", None),
        ("CONT_AWD_0045_9700_N0001915D0001_9700", None, "CONT_IDV_N0001915D0001_9700"),
        (VEHICLE, "H9240222D0001", None),
        ("article:12:3", None, None),
    ],
)
def test_ids_name_the_award_and_its_vehicle(source_id, number, vehicle):
    assert context.number_of(source_id) == number
    assert context.vehicle_of(source_id) == vehicle


def _awards(db):
    db.execute(
        """INSERT INTO awards (description, amount, source, source_id) VALUES
           ('CPU HARDWARE', 30000000, 'usaspending', %(order)s),
           ('SIP FFP', 20000000, 'usaspending', 'CONT_AWD_H9240222F0029_9700_H9240222D0001_9700'),
           ('SMALL AND REJECTED', 10, 'usaspending', 'CONT_AWD_W0000000001_9700_-NONE-_-NONE-'),
           ('KEPT', 90000000, 'usaspending', 'CONT_AWD_W0000000002_9700_-NONE-_-NONE-'),
           ('SMALL AND NEW', 10, 'usaspending', 'CONT_AWD_W0000000003_9700_-NONE-_-NONE-'),
           ('ANNOUNCED', 90000000, 'dod_contracts', 'A5')""",
        {"order": ORDER},
    )
    db.execute(
        """INSERT INTO classifications (entity_type, entity_id, is_autonomy, confidence, model,
                                        text_hash, source, source_id)
           SELECT 'award', id, description = 'KEPT', 0.95, 'm', 'h', 'classifier:v1',
                  'award:' || id
           FROM awards WHERE description IN ('KEPT', 'SMALL AND REJECTED', 'CPU HARDWARE')"""
    )
    db.commit()


@pytest.mark.db
def test_refresh_asks_in_batches_and_only_once(db):
    _awards(db)
    seen = []
    rows = [row(ORDER, psc="UNMANNED AIRCRAFT"), row(VEHICLE, description="PURCHASE SIP  CUXS")]
    out = context.refresh(db, client(rows, seen), limit=10)
    # One request for the awards, one for the vehicle they share. Not the kept
    # award, the small rejected one or the announcement.
    assert seen == [["H9240222F0028", "H9240222F0029", "W0000000003"], ["H9240222D0001"]]
    assert out == {"due": 3, "stored": 3, "with_vehicle": 2, "with_code": 1, "failed": 0}
    assert db.execute(
        "SELECT a.description, x.parent_description, x.psc, x.naics"
        " FROM award_context x JOIN awards a ON a.id = x.award_id ORDER BY a.id"
    ).fetchall() == [
        ("CPU HARDWARE", "PURCHASE SIP CUXS", "UNMANNED AIRCRAFT", "SEARCH, DETECTION"),
        ("SIP FFP", "PURCHASE SIP CUXS", None, None),
        ("SMALL AND NEW", None, None, None),
    ]
    assert context.refresh(db, client(rows, seen), limit=10)["due"] == 0 and len(seen) == 2


@pytest.mark.db
def test_a_vehicle_on_record_is_not_asked_for(db):
    _awards(db)
    db.execute(
        "INSERT INTO awards (description, kind, source, source_id)"
        " VALUES ('PURCHASE SIP CUXS', 'vehicle', 'usaspending', %s)",
        (VEHICLE,),
    )
    db.commit()
    seen = []
    assert context.refresh(db, client([], seen), limit=10)["with_vehicle"] == 2
    assert len(seen) == 1


@pytest.mark.db
def test_a_failed_batch_is_left_for_the_next_run(db):
    _awards(db)
    out = context.refresh(db, client([], [], status=503), limit=10)
    assert out["failed"] == 3 and out["stored"] == 0
    assert db.execute("SELECT count(*) FROM award_context").fetchone()[0] == 0
    assert context.refresh(db, client([], []), limit=10)["stored"] == 3
