"""Carnegie Hall performance history (data.carnegiehall.org), 1891 to now.

The hall's own archive of its events, published as linked open data under CC0.
Where the orchestra archives hold one orchestra's programmes, this one holds
whoever played the building's three stages, so it is the source for solo recitals and
chamber music. One download of six files (see :mod:`.fetch`), read by
:mod:`.dataset`, gives:

1. one work mention per work at each concert (see :mod:`.programmes` for which
   events count as one), carrying the concert and the work's Wikidata and
   MusicBrainz ids;
2. one ``person`` or ``ensemble`` record per composer and recurring performer
   (see :mod:`.people`).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, datetime

from composer_http import SourceSession

from .. import EntityDocument, HttpSourceAdapter, RefreshCadence, WorkMentionDocument
from . import dataset
from .fetch import BASE_URL, fetch_nodes
from .people import records
from .programmes import concert_programmes, mentions, shared_ids

log = logging.getLogger(__name__)

__all__ = ["BASE_URL", "CarnegieHallAdapter"]


class CarnegieHallAdapter(HttpSourceAdapter[EntityDocument | WorkMentionDocument]):
    name = "carnegiehall"
    base_url = BASE_URL
    cadence = RefreshCadence.YEARLY
    timeout_s = 300.0  # the largest file is 19 MB
    follow_redirects = True  # a release file redirects to GitHub's storage

    def scrape(
        self, session: SourceSession, max_pages: int | None = None
    ) -> Iterator[EntityDocument | WorkMentionDocument]:
        """Yield every work performed, then the people and groups on the programmes.

        The files refer to each other, so a run needs all six: ``max_pages`` is
        accepted for the interface and ignored.
        """
        ingested_at = datetime.now(UTC)
        venues = dataset.venues(fetch_nodes(session, "venue"))
        genres = dataset.labels(fetch_nodes(session, "genre"))
        names = dataset.names(fetch_nodes(session, "entity"))
        works = dataset.works(fetch_nodes(session, "work"))
        events = dataset.events(fetch_nodes(session, "event"), genres)
        programmes, left_out = concert_programmes(
            events, dataset.performances(fetch_nodes(session, "workPerformance")), works, names
        )
        if not programmes:
            raise RuntimeError("carnegiehall: no event reads as a concert")
        log.info("carnegiehall: %d of %d events kept", len(programmes), len(events))
        for reason, count in left_out.most_common():
            log.info("carnegiehall: %d events left out: %s", count, reason)

        shared = shared_ids(works.values())
        count = 0
        for programme in programmes:
            for mention in mentions(programme, works, names, venues, shared):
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
        log.info("carnegiehall: %d work mentions", count)

        for record in records(programmes, works, names):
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
