import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query

from .crud import (
    composer_works,
    entity_connections,
    genre_people,
    get_concert,
    get_ensemble,
    get_entity,
    get_genre,
    get_person,
    get_recording,
    get_stats,
    get_work,
    list_concerts,
    list_ensembles,
    list_entities,
    list_genre_facets,
    list_mentions,
    list_people,
    list_recordings,
    list_works,
    person_concerts,
    person_lineage,
    person_recordings,
    teaching_path,
)
from .deps import (
    DbSession,
    EnsembleQuery,
    FilterQuery,
    GraphQuery,
    PageQuery,
    PeopleFilterQuery,
    PeriodQuery,
    refuse_nul,
)
from .schemas import (
    ComposerDetail,
    ComposerPage,
    ComposerWorksPage,
    ConcertDetail,
    ConcertListPage,
    ConcertPage,
    ConnectionsOut,
    EnsembleDetail,
    EnsemblePage,
    EntityDetail,
    EntityPage,
    ErrorOut,
    GenreDetail,
    GenrePeoplePage,
    GenreSummary,
    LineageOut,
    LineagePathOut,
    MentionPage,
    RecordingDetail,
    RecordingListPage,
    RecordingPage,
    StatsOut,
    WorkDetail,
    WorkPage,
)

#: The error answers of :mod:`composer_api.errors`, for the OpenAPI schema.
NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorOut, "description": "Not found"}}
NO_GRAPH: dict[int | str, dict[str, Any]] = {
    503: {"model": ErrorOut, "description": "No connections snapshot has been taken"}
}

v1 = APIRouter(prefix="/v1", dependencies=[Depends(refuse_nul)])


@v1.get("/stats", tags=["stats"])
def stats(db: DbSession) -> StatsOut:
    return get_stats(db)


@v1.get("/entities", tags=["entities"])
def entities(
    db: DbSession,
    pager: PageQuery,
    q: str | None = None,
    kind: str | None = None,
    order: Literal["label", "random"] = "label",
) -> EntityPage:
    return list_entities(db, q, kind, pager, order)


@v1.get("/entities/{entity_id}", tags=["entities"], responses=NOT_FOUND)
def entity_detail(entity_id: uuid.UUID, db: DbSession) -> EntityDetail:
    return get_entity(db, entity_id)


@v1.get("/entities/{entity_id}/connections", tags=["entities"], responses=NOT_FOUND | NO_GRAPH)
def entity_connections_route(entity_id: uuid.UUID, db: DbSession, budget: GraphQuery) -> ConnectionsOut:
    """The strongest neighbours of one entity, budgeted so a graph can draw them.

    The whole neighbourhood is unusable — a busy conductor reaches thousands of
    people, and the heaviest edges (everyone performs Beethoven) are the least
    telling. ``rank=affinity`` discounts each neighbour by how much it is
    performed or referenced overall, ``per_relation`` keeps the performance
    edges from crowding out the biographical ones, and ``min_weight`` drops the
    one-off co-occurrences that are mostly matcher noise. Served from the
    snapshot ``composer-ingest export-neo4j`` stores in gold; 503 until one
    has been taken.
    """
    return entity_connections(db, entity_id, budget)


