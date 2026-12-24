"""Autonomy classifier: a single-shot Pydantic AI agent over award/opportunity text.

    uv run python -m pipeline.extract.classifier [--limit N] [--recheck] [--dry-run]
                                                 [--min-amount USD] [--max-usd USD]

Classifies entities that have no verdict yet under CLASSIFIER_VERSION (or whose
own words changed), stores the verdict in `classifications`, and writes
`taggings` for positive verdicts. Bump CLASSIFIER_VERSION only to classify
everything again: tens of thousands of calls.

--recheck instead looks again at awards already judged, where there is now
context the verdict was given without (the vehicle an order was placed under,
its product code and industry; see context.py) and it could change the
answer: rejected awards of at least --min-amount, orders of any size rejected
although their vehicle was kept, and awards kept with little confidence.
Largest first, and each only once per text.

Exit codes: 0, or 2 when the step needs a person: calls were made and every one
failed (a rejected API key ends the pass at the first), or the configured model
could not be used and its stand-in gave out before the work was done.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import multiprocessing
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

import psycopg
from pydantic import BaseModel, Field, create_model
from pydantic_ai import Agent, ModelRetry

from pipeline import config, stats
from pipeline.agents import costs, run_log, tracing
from pipeline.db import connect
from pipeline.extract import llm
from pipeline.extract.context import UNSURE_BELOW
from pipeline.load.postgres import LoadStats

log = logging.getLogger(__name__)

CLASSIFIER_VERSION = "v1"
SOURCE = f"classifier:{CLASSIFIER_VERSION}"
AGENT_NAME = "classifier"
EXIT_ALL_FAILED = 2
RECHECK_MIN_AMOUNT = 1_000_000
CHARS_PER_TOKEN = 4  # rough, for --dry-run only
OUTPUT_TOKENS = 400  # per verdict, reasoning included; rough, for --dry-run only


@dataclass(frozen=True)
class Taxonomy:
    root: str
    tags: dict[str, str]  # slug -> description


def load_taxonomy() -> Taxonomy:
    raw = config.load_yaml("taxonomy.yaml")
    return Taxonomy(root=raw["root"], tags=dict(raw["tags"]))


def schema_for(tax: Taxonomy) -> type[BaseModel]:
    """AutonomyClassification with `tags: list[TagSlug]`, TagSlug being a Literal
    of the taxonomy's slugs (the seed of the tags table), so the model can't invent tags."""
    return _schema_for(tuple(tax.tags))


@lru_cache(maxsize=8)
def _schema_for(slugs: tuple[str, ...]) -> type[BaseModel]:
    slug = Literal[slugs]  # constrains decoding to known slugs
    return create_model(
        "AutonomyClassification",
        is_autonomy=(
            bool,
            Field(
                description="True if this is about uncrewed/autonomous systems or countering them."
            ),
        ),
        tags=(
            list[slug],
            Field(description="All taxonomy tags that apply; empty if is_autonomy is false."),
        ),
        confidence=(float, Field(ge=0, le=1, description="Confidence in is_autonomy, 0-1.")),
        rationale=(str, Field(description="One short sentence citing the deciding words.")),
    )


def instructions(tax: Taxonomy) -> str:
    tag_lines = "\n".join(f"- {slug}: {desc}" for slug, desc in tax.tags.items())
    return f"""\
You classify US Department of Defense contract and solicitation text for a
research database on defense autonomy and drones.

is_autonomy is true when the work is substantially about uncrewed or autonomous
systems (air, sea, ground), their components, software, training or support, or
about countering them. It is false otherwise, even if a keyword matched: judge
by what is actually being bought. Abbreviations and program names can collide
with autonomy terms, and many descriptions are terse, all-caps catalog
entries.

A contract's text may open with lines of context, each with its label; the
contract's own description comes last.

- "Recipient:" is the company paid. Use what you know of it to read a terse
  description: an order that says only "ROADRUNNER, ANVIL AND QUASAR PACKAGES" or
  "CUXS HARDWARE" is autonomy when the recipient builds uncrewed systems and
  those are its products. The name alone is not enough: a drone maker's
  facilities lease, or a diversified company's unrelated work, is still false.
