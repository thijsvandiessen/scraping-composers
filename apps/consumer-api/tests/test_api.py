"""Consumer API tests: the silver app over staging seed data, the gold app over
its promoted copy — no network. Silver is in-memory SQLite; every gold fixture
runs twice, promoted into a SQLite file and into Postgres (the latter only
with ``COMPOSER_TEST_POSTGRES_URL`` set)."""

import os
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from composer_api import create_app
from composer_api.crud.common import deep_link
from composer_gold import promote
from composer_graph import load_graph, snapshot_connections
from composer_graph.testing import exclusive_neo4j
from composer_models import ConnectionEdge, EntityConnections
from composer_models.db import init_db
from composer_models.testing import pg_database as pg_database
from composer_models.testing import requires_postgres
from composer_schema import EntityDocument, SourceAdapter, SourceClaim, WorkMentionDocument
from composer_warehouse.concerts import derive_concerts
from composer_warehouse.recordings import derive_recordings
from composer_warehouse.testing import FakeSource, ingest_source, mention, perf_mention
from composer_warehouse.works.links import link_works
from fastapi.testclient import TestClient
from gold_database import GoldDatabase, postgres_gold, sqlite_gold  # pyright: ignore[reportImplicitRelativeImport]
from neo4j import Driver, GraphDatabase
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

_INGESTED_AT = datetime(2024, 1, 1, tzinfo=UTC)


def _person(
    name: str, *claims: SourceClaim, external_id: str | None = None, url: str | None = None
) -> EntityDocument:
    return EntityDocument(
        id=external_id or f"id:{name}",
        url=url,
        source_name="fake",
        ingested_at=_INGESTED_AT,
        name=name,
        raw={"id": name},
        claims=claims,
    )


class _FakeSource(SourceAdapter):
    name = "fake"
    base_url = "https://fake.example"

    def __init__(self, records: list[EntityDocument]) -> None:
        self._records = records

    def fetch(self, max_pages: int | None = None) -> Iterator[EntityDocument]:
        yield from self._records


def _person_id(client: TestClient, label: str) -> str:
    """A person's id by exact label — via /v1/entities, since being listed
    under /v1/composers takes works the fixture may not give them."""
    items = client.get("/v1/entities", params={"q": label, "kind": "person"}).json()["items"]
    return next(i["id"] for i in items if i["label"] == label)


def _seeded_factory() -> sessionmaker[Session]:
    # StaticPool shares one in-memory connection across all sessions so the
    # seeded data is visible to every request the TestClient makes.
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    factory = init_db(engine)
    source = _FakeSource(
        [
            _person(
                "Doe, Jane",
                SourceClaim("has_profession", "profession", "soloist"),
                SourceClaim("performs_as", value="violin"),
            ),
            _person("Smith, John", SourceClaim("has_profession", "profession", "conductor")),
            _person("Bach, Johann", SourceClaim("has_profession", "profession", "composer")),
            # Wikidata-style record: the source's own id plus the exact page URL
            _person(
                "Beethoven, Ludwig van",
                SourceClaim("has_profession", "profession", "composer"),
                external_id="Q255",
                url="https://fake.example/wiki/Q255",
            ),
            _person(
                "Multi, Person",
                SourceClaim("has_profession", "profession", "soloist"),
                SourceClaim("has_profession", "profession", "conductor"),
            ),
        ]
    )
    programmes = FakeSource(
        records=(
            mention("Symphony No. 5, Op. 67", "Beethoven, Ludwig van", "m1"),
            mention("Sinfonie Nr. 5, op. 67", "Beethoven, Ludwig van", "m2"),
        ),
        name="programmes",
        base_url="https://programmes.example",
    )
    with factory() as s:
        ingest_source(s, source)
        ingest_source(s, programmes)
    return factory


@pytest.fixture
def client() -> Iterator[TestClient]:
    """Client over the silver app: staging data, nothing curated away."""
    factory = _seeded_factory()
    yield TestClient(create_app("test-silver", lambda: factory))


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=requires_postgres)])
def gold_database(request: pytest.FixtureRequest, tmp_path: Path) -> GoldDatabase:
    """Where the gold fixtures promote to: a SQLite file, or Postgres."""
    if request.param == "sqlite":
        return sqlite_gold(tmp_path)
    return postgres_gold(request)


PromoteGold = Callable[[Session], sessionmaker[Session]]


@pytest.fixture
def promote_gold(gold_database: GoldDatabase) -> Iterator[PromoteGold]:
    """Promote a silver session into ``gold_database``; a factory reading the result
    the way ``gold_app`` does."""
    engines: list[Engine] = []

    def _promote(silver: Session) -> sessionmaker[Session]:
        promote(silver, gold_database.target())
        engines.append(engine := gold_database.engine())
        return init_db(engine)

    yield _promote
    for engine in engines:
        engine.dispose()  # before pg_database drops the schema under them


@pytest.fixture
def gold_client(promote_gold: PromoteGold) -> Iterator[TestClient]:
    """Client over the gold app: the same seed, promoted."""
    factory = _seeded_factory()
    with factory() as s:
        gold_factory = promote_gold(s)
    yield TestClient(create_app("test-gold", lambda: gold_factory))


# --- /v1/soloists ---


def test_list_soloists_returns_only_soloists(client: TestClient) -> None:
    r = client.get("/v1/soloists")
    assert r.status_code == 200
    data = r.json()
    labels = {item["label"] for item in data["items"]}
    assert "Jane Doe" in labels
    assert "Person Multi" in labels
    assert "John Smith" not in labels
    assert "Johann Bach" not in labels


def test_list_soloists_pagination(client: TestClient) -> None:
    r = client.get("/v1/soloists?limit=1&page=1")
    assert r.status_code == 200
    data = r.json()
    assert data["limit"] == 1
    assert data["total"] == 2
    assert len(data["items"]) == 1


def test_list_soloists_search(client: TestClient) -> None:
    r = client.get("/v1/soloists?q=Doe")
    assert r.status_code == 200
    data = r.json()
    assert data["total"] == 1
    assert data["items"][0]["label"] == "Jane Doe"


def test_get_soloist_returns_detail(client: TestClient) -> None:
    listing = client.get("/v1/soloists").json()
    jane = next(i for i in listing["items"] if i["label"] == "Jane Doe")
    r = client.get(f"/v1/soloists/{jane['id']}")
    assert r.status_code == 200
    data = r.json()
    assert data["label"] == "Jane Doe"
    predicates = {c["predicate"] for c in data["claims"]}
    assert "has_profession" in predicates
    assert "performs_as" in predicates


def test_get_soloist_404_for_conductor(client: TestClient) -> None:
    listing = client.get("/v1/conductors").json()
    smith = next(i for i in listing["items"] if i["label"] == "John Smith")
    r = client.get(f"/v1/soloists/{smith['id']}")
    assert r.status_code == 404


def test_get_soloist_404_for_missing(client: TestClient) -> None:
    r = client.get("/v1/soloists/00000000-0000-0000-0000-000000000000")
    assert r.status_code == 404


# --- /v1/conductors ---


def test_list_conductors_returns_only_conductors(client: TestClient) -> None:
    r = client.get("/v1/conductors")
    assert r.status_code == 200
    data = r.json()
    labels = {item["label"] for item in data["items"]}
    assert "John Smith" in labels
    assert "Person Multi" in labels
    assert "Jane Doe" not in labels
    assert "Johann Bach" not in labels


def test_list_conductors_search(client: TestClient) -> None:
    r = client.get("/v1/conductors?q=Smith")
    assert r.status_code == 200
    data = r.json()
    assert data["total"] == 1
    assert data["items"][0]["label"] == "John Smith"


def test_get_conductor_returns_detail(client: TestClient) -> None:
    listing = client.get("/v1/conductors").json()
    smith = next(i for i in listing["items"] if i["label"] == "John Smith")
    r = client.get(f"/v1/conductors/{smith['id']}")
    assert r.status_code == 200
    data = r.json()
    assert data["label"] == "John Smith"
    assert any(c["predicate"] == "has_profession" for c in data["claims"])


def test_get_conductor_404_for_soloist(client: TestClient) -> None:
    listing = client.get("/v1/soloists").json()
    jane = next(i for i in listing["items"] if i["label"] == "Jane Doe")
    r = client.get(f"/v1/conductors/{jane['id']}")
    assert r.status_code == 404


def test_get_conductor_404_for_missing(client: TestClient) -> None:
    r = client.get("/v1/conductors/00000000-0000-0000-0000-000000000000")
    assert r.status_code == 404


def test_person_with_both_roles_appears_in_both_lists(client: TestClient) -> None:
    soloists = {i["label"] for i in client.get("/v1/soloists").json()["items"]}
    conductors = {i["label"] for i in client.get("/v1/conductors").json()["items"]}
    assert "Person Multi" in soloists
    assert "Person Multi" in conductors


# --- /v1/composers ---


