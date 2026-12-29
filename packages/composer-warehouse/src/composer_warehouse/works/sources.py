"""Readers for the work identity a mention's payload carries.

Titles are the one thing every source gives, but some payloads state more. The
readers here pull that out of ``raw`` so the matcher can use it. They go by the
payload's keys, never by which source sent it, so a source gets them by writing
the same keys:

==========================  ====================================================
``item``                    the work's Wikidata item
``catalogue_codes``         Wikidata's catalogue codes (P528), each with its catalogue
``musicbrainz_work``        MusicBrainz work ids (P435)
``iswc``                    ISWCs (P1827)
``part_of``                 the Wikidata items the work is part of (P361)
``opus_catalogue_number``   an opus/catalogue number as text, as IMSLP's pages give it
==========================  ====================================================

A payload with none of them contributes its title alone. Henle's and
Bärenreiter's ``catalogue_number`` claims are edition numbers (HN 1234, BA
5678), not work catalogue numbers, so nothing here reads them: their titles are
what carries the work's number.
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any, cast

from composer_schema.catalogues import OPUS, normalize_wikidata_code

from .extract import WorkFeatures, extract_features
from .match import EXTERNAL_SCHEMES

#: A Wikidata entity URI, or a bare QID. The whole value, because other
#: sources use the same keys for text of their own (Bärenreiter's ``item`` is
#: an anthology's list entry).
_QID = re.compile(r"(?:https?://www\.wikidata\.org/(?:entity|wiki)/)?(Q\d+)")

#: The sources that list each work once: a work catalogue, not a concert
#: archive or a label's releases, which name the same work again and again.
#: Two records of one of these are two works, so a mention from one never
#: fuzzy-matches a work another record of the same source already holds
#: (#184). Measured on silver, each averages 1.0-1.1 mentions per work.
CATALOGUE_SOURCES = frozenset(
    {
        "classicalmusiconline",
        "classicapedia",
        "imslp_works",
        "openopus",
        "wikidata_catalogue",
        "wikidata_works",
    }
)

_MBID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_ISWC = re.compile(r"^T(\d{10})$")


def _qid(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    match = _QID.fullmatch(value)
    return match.group(1) if match else None


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [v for v in value if isinstance(v, str)]  # pyright: ignore[reportUnknownVariableType]
    return []


def normalize_iswc(value: str) -> str | None:
    """``T0345246801`` from ``T-034.524.680-1``; None if it is not an ISWC."""
    compact = re.sub(r"[\s.\-]", "", value).upper()
    return compact if _ISWC.match(compact) else None


def _text(entry: dict[str, Any], key: str) -> str | None:
    value = entry.get(key)
    return value if isinstance(value, str) else None


def stated_catalogue(raw: dict[str, Any], composer: str | None) -> list[tuple[str, str]]:
    """The ``(scheme, value)`` catalogue numbers a payload states already
    resolved to their catalogue: each P528 code, read by its catalogue item (see
    :func:`composer_schema.catalogues.normalize_wikidata_code`): Wikidata
    states Köchel 550 as "K. 550" on some items and as "550" (catalogue:
    Köchel catalogue, short name "KV") on others, and Terry 238/3 as "238/3"
    in a catalogue with no short name at all."""
    pairs: list[tuple[str, str]] = []
    entries: list[Any] = raw.get("catalogue_codes") or []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        entry_map = cast(dict[str, Any], entry)
        if (code := _text(entry_map, "code")) is None:
            continue
        pairs += normalize_wikidata_code(
            code,
            _text(entry_map, "catalogue_item"),
            _text(entry_map, "catalogue_short"),
            composer,
        )
    return pairs


def structured_catalogue(raw: dict[str, Any]) -> list[str]:
    """The catalogue/opus field a payload states apart from the title, as text
    to read for the composer.

    IMSLP's own page field, not the worklist's ``imslp_catalogue_number``: that
    one is IMSLP's internal reference ("ILB 193"), not the work's."""
    return _strings(raw.get("opus_catalogue_number"))


def external_ids(raw: dict[str, Any]) -> frozenset[tuple[str, str]]:
    """The ``(scheme, value)`` external work ids a mention's payload states."""
    ids: set[tuple[str, str]] = set()
    if qid := _qid(raw.get("item")):
        ids.add(("wikidata", qid))
    mbids = (m.lower() for m in _strings(raw.get("musicbrainz_work")))
    ids |= {("musicbrainz", m) for m in mbids if _MBID.match(m)}
    ids |= {("iswc", i) for value in _strings(raw.get("iswc")) if (i := normalize_iswc(value))}
    return frozenset(ids)


def part_of(raw: dict[str, Any]) -> list[str]:
    """The Wikidata items a mention's work is part of (P361)."""
    return sorted({qid for value in _strings(raw.get("part_of")) if (qid := _qid(value))})


def mention_features(title: str, composer: str | None, raw: dict[str, Any]) -> WorkFeatures:
    """The features the matcher compares for one mention: its title read for
    ``composer``, plus the structured catalogue fields and external ids its
    payload states."""
    features = extract_features(
        title,
        composer=composer,
        structured=structured_catalogue(raw),
        stated=stated_catalogue(raw, composer),
    )
    external = external_ids(raw)
    if not external:
        return features
    return replace(features, identifiers=features.identifiers | external)


def has_catalogue(identifiers: frozenset[tuple[str, str]]) -> bool:
    """Whether any identifier is a catalogue number (not an external id or opus)."""
    return any(scheme not in EXTERNAL_SCHEMES and scheme != OPUS for scheme, _ in identifiers)


__all__ = [
    "external_ids",
    "has_catalogue",
    "mention_features",
    "normalize_iswc",
    "part_of",
    "stated_catalogue",
    "structured_catalogue",
]
