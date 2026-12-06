"""Universal Music's label sites — a recorded catalogue, read from its own API.

Universal publishes its classical labels (Decca, Deutsche Grammophon) through
one Next.js front end over one public GraphQL API, which states per track the
works performed and the function every contributor was credited under. So the
adapters here read the catalogue instead of interpreting pages: **a person
becomes a composer only because the label filed a track under them as one** —
never because a name looked like a composer's. (:mod:`composer_scrapers.decca`
says what this replaced and what it bought.)

A label is a :class:`~.urls.Site`, and its adapter a :class:`UniversalAdapter`
pointed at it. The pieces: :mod:`.urls` turns a site's sitemap into the product
families that *are* its catalogue, :mod:`.fetch` batches them out of the API,
:mod:`.products` reads one family as recordings and works, and :mod:`.artists`
accumulates the people credited along the way.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import ClassVar

from composer_http import SourceSession

from .. import EntityDocument, HttpSourceAdapter, RefreshCadence, SourceClaim, WorkMentionDocument
from .artists import Person, Roster
from .fetch import (
    MIN_REQUEST_DELAY_S,
    REQUEST_DELAY_S,
    TIMEOUT_S,
    fetch_artists,
    fetch_families,
    fetch_sitemap,
)
from .products import Recording, WorkMention, recordings
from .urls import Site, artist_slugs, families

log = logging.getLogger(__name__)

__all__ = ["Site", "UniversalAdapter"]


class UniversalAdapter(HttpSourceAdapter[EntityDocument | WorkMentionDocument]):
    """Every recording one label site lists, and everyone credited on one.

    A subclass names its :attr:`site`; :meth:`catalogue` is the hook for a site
    that must not read every family its sitemap lists.
    """

    site: ClassVar[Site]
    cadence = RefreshCadence.YEARLY
    request_delay_s = REQUEST_DELAY_S
    min_request_delay_s = MIN_REQUEST_DELAY_S
    timeout_s = TIMEOUT_S

    def catalogue(self, session: SourceSession, sitemap: str) -> dict[int, str]:
        """Family id -> slug for every family this source reads, in sitemap order."""
        del session
        return families(sitemap, self.site)

    def scrape(
        self, session: SourceSession, max_pages: int | None = None
    ) -> Iterator[EntityDocument | WorkMentionDocument]:
        """The catalogue, as work mentions first and the people on them after.

        ``max_pages`` caps the number of *product families* read, for smoke
        runs. The roster is small and fixed, so it is always read in full — a
        capped run still ends with a complete set of artist pages.

        Mentions are yielded as each family lands rather than collected, so a
        sweep that dies partway still leaves a usable snapshot. The people can
        only come last: an artist's profession is settled by every credit they
        appear under, which is not known until the recordings have been read.
        """
        site = self.site
        ingested_at = datetime.now(UTC)
        roster = Roster()
        sitemap = fetch_sitemap(session, site)
        catalogue = self.catalogue(session, sitemap)
        slugs = artist_slugs(sitemap, site)
        ids = list(catalogue)[:max_pages] if max_pages is not None else list(catalogue)
        log.info("%s: %d product families, %d roster pages", self.name, len(ids), len(slugs))
        mentions = 0
        for family in fetch_families(session, site, ids):
            family_id = family.get("idRaw")
            if not isinstance(family_id, int):
                continue
            for recording in recordings(family, catalogue.get(family_id, str(family_id)), site):
                _collect(roster, recording)
                for mention in recording.mentions:
                    mentions += 1
                    yield _mention_document(self.name, recording, mention, ingested_at)
        for node in fetch_artists(session, site, slugs):
            roster.enrich(node)
        folded = roster.reconcile()
        for person in roster:
            yield _person_document(self.name, site, person, ingested_at)
        log.info(
            "%s: %d work mentions, %d artists (%d heading-only names folded in)",
            self.name,
            mentions,
            len(roster),
            folded,
        )


def _collect(roster: Roster, recording: Recording) -> None:
    """Fold one recording's credits into the roster.

    Composers are added from the recording's composer credits rather than from
    the participant list, which excludes them on purpose — a composer is not a
    performer on their own recording.
    """
    for credit in recording.composers:
        roster.add(credit, composer=True)
    for credit in recording.participants:
        roster.add(credit)
    for credit in recording.production:
        roster.add(credit)
    roster.life_dates(recording.life_dates)


def _mention_document(
    source_name: str, recording: Recording, mention: WorkMention, ingested_at: datetime
) -> WorkMentionDocument:
    """One work on one release.

    The ``raw`` payload is what ``recordings/derive`` reads, and it is shaped
    for it: ``record_key`` is the product, so every work on a release folds into
    one recording rather than one per work, and ``artists`` carries the roles
    that pass already understands. The track detail rides along beside it —
    ISRCs, durations, recording dates and locations that nothing consumes yet,
    but which are the reason to read this API rather than the page.
    """
    return WorkMentionDocument(
        id=f"/products/{recording.product_id}/works/{mention.work_id}",
        url=recording.url,
        source_name=source_name,
        ingested_at=ingested_at,
        title=mention.title,
        composer=mention.composer,
        raw={
            "_source": "scraper",
            "_kind": "recording",
            "record_key": recording.record_key,
            "title": recording.title,
            "release_date": recording.release_date,
            "label": recording.label,
            "catalogue_number": recording.catalogue_number,
            "format": recording.format,
            "url": recording.url,
            "artists": [
                {"name": credit.name, "role": credit.role, "discipline": credit.function or None}
                for credit in recording.participants
            ],
            "work_id": mention.work_id,
            "composers": list(mention.composers),
            "product_id": recording.product_id,
            "family_id": recording.family_id,
            "category": recording.category,
            "tracks": [track.as_raw() for track in mention.tracks],
            "production": [
                {"name": credit.name, "function": credit.function} for credit in recording.production
            ],
        },
    )


def _person_document(source_name: str, site: Site, person: Person, ingested_at: datetime) -> EntityDocument:
    """One artist, with the claims their credits support and nothing more."""
    claims: list[SourceClaim] = []
    profession = person.profession
    if profession is not None:
        claims.append(SourceClaim("has_profession", "profession", profession))
    claims += [SourceClaim("performs_as", value=discipline) for discipline in person.disciplines]
    if person.born:
        claims.append(SourceClaim("born_on", value=person.born))
    if person.died:
        claims.append(SourceClaim("died_on", value=person.died))
    # The catalogue's sort form ("Larrocha, Alicia de") says something the
    # display name does not — where the family name starts.
    if person.sort_name and person.sort_name.casefold() != person.name.casefold():
        claims.append(SourceClaim("also_known_as", value=person.sort_name))
    return EntityDocument(
        id=person.external_id,
        # The artist's own page, when the site publishes one for them.
        url=site.artist_url(person.url_alias) if person.url_alias else None,
        source_name=source_name,
        ingested_at=ingested_at,
        name=person.name,
        kind=person.kind,
        raw={
            "artist_id": person.artist_id,
            "slug": person.url_alias,
            "sort_name": person.sort_name,
            "functions": sorted(person.functions),
            "theme_type": person.theme_type,
            "promoted_artist": person.flagged_composer,
            "bio": person.bio,
        },
        claims=tuple(claims),
    )
