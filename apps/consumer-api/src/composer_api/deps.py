import uuid
from collections.abc import Callable, Generator
from dataclasses import dataclass
from typing import Annotated, Literal

from fastapi import Depends, Query, Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy.orm import Session, sessionmaker


def get_db(request: Request) -> Generator[Session, None, None]:
    """Yield a session from the app's lazily initialized session factory."""
    factory: sessionmaker[Session] | None = getattr(request.app.state, "session_factory", None)
    if factory is None:
        provider: Callable[[], sessionmaker[Session]] | None = getattr(
            request.app.state, "factory_provider", None
        )
        if provider is None:
            raise RuntimeError("app has no database configured; build apps via create_app")
        factory = provider()
        request.app.state.session_factory = factory
    with factory() as session:
        yield session


DbSession = Annotated[Session, Depends(get_db)]


def refuse_nul(request: Request) -> None:
    """Answer 422 to a NUL character in the query string: Postgres text cannot
    hold one, so the query would fail there."""
    if errors := [
        {"type": "string_nul", "loc": ("query", name), "msg": "String should not contain NUL", "input": value}
        for name, value in request.query_params.multi_items()
        if "\x00" in value
    ]:
        raise RequestValidationError(errors)


#: Far past any list's last page or any edge's weight, and small enough for a
#: database integer: beyond 64 bits the query itself fails.
MAX_COUNT = 1_000_000


@dataclass(frozen=True)
class Pagination:
    """The shared ``page``/``limit`` query parameters of the list endpoints."""

    page: Annotated[int, Query(ge=1, le=MAX_COUNT)] = 1
    limit: Annotated[int, Query(ge=1, le=100)] = 20

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


PageQuery = Annotated[Pagination, Depends()]


@dataclass(frozen=True)
class Filters:
    """The shared ``q``/``source`` query parameters of the list endpoints.

    Grouped the way ``Pagination`` groups ``page``/``limit``: every list
    endpoint accepts both, and the crud functions stay under the argument cap.
    """

    q: str | None = None
    source: str | None = None


FilterQuery = Annotated[Filters, Depends()]


Year = Annotated[int | None, Query(ge=1000, le=2999)]


@dataclass(frozen=True)
class Period:
    """A slice of time, in whole years and inclusive at both ends.

    Either end may be left open. Dates are compared as the text they are
    stored in ("1985-03-01", or a bare "1985"), so an undated event, or one
    whose date is no year, is in no period.
    """

    from_year: Year = None
    to_year: Year = None

    @property
    def is_open(self) -> bool:
        """Whether this is all of time, undated events included."""
        return self.from_year is None and self.to_year is None

    @property
    def bounds(self) -> tuple[str, str]:
        """The first date in the period and the first one after it."""
        return str(self.from_year or 1000), str((self.to_year or 2999) + 1)

    def holds(self, date: str | None) -> bool:
        start, end = self.bounds
        return self.is_open or (date is not None and start <= date < end)


PeriodQuery = Annotated[Period, Depends()]


@dataclass(frozen=True)
class GraphBudget:
    """The caps that turn a raw neighbourhood into a drawable one.

    Grouped for the same reason as ``Pagination`` and ``Filters``: the whole
    set travels together on every connections request, and passing them
    individually puts both the route and its crud function over the argument
    cap. See ``crud.connections`` for what each one is for.
    """

    limit: Annotated[int, Query(ge=1, le=100)] = 24
    # Unset, each relation is guaranteed six and the rest of ``limit`` is
    # shared out by rank; set, it is a hard cap per relation.
    per_relation: Annotated[int | None, Query(ge=1, le=50)] = None
    min_weight: Annotated[int, Query(ge=1, le=MAX_COUNT)] = 1
    rank: Literal["affinity", "weight"] = "affinity"
    relation: str | None = None


GraphQuery = Annotated[GraphBudget, Depends()]


@dataclass(frozen=True)
class PeopleFilters(Filters):
    """``Filters`` plus the people lists' own two.

    ``genre`` is a genre or movement id, matching persons tagged with it or
    anything below it in the hierarchy. ``instrument`` is an instrument or
    voice in any spelling a credit uses ("oboe", "Hobo", "cor anglais"),
    matching persons credited with it; an instrument other instruments double
    on matches those too, so "oboe" finds English horn players (see
    ``composer_schema.instruments``)."""

    genre: uuid.UUID | None = None
    instrument: str | None = None


PeopleFilterQuery = Annotated[PeopleFilters, Depends()]


@dataclass(frozen=True)
class EnsembleFilters:
    """The ensemble list's own query parameters.

    ``anchored`` keeps ensembles that are (true) or are not (false) tied to a
    Wikidata item, either keyed on one or, in silver, folded onto one.
    ``type`` matches the Wikidata type claim; ``sort`` is ``label`` or
    ``appearances`` (concerts + recordings, most first).
    """

    anchored: bool | None = None
    type: str | None = None
    sort: Literal["label", "appearances"] = "label"


EnsembleQuery = Annotated[EnsembleFilters, Depends()]
