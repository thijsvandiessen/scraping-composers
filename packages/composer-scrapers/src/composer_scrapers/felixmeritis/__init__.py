"""Felix Meritis (Amsterdam), the society's concert programmes from 1832 to 1889.

The Netherlands' main concert series before the Concertgebouw opened, digitised by
the University of Amsterdam and deposited at DANS under CC0
(https://doi.org/10.17026/DANS-2Z9-M5N9). One download, a MySQL dump (see
:mod:`.fetch`), gives:

1. one work mention per work on a programme, carrying the concert and who played
   or sang it (see :mod:`.programmes`), under a title :mod:`.titles` puts into
   English as far as the warehouse needs it;
2. one ``person`` record per composer and known performer.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, datetime

from composer_http import SourceSession

from .. import EntityDocument, HttpSourceAdapter, RefreshCadence, WorkMentionDocument
from .fetch import BASE_URL, fetch_tables
from .programmes import Database

log = logging.getLogger(__name__)

__all__ = ["BASE_URL", "FelixMeritisAdapter"]


class FelixMeritisAdapter(HttpSourceAdapter[EntityDocument | WorkMentionDocument]):
    name = "felixmeritis"
    base_url = BASE_URL
    cadence = RefreshCadence.STATIC
    timeout_s = 300.0  # the dump is 17 MB
    follow_redirects = True  # the archive hands the file out from its storage

    def scrape(
        self, session: SourceSession, max_pages: int | None = None
    ) -> Iterator[EntityDocument | WorkMentionDocument]:
        """Yield every work performed, then the people on the programmes.

        Everything is in one file, so ``max_pages`` is accepted for the interface
        and ignored.
        """
        ingested_at = datetime.now(UTC)
        database = Database(fetch_tables(session))
        count = 0
        for mention in database.mentions():
            count += 1
            yield WorkMentionDocument(
                id=mention.external_id,
                url=mention.raw["url"],
                source_name=self.name,
                ingested_at=ingested_at,
                title=mention.title,
                composer=mention.composer,
                raw=mention.raw,
            )
        log.info("felixmeritis: %d work mentions", count)
        for reason, items in database.left_out.most_common():
            log.info("felixmeritis: %d items left out: %s", items, reason)

        for record in database.records():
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
