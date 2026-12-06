"""World Composers (harant.co.uk): about 50,000 composers with their dates and places.

One compiler's database of "people who have written music and had it
performed", updated daily and listed by surname at
``composers/display.php?letter=X``. Each row gives a composer's names, where
and when they were born and died, and a free-text note; there are no outside
identifiers and no citations, so it is a lower-trust source. Its strength is
breadth: most of its composers are minor figures, many British, and most are in no
other source this project reads. See ``docs/harant.md``.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

from composer_http import SourceSession

from .. import EntityDocument, HttpSourceAdapter, RefreshCadence, SourceClaim
from ..classicapedia import name_key
from ..pianist_genealogy import occupation_claims
from .fetch import BASE_URL, REQUEST_DELAY_S, iter_letters, letter_url
from .rows import Row, aliases, display_name, iso_date, parse_rows, place_label, surname

log = logging.getLogger(__name__)

__all__ = ["BASE_URL", "HarantAdapter", "comment_claims"]

SOURCE_NAME = "harant"
PERSON = "person"
#: Everyone listed wrote music that was performed.
_COMPOSER = SourceClaim("has_profession", "profession", "composer")
#: How a note names what else the composer did: "also pianist & conductor".
_OTHER_WORK = ("also ", "mainly ", "chiefly ")


def comment_claims(comment: str) -> list[SourceClaim]:
    """What a note says the composer also was: ``"also organist"``. Other
    notes ("still living 2024", "died aged 79") stay in ``raw``."""
    lowered = comment.lower()
    for lead in _OTHER_WORK:
        if lowered.startswith(lead):
            return occupation_claims(comment[len(lead) :])
    return []


def _person_claims(row: Row, label: str) -> list[SourceClaim]:
    claims = [_COMPOSER]
    for predicate, value in (("born_on", iso_date(row.birth_date)), ("died_on", iso_date(row.death_date))):
        if value is not None:
            claims.append(SourceClaim(predicate, value=value))
    for predicate, place in (
        ("born_in", place_label(row.birthplace)),
        ("died_in", place_label(row.death_place)),
    ):
        if place is not None:
            claims.append(SourceClaim(predicate, "place", place))
    claims += [SourceClaim("also_known_as", value=alias) for alias in aliases(row, label)]
    claims += [claim for claim in comment_claims(row.comments) if claim not in claims]
    return claims


def _person_raw(row: Row, letter: str) -> dict[str, Any]:
    """Every cell the row states, verbatim, and the surname as filed."""
    return {
        "page_url": letter_url(letter),
        "surname": row.surname,
        "forenames": row.forenames,
        "birthplace": row.birthplace,
        "birth_date": row.birth_date,
        "comments": row.comments,
        "death_place": row.death_place,
        "death_date": row.death_date,
        "last_name": surname(row),
    }


class HarantAdapter(HttpSourceAdapter[EntityDocument]):
    name = SOURCE_NAME
    base_url = BASE_URL
    # Updated daily, but by one person a row at a time: a year apart is plenty.
    cadence = RefreshCadence.YEARLY
    request_delay_s = REQUEST_DELAY_S

    def scrape(self, session: SourceSession, max_pages: int | None = None) -> Iterator[EntityDocument]:
        """Fetch every letter, then yield one person per row that can be named.

        The warehouse keys a person on their label, so two rows whose names
        fold to one key would merge two people: neither is yielded.
        ``max_pages`` caps the letters fetched, for test runs.
        """
        ingested_at = datetime.now(UTC)
        tally: Counter[str] = Counter()
        named: list[tuple[str, Row, str]] = []
        for letter, page in iter_letters(session, max_pages):
            for row in parse_rows(page):
                label = display_name(row)
                if label is None:
                    tally["rows dropped (no forename)"] += 1
                else:
                    named.append((letter, row, label))
        folded = Counter(name_key(label) for _, _, label in named)
        for letter, row, label in named:
            if folded[name_key(label)] > 1:
                tally["rows dropped (shared name)"] += 1
                continue
            tally["people"] += 1
            yield EntityDocument(
                id=str(row.id),
                url=letter_url(letter),
                source_name=self.name,
                ingested_at=ingested_at,
                name=label,
                kind=PERSON,
                raw=_person_raw(row, letter),
                claims=tuple(_person_claims(row, label)),
            )
        if not tally["people"]:
            # Finishing "successfully" with no records would hide a site change.
            raise RuntimeError("harant: no row held a composer")
        log.info("harant: %s", ", ".join(f"{count} {what}" for what, count in sorted(tally.items())))
