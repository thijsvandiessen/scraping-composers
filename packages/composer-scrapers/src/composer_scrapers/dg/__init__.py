"""Deutsche Grammophon — the recorded catalogue, read from Universal's API.

deutschegrammophon.com is the same Universal Music platform as
deccaclassics.com, so this source is :mod:`composer_scrapers.universal` pointed
at another host; everything said there about reading credits rather than pages
holds here.

What does not carry over is the idea that a label site lists its own label.
Both sites show a window onto one shared catalogue, with Universal-wide family
ids: in December 2026 DG's sitemap listed 8401 product families, 2976 of which
Decca's sitemap lists too, under the same ids and slugs. The shared ones are a
mix of labels (in a sample of 24: 10 DG, 9 Decca, 2 Archiv Produktion), so
neither site owns them.

Reading the shared families twice would load each recording under two sources,
and the downstream passes would count one catalogue entry as two that agree. So
this source reads only the families Decca's sitemap does *not* list — about
5400, almost all of them DG and Archiv releases — and leaves the shared ones
where they already were. The Decca sitemap is one extra request per run.
"""

from __future__ import annotations

from typing import ClassVar

from composer_http import SourceSession

from ..universal import Site, UniversalAdapter
from ..universal.fetch import fetch_sitemap
from ..universal.urls import DECCA, DG, families

__all__ = ["SITE_URL", "DgAdapter"]

SITE_URL = DG.site_url


class DgAdapter(UniversalAdapter):
    """Every recording Deutsche Grammophon lists that Decca does not, and everyone credited on one."""

    name = "dg"
    base_url = SITE_URL
    site: ClassVar[Site] = DG

    def catalogue(self, session: SourceSession, sitemap: str) -> dict[int, str]:
        """DG's families, less the ones the ``decca`` source already reads."""
        shared = families(fetch_sitemap(session, DECCA), DECCA)
        return {
            family_id: slug for family_id, slug in families(sitemap, DG).items() if family_id not in shared
        }
