"""The musicians on Wikidata who share a name with a performer our sources credit.

``wikidata`` holds the composers and conductors, all of them. Taking in every
pianist and singer as well would add hundreds of thousands of people no source
credits (#453), so this adapter goes the other way round: it reads the names of
the people credited with a concert or recording from a file
(``PERFORMER_NAMES_PATH``, written by ``composer-ingest performer-names``) and
asks Wikidata who carries one of them.

Every *musician* of the name is kept, not only the likeliest one. The
warehouse decides who a credit means, and it can only refuse to guess between
two namesakes when it can see both. Everyone else of the name (a footballer, a
judge) is dropped: a concert credit is never about them.

Each record is the ``wikidata`` record of the person, plus what they play or
sing as ``performs_as`` claims, which is what the warehouse compares with the
credits. That comes from three properties: occupation (P106, "violinist" read
as the violin through :data:`PLAYS`), instrument (P1303) and voice type (P412).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from composer_config import settings
from composer_http import SourceSession
from composer_schema.instruments import instruments_in

from .. import EntityDocument, HttpSourceAdapter, RefreshCadence, SourceClaim
from .parse import BASE_URL, entity_qid, label, literal, records_from_rows
from .query import (
    LABEL_LANGUAGES,
    OCCUPATIONS,
    PAGE_SIZE,
    REQUEST_DELAY_S,
    TIMEOUT_S,
    fetch_metrics,
    fetch_names,
    fetch_page,
    numeric_qids,
    qid,
    run_query,
    values,
)

log = logging.getLogger(__name__)

#: Names looked up per query. 200 fails with a 500, live (2026-12).
NAME_BATCH = 100

#: The languages a name is looked up in. A label is stored per language, and an
#: exact match names the language too; these are the ones the sources print
#: names in, plus ``mul``.
NAME_LANGUAGES = ("en", "mul", "de", "fr", "nl")

# Every occupation that makes someone a musician.
MUSICIAN_QUERY = """\
SELECT ?item WHERE { ?item wdt:P279* wd:Q639669 . }
"""

# The people carrying one of a batch of names, with their occupations. Flat on
# purpose: with the name lookup in a subquery WDQS answers a 500.
NAME_QUERY = """\
SELECT ?item ?occupation WHERE {{
  VALUES ?name {{ {names} }}
  {{ ?item rdfs:label ?name . }} UNION {{ ?item skos:altLabel ?name . }}
  ?item wdt:P31 wd:Q5 ; wdt:P106 ?occupation .
}}
"""

PLAYS_QUERY = """\
SELECT ?item ?occupation ?instrumentLabel ?voiceLabel WHERE {{
  VALUES ?item {{ {values} }}
  {{ ?item wdt:P106 ?occupation . }}
  UNION {{ ?item wdt:P1303 ?instrument . }}
  UNION {{ ?item wdt:P412 ?voice . }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "{languages}" . }}
}}
"""

#: Instrument -> the occupations (P106) that name a player of it. An occupation
#: that says no instrument ("musician", "music educator") is in none.
_PLAYERS: dict[str, tuple[str, ...]] = {
    "piano": ("Q486748", "Q61996187", "Q17303149", "Q61947380"),
    "violin": ("Q1259917", "Q81729510", "Q101570375"),
    "viola": ("Q899758",),
    "cello": ("Q13219637",),
    "double bass": ("Q1214796",),
    "viola da gamba": ("Q19760296",),
    "guitar": ("Q855091", "Q24067349", "Q6168364"),
    "lute": ("Q21166956",),
    "mandolin": ("Q19723482",),
    "harp": ("Q3127709",),
    "zither": ("Q55977806",),
    "fiddle": ("Q3560496",),
    "organ": ("Q765778",),
    "harpsichord": ("Q5371902",),
    "accordion": ("Q1863064",),
    "flute": ("Q12902372", "Q110829086"),
    "recorder": ("Q3074722",),
    "oboe": ("Q16003954",),
    "english horn": ("Q107590560",),
    "clarinet": ("Q118865",),
    "bassoon": ("Q12310971",),
    "saxophone": ("Q12800682",),
    "horn": ("Q19729565",),
    "trumpet": ("Q12377274",),
    "trombone": ("Q544972",),
    "percussion": ("Q4351403",),
    "timpani": ("Q3528729",),
    "drums": ("Q386854", "Q61946839"),
    "bass": ("Q98834013",),
    "bass-baritone": ("Q98834056",),
    "baritone": ("Q98834032",),
    "voice": (
        "Q177220",  # singer
        "Q2865819",  # opera singer
        "Q1783698",  # concert singer
        "Q24841721",  # classical singer
        "Q30157837",  # operetta singer
        "Q2643890",  # vocalist
        "Q488205",  # singer-songwriter
        "Q66314404",  # jazz singer
        "Q104218554",  # rock singer
    ),
}

#: Occupation -> the instrument or voice its holder is claimed as.
PLAYS: dict[str, str] = {
    occupation: instrument for instrument, occupations in _PLAYERS.items() for occupation in occupations
}


@dataclass
class Playing:
    """One person's occupations, and the instruments and voices they lead to."""

    occupations: set[str] = field(default_factory=set[str])
    performs_as: set[str] = field(default_factory=set[str])


