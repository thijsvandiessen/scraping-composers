"""Tests for the Deutsche Grammophon site's URLs and sitemap.

DG shares its reading code with Decca (``composer_scrapers.universal``, whose
parsing ``test_decca.py`` covers); what is DG's own is the host the sitemap and
the page URLs are built on.
"""

from __future__ import annotations

from composer_scrapers.universal.urls import DECCA, DG, artist_slugs, families

_SITEMAP = """<?xml version="1.0" encoding="UTF-8"?>
<urlset>
  <url><loc>https://www.deutschegrammophon.com/de/katalog/produkte/schumann-dichterliebe-jost-1562</loc></url>
  <url><loc>https://www.deutschegrammophon.com/en/catalogue/products/schumann-dichterliebe-jost-1562</loc></url>
  <url><loc>https://www.deutschegrammophon.com/de/kuenstler-innen/daniil-trifonov</loc></url>
  <url><loc>https://www.deutschegrammophon.com/de/kuenstler-innen/daniil-trifonov/news</loc></url>
  <url><loc>https://www.deccaclassics.com/de/katalog/produkte/mahler-symphony-no-8-solti-10014</loc></url>
</urlset>
"""


def test_the_sitemap_lists_dg_families_once_whatever_the_language() -> None:
    assert families(_SITEMAP, DG) == {1562: "schumann-dichterliebe-jost-1562"}


def test_a_family_on_another_label_site_is_not_this_sites() -> None:
    assert families(_SITEMAP, DECCA) == {10014: "mahler-symphony-no-8-solti-10014"}


def test_an_artists_subpages_are_not_roster_entries() -> None:
    assert artist_slugs(_SITEMAP, DG) == ["daniil-trifonov"]


def test_the_bare_domain_is_the_same_site() -> None:
    assert DG.path("https://deutschegrammophon.com/de/katalog/produkte/x-1") == "/de/katalog/produkte/x-1"


def test_urls_are_built_on_the_dg_host() -> None:
    assert DG.site_url == "https://www.deutschegrammophon.com/en"
    assert DG.sitemap_url == (
        "https://www.deutschegrammophon.com/sitemap/www.deutschegrammophon.com_sitemap.xml"
    )
    assert DG.product_url("a-1") == "https://www.deutschegrammophon.com/en/catalogue/products/a-1"
    assert DG.artist_url("langlang") == "https://www.deutschegrammophon.com/en/artists/langlang"
