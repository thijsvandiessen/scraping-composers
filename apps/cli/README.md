# cli

`composer-ingest`, the command-line pipeline. Global flags come before the
subcommand: `-v` for DEBUG (third-party libraries included), `--log-level`
to override `LOG_LEVEL`. Without `-v` the Neo4j driver logs at WARNING only,
whatever the level: at DEBUG it writes about 1.3 GB per `export-neo4j`.

| Command | Does | Details |
| --- | --- | --- |
| `fetch <source>` | fetch a source into the bronze bucket (`--max-pages` for a smoke run), and say how many pages kept failing | [composer-bronze](../../packages/composer-bronze/README.md) |
| `load <source>` | load every loadable snapshot of a source from bronze into silver, oldest first (`--run-id` to pick one; `process` is the old name and still works) | [composer-warehouse](../../packages/composer-warehouse/README.md#ingest-flow) |
| `compact <source>`, `compact --all` | merge a source's bucket runs into one snapshot of the newest version of every record and delete the runs it replaces, plus finished runs with no records (`--dry-run` to see what it would do) | [composer-bronze](../../packages/composer-bronze/README.md#compaction) |
| `stats`, `runs` | dataset counts and the bucket's sources that were never loaded, and the ingest run log with how long each load took (plus, per source, rows only failed runs have seen) | |
| `history` | how long each pipeline command took, newest last, with each build's slowest phases (`--step`, `--source`, `--limit`, `--phases N`) | [Pipeline history](#pipeline-history) |
| `quality` | count known defects in silver and fail if any got worse since the last passing run (`--accept` to pass anyway) | [Quality report](#quality-report) |
| `claims <name>` | an entity's claims and which source asserts each (`--kind`, `--predicate`) | |
| `works <query>` | resolved works by composer or title, with the titles they were seen under | |
| `review`, `rematch` | the work mentions the matcher was unsure about (`--accept`, `--new`), and re-running matching | [composer-warehouse](../../packages/composer-warehouse/README.md#works) |
| `work-identity` | per source: mentions, works, and the share of works with a catalogue number, an external id, either, and a link to a parent work | [composer-warehouse](../../packages/composer-warehouse/README.md#works) |
| `dedupe-persons`, `person-review` | link duplicate people (`--dry-run` shows the decisions per method and a random sample, and changes nothing), and review the pairs the model was unsure about | [composer-warehouse](../../packages/composer-warehouse/README.md#people-deduplication) |
| `performer-names` | write the names of the credited performers to `PERFORMER_NAMES_PATH` (`--out`), which `fetch wikidata_performers` looks up | [composer-scrapers](../../packages/composer-scrapers/README.md#sources) |
| `person-train`, `person-eval` | refit the person linkage model, and score it on the evaluation set | [MODEL.md](../../packages/composer-warehouse/src/composer_warehouse/persons/MODEL.md) |
| `anchor-ensembles`, `ensembles` | fold ensemble spellings onto the Wikidata ensembles they name (also run before a promote when silver changed), and list ensembles most credited first (`--unanchored`, `--limit`) | [composer-warehouse](../../packages/composer-warehouse/README.md#ensembles) |
| `derive-concerts`, `derive-recordings` | group mentions into concerts and recordings (also run before a promote when silver changed) | [composer-warehouse](../../packages/composer-warehouse/README.md#concerts-and-recordings) |
| `genres`, `link-genres` | report how far the genre/movement hierarchy reaches: the share of person tags reached, orphans and musical forms counted and the most-used of each listed (`--kind`, `--limit`); and point label-only genres at their QID entity (also run before a promote when silver changed) | [composer-warehouse](../../packages/composer-warehouse/README.md#genres-and-movements) |
| `rebuild-silver` | replay the whole bucket into a fresh silver | [composer-warehouse](../../packages/composer-warehouse/README.md#rebuilding-silver) |
| `promote` | rebuild gold from silver (silver → gold) (work links, concerts and recordings are re-derived first, unless silver is unchanged since they last were), then print its [quality check](../../packages/composer-gold/README.md#quality-check) beside the gold it replaced and a reminder to run `make graph`, as the new gold has no connections yet | [composer-gold](../../packages/composer-gold/README.md) |
| `export-kumu`, `export-neo4j`, `snapshot-connections` | export gold to a Kumu blueprint or a Neo4j graph (which also stores the connections snapshot the API serves), and re-take that snapshot from a loaded graph | [composer-gold](../../packages/composer-gold/README.md#mapping-gold-in-kumu), [composer-graph](../../packages/composer-graph/README.md) |

## Pipeline history

Every pipeline command (`fetch`, `load`, `compact`, `rebuild-silver`,
`dedupe-persons`, the `derive-*` and link passes, `promote` and the graph
exports; not the queries) appends one line to `PIPELINE_LOG_PATH` (default
`./pipeline-runs.ndjson`): its source, start and finish, seconds, exit code and
status (`completed`, `failed` or `interrupted`). A `rebuild-silver` or `promote`
line also carries its build manifest's stats and per-phase seconds, and a
`quality` line its measurements. The file is
only ever appended to and sits outside every database, so the history survives
the rebuilds that replace silver and gold, and the manifests that each build
overwrites. A history that cannot be written is logged and never fails the
command; an empty `PIPELINE_LOG_PATH` switches it off.

```sh
uv run composer-ingest history                      # the last 20 steps
uv run composer-ingest history --step promote       # how promote's time has moved
uv run composer-ingest history --step load --source imslp_works --phases 0
```

## Quality report

`quality` runs the silver checks
([composer-warehouse](../../packages/composer-warehouse/README.md#quality-report))
and prints each count beside the one from the last passing `quality` run in
the pipeline history. A gated check that got worse fails the command (exit 1),
so running it after `load` stops a load that let new mess in. A passing run
becomes the next baseline, so a fix tightens the gate by itself; a failing run
never does. When a change is meant to move a number (a new source brings more
unmatched mentions), `--accept` records the run as passing. The first run has
nothing to compare with and becomes the baseline.

```sh
uv run composer-ingest load rco && uv run composer-ingest quality
```

## Tests

```sh
uv run --directory apps/cli pytest --rootdir . --cov=composer_cli
```

`test_cli.py` calls each command function with an `argparse.Namespace` against a
`tmp_path` SQLite database and bucket. No network: sources are `FakeSource`s.
An autouse fixture (`conftest.py`) points the pipeline history at a temp file.

`test_quality_cmds.py` covers `quality` end to end: the first run becoming the baseline, a run finding more markup failing and naming the check, a failed run never becoming the baseline, `--accept` passing and becoming it.

`test_history.py` covers the pipeline history: a line per pipeline command and none for a query, the old `process` name recorded as `load`, a failing, raising or interrupted command, a build line carrying its manifest's stats and phases (promote and `rebuild-silver`), switching it off, a history that cannot be written never failing the command, skipping a line that is not JSON, and `history` listing entries with their slowest phases, filtering by step and source, and saying when there is none.

| Area | Covers |
| --- | --- |
| Queries | `claims` (per-source attribution, filters, record provenance, collapsing repeats, unknown names), `stats` (empty, entities, works, person dedupe counts, sources in the bucket that were never loaded), `runs` (how long each took, and the rows only failed runs saw), `works`, `ensembles` (all, and `--unanchored`). |
| Ingest | `fetch` → `load` round trip with the pages the fetch skipped, a failing source, `load` reading every loadable run, no runs to load, `load` and its old name `process` both routed, `compact` (one source, `--all --dry-run`, sources with nothing to do, needing a source or `--all`, a failing compaction), `anchor-ensembles`, `derive-concerts`, `derive-recordings`, and `rebuild-silver` (every bucket source, rejecting a URL with nothing to swap, refusing an empty bucket with silver left as it was). |
| Works | `review` listing and `--new`, `rematch` (including a source's structured catalogue field), `work-identity` shares per source. |
| Genres | `link-genres` linking a label-only genre, `genres` printing the counts, the orphan and musical-form counts and the share of tags reached for one kind, and `main` routing `genres` to both kinds. |
| People | `dedupe-persons` (links, reviews, refused merges, `--reset`, a failed `--reset` run leaving the old links, `--recluster-only`, `--dry-run` leaving the database byte-identical), `performer-names` (names written, nothing credited), `person-review` accept and reject, `person-train` (model and dataset written, no dataset unless asked), `person-eval`. |
| Gold | `promote` passing thresholds and timing `refresh_derived` into its phases, its quality check beside the gold it replaces (the first run, nothing worse, a check that got worse without failing, a gold that cannot be read) and the `make graph` reminder, `export-kumu` (blueprint written, no gold database). |
| Entry point | Routing to subcommands, no subcommand, `-v` and `--log-level`, the Neo4j driver held at WARNING, a bad `LOG_LEVEL`, `DATABASE_URL` as the default database, the fetch options read from the settings. |

Not covered: `export-neo4j` and `snapshot-connections` (the load and the snapshot are tested in `composer-graph`), the
`export-kumu` failure path, and `review --accept`.
