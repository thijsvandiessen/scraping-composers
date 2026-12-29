"""A writer for the part of the Access 2007 format ``stockholm.access`` reads, so
its tests need no database from the archive."""

from __future__ import annotations

import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

PAGE = 4096
_TYPES = {"bool": 1, "int": 3, "long": 4, "double": 7, "date": 8, "text": 10, "memo": 12}
_SIZES = {"int": 2, "long": 4, "double": 8, "date": 8}
_DELETED, _MOVED = 0x8000, 0x4000

Cell = bool | int | float | str | date | bytes | None


@dataclass(frozen=True)
class Column:
    name: str
    type: str


@dataclass(frozen=True)
class Table:
    columns: Sequence[Column]
    rows: Sequence[Sequence[Cell]]
    #: row numbers written as deleted, and as moved to another page
    deleted: frozenset[int] = frozenset()
    moved: frozenset[int] = frozenset()
    #: how many columns each row was written with, when columns came later
    stored: int | None = None


def compressed(text: str) -> bytes:
    """Text the way Access stores it when every character is Latin-1."""
    return b"\xff\xfe" + text.encode("latin-1")


def _encode(kind: str, cell: Cell) -> bytes:
    match kind:
        case "int":
            return struct.pack("<h", cell)
        case "long":
            return struct.pack("<i", cell)
        case "double":
            return struct.pack("<d", cell)
        case "date":
            assert isinstance(cell, date)
            return struct.pack("<d", (cell - date(1899, 12, 30)).days)
        case _:
            return cell if isinstance(cell, bytes) else str(cell).encode("utf-16-le")


def _row(table: Table, row: Sequence[Cell]) -> bytes:
    fixed, variable, offsets = b"", b"", list[int]()
    columns = list(zip(table.columns, row, strict=True))[: table.stored]
    fixed_size = sum(_SIZES.get(column.type, 0) for column, _ in columns)
    mask = 0
    for number, (column, cell) in enumerate(columns):
        is_set = bool(cell) if column.type == "bool" else cell is not None
        mask |= is_set << number
        if column.type in _SIZES:
            fixed += _encode(column.type, cell) if is_set else bytes(_SIZES[column.type])
        elif column.type != "bool":
            offsets.append(2 + fixed_size + len(variable))
            variable += _encode(column.type, cell) if is_set else b""
    ends = [*offsets, 2 + fixed_size + len(variable)]
    return (
        struct.pack("<H", len(columns))
        + fixed
        + variable
        + b"".join(struct.pack("<H", end) for end in reversed(ends))
        + struct.pack("<H", len(offsets))
        + mask.to_bytes((len(columns) + 7) // 8, "little")
    )


def data_page(owner: bytes, rows: Sequence[bytes], flags: Mapping[int, int] | None = None) -> bytes:
    page = bytearray(PAGE)
    page[0:2], page[4:8] = b"\x01\x01", owner
    page[12:14] = struct.pack("<H", len(rows))
    end = PAGE
    for index, row in enumerate(rows):
        end -= len(row)
        page[end : end + len(row)] = row
        page[14 + 2 * index : 16 + 2 * index] = struct.pack("<H", end | (flags or {}).get(index, 0))
    return bytes(page)


def _definition(table: Table) -> bytes:
    head = bytearray(63 + 12)  # one index, whose entry precedes the columns
    head[0:2] = b"\x02\x01"
    head[45:47], head[51:55] = struct.pack("<H", len(table.columns)), struct.pack("<I", 1)
    entries, names, fixed_offset, variable = b"", b"", 0, 0
    for number, column in enumerate(table.columns):
        entry = bytearray(25)
        entry[0] = _TYPES[column.type]
        entry[5:7] = struct.pack("<H", number)
        entry[7:9] = struct.pack("<H", variable)
        entry[21:23] = struct.pack("<H", fixed_offset)
        if column.type in _SIZES or column.type == "bool":
            entry[15] = 1
            fixed_offset += _SIZES.get(column.type, 0)
        else:
            variable += 1
        entries += entry
        name = column.name.encode("utf-16-le")
        names += struct.pack("<H", len(name)) + name
    return bytes(head) + entries + names


def access_file(tables: Mapping[str, Table], extra_pages: Sequence[bytes] = ()) -> bytes:
    """A database of *tables*. *extra_pages* follow the three every file has, so the
    first is page 3: long texts point to them."""
    pages = [b"\x00\x01\x00\x00Standard ACE DB\x00".ljust(PAGE, b"\x00"), bytes(PAGE), bytes(PAGE)]
    pages.extend(extra_pages)
    catalogue: list[Sequence[Cell]] = [(0, 5, "a query")]

    def add(table: Table, at: int | None = None) -> int:
        definition = _definition(table)
        first, rest = definition[:PAGE], definition[PAGE:]
        number = at if at is not None else len(pages)
        if at is None:
            pages.append(b"")
        if rest:  # runs on, after a header of its own
            first = first[:4] + struct.pack("<I", len(pages)) + first[8:]
            pages.append((b"\x02\x01" + bytes(6) + rest).ljust(PAGE, b"\x00"))
        pages[number] = first.ljust(PAGE, b"\x00")
        rows, flags = list[bytes](), dict[int, int]()
        for index, row in enumerate(table.rows):
            written = _row(table, row)
            if index in table.moved:
                pages.append(data_page(struct.pack("<I", number), [written], {0: _DELETED}))
                written = struct.pack("<I", (len(pages) - 1) << 8)
                flags[index] = _MOVED
            elif index in table.deleted:
                flags[index] = _DELETED
            rows.append(written)
        for start in range(0, len(rows), 40):
            chunk = {i - start: flag for i, flag in flags.items() if start <= i < start + 40}
            pages.append(data_page(struct.pack("<I", number), rows[start : start + 40], chunk))
        return number

    for name, table in tables.items():
        catalogue.append((add(table), 1, name))
    columns = (Column("Id", "long"), Column("Type", "int"), Column("Name", "text"))
    add(Table(columns, catalogue), at=2)
    return b"".join(pages)
