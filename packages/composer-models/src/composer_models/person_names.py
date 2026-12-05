"""A person's name split into given name and surname.

Library sources (IMSLP, the New York Phil archive, the Concertgebouw archive)
print people surname-first, "Beethoven, Ludwig van", and the comma there is the
source telling us where the surname is. Everyone else prints "Ludwig van
Beethoven" and leaves the reader to know. The warehouse splits every person's
name with the functions here when it mints the entity, and refines the split
from the entity's other records (:mod:`composer_warehouse.persons.names`), so
silver and gold both know the surname: "Beethoven", "Bach", "Brahms".

What the parts hold:

* ``surname`` is the surname as people say it. A lower-case particle (van,
  von, de, da, ...) is not part of it: "Beethoven", "Falla", "Weber", the way
  libraries file them ("Falla, Manuel de"). A capitalised one is ("De Koven",
  "Le Roy"), and so is a compound surname a source marks as one ("Vaughan
  Williams", "Mendelssohn-Bartholdy"). A generational suffix is not ("Strauss"
  of "Johann Strauss II"); the label keeps it.
* ``given_name`` is the given names without a style ("Simon" of "Sir Simon
  Rattle").
* ``sort_name`` is the name in filing order, "Beethoven, Ludwig van": the label
  as printed when the label came surname-first, else built from the parts.
* ``label`` is the name in natural order, "Ludwig van Beethoven". Turning a
  "Surname, Given" label round never changes its :func:`~.normalize.dedup_key`
  (the key already reads it in that order), so the entity id stays the same.

Where a name gives no safe reading it is left unsplit, all parts ``None``: a
single name ("Josquin", "Sting"), a name with words that aren't capitalised
names ("Johann and Josef Strauss"), a script without capitals (Chinese,
Japanese, Arabic), a Spanish "Ortega y Gasset", a label carrying a qualifier,
a bracket, a slash, a number or a second comma, and a comma that means
something other than surname-first: a generational suffix ("Easley Blackwood,
Jr."), a title ("Robert, Graf von Gallenberg"), or two people ("Johann Strauß
II., Josef Strauß"). The heuristic for a natural-order name takes the last
word as the surname, which is wrong for a compound surname printed without a
hyphen ("Ralph Vaughan Williams") and for a name written surname-first
without a comma ("Tan Dun"); a comma-printed record or a source's own name
fields override it where any source has them.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

COMMA = "comma"
"""The label itself was printed "Surname, Given"."""

RECORD = "record"
"""Another record of the same entity printed the name "Surname, Given"."""

SOURCE_FIELDS = "source_fields"
"""A source gave the surname in a field of its own (first/last name fields)."""

HEURISTIC = "heuristic"
"""The last word of a natural-order name, with the particles before it."""

KNOWN_SURNAME = "known_surname"
"""A single name ("Brahms") that other people's names are split at: a surname
with no given name."""

#: How much each way of finding the surname is trusted, most first. The comma
#: on the label itself comes first: it is the source saying where the surname
#: ends, about exactly this spelling of the name.
PRECEDENCE: tuple[str, ...] = (COMMA, RECORD, SOURCE_FIELDS, HEURISTIC, KNOWN_SURNAME)

#: Words that bind to a surname rather than count as a name of their own,
#: when written in lower case.
PARTICLES = frozenset(
    {
        "van", "von", "de", "del", "della", "di", "du", "da", "das", "dos", "la", "le", "ter",
        "ten", "der", "den", "zu", "zur", "vom",
    }
)  # fmt: skip
#: Generational suffixes. A lone "I" or "V" is left out: after the comma it is
#: far more often an initial ("Borovsky, I.") than a numeral.
SUFFIXES = frozenset(
    {
        "jr", "sr", "jun", "sen", "snr", "junior", "senior", "ii", "iii", "iv", "vi", "vii",
        "viii", "fils", "pere", "père",
    }
)  # fmt: skip
#: A rank or style that, before more words, makes the part after the comma a
#: title ("Robert, Graf von Gallenberg") rather than given names. Alone it is a
#: given name like any other ("Carroll, Earl", "Hall, King").
RANKS = frozenset(
    {
        "freiherr", "freifrau", "graf", "gräfin", "baron", "baroness", "count", "countess",
        "comte", "comtesse", "marquis", "marquise", "duke", "duchess", "prince", "princess",
        "earl", "lord", "lady", "king", "queen", "sieur", "pope", "saint", "emperor", "empress",
        "elector", "electress", "archduke", "archduchess", "margrave", "landgrave", "vicomte",
        "ritter", "padre", "sultan",
    }
)  # fmt: skip
#: Styles in front of the given names ("Maxwell Davies, Sir Peter"), and the
#: article of a band filed under its name ("Klezmer Conservatory Band, The"):
#: none of them is a given name.
HONORIFICS = frozenset(
    {"sir", "dame", "dr", "prof", "mr", "mrs", "ms", "miss", "mme", "mlle", "the", "rev", "fr"}
)
#: Anything that marks the label as more than a plain name: a qualifier, a
#: respelling, a nickname, a list of people, a date.
_NOT_A_PLAIN_NAME = re.compile(r"[()\[\]{}\"“”/;&+\d]")
#: A particle written onto the surname with an apostrophe: "d'Indy", "dall'Abaco".
_ELIDED = re.compile(r"^[^\W\d_]{1,4}['’`]")


@dataclass(frozen=True)
class NameParts:
    """A person's label and what is known of its parts (see the module doc)."""

    label: str
    given_name: str | None = None
    surname: str | None = None
    sort_name: str | None = None
    source: str | None = None

    @property
    def split(self) -> bool:
        return self.surname is not None


