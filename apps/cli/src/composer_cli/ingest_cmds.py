import argparse
import logging
from dataclasses import asdict, fields
from pathlib import Path

from composer_bronze.bucket import LocalBucket, all_document_run_ids
from composer_bronze.compact import CompactionResult, compact_bucket, compact_source
from composer_bronze.scraper import Scraper, iter_all_from_bucket, iter_from_bucket
from composer_build import Phases
from composer_config import settings
from composer_gold import GoldQuality, PromoteConfig, Rule1Config, compare, measure, promote
from composer_models.db import init_db
from composer_scrapers import REGISTRY, configured, source_base_url
from composer_warehouse.concerts import derive_concerts
from composer_warehouse.derived import refresh_stale_derived
from composer_warehouse.ensembles import anchor_ensembles
from composer_warehouse.ingestion import ingest_documents
from composer_warehouse.rebuild import rebuild_silver
from composer_warehouse.recordings import derive_recordings
from sqlalchemy.exc import SQLAlchemyError

from .from_settings import fetch_options, gold_engine, gold_target, silver_engine

log = logging.getLogger(__name__)


def cmd_fetch(args: argparse.Namespace) -> int:
    adapter = configured(REGISTRY[args.source], fetch_options())
    bucket = LocalBucket(args.bucket_path)
    try:
        run_id = Scraper(adapter).fetch_to_bucket(bucket, max_pages=args.max_pages)
    except Exception:
        log.exception("fetch failed")
        return 1
    ndjson = Path(args.bucket_path) / args.source / run_id / "records.ndjson"
    print(f"fetched {args.source} → {ndjson}")
    print(f"run_id: {run_id}")
    if skipped := adapter.skipped:
        print(f"skipped {len(skipped)} page(s) that kept failing, {skipped[0]} first; fetch again to retry")
    return 0


def _megabytes(size: int | None) -> str:
    return "-" if size is None else f"{size / 1e6:.1f} MB"


def _runs(count: int) -> str:
    return f"{count} run" if count == 1 else f"{count} runs"


def _print_compaction(result: CompactionResult, dry_run: bool) -> None:
    empties = f", {_runs(len(result.empty_runs))} without records" if result.empty_runs else ""
    if not result.inputs:
        print(f"{result.source}: no loadable runs{empties}")
    elif not result.rewrites:
        print(f"{result.source}: already compact ({result.records_kept} records){empties}")
    else:
        after = "?" if dry_run else _megabytes(result.bytes_after)
        print(
            f"{result.source}: {_runs(len(result.inputs))} → 1, "
            f"{result.records_read} records → {result.records_kept}, "
            f"{_megabytes(result.bytes_before)} → {after}{empties}"
            + ("" if dry_run else f" ({result.run_id})")
        )


def cmd_compact(args: argparse.Namespace) -> int:
    bucket = LocalBucket(args.bucket_path)
    source: str | None = args.source
    if args.all == (source is not None):
        print("name a source or pass --all")
        return 2
    if source is not None and source not in bucket.list_sources():
        print(f"no source '{source}' in {bucket!r}")
        return 1
    try:
        results = (
            [compact_source(bucket, source, dry_run=args.dry_run)]
            if source is not None
            else compact_bucket(bucket, dry_run=args.dry_run)
        )
    except Exception:
        log.exception("compact failed")
        return 1
    for result in results:
        _print_compaction(result, args.dry_run)
    rewritten = [r for r in results if r.rewrites]
    empties = sum(len(r.empty_runs) for r in results)
    before = sum(r.bytes_before for r in rewritten)
    if args.dry_run:
        print(
            f"dry run: {len(rewritten)} source(s) to compact ({_megabytes(before)} of runs to rewrite), "
            f"{_runs(empties)} without records to delete"
        )
    else:
        after = sum(r.bytes_after or 0 for r in rewritten)
        print(
            f"compacted {len(rewritten)} source(s): {_megabytes(before)} → {_megabytes(after)}; "
            f"deleted {_runs(empties)} without records"
        )
    return 0


def cmd_derive_concerts(args: argparse.Namespace) -> int:
    engine = silver_engine(args.database_url)
    session_factory = init_db(engine)
    with session_factory() as session:
        stats = derive_concerts(session)
        session.commit()
    print(f"derived {stats.concerts} concerts")
    print(f"  participant links      {stats.participant_links}")
    print(f"  unresolved names       {stats.unresolved_participant_names}")
    return 0


def cmd_anchor_ensembles(args: argparse.Namespace) -> int:
    engine = silver_engine(args.database_url)
    session_factory = init_db(engine)
    with session_factory() as session:
        stats = anchor_ensembles(session)
        session.commit()
    print(f"anchored {stats.anchored} ensemble spellings onto {stats.anchors} Wikidata ensembles")
    for key, value in asdict(stats).items():
        if key not in ("anchors", "anchored"):
            print(f"  {key.replace('_', ' '):<30} {value}")
    return 0


