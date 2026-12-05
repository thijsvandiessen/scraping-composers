"""Property-based tests for the connections budgets: invariants ``_budgeted``
must hold for any ranked list of neighbours, whatever ``limit`` and
``per_relation`` a caller asks for. Pure, so they always run; how the
snapshot's edges are ranked and pooled is tested in ``composer-graph``.
"""

from __future__ import annotations

import uuid
from collections import Counter

from composer_api.crud.connections import RESERVED_PER_RELATION, _budgeted
from composer_api.schemas import ConnectionOut
from hypothesis import given
from hypothesis import strategies as st

_RELATIONS = ("performed", "performed_by", "appeared_with", "born_in", "student_of")


def _item(index: int, relation: str) -> ConnectionOut:
    return ConnectionOut(
        entity_id=uuid.UUID(int=index),
        label=f"neighbour {index}",
        kind="person",
        relation=relation,
        relations=[relation],
        direction="out",
        weight=1,
        score=1.0,
        roles=[],
        via=[],
    )


# ``_budgeted`` takes the items best first; their position is their rank.
ranked = st.lists(st.sampled_from(_RELATIONS), max_size=40).map(
    lambda relations: [_item(i, r) for i, r in enumerate(relations)]
)
limits = st.integers(1, 100)
per_relations = st.one_of(st.none(), st.integers(1, 50))


def _ids(items: list[ConnectionOut]) -> list[uuid.UUID]:
    return [item.entity_id for item in items]


@given(ranked, per_relations, limits)
def test_budgets_are_never_exceeded(items: list[ConnectionOut], per_relation: int | None, limit: int) -> None:
    """No response holds more than ``limit`` neighbours, nor, with
    ``per_relation`` set, more than that of one relation; and what it holds
    keeps the rank order."""
    kept = _budgeted(items, per_relation, limit)
    assert len(kept) <= limit
    if per_relation is not None:
        assert max(Counter(item.relation for item in kept).values(), default=0) <= per_relation
    assert _ids(kept) == sorted(_ids(kept))  # ids were handed out in rank order


@given(ranked, limits)
def test_an_unset_per_relation_reserves_then_fills(items: list[ConnectionOut], limit: int) -> None:
    """Unset, ``per_relation`` caps nothing: the response fills up to ``limit``
    when there are that many, and each relation gets its reserved share
    first, as far as ``limit`` allows."""
    kept = _budgeted(items, None, limit)
    assert len(kept) == min(limit, len(items))
    reserved = [
        i
        for i in range(len(items))
        if sum(1 for j in items[:i] if j.relation == items[i].relation) < RESERVED_PER_RELATION
    ]
    assert set(_ids([items[i] for i in reserved[:limit]])) <= set(_ids(kept))


@given(ranked, per_relations, limits, st.integers(0, 50))
def test_a_larger_limit_keeps_a_superset_in_rank_order(
    items: list[ConnectionOut], per_relation: int | None, limit: int, more: int
) -> None:
    smaller = _budgeted(items, per_relation, limit)
    larger = _budgeted(items, per_relation, limit + more)
    assert set(_ids(smaller)) <= set(_ids(larger))
    assert [i for i in _ids(larger) if i in set(_ids(smaller))] == _ids(smaller)
