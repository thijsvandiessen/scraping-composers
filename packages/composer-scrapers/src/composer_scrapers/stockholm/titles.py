"""The Swedish work titles, with their form, number, key and opus in English and
the best-known operas under their own names."""

from __future__ import annotations

import re

from .._operas import OPERA_NAMES
from .._titles import Rewrites, rewrite

_FORMS = {
    r"stråk[kq][uv]artett?": "String Quartet",
    r"pianok[uv]intett?": "Piano Quintet",
    r"pianok[uv]artett?": "Piano Quartet",
    r"pianotrio": "Piano Trio",
    r"piano[ck]onsert": "Piano Concerto",
    r"violin[ck]onsert": "Violin Concerto",
    r"cello[ck]onsert": "Cello Concerto",
    r"pianosonat": "Piano Sonata",
    r"violinsonat": "Violin Sonata",
    r"cellosonat": "Cello Sonata",
    r"[ck]on[cs]ertouvertyr": "Concert Overture",
    r"[ck]on[cs]ertaria": "Concert Aria",
    r"symfonie?|sinfoni": "Symphony",
    r"ouvertyr(?:en)?": "Overture",
    r"konsert(?= (?:i|för)\b)": "Concerto",
    r"sonat": "Sonata",
    r"[kq][uv]artett": "Quartet",
    r"[kq][uv]intett": "Quintet",
    r"sextett": "Sextet",
    r"duett": "Duet",
    r"terzett": "Trio",
    r"rapsodie?": "Rhapsody",
    r"variationer": "Variations",
    r"romans": "Romance",
    r"serenad": "Serenade",
    r"potpurri": "Potpourri",
    r"recitativ": "Recitative",
    r"suit": "Suite",
    r"fantasi": "Fantasia",
    r"vals": "Waltz",
    r"ballett?": "Ballet Music",
    r"galopp": "Galop",
}
#: Only when they are the whole title: "Kärlekens sång" is a name.
_WHOLE_TITLES = {
    r"sång|visa": "Song",
    r"sånger|visor": "Songs",
    r"kör(?:sång)?": "Chorus",
    r"marsch": "March",
    r"(?:piano|violin|cello)(?:stycke|solo)": "Piece",
}
#: "Fantasi över teman ur op. Norma" is no number from it.
_ON_THEMES = r".*\b(?:över|öfver|tema|motiv)"
#: What follows the name of the opera a number is from.
_END = r"""(?=\s*(?:,|\(|\[|\bför\b|\barr\b|$))"""


def _re(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


_REWRITES: Rewrites = (
    (_re(r"[\"“”]"), " "),
    (_re(r"\[blåsorkester(?:arr)?\]"), "(arr. for wind band)"),
    (_re(r"\barr(?:\.|angerad)? för\b"), "arr. for"),
    (_re(r"\bn(?:r|:o|o)[.:]?\s*(\d+)"), r"No. \1"),
    (_re(r"\bop(?:us)?\b[.:]?\s*(\d+)"), r"Op. \1"),
    # "Ess-dur" is German "Es-dur"
    (_re(r"\b([a-h])(i|e)?ss?[- ](dur|moll)\b"), r"\1\2s-\3"),
    (_re(r"\bi (?=[a-h](?:is|es|s)?-(?:dur|moll)\b)"), "in "),
    (_re(rf"^(ouvertyr)(?:en)? (?:till|ur) (?:op(?:eran|\.)?\s)?\s*(.+?){_END}"), r"\2: \1"),
    (_re(r"\begmont-?ouvertyr(?:en)?\b"), "Egmont: Overture"),
    # "Aria ur op. Norma" as "Norma: Aria". "Aria (from Norma)" would lose the name
    # again: the matcher sets such a parenthesis aside, and Bellini's arias merge.
    (_re(rf"^(?!{_ON_THEMES})([^:]+?)\W+ur\s*(?:op(?:eran|\.)?\s|oratoriet\s)?\s*(.+?){_END}"), r"\2: \1"),
    # what the piece is, before its name: "orat. Messias: Aria"
    (_re(r"^(?:op(?:eran|eretten)?|orat(?:oriet)?|balletten|skådespelet)\b\.?\s*(?=[^\W\d])"), ""),
    *OPERA_NAMES,
    (_re(r"^serenade?, vals$"), "La sérénade, Valse espagnole"),  # Métra's
    # "Vårt land, kör" is the song "Vårt land", whoever sang it
    (_re(r"(?<=\w{4}),\s*(?:(?:solo|duett?) och )?(?:solo)?(?:sång|kör(?:sång)?)$"), ""),
    (_re(r"\[piano\]"), "for piano"),
    *((_re(rf"\b(?:{swedish})\b"), english) for swedish, english in _FORMS.items()),
    *((_re(rf"^\s*(?:{swedish})\s*$"), english) for swedish, english in _WHOLE_TITLES.items()),
    (_re(r"\bför\b"), "for"),
    (_re(r"\bblåsorkester\b"), "wind band"),
)


def english_title(printed: str) -> str | None:
    """*printed* rewritten, or None when nothing is left of it."""
    return rewrite(printed, _REWRITES) or None
