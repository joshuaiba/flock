import type { Metadata } from "next";
import { notFound } from "next/navigation";
import { GraphScreen } from "@/components/explorer/GraphScreen";
import { serverGet } from "@/lib/server";
import { parseWindowKey, type Flows } from "@/lib/flows";

export const metadata: Metadata = { title: "Graph", alternates: { canonical: "/graph" } };

// Drawn once, on the first visit after a deploy, then served from the CDN until
// the next nightly load (see src/lib/rewrites.ts and src/lib/server.ts).
export const dynamic = "force-static";
export const revalidate = 86400;
export const generateStaticParams = () => [];

/** One page per window, with the drawing in its own HTML. "auto" is /graph
 *  with no `?window=`: the API picks the first window with an award in it, so
 *  the page never opens empty. The rest of the address (view, focus, filters)
 *  is read in the browser, by GraphScreen. */
export default async function GraphPage({ params }: { params: Promise<{ window: string }> }) {
  const { window } = await params;
  const key = parseWindowKey(window);
  if (key !== window && window !== "auto") notFound();
  return (
    <main>
      <GraphScreen initial={await serverGet<Flows>(key ? `flows?window=${key}` : "flows")} />
    </main>
  );
}
