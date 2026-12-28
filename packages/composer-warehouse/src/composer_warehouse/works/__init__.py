"""Work resolution: turn a raw (composer, title) mention into a canonical work.

``extract`` pulls structured features (catalogue/opus numbers, key, type,
number) out of a raw title; ``match`` scores those features against existing
works by the same composer and decides whether to auto-match, flag for review,
or create a new work. The ingest pipeline drives this for every
``RawWorkMention``. ``sources`` reads the catalogue numbers and external ids
a source states outside the title; ``memory`` keeps a run from searching again
for a title it already searched for; ``links`` points parts, arrangements and
versions at the work they derive from.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, field, replace

from composer_models import Entity, RawWorkMention, Source, Work, WorkIdentifier, WorkTitle
from composer_models.normalize import MAX_KEY_CHARS
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .extract import DERIVATIONS, WorkFeatures, extract_features, normalize_title
from .match import (
    AUTO_THRESHOLD,
    EXTERNAL_SCHEMES,
    REVIEW_THRESHOLD,
    Candidate,
    MatchResult,
    best_match,
    classify,
    resolve,
    same_title,
    score,
)
from .memory import MatchMemory
from .sources import (
    CATALOGUE_SOURCES,
    external_ids,
    has_catalogue,
    mention_features,
    part_of,
    structured_catalogue,
)


def add_alias(session: Session, work_id: uuid.UUID, title: str, source_id: int) -> None:
    """Record ``title`` as an alias of a work, once per (work, title, source)."""
    title_key = normalize_title(title)
    exists = session.scalar(
        select(WorkTitle.id).where(
            WorkTitle.work_id == work_id,
            WorkTitle.title_key == title_key,
            WorkTitle.source_id == source_id,
        )
    )
    if exists is None:
        session.add(WorkTitle(work_id=work_id, title=title, title_key=title_key, source_id=source_id))


def add_identifiers(
    session: Session, work_id: uuid.UUID, identifiers: Iterable[tuple[str, str]], source_id: int
) -> None:
    """Record a work's identifiers as one source stated them, once each."""
    for scheme, value in identifiers:
        value = value[:MAX_KEY_CHARS]
        exists = session.scalar(
            select(WorkIdentifier.id).where(
                WorkIdentifier.work_id == work_id,
                WorkIdentifier.scheme == scheme,
                WorkIdentifier.value == value,
                WorkIdentifier.source_id == source_id,
            )
        )
        if exists is None:
            session.add(WorkIdentifier(work_id=work_id, scheme=scheme, value=value, source_id=source_id))


def with_identifiers(features: WorkFeatures, identifiers: Iterable[tuple[str, str]]) -> WorkFeatures:
    """``features`` also carrying ``identifiers`` (a work's accumulated ones)."""
    merged = features.identifiers | frozenset(identifiers)
    return features if merged == features.identifiers else replace(features, identifiers=merged)


def with_opus(features: WorkFeatures, opus: str) -> WorkFeatures:
    """``features`` with the opus a work's column holds: a number, and the letter
    after it when it has one ("66a")."""
    number = opus.rstrip("abcdefghijklmnopqrstuvwxyz")
    return replace(features, opus_number=number, opus_letter=opus[len(number) :] or None)


def refresh_candidate(
    candidates: list[Candidate], work_id: uuid.UUID, identifiers: Iterable[tuple[str, str]]
) -> int | None:
    """Let ``work_id``'s candidate also carry ``identifiers``, in place. Returns
    the index of the candidate replaced, None when nothing changed."""
    for i, candidate in enumerate(candidates):
        if candidate.work_id == work_id:
            merged = with_identifiers(candidate.features, identifiers)
            if merged is not candidate.features:
                candidates[i] = Candidate(work_id, merged)
                return i
            return None
    return None


def remember_opus(
    session: Session, candidates: list[Candidate], work_id: uuid.UUID, mention: WorkFeatures
) -> int | None:
    """Give ``work_id`` the opus a mention matched to it states, when it has none.

    A catalogue number a mention brings is stored as an identifier, so the
    next mention with another number conflicts with the work. An opus has no
    such row, and a work matched by :func:`~.match.same_title` ("Six Romances
    (1893)" taking "6 Romances, Op. 57") would otherwise take "Op. 38" and
    "Op. 28" next. So the opus goes onto the work's ``opus_number`` column,
    which :func:`candidate_rows` reads back, and onto its candidate now, with
    its letter: a suite that takes "Op. 66a" is not the ballet, Op. 66. Returns
    the index of the candidate replaced, None when nothing changed.
    """
    if mention.opus_number is None:
        return None
    opus_number = mention.opus_number + (mention.opus_letter or "")
    for i, candidate in enumerate(candidates):
        if candidate.work_id == work_id:
            if candidate.features.opus_number is None:
                candidates[i] = Candidate(work_id, with_opus(candidate.features, opus_number))
                session.execute(
                    update(Work)
                    .where(Work.id == work_id, Work.opus_number.is_(None))
                    .values(opus_number=opus_number)
                )
                return i
            return None
    return None


