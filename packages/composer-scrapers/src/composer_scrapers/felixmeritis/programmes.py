"""The concerts, works and people of the Felix Meritis database.

A programme item names its composer twice: as printed, and as the person the
editors identified (``ref_persons``, whose names and years are IMSLP's). Only the
identified ones are used, and only those with more than a surname: seventy
composers are known as "Müller" or "Fischer" and nothing else.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from .. import SourceClaim, SourceRecord, SourceWorkMention
from .._titles import is_only_a_kind
from .fetch import BASE_URL
from .sqldump import Row
from .titles import english_title

Tables = Mapping[str, list[Row]]

VENUE = "Felix Meritis, Amsterdam"
#: A performer the editors did not identify gets a record from this many concerts on.
MIN_CONCERTS = 2

#: Between the spellings of one person: "Eijken, Johan Albert van:@:Eyken, Jan Albert van".
_SPELLINGS = ":@:"
_PERFORMING = frozenset({"Musician", "Vocals"})
_VOICE = "Vocals"


@dataclass(frozen=True)
class Person:
    id: int
    names: tuple[str, ...]
    born: int | None
    died: int | None
    links: tuple[str, ...]

    @property
    def name(self) -> str:
        return self.names[0]


@dataclass
class _Performer:
    name: str
    person: Person | None
    concerts: set[int] = field(default_factory=set[int])
    disciplines: set[str] = field(default_factory=set[str])


def _int(value: object) -> int:
    if not isinstance(value, int):
        raise TypeError(f"expected a whole number, got {value!r}")
    return value


def _str(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def is_full_name(name: str) -> bool:
    """Whether "Surname, Given" gives more than the surname."""
    return "," in name


def plain_name(printed: str) -> str:
    """ "Boom, H.M., van" as "Boom, H.M. van", the way the identified are written."""
    surname, *rest = (part.strip() for part in printed.split(","))
    return f"{surname}, {' '.join(rest)}" if any(rest) else surname


def discipline(role: Row) -> str:
    """ "piano", or for a singer the voice: "Vocals (Soprano)" is "soprano"."""
    english = _str(role["english"])
    if role["type"] == _VOICE:
        return english.partition("(")[2].rstrip(")").lower() or "voice"
    return {"Western concert flute": "flute"}.get(english, english.lower())


class Database:
    """The dump's tables, joined."""

    def __init__(self, tables: Tables) -> None:
        links: defaultdict[int, list[str]] = defaultdict(list)
        for row in tables["uris"]:
            if row["ref_table"] == "persons":
                links[_int(row["ref_id"])].append(_str(row["uri"]))
        self._persons = {
            (person_id := _int(row["persons_id"])): Person(
                id=person_id,
                names=tuple(plain_name(name) for name in _str(row["name"]).split(_SPELLINGS)),
                born=_int(row["birth_year"]) or None,  # 0 where unknown
                died=_int(row["death_year"]) or None,
                links=tuple(links[person_id]),
            )
            for row in tables["ref_persons"]
        }
        self._compositions = {row["composition_reference_id"]: row for row in tables["ref_compositions"]}
        self._dates = {_int(row["concert_id"]): _str(row["date"]) for row in tables["concerts"]}
        self._items = sorted(
            (row for row in tables["program_items"] if row["item_type"] == "musical performance"),
            key=lambda row: (_int(row["concert_id"]), _int(row["rank"]), _int(row["item_id"])),
        )
        self._concert_of = {_int(row["item_id"]): _int(row["concert_id"]) for row in self._items}
        self._credits = self._read_credits(tables)
        self.left_out: Counter[str] = Counter()
        self._works = [
            (item, *known) for item in self._items if (known := self._composer_and_title(item)) is not None
        ]

    def _read_credits(self, tables: Tables) -> dict[int, list[tuple[str, Person | None, str]]]:
        """Who played or sang each item: (name, person if identified, discipline)."""
        roles = {row["role_id"]: row for row in tables["ref_persons_roles"]}
        credits: defaultdict[int, list[tuple[str, Person | None, str]]] = defaultdict(list)
        for row in tables["items2persons"]:
            role = roles.get(row["persons_role"])
            printed = _str(row["verbatim_persons"])
            if role is None or role["type"] not in _PERFORMING or not printed:
                continue
            person = self._person(row["persons_id"])
            if person is not None and not is_full_name(person.name):
                person = None
            name = person.name if person is not None else plain_name(printed)
            credits[_int(row["item_id"])].append((name, person, discipline(role)))
        return dict(credits)

    def _person(self, ref: object) -> Person | None:
        return self._persons.get(ref) if isinstance(ref, int) else None

    def _composer_and_title(self, item: Row) -> tuple[Person, str] | None:
        """Whose work an item is, and which. None, counted, where that is not known."""
        composer = self._person(item["composer_persons_id"])
        title = english_title(_str(item["verbatim_title"]))
        if composer is None or not is_full_name(composer.name):
            self.left_out["no composer identified"] += 1
        elif title is None or is_only_a_kind(title):
            self.left_out["the title does not say which work"] += 1
        else:
            return composer, title
        return None

    def mentions(self) -> Iterator[SourceWorkMention]:
        """One work mention per identifiable work on a programme, with its concert."""
        for item, composer, title in self._works:
            item_id, concert_id = _int(item["item_id"]), _int(item["concert_id"])
            raw: dict[str, Any] = {
                "concert_id": str(concert_id),
                "url": f"{BASE_URL}/concerts/{concert_id}",
                "date": self._dates[concert_id],
                "venue": VENUE,
                "work": title,
                "printed_title": item["verbatim_title"],
                "composer": composer.name,
                "composer_id": composer.id,
                "printed_composer": item["verbatim_composer"],
                "soloists": [
                    {"name": name, "discipline": played}
                    for name, _, played in dict.fromkeys(self._credits.get(item_id, []))
                ],
            }
            # The opera an aria is from, say: related to the work, not the work.
            if reference := self._compositions.get(item["composition_reference_id"]):
                raw["reference"] = {"title": reference["title"], "url": reference["uri"] or None}
            yield SourceWorkMention(external_id=str(item_id), title=title, composer=composer.name, raw=raw)

    def records(self) -> Iterator[SourceRecord]:
        """A person record per composer of a loaded work and per known performer."""
        composers = {composer.id: composer for _, composer, _ in self._works}
        performers: dict[int | str, _Performer] = {}
        # A name some credits identify and others don't is one person.
        credited = (person for credits in self._credits.values() for _, person, _ in credits if person)
        identified = {person.name: person for person in (*credited, *composers.values())}
        for item_id, credits in self._credits.items():
            for name, person, played in credits:
                person = person or identified.get(name)
                key = person.id if person else name
                performer = performers.setdefault(key, _Performer(name, person))
                performer.disciplines.add(played)
                performer.concerts.add(self._concert_of[item_id])
        for person in composers.values():
            yield _record(person.name, person, performers.pop(person.id, None), composed=True)
        for performer in performers.values():
            known = performer.person or len(performer.concerts) >= MIN_CONCERTS
            if known and is_full_name(performer.name):
                yield _record(performer.name, performer.person, performer, composed=False)


def _record(
    name: str, person: Person | None, performer: _Performer | None, *, composed: bool
) -> SourceRecord:
    disciplines = sorted(performer.disciplines) if performer else []
    claims: list[SourceClaim] = []
    if composed:
        claims.append(SourceClaim("has_profession", "profession", "composer"))
    claims.extend(SourceClaim("performs_as", value=played) for played in disciplines)
    if person:
        if person.born:
            claims.append(SourceClaim("born_on", value=str(person.born)))
        if person.died:
            claims.append(SourceClaim("died_on", value=str(person.died)))
        claims.extend(SourceClaim("also_known_as", value=other) for other in person.names[1:])
    return SourceRecord(
        external_id=f"persons/{person.id}" if person else f"performers/{name}",
        name=name,
        url=f"{BASE_URL}/persons/{person.id}" if person else None,
        raw={
            "born": person.born if person else None,
            "died": person.died if person else None,
            "links": list(person.links) if person else [],
            "disciplines": disciplines,
            "concert_count": len(performer.concerts) if performer else 0,
        },
        claims=tuple(claims),
    )