@pytest.fixture
def composers_client() -> Iterator[TestClient]:
    """Silver client where composer status hinges on concerts of the works, not
    professions or work counts."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    factory = init_db(engine)
    people = _FakeSource(
        [
            _person("Bach, Johann", SourceClaim("has_profession", "profession", "composer")),
            # tagged composer and on every concert, but his works are on only two
            _person(
                "Maestro, Some",
                SourceClaim("has_profession", "profession", "composer"),
                SourceClaim("has_profession", "profession", "conductor"),
            ),
            _person("Doe, Jane", SourceClaim("has_profession", "profession", "soloist")),
        ]
    )
    programme = [
        # Bach: three concerts; the second piece on concert 1 counts it once
        ("1", "Bach, Johann", "Mass in B minor"),
        ("1", "Bach, Johann", "Goldberg Variations"),
        ("2", "Bach, Johann", "Goldberg Variations"),
        ("3", "Bach, Johann", "St Matthew Passion"),
        # no profession claim and a single work, yet on four concerts
        *((concert, "Hensel, Fanny", "Easter Sonata") for concert in ("1", "2", "3", "4")),
        ("1", "Maestro, Some", "Fanfare for Orchestra"),
        ("2", "Maestro, Some", "Lullaby for Strings"),
    ]
    concerts = FakeSource(
        records=tuple(
            perf_mention(
                f"perf:{concert}:{title}",
                title,
                composer,
                {"concert_id": concert, "date": f"1990-01-0{concert}", "conductors": ["Maestro, Some"]},
            )
            for concert, composer, title in programme
        ),
        name="berlinphil",
        base_url="https://bp.example",
    )
    # hundreds of works in a catalogue, none of them ever programmed
    catalogue = FakeSource(
        records=tuple(
            mention(title, "Rondeau, Michel", f"imslp:{title}")
            for title in ("Prelude", "Toccata", "Chorale", "Fugue")
        ),
        name="imslp_works",
        base_url="https://imslp.org",
    )
    with factory() as s:
        ingest_source(s, people)
        ingest_source(s, concerts)
        ingest_source(s, catalogue)
        derive_concerts(s)
        s.commit()
    yield TestClient(create_app("test-silver-composers", lambda: factory))


def test_list_composers_takes_performed_works_not_the_profession(composers_client: TestClient) -> None:
    r = composers_client.get("/v1/composers")
    assert r.status_code == 200
    data = r.json()
    # Maestro: own concerts don't count, and his works reach only two;
    # Rondeau: four catalogue works, none performed
    assert [(i["label"], i["concert_count"], i["recording_count"]) for i in data["items"]] == [
        ("Johann Bach", 3, 0),
        ("Fanny Hensel", 4, 0),
    ]
    assert data["total"] == 2


def test_people_carry_their_name_parts_and_list_by_surname(composers_client: TestClient) -> None:
    """The sources print "Bach, Johann" and "Hensel, Fanny"; ingest labels them
    in natural order and keeps the parts, and the list goes by surname, so
    Bach comes before Hensel although "Fanny" sorts before "Johann"."""
    items = composers_client.get("/v1/composers").json()["items"]
    assert [(i["label"], i["given_name"], i["surname"]) for i in items] == [
        ("Johann Bach", "Johann", "Bach"),
        ("Fanny Hensel", "Fanny", "Hensel"),
    ]
    bach = items[0]["id"]
    detail = composers_client.get(f"/v1/composers/{bach}").json()
    assert (detail["given_name"], detail["surname"]) == ("Johann", "Bach")
    entity = composers_client.get(f"/v1/entities/{bach}").json()
    assert (entity["given_name"], entity["surname"]) == ("Johann", "Bach")
    listed = composers_client.get("/v1/entities", params={"q": "Hensel"}).json()["items"]
    assert [(i["given_name"], i["surname"]) for i in listed] == [("Fanny", "Hensel")]


def test_list_composers_sorts_by_concerts_of_their_works(composers_client: TestClient) -> None:
    data = composers_client.get("/v1/composers?sort=concerts").json()
    assert [i["label"] for i in data["items"]] == ["Fanny Hensel", "Johann Bach"]


def test_non_composers_keep_their_own_concert_counts(composers_client: TestClient) -> None:
    items = composers_client.get("/v1/conductors").json()["items"]
    assert [(i["label"], i["concert_count"]) for i in items] == [("Some Maestro", 4)]


def test_list_composers_search_filter(composers_client: TestClient) -> None:
    data = composers_client.get("/v1/composers?q=Bach").json()
    assert data["total"] == 1
    assert data["items"][0]["label"] == "Johann Bach"


def test_list_composers_pagination(composers_client: TestClient) -> None:
    data = composers_client.get("/v1/composers?page=1&limit=1").json()
    assert data["total"] == 2
    assert data["limit"] == 1
    assert len(data["items"]) == 1


def test_list_composers_filter_by_source(composers_client: TestClient) -> None:
    # Hensel exists only as a programme mention's composer; Bach also has a record in "fake"
    assert composers_client.get("/v1/composers?source=fake").json()["total"] == 1
    assert composers_client.get("/v1/composers?source=nobody").json()["total"] == 0


def test_list_composers_invalid_page_returns_422(client: TestClient) -> None:
    assert client.get("/v1/composers?page=0").status_code == 422


def test_list_composers_invalid_limit_returns_422(client: TestClient) -> None:
    assert client.get("/v1/composers?limit=0").status_code == 422
    assert client.get("/v1/composers?limit=101").status_code == 422


def test_get_composer_returns_detail_with_claims(composers_client: TestClient) -> None:
    r = composers_client.get(f"/v1/composers/{_person_id(composers_client, 'Johann Bach')}")
    assert r.status_code == 200
    data = r.json()
    assert data["label"] == "Johann Bach"
    assert data["kind"] == "person"
    predicates = {c["predicate"] for c in data["claims"]}
    assert "has_profession" in predicates


@pytest.mark.parametrize("label", ["Some Maestro", "Jane Doe"])
def test_get_composer_404s_for_people_the_list_leaves_out(composers_client: TestClient, label: str) -> None:
    """A composer page exists only for people /v1/composers lists: a soloist, or
    someone tagged composer whose works are barely programmed, gets a 404."""
    person_id = _person_id(composers_client, label)
    assert composers_client.get(f"/v1/composers/{person_id}").status_code == 404
    assert composers_client.get(f"/v1/entities/{person_id}").status_code == 200


def test_claim_source_url_is_record_page(client: TestClient) -> None:
    """Claims point at the exact source page they came from, not the source homepage."""
    data = client.get(f"/v1/entities/{_person_id(client, 'Ludwig van Beethoven')}").json()
    profession = next(c for c in data["claims"] if c["predicate"] == "has_profession")
    assert profession["source"] == "fake"
    assert profession["source_url"] == "https://fake.example/wiki/Q255"
    assert profession["source_external_id"] == "Q255"


def test_claim_source_url_is_none_without_record_page(client: TestClient) -> None:
    """Records without a page URL carry no link, not the source homepage."""
    data = client.get(f"/v1/entities/{_person_id(client, 'Johann Bach')}").json()
    profession = next(c for c in data["claims"] if c["predicate"] == "has_profession")
    assert profession["source_url"] is None


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://src.example/work/1", "https://src.example/work/1"),
        ("https://src.example", None),
        ("https://src.example/", None),
        (None, None),
        ("", None),
    ],
)
def test_deep_link_drops_the_source_homepage(url: str | None, expected: str | None) -> None:
    """A record whose URL is just the source's homepage (Open Opus) gets no link either."""
    assert deep_link(url, "https://src.example") == expected


def test_get_composer_not_found(client: TestClient) -> None:
    r = client.get("/v1/composers/00000000-0000-0000-0000-000000000000")
    assert r.status_code == 404


def test_get_composer_invalid_uuid_path_returns_422(client: TestClient) -> None:
    assert client.get("/v1/composers/not-a-uuid").status_code == 422


def test_list_soloists_invalid_page_returns_422(client: TestClient) -> None:
    assert client.get("/v1/soloists?page=0").status_code == 422


def test_list_soloists_invalid_limit_returns_422(client: TestClient) -> None:
    assert client.get("/v1/soloists?limit=0").status_code == 422
    assert client.get("/v1/soloists?limit=101").status_code == 422


def test_list_conductors_invalid_page_returns_422(client: TestClient) -> None:
    assert client.get("/v1/conductors?page=0").status_code == 422


def test_list_conductors_invalid_limit_returns_422(client: TestClient) -> None:
    assert client.get("/v1/conductors?limit=0").status_code == 422
    assert client.get("/v1/conductors?limit=101").status_code == 422


# --- /v1/stats ---


def test_stats_reports_dataset_counts(client: TestClient) -> None:
    r = client.get("/v1/stats")
    assert r.status_code == 200
    data = r.json()
    assert data["entities_by_kind"]["person"] == 5
    assert data["entities_by_kind"]["profession"] == 3  # soloist, conductor, composer
    assert data["entities_total"] == sum(data["entities_by_kind"].values())
    assert data["records_by_source"] == {"fake": 5}  # mentions are not entity records
    assert data["works"] == 1  # both mentions resolve to one work (matching Op. 67)
    assert data["work_mentions"] == 2
    assert sum(data["mentions_by_status"].values()) == 2


# --- /v1/entities ---


def test_list_entities_searches_all_kinds(client: TestClient) -> None:
    r = client.get("/v1/entities?q=soloist")
    assert r.status_code == 200
    data = r.json()
    assert data["total"] == 1
    assert data["items"][0]["kind"] == "profession"


