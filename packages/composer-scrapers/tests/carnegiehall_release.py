"""A small Carnegie Hall release: nodes cut from the real files, and a fake host serving them."""

from __future__ import annotations

import gzip
import json
from collections.abc import Callable, Mapping
from typing import Any

import httpx

NS = "http://data.carnegiehall.org/"
ROLE = NS + "vocabulary/roles/"
ARRANGER = "http://id.loc.gov/vocabulary/relators/arr"

Node = dict[str, Any]


def refs(*ids: str) -> list[dict[str, str]]:
    return [{"@id": i if i.startswith("http") else NS + i} for i in ids]


def english(value: str) -> dict[str, str]:
    return {"@value": value, "@language": "en"}


def person(number: int, label: str, **fields: Any) -> Node:
    return {"@id": f"{NS}names/{number}", "@type": ["Entity", "Person"], "label": label, **fields}


def group(number: int, label: str, **fields: Any) -> Node:
    return {"@id": f"{NS}names/{number}", "@type": ["Entity", "Organization"], "label": label, **fields}


def work(number: int, label: str, creator: int, *matches: str, music: bool = True, **fields: Any) -> Node:
    node: Node = {
        "@id": f"{NS}works/{number}",
        "@type": ["Work", "MusicComposition"] if music else ["Work"],
        "label": label,
        "creator": refs(f"names/{creator}"),
        **fields,
    }
    if matches:
        node["exactMatch"] = refs(*matches)
    return node


def event(number: int, label: str, date: str, *types: str, **fields: Any) -> Node:
    node: Node = {
        "@id": f"{NS}events/{number}",
        "@type": ["Event"],
        "label": english(label),
        "startDate": {"@value": date, "@type": "http://www.w3.org/2001/XMLSchema#dateTime"},
        "location": refs("venues/5"),
        **fields,
    }
    if types:
        node["eventTypes"] = list(types)
    return node


def performance(event_number: int, position: int, work_number: int, **fields: Any) -> Node:
    roles = {ROLE + role: refs(*ids) for role, ids in fields.pop("roles", {}).items()}
    return {
        "@id": f"{NS}events/{event_number}/work_{position:02d}",
        "@type": ["WorkPerformance"],
        "workPerformed": refs(f"works/{work_number}"),
        **roles,
        **fields,
    }


VENUES: list[Node] = [
    {"@id": NS + "venues/96397", "@type": ["Venue", "Landmark"], "label": english("Carnegie Hall")},
    {
        "@id": NS + "venues/5",
        "@type": ["Venue"],
        "label": english("Main Hall"),
        "containedInPlace": refs("venues/96397"),
    },
    {"@id": NS + "venues/8", "@type": ["Venue"], "label": english("92nd Street Y")},
]

GENRES: list[Node] = [
    {"@id": NS + "genres/1", "@type": ["Genre"], "label": english("opera")},
    {"@id": NS + "genres/2", "@type": ["Genre"], "label": english("rock music")},
]

RACHMANINOFF = person(
    52002,
    "Sergei Rachmaninoff",
    birthDate={"@value": "1873-04-01"},
    deathDate={"@value": "1943-03-28"},
    exactMatch=refs(
        "http://dbpedia.org/resource/Sergei_Rachmaninoff",
        "http://musicbrainz.org/artist/44b16e44-da77-4580-b851-0d765904573e",
        "http://www.wikidata.org/entity/Q131861",
    ),
)

ENTITIES: list[Node] = [
    RACHMANINOFF,
    person(1006444, "Frederic Chopin", birthDate={"@value": "1810-03-01"}),
    person(1001360, "Unknown author of spoken text"),
    person(47438, "Max Fiedler"),
    group(22864, "Boston Symphony Orchestra"),
    group(24999, "New York Philharmonic"),
    group(2369, "[unnamed orchestra]"),
]

CONCERTO = work(
    18637,
    "Piano Concerto No. 2 in C Minor, Op. 18",
    52002,
    "https://musicbrainz.org/work/aca4167a-b927-41f5-a839-99cf9ad476cc",
    "http://www.wikidata.org/entity/Q210224",
    dateCreated="1900-1901",
)

WORKS: list[Node] = [
    CONCERTO,
    work(1, "Ballade No. 1 in G Minor, Op. 23", 1006444),
    work(2, "Address", 1001360, music=False),
]

EVENTS: list[Node] = [
    event(
        8195,
        "Boston Symphony Orchestra",
        "1909-11-13T14:30:00",
        "symphony orchestra performance",
        conductor=refs("names/47438"),
        orchestra=refs("names/22864"),
    ),
    event(1294, "Sergei Rachmaninoff, Piano", "1935-11-02T14:30:00", "solo recital"),
    event(9, "Annual Convention", "1949-09-21T10:00:00", "meeting"),
]

PERFORMANCES: list[Node] = [
    performance(8195, 2, 1),
    performance(8195, 1, 18637, roles={"piano": ["names/52002"]}),
    performance(1294, 1, 1, roles={"piano": ["names/52002"]}),
    performance(9, 1, 2),
]

RELEASE: Mapping[str, list[Node]] = {
    "venue": VENUES,
    "genre": GENRES,
    "entity": ENTITIES,
    "work": WORKS,
    "event": EVENTS,
    "workPerformance": PERFORMANCES,
}


def host(
    release: Mapping[str, list[Node]] = RELEASE, asked: list[str] | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    """GitHub's answers: a release file redirects to the storage that serves it."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "github.com":
            if asked is not None:
                asked.append(str(request.url))
            name = request.url.path.rpartition("/")[2]
            return httpx.Response(302, headers={"Location": f"https://storage.test/{name}"})
        name = request.url.path.removeprefix("/").removesuffix(".jsonld.gz")
        body = json.dumps({"@context": {}, "@graph": release[name]}).encode()
        return httpx.Response(200, content=gzip.compress(body))

    return handler
