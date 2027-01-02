"""Score a work mention against candidate works and decide the outcome.

Hard identifiers dominate: a shared external id (a Wikidata item, a
MusicBrainz work, an ISWC), a shared catalogue number (BWV/KV/D/...) or an
opus number is near-certain identity, and a *conflicting* one is near-certain
non-identity. A range or list (``BWV 1046-1051``) is a value of its own, so a
set and a piece inside it conflict like two different numbers. A part,
arrangement or version never matches the work it derives from, though they
share its number; between two derived works the title decides. Absent those,
the work type, number and key sharpen a fuzzy ``difflib`` comparison of the
residual title. Thresholds split the score into
auto-match / needs-review / create-new; they are deliberately simple constants
so they can be tuned and re-applied via ``rematch``.
"""

from __future__ import annotations

import re
import uuid
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache

from composer_schema.catalogues import is_catalogue_set
from cydifflib import SequenceMatcher

from .extract import WorkFeatures, excerpts, forms, kinds, name_words, names_a_work, own_names

AUTO_THRESHOLD = 0.90
REVIEW_THRESHOLD = 0.60
#: The most a title comparison scores when only one side says which work of
#: its kind it is (see ``_one_sided``): review at best.
ONE_SIDED_CAP = 0.89


#: Identifier schemes that name one work across sources, with the score a
#: shared one gives. Anything else in ``WorkFeatures.identifiers`` is a
#: catalogue number.
EXTERNAL_SCHEMES: dict[str, float] = {"wikidata": 0.99, "musicbrainz": 0.99, "iswc": 0.99}
CATALOGUE_SCORE = 0.97
#: Two titles sharing an opus that seem to name different pieces of it: a
#: person decides.
OPUS_DOUBT_SCORE = 0.80
#: Plurals that make a title of an opus the set, not one of its pieces.
_SETS = frozenset(
    {
        "quartets", "quartette", "quintets", "trios", "sonatas", "sonaten", "concertos", "concerti",
        "konzerte", "songs", "lieder", "gesange", "romances", "dances", "tanze", "pieces", "stucke",
        "rhapsodies", "humoresques", "waltzes", "preludes", "etudes", "nocturnes", "mazurkas",
        "marches", "impromptus", "intermezzi", "ballades",
    }
)  # fmt: skip
#: The kinds a composer's works are numbered through: there is one Symphony No. 5.
NUMBERED_KINDS = frozenset({"symphony", "concerto"})


@dataclass(frozen=True)
class Candidate:
    """An existing work to match against. ``features`` carries every
    identifier the work has accumulated, not just its title's."""

    work_id: uuid.UUID
    features: WorkFeatures


@dataclass(frozen=True)
class MatchResult:
    status: str  # auto_matched | needs_review | created
    score: float
    method: str
    work_id: uuid.UUID | None  # the matched work (None when creating new / under review)
    candidate_work_id: uuid.UUID | None  # best near-miss, for the reviewer


def _schemes(ids: frozenset[tuple[str, str]]) -> dict[str, set[str]]:
    by_scheme: dict[str, set[str]] = {}
    for scheme, value in ids:
        by_scheme.setdefault(scheme, set()).add(value)
    return by_scheme


def _shared_scheme_conflict(a: frozenset[tuple[str, str]], b: frozenset[tuple[str, str]]) -> str | None:
    """A scheme both sides number, with no value in common."""
    if not (a and b):
        return None
    ours, theirs = _schemes(a), _schemes(b)
    return next((s for s in sorted(ours.keys() & theirs.keys()) if not ours[s] & theirs[s]), None)


def _derivation_score(a: WorkFeatures, b: WorkFeatures) -> tuple[float, str] | None:
    """A part/arrangement/version shares its parent's number but is not it.
    Between two derived works, different parents or arrangers settle it; otherwise their
    own titles ("Allegro" vs "Adagio") decide."""
    if a.derivation != b.derivation:
        return 0.05, "derivation_conflict"
    if _shared_scheme_conflict(a.parent_identifiers, b.parent_identifiers) is not None:
        return 0.05, "parent_conflict"
    if _other_arranger(a, b):
        return 0.05, "arranger_conflict"
    return None


def _other_arranger(a: WorkFeatures, b: WorkFeatures) -> bool:
    """Two arrangements that name who made them, and nobody twice: "PICTURES AT
    AN EXHIBITION (ARR. Ravel)" and "(ARR. Leonardi)". One name may be spelt in
    two ways ("Schönberg" / "Schoenberg")."""
    if not (a.arrangers and b.arrangers):
        return False
    return not any(title_ratio(x, y) >= _ONE_ARRANGER for x in a.arrangers for y in b.arrangers)


def _external_score(a: WorkFeatures, b: WorkFeatures) -> tuple[float, str] | None:
    """A shared external id."""
    shared = {scheme for scheme, _ in a.identifiers & b.identifiers}
    return next(((value, scheme) for scheme, value in EXTERNAL_SCHEMES.items() if scheme in shared), None)


