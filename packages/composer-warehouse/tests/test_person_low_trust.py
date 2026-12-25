"""How the person model reads a low-trust source (``LOW_TRUST_SOURCES`` in
:mod:`composer_warehouse.persons.corpus`): its years fill a gap but never
outvote, contradict or corroborate another source's."""

import pytest
from composer_schema import EntityDocument, SourceClaim
from composer_warehouse.persons.corpus import LOW_TRUST_SOURCES, PersonRecord, load_records
from composer_warehouse.persons.research.evaluation import MATCH, label_pair
from composer_warehouse.testing import FakeSource, ingest_source, person
from sqlalchemy.orm import Session

LOW = next(iter(LOW_TRUST_SOURCES))


def _dated(name: str, born: str, died: str | None = None) -> EntityDocument:
    claims = [SourceClaim("born_on", value=born)]
    if died:
        claims.append(SourceClaim("died_on", value=died))
    return person(name, *claims)


def _ingest(session: Session, source: str, *records: EntityDocument) -> None:
    ingest_source(session, FakeSource(records=records, name=source))


def _records(session: Session) -> dict[str, PersonRecord]:
    return {record.label: record for record in load_records(session)}


def test_harant_is_low_trust() -> None:
    assert "harant" in LOW_TRUST_SOURCES


def test_a_low_trust_year_is_dropped_beside_another_sources(session: Session) -> None:
    """Read beside Wikidata's 1857, the low-trust 1856 would tie the vote and
    win it, as the earlier year breaks ties. It is not read at all, so it
    neither wins nor conflicts."""
    _ingest(session, "wikidata", _dated("Edward Elgar", "1857-06-02"))
    _ingest(session, LOW, _dated("Edward Elgar", "1856"))
    elgar = _records(session)["Edward Elgar"]
    assert elgar.birth_year == 1857
    assert elgar.birth_years == frozenset({1857})
    assert len(elgar.birth_sources) == 1
    assert len(elgar.sources) == 1


def test_a_low_trust_year_fills_a_gap_but_backs_nothing(session: Session) -> None:
    _ingest(session, LOW, _dated("Ethel Smyth", "1858", "1944"))
    smyth = _records(session)["Ethel Smyth"]
    assert (smyth.birth_year, smyth.death_year) == (1858, 1944)
    assert smyth.birth_sources == smyth.death_sources == frozenset()
    assert smyth.sources == frozenset()


@pytest.mark.parametrize(("second", "corroborated"), [("imslp", True), (LOW, False)])
def test_only_two_trusted_sources_corroborate_dates(
    session: Session, second: str, corroborated: bool
) -> None:
    """Wikidata and IMSLP agreeing on Holst's dates label the pair a match;
    Wikidata and the low-trust source agreeing are still one source."""
    _ingest(session, "wikidata", _dated("G. Holst", "1874", "1934"))
    _ingest(session, second, _dated("Gustav Holst", "1874", "1934"))
    records = _records(session)
    label = label_pair(records["G. Holst"], records["Gustav Holst"])
    assert (label == (MATCH, "dates_corroborated")) is corroborated
