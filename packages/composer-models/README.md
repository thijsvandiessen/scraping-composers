# composer-models

The SQLAlchemy schema shared by silver and gold (gold is a curated copy of
silver, so they are the same schema), the engine helpers, the dedup keys and
seeded UUIDs that define entity identity, and the Alembic migrations.

## Data model

Entities connected by claims (the Wikidata pattern), on top of a raw
provenance layer. Silver records what sources say, verbatim, plus the matching
passes over it; curation happens when it is promoted into gold.

- **`sources`** — where data comes from: one row per source.
- **`ingest_runs`** — the collection log: one row per ingest, with source,
  timestamps, status, and seen/new counts.
- **`entity_records`** — raw records per source, unique on
  `(source, external_id)`. Stores the original payload as JSON plus
  `first_seen_at`/`last_seen_at` timestamps and run ids. Re-ingesting is idempotent.
  `last_run_id` (here and on `raw_work_mentions`) is the last *completed* run
  that saw the row; one pointing at a `failed` run marks a row only failed runs
  have seen (see [composer-warehouse](../composer-warehouse/README.md#ingest-flow)).
  `language` is the language tag the source stated for the name, or null; it is
  rewritten on every sighting, so a record stored before its source stated one
  gains it on the next run.
- **`entities`** — canonical, deduplicated nodes. `kind` says what a node is:
  `person`, `profession`, `period`, `genre`, `movement`, `place`, `work`, `ensemble`,
  `publisher`, `instrumentation` (an open set — `kind` is a plain string column,
  and a claim naming a new one creates it). Records from different sources link
  here via `(kind, dedup_key)` — a normalized label (`normalize.py`:
  name-order flipping, diacritic stripping, case/punctuation folding) — so
  adding a second source attaches to existing entities instead of duplicating
  them. Entity ids are `uuid5(kind + dedup_key)`, so they are stable across
  rebuilds; a label guarded into `ensemble` by
  [`composer_schema.kinds`](../composer-schema/README.md) gets a different id.
  A Wikidata QID joins the key as `label|QID` for most kinds; a `genre`,
  `movement`, `ensemble`, `venue` or `school` (`QID_KEYED_KINDS`) with a QID is keyed on `wikidata:QID` alone,
  so a renamed Wikidata label stays one entity (`entity_key`).
  `canonical_entity_id` points a duplicate person at its cluster canonical, and
  a label-only genre or movement at the QID-keyed one it names.
  A person also carries its name in parts (`person_names.py`): `given_name`
  and `surname` ("Ludwig", "Beethoven" — the surname as people say it, a
  lower-case particle like *van* or *de* left out, a capitalised one or a
  compound like "Vaughan Williams" kept), `sort_name` in filing order
  ("Beethoven, Ludwig van") and `name_source`, how the surname was found:
  `comma` (the label was printed "Surname, Given"), `wikidata` (Wikidata's
  family name, P734, for the person's QID), `record` (another record
  of the same name was), `source_fields` (a source's own last-name field),
  `heuristic` (the last word of a natural-order name) or `known_surname` (a
  single name others are split at, the bare "Brahms"). All four are null for
  other kinds and for a name with no safe split (a single name, a list of two
  people, a qualifier, a script without capitals). A person's `label` is in
  natural order: "Porter, Cole" is labelled "Cole Porter", under the same key,
  since `dedup_key` already reads a comma that way; `sort_name` keeps the
  printed form, which the person model reads.
  `genres.py` holds the vocabulary's fixed points: the top-level genres and
  movements (by QID) that facets and the orphan report measure against, and
  the `genre_type` value that marks a musical form.
- **`claims`** — typed edges between entities, e.g.
  `person --has_profession--> profession`, `person --born_in--> place`,
  `person --composed--> work`. The object is either another entity
  (`object_id`) or a literal (`value`, e.g. a date string). Every claim
  carries the source and the raw record it was extracted from, so two sources
  asserting conflicting facts coexist as two claims.
  A claim may also carry `qualifiers` (the subject taught on a `student_of`
  edge), stored as canonical JSON text; see `composer_schema.SourceClaim`.
- **`derived_state`** — a fingerprint of what silver's derived rows were last
  computed from, so a promote can skip deriving them again. Silver only.
- **`rejected_claims`** — claims a source made that ingest refused to store
  (a death before birth, a date in the future), in the shape they would have
  had, with the `reason`; see `composer_warehouse.ingestion.validate`. Silver
  only: promote does not copy it.
- **`raw_work_mentions`** — one row per `(composer, title)` a source reported,
  with the full performance context kept in `raw`, idempotent on
  `(source, external_id)`. Each carries the matcher's decision: `match_status`
  (`auto_matched`/`needs_review`/`created`/`manual_matched`), score and method.
  `language` is the language tag the source stated for the title, or null,
  rewritten on every sighting like `entity_records.language` without re-matching
  the mention.
- **`works`** and **`work_titles`** — canonical compositions and every title a
  work was seen under. Work ids are assigned at creation.
  `works.premiere_date`/`premiere_place` hold the world premiere from any
  mention stating one under `raw["premiere"]` (`composer_schema.premiere`;
  today `wikidata_works` and the ROH's operas). The earliest date wins, a full
  date refines a bare year of the same premiere, and `premiere_source_id` names
  the source that won. House and production premieres never land here.
- **`work_identifiers`** — a work's strong keys as each source stated them:
  catalogue numbers (scheme `BWV`, `KV`, `KV6`, `Hob`, `D`...) and external ids
  (`wikidata`, `musicbrainz`, `iswc`), unique per `(work, scheme, value,
  source)` and indexed on `(scheme, value)`. `works.catalogue_prefix`/
  `catalogue_number` keep the title's first one, for display.
- **`work_links`** — a part, arrangement or version pointing at the work it
  derives from (`relation` `part_of`/`arrangement_of`/`version_of`, `method`
  `catalogue`/`wikidata`). Derived state, rebuilt by `link_works`.
- **`work_entities`** — a canonical work's links to the source `work` entities
  that describe it (a Bärenreiter edition, a Wikidata item), one row per
  `(work, entity, source)`: the way from a work to its `written_for` /
  `includes_instrument` claims and the parts in the entity's records. Derived
  state, rebuilt by `link_work_entities`.
- **`person_matches`** — scored person pairs and review decisions from
  `dedupe-persons`.
- **`concerts`** and **`recordings`** (with their participants and
  programmes) — derived from the mentions in silver, copied into gold.
- **`composer_programmes`** — per composer, the concerts and recordings their
  works are on (`programmes.py`). Derived state, refreshed by the two derive
  passes in silver and recomputed by promote in gold; `/v1/composers` reads it
  instead of aggregating the event tables on every request.
- **`entity_connections`** — gold only: each entity's neighbourhood in the
  Neo4j graph as one JSON row (`connections.py`), written by `export-neo4j`
  after the graph is loaded and emptied by every promote.
  `/v1/entities/{id}/connections` serves it, so production runs no Neo4j.

## Schema and migrations

The two backends get schema changes differently, and both answers are
deliberate.

**SQLite has no migrations, and doesn't need any.** The schema comes from
`Base.metadata.create_all`, and a schema change means running `rebuild-silver`:
bronze holds the full documents, so nothing in silver is irreplaceable. SQLite
has no real `ALTER`, so every non-trivial migration would be a table-copy
recipe.

**Postgres uses Alembic** (`migrations/`), because a hosted database is not
disposable the same way. `uv run alembic upgrade head` is the whole bootstrap
for an empty database — it creates the schema itself, not just the tables in
it. `rebuild-silver` still builds its staging schema from the models directly
and stamps it at head, so a rebuilt database looks migrated rather than
hand-made.

What keeps the two from drifting apart is a test, not discipline:
`test_head_matches_the_models` asserts that `alembic upgrade head` produces
exactly what `create_all` would. Add a column to a model without writing a
revision and it fails. **Always autogenerate against Postgres** — see
`CLAUDE.md` for the commands.

`migrations/env.py` reads `DATABASE_URL` and `SILVER_SCHEMA` when the `alembic`
command runs it. Code that migrates in-process names its own database with
`alembic_config(url, schema)`.

Moving an existing SQLite silver to Postgres is a **rebuild from bronze**, not
a dump and restore: `DATABASE_URL=postgresql+psycopg://… uv run composer-ingest
rebuild-silver`. Entity ids are deterministic, so they survive; work ids and
the run log do not.

Silver lives in its own schema (`SILVER_SCHEMA`, default `silver`), never in
`public`, because `rebuild-silver` replaces that schema wholesale. The role
needs `CREATE` on the database — `GRANT CREATE ON DATABASE composers TO app` —
and nothing more.

## Tests

```sh
uv run --directory packages/composer-models pytest --rootdir . --cov=composer_models
```

`test_migrations.py` runs against Postgres (`COMPOSER_TEST_POSTGRES_URL`), the
backend where a database is migrated rather than replayed, apart from its
single-head check. `testing.py`
provides the Postgres fixtures the other members use.

| File | Covers |
| --- | --- |
| `test_person_names.py` | Splitting a person's name: a "Surname, Given" label turned round and split at its comma (particles, styles, suffixes, a capital "Van" alone, initials), a natural-order name split at its last word (capitalised particles, Cyrillic), the names left unsplit (a single name, "and"/"y"/"i", a script without capitals, a suffix, title, qualifier or two people after the comma), the printed form kept as `sort_name`, another record's surname splitting where the last word would not, Wikidata's family and given names splitting the label (at its end, in either order, a capitalised particle kept, a double surname with its second half unstated, family-name-first) or nothing when they do not fit it (another transliteration, a middle name with no given names stated or that is itself a given name, the whole label or family names alone, a comma label), a single name taken as a known surname, and precedence (Wikidata below the label's comma, above another record's). Hypothesis properties: the dedup key never changes, splitting again changes nothing, the parts are the label's words in order, a comma yields the comma's surname, and a Wikidata split keeps the label and takes its parts from its words. |
| `test_normalize.py` | Dedup keys (name order, digits, commas, Wikidata suffixes, the Postgres index length bound), stable entity UUIDs per kind and key, stable concert/recording UUIDs per kind, source and key, reading a QID back out of a key in either form, and `entity_key` keying genres, movements and ensembles on the QID alone. |
| `test_db.py` | `init_db` creating every table, an entity round-trip, unbounded scraper-sourced columns (`work_identifiers.value` among them), unique key columns, Postgres requiring a schema, and rejecting a schema name that cannot be escaped. |
| `test_migrations.py` | The tree having a single head (no database needed). Postgres only: `upgrade head` creating the schema from nothing, and head matching the models. |

This package's tests don't reach `stamp_head` in `alembic_support.py` or the
Postgres sequence resync in `db.py`; the first runs under the Postgres tests of
`composer-warehouse` (rebuild), the second under `composer-gold` (promote).
