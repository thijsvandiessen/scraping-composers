"""Tests for the documents the Carnegie Hall adapter yields, over a fake release."""

from __future__ import annotations

import logging

import pytest
from carnegiehall_release import RELEASE, host
from composer_http.testing import mock_session
from composer_schema import EntityDocument, RefreshCadence, WorkMentionDocument
from composer_scrapers import REGISTRY
from composer_scrapers.carnegiehall import CarnegieHallAdapter


def _scrape(max_pages: int | None = None) -> list[EntityDocument | WorkMentionDocument]:
    with mock_session(host(), follow_redirects=True) as session:
        return list(CarnegieHallAdapter().scrape(session, max_pages))


def test_mentions_come_first_then_the_people_on_them() -> None:
    docs = _scrape()
    assert [doc.id for doc in docs] == [
        "events/1294/work_01",
        "events/8195/work_01",
        "events/8195/work_02",
        "names/1006444",
        "names/52002",
    ]
    assert [type(doc) for doc in docs] == [WorkMentionDocument] * 3 + [EntityDocument] * 2
    assert {doc.source_name for doc in docs} == {"carnegiehall"}
    assert docs[0].url == "http://data.carnegiehall.org/events/1294"


def test_max_pages_is_ignored_because_the_files_need_each_other() -> None:
    assert len(_scrape(max_pages=1)) == len(_scrape())


def test_the_log_says_what_was_left_out(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="composer_scrapers.carnegiehall"):
        _scrape()
    assert "2 of 3 events kept" in caplog.text
    assert "1 events left out: not a classical concert" in caplog.text


def test_a_release_without_one_concert_fails_the_run() -> None:
    release = {**RELEASE, "event": [RELEASE["event"][2]]}
    with (
        mock_session(host(release), follow_redirects=True) as session,
        pytest.raises(RuntimeError, match="no event reads as a concert"),
    ):
        list(CarnegieHallAdapter().scrape(session))


def test_registration() -> None:
    adapter = REGISTRY["carnegiehall"]
    assert isinstance(adapter, CarnegieHallAdapter)
    assert adapter.cadence is RefreshCadence.YEARLY
    assert adapter.follow_redirects
