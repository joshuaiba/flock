// Types and the browser's fetch helper for the read-only FastAPI service
// (pipeline/api). The server's are in server.ts.

export type Summary = {
  awards_30d: number;
  amount_30d: number;
  awards_total: number;
  amount_total: number;
  companies: number;
  open_opportunities: number;
  updated_at: string | null;
  sample: boolean;
};

export type RecentItem = {
  kind: "award" | "opportunity";
  id: number;
  amount: number | null;
  day: string;
  title: string | null;
  tags: string[];
  url: string | null;
  org_id: number | null;
  org_name: string | null;
  agency_name: string | null;
  closes?: string | null;
  is_new: boolean;
};

export type OrgKind = "company" | "agency" | "office";

export type Stage = {
  key: "solicitation" | "phase_1" | "phase_2" | "production";
  label: string;
  reached: boolean;
  date: string | null;
  amount: number;
  n: number;
};
export type OrgAward = {
  id: number;
  amount: number | null;
  day: string;
  description: string | null;
  url: string | null;
  tags: string[];
  source: string;
  source_id: string;
  stage: Stage["key"] | null;
  other_id: number | null;
  other_name: string | null;
};
/** A contract vehicle (an IDIQ, BOA or BPA): an agreement to order under,
 *  up to a ceiling. Nothing is obligated on the vehicle itself, so it has no
 *  amount: `ordered` is what its orders have obligated so far. */
export type Vehicle = {
  id: number;
  description: string | null;
  /** the most that may be ordered; null when none is on record */
  ceiling: number | null;
  ordered: number | null;
  orders: number | null;
  /** one of several awards of the same vehicle: the ceiling is the program's */
  shared: boolean | null;
  url: string | null;
  source: string;
  source_id: string;
  day: string;
  ends_at: string | null;
  open: boolean;
  org_id: number | null;
  org_name: string | null;
  org_display_name: string | null;
  agency_id: number | null;
  agency_name: string | null;
  agency_display_name: string | null;
  tags: string[];
};

/** A contract that has been announced and is not on USAspending yet
 *  (GET /api/announced). Its value is a ceiling or a face value, not dollars
 *  obligated: it is counted in no total and must not be added to one. */
export type Announced = {
  id: number;
  announced_on: string;
  awarded_on: string | null;
  /** null only when `value_type` is "unstated" */
  value: number | null;
  value_type: "contract_value" | "ceiling" | "modification" | "option" | "obligated" | "unstated";
  agency_name: string;
  agency_display_name: string;
  description: string;
  contract_number: string | null;
  is_modification: boolean;
  is_autonomy: boolean;
  /** several companies won it together: the value is all of theirs */
  shared: boolean;
  /** as the announcement names them; `org_id` is null for one we do not hold */
  companies: { name: string; display_name: string; org_id: number | null }[];
  org_ids: number[];
  evidence: string;
  title: string | null;
  url: string;
  publisher: string;
  also_reported: string[];
  award_id: number | null;
};

export type Org = {
  id: number;
  name: string;
  kind: OrgKind;
  uei: string | null;
  aliases: string[];
  tags: { slug: string; amount: number }[];
  tag: string | null;
  total: number;
  award_count: number;
  first_award: string | null;
  last_award: string | null;
  days_since_last: number | null;
  path: Stage[] | null;
  awards: OrgAward[];
  vehicles: Vehicle[];
  related: { id: number; name: string; kind: OrgKind; total: number; awards: number }[];
  family: { id: number; name: string; kind: OrgKind; relation: "parent" | "child" }[];
  opportunities: {
    id: number;
    title: string;
    url: string | null;
    posted: string | null;
    closes: string | null;
    open: boolean;
  }[];
  sources: { label: string; url: string; day: string }[];
};

export type Digest = {
  week_of: string;
  through: string;
  /** the last day of the seven `opened` covers: solicitations are published at once */
  solicitations_through: string;
  awards: number;
  amount: number;
  prev_awards: number;
  prev_amount: number;
  top: {
    id: number;
    amount: number;
    day: string;
    description: string | null;
    tags: string[];
    org_id: number | null;
    org_name: string | null;
    agency_id: number | null;
    agency_name: string | null;
  }[];
  by_tag: { slug: string; n: number; amount: number }[];
  newcomers: { id: number; name: string; first_day: string; amount: number }[];
  opened: {
    id: number;
    title: string;
    url: string | null;
    posted: string | null;
    closes: string | null;
    agency_id: number | null;
    agency_name: string | null;
  }[];
  closing: {
    id: number;
    title: string;
    url: string | null;
    closes: string;
    agency_id: number | null;
    agency_name: string | null;
  }[];
};

/** The same request, marked with the nightly load it is about. The API ignores
 *  the mark, but every cache on the way (the CDN, the API's own memory) keys on
 *  it, so an answer from before the load is never mixed with one from after. */
export function ofLoad(path: string, refreshedAt: string): string {
  return `${path}${path.includes("?") ? "&" : "?"}load=${encodeURIComponent(refreshedAt)}`;
}

/** Browser fetch, same origin. On Vercel the top-level /api rewrite in
 *  vercel.json routes it to the api service; under `pnpm dev` the rewrite in
 *  next.config.ts proxies it. */
export async function clientGet<T>(path: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(`/api/${path}`, { signal });
  if (!res.ok) throw new Error(`${path}: ${res.status}`);
  return (await res.json()) as T;
}
