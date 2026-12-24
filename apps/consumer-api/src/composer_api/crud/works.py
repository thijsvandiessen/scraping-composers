import re
import uuid
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from composer_models import (
    Concert,
    ConcertWork,
    Entity,
    RawWorkMention,
    Recording,
    RecordingWork,
    Source,
    Work,
    WorkIdentifier,
    WorkLink,
    WorkTitle,
)
from composer_schema.text import collapse_ws, strip_diacritics
from sqlalchemy import ColumnElement, Row, Subquery, func, or_, select
from sqlalchemy.orm import Session, aliased

from ..deps import Filters, Pagination, Period
from ..errors import NotFoundError
from ..schemas import (
    ComposerWorkOut,
    ComposerWorksPage,
    DecadeOut,
    MentionOut,
    MentionPage,
    WorkDetail,
    WorkIdentifierOut,
    WorkLinkOut,
    WorkPage,
    WorkProofOut,
    WorkSourceOut,
    WorkSummary,
)
from .common import WORK_ALIAS_CAP, WORK_PROOF_CAP, deep_link, mention_url
from .scoring import work_scoring


def _title_key(title: str) -> str:
    """``title`` without case, accents and punctuation, to compare spellings."""
    return collapse_ws(re.sub(r"[^\w\s]", " ", strip_diacritics(title).lower()))


def identifiers_by_work(db: Session, work_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[WorkIdentifierOut]]:
    """Each work's distinct identifiers (across sources), sorted."""
    found: dict[uuid.UUID, set[tuple[str, str]]] = {}
    if work_ids:
        for work_id, scheme, value in db.execute(
            select(WorkIdentifier.work_id, WorkIdentifier.scheme, WorkIdentifier.value).where(
                WorkIdentifier.work_id.in_(work_ids)
            )
        ):
            found.setdefault(work_id, set()).add((scheme, value))
    return {
        work_id: [WorkIdentifierOut(scheme=scheme, value=value) for scheme, value in sorted(pairs)]
        for work_id, pairs in found.items()
    }


def wikidata_id(identifiers: list[WorkIdentifierOut]) -> str | None:
    return next((i.value for i in identifiers if i.scheme == "wikidata"), None)


def source_filter(source: str) -> ColumnElement[bool]:
    # Uncorrelated IN, matching ``performed_only`` below: joining raw mentions
    # in directly would fan the outer query out by mention count.
    return Work.id.in_(
        select(RawWorkMention.work_id)
        .join(Source, Source.id == RawWorkMention.source_id)
        .where(Source.name == source, RawWorkMention.work_id.is_not(None))
    )


def list_mentions(db: Session, status: str | None, page: int, limit: int) -> MentionPage:
    """Work mentions with the matcher's decision, best-scored first.

    ``status=needs_review`` is the review queue: mentions the matcher wasn't
    confident about, each with its best candidate work.
    """
    resolved = aliased(Work)
    candidate = aliased(Work)
    base = (
        select(RawWorkMention, Source.name, resolved.canonical_title, candidate.canonical_title)
        .join(Source, Source.id == RawWorkMention.source_id)
        .outerjoin(resolved, resolved.id == RawWorkMention.work_id)
        .outerjoin(candidate, candidate.id == RawWorkMention.candidate_work_id)
    )
    if status:
        base = base.where(RawWorkMention.match_status == status)

    total = db.scalar(select(func.count()).select_from(base.subquery()))
    rows = db.execute(
        base.order_by(RawWorkMention.match_score.desc().nulls_last(), RawWorkMention.id)
        .offset((page - 1) * limit)
        .limit(limit)
    ).all()

    items = [
        MentionOut(
            id=mention.id,
            source=source_name,
            composer=mention.raw_composer,
            title=mention.raw_title,
            status=mention.match_status,
            score=mention.match_score,
            method=mention.match_method,
            work_id=mention.work_id,
            work_title=work_title,
            candidate_work_id=mention.candidate_work_id,
            candidate_title=candidate_title,
        )
        for mention, source_name, work_title, candidate_title in rows
    ]
    return MentionPage(items=items, total=total or 0, page=page, limit=limit)


