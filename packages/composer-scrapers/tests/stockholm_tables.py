"""The Stockholm database's tables, a handful of rows long, and a host serving them
as the Access file they come in."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date

import httpx
from access_file import Cell, Column, Table, access_file
from composer_scrapers.stockholm.access import Row

ACTOR = (
    "aktör_ID",
    "aktör_namn",
    "aktör_född",
    "aktör_död",
    "aktör_URL",
    "fk_aktör_typ_ID",
)
MAN, WOMAN, ORGANIZATION = 1, 2, 3
WIKIPEDIA = "https://sv.wikipedia.org/wiki"

#: Per table its columns, then its rows.
TABLES: Mapping[str, tuple[tuple[str, ...], tuple[tuple[Cell, ...], ...]]] = {
    "Aktör_typ": (
        ("aktör_typ_ID", "aktör_typ_eng"),
        ((MAN, "Man"), (WOMAN, "Woman"), (ORGANIZATION, "Organization")),
    ),
    "Aktör": (
        ACTOR,
        (
            (1, "Beethoven, Ludvig van", 1770, 1827, f"#{WIKIPEDIA}/Ludwig_van_Beethoven#", MAN),
            (2, "Söderman, August", 1832, 1876, None, MAN),
            (3, "Mendelssohn-Bartholdy, Felix", 1809, 1947, None, MAN),
            (4, "Strauss", None, None, None, MAN),
            (5, "A***", None, None, None, None),
            (6, "Kungl. Hovkapellet", None, None, None, ORGANIZATION),
            (7, "Ospecificerad orkester", None, None, None, ORGANIZATION),
            (8, "Nordqvist, Conrad", 1840, 1920, None, MAN),
            (9, "Michal [Michaëli], Louise", 1830, 0, None, WOMAN),
            (10, "Aulin, Tor", 1866, 1914, None, MAN),
            (11, "Dahlgren, Hr", None, None, None, MAN),
        ),
    ),
    "Instrument": (
        ("instrument_ID", "instrument_namn_eng"),
        ((7, "Vocal"), (10, "Violin"), (26, "Orchestra"), (43, "Conductor")),
    ),
    "Konserter": (
        ("konsert_ID", "konsert_namn", "konsert_datum", "fk_lokal_ID", "fk_konserttyp_ID"),
        (
            (902, "Symfonikonsert", date(1898, 4, 10), 28, 1),
            (901, "Matiné", date(1848, 5, 12), None, 2),
            (903, "Stor bal", date(1868, 10, 4), 28, 3),
            (904, "Utan datum", None, 28, 1),
        ),
    ),
    "Lokal": (("lokal_ID", "lokal_namn"), ((28, "Kungliga operan"),)),
    "Roll": (
        ("roll_ID", "roll_namn_eng"),
        ((1, "Producer"), (2, "Conductor/Leader"), (3, "Musician")),
    ),
    "Verk": (
        ("verk_ID", "verk_namn", "fk_aktör_ID"),
        (
            (1, "Symfoni nr 5 i C-moll", 1),
            (2, "Hör oss Svea", 2),
            (3, "Sång", 2),
            (4, "Champagne-galopp", 4),
            (5, "Folkvisa", None),
            (6, "Violinkonsert, E-moll", 3),
            (7, "Vals", 5),
            (8, "Festspel", 6),
        ),
    ),
    "konsert_aktör": (
        ("fk_konsert_ID", "fk_aktör_ID", "fk_roll_ID", "fk_instrument_ID"),
        (
            (902, 8, 2, None),
            (902, 6, 3, 26),
            (902, 7, 3, 26),
            (902, 10, 3, 10),
            (902, 9, 3, 7),
            (902, 8, 1, None),
            (902, 11, 3, None),
            (901, 9, 3, 7),
            (901, 9, 3, 7),
            (901, 8, 3, 43),
            (901, 6, 3, None),
            (903, 10, 3, 10),
        ),
    ),
    "konsert_verk": (
        ("konsert_verk_ID", "fk_konsert_ID", "fk_verk_ID"),
        (
            (52, 902, 6),
            (51, 902, 1),
            (53, 901, 2),
            (54, 901, 3),
            (55, 901, 4),
            (56, 901, 5),
            (57, 903, 1),
            (58, 904, 1),
            (59, 901, 7),
            (60, 901, 8),
        ),
    ),
    "konserttyp": (
        ("konserttyp_ID", "konserttyp_namn_eng"),
        ((1, "Symphony concert"), (2, "Concert"), (3, "Ball")),
    ),
}


def read(name: str) -> list[Row]:
    """One table's rows, as the Access reader gives them."""
    columns, rows = TABLES[name]
    return [
        {
            column: cell
            for column, cell in zip(columns, row, strict=True)
            if not isinstance(cell, bytes | float)
        }
        for row in rows
    ]


def database_file() -> bytes:
    def kind(name: str, rows: tuple[tuple[Cell, ...], ...], index: int) -> str:
        if name.endswith("_datum"):
            return "date"
        return "text" if any(isinstance(row[index], str) for row in rows) else "long"

    return access_file(
        {
            table: Table([Column(name, kind(name, rows, i)) for i, name in enumerate(columns)], rows)
            for table, (columns, rows) in TABLES.items()
        }
    )


def host(
    body: bytes | None = None, asked: list[str] | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    """The data service, which hands the file out from the university's storage."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "storage.example":
            return httpx.Response(200, content=database_file() if body is None else body)
        if asked is not None:
            asked.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://storage.example/stockholm.accdb"})

    return handler
