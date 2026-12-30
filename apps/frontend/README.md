# composer-frontend

Public-facing Astro app over the **gold consumer API**: a searchable, paginated
composer list and a detail page where every fact is shown with the source it
came from. Wikidata-backed facts display the QID and link to the exact item
page (e.g. <https://www.wikidata.org/wiki/Q255>), so readers can verify each
piece of information where it was found. A composer's works are listed most
performed first, each with its concert and album counts, its details and other
titles, and every source that has it; a decade or a range of years narrows the
list to what was performed or released then. A histogram shows the concerts per
decade, for the composer and for each work. A lineage page lists a person's
teachers and pupils by generation, and finds the shortest line of lessons to
another person.

## Running

The app needs the gold consumer API (see [`consumer-api`](../consumer-api/README.md)):

```sh
uv run uvicorn composer_api:gold_app --port 8000
```

Then:

Dependencies are managed with pnpm (pinned in the root `mise.toml`); its
settings, such as the dependency overrides, live in `pnpm-workspace.yaml`.

```sh
pnpm install
pnpm run dev          # http://localhost:4321
pnpm run check        # astro check (TypeScript)
pnpm run build        # production build to dist/
pnpm start            # serve the production build (standalone node server)
pnpm run gen          # regenerate the API schemas from OpenAPI (see below)
```

## API types

The response schemas in `src/lib/generated/zod.gen.ts` are **generated** from the
consumer API's OpenAPI document — do not edit them by hand. `src/lib/schemas.ts`
re-exports them under stable names and `src/lib/api.ts` `parse()`s every response.
Both `openapi.json` and the generated code are committed, so `check`/`build`/CI
need neither the codegen nor a running API.

Regenerate after changing the API's Pydantic response models
(`apps/consumer-api/src/composer_api/schemas.py`):

```sh
pnpm run gen          # dump openapi.json from the app, then regenerate schemas
# individually:
pnpm run gen:openapi  # uv run python scripts/dump_openapi.py > openapi.json
pnpm run gen:api      # openapi-ts: openapi.json -> src/lib/generated/
```

`gen:openapi` reads the schema straight from the FastAPI app (no server or
`gold.db` needed). To pull it from a running server instead:

```sh
pnpm exec openapi-ts -i http://localhost:8000/openapi.json -o src/lib/generated
```

## Configuration

| Variable       | Default                 | Meaning                           |
| -------------- | ----------------------- | --------------------------------- |
| `GOLD_API_URL` | `http://localhost:8000` | Base URL of the gold consumer API |

## Design notes

- **Server-rendered on purpose** (`output: "server"`, node adapter): `gold.db`
  is atomically swapped by `composer-ingest promote` at arbitrary times and the
  API reads it per request, so pages are rendered per request too. All API
  calls happen in the Astro server process — the browser never talks to
  FastAPI, which is why the consumer API needs **no CORS** configuration. If
  client-side fetching is ever introduced, add `CORSMiddleware` to
  `create_app` in `apps/consumer-api/src/composer_api/main.py` first.
- **Responses are validated with zod** (`src/lib/schemas.ts`): the schemas are
  generated from the API's OpenAPI document (see [API types](#api-types)) and
  `parse()` every response — malformed data fails loudly instead of rendering
  garbage. Unknown fields are stripped rather than rejected, so additive API
  changes don't break the frontend (re-run `pnpm run gen` to pick them up).
- Search, sort, and pagination are plain GET forms and links, so they work
  without JavaScript. The only script is a progressive enhancement in the
  layout: on any paginated page (the composer list, a composer's works) ← / →
  follow the previous/next page links (ignored while typing in a form field or
  with a modifier key held).

## Tests

```sh
pnpm test             # vitest, src/**/*.test.ts
```

Unit tests for the pure modules in `src/lib`; no network (the API client tests
stub `fetch`).

| File                 | Covers                                                                                                                                                                                                          |
| -------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `api.test.ts`        | the API client: `GOLD_API_URL` handling, response parsing and rejection of malformed bodies, null on 404/422, `ApiError` on server, network and timeout errors, query params for works, connections and lineage |
| `composers.test.ts`  | the composer list query: parsing `q`/`sort`/`page` with fallbacks, building list URLs that round-trip, activity count labels                                                                                    |
| `graph.test.ts`      | the connections graph: relation ordering, radial layout (rank distance, weight scaling, label anchoring, viewBox fit), relation and weight labels                                                               |
| `histogram.test.ts`  | the concerts-per-decade histograms: gap filling, scaling, a work on its composer's axis, bar titles, and which decades a period covers                                                                          |
| `lineage.test.ts`    | the lineage page: teachers and pupils by generation, each with whom they taught or studied with, what the sources say about the lessons, and the chain between two people                                       |
| `predicates.test.ts` | predicate labels for claims, and the metric and hidden predicate sets                                                                                                                                           |
| `works.test.ts`      | the works list on a composer's page: parsing `sort`/`page` (most performed first by default), a period of years and its label, building URLs that round-trip, a work's detail line, and per-source counts       |

## Checks

CI's frontend job runs `pnpm run lint`, `pnpm run format:check`, `pnpm test`,
`pnpm run check` (Astro's type check), `pnpm run build` and
`pnpm audit --audit-level high` (`mise run frontend` runs the same).
