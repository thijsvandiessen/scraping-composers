"""Tests for downloading the Felix Meritis dump."""

from __future__ import annotations

import httpx
import pytest
from composer_http.testing import mock_session
from composer_scrapers.felixmeritis.fetch import DUMP_URL, TABLES, fetch_tables
from felixmeritis_dump import host


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("composer_http.time.sleep", lambda _: None)


def test_one_request_followed_to_storage_gives_every_table() -> None:
    asked: list[str] = []
    with mock_session(host(asked=asked), follow_redirects=True) as session:
        tables = fetch_tables(session)
    assert asked == [DUMP_URL]
    assert set(tables) == set(TABLES)


def test_a_page_instead_of_the_dump_fails_the_run() -> None:
    with (
        mock_session(host("<html>Log in</html>"), follow_redirects=True) as session,
        pytest.raises(RuntimeError, match="the dump has no rows for concerts"),
    ):
        fetch_tables(session)


def test_a_missing_file_fails_the_run() -> None:
    with mock_session(lambda _: httpx.Response(404)) as session, pytest.raises(httpx.HTTPStatusError):
        fetch_tables(session)
