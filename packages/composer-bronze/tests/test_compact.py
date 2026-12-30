"""Compaction: one snapshot holding the newest version of every record a
source's runs hold, replacing those runs."""

import re
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import pytest
from composer_bronze import compact as compact_module
from composer_bronze.bucket import LocalBucket, SnapshotManifest, all_document_run_ids
from composer_bronze.compact import compact_bucket, compact_source, compacted_run_id
from hypothesis import given, settings
from hypothesis import strategies as st


def _entity(record_id: str, name: str) -> dict[str, Any]:
    return {"_type": "entity", "id": record_id, "name": name}


def _run(
    bucket: LocalBucket,
    run_id: str,
    records: Iterable[dict[str, Any]],
    *,
    source: str = "rco",
    status: str = "completed",
) -> None:
    records = list(records)
    manifest = SnapshotManifest.start(source, run_id)
    bucket.write_manifest(manifest)
    bucket.write_records(source, run_id, records)
    if status == "completed":
        bucket.write_manifest(manifest.completed(record_count=len(records)))
    elif status == "failed":
        bucket.write_manifest(manifest.failed("RuntimeError: boom", record_count=len(records)))


def _replayed(bucket: LocalBucket, source: str = "rco") -> dict[tuple[str, str], dict[str, Any]]:
    """What a replay of every loadable run leaves per record: the last version wins."""
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for run_id in all_document_run_ids(bucket, source):
        for record in bucket.read_records(source, run_id):
            latest[(record["_type"], record["id"])] = record
    return latest


T1, T2, T3 = "2026-07-01T10:00:00-aaaaaaaa", "2026-08-01T10:00:00-bbbbbbbb", "2026-09-01T10:00:00-cccccccc"


