"""Merges and parent links that need no model.

    plan = rules.plan(conn, lookups)      # reads only (plus the lookup cache)
    rules.apply_plan(conn, plan)

One company often holds a UEI per site: Anduril registered Costa Mesa and
Atlanta apart, Northrop Grumman Systems a dozen plants. A UEI is a
registration, not a company, so a leaderboard keyed on it splits its largest
names. Two things are done about that:

Merges. Two live companies are one when they carry the same legal name
(punctuation, "&"/"and" and Inc/Incorporated aside) AND something else says so:

  same_parent   USAspending lists a common parent for both registrations, or
                one as the other's parent.
  parent_name   both have a parent, other than themselves, of the same name
                (a parent can hold several registrations too).
  same_address  both are registered at the same street address.
  watchlist     the name is one of the companies in config/keywords.yaml, each
                picked because the name is distinctive. This is what joins a
                site registered on its own, with no parent on file.
  name_only     one row has no UEI at all (an announcement gives only a name)
                and exactly one company carries that name, distinctive (see
                watchlist) or known in the same state.

A different legal form (Inc against LLC) is a different company unless the two
share a parent. A name alone never merges: "EMC Inc" builds in Mississippi and
"EMC Corporation" sold storage. What is left over goes to the agent.

Parent links. A subsidiary with a name of its own (Insitu, Arcturus UAV,
Area-I) is NOT merged into its owner. It is a separate legal entity, most were
bought partway through the record, and merging would claim that the owner won
contracts it did not. It gets a part_of edge to the parent instead, when the
parent is a company on record; the entity page shows both directions. Only a
company that has had one owner on file is linked: USAspending does not say which
of several parents is current, and lists some that never were (it gives Battelle
for a General Dynamics plant).

Every merge goes through apply.merge, so it is logged in org_merges with its
evidence, can be undone, and is never made between two organizations recorded
as different (org_non_matches, or a reviewer's "reject"), nor between groups
that contain such a pair.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

import psycopg

from pipeline import config
from pipeline.load.postgres import LoadStats, upsert_edge
from pipeline.resolve import addresses, apply
from pipeline.resolve.candidates import (
    _NON_ALNUM,
    _excluded_pairs,
    _live_companies,
    _Org,
    _pair_key,
    _states,
    is_plausible_uei,
    normalize_name,
)
from pipeline.resolve.recipients import LookupFailed, Lookups, Profile

log = logging.getLogger(__name__)

EDGE_SOURCE = "usaspending_recipient"  # source of the part_of edges written here
CONFIDENCE = 0.99  # recorded with a rule merge; not a threshold
PARENT_LINK_MIN_USD = 10_000_000  # smaller companies are not worth a lookup

# Spellings of one legal form. Forms not listed stand for themselves.
_FORMS = {
    "incorporated": "inc",
    "corporation": "corp",
    "company": "co",
    "limited": "ltd",
}
_FORM_WORDS = frozenset(
    {"inc", "corp", "co", "ltd", "llc", "lp", "llp", "plc", "pllc", "pc"} | set(_FORMS)
)


def legal_forms(name: str) -> frozenset[str]:
    """The legal-form words in a name: "Boeing Company, Inc." -> {co, inc}."""
    tokens = _NON_ALNUM.sub(" ", name.lower().replace(".", "")).split()
    return frozenset(_FORMS.get(t, t) for t in tokens if t in _FORM_WORDS)


def same_form(a: str, b: str) -> bool:
    """False when both names state a legal form and the forms differ."""
    fa, fb = legal_forms(a), legal_forms(b)
    return not fa or not fb or fa == fb


def watchlisted(name: str, watchlist: Iterable[str]) -> bool:
    """Does the name start with (or equal) a watchlisted company's name, in whole words?"""
    tokens = normalize_name(name).split()
    return any(w and tokens[: len(w)] == w for w in (normalize_name(t).split() for t in watchlist))


@dataclass(frozen=True)
class PlannedMerge:
    canonical_id: int
    other_id: int
    canonical_name: str
    other_name: str
    other_uei: str | None
    rule: str
    reason: str
    url: str | None = None

    def evidence(self) -> list[dict]:
        return [{"rule": self.rule, "snippet": self.reason, "url": self.url}]