def test_list_entities_kind_filter(client: TestClient) -> None:
    r = client.get("/v1/entities?kind=profession")
    assert r.status_code == 200
    data = r.json()
    assert data["total"] == 3
    assert {item["label"] for item in data["items"]} == {"soloist", "conductor", "composer"}


def test_entity_detail_links_claim_objects(client: TestClient) -> None:
    jane = client.get("/v1/entities?q=Doe").json()["items"][0]
    r = client.get(f"/v1/entities/{jane['id']}")
    assert r.status_code == 200
    data = r.json()
    assert data["label"] == "Jane Doe"
    profession = next(c for c in data["claims"] if c["predicate"] == "has_profession")
    assert profession["object_label"] == "soloist"
    assert profession["object_id"] is not None  # navigable to the profession entity
    literal = next(c for c in data["claims"] if c["predicate"] == "performs_as")
    assert (literal["value"], literal["object_id"]) == ("violin", None)


def test_entity_detail_reports_incoming_claims(client: TestClient) -> None:
    soloist = client.get("/v1/entities?q=soloist&kind=profession").json()["items"][0]
    r = client.get(f"/v1/entities/{soloist['id']}")
    assert r.status_code == 200
    data = r.json()
    assert data["incoming_total"] == 2  # Doe, Jane + Multi, Person
    subjects = {c["subject_label"] for c in data["incoming"]}
    assert subjects == {"Jane Doe", "Person Multi"}
    assert all(c["predicate"] == "has_profession" for c in data["incoming"])


def test_entity_detail_404_for_missing(client: TestClient) -> None:
    assert client.get("/v1/entities/00000000-0000-0000-0000-000000000000").status_code == 404


def test_crud_not_found_surfaces_as_404_with_detail(client: TestClient, gold_client: TestClient) -> None:
    """A NotFoundError raised in crud maps to a 404 whose body matches
    FastAPI's HTTPException shape, on both the silver and gold apps."""
    for app_client in (client, gold_client):
        r = app_client.get("/v1/entities/00000000-0000-0000-0000-000000000000")
        assert r.status_code == 404
        assert r.json() == {"detail": "entity not found"}


def test_list_entities_random_order_samples(client: TestClient) -> None:
    r = client.get("/v1/entities?order=random&kind=person&limit=3")
    assert r.status_code == 200
    data = r.json()
    assert data["total"] == 5  # total still reports the full population
    assert len(data["items"]) == 3
    assert all(item["kind"] == "person" for item in data["items"])


def test_list_entities_rejects_unknown_order(client: TestClient) -> None:
    assert client.get("/v1/entities?order=nope").status_code == 422


# --- /v1/mentions ---


@pytest.fixture
def review_client() -> Iterator[TestClient]:
    """Client over a dataset where one mention landed in needs_review."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    factory = init_db(engine)
    programmes = FakeSource(
        records=(
            # similar-but-not-identical titles: the second scores in the review band
            mention("Songs of a Wayfarer", "Mahler, Gustav", "m1"),
            mention("Songs of a Traveller", "Mahler, Gustav", "m2"),
        ),
        name="programmes",
        base_url="https://programmes.example",
    )
    with factory() as s:
        ingest_source(s, programmes)

    yield TestClient(create_app("test-silver", lambda: factory))


def test_mentions_needs_review_lists_queue_with_candidate(review_client: TestClient) -> None:
    r = review_client.get("/v1/mentions?status=needs_review")
    assert r.status_code == 200
    data = r.json()
    assert data["total"] == 1
    queued = data["items"][0]
    assert queued["title"] == "Songs of a Traveller"
    assert queued["composer"] == "Mahler, Gustav"
    assert queued["status"] == "needs_review"
    assert queued["score"] is not None
    assert queued["candidate_title"] == "Songs of a Wayfarer"
    assert queued["candidate_work_id"] is not None
    assert queued["work_id"] is None  # not resolved yet


def test_mentions_unfiltered_includes_resolved(review_client: TestClient) -> None:
    r = review_client.get("/v1/mentions")
    assert r.status_code == 200
    data = r.json()
    assert data["total"] == 2
    by_status = {m["status"]: m for m in data["items"]}
    assert by_status["created"]["work_title"] == "Songs of a Wayfarer"  # resolved to its work


# --- /v1/works ---


def test_list_works_with_aliases_and_mention_count(client: TestClient) -> None:
    r = client.get("/v1/works")
    assert r.status_code == 200
    data = r.json()
    assert data["total"] == 1
    work = data["items"][0]
    assert work["canonical_title"] == "Symphony No. 5, Op. 67"
    assert work["composer_label"] == "Ludwig van Beethoven"
    assert work["composer_id"] is not None
    assert work["mention_count"] == 2
    assert "Sinfonie Nr. 5, op. 67" in work["aliases"]
    assert work["opus_number"] == "67"


def test_list_works_searches_by_composer(client: TestClient) -> None:
    assert client.get("/v1/works?q=Beethoven").json()["total"] == 1
    assert client.get("/v1/works?q=Nobody").json()["total"] == 0


@pytest.fixture
def two_source_client() -> Iterator[TestClient]:
    """Two sources reporting the *same* title, plus one title only ``roh`` has.

    The shared title is the interesting case: ``add_work_title_alias`` dedupes
    aliases by (work, title key) across sources, so filtering works by
    ``work_titles.source_id`` would lose the second source's works entirely.
    """
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    factory = init_db(engine)
    programmes = FakeSource(
        records=(mention("Symphony No. 5, Op. 67", "Beethoven, Ludwig van", "p1"),),
        name="programmes",
        base_url="https://programmes.example",
    )
    roh = FakeSource(
        records=(
            mention("Symphony No. 5, Op. 67", "Beethoven, Ludwig van", "r1"),
            mention("Die Walküre", "Wagner, Richard", "r2"),
        ),
        name="roh",
        base_url="https://roh.example",
    )
    with factory() as s:
        ingest_source(s, programmes)
        ingest_source(s, roh)
    yield TestClient(create_app("test-silver", lambda: factory))


def test_list_works_filters_by_source(two_source_client: TestClient) -> None:
    titles = {w["canonical_title"] for w in two_source_client.get("/v1/works").json()["items"]}
    assert titles == {"Symphony No. 5, Op. 67", "Die Walküre"}

    roh = two_source_client.get("/v1/works?source=roh").json()
    # The shared title is reported by roh too, even though programmes recorded
    # the work_titles row first.
    assert {w["canonical_title"] for w in roh["items"]} == {"Symphony No. 5, Op. 67", "Die Walküre"}
    assert roh["total"] == 2

    programmes = two_source_client.get("/v1/works?source=programmes").json()
    assert {w["canonical_title"] for w in programmes["items"]} == {"Symphony No. 5, Op. 67"}
    assert programmes["total"] == 1

    assert two_source_client.get("/v1/works?source=nobody").json()["total"] == 0


def test_list_works_combines_source_and_search(two_source_client: TestClient) -> None:
    assert two_source_client.get("/v1/works?source=roh&q=Walküre").json()["total"] == 1
    assert two_source_client.get("/v1/works?source=programmes&q=Walküre").json()["total"] == 0


# --- /v1/works/{work_id} ---


def test_work_detail_returns_metadata_aliases_and_proof(client: TestClient) -> None:
    work_id = client.get("/v1/works").json()["items"][0]["id"]
    r = client.get(f"/v1/works/{work_id}")
    assert r.status_code == 200
    work = r.json()
    assert work["id"] == work_id
    assert work["canonical_title"] == "Symphony No. 5, Op. 67"
    assert work["composer_label"] == "Ludwig van Beethoven"
    assert work["opus_number"] == "67"
    assert work["mention_count"] == 2
    assert work["aliases"] == ["Sinfonie Nr. 5, op. 67"]
    assert work["premiere_date"] is None  # no fixture mention carries raw["premiere"]
    assert work["premiere_place"] is None
    assert [p["source"] for p in work["proof"]] == ["programmes"]
    assert work["proof"][0]["source_url"] is None


def test_gold_work_detail_carries_the_premiere(promote_gold: PromoteGold) -> None:
    factory = _seeded_factory()
    with factory() as s:
        ingest_source(
            s,
            FakeSource(
                records=(
                    perf_mention(
                        "Q1:Q255",
                        "Symphony No. 5, Op. 67",
                        "Beethoven, Ludwig van",
                        {"premiere": {"date": "1808-12-22", "place": "Theater an der Wien"}},
                    ),
                ),
                name="wikidata_works",
            ),
        )
        gold_factory = promote_gold(s)
    gold = TestClient(create_app("test-gold", lambda: gold_factory))

    work_id = gold.get("/v1/works").json()["items"][0]["id"]
    work = gold.get(f"/v1/works/{work_id}").json()
    assert (work["premiere_date"], work["premiere_place"]) == ("1808-12-22", "Theater an der Wien")


def test_gold_work_carries_identifiers_links_and_derived_works(promote_gold: PromoteGold) -> None:
    bach = "Bach, Johann Sebastian"
    concerto = "Brandenburg Concerto No. 3, BWV 1048"
    movement = "Allegro (from Brandenburg Concerto No. 3, BWV 1048)"
    factory = _seeded_factory()
    with factory() as s:
        ingest_source(
            s,
            FakeSource(
                records=(
                    perf_mention("Q1:Q1339", concerto, bach, {"item": "http://www.wikidata.org/entity/Q1"}),
                    mention(movement, bach, "m2"),
                ),
                name="wikidata_works",
            ),
        )
        link_works(s)
        s.commit()
        gold_factory = promote_gold(s)
    gold = TestClient(create_app("test-gold", lambda: gold_factory))

    by_title = {
        w["canonical_title"]: w for w in gold.get("/v1/works", params={"q": "Brandenburg"}).json()["items"]
    }
    listed = by_title[concerto]
    assert listed["identifiers"] == [
        {"scheme": "BWV", "value": "1048"},
        {"scheme": "wikidata", "value": "Q1"},
    ]
    assert listed["wikidata_id"] == "Q1"

    parent = gold.get(f"/v1/works/{listed['id']}").json()
    part_id = by_title[movement]["id"]
    assert parent["derived"] == [{"relation": "part_of", "work_id": part_id, "title": movement}]
    assert parent["links"] == []
    part = gold.get(f"/v1/works/{part_id}").json()
    assert part["links"] == [{"relation": "part_of", "work_id": listed["id"], "title": concerto}]
    assert part["identifiers"] == []  # BWV 1048 is its parent's number, not its own

    composer_id = parent["composer_id"]
    composer_works = gold.get(f"/v1/composers/{composer_id}/works").json()["items"]
    assert {w["wikidata_id"] for w in composer_works} == {"Q1", None}


def test_work_detail_unknown_id_is_404(client: TestClient) -> None:
    assert client.get(f"/v1/works/{uuid.uuid4()}").status_code == 404


def test_work_detail_rejects_a_non_uuid(client: TestClient) -> None:
    assert client.get("/v1/works/not-a-uuid").status_code == 422


# --- concerts (gold app) ---


@pytest.fixture
def concerts_client(promote_gold: PromoteGold) -> Iterator[TestClient]:
    """Gold client over a dataset with derived concerts."""
    gold_factory = _concerts_gold(promote_gold)
    yield TestClient(create_app("test-gold-concerts", lambda: gold_factory))


def _concerts_gold(promote_gold: PromoteGold) -> sessionmaker[Session]:
    """Karajan conducts Strauss (with Mutter as soloist) and Berlioz; Abbado
    conducts Mahler. Promoted, and a factory over the result."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    factory = init_db(engine)
    berlinphil = FakeSource(
        records=(
            perf_mention(
                "perf:1-1",
                "Ein Heldenleben",
                "Richard Strauss",
                {
                    "concert_id": "1",
                    "date": "1985-03-01",
                    "season": "1984/85",
                    "url": "https://dch.example/1",
                    "conductors": ["Karajan, Herbert von"],
                    "soloists": [{"name": "Mutter, Anne-Sophie", "discipline": "violin"}],
                },
            ),
            perf_mention(
                "perf:2-1",
                "Symphonie fantastique",
                "Hector Berlioz",
                {
                    "concert_id": "2",
                    "date": "1987-05-12",
                    "url": "https://dch.example/2",
                    "conductors": ["Karajan, Herbert von"],
                },
            ),
            perf_mention(
                "perf:3-1",
                "Symphony No. 9",
                "Gustav Mahler",
                {
                    "concert_id": "3",
                    "date": "1999-10-02",
                    "url": "https://dch.example/3",
                    "conductors": ["Abbado, Claudio"],
                },
            ),
            _person("Karajan, Herbert von", SourceClaim("has_profession", "profession", "conductor")),
            _person("Abbado, Claudio", SourceClaim("has_profession", "profession", "conductor")),
            _person("Mutter, Anne-Sophie", SourceClaim("has_profession", "profession", "soloist")),
        ),
        name="berlinphil",
        base_url="https://bp.example",
    )
    with factory() as s:
        ingest_source(s, berlinphil)
        derive_concerts(s)
        s.commit()
        return promote_gold(s)


