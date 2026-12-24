"""Tests for the Wikidata performers adapter: the musicians who carry a name a
concert or recording source credits, with what they play or sing."""

import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from composer_config import settings
from composer_http import PageCache
from composer_http.testing import mock_session
from composer_schema import EntityDocument, SourceClaim
from composer_schema.instruments import canonical_instrument
from composer_scrapers import REGISTRY
from composer_scrapers.wikidata import WikidataPerformersAdapter
from composer_scrapers.wikidata.performers import (
    MUSICIAN_QUERY,
    NAME_BATCH,
    NAME_LANGUAGES,
    NAME_QUERY,
    PLAYS,
    Playing,
    _name_values,
    _without_vague_dates,
    fetch_playing,
    read_names,
)

ENTITY = "http://www.wikidata.org/entity/"
PIANIST, SINGER, COMPOSER, CONDUCTOR, MUSICIAN = "Q486748", "Q177220", "Q36834", "Q158852", "Q639669"
FOOTBALLER = "Q937857"


def uri(qid: str) -> dict[str, str]:
    return {"type": "uri", "value": f"{ENTITY}{qid}"}


def lit(value: str) -> dict[str, str]:
    return {"type": "literal", "value": value}


#: What the fake Wikidata knows: name, occupations, instruments, voices, birth.
PEOPLE: dict[str, dict[str, Any]] = {
    "Q1": {"name": "Ann Lee", "occupations": [PIANIST, MUSICIAN], "instruments": ["harpsichord"]},
    "Q2": {"name": "Ann Lee", "occupations": [FOOTBALLER]},
    "Q3": {"name": "Ann Lee", "occupations": [SINGER], "voices": ["coloratura soprano"]},
    "Q4": {"name": "Bo Ek", "occupations": [COMPOSER, CONDUCTOR]},
}


class Wikidata:
    """Answers every query the adapter asks from :data:`PEOPLE`, keeping the queries."""

    def __init__(self, people: dict[str, dict[str, Any]] = PEOPLE) -> None:
        self.people = people
        self.queries: list[str] = []

    def _rows(self, query: str) -> list[dict[str, Any]]:
        if query == MUSICIAN_QUERY:
            return [{"item": uri(q)} for q in (PIANIST, SINGER, COMPOSER, CONDUCTOR, MUSICIAN)]
        if "VALUES ?name" in query:
            return [
                {"item": uri(qid), "occupation": uri(occupation)}
                for qid, one in self.people.items()
                if f'"{one["name"]}"@en' in query
                for occupation in one["occupations"]
            ]
        bound = {qid: one for qid, one in self.people.items() if f"wd:{qid} " in query.replace("}", " }")}
        if "?voiceLabel" in query:
            rows: list[dict[str, Any]] = []
            for qid, one in bound.items():
                rows += [{"item": uri(qid), "occupation": uri(o)} for o in one["occupations"]]
                rows += [{"item": uri(qid), "instrumentLabel": lit(i)} for i in one.get("instruments", ())]
                rows += [{"item": uri(qid), "voiceLabel": lit(v)} for v in one.get("voices", ())]
            return rows
        if "?birthPrecision" in query:
            return [{"item": uri(qid), "itemLabel": lit(one["name"])} for qid, one in bound.items()]
        return []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        query = urllib.parse.parse_qs(request.read().decode())["query"][0]
        self.queries.append(query)
        return httpx.Response(200, json={"results": {"bindings": self._rows(query)}})


@pytest.fixture
def names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "names.txt"
    path.write_text("Ann Lee\nBo Ek\nNobody Known\n", encoding="utf-8")
    monkeypatch.setattr(settings, "performer_names_path", str(path))
    return path


def fetch(
    monkeypatch: pytest.MonkeyPatch,
    wikidata: Callable[[httpx.Request], httpx.Response],
    max_pages: int | None = None,
) -> dict[str, EntityDocument]:
    monkeypatch.setattr(WikidataPerformersAdapter, "open_session", lambda self: mock_session(wikidata))
    return {doc.id: doc for doc in WikidataPerformersAdapter().fetch(max_pages=max_pages)}


@pytest.mark.usefixtures("names")
def test_every_musician_of_a_listed_name_is_fetched(monkeypatch: pytest.MonkeyPatch) -> None:
    docs = fetch(monkeypatch, Wikidata())
    assert set(docs) == {"Q1", "Q3", "Q4"}  # both musical Ann Lees, not the footballer
    ann = docs["Q1"]
    assert (ann.name, ann.kind, ann.source_name) == ("Ann Lee", "person", "wikidata_performers")
    assert ann.url == "https://www.wikidata.org/wiki/Q1"  # ingest keys the person on this
    assert ann.claims == (
        SourceClaim("performs_as", value="harpsichord"),
        SourceClaim("performs_as", value="piano"),
    )
    assert ann.raw is not None
    assert ann.raw["performs_as"] == ["harpsichord", "piano"]


