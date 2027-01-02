"""What a stated scoring says a work is for, and which instruments it includes.

:mod:`.instrumentation` reads a phrase ("violin and piano") and :mod:`.shorthand`
an orchestral notation ("2.2.2.2 - 4.2.3.1 - timp - str"). A catalogue's one
scoring field holds either, or a short list ("voice, piano"), so
:func:`read_scoring` tries them in turn and gives both answers in the terms the
claims use: ``written_for`` and ``includes_instrument``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .instrumentation import SECTIONS, category_for, members_of, parse_instrumentation
from .shorthand import parse_shorthand

#: The most forces a list may name and still be read as what the work is for. A
#: song's "voice, piano" passes; a symphony's list of parts does not.
MAX_FORCES = 4

_LIST = re.compile(r"\s*[,;]\s*")
#: What a parenthetical adds without changing who plays: a choir's voices
#: ("(SATB)", "(SSA/TB)"), "(arranged)" or an instrument's pitch. Not "(or
#: harpsichord)": that work is for more than the first instrument.
_QUALIFIER = re.compile(r"\s*\((?:[SMATB/.\s]+|arranged|arr\.?|in [A-H][b♭#♯]?)\)")
_COUNTED = re.compile(r"^(?:\d{1,2}|two|three|four|five|six|eight)\s+(.+)$", re.I)


@dataclass(frozen=True)
class Scoring:
    """What a work is for, and the instruments it includes besides."""

    written_for: tuple[str, ...] = ()
    includes: tuple[str, ...] = ()


def _forces(part: str) -> tuple[str, ...]:
    """What one part of a scoring names: "violin and piano", "2 violins",
    "mixed chorus (SATB)". How many there are is not a claim, so it is dropped."""
    plain = _QUALIFIER.sub("", part).strip()
    if read := parse_instrumentation(plain):
        return read
    if (counted := _COUNTED.match(plain)) is None:
        return ()
    players = counted.group(1)
    singular = (players, players.removesuffix("s"), players.removesuffix("es"))
    return next(((name,) for word in singular if (name := category_for(word))), ())


def _listed(text: str) -> tuple[str, ...]:
    """The forces of a short list, or nothing.

    All or nothing, as for "violin and piano": a list with one part the tables
    don't know, or one naming an orchestra's section ("flute, strings"), would
    say the work is for less than it is.
    """
    parts = _LIST.split(text.strip())
    if not 2 <= len(parts) <= MAX_FORCES:
        return ()
    read = [_forces(part) for part in parts]
    if not all(read) or any(name in SECTIONS for forces in read for name in forces):
        return ()
    return tuple(dict.fromkeys(name for forces in read for name in forces))


def read_scoring(text: str) -> Scoring:
    """What *text* says; empty when it is in no form the tables read, in which
    case the caller still has the text itself to keep."""
    if (shorthand := parse_shorthand(text)) is not None:
        # Four wind desks and strings: whoever else plays, the work is for orchestra.
        return Scoring(("orchestra",), shorthand.instruments)
    written_for = _forces(text) or _listed(text)
    return Scoring(written_for, members_of(written_for))
