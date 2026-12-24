"""Recent articles from the outlets in config/announcements.yaml.

WordPress outlets are read through their public REST API, which takes a date
and a search, so a catch-up can reach back; RSS outlets give their newest
items only. Each outlet's robots.txt is read first, every run: an outlet that
has come to disallow our path is skipped, as is one that answers with an error.

An article's text is held in memory for extraction and is not stored: the raw
snapshot (written by run.py) keeps its link, title, date, a hash of the text
and the facts taken from it.
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urlsplit
from urllib.robotparser import RobotFileParser

from pipeline import config
from pipeline.http import PoliteClient
from pipeline.sources.announced import facts

log = logging.getLogger(__name__)

PER_PAGE = 100
MAX_PAGES = 5  # per search; 500 posts is more than any outlet files under one in 120 days
CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"


@dataclass(frozen=True)
class Outlet:
    key: str
    name: str
    kind: str  # wordpress | rss
    url: str
    dod_text: bool = False
    search: tuple[str, ...] = ()  # always applied, nightly too
    crawl_delay: float = 2.0
    single_request: bool = False


@dataclass
class Article:
    outlet: Outlet
    article_id: str
    url: str
    title: str
    published_on: date
    html: str = field(repr=False)

    @property
    def key(self) -> str:
        return f"{self.outlet.key}:{self.article_id}"


class OutletError(Exception):
    """The outlet did not serve us; the others still run."""


def outlets(only: list[str] | None = None) -> list[Outlet]:
    raw = config.load_yaml("announcements.yaml")["outlets"]
    if unknown := set(only or []) - set(raw):
        raise ValueError(f"unknown outlets: {', '.join(sorted(unknown))}")
    return [
        Outlet(key=k, **{**v, "search": tuple(v.get("search", ()))})
        for k, v in raw.items()
        if not only or k in only
    ]


def check_robots(client: PoliteClient, url: str) -> None:
    parts = urlsplit(url)
    resp = client.get(f"{parts.scheme}://{parts.netloc}/robots.txt")
    if resp.status_code == 404:
        return  # no rules
    if resp.status_code != 200:
        raise OutletError(f"robots.txt answered {resp.status_code}")
    rules = RobotFileParser()
    rules.parse(resp.text.splitlines())
    if not rules.can_fetch("flock", url):
        raise OutletError("robots.txt disallows this path")


def _posts_url(outlet: Outlet, since: date, page: int, search: str | None) -> str:
    query = {
        "after": f"{since.isoformat()}T00:00:00",
        "per_page": PER_PAGE,
        "page": page,
        "_fields": "id,date,link,title,content",
    }
    if search:
        query["search"] = search
    return f"{outlet.url}/wp-json/wp/v2/posts?{urlencode(query)}"


def parse_posts(outlet: Outlet, posts: list[dict]) -> list[Article]:
    return [
        Article(
            outlet=outlet,
            article_id=str(p["id"]),
            url=p["link"],
            title=facts.clean(p["title"]["rendered"]),
            published_on=datetime.fromisoformat(p["date"]).date(),
            html=p["content"]["rendered"],
        )
        for p in posts
    ]


def parse_feed(outlet: Outlet, xml_text: str) -> list[Article]:
    out = []
    for item in ET.fromstring(xml_text).iter("item"):
        url = (item.findtext("link") or "").strip()
        published = item.findtext("pubDate")
        if not url or not published:
            continue
        out.append(
            Article(
                outlet=outlet,
                article_id=re.sub(r"^https?://[^/]+/|/$", "", url.split("?")[0]),
                url=url,
                title=facts.clean(item.findtext("title") or ""),
                published_on=parsedate_to_datetime(published).astimezone(UTC).date(),
                html=item.findtext(CONTENT) or item.findtext("description") or "",
            )
        )
    return out


def _get(client: PoliteClient, url: str):
    resp = client.get(url)
    if resp.status_code != 200:
        raise OutletError(f"answered {resp.status_code}")
    return resp


def fetch_outlet(
    client: PoliteClient, outlet: Outlet, since: date, *, catch_up: bool = False
) -> list[Article]:
    """The outlet's articles published on or after `since`, oldest last."""
    if outlet.kind == "rss":
        check_robots(client, outlet.url)
        found = parse_feed(outlet, _get(client, outlet.url).text)
        return [a for a in found if a.published_on >= since]

    searches: list[str | None] = list(outlet.search) or [None]
    if catch_up and not outlet.search:
        searches = list(config.load_yaml("announcements.yaml")["catch_up_search"])
    if outlet.single_request:
        searches = searches[:1]
    # WordPress' `after` excludes its own instant, hence the day before.
    after = since - timedelta(days=1)
    check_robots(client, _posts_url(outlet, after, 1, searches[0]))
    articles: dict[str, Article] = {}
    for search in searches:
        for page in range(1, 2 if outlet.single_request else MAX_PAGES + 1):
            resp = _get(client, _posts_url(outlet, after, page, search))
            posts = resp.json()
            for a in parse_posts(outlet, posts):
                if a.published_on >= since:
                    articles.setdefault(a.key, a)
            if len(posts) < PER_PAGE:
                break
        else:
            log.warning("%s: more than %d posts match %r", outlet.key, len(posts) * page, search)
    return sorted(articles.values(), key=lambda a: (a.published_on, a.key), reverse=True)
