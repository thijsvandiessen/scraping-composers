"""Tests for the documents the Stockholm adapter yields, over a small Access file."""

from __future__ import annotations

import logging

import pytest
from access_file import Column, Table, access_file
from composer_http.testing import mock_session
from composer_schema import EntityDocument, RefreshCadence, WorkMentionDocument
from composer_scrapers import REGISTRY
from composer_scrapers.stockholm import StockholmAdapter
from stockholm_tables import TABLES, host


def _scrape(max_pages: int | None = None) -> list[EntityDocument | WorkMentionDocument]:
    with mock_session(host(), follow_redirects=True) as session:
        return list(StockholmAdapter().scrape(session, max_pages))


def test_mentions_come_first_then_the_people_on_them() -> None:
    docs = _scrape()
    assert [type(doc) for doc in docs] == [WorkMentionDocument] * 3 + [EntityDocument] * 6
    assert {doc.source_name for doc in docs} == {"stockholm"}


def test_max_pages_is_ignored_because_there_is_one_file() -> None:
    assert len(_scrape(max_pages=1)) == len(_scrape())


def test_the_log_says_what_was_left_out(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="composer_scrapers.stockholm"):
        _scrape()
    assert "3 work mentions" in caplog.text
    assert "4 performances left out: no composer identified" in caplog.text


def test_a_database_without_works_at_concerts_fails_the_run() -> None:
    empty = access_file(
        {name: Table([Column(c, "long") for c in columns], []) for name, (columns, _) in TABLES.items()}
    )
    with (
        mock_session(host(empty), follow_redirects=True) as session,
        pytest.raises(RuntimeError, match="holds no work at a concert"),
    ):
        list(StockholmAdapter().scrape(session))


def test_registration() -> None:
    adapter = REGISTRY["stockholm"]
    assert isinstance(adapter, StockholmAdapter)
    assert adapter.cadence is RefreshCadence.STATIC
    assert adapter.follow_redirects