def list_works(
    db: Session, filters: Filters, pager: Pagination, performed_only: bool = False, sort: str = "label"
) -> WorkPage:
    composer = aliased(Entity)
    base = select(Work).outerjoin(composer, composer.id == Work.composer_entity_id)
    if filters.source:
        # Filter on mentions, not on work_titles: ``add_work_title_alias``
        # dedupes aliases by (work, title key) across sources, so a source that
        # re-sights a title another source already recorded gets no work_titles
        # row and its works would go missing here. Every mention carries its
        # source, so this is the complete link.
        base = base.where(source_filter(filters.source))
    if filters.q:
        base = base.where(
            or_(
                Work.canonical_title.ilike(f"%{filters.q}%"),
                composer.label.ilike(f"%{filters.q}%"),
            )
        )
    if performed_only:
        base = base.where(
            Work.id.in_(
                select(RawWorkMention.work_id)
                .join(ConcertWork, ConcertWork.mention_id == RawWorkMention.id)
                .where(RawWorkMention.work_id.is_not(None))
            )
        )

    total = db.scalar(select(func.count()).select_from(base.subquery()))

    mention_counts = (
        select(
            RawWorkMention.work_id.label("work_id"),
            func.count(RawWorkMention.id).label("mention_count"),
        )
        .where(RawWorkMention.work_id.is_not(None))
        .group_by(RawWorkMention.work_id)
        .subquery()
    )
    query = base.add_columns(composer.label, mention_counts.c.mention_count).outerjoin(
        mention_counts, mention_counts.c.work_id == Work.id
    )
    if sort == "mentions":
        query = query.order_by(mention_counts.c.mention_count.desc().nulls_last(), Work.canonical_title)
    else:
        query = query.order_by(Work.canonical_title)
    rows = db.execute(query.offset(pager.offset).limit(pager.limit)).all()

    # all alias titles for the page's works in one query, instead of one
    # query (plus a lazy composer load) per row
    titles_by_work: dict[uuid.UUID, list[str]] = {}
    work_ids = [work.id for work, _composer_label, _count in rows]
    if work_ids:
        for work_id, title in db.execute(
            select(WorkTitle.work_id, WorkTitle.title).where(WorkTitle.work_id.in_(work_ids)).distinct()
        ):
            titles_by_work.setdefault(work_id, []).append(title)

    identifiers = identifiers_by_work(db, work_ids)
    items: list[WorkSummary] = []
    for work, composer_label, mention_count in rows:
        aliases = [title for title in titles_by_work.get(work.id, []) if title != work.canonical_title]
        catalogue = f"{work.catalogue_prefix or ''} {work.catalogue_number or ''}".strip() or None
        work_identifiers = identifiers.get(work.id, [])
        items.append(
            WorkSummary(
                id=work.id,
                canonical_title=work.canonical_title,
                composer_id=work.composer_entity_id,
                composer_label=composer_label,
                work_type=work.work_type,
                opus_number=work.opus_number,
                catalogue=catalogue,
                identifiers=work_identifiers,
                wikidata_id=wikidata_id(work_identifiers),
                musical_key=work.musical_key,
                number=work.number,
                premiere_date=work.premiere_date,
                mention_count=mention_count or 0,
                aliases=aliases,
            )
        )

    return WorkPage(items=items, total=total or 0, page=pager.page, limit=pager.limit)


