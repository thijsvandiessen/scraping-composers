"""Tests for the adaptive pacer: back off fast, recover fast, creep below the start, stay in bounds."""

from __future__ import annotations

import math

import pytest
from composer_http import Pacer
from hypothesis import example, given
from hypothesis import strategies as st


def _clean(pacer: Pacer, n: int, latency_s: float = 0.2) -> None:
    for _ in range(n):
        pacer.on_success(latency_s)


def test_without_a_floor_the_pacer_never_speeds_up() -> None:
    pacer = Pacer.starting_at(0.5)
    _clean(pacer, 500)
    assert pacer.delay_s == 0.5


def test_a_streak_of_clean_responses_shortens_the_pause_by_one_step() -> None:
    pacer = Pacer.starting_at(1.0, floor_s=0.0)
    _clean(pacer, 9)
    assert pacer.delay_s == 1.0
    _clean(pacer, 1)
    assert pacer.delay_s == pytest.approx(0.9)


def test_the_pause_stops_at_the_floor() -> None:
    pacer = Pacer.starting_at(0.5, floor_s=0.1)
    _clean(pacer, 1000)
    assert pacer.delay_s == pytest.approx(0.1)
    assert pacer.fastest_s == pytest.approx(0.1)


def test_pushback_doubles_the_pause_and_restarts_the_streak() -> None:
    pacer = Pacer.starting_at(1.0, floor_s=0.0)
    _clean(pacer, 9)
    pacer.on_pushback()
    assert pacer.delay_s == 2.0
    assert pacer.backoffs == 1
    _clean(pacer, 9)
    assert pacer.delay_s == 2.0  # the nine clean responses before the pushback no longer count


def test_without_a_floor_the_pacer_recovers_its_delay_after_a_backoff() -> None:
    pacer = Pacer.starting_at(0.5)
    for _ in range(3):
        pacer.on_pushback()
    assert pacer.delay_s == 4.0
    _clean(pacer, 1000)
    assert pacer.delay_s == pytest.approx(0.5)


def test_pushback_stops_at_the_ceiling() -> None:
    pacer = Pacer.starting_at(1.0, ceiling_s=5.0)
    for _ in range(10):
        pacer.on_pushback()
    assert pacer.delay_s == 5.0


def test_a_backed_off_pause_halves_back_to_its_start_then_creeps() -> None:
    pacer = Pacer.starting_at(1.0, floor_s=0.5)
    pacer.on_pushback()
    pacer.on_pushback()
    assert pacer.delay_s == 4.0
    _clean(pacer, 10)
    assert pacer.delay_s == 2.0
    _clean(pacer, 10)
    assert pacer.delay_s == 1.0  # back at the start, not below it
    _clean(pacer, 10)
    assert pacer.delay_s == pytest.approx(0.9)  # below the start: one step per streak


def test_a_pause_at_the_ceiling_recovers_in_tens_of_responses_not_thousands() -> None:
    """The live Wikidata run: a 1 s pace pushed to the 60 s ceiling took ~5,900
    clean responses to recover by one 0.1 s step per streak, more than the whole
    ~1,200-request run. Halving per streak gets it back in sixty."""
    pacer = Pacer.starting_at(1.0)
    while pacer.delay_s < pacer.ceiling_s:
        pacer.on_pushback()
    assert pacer.delay_s == 60.0
    _clean(pacer, 50)
    assert pacer.delay_s < 2.0
    _clean(pacer, 10)
    assert pacer.delay_s == 1.0


def test_a_latency_spike_breaks_the_streak_without_slowing_down() -> None:
    pacer = Pacer.starting_at(1.0, floor_s=0.0)
    _clean(pacer, 9, latency_s=0.2)
    pacer.on_success(1.0)  # five times the average: the server is straining
    assert pacer.delay_s == 1.0
    _clean(pacer, 9, latency_s=0.2)
    assert pacer.delay_s == 1.0
    _clean(pacer, 1, latency_s=0.2)
    assert pacer.delay_s == pytest.approx(0.9)


def test_a_floor_above_the_start_delay_is_lowered_to_it() -> None:
    assert Pacer.starting_at(0.5, floor_s=2.0).floor_s == 0.5


def test_a_floor_above_the_ceiling_is_refused() -> None:
    with pytest.raises(ValueError, match="floor"):
        Pacer(floor_s=2.0, ceiling_s=1.0, delay_s=1.0, step_s=0.1)