def _fold(word: str) -> str:
    """``word`` compared loosely: no accents, case or punctuation."""
    word = unicodedata.normalize("NFKD", word)
    return "".join(c for c in word if not unicodedata.combining(c) and c.isalnum()).casefold()


def _bare(word: str) -> str:
    return word.strip(".,").casefold()


def _is_particle(word: str) -> bool:
    """A lower-case particle: "van" binds to the surname, "Van" is a name."""
    return word.islower() and _bare(word) in PARTICLES


def _is_initial(word: str) -> bool:
    """ "J.", "J" or "J.S.": letters standing for names."""
    letters = word.replace(".", "")
    return bool(letters) and letters.isalpha() and (len(letters) == 1 or "." in word)


def _capitalised(word: str) -> bool:
    """Whether ``word`` reads as a name: its first letter (after an elided
    particle like the "d'" of "d'Indy") is a capital."""
    word = _ELIDED.sub("", word)
    first = next((c for c in word if c.isalpha()), "")
    return first.isupper()


def _reads_as_names(words: list[str]) -> bool:
    """Whether every word is a capitalised name, an initial, or a particle,
    style or suffix: "and", "arr." or a script without capitals is not."""
    return all(_capitalised(w) or _bare(w) in PARTICLES | HONORIFICS | SUFFIXES for w in words)


def _without_suffixes(words: list[str]) -> tuple[list[str], list[str]]:
    """``words`` with the generational suffixes at the end taken off, and those."""
    end = len(words)
    while end > 0 and _bare(words[end - 1]) in SUFFIXES:
        end -= 1
    if end > 2 and _bare(words[end - 1]) == "i":
        end -= 1  # "Johann Strauss I": after a full name, a numeral, not an initial
    return words[:end], words[end:]


def _from_boundary(
    words: list[str], surname_words: int, suffixes: list[str], told: bool = True
) -> NameParts | None:
    """The parts of a natural-order name whose last ``surname_words`` words are
    the surname as printed, or ``None`` when no given name or surname is left.

    Lower-case particles move out of both sides ("Ludwig van" + "Beethoven",
    "Ludwig" + "van Beethoven"), and a style before the given names goes. When
    a source ``told`` where the surname starts, a particle left after the given
    names is one whatever its case ("Beethoven, Ludwig Van").
    """
    head, tail = words[: len(words) - surname_words], words[len(words) - surname_words :]
    particles: list[str] = []
    while len(head) > 1 and (_is_particle(head[-1]) or (told and _bare(head[-1]) in PARTICLES)):
        particles.insert(0, head.pop())
    while tail and _is_particle(tail[0]):
        particles.append(tail.pop(0))
    given = [w for w in head if _bare(w) not in HONORIFICS]
    if not tail or all(_is_particle(w) for w in given):
        return None  # no surname, or no given name: "de Falla" is a surname alone
    surname, given_name = " ".join(tail), " ".join(given)
    sort_name = ", ".join((surname, " ".join((given_name, *particles, *suffixes))))
    return NameParts(
        label=" ".join(words + suffixes), given_name=given_name, surname=surname, sort_name=sort_name
    )


def _comma_means_surname_first(surname: str, given: str) -> bool:
    """Whether "surname, given" is a name printed surname-first, rather than a
    suffix, a title, or two people's names."""
    if not _reads_as_names([*surname.split(), *given.split()]):
        return False  # "Debussy, arr. Jake Heggie"
    given_words, surname_words = [_bare(w) for w in given.split()], [_bare(w) for w in surname.split()]
    if given_words[-1] in SUFFIXES:
        return False  # "Easley Blackwood, Jr."
    if len(given_words) > 1 and RANKS.intersection(given_words):
        return False  # "Robert, Graf von Gallenberg"
    names = [w for w in surname_words if w not in PARTICLES and w not in SUFFIXES]
    given_names = [w for w in given_words if w not in PARTICLES and w not in HONORIFICS]
    # "Johann Strauß II., Josef Strauß": two full names, not one turned round
    return not (len(names) > 1 and len(given_names) > 1)


