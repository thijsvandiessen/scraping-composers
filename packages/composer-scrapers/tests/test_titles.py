"""Tests for the title helpers the Dutch and Swedish archives share."""

from __future__ import annotations

import re

import pytest
from composer_scrapers._titles import is_only_a_kind, rewrite


def test_rewrites_apply_in_order_and_leave_no_loose_punctuation() -> None:
    rewrites = [(re.compile("een"), "two"), (re.compile("two"), "three"), (re.compile('"'), " ")]
    assert rewrite(' "een" ,  "vier" ;', rewrites) == "three, vier"


@pytest.mark.parametrize("title", ["Symphony", "Concert Overture", "Songs", "Recitative en Aria", "Lied", ""])
def test_a_title_of_nothing_but_a_kind(title: str) -> None:
    assert is_only_a_kind(title)


@pytest.mark.parametrize(
    "title",
    [
        "Symphony No. 2",
        "Lied in A-dur",
        "Symphony in C",
        "Concertino for clarinet",
        "Norma: Aria",
        "Nocturne Es-dur",
    ],
)
def test_a_title_that_says_more(title: str) -> None:
    assert not is_only_a_kind(title)
