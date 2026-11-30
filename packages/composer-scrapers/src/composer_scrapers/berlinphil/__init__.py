"""Berliner Philharmoniker Digital Concert Hall archive (digitalconcerthall.com).

The Digital Concert Hall is the orchestra's video archive — a high-quality,
already-normalized subset of its concerts (works, composers, conductors,
soloists, periods) spanning several decades, not its complete performance
history. Backed by an unauthenticated JSON API (see ``fetch``), it yields two
kinds of record in one pass over every archived concert:

1. one work mention per work performed (``performances``), carrying its first
   composer and title for the resolution pipeline (with conductor/soloists,
   orchestra, period and date kept in ``raw``);
2. one ``person`` (or ``ensemble``) record per distinct artist (``artists``),
   accumulated across all concerts, with their professions and (soloists) the
   instruments/voices they played.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from typing import ClassVar

from composer_http import SourceSession

from .. import EntityDocument, HttpSourceAdapter, RefreshCadence, WorkMentionDocument
from .artists import Artist, artist_record, collect
from .fetch import BASE_URL, MIN_REQUEST_DELAY_S, REQUEST_DELAY_S, iter_concerts
from .performances import performances

log = logging.getLogger(__name__)

__all__ = ["BASE_URL", "BerlinPhilAdapter"]


class BerlinPhilAdapter(HttpSourceAdapter[EntityDocument | WorkMentionDocument]):
    name = "berlinphil"
    base_url = BASE_URL
    # an archive of concerts already given: scraped once
    cadence = RefreshCadence.STATIC
    request_delay_s = REQUEST_DELAY_S
    min_request_delay_s = MIN_REQUEST_DELAY_S
    headers: ClassVar[Mapping[str, str]] = {"Accept-Language": "en"}

    def scrape(
        self, session: SourceSession, max_pages: int | None = None
    ) -> Iterator[EntityDocument | WorkMentionDocument]:
        """Yield every work-performance in the archive (one work mention each),
        then one ``person``/``ensemble`` record per distinct artist seen along the
        way. ``max_pages`` caps the number of concerts fetched, for test runs."""
        ingested_at = datetime.now(UTC)
        registry: dict[str, Artist] = {}
        works = 0
        for concert in iter_concerts(session, max_pages=max_pages):
            collect(concert, registry)
            for mention in performances(concert):
                works += 1
                yield WorkMentionDocument(
                    id=mention.external_id,
                    url=mention.raw.get("url"),
                    source_name=self.name,
                    ingested_at=ingested_at,
                    title=mention.title,
                    composer=mention.composer,
                    raw=mention.raw,
                )
        log.info("berlinphil: %d work-performances, %d artists", works, len(registry))
        for info in registry.values():
            record = artist_record(info)
            yield EntityDocument(
                id=record.external_id,
                url=record.url,
                source_name=self.name,
                ingested_at=ingested_at,
                name=record.name,
                kind=record.kind,
                raw=record.raw,
                claims=record.claims,
            )