#: The words of a tempo or a place in the whole, which many movements share.
_TEMPO = frozenset(
    [
        "allegro",
        "allegretto",
        "andante",
        "andantino",
        "adagio",
        "larghetto",
        "largo",
        "lento",
        "moderato",
        "presto",
        "vivace",
        "vivo",
        "animato",
        "maestoso",
        "cantabile",
        "sostenuto",
        "grazioso",
        "espressivo",
        "agitato",
        "brio",
        "fuoco",
        "moto",
        "molto",
        "poco",
        "assai",
        "meno",
        "piu",
        "non",
        "troppo",
        "ma",
        "con",
        "e",
        "un",
        "tempo",
        "quasi",
        "finale",
        "live",
    ]
)


def _same_movement_name(a: WorkFeatures, b: WorkFeatures) -> bool:
    """Whether two movements share half the words of the shorter name, tempos
    aside: "5. Agnes" / "4. Agnes", not "1. Allegro con brio" / "4. Andante con moto"."""
    ours, theirs = (name_words(f.movement_words) - _TEMPO for f in (a, b))
    return bool(ours & theirs) and 2 * len(ours & theirs) >= min(len(ours), len(theirs))


def _two_movements(a: WorkFeatures, b: WorkFeatures, one_whole: bool) -> tuple[float, str] | None:
    """Two titles that both name a movement by its place. Editions number a set
    differently, so a shared name outweighs another number."""
    if a.movement != b.movement:
        return None if _same_movement_name(a, b) else (0.05, "movement_conflict")
    return (0.95, "movement") if one_whole and a.movement_words & b.movement_words else None


def _movement_or_whole(piece: WorkFeatures, other: WorkFeatures) -> tuple[float, str] | None:
    """A movement beside a title that names none by its place: the whole, or the
    movement alone, by its number in the opus or by its name."""
    if other.number_in_opus and not piece.number_in_opus:
        if other.number != piece.movement or _is_set(other):  # "6 Lieder, Op. 17 No. 1-6"
            return 0.05, "movement_conflict"
        return (0.94, "movement") if other.opus_number == piece.opus_number else None
    if (piece.movement_words - piece.before_colon) & other.words:
        return None
    return 0.05, "movement_conflict"


def _movement_score(a: WorkFeatures, b: WorkFeatures) -> tuple[float, str] | None:
    """A movement is not the whole it is from, nor another movement of it:
    "Symphony No. 5, Op. 67: 1. Allegro con brio" / "Symphony No. 5, Op. 67".
    "Nocturne, Op. 9 No. 2" may be "3 Nocturnes, Op. 9: 2. Nocturne"."""
    if a.movement is None and b.movement is None:
        return None
    ours, theirs = a.identifiers | a.parent_identifiers, b.identifiers | b.parent_identifiers
    if _shared_scheme_conflict(ours, theirs) is not None:
        return 0.05, "parent_conflict"
    if a.movement is not None and b.movement is not None:
        return _two_movements(a, b, one_whole=bool(ours & theirs))
    return _movement_or_whole(a, b) if a.movement is not None else _movement_or_whole(b, a)


def _strong_id_score(a: WorkFeatures, b: WorkFeatures) -> tuple[float, str] | None:
    """A shared catalogue number, or one scheme numbered differently on each side."""
    if not (a.identifiers and b.identifiers):
        return None
    if a.identifiers & b.identifiers:
        return CATALOGUE_SCORE, "catalogue"
    if (conflict := _shared_scheme_conflict(a.identifiers, b.identifiers)) is not None:
        return 0.05, "external_conflict" if conflict in EXTERNAL_SCHEMES else "catalogue_conflict"
    return None


#: How alike two spellings of one arranger's surname are, at least.
_ONE_ARRANGER = 0.8

#: Pieces taken from, or written for, a larger work under the same opus.
EXTRACTS = frozenset({"overture", "suite"})


def _opus_in_doubt(a: WorkFeatures, b: WorkFeatures) -> bool:
    """Whether two titles of one opus may be different pieces: they name
    different forms ("Capriccio brillante, Op. 22" / "Serenade, Op. 22"), only
    one gives the opus a letter and their words differ or name no work ("Suite
    for Piano, Op. 98" / "Suite for Orchestra, Op. 98b", but not Brahms's Haydn
    Variations as Op. 56 and Op. 56a), only one is numbered and is the only
    overture or an overture of other names, or only one is a numbered piece of the opus, of another name or
    form ("Valse triste, Op. 44 No. 1" / "Kuolema, Op. 44"). Another name alone
    proves nothing: "Die Hebriden, Ouvertüre" and "The Hebrides" are one work."""
    ours, theirs = forms(a.words), forms(b.words)
    if ours and theirs and not ours & theirs:
        return True
    if a.number is not None and a.number == b.number:
        return False  # "Leonore Overture No. 3" as Op. 72 and as Op. 72b
    if _one_letter(a, b) and (a.words != b.words or not name_words(a.words)):
        return True
    if (a.number is None) == (b.number is None):
        return False
    if a.number_in_opus != b.number_in_opus:
        return ours != theirs or not name_words(a.words) or name_words(a.words) != name_words(b.words)
    return "overture" in ours ^ theirs or (
        # "Overture No. 3 to Fidelio (Leonore), Op. 72b" / "[Fidelio]: Overture, Op. 72b"
        "overture" in ours & theirs and name_words(a.words) != name_words(b.words)
    )


