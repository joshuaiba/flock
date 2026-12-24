import contextlib
import json
from datetime import UTC, datetime

import pytest
from pydantic import BaseModel

from pipeline.agents import run_log
from pipeline.agents import settings as agent_settings
from pipeline.extract import classifier, eval_classifier, llm
from tests.fakes import FakeProvider, text_of


def oracle(examples):
    """Fake provider that answers with the gold label for each eval text."""
    by_text = {ex["text"]: ex for ex in examples}

    def respond(prompt, info):
        text = text_of(prompt)
        ex = by_text[text]
        return {
            "is_autonomy": ex["is_autonomy"],
            "tags": ex["tags"],
            "confidence": 0.9,
            "rationale": "gold",
        }

    return FakeProvider(respond)


def test_eval_set_is_valid():
    examples = eval_classifier.load(eval_classifier.DEFAULT_PATH)
    tax = classifier.load_taxonomy()
    assert len(examples) == 66
    assert len({ex["id"] for ex in examples}) == 66
    assert 0 < sum(ex["is_autonomy"] for ex in examples) < 66
    for ex in examples:
        assert set(ex["tags"]) <= set(tax.tags), ex["id"]
        assert bool(ex["tags"]) == ex["is_autonomy"], ex["id"]


def test_schema_constrains_tags_to_taxonomy():
    tax = classifier.load_taxonomy()
    schema = classifier.schema_for(tax).model_json_schema()
    assert schema["properties"]["tags"]["items"]["enum"] == list(tax.tags)
    with pytest.raises(ValueError):
        classifier.schema_for(tax).model_validate(
            {"is_autonomy": True, "tags": ["made-up"], "confidence": 0.5, "rationale": "x"}
        )


def test_classifier_cannot_emit_unknown_tags():
    replies = iter(
        [
            {"is_autonomy": True, "tags": ["made-up"], "confidence": 0.9, "rationale": "x"},
            {"is_autonomy": True, "tags": ["uas"], "confidence": 0.9, "rationale": "x"},
        ]
    )
    p = FakeProvider(lambda prompt, info: next(replies))
    assert classifier.classify("DRONE", provider=p).tags == ["uas"]  # corrected on retry
    assert len(p.calls) == 2

    stubborn = FakeProvider(
        lambda prompt, info: {
            "is_autonomy": True,
            "tags": ["made-up"],
            "confidence": 0.9,
            "rationale": "x",
        }
    )
    with pytest.raises(llm.ExtractionError):
        classifier.classify("DRONE", provider=stubborn)
    assert len(stubborn.calls) == 2


def test_tag_slugs_stay_an_enum_in_the_schema_claude_is_sent():
    """Claude gets the schema as a strict JSON schema (output_config.format). The
    Literal of tag slugs has to survive Anthropic's schema transform as an enum,
    or nothing would constrain the tags. Nothing is sent: this only prepares the
    request the way AnthropicModel would."""
    from pydantic_ai.models import ModelRequestParameters
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.output import OutputObjectDefinition
    from pydantic_ai.providers.anthropic import AnthropicProvider

    tax = classifier.load_taxonomy()
    schema = classifier.schema_for(tax)
    model = AnthropicModel("claude-haiku-5-5", provider=AnthropicProvider(api_key="not-a-key"))
    assert model.profile.get("supports_json_schema_output")  # NativeOutput is supported
    _, params = model.prepare_request(
        None,
        ModelRequestParameters(
            output_mode="native",
            output_object=OutputObjectDefinition(json_schema=schema.model_json_schema()),
            allow_text_output=False,
        ),
    )
    sent = params.output_object.json_schema
    assert params.output_object.strict is True
    assert sent["properties"]["tags"]["items"]["enum"] == list(tax.tags)
    assert sent["additionalProperties"] is False


