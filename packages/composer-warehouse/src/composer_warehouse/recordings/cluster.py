"""Fold a source's page-scoped recordings into one cluster per release.

``derive_recordings`` keys recordings by the LLM's ``record_key``, which embeds
the page url — so an album listed on its own review page *and* on five tag pages
arrives as six recordings. This pass gives them a content identity instead: rows
are blocked by (source, normalized title) and linked when they share a
performer, unless they carry conflicting catalogue numbers, which mark distinct
releases.

The clusters are a function of the links, not of the order they are found in.
Rows sharing a catalogue number and a performer are one release. Rows without
one join the release they are linked to, but only when there is exactly one: a
row that shares a performer with two releases could belong to either, so it is
left out of both rather than handed to whichever sorted first.

Blocking on the title is what keeps genuinely different albums apart. A "top 10
Bach cello suites" round-up yields ten same-titled recordings that share no
performer, so none of them merge.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from itertools import combinations
from typing import Any

from composer_models.normalize import dedup_key

# The recording key ``_group_recordings`` folds mentions into: (source, record key).
Key = tuple[int, str]

# Dropped from a performer's key so "Sir Simon Rattle" and "Simon Rattle" are one
# credit. Local to recordings on purpose: the shared ``dedup_key`` seeds every
# entity id, so it must keep treating the two spellings as written.
_HONORIFICS = frozenset({"sir", "dame", "lord", "lady", "maestro", "maestra"})

_NON_ALPHANUMERIC = re.compile(r"[^a-z0-9]")


def participant_key(name: str) -> str:
    """A performer's identity for clustering and credit dedup: the shared
    ``dedup_key`` with any leading honorifics stripped."""
    tokens = dedup_key(name).split()
    while tokens and tokens[0] in _HONORIFICS:
        tokens = tokens[1:]
    return " ".join(tokens)


def catalogue_key(value: str | None) -> str | None:
    """A label's release id, case- and punctuation-folded ('BIS-2476' -> 'bis2476')."""
    if not value:
        return None
    return _NON_ALPHANUMERIC.sub("", value.lower()) or None


class _UnionFind:
    def __init__(self, keys: Iterable[Key]) -> None:
        self._parent: dict[Key, Key] = {key: key for key in keys}

    def find(self, key: Key) -> Key:
        while self._parent[key] != key:
            self._parent[key] = self._parent[self._parent[key]]
            key = self._parent[key]
        return key

    def union(self, a: Key, b: Key) -> None:
        root_a, root_b = self.find(a), self.find(b)
        if root_a != root_b:
            self._parent[max(root_a, root_b)] = min(root_a, root_b)

    def groups(self) -> list[list[Key]]:
        """Every key exactly once, grouped by cluster, in a deterministic order."""
        members: dict[Key, list[Key]] = defaultdict(list)
        for key in sorted(self._parent):
            members[self.find(key)].append(key)
        return [members[root] for root in sorted(members)]


def _links(grouped: dict[Key, dict[str, Any]]) -> list[tuple[Key, Key]]:
    """Pairs of rows in one (source, normalized title) block sharing a performer."""
    blocks: dict[tuple[int, str], list[Key]] = defaultdict(list)
    for key in sorted(grouped):
        title = grouped[key]["title"]
        if title:
            blocks[(key[0], dedup_key(title))].append(key)

    links: list[tuple[Key, Key]] = []
    for block in blocks.values():
        by_performer: dict[str, list[Key]] = defaultdict(list)
        for key in block:
            for name in grouped[key]["participants"]:
                performer = participant_key(name)
                if performer:
                    by_performer[performer].append(key)
        for members in by_performer.values():
            # every pair, not a star from the first: which releases a row is
            # linked to must not depend on which row sorted first
            links.extend(combinations(dict.fromkeys(members), 2))
    return links


def _releases_reached(catalogues: dict[Key, str | None], links: list[tuple[Key, Key]]) -> dict[Key, int]:
    """For each uncatalogued row, how many releases its group reaches.

    The group is the uncatalogued rows linked among themselves: one that
    reaches a single release joins it as a whole, so it is decided whole.
    """
    loose = _UnionFind(key for key, value in catalogues.items() if value is None)
    for a, b in links:
        if catalogues[a] is None and catalogues[b] is None:
            loose.union(a, b)
    reached: dict[Key, set[str]] = defaultdict(set)
    for a, b in links:
        for row, other in ((a, b), (b, a)):
            other_catalogue = catalogues[other]
            if catalogues[row] is None and other_catalogue is not None:
                reached[loose.find(row)].add(other_catalogue)
    return {key: len(reached[loose.find(key)]) for key, value in catalogues.items() if value is None}


def cluster_recordings(grouped: dict[Key, dict[str, Any]]) -> list[list[Key]]:
    """Group page-scoped recordings into clusters, one per release.

    Rows are only ever compared inside a (source, normalized title) block, and
    are linked when they share a performer. Untitled rows stay on their own.
    Two catalogue numbers never share a cluster, and a row without one joins a
    release only when it is linked to exactly one (see the module docstring).
    """
    catalogues = {key: catalogue_key(data["catalogue_number"]) for key, data in grouped.items()}
    links = _links(grouped)
    reached = _releases_reached(catalogues, links)

    clusters = _UnionFind(grouped)
    for a, b in links:
        cat_a, cat_b = catalogues[a], catalogues[b]
        if cat_a is None and cat_b is None:
            joins = True
        elif cat_a is None or cat_b is None:
            joins = reached[a if cat_a is None else b] == 1
        else:
            joins = cat_a == cat_b
        if joins:
            clusters.union(a, b)
    return clusters.groups()
