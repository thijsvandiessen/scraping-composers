"""Tests for the documents the pianist_genealogy adapter yields, over a fake site."""

from __future__ import annotations

from collections.abc import Mapping

import httpx
import pytest
from composer_http.testing import mock_session
from composer_schema import EntityDocument, SourceClaim
from composer_scrapers import REGISTRY
from composer_scrapers.pianist_genealogy import PianistGenealogyAdapter, occupation_claims
from pianist_genealogy_pages import page


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("composer_http.time.sleep", lambda _: None)


def _scrape(site: Mapping[int, str], max_pages: int | None = None) -> dict[str, EntityDocument]:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=site.get(int(request.url.params["ID"]), page()))

    with mock_session(handler) as session:
        return {doc.name: doc for doc in PianistGenealogyAdapter().scrape(session, max_pages)}


def _claims(doc: EntityDocument, predicate: str) -> list[SourceClaim]:
    return [claim for claim in doc.claims if claim.predicate == predicate]


LISZT = page(
    "Liszt", "Franz", born="22 Oct 1811", died="31 July 1886", occupation="Pianist, composer and conductor"
)


def test_a_pupil_names_the_teacher_by_the_teachers_own_label() -> None:
    docs = _scrape(
        {
            1: LISZT,
            2: page(
                "von Bülow",
                "Hans",
                born="8 Jan 1830",
                teachers=[("Liszt", "Franz", "Weimar", "1851-3"), ("Liszt", "Franz", "Weimar", "1851-3")],
            ),
        }
    )
    pupil = docs["Hans von Bülow"]
    assert _claims(pupil, "student_of") == [
        SourceClaim("student_of", "person", "Franz Liszt", qualifiers=(("start", "1851"), ("end", "1853")))
    ]
    assert pupil.raw["teachers"][0] == {
        "last_name": "Liszt",
        "first_name": "Franz",
        "location": "Weimar",
        "dates": "1851-3",
        "id": 1,
    }
    assert pupil.id == "2"
    assert pupil.url == "http://pianist-genealogy.com/SelectedPianist.aspx?ID=2"


def test_a_persons_facts_become_claims_and_raw() -> None:
    liszt = _scrape({1: LISZT})["Franz Liszt"]
    assert liszt.kind == "person"
    assert _claims(liszt, "born_on") == [SourceClaim("born_on", value="1811-10-22")]
    assert _claims(liszt, "died_on") == [SourceClaim("died_on", value="1886-07-31")]
    assert _claims(liszt, "performs_as") == [SourceClaim("performs_as", value="Pianist")]
    assert {claim.object_label for claim in _claims(liszt, "has_profession")} == {"composer", "conductor"}
    assert liszt.raw["occupation"] == "Pianist, composer and conductor"
    assert liszt.raw["research_completed"] is True


def test_aliases_are_claimed() -> None:
    docs = _scrape({1: page("Achucarro", "Joaquin", alternate="Ach&#250;carro, Joaqu&#237;n")})
    assert _claims(docs["Joaquin Achucarro"], "also_known_as") == [
        SourceClaim("also_known_as", value="Joaquín Achúcarro")
    ]


def test_a_teacher_with_no_page_or_two_pages_is_not_claimed() -> None:
    docs = _scrape(
        {
            1: page("Smith", "John", born="1900"),
            2: page("Smith", "John", born="1950"),
            3: page("Pupil", "Paul", teachers=[("Smith", "John", "", ""), ("Nobody", "Known", "", "")]),
        }
    )
    assert set(docs) == {"Paul Pupil"}
    pupil = docs["Paul Pupil"]
    assert _claims(pupil, "student_of") == []
    assert [teacher["id"] for teacher in pupil.raw["teachers"]] == [None, None]


def test_pages_whose_names_fold_together_are_dropped_with_their_links() -> None:
    docs = _scrape(
        {
            1: page("Long", "Marguérite"),
            2: page("Long", "Marguerite"),
            3: page("Pupil", "Paul", teachers=[("Long", "Marguérite", "", "")]),
        }
    )
    assert set(docs) == {"Paul Pupil"}
    assert _claims(docs["Paul Pupil"], "student_of") == []


def test_a_page_without_a_first_name_is_skipped() -> None:
    docs = _scrape({1: page("Dimitrov", "xxxx"), 2: page("Abas", ""), 3: LISZT})
    assert set(docs) == {"Franz Liszt"}


def test_max_pages_caps_the_walk() -> None:
    docs = _scrape({1: LISZT, 2: page("von Bülow", "Hans")}, max_pages=1)
    assert set(docs) == {"Franz Liszt"}


def test_a_site_with_nobody_fails_the_run() -> None:
    with pytest.raises(RuntimeError, match="no page held a pianist"):
        _scrape({})


@pytest.mark.parametrize(
    ("occupation", "expected"),
    [
        ("Pianist and teacher", [("performs_as", "Pianist"), ("has_profession", "teacher")]),
        ("Harpsichordist and pianist", [("performs_as", "Harpsichordist"), ("performs_as", "pianist")]),
        ("Piano teacher", [("has_profession", "teacher")]),
        ("Pianist, teacher and writer", [("performs_as", "Pianist"), ("has_profession", "teacher")]),
        ("Composer/Conductor", [("has_profession", "composer"), ("has_profession", "conductor")]),
        ("", []),
    ],
)
def test_occupations(occupation: str, expected: list[tuple[str, str]]) -> None:
    assert [(c.predicate, c.object_label or c.value) for c in occupation_claims(occupation)] == expected


def test_it_is_registered() -> None:
    assert isinstance(REGISTRY["pianist_genealogy"], PianistGenealogyAdapter)
