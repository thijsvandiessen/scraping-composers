"""HTTP access to the World Composers database (harant.co.uk), one page per letter.

The whole list is 26 plain GETs, ``composers/display.php?letter=A`` to ``Z``:
each answers one HTML table with every composer filed under that letter (B,
the longest, is about 5,000 rows and 1.6 MB) and states its own row count
("Number of records is 2326"). The home page's password form guards the
owner's editing suite, not these pages.

The pages are Windows-1252 but declare ``charset=Western``, which no decoder
knows, so httpx would fall back to UTF-8 and mangle every accented name; the
bytes are decoded here instead. robots.txt is a 404 and the site states no
terms. One request every two seconds is a minute for the lot, on one
person's site.
"""

from __future__ import annotations

import logging
import string
from collections.abc import Iterator

from composer_http import SourceSession

from .rows import is_complete

log = logging.getLogger(__name__)

BASE_URL = "https://www.harant.co.uk"
REQUEST_DELAY_S = 2.0
LETTERS = string.ascii_uppercase
ENCODING = "cp1252"


def letter_url(letter: str) -> str:
    return f"{BASE_URL}/composers/display.php?letter={letter}"


def fetch_letter(session: SourceSession, letter: str) -> str:
    """One letter's page, from the mirror when it holds it.

    Raises when the request fails, or when the page holds fewer rows than it
    says: a letter missing from a run would read as its composers having left.
    """
    url = letter_url(letter)

    def produce() -> str:
        return session.get_bytes(url, label=url).decode(ENCODING, errors="replace")

    body = session.mirrored(url, produce, valid=is_complete)
    if not is_complete(body):
        raise RuntimeError(f"harant: the page for {letter} does not hold the rows it states")
    return body


def iter_letters(session: SourceSession, max_pages: int | None = None) -> Iterator[tuple[str, str]]:
    """``(letter, html)`` for each letter in turn; ``max_pages`` caps the letters."""
    letters = LETTERS if max_pages is None else LETTERS[:max_pages]
    for letter in letters:
        yield letter, fetch_letter(session, letter)
    log.info("harant: fetched %d letter pages", len(letters))
