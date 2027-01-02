"""Tests for the Wikidata venues adapter: the halls concert venues resolve to (#348)."""

import urllib.parse
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from composer_http.testing import mock_session
from composer_schema import EntityDocument
from composer_scrapers import REGISTRY, SourceClaim
from composer_scrapers.wikidata import WikidataVenuesAdapter, venues
from composer_scrapers.wikidata.venues import (
    LONDON,
    LONDON_REGION,
    Areas,
    _document,
    _fetch_venue_qids,
    _fold_rows,
)

NOW = datetime(2027, 1, 2, tzinfo=UTC)
CITY, SETTLEMENT = "Q515", "Q486972"


def uri(qid: str) -> dict[str, str]:
    return {"type": "uri", "value": f"http://www.wikidata.org/entity/{qid}"}


def lit(value: str) -> dict[str, str]:
    return {"type": "literal", "value": value}


def area_rows(
    qid: str, name: str, *classes: str, parent: str = "", seat: str = "", links: int = 1
) -> list[dict[str, Any]]:
    item = {"item": uri(qid)}
    rows = [item | {"name": lit(name), "nameLang": lit("en")}, item | {"sitelinks": lit(str(links))}]
    rows += [item | {"class": uri(cls)} for cls in classes]
    rows += [item | {var: uri(value)} for var, value in (("parent", parent), ("seat", seat)) if value]
    return rows


def areas_of(*groups: list[dict[str, Any]]) -> Areas:
    areas = Areas()
    for rows in groups:
        for row in rows:
            areas._add(row["item"]["value"].rsplit("/", 1)[-1], row)
    return areas


VIENNA = areas_of(
    area_rows("Q267329", "Innere Stadt", SETTLEMENT, parent="Q1741"),
    area_rows("Q1741", "Vienna", CITY, SETTLEMENT, links=300),
)


def document(rows: list[dict[str, Any]], labels: dict[str, str] | None = None) -> EntityDocument | None:
    return _document("Q1", _fold_rows(rows)["Q1"], labels or {}, (VIENNA, {"Q267329", "Q1741"}), NOW)


def test_a_hall_becomes_a_qid_pinned_venue_document() -> None:
    item = {"item": uri("Q1")}
    found = document(
        [
            item | {"itemLabel": lit("Musikverein"), "coord": lit("Point(16.37 48.2)")},
            item | {"root": uri("Q1060829")},
            item | {"root": uri("Q57660343")},
            item | {"name": lit("Musikverein"), "nameLang": lit("en")},
            item | {"alias": lit("Wiener Musikverein")},
            item | {"alias": lit("musikverein")},
            item | {"partOf": uri("Q2")},
            item | {"partOf": uri("Q3")},
        ],
        {"Q2": "Some Centre"},
    )
    assert found is not None
    assert (found.id, found.kind, found.name) == ("Q1", "venue", "Musikverein")
    assert set(found.claims) == {
        SourceClaim("also_known_as", value="Wiener Musikverein"),
        SourceClaim("venue_type", value="concert_hall"),
        SourceClaim("based_in", "place", "Vienna", object_wikidata_id="Q1741"),
        SourceClaim("part_of", "venue", "Some Centre", object_wikidata_id="Q2"),
        SourceClaim("coordinates", value="48.2,16.37"),
    }
    assert found.raw["areas"] == [
        {"item": "Q1741", "names": ["Vienna"]},
        {"item": "Q267329", "names": ["Innere Stadt"]},
    ]


def test_an_item_without_a_name_is_skipped() -> None:
    assert document([{"item": uri("Q1"), "itemLabel": lit("Q1")}]) is None


def test_the_best_known_city_wins() -> None:
    areas = areas_of(
        area_rows("Q5", "Metropolis of Lyon", CITY, links=40),
        area_rows("Q6", "Lyon", CITY, parent="Q5", links=250),
    )
    assert areas.city({"Q5", "Q6"}) == "Q6"


def test_a_municipality_is_read_as_the_city_it_is_named_after() -> None:
    areas = areas_of(
        area_rows("Q5", "Stockholm Municipality", seat="Q6"), area_rows("Q6", "Stockholm", CITY, links=200)
    )
    assert areas.city({"Q5"}) == "Q6"


def test_a_state_is_not_its_capital() -> None:
    areas = areas_of(area_rows("Q5", "Florida", seat="Q6"), area_rows("Q6", "Tallahassee", CITY))
    assert areas.city({"Q5"}) is None


def test_a_seat_without_a_name_is_left_out() -> None:
    assert areas_of(area_rows("Q5", "Baden-Baden area", seat="Q6")).city({"Q5"}) is None


def test_a_london_borough_is_london() -> None:
    areas = areas_of(
        area_rows("Q5", "City of Westminster", CITY, parent=LONDON_REGION, links=80),
        area_rows(LONDON_REGION, "Greater London", SETTLEMENT),
        area_rows(LONDON, "London", CITY, links=300),
    )
    assert areas.city({"Q5", LONDON_REGION}) == LONDON


def test_without_a_city_the_innermost_settlement_counts() -> None:
    areas = areas_of(
        area_rows("Q5", "Lewes District", SETTLEMENT), area_rows("Q6", "Glynde", SETTLEMENT, parent="Q5")
    )
    assert areas.city({"Q5", "Q6"}) == "Q6"


def serve(request: httpx.Request) -> httpx.Response:
    """Two halls, one in the other, in Vienna."""
    query = urllib.parse.parse_qs(request.content.decode())["query"][0]
    rows: list[dict[str, Any]]
    if "?sub wdt:P279*" in query:
        rows = [{"item": uri("Q1")}] if "sitelinks" in query else [{"item": uri("Q2")}, {"item": uri("Q1")}]
    elif "?itemLabel" in query:
        rows = [{"item": uri(q), "itemLabel": lit(f"Hall {q}")} for q in ("Q1", "Q2") if f"wd:{q} " in query]
    elif "?partOf" in query:
        rows = [{"item": uri("Q1"), "partOf": uri("Q2")}]
    elif "?seat" in query:
        rows = area_rows("Q1741", "Vienna", CITY)
    else:
        rows = [{"item": uri("Q1"), "area": uri("Q1741")}]
    return httpx.Response(200, json={"results": {"bindings": rows}})


def test_an_id_query_short_of_its_floor_fails_the_run() -> None:
    with pytest.raises(RuntimeError, match="slice missing"):
        _fetch_venue_qids(mock_session(serve))


def test_scrape_yields_each_hall_with_its_city_and_building(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(venues, "MIN_HALLS", 1)
    monkeypatch.setattr(venues, "MIN_THEATRES", 1)
    hall, building = WikidataVenuesAdapter().scrape(mock_session(serve))
    assert (hall.id, building.id) == ("Q1", "Q2")
    assert {c.predicate: c.object_label for c in hall.claims} == {"based_in": "Vienna", "part_of": "Hall Q2"}
    assert building.claims == ()


def test_the_adapter_is_registered() -> None:
    assert isinstance(REGISTRY["wikidata_venues"], WikidataVenuesAdapter)
