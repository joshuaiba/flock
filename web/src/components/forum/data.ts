import { cache } from "react";
import { serverGet } from "@/lib/server";
import { signalPath, type Overview } from "@/lib/signals";

/** The overview is read by the page (as-of date, sample flag), the headline
 *  figures and the money chart. `cache` makes that one request per page render. */
export const getOverview = cache((days: number, tag: string | null) =>
  serverGet<Overview>(signalPath("overview", { window: days, tag })),
);
