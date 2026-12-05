import Link from "next/link";
import { NoRows, OrgLink, Panel } from "@/components/Signals";
import { serverGet, type Vehicle } from "@/lib/api";
import { day, money, moneyRound, plural, spell } from "@/lib/format";
import { tagPhrase } from "@/lib/tags";
import { Down, Scroll, type PanelProps } from "./shared";

const LIMIT = 10;

/** How much of a ceiling has been ordered, as a share: "1.3%", "41%". */
export function share(ordered: number | null, ceiling: number | null): string | null {
  if (!ceiling || ordered == null || ordered < 0) return null;
  const p = (ordered / ceiling) * 100;
  if (p === 0) return "0%";
  if (p < 0.1) return "under 0.1%";
  return `${p < 10 ? p.toFixed(1).replace(/\.0$/, "") : Math.round(p)}%`;
}

/** The panel's one sentence: who holds the largest, and how far it is drawn. */
function reading(items: Vehicle[], tag: string | null): string {
  const [top] = items;
  const who = top.org_display_name ?? top.org_name ?? "An unnamed recipient";
  const drawn =
    top.ordered != null && top.ordered > 0
      ? `, of which ${moneyRound(top.ordered)} has been ordered so far`
      : ", with nothing ordered under it yet";
  const where = tag ? ` in ${tagPhrase(tag)}` : "";
  return `${who} holds the largest${where}: up to ${moneyRound(top.ceiling)}${top.shared ? ", shared with other awardees" : ""}${drawn}.`;
}

/** The largest contract vehicles on record, by ceiling. These are the
 *  headline contracts ("a $20B enterprise agreement"): an agreement to order
 *  under, not money paid, which is why they are counted nowhere else on the
 *  page. Beside each ceiling is what has actually been ordered.
 *
 *  It does not follow the window: a ten-year vehicle signed two years ago is
 *  as current as one signed last month. It does follow the category. */
export async function LargestContracts({ tag, className = "" }: PanelProps) {
  const q = new URLSearchParams({ limit: String(LIMIT) });
  if (tag) q.set("tag", tag);
  const items = await serverGet<Vehicle[]>(`vehicles?${q}`);
  if (!items)
    return (
      <Panel title="Largest contracts" className={className}>
        <Down />
      </Panel>
    );
  return (
    <Panel
      title="Largest contracts"
      className={className}
      takeaway={items.length > 0 ? reading(items, tag) : undefined}
      note={
        <>
          The {items.length > 1 ? `${spell(items.length)} largest contract vehicles` : "largest contract vehicle"} on
          record (indefinite-delivery contracts and ordering agreements), by ceiling, whenever they were signed. A
          ceiling is the most that may be ordered, not money paid; &ldquo;ordered&rdquo; is what the orders under it
          have obligated so far. A shared ceiling belongs to a program with several awardees, not to one company.
          Vehicles are counted in no other figure on this page.
        </>
      }
    >
      {items.length === 0 ? (
        <NoRows>No {tag && <>{tagPhrase(tag)} </>}contract vehicles with a ceiling on record yet.</NoRows>
      ) : (
        <Scroll label="Largest contracts">
          <table className="ledger">
            <thead>
              <tr>
                <th scope="col">Holder</th>
                <th scope="col" className="hidden md:table-cell">
                  Let by
                </th>
                <th scope="col" className="hidden lg:table-cell">
                  Orders until
                </th>
                <th scope="col" className="num hidden sm:table-cell">
                  Ordered so far
                </th>
                <th scope="col" className="num max-sm:pr-0!">
                  Ceiling
                </th>
                <th scope="col" className="hidden sm:table-cell">
                  <span className="sr-only">Source record</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {items.map((v) => {
                const name = v.org_display_name ?? v.org_name;
                const drawn = share(v.ordered, v.ceiling);
                const source = v.url && (
                  <a href={v.url} target="_blank" rel="noreferrer" className="ui-link whitespace-nowrap">
                    Source<span className="sr-only">: contract record for {name ?? "this vehicle"}</span>
                  </a>
                );
                const ordered = (
                  <>
                    <span className="money">{money(v.ordered ?? 0)}</span>
                    {v.orders != null && <span className="text-muted"> on {plural(v.orders, "order")}</span>}
                  </>
                );
                return (
                  <tr key={v.id}>
                    <td className="w-full max-w-0 md:w-[34%]" title={v.description ?? undefined}>
                      {v.org_id && name ? (
                        <OrgLink
                          org={{ id: v.org_id, name, kind: "company", tag: v.tags[0] ?? null }}
                          className="max-w-full align-middle"
                        />
                      ) : (
                        <span className="name text-muted">Unnamed recipient</span>
                      )}
                      <span className="mt-0.5 block truncate text-[0.8125rem] text-muted">
                        {v.shared && <>Shared ceiling · </>}
                        {v.description ?? "No description on record"}
                      </span>
                      {/* On a phone the figures that lost their columns move here. */}
                      <span className="mt-0.5 flex flex-wrap items-center gap-x-2 text-[0.8125rem] text-muted sm:hidden">
                        <span>{ordered}</span>
                        {source}
                      </span>
                    </td>
                    <td className="hidden max-w-0 md:table-cell md:w-[24%]">
                      {v.agency_id ? (
                        <Link
                          href={`/entity/${v.agency_id}`}
                          className="block truncate font-medium no-underline hover:underline"
                        >
                          {v.agency_display_name ?? v.agency_name}
                        </Link>
                      ) : (
                        <span className="text-muted">—</span>
                      )}
                    </td>
                    <td className="hidden whitespace-nowrap text-muted lg:table-cell">
                      {v.ends_at ? (v.open ? day(v.ends_at) : `Closed ${day(v.ends_at)}`) : "—"}
                    </td>
                    <td className="num hidden whitespace-nowrap sm:table-cell">
                      {ordered}
                      {/* The same figure as a length of the ceiling. */}
                      {drawn && (
                        <span className="vehicle-drawn" title={`${drawn} of the ceiling`} aria-hidden="true">
                          <span
                            style={{
                              width: `${Math.min(100, Math.max(1.5, ((v.ordered ?? 0) / (v.ceiling ?? 1)) * 100)).toFixed(2)}%`,
                            }}
                          />
                        </span>
                      )}
                    </td>
                    <td className="num money max-sm:pr-0!">{money(v.ceiling)}</td>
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
