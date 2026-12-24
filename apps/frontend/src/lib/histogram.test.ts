import { describe, expect, it } from "vitest";

import { barTitle, decadeBars, inPeriod } from "./histogram";

const decades = [
  { start: 1950, concert_count: 200 },
  { start: 1980, concert_count: 1 },
];

describe("decadeBars", () => {
  it("fills the gaps, scales to the tallest and keeps a tiny count visible", () => {
    expect(decadeBars(decades)).toEqual([
      { start: 1950, count: 200, height: 100 },
      { start: 1960, count: 0, height: 0 },
      { start: 1970, count: 0, height: 0 },
      { start: 1980, count: 1, height: 4 },
    ]);
  });

  it("draws one work on its composer's axis, scaled to the work itself", () => {
    const bars = decadeBars([{ start: 1980, concert_count: 1 }], decades);
    expect(bars.map((b) => b.start)).toEqual([1950, 1960, 1970, 1980]);
    expect(bars.map((b) => b.height)).toEqual([0, 0, 0, 100]);
  });

  it("is empty without decades", () => {
    expect(decadeBars([])).toEqual([]);
  });
});

describe("barTitle", () => {
  it("counts concerts", () => {
    expect(barTitle({ start: 1980, count: 1 })).toBe("1980s: 1 concert");
    expect(barTitle({ start: 1950, count: 200 })).toBe("1950s: 200 concerts");
  });
});

describe("inPeriod", () => {
  it("matches decades that overlap the years, and all without years", () => {
    expect(inPeriod(1980, 1985, 1999)).toBe(true);
    expect(inPeriod(1970, 1985, 1999)).toBe(false);
    expect(inPeriod(2000, undefined, 1999)).toBe(false);
    expect(inPeriod(2000)).toBe(true);
  });
});
