import argparse
import random
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from composer_models import PersonMatch
from composer_models.db import init_db
from composer_warehouse.credits import derive_credits
from composer_warehouse.persons import (
    MODEL_PATH,
    Partition,
    apply_clusters,
    dedupe_persons,
    performer_names,
    reset_person_links,
)
from composer_warehouse.persons.match import PersonScorer, default_model
from composer_warehouse.persons.research.evaluation import (
    LabelledPair,
    downsample,
    model_scorer,
    write_dataset,
)
from composer_warehouse.persons.research.training import TrainingResult
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .from_settings import silver_engine

# How many rows of each label provenance the committed evaluation set keeps.
# The negatives run to hundreds of thousands; sampling them keeps the file
# reviewable, and the recorded weights restore the true balance when scoring.
EVAL_CAPS = {"year_conflict": 20000, "distinct_musicbrainz": 20000}

DRY_RUN_NOTE = "dry run: nothing was changed"


def cmd_dedupe_persons(args: argparse.Namespace) -> int:
    engine = silver_engine(args.database_url)
    session_factory = init_db(engine)
    with session_factory() as session:
        if args.recluster_only:
            # Scoring is the expensive half and its verdicts are already in
            # person_matches; rebuilding the partition from them is seconds.
            partition = apply_clusters(session)
            if not args.dry_run:
                session.commit()
            print(_partition_summary(partition))
            if args.dry_run:
                print(DRY_RUN_NOTE)
            return 0
        last_decided = 0
        if args.reset:
            deleted, unlinked = reset_person_links(session)
            print(f"reset {deleted} machine match(es), unlinked {unlinked} entity/ies")
        if args.dry_run:
            last_decided = session.scalar(select(func.max(PersonMatch.id))) or 0
        derive_credits(session)
        result = dedupe_persons(session)
        if args.dry_run:
            # The session closes without a commit, which rolls all of it back.
            _print_decisions(session, last_decided, args.sample)
        else:
            session.commit()
        summary = _partition_summary(result.partition)
    print(
        f"auto-linked {result.auto} duplicate(s) ({result.catalogue} on shared catalogue numbers or titles), "
        f"{result.review} pair(s) need review"
    )
    anchor, resolved = result.anchor, result.anchor.resolution
    print(
        f"wikidata anchors: {anchor.linked} link(s) ({anchor.performed} on what they performed), "
        f"{anchor.queued} queued, "
        f"{anchor.dated} name(s) held by several items told apart by dates, "
        f"{anchor.ambiguous} left unlinked, "
        f"{anchor.unmatched} naming no item\n"
        f"persons without a QID: {resolved.authority} resolved to an item, "
        f"{resolved.pairwise} pairwise only, {resolved.unresolved} unresolved"
    )
    print(summary)
    if args.dry_run:
        print(DRY_RUN_NOTE)
    return 0


def _print_decisions(session: Session, after_id: int, sample: int) -> None:
    """The pairs decided since match ``after_id``: how many per status and
    method, and a random ``sample`` with the names, which is what shows whether
    a count is good news ("Wall, Harry <-> Wall, Howard" is not)."""
    new = PersonMatch.id > after_id
    count = func.count()
    for status, method, pairs in session.execute(
        select(PersonMatch.status, PersonMatch.method, count)
        .where(new)
        .group_by(PersonMatch.status, PersonMatch.method)
        .order_by(PersonMatch.status, count.desc(), PersonMatch.method)
    ):
        print(f"{pairs:8d}  {status:<12} {method}")
    ids = session.scalars(select(PersonMatch.id).where(new)).all()
    picked = random.sample(ids, min(sample, len(ids)))
    if not picked:
        return
    print(f"\n{len(picked)} of {len(ids)} decision(s), at random:")
    for match in session.scalars(
        select(PersonMatch).where(PersonMatch.id.in_(picked)).order_by(PersonMatch.status, PersonMatch.score)
    ):
        print(
            f"  {match.status:<12} {match.score:.3f} {match.method}: "
            f"{match.entity.label!r} -> {match.canonical.label!r}"
        )
    print()


def _partition_summary(partition: Partition) -> str:
    """The clustering counts, plus what the authority constraints did to them.

    Refusals are reported rather than dropped: a cannot-link that fires on a
    pair the model scored above the auto threshold says something about the
    model, not just about the pair.
    """
    clustering, constraints = partition.clustering, partition.constraints
    authorities = Counter(
        authority for conflict in constraints.conflicts for authority in conflict.authorities
    )
    return (
        f"{len(clustering.clusters)} cluster(s), {clustering.members} member(s), "
        f"largest {clustering.largest}, {len(clustering.refused)} merge(s) refused\n"
        f"{len(constraints.conflicts)} authority conflict(s) "
        f"({', '.join(f'{name} {count}' for name, count in sorted(authorities.items())) or 'none'}), "
        f"{len(constraints.discharged)} discharged as corroborated"
    )


