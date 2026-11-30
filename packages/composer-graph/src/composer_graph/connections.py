"""Snapshot every entity's neighbourhood out of Neo4j into gold.

The consumer API's ``/v1/entities/{id}/connections`` serves these snapshots
(:class:`composer_models.EntityConnections`), so production needs no graph
server: Neo4j is where the graph is built and explored, and this module asks
it the connections questions once per entity, right after the load.

What the queries find: a performer reaches the composers it programmed
through its concerts' (or recordings') works, performers billed together
reach each other, and the claims (``born_in``, ``student_of``,
``has_genre``, ...) hang the biographical context off both ends.

Every edge is scored both ways the API ranks:

``weight``
    The raw co-occurrence, which surfaces the famous.
``affinity``
    The weight divided by the square root of the neighbour's reach *in the
    same relation family* — how often a composer is performed at all, how
    many performances a performer gives, how many events a stage partner
    appears at — which demotes the hubs everyone connects to and lets a
    pairing that is *distinctive* come out on top. The reach is stored on
    each node by the loader, one property per family; comparing an edge with
    a reach from another family is the mistake the read path was rewritten
    to stop making.

Claim edges are scored differently, because their weight (how many sources
assert the claim) is almost always one or two. A place, genre or movement is
discounted by how many entities it is linked to — Vienna says less about a
person than a small town does. A person or ensemble is the other way round:
on Vienna's page the people born there are ranked by how widely they are
performed, so Beethoven and Brahms come before a name nobody has heard. A
neighbour linked by several claims (born *and* died there) is one edge, with
all its relations listed.

Only the best ``POOL_SIZE`` edges per relation under each ranking are kept,
with the proof (roles, a few works) for those; the weights of all of them are
counted, so the API can still say how many there were.
"""

import logging
import math
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import batched
from typing import Any, LiteralString, cast

from composer_models import CLAIMS, POOL_SIZE, ConnectionEdge, ConnectionsPayload, EntityConnections
from neo4j import Driver
from sqlalchemy import Table, delete, insert
from sqlalchemy.orm import Session

from .load import claim_pattern
from .rows import CLAIM_TYPES, ENTITY_LABELS, Row

log = logging.getLogger(__name__)

# Relations, in the order the graph should read them.
PERFORMED = "performed"  # this entity performed that composer's music
PERFORMED_BY = "performed_by"  # that performer played this composer's music
APPEARED_WITH = "appeared_with"  # shared a concert or a recording session

RANKS = ("affinity", "weight")
FAMILIES = (PERFORMED, PERFORMED_BY, APPEARED_WITH, CLAIMS)

# Proof snippets carried per edge. Three is enough to show the reader what the
# edge is made of without turning the payload into a concert listing.
VIA_CAP = 3

# Neo4j answers one entity's queries in milliseconds; running a few entities
# at once is what keeps a full snapshot to minutes.
DEFAULT_WORKERS = 8

_KINDS = {label: kind for kind, label in ENTITY_LABELS.items()}
_PREDICATES = {rel_type: predicate for predicate, rel_type in CLAIM_TYPES.items()}

# Performances are counted per event and work (PROGRAMMED.times), not per
# credit: a soloist who also conducted the night is one performance, two roles.
# Each comes with the reach property its affinity is divided by; below 1 it is
# clamped, so a neighbour the loader didn't annotate ranks by its raw weight.
_PERFORMANCE_QUERIES: dict[str, tuple[LiteralString, str]] = {
    PERFORMED: (
        "MATCH (f:$FOCUS {id: $id})-[:PERFORMED_IN]->(e) WITH DISTINCT f, e "
        "MATCH (e)-[pr:PROGRAMMED]->(:Work)-[:COMPOSED_BY]->(n) WHERE n <> f "
        "WITH n, sum(pr.times) AS weight, [] AS roles",
        "times_performed",
    ),
    PERFORMED_BY: (
        "MATCH (f:$FOCUS {id: $id})<-[:COMPOSED_BY]-(:Work)<-[pr:PROGRAMMED]-(e)<-[:PERFORMED_IN]-(n) "
        "WHERE n <> f WITH DISTINCT n, pr "
        "WITH n, sum(pr.times) AS weight, [] AS roles",
        "performances",
    ),
    APPEARED_WITH: (
        "MATCH (f:$FOCUS {id: $id})-[:PERFORMED_IN]->(e)<-[pi:PERFORMED_IN]-(n) "
        "WHERE n <> f "
        "WITH n, count(DISTINCT e) AS weight, collect(DISTINCT pi.role) AS roles",
        "appearances",
    ),
}
_PERFORMANCE_TAIL: LiteralString = """
WHERE weight >= 1
RETURN elementId(n) AS node, n.id AS id, n.label AS label, labels(n)[0] AS kind,
       weight, roles, toFloat(coalesce(n[$reach], 1)) AS reach
"""

