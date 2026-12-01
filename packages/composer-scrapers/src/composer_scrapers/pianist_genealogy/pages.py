"""What a ``SelectedPianist.aspx`` page states: three ASP.NET grids, read as facts.

- ``GridView1``, one row: last and first name, an alternate name, birth and
  death date, nationality, occupation, a free-text note, and whether the
  author marked the research complete. An ID with nobody behind it is served
  with a 200 and no such grid.
- ``GridView2``: where the pianist taught, with position and years.
- ``GridView3``: the pianist's teachers, each as the teacher's own last and
  first name (the very fields of the teacher's page, so the two match
  exactly), a location and years. The rows carry no ID; their Select buttons
  are postbacks.

The values are as the author typed them. The shapes this module reads were
surveyed over a sample spread across the site; anything else is kept verbatim
in ``raw`` and claims nothing:

- dates: ``"24 July 1795"``, ``"July 1795"``, ``"1871"``, and the doubtful
  ``"24 Aug/6 Sept 1908"`` (Old and New Style), ``"27 Aug 1918 or 1919"``;
- first names: Grove's parenthesised names (``"(Johann Christian) Ludwig"``),
  a bracketed nickname (``"Gintautas [Gintas]"``), a particle that runs into
  the surname (``"Annie d'"`` + ``"Arco"``), and the placeholder ``"xxxx"``;
- alternate names: ``"Abeille, (Johann Christian) Ludwig"``, Grove's family
  numbering ``"Abel: (5) Johann Leopold Abel"``, a plain full name
  (``"Madeleine Lipatti"``), a note (``"Elizalde, Federico (jazz and classical)"``);
- study years: ``"1883-6"``, ``"1926-32"``, ``"1950"``, ``"until 1856"``.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import date

__all__ = [
    "Pianist",
    "Position",
    "Teacher",
    "aliases",
    "display_name",
    "has_pianist",
    "iso_date",
    "parse_pianist",
    "study_span",
]

_TAG = re.compile(r"<[^>]+>")
_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
_CELL = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
_PIANIST_GRID = "GridView1"
_TAUGHT_AT_GRID = "GridView2"
_TEACHERS_GRID = "GridView3"
_PIANIST_FIELDS = 9
_POSITION_FIELDS = 3
#: The Select button, then last name, first name, location, dates.
_TEACHER_FIELDS = 5
_COMPLETE = "True"

#: First names the author uses for "not known yet".
_PLACEHOLDERS = frozenset({"xxxx", "xxx", "?", "unknown"})

_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_MONTH = r"([A-Za-z]{3,9})\.?"
_DAY_MONTH_YEAR = re.compile(rf"^(\d{{1,2}})\s+{_MONTH}\s+(\d{{4}})$")
_MONTH_YEAR = re.compile(rf"^{_MONTH}\s+(\d{{4}})$")
_YEAR_ONLY = re.compile(r"^(\d{4})$")
_ANY_YEAR = re.compile(r"\b(\d{4})\b")
#: A date the author marks as uncertain states no year at all.
_DOUBT = re.compile(r"\b(?:c|ca|circa|or|before|after|by)\b|\?", re.I)

_SPAN = re.compile(r"^(\d{4})\s*[-–]\s*(\d{1,4})$")
_UNTIL = re.compile(r"^(?:until|graduated(?: in)?)\s+(\d{4})$", re.I)

_PARENTHESISED = re.compile(r"\(([^)]*)\)")
_BRACKETED = re.compile(r"\[([^\]]*)\]")
#: Grove's family numbering: "Abel: (5) Johann Leopold Abel".
_FAMILY_NUMBER = re.compile(r"^[^:]+:\s*\(\d+\)\s*")


@dataclass(frozen=True)
class Position:
    """A place the pianist taught at."""

    institution: str
    position: str
    dates: str

    def as_dict(self) -> dict[str, str]:
        return {"institution": self.institution, "position": self.position, "dates": self.dates}


@dataclass(frozen=True)
class Teacher:
    """One row of the teachers grid: the teacher's own name fields."""

    last_name: str
    first_name: str
    location: str
    dates: str

    @property
    def key(self) -> tuple[str, str]:
        return self.last_name, self.first_name


@dataclass(frozen=True)
class Pianist:
    id: int
    last_name: str
    first_name: str
    alternate_name: str
    birth_date: str
    death_date: str
    nationality: str
    occupation: str
    misc: str
    research_completed: bool
    taught_at: tuple[Position, ...]
    teachers: tuple[Teacher, ...]

    @property
    def key(self) -> tuple[str, str]:
        return self.last_name, self.first_name


def _text(fragment: str) -> str:
    """Tag-free, unescaped, whitespace-collapsed text; ``&nbsp;`` reads as empty."""
    return " ".join(html.unescape(_TAG.sub("", fragment)).replace("\xa0", " ").split())


def _grid(page: str, grid_id: str) -> list[list[str]]:
    """The data rows of a grid, header and "nothing found" rows left out by the caller."""
    found = re.search(rf'id="{grid_id}".*?</table>', page, re.S)
    if found is None:
        return []
    return [[_text(cell) for cell in _CELL.findall(row)] for row in _ROW.findall(found.group(0))]


def has_pianist(page: str) -> bool:
    """Whether the page holds a person (an unused ID's page has no first grid)."""
    return f'id="{_PIANIST_GRID}"' in page