def _composer_work_counts(composer_id: uuid.UUID, period: Period) -> tuple[Subquery, Subquery, Subquery]:
    """Mentions, concerts and recordings per work, over one composer's works;
    the events only of ``period``, the mentions of all time.

    Restricted to the composer inside each subquery: aggregating every mention
    first and joining after costs a full scan of the table per request.
    """
    of_composer = RawWorkMention.work_id.in_(select(Work.id).where(Work.composer_entity_id == composer_id))
    mentions = (
        select(RawWorkMention.work_id.label("work_id"), func.count(RawWorkMention.id).label("total"))
        .where(of_composer)
        .group_by(RawWorkMention.work_id)
        .subquery()
    )
    concerts = (
        select(
            RawWorkMention.work_id.label("work_id"),
            func.count(func.distinct(ConcertWork.concert_id)).label("total"),
        )
        .join(ConcertWork, ConcertWork.mention_id == RawWorkMention.id)
        .where(of_composer)
        .group_by(RawWorkMention.work_id)
    )
    recordings = (
        select(
            RawWorkMention.work_id.label("work_id"),
            func.count(func.distinct(RecordingWork.recording_id)).label("total"),
        )
        .join(RecordingWork, RecordingWork.mention_id == RawWorkMention.id)
        .where(of_composer)
        .group_by(RawWorkMention.work_id)
    )
    if not period.is_open:
        start, end = period.bounds
        concerts = concerts.join(Concert, Concert.id == ConcertWork.concert_id).where(
            Concert.date >= start, Concert.date < end
        )
        recordings = recordings.join(Recording, Recording.id == RecordingWork.recording_id).where(
            Recording.release_date >= start, Recording.release_date < end
        )
    return mentions, concerts.subquery(), recordings.subquery()


def _concerts_per_decade(db: Session, composer_id: uuid.UUID) -> list[DecadeOut]:
    """The decades with concerts of the composer's works, earliest first."""
    start, end = Period(from_year=1000).bounds
    decade = func.substr(Concert.date, 1, 3)
    rows = db.execute(
        select(decade, func.count(func.distinct(Concert.id)))
        .join(ConcertWork, ConcertWork.concert_id == Concert.id)
        .join(RawWorkMention, RawWorkMention.id == ConcertWork.mention_id)
        .where(
            RawWorkMention.work_id.in_(select(Work.id).where(Work.composer_entity_id == composer_id)),
            Concert.date >= start,
            Concert.date < end,
        )
        .group_by(decade)
        .order_by(decade)
    )
    return [DecadeOut(start=int(d) * 10, concert_count=n) for d, n in rows if d.isdigit()]


@dataclass
class _SourceTally:
    """One source's share of a work's mentions."""

    source_url: str | None = None
    mentions: set[int] = field(default_factory=set[int])
    concerts: set[uuid.UUID] = field(default_factory=set[uuid.UUID])
    recordings: set[uuid.UUID] = field(default_factory=set[uuid.UUID])


def _proof(row: Row[*tuple[Any, ...]]) -> WorkProofOut:
    """Where a mention can be checked: its concert, else its release, else its own page."""
    if row.concert_url or row.date or row.venue:
        url, date, venue = row.concert_url, row.date, row.venue
    elif row.recording_url or row.release_date:
        url, date, venue = row.recording_url, row.release_date, None
    else:
        url, date, venue = mention_url(row.raw), None, None
    return WorkProofOut(source=row.source, source_url=deep_link(url, row.base_url), date=date, venue=venue)


