"""A phpMyAdmin dump in the shape of the Felix Meritis one, a handful of rows long."""

from __future__ import annotations

from collections.abc import Callable, Mapping

import httpx

INSERTS: Mapping[str, tuple[str, tuple[str, ...]]] = {
    "concerts": (
        "`concert_id`, `date`, `ladies`, `notes`",
        ("(659, '1867-01-25', 0, 'Aanvang ''half acht''.\\nOp verzoek')", "(660, '1867-02-08', 0, '')"),
    ),
    "items2persons": (
        "`item2person_id`, `verbatim_persons`, `persons_id`, `persons_role`, `item_id`",
        (
            "(1, 'Dannemann, Ida', NULL, 33, 12)",
            "(2, 'Boom, H.M., van', NULL, 8, 11)",
            "(3, 'Boom, H.M., van', NULL, 8, 21)",
            "(4, 'Vieuxtemps', 5, 26, 21)",
            "(5, 'Vieuxtemps, Henri', NULL, 26, 11)",
            "(6, 'Stoll', NULL, 27, 21)",
            "(7, 'Stoll', NULL, 27, 11)",
            "(8, 'Foppe, H.J.', NULL, 36, 12)",  # wrote the text
            "(9, 'Kes', NULL, NULL, 12)",
            "(10, 'Field', 9262, 18, 12)",  # identified as a surname and no more
        ),
    ),
    "program_items": (
        "`item_id`, `concert_id`, `item_type`, `verbatim_composer`, `composer_persons_id`, "
        "`verbatim_title`, `composition_reference_id`, `rank`",
        (
            "(12, 659, 'musical performance', 'Mozart', 2, 'Aria uit de Opera Don Juan', 77, 2)",
            "(11, 659, 'musical performance', 'Beethoven', 1, 'Symphonie no. 2, op. 36, D-dur', NULL, 1)",
            "(13, 659, 'intermission', '', NULL, '', NULL, 3)",
            "(14, 659, 'musical performance', 'Mozart', 2, 'Sinfonie', NULL, 4)",
            "(15, 659, 'musical performance', 'Field', 9262, 'Nocturne no. 5', NULL, 5)",
            "(16, 659, 'musical performance', '', NULL, 'Ta Dot', NULL, 6)",
            "(17, 659, 'musical performance', 'Mozart', 2, 'Aria [...]', NULL, 7)",
            "(21, 660, 'musical performance', 'Haendel', 3, 'Aria ''''Tutta Raccolta''''', 78, 1)",
        ),
    ),
    "ref_compositions": (
        "`composition_reference_id`, `composer`, `title`, `uri`",
        ("(77, 2, 'Don Giovanni, K.527', 'http://imslp.org/wiki/Don_Giovanni')", "(78, 3, 'Scipione', '')"),
    ),
    "ref_persons": (
        "`persons_id`, `name`, `gender`, `birth_year`, `death_year`",
        (
            "(1, 'Beethoven, Ludwig van', 'male', 1770, 1827)",
            "(2, 'Mozart, Wolfgang Amadeus', 'male', 1756, 1791)",
            "(3, 'Handel, George Frideric:@:Händel, Georg Friedrich', 'male', 1685, 1759)",
            "(4, 'Nobody, Seen', '', 0, 0)",
            "(5, 'Vieuxtemps, Henri', 'male', 0, 1881)",
            "(9262, 'Field', '', 0, 0)",
        ),
    ),
    "ref_persons_roles": (
        "`role_id`, `type`, `english`, `dutch`",
        (
            "(8, 'Musician', 'Western concert flute', 'Dwarsfluit')",
            "(18, 'Musician', 'Piano', 'Piano')",
            "(26, 'Musician', 'Violin', 'Viool')",
            "(27, 'Vocals', 'Vocals (Soprano)', 'Zang (Sopraan)')",
            "(33, 'Vocals', 'Vocals', 'Zang')",
            "(36, 'Editor', 'Text writer', 'Tekstschrijver')",
        ),
    ),
    "uris": (
        "`id`, `uri`, `ref_table`, `ref_id`",
        (
            "(1, 'http://www.wikidata.org/entity/Q255', 'persons', 1)",
            "(2, 'http://imslp.org/wiki/Don_Giovanni', 'compositions', 1)",
        ),
    ),
    # Not read: accounts of the site's editors.
    "users": ("`id`, `password`", ("(1, 'secret')",)),
}


def dump(inserts: Mapping[str, tuple[str, tuple[str, ...]]] = INSERTS) -> str:
    """The rows as statements, the first row of a table in one of its own."""
    parts = ["-- phpMyAdmin SQL Dump", "SET time_zone = '+00:00';"]
    for table, (columns, rows) in inserts.items():
        parts.append(f"CREATE TABLE IF NOT EXISTS `{table}` (\n`id` int(11) NOT NULL\n);")
        parts.extend(
            f"INSERT INTO `{table}` ({columns}) VALUES\n" + ",\n".join(chunk) + ";"
            for chunk in (rows[:1], rows[1:])
            if chunk
        )
    return "\n\n".join(parts) + "\n"


def host(
    body: str | None = None, asked: list[str] | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    """The archive, which hands the file out from its storage."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "storage.example":
            return httpx.Response(200, content=(dump() if body is None else body).encode())
        if asked is not None:
            asked.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://storage.example/felix.sql"})

    return handler
