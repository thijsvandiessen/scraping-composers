# Deutsche Grammophon: Decca's platform, less Decca's catalogue

`dg` reads deutschegrammophon.com, which is the same Universal Music site as
deccaclassics.com: a Next.js front end over the public GraphQL API at
`graphql.universal-music.de`. Both sources therefore run the same code,
`composer_scrapers.universal`, pointed at a different host (a `Site` in
`universal/urls.py`). Everything about how a family is read applies to both:
composers come from the function a track credits them under, every disc of a
box set is read, and the life dates come from track headings. See the
`universal` and `decca` module docstrings.

## The two sites share one catalogue

Product family ids are Universal-wide. Each site's sitemap lists a window onto
the one catalogue, and the two windows overlap. Measured on 2026-12-06:

| | families |
| --- | --- |
| DG sitemap | 8401 |
| Decca sitemap | 3581 |
| in both, same id and same slug | 2976 |
| DG only | 5425 |

A shared family is not one label's. A sample of 24 of them carried 10 DG,
9 Decca, 2 Archiv Produktion and 3 other labels. Of 21 DG-only families,
17 were DG, 2 Archiv Produktion, 1 Decca and 1 Universal.

Reading the shared families under both sources would load each of those
recordings twice. The recording, work and person passes would then count one
catalogue entry as two sources that agree. So `dg` reads its sitemap's families
**less the ones Decca's sitemap lists**, and `decca` keeps reading what it
always did. This costs one extra request per run: the Decca sitemap.

The split is by sitemap rather than by label. Splitting by label would have
moved families that `decca` already loads, and some families carry editions
under more than one label.

## Running it

A full run is about 1,085 family batches (five families each) plus 40 roster
batches for the ~200 artists with a page on the site. Families are mirrored
under `graphql://dg/family/<id>`, apart from Decca's `graphql://decca/...`
keys, so an interrupted run resumes where it stopped.

The first full run (2026-12-06) made 1,306 requests in about 3 hours 40
minutes. That is more than the batch count, because the API answered HTTP 500
for some batches, and a failing batch is halved and retried. Nine families
failed even on their own and were skipped; the next run asks for them again.
The run produced 67,734 work mentions and 14,622 artists.

The roster pages hold no composers, as on Decca: an artist's profession comes
only from the credits they appear under.

## Persons are not independent of Decca's

An artist credited on both sites has the same Universal artist id in both. The
two sources then name the same person from one database. Two such records
agreeing on a name or a heading's life dates is one source repeating itself,
not corroboration. The first full run (2026-12-06) gave 14,622 artists, and
5,531 of them carry an artist id Decca's records carry too. Only 49 DG records
state a birth or death year (the dates come only from track headings). The
person model therefore treats `dg` and `decca` as separate sources, and at most
those 49 records can be falsely corroborated. If DG ever brings dates of its
own, revisit this.

## What the first run added

Measured on 2026-12-06 after `load`, `dedupe-persons` and `promote`:

| | before | after |
| --- | --- | --- |
| gold recordings | 44,760 | 53,491 |
| gold recording–work links | 204,234 | 271,851 |
| gold works (resolved) | 464,580 | 469,226 |
| gold persons | 65,160 | 68,889 |
| gold ensembles | 3,338 | 3,729 |
| person matches to review | 38,761 | 39,775 |

Of DG's 67,617 work mentions, 69% matched a work automatically (Decca: 67%).
7% created a new work (Decca: 12%), and 24% wait for review. The artists DG
shares with Decca all merged into Decca's entity at load (4,949 persons, 576
ensembles), so no person is split across the two sources.
