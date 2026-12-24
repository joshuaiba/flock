import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { Footer } from "@/components/Footer";
import { askBoard } from "@/components/leaderboards/answer";
import { BOARDS } from "@/components/leaderboards/boards";
import { Leaderboards } from "@/components/leaderboards/Leaderboards";
import { BASE, parseView } from "@/components/leaderboards/view";
import { AsOf } from "@/components/Signals";
import { getRecord, serverGet } from "@/lib/server";

export const metadata: Metadata = { title: "Leaderboards", alternates: { canonical: BASE } };

// Drawn once, on the first visit after a deploy, then served from the CDN until
// the next nightly load (see src/lib/rewrites.ts and src/lib/server.ts).
export const dynamic = "force-static";
export const revalidate = 86400;
export const generateStaticParams = () => [];

type Params = Promise<{ tab: string; window: string; tag: string }>;

/** One page per tab, window and category (`?tab=&window=&tag=`, see
 *  src/lib/rewrites.ts), with the first rows in the board's usual order. The
 *  sort and the page number are read in the browser, by Leaderboards. */
export default async function LeaderboardsPage({ params }: { params: Params }) {
  const { tab, window, tag } = await params;
  const base = parseView({ tab, window, tag });
  if (base.tab !== tab || String(base.window) !== window || (base.tag ?? "all") !== tag) notFound();
  const [record, first] = await Promise.all([getRecord(), askBoard(serverGet, BOARDS[base.tab], base)]);
  return (
    <>
      <main className="mx-auto max-w-[71.75rem] px-4 pt-24 sm:px-6 sm:pt-32">
        <header>
          <h1 className="page-title">Leaderboards</h1>
          <div className="mt-5 flex flex-wrap items-baseline gap-x-5 gap-y-1">
            <AsOf env={record} />
            <Link prefetch={false} href="/forum" className="ui-link">
              Back to the Forum
            </Link>
            <Link prefetch={false} href="/about/numbers" className="ui-link">
              How these are counted
            </Link>
          </div>
        </header>
        <Leaderboards base={base} first={first} record={record} />
      </main>
      <Footer sample={record.sample} />
    </>
  );
}
