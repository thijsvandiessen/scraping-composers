"""Works for performed titles the matcher left in review.

A concert programme's title that resembles a known work, but not closely
enough, waits in the review queue with no work of its own. Performed hundreds
of times or once, it was on no composer's work list. Silver keeps it waiting,
because a reviewer may still say which work it is; gold gives the ones that
were performed repeatedly a work, so readers see them.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Hashable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from composer_models import ConcertWork, RawWorkMention, Work, WorkIdentifier, WorkTitle
from composer_models.normalize import MAX_KEY_CHARS, event_uuid
from composer_warehouse.works import WorkFeatures, extract_features, normalize_title
from sqlalchemy import Connection, bindparam, func, insert, select, update

from ._selection import GoldBuild

INSERT_BATCH = 1000


@dataclass
class _Piece:
    """The unresolved mentions of one piece, over all its spellings."""

    composer_id: uuid.UUID
    identity: tuple[Hashable, ...]
    features: WorkFeatures  # of the first spelling seen
    # (mention id, title, source id, first seen, last seen), in mention order
    mentions: list[tuple[int, str, int, datetime, datetime]] = field(
        default_factory=list[tuple[int, str, int, datetime, datetime]]
    )
    identifiers: set[tuple[str, str, int]] = field(default_factory=set[tuple[str, str, int]])
    concerts: set[uuid.UUID] = field(default_factory=set[uuid.UUID])
    performances: Counter[str] = field(default_factory=Counter[str])  # concerts per spelling

    @property
    def title(self) -> str:
        """The spelling to show: the most performed, one printed all in
        capitals only when there is no other."""
        spellings = sorted({title for _, title, *_ in self.mentions})
        return min(spellings, key=lambda t: (t.isupper(), -self.performances[t], t))


def _identity(features: WorkFeatures) -> tuple[Hashable, ...]:
    """What two spellings of one piece share: the title's words in any order
    ("SACRE DU PRINTEMPS, LE") and every number, key and derivation in it."""
    return (
        " ".join(sorted(features.words)) or features.core_title,
        features.work_type,
        features.opus_number,
        features.number,
        features.sequence,
        features.musical_key or features.key_letter,
        features.voices,
        features.count,
        features.year,
        features.derivation,
        tuple(sorted(features.identifiers | features.parent_identifiers)),
    )


def _pieces(gold: Connection) -> list[_Piece]:
    concerts: dict[int, set[uuid.UUID]] = {}
    composers: set[uuid.UUID] = set()
    for mention_id, composer_id, concert_id in gold.execute(
        select(RawWorkMention.id, RawWorkMention.composer_entity_id, ConcertWork.concert_id)
        .join(ConcertWork, ConcertWork.mention_id == RawWorkMention.id)
        .where(RawWorkMention.work_id.is_(None), RawWorkMention.composer_entity_id.is_not(None))
    ):
        if composer_id is not None:  # guaranteed by the WHERE; narrows the type
            concerts.setdefault(mention_id, set()).add(concert_id)
            composers.add(composer_id)

    pieces: dict[tuple[uuid.UUID, tuple[Hashable, ...]], _Piece] = {}
    # A nightly programme repeats its titles; read each spelling once.
    features_of: dict[tuple[str | None, str], WorkFeatures] = {}
    for m in gold.execute(
        select(
            RawWorkMention.id,
            RawWorkMention.composer_entity_id,
            RawWorkMention.raw_composer,
            RawWorkMention.raw_title,
            RawWorkMention.source_id,
            RawWorkMention.first_seen_at,
            RawWorkMention.last_seen_at,
        )
        .where(RawWorkMention.work_id.is_(None), RawWorkMention.composer_entity_id.is_not(None))
        .order_by(RawWorkMention.id)
    ):
        if m.composer_entity_id not in composers:
            continue
        spelling = (m.raw_composer, m.raw_title)
        features = features_of.get(spelling)
        if features is None:
            features = features_of[spelling] = extract_features(m.raw_title, composer=m.raw_composer)
        identity = _identity(features)
        key = (m.composer_entity_id, identity)
        piece = pieces.setdefault(key, _Piece(m.composer_entity_id, identity, features))
        piece.mentions.append((m.id, m.raw_title, m.source_id, m.first_seen_at, m.last_seen_at))
        piece.identifiers.update((scheme, value, m.source_id) for scheme, value in features.identifiers)
        performed = concerts.get(m.id, set())
        piece.concerts |= performed
        piece.performances[m.raw_title] += len(performed)
    return list(pieces.values())


def _work_row(work_id: uuid.UUID, piece: _Piece) -> dict[str, Any]:
    features = piece.features
    first_seen = min(first for *_, first, _ in piece.mentions)
    return {
        "id": work_id,
        "composer_entity_id": piece.composer_id,
        "canonical_title": piece.title,
        "title_key": normalize_title(piece.title),
        "work_type": features.work_type,
        "opus_number": features.opus_number,
        "catalogue_prefix": features.catalogue_prefix,
        "catalogue_number": features.catalogue_number,
        "musical_key": features.musical_key,
        "number": features.number,
        "created_at": first_seen,
        "first_ingested_at": first_seen,
        "last_ingested_at": max(last for *_, last in piece.mentions),
    }


def add_programmed_works(build: GoldBuild, gold: Connection) -> None:
    """Give every unresolved piece on enough concerts a work in gold.

    Its mentions keep their ``match_status`` and candidate, so they still read
    as in review. The work's id comes from its composer and what identifies the
    piece, so it is the same after every promote until a review or a rematch
    resolves the title in silver.
    """
    minimum = build.config.min_programmed_concerts
    if minimum < 1:
        return
    pieces = [piece for piece in _pieces(gold) if len(piece.concerts) >= minimum]
    next_title_id = (gold.scalar(select(func.max(WorkTitle.id))) or 0) + 1
    next_identifier_id = (gold.scalar(select(func.max(WorkIdentifier.id))) or 0) + 1

    works: list[dict[str, Any]] = []
    titles: list[dict[str, Any]] = []
    identifiers: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    for piece in pieces:
        work_id = event_uuid("programmed_work", str(piece.composer_id), repr(piece.identity))
        works.append(_work_row(work_id, piece))
        seen: set[tuple[str, int]] = set()
        for mention_id, title, source_id, first_seen, _ in piece.mentions:
            links.append({"mention_id": mention_id, "resolved_work_id": work_id})
            title_key = normalize_title(title)
            if (title_key, source_id) not in seen:
                seen.add((title_key, source_id))
                titles.append(
                    {
                        "id": next_title_id + len(titles),
                        "work_id": work_id,
                        "title": title,
                        "title_key": title_key,
                        "source_id": source_id,
                        "first_seen_at": first_seen,
                    }
                )
        for scheme, value, source_id in sorted(piece.identifiers):
            identifiers.append(
                {
                    "id": next_identifier_id + len(identifiers),
                    "work_id": work_id,
                    "scheme": scheme,
                    "value": value[:MAX_KEY_CHARS],
                    "source_id": source_id,
                }
            )

    for model, rows in ((Work, works), (WorkTitle, titles), (WorkIdentifier, identifiers)):
        for i in range(0, len(rows), INSERT_BATCH):
            gold.execute(insert(model), rows[i : i + INSERT_BATCH])
    if links:
        mentions = RawWorkMention.__table__
        gold.execute(
            update(mentions)  # pyright: ignore[reportArgumentType]
            .where(mentions.c.id == bindparam("mention_id"))
            .values(work_id=bindparam("resolved_work_id")),
            links,
        )
    build.work_count += len(works)
    build.title_count += len(titles)
    build.programmed_work_count = len(works)
