"""Property tests for the hand-written text and date parsers in this package.

A scraped page is arbitrary text, so the first property of every parser here is
that it returns rather than raises. The rest pin down what the module docstrings
promise: rendered text is stable under a second pass, an empty fragment yields an
empty result, and a parser that reports a value reports one of the shape it
documents.

These go through the same fixtures-free entry points the adapters use; a crash
found here is a crash a page could have caused in production.
"""

from __future__ import annotations

from composer_scrapers.baerenreiter import instrumentation as baerenreiter_instrumentation
from composer_scrapers.harmoniamundi import contents as harmoniamundi_contents
from composer_scrapers.harmoniamundi import text as harmoniamundi_text
from composer_scrapers.roh import text as roh_text
from composer_scrapers.wienerphil import performances as wienerphil_performances
from hypothesis import given, settings
from hypothesis import strategies as st

# `text(max_size=40)` still reaches the tag/entity/line-break shapes the parsers
# branch on, without spending minutes shrinking large unicode fragments.
FRAGMENT = st.text(max_size=40)
SETTINGS = settings(max_examples=100, deadline=None)


# --- shared text contract ----------------------------------------------------


@SETTINGS
@given(FRAGMENT)
def test_rendered_text_is_stable_under_a_second_pass(fragment: str) -> None:
    for module in (roh_text, harmoniamundi_text):
        once = module.text(fragment)
        assert isinstance(once, str)
        assert once == module.text(once)
        assert once == once.strip()
        assert "  " not in once


@SETTINGS
@given(FRAGMENT)
def test_lines_are_the_non_empty_rendered_parts(fragment: str) -> None:
    for module in (roh_text, harmoniamundi_text):
        parts = module.lines(fragment)
        assert isinstance(parts, list)
        assert all(isinstance(part, str) and part for part in parts)
        assert all(part == module.text(part) for part in parts)


# --- roh ---------------------------------------------------------------------


@SETTINGS
@given(FRAGMENT)
def test_label_is_trimmed_text_without_its_trailing_colon(fragment: str) -> None:
    key = roh_text.label(fragment)
    assert key == roh_text.text(fragment).rstrip(":").strip()
    assert not key.endswith(":")


@SETTINGS
@given(FRAGMENT)
def test_credit_splits_a_name_from_an_optional_note(fragment: str) -> None:
    name, note = roh_text.credit(fragment)
    assert isinstance(name, str)
    assert note is None or (isinstance(note, str) and note)
    # The name is one rendered line, never the whole cell.
    assert "\n" not in name


@SETTINGS
@given(FRAGMENT)
def test_table_readers_return_fragments_or_none(fragment: str) -> None:
    for found in roh_text.tables(fragment):
        assert isinstance(found, str)
    first = roh_text.table(fragment)
    assert first is None or isinstance(first, str)
    for cells in roh_text.rows(fragment):
        assert all(isinstance(cell, str) for cell in cells)
    for label, value in roh_text.pairs(fragment):
        assert isinstance(label, str) and isinstance(value, str)
    assert isinstance(roh_text.title(fragment), str)


@SETTINGS
@given(FRAGMENT, st.sampled_from(["work", "production", "performance"]))
def test_genre_reads_a_heading_or_says_there_is_none(fragment: str, kind: str) -> None:
    genre = roh_text.genre(fragment, kind)
    assert genre is None or (isinstance(genre, str) and genre)


# --- baerenreiter instrumentation -------------------------------------------


@SETTINGS
@given(FRAGMENT)
def test_instrumentation_readers_never_raise(stated: str) -> None:
    assert isinstance(baerenreiter_instrumentation.split_parts(stated), list)
    assert all(isinstance(part, str) and part for part in baerenreiter_instrumentation.split_parts(stated))
    baerenreiter_instrumentation.parse_part(stated)
    baerenreiter_instrumentation.parse_detail(stated)
    assert isinstance(baerenreiter_instrumentation.scoring_categories(stated), tuple)
    section = baerenreiter_instrumentation.string_section(stated)
    assert section is None or all(count > 0 for count in section.values())


# --- wienerphil -------------------------------------------------------------


@SETTINGS
@given(FRAGMENT)
def test_concert_reading_never_raises_on_an_unknown_page(fragment: str) -> None:
    # No known titles: every slot is read as a new work, which is the widest path.
    found = list(wienerphil_performances.concerts(fragment, frozenset()))
    assert all(concert.date for concert in found)


@SETTINGS
@given(FRAGMENT, FRAGMENT)
def test_programme_reading_never_raises(composers: str, works: str) -> None:
    pairs = wienerphil_performances.programme(composers, works, frozenset())
    assert all(isinstance(title, str) for _, title in pairs)


# --- harmoniamundi contents --------------------------------------------------


@SETTINGS
@given(FRAGMENT)
def test_contents_reading_never_raises(fragment: str) -> None:
    blocks = harmoniamundi_contents.parse_contents(fragment)
    assert isinstance(blocks, tuple)
    assert all(block.composer is None or isinstance(block.composer, str) for block in blocks)
