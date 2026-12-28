"""Downloading Carnegie Hall's performance history from its GitHub release.

The Rose Archives publish the whole dataset as JSON-LD, one gzipped file per
class, and replace the files of one release (``latest-data``) every two weeks.
A run is one GET per file in :data:`FILES`, about 35 MB. None is mirrored: the
files are how a re-run sees new concerts, and there is nothing to resume.
"""

from __future__ import annotations

import gzip
import json
from typing import Any, cast

from composer_http import SourceSession

BASE_URL = "https://data.carnegiehall.org"
RELEASE_URL = "https://github.com/CarnegieHall/linked-data/releases/download/latest-data"

#: The files this source reads, out of the release's thirteen.
FILES = ("venue", "genre", "entity", "work", "event", "workPerformance")

Node = dict[str, Any]


def file_url(name: str) -> str:
    return f"{RELEASE_URL}/{name}.jsonld.gz"


def fetch_nodes(session: SourceSession, name: str) -> list[Node]:
    """Every node of one file. An empty file fails the run: read as "nothing
    here" it would make every concert, work or name in it disappear."""
    body = gzip.decompress(session.get_bytes(file_url(name), label=f"{name}.jsonld.gz"))
    document = cast(dict[str, Any], json.loads(body))
    nodes = cast(list[Node], document.get("@graph") or [])
    if not nodes:
        raise RuntimeError(f"carnegiehall: {name}.jsonld.gz holds no records")
    return nodes
