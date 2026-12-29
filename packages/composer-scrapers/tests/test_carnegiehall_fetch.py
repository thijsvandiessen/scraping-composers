"""Tests for downloading Carnegie Hall's release files."""

from __future__ import annotations

import httpx
import pytest
from carnegiehall_release import RELEASE, host
from composer_http.testing import mock_session
from composer_scrapers.carnegiehall import CarnegieHallAdapter
from composer_scrapers.carnegiehall.fetch import FILES, fetch_nodes, file_url


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("composer_http.time.sleep", lambda _: None)


def test_the_file_url() -> None:
    assert file_url("event") == (
        "https://github.com/CarnegieHall/linked-data/releases/download/latest-data/event.jsonld.gz"
    )


def test_a_file_is_followed_to_storage_and_unzipped() -> None:
    with mock_session(host(), follow_redirects=True) as session:
        assert fetch_nodes(session, "genre") == RELEASE["genre"]


def test_a_run_asks_for_each_file_once() -> None:
    asked: list[str] = []
    with mock_session(host(asked=asked), follow_redirects=True) as session:
        list(CarnegieHallAdapter().scrape(session))
    assert sorted(asked) == sorted(file_url(name) for name in FILES)


def test_an_empty_file_fails_the_run() -> None:
    with (
        mock_session(host({**RELEASE, "work": []}), follow_redirects=True) as session,
        pytest.raises(RuntimeError, match="work.jsonld.gz holds no records"),
    ):
        fetch_nodes(session, "work")


def test_a_missing_file_fails_the_run() -> None:
    with mock_session(lambda _: httpx.Response(404)) as session, pytest.raises(httpx.HTTPStatusError):
        fetch_nodes(session, "work")
