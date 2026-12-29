"""Tests for reading the Felix Meritis dump: its rows, titles, works and people."""

from __future__ import annotations

import pytest
from composer_schema import SourceClaim
from composer_scrapers.felixmeritis.fetch import TABLES
from composer_scrapers.felixmeritis.programmes import Database, discipline, plain_name
from composer_scrapers.felixmeritis.sqldump import read_tables
from composer_scrapers.felixmeritis.titles import english_title
from composer_scrapers.records import SourceRecord, SourceWorkMention
from felixmeritis_dump import INSERTS, dump


@pytest.fixture
def database() -> Database:
    return Database(read_tables(dump(), TABLES))


@pytest.fixture
def mentions(database: Database) -> dict[str, SourceWorkMention]:
    return {mention.external_id: mention for mention in database.mentions()}


@pytest.fixture
def records(database: Database) -> dict[str, SourceRecord]:
    return {record.external_id: record for record in database.records()}


def test_rows_come_from_every_statement_with_their_types() -> None:
    concerts = read_tables(dump(), ["concerts"])["concerts"]
    assert concerts == [
        {"concert_id": 659, "date": "1867-01-25", "ladies": 0, "notes": "Aanvang 'half acht'.\nOp verzoek"},
        {"concert_id": 660, "date": "1867-02-08", "ladies": 0, "notes": ""},
    ]


def test_values_of_every_kind() -> None:
    text = "INSERT INTO `t` (`a`, `b`, `c`, `d`) VALUES\n(NULL, -1.5, 'it\\'s, (so)', '\\\\');\n"
    assert read_tables(text, ["t"]) == {"t": [{"a": None, "b": -1.5, "c": "it's, (so)", "d": "\\"}]}


def test_only_the_tables_asked_for_are_read() -> None:
    assert set(read_tables(dump(), TABLES)) == set(TABLES)
    assert "users" in INSERTS
    assert "users" not in TABLES


def test_a_table_without_rows_or_a_row_that_does_not_fit_fails() -> None:
    with pytest.raises(RuntimeError, match="no rows for elsewhere"):
        read_tables(dump(), ["concerts", "elsewhere"])
    with pytest.raises(ValueError, match="1 values for 2 columns"):
        read_tables("INSERT INTO `t` (`a`, `b`) VALUES\n(1);", ["t"])


@pytest.mark.parametrize(
    ("printed", "expected"),
    [
        ("Symphonie no. 2, op. 36, D-dur (1804)", "Symphony No. 2, Op. 36, D-dur (1804)"),
        ("5e Sinfonie", "Symphony No. 5"),
        ("Sinfonie, D-mol, op. 44 (Eerste uitvoering)", "Symphony, D-moll, Op. 44"),
        ("Ouverture Leonora, Opera 138", "Leonora: Overture, Op. 138"),
        ("Ouverture der opera Freischutz", "Der Freischütz: Overture"),
        (
            "Aria uit de Opera Titus, met Obligate Clarinet",
            "La clemenza di Tito: Aria, met Obligate clarinet",
        ),
        ('Aria uit de Opera "Il Giuramento"', "Il Giuramento: Aria"),
        ("Aria uit het Oratorium die Schöpfung", "Die Schöpfung: Aria"),
        ("Duo uit Jessonda", "Jessonda: Duet"),
        ("Aria uit de 2e Acte der Opera Robert le Diable", "Robert le Diable: Aria uit de 2e Acte"),
        ("Sinfonie, uit Es, met de Paukenroffel", "Symphony, in Es, met de Paukenroffel"),
        # a fantasia on an opera is not a number from it
        ("Fantaisie op thema's uit de Opera Saffo", "Fantasia op thema's uit de Opera Saffo"),
        ("Concert voor de Piano-Forte", "Concerto for piano"),
        ("Concert [voor Violoncel]", "Concerto for cello"),
        ("Concert Viool", "Concerto for violin"),
        ("Tweede Concertino voor de Clarinet", "Concertino No. 2 for clarinet"),
        ("Ouverture voor het Treurspel Athalia", "Athalia: Overture"),
        ("Ouverture (La Dame Blanche)", "La dame blanche: Overture"),
        ("Ouverture: Jocko, op verzoek", "Jocko: Overture"),
        ("Ouverture voor Orkest", "Overture for orchestra"),
        ("Ouverture, opgedragen aan de Maatschappij", "Overture, opgedragen aan de Maatschappij"),
        ("Aria met Koor uit de Opera De Toverfluit", "Die Zauberflöte: Aria met Chorus"),
        ("Concert Ouverture", "Concert Overture"),
        ("Etude de Concert, voor de Harp", "Etude de Concert, for harp"),
        ("Variatiën voor de Hoorn", "Variations for horn"),
        ("[O]uverture Medea", "Medea: Overture"),
        ("''Abendlied'' , Lied", "Abendlied, Lied"),
        ("Aria [...]", None),
        ("[?] Concert voor de Viool", None),
        ("Aria uit genoemd Oratorium", None),
        ("", None),
    ],
)
def test_a_title_in_the_matchers_words(printed: str, expected: str | None) -> None:
    assert english_title(printed) == expected


