import uuid
from datetime import datetime

from pydantic import BaseModel


class ErrorOut(BaseModel):
    """Why a request got no answer: nothing by that id, or no data to answer from."""

    detail: str


class ComposerSummary(BaseModel):
    id: uuid.UUID
    label: str
    # A person's name in parts, as ingest split it: "Ludwig" and "Beethoven"
    # of "Ludwig van Beethoven". None for other kinds, and for a name with no
    # safe split (a single name like "Josquin").
    given_name: str | None = None
    surname: str | None = None
    created_at: datetime
    concert_count: int = 0  # concerts participated in (populated in gold)
    recording_count: int = 0  # recordings credited on (populated in gold)

    model_config = {"from_attributes": True}


class ClaimOut(BaseModel):
    predicate: str
    value: str | None
    object_label: str | None
    object_id: uuid.UUID | None = None
    source: str
    # The exact source page the claim came from (e.g. https://www.wikidata.org/wiki/Q255),
    # falling back to the source homepage when the record carries no URL.
    source_url: str | None
    source_external_id: str | None = None  # the source's own id for the subject (e.g. wikidata QID)


class ComposerDetail(BaseModel):
    id: uuid.UUID
    label: str
    # A person's name in parts, as ingest split it: "Ludwig" and "Beethoven"
    # of "Ludwig van Beethoven". None for other kinds, and for a name with no
    # safe split (a single name like "Josquin").
    given_name: str | None = None
    surname: str | None = None
    kind: str
    created_at: datetime
    claims: list[ClaimOut]


class ComposerPage(BaseModel):
    items: list[ComposerSummary]
    total: int
    page: int
    limit: int


class StatsOut(BaseModel):
    entities_total: int
    entities_by_kind: dict[str, int]
    claims: int
    records: int
    records_by_source: dict[str, int]
    works: int
    work_titles: int
    work_mentions: int
    mentions_by_status: dict[str, int]
    persons_linked: int
    person_matches_to_review: int


class EntitySummary(BaseModel):
    id: uuid.UUID
    label: str
    # A person's name in parts, as ingest split it: "Ludwig" and "Beethoven"
    # of "Ludwig van Beethoven". None for other kinds, and for a name with no
    # safe split (a single name like "Josquin").
    given_name: str | None = None
    surname: str | None = None
    kind: str
    created_at: datetime

    model_config = {"from_attributes": True}


class EntityPage(BaseModel):
    items: list[EntitySummary]
    total: int
    page: int
    limit: int


class IncomingClaimOut(BaseModel):
    subject_id: uuid.UUID
    subject_label: str
    predicate: str
    source: str


class EntityDetail(BaseModel):
    id: uuid.UUID
    label: str
    # A person's name in parts, as ingest split it: "Ludwig" and "Beethoven"
    # of "Ludwig van Beethoven". None for other kinds, and for a name with no
    # safe split (a single name like "Josquin").
    given_name: str | None = None
    surname: str | None = None
    kind: str
    created_at: datetime
    canonical_entity_id: uuid.UUID | None
    claims: list[ClaimOut]
    incoming_total: int
    incoming: list[IncomingClaimOut]


class WorkIdentifierOut(BaseModel):
    """A strong key for a work: a catalogue number (scheme ``BWV``, ``KV``,
    ``Hob``...) or an external id (``wikidata``, ``musicbrainz``, ``iswc``)."""

    scheme: str
    value: str


class WorkLinkOut(BaseModel):
    """A part/arrangement/version relation: ``relation`` is ``part_of``,
    ``arrangement_of`` or ``version_of``, read from the derived work."""

    relation: str
    work_id: uuid.UUID
    title: str


class WorkSummary(BaseModel):
    id: uuid.UUID
    canonical_title: str
    composer_id: uuid.UUID | None
    composer_label: str | None
    work_type: str | None
    opus_number: str | None
    catalogue: str | None
    identifiers: list[WorkIdentifierOut] = []
    wikidata_id: str | None = None
    musical_key: str | None
    number: int | None
    premiere_date: str | None
    mention_count: int
    aliases: list[str]


class WorkPage(BaseModel):
    items: list[WorkSummary]
    total: int
    page: int
    limit: int


class WorkProofOut(BaseModel):
    source: str
    source_url: str | None
    date: str | None = None
    venue: str | None = None


class WorkSourceOut(BaseModel):
    """What one source holds on a work."""

    source: str
    source_url: str | None  # its page for the work's latest concert or release, or a page of its own
    mention_count: int
    concert_count: int
    recording_count: int


class ScoringInstrumentOut(BaseModel):
    """One instrumentation category a work's sources state, and which ones."""

    id: uuid.UUID  # the ``instrumentation`` entity
    label: str
    sources: list[str]


