# musiclineage

[Music Lineage](https://musiclineage.com/) is a catalogue of musical lineage and mentorship. It has about 2,600
musicians and 4,150 links between them, and is strongest on Russian, Ukrainian and Soviet musicians. This source
reads its public JSON API for facts and teacher links.

## How far to trust it

It is a **lower-trust source**, like `classicapedia`:

- No link carries a citation.
- Each musician links their sources: Wikipedia for nearly all of them, Russian Wikipedia for four in five.
- The site's admin routes include "deep research" and "style rewrite" tools, so some of it was probably written with
  AI help.

Its value is reach, and the links are exact: both ends are named by ID.

Provenance is per claim, so a link only this source states stays identifiable. Treat such a link as a lead rather
than a fact until a second source backs it.

The descriptions of musicians and links are the site's own prose, so none of it is stored. `raw` holds the
structured fields and the page URL.

## Crawl

The site is a React app. The API it calls lives at `api.musiclineage.com/api` and is read directly:

- `/musicians?per_page=10000` returns every musician in one 9 MB answer. A list that comes back split over pages,
  or short of its stated total, fails the run.
- `/mentorships?page=N` pages at 100 a page, whatever `per_page` asks for, so about 42 requests. A full walk that
  returns fewer than 98% of the stated total fails the run. `--max-pages` caps these pages.
- The Wikipedia articles the musicians link are then resolved to Wikidata items, through the same MediaWiki
  lookups `classicapedia` uses (about 120 requests).

robots.txt allows everything but `/admin/` and `/gift/`, and sets no crawl-delay. All told, a run is about 165
requests at one a second, and each answer is mirrored.

## Identity

The warehouse keys a person on their label, so each musician is pinned to Wikidata where that can be confirmed.
The rules are those `classicapedia` applies to its citations:

- every Wikipedia article the musician links must lead to the same item;
- the item must be a human whose birth or death year fits (within a year), and neither may contradict;
- no other musician may arrive at the same item.

A pinned musician is named by the item's English label (falling back to the site's name), and its record's URL is
the item, which is how ingest pins it. When that label differs from the site's spelling (`Abraham Yampolsky` →
`Abram Yampolsky`), the site's spelling becomes an `also_known_as`.

An unpinned musician whose name the site gives to someone else too is not named, and links to them are dropped. The
API has six such shared names (two Josef Suks, two Lev Ginzburgs, …).

The first full run (2026-12-01) pinned 2,525 of 2,611 musicians. 46 more had an item that failed the year check.
One musician was dropped for a shared name.

## Claims

- `student_of`, on the pupil: a `studied_under` link whose `from` is the teacher, naming the teacher by their label
  and QID. A link repeated on the API is claimed once. The undirected `related_to` links (311 on the first run)
  claim nothing and are listed by slug in `raw["related_to"]` on both ends.
- `born_on` and `died_on` are the API's years.
- `born_in` and `died_in` keep only the part of the place before the first comma ("Brooklyn, New York City" →
  Brooklyn), because a place entity is labelled by the place alone. A doubtful place (`"?"`, `"?Vienna"`) claims
  nothing.
- `citizen_of`: each country, as the API names it ("Russia", "United States"). The API uses present-day countries,
  not the Russian Empire or the USSR that Wikidata may state.
- Roles: composer and film composer become `has_profession` composer; conductor, arranger, orchestrator, librettist
  and lyricist become their own profession; the singers (`opera_singer`, `vocalist`, …) become singer; violin and
  instrument makers become instrument maker. An instrumentalist role ("Pianist", "Domrist") becomes a verbatim
  `performs_as`. Every other role ("Critic", "Public figure") stays in `raw["roles"]`.
- Styles, schools, organisations (with whether they studied or worked there) and `importance` stay in `raw`. Styles
  are not claimed as `in_movement`, because a movement entity is keyed on its Wikidata QID and the API gives none.
