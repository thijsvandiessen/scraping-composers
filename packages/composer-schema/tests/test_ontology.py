from __future__ import annotations

import pytest
from composer_schema import SourceClaim
from composer_schema.ontology import (
    LITERAL,
    PREDICATES,
    StudyKind,
    Theme,
    UnknownPredicateError,
    check_claim,
    predicates_in,
)


def test_every_predicate_has_a_meaning_and_an_object() -> None:
    for name, entry in PREDICATES.items():
        assert entry.name == name
        assert entry.meaning.strip(), name
        assert entry.objects, name


def test_names_are_unique_snake_case() -> None:
    from composer_schema.ontology import _VOCABULARY  # pyright: ignore[reportPrivateUsage]

    assert len(PREDICATES) == len(_VOCABULARY)
    for name in PREDICATES:
        assert name == name.lower() and " " not in name and "-" not in name, name


def test_every_theme_is_used_and_themes_partition_the_vocabulary() -> None:
    themed = [predicates_in(theme) for theme in Theme]
    assert all(themed)
    assert sum(len(names) for names in themed) == len(PREDICATES)
    assert frozenset().union(*themed) == frozenset(PREDICATES)


def test_relation_theme_is_person_to_person() -> None:
    for name in predicates_in(Theme.RELATION):
        assert PREDICATES[name].objects == {"person"}, name


def test_a_listed_claim_passes() -> None:
    check_claim(SourceClaim("born_on", value="1756-01-27"))
    check_claim(SourceClaim("student_of", "person", "Salieri, Antonio"))
    check_claim(SourceClaim("has_genre", "genre", "opera"))
    check_claim(SourceClaim("has_genre", value="Symphonies"))


def test_an_unlisted_predicate_is_rejected() -> None:
    with pytest.raises(UnknownPredicateError, match="born_at"):
        check_claim(SourceClaim("born_at", value="1756"))


def test_the_wrong_object_kind_is_rejected() -> None:
    with pytest.raises(UnknownPredicateError, match="literal"):
        check_claim(SourceClaim("student_of", value="Salieri"))
    with pytest.raises(UnknownPredicateError, match="place"):
        check_claim(SourceClaim("born_on", "place", "Salzburg"))
    assert LITERAL not in PREDICATES["born_in"].objects


def test_a_teaching_claim_may_carry_its_qualifiers() -> None:
    check_claim(
        SourceClaim(
            "student_of",
            "person",
            "Tabuteau, Marcel",
            qualifiers=(("subject", "oboe"), ("start", "1925"), ("end", "1929"), ("kind", "primary")),
        )
    )


def test_a_qualifier_the_predicate_does_not_allow_is_rejected() -> None:
    with pytest.raises(UnknownPredicateError, match="'subject'"):
        check_claim(SourceClaim("born_on", value="1756", qualifiers=(("subject", "oboe"),)))
    with pytest.raises(UnknownPredicateError, match="'at'"):
        check_claim(SourceClaim("student_of", "person", "Salieri", qualifiers=(("at", "Vienna"),)))


def test_a_study_kind_must_be_one_of_the_listed_kinds() -> None:
    assert {k.value for k in StudyKind} == {"primary", "mentor", "masterclass"}
    with pytest.raises(UnknownPredicateError, match="'lessons'"):
        check_claim(SourceClaim("student_of", "person", "Salieri", qualifiers=(("kind", "lessons"),)))


def test_a_qualifier_stated_twice_is_rejected() -> None:
    with pytest.raises(UnknownPredicateError, match="twice"):
        check_claim(
            SourceClaim("student_of", "person", "Salieri", qualifiers=(("start", "1793"), ("start", "1794")))
        )


def test_only_teaching_and_school_predicates_take_qualifiers_so_far() -> None:
    qualified = {p.name: p.qualifiers for p in PREDICATES.values() if p.qualifiers}
    assert set(qualified) == {"student_of", "teacher_of", "studied_at", "taught_at"}
    assert qualified["studied_at"] == qualified["taught_at"] == {"subject", "start", "end"}