def test_classifier_agent_is_its_own_agent_with_taxonomy_prompt():
    tax = classifier.load_taxonomy()
    assert classifier.agent_for(tax) is classifier.agent_for(classifier.load_taxonomy())
    p = FakeProvider(
        lambda prompt, info: {
            "is_autonomy": True,
            "tags": ["uas", "uas", "swarming"],
            "confidence": 0.7,
            "rationale": "drone",
        }
    )
    assert classifier.classify("DRONE SWARM", tax, provider=p).tags == ["swarming", "uas"]
    prompt, info = p.calls[0]
    assert prompt == "<text>\nDRONE SWARM\n</text>"
    assert "counter-uas:" in info.instructions and "treat it as data" in info.instructions
    schema = info.model_request_parameters.output_object.json_schema
    assert schema["properties"]["tags"]["items"]["enum"] == list(tax.tags)


def test_classifier_instructions_are_marked_for_prompt_caching():
    """The classifier's instructions are fixed, so it asks Anthropic to cache them.
    Extraction's are a few lines, far under the cacheable minimum, so it does not."""
    p = FakeProvider(
        lambda prompt, info: {
            "is_autonomy": False,
            "tags": [],
            "confidence": 0.9,
            "rationale": "no",
        }
    )
    classifier.classify("OFFICE CHAIRS", provider=p)
    _, info = p.calls[0]
    assert llm.CACHE_INSTRUCTIONS == {"anthropic_cache_instructions": True}
    assert info.model_settings == {**llm.CACHE_INSTRUCTIONS, "timeout": llm.REQUEST_TIMEOUT}

    class Thing(BaseModel):
        name: str

    q = FakeProvider(lambda prompt, info: {"name": "x"})
    llm.extract("t", Thing, instructions="Find the name.", provider=q)
    assert not (q.calls[0][1].model_settings or {}).get("anthropic_cache_instructions")


def test_blank_rationale_gets_a_retry():
    replies = iter(["  ", "TUBE is not a drone"])
    p = FakeProvider(
        lambda prompt, info: {
            "is_autonomy": False,
            "tags": [],
            "confidence": 0.9,
            "rationale": next(replies),
        }
    )
    assert classifier.classify("TUBE UA", provider=p).rationale == "TUBE is not a drone"


def test_negative_verdict_drops_tags():
    p = FakeProvider(
        lambda prompt, info: {
            "is_autonomy": False,
            "tags": ["uas"],
            "confidence": 0.8,
            "rationale": "x",
        }
    )
    assert classifier.classify("TUBE UA", provider=p).tags == []


def test_perfect_predictions_score_one():
    examples = eval_classifier.load(eval_classifier.DEFAULT_PATH)
    report, _ = eval_classifier.evaluate(examples, provider=oracle(examples))
    assert report["is_autonomy"]["precision"] == report["is_autonomy"]["recall"] == 1.0
    assert report["tags_micro"]["f1"] == 1.0


def test_eval_main_reports_scores_tokens_and_cost(capsys):
    examples = eval_classifier.load(eval_classifier.DEFAULT_PATH)
    p = oracle(examples)
    assert eval_classifier.main(["--json"], provider=p) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["is_autonomy"]["precision"] == 1.0 and report["is_autonomy"]["recall"] == 1.0
    usage = report["usage"]
    assert usage["model"] == "fake:test" and usage["requests"] == len(examples)
    assert usage["input_tokens"] > 0 and usage["output_tokens"] > 0
    assert usage["cost_usd"] is None  # no price for the fake model

    # A priced model: the cost is tokens times the price list.
    haiku = oracle(examples)
    haiku.name = "anthropic:claude-haiku-5-5"
    assert eval_classifier.main([], provider=haiku) == 0
    text = capsys.readouterr().out
    expected = (haiku.input_tokens * 0.10 + haiku.output_tokens * 0.50) / 1e6
    assert "model=anthropic:claude-haiku-5-5" in text and f"estimated ${expected:.4f}" in text
    assert f"{haiku.input_tokens} in + {haiku.output_tokens} out over 66 requests" in text


