"""The Dutch programme titles, with their form, number, key and opus in English."""

from __future__ import annotations

import re

from .._operas import OPERA_NAMES
from .._titles import Rewrites, rewrite

_INSTRUMENTS = {
    "piano": r"piano[- ]?forte|piano|vleugel",
    "violin": r"viool",
    "cello": r"violoncel(?:l[eo])?",
    "viola": r"altviool|alt-viool",
    "flute": r"fluit|dwarsfluit",
    "oboe": r"hobo[eë]?|obo[eë]",
    "clarinet": r"[ck]larinet",
    "bassoon": r"fagot|basson",
    "horn": r"waldhoorn|hoorn",
    "trumpet": r"trompet",
    "double bass": r"contrabas",
    "harp": r"harp",
    "guitar": r"guitar|gitaar",
    "organ": r"orgel",
    "orchestra": r"orchest|orkest",
    "voice": r"zang",
}
_FORMS = r"sinfonie|symphonie|concertino|concert|ouverture|trio|quartet|quintet|sonate"
_OF_THE = r"(?:uit|van|der|dell'|de l'|tot|voor)\s*(?:de |het |den )?"
#: "Fantaisie op thema's uit de Opera Norma" is no number from it.
_ON_THEMES = r".*\b(?:motie[fv]|motif|thema|theme|thême|melodi|airs)"
#: What follows the name of the opera a number is from.
_END = r"(?=\s*(?:,|\(|\[|:|\bvoor\b|\bmet\b|\bgearrangeerd\b|$))"

_UNKNOWN = re.compile(r"\[(?:\.\.\.|\?)\]|\b(?:boven)?genoemde?\b", re.IGNORECASE)

_PLAY = r"(?:treur|blij|too?neel)spel"
#: What follows "Overture" without being what it is the overture to.
_NO_NAME = (
    rf"for\b(?! {_PLAY})|(?:in|op|no|sur|over|en|et|by|van|te|der cantate|opgedragen|gecomponeerd)\b"
    r"|[a-h][ies]*-(?:dur|moll)"
)
_ORDINALS = {"eerste": 1, "tweede": 2, "derde": 3, "vierde": 4, "vijfde": 5, "zesde": 6, "zevende": 7}


def _re(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


_REWRITES: Rewrites = (
    (_re(r"\([^()]*\buitvoering\)|\(manuscript\)|\(?\bop verzoek\b\)?:?"), " "),
    (_re(r"''|[\"“”]"), " "),
    (_re(r"[\[\]]"), ""),  # letters and words the editors supplied
    (_re(r"\bop(?:era|us)?\b[.:]?\s*(\d+)"), r"Op. \1"),
    (_re(r"\bno?\b[.:]?\s*(\d+)"), r"No. \1"),
    (_re(rf"\b(\d+)(?:ste|de|e)\s+({_FORMS})\b"), r"\2 No. \1"),
    *((_re(rf"\b{word}\s+({_FORMS})\b"), rf"\1 No. {n}") for word, n in _ORDINALS.items()),
    (_re(r"\buit (?=[a-h](?:is|es|s)?\b(?!'))"), "in "),
    (_re(r"\b([a-h](?:is|es|s)?)[- ](dur|mol)l?\b"), r"\1-\2"),
    (_re(r"-mol\b"), "-moll"),
    # "Aria uit de Opera Norma" as "Norma: Aria". "Aria (from Norma)" would lose the
    # name again: the matcher sets such a parenthesis aside, and Bellini's arias merge.
    (_re(rf"^(?!{_ON_THEMES})(.+?)\W+{_OF_THE}(?:opera|oratorium|zangspel)\b\W*(.+?){_END}"), r"\2: \1"),
    (_re(rf"^(?!{_ON_THEMES})([^:]+?)\W+uit (?:de |het |den )?([^,]{{4,}}?){_END}"), r"\2: \1"),
    *((_re(rf"\b(?:{dutch})\b"), name) for name, dutch in _INSTRUMENTS.items()),
    (_re(r"\bvoor (?:de |het |een )?"), "for "),
    (_re(rf"\b(concert|romance|fantaisie|fuga|sonate|solo) ({'|'.join(_INSTRUMENTS)})\b"), r"\1 for \2"),
    # "Overture Euryanthe", "Overture for Treurspel Athalia" as "Euryanthe: Overture"
    (_re(rf"^ouverture\W+(?!{_NO_NAME})(?:for {_PLAY} )?([^\W\d][^,()\[:]{{2,}})\)?"), r"\1: Overture"),
    *OPERA_NAMES,
    (_re(r"\bouverture\b"), "Overture"),
    (_re(r"\b(?:duo|duett?|duettino)\b"), "Duet"),
    (_re(r"\b(?:sinfonie|symphonie|sinfonia)\b"), "Symphony"),
    # a "Concert-Ouverture" or a "Caprice de Concert" is no concerto
    (_re(r"(?<!de )\bconcert\b(?=\s*(?:$|[,(]|(?:for|in|no|op|[a-h][ies]*-(?:dur|moll))\b))"), "Concerto"),
    (_re(r"\bconcertaria\b"), "Concert Aria"),
    (_re(r"\bsonate\b"), "Sonata"),
    (_re(r"\bvariati[eë]n\b"), "Variations"),
    (_re(r"\brecitatief\b"), "Recitative"),
    (_re(r"\bliederen\b"), "Songs"),
    (_re(r"\bfanta(?:i?sie|isie)\b"), "Fantasia"),
    (_re(r"\bkoor\b"), "Chorus"),
    (_re(r"\bfuga\b"), "Fugue"),
)  # fmt: skip


def english_title(printed: str) -> str | None:
    """*printed* rewritten, or None when it names no work: part of it could not be read,
    or it points back to an earlier one ("Aria uit genoemd Oratorium")."""
    if _UNKNOWN.search(printed):
        return None
    return rewrite(printed, _REWRITES) or None
