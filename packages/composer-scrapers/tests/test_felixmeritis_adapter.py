"""Tests for the documents the Felix Meritis adapter yields, over a small dump."""

from __future__ import annotations

import logging

import pytest
from composer_http.testing import mock_session
from composer_schema import EntityDocument, RefreshCadence, WorkMentionDocument
from composer_scrapers import REGISTRY
from composer_scrapers.felixmeritis import FelixMeritisAdapter
from felixmeritis_dump import host


def _scrape(max_pages: int | None = None) -> list[EntityDocument | WorkMentionDocument]:
    with mock_session(host(), follow_redirects=True) as session:
        return list(FelixMeritisAdapter().scrape(session, max_pages))


def test_mentions_come_first_then_the_people_on_them() -> None:
    docs = _scrape()
    assert [type(doc) for doc in docs] == [WorkMentionDocument] * 3 + [EntityDocument] * 5
    assert {doc.source_name for doc in docs} == {"felixmeritis"}
    assert docs[0].url == "https://vondel.humanities.uva.nl/felix/concerts/659"


def test_max_pages_is_ignored_because_there_is_one_file() -> None:
    assert len(_scrape(max_pages=1)) == len(_scrape())


def test_the_log_says_what_was_left_out(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="composer_scrapers.felixmeritis"):
        _scrape()
    assert "3 work mentions" in caplog.text
    assert "2 items left out: no composer identified" in caplog.text


def test_registration() -> None:
    adapter = REGISTRY["felixmeritis"]
    assert isinstance(adapter, FelixMeritisAdapter)
    assert adapter.cadence is RefreshCadence.STATIC
    assert adapter.follow_redirects