def _another_piece(numbered: WorkFeatures, other: WorkFeatures) -> bool:
    """Whether only ``numbered`` gives a number and ``other``, of the same opus,
    is not that piece: the whole set ("At the Ball, Op. 38 No. 3" / "6 Romances,
    Op. 38"), a piece in another key, or, for a numbered overture, an opera or
    overture of another name ("Leonore Overture No. 3, Op. 72b" / "[Fidelio]:
    Overture, Op. 72b")."""
    if numbered.number is None or other.number is not None:
        return False
    if numbered.number_in_opus:
        ours, theirs = _key_note(numbered), _key_note(other)
        return _is_set(other) or (ours is not None and theirs is not None and ours != theirs)
    ours_named, theirs_named = name_words(numbered.words), name_words(other.words)
    return "overture" in forms(numbered.words) and bool(theirs_named) and not ours_named & theirs_named


def _is_set(features: WorkFeatures) -> bool:
    """Whether a title is of several pieces: "6 Romances", "String Quartets"."""
    return features.count is not None or bool(features.words & _SETS)


def _one_letter(a: WorkFeatures, b: WorkFeatures) -> bool:
    return (a.opus_letter is None) != (b.opus_letter is None)


def _one_extract(a: WorkFeatures, b: WorkFeatures) -> bool:
    """Whether only one title is an overture or a suite."""
    return bool((forms(a.words) ^ forms(b.words)) & EXTRACTS)


def _one_overture_number(a: WorkFeatures, b: WorkFeatures) -> bool:
    """Whether both are the same numbered overture. Its number is steadier than
    the letter: "Leonore Overture No. 3" is Op. 72b to most sources, Op. 72a to
    some."""
    return a.number is not None and a.number == b.number and "overture" in forms(a.words) & forms(b.words)


def _opuses(features: WorkFeatures) -> set[str]:
    return {opus for opus in (features.opus_number, features.other_opus) if opus is not None}


def _opus_conflict(a: WorkFeatures, b: WorkFeatures) -> tuple[float, str] | None:
    """What tells two works apart by their opus numbers alone."""
    if not _opuses(a) & _opuses(b):
        return 0.10, "opus_conflict"
    differ = a.number is not None and b.number is not None and a.number != b.number
    if differ or _another_piece(a, b) or _another_piece(b, a):
        return 0.15, "opus_number_conflict"  # same opus, different work within it
    if _one_overture_number(a, b):
        return None
    if a.opus_letter and b.opus_letter and a.opus_letter != b.opus_letter:
        return 0.10, "opus_conflict"  # "Op. 72a" is not "Op. 72b"
    if _one_letter(a, b) and _one_extract(a, b):
        return 0.10, "opus_conflict"  # "Nutcracker Suite, Op. 71a" is not "The Nutcracker, Op. 71"
    return None


def _opus_score(a: WorkFeatures, b: WorkFeatures) -> tuple[float, str] | None:
    if not (a.opus_number and b.opus_number):
        return None
    if (conflict := _opus_conflict(a, b)) is not None:
        return conflict
    if _opus_in_doubt(a, b):
        return OPUS_DOUBT_SCORE, "opus_doubt"
    # of several works under one opus, the one of the same name, then of the same
    # form, and an overture before the opera it is from
    if name_words(a.words) & name_words(b.words):
        return (0.93 if _one_extract(a, b) else 0.94), "opus"
    if forms(a.words) & forms(b.words):
        return 0.93, "opus"
    return 0.92, "opus"


#: Works that are a suite themselves, so that "Karelia" and "Karelia Suite" are
#: one work: each is a suite on Wikidata, or is published as one. Their
#: ``name_words``, in the languages the sources write them in.
_OWN_SUITES = frozenset(
    frozenset(name.split())
    for name in (
        "planets", "planeten", "planetes", "karelia", "scheherazade", "dolly", "children corner",
        "lieutenant kije", "leutnant kije", "masques bergamasques", "pelleas melisande",
        "tombeau couperin", "carnival animals", "carnaval animaux", "karneval tiere", "caucasian sketches",
        "scenes pittoresques", "scenes alsaciennes", "jeux enfants", "holberg time", "holbergs time",
        "holbergs zeit", "holbergs tid", "shylock", "kyllikki", "king christian", "kung kristian",
        "belshazzar feast", "rakastava", "lemminkainen", "summer day", "beni mora",
    )
)  # fmt: skip
#: "Scheherazade, symphonic suite": the kind of work it is, not an extract.
_SYMPHONIC = frozenset({"symphonic", "symphonique", "symphonische", "sinfonische"})


