"""Property-based tests for work matching: invariants that must hold for any
pair of titles, not only the examples ``test_work_matching.py`` spells out.

Rebuilding silver from bronze must settle on the same works whatever order the
sources arrive in, so a score may not depend on which side is the mention and
which the existing work.
"""

from __future__ import annotations

import uuid
from difflib import SequenceMatcher

from composer_warehouse.works.extract import WorkFeatures, extract_features
from composer_warehouse.works.match import (
    AUTO_THRESHOLD,
    Candidate,
    best_match,
    classify,
    resolve,
    same_title,
    score,
    title_ratio,
)
from hypothesis import example, given, settings
from hypothesis import strategies as st

# Title fragments that exercise every branch of the scorer: work types, numbers,
# keys, opus and catalogue numbers, derivation cues, and filler words.
_WORDS = (
    "Symphony", "Sonata", "Concerto", "Mass", "Prelude", "Fugue", "Suite", "Quartet",
    "No.", "Nr.", "1", "2", "5", "9", "40", "in", "C", "D", "E-flat", "G", "minor", "major",
    "Op.", "67", "125", "BWV", "1046", "1048", "1046-1051", "K.", "KV", "550", "Hob.",
    "XVI:52", "D", "944", "arr.", "(from", "Suite)", "Urfassung", "for", "Piano", "Violin",
    "Allegro", "Adagio", "Eroica", "Pathétique", "–", ",", "Brandenburg",
)  # fmt: skip
titles = st.lists(st.sampled_from(_WORDS), min_size=0, max_size=8).map(" ".join)
composers = st.sampled_from([None, "Bach, Johann Sebastian", "Mozart, Wolfgang Amadeus", "Haydn, Joseph"])


@st.composite
def features(draw: st.DrawFn) -> WorkFeatures:
    return extract_features(draw(titles), composer=draw(composers))


@given(st.text(), st.text())
@example("symphony symphony", "no")
def test_title_ratio_is_symmetric(a: str, b: str) -> None:
    # difflib's own ratio gives 0.105 one way and 0.211 the other for the example.
    assert title_ratio(a, b) == title_ratio(b, a)


@given(st.one_of(st.text(), titles), st.one_of(st.text(), titles))
@example("symphony symphony", "no")
@example("sonata " * 40, "sonate " * 40)  # past the 200 characters where difflib drops common ones
def test_title_ratio_is_difflibs(a: str, b: str) -> None:
    # The compiled matcher must not move a single score.
    first, second = sorted((a, b))
    assert title_ratio(a, b) == SequenceMatcher(None, first, second).ratio()


@settings(deadline=None)
@given(features(), features())
@example(extract_features("Symphony Symphony"), extract_features("No."))
# Before title_ratio this pair was "created" one way round and "needs_review" the other.
@example(extract_features("Symphony Symphony Sonata"), extract_features("Symphony No. (from"))
def test_score_is_symmetric(a: WorkFeatures, b: WorkFeatures) -> None:
    assert score(a, b) == score(b, a)


@settings(deadline=None)
@given(features(), features())
def test_score_is_a_probability(a: WorkFeatures, b: WorkFeatures) -> None:
    value, _ = score(a, b)
    assert 0.0 <= value <= 1.0


@settings(deadline=None)
@given(features())
def test_a_work_auto_matches_itself(a: WorkFeatures) -> None:
    assert classify(score(a, a)[0]) == "auto_matched"
    assert score(a, a)[0] >= AUTO_THRESHOLD


@settings(deadline=None)
@given(features(), st.lists(features(), max_size=12))
def test_best_match_is_the_first_best_of_a_full_scan(query: WorkFeatures, pool: list[WorkFeatures]) -> None:
    """The pruned search (#366) answers exactly what scoring every candidate
    in turn answers: the first of the equal best scores, and nothing for an
    all-zero pool."""
    candidates = [Candidate(uuid.UUID(int=i + 1), f) for i, f in enumerate(pool)]
    expected: tuple[float, str, uuid.UUID | None] = (0.0, "new", None)
    for candidate in candidates:
        value, method = score(query, candidate.features)
        if value > expected[0]:
            expected = (value, method, candidate.work_id)
    assert best_match(query, candidates) == expected


@settings(deadline=None)
@given(features(), st.lists(features(), max_size=8))
def test_resolve_follows_the_best_score(query: WorkFeatures, pool: list[WorkFeatures]) -> None:
    candidates = [Candidate(uuid.uuid4(), f) for f in pool]
    best_score, _, best_id = best_match(query, candidates)
    result = resolve(query, candidates)
    if result.method == "same_title":
        # two wordings of the one title the composer has of those words
        # override the fuzzy score (see match.same_title)
        assert result.status == "auto_matched"
        assert result.work_id == result.candidate_work_id == same_title(query, candidates)
        return
    if result.status != classify(best_score):
        # a number that no work has makes a new work, not a review (see match.decide)
        assert (classify(best_score), result.status) == ("needs_review", "created")
        assert query.identifiers or query.opus_number
    if result.status == "auto_matched":
        assert result.work_id == result.candidate_work_id == best_id
    elif result.status == "needs_review":
        assert result.work_id is None
        assert result.candidate_work_id == best_id
    else:
        assert (result.work_id, result.candidate_work_id, result.method) == (None, None, "new")
