"""Generic scraping workflow.

The :class:`Scraper` receives a :class:`~composer_schema.SourceAdapter`
at construction time and orchestrates the fetch-and-store cycle without
knowing anything about the source's specific HTTP protocol or data format.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from typing import Any

from composer_schema import (
    EntityDocument,
    SourceAdapter,
    WorkMentionDocument,
    deserialize_document,
    serialize_document,
)

from .bucket import Bucket, SnapshotManifest


def new_snapshot_id() -> str:
    """A sortable snapshot id: ISO-8601 UTC timestamp plus a short random suffix.

    To the microsecond, so two runs started within one second still sort, and
    replay, in the order they ran (#511). An older id without the fraction sorts
    before every run later in its second, as ``-`` sorts before ``.``.
    """
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "-" + uuid.uuid4().hex[:8]


def _failure(exc: BaseException) -> str:
    """The manifest ``error`` for *exc*; an interruption says so, as its message is often empty."""
    detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    return detail if isinstance(exc, Exception) else f"interrupted ({detail})"


def write_documents(
    bucket: Bucket,
    source_name: str,
    docs: Iterator[EntityDocument | WorkMentionDocument],
    run_id: str | None = None,
    skipped: Callable[[], Sequence[str]] = tuple,
) -> str:
    """Serialize *docs* into a bucket snapshot with a manifest, returning the run_id.

    Shared by :meth:`Scraper.fetch_to_bucket` and callers that already hold built
    documents. The manifest is ``running`` while the stream writes, then
    finalized to ``completed`` with the count, or ``failed`` (re-raising).

    ``failed`` covers an interrupted fetch too: a Ctrl-C (``KeyboardInterrupt``)
    or ``SystemExit`` mid-stream finalizes the manifest with the records written
    so far before propagating, so the run doesn't stay ``running`` and block the
    next fetch. Only a process killed outright (SIGKILL, a crash) leaves it
    ``running``; the admin API's ``abandon`` route is for that.

    ``skipped`` is asked at the end for the pages *docs* went on without.
    """
    if run_id is None:
        run_id = new_snapshot_id()
    manifest = SnapshotManifest.start(source_name, run_id)
    bucket.write_manifest(manifest)
    count = 0

    def counted() -> Iterator[dict[str, Any]]:
        nonlocal count
        for doc in docs:
            yield serialize_document(doc)
            count += 1

    try:
        bucket.write_records(source_name, run_id, counted())
    # BaseException, not Exception: an interrupted fetch must not stay ``running``.
    except BaseException as exc:
        bucket.write_manifest(manifest.skipping(skipped()).failed(_failure(exc), record_count=count))
        raise
    bucket.write_manifest(manifest.skipping(skipped()).completed(record_count=count))
    return run_id


class Scraper:
    """Generic fetch workflow; source-specific behaviour is injected via the adapter."""

    def __init__(self, adapter: SourceAdapter) -> None:
        self.adapter = adapter

    def fetch(self, max_pages: int | None = None) -> Iterator[EntityDocument | WorkMentionDocument]:
        """Yield documents directly from the adapter."""
        yield from self.adapter.fetch(max_pages)

    def fetch_to_bucket(self, bucket: Bucket, max_pages: int | None = None, run_id: str | None = None) -> str:
        """Fetch all records from the adapter and write them to *bucket*.

        Writes a manifest alongside the records: ``running`` while the fetch
        streams, finalized to ``completed`` with the record count, or
        ``failed`` with the error (the exception, a Ctrl-C included, is
        re-raised; see :func:`write_documents`). Returns the
        run_id so the caller can pass it to :func:`iter_from_bucket` or the
        ``load`` CLI command; pass ``run_id`` explicitly to know it up
        front (e.g. to report it before a background fetch finishes).
        """
        return write_documents(
            bucket,
            self.adapter.name,
            self.adapter.fetch(max_pages),
            run_id=run_id,
            skipped=lambda: self.adapter.skipped,
        )


def iter_from_bucket(
    source_name: str,
    run_id: str,
    bucket: Bucket,
) -> Iterator[EntityDocument | WorkMentionDocument]:
    """Yield typed documents previously stored by :meth:`Scraper.fetch_to_bucket`."""
    for d in bucket.read_records(source_name, run_id):
        yield deserialize_document(d)


def iter_all_from_bucket(
    source_name: str,
    run_ids: Sequence[str],
    bucket: Bucket,
) -> Iterator[EntityDocument | WorkMentionDocument]:
    """Yield typed documents from every run in ``run_ids``, in the given order.

    Ingestion is idempotent per external_id (see
    ``composer_warehouse.ingestion.core``), so chaining every loadable
    snapshot into one ingest unions the unique records ever seen for the
    source rather than whatever the single latest run happened to contain;
    where content for the same record differs across runs, whichever run
    comes later in ``run_ids`` wins.
    """
    for run_id in run_ids:
        yield from iter_from_bucket(source_name, run_id, bucket)
