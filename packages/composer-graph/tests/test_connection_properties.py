"""Property-based tests for the connections ranking: invariants that must hold
for any neighbourhood, checked without a Neo4j server.

``rank_connections`` takes the rows the snapshot queries return and does all
the ranking and pooling in Python, so these feed it generated rows. The rows
of the claim queries are derived from one generated claim graph, as
``MATCH (f {id: $id})-[r]-(n)`` would see it from each end; that the real
query reads the direction the same way is what ``test_connections.py``
checks against a server.

Neo4j returns rows in whatever order its plan produces, and a re-run of the
snapshot must store the same answer, so nothing here may depend on the order
the rows arrive in.
"""

from __future__ import annotations

import random
import uuid
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Any

from composer_graph.connections import (
    APPEARED_WITH,
    FAMILIES,
    PERFORMED,
    PERFORMED_BY,
    RANKS,
    rank_connections,
)
from composer_graph.rows import CLAIM_TYPES
from composer_models import CLAIMS, ConnectionEdge, ConnectionsPayload
from hypothesis import example, given, settings
from hypothesis import strategies as st

Row = dict[str, Any]

FOCUS = str(uuid.UUID(int=0))
_IDS = [str(uuid.UUID(int=i)) for i in range(1, 13)]
_RELATIONS = (PERFORMED, PERFORMED_BY, APPEARED_WITH)
# has_profession is left out of the claims query (see load.claim_pattern).
_CLAIM_TYPES = sorted(rel for predicate, rel in CLAIM_TYPES.items() if predicate != "has_profession")
_PREDICATES = {rel: predicate for predicate, rel in CLAIM_TYPES.items()}
_SOURCES = ("wikidata", "musicbrainz", "imslp", "viaf")


@dataclass(frozen=True)
class Node:
    id: str
    kind: str  # the node label
    times_performed: int
    appearances: int
    claim_degree: int


@dataclass(frozen=True)
class Claim:
    subject: str
    type: str
    object: str
    sources: tuple[str, ...]


@dataclass(frozen=True)
class Graph:
    nodes: dict[str, Node]
    claims: tuple[Claim, ...]
    performance: dict[str, list[Row]]  # the focus's rows per relation


nodes = st.builds(
    Node,
    id=st.just(""),
    kind=st.sampled_from(("Person", "Ensemble", "Place", "Genre")),
    times_performed=st.integers(0, 40),
    appearances=st.integers(0, 40),
    claim_degree=st.integers(0, 40),
)


def _performance_rows(relation: str) -> st.SearchStrategy[list[Row]]:
    row = st.fixed_dictionaries(
        {
            "id": st.sampled_from(_IDS),
            "kind": st.sampled_from(("Person", "Ensemble")),
            "weight": st.integers(1, 5),
            "roles": st.lists(st.sampled_from(("conductor", "piano", "soprano")), max_size=2),
            # what toFloat(coalesce(n[$reach], 1)) gives: 0 for a hub-less node too
            "reach": st.integers(0, 30).map(float),
        }
    ).map(lambda r: _named(relation, r))
    return st.lists(row, max_size=8, unique_by=lambda r: r["id"])


def _named(relation: str, row: dict[str, Any]) -> Row:
    """The element id and label a performance row carries along with its id."""
    return {**row, "node": f"4:{row['id']}", "label": f"{relation} {row['id'][-2:]}"}


@st.composite
def graphs(draw: st.DrawFn) -> Graph:
    ids = [FOCUS, *_IDS]
    by_id = {node_id: replace(draw(nodes), id=node_id) for node_id in ids}
    claim = st.builds(
        Claim,
        subject=st.sampled_from(ids),
        type=st.sampled_from(_CLAIM_TYPES),
        object=st.sampled_from(ids),
        # no sources: a relationship the loader would carry with an empty list
        sources=st.lists(st.sampled_from(_SOURCES), max_size=3, unique=True).map(tuple),
    ).filter(lambda c: c.subject != c.object)
    # The loader writes one relationship per (subject, predicate, object).
    claims = draw(st.lists(claim, max_size=24, unique_by=lambda c: (c.subject, c.type, c.object)))
    performance = {relation: draw(_performance_rows(relation)) for relation in _RELATIONS}
    return Graph(by_id, tuple(claims), performance)


def claim_rows(graph: Graph, focus: str) -> list[Row]:
    """The ``_CLAIMS`` rows for ``focus``: one per relationship touching it."""
    rows: list[Row] = []
    for claim in graph.claims:
        if focus not in (claim.subject, claim.object):
            continue
        other = graph.nodes[claim.object if claim.subject == focus else claim.subject]
        rows.append(
            {
                "node": f"4:{other.id}",
                "id": other.id,
                "label": f"entity {other.id[-2:]}",
                "kind": other.kind,
                "type": claim.type,
                "direction": "out" if claim.subject == focus else "in",
                "sources": list(claim.sources),
                "times_performed": other.times_performed,
                "appearances": other.appearances,
                "claim_degree": other.claim_degree,
            }
        )
    return rows


