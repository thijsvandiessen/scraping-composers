"""Adaptive pacing: the pause between requests follows how the server answers.

A fixed delay is either too slow for a host that could take far more or too fast
for one that is struggling. :class:`Pacer` adjusts the pause between a source's
requests from how the server answers: it backs off fast, comes back from a
backoff just as fast, and only creeps below the pace it started at.

* **Speeding up.** After ``streak`` clean responses in a row the pause shrinks.
  Above the pace the pacer started at (``start_s``), so while it recovers from
  a backoff, it halves, but never below ``start_s``: each streak undoes one
  doubling, so a pause at the 60 s ceiling is back to 1 s within about sixty
  clean responses. At or below ``start_s`` it drops by ``step_s`` per streak,
  never below ``floor_s``. The floor is the politeness limit, and by default it
  is the adapter's own delay, so a source only gets faster than it started when
  its adapter says how fast it may go.
* **Backing off.** A response that says the server is overloaded (429, 502, 503,
  504, a timeout, a dropped connection) doubles the pause, up to ``ceiling_s``,
  and the streak starts again. A ``Retry-After`` does not set the pace: it says
  when *that* request may be repeated, and :func:`~composer_http.call_with_retries`
  already waits that long before the retry. Made the steady pace, one 429 with
  ``Retry-After: 120`` held a Wikidata run at the 60 s ceiling for every later
  request.
* **Watching latency.** A response slower than twice the running average breaks
  the streak without changing the pause. A server under load slows down before
  it starts sending errors.

The pacer only keeps a number. It never sleeps and never reads a clock, so it
can be tested as a pure function of the events it is given.
"""

from __future__ import annotations

from dataclasses import dataclass, field

__all__ = ["DEFAULT_CEILING_S", "Pacer"]

#: The slowest a pacer backs off to unless the session says otherwise.
DEFAULT_CEILING_S = 60.0

#: Clean responses in a row before the pause shrinks.
DEFAULT_STREAK = 10

#: Weight of the newest response in the running latency average.
_LATENCY_WEIGHT = 0.2

#: A response this many times slower than the average breaks the streak.
_LATENCY_SPIKE = 2.0


@dataclass
class Pacer:
    """The current pause between one source's network requests.

    Built with :meth:`starting_at`. ``delay_s`` always stays within
    ``[floor_s, ceiling_s]``; ``start_s`` is the pause it was built with.
    """

    floor_s: float
    ceiling_s: float
    delay_s: float
    step_s: float
    streak: int = DEFAULT_STREAK
    #: The fastest pause reached, and how often the pacer backed off: the run's summary.
    fastest_s: float = field(init=False)
    start_s: float = field(init=False)
    backoffs: int = field(default=0, init=False)
    _clean: int = field(default=0, init=False)
    _latency_s: float | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        if not 0 <= self.floor_s <= self.ceiling_s:
            raise ValueError(f"pacer needs 0 <= floor ({self.floor_s}) <= ceiling ({self.ceiling_s})")
        self.delay_s = min(max(self.delay_s, self.floor_s), self.ceiling_s)
        self.fastest_s = self.start_s = self.delay_s

    @classmethod
    def starting_at(
        cls, delay_s: float, *, floor_s: float | None = None, ceiling_s: float | None = None
    ) -> Pacer:
        """A pacer that starts at *delay_s* and never goes below *floor_s*.

        *floor_s* defaults to *delay_s*: without a floor of its own, a source can
        only slow down, and recovers to *delay_s* after it did. Each step is a
        tenth of *delay_s*; a pace that backed off halves its way back to
        *delay_s* (see the module docstring).
        """
        floor = delay_s if floor_s is None else min(floor_s, delay_s)
        ceiling = max(DEFAULT_CEILING_S, delay_s) if ceiling_s is None else max(ceiling_s, delay_s)
        return cls(floor_s=floor, ceiling_s=ceiling, delay_s=delay_s, step_s=delay_s / 10)

    def on_success(self, latency_s: float) -> None:
        """A clean response that took *latency_s* seconds."""
        average = self._latency_s
        self._latency_s = latency_s if average is None else average + _LATENCY_WEIGHT * (latency_s - average)
        if average is not None and average > 0 and latency_s > _LATENCY_SPIKE * average:
            self._clean = 0
            return
        self._clean += 1
        if self._clean >= self.streak:
            self._clean = 0
            if self.delay_s > self.start_s:
                self.delay_s = max(self.start_s, self.delay_s / 2)
            else:
                self.delay_s = max(self.floor_s, self.delay_s - self.step_s)
            self.fastest_s = min(self.fastest_s, self.delay_s)

    def on_pushback(self) -> None:
        """The server said it is overloaded: double the pause.

        Takes no ``Retry-After``: that is a one-off wait for the retried
        request, which :func:`~composer_http.call_with_retries` already sleeps.
        """
        self._clean = 0
        self.backoffs += 1
        self.delay_s = min(self.ceiling_s, max(self.delay_s * 2, self.floor_s))
