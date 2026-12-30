"""Tests for CLI query helpers (claim provenance lookup) and CLI commands."""

from __future__ import annotations

import argparse
import functools
import json
import logging
import re
import sys
from pathlib import Path

import pytest
from composer_build import BuildTarget, Phases
from composer_cli import _log_level, _quiet_noisy_loggers, main
from composer_cli.export_cmds import cmd_export_kumu
from composer_cli.genre_cmds import cmd_genres, cmd_link_genres
from composer_cli.ingest_cmds import (
    cmd_anchor_ensembles,
    cmd_compact,
    cmd_derive_concerts,
    cmd_derive_recordings,
    cmd_fetch,
    cmd_load,
    cmd_rebuild_silver,
)
from composer_cli.person_cmds import (
    cmd_dedupe_persons,
    cmd_performer_names,
    cmd_person_eval,
    cmd_person_review,
    cmd_person_train,
)
from composer_cli.query_cmds import (
    ClaimFilters,
    cmd_claims,
    cmd_ensembles,
    cmd_runs,
    cmd_stats,
    entity_claims,
)
from composer_cli.work_cmds import cmd_rematch, cmd_review, cmd_work_identity, cmd_works, work_identity
from composer_models import (
    Concert,
    Entity,
    EntityRecord,
    PersonMatch,
    RawWorkMention,
    Recording,
    Work,
    WorkIdentifier,
)
from composer_models.db import get_engine, init_db
from composer_schema import SourceClaim
from composer_warehouse.concerts import derive_concerts
from composer_warehouse.persons import AUTO_THRESHOLD
from composer_warehouse.persons.fellegi_sunter import LinkageModel
from composer_warehouse.persons.research import training
from composer_warehouse.persons.research.evaluation import read_dataset
from composer_warehouse.persons.research.training import sample_non_match_levels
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
from sqlalchemy import func, select
from sqlalchemy.orm import Session

REPO_ROOT = Path(__file__).resolve().parents[3]


def _ns(**kwargs: object) -> argparse.Namespace:
    """Build a minimal Namespace with defaults a CLI command expects."""
    return argparse.Namespace(
        **{
            "database_url": None,
            "verbose": False,
            "reset": False,
            "recluster_only": False,
            "dry_run": False,
            "sample": 30,
            **kwargs,
        }
    )


def _ingest_two_sources_disagreeing(session: Session) -> None:
    # same person from two sources with a conflicting birth date and a shared one
    a = FakeSource(
        records=(
            person(
                "Abert, Johann Joseph",
                SourceClaim("has_profession", "profession", "composer"),
                SourceClaim("born_on", value="1832"),
                external_id="cg:990",
            ),
        ),
        name="concertgebouw_archive",
    )
    b = FakeSource(
        records=(
            person(
                "Johann Joseph Abert",  # different formatting, same dedup key
                SourceClaim("has_profession", "profession", "composer"),
                SourceClaim("born_on", value="1832-09-20"),
                external_id="Q123",
            ),
        ),
        name="wikidata",
    )
    ingest_source(session, a)
    ingest_source(session, b)


def test_entity_claims_attributes_each_value_to_its_source(session: Session) -> None:
    _ingest_two_sources_disagreeing(session)

    ((entity, rows),) = entity_claims(session, "Abert, Johann Joseph")
    assert entity.label == "Johann Joseph Abert"  # deduped to one entity

    born = [(value, source) for predicate, value, _obj, source, _rec in rows if predicate == "born_on"]
    assert born == [("1832", "concertgebouw_archive"), ("1832-09-20", "wikidata")]


def test_entity_claims_filters_by_predicate_and_source(session: Session) -> None:
    _ingest_two_sources_disagreeing(session)

    ((_, rows),) = entity_claims(session, "Abert", ClaimFilters(predicate="born_on", source="wikidata"))
    assert [(r[0], r[1], r[3]) for r in rows] == [("born_on", "1832-09-20", "wikidata")]


def test_entity_claims_carries_record_provenance(session: Session) -> None:
    _ingest_two_sources_disagreeing(session)

    ((_, rows),) = entity_claims(session, "Abert", ClaimFilters(predicate="born_on"))
    # every row points back to the raw record it was extracted from
    assert all(record_id is not None for *_rest, record_id in rows)


def test_entity_claims_collapses_identical_assertions_from_one_source(session: Session) -> None:
    # one source asserting the same fact via two records keeps a single claim row
    source = FakeSource(
        records=(
            person(
                "Bach, Johann Sebastian",
                SourceClaim("has_profession", "profession", "composer"),
                external_id="a",
            ),
            person(
                "Johann Sebastian Bach",
                SourceClaim("has_profession", "profession", "composer"),
                external_id="b",
            ),
        ),
        name="wikidata",
    )
    ingest_source(session, source)

    ((_, rows),) = entity_claims(session, "Bach, Johann Sebastian", ClaimFilters(predicate="has_profession"))
    assert len(rows) == 1
    predicate, _value, object_label, source_name, _rec = rows[0]
    assert (predicate, object_label, source_name) == ("has_profession", "composer", "wikidata")


def test_entity_claims_returns_empty_for_unknown_name(session: Session) -> None:
    assert entity_claims(session, "Nobody, At All") == []


# ---------------------------------------------------------------------------
# cmd_stats
# ---------------------------------------------------------------------------