def snapshot(
    graph: Graph,
    focus: str = FOCUS,
    *,
    pool_size: int = 100,
    shuffle: Callable[[list[Row]], None] | None = None,
) -> tuple[ConnectionsPayload, dict[str, dict[str, ConnectionEdge]]]:
    performance = {relation: list(rows) for relation, rows in graph.performance.items()}
    claims = claim_rows(graph, focus)
    if shuffle is not None:
        for rows in (*performance.values(), claims):
            shuffle(rows)
    if focus != FOCUS:  # the performance rows are the focus's own
        performance = {relation: [] for relation in _RELATIONS}
    return rank_connections(focus, performance, claims, pool_size=pool_size)


def _key(edge: ConnectionEdge) -> tuple[str, str]:
    return edge["family"], edge["entity_id"]


def _ranked(edges: Iterable[ConnectionEdge], rank: str) -> list[ConnectionEdge]:
    """The reference order: best score first, then weight, then id, then family."""
    return sorted(
        edges, key=lambda e: (-e["scores"][rank], -e["weight"], e["entity_id"], FAMILIES.index(e["family"]))
    )


# --- determinism ---------------------------------------------------------------

# Two influenced_by claims between the same pair, either way round, asserted
# by one source each. Which direction the edge lists was left to the order
# Neo4j returned the rows in; it is now the claim with the smaller subject id.
_MUTUAL = Graph(
    nodes={i: Node(i, "Person", 0, 0, 1) for i in (FOCUS, _IDS[0])},
    claims=(
        Claim(FOCUS, "INFLUENCED_BY", _IDS[0], ("wikidata",)),
        Claim(_IDS[0], "INFLUENCED_BY", FOCUS, ("musicbrainz",)),
    ),
    performance={relation: [] for relation in _RELATIONS},
)


@example(graph=_MUTUAL, pool_size=1, rnd=random.Random(1))
@given(graphs(), st.integers(1, 4), st.randoms(use_true_random=False))
def test_ranking_ignores_row_order(graph: Graph, pool_size: int, rnd: random.Random) -> None:
    """The same neighbourhood gives the same snapshot, edges in the same order,
    whatever order the queries return their rows in."""
    payload, proof = snapshot(graph, pool_size=pool_size)
    again, proof_again = snapshot(graph, pool_size=pool_size, shuffle=lambda rows: rows.reverse())
    shuffled, proof_shuffled = snapshot(graph, pool_size=pool_size, shuffle=rnd.shuffle)
    assert again == payload
    assert shuffled == payload
    assert proof_again == proof_shuffled == proof


# --- budgets ---------------------------------------------------------------------


@given(graphs(), st.integers(1, 4))
def test_pool_keeps_the_best_of_each_relation_under_each_rank(graph: Graph, pool_size: int) -> None:
    """What is kept is exactly the top ``pool_size`` of each relation under
    either ranking: no more, and nothing a better edge was dropped for. The
    weight counts cover every edge, kept or not."""
    everything, _ = snapshot(graph)
    payload, _ = snapshot(graph, pool_size=pool_size)
    relations = {
        *_RELATIONS,
        *(p for e in everything["edges"] for p in e["relations"] if e["family"] == CLAIMS),
    }
    expected: set[tuple[str, str]] = set()
    for relation in relations:
        having = [e for e in everything["edges"] if relation in e["relations"]]
        for rank in RANKS:
            expected.update(_key(e) for e in _ranked(having, rank)[:pool_size])
        if relation in _RELATIONS:
            kept = [e for e in payload["edges"] if e["family"] == relation]
            assert len(kept) <= 2 * pool_size
    assert {_key(e) for e in payload["edges"]} == expected
    assert len(payload["edges"]) <= 2 * pool_size * len(relations)
    assert payload["weights"] == everything["weights"]
    for relation, rows in graph.performance.items():
        counted = Counter(str(row["weight"]) for row in rows)
        assert payload["weights"].get(relation, {}) == dict(counted)


@given(graphs(), st.integers(1, 4), st.integers(0, 4))
def test_a_larger_pool_keeps_a_superset_in_the_same_order(graph: Graph, small: int, more: int) -> None:
    smaller, _ = snapshot(graph, pool_size=small)
    larger, _ = snapshot(graph, pool_size=small + more)
    kept = {_key(e) for e in smaller["edges"]}
    assert kept <= {_key(e) for e in larger["edges"]}
    assert [_key(e) for e in larger["edges"] if _key(e) in kept] == [_key(e) for e in smaller["edges"]]


def _row(entity_id: str, relation: str) -> Row:
    return _named(relation, {"id": entity_id, "kind": "Person", "weight": 1, "roles": [], "reach": 0.0})