# One row per claim relationship; Python collapses them per neighbour
# (``claim_edges``), so the ranking can be tested without a server.
_CLAIMS: LiteralString = """
MATCH (f:$FOCUS {id: $id})-[r:$CLAIMS]-(n)
WHERE n <> f
RETURN elementId(n) AS node, n.id AS id, n.label AS label, labels(n)[0] AS kind,
       type(r) AS type, CASE WHEN startNode(r) = f THEN 'out' ELSE 'in' END AS direction,
       coalesce(r.sources, []) AS sources,
       coalesce(n.times_performed, 0) AS times_performed, coalesce(n.appearances, 0) AS appearances,
       coalesce(n.claim_degree, 1) AS claim_degree
"""

# The proof behind each kept performance edge, in one pass over its paths:
# the performer's roles, and the distinct works with the year they were played
# (or released), for Python to put newest first and cut to three.
_PROOF: dict[str, LiteralString] = {
    PERFORMED: "MATCH (f)-[pi:PERFORMED_IN]->(e)-[:PROGRAMMED]->(w:Work)-[:COMPOSED_BY]->(n)",
    PERFORMED_BY: "MATCH (n)-[pi:PERFORMED_IN]->(e)-[:PROGRAMMED]->(w:Work)-[:COMPOSED_BY]->(f)",
}
_PROOF_TAIL: LiteralString = """
  RETURN collect(DISTINCT pi.role) AS roles,
         collect(DISTINCT [w.title, left(coalesce(e.date, e.release_date), 4)]) AS works
}
RETURN node, roles, works
"""


@dataclass
class SnapshotStats:
    entities: int = 0  # graph nodes asked about
    snapshots: int = 0  # of those with at least one neighbour
    edges: int = 0  # edges kept across all snapshots


def _cypher(template: LiteralString, focus: str) -> LiteralString:
    """Labels and relationship types can't be parameters, so they are formatted
    in — the focus label from ``ENTITY_LABELS``, the types from ``CLAIM_TYPES``,
    never request data. A label is what lets the lookup use the id constraint;
    without one Neo4j scans every node."""
    return cast(LiteralString, template.replace("$FOCUS", focus).replace("$CLAIMS", claim_pattern()))


def _kind(node_label: str) -> str:
    """The gold entity kind a node label stands for (``Person`` -> ``person``)."""
    return _KINDS.get(node_label) or node_label.lower()


class _Snapshotter:
    def __init__(self, driver: Driver, database: str | None) -> None:
        self.driver = driver
        self.database = database

    def run(self, query: LiteralString, **params: Any) -> list[dict[str, Any]]:
        # Notifications off: a claim type no node uses yet draws an "unknown
        # relationship type" warning, which would repeat for every entity.
        with self.driver.session(  # pyright: ignore[reportUnknownMemberType]
            database=self.database, notifications_min_severity="OFF"
        ) as session:
            return [record.data() for record in session.run(query, params)]

    def performance_rows(self, focus: str, entity_id: str, relation: str) -> list[Row]:
        head, reach = _PERFORMANCE_QUERIES[relation]
        return self.run(_cypher(head + _PERFORMANCE_TAIL, focus), id=entity_id, reach=reach)

    def claim_rows(self, focus: str, entity_id: str) -> list[Row]:
        return self.run(_cypher(_CLAIMS, focus), id=entity_id)

    def attach_proof(self, focus: str, entity_id: str, edges: dict[str, dict[str, ConnectionEdge]]) -> None:
        """Hang the roles and a few real performances off each kept performance edge."""
        for relation, pattern in _PROOF.items():
            by_node = edges.get(relation, {})
            if not by_node:
                continue
            query = (
                "MATCH (f:$FOCUS {id: $id}) UNWIND $nodes AS node MATCH (n) WHERE elementId(n) = node "
                "CALL (f, n) { " + pattern + _PROOF_TAIL
            )
            for row in self.run(_cypher(query, focus), id=entity_id, nodes=list(by_node)):
                edge = by_node[row["node"]]
                edge["roles"] = sorted(row["roles"])
                edge["via"] = _newest(row["works"])

    def snapshot(self, focus: str, entity_id: str) -> ConnectionsPayload:
        performance = {
            relation: self.performance_rows(focus, entity_id, relation) for relation in _PERFORMANCE_QUERIES
        }
        payload, proof = rank_connections(entity_id, performance, self.claim_rows(focus, entity_id))
        self.attach_proof(focus, entity_id, proof)
        return payload


