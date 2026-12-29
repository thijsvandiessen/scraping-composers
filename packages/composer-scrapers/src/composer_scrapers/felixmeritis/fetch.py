"""Downloading the Felix Meritis database from DANS, the Dutch data archive.

The deposit is one MySQL dump of 17 MB, published once and not updated. It is not
mirrored: a run is this one request.
"""

from __future__ import annotations

from composer_http import SourceSession

from .sqldump import Row, read_tables

#: The university's site over the same database, which has a page per concert.
BASE_URL = "https://vondel.humanities.uva.nl/felix"
#: ``new_felix(3).sql`` of https://doi.org/10.17026/DANS-2Z9-M5N9
DUMP_URL = "https://ssh.datastations.nl/api/access/datafile/8177"

TABLES = (
    "concerts",
    "program_items",
    "items2persons",
    "ref_compositions",
    "ref_persons",
    "ref_persons_roles",
    "uris",
)


def fetch_tables(session: SourceSession) -> dict[str, list[Row]]:
    return read_tables(session.get_bytes(DUMP_URL, label="felix.sql").decode("utf-8"), TABLES)