@dataclass
class _WorkEvidence:
    """What the mentions of one work add up to."""

    proof: list[WorkProofOut] = field(default_factory=list[WorkProofOut])
    seen: set[tuple[str, str | None]] = field(default_factory=set[tuple[str, str | None]])
    sources: dict[str, _SourceTally] = field(default_factory=dict[str, _SourceTally])
    titles: Counter[str] = field(default_factory=Counter[str])
    last_performed: str | None = None
    decades: dict[int, set[uuid.UUID]] = field(default_factory=dict[int, set[uuid.UUID]])

    def add_to_decade(self, row: Row[*tuple[Any, ...]]) -> None:
        """Count the mention's concert, if it has one, in its decade."""
        if row.concert_id is not None and row.date and (decade := row.date[:3]).isdigit():
            self.decades.setdefault(int(decade) * 10, set()).add(row.concert_id)

    def decade_list(self) -> list[DecadeOut]:
        return [DecadeOut(start=d, concert_count=len(ids)) for d, ids in sorted(self.decades.items())]

    def add(self, row: Row[*tuple[Any, ...]]) -> None:
        """Count one mention (at one concert or on one recording)."""
        tally = self.sources.setdefault(row.source, _SourceTally())
        if row.id not in tally.mentions:
            tally.mentions.add(row.id)
            self.titles[row.raw_title] += 1
        if row.concert_id is not None:
            tally.concerts.add(row.concert_id)
            self.last_performed = max(filter(None, (self.last_performed, row.date)), default=None)
        if row.recording_id is not None:
            tally.recordings.add(row.recording_id)
        if tally.source_url is None or len(self.proof) < WORK_PROOF_CAP:
            proof = _proof(row)
            tally.source_url = tally.source_url or proof.source_url
            key = (proof.source, proof.source_url)
            if key not in self.seen and len(self.proof) < WORK_PROOF_CAP:
                self.seen.add(key)
                self.proof.append(proof)

    def aliases(self, canonical_title: str) -> list[str]:
        """The other titles, most used first; spellings that differ only in
        case or punctuation are one."""
        shown = {_title_key(canonical_title)}
        found: list[str] = []
        for title, _ in sorted(self.titles.items(), key=lambda t: (-t[1], t[0])):
            if (key := _title_key(title)) not in shown:
                shown.add(key)
                found.append(title)
        return found[:WORK_ALIAS_CAP]

    def source_list(self) -> list[WorkSourceOut]:
        """Every source, the one with the most concerts first."""
        rows = [
            WorkSourceOut(
                source=name,
                source_url=tally.source_url,
                mention_count=len(tally.mentions),
                concert_count=len(tally.concerts),
                recording_count=len(tally.recordings),
            )
            for name, tally in self.sources.items()
        ]
        return sorted(rows, key=lambda r: (-r.concert_count, -r.recording_count, -r.mention_count, r.source))


def _evidence_by_work(
    db: Session, work_ids: list[uuid.UUID], period: Period
) -> dict[uuid.UUID, _WorkEvidence]:
    """The sources, titles and proof of each work, from every mention that
    resolved into it. Mentions are read richest first (a concert or recording
    with a date beats a bare source attribution), so ``WORK_PROOF_CAP`` keeps
    the most useful proof when a popular work has hundreds of mentions. A
    concert or recording outside ``period`` is left out; a catalogue entry has
    no date to judge and stays."""
    found: dict[uuid.UUID, _WorkEvidence] = {}
    if not work_ids:
        return found
    rows = db.execute(
        select(
            RawWorkMention.id,
            RawWorkMention.work_id,
            RawWorkMention.raw_title,
            Source.name.label("source"),
            Source.base_url,
            Concert.id.label("concert_id"),
            Concert.url.label("concert_url"),
            Concert.date,
            Concert.venue,
            Recording.id.label("recording_id"),
            Recording.url.label("recording_url"),
            Recording.release_date,
            RawWorkMention.raw,
        )
        .join(Source, Source.id == RawWorkMention.source_id)
        .outerjoin(ConcertWork, ConcertWork.mention_id == RawWorkMention.id)
        .outerjoin(Concert, Concert.id == ConcertWork.concert_id)
        .outerjoin(RecordingWork, RecordingWork.mention_id == RawWorkMention.id)
        .outerjoin(Recording, Recording.id == RecordingWork.recording_id)
        .where(RawWorkMention.work_id.in_(work_ids))
        .order_by(
            Concert.date.desc().nulls_last(),
            Recording.release_date.desc().nulls_last(),
            RawWorkMention.id,
        )
    ).all()
    for row in rows:
        if row.work_id is None:  # excluded by the IN filter; narrows the nullable column
            continue
        work = found.setdefault(row.work_id, _WorkEvidence())
        work.add_to_decade(row)
        is_event = row.concert_id is not None or row.recording_id is not None
        if not is_event or period.holds(row.date or row.release_date):
            work.add(row)
    return found


