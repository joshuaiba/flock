"""Newly announced contracts from the outlets in config/announcements.yaml.

    uv run --env-file .env python -m pipeline.sources.announced.run               # nightly
    uv run --env-file .env python -m pipeline.sources.announced.run --catch-up    # last 120 days
    ... --dry-run     extract and print, write nothing to the database

fetch -> pick the texts worth reading -> llm.extract -> check against the text
-> announced_awards -> reconcile duplicates and USAspending records.

An article is paid for once: announced_articles remembers what was read, and
only new or edited texts reach the model. Each is committed as it is read, so a
run that is cut short, or bounded with --max-calls, is resumed by running the
same command again; `articles.left` counts what the bound left for it. One
failing outlet or article does not stop the others. Exits 2 when no outlet
could be read, or when the model refused before a single article was.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import sys
from collections import Counter
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta

import httpx

from pipeline import raw, stats
from pipeline.agents import costs, run_log, tracing
from pipeline.db import connect
from pipeline.extract import llm
from pipeline.extract.announced_award import INSTRUCTIONS, ReportedAwards
from pipeline.extract.contract_announcement import INSTRUCTIONS as DOD_INSTRUCTIONS
from pipeline.extract.contract_announcement import ContractAnnouncement
from pipeline.http import PoliteClient
from pipeline.load.postgres import LoadStats
from pipeline.sources.announced import facts, fetch, load, normalize
from pipeline.sources.announced.models import AnnouncedAward

log = logging.getLogger(__name__)

STEP = "announced"
NIGHTLY_DAYS = 7  # overlaps, so a missed night or a late edit is picked up
CATCH_UP_DAYS = 120
MAX_CHARS = 12_000  # of one article; the news is at the top


def article_text(article: fetch.Article) -> str:
    """What the model reads: the title, then the paragraphs."""
    blocks = [text for _, text in facts.html_blocks(article.html)]
    body = " ".join(blocks) or facts.clean(article.html)
    return f"{article.title}. {body}"[:MAX_CHARS]


def texts_to_read(article: fetch.Article) -> list:
    """The parts of an article worth a model call: DoD paragraphs that are ours,
    or the whole text of a news article; empty when there is nothing for us."""
    if article.outlet.dod_text:
        return [p for p in normalize.dod_paragraphs(article.html) if facts.might_matter(p.text)]
    text = article_text(article)
    return [text] if facts.might_matter(text) else []


def extract_texts(
    texts: list, origin: normalize.Origin, provider: llm.Provider, counts: Counter
) -> tuple[list[AnnouncedAward], bool]:
    """The supported awards in an article's texts, and whether every text was
    read. One text the model fails on does not cost the others."""
    out: list[AnnouncedAward] = []
    complete = True
    for text in texts:
        counts["extractions"] += 1
        try:
            if isinstance(text, normalize.DodParagraph):
                ext = llm.extract(
                    text.text,
                    ContractAnnouncement,
                    instructions=DOD_INSTRUCTIONS,
                    provider=provider,
                    input_ref=f"{origin.article_key}:{text.key}",
                )
                read = [normalize.from_dod_paragraph(text, ext, origin, counts)]
            else:
                found = llm.extract(
                    text,
                    ReportedAwards,
                    instructions=INSTRUCTIONS,
                    provider=provider,
                    input_ref=origin.article_key,
                )
                read = [normalize.from_report(i, text, origin, counts) for i in found.awards]
            # The provider may have moved to its fallback model during the call.
            out += [a.model_copy(update={"extraction_model": provider.name}) for a in read if a]
        except llm.ExtractionError as e:
            log.error("%s: %s", origin.article_key, e)
            counts["extractions.failed"] += 1
            complete = False
            if provider.exhausted:
                break
    return list({a.source_id: a for a in out}.values()), complete


def hash_texts(texts: list) -> str:
    joined = "\n".join(t if isinstance(t, str) else t.text for t in texts)
    return hashlib.md5(joined.encode()).hexdigest()


def origin_of(article: fetch.Article, model: str) -> normalize.Origin:
    return normalize.Origin(
        source=article.outlet.key,
        article_key=article.key,
        url=article.url,
        title=article.title,
        publisher=article.outlet.name,
        published_on=article.published_on,
        fetched_at=datetime.now(UTC),
        model=model,
    )


def fetch_all(
    client: PoliteClient, outlets: list[fetch.Outlet], since: date, catch_up: bool, counts: Counter
) -> list[fetch.Article]:
    articles = []
    for outlet in outlets:
        client.min_interval = outlet.crawl_delay
        try:
            found = fetch.fetch_outlet(client, outlet, since, catch_up=catch_up)
        except (fetch.OutletError, httpx.HTTPError, ValueError, SyntaxError, KeyError) as e:
            log.error("%s: %s", outlet.key, e)
            counts["outlets.failed"] += 1
            continue
        counts["outlets.read"] += 1
        counts[f"articles.{outlet.key}"] = len(found)
        articles += found
    return articles


def snapshot(day: date, lines: list[dict]) -> None:
    """Links, hashes and extracted facts; never an article's text. A second run
    in a day writes a second file, because a snapshot is never modified."""
    n, source = 1, STEP
    while raw.snapshot_path(source, day).exists():
        n += 1
        source = f"{STEP}-{n}"
    raw.write_snapshot(source, day, lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--catch-up", action="store_true", help=f"the last {CATCH_UP_DAYS} days")
    p.add_argument("--days", type=int, help="how far back to look")
    p.add_argument("--outlet", action="append", help="only this outlet (repeatable)")
    p.add_argument("--max-calls", type=int, default=2000, help="model calls this run may make")
    p.add_argument("--dry-run", action="store_true", help="print, and write nothing")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    tracing.configure_tracing()  # no-op unless LOGFIRE_TOKEN is set

    days = args.days or (CATCH_UP_DAYS if args.catch_up else NIGHTLY_DAYS)
    since = date.today() - timedelta(days=days)
    counts: Counter = Counter()
    loaded = LoadStats()
    out: dict = {"since": since.isoformat()}
    with PoliteClient() as client:
        articles = fetch_all(client, fetch.outlets(args.outlet), since, args.catch_up, counts)

    conn = None if args.dry_run else connect()
    lines: list[dict] = []
    try:
        seen, orgs, blocked = {}, None, None
        if conn:
            seen, orgs = load.read_articles(conn), load.OrgIndex(conn)
            blocked = costs.over_budget(conn)
            conn.commit()  # end the read transaction, so each article commits on its own
        if blocked:
            out["over_budget"] = blocked
            articles = []
        provider = None
        for article in articles:
            texts = texts_to_read(article)
            text_hash = hash_texts(texts)
            if not texts or seen.get(article.key) == text_hash:
                counts["articles.already_read" if texts else "articles.not_ours"] += 1
                continue
            if counts["extractions"] and counts["extractions"] + len(texts) > args.max_calls:
                # A long article is read whole, so a small bound still moves on.
                out.setdefault("stopped", f"--max-calls {args.max_calls} reached")
                counts["articles.left"] += 1
                continue
            provider = provider or llm.get_provider()
            origin = origin_of(article, provider.name)
            with run_log.bind(conn) if conn else nullcontext():
                awards, complete = extract_texts(texts, origin, provider, counts)
            if provider.exhausted:
                # Not marked as read, so the next run starts with this article.
                out["stopped"] = f"model {provider.exhausted_reason}"
                break
            counts["articles.read"] += 1
            counts["awards.found"] += len(awards)
            lines.append(
                {
                    "article": article.key,
                    "url": article.url,
                    "title": article.title,
                    "published_on": article.published_on,
                    "text_hash": text_hash,
                    "awards": [a.model_dump(mode="json") for a in awards],
                }
            )
            if conn:
                load.load_article(
                    conn,
                    origin,
                    awards,
                    text_hash=text_hash,
                    complete=complete,
                    orgs=orgs,
                    stats=loaded,
                )
                conn.commit()
        if conn:
            out.update(load.reconcile(conn))
            conn.commit()
    finally:
        if conn:
            conn.close()
        if lines:
            snapshot(date.today(), lines)
    if provider:
        if provider.fell_back:
            out["fell_back"] = provider.fell_back
        out["tokens"] = [provider.input_tokens, provider.output_tokens]
    stats.emit(STEP, {**out, **counts, **loaded})
    no_outlet = counts["outlets.failed"] and not counts["outlets.read"]
    refused = provider and provider.exhausted and not counts["articles.read"]
    return 2 if no_outlet or refused else 0


if __name__ == "__main__":
    sys.exit(main())