@pytest.mark.usefixtures("names")
def test_only_composers_and_conductors_are_claimed_as_one(monkeypatch: pytest.MonkeyPatch) -> None:
    docs = fetch(monkeypatch, Wikidata())
    professions = {
        qid: [claim.object_label for claim in doc.claims if claim.predicate == "has_profession"]
        for qid, doc in docs.items()
    }
    assert professions == {"Q1": [], "Q3": [], "Q4": ["composer", "conductor"]}


@pytest.mark.usefixtures("names")
def test_a_voice_the_instrument_table_does_not_know_is_still_a_voice(monkeypatch: pytest.MonkeyPatch) -> None:
    people = {"Q3": {"name": "Ann Lee", "occupations": [MUSICIAN], "voices": ["coloratura soprano"]}}
    singer = fetch(monkeypatch, Wikidata(people))["Q3"]
    assert [claim.value for claim in singer.claims] == ["coloratura soprano", "voice"]


def test_names_are_looked_up_in_batches_and_max_pages_caps_those(
    names: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names.write_text("Ann Lee\n" + "".join(f"Filler {i}\n" for i in range(NAME_BATCH)) + "Bo Ek\n")
    everyone, capped = Wikidata(), Wikidata()
    assert set(fetch(monkeypatch, everyone)) == {"Q1", "Q3", "Q4"}
    assert sum("VALUES ?name" in query for query in everyone.queries) == 2
    assert set(fetch(monkeypatch, capped, max_pages=1)) == {"Q1", "Q3"}


@pytest.mark.usefixtures("names")
def test_a_repeated_run_reads_the_mirror(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    wikidata = Wikidata()
    cache = PageCache(tmp_path / "pages.db")
    monkeypatch.setattr(
        WikidataPerformersAdapter, "open_session", lambda self: mock_session(wikidata, cache=cache)
    )
    first = [doc.id for doc in WikidataPerformersAdapter().fetch()]
    asked = len(wikidata.queries)
    assert [doc.id for doc in WikidataPerformersAdapter().fetch()] == first
    assert wikidata.queries[asked:] == [MUSICIAN_QUERY]


def test_names_are_read_once_each_and_tidied(tmp_path: Path) -> None:
    path = tmp_path / "names.txt"
    path.write_text("Ann  Lee\n\n Bo Ek \nAnn Lee\n", encoding="utf-8")
    assert read_names(path) == ["Ann Lee", "Bo Ek"]


@pytest.mark.parametrize("text", [None, "\n \n"])
def test_a_missing_or_empty_name_file_says_how_to_write_it(tmp_path: Path, text: str | None) -> None:
    path = tmp_path / "names.txt"
    if text is not None:
        path.write_text(text)
    with pytest.raises(RuntimeError, match="composer-ingest performer-names"):
        read_names(path)


@pytest.mark.usefixtures("names")
def test_a_wikidata_that_answers_nothing_fails_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    def empty(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": {"bindings": []}})

    with pytest.raises(RuntimeError, match="no musician occupations"):
        fetch(monkeypatch, empty)
    with pytest.raises(RuntimeError, match="no musician by any of 3 names"):
        fetch(monkeypatch, Wikidata({}))


def test_a_name_is_asked_for_in_every_language_with_its_quotes_escaped() -> None:
    assert _name_values(['Ann "Lu" Lée']).split("@")[0] == r'"Ann \"Lu\" Lée"'
    assert _name_values(["Ann Lee"]).count("Ann Lee") == len(NAME_LANGUAGES)
    assert "SELECT" in NAME_QUERY
    assert NAME_QUERY.count("SELECT") == 1  # a subquery answers a 500, live


def test_a_date_known_only_to_the_century_is_dropped() -> None:
    row = {
        "item": uri("Q1"),
        "birth": lit("2000-01-01T00:00:00Z"),
        "birthPrecision": lit("7"),
        "death": lit("1990-01-01T00:00:00Z"),
        "deathPrecision": lit("9"),
    }
    (kept,) = _without_vague_dates([row])
    assert "birth" not in kept
    assert kept["death"] == row["death"]


def test_unlabelled_instruments_are_left_out() -> None:
    rows = [{"item": uri("Q1"), "instrumentLabel": lit("Q42")}, {"item": uri("Q1"), "occupation": uri("Q5")}]
    session = mock_session(lambda _: httpx.Response(200, json={"results": {"bindings": rows}}))
    assert fetch_playing(session, ["Q1"]) == {"Q1": Playing(occupations={"Q5"}, performs_as=set())}


def test_every_occupation_reads_as_an_instrument_the_warehouse_knows() -> None:
    assert {value for value in PLAYS.values() if canonical_instrument(value) != value} == set()


def test_the_adapter_is_registered() -> None:
    assert isinstance(REGISTRY["wikidata_performers"], WikidataPerformersAdapter)
