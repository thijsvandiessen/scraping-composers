"""Tests for the shape every source shares (:mod:`composer_scrapers.base`)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import composer_http
import httpx
import pytest
from composer_http import SourceSession, user_agent, wikimedia_user_agent
from composer_http.testing import mock_session
from composer_schema import EntityDocument, RefreshCadence
from composer_scrapers import REGISTRY, HttpSourceAdapter, SourceRecord, SourceWorkMention, source_base_url
from composer_scrapers.classicapedia import BASE_URL as CLASSICAPEDIA_URL
from composer_scrapers.classicapedia import ClassicapediaAdapter
from composer_scrapers.classicapedia.resolve import WIKIDATA_API
from composer_scrapers.imslp import ImslpAdapter
from composer_scrapers.nyphil import NyPhilAdapter
from composer_scrapers.records import (
    SourceRecord as RecordsSourceRecord,
)
from composer_scrapers.records import (
    SourceWorkMention as RecordsSourceWorkMention,
)
from composer_scrapers.wikidata.query import SPARQL_URL

#: The sources that hold a record of things already given: scraped once.
ARCHIVES = {"wienerphil", "roh", "concertgebouw_archive", "berlinphil", "nyphil"}


class _Probe(HttpSourceAdapter[EntityDocument]):
    name = "probe"
    base_url = "https://example.org"
    cadence = RefreshCadence.YEARLY
    request_delay_s = 2.5
    min_request_delay_s = 0.5
    timeout_s = 77.0
    headers = {"Accept-Language": "en"}
    follow_redirects = True

    def scrape(self, session: SourceSession, max_pages: int | None = None) -> Iterator[EntityDocument]:
        session.get_text("https://example.org/", label="home")
        yield from ()


def test_the_session_carries_the_adapters_manners() -> None:
    with _Probe().open_session() as session:
        assert session.source == "probe"
        assert session.delay_s == 2.5
        assert session.pacer is not None and session.pacer.floor_s == 0.5
        assert session.client.timeout.read == 77.0
        assert session.client.follow_redirects is True
        assert session.client.headers["Accept-Language"] == "en"
        assert "test-contact@example.com" in session.client.headers["User-Agent"]


def test_the_mirror_lives_as_long_as_the_cadence() -> None:
    with _Probe().open_session() as session:
        assert session.max_age == timedelta(days=365)


def test_an_archive_keeps_its_mirror_forever() -> None:
    class _Archive(_Probe):
        cadence = RefreshCadence.STATIC

    with _Archive().open_session() as session:
        assert session.max_age is None


def test_the_mirror_follows_the_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from composer_config import settings

    monkeypatch.setattr(settings, "page_cache_enabled", True)
    monkeypatch.setattr(settings, "page_cache_path", str(tmp_path / "pages.db"))
    with _Probe().open_session() as session:
        assert session.cache is not None
        assert session.cache.path == tmp_path / "pages.db"


def test_fetch_runs_scrape_inside_one_session(monkeypatch: pytest.MonkeyPatch) -> None:
    session = mock_session(lambda _request: httpx.Response(200, text="ok"))
    monkeypatch.setattr(_Probe, "open_session", lambda self: session)
    assert list(_Probe().fetch()) == []
    assert session.requests == 1
    assert session.client.is_closed


@pytest.mark.parametrize("name", sorted(REGISTRY))
def test_every_source_has_the_same_shape(name: str) -> None:
    """One architecture: every HTTP source is an HttpSourceAdapter. nyphil is the
    exception that proves it — a kagglehub download, not HTTP."""
    adapter = REGISTRY[name]
    if name == "nyphil":
        assert isinstance(adapter, NyPhilAdapter)
        assert not isinstance(adapter, HttpSourceAdapter)
    else:
        assert isinstance(adapter, HttpSourceAdapter)


@pytest.mark.parametrize("name", sorted(REGISTRY))
def test_archives_are_scraped_once_and_everything_else_yearly(name: str) -> None:
    expected = RefreshCadence.STATIC if name in ARCHIVES else RefreshCadence.YEARLY
    assert REGISTRY[name].cadence is expected


def test_source_base_url_returns_adapter_url_or_empty() -> None:
    assert source_base_url("berlinphil") == REGISTRY["berlinphil"].base_url
    assert source_base_url("retired_source_not_in_registry") == ""


def test_records_are_reexported_from_package_root() -> None:
    assert SourceRecord is RecordsSourceRecord
    assert SourceWorkMention is RecordsSourceWorkMention


def _sent_user_agents(
    monkeypatch: pytest.MonkeyPatch, adapter: HttpSourceAdapter[Any], urls: list[str]
) -> list[str]:
    """The User-Agent each of *urls* goes out with from *adapter*'s own session."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["User-Agent"])
        return httpx.Response(200)

    monkeypatch.setattr(composer_http, "DeadlineTransport", lambda _timeout: httpx.MockTransport(handler))
    with adapter.open_session() as session:
        for url in urls:
            session.client.get(url)
    return seen


WIKIDATA_SOURCES = sorted(name for name in REGISTRY if name.startswith("wikidata"))


def test_every_wikidata_source_is_covered() -> None:
    assert len(WIKIDATA_SOURCES) == 7


@pytest.mark.parametrize("source", WIKIDATA_SOURCES)
def test_wikidata_sources_identify_as_a_bot(monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    adapter = REGISTRY[source]
    assert isinstance(adapter, HttpSourceAdapter)
    sent = _sent_user_agents(monkeypatch, adapter, [SPARQL_URL, adapter.base_url])
    assert sent == [wikimedia_user_agent()] * 2
    assert "bot" in sent[0] and "httpx/" in sent[0]


def test_classicapedia_is_a_bot_to_wikimedia_only(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _sent_user_agents(
        monkeypatch,
        ClassicapediaAdapter(),
        [CLASSICAPEDIA_URL, WIKIDATA_API, "https://es.wikipedia.org/w/api.php"],
    )
    assert sent == [user_agent(), wikimedia_user_agent(), wikimedia_user_agent()]


def test_other_sources_keep_the_shared_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = ImslpAdapter()
    assert _sent_user_agents(monkeypatch, adapter, [adapter.base_url]) == [user_agent()]
    assert "bot" not in user_agent()
