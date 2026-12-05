"""Tests for the pianist-genealogy.com ID walk: where it stops, what it mirrors, when it gives up."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from composer_http import PageCache
from composer_http.testing import mock_session
from composer_scrapers.pianist_genealogy import fetch
from composer_scrapers.pianist_genealogy.fetch import fetch_page, iter_pages, page_url
from pianist_genealogy_pages import page


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("composer_http.time.sleep", lambda _: None)


def _id(request: httpx.Request) -> int:
    return int(request.url.params["ID"])


def test_the_page_url_is_plain_http() -> None:
    assert page_url(255) == "http://pianist-genealogy.com/SelectedPianist.aspx?ID=255"


def test_the_walk_skips_unused_ids_and_stops_after_a_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch, "MAX_GAP", 3)
    held = {1, 2, 4, 6}
    asked: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(_id(request))
        return httpx.Response(200, text=page("Last", "First") if _id(request) in held else page())

    with mock_session(handler) as session:
        assert [pid for pid, _ in iter_pages(session)] == [1, 2, 4, 6]
    assert asked == [1, 2, 3, 4, 5, 6, 7, 8, 9]


def test_max_pages_caps_the_ids_requested() -> None:
    asked: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(_id(request))
        return httpx.Response(200, text=page("Last", "First"))

    with mock_session(handler) as session:
        assert [pid for pid, _ in iter_pages(session, max_pages=2)] == [1, 2]
    assert asked == [1, 2]


def test_a_failed_page_is_skipped_but_a_dead_site_fails_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch, "MAX_GAP", 1)
    monkeypatch.setattr(fetch, "MAX_FAILURES", 2)

    def flaky(request: httpx.Request) -> httpx.Response:
        if _id(request) == 2:
            return httpx.Response(500)
        return httpx.Response(200, text=page("Last", "First") if _id(request) < 4 else page())

    with mock_session(flaky) as session:
        assert [pid for pid, _ in iter_pages(session)] == [1, 3]

    with (
        mock_session(lambda _: httpx.Response(503)) as session,
        pytest.raises(RuntimeError, match="in a row"),
    ):
        list(iter_pages(session))


def test_pages_and_unused_ids_are_mirrored_but_an_error_page_is_not(tmp_path: Path) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(_id(request))
        bodies = {1: page("Last", "First"), 2: page()}
        return httpx.Response(200, text=bodies.get(_id(request), "<html>Server Error</html>"))

    with mock_session(handler, cache=PageCache(tmp_path / "pages.db")) as session:
        for _ in range(2):
            assert fetch_page(session, 1) is not None
            assert fetch_page(session, 2) is not None
            assert fetch_page(session, 3) is None
    assert calls.count(1) == 1
    assert calls.count(2) == 1
    assert calls.count(3) == 2
