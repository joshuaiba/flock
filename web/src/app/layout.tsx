import type { Metadata } from "next";
import { Cormorant_Garamond, EB_Garamond, IBM_Plex_Mono, Inter } from "next/font/google";
import { Flock } from "@/components/Flock";
import { Nav } from "@/components/Nav";
import { getRecord, keepFor, secondsToNextLoad } from "@/lib/server";
import "./globals.css";

// Identity: Cormorant Garamond (the wordmark, titles, entity names, large
// figures). Reading: EB Garamond (the Field Report, About copy, captions).
// Interface: Inter at 13px with tabular figures, for everything else. No bold
// anywhere: the heaviest weight in use is 500.
const display = Cormorant_Garamond({
  variable: "--font-cormorant",
  subsets: ["latin"],
  weight: ["400", "500"],
  style: ["normal", "italic"],
});
const serif = EB_Garamond({ variable: "--font-garamond", subsets: ["latin"], style: ["normal", "italic"] });
const sans = Inter({ variable: "--font-inter", subsets: ["latin"] });
// Numbers: IBM Plex Mono for dollars and counts (tabular by nature). Labels
// are never set in it: they are sentence case in the interface face.
const mono = IBM_Plex_Mono({ variable: "--font-plex-mono", subsets: ["latin"], weight: ["400", "500"] });

export const metadata: Metadata = {
  title: { default: "flock", template: "%s · flock" },
  description: "Following the money on the frontier of autonomy, from solicitation to production.",
};

// Runs before first paint so the mode and the "still" preference never flash.
// Dark is the default. A value stored by the painted design is carried over:
// "day" becomes "paper" and "dusk" becomes "dark". ("classic" is today's name
// for the painted look, chosen in the Display menu.)
const BOOT = `try{var d=document.documentElement,k="flock.theme",s=localStorage.getItem(k),t=s?JSON.parse(s):"dark",m=t==="paper"||t==="day"?"paper":t==="classic"?t:"dark";if(s&&m!==t)localStorage.setItem(k,JSON.stringify(m));d.dataset.theme=m;if(JSON.parse(localStorage.getItem("flock.still")||"false"))d.setAttribute("data-still","")}catch(e){}`;

/** Whether the record is sample data, for the mark in the top bar. It also sets
 *  how long the page being drawn is kept: every page passes through here. */
async function readSample(): Promise<boolean> {
  // `next build` draws only the 404 page, and cannot reach the API.
  if (process.env.NEXT_PHASE === "phase-production-build") return false;
  // The page's own requests decide whether it is drawn at all (serverGet). If
  // only this one failed, the page goes without the mark, and not for long.
  const record = await getRecord().catch(() => null);
  await keepFor(record ? secondsToNextLoad(record.refreshed_at) : 60);
  return record?.sample ?? false;
}

// Layers, in a fixed order: engravings (z-0, inside pages), the birds (z-10,
// the flock canvas, drawn on the landing page's hero only), text and controls
// (z-20 in the hero, so the flock passes behind the words), then the top bar
// (z-30). Classic adds a paper grain at z-15 (globals.css).
export default async function RootLayout({ children }: { children: React.ReactNode }) {
  const sample = await readSample();
  return (
    <html
      lang="en"
      data-theme="dark"
      className={`${display.variable} ${serif.variable} ${sans.variable} ${mono.variable} antialiased`}
      suppressHydrationWarning
    >
      <head>
        <script dangerouslySetInnerHTML={{ __html: BOOT }} />
      </head>
      <body className="min-h-svh">
        <Nav sample={sample} />
        <Flock />
        {children}
      </body>
    </html>
  );
}
