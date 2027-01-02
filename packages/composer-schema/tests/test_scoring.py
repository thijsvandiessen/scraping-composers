"""Reading a catalogue's one scoring field, whichever form it is written in."""

import pytest
from composer_schema.scoring import Scoring, read_scoring


@pytest.mark.parametrize(
    "text,expected",
    [
        ("piano", Scoring(("piano",))),
        ("Violin and Piano", Scoring(("violin and piano", "violin", "piano"))),
        ("String Quartet", Scoring(("string quartet",), ("violin", "viola", "cello"))),
        ("voice, piano", Scoring(("voice", "piano"))),
        ("mixed chorus; orchestra", Scoring(("mixed choir", "orchestra"))),
        ("2 violins, viola, cello", Scoring(("violin", "viola", "cello"))),
        ("Two Flutes", Scoring(("flute",))),
        ("2 pianos", Scoring(("two pianos", "piano"))),  # a scoring of its own, not a count
        ("5 voices (SSATB)", Scoring(("voice",))),
        ("mixed chorus (SATB), organ", Scoring(("mixed choir", "organ"))),
        ("Vocal soloists, Male Chorus (TTBB), Orchestra", Scoring(("soloists", "male choir", "orchestra"))),
        ("clarinet (in B♭), piano (arranged)", Scoring(("clarinet", "piano"))),
        ("soprano, string quartet", Scoring(("soprano", "string quartet"), ("violin", "viola", "cello"))),
    ],
)
def test_phrases_and_short_lists_say_what_the_work_is_for(text: str, expected: Scoring) -> None:
    assert read_scoring(text) == expected


def test_shorthand_is_for_orchestra_and_includes_its_instruments() -> None:
    read = read_scoring("2(II=picc).2.2.2 - 4.2.0.0 - timp - str")
    assert read.written_for == ("orchestra",)
    assert read.includes == (
        "flute", "piccolo", "oboe", "clarinet", "bassoon", "horn", "trumpet", "timpani", "strings",
    )  # fmt: skip


@pytest.mark.parametrize(
    "text",
    [
        "",
        ",",
        "flute, nyckelharpa",  # one part unread: the work is for more than a flute
        "flute, strings",  # an orchestra's section, so a list of parts
        "flute, oboe, clarinet, horn, bassoon",  # too many to tell forces from parts
        "piano or harpsichord",
        "flute (or violin), piano",
        "4 instruments",
        "2 flutes, strings",
        "violin (ad lib)",  # not known to change nothing
    ],
)
def test_what_cannot_be_read_whole_says_nothing(text: str) -> None:
    assert read_scoring(text) == Scoring()
