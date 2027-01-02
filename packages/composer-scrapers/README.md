# composer-scrapers

The per-source adapters and `REGISTRY`, the name → adapter map that
`composer-ingest fetch <name>` and the admin API look scrapers up in. An adapter
only knows its source's protocol: it fetches and yields typed documents, and
everything after that (bucket, ingest, matching) is shared.

## Sources

| Source | What it reads | Cadence | Notes |
| --- | --- | --- | --- |
| `imslp` | IMSLP people API | yearly | [imslp](docs/imslp.md) |
| `imslp_works` | IMSLP work catalogue — all of it | yearly | [imslp](docs/imslp.md) |
| `imslp_recordings` | IMSLP's commercial recordings of the catalogue | yearly | [imslp](docs/imslp.md) |
| `wikidata` | every Wikidata item with occupation composer or conductor (Wikidata SPARQL; `query.OCCUPATIONS`, #453) | yearly | genres (P136) and movements (P135) are claimed with their QID, which their entities are keyed on; each record lists the person's family and given names (P734/P735, best rank, numbered by P1545 where Wikidata numbers them) in `raw["family_names"]`/`raw["given_names"]`, which the warehouse splits the surname with ([People names](../composer-warehouse/README.md#people-names)), fetched by two queries of their own per page so the other mirrored answers stay valid; each record claims the professions it was enumerated by; composers are paged first, so adding an occupation appends batches and keeps the composer batches' mirrored answers |
| `wikidata_performers` | every Wikidata musician who carries a name in `PERFORMER_NAMES_PATH`, the people our concerts and recordings credit | yearly | run `composer-ingest performer-names` first; the `wikidata` record plus `performs_as` claims; see below |
| `wikidata_places` | every place a Wikidata composer was born, died or held citizenship in, then the places containing those | yearly | place records with `place_type`, `located_in`, `in_country`, coordinates, GeoNames id and ISO 3166 code; see [`composer-warehouse`](../composer-warehouse/README.md#places) |
| `wikidata_works` | every Wikidata work with a date of first performance (P1191) and a composer, with its premiere place (P4647) | yearly | work mentions carrying `raw["premiere"]`, which fills `Work.premiere_date` |
| `wikidata_genres` | every genre and movement the composers are tagged with, and their `subclass of` (P279) ancestors | yearly | `subclass_of` claims make the hierarchy; parents outside music genre / art or cultural movement are dropped, and the walk stops after 15 levels; a seed left with no parent climbs through its same-named `different from` (P1889) music item instead (the dance "waltz" → the genre "waltz"), and a musical form (P31 musical form / type of composition) gets a `genre_type` claim |
| `wikidata_ensembles` | every Wikidata orchestra (Q42998), choir (Q131186), string quartet (Q207338), chamber ensemble (Q9390516, Q19191604) and opera company (Q20819922), subclasses included, plus the plain musical groups (Q215380, Q2088357) with a classical genre or name, with their names in the sources' languages, headquarters city, MusicBrainz id and the groups they are part of | yearly | the anchors `anchor-ensembles` folds name-keyed ensembles onto; see below |
| `wikidata_venues` | every Wikidata concert hall, opera house and performance hall, and the theatres, performing arts buildings and arts centres with a Wikipedia article | yearly | `venue` records with every name, `venue_type`, city (`based_in`), the building a hall is in (`part_of`) and coordinates; `raw["areas"]` names every area around it, for matching concert venues (#348) |
| `wikidata_catalogue` | every Wikidata work with a composer and a catalogue code (a P528 value qualified by P972), with its MusicBrainz work ids (P435), ISWCs (P1827) and the works it is part of (P361) | yearly | work mentions the warehouse matches on their QID and catalogue numbers; P361 becomes a `part_of` work link |
| `wikidata_instrumentation` | every Wikidata work with a composer and an instrumentation (P870, deprecated statements left out), with each statement's quantity (P1114) and role (P3831) | yearly | a work mention matched on its QID and a `work` entity with `written_for`/`includes_instrument` claims; the parts and their counts in `raw["instrumentation"]`; see below |
| `openopus` | Open Opus work catalogue | yearly | |
| `classicalmusiconline` | classical-music-online.net composer catalogue and works | yearly | two levels: 26 index pages, then ~11.6k composer pages (a couple of hours); `--max-pages` caps the composer pages |
| `classicapedia` | Classicapedia biographies, teacher and pupil links, works, venues and orchestras | yearly | lower-trust; ~22.8k pages (about 6.5 hours); venues and orchestras pinned through their Wikipedia article; [classicapedia](docs/classicapedia.md) |
| `classicfm` | composer and artist name lists from classicfm.com | yearly | |
| `musiclineage` | Music Lineage API: ~2.6k musicians and their teacher links | yearly | lower-trust; ~165 requests (about 3 minutes); musicians pinned to Wikidata through the Wikipedia articles they link; [musiclineage](docs/musiclineage.md) |
| `harant` | World Composers (harant.co.uk): ~50k composers, their dates, birth and death places and other names | yearly | lower-trust; 26 letter pages (about a minute); cp1252 decoded by hand; [harant](docs/harant.md) |
| `pianist_genealogy` | Pianist Genealogy: ~5.5k pianists, their dates, teachers and teaching posts | yearly | a walk over `SelectedPianist.aspx?ID=` (about 1.5 hours); teacher links matched on the teacher's own name fields; [pianist_genealogy](docs/pianist_genealogy.md) |
| `concertgebouw_archive` | Concertgebouworkest concert archive | static | |
| `rco` | Royal Concertgebouw Orchestra live calendar | yearly | |
| `nyphil` | New York Philharmonic performance history (Kaggle dataset) | static | |
| `berlinphil` | Berliner Philharmoniker Digital Concert Hall archive | static | |
| `wienerphil` | Vienna Philharmonic concert archive | static | |
| `carnegiehall` | Carnegie Hall performance history: concerts and recitals since 1891 | yearly | one CC0 download (about 30 seconds); without the concerts `nyphil`, `wienerphil` and `concertgebouw_archive` already hold; [carnegiehall](docs/carnegiehall.md) |
| `felixmeritis` | Felix Meritis, Amsterdam: the society's concert programmes, 1832–1889 | static | one CC0 download (a few seconds); [felixmeritis](docs/felixmeritis.md) |
| `stockholm` | Stockholm Concert Database: the city's concerts in every tenth year, 1848–1908 | static | one CC BY 4.0 download (a few seconds), so publishing its concerts asks for attribution; [stockholm](docs/stockholm.md) |
| `laphil` | Los Angeles Philharmonic concert programmes | yearly | a walk over the event and person pages, seeded from the home page: robots.txt disallows the files `sitemap.xml` indexes |
| `roh` | Royal Opera House Collections performance database | static | [roh](docs/roh.md) |
| `decca` | Decca Classics recorded catalogue | yearly | reads Universal Music's GraphQL API (shared with `dg`, in `universal/`); [dg](docs/dg.md) |
| `dg` | Deutsche Grammophon recorded catalogue: the ~5.4k product families Decca's sitemap does not list | yearly | same API and code as `decca`; ~1.3k requests (about 3.5 hours); [dg](docs/dg.md) |
| `harmoniamundi` | harmonia mundi label catalogue | yearly | [harmoniamundi](docs/harmoniamundi.md) |
| `boosey` | Boosey & Hawkes work catalogue | yearly | [boosey](docs/boosey.md) |
| `baerenreiter` | Bärenreiter editions and instrumentation | yearly | [baerenreiter](docs/baerenreiter.md) |
| `henle` | G. Henle Urtext editions and difficulty | yearly | [henle](docs/henle.md) |

The cadence decides when a source is *due* again in the admin API and how long
its page mirror serves a page (see below). `static` is for archives of things
already given: scraped once, re-run on demand.

A Wikidata date is stored at the precision Wikidata gives it: `1756-01-27`,
`1810-03` or `1756`. A birth, death or premiere known only to the decade or
century is left out, because Wikidata writes "20th century" as 2000 and a bare
`2000` would read as a birth in that year (#565). The bronze records don't hold
the precision, so records fetched before this rule keep the wrong year until
`fetch wikidata` runs again; loading that replaces the wrong claims.

The Wikidata adapters ask for up to 500 items a page and mirror each answer
under its query text. The pages are cut at places the items themselves decide
(`pages` in `wikidata/query.py`), not every 500 items: one person more or less
then changes one page instead of every page after it, and only that page is
asked again (#528). Pages are about 80% full for it.

`wikidata_ensembles` is paged like `wikidata`: three live id queries, then a
mirrored detail query and a mirrored multi-valued query per page, the
detail page checked for coverage. The id queries are the population classes'
instances (about 10,700), the direct instances of musical group or musical
ensemble with a genre under classical music, opera or choral music (about
580: the London and Royal Philharmonic, the Budapest Symphony are typed only
that way), and the ones whose label or alias carries a name cue such as
`Orchestra`, `Philharmoniker`, `Chor` or `Quartet` and that have no genre
outside those trees but "art music" (about 1,600, found through the search
index: a label scan over all 115,000 musical groups times out). A musical
group with a non-classical genre, and every subclass of musical group (rock
band, boy band, ...), stays out. The cues are `CLASSICAL_NAME_CUES` in
`composer_schema.kinds`, the list the name typer reads too. Each id query must
answer at least about half its live count, and every search in the name query
must return as many items as it reports hits (the search service answers a
failed search with an empty 200, and its continuation now and then drops an
item; that query is asked up to four times); otherwise the run fails rather
than let `anchor-ensembles` unlink a missing slice. Each ensemble record
carries an `ensemble_type` (from its class: chamber ensemble over choir over
orchestra over opera company; else from name cues such as `Quartet`, `Chor`
or `Zenekar` in its label, then in its other names; else `other`), a
`based_in` city (the headquarters if it is a settlement, else the
headquarters' P131) pinned to the city's QID, an `also_known_as` per label and
alias in English, `mul`, German, French, Italian, Dutch, Spanish, Czech,
Swedish, Danish, Polish and Hungarian, and `part_of` only towards another
ensemble in the population. An item with no English or `mul` label is named by
its label in the first of those languages it has one in; only an item with no
label in any of them is skipped.

`wikidata_performers` is driven by names, not by an occupation: Wikidata has
hundreds of thousands of pianists and singers, and most are credited by no
source here. `composer-ingest performer-names` writes the names of everyone
silver credits with a concert or recording under a name alone, and the adapter
asks for the people carrying each as a label or alias (100 names per query, in
English, `mul`, German, French and Dutch). It keeps every one whose occupation
is a kind of musician (Q639669), so two namesakes both arrive and the warehouse
can tell that the name is shared. Their records are fetched with `wikidata`'s own
page queries, plus one for what they play or sing: occupation (P106, read as
an instrument through `performers.PLAYS`), instrument (P1303) and voice type
(P412). A birth or death date known only to the decade or century is left out.
About 43,000 names took 20 minutes and found 21,644 musicians (2026-12). Fetch it again after loading a new
concert or recording source, with a fresh name list.

`wikidata_instrumentation` is paged like `wikidata_catalogue`. Each P870 value
is read by its item's label through the shared category table
(`composer_schema.instrumentation`), so Wikidata's "cello" and Bärenreiter's
"Violoncello" are one `instrumentation` entity; a label the table does not know
claims nothing, keeps its QID in `raw["instrumentation"]["unmatched"]`, and is
counted in the fetch log so the table can grow. Wikidata does not say what a
work is *for* as against what it *includes*, so that is read from the list's
shape: an ensemble (`ENSEMBLES`: orchestra, choir, string quartet, …) and an
instrument with a solo role are `written_for`; the other instruments are
`written_for` only in a short list of forces ("violin, piano"; "violin,
orchestra"), and only `includes_instrument` once the list carries a count, an
orchestral section ("string section") or more than four instruments, which is
an orchestra's parts: Brahms's Second is not a work for flute.

### The Wikidata query service

Every `wikidata*` source posts SPARQL to v2 of the Wikidata Query Service
(`https://query-next.wikidata.org/sparql`, QLever). Wikimedia is retiring v1
(`https://query.wikidata.org/sparql`, Blazegraph): it may get slower from
February 2027 and stops after June 2027 (#520). Until then the queries run on
both, and `WIKIDATA_SPARQL_URL` points the sources back at v1, or at any other
endpoint. To fetch the first page of every source from one:

```bash
COMPOSER_TEST_WIKIDATA_URL=https://query.wikidata.org/sparql mise run test:wikidata
```

What differs on v2:

- It has no `SERVICE wikibase:mwapi`, so `wikidata_ensembles` searches names
  through the search API itself (`www.wikidata.org/w/api.php`).
- It writes a point as `POINT(16.372500 48.208333)` where v1 writes
  `Point(16.3725 48.208333333)`. Both are read, to six decimals.
- It answers letters outside Unicode's basic plane (Gothic, for one) with
  replacement characters. Such a label or alias is left out.
- A `FILTER` on labels in a `UNION` branch runs over every label on Wikidata
  unless the branch itself binds the items with `VALUES`.
- `hint:Query` does nothing there. The queries that carry it are ordered by hand
  for Blazegraph's planner, and keep it for as long as v1 runs.
- The mirror is keyed by endpoint, so the first fetch from another one asks
  everything again.

## Adding a source

Every source has the same shape. Create a package
`src/composer_scrapers/<name>/` with:

- `fetch.py` — URLs and the requests themselves, as functions of a
  `composer_http.SourceSession`. No client construction, no `time.sleep`, no
  cache handling: the session owns all three.
- one parse module per view — pure functions from a fetched body to records.
- `__init__.py` — a subclass of `HttpSourceAdapter` declaring identity, cadence
  and manners, with `scrape(session, max_pages)` gluing the two together.

```python
from collections.abc import Iterator
from datetime import UTC, datetime

from composer_http import SourceSession
from composer_scrapers import EntityDocument, HttpSourceAdapter, RefreshCadence, SourceClaim

from .fetch import fetch_index, fetch_person


class MyAdapter(HttpSourceAdapter[EntityDocument]):
    name = "mysource"
    base_url = "https://example.com"
    cadence = RefreshCadence.YEARLY  # STATIC for an archive of things already given
    request_delay_s = 0.5  # between network requests; mirror hits are free
    min_request_delay_s = 0.1  # optional: how fast the adaptive pace may go
    follow_redirects = True  # also: timeout_s, headers

    def scrape(self, session: SourceSession, max_pages: int | None = None) -> Iterator[EntityDocument]:
        ingested_at = datetime.now(UTC)
        for row in fetch_index(session)[:max_pages]:  # live: how a re-run sees growth
            page = fetch_person(session, row.url)  # mirrored, tolerant of a 404
            ...
            yield EntityDocument(
                id=row.id,
                url=row.url,
                source_name=self.name,
                ingested_at=ingested_at,
                name=row.name,
                claims=(SourceClaim("has_profession", "profession", "composer"),),
            )
```

The pause between requests adapts to how the host answers
(`composer_http.pacing`): it doubles on 429/5xx and timeouts (a `Retry-After` is
waited out once before the retry, not kept as the pace), and
shrinks while responses come back clean and fast, but only down to
`min_request_delay_s`. Leave that unset (the pause then never drops below
`request_delay_s`) when robots.txt sets a crawl-delay or the delay is an
agreement with the host, as for ROH, IMSLP and LA Phil.

with `fetch.py` along the lines of:

```python
def fetch_index(session: SourceSession) -> str:
    return session.get_text(INDEX_URL, label="index")  # never mirrored


def fetch_person(session: SourceSession, url: str) -> str | None:
    return session.try_get_text(url, label=url, mirror=True)
```

**The page mirror.** `mirror=True` keeps a fetched page in `PAGE_CACHE_PATH`
(SQLite, gzipped), so a sweep of thousands of detail pages is paid once and an
interrupted run resumes. Two things decide whether a mirrored page is served:

- **its age, against the adapter's cadence** — a `yearly` source refetches once a
  year has passed, which is exactly when it becomes due; a `static` source keeps
  its mirror forever;
- **the request that produced it** — a POSTed query (GraphQL, SPARQL) is mirrored
  through `session.mirrored(...)`/`session.store(...)` with a
  `request_fingerprint` of the query, so editing the query in code is a miss.

Mirror detail pages; never mirror what *enumerates* the source (an index, a
listing, a sitemap) or a re-run would never see new records. Pass `valid=` to
keep error pages served with a 200 out of the mirror. `PAGE_CACHE_ENABLED=false`
bypasses it for a run; deleting the file is the hard reset. The mirror itself
lives in [`composer-http`](../composer-http/README.md).

Every document inherits the `ScrapedDocument` base: `id` (source-local identifier),
`url`, `source_name`, `ingested_at` (UTC timestamp set at fetch time), and an
optional keyword-only `language`: set it only when the source states the
language of the name or title (the Wikidata adapters pass on each label's
language tag), never from the page's language. Use
`EntityDocument` for named entities (people, places, …) and `WorkMentionDocument`
for concert-programme entries (a `(composer, title)` pair) — a source yielding both
subclasses `HttpSourceAdapter[EntityDocument | WorkMentionDocument]`. Attach typed
assertions to an entity as `SourceClaim`s in `EntityDocument.claims`.

Then add an instance to `REGISTRY` in `composer_scrapers/__init__.py`, and give
the source the three test files described below. Test against
`composer_http.testing.mock_session(handler)` rather than the network.

A registered adapter describes its source; to fetch, an app passes it through
`configured(adapter, FetchOptions(...))`, which hands over the contact email,
the page mirror's path and the performer names file. Adapters never read the
settings. Tests use `composer_scrapers.testing.TEST_OPTIONS`.

## Tests

```sh
uv run --directory packages/composer-scrapers pytest --rootdir . --cov=composer_scrapers
```

No network: every request goes to a `mock_session` handler or a fixture page.

Every claim an adapter builds during a test is checked against the claim
vocabulary in [`composer_schema.ontology`](../composer-schema/README.md) (an
autouse fixture in `conftest.py`). A new predicate fails the suite until it is
added there with its meaning. Only test-covered paths are checked, and the check
does not run in production, so replaying old bronze never trips it.

Most sources are tested in three layers, one file each:

- **parse** (`test_<source>.py`) — the pure functions from a fetched body to
  records: names, dates, claims, what is skipped.
- **adapter** (`test_<source>_adapter.py`) — the documents `scrape()` yields
  over a fake source: which records become entities or work mentions, their
  claims and ids, `max_pages`, and registration in `REGISTRY`.
- **fetch** (`test_<source>_fetch.py`) — the HTTP layer: URLs, pagination,
  retries, and which requests are mirrored.

| Source | parse | adapter | fetch |
| --- | --- | --- | --- |
| `baerenreiter` | `test_baerenreiter.py`, `test_baerenreiter_instrumentation.py` | ✓ | ✓ |
| `berlinphil` | ✓ | — | ✓ |
| `boosey` | ✓ | ✓ | ✓ |
| `carnegiehall` | ✓ (nodes built by `carnegiehall_release.py`) | ✓ | ✓ |
| `classicalmusiconline` | `test_classicalmusiconline.py` covers all three | | |
| `classicapedia` | ✓ | ✓ | ✓ |
| `classicfm` | ✓ | ✓ | ✓ |
| `concertgebouw_archive` | `test_concertgebouw.py` | — | `test_concertgebouw_fetch.py` |
| `decca` | ✓ (the shared `universal/` reading) | ✓ | ✓ (the shared GraphQL layer) |
| `dg` | `test_dg.py` (the DG host's URLs and sitemap) | ✓ (Decca's families left out) | ✓ (its own sitemap and mirror keys) |
| `felixmeritis` | ✓ (a dump built by `felixmeritis_dump.py`: its rows, the Dutch titles, works and people) | ✓ | ✓ |
| `harant` | ✓ (pages built by `harant_pages.py`, dates also as properties) | ✓ | ✓ |
| `harmoniamundi` | ✓ | ✓ | ✓ |
| `henle` | ✓ | ✓ | ✓ |
| `imslp` | `test_imslp.py` covers the paging fetch and records | | |
| `imslp_recordings` | ✓ | ✓ | ✓ |
| `imslp_works` | ✓ | ✓ | ✓ |
| `laphil` | ✓ | ✓ | ✓ |
| `musiclineage` | ✓ | ✓ | ✓ |
| `nyphil` | `test_nyphil.py` (aggregation into records and mentions, bracketed spellings read as the name with the ASCII form as alias) | — | — |
| `openopus` | `test_openopus.py` covers all three | | |
| `pianist_genealogy` | ✓ (pages built by `pianist_genealogy_pages.py`) | ✓ | ✓ |
| `rco` | ✓ | — | `test_rco_fetch.py` (calendar slugs only) |
| `roh` | ✓ | ✓ | ✓ |
| `stockholm` | ✓ (tables in `stockholm_tables.py`: the Swedish titles, works and people), `test_stockholm_access.py` (reading an Access file, over files `access_file.py` writes) | ✓ | ✓ |
| `wienerphil` | `test_wienerphil.py`, `test_wienerphil_details.py` | ✓ | ✓ |
| `wikidata` | `test_wikidata.py` covers all three, including the SPARQL mirror, dates at their recorded precision (vaguer than a year left out), QID-pinned place claims, the family and given names (ordered, unlabelled and unknown-value names left out, no label query for a page without names, in the raw record and not as claims, carried through a fetch), and the composer + conductor population (composers paged first, pages that keep their cuts when the population changes, one id query per occupation, an empty occupation failing the run, professions claimed per record) | | |
| `wikidata_places` | `test_wikidata_places.py` covers all three: type precedence, parent rounds, coordinates as either version of the query service writes them | | |
| `wikidata_performers` | `test_wikidata_performers.py` covers all three: every musical namesake kept and others dropped, instruments and voices from the three properties, professions, name batches and `max_pages`, the mirror, reading the name file and what a missing file or setting says, escaping, empty answers failing the run | | |
| `wikidata_works` | `test_wikidata_works.py` covers all three, including premiere dates at their recorded precision | | |
| `wikidata_genres` | `test_wikidata_genres.py` covers all three: seeds, paging, cycles, the class filter, the depth cap, `max_pages`, the mirror, counterparts for stranded seeds (same name or name + "music", of the kind, already kept or fetched, a classless kept parent still stranding a seed, asked only for stranded seeds), the musical-form claim, the label's language | | |
| `wikidata_ensembles` | `test_wikidata_ensembles.py` covers all three, including the mirror, the union of the three id queries and their floors, the name searches (every page, a stable order, a short or refused one asked again), the musical-group signals, typing from every name and the label fallback for items with no English label | | |
| `wikidata_venues` | `test_wikidata_venues.py` covers all three: names, type, building and coordinates, the choice of city (best known, a municipality's own city, London's boroughs, a settlement where there is no city), the id floors | | |
| `wikidata_catalogue` | `test_wikidata_catalogue.py` covers all three, including a P528 statement with no value and the catalogues' short names | | |
| `wikidata_instrumentation` | `test_wikidata_instrumentation.py` covers all three: a symphony's parts with counts only included, a concerto's soloist and orchestra, a soloist role, a short list of forces, an ensemble and its members, combination categories, the three parts-list signals, unknown labels kept, quantities, collaborations, unnameable works | | |

`test_titles.py` covers the title helpers `felixmeritis` and `stockholm` share, and
`test_operas.py` the opera names they both put into one form.
`test_base.py` covers what every source shares: the session carries the
adapter's manners (including its pacing floor), the mirror's lifetime follows the cadence and its place
the options, no session opens without a contact email, `configured` leaves the registry alone, every
`REGISTRY` entry has the same shape, and the User-Agent: every `wikidata*` source identifies as a
bot to Wikimedia, Classicapedia does so only on its Wikipedia and Wikidata requests, and a
non-Wikimedia source (IMSLP) keeps the shared one.

`test_wikidata_language.py` covers the label language every Wikidata adapter
passes on: `en` and `mul` labels, none for an echoed QID, a place keeping the
language of the label it kept, and an ensemble named from another language
(`de`) carrying that language. The genre walk's is in `test_wikidata_genres.py`.

`test_wikidata_work_pages.py` covers the paging `wikidata_works`, `wikidata_catalogue`
and `wikidata_instrumentation` share: ids in numeric order, every work of a batch
required back, and no works at all failing the run. It also checks that every
Wikidata source queries the endpoint `WIKIDATA_SPARQL_URL` names.

`test_wikidata_live.py` fetches each Wikidata source's first page from the real
query service, which is the only way to see a query it refuses. It skips unless
`COMPOSER_TEST_WIKIDATA_URL` is set: run `mise run test:wikidata`, with
`SCRAPER_CONTACT_EMAIL` set. `.github/workflows/wikidata-live.yml` runs it weekly,
and by hand against another endpoint.

`test_wikidata_query_shapes.py` guards the SPARQL text of every Wikidata
adapter, which the fake WDQS above never runs: no id query walks
`?item wdt:P31/wdt:P279* ?class` with `?item` unbound (it times out live), and
no `UNION` branch holds a `|` property path (Blazegraph fails it with a 500).
`test_wikidata.py` adds one for the names query: it reads best-rank statements
and leaves the label service to a query of its own (joined to the statement
rows it took 44s on a 500-item page and 504'd as a subquery, live).

A — marks a layer with no test file. For `berlinphil`, `nyphil` and `rco` that
means nothing exercises `scrape()` end to end, nor `rco`'s concert-detail
paging; `concertgebouw_archive`'s adapter is covered only through its fetch
tests.
