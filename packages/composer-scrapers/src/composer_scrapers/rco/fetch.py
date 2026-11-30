"""HTTP access to the Royal Concertgebouw Orchestra website.

Two data feeds:
1. Calendar: paginated HTML listing (slug discovery) + JSON detail per concert.
2. Conductors: single JSON listing of all conductors with biographies.

The listings stay live; each concert's JSON detail is mirrored.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from typing import Any

import httpx
from composer_http import SourceSession

BASE_URL = "https://www.concertgebouworkest.nl"
REQUEST_DELAY_S = 0.5

#: The fastest the adaptive pace may go once the host answers cleanly and fast
#: (see :mod:`composer_http.pacing`); it backs off again on 429/5xx or slowing
#: responses. robots.txt sets no crawl-delay.
MIN_REQUEST_DELAY_S = 0.1
PAGE_SIZE = 50

# Slugs end with an ISO date: e.g. vikingur-olafsson-...-2026-08-26
_SLUG_RE = re.compile(r'href="/en/calendar/([a-z0-9][a-z0-9-]*-\d{4}-\d{2}-\d{2})/"')

log = logging.getLogger(__name__)


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _get_json(session: SourceSession, url: str, label: str, *, mirror: bool = False) -> dict[str, Any]:
    # Decoded here rather than via SourceSession.get_json, which retries a
    # failed decode: here an unparseable body raises ValueError on the first try.
    data: dict[str, Any] = json.loads(session.get_text(url, label=label, mirror=mirror, valid=_is_json))
    return data


def page_slugs(html: str) -> list[str]:
    """Extract concert slugs from one calendar HTML page."""
    return _SLUG_RE.findall(html)


def iter_concerts(session: SourceSession, max_pages: int | None = None) -> Iterator[dict[str, Any]]:
    """Yield concert detail dicts for every event on the calendar.

    Paginates the HTML calendar to discover slugs, then fetches the JSON detail
    endpoint for each. ``max_pages`` caps the number of concert detail fetches
    (not listing pages), for use in test runs.
    """
    seen: set[str] = set()
    count = 0
    offset = 0
    while True:
        url = f"{BASE_URL}/en/calendar/?limit={PAGE_SIZE}&locale=en&offset={offset}"
        html = session.get_text(url, label=f"calendar offset={offset}")
        new_slugs = [s for s in page_slugs(html) if s not in seen]
        if not new_slugs:
            break
        for slug in new_slugs:
            seen.add(slug)
            detail_url = f"{BASE_URL}/api/pages/calendar/{slug}/?locale=en&dialog=1"
            try:
                concert = _get_json(session, detail_url, f"concert {slug}", mirror=True)
            except httpx.HTTPError as exc:
                log.warning("skipping concert %s: %s", slug, exc)
                continue
            yield concert
            count += 1
            if max_pages is not None and count >= max_pages:
                return
        offset += PAGE_SIZE


def fetch_conductors(session: SourceSession) -> dict[str, Any]:
    """Fetch the conductors overview page with all conductor profiles."""
    url = f"{BASE_URL}/api/pages/orchestra/conductors/?locale=en"
    return _get_json(session, url, "conductors page")
