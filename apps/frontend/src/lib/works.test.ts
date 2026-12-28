import { describe, expect, it } from "vitest";

import { parseWorkListQuery, periodLabel, sourceCounts, workDetails, workListUrl } from "./works";

const COMPOSER = "http://localhost/composers/abc";

describe("parseWorkListQuery", () => {
  it("puts the most performed works first by default", () => {
    expect(parseWorkListQuery(new URL(COMPOSER))).toEqual({ sort: "concerts", page: 1 });
  });

  it("reads a sort and a page", () => {
    const url = new URL(`${COMPOSER}?sort=recordings&page=3`);
    expect(parseWorkListQuery(url)).toEqual({ sort: "recordings", page: 3 });
  });

  it("falls back to the defaults for bad input", () => {
    for (const bad of ["sort=popular", "sort=", "page=0", "page=1.5", "page=abc"]) {
      expect(parseWorkListQuery(new URL(`${COMPOSER}?${bad}`)), bad).toEqual({
        sort: "concerts",
        page: 1,
      });
    }
  });
});

describe("a period", () => {
  it("is read from the URL and survives in links", () => {
    const query = parseWorkListQuery(new URL(`${COMPOSER}?from=1980&to=1989`));
    expect(query).toMatchObject({ fromYear: 1980, toYear: 1989 });
    expect(workListUrl("abc", { ...query, page: 2 })).toBe(
      "/composers/abc?from=1980&to=1989&page=2",
    );
  });

  it("may be open at one end, and is turned round when typed backwards", () => {
    expect(parseWorkListQuery(new URL(`${COMPOSER}?from=1980&to=`)).toYear).toBeUndefined();
    expect(parseWorkListQuery(new URL(`${COMPOSER}?from=1989&to=1980`))).toMatchObject({
      fromYear: 1980,
      toYear: 1989,
    });
  });

  it("ignores what is not a year", () => {
    for (const bad of ["80", "19801", "abc", "0999"]) {
      expect(parseWorkListQuery(new URL(`${COMPOSER}?from=${bad}`)).fromYear, bad).toBeUndefined();
    }
  });

  it("has a label", () => {
    expect(periodLabel({ fromYear: 1980, toYear: 1989 })).toBe("1980–1989");
    expect(periodLabel({ fromYear: 1980, toYear: 1980 })).toBe("1980");
    expect(periodLabel({ fromYear: 1980 })).toBe("since 1980");
    expect(periodLabel({ toYear: 1989 })).toBe("until 1989");
    expect(periodLabel({})).toBe("");
  });
});

describe("workListUrl", () => {
  it("omits defaults", () => {
    expect(workListUrl("abc", { sort: "concerts", page: 1 })).toBe("/composers/abc");
  });

  it("round-trips through parseWorkListQuery", () => {
    const query = { sort: "label", page: 2 } as const;
    const url = workListUrl("abc", query);
    expect(url).toBe("/composers/abc?sort=label&page=2");
    expect(parseWorkListQuery(new URL(url, COMPOSER))).toEqual(query);
  });
});

describe("workDetails", () => {
  const bare = {
    work_type: null,
    opus_number: null,
    catalogue: null,
    musical_key: null,
    number: null,
    premiere_date: null,
    premiere_place: null,
    last_performed: null,
  };

  it("lists what is known, in order", () => {
    expect(
      workDetails({
        ...bare,
        work_type: "symphony",
        opus_number: "95",
        musical_key: "e minor",
        number: 9,
        premiere_date: "1893-12-16",
        premiere_place: "Carnegie Hall",
        last_performed: "2024-05-01",
      }),
    ).toEqual([
      "symphony",
      "Op. 95",
      "in e minor",
      "No. 9",
      "premiered 1893-12-16, Carnegie Hall",
      "last performed 2024-05-01",
    ]);
  });

  it("is empty when nothing is known, and copes with a premiere without a place", () => {
    expect(workDetails(bare)).toEqual([]);
    expect(workDetails({ ...bare, premiere_date: "1893" })).toEqual(["premiered 1893"]);
  });
});

describe("sourceCounts", () => {
  it("counts concerts and albums, and is empty for a catalogue entry", () => {
    expect(sourceCounts({ concert_count: 812, recording_count: 0 })).toBe("812 concerts");
    expect(sourceCounts({ concert_count: 0, recording_count: 0 })).toBe("");
  });
});
