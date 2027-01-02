"""The places composers were born, died and held citizenship in, from the
Wikidata Query Service.

The ``wikidata`` composer records name these places by label and pin each claim
to its QID; this adapter fetches the places themselves, so a place entity
carries more than its name:

* ``place_type`` -- one of :data:`PLACE_TYPES`, read off the item's class
  (P31, through any depth of P279). Settlements and municipalities read as
  ``settlement``, which is what a birthplace means even where Wikidata files a
  town as an Italian *comune* or French *commune*;
* ``located_in`` (P131) and ``in_country`` (P17) -- the containing places,
  pinned by QID. The parents are fetched too, round after round, until the
  hierarchy closes, so every ``located_in`` names a place with its own record;
* ``coordinates`` (P625, as ``lat,lon``), ``geonames_id`` (P1566) and
  ``iso_3166_code`` (P297 country / P300 subdivision code) as literals.

Each record's URL is the place's Wikidata page, so ingest pins the record to
the same entity the composer claims created (label and QID both match: the
label service is asked for the same languages). Paging and mirroring work as for
the composer population (see the ``query`` module).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

from composer_http import SourceSession

from .. import EntityDocument, SourceClaim
from .adapter import WikidataSource
from .parse import BARE_QID, BASE_URL, ENTITY, label, language, literal
from .query import (
    LABEL_LANGUAGES,
    numeric_qids,
    pages,
    qid,
    run_covered_query,
    run_query,
    values,
)

log = logging.getLogger(__name__)

# Every place a composer claim points at. Cheap, like the composer id list: the
# occupation index and three properties, no label service.
PLACE_ID_QUERY = """\
SELECT DISTINCT ?item WHERE {
  ?composer wdt:P106 wd:Q36834 .
  { ?composer wdt:P19 ?item . } UNION { ?composer wdt:P20 ?item . } UNION { ?composer wdt:P27 ?item . }
}
"""

# Every pattern is OPTIONAL, so each bound item returns at least its label row
# and the page can be checked for coverage. The OPTIONALs multiply, but a place
# has few coordinates, parents and countries.
PLACE_QUERY = """\
SELECT ?item ?itemLabel ?coord ?geonames ?iso ?parent ?parentLabel ?country ?countryLabel
WHERE {{
  VALUES ?item {{ {values} }}
  OPTIONAL {{ ?item wdt:P625 ?coord . }}
  OPTIONAL {{ ?item wdt:P1566 ?geonames . }}
  OPTIONAL {{ ?item wdt:P297|wdt:P300 ?iso . }}
  OPTIONAL {{ ?item wdt:P131 ?parent . }}
  OPTIONAL {{ ?item wdt:P17 ?country . }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "{languages}" . }}
}}
"""

# (place type, Wikidata class), in precedence order: an item in several classes
# takes the first. A settlement comes first because the cities that were once
# states are filed as both (Milan, Venice, Hamburg), and a birthplace means the
# city; it also beats region because a municipality is an administrative entity
# too (Vienna is a city and a state of Austria). A former state comes before
# country because it is often both (the Soviet Union).
PLACE_CLASSES: tuple[tuple[str, str], ...] = (
    ("settlement", "Q486972"),  # human settlement
    ("settlement", "Q15284"),  # municipality
    ("historical_state", "Q3024240"),  # historical country
    ("country", "Q6256"),
    ("building", "Q41176"),
    ("region", "Q56061"),  # administrative territorial entity
)
PLACE_TYPES: tuple[str, ...] = tuple(dict.fromkeys(place_type for place_type, _ in PLACE_CLASSES))
_TYPE_OF_CLASS: dict[str, str] = {cls: place_type for place_type, cls in PLACE_CLASSES}
_PRECEDENCE: dict[str, int] = {place_type: rank for rank, place_type in enumerate(PLACE_TYPES)}

# A row per (item, class it falls under). Kept out of PLACE_QUERY: the
# subclass walk is the expensive part, and joining it would multiply rows.
PLACE_TYPE_QUERY = """\
SELECT ?item ?class
WHERE {{
  VALUES ?item {{ {values} }}
  VALUES ?class {{ {classes} }}
  ?item wdt:P31/wdt:P279* ?class .
}}
"""

#: Rounds of parent fetching before the hierarchy is cut off. A village is
#: rarely more than six levels below its country.
MAX_ROUNDS = 10

# A WKT point on Earth, longitude first: "Point(16.3725 48.208333333)" from v1 of
# the query service, "POINT(16.372500 48.208333)" from v2. Points on other globes
# carry a globe IRI prefix and do not match.
_QID = re.compile(r"Q\d+")

_POINT = re.compile(r"Point\((-?[\d.]+) (-?[\d.]+)\)", re.IGNORECASE)


def _fetch_place_qids(session: SourceSession) -> list[str]:
    """Every place a composer claim points at, numerically ordered. An "unknown
    value" birthplace binds a blank node, not an item, and is left out."""
    qids = {qid(row) for row in run_query(session, PLACE_ID_QUERY, "place id list")}
    qids = {item_qid for item_qid in qids if _QID.fullmatch(item_qid)}
    return numeric_qids(qids)


def _fetch_place_page(session: SourceSession, qids: list[str]) -> list[dict[str, Any]]:
    """The detail rows, then the class rows, for one batch of places. Every
    bound item returns a detail row, so a short answer fails the run and is not
    mirrored (issue #181)."""
    query = PLACE_QUERY.format(values=values(qids), languages=LABEL_LANGUAGES)
    rows = run_covered_query(session, query, qids, f"page of {len(qids)} places", item_label="places")
    types = PLACE_TYPE_QUERY.format(
        values=values(qids), classes=" ".join(f"wd:{cls}" for _, cls in PLACE_CLASSES)
    )
    return rows + run_query(session, types, f"types of {len(qids)} places", mirror=True)


