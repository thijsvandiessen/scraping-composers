"""Tests for the silver → gold promote pipeline."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from composer_build import BuildTarget, Phases, build_target
from composer_gold import (
    DEFAULT_RULE1_CONFIG_PATH,
    PersonRule1Config,
    PromoteConfig,
    Rule1Config,
    promote,
)
from composer_models import (
    Claim,
    ComposerProgramme,
    Concert,
    ConcertParticipant,
    Entity,
    EntityRecord,
    RawWorkMention,
    Recording,
    Work,
    WorkEntity,
    WorkIdentifier,
    WorkLink,
)
from composer_models.db import init_db
from composer_models.normalize import entity_uuid
from composer_schema import EntityDocument, SourceClaim, WorkMentionDocument
from composer_warehouse.concerts import derive_concerts
from composer_warehouse.derived import refresh_derived
from composer_warehouse.ensembles import anchor_ensembles
from composer_warehouse.recordings import derive_recordings
from composer_warehouse.testing import (
    FakeSource,
    ensemble,
    genre,
    ingest_source,
    mention,
    perf_mention,
    person,
)
from composer_warehouse.works.links import link_works
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session, aliased


def _seed_silver(session: Session) -> None:
    """Silver with every promote-relevant case:

    - Beethoven: mentioned as a composer of two work mentions (kept, rule 1a)
    - Mahler, Gustav: conducted a concert the archive reports (kept, rule 1b)
      with claims referencing Vienna (place kept via rule 3)
    - Nobody, Obscure: listed by a source but on no concert or recording
      (dropped, rule 1), referencing Atlantis (place pruned, rule 3)
    - "Beethoven" duplicate linked to "Beethoven, Ludwig van" (collapsed, rule 2)
    """
    archive = FakeSource(
        records=(
            mention("Symphony No. 5, Op. 67", "Beethoven, Ludwig van", "m1"),
            mention("Sinfonie Nr. 5, op. 67", "Beethoven, Ludwig van", "m2"),
            perf_mention(
                "m3",
                "Symphony No. 5, Op. 67",
                "Beethoven, Ludwig van",
                {
                    "_source": "llm",
                    "concert_key": "https://archive.example/concert/1",
                    "date": "1910-01-02",
                    "venue": "Musikverein",
                    "conductors": ["Mahler, Gustav"],
                },
            ),
            person("Mahler, Gustav", SourceClaim("born_in", "place", "Vienna"), external_id="a:mahler"),
        ),
        name="archive",
        base_url="https://archive.example",
    )
    encyclopedia = FakeSource(
        records=(
            person("Nobody, Obscure", SourceClaim("born_in", "place", "Atlantis"), external_id="e:nobody"),
            person("Beethoven", SourceClaim("has_profession", "profession", "composer"), external_id="e:b"),
        ),
        name="encyclopedia",
        base_url="https://encyclopedia.example",
    )
    ingest_source(session, archive)
    ingest_source(session, encyclopedia)

    # link the short-name duplicate to the canonical entity (what dedupe-persons does)
    canonical = session.scalars(select(Entity).where(Entity.label == "Ludwig van Beethoven")).one()
    duplicate = session.scalars(select(Entity).where(Entity.label == "Beethoven")).one()
    duplicate.canonical_entity_id = canonical.id
    session.commit()
    derive_concerts(session)  # rule 1's evidence lives in the derived concert tables


def _gold(gold_path: Path) -> BuildTarget:
    return build_target(f"sqlite:///{gold_path}", "gold")


def _gold_session(gold_path: Path) -> Session:
    return init_db(create_engine(f"sqlite:///{gold_path}"))()


def test_promote_applies_all_three_rules(session: Session, tmp_path: Path) -> None:
    _seed_silver(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        # rule 1: kept via mention (Beethoven) and via a concert credit (Mahler)
        assert "Ludwig van Beethoven" in labels
        assert "Gustav Mahler" in labels
        assert "Obscure Nobody" not in labels  # listed nowhere but an index: dropped
        # rule 2: the duplicate row is gone, nothing carries a canonical link
        assert "Beethoven" not in labels
        assert gold.scalar(select(Entity.id).where(Entity.canonical_entity_id.is_not(None))) is None
        # rule 3: place referenced by a kept person survives, the orphan doesn't
        assert "Vienna" in labels
        assert "Atlantis" not in labels
        # the dropped person's profession claim object is pruned unless referenced
        # by a kept claim — the duplicate's claim was re-pointed, so it survives
        assert "composer" in labels

    assert stats.persons_kept == 2
    assert stats.duplicates_collapsed == 1
    assert stats.persons_dropped == 1  # Nobody, Obscure
    assert stats.entities_pruned >= 1  # Atlantis


def test_zero_appearance_thresholds_keep_unevidenced_persons(session: Session, tmp_path: Path) -> None:
    """Thresholds of 0 mean "no evidence required" — even for a person with
    truly zero concerts and recordings, who is absent from appearance_counts
    entirely (as opposed to present with a count of 0)."""
    _seed_silver(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(
        session,
        _gold(gold_path),
        PromoteConfig(
            rule1=Rule1Config(
                persons=PersonRule1Config(min_concert_appearances=0, min_recording_appearances=0)
            )
        ),
    )

    with _gold_session(gold_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        assert "Obscure Nobody" in labels
    assert stats.persons_kept == 3  # Beethoven root, Mahler, Nobody


def test_promote_repoints_claims_and_mentions_to_canonical(session: Session, tmp_path: Path) -> None:
    _seed_silver(session)
    gold_path = tmp_path / "gold.db"
    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        beethoven = gold.scalars(select(Entity).where(Entity.label == "Ludwig van Beethoven")).one()
        # the duplicate's has_profession claim now hangs off the canonical entity
        profession = gold.scalars(
            select(Claim).where(Claim.subject_id == beethoven.id, Claim.predicate == "has_profession")
        ).one()
        assert profession.object is not None and profession.object.label == "composer"
        # works and mentions still resolve to the canonical composer
        work = gold.scalars(select(Work)).one()
        assert work.composer_entity_id == beethoven.id
        assert set(gold.scalars(select(RawWorkMention.composer_entity_id))) == {beethoven.id}
        assert gold.scalar(select(RawWorkMention.id).where(RawWorkMention.id == 1)) is not None


def test_promote_carries_a_persons_name_parts(session: Session, tmp_path: Path) -> None:
    """Ingest splits "Porter, Cole" into "Cole" and "Porter" and labels him
    "Cole Porter"; gold gets all of it under the id and key silver minted. A
    comma that means something else ("Easley Blackwood, Jr.") and a place's
    comma ("Peru, Indiana") stay as printed, unsplit."""
    archive = FakeSource(
        records=(
            mention("Night and Day", "Porter, Cole", "m1"),
            mention("Symphony No. 4", "Easley Blackwood, Jr.", "m2"),
            person("Porter, Cole", SourceClaim("born_in", "place", "Peru, Indiana"), external_id="a:porter"),
        ),
        name="archive",
    )
    ingest_source(session, archive)
    porter = session.scalars(select(Entity).where(Entity.label == "Cole Porter")).one()
    gold_path = tmp_path / "gold.db"
    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        promoted = gold.get(Entity, porter.id)
        assert promoted is not None
        assert (promoted.label, promoted.dedup_key) == ("Cole Porter", porter.dedup_key)
        assert (promoted.given_name, promoted.surname, promoted.sort_name, promoted.name_source) == (
            "Cole",
            "Porter",
            "Porter, Cole",
            "comma",
        )
        by_label = {e.label: e for e in gold.scalars(select(Entity))}
        assert by_label["Easley Blackwood, Jr."].surname is None
        assert (by_label["Peru, Indiana"].surname, by_label["Peru, Indiana"].sort_name) == (None, None)


def test_promote_keeps_the_language_a_source_stated(session: Session, tmp_path: Path) -> None:
    _seed_silver(session)
    session.execute(update(EntityRecord).values(language="de"))
    session.execute(update(RawWorkMention).values(language="mul"))
    session.commit()
    gold_path = tmp_path / "gold.db"
    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        assert set(gold.scalars(select(EntityRecord.language))) == {"de"}
        assert set(gold.scalars(select(RawWorkMention.language))) == {"mul"}


def _seed_concert_silver(session: Session) -> None:
    """Silver with performance payloads in each source's real shape."""
    concertgebouw = FakeSource(
        records=(
            perf_mention(
                "perf:0",
                "Symfonie nr. 5",
                "Beethoven, Ludwig van",
                {"date": "30-06-1929", "city": "Amsterdam", "conductor": "Beinum, Eduard van"},
            ),
            perf_mention(
                "perf:1",
                "Egmont Ouverture",
                "Beethoven, Ludwig van",
                {"date": "30-06-1929", "city": "Amsterdam", "conductor": "Beinum, Eduard van"},
            ),
            perf_mention(
                "perf:2",
                "Vioolconcert",
                "Beethoven, Ludwig van",
                {"date": "01-07-1929", "city": "Amsterdam", "conductor": "Mengelberg, Willem"},
            ),
            person("Beinum, Eduard van", external_id="cg:beinum"),
            person("Mengelberg, Willem", external_id="cg:mengelberg"),
        ),
        name="concertgebouw_archive",
        base_url="https://cg.example",
    )
    berlinphil = FakeSource(
        records=(
            perf_mention(
                "perf:10-1",
                "Paradise and the Peri",
                "Robert Schumann",
                {
                    "concert_id": "10",
                    "date": "2009-02-08",
                    "season": "2008/09",
                    "url": "https://www.digitalconcerthall.com/en/concert/10",
                    "conductors": ["Sir Simon Rattle"],  # natural order; entity is surname-first
                    "soloists": [{"name": "Sally Matthews", "discipline": "soprano"}],
                },
            ),
            person("Rattle, Sir Simon", external_id="bp:rattle"),
            person("Matthews, Sally", external_id="bp:matthews"),
        ),
        name="berlinphil",
        base_url="https://bp.example",
    )
    nyphil = FakeSource(
        records=(
            perf_mention(
                "perf:100:0:0",
                "Luisa Miller",
                "Verdi, Giuseppe",
                {
                    "programID": "100",
                    "date": "1993-06-26",
                    "season": "1992-93",
                    "eventType": "Parks",
                    "venue": "Great Lawn",
                    "location": "Manhattan, NY",
                    "conductors": ["Ghost, Unresolvable"],  # no matching person entity
                },
            ),
        ),
        name="nyphil",
        base_url="https://nyp.example",
    )
    for source in (concertgebouw, berlinphil, nyphil):
        ingest_source(session, source)


