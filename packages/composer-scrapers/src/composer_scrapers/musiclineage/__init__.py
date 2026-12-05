"""Music Lineage: musicians, who taught whom, and where they studied and worked.

A lower-trust source, like ``classicapedia``: a curated site whose links carry no
citation, and whose admin tools ("deep research", "style rewrite") suggest that
part of it was written with AI help. Its value is reach, chiefly among Russian
and Ukrainian musicians, and its links name both people by ID. See
``docs/musiclineage.md``.

The documents come after the whole catalogue has been read, since a teacher is
named the way their own record names them:

1. every musician, then every mentorship, from the API;
2. the Wikipedia articles the musicians link, resolved to Wikidata items, the
   way ``classicapedia`` resolves its citations;
3. one document per nameable musician, its teachers among its claims.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from composer_http import SourceSession

from .. import EntityDocument, HttpSourceAdapter, RefreshCadence, SourceClaim
from ..classicapedia import name_key
from ..classicapedia.resolve import WikidataItem, confirms_person, wikidata_items, wikipedia_qids
from .catalog import Mentorship, Musician, parse_mentorship, parse_musician, place_name
from .fetch import BASE_URL, REQUEST_DELAY_S, fetch_musicians, iter_mentorships

log = logging.getLogger(__name__)

__all__ = ["BASE_URL", "MusicLineageAdapter"]

SOURCE_NAME = "musiclineage"
PERSON = "person"
_WIKIDATA_PAGE = "https://www.wikidata.org/wiki/"

#: Role keys that name a profession, folded onto the labels the other sources
#: use. An instrumentalist (:data:`_INSTRUMENTALISTS`) is a ``performs_as``
#: credit instead; every other role ("Critic", "Public figure") stays in ``raw``.
_PROFESSIONS = {
    "composer": "composer",
    "film_composer": "composer",
    "conductor": "conductor",
    "arranger": "arranger",
    "orchestrator": "orchestrator",
    "librettist": "librettist",
    "lyricist": "lyricist",
    "opera_singer": "singer",
    "chamber_singer": "singer",
    "oratorio_singer": "singer",
    "vocalist": "singer",
    "musical_instrument_maker": "instrument maker",
    "violin_maker": "instrument maker",
}


#: Role keys that are a player of an instrument. Listed rather than read through
#: ``canonical_instrument``, which knows instruments, not most players' nouns
#: ("Oboist", "Trumpeter"); the credit is kept verbatim, as every ``performs_as`` is.
_INSTRUMENTALISTS = frozenset(
    {
        "accordionist", "balalaika_player", "bassoonist", "bayanist", "carillonist", "cellist",
        "clarinetist", "dombra_player", "domrist", "double_bassist", "flutist", "gambist",
        "guitarist", "harmoniumer", "harpist", "harpsichordist", "horn_player", "lutenist",
        "morin_khuur_player", "oboist", "organist", "percussionist", "pianist", "saxophonist",
        "thereminist", "trombonist", "trumpeter", "tuba_player", "violinist", "violist",
    }
)  # fmt: skip


def page_url(slug: str) -> str:
    return f"{BASE_URL}/en/musician/{slug}"


def role_claims(roles: Iterable[tuple[str, str]]) -> list[SourceClaim]:
    """``has_profession`` and ``performs_as`` claims for a musician's roles."""
    claims: list[SourceClaim] = []
    for key, label in roles:
        if (profession := _PROFESSIONS.get(key)) is not None:
            claim = SourceClaim("has_profession", "profession", profession)
        elif key in _INSTRUMENTALISTS:
            claim = SourceClaim("performs_as", value=label)
        else:
            continue
        if claim not in claims:
            claims.append(claim)
    return claims


@dataclass(frozen=True)
class _Identity:
    label: str
    qid: str | None


class _People:
    """Who each musician is, and which cannot safely be named at all.

    The warehouse keys a person on their label, so two musicians whose names
    fold to one key would merge. A musician pinned to a confirmed QID is named
    by the item's English label and stays apart; an unpinned one sharing a name
    is not named, and links to them are dropped.
    """

    def __init__(self, musicians: Iterable[Musician], pinned: dict[int, WikidataItem]) -> None:
        self.musicians = {musician.id: musician for musician in musicians}
        self.pinned = pinned
        folded = Counter(name_key(musician.name) for musician in self.musicians.values())
        self.shared = frozenset(key for key, count in folded.items() if count > 1)

    def of(self, musician_id: int) -> _Identity | None:
        musician = self.musicians.get(musician_id)
        if musician is None:
            return None
        if (item := self.pinned.get(musician_id)) is not None:
            return _Identity(item.label or musician.name, item.qid)
        return None if name_key(musician.name) in self.shared else _Identity(musician.name, None)


def pin_musicians(
    musicians: Iterable[Musician], items_by_article: dict[tuple[str, str], WikidataItem], tally: Counter[str]
) -> dict[int, WikidataItem]:
    """The Wikidata item each musician's own links agree on and whose years fit.

    A musician whose articles lead to two items pins to neither, and an item two
    musicians arrive at pins nobody: a wrong QID is a hard cannot-link in person
    dedupe.
    """
    found: dict[int, WikidataItem] = {}
    for musician in musicians:
        items = {item.qid: item for article in musician.wikipedia if (item := items_by_article.get(article))}
        if len(items) > 1:
            tally["QIDs refused (links disagree)"] += 1
            continue
        if not items:
            continue
        item = next(iter(items.values()))
        if confirms_person(item, musician.birth_year, musician.death_year):
            found[musician.id] = item
        else:
            tally["QIDs rejected (not this person)"] += 1
    taken = Counter(item.qid for item in found.values())
    kept = {mid: item for mid, item in found.items() if taken[item.qid] == 1}
    tally["QIDs refused (two musicians)"] += len(found) - len(kept)
    tally["people pinned to a QID"] = len(kept)
    return kept


