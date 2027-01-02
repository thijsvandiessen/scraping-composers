"""Tests for folding Wikidata SPARQL result rows into SourceRecords."""

import random
import re
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

import composer_scrapers.wikidata.query as query_mod
import httpx
import pytest
from composer_http import PageCache
from composer_http.testing import mock_session
from composer_schema import SourceClaim
from composer_scrapers.wikidata import WikidataAdapter
from composer_scrapers.wikidata.parse import RELATIONS, _format_time, _records_from_rows
from composer_scrapers.wikidata.query import (
    ID_QUERY,
    LABEL_LANGUAGES,
    MULTI_QUERY,
    NAME_LABELS_QUERY,
    NAMES_QUERY,
    OCCUPATIONS,
    QUERY,
    RELATIONS_QUERY,
    SCHOOLING_QUERY,
    SCHOOLS_QUERY,
    _fetch_metrics,
    _fetch_names,
    _fetch_page,
    _fetch_population,
    _fetch_qids,
    _run_query,
    fetch_schools,
    numeric_qids,
    pages,
    population_pages,
)
from hypothesis import given
from hypothesis import strategies as st

ENTITY = "http://www.wikidata.org/entity/"


def row(qid: str, label: str | None = None, **vars: str) -> dict[str, Any]:
    """A SPARQL JSON result row; ``vars`` are bound result variables."""
    bindings: dict[str, Any] = {"item": {"type": "uri", "value": f"http://www.wikidata.org/entity/{qid}"}}
    if label is not None:
        bindings["itemLabel"] = {"type": "literal", "value": label}
    for var, value in vars.items():
        bindings[var] = {"type": "literal", "value": value}
    return bindings


def test_rows_for_one_composer_fold_into_one_record() -> None:
    rows = [
        row(
            "Q255",
            "Ludwig van Beethoven",
            birth="1770-12-16T00:00:00Z",
            death="1827-03-26T00:00:00Z",
            birthPlaceLabel="Bonn",
            genre=f"{ENTITY}Q1344",
            genreLabel="opera",
        ),
        row(
            "Q255",
            "Ludwig van Beethoven",
            birth="1770-12-16T00:00:00Z",
            genre=f"{ENTITY}Q9734",
            genreLabel="symphony",
        ),
    ]
    (record,) = _records_from_rows(rows)

    assert record.external_id == "Q255"
    assert record.name == "Ludwig van Beethoven"
    assert record.url == "https://www.wikidata.org/wiki/Q255"
    assert record.claims == (
        SourceClaim("has_profession", "profession", "composer"),
        SourceClaim("born_on", value="1770-12-16"),  # time part stripped
        SourceClaim("died_on", value="1827-03-26"),
        SourceClaim("born_in", "place", "Bonn"),
        SourceClaim("has_genre", "genre", "opera", object_wikidata_id="Q1344"),  # duplicates folded
        SourceClaim("has_genre", "genre", "symphony", object_wikidata_id="Q9734"),
    )
    assert record.raw["genre"] == [
        {"item": "Q1344", "label": "opera"},
        {"item": "Q9734", "label": "symphony"},
    ]


def test_minimal_composer_still_claims_the_profession() -> None:
    (record,) = _records_from_rows([row("Q1", "Anonymous Composer")])
    assert record.claims == (SourceClaim("has_profession", "profession", "composer"),)


def test_items_the_label_service_cannot_name_are_skipped() -> None:
    # the label service echoes the QID back when no label exists
    rows = [row("Q2", "Q2", birth="1900-01-01T00:00:00Z"), row("Q3", "Maurice Ravel"), row("Q4")]
    records = _records_from_rows(rows)
    assert [r.name for r in records] == ["Maurice Ravel"]


def test_claim_objects_without_english_label_are_skipped() -> None:
    (record,) = _records_from_rows([row("Q5", "Some Composer", birthPlaceLabel="Q1234")])
    assert record.claims == (SourceClaim("has_profession", "profession", "composer"),)


def test_unknown_value_blank_nodes_are_ignored() -> None:
    rows = [
        {
            "item": {"type": "uri", "value": "http://www.wikidata.org/entity/Q6"},
            "itemLabel": {"type": "literal", "value": "Unknown Birthday"},
            "birth": {"type": "bnode", "value": "t42"},  # Wikidata "unknown value"
        }
    ]
    (record,) = _records_from_rows(rows)
    assert record.claims == (SourceClaim("has_profession", "profession", "composer"),)


def test_negative_years_survive_date_truncation() -> None:
    (record,) = _records_from_rows([row("Q7", "Ancient Composer", birth="-0500-01-01T00:00:00Z")])
    assert SourceClaim("born_on", value="-0500-01-01") in record.claims


def test_year_precision_dates_are_truncated_to_the_year() -> None:
    # precision 9 = year: the padded 01-01 is not real, so it must be dropped
    (record,) = _records_from_rows(
        [
            row(
                "Q10",
                "Year Only",
                birth="1756-01-01T00:00:00Z",
                birthPrecision="9",
                death="1791-12-05T00:00:00Z",
                deathPrecision="11",
            )
        ]
    )
    assert SourceClaim("born_on", value="1756") in record.claims
    assert SourceClaim("died_on", value="1791-12-05") in record.claims  # day precision kept in full


