"""A catalogue source lists each work once, so two of its records never
resolve to one work by title alone (#184)."""

import uuid

from composer_models import RawWorkMention, Work
from composer_warehouse.testing import FakeSource, ingest_source, mention
from composer_warehouse.works import CATALOGUE_SOURCES, Candidate, WorkCandidates, extract_features
from sqlalchemy import select
from sqlalchemy.orm import Session

COMPOSER = "Frescobaldi, Girolamo"


def _ingest(session: Session, source: str, *titles: str) -> None:
    ingest_source(
        session,
        FakeSource(
            tuple(mention(title, COMPOSER, external_id=f"{source}:{i}") for i, title in enumerate(titles)),
            name=source,
        ),
    )


def _mentions(session: Session) -> dict[str, RawWorkMention]:
    return {m.raw_title: m for m in session.scalars(select(RawWorkMention))}


def test_two_records_of_one_catalogue_are_two_works(session: Session) -> None:
    # 0.75 by title, with no detail that tells them apart: a review case anywhere else
    _ingest(session, "imslp_works", "Laudate Dominum omnes gentes", "Laudate Dominum de caelis")

    mentions = _mentions(session)
    second = mentions["Laudate Dominum de caelis"]
    assert second.match_status == "created"
    assert second.work_id is not None
    assert second.work_id != mentions["Laudate Dominum omnes gentes"].work_id


def test_it_overrides_a_title_auto_match_too(session: Session) -> None:
    # 0.98 by title, but a catalogue that prints both lists two works
    _ingest(session, "imslp_works", "Ricercar del quinto tono", "Ricercar del quinto tuono")
    assert len(session.scalars(select(Work)).all()) == 2


def test_a_concert_source_still_goes_to_review(session: Session) -> None:
    assert "nyphil" not in CATALOGUE_SOURCES
    _ingest(session, "nyphil", "Laudate Dominum omnes gentes", "Laudate Dominum de caelis")
    assert _mentions(session)["Laudate Dominum de caelis"].match_status == "needs_review"


def test_another_source_may_still_match_the_held_work(session: Session) -> None:
    _ingest(session, "imslp_works", "Ricercar del quinto tono")
    _ingest(session, "openopus", "Ricercar del quinto tono a 4")
    mentions = _mentions(session)
    assert mentions["Ricercar del quinto tono a 4"].match_status == "auto_matched"
    assert mentions["Ricercar del quinto tono a 4"].work_id == mentions["Ricercar del quinto tono"].work_id


def test_the_mention_finds_the_free_work_instead() -> None:
    held, free = uuid.uuid4(), uuid.uuid4()
    candidates = WorkCandidates()
    candidates.of(None).extend(
        [
            Candidate(held, extract_features("Ricercar del quinto tono")),
            Candidate(free, extract_features("Ricercar del quinto tono a 4 voci")),
        ]
    )
    candidates.add_listing(held, "imslp_works", "page-1")
    features = extract_features("Ricercar del quinto tono a 4")

    # the held work scores higher; only its own record or another source may take it
    assert candidates.resolve(features, None, "nyphil", "x").work_id == held
    assert candidates.resolve(features, None, "imslp_works", "page-1").work_id == held
    assert candidates.resolve(features, None, "imslp_works", "page-2").work_id == free


def test_a_shared_catalogue_number_still_matches(session: Session) -> None:
    _ingest(session, "imslp_works", "Toccata, BWV 565", "Toccata und Fuge d-moll, BWV 565")
    works = {m.work_id for m in _mentions(session).values()}
    assert len(works) == 1


def test_a_re_sighted_record_is_not_kept_from_its_own_work(session: Session) -> None:
    _ingest(session, "imslp_works", "Ricercar del quinto tono")
    _ingest(session, "imslp_works", "Ricercar del quinto  tono")  # same record, respelt
    (only,) = _mentions(session).values()
    assert only.match_status == "auto_matched"
    assert len(session.scalars(select(Work)).all()) == 1
