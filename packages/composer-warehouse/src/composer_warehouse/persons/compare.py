"""Turn a pair of person profiles into a discrete comparison vector.

Fellegi-Sunter needs each pair reduced to a handful of *ordinal levels* — one
per comparison column — whose match/non-match likelihoods can be estimated.
Nothing here decides anything; it only describes how two records agree, and
:mod:`fellegi_sunter` supplies the weights.

The given-name column is where the old scorer was wrong (#173). It compared
initials *instead of* the spelled-out names, so ``Jules`` and ``Jochen`` both
reduced to ``("j",)`` and agreed. The fix is representational: given names are
aligned position-wise, and a position only counts as abbreviated when one side
actually *is* an abbreviation. Two spelled-out tokens must be equal.
"""

from __future__ import annotations

import re
from dataclasses import replace
from enum import IntEnum
from functools import cache

from .extract import PersonName


class GivenLevel(IntEnum):
    """How two given-name sequences agree, weakest to strongest."""

    CONFLICT = 0
    """At least one aligned position disagrees ("Jules" vs "Jochen")."""

    BOTH_SURNAME_ONLY = 1
    """Neither side has a given name ("Mozart" vs "Mozart")."""

    ONE_SURNAME_ONLY = 2
    """One side is a bare surname, the other has given names ("Mozart" vs
    "Mozart, Wolfgang Amadeus").

    Not a null level (#202). It used to share a single zero-weight ``ABSENT``
    level with the both-bare case, which left a bare surname's pairs at the
    prior whatever the corpus said about them. Nothing on the bare side can
    contradict the other, but nothing picks one namesake over another either,
    so what this level is worth — and what a pair landing on it is allowed to
    become — is measured, not assumed: see ``MODEL.md``."""

    INITIALS = 3
    """Every aligned position is compatible, at least one via an
    abbreviation ("J. S." vs "Johann Sebastian")."""

    PREFIX = 4
    """Every aligned position is spelled out and equal, but one side carries
    extra given names ("Johann" vs "Johann Sebastian")."""

    EXACT = 5
    """Identical given-name sequences, all spelled out."""


SURNAME_ONLY = frozenset({GivenLevel.BOTH_SURNAME_ONLY, GivenLevel.ONE_SURNAME_ONLY})
"""The given levels where at least one side is a bare surname."""


class YearLevel(IntEnum):
    """How two four-digit years agree. ``ABSENT`` means at least one side has
    no year at all, which is no evidence rather than weak evidence."""

    CONFLICT = 0
    """More than a decade apart — a different lifetime (a father, not a son)."""

    DISTANT = 1
    """3-10 years apart: too far for a source disagreement, close enough that
    it happens between relatives."""

    CLOSE = 2
    """1-2 years apart — the usual disagreement between sources."""

    EXACT = 3
    """The same year."""

    ABSENT = 4
    """One or both sides have no year."""


_RESPELLINGS = (
    (re.compile("ph"), "f"),
    (re.compile("th"), "t"),
    (re.compile("[kc]h"), "h"),
    (re.compile("ck|c"), "k"),
    (re.compile("w"), "v"),
    (re.compile("[jy]"), "i"),
    (re.compile("x"), "ks"),
    (re.compile(r"([^\W\d_f])\1+"), r"\1"),
)
"""How one name is written in different languages and transliterations."""

MIN_RESPELLED = 4
"""Shorter names are compared as written: "Jan" and "Ian" are two names."""


@cache
def respelled(token: str) -> str:
    """``token`` in one spelling for all of its transliterations: "wladimir" and
    "vladimir", "josef" and "joseph", "vasiliy" and "vasily" are the same."""
    if len(token) < MIN_RESPELLED:
        return token
    for pattern, replacement in _RESPELLINGS:
        token = pattern.sub(replacement, token)
    return token


def _token_agrees(a: str, b: str) -> bool | None:
    """Whether two aligned given-name tokens agree.

    ``None`` when the comparison needed an abbreviation to succeed, so the
    caller can tell ``INITIALS`` from ``EXACT``.

    Tokenising drops the full stop, so "Ed." and "Ed" are indistinguishable by
    the time we get here. A token counts as an abbreviation only when it is at
    most two characters *and* a prefix of the token it faces: "j" abbreviates
    "johann" and "ed" abbreviates "edward", but "ed" against "ella" is two
    different names. Three characters is where the risk of swallowing a real
    name ("jan" against "janice") outweighs the abbreviations still uncaught.
    """
    if a == b:
        return True
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) <= 2 and long.startswith(short):
        return None
    return False


def respelled_as(a: PersonName, b: PersonName) -> PersonName | None:
    """``b`` with its given names spelled as ``a``'s, where the two differ only
    in spelling (:func:`respelled`): "Bonnet, Jozeph" as "Joseph Bonnet" writes
    him. None when no name is spelled differently, or one is another name."""
    if a.surname != b.surname:
        return None
    given = list(b.given)
    for i, (token_a, token_b) in enumerate(zip(a.given, b.given, strict=False)):
        if token_a != token_b:
            if respelled(token_a) != respelled(token_b):
                return None
            given[i] = token_a
    return replace(b, given=tuple(given)) if tuple(given) != b.given else None


def given_level(a: PersonName, b: PersonName) -> GivenLevel:
    """The :class:`GivenLevel` for two parsed names."""
    if not a.given and not b.given:
        return GivenLevel.BOTH_SURNAME_ONLY
    if not a.given or not b.given:
        return GivenLevel.ONE_SURNAME_ONLY

    abbreviated = False
    for token_a, token_b in zip(a.given, b.given, strict=False):
        agrees = _token_agrees(token_a, token_b)
        if agrees is False:
            return GivenLevel.CONFLICT
        if agrees is None:
            abbreviated = True

    if abbreviated:
        return GivenLevel.INITIALS
    if len(a.given) != len(b.given):
        return GivenLevel.PREFIX
    return GivenLevel.EXACT


def year_level(a: int | None, b: int | None) -> YearLevel:
    """The :class:`YearLevel` for two optional years."""
    if a is None or b is None:
        return YearLevel.ABSENT
    gap = abs(a - b)
    if gap == 0:
        return YearLevel.EXACT
    if gap <= 2:
        return YearLevel.CLOSE
    if gap <= 10:
        return YearLevel.DISTANT
    return YearLevel.CONFLICT