def test_conductors_sortable_by_concert_count(concerts_client: TestClient) -> None:
    data = concerts_client.get("/v1/conductors?sort=concerts").json()
    assert [(i["label"], i["concert_count"]) for i in data["items"]] == [
        ("Herbert von Karajan", 2),
        ("Claudio Abbado", 1),
    ]
    # default sort stays alphabetical, counts still present
    by_label = concerts_client.get("/v1/conductors").json()
    assert [i["label"] for i in by_label["items"]] == ["Claudio Abbado", "Herbert von Karajan"]


def test_person_concerts_lists_newest_first_with_works(concerts_client: TestClient) -> None:
    karajan = concerts_client.get("/v1/conductors?q=Karajan").json()["items"][0]
    data = concerts_client.get(f"/v1/people/{karajan['id']}/concerts").json()
    assert data["person_label"] == "Herbert von Karajan"
    assert data["total"] == 2
    assert [c["date"] for c in data["items"]] == ["1987-05-12", "1985-03-01"]  # newest first
    assert data["items"][0]["works"] == ["Symphonie fantastique"]
    assert data["items"][0]["role"] == "conductor"
    assert data["items"][0]["url"] == "https://dch.example/2"
    assert data["items"][0]["source"] == "berlinphil"


def test_concerts_list_newest_first_with_summaries(concerts_client: TestClient) -> None:
    data = concerts_client.get("/v1/concerts").json()
    assert data["total"] == 3
    assert [c["date"] for c in data["items"]] == ["1999-10-02", "1987-05-12", "1985-03-01"]
    heldenleben = data["items"][2]
    assert heldenleben["conductors"] == ["Karajan, Herbert von"]
    assert heldenleben["soloist_count"] == 1
    assert heldenleben["work_count"] == 1
    assert heldenleben["season"] == "1984/85"
    assert heldenleben["source"] == "berlinphil"


def test_concerts_list_search_by_participant_and_source(concerts_client: TestClient) -> None:
    assert concerts_client.get("/v1/concerts?q=Karajan").json()["total"] == 2
    assert concerts_client.get("/v1/concerts?q=Mutter").json()["total"] == 1  # soloist name matches too
    assert concerts_client.get("/v1/concerts?source=berlinphil").json()["total"] == 3
    assert concerts_client.get("/v1/concerts?source=nyphil").json()["total"] == 0


def test_concert_detail_has_participants_and_programme(concerts_client: TestClient) -> None:
    concert_id = concerts_client.get("/v1/concerts?q=Mutter").json()["items"][0]["id"]
    data = concerts_client.get(f"/v1/concerts/{concert_id}").json()
    assert data["date"] == "1985-03-01"
    assert data["url"] == "https://dch.example/1"
    by_role = {p["role"]: p for p in data["participants"]}
    assert by_role["conductor"]["name"] == "Karajan, Herbert von"
    assert by_role["conductor"]["entity_id"] is not None
    assert by_role["soloist"]["name"] == "Mutter, Anne-Sophie"
    assert by_role["soloist"]["discipline"] == "violin"
    assert by_role["soloist"]["entity_id"] is not None
    assert data["works"] == [{"title": "Ein Heldenleben", "composer": "Richard Strauss"}]


def test_concert_detail_404(concerts_client: TestClient) -> None:
    assert concerts_client.get(f"/v1/concerts/{uuid.uuid4()}").status_code == 404
    # ids are uuids; the old integer form is rejected rather than looked up
    assert concerts_client.get("/v1/concerts/999").status_code == 422


def test_person_concerts_404_and_invalid_sort(concerts_client: TestClient) -> None:
    assert concerts_client.get("/v1/people/00000000-0000-0000-0000-000000000000/concerts").status_code == 404
    assert concerts_client.get("/v1/conductors?sort=nope").status_code == 422


# --- /v1/composers/{id}/works ---


