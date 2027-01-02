"""The teachers and pupils of Wikidata's composers and conductors.

``wikidata`` holds the composers and conductors themselves. Each names its
teachers and pupils, and a third of those are neither: pianists, organists,
singing teachers. Silver then knows them by a label alone, which cannot tell
"Arthur Newstead" the item from the "Arthur Newstead" of a genealogy (#518).
This adapter fetches them, about 4,700 people in ten pages.

Each record is the ``wikidata`` record of the person without a profession claim,
since all the population query says is that they taught or were taught. Of their
relations, only those with someone one of the two sources holds are claimed: the
rest (a spouse, pupils who play the violin) would be labels without a life again.
They stay in the raw record.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, datetime

from composer_http import SourceSession

from .. import EntityDocument, SourceClaim
from .adapter import WikidataSource
from .parse import RELATIONS, records_from_rows
from .query import (
    OCCUPATIONS,
    capped,
    fetch_metrics,
    fetch_names,
    fetch_page,
    fetch_qids,
    numeric_qids,
    pages,
    qid,
    run_query,
)

log = logging.getLogger(__name__)

# The people one occupation's holders studied with or taught, whichever of the
# two items says so. Humans only: "student of" also names schools.
TEACHER_ID_QUERY = """\
SELECT DISTINCT ?item WHERE {{
  ?holder wdt:P106 wd:{occupation} .
  {{ ?holder wdt:P1066 ?item . }}
  UNION {{ ?holder wdt:P802 ?item . }}
  UNION {{ ?item wdt:P1066 ?holder . }}
  UNION {{ ?item wdt:P802 ?holder . }}
  ?item wdt:P31 wd:Q5 .
}}
"""

_RELATIONS = frozenset(predicate for _, predicate in RELATIONS)


def fetch_teacher_qids(session: SourceSession, population: frozenset[str]) -> list[str]:
    """Everyone who taught or was taught by a composer or conductor and is not in
    ``population``, numerically ordered.

    An occupation without any means the service is broken, so the run fails
    rather than drop them from silver."""
    found: set[str] = set()
    for occupation, profession in OCCUPATIONS.items():
        query = TEACHER_ID_QUERY.format(occupation=occupation)
        related = {qid(row) for row in run_query(session, query, f"teachers and pupils of a {profession}")}
        if not related:
            raise RuntimeError(f"wikidata returned no teacher or pupil of a {profession}")
        found |= related
    return numeric_qids(found - population)


def _known(claim: SourceClaim, known: frozenset[str]) -> bool:
    """Whether a claim is no relation, or one with somebody in ``known``."""
    return claim.predicate not in _RELATIONS or claim.object_wikidata_id in known


class WikidataTeachersAdapter(WikidataSource[EntityDocument]):
    name = "wikidata_teachers"

    def scrape(self, session: SourceSession, max_pages: int | None = None) -> Iterator[EntityDocument]:
        """Yield every teacher and pupil who is no composer or conductor.

        ``max_pages`` caps the number of detail pages, for test runs."""
        population = frozenset(fetch_qids(session))
        teachers = fetch_teacher_qids(session, population)
        known = population.union(teachers)
        batches = capped(pages(teachers), max_pages)
        log.info("wikidata_teachers: %d persons in %d pages", len(teachers), len(batches))

        for number, batch in enumerate(batches, start=1):
            rows = fetch_page(session, batch)
            metrics, names = fetch_metrics(session, batch), fetch_names(session, batch)
            # said outright: a record without an entry here is a composer
            professions = dict.fromkeys(batch, frozenset[str]())
            records = records_from_rows(rows, metrics, professions, names)
            ingested_at = datetime.now(UTC)
            log.info("wikidata_teachers page %d/%d: %d persons", number, len(batches), len(records))
            for record in records:
                yield EntityDocument(
                    id=record.external_id,
                    url=record.url,
                    source_name=self.name,
                    ingested_at=ingested_at,
                    name=record.name,
                    kind=record.kind,
                    raw=record.raw,
                    claims=tuple(claim for claim in record.claims if _known(claim, known)),
                    language=record.language,
                )