#: "Valse triste aus der Suite Kuolema": a piece from a suite, not a suite.
_FROM_A_SUITE = re.compile(r"^(?:(?!suite).)*\w\s+(?:aus|from)\b.*\bsuite")


def _names_a_suite(features: WorkFeatures) -> bool:
    """Whether a title is of a suite, German compounds ("Konzertsuite") included."""
    # In this order: it is asked for every candidate, and few titles have the word.
    return _has_suite_word(features.words) and not _FROM_A_SUITE.match(features.normalized_title)


@lru_cache(maxsize=1 << 16)
def _has_suite_word(words: frozenset[str]) -> bool:
    return any(word.endswith(("suite", "suiten", "suites")) for word in words)


def _suite_conflict(a: WorkFeatures, b: WorkFeatures) -> tuple[float, str] | None:
    """A suite drawn from a larger work is not that work: "Der Rosenkavalier:
    Suite, Op. 59" / "Der Rosenkavalier, Op. 59". Only for titles that share a
    name, since "Holberg Suite, Op. 40" is "Aus Holbergs Zeit, Op. 40", and not
    for a work that is a suite itself."""
    if _names_a_suite(a) == _names_a_suite(b):
        return None
    suite, whole = (a, b) if _names_a_suite(a) else (b, a)
    name = name_words(whole.words)
    if not name & name_words(suite.words) or suite.words & _SYMPHONIC:
        return None
    if any(own <= name for own in _OWN_SUITES):
        return None
    return 0.15, "suite_conflict"


def _piece_conflict(a: WorkFeatures, b: WorkFeatures) -> tuple[float, str] | None:
    """One piece of a work is not that work: "[Lady Macbeth of Mtsensk]:
    Interlude" / "Lady Macbeth of Mtsensk". Not for an overture, since
    "[Coriolan]: Overture" is "Coriolan"."""
    for piece, whole in ((a, b), (b, a)):
        if piece.piece_of and piece.piece_of == whole.words and "overture" not in forms(piece.words):
            return 0.15, "piece_conflict"
    return None


def _identifier_score(a: WorkFeatures, b: WorkFeatures) -> tuple[float, str] | None:
    """The score decided by hard identifiers, or by one title naming a suite or
    a piece from the other's work; None when nothing settles it."""
    if a.derivation is not None or b.derivation is not None:
        return _derivation_score(a, b)
    return (
        _external_score(a, b)
        or _movement_score(a, b)
        or _strong_id_score(a, b)
        or _suite_conflict(a, b)
        or _opus_score(a, b)
        or _piece_conflict(a, b)
    )


def _conflict_factor(a: WorkFeatures, b: WorkFeatures) -> float:
    """What the title ratio is multiplied by for the details that tell two
    titles apart.

    A differing number or key has always counted. The others were measured on
    corpus-labelled pairs (#184): each tells apart pairs one catalogue lists
    as two works and almost never pairs an identifier ties together -- a
    place in a series ("Sonate VI" / "Sonate I"), a voice count ("6vv" /
    "4vv"), a stated year ("(1904)" / "(1906)"), a count of pieces ("7 Songs"
    / "3 Songs"), the kind of work ("String Quintet" / "String Quartet"), a
    key's note where a mode is missing ("in F" / "in D"), a numbered set
    against one piece of it ("Concertos, BWV 1046-1051" / "Concerto No. 1"),
    and instruments
    neither title's set of which holds the other's ("for violin and
    orchestra" / "for piano and orchestra"; "Violin Sonata" leaves the piano
    out of "Sonata for violin and piano" and is no conflict).
    """
    factor = 1.0
    halving = (
        (a.number, b.number),
        (a.sequence, b.sequence),
        (a.voices, b.voices),
        (a.year, b.year),
        (a.count, b.count),
        (a.work_type, b.work_type),
    )
    for ours, theirs in halving:
        if ours is not None and theirs is not None and ours != theirs:
            factor *= 0.5
    if _set_and_single(a, b) or _set_and_single(b, a):
        factor *= 0.5
    if (
        a.instruments
        and b.instruments
        and not (a.instruments <= b.instruments or b.instruments <= a.instruments)
    ):
        factor *= 0.5
    if _another_excerpt(a, b) or _another_excerpt(b, a) or _unlike_names(a, b)[0]:
        factor *= 0.5
    if a.musical_key and b.musical_key and a.musical_key != b.musical_key:
        factor *= 0.7
    if _key_notes_differ(a, b):
        factor *= 0.7
    return factor


