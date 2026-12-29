"""Tests for reading the Stockholm database: its titles, concerts, works and people."""

from __future__ import annotations

import pytest
from composer_schema import SourceClaim
from composer_scrapers.records import SourceRecord, SourceWorkMention
from composer_scrapers.stockholm.access import Row
from composer_scrapers.stockholm.fetch import BASE_URL
from composer_scrapers.stockholm.programmes import Database, clean_name, linked_name
from composer_scrapers.stockholm.titles import english_title
from stockholm_tables import ACTOR, MAN, WIKIPEDIA, read


@pytest.fixture
def mentions() -> dict[str, SourceWorkMention]:
    return {mention.external_id: mention for mention in Database(read).mentions()}


@pytest.fixture
def records() -> dict[str, SourceRecord]:
    return {record.external_id: record for record in Database(read).records()}


@pytest.mark.parametrize(
    ("printed", "expected"),
    [
        ("Symfoni nr 5 i C-moll", "Symphony No. 5 in C-moll"),
        ("Stråkkvartett i Ess-dur, op 12", "String Quartet in Es-dur, Op. 12"),
        ("Stråkkvartett, D-moll, op. 76, nr2", "String Quartet, D-moll, Op. 76, No. 2"),
        ("Nocturne, Fiss-dur, op 15", "Nocturne, Fis-dur, Op. 15"),
        ("Violinkonsert n:o 2", "Violin Concerto No. 2"),
        ("Konsert för piano", "Concerto for piano"),
        ("Ouvertyr till op. Friskytten", "Der Freischütz: Overture"),
        (
            "Ouvertyren till Hebriderna (konsertouvertyr)",
            "The Hebrides (Fingal's Cave): Overture (Concert Overture)",
        ),
        ("Egmontouvertyren", "Egmont: Overture"),
        ("Aria ur op. Figaros bröllop", "Le nozze di Figaro: Aria"),
        ("Bajaderdans urop. Philemon och Baucis", "Philemon och Baucis: Bajaderdans"),
        ("Aria ur oratoriet Paulus", "Paulus: Aria"),
        ("Potpurri ur op. Carmen [blåsorkester]", "Carmen: Potpourri (arr. for wind band)"),
        ("Cavatina ur op. Norma, arr för blåsorkester", "Norma: Cavatina, arr. for wind band"),
        # a fantasia on an opera is not a number from it
        ("Fantasi över teman ur op. Norma", "Fantasia över teman ur op. Norma"),
        ('Violettas aria "Ah fors\'é lui"', "Violettas aria Ah fors'é lui"),
        ("Sång", "Song"),
        ("Kärlekens sång", "Kärlekens sång"),
        ("Pianostycke", "Piece"),
        (" ", None),
        ("Wiener Blut, vals", "Wiener Blut, Waltz"),
        ("Serenade, vals", "La sérénade, Valse espagnole"),
        ("Vårt land, kör", "Vårt land"),
        ("Davids 28e psalm, solo och kör", "Davids 28e psalm"),
        ("Mazurka [piano]", "Mazurka for piano"),
        ("Aria ur orat. Skapelsen", "Die Schöpfung: Aria"),
        ("Ouvertyr till op. Iphigenie i Auliden", "Iphigenie in Aulis: Overture"),
    ],
)
def test_a_title_in_the_matchers_words(printed: str, expected: str | None) -> None:
    assert english_title(printed) == expected


def test_a_mention_carries_its_concert(mentions: dict[str, SourceWorkMention]) -> None:
    assert mentions["51"].raw == {
        "concert_id": "902",
        "url": BASE_URL,
        "title": "Symfonikonsert",
        "date": "1898-04-10",
        "venue": "Kungliga operan, Stockholm",
        "event_type": "Symphony concert",
        "work": "Symphony No. 5 in C-moll",
        "printed_title": "Symfoni nr 5 i C-moll",
        "work_id": 1,
        "composer": "Ludwig van Beethoven",
        "composer_id": 1,
        "listed_composer": "Beethoven, Ludvig van",
        "conductors": ["Nordqvist, Conrad"],
        "soloists": [
            {"name": "Aulin, Tor", "discipline": "violin"},
            {"name": "Michal, Louise", "discipline": "voice"},
            {"name": "Dahlgren", "discipline": None},
        ],
        "ensembles": ["Kungl. Hovkapellet"],
    }


def test_a_concert_without_a_venue_was_in_the_city(mentions: dict[str, SourceWorkMention]) -> None:
    raw = mentions["53"].raw
    assert raw["venue"] == "Stockholm"
    assert raw["conductors"] == ["Nordqvist, Conrad"]  # listed as playing "Conductor"
    assert raw["soloists"] == [{"name": "Michal, Louise", "discipline": "voice"}]


