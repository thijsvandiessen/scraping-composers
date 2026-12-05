"""Builds ``SelectedPianist.aspx`` pages in the site's markup, for the pianist_genealogy tests."""

from __future__ import annotations

from collections.abc import Sequence

_NOTHING = "&nbsp;"


def _cells(values: Sequence[str]) -> str:
    return "".join(f"<td>{value or _NOTHING}</td>" for value in values)


def _table(grid_id: str, headers: Sequence[str], rows: str) -> str:
    head = "".join(f'<th scope="col">{header}</th>' for header in headers)
    return f'<table class="GridView" id="{grid_id}"><tr>{head}</tr>{rows}</table>'


def page(  # noqa: PLR0913 - one keyword per field of the page
    last: str = "",
    first: str = "",
    *,
    alternate: str = "",
    born: str = "",
    died: str = "",
    nationality: str = "",
    occupation: str = "",
    misc: str = "",
    complete: bool = True,
    taught_at: Sequence[tuple[str, str, str]] = (),
    teachers: Sequence[tuple[str, str, str, str]] = (),
) -> str:
    """A person's page; with no *last* name, the page an unused ID is served."""
    person = ""
    if last:
        fields = (last, first, alternate, born, died, nationality, occupation, misc, str(complete))
        person = _table(
            "GridView1",
            ("Last_Name", "First_Name", "Alternate_Name", "Birth_Date", "Death_Date", "Nationality"),
            f"<tr>{_cells(fields)}</tr>",
        )
    positions = "".join(f"<tr>{_cells(row)}</tr>" for row in taught_at) or (
        '<tr><td colspan="3">No Teaching Position Informaton Found for This Pianist</td></tr>'
    )
    teacher_rows = "".join(
        f'<tr><td><input type="button" value="Select" /></td>{_cells(row)}</tr>' for row in teachers
    ) or ('<tr><td colspan="6">No Teachers Found for This Pianist</td></tr>')
    return (
        "<html><body><form>"
        f'<div id="PianistGrid"><div>{person}</div></div>'
        '<div id="TaughtatGrid">'
        f"{_table('GridView2', ('Institution Name', 'Position', 'Dates'), positions)}"
        "</div>"
        '<div id="TeachersGrid">'
        f"{_table('GridView3', ('', 'Last Name', 'First Name', 'Location', 'Dates'), teacher_rows)}"
        "</div></form></body></html>"
    )
