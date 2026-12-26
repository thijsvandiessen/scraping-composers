"""Polite HTTP plumbing shared by every network-facing package.

Two things every per-source adapter (:mod:`composer_scrapers`) needs:

* the **contact identity** advertised to the sites we fetch — a User-Agent
  naming a reachable human, which is the whole of politeness as far as those
  sites can see (Wikimedia hosts get a bot-flagged variant their policy asks for);
* **retrying a request**, since every API here rate-limits or flakes eventually,
  each attempt bounded by a total deadline (:mod:`composer_http.deadline`).

:mod:`composer_http.pages` adds a third: a mirror of pages already fetched, for
the sources that spend one request per record. :mod:`composer_http.pacing` adapts
the pause between requests to how the server answers. :mod:`composer_http.session` puts them all together as
:class:`SourceSession`, the one way an adapter talks to the network.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from typing import Any, TypeVar

import httpx

from .deadline import DeadlineTransport
from .pacing import Pacer
from .pages import PageCache, open_page_cache, request_fingerprint
from .session import SourceSession, Validator, parse_json_object

__all__ = [
    "DEFAULT_RETRIES",
    "DEFAULT_TIMEOUT_S",
    "WIKIMEDIA_DOMAINS",
    "DeadlineTransport",
    "Pacer",
    "PageCache",
    "SourceSession",
    "Validator",
    "browser_user_agent",
    "call_with_retries",
    "get_json",
    "get_text",
    "is_wikimedia_host",
    "new_client",
    "open_page_cache",
    "parse_json_object",
    "request_fingerprint",
    "require_contact_email",
    "user_agent",
    "wikimedia_user_agent",
]

DEFAULT_RETRIES = 3

#: Default per-request timeout, which is also the request's total deadline
#: (see :mod:`composer_http.deadline`). Sources whose payload is a multi-megabyte dump
#: raise it at the call site rather than everyone paying for the slowest one.
DEFAULT_TIMEOUT_S = 30.0

T = TypeVar("T")

log = logging.getLogger(__name__)


def require_contact_email(email: str | None) -> str:
    """*email*, refusing to go on without one.

    Polite fetching means the sites we crawl can reach whoever runs the
    scraper, so ``SCRAPER_CONTACT_EMAIL`` must be set — there is no default.
    """
    if not email:
        raise RuntimeError(
            "SCRAPER_CONTACT_EMAIL is not set; scrapers and crawlers must advertise a reachable contact email"
        )
    return email


def user_agent(contact_email: str) -> str:
    """User-Agent for API and HTML sources, and for the crawler's browser."""
    return f"composer-ingest/0.1 (research; {contact_email})"


#: Registrable domains the Wikimedia Foundation serves its projects and APIs from
#: (``query.wikidata.org``, ``de.wikipedia.org``, ``upload.wikimedia.org``, ...).
WIKIMEDIA_DOMAINS = frozenset(
    {
        "mediawiki.org",
        "wikibooks.org",
        "wikidata.org",
        "wikifunctions.org",
        "wikimedia.org",
        "wikinews.org",
        "wikipedia.org",
        "wikiquote.org",
        "wikisource.org",
        "wikiversity.org",
        "wikivoyage.org",
        "wiktionary.org",
    }
)


def is_wikimedia_host(host: str) -> bool:
    """Whether *host* is a Wikimedia project or API host (any subdomain of :data:`WIKIMEDIA_DOMAINS`)."""
    host = host.lower().rstrip(".")
    return any(host == domain or host.endswith(f".{domain}") for domain in WIKIMEDIA_DOMAINS)


def wikimedia_user_agent(contact_email: str) -> str:
    """User-Agent for Wikimedia hosts, in the form their User-Agent policy asks of bots.

    ``<client>/<version> (<contact>) <library>/<version>``, with "bot" in the
    client name (https://foundation.wikimedia.org/wiki/Policy:Wikimedia_Foundation_User-Agent_Policy).
    Only Wikimedia gets it: the shared :func:`user_agent` stays bot-free, because
    a "bot" token can trip the firewalls of the commercial sites that share it.
    """
    return f"composer-ingest-bot/0.1 (research; {contact_email}) httpx/{httpx.__version__}"