def cmd_performer_names(args: argparse.Namespace) -> int:
    """Write the names ``fetch wikidata_performers`` looks up."""
    engine = silver_engine(args.database_url)
    session_factory = init_db(engine)
    with session_factory() as session:
        names = performer_names(session)
    if not names:
        print("no credited performers in silver: load concerts or recordings, then derive-concerts")
        return 1
    path = Path(args.out)
    path.write_text("".join(f"{name}\n" for name in names), encoding="utf-8")
    print(f"wrote {len(names)} names to {path}")
    return 0


def cmd_person_train(args: argparse.Namespace) -> int:
    """Refit the linkage model and regenerate the evaluation set."""
    from composer_warehouse.persons.research.training import train

    engine = silver_engine(args.database_url)
    session_factory = init_db(engine)
    with session_factory() as session:
        result = train(session)

    model_path = Path(args.model_out or MODEL_PATH)
    result.model.dump(model_path)
    print(f"wrote {model_path} (prior {result.model.prior:.5f})")
    for comparison in result.model.comparisons:
        bits = {level: round(comparison.bits(level), 2) for level in comparison.levels}
        print(f"  {comparison.name}: {bits}")

    if args.dataset_out:
        rows = write_dataset(
            Path(args.dataset_out),
            downsample(result.labelled, EVAL_CAPS, protect=_contested(result)),
        )
        print(f"wrote {args.dataset_out} ({rows} labelled pairs)")
    return 0


def _contested(result: TrainingResult) -> Callable[[LabelledPair], bool]:
    """Rows the model rates as a possible link, and so must be kept whole.

    These are the only rows that can ever turn into a false positive; sampling
    them would make the precision estimate a coin flip. See
    :func:`~composer_warehouse.persons.research.evaluation.downsample`.
    """
    scorer = PersonScorer(result.model, result.corpus)
    scored = (model_scorer(scorer), model_scorer(scorer, with_years=False))

    def contested(pair: LabelledPair) -> bool:
        # Every scorer person-eval reports on, so each one's false positives are
        # counted exactly rather than extrapolated from a sample.
        return any(score(pair) >= 0.5 for score in scored)

    return contested


def cmd_person_eval(args: argparse.Namespace) -> int:
    """Score the model, with and without the dates, against the labelled set."""
    from composer_warehouse.persons.research.evaluation import evaluate, read_dataset, split

    pairs = read_dataset(Path(args.dataset))
    if not args.all:
        # Report on the holdout only: the training half set the parameters, so
        # its numbers say how well the model memorised, not how well it works.
        _, pairs = split(pairs)
    print(f"{len(pairs)} labelled pair(s) ({'full set' if args.all else 'held-out test split'})")
    scorer = PersonScorer(default_model())
    runs = (
        ("fellegi-sunter", model_scorer(scorer)),
        ("fellegi-sunter (names only)", model_scorer(scorer, with_years=False)),
    )
    for name, score_fn in runs:
        print(f"\n{name} @ {args.threshold}")
        for provenance, metrics in sorted(evaluate(pairs, score_fn, args.threshold).items()):
            print(
                f"  {provenance:22s} precision={metrics.precision:.4f} recall={metrics.recall:.4f}"
                f" f1={metrics.f1:.4f} fp={metrics.false_positive:.0f}"
            )
    return 0


def cmd_person_review(args: argparse.Namespace) -> int:
    engine = silver_engine(args.database_url)
    session_factory = init_db(engine)
    with session_factory() as session:
        if args.accept is not None or args.reject is not None:
            match_id = args.accept if args.accept is not None else args.reject
            match = session.get(PersonMatch, match_id)
            if match is None or match.status != "needs_review":
                print("no pending match with that id")
                return 1
            if args.accept is not None:
                match.status = "accepted"
                print(f"linked {match.entity.label!r} -> {match.canonical.label!r}")
            else:
                match.status = "rejected"
                print(f"rejected match #{match.id}")
            # A decision changes the partition, not just this pair: an accept
            # can join two clusters and a reject can split one, and either way
            # the canonical is re-chosen from the whole membership.
            apply_clusters(session)
            session.commit()
            return 0

        rows = session.scalars(
            select(PersonMatch)
            .where(PersonMatch.status == "needs_review")
            .order_by(PersonMatch.score.desc())
            .limit(args.limit)
        ).all()
        if not rows:
            print("no person matches need review")
            return 0
        print("person matches needing review (resolve with --accept ID or --reject ID):")
        for match in rows:
            print(
                f"\n#{match.id} [{match.score:.3f} {match.method}]"
                f" {match.entity.label!r} -> {match.canonical.label!r}"
            )
    return 0


__all__ = [
    "cmd_dedupe_persons",
    "cmd_performer_names",
    "cmd_person_eval",
    "cmd_person_review",
    "cmd_person_train",
]
