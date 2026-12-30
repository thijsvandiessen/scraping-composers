"""Readers for the concert context carried in a mention's payload.

Archives key a concert differently, so there is a reader per payload *format*,
each returning the one source-independent shape
:mod:`composer_warehouse.concerts.derive` groups on. The format is told by the
key that identifies the concert, never by which source sent the payload: a new
source that writes one of these formats needs no change here.

============================  ==================================================
``concert_id``                the archive's own id for the concert
``programID`` and ``date``    a programme played on several dates
``date`` and ``city``         an archive without ids, listing its ``conductor`` too
``concert_key``               an LLM-extracted payload (``_source: "llm"``)
============================  ==================================================

A payload in none of these formats yields no concert.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, cast

_DDMMYYYY = re.compile(r"^(\d{2})-(\d{2})-(\d{4})$")


def iso_date(value: str | None) -> str | None:
    """Normalize DD-MM-YYYY (concertgebouw) to ISO; pass other formats through."""
    if not value:
        return None
    match = _DDMMYYYY.match(value)
    if match:
        day, month, year = match.groups()
        return f"{year}-{month}-{day}"
    return value


def _venue(*parts: Any) -> str | None:
    """The hall and the place it is in, as one line: some sources leave either
    blank, or end the hall on the comma before a city they don't have."""
    tidy = (" ".join(str(part).split()).strip(" ,;") for part in parts if part)
    return ", ".join(part for part in tidy if part) or None


@dataclass(frozen=True)
class ConcertFields:
    """One mention's concert-level payload, in a source-independent shape."""

    external_key: str
    date: str | None
    venue: str | None
    season: str | None
    event_type: str | None
    url: str | None
    conductors: tuple[str, ...]
    soloists: tuple[tuple[str, str | None], ...]  # (name, discipline)
    ensembles: tuple[str, ...] = ()  # orchestras/choirs, where the source names them


def _soloists(raw: dict[str, Any]) -> tuple[tuple[str, str | None], ...]:
    # every format reports soloists as {"name": ..., "discipline": ...}
    result: list[tuple[str, str | None]] = []
    raw_soloists: list[Any] = raw.get("soloists") or []
    for item in raw_soloists:
        if isinstance(item, dict):
            s = cast(dict[str, Any], item)
            if s.get("name"):
                result.append((s["name"], s.get("discipline")))
    return tuple(result)


def _conductors(raw: dict[str, Any]) -> tuple[str, ...]:
    """The conductors, from a ``conductors`` list or a single ``conductor``."""
    names: list[Any] = raw.get("conductors") or [raw.get("conductor")]
    return tuple(name for name in names if name)


def _ensembles(raw: dict[str, Any]) -> tuple[str, ...]:
    return tuple(name for name in raw.get("ensembles") or () if name)


def _dated_city_fields(raw: dict[str, Any]) -> ConcertFields | None:
    """An archive with no concert ids: what one city heard on one date."""
    date = iso_date(raw.get("date"))
    city = raw.get("city")
    if not date:
        return None
    return ConcertFields(
        external_key=f"{date}|{city or ''}",
        date=date,
        venue=_venue(city),
        season=None,
        event_type=None,
        url=None,
        conductors=_conductors(raw),
        soloists=_soloists(raw),
    )


def _program_fields(raw: dict[str, Any]) -> ConcertFields | None:
    """A programme's id is shared by every date it was played on."""
    program = raw.get("programID")
    date = raw.get("date")
    if not program or not date:
        return None
    return ConcertFields(
        external_key=f"{program}|{date}",
        date=date,
        venue=_venue(raw.get("venue"), raw.get("location")),
        season=raw.get("season"),
        event_type=raw.get("eventType"),
        url=None,
        conductors=_conductors(raw),
        soloists=_soloists(raw),
    )


def _concert_id_fields(raw: dict[str, Any]) -> ConcertFields | None:
    """The archive's own concert id, with the concert repeated on each work.

    A date may carry a time, which is dropped. ``title`` is the concert's only
    in a payload that names the work apart from it, under ``work``; otherwise it
    is the work's.
    """
    concert_id = raw.get("concert_id")
    if not concert_id:
        return None
    return ConcertFields(
        external_key=str(concert_id),
        date=iso_date((raw.get("date") or "").split("T", 1)[0]),
        venue=_venue(raw.get("venue")) or _venue(raw.get("location")),
        season=raw.get("season"),
        event_type=(raw.get("title") or None) if "work" in raw else None,
        url=raw.get("url") or None,
        conductors=_conductors(raw),
        soloists=_soloists(raw),
        ensembles=_ensembles(raw),
    )


def _llm_fields(raw: dict[str, Any]) -> ConcertFields | None:
    """Concert fields from an LLM-extracted mention (the since-removed
    composer_extract wrote a normalized payload marked ``_source: "llm"``)."""
    key = raw.get("concert_key")
    if not key:
        return None
    return ConcertFields(
        external_key=str(key),
        date=raw.get("date"),
        venue=_venue(raw.get("venue")),
        season=raw.get("season"),
        event_type=raw.get("event_type"),
        url=raw.get("url"),
        conductors=_conductors(raw),
        soloists=_soloists(raw),
    )


#: The ``_kind`` markers on an LLM payload that mean "a concert". The concert
#: extractor predates the marker and writes none, so ``None`` counts too.
_CONCERT_KINDS = (None, "concert")


def concert_fields(raw: dict[str, Any]) -> ConcertFields | None:
    """Concert identity and fields for one mention's payload, or None for a
    payload in no known format or without a usable concert identity."""
    # Every extract kind shares the "llm" marker and is told apart by "_kind":
    # recordings belong to derive_recordings, work profiles to no derive pass at
    # all. Matched positively, so a kind added later is ignored here rather than
    # mistaken for a concert.
    if raw.get("_source") == "llm":
        return _llm_fields(raw) if raw.get("_kind") in _CONCERT_KINDS else None
    if "concert_id" in raw:
        return _concert_id_fields(raw)
    if "programID" in raw:
        return _program_fields(raw)
    if "city" in raw and "conductor" in raw:
        return _dated_city_fields(raw)
    return None