@pytest.fixture
def composer_works_client(promote_gold: PromoteGold) -> Iterator[TestClient]:
    """Gold client with one composer credited on a concert-backed work and a catalogue-only work."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    factory = init_db(engine)
    berlinphil = FakeSource(
        records=(
            perf_mention(
                "perf:1-1",
                "Ein Heldenleben",
                "Richard Strauss",
                {
                    "concert_id": "1",
                    "date": "1985-03-01",
                    "season": "1984/85",
                    "url": "https://dch.example/1",
                    "conductors": ["Karajan, Herbert von"],
                },
            ),
            _person("Richard Strauss", SourceClaim("has_profession", "profession", "composer")),
        ),
        name="berlinphil",
        base_url="https://bp.example",
    )
    # a source derive_concerts doesn't know how to group — its mention stays
    # a bare catalogue attribution, with no concert to point to.
    imslp = FakeSource(
        records=(mention("Also sprach Zarathustra", "Richard Strauss", external_id="imslp:1"),),
        name="imslp_works",
        base_url="https://imslp.org",
    )
    # a catalogue that records the work's own page in the payload
    catalogue = FakeSource(
        records=(
            perf_mention(
                "cat:1",
                "Don Juan",
                "Richard Strauss",
                {"title": "Don Juan", "url": "https://catalogue.example/work/1"},
            ),
        ),
        name="catalogue",
        base_url="https://catalogue.example",
    )
    with factory() as s:
        ingest_source(s, berlinphil)
        ingest_source(s, imslp)
        ingest_source(s, catalogue)
        derive_concerts(s)
        s.commit()
        gold_factory = promote_gold(s)
    yield TestClient(create_app("test-gold-composer-works", lambda: gold_factory))


def test_composer_works_includes_concert_and_catalogue_proof(composer_works_client: TestClient) -> None:
    composer_id = _person_id(composer_works_client, "Richard Strauss")
    data = composer_works_client.get(f"/v1/composers/{composer_id}/works").json()
    assert data["composer_id"] == composer_id
    assert data["total"] == 3

    by_title = {w["canonical_title"]: w for w in data["items"]}

    heldenleben = by_title["Ein Heldenleben"]
    assert heldenleben["proof"] != []
    proof = heldenleben["proof"][0]
    assert proof["source"] == "berlinphil"
    assert proof["source_url"] == "https://dch.example/1"
    assert proof["date"] == "1985-03-01"

    # every work has proof, even one with no concert/recording behind it
    zarathustra = by_title["Also sprach Zarathustra"]
    assert zarathustra["proof"] != []
    proof = zarathustra["proof"][0]
    assert proof["source"] == "imslp_works"
    assert proof["source_url"] is None
    assert proof["date"] is None

    # a catalogue-only proof links to the work's own page, not the homepage
    don_juan = by_title["Don Juan"]
    assert don_juan["proof"][0]["source_url"] == "https://catalogue.example/work/1"
    work = composer_works_client.get(f"/v1/works/{don_juan['id']}").json()
    assert work["proof"][0]["source_url"] == "https://catalogue.example/work/1"


@pytest.fixture
def played_works_client(promote_gold: PromoteGold) -> Iterator[TestClient]:
    """Gold client over one composer whose works are performed and recorded unevenly."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    factory = init_db(engine)

    def played(key: str, date: str, title: str) -> WorkMentionDocument:
        raw: dict[str, object] = {
            "concert_id": key,
            "date": date,
            "season": "1984/85",
            "url": f"https://dch.example/{key}",
            "conductors": ["Karajan, Herbert von"],
        }
        return perf_mention(f"perf:{key}-{title}", title, "Richard Strauss", raw)

    berlinphil = FakeSource(
        records=(
            played("1", "1985-03-01", "Don Juan, Op. 20"),
            played("2", "1986-03-01", "DON JUAN, OP. 20"),
            played("3", "1987-03-01", "Tondichtung Don Juan op. 20"),
            played("1", "1985-03-01", "Macbeth, Op. 23"),
            _person("Richard Strauss", SourceClaim("has_profession", "profession", "composer")),
        ),
        name="berlinphil",
        base_url="https://bp.example",
    )
    dg = FakeSource(
        records=(
            perf_mention("r:a1#w0", "Macbeth, Op. 23", "Richard Strauss", _recording_raw("a1", "Macbeth")),
            perf_mention("r:a2#w0", "Macbeth, Op. 23", "Richard Strauss", _recording_raw("a2", "Macbeth")),
            perf_mention("r:a2#w1", "Don Juan, Op. 20", "Richard Strauss", _recording_raw("a2", "Macbeth")),
        ),
        name="dg",
        base_url="https://dg.example",
    )
    catalogue = FakeSource(
        records=(mention("Aus Italien, Op. 16", "Richard Strauss", external_id="c:1"),),
        name="catalogue",
        base_url="https://catalogue.example",
    )
    with factory() as s:
        for source in (berlinphil, dg, catalogue):
            ingest_source(s, source)
        derive_concerts(s)
        derive_recordings(s)
        s.commit()
        gold_factory = promote_gold(s)
    yield TestClient(create_app("test-gold-played-works", lambda: gold_factory))


@pytest.mark.parametrize(
    ("sort", "order"),
    [
        ("concerts", ["Don Juan, Op. 20", "Macbeth, Op. 23", "Aus Italien, Op. 16"]),
        ("recordings", ["Macbeth, Op. 23", "Don Juan, Op. 20", "Aus Italien, Op. 16"]),
        ("label", ["Aus Italien, Op. 16", "Don Juan, Op. 20", "Macbeth, Op. 23"]),
    ],
)
def test_composer_works_sorted_by_popularity(
    played_works_client: TestClient, sort: str, order: list[str]
) -> None:
    composer_id = _person_id(played_works_client, "Richard Strauss")
    url = f"/v1/composers/{composer_id}/works?sort={sort}"
    data = played_works_client.get(url).json()
    assert [w["canonical_title"] for w in data["items"]] == order
    paged = [played_works_client.get(f"{url}&limit=1&page={p}").json()["items"][0] for p in (1, 2, 3)]
    assert paged == data["items"]


def test_composer_works_combine_what_each_source_holds(played_works_client: TestClient) -> None:
    composer_id = _person_id(played_works_client, "Richard Strauss")
    items = played_works_client.get(f"/v1/composers/{composer_id}/works?sort=concerts").json()["items"]
    don_juan, _macbeth, aus_italien = items
    assert (don_juan["concert_count"], don_juan["recording_count"], don_juan["mention_count"]) == (3, 1, 4)
    assert don_juan["last_performed"] == "1987-03-01"
    assert don_juan["aliases"] == ["Tondichtung Don Juan op. 20"]  # capitals alone make no other title
    assert don_juan["sources"] == [
        {
            "source": "berlinphil",
            "source_url": "https://dch.example/3",
            "mention_count": 3,
            "concert_count": 3,
            "recording_count": 0,
        },
        {
            "source": "dg",
            "source_url": "https://dg.example/a2",
            "mention_count": 1,
            "concert_count": 0,
            "recording_count": 1,
        },
    ]
    assert (aus_italien["concert_count"], aus_italien["last_performed"]) == (0, None)
    assert [s["source"] for s in aus_italien["sources"]] == ["catalogue"]


def test_composer_works_in_a_period(played_works_client: TestClient) -> None:
    composer_id = _person_id(played_works_client, "Richard Strauss")
    url = f"/v1/composers/{composer_id}/works?sort=concerts"

    def counts(query: str) -> dict[str, tuple[int, int]]:
        data = played_works_client.get(url + query).json()
        assert data["total"] == len(data["items"])
        assert data["decades"] == [{"start": 1980, "concert_count": 3}]  # the same in every period
        return {w["canonical_title"]: (w["concert_count"], w["recording_count"]) for w in data["items"]}

    don_juan, macbeth = "Don Juan, Op. 20", "Macbeth, Op. 23"
    assert counts("&from_year=1986&to_year=1987") == {don_juan: (2, 0)}
    assert counts("&to_year=1985") == {don_juan: (1, 0), macbeth: (1, 0)}  # both ends inclusive
    assert counts("&from_year=2000") == {don_juan: (0, 1), macbeth: (0, 2)}  # by release date
    assert counts("&from_year=1900&to_year=1950") == {}

    first = played_works_client.get(url + "&to_year=1985").json()["items"][0]
    assert first["last_performed"] == "1985-03-01"
    assert first["decades"] == [{"start": 1980, "concert_count": 3}]  # all years, like the page's
    assert [s["source"] for s in first["sources"]] == ["berlinphil"]
    assert played_works_client.get(url + "&from_year=85").status_code == 422


def test_composer_works_404_and_invalid_sort(composer_works_client: TestClient) -> None:
    r = composer_works_client.get("/v1/composers/00000000-0000-0000-0000-000000000000/works")
    assert r.status_code == 404
    composer_id = _person_id(composer_works_client, "Richard Strauss")
    assert composer_works_client.get(f"/v1/composers/{composer_id}/works?sort=nope").status_code == 422


def _recording_raw(catalogue: str, works_title: str) -> dict[str, object]:
    return {
        "_source": "llm",
        "_kind": "recording",
        "record_key": f"https://dg.example/{catalogue}",
        "url": f"https://dg.example/{catalogue}",
        "title": f"Album {works_title}",
        "release_date": "2024-03-15" if catalogue == "a1" else "2020-01-01",
        "label": "Deutsche Grammophon",
        "catalogue_number": catalogue,
        "format": "CD",
        "artists": [
            {"name": "Rattle, Simon", "role": "conductor", "discipline": None},
            {"name": "Jansen, Janine", "role": "soloist", "discipline": "violin"},
        ],
    }


