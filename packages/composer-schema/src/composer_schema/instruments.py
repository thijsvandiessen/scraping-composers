"""What a performer plays or sings: ``performs_as`` folded onto canonical instruments.

A ``performs_as`` claim is the credit as a source prints it, in its language and
casing: "Piano", "piano", "viool", "Sopraan", "Englischhorn", "flute/piccolo".
Kept verbatim, as every literal is, but a literal answers no question: "every
oboist" over free text is a ``LIKE`` across a dozen spellings in three languages.

Two questions are answered here.

:func:`canonical_instrument`
    Which one instrument (or voice) a credit names. It reuses
    :mod:`.instrumentation`'s table, which already folds "Klavier", "cor anglais"
    and "Pauken", and adds what scoring text never needs but credits do: the
    Dutch of the Concertgebouw archives, singers' credits ("vocals", "boy
    soprano"), and the period instruments a scoring rarely names.

:func:`family_of`
    Which instrument a player of it is, for teaching and doubling: an English
    hornist is an oboist who doubles, a piccolo player a flautist. Only modern
    doublings fold. A period instrument is its own family (a baroque oboist
    and a modern one study in separate traditions), except where the period
    instruments themselves are one tradition: a theorbo player is a lutenist.

Voices count as instruments here: a soprano has a teacher and a lineage just as
an oboist does. What is *not* an instrument is ``None``:

- roles that play nothing: conductor, dancer, narrator, producer, engineer,
  editor. They are credits for a person, not for what they play, and a speaking
  part has no lineage of its own to trace.
- ensembles and sections ("Orchestra", "Choir", "string quartet"): a credit
  for a group says what the group is, not what any member plays.
- anything the tables do not know. Nothing is guessed; the verbatim literal
  still carries it.

"Bass" is read as the voice, as :mod:`.instrumentation` reads it: in these
credits it stands beside soprano and tenor far more often than beside violin. A
double bassist is credited as "double bass" or "contrabass".
"""

from __future__ import annotations

import re

from .instrumentation import CATEGORIES, CONTAINS, ENSEMBLES, SECTIONS, category_for
from .text import strip_diacritics

