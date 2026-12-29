# felixmeritis

Felix Meritis was the society whose hall was Amsterdam's main concert room until the Concertgebouw opened in 1888. The
University of Amsterdam digitised its surviving programmes and deposited the database at DANS:
M. van Nieuwkerk, _The Felix Meritis Concert Programs Database_, <https://doi.org/10.17026/DANS-2Z9-M5N9>. It is
the only source here for an orchestral series on the European continent before 1848.

## Terms and trust

The deposit is dedicated to the public domain (CC0 1.0), open to anyone, without terms of use of its own. The names and
years of its composers are IMSLP's, which the project's editors matched by hand to what the programmes print.

## Fetch

One MySQL dump of 17 MB, from the archive's API, in one request. It is published once and not updated, hence the
`static` cadence. `sqldump.py` reads the seven tables the source needs. The dump also holds the site's user accounts,
which are never read.

## What is kept

The deposit lists 1,170 concerts from 1814 on, 701 of them with a programme (1832 to 1889). Of those programmes' 6,581
performances, 5,308 are kept, at 691 concerts. Left out are:

- **857 whose title does not say which work it was**: `Sinfonie` (237 times), `Ouverture`, `Aria`, `Liederen`, and what
  could not be read (`Aria [...]`). Loaded, all of a composer's `Sinfonie`s would become one work, and their most
  performed one.
- **416 without an identified composer**: none printed, or a surname and nothing else (`Müller`, `Fischer`).

## Works

The titles are Dutch, German, French and Italian, mixed. The warehouse reads a title's form, number, key and opus in
English, German and French, so `titles.py` puts those words into English and leaves the rest alone: `5e Sinfonie` is
`Symphony No. 5`, `Tweede Concertino` is `Concertino No. 2`. A number from an opera goes behind the opera's name:
`Aria uit de Opera Norma` is `Norma: Aria`, `Ouverture Leonora, Opera 138` is `Leonora: Overture, Op. 138`. About 70 operas,
oratorios and overtures printed under a translated or misspelt name get one form (`_operas.py`, shared with
[stockholm](stockholm.md)): `De Tooverfluit`, `Die Zauberflote` and `Trollflöjten` are all `Die Zauberflöte`. (`Aria (from Norma)` would not do. The matcher sets a
parenthesis like that aside and then takes all of Bellini's arias for one work.) The printed title stays in
`raw["printed_title"]`.

The editors linked about 1,950 items to a composition in IMSLP. For an aria or overture that is the whole opera, so the link
goes to `raw["reference"]` and is not used as the work's id.

## People

A composer gets a record with birth and death year and other spellings (`also_known_as`). A performer gets one when the
editors identified them or when they appear at two concerts or more, and if more than a surname is known. The others stay
a printed name on their concert. Performers are credited per work. The programmes name no orchestra, and a conductor only
in a printed note, which is not read.
