import type { Page } from "@/lib/signals";
import type { Board } from "./boards";
import { defaultSort, sameSort, tabOf, type Order, type Sort, type View } from "./view";

// The rows of one leaderboard, asked for in the order the address names. The
// server asks for the usual order (what is in the page's HTML); the browser
// asks for the others, from the same API.

/** What came back, and the order it is really in. */
export type Answer<P> = {
  page: P;
  /** null when it matches no column on screen */
  active: Sort | null;
  /** the API could not sort as asked, so the rows are in the usual order */
  fellBack: boolean;
};

/** Are two neighbouring values in the order asked for? Names are compared
 *  loosely: the database's alphabet is not exactly JavaScript's, and this must
 *  never call a correctly sorted list unsorted. */
function agrees(a: number | string, b: number | string, order: Order): boolean {
  const [lo, hi] = order === "asc" ? [a, b] : [b, a];
  if (typeof lo === "number" && typeof hi === "number") return lo <= hi;
  const x = String(lo);
  const y = String(hi);
  return (
    x <= y ||
    x.localeCompare(y, "en", { sensitivity: "base" }) <= 0 ||
    x.localeCompare(y, "en", { sensitivity: "base", ignorePunctuation: true }) <= 0
  );
}

/** True when the rows are ordered by `value` as asked, blanks last (the API
 *  puts them last in both directions). */
function inOrder<R>(rows: R[], value: (row: R) => number | string | null, order: Order): boolean {
  let last: number | string | null = null;
  let blanks = false;
  for (const row of rows) {
    const v = value(row);
    if (v == null) {
      blanks = true;
      continue;
    }
    if (blanks || (last != null && !agrees(last, v, order))) return false;
    last = v;
  }
  return true;
}

type Get = <T>(path: string) => Promise<T>;

/** Ask for the rows in one order. For any but the usual one: null when the API
 *  refused the sort, or sent rows that are not in it. The last case is an API
 *  that predates a sort option: it ignores the parameter instead of refusing
 *  it, and the page must not put a sort mark over rows that are not sorted. */
async function load<R, P extends Page<R>>(get: Get, board: Board<R, P>, view: View, sort: Sort): Promise<P | null> {
  if (sameSort(sort, defaultSort(tabOf(view.tab)))) return get<P>(board.path(view, null));
  const page = await get<P>(board.path(view, sort)).catch(() => null);
  const value = board.columns.find((c) => c.sort === sort.sort)?.value;
  return page && value && !inOrder(page.items, value, sort.order) ? null : page;
}

/** The columns that can be shown: those that compare with the prior period go
 *  when there is none. */
export function columnsOf<R, P extends Page<R>>(board: Board<R, P>, page: P) {
  return page.coverage.prior_complete ? board.columns : board.columns.filter((c) => !c.needsPrior);
}

/** The rows for a view. Throws when the API does not answer. */
export async function askBoard<R, P extends Page<R>>(get: Get, board: Board<R, P>, view: View): Promise<Answer<P>> {
  const usual = defaultSort(tabOf(view.tab));
  const asked: Sort = { sort: view.sort, order: view.order };
  let active: Sort | null = asked;
  let page = await load(get, board, view, asked);
  // The order asked for cannot be had: once more in the endpoint's own order.
  if (!page) {
    active = usual;
    page = await get<P>(board.path(view, null));
  }
  const fellBack = !sameSort(asked, active);

  // If the rows were ordered by a column that cannot be shown, ask again in an
  // order the reader can see.
  const columns = columnsOf(board, page);
  if (!columns.some((c) => c.sort === active?.sort)) {
    const instead = board.noPriorSort ?? usual;
    const again =
      !sameSort(instead, active) && columns.some((c) => c.sort === instead.sort)
        ? await load(get, board, view, instead)
        : null;
    if (again) page = again;
    active = again ? instead : null;
  }
  return { page, active, fellBack };
}
