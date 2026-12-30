"""The paging the three Wikidata work sources share: id list, then checked batches."""

import urllib.parse
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import httpx
import pytest
from composer_http.testing import mock_session
from composer_scrapers import REGISTRY
from composer_scrapers.testing import TEST_OPTIONS
from composer_scrapers.wikidata.adapter import WikidataSource
from composer_scrapers.wikidata.catalogue import CATALOGUED_WORKS
from composer_scrapers.wikidata.instrumentation import INSTRUMENTATION_WORKS
from composer_scrapers.wikidata.query import SPARQL_URL, WorkSet, run_query, work_pages
from composer_scrapers.wikidata.works import PREMIERED_WORKS

EVERY_SOURCE = pytest.mark.parametrize(
    "works", [PREMIERED_WORKS, CATALOGUED_WORKS, INSTRUMENTATION_WORKS], ids=lambda works: works.source
)


def _answering(rows: Callable[[str], list[str]]) -> Callable[[httpx.Request], httpx.Response]:
    """A WDQS that answers each query with the items ``rows`` gives for it."""

    def handler(request: httpx.Request) -> httpx.Response:
        query = urllib.parse.parse_qs(request.read().decode())["query"][0]
        bindings: list[dict[str, Any]] = [
            {"item": {"type": "uri", "value": f"http://www.wikidata.org/entity/{qid}"}} for qid in rows(query)
        ]
        return httpx.Response(200, json={"results": {"bindings": bindings}})

    return handler


@EVERY_SOURCE
def test_a_batch_binds_the_ids_in_numeric_order_and_requires_every_work(works: WorkSet) -> None:
    asked: list[str] = []

    def rows(query: str) -> list[str]:
        asked.append(query)
        return ["Q100", "Q20", "Q3", "Q20"] if query == works.id_query else ["Q3", "Q100"]

    with mock_session(_answering(rows)) as session:
        with pytest.raises(RuntimeError, match="2 of 3 requested works"):
            list(work_pages(session, works))
    assert "VALUES ?item { wd:Q3 wd:Q20 wd:Q100 }" in asked[1]


@EVERY_SOURCE
def test_no_works_at_all_fails_the_run(works: WorkSet) -> None:
    with mock_session(_answering(lambda _query: [])) as session:
        with pytest.raises(RuntimeError, match=f"no {works.what}"):
            list(work_pages(session, works))


def test_every_wikidata_source_queries_the_configured_endpoint() -> None:
    sources = [adapter for name, adapter in REGISTRY.items() if name.startswith("wikidata")]
    assert len(sources) >= 8
    options = replace(TEST_OPTIONS, wikidata_sparql_url="https://query-next.example/sparql")
    for source in sources:
        assert isinstance(source, WikidataSource)
        with source.with_options(options).open_session() as session:
            assert session.api_url == "https://query-next.example/sparql"


def test_a_query_goes_to_the_sessions_endpoint_or_else_the_default() -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(200, json={"results": {"bindings": []}})

    with mock_session(handler) as session:
        run_query(session, "SELECT", "default")
        session.api_url = "https://query-next.example/sparql"
        run_query(session, "SELECT", "configured")
    assert asked == [SPARQL_URL, "https://query-next.example/sparql"]