def _coordinates(value: str) -> str | None:
    """A WKT point as ``lat,lon``, or None for one that is not on Earth. Six
    decimals (10 cm) at most, which is what v2 gives, so the two versions of
    the service differ by a rounding at most."""
    match = _POINT.fullmatch(value)
    return f"{_degrees(match.group(2))},{_degrees(match.group(1))}" if match else None


def _degrees(value: str) -> str:
    whole, _, decimals = f"{float(value):.6f}".partition(".")
    return f"{whole}.{decimals.rstrip('0') or '0'}"


def _linked(row: dict[str, Any], var: str) -> tuple[str, str] | None:
    """The (QID, label) a row binds for item variable ``var``, or None when the
    label service cannot name it."""
    item, item_label = literal(row, var), label(row, f"{var}Label")
    if item is None or item_label is None:
        return None
    return item.rsplit("/", 1)[-1], item_label


def _fold_place_rows(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Group rows by place QID: label, place types, coordinates, GeoNames and
    ISO codes, and the parent and country items (QID -> label)."""
    places: dict[str, dict[str, Any]] = {}
    for row in rows:
        place = places.setdefault(
            qid(row),
            {
                "label": "",
                "language": None,
                "types": set(),
                "coordinates": set(),
                "geonames": set(),
                "iso": set(),
                "parents": {},
                "countries": {},
            },
        )
        if not place["label"] and (item_label := literal(row, "itemLabel")):
            place["label"], place["language"] = item_label, language(row, "itemLabel")
        if (cls := literal(row, "class")) is not None and (
            kind := _TYPE_OF_CLASS.get(cls.rsplit("/", 1)[-1])
        ):
            place["types"].add(kind)
        if (coord := literal(row, "coord")) is not None and (point := _coordinates(coord)) is not None:
            place["coordinates"].add(point)
        for var, key in (("geonames", "geonames"), ("iso", "iso")):
            if (value := literal(row, var)) is not None:
                place[key].add(value)
        for var, key in (("parent", "parents"), ("country", "countries")):
            if (linked := _linked(row, var)) is not None:
                place[key][linked[0]] = linked[1]
    return places


def _place_type(types: set[str]) -> str | None:
    """The type that wins under :data:`PLACE_CLASSES` precedence, if any."""
    return min(types, key=_PRECEDENCE.__getitem__) if types else None


def _place_document(item_qid: str, place: dict[str, Any], ingested_at: datetime) -> EntityDocument:
    claims: list[SourceClaim] = []
    place_type = _place_type(place["types"])
    if place_type is not None:
        claims.append(SourceClaim("place_type", value=place_type))
    # a place listing itself as its own country (Germany, P17 Germany) is not
    # a containment edge
    for predicate, key in (("located_in", "parents"), ("in_country", "countries")):
        for other, other_label in sorted(place[key].items()):
            if other != item_qid:
                claims.append(SourceClaim(predicate, "place", other_label, object_wikidata_id=other))
    for predicate, key in (
        ("coordinates", "coordinates"),
        ("geonames_id", "geonames"),
        ("iso_3166_code", "iso"),
    ):
        claims.extend(SourceClaim(predicate, value=value) for value in sorted(place[key]))
    return EntityDocument(
        id=item_qid,
        url=f"{BASE_URL}/wiki/{item_qid}",
        source_name=WikidataPlacesAdapter.name,
        ingested_at=ingested_at,
        name=place["label"],
        kind="place",
        language=place["language"],
        raw={
            "item": f"{ENTITY}{item_qid}",
            "label": place["label"],
            "place_type": place_type,
            "types": sorted(place["types"]),
            "coordinates": sorted(place["coordinates"]),
            "geonames": sorted(place["geonames"]),
            "iso": sorted(place["iso"]),
            "parents": dict(sorted(place["parents"].items())),
            "countries": dict(sorted(place["countries"].items())),
        },
        claims=tuple(claims),
    )


class WikidataPlacesAdapter(WikidataSource[EntityDocument]):
    name = "wikidata_places"

    def scrape(self, session: SourceSession, max_pages: int | None = None) -> Iterator[EntityDocument]:
        """Yield every place a composer points at, then the places containing
        those, until no new parent turns up (or :data:`MAX_ROUNDS` is spent).
        ``max_pages`` caps the number of batches over all rounds, for test runs."""
        pending = _fetch_place_qids(session)
        if not pending:
            raise RuntimeError("wikidata returned no composer places")
        log.info("wikidata_places: %d places composers point at", len(pending))
        seen = set(pending)
        asked = 0
        for round_no in range(1, MAX_ROUNDS + 1):
            parents: set[str] = set()
            for batch in pages(pending):
                if max_pages is not None and asked >= max_pages:
                    log.info("stopping after max_pages=%d", max_pages)
                    return
                asked += 1
                ingested_at = datetime.now(UTC)
                places = _fold_place_rows(_fetch_place_page(session, batch))
                named = 0
                for item_qid, place in places.items():
                    if not place["label"] or BARE_QID.match(place["label"]):
                        log.debug("skipping %s: no label", item_qid)
                        continue
                    named += 1
                    parents.update(place["parents"], place["countries"])
                    yield _place_document(item_qid, place, ingested_at)
                log.info("wikidata_places round %d, page of %d: %d places", round_no, len(batch), named)
            pending = numeric_qids(parents - seen)
            if not pending:
                return
            seen.update(pending)
        log.warning(
            "wikidata_places: hierarchy cut off after %d rounds, %d parents unfetched",
            MAX_ROUNDS,
            len(pending),
        )