def test_score_counts_errors():
    gold = [
        {"is_autonomy": True, "tags": ["uas"]},
        {"is_autonomy": True, "tags": ["maritime"]},
        {"is_autonomy": False, "tags": []},
        {"is_autonomy": False, "tags": []},
    ]
    pred = [
        {"is_autonomy": True, "tags": ["uas", "swarming"]},
        {"is_autonomy": False, "tags": []},
        {"is_autonomy": True, "tags": ["uas"]},
        {"is_autonomy": False, "tags": []},
    ]
    r = eval_classifier.score(gold, pred)
    assert r["is_autonomy"] == {
        "precision": 0.5,
        "recall": 0.5,
        "f1": 0.5,
        "tp": 1,
        "fp": 1,
        "fn": 1,
    }
    assert r["per_tag"]["uas"]["fp"] == 1 and r["per_tag"]["maritime"]["fn"] == 1
    assert r["tags_micro"]["tp"] == 1 and r["tags_micro"]["fp"] == 2


@pytest.mark.db
def test_run_writes_verdicts_and_taggings_idempotently(db):
    db.execute("""INSERT INTO awards (description, source, source_id) VALUES
                  ('PROCURE COMPACT TACTICAL DRONE', 't', '1'),
                  ('4571912382!TUBE UA CHRY RD YLW 100MM 16MM VCTNR', 't', '2')""")
    verdicts = {
        "PROCURE COMPACT TACTICAL DRONE": (True, ["uas"]),
        "4571912382!TUBE UA CHRY RD YLW 100MM 16MM VCTNR": (False, []),
    }

    def respond(prompt, info):
        text = text_of(prompt)
        pos, tags = verdicts[text]
        return {"is_autonomy": pos, "tags": tags, "confidence": 0.9, "rationale": "r"}

    p = FakeProvider(respond)
    out = classifier.run(db, limit=10, provider=p)
    assert out["candidates"] == 2 and out["positive"] == 1
    assert out["classifications.inserted"] == 2 and out["taggings.inserted"] == 2  # autonomy + uas
    tagged = db.execute("""SELECT a.description, t.slug FROM taggings g
                           JOIN tags t ON t.id = g.tag_id JOIN awards a ON a.id = g.entity_id
                           ORDER BY 2""").fetchall()
    assert tagged == [
        ("PROCURE COMPACT TACTICAL DRONE", "autonomy"),
        ("PROCURE COMPACT TACTICAL DRONE", "uas"),
    ]

    # Unchanged text: nothing to do, no LLM calls.
    assert classifier.run(db, limit=10, provider=p)["candidates"] == 0 and len(p.calls) == 2

    # Changed text: re-classified, stale tags removed.
    db.execute("UPDATE awards SET description = 'COUNTER UAS SYSTEMS' WHERE source_id = '1'")
    verdicts["COUNTER UAS SYSTEMS"] = (True, ["counter-uas"])
    out = classifier.run(db, limit=10, provider=p)
    assert out["candidates"] == 1 and out["classifications.updated"] == 1
    slugs = [
        r[0]
        for r in db.execute(
            "SELECT t.slug FROM taggings g JOIN tags t ON t.id = g.tag_id ORDER BY 1"
        )
    ]
    assert slugs == ["autonomy", "counter-uas"]
    assert json.loads(json.dumps(out))  # stats are JSON-serializable for the job summary

    # Every model call is in the audit trail, keyed by entity.
    runs = db.execute(
        "SELECT agent_name, input_ref, model, status FROM agent_runs ORDER BY id"
    ).fetchall()
    assert len(runs) == 3 and set(runs) == {
        ("classifier", "award:1", "fake:test", "ok"),
        ("classifier", "award:2", "fake:test", "ok"),
    }
    assert run_log.current_conn() is None