_events = st.lists(
    st.one_of(
        st.tuples(st.just("ok"), st.floats(min_value=0.0, max_value=60.0)),
        st.just(("push", None)),
    ),
    max_size=300,
)


@given(
    start=st.floats(min_value=0.01, max_value=10.0),
    floor=st.one_of(st.none(), st.floats(min_value=0.0, max_value=10.0)),
    events=_events,
)
def test_the_pause_always_stays_within_its_bounds(
    start: float, floor: float | None, events: list[tuple[str, float | None]]
) -> None:
    pacer = Pacer.starting_at(start, floor_s=floor)
    for kind, value in events:
        if kind == "ok":
            assert value is not None
            pacer.on_success(value)
        else:
            pacer.on_pushback()
        assert pacer.floor_s <= pacer.delay_s <= pacer.ceiling_s
        assert pacer.floor_s <= pacer.fastest_s <= start
    assert pacer.floor_s >= (start if floor is None else min(floor, start))


#: A pacer as an adapter configures one: a start delay and, half the time, a floor below it.
_starts = st.floats(min_value=0.05, max_value=10.0)
_floors = st.one_of(st.none(), st.floats(min_value=0.0, max_value=10.0))
_latencies = st.floats(min_value=0.0, max_value=60.0)


def _replay(pacer: Pacer, events: list[tuple[str, float | None]]) -> None:
    for kind, value in events:
        if kind == "ok":
            assert value is not None
            pacer.on_success(value)
        else:
            pacer.on_pushback()


@given(start=_starts, floor=_floors, events=_events, latency=_latencies)
def test_a_clean_response_never_slows_the_pace(
    start: float, floor: float | None, events: list[tuple[str, float | None]], latency: float
) -> None:
    pacer = Pacer.starting_at(start, floor_s=floor)
    _replay(pacer, events)
    before = pacer.delay_s
    pacer.on_success(latency)
    assert pacer.delay_s <= before


@given(start=_starts, floor=_floors, events=_events)
def test_pushback_doubles_the_pace_up_to_the_ceiling(
    start: float, floor: float | None, events: list[tuple[str, float | None]]
) -> None:
    pacer = Pacer.starting_at(start, floor_s=floor)
    _replay(pacer, events)
    before = pacer.delay_s
    pacer.on_pushback()
    assert pacer.delay_s == min(pacer.ceiling_s, max(before * 2, pacer.floor_s))


@given(
    start=_starts,
    floor_share=st.floats(min_value=0.0, max_value=0.9),
    # a steady host (no spike: 0.25 < 2 x 0.15), so streaks complete and the pace really moves
    latencies=st.lists(st.floats(min_value=0.15, max_value=0.25), max_size=300),
)
def test_the_pace_speeds_up_by_at_most_one_step_per_streak(
    start: float, floor_share: float, latencies: list[float]
) -> None:
    """The politeness promise: below its start, ``n`` responses buy at most
    ``n // streak`` steps of speed, each at most ``step_s``, so even a fast host
    is approached gradually."""
    pacer = Pacer.starting_at(start, floor_s=start * floor_share)
    speedups = 0
    for latency in latencies:
        before = pacer.delay_s
        pacer.on_success(latency)
        if pacer.delay_s < before:
            speedups += 1
            assert before - pacer.delay_s <= pacer.step_s * (1 + 1e-9)
    assert speedups <= len(latencies) // pacer.streak


@given(start=_starts, floor=_floors, events=_events)
@example(start=0.5, floor=None, events=[("push", None)] * 3)  # Bärenreiter, live: stuck at 4s (fixed)
def test_a_steady_clean_host_always_brings_the_pace_back_to_the_floor(
    start: float, floor: float | None, events: list[tuple[str, float | None]]
) -> None:
    """No backoff is permanent: after any history, enough clean responses at a
    steady latency recover the floor: one streak per doubling to undo, then one
    per step from the start down to the floor."""
    pacer = Pacer.starting_at(start, floor_s=floor)
    _replay(pacer, events)
    halvings = math.ceil(math.log2(pacer.delay_s / start)) if pacer.delay_s > start else 0
    steps = int((min(pacer.delay_s, start) - pacer.floor_s) / pacer.step_s) + 2
    needed = pacer.streak * (halvings + steps)
    for _ in range(needed):
        pacer.on_success(0.2)
    assert pacer.delay_s == pytest.approx(pacer.floor_s)
