"""Works with a catalogue number, from the Wikidata Query Service.

The population is every item with a composer (P86) and a *catalogue code*
(P528) qualified by the catalogue it belongs to (P972): BWV 1048, K. 550,
Hob. XVI:52. Those are the works whose identity Wikidata can vouch for, and
each brings its strong keys along:

- the catalogue codes, each with its catalogue's label and short name (P1813)
  -- a code is sometimes stated with its prefix ("K. 550") and sometimes bare
  ("550", catalogue "Köchel catalogue", short name "KV"), so the warehouse
  reads both (``composer_warehouse.works.sources``) rather than this adapter
  guessing a scheme;
- MusicBrainz work ids (P435) and ISWCs (P1827);
- the items it is *part of* (P361), which the warehouse turns into a
  ``part_of`` link to the parent work.

The item itself is the work's Wikidata id. This is a separate adapter from
``wikidata_works`` (works with a premiere) so each keeps its own population and
mirror: most catalogued works have no recorded premiere, and most premiered
works no catalogue code.

Paging is the composer population's (see the ``query`` module): one cheap
id-list query, then VALUES batches of detail rows, each batch checked for
coverage before it is mirrored. The multi-valued properties come back through
UNION branches, one value per row, so a work with many codes and parts costs
their sum rather than their product.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from typing import Any

from composer_http import SourceSession

from .. import WorkMentionDocument
from .adapter import WikidataSource
from .parse import BASE_URL, ENTITY, entity_qid, label, language, literal
from .query import (
    WorkSet,
    numeric_qids,
    qid,
    run_query,
    values,
    work_pages,
)

log = logging.getLogger(__name__)

# The code's value is required as well as its catalogue: a P528 statement with
# a P972 qualifier but no value (novalue/somevalue) would put the work in the
# population while CATALOGUE_QUERY, which needs ``ps:P528``, returns no row for
# it, and the page would fail its coverage check on every run (#360).
CATALOGUE_ID_QUERY = """\
SELECT DISTINCT ?item WHERE {
  ?item wdt:P86 ?composer ; p:P528 ?code .
  ?code pq:P972 ?catalogue ; ps:P528 ?value .
}
"""

# The composer is required on every row, so each bound item returns at least
# one row through the catalogue-code branch it was selected by; the other
# branches add one row per value. The catalogue's short name is left to
# SHORT_NAME_QUERY: joined in here it runs v2 of the service past its 60 s cap,
# against four seconds without it (live, 2027-01).
CATALOGUE_QUERY = """\
SELECT ?item ?itemLabel ?composer ?composerLabel ?code ?catalogue ?catalogueLabel
       ?musicbrainz ?iswc ?partOf
