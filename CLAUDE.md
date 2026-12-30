# CI rules

Before opening a PR, run everything CI runs and fix anything that fails —
CI gives no fix-up round trip on this repo (squash-merge, so a failing PR
just blocks). All commands below run from the repo root unless noted.

`mise run ci` runs all of it except the two service suites, which need a
server: `mise run test:postgres` and `mise run test:neo4j`. The tasks live in
`mise.toml`, which also pins uv, Node and pnpm, and CI runs the same tasks with
the same versions. So a check changes in one place, its task; the sections below
say why each exists and what trips people up, not the commands (`mise tasks`
lists those).

`main`'s branch protection lists every CI job as a required check, matrix
entries by name (`tests (apps/cli)`, `postgres tests (...)`). Adding, renaming
or removing a job or a matrix member means updating that list too, or a PR
either waits forever on a check that never reports or merges without the new
one: `gh api repos/{owner}/{repo}/branches/main/protection/required_status_checks`.

Every task that needs Python first runs `uv sync --locked`, which fails if
`uv.lock` is out of sync with a `pyproject.toml` instead of silently
re-resolving it. A bare `uv run ...` papers over that drift, so run
`mise run install` once before working without the tasks, or a stale lockfile
passes locally and fails CI.

## Tests (per workspace member)

Each `packages/*` and `apps/*` member, plus `tests/e2e` (the end-to-end
suite), is tested independently (its own `pyproject.toml`, isolated from the
others):

```
mise run test                       # every member, with CI's coverage floors
mise run test apps/cli tests/e2e    # just these
```

The members and their coverage floors are listed once, as `coverage_floors`
under `[vars]` in `mise.toml`; the members with Postgres and Neo4j tests beside
them. CI builds its matrices from those lists (`mise run test:members`), so a
member added there gets a CI job. A coverage drop below a floor fails CI.

The `--cov` name is the import package, which isn't always the member's name:
`consumer-api` → `composer_api`, `admin-api` → `composer_admin`, `cli` →
`composer_cli`, `dashboard` → `scrapers` and `config` (no `src/` layout),
`tests/e2e` → `composer_e2e`. The e2e figure only measures its harness and
synthetic sources, because the CLI runs in subprocesses; it says nothing about
product-code coverage.

CI runs every pytest in parallel through two workflow-level variables:
`PYTEST_ADDOPTS="-n auto --cov-report=term-missing"`
(pytest-xdist, one worker per CPU) and `COVERAGE_CORE=sysmon` (coverage via
`sys.monitoring`, without the tracing slowdown). The test tasks set the same two;
export them when running pytest by hand. Tests must therefore be
safe to run in parallel: give each its own temp files and Postgres schemas
(`pg_database` does), and make tests that share one external resource take turns
with a lock, as the Neo4j tests do. Don't use `xdist_group` with
`--dist loadgroup` for that: pytest 9.2 ignores the nodeid suffix xdist 3.8
uses to implement groups, so the tests silently spread over workers again.

The setup steps every job shares (mise-action installing the tools pinned in
`mise.toml`, the uv cache, `uv sync --locked`) live in the composite action
`.github/actions/setup-toolchain`. To bump uv, Node or pnpm, change `mise.toml`.

## Docs follow the tests

Domain docs live with the code: each member has a `README.md` whose **Tests**
section lists its test files and what they cover. The root `README.md` stays a
short overview that links to them. When a PR adds, removes or renames a test
file, or changes what one covers, update that member's Tests section in the
same PR. The same goes for behaviour a README describes.

`mise run docs:check` checks that each Tests section still names every test
file, and CI's lint job runs it. It leaves `composer-scrapers` out, because its
table marks the standard `test_<source>.py` / `_adapter` / `_fetch` files with ✓
rather than naming them. Check its table by eye when adding a source.

## Postgres-backed tests

The members in `postgres_members` (`mise.toml`) have tests that need a real
Postgres; CI runs them in a separate `test-postgres` job. They **skip silently**
when `COMPOSER_TEST_POSTGRES_URL` is unset, so `mise run test` passes without
Docker — which also means a broken Postgres path looks green locally unless you
run `mise run test:postgres`. That starts the compose service, or uses the
server `COMPOSER_TEST_POSTGRES_URL` names when it is set.

No Docker? Any Postgres 17 (what compose and CI run) with a `composers` database
owned by a `composers` role works the same way: point
`COMPOSER_TEST_POSTGRES_URL` at it
(`postgresql+psycopg://composers:composers@localhost:5433/composers` below). With the server binaries
installed (on Debian they sit in `/usr/lib/postgresql/17/bin`, not on `PATH`),
run as the `postgres` user: `initdb -U composers --auth=trust -D <dir>`, then
`pg_ctl -D <dir> -o '-p 5433' start`, then `createdb -h localhost -p 5433 -U
composers composers`.

The tests put silver and gold in separate schemas on this one server. In real
use gold has a server of its own (`docker compose up -d postgres-gold`, port
5434, `GOLD_DATABASE_URL`).

## Neo4j-backed tests