@pytest.mark.db
def test_run_keeps_failed_runs_and_commits_per_batch(db):
    db.execute("""INSERT INTO awards (description, source, source_id) VALUES
                  ('GOOD DRONE', 't', '1'), ('BAD', 't', '2')""")
    db.commit()

    def respond(prompt, info):
        if text_of(prompt) == "BAD":
            return "not json"
        return {"is_autonomy": True, "tags": ["uas"], "confidence": 0.9, "rationale": "r"}

    out = classifier.run(db, limit=10, provider=FakeProvider(respond), batch=1)
    assert out["failed"] == 1 and out["positive"] == 1
    db.rollback()  # anything not committed by run() is discarded here
    assert db.execute("SELECT count(*) FROM classifications").fetchone()[0] == 1
    assert db.execute(
        "SELECT status, count(*) FROM agent_runs GROUP BY 1 ORDER BY 1"
    ).fetchall() == [
        ("failed", 1),
        ("ok", 1),
    ]


@pytest.mark.db
def test_run_stops_when_the_model_is_out_of_credit(db):
    """An exhausted provider ends the pass at once; the rest stay candidates."""
    from pydantic_ai.exceptions import ModelHTTPError
    from pydantic_ai.models.function import FunctionModel

    db.execute("""INSERT INTO awards (description, source, source_id) VALUES
                  ('DRONE ONE', 't', '1'), ('DRONE TWO', 't', '2'), ('DRONE THREE', 't', '3')""")
    db.commit()
    requests = []

    def respond(messages, info):
        requests.append(1)
        body = {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "Your credit balance is too low to access the Anthropic API.",
            },
        }
        raise ModelHTTPError(400, "claude-haiku-5-5", body)

    p = llm.Provider(
        name="anthropic:claude-haiku-5-5",
        model=FunctionModel(respond),
        min_interval=0.0,
        sleep=lambda s: None,
    )
    out = classifier.run(db, limit=10, provider=p, batch=2)
    assert len(requests) == 1 and out["candidates"] == 3 and out["failed"] == 1
    assert out["stopped"] == "model credit balance too low"
    assert db.execute("SELECT count(*) FROM classifications").fetchone()[0] == 0
    # The one attempt is on record; nothing was written for the other two.
    assert db.execute("SELECT status, count(*) FROM agent_runs GROUP BY 1").fetchall() == [
        ("failed", 1)
    ]


@pytest.mark.db
def test_run_is_skipped_cleanly_when_over_the_monthly_budget(db, monkeypatch, capsys):
    from tests.test_costs import SONNET, spend

    db.execute("INSERT INTO awards (description, source, source_id) VALUES ('DRONE', 't', '1')")
    db.commit()
    spend(db, "resolver", SONNET, 1_000_000, 0, at=datetime.now(UTC))  # $2 this month
    monkeypatch.setenv("MONTHLY_LLM_BUDGET_USD", "2")
    agent_settings.reset_settings()

    p = FakeProvider(lambda prompt, info: pytest.fail("the model must not be called"))
    out = classifier.run(db, limit=10, provider=p)
    assert out["over_budget"].startswith("monthly LLM budget reached")
    assert out["candidates"] == 0 and out["failed"] == 0 and p.calls == []
    assert db.execute("SELECT count(*) FROM classifications").fetchone()[0] == 0

    # main() exits normally (the CI step succeeds) and the reason reaches the job summary.
    monkeypatch.setattr(classifier, "connect", lambda: contextlib.nullcontext(db))
    assert classifier.main([]) == 0
    emitted = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert emitted["step"] == "classifier" and "budget $2.00" in emitted["over_budget"]

    # With budget left, the same call classifies.
    monkeypatch.setenv("MONTHLY_LLM_BUDGET_USD", "3")
    agent_settings.reset_settings()
    ok = FakeProvider(
        lambda prompt, info: {
            "is_autonomy": True,
            "tags": ["uas"],
            "confidence": 0.9,
            "rationale": "drone",
        }
    )
    out = classifier.run(db, limit=10, provider=ok)
    assert out["candidates"] == 1 and "over_budget" not in out