def test_promote_copies_silver_derived_concerts(session: Session, tmp_path: Path) -> None:
    _seed_concert_silver(session)
    derive_concerts(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        concerts = gold.scalars(select(Concert).order_by(Concert.date)).all()
        # cg: two dates -> two concerts; bp: one; nyphil: one
        assert len(concerts) == 4
        first = concerts[0]
        assert first.date == "1929-06-30"  # DD-MM-YYYY normalized to ISO
        assert first.venue == "Amsterdam"
        assert len(first.works) == 2  # both mentions of that evening grouped
        assert {p.name for p in first.participants} == {"Beinum, Eduard van"}

        beinum = gold.scalars(select(Entity).where(Entity.label == "Eduard van Beinum")).one()
        assert first.participants[0].entity_id == beinum.id

        # natural-order conductor name resolves to the surname-first entity
        rattle_concert = next(c for c in concerts if c.url is not None)
        rattle = gold.scalars(select(Entity).where(Entity.label == "Sir Simon Rattle")).one()
        by_role = {p.role: p for p in rattle_concert.participants}
        assert by_role["conductor"].entity_id == rattle.id
        assert rattle_concert.season == "2008/09"

        # soloists are participants too, with their discipline and entity link
        matthews = gold.scalars(select(Entity).where(Entity.label == "Sally Matthews")).one()
        assert by_role["soloist"].name == "Sally Matthews"
        assert by_role["soloist"].discipline == "soprano"
        assert by_role["soloist"].entity_id == matthews.id

        # unresolved conductor keeps the row, without an entity link
        nyp = next(c for c in concerts if c.venue == "Great Lawn, Manhattan, NY")
        assert nyp.participants[0].name == "Ghost, Unresolvable"
        assert nyp.participants[0].entity_id is None
        assert (nyp.season, nyp.event_type) == ("1992-93", "Parks")

    assert stats.concerts == 4
    assert stats.concert_participant_links == 4  # Beinum, Mengelberg, Rattle, Matthews
    assert stats.unresolved_participant_names == 1


def _recording_raw() -> dict[str, object]:
    return {
        "_source": "llm",
        "_kind": "recording",
        "record_key": "https://dg.example/album#486 1234",
        "url": "https://dg.example/album",
        "title": "Beethoven: Symphony No. 9",
        "release_date": "2024-03-15",
        "label": "Deutsche Grammophon",
        "catalogue_number": "486 1234",
        "format": "CD",
        "artists": [
            {"name": "Simon Rattle", "role": "conductor", "discipline": None},
            {"name": "Janine Jansen", "role": "soloist", "discipline": "violin"},
        ],
    }


def _seed_recording_silver(session: Session) -> None:
    raw = _recording_raw()
    dg = FakeSource(
        records=(
            perf_mention(f"{raw['record_key']}#w0", "Symphony No. 9", "Beethoven", raw),
            perf_mention(f"{raw['record_key']}#w1", "Coriolan Overture", "Beethoven", raw),
            person("Simon Rattle", external_id="dg:rattle"),
            person("Janine Jansen", external_id="dg:jansen"),
        ),
        name="deutschegrammophon",
        base_url="https://dg.example",
    )
    ingest_source(session, dg)


def test_promote_copies_silver_derived_recordings(session: Session, tmp_path: Path) -> None:
    _seed_recording_silver(session)
    derive_recordings(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        recording = gold.scalars(select(Recording)).one()
        assert recording.title == "Beethoven: Symphony No. 9"
        assert recording.catalogue_number == "486 1234"
        assert recording.label == "Deutsche Grammophon"
        assert len(recording.works) == 2  # both mentions grouped by record_key

        rattle = gold.scalars(select(Entity).where(Entity.label == "Simon Rattle")).one()
        by_role = {p.role: p for p in recording.participants}
        assert by_role["conductor"].entity_id == rattle.id  # participant re-pointed to canonical
        assert by_role["soloist"].discipline == "violin"

    assert stats.recordings == 1
    assert stats.recording_participant_links == 2  # Rattle, Jansen
    assert stats.unresolved_recording_participant_names == 0


def test_promote_over_underived_silver_yields_no_recordings(session: Session, tmp_path: Path) -> None:
    _seed_recording_silver(session)  # deliberately no derive_recordings
    stats = promote(session, _gold(tmp_path / "gold.db"))
    assert stats.recordings == 0


def test_promote_over_underived_silver_yields_no_concerts(session: Session, tmp_path: Path) -> None:
    _seed_concert_silver(session)  # deliberately no derive_concerts
    stats = promote(session, _gold(tmp_path / "gold.db"))
    assert stats.concerts == 0


def test_promote_repoints_concert_participants(session: Session, tmp_path: Path) -> None:
    """A participant resolved to a duplicate collapses to its canonical root in
    gold; one resolved to a dropped person keeps the name but loses the link.

    The threshold is raised to two appearances so the one-off conductor is the
    dropped person: Beinum conducts both Amsterdam evenings, the ghost one.
    """
    concertgebouw = FakeSource(
        records=(
            perf_mention(
                "perf:0",
                "Symfonie nr. 5",
                "Beethoven, Ludwig van",
                {"date": "30-06-1929", "city": "Amsterdam", "conductor": "Beinum, Eduard"},
            ),
            perf_mention(
                "perf:1",
                "Egmont Ouverture",
                "Beethoven, Ludwig van",
                {"date": "01-07-1929", "city": "Amsterdam", "conductor": "Beinum, Eduard"},
            ),
            person("Beinum, Eduard", external_id="cg:beinum-short"),
            person("Beinum, Eduard van", external_id="cg:beinum"),
        ),
        name="concertgebouw_archive",
        base_url="https://cg.example",
    )
    nyphil = FakeSource(
        records=(
            perf_mention(
                "perf:100:0:0",
                "Luisa Miller",
                "Verdi, Giuseppe",
                {"programID": "100", "date": "1993-06-26", "conductors": ["Ghost, Dropped"]},
            ),
            person("Ghost, Dropped", external_id="nyp:ghost"),
        ),
        name="nyphil",
        base_url="https://nyp.example",
    )
    for source in (concertgebouw, nyphil):
        ingest_source(session, source)

    # link the short-name duplicate to the fuller name (what dedupe-persons does)
    canonical = session.scalars(select(Entity).where(Entity.label == "Eduard van Beinum")).one()
    duplicate = session.scalars(select(Entity).where(Entity.label == "Eduard Beinum")).one()
    duplicate.canonical_entity_id = canonical.id
    session.commit()

    derive_concerts(session)
    # in silver the participant resolves to the duplicate spelling
    silver_conductor = session.scalars(
        select(ConcertParticipant).where(ConcertParticipant.name == "Beinum, Eduard")
    ).all()[0]
    assert silver_conductor.entity_id == duplicate.id

    stats = promote(
        session,
        _gold(tmp_path / "gold.db"),
        PromoteConfig(rule1=Rule1Config(persons=PersonRule1Config(min_concert_appearances=2))),
    )

    with _gold_session(tmp_path / "gold.db") as gold:
        conductors = gold.scalars(
            select(ConcertParticipant).where(ConcertParticipant.name == "Beinum, Eduard")
        ).all()
        assert {c.entity_id for c in conductors} == {canonical.id}  # re-pointed to the root
        ghost = gold.scalars(
            select(ConcertParticipant).where(ConcertParticipant.name == "Ghost, Dropped")
        ).one()
        assert ghost.entity_id is None  # dropped person: name kept, link nulled
    assert stats.unresolved_participant_names == 1


def _seed_sitelink_silver(session: Session) -> None:
    """Silver with a performed composer and an encyclopedia-only, but famous, one.

    - Beethoven: composer of a work mention (kept by rule 1, no sitelink needed)
    - Famous, Unperformed: only in the encyclopedia, no concerts/works, but with
      a Wikidata sitelink count of 200 (kept only when the threshold allows)
    """
    archive = FakeSource(
        records=(mention("Symphony No. 5, Op. 67", "Beethoven, Ludwig van", "m1"),),
        name="archive",
        base_url="https://archive.example",
    )
    encyclopedia = FakeSource(
        records=(
            person(
                "Famous, Unperformed",
                SourceClaim("sitelink_count", value="200"),
                external_id="e:famous",
            ),
        ),
        name="encyclopedia",
        base_url="https://encyclopedia.example",
    )
    ingest_source(session, archive)
    ingest_source(session, encyclopedia)


def test_sitelink_threshold_off_by_default(session: Session, tmp_path: Path) -> None:
    _seed_sitelink_silver(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(session, _gold(gold_path))  # no threshold: promotion unchanged

    with _gold_session(gold_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        assert "Ludwig van Beethoven" in labels  # kept by work evidence
        assert "Unperformed Famous" not in labels  # no evidence, threshold off
    assert stats.persons_promoted_by_sitelinks == 0


def test_sitelink_threshold_promotes_significant_person(session: Session, tmp_path: Path) -> None:
    _seed_sitelink_silver(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(
        session,
        _gold(gold_path),
        PromoteConfig(rule1=Rule1Config(persons=PersonRule1Config(min_sitelinks=100))),
    )  # 200 >= 100

    with _gold_session(gold_path) as gold:
        famous = gold.scalars(select(Entity).where(Entity.label == "Unperformed Famous")).one()
        # the sitelink_count claim rides along with the promoted person
        sitelink = gold.scalars(
            select(Claim).where(Claim.subject_id == famous.id, Claim.predicate == "sitelink_count")
        ).one()
        assert sitelink.value == "200"
    assert stats.persons_promoted_by_sitelinks == 1
    assert stats.persons_kept == 2  # Beethoven (evidence) + Famous (sitelinks)


@pytest.mark.parametrize("elsewhere", [False, True])
def test_a_famous_namesake_is_not_promoted_by_sitelinks(
    session: Session, tmp_path: Path, elsewhere: bool
) -> None:
    """Being found by the namesake lookup is no evidence; another source's record is."""
    _seed_sitelink_silver(session)
    qid = {"external_id": "Q1", "url": "https://www.wikidata.org/wiki/Q1"}
    star = person("Robin Star", SourceClaim("sitelink_count", value="200"), **qid)
    ingest_source(session, FakeSource(name="wikidata_performers", records=(star,)))
    if elsewhere:
        ingest_source(session, FakeSource(name="wikidata", records=(person("Robin Star", **qid),)))
    gold_path = tmp_path / "gold.db"
    promote(
        session,
        _gold(gold_path),
        PromoteConfig(rule1=Rule1Config(persons=PersonRule1Config(min_sitelinks=100))),
    )
    with _gold_session(gold_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
    assert "Unperformed Famous" in labels
    assert ("Robin Star" in labels) is elsewhere


def test_sitelink_threshold_below_count_drops_person(session: Session, tmp_path: Path) -> None:
    _seed_sitelink_silver(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(
        session,
        _gold(gold_path),
        PromoteConfig(rule1=Rule1Config(persons=PersonRule1Config(min_sitelinks=300))),
    )  # 200 < 300

    with _gold_session(gold_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        assert "Unperformed Famous" not in labels  # numeric compare, not mere presence
        assert "Ludwig van Beethoven" in labels  # evidence still wins independently
    assert stats.persons_promoted_by_sitelinks == 0


def test_rule1_off_keeps_unevidenced_persons(session: Session, tmp_path: Path) -> None:
    _seed_silver(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(session, _gold(gold_path), PromoteConfig(drop_unevidenced_persons=False))

    with _gold_session(gold_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        assert "Obscure Nobody" in labels  # no evidence required anymore
        # rule 3 now keeps Atlantis: its only referrer is kept
        assert "Atlantis" in labels
        # the other rules still apply
        assert "Beethoven" not in labels  # duplicate still collapsed
    assert stats.persons_dropped == 0
    assert stats.persons_kept == 3  # Beethoven root, Mahler, Nobody
    assert stats.duplicates_collapsed == 1
    assert stats.persons_promoted_by_sitelinks == 0


def test_rule2_off_judges_each_spelling_on_its_own(session: Session, tmp_path: Path) -> None:
    _seed_silver(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(session, _gold(gold_path), PromoteConfig(collapse_duplicates=False))

    with _gold_session(gold_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        assert "Ludwig van Beethoven" in labels  # evidence of its own
        # without collapsing, the encyclopedia-only spelling has no evidence
        assert "Beethoven" not in labels
    assert stats.duplicates_collapsed == 0
    assert stats.persons_dropped == 2  # Nobody, Obscure + the short spelling


def test_rules_1_and_2_off_keep_both_spellings(session: Session, tmp_path: Path) -> None:
    _seed_silver(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(
        session, _gold(gold_path), PromoteConfig(drop_unevidenced_persons=False, collapse_duplicates=False)
    )

    with _gold_session(gold_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        assert {"Beethoven", "Ludwig van Beethoven", "Obscure Nobody"} <= labels
        # gold never carries canonical links, even with collapsing off
        assert gold.scalar(select(Entity.id).where(Entity.canonical_entity_id.is_not(None))) is None
    assert stats.persons_dropped == 0
    assert stats.duplicates_collapsed == 0
    assert stats.persons_kept == 4


def test_rule3_off_keeps_unreferenced_entities(session: Session, tmp_path: Path) -> None:
    _seed_silver(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(session, _gold(gold_path), PromoteConfig(prune_unreferenced=False))

    with _gold_session(gold_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        assert "Atlantis" in labels  # kept although only a dropped person referred to it
        assert "Obscure Nobody" not in labels  # rule 1 still applies
        assert "Vienna" in labels  # referenced entities unaffected
    assert stats.entities_pruned == 0
    assert stats.persons_dropped == 1


def _seed_referrers_silver(session: Session) -> None:
    """Silver exercising rule 3's referrer threshold. All persons are kept
    (they conduct the archive's concert), and they reference three places:

    - Popularville: two distinct persons refer to it (2 referrers),
    - Lonelyton: a single person refers to it (1 referrer),
    - Twiceville: one person refers to it via two claims (still 1 referrer).
    """
    archive = FakeSource(
        records=(
            perf_mention(
                "m1",
                "Symphony No. 5, Op. 67",
                "Composer, Evidence",
                {
                    "_source": "llm",
                    "concert_key": "https://archive.example/concert/1",
                    "date": "1929-06-30",
                    "conductors": [
                        "Popular, One",
                        "Popular, Two",
                        "Lonely, Composer",
                        "Double, Claimer",
                    ],
                },
            ),
            person("Popular, One", SourceClaim("born_in", "place", "Popularville"), external_id="a:one"),
            person("Popular, Two", SourceClaim("born_in", "place", "Popularville"), external_id="a:two"),
            person("Lonely, Composer", SourceClaim("born_in", "place", "Lonelyton"), external_id="a:lonely"),
            person(
                "Double, Claimer",
                SourceClaim("born_in", "place", "Twiceville"),
                SourceClaim("died_in", "place", "Twiceville"),
                external_id="a:double",
            ),
        ),
        name="archive",
        base_url="https://archive.example",
    )
    ingest_source(session, archive)
    derive_concerts(session)


def test_rule3_keeps_claims_between_entities_already_kept(session: Session, tmp_path: Path) -> None:
    """Austria is kept through Mahler's citizen_of before the walk reaches
    Vienna; Vienna's in_country still has to come along, or the place
    hierarchy is lost."""
    _seed_silver(session)
    places = FakeSource(
        records=(
            person("Mahler, Gustav", SourceClaim("citizen_of", "place", "Austria"), external_id="p:mahler"),
            EntityDocument(
                id="p:vienna",
                url=None,
                source_name="places",
                ingested_at=datetime(2024, 1, 1, tzinfo=UTC),
                name="Vienna",
                kind="place",
                claims=(SourceClaim("in_country", "place", "Austria"),),
            ),
        ),
        name="places",
    )
    ingest_source(session, places)
    gold_path = tmp_path / "gold.db"
    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        vienna = gold.scalars(select(Entity).where(Entity.label == "Vienna")).one()
        austria = gold.scalars(select(Entity).where(Entity.label == "Austria")).one()
        assert gold.scalar(
            select(Claim.id).where(
                Claim.subject_id == vienna.id, Claim.predicate == "in_country", Claim.object_id == austria.id
            )
        )


def test_min_referrers_default_keeps_single_referrer(session: Session, tmp_path: Path) -> None:
    _seed_referrers_silver(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(session, _gold(gold_path))  # default min_referrers=1

    with _gold_session(gold_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        assert {"Popularville", "Lonelyton", "Twiceville"} <= labels  # one referrer suffices
    assert stats.entities_pruned == 0


def test_min_referrers_prunes_weakly_referenced(session: Session, tmp_path: Path) -> None:
    _seed_referrers_silver(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(session, _gold(gold_path), PromoteConfig(min_referrers=2))

    with _gold_session(gold_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        assert "Popularville" in labels  # two distinct persons refer to it
        assert "Lonelyton" not in labels  # only one referrer
        assert "Twiceville" not in labels  # two claims but a single referrer
        # pruning an entity also drops the claims that pointed at it
        entity_ids = set(gold.scalars(select(Entity.id)))
        objects = set(gold.scalars(select(Claim.object_id).where(Claim.object_id.is_not(None))))
        assert objects <= entity_ids  # no claim points at a pruned row
    assert stats.entities_pruned >= 2  # Lonelyton + Twiceville


def test_min_referrers_keeps_shared_referrer_with_its_claims(session: Session, tmp_path: Path) -> None:
    _seed_referrers_silver(session)
    gold_path = tmp_path / "gold.db"
    promote(session, _gold(gold_path), PromoteConfig(min_referrers=2))

    with _gold_session(gold_path) as gold:
        popularville = gold.scalars(select(Entity).where(Entity.label == "Popularville")).one()
        claims = gold.scalars(
            select(Claim).where(Claim.object_id == popularville.id, Claim.predicate == "born_in")
        ).all()
        assert len(claims) == 2  # both referrers' claims ride along


def test_rule1_drops_archive_listed_person_without_credits(session: Session, tmp_path: Path) -> None:
    """Appearing in a performance source's artist index is not evidence — only a
    credit on a concert or a recording is."""
    archive = FakeSource(
        records=(
            perf_mention(
                "perf:10-1",
                "Paradise and the Peri",
                "Robert Schumann",
                {
                    "concert_id": "10",
                    "date": "2009-02-08",
                    "conductors": ["Sir Simon Rattle"],
                },
            ),
            person("Rattle, Sir Simon", external_id="bp:rattle"),
            person("Repetiteur, Uncredited", external_id="bp:repetiteur"),  # index entry only
        ),
        name="berlinphil",
        base_url="https://bp.example",
    )
    ingest_source(session, archive)
    derive_concerts(session)

    stats = promote(session, _gold(tmp_path / "gold.db"))

    with _gold_session(tmp_path / "gold.db") as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        assert "Sir Simon Rattle" in labels  # conducted the concert
        assert "Uncredited Repetiteur" not in labels  # listed by the archive, credited nowhere
    assert stats.persons_kept_by_appearances == 1


def test_rule1_keeps_recording_participants(session: Session, tmp_path: Path) -> None:
    _seed_recording_silver(session)
    derive_recordings(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        assert {"Simon Rattle", "Janine Jansen"} <= labels  # credited on the album
    assert stats.persons_kept_by_appearances == 2


def test_min_concert_appearances_drops_one_off_participants(session: Session, tmp_path: Path) -> None:
    """A higher concert threshold keeps only the recurring musicians; composers
    are evidenced by their works, so the threshold never touches them."""
    _seed_concert_silver(session)
    derive_concerts(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(
        session,
        _gold(gold_path),
        PromoteConfig(rule1=Rule1Config(persons=PersonRule1Config(min_concert_appearances=2))),
    )

    with _gold_session(gold_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        # every performer here is credited on exactly one concert
        assert "Eduard van Beinum" not in labels
        assert "Willem Mengelberg" not in labels
        assert "Sally Matthews" not in labels
        assert {"Ludwig van Beethoven", "Giuseppe Verdi"} <= labels  # composers of the programme
    assert stats.persons_kept_by_appearances == 0


def test_min_recording_appearances_drops_one_off_participants(session: Session, tmp_path: Path) -> None:
    """The recording threshold is checked independently of the concert one."""
    _seed_recording_silver(session)
    derive_recordings(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(
        session,
        _gold(gold_path),
        PromoteConfig(rule1=Rule1Config(persons=PersonRule1Config(min_recording_appearances=2))),
    )

    with _gold_session(gold_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        # both artists are credited on exactly one recording (grouped by record_key)
        assert "Simon Rattle" not in labels
        assert "Janine Jansen" not in labels
        assert "Beethoven" in labels  # composer, exempt by default
    assert stats.persons_kept_by_appearances == 0


def test_composer_min_appearances_requires_a_matching_credit(session: Session, tmp_path: Path) -> None:
    """``min_appearances_for_composers`` is 0 by default (full exemption, today's
    behaviour); raising it requires composers to clear that (lower) bar too."""
    archive = FakeSource(
        records=(mention("Symphony No. 5, Op. 67", "Beethoven, Ludwig van", "m1"),),
        name="archive",
        base_url="https://archive.example",
    )
    ingest_source(session, archive)

    default_path = tmp_path / "default.db"
    default_stats = promote(session, _gold(default_path))
    with _gold_session(default_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        assert "Ludwig van Beethoven" in labels  # zero credits, still exempt
    assert default_stats.persons_kept == 1

    threshold_path = tmp_path / "threshold.db"
    threshold_stats = promote(
        session,
        _gold(threshold_path),
        PromoteConfig(rule1=Rule1Config(persons=PersonRule1Config(min_appearances_for_composers=1))),
    )
    with _gold_session(threshold_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        assert "Ludwig van Beethoven" not in labels  # no concert/recording credit to clear the bar
    assert threshold_stats.persons_kept == 0


def _nyphil_perf(external_id: str, title: str, composer: str, program: str, date: str) -> WorkMentionDocument:
    return perf_mention(
        external_id,
        title,
        composer,
        {"programID": program, "date": date, "season": "2010-11", "conductors": []},
    )


def _seed_unresolved_silver(session: Session) -> None:
    """Titles near enough to a known work to wait in review, and their concerts.

    - "ROMEO AND JULIET, FANTASY-OVERTURE": two concerts, plus a third under
      another spelling of the same words
    - "ROMEO AND JULIET, FANTASY-OVERTURE, SUITE": one concert only
    """
    catalogue = FakeSource(
        records=(
            mention("[Romeo and Juliet], Fantasy Overture after Shakespeare", "Tchaikovsky, Pyotr", "w1"),
        ),
        name="catalogue",
        base_url="https://catalogue.example",
    )
    titles = (
        ("1", "ROMEO AND JULIET, FANTASY-OVERTURE"),
        ("2", "ROMEO AND JULIET, FANTASY-OVERTURE"),
        ("3", "Fantasy-Overture Romeo and Juliet"),
        ("4", "ROMEO AND JULIET, FANTASY-OVERTURE, SUITE"),
    )
    nyphil = FakeSource(
        records=tuple(
            _nyphil_perf(f"perf:{p}:0:0", title, "Tchaikovsky, Pyotr", p, f"2011-05-0{p}")
            for p, title in titles
        ),
        name="nyphil",
        base_url="https://nyp.example",
    )
    ingest_source(session, catalogue)
    ingest_source(session, nyphil)
    derive_concerts(session)


def _hold_for_review(session: Session) -> None:
    """Put every concert mention in review, whatever the matcher makes of it today."""
    known = session.scalars(select(Work).where(Work.canonical_title.startswith("["))).one()
    session.execute(
        update(RawWorkMention)
        .where(RawWorkMention.external_id.startswith("perf:"))
        .values(work_id=None, match_status="needs_review", candidate_work_id=known.id)
    )
    session.commit()


def test_a_title_in_review_gets_a_work_once_it_is_on_two_concerts(session: Session, tmp_path: Path) -> None:
    _seed_unresolved_silver(session)
    _hold_for_review(session)
    works_before = set(session.scalars(select(Work.id)))

    stats = promote(session, _gold(tmp_path / "gold.db"))
    assert stats.programmed_works == 1
    assert stats.works == len(works_before) + 1
    with _gold_session(tmp_path / "gold.db") as gold:
        work = gold.scalars(select(Work).where(Work.id.not_in(works_before))).one()
        # the two spellings are one piece, shown in the one not printed in capitals
        assert work.canonical_title == "Fantasy-Overture Romeo and Juliet"
        assert work.composer is not None and work.composer.label == "Pyotr Tchaikovsky"
        assert {t.title for t in work.titles} == {
            "ROMEO AND JULIET, FANTASY-OVERTURE",
            "Fantasy-Overture Romeo and Juliet",
        }
        mentions = {
            m.external_id: m
            for m in gold.scalars(select(RawWorkMention).where(RawWorkMention.external_id.startswith("perf")))
        }
        assert {i for i, m in mentions.items() if m.work_id == work.id} == {
            "perf:1:0:0",
            "perf:2:0:0",
            "perf:3:0:0",
        }
        assert mentions["perf:4:0:0"].work_id is None  # performed once
        assert {m.match_status for m in mentions.values()} == {"needs_review"}
        work_id = work.id

    # silver still has them in review, and the id survives the next promote
    assert set(session.scalars(select(Work.id))) == works_before
    promote(session, _gold(tmp_path / "gold.db"))
    with _gold_session(tmp_path / "gold.db") as gold:
        assert gold.get(Work, work_id) is not None


@pytest.mark.parametrize(("minimum", "added"), [(0, 0), (1, 2), (3, 1), (4, 0)])
def test_min_programmed_concerts(session: Session, tmp_path: Path, minimum: int, added: int) -> None:
    _seed_unresolved_silver(session)
    _hold_for_review(session)
    config = PromoteConfig(min_programmed_concerts=minimum)
    assert promote(session, _gold(tmp_path / "gold.db"), config).programmed_works == added


def _seed_composer_reach_silver(session: Session) -> None:
    """Composers at the edges of the works/programmes thresholds:

    - "ACT,": one work on one programme played twice (2 concerts) — the NY Phil
      act-divider placeholder that motivated the rule
    - "Two, Works": two distinct works, never programmed
    - "Three, Concerts": one work on three concerts
    """
    nyphil = FakeSource(
        records=(
            _nyphil_perf("perf:1:0:0", ".", "ACT,", "1", "2011-04-05"),
            _nyphil_perf("perf:1:1:0", ".", "ACT,", "1", "2011-04-06"),
            *(
                _nyphil_perf(f"perf:{p}:0:0", "Overture", "Three, Concerts", str(p), f"2011-05-0{p}")
                for p in (2, 3, 4)
            ),
        ),
        name="nyphil",
        base_url="https://nyp.example",
    )
    catalogue = FakeSource(
        records=(
            mention("String Quartet No. 1", "Two, Works", "w1"),
            mention("Piano Sonata in A", "Two, Works", "w2"),
        ),
        name="catalogue",
        base_url="https://catalogue.example",
    )
    ingest_source(session, nyphil)
    ingest_source(session, catalogue)
    derive_concerts(session)


def test_composer_min_works_or_programmes(session: Session, tmp_path: Path) -> None:
    """A composer needs enough distinct works OR enough concerts+recordings of
    their works; either alone suffices. The 1/1 defaults keep every composer."""
    _seed_composer_reach_silver(session)
    composers = {"ACT", "Works Two", "Concerts Three"}  # gold labels: natural order, no stray comma

    default_path = tmp_path / "default.db"
    promote(session, _gold(default_path))
    with _gold_session(default_path) as gold:
        assert composers <= {e.label for e in gold.scalars(select(Entity))}

    strict_path = tmp_path / "strict.db"
    promote(
        session,
        _gold(strict_path),
        PromoteConfig(
            rule1=Rule1Config(
                persons=PersonRule1Config(min_works_for_composers=2, min_programmes_for_composers=3)
            )
        ),
    )
    with _gold_session(strict_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        assert "ACT" not in labels  # 1 work, 2 concerts
        assert "Works Two" in labels  # works threshold
        assert "Concerts Three" in labels  # programmes threshold


def test_composer_reach_is_counted_per_dedup_cluster(session: Session, tmp_path: Path) -> None:
    """Two spellings with one work each are one composer with two works."""
    archive = FakeSource(
        records=(
            mention("String Quartet No. 1", "Hensel, Fanny", "f1"),
            mention("Das Jahr", "Mendelssohn, Fanny", "f2"),
        )
    )
    ingest_source(session, archive)
    canonical = session.scalars(select(Entity).where(Entity.label == "Fanny Hensel")).one()
    duplicate = session.scalars(select(Entity).where(Entity.label == "Fanny Mendelssohn")).one()
    duplicate.canonical_entity_id = canonical.id
    session.commit()
    gold_path = tmp_path / "gold.db"

    promote(
        session,
        _gold(gold_path),
        PromoteConfig(
            rule1=Rule1Config(
                persons=PersonRule1Config(min_works_for_composers=2, min_programmes_for_composers=99)
            )
        ),
    )

    with _gold_session(gold_path) as gold:
        assert "Fanny Hensel" in {e.label for e in gold.scalars(select(Entity))}


def test_promote_counts_a_composers_programmes_across_spellings(session: Session, tmp_path: Path) -> None:
    """Gold recomputes the counts once mentions point at the canonical person."""
    berlinphil = FakeSource(
        records=tuple(
            perf_mention(f"perf:{concert}", title, composer, {"concert_id": concert, "date": "2009-02-08"})
            for concert, title, composer in (
                ("1", "Das Jahr", "Hensel, Fanny"),
                ("2", "Easter Sonata", "Mendelssohn, Fanny"),
            )
        ),
        name="berlinphil",
        base_url="https://bp.example",
    )
    ingest_source(session, berlinphil)
    canonical = session.scalars(select(Entity).where(Entity.label == "Fanny Hensel")).one()
    duplicate = session.scalars(select(Entity).where(Entity.label == "Fanny Mendelssohn")).one()
    duplicate.canonical_entity_id = canonical.id
    session.commit()
    derive_concerts(session)
    gold_path = tmp_path / "gold.db"

    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        row = gold.scalars(select(ComposerProgramme)).one()
        assert (row.entity_id, row.concert_count, row.programme_count) == (canonical.id, 2, 2)


def _seed_ensemble_silver(session: Session) -> None:
    """Silver where one orchestra plays a concert and another only exists in the
    source's ensemble index (referenced by a kept person's claim)."""
    berlinphil = FakeSource(
        records=(
            perf_mention(
                "perf:10-1",
                "Paradise and the Peri",
                "Robert Schumann",
                {
                    "concert_id": "10",
                    "date": "2009-02-08",
                    "conductors": ["Sir Simon Rattle"],
                    "ensembles": ["Berliner Philharmoniker"],
                },
            ),
            person(
                "Rattle, Sir Simon",
                SourceClaim("member_of", "ensemble", "Guest Orchestra"),
                external_id="bp:rattle",
            ),
            ensemble("Berliner Philharmoniker", external_id="bp:ens-berlin"),
            ensemble("Guest Orchestra", external_id="bp:ens-guest"),
        ),
        name="berlinphil",
        base_url="https://bp.example",
    )
    ingest_source(session, berlinphil)
    derive_concerts(session)


def test_ensembles_need_a_credit_of_their_own(session: Session, tmp_path: Path) -> None:
    _seed_ensemble_silver(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        assert "Berliner Philharmoniker" in labels  # played the concert
        assert "Guest Orchestra" not in labels  # only referenced by a kept person's claim
        # the participant row keeps the verbatim name and links to the ensemble
        orchestra = gold.scalars(select(Entity).where(Entity.label == "Berliner Philharmoniker")).one()
        participant = gold.scalars(
            select(ConcertParticipant).where(ConcertParticipant.role == "ensemble")
        ).one()
        assert participant.entity_id == orchestra.id
        # no claim is left pointing at the pruned ensemble
        objects = set(gold.scalars(select(Claim.object_id).where(Claim.object_id.is_not(None))))
        assert objects <= set(gold.scalars(select(Entity.id)))
    assert (stats.ensembles_kept, stats.ensembles_dropped) == (1, 1)


def test_a_venue_reaches_gold_with_its_city_though_nothing_points_at_it(
    session: Session, tmp_path: Path
) -> None:
    venue = EntityDocument(
        id="t/la-scala",
        url="https://www.wikidata.org/wiki/Q5471",
        source_name="fake",
        ingested_at=datetime(2024, 1, 1, tzinfo=UTC),
        name="La Scala",
        kind="venue",
        raw={},
        claims=(SourceClaim("based_in", "place", "Milan"), SourceClaim("opened_on", value="1778")),
    )
    ingest_source(session, FakeSource(records=(venue,)))
    gold_path = tmp_path / "gold.db"
    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        scala = gold.scalars(select(Entity).where(Entity.kind == "venue")).one()
        assert scala.dedup_key == "wikidata:Q5471"
        city = gold.scalars(select(Entity).where(Entity.kind == "place")).one()
        assert city.label == "Milan"
        predicates = set(gold.scalars(select(Claim.predicate).where(Claim.subject_id == scala.id)))
        assert {"based_in", "opened_on"} <= predicates


def test_rule1_off_keeps_unevidenced_ensembles(session: Session, tmp_path: Path) -> None:
    _seed_ensemble_silver(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(session, _gold(gold_path), PromoteConfig(drop_unevidenced_persons=False))

    with _gold_session(gold_path) as gold:
        labels = {e.label for e in gold.scalars(select(Entity))}
        assert {"Berliner Philharmoniker", "Guest Orchestra"} <= labels
    assert (stats.ensembles_kept, stats.ensembles_dropped) == (2, 0)


def test_an_anchored_ensemble_reaches_gold_as_one_with_its_type_and_city(
    session: Session, tmp_path: Path
) -> None:
    """#350: the spellings folded onto a Wikidata anchor collapse into it, and
    the anchor's own object claims (its home city) survive the walk."""
    wikidata = FakeSource(
        records=(
            ensemble(
                "Vienna Philharmonic",
                SourceClaim("ensemble_type", value="orchestra"),
                SourceClaim("based_in", "place", "Vienna"),
                SourceClaim("also_known_as", value="Wiener Philharmoniker"),
                external_id="Q900001",
                url="https://www.wikidata.org/wiki/Q900001",
            ),
        ),
        name="wikidata_ensembles",
    )
    berlinphil = FakeSource(
        records=(
            perf_mention(
                "perf:1",
                "Symphony No. 9",
                "Beethoven, Ludwig van",
                {"concert_id": "1", "date": "2020-01-01", "ensembles": ["Wiener Philharmoniker"]},
            ),
            perf_mention(
                "perf:2",
                "Symphony No. 5",
                "Beethoven, Ludwig van",
                {"concert_id": "2", "date": "2021-01-01", "ensembles": ["Vienna Philharmonic"]},
            ),
            ensemble("Wiener Philharmoniker", external_id="bp:wph"),
            ensemble("Vienna Philharmonic", external_id="bp:vpo"),
        ),
        name="berlinphil",
    )
    ingest_source(session, wikidata)
    ingest_source(session, berlinphil)
    anchor_ensembles(session)
    derive_concerts(session)
    gold_path = tmp_path / "gold.db"
    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        (orchestra,) = gold.scalars(select(Entity).where(Entity.kind == "ensemble"))
        assert orchestra.dedup_key == "wikidata:Q900001"
        claims = {
            (c.predicate, c.value, c.object_id)
            for c in gold.scalars(select(Claim).where(Claim.subject_id == orchestra.id))
        }
        assert ("ensemble_type", "orchestra", None) in claims
        vienna = gold.scalars(select(Entity).where(Entity.kind == "place", Entity.label == "Vienna")).one()
        assert ("based_in", None, vienna.id) in claims
        # the name variants' records survive, re-pointed at the anchor
        records = gold.scalars(select(EntityRecord).where(EntityRecord.external_id.in_(["bp:wph", "bp:vpo"])))
        assert {r.entity_id for r in records} == {orchestra.id}
        participants = gold.scalars(select(ConcertParticipant).where(ConcertParticipant.role == "ensemble"))
        assert {p.entity_id for p in participants} == {orchestra.id}


def test_promote_writes_manifest_and_is_rerunnable(session: Session, tmp_path: Path) -> None:
    _seed_silver(session)
    gold_path = tmp_path / "gold.db"
    first = promote(session, _gold(gold_path))
    second = promote(session, _gold(gold_path))  # full rebuild: same result, no leftovers

    assert first == second
    manifest = _gold(gold_path).read_manifest()
    assert manifest is not None
    assert manifest.status == "completed"
    assert manifest.stats["persons_kept"] == 2
    assert not gold_path.with_suffix(".db.tmp").exists()


def _work_entity(label: str, *claims: SourceClaim) -> EntityDocument:
    """A ``work`` entity as the claims extractor emits one, carrying the facts a
    work page stated about it."""
    return EntityDocument(
        id=f"work:{label}",
        url="https://www.laphil.com/works/violin-concerto-beethoven",
        source_name="laphil",
        ingested_at=datetime(2024, 5, 1, tzinfo=UTC),
        name=label,
        kind="work",
        claims=claims,
    )


_WORK_LABEL = "Beethoven, Ludwig van: Violin Concerto"


def _seed_work_claims(session: Session, *, attributed: bool) -> None:
    """Silver as a crawled work page leaves it: a kept composer, a work entity
    carrying the page's facts, and — when *attributed* — the ``composed`` edge
    between them."""
    composer_claims = (SourceClaim("composed", "work", _WORK_LABEL),) if attributed else ()
    laphil = FakeSource(
        records=(
            mention("Violin Concerto", "Beethoven, Ludwig van", "lp:m1"),
            person("Beethoven, Ludwig van", *composer_claims, external_id="lp:beethoven"),
            _work_entity(
                _WORK_LABEL,
                SourceClaim("composed_in", value="1806"),
                SourceClaim("duration_minutes", value="42"),
                SourceClaim("program_note_by", value="Hugh Macdonald"),
                SourceClaim("written_for", "instrumentation", "violin and piano"),
                SourceClaim("includes_instrument", "instrumentation", "harp"),
            ),
        ),
        name="laphil",
        base_url="https://www.laphil.com",
    )
    ingest_source(session, laphil)


def test_promote_keeps_work_claims_reached_through_the_composed_edge(
    session: Session, tmp_path: Path
) -> None:
    """The whole point of emitting ``composed``: gold seeds its walk from the
    claims of kept persons, so a work entity is only copied — and only brings its
    own literal claims with it — because a kept composer points at it."""
    _seed_work_claims(session, attributed=True)
    gold_path = tmp_path / "gold.db"
    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        work = gold.scalars(select(Entity).where(Entity.kind == "work")).one()
        assert work.label == _WORK_LABEL
        facts = {
            (c.predicate, c.value) for c in gold.scalars(select(Claim).where(Claim.subject_id == work.id))
        }
        assert {
            ("composed_in", "1806"),
            ("duration_minutes", "42"),
            ("program_note_by", "Hugh Macdonald"),
        } <= facts


def test_promote_reaches_instrumentation_two_hops_from_the_composer(session: Session, tmp_path: Path) -> None:
    """ "Which works are for piano" has to be answerable in gold, not just silver.
    The instrumentation entity hangs off the work, which hangs off the composer, so
    it only survives because rule 3's walk expands through the work as well."""
    _seed_work_claims(session, attributed=True)
    gold_path = tmp_path / "gold.db"
    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        scorings = {
            entity.label: entity.id
            for entity in gold.scalars(select(Entity).where(Entity.kind == "instrumentation"))
        }
        assert set(scorings) == {"violin and piano", "harp"}
        work = gold.scalars(select(Entity).where(Entity.kind == "work")).one()
        edges = {
            (claim.predicate, claim.object_id)
            for claim in gold.scalars(select(Claim).where(Claim.subject_id == work.id))
        }
        # Both scoring predicates reach the same kind of node, so an orchestral
        # work's instruments survive curation exactly as a duo's scoring does.
        assert ("written_for", scorings["violin and piano"]) in edges
        assert ("includes_instrument", scorings["harp"]) in edges


def _seed_publisher_work(session: Session) -> None:
    """Silver as a publisher catalogue leaves it: the edition's mention, and a
    ``work`` entity under the same id pointing *at* the composer, so no kept
    claim points at the entity. Its arranger is a name nothing else credits."""
    edition = EntityDocument(
        id="BA1",
        url="https://www.baerenreiter.com/BA1",
        source_name="baerenreiter",
        ingested_at=datetime(2024, 5, 1, tzinfo=UTC),
        name="Symphony No. 2 (Brahms, Johannes)",
        kind="work",
        raw={"instrumentation": {"parts": [{"stated": "Horn (4)", "instrument": "horn", "count": 4}]}},
        claims=(
            SourceClaim("composed_by", "person", "Brahms, Johannes"),
            SourceClaim("arranged_by", "person", "Nobody, Anyone"),
            SourceClaim("includes_instrument", "instrumentation", "horn"),
        ),
    )
    ingest_source(
        session,
        FakeSource(
            records=(mention("Symphony No. 2", "Brahms, Johannes", "BA1"), edition),
            name="baerenreiter",
            base_url="https://www.baerenreiter.com",
        ),
    )
    refresh_derived(session)


def test_promote_keeps_a_work_entity_linked_to_its_work(session: Session, tmp_path: Path) -> None:
    """A publisher's work entity reaches gold through its link to the work, not a
    claim, and brings its instrumentation and record (the parts) along."""
    _seed_publisher_work(session)
    gold_path = tmp_path / "gold.db"
    stats = promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        entity = gold.scalars(select(Entity).where(Entity.kind == "work")).one()
        link = gold.scalars(select(WorkEntity)).one()
        assert link.entity_id == entity.id
        assert gold.get(Work, link.work_id) is not None
        instruments = {
            label
            for (label,) in gold.execute(
                select(Entity.label)
                .join(Claim, Claim.object_id == Entity.id)
                .where(Claim.subject_id == entity.id, Claim.predicate == "includes_instrument")
            )
        }
        assert instruments == {"horn"}
        record = gold.scalars(select(EntityRecord).where(EntityRecord.entity_id == entity.id)).one()
        assert "Horn (4)" in record.raw
    assert stats.work_entities == 1


def test_a_kept_work_entity_does_not_bring_back_a_dropped_person(session: Session, tmp_path: Path) -> None:
    """Rule 3 walks a kept entity's claims to their objects; a person among them
    is rule 1's to judge, so an arranger with no credits stays out."""
    _seed_publisher_work(session)
    gold_path = tmp_path / "gold.db"
    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        labels = set(gold.scalars(select(Entity.label)))
        assert "Anyone Nobody" not in labels
        assert gold.scalar(select(Claim).where(Claim.predicate == "arranged_by")) is None


def test_promote_drops_an_unattributed_work_entity(session: Session, tmp_path: Path) -> None:
    """The same page without the ``composed`` edge: nothing kept references the
    work, so rule 3 prunes it and every fact the page stated is lost."""
    _seed_work_claims(session, attributed=False)
    gold_path = tmp_path / "gold.db"
    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        assert gold.scalars(select(Entity).where(Entity.kind == "work")).all() == []
        assert gold.scalar(select(Claim).where(Claim.predicate == "composed_in")) is None


# ---------------------------------------------------------------------------
# Composers survive curation, and gold never emits a composer id it can't
# resolve. Regression guard for the config regression that dropped Bach,
# Brahms, Chopin, Debussy and Wagner from gold while keeping their works.


def _seed_composer_only_silver(session: Session) -> None:
    """A composer with works and no performance credits — the shape rule 1's
    composer exemption exists for, and the one a raised
    ``min_appearances_for_composers`` silently kills."""
    archive = FakeSource(
        records=(
            mention("Toccata and Fugue in D minor, BWV 565", "Bach, Johann Sebastian", "b1"),
            mention("Goldberg Variations, BWV 988", "Bach, Johann Sebastian", "b2"),
        )
    )
    ingest_source(session, archive)


def test_composer_with_works_but_no_credits_survives(session: Session, tmp_path: Path) -> None:
    """The repo's own rule1_config must keep composers.

    Composers are never *participants* — concert_participants.role is only
    soloist/conductor/ensemble — so any non-zero
    ``min_appearances_for_composers`` is unsatisfiable and silently drops the
    entire canon while leaving their works behind.
    """
    _seed_composer_only_silver(session)
    gold_path = tmp_path / "gold.db"

    promote(session, _gold(gold_path), PromoteConfig(rule1=Rule1Config.from_json(DEFAULT_RULE1_CONFIG_PATH)))

    with _gold_session(gold_path) as gold:
        assert "Johann Sebastian Bach" in {e.label for e in gold.scalars(select(Entity))}


def test_gold_never_emits_an_unresolvable_composer_id(session: Session, tmp_path: Path) -> None:
    """Rule 1 may prune a composer; the works it composed still get copied.

    Copying the raw composer id then leaves a foreign key into a row that isn't
    in gold, so the API hands out a composer_id that 404s. Null is the honest
    answer.
    """
    _seed_composer_only_silver(session)
    gold_path = tmp_path / "gold.db"

    # Force the composer out: demand credits they cannot have.
    promote(
        session,
        _gold(gold_path),
        PromoteConfig(rule1=Rule1Config(persons=PersonRule1Config(min_appearances_for_composers=1))),
    )

    with _gold_session(gold_path) as gold:
        assert "Bach, Johann Sebastian" not in {e.label for e in gold.scalars(select(Entity))}
        entity_ids = set(gold.scalars(select(Entity.id)))
        works = list(gold.scalars(select(Work)))
        assert works  # the works are still published
        dangling = [w for w in works if w.composer_entity_id and w.composer_entity_id not in entity_ids]
        assert dangling == []
        mentions = list(gold.scalars(select(RawWorkMention)))
        assert [m for m in mentions if m.composer_entity_id and m.composer_entity_id not in entity_ids] == []


def test_kept_composer_keeps_the_link_on_their_works(session: Session, tmp_path: Path) -> None:
    # The null-out must not fire when the composer *did* survive.
    _seed_composer_only_silver(session)
    gold_path = tmp_path / "gold.db"

    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        bach = gold.scalars(select(Entity).where(Entity.label == "Johann Sebastian Bach")).one()
        works = list(gold.scalars(select(Work)))
        assert works
        assert all(w.composer_entity_id == bach.id for w in works)


def test_a_works_premiere_survives_promotion(session: Session, tmp_path: Path) -> None:
    ingest_source(
        session,
        FakeSource(
            records=(
                perf_mention(
                    "w1",
                    "Goldberg Variations, BWV 988",
                    "Bach, Johann Sebastian",
                    {"premiere": {"date": "1741", "place": "Dresden"}},
                ),
            ),
            name="wikidata_works",
        ),
    )
    silver_source = session.scalars(select(Work.premiere_source_id)).one()
    gold_path = tmp_path / "gold.db"

    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        work = gold.scalars(select(Work)).one()
        assert (work.premiere_date, work.premiere_place) == ("1741", "Dresden")
        assert silver_source is not None
        assert work.premiere_source_id == silver_source


def test_work_identifiers_and_links_survive_promotion(session: Session, tmp_path: Path) -> None:
    bach = "Bach, Johann Sebastian"
    ingest_source(
        session,
        FakeSource(
            records=(
                mention("Brandenburg Concerto No. 3, BWV 1048", bach, "a1"),
                mention("Allegro (from Brandenburg Concerto No. 3, BWV 1048)", bach, "a2"),
            ),
            name="a",
        ),
    )
    link_works(session)
    silver_link = session.scalars(select(WorkLink)).one()
    gold_path = tmp_path / "gold.db"

    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        link = gold.scalars(select(WorkLink)).one()
        assert (link.work_id, link.relation, link.target_work_id) == (
            silver_link.work_id,
            "part_of",
            silver_link.target_work_id,
        )
        identifier = gold.scalars(select(WorkIdentifier)).one()
        assert (identifier.work_id, identifier.scheme, identifier.value) == (
            link.target_work_id,
            "BWV",
            "1048",
        )


# ---------------------------------------------------------------------------
# Genres: the subclass_of hierarchy survives curation (#349)
# ---------------------------------------------------------------------------

_WALTZ_ID = entity_uuid("genre", "wikidata:Q215")
_DANCE_ID = entity_uuid("genre", "wikidata:Q316930")


def _seed_genres(session: Session, *tags: SourceClaim) -> None:
    """A kept composer (two work mentions) tagged with ``tags``, and the
    hierarchy Viennese waltz -> waltz -> dance music."""
    ingest_source(
        session,
        FakeSource(
            records=(
                genre("Q2", "Viennese waltz", ("Q215", "waltz")),
                genre("Q215", "waltz", ("Q316930", "dance music")),
                genre("Q316930", "dance music"),
            ),
            name="wikidata_genres",
        ),
    )
    ingest_source(
        session,
        FakeSource(
            records=(
                person("Strauss, Johann", *tags, external_id="Q1"),
                mention("The Blue Danube", "Strauss, Johann", "m1"),
                mention("Tales from the Vienna Woods", "Strauss, Johann", "m2"),
            ),
            name="wikidata",
        ),
    )
    refresh_derived(session)


def _subclass_edges(gold: Session) -> set[tuple[str, str]]:
    labels = {e.id: e.label for e in gold.scalars(select(Entity))}
    return {
        (labels[c.subject_id], labels[c.object_id])
        for c in gold.scalars(select(Claim).where(Claim.predicate == "subclass_of"))
        if c.object_id is not None
    }


def test_promote_keeps_the_subclass_chain_above_a_persons_genre(session: Session, tmp_path: Path) -> None:
    _seed_genres(session, SourceClaim("has_genre", "genre", "waltz", object_wikidata_id="Q215"))
    gold_path = tmp_path / "gold.db"
    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        genres = set(gold.scalars(select(Entity.label).where(Entity.kind == "genre")))
        # the ancestors are kept; the subgenre nobody uses is not
        assert genres == {"waltz", "dance music"}
        assert _subclass_edges(gold) == {("waltz", "dance music")}


def test_promote_keeps_the_edge_between_two_genres_a_person_both_has(
    session: Session, tmp_path: Path
) -> None:
    """Both are seeded at once; the walk used to keep only the edges that
    discovered a new entity, and so dropped this one."""
    _seed_genres(
        session,
        SourceClaim("has_genre", "genre", "waltz", object_wikidata_id="Q215"),
        SourceClaim("has_genre", "genre", "dance music", object_wikidata_id="Q316930"),
    )
    gold_path = tmp_path / "gold.db"
    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        assert _subclass_edges(gold) == {("waltz", "dance music")}


def test_a_legacy_label_genre_collapses_onto_its_qid_entity(session: Session, tmp_path: Path) -> None:
    _seed_genres(session, SourceClaim("has_genre", "genre", "Waltz"))
    gold_path = tmp_path / "gold.db"
    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        strauss = gold.scalars(select(Entity).where(Entity.label == "Johann Strauss")).one()
        tags = gold.scalars(
            select(Claim.object_id).where(Claim.subject_id == strauss.id, Claim.predicate == "has_genre")
        ).all()
        assert tags == [_WALTZ_ID]
        assert gold.scalar(select(Entity).where(Entity.dedup_key == "waltz")) is None
        assert {e.id for e in gold.scalars(select(Entity).where(Entity.kind == "genre"))} == {
            _WALTZ_ID,
            _DANCE_ID,
        }


def test_promote_keeps_a_claims_qualifiers_through_the_collapse(session: Session, tmp_path: Path) -> None:
    """The duplicate's teaching claims move to the canonical entity with their
    qualifiers, and two that differ only in what was taught both survive the
    dedupe that collapsing runs."""
    _seed_silver(session)
    lessons = FakeSource(
        records=(
            person(
                "Beethoven",
                SourceClaim("student_of", "person", "Mahler, Gustav", qualifiers=(("subject", "piano"),)),
                SourceClaim("student_of", "person", "Mahler, Gustav", qualifiers=(("subject", "organ"),)),
                external_id="l:b",
            ),
        ),
        name="lessons",
        base_url="https://lessons.example",
    )
    ingest_source(session, lessons)
    duplicate = session.scalars(select(Entity).where(Entity.label == "Beethoven")).one()
    assert duplicate.canonical_entity_id is not None
    gold_path = tmp_path / "gold.db"
    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        beethoven = gold.scalars(select(Entity).where(Entity.label == "Ludwig van Beethoven")).one()
        stored = gold.scalars(
            select(Claim.qualifiers).where(Claim.subject_id == beethoven.id, Claim.predicate == "student_of")
        ).all()
        assert sorted(q or "" for q in stored) == ['{"subject":"organ"}', '{"subject":"piano"}']


def test_a_line_of_teachers_goes_on_past_one_who_never_performed(session: Session, tmp_path: Path) -> None:
    """Krause is in gold because Mahler names him; his links to Beethoven come
    along, and his other teacher, whom nobody in gold names, does not."""
    _seed_silver(session)

    def taught_by(name: str) -> SourceClaim:
        return SourceClaim("student_of", "person", name)

    lessons = FakeSource(
        records=(
            person("Mahler, Gustav", taught_by("Krause, Martin"), external_id="l:m"),
            person(
                "Krause, Martin",
                taught_by("Beethoven, Ludwig van"),
                taught_by("Nobody, Known"),
                external_id="l:k",
            ),
        ),
        name="lessons",
        base_url="https://lessons.example",
    )
    ingest_source(session, lessons)
    gold_path = tmp_path / "gold.db"
    promote(session, _gold(gold_path))

    with _gold_session(gold_path) as gold:
        pupil, teacher = aliased(Entity), aliased(Entity)
        links = gold.execute(
            select(pupil.label, teacher.label)
            .select_from(Claim)
            .join(pupil, pupil.id == Claim.subject_id)
            .join(teacher, teacher.id == Claim.object_id)
            .where(Claim.predicate == "student_of")
        ).all()
        assert sorted(tuple(link) for link in links) == [
            ("Gustav Mahler", "Martin Krause"),
            ("Martin Krause", "Ludwig van Beethoven"),
        ]
        assert gold.scalar(select(Entity).where(Entity.label == "Known Nobody")) is None


def test_promote_times_its_phases_and_the_callers_into_the_manifest(session: Session, tmp_path: Path) -> None:
    _seed_silver(session)
    gold_path = tmp_path / "gold.db"
    phases = Phases()
    refresh_derived(session, phases)

    promote(session, _gold(gold_path), phases=phases)

    manifest = _gold(gold_path).read_manifest()
    assert manifest is not None
    assert list(manifest.phases) == [
        "derived.person_names",
        "derived.link_places",
        "derived.link_genres",
        "derived.anchor_ensembles",
        "derived.merge_works",
        "derived.link_works",
        "derived.link_work_entities",
        "derived.concerts",
        "derived.recordings",
        "derived.record",
        "select_persons",
        "select_ensembles",
        "copy.entities",
        "copy.records_and_claims",
        "copy.works",
        "copy.concerts_and_recordings",
        "copy.programmed_works",
        "copy.programmes",
        "quality",
        "swap",
    ]


def test_promote_without_a_timer_still_records_its_own_phases(session: Session, tmp_path: Path) -> None:
    _seed_silver(session)
    gold_path = tmp_path / "gold.db"

    promote(session, _gold(gold_path))

    manifest = _gold(gold_path).read_manifest()
    assert manifest is not None
    assert "select_persons" in manifest.phases
    assert not any(name.startswith("derived.") for name in manifest.phases)
