"""The release's JSON-LD nodes, read into the few fields this source uses.

Pure functions from the nodes of one file to records keyed on their id. An id
is the node's URI without the ``http://data.carnegiehall.org/`` in front
(``events/8195``, ``names/52002``), which is stable across releases.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any, cast

from .fetch import Node

NAMESPACE = "http://data.carnegiehall.org/"
_ROLE = NAMESPACE + "vocabulary/roles/"
_RELATOR = "http://id.loc.gov/vocabulary/relators/"
#: A work with one of these is somebody's version of the creator's work.
_ARRANGERS = (_RELATOR + "arr", _RELATOR + "trc")

_WIKIDATA = re.compile(r"https?://www\.wikidata\.org/(?:entity|wiki)/(Q\d+)")
_MUSICBRAINZ = re.compile(r"https?://musicbrainz\.org/(artist|work)/([0-9a-f-]{36})")


@dataclass(frozen=True)
class Name:
    """A person or a group, whether they composed or performed."""

    id: str
    label: str
    is_person: bool
    born: str | None = None
    died: str | None = None
    wikidata: tuple[str, ...] = ()
    musicbrainz: tuple[str, ...] = ()

    @property
    def is_named(self) -> bool:
        """Whether the label names someone. The archive writes what it does not
        know in brackets: ``[unnamed orchestra]``, ``[first name unknown] Engel``."""
        return bool(self.label) and "[" not in self.label


@dataclass(frozen=True)
class Work:
    id: str
    title: str
    is_music: bool
    creator: str | None
    created: str | None = None
    arrangers: tuple[str, ...] = ()
    wikidata: tuple[str, ...] = ()
    musicbrainz: tuple[str, ...] = ()


@dataclass(frozen=True)
class Event:
    id: str
    title: str
    starts: str
    venue: str | None
    types: tuple[str, ...]
    genres: tuple[str, ...]
    conductors: tuple[str, ...]
    orchestras: tuple[str, ...]


@dataclass(frozen=True)
class Performance:
    """One work at one event, and who performed it in which role."""

    id: str
    event: str
    work: str
    comment: str | None
    credits: tuple[tuple[str, str], ...]  # (role, name id)


def _short(uri: str) -> str:
    return uri.removeprefix(NAMESPACE)


def _refs(node: Node, key: str) -> tuple[str, ...]:
    """The ids of the nodes *key* points at."""
    values = cast(list[dict[str, str]], node.get(key) or [])
    return tuple(_short(value["@id"]) for value in values)


def _text(value: Any) -> str:
    """A literal, which is either plain or ``{"@value": ..., "@language": ...}``."""
    if isinstance(value, dict):
        value = cast(dict[str, Any], value).get("@value")
    return " ".join(value.split()) if isinstance(value, str) else ""


def _matches(node: Node, pattern: re.Pattern[str]) -> Iterator[re.Match[str]]:
    for uri in _refs(node, "exactMatch"):
        if match := pattern.fullmatch(uri):
            yield match


def _wikidata(node: Node) -> tuple[str, ...]:
    return tuple(sorted({match[1] for match in _matches(node, _WIKIDATA)}))


def _musicbrainz(node: Node, kind: str) -> tuple[str, ...]:
    return tuple(sorted({match[2] for match in _matches(node, _MUSICBRAINZ) if match[1] == kind}))


def labels(nodes: Iterable[Node]) -> dict[str, str]:
    """Id to label, for the genres."""
    return {_short(node["@id"]): _text(node.get("label")) for node in nodes}


def venues(nodes: Iterable[Node]) -> dict[str, str]:
    """Id to the venue as an address reads it: its hall, building and city.

    The rooms of Carnegie Hall are nodes of their own ("Main Hall"), contained in
    the building. The other venues are where it presented a concert elsewhere in
    the city.
    """
    by_id = {_short(node["@id"]): node for node in nodes}
    result: dict[str, str] = {}
    for venue_id, node in by_id.items():
        parts = [_text(node.get("label"))]
        parts += [_text(by_id[parent].get("label")) for parent in _refs(node, "containedInPlace")[:1]]
        result[venue_id] = ", ".join([*dict.fromkeys(filter(None, parts)), "New York"])
    return result


def names(nodes: Iterable[Node]) -> dict[str, Name]:
    result: dict[str, Name] = {}
    for node in nodes:
        name_id = _short(node["@id"])
        result[name_id] = Name(
            id=name_id,
            label=_text(node.get("label")),
            is_person="Person" in node["@type"],
            born=_text(node.get("birthDate")) or None,
            died=_text(node.get("deathDate")) or None,
            wikidata=_wikidata(node),
            musicbrainz=_musicbrainz(node, "artist"),
        )
    return result


def works(nodes: Iterable[Node]) -> dict[str, Work]:
    result: dict[str, Work] = {}
    for node in nodes:
        work_id = _short(node["@id"])
        result[work_id] = Work(
            id=work_id,
            title=_text(node.get("label")),
            is_music="MusicComposition" in node["@type"],
            creator=next(iter(_refs(node, "creator")), None),
            created=_text(node.get("dateCreated")) or None,
            arrangers=tuple(dict.fromkeys(ref for key in _ARRANGERS for ref in _refs(node, key))),
            wikidata=_wikidata(node),
            musicbrainz=_musicbrainz(node, "work"),
        )
    return result


def events(nodes: Iterable[Node], genres: dict[str, str]) -> dict[str, Event]:
    result: dict[str, Event] = {}
    for node in nodes:
        event_id = _short(node["@id"])
        result[event_id] = Event(
            id=event_id,
            title=_text(node.get("label")),
            starts=_text(node.get("startDate")),
            venue=next(iter(_refs(node, "location")), None),
            types=tuple(sorted(node.get("eventTypes") or ())),
            genres=tuple(sorted(genres[ref] for ref in _refs(node, "eventGenres") if ref in genres)),
            conductors=_refs(node, "conductor"),
            orchestras=_refs(node, "orchestra"),
        )
    return result


def performances(nodes: Iterable[Node]) -> Iterator[Performance]:
    for node in nodes:
        performance_id = _short(node["@id"])
        work = next(iter(_refs(node, "workPerformed")), None)
        if work is None:
            continue
        yield Performance(
            id=performance_id,
            event=performance_id.rpartition("/")[0],
            work=work,
            comment=_text(node.get("comment")) or None,
            credits=tuple(
                (key.removeprefix(_ROLE).replace("_", " "), ref)
                for key in node
                if key.startswith(_ROLE)
                for ref in _refs(node, key)
            ),
        )
