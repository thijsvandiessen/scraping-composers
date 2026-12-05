"""Bronze tier: raw source records in a bucket, plus the fetch orchestration.

A :class:`~composer_bronze.scraper.Scraper` drives any
:class:`~composer_schema.SourceAdapter` and streams its documents into a
:class:`~composer_bronze.bucket.Bucket` as NDJSON, recording each fetch with a
:class:`~composer_bronze.bucket.SnapshotManifest`.
"""

from .bucket import (
    DEFAULT_BUCKET_PATH,
    EXPLICITLY_LOADABLE_STATUSES,
    LOADABLE_STATUSES,
    Bucket,
    LocalBucket,
    Snapshot,
    SnapshotManifest,
)
from .compact import CompactionResult, compact_bucket, compact_source
from .scraper import Scraper, iter_from_bucket, new_snapshot_id

__all__ = [
    "DEFAULT_BUCKET_PATH",
    "EXPLICITLY_LOADABLE_STATUSES",
    "LOADABLE_STATUSES",
    "Bucket",
    "CompactionResult",
    "LocalBucket",
    "Scraper",
    "Snapshot",
    "SnapshotManifest",
    "compact_bucket",
    "compact_source",
    "iter_from_bucket",
    "new_snapshot_id",
]