#: Canonical instrument -> spellings performer credits use that the scoring
#: table does not. Inverted into :data:`_SPELLINGS`. Keyed and looked up on
#: :func:`_key`, so case, diacritics and punctuation never need listing.
_CREDITS: dict[str, tuple[str, ...]] = {
    # strings
    "violin": ("viool", "violino", "violon", "violinist", "violinsolist"),
    "viola": ("altviool", "altviolist"),
    "cello": ("cellist", "violoncel"),
    "double bass": ("contrabas", "jazz bass", "string bass", "upright bass"),
    "harp": ("harpe", "harpist"),
    "guitar": ("guitarist", "acoustic guitar", "gitaar", "guitare", "classical guitar"),
    "electric guitar": (),
    "bass guitar": ("electric bass",),
    "mandolin": ("mandoline",),
    "cimbalom": ("zimbal",),
    "zither": (),
    "harmonica": ("mondharmonica", "mundharmonika"),
    "theremin": (),
    # winds and brass
    "flute": ("flautist", "flutist", "fluitist", "fluit", "flote", "flute traversiere", "concert flute"),
    "bass flute": ("basfluit",),
    "recorder": ("blokfluit", "blockflote", "flauto dolce"),
    "oboe": ("hobo", "hautbois"),
    "english horn": ("engelse hoorn",),
    "oboe d'amore": ("oboe d amore",),
    "clarinet": ("klarinet", "clarinette"),
    "bass clarinet": ("basklarinet",),
    "e-flat clarinet": ("e flat clarinet", "eb clarinet"),
    "basset clarinet": ("bassetklarinette",),
    "bassoon": ("fagot", "basson"),
    "contrabassoon": ("contrafagot", "double bassoon"),
    "horn": ("hoorn", "cor", "french horn", "hoornist"),
    "vienna horn": ("wiener horn", "viennese horn"),
    "trumpet": ("trompet", "trompette"),
    "flugelhorn": ("flugel horn", "bugel"),
    "trombone": ("trombone tenor", "schuiftrompet"),
    "posthorn": ("post horn",),
    "tuba": (),
    "euphonium": (),
    "saxophone": ("saxofoon",),
    # keyboards
    "piano": ("klavier", "pianist", "pianoforte"),
    "prepared piano": (),
    "harpsichord": ("harpsichordist", "klavecinist", "klavecimbel", "clavecin", "clavicembalo"),
    "organ": (
        "organist",
        "orgel",
        "orgue",
        "organo",
        "pipe organ",
        "electric organ",
        "positive organ",
        "positief",
    ),
    "harmonium": (),
    "celesta": ("celeste",),
    "synthesizer": ("synth",),
    "keyboard": ("keyboards",),
    "ondes martenot": (),
    # percussion
    "percussion": ("slagwerk", "slagwerker", "percussie"),
    "timpani": ("pauken", "pauk"),
    "drums": ("drum set", "drum kit", "drumstel"),
    "tom-tom": ("tom tom", "tomtom"),
    "marimba": (),
    "vibraphone": (),
    "xylophone": (),
    # voices
    "voice": (
        "vocals",
        "vocalist",
        "background vocalist",
        "interprete vocal",
        "zang",
        "stem",
        "solo voice",
        "unspecified voice",
        "male voice",
    ),
    "soprano": ("sopraan", "sopran", "boy soprano", "soprano boy", "child soprano", "treble", "boy treble"),
    "mezzo-soprano": ("mezzosopraan", "mezzosoprano", "mezzo sopraan"),
    "alto": ("alt", "boy alto", "alto boy"),
    "contralto": ("contra alt", "kontraalt"),
    "countertenor": ("counter tenor", "contratenor"),
    "haute-contre": (),
    "tenor": ("tenore",),
    "baritone": ("bariton", "baritono"),
    "bass-baritone": ("bas bariton", "basbariton", "bassbariton", "bass baritone"),
    "bass": ("bas", "basso"),
    # period instruments: canonical in their own right
    "fortepiano": ("hammerklavier", "hammerflugel"),
    "tangent piano": ("tangentenflugel",),
    "clavichord": ("clavicord",),
    "virginal": ("virginals",),
    "spinet": (),
    "lute-harpsichord": ("lautenwerk",),
    "baroque violin": ("barokviool",),
    "baroque viola": (),
    "baroque cello": ("barokcello",),
    "violino piccolo": (),
    "violoncello piccolo": ("cello piccolo",),
    "viola d'amore": ("viola d amore",),
    "viola da gamba": ("gamba", "gambe", "bass viol", "viol", "basse de viole", "viola da gamba (bass)"),
    "treble viol": ("pardessus de viole",),
    "violone": (),
    "baroque flute": ("traverso", "flauto traverso", "traversflote", "baroque transverse flute"),
    "baroque oboe": ("barokhobo",),
    "oboe da caccia": (),
    "chalumeau": (),
    "musette": (),
    "baroque bassoon": (),
    "dulcian": ("dulciaan", "curtal"),
    "natural horn": ("naturhorn", "hand horn", "cor naturel"),
    "natural trumpet": ("baroque trumpet", "naturtrompete"),
    "cornetto": ("zink", "cornett"),
    "sackbut": ("baroque trombone",),
    "lute": ("luit", "laute", "luth"),
    "theorbo": ("theorbe", "tiorba", "chitarrone"),
    "archlute": ("arciliuto",),
    "baroque guitar": (),
    "vihuela": (),
    "cittern": (),
    "gittern": (),
    "psaltery": (),
    "hurdy-gurdy": ("draailier", "drehleier", "vielle a roue"),
    "glass harmonica": (),
    # traditional instruments: canonical in their own right
    "fiddle": (),
    "uilleann pipes": (),
    "bagpipes": ("bagpipe", "doedelzak"),
    "bodhran": (),
    "irish flute": (),
    "accordion": ("accordeon", "akkordeon"),
    "bandoneon": (),
    "sitar": (),
    "tabla": (),
    "shakuhachi": (),
    "biwa": (),
    "koto": (),
    "oud": (),
}

