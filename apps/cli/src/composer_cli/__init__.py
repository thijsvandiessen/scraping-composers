from __future__ import annotations

import argparse
import logging
import sys
from typing import TYPE_CHECKING

from composer_config import settings
from composer_gold import (
    DEFAULT_PERFORMER_LIMIT,
    DEFAULT_RULE1_CONFIG_PATH,
)
from composer_graph import DEFAULT_BATCH_SIZE, DEFAULT_WORKERS
from composer_scrapers import REGISTRY
from composer_warehouse.persons import AUTO_THRESHOLD, MODEL_PATH

from .export_cmds import cmd_export_kumu, cmd_export_neo4j, cmd_snapshot_connections
from .genre_cmds import cmd_genres, cmd_link_genres
from .history import cmd_history, run_recorded
from .ingest_cmds import (
    cmd_anchor_ensembles,
    cmd_compact,
    cmd_derive_concerts,
    cmd_derive_recordings,
    cmd_fetch,
    cmd_load,
    cmd_promote,
    cmd_rebuild_silver,
)
from .person_cmds import (
    cmd_dedupe_persons,
    cmd_performer_names,
    cmd_person_eval,
    cmd_person_review,
    cmd_person_train,
)
from .quality_cmds import cmd_quality
from .query_cmds import cmd_claims, cmd_ensembles, cmd_runs, cmd_stats
from .work_cmds import cmd_rematch, cmd_review, cmd_work_identity, cmd_works

if TYPE_CHECKING:
    # What ArgumentParser.add_subparsers returns; argparse doesn't expose a
    # public name for it (and the runtime class is not subscriptable).
    _SubParsers = argparse._SubParsersAction[argparse.ArgumentParser]  # pyright: ignore[reportPrivateUsage]


def _add_query_parsers(sub: _SubParsers) -> None:
    p_stats = sub.add_parser("stats", help="show dataset counts")
    _add_bucket_path_arg(p_stats)
    p_stats.set_defaults(func=cmd_stats)

    p_claims = sub.add_parser(
        "claims", help="show an entity's claims and which source asserts each (to compare and choose)"
    )
    p_claims.add_argument("name", help="entity name (exact dedup-key match or label substring)")
    p_claims.add_argument("--kind", help="restrict to an entity kind (person, work, place, ...)")
    p_claims.add_argument("--predicate", help="restrict to one predicate (e.g. born_on)")
    p_claims.add_argument("--source", help="restrict to one source (e.g. wikidata)")
    p_claims.add_argument("--limit", type=int, default=10, help="max matching entities to show")
    p_claims.set_defaults(func=cmd_claims)

    p_ensembles = sub.add_parser("ensembles", help="list ensembles, most credited first")
    p_ensembles.add_argument(
        "--unanchored", action="store_true", help="only those no Wikidata ensemble accounts for"
    )
    p_ensembles.add_argument("--limit", type=int, default=50)
    p_ensembles.set_defaults(func=cmd_ensembles)

    p_quality = sub.add_parser(
        "quality",
        help="count known defects in silver; fail if any got worse since the last passing run",
    )
    p_quality.add_argument(
        "--accept", action="store_true", help="pass whatever it finds, making this run the new baseline"
    )
    p_quality.set_defaults(func=cmd_quality)

    p_runs = sub.add_parser("runs", help="show the ingest run log")
    p_runs.add_argument("--limit", type=int, default=20)
    p_runs.set_defaults(func=cmd_runs)

    p_history = sub.add_parser(
        "history", help="show how long each pipeline command took (from the pipeline history file)"
    )
    p_history.add_argument("--step", help="only this command, e.g. promote or load")
    p_history.add_argument("--source", help="only this source")
    p_history.add_argument("--limit", type=int, default=20, help="the last N entries (default 20)")
    p_history.add_argument(
        "--phases",
        type=int,
        default=5,
        metavar="N",
        help="list each build's N slowest phases (default 5; 0: none)",
    )
    p_history.set_defaults(func=cmd_history)


