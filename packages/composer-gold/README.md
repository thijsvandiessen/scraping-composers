# composer-gold

Promotion of silver into **gold**, the curated copy the product API serves, and
the Kumu export of gold.

```sh
uv run composer-ingest promote        # silver → gold (full rebuild, atomic swap)
```

## Promotion rules

Promotion applies three curation rules:

1. **Evidence** — people and ensembles are dropped unless they are *credited*
   (a participant on at least the configured number of concerts or recordings)
   or composed a work some source mentioned.
2. **Collapse** — duplicate person entities (linked by `dedupe-persons`) and
   ensemble spellings (linked to their Wikidata anchor by `anchor-ensembles`)
   are collapsed into their canonical row, with claims, records, works,
   mentions and concert participants re-pointed.
3. **Prune** — entities left unreferenced are dropped. The walk from kept
   people keeps every claim between the non-person entities it reaches, so a
   genre's `subclass_of` chain survives with it, and a label-only genre linked
   to its QID entity collapses onto that one like a duplicate person. A kept
   ensemble seeds the walk too: its `based_in` city and `part_of` groups are
   kept with it. So does every source `work` entity linked to a work
   (`work_entities`): nothing kept points at a publisher's work entity, yet it
   carries the work's instrumentation, and gold keeps every work. Every `venue`
   seeds it as well, with its `based_in` city: nothing points at a building, and
   rule 1 has no credits to judge one by. The walk
   never takes in a person — a work entity's `composed_by` or `arranged_by` does
   not bring back someone rule 1 dropped. A teacher kept only because a kept
   pupil names them does keep their own teacher links to anyone else in gold,
   so a line of teachers does not stop at the first one who never performed.

Promotion also adds one thing silver does not have: a **programmed work**. A
concert title that resembles a known work, but not closely enough for the
matcher, waits in review without a work, so however often it was performed it
was on no composer's work list. `_programmed.py` groups those titles per
composer by what they say (the words in any order, and every number, key and
catalogue number), and gives each group on at least
`PromoteConfig.min_programmed_concerts` concerts (default 2, 0 for none) a
`works` row, titled by its most performed spelling. Its mentions keep
`match_status = needs_review` and their candidate, silver is unchanged, and the
id is derived from the composer and the title, so links survive a promote. When
a review or `rematch` resolves the title in silver, the next promote no longer
adds it. Until then a piece can be listed twice, once under the work the
matcher was unsure about: *Symphony No. 5 in C sharp minor* beside *Symphony
No. 5*. On the live data (December 2026) this shows about 2,500 works and
23,500 performances that were hidden.

