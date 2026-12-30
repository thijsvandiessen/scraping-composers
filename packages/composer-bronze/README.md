# composer-bronze

The raw NDJSON bucket and the fetch workflow that fills it. Bronze holds
everything every source said, verbatim, as complete documents: it is the only
tier with the full fetch output, and the only way data enters the database.

```sh
uv run composer-ingest fetch imslp    # network → ./raw-data/imslp/<run_id>/records.ndjson
uv run composer-ingest load imslp     # bronze → silver; every loadable run by default, --run-id to pick one
```

The two phases are deliberately separate commands — source requests are slow,
so scraping never blocks on (or fails with) the database load. After an ETL
change you can reload a snapshot without hitting the source again.

`bucket.py` stores one NDJSON file per run under `BUCKET_PATH` (default
`./raw-data`); `LocalBucket` can be swapped for an S3 implementation without
touching callers. `scraper.py` runs an adapter into the bucket and reads typed
documents back out.

Each snapshot carries a `manifest.json` recording the fetch's status
(`running`/`completed`/`failed`), record count, and timestamps. A fetch streams
its records as it goes, so a failed or interrupted one keeps everything it
fetched. An interrupted fetch (Ctrl-C, or a `SystemExit`) is finalized like a
failed one before the interruption propagates: status `failed`, `error`
`interrupted (KeyboardInterrupt)`, `finished_at` set and `record_count` the
records written. Only a process killed outright (SIGKILL, a crash, a power cut)
can't do that and leaves its run `running`; the admin API's `abandon` route
finalizes such a run. By default `load` reads every *loadable* run of a source, oldest to
newest: completed and failed ones, but never one still `running` and never a
raw `pages` snapshot left by the retired crawler. Pass `--run-id` to load one
run.

## Compaction

Every fetch adds a full snapshot and none is overwritten, so a source fetched
a dozen times holds a dozen copies of most records, and every `load` and
`rebuild-silver` reads them all. `compact.py` merges them:

```sh
uv run composer-ingest compact --all --dry-run   # what it would do, per source
uv run composer-ingest compact henle             # one source
uv run composer-ingest compact --all
```

A source's loadable runs become one snapshot holding, for every
`(_type, id)`, the version the latest run wrote. That is what replaying them
all leaves in silver anyway, since the later version wins there too. Records
only an older run holds are kept, so this is safe where "keep only the latest
run" is not: a `--max-pages` run is `completed` too (Bärenreiter had ten with
0 records), the RCO's site drops past concerts the bucket is the only copy
of, and a crawl source's runs each cover a different slice. Keeping only the
latest completed run would have lost records in 11 sources.

- The inputs are deleted only after the new snapshot is written and its
  record count checked. A failed write removes the partial snapshot and keeps
  the inputs.
- A run still `running` and a raw `pages` snapshot are left alone. A finished
  run with no records at all is deleted.
- The new run id takes the newest input's timestamp, so a fetch still running
  stays newer. The manifest keeps the newest input's `started_at` and
  `finished_at` (the admin API's staleness check reads them), and adds
  `compacted_from` and `compacted_at`. The skipped pages it names are the newest
  input's.
- A claim that only an *older version* of a record made is gone, which is what a
  replay of every run ends with too: the newest version's claims replace the
  older ones'.

Don't compact a source while a `load` or `rebuild-silver` is reading it.

## Tests

```sh
uv run --directory packages/composer-bronze pytest --rootdir . --cov=composer_bronze
```

Everything runs against a `tmp_path` bucket.

| File | Covers |
| --- | --- |
| `test_bucket.py` | `LocalBucket` IO: record round-trips (Unicode, blank and malformed trailing lines), the manifest state machine (and reading one with keys it doesn't define), listing runs, sources and snapshots (size, kind, legacy snapshots without a manifest), deleting a run, a compacted manifest round-tripping, the repr naming the absolute root, which runs count as loadable documents, and rejecting path-traversal source and run ids. |
| `test_bucket_stateful.py` | Stateful property test (Hypothesis): random sequences of record writes, rewrites and manifest transitions over several sources and runs, checked after every step against an in-memory model: sources and runs listed sorted, records (arbitrary JSON) and manifests read back exactly, and `all_document_run_ids` naming just the completed, failed and legacy documents snapshots; plus any source or run id that is not one plain path segment refused. |
| `test_compact.py` | Compaction: the newest version of every record kept and the inputs deleted, replay unchanged (also as a Hypothesis property over random runs), the manifest keeping the newest fetch times and skipped pages, a running fetch staying newer and untouched, `pages` snapshots left alone, finished runs without records deleted, a single run left as it is unless it repeats a record, an entity and a mention sharing an id, records without an id, dry runs, compacting again, a failed or short write keeping the inputs, every source at once. |
| `test_scraper.py` | The fetch workflow: snapshot ids (and runs within one second sorting in order), writing records with a completed manifest, `max_pages` and explicit run ids, a failing source leaving a failed manifest, the manifest naming the first hundred pages a fetch went on without, a Ctrl-C or `SystemExit` mid-fetch leaving a failed manifest with the records written (and still propagating) that load and compaction then read like any failed run, and reading typed documents back from one or all runs. |
