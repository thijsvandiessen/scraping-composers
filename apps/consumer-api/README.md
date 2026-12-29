# consumer-api

Two read-only FastAPI apps with identical routes: gold is the product API,
silver serves the staging data for inspection.

```sh
uv run uvicorn composer_api:gold_app --port 8000     # curated (default)
uv run uvicorn composer_api:silver_app --port 8003   # staging
# open http://localhost:8000/docs
```

- `GET /v1/composers` / `/v1/soloists` / `/v1/conductors` (+ `/{id}`) — searchable, paginated
  people, listed by surname then given name (`sort_name`, "Bach, Johann Sebastian" before
  "Beethoven, Ludwig van" before "Brahms, Johannes"; a person with no split name, such as
  "Josquin", files under the label). Each person, here and in `/v1/entities`, carries `label` in
  natural order ("Cole Porter", whatever order the source printed) and its `given_name` and
  `surname` ("Cole", "Porter"), as ingest split them (see
  [composer-warehouse](../../packages/composer-warehouse/README.md#people-names)); both are `null`
  for other kinds and for a name with no safe split. `GET /v1/genres/{id}/people` lists by
  surname too. `?sort=concerts` orders by concert count (each item carries `concert_count`) and
  `?source=` filters by source; `?genre=<id>` keeps people tagged with that genre or movement
  or anything below it (see `/v1/genres`); `?instrument=` keeps people credited with an
  instrument or voice in any spelling ("oboe", "Hobo"), where an instrument others double on
  stands for its family ("oboe" finds English horn players, never baroque oboists; see
  `composer_schema.instruments`). Soloists and conductors are picked by profession claim; composers
  by having their works on at least three concerts and recordings combined, and their counts and
  sorts are of those performances rather than their own credits. The `composer` profession claim
  is too loose (Wikidata gives it to pop stars and conductors), and so is a work count:
  catalogue-only work lists credit self-publishers with hundreds of works nobody programmes. Such
  people stay in gold, they are just not listed as composers, and `/v1/composers/{id}` 404s for
  them as `/v1/soloists/{id}` does for a non-soloist. The counts are precomputed in
  `composer_programmes` by the derive passes and promote, so the list doesn't aggregate the
  concert and recording tables per request
- `GET /v1/genres?kind=genre|movement` — the top-level genres (or movements) as facets, each with
  the number of persons tagged with it or any genre below it. `GET /v1/genres/{id}` adds its
  Wikidata QID, direct parents and children; `GET /v1/genres/{id}/people` lists the persons.
  Everything rolls up the `subclass_of` hierarchy (a recursive CTE that stops on cycles), and a
  label-only genre linked to its QID one counts as that one
- `GET /v1/composers/{id}/works?sort=` — a composer's works, each with what all sources together
  hold on it: `concert_count`, `recording_count` and `last_performed`, up to three other titles it
  was listed under (`aliases`), its premiere, and `sources`, with each source's own counts and a link
  to its latest page. `proof` keeps the five latest concerts, releases or catalogue pages.
  `sort=concerts` puts the most performed first (ties by recordings, then mentions),
  `sort=recordings` the most recorded, `sort=mentions` the most listed; the default is by title.
  `from_year` and `to_year` (inclusive, either may be left out) keep the works performed or
  released in those years and count only those concerts and recordings; undated ones are in no
  period. `decades` lists the decades that have concerts of the composer's works, with their number, and each work has its own; both cover all
  years whatever the period.
  Concerts come mostly from orchestra archives, so piano and chamber works rank low by concerts and
  higher by recordings
- `GET /v1/people/{id}/concerts` / `/v1/people/{id}/recordings` — the concerts a person took part
  in and the recordings they are credited on
- `GET /v1/people/{id}/lineage?up=&down=&limit=` — who taught the person, and who taught them, for
  `up` generations, and their pupils for `down` (each person's `generation` is negative above and
  positive below). Each link lists every source that states the lesson, with the subject and years it
  gives; "A studied with B" and "B taught A" are one link. `GET /v1/lineage/path?from=&to=` is the
  shortest chain of lessons between two people, going up or down at each step, and empty when there
  is none within `max_depth`. Both walk gold's `student_of` and `teacher_of` claims, one query per
  generation, so neither needs Neo4j
- `GET /v1/concerts?q=&source=` / `GET /v1/concerts/{id}` — browse concerts (search by venue or
  participant); the detail carries all musicians (role, discipline, entity link) and the programme.
  Concert and recording ids are UUIDs derived from the source and its own key, so a link stays
  valid across promotes
- `GET /v1/recordings?q=&source=` / `GET /v1/recordings/{id}` — the same for recordings
- `GET /v1/ensembles?q=&source=&anchored=&type=&sort=` / `GET /v1/ensembles/{id}` — orchestras,
  choirs and other groups with their Wikidata id, type (`orchestra`, `choir`, `chamber_ensemble`,
  `opera_company`, `band`, `other`; Wikidata's where there is one, else read from the name) and home
  city, plus concert and recording counts. `anchored=false` lists the ones no Wikidata item accounts
  for, `sort=appearances` puts the most credited first; `type` matches the Wikidata type. In silver a
  spelling folded onto a Wikidata ensemble carries its `canonical_entity_id` and that ensemble's type
  and city. The detail adds aliases, the MusicBrainz id, the groups it is part of and its claims
- `GET /v1/stats` — dataset counts: entities per kind, records per source, works, mention statuses
- `GET /v1/entities?q=&kind=` / `GET /v1/entities/{id}` — search every entity kind; the detail shows
  each claim with its source plus the (capped) list of claims pointing at the entity
- `GET /v1/works?q=&source=` / `GET /v1/works/{id}` — resolved works by title or composer, with
  aliases, mention counts, proof, `identifiers` (catalogue numbers and external ids) and
  `wikidata_id`; the detail adds `links` (the works it is a part, arrangement or version of)
  and `derived` (its own parts, arrangements and versions), and `scoring`: what the work is
  `written_for` and the instruments it `includes`, each with the sources stating it, and
  each source's part list with counts (`Horn (4)` is horn, count 4), read from the source
  entities linked to the work (`work_entities`)
- `GET /v1/mentions?status=` — work mentions with the matcher's decision;
  `status=needs_review` is the review queue, each entry with its best candidate work

Every claim in a detail response carries its provenance: `source` (the scraper
name), `source_url` (the exact page the fact came from, e.g.
`https://www.wikidata.org/wiki/Q255`, or `null` when the record has no page of
its own — never the source homepage), and
`source_external_id` (the source's own id, e.g. the Wikidata QID).

The [frontend](../frontend/README.md) and the [dashboard](../dashboard/README.md)
are both plain HTTP clients of these apps.

## Tests

```sh
uv run --directory apps/consumer-api pytest --rootdir . --cov=composer_api
```

`test_api.py` runs the silver app over seed data in in-memory SQLite, and the
gold app over its promoted copy; `test_ensembles.py` does the same for the
ensemble endpoints over a seed with a Wikidata anchor and its spellings, and
`test_scoring.py` for a work's instrumentation, and `test_instrument_filter.py` for the
people lists' instrument filter. `test_connections_properties.py` checks the
connections budgets as properties (Hypothesis) over generated ranked lists:
no response over `limit` or, when set, `per_relation`, the rank order kept,
an unset `per_relation` reserving each relation's share and then filling to
`limit`, and a larger `limit` keeping a superset in the same order. Every gold fixture runs twice: promoted into a
SQLite file, and into Postgres when `COMPOSER_TEST_POSTGRES_URL` is set.

| Area | Covers |
| --- | --- |
| People | Soloist, conductor and composer lists: role selection, composers picked by concerts of their works (not work count, own credits or profession) and counted and sorted by them, a person in two roles, search, pagination, the source filter, the default order by surname (Bach before Hensel, though "Fanny" sorts before "Johann") and the `given_name`/`surname` on list items, details and `/v1/entities`, sorting by concert or recording count, invalid paging (422), detail with claims, and 404s for a missing person or the wrong role (including a composer detail for someone the composer list leaves out). |
| Provenance | `source_url` pointing at the record page, or `null` (never the homepage) when the record has none, in silver and after promotion. |
| Entities and stats | Search across kinds, the kind filter, random sampling, linked claim objects, incoming claims, 404s, and dataset counts. |
| Works and mentions | Works with aliases and mention counts, search by composer, the source filter, work detail with proof and its premiere date and place, identifiers, Wikidata id and part/derived links in gold, the review queue with its candidate, and a composer's works with concert and catalogue proof, sorted by concerts or recordings, and with their counts, other titles and per-source breakdown, and restricted to a period. |
| Concerts and recordings | Lists newest first with summaries, search by participant and source, details with participants, programme and works, and a person's concerts and recordings. |
| Any allowed request (`test_api_fuzz.py`) | Hypothesis over the API's own OpenAPI schema, on the promoted gold app: every request the schema allows gets a status the schema documents (so never a 500), an unknown id is a documented 404 everywhere, a NUL character or a page past any database integer is a 422, and each list's pages add up to its `total` without repeats. |
| Genres (`test_genres.py`) | Roll-up through `subclass_of` in silver, gold on SQLite and gold on Postgres: a person tagged only with "waltz" found under "dance music" (by the genre's people and by `/v1/composers?genre=`, both listed by surname), a legacy label-only tag counting, facet person counts per kind, parents and children, a cycle terminating, and 404s for an unknown genre or a person id. |
| Ensembles (`test_ensembles.py`) | Silver listing every spelling with the anchor's type and city, a name-derived type, `anchored=false` sorted by appearances, the `anchored`/`type` filters, the detail's aliases, MusicBrainz id and claims, gold holding one ensemble per anchor with both spellings' concerts, 404s and an invalid sort. |
| Connections | `/v1/entities/{id}/connections`: a composer reaching its performers and the reverse, the works that prove an edge, stage partners, a person reaching their birthplace, and the exclusions — no self-link, no profession hub, `min_weight` dropping one-off pairings. Budgets: `per_relation` as a hard cap, `per_relation` unset reserving a share then filling by rank, `limit` capping the whole graph, and the relation filter. Ranking: `weight` unable to separate two equal edges where `affinity` demotes the most-performed, affinity holding for a composer who also performs, a neighbour linked by several claims collapsing to one node, and a place ranked by its people's reach. Errors: 422 for an unknown `rank`, 404 for an unknown entity, 503 without a snapshot. These go through Neo4j and the snapshot, as in production, and need `COMPOSER_TEST_NEO4J_URL`. Hand-seeded snapshots, which always run, cover both rankings over the stored scores, `total` counting edges the pool dropped, `min_weight`, a claim relation filter naming the claim asked for, the budgets, and an entity missing from the snapshot having no neighbours. |
| Lineage (`test_lineage.py`) | Who taught whom in silver, gold on SQLite and gold on Postgres: generations up and down with the best attested first, `up`, `down` and `limit` with `truncated`, one link for a lesson stated from both ends with every source and its subject and years, the shortest path either way, an empty path, 404s, a duplicate spelling's lessons counting for the person, and (Hypothesis) a path over any graph being a shortest one. |
| Instruments (`test_instrument_filter.py`) | `/v1/soloists?instrument=`: a family matching the instruments that double on it but not the period one, any spelling matching the same people, a doubling or period instrument matching only itself, a credit naming two instruments found under both, and a role or unknown word matching nobody. |
| Scoring (`test_scoring.py`) | A work's `scoring` in silver, gold on SQLite and gold on Postgres: `written_for` and `includes` with the sources stating each (Bärenreiter and Wikidata agreeing on the horn), each source's part list with its counts and one list for two editions stating the same, an unknown instrument shown as stated, and an empty scoring for a work no source describes. |
| Gold curation | Gold hiding people without performance evidence, keeping works with their mention counts, and stats reflecting curation. |
