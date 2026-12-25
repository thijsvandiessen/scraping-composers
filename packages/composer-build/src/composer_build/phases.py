"""Wall-clock timing for the named phases of a build."""

from __future__ import annotations

import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field


@dataclass
class Phases:
    """Wall-clock seconds per named phase of a build, in the order they started.

    A phase that raises is timed too, so a failed build's manifest shows how far
    it got and how long the phase it died in ran. A name used twice adds up.
    """

    seconds: dict[str, float] = field(default_factory=dict[str, float])

    @contextmanager
    def phase(self, name: str) -> Generator[None]:
        started = time.perf_counter()
        try:
            yield
        finally:
            elapsed = time.perf_counter() - started
            self.seconds[name] = round(self.seconds.get(name, 0.0) + elapsed, 3)


@contextmanager
def timed(phases: Phases | None, name: str) -> Generator[None]:
    """:meth:`Phases.phase` when timing is wanted, a no-op otherwise."""
    if phases is None:
        yield
    else:
        with phases.phase(name):
            yield
