import Link from "next/link";
import { OrgLink, Panel } from "@/components/Signals";
import { lead, newest, sharedText, valueText } from "@/lib/announced";
import type { Announced } from "@/lib/api";
import { day, plural, truncate } from "@/lib/format";
import { keepFor, serverTry } from "@/lib/server";
import { Scroll, type PanelProps } from "./shared";

const LIMIT = 10;

/** What a reader must know before reading a value, on both pages. */
export const NOT_COUNTED =
  "Not counted in any total: USAspending publishes Defense contracts about 90 days after signing.";

/** Announced contracts as a ledger, newest first. On a company's own page
 *  (`orgId`) the company is not repeated: the contract leads the row, and the
 *  others who share it are named under it. */
export function AnnouncedRows({ items, orgId }: { items: Announced[]; orgId?: number }) {
  return (
    <Scroll label="Just announced">
      <table className="ledger">
        <thead>
          <tr>
            <th scope="col">{orgId ? "Contract" : "Company"}</th>
            <th scope="col" className="hidden md:table-cell">
              Bought by
            </th>
            <th scope="col" className="hidden sm:table-cell">
              Date
            </th>
            <th scope="col" className="num max-sm:pr-0!">
              Announced value
            </th>
            <th scope="col" className="hidden sm:table-cell">
              <span className="sr-only">Source</span>
            </th>
          </tr>
        </thead>
        <tbody>
          {items.map((a) => {
            const who = lead(a);
            const others = a.companies.length - 1;
            const shared = sharedText(a);
            const source = (
              <a href={a.url} target="_blank" rel="noreferrer" className="ui-link whitespace-nowrap" title={a.publisher}>
                Source<span className="sr-only">: {a.publisher}, {who.display_name}</span>
              </a>
            );
            return (
              <tr key={a.id}>
                <td className="w-full max-w-0 md:w-[46%]" title={a.description}>
                  {orgId ? (
                    <span className="block font-medium">{truncate(a.description, 140)}</span>
                  ) : (
                    <>
                      {who.org_id ? (
                        <OrgLink
                          org={{ id: who.org_id, name: who.display_name, kind: "company", tag: null }}
                          className="max-w-full align-middle"
                        />
                      ) : (
                        <span className="name block truncate">{who.display_name}</span>
                      )}
                      <span className="mt-0.5 block truncate text-[0.8125rem] text-muted">
                        {others > 0 && <>and {plural(others, "other")} · </>}
                        {a.description}
                      </span>
                    </>
                  )}
                  {/* On a phone what lost its column moves here. */}
                  <span className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[0.8125rem] text-muted sm:hidden">
                    <span>{day(a.announced_on, true)}</span>
                    <span>{a.agency_display_name}</span>
                    {source}
                  </span>
                </td>
                <td className="hidden text-muted md:table-cell">{a.agency_display_name}</td>
                <td className="hidden whitespace-nowrap text-muted sm:table-cell">{day(a.announced_on)}</td>
                <td className="num max-sm:pr-0!">
                  <span className={`block ${a.value == null ? "text-muted" : ""}`}>{valueText(a)}</span>
                  {shared && <span className="block text-[0.8125rem] text-muted">{shared}</span>}
                  <span className="announced-mark mt-1">Announced</span>
                </td>
                <td className="hidden w-px text-right sm:table-cell">{source}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </Scroll>
  );
}

/** The newest announced autonomy contracts, before USAspending has them.
 *
 *  It follows neither the window (which ends on the newest award on record,
 *  about 90 days before these) nor the category: an announcement is known to
 *  be about autonomy, but has not been sorted into a category. With one
 *  chosen, the small print says so.
 *
 *  The section is left out when there is nothing to list, which on a working
 *  site means the announcements are not loaded yet: such a page is kept for
 *  an hour, not until the next load. */
export async function JustAnnounced({ tag, className = "" }: PanelProps) {
  const items = await serverTry<Announced[]>(`announced?autonomy=true&limit=${LIMIT}`);
  if (!items) return null;
  if (items.length === 0) {
    await keepFor(3600);
    return null;
  }
  return (
    <Panel
      id="announced"
      title="Just announced"
      className={className}
      takeaway={
        <>
          {newest(items)} {NOT_COUNTED}
        </>
      }
      note={
        <>
          The newest autonomy contracts reported by the Defense Department, on SAM.gov or in the press that USAspending
          has not published. &ldquo;Up to&rdquo; is a ceiling, the most that may be ordered; a change is the value of
          one modification to an older contract. A shared value belongs to all its winners together. The window
          {tag && " and the category"} above {tag ? "do" : "does"} not apply here.{" "}
          <Link prefetch={false} href="/about/numbers#announced" className="ui-link">
            What &ldquo;announced&rdquo; means
          </Link>
        </>
      }
    >
      <AnnouncedRows items={items} />
    </Panel>
  );
}
