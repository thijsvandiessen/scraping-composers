"""Every Wikidata source, against the real query service.

The other tests answer the queries themselves, so they cannot see one the
service refuses: a plan that runs past its 60 s cap, a construct that crashes
its parser (#357), or anything v2 dropped (#520). These skip unless
``COMPOSER_TEST_WIKIDATA_URL`` names the endpoint to ask; ``mise run
test:wikidata`` sets it, and a weekly workflow runs that.
"""

import os
from pathlib import Path

import pytest
from composer_scrapers import REGISTRY, FetchOptions
from composer_scrapers.base import configured

ENDPOINT = os.environ.get("COMPOSER_TEST_WIKIDATA_URL")
CONTACT = os.environ.get("SCRAPER_CONTACT_EMAIL")

pytestmark = pytest.mark.skipif(not ENDPOINT, reason="COMPOSER_TEST_WIKIDATA_URL is not set")


@pytest.mark.parametrize("name", [name for name in REGISTRY if name.startswith("wikidata")])
def test_a_source_fetches_its_first_page(name: str, tmp_path: Path) -> None:
    """Its id queries and one page of each detail query. The sources check the
    answers themselves: too few ids, or a page that misses an item, raises."""
    names = tmp_path / "names.txt"
    names.write_text("Martha Argerich\nHerbert von Karajan\n", encoding="utf-8")
    options = FetchOptions(contact_email=CONTACT, performer_names_path=names, wikidata_sparql_url=ENDPOINT)
    documents = list(configured(REGISTRY[name], options).fetch(max_pages=1))
    assert documents
