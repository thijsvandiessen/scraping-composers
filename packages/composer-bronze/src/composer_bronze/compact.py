"""Compact a source's snapshots into one: the newest version of every record.

Every fetch writes a full snapshot and none is ever overwritten, so a source
fetched a dozen times holds a dozen copies of most records, and every replay
(``load``, ``rebuild-silver``) reads them all. Deleting the runs a newer one
"supersedes" is not safe: a ``--max-pages`` test run is ``completed`` too (some
with 0 records), a rolling site such as the RCO's drops past concerts the bucket
is now the only copy of, and a crawl source's runs each cover a different slice.

Compaction keeps everything instead. It writes one new snapshot holding, for
every ``(_type, id)`` any loadable run of the source holds, the version the
latest of them wrote: what replaying all of them in order leaves in silver,
since there the later version wins as well. Only once that snapshot is written
and its count checked are the runs it was built from deleted.

* Inputs are the source's loadable ``documents`` runs (completed, failed and
  pre-manifest ones, as :func:`~composer_bronze.bucket.all_document_run_ids`
  lists them). A run still ``running`` and a raw ``pages`` snapshot are left
  alone. A finished run holding no record at all (a test fetch, a source that
  answered nothing) is deleted too: there is nothing in it to keep. The bucket
  lists such a run as ``pages``, since it has no first record to classify.
* The new run id takes the newest input's timestamp, so it sorts where that run
  did: a fetch started before the compaction and still running stays newer, and
  its records still win on replay.
* Its manifest keeps the newest input's ``started_at``/``finished_at`` (when the
  source was last fetched, which the admin API's staleness check reads) and
  records the inputs in ``compacted_from`` and the time in ``compacted_at``.
* Records are written in the order of their last occurrence and each one is
  copied verbatim. A record without an ``id`` is kept wherever it occurs.

Two passes over the inputs keep the memory to one index entry per record id
rather than the records themselves: the largest sources hold hundreds of MB.

Don't compact a source while something reads its runs (a ``load`` or a
``rebuild-silver``): the runs it is reading may be deleted under it.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from .bucket import Bucket, Snapshot, SnapshotManifest, all_document_run_ids

log = logging.getLogger(__name__)

COMPACTED_MARKER = "compacted"

_TIMESTAMP_PREFIX = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?")

type _Key = tuple[Any, Any]
type _Position = tuple[int, int]


@dataclass(frozen=True)
class CompactionResult:
    """What compacting one source did, or would do on a dry run."""

    source: str
    #: The runs the snapshot is built from, oldest first.
    inputs: tuple[str, ...]
    records_read: int
    records_kept: int
    bytes_before: int
    #: Finished runs without a single record, deleted along with the inputs.
    empty_runs: tuple[str, ...] = ()
    #: The compacted run, or None when nothing was written (a dry run, or nothing to gain).
    run_id: str | None = None
    bytes_after: int | None = None

    @property
    def rewrites(self) -> bool:
        """Whether the inputs need rewriting: several runs, or a repeat within one."""
        return len(self.inputs) > 1 or self.records_kept < self.records_read

    @property
    def worthwhile(self) -> bool:
        """Whether compacting would change anything at all."""
        return self.rewrites or bool(self.empty_runs)


def _record_key(record: dict[str, Any]) -> _Key | None:
    record_id = record.get("id")
    return None if record_id is None else (record.get("_type"), record_id)


def _index(bucket: Bucket, source: str, inputs: Sequence[str]) -> tuple[dict[_Key, _Position], int, int]:
    """Where each record's last version sits, how many records the inputs hold,
    and how many of those have no id (each one kept)."""
    last: dict[_Key, _Position] = {}
    read = keyless = 0
    for run_index, run_id in enumerate(inputs):
        for position, record in enumerate(bucket.read_records(source, run_id)):
            read += 1
            key = _record_key(record)
            if key is None:
                keyless += 1
            else:
                last[key] = (run_index, position)
    return last, read, keyless


def _latest_versions(
    bucket: Bucket, source: str, inputs: Sequence[str], last: dict[_Key, _Position]
) -> Iterator[dict[str, Any]]:
    for run_index, run_id in enumerate(inputs):
        for position, record in enumerate(bucket.read_records(source, run_id)):
            key = _record_key(record)
            if key is None or last[key] == (run_index, position):
                yield record


def _is_empty(bucket: Bucket, source: str, run_id: str) -> bool:
    try:
        return next(bucket.read_records(source, run_id), None) is None
    except FileNotFoundError:  # a manifest whose fetch never wrote a line
        return True


def compacted_run_id(newest_input: str) -> str:
    """A run id that sorts at *newest_input*'s timestamp, marked as compacted."""
    match = _TIMESTAMP_PREFIX.match(newest_input)
    stem = match.group(0) if match else newest_input
    return f"{stem}-{COMPACTED_MARKER}-{uuid.uuid4().hex[:8]}"