- "Ordered under:" is the description of the contract the order was placed
  under. An order usually buys part of what its contract is for. When the
  contract is specifically for uncrewed or counter-drone systems, a generic order
  under it ("CPU HARDWARE", "FFP SERVICES", "TASK ORDER 12", sustainment,
  spares, travel, field support) is part of that work: true. It is not when the
  order's own words name different work, nor when the contract is broad (base
  operations, general engineering or research, common hardware): then judge the
  order by its own words. An aircraft office such as BIG SAFARI buys crewed and
  uncrewed aircraft alike: an order that says no more than that is autonomy when
  the recipient's main business is uncrewed systems, with confidence about 0.6.
- "Product or service:" and "Industry:" are the codes it was filed under, and
  they are often careless. "UNMANNED AIRCRAFT" settles an unclear order (a
  retrofit, spares, a production lot, a program name) when the recipient or the
  contract has to do with uncrewed aircraft. It proves nothing on commodity
  purchases such as computers and network gear, and no code outweighs words that
  clearly name something else.
- "Contract vehicle" marks an IDIQ, BOA or BPA: judge it by what may be ordered
  under it.

If nothing in the text or its context says what is bought, answer false with low
confidence, even when the recipient makes nothing but drones: "SBIR PHASE III" or
"ENGINEERING SERVICES" on their own say nothing.

Tags (choose all that apply, only when is_autonomy is true):
{tag_lines}"""


def _check(output) -> None:
    if not output.rationale.strip():
        raise ModelRetry("rationale is empty; give one short sentence citing the deciding words")


def agent_for(tax: Taxonomy) -> Agent:
    """The classifier agent for this taxonomy (cached per tag set and description)."""
    return _agent_for(tax.root, tuple(tax.tags.items()))


@lru_cache(maxsize=8)
def _agent_for(root: str, tags: tuple[tuple[str, str], ...]) -> Agent:
    tax = Taxonomy(root=root, tags=dict(tags))
    schema = schema_for(tax)
    # The instructions are the same for every entity, so they are worth caching.
    agent = llm.build_agent(
        schema, instructions=instructions(tax), name=AGENT_NAME, cache_instructions=True
    )

    @agent.output_validator
    def _validate(output):
        _check(output)
        return output

    return agent


def classify(
    text: str, tax: Taxonomy | None = None, provider=None, *, input_ref: str | None = None
):
    tax = tax or load_taxonomy()
    result = llm.run(
        agent_for(tax), text, provider=provider, agent_name=AGENT_NAME, input_ref=input_ref
    )
    if not result.is_autonomy:
        result.tags = []
    result.tags = sorted(set(result.tags))
    return result


def text_hash(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()


# Text per entity: what classify() sees, and `body`, the entity's own words.
# An award's text opens with its recipient's name (and says when it is a
# vehicle), then what is known around it: the vehicle it was ordered under,
# found by the id inside its own (CONT_AWD_<order>_<agency>_<vehicle>_<agency>)
# or fetched by context.py, and its product code and industry. Orders of the
# Defense Logistics Agency (their numbers start with SP) go without the code: it
# says UNMANNED AIRCRAFT on hundreds of millions of jet engine parts and even on
# refrigerant, and a model told to disregard it there did not.
#
# A verdict goes stale when `body` changes, not when the context does: a merge
# that renames a recipient must not send its awards back to the model. New
# context is acted on only by --recheck, where it could change the answer.
TEXTS_SQL = """
WITH texts AS (
    SELECT 'award' AS entity_type, a.id AS entity_id,
           concat_ws(E'\n',
               'Recipient: ' || o.canonical_name,
               CASE WHEN a.kind = 'vehicle' THEN 'Contract vehicle' END,
               'Ordered under: ' || left(
                   regexp_replace(trim(COALESCE(v.description, x.parent_description)),
                                  '\\s+', ' ', 'g'), 600),
               CASE WHEN a.source_id NOT LIKE 'CONT\\_AWD\\_SP%%'
                    THEN 'Product or service: ' || x.psc END,
               'Industry: ' || x.naics,
               NULLIF(trim(COALESCE(a.raw_text, a.description)), '')) AS text,
           NULLIF(trim(COALESCE(a.raw_text, a.description)), '') AS body,
           (a.kind = 'vehicle') AS vehicle, a.amount,
           v.id AS vehicle_id,
           (v.id IS NOT NULL OR x.award_id IS NOT NULL) AS has_context
    FROM awards a
    LEFT JOIN organizations o ON o.id = a.recipient_id
    LEFT JOIN award_context x ON x.award_id = a.id
    LEFT JOIN awards v
      ON a.kind = 'award' AND v.kind = 'vehicle' AND v.source = a.source
     AND v.source_id = CASE WHEN a.source_id LIKE 'CONT_AWD_%%' THEN
             regexp_replace(a.source_id, '^CONT_AWD_[^_]+_[^_]+_', 'CONT_IDV_') END
    UNION ALL
    SELECT 'opportunity', id, concat_ws(E'\n\n', title, description),
           NULLIF(trim(concat_ws(E'\n\n', title, description)), ''), false, NULL, NULL, false
    FROM opportunities
)
"""

# The largest come first: vehicles, then awards by obligated dollars. A pass
# that stops at its limit, as a backfill's does, has then judged what matters
# most, and the long tail of small orders waits for later runs.
CANDIDATES_SQL = (
    TEXTS_SQL
    + """
