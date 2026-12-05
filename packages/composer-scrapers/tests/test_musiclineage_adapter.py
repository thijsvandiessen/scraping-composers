"""Tests for the documents the musiclineage adapter yields, over a fake API."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from typing import Any

import httpx
import pytest
from composer_http.testing import mock_session
from composer_schema import EntityDocument, SourceClaim
from composer_scrapers import REGISTRY
from composer_scrapers.classicapedia.resolve import WikidataItem
from composer_scrapers.musiclineage import MusicLineageAdapter, pin_musicians, role_claims
from composer_scrapers.musiclineage.catalog import Musician


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("composer_http.time.sleep", lambda _: None)


def _musician(
    mid: int, name: str, born: str | None = None, died: str | None = None, **extra: Any
) -> dict[str, Any]:
    return {
        "id": mid,
        "slug": name.lower().replace(" ", "-"),
        "name": name,
        "birth_date": born,
        "death_date": died,
    } | extra


def _link(
    lid: int, teacher: int, pupil: int, kind: str = "studied_under", directional: bool = True
) -> dict[str, Any]:
    return {
        "id": lid,
        "from_musician": {"id": teacher},
        "to_musician": {"id": pupil},
        "is_directional": directional,
        "attributes": [{"key": kind}],
    }


def _human(qid: str, label: str | None, born: int, died: int) -> WikidataItem:
    return WikidataItem(qid, label, frozenset({"Q5"}), frozenset({born}), frozenset({died}))


MUSICIANS = [
    _musician(
        1,
        "Heinrich Neuhaus",
        "1888",
        "1964",
        birth_place="Elisavetgrad, Kherson Governorate",
        death_place="Moscow",
        country_items=[{"name": "Russia"}, {"name": "Ukraine"}],
        role_items=[{"key": "pianist", "name": "Pianist"}, {"key": "critic", "name": "Critic"}],
        source_links=["https://ru.wikipedia.org/wiki/Нейгауз,_Генрих_Густавович"],
    ),
    _musician(
        2,
        "Sviatoslav Richter",
        "1915",
        "1997",
        birth_place="?",
        role_items=[{"key": "pianist", "name": "Pianist"}, {"key": "conductor", "name": "Conductor"}],
        source_links=["https://en.wikipedia.org/wiki/Sviatoslav_Richter"],
    ),
    # Two Josef Suks: the one Wikidata confirms keeps a name, the other does not.
    _musician(
        3, "Josef Suk", "1874", "1935", source_links=["https://en.wikipedia.org/wiki/Josef_Suk_(composer)"]
    ),
    _musician(4, "Josef Suk", "1929", "2011"),
    _musician(5, "Emil Gilels", "1916", "1985"),
]
MENTORSHIPS = [
    _link(10, 1, 2),
    _link(11, 1, 2),
    _link(12, 1, 5),
    _link(13, 3, 5),
    _link(14, 4, 5),
    _link(15, 2, 5, kind="related_to", directional=False),
    _link(16, 99, 5),
]
QIDS = {
    ("ru", "Нейгауз, Генрих Густавович"): "Q300",
    ("en", "Sviatoslav Richter"): "Q200",
    ("en", "Josef Suk (composer)"): "Q100",
}
ITEMS = {
    "Q300": _human("Q300", "Heinrich Neuhaus", 1888, 1964),
    "Q200": _human("Q200", "Sviatoslav Teofilovich Richter", 1915, 1997),
    "Q100": _human("Q100", "Josef Suk", 1874, 1935),
}


def _api(musicians: list[dict[str, Any]], mentorships: list[dict[str, Any]]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        rows = musicians if request.url.path == "/api/musicians" else mentorships
        return httpx.Response(200, json={"data": rows, "last_page": 1, "total": len(rows)})

    return httpx.MockTransport(handler)


def _scrape(
    monkeypatch: pytest.MonkeyPatch,
    musicians: list[dict[str, Any]] = MUSICIANS,
    mentorships: list[dict[str, Any]] = MENTORSHIPS,
) -> dict[str, EntityDocument]:
    module = "composer_scrapers.musiclineage"
    monkeypatch.setattr(
        f"{module}.wikipedia_qids", lambda session, articles: {a: QIDS[a] for a in articles if a in QIDS}
    )
    monkeypatch.setattr(
        f"{module}.wikidata_items", lambda session, qids: {q: ITEMS[q] for q in qids if q in ITEMS}
    )
    transport = _api(musicians, mentorships)
    with mock_session(transport.handle_request) as session:  # pyright: ignore[reportArgumentType]
        return {doc.id: doc for doc in MusicLineageAdapter().scrape(session)}


def _claims(doc: EntityDocument, predicate: str) -> list[SourceClaim]:
    return [claim for claim in doc.claims if claim.predicate == predicate]


def test_a_pinned_musician_takes_wikidatas_label_and_url(monkeypatch: pytest.MonkeyPatch) -> None:
    richter = _scrape(monkeypatch)["2"]
    assert richter.url == "https://www.wikidata.org/wiki/Q200"
    assert richter.name == "Sviatoslav Teofilovich Richter"
    assert _claims(richter, "also_known_as") == [SourceClaim("also_known_as", value="Sviatoslav Richter")]
    assert richter.raw["site_name"] == "Sviatoslav Richter"
    assert richter.raw["page_url"] == "https://musiclineage.com/en/musician/sviatoslav-richter"


def test_a_pupil_names_each_teacher_once_with_their_qid(monkeypatch: pytest.MonkeyPatch) -> None:
    docs = _scrape(monkeypatch)
    assert _claims(docs["2"], "student_of") == [
        SourceClaim("student_of", "person", "Heinrich Neuhaus", object_wikidata_id="Q300")
    ]
    # Gilels: Neuhaus and the confirmed Suk; the unpinned namesake and an unknown ID are dropped.
    assert [(c.object_label, c.object_wikidata_id) for c in _claims(docs["5"], "student_of")] == [
        ("Heinrich Neuhaus", "Q300"),
        ("Josef Suk", "Q100"),
    ]
    assert docs["5"].raw["related_to"] == ["sviatoslav-richter"]
    assert docs["2"].raw["related_to"] == ["emil-gilels"]


def test_facts_become_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    docs = _scrape(monkeypatch)
    neuhaus, richter = docs["1"], docs["2"]
    assert [c.value for c in _claims(neuhaus, "born_on")] == ["1888"]
    assert [c.value for c in _claims(neuhaus, "died_on")] == ["1964"]
    assert [c.object_label for c in _claims(neuhaus, "born_in")] == ["Elisavetgrad"]
    assert [c.object_label for c in _claims(neuhaus, "died_in")] == ["Moscow"]
    assert [c.object_label for c in _claims(neuhaus, "citizen_of")] == ["Russia", "Ukraine"]
    assert [c.value for c in _claims(neuhaus, "performs_as")] == ["Pianist"]
    assert _claims(neuhaus, "has_profession") == []
    assert neuhaus.raw["roles"] == ["pianist", "critic"]
    assert _claims(richter, "born_in") == []
    assert [c.object_label for c in _claims(richter, "has_profession")] == ["conductor"]


def test_an_unpinned_namesake_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    docs = _scrape(monkeypatch)
    assert set(docs) == {"1", "2", "3", "5"}
    assert docs["3"].url == "https://www.wikidata.org/wiki/Q100"


def test_an_empty_catalogue_fails_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="no musicians"):
        _scrape(monkeypatch, musicians=[], mentorships=[])


def _bare(mid: int, links: Iterable[str], born: str = "1900", died: str = "1950") -> Musician:
    musician = Musician(
        mid, f"m{mid}", f"M {mid}", born, died, None, None, (), (), (), (), (), None, tuple(links)
    )
    return musician


def test_pinning_refuses_disagreeing_links_wrong_years_and_shared_items() -> None:
    by_article = {
        ("en", "A"): _human("Q1", "A", 1900, 1950),
        ("en", "B"): _human("Q2", "B", 1900, 1950),
        ("en", "Old"): _human("Q3", "Old", 1700, 1750),
        ("en", "Twin"): _human("Q4", "Twin", 1900, 1950),
    }
    link = "https://en.wikipedia.org/wiki/{}".format
    tally: Counter[str] = Counter()
    pinned = pin_musicians(
        [
            _bare(1, [link("A")]),
            _bare(2, [link("A"), link("B")]),
            _bare(3, [link("Old")]),
            _bare(4, [link("Twin")]),
            _bare(5, [link("Twin")]),
            _bare(6, []),
        ],
        by_article,
        tally,
    )
    assert {mid: item.qid for mid, item in pinned.items()} == {1: "Q1"}
    assert tally["QIDs refused (links disagree)"] == 1
    assert tally["QIDs rejected (not this person)"] == 1
    assert tally["QIDs refused (two musicians)"] == 2


def test_roles() -> None:
    claims = role_claims(
        [
            ("film_composer", "Film composer"),
            ("composer", "Composer"),
            ("double_bassist", "Double bassist"),
            ("critic", "Critic"),
        ]
    )
    assert [(c.predicate, c.object_label or c.value) for c in claims] == [
        ("has_profession", "composer"),
        ("performs_as", "Double bassist"),
    ]


def test_it_is_registered() -> None:
    assert isinstance(REGISTRY["musiclineage"], MusicLineageAdapter)
