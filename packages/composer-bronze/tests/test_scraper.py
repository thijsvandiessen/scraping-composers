"""Bronze fetch-workflow tests: document serialization round-trips, the
Scraper.fetch_to_bucket manifest lifecycle, and reading typed docs back."""

import re
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import composer_bronze.scraper
import pytest
from composer_bronze.bucket import SKIPPED_KEPT, LocalBucket, all_document_run_ids
from composer_bronze.compact import compact_source
from composer_bronze.scraper import (
    Scraper,
    iter_all_from_bucket,
    iter_from_bucket,
    new_snapshot_id,
)
from composer_schema import (
    EntityDocument,
    SourceClaim,
    WorkMentionDocument,
)
from composer_schema.testing import FakeSource, mention, person


def test_new_snapshot_id_shape_and_uniqueness() -> None:
    sid = new_snapshot_id()
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}-[0-9a-f]{8}", sid)
    assert new_snapshot_id() != new_snapshot_id()


def test_snapshot_ids_within_one_second_sort_in_the_order_they_were_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    second = datetime(2026, 8, 19, 19, 45, 14, tzinfo=UTC)
    clock = MagicMock()
    clock.now.side_effect = [second + timedelta(microseconds=n) for n in range(20)]
    monkeypatch.setattr(composer_bronze.scraper, "datetime", clock)

    ids = [new_snapshot_id() for _ in range(20)]

    assert ids == sorted(ids)
    # The ids written before the fraction was added
    assert "2026-08-19T19:45:14-ffffffff" < ids[0]


def test_fetch_yields_adapter_documents() -> None:
    docs = (person("a"), mention("t", "c"))
    assert tuple(Scraper(FakeSource(records=docs)).fetch()) == docs


