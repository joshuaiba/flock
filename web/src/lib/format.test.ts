import { describe, expect, it } from "vitest";
import { dollars, money, moneyRound } from "./format";

describe("negative dollars", () => {
  // A window can be negative: more was taken back in it than obligated.
  it("puts the sign before the dollar sign", () => {
    expect([money(-1.24e6), moneyRound(-1.24e6), dollars(-1234567)]).toEqual(["−$1.2M", "−$1.2M", "−$1,234,567"]);
    expect([money(1.24e6), moneyRound(212e6), dollars(0)]).toEqual(["$1.2M", "$212M", "$0"]);
  });
});