def test_month_precision_dates_keep_year_and_month() -> None:
    # precision 10 = month: keep YYYY-MM, drop the padded day
    (record,) = _records_from_rows(
        [row("Q11", "Month Only", birth="1810-03-01T00:00:00Z", birthPrecision="10")]
    )
    assert SourceClaim("born_on", value="1810-03") in record.claims


def test_year_precision_negative_year_keeps_its_sign() -> None:
    (record,) = _records_from_rows([row("Q12", "Ancient", birth="-0550-01-01T00:00:00Z", birthPrecision="9")])
    assert SourceClaim("born_on", value="-0550") in record.claims


def test_dates_vaguer_than_a_year_are_left_out() -> None:
    # Wikidata writes "20th century" as 2000 with precision 7; the composer was not born in 2000
    (record,) = _records_from_rows(
        [
            row(
                "Q13",
                "Century Only",
                birth="2000-01-01T00:00:00Z",
                birthPrecision="7",
                death="1987-01-01T00:00:00Z",
                deathPrecision="9",
            )
        ]
    )
    assert not [claim for claim in record.claims if claim.predicate == "born_on"]
    assert SourceClaim("died_on", value="1987") in record.claims


@pytest.mark.parametrize(
    "value,precision,expected",
    [
        ("1756-01-27T00:00:00Z", "11", "1756-01-27"),  # day
        ("1810-03-01T00:00:00Z", "10", "1810-03"),  # month
        ("1756-01-01T00:00:00Z", "9", "1756"),  # year
        ("1700-01-01T00:00:00Z", "8", None),  # decade -> too vague for a year
        ("1700-01-01T00:00:00Z", "7", None),  # century -> too vague for a year
        ("-0550-01-01T00:00:00Z", "9", "-0550"),  # BCE keeps its sign
        ("1756-01-27T00:00:00Z", None, "1756-01-27"),  # missing precision -> assume full
        ("1756-01-27T00:00:00Z", "garbage", "1756-01-27"),  # unparseable precision -> assume full
        # not a time literal (e.g. an "unknown value" node) -> passed through, never raises
        (
            "http://www.wikidata.org/.well-known/genid/abc",
            "11",
            "http://www.wikidata.org/.well-known/genid/abc",
        ),
    ],
)
def test_format_time(value: str, precision: str | None, expected: str | None) -> None:
    assert _format_time(value, precision) == expected


def test_truncated_body_is_retried_via_uncached_post(monkeypatch: pytest.MonkeyPatch) -> None:
    """A WDQS timeout can truncate the body mid-stream yet still return 200;
    the retry must not hit the edge cache (POST bypasses it) or it would get
    the same broken body back for 300s."""
    monkeypatch.setattr("composer_http.time.sleep", lambda _: None)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            # truncated mid-stream by a WDQS timeout, still served as 200 OK
            return httpx.Response(200, text='{"results": {"bindings": [{"item": {"va')
        return httpx.Response(200, json={"results": {"bindings": []}})

    with mock_session(handler) as client:
        assert _run_query(client, "SELECT ?item WHERE {}", "test") == []

    assert len(requests) == 2
    assert all(r.method == "POST" for r in requests)  # POSTs are never edge-cached


def test_fetch_page_binds_the_batch_as_values() -> None:
    """Pages are driven from a client-side id list, so the batch goes out as a
    VALUES block -- no server-side cursor, and nothing to seek past."""
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(urllib.parse.parse_qs(request.read().decode())["query"][0])
        return httpx.Response(200, json={"results": {"bindings": [row("Q6600"), row("Q7")]}})

    with mock_session(handler) as client:
        _fetch_page(client, ["Q6600", "Q7"])

    assert "VALUES ?item { wd:Q6600 wd:Q7 }" in captured[0]
    assert "OFFSET" not in captured[0]
    assert "FILTER" not in captured[0]


def test_labels_fall_back_to_the_language_agnostic_ones() -> None:
    """Wikidata is migrating names that are spelled the same everywhere out of
    "en" and into "mul". Q254 has only a mul label, so asking for "en" alone
    gets "Q254" echoed back and drops Mozart from the dataset entirely."""
    assert LABEL_LANGUAGES == "en,mul"
    for template in (QUERY, MULTI_QUERY):
        rendered = template.format(values="wd:Q254", languages=LABEL_LANGUAGES)
        assert 'bd:serviceParam wikibase:language "en,mul"' in rendered


def test_multi_valued_fields_are_unioned_not_optional() -> None:
    """OPTIONALs multiply: aliases (every language) x genres x countries ran to
    tens of thousands of rows for a well-documented composer and truncated the
    response. UNION makes a page cost the sum, not the product."""
    assert "OPTIONAL" not in MULTI_QUERY
    assert MULTI_QUERY.count("UNION") == 3
    for var in ("?countryLabel", "?genre", "?genreLabel", "?movement", "?movementLabel", "?alias"):
        assert var in MULTI_QUERY
        assert var not in QUERY  # split out of the single-valued query