def test_works_come_by_concert_and_the_rest_is_counted() -> None:
    database = Database(read)
    assert [mention.external_id for mention in database.mentions()] == ["53", "51", "52"]
    assert database.left_out == {
        "no composer identified": 4,  # "Strauss", nobody, "A***" and an orchestra
        "not at a concert": 2,  # a ball, and an event without a date
        "the title does not say which work": 1,
    }


def test_a_record_per_composer_and_recurring_performer(records: dict[str, SourceRecord]) -> None:
    # not Aulin, whose other event was a ball
    assert {record.name for record in records.values()} == {
        "Ludwig van Beethoven",
        "Söderman, August",
        "Mendelssohn-Bartholdy, Felix",
        "Nordqvist, Conrad",
        "Michal, Louise",
        "Kungl. Hovkapellet",
    }


def test_a_composers_record_has_both_names(records: dict[str, SourceRecord]) -> None:
    assert records["actors/1"].claims == (
        SourceClaim("has_profession", "profession", "composer"),
        SourceClaim("born_on", value="1770"),
        SourceClaim("died_on", value="1827"),
        SourceClaim("also_known_as", value="Beethoven, Ludvig van"),
    )


def test_years_that_cannot_both_be_right_are_not_claimed(records: dict[str, SourceRecord]) -> None:
    assert records["actors/3"].claims == (SourceClaim("has_profession", "profession", "composer"),)


def test_performers_records(records: dict[str, SourceRecord]) -> None:
    assert records["actors/8"].claims[0] == SourceClaim("has_profession", "profession", "conductor")
    assert records["actors/9"].claims == (
        SourceClaim("performs_as", value="voice"),
        SourceClaim("born_on", value="1830"),  # died in "0": not known
    )
    orchestra = records["actors/6"]
    assert (orchestra.kind, orchestra.claims) == ("ensemble", ())
    assert orchestra.raw["concert_count"] == 2


@pytest.mark.parametrize(
    ("listed", "cleaned"),
    [
        ("Löwe [Loewe], Johann Carl", "Löwe, Johann Carl"),
        ("Berens, Herman, d.ä", "Berens, Herman d.ä"),
        ("Lundh, L. August. Direktör", "Lundh, L. August"),
        ("Rosbeck, Hr. G.", "Rosbeck, G."),
        ("Torsslow, Sara?", "Torsslow, Sara"),
        ("Möller, Dagmar , http://runeberg.org/0526.html", "Möller, Dagmar"),
        ("Dina Niehoff [Edling]", "Dina Niehoff"),
    ],
)
def test_a_name_without_the_editors_asides(listed: str, cleaned: str) -> None:
    assert clean_name(listed) == cleaned


@pytest.mark.parametrize(
    ("link", "listed", "name"),
    [
        (f"{WIKIPEDIA}/Gioachino_Rossini", "Rossini, Giacomo", "Gioachino Rossini"),
        (f"{WIKIPEDIA}/Karl_Ekman_(jurist)", "Ekman, K. J.", "Karl Ekman"),
        (f"{WIKIPEDIA}/Franz_Leh%C3%A1r", "Lehàr, Franz", "Franz Lehár"),
        (f"{WIKIPEDIA}/Fernand_de_La_Tombelle", "Tombelle, Fernand de La", "Fernand de La Tombelle"),
        (f"{WIKIPEDIA}/Brysselkvartetten", "Daucher, Hans", None),
        (f"{WIKIPEDIA}/Florentiner_Streichquartett", "Masi, Enrico", None),
        ("https://levandemusikarv.se/composers/aulin-tor/", "Aulin, Tor", None),
        ("https://notwikipedia.org/wiki/Tor_Aulin", "Aulin, Tor", None),
        (None, "Aulin, Tor", None),
    ],
)
def test_the_name_of_the_article_a_person_is_linked_to(
    link: str | None, listed: str, name: str | None
) -> None:
    assert linked_name(link, listed) == name


def test_namesakes_with_an_article_each_keep_the_names_listed() -> None:
    family = (
        (1, "Arnold sr, Carl", 1794, 1873, f"{WIKIPEDIA}/Carl_Arnold_(1794-1873)", MAN),
        (2, "Arnold jr, Carl", 1824, 1867, f"{WIKIPEDIA}/Carl_Arnold_(1824-1867)", MAN),
    )

    def table(name: str) -> list[Row]:
        if name == "Aktör":
            return [dict(zip(ACTOR, row, strict=True)) for row in family]
        return read(name)

    assert [m.composer for m in Database(table).mentions()] == ["Arnold jr, Carl", "Arnold sr, Carl"]


def test_an_id_that_is_no_number_fails() -> None:
    def table(name: str) -> list[Row]:
        rows = read(name)
        return [{**row, "konsert_ID": "x"} for row in rows] if name == "Konserter" else rows

    with pytest.raises(TypeError, match="expected a whole number"):
        Database(table)
