"""Property-based tests for person matching: invariants that must hold for any
pair of names and any set of scored edges.

Dedupe compares each candidate pair once, in whatever order blocking yields
it, and rebuilding from bronze must settle on the same people. So a pair's
score and decision may not depend on which side came first, and the
clustering may not depend on the order of its edges.
"""

from __future__ import annotations

import math
import random
import uuid
from dataclasses import replace

from composer_warehouse.persons.cluster import Edge, build_clusters
from composer_warehouse.persons.compare import given_level, year_level
from composer_warehouse.persons.extract import PersonName, comparable, parse_name
from composer_warehouse.persons.fellegi_sunter import log_odds, probability
from composer_warehouse.persons.match import PersonProfile, classify, score
from hypothesis import given, settings
from hypothesis import strategies as st

# --- names -------------------------------------------------------------------

_TOKENS = (
    "Bach", "Johann", "J.", "Sebastian", "S.", "Christian", "C.", "Carl", "Philipp", "Emanuel",
    "van", "von", "de", "Beethoven", "Ludwig", "L.", "Ye", "Xiaogang", "Smith", "John", "Jo",
    "Ed", "Edward", "Ella", "Dvořák", "Antonín", "A.", ",", "-",
)  # fmt: skip
labels = st.lists(st.sampled_from(_TOKENS), min_size=1, max_size=5).map(" ".join)
names = labels.map(parse_name)
years = st.one_of(st.none(), st.integers(1600, 1950))


@st.composite
def profiles(draw: st.DrawFn) -> PersonProfile:
    birth = draw(years)
    death = draw(st.one_of(st.none(), st.integers(1, 90).map(lambda n: birth + n if birth else None)))
    aliases = tuple(draw(st.lists(names, max_size=2)))
    return PersonProfile(draw(names), birth, aliases, death)


@given(st.text())
def test_parse_name_never_raises(label: str) -> None:
    name = parse_name(label)
    assert all(reading.alternates == () for reading in name.alternates)


@given(names, names)
def test_name_comparisons_are_symmetric(a: PersonName, b: PersonName) -> None:
    assert given_level(a, b) == given_level(b, a)
    for ra in a.readings():
        for rb in b.readings():
            assert comparable(ra, rb) == comparable(rb, ra)


@given(years, years)
def test_year_level_is_symmetric(a: int | None, b: int | None) -> None:
    assert year_level(a, b) == year_level(b, a)


@settings(deadline=None)
@given(profiles(), profiles())
def test_score_and_decision_are_symmetric(a: PersonProfile, b: PersonProfile) -> None:
    (ab, method_ab), (ba, method_ba) = score(a, b), score(b, a)
    assert math.isclose(ab, ba, abs_tol=1e-12)
    assert 0.0 <= ab <= 1.0
    assert classify(ab, method_ab) == classify(ba, method_ba)


@settings(deadline=None)
@given(profiles(), profiles(), st.integers(1600, 1950))
def test_agreeing_birth_years_never_lower_the_score(a: PersonProfile, b: PersonProfile, year: int) -> None:
    """Corroboration only helps: giving both sides the same birth year can't
    make them less likely to be one person than giving neither a year."""
    undated = score(replace(a, birth_year=None), replace(b, birth_year=None))[0]
    dated = score(replace(a, birth_year=year), replace(b, birth_year=year))[0]
    assert dated >= undated


# --- match weights -----------------------------------------------------------


@given(st.floats(-200, 200), st.floats(-200, 200))
def test_probability_is_monotone_and_bounded(a: float, b: float) -> None:
    low, high = sorted((a, b))
    assert 0.0 <= probability(low) <= probability(high) <= 1.0


@given(st.floats(-35, 35))
def test_log_odds_inverts_probability(weight: float) -> None:
    # Beyond ~35 bits the posterior is within float precision of 0 or 1.
    assert math.isclose(log_odds(probability(weight)), weight, abs_tol=1e-3)


# --- clustering --------------------------------------------------------------

_ids = st.integers(1, 8).map(lambda n: uuid.UUID(int=n))
_edges = st.lists(
    st.builds(Edge, _ids, _ids, st.sampled_from([0.6, 0.8, 0.9, 0.95, 1.0])).filter(lambda e: e.a != e.b),
    max_size=14,
)
_cannot_link = st.lists(st.tuples(_ids, _ids).filter(lambda p: p[0] != p[1]), max_size=4)


@given(_edges, _cannot_link, st.randoms(use_true_random=False))
def test_clustering_is_independent_of_edge_order(
    edges: list[Edge], cannot_link: list[tuple[uuid.UUID, uuid.UUID]], rnd: random.Random
) -> None:
    shuffled = list(edges)
    rnd.shuffle(shuffled)
    first, second = build_clusters(edges, cannot_link), build_clusters(shuffled, cannot_link)
    assert set(first.clusters) == set(second.clusters)
    assert set(first.refused) == set(second.refused)


@given(_edges, _cannot_link)
def test_clustering_honours_every_constraint(
    edges: list[Edge], cannot_link: list[tuple[uuid.UUID, uuid.UUID]]
) -> None:
    result = build_clusters(edges, cannot_link)
    cluster_of = {member: cluster for cluster in result.clusters for member in cluster}
    # a partition: no record in two clusters
    assert sum(len(c) for c in result.clusters) == len(cluster_of)
    for a, b in cannot_link:
        assert cluster_of.get(a) is None or b not in cluster_of[a]
    refused = set(result.refused)
    assert refused <= set(edges)
    for edge in edges:
        together = edge.a in cluster_of and edge.b in cluster_of[edge.a]
        assert together != (edge in refused)


def _components(edges: list[Edge]) -> set[frozenset[uuid.UUID]]:
    """Connected components by flood fill: the obvious, slow reference."""
    neighbours: dict[uuid.UUID, set[uuid.UUID]] = {}
    for edge in edges:
        neighbours.setdefault(edge.a, set()).add(edge.b)
        neighbours.setdefault(edge.b, set()).add(edge.a)
    seen: set[uuid.UUID] = set()
    components: set[frozenset[uuid.UUID]] = set()
    for start in neighbours:
        if start in seen:
            continue
        component, frontier = {start}, [start]
        while frontier:
            for other in neighbours[frontier.pop()] - component:
                component.add(other)
                frontier.append(other)
        seen |= component
        components.add(frozenset(component))
    return components


@given(_edges)
def test_without_constraints_clusters_are_connected_components(edges: list[Edge]) -> None:
    components = _components(edges)
    result = build_clusters(edges)
    assert set(result.clusters) == components
    assert result.refused == ()