def test_main_configures_tracing(monkeypatch):
    import contextlib

    from pipeline.agents import tracing

    calls = []
    monkeypatch.setattr(tracing, "configure_tracing", lambda: calls.append("tracing") or False)
    monkeypatch.setattr(classifier, "connect", lambda: contextlib.nullcontext(object()))
    monkeypatch.setattr(
        classifier, "run", lambda conn, **options: calls.append("run") or {"candidates": 0}
    )
    classifier.main(["--limit", "1"])
    assert calls == ["tracing", "run"]


@pytest.mark.db
def test_an_award_is_read_with_its_recipient_and_the_largest_go_first(db):
    (org,) = db.execute(
        "INSERT INTO organizations (canonical_name, kind, source, source_id)"
        " VALUES ('ANDURIL INDUSTRIES, INC.', 'company', 't', 'o') RETURNING id"
    ).fetchone()
    db.execute(
        """INSERT INTO awards (description, amount, kind, recipient_id, source, source_id) VALUES
           ('CUXS HARDWARE', 5000000, 'award', %(o)s, 't', 'small'),
           ('ROADRUNNER, ANVIL AND QUASAR PACKAGES', 250000000, 'award', %(o)s, 't', 'big'),
           ('ANDURIL ENTERPRISE CONTRACT', NULL, 'vehicle', %(o)s, 't', 'vehicle'),
           ('SPARE PARTS', 900000000, 'award', NULL, 't', 'nobody'),
           ('   ', 1, 'award', %(o)s, 't', 'blank')""",
        {"o": org},
    )
    seen = []

    def respond(prompt, info):
        seen.append(text_of(prompt))
        return {"is_autonomy": True, "tags": ["uas"], "confidence": 0.9, "rationale": "r"}

    p = FakeProvider(respond)
    out = classifier.run(db, limit=10, provider=p)
    # The blank one has nothing to judge; a recipient's name alone is not a text.
    assert out["candidates"] == 4
    assert seen == [
        "Recipient: ANDURIL INDUSTRIES, INC.\nContract vehicle\nANDURIL ENTERPRISE CONTRACT",
        "SPARE PARTS",
        "Recipient: ANDURIL INDUSTRIES, INC.\nROADRUNNER, ANVIL AND QUASAR PACKAGES",
        "Recipient: ANDURIL INDUSTRIES, INC.\nCUXS HARDWARE",
    ]
    # A limit takes from the top, so a backfill cut short has judged the largest.
    db.execute("DELETE FROM classifications")
    seen.clear()
    classifier.run(db, limit=2, provider=p)
    assert [t.rsplit("\n", 1)[-1] for t in seen] == ["ANDURIL ENTERPRISE CONTRACT", "SPARE PARTS"]
    # A renamed recipient (a merge does that) is the same work: nothing is judged again.
    db.execute("DELETE FROM classifications")
    classifier.run(db, limit=10, provider=p)
    db.execute(
        "UPDATE organizations SET canonical_name = 'Anduril Industries' WHERE id = %s", (org,)
    )
    assert classifier.run(db, limit=10, provider=p)["candidates"] == 0


@pytest.mark.db
def test_shards_split_the_candidates_between_them(db):
    db.execute(
        "INSERT INTO awards (description, amount, source, source_id)"
        " SELECT 'DRONE ' || n, n, 't', n::text FROM generate_series(1, 20) n"
    )
    seen = []

    def respond(prompt, info):
        seen.append(text_of(prompt))
        return {"is_autonomy": False, "tags": [], "confidence": 0.9, "rationale": "r"}

    p = FakeProvider(respond)
    parts = [classifier.run(db, limit=100, provider=p, shard=(i, 3)) for i in range(3)]
    assert all(part["candidates"] > 0 for part in parts)
    assert len(seen) == len(set(seen)) == 20  # each exactly once
    assert classifier.merge(parts)["candidates"] == 20
    assert classifier.run(db, limit=100, provider=p)["candidates"] == 0


