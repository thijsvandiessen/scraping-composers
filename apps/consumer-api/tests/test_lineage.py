"""Teacher lineages (#491): the generations around a person, and the shortest
chain of lessons between two, in silver and in the promoted gold (SQLite, and
Postgres with ``COMPOSER_TEST_POSTGRES_URL`` set)."""

import string
from collections import deque
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from composer_api import create_app
from composer_api.crud import teaching_path
from composer_gold import promote
from composer_models import Claim, Entity
from composer_models.db import init_db
from composer_models.testing import pg_database as pg_database
from composer_models.testing import requires_postgres
from composer_schema import SourceClaim
from composer_warehouse.testing import FakeSource, ingest_source, perf_mention, person
from fastapi.testclient import TestClient
from gold_database import postgres_gold, sqlite_gold  # pyright: ignore[reportImplicitRelativeImport]
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

NOBODY = "00000000-0000-0000-0000-000000000000"


def _taught_by(name: str, **said: str) -> SourceClaim:
    return SourceClaim("student_of", "person", name, qualifiers=tuple(said.items()))


def _taught(name: str) -> SourceClaim:
    return SourceClaim("teacher_of", "person", name)


#: Teacher to pupil: Haydn -> Beethoven -> Czerny -> Liszt -> Bülow, with Salieri teaching both
#: Beethoven and Liszt, and Field and Glinka off on their own.
LESSONS = {
    "Beethoven, Ludwig van": [
        _taught_by("Haydn, Joseph", subject="composition", start="1792", end="1794"),
        _taught_by("Salieri, Antonio"),
    ],
    "Czerny, Carl": [_taught_by("Beethoven, Ludwig van", subject="piano"), _taught("Liszt, Franz")],
    "Liszt, Franz": [_taught_by("Salieri, Antonio"), _taught("Bülow, Hans von")],
    "Glinka, Mikhail": [_taught_by("Field, John")],
}
PEOPLE = sorted({*LESSONS, "Haydn, Joseph", "Salieri, Antonio", "Bülow, Hans von", "Field, John"})


def _seed(session: Session) -> None:
    records = [
        person(name, *LESSONS.get(name, []), external_id=name, url=f"https://a.example/{name[:3]}")
        for name in PEOPLE
    ]
    programmes = [
        perf_mention(
            f"{name}{n}", f"Sonata No. {n}", name, {"concert_id": f"{name}{n}", "date": "1990-01-01"}
        )
        for name in PEOPLE
        for n in range(3)
    ]
    ingest_source(session, FakeSource(records=(*records, *programmes), name="berlinphil"))
    # a second source states two of the lessons again, one of them from the pupil's end
    again = (
        person("Liszt, Franz", _taught_by("Czerny, Carl", subject="piano"), external_id="l"),
        person("Beethoven, Ludwig van", _taught_by("Salieri, Antonio"), external_id="b"),
    )
    ingest_source(session, FakeSource(records=again, name="lessons", base_url="https://b.example"))


