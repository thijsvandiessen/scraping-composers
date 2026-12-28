// URL state and display helpers for the works list on a composer's page.

import type { WorkSort } from "./api";
import { activityCounts } from "./composers";
import type { ComposerWork } from "./schemas";

/** The orders the page offers, the default first. */
export const WORK_SORTS = [
  { value: "concerts", label: "Most performed" },
  { value: "recordings", label: "Most recorded" },
  { value: "label", label: "By title" },
] as const satisfies readonly { value: WorkSort; label: string }[];

export type WorkListSort = (typeof WORK_SORTS)[number]["value"];

export interface WorkListQuery {
  sort: WorkListSort;
  page: number;
  /** The first and last year to count, inclusive; an open end is undefined. */
  fromYear?: number;
  toYear?: number;
}

function parseYear(raw: string | null): number | undefined {
  return raw && /^[12]\d{3}$/.test(raw.trim()) ? Number(raw) : undefined;
}

/** Read the list query from the URL, falling back to defaults for bad input. */
export function parseWorkListQuery(url: URL): WorkListQuery {
  const rawSort = url.searchParams.get("sort");
  const sort = WORK_SORTS.find((s) => s.value === rawSort)?.value ?? "concerts";
  const rawPage = Number(url.searchParams.get("page") ?? "1");
  const page = Number.isInteger(rawPage) && rawPage >= 1 ? rawPage : 1;
  const fromYear = parseYear(url.searchParams.get("from"));
  const toYear = parseYear(url.searchParams.get("to"));
  // typed the wrong way round: read them as meant
  if (fromYear && toYear && fromYear > toYear) {
    return { sort, page, fromYear: toYear, toYear: fromYear };
  }
  return { sort, page, fromYear, toYear };
}

/** Link to a page of a composer's works, keeping the order and period; defaults are omitted. */
export function workListUrl(
  composerId: string,
  { sort, page, fromYear, toYear }: WorkListQuery,
): string {
  const params = new URLSearchParams();
  if (sort !== "concerts") params.set("sort", sort);
  if (fromYear) params.set("from", String(fromYear));
  if (toYear) params.set("to", String(toYear));
  if (page > 1) params.set("page", String(page));
  const query = params.toString();
  return query ? `/composers/${composerId}?${query}` : `/composers/${composerId}`;
}

/** e.g. "1980–1989", "1980", "since 1980", "until 1989"; empty for all years. */
export function periodLabel({
  fromYear,
  toYear,
}: Pick<WorkListQuery, "fromYear" | "toYear">): string {
  if (fromYear && toYear) return fromYear === toYear ? `${fromYear}` : `${fromYear}–${toYear}`;
  if (fromYear) return `since ${fromYear}`;
  return toYear ? `until ${toYear}` : "";
}

/** What the sources state about a work, in reading order; unknown parts are left out. */
export function workDetails(
  work: Pick<
    ComposerWork,
    | "work_type"
    | "opus_number"
    | "catalogue"
    | "musical_key"
    | "number"
    | "premiere_date"
    | "premiere_place"
    | "last_performed"
  >,
): string[] {
  const premiere = [work.premiere_date, work.premiere_place].filter(Boolean).join(", ");
  return [
    work.work_type,
    work.opus_number && `Op. ${work.opus_number}`,
    work.catalogue,
    work.musical_key && `in ${work.musical_key}`,
    work.number !== null && `No. ${work.number}`,
    premiere && `premiered ${premiere}`,
    work.last_performed && `last performed ${work.last_performed}`,
  ].filter((part): part is string => Boolean(part));
}

/** What one source counts, e.g. "812 concerts"; empty for a plain catalogue entry. */
export function sourceCounts(
  source: Pick<ComposerWork["sources"][number], "concert_count" | "recording_count">,
): string {
  return activityCounts(source.concert_count, source.recording_count);
}
