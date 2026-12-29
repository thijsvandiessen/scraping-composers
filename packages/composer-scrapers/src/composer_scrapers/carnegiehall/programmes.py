"""Which events are concerts this project wants, and the works played at them.

The dataset holds every event in the building since 1891: also the lectures,
graduations, rallies and rock concerts. :func:`concert_programmes` keeps the
concerts that programme a work by a named composer, and :func:`mentions` turns
each into one work mention per work.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from .. import SourceWorkMention
from .dataset import NAMESPACE, Event, Name, Performance, Work

#: The archive tags an event with a genre only when it is something other than a
#: concert of classical music. These two are staged or sung to the same works.
CLASSICAL_GENRES = frozenset({"opera", "dance"})

#: Event types that are no performance for an audience. An event that is also
#: something else ("lecture", "solo recital") stays.
NOT_CONCERTS = frozenset(
    {
        "audition",
        "awards ceremony",
        "conference",
        "debate",
        "exhibition",
        "fashion show",
        "lecture",
        "master class",
        "meeting",
        "open rehearsal",
        "pre-concert lecture",
        "reception",
        "recording session",
        "rehearsal",
        "screening",
        "symposium",
        "travelogue",
        "workshop",
    }
)

#: Orchestras whose own archive is a source here, so their concerts at Carnegie
#: Hall are already loaded, with the date that archive reaches (None: it is kept
#: up). Of the New York Philharmonic's 5,056 events here, 5,037 fall on a date
#: its own archive has it in the hall. The orchestras it merged with are in that
#: archive too.
ARCHIVED_ELSEWHERE: Mapping[str, str | None] = {
    "names/24999": "2017-07-01",  # New York Philharmonic
    "names/39469": None,  # New York Symphony Orchestra
    "names/69567": None,  # National Symphony Orchestra (New York)
    "names/32088": None,  # Vienna Philharmonic Orchestra
    "names/36624": None,  # Royal Concertgebouw Orchestra
}

#: "Anonymous", "Various Composers", "Unknown composer of folk songs".
_NO_COMPOSER = re.compile(r"^(?:anonymous$|various composers$|unknown\b)", re.IGNORECASE)
#: "Selections (unspecified)", "Nocturne (unspecified)": the programme did not say.
_NO_TITLE = re.compile(r"\(unspecified\)", re.IGNORECASE)

WORLD_PREMIERE = "world premiere"


@dataclass(frozen=True)
class Programme:
    event: Event
    performances: tuple[Performance, ...]


def is_concert(event: Event) -> bool:
    """Whether *event* is a concert of the kind the other sources hold."""
    if not CLASSICAL_GENRES.issuperset(event.genres):
        return False
    return not event.types or not NOT_CONCERTS.issuperset(event.types)


def is_archived_elsewhere(event: Event) -> bool:
    for orchestra in event.orchestras:
        if orchestra in ARCHIVED_ELSEWHERE:
            until = ARCHIVED_ELSEWHERE[orchestra]
            if until is None or event.starts < until:
                return True
    return False


def composer_of(work: Work, names: Mapping[str, Name]) -> Name | None:
    """The composer *work* is by, or None when the archive names nobody."""
    composer = names.get(work.creator or "")
    if composer is None or not composer.is_named or _NO_COMPOSER.search(composer.label):
        return None
    return composer


def _names_a_work(work: Work | None, names: Mapping[str, Name]) -> bool:
    return (
        work is not None
        and work.is_music
        and bool(work.title)
        and _NO_TITLE.search(work.title) is None
        and composer_of(work, names) is not None
    )


def _position(performance: Performance) -> tuple[int, str]:
    """The place in the programme: ``events/8195/work_04`` is the fourth."""
    number = performance.id.rpartition("_")[2]
    return int(number) if number.isdigit() else 0, performance.id


def concert_programmes(
    events: Mapping[str, Event],
    performances: Iterable[Performance],
    works: Mapping[str, Work],
    names: Mapping[str, Name],
) -> tuple[list[Programme], Counter[str]]:
    """The concerts to load, in id order, and how many events were left out and why."""
    played: defaultdict[str, list[Performance]] = defaultdict(list)
    for performance in performances:
        if _names_a_work(works.get(performance.work), names):
            played[performance.event].append(performance)
    kept: list[Programme] = []
    left_out: Counter[str] = Counter()
    for event_id in sorted(events, key=lambda e: (len(e), e)):
        event = events[event_id]
        if not is_concert(event):
            left_out["not a classical concert"] += 1
        elif event_id not in played:
            left_out["no work by a named composer"] += 1
        elif is_archived_elsewhere(event):
            left_out["in the orchestra's own archive"] += 1
        else:
            kept.append(Programme(event, tuple(sorted(played[event_id], key=_position))))
    return kept, left_out


def shared_ids(works: Iterable[Work]) -> frozenset[str]:
    """The Wikidata and MusicBrainz ids several works carry.

    The archive matched its works by title, and now and then gave two one id:
    Chopin's and Shostakovich's preludes in C major, or K. 378 and K. 454. The
    warehouse merges works on such an id, so one that isn't unique is not used.
    """
    counts = Counter(external for work in works for external in {*work.wikidata, *work.musicbrainz})
    return frozenset(external for external, count in counts.items() if count > 1)


def _participants(
    programme: Programme, performance: Performance, names: Mapping[str, Name]
) -> dict[str, Any]:
    """Who performed one work, the event's conductor and orchestra included."""
    event = programme.event
    credits = [
        *(("conductor", ref) for ref in event.conductors),
        *(("orchestra", ref) for ref in event.orchestras),
        *performance.credits,
    ]
    conductors: list[str] = []
    ensembles: list[str] = []
    soloists: list[tuple[str, str]] = []
    for role, ref in credits:
        name = names.get(ref)
        if name is None or not name.is_named:
            continue
        if not name.is_person:
            ensembles.append(name.label)
        elif role == "conductor":
            conductors.append(name.label)
        else:
            soloists.append((name.label, role))
    return {
        "conductors": list(dict.fromkeys(conductors)),
        "soloists": [{"name": label, "discipline": role} for label, role in dict.fromkeys(soloists)],
        "ensembles": list(dict.fromkeys(ensembles)),
    }


