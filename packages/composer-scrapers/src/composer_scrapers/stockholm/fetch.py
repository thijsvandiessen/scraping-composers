"""Downloading the Stockholm Concert Database from the Swedish National Data Service.

The dataset is one Access file of 7 MB, published in 2024 and not updated since. It
is not mirrored: a run is this one request.
"""

from __future__ import annotations

from composer_http import SourceSession

from .access import AccessDatabase

#: The dataset's page, which is also what a record here can link to: the
#: database has no site with a page per concert.
BASE_URL = "https://researchdata.se/en/catalogue/dataset/2024-108"
FILE_URL = (
    "https://api.researchdata.se/dataset/2024-108/1/file/data/Stockholm%20concert%20database%20240322.accdb"
)


def fetch_database(session: SourceSession) -> AccessDatabase:
    return AccessDatabase(session.get_bytes(FILE_URL, label="stockholm.accdb"))
