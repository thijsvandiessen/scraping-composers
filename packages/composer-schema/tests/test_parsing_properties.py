"""Property-based tests for the parsers and text helpers: invariants that hold
for any input, not only the examples the other test files spell out.

The parsers run over whatever a scraped page holds, so the first property of
each is that it never raises; the rest pin down the promises their docstrings
make (order independence, round trips, idempotence).
"""

from __future__ import annotations

import random

from composer_schema.catalogues import (
    MAX_RANGE,
    catalogue_members,
    find_catalogues,
    is_catalogue_set,
    normalize_catalogue,
    parse_catalogue,
)
from composer_schema.instrumentation import CATEGORIES, CONTAINS, category_for, parse_instrumentation
from composer_schema.premiere import date_parts, supersedes
from composer_schema.shorthand import parse_shorthand
from composer_schema.text import collapse_ws, distinct_ci, strip_diacritics
from hypothesis import example, given
from hypothesis import strategies as st

# --- text helpers ------------------------------------------------------------


@given(st.text())
def test_strip_diacritics_is_idempotent(text: str) -> None:
    once = strip_diacritics(text)
    assert strip_diacritics(once) == once


@given(st.text())
def test_collapse_ws_leaves_single_inner_spaces(text: str) -> None:
    collapsed = collapse_ws(text)
    assert collapse_ws(collapsed) == collapsed
    assert collapsed == collapsed.strip()
    assert "  " not in collapsed
    assert collapsed.split() == text.split()


@given(st.lists(st.text(alphabet="aAbBéÉß ", max_size=4)))
def test_distinct_ci_keeps_the_first_of_each_casefolded_value(values: list[str]) -> None:
    out = distinct_ci(values)
    keys = [v.casefold() for v in out]
    assert len(keys) == len(set(keys))
    assert set(keys) == {v.casefold() for v in values}
    # the first spelling seen wins, in first-seen order
    assert out == [v for i, v in enumerate(values) if v.casefold() not in {w.casefold() for w in values[:i]}]
    assert distinct_ci(out) == out


# --- premiere dates ----------------------------------------------------------

_dates = st.one_of(
    st.integers(-500, 2100).map(str),
    st.builds("{:04d}-{:02d}".format, st.integers(1, 2100), st.integers(1, 12)),
    st.builds("{:04d}-{:02d}-{:02d}".format, st.integers(1, 2100), st.integers(1, 12), st.integers(1, 28)),
    st.text(max_size=12),  # junk a source may state
)


def _settle(dates: list[str]) -> tuple[int, ...] | None:
    """The premiere a stream of stated dates ends on, as ingest folds them."""
    current: str | None = None
    for date in dates:
        if supersedes(date, current):
            current = date
    return date_parts(current) if current is not None else None


@given(st.text())
def test_date_parts_never_raises(text: str) -> None:
    parts = date_parts(text)
    assert parts is None or 1 <= len(parts) <= 3


@given(st.lists(_dates, max_size=6), st.randoms(use_true_random=False))
@example(["1824", "1824-05-07", "1823"], random.Random(0))
def test_supersedes_settles_on_one_date_whatever_the_order(dates: list[str], rnd: random.Random) -> None:
    """The docstring's promise: rebuilding from bronze settles on the same
    date, whichever order the sources arrive in. (Compared as date parts:
    ``"0800"`` and ``"800"`` are one date, and the first spelling stays.)"""
    shuffled = list(dates)
    rnd.shuffle(shuffled)
    assert _settle(dates) == _settle(shuffled)


@given(_dates, _dates)
def test_supersedes_is_a_strict_order(a: str, b: str) -> None:
    assert not supersedes(a, a)
    assert not (supersedes(a, b) and supersedes(b, a))


# --- catalogue numbers -------------------------------------------------------

_PREFIXES = ("BWV", "K.", "KV", "Hob.", "HWV", "RV", "WoO", "D", "Op.", "TWV", "SWV", "Wq", "L", "S", "B")
_catalogue_text = st.builds(
    "{}{}{}".format,
    st.sampled_from(_PREFIXES),
    st.sampled_from(["", " ", ".", ". "]),
    st.from_regex(r"(?:[IVX]{1,4}[:.])?\d{1,4}[a-c]?(?:(?:-|, ?)\d{1,4})?", fullmatch=True),
)
_composers = st.sampled_from(
    [None, "Bach, Johann Sebastian", "Mozart, Wolfgang Amadeus", "Schubert, Franz", "Haydn, Joseph"]
)


