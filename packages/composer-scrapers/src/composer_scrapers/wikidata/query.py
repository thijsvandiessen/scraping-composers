"""SPARQL access to the Wikidata Query Service.

The population is every holder of one of ``OCCUPATIONS``: composers, and
conductors so the conductor credits of concert and recording sources have an
item to resolve to (#453). Its id list is fetched up front, one cheap query per
occupation (~15s for the composers, under a second for the conductors), and the
detail query then runs over batches of those ids bound
with VALUES. Paging on the server was tried and removed: keyset paging only
works if the ORDER BY and the seek FILTER agree on an order, and on WDQS they
do not. ``ORDER BY ?item`` is not lexicographic -- Q0-Q255 are inlined as byte
IVs and lead every result set (they even survive a
``FILTER(STR(?item) > STR(wd:Q101424951))`` that should exclude them), and a
QID that is a strict prefix of another sorts *after* it (Q7294 comes back
behind Q7294821). A STR()-based cursor consequently leapt to wd:Q255 on the
first page and skipped 55% of the population, Bach and Brahms included; see
issue #181. Driving the batches from a client-side id list drops the cursor
entirely and makes coverage checkable: every id bound in a VALUES block must
come back, and ``_fetch_page`` fails the run if one does not.

Each page's detail is three queries -- single-valued fields, multi-valued
fields, person-to-person relations -- followed by a cheap VALUES query for
per-item popularity metrics (sitelink/statement/identifier counts and the P86
backlink count), two for the family and given names (P734/P735, see
``NAMES_QUERY``), and two for the schools (P69/P108, see ``SCHOOLING_QUERY``). All
queries go via POST (responses bypass the WDQS edge cache, and large VALUES
blocks would exceed URL length limits as GET parameters).

The id list is the enumerator and always runs live. Each batch's detail,
multi-valued, relations, metrics, names and schools answers are mirrored under a digest
of the query text, so a batch is only re-asked once the cadence has passed — or
once the query itself is edited, which changes the digest. That is why a new
field gets a query of its own rather than a line in an existing one: editing
QUERY re-asks every page of a fetch that takes half a day. It is also why the
batches are cut by :func:`pages` rather than by position: a person added to the
population then changes one batch, not all the ones after it (#528). A detail answer
missing any bound item is never mirrored (see :func:`_fetch_page`).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from hashlib import blake2b
from itertools import groupby
from typing import Any

import httpx
from composer_http import SourceSession, call_with_retries, request_fingerprint

from .parse import METRICS, RELATIONS, SCHOOLING, entity_qid, format_time, label, literal

log = logging.getLogger(__name__)

#: Where queries go unless ``WIKIDATA_SPARQL_URL`` names another endpoint: v2 of
#: the service (QLever). v1 (Blazegraph) stops after June 2027; the README says
#: how the two differ (#520).
SPARQL_URL = "https://query-next.wikidata.org/sparql"
#: The most items one page asks for (see :func:`pages`).
PAGE_SIZE = 500
REQUEST_DELAY_S = 1.0
#: A 500-item detail query is slow to build server-side. This bounds the whole
#: request (``new_client`` makes it a total deadline), not just each read.
TIMEOUT_S = 90.0
# 5 attempts back off 2+4+8+16s — long enough to ride out a laptop
# sleep/wake network blip, not just a WDQS hiccup
RETRIES = 5

# Label languages, in fallback order. "mul" is Wikidata's language-agnostic
# label: a name spelled the same across languages lives there rather than being
# repeated per language, and names are being migrated to it -- Q254 has only a
# mul label now, so asking for "en" alone gets "Q254" echoed back and drops
# Mozart from the dataset entirely. Only these two: any real language would
# store, say, a German name as though it were the English one.
LABEL_LANGUAGES = "en,mul"

#: Occupation (P106) -> the profession its holders are claimed as, in the
#: order the population is paged. Composers come first and each later
#: occupation adds only the holders not already in, on pages of its own, so
#: adding one leaves every earlier page, and its mirrored answers, as it was.
#: Conductors, not instrumentalists or singers: 28k items, half of them
#: composers already, against hundreds of thousands of mostly pop pianists and
#: singers no source credits (#453).
OCCUPATIONS: dict[str, str] = {
    "Q36834": "composer",
    "Q158852": "conductor",
}

# One occupation's holders. Cheap because it touches only the occupation index:
# no OPTIONAL joins, no label service, no ORDER BY. One query per occupation,
# not one binding them all with VALUES: that answer carries the occupation on
# every row, and for composers plus conductors WDQS cut it off mid-stream at
# its 60s cap (32MB, live, 2026-11).
ID_QUERY = """\
SELECT ?item WHERE {{ ?item wdt:P106 wd:{occupation} . }}
"""

# The single-valued fields, plus the label. Each item contributes a handful of
# rows here: the truthy date/place/id properties have one best value apiece.
# Places are returned as items as well as labels, so their claims can be pinned
# to the QID (see ``_PINNED_KINDS`` in ``parse``).
QUERY = """\
SELECT ?item ?itemLabel ?birth ?birthPrecision ?death ?deathPrecision
       ?birthPlace ?birthPlaceLabel ?deathPlace ?deathPlaceLabel ?musicbrainz
