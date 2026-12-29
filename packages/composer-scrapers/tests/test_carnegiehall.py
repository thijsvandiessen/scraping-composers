"""Tests for reading Carnegie Hall's release: which events are concerts, their mentions and records."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import pytest
from carnegiehall_release import (
    ARRANGER,
    CONCERTO,
    ENTITIES,
    GENRES,
    NS,
    VENUES,
    WORKS,
    Node,
    event,
    group,
    performance,
    person,
    refs,
    work,
)
from composer_scrapers import SourceClaim, SourceRecord, SourceWorkMention
from composer_scrapers.carnegiehall import dataset
from composer_scrapers.carnegiehall.people import records
from composer_scrapers.carnegiehall.programmes import concert_programmes, mentions, shared_ids


def _read(
    events: Iterable[Node],
    performances: Iterable[Node],
    *,
    works: Iterable[Node] = (),
    entities: Iterable[Node] = (),
) -> tuple[list[SourceWorkMention], dict[str, SourceRecord], dict[str, int]]:
    """The mentions, the records by name id, and the events left out by reason."""
    names = dataset.names([*ENTITIES, *entities])
    all_works = dataset.works([*WORKS, *works])
    programmes, left_out = concert_programmes(
        dataset.events(events, dataset.labels(GENRES)), dataset.performances(performances), all_works, names
    )
    venues, shared = dataset.venues(VENUES), shared_ids(all_works.values())
    return (
        [m for programme in programmes for m in mentions(programme, all_works, names, venues, shared)],
        {r.external_id: r for r in records(programmes, all_works, names)},
        dict(left_out),
    )


def _values(record: SourceRecord, predicate: str) -> list[str | None]:
    return [c.object_label or c.value for c in record.claims if c.predicate == predicate]


BOSTON = event(
    8195,
    "Boston Symphony Orchestra",
    "1909-11-13T14:30:00",
    "symphony orchestra performance",
    conductor=refs("names/47438"),
    orchestra=refs("names/22864"),
)


def test_a_mention_carries_its_concert_and_the_works_ids() -> None:
    (mention,), _, _ = _read([BOSTON], [performance(8195, 3, 18637, roles={"piano": ["names/52002"]})])
    assert mention.external_id == "events/8195/work_03"
    assert mention.title == "Piano Concerto No. 2 in C Minor, Op. 18"
    assert mention.composer == "Sergei Rachmaninoff"
    assert mention.raw == {
        "concert_id": "8195",
        "url": NS + "events/8195",
        "title": "Boston Symphony Orchestra",
        "date": "1909-11-13",
        "time": "14:30:00",
        "venue": "Main Hall, Carnegie Hall, New York",
        "event_types": ["symphony orchestra performance"],
        "genres": [],
        "work": "Piano Concerto No. 2 in C Minor, Op. 18",
        "work_id": "works/18637",
        "composer": "Sergei Rachmaninoff",
        "composer_id": "names/52002",
        "composed": "1900-1901",
        "arrangers": [],
        "comment": None,
        "conductors": ["Max Fiedler"],
        "soloists": [{"name": "Sergei Rachmaninoff", "discipline": "piano"}],
        "ensembles": ["Boston Symphony Orchestra"],
        "item": "Q210224",
        "musicbrainz_work": ["aca4167a-b927-41f5-a839-99cf9ad476cc"],
    }


def test_works_come_in_programme_order() -> None:
    found, _, _ = _read([BOSTON], [performance(8195, n, 1) for n in (10, 2, 1)])
    assert [m.external_id[-2:] for m in found] == ["01", "02", "10"]


@pytest.mark.parametrize(
    ("types", "genres", "kept"),
    [
        (["solo recital"], [], True),
        ([], [], True),
        (["lecture", "solo recital"], [], True),
        (["lecture", "screening"], [], False),
        (["solo recital"], ["genres/1"], True),  # opera
        (["solo recital"], ["genres/2"], False),  # rock music
        (["solo recital"], ["genres/1", "genres/2"], False),
    ],
)
def test_which_events_are_concerts(types: list[str], genres: list[str], kept: bool) -> None:
    node = event(1, "An evening", "1950-01-01T20:00:00", *types, eventGenres=refs(*genres))
    found, _, left_out = _read([node], [performance(1, 1, 1)])
    assert bool(found) is kept
    assert left_out == ({} if kept else {"not a classical concert": 1})


@pytest.mark.parametrize(
    ("orchestra", "date", "kept"),
    [
        (24999, "1950-01-01T20:00:00", False),  # New York Philharmonic, in `nyphil`
        (24999, "2017-10-01T20:00:00", True),  # after that dataset ends
        (32088, "2023-03-04T20:00:00", False),  # Vienna Philharmonic, in `wienerphil`
        (36624, "1996-02-23T20:00:00", False),  # Concertgebouw, in `concertgebouw_archive`
        (22864, "1950-01-01T20:00:00", True),
    ],
)
def test_concerts_in_the_orchestras_own_archive_are_left_out(orchestra: int, date: str, kept: bool) -> None:
    node = event(1, "A concert", date, orchestra=refs(f"names/{orchestra}"))
    found, _, _ = _read([node], [performance(1, 1, 1)])
    assert bool(found) is kept


@pytest.mark.parametrize(
    "unnamed",
    [
        work(50, "Address", 1001360, music=False),
        work(50, "Popular Airs", 60),
        work(50, "Deep River", 61),
        work(50, "Lullaby", 62),
        work(50, "Nocturne (unspecified)", 1006444),
        work(50, "Variations", 63),
        work(50, "", 1006444),
        work(50, "By nobody in the file", 999),
    ],
)
def test_items_that_name_no_work_or_composer_are_skipped(unnamed: Node) -> None:
    entities = [
        person(60, "Anonymous"),
        person(61, "Unknown composer of spirituals"),
        person(62, "[first name unknown] Engel"),
        person(63, "Various Composers"),
    ]
    found, _, left_out = _read([BOSTON], [performance(8195, 1, 50)], works=[unnamed], entities=entities)
    assert found == []
    assert left_out == {"no work by a named composer": 1}


def test_an_id_two_works_share_identifies_neither() -> None:
    k378 = work(
        378, "Violin Sonata in B-flat Major, K. 378", 1006444, "http://www.wikidata.org/entity/Q3133281"
    )
    k454 = work(
        454, "Violin Sonata in B-flat Major, K. 454", 1006444, "http://www.wikidata.org/entity/Q3133281"
    )
    found, _, _ = _read([BOSTON], [performance(8195, 1, 378), performance(8195, 2, 454)], works=[k378, k454])
    assert ["item" in m.raw for m in found] == [False, False]


def test_only_a_world_premiere_of_an_original_work_dates_the_work() -> None:
    arranged = {**work(70, "Étude", 1006444), ARRANGER: refs("names/47438")}
    found, _, _ = _read(
        [BOSTON],
        [
            performance(8195, 1, 1, comment="world premiere"),
            performance(8195, 2, 1, comment="New York premiere"),
            performance(8195, 3, 70, comment="world premiere"),
        ],
        works=[arranged],
    )
    assert [m.raw.get("premiere") for m in found] == [
        {"date": "1909-11-13", "place": "Main Hall, Carnegie Hall, New York"},
        None,
        None,
    ]
    assert found[1].raw["comment"] == "New York premiere"
    assert found[2].raw["arrangers"] == ["Max Fiedler"]


def test_groups_are_ensembles_whatever_their_role_and_unnamed_ones_are_left_out() -> None:
    roles = {"string_quartet": ["names/80"], "orchestra": ["names/2369"], "mezzo_soprano": ["names/81"]}
    found, _, _ = _read(
        [event(1, "Chamber music", "1950-01-01T20:00:00")],
        [performance(1, 1, 1, roles=roles)],
        entities=[group(80, "Budapest String Quartet"), person(81, "Jan DeGaetani")],
    )
    assert found[0].raw["ensembles"] == ["Budapest String Quartet"]
    assert found[0].raw["soloists"] == [{"name": "Jan DeGaetani", "discipline": "mezzo soprano"}]


def test_a_record_claims_what_the_person_did_and_who_they_are() -> None:
    _, found, _ = _read([BOSTON], [performance(8195, 1, 18637, roles={"piano": ["names/52002"]})])
    rachmaninoff = found["names/52002"]
    assert rachmaninoff.name == "Sergei Rachmaninoff"
    assert rachmaninoff.url == NS + "names/52002"
    assert rachmaninoff.claims == (
        SourceClaim("has_profession", "profession", "composer"),
        SourceClaim("performs_as", value="piano"),
        SourceClaim("born_on", value="1873-04-01"),
        SourceClaim("died_on", value="1943-03-28"),
        SourceClaim("musicbrainz_id", value="44b16e44-da77-4580-b851-0d765904573e"),
    )
    assert rachmaninoff.raw["wikidata"] == ["Q131861"]


def test_performers_get_a_record_from_two_concerts_or_an_outside_id() -> None:
    known: dict[str, Any] = {"exactMatch": refs("http://www.wikidata.org/entity/Q42")}
    entities = [person(90, "Once Only"), person(91, "Twice Here"), person(92, "Known Elsewhere", **known)]
    roles = {"violin": ["names/90", "names/91", "names/92"]}
    _, found, _ = _read(
        [event(n, "Recital", f"195{n}-01-01T20:00:00") for n in (1, 2)],
        [performance(1, 1, 1, roles=roles), performance(2, 1, 1, roles={"violin": ["names/91"]})],
        entities=entities,
    )
    assert set(found) == {"names/1006444", "names/91", "names/92"}
    assert found["names/91"].raw["concert_count"] == 2


def test_conductors_and_ensembles_get_their_own_claims() -> None:
    concerts = [BOSTON, {**BOSTON, "@id": NS + "events/8196"}]
    _, found, _ = _read(concerts, [performance(n, 1, 1) for n in (8195, 8196)])
    assert _values(found["names/47438"], "has_profession") == ["conductor"]
    assert _values(found["names/47438"], "performs_as") == []
    assert found["names/22864"].kind == "ensemble"
    assert found["names/22864"].claims == ()


def test_namesakes_claim_no_dates_or_ids() -> None:
    entities = [
        person(100, "Robert White", birthDate={"@value": "1538"}),
        person(
            101,
            "Robert White",
            exactMatch=refs("https://musicbrainz.org/artist/7109745f-caf0-4235-82e3-1cedbf08b1d3"),
        ),
    ]
    _, found, _ = _read(
        [BOSTON],
        [performance(8195, 1, 110, roles={"tenor": ["names/101"]})],
        works=[work(110, "Lamentations", 100)],
        entities=entities,
    )
    for name in ("names/100", "names/101"):
        assert _values(found[name], "born_on") == _values(found[name], "musicbrainz_id") == []
    assert found["names/100"].raw["born"] == "1538"


def test_a_venue_outside_the_building_keeps_its_own_name() -> None:
    assert dataset.venues(VENUES)["venues/8"] == "92nd Street Y, New York"
    assert dataset.venues(VENUES)["venues/96397"] == "Carnegie Hall, New York"


def test_https_and_page_links_are_read_as_the_same_ids() -> None:
    node = {
        **CONCERTO,
        "exactMatch": refs("https://www.wikidata.org/wiki/Q210224", "http://musicbrainz.org/work/x"),
    }
    (read,) = dataset.works([node]).values()
    assert read.wikidata == ("Q210224",)
    assert read.musicbrainz == ()