@pytest.fixture
def recordings_client(promote_gold: PromoteGold) -> Iterator[TestClient]:
    """Gold client over a dataset with derived recordings."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    factory = init_db(engine)
    dg = FakeSource(
        records=(
            perf_mention("r:a1#w0", "Symphony No. 9", "Beethoven", _recording_raw("a1", "Beethoven")),
            perf_mention("r:a2#w0", "The Four Seasons", "Vivaldi", _recording_raw("a2", "Vivaldi")),
            _person("Rattle, Simon", SourceClaim("has_profession", "profession", "conductor")),
            _person("Jansen, Janine", SourceClaim("has_profession", "profession", "soloist")),
        ),
        name="deutschegrammophon",
        base_url="https://dg.example",
    )
    with factory() as s:
        ingest_source(s, dg)
        derive_recordings(s)
        s.commit()
        gold_factory = promote_gold(s)
    yield TestClient(create_app("test-gold-recordings", lambda: gold_factory))


def test_recordings_list_newest_first_with_summaries(recordings_client: TestClient) -> None:
    data = recordings_client.get("/v1/recordings").json()
    assert data["total"] == 2
    assert [r["release_date"] for r in data["items"]] == ["2024-03-15", "2020-01-01"]  # newest first
    top = data["items"][0]
    assert top["title"] == "Album Beethoven"
    assert top["label"] == "Deutsche Grammophon"
    assert top["catalogue_number"] == "a1"
    assert top["conductors"] == ["Rattle, Simon"]
    assert top["performer_count"] == 1  # the violinist
    assert top["work_count"] == 1
    assert top["source"] == "deutschegrammophon"


def test_recordings_list_search_by_participant_and_source(recordings_client: TestClient) -> None:
    assert recordings_client.get("/v1/recordings?q=Beethoven").json()["total"] == 1  # title match
    assert recordings_client.get("/v1/recordings?q=Jansen").json()["total"] == 2  # artist on both
    assert recordings_client.get("/v1/recordings?source=deutschegrammophon").json()["total"] == 2
    assert recordings_client.get("/v1/recordings?source=nyphil").json()["total"] == 0


def test_people_carry_recording_counts_and_sort_by_them(recordings_client: TestClient) -> None:
    data = recordings_client.get("/v1/soloists?sort=recordings").json()
    assert [(i["label"], i["recording_count"]) for i in data["items"]] == [("Janine Jansen", 2)]
    # conductors are on both albums too, and the counts survive the default sort
    by_label = recordings_client.get("/v1/conductors").json()
    assert [(i["label"], i["recording_count"]) for i in by_label["items"]] == [("Simon Rattle", 2)]


def test_people_without_recordings_report_zero(client: TestClient) -> None:
    jane = next(i for i in client.get("/v1/soloists").json()["items"] if i["label"] == "Jane Doe")
    assert jane["recording_count"] == 0
    assert jane["concert_count"] == 0


def test_people_reject_an_unknown_sort(client: TestClient) -> None:
    assert client.get("/v1/soloists?sort=nope").status_code == 422


def test_people_filter_by_source(client: TestClient) -> None:
    # the person records all come from "fake"; "programmes" only reported works
    assert client.get("/v1/soloists?source=fake").json()["total"] == 2
    assert client.get("/v1/soloists?source=programmes").json()["total"] == 0
    assert client.get("/v1/soloists?source=nobody").json()["total"] == 0
    # and the filter composes with the search term
    assert client.get("/v1/soloists?source=fake&q=Doe").json()["total"] == 1


def test_recording_detail_has_artists_and_works(recordings_client: TestClient) -> None:
    recording_id = recordings_client.get("/v1/recordings?q=Beethoven").json()["items"][0]["id"]
    data = recordings_client.get(f"/v1/recordings/{recording_id}").json()
    assert data["catalogue_number"] == "a1"
    assert data["format"] == "CD"
    by_role = {p["role"]: p for p in data["participants"]}
    assert by_role["conductor"]["name"] == "Rattle, Simon"
    assert by_role["conductor"]["entity_id"] is not None
    assert by_role["soloist"]["discipline"] == "violin"
    assert data["works"] == [{"title": "Symphony No. 9", "composer": "Beethoven"}]


def test_recording_detail_404(recordings_client: TestClient) -> None:
    assert recordings_client.get(f"/v1/recordings/{uuid.uuid4()}").status_code == 404
    # ids are uuids; the old integer form is rejected rather than looked up
    assert recordings_client.get("/v1/recordings/999").status_code == 422


def test_person_recordings_lists_credits(recordings_client: TestClient) -> None:
    rattle = recordings_client.get("/v1/conductors?q=Rattle").json()["items"][0]
    data = recordings_client.get(f"/v1/people/{rattle['id']}/recordings").json()
    assert data["person_label"] == "Simon Rattle"
    assert data["total"] == 2
    assert [r["release_date"] for r in data["items"]] == ["2024-03-15", "2020-01-01"]  # newest first
    assert data["items"][0]["role"] == "conductor"
    assert data["items"][0]["works"] == ["Symphony No. 9"]


def test_person_recordings_404_for_missing(recordings_client: TestClient) -> None:
    missing = "00000000-0000-0000-0000-000000000000"
    assert recordings_client.get(f"/v1/people/{missing}/recordings").status_code == 404


def test_person_concerts_on_silver(tmp_path: Path) -> None:
    """Concerts are silver-derived, so the silver app serves them too."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    factory = init_db(engine)
    berlinphil = FakeSource(
        records=(
            perf_mention(
                "perf:1-1",
                "Ein Heldenleben",
                "Richard Strauss",
                {"concert_id": "1", "date": "1985-03-01", "conductors": ["Karajan, Herbert von"]},
            ),
            _person("Karajan, Herbert von", SourceClaim("has_profession", "profession", "conductor")),
        ),
        name="berlinphil",
        base_url="https://bp.example",
    )
    with factory() as s:
        ingest_source(s, berlinphil)
        derive_concerts(s)
        s.commit()
    silver = TestClient(create_app("test-silver-concerts", lambda: factory))

    assert silver.get("/v1/concerts").json()["total"] == 1
    karajan = silver.get("/v1/conductors?q=Karajan").json()["items"][0]
    data = silver.get(f"/v1/people/{karajan['id']}/concerts").json()
    assert data["total"] == 1
    assert data["items"][0]["works"] == ["Ein Heldenleben"]


# --- gold app: same routes over the curated database ---


def test_gold_hides_people_without_performance_evidence(gold_client: TestClient) -> None:
    # the four fake-source people have no mentions and no archive records;
    # only the mentions' composer survives promotion
    data = gold_client.get("/v1/entities", params={"kind": "person"}).json()
    assert [item["label"] for item in data["items"]] == ["Ludwig van Beethoven"]


def test_gold_claim_source_url_survives_promotion(gold_client: TestClient) -> None:
    """Promotion copies entity records, so gold claims still link the exact source page."""
    data = gold_client.get(f"/v1/entities/{_person_id(gold_client, 'Ludwig van Beethoven')}").json()
    profession = next(c for c in data["claims"] if c["predicate"] == "has_profession")
    assert profession["source_url"] == "https://fake.example/wiki/Q255"
    assert profession["source_external_id"] == "Q255"


def test_gold_keeps_works_with_mention_counts(gold_client: TestClient) -> None:
    data = gold_client.get("/v1/works").json()
    assert data["total"] == 1
    assert data["items"][0]["mention_count"] == 2
    assert data["items"][0]["composer_label"] == "Ludwig van Beethoven"


def test_gold_stats_reflect_curation(gold_client: TestClient) -> None:
    stats = gold_client.get("/v1/stats").json()
    assert stats["entities_by_kind"]["person"] == 1
    assert stats["entities_by_kind"].get("profession") == 1  # only the referenced "composer" survives


# --- /v1/entities/{id}/connections ---
#
# Served from the snapshot export-neo4j stores in gold. The graph fixtures take
# it the real way: load the promoted gold into the server at
# COMPOSER_TEST_NEO4J_URL (emptying it first), snapshot it back into gold, and
# skip when that is unset. The tests further down seed snapshots by hand and
# always run, as do the 404, 422 and 503 paths.

NEO4J_URL = os.environ.get("COMPOSER_TEST_NEO4J_URL") or None


@pytest.fixture
def graph() -> Iterator[Driver]:
    if NEO4J_URL is None:
        pytest.skip("COMPOSER_TEST_NEO4J_URL not set")
    user = os.environ.get("COMPOSER_TEST_NEO4J_USER", "neo4j")
    password = os.environ.get("COMPOSER_TEST_NEO4J_PASSWORD", "composers")
    # Each test empties the database: hold it for the whole test.
    with exclusive_neo4j(NEO4J_URL), GraphDatabase.driver(NEO4J_URL, auth=(user, password)) as driver:
        yield driver


def _graph_client(title: str, gold_factory: sessionmaker[Session], graph: Driver) -> TestClient:
    """A gold client serving the snapshot of its own graph projection."""
    with gold_factory() as gold:
        load_graph(gold, graph)
        snapshot_connections(gold, graph)
    return TestClient(create_app(title, lambda: gold_factory))


def _connections(client: TestClient, entity_id: str, query: str = "") -> dict[str, Any]:
    r = client.get(f"/v1/entities/{entity_id}/connections{query}")
    assert r.status_code == 200
    return r.json()


def _entity_id(client: TestClient, label: str) -> str:
    listing = client.get(f"/v1/entities?q={label}").json()
    return next(i["id"] for i in listing["items"] if i["label"] == label)


@pytest.fixture
def concerts_graph(promote_gold: PromoteGold, graph: Driver) -> TestClient:
    return _graph_client("test-gold-concerts-graph", _concerts_gold(promote_gold), graph)


