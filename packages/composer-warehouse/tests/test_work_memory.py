"""The match memory gives the answers a fresh search gives, with fewer comparisons."""

from __future__ import annotations

import uuid
from collections.abc import Iterable

import pytest
from composer_models import RawWorkMention
from composer_warehouse.testing import FakeSource, ingest_source, perf_mention
from composer_warehouse.works import (
    Candidate,
    MatchMemory,
    WorkFeatures,
    extract_features,
    memory,
    refresh_candidate,
    resolve,
)
from composer_warehouse.works.match import Best, search
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import select
from sqlalchemy.orm import Session

GROUP = uuid.UUID(int=1)

# Few distinct titles, so that they repeat, tie and conflict.
_TITLES = (
    "Symphony No. 5",
    "Symphony No. 5 in C minor",
    "Symphony No. 5 in C minor, Op. 67",
    "Symphony, Op. 67",
    "Symphony in C",
    "L'ARLESIENNE: SUITE NO. 1",
    "L'Arlésienne, Suite Nr. 2",
    'Suite Nr. 1 aus "L\'Arlésienne"',
    "Te Deum",
    "Te Deum, WAB 45",
    "",
)
_IDENTIFIERS = (("WAB", "45"), ("WAB", "46"), ("wikidata", "Q1"), ("wikidata", "Q2"))
# (what happens, the title mentioned or added, the work numbered, its number)
_steps = st.lists(
    st.tuples(
        st.sampled_from(("mention", "mention", "add", "number")),
        st.sampled_from(_TITLES),
        st.integers(0, 9),
        st.sampled_from(_IDENTIFIERS),
    ),
    max_size=60,
)


@settings(deadline=None)
@given(_steps)
def test_answers_as_a_fresh_search_does(steps: list[tuple[str, str, int, tuple[str, str]]]) -> None:
    """Whatever works are added, or gain a number, between two mentions."""
    matches = MatchMemory()
    candidates: list[Candidate] = []
    for kind, title, position, identifier in steps:
        features = extract_features(title)
        if kind == "mention":
            assert matches.resolve(GROUP, features, candidates) == resolve(features, candidates)
        elif kind == "add":
            candidates.append(Candidate(uuid.uuid4(), features))
        elif candidates:
            work_id = candidates[position % len(candidates)].work_id
            matches.replaced(GROUP, refresh_candidate(candidates, work_id, [identifier]))


def test_a_repeated_title_scores_only_what_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    scored: list[list[int]] = []

    def recording(
        features: WorkFeatures, candidates: list[Candidate], indices: Iterable[int], start: Best
    ) -> Best:
        scored.append(sorted(indices))
        return search(features, candidates, scored[-1], start)

    monkeypatch.setattr(memory, "search", recording)
    titles = ("Te Deum", "Requiem", "Tosca")
    candidates = [Candidate(uuid.uuid4(), extract_features(title)) for title in titles]
    matches = MatchMemory()
    te_deum = extract_features("Te Deum")

    matches.resolve(GROUP, te_deum, candidates)
    matches.resolve(GROUP, te_deum, candidates)
    assert scored == [[0, 1, 2]]

    candidates.append(Candidate(uuid.uuid4(), extract_features("Fidelio")))
    matches.replaced(GROUP, refresh_candidate(candidates, candidates[1].work_id, [("wikidata", "Q1")]))
    matches.resolve(GROUP, te_deum, candidates)
    assert scored[1:] == [[1, 3]]

    # its own match changed: any other work may be the best now
    matches.replaced(GROUP, refresh_candidate(candidates, candidates[0].work_id, [("WAB", "45")]))
    matches.resolve(GROUP, te_deum, candidates)
    assert scored[2:] == [[0, 1, 2, 3]]


def test_groups_are_searched_apart() -> None:
    matches = MatchMemory()
    features = extract_features("Te Deum")
    bruckner = [Candidate(uuid.uuid4(), features)]

    assert matches.resolve(GROUP, features, bruckner).work_id == bruckner[0].work_id
    assert matches.resolve(None, features, []).status == "created"


def test_a_work_created_in_between_can_change_a_repeated_titles_match(session: Session) -> None:
    """The second suite shares the first's words, so the same mention names one
    work before it and is in doubt after: reusing the first answer would be wrong."""
    titles = (
        "L'ARLESIENNE: SUITE NO. 1",
        'Suite Nr. 1 aus "L\'Arlésienne"',
        "L'Arlésienne, Suite Nr. 2",
        'Suite Nr. 1 aus "L\'Arlésienne"',
    )
    records = tuple(perf_mention(str(i), title, "Bizet, Georges", {}) for i, title in enumerate(titles))
    ingest_source(session, FakeSource(records=records))

    statuses = session.scalars(select(RawWorkMention.match_status).order_by(RawWorkMention.external_id))
    assert list(statuses) == ["created", "auto_matched", "created", "needs_review"]


def test_a_number_gained_in_between_reaches_a_repeated_title(session: Session) -> None:
    titles = ("TE DEUM", "Te Deum, WAB 45", "Te Deum, WAB 45")
    records = tuple(perf_mention(str(i), title, "Bruckner, Anton", {}) for i, title in enumerate(titles))
    ingest_source(session, FakeSource(records=records))

    methods = session.scalars(select(RawWorkMention.match_method).order_by(RawWorkMention.external_id))
    assert list(methods) == ["new", "same_title", "catalogue"]