#: Works that are an overture themselves, not the overture to an opera or a play's
#: music, so that "Coriolan" may be "[Coriolan]: Overture". Their ``name_words``.
_OWN_OVERTURES = frozenset(
    frozenset(name.split())
    for name in (
        "coriolan", "coriolanus", "weihe hauses", "consecration house", "namensfeier", "hebrides", "hebriden",
        "fingal cave", "fingals hohle", "ruy blas", "schone melusine", "fair melusine", "meeresstille",
        "calm sea", "waverley", "waverly", "king lear", "roi lear", "rob roy", "corsaire", "francs juges",
        "carnaval romain", "roman carnival", "cockaigne", "froissart", "husitska",
    )
)  # fmt: skip


def _another_excerpt(piece: WorkFeatures, other: WorkFeatures) -> bool:
    """Whether ``piece`` is a number of a larger work and ``other`` is not that
    number: the opera itself ("Norma: Aria" / "NORMA"), another number of it
    ("Norma: Duet") or a title that names no opera ("Lodoïska: Overture" /
    "Overture in G major"). "Coriolan: Overture" is "Coriolan Overture", and may
    be "Coriolan"."""
    if piece.excerpt is None:
        return False
    if not own_names(other.words):
        return True
    if other.excerpt is not None:
        return other.excerpt != piece.excerpt
    if piece.excerpt == "overture" and any(own <= name_words(other.words) for own in _OWN_OVERTURES):
        return False
    return piece.excerpt not in excerpts(other.words)


#: Two words at least this alike may be one name in two languages or spellings
#: ("Hebriden" / "Hebrides", "Guillaume" / "William"), and less alike two names
#: ("signor" / "inganno").
_SAME_NAME = 0.62


#: Names spelt alike that are two places: Gluck wrote an Iphigénie for each.
_TWO_PLACES = (frozenset({"aulide", "aulis"}), frozenset({"tauride", "tauris"}))


def _same_name(a: str, b: str) -> bool:
    aulis, tauris = _TWO_PLACES
    if (a in aulis and b in tauris) or (a in tauris and b in aulis):
        return False
    return title_ratio(a, b) >= _SAME_NAME


def _unlike_names(a: WorkFeatures, b: WorkFeatures) -> tuple[bool, bool]:
    """For two titles of the same number of an opera, or the same dance: whether
    no name of one resembles any of the other, and whether each has a name that
    resembles none of the other's.

    "Overture Jessonda" / "Overture Alruna" and "Sägerlust, polka" / "Neujahrs
    polka" are alike only in what they are. "Iphigenie in Aulis: Overture" and
    "Iphigénie en Tauride: Overture" share a name, so a person decides. A shared number or key may still
    make two names one, so those are left to the other details."""
    if not kinds(a.words) & kinds(b.words):
        return False, False
    same_number = a.number is not None and a.number == b.number
    if same_number or (a.musical_key is not None and a.musical_key == b.musical_key):
        return False, False
    ours, theirs = own_names(a.words), own_names(b.words)
    if not ours or not theirs:
        return False, False
    alike = [(x, y) for x in ours for y in theirs if _same_name(x, y)]
    return not alike, ours > {x for x, _ in alike} and theirs > {y for _, y in alike}


def _set_and_single(a: WorkFeatures, b: WorkFeatures) -> bool:
    """``a`` is a numbered set ("Brandenburg Concertos, BWV 1046-1051") and
    ``b`` names one piece ("Brandenburg Concerto No. 1"): the one is part of the
    other, linked ``part_of`` once ``b``'s work carries its single number, but
    never the same work."""
    if b.number is None and b.sequence is None:
        return False
    return any(is_catalogue_set(value) for _, value in a.identifiers)


def _one_sided(a: WorkFeatures, b: WorkFeatures) -> bool:
    """Whether one title says which work of its kind it is and the other does
    not: a number, a place in a series or a key on one side only, or the
    composer's catalogue or opus number. "Overture in G minor" and
    "Overture", "Symphony No. 75" and "Symphony in D major", "Magnificat,
    H. 74" and "Magnificat" (Charpentier wrote ten): the one names a work, the
    other could be any of several. Whether the composer has only the one is
    for :func:`same_title` to check."""
    return _numbered(a) != _numbered(b) or any(
        (ours is None) != (theirs is None)
        for ours, theirs in (
            (a.number, b.number),
            (a.sequence, b.sequence),
            (a.musical_key or a.key_letter, b.musical_key or b.key_letter),
        )
    )


def _title_score(a: WorkFeatures, b: WorkFeatures, ratio: float) -> float:
    """The fuzzy score for a title ``ratio``, sharpened by number, key and type.
    Never decreases as ``ratio`` grows, so an upper bound on the ratio bounds it."""
    ratio *= _conflict_factor(a, b)
    bonus = 0.0
    if a.work_type and a.work_type == b.work_type:
        bonus += 0.05
    if a.number is not None and a.number == b.number:
        bonus += 0.05
    if a.musical_key and a.musical_key == b.musical_key:
        bonus += 0.05
    value = min(1.0, ratio + bonus)
    if _one_sided(a, b) or _unlike_names(a, b)[1]:
        # the title alone never auto-matches what it does not pin down
        value = min(value, ONE_SIDED_CAP)
    return value


