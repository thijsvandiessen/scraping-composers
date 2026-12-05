"""Name normalization for cross-source deduplication.

Sources disagree on formatting: IMSLP uses "Beethoven, Ludwig van", others may
use "Ludwig van Beethoven", with varying accents and punctuation. The dedup
key reduces all of these to the same string: comma-inverted names are flipped
to natural order, diacritics stripped, lowercased, punctuation removed.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections.abc import Iterable

# Fixed project namespace — never change this; it seeds all entity UUIDs.
_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_DNS, "scraping-composers")

# Dedup and title keys sit in unique btree indexes, and Postgres caps an index
# tuple at ~2704 bytes — a limit SQLite doesn't have. Scrapers occasionally
# emit a whole index page as one name (the longest key seen in production is
# ~1900 chars), so bound the keys well below that ceiling rather than letting a
# malformed record fail an insert. Two names identical for 512 normalized
# characters are the same entity by any reasonable reading.
MAX_KEY_CHARS = 512


def entity_uuid(kind: str, key: str) -> uuid.UUID:
    """Deterministic UUID for an entity derived from its kind and dedup key.

    Stable across database recreations: the same (kind, key) always produces
    the same UUID, making entity IDs safe to use in external systems.
    """
    return uuid.uuid5(_NAMESPACE, f"{kind}:{key}")


def event_uuid(kind: str, source_name: str, external_key: str) -> uuid.UUID:
    """Deterministic UUID for a derived concert or recording.

    Keyed on the source's *name* and the source's own event key, not on
    ``sources.id`` or derive order, so the id survives re-derives, silver
    rebuilds and promotes — the public API serves it in ``/concerts/{id}``.
    The NUL separator keeps these out of ``entity_uuid``'s space.
    """
    return uuid.uuid5(_NAMESPACE, f"{kind}\x00{source_name}\x00{external_key}")


# A dedup key's wikidata suffix. The base is punctuation-stripped, so the pipe
# can only be the separator this module wrote.
_WIKIDATA_SUFFIX = re.compile(r"\|(Q\d+)$")

# A key that is nothing but the QID (see :func:`qid_key`). The colon cannot
# survive :func:`dedup_key`'s punctuation strip, so no label key looks like one.
_QID_KEY = re.compile(r"^wikidata:(Q\d+)$")

#: Kinds whose entity is the Wikidata item itself, label or no label. A genre
#: or movement is a vocabulary term: its QID names it, and its label is display
#: text Wikidata may rename. ``label|QID`` (what :func:`dedup_key` writes for a
#: person) would split one genre into two entities on a rename — and a silver
#: rebuild replays every bronze run, old labels included (#349). An ensemble
#: with a QID is that orchestra under whatever name it is printed (#350), and a
#: venue with a QID that building, however a source spells it.
QID_KEYED_KINDS = frozenset({"genre", "movement", "ensemble", "venue"})


def dedup_key(name: str, wikidata_id: str | None = None) -> str:
    name = name.strip()
    if "," in name:
        last, _, rest = name.partition(",")
        name = f"{rest.strip()} {last.strip()}"
    # strip diacritics: é -> e
    name = unicodedata.normalize("NFKD", name)
    name = "".join(c for c in name if not unicodedata.combining(c))
    name = name.lower()
    name = re.sub(r"[^\w\s]", "", name)
    base = re.sub(r"\s+", " ", name).strip()[:MAX_KEY_CHARS]
    if wikidata_id:
        return f"{base}|{wikidata_id}"
    return base


#: Words that bind to a surname rather than count as a name of their own.
_PARTICLES = frozenset(
    {
        "van", "von", "de", "del", "della", "di", "du", "da", "das", "dos", "la", "le", "ter",
        "ten", "der", "den", "y", "zu",
    }
)  # fmt: skip
#: Generational suffixes. A lone "I" or "V" is left out: after the comma it is
#: far more often an initial ("Borovsky, I.") than a numeral.
_SUFFIXES = frozenset(
    {
        "jr", "sr", "jun", "sen", "snr", "junior", "senior", "ii", "iii", "iv", "vi", "vii",
        "viii", "fils", "pere", "père",
    }
)  # fmt: skip
#: A rank or style that, before more words, makes the part after the comma a
#: title ("Robert, Graf von Gallenberg") rather than given names. Alone it is a
#: given name like any other ("Carroll, Earl", "Hall, King").
_RANKS = frozenset(
    {
        "freiherr", "freifrau", "graf", "gräfin", "baron", "baroness", "count", "countess",
        "comte", "comtesse", "marquis", "marquise", "duke", "duchess", "prince", "princess",
        "earl", "lord", "lady", "king", "queen", "sieur", "pope", "saint", "emperor", "empress",
        "elector", "electress", "archduke", "archduchess", "margrave", "landgrave", "vicomte",
        "ritter", "padre", "sultan",
    }
)  # fmt: skip
#: Styles that go in front of the given names ("Maxwell Davies, Sir Peter")
#: and are no name of their own.
_HONORIFICS = frozenset({"sir", "dame", "dr", "prof", "mr", "mrs", "ms", "miss", "mme", "mlle"})
#: Anything that marks the label as more than a plain name: a qualifier, a
#: respelling, a nickname, a list of people, a date.
_NOT_A_PLAIN_NAME = re.compile(r"[()\[\]{}\"“”/;&+\d]")


def _words(text: str) -> list[str]:
    return [w.strip(".").casefold() for w in text.split()]


def display_person_label(label: str) -> str:
    """``label`` in natural order when it is a plain "Surname, Given" name.

    Library sources (IMSLP, the New York Phil archive, the Concertgebouw
    archive) print people surname-first, and an entity keeps the label it was
    first seen under, so "Porter, Cole" reached the API as is. This reads such
    a label back as "Cole Porter" — exactly the order :func:`dedup_key` already
    puts it in, so the key, and with it the entity id, is the same either way.
    The gold copy applies it; silver keeps the printed label, whose comma the
    person model reads as the end of the surname.

    Only a label with one comma and nothing else on it is turned round, and
    not when the comma means something other than "surname first": a
    generational suffix ("Easley Blackwood, Jr."), a title ("Robert, Graf von
    Gallenberg"), or a list of two full names ("Johann Strauß II., Josef
    Strauß", told apart from "Hopkins Jr., John Henry" by both sides holding
    two or more names). Anything else is returned unchanged.
    """
    if label.count(",") != 1 or _NOT_A_PLAIN_NAME.search(label):
        return label
    surname, _, given = (part.strip() for part in label.partition(","))
    if not surname or not given:
        return surname or given or label
    given_words, surname_words = _words(given), _words(surname)
    if given_words[-1] in _SUFFIXES:
        return label
    if len(given_words) > 1 and _RANKS.intersection(given_words):
        return label
    names = [w for w in surname_words if w not in _PARTICLES and w not in _SUFFIXES]
    given_names = [w for w in given_words if w not in _PARTICLES and w not in _HONORIFICS]
    if len(names) > 1 and len(given_names) > 1:
        return label
    return f"{given} {surname}"


def qid_key(qid: str) -> str:
    """The dedup key of a :data:`QID_KEYED_KINDS` entity pinned to ``qid``."""
    return f"wikidata:{qid}"


def entity_key(kind: str, label: str, wikidata_id: str | None = None) -> str:
    """The dedup key an entity of ``kind`` gets.

    A :data:`QID_KEYED_KINDS` entity with a QID is keyed on the QID alone; every
    other entity — and one of those kinds that arrives without a QID, like a
    genre a non-Wikidata source names — keeps :func:`dedup_key`'s label key.
    :func:`dedup_key` itself stays as it is: it seeds the person ids.
    """
    if wikidata_id and kind in QID_KEYED_KINDS:
        return qid_key(wikidata_id)
    return dedup_key(label, wikidata_id)


def wikidata_id(key: str) -> str | None:
    """The QID ``key`` carries, whichever form wrote it: :func:`dedup_key`'s
    ``label|QID`` suffix or :func:`qid_key`'s ``wikidata:QID``.

    The inverse belongs next to the forward direction: the key is how an
    entity records *which* wikidata item it is, and a caller that has to know
    that — the dedupe pass, which treats two QIDs as two people — should not
    have to re-derive the encoding.
    """
    found = _WIKIDATA_SUFFIX.search(key) or _QID_KEY.match(key)
    return found.group(1) if found else None


def distinct_ci(values: Iterable[str]) -> list[str]:
    """Values as reported, minus the ones that differ only in case: sources
    supply both "Piano" and "piano" for the same instrument."""
    seen: set[str] = set()
    distinct: list[str] = []
    for value in values:
        key = value.casefold()
        if key not in seen:
            seen.add(key)
            distinct.append(value)
    return distinct