WHERE {{
  VALUES ?item {{ {values} }}
  # Take the truthy (best-rank) date via wdt:, then join the statement value
  # node carrying that same value to read its precision. Wikidata pads unknown
  # components to 01, so without timePrecision a year-only birth is
  # indistinguishable from 1 January. Matching the value node by ?birth keeps
  # truthy semantics -- p:/psv: alone also returns deprecated/lower-rank
  # statements (Beethoven has three P569 values) -- and an "unknown value" date
  # has no timeValue to match, so it drops out instead of leaking a blank node.
  OPTIONAL {{ ?item wdt:P569 ?birth .
              ?item p:P569/psv:P569
                [ wikibase:timeValue ?birth ; wikibase:timePrecision ?birthPrecision ] . }}
  OPTIONAL {{ ?item wdt:P570 ?death .
              ?item p:P570/psv:P570
                [ wikibase:timeValue ?death ; wikibase:timePrecision ?deathPrecision ] . }}
  OPTIONAL {{ ?item wdt:P19 ?birthPlace . }}
  OPTIONAL {{ ?item wdt:P20 ?deathPlace . }}
  OPTIONAL {{ ?item wdt:P434 ?musicbrainz . }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "{languages}" . }}
}}
"""

# The multi-valued fields, one per row via UNION rather than side-by-side
# OPTIONALs. OPTIONALs multiply: a well-documented composer has hundreds of
# altLabels (every language) times a dozen genres times several countries, and
# the cross product ran to tens of thousands of rows per item -- 57MB of JSON
# that WDQS truncates mid-stream at its 60s cap. UNION adds instead of
# multiplies, so a page costs the sum of the values, not the product. Each row
# binds exactly one of the four properties (a country, genre or movement as
# item and label); ``_fold_rows`` reads whichever is present, so these rows
# concatenate onto the QUERY rows above. The items are what the claims are
# pinned to: see ``_PINNED_KINDS`` and ``ITEM_FIELDS`` in ``parse``.
MULTI_QUERY = """\
SELECT ?item ?country ?countryLabel ?genre ?genreLabel ?movement ?movementLabel ?alias
WHERE {{
  VALUES ?item {{ {values} }}
  {{ ?item wdt:P27 ?country . }}
  UNION {{ ?item wdt:P136 ?genre . }}
  UNION {{ ?item wdt:P135 ?movement . }}
  UNION {{ ?item skos:altLabel ?alias . }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "{languages}" . }}
}}
"""

# Person-to-person relations (teachers, students, influences, family), one row
# per edge. The property is bound by VALUES rather than one UNION branch each,
# so ``RELATIONS`` in ``parse`` is the single list of what is asked for. The
# other end must itself be a human: P737 "influenced by" also points at
# movements and works, and those are not person entities. ?other is returned
# as well as its label so the claim can carry the QID -- see
# ``SourceClaim.object_wikidata_id``. Unlike the user-facing lineage queries
# this has no genre filter: P136 is sparse, and the composer population is
# already the filter.
RELATIONS_QUERY = """\
SELECT ?item ?relation ?other ?otherLabel
WHERE {{
  VALUES ?item {{ {values} }}
  VALUES ?relation {{ {relations} }}
  ?item ?relation ?other .
  ?other wdt:P31 wd:Q5 .
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "{languages}" . }}
}}
"""

# Per-item popularity metrics: Wikidata precomputes sitelink/statement/
# identifier counts as single-valued triples, and the P86 backlink count
# (works naming the item as composer) proxies how much the composer is
# played/recorded. Joining these into the paged QUERY above times out the
# query planner, so they are fetched per page via their own VALUES query.
METRICS_QUERY = """\
SELECT ?item ?sitelinks ?statements ?identifiers (COUNT(?work) AS ?works)
WHERE {{
  VALUES ?item {{ {values} }}
  ?item wikibase:sitelinks ?sitelinks ;
        wikibase:statements ?statements ;
        wikibase:identifiers ?identifiers .
  OPTIONAL {{ ?work wdt:P86 ?item . }}
}}
GROUP BY ?item ?sitelinks ?statements ?identifiers
"""

# Family names (P734) and given names (P735), one row per statement via UNION,
# with the series ordinal (P1545) that numbers several of them ("Johann" 1,
# "Sebastian" 2). Statements rather than wdt:, to reach the qualifier;
# ``wikibase:BestRank`` keeps the truthy ones, as wdt: would. No label service:
# joined to these statement rows it took 44s on the first page and 504'd as a
# subquery (live, 2026-12), against 3s without it. The labels come from
# NAME_LABELS_QUERY instead, over the page's distinct name items.
NAMES_QUERY = """\
SELECT ?item ?part ?name ?ordinal
WHERE {{
  VALUES ?item {{ {values} }}
  {{ ?item p:P734 ?statement . ?statement ps:P734 ?name ; a wikibase:BestRank . BIND("family" AS ?part) }}
  UNION
  {{ ?item p:P735 ?statement . ?statement ps:P735 ?name ; a wikibase:BestRank . BIND("given" AS ?part) }}
  OPTIONAL {{ ?statement pq:P1545 ?ordinal . }}
}}
"""

# The labels of a page's family and given name items ("van Beethoven", "Tan"),
# one row per item: about 3s for the ~900 name items of the first page.
NAME_LABELS_QUERY = """\
SELECT ?item ?itemLabel
WHERE {{
  VALUES ?item {{ {values} }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "{languages}" . }}
}}
"""

# Where a person studied (P69) and was employed (P108), one row per statement,
# with the years and the subject (P812, "academic major"). Every employer comes
# back, an orchestra as much as a conservatory: SCHOOLS_QUERY says which are
# schools. Asked in one, v1 of the service timed out on a 500-item page (live,
# 2027-01); in two, both versions answer.
SCHOOLING_QUERY = """\
SELECT ?item ?relation ?statement ?school ?start ?startPrecision ?end ?endPrecision ?subject
WHERE {{
  VALUES ?item {{ {values} }}
  {{ ?item p:P69 ?statement . ?statement ps:P69 ?school ; a wikibase:BestRank . BIND("P69" AS ?relation) }}
  UNION
  {{ ?item p:P108 ?statement . ?statement ps:P108 ?school ; a wikibase:BestRank . BIND("P108" AS ?relation) }}
  OPTIONAL {{ ?statement pqv:P580 [ wikibase:timeValue ?start ; wikibase:timePrecision ?startPrecision ] . }}
  OPTIONAL {{ ?statement pqv:P582 [ wikibase:timeValue ?end ; wikibase:timePrecision ?endPrecision ] . }}
  OPTIONAL {{ ?statement pq:P812 ?subject . }}
}}
"""

# The kinds of school a claim is made for: conservatory, music school, and any
# university or other institution of higher education. Not a high school, and not
# an employer such as the BBC.
SCHOOL_CLASSES = ("Q184644", "Q1021290", "Q38723", "Q3918")

# Which of a page's P69 and P108 items are of SCHOOL_CLASSES, with their labels.
SCHOOLS_QUERY = """\
SELECT DISTINCT ?item ?itemLabel
WHERE {{
  VALUES ?item {{ {values} }}
  VALUES ?class {{ {classes} }}
  ?item wdt:P31/wdt:P279* ?class .
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "{languages}" . }}
}}
"""


def _bindings(text: str) -> list[dict[str, Any]]:
    """The result rows of a SPARQL JSON answer; ``ValueError``/``KeyError`` if it is not one."""
    bindings: list[dict[str, Any]] = json.loads(text)["results"]["bindings"]
    return bindings


def run_query(
    session: SourceSession,
    query: str,
    desc: str,
    *,
    mirror: bool = False,
    complete: Callable[[list[dict[str, Any]]], bool] | None = None,
) -> list[dict[str, Any]]:
    """Execute a SPARQL query with retries. Queries go via POST: responses to
    POST bypass the WDQS edge cache (which can serve a body truncated
    mid-stream as a cached 200 for 300s, defeating retries), and large VALUES
    blocks would exceed URL length limits as GET parameters.

    With ``mirror``, the answer is stored under a digest of the query, and only
    when ``complete`` (if given) accepts its rows."""

    endpoint = session.api_url or SPARQL_URL

    def produce() -> str:
        def do() -> str:
            text = session.post_text(endpoint, label=desc, data={"query": query, "format": "json"}, retries=1)
            _bindings(text)  # a truncated body fails here, inside the retry loop
            return text

        # WDQS rate-limits with 429 + Retry-After; the helper honors it
        return call_with_retries(
            do, label=desc, retries=RETRIES, retry_on=(httpx.HTTPError, ValueError, KeyError)
        )

    if not mirror:
        return _bindings(produce())

    def valid(text: str) -> bool:
        return complete is None or complete(_bindings(text))

    key = "sparql://wikidata/" + request_fingerprint("POST", endpoint, query)
    return _bindings(session.mirrored(key, produce, valid=valid))


def qid(row: dict[str, Any]) -> str:
    """The QID from a row's ?item binding."""
    item: str = row["item"]["value"]
    return item.rsplit("/", 1)[-1]