def _key_note(features: WorkFeatures) -> str | None:
    """The key's note, mode aside: "f" for "in F", "b flat" for "B flat minor"."""
    if features.key_letter is not None:
        return features.key_letter
    if features.musical_key is not None:
        return features.musical_key.rsplit(" ", 1)[0]
    return None


def _key_notes_differ(a: WorkFeatures, b: WorkFeatures) -> bool:
    """Two keys on different notes where at least one gives no mode ("in F");
    two full keys are compared, mode and all, above."""
    if a.key_letter is None and b.key_letter is None:
        return False
    ours, theirs = _key_note(a), _key_note(b)
    return ours is not None and theirs is not None and ours != theirs


def title_ratio(a: str, b: str) -> float:
    """``difflib``'s similarity ratio of two core titles, the same either way round.

    ``SequenceMatcher(None, a, b).ratio()`` is not symmetric: its greedy
    longest-block search can find more of ``b`` in ``a`` than of ``a`` in
    ``b`` ("symphony symphony" vs "no": 0.105 one way, 0.211 the other). A
    mention would then score differently against a work than the work against
    it, so whether two works matched depended on which was ingested first.
    Comparing in a fixed order makes the score a function of the pair alone,
    at the cost of one comparison as before.

    The matcher is ``cydifflib``'s, a compiled ``difflib`` that returns the same
    ratios several times faster: this comparison is about half of a rebuild's load
    time (#386)."""
    first, second = (a, b) if a <= b else (b, a)
    return SequenceMatcher(None, first, second).ratio()


def _length_bound(a: str, b: str) -> float:
    """``SequenceMatcher(None, a, b).real_quick_ratio()`` without building the
    matcher: no ratio can exceed what the shorter string's length allows."""
    total = len(a) + len(b)
    return 2.0 * min(len(a), len(b)) / total if total else 1.0


def _chars_bound(a: Counter[str], b: str) -> float:
    """``SequenceMatcher(None, a, b).quick_ratio()`` for ``a``'s characters:
    no ratio can exceed the characters the two have in common."""
    total = a.total() + len(b)
    return 2.0 * (a & Counter(b)).total() / total if total else 1.0


def score(a: WorkFeatures, b: WorkFeatures) -> tuple[float, str]:
    """Similarity of two works in [0, 1] with the method that decided it."""
    if (identified := _identifier_score(a, b)) is not None:
        return identified
    return _title_score(a, b, title_ratio(a.core_title, b.core_title)), "title_fuzzy"


@dataclass(frozen=True)
class Best:
    """A finished search: the best score, the method that gave it and the
    index of its candidate (-1 when nothing scored)."""

    score: float = 0.0
    method: str = "new"
    index: int = -1


class _Best:
    """The best candidate so far, by index. Equal scores go to the earlier
    candidate, and nothing scoring 0 replaces "new" -- as in a plain scan
    that keeps the first strictly better score."""

    def __init__(self, start: Best) -> None:
        self.score, self.method, self.index = start.score, start.method, start.index

    def beaten_by(self, value: float, index: int) -> bool:
        return value > self.score or (value == self.score and self.index != -1 and index < self.index)

    def offer(self, value: float, method: str, index: int) -> None:
        if self.beaten_by(value, index):
            self.score, self.method, self.index = value, method, index


def _compare_titles(
    features: WorkFeatures, candidates: list[Candidate], bounds: list[tuple[float, int]], best: _Best
) -> None:
    """Offer the title-only candidates (``(score bound, index)``), most promising
    first, until no bound can beat the best; each core title is compared once."""
    title = features.core_title
    chars = Counter(title)
    ratios: dict[str, float] = {}
    for bound, index in sorted(bounds, key=lambda b: (-b[0], b[1])):
        if not best.beaten_by(bound, index):
            if bound < best.score:
                return  # sorted: no later bound beats it either
            continue
        other = candidates[index].features
        ratio = ratios.get(other.core_title)
        if ratio is None:
            if not best.beaten_by(
                _title_score(features, other, _chars_bound(chars, other.core_title)), index
            ):
                continue
            ratio = title_ratio(title, other.core_title)
            ratios[other.core_title] = ratio
        best.offer(_title_score(features, other, ratio), "title_fuzzy", index)


def search(features: WorkFeatures, candidates: list[Candidate], indices: Iterable[int], start: Best) -> Best:
    """The best of ``start`` and the candidates at ``indices``.

    The same as taking :func:`score` against every candidate in turn, the
    first of equal best scores winning. A prolific composer has thousands of
    candidates, though, and the ``difflib`` comparison is nearly all the cost,
    so the candidates the identifiers don't settle are compared most-promising
    first (by an upper bound on their score), and only while a bound can still
    beat the best so far (#366).
    """
    best = _Best(start)
    bounds: list[tuple[float, int]] = []
    for index in indices:
        other = candidates[index].features
        if (identified := _identifier_score(features, other)) is not None:
            best.offer(*identified, index)
        else:
            bounds.append(
                (_title_score(features, other, _length_bound(features.core_title, other.core_title)), index)
            )
    _compare_titles(features, candidates, bounds, best)
    return Best(best.score, best.method, best.index)


