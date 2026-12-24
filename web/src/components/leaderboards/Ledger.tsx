import "../forum/forum.css";
import { Empty } from "@/components/Empty";
import { NoRows, Panel, SkeletonRows } from "@/components/Signals";
import { day } from "@/lib/format";
import { periodLabel, priorLabel, WINDOWS, type Definitions, type Page } from "@/lib/signals";
import { tagLabel } from "@/lib/tags";
import { QueryLink } from "../UrlSearch";
import { columnsOf, type Answer } from "./answer";
import type { Board, Column, Ctx } from "./boards";
import { LEDGER_ID, PAGE_SIZE, sortHref, tabOf, viewHref, type Sort, type View } from "./view";

// One leaderboard, drawn from its description in boards.tsx and the rows that
// askBoard brought (answer.ts): the table with its sortable headers, the paging
// line, and the states around it (nothing to show, nothing to compare with).

// Paging links jump to the ledger's top; this keeps it clear of the top bar.
const CARD = "scroll-mt-24";

/** The section while its rows load. It carries the ledger's id, which paging
 *  links jump to. */
export function LedgerSkeleton({ title }: { title?: string }) {
  return (
    <section id={LEDGER_ID} className={CARD} aria-busy="true">
      {title ? <h2 className="panel-title">{title}</h2> : <span className="skeleton h-7 w-52" />}
      <span className="sr-only">Loading</span>
      <span className="skeleton mt-3 h-3.5 w-full max-w-xl" />
      <SkeletonRows rows={10} className="mt-5" />
    </section>
  );
}

/** How a column behaves on a phone, where the ledger is wider than the
 *  screen and scrolls sideways inside its section: the name column (the first
 *  that is not a rank or a place) stays put at the left edge, so a figure
 *  scrolled into view still has its name beside it; the company's category,
 *  the least needed column, is left out to bring the figures closer. See
 *  .ledger-stick and .ledger-skip in forum.css. */
function phoneClass<R, P>(col: Column<R, P>, columns: Column<R, P>[]): string {
  const name = columns.find((c) => c.key !== "rank" && c.key !== "place");
  if (col === name) return "ledger-stick";
  return col.key === "category" ? "ledger-skip" : "";
}

function Head<R, P>({
  col,
  view,
  active,
  sortable,
  phone,
}: {
  col: Column<R, P>;
  view: View;
  active: Sort | null;
  sortable: boolean;
  /** the column's phone behavior (phoneClass) */
  phone: string;
}) {
  const align = `${col.num ? "num" : ""} ${phone}`;
  if (!sortable || !col.sort)
    return (
      <th scope="col" className={align} title={col.hint}>
        {col.head}
      </th>
    );
  const on = active?.sort === col.sort ? active.order : null;
  const { href, next } = sortHref(view, col.sort, active);
  return (
    <th scope="col" className={align} title={col.hint} aria-sort={on ? (on === "asc" ? "ascending" : "descending") : undefined}>
      {/* On a column of figures the caret sits before the word, so the word
          ends where the figures do. */}
      <QueryLink href={href} className={`inline-flex items-center gap-1 hover:text-ink ${col.num ? "flex-row-reverse" : ""}`}>
        {col.head}
        <span className="sr-only">: sort {next === "asc" ? "ascending" : "descending"}</span>
        {/* The caret keeps its place on every sortable header, so the columns
            do not shift when the sort moves; it shows faintly on hover. It
            points up for ascending, down for descending. */}
        <svg
          viewBox="0 0 10 10"
          className="forum-sort"
          data-on={on ? "" : undefined}
          fill="none"
          stroke="currentColor"
          strokeWidth="1.4"
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
        >
          <path d={(on ?? next) === "asc" ? "M2 6.5 5 3.5l3 3" : "M2 3.5 5 6.5l3-3"} />
        </svg>
      </QueryLink>
    </th>
  );
}