def _size(bucket: Bucket, source: str, run_id: str) -> int:
    return next((s.size_bytes for s in bucket.list_snapshots(source) if s.manifest.run_id == run_id), 0)


def compact_source(bucket: Bucket, source: str, *, dry_run: bool = False) -> CompactionResult:
    """Replace *source*'s loadable runs with one snapshot of their latest records.

    Does nothing to the bucket when ``dry_run`` is set, or when there is nothing
    to gain (no empty run, and at most one run without repeated records). Raises,
    leaving the inputs in place and removing the partial snapshot, when the write
    fails or writes another number of records than the index counted.
    """
    snapshots: dict[str, Snapshot] = {s.manifest.run_id: s for s in bucket.list_snapshots(source)}
    inputs = tuple(all_document_run_ids(bucket, source))
    empty_runs = tuple(
        run_id
        for run_id, snapshot in snapshots.items()
        if run_id not in inputs
        and snapshot.manifest.status != "running"
        and _is_empty(bucket, source, run_id)
    )
    last, read, keyless = _index(bucket, source, inputs)
    kept = len(last) + keyless
    result = CompactionResult(
        source=source,
        inputs=inputs,
        records_read=read,
        records_kept=kept,
        bytes_before=sum(snapshots[run_id].size_bytes for run_id in inputs),
        empty_runs=empty_runs,
    )
    if dry_run:
        return result
    for empty_run in empty_runs:
        bucket.delete_run(source, empty_run)
    if not result.rewrites:
        return result

    newest = snapshots[inputs[-1]].manifest
    run_id = compacted_run_id(newest.run_id)
    manifest = SnapshotManifest(
        source=source,
        run_id=run_id,
        status="running",
        started_at=newest.started_at,
        compacted_from=inputs,
        compacted_at=datetime.now(UTC).isoformat(),
        skipped_count=newest.skipped_count,
        skipped=newest.skipped,
    )
    bucket.write_manifest(manifest)
    written = 0

    def counted() -> Iterator[dict[str, Any]]:
        nonlocal written
        for record in _latest_versions(bucket, source, inputs, last):
            written += 1
            yield record

    try:
        bucket.write_records(source, run_id, counted())
        if written != kept:
            raise RuntimeError(f"compacting {source}: wrote {written} records, expected {kept}")
    # BaseException: a Ctrl-C mid-write must not leave a half snapshot behind
    # (it would never be loaded, being ``running``, but it would never go away).
    except BaseException:
        bucket.delete_run(source, run_id)
        raise
    bucket.write_manifest(
        replace(manifest, status="completed", finished_at=newest.finished_at, record_count=written)
    )
    for input_run in inputs:
        bucket.delete_run(source, input_run)
    log.info("compacted %s: %d run(s), %d records → %s, %d records", source, len(inputs), read, run_id, kept)
    return replace(result, run_id=run_id, bytes_after=_size(bucket, source, run_id))


def compact_bucket(bucket: Bucket, *, dry_run: bool = False) -> list[CompactionResult]:
    """:func:`compact_source` for every source in the bucket, alphabetically."""
    return [compact_source(bucket, source, dry_run=dry_run) for source in bucket.list_sources()]