def best_match(features: WorkFeatures, candidates: list[Candidate]) -> tuple[float, str, uuid.UUID | None]:
    """The highest-scoring candidate: (score, method, work_id)."""
    best = search(features, candidates, range(len(candidates)), Best())
    return best.score, best.method, candidates[best.index].work_id if best.index != -1 else None


def classify(score_value: float) -> str:
    if score_value >= AUTO_THRESHOLD:
        return "auto_matched"
    if score_value >= REVIEW_THRESHOLD:
        return "needs_review"
    return "created"


def _numbered(features: WorkFeatures) -> bool:
    """Whether a work has a catalogue or opus number. An external id is not one:
    it says nothing about the numbers another title gives, so "Symphony No. 5"
    with a Wikidata item may still be "Symphony No. 5, GMW 44"."""
    return features.opus_number is not None or any(
        scheme not in EXTERNAL_SCHEMES for scheme, _ in features.identifiers | features.parent_identifiers
    )


def _agrees(a: WorkFeatures, b: WorkFeatures) -> bool:
    """No key, number, place in a series, voice count or year tells them apart."""
    pairs = (
        (a.musical_key, b.musical_key),
        (_key_note(a), _key_note(b)),
        (a.number, b.number),
        (a.sequence, b.sequence),
        (a.voices, b.voices),
        (a.year, b.year),
    )
    return all(ours is None or theirs is None or ours == theirs for ours, theirs in pairs)


def same_title(features: WorkFeatures, candidates: list[Candidate]) -> uuid.UUID | None:
    """The one work two wordings of a title both name, if any.

    "Kreisleriana, Op. 16" and "`Kreisleriana` (1838)", "PLANETS, THE, OP. 32"
    and "[The Planets]", "TRISTAN UND ISOLDE, WWV 90" and "Opera `Tristan und
    Isolde` (1854-59)", "BARTERED BRIDE, THE" and "The Bartered Bride": the
    wording differs enough (an article moved to the end, brackets, a label
    such as "Opera" or "for piano", a number on one side) for the fuzzy score
    to send them to review. When their words agree (order, number spelling,
    labels and a stated year aside), nothing tells them apart, and the
    composer has no other work of those words, they are one work.

    Two numbered titles are left to their numbers. A title with no number on
    either side must name a work by more than its kind ("Impromptu for piano" does
    not), and neither side may give a number, a place in a series or a key the
    other lacks (a key may be missing when both give the number). A generic title
    ("String Quartet") is shared by many works of a prolific composer and so never
    qualifies, unless both titles give its number among the composer's symphonies
    or concertos: "Symphony No. 5" and "Symphony No. 5 in C sharp minor" are one
    when the composer has a single such work. A number within an opus ("Op. 59 No.
    1") is not one of those. Parts, arrangements and versions are left to the
    derivation rules; "Overture" and "Suite" count as words, so "[Candide]:
    Overture" stays apart from "CANDIDE". On corpus-labelled pairs (#184) this
    fires for 0.1% of pairs one catalogue lists as two works, most of them one
    work listed twice.
    """
    if not features.words or features.derivation is not None:
        return None
    alike = _of_the_same_words(features, candidates)
    if len(alike) > 1 and names_a_work(features.words) and not _numbered(features):
        # "Roman Carnival" twice, once as Op. 9: the numbered one is the work
        alike = [c for c in alike if _numbered(c.features)]
    if len(alike) != 1:
        return None
    other = alike[0].features
    if other.derivation is not None or not _agrees(features, other) or _says_more(features, other):
        return None
    if _numbered(other) and _numbered(features):
        return None
    if not _pinned(features, other):
        return None
    return alike[0].work_id


def _of_the_same_words(features: WorkFeatures, candidates: list[Candidate]) -> list[Candidate]:
    """The candidates whose title has the words of ``features``. Those that also
    give its number go before those that give none, and those that write the
    words the same before those in another language ("Ouverture 'Leonore' Nr. 3"
    / "Leonore Overture for Orchestra No. 3")."""
    alike = [
        c
        for c in candidates
        if c.features.words == features.words
        and _title_song(c.features) == _title_song(features)
        and not _numbered_apart(features, c.features)
    ] or [c for c in candidates if _share_a_reading(features, c.features)]
    if features.number is not None and not features.number_in_opus:
        alike = [c for c in alike if c.features.number == features.number] or alike
    return [c for c in alike if c.features.words_as_written == features.words_as_written] or alike


def _title_song(features: WorkFeatures) -> bool:
    """A piece named as its work is, "The Sound of Music: The Sound of Music":
    its words are the musical's, but it is not the musical."""
    return bool(features.words) and features.before_colon == features.words