/** "rows 26 to 50 of 132", with previous and next when there is more than one page. */
function Pager<R>({ page, view }: { page: Page<R>; view: View }) {
  const n = (v: number) => v.toLocaleString("en-US");
  const from = page.offset + 1;
  const to = page.offset + page.items.length;
  const step = (label: string, target: number, on: boolean) =>
    on ? (
      <QueryLink href={viewHref(view, { page: target }, LEDGER_ID)} className="btn btn-sm">
        {label}
      </QueryLink>
    ) : (
      // No such page: the same button, faded, so the row does not jump
      // between pages. Hidden from screen readers, which have the count.
      <span className="btn btn-sm" aria-disabled="true" aria-hidden="true">
        {label}
      </span>
    );
  return (
    <nav className="mt-4 flex flex-wrap items-center justify-between gap-x-6 gap-y-3" aria-label="Pages of this leaderboard">
      <p className="text-muted">
        Rows {n(from)} to {n(to)} of {n(page.total)}
      </p>
      {page.total > PAGE_SIZE && (
        <div className="flex items-center gap-2">
          {step("Previous", view.page - 1, view.page > 1)}
          {step("Next", view.page + 1, to < page.total)}
        </div>
      )}
    </nav>
  );
}

export function Ledger<R, P extends Page<R>>({
  board,
  view,
  answer: { page, active, fellBack },
  record,
}: {
  board: Board<R, P>;
  view: View;
  answer: Answer<P>;
  record: Definitions;
}) {
  const prior = page.coverage.prior_complete;
  // The topics board counts solicitations, and the API judges its prior period by them.
  const bySolicitations = board.tab === "topics";
  const began = bySolicitations ? page.coverage.first_solicitation_day : page.coverage.first_award_day;
  const noPrior = began
    ? `Our ${bySolicitations ? "solicitation record" : "data"} begins ${day(began)}, after ${priorLabel(page.window_days)} began, so there is no full earlier period to compare with.`
    : `There are no ${bySolicitations ? "solicitations" : "awards"} on record yet, so there is no earlier period to compare with.`;

  const columns = columnsOf(board, page);
  const ctx: Ctx<P> = { page, view, active, record };
  const title = board.title;
  // Kept to a readable measure: the section is as wide as the widest table.
  const note = <span className="block max-w-3xl">{board.note(ctx)}</span>;

  if (board.needsPrior && !prior)
    return (
      <Panel title={title} id={LEDGER_ID} className={CARD}>
        <Empty title="No earlier period to compare with">
          {noPrior}
          {/* Only when a shorter window exists and there are awards for it to reach. */}
          {began && page.window_days > WINDOWS[0] && " Try a shorter window."}
        </Empty>
      </Panel>
    );

  if (page.items.length === 0)
    return (
      <Panel title={title} note={note} id={LEDGER_ID} className={CARD}>
        {page.total > 0 ? (
          // A page number past the end, most likely from an old link.
          <NoRows>
            There is no page {view.page} of this list. <QueryLink href={viewHref(view, { page: 1 })}>Back to the first page</QueryLink>
          </NoRows>
        ) : (
          <Empty title={board.empty.title}>{board.empty.text(ctx)}</Empty>
        )}
      </Panel>
    );

  const rows = board.arrange ? board.arrange(page.items, ctx) : page.items;
  const sorts = tabOf(view.tab).sorts;
  const caption = `${title}, ${periodLabel(page)}${page.tag ? `, ${tagLabel(page.tag)}` : ""}`;

  return (
    <Panel title={title} note={note} id={LEDGER_ID} className={CARD}>
      {!prior && columns.length < board.columns.length && <p className="mb-3 max-w-3xl text-muted">{noPrior} Changes are not shown.</p>}
      {fellBack && (
        <p className="mb-3 max-w-3xl text-muted" role="status">
          The data service could not sort by that column just now, so the list is in its usual order.
        </p>
      )}
      {/* A wide ledger scrolls inside its section, never the page. The region can
          take focus, so it also scrolls from the keyboard. It is `relative` so
          the visually hidden labels inside far-right cells (absolutely
          positioned) are clipped with the table instead of widening the page. */}
      <div className="relative overflow-x-auto" tabIndex={0} role="region" aria-label={`${caption}: table`}>
        <table className={`ledger ${board.width}`}>
          <caption className="sr-only">{caption}</caption>
          <thead>
            <tr>
              {columns.map((col) => (
                <Head
                  key={col.key}
                  col={col}
                  view={view}
                  active={active}
                  sortable={col.sort != null && Object.hasOwn(sorts, col.sort)}
                  phone={phoneClass(col, columns)}
                />
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, i) => (
              <tr key={board.rowKey(row)}>
                {columns.map((col) => (
                  <td key={col.key} className={`${col.num ? "num" : ""} ${col.className ?? ""} ${phoneClass(col, columns)}`}>
                    {col.cell(row, ctx, page.offset + i)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <Pager page={page} view={view} />
    </Panel>
  );
}