`composer-graph` and the consumer API's graph-backed connections tests need a
real Neo4j (to build the snapshot the API serves); CI runs them in a separate
`test-neo4j` job. They skip when
`COMPOSER_TEST_NEO4J_URL` is unset. **Each test empties the database it is
pointed at**, so don't point them at the `neo4j` service you loaded gold
into. Under xdist they take turns: the driver fixtures in `composer-graph` and
the consumer API's `graph` fixture hold `composer_graph.testing.exclusive_neo4j`
(a file lock keyed by the server URL) for the whole test, so a new
graph-backed test is safe as long as it reaches Neo4j through one of them.
`mise run test:neo4j` starts a throwaway container for them, or uses the server
`COMPOSER_TEST_NEO4J_URL` names when it is set.

The consumer API's `/v1/entities/{id}/connections` reads the snapshot
`composer-ingest export-neo4j` (or `make graph`) stores in gold's
`entity_connections`, not the graph itself, so production needs no Neo4j.
`promote` empties it: run `make graph` after every promote, or the endpoint
answers 503. The ranking depends on each node's reach (`times_performed`,
`performances`, `appearances`, `claim_degree`), which the loader stores
before the snapshot is taken.

## Schema changes

SQLite gets its schema from `create_all` and is rebuilt from bronze; Postgres
is migrated by Alembic. A drift test asserts the two agree, so a model change
without a revision fails CI. Autogenerate **against Postgres** — reflecting
SQLite compares `CHAR(32)` to the model's `Uuid` and proposes a bogus
`alter_column`:

```
docker compose up -d postgres
DATABASE_URL=postgresql+psycopg://composers:composers@localhost:5433/composers \
  uv run alembic revision --autogenerate -m "<what changed>"
uv run ruff format packages/composer-models/src/composer_models/migrations/versions
```

The `ruff format` is not optional: generated revisions routinely exceed the
110-column limit and `ruff format --check` is a CI job.

## Types, lint, format

`mise run typecheck` is pyright in strict mode over the whole workspace.
`mise run lint` is `ruff check`, `ruff format --check` and a drift check of the
frontend's `openapi.json` against the consumer API: after changing a route or a
response model, regenerate it with
`uv run python apps/frontend/scripts/dump_openapi.py > apps/frontend/openapi.json`.

## Dependency audit

`mise run audit` runs pip-audit over the pinned lock export.

This job can turn red with no code change: a newly published advisory fails
it on `main` and on every open PR at once. Bump just the affected package with
`uv lock --upgrade-package <name>`, re-run the audit, and land it as its own
`build(deps): ...` PR. If another PR is blocked meanwhile, cherry-pick the same
lock change into it; the cherry-pick adds nothing once the fix is on `main`.

## Frontend (only if `apps/frontend` changed)

`mise run frontend` runs its lint, format check, tests, `astro check`, build and
`pnpm audit`.

`format:check` (oxfmt) covers the Markdown files under `apps/frontend` too, so
editing `apps/frontend/README.md` counts as a frontend change. CI's frontend job
runs on every PR whatever it touches.

## Test-writing gotchas

- **Person-model training samples 3,000,000 random pairs.** Anything that calls
  `train()` or `estimate_prior()` (including `composer-ingest person-train`)
  takes a minute or more on a test corpus. Patching `U_SAMPLE_PAIRS` does
  nothing, because it is bound as a default argument when the module loads.
  Swap the function instead, so the real code still runs on a smaller sample:
  `monkeypatch.setattr(training, "sample_non_match_levels",
  functools.partial(sample_non_match_levels, pairs=20_000))`.
- **The automatic person labels need specific record shapes.**
  - `year_conflict` reads the `birth_years`/`death_years` sets, not
    `birth_year`, so a hand-built `PersonRecord` needs both.
  - `dates_corroborated` needs birth and death years backed by at least two
    distinct sources. Ingest the same name from two `FakeSource`s with different
    `name=`.
  - `alias_identity` compares normalized names, which keep word order. The
    alias "Louis van Beethoven" matches an entity labelled exactly that, not
    "Beethoven, Louis".
- **Property-based tests (Hypothesis) are derandomized in CI.** Hypothesis
  loads its built-in `ci` profile whenever `CI` is set (GitHub Actions sets
  it): a fixed seed, no deadline, no example database. CI therefore runs the
  same examples on every PR, so a property can't turn an unrelated PR red. A
  local run explores fresh random inputs each time and remembers failures in
  `.hypothesis/` (gitignored). When one finds a bug, pin the shrunk input as an
  `@example(...)` on the property so CI checks it from then on. Locally the
  default 200 ms deadline still applies and xdist makes timings jumpy, so give
  a property that calls slow code (difflib, the person model)
  `@settings(deadline=None)`. Keep properties to pure functions or a
  `tmp_path`: Hypothesis reruns a test body many times, and function-scoped
  fixtures are *not* reset between examples.

## Boy scout rule

Leave what you touch better than you found it. When a file you are changing
has a small defect next to your change (a stale doc line, a wrong comment, a
dead reference, a missing Tests-section entry), fix it in the same PR and say
so in the PR description. Keep it small and in files the PR already touches:
anything bigger, riskier, or in code the PR otherwise leaves alone goes into
an issue instead, with the numbers that show it, not into this PR.

## Commit messages and PR title

Both must follow [Conventional Commits](https://www.conventionalcommits.org/)
(`feat: ...`, `fix: ...`, `build(deps): ...`, etc.) — enforced by commitlint
(`commitlint.config.mjs`, extends `@commitlint/config-conventional`) on every
commit in the PR, and separately on the PR title itself. The repo
squash-merges, so **the PR title is what becomes the commit message on
`main`** — get the title right even if individual commits are messy.
