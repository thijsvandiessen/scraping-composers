"""Tests for the dg source's use of the shared GraphQL layer.

The batching, halving and fingerprinting are ``test_decca_fetch.py``'s; what is
checked here is that a second site keeps to its own sitemap and its own mirror.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from composer_http import PageCache
from composer_http.testing import mock_session
from composer_scrapers.universal.fetch import fetch_artists, fetch_families, fetch_sitemap
from composer_scrapers.universal.urls import DECCA, DG


@pytest.fixture(autouse=True)
def no_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("composer_http.time.sleep", lambda _: None)


def _answer(**nodes: Any) -> Any:
    return lambda _request: httpx.Response(200, json={"data": {"universalMusic": dict(nodes)}})


def test_the_sitemap_is_read_from_the_dg_host() -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(200, text="<urlset/>")

    with mock_session(handler) as session:
        assert fetch_sitemap(session, DG) == "<urlset/>"
    assert requested == [DG.sitemap_url]


def test_families_are_mirrored_under_the_sites_own_name(tmp_path: Any) -> None:
    """The family ids are Universal-wide, so the mirror key carries the site:
    otherwise a family both sites list would be one key for two sources."""
    cache = PageCache(tmp_path / "pages.db")
    with mock_session(_answer(f7={"idRaw": 7, "headline": "fetched"}), cache=cache) as session:
        list(fetch_families(session, DG, [7]))
    assert json.loads(cache.get("graphql://dg/family/7") or "{}")["headline"] == "fetched"
    assert cache.get("graphql://decca/family/7") is None


def test_a_family_mirrored_for_decca_is_fetched_again_for_dg(tmp_path: Any) -> None:
    cache = PageCache(tmp_path / "pages.db")
    with mock_session(_answer(f7={"idRaw": 7, "headline": "decca"}), cache=cache) as session:
        list(fetch_families(session, DECCA, [7]))
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _answer(f7={"idRaw": 7, "headline": "dg"})(request)

    with mock_session(handler, cache=cache) as session:
        assert [f["headline"] for f in fetch_families(session, DG, [7])] == ["dg"]
    assert len(seen) == 1


def test_artists_are_mirrored_under_the_sites_own_name(tmp_path: Any) -> None:
    cache = PageCache(tmp_path / "pages.db")
    with mock_session(_answer(a0={"idRaw": 1, "screenname": "Lang Lang"}), cache=cache) as session:
        list(fetch_artists(session, DG, ["langlang"]))
    assert cache.get("graphql://dg/artist/langlang") is not None
