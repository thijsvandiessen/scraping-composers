# composer-build

Builds a database out of readers' sight and swaps it in atomically. Both
`rebuild-silver` ([`composer-warehouse`](../composer-warehouse/README.md)) and
`promote` ([`composer-gold`](../composer-gold/README.md)) run through it; it
knows nothing about what either one builds.

```python
from composer_build import Phases, build_target, run_build

target = build_target(database_url, schema)  # a SQLite file or a Postgres schema
stats = run_build(target, build, Phases())  # build(engine) returns a stats dataclass
```

| Module | What it does |
| --- | --- |
| `build.py` | `build_target` picks the target for a URL; `run_build` runs a build, swaps the result in and records the outcome |
| `target.py` | `BuildTarget`, the interface both backends implement |
| `sqlite.py` | builds into `<db>.tmp` and swaps with a file replace; the staging file is written without waiting for the disk and synced once before the swap |
| `postgres.py` | builds into a staging schema and swaps with `ALTER SCHEMA … RENAME`; `schema_read_lock` keeps a rebuild from starting while another command reads the schema |
| `manifest.py` | `BuildManifest`: status, error, stats and phase timings |
| `phases.py` | `Phases` and `timed`, the per-phase timer |

A failed or interrupted build leaves the live database as it was and says so in
the manifest. That lives in `<db>.manifest.json` for SQLite and in
`composer_meta.build_manifest` for Postgres, outside what the swap replaces.

## Tests

```sh
uv run --directory packages/composer-build pytest --rootdir . --cov=composer_build
```

`test_postgres_target.py` is skipped unless `COMPOSER_TEST_POSTGRES_URL` is set,
so the coverage floor, measured without it, is low.

| File | Covers |
| --- | --- |
| `test_build.py` | The SQLite atomic swap: the manifest, the staging file synced to disk before it replaces the old one, and a failed or interrupted build leaving the old database in place; phase timing (a repeated name adding up, a phase that raises timed too, none without a timer), the build's phases and the swap in the manifest, a failed build keeping the phases it got through, and a manifest written before phases reading back. |
| `test_postgres_target.py` | Postgres only: the schema swap, readers across it, the manifest table (also created safely by builds starting together) and its phases round-tripping, and the locks that keep a rebuild and a reader apart. |