def _add_work_parsers(sub: _SubParsers) -> None:
    p_works = sub.add_parser("works", help="search resolved works (by composer or title) and their aliases")
    p_works.add_argument("name", help="composer name or title substring")
    p_works.add_argument("--limit", type=int, default=20, help="max matching works to show")
    p_works.set_defaults(func=cmd_works)

    p_review = sub.add_parser("review", help="list (or resolve) work mentions the matcher flagged for review")
    p_review.add_argument("--limit", type=int, default=20, help="max mentions to list")
    p_review.add_argument(
        "--accept",
        nargs=2,
        metavar=("MENTION_ID", "WORK_ID"),
        help="match a mention to an existing work",
    )
    p_review.add_argument("--new", type=int, metavar="MENTION_ID", help="create a new work from a mention")
    p_review.set_defaults(func=cmd_review)

    p_rematch = sub.add_parser(
        "rematch", help="re-run matching over unmatched/needs-review mentions (after tuning)"
    )
    p_rematch.set_defaults(func=cmd_rematch)

    p_identity = sub.add_parser(
        "work-identity",
        help="per source: the share of works with a catalogue number or external work id, and derived links",
    )
    p_identity.set_defaults(func=cmd_work_identity)


def _add_bucket_path_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--bucket-path", default=settings.bucket_path, help="root directory of the bucket")


def _add_pipeline_parsers(sub: _SubParsers) -> None:
    p_fetch = sub.add_parser("fetch", help="fetch raw records from a source and store in the bucket")
    p_fetch.add_argument("source", choices=sorted(REGISTRY))
    p_fetch.add_argument("--max-pages", type=int, help="stop after N pages (for testing)")
    _add_bucket_path_arg(p_fetch)
    p_fetch.set_defaults(func=cmd_fetch)

    p_load = sub.add_parser(
        "load",
        aliases=["process"],  # the old name, kept so existing scripts keep working
        help="load previously fetched records from the bronze bucket into silver",
    )
    p_load.add_argument("source", choices=sorted(REGISTRY))
    p_load.add_argument(
        "--run-id", help="bucket run_id to load (default: every loadable run, oldest to newest)"
    )
    _add_bucket_path_arg(p_load)
    p_load.set_defaults(func=cmd_load)

    p_promote = sub.add_parser(
        "promote", help="rebuild the curated gold database from the silver (staging) database"
    )
    _add_gold_url_arg(p_promote)
    p_promote.add_argument(
        "--rule1-config",
        default=str(DEFAULT_RULE1_CONFIG_PATH),
        help="path to the rule-1 thresholds JSON (concert/recording/composer/sitelink "
        "minimums for persons and ensembles); default: the repo's "
        "packages/composer-gold/rule1_config.json",
    )
    p_promote.add_argument(
        "--drop-unevidenced-persons",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="rule 1: drop people and ensembles without concert/recording/work evidence",
    )
    p_promote.add_argument(
        "--collapse-duplicates",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="rule 2: collapse duplicate persons into their canonical row",
    )
    p_promote.add_argument(
        "--prune-unreferenced",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="rule 3: prune entities left unreferenced by the other rules",
    )
    p_promote.add_argument(
        "--min-referrers",
        type=int,
        default=settings.gold_min_referrers,
        help="rule 3: keep entities referenced by at least N distinct persons "
        "(default: $GOLD_MIN_REFERRERS or 1)",
    )
    p_promote.set_defaults(func=cmd_promote)

    p_compact = sub.add_parser(
        "compact",
        help="merge a source's bucket runs into one snapshot holding the newest version of every record, "
        "then delete the runs it replaces",
    )
    p_compact.add_argument("source", nargs="?", help="bucket source to compact (any source in the bucket)")
    p_compact.add_argument("--all", action="store_true", help="compact every source in the bucket")
    p_compact.add_argument(
        "--dry-run", action="store_true", help="report what would be compacted; change nothing"
    )
    _add_bucket_path_arg(p_compact)
    p_compact.set_defaults(func=cmd_compact)

    p_rebuild = sub.add_parser(
        "rebuild-silver",
        help="rebuild the silver database from the bucket with the current heuristics "
        "(human review decisions are preserved)",
    )
    _add_bucket_path_arg(p_rebuild)
    p_rebuild.set_defaults(func=cmd_rebuild_silver)


def _add_gold_url_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--gold-url",
        default=settings.gold_database_url,
        help="the gold database: a sqlite:/// file or a Postgres URL (default: $GOLD_DATABASE_URL)",
    )


