"""One source's conversation with the network: the shape every adapter fetches through.

Every per-source adapter used to assemble the same four things by hand — a
client, a pause between requests, retries, and (for the sources that spend one
request per record) a lookup in the page mirror before each fetch and a write
after it. :class:`SourceSession` is those four things once, so a source's
``fetch`` module only says *what* to ask for:

* **Politeness.** Consecutive network requests (retries included) are spaced by
  a pause that starts at ``delay_s`` and adapts to how the server answers
  (:class:`~composer_http.pacing.Pacer`): it shrinks towards the pacer's floor
  while responses come back clean and fast, and grows on 429/5xx overload
  answers and timeouts (a ``Retry-After`` is waited out once, before the retry,
  by :func:`~composer_http.call_with_retries`; it does not become the pace).
  Given a plain ``delay_s`` rather than a :class:`~composer_http.Pacer` with a
  floor, it never goes below ``delay_s``.
  A page served from the mirror costs no request, so it costs no pause either.
* **Retries.** Every request goes through :func:`~composer_http.call_with_retries`.
* **The mirror** (:class:`~composer_http.PageCache`), opted into per request with
  ``mirror=True``. What is mirrored is the source's detail pages; what is *not*
  is anything that enumerates the source (an index, a listing, a sitemap), since
  that is how a re-run learns the source has grown — served from a mirror it
  would pin every later run to the records that existed the first time.
  Mirrored pages expire after ``max_age`` (the adapter's cadence interval), and a
  mirrored POST is fingerprinted by its query, so a changed query is a miss.
* **Tolerance**, opted into with the ``try_`` methods: a long sweep must not be
  lost to one 404, so those log the failure and return ``None`` — and a failure
  is never mirrored, so the next run retries it.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from datetime import timedelta
from types import TracebackType
from typing import Any, Self, cast

import httpx

from .pacing import Pacer
from .pages import PageCache

__all__ = ["SourceSession", "Validator", "parse_json_object"]

log = logging.getLogger(__name__)

DEFAULT_RETRIES = 3

#: Decides whether a fetched body is worth mirroring. A body it rejects is still
#: returned to the caller — it is only kept out of the mirror, so it is refetched.
Validator = Callable[[str], bool]

#: Statuses that mean the server is overloaded or rate-limiting, so the pause grows.
#: Other errors (a 404, a 410) say nothing about load and leave the pace alone.
PUSHBACK_STATUSES = frozenset({429, 502, 503, 504})

#: Transport failures that mean the server is struggling, so the pause grows.
_PUSHBACK_ERRORS = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)


class SourceSession:
    """A polite, retrying, mirrored HTTP session for one source.

    Use as a context manager; leaving it closes the client.
    """

    def __init__(
        self,
        source: str,
        client: httpx.Client,
        *,
        delay_s: float | Pacer = 0.5,
        max_age: timedelta | None = None,
        cache: PageCache | None = None,
    ) -> None:
        """*delay_s* is a pause that may only grow, or a :class:`Pacer` that may also shrink."""
        self.source = source
        self.client = client
        if isinstance(delay_s, Pacer):
            self.pacer: Pacer | None = delay_s
        else:
            # a pause of 0 (a test session) has nothing to adapt
            self.pacer = Pacer.starting_at(delay_s) if delay_s > 0 else None
        #: The pause the session starts at; the current one is :attr:`pace_s`.
        self.delay_s = self.pacer.delay_s if self.pacer is not None else 0.0
        self.max_age = max_age
        self.cache = cache
        #: Where the source's API is, when the caller chose another than its usual one.
        self.api_url: str | None = None
        self.requests = 0
        #: The label of every page given up on (see :meth:`skip`), for the run's manifest.
        self.skipped: list[str] = []
        self._last_request: float | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.client.close()

    # -- the network ------------------------------------------------------

    @property
    def pace_s(self) -> float:
        """The current pause between network requests."""
        return self.pacer.delay_s if self.pacer is not None else self.delay_s

    def _pause(self) -> None:
        """Sleep until :attr:`pace_s` has passed since the previous network request."""
        pace = self.pace_s
        if self._last_request is not None and pace > 0:
            remaining = pace - (time.monotonic() - self._last_request)
            if remaining > 0:
                time.sleep(remaining)

    def _observe(self, response: httpx.Response | None, latency_s: float) -> None:
        """Tell the pacer how the server answered (``None``: it failed to answer)."""
        if self.pacer is None:
            return
        if response is None or response.status_code in PUSHBACK_STATUSES:
            # A Retry-After is not passed on: call_with_retries sleeps it before
            # the retry, and _pause only adds whatever of the pace is left after that.
            self.pacer.on_pushback()
        elif response.status_code < 400:
            self.pacer.on_success(latency_s)

    def _send(self, method: str, url: str, *, label: str, retries: int, **request: Any) -> httpx.Response:
        """One request, retried on transport errors and error statuses."""
        from . import call_with_retries

        def do() -> httpx.Response:
            self._pause()
            started = time.monotonic()
            try:
                response = self.client.request(method, url, **request)
            except _PUSHBACK_ERRORS:
                self._observe(None, 0.0)
                raise
            finally:
                self.requests += 1
                self._last_request = time.monotonic()
            self._observe(response, self._last_request - started)
            response.raise_for_status()
            return response

        return call_with_retries(do, label=label, retries=retries)

    # -- the mirror ---------------------------------------------------------

    def lookup(self, key: str, *, fingerprint: str | None = None) -> str | None:
        """The fresh body mirrored under *key*, if any (see :meth:`mirrored`)."""
        if self.cache is None:
            return None
        return self.cache.get(key, fingerprint=fingerprint, max_age=self.max_age)

    def store(self, key: str, body: str, *, fingerprint: str | None = None) -> None:
        """Mirror *body* under *key* (see :meth:`mirrored`)."""
        if self.cache is not None:
            self.cache.put(key, body, fingerprint=fingerprint)

    def mirrored(
        self,
        key: str,
        produce: Callable[[], str],
        *,
        fingerprint: str | None = None,
        valid: Validator | None = None,
    ) -> str:
        """The body mirrored under *key*, or *produce*'s answer, mirrored if *valid*.

        The general form behind ``mirror=True``, for requests that are not one
        GET per record — a POSTed query, whose *fingerprint* should then be
        :func:`~composer_http.request_fingerprint` of it, so that changing the
        query invalidates the answer. A request that answers for many records
        at once (a GraphQL batch, say) uses :meth:`lookup` and :meth:`store` per
        record instead, fingerprinting each with the part of the query that
        produced it.
        """
        stored = self.lookup(key, fingerprint=fingerprint)
        if stored is not None:
            return stored
        body = produce()
        if valid is None or valid(body):
            self.store(key, body, fingerprint=fingerprint)
        return body

    # -- requests -----------------------------------------------------------

    def get_text(
        self,
        url: str,
        *,
        label: str,
        mirror: bool = False,
        valid: Validator | None = None,
        retries: int = DEFAULT_RETRIES,
    ) -> str:
        """GET *url* as text; raises once retries are spent.

        With ``mirror``, served from the page mirror when it holds a fresh copy,
        and stored there when fetched (and *valid* accepts it). A GET is
        identified by its URL alone, so it carries no fingerprint — which also
        keeps mirrors written before fingerprints existed valid.
        """

        def produce() -> str:
            return self._send("GET", url, label=label, retries=retries).text

        return self.mirrored(url, produce, valid=valid) if mirror else produce()

    def try_get_text(
        self,
        url: str,
        *,
        label: str,
        mirror: bool = False,
        valid: Validator | None = None,
        retries: int = DEFAULT_RETRIES,
    ) -> str | None:
        """:meth:`get_text`, but a failure is noted (:meth:`skip`) and answered with ``None``."""
        try:
            return self.get_text(url, label=label, mirror=mirror, valid=valid, retries=retries)
        except httpx.HTTPError as exc:
            self.skip(label, exc)
            return None

    def skip(self, label: str, reason: object) -> None:
        """Go on without the page *label* names, and say so in the log and the run's manifest."""
        log.warning("%s: skipping %s: %s", self.source, label, reason)
        self.skipped.append(label)

    def get_bytes(self, url: str, *, label: str, retries: int = DEFAULT_RETRIES) -> bytes:
        """GET *url* as raw bytes (a gzipped sitemap, say). Never mirrored."""
        return self._send("GET", url, label=label, retries=retries).content

    def get_json(
        self, url: str, *, label: str, mirror: bool = False, retries: int = DEFAULT_RETRIES
    ) -> dict[str, Any]:
        """GET *url* as a JSON object, retrying a body that does not decode.

        As in :func:`composer_http.get_json`: a body truncated in flight still
        arrives as a 200, so the decode failure is the transport error surfacing
        late. Only a body that decodes to an object reaches the mirror.
        """
        from . import call_with_retries

        def produce() -> str:
            def do() -> str:
                text = self._send("GET", url, label=label, retries=1).text
                _json_object(text, label)
                return text

            return call_with_retries(do, label=label, retries=retries, retry_on=(httpx.HTTPError, ValueError))

        if not mirror:
            return _json_object(produce(), label)
        text = self.mirrored(url, produce)
        try:
            return _json_object(text, label)
        except ValueError:
            # an unreadable mirror entry is a miss, not a crash
            text = produce()
            self.store(url, text)
            return _json_object(text, label)

    def post_text(self, url: str, *, label: str, retries: int = DEFAULT_RETRIES, **request: Any) -> str:
        """POST to *url* and return the body as text.

        *request* is passed to :meth:`httpx.Client.request` (``json=``,
        ``data=``, ``files=``). Never mirrored by itself: wrap it in
        :meth:`mirrored`, fingerprinted by the query, to mirror a POST.
        """
        return self._send("POST", url, label=label, retries=retries, **request).text

    def summary(self) -> str:
        """Requests made, how the pace moved and what the mirror saved, for the end-of-run log line."""
        mirror = self.cache.summary() if self.cache is not None else "off"
        pace = ""
        if self.pacer is not None:
            pacer = self.pacer
            pace = (
                f"pace {self.delay_s:.2f}s → {pacer.delay_s:.2f}s"
                f" (fastest {pacer.fastest_s:.2f}s, floor {pacer.floor_s:.2f}s, {pacer.backoffs} backoffs); "
            )
        skipped = f"{len(self.skipped)} skipped; " if self.skipped else ""
        return f"{self.requests} requests; {skipped}{pace}page mirror: {mirror}"


def parse_json_object(text: str) -> dict[str, Any] | None:
    """Decode *text* as a JSON object, or ``None`` if it is invalid JSON or not an object."""
    try:
        data: object = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    return cast(dict[str, Any], data)


def _json_object(text: str, label: str) -> dict[str, Any]:
    """*text* decoded as a JSON object; ``ValueError`` when it is anything else."""
    data = parse_json_object(text)
    if data is None:
        raise ValueError(f"{label}: expected a JSON object")
    return data