def performance_edges(relation: str, rows: Iterable[Row]) -> list[tuple[str, ConnectionEdge]]:
    """(element id, edge) for each row a ``_PERFORMANCE_QUERIES`` query returned."""
    direction = "in" if relation == PERFORMED_BY else "out"
    return [
        (
            row["node"],
            ConnectionEdge(
                family=relation,
                entity_id=row["id"],
                label=row["label"],
                kind=_kind(row["kind"]),
                relations=[relation],
                directions={relation: direction},
                weight=row["weight"],
                scores={
                    "affinity": row["weight"] / math.sqrt(max(row["reach"], 1.0)),
                    "weight": float(row["weight"]),
                },
                roles=sorted(set(row["roles"])),
                via=[],
            ),
        )
        for row in rows
    ]


def _claim_factor(row: Row) -> float:
    """What a claim neighbour's weight is multiplied by for its affinity: a
    person's or ensemble's renown, or the inverse spread of a place or genre."""
    if row["kind"] in ("Person", "Ensemble"):
        return math.log(2 + row["times_performed"] + row["appearances"])
    return 1 / math.sqrt(float(max(row["claim_degree"], 1)))


def claim_edges(entity_id: str, rows: Iterable[Row]) -> list[ConnectionEdge]:
    """One edge per neighbour of ``entity_id``, its claims collapsed, strongest
    claim first, from the per-relationship rows ``_CLAIMS`` returns.

    A neighbour linked by the same predicate both ways (each influenced the
    other) lists it once, with the direction of the claim more sources assert;
    on a tie, of the claim whose subject has the smaller id, so the two ends
    of the pair agree on which claim that is.
    """
    by_neighbour: dict[str, list[Row]] = {}
    for row in rows:
        by_neighbour.setdefault(row["id"], []).append(row)
    edges: list[ConnectionEdge] = []
    for neighbour, claims in by_neighbour.items():
        claims.sort(
            key=lambda c: (-len(c["sources"]), c["type"], entity_id if c["direction"] == "out" else neighbour)
        )
        weight = sum(len(c["sources"]) for c in claims)
        if weight < 1:
            continue
        directions: dict[str, str] = {}
        for claim in claims:
            directions.setdefault(_PREDICATES[claim["type"]], claim["direction"])
        first = claims[0]
        sources = [source for claim in claims for source in claim["sources"]]
        edges.append(
            ConnectionEdge(
                family=CLAIMS,
                entity_id=neighbour,
                label=first["label"],
                kind=_kind(first["kind"]),
                relations=list(directions),
                directions=directions,
                weight=weight,
                scores={"affinity": weight * _claim_factor(first), "weight": float(weight)},
                roles=[],
                via=list(dict.fromkeys(sources))[:VIA_CAP],
            )
        )
    return edges


def _rank_key(rank: str) -> Callable[[ConnectionEdge], tuple[float, int, str, int]]:
    """Best first under ``rank``; ties broken on the weight, then on the id, then
    (an entity can be a neighbour in several families with equal scores) on
    the family, in ``FAMILIES`` order."""
    return lambda e: (-e["scores"][rank], -e["weight"], e["entity_id"], FAMILIES.index(e["family"]))


