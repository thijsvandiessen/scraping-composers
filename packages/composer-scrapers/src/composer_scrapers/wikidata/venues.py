"""Concert halls, opera houses and theatres, from the Wikidata Query Service.

What a venue record is for is *anchoring* (#348): a concert's venue is a line of
text each source writes its own way, and the warehouse finds the one building it
names by the names and places collected here. "Philharmonic Hall, Manhattan, NY",
"Avery Fisher Hall, Manhattan, NY" and "David Geffen Hall" are three names of one
item, and "Philharmonic Hall" in Warsaw or Liverpool is another.

The population is every concert hall, opera house and performance hall, plus the
theatres, performing arts buildings and arts centres with a Wikipedia article:
without that, two thirds of those are local theatres no source mentions.

Each record carries:

* every label and alias in the languages the sources print names in
  (``also_known_as``), former names included;
* its city (``based_in``, pinned to the QID), read up the chain of
  administrative areas (P131): the Musikverein is in Innere Stadt, which is in
  Vienna;
* the building a hall is part of (``part_of``), so the Weill Recital Hall can be
  counted as Carnegie Hall;
* ``coordinates``;
* in the raw record, all the areas it lies in with their names, because a source
  may print any of them ("Manhattan", "New York", "NY", "USA").

Paging and mirroring work as for the composer population (see ``query``).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from typing import Any

from composer_http import SourceSession

from .. import EntityDocument, SourceClaim
from .adapter import WikidataSource
from .ensembles import NAME_LANGUAGES
from .parse import BARE_QID, BASE_URL, ENTITY, literal
from .places import coordinates
from .query import (
    LABEL_LANGUAGES,
    capped,
    numeric_qids,
    pages,
    qid,
    run_covered_query,
    run_query,
    values,
)

log = logging.getLogger(__name__)

#: Wikidata class -> venue type, each with its subclasses. An item in several
#: takes the first here.
HALL_CLASSES: dict[str, str] = {
    "Q153562": "opera_house",
    "Q1060829": "concert_hall",  # the building
    "Q10547643": "concert_hall",  # the room
    "Q112688641": "performance_hall",
}

#: The same for the classes that need a Wikipedia article.
ARTICLE_CLASSES: dict[str, str] = {
    "Q24354": "theatre",
    "Q57660343": "performing_arts_building",
    "Q2190251": "arts_centre",
}

VENUE_CLASSES: dict[str, str] = HALL_CLASSES | ARTICLE_CLASSES

#: The fewest ids each id query may answer: about two thirds of its live count
#: (2027-01: 3,200 and 16,000). A shorter answer lost a slice on the way (#181).
MIN_HALLS = 2_000
MIN_THEATRES = 10_000

#: What makes an area the city a venue is in: of the cities around it the one with
#: the most Wikipedia articles (Lyon, not its metropolis; Prague, not the New Town),
#: else the innermost settlement or municipality (Glyndebourne's village).
CITY_CLASS = "Q515"
SETTLEMENT_CLASSES = ("Q486972", "Q15284")

#: London's venues are in the boroughs of Greater London, never in London, and
#: Wikidata states no seat (P36) for it.
LONDON_REGION, LONDON = "Q23306", "Q84"

#: Languages whose names of an area are kept: those the sources print addresses in.
AREA_LANGUAGES = ("en", "de", "fr", "nl", "it")


def _id_query(classes: Iterable[str], condition: str = "") -> str:
    """Instances of ``classes``. The subclasses are walked first, with the
    optimizer off (#359)."""
    return f"""\
SELECT DISTINCT ?item WHERE {{
  hint:Query hint:optimizer "None" .
  VALUES ?class {{ {values(list(classes))} }}
  ?sub wdt:P279* ?class .
  ?item wdt:P31 ?sub .
  {condition}
}}
"""


HALL_ID_QUERY = _id_query(HALL_CLASSES)
THEATRE_ID_QUERY = _id_query(ARTICLE_CLASSES, "?item wikibase:sitelinks ?sitelinks . FILTER(?sitelinks > 0)")

# Every pattern besides VALUES is OPTIONAL, so each bound item comes back and
# the page is checked for coverage.
VENUE_QUERY = """\
SELECT ?item ?itemLabel ?coord
WHERE {{
  VALUES ?item {{ {values} }}
  OPTIONAL {{ ?item wdt:P625 ?coord . }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "{languages}" . }}
}}
"""

# The multi-valued fields, one per row. Each branch binds the items itself and
# takes one property, for the reasons ENSEMBLE_MULTI_QUERY gives.
VENUE_MULTI_QUERY = """\
SELECT ?item ?root ?name ?nameLang ?alias ?partOf
WHERE {{
  {{
    VALUES ?item {{ {values} }}
    VALUES ?root {{ {classes} }}
    ?item wdt:P31/wdt:P279* ?root .
  }}
  UNION {{
    VALUES ?item {{ {values} }}
    ?item rdfs:label ?name .
    FILTER(LANG(?name) IN ({name_languages}))
    BIND(LANG(?name) AS ?nameLang)
  }}
  UNION {{
    VALUES ?item {{ {values} }}
    ?item skos:altLabel ?alias .
    FILTER(LANG(?alias) IN ({name_languages}))
  }}
  UNION {{ VALUES ?item {{ {values} }} ?item wdt:P361 ?partOf . }}
  UNION {{ VALUES ?item {{ {values} }} ?item wdt:P276 ?partOf . }}
}}
"""

# Every administrative area around a page's venues. A hall often states only the
# building it is part of, so that building's areas count as well.
VENUE_AREA_QUERY = """\
SELECT DISTINCT ?item ?area
WHERE {{
  {{ VALUES ?item {{ {values} }} ?item wdt:P131+ ?area . }}
  UNION {{ VALUES ?item {{ {values} }} ?item wdt:P361 ?whole . ?whole wdt:P131+ ?area . }}
  UNION {{ VALUES ?item {{ {values} }} ?item wdt:P276 ?whole . ?whole wdt:P131+ ?area . }}
}}
"""

# What those areas are: their names, whether they are cities or settlements, the
# area each lies in, its seat, and how well known it is.
AREA_QUERY = """\
SELECT ?item ?name ?nameLang ?class ?parent ?seat ?sitelinks
WHERE {{
  {{
    VALUES ?item {{ {values} }}
    ?item rdfs:label ?name .
    FILTER(LANG(?name) IN ({area_languages}))
    BIND(LANG(?name) AS ?nameLang)
  }}
  UNION {{
    VALUES ?item {{ {values} }}
    VALUES ?class {{ {classes} }}
    ?item wdt:P31/wdt:P279* ?class .
  }}
  UNION {{ VALUES ?item {{ {values} }} ?item wdt:P131 ?parent . }}
  UNION {{ VALUES ?item {{ {values} }} ?item wdt:P36 ?seat . }}
  UNION {{ VALUES ?item {{ {values} }} ?item wikibase:sitelinks ?sitelinks . }}
}}
"""


def _quoted(languages: Iterable[str]) -> str:
    return ", ".join(f'"{language}"' for language in languages)


def _item(row: dict[str, Any], var: str) -> str | None:
    value = literal(row, var)
    return value.rsplit("/", 1)[-1] if value is not None else None


def _ids(session: SourceSession, query: str, desc: str, floor: int) -> set[str]:
    found = {qid(row) for row in run_query(session, query, desc)}
    if len(found) < floor:
        raise RuntimeError(
            f"wikidata {desc} returned {len(found)} ids, fewer than the {floor} expected; "
            "refusing a population with a slice missing"
        )
    return found


def _fetch_venue_qids(session: SourceSession) -> list[str]:
    """Every venue's QID, numerically ordered."""
    halls = _ids(session, HALL_ID_QUERY, "concert hall ids", MIN_HALLS)
    return numeric_qids(halls | _ids(session, THEATRE_ID_QUERY, "theatre ids", MIN_THEATRES))


def _fetch_venue_page(session: SourceSession, qids: list[str]) -> list[dict[str, Any]]:
    """The detail rows for one batch, then the multi-valued ones. A short
    detail answer fails the run and is never mirrored (#181)."""
    query = VENUE_QUERY.format(values=values(qids), languages=LABEL_LANGUAGES)
    rows = run_covered_query(session, query, qids, f"page of {len(qids)} venues", item_label="venues")
    multi = VENUE_MULTI_QUERY.format(
        values=values(qids), classes=values(list(VENUE_CLASSES)), name_languages=_quoted(NAME_LANGUAGES)
    )
    return rows + run_query(session, multi, f"names of {len(qids)} venues", mirror=True)


class Areas:
    """The administrative areas met so far: their names, kinds, parents and seats."""

    def __init__(self) -> None:
        self.names: dict[str, dict[str, str]] = {}
        self.classes: dict[str, set[str]] = {}
        self.parents: dict[str, set[str]] = {}
        self.seats: dict[str, set[str]] = {LONDON_REGION: {LONDON}}  # Wikidata states none
        self.sitelinks: dict[str, int] = {}
        self._known: set[str] = set()

    def fetch(self, session: SourceSession, areas: Iterable[str]) -> None:
        """Read the areas not yet met, then the seats of those."""
        wanted = set(areas)
        self._read(session, wanted)
        self._read(session, {seat for area in wanted for seat in self.seats.get(area, ())})

    def _read(self, session: SourceSession, areas: set[str]) -> None:
        for batch in pages(numeric_qids(areas - self._known)):
            query = AREA_QUERY.format(
                values=values(batch),
                classes=values([CITY_CLASS, *SETTLEMENT_CLASSES]),
                area_languages=_quoted(AREA_LANGUAGES),
            )
            for row in run_query(session, query, f"{len(batch)} areas", mirror=True):
                self._add(qid(row), row)
            self._known.update(batch)

    def _add(self, area: str, row: dict[str, Any]) -> None:
        if (name := literal(row, "name")) is not None:
            self.names.setdefault(area, {})[literal(row, "nameLang") or ""] = name
        if (sitelinks := literal(row, "sitelinks")) is not None:
            self.sitelinks[area] = int(sitelinks)
        for var, field in (("class", self.classes), ("parent", self.parents), ("seat", self.seats)):
            if (value := _item(row, var)) is not None:
                field.setdefault(area, set()).add(value)

    def label(self, area: str) -> str | None:
        names = self.names.get(area, {})
        return next((names[lang] for lang in AREA_LANGUAGES if lang in names), None)

    def _depth(self, area: str) -> int:
        """How many areas ``area`` lies in, itself left out where P131 loops."""
        found: set[str] = set()
        todo = [area]
        while todo:
            new = self.parents.get(todo.pop(), set()) - found
            found |= new
            todo.extend(new)
        return len(found - {area})

    def _own_seat(self, area: str) -> set[str]:
        """The city an area is named after: Stockholm for Stockholm Municipality,
        nothing for the state of New York."""
        name = (self.label(area) or "").casefold()
        return {
            seat
            for seat in self.seats.get(area, ())
            if (label := self.label(seat)) is not None and label.casefold() in name
        }

    def city(self, areas: set[str]) -> str | None:
        """The city among the areas around a venue (see :data:`CITY_CLASS`)."""

        def innermost(area: str) -> tuple[int, int, str]:
            return -self._depth(area), len(area), area

        named = {area for area in areas if self.label(area) is not None}
        seats = self._own_seat(min(named, key=innermost)) if named else set[str]()
        if LONDON_REGION in named and self.label(LONDON) is not None:
            seats = {LONDON}
        cities = {area for area in named if CITY_CLASS in self.classes.get(area, ())} | seats
        if cities:
            return min(cities, key=lambda area: (-self.sitelinks.get(area, 0), len(area), area))
        settlements = {area for area in named if self.classes.get(area, set()) & set(SETTLEMENT_CLASSES)}
        return min(settlements, key=innermost, default=None)


def _fetch_areas(session: SourceSession, qids: list[str]) -> dict[str, set[str]]:
    """Each venue of a batch, with the areas around it."""
    around: dict[str, set[str]] = {}
    query = VENUE_AREA_QUERY.format(values=values(qids))
    for row in run_query(session, query, f"areas of {len(qids)} venues", mirror=True):
        if (area := _item(row, "area")) is not None:
            around.setdefault(qid(row), set()).add(area)
    return around


def _fold_rows(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Group rows by QID: label, names, labels by language, classes,
    coordinates and the wholes the item is part of."""
    items: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = items.setdefault(
            qid(row),
            {"label": "", "names": set(), "labels": {}, "classes": set(), "points": set(), "wholes": set()},
        )
        item["label"] = item["label"] or literal(row, "itemLabel") or ""
        for var in ("name", "alias"):
            if (name := literal(row, var)) is not None:
                item["names"].add(name)
        if (lang := literal(row, "nameLang")) is not None:
            item["labels"][lang] = literal(row, "name")
        if (root := _item(row, "root")) is not None:
            item["classes"].add(root)
        if (whole := _item(row, "partOf")) is not None:
            item["wholes"].add(whole)
        if (coord := literal(row, "coord")) is not None and (point := coordinates(coord)) is not None:
            item["points"].add(point)
    return items


def _display(item: dict[str, Any]) -> tuple[str, str | None] | None:
    """The English label, else one in the first of ``NAME_LANGUAGES`` the item has,
    with its language; None for an item with no name."""
    labels: dict[str, str] = item["labels"]
    found = next(((labels[lang], lang) for lang in NAME_LANGUAGES if lang in labels), None)
    if found is not None:
        return found
    label: str = item["label"]
    return (label, None) if label and not BARE_QID.match(label) else None


def _other_names(display: str, names: set[str]) -> list[str]:
    """The names besides the label, one of each spelling whatever its case."""
    by_key = {name.casefold(): name for name in sorted(names, reverse=True)}
    by_key.pop(display.casefold(), None)
    return sorted(by_key.values())


def _document(
    item_qid: str,
    item: dict[str, Any],
    labels: dict[str, str],
    places: tuple[Areas, set[str]],
    ingested_at: datetime,
) -> EntityDocument | None:
    """A venue's record. ``labels`` names the venues it may be part of."""
    display = _display(item)
    if display is None:
        log.debug("skipping %s: no label", item_qid)
        return None
    name, language = display
    areas, around = places
    around = around & areas.names.keys()
    venue_type = next((kind for cls, kind in VENUE_CLASSES.items() if cls in item["classes"]), None)
    city = areas.city(around)
    if city is not None:
        around = around | {city}
    city_name = areas.label(city) if city is not None else None
    others = _other_names(name, item["names"])
    wholes = [whole for whole in numeric_qids(item["wholes"]) if whole in labels and whole != item_qid]

    claims = [SourceClaim("also_known_as", value=other) for other in others]
    if venue_type is not None:
        claims.append(SourceClaim("venue_type", value=venue_type))
    if city is not None and city_name is not None:
        claims.append(SourceClaim("based_in", "place", city_name, object_wikidata_id=city))
    claims.extend(
        SourceClaim("part_of", "venue", labels[whole], object_wikidata_id=whole) for whole in wholes
    )
    claims.extend(SourceClaim("coordinates", value=point) for point in sorted(item["points"])[:1])
    return EntityDocument(
        id=item_qid,
        url=f"{BASE_URL}/wiki/{item_qid}",
        source_name=WikidataVenuesAdapter.name,
        ingested_at=ingested_at,
        name=name,
        kind="venue",
        language=language,
        raw={
            "item": f"{ENTITY}{item_qid}",
            "label": name,
            "labels": others,
            "classes": sorted(item["classes"]),
            "city": city,
            "areas": [
                {"item": area, "names": sorted(set(areas.names[area].values()))}
                for area in numeric_qids(around)
            ],
        },
        claims=tuple(claims),
    )


class WikidataVenuesAdapter(WikidataSource[EntityDocument]):
    name = "wikidata_venues"

    def scrape(self, session: SourceSession, max_pages: int | None = None) -> Iterator[EntityDocument]:
        """Yield every venue. ``max_pages`` caps the number of batches, for test runs."""
        qids = _fetch_venue_qids(session)
        batches = capped(pages(qids), max_pages)
        log.info("wikidata_venues: %d venues in %d pages", len(qids), len(batches))

        # A hall and its building can sit on different pages, so every page is
        # read before the first record names its building.
        items: dict[str, dict[str, Any]] = {}
        for batch in batches:
            items.update(_fold_rows(_fetch_venue_page(session, batch)))
        labels = {item_qid: name[0] for item_qid, item in items.items() if (name := _display(item))}

        areas = Areas()
        for page, batch in enumerate(batches, start=1):
            around = _fetch_areas(session, batch)
            areas.fetch(session, {area for found in around.values() for area in found})
            now = datetime.now(UTC)
            documents = [
                _document(item_qid, items[item_qid], labels, (areas, around.get(item_qid, set())), now)
                for item_qid in batch
            ]
            log.info("wikidata_venues page %d/%d", page, len(batches))
            yield from (document for document in documents if document is not None)