def values(qids: list[str]) -> str:
    """QIDs as the body of a SPARQL VALUES block."""
    return " ".join(f"wd:{item_qid}" for item_qid in qids)


def numeric_qids(qids: Iterable[str]) -> list[str]:
    """QIDs in numeric order: QIDs carry no leading zeros, so ``(len, str)``
    orders them numerically and keeps the best-known low QIDs in early batches."""
    return sorted(qids, key=lambda item_qid: (len(item_qid), item_qid))


def _boundary_rank(item: str) -> bytes:
    return blake2b(item.encode(), digest_size=8).digest()


def pages(items: Sequence[str], size: int | None = None) -> list[list[str]]:
    """``items`` in order, cut into pages of at most ``size`` (``PAGE_SIZE``).

    Not every ``size``-th item: one item added or removed would then move every
    later one to another page, whose query is a new one and so is asked again
    (#528: nine new people re-asked two thirds of a 16-hour fetch). Each page
    ends instead at the item with the highest hash among those that would leave
    it at least three fifths full. The items decide where the cuts fall, so past
    a change the same cuts come back, usually within the page. The price is
    pages about 80% full, so a quarter more of them.
    """
    size = PAGE_SIZE if size is None else size
    least = max(1, size * 3 // 5)
    cut: list[list[str]] = []
    start = 0
    while len(items) - start > size:
        window = range(start + least - 1, start + size)
        end = max(window, key=lambda i: _boundary_rank(items[i])) + 1
        cut.append(list(items[start:end]))
        start = end
    if start < len(items):
        cut.append(list(items[start:]))
    return cut


def capped(batches: list[list[str]], max_pages: int | None) -> list[list[str]]:
    """The first ``max_pages`` of ``batches``, for a test run; all without one."""
    if max_pages is None or max_pages >= len(batches):
        return batches
    log.info("stopping after max_pages=%d", max_pages)
    return batches[:max_pages]


def run_covered_query(
    session: SourceSession,
    query: str,
    qids: list[str],
    desc: str,
    *,
    item_label: str = "items",
) -> list[dict[str, Any]]:
    """Run a mirrored VALUES-batch query and fail if any bound QID is missing.

    A short answer is never mirrored and raises ``RuntimeError`` (issue #181)."""

    def covered(rows: list[dict[str, Any]]) -> bool:
        return not set(qids) - {qid(row) for row in rows}

    rows = run_query(session, query, desc, mirror=True, complete=covered)
    missing = set(qids) - {qid(row) for row in rows}
    if missing:
        raise RuntimeError(
            f"wikidata page returned {len(qids) - len(missing)} of {len(qids)} requested {item_label}; "
            f"missing e.g. {sorted(missing)[:5]}"
        )
    return rows


@dataclass(frozen=True)
class WorkSet:
    """The works one source reads from Wikidata, and the two queries it takes."""

    source: str
    #: What they are, for the log and the errors: "works with a premiere date".
    what: str
    #: Selects ``?item`` for every one of them.
    id_query: str
    #: Their detail, bound with ``{values}``, labelled in ``{languages}``. Every
    #: item bound must come back: its required patterns are the id query's.
    detail_query: str


def work_pages(
    session: SourceSession, works: WorkSet, max_pages: int | None = None
) -> Iterator[list[dict[str, Any]]]:
    """The detail rows of every work in ``works``, a page at a time.

    ``max_pages`` caps the pages, for test runs: ids are ordered numerically, so
    a capped run sees the longest-known works. No works at all, or a page missing
    one that was asked for, fails the run (issue #181)."""
    found = {qid(row) for row in run_query(session, works.id_query, f"id list of {works.what}")}
    if not found:
        raise RuntimeError(f"wikidata returned no {works.what}")
    batches = capped(pages(numeric_qids(found)), max_pages)
    log.info("%s: %d %s in %d pages", works.source, len(found), works.what, len(batches))
    for page, batch in enumerate(batches, start=1):
        query = works.detail_query.format(values=values(batch), languages=LABEL_LANGUAGES)
        desc = f"{works.source} page {page}/{len(batches)}"
        yield run_covered_query(session, query, batch, desc, item_label="works")
        log.info("%s: page %d/%d done", works.source, page, len(batches))


def fetch_population(session: SourceSession) -> dict[str, frozenset[str]]:
    """Every QID in the population with the professions it holds, in paging
    order: each occupation's new holders numerically, after the previous
    occupation's (see ``OCCUPATIONS``).

    An occupation that comes back empty means WDQS is broken, not that
    Wikidata has no conductors: yielding the rest would drop every one of
    them from silver, so the run fails instead."""
    holders: dict[str, set[str]] = {}
    for occupation, profession in OCCUPATIONS.items():
        query = ID_QUERY.format(occupation=occupation)
        holders[profession] = {qid(row) for row in run_query(session, query, f"{profession} id list")}
        if not holders[profession]:
            raise RuntimeError(f"wikidata returned no {profession} ids")
    population: dict[str, frozenset[str]] = {}
    for qids in holders.values():
        for item_qid in numeric_qids(qids - population.keys()):
            population[item_qid] = frozenset(p for p, held in holders.items() if item_qid in held)
    return population


def population_pages(population: dict[str, frozenset[str]]) -> list[list[str]]:
    """The population's :func:`pages`, each occupation's new holders apart, so a
    composer more or less leaves the conductors' pages alone."""

    def paged_under(item_qid: str) -> str:
        return next(p for p in OCCUPATIONS.values() if p in population[item_qid])

    return [page for _, group in groupby(population, paged_under) for page in pages(list(group))]


def fetch_qids(session: SourceSession) -> list[str]:
    """Every QID in the population, in paging order (see :func:`fetch_population`)."""
    return list(fetch_population(session))


def fetch_page(session: SourceSession, qids: list[str]) -> list[dict[str, Any]]:
    """Fetch the detail rows for one batch of composers: the single-valued
    fields, then the multi-valued ones (see MULTI_QUERY for why they are a
    separate query), then the relations. The row lists concatenate --
    ``_fold_rows`` groups by QID and reads whichever variables a row binds --
    and QUERY's rows must come first, since the label is taken from the first
    row seen for an item.

    In QUERY every pattern besides the VALUES block is OPTIONAL, so each bound
    item must produce at least one row; a short answer means rows went missing
    in transit rather than an item having no properties. Raising here is what
    stops a silent hole from quietly halving the dataset (issue #181)."""
    page = QUERY.format(values=values(qids), languages=LABEL_LANGUAGES)
    rows = run_covered_query(session, page, qids, f"page of {len(qids)} items")
    # no coverage check here: an item with none of these properties, and so no
    # row at all, is ordinary
    multi = MULTI_QUERY.format(values=values(qids), languages=LABEL_LANGUAGES)
    relations = RELATIONS_QUERY.format(
        values=values(qids),
        relations=" ".join(f"wdt:{prop}" for prop, _ in RELATIONS),
        languages=LABEL_LANGUAGES,
    )
    return (
        rows
        + run_query(session, multi, f"multi for {len(qids)} items", mirror=True)
        + run_query(session, relations, f"relations for {len(qids)} items", mirror=True)
    )


def fetch_metrics(session: SourceSession, qids: list[str]) -> dict[str, dict[str, str]]:
    """Popularity metrics keyed by QID for the given items."""
    query = METRICS_QUERY.format(values=values(qids))
    metrics: dict[str, dict[str, str]] = {}
    for row in run_query(session, query, f"metrics for {len(qids)} items", mirror=True):
        metrics[qid(row)] = {var: value for var, _ in METRICS if (value := literal(row, var)) is not None}
    return metrics


#: NAMES_QUERY's ``?part`` -> the raw record key its names are listed under.
NAME_PARTS: dict[str, str] = {"family": "family_names", "given": "given_names"}


def _ordinal(value: str | None) -> int | None:
    """A series ordinal as a number, or None when absent or not one ("1a")."""
    return int(value) if value is not None and value.isdigit() else None


def fetch_names(session: SourceSession, qids: list[str]) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Family and given names keyed by QID, then by raw key (``NAME_PARTS``).

    Each name is ``{"item", "label"}``, plus ``"ordinal"`` where Wikidata
    numbers them, listed by ordinal and then label. A name the label service
    cannot name (no English or ``mul`` label) is left out."""
    query = NAMES_QUERY.format(values=values(qids))
    found = {
        (qid(row), part, name, _ordinal(literal(row, "ordinal")))
        for row in run_query(session, query, f"names for {len(qids)} items", mirror=True)
        if (part := literal(row, "part")) in NAME_PARTS and (name := entity_qid(row, "name"))
    }
    items = numeric_qids({name for _, _, name, _ in found})
    labels: dict[str, str] = {}
    if items:
        query = NAME_LABELS_QUERY.format(values=values(items), languages=LABEL_LANGUAGES)
        for row in run_query(session, query, f"labels of {len(items)} names", mirror=True):
            if (name_label := label(row, "itemLabel")) is not None:
                labels[qid(row)] = name_label
    names: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for item_qid, part, name, ordinal in sorted(
        found, key=lambda f: (f[0], f[1], f[3] is None, f[3] or 0, labels.get(f[2], ""), f[2])
    ):
        if name in labels:
            entry: dict[str, Any] = {"item": name, "label": labels[name]}
            if ordinal is not None:
                entry["ordinal"] = ordinal
            names.setdefault(item_qid, {}).setdefault(NAME_PARTS[part], []).append(entry)
    return names


@dataclass
class _Schooling:
    """One P69 or P108 statement, folded from its rows."""

    person: str
    predicate: str
    school: str
    years: dict[str, set[str]]
    subjects: set[str]

    def entry(self, labels: Mapping[str, str]) -> dict[str, str]:
        """It as the raw record lists it. A statement with two starts or ends
        gets the longest span it states."""
        entry = {"predicate": self.predicate, "item": self.school, "label": labels[self.school]}
        if subjects := sorted(labels[subject] for subject in self.subjects if subject in labels):
            entry["subject"] = ", ".join(subjects)
        for key, pick in (("start", min), ("end", max)):
            if self.years[key]:
                entry[key] = pick(self.years[key])
        return entry


def _schooling(rows: Iterable[dict[str, Any]]) -> list[_Schooling]:
    """The statements in SCHOOLING_QUERY's ``rows``, without "unknown value"s."""
    statements: dict[str, _Schooling] = {}
    for row in rows:
        school, statement = entity_qid(row, "school"), literal(row, "statement")
        predicate = SCHOOLING.get(literal(row, "relation") or "")
        if school is None or statement is None or predicate is None:
            continue
        found = statements.setdefault(
            statement, _Schooling(qid(row), predicate, school, {"start": set(), "end": set()}, set())
        )
        for key, dates in found.years.items():
            value = literal(row, key)
            if value is not None and (date := format_time(value, literal(row, f"{key}Precision"))):
                dates.add(date)
        if (subject := entity_qid(row, "subject")) is not None:
            found.subjects.add(subject)
    return list(statements.values())


def _school_order(entry: dict[str, str]) -> tuple[str, ...]:
    return tuple(entry.get(key, "") for key in ("predicate", "start", "label", "item", "end", "subject"))


def _labels(rows: Iterable[dict[str, Any]]) -> dict[str, str]:
    """The items of ``rows`` that have a label, by QID."""
    return {qid(row): text for row in rows if (text := label(row, "itemLabel")) is not None}


def fetch_schools(session: SourceSession, qids: list[str]) -> dict[str, list[dict[str, str]]]:
    """Where each person studied and taught, keyed by QID: one
    ``{"predicate", "item", "label"}`` per statement about a school, plus
    ``"start"`` and ``"end"`` where Wikidata dates it to a year or better, and
    the ``"subject"`` where it names one. A
    school without an English or ``mul`` label is left out."""
    query = SCHOOLING_QUERY.format(values=values(qids))
    found = _schooling(run_query(session, query, f"schooling for {len(qids)} items", mirror=True))
    items = numeric_qids({statement.school for statement in found})
    labels: dict[str, str] = {}
    if items:
        query = SCHOOLS_QUERY.format(
            values=values(items), classes=values(list(SCHOOL_CLASSES)), languages=LABEL_LANGUAGES
        )
        labels = _labels(run_query(session, query, f"which of {len(items)} are schools", mirror=True))
    found = [statement for statement in found if statement.school in labels]
    if subjects := numeric_qids({subject for statement in found for subject in statement.subjects}):
        query = NAME_LABELS_QUERY.format(values=values(subjects), languages=LABEL_LANGUAGES)
        labels |= _labels(run_query(session, query, f"labels of {len(subjects)} subjects", mirror=True))
    schools: dict[str, list[dict[str, str]]] = {}
    for statement in found:
        entry = statement.entry(labels)
        listed = schools.setdefault(statement.person, [])
        if entry not in listed:
            listed.append(entry)
    return {person: sorted(listed, key=_school_order) for person, listed in schools.items()}


_run_query = run_query
_qid = qid
_values = values
_numeric = numeric_qids
_fetch_population = fetch_population
_fetch_qids = fetch_qids
_fetch_page = fetch_page
_fetch_metrics = fetch_metrics
_fetch_names = fetch_names