class ScoringPartOut(BaseModel):
    """One part as a source lists it: "Horn (4)" is instrument horn, count 4."""

    stated: str | None  # the source's own wording, or its item label
    instrument: str | None  # the category, when the table knows the name
    count: int | None = None
    solo: bool = False


class ScoringSourceOut(BaseModel):
    """One source's part-by-part list for the work."""

    source: str
    source_url: str | None
    parts: list[ScoringPartOut]


class WorkScoringOut(BaseModel):
    """What the work is scored for, read from the source entities linked to it.

    ``written_for`` is what the work is *for* (an orchestra, a violin and a
    piano); ``includes`` the instruments it uses (an orchestral work's flutes).
    ``sources`` keeps each source's own list with counts, which no two sources
    are merged across.
    """

    written_for: list[ScoringInstrumentOut] = []
    includes: list[ScoringInstrumentOut] = []
    sources: list[ScoringSourceOut] = []


class WorkDetail(BaseModel):
    id: uuid.UUID
    canonical_title: str
    composer_id: uuid.UUID | None
    composer_label: str | None
    work_type: str | None
    opus_number: str | None
    catalogue: str | None
    identifiers: list[WorkIdentifierOut] = []
    wikidata_id: str | None = None
    musical_key: str | None
    number: int | None
    premiere_date: str | None
    premiere_place: str | None = None
    mention_count: int
    aliases: list[str]
    proof: list[WorkProofOut]
    # the works this one is a part/arrangement/version of
    links: list[WorkLinkOut] = []
    # the parts, arrangements and versions of this one
    derived: list[WorkLinkOut] = []
    # instrumentation from the sources' own entities for this work
    scoring: WorkScoringOut = WorkScoringOut()


class DecadeOut(BaseModel):
    """How many concerts one decade holds."""

    start: int  # its first year, e.g. 1980
    concert_count: int


class ComposerWorkOut(BaseModel):
    id: uuid.UUID
    canonical_title: str
    work_type: str | None
    opus_number: str | None
    catalogue: str | None
    identifiers: list[WorkIdentifierOut] = []
    wikidata_id: str | None = None
    musical_key: str | None
    number: int | None
    premiere_date: str | None
    premiere_place: str | None = None
    aliases: list[str] = []  # other titles it was listed under, most used first, capped
    mention_count: int
    concert_count: int
    recording_count: int
    last_performed: str | None = None
    decades: list[DecadeOut] = []  # over all years, like the page's own
    sources: list[WorkSourceOut] = []
    proof: list[WorkProofOut]


class ComposerWorksPage(BaseModel):
    composer_id: uuid.UUID
    composer_label: str
    items: list[ComposerWorkOut]
    decades: list[DecadeOut] = []  # over all years, whatever period the items are for
    total: int
    page: int
    limit: int


class MentionOut(BaseModel):
    id: int
    source: str
    composer: str | None
    title: str
    status: str  # unmatched | auto_matched | needs_review | created | manual_matched
    score: float | None
    method: str | None
    work_id: uuid.UUID | None
    work_title: str | None
    candidate_work_id: uuid.UUID | None
    candidate_title: str | None


class MentionPage(BaseModel):
    items: list[MentionOut]
    total: int
    page: int
    limit: int


class ConcertOut(BaseModel):
    id: uuid.UUID
    source: str
    date: str | None
    venue: str | None
    season: str | None
    url: str | None
    role: str  # how the person participated (conductor, ...)
    works: list[str]


class ConcertPage(BaseModel):
    person_id: uuid.UUID
    person_label: str
    items: list[ConcertOut]
    total: int
    page: int
    limit: int


class ConcertSummary(BaseModel):
    id: uuid.UUID
    source: str
    date: str | None
    venue: str | None
    season: str | None
    event_type: str | None
    url: str | None
    conductors: list[str]
    soloist_count: int
    work_count: int


class ConcertListPage(BaseModel):
    items: list[ConcertSummary]
    total: int
    page: int
    limit: int


class ConcertParticipantOut(BaseModel):
    role: str
    name: str
    discipline: str | None
    entity_id: uuid.UUID | None


class ConcertWorkOut(BaseModel):
    title: str
    composer: str | None


class ConcertDetail(BaseModel):
    id: uuid.UUID
    source: str
    date: str | None
    venue: str | None
    season: str | None
    event_type: str | None
    url: str | None
    participants: list[ConcertParticipantOut]
    works: list[ConcertWorkOut]


class RecordingOut(BaseModel):
    id: uuid.UUID
    source: str
    title: str | None
    release_date: str | None
    label: str | None
    catalogue_number: str | None
    format: str | None
    url: str | None
    role: str  # how the person is credited (conductor, soloist, ensemble)
    works: list[str]


