"""Reading the rows of a MySQL dump, as phpMyAdmin writes one.

A statement is ``INSERT INTO `table` (`column`, ...) VALUES`` with a row in
parentheses per line; a table can take several. Only the tables asked for are
read: the dump also holds one of the site's user accounts.
"""

from __future__ import annotations

import re
from collections.abc import Collection

Value = int | float | str | None
Row = dict[str, Value]

_INSERT = re.compile(r"^INSERT INTO `(\w+)` \(([^)]*)\) VALUES$")
_VALUE = re.compile(r"(NULL)|'((?:[^'\\]|''|\\.)*)'|(-?\d+(?:\.\d+)?)", re.DOTALL)
_ESCAPED = re.compile(r"''|\\(.)", re.DOTALL)
_CONTROL = {"n": "\n", "r": "\r", "t": "\t", "0": "\0"}


def _unescape(text: str) -> str:
    def char(match: re.Match[str]) -> str:
        escaped: str | None = match.group(1)
        return "'" if escaped is None else _CONTROL.get(escaped, escaped)

    return _ESCAPED.sub(char, text)


def _values(line: str) -> list[Value]:
    values: list[Value] = []
    for null, quoted, number in _VALUE.findall(line):
        if null:
            values.append(None)
        elif number:
            values.append(float(number) if "." in number else int(number))
        else:
            values.append(_unescape(quoted))
    return values


def read_tables(dump: str, names: Collection[str]) -> dict[str, list[Row]]:
    """The rows of each table in *names*, by column name. A table with no rows
    fails: read as "nothing here" it would empty every programme."""
    tables: dict[str, list[Row]] = {name: [] for name in names}
    rows: list[Row] | None = None
    columns: list[str] = []
    for line in dump.split("\n"):
        if insert := _INSERT.match(line):
            rows = tables.get(insert.group(1))
            columns = re.findall(r"`(\w+)`", insert.group(2))
        elif rows is not None and line.startswith("("):
            values = _values(line)
            if len(values) != len(columns):
                raise ValueError(f"{len(values)} values for {len(columns)} columns: {line[:80]}")
            rows.append(dict(zip(columns, values, strict=True)))
            if line.endswith(";"):
                rows = None
    if empty := [name for name, found in tables.items() if not found]:
        raise RuntimeError(f"felixmeritis: the dump has no rows for {', '.join(sorted(empty))}")
    return tables
