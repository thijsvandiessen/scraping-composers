"""Tests for reading an Access file, over files ``access_file.py`` writes."""

from __future__ import annotations

import struct
from datetime import date

import pytest
from access_file import Column, Table, access_file, compressed, data_page
from composer_scrapers.stockholm.access import AccessDatabase

INLINE, ONE_PAGE = 0x80000000, 0x40000000


def _memo(size: int, pointer: int = 0, inline: bytes = b"") -> bytes:
    return struct.pack("<III", size, pointer, 0) + inline


def _read(table: Table, extra_pages: tuple[bytes, ...] = ()) -> list[dict[str, object]]:
    return [dict(row) for row in AccessDatabase(access_file({"t": table}, extra_pages)).table("t")]


def test_every_type_of_column() -> None:
    columns = [
        Column("id", "long"),
        Column("small", "int"),
        Column("flag", "bool"),
        Column("held", "date"),
        Column("name", "text"),
    ]
    rows = [(1, -2, True, date(1908, 5, 1), "Kör"), (-3, 4, False, date(1848, 5, 12), "Sång")]
    assert _read(Table(columns, rows)) == [
        {"id": 1, "small": -2, "flag": 1, "held": date(1908, 5, 1), "name": "Kör"},
        {"id": -3, "small": 4, "flag": 0, "held": date(1848, 5, 12), "name": "Sång"},
    ]


def test_an_empty_cell_is_none() -> None:
    columns = [Column("id", "long"), Column("held", "date"), Column("name", "text"), Column("note", "text")]
    assert _read(Table(columns, [(None, None, None, "x")])) == [
        {"id": None, "held": None, "name": None, "note": "x"}
    ]


def test_a_type_that_is_not_read_is_none() -> None:
    assert _read(Table([Column("price", "double")], [(1.5,)])) == [{"price": None}]


def test_compressed_text_switches_to_utf16_and_back() -> None:
    mixed = compressed("Dvo") + b"\x00" + "ř".encode("utf-16-le") + b"\x00" + b"\xe1k"
    rows = [(compressed("Händel"),), (mixed,)]
    assert _read(Table([Column("name", "text")], rows)) == [{"name": "Händel"}, {"name": "Dvořák"}]


def test_utf16_inside_compressed_text_may_hold_a_zero_byte() -> None:
    # "B" is 42 00: only a zero where a character starts ends the run
    text = compressed("a") + b"\x00" + "BĂ".encode("utf-16-le")
    assert _read(Table([Column("name", "text")], [(text,)])) == [{"name": "aBĂ"}]


def test_long_text_in_the_row_on_a_page_and_over_several() -> None:
    whole = data_page(b"LVAL", ["ett".encode("utf-16-le"), "två".encode("utf-16-le")])
    second = data_page(b"LVAL", [struct.pack("<I", 0) + "re!".encode("utf-16-le")])
    first = data_page(b"LVAL", [struct.pack("<I", 4 << 8) + "t".encode("utf-16-le")])
    rows = [
        (_memo(INLINE | 6, inline="noll".encode("utf-16-le")),),
        (_memo(ONE_PAGE | 6, 3 << 8 | 1),),
        (_memo(6, 5 << 8),),
    ]
    assert _read(Table([Column("note", "memo")], rows), (whole, second, first)) == [
        {"note": "nol"},
        {"note": "två"},
        {"note": "tre"},
    ]


def test_deleted_rows_are_gone_and_moved_ones_are_read_once() -> None:
    rows = [(1, "a"), (2, "b"), (3, "c")]
    table = Table(
        [Column("id", "long"), Column("name", "text")], rows, deleted=frozenset({0}), moved=frozenset({1})
    )
    assert _read(table) == [{"id": 2, "name": "b"}, {"id": 3, "name": "c"}]


def test_a_column_added_after_the_row_was_written_is_none() -> None:
    columns = [Column("id", "long"), Column("name", "text"), Column("flag", "bool"), Column("note", "text")]
    assert _read(Table(columns, [(1, "a", True, "x")], stored=2)) == [
        {"id": 1, "name": "a", "flag": 0, "note": None}
    ]


def test_a_definition_and_rows_over_several_pages() -> None:
    columns = [Column(f"a_rather_long_column_name_{i}", "long") for i in range(60)]
    rows = [tuple(range(i, i + 60)) for i in range(3)]
    ids = Table([Column("id", "long")], [(i,) for i in range(100)])
    database = AccessDatabase(access_file({"wide": Table(columns, rows), "long": ids}))
    assert [list(row.values()) for row in database.table("wide")] == [list(row) for row in rows]
    assert [row["id"] for row in database.table("long")] == list(range(100))


def test_what_is_not_there_fails() -> None:
    data = access_file({"t": Table([Column("id", "long")], [])})
    with pytest.raises(ValueError, match="not an Access"):
        AccessDatabase(b"<html>")
    with pytest.raises(KeyError, match="no table 'a query'"):
        AccessDatabase(data).table("a query")  # listed in the catalogue, but not a table
    broken = bytearray(data)
    broken[2 * 4096 : 2 * 4096 + 2] = b"\x00\x00"
    with pytest.raises(ValueError, match="page 2 defines no table"):
        AccessDatabase(bytes(broken))