def cmd_derive_recordings(args: argparse.Namespace) -> int:
    engine = silver_engine(args.database_url)
    session_factory = init_db(engine)
    with session_factory() as session:
        stats = derive_recordings(session)
        session.commit()
    print(f"derived {stats.recordings} recordings")
    print(f"  merged duplicates      {stats.merged_duplicates}")
    print(f"  participant links      {stats.participant_links}")
    print(f"  unresolved names       {stats.unresolved_participant_names}")
    return 0


def _live_quality(gold_url: str) -> GoldQuality | None:
    """The quality of the gold a promote is about to replace, or None: there is
    none yet, or it can't be read (built by an older version, say). Measured
    rather than taken from the last manifest, so both sides are counted by the
    same rules, and a failed promote in between doesn't matter."""
    if not gold_target(gold_url).exists():
        return None
    engine = gold_engine(gold_url)
    try:
        with engine.connect() as connection:
            return measure(connection)
    except SQLAlchemyError as exc:
        log.warning("cannot measure the current gold, so there is nothing to compare with: %s", exc)
        return None
    finally:
        engine.dispose()


def _share(count: int, total: int) -> str:
    return f"{count:,} ({count / total:.1%})" if total else f"{count:,}"


def _print_quality(now: GoldQuality, before: GoldQuality | None) -> None:
    print(f"\n{'quality check':<42} {'now':>18} {'before':>18}")
    checks = compare(now, before)
    for check in checks:
        earlier = "-"
        if check.count_before is not None and check.total_before is not None:
            earlier = _share(check.count_before, check.total_before)
        print(
            f"{check.description:<42} {_share(check.count, check.total):>18} {earlier:>18}"
            f"{'  WORSE' if check.worse else ''}"
        )
    worse = sum(check.worse for check in checks)
    if before is None:
        print("no earlier gold to compare with")
    elif worse:
        print(f"{worse} check(s) got worse than in the gold this one replaced")
    else:
        print("nothing got worse")


def cmd_promote(args: argparse.Namespace) -> int:
    engine = silver_engine(args.database_url)
    session_factory = init_db(engine)
    with session_factory() as session:
        try:
            gold = gold_target(args.gold_url)
            before = _live_quality(args.gold_url)
            # Place, genre and work links, ensemble anchors, concerts and recordings are silver-derived
            # state the gold build reads; refresh them first if silver changed, so promote-after-load
            # never publishes stale derivations.
            phases = Phases()
            refresh_stale_derived(session, phases=phases)
            config = PromoteConfig(
                rule1=Rule1Config.from_json(args.rule1_config),
                min_referrers=args.min_referrers,
                drop_unevidenced_persons=args.drop_unevidenced_persons,
                collapse_duplicates=args.collapse_duplicates,
                prune_unreferenced=args.prune_unreferenced,
            )
            stats = promote(session, gold, config, phases=phases)
        except Exception:
            log.exception("promote failed")
            return 1
    print(f"gold rebuilt at {gold.describe()}")
    in_quality = {field.name for field in fields(GoldQuality)}
    for key, value in asdict(stats).items():
        if key not in in_quality:
            print(f"  {key.replace('_', ' '):<22} {value}")
    _print_quality(stats, before)
    print("\nthe new gold has no connections yet, so their pages answer 503: run `make graph` to fill them")
    return 0


def _source_identity(source: str) -> tuple[str, str]:
    """(name, base_url) for a bucket source."""
    adapter = REGISTRY.get(source)
    return (adapter.name if adapter is not None else source), source_base_url(source)


def cmd_rebuild_silver(args: argparse.Namespace) -> int:
    bucket = LocalBucket(args.bucket_path)
    try:
        stats = rebuild_silver(bucket, args.database_url, settings.silver_schema, source_base_url)
    except ValueError as exc:
        print(exc)
        return 1
    except Exception:
        log.exception("rebuild-silver failed")
        return 1
    print("silver rebuilt from the bucket")
    for key, value in asdict(stats).items():
        print(f"  {key.replace('_', ' '):<26} {value}")
    return 0


def cmd_load(args: argparse.Namespace) -> int:
    source_name, base_url = _source_identity(args.source)
    bucket = LocalBucket(args.bucket_path)
    if args.run_id is not None:
        records = iter_from_bucket(source_name, args.run_id, bucket)
    else:
        run_ids = all_document_run_ids(bucket, source_name)
        if not run_ids:
            print(f"no loadable snapshots found for source '{source_name}' in {args.bucket_path}")
            return 1
        print(f"using {len(run_ids)} run(s): {', '.join(run_ids)}")
        records = iter_all_from_bucket(source_name, run_ids, bucket)
    engine = silver_engine(args.database_url)
    session_factory = init_db(engine)
    with session_factory() as session:
        run = ingest_documents(session, source_name, base_url, records)
    print(f"seen {run.records_seen}, new {run.records_new}")
    return 0 if run.status == "completed" else 1
