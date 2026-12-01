"""Tests for reading Music Lineage API rows: musicians, mentorships, places, links."""

from __future__ import annotations

from typing import Any

import pytest
from composer_scrapers.musiclineage.catalog import (
    Mentorship,
    parse_mentorship,
    parse_musician,
    place_name,
    wikipedia_article,
)

COPLAND: dict[str, Any] = {
    "id": 2345,
    "slug": "aaron-copland",
    "name": "Aaron Copland",
    "description": "<p>Prose that is not kept.</p>",
    "birth_date": "1900",
    "death_date": "1990",
    "birth_place": "Brooklyn, New York City",
    "death_place": "North Tarrytown, New York",
    "source_links": [
        "https://ru.wikipedia.org/wiki/%D0%9A%D0%BE%D0%BF%D0%BB%D0%B5%D0%BD%D0%B4%2C_%D0%90%D0%B0%D1%80%D0%BE%D0%BD",
        "https://www.belcanto.ru/copland.html",
    ],
    "country_items": [{"code": "US", "name": "United States"}],
    "school_items": [],
    "organization_items": [
        {
            "key": "american_conservatory_at_fontainebleau",
            "slug": "fontainebleau-schools",
            "name": "Fontainebleau Schools",
            "relationship_types": ["studied"],
        }
    ],
    "style_items": [{"key": "neoclassicism", "name": "Neoclassicism"}],
    "role_items": [{"key": "composer", "name": "Composer"}, {"key": "pianist", "name": "Pianist"}],
    "importance": 2,
}


def test_a_musician_row_reads_its_facts() -> None:
    musician = parse_musician(COPLAND)
    assert musician is not None
    assert (musician.id, musician.slug, musician.name) == (2345, "aaron-copland", "Aaron Copland")
    assert (musician.birth_year, musician.death_year) == ("1900", "1990")
    assert musician.countries == ("United States",)
    assert musician.roles == (("composer", "Composer"), ("pianist", "Pianist"))
    assert musician.styles == ("Neoclassicism",)
    assert musician.organizations == (("Fontainebleau Schools", ("studied",)),)
    assert musician.importance == 2
    assert musician.wikipedia == (("ru", "Копленд, Аарон"),)


def test_a_row_without_dates_or_lists_still_reads() -> None:
    row = {"id": 1, "slug": "x", "name": " Some  One ", "birth_date": None, "death_date": "c. 1900"}
    musician = parse_musician(row)
    assert musician is not None
    assert musician.name == "Some One"
    assert (musician.birth_year, musician.death_year) == (None, None)
    assert musician.roles == () and musician.countries == () and musician.wikipedia == ()


@pytest.mark.parametrize(
    "row", [{"slug": "x", "name": "X"}, {"id": 1, "slug": "x", "name": ""}, {"id": 1, "name": "X"}]
)
def test_a_row_without_an_id_or_name_is_skipped(row: dict[str, Any]) -> None:
    assert parse_musician(row) is None


def test_a_mentorship_reads_both_ends_and_its_kind() -> None:
    row = {
        "id": 4208,
        "from_musician": {"id": 497, "slug": "theodor-leschetizky"},
        "to_musician": {"id": 959, "slug": "henryk-bobinski"},
        "description": "<p>Henryk Bobiński studied with Theodor Leschetizky in Vienna.</p>",
        "is_directional": True,
        "attributes": [{"id": 1, "key": "studied_under", "label": "Teacher of"}],
    }
    link = parse_mentorship(row)
    assert link == Mentorship(4208, 497, 959, ("studied_under",), True)
    assert link is not None and link.is_teaching


def test_an_undirected_or_other_link_is_not_teaching() -> None:
    related = Mentorship(1, 2, 3, ("related_to",), False)
    undirected = Mentorship(1, 2, 3, ("studied_under",), False)
    assert not related.is_teaching and not undirected.is_teaching


def test_a_mentorship_missing_an_end_is_skipped() -> None:
    assert parse_mentorship({"id": 1, "from_musician": {"id": 2}, "to_musician": None}) is None


@pytest.mark.parametrize(
    ("place", "expected"),
    [
        ("Brooklyn, New York City", "Brooklyn"),
        ("Moscow", "Moscow"),
        ("?", None),
        ("?Vienna", None),
        ("м", None),
        (None, None),
    ],
)
def test_place_names(place: str | None, expected: str | None) -> None:
    assert place_name(place) == expected


@pytest.mark.parametrize(
    ("link", "expected"),
    [
        ("https://en.wikipedia.org/wiki/Aaron_Copland", ("en", "Aaron Copland")),
        ("https://uk.m.wikipedia.org/wiki/%D0%9A%D0%B8%D1%97%D0%B2", ("uk", "Київ")),
        ("https://www.belcanto.ru/copland.html", None),
        ("https://en.wikipedia.org/w/index.php?title=X", None),
    ],
)
def test_wikipedia_articles(link: str, expected: tuple[str, str] | None) -> None:
    assert wikipedia_article(link) == expected
