"""RSS discover -> fetch article HTML -> raw snapshot -> split -> llm.extract -> load.

Announced values are contract ceilings and face values, not obligations, so
they are stored in announced_awards (migrations/013), never in `awards`, where
they would be added to obligated dollars and again when USAspending publishes
the same contract.

    uv run python -m pipeline.sources.dod_contracts.run [--max-articles N] [--no-load]

Exits 2 if articles were found but none could be fetched (e.g. all 403),
so CI shows the step as failed without blocking the rest of the pipeline.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections import Counter
from datetime import UTC, date, datetime

from pipeline import raw, stats
from pipeline.agents import costs, run_log, tracing
from pipeline.db import connect
from pipeline.extract import llm
from pipeline.http import PoliteClient
from pipeline.load.postgres import LoadStats
from pipeline.sources.announced import facts, load
from pipeline.sources.announced.normalize import DodParagraph, Origin
from pipeline.sources.announced.run import extract_texts, hash_texts
from pipeline.sources.dod_contracts import fetch, normalize

log = logging.getLogger(__name__)


def loaded_article_ids(conn) -> set[str]:
    rows = conn.execute(
        "SELECT source_id FROM announced_articles WHERE source = %s AND text_hash <> ''",
        (fetch.SOURCE,),
    )
    return {r[0] for r in rows}


def inbox_lines(skip: set[str]) -> list[dict]:
    """Browser-saved pages from data/inbox/dod_contracts/*.html."""
    out = []
    for path in sorted(fetch.INBOX.glob("*.htm*")) if fetch.INBOX.exists() else []:
        html = path.read_text(errors="replace")
        meta = normalize.page_meta(html)
        aid = fetch.article_id(meta.get("url", ""))
        if not aid:
            log.warning("skipping %s: no og:url with an article id", path)
            continue
        if aid in skip:
            continue
        out.append(_line(fetch.Article(aid, meta["url"], meta.get("title", "")), html, "inbox"))
        skip.add(aid)
    return out


def _line(article: fetch.Article, html: str, via: str) -> dict:
    return {
        "article_id": article.article_id,
        "url": article.url,
        "title": article.title,
        "announced_on": article.announced_on.isoformat() if article.announced_on else None,
        "fetched_at": datetime.now(UTC).isoformat(),
        "via": via,
        "html": html,
    }


def fetch_lines(skip: set[str], max_articles: int, counts: Counter) -> list[dict]:
    lines = inbox_lines(skip)
    counts["articles.inbox"] = len(lines)
    with PoliteClient(min_interval=2.0) as client:
        articles = [a for a in fetch.discover(client) if a.article_id not in skip]
        counts["articles.new_in_feed"] = len(articles)
        unlocker = fetch.BrightDataUnlocker.from_env(client)
        for article in articles[:max_articles]:
            try:
                html, via = fetch.fetch_article_html(client, article, unlocker)
            except fetch.BlockedError as e:
                log.error("%s", e)
                counts["articles.blocked"] += 1
                continue
            if not normalize.split_paragraphs(html):
                log.error("%s via %s: no award paragraphs found", article.url, via)
                counts["articles.unparseable"] += 1
                continue
            counts[f"articles.via_{via}"] += 1
            lines.append(_line(article, html, via))
    return lines


def load_articles(conn, lines: list[dict], counts: Counter) -> dict:
    """Extract and store each article. If the model's quota or credit runs out
    part-way, the article being read is dropped whole and left, with those
    after it, for a later run."""
    done, stored = loaded_article_ids(conn), LoadStats()
    orgs = load.OrgIndex(conn)
    # The SELECTs above opened a transaction. End it, or everything below would
    # only be savepoints inside it and be discarded on close().
    conn.commit()
    out: dict = {}
    provider = None
    for line in lines:
        if line["article_id"] in done:
            continue
        texts = [
            DodParagraph(text=p.text, section=p.section)
            for p in normalize.split_paragraphs(line["html"])
        ]
        counts["paragraphs"] += len(texts)
        texts = [t for t in texts if facts.might_matter(t.text)]
        provider = provider or llm.get_provider()
        origin = Origin(
            source=fetch.SOURCE,
            article_key=line["article_id"],
            url=line["url"],
            title=line["title"],
            publisher="Department of War",
            published_on=date.fromisoformat(line["announced_on"] or line["fetched_at"][:10]),
            fetched_at=datetime.fromisoformat(line["fetched_at"]),
            model=provider.name,
        )
        with run_log.bind(conn):
            awards, complete = extract_texts(texts, origin, provider, counts)
        if provider.exhausted:
            out["stopped"] = f"model {provider.exhausted_reason}"
            break
        load.load_article(
            conn,
            origin,
            awards,
            text_hash=hash_texts(texts),
            complete=complete,
            orgs=orgs,
            stats=stored,
        )
        conn.commit()
    return {**out, **stored, **load.reconcile(conn)}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--max-articles", type=int, default=5)
    p.add_argument("--no-load", action="store_true", help="fetch + snapshot only")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    tracing.configure_tracing()  # no-op unless LOGFIRE_TOKEN is set

    counts: Counter = Counter()
    conn = None if args.no_load else connect()
    try:
        skip = loaded_article_ids(conn) if conn else set()

        path = raw.snapshot_path(fetch.SOURCE, date.today())
        if path.exists():
            log.info("reusing existing snapshot %s", path)
            lines = list(raw.read_snapshot(path))
        else:
            lines = fetch_lines(skip, args.max_articles, counts)
            if lines:
                raw.write_snapshot(fetch.SOURCE, date.today(), lines)

        out: dict = {"snapshot": str(path) if lines else None, "articles": len(lines), **counts}
        if conn:
            blocked = costs.over_budget(conn)
            conn.commit()  # end the guard's read transaction
        if conn and blocked:
            # The snapshot is kept; nothing is extracted or loaded, so these
            # articles are not marked loaded and a later run picks them up.
            out["over_budget"] = blocked
        elif conn:
            out.update(load_articles(conn, lines, counts))
            out.update(counts)
            conn.commit()
    finally:
        if conn:
            conn.close()
    stats.emit(fetch.SOURCE, out)
    blocked_everything = counts["articles.blocked"] and not lines
    return 2 if blocked_everything else 0


if __name__ == "__main__":
    sys.exit(main())