def mentions(
    programme: Programme,
    works: Mapping[str, Work],
    names: Mapping[str, Name],
    venues: Mapping[str, str],
    shared: frozenset[str],
) -> Iterator[SourceWorkMention]:
    """One work mention per work on the programme, each carrying the concert."""
    event = programme.event
    date, _, time = event.starts.partition("T")
    venue = venues.get(event.venue or "")
    for performance in programme.performances:
        work = works[performance.work]
        composer = names[work.creator or ""]  # concert_programmes keeps no work without one
        raw: dict[str, Any] = {
            "concert_id": event.id.rpartition("/")[2],
            "url": NAMESPACE + event.id,
            "title": event.title,
            "date": date,
            "time": time,
            "venue": venue,
            "event_types": list(event.types),
            "genres": list(event.genres),
            "work": work.title,
            "work_id": work.id,
            "composer": composer.label,
            "composer_id": composer.id,
            "composed": work.created,
            "arrangers": [names[ref].label for ref in work.arrangers if ref in names],
            "comment": performance.comment,
            **_participants(programme, performance, names),
        }
        items = [qid for qid in work.wikidata if qid not in shared]
        if len(items) == 1:
            raw["item"] = items[0]
        if recorded := [mbid for mbid in work.musicbrainz if mbid not in shared]:
            raw["musicbrainz_work"] = recorded
        # Of an arrangement, the first performance is not the work's.
        if performance.comment == WORLD_PREMIERE and not work.arrangers:
            raw["premiere"] = {"date": date, "place": venue}
        yield SourceWorkMention(
            external_id=performance.id, title=work.title, composer=composer.label, raw=raw
        )