@dataclass(frozen=True)
class ParentLink:
    child_id: int
    parent_id: int
    child_name: str
    parent_name: str
    url: str


@dataclass
class Plan:
    merges: list[PlannedMerge] = field(default_factory=list)
    links: list[ParentLink] = field(default_factory=list)
    # Same-name pairs a rule would join but a recorded "different" forbids.
    blocked: list[tuple[int, int, str]] = field(default_factory=list)
    # Same-name rows nothing corroborates; the agent's to judge.
    unexplained: list[list[int]] = field(default_factory=list)
    unanswered: int = 0  # lookups that failed or were over the limit
    lookups: int = 0  # requests sent


_NONE = (0.0, 0.0)


def _dollars(conn: psycopg.Connection) -> dict[int, tuple[float, float]]:
    """org -> (autonomy dollars, all dollars). The row readers already know, the
    one with autonomy awards, is the one that survives a merge."""
    return {
        r[0]: (float(r[1] or 0), float(r[2] or 0))
        for r in conn.execute(
            "SELECT a.recipient_id, sum(k.amount), sum(a.amount)"
            " FROM awards a LEFT JOIN autonomy_awards k ON k.id = a.id"
            " WHERE a.recipient_id IS NOT NULL GROUP BY 1"
        ).fetchall()
    }


def _agent_only_pairs(conn: psycopg.Connection) -> set[tuple[int, int]]:
    """Non-matches that rest on the agent's word alone: no person rejected the
    pair and no merge of it was undone."""
    rows = conn.execute(
        """SELECT n.left_org_id, n.right_org_id FROM org_non_matches n
           WHERE n.agent_run_id IS NOT NULL
             AND n.reasoning IS DISTINCT FROM 'rejected in review'
             AND NOT EXISTS (
                 SELECT 1 FROM pending_merges p
                 WHERE p.left_org_id = n.left_org_id AND p.right_org_id = n.right_org_id
                   AND p.reviewer_action = 'rejected')"""
    ).fetchall()
    return {(r[0], r[1]) for r in rows}


def corroborate(
    a: _Org, b: _Org, pa: Profile | None, pb: Profile | None, watchlist: Iterable[str]
) -> tuple[str, str] | None:
    """(rule, reason) if two rows with the same normalized name are one company."""
    if pa and pb:
        common = (pa.parent_ueis | {a.uei}) & (pb.parent_ueis | {b.uei})
        if common:
            names = dict(pa.parents) | dict(pb.parents)
            # Several can be shared; name the most telling: one that is not the
            # company itself, then the one USAspending puts first.
            uei = min(
                common,
                key=lambda u: (
                    normalize_name(names.get(u, a.name)) == a.norm,
                    u not in (pa.parent_uei, pb.parent_uei),
                    u,
                ),
            )
            return "same_parent", f"USAspending lists parent {names.get(uei) or a.name} ({uei})"
    if not same_form(a.name, b.name):
        return None
    if pa and pb:
        own = {a.norm, b.norm}
        shared = {normalize_name(n) for _, n in pa.parents} & {
            normalize_name(n) for _, n in pb.parents
        }
        if shared := shared - own - {""}:
            return "parent_name", f"both registrations have a parent named {min(shared).upper()}"
        if (
            pa.address
            and pb.address
            and addresses.compare(pa.address, pb.address).verdict == "same"
        ):
            return "same_address", f"both are registered at {pa.address}"
    if a.uei and b.uei and watchlisted(a.name, watchlist):
        return "watchlist", "same distinctive name, on the watchlist in config/keywords.yaml"
    return None


