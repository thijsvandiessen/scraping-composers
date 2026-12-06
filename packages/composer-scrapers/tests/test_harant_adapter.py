"""Tests for the documents the harant adapter yields, over a fake site."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import httpx
import pytest
from composer_http.testing import mock_session
from composer_schema import EntityDocument, RefreshCadence, SourceClaim
from composer_scrapers import REGISTRY
from composer_scrapers.harant import HarantAdapter, comment_claims
from harant_pages import Cells, page, row


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("composer_http.time.sleep", lambda _: None)


def _scrape(site: Mapping[str, Sequence[Cells]], max_pages: int | None = None) -> dict[str, EntityDocument]:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=page(site.get(request.url.params["letter"], [])))

    with mock_session(handler) as session:
        return {doc.name: doc for doc in HarantAdapter().scrape(session, max_pages)}


def _claims(doc: EntityDocument, predicate: str) -> list[SourceClaim]:
    return [claim for claim in doc.claims if claim.predicate == predicate]


ELGAR = row(
    1,
    "Elgar",
    "[Sir] Edward (William)",
    birthplace="(Upper) Broadheath, W.Worcs., nr Worcester",
    born="1857-06-02",
    comments="also violinist & conductor",
    died_in="Worcester",
    died="1934-02-23",
)


def test_a_row_becomes_a_composer_with_dates_places_and_names() -> None:
    elgar = _scrape({"E": [ELGAR]})["Edward Elgar"]
    assert elgar.id == "1"
    assert elgar.kind == "person"
    assert elgar.source_name == "harant"
    assert elgar.url == "https://www.harant.co.uk/composers/display.php?letter=E"
    assert elgar.claims == (
        SourceClaim("has_profession", "profession", "composer"),
        SourceClaim("born_on", value="1857-06-02"),
        SourceClaim("died_on", value="1934-02-23"),
        SourceClaim("born_in", "place", "Broadheath"),
        SourceClaim("died_in", "place", "Worcester"),
        SourceClaim("also_known_as", value="Edward William Elgar"),
        SourceClaim("performs_as", value="violinist"),
        SourceClaim("has_profession", "profession", "conductor"),
    )
    assert elgar.raw["forenames"] == "[Sir] Edward (William)"
    assert elgar.raw["birthplace"] == "(Upper) Broadheath, W.Worcs., nr Worcester"
    assert elgar.raw["last_name"] == "Elgar"


def test_hedged_dates_and_places_claim_nothing_but_stay_in_raw() -> None:
    doc = _scrape(
        {"A": [row(272, "Ainsworth", "Robert", birthplace="?", born="c.1900/01", died="after 1947")]}
    )["Robert Ainsworth"]
    assert not _claims(doc, "born_on")
    assert not _claims(doc, "died_on")
    assert not _claims(doc, "born_in")
    assert doc.raw["birth_date"] == "c.1900/01"


def test_namesakes_and_rows_without_a_forename_are_not_yielded() -> None:
    docs = _scrape(
        {
            "A": [
                row(271, "Ainsworth", "Alyn", born="1924-08-24"),
                row(272, "Ainsworth", "Robert", born="c.1900/01"),
                row(34369, "Ainsworth", "Robert (Reay)", born="c.1829"),
                row(5, "Anon", "?"),
            ],
            "S": [row(9, "Strauss", "Johann [i]"), row(10, "Strauss", "Johann [ii]")],
        }
    )
    assert sorted(docs) == ["Alyn Ainsworth", "Johann Strauss I", "Johann Strauss II"]


def test_max_pages_caps_the_letters() -> None:
    docs = _scrape({"A": [row(271, "Ainsworth", "Alyn")], "B": [row(2, "Bax", "Arnold")]}, max_pages=1)
    assert sorted(docs) == ["Alyn Ainsworth"]


def test_a_site_with_no_composers_fails_the_run() -> None:
    with pytest.raises(RuntimeError, match="no row held a composer"):
        _scrape({})


@pytest.mark.parametrize(
    ("comment", "expected"),
    [
        ("also organist", [SourceClaim("performs_as", value="organist")]),
        ("mainly conductor", [SourceClaim("has_profession", "profession", "conductor")]),
        ("still living 2024", []),
        ("died aged 79", []),
        ("", []),
    ],
)
def test_a_note_names_what_else_the_composer_was(comment: str, expected: list[SourceClaim]) -> None:
    assert comment_claims(comment) == expected


def test_the_source_is_registered_and_yearly() -> None:
    adapter = REGISTRY["harant"]
    assert isinstance(adapter, HarantAdapter)
    assert adapter.cadence is RefreshCadence.YEARLY
    assert adapter.base_url == "https://www.harant.co.uk"
