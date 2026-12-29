"""Retraction: a re-sighted record's superseded claims leave silver (#531)."""

import tempfile
from pathlib import Path

import pytest
from composer_models import Claim, Entity, EntityRecord, RejectedClaim
from composer_models.db import get_engine, init_db
from composer_schema import EntityDocument, SourceClaim
from composer_warehouse.ingestion import core
from composer_warehouse.testing import FakeSource, ingest_source, person
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import select
from sqlalchemy.orm import Session

BACH = "Bach, Johann Sebastian"
COMPOSER = SourceClaim("has_profession", "profession", "composer")
ORGANIST = SourceClaim("has_profession", "profession", "organist")
VIOLINIST = SourceClaim("has_profession", "profession", "violinist")

type Fact = tuple[str, str | None, str | None]


def _load(session: Session, *records: EntityDocument, source: str = "fake") -> None:
    assert ingest_source(session, FakeSource(records=records, name=source)).status == "completed"
    session.expire_all()


def _facts(session: Session, model: type[Claim | RejectedClaim] = Claim) -> dict[str, set[Fact]]:
    """The stored claims by the external id of the record they are filed under,
    without the ``mentioned_in`` provenance."""
    facts: dict[str, set[Fact]] = {}
    for claim in session.scalars(select(model).where(model.predicate != "mentioned_in")):
        assert claim.record is not None
        obj = session.get(Entity, claim.object_id) if claim.object_id else None
        facts.setdefault(claim.record.external_id, set()).add(
            (claim.predicate, obj.dedup_key if obj else None, claim.value)
        )
    return facts


def test_a_restated_value_and_a_rekeyed_object_replace_the_old_claims(session: Session) -> None:
    _load(
        session,
        person(
            BACH,
            SourceClaim("statement_count", value="10"),
            SourceClaim("born_in", "place", "British Raj"),
            COMPOSER,
            external_id="p",
        ),
    )
    _load(
        session,
        person(
            BACH,
            SourceClaim("statement_count", value="11"),
            SourceClaim("born_in", "place", "British Raj", object_wikidata_id="Q129286"),
            COMPOSER,
            external_id="p",
        ),
    )
    assert _facts(session) == {
        "p": {
            ("statement_count", None, "11"),
            ("born_in", "british raj|Q129286", None),
            ("has_profession", "composer", None),
        }
    }
    assert len(session.scalars(select(Claim).where(Claim.predicate == "mentioned_in")).all()) == 1


def test_a_retracted_claim_is_an_edit_and_can_come_back(session: Session) -> None:
    _load(session, person(BACH, COMPOSER, ORGANIST, external_id="p"))
    entity = session.scalars(select(Entity).where(Entity.kind == "person")).one()
    edited = entity.last_edited_at
    _load(session, person(BACH, COMPOSER, external_id="p"))
    assert _facts(session) == {"p": {("has_profession", "composer", None)}}
    assert entity.last_edited_at > edited
    _load(session, person(BACH, COMPOSER, ORGANIST, external_id="p"))
    assert len(_facts(session)["p"]) == 2


def test_another_sources_claims_and_unseen_records_are_left_alone(session: Session) -> None:
    _load(session, person(BACH, ORGANIST, external_id="p"), source="other")
    _load(
        session,
        person(BACH, ORGANIST, external_id="p"),
        person("Haydn, Joseph", COMPOSER, external_id="h"),
    )
    _load(session, person(BACH, external_id="p"))

    left = session.execute(
        select(EntityRecord.external_id, Claim.source_id)
        .join(Claim, Claim.record_id == EntityRecord.id)
        .where(Claim.predicate == "has_profession")
        .order_by(EntityRecord.external_id)
    ).all()
    assert [external_id for external_id, _ in left] == ["h", "p"]
    assert left[0].source_id != left[1].source_id


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_a_claim_another_record_of_the_entity_still_makes_moves_to_it(
    session: Session, order: tuple[str, str]
) -> None:
    """The claim is stored once, under ``a``; when only ``b`` still makes it, it
    is kept, whichever of the two is loaded first."""
    _load(session, person(BACH, ORGANIST, external_id="a"), person(BACH, ORGANIST, external_id="b"))
    assert set(_facts(session)) == {"a"}

    now = {"a": person(BACH, external_id="a"), "b": person(BACH, ORGANIST, external_id="b")}
    _load(session, *(now[external_id] for external_id in order))
    assert _facts(session) == {"b": {("has_profession", "organist", None)}}


def test_a_run_that_saw_only_some_of_an_entitys_records_keeps_the_claim(session: Session) -> None:
    _load(session, person(BACH, ORGANIST, external_id="a"), person(BACH, ORGANIST, external_id="b"))
    _load(session, person(BACH, external_id="a"))
    assert _facts(session) == {"a": {("has_profession", "organist", None)}}
    # Once both are seen and neither makes it, it goes.
    _load(session, person(BACH, external_id="a"), person(BACH, external_id="b"))
    assert _facts(session) == {}


def test_a_corrected_date_moves_between_claims_and_refusals(session: Session) -> None:
    wrong = SourceClaim("born_on", value="9999")
    right = SourceClaim("born_on", value="1685")
    _load(session, person(BACH, wrong, external_id="p"))
    _load(session, person(BACH, right, external_id="p"))
    assert _facts(session, RejectedClaim) == {}
    assert _facts(session) == {"p": {("born_on", None, "1685")}}
    _load(session, person(BACH, wrong, external_id="p"))
    assert _facts(session) == {}
    assert set(_facts(session, RejectedClaim)) == {"p"}


def test_versions_replayed_in_one_run_leave_the_last(session: Session) -> None:
    """A rebuild replays every run of a source as one."""
    _load(
        session,
        person(BACH, COMPOSER, ORGANIST, external_id="p"),
        person(BACH, COMPOSER, VIOLINIST, external_id="p"),
    )
    assert _facts(session) == {
        "p": {("has_profession", "composer", None), ("has_profession", "violinist", None)}
    }


_records = st.fixed_dictionaries(
    {
        external_id: st.lists(st.sampled_from([COMPOSER, ORGANIST, VIOLINIST]), unique=True)
        for external_id in ("a", "b", "c")
    }
)


@given(before=_records, after=_records, batch=st.integers(1, 4))
@settings(deadline=None, max_examples=40)
def test_a_second_load_leaves_what_loading_it_alone_would(
    before: dict[str, list[SourceClaim]], after: dict[str, list[SourceClaim]], batch: int
) -> None:
    """``a`` and ``b`` are two records of one person, ``c`` is another's."""
    names = {"a": BACH, "b": BACH, "c": "Haydn, Joseph"}

    def claims(*versions: dict[str, list[SourceClaim]]) -> set[tuple[str, str]]:
        with (
            tempfile.TemporaryDirectory() as directory,
            pytest.MonkeyPatch.context() as patch,
        ):
            patch.setattr(core, "COMMIT_BATCH", batch)
            engine = get_engine(f"sqlite:///{Path(directory) / 'silver.db'}")
            with init_db(engine)() as session:
                for version in versions:
                    _load(session, *(person(names[x], *said, external_id=x) for x, said in version.items()))
                stored = {
                    (claim.subject.dedup_key, claim.object.dedup_key)
                    for claim in session.scalars(select(Claim).where(Claim.predicate == "has_profession"))
                    if claim.object is not None
                }
            engine.dispose()
            return stored

    assert claims(before, after) == claims(after)