def _teacher_claims(teacher_ids: Iterable[int], people: _People, tally: Counter[str]) -> list[SourceClaim]:
    claims: list[SourceClaim] = []
    for teacher_id in teacher_ids:
        identity = people.of(teacher_id)
        if identity is None:
            tally["teacher links dropped (unknown or shared name)"] += 1
            continue
        claim = SourceClaim("student_of", PERSON, identity.label, object_wikidata_id=identity.qid)
        if claim not in claims:
            tally["teacher links"] += 1
            claims.append(claim)
    return claims


def _person_claims(
    musician: Musician,
    identity: _Identity,
    teacher_ids: Iterable[int],
    people: _People,
    tally: Counter[str],
) -> list[SourceClaim]:
    claims: list[SourceClaim] = []
    if identity.label != musician.name:
        # Named by the Wikidata label: the site's spelling is still a name they go by.
        claims.append(SourceClaim("also_known_as", value=musician.name))
    if musician.birth_year:
        claims.append(SourceClaim("born_on", value=musician.birth_year))
    if musician.death_year:
        claims.append(SourceClaim("died_on", value=musician.death_year))
    if born_in := place_name(musician.birth_place):
        claims.append(SourceClaim("born_in", "place", born_in))
    if died_in := place_name(musician.death_place):
        claims.append(SourceClaim("died_in", "place", died_in))
    claims += [SourceClaim("citizen_of", "place", country) for country in dict.fromkeys(musician.countries)]
    claims += role_claims(musician.roles)
    claims += _teacher_claims(teacher_ids, people, tally)
    return claims


def _person_raw(musician: Musician, related: Iterable[int], people: _People) -> dict[str, Any]:
    """Every fact the record states; never its prose."""
    return {
        "page_url": page_url(musician.slug),
        "musician_id": musician.id,
        "slug": musician.slug,
        "site_name": musician.name,
        "birth_place": musician.birth_place,
        "death_place": musician.death_place,
        "roles": [key for key, _ in musician.roles],
        "styles": list(musician.styles),
        "schools": list(musician.schools),
        "organizations": [
            {"name": name, "relationship_types": list(kinds)} for name, kinds in musician.organizations
        ],
        "importance": musician.importance,
        "source_links": list(musician.source_links),
        "related_to": sorted(
            people.musicians[other].slug for other in set(related) if other in people.musicians
        ),
    }


class MusicLineageAdapter(HttpSourceAdapter[EntityDocument]):
    name = SOURCE_NAME
    base_url = BASE_URL
    cadence = RefreshCadence.YEARLY
    request_delay_s = REQUEST_DELAY_S
    # No min_request_delay_s: some 150 requests in all, so going faster saves
    # nothing worth asking a small site for.

    def scrape(self, session: SourceSession, max_pages: int | None = None) -> Iterator[EntityDocument]:
        """Read the catalogue, resolve QIDs, then yield one person per nameable musician.

        ``max_pages`` caps the mentorship pages, for test runs.
        """
        ingested_at = datetime.now(UTC)
        tally: Counter[str] = Counter()
        musicians = [m for row in fetch_musicians(session) if (m := parse_musician(row)) is not None]
        if not musicians:
            # Finishing "successfully" with no records would hide an API change.
            raise RuntimeError("musiclineage: the API listed no musicians")
        mentorships = {
            m.id: m
            for row in iter_mentorships(session, max_pages)
            if (m := parse_mentorship(row)) is not None
        }
        teachers, related = self._links(mentorships.values(), tally)

        articles = {article for musician in musicians for article in musician.wikipedia}
        qids = wikipedia_qids(session, articles)
        items = wikidata_items(session, qids.values())
        items_by_article = {article: items[qid] for article, qid in qids.items() if qid in items}
        people = _People(musicians, pin_musicians(musicians, items_by_article, tally))

        for musician in musicians:
            identity = people.of(musician.id)
            if identity is None:
                tally["people dropped (shared name)"] += 1
                continue
            tally["people"] += 1
            yield EntityDocument(
                id=str(musician.id),
                # Ingest pins a record to a QID through its URL alone.
                url=f"{_WIKIDATA_PAGE}{identity.qid}" if identity.qid else page_url(musician.slug),
                source_name=self.name,
                ingested_at=ingested_at,
                name=identity.label,
                kind=PERSON,
                raw=_person_raw(musician, related[musician.id], people),
                claims=tuple(_person_claims(musician, identity, teachers[musician.id], people, tally)),
            )
        log.info("musiclineage: %s", ", ".join(f"{count} {what}" for what, count in sorted(tally.items())))

    @staticmethod
    def _links(
        mentorships: Iterable[Mentorship], tally: Counter[str]
    ) -> tuple[dict[int, list[int]], dict[int, list[int]]]:
        """Each pupil's teachers, and each musician's undirected relations."""
        teachers: dict[int, list[int]] = defaultdict(list)
        related: dict[int, list[int]] = defaultdict(list)
        for link in mentorships:
            if link.from_id == link.to_id:
                continue
            if link.is_teaching:
                teachers[link.to_id].append(link.from_id)
            else:
                tally["links kept in raw (not studied_under)"] += 1
                related[link.from_id].append(link.to_id)
                related[link.to_id].append(link.from_id)
        return teachers, related