def composer_canonicals(session: Session) -> dict[uuid.UUID, uuid.UUID]:
    """Every person linked as a duplicate, mapped to its cluster canonical.

    ``dedupe_persons`` keeps the links a partition, one hop to a root, so the
    mapping needs no walking.
    """
    return {
        entity_id: canonical_id
        for entity_id, canonical_id in session.execute(
            select(Entity.id, Entity.canonical_entity_id).where(
                Entity.kind == "person", Entity.canonical_entity_id.is_not(None)
            )
        )
        if canonical_id is not None
    }


@dataclass
class WorkCandidates:
    """Every work as a match candidate, grouped by *canonical* composer.

    A composer filed twice ("Wolfgang Amadeus Mozart" and the surname-only
    "Mozart", linked by ``dedupe_persons``) is one catalogue, so a mention by
    either is matched against the works of both (#362). ``canonical`` maps a
    duplicate person to its cluster canonical; a composer missing from it is
    its own group.

    ``listings`` holds, per work, the ``(source, external id)`` of every
    record of a :data:`~.sources.CATALOGUE_SOURCES` source resolved to it,
    which :meth:`resolve` reads to keep two records of one catalogue apart.
    """

    groups: dict[uuid.UUID | None, list[Candidate]] = field(
        default_factory=dict[uuid.UUID | None, list[Candidate]]
    )
    canonical: dict[uuid.UUID, uuid.UUID] = field(default_factory=dict[uuid.UUID, uuid.UUID])
    listings: dict[uuid.UUID, set[tuple[str, str]]] = field(
        default_factory=dict[uuid.UUID, set[tuple[str, str]]]
    )

    def key(self, composer_id: uuid.UUID | None) -> uuid.UUID | None:
        """The group a composer's works are matched in."""
        return None if composer_id is None else self.canonical.get(composer_id, composer_id)

    def of(self, composer_id: uuid.UUID | None) -> list[Candidate]:
        """The candidates for a mention by ``composer_id`` (a live list: append
        a work created for it, and the next mention sees it)."""
        return self.groups.setdefault(self.key(composer_id), [])

    def add_listing(self, work_id: uuid.UUID, source: str, external_id: str) -> None:
        """Note that ``source``'s record ``external_id`` resolved to ``work_id``
        (a no-op unless the source is a catalogue)."""
        if source in CATALOGUE_SOURCES:
            self.listings.setdefault(work_id, set()).add((source, external_id))

    def _taken(self, work_id: uuid.UUID | None, source: str, external_id: str) -> bool:
        """Whether another record of ``source`` already holds ``work_id``."""
        return work_id is not None and any(
            listed_source == source and listed_id != external_id
            for listed_source, listed_id in self.listings.get(work_id, ())
        )

    def resolve(
        self,
        features: WorkFeatures,
        composer_id: uuid.UUID | None,
        source: str,
        external_id: str,
        matches: MatchMemory | None = None,
    ) -> MatchResult:
        """:func:`~.match.resolve` against the composer's works, except that a
        catalogue source's record never takes, by title alone, a work another
        record of the same catalogue holds (#184).

        IMSLP lists "Ricercar del quinto tono" and "Ricercar del duodecimo
        tono" as two pages, so they are two works, however alike the titles
        read. When the best fuzzy candidate is held that way the mention is
        resolved again against the works still free, and so finds the right
        one or becomes a work of its own, instead of waiting for a review
        nobody can do at this volume. An identifier (a shared catalogue number
        or Wikidata item) still matches a held work: that is evidence the
        catalogue lists one work twice, which a title is not.

        ``matches`` remembers the run's searches of all the composer's works.
        The second search leaves some of them out, so it is never remembered.
        """
        candidates = self.of(composer_id)
        if matches is None:
            result = resolve(features, candidates)
        else:
            result = matches.resolve(self.key(composer_id), features, candidates)
        if (
            source in CATALOGUE_SOURCES
            and result.method == "title_fuzzy"
            and self._taken(result.candidate_work_id, source, external_id)
        ):
            free = [c for c in candidates if not self._taken(c.work_id, source, external_id)]
            result = resolve(features, free)
        return result


