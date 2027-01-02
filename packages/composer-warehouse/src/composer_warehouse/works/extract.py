"""Extract structured features from a raw work title.

Classical titles encode a lot of hard identity: catalogue numbers (``BWV 846``,
``K. 331``), opus numbers (``Op. 67``), the musical key (``in C minor`` /
``c-moll``), the work type (symphony, sonata, ...), and a number (``No. 5``).
Pulling these out lets the matcher compare works on stable identifiers rather
than on fuzzy title text alone. ``core_title`` is what remains once the
structured spans are stripped — the residual (a nickname like "Eroica", or just
the type) used for the fuzzy tie-break.

Catalogue numbers are read per composer (see :mod:`composer_schema.catalogues`):
``K. 550`` and ``KV 550`` are one Köchel number for Mozart, and a bare ``D 960``
only counts for Schubert. A range or list (``BWV 1046-1051``) is one number
whose value is the set, never its first piece,
and so are several numbers a title lists one by one ("KV 175, KV 238"). ``identifiers`` holds every
``(scheme, value)`` the title and the source's structured fields state -- the
strong keys the matcher tries before any title comparison.

A title that names a part, an arrangement or a version of another work ("Allegro
(from Brandenburg Concerto No. 3, BWV 1048)", "... (arr. for wind quintet)",
"Sinfonie KV 550 (1. Fassung)") shares that work's number without being it. Its
``derivation`` says which, and its catalogue references are the parent's: they
go into ``parent_identifiers`` instead, for the link pass
(:mod:`composer_warehouse.works.links`) to point it at its parent.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache

from composer_models.normalize import MAX_KEY_CHARS
from composer_schema.catalogues import (
    OPUS,
    catalogue_members,
    catalogue_set,
    find_catalogues,
    is_catalogue_set,
    parse_catalogue,
    scheme_label,
)
from composer_schema.text import collapse_ws, strip_diacritics

#: What a derived work is of its parent; the ``work_links`` relation is
#: ``f"{derivation}_of"``.
DERIVATIONS = ("arrangement", "part", "version")


@dataclass(frozen=True)
class WorkFeatures:
    normalized_title: str
    core_title: str
    work_type: str | None = None
    opus_number: str | None = None
    catalogue_prefix: str | None = None
    catalogue_number: str | None = None
    musical_key: str | None = None
    number: int | None = None
    # Strong keys: (scheme, value) catalogue numbers and external ids.
    identifiers: frozenset[tuple[str, str]] = frozenset()
    # part | arrangement | version, when the title names one of another work
    derivation: str | None = None
    # The parent work's catalogue numbers, for a derived work.
    parent_identifiers: frozenset[tuple[str, str]] = frozenset()
    # A place in a series the title gives without "No.": a Roman numeral
    # ("Sonate VI"), an ordinal word ("Il secondo libro"), or a number right
    # after the first word ("Psalm 23").
    sequence: int | None = None
    # The voices a piece is set for ("6vv", "a 4").
    voices: int | None = None
    # How many pieces a collection holds ("7 Songs", "Three Romances").
    count: int | None = None
    # The key's letter when the title gives no mode ("Symphony in F").
    key_letter: str | None = None
    # The instruments the title names, keyboards as one ("violin", "keyboard").
    instruments: frozenset[str] = frozenset()
    # The year a title states at its end ("(1838)", ", 1604"), or its version's
    # ("(1911 version)").
    year: int | None = None
    # The core title's words, order and number spelling aside ("two" is "2"),
    # without articles and prepositions: what two wordings of one title share.
    words: frozenset[str] = frozenset()
    # The letter after the opus number ("b" in "Op. 72b", "bis" in "Op. 64bis").
    opus_letter: str | None = None
    # Whether ``number`` counts within the opus ("Op. 59 No. 1"), not among the
    # composer's works of the kind ("Symphony No. 5").
    number_in_opus: bool = False
    # The second opus a title gives in brackets ("77" in "Op. 99 (Op. 77)").
    other_opus: str | None = None
    # ``words`` with the forms in the title's own language.
    words_as_written: frozenset[str] = frozenset()
    # The kind of number a title names of a larger work after a colon: "aria" in
    # "Norma: Aria", "overture" in "[Candide]: Overture".
    excerpt: str | None = None
    # The words of the work a title in the form "[Work]: Piece" takes its piece from.
    piece_of: frozenset[str] = frozenset()
    # The words before a colon, in brackets or not: the work in "Porgy and Bess:
    # Summertime", so that a title of just those words is not taken for the song.
    before_colon: frozenset[str] = frozenset()
    # The words of a title and of its translation in parentheses: {pines, rome}
    # and {pini, roma} in "PINES OF ROME (PINI DI ROMA)". Empty without one.
    before_translation: frozenset[str] = frozenset()
    translation: frozenset[str] = frozenset()
    # The surnames of those an arrangement says it is by: {ravel}.
    arrangers: frozenset[str] = frozenset()
    # The movement or piece a title names by its place in the whole, and its own
    # words: 1 and {allegro, con, brio} in "Symphony No. 5: 1. Allegro con brio".
    # What stands before the colon is then the whole's, its catalogue number too:
    # that one is in ``parent_identifiers``.
    movement: int | None = None
    movement_words: frozenset[str] = frozenset()


# A part names its parent in a parenthesis: "(from ...)", "(aus ...)". Dvořák's
# "(From the New World)" is a nickname.
_PART = re.compile(
    r"\((?!(?:from\s+the\s+new\s+world|aus\s+der\s+neuen\s+welt)\b)(?:from|aus|extraits?\s+de)\s[^)]*\)?",
    re.I,
)
_DERIVATION_CUES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "arrangement",
        re.compile(r"\b(?:arr(?:\.|\b)|arranged|bearb\.|bearbeitung|transcr|orchestrated)", re.I),
    ),
    ("part", _PART),
    (
        "version",
        re.compile(
            r"\b(?:\d+\.\s*fassung|(?:erste|zweite|dritte)\s+fassung|urfassung"
            r"|(?:first|original|revised|\d{4})\s+version)\b",
            re.I,
        ),
    ),
)
# Who an arrangement is by: "(ARR. Ravel)", "(arr. Felix Mottl/Richard Wagner)",
# "arranged by Percy Grainger". Not what it is for: "(arr. for brass quintet)".
_ARRANGER = re.compile(
    r"\(\s*arr(?:\.|anged)\s*:?\s*(?:by\s+)?(?!for\b)([^()]+)\)|\b(?:arranged|orchestrated)\s+by\s+([^(),;:]+)",
    re.I,
)
_NAMES_APART = re.compile(r"\s*(?:/|&|,|;|\+|\band\b|\bund\b|\bet\b)\s*")
# "[The Love for Three Oranges]: March": the work, then the piece of it.
_PIECE_OF = re.compile(r"^\s*\[([^\]]+)\]\s*:\s*\w")
_COLON = re.compile(r":\s")
# "Symphony No. 5 in C Minor, Op. 67: 1. Allegro con brio", as Carnegie Hall lists a
# movement, a song of a cycle or a piece of a set.
_MOVEMENT = re.compile(r"^(.*\w.*):\s+(\d{1,2})[a-z]?\.\s+([^\W\d].*)$", re.S)
# "PINES OF ROME (PINI DI ROMA)": a second title, after the first.
_SECOND_TITLE = re.compile(r"(?<=\S)\s*\(([^()]+)\)")
# What tells a translated title from a poet, a scoring or a nickname in
# parentheses: "Ständchen (Grillparzer)" is not just any "Ständchen".
_TITLE_LIKE = re.compile(
    r"^(?:the|an?|le|la|les|l['’`]|el|los|las|il|lo|gli|i|der|die|das|het|een)\b"
    r"|\b(?:of|di|del|della|du|des|to the)\b"
)
# "Op. 59 No. 1", "OP .47", "Op. 72b", and "op. 48/5" for a fifth piece (not "op. 72/73").
_OPUS = re.compile(
    r"\bop(?:us|\s?\.)?\s*(\d+)(?:(bis|ter|[a-z])(?![a-z\d]))?"
    r"\s*(?:(?:,\s*)?(?:no|nr|n°|n)\.?\s*(\d{1,2})(?!\d)|/\s*(1\d|2[0-4]|[1-9])(?!\d))?",
    re.I,
)
# "Op. 99 (Op. 77)": the number a work was first or later published under.
_OTHER_OPUS = re.compile(r"[(\[]\s*(?:old\s+|formerly\s+)?op(?:us|\.)?\s*(\d+)\s*[)\]]", re.I)
# The word boundary keeps "piano 4 hands" and "casino 3" from reading as No. 4 / No. 3.
_NUMBER = re.compile(r"\b(?:no|nr|n°)\.?\s*(\d+)", re.I)
# Measured on corpus-labelled pairs (#184): each conflicts for 1-16% of the
# pairs one catalogue lists as two works and for at most 0.02% of those an
# identifier ties together.
_ROMAN_NUMERAL = re.compile(r"(?<![\w'`])(x{0,2}(?:ix|iv|v?i{0,3}))(?![\w'`])")
# A lone "i" is a numeral only after a word that numbers ("Book I") or at the end,
# but not in "The King and I".
_ROMAN_I = re.compile(
    r"\b(?:no|book|libro|livre|part|teil|vol|heft|sonate|sonata|suite|symphony|psalm|op)\.?\s+i\b"
    r"|(?<!\band )\bi$"
)
_ORDINALS: dict[str, int] = {
    **dict.fromkeys(("primo", "prima", "premier", "premiere", "first", "erste", "erstes", "primero"), 1),
    **dict.fromkeys(("secondo", "seconda", "second", "deuxieme", "zweite", "zweites", "segundo"), 2),
    **dict.fromkeys(("terzo", "terza", "third", "troisieme", "dritte", "drittes", "tercero"), 3),
    **dict.fromkeys(("quarto", "quarta", "fourth", "vierte", "quatrieme"), 4),
    **dict.fromkeys(("quinto", "quinta", "fifth", "funfte"), 5),
    **dict.fromkeys(("sesto", "sesta", "sixth", "sechste"), 6),
    **dict.fromkeys(("settimo", "settima", "seventh"), 7),
    **dict.fromkeys(("ottavo", "ottava", "eighth"), 8),
    **dict.fromkeys(("nono", "nona", "ninth"), 9),
    **dict.fromkeys(("decimo", "decima", "tenth"), 10),
    "undecimo": 11,
    "duodecimo": 12,
}
# "Archipel 3", "Psalm 23"; not a count ("Fantasie 24 pieces", "Etudes 12 studies").
_LEADING_NUMBER = re.compile(
    r"^\s*([^\W\d]+)\s+(\d{1,3})\b(?!\s*(?:pieces|songs|stucke|etudes|preludes|[a-z]+s\b))"
)
# "Madrigals, Book 3", "Heft 2", "Libro 4": the volume of a series.
_VOLUME = re.compile(r"\b(?:book|libro|livre|heft|vol|volume|teil|part)\.?\s+(\d{1,2})\b")
# "of the 2nd tone", "3rd Suite": a sequence written as a numeric ordinal.
_NUMERIC_ORDINAL = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\b")
# "Symphony in F", "Sonata in B flat": a key with no mode.
_KEY_LETTER = re.compile(r"\bin\s+([a-g])(?:[-\s]+(sharp|flat))?(?![\w-])(?!\s+(?:major|minor))")
_INSTRUMENTS: dict[str, str] = {
    **dict.fromkeys(("violin", "violine", "violon", "violino", "geige"), "violin"),
    **dict.fromkeys(("viola", "bratsche"), "viola"),
    **dict.fromkeys(("cello", "violoncello", "violoncelle"), "cello"),
    **dict.fromkeys(("flute", "flote", "flauto"), "flute"),
    **dict.fromkeys(("oboe", "hautbois"), "oboe"),
    **dict.fromkeys(("clarinet", "klarinette", "clarinette", "clarinetto"), "clarinet"),
    **dict.fromkeys(("bassoon", "fagott", "basson", "fagotto"), "bassoon"),
    **dict.fromkeys(("trumpet", "trompete", "trompette", "tromba"), "trumpet"),
    **dict.fromkeys(("trombone", "posaune"), "trombone"),
    **dict.fromkeys(("guitar", "gitarre", "guitare", "chitarra"), "guitar"),
    **dict.fromkeys(("harp", "harfe", "harpe", "arpa"), "harp"),
    **dict.fromkeys(("organ", "orgel", "orgue", "organo"), "organ"),
    # One keyboard: "Clavier" and "Harpsichord" name one Bach suite.
    **dict.fromkeys(
        ("piano", "pianoforte", "klavier", "clavier", "harpsichord", "cembalo", "clavecin", "keyboard"),
        "keyboard",
    ),
    **dict.fromkeys(("saxophone", "saxofon"), "saxophone"),
    "recorder": "recorder",
    "crumhorn": "crumhorn",
    "cornet": "cornet",
    "lute": "lute",
    "mandolin": "mandolin",
    "horn": "horn",
    "tuba": "tuba",
}
# A count of pieces opens the title: "7 Songs", "Three Romances", "6 Sonate".
_COUNT = re.compile(r"^\s*\(?(\d{1,3}|[a-z]+)\)?\s+[^\W\d]")
_VOICES = re.compile(r"\b(\d+)\s*vv\b|\ba\s+(\d)\b|\bfor\s+(\d+)\s+voices\b")
# Only a year at the end, in brackets or after a comma: a catalogue number
# ("BWV 1041") is no year.
_YEAR = re.compile(r"(?:\(|,\s*)(1[0-9]{3}|20[0-2][0-9])(?:[-/\u2013]\d{2,4})?\??\s*\)?\s*$")
# "(1911 version)": the year of a version, wherever it stands.
_VERSION_YEAR = re.compile(r"\b(1[0-9]{3}|20[0-2][0-9])\s+version\b")
_NUMBER_WORDS: dict[str, str] = {
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
    "seven": "7", "eight": "8", "nine": "9", "ten": "10", "eleven": "11", "twelve": "12",
    "deux": "2", "trois": "3", "quatre": "4", "cinq": "5", "sept": "7", "huit": "8",
    "zwei": "2", "drei": "3", "vier": "4", "funf": "5", "sechs": "6", "sieben": "7",
    "due": "2", "tre": "3", "quattro": "4", "cinque": "5", "sei": "6",
    "dos": "2", "tres": "3", "cuatro": "4", "seis": "6", "twee": "2", "drie": "3",
}  # fmt: skip
_STOPWORDS = frozenset(
    {
        "the", "a", "an", "of", "for", "and", "in", "on", "with", "from", "to",
        "de", "la", "le", "les", "l", "d", "du", "des", "et",
        "der", "die", "das", "den", "dem", "und", "fur", "aus", "von", "zu", "zum", "zur", "im",
        "il", "lo", "gli", "e", "di", "del", "della", "per", "en", "y", "el", "los", "las",
        "het", "een", "van", "voor", "met", "uit", "och", "av", "ur",
        "op", "no", "nr",
    }
)  # fmt: skip
# What labels a title rather than names it: "Opera `Tosca`", "Song
# `Mondnacht`", "Music of Changes, pf", "Barcarolle for piano". Overture,
# suite and aria are not among them: "[Candide]: Overture" is a part.
_LABELS = frozenset(
    {
        "opera", "operetta", "oper", "oratorio", "oratorium", "ballet", "ballett", "song", "lied",
        "pf", "satb",
    }
)  # fmt: skip
_FOR_PIANO = re.compile(r"\bfor\s+(?:the\s+)?(?:solo\s+)?piano(?:forte)?(?:\s+solo)?\b")
# "Passacaglia for Orchestra"; a concerto for orchestra is named by it.
_FOR_ORCHESTRA = re.compile(r"(?<!concerto )(?<!konzert )\b(?:for|fur)\s+(?:orchestra|orchester|orch)\b")
# "Concerto for Piano and Orchestra", "Concerto in F, pf, orch": the orchestra goes
# without saying, the soloist does not.
_CONCERTO = re.compile(r"\b(?:concerto|konzert)\b")
_AND_ORCHESTRA = re.compile(
    r"(?<!for )(?<!fur )(?<!voor )(?<!pour )(?<!per )(?<!para )"
    r"\b(?:(?:and|und|et|en|e|y)\s+)?(?:orch\w*|orkest)\b"
)
# "Concert voor orkest" is a concerto, "Concert Overture" is not.
_DUTCH_CONCERTO = re.compile(r"\bconcert(?=\s+voor\b)")
# "Pianoconcert", "Violinkonzert", "Cellosonate": the soloist, then the form.
_COMPOUND = re.compile(
    r"\b(piano|klavier|violin|viool|altviool|viola|cello|floten|fluit|oboen|hobo|klarinetten|klarinet"
    r"|horn|hoorn|fagott|fagot|trompeten|trompet|orgel)(konzert|concert|sonate)\b"
)
_COMPOUND_FORMS = {"konzert": "concerto", "concert": "concerto", "sonate": "sonata"}
_TELL = re.compile(r"\b(?:guillaume|guglielmo|wilhelm)\s+tell\b")
# What the New York Philharmonic notes after a title: "ORFEO ED EURIDICE (GENERAL)",
# "PELLEAS ET MELISANDE (CONCERT VERSION)".
_NOTE = re.compile(r"(?<=\s)(?:general|concert\s+(?:version|performance))$")
# One word for a form, and for the overtures to Fidelio, whichever language the title
# is in.
_SAME_WORDS: dict[str, str] = {
    "ouverture": "overture",
    **dict.fromkeys(("symphonie", "sinfonie", "sinfonia"), "symphony"),
    "konzert": "concerto",
    "sonate": "sonata",
    **dict.fromkeys(("quartett", "quatuor"), "quartet"),
    "quintett": "quintet",
    "leonora": "leonore",
    "ouv": "overture",
    **dict.fromkeys(("vorspiel", "voorspel"), "prelude"),
    # Dutch and German, as the Concertgebouw and the Vienna archives write them.
    "symfonie": "symphony",
    "arie": "aria",
    **dict.fromkeys(("orkest", "orchester", "orchestre"), "orchestra"),
    **dict.fromkeys(("klavier", "klaviers"), "piano"),
    **dict.fromkeys(("viool", "violine", "violon"), "violin"),
    **dict.fromkeys(("altviool", "bratsche"), "viola"),
    **dict.fromkeys(("violoncello", "violoncelle"), "cello"),
    **dict.fromkeys(("fluit", "flote", "floten"), "flute"),
    **dict.fromkeys(("hobo", "oboen"), "oboe"),
    **dict.fromkeys(("klarinet", "klarinette", "klarinetten", "clarinette"), "clarinet"),
    "hoorn": "horn",
    **dict.fromkeys(("fagot", "fagott"), "bassoon"),
    **dict.fromkeys(("trompet", "trompete", "trompeten"), "trumpet"),
    # One name as two languages spell it.
    "aulis": "aulide",
    "tauris": "tauride",
    **dict.fromkeys(("iphigenia", "ifigenia"), "iphigenie"),
    **dict.fromkeys(("lyudmila", "ljudmila"), "ludmila"),
    "delilah": "dalila",
    **dict.fromkeys(("orchestersuite", "konzertsuite", "ballettsuite"), "suite"),
}
# The words of a work's kind and scoring. A title of nothing else ("String
# Quartet in D", "Impromptu for piano") names no one work of its composer.
_KIND_WORDS = frozenset(
    {
         "symphony", "sinfonie", "symphonie", "sinfonia", "sinfonietta", "quartet", "quintet",
         "sextet", "trio", "string", "strings", "sonata", "sonate", "sonatina", "concerto",
         "konzert", "concert", "mass", "messe", "missa", "requiem", "suite", "overture", "ouverture",
         "songs", "lieder", "piece", "pieces", "prelude", "preludes", "fugue", "fuga", "waltz",
         "waltzes", "valse", "mazurka", "mazurkas", "polonaise", "nocturne", "nocturnes", "etude",
         "etudes", "ballade", "scherzo", "impromptu", "rhapsody", "rhapsodie", "variations",
         "fantasia", "fantasie", "fantaisie", "march", "marsch", "aria", "cantata", "kantate",
         "motet", "psalm", "piano", "violin", "viola", "cello", "flute", "oboe", "clarinet", "horn",
         "orchestra", "organ", "voice", "voices", "chorus", "choir", "duo", "duet", "romance",
         "serenade", "minuet", "menuet", "dance", "dances", "barcarolle", "polka", "capriccio",
         "toccata", "canon", "chorale", "hands", "solo", "major", "minor", "dur", "moll",
    }
)  # fmt: skip

# "in E major", or "Symphony No. 7, E major" when nothing but punctuation or an
# opus follows (", a major work" is no key).
_KEY_EN = re.compile(
    r"(?:\bin\s+|,\s*(?=[a-g](?:[-\s]+(?:sharp|flat))?[-\s]+(?:major|minor)\s*(?:[^\w\s]|op\b|$)))"
    r"([a-g])(?:[-\s]+(sharp|flat))?[-\s]+(major|minor)\b",
    re.I,
)
_KEY_DE = re.compile(r"\b([a-h](?:is|es|s)?)-(dur|moll)\b", re.I)

# German pitch names, a closed set of notation rather than vocabulary: "-is"
# sharpens, "-es" (or "-s" after a vowel) flattens, H is B natural and B is B
# flat. A spelling outside this table ("hes", "ees") is not read as some other
# key: the title then has no key, which the matcher treats as no evidence.
_GERMAN_PITCHES: dict[str, tuple[str, str | None]] = {
    "c": ("c", None),
    "cis": ("c", "sharp"),
    "ces": ("c", "flat"),
    "d": ("d", None),
    "dis": ("d", "sharp"),
    "des": ("d", "flat"),
    "e": ("e", None),
    "eis": ("e", "sharp"),
    "es": ("e", "flat"),
    "f": ("f", None),
    "fis": ("f", "sharp"),
    "fes": ("f", "flat"),
    "g": ("g", None),
    "gis": ("g", "sharp"),
    "ges": ("g", "flat"),
    "a": ("a", None),
    "ais": ("a", "sharp"),
    "as": ("a", "flat"),
    "h": ("b", None),
    "his": ("b", "sharp"),
    "b": ("b", "flat"),
}

_TYPES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("symphony", ("symphony", "symphonie", "sinfonie", "sinfonia")),
    ("concerto", ("concerto", "konzert", "concertos")),
    ("sonata", ("sonata", "sonate", "sonatas")),
    ("quartet", ("quartet", "quartett", "quatuor")),
    ("quintet", ("quintet", "quintett")),
    ("trio", ("trio",)),
    ("mass", ("missa", "messe", " mass")),
    ("requiem", ("requiem",)),
    ("opera", ("opera ", "oper ")),
    ("cantata", ("cantata", "kantate")),
    ("oratorio", ("oratorio", "oratorium")),
    ("overture", ("overture", "ouverture", "ouvertuere")),
    ("prelude", ("prelude", "praludium", "preludio")),
    ("fugue", ("fugue", "fuga", "fuge")),
    ("suite", ("suite",)),
    ("ballet", ("ballet", "ballett")),
    ("tone poem", ("tone poem", "symphonic poem", "sinfonische dichtung")),
    ("lied", ("lied",)),
)


def normalize_title(raw: str) -> str:
    """Lowercase, strip diacritics and punctuation, collapse whitespace.

    Truncated to ``MAX_KEY_CHARS``: the result is stored in ``title_key``,
    which sits in the ``uq_work_title`` btree index that Postgres caps.
    """
    text = strip_diacritics(raw).lower()
    text = re.sub(r"[^\w\s]", " ", text)
    return collapse_ws(text)[:MAX_KEY_CHARS]


def _normalize_key(letter: str, accidental: str | None, mode: str) -> str:
    parts = [letter.lower()]
    if accidental and accidental.lower() in {"sharp", "flat"}:
        parts.append(accidental.lower())
    parts.append("major" if mode.lower() in {"major", "dur"} else "minor")
    return " ".join(parts)


def _find_catalogue(text: str, composer: str | None, spans: list[tuple[int, int]]) -> list[tuple[str, str]]:
    """Every catalogue reference in the title, normalised, first first."""
    found: list[tuple[str, str]] = []
    for ref in find_catalogues(text, composer):
        spans.append(ref.span)
        if (ref.scheme, ref.value) not in found:
            found.append((ref.scheme, ref.value))
    return found


def _without_enclosing_sets(catalogues: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Drop a range or list that holds one of the title's own numbers: "Suite 6,
    BWV 817 (Französische Suiten BWV 812-817)" is BWV 817, and sharing the set's
    value would match it to the set."""
    singles = {pair for pair in catalogues if not is_catalogue_set(pair[1])}
    return [
        (scheme, value)
        for scheme, value in catalogues
        if not is_catalogue_set(value) or not any((scheme, m) in singles for m in catalogue_members(value))
    ]


