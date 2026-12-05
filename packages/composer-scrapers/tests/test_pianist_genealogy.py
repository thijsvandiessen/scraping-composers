"""Tests for reading a pianist-genealogy.com page: fields, dates, names, study years."""

from __future__ import annotations

import pytest
from composer_scrapers.pianist_genealogy.pages import (
    Pianist,
    Position,
    Teacher,
    aliases,
    display_name,
    has_pianist,
    iso_date,
    parse_pianist,
    study_span,
)
from pianist_genealogy_pages import page


def _pianist(last: str, first: str, alternate: str = "") -> Pianist:
    found = parse_pianist(1, page(last, first, alternate=alternate))
    assert found is not None
    return found


def test_a_page_reads_its_three_grids() -> None:
    body = page(
        "Braginsky",
        "Alexander Iosifovich",
        born="29 May 1944",
        nationality="Russian",
        occupation="Piano teacher",
        misc="",
        taught_at=[
            ("University of Minnesota, Minneapolis", "Professor of Piano", ""),
            ("Churchill College, England", "Artist-in-residence", "1981-1986"),
        ],
        teachers=[
            ("Goldenweiser", "Alexander Borisovich", "Moscow Conservatory", "1950"),
            ("Gutman", "Theodore", "Moscow Conservatory", "1961"),
        ],
    )
    pianist = parse_pianist(1, body)
    assert pianist == Pianist(
        id=1,
        last_name="Braginsky",
        first_name="Alexander Iosifovich",
        alternate_name="",
        birth_date="29 May 1944",
        death_date="",
        nationality="Russian",
        occupation="Piano teacher",
        misc="",
        research_completed=True,
        taught_at=(
            Position("University of Minnesota, Minneapolis", "Professor of Piano", ""),
            Position("Churchill College, England", "Artist-in-residence", "1981-1986"),
        ),
        teachers=(
            Teacher("Goldenweiser", "Alexander Borisovich", "Moscow Conservatory", "1950"),
            Teacher("Gutman", "Theodore", "Moscow Conservatory", "1961"),
        ),
    )


def test_a_stub_has_empty_grids_and_says_so() -> None:
    pianist = parse_pianist(2000, page("Huss", "Henry Holden", complete=False))
    assert pianist is not None
    assert not pianist.research_completed
    assert pianist.taught_at == () and pianist.teachers == ()
    assert pianist.birth_date == ""


def test_an_unused_id_holds_nobody() -> None:
    assert not has_pianist(page())
    assert parse_pianist(5800, page()) is None
    assert has_pianist(page("Long", "Marguérite"))


def test_entities_in_the_page_are_unescaped() -> None:
    pianist = parse_pianist(3, page("Ach&#250;carro", "Joaqu&#237;n"))
    assert pianist is not None
    assert pianist.key == ("Achúcarro", "Joaquín")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("24 July 1795", "1795-07-24"),
        ("7 Sept 1920", "1920-09-07"),
        ("2 Mar 1838", "1838-03-02"),
        ("19 April 1892", "1892-04-19"),
        ("July 1795", "1795-07"),
        ("1871", "1871"),
        # Old and New Style, one year: the year stands.
        ("24 Aug/6 Sept 1908", "1908"),
        ("27 Sept, 9 Oct 1863", "1863"),
        # A hedge or two years states nothing.
        ("27 Aug 1918 or 1919", None),
        ("c. 1800", None),
        ("1800?", None),
        ("31 Feb 1900", "1900"),
        ("", None),
    ],
)
def test_dates_keep_the_precision_they_state(value: str, expected: str | None) -> None:
    assert iso_date(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1950", ("1950", "1950")),
        ("1883-6", ("1883", "1886")),
        ("1926-32", ("1926", "1932")),
        ("1923-1927", ("1923", "1927")),
        ("until 1856", (None, "1856")),
        ("graduated 1935", (None, "1935")),
        ("Summer 1914 & 17", (None, None)),
        ("1890-85", (None, None)),
        ("", (None, None)),
    ],
)
def test_study_years(value: str, expected: tuple[str | None, str | None]) -> None:
    assert study_span(value) == expected


@pytest.mark.parametrize(
    ("last", "first", "expected"),
    [
        ("Braginsky", "Alexander Iosifovich", "Alexander Iosifovich Braginsky"),
        ("Abeille", "(Johann Christian) Ludwig", "Ludwig Abeille"),
        ("Abarius", "Gintautas [Gintas]", "Gintautas Abarius"),
        ("Arco", "Annie d'", "Annie d'Arco"),
        ("Méreaux", "Jean-Nicolas Le Froid de", "Jean-Nicolas Le Froid de Méreaux"),
        ("Dimitrov", "xxxx", None),
        ("Abas", "", None),
    ],
)
def test_the_display_name(last: str, first: str, expected: str | None) -> None:
    assert display_name(_pianist(last, first)) == expected


@pytest.mark.parametrize(
    ("last", "first", "alternate", "expected"),
    [
        (
            "Abeille",
            "(Johann Christian) Ludwig",
            "Abeille, (Johann Christian) Ludwig",
            ["Johann Christian Ludwig Abeille"],
        ),
        ("Abarius", "Gintautas [Gintas]", "Abarius, Gintautas [Gintas]", ["Gintas Abarius"]),
        ("Abel", "Johann Leopold", "Abel: (5) Johann Leopold Abel", []),
        ("Achucarro", "Joaquin", "Achúcarro, Joaquín", ["Joaquín Achúcarro"]),
        ("Long", "Marguérite", "Long, Marguerite", ["Marguerite Long"]),
        ("Ziloti", "Alexander Illyitch", "Siloti, Ilyitch", ["Ilyitch Siloti"]),
        ("Elizalde", "Federico", "Elizalde, Federico (jazz and classical)", []),
        ("Cantacuzene-Lipatti", "Madeleine", "Madeleine Lipatti", ["Madeleine Lipatti"]),
        ("Peskó", "György", "Peskó: (2) György Peskó", []),
        # Not a surname then given names: each part stands alone, a lone word dropped.
        (
            "Tailleferre",
            "Germaine",
            "Germaine (Marcelle), Marcelle Taillefesse",
            ["Germaine Marcelle", "Marcelle Taillefesse"],
        ),
    ],
)
def test_aliases(last: str, first: str, alternate: str, expected: list[str]) -> None:
    pianist = _pianist(last, first, alternate)
    label = display_name(pianist)
    assert label is not None
    assert aliases(pianist, label) == expected
