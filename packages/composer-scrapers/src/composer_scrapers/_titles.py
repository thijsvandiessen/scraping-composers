"""Rewriting programme titles for the work matcher, shared by the archives that
print them in Dutch or Swedish.

The warehouse reads a title's form, number, key and opus in English, German and
French. An archive in another language puts those few words into English and
leaves the rest as printed; the printed title stays in the payload.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

__all__ = ["Rewrites", "is_only_a_kind", "rewrite"]

#: Patterns with what they become, applied in order.
Rewrites = Sequence[tuple[re.Pattern[str], str]]

#: Words that say what kind of piece it is, not which. No instrument is among
#: them: "Concertino for clarinet" tells a composer's works apart more often than not.
_KINDS = frozenset(
    {
        "and", "aria", "ballad", "ballade", "barcarole", "canon", "caprice", "capriccio", "cavatina",
        "cavatine", "chorus", "concert", "concertino", "concerto", "duet", "duo", "en", "etude",
        "fantaisie", "fantasia", "finale", "fugue", "gavotte", "hymn", "impromptu", "intermezzo", "lied",
        "march", "mazurka", "menuet", "minuet", "nocturne", "och", "overture", "piece", "polka",
        "polonaise", "potpourri", "prelude", "quartet", "quintet", "recitative", "rhapsodie", "rhapsody",
        "romance", "rondo", "scene", "scherzo", "serenade", "sextet", "solo", "sonata", "song", "songs",
        "suite", "symphony", "tarantella", "toccata", "trio", "valse", "variations", "waltz",
    }
)  # fmt: skip
_WORD = re.compile(r"[^\W\d_]+")
_KEY_OR_NUMBER = re.compile(r"\d|\b[A-H](?:is|es|s)?-(?:dur|moll)\b|\bin [A-H]\b", re.IGNORECASE)


def rewrite(title: str, rewrites: Rewrites) -> str:
    for pattern, replacement in rewrites:
        title = pattern.sub(replacement, title)
    title = re.sub(r"\s+(?=[\s,;:)])", "", title)
    return re.sub(r"\s", " ", title).strip(" ,;:")


def is_only_a_kind(title: str) -> bool:
    """Whether a rewritten title leaves open which work it was: "Symphony",
    "Concert Overture", "Songs", but not "Symphony No. 2" or "Lied in A-dur".

    Loaded, every such title of a composer would become one work, and the
    symphony Haydn had performed most.
    """
    if _KEY_OR_NUMBER.search(title):
        return False
    return all(word.casefold() in _KINDS for word in _WORD.findall(title))
