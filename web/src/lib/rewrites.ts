// Public addresses to the pages behind them.
//
// Every page is rendered once, stored, and served from the CDN until the next
// nightly load (src/lib/server.ts). A page that read `searchParams` could not
// be: it would run a function on every view. So the query values that choose
// what the server draws become path segments here, inside the routing layer:
//
//   /forum?window=30&tag=maritime  ->  /forum/30/maritime
//
// The address in the browser does not change. Only values listed here reach a
// path of their own. Anything else (?utm_source=, ?window=abc) gets the default
// page, so no address can mint a new entry in the cache.
//
// This file is read by next.config.ts, so it imports nothing through "@/".

import { TAGS } from "./tags";

type Part = { key: string; values: readonly string[]; fallback: string };
type Rewrite = { source: string; destination: string; has?: { type: "query"; key: string; value: string }[] };

/** One rewrite for every subset of the parts found in the query, the fullest
 *  first; a part that is missing or unknown takes its fallback. */
function byQuery(source: string, parts: Part[]): Rewrite[] {
  const out: Rewrite[] = [];
  for (let mask = 2 ** parts.length - 1; mask >= 0; mask--) {
    const has = parts.filter((_, i) => mask & (1 << i));
    out.push({
      source,
      destination: `${source}/${parts.map((p) => (has.includes(p) ? `:${p.key}` : p.fallback)).join("/")}`,
      ...(has.length && {
        has: has.map((p) => ({ type: "query" as const, key: p.key, value: `(?<${p.key}>${p.values.join("|")})` })),
      }),
    });
  }
  const size = (r: Rewrite) => r.has?.length ?? 0;
  return out.sort((a, b) => size(b) - size(a));
}

const WINDOW: Part = { key: "window", values: ["30", "365"], fallback: "90" };
const TAG: Part = { key: "tag", values: TAGS, fallback: "all" };
const TAB: Part = { key: "tab", values: ["rising", "entrants", "transitions", "agencies"], fallback: "recipients" };
const BOARDS = "/forum/leaderboards";
const TOPICS = { type: "query" as const, key: "tab", value: "topics" };

export const PAGE_REWRITES: Rewrite[] = [
  // Pages with nothing to choose have a segment too: a route with a parameter
  // is rendered on its first visit, not during `next build`, where the API
  // cannot be reached and an empty page would be stored.
  { source: "/", destination: "/home/latest" },
  { source: "/feed", destination: "/feed/latest" },
  { source: "/about/numbers", destination: "/about/numbers/latest" },
  // Topics are the categories: that board ignores `tag`, so it has no page per tag.
  ...WINDOW.values.map((w) => ({
    source: BOARDS,
    destination: `${BOARDS}/topics/${w}/all`,
    has: [TOPICS, { type: "query" as const, key: "window", value: w }],
  })),
  { source: BOARDS, destination: `${BOARDS}/topics/90/all`, has: [TOPICS] },
  ...byQuery(BOARDS, [TAB, WINDOW, TAG]),
  ...byQuery("/forum", [WINDOW, TAG]),
  // "recent" is the old name of the 90-day window.
  { source: "/graph", destination: "/graph/90d", has: [{ type: "query", key: "window", value: "recent" }] },
  ...byQuery("/graph", [{ key: "window", values: ["30d", "90d", "1y", "all"], fallback: "auto" }]),
];