def parse_pianist(pianist_id: int, page: str) -> Pianist | None:
    """The page's facts, or ``None`` when no person stands behind the ID."""
    rows = [row for row in _grid(page, _PIANIST_GRID) if len(row) == _PIANIST_FIELDS]
    if not rows or not rows[0][0]:
        return None
    last, first, alternate, born, died, nationality, occupation, misc, done = rows[0]
    return Pianist(
        id=pianist_id,
        last_name=last,
        first_name=first,
        alternate_name=alternate,
        birth_date=born,
        death_date=died,
        nationality=nationality,
        occupation=occupation,
        misc=misc,
        research_completed=done == _COMPLETE,
        taught_at=tuple(
            Position(*row) for row in _grid(page, _TAUGHT_AT_GRID) if len(row) == _POSITION_FIELDS and row[0]
        ),
        teachers=tuple(
            Teacher(*row[1:]) for row in _grid(page, _TEACHERS_GRID) if len(row) == _TEACHER_FIELDS and row[1]
        ),
    )


def iso_date(value: str) -> str | None:
    """*value* as an ISO date to the precision it states, or ``None`` when it
    states none for certain.

    Two calendars on one year ("24 Aug/6 Sept 1908") still state the year; two
    years, or a hedge ("c. 1800", "1918 or 1919"), state nothing.
    """
    value = value.strip()
    if (found := _DAY_MONTH_YEAR.match(value)) is not None:
        month = _MONTHS.get(found.group(2)[:3].lower())
        if month is not None:
            try:
                return date(int(found.group(3)), month, int(found.group(1))).isoformat()
            except ValueError:
                return found.group(3)
    if (found := _MONTH_YEAR.match(value)) is not None:
        month = _MONTHS.get(found.group(1)[:3].lower())
        if month is not None:
            return f"{found.group(2)}-{month:02d}"
    if (found := _YEAR_ONLY.match(value)) is not None:
        return found.group(1)
    if _DOUBT.search(value):
        return None
    years = set(_ANY_YEAR.findall(value))
    return years.pop() if len(years) == 1 else None


def study_span(value: str) -> tuple[str | None, str | None]:
    """The first and last year of study a teacher row states.

    A single year is both ("1950": studied then); ``"1883-6"`` expands its short
    end against the start. "Summer 1914 & 17" and the like state neither, and
    stay in ``raw``.
    """
    value = value.strip()
    if (found := _YEAR_ONLY.match(value)) is not None:
        return found.group(1), found.group(1)
    if (found := _SPAN.match(value)) is not None:
        start, short_end = found.group(1), found.group(2)
        end = start[: len(start) - len(short_end)] + short_end
        return (start, end) if end >= start else (None, None)
    if (found := _UNTIL.match(value)) is not None:
        return None, found.group(1)
    return None, None


def _join(first: str, last: str) -> str:
    """First then last name; a particle with an apostrophe runs into the surname."""
    if not first:
        return last
    return f"{first}{last}" if first.endswith(("'", "’")) else f"{first} {last}"


def display_name(pianist: Pianist) -> str | None:
    """The name the person is filed under, or ``None`` without a first name.

    Parenthesised and bracketed parts of the first name are names used less
    often (Grove's convention) and nicknames; they become aliases. A surname
    alone is not a name to key a person on, and neither is the author's
    placeholder.
    """
    first = _BRACKETED.sub("", _PARENTHESISED.sub("", pianist.first_name))
    first = " ".join(first.split())
    if not first or first.lower() in _PLACEHOLDERS or not pianist.last_name:
        return None
    return _join(first, pianist.last_name)


def _unwrapped(text: str) -> str:
    """*text* with parentheses dropped but their names kept, and notes removed.

    A parenthesised part that starts in lower case is a note
    ("(jazz and classical)"), not a name.
    """

    def keep_names(found: re.Match[str]) -> str:
        inner = found.group(1).strip()
        return inner if inner[:1].isupper() else ""

    return " ".join(_PARENTHESISED.sub(keep_names, text).split())


def _alternate_names(pianist: Pianist) -> list[str]:
    alternate = _unwrapped(_BRACKETED.sub("", _FAMILY_NUMBER.sub("", pianist.alternate_name)))
    if not alternate:
        return []
    if alternate.count(",") == 1:
        before, after = (part.strip() for part in alternate.split(","))
        # "Chadwick, George", "Siloti, Ilyitch": a surname, then given names.
        if " " not in before and (before == pianist.last_name or " " not in after):
            return [_join(after, before)]
    return [part.strip() for part in alternate.split(",")]


def aliases(pianist: Pianist, label: str) -> list[str]:
    """Other names the page gives the person, in page order, without *label*.

    The first name's fuller form ("Johann Christian Ludwig Abeille"), its
    nickname ("Gintas Abarius"), and the alternate name. A one-word alternate
    is a given name on its own and names nobody.
    """
    found: list[str] = []
    fuller = _unwrapped(_BRACKETED.sub("", pianist.first_name))
    if fuller:
        found.append(_join(fuller, pianist.last_name))
    found += [_join(nick.strip(), pianist.last_name) for nick in _BRACKETED.findall(pianist.first_name)]
    found += _alternate_names(pianist)
    seen = {label}
    kept: list[str] = []
    for name in found:
        if " " in name and name not in seen:
            seen.add(name)
            kept.append(name)
    return kept