def read_names(path: Path) -> list[str]:
    """The names to look up, one per line, each once."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    names = list(dict.fromkeys(name for line in lines if (name := " ".join(line.split()))))
    if not names:
        raise RuntimeError(f"no performer names in {path}: write them with `composer-ingest performer-names`")
    return names


def _name_values(names: Sequence[str]) -> str:
    """``names`` in every language, as the body of a VALUES block. A JSON string
    escapes exactly what a SPARQL one must."""
    return " ".join(
        f"{json.dumps(name, ensure_ascii=False)}@{language}" for name in names for language in NAME_LANGUAGES
    )


def fetch_musician_occupations(session: SourceSession) -> frozenset[str]:
    """Every occupation that makes someone a musician."""
    found = frozenset(qid(row) for row in run_query(session, MUSICIAN_QUERY, "musician occupations"))
    if not found:
        raise RuntimeError("wikidata returned no musician occupations")
    return found


def fetch_named(session: SourceSession, names: Sequence[str], musicians: frozenset[str]) -> set[str]:
    """The QIDs of the musicians carrying one of ``names``."""
    query = NAME_QUERY.format(names=_name_values(names))
    rows = run_query(session, query, f"musicians among {len(names)} names", mirror=True)
    return {qid(row) for row in rows if entity_qid(row, "occupation") in musicians}


def fetch_playing(session: SourceSession, qids: list[str]) -> dict[str, Playing]:
    """What each of ``qids`` does, plays and sings.

    A voice type the instrument table does not know ("coloratura soprano") is
    kept as Wikidata words it, beside a plain "voice" that says it is one.
    """
    found: dict[str, Playing] = {}
    query = PLAYS_QUERY.format(values=values(qids), languages=LABEL_LANGUAGES)
    for row in run_query(session, query, f"instruments of {len(qids)} musicians", mirror=True):
        playing = found.setdefault(qid(row), Playing())
        if occupation := entity_qid(row, "occupation"):
            playing.occupations.add(occupation)
            if occupation in PLAYS:
                playing.performs_as.add(PLAYS[occupation])
        if instrument := label(row, "instrumentLabel"):
            playing.performs_as.add(instrument)
        if voice := label(row, "voiceLabel"):
            playing.performs_as.add(voice)
            if not instruments_in(voice):
                playing.performs_as.add("voice")
    return found


_YEAR_PRECISION = 9


def _without_vague_dates(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``rows`` less the dates known only to a decade or century. A singer born
    in the "20th century" comes back as 2000, a year that rules out every
    concert they gave."""
    kept: list[dict[str, Any]] = []
    for row in rows:
        vague = {
            var
            for var in ("birth", "death")
            if (precision := literal(row, f"{var}Precision")) is not None and int(precision) < _YEAR_PRECISION
        }
        kept.append({var: value for var, value in row.items() if var not in vague})
    return kept


class WikidataPerformersAdapter(HttpSourceAdapter[EntityDocument]):
    name = "wikidata_performers"
    base_url = BASE_URL
    cadence = RefreshCadence.YEARLY
    request_delay_s = REQUEST_DELAY_S
    timeout_s = TIMEOUT_S

    def scrape(self, session: SourceSession, max_pages: int | None = None) -> Iterator[EntityDocument]:
        """Yield every musician who carries one of the listed names.

        ``max_pages`` caps the name batches, which are most of the requests.
        The rest follows from what those find."""
        names = read_names(Path(settings.performer_names_path))
        musicians = fetch_musician_occupations(session)
        batches = [names[i : i + NAME_BATCH] for i in range(0, len(names), NAME_BATCH)]
        if max_pages is not None and max_pages < len(batches):
            log.info("stopping after max_pages=%d", max_pages)
            batches = batches[:max_pages]
        found: set[str] = set()
        for number, batch in enumerate(batches, start=1):
            found |= fetch_named(session, batch, musicians)
            log.info("wikidata_performers names %d/%d: %d musicians", number, len(batches), len(found))
        if not found:
            raise RuntimeError(f"wikidata knows no musician by any of {len(names)} names")

        qids = numeric_qids(found)
        for start in range(0, len(qids), PAGE_SIZE):
            page = qids[start : start + PAGE_SIZE]
            yield from self._page(session, page)
            log.info("wikidata_performers: %d/%d musicians", start + len(page), len(qids))

    def _page(self, session: SourceSession, page: list[str]) -> Iterator[EntityDocument]:
        rows = _without_vague_dates(fetch_page(session, page))
        metrics, names = fetch_metrics(session, page), fetch_names(session, page)
        playing = fetch_playing(session, page)
        professions = {
            item: frozenset(
                profession
                for occupation, profession in OCCUPATIONS.items()
                if item in playing and occupation in playing[item].occupations
            )
            for item in page
        }
        ingested_at = datetime.now(UTC)
        for record in records_from_rows(rows, metrics, professions, names):
            plays = sorted(playing.get(record.external_id, Playing()).performs_as)
            yield EntityDocument(
                id=record.external_id,
                url=record.url,
                source_name=self.name,
                ingested_at=ingested_at,
                name=record.name,
                kind=record.kind,
                raw={**record.raw, "performs_as": plays},
                claims=(*record.claims, *(SourceClaim("performs_as", value=value) for value in plays)),
                language=record.language,
            )
