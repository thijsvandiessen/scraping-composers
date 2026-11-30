"""Performer credits (``performs_as``) folded onto canonical instruments and families."""

from __future__ import annotations

import pytest
from composer_schema import instruments
from composer_schema.instruments import (
    FAMILY,
    canonical_instrument,
    family_of,
    instruments_in,
    known_instruments,
)
from hypothesis import given
from hypothesis import strategies as st

KNOWN = sorted(known_instruments())


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("Piano", "piano"),
        ("PIANO", "piano"),
        ("Klavier", "piano"),
        ("viool", "violin"),
        ("Altviool", "viola"),
        ("Sopraan", "soprano"),
        ("Mezzosopraan", "mezzo-soprano"),
        ("Hobo", "oboe"),
        ("Fagot", "bassoon"),
        ("Klavecimbel", "harpsichord"),
        ("cembalo", "harpsichord"),
        ("Englischhorn", "english horn"),
        ("cor anglais", "english horn"),
        ("Baßklarinette", "bass clarinet"),
        ("Oboe d amore", "oboe d'amore"),
        ("counter-tenor", "countertenor"),
        ("Pauken", "timpani"),
        ("vocals", "voice"),
        ("Gesang", "voice"),
        ("boy soprano", "soprano"),
        ("alto (boy)", "alto"),
        ("harpsichord continuo", "harpsichord"),
        ("solo violin", "violin"),
    ],
)
def test_a_credit_folds_onto_its_canonical_instrument(raw: str, canonical: str) -> None:
    assert canonical_instrument(raw) == canonical


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("Baroque Oboe", "baroque oboe"),
        ("Traverso", "baroque flute"),
        ("Hammerklavier", "fortepiano"),
        ("Bass viol", "viola da gamba"),
        ("Natural horn", "natural horn"),
        ("Sackbut", "sackbut"),
        ("Chitarrone", "theorbo"),
        ("Uilleann pipes", "uilleann pipes"),
    ],
)
def test_a_period_or_traditional_instrument_is_its_own(raw: str, canonical: str) -> None:
    assert canonical_instrument(raw) == canonical


@pytest.mark.parametrize(
    "raw",
    [
        "Dancer",
        "Narrator",
        "Sprecher",
        "producer",
        "conductor",
        "Orchestra",
        "Choir",
        "chorus",
        "string quartet",
        "piano trio",
        "continuo",
        "strings",
        "",
        "   ",
        "kazoo-ish noises",
    ],
)
def test_what_plays_no_instrument_is_none(raw: str) -> None:
    """Roles, ensembles, parts and unknown words: nothing is guessed."""
    assert canonical_instrument(raw) is None
    assert instruments_in(raw) == ()


def test_a_credit_for_two_instruments_names_both() -> None:
    assert canonical_instrument("flute/piccolo") is None
    assert instruments_in("flute/piccolo") == ("flute", "piccolo")
    assert instruments_in("conductor and piano soloist") == ("piano",)
    assert instruments_in("Dirigent und Violinsolist") == ("violin",)
    assert instruments_in("Violin") == ("violin",)


def test_bass_is_the_voice() -> None:
    assert canonical_instrument("Bass") == "bass"
    assert canonical_instrument("bas") == "bass"
    assert canonical_instrument("double bass") == "double bass"
    assert canonical_instrument("contrabas") == "double bass"


def test_modern_doublings_fold_into_their_family() -> None:
    assert family_of("english horn") == "oboe"
    assert family_of("oboe d'amore") == "oboe"
    assert family_of("piccolo") == "flute"
    assert family_of("alto flute") == "flute"
    assert family_of("bass clarinet") == "clarinet"
    assert family_of("e-flat clarinet") == "clarinet"
    assert family_of("vienna horn") == "horn"
    assert family_of("oboe") == "oboe"


def test_a_period_instrument_does_not_fold_into_the_modern_one() -> None:
    for period, modern in [
        ("baroque oboe", "oboe"),
        ("baroque flute", "flute"),
        ("fortepiano", "piano"),
        ("natural horn", "horn"),
        ("sackbut", "trombone"),
        ("baroque violin", "violin"),
        ("viola da gamba", "cello"),
    ]:
        assert family_of(period) == period
        assert family_of(period) != modern
    # period instruments of one tradition do share a family
    assert family_of("theorbo") == "lute"
    assert family_of("treble viol") == "viola da gamba"


def test_every_family_member_and_family_is_a_known_instrument() -> None:
    assert set(FAMILY) <= known_instruments()
    assert set(FAMILY.values()) <= known_instruments()


def test_no_spelling_names_two_instruments() -> None:
    """The spellings table is inverted into one dict; a spelling listed under
    two instruments would silently keep the last ("violist" is a viola player
    in English and a violinist in Dutch, so it is listed under neither)."""
    seen: dict[str, str] = {}
    for canonical, spellings in instruments._CREDITS.items():  # pyright: ignore[reportPrivateUsage]
        for spelling in (canonical, *spellings):
            key = instruments._key(spelling)  # pyright: ignore[reportPrivateUsage]
            assert seen.setdefault(key, canonical) == canonical, (spelling, seen[key], canonical)


@given(st.sampled_from(KNOWN))
def test_a_canonical_name_is_its_own_canonical(name: str) -> None:
    assert canonical_instrument(name) == name
    assert instruments_in(name) == (name,)


@given(st.sampled_from(KNOWN))
def test_the_family_of_a_family_is_itself(name: str) -> None:
    assert family_of(family_of(name)) == family_of(name)


@given(st.text(max_size=40))
def test_canonical_is_idempotent_on_any_text(raw: str) -> None:
    found = canonical_instrument(raw)
    assert found is None or canonical_instrument(found) == found
    assert all(canonical_instrument(name) == name for name in instruments_in(raw))


@given(st.sampled_from(KNOWN))
def test_case_and_padding_never_change_the_instrument(name: str) -> None:
    for spelling in (name.upper(), name.title(), f"  {name} "):
        assert canonical_instrument(spelling) == name
