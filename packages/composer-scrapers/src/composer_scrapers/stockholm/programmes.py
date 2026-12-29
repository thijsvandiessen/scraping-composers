"""The concerts, works and people of the Stockholm Concert Database.

``Konserter`` holds the events, ``konsert_verk`` which works each had and
``konsert_aktör`` who took part. ``Aktör`` is everyone, composers and orchestras
included, and ``Verk.fk_aktör_ID`` a work's composer. Performers belong to the
event, not to a work.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import date
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import unquote, urlsplit

from .. import SourceClaim, SourceRecord, SourceWorkMention
from .._titles import is_only_a_kind
from .access import Row, Value
from .fetch import BASE_URL
from .titles import english_title

#: Events that are not concerts, by the ids of ``konserttyp``: balls, dances and
#: lectures, and music during a lecture or a dinner.
NOT_CONCERTS = frozenset(
    {"Ball", "Dance", "Dance with music department", "Lecture", "Music during lectures",
     "Music during dinner or other refreshments"}
)  # fmt: skip
#: A performer gets a record from this many concerts on.
MIN_CONCERTS = 2

_CONDUCTOR, _MUSICIAN = "Conductor/Leader", "Musician"
_ORGANIZATION = "Organization"
_VOICE = "Vocal"
#: ``Instrument`` rows that are an ensemble or a job, not something one plays.
_NOT_PLAYED = frozenset({"Orchestra", "Choir", "Conductor", "Recitation"})

#: "Ospecificerad orkester", "Militärorkester (ospec)", "Fullstämmig orkester", "Musiker".
_NOBODY = re.compile(r"ospec|^fullstämmig orkester$|^musiker$|^musikälskar|\*|^trad\.?$", re.IGNORECASE)
#: What the editors added to a name: "[Loewe]", "(m:me)", a title or "Hr".
_ASIDE = re.compile(r"\s*(?:,?\s*https?://.*|\[[^\]]*\]|\([^)]*\)|\?)")
_TITLES = re.compile(
    r"[\s,.]+(?:direktör|dir|kapellmästare|hr|herr|fru|fröken|frk|m:me|m:lle?)\.?$", re.IGNORECASE
)
_PREFIXES = re.compile(r"\b(?:hr|fru|fröken|frk|dir|direktör)\b\.?\s+(?=[A-ZÅÄÖ])", re.IGNORECASE)
#: No one born or dead outside these years is on a programme.
_YEARS = range(1000, 2025)
_LONGEST_LIFE = 105
#: How alike two spellings of a surname are: "Davidoff" and "Davydov" are 0.67.
_SAME_SURNAME = 0.6


@dataclass(frozen=True)
class Actor:
    """Anyone in the database: *name* as the project uses it, *listed* as the
    database has it."""

    id: int
    name: str
    listed: str
    identified: bool
    organization: bool
    born: int | None
    died: int | None
    link: str | None


@dataclass(frozen=True)
class Event:
    id: int
    date: date
    title: str
    venue: str | None
    type: str | None


@dataclass
class _Participants:
    conductors: list[Actor] = field(default_factory=list[Actor])
    ensembles: list[Actor] = field(default_factory=list[Actor])
    soloists: list[tuple[Actor, str | None]] = field(default_factory=list[tuple[Actor, str | None]])


@dataclass
class _Seen:
    composed: bool = False
    conducted: bool = False
    concerts: set[int] = field(default_factory=set[int])
    disciplines: set[str] = field(default_factory=set[str])


def _int(value: Value) -> int:
    if not isinstance(value, int):
        raise TypeError(f"expected a whole number, got {value!r}")
    return value


def _str(value: Value) -> str:
    return value.strip() if isinstance(value, str) else ""


def clean_name(name: str) -> str:
    """The name without the editors' asides and titles: "Löwe [Loewe], Johann Carl"
    is "Löwe, Johann Carl", "Berens, Herman, d.ä" "Berens, Herman d.ä"."""
    name = _TITLES.sub("", _PREFIXES.sub("", _ASIDE.sub("", name))).strip(" ,")
    surname, *given = (part.strip() for part in name.split(","))
    return f"{surname}, {' '.join(given)}" if any(given) else surname


def linked_name(link: str | None, listed: str) -> str | None:
    """The name of the Wikipedia article the editors linked *listed* to. The
    database spells many names its own way: "Ludvig van Beethoven", "Giacomo
    Rossini", "Anton Rubenstein". None where the article has another surname: it
    is about the person's quartet, or gives a name the programmes didn't."""
    parts = urlsplit(link or "")
    if not parts.netloc.endswith(".wikipedia.org") or not parts.path.startswith("/wiki/"):
        return None
    name = _ASIDE.sub("", unquote(parts.path.removeprefix("/wiki/")).replace("_", " ")).strip()
    surname, words = listed.partition(",")[0].casefold(), name.casefold().split()
    alike = any(
        SequenceMatcher(None, surname, " ".join(words[start:])).ratio() >= _SAME_SURNAME
        for start in range(1, len(words))
    )
    return name if alike else None


def _life(born: Value, died: Value) -> tuple[int | None, int | None]:
    """Birth and death year. Neither when they can't both be right (Mendelssohn,
    1809-1947), since the file doesn't say which one is wrong."""
    first = born if isinstance(born, int) and born in _YEARS else None
    last = died if isinstance(died, int) and died in _YEARS else None
    if first and last and not 0 < last - first <= _LONGEST_LIFE:
        return None, None
    return first, last


