# composer-schema

The source contracts: the document types every scraper produces and the
warehouse ingests, and the `SourceAdapter` interface. It has no heavy
dependencies, so every tier can import it without pulling in httpx, SQLAlchemy
or the scraper stack.

- `__init__.py` — `ScrapedDocument`, `EntityDocument`, `WorkMentionDocument`,
  `SourceClaim`, `SourceAdapter` and `RefreshCadence` (when a source is due
  again), plus document serialization for the bucket. A document's optional
  `language` is the language tag the source *states* for its name or title
  (a Wikidata label's `en`, `mul` or `de`), and `None` when it states none. It
  is never guessed: a page's language says nothing about a title printed on it
  ("Adagio in g-moll" on an English page), and titles are too short to detect.
  A `SourceClaim` may carry `qualifiers`, `(key, value)` pairs that say more
  about the claim without being claims of their own, the way a Wikidata
  statement carries a start time: the subject taught on a `student_of` edge.
  They are sorted, so equal qualifiers make equal claims, and claims differing
  only in their qualifiers are two claims. `encode_qualifiers` gives the
  stored form, canonical JSON text (Postgres `json` has no equality, and
  claims are compared).
- `ontology.py` — the claim vocabulary. Every predicate a claim may carry is
  listed once, with the kind of object it points at (an entity kind or a
  literal), one line on what it asserts, and a theme (`life`, `relation`,
  `authorship`, `work`, `edition`, `person`, `performance`, `place`,
  `institution`, `taxonomy`, `bookkeeping`). A theme is what a timeline or
  graph view is built from, so a view of "who taught whom" reads `relation`
  and nothing else. It records today's usage
  without renaming anything; where sources disagree (`has_genre` is an entity
  from Wikidata, a literal from IMSLP) the entry allows both and says so. The
  scraper suite fails on any predicate not listed here. Each predicate also
  lists the qualifier keys it allows: `student_of` and `teacher_of` take
  `subject`, `start`, `end` and `kind`, where `kind` is a `StudyKind`
  (`primary`, `mentor`, `masterclass`) set only when a source says so, so a
  teaching claim without one is *unspecified*.
- `kinds.py` — the label-based ensemble guard. Every source that credits
  concert or recording participants files each credited *name* as a person,
  whether it names a violinist or an orchestra. A label carrying an ensemble
  word ("Symphony Orchestra", "Knabenchor", "String Quartet") is stored as an
  `ensemble` instead. The word list is deliberately narrow: re-kinding a real
  person is the worse error, so an ensemble whose name says nothing about being
  one stays a person until the list earns another word. The same module types
  an ensemble from its name (`ensemble_type_from_name`) and holds
  `CLASSICAL_NAME_CUES`, the words `wikidata_ensembles` admits a genre-less
  musical group for, each with the type the typer reads it as.
- `instrumentation.py` — folds stated scoring ("Klavier zu vier Händen", "for
  string orchestra") onto canonical scoring categories, so "every work for
  piano" is a query rather than a `LIKE` across spellings. It refuses to guess.
- `instruments.py` — folds performer credits (`performs_as`: "Piano", "viool",
  "Englischhorn", "flute/piccolo") onto canonical instruments, reusing
  `instrumentation`'s table plus the spellings credits use (Dutch, singers'
  credits, period instruments). Voices count as instruments; roles that play
  nothing (conductor, dancer, narrator, producer), ensembles and unknown words
  are `None`. `family_of` gives the instrument a player doubles on (an English
  hornist is an oboist), for modern doublings only: a period instrument
  (baroque oboe, fortepiano, viola da gamba) is its own family, except that
  period instruments of one tradition share one (theorbo → lute). "Bass" is
  the voice.
- `shorthand.py` — reads publishers' orchestral shorthand in both dialects
  (Chester/Novello `3223 / 2230 / timp.perc / str[8]`, Boosey
  `3.2.2.3 - 2.2.3.0 - timp - strings[6]`) into the instruments a work
  includes.
- `scoring.py` — reads a catalogue's one scoring field, whichever form it is in
  (a phrase, shorthand, or a short list like "voice, piano"), into what the work
  is for and what it includes.
- `catalogues.py` — catalogue numbers normalised per composer into
  `(scheme, value)` pairs: `K`/`KV` both Köchel for Mozart (lettered numbers as
  `KV6`), `K` as Kirkpatrick for Domenico Scarlatti, Hoboken separators unified,
  `BWV`/`HWV`/`TWV` (also spelt `TVWV`)/`BuxWV`/`SWV`/`RV` for anyone, `WoO` and the appendices
  (`Anh.`, `BWV Anh.`, `KV Anh.`) as schemes of their own, and the bare letters
  (`D`, `S`, `LW`, `B`, `L`, `H`) only for the composer who uses them. The
  composer-scoped catalogues (#361) also cover C.P.E. Bach (`Wq`, Helm `H`,
  `BR-CPEB`), J.C. Bach (`Warb`, `Ty`), W.F. Bach (`F`/`Fk`, `BR-WFB`), Purcell
  `Z`, Graupner `GWV`, Lassus `LV` (and `LV Anh.`), Chopin (`B`, `KK`), R.
  Strauss (`TrV`, `AV`), Wagner `WWV`, Bartók (`BB`, `Sz`), Bruckner `WAB`,
  Nielsen `CNW`, Zelenka `ZWV`, Michael Haydn `MH`, Poulenc `FP` and Janáček
  `JW`. The catalogues the work-review queue printed but the parser could not
  read (#184) are there too: Debussy's revised Lesure `CD` beside `L`, Ravel
  `M`, Puccini `SC`, Monteverdi `SV`, Marc-Antoine Charpentier `H`, Pachelbel
  `P`, Weber `J`, Stravinsky `K`, Gounod `CG`, Rameau `RCT`, Beethoven `Hess`,
  Mahler `GMW`, Berlioz `H`, Byrd `T`, Smetana `JB` (`JB 1:100`), Paganini
  `MS`, Villa-Lobos `W`, Frescobaldi `F` (`F 12.30`), Froberger `FbWV`, F.X.
  Gruber `H`, Boccherini `G`, Gluck `Wq`, Grieg `EG`, Josquin `NJE` and
  Alessandro Scarlatti `H`. The prefixes a title is searched for are built from
  these entries, so a catalogue added here is read without a second list to
  keep in step, and a plain number's leading zeros are dropped (`K011` is
  `K 11`); a composer entry can require a given name, or its initials in full
  (`C.P.E. Bach`, `Strauss, R.`, but not `J.S.` or `J.`), which tells the Bach
  sons apart. Only Helm's numbers keep a dotted part (`H 542.5`); Holst's,
  Honegger's and Martinů's `H. 103.2` is `H 103`, as Hoboken's `I 104.2` is
  `I:104`. A letter several composers' catalogues use is stored as a scheme
  per composer (`H:CPE Bach`, `H:Holst`, `H:Honegger`, `H:Martinu`,
  `H:Berlioz`, `M:Ravel`, `B:Chopin`, `B:Dvorak`, `L:Scarlatti`, `L:Debussy`), so their numbers never
  meet (#456); `scheme_label` gives back the letter for display.
  `CATALOGUE_SCHEMES` is the set of every scheme the parser produces. A
  range or list (`BWV 1046-1051`, `TWV 40:2-13`, `BWV 1046, 1047`) is one pair
  whose value is the set in canonical form (`1046-1051`), never its first
  number; `catalogue_members` expands it (refusing a range wider than
  `MAX_RANGE`, #378) and `catalogue_set` joins several numbers or sets into
  one. `normalize_wikidata_code`
  reads a Wikidata P528 code by its catalogue item: `WIKIDATA_CATALOGUES` maps
  checked QIDs to the very scheme objects above (the Köchel editions to
  `KV`/`KV6`, Terry's `238/3` to `Ty`); in a mapped item a bare `Anh.` is that
  catalogue's appendix (`KV Anh`, `BWV Anh`, the sixth edition's lettered `Anh.
  C 27.06` as `KV6 Anh`), an edition marker is no number (`KV6 173dB`), a
  sibling catalogue's prefix is read as that catalogue (`Wq 117` in the
  Bach-Repertorium), and a code written as an opus keeps it. A code in any
  other catalogue gets the item as its scheme, `wd:<QID>`, except in
  `NON_WORK_CATALOGUES` (rights societies, record labels, libraries), whose
  codes number registrations, releases or holdings rather than works and are
  not read. The warehouse's work matcher keys on these.
- `spelling.py` — bracketed spellings: `Bartok [Bartók], Béla` is "Bartók,
  Béla" (#457), and `Watts, Andre (André)` is "Watts, André". A bracket is applied only when it is the word(s) before it with
  the accents put back (Paert/Pärt, Mork/Mørk count too); another name or an
  annotation stays where it is. The `nyphil` scraper reads its names with it,
  and the warehouse applies it to every person label, so older bronze
  snapshots fold in as well.
- `text.py` — small, dependency-free text helpers (`strip_diacritics`,
  `collapse_ws`, `distinct_ci`) shared by `composer-schema` and downstream
  tiers.
- `testing.py` — `person()`, `genre()`, `mention()`, `FakeSource` and friends, which every
  other member's tests use (the warehouse re-exports them).

## Tests

```sh
uv run --directory packages/composer-schema pytest --rootdir . --cov=composer_schema
```

| File | Covers |
| --- | --- |
| `test_schema.py` | Refresh-cadence staleness (static never due, never-run always due, naive timestamps as UTC), the document factories and `FakeSource`, and serialization round-trips (claim qualifiers included, sorted so equal ones compare equal, reading as none from bronze written before them, and stored as canonical JSON); a document's `language`: unknown unless given, round-tripping, unknown in bronze written before it existed, refused when it is not a language tag, and keyword-only so positional fields keep their place. |
| `test_ontology.py` | The claim vocabulary: every predicate has a meaning and an object kind, names are unique, themes cover the vocabulary exactly once, `relation` is person-to-person, and `check_claim` rejects unknown predicates and wrong object kinds; teaching claims accept their qualifiers, and a qualifier the predicate does not allow, an unknown study kind or a qualifier stated twice are rejected. |
| `test_premiere.py` | The `raw["premiere"]` convention: ISO dates at year, month or day precision (BCE too), anything else ignored rather than guessed, and the precedence rule (earliest date wins, a full date refines a bare year). |
| `test_catalogues.py` | Catalogue normalisation: K/KV as one Köchel number, sixth-edition KV6 numbers (both from `K. 183/173dB`), Scarlatti's Kirkpatrick and Longo, relatives excluded, Hoboken separators, bare letters with and without the matching composer, Liszt's S vs LW, universal catalogues, appendices, WoO, structured fields with an opus, and ranges and lists (#358): `-`/`–`/`—`/`to` alike, the same form across BWV, HWV, TWV and Hob, never the first piece, list and range agreeing, what only looks like one (a movement `BWV 825-4`, a year, `BWV 57, 8`) keeping its first number, and `catalogue_members` (oversized, backwards and hyphenated external ids refused, #378); the composer-scoped catalogues of #361 with each ambiguous letter (`H`, `B`, `F`, `Z`, `LV`, `MH`, `KK`) refused for anyone else, the Bach sons told apart, Purcell's `Z.802-811` as a set, C.P.E. Bach's numbers within a collection (`Wq 117:39`, `H 542.5`, `BR-CPEB C 48.1`), a letter that is no reference not hiding the one after it, and Wikidata codes read by their catalogue item: mapped QIDs (the Köchel editions, Helm, Terry, a code in another catalogue than its item) and the `wd:<QID>` fallback (a range kept a set, a hyphenated number not, Rinaldi's `R. op.` and `op.` no opus, `deest` nothing). The #373 review cases: the Wikidata map reusing the parser's scheme objects, a sibling catalogue's prefix in a mapped item (`Wq 117` in BR-CPEB, `Ty 238` in Warburton's) while a section that looks like one stays a section (`Fp 12`), the Köchel edition marker (`KV6`/`KV⁶`/`K6 173dB`), a bare `Anh.` as the item's appendix (`KV Anh`, `BWV Anh`, `KK Anh`, lettered `KV6 Anh`, also in a title, each in `CATALOGUE_SCHEMES`), an opus-spelled code keeping its opus, rights-society, record-label and library codes read as nothing, Hoboken dropping a work's part (`I 104.2`), the dotted part kept only for Helm, initials standing for the given names (`C.P.E.`, `J.C.`, `W.F.`, `R.`) but never the wrong ones (`J.S.`, `J.C.F.`, `J.`), and a shared letter (`H`, `B`, `L`) stored as one scheme per composer, no scheme code held by two composers' catalogues, and `scheme_label` showing the bare letter (#456). `catalogue_set` joining numbers and sets into one value. IMSLP's Köchel edition markers (`K 6 .340b`, `K⁶.497a`, `K 9 .Anh.A 47/01`) read as the number after them, for Mozart only, and `K. 439b/3` is a piece of `K. 439b`, not `K. 3` too. The catalogues read from the work-review queue's titles (#184), one case each, including Debussy's `CD` beside `L`, Smetana's `JB 1:100`, Frescobaldi's `F 12.30`, Stravinsky's `K011` read as `11`, `TVWV` as Telemann's `TWV`, and Ravel's `M` and Marc-Antoine Charpentier's `H` meaning nothing for Debussy or Gustave Charpentier. |
| `test_kinds.py` | The ensemble guard (#174): ensemble labels recognised, musicians left alone, and only `person` second-guessed; the name typer reads every classical name cue the way `wikidata_ensembles` admits it, without widening the guard. |
| `test_instrumentation.py` | Scoring categories: combinations yield their parts, ensembles list their members apart, unrecognised scoring yields nothing, Wikidata's instrument labels ("string section", "human voice") found, and the category tables are consistent, `ENSEMBLES` and `SECTIONS` included. |
| `test_spelling.py` | Bracketed spellings applied: single and multi-word, several in one name, round brackets, a stray space before a comma, transliterations NFKD does not fold (Pärt, Bär, Mørk) and punctuation (Gung'l); left in place when another name (Buchalter, István, Karrer), when it refers further back (Hérold), an annotation (`[-Vogel]`) or the whole name. |
| `test_shorthand.py` | Real catalogue entries in both dialects: desks, doublings, percussion, string parts, score order, German abbreviations, sections joined without spaces, extra players between desks, a desk with several doublings, and refusing what is not shorthand. |
| `test_scoring.py` | A scoring field read as a phrase, a short list or shorthand, with counts ("2 violins") and a choir's voices ("(SATB)") left out; a list with an unread part, an orchestral section or too many parts says nothing. |
| `test_text.py` | Shared text helpers: diacritic stripping (`strip_diacritics`), whitespace collapsing (`collapse_ws`), and case-insensitive order-preserving deduplication (`distinct_ci`). |
| `test_instruments.py` | Credits folded onto canonical instruments in English, German and Dutch spellings, period and traditional instruments kept apart, roles, ensembles and unknown words giving nothing, a credit naming two instruments, "bass" as the voice, modern doublings folding into a family and period instruments not, the family table naming only known instruments, no spelling listed under two instruments; and, property-based, a canonical name and a family each their own, canonical idempotent on any text, and case or padding never changing the answer. |
| `test_parsing_properties.py` | Property-based (Hypothesis) over generated and arbitrary text: no parser raises on junk; `strip_diacritics`/`collapse_ws` idempotent and `distinct_ci` keeping the first of each casefolded value; premiere precedence a strict order that settles on the same date whatever order sources arrive in; catalogue references found in order inside the text, case-insensitive, a range holding every number it spans and a list the same set however it is ordered; instrumentation naming only known categories, a spelling leading with its own; and shorthand counting only instruments it names, each with a positive count. |
