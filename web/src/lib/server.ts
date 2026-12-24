import { unstable_cache } from "next/cache";
import { cache } from "react";
import { ofLoad } from "@/lib/api";
import { signalPath, type Definitions } from "@/lib/signals";

// What the pages use on the server: requests to the API, and how long a page
// drawn from the answers is kept.

/** Base URL of the API service. On Vercel (and under `vercel dev`) API_URL is
 *  injected by the web service's binding to the api service (vercel.json); it
 *  resolves at request time only, never during `next build`. Locally it falls
 *  back to `uv run python -m pipeline.api.dev`. */
function apiBase(): string {
  const base = process.env.API_URL ?? "http://127.0.0.1:8000";
  // new URL() drops the last path segment of a base without a trailing slash.
  return base.endsWith("/") ? base : `${base}/`;
}

async function ask(path: string, signal?: AbortSignal): Promise<Response> {
  // Not in the data cache: the page itself is what is cached. (The pages are
  // `force-static`, so an uncached fetch does not make them dynamic.)
  const res = await fetch(new URL(`api/${path}`, apiBase()), { cache: "no-store", signal });
  if (!res.ok && res.status !== 404) throw new Error(`api/${path}: ${res.status}`);
  return res;
}

/** The record as a whole: its as-of date, whether it is sample data, when it
 *  was last refreshed, and how many solicitations it holds. The layout and the
 *  pages all read it; `cache` makes that one request per page render. The API
 *  keeps its answers for hours; this one says whether a new load is in, so it
 *  is asked for afresh every ten minutes. */
export const getRecord = cache(async () => {
  const slot = new Date(Math.floor(Date.now() / 600_000) * 600_000).toISOString();
  const res = await ask(ofLoad(signalPath("definitions", {}), slot));
  if (!res.ok) throw new Error(`definitions: ${res.status}`);
  return (await res.json()) as Definitions;
});

/** Server-side fetch, straight to the API. It throws when there is no answer,
 *  and must: pages are stored and served to everyone, so a page drawn without
 *  its data would stick. A render that throws is not stored, and the page
 *  already stored stays up until one succeeds. */
export async function serverGet<T>(path: string): Promise<T> {
  const found = await serverFind<T>(path);
  if (found === null) throw new Error(`api/${path}: 404`);
  return found;
}

/** The same for one row by its number: null when the API says there is none. */
export async function serverFind<T>(path: string, signal?: AbortSignal): Promise<T | null> {
  const res = await ask(ofLoad(path, (await getRecord()).refreshed_at), signal);
  return res.ok ? ((await res.json()) as T) : null;
}

/** For a panel the page can do without: null when there is no answer, or none
 *  within ten seconds. The page is then drawn without the panel, and kept for
 *  fifteen minutes instead of until the next load, so the panel comes back. */
export async function serverTry<T>(path: string): Promise<T | null> {
  const found = await serverFind<T>(path, AbortSignal.timeout(10_000)).catch(() => null);
  if (found === null) await keepFor(900);
  return found;
}

const HOUR = 3600;
/** The nightly load starts at 09:00 UTC (.github/workflows/nightly.yml) and
 *  takes about 20 minutes: by 10:00 its numbers are normally in. */
const STARTS = 9;
const DONE = 10;

/** How long a page drawn from a record refreshed at `refreshedAt` stays good:
 *  until the next nightly load is in. When that load is late, look again after
 *  as long as it has been late, between one hour and twelve. */
export function secondsToNextLoad(refreshedAt: string, now = Date.now()): number {
  const last = new Date(refreshedAt);
  const next = new Date(last);
  next.setUTCHours(STARTS, 0, 0, 0);
  if (next <= last) next.setUTCDate(next.getUTCDate() + 1);
  next.setUTCHours(DONE);
  const left = Math.ceil((next.getTime() - now) / 1000);
  return left > 0 ? Math.max(left, 60) : Math.min(Math.max(-left, HOUR), 12 * HOUR);
}

/** Shorten the life of the page being rendered. A page's `revalidate` export
 *  is a constant; the shortest `revalidate` among the cached calls made while
 *  rendering wins over it, so this makes a cached call that does nothing else. */
export async function keepFor(seconds: number): Promise<void> {
  await unstable_cache(async () => true, ["page-life"], { revalidate: seconds })();
}