def _silver() -> sessionmaker[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    return init_db(engine)


@pytest.fixture(params=["silver", "gold", pytest.param("gold-postgres", marks=requires_postgres)])
def client(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[TestClient]:
    silver = _silver()
    with silver() as session:
        _seed(session)
    if request.param == "silver":
        yield TestClient(create_app("test-silver", lambda: silver))
        return
    database = sqlite_gold(tmp_path) if request.param == "gold" else postgres_gold(request)
    with silver() as session:
        promote(session, database.target())
    engine = database.engine()
    gold = init_db(engine)
    yield TestClient(create_app("test-gold", lambda: gold))
    engine.dispose()  # before pg_database drops the schema under it


def _id(client: TestClient, label: str) -> str:
    items = client.get("/v1/entities", params={"q": label, "kind": "person"}).json()["items"]
    return next(item["id"] for item in items if item["label"] == label)


def _lineage(client: TestClient, label: str, **query: int) -> dict[str, Any]:
    return client.get(f"/v1/people/{_id(client, label)}/lineage", params=query).json()


def _generations(lineage: dict[str, Any]) -> list[tuple[str, int]]:
    return [(p["label"], p["generation"]) for p in lineage["people"]]


def _lessons(answer: dict[str, Any]) -> set[tuple[str, str]]:
    names = {p["id"]: p["label"] for p in answer["people"]}
    return {(names[link["teacher_id"]], names[link["pupil_id"]]) for link in answer["links"]}


def test_teachers_go_up_and_pupils_down(client: TestClient) -> None:
    lineage = _lineage(client, "Carl Czerny", up=2, down=2)
    assert _generations(lineage) == [
        ("Carl Czerny", 0),
        ("Ludwig van Beethoven", -1),
        ("Antonio Salieri", -2),  # two sources, so before the one that has only one
        ("Joseph Haydn", -2),
        ("Franz Liszt", 1),
        ("Hans von Bülow", 2),
    ]
    assert _lessons(lineage) == {
        ("Ludwig van Beethoven", "Carl Czerny"),
        ("Antonio Salieri", "Ludwig van Beethoven"),
        ("Joseph Haydn", "Ludwig van Beethoven"),
        ("Carl Czerny", "Franz Liszt"),
        ("Franz Liszt", "Hans von Bülow"),
    }
    assert lineage["truncated"] is False


def test_up_and_down_and_limit_bound_the_walk(client: TestClient) -> None:
    assert _generations(_lineage(client, "Carl Czerny", up=1, down=0)) == [
        ("Carl Czerny", 0),
        ("Ludwig van Beethoven", -1),
    ]
    capped = _lineage(client, "Carl Czerny", up=2, down=1, limit=1)
    assert _generations(capped) == [("Carl Czerny", 0), ("Ludwig van Beethoven", -1), ("Franz Liszt", 1)]
    assert capped["truncated"] is True


def test_a_lesson_stated_from_both_ends_is_one_link_with_both_sources(client: TestClient) -> None:
    lineage = _lineage(client, "Franz Liszt", up=1, down=0)
    czerny = _id(client, "Carl Czerny")
    (link,) = (link for link in lineage["links"] if link["teacher_id"] == czerny)
    assert [(s["source"], s["subject"]) for s in link["statements"]] == [
        ("berlinphil", None),
        ("lessons", "piano"),
    ]


def test_a_statement_carries_what_the_source_says(client: TestClient) -> None:
    lineage = _lineage(client, "Joseph Haydn", up=0, down=1)
    (statement,) = lineage["links"][0]["statements"]
    assert statement == {
        "source": "berlinphil",
        "source_url": "https://a.example/Bee",
        "subject": "composition",
        "start": "1792",
        "end": "1794",
        "kind": None,
    }


def _path(client: TestClient, start: str, goal: str, **query: int) -> dict[str, Any]:
    ends = {"from": _id(client, start), "to": _id(client, goal)}
    return client.get("/v1/lineage/path", params={**ends, **query}).json()


def test_the_path_takes_the_fewest_lessons_either_way(client: TestClient) -> None:
    path = _path(client, "Joseph Haydn", "Hans von Bülow")
    assert [p["label"] for p in path["people"]] == [
        "Joseph Haydn",
        "Ludwig van Beethoven",
        "Antonio Salieri",  # up to a shared teacher; through Czerny is as long, and later by name
        "Franz Liszt",
        "Hans von Bülow",
    ]
    assert ("Antonio Salieri", "Franz Liszt") in _lessons(path)
    assert len(path["links"]) == 4


def test_no_path_is_an_empty_answer(client: TestClient) -> None:
    nothing = {"people": [], "links": []}
    assert _path(client, "Joseph Haydn", "John Field") == nothing
    assert _path(client, "Joseph Haydn", "Hans von Bülow", max_depth=3) == nothing
    itself = _path(client, "Joseph Haydn", "Joseph Haydn")
    assert ([p["label"] for p in itself["people"]], itself["links"]) == (["Joseph Haydn"], [])


def test_an_unknown_person_or_another_kind_is_a_404(client: TestClient) -> None:
    haydn = _id(client, "Joseph Haydn")
    assert client.get(f"/v1/people/{NOBODY}/lineage").status_code == 404
    assert client.get("/v1/lineage/path", params={"from": haydn, "to": NOBODY}).status_code == 404


def test_a_duplicate_spellings_lessons_count_for_the_person() -> None:
    """In silver, where the duplicate still has a row of its own."""
    silver = _silver()
    with silver() as session:
        _seed(session)
        pupil = person("Czerny, C.", _taught_by("Field, John"), external_id="dup")
        ingest_source(session, FakeSource(records=(pupil,), name="other"))
        duplicate = session.scalars(select(Entity).where(Entity.label == "C. Czerny")).one()
        duplicate.canonical_entity_id = session.scalars(
            select(Entity.id).where(Entity.label == "Carl Czerny")
        ).one()
        session.commit()
        duplicate_id = duplicate.id
    client = TestClient(create_app("test-silver", lambda: silver))
    assert ("John Field", -1) in _generations(_lineage(client, "Carl Czerny", up=1))
    asked_by_duplicate = client.get(f"/v1/people/{duplicate_id}/lineage").json()
    assert asked_by_duplicate["label"] == "Carl Czerny"


LETTERS = string.ascii_uppercase[:8]


def _distance(lessons: set[tuple[str, str]], start: str, goal: str) -> int | None:
    distances, queue = {start: 0}, deque([start])
    while queue:
        here = queue.popleft()
        for pair in lessons:
            if here in pair and (there := pair[pair[0] == here]) not in distances:
                distances[there] = distances[here] + 1
                queue.append(there)
    return distances.get(goal)


@settings(max_examples=60, deadline=None)
@given(lessons=st.sets(st.permutations(LETTERS).map(lambda order: (order[0], order[1])), max_size=14))
def test_a_path_is_always_a_shortest_one(lessons: set[tuple[str, str]]) -> None:
    """Over any graph, circles and lessons both ways included."""
    engine = create_engine("sqlite://", poolclass=StaticPool)
    with init_db(engine)() as session:
        names = [f"Person{letter}, Given{letter}" for letter in LETTERS]
        ingest_source(session, FakeSource(records=tuple(person(name) for name in names)))
        ids = {e.label[-1]: e.id for e in session.scalars(select(Entity).where(Entity.kind == "person"))}
        source_id = 1
        session.add_all(
            Claim(subject_id=ids[pupil], predicate="student_of", object_id=ids[teacher], source_id=source_id)
            for teacher, pupil in lessons
        )
        session.flush()
        for goal in LETTERS[1:]:
            path = teaching_path(session, ids["A"], ids[goal], max_depth=len(LETTERS))
            distance = _distance(lessons, "A", goal)
            assert len(path.people) == (0 if distance is None else distance + 1)
    engine.dispose()