@v1.get("/people/{person_id}/lineage", tags=["lineage"], responses=NOT_FOUND)
def lineage(
    person_id: uuid.UUID,
    db: DbSession,
    up: Annotated[int, Query(ge=0, le=6)] = 3,
    down: Annotated[int, Query(ge=0, le=6)] = 1,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> LineageOut:
    """The person's teachers going ``up`` generations and pupils going ``down``.

    ``limit`` caps the people each way: the nearest generations are kept whole
    first, and within one the links most sources agree on.
    """
    return person_lineage(db, person_id, up, down, limit)


@v1.get("/lineage/path", tags=["lineage"], responses=NOT_FOUND)
def lineage_path(
    db: DbSession,
    start: Annotated[uuid.UUID, Query(alias="from")],
    goal: Annotated[uuid.UUID, Query(alias="to")],
    max_depth: Annotated[int, Query(ge=1, le=12)] = 8,
) -> LineagePathOut:
    """The shortest chain of lessons between two people, in either direction at
    each step ("a pupil of the teacher of ..."); empty when there is none
    within ``max_depth`` steps."""
    return teaching_path(db, start, goal, max_depth)


@v1.get("/ensembles", tags=["ensembles"])
def ensembles(
    db: DbSession, pager: PageQuery, filters: FilterQuery, ensemble_filters: EnsembleQuery
) -> EnsemblePage:
    """Orchestras, choirs and other groups, with their type and home city.

    ``anchored=false`` lists the ones no Wikidata item accounts for; with
    ``sort=appearances`` the most-credited come first.
    """
    return list_ensembles(db, filters, pager, ensemble_filters)


@v1.get("/ensembles/{ensemble_id}", tags=["ensembles"], responses=NOT_FOUND)
def ensemble_detail(ensemble_id: uuid.UUID, db: DbSession) -> EnsembleDetail:
    """One ensemble: its other names, the groups it is part of, and its claims."""
    return get_ensemble(db, ensemble_id)


@v1.get("/genres", tags=["genres"])
def genres(db: DbSession, kind: Literal["genre", "movement"] = "genre") -> list[GenreSummary]:
    """The top-level genres (or movements) as facets, each counting the persons
    tagged with it or with any genre below it."""
    return list_genre_facets(db, kind)


@v1.get("/genres/{genre_id}", tags=["genres"], responses=NOT_FOUND)
def genre_detail(genre_id: uuid.UUID, db: DbSession) -> GenreDetail:
    """One genre or movement with its direct parents and children."""
    return get_genre(db, genre_id)


@v1.get("/genres/{genre_id}/people", tags=["genres"], responses=NOT_FOUND)
def get_genre_people(genre_id: uuid.UUID, db: DbSession, pager: PageQuery) -> GenrePeoplePage:
    """Persons tagged with the genre or any genre below it."""
    return genre_people(db, genre_id, pager)


@v1.get("/works", tags=["works"])
def works(
    db: DbSession,
    pager: PageQuery,
    filters: FilterQuery,
    performed: bool = False,
    sort: Literal["label", "mentions"] = "label",
) -> WorkPage:
    return list_works(db, filters, pager, performed_only=performed, sort=sort)


@v1.get("/works/{work_id}", tags=["works"], responses=NOT_FOUND)
def work_detail(work_id: uuid.UUID, db: DbSession) -> WorkDetail:
    """One work with its aliases and the proof behind it."""
    return get_work(db, work_id)


@v1.get("/mentions", tags=["mentions"])
def mentions(
    db: DbSession,
    pager: PageQuery,
    status: str | None = None,
) -> MentionPage:
    return list_mentions(db, status, pager.page, pager.limit)


@v1.get("/concerts", tags=["concerts"])
def concerts(
    db: DbSession,
    pager: PageQuery,
    q: str | None = None,
    source: str | None = None,
) -> ConcertListPage:
    """Browse concerts (derived into gold by promote), newest first."""
    return list_concerts(db, q, source, pager.page, pager.limit)


@v1.get("/concerts/{concert_id}", tags=["concerts"], responses=NOT_FOUND)
def concert_detail(concert_id: uuid.UUID, db: DbSession) -> ConcertDetail:
    """One concert: participants (with roles and disciplines) and its programme."""
    return get_concert(db, concert_id)


@v1.get("/people/{person_id}/concerts", tags=["concerts"], responses=NOT_FOUND)
def get_person_concerts(
    person_id: uuid.UUID,
    db: DbSession,
    pager: PageQuery,
) -> ConcertPage:
    """Concerts the person took part in (derived into gold by promote)."""
    return person_concerts(db, person_id, pager.page, pager.limit)


@v1.get("/recordings", tags=["recordings"])
def recordings(
    db: DbSession,
    pager: PageQuery,
    q: str | None = None,
    source: str | None = None,
) -> RecordingListPage:
    """Browse recordings (derived into gold by promote), newest first."""
    return list_recordings(db, q, source, pager.page, pager.limit)


@v1.get("/recordings/{recording_id}", tags=["recordings"], responses=NOT_FOUND)
def recording_detail(recording_id: uuid.UUID, db: DbSession) -> RecordingDetail:
    """One recording: its credited artists and the works on it."""
    return get_recording(db, recording_id)


@v1.get("/people/{person_id}/recordings", tags=["recordings"], responses=NOT_FOUND)
def get_person_recordings(
    person_id: uuid.UUID,
    db: DbSession,
    pager: PageQuery,
) -> RecordingPage:
    """Recordings the person is credited on (derived into gold by promote)."""
    return person_recordings(db, person_id, pager.page, pager.limit)


@v1.get("/composers", tags=["people"])
def list_composers(
    db: DbSession,
    pager: PageQuery,
    filters: PeopleFilterQuery,
    sort: Literal["label", "concerts", "recordings"] = "label",
) -> ComposerPage:
    """People whose works are on at least three concerts and recordings combined, whatever their
    profession claims say. Counts and sorts are of those performances, not the person's own credits."""
    return list_people(db, filters, pager, "composer", sort=sort)


@v1.get("/composers/{composer_id}", tags=["people"], responses=NOT_FOUND)
def get_composer(composer_id: uuid.UUID, db: DbSession) -> ComposerDetail:
    return get_person(db, composer_id, "composer", "composer not found")


@v1.get("/composers/{composer_id}/works", tags=["people"], responses=NOT_FOUND)
def get_composer_works(
    composer_id: uuid.UUID,
    db: DbSession,
    pager: PageQuery,
    period: PeriodQuery,
    sort: Literal["label", "mentions", "concerts", "recordings"] = "label",
) -> ComposerWorksPage:
    """The composer's works, each with how often it is performed and recorded, what every source holds
    on it, and proof (source, and a concert/recording link when one exists). ``sort=concerts`` puts the
    most performed first, ``sort=recordings`` the most recorded.
    ``from_year`` and ``to_year`` (inclusive) keep the works performed or released in those years, and
    count only those concerts and recordings; ``decades`` says which decades have concerts at all."""
    return composer_works(db, composer_id, pager, period, sort=sort)


@v1.get("/soloists", tags=["people"])
def list_soloists(
    db: DbSession,
    pager: PageQuery,
    filters: PeopleFilterQuery,
    sort: Literal["label", "concerts", "recordings"] = "label",
) -> ComposerPage:
    return list_people(db, filters, pager, "soloist", sort=sort)


@v1.get("/soloists/{soloist_id}", tags=["people"], responses=NOT_FOUND)
def get_soloist(soloist_id: uuid.UUID, db: DbSession) -> ComposerDetail:
    return get_person(db, soloist_id, "soloist", "soloist not found")


@v1.get("/conductors", tags=["people"])
def list_conductors(
    db: DbSession,
    pager: PageQuery,
    filters: PeopleFilterQuery,
    sort: Literal["label", "concerts", "recordings"] = "label",
) -> ComposerPage:
    return list_people(db, filters, pager, "conductor", sort=sort)


@v1.get("/conductors/{conductor_id}", tags=["people"], responses=NOT_FOUND)
def get_conductor(conductor_id: uuid.UUID, db: DbSession) -> ComposerDetail:
    return get_person(db, conductor_id, "conductor", "conductor not found")