A person comes over with the name parts silver split at ingest (see
[composer-warehouse](../composer-warehouse/README.md#people-names)): its
natural-order label ("Cole Porter", where the source printed "Porter, Cole"),
`given_name`, `surname`, `sort_name` ("Porter, Cole") and `name_source`.
Promotion changes none of them.

Being *listed* by a source is deliberately not evidence. Archives publish full
artist and ensemble indexes, and taking those at face value is what filled gold
with soloists and orchestras that appear on no programme; the concert and
recording tables are the only thing rule 1 believes. The one exception is
`min_sitelinks`, which keeps someone with that many Wikipedia articles without a
credit, unless only `wikidata_performers` holds a record of them: that source
fetches every namesake of the people credited, famous ones included.

Silver is never modified by promotion, so it is repeatable at any time. Status,
stats and per-phase seconds land in `gold.db.manifest.json` (on Postgres, a row
in `composer_meta.build_manifest`). The phases are the `refresh_derived` passes
every caller runs first (`derived.<pass>`, or only `derived.check` when silver is
unchanged since they last ran), then `select_persons`,
`select_ensembles`, the `copy.*` steps, `analyze` (Postgres only),
`quality` and the `swap`. Concert and recording tables are derived in
silver ([`composer-warehouse`](../composer-warehouse/README.md#concerts-and-recordings))
and copied across; `composer_programmes` is recomputed in gold instead, after
mentions are re-pointed at canonical persons, so a composer's spellings count
as one.

Every rule can be switched off (CLI `--no-drop-unevidenced-persons`,
`--no-collapse-duplicates`, `--no-prune-unreferenced`; the same toggles appear
in the dashboard's promote form and in the `POST /admin/v1/promote` body), and
`--gold-url` writes the gold database elsewhere. Rule 1's
concert/recording/composer/sitelink thresholds live in
[`rule1_config.json`](rule1_config.json) (CLI `--rule1-config PATH`) rather than
CLI flags, so they can be tuned by editing that file or through the admin API's
`GET`/`PUT /admin/v1/rule1-config` without touching code. In code the knobs
travel as a single `PromoteConfig` passed to `promote()`, next to the
`BuildTarget` it writes.

## Quality check

Every promote ends by counting what is still wrong in the gold it built
(`quality.py`, the `quality` phase), each count next to the total it is part of:

| Check | Counts |
| --- | --- |
| people sharing a name | person pages whose name (accents, case and word order aside) another page has too; real namesakes are in here |
| people without a birth date | person pages with no `born_on` claim |
| works sharing composer and title | works of one composer with the same title key |
| performances linked to no work | works on a concert's or recording's programme that matched no work |
| credits linked to no person | conductor and soloist credits whose name leads to no page |
| credits on people without a Wikidata id, or a birth date | the same credits, on a page that lacks it |

`composer-ingest promote` prints them beside the same counts for the gold it
replaced and marks a check `WORSE` when its *share* grew by more than 1% of
itself, so that adding concerts is not a defect. It only reports: the new gold
is live and the command succeeds. The counts are in the promote stats, so also
in the manifest, the pipeline history and the dashboard's promote page.
`composer-ingest quality` checks silver instead
([composer-warehouse](../composer-warehouse/README.md#quality-report)).

## Where gold lives

`GOLD_DATABASE_URL` (default `sqlite:///gold.db`, a single file). To serve gold
from Postgres instead, give it a server of its own:

```sh
docker compose up -d postgres-gold
export GOLD_DATABASE_URL="postgresql+psycopg://composers:composers@localhost:5434/composers_gold"
```

Like silver, it lives in a dedicated schema (`GOLD_SCHEMA`, default `gold`) that
`promote` swaps in by rename, and the gold API picks up each new build without a
restart. `promote` reads silver through a normal session, so any combination of
backends works. While it reads a Postgres silver it holds off `rebuild-silver`,
and the other way round.

## Mapping gold in Kumu

`export-kumu` writes a [Kumu](https://kumu.io) blueprint — the
`{"elements": [...], "connections": [...]}` JSON its import accepts — that you
drag onto a map's canvas (or host and point Kumu at as a remote link):

```sh
uv run composer-ingest export-kumu                      # → kumu.json
uv run composer-ingest export-kumu --limit 1500         # a wider slice
uv run composer-ingest export-kumu --min-weight 3       # only well-evidenced pairings
uv run composer-ingest export-kumu --no-claims -o performances.json
```

Gold is far too large to hand Kumu whole, so the export is a *slice*: the
`--limit` most-credited performers and ensembles, the composers whose music they
programmed, and the biographical context hanging off both. Two kinds of edge go
in — **performances** (performer → composer, derived by walking a concert's or
recording's participants and its programme back to each work's composer, and
weighted by how many performances back the pairing) and **claims** (the
object-valued rows of `claims`: profession, birthplace, citizenship, genre,
period, teacher). Literal claims like `born_on` and `program_count` are not
edges; they ride along as element fields, which is where Kumu wants them for
styling and filtering. Roles become tags, so one person can be a composer *and*
a conductor without the map having to choose. Elements left with no connection
are dropped.

The defaults produce roughly a thousand elements, which Kumu opens comfortably;
`--limit 0` exports every performer and is a good deal more than it enjoys.

## Tests

```sh
uv run --directory packages/composer-gold pytest --rootdir . --cov=composer_gold
```

Silver is the in-memory SQLite fixture from `composer_warehouse.testing`;
`test_promote_postgres.py` is skipped unless `COMPOSER_TEST_POSTGRES_URL` is set.

| File | Covers |
| --- | --- |
| `test_promote.py` | The three rules together and each one switched off; rule 1's concert, recording, composer and sitelink thresholds; a famous namesake only `wikidata_performers` holds left out; ensembles needing their own credit; a venue kept with its city though nothing points at it; an anchored ensemble collapsing into one with its type, home city and its spellings' records; re-pointing claims, mentions and concert participants to canonicals, a claim's qualifiers moving with it and claims differing only in them both kept; a teacher only a pupil names keeping their links to others in gold, and bringing nobody else back; copying derived concerts and recordings; recomputing a composer's programme counts across their spellings; a work's premiere date, place and source surviving promotion; work identifiers and links copied as they are; keeping work claims and instrumentation reached through a composer; a publisher's work entity kept through its link to the work, with its instrumentation, record and `work_entities` row, without bringing back an arranger rule 1 dropped; claims between entities rule 3 already kept (a place's `in_country`, a genre's `subclass_of` between two genres one person has); a genre's `subclass_of` chain surviving, and a label-only genre collapsing onto its QID entity; the language a source stated kept on records and mentions; a person's name parts (natural-order label, given name, surname, sort name) carried under silver's id and key, a suffixed name and a place left unsplit; a title in review given a work once it is on two concerts, its spellings grouped, its status and silver unchanged, the id stable, and `min_programmed_concerts` moving or switching off the bar; the manifest (with its phases, the caller's `refresh_derived` passes included) and re-running. |
| `test_promote_properties.py` | Properties (Hypothesis) over a generated silver, ingested from a few sources drawing on a fixed vocabulary of composers, titles, performers, ensembles, places and concert and recording payloads, then deduped and derived: promoting twice gives the same gold by content and leaves the graph snapshot empty; every gold entity, claim, work, mention, concert and recording traces back to silver, re-pointed at its canonical (a programmed work to mentions silver has in review), with no duplicate person or ensemble and no folded work as a row of its own; concert and recording ids (`event_uuid`) are silver's and survive a re-derive and another promote. |
| `test_promote_postgres.py` | Postgres only: the gold schema swap and its manifest, readers following the swap, usable sequences after promotion, and refusing to read silver mid-rebuild. |
| `test_gold_quality.py` | The quality check: each count on a small promoted gold (two pages for one name, a repeated work, credits with no page, Wikidata id or birth date), and `compare` marking a check worse only when its share grew beyond the tolerance, never without an earlier gold. |
| `test_rule1_config.py` | Loading and writing `rule1_config.json`: round-trips, defaults for missing fields, and falling back on a missing or malformed file. |
| `test_kumu.py` | The Kumu blueprint: performer → composer connections, claims as connections and literals as fields, `--min-weight`, `--limit`, switching claims or performances off, and a reproducible export. |
