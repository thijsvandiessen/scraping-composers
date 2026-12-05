# pianist_genealogy

[Pianist Genealogy](http://pianist-genealogy.com/Default.aspx) is one piano teacher's database of about 5,500
pianists: their dates, nationality, occupation, where they taught, and who taught them. This source reads every
person's page and claims the facts and the teacher links.

## How far to trust it

The About page names its sources: The New Grove, Baker's Biographical Dictionary (editions 1–5 and 2001),
Schonberg's *Great Pianists*, Kaiser, Hinson's *Pianist's Dictionary*, Timbrell's *French Pianism*, Walker's Liszt
and a few more pianist dictionaries, plus personal interviews and "web and wiki pages". No single fact carries a
citation. It is more careful than `classicapedia`: a teacher link here is a structured row, not a name pulled out of
prose.

Most pages are stubs. The author marks each page `Research Completed` or not, and only about a fifth of a sample
spread across the site was complete. A stub usually has a name and nothing else. `raw["research_completed"]` keeps
the flag.

The site states no licence. `raw` holds the page's fields verbatim and the page URL. The free-text note
(`Misc_Information`) is kept there too, as the author typed it, and claims nothing.

## Crawl

The site is ASP.NET WebForms, and its search grid pages through postbacks. Every person's page, though, answers a
plain GET at `SelectedPianist.aspx?ID=<n>`. The adapter walks the IDs from 1 and stops after 50 unused ones in a
row. An unused ID is served with a 200 and an empty grid. The IDs are dense: a sample of every 47th ID up to 5,410
found a person at each.

It uses plain HTTP, because HTTPS presents the shared host's certificate (`*.win.arvixe.com`). robots.txt is a 404.
At one request a second a full crawl takes about an hour and a half. Ten failed requests in a row end the run with
an error, so a site that is down does not look like a site that has shrunk. Every page that answers is mirrored,
unused IDs included, so a restarted run does not pay for the gap at the end twice. `--max-pages` caps the IDs
requested.

## Teacher links

The teachers grid names each teacher by the `Last_Name` and `First_Name` fields of the teacher's own page, so a link
is resolved by matching those two strings exactly against every page crawled. Documents are therefore only produced
after the whole walk. A row whose fields no page carries, or more than one page carries, is not claimed. It stays in
`raw["teachers"]` with `id: null`. A resolved row records the teacher's page `id` there.

A link becomes `student_of`, naming the teacher by their label here. The grid's years become `start` and `end`:
`"1950"` is both, `"1883-6"` is 1883 to 1886, `"until 1856"` and `"graduated 1935"` only end. Other shapes
("Summer 1914 & 17") give no qualifier. The location ("Moscow Conservatory") has no qualifier to go in, so it stays
in `raw`. The site's "Show students" view is the same relation from the other end, so no `teacher_of` is claimed.

## Names

The warehouse keys a person on their label, so the label must name one person:

- The label is `First_Name Last_Name`. A first name ending in an apostrophe runs into the surname
  (`Annie d'` + `Arco`).
- Parenthesised and bracketed parts of the first name are left out of the label and claimed as aliases.
  `(Johann Christian) Ludwig` follows Grove's convention for names used less often; `Gintautas [Gintas]` carries a
  nickname.
- A page with no first name, or with the placeholder `xxxx`, is skipped, because a surname alone names nobody.
- Two pages whose labels fold to one key (case, accents and punctuation aside) are both skipped, together with every
  link to them, as in `classicapedia`.

`Alternate_Name` becomes `also_known_as`. `"Long, Marguerite"` is read as surname then given names, and Grove's
family numbering (`"Abel: (5) Johann Leopold Abel"`) is stripped. A note in lower-case parentheses
(`"(jazz and classical)"`) is dropped, and a one-word alternate names nobody. Some alternates are given names only
(Gottfried Boon's `"Johan Gottfrid"`), and nothing on the page says so. They are claimed as written; an alias with no
surname matches no one.

## Other fields

- `Birth_Date` and `Death_Date` become `born_on` and `died_on`, to the precision stated (`1795-07-24`, `1795-07`,
  `1795`). Two calendars on one year (`"24 Aug/6 Sept 1908"`) give the year. A hedge (`"c. 1800"`,
  `"1918 or 1919"`) gives nothing.
- `Occupation` is split on commas, `/`, `&` and "and". Composer, conductor and teacher (also "piano teacher",
  "pedagogue") become `has_profession`. An instrumentalist that `canonical_instrument` knows ("Pianist",
  "Harpsichordist") becomes a verbatim `performs_as`. Anything else ("writer") stays in `raw`. Being in the
  database does not by itself make anyone a pianist claim: nothing is inferred.
- `Nationality` is an adjective ("Russian", "American/Cuban"), not a country, so it stays in `raw` rather than
  becoming `citizen_of`.
- The "taught at" grid (institution, position, years) stays in `raw["taught_at"]`. The vocabulary has no predicate
  for a teaching post at an institution yet.
