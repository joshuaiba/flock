import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { Footer } from "@/components/Footer";
import { Agencies } from "@/components/forum/Agencies";
import { getOverview } from "@/components/forum/data";
import { ForumGutters } from "@/components/forum/ForumGutters";
import { JustAnnounced } from "@/components/forum/JustAnnounced";
import { FundingByCategory } from "@/components/forum/FundingByCategory";
import { HeadlineStats } from "@/components/forum/Headline";
import { HeatingUp } from "@/components/forum/HeatingUp";
import { LargestAwards } from "@/components/forum/LargestAwards";
import { LargestContracts } from "@/components/forum/LargestContracts";
import { WhereTheMoneyWent } from "@/components/forum/MoneyByFamily";
import { ReachedProduction } from "@/components/forum/ReachedProduction";
import { Rising } from "@/components/forum/Rising";
import { Watchlist } from "@/components/forum/Watchlist";
import { SignalFilters } from "@/components/SignalFilters";
import { AsOf } from "@/components/Signals";
import { parseWindow } from "@/lib/signals";
import { TAGS } from "@/lib/tags";

export const metadata: Metadata = { title: "The Forum", alternates: { canonical: "/forum" } };

// Drawn once, on the first visit after a deploy, then served from the CDN until
// the next nightly load (see src/lib/rewrites.ts and src/lib/server.ts).
export const dynamic = "force-static";
export const revalidate = 86400;
export const generateStaticParams = () => [];

// The dashboard's grid: twelve columns on a wide screen, one column (in this
// same order) on a narrow one. The order is the order of importance: what
// changed (the summary row), where the money went, what was just announced
// (not in the money yet), who is rising, what reached production, what is
// heating up, the largest contracts and awards, then the supporting sections.
// min-w-0 lets a section shrink below its widest table, which then scrolls
// inside it instead of stretching the page. Sections are set apart by space;
// there are no cards and no rules between them.
const GRID = "mt-14 grid grid-cols-1 gap-x-14 gap-y-16 lg:grid-cols-12";
const SPAN = {
  money: "min-w-0 lg:col-span-12",
  announced: "min-w-0 lg:col-span-12",
  rising: "min-w-0 lg:col-span-7",
  production: "min-w-0 lg:col-span-5",
  heating: "min-w-0 lg:col-span-12",
  contracts: "min-w-0 lg:col-span-12",
  largest: "min-w-0 lg:col-span-12",
  categories: "min-w-0 lg:col-span-12",
  agencies: "min-w-0 lg:col-span-7",
  watchlist: "min-w-0 lg:col-span-5",
};

/** The toolbar under the title: on the left the day the data runs through and
 *  where every figure is defined, on the right the window and the category. */
const TOOLBAR = "mt-5 flex flex-wrap items-center justify-between gap-x-8 gap-y-3";

/** The window and the category from the path, where "all" is every category. A
 *  value the rewrites never send has no page. */
function readFilters({ window, tag }: { window: string; tag: string }): { days: number; tag: string | null } {
  const days = parseWindow(window);
  if (String(days) !== window || (tag !== "all" && !TAGS.includes(tag))) notFound();
  return { days, tag: tag === "all" ? null : tag };
}

/** One page per window and category (`?window=&tag=`, see src/lib/rewrites.ts). */
export default async function ForumPage({ params }: { params: Promise<{ window: string; tag: string }> }) {
  const p = readFilters(await params);
  const { days, tag } = p;
  const o = await getOverview(days, tag);
  return (
    <>
      {/* The page's art: engraved figures in the margins, clear of the data. */}
      <ForumGutters />
      <main data-forum-column className="mx-auto max-w-[71.75rem] px-4 pt-24 sm:px-6 sm:pt-32">
        <h1 className="page-title">The Forum</h1>
        <div className={TOOLBAR}>
          <div className="flex flex-wrap items-baseline gap-x-5 gap-y-1">
            <AsOf env={o} />
            <Link prefetch={false} href="/about/numbers" className="ui-link">
              How these are counted
            </Link>
          </div>
          <SignalFilters basePath="/forum" window={days} tag={tag} asOf={o.as_of} />
        </div>

        <HeadlineStats {...p} />

        <div className={GRID}>
          <WhereTheMoneyWent {...p} className={SPAN.money} />
          <JustAnnounced {...p} className={SPAN.announced} />
          <Rising {...p} className={SPAN.rising} />
          <ReachedProduction {...p} className={SPAN.production} />
          <HeatingUp {...p} className={SPAN.heating} />
          <LargestContracts {...p} className={SPAN.contracts} />
          <LargestAwards {...p} className={SPAN.largest} />
          <FundingByCategory {...p} className={SPAN.categories} />
          <Agencies {...p} className={SPAN.agencies} />
          {/* The watchlist is the reader's own: it loads in the browser. */}
          <Watchlist className={SPAN.watchlist} />
        </div>
      </main>
      <Footer sample={o.sample} />
    </>
  );
}