# One neighbour both ways round: the focus played their music and they played
# the focus's. Both edges went into the proof dict under the one element id,
# so one of them was stored without its roles and works.
_BOTH_WAYS = Graph(
    nodes={FOCUS: Node(FOCUS, "Person", 0, 0, 1)},
    claims=(),
    performance={
        PERFORMED: [_row(_IDS[0], PERFORMED)],
        PERFORMED_BY: [_row(_IDS[0], PERFORMED_BY)],
        APPEARED_WITH: [],
    },
)


@example(graph=_BOTH_WAYS)
@given(graphs())
def test_every_kept_performance_edge_gets_its_proof(graph: Graph) -> None:
    """The payload is ranked by affinity, and the proof dict hands out each of
    its edges that has a proof query, once, to be filled in. ``appeared_with``
    has none: its roles come with the edge."""
    payload, proof = snapshot(graph)
    assert payload["edges"] == _ranked(payload["edges"], "affinity")
    handed_out = [edge for by_node in proof.values() for edge in by_node.values()]
    kept = [e for e in payload["edges"] if e["family"] in (PERFORMED, PERFORMED_BY)]
    assert sorted(map(id, handed_out)) == sorted(map(id, kept))
    for family, by_node in proof.items():
        for node, edge in by_node.items():
            assert (edge["family"], node) == (family, f"4:{edge['entity_id']}")


# --- reach -----------------------------------------------------------------------


def _pairs(edges: list[ConnectionEdge]) -> Iterable[tuple[ConnectionEdge, ConnectionEdge]]:
    """Each pair of edges of one family and weight, in ranked order."""
    for i, a in enumerate(edges):
        for b in edges[i + 1 :]:
            if a["family"] == b["family"] and a["weight"] == b["weight"]:
                yield a, b


@given(graphs())
def test_reach_orders_equal_performance_edges(graph: Graph) -> None:
    """Between two performance edges of the same weight, the neighbour with the
    larger reach (``times_performed``, ``performances``, ``appearances``) never
    ranks higher on affinity: the hub everyone plays is the less telling
    pairing. A reach below 1 counts as 1, so the raw weight decides."""
    payload, _ = snapshot(graph)
    reach = {(r, row["id"]): max(row["reach"], 1.0) for r, rows in graph.performance.items() for row in rows}
    for a, b in _pairs([e for e in payload["edges"] if e["family"] != CLAIMS]):
        assert reach[_key(a)] <= reach[_key(b)]
        assert a["scores"]["weight"] == b["scores"]["weight"] == float(a["weight"])


@given(graphs())
def test_reach_orders_equal_claim_edges(graph: Graph) -> None:
    """Between two claim edges of the same weight, a place or genre linked to
    more entities (``claim_degree``) never ranks higher, and a person or
    ensemble performed more widely never ranks lower: on Vienna's page
    Beethoven comes before a name nobody has heard, and Vienna says less about
    a person than a small town does."""
    payload, _ = snapshot(graph)
    for a, b in _pairs([e for e in payload["edges"] if e["family"] == CLAIMS]):
        na, nb = graph.nodes[a["entity_id"]], graph.nodes[b["entity_id"]]
        people = ("Person", "Ensemble")
        if na.kind in people and nb.kind in people:
            assert na.times_performed + na.appearances >= nb.times_performed + nb.appearances
        elif na.kind not in people and nb.kind not in people:
            assert max(na.claim_degree, 1) <= max(nb.claim_degree, 1)


# --- symmetry --------------------------------------------------------------------


@given(graphs())
@settings(deadline=None)
def test_a_claim_shows_up_at_both_ends(graph: Graph) -> None:
    """A claim from A to B (A ``student_of`` B) is among A's connections as an
    outgoing claim and among B's as the same predicate, incoming.

    The ontology declares no inverse predicates, so B's page lists A under
    ``student_of`` with direction ``in`` rather than as a ``teacher_of``:
    nothing is invented that no source asserted. When the predicate holds
    both ways between the pair, each end lists it once, and the two ends
    agree on which of the two claims that is."""
    payloads = {node_id: snapshot(graph, node_id)[0] for node_id in graph.nodes}

    def edge(focus: str, neighbour: str) -> ConnectionEdge:
        (found,) = [
            e for e in payloads[focus]["edges"] if e["family"] == CLAIMS and e["entity_id"] == neighbour
        ]
        return found

    for claim in graph.claims:
        if not claim.sources:
            continue
        predicate = _PREDICATES[claim.type]
        forward, backward = edge(claim.subject, claim.object), edge(claim.object, claim.subject)
        assert forward["weight"] == backward["weight"]
        assert {forward["directions"][predicate], backward["directions"][predicate]} == {"in", "out"}
        mutual = any(
            (c.subject, c.type, c.object) == (claim.object, claim.type, claim.subject) and c.sources
            for c in graph.claims
        )
        if not mutual:
            assert forward["directions"][predicate] == "out"
