"""Tests for reading World Composers rows: the table, dates, names and places."""

from __future__ import annotations

from datetime import date

import pytest
from composer_scrapers.harant.rows import (
    Row,
    aliases,
    display_name,
    is_complete,
    iso_date,
    parse_rows,
    place_label,
    surname,
)
from harant_pages import page, row
from hypothesis import example, given
from hypothesis import strategies as st


def _row(surname: str, forenames: str, **cells: str) -> Row:
    (parsed,) = parse_rows(page([row(1, surname, forenames, **cells)]).decode("cp1252"))
    return parsed


def test_rows_are_read_cell_by_cell_with_empty_cells_empty() -> None:
    body = page(
        [
            row(
                281,
                "A Kempis",
                "Joannes Florentius [Jean-Florent]",
                birthplace="Brussels",
                born="baptd. 1635.08.01",
            ),
            row(271, "Ainsworth", "Alyn", born="1924-08-24", died_in="London", died="1990-10-04"),
        ]
    ).decode("cp1252")
    assert parse_rows(body) == [
        Row(
            281, "A Kempis", "Joannes Florentius [Jean-Florent]", "Brussels", "baptd. 1635.08.01", "", "", ""
        ),
        Row(271, "Ainsworth", "Alyn", "", "1924-08-24", "", "London", "1990-10-04"),
    ]


def test_a_page_is_complete_only_with_every_row_it_states() -> None:
    rows = [row(1, "Elgar", "Edward"), row(2, "Holst", "Gustav")]
    assert is_complete(page(rows).decode("cp1252"))
    assert not is_complete(page(rows, stated=3).decode("cp1252"))
    assert not is_complete("<html>Site Unavailable</html>")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1924-08-24", "1924-08-24"),
        ("1909.06.12", "1909-06-12"),
        ("1861-00-00", "1861"),
        ("1861-05-00", "1861-05"),
        ("1861-13-01", "1861"),
        ("1861-02-30", "1861"),
        ("1817", "1817"),
        ("1900.03.07 [n.s.];  1900.02.22 [o.s.]", "1900-03-07"),
        ("1900.03.07 [N.S.]; 1900.02.22 [O.S.]", "1900-03-07"),
        ("4/6-1942", "1942"),
        ("10/12.1863", "1863"),
        ("1/3-1887", None),
        ("c.1829", None),
        ("c.1900/01", None),
        ("?1850", None),
        ("1817 or 18", None),
        ("after 1711", None),
        ("baptd. 1635.08.01", None),
        ("1674.02.24 baptd.", None),
        ("1908.10.29 buried", None),
        ("late C17", None),
        ("?", None),
        ("", None),
    ],
)
def test_a_date_is_read_to_the_precision_it_states_for_certain(value: str, expected: str | None) -> None:
    assert iso_date(value) == expected


@given(st.dates(min_value=date(1000, 1, 1), max_value=date(2099, 12, 31)), st.sampled_from(["-", "."]))
@example(date(1825, 10, 25), ".")
def test_any_full_date_reads_back_as_itself(day: date, separator: str) -> None:
    assert iso_date(day.strftime(f"%Y{separator}%m{separator}%d")) == day.isoformat()


@given(st.text(alphabet="0123456789-./?c []nosrN.Sbaptd", max_size=24))
def test_a_date_never_reads_as_anything_but_an_iso_prefix(value: str) -> None:
    read = iso_date(value)
    assert read is None or (read[:4].isdigit() and len(read) in (4, 7, 10))


@pytest.mark.parametrize(
    ("surname_cell", "forenames", "expected"),
    [
        ("Ainsworth", "Alyn", "Alyn Ainsworth"),
        ("Elgar", "[Sir] Edward (William)", "Edward Elgar"),
        ("Schneider", "(Johann Georg) Wilhelm", "Wilhelm Schneider"),
        ("Temple", "H(arold)", None),
        ("Smith", "H(arold) Temple", "H. Temple Smith"),
        ("Strauss", "Johann (Baptist) [ii]", "Johann Strauss II"),
        ("Acha (Alemán)", "Juan", "Juan Acha"),
        ("Ainslie [Mrs Harrold]", "Julie or ?Julia [orig. Juliana] M(ary)", "Julie Ainslie"),
        ("Chelard [Chélard]", "Hippolyte-André (-Jean) -Baptiste", "Hippolyte-André-Baptiste Chelard"),
        ("Amico", "Matteo d'", "Matteo d'Amico"),
        ("Szamotul", "Waclaw z", "Waclaw z Szamotul"),
        ("Corder [née Rudall]", "Mrs Eleanor Clementina", "Eleanor Clementina Corder"),
        ("Hueffer [Hüffer]", "Francis [Franz (Xaver)", "Francis Hueffer"),
        ("Saxe-Weimar", "Prince of", None),
        ("Smith", "?", None),
        ("Smith", "", None),
    ],
)
def test_the_label_is_the_name_the_composer_went_by(
    surname_cell: str, forenames: str, expected: str | None
) -> None:
    assert display_name(_row(surname_cell, forenames)) == expected


def test_the_surname_is_filed_without_other_names() -> None:
    assert surname(_row("Ábrányi [orig. Eordogh]", "Kornél")) == "Ábrányi"
    assert surname(_row("Abo; or D'Abo", "Michael")) == "Abo"


@pytest.mark.parametrize(
    ("surname_cell", "forenames", "expected"),
    [
        ("Elgar", "[Sir] Edward (William)", ["Edward William Elgar"]),
        ("Strauss", "Johann (Baptist) [ii]", ["Johann Baptist Strauss II"]),
        ("Allende (-Blin)", "Pedro", ["Pedro Allende-Blin"]),
        ("Pujol", "José [Josep]", ["Josep Pujol"]),
        ("Ábrányi [orig. Eordogh]", "Kornél", ["Kornél Eordogh"]),
        ("Adams [née Barnby]", "Mary", ["Mary Barnby"]),
        ("Formby [orig. Booth]", "George [orig. George (Hoy)]", ["George Booth", "George Hoy Formby"]),
        ("Smith [ps. John Doe]", "Jane", ["John Doe"]),
        ("Smith [aka Doe]", "Jane", []),
        ("Agricola [?Bauer]", "Alexander", []),
        ("Chapman [later Mrs Freeman]", "Marjorie", []),
        ("Bannerman", "John MacDonald [Baron Bannerman of Kildonan]", []),
        (
            "Strange [Lestrange; L'Estrange]",
            "[Sir] Nicholas le",
            ["Nicholas le Lestrange", "Nicholas le L'Estrange"],
        ),
    ],
)
def test_aliases_put_other_names_beside_the_one_used(
    surname_cell: str, forenames: str, expected: list[str]
) -> None:
    found = _row(surname_cell, forenames)
    label = display_name(found)
    assert label is not None
    assert aliases(found, label) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Vienna", "Vienna"),
        ("Bolton, Lancs.", "Bolton"),
        ("(Upper) Broadheath, W.Worcs., nr Worcester", "Broadheath"),
        ("Lambeth [regn.dist.], south London", "Lambeth"),
        ("Kishinev/now Chisinau", "Kishinev"),
        ("Taunton; or ?Weston-super-Mare, Som.", None),
        ("Ceské Bud?jovice", None),
        ("(Bavaria)", None),
        ("Donostia now San Sebastián, N.Spain", None),
        ("nr Leeds", None),
        ("", None),
    ],
)
def test_a_place_is_the_town_it_names_first(value: str, expected: str | None) -> None:
    assert place_label(value) == expected
