"""The gold quality check: what each defect counts, and when one counts as worse."""

from pathlib import Path

from composer_build import build_target
from composer_gold import GoldQuality, PromoteConfig, compare, promote
from composer_models import Entity, Work
from composer_models.normalize import entity_uuid
from composer_schema import SourceClaim
from composer_warehouse.concerts import derive_concerts
from composer_warehouse.testing import FakeSource, ingest_source, mention, perf_mention, person
from sqlalchemy import select
from sqlalchemy.orm import Session


def test_promote_counts_what_is_wrong_in_the_gold_it_built(session: Session, tmp_path: Path) -> None:
    def concert(key: str, *conductors: str) -> dict[str, object]:
        return {"_source": "llm", "concert_key": key, "date": "1910-01-02", "conductors": list(conductors)}

    ingest_source(
        session,
        FakeSource(
            (
                person("Mahler, Gustav", SourceClaim("born_on", value="1860"), external_id="p1"),
                person("Bernstein, Leonard", external_id="p2"),
                mention("Symphony No. 5, Op. 67", "Beethoven, Ludwig van", "m0"),
                perf_mention(
                    "m1", "Symphony No. 5, Op. 67", "Beethoven, Ludwig van", concert("c1", "Mahler, Gustav")
                ),
                perf_mention(
                    "m2",
                    "Symphony No. 5, Op. 67",
                    "Beethoven, Ludwig van",
                    concert("c2", "Bernstein, Leonard", "Never Heard Of"),
                ),
            )
        ),
    )
    beethoven = session.scalars(select(Entity).where(Entity.dedup_key == "ludwig van beethoven")).one()
    # a second Mahler, the one with a QID, and a second copy of the symphony
    session.add(
        Entity(
            id=entity_uuid("person", "gustav mahler|Q7304"),
            kind="person",
            dedup_key="gustav mahler|Q7304",
            label="Gustav Mahler",
        )
    )
    work = session.scalars(select(Work)).one()
    session.add(Work(composer_entity_id=beethoven.id, canonical_title="copy", title_key=work.title_key))
    session.commit()
    derive_concerts(session)

    # rule 1 off: the second Mahler has no credit of its own
    stats = promote(
        session,
        build_target(f"sqlite:///{tmp_path / 'gold.db'}", "gold"),
        PromoteConfig(drop_unevidenced_persons=False),
    )

    assert stats.person_pages == 4
    assert stats.person_pages_sharing_a_name == 2
    assert stats.person_pages_without_birth_date == 3
    assert stats.work_pages == 2
    assert stats.work_pages_sharing_a_title == 2
    assert stats.performances == 2
    assert stats.performances_without_work == 0
    assert stats.credits == 3
    assert stats.credits_without_page == 1
    assert stats.credits_without_wikidata == 2
    assert stats.credits_without_birth_date == 1


def _worse(now: GoldQuality, before: GoldQuality | None) -> list[str]:
    return [check.description for check in compare(now, before) if check.worse]


def test_only_a_grown_share_is_worse() -> None:
    before = GoldQuality(performances=1000, performances_without_work=100, credits=1000)

    twice_as_much = GoldQuality(performances=2000, performances_without_work=200, credits=2000)
    assert _worse(twice_as_much, before) == []
    within_tolerance = GoldQuality(performances=1000, performances_without_work=101, credits=1000)
    assert _worse(within_tolerance, before) == []
    more_gaps = GoldQuality(performances=1000, performances_without_work=102, credits=1000)
    assert _worse(more_gaps, before) == ["performances linked to no work"]
    first_gap = GoldQuality(performances=1000, credits=1000, credits_without_page=1)
    assert _worse(first_gap, before) == ["credits linked to no person"]


def test_nothing_is_worse_without_an_earlier_gold() -> None:
    now = GoldQuality(performances=10, performances_without_work=10)
    assert _worse(now, None) == []
    assert _worse(now, GoldQuality()) == []
