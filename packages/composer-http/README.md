# composer-http

The HTTP layer every scraper fetches through:

- `__init__.py` — the polite User-Agent (`new_client` takes the contact email, which
  the apps read from `SCRAPER_CONTACT_EMAIL`, and refuses to go without one), client
  construction, and retry with backoff that honours `Retry-After`. Every
  source shares `composer-ingest/0.1 (research; <contact>)`, except that a
  request to a Wikimedia host (`*.wikidata.org`, `*.wikipedia.org`,
  `*.wikimedia.org` and the other projects) goes out as
  `composer-ingest-bot/0.1 (research; <contact>) httpx/<version>`, the form
  [Wikimedia's User-Agent policy](https://foundation.wikimedia.org/wiki/Policy:Wikimedia_Foundation_User-Agent_Policy)
  asks of bots. `new_client` picks it per request, so an adapter that talks to
  both kinds of host (Classicapedia) is a bot only to Wikimedia. The shared one
  stays bot-free because a "bot" token can trip the firewalls of the commercial
  sites that use it. WDQS rate-limits per User-Agent and IP, so the bot one
  is its own rate-limit identity there.
- `deadline.py` — `DeadlineTransport`, which `new_client` installs: the client's
  `timeout` is also a total wall-clock deadline per request. httpx's own
  timeouts bound each socket operation, so a server trickling a byte at a time
  could hold a request for as long as it liked (#365); now every connect, write
  and read waits only for what is left of the deadline, and expiry raises an
  `httpx.TimeoutException` that is retried like any other transport error.
- `pacing.py` — `Pacer`: the pause between requests adapts to how the server
  answers. It backs off fast: it doubles on 429/502/503/504 and on timeouts, up
  to a 60 s ceiling. A `Retry-After` is not the new pace: `call_with_retries`
  waits it out once before the retry, and the pacer just doubles as for any
  pushback (as the pace, one `Retry-After: 120` held a Wikidata run at 60 s per
  request). It recovers just as fast: each streak of ten clean, fast responses
  halves a backed-off pause, down to the delay it started at, so 60 s is back to
  1 s within about sixty responses. Below that start it only creeps, one tenth of
  the start delay per streak, down to the adapter's floor (by default its own
  delay, so it never gets faster than it started). A response twice as slow as
  the average breaks the streak.
- `session.py` — `SourceSession`: one client per adapter run, the adaptive delay between
  network requests, the mirror rules, and tolerant `try_get_*` helpers.
- `pages.py` — the page mirror: a gzipped SQLite store (the apps put it at `PAGE_CACHE_PATH`)
  that serves a page again instead of refetching it, bounded by the adapter's
  cadence and keyed on a fingerprint of the request for POSTed queries.
- `testing.py` — `mock_session(handler)`, which scrapers test against instead
  of the network.

When to mirror and when not to is described in
[`composer-scrapers`](../composer-scrapers/README.md#adding-a-source).

## Tests

```sh
uv run --directory packages/composer-http pytest --rootdir . --cov=composer_http
```

| File | Covers |
| --- | --- |
| `test_http.py` | Retry and backoff (including `Retry-After`), the contact email requirement, the User-Agent (the bot-flagged Wikimedia one, which hosts count as Wikimedia, a request to Wikimedia getting it and any other host the shared one, a caller's own User-Agent left alone) and client options, and `get_text`/`get_json` retrying error statuses and undecodable bodies. |
| `test_deadline.py` | The total deadline, against a real local server trickling one byte every 0.3s under a 1s deadline: a trickled body, trickled headers and a `client.stream` body all fail at the deadline; each request gets a fresh one; `get_text` retries the expiry and a `SourceSession` carries on after it; httpx's per-read timeout still fires on its own. |
| `test_pacing.py` | The pacer: a streak shortens the pause by one step down to the floor, no floor means never faster but a backoff still recovers, pushback doubles up to the ceiling and restarts the streak, a backed-off pause halves per streak back to its start (60 s to 1 s in about sixty responses) but no lower, and a latency spike breaks the streak. Hypothesis properties over generated response histories: the pause never leaves its bounds; a clean response never slows it and pushback exactly doubles it (capped); a steady host buys at most one step of speed per streak below its start; and a steady host always brings the pace back to the floor (pinned: the 3-backoff Bärenreiter run that never recovered). |
| `test_session.py` | `SourceSession`: request spacing, adaptive pacing (speeding up to the floor, 429/5xx/timeouts doubling it, a `Retry-After` waited out once rather than kept as the pace and recovered from within fifty responses, 404s and mirror hits leaving it alone, the pace in the summary), mirror hits costing no pause, the validator keeping error pages out, max age, POST fingerprints, `try_get_text` noting the page it skips, JSON mirroring, the run summary, and closing the client. |
| `test_pages.py` | The page mirror: off without a path, hits and misses, replacement, persistence, a corrupt body or unusable file costing a refetch rather than the run, max age, request fingerprints, and upgrading a pre-fingerprint mirror in place. |