def test_fetch_page_concatenates_both_queries_label_bearing_rows_first() -> None:
    """``_fold_rows`` takes an item's label from the first row it sees, so the
    labelled QUERY rows have to lead the MULTI_QUERY rows."""
    responses = {
        "?itemLabel": [row("Q7294", "Johannes Brahms", birth="1833-05-07T00:00:00Z")],
        "UNION": [row("Q7294", genre=f"{ENTITY}Q9734", genreLabel="symphony"), row("Q7294", alias="Brahms")],
        "?relation": [relation("Q7294", "P1066", "Q61658", "Eduard Marxsen")],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        query = urllib.parse.parse_qs(request.read().decode())["query"][0]
        key = next(key for key in responses if key in query)
        return httpx.Response(200, json={"results": {"bindings": responses[key]}})

    with mock_session(handler) as client:
        (record,) = _records_from_rows(_fetch_page(client, ["Q7294"]))

    assert record.name == "Johannes Brahms"
    assert record.claims == (
        SourceClaim("has_profession", "profession", "composer"),
        SourceClaim("born_on", value="1833-05-07"),
        SourceClaim("also_known_as", value="Brahms"),
        SourceClaim("has_genre", "genre", "symphony", object_wikidata_id="Q9734"),
        SourceClaim("student_of", "person", "Eduard Marxsen", object_wikidata_id="Q61658"),
    )


def test_fetch_page_fails_when_wdqs_drops_an_item() -> None:
    """Every pattern but VALUES is OPTIONAL, so a bound item must come back.
    A short page is a silent hole (issue #181) and has to fail the run."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": {"bindings": [row("Q6600")]}})

    with mock_session(handler) as client:
        with pytest.raises(RuntimeError, match="1 of 2 requested items"):
            _fetch_page(client, ["Q6600", "Q7"])


def test_fetch_qids_orders_the_population_numerically() -> None:
    """Lexicographic order would bury the low (famous) QIDs behind every
    Q1000000+ id, and it is what broke keyset paging in the first place."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert "ORDER BY" not in urllib.parse.parse_qs(request.read().decode())["query"][0]
        rows = [row(q) for q in ("Q1339", "Q101424951", "Q255", "Q7294", "Q1339")]
        return httpx.Response(200, json={"results": {"bindings": rows}})

    with mock_session(handler) as client:
        assert _fetch_qids(client) == ["Q255", "Q1339", "Q7294", "Q101424951"]


COMPOSER, CONDUCTOR = "Q36834", "Q158852"


def _occupation_wdqs(holders: dict[str, list[str]]) -> Callable[[httpx.Request], httpx.Response]:
    """A WDQS answering each occupation's id query with ``holders[occupation]``."""

    def handler(request: httpx.Request) -> httpx.Response:
        query = urllib.parse.parse_qs(request.read().decode())["query"][0]
        (occupation,) = re.findall(r"wdt:P106 wd:(Q\d+)", query)
        return httpx.Response(
            200, json={"results": {"bindings": [row(q) for q in holders.get(occupation, [])]}}
        )

    return handler


def test_the_population_is_composers_first_then_the_conductors_not_already_in() -> None:
    """Adding an occupation appends batches: the composer batches, and so their
    mirrored answers, stay exactly what they were before conductors (#453)."""
    holders = {COMPOSER: ["Q7294", "Q255", "Q1339"], CONDUCTOR: ["Q1339", "Q312699", "Q57"]}
    with mock_session(_occupation_wdqs(holders)) as client:
        population = _fetch_population(client)

    assert list(population) == ["Q255", "Q1339", "Q7294", "Q57", "Q312699"]
    assert population["Q255"] == {"composer"}
    assert population["Q1339"] == {"composer", "conductor"}
    assert population["Q312699"] == {"conductor"}


def test_an_occupation_answering_nothing_fails_the_run() -> None:
    """An empty conductor list is WDQS failing; yielding only the composers
    would drop every conductor from silver."""
    with mock_session(_occupation_wdqs({COMPOSER: ["Q255"]})) as client:
        with pytest.raises(RuntimeError, match="no conductor ids"):
            _fetch_population(client)


def test_each_id_query_binds_one_occupation() -> None:
    """One VALUES query over every occupation carries the occupation on each
    row, and WDQS truncated that answer at its 60s cap (live, 2026-11)."""
    assert set(OCCUPATIONS) == {COMPOSER, CONDUCTOR}
    query = ID_QUERY.format(occupation=CONDUCTOR)
    assert "VALUES" not in query and "wdt:P106 wd:Q158852" in query


def test_a_record_claims_the_professions_it_was_enumerated_by() -> None:
    rows = [row("Q312699", "Zubin Mehta"), row("Q1339", "Johann Sebastian Bach")]
    professions = {"Q312699": frozenset({"conductor"}), "Q1339": frozenset({"composer", "conductor"})}
    mehta, bach = _records_from_rows(rows, None, professions)

    def claimed(record: Any) -> list[str]:
        return [c.object_label for c in record.claims if c.predicate == "has_profession"]

    assert claimed(mehta) == ["conductor"]
    assert claimed(bach) == ["composer", "conductor"]


def metrics_row(qid: str, **vars: str) -> dict[str, Any]:
    bindings: dict[str, Any] = {"item": {"type": "uri", "value": f"http://www.wikidata.org/entity/{qid}"}}
    for var, value in vars.items():
        bindings[var] = {"type": "literal", "value": value}
    return bindings


def test_fetch_metrics_keys_rows_by_qid() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        form = urllib.parse.parse_qs(request.read().decode())
        assert "wd:Q255 wd:Q7" in form["query"][0]  # VALUES block
        rows = [
            metrics_row("Q255", sitelinks="273", statements="547", identifiers="370", works="342"),
            metrics_row("Q7", sitelinks="1", statements="8", identifiers="2", works="0"),
        ]
        return httpx.Response(200, json={"results": {"bindings": rows}})

    with mock_session(handler) as client:
        metrics = _fetch_metrics(client, ["Q255", "Q7"])

    assert metrics["Q255"] == {"sitelinks": "273", "statements": "547", "identifiers": "370", "works": "342"}
    assert metrics["Q7"]["works"] == "0"


def test_query_requests_the_musicbrainz_artist_id() -> None:
    assert "wdt:P434 ?musicbrainz" in QUERY
    assert "?musicbrainz\n" in QUERY  # projected in the SELECT clause


def test_musicbrainz_id_becomes_a_literal_claim() -> None:
    (record,) = _records_from_rows(
        [row("Q255", "Ludwig van Beethoven", musicbrainz="1f9df192-a621-4f54-8850-2c5373b7eac9")]
    )
    assert SourceClaim("musicbrainz_id", value="1f9df192-a621-4f54-8850-2c5373b7eac9") in record.claims
    assert record.raw["musicbrainz"] == ["1f9df192-a621-4f54-8850-2c5373b7eac9"]


def test_aliases_are_stored_verbatim_not_date_truncated() -> None:
    # aliases must not run through the time formatter, which splits on "T"
    (record,) = _records_from_rows([row("Q13", "Pyotr Ilyich Tchaikovsky", alias="Peter Tschaikowsky")])
    assert SourceClaim("also_known_as", value="Peter Tschaikowsky") in record.claims


def test_movement_becomes_an_in_movement_claim_pinned_to_its_qid() -> None:
    (record,) = _records_from_rows(
        [row("Q8", "Baroque Person", movement=f"{ENTITY}Q8361", movementLabel="Baroque music")]
    )
    assert (
        SourceClaim("in_movement", "movement", "Baroque music", object_wikidata_id="Q8361") in record.claims
    )
    assert record.raw["movement"] == [{"item": "Q8361", "label": "Baroque music"}]


def test_genres_and_movements_without_a_label_or_an_item_are_skipped() -> None:
    """A label alone is no longer enough: the QID is the entity's key. And a
    bare-QID label means the label service had nothing to name it with."""
    (record,) = _records_from_rows(
        [
            row("Q8", "Someone", genreLabel="opera"),  # no ?genre
            row("Q8", "Someone", genre=f"{ENTITY}Q123", genreLabel="Q123"),
            row("Q8", "Someone", movement=f"{ENTITY}Q8361", movementLabel="Baroque music"),
        ]
    )
    assert [c.predicate for c in record.claims if c.object_kind in ("genre", "movement")] == ["in_movement"]
    assert "genre" not in record.raw


def entity(qid: str) -> str:
    return f"http://www.wikidata.org/entity/{qid}"


def test_place_claims_are_pinned_to_the_item_they_name() -> None:
    (record,) = _records_from_rows(
        [
            row("Q255", "Ludwig van Beethoven", birthPlace=entity("Q586"), birthPlaceLabel="Bonn"),
            row("Q255", "Ludwig van Beethoven", deathPlace=entity("Q1741"), deathPlaceLabel="Vienna"),
            row("Q255", country=entity("Q27306"), countryLabel="Electorate of Cologne"),
        ]
    )
    assert SourceClaim("born_in", "place", "Bonn", object_wikidata_id="Q586") in record.claims
    assert SourceClaim("died_in", "place", "Vienna", object_wikidata_id="Q1741") in record.claims
    assert (
        SourceClaim("citizen_of", "place", "Electorate of Cologne", object_wikidata_id="Q27306")
        in record.claims
    )
    assert record.raw["birthPlace"] == ["Q586"]
    assert record.raw["country"] == ["Q27306"]
    assert "?birthPlace ?birthPlaceLabel" in QUERY and "?country ?countryLabel" in MULTI_QUERY


def test_two_places_sharing_a_label_stay_two_claims() -> None:
    (record,) = _records_from_rows(
        [
            row("Q1", "A", country=entity("Q230"), countryLabel="Georgia"),
            row("Q1", "A", country=entity("Q1428"), countryLabel="Georgia"),
        ]
    )
    assert [c.object_wikidata_id for c in record.claims if c.predicate == "citizen_of"] == ["Q1428", "Q230"]


def test_a_place_label_without_its_item_is_claimed_unpinned() -> None:
    (record,) = _records_from_rows([row("Q255", "Ludwig van Beethoven", birthPlaceLabel="Bonn")])
    assert SourceClaim("born_in", "place", "Bonn") in record.claims


def test_an_unknown_value_place_is_not_a_place() -> None:
    genid = "http://www.wikidata.org/.well-known/genid/fe048b58a583dff76d1ac48db02c39be"
    (record,) = _records_from_rows([row("Q255", "L", deathPlace=genid, deathPlaceLabel=genid)])
    assert not [c for c in record.claims if c.predicate == "died_in"]


def test_genres_are_pinned_once_alongside_places() -> None:
    """Genres are pinned through ``ITEM_FIELDS`` (#349), places through the
    pins; the two don't double up a genre claim."""
    (record,) = _records_from_rows([row("Q255", "L", genre=entity("Q1344"), genreLabel="opera")])
    assert [c for c in record.claims if c.predicate == "has_genre"] == [
        SourceClaim("has_genre", "genre", "opera", object_wikidata_id="Q1344")
    ]


def test_metrics_become_literal_claims_and_land_in_raw() -> None:
    metrics = {"Q255": {"sitelinks": "273", "statements": "547", "identifiers": "370", "works": "342"}}
    (record,) = _records_from_rows([row("Q255", "Ludwig van Beethoven")], metrics)

    assert SourceClaim("sitelink_count", value="273") in record.claims
    assert SourceClaim("statement_count", value="547") in record.claims
    assert SourceClaim("identifier_count", value="370") in record.claims
    assert SourceClaim("work_count", value="342") in record.claims
    assert record.raw["sitelinks"] == "273"


def relation(qid: str, prop: str, other: str, label: str) -> dict[str, Any]:
    """A RELATIONS_QUERY row: ``qid`` relates to ``other`` via ``prop``."""
    return row(qid) | {
        "relation": {"type": "uri", "value": f"http://www.wikidata.org/prop/direct/{prop}"},
        "other": {"type": "uri", "value": f"http://www.wikidata.org/entity/{other}"},
        "otherLabel": {"type": "literal", "value": label},
    }


def test_relations_become_person_claims_pinned_to_the_other_qid() -> None:
    (record,) = _records_from_rows(
        [
            row("Q7294", "Johannes Brahms"),
            relation("Q7294", "P1066", "Q61658", "Eduard Marxsen"),
            relation("Q7294", "P737", "Q255", "Ludwig van Beethoven"),
            relation("Q7294", "P22", "Q1683937", "Johann Jakob Brahms"),
        ]
    )

    assert record.claims == (
        SourceClaim("has_profession", "profession", "composer"),
        SourceClaim("child_of", "person", "Johann Jakob Brahms", object_wikidata_id="Q1683937"),
        SourceClaim("influenced_by", "person", "Ludwig van Beethoven", object_wikidata_id="Q255"),
        SourceClaim("student_of", "person", "Eduard Marxsen", object_wikidata_id="Q61658"),
    )
    assert record.raw["relations"][0] == {
        "predicate": "child_of",
        "item": "Q1683937",
        "label": "Johann Jakob Brahms",
    }


def test_relations_to_unnamed_items_or_unasked_properties_are_skipped() -> None:
    (record,) = _records_from_rows(
        [
            row("Q7294", "Johannes Brahms"),
            relation("Q7294", "P1066", "Q99999999", "Q99999999"),  # label service echoed the QID
            relation("Q7294", "P1038", "Q61658", "Eduard Marxsen"),  # not a RELATIONS property
        ]
    )
    assert record.claims == (SourceClaim("has_profession", "profession", "composer"),)
    assert "relations" not in record.raw


def test_relations_query_asks_every_relation_and_only_of_humans() -> None:
    rendered = RELATIONS_QUERY.format(
        values="wd:Q7294", relations=" ".join(f"wdt:{p}" for p, _ in RELATIONS), languages="en,mul"
    )
    for prop, _ in RELATIONS:
        assert f"wdt:{prop}" in rendered
    # P737 also names movements and works; only people become person entities
    assert "?other wdt:P31 wd:Q5" in rendered
    assert "OPTIONAL" not in rendered


def name_row(qid: str, part: str, name: str, ordinal: str | None = None) -> dict[str, Any]:
    """A NAMES_QUERY row: ``qid`` has the family or given name item ``name``."""
    bindings = row(qid, part=part)
    bindings["name"] = {"type": "uri", "value": entity(name)}
    if ordinal is not None:
        bindings["ordinal"] = {"type": "literal", "value": ordinal}
    return bindings


def _names_wdqs(
    statements: list[dict[str, Any]], labels: dict[str, str]
) -> tuple[list[str], Callable[[httpx.Request], httpx.Response]]:
    """WDQS answering NAMES_QUERY with ``statements`` and NAME_LABELS_QUERY
    from ``labels`` (an item it has none for is echoed as its QID)."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        query = urllib.parse.parse_qs(request.read().decode())["query"][0]
        asked.append(query)
        if "?part" in query:
            return httpx.Response(200, json={"results": {"bindings": statements}})
        items = re.findall(r"wd:(Q\d+)", query)
        return httpx.Response(200, json={"results": {"bindings": [row(q, labels.get(q, q)) for q in items]}})

    return asked, handler


def test_fetch_names_lists_family_and_given_names_in_their_order() -> None:
    """J.S. Bach's given names come numbered (P1545); Vaughan Williams's two
    family names do not, and are listed by label. A name item without a label,
    and a statement whose value is "unknown value", are left out."""
    statements = [
        name_row("Q1339", "given", "Q4844560", "2"),
        name_row("Q1339", "given", "Q11122389", "1"),
        name_row("Q1339", "family", "Q1409748"),
        name_row("Q207947", "family", "Q1688722"),
        name_row("Q207947", "family", "Q12805306"),
        name_row("Q207947", "given", "Q9"),  # no label
        row("Q207947", part="given", name="http://www.wikidata.org/.well-known/genid/abc"),
    ]
    labels = {
        "Q4844560": "Sebastian",
        "Q11122389": "Johann",
        "Q1409748": "Bach",
        "Q1688722": "Williams",
        "Q12805306": "Vaughan",
    }
    asked, handler = _names_wdqs(statements, labels)

    with mock_session(handler) as session:
        names = _fetch_names(session, ["Q1339", "Q207947", "Q5"])

    assert names == {
        "Q1339": {
            "family_names": [{"item": "Q1409748", "label": "Bach"}],
            "given_names": [
                {"item": "Q11122389", "label": "Johann", "ordinal": 1},
                {"item": "Q4844560", "label": "Sebastian", "ordinal": 2},
            ],
        },
        "Q207947": {
            "family_names": [
                {"item": "Q12805306", "label": "Vaughan"},
                {"item": "Q1688722", "label": "Williams"},
            ],
        },
    }
    assert len(asked) == 2 and "wd:Q1339 wd:Q207947 wd:Q5" in asked[0]
    assert f'"{LABEL_LANGUAGES}"' in asked[1]


def test_fetch_names_asks_no_labels_for_a_page_without_names() -> None:
    asked, handler = _names_wdqs([], {})
    with mock_session(handler) as session:
        assert _fetch_names(session, ["Q5"]) == {}
    assert len(asked) == 1


def test_names_land_in_the_raw_record_not_in_claims() -> None:
    names = {"Q314176": {"family_names": [{"item": "Q2354177", "label": "Tan"}]}}
    (record,) = _records_from_rows([row("Q314176", "Tan Dun")], names=names)
    assert record.raw["family_names"] == [{"item": "Q2354177", "label": "Tan"}]
    assert "given_names" not in record.raw
    assert record.claims == (SourceClaim("has_profession", "profession", "composer"),)


def test_the_names_query_reads_best_rank_statements_without_the_label_service() -> None:
    """Joined to the statement rows, the label service took 44s on a 500-item
    page and 504'd as a subquery (live, 2026-12); the labels are a second query."""
    assert "SERVICE wikibase:label" not in NAMES_QUERY
    assert NAMES_QUERY.count("wikibase:BestRank") == 2
    for prop in ("P734", "P735"):
        assert f"p:{prop} ?statement" in NAMES_QUERY and f"ps:{prop} ?name" in NAMES_QUERY
    assert "OPTIONAL {{ ?statement pq:P1545 ?ordinal . }}" in NAMES_QUERY
    assert "SERVICE wikibase:label" in NAME_LABELS_QUERY


def schooling_row(qid: str, relation: str, statement: str, school: str, **years: str) -> dict[str, Any]:
    """A SCHOOLING_QUERY row: ``statement`` says ``qid`` studied or taught at ``school``."""
    return row(qid, relation=relation, statement=statement, **years) | {
        "school": {"type": "uri", "value": entity(school)}
    }


def _schools_wdqs(
    statements: list[dict[str, Any]], schools: dict[str, str]
) -> tuple[list[str], Callable[[httpx.Request], httpx.Response]]:
    """WDQS answering SCHOOLING_QUERY with ``statements``, and the queries for
    schools and subjects with the items they ask about that are in ``schools``."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        query = urllib.parse.parse_qs(request.read().decode())["query"][0]
        asked.append(query)
        if "p:P69" in query:
            return httpx.Response(200, json={"results": {"bindings": statements}})
        items = [q for q in re.findall(r"wd:(Q\d+)", query) if q in schools]
        return httpx.Response(200, json={"results": {"bindings": [row(q, schools[q]) for q in items]}})

    return asked, handler


def test_fetch_schools_lists_where_a_person_studied_and_taught() -> None:
    """Grieg studied in Leipzig 1858-1862. An employer that is no school, a
    school without a label and an "unknown value" are left out, and so is a year
    Wikidata knows only to the decade."""
    statements = [
        schooling_row(
            "Q80621", "P69", "s1", "Q533677",
            start="1858-10-06T00:00:00Z", startPrecision="11", end="1862-01-01T00:00:00Z", endPrecision="9",
        ),
        schooling_row("Q80621", "P69", "s1", "Q533677", start="1859-01-01T00:00:00Z", startPrecision="9"),
        schooling_row("Q80621", "P69", "s2", "Q533677", start="1850-01-01T00:00:00Z", startPrecision="8"),
        schooling_row("Q80621", "P69", "s2", "Q533677", subject=entity("Q5994")),
        schooling_row("Q80621", "P108", "s3", "Q9531"),  # the BBC
        schooling_row("Q80621", "P69", "s4", "Q11326789"),  # a school without a label
        row("Q80621", relation="P69", statement="s5", school="http://www.wikidata.org/.well-known/genid/a"),
        schooling_row("Q1268", "P108", "s6", "Q1126229"),
    ]  # fmt: skip
    schools = {
        "Q533677": "Leipzig Conservatory",
        "Q11326789": "Q11326789",
        "Q1126229": "Warsaw Lyceum",
        "Q5994": "piano",
    }
    asked, handler = _schools_wdqs(statements, schools)

    with mock_session(handler) as session:
        found = fetch_schools(session, ["Q80621", "Q1268", "Q5"])

    leipzig = {"predicate": "studied_at", "item": "Q533677", "label": "Leipzig Conservatory"}
    assert found == {
        "Q80621": [leipzig | {"subject": "piano"}, leipzig | {"start": "1858-10-06", "end": "1862"}],
        "Q1268": [{"predicate": "taught_at", "item": "Q1126229", "label": "Warsaw Lyceum"}],
    }
    assert len(asked) == 3


def test_fetch_schools_asks_which_are_schools_only_when_there_are_any() -> None:
    asked, handler = _schools_wdqs([], {})
    with mock_session(handler) as session:
        assert fetch_schools(session, ["Q5"]) == {}
    assert len(asked) == 1


def test_schools_become_claims_with_their_years() -> None:
    attended = [
        {"predicate": "studied_at", "item": "Q533677", "label": "Leipzig", "start": "1858", "end": "1862"},
        {"predicate": "taught_at", "item": "Q1126229", "label": "Warsaw Lyceum", "subject": "French"},
    ]  # fmt: skip
    (record,) = _records_from_rows([row("Q80621", "Edvard Grieg")], schools={"Q80621": attended})
    assert record.raw["schools"] == attended
    assert record.claims[1:] == (
        SourceClaim(
            "studied_at", "school", "Leipzig",
            object_wikidata_id="Q533677", qualifiers=(("end", "1862"), ("start", "1858")),
        ),
        SourceClaim("taught_at", "school", "Warsaw Lyceum",
            object_wikidata_id="Q1126229", qualifiers=(("subject", "French"),),
        ),
    )  # fmt: skip


def test_the_school_class_is_not_asked_beside_the_statements() -> None:
    """In one query with them it timed out on v1 of the service (live, 2027-01)."""
    assert "P279" not in SCHOOLING_QUERY and "SERVICE" not in SCHOOLING_QUERY
    assert SCHOOLING_QUERY.count("wikibase:BestRank") == 2
    assert "wdt:P31/wdt:P279* ?class" in SCHOOLS_QUERY


def test_records_without_metrics_get_no_metric_claims() -> None:
    (record,) = _records_from_rows([row("Q9", "Uncounted Composer")], {"Q999": {"sitelinks": "5"}})
    assert record.claims == (SourceClaim("has_profession", "profession", "composer"),)


# ---------------------------------------------------------------------------
# _run_query
# ---------------------------------------------------------------------------


def test_run_query_raises_after_all_retries_exhausted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("composer_http.time.sleep", lambda _: None)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="Internal Server Error")

    with mock_session(handler) as client:
        with pytest.raises(httpx.HTTPStatusError):
            _run_query(client, "SELECT ?x WHERE {}", "test query")


def test_run_query_honors_retry_after_header(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("composer_http.time.sleep", sleeps.append)
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(429, headers={"Retry-After": "30"}, text="Rate limited")
        return httpx.Response(200, json={"results": {"bindings": []}})

    with mock_session(handler) as client:
        result = _run_query(client, "SELECT ?x WHERE {}", "test query")

    assert result == []
    assert 30 in sleeps  # Retry-After overrides the 2^1=2 exponential backoff


def test_run_query_retries_on_malformed_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("composer_http.time.sleep", lambda _: None)
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) < 3:
            return httpx.Response(200, text='{"results": {"bindings": [{"item": {"va')
        return httpx.Response(200, json={"results": {"bindings": []}})

    with mock_session(handler) as client:
        result = _run_query(client, "SELECT ?x WHERE {}", "test query")

    assert len(attempts) == 3
    assert result == []


def _fake_wdqs(monkeypatch: pytest.MonkeyPatch, population: list[str]) -> list[str]:
    """Stand WDQS up over ``population``: the id query returns all of them, the
    detail and metrics queries answer whatever VALUES block they are given.
    Returns the list the queries got asked for, in request order."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        query = urllib.parse.parse_qs(request.read().decode())["query"][0]
        if "VALUES" not in query:  # the id query
            return httpx.Response(200, json={"results": {"bindings": [row(q) for q in population]}})
        qids = re.findall(r"wd:(Q\d+)", query.split("VALUES", 1)[1].split("}", 1)[0])
        if "?sitelinks" in query:
            return httpx.Response(200, json={"results": {"bindings": []}})
        asked.extend(qids)
        rows = [row(qid, f"Composer {qid}") for qid in qids]
        return httpx.Response(200, json={"results": {"bindings": rows}})

    monkeypatch.setattr(WikidataAdapter, "open_session", lambda self: mock_session(handler))
    return asked


def test_fetch_covers_every_composer_across_page_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    """The regression from issue #181: a cursor that disagreed with the server's
    ordering skipped whole ranges. Batching a client-side id list cannot."""
    population = ["Q254", "Q255", "Q1339", "Q7294", "Q101424951"] + [f"Q{n}" for n in range(2000, 3200)]
    _fake_wdqs(monkeypatch, population)

    fetched = [doc.id for doc in WikidataAdapter().fetch()]

    assert len(fetched) == len(population)
    assert set(fetched) == set(population)


def test_fetch_orders_pages_so_a_capped_run_gets_the_famous_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    population = [f"Q{n}" for n in range(1_000_000, 1_000_010)] + ["Q254", "Q255", "Q1339"]
    _fake_wdqs(monkeypatch, population)
    monkeypatch.setattr(query_mod, "PAGE_SIZE", 3)

    fetched = [doc.id for doc in WikidataAdapter().fetch(max_pages=2)]

    # a page is at least three fifths full, and at most full
    assert 2 <= len(fetched) <= 6
    assert fetched == numeric_qids(population)[: len(fetched)]


_qids = st.sets(st.integers(1, 10_000), max_size=400).map(lambda found: numeric_qids(f"Q{n}" for n in found))


@given(qids=_qids, size=st.integers(1, 60))
def test_pages_hold_every_item_once_in_order_within_the_size(qids: list[str], size: int) -> None:
    cut = pages(qids, size)
    assert [item for page in cut for item in page] == qids
    assert all(len(page) <= size for page in cut)
    assert all(len(page) >= size * 3 // 5 for page in cut[:-1])


def test_a_changed_population_leaves_nearly_every_page_alone() -> None:
    """Paged by position, one new low QID moved every later person to another
    page, whose queries were then all asked again (#528)."""
    rng = random.Random(528)
    everyone = rng.sample(range(1, 130_000_000), 20_010)
    before = pages(numeric_qids(f"Q{n}" for n in everyone[:20_000]))
    after = pages(numeric_qids(f"Q{n}" for n in everyone[5:]))  # five gone, ten new

    unchanged = {tuple(page) for page in before} & {tuple(page) for page in after}
    assert len(after) - len(unchanged) <= 25
    assert len(before) >= 45


def test_a_new_composer_leaves_the_conductors_pages_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(query_mod, "PAGE_SIZE", 4)
    composers = {f"Q{n}": frozenset({"composer"}) for n in range(1, 8)}
    conductors = {f"Q{n}": frozenset({"conductor"}) for n in range(100, 110)}

    before = population_pages(composers | conductors)
    after = population_pages(composers | {"Q8": frozenset({"composer", "conductor"})} | conductors)

    assert [item for page in after for item in page] == [*composers, "Q8", *conductors]
    on_conductors = [page for page in before if page[0] in conductors]
    assert on_conductors == [page for page in after if page[0] in conductors]
    assert [item for page in on_conductors for item in page] == list(conductors)


def test_fetch_carries_each_persons_names_and_schools(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        query = urllib.parse.parse_qs(request.read().decode())["query"][0]
        if "VALUES" not in query:  # the id query of each occupation
            rows = [row("Q314176")]
        elif "?part" in query:
            rows = [name_row("Q314176", "family", "Q2354177")]
        elif "p:P69" in query:
            rows = [schooling_row("Q314176", "P69", "s1", "Q49088")]
        elif "wd:Q49088" in query:
            rows = [row("Q49088", "Columbia University")]
        elif "?sitelinks" in query or "?relation" in query or "?alias" in query:
            rows = []
        elif "wd:Q2354177" in query:
            rows = [row("Q2354177", "Tan")]
        else:
            rows = [row("Q314176", "Tan Dun")]
        return httpx.Response(200, json={"results": {"bindings": rows}})

    monkeypatch.setattr(WikidataAdapter, "open_session", lambda self: mock_session(handler))

    (doc,) = WikidataAdapter().fetch()

    assert doc.raw["family_names"] == [{"item": "Q2354177", "label": "Tan"}]
    assert (
        SourceClaim("studied_at", "school", "Columbia University", object_wikidata_id="Q49088") in doc.claims
    )


def test_fetch_refuses_an_empty_population(monkeypatch: pytest.MonkeyPatch) -> None:
    """An id query that comes back empty means WDQS is broken, not that
    Wikidata has no composers -- yielding nothing would wipe silver clean."""
    _fake_wdqs(monkeypatch, [])

    with pytest.raises(RuntimeError, match="no composer ids"):
        list(WikidataAdapter().fetch())


# ---------------------------------------------------------------------------
# the mirror: keyed by the query, so an edited query is a miss
# ---------------------------------------------------------------------------


def _counting_wdqs(answers: dict[str, Any]) -> tuple[list[str], Any]:
    """A handler answering every query with *answers*, recording each query asked."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(urllib.parse.parse_qs(request.read().decode())["query"][0])
        return httpx.Response(200, json=answers)

    return asked, handler


def test_a_mirrored_query_is_not_asked_twice(tmp_path: Path) -> None:
    asked, handler = _counting_wdqs({"results": {"bindings": [row("Q1")]}})
    session = mock_session(handler, cache=PageCache(tmp_path / "pages.db"))
    for _ in range(2):
        assert _run_query(session, "SELECT ?item WHERE {}", "test", mirror=True) == [row("Q1")]
    assert len(asked) == 1


def test_an_edited_query_is_asked_again(tmp_path: Path) -> None:
    """The mirror key is the query's digest: changing the SPARQL in code must
    not keep serving what the old query returned."""
    asked, handler = _counting_wdqs({"results": {"bindings": [row("Q1")]}})
    session = mock_session(handler, cache=PageCache(tmp_path / "pages.db"))
    _run_query(session, "SELECT ?item WHERE {}", "test", mirror=True)
    _run_query(session, "SELECT ?item ?label WHERE {}", "test", mirror=True)
    assert len(asked) == 2


def test_the_id_list_is_never_mirrored(tmp_path: Path) -> None:
    """The id list is the enumerator: a re-run must see composers added since."""
    asked, handler = _counting_wdqs({"results": {"bindings": [row("Q1")]}})
    session = mock_session(handler, cache=PageCache(tmp_path / "pages.db"))
    _fetch_qids(session)
    _fetch_qids(session)
    assert len(asked) == 2 * len(OCCUPATIONS)


def test_a_short_detail_page_is_not_mirrored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A page missing a bound item fails the run; mirroring it would fail
    every run after it, too, until the cadence ran out."""
    monkeypatch.setattr("composer_http.time.sleep", lambda _: None)
    asked, handler = _counting_wdqs({"results": {"bindings": [row("Q1")]}})
    session = mock_session(handler, cache=PageCache(tmp_path / "pages.db"))
    for _ in range(2):
        with pytest.raises(RuntimeError, match="1 of 2"):
            _fetch_page(session, ["Q1", "Q2"])
    assert len(asked) == 2  # the detail query, asked afresh each time
