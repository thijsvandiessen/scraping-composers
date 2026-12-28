"""Entity records for the people and groups on the kept programmes.

Every composer gets a record. A performer gets one with at least
:data:`MIN_CONCERTS` concerts or an outside id: two in three names were credited
here once and nowhere else (a school orchestra's players, a choir's soloists), and
each would be one more name for the person model to compare. Their credits stay on
the concert, by name.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field

from composer_schema import strip_diacritics

from .. import SourceClaim, SourceRecord
from .dataset import NAMESPACE, Name, Work
from .programmes import Programme

MIN_CONCERTS = 2

#: Roles that say someone took part, not what they play or sing.
_NOT_PLAYED = frozenset({"conductor", "director", "performer", "unspecified instrument"})


@dataclass
class _Seen:
    """What one name did across the kept programmes."""

    composed: bool = False
    concerts: set[str] = field(default_factory=set[str])
    roles: set[str] = field(default_factory=set[str])


def _collect(programmes: Iterable[Programme], works: Mapping[str, Work]) -> dict[str, _Seen]:
    seen: defaultdict[str, _Seen] = defaultdict(_Seen)

    def perform(name_id: str, role: str, event_id: str) -> None:
        seen[name_id].concerts.add(event_id)
        seen[name_id].roles.add(role)

    for programme in programmes:
        event = programme.event
        for ref in event.conductors:
            perform(ref, "conductor", event.id)
        for ref in event.orchestras:
            perform(ref, "orchestra", event.id)
        for performance in programme.performances:
            creator = works[performance.work].creator
            if creator is not None:
                seen[creator].composed = True
            for role, ref in performance.credits:
                perform(ref, role, event.id)
    return dict(seen)


def _key(label: str) -> str:
    return strip_diacritics(label).casefold()


def _record(name: Name, seen: _Seen, *, namesakes: bool) -> SourceRecord:
    claims: list[SourceClaim] = []
    if name.is_person:
        if seen.composed:
            claims.append(SourceClaim("has_profession", "profession", "composer"))
        if "conductor" in seen.roles:
            claims.append(SourceClaim("has_profession", "profession", "conductor"))
        claims.extend(SourceClaim("performs_as", value=role) for role in sorted(seen.roles - _NOT_PLAYED))
    if not namesakes:
        if name.is_person and name.born:
            claims.append(SourceClaim("born_on", value=name.born))
        if name.is_person and name.died:
            claims.append(SourceClaim("died_on", value=name.died))
        claims.extend(SourceClaim("musicbrainz_id", value=mbid) for mbid in name.musicbrainz)
    return SourceRecord(
        external_id=name.id,
        name=name.label,
        url=NAMESPACE + name.id,
        kind="person" if name.is_person else "ensemble",
        raw={
            "born": name.born,
            "died": name.died,
            "wikidata": list(name.wikidata),
            "musicbrainz": list(name.musicbrainz),
            "roles": sorted(seen.roles),
            "concert_count": len(seen.concerts),
        },
        claims=tuple(claims),
    )


def records(
    programmes: Iterable[Programme], works: Mapping[str, Work], names: Mapping[str, Name]
) -> Iterator[SourceRecord]:
    """The records, in the order the programmes name them.

    The warehouse keys a person on their name, so two people of one name become
    one entity there. Neither's dates or MusicBrainz id is claimed then: the
    tenor Robert White born in 1936 is not the composer born in 1538.
    """
    seen = {ref: did for ref, did in _collect(programmes, works).items() if ref in names}
    holders = Counter(_key(names[ref].label) for ref in seen)
    for ref, did in seen.items():
        name = names[ref]
        known = did.composed or len(did.concerts) >= MIN_CONCERTS or name.wikidata or name.musicbrainz
        if name.is_named and known:
            yield _record(name, did, namesakes=holders[_key(name.label)] > 1)
