import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { Footer } from "@/components/Footer";
import { AsOf } from "@/components/Signals";
import { day, dollars } from "@/lib/format";
import { getRecord } from "@/lib/server";
import type { Definitions } from "@/lib/signals";

export const metadata: Metadata = { title: "About the numbers", alternates: { canonical: "/about/numbers" } };

// Drawn once, on the first visit after a deploy, then served from the CDN until
// the next nightly load (see src/lib/rewrites.ts and src/lib/server.ts).
export const dynamic = "force-static";
export const revalidate = 86400;
export const generateStaticParams = () => [];

const count = (n: number) => n.toLocaleString("en-US");

/** What the figures leave out, in plain words. Each line restates a limit that
 *  the definitions (or the data itself) already carry; none adds a claim. */
function limits(d: Definitions): { lead: string; rest: string }[] {
  return [
    {
      lead: "Stages are read from words, not from a field.",
      rest: "The sources publish no stage, so Phase I, Phase II and production are found in the wording of award descriptions. An award that does not name its stage is missed, and progress is followed per company, not per contract.",
    },
    // A limit only while it holds: with solicitations on record the figures
    // are not empty, and saying so would contradict the count above.
    ...(d.opportunities === 0
      ? [
          {
            lead: "Solicitation figures are empty until a solicitation source is loaded.",
            rest: "That covers topic heat, open solicitations, the solicitation stage and what each agency posted. None is loaded now, so those panels have nothing to show.",
          },
        ]
      : []),
    {
      lead: "A new entrant is new to this record, not necessarily to the market.",
      rest: d.first_award_day
        ? `The record starts on ${day(d.first_award_day)}. A company with years of awards before that day still counts as new the first time it appears here.`
        : "A company with years of earlier awards still counts as new the first time it appears here.",
    },
    {
      lead: "An award with two categories counts in both.",
      rest: "Category totals can therefore add up to more than the overall total. The one exception is the Forum's \u201cWhere the money went\u201d, which has to add up: there each award's dollars are split evenly across the category families it is tagged with.",
    },
    {
      lead: "Offices are not rolled up into their parent agency.",
      rest: "Each award is counted under the agency or office the source named, so an agency's own figure leaves out what its offices awarded.",
    },
    {
      lead: "Some percentages are withheld.",
      rest: `A change in dollars gets no percentage when the prior period is under ${dollars(d.min_baseline)}, and a change in solicitations gets none when the prior period had fewer than ${count(d.min_topic_baseline)}. Growth from almost nothing makes a large percentage that means little. When the record does not reach back a full prior period, no change is shown at all.`,
    },
    {
      lead: "Other transaction agreements are missing.",
      rest: "The Defense Department buys many prototypes, uncrewed aircraft among them, through agreements that are not contracts. USAspending does not publish them, so a company paid mostly that way looks smaller here than it is.",
    },
    {
      lead: "Money counts for the company that was paid.",
      rest: "Many small drones are bought through a distributor. Those dollars are the distributor's here, not the maker's.",
    },
    {
      lead: "There are no programs here.",
      rest: "The record knows companies, agencies, offices and solicitations. It cannot say which program an award belongs to.",
    },
  ];
}

async function Numbers() {
  const d = await getRecord();

  return (
    <article>
      <header>
        <h1 className="page-title">About the numbers</h1>
        <AsOf env={d} className="mt-3" />
      </header>

      {/* What the record holds. */}
      <dl className="mt-9 grid grid-cols-3 border-b border-t border-line border-t-line2">
        {[
          { k: "First award on record", v: d.first_award_day ? day(d.first_award_day) : "None yet" },
          { k: "Awards", v: count(d.awards) },
          { k: "Solicitations", v: count(d.opportunities) },
        ].map((x, i) => (
          <div key={x.k} className={`py-4 ${i ? "border-l border-line pl-4 sm:pl-6" : ""}`}>
            <dt className="text-muted">{x.k}</dt>
            <dd className="mt-1.5 font-display text-[1.75rem] leading-tight">{x.v}</dd>
          </div>
        ))}
      </dl>
      <p className="reading mt-7 !text-[1.125rem] text-muted">
        The figures defined below are computed from these records, once a night. Only awards and solicitations
        tagged as autonomy are in them.
        {d.opportunities === 0 && " No solicitation source is loaded, so the solicitation count is zero."}
        {d.sample &&
          " This is sample data: the companies and amounts are invented, so the site can be tried without the real sources."}
      </p>

      {/* One section per definition, in the API's own words. */}
      {d.items.map((it) => (
        <section key={it.key} id={it.key} className="mt-8 scroll-mt-24 border-t border-line pt-6">
          <h2 className="panel-title">{it.name}</h2>
          <p className="reading mt-2 !text-[1.125rem]">{it.text}</p>
          {it.tables.length > 0 && <p className="mt-2.5 text-muted">Source tables: {it.tables.join(", ")}</p>}
        </section>
      ))}

      {/* Not one of the API's figures: these contracts are in none of them. */}
      <section id="announced" className="mt-8 scroll-mt-24 border-t border-line pt-6">
        <h2 className="panel-title">Announced</h2>
        <p className="reading mt-2 !text-[1.125rem]">
          A contract the Defense Department, SAM.gov or the press has reported and USAspending has not published yet,
          which takes about 90 days. Its value is what the announcement says: often a ceiling (&ldquo;up to&rdquo;), or
          the size of one change to an older contract, and rarely money already obligated. So it is counted in no total,
          rank or chart here. Once USAspending publishes the contract, it leaves the announced list and its obligations
          count like any other. A change to an older contract, or a contract still unmatched, leaves after 150 days. Some announcements are read
          from prose by a language model; the company, the value and the agency are kept only if the text states them,
          and each row links to its source.
        </p>
      </section>

      <section id="limits" className="mt-14 scroll-mt-24 border-t border-line2 pt-8">
        <h2 className="text-[2rem] leading-tight">What these numbers cannot tell you</h2>
        <ul className="reading mt-4 !text-[1.125rem]">
          {limits(d).map((l) => (
            <li key={l.lead} className="border-b border-line py-3.5 last:border-b-0">
              <span className="text-ink">{l.lead}</span> <span className="text-muted">{l.rest}</span>
            </li>
          ))}
        </ul>
      </section>

      <p className="mt-10">
        <Link prefetch={false} href="/forum" className="btn">
          Back to the Forum
        </Link>
      </p>
    </article>
  );
}

export default async function AboutNumbersPage({ params }: { params: Promise<{ edition: string }> }) {
  if ((await params).edition !== "latest") notFound();
  return (
    <>
      <main className="mx-auto max-w-[41.75rem] px-4 pt-28 sm:px-6 sm:pt-32">
        <Numbers />
      </main>
      <Footer width="reading" />
    </>
  );
}