WHERE {{
  VALUES ?item {{ {values} }}
  ?item wdt:P86 ?composer .
  {{ ?item p:P528 ?statement . ?statement ps:P528 ?code .
     OPTIONAL {{ ?statement pq:P972 ?catalogue . }} }}
  UNION {{ ?item wdt:P435 ?musicbrainz . }}
  UNION {{ ?item wdt:P1827 ?iswc . }}
  UNION {{ ?item wdt:P361 ?partOf . }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "{languages}" . }}
}}
"""

# A page's catalogues by their short names ("BWV"), in the label languages only,
# since P1813 holds one value per language.
SHORT_NAME_QUERY = """\
SELECT ?item ?short WHERE {{
  VALUES ?item {{ {values} }}
  ?item wdt:P1813 ?short .
  FILTER(LANG(?short) IN ("en", "mul", ""))
}}
"""

CATALOGUED_WORKS = WorkSet(
    "wikidata_catalogue", "works with a catalogue code", CATALOGUE_ID_QUERY, CATALOGUE_QUERY
)


def _fetch_short_names(session: SourceSession, rows: list[dict[str, Any]]) -> dict[str, str]:
    """The short name of each catalogue in ``rows`` that has one, by QID. Of
    several, the first in alphabetical order."""
    catalogues = {catalogue for row in rows if (catalogue := entity_qid(row, "catalogue"))}
    if not catalogues:
        return {}
    query = SHORT_NAME_QUERY.format(values=values(numeric_qids(catalogues)))
    found: dict[str, str] = {}
    for row in run_query(session, query, f"short names of {len(catalogues)} catalogues", mirror=True):
        if short := literal(row, "short"):
            found[qid(row)] = min(short, found.get(qid(row), short))
    return found


def _fold_catalogue_rows(
    rows: list[dict[str, Any]], short_names: Mapping[str, str]
) -> dict[str, dict[str, Any]]:
    """Group rows by work QID: label, composers (QID -> label), catalogue
    codes, MusicBrainz ids, ISWCs and the items it is part of."""
    works: dict[str, dict[str, Any]] = {}
    for row in rows:
        work = works.setdefault(
            qid(row),
            {
                "label": label(row, "itemLabel"),
                "language": language(row, "itemLabel"),
                "composers": {},
                "codes": {},
                "mbids": set(),
                "iswcs": set(),
                "parts": set(),
            },
        )
        if (composer := entity_qid(row, "composer")) and (name := label(row, "composerLabel")):
            work["composers"][composer] = name
        if code := literal(row, "code"):
            catalogue = entity_qid(row, "catalogue")
            work["codes"][(code, catalogue)] = {
                "code": code,
                "catalogue": label(row, "catalogueLabel"),
                "catalogue_short": short_names.get(catalogue) if catalogue else None,
            }
        if mbid := literal(row, "musicbrainz"):
            work["mbids"].add(mbid)
        if iswc := literal(row, "iswc"):
            work["iswcs"].add(iswc)
        if part := entity_qid(row, "partOf"):
            work["parts"].add(part)
    return works


def _mentions_from_rows(
    rows: list[dict[str, Any]], ingested_at: datetime, short_names: Mapping[str, str] | None = None
) -> list[WorkMentionDocument]:
    """One work mention per (work, composer) with a nameable title and composer."""
    mentions: list[WorkMentionDocument] = []
    for work_qid, work in _fold_catalogue_rows(rows, short_names or {}).items():
        title: str | None = work["label"]
        if not title:
            log.debug("skipping %s: no label", work_qid)
            continue
        codes = [
            {"catalogue_item": catalogue, **entry}
            for (_code, catalogue), entry in sorted(
                work["codes"].items(), key=lambda item: (item[0][0], item[0][1] or "")
            )
        ]
        raw = {
            "item": f"{ENTITY}{work_qid}",
            "catalogue_codes": codes,
            "musicbrainz_work": sorted(work["mbids"]),
            "iswc": sorted(work["iswcs"]),
            "part_of": [f"{ENTITY}{part}" for part in numeric_qids(work["parts"])],
        }
        for composer_qid, composer in sorted(work["composers"].items()):
            mentions.append(
                WorkMentionDocument(
                    # keyed by composer too, as in ``wikidata_works``
                    id=f"{work_qid}:{composer_qid}",
                    url=f"{BASE_URL}/wiki/{work_qid}",
                    source_name=WikidataCatalogueAdapter.name,
                    ingested_at=ingested_at,
                    title=title,
                    composer=composer,
                    language=work["language"],
                    raw={**raw, "composer_item": f"{ENTITY}{composer_qid}"},
                )
            )
    return mentions


class WikidataCatalogueAdapter(WikidataSource[WorkMentionDocument]):
    name = "wikidata_catalogue"

    def scrape(self, session: SourceSession, max_pages: int | None = None) -> Iterator[WorkMentionDocument]:
        """Yield a mention for every work Wikidata gives a catalogue number.
        ``max_pages`` caps the number of batches, for test runs."""
        for rows in work_pages(session, CATALOGUED_WORKS, max_pages):
            yield from _mentions_from_rows(rows, datetime.now(UTC), _fetch_short_names(session, rows))
