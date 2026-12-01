"""HTTP access to pianist-genealogy.com, mirrored page by page.

The site is an ASP.NET WebForms app: its search grid pages through postbacks,
but every person's page answers a plain GET at ``SelectedPianist.aspx?ID=<n>``,
so the crawl walks the IDs instead of driving the form. The IDs are dense from 1
(a sample of every 47th up to 5,410 found a person at each); an ID nobody holds
is served with a 200 and an empty grid, so the walk stops after a run of those.

Plain HTTP: the HTTPS endpoint presents the shared host's certificate
(``*.win.arvixe.com``), which does not name the site. robots.txt is a 404, so
nothing is disallowed; one request a second keeps a full crawl near an hour and
a half on what is one person's site on shared hosting.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator

from composer_http import SourceSession

from .pages import has_pianist

log = logging.getLogger(__name__)

BASE_URL = "http://pianist-genealogy.com"
REQUEST_DELAY_S = 1.0
#: Unused IDs in a row that end the walk.
MAX_GAP = 50
#: Failed requests in a row that end the run: the site is down, and a crawl cut
#: short here would read as people having left it.
MAX_FAILURES = 10

#: Both a person's page and an unused ID's carry it; an error page does not.
_PAGE_MARKER = 'id="TeachersGrid"'


def page_url(pianist_id: int) -> str:
    return f"{BASE_URL}/SelectedPianist.aspx?ID={pianist_id}"


def _is_page(body: str) -> bool:
    return _PAGE_MARKER in body


def fetch_page(session: SourceSession, pianist_id: int) -> str | None:
    """One ID's page, from the mirror when it holds it; ``None`` when it fails.

    An unused ID's page is mirrored too, so a restarted run does not pay for the
    gap at the end again.
    """
    url = page_url(pianist_id)
    body = session.try_get_text(url, label=url, mirror=True, valid=_is_page)
    if body is None or not _is_page(body):
        return None
    return body


def iter_pages(session: SourceSession, max_pages: int | None = None) -> Iterator[tuple[int, str]]:
    """``(id, html)`` for every ID that holds a person, walking from 1.

    Stops after :data:`MAX_GAP` unused IDs in a row, or after ``max_pages``
    requests. Raises :class:`RuntimeError` after :data:`MAX_FAILURES` failed
    requests in a row.
    """
    gap = failures = 0
    pianist_id = 0
    while gap < MAX_GAP and (max_pages is None or pianist_id < max_pages):
        pianist_id += 1
        body = fetch_page(session, pianist_id)
        if body is None:
            failures += 1
            if failures >= MAX_FAILURES:
                raise RuntimeError(
                    f"pianist_genealogy: {failures} pages in a row failed, up to ID {pianist_id}"
                )
            continue
        failures = 0
        if has_pianist(body):
            gap = 0
            yield pianist_id, body
        else:
            gap += 1
    log.info("pianist_genealogy: walked IDs 1-%d", pianist_id)
