"""Builds World Composers letter pages in the site's markup and encoding, for the harant tests."""

from __future__ import annotations

from collections.abc import Sequence
from html import escape

#: ID, surname, forenames, birthplace, birth date, comments, where died, death date.
type Cells = tuple[int, str, str, str, str, str, str, str]

_HEADER = (
    "<tr><th>ID</th><th>Surname</th><th>Forenames</th><th>Birthplace</th><th>Date of Birth</th>"
    "<th>Comments</th><th>Where died</th><th>Date of Death</th><th>Ref</th></tr>"
)


_CELLS = ("birthplace", "born", "comments", "died_in", "died")


def row(row_id: int, surname: str, forenames: str, **cells: str) -> Cells:
    """A row; *cells* are named ``birthplace``, ``born``, ``comments``, ``died_in`` and ``died``."""
    unknown = set(cells) - set(_CELLS)
    assert not unknown, f"unknown cells: {unknown}"
    birthplace, born, comments, died_in, died = (cells.get(name, "") for name in _CELLS)
    return (row_id, surname, forenames, birthplace, born, comments, died_in, died)


def _cell(value: str) -> str:
    return f"<td>{escape(value, quote=False) if value else '&nbsp;'}</td>"


def page(rows: Sequence[Cells], *, stated: int | None = None) -> bytes:
    """A letter page as the site serves it: Windows-1252 bytes, a stated row
    count (*stated* overrides it, to fake a truncated page), and each surname
    linked to a Google search."""
    body = [_HEADER]
    for row_id, surname, forenames, *rest in rows:
        link = (
            f"<td><a href=https://www.google.co.uk/search?q={forenames}+{surname}>{escape(surname)}</a></td>"
        )
        cells = _cell(forenames) + "".join(_cell(value) for value in rest) + "<td>&nbsp;</td>"
        body.append(f"<tr style='background:#ffffff;'><td>{row_id}</td>\n\t\t{link}{cells}</tr>")
    count = len(rows) if stated is None else stated
    markup = (
        '<!DOCTYPE html><html><head><meta charset="Western"></head><body>'
        f"<p>Number of records is {count}</p><table>{''.join(body)}</table></body></html>"
    )
    return markup.encode("cp1252")
