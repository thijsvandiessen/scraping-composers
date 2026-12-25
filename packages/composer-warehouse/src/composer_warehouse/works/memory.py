"""Remember what a run's matches found, so a repeated title is not compared
with a composer's whole catalogue again.

One source writes a title the same way every time: three quarters of the
mentions in an orchestra's archive repeat a composer and title it already gave.
The answer itself can't be reused, because a work created or numbered since can
change it. What can be reused is the search: a score depends on the two titles
alone, so only the candidates added or changed since need scoring. The result
is always the one :func:`~.match.resolve` gives.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from .extract import WorkFeatures
from .match import Best, Candidate, MatchResult, decide, search


@dataclass(frozen=True)
class _Searched:
    best: Best
    # how many candidates, and how many replacements, the search had seen
    candidates: int
    replacements: int


@dataclass
class MatchMemory:
    """The searches made so far, per candidate group (the composer the works
    are matched under, see ``WorkCandidates.key``) and title features.

    It holds while each group's list only grows at the end and every candidate
    replaced within it is reported to :meth:`replaced`. That is true within one
    run, so a run starts with an empty memory.
    """

    _searched: dict[tuple[uuid.UUID | None, WorkFeatures], _Searched] = field(
        default_factory=dict[tuple[uuid.UUID | None, WorkFeatures], _Searched]
    )
    # group -> the index of each candidate replaced, in order
    _replaced: dict[uuid.UUID | None, list[int]] = field(default_factory=dict[uuid.UUID | None, list[int]])

    def replaced(self, group: uuid.UUID | None, index: int | None) -> None:
        """Note that the candidate at ``index`` has other features now (None: no
        candidate changed)."""
        if index is not None:
            self._replaced.setdefault(group, []).append(index)

    def resolve(
        self, group: uuid.UUID | None, features: WorkFeatures, candidates: list[Candidate]
    ) -> MatchResult:
        """:func:`~.match.resolve` against ``group``'s candidates."""
        replaced = self._replaced.get(group, [])
        earlier = self._searched.get((group, features))
        best = _search_since(earlier, features, candidates, replaced)
        self._searched[(group, features)] = _Searched(best, len(candidates), len(replaced))
        return decide(features, candidates, best)


def _search_since(
    earlier: _Searched | None, features: WorkFeatures, candidates: list[Candidate], replaced: list[int]
) -> Best:
    """The best candidate, scoring only those that ``earlier`` had not seen as
    they are now. When its own best is one of them, that score no longer stands
    and any other may be the best, so all are scored."""
    if earlier is None:
        return search(features, candidates, range(len(candidates)), Best())
    changed = set(replaced[earlier.replacements :])
    if earlier.best.index in changed:
        return search(features, candidates, range(len(candidates)), Best())
    changed.update(range(earlier.candidates, len(candidates)))
    return search(features, candidates, changed, earlier.best) if changed else earlier.best
