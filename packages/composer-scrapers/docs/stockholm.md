# stockholm

The Stockholm Concert Database lists the public concerts of Stockholm in every tenth year from 1848 to 1908 (1848, 1858
and so on), collected from newspapers and programmes. Where the other archives hold one orchestra or one hall, this one
holds a whole city: the opera, churches, salons, restaurants and open-air stages.

## Terms and trust

Anne Reese Willén, _Stockholm Concert Database_ (Uppsala University, 2024), <https://doi.org/10.57804/4aej-sk78>,
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). **The licence asks for attribution**: name the author and
the DOI wherever this source's concerts are published. Changed here are the titles and names described below.

It is a sample of seven years, so its concert counts are not comparable with a series that runs through.

## Fetch

One Microsoft Access file of 7 MB, in one request, from the Swedish National Data Service. It is not updated, hence the
`static` cadence. No maintained Python package reads Access files, and the one there is loses dates before 1900, so
`access.py` reads the part of the format this file uses. On the 2024 file every cell of all 17 tables with data equals
`mdb-export`'s, except the dates, which that tool cannot print either. Those fit the calendar: the concerts called
`långfredagskonsert` fall on Good Friday of 1868 and 1878.

To compare again after a new version (`apt-get install mdbtools`): `mdb-export stockholm.accdb Verk`.

## What is kept

The file has 2,583 events, 1,224 of them with works, and 9,871 performances of a work. 7,192 are kept, at 1,050 concerts.
Left out are:

- **1,741 without an identified composer**: none given, a surname and nothing else (`Strauss`), or initials and
  asterisks.
- **477 whose title does not say which work it was**: `Sång` (205 times), `Pianostycke`, `Ouvertyr`.
- **461 at something other than a concert** (`NOT_CONCERTS`): balls, dances, lectures and dinners.

## Works

The titles are mostly Swedish. As with [felixmeritis](felixmeritis.md), `titles.py` puts the form, number, key and opus
into English, and a number from an opera behind the opera's name: `Aria ur op. Figaros bröllop` is
`Le nozze di Figaro: Aria`. Operas and oratorios played often under a Swedish name get their own (`Friskytten`,
`Skapelsen`), from the list in `_operas.py`; the rest keep theirs, so `Kronjuvelerna` is not yet Auber's `Les diamants de la
couronne`. A song's `, sång` or `, kör` is left off. The original stays in `raw["printed_title"]`.

## People

The database spells many names its own way (`Beethoven, Ludvig van`, `Rossini, Giacomo`, `Rubenstein, Anton`), but links
664 people to their Wikipedia article. The article's name is used when its surname resembles the listed one, and
the listed name becomes an `also_known_as`. An article about a quartet its members are linked to does not count.

Birth and death year are claimed unless they can't both be right (Mendelssohn, 1809–1947). A single wrong year shows
nowhere (Verdi, 1816). Composers get a record each, performers and groups with at least two concerts. Performers are
listed per concert, not per work, so every work of a concert carries all of them.
