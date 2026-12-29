"""The paging the three Wikidata work sources share: id list, then checked batches."""

import urllib.parse
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from composer_http.testing import mock_session
from composer_scrapers.wikidata.catalogue import CATALOGUED_WORKS
from composer_scrapers.wikidata.instrumentation import INSTRUMENTATION_WORKS
from composer_scrapers.wikidata.query import WorkSet, work_pages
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
