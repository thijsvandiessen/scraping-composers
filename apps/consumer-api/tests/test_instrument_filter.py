"""The people lists' ``instrument`` filter: credits matched in any spelling, by family."""

from collections.abc import Iterator

import pytest
from composer_api import create_app
from composer_models.db import init_db
from composer_schema import EntityDocument, SourceClaim
from composer_warehouse.testing import FakeSource, ingest_source, person
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool


@pytest.fixture
def client() -> Iterator[TestClient]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    factory = init_db(engine)
    soloist = SourceClaim("has_profession", "profession", "soloist")

    def credited(name: str, *credits: str) -> EntityDocument:
        return person(name, soloist, *(SourceClaim("performs_as", value=c) for c in credits))

    records = (
        credited("Oboist, Modern", "Hobo"),
        credited("Doubler, English", "Cor anglais"),
        credited("Amore, Oboe", "oboe d'amore"),
        credited("Baroque, Oboist", "Baroque oboe"),
        credited("Pianist, Plain", "Piano", "piano"),
        credited("Flautist, Two", "flute/piccolo"),
        credited("Dancer, Only", "Dancer"),
    )
    with factory() as session:
        ingest_source(session, FakeSource(records=records))
    yield TestClient(create_app("test-instruments", lambda: factory))


def _labels(client: TestClient, instrument: str) -> set[str]:
    r = client.get("/v1/soloists", params={"instrument": instrument, "limit": 100})
    assert r.status_code == 200
    data = r.json()
    assert data["total"] == len(data["items"])
    return {item["label"] for item in data["items"]}


def test_a_family_matches_the_instruments_that_double_on_it(client: TestClient) -> None:
    """Asking for the oboe finds every oboist, English horn and oboe d'amore
    players included; the baroque oboe is a tradition of its own and stays out."""
    assert _labels(client, "oboe") == {"Oboist, Modern", "Doubler, English", "Amore, Oboe"}


def test_any_spelling_of_the_instrument_matches(client: TestClient) -> None:
    assert _labels(client, "Hobo") == _labels(client, "oboe")
    assert _labels(client, "Klavier") == {"Pianist, Plain"}


def test_a_doubling_instrument_matches_only_itself(client: TestClient) -> None:
    assert _labels(client, "english horn") == {"Doubler, English"}
    assert _labels(client, "piccolo") == {"Flautist, Two"}
    assert _labels(client, "flute") == {"Flautist, Two"}


def test_a_period_instrument_matches_only_itself(client: TestClient) -> None:
    assert _labels(client, "baroque oboe") == {"Baroque, Oboist"}


def test_what_is_no_instrument_matches_nobody(client: TestClient) -> None:
    assert _labels(client, "dancer") == set()
    assert _labels(client, "kazoo") == set()


def test_without_the_filter_everyone_is_listed(client: TestClient) -> None:
    assert client.get("/v1/soloists").json()["total"] == 7