#: Instrument -> the instrument a player of it is: modern doubling only. Every
#: value is a family of its own (not a key), so :func:`family_of` is idempotent.
FAMILY: dict[str, str] = {
    "piccolo": "flute",
    "alto flute": "flute",
    "bass flute": "flute",
    "english horn": "oboe",
    "oboe d'amore": "oboe",
    "bass clarinet": "clarinet",
    "e-flat clarinet": "clarinet",
    "d clarinet": "clarinet",
    "basset horn": "clarinet",
    "basset clarinet": "clarinet",
    "contrabassoon": "bassoon",
    "soprano saxophone": "saxophone",
    "alto saxophone": "saxophone",
    "tenor saxophone": "saxophone",
    "baritone saxophone": "saxophone",
    "vienna horn": "horn",
    "piccolo trumpet": "trumpet",
    "bass trumpet": "trumpet",
    "cornet": "trumpet",
    "flugelhorn": "trumpet",
    "bass trombone": "trombone",
    "euphonium": "tuba",
    "tenor tuba": "tuba",
    "electric guitar": "guitar",
    "prepared piano": "piano",
    "celesta": "piano",
    "harmonium": "organ",
    "descant recorder": "recorder",
    "treble recorder": "recorder",
    "tenor recorder": "recorder",
    "bass recorder": "recorder",
    "snare drum": "percussion",
    "bass drum": "percussion",
    "cymbals": "percussion",
    "triangle": "percussion",
    "tambourine": "percussion",
    "tam-tam": "percussion",
    "crotales": "percussion",
    "glockenspiel": "percussion",
    "xylophone": "percussion",
    "vibraphone": "percussion",
    "marimba": "percussion",
    "drum": "percussion",
    "guiro": "percussion",
    "tom-tom": "percussion",
    # Period instruments that are one tradition among themselves.
    "theorbo": "lute",
    "archlute": "lute",
    "treble viol": "viola da gamba",
}

#: Scoring categories that name a part rather than an instrument someone plays:
#: the bass line and its realisation, "any melody instrument", a tape part, a
#: speaking part.
_NOT_PLAYED = frozenset({"basso continuo", "melody instrument", "tape", "speaker", "soloists", "strings"})

#: Words a credit adds around the instrument that say how it was played, not
#: what: "harpsichord continuo", "solo violin", "piano obbligato".
_MANNER = frozenset(
    {"solo", "soloist", "solist", "continuo", "obbligato", "obligato", "concertante", "1", "2"}
)

#: How a credit joins two things one person did: "flute/piccolo", "piano &
#: direction", "dirigent und violinsolist". Commas and semicolons too, since a
#: credit (unlike a scoring) never lists an orchestra's sections.
_JOINS = re.compile(r"\s*(?:/|;|,|&|\+|\band\b|\bund\b|\ben\b|\bet\b)\s*")
_PUNCTUATION = re.compile(r"[^\w\s]+")
_SPACES = re.compile(r"\s+")


def _key(raw: str) -> str:
    """*raw* as the tables here are keyed: casefolded, unaccented, unpunctuated."""
    text = _PUNCTUATION.sub(" ", strip_diacritics(raw.casefold().replace("ß", "ss")))
    return " ".join(_SPACES.split(text)).strip()


_SPELLINGS: dict[str, str] = {
    _key(spelling): canonical
    for canonical, spellings in _CREDITS.items()
    for spelling in (canonical, *spellings)
}

_GROUPS = ENSEMBLES | SECTIONS | frozenset(CONTAINS)


def _lookup(key: str) -> str | None:
    if not key:
        return None
    if (found := _SPELLINGS.get(key)) is not None:
        return found
    category = category_for(key)
    if category is None or category in _GROUPS or category in _NOT_PLAYED:
        return None
    return category


def canonical_instrument(raw: str) -> str | None:
    """The one instrument or voice *raw* credits, or ``None``.

    ``None`` for a role that plays nothing, an ensemble, a credit naming two
    instruments (use :func:`instruments_in`), or a spelling the tables do not
    know. A canonical name maps to itself.
    """
    key = _key(raw)
    if (found := _lookup(key)) is not None:
        return found
    words = [word for word in key.split(" ") if word not in _MANNER]
    return _lookup(" ".join(words)) if len(words) < len(key.split(" ")) else None


def instruments_in(raw: str) -> tuple[str, ...]:
    """Every instrument *raw* credits, in order: "flute/piccolo" is both, and
    "conductor and piano soloist" is the piano. Empty when it names none."""
    whole = canonical_instrument(raw)
    if whole is not None:
        return (whole,)
    found = (canonical_instrument(part) for part in _JOINS.split(raw.casefold()))
    return tuple(dict.fromkeys(name for name in found if name is not None))


def family_of(instrument: str) -> str:
    """The instrument a player of *instrument* is (see :data:`FAMILY`); an
    instrument with no doubling family is its own."""
    return FAMILY.get(instrument, instrument)


def known_instruments() -> frozenset[str]:
    """Every canonical name :func:`canonical_instrument` can return."""
    from_scoring = {
        name
        for name in (category_for(spelling) for spelling in CATEGORIES)
        if name is not None and name not in _GROUPS and name not in _NOT_PLAYED
    }
    return frozenset(_CREDITS) | frozenset(from_scoring)
