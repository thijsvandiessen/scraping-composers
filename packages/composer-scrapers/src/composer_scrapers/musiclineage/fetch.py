"""HTTP access to the Music Lineage API.

musiclineage.com is a React app over a public JSON API at
``api.musiclineage.com/api``, which this source reads directly:

- ``/musicians`` answers every musician in one page (``per_page`` 10,000; about
  2,600 rows, 9 MB);
- ``/mentorships?page=N`` pages at 100 a page whatever ``per_page`` asks for,
  so about 42 requests.

robots.txt allows everything but ``/admin/`` and ``/gift/``, and sends no
crawl-delay. Each answer is mirrored, so a restarted run inside the cadence
asks for nothing twice.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from composer_http import SourceSession

API_URL = "https://api.musiclineage.com/api"
BASE_URL = "https://musiclineage.com"
MUSICIANS_URL = f"{API_URL}/musicians"
MENTORSHIPS_URL = f"{API_URL}/mentorships"
#: What the mentorships endpoint caps a page at.
PAGE_SIZE = 100
#: A walk that returns fewer of the stated total than this fails the run: the
#: list shifted under the paging, or a page came back short.
MIN_COVERAGE = 0.98

REQUEST_DELAY_S = 1.0


def _rows(answer: dict[str, Any], label: str) -> list[dict[str, Any]]:
    rows: Any = answer.get("data")
    if not isinstance(rows, list):
        raise ValueError(f"musiclineage: {label} has no data list")
    return [row for row in rows if isinstance(row, dict)]  # pyright: ignore[reportUnknownVariableType]


def _int(answer: dict[str, Any], key: str) -> int:
    value = answer.get(key)
    return value if isinstance(value, int) else 0


def fetch_musicians(session: SourceSession) -> list[dict[str, Any]]:
    """Every musician row; raises unless the one page holds the stated total."""
    answer = session.get_json(f"{MUSICIANS_URL}?per_page=10000", label="musicians", mirror=True)
    rows = _rows(answer, "musicians")
    if _int(answer, "last_page") > 1 or len(rows) < _int(answer, "total"):
        raise RuntimeError(
            f"musiclineage: /musicians answered {len(rows)} of {_int(answer, 'total')} in one page"
        )
    return rows


def iter_mentorships(session: SourceSession, max_pages: int | None = None) -> Iterator[dict[str, Any]]:
    """Every mentorship row, page by page; ``max_pages`` caps the pages asked.

    Raises :class:`RuntimeError` when a full walk falls short of the stated total.
    """
    page, last, total, seen = 1, 1, 0, 0
    while page <= last and (max_pages is None or page <= max_pages):
        answer = session.get_json(
            f"{MENTORSHIPS_URL}?page={page}&per_page={PAGE_SIZE}",
            label=f"mentorships page {page}",
            mirror=True,
        )
        last, total = _int(answer, "last_page"), _int(answer, "total")
        rows = _rows(answer, f"mentorships page {page}")
        seen += len(rows)
        yield from rows
        page += 1
    if max_pages is None and seen < total * MIN_COVERAGE:
        raise RuntimeError(f"musiclineage: the mentorship pages held {seen} of {total}")
