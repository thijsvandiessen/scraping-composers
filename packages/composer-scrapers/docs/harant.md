# harant

[World Composers](https://www.harant.co.uk/) is one compiler's database of "people who have written music and had it
performed": about 50,500 composers (December 2026), each with names, where and when they were born and died, and a
free-text note. The compiler updates it daily. This source reads the whole alphabetical list and claims each
composer's dates, places and other names.

It was found through the source list of *Statistics in Historical Musicology*
([Composer Datasets](https://musichistorystats.com/resources/datasets/composers/)). Of the sources listed there, it
was the one both open and new to this project. Musicalics returns 403 and its robots.txt opts out of AI use, Naxos
returns 403, and composers-classical-music.com is offline. Wikipedia's lists are already covered through Wikidata,
and Oxford Music Online needs a subscription.

## How far to trust it

There are no outside identifiers and no citations: the `Ref` column is empty on every row, so the person model
treats it as low-trust (`LOW_TRUST_SOURCES` in `composer_warehouse.persons.corpus`). Its years are read only for a
record no other source dates: beside another source's year it is dropped, so it never outvotes or contradicts one,
and it never counts towards dates two sources corroborate. Its dates are good: where Wikidata dates the same linked
person, Harant's year agrees for 97.5% of births and 98.5% of deaths (December 2026). Its value is breadth. In a rough name and birth-year match against gold,
about 27% of rows matched a known person on surname and birth year, 4% on name only, and about 69% matched nobody.
Most of those are minor figures, many of them British.

The site states no terms and its robots.txt is a 404. The home page's password form guards the compiler's editing
suite (`composers/edit.php`), not the list. `raw` keeps every cell verbatim, plus `last_name` (the surname as filed,
which the warehouse's name split reads) and the letter page's URL.

## Fetch

The whole list is 26 GETs, `composers/display.php?letter=A` to `Z`. Each answers one HTML table with every composer
filed under that letter: B is the longest, at about 5,000 rows and 1.6 MB. Each page states its own count ("Number
of records is 2326"). A page holding fewer rows than it states fails the run and is not mirrored, and so does a
failed request: a letter missing from a run would read as its composers having left. One request every two seconds
makes a run about a minute. `--max-pages` caps the letters.

The pages are Windows-1252 but declare `charset=Western`, which no decoder knows. httpx would fall back to UTF-8 and
mangle every accented name, so the adapter decodes the bytes itself. The database has lost some letters at the
source: `Ceské Bud?jovice` arrives with the `?`.

## Names

The warehouse keys a person on their label, so the label must name one person:

- The label is the forenames and then the surname. A particle ending in an apostrophe runs into the surname
  (`Matteo d'` + `Amico`).
- Grove's parentheses mark names not used. They are left out of the label (`(Johann Georg) Wilhelm Schneider` is
  Wilhelm Schneider, `H(arold) Temple Smith` is H. Temple Smith, `Acha (Alemán)` is Acha) and put back in an alias
  (`Johann Georg Wilhelm Schneider`; `Allende (-Blin)` gives the surname `Allende-Blin`).
- Square brackets hold everything else. Grove's numbering of namesakes (`[i]`, `[ii]`, `[iii]`) becomes a numeral at
  the end of the label: `Johann Strauss II`, as Wikidata labels him. It is what keeps the three Johann Strausses
  apart, so no alias drops it. Titles (`[Sir]`, `[Revd.]`) are dropped, and so is a leading `Mrs`. The rest are
  other names, claimed as `also_known_as` beside the name used: other spellings (`José [Josep] Pujol` → Josep Pujol),
  birth names (`[orig. Eordogh]`, `[née Barnby]`), and pseudonyms (`[ps. ...]`, `[aka ...]`). A pseudonym is kept
  only if it is more than one word.
- `or` and `;` start an alternative, so only the first name is used. A `?` marks a doubt: it is dropped from the
  label, and a bracketed name carrying one is not claimed.
- A row whose label or alias would still carry markup, a list or a title of nobility ("Prince of Saxe-Weimar") gets
  no label or claims no alias. A row with no forename, or only initials, is skipped, because a surname alone names
  nobody. That skips about 1,100 rows.
- Two rows whose labels fold to one key (case, accents and punctuation aside) are both skipped, as in `classicapedia`
  and `pianist_genealogy`. That skips about 290 rows.

About 49,100 composers come out of a full run.

## Dates

`Date of Birth` and `Date of Death` become `born_on` and `died_on`, to the precision they state for certain:

- `1924-08-24` and `1909.06.12` give the day. A `00` month or day is not known (`1861-00-00` is 1861), and an
  impossible date gives its year.
- A bare year gives the year.
- `4/6-1942` is an English birth-registration quarter, April to June. It gives the year for the April, July and
  October quarters. A January to March registration may be a birth from the December before, so it gives nothing.
- A Russian date in both calendars (`1900.03.07 [n.s.]; 1900.02.22 [o.s.]`) is read in the new style.
- Everything else hedges and gives nothing: `c.1829`, `?1850`, `1817 or 18`, `after 1711`, `late C17`, and baptism
  and burial dates (`baptd. 1635.08.01`, `1908.10.29 buried`).

A full run claims about 39,800 birth dates and 31,900 death dates.

## Places and notes

`Birthplace` and `Where died` become `born_in` and `died_in`, naming the town the cell names first: `Bolton, Lancs.`
is Bolton. A bare place links to the Wikidata place of the same name, and the county after it would only keep it
from matching. A qualifier in parentheses is dropped (`(Upper) Broadheath` is Broadheath), and `Kishinev/now
Chisinau` is Kishinev. A cell with a doubt or a lost letter (`?`), an alternative (`; or`, ` or `), a renaming
(` now `) or only a region (`(Bavaria)`) claims nothing.

Every composer claims `has_profession` composer. A note that says what else they did (`also organist`, `mainly
conductor`, `also pianist & conductor`) is read like a `pianist_genealogy` occupation: instruments become
`performs_as` and professions `has_profession`. Other notes ("still living 2024", "died aged 79") stay in `raw`.