def composer_works(
    db: Session, composer_id: uuid.UUID, pager: Pagination, period: Period, sort: str = "label"
) -> ComposerWorksPage:
    """A composer's works, each with its counts, what every source holds on it, and proof.

    ``concerts`` breaks its ties by recordings and ``recordings`` by concerts,
    then both by mentions, so works that were never performed still come in a
    useful order. A ``period`` keeps the works with a concert or recording in it.
    """
    entity = db.get(Entity, composer_id)
    if entity is None or entity.kind != "person":
        raise NotFoundError("composer not found")

    mentions, concerts, recordings = _composer_work_counts(composer_id, period)
    mention_count = func.coalesce(mentions.c.total, 0)
    concert_count = func.coalesce(concerts.c.total, 0)
    recording_count = func.coalesce(recordings.c.total, 0)
    orders = {
        "mentions": [mention_count.desc()],
        "concerts": [concert_count.desc(), recording_count.desc(), mention_count.desc()],
        "recordings": [recording_count.desc(), concert_count.desc(), mention_count.desc()],
    }
    base = (
        select(Work, mention_count, concert_count, recording_count)
        .outerjoin(mentions, mentions.c.work_id == Work.id)
        .outerjoin(concerts, concerts.c.work_id == Work.id)
        .outerjoin(recordings, recordings.c.work_id == Work.id)
        .where(Work.composer_entity_id == composer_id)
    )
    if not period.is_open:
        base = base.where(concert_count + recording_count > 0)
    total = db.scalar(select(func.count()).select_from(base.with_only_columns(Work.id).subquery())) or 0
    rows = db.execute(
        # the id last: pages must not overlap when two works share a title
        base.order_by(*orders.get(sort, []), Work.canonical_title, Work.id)
        .offset(pager.offset)
        .limit(pager.limit)
    ).all()

    work_ids = [work.id for work, *_ in rows]
    evidence = _evidence_by_work(db, work_ids, period)
    identifiers = identifiers_by_work(db, work_ids)
    items: list[ComposerWorkOut] = []
    for work, n_mentions, n_concerts, n_recordings in rows:
        found = evidence.get(work.id, _WorkEvidence())
        items.append(
            ComposerWorkOut(
                id=work.id,
                canonical_title=work.canonical_title,
                work_type=work.work_type,
                opus_number=work.opus_number,
                catalogue=f"{work.catalogue_prefix or ''} {work.catalogue_number or ''}".strip() or None,
                identifiers=identifiers.get(work.id, []),
                wikidata_id=wikidata_id(identifiers.get(work.id, [])),
                musical_key=work.musical_key,
                number=work.number,
                premiere_date=work.premiere_date,
                premiere_place=work.premiere_place,
                aliases=found.aliases(work.canonical_title),
                mention_count=n_mentions,
                concert_count=n_concerts,
                recording_count=n_recordings,
                last_performed=found.last_performed,
                decades=found.decade_list(),
                sources=found.source_list(),
                proof=found.proof,
            )
        )

    return ComposerWorksPage(
        composer_id=entity.id,
        composer_label=entity.label,
        items=items,
        decades=_concerts_per_decade(db, composer_id),
        total=total,
        page=pager.page,
        limit=pager.limit,
    )