def split_natural(label: str, source: str = HEURISTIC) -> NameParts:
    """``label``, a natural-order name, split at its last word (see the module doc)."""
    unsplit = NameParts(label=label)
    if "," in label or _NOT_A_PLAIN_NAME.search(label):
        return unsplit
    words, suffixes = _without_suffixes(label.split())
    if len(words) < 2 or _is_initial(words[-1]):
        return unsplit  # one name, or "Johann S." with the surname an initial
    if any(_bare(w) == "y" for w in words):
        return unsplit  # "José Ortega y Gasset": the surname is several words
    if not all(_is_particle(w) or _capitalised(w) for w in words):
        return unsplit  # "Johann and Josef Strauss", "arr. Liszt", or a script without capitals
    surname_words = 1
    # "Reginald De Koven": a capitalised particle is part of the surname, unless
    # it is the first word ("Van Cliburn"), where it is a given name.
    while surname_words < len(words) - 1 and _bare(words[-surname_words - 1]) in PARTICLES:
        if _is_particle(words[-surname_words - 1]):
            break
        surname_words += 1
    parts = _from_boundary(words, surname_words, suffixes, told=False)
    if parts is None:
        return unsplit
    return NameParts(parts.label, parts.given_name, parts.surname, parts.sort_name, source)


def split_with_surname(label: str, surname: str, source: str) -> NameParts | None:
    """``label`` split where ``surname`` says, or ``None`` when ``surname`` is
    not how ``label`` ends.

    ``surname`` is what another record printed before its comma, or a source's
    own last-name field: "Vaughan Williams" splits "Ralph Vaughan Williams"
    where the last word would not. It is matched loosely (accents, case and
    punctuation aside), and the parts keep ``label``'s spelling.
    """
    if "," in label or _NOT_A_PLAIN_NAME.search(label):
        return None
    words, suffixes = _without_suffixes(label.split())
    wanted, _ = _without_suffixes(surname.split())
    if not wanted or len(wanted) >= len(words):
        return None
    if [_fold(w) for w in words[-len(wanted) :]] != [_fold(w) for w in wanted]:
        return None
    parts = _from_boundary(words, len(wanted), suffixes)
    if parts is None:
        return None
    return NameParts(parts.label, parts.given_name, parts.surname, parts.sort_name, source)


def split_person_label(label: str) -> NameParts:
    """``label`` in natural order, with its given name and surname where they
    can be told (see the module doc).

    A "Surname, Given" label is turned round and split at its comma, its
    ``sort_name`` the label as printed. A label with an empty side ("ACT,")
    loses the comma, and keeps the printed form as its ``sort_name`` too
    (the person model reads it). Any other label is read as a natural-order
    name.
    """
    label = " ".join(label.split())
    if "," not in label:
        return split_natural(label)
    if label.count(",") != 1 or _NOT_A_PLAIN_NAME.search(label):
        return NameParts(label=label)
    before, _, after = (part.strip() for part in label.partition(","))
    if not before or not after:
        return (
            NameParts(label=before or after, sort_name=label, source=COMMA)
            if before or after
            else NameParts(label)
        )
    if not _comma_means_surname_first(before, after):
        return NameParts(label=label)
    natural = f"{after} {before}"
    words, suffixes = _without_suffixes(natural.split())
    surname_words = len(before.split()) - len(suffixes)
    parts = _from_boundary(words, surname_words, suffixes) if surname_words > 0 else None
    printed = f"{before}, {after}"
    if parts is None:
        # Still surname-first ("Maxwell Davies, Sir"): turned round, and the
        # printed form kept for the person model, but no given name to give.
        return NameParts(label=natural, sort_name=printed, source=COMMA)
    return NameParts(natural, parts.given_name, parts.surname, printed, COMMA)


def surname_alone(label: str, surnames: frozenset[str]) -> NameParts | None:
    """``label`` as a surname without a given name, when it is one of
    ``surnames`` (folded as :func:`fold_surname` folds them): the bare "Brahms"
    a programme prints, when "Brahms, Johannes" says it is a surname, or a bare
    "Vaughan Williams", which the last-word guess would make "Williams"."""
    if _NOT_A_PLAIN_NAME.search(label) or "," in label or not _reads_as_names(label.split()):
        return None
    if fold_surname(label) not in surnames:
        return None
    return NameParts(label=label, surname=label, sort_name=label, source=KNOWN_SURNAME)


def fold_surname(surname: str) -> str:
    """``surname`` compared loosely: accents, case and punctuation aside."""
    return " ".join(_fold(w) for w in surname.split())


def best(candidates: list[NameParts]) -> NameParts | None:
    """The split found the most trusted way (see :data:`PRECEDENCE`)."""
    found = [c for c in candidates if c.split and c.source in PRECEDENCE]
    return min(found, key=lambda c: PRECEDENCE.index(c.source or ""), default=None)
