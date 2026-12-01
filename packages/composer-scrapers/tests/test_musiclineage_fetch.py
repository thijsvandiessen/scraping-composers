"""Tests for the Music Lineage API layer: the one-page musician list and the mentorship pages."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from composer_http import PageCache
from composer_http.testing import mock_session
from composer_scrapers.musiclineage.fetch import fetch_musicians, iter_mentorships


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("composer_http.time.sleep", lambda _: None)


def _page(rows: list[dict[str, Any]], page: int, last: int, total: int) -> dict[str, Any]:
    return {"data": rows, "current_page": page, "last_page": last, "per_page": 100, "total": total}


def _mentorships(total: int, short: int = 0) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        last = -(-total // 100)
        rows = [
            {"id": i} for i in range((page - 1) * 100, min(page * 100, total) - (short if page == 1 else 0))
        ]
        return httpx.Response(200, json=_page(rows, page, last, total))

    return httpx.MockTransport(handler)


def test_the_musicians_come_in_one_page() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/musicians"
        assert request.url.params["per_page"] == "10000"
        return httpx.Response(200, json=_page([{"id": 1}, {"id": 2}, "junk"], 1, 1, 2))  # pyright: ignore[reportArgumentType]

    with mock_session(handler) as session:
        assert fetch_musicians(session) == [{"id": 1}, {"id": 2}]


def test_a_musician_list_split_over_pages_fails_the_run() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_page([{"id": 1}], 1, 2, 2))

    with mock_session(handler) as session, pytest.raises(RuntimeError, match="1 of 2"):
        fetch_musicians(session)


def test_an_answer_without_data_fails() -> None:
    with mock_session(lambda _: httpx.Response(200, json={"total": 0})) as session:
        with pytest.raises(ValueError, match="no data list"):
            fetch_musicians(session)


def test_the_mentorships_are_walked_to_the_last_page() -> None:
    transport = _mentorships(250)
    with mock_session(transport.handle_request) as session:  # pyright: ignore[reportArgumentType]
        assert [row["id"] for row in iter_mentorships(session)] == list(range(250))


def test_max_pages_caps_the_walk_without_the_coverage_check() -> None:
    transport = _mentorships(250)
    with mock_session(transport.handle_request) as session:  # pyright: ignore[reportArgumentType]
        assert len(list(iter_mentorships(session, max_pages=1))) == 100


def test_a_short_walk_fails_the_run() -> None:
    transport = _mentorships(250, short=50)
    with mock_session(transport.handle_request) as session:  # pyright: ignore[reportArgumentType]
        with pytest.raises(RuntimeError, match="200 of 250"):
            list(iter_mentorships(session))


def test_answers_are_mirrored(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json=_page([{"id": 1}], 1, 1, 1))

    with mock_session(handler, cache=PageCache(tmp_path / "pages.db")) as session:
        for _ in range(2):
            fetch_musicians(session)
            list(iter_mentorships(session))
    assert len(calls) == 2