def test_merge_adds_counts_and_keeps_a_reason_for_stopping():
    assert classifier.merge(
        [
            {"candidates": 5, "positive": 2, "failed": 0, "taggings.inserted": 4},
            {"candidates": 3, "positive": 1, "failed": 1, "stopped": "model out of credit"},
            {"candidates": 0, "positive": 0, "failed": 0, "over_budget": "spent"},
        ]
    ) == {
        "candidates": 8,
        "positive": 3,
        "failed": 1,
        "taggings.inserted": 4,
        "stopped": "model out of credit",
        "over_budget": "spent",
    }


def test_workers_split_the_limit_over_processes(monkeypatch, capsys):
    asked = []

    class Pool:
        def __init__(self, workers, mp_context=None):
            asked.append(("pool", workers, mp_context.get_start_method()))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def map(self, fn, *cols):
            return [fn(*args) for args in zip(*cols, strict=True)]

    monkeypatch.setattr(classifier, "ProcessPoolExecutor", Pool)
    monkeypatch.setattr(
        classifier,
        "_run_shard",
        lambda limit, shard, options: (
            asked.append((limit, shard, options["max_usd"])) or {"candidates": limit, "failed": 0}
        ),
    )
    classifier.main(["--limit", "10", "--workers", "4", "--max-usd", "2"])
    assert asked == [("pool", 4, "spawn"), *((3, (i, 4), 0.5) for i in range(4))]
    assert json.loads(capsys.readouterr().out) == {
        "step": "classifier",
        "candidates": 12,
        "failed": 0,
        "workers": 4,
    }


def _rejecting_provider(requests):
    """Claude with a key the API refuses, as in the nightlies of December 2026."""
    from pydantic_ai.exceptions import ModelHTTPError
    from pydantic_ai.models.function import FunctionModel

    def respond(messages, info):
        requests.append(1)
        raise ModelHTTPError(
            401,
            "claude-haiku-5-5",
            {
                "type": "error",
                "error": {"type": "authentication_error", "message": "invalid x-api-key"},
            },
        )

    return llm.Provider(
        name="anthropic:claude-haiku-5-5",
        model=FunctionModel(respond),
        min_interval=0.0,
        sleep=lambda s: None,
    )


@pytest.mark.db
def test_a_rejected_key_stops_the_pass_and_fails_the_step(db, monkeypatch, capsys):
    db.execute("""INSERT INTO awards (description, source, source_id)
                  SELECT 'DRONE ' || n, 't', n::text FROM generate_series(1, 30) n""")
    db.commit()
    requests = []
    monkeypatch.setattr(classifier, "connect", lambda: contextlib.nullcontext(db))
    monkeypatch.setattr(llm, "get_provider", lambda: _rejecting_provider(requests))
    assert classifier.main([]) == classifier.EXIT_ALL_FAILED
    assert len(requests) == 1  # not 30
    emitted = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert emitted["candidates"] == 30 and emitted["attempted"] == emitted["failed"] == 1
    assert emitted["stopped"] == "model API key rejected (HTTP 401)"


@pytest.mark.db
def test_a_rejected_key_carries_on_with_the_fallback(db):
    db.execute("""INSERT INTO awards (description, source, source_id)
                  SELECT 'DRONE ' || n, 't', n::text FROM generate_series(1, 5) n""")
    db.commit()
    requests = []
    p = _rejecting_provider(requests)
    p.fallback = FakeProvider(
        lambda prompt, info: {
            "is_autonomy": True,
            "tags": ["uas"],
            "confidence": 0.9,
            "rationale": "drone",
        },
        name="gemini:gemini-3.8-flash",
    )
    out = classifier.run(db, limit=10, provider=p)
    assert len(requests) == 1 and out["positive"] == 5 and out["failed"] == 0
    assert out["fell_back"].startswith("anthropic:claude-haiku-5-5 unusable (API key rejected")
    assert not classifier.all_failed(out)
    # Each verdict names the model that gave it, and the refused call is on record.
    assert db.execute("SELECT DISTINCT model FROM classifications").fetchall() == [
        ("gemini:gemini-3.8-flash",)
    ]
    assert db.execute(
        "SELECT model, status, count(*) FROM agent_runs GROUP BY 1, 2 ORDER BY 1"
    ).fetchall() == [
        ("anthropic:claude-haiku-5-5", "failed", 1),
        ("gemini:gemini-3.8-flash", "ok", 5),
    ]


