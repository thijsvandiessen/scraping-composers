"""What a World Composers letter page states: one row per composer, read as facts.

Each row has nine cells: ID, surname, forenames, birthplace, date of birth,
comments, where died, date of death, and a reference column the site leaves
empty. The values are as the compiler typed them; this module reads the shapes
a survey of all 50,525 rows (December 2026) found, and anything else is kept
verbatim in ``raw`` and claims nothing.

- dates: ``1924-08-24`` and ``1909.06.12`` (a ``00`` month or day is not
  known), a bare year, an English registration quarter (``4/6-1942``: April to
  June), and Russian dates in both calendars (``1900.03.07 [n.s.]; 1900.02.22
  [o.s.]``). The rest hedge: ``c.1829``, ``?1850``, ``1817 or 18``, ``after
  1711``, ``late C17``, a baptism or burial date. They state nothing for
  certain, so claim nothing.
- names: Grove's parentheses for names not used (``(Johann Christian)
  Ludwig``, ``H(arold) Temple``, a Spanish second surname ``Acha (Alemán)``),
  square brackets for everything else: other spellings (``[Alzedo]``), birth
  names (``[orig. Eordogh]``, ``[née Barnby]``), pseudonyms (``[ps. ...]``,
  ``[aka ...]``), titles (``[Sir]``, ``[Revd.]``) and generations (``[II]``,
  ``[jnr.]``). A ``?`` marks a doubt, and ``or``/``;`` an alternative.
- places: a town and then where it is (``Bolton, Lancs.``, ``Corfe, Somerset,
  nr Taunton``). The database lost some letters to ``?`` (``Ceské Bud?jovice``).
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import date

__all__ = [
    "Row",
    "aliases",
    "display_name",
    "is_complete",
    "iso_date",
    "parse_rows",
    "place_label",
    "surname",
]

_TAG = re.compile(r"<[^>]+>")
_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
_CELL = re.compile(r"<td[^>]*>(.*?)</td>", re.S | re.I)
_COUNT = re.compile(r"Number of records is (\d+)")
_FIELDS = 9


@dataclass(frozen=True)
class Row:
    id: int
    surname: str
    forenames: str
    birthplace: str
    birth_date: str
    comments: str
    death_place: str
    death_date: str


def _text(fragment: str) -> str:
    """Tag-free, unescaped, whitespace-collapsed text; ``&nbsp;`` reads as empty."""
    return " ".join(html.unescape(_TAG.sub("", fragment)).replace("\xa0", " ").split())


def parse_rows(page: str) -> list[Row]:
    """Every composer row on a letter page (the header row has no ``<td>``)."""
    rows: list[Row] = []
    for row in _ROW.findall(page):
        cells = [_text(cell) for cell in _CELL.findall(row)]
        if len(cells) != _FIELDS or not cells[0].isdigit():
            continue
        rows.append(Row(int(cells[0]), *cells[1:8]))
    return rows


def is_complete(page: str) -> bool:
    """Whether the page holds as many rows as it says it does."""
    found = _COUNT.search(page)
    return found is not None and len(parse_rows(page)) == int(found.group(1))


# -- dates -------------------------------------------------------------------

_YEAR = re.compile(r"^\d{4}$")
_YMD = re.compile(r"^(\d{4})[-.](\d{2})[-.](\d{2})$")
_QUARTER = re.compile(r"^(\d{1,2})/(\d{1,2})[-.](\d{4})$")
_CALENDARS = re.compile(r"^(\S+) \[n\.s\.\]; ?\S+ \[o\.s\.\]$", re.I)
#: Registration quarters that place a birth in the year registered. A birth
#: registered in January to March may have been in the December before.
_SAME_YEAR_QUARTERS = frozenset({(4, 6), (7, 9), (10, 12)})


def _year_month_day(year: str, month: str, day: str) -> str:
    """As much of a full date as it states: a ``00`` or impossible part is not known."""
    if month == "00" or not 1 <= int(month) <= 12:
        return year
    if day == "00":
        return f"{year}-{month}"
    try:
        return date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return year


def iso_date(value: str) -> str | None:
    """*value* as an ISO date to the precision it states for certain, else ``None``.

    A Russian date given in both calendars is read in the new style, the one
    every other date here is in.
    """
    value = " ".join(value.split())
    if (found := _CALENDARS.match(value)) is not None:
        value = found.group(1)
    if _YEAR.match(value):
        return value
    if (found := _YMD.match(value)) is not None:
        return _year_month_day(*found.groups())
    if (found := _QUARTER.match(value)) is not None:
        first, last, year = found.groups()
        return year if (int(first), int(last)) in _SAME_YEAR_QUARTERS else None
    return None


# -- names -------------------------------------------------------------------

_INNERMOST_BRACKET = re.compile(r"\[[^\[\]]*\]")
_PARENTHESISED = re.compile(r"\(([^()]*)\)")
_QUOTED = re.compile(r"\"[^\"]*\"")
#: Where an alternative starts: "Julie or ?Julia", "Abo; or D'Abo".
_ALTERNATIVE = re.compile(r";| or ")
_GENERATIONS = {"i": "I", "ii": "II", "iii": "III", "iv": "IV"}
#: Bracketed words that are not names: titles, ranks, "junior".
_NOT_NAMES = frozenset(
    {"sir", "dame", "lord", "lady", "revd.", "rev.", "canon", "fr.", "dr.", "mrs", "mrs.", "miss", "mr"}
    | {"abbé", "count", "comte", "conte", "baron", "prince", "princess", "duke", "marquis"}
    | {"jnr.", "jnr", "senr.", "senr", "jr.", "sr.", "regn.", "regn"}
)
#: Prefixes of a bracketed other name, and whether it is a pseudonym.
_PREFIXES = {
    "orig.": False,
    "née": False,
    "later": False,
    "or": False,
    "ps.": True,
    "pss.": True,
    "pseud.": True,
    "pseuds.": True,
    "aka": True,
    "a.k.a.": True,
}


#: What a name never holds: markup left by a bracket never closed, a list, a
#: title of nobility ("Prince of Saxe-Weimar").
_NOT_A_NAME = re.compile(r"[\[\](){}\"“”&/:,;]|\bof\b|\bor\b")


def _without_brackets(text: str) -> str:
    """*text* without its ``[...]``; from a bracket never closed on, nothing."""
    while _INNERMOST_BRACKET.search(text):
        text = _INNERMOST_BRACKET.sub(" ", text)
    return text.split("[")[0].replace("]", " ")


def _without_parentheses(text: str) -> str:
    return _PARENTHESISED.sub("", text).split("(")[0].replace(")", " ")


def _is_name(name: str) -> bool:
    words = name.lower().split()
    return (
        len(words) > 1
        and _NOT_A_NAME.search(name) is None
        and not any(word in _NOT_NAMES or word in _PREFIXES for word in words)
    )


def _bracketed(text: str) -> list[str]:
    """The contents of each top-level ``[...]`` in *text*, nested brackets included."""
    found: list[str] = []
    depth = 0
    start = 0
    for index, char in enumerate(text):
        if char == "[":
            if depth == 0:
                start = index + 1
            depth += 1
        elif char == "]" and depth:
            depth -= 1
            if depth == 0:
                found.append(text[start:index])
    return found


def _tidy(text: str) -> str:
    """No doubts, no stray spaces, and a name part that starts with a hyphen
    ("Hippolyte-André (-Jean) -Baptiste") joined to the one before."""
    return " ".join(text.replace("?", "").split()).replace(" -", "-").strip(" ,")


def _first_alternative(text: str) -> str:
    return _ALTERNATIVE.split(text, maxsplit=1)[0]


def _initials(text: str) -> str:
    """A lone letter left of a word ("H" of "H(arold)") written as an initial."""
    return " ".join(f"{word}." if len(word) == 1 and word.isupper() else word for word in text.split())


def _given(forenames: str) -> str:
    """The forenames the composer went by: no brackets, no names in
    parentheses, no title in front ("Mrs Eleanor")."""
    text = _first_alternative(_QUOTED.sub("", _without_brackets(forenames)))
    words = _tidy(_initials(_without_parentheses(text))).split()
    while words and words[0].lower() in _NOT_NAMES:
        words = words[1:]
    return " ".join(words)


def _family(surname: str) -> str:
    return _tidy(_without_parentheses(_first_alternative(_without_brackets(surname))))


def _join(given: str, family: str) -> str:
    """Given names then surname; a particle with an apostrophe ("d'") runs into it."""
    particle = given.split()[-1] if given else ""
    return f"{given}{family}" if len(particle) <= 3 and particle.endswith(("'", "’")) else f"{given} {family}"


def surname(row: Row) -> str:
    """The surname the composer is filed under, without other names or doubts."""
    return _family(row.surname)


def _generation(forenames: str) -> str | None:
    for inner in _bracketed(forenames):
        if (numeral := _GENERATIONS.get(inner.strip().lower())) is not None:
            return numeral
    return None


def display_name(row: Row) -> str | None:
    """The name the composer is filed under, or ``None`` with no forename.

    A surname alone, initials alone, and a title of nobility ("Duke of
    Aquitaine") are not names to key a person on. A
    generation (Grove's ``[i]``, ``[ii]``) is kept as a numeral, as Wikidata
    labels Johann Strauss II: it is what tells namesakes apart.
    """
    given, family = _given(row.forenames), _family(row.surname)
    if not family or not any(len(word.rstrip(".")) > 1 for word in given.split()):
        return None
    name = _join(given, family)
    if not _is_name(name):
        return None
    if (generation := _generation(row.forenames)) is not None:
        name = f"{name} {generation}"
    return name


def _unwrapped(text: str) -> str:
    """*text* with the names in parentheses kept: "H(arold)" is "Harold", and a
    second surname "(-Blin)" joins the first."""
    return _tidy(_PARENTHESISED.sub(lambda found: found.group(1), text))


def _other_names(cell: str) -> list[tuple[str, bool]]:
    """``(name, is_pseudonym)`` for each bracketed other name in a name cell."""
    found: list[tuple[str, bool]] = []
    for inner in _bracketed(cell):
        for part in inner.split(";"):
            words = part.split()
            if not words or "?" in part or '"' in part or "[" in part or words[0].lower() in _NOT_NAMES:
                continue
            pseudonym = _PREFIXES.get(words[0].lower())
            if pseudonym is not None:
                words = words[1:]
            name = _unwrapped(" ".join(words))
            if name[:1].isupper():
                found.append((name, bool(pseudonym)))
    return found


def aliases(row: Row, label: str) -> list[str]:
    """Other names the row gives the composer, in row order, without *label*.

    The fuller form with the names in parentheses ("Harold Temple Smith"), then
    other surnames and forenames in brackets put beside the name the composer
    went by. A pseudonym is a name of its own, kept only when it is more than
    one word.
    """
    given, family = _given(row.forenames), _family(row.surname)
    fuller_given = " ".join(
        word
        for word in _unwrapped(_first_alternative(_QUOTED.sub("", _without_brackets(row.forenames)))).split()
        if word.lower() not in _NOT_NAMES
    )
    fuller_family = _unwrapped(_first_alternative(_without_brackets(row.surname)))
    generation = _generation(row.forenames)
    found = [_join(fuller_given, fuller_family) + (f" {generation}" if generation else "")]
    for name, pseudonym in _other_names(row.surname):
        if pseudonym:
            found.append(name)
        else:
            found.append(_join(given, name))
    for name, pseudonym in _other_names(row.forenames):
        if pseudonym and " " in name:
            found.append(name)
        elif name.lower() not in _GENERATIONS:
            found.append(_join(name, family))
    seen = {label}
    kept: list[str] = []
    for name in (" ".join(name.split()) for name in found):
        if _is_name(name) and name not in seen:
            seen.add(name)
            kept.append(name)
    return kept


# -- places ------------------------------------------------------------------


def place_label(value: str) -> str | None:
    """The town a place cell names first, or ``None`` when it is in doubt.

    "Bolton, Lancs." is Bolton: a bare place links to the Wikidata place of
    the same name, and the county after it would only keep it from matching;
    so would a qualifier in parentheses ("(Upper) Broadheath"). Alternatives,
    doubts, lost letters and a region alone ("(Bavaria)") name no town.
    """
    town = _PARENTHESISED.sub("", _without_brackets(value).split(",")[0]).split("/")[0]
    if "?" in value or ";" in town or " or " in town or " now " in town or "(" in town or ")" in town:
        return None
    town = " ".join(town.split())
    return town if town[:1].isupper() else None