SELECT t.entity_type, t.entity_id, t.text, t.body
FROM texts t
LEFT JOIN classifications c
  ON c.source = %(source)s AND c.source_id = t.entity_type || ':' || t.entity_id
WHERE t.body IS NOT NULL
  AND (c.id IS NULL OR c.body_hash IS DISTINCT FROM md5(t.body))
  AND mod(t.entity_id, %(shards)s) = %(shard)s
ORDER BY t.vehicle DESC, t.amount DESC NULLS LAST, t.entity_type, t.entity_id
LIMIT %(limit)s
"""
)

RECHECK_SQL = (
    TEXTS_SQL
    + """
SELECT t.entity_type, t.entity_id, t.text, t.body
FROM texts t
JOIN classifications c
  ON c.source = %(source)s AND c.source_id = t.entity_type || ':' || t.entity_id
LEFT JOIN classifications vc
  ON vc.source = %(source)s AND vc.entity_type = 'award' AND vc.entity_id = t.vehicle_id
WHERE t.entity_type = 'award' AND NOT t.vehicle AND t.body IS NOT NULL AND t.has_context
  AND c.body_hash = md5(t.body)
  AND c.text_hash <> md5(t.text)
  AND CASE WHEN c.is_autonomy THEN c.confidence < %(unsure)s AND t.amount >= %(min_amount)s
           ELSE COALESCE(vc.is_autonomy, false) OR t.amount >= %(min_amount)s END
  AND mod(t.entity_id, %(shards)s) = %(shard)s
