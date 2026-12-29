"""Property-based (Hypothesis) over the API's own OpenAPI schema: any request it
allows is answered, never with a 500, and a list's pages add up to its total."""

import re
import string
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from composer_api import create_app, gold_app
from composer_gold import promote
from composer_models.db import init_db
from composer_models.testing import pg_database as pg_database
from composer_models.testing import requires_postgres
from composer_schema import SourceClaim
from composer_warehouse.concerts import derive_concerts
from composer_warehouse.testing import FakeSource, ingest_source, perf_mention, person
from fastapi.testclient import TestClient
from gold_database import postgres_gold, sqlite_gold  # pyright: ignore[reportImplicitRelativeImport]
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy.orm import Session

SCHEMA: dict[str, Any] = gold_app.openapi()
OPERATIONS = {path: item["get"] for path, item in SCHEMA["paths"].items()}
LISTS = sorted(
    path
    for path, get in OPERATIONS.items()
    if "{" not in path and {"page", "limit"} <= {p["name"] for p in get.get("parameters", [])}
)

NOBODY = "00000000-0000-0000-0000-000000000000"

#: The text people and scripts really send, and what breaks a LIKE or a driver.
TEXT = st.one_of(
    st.text(max_size=8), st.sampled_from(["Bach", "%", "_", "\\", "a\\", "'", "\x00", "é", "💥"])
)


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=requires_postgres)])
def client(request: pytest.FixtureRequest, tmp_path: Path, session: Session) -> Iterator[TestClient]:
    """The gold app over a few people, works and concerts, and an empty connections snapshot."""
    composer = SourceClaim("has_profession", "profession", "composer")
    raw = {"concert_id": 1, "date": "2024-05-01", "conductor": "Ann Lee"}
    records = [person(f"Bach, {letter}. Sebastian", composer) for letter in string.ascii_uppercase]
    mentions = [
        perf_mention(f"p{n}", f"Sonata No. {n}", f"Bach, {letter}. Sebastian", {**raw, "concert_id": n})
        for n, letter in enumerate(string.ascii_uppercase, start=1)
    ]
    ingest_source(session, FakeSource(records=(*records, *mentions), name="berlinphil"))
    derive_concerts(session)
    database = sqlite_gold(tmp_path) if request.param == "sqlite" else postgres_gold(request)
    promote(session, database.target())
    engine = database.engine()
    factory = init_db(engine)
    # raise_server_exceptions=False: a crash is the 500 a caller would get
    yield TestClient(create_app("fuzz", lambda: factory), raise_server_exceptions=False)
    engine.dispose()


def _values(schema: dict[str, Any], ids: list[str]) -> st.SearchStrategy[Any]:
    """Values of one parameter's schema, or ones just as easily typed by mistake."""
    if "anyOf" in schema:
        return st.one_of([_values(option, ids) for option in schema["anyOf"]])
    if "enum" in schema or "const" in schema:
        return st.sampled_from(schema.get("enum") or [schema["const"]])
    match schema.get("type"):
        case "integer":
            return st.integers(schema.get("minimum"), schema.get("maximum"))
        case "boolean":
            return st.booleans()
        case "null":
            return st.none()
        case _:
            return st.sampled_from(ids) if schema.get("format") == "uuid" else TEXT


@st.composite
def _requests(draw: st.DrawFn, ids: list[str]) -> tuple[str, str, dict[str, Any]]:
    """An operation of the schema, and a path and query for it."""
    operation = path = draw(st.sampled_from(sorted(OPERATIONS)))
    query: dict[str, Any] = {}
    for parameter in OPERATIONS[path].get("parameters", []):
        name, values = parameter["name"], _values(parameter["schema"], ids)
        if parameter["in"] == "path":
            path = path.replace(f"{{{name}}}", str(draw(values)))
        elif draw(st.booleans()) and (value := draw(values)) is not None:
            query[name] = value
    return operation, path, query


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(data=st.data())
def test_every_allowed_request_is_answered_as_documented(client: TestClient, data: st.DataObject) -> None:
    operation, path, query = data.draw(_requests(_ids(client)))
    response = client.get(path, params=query)
    assert str(response.status_code) in OPERATIONS[operation]["responses"], response.text


@pytest.mark.parametrize("operation", [path for path in sorted(OPERATIONS) if "{" in path])
def test_an_unknown_id_is_a_documented_404(client: TestClient, operation: str) -> None:
    response = client.get(re.sub(r"\{\w+\}", NOBODY, operation))
    assert response.status_code == 404
    assert set(response.json()) == {"detail"}
    assert "404" in OPERATIONS[operation]["responses"]


@pytest.mark.parametrize("query", [{"q": "\x00"}, {"page": 10**18}, {"source": "a\x00b"}])
def test_a_value_the_database_cannot_hold_is_a_422(client: TestClient, query: dict[str, Any]) -> None:
    for path in ("/v1/works", "/v1/composers", "/v1/concerts"):
        response = client.get(path, params=query)
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"] == ["query", *query]


def _ids(client: TestClient) -> list[str]:
    """Ids of every kind of page, and one of nothing."""
    found = [NOBODY]
    for path in ("/v1/entities", "/v1/works", "/v1/concerts"):
        found += [item["id"] for item in client.get(path, params={"limit": 3}).json()["items"]]
    return found


@pytest.mark.parametrize("path", LISTS)
def test_a_lists_pages_add_up_to_its_total(client: TestClient, path: str) -> None:
    total = client.get(path).json()["total"]
    seen: list[str] = []
    for page in range(1, total // 7 + 2):
        seen += [
            str(item["id"]) for item in client.get(path, params={"page": page, "limit": 7}).json()["items"]
        ]
    assert len(seen) == len(set(seen)) == total