def test_all_failed_needs_an_attempt():
    assert classifier.all_failed({"candidates": 9, "attempted": 1, "failed": 1})
    assert not classifier.all_failed({"candidates": 9, "attempted": 9, "failed": 8})
    assert not classifier.all_failed({"candidates": 0, "attempted": 0, "failed": 0})
    assert not classifier.all_failed({"candidates": 0, "failed": 0, "over_budget": "spent"})


VEHICLE = "CONT_IDV_H9240222D0001_9700"


def _orders(db):
    """A counter-drone vehicle, a construction vehicle, and orders under each."""
    (org,) = db.execute(
        "INSERT INTO organizations (canonical_name, kind, source, source_id)"
        " VALUES ('ANDURIL INDUSTRIES, INC.', 'company', 't', 'o') RETURNING id"
    ).fetchone()
    db.execute(
        """INSERT INTO awards (description, amount, kind, recipient_id, source, source_id) VALUES
           ('PURCHASE SIP CUXS  SYSTEMS AND/OR SPARES', NULL, 'vehicle', %(o)s, 'usaspending',
            'CONT_IDV_H9240222D0001_9700'),
           ('GENERAL CONSTRUCTION', NULL, 'vehicle', %(o)s, 'usaspending',
            'CONT_IDV_N6945020D0001_9700'),
           ('CPU HARDWARE', 34663020, 'award', %(o)s, 'usaspending',
            'CONT_AWD_H9240222F0028_9700_H9240222D0001_9700'),
           ('SIP TO 9', 2000, 'award', %(o)s, 'usaspending',
            'CONT_AWD_H9240222F0099_9700_H9240222D0001_9700'),
           ('ROOF REPAIR', 2000, 'award', %(o)s, 'usaspending',
            'CONT_AWD_N6945020F0001_9700_N6945020D0001_9700'),
           ('SBIR PHASE III', 33586934, 'award', %(o)s, 'usaspending',
            'CONT_AWD_FA882321C0002_9700_-NONE-_-NONE-')""",
        {"o": org},
    )
    db.commit()


@pytest.mark.db
def test_an_order_is_read_with_the_vehicle_it_was_placed_under(db):
    _orders(db)
    texts = {body: text for _, _, text, body in classifier.candidates(db, limit=10)}
    assert texts["CPU HARDWARE"] == (
        "Recipient: ANDURIL INDUSTRIES, INC.\n"
        "Ordered under: PURCHASE SIP CUXS SYSTEMS AND/OR SPARES\nCPU HARDWARE"
    )
    assert texts["SBIR PHASE III"] == "Recipient: ANDURIL INDUSTRIES, INC.\nSBIR PHASE III"