def test_connections_composer_reaches_its_performers(concerts_graph: TestClient) -> None:
    strauss = _entity_id(concerts_graph, "Richard Strauss")
    data = _connections(concerts_graph, strauss)
    performed_by = {i["label"]: i for i in data["items"] if i["relation"] == "performed_by"}
    assert set(performed_by) == {"Herbert von Karajan", "Anne-Sophie Mutter"}
    assert performed_by["Herbert von Karajan"]["weight"] == 1
    assert performed_by["Herbert von Karajan"]["roles"] == ["conductor"]
    assert performed_by["Herbert von Karajan"]["direction"] == "in"


def test_connections_performer_reaches_its_composers(concerts_graph: TestClient) -> None:
    karajan = _entity_id(concerts_graph, "Herbert von Karajan")
    data = _connections(concerts_graph, karajan)
    performed = {i["label"]: i for i in data["items"] if i["relation"] == "performed"}
    # Abbado's Mahler concert is not Karajan's, so Mahler must not appear
    assert set(performed) == {"Richard Strauss", "Hector Berlioz"}
    assert performed["Richard Strauss"]["relations"] == ["performed"]


def test_connections_carry_the_works_that_prove_them(concerts_graph: TestClient) -> None:
    karajan = _entity_id(concerts_graph, "Herbert von Karajan")
    data = _connections(concerts_graph, karajan)
    strauss = next(i for i in data["items"] if i["label"] == "Richard Strauss")
    assert strauss["via"] == ["Ein Heldenleben (1985)"]
    assert strauss["roles"] == ["conductor"]


def test_connections_include_stage_partners(concerts_graph: TestClient) -> None:
    karajan = _entity_id(concerts_graph, "Herbert von Karajan")
    data = _connections(concerts_graph, karajan)
    partners = {i["label"]: i for i in data["items"] if i["relation"] == "appeared_with"}
    assert set(partners) == {"Anne-Sophie Mutter"}
    assert partners["Anne-Sophie Mutter"]["roles"] == ["soloist"]


def test_connections_never_link_an_entity_to_itself(concerts_graph: TestClient) -> None:
    karajan = _entity_id(concerts_graph, "Herbert von Karajan")
    data = _connections(concerts_graph, karajan)
    assert all(i["entity_id"] != karajan for i in data["items"])


def test_connections_drop_the_profession_hub(concerts_graph: TestClient) -> None:
    karajan = _entity_id(concerts_graph, "Herbert von Karajan")
    data = _connections(concerts_graph, karajan)
    assert all(i["relation"] != "has_profession" for i in data["items"])


def test_connections_min_weight_drops_one_off_pairings(concerts_graph: TestClient) -> None:
    karajan = _entity_id(concerts_graph, "Herbert von Karajan")
    data = _connections(concerts_graph, karajan, "?min_weight=2")
    assert data["items"] == []
    assert data["total"] == 0


def test_connections_per_relation_budget_is_per_relation(concerts_graph: TestClient) -> None:
    karajan = _entity_id(concerts_graph, "Herbert von Karajan")
    data = _connections(concerts_graph, karajan, "?per_relation=1")
    by_relation = Counter(i["relation"] for i in data["items"])
    # the budget is spent per relation, so both kinds of edge survive it
    assert by_relation == {"performed": 1, "appeared_with": 1}


def test_connections_limit_caps_the_whole_graph(concerts_graph: TestClient) -> None:
    karajan = _entity_id(concerts_graph, "Herbert von Karajan")
    data = _connections(concerts_graph, karajan, "?limit=1")
    assert len(data["items"]) == 1
    # total counts what cleared min_weight, so a caller can see it was truncated
    assert data["total"] == 3


def test_connections_relation_filter(concerts_graph: TestClient) -> None:
    karajan = _entity_id(concerts_graph, "Herbert von Karajan")
    data = _connections(concerts_graph, karajan, "?relation=performed")
    assert {i["relation"] for i in data["items"]} == {"performed"}
    assert data["total"] == 2


def test_connections_rank_is_rejected_when_unknown(concerts_client: TestClient) -> None:
    karajan = _entity_id(concerts_client, "Herbert von Karajan")
    assert concerts_client.get(f"/v1/entities/{karajan}/connections?rank=magic").status_code == 422


def test_connections_404_for_unknown_entity(concerts_client: TestClient) -> None:
    r = concerts_client.get("/v1/entities/00000000-0000-0000-0000-000000000000/connections")
    assert r.status_code == 404


def test_connections_503_without_a_snapshot(concerts_client: TestClient) -> None:
    """A gold with no snapshot still knows the entity; it just can't draw it."""
    karajan = _entity_id(concerts_client, "Herbert von Karajan")
    r = concerts_client.get(f"/v1/entities/{karajan}/connections")
    assert r.status_code == 503


def _edge(
    family: str,
    neighbour: tuple[str, str],
    weight: int,
    affinity: float,
    *relations: str,
    direction: str = "out",
) -> ConnectionEdge:
    relations = relations or (family,)
    return ConnectionEdge(
        family=family,
        entity_id=neighbour[0],
        label=neighbour[1],
        kind="person",
        relations=list(relations),
        directions=dict.fromkeys(relations, direction),
        weight=weight,
        scores={"affinity": affinity, "weight": float(weight)},
        roles=[],
        via=[],
    )


@pytest.fixture
def seeded_client(promote_gold: PromoteGold) -> TestClient:
    """The concerts gold with a hand-made snapshot for Karajan: two performed
    edges the rankings order differently, a stage partner, and a place linked
    by two claims. The weight counts include edges the pool did not keep."""
    factory = _concerts_gold(promote_gold)
    client = TestClient(create_app("test-gold-seeded", lambda: factory))
    karajan = _entity_id(client, "Herbert von Karajan")
    ids = {
        label: _entity_id(client, label)
        for label in ("Richard Strauss", "Hector Berlioz", "Anne-Sophie Mutter")
    }
    edges = [
        _edge("performed", (ids["Richard Strauss"], "Richard Strauss"), 5, 0.5),
        _edge("performed", (ids["Hector Berlioz"], "Hector Berlioz"), 2, 0.9),
        _edge("appeared_with", (ids["Anne-Sophie Mutter"], "Anne-Sophie Mutter"), 1, 0.7),
        _edge("claims", (str(uuid.uuid4()), "Salzburg"), 2, 0.6, "born_in", "died_in"),
    ]
    weights = {
        "performed": {"1": 4, "2": 1, "5": 1},  # four one-off composers fell out of the pool
        "appeared_with": {"1": 1},
        "claims": {"2": 1},
        "born_in": {"2": 1},
        "died_in": {"2": 1},
    }
    with factory() as gold:
        gold.add(
            EntityConnections(entity_id=uuid.UUID(karajan), payload={"edges": edges, "weights": weights})
        )
        gold.commit()
    return client


def test_snapshot_is_ranked_by_affinity_by_default(seeded_client: TestClient) -> None:
    karajan = _entity_id(seeded_client, "Herbert von Karajan")
    data = _connections(seeded_client, karajan)
    assert [i["label"] for i in data["items"]] == [
        "Hector Berlioz",
        "Anne-Sophie Mutter",
        "Salzburg",
        "Richard Strauss",
    ]
    assert data["items"][0]["score"] == 0.9
    # total counts every edge, kept in the pool or not
    assert data["total"] == 8


def test_snapshot_rank_weight_reorders(seeded_client: TestClient) -> None:
    karajan = _entity_id(seeded_client, "Herbert von Karajan")
    data = _connections(seeded_client, karajan, "?rank=weight")
    assert [i["label"] for i in data["items"]][:1] == ["Richard Strauss"]
    assert all(i["score"] == i["weight"] for i in data["items"])


def test_snapshot_min_weight_filters_edges_and_total(seeded_client: TestClient) -> None:
    karajan = _entity_id(seeded_client, "Herbert von Karajan")
    data = _connections(seeded_client, karajan, "?min_weight=2")
    assert [i["label"] for i in data["items"]] == ["Hector Berlioz", "Salzburg", "Richard Strauss"]
    assert data["total"] == 3


def test_snapshot_relation_filter_names_the_claim_asked_for(seeded_client: TestClient) -> None:
    karajan = _entity_id(seeded_client, "Herbert von Karajan")
    data = _connections(seeded_client, karajan, "?relation=died_in")
    assert [(i["label"], i["relation"], i["relations"]) for i in data["items"]] == [
        ("Salzburg", "died_in", ["born_in", "died_in"])
    ]
    assert data["total"] == 1
    performed = _connections(seeded_client, karajan, "?relation=performed")
    assert {i["relation"] for i in performed["items"]} == {"performed"}
    assert performed["total"] == 6


def test_snapshot_budgets_apply(seeded_client: TestClient) -> None:
    karajan = _entity_id(seeded_client, "Herbert von Karajan")
    data = _connections(seeded_client, karajan, "?per_relation=1")
    assert Counter(i["relation"] for i in data["items"]) == {"performed": 1, "appeared_with": 1, "born_in": 1}
    assert len(_connections(seeded_client, karajan, "?limit=2")["items"]) == 2


def test_snapshot_without_a_row_has_no_neighbours(seeded_client: TestClient) -> None:
    """Once a snapshot exists, an entity missing from it simply has none."""
    abbado = _entity_id(seeded_client, "Claudio Abbado")
    data = _connections(seeded_client, abbado)
    assert data["items"] == []
    assert data["total"] == 0