def get_work(db: Session, work_id: uuid.UUID) -> WorkDetail:
    work = db.get(Work, work_id)
    if work is None:
        raise NotFoundError("work not found")

    composer_label = None
    if work.composer_entity_id:
        composer = db.get(Entity, work.composer_entity_id)
        if composer:
            composer_label = composer.label

    mention_count = (
        db.scalar(select(func.count(RawWorkMention.id)).where(RawWorkMention.work_id == work_id)) or 0
    )

    titles = db.scalars(select(WorkTitle.title).where(WorkTitle.work_id == work_id).distinct()).all()
    aliases = [t for t in titles if t != work.canonical_title]

    catalogue = f"{work.catalogue_prefix or ''} {work.catalogue_number or ''}".strip() or None

    proofs: list[WorkProofOut] = []
    seen: set[tuple[str, str | None]] = set()
    proof_rows = db.execute(
        select(
            Source.name,
            Source.base_url,
            Concert.url,
            Concert.date,
            Concert.venue,
            Recording.url,
            Recording.release_date,
            RawWorkMention.raw,
        )
        # Explicit left side: without it the leading Source columns make Source
        # the inferred FROM and the join below is ambiguous.
        .select_from(RawWorkMention)
        .join(Source, Source.id == RawWorkMention.source_id)
        .outerjoin(ConcertWork, ConcertWork.mention_id == RawWorkMention.id)
        .outerjoin(Concert, Concert.id == ConcertWork.concert_id)
        .outerjoin(RecordingWork, RecordingWork.mention_id == RawWorkMention.id)
        .outerjoin(Recording, Recording.id == RecordingWork.recording_id)
        .where(RawWorkMention.work_id == work_id)
        .order_by(
            Concert.date.desc().nulls_last(),
            Recording.release_date.desc().nulls_last(),
            RawWorkMention.id,
        )
    ).all()
    for src_name, src_base, c_url, c_date, c_venue, r_url, r_date, raw in proof_rows:
        if len(proofs) >= WORK_PROOF_CAP:
            break
        if c_url or c_date or c_venue:
            proof = WorkProofOut(
                source=src_name, source_url=deep_link(c_url, src_base), date=c_date, venue=c_venue
            )
        elif r_url or r_date:
            proof = WorkProofOut(
                source=src_name, source_url=deep_link(r_url, src_base), date=r_date, venue=None
            )
        else:
            proof = WorkProofOut(
                source=src_name, source_url=deep_link(mention_url(raw), src_base), date=None, venue=None
            )
        key = (proof.source, proof.source_url)
        if key in seen:
            continue
        seen.add(key)
        proofs.append(proof)

    work_identifiers = identifiers_by_work(db, [work_id]).get(work_id, [])
    target = aliased(Work)
    links = [
        WorkLinkOut(relation=relation, work_id=other_id, title=title)
        for relation, other_id, title in db.execute(
            select(WorkLink.relation, target.id, target.canonical_title)
            .join(target, target.id == WorkLink.target_work_id)
            .where(WorkLink.work_id == work_id)
            .order_by(WorkLink.relation, target.canonical_title)
        )
    ]
    derived = [
        WorkLinkOut(relation=relation, work_id=other_id, title=title)
        for relation, other_id, title in db.execute(
            select(WorkLink.relation, target.id, target.canonical_title)
            .join(target, target.id == WorkLink.work_id)
            .where(WorkLink.target_work_id == work_id)
            .order_by(WorkLink.relation, target.canonical_title)
        )
    ]

    return WorkDetail(
        id=work.id,
        canonical_title=work.canonical_title,
        composer_id=work.composer_entity_id,
        composer_label=composer_label,
        work_type=work.work_type,
        opus_number=work.opus_number,
        catalogue=catalogue,
        identifiers=work_identifiers,
        wikidata_id=wikidata_id(work_identifiers),
        musical_key=work.musical_key,
        number=work.number,
        premiere_date=work.premiere_date,
        premiere_place=work.premiere_place,
        mention_count=mention_count,
        aliases=aliases,
        proof=proofs,
        links=links,
        derived=derived,
        scoring=work_scoring(db, work_id),
    )
