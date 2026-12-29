"""Reading the tables of a Microsoft Access database (``.accdb``).

The archive publishes its database as the Access file it was kept in and nothing
else. No maintained Python package reads one (``access-parser`` loses every date
before 1900, which is nearly all of these), so this reads the part of the format
the file uses: unencrypted Access 2007+ tables of numbers, dates, text and long
text. The layout is the one the mdbtools project documents
(https://github.com/mdbtools/mdbtools/blob/dev/HACKING.md); on the archive's file
the result equals ``mdb-export``'s.
"""

from __future__ import annotations

import struct
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta

Value = int | str | date | None
Row = dict[str, Value]

PAGE_SIZE = 4096
_MAGIC = b"\x00\x01\x00\x00Standard ACE DB\x00"
_DATA_PAGE = b"\x01\x01"
_TABLE_PAGE = b"\x02\x01"
#: The page that defines ``MSysObjects``, the catalogue of the file's tables.
_CATALOGUE_PAGE = 2
_TABLE_OBJECT = 1

_BOOLEAN, _INT, _LONG, _DATE, _TEXT, _MEMO = 1, 3, 4, 8, 10, 12
_EPOCH = date(1899, 12, 30)

#: Flags on a row's offset in its page, and the bits that hold the offset. The place
#: a row was moved to is flagged deleted, so it is read once, through its pointer.
_DELETED, _MOVED, _OFFSET = 0x8000, 0x4000, 0x1FFF
#: Flags on a long text's length: stored in the row, or whole on one other page.
_INLINE, _ONE_PAGE, _LENGTH = 0x80000000, 0x40000000, 0x3FFFFFFF


@dataclass(frozen=True)
class _Column:
    name: str
    type: int
    number: int
    fixed: bool
    fixed_offset: int
    variable_index: int


def _u16(data: bytes, at: int) -> int:
    return int.from_bytes(data[at : at + 2], "little")


def _u32(data: bytes, at: int) -> int:
    return int.from_bytes(data[at : at + 4], "little")


def _text(data: bytes) -> str:
    """UTF-16, or its compressed form: Latin-1 after a ``FF FE`` mark, with a zero
    byte switching to UTF-16 and back."""
    if not data.startswith(b"\xff\xfe"):
        return data.decode("utf-16-le")
    parts: list[str] = []
    at, compressed = 2, True
    while at < len(data):
        if compressed:
            end = data.find(b"\x00", at)
            end = len(data) if end == -1 else end
            parts.append(data[at:end].decode("latin-1"))
        else:
            end = at
            while end < len(data) and data[end] != 0:
                end += 2
            parts.append(data[at:end].decode("utf-16-le"))
        at, compressed = end + 1, not compressed
    return "".join(parts)