class _Groups:
    """Union-find that refuses to put a forbidden pair in one group."""

    def __init__(self, ids: Iterable[int], forbidden: set[tuple[int, int]]):
        self.members = {i: [i] for i in ids}
        self.root = {i: i for i in self.members}
        self.forbidden = forbidden

    def conflict(self, a: int, b: int) -> tuple[int, int] | None:
        for x in self.members[self.root[a]]:
            for y in self.members[self.root[b]]:
                if _pair_key(x, y) in self.forbidden:
                    return _pair_key(x, y)
        return None

    def join(self, a: int, b: int) -> None:
        ra, rb = self.root[a], self.root[b]
        for m in self.members[rb]:
            self.root[m] = ra
        self.members[ra] += self.members.pop(rb)


def _profiles(orgs: list[_Org], lookups: Lookups, plan: Plan) -> dict[int, Profile]:
    out = {}
    for o in orgs:
        if not is_plausible_uei(o.uei):
            continue
        try:
            profile = lookups.get(o.uei)
        except LookupFailed as e:
            plan.unanswered += 1
            log.info("no recipient data for %s (%s): %s", o.name, o.uei, e)
            continue
        if profile is not None:
            out[o.id] = profile
    return out


def _plan_group(
    group: list[_Org],
    profiles: dict[int, Profile],
    dollars: dict[int, tuple[float, float]],
    forbidden: set[tuple[int, int]],
    watchlist: list[str],
    states: dict[int, set[str]],
    plan: Plan,
) -> None:
    by_size = sorted(group, key=lambda o: (*(-d for d in dollars.get(o.id, _NONE)), o.id))
    groups = _Groups((o.id for o in group), forbidden)
    why: dict[int, tuple[str, str]] = {}  # org -> what tied it to the group

    def attach(a: _Org, b: _Org, hit: tuple[str, str]) -> None:
        if groups.root[a.id] == groups.root[b.id]:
            return
        if clash := groups.conflict(a.id, b.id):
            plan.blocked.append((*clash, a.name))
            return
        rule, reason = hit
        why.setdefault(b.id, (rule, f"{reason}; with {a.name} ({a.uei or f'#{a.id}'})"))
        why.setdefault(a.id, (rule, f"{reason}; with {b.name} ({b.uei or f'#{b.id}'})"))
        groups.join(a.id, b.id)

    registered = [o for o in by_size if o.uei]
    for i, a in enumerate(registered):
        for b in registered[i + 1 :]:
            hit = corroborate(a, b, profiles.get(a.id), profiles.get(b.id), watchlist)
            if hit:
                attach(a, b, hit)

    # Rows with only a name: only if there is a single company they can mean.
    if registered and len({groups.root[o.id] for o in registered}) == 1:
        known = {profiles[o.id].state for o in registered if o.id in profiles}
        for o in (o for o in by_size if not o.uei):
            if not same_form(registered[0].name, o.name):
                continue
            if watchlisted(o.name, watchlist):
                attach(registered[0], o, ("name_only", "same distinctive name, no UEI of its own"))
            elif here := states.get(o.id, set()) & known:
                attach(
                    registered[0],
                    o,
                    ("name_only", f"same name in the same state ({min(here)}), no UEI of its own"),
                )

    for ids in groups.members.values():
        keep, *rest = [o for o in by_size if o.id in ids]
        for o in rest:
            rule, reason = why[o.id]
            profile = profiles.get(o.id)
            plan.merges.append(
                PlannedMerge(
                    keep.id,
                    o.id,
                    keep.name,
                    o.name,
                    o.uei,
                    rule,
                    reason,
                    profile.url if profile else None,
                )
            )
    if len(groups.members) > 1:
        plan.unexplained.append(sorted(groups.members))


def _plan_links(
    orgs: list[_Org],
    into: dict[int, int],
    profiles: dict[int, Profile],
    plan: Plan,
) -> None:
    by_id = {o.id: o for o in orgs}
    by_uei = {o.uei: into.get(o.id, o.id) for o in orgs if o.uei}
    by_name: dict[str, set[int]] = defaultdict(set)
    for o in orgs:
        by_name[o.norm].add(into.get(o.id, o.id))
    for org_id, profile in profiles.items():
        if org_id in into:
            continue
        child = by_id[org_id]
        owners = {u: normalize_name(n) for u, n in profile.parents if u != child.uei}
        owners = {u: n for u, n in owners.items() if n and n != child.norm}
        if len(set(owners.values())) != 1:
            continue
        parent_id = next((by_uei[u] for u in sorted(owners) if u in by_uei), None)
        if parent_id is None:
            named = by_name.get(next(iter(owners.values())), set())
            parent_id = next(iter(named)) if len(named) == 1 else None
        if parent_id is None or parent_id == org_id or by_id[parent_id].norm == child.norm:
            continue
        plan.links.append(
            ParentLink(org_id, parent_id, child.name, by_id[parent_id].name, profile.url)
        )