def test_cmd_stats_empty_database(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    rc = cmd_stats(_ns(database_url=db_url, bucket_path=str(tmp_path / "bucket")))
    assert rc == 0
    out = capsys.readouterr().out
    assert "entities (deduplicated): 0" in out
    assert "claims:" in out


def test_cmd_stats_shows_entity_and_claim_counts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    factory = init_db(get_engine(db_url))
    with factory() as session:
        ingest_source(
            session,
            FakeSource(
                records=(
                    person("Bach, Johann Sebastian", SourceClaim("has_profession", "profession", "composer")),
                )
            ),
        )

    rc = cmd_stats(_ns(database_url=db_url, bucket_path=str(tmp_path / "bucket")))
    assert rc == 0
    out = capsys.readouterr().out
    assert "person: 1" in out
    assert "fake:" in out
    assert "never loaded" not in out


def test_cmd_stats_names_the_buckets_sources_that_were_never_loaded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from composer_bronze import LocalBucket
    from composer_bronze.scraper import Scraper

    db_url, bucket_path = f"sqlite:///{tmp_path}/test.db", tmp_path / "bucket"
    loaded, waiting = (FakeSource(records=(person("Bach, J. S."),), name=name) for name in ("one", "two"))
    for source in (loaded, waiting):
        Scraper(source).fetch_to_bucket(LocalBucket(bucket_path))
    with init_db(get_engine(db_url))() as session:
        ingest_source(session, loaded)

    assert cmd_stats(_ns(database_url=db_url, bucket_path=str(bucket_path))) == 0
    assert "in the bucket, never loaded: two\n" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# works / review / rematch
# ---------------------------------------------------------------------------


def _ingest(db_url: str, *records: object) -> None:
    factory = init_db(get_engine(db_url))
    with factory() as session:
        ingest_source(session, FakeSource(records=records))  # pyright: ignore[reportArgumentType]


def test_cmd_stats_shows_work_and_mention_counts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _ingest(db_url, mention("Symphony No. 5, Op. 67", "Beethoven, Ludwig van"))

    assert cmd_stats(_ns(database_url=db_url, bucket_path=str(tmp_path / "bucket"))) == 0
    out = capsys.readouterr().out
    assert "works (resolved):        1" in out
    assert "work mentions:           1" in out
    assert "created: 1" in out


def test_cmd_works_lists_work_with_aliases(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _ingest(
        db_url,
        mention("Symphony No. 5 in C minor, Op. 67", "Beethoven, Ludwig van", "m1"),
        mention("Sinfonie Nr. 5 c-moll, op. 67", "Ludwig van Beethoven", "m2"),
    )

    assert cmd_works(_ns(database_url=db_url, name="Beethoven", limit=20)) == 0
    out = capsys.readouterr().out
    assert "Symphony No. 5 in C minor, Op. 67" in out
    assert "mentions: 2" in out
    assert "alias: Sinfonie Nr. 5 c-moll, op. 67" in out


def test_cmd_works_returns_1_for_unknown(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    init_db(get_engine(db_url))
    assert cmd_works(_ns(database_url=db_url, name="Nobody", limit=20)) == 1
    assert "no work" in capsys.readouterr().out


def test_cmd_review_lists_flagged_mentions(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _ingest(
        db_url,
        mention("Songs of a Wayfarer", "Mahler, Gustav", "m1"),
        mention("Songs of a Traveller", "Mahler, Gustav", "m2"),
    )

    assert cmd_review(_ns(database_url=db_url, limit=20, accept=None, new=None)) == 0
    assert "Songs of a Traveller" in capsys.readouterr().out


def test_cmd_review_new_creates_work_from_mention(tmp_path: Path) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _ingest(
        db_url,
        mention("Songs of a Wayfarer", "Mahler, Gustav", "m1"),
        mention("Songs of a Traveller", "Mahler, Gustav", "m2"),
    )
    factory = init_db(get_engine(db_url))
    with factory() as session:
        review_id = session.scalar(
            select(RawWorkMention.id).where(RawWorkMention.match_status == "needs_review")
        )
        before = session.scalar(select(func.count(Work.id))) or 0

    assert cmd_review(_ns(database_url=db_url, limit=20, accept=None, new=review_id)) == 0

    with factory() as session:
        assert session.scalar(select(func.count(Work.id))) == before + 1
        row = session.get(RawWorkMention, review_id)
        assert row is not None and row.match_status == "manual_matched"
        assert row.work_id is not None


def test_cmd_rematch_processes_pending_mentions(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _ingest(
        db_url,
        mention("Songs of a Wayfarer", "Mahler, Gustav", "m1"),
        mention("Songs of a Traveller", "Mahler, Gustav", "m2"),
    )
    assert cmd_rematch(_ns(database_url=db_url)) == 0
    assert "re-matched" in capsys.readouterr().out


def test_cmd_rematch_reads_structured_catalogue_fields(tmp_path: Path) -> None:
    """A pending mention is re-read with its source's structured fields, so
    an IMSLP page's "K.550" matches a work carrying KV 550."""
    db_url = f"sqlite:///{tmp_path}/test.db"
    mozart = "Mozart, Wolfgang Amadeus"
    _ingest(db_url, mention("Symphony No. 40 in G minor, KV 550", mozart, "m1"))
    factory = init_db(get_engine(db_url))
    with factory() as session:
        ingest_source(
            session,
            FakeSource(
                records=(perf_mention("w1", "Sinfonie g-Moll", mozart, {"opus_catalogue_number": "K.550"}),),
                name="imslp_works",
            ),
        )
        pending = session.scalars(select(RawWorkMention).where(RawWorkMention.external_id == "w1")).one()
        # undo the ingest's decision so rematch has something to do
        pending.match_status, pending.work_id = "unmatched", None
        session.commit()

    assert cmd_rematch(_ns(database_url=db_url)) == 0

    with factory() as session:
        rematched = session.scalars(select(RawWorkMention).where(RawWorkMention.external_id == "w1")).one()
        assert (rematched.match_status, rematched.match_method) == ("auto_matched", "catalogue")
        assert session.scalar(select(func.count(Work.id))) == 1
        assert ("KV", "550") in set(session.execute(select(WorkIdentifier.scheme, WorkIdentifier.value)))


def test_work_identity_reports_the_share_of_anchored_works(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    bach = "Bach, Johann Sebastian"
    factory = init_db(get_engine(db_url))
    with factory() as session:
        ingest_source(
            session,
            FakeSource(
                records=(
                    mention("Brandenburg Concerto No. 3, BWV 1048", bach, "a1"),
                    mention("Allegro (from Brandenburg Concerto No. 3, BWV 1048)", bach, "a2"),
                    mention("Air on the G String", bach, "a3"),
                    mention("Sheep May Safely Graze", bach, "a4"),
                ),
                name="catalogue",
            ),
        )
        ingest_source(
            session,
            FakeSource(
                records=(
                    perf_mention(
                        "Q1:Q1339", "Mass in B minor", bach, {"item": "https://www.wikidata.org/entity/Q1"}
                    ),
                ),
                name="wikidata_works",
            ),
        )
        link_works(session)
        session.commit()
        rows = {row.source: row for row in work_identity(session)}

    catalogue = rows["catalogue"]
    assert (catalogue.mentions, catalogue.works) == (4, 4)
    assert (catalogue.with_catalogue, catalogue.with_external, catalogue.derived_links) == (1, 0, 1)
    assert rows["wikidata_works"].with_external == 1
    overall = rows["(all)"]
    assert (overall.works, overall.with_either) == (5, 2)
    # the issue's baseline: 2.4% of works had a catalogue number
    assert overall.share(overall.with_either) > 2.4

    assert cmd_work_identity(_ns(database_url=db_url)) == 0
    out = capsys.readouterr().out
    assert "catalogue" in out and "wikidata_works" in out and "40.0%" in out


# ---------------------------------------------------------------------------
# dedupe-persons / person-review
# ---------------------------------------------------------------------------


_WIKIDATA = "https://www.wikidata.org/wiki/%s"


def _ingest_varied_people(db_url: str) -> None:
    # The dates are load-bearing: the linkage model weighs evidence, so neither
    # compatible initials nor a bare surname is enough on its own.
    born = SourceClaim("born_on", value="1770")
    _ingest(
        db_url,
        person("Bach, J.S.", SourceClaim("born_on", value="1685"), SourceClaim("died_on", value="1750")),
        person(
            "Bach, Johann Sebastian",
            SourceClaim("born_on", value="1685"),
            SourceClaim("died_on", value="1750"),
        ),  # corroborated -> auto-links to the full name
        person("Beethoven", born),  # surname-only, one date agreeing -> review
        person("Beethoven, Ludwig van", born),
    )


def test_cmd_dedupe_persons_reports_links_and_reviews(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _ingest_varied_people(db_url)

    assert cmd_dedupe_persons(_ns(database_url=db_url)) == 0
    out = capsys.readouterr().out
    assert "auto-linked 1" in out
    assert "1 pair(s) need review" in out
    assert "wikidata anchors: 0 link(s)" in out
    assert "persons without a QID: 0 resolved to an item, 2 pairwise only" in out

    factory = init_db(get_engine(db_url))
    with factory() as session:
        assert (
            session.scalar(select(func.count(Entity.id)).where(Entity.canonical_entity_id.is_not(None))) == 1
        )


def test_cmd_dedupe_persons_reports_refused_merges(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A refusal is part of the pass's output, not a silent drop (#204).

    Two wikidata items wearing one name and one set of dates: the model scores
    the pair a link, and the authority ids refuse it.
    """
    db_url = f"sqlite:///{tmp_path}/test.db"
    dates = (SourceClaim("born_on", value="1685"), SourceClaim("died_on", value="1750"))
    _ingest(
        db_url,
        person("Bach, Johann Sebastian", *dates, external_id="Q1339", url=_WIKIDATA % "Q1339"),
        person("Bach, Johann Sebastian", *dates, external_id="Q76428", url=_WIKIDATA % "Q76428"),
    )

    assert cmd_dedupe_persons(_ns(database_url=db_url)) == 0
    out = capsys.readouterr().out
    assert "0 cluster(s), 0 member(s), largest 0, 1 merge(s) refused" in out
    assert "1 authority conflict(s) (wikidata 1), 0 discharged as corroborated" in out


def test_cmd_stats_shows_person_dedup_counts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _ingest_varied_people(db_url)
    cmd_dedupe_persons(_ns(database_url=db_url))
    capsys.readouterr()  # drop dedupe output

    assert cmd_stats(_ns(database_url=db_url, bucket_path=str(tmp_path / "bucket"))) == 0
    out = capsys.readouterr().out
    assert "person duplicates linked: 1" in out
    assert "person matches to review: 1" in out


def test_cmd_dedupe_persons_reset_lets_the_pass_re_decide(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """#173's links are already in the database and the pass skips decided
    pairs, so re-running it needs --reset to have any effect."""
    db_url = f"sqlite:///{tmp_path}/test.db"
    _ingest_varied_people(db_url)
    cmd_dedupe_persons(_ns(database_url=db_url))
    capsys.readouterr()

    assert cmd_dedupe_persons(_ns(database_url=db_url)) == 0
    assert "auto-linked 0" in capsys.readouterr().out  # nothing left to decide

    assert cmd_dedupe_persons(_ns(database_url=db_url, reset=True)) == 0
    out = capsys.readouterr().out
    assert "reset 2 machine match(es)" in out
    assert "auto-linked 1" in out


@pytest.mark.parametrize("reset", [False, True])
def test_cmd_dedupe_persons_dry_run_shows_decisions_and_changes_nothing(
    reset: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _ingest_varied_people(db_url)
    if reset:
        cmd_dedupe_persons(_ns(database_url=db_url))
    before = (tmp_path / "test.db").read_bytes()
    capsys.readouterr()

    assert cmd_dedupe_persons(_ns(database_url=db_url, reset=reset, dry_run=True, sample=1)) == 0

    out = capsys.readouterr().out
    assert "auto-linked 1" in out
    assert "1  auto_linked" in out
    assert "1  needs_review" in out
    assert "1 of 2 decision(s), at random:" in out
    assert "dry run: nothing was changed" in out
    assert (tmp_path / "test.db").read_bytes() == before


def test_cmd_dedupe_persons_dry_run_without_new_decisions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _ingest_varied_people(db_url)
    cmd_dedupe_persons(_ns(database_url=db_url))
    before = (tmp_path / "test.db").read_bytes()
    capsys.readouterr()

    assert cmd_dedupe_persons(_ns(database_url=db_url, dry_run=True)) == 0
    assert "at random" not in capsys.readouterr().out
    assert cmd_dedupe_persons(_ns(database_url=db_url, dry_run=True, recluster_only=True)) == 0
    assert "dry run: nothing was changed" in capsys.readouterr().out
    assert (tmp_path / "test.db").read_bytes() == before


def test_cmd_dedupe_persons_that_fails_after_a_reset_keeps_the_old_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _ingest_varied_people(db_url)
    cmd_dedupe_persons(_ns(database_url=db_url))

    def broken(_session: Session) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("composer_cli.person_cmds.dedupe_persons", broken)
    with pytest.raises(RuntimeError, match="boom"):
        cmd_dedupe_persons(_ns(database_url=db_url, reset=True))

    with init_db(get_engine(db_url))() as session:
        assert session.scalar(select(func.count(PersonMatch.id))) == 2
        linked = select(func.count(Entity.id)).where(Entity.canonical_entity_id.is_not(None))
        assert session.scalar(linked) == 1


def _ingest_labellable_people(db_url: str) -> None:
    """People the automatic labeller can judge: J.S. Bach's dates are backed by
    two sources (a match), and J.C. Bach was born a generation later (not)."""
    dates = (SourceClaim("born_on", value="1685"), SourceClaim("died_on", value="1750"))
    factory = init_db(get_engine(db_url))
    with factory() as session:
        ingest_source(
            session,
            FakeSource(
                records=(
                    person("Bach, J.S.", *dates),
                    person("Bach, Johann Sebastian", *dates),
                    person("Bach, Johann Christian", SourceClaim("born_on", value="1735")),
                    *(person(f"Smith, Filler{i}") for i in range(10)),
                ),
                name="first",
            ),
        )
        ingest_source(session, FakeSource(records=(person("Bach, J.S.", *dates),), name="second"))


@pytest.fixture
def small_u_sample(monkeypatch: pytest.MonkeyPatch) -> None:
    # The shipped three-million-pair sample is sized for the real corpus.
    monkeypatch.setattr(
        training, "sample_non_match_levels", functools.partial(sample_non_match_levels, pairs=5_000)
    )


@pytest.mark.usefixtures("small_u_sample")
def test_cmd_person_train_writes_the_model_and_the_dataset(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _ingest_labellable_people(db_url)
    model_path, dataset_path = tmp_path / "model.json", tmp_path / "pairs.jsonl.gz"

    args = _ns(database_url=db_url, model_out=str(model_path), dataset_out=str(dataset_path))
    assert cmd_person_train(args) == 0

    model = LinkageModel.load(model_path)
    assert 0.0 < model.prior <= 0.5
    rows = read_dataset(dataset_path)
    assert {row.provenance for row in rows} == {"dates_corroborated", "year_conflict"}
    out = capsys.readouterr().out
    assert f"wrote {model_path} (prior {model.prior:.5f})" in out
    assert f"wrote {dataset_path} ({len(rows)} labelled pairs)" in out
    assert "given:" in out


@pytest.mark.usefixtures("small_u_sample")
def test_cmd_person_train_writes_no_dataset_unless_asked(tmp_path: Path) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _ingest_labellable_people(db_url)

    assert (
        cmd_person_train(_ns(database_url=db_url, model_out=str(tmp_path / "m.json"), dataset_out=None)) == 0
    )
    assert sorted(p.name for p in tmp_path.iterdir()) == ["m.json", "test.db"]


def test_cmd_person_eval_reports_the_model_with_and_without_dates(
    capsys: pytest.CaptureFixture[str],
) -> None:
    dataset = REPO_ROOT / "packages/composer-warehouse/tests/data/person_eval_pairs.jsonl.gz"
    assert cmd_person_eval(_ns(dataset=str(dataset), threshold=AUTO_THRESHOLD, all=False)) == 0
    out = capsys.readouterr().out
    assert "held-out test split" in out
    assert f"fellegi-sunter @ {AUTO_THRESHOLD}" in out
    assert f"fellegi-sunter (names only) @ {AUTO_THRESHOLD}" in out


def test_cmd_person_review_lists_and_accepts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _ingest_varied_people(db_url)
    cmd_dedupe_persons(_ns(database_url=db_url))

    assert cmd_person_review(_ns(database_url=db_url, limit=20, accept=None, reject=None)) == 0
    assert "Beethoven" in capsys.readouterr().out

    factory = init_db(get_engine(db_url))
    with factory() as session:
        match = session.scalars(select(PersonMatch).where(PersonMatch.status == "needs_review")).one()
        match_id, dup_id = match.id, match.entity_id

    assert cmd_person_review(_ns(database_url=db_url, limit=20, accept=match_id, reject=None)) == 0

    with factory() as session:
        accepted = session.get(PersonMatch, match_id)
        assert accepted is not None and accepted.status == "accepted"
        dup = session.get(Entity, dup_id)
        assert dup is not None and dup.canonical_entity_id is not None


def test_cmd_person_review_reject(tmp_path: Path) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _ingest_varied_people(db_url)
    cmd_dedupe_persons(_ns(database_url=db_url))

    factory = init_db(get_engine(db_url))
    with factory() as session:
        match_id = session.scalar(select(PersonMatch.id).where(PersonMatch.status == "needs_review"))

    assert cmd_person_review(_ns(database_url=db_url, limit=20, accept=None, reject=match_id)) == 0
    with factory() as session:
        rejected = session.get(PersonMatch, match_id)
        assert rejected is not None and rejected.status == "rejected"
        assert (
            session.scalar(select(func.count(Entity.id)).where(Entity.canonical_entity_id.is_not(None))) == 1
        )  # only the auto-linked Bach pair, not the rejected one


# ---------------------------------------------------------------------------
# genres / link-genres
# ---------------------------------------------------------------------------


def _seed_genres(db_url: str) -> None:
    with init_db(get_engine(db_url))() as session:
        ingest_source(
            session,
            FakeSource(
                records=(
                    genre("Q215", "waltz", ("Q316930", "dance music")),
                    genre("Q316930", "dance music"),
                    genre("Q50", "sardana"),
                    genre("Q9734", "symphony", form=True),
                ),
                name="wikidata_genres",
            ),
        )
        ingest_source(
            session,
            FakeSource(
                records=(
                    person(
                        "Serra, Joaquim",
                        SourceClaim("has_genre", "genre", "sardana", object_wikidata_id="Q50"),
                        SourceClaim("has_genre", "genre", "Waltz"),
                        SourceClaim("has_genre", "genre", "symphony", object_wikidata_id="Q9734"),
                    ),
                )
            ),
        )


def test_cmd_genres_reports_the_orphan_count(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _seed_genres(db_url)

    assert cmd_link_genres(_ns(database_url=db_url)) == 0
    assert "linked 1 label-only" in capsys.readouterr().out

    assert cmd_genres(_ns(database_url=db_url, kind="genre", limit=5)) == 0
    out = capsys.readouterr().out
    assert "genres: 5" in out
    assert "label only             1 (1 linked to a QID one)" in out
    assert "orphans                1 (no subclass_of path to a top-level genre)" in out
    assert "1  sardana (Q50)" in out
    assert "musical forms          1 (no path either, counted apart from the orphans)" in out
    assert "most-used musical forms:\n         1  symphony (Q9734)" in out
    assert "person tags reached    1 of 3 (33%)" in out
    assert "movements" not in out


def test_main_routes_to_genres_for_both_kinds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _seed_genres(db_url)
    monkeypatch.setattr(sys, "argv", ["composer-ingest", "--database-url", db_url, "genres"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "genres: 5" in out
    assert "movements: 0" in out


# ---------------------------------------------------------------------------
# cmd_anchor_ensembles / cmd_ensembles
# ---------------------------------------------------------------------------


def _seed_ensembles(db_url: str) -> None:
    factory = init_db(get_engine(db_url))
    with factory() as session:
        ingest_source(
            session,
            FakeSource(
                records=(
                    ensemble(
                        "Vienna Philharmonic",
                        SourceClaim("also_known_as", value="Wiener Philharmoniker"),
                        external_id="Q900001",
                        url="https://www.wikidata.org/wiki/Q900001",
                    ),
                ),
                name="wikidata_ensembles",
            ),
        )
        ingest_source(
            session,
            FakeSource(
                records=(
                    ensemble("Wiener Philharmoniker", external_id="r:1"),
                    ensemble("Junge Philharmonie Wien", external_id="r:2"),
                ),
                name="imslp_recordings",
            ),
        )


def test_cmd_anchor_ensembles_prints_its_stats(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _seed_ensembles(db_url)

    assert cmd_anchor_ensembles(_ns(database_url=db_url)) == 0
    out = capsys.readouterr().out
    assert "anchored 1 ensemble spellings onto 1 Wikidata ensembles" in out
    assert "unanchored                     1" in out

    with init_db(get_engine(db_url))() as session:
        spelling = session.scalars(select(Entity).where(Entity.label == "Wiener Philharmoniker")).one()
        assert spelling.canonical_entity_id is not None


def test_cmd_ensembles_lists_the_unanchored(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    _seed_ensembles(db_url)
    cmd_anchor_ensembles(_ns(database_url=db_url))
    capsys.readouterr()

    assert cmd_ensembles(_ns(database_url=db_url, unanchored=True, limit=10)) == 0
    out = capsys.readouterr().out
    assert "Junge Philharmonie Wien  [unanchored]" in out
    assert "Wiener Philharmoniker" not in out
    assert "1 ensemble(s) unanchored" in out

    assert cmd_ensembles(_ns(database_url=db_url, unanchored=False, limit=10)) == 0
    out = capsys.readouterr().out
    assert "Wiener Philharmoniker  [→ Vienna Philharmonic]" in out
    assert "Vienna Philharmonic  [Q900001]" in out


# ---------------------------------------------------------------------------
# cmd_derive_concerts
# ---------------------------------------------------------------------------


def test_cmd_derive_concerts_builds_concert_tables(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    factory = init_db(get_engine(db_url))
    with factory() as session:
        # a real performance-source name: concert derivation is per-source
        ingest_source(
            session,
            FakeSource(
                records=(
                    perf_mention(
                        "perf:1-1",
                        "Ein Heldenleben",
                        "Richard Strauss",
                        {"concert_id": "1", "date": "1985-03-01", "conductors": ["Karajan, Herbert von"]},
                    ),
                    person("Karajan, Herbert von"),
                ),
                name="berlinphil",
                base_url="https://bp.example",
            ),
        )

    assert cmd_derive_concerts(_ns(database_url=db_url)) == 0
    out = capsys.readouterr().out
    assert "derived 1 concerts" in out
    assert "participant links      1" in out

    with factory() as session:
        concert = session.scalars(select(Concert)).one()
        assert concert.date == "1985-03-01"


def test_cmd_derive_recordings_builds_recording_tables(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    factory = init_db(get_engine(db_url))
    payload: dict[str, object] = {
        "_source": "llm",
        "_kind": "recording",
        "record_key": "https://dg.example/album",
        "title": "Beethoven: Symphony No. 9",
        "artists": [{"name": "Simon Rattle", "role": "conductor", "discipline": None}],
    }
    records = (perf_mention("w0", "Symphony No. 9", "Beethoven", payload), person("Simon Rattle"))
    with factory() as session:
        ingest_source(session, FakeSource(records=records, name="deutschegrammophon"))

    assert cmd_derive_recordings(_ns(database_url=db_url)) == 0
    out = capsys.readouterr().out
    assert "derived 1 recordings" in out
    assert "participant links      1" in out

    with factory() as session:
        assert session.scalars(select(Recording)).one().title == "Beethoven: Symphony No. 9"


def test_cmd_performer_names_writes_the_credited_names(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_url, out = f"sqlite:///{tmp_path}/test.db", tmp_path / "names.txt"
    factory = init_db(get_engine(db_url))
    args = _ns(database_url=db_url, out=str(out))
    assert cmd_performer_names(args) == 1
    assert "no credited performers" in capsys.readouterr().out
    assert not out.exists()

    payload = {"concert_id": "1", "date": "1985-03-01", "conductors": ["Karajan, Herbert von"]}
    records = (
        perf_mention("perf:1-1", "Ein Heldenleben", "Richard Strauss", payload),
        person("Karajan, Herbert von"),
        person("Nobody Credited"),
    )
    with factory() as session:
        ingest_source(session, FakeSource(records=records, name="berlinphil", base_url="https://bp.example"))
        derive_concerts(session)
        session.commit()
    assert cmd_performer_names(args) == 0
    assert out.read_text() == "Herbert von Karajan\n"
    assert "wrote 1 names" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# cmd_fetch / cmd_load
# ---------------------------------------------------------------------------


def test_cmd_fetch_then_load_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from composer_scrapers import REGISTRY

    db_url = f"sqlite:///{tmp_path}/test.db"
    bucket_path = str(tmp_path / "bucket")
    fake = FakeSource(records=(person("Bach, Johann Sebastian"),), name="fake")
    fake.skipped = ["page 7", "page 9"]
    monkeypatch.setitem(REGISTRY, "fake", fake)

    rc = cmd_fetch(_ns(source="fake", max_pages=None, bucket_path=bucket_path))
    assert rc == 0
    assert "skipped 2 page(s) that kept failing, page 7 first" in capsys.readouterr().out
    ndjson_files = list((tmp_path / "bucket" / "fake").glob("*/records.ndjson"))
    assert len(ndjson_files) == 1  # raw snapshot on disk before anything touches the DB
    manifest = json.loads((ndjson_files[0].parent / "manifest.json").read_text())
    assert manifest["status"] == "completed"
    assert manifest["record_count"] == 1

    rc = cmd_load(_ns(database_url=db_url, source="fake", run_id=None, bucket_path=bucket_path))
    assert rc == 0
    factory = init_db(get_engine(db_url))
    with factory() as session:
        entity = session.scalars(select(Entity).where(Entity.kind == "person")).one()
        assert entity.label == "Johann Sebastian Bach"


def test_cmd_fetch_returns_1_on_source_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from composer_scrapers import REGISTRY

    fake = FakeSource(records=(person("Mozart"), person("Haydn")), name="fake", fail_after=1)
    monkeypatch.setitem(REGISTRY, "fake", fake)

    rc = cmd_fetch(_ns(source="fake", max_pages=None, bucket_path=str(tmp_path / "bucket")))
    assert rc == 1
    # the crash is recorded on disk, so the snapshot can never be mistaken for complete
    manifests = list((tmp_path / "bucket" / "fake").glob("*/manifest.json"))
    assert len(manifests) == 1
    manifest = json.loads(manifests[0].read_text())
    assert manifest["status"] == "failed"
    assert "source exploded" in manifest["error"]


def test_cmd_load_default_unions_all_loadable_runs_including_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from composer_scrapers import REGISTRY

    db_url = f"sqlite:///{tmp_path}/test.db"
    bucket_path = str(tmp_path / "bucket")
    good = FakeSource(records=(person("Bach, Johann Sebastian"),), name="fake")
    monkeypatch.setitem(REGISTRY, "fake", good)
    assert cmd_fetch(_ns(source="fake", max_pages=None, bucket_path=bucket_path)) == 0

    # a later fetch crashes after flushing one record -> failed manifest, but
    # that record is still on disk and must still be picked up by default
    bad = FakeSource(records=(person("Mozart"), person("Haydn")), name="fake", fail_after=1)
    monkeypatch.setitem(REGISTRY, "fake", bad)
    assert cmd_fetch(_ns(source="fake", max_pages=None, bucket_path=bucket_path)) == 1
    monkeypatch.setitem(REGISTRY, "fake", good)

    rc = cmd_load(_ns(database_url=db_url, source="fake", run_id=None, bucket_path=bucket_path))
    assert rc == 0
    factory = init_db(get_engine(db_url))
    with factory() as session:
        labels = session.scalars(select(Entity.label).where(Entity.kind == "person")).all()
        # the completed run's record, plus what the crashed run flushed before it crashed
        assert set(labels) == {"Johann Sebastian Bach", "Mozart"}


def test_cmd_load_default_unions_unique_records_across_completed_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record that only ever appears in an older run must still land in the
    DB, and a record seen again by external_id in a later run must not be
    duplicated."""
    from composer_scrapers import REGISTRY

    db_url = f"sqlite:///{tmp_path}/test.db"
    bucket_path = str(tmp_path / "bucket")

    # run 1: two records, one of which (Bach) drops out of every later run
    monkeypatch.setitem(
        REGISTRY,
        "fake",
        FakeSource(
            records=(
                person("Bach, Johann Sebastian", external_id="bach"),
                person("Mozart", external_id="mozart"),
            ),
            name="fake",
        ),
    )
    assert cmd_fetch(_ns(source="fake", max_pages=None, bucket_path=bucket_path)) == 0

    # run 2: Mozart is re-sighted (same external_id) alongside a genuinely new record
    monkeypatch.setitem(
        REGISTRY,
        "fake",
        FakeSource(
            records=(
                person("Mozart", external_id="mozart"),
                person("Haydn", external_id="haydn"),
            ),
            name="fake",
        ),
    )
    assert cmd_fetch(_ns(source="fake", max_pages=None, bucket_path=bucket_path)) == 0

    rc = cmd_load(_ns(database_url=db_url, source="fake", run_id=None, bucket_path=bucket_path))
    assert rc == 0
    factory = init_db(get_engine(db_url))
    with factory() as session:
        labels = set(session.scalars(select(Entity.label).where(Entity.kind == "person")).all())
        # Bach only ever appeared in run 1, but is still present
        assert labels == {"Johann Sebastian Bach", "Mozart", "Haydn"}
        # Mozart's external_id was seen in both runs -> one record, not two
        assert session.scalar(select(func.count()).select_from(EntityRecord)) == 3


def test_cmd_load_returns_1_without_fetched_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from composer_scrapers import REGISTRY

    monkeypatch.setitem(REGISTRY, "fake", FakeSource(records=(), name="fake"))
    rc = cmd_load(
        _ns(
            database_url=f"sqlite:///{tmp_path}/test.db",
            source="fake",
            run_id=None,
            bucket_path=str(tmp_path / "bucket"),
        )
    )
    assert rc == 1


# ---------------------------------------------------------------------------
# cmd_rebuild_silver
# ---------------------------------------------------------------------------


def test_cmd_rebuild_silver_replays_bucket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from composer_scrapers import REGISTRY

    db_url = f"sqlite:///{tmp_path}/test.db"
    bucket_path = str(tmp_path / "bucket")
    fake = FakeSource(records=(person("Bach, Johann Sebastian"),), name="fake")
    monkeypatch.setitem(REGISTRY, "fake", fake)
    assert cmd_fetch(_ns(source="fake", max_pages=None, bucket_path=bucket_path)) == 0

    rc = cmd_rebuild_silver(_ns(database_url=db_url, bucket_path=bucket_path))
    assert rc == 0
    out = capsys.readouterr().out
    assert "silver rebuilt from the bucket" in out
    assert "sources replayed" in out

    factory = init_db(get_engine(db_url))
    with factory() as session:
        entity = session.scalars(select(Entity).where(Entity.kind == "person")).one()
        assert entity.label == "Johann Sebastian Bach"


def test_cmd_rebuild_silver_replays_every_bucket_source_with_production_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rebuild's source list is the bucket's, resolved through the real lookup.

    Regression for #182: it used to be ``composer_scrapers.REGISTRY``, so bucket
    sources without an adapter were skipped. Only the scraper here is
    registered; the orphan must be replayed anyway.
    """
    from composer_bronze.bucket import LocalBucket
    from composer_bronze.scraper import Scraper
    from composer_models import Source
    from composer_scrapers import REGISTRY

    db_url = f"sqlite:///{tmp_path}/test.db"
    bucket_path = str(tmp_path / "bucket")
    bucket = LocalBucket(bucket_path)
    scraped = FakeSource(records=(person("Bach, Johann Sebastian"),), name="fake")
    monkeypatch.setitem(REGISTRY, "fake", scraped)
    # an orphan: data in the bucket, adapter long gone
    orphan = FakeSource(records=(person("Hogwood, Christopher"),), name="ghost")
    for source in (scraped, orphan):
        Scraper(source).fetch_to_bucket(bucket)

    assert cmd_rebuild_silver(_ns(database_url=db_url, bucket_path=bucket_path)) == 0

    factory = init_db(get_engine(db_url))
    with factory() as session:
        rows = session.execute(select(Source.name, Source.base_url)).all()
    base_urls = {name: base_url for name, base_url in rows}
    assert base_urls == {
        "fake": scraped.base_url,
        "ghost": "",
    }


def test_cmd_rebuild_silver_refuses_an_empty_bucket_and_keeps_silver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#192: a bucket path that isn't there must not swap an empty database in."""
    from composer_scrapers import REGISTRY

    db_path = tmp_path / "test.db"
    manifest_path = Path(f"{db_path}.manifest.json")
    db_url = f"sqlite:///{db_path}"
    bucket_path = str(tmp_path / "bucket")
    monkeypatch.setitem(
        REGISTRY, "fake", FakeSource(records=(person("Bach, Johann Sebastian"),), name="fake")
    )
    assert cmd_fetch(_ns(source="fake", max_pages=None, bucket_path=bucket_path)) == 0
    assert cmd_rebuild_silver(_ns(database_url=db_url, bucket_path=bucket_path)) == 0
    database_before, manifest_before = db_path.read_bytes(), manifest_path.read_bytes()
    capsys.readouterr()

    rc = cmd_rebuild_silver(_ns(database_url=db_url, bucket_path=str(tmp_path / "not-a-bucket")))

    assert rc == 1
    out = capsys.readouterr().out
    assert "refusing to rebuild silver" in out
    assert str(tmp_path / "not-a-bucket") in out
    assert db_path.read_bytes() == database_before
    assert manifest_path.read_bytes() == manifest_before


def test_cmd_rebuild_silver_rejects_a_url_with_nothing_to_swap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cmd_rebuild_silver(
        _ns(database_url="sqlite://", bucket_path=str(tmp_path / "bucket"))  # in-memory
    )
    assert rc == 1
    assert "Postgres" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# cmd_claims
# ---------------------------------------------------------------------------


def test_cmd_claims_prints_entity_and_claims(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    factory = init_db(get_engine(db_url))
    with factory() as session:
        ingest_source(
            session,
            FakeSource(
                records=(person("Bach, Johann Sebastian", SourceClaim("born_on", value="1685-03-21")),)
            ),
        )

    rc = cmd_claims(_ns(database_url=db_url, name="Bach", kind=None, predicate=None, source=None, limit=10))
    assert rc == 0
    out = capsys.readouterr().out
    assert "Johann Sebastian Bach" in out
    assert "born_on" in out
    assert "1685-03-21" in out


def test_cmd_claims_returns_1_for_unknown_name(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    init_db(get_engine(db_url))

    rc = cmd_claims(_ns(database_url=db_url, name="Nobody", kind=None, predicate=None, source=None, limit=10))
    assert rc == 1
    assert "no entity" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# cmd_runs
# ---------------------------------------------------------------------------


def test_cmd_runs_empty_database(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    init_db(get_engine(db_url))

    rc = cmd_runs(_ns(database_url=db_url, limit=20))
    assert rc == 0
    assert "no ingest runs" in capsys.readouterr().out


def test_cmd_runs_shows_run_log(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    factory = init_db(get_engine(db_url))
    with factory() as session:
        ingest_source(session, FakeSource(records=(person("Haydn, Joseph"),), name="wikidata"))

    rc = cmd_runs(_ns(database_url=db_url, limit=20))
    assert rc == 0
    out = capsys.readouterr().out
    assert "wikidata" in out
    assert "completed" in out
    assert "took" in out
    assert re.search(r"completed\s+\S+ \S+\s+\d+\.\ds", out)  # how long the run took
    assert "unconfirmed" not in out


def test_cmd_runs_reports_rows_only_failed_runs_saw(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    factory = init_db(get_engine(db_url))
    records = (person("Haydn, Joseph"), person("Bach, Johann Sebastian"))
    with factory() as session:
        ingest_source(session, FakeSource(records=records, name="wikidata", fail_after=1))

    rc = cmd_runs(_ns(database_url=db_url, limit=20))
    assert rc == 0
    out = capsys.readouterr().out
    assert "unconfirmed rows" in out
    assert re.search(r"wikidata\s+1 records\s+0 mentions", out)


# ---------------------------------------------------------------------------
# main() argument parsing
# ---------------------------------------------------------------------------


def test_verbose_means_debug_everywhere() -> None:
    """``-v`` turns the root logger up rather than only our packages, so
    third-party output is there when a fetch misbehaves."""
    assert _log_level(_ns(verbose=True, log_level=None)) == logging.DEBUG


def test_the_neo4j_driver_stays_at_warning_unless_verbose(monkeypatch: pytest.MonkeyPatch) -> None:
    """At ``LOG_LEVEL=DEBUG`` the driver's pool chatter filled 1.3 GB per
    ``export-neo4j``; ``-v`` still lets it through."""
    neo4j_logger = logging.getLogger("neo4j")
    monkeypatch.setattr(neo4j_logger, "level", logging.NOTSET)
    _quiet_noisy_loggers(_ns(verbose=False, log_level="debug"))
    assert neo4j_logger.level == logging.WARNING
    monkeypatch.setattr(neo4j_logger, "level", logging.NOTSET)
    _quiet_noisy_loggers(_ns(verbose=True, log_level=None))
    assert neo4j_logger.level == logging.NOTSET


def test_log_level_flag_overrides_the_configured_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from composer_config import settings

    monkeypatch.setattr(settings, "log_level", "INFO")
    assert _log_level(_ns(verbose=False, log_level="warning")) == logging.WARNING


def test_log_level_falls_back_to_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    from composer_config import settings

    monkeypatch.setattr(settings, "log_level", "DEBUG")
    assert _log_level(_ns(verbose=False, log_level=None)) == logging.DEBUG


def test_an_unparseable_log_level_setting_does_not_break_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from composer_config import settings

    monkeypatch.setattr(settings, "log_level", "chatty")
    assert _log_level(_ns(verbose=False, log_level=None)) == logging.INFO


def test_main_exits_nonzero_without_subcommand(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["composer-ingest"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code != 0


def test_main_routes_to_stats_subcommand(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    init_db(get_engine(db_url))
    monkeypatch.setattr(sys, "argv", ["composer-ingest", "--database-url", db_url, "stats"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0


def test_main_routes_to_claims_subcommand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    factory = init_db(get_engine(db_url))
    with factory() as session:
        bach = person("Bach, J.S.", SourceClaim("born_on", value="1685"))
        ingest_source(session, FakeSource(records=(bach,)))

    monkeypatch.setattr(sys, "argv", ["composer-ingest", "--database-url", db_url, "claims", "Bach"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    assert "born_on" in capsys.readouterr().out


def test_main_routes_to_runs_subcommand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_url = f"sqlite:///{tmp_path}/test.db"
    factory = init_db(get_engine(db_url))
    with factory() as session:
        ingest_source(session, FakeSource(records=(person("Beethoven"),), name="wikidata"))

    monkeypatch.setattr(sys, "argv", ["composer-ingest", "--database-url", db_url, "runs"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    assert "wikidata" in capsys.readouterr().out


def test_the_database_url_defaults_to_the_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from composer_config import settings

    db_path = tmp_path / "env.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{db_path}")
    monkeypatch.setattr(sys, "argv", ["composer-ingest", "stats"])  # no --database-url
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    assert db_path.exists()


def test_fetch_options_come_from_the_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from composer_cli.from_settings import fetch_options
    from composer_config import settings

    monkeypatch.setattr(settings, "scraper_contact_email", "someone@example.org")
    monkeypatch.setattr(settings, "page_cache_path", str(tmp_path / "pages.db"))
    monkeypatch.setattr(settings, "performer_names_path", str(tmp_path / "names.txt"))
    monkeypatch.setattr(settings, "wikidata_sparql_url", "https://query-next.example/sparql")
    options = fetch_options()
    assert options.wikidata_sparql_url == "https://query-next.example/sparql"
    assert options.contact_email == "someone@example.org"
    assert options.page_cache_path == tmp_path / "pages.db"
    assert options.performer_names_path == tmp_path / "names.txt"

    monkeypatch.setattr(settings, "page_cache_enabled", False)
    assert fetch_options().page_cache_path is None


def test_promote_cli_passes_thresholds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from composer_cli import ingest_cmds
    from composer_gold import PromoteConfig, PromoteStats

    captured: list[PromoteConfig] = []

    timed: list[str] = []

    def fake_promote(
        session: object, gold: BuildTarget, config: PromoteConfig, phases: Phases | None = None
    ) -> PromoteStats:
        captured.append(config)
        timed.extend(phases.seconds if phases is not None else [])
        return PromoteStats()

    monkeypatch.setattr(ingest_cmds, "promote", fake_promote)
    db_url = f"sqlite:///{tmp_path}/silver.db"
    init_db(get_engine(db_url))  # empty silver: derive_* and promote run over it
    rule1_config_path = tmp_path / "rule1_config.json"
    rule1_config_path.write_text(json.dumps({"persons": {"min_concert_appearances": 2}}))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "composer-ingest",
            "--database-url",
            db_url,
            "promote",
            "--gold-url",
            f"sqlite:///{tmp_path / 'gold.db'}",
            "--min-referrers",
            "3",
            "--rule1-config",
            str(rule1_config_path),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    assert captured[0].min_referrers == 3
    assert captured[0].rule1.persons.min_concert_appearances == 2
    assert "derived.concerts" in timed  # refresh_derived's passes reach promote's manifest


def test_promote_compares_quality_with_the_gold_it_replaces(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from composer_cli.ingest_cmds import cmd_promote
    from composer_gold import DEFAULT_RULE1_CONFIG_PATH

    gold_path = tmp_path / "gold.db"
    args = argparse.Namespace(
        database_url=f"sqlite:///{tmp_path / 'silver.db'}",
        gold_url=f"sqlite:///{gold_path}",
        rule1_config=DEFAULT_RULE1_CONFIG_PATH,
        min_referrers=1,
        drop_unevidenced_persons=False,
        collapse_duplicates=True,
        prune_unreferenced=True,
    )

    def add(label: str, *claims: SourceClaim) -> None:
        with init_db(get_engine(args.database_url))() as session:
            ingest_source(session, FakeSource((person(label, *claims),), name=label))

    add("Gustav Mahler", SourceClaim("born_on", value="1860"))
    assert cmd_promote(args) == 0
    out = capsys.readouterr().out
    assert "no earlier gold to compare with" in out
    assert "make graph" in out  # what fills the connections a promote empties

    assert cmd_promote(args) == 0
    assert "nothing got worse" in capsys.readouterr().out

    add("Leonard Bernstein")
    assert cmd_promote(args) == 0  # reported, not failed: the new gold is live
    out = capsys.readouterr().out
    (line,) = [line for line in out.splitlines() if line.startswith("people without a birth date")]
    assert "1 (50.0%)" in line and "0 (0.0%)" in line and line.endswith("WORSE")
    assert "1 check(s) got worse" in out

    gold_path.write_bytes(b"")  # a gold without tables, as an older schema would lack some
    assert cmd_promote(args) == 0
    assert "no earlier gold to compare with" in capsys.readouterr().out


def _gold_with_one_concert(gold_path: Path) -> None:
    """A gold database holding one conductor, one composer and the concert
    linking them — enough for the export to have something to draw."""
    factory = init_db(get_engine(f"sqlite:///{gold_path}"))
    with factory() as session:
        ingest_source(
            session,
            FakeSource(
                records=(
                    perf_mention(
                        "perf:1",
                        "Symphony No. 5, Op. 67",
                        "Beethoven, Ludwig van",
                        {
                            "_source": "llm",
                            "concert_key": "c1",
                            "date": "1929-06-30",
                            "conductors": ["Beinum, Eduard van"],
                        },
                    ),
                    person("Beinum, Eduard van", external_id="a:beinum"),
                ),
                name="archive",
            ),
        )
        derive_concerts(session)
        session.commit()


def test_cmd_export_kumu_writes_a_blueprint(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    gold_path = tmp_path / "gold.db"
    _gold_with_one_concert(gold_path)
    out = tmp_path / "kumu.json"

    rc = cmd_export_kumu(
        _ns(
            gold_url=f"sqlite:///{gold_path}",
            output=str(out),
            limit=500,
            min_weight=1,
            performances=True,
            claims=True,
        )
    )

    assert rc == 0
    blueprint = json.loads(out.read_text())
    labels = {element["label"] for element in blueprint["elements"]}
    assert labels == {"Eduard van Beinum", "Ludwig van Beethoven"}
    assert blueprint["connections"][0]["type"] == "performed"
    assert "kumu blueprint written to" in capsys.readouterr().out


def test_cmd_export_kumu_returns_1_without_a_gold_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A typo in --gold-url must not leave an empty database behind."""
    missing = tmp_path / "nope.db"
    rc = cmd_export_kumu(
        _ns(
            gold_url=f"sqlite:///{missing}",
            output=str(tmp_path / "kumu.json"),
            limit=500,
            min_weight=1,
            performances=True,
            claims=True,
        )
    )
    assert rc == 1
    assert "no gold database" in capsys.readouterr().out
    assert not missing.exists()


def test_main_routes_to_export_kumu_subcommand(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gold_path = tmp_path / "gold.db"
    _gold_with_one_concert(gold_path)
    out = tmp_path / "kumu.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "composer-ingest",
            "export-kumu",
            "--gold-url",
            f"sqlite:///{gold_path}",
            "-o",
            str(out),
            "--min-weight",
            "2",
            "--no-claims",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    # One performance backs the pairing, so --min-weight 2 empties the map.
    assert json.loads(out.read_text()) == {"elements": [], "connections": []}


def test_cmd_dedupe_persons_recluster_only_rebuilds_links_without_scoring(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The migration path for a database whose links predate the clustering
    step: the verdicts are already in ``person_matches``, so the partition can
    be rebuilt from them without re-scoring anything."""
    db_url = f"sqlite:///{tmp_path}/test.db"
    _ingest_varied_people(db_url)
    cmd_dedupe_persons(_ns(database_url=db_url))
    capsys.readouterr()

    factory = init_db(get_engine(db_url))
    with factory() as session:
        for entity in session.scalars(select(Entity).where(Entity.kind == "person")):
            entity.canonical_entity_id = None
        session.commit()

    assert cmd_dedupe_persons(_ns(database_url=db_url, recluster_only=True)) == 0
    assert "1 cluster(s), 2 member(s), largest 2, 0 merge(s) refused" in capsys.readouterr().out
    with factory() as session:
        linked = session.scalars(
            select(Entity).where(Entity.kind == "person", Entity.canonical_entity_id.is_not(None))
        ).all()
        assert [e.label for e in linked] == ["J.S. Bach"]


@pytest.mark.parametrize("command", ["load", "process"])
def test_main_routes_load_and_its_old_name(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from composer_scrapers import REGISTRY

    monkeypatch.setitem(REGISTRY, "fake", FakeSource(records=(), name="fake"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "composer-ingest",
            "--database-url",
            f"sqlite:///{tmp_path}/test.db",
            command,
            "fake",
            "--bucket-path",
            str(tmp_path),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1  # routed to load, which finds no runs to load
    assert "no loadable snapshots found for source 'fake'" in capsys.readouterr().out


def _fetch_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Fetch a fake source twice into a bucket, the second time with a new
    version of one record and without the other; returns the bucket path."""
    from composer_scrapers import REGISTRY

    bucket_path = str(tmp_path / "bucket")
    for records in (
        (person("Bach, Johann Sebastian", external_id="p1"), person("Purcell, Henry", external_id="p2")),
        (person("Bach, J. S.", external_id="p1"),),
    ):
        monkeypatch.setitem(REGISTRY, "fake", FakeSource(records=records, name="fake"))
        assert cmd_fetch(_ns(source="fake", max_pages=None, bucket_path=bucket_path)) == 0
    return bucket_path


def test_cmd_compact_merges_a_sources_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from composer_bronze.bucket import LocalBucket

    bucket_path = _fetch_twice(tmp_path, monkeypatch)

    assert cmd_compact(_ns(source="fake", all=False, dry_run=False, bucket_path=bucket_path)) == 0

    out = capsys.readouterr().out
    assert "fake: 2 runs → 1, 3 records → 2" in out
    (run_id,) = LocalBucket(bucket_path).list_runs("fake")
    names = [r["name"] for r in LocalBucket(bucket_path).read_records("fake", run_id)]
    assert names == ["Purcell, Henry", "Bach, J. S."]


def test_cmd_compact_dry_run_and_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from composer_bronze.bucket import LocalBucket

    bucket_path = _fetch_twice(tmp_path, monkeypatch)

    assert cmd_compact(_ns(source=None, all=True, dry_run=True, bucket_path=bucket_path)) == 0

    assert "dry run: 1 source(s) to compact" in capsys.readouterr().out
    assert len(LocalBucket(bucket_path).list_runs("fake")) == 2


def test_cmd_compact_reports_sources_with_nothing_to_do(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from composer_bronze.bucket import LocalBucket, SnapshotManifest

    bucket = LocalBucket(tmp_path)
    bucket.write_records("one", "run-1", [{"_type": "entity", "id": "a"}])
    bucket.write_records("pages", "run-1", [{"_type": "crawl"}])
    bucket.write_manifest(SnapshotManifest.start("pages", "run-2").failed("nothing fetched"))

    assert cmd_compact(_ns(source=None, all=True, dry_run=False, bucket_path=str(tmp_path))) == 0

    out = capsys.readouterr().out
    assert "one: already compact (1 records)" in out
    assert "pages: no loadable runs, 1 run without records" in out
    assert "deleted 1 run without records" in out


def test_cmd_compact_needs_exactly_one_of_source_and_all(tmp_path: Path) -> None:
    bucket_path = str(tmp_path)
    assert cmd_compact(_ns(source=None, all=False, dry_run=False, bucket_path=bucket_path)) == 2
    assert cmd_compact(_ns(source="rco", all=True, dry_run=False, bucket_path=bucket_path)) == 2
    assert cmd_compact(_ns(source="rco", all=False, dry_run=False, bucket_path=bucket_path)) == 1


def test_cmd_compact_returns_1_when_compaction_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import composer_cli.ingest_cmds as ingest_cmds

    bucket_path = _fetch_twice(tmp_path, monkeypatch)

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(ingest_cmds, "compact_source", boom)
    assert cmd_compact(_ns(source="fake", all=False, dry_run=False, bucket_path=bucket_path)) == 1