def _share_a_reading(a: WorkFeatures, b: WorkFeatures) -> bool:
    """Whether a title and its translation say one is the other: "PINES OF ROME
    (PINI DI ROMA)" and "The Pines of Rome". Two that share only what is in
    parentheses may share a remark: "Il trovatore (arias, fragments)" and "Don
    Carlos (arias, fragments)"."""
    if _numbered_apart(a, b):
        return False
    titles_a, titles_b = {a.words, a.before_translation}, {b.words, b.before_translation}
    shared = titles_a & (titles_b | {b.translation}) | titles_b & {a.translation}
    return bool(shared - {frozenset()}) and a.words != b.words


def _pinned(a: WorkFeatures, b: WorkFeatures) -> bool:
    """Whether two titles of the same words say which work they mean: by a name,
    by its number among the composer's works, or by a catalogue or opus number
    on one side -- but "Concerto No. 8" is not "Concerto, Op. 3 No. 8"."""
    if names_a_work(a.words) or _same_place(a, b):
        return True
    return (_numbered(a) or _numbered(b)) and a.number_in_opus == b.number_in_opus


def _numbered_apart(a: WorkFeatures, b: WorkFeatures) -> bool:
    """Two numbers in one series of the composer's works: "Symphony No. 4" is
    no other wording of "Symphony No. 5", nor "Leonore Overture No. 2" of
    "Leonore Overture No. 3". A number within an opus says nothing here."""
    in_series = not (a.number_in_opus or b.number_in_opus)
    return in_series and a.number is not None and b.number is not None and a.number != b.number


def _place(features: WorkFeatures) -> int | None:
    """The number among the composer's symphonies or concertos, if the title gives it."""
    if features.number_in_opus or features.work_type not in NUMBERED_KINDS:
        return None
    return features.number


def _same_place(a: WorkFeatures, b: WorkFeatures) -> bool:
    return _place(a) is not None and a.work_type == b.work_type and _place(a) == _place(b)


def _says_more(a: WorkFeatures, b: WorkFeatures) -> bool:
    """A number, a place in a series or a key on one side only; a key says
    nothing more once both give the same number, nor a place within the opus once
    both titles name the piece ("Legend, Op. 54 No. 5" / "Legend")."""
    pairs: list[tuple[object, object]] = [(a.sequence, b.sequence)]
    if not (names_a_work(a.words) and (a.number_in_opus or b.number_in_opus)):
        pairs.append((a.number, b.number))
    if not _same_place(a, b):
        pairs.append((_key_note(a), _key_note(b)))
    return any((ours is None) != (theirs is None) for ours, theirs in pairs)


def resolve(features: WorkFeatures, candidates: list[Candidate]) -> MatchResult:
    """Decide what to do with a mention given its candidate works."""
    return decide(features, candidates, search(features, candidates, range(len(candidates)), Best()))


def _brings_a_number(features: WorkFeatures, near: WorkFeatures, method: str) -> bool:
    """Whether a title gives a number and ``near``, the closest work by title
    alone, has none, or an external id and ``near`` has neither. Two numbers in
    different schemes ("Op. 32" / "D. 550") may still name one work, so those
    stay in review."""
    if method != "title_fuzzy" or _numbered(near):
        return False
    return _numbered(features) or bool(features.identifiers and not near.identifiers)


def _is_the_whole_of(features: WorkFeatures, near: WorkFeatures, candidates: list[Candidate]) -> bool:
    """Whether a title names the work that ``near``, the closest one, is only a
    piece of, and the composer has no work of that title yet: "PORGY AND BESS"
    beside "[Porgy and Bess]: Summertime"."""
    return (
        features.derivation is None
        and features.words == near.before_colon
        and names_a_work(features.words)
        and not any(c.features.words == features.words and not _title_song(c.features) for c in candidates)
    )


def decide(features: WorkFeatures, candidates: list[Candidate], best: Best) -> MatchResult:
    """What to do with a mention whose best candidate is ``best``.

    A catalogue or opus number (or an external id) that none of the works has is
    a new work, however much the title is like an unnumbered one. In review the
    number would have no work, so every later mention of it would land in review
    too: "BWV 1042" beside "Violin Concerto No. 2 in E", over and over. So is an
    opera the composer has only arias of."""
    best_score, method = best.score, best.method
    work_id = candidates[best.index].work_id if best.index != -1 else None
    status = classify(best_score)
    if status == "auto_matched":
        return MatchResult(status, best_score, method, work_id, work_id)
    if (same := same_title(features, candidates)) is not None:
        return MatchResult("auto_matched", best_score, "same_title", same, same)
    if status == "needs_review":
        near = candidates[best.index].features
        if not (_brings_a_number(features, near, method) or _is_the_whole_of(features, near, candidates)):
            return MatchResult(status, best_score, method, None, work_id)
    return MatchResult("created", best_score, "new", None, None)