def _read_actors(table: Callable[[str], list[Row]]) -> dict[Value, Actor]:
    kinds = _labels(table("Aktör_typ"), "aktör_typ_ID", "aktör_typ_eng")
    actors: dict[Value, Actor] = {}
    for row in table("Aktör"):
        name = clean_name(_str(row["aktör_namn"]))
        if row["fk_aktör_typ_ID"] is None or not name or _NOBODY.search(_str(row["aktör_namn"])):
            continue  # untyped are the initials and asterisks of the anonymous
        born, died = _life(row["aktör_född"], row["aktör_död"])
        organization = kinds.get(row["fk_aktör_typ_ID"]) == _ORGANIZATION
        link = _str(row["aktör_URL"]).strip("#") or None
        article = None if organization else linked_name(link, name)
        actors[row["aktör_ID"]] = Actor(
            id=_int(row["aktör_ID"]),
            name=article or name,
            listed=name,
            # "Surname, Given" gives more than a surname; an ensemble has one name
            identified=organization or article is not None or "," in name,
            organization=organization,
            born=born,
            died=died,
            link=link,
        )
    # Two people one article name would make one (Carl Arnold, father and son) keep
    # the names the database gives them.
    articles: defaultdict[str, set[str]] = defaultdict(set)
    for actor in actors.values():
        if actor.name != actor.listed:
            articles[actor.name].add((actor.link or "").rpartition("/")[2])
    shared = {name for name, titles in articles.items() if len(titles) > 1}
    return {
        key: replace(actor, name=actor.listed) if actor.name in shared else actor
        for key, actor in actors.items()
    }


