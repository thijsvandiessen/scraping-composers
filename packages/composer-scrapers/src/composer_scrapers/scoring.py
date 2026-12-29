"""The instrumentation claims a stated scoring makes."""

from __future__ import annotations

from composer_schema import SourceClaim
from composer_schema.scoring import read_scoring


def scoring_claims(text: str) -> list[SourceClaim]:
    """``written_for`` and ``includes_instrument`` claims for what *text* names,
    none for a scoring no table reads (``has_scoring`` still carries it)."""
    read = read_scoring(text)
    return [
        SourceClaim(predicate, object_kind="instrumentation", object_label=name)
        for predicate, names in (("written_for", read.written_for), ("includes_instrument", read.includes))
        for name in names
    ]
