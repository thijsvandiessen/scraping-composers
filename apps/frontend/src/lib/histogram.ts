// Geometry of the concerts-per-decade histograms.

import type { ComposerWorksPage } from "./schemas";

export type Decade = ComposerWorksPage["decades"][number];

export interface Bar {
  /** The decade's first year. */
  start: number;
  count: number;
  /** Percent of the tallest bar; a decade with any concert stays visible. */
  height: number;
}

const MIN_HEIGHT = 4;

/**
 * One bar per decade from the first to the last of `axis`, gaps included, so
 * that two histograms over one axis can be compared by position.
 */
export function decadeBars(decades: Decade[], axis: Decade[] = decades): Bar[] {
  if (axis.length === 0) return [];
  const counts = new Map(decades.map((d) => [d.start, d.concert_count]));
  const starts = axis.map((d) => d.start);
  const first = Math.min(...starts);
  const last = Math.max(...starts);
  const max = Math.max(1, ...counts.values());
  const bars: Bar[] = [];
  for (let start = first; start <= last; start += 10) {
    const count = counts.get(start) ?? 0;
    const height = count === 0 ? 0 : Math.max(MIN_HEIGHT, Math.round((count / max) * 100));
    bars.push({ start, count, height });
  }
  return bars;
}

/** e.g. "1980s: 1 concert". */
export function barTitle({ start, count }: Pick<Bar, "start" | "count">): string {
  return `${start}s: ${count} concert${count === 1 ? "" : "s"}`;
}

/** Whether a decade overlaps the chosen years; every decade does when none are chosen. */
export function inPeriod(start: number, fromYear?: number, toYear?: number): boolean {
  return start + 9 >= (fromYear ?? -Infinity) && start <= (toYear ?? Infinity);
}
