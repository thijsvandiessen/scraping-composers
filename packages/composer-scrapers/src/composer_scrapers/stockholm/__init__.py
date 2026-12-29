"""Stockholm Concert Database: the city's concerts in every tenth year, 1848 to 1908.

Compiled from newspapers and programmes by Anne Reese Willén (Uppsala University)
and published under CC BY 4.0 (https://doi.org/10.57804/4aej-sk78): opera houses,
churches, salons and the open-air stages alike, in 1848, 1858 and so on. One
download, a Microsoft Access file (:mod:`.fetch`, read by :mod:`.access`), gives:

1. one work mention per work at a concert, carrying the concert and who took part
   (see :mod:`.programmes`), under a title :mod:`.titles` puts into English as far
   as the warehouse needs it;
2. one ``person`` or ``ensemble`` record per composer and recurring performer.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, datetime

from composer_http import SourceSession

from .. import EntityDocument, HttpSourceAdapter, RefreshCadence, WorkMentionDocument
from .fetch import BASE_URL, fetch_database
from .programmes import Database

log = logging.getLogger(__name__)

__all__ = ["BASE_URL", "StockholmAdapter"]


class StockholmAdapter(HttpSourceAdapter[EntityDocument | WorkMentionDocument]):
    name = "stockholm"
    base_url = BASE_URL
    cadence = RefreshCadence.STATIC
    timeout_s = 300.0  # the file is 7 MB
    follow_redirects = True  # the catalogue sends a download on to the university's storage

    def scrape(
        self, session: SourceSession, max_pages: int | None = None
    ) -> Iterator[EntityDocument | WorkMentionDocument]:
        """Yield every work performed, then the people and groups that took part.

        Everything is in one file, so ``max_pages`` is accepted for the interface
        and ignored.
        """
        ingested_at = datetime.now(UTC)
        database = Database(fetch_database(session).table)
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
        if not count:
            raise RuntimeError("stockholm: the database holds no work at a concert")
        log.info("stockholm: %d work mentions", count)
        for reason, performances in database.left_out.most_common():
            log.info("stockholm: %d performances left out: %s", performances, reason)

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