def test_fetch_to_bucket_writes_records_and_completed_manifest(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    source = FakeSource(records=(person("a"), person("b"), mention("t", "c")), name="fake")

    run_id = Scraper(source).fetch_to_bucket(bucket)

    manifest = bucket.read_manifest("fake", run_id)
    assert manifest is not None
    assert manifest.status == "completed"
    assert manifest.record_count == 3
    assert len(list(bucket.read_records("fake", run_id))) == 3


def test_fetch_to_bucket_honors_explicit_run_id(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    run_id = Scraper(FakeSource(records=(person("a"),), name="fake")).fetch_to_bucket(
        bucket, run_id="fixed-run"
    )
    assert run_id == "fixed-run"
    assert bucket.list_runs("fake") == ["fixed-run"]


def test_fetch_to_bucket_forwards_max_pages(tmp_path: Path) -> None:
    seen: list[int | None] = []

    class RecordingSource(FakeSource):
        def fetch(self, max_pages: int | None = None) -> Iterator[EntityDocument | WorkMentionDocument]:
            seen.append(max_pages)
            yield from super().fetch(max_pages)

    Scraper(RecordingSource(records=(person("a"),), name="fake")).fetch_to_bucket(
        LocalBucket(tmp_path), max_pages=5
    )
    assert seen == [5]


class PatchySource(FakeSource):
    """A source that goes on without the pages it could not get."""

    def fetch(self, max_pages: int | None = None) -> Iterator[EntityDocument | WorkMentionDocument]:
        self.skipped = pages = list[str]()
        for document in super().fetch(max_pages):
            pages.append(f"page {len(pages)}")
            yield document


@pytest.mark.parametrize("fail_after", [None, 120])
def test_the_manifest_names_the_pages_a_fetch_went_on_without(tmp_path: Path, fail_after: int | None) -> None:
    bucket = LocalBucket(tmp_path)
    records = tuple(person(f"p{n}") for n in range(150))
    source = PatchySource(records=records, name="patchy", fail_after=fail_after)
    with pytest.raises(RuntimeError) if fail_after else nullcontext():
        Scraper(source).fetch_to_bucket(bucket, run_id="run-1")

    manifest = bucket.read_manifest("patchy", "run-1")
    assert manifest is not None and manifest.skipped is not None
    assert manifest.skipped_count == (fail_after or 150)
    assert manifest.skipped == tuple(f"page {n}" for n in range(SKIPPED_KEPT))


def test_fetch_to_bucket_failure_writes_failed_manifest_and_reraises(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    source = FakeSource(records=(person("a"), person("b"), person("c")), name="fake", fail_after=1)

    with pytest.raises(RuntimeError, match="source exploded"):
        Scraper(source).fetch_to_bucket(bucket, run_id="run-1")

    manifest = bucket.read_manifest("fake", "run-1")
    assert manifest is not None
    assert manifest.status == "failed"
    assert manifest.record_count == 1  # one record streamed before the failure
    assert manifest.error is not None
    assert "RuntimeError" in manifest.error


class InterruptedSource(FakeSource):
    """Streams *after* records, then raises *exc*, as a Ctrl-C mid-fetch does."""

    def __init__(self, exc: BaseException, after: int) -> None:
        super().__init__(records=tuple(person(f"p{i}") for i in range(after + 2)), name="fake")
        self.exc = exc
        self.after = after

    def fetch(self, max_pages: int | None = None) -> Iterator[EntityDocument | WorkMentionDocument]:
        for i, record in enumerate(super().fetch(max_pages)):
            if i == self.after:
                raise self.exc
            yield record


@pytest.mark.parametrize(
    ("exc", "error"),
    [
        (KeyboardInterrupt(), "interrupted (KeyboardInterrupt)"),
        (SystemExit(2), "interrupted (SystemExit: 2)"),
    ],
)
def test_interrupted_fetch_finalizes_a_failed_manifest_and_reraises(
    tmp_path: Path, exc: BaseException, error: str
) -> None:
    bucket = LocalBucket(tmp_path)

    with pytest.raises(type(exc)):
        Scraper(InterruptedSource(exc, after=3)).fetch_to_bucket(bucket, run_id="run-1")

    manifest = bucket.read_manifest("fake", "run-1")
    assert manifest is not None
    assert manifest.status == "failed"
    assert manifest.finished_at is not None
    assert manifest.record_count == 3
    assert manifest.error == error
    assert [r["name"] for r in bucket.read_records("fake", "run-1")] == ["p0", "p1", "p2"]


def test_interrupted_fetch_is_replayed_and_compacted_like_a_failed_one(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    Scraper(FakeSource(records=(person("a"),), name="fake")).fetch_to_bucket(bucket, run_id="run-1")
    with pytest.raises(KeyboardInterrupt):
        Scraper(InterruptedSource(KeyboardInterrupt(), after=2)).fetch_to_bucket(bucket, run_id="run-2")

    assert all_document_run_ids(bucket, "fake") == ["run-1", "run-2"]
    assert compact_source(bucket, "fake", dry_run=True).inputs == ("run-1", "run-2")


def test_iter_from_bucket_reads_back_typed_documents(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    docs = (
        person("Beethoven, Ludwig van", SourceClaim(predicate="born_on", value="1770-12-17")),
        mention("Symphony No. 5", "Beethoven, Ludwig van"),
    )
    run_id = Scraper(FakeSource(records=docs, name="fake")).fetch_to_bucket(bucket)

    restored = tuple(iter_from_bucket("fake", run_id, bucket))
    assert restored == docs
    assert isinstance(restored[0], EntityDocument)
    assert isinstance(restored[1], WorkMentionDocument)


def test_iter_all_from_bucket_chains_runs_in_order(tmp_path: Path) -> None:
    bucket = LocalBucket(tmp_path)
    run_a = Scraper(FakeSource(records=(person("a"), person("b")), name="fake")).fetch_to_bucket(
        bucket, run_id="run-a"
    )
    run_b = Scraper(FakeSource(records=(person("c"),), name="fake")).fetch_to_bucket(bucket, run_id="run-b")

    restored = list(iter_all_from_bucket("fake", [run_a, run_b], bucket))
    assert [d.name for d in restored] == ["a", "b", "c"]  # type: ignore[union-attr]

    reversed_order = list(iter_all_from_bucket("fake", [run_b, run_a], bucket))
    assert [d.name for d in reversed_order] == ["c", "a", "b"]  # type: ignore[union-attr]