def _joined(catalogues: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """One set per scheme for the different numbers a title lists: "Kadenzen zu
    den Klavierkonzerten: KV 175, KV 238, KV 242" is about three concertos, so
    it is ``175,238,242``, as "KV 175, 238, 242" is. Kept as three numbers it
    would match each concerto, and join them all into one work. Two forms of one
    number ("BWV 1060 / BWV 1060R") are left as they are."""
    by_scheme: dict[str, list[str]] = {}
    for scheme, value in catalogues:
        by_scheme.setdefault(scheme, []).append(value)
    joined: list[tuple[str, str]] = []
    for scheme, values in by_scheme.items():
        if len({re.sub(r"(?<=\d)[a-z]+$", "", value) for value in values}) == 1:
            joined += [(scheme, value) for value in values]
        elif (together := catalogue_set(values)) is not None:
            joined.append((scheme, together))
    return joined


def derivation_of(raw_title: str) -> str | None:
    """part | arrangement | version when the title says it is one, else None."""
    return next((name for name, cue in _DERIVATION_CUES if cue.search(raw_title)), None)


def _arrangers(raw_title: str) -> frozenset[str]:
    """The surnames of the arrangers a title names; none if it says that one is
    "Unspecified"."""
    surnames: set[str] = set()
    for match in _ARRANGER.finditer(raw_title):
        for name in _NAMES_APART.split(re.split(r"\bfor\b", match.group(1) or match.group(2))[0]):
            words = name.split()
            if not words or not words[-1][:1].isupper():
                continue  # "(arr. orquesta)"
            surname = strip_diacritics(words[-1]).lower().strip(".")
            if surname == "unspecified":
                return frozenset()
            if len(surname) > 2 and not _instruments(surname):
                surnames.add(surname)
    return frozenset(surnames)


def _find_opus_and_number(
    text: str, spans: list[tuple[int, int]]
) -> tuple[str | None, str | None, int | None, bool]:
    """The opus, its letter, the number, and whether that counts within the opus."""
    opus_number = None
    opus_letter = None
    number = None
    opus_m = _OPUS.search(text)
    if opus_m:
        opus_number = opus_m.group(1)
        opus_letter = opus_m.group(2)
        if within := opus_m.group(3) or opus_m.group(4):
            number = int(within)
        spans.append(opus_m.span())

    in_opus = number is not None
    if number is None:
        num_m = _NUMBER.search(text)
        if num_m:
            number = int(num_m.group(1))
            spans.append(num_m.span())
    return opus_number, opus_letter, number, in_opus


def _find_other_opus(text: str, opus: str | None, spans: list[tuple[int, int]]) -> str | None:
    """The opus in brackets after the title's own, when it is another number."""
    match = _OTHER_OPUS.search(text)
    if opus is None or match is None or match.group(1) == opus:
        return None
    spans.append(match.span())
    return match.group(1)


def _find_key(text: str, spans: list[tuple[int, int]]) -> str | None:
    key_m = _KEY_EN.search(text)
    if key_m:
        spans.append(key_m.span())
        return _normalize_key(key_m.group(1), key_m.group(2), key_m.group(3))
    key_m = _KEY_DE.search(text)
    if key_m and (pitch := _GERMAN_PITCHES.get(key_m.group(1).lower())):
        spans.append(key_m.span())
        return _normalize_key(*pitch, key_m.group(2))
    return None


def _roman(numeral: str) -> int:
    values = {"i": 1, "v": 5, "x": 10}
    total = 0
    for i, char in enumerate(numeral):
        value = values[char]
        total += -value if i + 1 < len(numeral) and values[numeral[i + 1]] > value else value
    return total


def _sequence(text: str) -> int | None:
    """The place in a series ``text`` states without "No.", if any."""
    for match in _ROMAN_NUMERAL.finditer(text):
        numeral = match.group(1)
        if numeral and (numeral != "i" or _ROMAN_I.search(text)):
            return _roman(numeral)
    for word in re.findall(r"[a-z]+", text):
        if word in _ORDINALS:
            return _ORDINALS[word]
    if volume := _VOLUME.search(text):
        return int(volume.group(1))
    if numeric := _NUMERIC_ORDINAL.search(text):
        return int(numeric.group(1))
    if leading := _LEADING_NUMBER.match(text):
        return int(leading.group(2))
    return None


#: A range that makes an instrument of its own: an alto recorder is no bass recorder.
_RANGES = frozenset({"soprano", "alto", "tenor", "bass", "contrabass", "piccolo"})


def _instruments(text: str) -> frozenset[str]:
    words = re.findall(r"[a-z]+", text)
    found: set[str] = set()
    for i, word in enumerate(words):
        if (instrument := _INSTRUMENTS.get(word)) is not None:
            found.add(f"{words[i - 1]} {instrument}" if i and words[i - 1] in _RANGES else instrument)
    return frozenset(found)


def _key_letter(text: str) -> str | None:
    match = _KEY_LETTER.search(text)
    return " ".join(part for part in match.groups() if part) if match else None


def _count(text: str) -> int | None:
    match = _COUNT.match(text)
    if match is None:
        return None
    word = _NUMBER_WORDS.get(match.group(1), match.group(1))
    return int(word) if word.isdigit() and int(word) > 1 else None


def _year(text: str, spans: list[tuple[int, int]]) -> int | None:
    """The year at the title's end, or the one naming its version."""
    if (match := _YEAR.search(text.rstrip())) is not None:
        spans.append(match.span())
    else:
        match = _VERSION_YEAR.search(text)
    return int(match.group(1)) if match else None


def _voices(text: str) -> int | None:
    match = _VOICES.search(text)
    return int(next(group for group in match.groups() if group)) if match else None


def _in_english(title: str) -> str:
    """``title`` with the forms spelt as one word in Dutch and German taken
    apart, and without the scoring that goes without saying."""
    title = _COMPOUND.sub(lambda m: f"{m.group(1)} {_COMPOUND_FORMS[m.group(2)]}", _NOTE.sub("", title))
    title = _TELL.sub("william tell", _DUTCH_CONCERTO.sub("concerto", title))
    if _CONCERTO.search(title):
        return re.sub(r"\bpf\b", "piano", _AND_ORCHESTRA.sub(" ", title))
    return _FOR_ORCHESTRA.sub(" ", _FOR_PIANO.sub(" ", title))


def title_words(core_title: str, *, as_written: bool = False) -> frozenset[str]:
    """The words two wordings of one title share: ``core_title``'s, with
    number words as digits, a form in English ("ouverture" is "overture"), and
    articles, prepositions and labels ("Opera `Tosca`", "for piano", "for
    orchestra") dropped. ``as_written`` leaves the forms and "for orchestra" as
    they are."""
    if as_written:
        words = [_NUMBER_WORDS.get(word, word) for word in _FOR_PIANO.sub(" ", core_title).split()]
    else:
        title = _in_english(core_title)
        words = [_SAME_WORDS.get(word, _NUMBER_WORDS.get(word, word)) for word in title.split()]
    return frozenset(
        w for w in words if w not in _STOPWORDS and w not in _LABELS and (len(w) > 1 or w.isdigit())
    )


#: Word to form: the kinds of piece that tell two titles of one opus apart.
_FORMS: dict[str, str] = {
    **{word: form for form in ("overture", "suite", "capriccio", "serenade", "rondo", "march", "ballade")
       for word in (form, f"{form}s")},
    **dict.fromkeys(("ouverture", "ouverturen"), "overture"),
    **dict.fromkeys(("symphony", "symphonie", "sinfonie", "sinfonia"), "symphony"),
    **dict.fromkeys(("concerto", "concertos", "konzert"), "concerto"),
    **dict.fromkeys(("sonata", "sonate", "sonatas", "sonaten"), "sonata"),
    **dict.fromkeys(("quartet", "quartett", "quatuor", "quartets"), "quartet"),
    **dict.fromkeys(("quintet", "quintett", "quintets"), "quintet"),
    "trio": "trio",
    "serenata": "serenade",
}  # fmt: skip


#: Word to kind: the numbers of an opera or oratorio.
_EXCERPTS: dict[str, str] = {
    **dict.fromkeys(("aria", "arie", "air"), "aria"),
    **dict.fromkeys(("cavatina", "cavatine"), "cavatina"),
    **dict.fromkeys(("duet", "duo", "duett", "duetto", "duettino"), "duet"),
    **dict.fromkeys(("trio", "terzett", "terzetto"), "trio"),
    **dict.fromkeys(("quartet", "quartett", "quatuor"), "quartet"),
    **dict.fromkeys(("quintet", "quintett"), "quintet"),
    **dict.fromkeys(("sextet", "sextett", "sextuor"), "sextet"),
    **dict.fromkeys(("chorus", "choeur", "chor", "koor"), "chorus"),
    **dict.fromkeys(("overture", "ouverture"), "overture"),
    **dict.fromkeys(("finale", "final"), "finale"),
    "potpourri": "potpourri",
}

#: Word to kind: the dances and marches a title names after its own name.
_DANCES: dict[str, str] = {
    **dict.fromkeys(("waltz", "waltzes", "walzer", "valse", "vals"), "waltz"),
    **dict.fromkeys(("galop", "galopp"), "galop"),
    **dict.fromkeys(("march", "marsch"), "march"),
    "polka": "polka",
    "mazurka": "mazurka",
    "quadrille": "quadrille",
}


def _excerpt(text: str) -> str | None:
    """The kind of number ``text`` names after a colon, when what stands before
    it is a name ("Overture: Egmont" is not a piece of an overture)."""
    parent, colon, piece = text.partition(":")
    if not colon or not name_words(title_words(normalize_title(parent))):
        return None
    first = re.match(r"\W*([a-z]+)", piece)
    return _EXCERPTS.get(first.group(1)) if first else None


_per_title = lru_cache(maxsize=1 << 16)
"""For what is asked of a title's words again for every candidate it is compared with."""


@_per_title
def excerpts(words: frozenset[str]) -> frozenset[str]:
    """The kinds of number ``title_words`` name, one spelling each."""
    return frozenset(_EXCERPTS[w] for w in words if w in _EXCERPTS)


_POSTHUMOUS = frozenset({"posth", "posthumous"})


@_per_title
def kinds(words: frozenset[str]) -> frozenset[str]:
    """:func:`excerpts` and the dances: what a piece with a name of its own is,
    "polka" in "Sägerlust, polka"."""
    return excerpts(words) | {_DANCES[w] for w in words if w in _DANCES}


@_per_title
def own_names(words: frozenset[str]) -> frozenset[str]:
    """:func:`name_words` without the numbers of an opera and the dances: what a
    title calls the work itself, "norma" in "Norma: Aria"."""
    return frozenset(
        w
        for w in name_words(words)
        if w not in _EXCERPTS and w not in _DANCES and w not in _POSTHUMOUS and len(w) > 2
    )


@_per_title
def forms(words: frozenset[str]) -> frozenset[str]:
    """The forms ``title_words`` name, one spelling each ("ouverture" is "overture")."""
    return frozenset(_FORMS[w] for w in words if w in _FORMS)


@_per_title
def name_words(words: frozenset[str]) -> frozenset[str]:
    """``title_words`` without numbers and the words of a kind or scoring."""
    return frozenset(w for w in words if not w.isdigit() and w not in _KIND_WORDS and w not in _FORMS)


def names_a_work(words: frozenset[str]) -> bool:
    """Whether ``title_words`` hold a word besides a number and the work's kind
    and scoring: "Kreisleriana", "Planets", "English" in "3 English Dances"."""
    return any(not w.isdigit() and w not in _KIND_WORDS for w in words)


def _readings(title: str) -> tuple[frozenset[str], frozenset[str]]:
    """The words of a title and of its translation in parentheses, each of which
    the work may go by alone; two empty sets where the parentheses hold no title.
    What follows belongs to both: "THREE-CORNERED HAT (EL SOMBRERO DE TRES
    PICOS), SUITE NO. 2"."""
    nothing: frozenset[str] = frozenset()
    matches = list(_SECOND_TITLE.finditer(title))
    if len(matches) != 1 or not _TITLE_LIKE.search(matches[0].group(1).strip()):
        return nothing, nothing
    first, second, rest = title[: matches[0].start()], matches[0].group(1), title[matches[0].end() :]
    before, within = (title_words(normalize_title(f"{part} {rest}")) for part in (first, second))
    return before if names_a_work(before) else nothing, within if names_a_work(within) else nothing


def _numbers_of_the_whole(movement: re.Match[str] | None, composer: str | None) -> frozenset[tuple[str, str]]:
    """The catalogue numbers before a movement's colon that the movement does not
    give as its own: none for "Liebesträume, S. 541: 3. O lieb, S. 541"."""
    if movement is None:
        return frozenset()
    return frozenset(parse_catalogue(movement[1], composer)) - frozenset(
        parse_catalogue(movement[3], composer)
    )


def extract_features(
    raw_title: str,
    *,
    composer: str | None = None,
    structured: Iterable[str] = (),
    stated: Iterable[tuple[str, str]] = (),
) -> WorkFeatures:
    """The features of a title by ``composer`` (whose catalogues decide what a
    bare ``K``/``D``/``S`` means), plus the catalogue numbers a source states
    in ``structured`` fields of its own (IMSLP's "Opus/Catalogue Number") or
    has already normalised into ``stated`` pairs (Wikidata's codes, read by
    their catalogue item)."""
    text = strip_diacritics(raw_title).lower()
    spans: list[tuple[int, int]] = []

    derivation = derivation_of(raw_title)
    catalogues = _find_catalogue(text, composer, spans)
    if derivation is None:
        catalogues = _joined(_without_enclosing_sets(catalogues))
    opus_number, opus_letter, number, number_in_opus = _find_opus_and_number(text, spans)
    other_opus = _find_other_opus(text, opus_number, spans)
    pairs = [pair for field in structured for pair in sorted(parse_catalogue(field, composer))]
    for scheme, value in [*pairs, *stated]:
        if scheme == OPUS:
            # an opus stays on the opus rule (see match._identifier_score)
            if opus_number is None:
                opus_number, _, within = value.partition("/")
                if within and number is None:
                    number, number_in_opus = int(within), True
        elif (scheme, value) not in catalogues:
            catalogues.append((scheme, value))
    catalogues = _without_enclosing_sets(catalogues)
    musical_key = _find_key(text, spans)
    year = _year(text, spans)
    if derivation == "part" and (parent := _PART.search(text)) is not None:
        # "Allegro (from Brandenburg Concerto No. 3, BWV 1048)": the clause
        # names the parent, so two movements of it would look alike by title.
        spans.append(parent.span())

    normalized = normalize_title(raw_title)
    work_type = next((canon for canon, kws in _TYPES if any(kw in normalized for kw in kws)), None)

    # core_title: the normalized title minus the structured spans (but keeping
    # the type word and any nickname) — the residual for fuzzy comparison.
    chars = list(text)
    for start, end in spans:
        for i in range(start, end):
            chars[i] = " "
    core_title = normalize_title("".join(chars))

    sequence = _sequence(text) if number is None else None
    whole = _PIECE_OF.match(text)
    colon = _COLON.search(text)
    refs = frozenset(catalogues)
    movement = _MOVEMENT.match(text) if derivation is None else None
    parents = refs if derivation else _numbers_of_the_whole(movement, composer)
    catalogue_scheme, catalogue_number = catalogues[0] if catalogues else (None, None)
    catalogue_prefix = scheme_label(catalogue_scheme) if catalogue_scheme else None
    # a derived work and a piece of a larger one go by no translation alone
    plain = derivation is None and colon is None
    before_translation, translation = _readings("".join(chars) if plain else "")
    return WorkFeatures(
        normalized_title=normalized,
        core_title=core_title,
        work_type=work_type,
        opus_number=opus_number,
        catalogue_prefix=catalogue_prefix,
        catalogue_number=catalogue_number,
        musical_key=musical_key,
        number=number,
        identifiers=refs - parents,
        derivation=derivation,
        parent_identifiers=parents,
        sequence=sequence,
        voices=_voices(text),
        count=_count(text),
        key_letter=_key_letter(text) if musical_key is None else None,
        instruments=_instruments(text),
        year=year,
        words=title_words(core_title),
        words_as_written=title_words(core_title, as_written=True),
        opus_letter=opus_letter,
        number_in_opus=number_in_opus,
        other_opus=other_opus,
        excerpt=_excerpt(text),
        piece_of=title_words(normalize_title(whole.group(1))) if whole else frozenset(),
        before_translation=before_translation,
        translation=translation,
        arrangers=_arrangers(raw_title) if derivation == "arrangement" else frozenset(),
        movement=int(movement[2]) if movement else None,
        movement_words=title_words(normalize_title(movement[3])) if movement else frozenset(),
        before_colon=title_words(normalize_title("".join(chars[: colon.start()]))) if colon else frozenset(),
    )