ORDER BY t.amount DESC NULLS LAST, t.entity_id
LIMIT %(limit)s
"""
)


def candidates(
    conn: psycopg.Connection,
    *,
    limit: int,
    shard: tuple[int, int] = (0, 1),
    recheck: bool = False,
    min_amount: float = RECHECK_MIN_AMOUNT,
) -> list[tuple[str, int, str, str]]:
    """(entity_type, entity_id, text, body) to classify, most important first."""
    return conn.execute(
        RECHECK_SQL if recheck else CANDIDATES_SQL,
        {
            "source": SOURCE,
            "limit": limit,
            "shard": shard[0],
            "shards": shard[1],
            "min_amount": min_amount,
            "unsure": UNSURE_BELOW,
        },
    ).fetchall()


def sync_tags(conn: psycopg.Connection, tax: Taxonomy) -> dict[str, int]:
    ids = {}
    entries = {tax.root: "Root tag: any autonomy-related entity.", **tax.tags}
    for slug, desc in entries.items():
        ids[slug] = conn.execute(
            """INSERT INTO tags (slug, description, source, source_id)
               VALUES (%s, %s, 'taxonomy', %s)
               ON CONFLICT (source, source_id) DO UPDATE SET description = EXCLUDED.description
               RETURNING id""",
            (slug, desc, slug),
        ).fetchone()[0]
    return ids


def write_verdict(
    conn, entity_type, entity_id, text, body, result, model, tag_ids, root: str, st: LoadStats
):
    key = f"{entity_type}:{entity_id}"
    _, inserted = conn.execute(
        """INSERT INTO classifications (entity_type, entity_id, is_autonomy, tags, confidence,
                                        rationale, model, text_hash, body_hash, source, source_id)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (source, source_id) DO UPDATE SET
               is_autonomy = EXCLUDED.is_autonomy, tags = EXCLUDED.tags,
               confidence = EXCLUDED.confidence, rationale = EXCLUDED.rationale,
               model = EXCLUDED.model, text_hash = EXCLUDED.text_hash,
               body_hash = EXCLUDED.body_hash, fetched_at = now()
           RETURNING id, (xmax = 0)""",
        (
            entity_type,
            entity_id,
            result.is_autonomy,
            result.tags,
            result.confidence,
            result.rationale,
            model,
            text_hash(text),
            text_hash(body),
            SOURCE,
            key,
        ),
    ).fetchone()
    st.record("classifications", inserted)

    slugs = [root, *result.tags] if result.is_autonomy else []
    keep = [f"{key}:{s}" for s in slugs]
    conn.execute(  # drop tags from a previous verdict that no longer apply
        "DELETE FROM taggings WHERE source = %s AND entity_type = %s AND entity_id = %s"
        " AND NOT (source_id = ANY(%s))",
        (SOURCE, entity_type, entity_id, keep),
    )
    for slug, sid in zip(slugs, keep, strict=True):
        (inserted,) = conn.execute(
            """INSERT INTO taggings (entity_type, entity_id, tag_id, confidence, source, source_id)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (source, source_id) DO UPDATE SET
                   confidence = EXCLUDED.confidence, fetched_at = now()
               RETURNING (xmax = 0)""",
            (entity_type, entity_id, tag_ids[slug], result.confidence, SOURCE, sid),
        ).fetchone()
        st.record("taggings", inserted)


def run(
    conn: psycopg.Connection,
    *,
    limit: int,
    provider=None,
    batch: int = 25,
    shard: tuple[int, int] = (0, 1),
    recheck: bool = False,
    min_amount: float = RECHECK_MIN_AMOUNT,
    max_usd: float | None = None,
) -> dict:
    """Classify up to `limit` candidates. Returns JSON-serializable stats.

    `shard` (i, n) takes only the candidates whose id is i modulo n, so n
    passes can run side by side without meeting (see run_parallel).

    `over_budget` is set (and nothing is classified) when the month's LLM
    budget is spent. `stopped` is set when the pass ended early: the API key
    was rejected, the model ran out of quota or credit, or this pass's own
    `max_usd` (an estimate, from config/pricing.yaml) was reached. The
    candidates are still there next run. `attempted` counts the calls made, so
    a caller can tell "stopped at once, nothing worked" from "stopped part-way"
    (see all_failed). `fell_back` says that the other provider's model was used.
    """
    blocked = costs.over_budget(conn)
    conn.commit()  # end the guard's read transaction
    if blocked:
        return {"candidates": 0, "positive": 0, "failed": 0, "over_budget": blocked}
    tax = load_taxonomy()
    st = LoadStats()
    with conn.transaction():
        tag_ids = sync_tags(conn, tax)
    rows = candidates(conn, limit=limit, shard=shard, recheck=recheck, min_amount=min_amount)
    provider = provider or (llm.get_provider() if rows else None)
    out = {"candidates": len(rows), "attempted": 0, "positive": 0, "failed": 0}
    if recheck:
        out |= {"recheck": True, "turned_on": 0, "turned_off": 0}
    conn.commit()  # end the read transaction so each batch below really commits
    for start in range(0, len(rows), batch):
        # Commit per batch so partial progress survives. Failures are caught
        # inside the block, so their agent_runs rows are kept too.
        with conn.transaction(), run_log.bind(conn):
            for entity_type, entity_id, text, body in rows[start : start + batch]:
                if max_usd is not None and _spent(provider) >= max_usd:
                    out["stopped"] = f"this pass's limit of ${max_usd:g} is reached"
                    break
                out["attempted"] += 1
                try:
                    result = classify(
                        text, tax, provider=provider, input_ref=f"{entity_type}:{entity_id}"
                    )
                except Exception as e:
                    log.error("classify %s:%s failed: %s", entity_type, entity_id, e)
                    out["failed"] += 1
                    if provider.exhausted:
                        # The key was rejected, or the quota or credit is spent:
                        # every further call would fail the same way. The rest stay candidates.
                        out["stopped"] = f"model {provider.exhausted_reason}"
                        break
                    continue
                out["positive"] += result.is_autonomy
                if recheck:
                    (before,) = conn.execute(
                        "SELECT is_autonomy FROM classifications"
                        " WHERE source = %s AND source_id = %s",
                        (SOURCE, f"{entity_type}:{entity_id}"),
                    ).fetchone()
                    out["turned_on"] += result.is_autonomy and not before
                    out["turned_off"] += before and not result.is_autonomy
                write_verdict(
                    conn,
                    entity_type,
                    entity_id,
                    text,
                    body,
                    result,
                    provider.name,
                    tag_ids,
                    tax.root,
                    st,
                )
        if "stopped" in out:
            log.error("%s; stopping the classifier pass", out["stopped"])
            break
    if provider is not None and provider.fell_back:
        out["fell_back"] = provider.fell_back
    return {**out, **st}


def _spent(provider: llm.Provider) -> float:
    """Estimated dollars of this process's completed calls."""
    return costs.cost_usd(provider.name, provider.input_tokens, provider.output_tokens) or 0.0


