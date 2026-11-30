"""HTTP access to the Bärenreiter shop API, mirrored product by product.

baerenreiter.com is a client-rendered single-page app: a product page's HTML is
the same 10KB shell for every product, and the metadata arrives from a JSON API
the page calls (the reason the earlier generic crawl of this site stored 34,719
empty pages). That API needs no authentication, so it is read directly:

- ``/api/sitemap/products_en.xml`` lists every product id — the inventory;
- ``/api/bv/product/{id}?lang=en`` is one product, every field the page shows.

The shop's search (``POST /api/bv/product/query``) returns the same records a
thousand at a time, but it is no inventory: it answers HTTP 500 past the 10,000th
hit (an Elasticsearch result window) and omits products hidden from search. So
the sitemap drives (live, never mirrored), one request per product, through the
session's page mirror: a sweep is paid once per cadence, an interrupted run
resumes, and the raw JSON stays on disk for re-parsing without the network.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Iterator
from typing import Any

from composer_http import SourceSession, parse_json_object

log = logging.getLogger(__name__)

BASE_URL = "https://www.baerenreiter.com"
SITEMAP_URL = f"{BASE_URL}/api/sitemap/products_en.xml"

#: Between uncached requests. robots.txt allows everything and sets no
#: crawl-delay; this is the politeness rate the other catalogues here use.
REQUEST_DELAY_S = 0.5

#: The fastest the adaptive pace may go once the host answers cleanly and fast
#: (see :mod:`composer_http.pacing`); it backs off again on 429/5xx or slowing
#: responses. robots.txt sets no crawl-delay.
MIN_REQUEST_DELAY_S = 0.1

#: The sitemap's ``<loc>`` is namespace-prefixed (``<ns4:loc>``), so match the
#: product path rather than the element.
_PRODUCT_LOC = re.compile(r"/en/product/([^<\s/?#]+)\s*<")


def product_url(product_id: str) -> str:
    """The product's page on the site, which is what a document links to."""
    return f"{BASE_URL}/en/product/{product_id}"


def api_url(product_id: str) -> str:
    return f"{BASE_URL}/api/bv/product/{product_id}?lang=en"


FOLLOW_REDIRECTS = True


def product_ids(sitemap_xml: str) -> list[str]:
    """Every product id the sitemap lists, deduplicated, in file order."""
    return list(dict.fromkeys(_PRODUCT_LOC.findall(sitemap_xml)))


def fetch_sitemap(session: SourceSession) -> str:
    return session.get_text(SITEMAP_URL, label="sitemap")


def fetch_product(session: SourceSession, product_id: str) -> dict[str, Any] | None:
    """One product's JSON, from the mirror when it holds it.

    Returns ``None`` rather than raising when the product cannot be fetched or
    read: a sweep of seventeen thousand products must not be lost to one of them.
    Only a readable answer is mirrored, so a failure is retried on the next run.
    """
    body = session.try_get_text(
        api_url(product_id), label=product_id, mirror=True, valid=lambda b: parse_json_object(b) is not None
    )
    if body is None:
        return None
    payload = parse_json_object(body)
    if payload is None:
        log.warning("baerenreiter: %s did not answer JSON", product_id)
    return payload


def iter_products(
    session: SourceSession,
    ids: Iterable[str],
    max_pages: int | None = None,
) -> Iterator[tuple[str, dict[str, Any]]]:
    """``(product_id, payload)`` for each of *ids* that answers; ``max_pages``
    caps how many are requested."""
    for requested, product_id in enumerate(ids):
        if max_pages is not None and requested >= max_pages:
            return
        if (payload := fetch_product(session, product_id)) is not None:
            yield product_id, payload