def rank_connections(
    entity_id: str,
    performance: Mapping[str, Iterable[Row]],
    claims: Iterable[Row],
    *,
    pool_size: int = POOL_SIZE,
) -> tuple[ConnectionsPayload, dict[str, dict[str, ConnectionEdge]]]:
    """One entity's snapshot from the rows its queries returned, no server needed.

    ``performance`` maps each relation in ``_PERFORMANCE_QUERIES`` to its rows,
    ``claims`` holds the per-relationship ``_CLAIMS`` rows. Returns the payload,
    best edge first by affinity, and the kept ``performed`` and ``performed_by``
    edges by family and element id, which ``attach_proof`` fills in (the same
    dicts as in the payload).
    """
    weights: dict[str, Counter[int]] = {}
    kept: dict[str, ConnectionEdge] = {}  # by element id, per family below
    for relation, rows in performance.items():
        found = performance_edges(relation, rows)
        weights[relation] = Counter(edge["weight"] for _, edge in found)
        by_key = {f"{relation}:{node}": edge for node, edge in found}
        for key in _pool(by_key, pool_size):
            kept[key] = by_key[key]
    by_neighbour = {edge["entity_id"]: edge for edge in claim_edges(entity_id, claims)}
    weights[CLAIMS] = Counter(edge["weight"] for edge in by_neighbour.values())
    # Pooled per predicate, so asking for one relation still finds its best
    # edges; the overall best are among those, every edge having a predicate.
    for predicate in sorted({p for edge in by_neighbour.values() for p in edge["relations"]}):
        having = {key: edge for key, edge in by_neighbour.items() if predicate in edge["relations"]}
        weights[predicate] = Counter(edge["weight"] for edge in having.values())
        for key in _pool(having, pool_size):
            kept[f"{CLAIMS}:{key}"] = by_neighbour[key]

    # The proof query looks the neighbour up by element id, which the
    # performance keys carry after the family. Kept per family: a neighbour
    # can be both performed and performed_by, and each edge has its own proof.
    proof: dict[str, dict[str, ConnectionEdge]] = {}
    for key, edge in kept.items():
        if edge["family"] in _PROOF:
            proof.setdefault(edge["family"], {})[key.partition(":")[2]] = edge
    payload = ConnectionsPayload(
        edges=sorted(kept.values(), key=_rank_key("affinity")),
        weights={
            family: {str(weight): n for weight, n in sorted(counts.items())}
            for family, counts in weights.items()
            if counts
        },
    )
    return payload, proof


def _pool(edges: dict[str, ConnectionEdge], pool_size: int = POOL_SIZE) -> set[str]:
    """The keys of the best ``pool_size`` edges under either ranking."""
    keys: set[str] = set()
    for rank in RANKS:
        key = _rank_key(rank)
        keys.update(sorted(edges, key=lambda k: key(edges[k]))[:pool_size])
    return keys


def _newest(works: list[list[str | None]]) -> list[str]:
    """Up to ``VIA_CAP`` "Title (year)" snippets, newest first, undated last."""
    named = sorted(((title, year) for title, year in works if title is not None), key=lambda w: w[0])
    # Stable, so equal years keep the title order; an undated "" sorts last.
    named.sort(key=lambda w: w[1] or "", reverse=True)
    snippets = [f"{title} ({year})" if year else title for title, year in named]
    return list(dict.fromkeys(snippets))[:VIA_CAP]


def _focuses(snapshotter: _Snapshotter) -> Iterator[tuple[str, str]]:
    """(node label, entity id) for every entity node in the graph."""
    for label in ENTITY_LABELS.values():
        for row in snapshotter.run(cast(LiteralString, f"MATCH (n:{label}) RETURN n.id AS id ORDER BY n.id")):
            yield label, row["id"]


def snapshot_connections(
    session: Session,
    driver: Driver,
    *,
    database: str | None = None,
    workers: int = DEFAULT_WORKERS,
) -> SnapshotStats:
    """Replace gold's ``entity_connections`` with a snapshot of the loaded graph.

    Commits. The graph must be the projection of the gold ``session`` is
    bound to, so that every node id is an entity there.
    """
    snapshotter = _Snapshotter(driver, database)
    focuses = list(_focuses(snapshotter))
    stats = SnapshotStats(entities=len(focuses))
    log.info("connections: snapshotting %d entities", len(focuses))

    def one(focus: tuple[str, str]) -> dict[str, Any] | None:
        payload = snapshotter.snapshot(*focus)
        if not payload["edges"]:
            return None
        return {"entity_id": uuid.UUID(focus[1]), "payload": payload}

    # Promote creates the table; a gold promoted before it existed gets it here.
    cast(Table, EntityConnections.__table__).create(session.connection(), checkfirst=True)
    session.execute(delete(EntityConnections))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        rows = (row for row in pool.map(one, focuses) if row is not None)
        for batch in batched(rows, 500):
            session.execute(insert(EntityConnections), list(batch))
            stats.snapshots += len(batch)
            stats.edges += sum(len(row["payload"]["edges"]) for row in batch)
            if stats.snapshots % 5000 < len(batch):
                log.info("connections: %d snapshots written", stats.snapshots)
    session.commit()
    log.info("connections: %d snapshots, %d edges", stats.snapshots, stats.edges)
    return stats
