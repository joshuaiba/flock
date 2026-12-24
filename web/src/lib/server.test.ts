import { describe, expect, it, vi } from "vitest";
import { TABS } from "@/components/leaderboards/view";
import { WINDOW_KEYS } from "@/lib/flows";
import { PAGE_REWRITES } from "@/lib/rewrites";
import { WINDOWS } from "@/lib/signals";
import { TAGS } from "@/lib/tags";

vi.mock("next/cache", () => ({ unstable_cache: vi.fn() }));
const { secondsToNextLoad } = await import("@/lib/server");

/** Where an address goes, as Next matches it: the first rule that fits. */
function goes(path: string): string {
  const url = new URL(path, "http://x");
  for (const r of PAGE_REWRITES) {
    if (r.source !== url.pathname) continue;
    const found: Record<string, string> = {};
    const fits = (r.has ?? []).every((h) => {
      const m = new RegExp(`^${h.value}$`).exec(url.searchParams.get(h.key) ?? "");
      return m && Object.assign(found, m.groups);
    });
    if (fits) return r.destination.replace(/:(\w+)/g, (_, k) => found[k]);
  }
  return url.pathname;
}

describe("the rewrites", () => {
  it("send each query to one page, whatever the order", () => {
    expect(goes("/")).toBe("/home/latest");
    expect(goes("/forum")).toBe("/forum/90/all");
    expect(goes("/forum?window=30&tag=maritime")).toBe("/forum/30/maritime");
    expect(goes("/forum?tag=maritime&window=30")).toBe("/forum/30/maritime");
    expect(goes("/forum/leaderboards?tab=rising&tag=uas&sort=delta&page=3")).toBe("/forum/leaderboards/rising/90/uas");
    expect(goes("/forum/leaderboards?tab=topics&tag=uas&window=365")).toBe("/forum/leaderboards/topics/365/all");
    expect(goes("/graph?window=recent&focus=org:1")).toBe("/graph/90d");
  });

  it("send what they do not know to the default page", () => {
    expect(goes("/forum?utm_source=x&window=31&tag=uasx")).toBe("/forum/90/all");
    expect(goes("/forum?window=abc&tag=uas")).toBe("/forum/90/uas");
    expect(goes("/forum/leaderboards?tab=nope")).toBe("/forum/leaderboards/recipients/90/all");
    expect(goes("/graph?window=2y")).toBe("/graph/auto");
  });

  it("know every window, tab and category the pages do", () => {
    for (const w of WINDOWS) expect(goes(`/forum?window=${w}`)).toBe(`/forum/${w}/all`);
    for (const t of TAGS) expect(goes(`/forum?tag=${t}`)).toBe(`/forum/90/${t}`);
    for (const t of TABS) expect(goes(`/forum/leaderboards?tab=${t.key}`)).toBe(`/forum/leaderboards/${t.key}/90/all`);
    for (const k of WINDOW_KEYS) expect(goes(`/graph?window=${k}`)).toBe(`/graph/${k}`);
  });
});

describe("how long a page is kept", () => {
  const left = (refreshed: string, now: string) => secondsToNextLoad(refreshed, Date.parse(now)) / 3600;

  it("is until the next nightly load is in", () => {
    expect(left("2026-12-24T09:20:00Z", "2026-12-24T11:00:00Z")).toBe(23);
    // a load done by hand before the nightly one, and one that started late
    expect(left("2026-12-24T03:00:00Z", "2026-12-24T04:00:00Z")).toBe(6);
    expect(left("2026-12-24T12:30:00Z", "2026-12-24T13:00:00Z")).toBe(21);
  });

  it("is short while a load is late, and longer the later it gets", () => {
    expect(left("2026-12-23T09:20:00Z", "2026-12-24T10:05:00Z")).toBe(1);
    expect(left("2026-12-23T09:20:00Z", "2026-12-24T13:00:00Z")).toBe(3);
    expect(left("2026-12-20T09:20:00Z", "2026-12-24T13:00:00Z")).toBe(12);
  });
});