def browser_user_agent(contact_email: str) -> str:
    """Browser-style User-Agent for PDF hosts that reject non-browser agents."""
    return f"Mozilla/5.0 (compatible; composer-ingest/0.1; research; {contact_email})"


def new_client(
    contact_email: str | None, *, timeout: float = DEFAULT_TIMEOUT_S, headers: Mapping[str, str] | None = None
) -> httpx.Client:
    """An httpx client identified by our contact User-Agent.

    Raises without a *contact_email* (see :func:`require_contact_email`).

    *timeout* bounds each request twice: as httpx's per-operation timeout (no
    single connect or read waits longer) and as a total wall-clock deadline for
    the whole round trip, which httpx alone does not enforce — a server that
    trickles bytes would otherwise hold the request open indefinitely. Expiry
    raises an :class:`httpx.TimeoutException`, which the retry helpers retry.

    *headers* is merged over the User-Agent, so a source that needs its own
    header (``Accept-Language``, say) does not have to rebuild the identity.

    A request to a Wikimedia host (:func:`is_wikimedia_host`) goes out with
    :func:`wikimedia_user_agent` instead of the shared one. It is chosen per
    request, not per client, because one adapter can talk to both kinds of host
    (Classicapedia resolves its links through Wikipedia and Wikidata). A
    User-Agent the caller sets in *headers* is left alone.
    """
    contact = require_contact_email(contact_email)
    shared = user_agent(contact)
    merged = {"User-Agent": shared, **(headers or {})}
    client = httpx.Client(headers=merged, timeout=timeout, transport=DeadlineTransport(timeout))
    if client.headers["User-Agent"] == shared:
        bot = wikimedia_user_agent(contact)

        def identify(request: httpx.Request) -> None:
            if request.headers.get("User-Agent") == shared and is_wikimedia_host(request.url.host):
                request.headers["User-Agent"] = bot

        client.event_hooks["request"].append(identify)
    return client


def call_with_retries(
    do_request: Callable[[], T],
    *,
    label: str,
    retries: int = DEFAULT_RETRIES,
    retry_on: tuple[type[Exception], ...] = (httpx.HTTPError,),
) -> T:
    """Run ``do_request`` with exponential backoff (2**attempt seconds).

    When a retryable exception is an :class:`httpx.HTTPStatusError` carrying a
    numeric ``Retry-After`` header (rate limiters answer 429 + Retry-After),
    the wait becomes ``max(backoff, Retry-After)``.
    """
    for attempt in range(1, retries + 1):
        try:
            return do_request()
        except retry_on as exc:
            if attempt == retries:
                raise
            wait = 2**attempt
            if isinstance(exc, httpx.HTTPStatusError):
                retry_after = exc.response.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    wait = max(wait, int(retry_after))
            log.warning("%s failed (%s), retrying in %ds", label, exc, wait)
            time.sleep(wait)
    raise AssertionError("unreachable")


def get_text(client: httpx.Client, url: str, *, label: str, retries: int = DEFAULT_RETRIES) -> str:
    """GET *url* as text, retrying transport errors and error statuses."""

    def do() -> str:
        resp = client.get(url)
        resp.raise_for_status()
        return resp.text

    return call_with_retries(do, label=label, retries=retries)


def get_json(client: httpx.Client, url: str, *, label: str, retries: int = DEFAULT_RETRIES) -> dict[str, Any]:
    """GET *url* as a JSON object, retrying.

    ``ValueError`` is retryable here where :func:`get_text` leaves it alone: a
    body truncated in flight still arrives as a 200 and only fails at the JSON
    decode, so the decode failure is the transport error surfacing late.
    """

    def do() -> dict[str, Any]:
        resp = client.get(url)
        resp.raise_for_status()
        data: dict[str, Any] = resp.json()
        return data

    return call_with_retries(do, label=label, retries=retries, retry_on=(httpx.HTTPError, ValueError))
