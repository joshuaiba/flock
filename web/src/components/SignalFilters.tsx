"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useTransition } from "react";
import { endDay, WINDOWS, windowLabel } from "@/lib/signals";
import { TAGS, tagLabel } from "@/lib/tags";
import { LinkWait } from "./LinkWait";

/** The window selector and the category filter, shared by the Forum and the
 *  leaderboards. The state lives in the URL (`?window=90&tag=maritime`), so a
 *  view can be shared; `params` are the page's other query values to keep.
 *
 *  A window ends on the newest award on record, not today, so the buttons
 *  carry that day after them: "30 days · 90 days · 1 year, to Aug 19".
 *  `asOf` is that day. */
export function SignalFilters({
  basePath,
  window: current,
  tag,
  asOf,
  params = {},
  showTag = true,
  className = "",
}: {
  basePath: string;
  window: number;
  tag: string | null;
  asOf: string;
  params?: Record<string, string | undefined>;
  showTag?: boolean;
  className?: string;
}) {
  const router = useRouter();
  const [waiting, start] = useTransition();
  const href = (next: Record<string, string | number | null>) => {
    const q = new URLSearchParams();
    const all = { ...params, window: String(current), tag: tag ?? undefined, ...next };
    for (const [k, v] of Object.entries(all)) {
      if (v == null || v === "" || (k === "window" && String(v) === "90")) continue;
      q.set(k, String(v));
    }
    const s = q.toString();
    return s ? `${basePath}?${s}` : basePath;
  };
  return (
    <div className={`flex flex-wrap items-center gap-x-3 gap-y-2 ${className}`}>
      <div className="seg" role="group" aria-label={`Window, ending ${endDay(asOf)}`}>
        {WINDOWS.map((w) => (
          <Link
            key={w}
            href={href({ window: w })}
            prefetch={false}
            rel="nofollow"
            scroll={false}
            aria-current={w === current ? "true" : undefined}
          >
            {windowLabel(w)}
            <LinkWait />
          </Link>
        ))}
      </div>
      <span className="whitespace-nowrap text-muted" title="The windows end on the newest award on record">
        to {endDay(asOf)}
      </span>
      {showTag && (
        <select
          aria-label="Category"
          value={tag ?? ""}
          onChange={(e) => {
            const to = href({ tag: e.target.value || null });
            start(() => router.push(to, { scroll: false }));
          }}
          className={`field w-[13.5rem] max-w-full ${waiting ? "opacity-60" : ""}`}
        >
          <option value="">All categories</option>
          {TAGS.map((t) => (
            <option key={t} value={t}>
              {tagLabel(t)}
            </option>
          ))}
        </select>
      )}
    </div>
  );
}
