"""Tests for the Wikidata teachers adapter: who taught the composers and
conductors, or was taught by them, and is neither."""

import re
import urllib.parse
from typing import Any

import httpx
import pytest
from composer_http.testing import mock_session
from composer_schema import EntityDocument
from composer_scrapers import REGISTRY
from composer_scrapers.testing import TEST_OPTIONS
from composer_scrapers.wikidata import WikidataTeachersAdapter, teachers
from composer_scrapers.wikidata.query import ID_QUERY
from composer_scrapers.wikidata.teachers import TEACHER_ID_QUERY

ENTITY = "http://www.wikidata.org/entity/"
PROP = "http://www.wikidata.org/prop/direct/"
COMPOSER, CONDUCTOR = "Q36834", "Q158852"


def uri(value: str) -> dict[str, str]:
    return {"type": "uri", "value": value}


def item(qid: str) -> dict[str, str]:
    return uri(f"{ENTITY}{qid}")


def lit(value: str) -> dict[str, str]:
    return {"type": "literal", "value": value, "xml:lang": "en"}


class Wikidata:
    """Composer Q1 and conductor Q2, and whom each studied with or taught."""

    def __init__(self, related: dict[str, list[str]] | None = None) -> None:
        self.related = related or {COMPOSER: ["Q30", "Q2", "Q4"], CONDUCTOR: ["Q4", "Q1", "Q5"]}
        self.pages: list[list[str]] = []

    def _rows(self, query: str) -> list[dict[str, Any]]:
        for occupation, holder in ((COMPOSER, "Q1"), (CONDUCTOR, "Q2")):
            if query == ID_QUERY.format(occupation=occupation):
                return [{"item": item(holder)}]
            if query == TEACHER_ID_QUERY.format(occupation=occupation):
                return [{"item": item(qid)} for qid in self.related.get(occupation, [])]
        bound = re.findall(r"wd:(Q\d+)", query.split("}")[0])
        if "?birthPrecision" in query:
            self.pages.append(bound)
            return [{"item": item(qid), "itemLabel": lit(f"Person {qid}")} for qid in bound]
        if "?relation" in query and "Q4" in bound:
            return [
                {
                    "item": item("Q4"),
                    "relation": uri(f"{PROP}{prop}"),
                    "other": item(other),
                    "otherLabel": lit(f"Person {other}"),
                }
                for prop, other in (("P802", "Q1"), ("P1066", "Q30"), ("P802", "Q99"), ("P26", "Q98"))
            ]
        return []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        query = urllib.parse.parse_qs(request.read().decode())["query"][0]
        return httpx.Response(200, json={"results": {"bindings": self._rows(query)}})


def _scrape(wikidata: Wikidata, max_pages: int | None = None) -> list[EntityDocument]:
    with mock_session(wikidata) as session:
        return list(WikidataTeachersAdapter(TEST_OPTIONS).scrape(session, max_pages))


def test_the_source_is_registered() -> None:
    assert REGISTRY["wikidata_teachers"].name == "wikidata_teachers"


def test_teachers_and_pupils_are_fetched_without_the_composers_and_conductors() -> None:
    wikidata = Wikidata()
    documents = _scrape(wikidata)
    assert [document.id for document in documents] == ["Q4", "Q5", "Q30"]
    assert wikidata.pages == [["Q4", "Q5", "Q30"]]
    assert {document.source_name for document in documents} == {"wikidata_teachers"}
    assert documents[0].url == "https://www.wikidata.org/wiki/Q4"


def test_nobody_is_claimed_to_be_a_composer() -> None:
    assert not [
        c for document in _scrape(Wikidata()) for c in document.claims if c.predicate == "has_profession"
    ]


def test_a_relation_is_claimed_only_with_someone_the_sources_hold() -> None:
    teacher = _scrape(Wikidata())[0]
    relations = {(c.predicate, c.object_wikidata_id) for c in teacher.claims if c.object_kind == "person"}
    assert relations == {("teacher_of", "Q1"), ("student_of", "Q30")}
    # the raw record keeps them all
    assert {relation["item"] for relation in teacher.raw["relations"]} == {"Q1", "Q30", "Q98", "Q99"}


def test_max_pages_caps_the_detail_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(teachers, "pages", lambda qids: [[qid] for qid in qids])
    assert [document.id for document in _scrape(Wikidata(), max_pages=2)] == ["Q4", "Q5"]


def test_an_occupation_without_teachers_or_pupils_fails_the_run() -> None:
    with pytest.raises(RuntimeError, match="no teacher or pupil of a conductor"):
        _scrape(Wikidata({COMPOSER: ["Q4"]}))