class AccessDatabase:
    """The tables of one ``.accdb`` file held in memory."""

    def __init__(self, data: bytes) -> None:
        if not data.startswith(_MAGIC):
            raise ValueError("not an Access 2007+ database")
        self._data = data
        self._data_pages: defaultdict[int, list[int]] = defaultdict(list)
        for number in range(len(data) // PAGE_SIZE):
            page = self._page(number)
            if page.startswith(_DATA_PAGE):
                self._data_pages[_u32(page, 4)].append(number)
        self._tables = {
            str(row["Name"]): row["Id"] & 0xFFFFFF
            for row in self._rows(_CATALOGUE_PAGE)
            if row["Type"] == _TABLE_OBJECT and isinstance(row["Id"], int)
        }

    def table(self, name: str) -> list[Row]:
        """Every row of the table, by column name. A missing table is an error."""
        if name not in self._tables:
            raise KeyError(f"no table {name!r} in the Access database")
        return list(self._rows(self._tables[name]))

    def _page(self, number: int) -> bytes:
        return self._data[number * PAGE_SIZE : (number + 1) * PAGE_SIZE]

    def _definition(self, number: int) -> bytes:
        """A table's definition, which may run on over several pages."""
        page = self._page(number)
        definition = page
        while True:
            if not page.startswith(_TABLE_PAGE):
                raise ValueError(f"page {number} defines no table")
            if not (number := _u32(page, 4)):
                return definition
            page = self._page(number)
            definition += page[8:]

    def _columns(self, table: int) -> list[_Column]:
        definition = self._definition(table)
        count, indexes = _u16(definition, 45), _u32(definition, 51)
        at = 63 + 12 * indexes
        name_at = at + 25 * count
        columns: list[_Column] = []
        for start in range(at, name_at, 25):
            length = _u16(definition, name_at)
            name = definition[name_at + 2 : name_at + 2 + length].decode("utf-16-le")
            name_at += 2 + length
            columns.append(
                _Column(
                    name=name,
                    type=definition[start],
                    number=_u16(definition, start + 5),
                    fixed=bool(definition[start + 15] & 1),
                    fixed_offset=_u16(definition, start + 21),
                    variable_index=_u16(definition, start + 7),
                )
            )
        return columns

    def _rows(self, table: int) -> Iterator[Row]:
        columns = self._columns(table)
        for number in self._data_pages[table]:
            page = self._page(number)
            for index in range(_u16(page, 12)):
                flags = _u16(page, 14 + 2 * index)
                if flags & _DELETED:
                    continue
                record = self._record(page, index)
                if flags & _MOVED:  # the row outgrew its page and left a pointer
                    record = self._pointed_at(_u32(record, 0))
                yield self._row(record, columns)

    @staticmethod
    def _record(page: bytes, index: int) -> bytes:
        """One row's bytes. Rows fill a page from its end, so each stops where the
        one before it starts."""
        start = _u16(page, 14 + 2 * index) & _OFFSET
        end = _u16(page, 12 + 2 * index) & _OFFSET if index else PAGE_SIZE
        return page[start:end]

    def _row(self, record: bytes, columns: list[_Column]) -> Row:
        """A row: its column count, the fixed-size values, the others, and from the
        end back a bit per column that is set, how many others there are and where
        each starts."""
        stored = _u16(record, 0)
        null_mask = len(record) - (stored + 7) // 8
        variable = _u16(record, null_mask - 2)
        # variable + 1 offsets, the last one where the values end
        offsets = [_u16(record, null_mask - 4 - 2 * i) for i in range(variable + 1)]
        row: Row = {}
        for column in columns:
            # a column added after the row was written is not in its mask
            is_set = column.number < stored and bool(
                record[null_mask + column.number // 8] & 1 << column.number % 8
            )
            if column.type == _BOOLEAN:
                row[column.name] = int(is_set)
            elif not is_set:
                row[column.name] = None
            elif column.fixed:
                row[column.name] = self._value(column, record[2 + column.fixed_offset :])
            elif column.variable_index < variable:
                start, end = offsets[column.variable_index : column.variable_index + 2]
                row[column.name] = self._value(column, record[start:end])
        return row

    def _value(self, column: _Column, data: bytes) -> Value:
        """The value of one of the types read here; None for any other."""
        match column.type:
            case t if t == _INT:
                return int.from_bytes(data[:2], "little", signed=True)
            case t if t == _LONG:
                return int.from_bytes(data[:4], "little", signed=True)
            case t if t == _DATE:
                return _EPOCH + timedelta(days=int(struct.unpack_from("<d", data)[0]))
            case t if t == _TEXT:
                return _text(data)
            case t if t == _MEMO:
                return _text(self._long_text(data))
            case _:
                return None

    def _long_text(self, data: bytes) -> bytes:
        size, pointer = _u32(data, 0), _u32(data, 4)
        if size & _INLINE:
            return data[12 : 12 + (size & _LENGTH)]
        if size & _ONE_PAGE:
            return self._pointed_at(pointer)[: size & _LENGTH]
        parts: list[bytes] = []
        while pointer:
            part = self._pointed_at(pointer)
            pointer = _u32(part, 0)
            parts.append(part[4:])
        return b"".join(parts)[: size & _LENGTH]

    def _pointed_at(self, pointer: int) -> bytes:
        return self._record(self._page(pointer >> 8), pointer & 0xFF)
