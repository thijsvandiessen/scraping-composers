"""Tests for downloading the Stockholm database."""

from __future__ import annotations

import httpx
import pytest
from composer_http.testing import mock_session
from composer_scrapers.stockholm.fetch import FILE_URL, fetch_database
from stockholm_tables import TABLES, host, read


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("composer_http.time.sleep", lambda _: None)


def test_one_request_followed_to_storage_gives_every_table() -> None:
    asked: list[str] = []
    with mock_session(host(asked=asked), follow_redirects=True) as session:
        database = fetch_database(session)
    assert asked == [FILE_URL]
    for name in TABLES:
        assert database.table(name) == read(name)


def test_a_page_instead_of_the_file_fails_the_run() -> None:
    with (
        mock_session(host(b"<html>Moved</html>"), follow_redirects=True) as session,
        pytest.raises(ValueError, match="not an Access"),
    ):
        fetch_database(session)


def test_a_missing_file_fails_the_run() -> None:
    with mock_session(lambda _: httpx.Response(404)) as session, pytest.raises(httpx.HTTPStatusError):
        fetch_database(session)
