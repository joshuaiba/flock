import Link from "next/link";
import { NoRows, OrgLink, Panel } from "@/components/Signals";
import { day, money } from "@/lib/format";
import { serverGet } from "@/lib/server";
import { period, signalPath, type AwardRow, type Page } from "@/lib/signals";
import { tagLabel, tagPhrase } from "@/lib/tags";
import { Scroll, type PanelProps } from "./shared";

const WORDS = ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten"];

/** The panel's one-line reading: how many awards are listed, and the category
 *  that took the most of them. `when` is the window in words. */
function reading(items: AwardRow[], when: string, tag: string | null): string {
  const n = items.length;
  const head = `The ${n === 1 ? "largest single award" : `${WORDS[n]?.toLowerCase() ?? n} largest single awards`} in ${when}${tag ? `, in ${tagPhrase(tag)}` : ""}.`;
  if (tag || n < 2) return head;
  const counts = new Map<string, number>();
  for (const a of items) for (const t of a.tags) counts.set(t, (counts.get(t) ?? 0) + 1);
  const [top, k] = [...counts].sort((a, b) => b[1] - a[1])[0] ?? [null, 0];
  if (!top || k < 2) return head;
  return `${head} ${WORDS[k] ?? k} went to ${tagPhrase(top)}.`;
}

/** Whether it was signed in an earlier year than it was paid: then the row says
 *  so, or a 2019 contract would read as a new one. */
const older = (a: AwardRow) => a.signed.slice(0, 4) < a.day.slice(0, 4);

/** The ten biggest single awards in the window: when, who got it, who paid,
 *  in which category and how much, with a link to the source record when
 *  there is one. */
export async function LargestAwards({ days, tag, className = "" }: PanelProps) {
  const d = await serverGet<Page<AwardRow>>(signalPath("largest-awards", { window: days, tag, limit: 10 }));
  return (
    <Panel
      title="Largest awards"
      className={className}
      takeaway={d.items.length > 0 ? reading(d.items, period(d), tag) : undefined}
      note={
        <>
          By dollars obligated in the window, largest first. An older contract is listed with what it was paid in it.
          {/* only where there is a pointer to point with */}
          <span className="hidden [@media(hover:hover)]:inline"> Point at a recipient for what the award was for.</span>
        </>
      }
    >
      {d.items.length === 0 ? (
        <NoRows>
          No {tag && <>{tagPhrase(tag)} </>}awards on record in {period(d)}.
        </NoRows>
      ) : (
        <Scroll label="Largest awards">
          {/* On a phone the office and the date move under the recipient. */}
          <table className="ledger">
            <thead>
              <tr>
                <th scope="col" className="hidden md:table-cell">
                  Date
                </th>
                <th scope="col">Recipient</th>
                <th scope="col" className="hidden md:table-cell">
                  Awarding office
                </th>
                <th scope="col" className="hidden lg:table-cell">
                  Category
                </th>
                {/* below `sm` this is the last column shown, so it runs to the rule's end */}
                <th scope="col" className="num max-sm:pr-0!">
                  Amount
                </th>
                <th scope="col" className="hidden sm:table-cell">
                  <span className="sr-only">Source record</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {d.items.map((a) => {
                const source = a.url && (
                  <a href={a.url} target="_blank" rel="noreferrer" className="ui-link whitespace-nowrap">
                    Source<span className="sr-only">: award record for {a.recipient?.name ?? "this award"}</span>
                  </a>
                );
                return (
                  <tr key={a.id}>
                    <td className="hidden w-px whitespace-nowrap pr-8! text-muted md:table-cell">
                      {day(a.day, d.window_days < 365)}
                      {older(a) && <span className="block text-[0.8125rem]">signed {a.signed.slice(0, 4)}</span>}
                    </td>
                    <td className="w-full max-w-0 md:w-[30%]" title={a.description ?? undefined}>
                      {a.recipient ? (
                        <OrgLink org={a.recipient} className="max-w-full align-middle" />
                      ) : (
                        <span className="name text-muted">Unnamed recipient</span>
                      )}
                      <span className="mt-0.5 flex flex-wrap items-center gap-x-2 text-[0.8125rem] text-muted md:hidden">
                        {a.agency && <span className="min-w-0 truncate">{a.agency.name}</span>}
                        <span className="whitespace-nowrap">
                          {day(a.day)}
                          {older(a) && `, signed ${a.signed.slice(0, 4)}`}
                        </span>
                        <span className="sm:hidden">{source}</span>
                      </span>
                    </td>
                    <td className="hidden max-w-0 md:table-cell md:w-[32%]">
                      {a.agency ? (
                        <Link prefetch={false} href={`/entity/${a.agency.id}`} className="block truncate font-medium no-underline hover:underline">
                          {a.agency.name}
                        </Link>
                      ) : (
                        <span className="text-muted">—</span>
                      )}
                    </td>
                    <td className="hidden whitespace-nowrap text-muted lg:table-cell">
                      {a.tags.length > 0 ? tagLabel(a.tags[0]) : "—"}
                    </td>
                    <td className="num money max-sm:pr-0!">{money(a.amount)}</td>
                    <td className="hidden w-px text-right sm:table-cell">{source}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </Scroll>
      )}
    </Panel>
  );
}
