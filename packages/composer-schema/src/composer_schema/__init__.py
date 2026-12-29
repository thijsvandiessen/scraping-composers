"""Source contracts shared across the scraping tiers.

The document types (:class:`EntityDocument`, :class:`WorkMentionDocument`) are
the seam between the scrapers (which produce them) and the warehouse (which
ingests them); :class:`SourceAdapter` is the interface every scraper implements.
Kept dependency-free so every tier can depend on it without pulling in httpx,
sqlalchemy, or the scraper stack.
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, ClassVar

from .kinds import (
    CLASSICAL_NAME_CUES as CLASSICAL_NAME_CUES,
)
from .kinds import (
    ENSEMBLE_KIND as ENSEMBLE_KIND,
)
from .kinds import (
    ENSEMBLE_TYPES as ENSEMBLE_TYPES,
)
from .kinds import (
    PERSON_KIND as PERSON_KIND,
)
from .kinds import (
    ensemble_type_from_name as ensemble_type_from_name,
)
from .kinds import (
    looks_like_ensemble as looks_like_ensemble,
)
from .kinds import (
    resolve_entity_kind as resolve_entity_kind,
)
from .text import (
    collapse_ws as collapse_ws,
)
from .text import (
    distinct_ci as distinct_ci,
)
from .text import (
    strip_diacritics as strip_diacritics,
)


@dataclass(frozen=True)
class SourceClaim:
    """An assertion the source makes about the record's entity.

    The object is either another entity (set ``object_kind`` +
    ``object_label``, e.g. ("profession", "composer") for has_profession) or
    a literal (set ``value``, e.g. "1756-01-27" for born_on).

    ``object_wikidata_id`` pins an entity object to the Wikidata item it names,
    the way a record's own wikidata URL pins its subject. Without it the object
    is resolved by label alone, and a teacher named in a Wikidata claim would
    land beside -- not on -- the composer entity Wikidata's own record for that
    teacher created.

    ``qualifiers`` say more about the claim without being a claim of their own,
    the way a Wikidata statement carries a start time: the subject taught on a
    ``student_of`` edge, the years of study. They are ``(key, value)`` pairs,
    sorted by key, with literal values; :mod:`.ontology` lists the keys each
    predicate allows. Two claims that differ only in their qualifiers are two
    claims, as two sources that disagree are.
    """

    predicate: str
    object_kind: str | None = None
    object_label: str | None = None
    value: str | None = None
    object_wikidata_id: str | None = None
    qualifiers: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        # Sorted so that equal qualifiers compare (and hash, and store) equal
        # whatever order a source states them in.
        object.__setattr__(self, "qualifiers", tuple(sorted(self.qualifiers)))


def encode_qualifiers(qualifiers: tuple[tuple[str, str], ...]) -> str | None:
    """*qualifiers* as the stored form: canonical JSON, or ``None`` for none.

    Text rather than a JSON column type, because claims are compared for
    equality (ingest's "already stored?" check, gold's dedupe) and Postgres
    ``json`` has no equality operator. Sorted keys make equal qualifiers equal
    strings."""
    if not qualifiers:
        return None
    return json.dumps(dict(qualifiers), sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def decode_qualifiers(stored: str | None) -> dict[str, str]:
    """The qualifiers :func:`encode_qualifiers` stored, as a dict."""
    if stored is None:
        return {}
    decoded: dict[str, str] = json.loads(stored)
    return decoded


# ---------------------------------------------------------------------------
# Public document types — the normalised output of every SourceAdapter.
# ---------------------------------------------------------------------------


#: A BCP 47 language tag as Wikidata writes one: a primary subtag ("en", "de",
#: "mul" for a name spelled the same in every language) and optional subtags
#: ("zh-hans", "de-ch").
_LANGUAGE_TAG = re.compile(r"^[a-z]{2,3}(?:-[a-z0-9]{2,8})*$")


@dataclass(frozen=True)
class ScrapedDocument:
    """Envelope common to every document produced by a source adapter.

    ``language`` is the language the source *states* for the document's name or
    title, such as a Wikidata label's language tag, and None when it states none.
    Never a guess: a source's page language says nothing about a title printed
    on it (an English page lists "Adagio in g-moll"), and titles are too short to
    detect reliably.
    """

    id: str
    url: str | None
    source_name: str
    ingested_at: datetime
    language: str | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if self.language is not None and not _LANGUAGE_TAG.match(self.language):
            raise ValueError(f"not a language tag: {self.language!r}")


@dataclass(frozen=True)
class EntityDocument(ScrapedDocument):
    """A person, work, place, or other named entity from a source."""

    name: str = ""
    kind: str = "person"
    raw: dict[str, Any] = field(default_factory=dict[str, Any])
    claims: tuple[SourceClaim, ...] = ()


@dataclass(frozen=True)
class WorkMentionDocument(ScrapedDocument):
    """A (composer, title) pair from a concert programme or similar source."""

    title: str = ""
    composer: str | None = None
    raw: dict[str, Any] = field(default_factory=dict[str, Any])


def serialize_document(doc: EntityDocument | WorkMentionDocument) -> dict[str, Any]:
    """A JSON-safe dict for *doc*, round-tripped by :func:`deserialize_document`.

    Shared by the bucket (a snapshot's NDJSON lines) and the extract ledger (a
    page's carried-forward documents), so both use one implementation of
    "how a document survives disk" rather than two that can drift apart.
    """
    # asdict recursively converts nested dataclasses (including SourceClaim) to dicts
    d = asdict(doc)
    # datetime is not JSON-serialisable; replace with ISO 8601 string
    d["ingested_at"] = doc.ingested_at.isoformat()
    d["_type"] = "entity" if isinstance(doc, EntityDocument) else "work_mention"
    return d


def _claim_from_json(c: dict[str, Any]) -> SourceClaim:
    """A claim as :func:`serialize_document` wrote it. JSON turns the qualifier
    pairs into lists; bronze written before qualifiers existed has no key."""
    fields = dict(c)
    pairs: list[list[str]] = fields.pop("qualifiers", [])
    return SourceClaim(**fields, qualifiers=tuple((key, value) for key, value in pairs))


def deserialize_document(d: dict[str, Any]) -> EntityDocument | WorkMentionDocument:
    """The document *d* (from :func:`serialize_document`) was serialized from."""
    d = dict(d)
    kind = d.pop("_type")
    d["ingested_at"] = datetime.fromisoformat(d["ingested_at"])
    if kind == "entity":
        claims = tuple(_claim_from_json(c) for c in d.pop("claims", []))
        return EntityDocument(**d, claims=claims)
    if kind == "work_mention":
        return WorkMentionDocument(**d)
    raise ValueError(f"unknown _type in document payload: {kind!r}")


# ---------------------------------------------------------------------------
# Refresh cadence — how often a source's data is worth re-scraping. Drives the
# admin interface's "what's due" view so scrapes can be triggered by staleness,
# and how long an HTTP source's page mirror serves a page before refetching it
# (see composer_scrapers.base). The adapters use two: STATIC for archives of
# things already given — scraped once, re-run on demand for what was added —
# and YEARLY for everything else.
# ---------------------------------------------------------------------------


class RefreshCadence(StrEnum):
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    YEARLY = "yearly"
    STATIC = "static"  # rarely/never changes; only run on demand, never auto-due

    @property
    def interval(self) -> timedelta | None:
        """How long fetched data stays fresh, or ``None`` if it never goes stale."""
        return {
            RefreshCadence.WEEKLY: timedelta(days=7),
            RefreshCadence.MONTHLY: timedelta(days=30),
            RefreshCadence.YEARLY: timedelta(days=365),
            RefreshCadence.STATIC: None,
        }[self]


def is_due(cadence: RefreshCadence, last_started_at: datetime | None, now: datetime) -> bool:
    """Whether a source is due for a refresh given its cadence and last run.

    STATIC sources are never automatically due; a source that has never run is
    always due; otherwise it is due once its cadence interval has elapsed.
    """
    interval = cadence.interval
    if interval is None:
        return False
    if last_started_at is None:
        return True
    # SQLite returns stored UTC timestamps as naive; treat them as UTC so the
    # comparison works regardless of backend.
    if last_started_at.tzinfo is None:
        last_started_at = last_started_at.replace(tzinfo=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now - last_started_at >= interval


# ---------------------------------------------------------------------------
# Adapter protocol
# ---------------------------------------------------------------------------


class SourceAdapter(ABC):
    """Base class for source-specific scraping adapters.

    Subclasses define ``name`` and ``base_url`` as class-level constants and
    implement ``fetch``. The generic :class:`composer_bronze.Scraper` drives the
    adapter and writes results to a bucket. ``cadence`` declares how often the
    source is worth re-scraping (see :class:`RefreshCadence`).
    """

    name: ClassVar[str]
    base_url: ClassVar[str]
    cadence: ClassVar[RefreshCadence] = RefreshCadence.YEARLY
    #: What the latest ``fetch`` went on without: a label per page that failed.
    skipped: Sequence[str] = ()

    @abstractmethod
    def fetch(self, max_pages: int | None = None) -> Iterator[EntityDocument | WorkMentionDocument]: ...
