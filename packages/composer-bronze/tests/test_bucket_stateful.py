"""Stateful property test: ``LocalBucket`` against an in-memory model.

Hypothesis drives random sequences of record writes, manifest transitions and
rewrites over a few sources and runs, and after every step checks that what
the bucket lists and reads back is exactly what the model says was written.
Bronze is the only way data enters the pipeline, so a record that doesn't
round-trip, or a run listed in the wrong order or with the wrong loadability,
corrupts everything rebuilt from it.
"""

from __future__ import annotations

import math
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from composer_bronze.bucket import (
    LocalBucket,
    SnapshotManifest,
    all_document_run_ids,
)
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

# The spec, stated here rather than imported, so the model can't share a bug with
# the code: finished runs and pre-manifest legacy dirs are loadable (a failed
# run's flushed records are still good data), a run still writing is not; and
# only documents snapshots load, never the retired crawler's pages.
_LOADABLE = ("completed", "failed", "unknown")
_DOCUMENTS = ("entity", "work_mention")

_sources = st.sampled_from(["imslp", "wikidata", "roh", "laphil"])
# Shaped like real run ids, sorting by time; a few share a prefix to test ordering.
_run_ids = st.sampled_from(
    [
        "2026-07-02T09:52:30-3086f07d",
        "2026-07-02T09:52:30-ffff0000",
        "2026-11-01T00:00:00-0",
        "run-1",
        "run-10",
    ]
)

_json = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False, allow_infinity=False) | st.text(),
    lambda children: (
        st.lists(children, max_size=3) | st.dictionaries(st.text(max_size=5), children, max_size=3)
    ),
    max_leaves=8,
)
_records = st.lists(
    st.builds(
        lambda kind, payload: {"_type": kind, **payload},
        st.sampled_from([*_DOCUMENTS, "crawl"]),
        st.dictionaries(st.text(min_size=1, max_size=6).filter(lambda k: k != "_type"), _json, max_size=4),
    ),
    max_size=4,
)


def _same(a: Any, b: Any) -> bool:
    """JSON equality that tells ``-0.0`` from ``0.0`` no less than the file does."""
    if isinstance(a, float) and isinstance(b, float):
        return a == b and math.copysign(1, a) == math.copysign(1, b)
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)  # pyright: ignore[reportUnknownVariableType]
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b, strict=True))  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    return type(a) is type(b) and a == b


@dataclass
class _Run:
    records: list[dict[str, Any]] | None = None  # None: never written
    manifest: SnapshotManifest | None = None


@dataclass
class _Model:
    runs: dict[tuple[str, str], _Run] = field(default_factory=dict[tuple[str, str], _Run])

    def run(self, source: str, run_id: str) -> _Run:
        return self.runs.setdefault((source, run_id), _Run())

    def loadable(self, source: str) -> list[str]:
        """What ``all_document_run_ids`` should answer, worked out the slow way."""
        out: list[str] = []
        for (src, run_id), run in sorted(self.runs.items()):
            if src != source:
                continue
            status = run.manifest.status if run.manifest is not None else "unknown"
            first = run.records[0] if run.records else None
            if status in _LOADABLE and first and first["_type"] in _DOCUMENTS:
                out.append(run_id)
        return out


class BucketMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.root = Path(tempfile.mkdtemp(prefix="bronze-"))
        self.bucket = LocalBucket(self.root / "raw-data")
        self.model = _Model()

    def teardown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    @rule(source=_sources, run_id=_run_ids, records=_records)
    def write_records(self, source: str, run_id: str, records: list[dict[str, Any]]) -> None:
        self.bucket.write_records(source, run_id, iter(records))
        self.model.run(source, run_id).records = records

    @rule(source=_sources, run_id=_run_ids)
    def start(self, source: str, run_id: str) -> None:
        manifest = SnapshotManifest.start(source, run_id)
        self.bucket.write_manifest(manifest)
        self.model.run(source, run_id).manifest = manifest

    @rule(source=_sources, run_id=_run_ids, outcome=st.sampled_from(["completed", "failed"]))
    def finish(self, source: str, run_id: str, outcome: str) -> None:
        run = self.model.run(source, run_id)
        base = run.manifest or SnapshotManifest.start(source, run_id)
        count = len(run.records or [])
        manifest = base.completed(count) if outcome == "completed" else base.failed("boom", count)
        self.bucket.write_manifest(manifest)
        run.manifest = manifest

    @invariant()
    def lists_what_was_written(self) -> None:
        sources = sorted({source for source, _ in self.model.runs})
        assert self.bucket.list_sources() == sources
        for source in sources:
            expected = sorted(run_id for src, run_id in self.model.runs if src == source)
            assert self.bucket.list_runs(source) == expected
            snapshots = self.bucket.list_snapshots(source)
            assert [s.manifest.run_id for s in snapshots] == expected
            assert all_document_run_ids(self.bucket, source) == self.model.loadable(source)

    @invariant()
    def reads_back_what_was_written(self) -> None:
        for (source, run_id), run in self.model.runs.items():
            assert self.bucket.read_manifest(source, run_id) == run.manifest
            if run.records is not None:
                assert _same(list(self.bucket.read_records(source, run_id)), run.records)


TestBucketMachine = BucketMachine.TestCase
# Every invariant rescans the bucket, so steps cost file IO: half Hypothesis's
# default examples and steps still reach every mutation tried while writing this.
# That IO also makes the time limits a measure of how busy the machine is.
TestBucketMachine.settings = settings(
    max_examples=50, stateful_step_count=25, deadline=None, suppress_health_check=[HealthCheck.too_slow]
)


@given(
    st.one_of(
        st.sampled_from(["", ".", "..", "../etc", "a/b", "a\\b", "run\nforged", "tab\there", "del\x7f"]),
        st.text(min_size=1, max_size=6).map(lambda s: f"{s}/x"),
    )
)
def test_a_segment_that_is_not_one_plain_name_is_refused(segment: str) -> None:
    bucket = LocalBucket("unused-root")
    with pytest.raises(ValueError, match="single path segment"):
        bucket.list_runs(segment)
    with pytest.raises(ValueError, match="single path segment"):
        bucket.read_manifest("imslp", segment)
