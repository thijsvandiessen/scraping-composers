"""Tests for fetching World Composers letter pages: the URLs, the encoding, the mirror, failures."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from composer_http import PageCache
from composer_http.testing import mock_session
from composer_scrapers.harant.fetch import fetch_letter, iter_letters, letter_url
from harant_pages import page, row


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("composer_http.time.sleep", lambda _: None)


def _letter(request: httpx.Request) -> str:
    return request.url.params["letter"]


ELGAR = page([row(1, "Elgar", "Edward")])


def test_the_letter_url() -> None:
    assert letter_url("A") == "https://www.harant.co.uk/composers/display.php?letter=A"


def test_a_page_is_read_as_windows_1252_whatever_it_declares() -> None:
    body = page([row(34, "A’Beckett", "Mary Anne"), row(1307, "Ábrányi", "Kornél")])
    with mock_session(lambda _: httpx.Response(200, content=body)) as session:
        text = fetch_letter(session, "A")
    assert "A’Beckett" in text
    assert "Ábrányi" in text


def test_every_letter_is_fetched_in_turn_and_max_pages_caps_them() -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(_letter(request))
        return httpx.Response(200, content=ELGAR)

    with mock_session(handler) as session:
        assert [letter for letter, _ in iter_letters(session)] == list("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
        assert [letter for letter, _ in iter_letters(session, max_pages=2)] == ["A", "B"]
    assert len(asked) == 28


def test_a_truncated_page_fails_the_run_and_is_not_mirrored(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(_letter(request))
        return httpx.Response(200, content=page([row(1, "Elgar", "Edward")], stated=2))

    with mock_session(handler, cache=PageCache(tmp_path / "pages.db")) as session:
        for _ in range(2):
            with pytest.raises(RuntimeError, match="does not hold the rows"):
                fetch_letter(session, "E")
    assert calls == ["E", "E"]


def test_a_complete_page_is_mirrored(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(_letter(request))
        return httpx.Response(200, content=ELGAR)

    with mock_session(handler, cache=PageCache(tmp_path / "pages.db")) as session:
        assert fetch_letter(session, "E") == fetch_letter(session, "E")
    assert calls == ["E"]


def test_a_failed_request_fails_the_run() -> None:
    with (
        mock_session(lambda _: httpx.Response(503)) as session,
        pytest.raises(httpx.HTTPError),
    ):
        fetch_letter(session, "A")