def _concert(cid: str, title: str, composer: str, conductor: str, **extra: Any) -> WorkMentionDocument:
    return perf_mention(
        f"perf:{cid}",
        title,
        composer,
        {"concert_id": cid, "date": f"20{cid.zfill(2)}-01-01", "conductors": [conductor], **extra},
    )


def _conductor(name: str) -> EntityDocument:
    # conductors become entities through their own records, not through the
    # billing on a mention
    return _person(name, SourceClaim("has_profession", "profession", "conductor"))


def _promoted(promote_gold: PromoteGold, *records: Any) -> sessionmaker[Session]:
    """Ingest ``records`` as one berlinphil source, derive concerts, promote.

    "berlinphil" because derive_concerts dispatches its payload parsing on the
    source name — an invented source's mentions never become concerts.
    """
    factory = init_db(
        create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    )
    with factory() as s:
        ingest_source(s, FakeSource(records=records, name="berlinphil", base_url="https://bp.example"))
        derive_concerts(s)
        s.commit()
        return promote_gold(s)


@pytest.fixture
def affinity_graph(promote_gold: PromoteGold, graph: Driver) -> TestClient:
    """A hub composer who also performs, to exercise the affinity discount.

    One conductor programmes two Beethoven works and two by an unknown; three
    other conductors programme nothing but Beethoven. Both edges out of the
    focused conductor therefore weigh the same, and only the discount can tell
    the distinctive pairing from the unremarkable one. Beethoven is also billed
    once as a soloist — the case where the first read path divided his
    performances by his single appearance and ranked him top.
    """
    gold = _promoted(
        promote_gold,
        _concert("1", "Symphony No. 5", "Ludwig van Beethoven", "Focus, Conductor"),
        _concert("2", "Symphony No. 7", "Ludwig van Beethoven", "Focus, Conductor"),
        _concert("3", "Nocturne in Grey", "Obscure, Anna", "Focus, Conductor"),
        _concert("4", "Prelude in Dust", "Obscure, Anna", "Focus, Conductor"),
        # the same Beethoven works again, under other batons: the hub forms
        _concert("5", "Symphony No. 5", "Ludwig van Beethoven", "Other, One"),
        _concert("6", "Symphony No. 7", "Ludwig van Beethoven", "Other, Two"),
        _concert("7", "Symphony No. 5", "Ludwig van Beethoven", "Other, Three"),
        _concert(
            "8",
            "Rondo a capriccio",
            "Ludwig van Beethoven",
            "Other, One",
            soloists=[{"name": "Ludwig van Beethoven", "discipline": "piano"}],
        ),
        _conductor("Focus, Conductor"),
        _conductor("Other, One"),
        _conductor("Other, Two"),
        _conductor("Other, Three"),
        _person("Ludwig van Beethoven"),
    )
    return _graph_client("test-gold-affinity", gold, graph)


def test_connections_weight_ranking_cannot_separate_the_two(affinity_graph: TestClient) -> None:
    """Both composers were programmed twice, so raw weight calls it a tie."""
    focus = _entity_id(affinity_graph, "Conductor Focus")
    data = _connections(affinity_graph, focus, "?rank=weight&relation=performed")
    weights = {i["label"]: i["weight"] for i in data["items"]}
    assert weights == {"Ludwig van Beethoven": 2, "Anna Obscure": 2}
    assert all(i["score"] == i["weight"] for i in data["items"])


def test_connections_affinity_demotes_the_most_performed(affinity_graph: TestClient) -> None:
    """The discount breaks that tie in favour of the distinctive pairing."""
    focus = _entity_id(affinity_graph, "Conductor Focus")
    data = _connections(affinity_graph, focus, "?relation=performed")
    assert [i["label"] for i in data["items"]] == ["Anna Obscure", "Ludwig van Beethoven"]
    # the weights it is ranking are untouched — only the ordering changed
    assert {i["label"]: i["weight"] for i in data["items"]} == {
        "Anna Obscure": 2,
        "Ludwig van Beethoven": 2,
    }


def test_connections_affinity_holds_for_a_composer_who_performs(affinity_graph: TestClient) -> None:
    """Beethoven's one appearance must not stand in for his six performances."""
    beethoven = _entity_id(affinity_graph, "Ludwig van Beethoven")
    other = _entity_id(affinity_graph, "One Other")
    # the fixture really does bill him as a performer...
    partners = _connections(affinity_graph, other, "?relation=appeared_with")["items"]
    assert [i["entity_id"] for i in partners] == [beethoven]
    # ...and his performed edge is still discounted by his performances (6):
    # 2 / sqrt(6), not 2 / sqrt(1)
    focus = _entity_id(affinity_graph, "Conductor Focus")
    data = _connections(affinity_graph, focus, "?relation=performed")
    scores = {i["label"]: i["score"] for i in data["items"]}
    assert scores["Ludwig van Beethoven"] == pytest.approx(2 / 6**0.5, abs=1e-4)


@pytest.fixture
def wide_graph(promote_gold: PromoteGold, graph: Driver) -> TestClient:
    """One conductor, eight composers, one concert each: more than one
    relation's reservation."""
    gold = _promoted(
        promote_gold,
        *(_concert(str(n), f"Piece {n}", f"Composer, No{n}", "Wide, Conductor") for n in range(1, 9)),
        _conductor("Wide, Conductor"),
    )
    return _graph_client("test-gold-wide", gold, graph)


def test_connections_reserve_then_fill_when_per_relation_is_unset(wide_graph: TestClient) -> None:
    """Six per relation is a reservation, not a cap: the rest of ``limit`` is
    shared out, so a page asking for more nodes gets them."""
    wide = _entity_id(wide_graph, "Conductor Wide")
    assert len(_connections(wide_graph, wide)["items"]) == 8
    assert len(_connections(wide_graph, wide, "?limit=7")["items"]) == 7
    # set explicitly, it is a hard cap
    assert len(_connections(wide_graph, wide, "?per_relation=6")["items"]) == 6


@pytest.fixture
def place_graph(promote_gold: PromoteGold, graph: Driver) -> TestClient:
    """Two people linked to Vienna: Xaver, born there and performed ten
    times; Yvonne, born and died there, and billed once as a soloist (gold
    prunes a person nothing refers to)."""
    gold = _promoted(
        promote_gold,
        _concert(
            "1",
            "Donauwalzer",
            "Composer, Xaver",
            "Some, Conductor",
            soloists=[{"name": "Singer, Yvonne", "discipline": "soprano"}],
        ),
        *(_concert(str(n), "Donauwalzer", "Composer, Xaver", "Some, Conductor") for n in range(2, 11)),
        _conductor("Some, Conductor"),
        _person("Composer, Xaver", SourceClaim("born_in", "place", "Vienna")),
        _person(
            "Singer, Yvonne",
            SourceClaim("born_in", "place", "Vienna"),
            SourceClaim("died_in", "place", "Vienna"),
        ),
    )
    return _graph_client("test-gold-place", gold, graph)


def test_connections_collapse_a_neighbour_linked_by_several_claims(place_graph: TestClient) -> None:
    vienna = _entity_id(place_graph, "Vienna")
    data = _connections(place_graph, vienna)
    yvonne = next(i for i in data["items"] if i["label"] == "Yvonne Singer")
    assert yvonne["relations"] == ["born_in", "died_in"]
    assert yvonne["relation"] == "born_in"
    assert yvonne["direction"] == "in"  # Vienna is the claim's object
    assert yvonne["weight"] == 2  # one source per claim
    assert yvonne["via"] == ["berlinphil"]  # the sources asserting it
    assert [i["label"] for i in data["items"]].count("Yvonne Singer") == 1


def test_connections_rank_a_place_by_its_people_reach(place_graph: TestClient) -> None:
    """On a place, the much-performed composer comes before the better-attested
    singer (1 x ln 12 against 2 x ln 3); raw weight puts them the other way round."""
    vienna = _entity_id(place_graph, "Vienna")
    by_affinity = [i["label"] for i in _connections(place_graph, vienna)["items"]]
    assert by_affinity == ["Xaver Composer", "Yvonne Singer"]
    by_weight = [i["label"] for i in _connections(place_graph, vienna, "?rank=weight")["items"]]
    assert by_weight == ["Yvonne Singer", "Xaver Composer"]


def test_connections_a_person_reaches_their_birthplace(place_graph: TestClient) -> None:
    xaver = _entity_id(place_graph, "Xaver Composer")
    data = _connections(place_graph, xaver, "?relation=born_in")
    assert [(i["label"], i["direction"], i["kind"]) for i in data["items"]] == [("Vienna", "out", "place")]


def test_health_endpoint_and_lifespan_cleanup() -> None:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    factory = init_db(engine)
    app = create_app("test-health", lambda: factory)
    with TestClient(app) as client:
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        assert app.state.session_factory is factory
    assert app.state.session_factory is None


def test_openapi_routes_have_tags_and_no_bronze_alias() -> None:
    import composer_api

    assert not hasattr(composer_api, "bronze_app")
    schema = composer_api.gold_app.openapi()
    for path, methods in schema["paths"].items():
        for method, operation in methods.items():
            tags = operation.get("tags")
            assert tags, f"{method.upper()} {path} is missing OpenAPI tags"