class RecordingPage(BaseModel):
    person_id: uuid.UUID
    person_label: str
    items: list[RecordingOut]
    total: int
    page: int
    limit: int


class RecordingSummary(BaseModel):
    id: uuid.UUID
    source: str
    title: str | None
    release_date: str | None
    label: str | None
    catalogue_number: str | None
    format: str | None
    url: str | None
    conductors: list[str]
    performer_count: int  # soloists + ensembles
    work_count: int


class RecordingListPage(BaseModel):
    items: list[RecordingSummary]
    total: int
    page: int
    limit: int


class RecordingParticipantOut(BaseModel):
    role: str
    name: str
    discipline: str | None
    entity_id: uuid.UUID | None


class RecordingWorkOut(BaseModel):
    title: str
    composer: str | None


class RecordingDetail(BaseModel):
    id: uuid.UUID
    source: str
    title: str | None
    release_date: str | None
    label: str | None
    catalogue_number: str | None
    format: str | None
    url: str | None
    participants: list[RecordingParticipantOut]
    works: list[RecordingWorkOut]


class ConnectionOut(BaseModel):
    """One neighbour of the focused entity, with the evidence behind the edge."""

    entity_id: uuid.UUID
    label: str
    kind: str
    # performed | performed_by | appeared_with, or the claim predicate itself
    relation: str
    # every relation linking the two, strongest first: a person born and died
    # in a place is one neighbour, not two; ``relation`` is the first of these
    relations: list[str]
    direction: str  # out = this entity is the claim's subject, in = its object
    weight: int  # performances, shared events, or sources asserting the claim
    score: float  # the value the ranking used; equals weight when rank=weight
    roles: list[str]  # conductor | soloist | ensemble, for performance edges
    via: list[str]  # up to three proof snippets: works performed, or source names


class ConnectionsOut(BaseModel):
    entity_id: uuid.UUID
    label: str
    kind: str
    items: list[ConnectionOut]
    total: int  # edges above min_weight, before the per-relation and overall budgets
    limit: int
    rank: str


class EntityRef(BaseModel):
    id: uuid.UUID
    label: str


class GenreRef(BaseModel):
    id: uuid.UUID
    label: str


class EnsembleSummary(BaseModel):
    id: uuid.UUID
    label: str
    # The Wikidata item the ensemble is keyed on; None for a name-keyed one.
    wikidata_id: str | None
    # orchestra, choir, chamber_ensemble, opera_company, band or other: the
    # Wikidata type where there is one (in silver, the anchor's), else read
    # from the name; None when neither says.
    ensemble_type: str | None
    home_city: EntityRef | None
    # Silver only: the Wikidata ensemble this spelling was folded onto.
    canonical_entity_id: uuid.UUID | None
    concert_count: int = 0
    recording_count: int = 0


class EnsemblePage(BaseModel):
    items: list[EnsembleSummary]
    total: int
    page: int
    limit: int


class EnsembleDetail(EnsembleSummary):
    # Other names: Wikidata's aliases, plus (in silver) the spellings folded onto it.
    aliases: list[str]
    musicbrainz_id: str | None
    part_of: list[EntityRef]
    claims: list[ClaimOut]


class GenreSummary(BaseModel):
    id: uuid.UUID
    label: str
    kind: str  # genre | movement
    wikidata_id: str | None
    # distinct persons tagged with this genre or any genre below it
    person_count: int


class GenreDetail(GenreSummary):
    parents: list[GenreRef]
    children: list[GenreRef]


class GenrePeoplePage(BaseModel):
    items: list[EntitySummary]
    total: int
    page: int
    limit: int


class TeachingStatement(BaseModel):
    """One source saying that a lesson took place, with what it says about it."""

    source: str
    source_url: str | None = None
    subject: str | None = None  # what was taught ("piano"), as the source words it
    start: str | None = None
    end: str | None = None
    kind: str | None = None  # study, mentor or masterclass, where a source says


class TeachingLink(BaseModel):
    """A teacher and a pupil, and every source that says so."""

    teacher_id: uuid.UUID
    pupil_id: uuid.UUID
    statements: list[TeachingStatement]


class LineagePathPerson(BaseModel):
    id: uuid.UUID
    label: str


class LineagePerson(LineagePathPerson):
    # 0 is the person asked about, -1 their teachers, -2 those teachers'
    # teachers, 1 their pupils. Someone found both ways counts as a teacher.
    generation: int


class LineageOut(BaseModel):
    person_id: uuid.UUID
    label: str
    people: list[LineagePerson]
    links: list[TeachingLink]
    truncated: bool  # whether ``limit`` left people out


class LineagePathOut(BaseModel):
    """The people from one end to the other, and the lesson between each two
    neighbours; both empty when no way was found."""

    people: list[LineagePathPerson]
    links: list[TeachingLink]
