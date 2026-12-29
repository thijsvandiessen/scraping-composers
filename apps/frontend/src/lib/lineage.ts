// What the lineage page shows: teachers and pupils by generation, and the chain
// of lessons between two people.

import type { Lineage, LineagePath, TeachingLink } from "./schemas";

export interface LineageQuery {
  /** A name typed to look someone up by. */
  q: string;
  /** The person to find the way to. */
  to: string | null;
}

export interface Lesson {
  /** The person at the other end, one generation or more closer to the middle. */
  label: string;
  detail: string;
  statements: TeachingLink["statements"];
}

export interface Relative {
  id: string;
  label: string;
  lessons: Lesson[];
}

export interface Generation {
  side: -1 | 1;
  heading: string;
  people: Relative[];
}

export interface PathStep {
  id: string;
  label: string;
  /** How this person relates to the one before; empty for the first. */
  relation: string;
  detail: string;
  statements: TeachingLink["statements"];
}

export function parseLineageQuery(url: URL): LineageQuery {
  return {
    q: (url.searchParams.get("q") ?? "").trim(),
    to: url.searchParams.get("to") || null,
  };
}

function years(start?: string | null, end?: string | null): string {
  if (start && end) return start === end ? start : `${start}–${end}`;
  if (start) return `from ${start}`;
  return end ? `until ${end}` : "";
}

/** What was taught and when, e.g. "piano, 1792–1794"; each distinct answer once. */
export function lessonDetail(statements: TeachingLink["statements"]): string {
  const said = statements.map((s) =>
    [s.kind === "study" ? null : s.kind, s.subject, years(s.start, s.end)]
      .filter(Boolean)
      .join(", "),
  );
  return [...new Set(said)].filter(Boolean).join("; ");
}

function heading(generation: number): string {
  const [one, whose] = generation < 0 ? ["Teachers", "their teachers"] : ["Pupils", "their pupils"];
  const steps = Math.abs(generation);
  if (steps === 1) return one;
  return steps === 2 ? whose[0].toUpperCase() + whose.slice(1) : `${steps} generations away`;
}

/** The people by generation, nearest first: teachers for a negative `side`, pupils otherwise. */
export function generations(lineage: Lineage, side: -1 | 1): Generation[] {
  const byId = new Map(lineage.people.map((p) => [p.id, p]));
  const found = new Map<number, Relative[]>();
  for (const person of lineage.people) {
    if (Math.sign(person.generation) !== side) continue;
    const lessons: Lesson[] = [];
    for (const link of lineage.links) {
      const [own, other] =
        side < 0 ? [link.teacher_id, link.pupil_id] : [link.pupil_id, link.teacher_id];
      const closer = byId.get(other);
      if (own !== person.id || !closer) continue;
      // someone further out, or on the other side, is told about in their own entry
      if (Math.sign(closer.generation) === -side) continue;
      if (Math.abs(closer.generation) >= Math.abs(person.generation)) continue;
      lessons.push({
        label: closer.label,
        detail: lessonDetail(link.statements),
        statements: link.statements,
      });
    }
    const people = found.get(person.generation) ?? [];
    people.push({ id: person.id, label: person.label, lessons });
    found.set(person.generation, people);
  }
  return [...found.entries()]
    .sort(([a], [b]) => Math.abs(a) - Math.abs(b))
    .map(([generation, people]) => ({ side, heading: heading(generation), people }));
}

/** The chain as a list of people, each with their relation to the one before. */
export function pathSteps(path: LineagePath): PathStep[] {
  return path.people.map((person, i) => {
    const before = path.people[i - 1];
    // two people who taught each other have a link each way; the first tells enough
    const link =
      before &&
      path.links.find(
        (l) =>
          (l.teacher_id === person.id && l.pupil_id === before.id) ||
          (l.teacher_id === before.id && l.pupil_id === person.id),
      );
    if (!link) return { ...person, relation: "", detail: "", statements: [] };
    return {
      ...person,
      relation: link.teacher_id === person.id ? "studied with" : "taught",
      detail: lessonDetail(link.statements),
      statements: link.statements,
    };
  });
}