def all_failed(out: dict) -> bool:
    """Calls were made and not one gave a verdict."""
    return out.get("attempted", 0) > 0 and out["failed"] >= out["attempted"]


def needs_attention(out: dict) -> str | None:
    """Why the step should fail, or None. An account that runs out part-way
    through its own work is not a failure: the rest waits for the next run. But
    when the stand-in runs out too, the configured key is broken and the backlog
    grows every night, which a green run would hide."""
    if all_failed(out):
        return "every call failed"
    if "fell_back" in out and str(out.get("stopped", "")).startswith("model "):
        return out["fell_back"]
    return None


def estimate(conn: psycopg.Connection, *, limit: int, recheck: bool, min_amount: float) -> dict:
    """What a pass would send, without sending it."""
    rows = candidates(conn, limit=limit, recheck=recheck, min_amount=min_amount)
    fixed = len(instructions(load_taxonomy())) + len(llm.DATA_FRAMING)
    tokens_in = sum(fixed + len(text) for _, _, text, _ in rows) // CHARS_PER_TOKEN
    tokens_out = len(rows) * OUTPUT_TOKENS
    model = llm.settings.model_label(llm.settings.get_settings().extract_model)
    return {
        "dry_run": True,
        "candidates": len(rows),
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
        "cost_usd": {
            name: round(costs.cost_usd(name, tokens_in, tokens_out), 2)
            for name in sorted({model, *costs.load_pricing()})
            if costs.cost_usd(name, tokens_in, tokens_out) is not None
        },
    }


def merge(parts: list[dict]) -> dict:
    """One pass's stats from its shards': counts add up; a reason for stopping
    is kept if any shard gave one."""
    out: dict = {}
    for part in parts:
        for key, value in part.items():
            if isinstance(value, bool) or not isinstance(value, int | float):
                out.setdefault(key, value)
            else:
                out[key] = out.get(key, 0) + value
    return out


def _run_shard(limit: int, shard: tuple[int, int], options: dict | None = None) -> dict:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    tracing.configure_tracing()  # no-op unless LOGFIRE_TOKEN is set
    with connect() as conn:
        return run(conn, limit=limit, shard=shard, **(options or {}))


def run_parallel(limit: int, workers: int, **options) -> dict:
    """The pass split over `workers` processes, each with its own connection,
    model client and share of the limit (and of `max_usd`). The model call is
    the slow part and one process makes one call at a time, so a backfill of
    tens of thousands takes `workers` times less. Each process paces its own
    calls: the request rate is `workers` / LLM_MIN_INTERVAL at most."""
    if workers <= 1:
        return _run_shard(limit, (0, 1), options)
    each = -(-limit // workers)
    if options.get("max_usd") is not None:
        options["max_usd"] /= workers
    shards = [(i, workers) for i in range(workers)]
    with ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        parts = list(pool.map(_run_shard, [each] * workers, shards, [options] * workers))
    return {**merge(parts), "workers": workers}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--limit", type=int, default=1000, help="max entities to classify this run")
    p.add_argument("--workers", type=int, default=1, help="processes to split the pass over")
    p.add_argument(
        "--recheck", action="store_true", help="look again at verdicts given without context"
    )
    p.add_argument(
        "--min-amount",
        type=float,
        default=RECHECK_MIN_AMOUNT,
        help="with --recheck: skip smaller awards, unless their vehicle was kept",
    )
    p.add_argument("--max-usd", type=float, help="stop at this estimated spend for the pass")
    p.add_argument("--dry-run", action="store_true", help="count and price it; call no model")
    args = p.parse_args(argv)
    if args.dry_run:
        with connect() as conn:
            out = estimate(conn, limit=args.limit, recheck=args.recheck, min_amount=args.min_amount)
        print(json.dumps(out))
        return 0
    out = run_parallel(
        args.limit,
        max(1, args.workers),
        recheck=args.recheck,
        min_amount=args.min_amount,
        max_usd=args.max_usd,
    )
    stats.emit("recheck" if args.recheck else "classifier", out)
    if reason := needs_attention(out):
        log.error("%s%s", reason, f" ({out['stopped']})" if "stopped" in out else "")
        return EXIT_ALL_FAILED
    return 0


if __name__ == "__main__":
    sys.exit(main())