@given(st.text(), _composers)
def test_parse_catalogue_never_raises(text: str, composer: str | None) -> None:
    parse_catalogue(text, composer)


@given(st.lists(st.one_of(_catalogue_text, st.text(max_size=8)), max_size=4).map(" ".join), _composers)
def test_found_references_lie_in_the_text_in_order(text: str, composer: str | None) -> None:
    refs = find_catalogues(text, composer)
    end = 0
    for ref in refs:
        start, stop = ref.span
        assert end <= start < stop <= len(text)
        assert text[start:stop].strip()
        end = stop
    # every value find_catalogues reports, parse_catalogue reports too
    assert {(r.scheme, r.value) for r in refs} <= parse_catalogue(text, composer)


@given(_catalogue_text, _composers)
def test_parse_catalogue_ignores_case(text: str, composer: str | None) -> None:
    assert parse_catalogue(text.lower(), composer) == parse_catalogue(text.upper(), composer)


@given(st.integers(1, 5000), st.integers(1, MAX_RANGE), st.sampled_from(["-", "–", " - "]))
def test_a_range_holds_every_number_it_spans(start: int, width: int, dash: str) -> None:
    ((scheme, value),) = normalize_catalogue("BWV", f"{start}{dash}{start + width}")
    assert scheme == "BWV"
    assert is_catalogue_set(value)
    assert catalogue_members(value) == {str(n) for n in range(start, start + width + 1)}


@given(
    st.integers(100, 700).flatmap(lambda low: st.lists(st.integers(low, 2 * low - 1), min_size=1, max_size=6))
)
def test_a_list_is_one_set_whatever_order_it_is_written_in(numbers: list[int]) -> None:
    """Numbers within a factor of two of each other are all sibling works,
    so the order a source lists them in can't change the set."""
    written = [", ".join(map(str, numbers)), ", ".join(map(str, sorted(numbers, reverse=True)))]
    values = [normalize_catalogue("BWV", w) for w in written]
    assert values[0] == values[1]
    if values[0]:
        ((_, value),) = values[0]
        assert catalogue_members(value) == {str(n) for n in numbers}
        assert is_catalogue_set(value) == (len(set(numbers)) > 1)


# --- scoring -----------------------------------------------------------------

_KNOWN = set(CATEGORIES) | {name for names in CONTAINS.values() for name in names}
_spellings = st.sampled_from(sorted({s for c, ss in CATEGORIES.items() for s in (c, *ss)}))
_scoring = st.lists(
    st.one_of(_spellings, st.sampled_from(["and", "und", "&", "with", "for", "solo", ",", "the"])),
    min_size=1,
    max_size=5,
).map(" ".join)


@given(st.one_of(st.text(), _scoring))
def test_parse_instrumentation_names_only_known_categories(raw: str) -> None:
    found = parse_instrumentation(raw)
    assert len(found) == len(set(found))
    assert set(found) <= _KNOWN


@given(_spellings)
def test_a_spelling_leads_with_its_own_category(spelling: str) -> None:
    category = category_for(spelling)
    assert category is not None
    assert parse_instrumentation(spelling)[0] == category
    assert parse_instrumentation(f"  {spelling.upper()} solo ") == parse_instrumentation(spelling)


_shorthand = st.lists(
    st.one_of(
        st.from_regex(r"\d(?:\.\d){3}", fullmatch=True),
        st.sampled_from(
            ["timp", "perc(3)", "2hp", "pf", "cel", "str", "strings[5]", "Str", "+afl", "Dcl(=Ebcl)"]
        ),
        st.text(alphabet="0123456789.-+()=[]abcdefhlmnoprst ", max_size=10),
    ),
    max_size=6,
).map(" - ".join)


@given(st.one_of(st.text(), _shorthand))
@example("2.2.2.2 - 4.2.3.1 - timp - str")
def test_shorthand_counts_only_what_it_names(raw: str) -> None:
    parsed = parse_shorthand(raw)
    if parsed is None:
        return
    assert set(parsed.counts) <= set(parsed.instruments)
    assert all(players > 0 for players in parsed.counts.values())
    assert set(parsed.instruments) <= _KNOWN