def test_a_mention_carries_its_concert(mentions: dict[str, SourceWorkMention]) -> None:
    mention = mentions["11"]
    assert (mention.composer, mention.title) == (
        "Beethoven, Ludwig van",
        "Symphony No. 2, Op. 36, D-dur",
    )
    assert mention.raw == {
        "concert_id": "659",
        "url": "https://vondel.humanities.uva.nl/felix/concerts/659",
        "date": "1867-01-25",
        "venue": "Felix Meritis, Amsterdam",
        "work": "Symphony No. 2, Op. 36, D-dur",
        "printed_title": "Symphonie no. 2, op. 36, D-dur",
        "composer": "Beethoven, Ludwig van",
        "composer_id": 1,
        "printed_composer": "Beethoven",
        "soloists": [
            {"name": "Boom, H.M. van", "discipline": "flute"},
            {"name": "Vieuxtemps, Henri", "discipline": "violin"},
            {"name": "Stoll", "discipline": "soprano"},
        ],
    }


def test_the_opera_an_aria_is_from_is_a_reference_and_no_id(mentions: dict[str, SourceWorkMention]) -> None:
    assert mentions["12"].raw["reference"] == {
        "title": "Don Giovanni, K.527",
        "url": "http://imslp.org/wiki/Don_Giovanni",
    }
    assert mentions["21"].raw["reference"] == {"title": "Scipione", "url": None}
    assert "item" not in mentions["12"].raw


def test_works_come_in_programme_order_and_unidentified_ones_are_left_out(database: Database) -> None:
    assert [mention.external_id for mention in database.mentions()] == ["11", "12", "21"]
    assert database.left_out == {
        "no composer identified": 2,  # nobody, and "Field"
        "the title does not say which work": 2,  # "Sinfonie", and an unreadable one
    }


def test_only_who_performed_is_credited(mentions: dict[str, SourceWorkMention]) -> None:
    assert mentions["12"].raw["soloists"] == [
        {"name": "Dannemann, Ida", "discipline": "voice"},
        {"name": "Field", "discipline": "piano"},
    ]


def test_a_record_per_composer_and_recurring_performer(records: dict[str, SourceRecord]) -> None:
    # not Dannemann (one concert), Stoll or Field (a surname), or Nobody
    assert list(records) == ["persons/1", "persons/2", "persons/3", "performers/Boom, H.M. van", "persons/5"]


def test_a_composers_record(records: dict[str, SourceRecord]) -> None:
    handel = records["persons/3"]
    assert handel.name == "Handel, George Frideric"
    assert handel.url == "https://vondel.humanities.uva.nl/felix/persons/3"
    assert handel.claims == (
        SourceClaim("has_profession", "profession", "composer"),
        SourceClaim("born_on", value="1685"),
        SourceClaim("died_on", value="1759"),
        SourceClaim("also_known_as", value="Händel, Georg Friedrich"),
    )
    assert records["persons/1"].raw["links"] == ["http://www.wikidata.org/entity/Q255"]


def test_credits_with_and_without_an_identification_are_one_person(records: dict[str, SourceRecord]) -> None:
    vieuxtemps = records["persons/5"]
    assert vieuxtemps.raw["concert_count"] == 2
    assert vieuxtemps.claims == (
        SourceClaim("performs_as", value="violin"),
        SourceClaim("died_on", value="1881"),
    )
    assert records["performers/Boom, H.M. van"].url is None


def test_a_name_with_its_particle_last() -> None:
    assert plain_name("Boom, H.M., van") == "Boom, H.M. van"
    assert plain_name("Potdevin, N.J.") == "Potdevin, N.J."
    assert plain_name("Stoll") == "Stoll"


def test_disciplines() -> None:
    assert discipline({"type": "Vocals", "english": "Vocals (Mezzo-soprano)"}) == "mezzo-soprano"
    assert discipline({"type": "Vocals", "english": "Vocals"}) == "voice"
    assert discipline({"type": "Musician", "english": "Double bass"}) == "double bass"


def test_an_id_that_is_no_number_fails() -> None:
    tables = read_tables(dump(), TABLES)
    tables["concerts"][0]["concert_id"] = None
    with pytest.raises(TypeError, match="expected a whole number"):
        Database(tables)