class Database:
    """The file's tables, joined. *table* reads one by name."""

    def __init__(self, table: Callable[[str], list[Row]]) -> None:
        self._actors = _read_actors(table)
        venues = _labels(table("Lokal"), "lokal_ID", "lokal_namn")
        types = _labels(table("konserttyp"), "konserttyp_ID", "konserttyp_namn_eng")
        self._events: dict[Value, Event] = {}
        for row in table("Konserter"):
            held, type_ = row["konsert_datum"], types.get(row["fk_konserttyp_ID"])
            if not isinstance(held, date) or type_ in NOT_CONCERTS:
                continue
            venue = venues.get(row["fk_lokal_ID"])
            self._events[row["konsert_ID"]] = Event(
                id=_int(row["konsert_ID"]),
                date=held,
                title=_str(row["konsert_namn"]),
                venue=f"{venue}, Stockholm" if venue else "Stockholm",
                type=type_,
            )
        self.left_out: Counter[str] = Counter()
        self._works = self._read_works(table)
        self._participants = self._read_participants(table)

    def _read_works(self, table: Callable[[str], list[Row]]) -> list[tuple[int, Event, Row, Actor, str]]:
        """Every performance of an identifiable work: (id, event, work, composer, title)."""
        works = {row["verk_ID"]: row for row in table("Verk")}
        found: list[tuple[int, Event, Row, Actor, str]] = []
        for row in table("konsert_verk"):
            event, work = self._events.get(row["fk_konsert_ID"]), works.get(row["fk_verk_ID"])
            if event is None or work is None:
                self.left_out["not at a concert"] += 1
                continue
            composer = self._actors.get(work["fk_aktör_ID"])
            title = english_title(_str(work["verk_namn"]))
            if composer is None or composer.organization or not composer.identified:
                self.left_out["no composer identified"] += 1
            elif title is None or is_only_a_kind(title):
                self.left_out["the title does not say which work"] += 1
            else:
                found.append((_int(row["konsert_verk_ID"]), event, work, composer, title))
        return sorted(found, key=lambda performance: (performance[1].id, performance[0]))

    def _read_participants(self, table: Callable[[str], list[Row]]) -> dict[int, _Participants]:
        roles = _labels(table("Roll"), "roll_ID", "roll_namn_eng")
        instruments = _labels(table("Instrument"), "instrument_ID", "instrument_namn_eng")
        events: defaultdict[int, _Participants] = defaultdict(_Participants)
        for row in table("konsert_aktör"):
            role, actor = roles.get(row["fk_roll_ID"]), self._actors.get(row["fk_aktör_ID"])
            if actor is None or role not in (_CONDUCTOR, _MUSICIAN):
                continue
            participants = events[_int(row["fk_konsert_ID"])]
            instrument = instruments.get(row["fk_instrument_ID"])
            if actor.organization:
                participants.ensembles.append(actor)
            elif role == _CONDUCTOR or instrument == "Conductor":
                participants.conductors.append(actor)
            else:
                played = None if instrument is None or instrument in _NOT_PLAYED else instrument.lower()
                participants.soloists.append((actor, "voice" if instrument == _VOICE else played))
        return dict(events)

    def mentions(self) -> Iterator[SourceWorkMention]:
        """One work mention per performance, each carrying its concert."""
        for performance_id, event, work, composer, title in self._works:
            took_part = self._participants.get(event.id, _Participants())
            raw: dict[str, Any] = {
                "concert_id": str(event.id),
                "url": BASE_URL,
                "title": event.title,
                "date": event.date.isoformat(),
                "venue": event.venue,
                "event_type": event.type,
                "work": title,
                "printed_title": work["verk_namn"],
                "work_id": work["verk_ID"],
                "composer": composer.name,
                "composer_id": composer.id,
                "listed_composer": composer.listed,
                "conductors": _names(took_part.conductors),
                "soloists": [
                    {"name": actor.name, "discipline": played}
                    for actor, played in dict.fromkeys(took_part.soloists)
                ],
                "ensembles": _names(took_part.ensembles),
            }
            yield SourceWorkMention(
                external_id=str(performance_id), title=title, composer=composer.name, raw=raw
            )

    def records(self) -> Iterator[SourceRecord]:
        """A record per composer of a loaded work, and per person or group that
        performed at :data:`MIN_CONCERTS` of the loaded concerts."""
        seen: defaultdict[int, _Seen] = defaultdict(_Seen)
        loaded: dict[int, None] = {}
        for _, event, _, composer, _ in self._works:
            seen[composer.id].composed = True
            loaded[event.id] = None
        for event_id in loaded:
            took_part = self._participants.get(event_id, _Participants())
            for actor in (*took_part.conductors, *took_part.ensembles):
                seen[actor.id].concerts.add(event_id)
            for actor in took_part.conductors:
                seen[actor.id].conducted = True
            for actor, played in took_part.soloists:
                seen[actor.id].concerts.add(event_id)
                if played:
                    seen[actor.id].disciplines.add(played)
        for actor_id, did in seen.items():
            actor = self._actors[actor_id]
            if actor.identified and (did.composed or len(did.concerts) >= MIN_CONCERTS):
                yield _record(actor, did)


def _labels(rows: list[Row], key: str, label: str) -> dict[Value, str]:
    return {row[key]: _str(row[label]) for row in rows}


def _names(actors: list[Actor]) -> list[str]:
    return list(dict.fromkeys(actor.name for actor in actors))


def _record(actor: Actor, did: _Seen) -> SourceRecord:
    claims: list[SourceClaim] = []
    if not actor.organization:
        if did.composed:
            claims.append(SourceClaim("has_profession", "profession", "composer"))
        if did.conducted:
            claims.append(SourceClaim("has_profession", "profession", "conductor"))
        claims.extend(SourceClaim("performs_as", value=played) for played in sorted(did.disciplines))
        if actor.born:
            claims.append(SourceClaim("born_on", value=str(actor.born)))
        if actor.died:
            claims.append(SourceClaim("died_on", value=str(actor.died)))
        if actor.listed != actor.name:
            claims.append(SourceClaim("also_known_as", value=actor.listed))
    return SourceRecord(
        external_id=f"actors/{actor.id}",
        name=actor.name,
        url=BASE_URL,
        kind="ensemble" if actor.organization else "person",
        raw={
            "listed": actor.listed,
            "born": actor.born,
            "died": actor.died,
            "link": actor.link,
            "disciplines": sorted(did.disciplines),
            "concert_count": len(did.concerts),
        },
        claims=tuple(claims),
    )