def _add_export_parsers(sub: _SubParsers) -> None:
    p_kumu = sub.add_parser(
        "export-kumu",
        help="export a slice of the gold database as a Kumu blueprint "
        "(elements + connections JSON, drag-and-drop onto a Kumu map)",
    )
    p_kumu.add_argument("-o", "--output", default="kumu.json", help="path of the blueprint to write")
    _add_gold_url_arg(p_kumu)
    p_kumu.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_PERFORMER_LIMIT,
        help="seed the map with the N most-credited performers and ensembles, and the composers "
        "they programmed (0 = all of them; the whole graph is far more than Kumu opens happily)",
    )
    p_kumu.add_argument(
        "--min-weight",
        type=int,
        default=1,
        help="drop performer→composer edges backed by fewer than N performances",
    )
    p_kumu.add_argument(
        "--performances",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="include performer→composer edges derived from concerts and recordings",
    )
    p_kumu.add_argument(
        "--claims",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="include the biographical claim edges (profession, birthplace, citizenship, genre, ...)",
    )
    p_kumu.set_defaults(func=cmd_export_kumu)

    p_neo4j = sub.add_parser(
        "export-neo4j",
        help="replace a Neo4j database with the whole gold graph (entities, works, concerts, "
        "recordings and the links between them), then snapshot each entity's connections into gold",
    )
    _add_neo4j_args(p_neo4j)
    p_neo4j.add_argument(
        "--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="rows per write transaction"
    )
    p_neo4j.set_defaults(func=cmd_export_neo4j)

    p_snapshot = sub.add_parser(
        "snapshot-connections",
        help="re-take the connections snapshot the API serves from an already loaded Neo4j graph",
    )
    _add_neo4j_args(p_snapshot)
    p_snapshot.set_defaults(func=cmd_snapshot_connections)


def _add_neo4j_args(parser: argparse.ArgumentParser) -> None:
    _add_gold_url_arg(parser)
    parser.add_argument(
        "--neo4j-url", default=settings.neo4j_url, help="bolt URL of the server (default: $NEO4J_URL)"
    )
    parser.add_argument("--neo4j-user", default=settings.neo4j_user, help="(default: $NEO4J_USER)")
    parser.add_argument(
        "--neo4j-password",
        default=settings.neo4j_password.get_secret_value(),
        help="(default: $NEO4J_PASSWORD)",
    )
    parser.add_argument(
        "--database", default=None, help="the Neo4j database to use (default: the server's default)"
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help="entities snapshotted at once (default: %(default)s)",
    )