# Ids per ``IN (...)`` list: well under SQLite's bound-parameter limit.
_ID_CHUNK = 10_000


def _chunks(ids: Collection[uuid.UUID]) -> Iterator[list[uuid.UUID]]:
    ordered = sorted(ids)
    for start in range(0, len(ordered), _ID_CHUNK):
        yield ordered[start : start + _ID_CHUNK]


def candidate_rows(
    session: Session, work_ids: Collection[uuid.UUID] | None = None
) -> Iterator[tuple[uuid.UUID, uuid.UUID | None, WorkFeatures]]:
    """Every work as ``(work id, composer id, features)``, or only those in
    ``work_ids``.

    The features are re-read from the canonical title *for its composer* (so a
    bare ``K. 550`` is Köchel again) and carry every identifier stored for the
    work -- the structured catalogue numbers and external ids its sources
    stated, which the title alone would lose on the next run.
    """
    if work_ids is None:
        yield from _candidate_rows(session, None)
    else:
        for chunk in _chunks(work_ids):
            yield from _candidate_rows(session, chunk)


def _candidate_rows(
    session: Session, work_ids: list[uuid.UUID] | None
) -> Iterator[tuple[uuid.UUID, uuid.UUID | None, WorkFeatures]]:
    identifiers = select(WorkIdentifier.work_id, WorkIdentifier.scheme, WorkIdentifier.value)
    works = select(
        Work.id, Work.composer_entity_id, Work.canonical_title, Work.opus_number, Entity.label
    ).outerjoin(Entity, Entity.id == Work.composer_entity_id)
    if work_ids is not None:
        identifiers = identifiers.where(WorkIdentifier.work_id.in_(work_ids))
        works = works.where(Work.id.in_(work_ids))

    stored: dict[uuid.UUID, set[tuple[str, str]]] = {}
    for work_id, scheme, value in session.execute(identifiers):
        stored.setdefault(work_id, set()).add((scheme, value))

    for work_id, composer_id, title, opus_number, composer in session.execute(works):
        features = with_identifiers(extract_features(title, composer=composer), stored.get(work_id, ()))
        if features.opus_number is None and opus_number is not None:
            # an opus a later mention brought (see remember_opus)
            features = with_opus(features, opus_number)
        yield work_id, composer_id, features


def works_by_composers(session: Session, composer_ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
    """The ids of the works filed under any of ``composer_ids``."""
    found: set[uuid.UUID] = set()
    for chunk in _chunks(composer_ids):
        found.update(session.scalars(select(Work.id).where(Work.composer_entity_id.in_(chunk))))
    return found


def load_candidates(session: Session) -> WorkCandidates:
    """Every work as a match candidate, grouped by canonical composer (see
    :class:`WorkCandidates` and :func:`candidate_rows`)."""
    candidates = WorkCandidates(canonical=composer_canonicals(session))
    for work_id, composer_id, features in candidate_rows(session):
        candidates.of(composer_id).append(Candidate(work_id, features))
    for work_id, source, external_id in session.execute(
        select(RawWorkMention.work_id, Source.name, RawWorkMention.external_id)
        .join(Source, Source.id == RawWorkMention.source_id)
        .where(Source.name.in_(CATALOGUE_SOURCES), RawWorkMention.work_id.is_not(None))
    ):
        if work_id is not None:
            candidates.add_listing(work_id, source, external_id)
    return candidates


__all__ = [
    "AUTO_THRESHOLD",
    "CATALOGUE_SOURCES",
    "DERIVATIONS",
    "EXTERNAL_SCHEMES",
    "REVIEW_THRESHOLD",
    "Candidate",
    "MatchMemory",
    "MatchResult",
    "WorkCandidates",
    "WorkFeatures",
    "add_alias",
    "add_identifiers",
    "best_match",
    "candidate_rows",
    "classify",
    "composer_canonicals",
    "external_ids",
    "extract_features",
    "has_catalogue",
    "load_candidates",
    "mention_features",
    "normalize_title",
    "part_of",
    "refresh_candidate",
    "remember_opus",
    "resolve",
    "same_title",
    "score",
    "structured_catalogue",
    "with_identifiers",
    "works_by_composers",
]
