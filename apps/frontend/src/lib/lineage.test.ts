import { describe, expect, it } from "vitest";

import { generations, lessonDetail, parseLineageQuery, pathSteps } from "./lineage";
import type { Lineage, TeachingLink } from "./schemas";

function statement(
  overrides: Partial<TeachingLink["statements"][number]> = {},
): TeachingLink["statements"][number] {
  return { source: "wikidata", source_url: null, ...overrides };
}

function link(teacher: string, pupil: string, ...statements: TeachingLink["statements"]) {
  return {
    teacher_id: teacher,
    pupil_id: pupil,
    statements: statements.length > 0 ? statements : [statement()],
  };
}

const people = [
  { id: "czerny", label: "Carl Czerny", generation: 0 },
  { id: "beethoven", label: "Ludwig van Beethoven", generation: -1 },
  { id: "salieri", label: "Antonio Salieri", generation: -2 },
  { id: "liszt", label: "Franz Liszt", generation: 1 },
];

const lineage: Lineage = {
  person_id: "czerny",
  label: "Carl Czerny",
  people,
  links: [
    link("beethoven", "czerny", statement({ subject: "piano", start: "1801", end: "1803" })),
    link("salieri", "beethoven"),
    link("czerny", "liszt"),
    link("salieri", "liszt"),
  ],
  truncated: false,
};

describe("generations", () => {
  it("lists teachers nearest first, each with who they taught", () => {
    const found = generations(lineage, -1);
    expect(found.map((g) => g.heading)).toEqual(["Teachers", "Their teachers"]);
    expect(found[0].people[0].lessons).toMatchObject([
      { label: "Carl Czerny", detail: "piano, 1801–1803" },
    ]);
    // Salieri also taught Liszt, who is on the pupils' side
    expect(found[1].people[0].lessons.map((l) => l.label)).toEqual(["Ludwig van Beethoven"]);
  });

  it("lists pupils with who they studied with", () => {
    const [pupils, ...rest] = generations(lineage, 1);
    expect(rest).toEqual([]);
    expect(pupils.heading).toBe("Pupils");
    expect(pupils.people[0].lessons.map((l) => l.label)).toEqual(["Carl Czerny"]);
  });

  it("counts the generations past the second", () => {
    const far = { ...lineage, people: [...people, { id: "x", label: "X", generation: -3 }] };
    expect(generations(far, -1)[2].heading).toBe("3 generations away");
  });
});

describe("lessonDetail", () => {
  it("says each distinct thing once and leaves out what no source states", () => {
    expect(lessonDetail([statement()])).toBe("");
    expect(
      lessonDetail([
        statement({ subject: "piano" }),
        statement({ subject: "piano", source: "classicapedia" }),
        statement({ kind: "masterclass", end: "1935" }),
        statement({ start: "1950", end: "1950" }),
        statement({ kind: "study", start: "1899" }),
      ]),
    ).toBe("piano; masterclass, until 1935; 1950; from 1899");
  });
});

describe("pathSteps", () => {
  it("relates each person to the one before", () => {
    const steps = pathSteps({
      people: [people[0], people[1], people[2]].map(({ id, label }) => ({ id, label })),
      links: [link("beethoven", "czerny"), link("salieri", "beethoven")],
    });
    expect(steps.map((s) => [s.relation, s.label])).toEqual([
      ["", "Carl Czerny"],
      ["studied with", "Ludwig van Beethoven"],
      ["studied with", "Antonio Salieri"],
    ]);
    const down = pathSteps({
      people: [people[0], people[3]].map(({ id, label }) => ({ id, label })),
      links: [link("czerny", "liszt")],
    });
    expect(down[1].relation).toBe("taught");
  });

  it("is empty when there is no way", () => {
    expect(pathSteps({ people: [], links: [] })).toEqual([]);
  });
});

describe("parseLineageQuery", () => {
  it("reads the name to look up and the person to find", () => {
    const url = new URL("http://x/lineage/1?q=%20Liszt%20&to=2");
    expect(parseLineageQuery(url)).toEqual({ q: "Liszt", to: "2" });
    expect(parseLineageQuery(new URL("http://x/lineage/1?to="))).toEqual({ q: "", to: null });
  });
});