def _add_person_parsers(sub: _SubParsers) -> None:
    p_dedupe = sub.add_parser(
        "dedupe-persons", help="link duplicate person entities with the probabilistic linkage model"
    )
    p_dedupe.add_argument(
        "--reset",
        action="store_true",
        help="discard existing machine-made links first (keeps reviewed decisions); "
        "needed to re-decide pairs an earlier run already ruled on",
    )
    p_dedupe.add_argument(
        "--recluster-only",
        action="store_true",
        help="skip scoring and just rebuild the links from the pairs already recorded",
    )
    p_dedupe.add_argument(
        "--dry-run",
        action="store_true",
        help="run the whole pass, show what it decided (counts per method and a random sample), "
        "and change nothing; combine with --reset to see every pair decided afresh",
    )
    p_dedupe.add_argument(
        "--sample",
        type=int,
        default=30,
        metavar="N",
        help="how many decisions a --dry-run prints (default: %(default)s)",
    )
    p_dedupe.set_defaults(func=cmd_dedupe_persons)

    p_names = sub.add_parser(
        "performer-names",
        help="write the names of the credited performers, for `fetch wikidata_performers` to look up",
    )
    p_names.add_argument(
        "--out", default=settings.performer_names_path, help="where to write them (default %(default)s)"
    )
    p_names.set_defaults(func=cmd_performer_names)

    p_train = sub.add_parser(
        "person-train", help="refit the person linkage model from the warehouse (writes model.json)"
    )
    p_train.add_argument("--model-out", help=f"where to write the model (default {MODEL_PATH})")
    p_train.add_argument("--dataset-out", help="also regenerate the labelled evaluation set here")
    p_train.set_defaults(func=cmd_person_train)

    p_eval = sub.add_parser(
        "person-eval", help="precision/recall for the linkage model, with and without the dates"
    )
    p_eval.add_argument("dataset", help="path to the labelled evaluation set (.jsonl.gz)")
    p_eval.add_argument(
        "--threshold", type=float, default=AUTO_THRESHOLD, help="auto-link cut-point to report at"
    )
    p_eval.add_argument(
        "--all", action="store_true", help="score the whole set, not just the held-out test split"
    )
    p_eval.set_defaults(func=cmd_person_eval)

    p_anchor = sub.add_parser(
        "anchor-ensembles", help="fold name-keyed ensembles onto the Wikidata ensembles they name"
    )
    p_anchor.set_defaults(func=cmd_anchor_ensembles)

    p_concerts = sub.add_parser(
        "derive-concerts", help="rebuild the concert tables from the work mentions' performance context"
    )
    p_concerts.set_defaults(func=cmd_derive_concerts)

    p_recordings = sub.add_parser(
        "derive-recordings", help="rebuild the recording tables from the work mentions' release context"
    )
    p_recordings.set_defaults(func=cmd_derive_recordings)

    p_genres = sub.add_parser(
        "genres", help="report how far the genre/movement hierarchy reaches, orphans included"
    )
    p_genres.add_argument("--kind", choices=("genre", "movement"), help="one kind only (default both)")
    p_genres.add_argument("--limit", type=int, default=10, help="most-used orphans to list")
    p_genres.set_defaults(func=cmd_genres)

    p_link_genres = sub.add_parser(
        "link-genres", help="point label-only genres/movements at the QID-keyed entity they name"
    )
    p_link_genres.set_defaults(func=cmd_link_genres)

    p_person_review = sub.add_parser(
        "person-review", help="list (or resolve) person duplicate pairs flagged for review"
    )
    p_person_review.add_argument("--limit", type=int, default=20, help="max pairs to list")
    p_person_review.add_argument("--accept", type=int, metavar="MATCH_ID", help="confirm a duplicate link")
    p_person_review.add_argument("--reject", type=int, metavar="MATCH_ID", help="reject a proposed link")
    p_person_review.set_defaults(func=cmd_person_review)


_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")

#: Third-party loggers held at WARNING unless ``-v`` asks for everything. The
#: Neo4j driver logs every pool checkout and Bolt message at DEBUG: one
#: ``export-neo4j`` at ``LOG_LEVEL=DEBUG`` wrote about 9 million lines (1.3 GB).
_QUIET_LOGGERS = ("neo4j",)


def _log_level(args: argparse.Namespace) -> int:
    """The level to configure: ``-v`` wins, then ``--log-level``, then $LOG_LEVEL.

    ``-v`` deliberately turns the root logger up rather than only our packages, so
    third-party chatter (httpx, SQLAlchemy) is there when a fetch is behaving
    strangely. Dial individual runs back down with ``--log-level``.
    """
    if args.verbose:
        return logging.DEBUG
    name = (args.log_level or settings.log_level).upper()
    return getattr(logging, name, logging.INFO)


def _quiet_noisy_loggers(args: argparse.Namespace) -> None:
    """Hold ``_QUIET_LOGGERS`` at WARNING, whatever the level, unless ``-v``."""
    if args.verbose:
        return
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def main() -> None:
    parser = argparse.ArgumentParser(prog="composer-ingest", description="Ingest classical composer data")
    parser.add_argument(
        "--database-url",
        default=settings.database_url,
        help="SQLAlchemy URL, sqlite or postgres (default: $DATABASE_URL or sqlite:///composers.db)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="everything at DEBUG, third-party libraries included (shorthand for --log-level DEBUG)",
    )
    parser.add_argument(
        "--log-level",
        choices=[level.lower() for level in _LOG_LEVELS],
        type=str.lower,
        help=f"log level for this run (default: $LOG_LEVEL or {settings.log_level.lower()})",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    _add_query_parsers(sub)
    _add_work_parsers(sub)
    _add_pipeline_parsers(sub)
    _add_person_parsers(sub)
    _add_export_parsers(sub)

    args = parser.parse_args()
    logging.basicConfig(
        level=_log_level(args),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    _quiet_noisy_loggers(args)
    raise SystemExit(run_recorded(args))
