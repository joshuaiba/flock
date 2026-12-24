import { describe, expect, it, vi } from "vitest";
import { lead, newest, sharedText, valueText } from "@/lib/announced";
import type { Announced } from "@/lib/api";

const keep = vi.fn();
vi.mock("next/cache", () => ({
  unstable_cache: (fn: () => unknown, _: unknown, o: { revalidate: number }) => {
    keep(o.revalidate);
    return fn;
  },
}));
const { serverTry } = await import("@/lib/server");

const co = (name: string, org_id: number | null = null) => ({ name, display_name: name, org_id });
const item = (x: Partial<Announced>) =>
  ({
    announced_on: "2026-12-23",
    value: 100e6,
    value_type: "ceiling",
    agency_display_name: "Army",
    shared: false,
    companies: [co("CX2")],
    ...x,
  }) as Announced;

describe("an announced value", () => {
  it("always says what kind of figure it is", () => {
    const text = (value_type: Announced["value_type"], value: number | null) => valueText({ value_type, value });
    expect(text("ceiling", 1.8e9)).toBe("up to $1.8B");
    expect(text("modification", 54_433_435)).toBe("+$54M change");
    expect(text("option", 5e6)).toBe("$5M option");
    expect(text("obligated", 1e6)).toBe("$1M obligated");
    expect(text("contract_value", 43e6)).toBe("$43M");
    expect(text("unstated", null)).toBe("Not stated");
  });

  it("is shared when several companies won it", () => {
    const companies = Array.from({ length: 58 }, (_, i) => co(`C${i}`, i === 7 ? 70 : null));
    expect(sharedText({ shared: true, companies })).toBe("shared by 58 companies");
    expect(sharedText({ shared: false, companies: [co("CX2")] })).toBeNull();
    expect(lead({ companies }).org_id).toBe(70);
    expect(newest([item({ shared: true, companies })])).toContain("C7 and 57 others, up to $100M");
  });

  it("reads as a sentence", () => {
    expect(newest([item({})])).toBe(
      "The newest: CX2, up to $100M (Army), announced Dec\u00a023, 2026.",
    );
    expect(newest([item({ value: null, value_type: "unstated" })])).toContain("no value stated");
  });
});

describe("a panel the page can do without", () => {
  const answer = (path: string) =>
    path.includes("definitions")
      ? Response.json({ refreshed_at: "2026-12-24T09:20:00Z" })
      : path.includes("good")
        ? Response.json([1])
        : path.includes("gone")
          ? new Response("", { status: 404 })
          : new Response("", { status: 500 });
  vi.stubGlobal("fetch", async (url: URL) => answer(url.pathname));

  it("leaves the page alone when it has its answer", async () => {
    expect(await serverTry("good")).toEqual([1]);
    expect(keep).not.toHaveBeenCalled();
  });

  it("is left out when it fails, and the page is kept only briefly", async () => {
    for (const path of ["down", "gone"]) {
      keep.mockClear();
      expect(await serverTry(path)).toBeNull();
      expect(keep).toHaveBeenCalledWith(900);
    }
  });
});