def test_keeps_the_newest_version_of_every_record_and_deletes_the_inputs(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    _run(bucket, T1, [_entity("a", "old a"), _entity("gone", "only in the first run")])
    _run(bucket, T2, [_entity("a", "new a"), _entity("b", "b")], status="failed")
    before = _replayed(bucket)

    result = compact_source(bucket, "rco")

    assert result.inputs == (T1, T2)
    assert (result.records_read, result.records_kept) == (4, 3)
    assert result.run_id is not None
    assert bucket.list_runs("rco") == [result.run_id]
    # in the order of each record's last occurrence
    assert list(bucket.read_records("rco", result.run_id)) == [
        _entity("gone", "only in the first run"),
        _entity("a", "new a"),
        _entity("b", "b"),
    ]
    assert _replayed(bucket) == before
    assert result.bytes_after is not None and 0 < result.bytes_after < result.bytes_before


def test_compacted_manifest_keeps_the_newest_fetch_times(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    _run(bucket, T1, [_entity("a", "a")])
    _run(bucket, T2, [_entity("a", "a")])
    newest = bucket.read_manifest("rco", T2)
    assert newest is not None
    bucket.write_manifest(newest.skipping(["concert x"]))

    result = compact_source(bucket, "rco")

    assert result.run_id is not None
    manifest = bucket.read_manifest("rco", result.run_id)
    assert manifest is not None
    assert manifest.status == "completed"
    assert manifest.record_count == 1
    assert (manifest.started_at, manifest.finished_at) == (newest.started_at, newest.finished_at)
    assert manifest.compacted_from == (T1, T2)
    assert manifest.compacted_at is not None
    assert (manifest.skipped_count, manifest.skipped) == (1, ("concert x",))
    assert result.run_id.startswith("2026-08-01T10:00:00-compacted-")


def test_a_running_fetch_stays_newer_and_untouched(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    _run(bucket, T1, [_entity("a", "old")])
    _run(bucket, T2, [_entity("a", "older than the running fetch")])
    _run(bucket, T3, [_entity("a", "newest")], status="running")

    result = compact_source(bucket, "rco")

    assert result.inputs == (T1, T2)
    assert bucket.list_runs("rco") == [result.run_id, T3]  # still sorts before the running fetch
    assert list(bucket.read_records("rco", T3)) == [_entity("a", "newest")]


def test_pages_snapshots_are_left_alone(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    _run(bucket, T1, [{"_type": "crawl", "url": "https://example.org"}])
    _run(bucket, T2, [_entity("a", "a")])
    _run(bucket, T3, [_entity("a", "a")])

    result = compact_source(bucket, "rco")

    assert result.inputs == (T2, T3)
    assert bucket.list_runs("rco") == [T1, result.run_id]


def test_finished_runs_without_records_are_deleted(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    _run(bucket, T1, [_entity("a", "a")])
    _run(bucket, T2, [])
    _run(bucket, "2026-08-02T10:00:00-dddddddd", [], status="failed")
    bucket.write_manifest(SnapshotManifest.start("rco", "2026-08-03T10:00:00-eeeeeeee").failed("no output"))
    _run(bucket, T3, [], status="running")

    result = compact_source(bucket, "rco")

    assert set(result.empty_runs) == {T2, "2026-08-02T10:00:00-dddddddd", "2026-08-03T10:00:00-eeeeeeee"}
    assert not result.rewrites  # a single run with no repeats needs no rewrite
    assert result.run_id is None
    assert bucket.list_runs("rco") == [T1, T3]


def test_a_single_run_with_no_repeats_is_left_as_it_is(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    _run(bucket, T1, [_entity("a", "a"), _entity("b", "b")])

    result = compact_source(bucket, "rco")

    assert not result.worthwhile
    assert result.run_id is None
    assert bucket.list_runs("rco") == [T1]


def test_repeats_within_one_run_are_compacted(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    _run(bucket, T1, [_entity("a", "first"), _entity("a", "second")])

    result = compact_source(bucket, "rco")

    assert result.run_id is not None
    assert list(bucket.read_records("rco", result.run_id)) == [_entity("a", "second")]


def test_an_entity_and_a_mention_sharing_an_id_are_both_kept(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    mention = {"_type": "work_mention", "id": "a", "title": "Requiem"}
    _run(bucket, T1, [_entity("a", "a"), mention])
    _run(bucket, T2, [_entity("a", "a")])

    result = compact_source(bucket, "rco")

    assert result.run_id is not None
    assert list(bucket.read_records("rco", result.run_id)) == [mention, _entity("a", "a")]


def test_records_without_an_id_are_all_kept(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    keyless = {"_type": "entity", "name": "no id"}
    _run(bucket, T1, [_entity("a", "a"), keyless])
    _run(bucket, T2, [keyless])

    result = compact_source(bucket, "rco")

    assert result.records_kept == 3
    assert result.run_id is not None
    assert list(bucket.read_records("rco", result.run_id)) == [_entity("a", "a"), keyless, keyless]


def test_a_dry_run_changes_nothing(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    _run(bucket, T1, [_entity("a", "a")])
    _run(bucket, T2, [_entity("a", "b")])
    _run(bucket, T3, [])

    result = compact_source(bucket, "rco", dry_run=True)

    assert result.worthwhile
    assert (result.records_read, result.records_kept, result.empty_runs) == (2, 1, (T3,))
    assert result.run_id is None
    assert bucket.list_runs("rco") == [T1, T2, T3]


def test_compacting_twice_changes_nothing_the_second_time(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    _run(bucket, T1, [_entity("a", "a")])
    _run(bucket, T2, [_entity("b", "b")])
    first = compact_source(bucket, "rco")

    second = compact_source(bucket, "rco")

    assert not second.worthwhile
    assert bucket.list_runs("rco") == [first.run_id]


def test_a_new_fetch_compacts_with_the_compacted_run(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    _run(bucket, T1, [_entity("a", "old")])
    _run(bucket, T2, [_entity("b", "b")])
    first = compact_source(bucket, "rco")
    _run(bucket, T3, [_entity("a", "new")])

    second = compact_source(bucket, "rco")

    assert second.inputs == (first.run_id, T3)
    assert second.run_id is not None
    assert list(bucket.read_records("rco", second.run_id)) == [_entity("b", "b"), _entity("a", "new")]


def test_a_failed_write_keeps_the_inputs_and_drops_the_partial_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bucket = LocalBucket(tmp_path)
    _run(bucket, T1, [_entity("a", "a")])
    _run(bucket, T2, [_entity("b", "b")])
    write = bucket.write_records

    def failing(source: str, run_id: str, records: Iterable[dict[str, Any]]) -> None:
        def until_one() -> Iterator[dict[str, Any]]:
            for record in records:
                yield record
                raise OSError("disk full")

        write(source, run_id, until_one())

    monkeypatch.setattr(bucket, "write_records", failing)

    with pytest.raises(OSError, match="disk full"):
        compact_source(bucket, "rco")
    assert bucket.list_runs("rco") == [T1, T2]


def test_a_short_write_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bucket = LocalBucket(tmp_path)
    _run(bucket, T1, [_entity("a", "a")])
    _run(bucket, T2, [_entity("b", "b")])
    latest = compact_module._latest_versions  # pyright: ignore[reportPrivateUsage]

    def one_short(*args: Any) -> Iterator[dict[str, Any]]:
        yield from list(latest(*args))[1:]

    monkeypatch.setattr(compact_module, "_latest_versions", one_short)

    with pytest.raises(RuntimeError, match="wrote 1 records, expected 2"):
        compact_source(bucket, "rco")
    assert bucket.list_runs("rco") == [T1, T2]


def test_compact_bucket_covers_every_source(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    for source in ("rco", "laphil"):
        _run(bucket, T1, [_entity("a", "a")], source=source)
        _run(bucket, T2, [_entity("a", "a")], source=source)

    results = compact_bucket(bucket)

    assert [r.source for r in results] == ["laphil", "rco"]
    assert all(len(bucket.list_runs(r.source)) == 1 for r in results)


def test_a_compacted_run_sorts_between_its_newest_input_and_the_next_run() -> None:
    compacted = compacted_run_id("2026-08-19T19:45:14.500000-26d1800e")
    assert re.fullmatch(r"2026-08-19T19:45:14\.500000-compacted-[0-9a-f]{8}", compacted)
    assert "2026-08-19T19:45:14.499999-ffffffff" < compacted < "2026-08-19T19:45:14.500001-00000000"


def test_compacted_run_id_without_a_timestamp_keeps_the_whole_id() -> None:
    assert re.fullmatch(r"legacy-compacted-[0-9a-f]{8}", compacted_run_id("legacy"))


_records = st.lists(
    st.builds(_entity, st.sampled_from("abcde"), st.text(max_size=3)),
    max_size=6,
)


@settings(deadline=None, max_examples=60)
@given(runs=st.lists(st.tuples(_records, st.sampled_from(["completed", "failed"])), min_size=1, max_size=4))
def test_replaying_the_compacted_run_leaves_what_replaying_every_run_did(
    runs: list[tuple[list[dict[str, Any]], str]],
) -> None:
    # a directory per example: Hypothesis reruns the body, tmp_path is not reset
    with tempfile.TemporaryDirectory() as root:
        bucket = LocalBucket(root)
        for index, (records, status) in enumerate(runs):
            _run(bucket, f"2026-07-0{index + 1}T10:00:00-aaaaaaaa", records, status=status)
        before = _replayed(bucket)

        result = compact_source(bucket, "rco")

        assert _replayed(bucket) == before
        assert result.records_kept == len(before)
        # one run left holding everything, or none when no run held a record
        assert len(bucket.list_runs("rco")) == (1 if before else 0)
