"""Property-based tests for folding page-scoped recordings into releases.

Recording keys embed page urls, so their spelling (and the order they sort in)
says nothing about which release a row belongs to. The clustering must be a
function of titles, performers and catalogue numbers alone.
"""

from __future__ import annotations

from typing import Any

from composer_models.normalize import dedup_key
from composer_warehouse.recordings.cluster import Key, catalogue_key, cluster_recordings, participant_key
from hypothesis import example, given
from hypothesis import strategies as st

_rows = st.fixed_dictionaries(
    {
        "title": st.sampled_from(["Messiah", "messiah ", "Mahler 9", None]),
        "catalogue_number": st.sampled_from([None, None, "BIS-2476", "bis 2476", "CHAN-2", "CD 900205"]),
        "participants": st.lists(
            st.sampled_from(
                ["Sir John Eliot Gardiner", "John Eliot Gardiner", "Cecilia Bartoli", "Simon Rattle"]
            ),
            max_size=2,
        ),
    }
)
_keys = st.tuples(st.integers(1, 2), st.text("abcdef", min_size=1, max_size=3))
_pages = st.dictionaries(_keys, _rows, max_size=7)

# The case that found the order dependence: an uncatalogued page sharing a
# conductor with two releases joined whichever release's key sorted first.
_AMBIGUOUS: dict[Key, dict[str, Any]] = {
    (1, "a"): {"title": "Messiah", "catalogue_number": "CHAN-2", "participants": ["Sir John Eliot Gardiner"]},
    (1, "aa"): {"title": "Messiah", "catalogue_number": "BIS-1", "participants": ["Sir John Eliot Gardiner"]},
    (1, "b"): {"title": "Messiah", "catalogue_number": None, "participants": []},
    (1, "c"): {"title": "Messiah", "catalogue_number": None, "participants": ["Sir John Eliot Gardiner"]},
}


def _partition(clusters: list[list[Key]]) -> set[frozenset[Key]]:
    return {frozenset(cluster) for cluster in clusters}


@given(_pages)
def test_every_row_lands_in_exactly_one_cluster(grouped: dict[Key, dict[str, Any]]) -> None:
    clusters = cluster_recordings(grouped)
    assert sorted(key for cluster in clusters for key in cluster) == sorted(grouped)
    assert cluster_recordings(grouped) == clusters  # deterministic


@given(_pages)
def test_a_release_never_holds_two_catalogue_numbers(grouped: dict[Key, dict[str, Any]]) -> None:
    for cluster in cluster_recordings(grouped):
        numbers = {catalogue_key(grouped[key]["catalogue_number"]) for key in cluster} - {None}
        assert len(numbers) <= 1


@given(_pages, st.permutations(range(10)))
@example(_AMBIGUOUS, [1, 0, 2, 3, 4, 5, 6, 7, 8, 9])
def test_clusters_do_not_depend_on_how_keys_are_spelled(
    grouped: dict[Key, dict[str, Any]], order: list[int]
) -> None:
    """Respelling the keys, which reorders them, moves no row to another release."""
    rename = {key: (key[0], f"k{order[i]}") for i, key in enumerate(sorted(grouped))}
    back = {new: old for old, new in rename.items()}
    respelled = cluster_recordings({rename[key]: row for key, row in grouped.items()})
    assert _partition(cluster_recordings(grouped)) == {frozenset(back[k] for k in c) for c in respelled}


@given(_pages, _rows.filter(lambda row: row["title"] is not None))
def test_a_page_with_another_title_changes_nothing(
    grouped: dict[Key, dict[str, Any]], row: dict[str, Any]
) -> None:
    before = _partition(cluster_recordings(grouped))
    unrelated = {**row, "title": "An unrelated album"}
    after = _partition(cluster_recordings({**grouped, (1, "zzz-new"): unrelated}))
    assert after == before | {frozenset({(1, "zzz-new")})}


@given(_pages)
def test_without_conflicts_rows_sharing_a_performer_merge(grouped: dict[Key, dict[str, Any]]) -> None:
    """Where no block holds two catalogue numbers, the clusters are just the
    connected components of the performer links: the behaviour before rows
    linked to two releases were held back."""

    def block(key: Key) -> tuple[int, str] | None:
        title = grouped[key]["title"]
        return (key[0], dedup_key(title)) if title else None

    numbers: dict[tuple[int, str], set[str]] = {}
    for key, row in grouped.items():
        if (b := block(key)) is not None and (number := catalogue_key(row["catalogue_number"])) is not None:
            numbers.setdefault(b, set()).add(number)
    if any(len(found) > 1 for found in numbers.values()):
        return

    components: dict[Key, set[Key]] = {key: {key} for key in grouped}
    for a in grouped:
        for b in grouped:
            performers_a = {participant_key(n) for n in grouped[a]["participants"]} - {""}
            performers_b = {participant_key(n) for n in grouped[b]["participants"]} - {""}
            if a < b and block(a) is not None and block(a) == block(b) and performers_a & performers_b:
                merged = components[a] | components[b]
                for member in merged:
                    components[member] = merged
    assert _partition(cluster_recordings(grouped)) == {frozenset(c) for c in components.values()}


def test_a_row_linked_to_two_releases_joins_neither() -> None:
    clusters = _partition(cluster_recordings(_AMBIGUOUS))
    assert clusters == {
        frozenset({(1, "a")}),
        frozenset({(1, "aa")}),
        frozenset({(1, "b")}),
        frozenset({(1, "c")}),
    }
