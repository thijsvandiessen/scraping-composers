import type { ZodType } from "zod";

import {
  ComposerDetailSchema,
  ComposerPageSchema,
  ComposerWorksPageSchema,
  ConnectionsSchema,
  EntityPageSchema,
  LineagePathSchema,
  LineageSchema,
  type ComposerDetail,
  type ComposerPage,
  type ComposerWorksPage,
  type Connections,
  type EntitySummary,
  type Lineage,
  type LineagePath,
} from "./schemas";

export const PAGE_SIZE = 25;

export type ComposerSort = "label" | "concerts" | "recordings";
export type ConnectionRank = "affinity" | "weight";

/** Graph defaults. Kept here rather than in the page so the API and the
 * drawing agree on how many nodes a picture is allowed to carry. */
export const GRAPH_LIMIT = 24;
export type WorkSort = "label" | "mentions" | "concerts" | "recordings";

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status?: number,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

// Read per request, not at module load: the standalone node server should pick
// up the environment it was started with, and tests can override it.
function apiBaseUrl(): string {
  return (process.env.GOLD_API_URL ?? "http://127.0.0.1:8000").replace(/\/+$/, "");
}

// These pages are server-rendered per request, so a hanging fetch holds the
// SSR request open rather than degrading in the browser — without a timeout it
// would sit there until node's 300s headers timeout. Matches the dashboard's
// own 10s budget for the same APIs.
const TIMEOUT_MS = 10_000;

async function apiFetch<T>(path: string, schema: ZodType<T>): Promise<T> {
  const url = `${apiBaseUrl()}${path}`;
  let response: Response;
  try {
    response = await fetch(url, { signal: AbortSignal.timeout(TIMEOUT_MS) });
  } catch (cause) {
    const timedOut = cause instanceof DOMException && cause.name === "TimeoutError";
    throw new ApiError(
      timedOut
        ? `The composer API at ${apiBaseUrl()} did not respond within ${TIMEOUT_MS / 1000}s.`
        : `Could not reach the composer API at ${apiBaseUrl()}. Is the gold API running? (${String(cause)})`,
    );
  }
  if (!response.ok) {
    let detail = "";
    try {
      const body: unknown = await response.json();
      if (body && typeof body === "object" && "detail" in body) {
        detail = ` — ${JSON.stringify(body.detail)}`;
      }
    } catch {
      // non-JSON error body; the status alone will have to do
    }
    throw new ApiError(`GET ${url} failed with ${response.status}${detail}`, response.status);
  }
  // parse() fails loudly on malformed responses instead of rendering garbage.
  return schema.parse(await response.json());
}

/** What was asked for, or null when the id is unknown (404) or not a UUID (422). */
async function orNull<T>(answer: Promise<T>): Promise<T | null> {
  try {
    return await answer;
  } catch (err) {
    if (err instanceof ApiError && (err.status === 404 || err.status === 422)) return null;
    throw err;
  }
}

export function listComposers(
  opts: { q?: string; page?: number; sort?: ComposerSort } = {},
): Promise<ComposerPage> {
  const params = new URLSearchParams();
  if (opts.q) params.set("q", opts.q);
  params.set("page", String(opts.page ?? 1));
  params.set("limit", String(PAGE_SIZE));
  if (opts.sort) params.set("sort", opts.sort);
  return apiFetch(`/v1/composers?${params.toString()}`, ComposerPageSchema);
}

/** Fetch one composer; null when the id is unknown (404) or not a UUID (422). */
export function getComposer(id: string): Promise<ComposerDetail | null> {
  return orNull(apiFetch(`/v1/composers/${encodeURIComponent(id)}`, ComposerDetailSchema));
}

export function listComposerWorks(
  composerId: string,
  opts: { page?: number; sort?: WorkSort; fromYear?: number; toYear?: number } = {},
): Promise<ComposerWorksPage> {
  const params = new URLSearchParams();
  params.set("page", String(opts.page ?? 1));
  params.set("limit", String(PAGE_SIZE));
  if (opts.sort) params.set("sort", opts.sort);
  if (opts.fromYear) params.set("from_year", String(opts.fromYear));
  if (opts.toYear) params.set("to_year", String(opts.toYear));
  return apiFetch(
    `/v1/composers/${encodeURIComponent(composerId)}/works?${params.toString()}`,
    ComposerWorksPageSchema,
  );
}

/**
 * One entity's neighbourhood, already budgeted by the API.
 *
 * The caps travel with the request because they are a property of the
 * *drawing*, not of the data: the endpoint will happily return a hundred
 * edges, and a hundred edges is not a picture anyone can read.
 */
export function getConnections(
  entityId: string,
  opts: { limit?: number; perRelation?: number; minWeight?: number; rank?: ConnectionRank } = {},
): Promise<Connections | null> {
  const params = new URLSearchParams();
  params.set("limit", String(opts.limit ?? GRAPH_LIMIT));
  // Left unset, the API reserves each relation a share and fills the rest of
  // `limit` by rank, so a larger graph actually gets larger.
  if (opts.perRelation) params.set("per_relation", String(opts.perRelation));
  if (opts.minWeight && opts.minWeight > 1) params.set("min_weight", String(opts.minWeight));
  if (opts.rank) params.set("rank", opts.rank);
  return orNull(
    apiFetch(
      `/v1/entities/${encodeURIComponent(entityId)}/connections?${params.toString()}`,
      ConnectionsSchema,
    ),
  );
}

/** The person's teachers and pupils, by generation; null for an unknown person. */
export function getLineage(personId: string): Promise<Lineage | null> {
  return orNull(apiFetch(`/v1/people/${encodeURIComponent(personId)}/lineage`, LineageSchema));
}

/** The shortest chain of lessons between two people, with nobody on it when
 * there is none; null when either is unknown. */
export function getLineagePath(from: string, to: string): Promise<LineagePath | null> {
  const params = new URLSearchParams({ from, to });
  return orNull(apiFetch(`/v1/lineage/path?${params.toString()}`, LineagePathSchema));
}

/** People whose name holds `q`, an exact match first. */
export async function findPeople(q: string): Promise<EntitySummary[]> {
  const params = new URLSearchParams({ q, kind: "person", limit: String(PAGE_SIZE) });
  return (await apiFetch(`/v1/entities?${params.toString()}`, EntityPageSchema)).items;
}
