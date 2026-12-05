"""Pianist Genealogy: about 5,500 pianists, their teachers and where they taught.

One piano teacher's database, compiled from New Grove, Baker's and a shelf of
pianist dictionaries (the site's About page lists them) plus interviews. No link
carries a citation, but the compilation is careful, and its teacher links are
structured: each names the teacher by the fields of the teacher's own page. See
``docs/pianist_genealogy.md``.

The crawl comes first and the documents after, since a teacher's identity is
only known once every page has been read.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from typing import Any

from composer_http import SourceSession
from composer_schema.instruments import canonical_instrument

from .. import EntityDocument, HttpSourceAdapter, RefreshCadence, SourceClaim
from ..classicapedia import name_key
from .fetch import BASE_URL, REQUEST_DELAY_S, iter_pages, page_url
from .pages import Pianist, Teacher, aliases, display_name, iso_date, parse_pianist, study_span

log = logging.getLogger(__name__)

__all__ = ["BASE_URL", "PianistGenealogyAdapter"]

SOURCE_NAME = "pianist_genealogy"
PERSON = "person"

#: Occupation words that name a profession; an instrumentalist ("Pianist",
#: "Harpsichordist") is a ``performs_as`` credit instead, and anything else
#: ("writer", "critic") stays in ``raw``.
_PROFESSIONS = {
    "composer": "composer",
    "conductor": "conductor",
    "teacher": "teacher",
    "piano teacher": "teacher",
    "pedagogue": "teacher",
    "music teacher": "teacher",
}
_OCCUPATION_SEPARATORS = (",", "/", "&", " and ")


def occupation_claims(occupation: str) -> list[SourceClaim]:
    """``has_profession`` and ``performs_as`` claims for an occupation such as
    ``"Pianist, composer and conductor"``."""
    parts = [occupation]
    for separator in _OCCUPATION_SEPARATORS:
        parts = [piece for part in parts for piece in part.split(separator)]
    claims: list[SourceClaim] = []
    for part in dict.fromkeys(" ".join(part.split()) for part in parts):
        if not part:
            continue
        if (profession := _PROFESSIONS.get(part.lower())) is not None:
            claim = SourceClaim("has_profession", "profession", profession)
        elif canonical_instrument(part) is not None:
            claim = SourceClaim("performs_as", value=part)
        else:
            continue
        if claim not in claims:
            claims.append(claim)
    return claims


class _People:
    """Who each page is, and which pages cannot safely be named at all.

    The warehouse keys a person on their label, so two pages whose names fold
    to one key would merge; neither is named, and a teacher link to either is
    dropped. So is a link whose name fields more than one page carries.
    """

    def __init__(self, pianists: Iterable[Pianist]) -> None:
        self.by_key: dict[tuple[str, str], list[Pianist]] = defaultdict(list)
        labels: dict[int, str] = {}
        for pianist in pianists:
            self.by_key[pianist.key].append(pianist)
            if (label := display_name(pianist)) is not None:
                labels[pianist.id] = label
        folded = Counter(name_key(label) for label in labels.values())
        self.labels = {pid: label for pid, label in labels.items() if folded[name_key(label)] == 1}
        self.shared = {pid for pid, label in labels.items() if folded[name_key(label)] > 1}

    def teacher(self, teacher: Teacher) -> Pianist | None:
        pages = self.by_key.get(teacher.key, [])
        return pages[0] if len(pages) == 1 else None


def _teacher_claims(pianist: Pianist, people: _People, tally: Counter[str]) -> list[SourceClaim]:
    claims: list[SourceClaim] = []
    for teacher in pianist.teachers:
        page = people.teacher(teacher)
        if page is None:
            tally["teacher links without a page"] += 1
            continue
        if page.id == pianist.id:
            continue
        label = people.labels.get(page.id)
        if label is None:
            tally["teacher links dropped (unnamed or shared name)"] += 1
            continue
        start, end = study_span(teacher.dates)
        qualifiers = tuple((key, value) for key, value in (("start", start), ("end", end)) if value)
        claim = SourceClaim("student_of", PERSON, label, qualifiers=qualifiers)
        if claim not in claims:
            tally["teacher links"] += 1
            claims.append(claim)
    return claims


def _person_claims(pianist: Pianist, label: str, people: _People, tally: Counter[str]) -> list[SourceClaim]:
    claims: list[SourceClaim] = []
    if born := iso_date(pianist.birth_date):
        claims.append(SourceClaim("born_on", value=born))
    if died := iso_date(pianist.death_date):
        claims.append(SourceClaim("died_on", value=died))
    claims += [SourceClaim("also_known_as", value=alias) for alias in aliases(pianist, label)]
    claims += occupation_claims(pianist.occupation)
    claims += _teacher_claims(pianist, people, tally)
    return claims


def _person_raw(pianist: Pianist, people: _People) -> dict[str, Any]:
    """Every field the page states, verbatim, with each teacher's page ID."""

    def teacher_id(teacher: Teacher) -> int | None:
        page = people.teacher(teacher)
        return page.id if page is not None else None

    return {
        "page_url": page_url(pianist.id),
        "last_name": pianist.last_name,
        "first_name": pianist.first_name,
        "alternate_name": pianist.alternate_name,
        "birth_date": pianist.birth_date,
        "death_date": pianist.death_date,
        "nationality": pianist.nationality,
        "occupation": pianist.occupation,
        "misc": pianist.misc,
        "research_completed": pianist.research_completed,
        "taught_at": [position.as_dict() for position in pianist.taught_at],
        "teachers": [
            {
                "last_name": teacher.last_name,
                "first_name": teacher.first_name,
                "location": teacher.location,
                "dates": teacher.dates,
                "id": teacher_id(teacher),
            }
            for teacher in pianist.teachers
        ],
    }


class PianistGenealogyAdapter(HttpSourceAdapter[EntityDocument]):
    name = SOURCE_NAME
    base_url = BASE_URL
    # Grown by hand "periodically": once a year is plenty.
    cadence = RefreshCadence.YEARLY
    request_delay_s = REQUEST_DELAY_S
    # No min_request_delay_s: like classicapedia, one person's site on shared
    # hosting, so the adaptive pace may back off but never goes below 1 s.

    def scrape(self, session: SourceSession, max_pages: int | None = None) -> Iterator[EntityDocument]:
        """Crawl every ID, then yield one person per nameable page.

        ``max_pages`` caps the IDs requested, for test runs.
        """
        ingested_at = datetime.now(UTC)
        tally: Counter[str] = Counter()
        pianists = [
            pianist for pid, body in iter_pages(session, max_pages) if (pianist := parse_pianist(pid, body))
        ]
        if not pianists:
            # Finishing "successfully" with no records would hide a site change.
            raise RuntimeError("pianist_genealogy: no page held a pianist")
        people = _People(pianists)
        for pianist in pianists:
            label = people.labels.get(pianist.id)
            if label is None:
                reason = "shared name" if pianist.id in people.shared else "no first name"
                tally[f"people dropped ({reason})"] += 1
                continue
            tally["people"] += 1
            tally["stubs (research not completed)"] += not pianist.research_completed
            url = page_url(pianist.id)
            yield EntityDocument(
                id=str(pianist.id),
                url=url,
                source_name=self.name,
                ingested_at=ingested_at,
                name=label,
                kind=PERSON,
                raw=_person_raw(pianist, people),
                claims=tuple(_person_claims(pianist, label, people, tally)),
            )
        log.info(
            "pianist_genealogy: %s", ", ".join(f"{count} {what}" for what, count in sorted(tally.items()))
        )
