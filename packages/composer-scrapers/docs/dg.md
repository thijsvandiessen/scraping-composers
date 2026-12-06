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

The roster pages hold no composers, as on Decca: an artist's profession comes
only from the credits they appear under.

## Persons are not independent of Decca's

An artist credited on both sites has the same Universal artist id in both. The
two sources then name the same person from one database. Two such records
agreeing on a name or a heading's life dates is one source repeating itself,
not corroboration.