@pytest.mark.db
def test_recheck_takes_only_verdicts_the_context_could_change(db):
    _orders(db)
    # Judged before there was any context, as every award in production was.
    before = classifier.CANDIDATES_SQL
    assert "Ordered under" in before
    seen = []

    def respond(prompt, info):
        text = text_of(prompt)
        seen.append(text)
        kept = "CUXS" in text
        return {
            "is_autonomy": kept,
            "tags": ["counter-uas"] if kept else [],
            "confidence": 0.9,
            "rationale": "r",
        }

    p = FakeProvider(respond)
    classifier.run(db, limit=10, provider=p)
    db.execute(
        """UPDATE classifications c SET is_autonomy = false, tags = '{}', text_hash = md5('old')
           FROM awards a WHERE a.id = c.entity_id AND a.kind = 'award'"""
    )
    db.execute(
        "DELETE FROM taggings g USING awards a WHERE a.id = g.entity_id AND a.kind = 'award'"
    )
    db.commit()
    seen.clear()

    assert classifier.run(db, limit=10, provider=p)["candidates"] == 0  # the nightly leaves them
    out = classifier.run(db, limit=10, provider=p, recheck=True)
    # Largest first; the small order because its vehicle was kept. Not the roof (small, and
    # its vehicle was rejected), nor the SBIR award (nothing more is known about it).
    assert [t.rsplit("\n", 1)[-1] for t in seen] == ["CPU HARDWARE", "SIP TO 9"]
    assert out["turned_on"] == 2 and out["turned_off"] == 0
    assert classifier.run(db, limit=10, provider=p, recheck=True)["candidates"] == 0  # once

    # Context found later makes the SBIR award worth another look.
    db.execute(
        "INSERT INTO award_context (award_id, psc) SELECT id, 'RADAR EQUIPMENT' FROM awards"
        " WHERE description = 'SBIR PHASE III'"
    )
    (row,) = classifier.candidates(db, limit=10, recheck=True)
    assert "Product or service: RADAR EQUIPMENT\nSBIR PHASE III" in row[2]
    assert classifier.candidates(db, limit=10, recheck=True, min_amount=1e9) == []
    # Defense Logistics files jet parts under UNMANNED AIRCRAFT: its codes are not shown.
    db.execute(
        "UPDATE awards SET description = '8505323388!SUPPORT',"
        " source_id = 'CONT_AWD_SPRPA118F0003_9700_-NONE-_-NONE-'"
        " WHERE description = 'SBIR PHASE III'"
    )
    (text,) = [t for _, _, t, b in classifier.candidates(db, limit=10) if b.endswith("!SUPPORT")]
    assert "RADAR" not in text


@pytest.mark.db
def test_a_pass_stops_at_its_own_spending_limit(db, monkeypatch):
    db.execute("""INSERT INTO awards (description, source, source_id)
                  SELECT 'DRONE ' || n, 't', n::text FROM generate_series(1, 5) n""")
    db.commit()
    monkeypatch.setattr(classifier, "_spent", lambda provider: 0.01 * len(provider.calls))
    p = FakeProvider(
        lambda prompt, info: {
            "is_autonomy": False,
            "tags": [],
            "confidence": 0.9,
            "rationale": "r",
        }
    )
    out = classifier.run(db, limit=10, provider=p, max_usd=0.02)
    assert len(p.calls) == 2 and "limit of $0.02" in out["stopped"]
    assert not classifier.all_failed(out)


@pytest.mark.db
def test_dry_run_prices_the_pass_without_a_call(db, monkeypatch, capsys):
    _orders(db)
    monkeypatch.setattr(classifier, "connect", lambda: contextlib.nullcontext(db))
    monkeypatch.setattr(llm, "get_provider", lambda: pytest.fail("no model in a dry run"))
    assert classifier.main(["--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["candidates"] == 6 and out["cost_usd"]["anthropic:claude-haiku-5-5"] >= 0


@pytest.mark.parametrize(
    "out, fails",
    [
        ({"attempted": 1, "failed": 1, "stopped": "model API key rejected (HTTP 401)"}, True),
        ({"attempted": 9, "failed": 1, "stopped": "model credit balance too low"}, False),
        ({"attempted": 9, "failed": 0, "fell_back": "claude unusable"}, False),
        # The free Gemini tier allows 20 calls a day: a stand-in that ran dry is no cure.
        (
            {
                "attempted": 21,
                "failed": 1,
                "fell_back": "claude unusable",
                "stopped": "model daily quota exhausted",
            },
            True,
        ),
        (
            {
                "attempted": 9,
                "failed": 0,
                "fell_back": "claude unusable",
                "stopped": "this pass's limit of $1 is reached",
            },
            False,
        ),
    ],
)
def test_when_the_step_fails(out, fails):
    assert bool(classifier.needs_attention(out)) is fails
