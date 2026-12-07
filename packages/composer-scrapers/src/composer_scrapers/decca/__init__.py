"""Decca Classics — the recorded catalogue, read from the label's own API.

This source used to be crawled twice over. ``decca`` and ``deccaclassics`` were
two crawl configs pointed at the same seed with the same allow-pattern, running
crawl4ai into an LLM extractor — three passes per page for one of them, one for
the other — and between them they produced 224 and 318 partly-overlapping
recordings, a handful of "concerts" scraped off news pages, and dates like
``2013-08-XX`` that no downstream consumer could read. The composer of a work
was whatever the model made of a marketing blurb.

None of it was necessary. deccaclassics.com is a Next.js front end over a public
GraphQL API that states, per track, the works performed and the function every
contributor was credited under. So this adapter reads the catalogue instead of
interpreting it: **a person becomes a composer here only because the label filed
a track under them as one** — never because a name looked like a composer's.

What the swap buys, measured over a 60-family sample: a level-1 work on 100% of
tracks, an ISRC on 96%, a composer on 87%, a recording location on 82%, and
complete box sets — the rendered page only ever shows disc 1 (see :mod:`.fetch`).

The reading itself is shared with Deutsche Grammophon, which runs on the same
platform: see :mod:`composer_scrapers.universal`, where :mod:`~.universal.urls`
turns the sitemap into the 3575 product families that *are* the catalogue and
:mod:`~.universal.fetch` batches them out of the API.
"""

from __future__ import annotations

from typing import ClassVar

from ..universal import Site, UniversalAdapter
from ..universal.urls import DECCA

__all__ = ["SITE_URL", "DeccaAdapter"]

SITE_URL = DECCA.site_url


class DeccaAdapter(UniversalAdapter):
    """Every recording Decca Classics lists, and everyone credited on one."""

    name = "decca"
    base_url = SITE_URL
    site: ClassVar[Site] = DECCA
