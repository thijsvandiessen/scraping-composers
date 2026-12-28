"""End-to-end tests for the dg adapter, over a fake catalogue.

The HTTP layer is replaced at the names the adapters imported. The reading of a
family is ``test_decca_adapter.py``'s; what is DG's own is which families it
reads (its sitemap's, less Decca's) and the source and URLs it reports.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any

import pytest
from composer_schema import EntityDocument, WorkMentionDocument
from composer_scrapers import REGISTRY
from composer_scrapers.dg import SITE_URL, DgAdapter
from composer_scrapers.testing import TEST_OPTIONS
from composer_scrapers.universal.urls import DECCA, DG, Site

_DG_SITEMAP = """<urlset>
  <url><loc>https://www.deutschegrammophon.com/de/katalog/produkte/schumann-dichterliebe-jost-1562</loc></url>
  <url><loc>https://www.deutschegrammophon.com/de/katalog/produkte/mahler-symphony-no-8-solti-10014</loc></url>
  <url><loc>https://www.deutschegrammophon.com/de/kuenstler-innen/christianjost</loc></url>
</urlset>"""

_DECCA_SITEMAP = """<urlset>
  <url><loc>https://www.deccaclassics.com/de/katalog/produkte/mahler-symphony-no-8-solti-10014</loc></url>
  <url><loc>https://www.deccaclassics.com/de/katalog/produkte/verdi-ballo-7</loc></url>
</urlset>"""


def _family(family_id: int, label: str, work: str, composer: str, conductor: str) -> dict[str, Any]:
    def artist(artist_id: int, name: str, slug: str | None = None) -> dict[str, Any]:
        return {"idRaw": artist_id, "screenname": name, "isComposer": False, "urlAlias": slug}

    track = {
        "titleNumber": 1,
        "title": work,
        "works": {"edges": [{"node": {"idRaw": family_id * 10, "name": work, "level": 1}}]},
        "contributors": [
            {"function": "Composer", "artist": artist(family_id + 1, composer)},
            {"function": "Conductor", "artist": artist(family_id + 2, conductor, "christianjost")},
        ],
        "headings": [],
    }
    return {
        "idRaw": family_id,
        "headline": work,
        "releaseDate": "2019-04-12",
        "products": {
            "edges": [
                {
                    "node": {
                        "idRaw": family_id + 100,
                        "sku": f"SKU-{family_id}",
                        "label": label,
                        "configuration": "CD album",
                        "productCategory": {"name": "CD"},
                        "playlist": {"carriers": [{"name": "CD 1", "tracks": [track]}]},
                    }
                }
            ]
        },
    }


CATALOGUE = {
    1562: _family(1562, "Deutsche Grammophon (DG)", "Dichterliebe", "Robert Schumann", "Christian Jost"),
    10014: _family(10014, "Decca", "Symphony No. 8", "Gustav Mahler", "Georg Solti"),
}


@pytest.fixture
def requested() -> list[int]:
    return []


@pytest.fixture(autouse=True)
def fake_site(monkeypatch: pytest.MonkeyPatch, requested: list[int]) -> None:
    def fetch_sitemap(_session: Any, site: Site) -> str:
        return {DG: _DG_SITEMAP, DECCA: _DECCA_SITEMAP}[site]

    def fetch_families(_session: Any, site: Site, ids: Sequence[int]) -> Iterator[dict[str, Any]]:
        assert site == DG
        requested.extend(ids)
        yield from (CATALOGUE[i] for i in ids if i in CATALOGUE)

    def fetch_artists(_session: Any, site: Site, slugs: Sequence[str]) -> Iterator[dict[str, Any]]:
        assert site == DG
        return iter(())

    monkeypatch.setattr("composer_scrapers.universal.fetch_sitemap", fetch_sitemap)
    monkeypatch.setattr("composer_scrapers.dg.fetch_sitemap", fetch_sitemap)
    monkeypatch.setattr("composer_scrapers.universal.fetch_families", fetch_families)
    monkeypatch.setattr("composer_scrapers.universal.fetch_artists", fetch_artists)


def _documents() -> list[EntityDocument | WorkMentionDocument]:
    return list(DgAdapter(TEST_OPTIONS).fetch())


def test_dg_is_registered() -> None:
    assert isinstance(REGISTRY["dg"], DgAdapter)
    assert REGISTRY["dg"].name == "dg"
    assert REGISTRY["dg"].base_url == SITE_URL == "https://www.deutschegrammophon.com/en"


def test_a_family_decca_also_lists_is_left_to_decca(requested: list[int]) -> None:
    """Both sites list 10014 under the same Universal-wide id; reading it here
    too would load one recording under two sources."""
    titles = {d.title for d in _documents() if isinstance(d, WorkMentionDocument)}
    assert requested == [1562]
    assert titles == {"Dichterliebe"}


def test_a_mention_is_reported_as_dg_with_a_dg_url() -> None:
    mention = next(d for d in _documents() if isinstance(d, WorkMentionDocument))
    assert mention.source_name == "dg"
    assert mention.url == (
        "https://www.deutschegrammophon.com/en/catalogue/products/schumann-dichterliebe-jost-1562"
    )
    assert mention.raw["label"] == "Deutsche Grammophon (DG)"
    assert mention.composer == "Robert Schumann"


def test_an_artist_page_is_on_the_dg_host() -> None:
    people = {d.name: d for d in _documents() if isinstance(d, EntityDocument)}
    assert people["Christian Jost"].source_name == "dg"
    assert people["Christian Jost"].url == "https://www.deutschegrammophon.com/en/artists/christianjost"
    assert people["Robert Schumann"].url is None


def test_max_pages_caps_what_is_left_after_the_exclusion(requested: list[int]) -> None:
    list(DgAdapter(TEST_OPTIONS).fetch(max_pages=1))
    assert requested == [1562]