def plan(
    conn: psycopg.Connection,
    lookups: Lookups,
    *,
    watchlist: list[str] | None = None,
    override_agent: bool = False,
    link_min_usd: float = PARENT_LINK_MIN_USD,
) -> Plan:
    """What the rules would do now. Writes nothing but the lookup cache.

    `override_agent` lets a rule overrule a non-match that only the agent
    decided. Off by default: it is for a one-time clean-up of verdicts given
    when the agent was told that two UEIs mean two companies. A person's
    "different" and an undone merge always stand.
    """
    watchlist = config.recipients("usaspending") if watchlist is None else watchlist
    out = Plan()
    orgs = _live_companies(conn)
    dollars = _dollars(conn)
    forbidden = _excluded_pairs(conn, include_open=False)
    if override_agent:
        forbidden -= _agent_only_pairs(conn)
    states = _states(conn)

    by_name: dict[str, list[_Org]] = defaultdict(list)
    for o in orgs:
        if o.norm:
            by_name[o.norm].append(o)
    shared = [g for g in by_name.values() if len(g) > 1]
    # The most money first, so a lookup limit leaves out what matters least.
    shared.sort(key=lambda g: -sum(dollars.get(o.id, _NONE)[1] for o in g))
    profiles: dict[int, Profile] = {}
    for group in shared:
        found = _profiles(group, lookups, out)
        profiles |= found
        _plan_group(group, found, dollars, forbidden, watchlist, states, out)

    into = {m.other_id: m.canonical_id for m in out.merges}
    large = sorted(
        (o for o in orgs if dollars.get(o.id, _NONE)[1] >= link_min_usd and o.id not in into),
        key=lambda o: -dollars.get(o.id, _NONE)[1],
    )
    profiles |= _profiles([o for o in large if o.id not in profiles], lookups, out)
    _plan_links(orgs, into, profiles, out)
    out.lookups = lookups.sent
    return out


def apply_plan(conn: psycopg.Connection, planned: Plan) -> dict:
    """Carry out a plan, committing after each merge. Returns counts."""
    out = {"rule_merged": 0, "parent_links": 0, "failed": 0, "failures": []}
    for m in planned.merges:
        try:
            apply.merge(
                conn,
                m.canonical_id,
                m.other_id,
                confidence=CONFIDENCE,
                source="rule",
                evidence=m.evidence(),
            )
            conn.commit()
        except (apply.MergeError, psycopg.Error) as e:
            conn.rollback()
            log.error("rule merge %s -> %s failed: %s", m.other_id, m.canonical_id, e)
            out["failed"] += 1
            out["failures"].append(
                {
                    "input_ref": f"org:{m.canonical_id}:{m.other_id}",
                    "run_id": None,
                    "error": f"rule merge failed: {type(e).__name__}: {e}",
                }
            )
            continue
        out["rule_merged"] += 1
    with conn.transaction():
        for link in planned.links:
            child, parent = (apply.live_root(conn, i) for i in (link.child_id, link.parent_id))
            if child == parent:
                continue
            # One current parent per company: a sale replaces the old link.
            conn.execute(
                "DELETE FROM edges WHERE source = %s AND rel = 'part_of'"
                " AND src_type = 'organization' AND src_id = %s AND dst_id <> %s",
                (EDGE_SOURCE, child, parent),
            )
            upsert_edge(
                conn,
                ("organization", child, "part_of", "organization", parent),
                source=EDGE_SOURCE,
                stats=LoadStats(),
                evidence_url=link.url,
                confidence=1.0,
            )
            out["parent_links"] += 1
    conn.commit()
    return out
