import type { Announced } from "./api";
import { day, moneyRound, plural } from "./format";

// How an announced contract is worded. The value says what kind of figure it
// is every time it is shown, because none of these is money paid.

/** "up to $1.8B", "+$54M change", "$43M", "Not stated". */
export function valueText(a: Pick<Announced, "value" | "value_type">): string {
  if (a.value == null) return "Not stated";
  const v = moneyRound(a.value);
  switch (a.value_type) {
    case "ceiling":
      return `up to ${v}`;
    case "modification":
      return `+${v} change`;
    case "option":
      return `${v} option`;
    case "obligated":
      return `${v} obligated`;
    default:
      return v;
  }
}

/** "shared by 58 companies", or null for a contract with one winner. */
export function sharedText(a: Pick<Announced, "shared" | "companies">): string | null {
  return a.shared ? `shared by ${plural(a.companies.length, "company", "companies")}` : null;
}

/** The company a row is led by: the first we have a page for, else the first named. */
export function lead(a: Pick<Announced, "companies">): Announced["companies"][number] {
  return a.companies.find((c) => c.org_id != null) ?? a.companies[0];
}

/** The Forum panel's one sentence, read off the newest row:
 *  "The newest: CX2, up to $100M (Army), announced Dec 23, 2026." */
export function newest(items: Announced[]): string {
  const [a] = items;
  const others = a.companies.length - 1;
  const who = `${lead(a).display_name}${others > 0 ? ` and ${plural(others, "other")}` : ""}`;
  const value = a.value == null ? "a contract with no value stated" : valueText(a);
  return `The newest: ${who}, ${value} (${a.agency_display_name}), announced ${day(a.announced_on)}.`;
}
