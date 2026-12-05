"""What the Music Lineage API states about a musician and a mentorship: facts only.

A musician (``/api/musicians``) carries years, birth and death place, countries,
roles, styles, schools, the organisations they studied or worked at, an
``importance`` from 1 to 3, and ``source_links``: mostly Wikipedia articles,
four in five of them Russian. Its ``description`` is the site's own prose and is
not kept.

A mentorship (``/api/mentorships``) joins two musicians by ID. Its one attribute
says what kind: ``studied_under`` (directional, ``from`` taught ``to``) or
``related_to`` (undirected). Its description is prose too.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import unquote, urlparse

__all__ = [
    "STUDIED_UNDER",
    "Mentorship",
    "Musician",
    "parse_mentorship",
    "parse_musician",
    "place_name",
    "wikipedia_article",
]

#: The attribute of a teaching link.
STUDIED_UNDER = "studied_under"

_YEAR = re.compile(r"^\d{1,4}$")
#: "Ur" is the shortest place name a source plausibly gives.
_SHORTEST_PLACE = 2
_WIKIPEDIA_HOST = re.compile(r"^([a-z-]+)\.(?:m\.)?wikipedia\.org$")


@dataclass(frozen=True)
class Musician:
    id: int
    slug: str
    name: str
    birth_year: str | None
    death_year: str | None
    birth_place: str | None
    death_place: str | None
    #: Country names, as the API spells them ("United States").
    countries: tuple[str, ...]
    #: ``(key, name)`` pairs: ``("film_composer", "Film composer")``.
    roles: tuple[tuple[str, str], ...]
    styles: tuple[str, ...]
    schools: tuple[str, ...]
    #: ``(name, relationship types)``: ``("Fontainebleau Schools", ("studied",))``.
    organizations: tuple[tuple[str, tuple[str, ...]], ...]
    importance: int | None
    source_links: tuple[str, ...]

    @property
    def wikipedia(self) -> tuple[tuple[str, str], ...]:
        """The ``(language, title)`` of every Wikipedia article it links."""
        return tuple(article for link in self.source_links if (article := wikipedia_article(link)))


@dataclass(frozen=True)
class Mentorship:
    id: int
    #: The ``from`` musician: the teacher of a ``studied_under`` link.
    from_id: int
    to_id: int
    kinds: tuple[str, ...]
    directional: bool

    @property
    def is_teaching(self) -> bool:
        return self.directional and STUDIED_UNDER in self.kinds


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return " ".join(value.split()) or None


def _year(value: Any) -> str | None:
    text = _text(value)
    return text if text is not None and _YEAR.match(text) else None


def _names(items: Any, field: str = "name") -> tuple[str, ...]:
    return tuple(name for item in _dicts(items) if (name := _text(item.get(field))))


def _dicts(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]  # pyright: ignore[reportUnknownVariableType]


def wikipedia_article(link: str) -> tuple[str, str] | None:
    """``(language, title)`` for a Wikipedia article URL, else ``None``."""
    parsed = urlparse(link)
    host = _WIKIPEDIA_HOST.match(parsed.netloc)
    if host is None or not parsed.path.startswith("/wiki/"):
        return None
    title = unquote(parsed.path.removeprefix("/wiki/")).replace("_", " ").strip()
    return (host.group(1), title) if title else None


def place_name(place: str | None) -> str | None:
    """The place itself, without what contains it: "Brooklyn, New York City" is
    Brooklyn, which is how a place entity is labelled.

    A doubt ("?", "?Vienna") and a stray letter ("м") name no place.
    """
    if place is None or place.startswith("?"):
        return None
    name = place.split(",", 1)[0].strip()
    return name if len(name) >= _SHORTEST_PLACE else None


def parse_musician(row: dict[str, Any]) -> Musician | None:
    """A musician, or ``None`` for a row without an ID or a name."""
    musician_id, slug, name = row.get("id"), _text(row.get("slug")), _text(row.get("name"))
    if not isinstance(musician_id, int) or slug is None or name is None:
        return None
    roles = tuple(
        (key, label)
        for item in _dicts(row.get("role_items"))
        if (key := _text(item.get("key"))) and (label := _text(item.get("name")))
    )
    organizations = tuple(
        (org_name, tuple(kind for kind in item.get("relationship_types") or () if isinstance(kind, str)))
        for item in _dicts(row.get("organization_items"))
        if (org_name := _text(item.get("name")))
    )
    importance = row.get("importance")
    links: list[Any] = row.get("source_links") or []
    return Musician(
        id=musician_id,
        slug=slug,
        name=name,
        birth_year=_year(row.get("birth_date")),
        death_year=_year(row.get("death_date")),
        birth_place=_text(row.get("birth_place")),
        death_place=_text(row.get("death_place")),
        countries=_names(row.get("country_items")),
        roles=roles,
        styles=_names(row.get("style_items")),
        schools=_names(row.get("school_items")),
        organizations=organizations,
        importance=importance if isinstance(importance, int) else None,
        source_links=tuple(link for link in links if isinstance(link, str)),
    )


def _id_of(value: Any) -> int | None:
    if not isinstance(value, dict):
        return None
    found = cast("dict[str, Any]", value).get("id")
    return found if isinstance(found, int) else None


def parse_mentorship(row: dict[str, Any]) -> Mentorship | None:
    """A mentorship, or ``None`` for a row missing either end."""
    mentorship_id = row.get("id")
    from_id, to_id = _id_of(row.get("from_musician")), _id_of(row.get("to_musician"))
    if not isinstance(mentorship_id, int) or from_id is None or to_id is None:
        return None
    return Mentorship(
        id=mentorship_id,
        from_id=from_id,
        to_id=to_id,
        kinds=_names(row.get("attributes"), "key"),
        directional=row.get("is_directional") is True,
    )
