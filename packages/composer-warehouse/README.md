# composer-warehouse

The silver staging database: loading bronze snapshots into it, and the
interpretation passes over what was loaded — work matching, person dedupe,
concert and recording derivation — plus `rebuild-silver`, which replays the
whole bucket through the current code.

## Ingest flow

Every source moves through the same pipeline; only the adapter knows the
source's protocol.

1. **Fetch** — the source's `SourceAdapter`
   ([`composer-scrapers`](../composer-scrapers/README.md)) yields a stream of typed
   documents: `EntityDocument` for named entities (with `SourceClaim`s attached)
   and `WorkMentionDocument` for concert-programme `(composer, title)` entries.
   [`composer-bronze`](../composer-bronze/README.md) writes the stream to the bucket.
2. **Load** — the ingest loop (`ingestion/`) opens an `IngestRun` and consumes a
   snapshot:
   - A document already known for this source — matched on
     `(source, external_id)` — always gets its `last_seen` timestamp
     touched; if its content (title/composer/raw, or name/url/raw plus claims)
     differs from what's stored, that's updated too. A changed work mention is
     also re-run through the matching pipeline, so a corrected title doesn't
     keep the decision made for the old one (a mention that re-matches
     elsewhere leaves its previous work behind for the dedupe pass to fold in).
     An unchanged re-sighting costs no extra write beyond the timestamp bump,
     which is what makes re-ingesting idempotent.
   - A re-sighted record's claims **replace** what it claimed before
     (`ingestion/retract.py`, #531): a claim it no longer makes is deleted, so a
     restated count or a birthplace re-keyed on its QID does not stay beside
     the new one. A claim that another record of the same entity in this source
     still makes moves to that record, and one is kept while some of those
     records were not in the run.
   - An entity's `last_edited_at` moves when one of its claims comes or goes or a
     record's name changes. The bookkeeping predicates (Wikidata's statement,
     identifier, sitelink and work counts) don't count, as they change on
     nearly every fetch (#529).
   - A new `EntityDocument` is attached to a canonical `Entity` via its
     normalized `(kind, dedup_key)` (created if the label is new) and stored
     verbatim as an `entity_records` row; its `SourceClaim`s, plus a
     `mentioned_in` claim recording where it was found, become `claims` rows.
   - A new `WorkMentionDocument` lands in `raw_work_mentions` and immediately
     runs through the work-matching pipeline (see [Works](#works)).
   - A **placeholder name** is never minted as a person: "Anonymous",
     "Traditional", "Various (Artists)", "Unknown", "N.N.", "null", "Audience" and
     their spellings (`PLACEHOLDER_PERSON_KEYS` in `ingestion/entities.py`), nor
     is a piece of a page: a Markdown heading, or a label over 200 characters. Sources
     keep them verbatim, so the warehouse decides. A mention by one gets no
     composer (its `raw_composer` keeps the attribution), a claim pointing at
     one is dropped, and a source's own record for one is stored with no entity.
     The match is exact on the whole dedup key, so "Anonymous 4" (an ensemble)
     and "Anonymous IV" (a theorist) stay people. Before this, Anonymous alone
     collected 3,907 credits and entered the person dedupe as a top composer.
   - A person's **label is cleaned** before it is keyed (`clean_person_label`
     in `ingestion/entities.py`): a markdown tag link becomes its text
     (`[Mozart](https://theclassicreview.com/tag/mozart/)` → "Mozart"), a
     bracketed respelling is applied (`Bartok [Bartók], Béla` → "Bartók, Béla",
     `composer_schema.spelling`; this also folds the nyphil runs bronze kept
     from before the scraper applied it), a wholly bracketed name becomes its
     inside (`[Senfl, Ludwig]`), and a trailing arranger or
     model note is dropped ("Chopin (arr. Liszt)", "Bach (Arr: Gounod)",
     "Crüger, Johann (nach Loys Bourgeois)"), and a publisher's credit line
     keeps only its composer (`Britten - Tircuit, Heuwell (Arranger)` →
     "Britten"), and IMSLP's note telling namesakes apart
     (`Aleksandrov, Anatoly @author^`) and a trailing comma go. A bare URL, like the Wikidata "unknown value"
     (`…/.well-known/genid/…`), counts as a placeholder and is never a person.
     The scrapers clean these themselves now, but bronze keeps their older
     snapshots and a rebuild replays them. Kept, each was a person of its own
     that shared no key with the plain name. Bronze and `raw_composer` keep the
     verbatim string. A new person whose label still carries `[`, `](http` or a
     URL is logged (not dropped), so a new source's shape gets noticed.
   - A record's **life dates are checked** before its claims are stored
     (`ingestion/validate.py`): a `born_on` or `died_on` naming no year or a
     year after this one, a death before the record's own birth date, or a
     lifespan over 122 years is kept out of `claims` and stored once in
     `rejected_claims` with its reason. A record may give alternatives
     (Wikidata's "born 1000 or 1113, died 1148"), so a year is refused only
     when it fits none of the dates at the other end. Years are never guessed:
     `classicalmusiconline`'s "551-479" (Confucius, BC without the sign) and
     its "2024-1935" (swapped) have the same shape, so both are refused. Only
     what one record says about itself is checked; sources that disagree are
     left to the [quality report](#quality-report).
   - A person's **name is split** into given name and surname when the entity
     is minted (`composer_models.person_names`): a "Surname, Given" label at
     its comma, which is the source saying where the surname ends, and is then
     labelled in natural order ("Porter, Cole" → "Cole Porter", under the same
     key and id); any other name at its last word, with the lower-case
     particles before it ("Ludwig van Beethoven" → "Ludwig" + "Beethoven"). A
     name with no safe split (a single name, "and", a suffix or a title after
     the comma, two people) is left unsplit. A record whose content changes
     renames its entity through the same cleaning and split. The
     `person_names` pass in `refresh_derived` then refines the split from the
     entity's other records (see [People names](#people-names)).

   Existing keys are preloaded up front and commits happen in 1000-record
   batches, so the per-record loop needs no queries. New rows are written with
   their batch rather than one by one (`IngestState.settle`); a record repeated
   within a batch writes it early, since an update needs the row's id. A mid-run failure commits
   what was ingested so far and marks the run `failed` with partial counts.
   The lookups that span every source (entity keys, work match candidates,
   premieres; `IngestCaches` in `ingestion/state.py`) cost a scan of every
   entity and a re-read of every work title, so `rebuild-silver` loads them
   once and passes them from source to source (#136). Before each run they
   re-read just the works the previous run created, extended or whose composer
   it renamed, which leaves them as a fresh load would build them; after a
   failed run they are reloaded.

   **Run ids only advance on completion** (#195). The loop does not touch an
   existing row's `last_run_id`; when the run completes, `ingestion/confirm.py`
   points every row of the source it saw (`last_seen_at` at or after the run's
   start) at it, in the same transaction that marks it `completed`. So
   `last_run_id` is the last completed run that saw the row, and `last_seen_at`
   still records a failed run's sighting. A row a failed run *created* keeps
   that run's id until a completed run sees it: such rows are kept rather than
   deleted (claims, titles and concert links point at them, and a run that loads
   one snapshot of a source does not prove the others' rows gone), and
   `composer-ingest runs` lists them per source (`unconfirmed_counts`).
3. **Record** — the finished run's status, seen/new counts, and timestamps land
   in `ingest_runs` (shown by `composer-ingest runs` and the admin API).

## Works

Concert programmes name works as free text — "Symphony No. 5 in C minor",
"Sinfonie Nr. 5 c-moll", "Beethoven's Fifth" are all the same piece. Rather than
deduplicating on the exact title (which collides across composers and splits the
same work across spellings), works go through a resolution pipeline (`works/`):
it extracts catalogue/opus numbers, key, type and number from the title, finds
candidate works by the same composer, and scores them. Strong keys come first:
a shared Wikidata item, MusicBrainz work or ISWC, then a shared catalogue
number, then a matching opus; a scheme numbered differently on both sides is a
conflict. Otherwise a `difflib` title comparison sharpened by the extracted
features decides (always made in the same order, since `difflib`'s ratio
depends on which string comes first and a match must not depend on which work
was ingested first; `cydifflib`, a compiled `difflib` with the same ratios,
does the comparing). High scores auto-match, middling scores are flagged for
`composer-ingest review`, low scores create a new work. A title with a catalogue or
opus number that no work has creates one too when only an unnumbered work comes close:
in review the number would have no work, and every later mention of it would land there
as well ("Vioolconcert in E, BWV 1042" beside "Violin Concerto No. 2 in E"). Work ids are assigned at
creation, not derived from the title. A source writes a title the same way each
time, so a run remembers its searches (`works/memory.py`): a repeated title is
scored only against the works added or changed since, and then decided afresh,
because a work created in between can change the answer. The tables are described in
[`composer-models`](../composer-models/README.md#data-model).

**Title details** settle what an identifier cannot (#184). Besides the number
and key, `extract.py` reads a place in a series given without "No." (a Roman
numeral, an ordinal word, "2nd", a number straight after the first word:
"Sonate VI", "Il secondo libro", "Madrigals, Book 3", "Psalm 23"), a voice count ("6vv", "a 4"), a
year stated at the end ("(1838)", ", 1604"; it is no longer part of the text
`difflib` compares), a count of pieces ("7 Songs"), a key's note when no mode
is given ("in F"), whether a numbered set ("Concertos, BWV 1046-1051") meets
one piece ("Concerto No. 1"; never the same work, linked `part_of` instead)
and the instruments named (keyboards as one, a range such
as "alto recorder" as its own). In the fuzzy score each of these that
differs, and a differing work type, halves the title ratio (a key 0.7), as a
differing number always has; instruments conflict only when neither title's
set holds the other's, so "Violin Sonata" is no conflict with "Sonata for
violin and piano". A title that says which work of its kind it is (a number,
sequence, key, or catalogue or opus number) against one that does not
("Overture in G minor" / "Overture", "Symphony No. 75" / "Symphony in D
major", "Magnificat, H. 74" / "Magnificat") is capped at 0.89: review at
best, unless the same-title rule below finds the composer has only the one.
An external id (Wikidata, MusicBrainz, ISWC) is no such number: a "Symphony No. 5"
that has one is still Mahler's "Symphony No. 5, GMW 44".
A title with an id that no work has still makes a new work when the closest
work has neither a number nor an id. So does a title
the composer has only a piece of: "PORGY AND BESS" beside "[Porgy and Bess]:
Summertime". A title with its translation ("PINES OF ROME (PINI DI ROMA)")
matches a work by either, when the composer has only one such work. Forms,
instruments and a few names are compared as one word in Dutch, German, French and
English ("Pianoconcert" / "Concerto for Piano and Orchestra", "Guillaume Tell" /
"William Tell"). Of two works of one name, a title without a number means the
only numbered one. Each rule was measured on corpus-labelled pairs: the review
cases one catalogue lists as two works, and title pairs an identifier ties
together.

**A number of an opera is not the opera.** A title that names a number of a larger
work after a colon ("Norma: Aria", "Lodoïska: Overture") halves its ratio against
the work itself, against another number of it ("Norma: Duet") and against a title
that names no opera ("Overture in G major"), so the first concert that gave the
aria makes it a work and the next ones find it. Two titles of the same kind of
number, or the same dance, halve it too when no name of one resembles any of the
other: "Overture Jessonda" and "Overture Alruna" are alike only in what they are.
When each has one name of its own beside a shared one ("Iphigenie in Aulis:
Overture" / "Iphigénie en Tauride: Overture") the score is capped at 0.89. The
other way round, a new title in another language may become a second work where it
used to wait for review.

**One opus, several pieces.** An equal opus matches, except where the titles say
they are different pieces of it. These never match (`opus_number_conflict`,
`opus_conflict`):

- two numbers, or two letters ("Op. 72a" / "Op. 72b");
- a lettered suite or overture against the plain opus ("Nutcracker Suite, Op.
  71a" / "The Nutcracker, Op. 71");
- a numbered overture against an opera or overture of another name ("Leonore
  Overture No. 3, Op. 72b" / "[Fidelio]: Overture, Op. 72b");
- one numbered piece against the whole set ("At the Ball, Op. 38 No. 3" / "6
  Romances, Op. 38"), or against a piece in another key.

These go to review (`opus_doubt`):

- two different forms ("Capriccio brillante" / "Serenade", both Op. 22);
- a letter on one side with other words, or with words that name no work ("Suite
  for Piano, Op. 98" / "Suite for Orchestra, Op. 98b");
- a numbered overture or piece against an unnumbered title of another name or
  form ("Valse triste, Op. 44 No. 1" / "Kuolema, Op. 44").

A numbered overture is one work whatever letter a source gives it ("Leonore
Overture No. 3" is Op. 72, 72a or 72b). A second opus in brackets counts as the
work's too: "Op. 99 (Op. 77)" matches either. "Op. 46/3" is the third piece of
Op. 46. Another name alone is no doubt: "Die Hebriden" is "The Hebrides". Where
several works share the opus, the one of the same name wins, then the one of the
same form, then the one that is an overture when the title is. An overture under
the larger work's own name still matches it, because a title does not tell
"Coriolan" and "Coriolan Overture" (one work) from "Egmont" and its overture
(two).

**A suite is not the work it is drawn from.** When only one of two titles that
share a name says "suite", they are two works (`suite_conflict`), with or
without an opus: "Der Rosenkavalier, Op. 59" / "Der Rosenkavalier: Suite, Op.
59", "Peer Gynt" / "Peer Gynt Suite No. 1". In the New York Philharmonic's
archive nearly every such pair is two works. Exceptions: a "symphonic suite", and
the works in `match._OWN_SUITES` that are a suite themselves ("Karelia" /
"Karelia Suite", "The Planets"). "Valse triste aus der Suite Kuolema" is a piece
from a suite, not a suite. Titles with no name in common are left to their
opus ("Holberg Suite" / "Aus Holbergs Zeit", both Op. 40), and a shared
catalogue number or external id still matches.

**A piece is not the work it is from.** "[The Love for Three Oranges]: March" never
matches "The Love for Three Oranges" (`piece_conflict`), so the whole work gets a
work of its own instead of waiting in review next to one of its pieces. A
work that is an overture itself (`_OWN_OVERTURES`) is left to review: "[Coriolan]:
Overture" is "Coriolan", but "Norma: Overture" is not "Norma".

**Same title, other wording.** "PLANETS, THE, OP. 32" and "[The Planets]",
"TRISTAN UND ISOLDE" and "Opera \`Tristan und Isolde\` (1854-59)",
"Mondnacht" and "Song \`Mondnacht\`": the wording differs (an article moved
to the end, brackets, a label such as "Opera", "Oratorio", "Song", "pf" or "for piano", a
number on one side) enough for the fuzzy score to send them to review. When
their words agree (order, number spelling, labels and a stated year aside),
no detail differs or appears on one side only, neither is a part,
arrangement or version, and the composer has no other work of those words,
`match.same_title` matches them (`match_method = same_title`), whatever the
fuzzy score said. Two numbered titles are left to their numbers, and a title
with no number on either side must name a work by more than its kind
("Impromptu for piano" does not). "Overture", "Suite" and "Aria" are words,
not labels: "[Candide]: Overture" is a part of "CANDIDE". A generic title
("String Quartet") is shared by several works of a prolific composer and
never qualifies, unless both titles give the same number among the composer's
symphonies or concertos and only one work has it: "Symphony No. 5 in C sharp
minor" is "Symphony No. 5", though one leaves out the key. A number within an
opus ("Op. 3 No. 8") does not count as such, and may be missing when the titles
name the piece ("Legend, Op. 54 No. 5" / "Legend"). A form counts as the same word
in every language ("Ouverture" / "Overture"), and "for orchestra" is dropped
except from "Concerto for Orchestra". Among several works of those words, one
with the title's own number goes first, then one that writes them the same. The matched work then keeps the mention's opus
(`remember_opus`: its `opus_number` column, letter included, read back by `candidate_rows`),
so "6 Romances, Op. 57" taking "Six Romances (1893)" leaves "6 Romances, Op.
38" to conflict with it.

**A catalogue lists each work once.** `classicalmusiconline`, `classicapedia`,
`imslp_works`, `openopus`, `wikidata_catalogue` and `wikidata_works`
(`CATALOGUE_SOURCES` in `works/sources.py`) average 1.0–1.1 mentions per work;
concert archives and labels name one work many times. So a record of one of
these never takes, by title alone, a work another record of the same source
already holds: `WorkCandidates.resolve` tries again against the works still
free, and the mention finds the right one or becomes a work of its own (#184).
Two pages whose titles no detail tells apart are two works however close
they read: "Laudate Dominum omnes gentes" and "Laudate Dominum de caelis"
(0.75, review elsewhere), or "Ricercar del quinto tono" and "…tuono" (0.98,
an auto-match elsewhere). A shared identifier still matches a held work, since it
is evidence the catalogue lists one work twice. Before this, 120,753 of the
172,248 review cases from these sources pointed at a work their own source
already listed (measured before the title details above), and sampled pairs
were nearly all different works.

**Catalogue numbers** are normalised per composer by
[`composer_schema.catalogues`](../composer-schema/README.md): `K. 550`, `KV 550`
and `K.550` are all Köchel `KV 550` for Mozart (lettered sixth-edition numbers
are `KV6`), `K` is Kirkpatrick for Domenico Scarlatti, Hoboken separators are
unified (`Hob XVI:52`), and a bare `D`/`S`/`B`/`L`/`H` only counts for the
composer who uses that catalogue. A range or list (`BWV 772-786`) is one
identifier naming the set, so a collection and its first piece conflict instead
of merging; a title giving both a piece's number and its set's keeps the piece's.
Several numbers in one title are a set too, however they are written: "Kadenzen
zu den Klavierkonzerten: KV 175, KV 238" is `KV 175,238`, because as two
numbers it would match both concertos and join them into one work. Besides the title, `works/sources.py` reads
what a payload states elsewhere, by its keys and not by which source sent it:
an opus/catalogue number as text (IMSLP's field, not its internal `ILB`
number), the work's Wikidata item, and Wikidata's catalogue codes, MusicBrainz
ids and ISWCs. A Wikidata catalogue code
is read by its catalogue item (`stated_catalogue`), so Terry's bare `238/3` is
`Ty 238/3`, and a code in a catalogue with no known scheme is stored under the
item itself (`wd:Q16749680`, `c 48`), which two Wikidata items still match on.
A rights society's, record label's or library's code (SACEM, a release number)
is no work number and is not read.
Henle and Bärenreiter
`catalogue_number`s are edition numbers and are not read. Every identifier a
mention brings is stored in `work_identifiers` against its work, and the
matcher's candidates carry them (`works.load_candidates`), so a work found by
its IMSLP catalogue field still matches on it in the next run.

Candidates are grouped by the **canonical** composer (#362): a mention by the
surname-only "Mozart" is matched against the works of every entity
`dedupe-persons` linked it with. A rebuild ingests every mention before any
person is linked, so `works/merge.py` (`merge_works`, run in `refresh_derived`)
folds what the replay split apart: the works of one person cluster are matched
as one catalogue (the canonical entity's works first, then each other entity's
against them, by the rules a mention is matched by, repeated until nothing more
folds). Two wordings of one title ("Bolero", "[Boléro]") fold only when neither
side has another work of that title. A composerless work folds into
the composer that owns its scheme (holds more than half of its numbers, as
Mozart does Köchel) when that composer holds the same number. Folding moves the
mentions, titles and identifiers onto the target, gives it the opus number when
it has none, keeps the earlier premiere, and deletes the duplicate.

**Parts, arrangements and versions** share their parent's number without being
it. A title cue — `(from …)`/`(aus …)`, `arr.`/`Bearb.`/`transcr.`,
`1. Fassung`/`Urfassung`/`revised version` — marks the mention as derived: it
never matches a work of another kind, and its catalogue numbers are kept as the
parent's. Two arrangements that each name their arranger, and no one in common,
are two works ("PICTURES AT AN EXHIBITION (ARR. Ravel)" / "(ARR. Leonardi)");
"(ARR. Unspecified)" says nothing either way. A movement or piece named by its place
("Symphony No. 5, Op. 67: 1. Allegro con brio") is not the whole either, nor
another movement of it, and its whole's catalogue number is kept as the parent's
too; editions number a set differently, so "5. Agnes" and "4. Agnes" of one set
are one song. `works/links.py` (`link_works`) then rebuilds `work_links`: a derived
work points at the one non-derived work by the same composer holding one of its
parent numbers (`part_of`, `arrangement_of`, `version_of`; method `catalogue`),
a movement whose title gives only an opus at the work of that opus (method `opus`),
and a `wikidata_catalogue` work *part of* (P361) another item points at the work
with that QID (method `wikidata`). A work with a single number points
(`part_of`, method `catalogue_range`) at the smallest work whose range or list
holds it, so *Invention No. 1, BWV 772* is part of *15 Inventions, BWV 772-786*
rather than of *Inventions and Sinfonias, BWV 772-801*; only sets that overlap
without nesting leave it unlinked. It runs in `rebuild-silver` and, when silver
changed, before a promote. `composer-ingest work-identity` reports, per source, the share of
works with a catalogue number or external id and how many are linked to a
parent.

**Work entities.** A publisher catalogue or Wikidata emits a `work` entity
beside each work mention, carrying what a mention cannot: `written_for` and
`includes_instrument` claims, and the parts with their counts in the record's
`raw["instrumentation"]`. `works/entities.py` (`link_work_entities`) rebuilds
`work_entities` from the mention each entity's source record resolved: same
source, and the same external id or the entity's id followed by
`:<composer QID>` (a Wikidata work's mention per composer). An anthology's
items (`<product>#<n>`) and unmatched mentions link nothing, and the link
follows a re-matched mention. `merge_works` drops a folded work's links before
the pass rebuilds them, and both run in `refresh_derived`.

## People names

Ingest splits a name from the one label it mints the person under; the last
word of a natural-order name is only a guess ("Ralph Vaughan Williams" would
be "Williams"). `refresh_person_names` (`persons/names.py`, the first pass of
`refresh_derived`) reads everything silver holds about the name and keeps the
most trusted split, in this order:

1. the label's own comma, which nothing overrides;
2. Wikidata's family names (P734) and given names (P735), which the wikidata
   record lists as `family_names` and `given_names` (`name_source`
   `wikidata`). They are statements about the person, where another record's
   comma is about one printing of the name: a library's "Dun, Tan" turns round
   a name that is already family-name-first, and Wikidata's "Tan" puts it
   right. Family names that end the label make the surname ("Vaughan" +
   "Williams", in either order); family names that follow nothing but stated
   given names start it ("Pedro Sanjuán Nortes", only "Sanjuán" stated); family
   names that start the label make a family-name-first split ("Tan Dun").
   A record or source field that marks more words as the surname than
   Wikidata states keeps its split: "Maxwell Davies, Peter" where Wikidata
   has "Davies", "Zwilich, Ellen Taaffe" where it has only the maiden name
   "Taaffe";
3. another record or work mention of the same name printed "Surname, Given"
   (IMSLP's "Vaughan Williams, Ralph");
4. a source's own name fields: `last_name` (pianist_genealogy), `family_name`
   (the LA Phil), Open Opus's short `name` beside its `complete_name`;
5. the last-word guess;
6. for a single name ("Brahms", as programmes print him), the name itself, when
   rules 1, 3 or 4 split somebody else's name at it. Wikidata's family names
   do not count here: they include given names and mononyms ("Mary", "Pink")
   that would make every bare one a surname.

Evidence for rules 2–4 is pooled by name key, the dedup key without its QID,
so the QID twin and the plain entity share it. It must be words of the label
(accents and case aside), or it is not used: a surname from rules 3 and 4 must
be how the label ends, word for word, and a Wikidata family name transliterated
differently from the label ("Rakhmaninov" for "Sergei Rachmaninoff") is passed
over, the label's spelling kept, for the rules below it. The pass also splits persons a
silver built before these columns still has, turning their surname-first
labels round, so it doubles as the backfill; a second run changes nothing.

The person model is not affected: it reads `persons.corpus.printed_name`,
which for a label turned round at its comma is the printed form kept in
`sort_name`, and the label otherwise, so `parse_name` sees exactly the string
it saw before names were split (the comma is where it ends the surname, and a
comma-less name gets its alternate readings). Measured on the live silver
(265,776 persons), no person's parse changes. Wikidata's names never outrank
the label's own comma and never change a label, so they leave the model's
input as it was too.

## People deduplication

Exact-key dedup unifies "Beethoven, Ludwig van" ↔ "Ludwig van Beethoven" but
misses surname-only ("Beethoven"), initials ("Bach, J.S." vs "Bach, Johann
Sebastian"), and other variants. The `dedupe-persons` pass (`persons/`) closes
the gap **non-destructively**:

- `extract` parses each name into surname, given names, initials and particles,
  plus its alternate readings (#201): a plain "Ye Xiaogang" read surname-first,
  and "Adrian Le Roy" or "Agathe Backer Grøndahl" with the surname as one word.
  A label with a generational suffix (`I`, `II`, `Jr`, ...) gets none, so the
  readings never make a namesake family easier to merge. The readings live in
  the matcher, not in the dedup key, so a guess is a scored, reversible
  decision rather than a fusion at ingest;
- `authority` anchors records on Wikidata before any pairwise matching (#205).
  A Wikidata person entity is keyed on its QID, so it is a stable identity
  whose `also_known_as` aliases already list the spellings the matcher would
  otherwise guess at. Every QID entity is indexed under its label and aliases,
  each under its readings, keyed on surname plus given names (word order and
  particles ignored, initials not expanded, a bare surname never indexed). A
  record without a QID whose names hit exactly one item becomes a candidate
  pair with it, scored by the same model and linked on the same threshold, with
  method `authority+<levels>`. One whose names hit several items first drops
  those its own dates put in another lifetime (a birth or death year more than
  a decade from every one the item carries), so "Alexander Varlamov, born 1904"
  anchors to the 1904 item, not the 1801 one. If exactly one item shares both
  its birth and its death year, as a trusted source gives them, that item is
  chosen: an empty Wikidata item also called "Johann Sebastian Bach" does not
  hold back the Bach of 1685–1750. A link to one of the items not chosen goes
  to review. One that still names several (two
  John Williamses, born 1932 and 1941) is held back: every machine link it has,
  anchored or pairwise, goes to review. The pairwise pass below still runs over every record, for
  the names no item carries. A birth year every source agrees on picks the one
  item born that year that does what the record is known for, and an item that
  says nothing (no dates, no profession) is no namesake of a composer.
  `dedupe-persons` reports the anchored links, the
  names told apart by dates, the links made on what someone performed, the held-back names, and how the persons without a QID came out: resolved to an
  item (by either route), resolved pairwise only, or not at all;
- a composer is linked to the one Wikidata item of exactly their name below the
  auto threshold too, when that item is a composer and the model finds the pair
  worth a review (method `authority+composer+<levels>`, score 0.99). Most
  publishers print a name and no dates, so the name is all there is; of the
  records that do have dates, 98% agree with the item they would be linked to
  ([`MODEL.md`](src/composer_warehouse/persons/MODEL.md));
- a given name written in another language or transliteration ("Josef" and
  "Joseph", "Vasiliy" and "Vasily": `compare.respelled`) is scored as the same
  name, with method `respelled+<levels>`. Such a link never costs a record its
  link to the item that spells the name as the record does. Two people of one
  surname, born and dead in the same years, with nearly the same given names
  ("Jasques" and "Jacques" Aubert) are linked as `same_life+given:conflict`;
- a name with "Jr." or "Sr." that the other lacks is never linked on the name
  alone;
- `performing` adds what a record performed, for the many conductors, singers
  and players a concert or recording source credits by name alone. A record is
  linked to the Wikidata item it is anchored to below the auto threshold too
  (method `authority+conductor+<levels>` or `authority+player+<levels>`, score
  0.99), if the names are exactly equal, the item does the same, and the item
  was alive, and at least ten, at **every** concert the record performed in. "The
  same" is conducting for a record that mostly conducts; for any other it is an
  instrument family (`composer_schema.instruments`) with at least a quarter of
  its credits, so an English horn credit fits an oboist, and every voice counts
  as one family. With recordings but no dated concerts, or an item without a birth
  year, the model must also find the pair worth a review; and someone with only
  recordings must have lived into the recording era.
  A birth year up to ten years off does not outweigh concerts within the
  item's lifetime. When no item of the name does the same, one spelled another
  way may: "Wladimir Jurowski", a conductor, is Vladimir and not the composer
  Wladimir.
  Of several items with one name, the only one that does the same, and could
  have performed all of it, is chosen; two of them stay a guess. What an item plays comes from
  `wikidata_performers`, which looks up the names `performer_names` lists
  (`composer-ingest performer-names`); a record with no performance credits is
  never held back by an item only that source brought in. The credits come from
  the concert and recording tables, so `credits.py` (`derive_credits`) derives
  those first, in `dedupe-persons` and `rebuild-silver`. Credits count against
  a link too: when most of the record's concerts lie outside the item's
  lifetime, or it plays an instrument and an item that shares nothing but the
  name only sings, a link the model would make goes to review;
- `namesakes` splits a performer from a composer of the same name. Without a QID
  a person is keyed on their name, so the cellist Joseph Schuster (1903–1969)
  and the composer Joseph Schuster (1748–1812) start as one record. When most of
  its concerts lie outside the lifetime its own dates give, or it has only
  recordings and died before 1900, its performance credits move to a person of
  their own (dedup key `<name>|performer`), who is then linked by what they
  performed, and never to the person they were split from. A minority of
  impossible concerts is read as misdated and stays. Both derivations end with
  this pass, because each starts over from the printed names;
- `corpus` blocks every record under the surname of each reading. A
  surname-first reading (only for a two-word primary label, never an alias) is
  blocked on its surname plus its given name, and pairs only with a reading
  that keeps the surname where it was written and has the same first given
  name: two surname-first readings agreeing means a shared first name, and on
  the surname alone "Thomas Mann" would be crossed with everyone surnamed
  Thomas. It also decides which years a record carries: the year most of its
  sources give, except that a low-trust source (`LOW_TRUST_SOURCES`: `harant`,
  one compiler's list with no identifiers or citations) is read only when no
  other source dates the record, and even then backs nothing, so it never
  outvotes, contradicts or corroborates another source;
- `compare` reduces a pair blocked on surname to comparison levels (given
  names, birth year, death year). The scorer tries every pairing of readings
  (and aliases) that agree on a surname and keeps the strongest;
- `fellegi_sunter` turns those levels into a match probability, with a
  term-frequency adjustment so a shared rare surname counts for more than a
  common one. The fitted parameters are in `persons/model.json`;
  [`persons/MODEL.md`](src/composer_warehouse/persons/MODEL.md) records how they
  were fitted and how well they score;
- `constraints` turns distinct Wikidata QIDs or MusicBrainz ids into
  cannot-links, unless dates from several sources corroborate the pair;
- `catalogues` links two clusters that hold the same number in a
  composer-scoped catalogue (`works/schemes.py`: KV, BWV, D, Hob and the rest,
  not `WoO`, `Anh`, opus numbers, external ids or `wd:` items), the evidence a
  bare surname has no other way to give (#362). Conservatively: the clusters
  must share a surname with no conflicting given name or year apart across
  them, a cluster whose partners are rivals (Wolfgang Amadeus and Leopold) links
  to neither unless one shares more than twice the numbers, and the links are
  clustered with those incompatibilities as cannot-links. They are recorded as
  `auto_linked` with method `shared_catalogue:<count>`. An entity holds a
  number through the works it owns *and* the mentions crediting it: once a link
  lets `merge_works` fold "Mozart"'s works into Wolfgang Amadeus's, only the
  mentions still name "Mozart", and without them a `--reset` lost every
  catalogue link the merge had consumed. A title at most three composers have is
  read the same way afterwards (method `shared_title:<count>`), which links the
  "Chopin", "Ravel" and "Hildegard" whose works have no catalogue number.

A bare surname is a comparison level of its own (`one_surname_only`, or
`both_surname_only` when neither side has given names), fitted like the others
rather than scored at the prior (#202). Such a pair is **never** auto-linked,
since every namesake in the block scores alike against it; it goes to review
from its own cut-point. The same goes for any record without an authority id
whose links would reach two distinct, uncorroborated QIDs or MusicBrainz ids
(an undated "Johann Strauss" against Johann Strauss I, II and III): all its
machine links are held back for review rather than attaching it to whichever
namesake scored highest.

High-confidence pairs and human `accepted` reviews are recorded in
**`person_matches`**; ambiguous ones wait there for `person-review`. The links
are then derived from those pairs as *clusters*, not pair by pair:
`persons/cluster.py` merges the pairs strongest-first into disjoint groups,
picks one canonical per group, and points every member straight at it. The
canonical is the best-evidenced member: Wikidata-anchored first, then
MusicBrainz-anchored, then the most sources, then the fullest given names. Gold
shows its label, so a noisy spelling with an extra initial cannot win on length
alone (#379). So `Entity.canonical_entity_id` is always one hop to a canonical
— no chains, no cycles — and a `rejected` review becomes a cannot-link the group
honours even when the merge arrives transitively. Nothing is deleted and ids
stay stable, so the pass is re-runnable.

`composer-ingest person-train` refits the model from the warehouse, and
`person-eval` scores it against the committed evaluation set in
`tests/data/person_eval_pairs.jsonl.gz`. Both live in `persons/research/`, which
the dedupe pass never imports.

## Places

A place's identity is its Wikidata item. The `wikidata` composer records pin
every `born_in` / `died_in` / `citizen_of` claim to the place's QID, and the
`wikidata_places` source records the places themselves under the same QID:
their `place_type` (`settlement`, `region`, `country`, `historical_state`,
`building`), the places containing them (`located_in`, `in_country`), and
`coordinates`, `geonames_id` and `iso_3166_code`. Every claim about a place
lands on its one pinned entity, and two places sharing a name stay two.

A source without QIDs (classicalmusiconline's countries) still creates a bare
place by label. `places.link_places`, run automatically before a promote (when silver
changed) and in `rebuild-silver`, points a bare place at the one pinned place with the same
name through `canonical_entity_id`, the link gold follows for duplicate persons
too. A name two pinned places share ("Georgia") is left unlinked.

## Ensembles

Every concert and recording source mints one ensemble per printed name, so one
orchestra sits in silver under each spelling ("Vienna Philharmonic", "The
Vienna Philharmonic", "Wiener Philharmoniker"). The `wikidata_ensembles` source
supplies **anchors**: ensembles keyed on their QID alone (`wikidata:Q…`, see
`entity_key` in `composer-models`), each with a type (`ensemble_type`), a home
city (`based_in`, pinned to the city's QID like every Wikidata place, so it is
the same place entity composers are born in) and every label and
alias Wikidata holds in the sources' languages.

`anchor_ensembles` (`ensembles/`, `composer-ingest anchor-ensembles`, also run
before every derive in promote and rebuild) points each name-keyed ensemble at
the anchor it names through `canonical_entity_id`, the same non-destructive
link the person dedupe writes:

- The match key is `dedup_key` minus a leading article, with a few ensemble
  words mapped to one spelling (`Philharmoniker`/`Philharmonic Orchestra` →
  `philharmonic`, `Orchester`/`Orchestre`/`Orkest` → `orchestra`). Nothing
  fuzzy: a name is one of the anchor's names or it is left alone, which keeps
  "Wiener Philharmoniker Streichquartett" and "Junge Philharmonie Wien" apart.
- A name two anchors carry is linked only when exactly one anchor's home city
  is spelled out in it; otherwise it is counted as ambiguous.
- "Members of X" / "Mitglieder der X" stay their own ensemble.
- No human decides ensemble links, so the pass clears the column for the kind
  first: re-runs are idempotent and a link goes when its evidence does.
- It reports, without moving anything, how many person entities carry an
  anchor's name and how many name-keyed ensembles carry a Wikidata person's.

The derive passes fall back to the anchors' names (`alias_index`) for a credit
no source minted an entity for. Gold collapses each anchor's spellings into
one ensemble.

## Concerts and recordings

**Concerts are derived in silver** from the mentions' raw performance context
(`composer-ingest derive-concerts`, also run automatically before a
promote when silver changed): mentions are grouped into concerts per source, dates normalized to ISO, with
season and event type. What keys a concert is told by the payload's format, not
the source's name: the archive's own concert id (berlinphil, carnegiehall, felixmeritis, rco,
stockholm, wienerphil),
program + date (nyphil), or date + city (concertgebouw_archive). A new source
that writes one of these needs no change in `concerts/payloads.py`. The Concertgebouw
archive loaded under its old name, `concertgebouw`, is skipped (`renamed.py`), as it is by
`rebuild-silver` when the bucket holds the archive under its new name too. Conductors, soloists (with their instrument/voice) _and the
orchestra_ are resolved to entities by normalized name — against the person
**and** ensemble entities whatever the credit's role, because a credit's slot
says how the source filed the name, not what the name is (choirs turn up among
the soloists). Each concert keeps its programme.

**Recordings** are the release counterpart (`recordings/`): mentions whose raw
payload is marked `_kind: "recording"` are grouped per source, the page-scoped
groups are folded into one row per release, artists are resolved to person and
ensemble entities, and each recording is linked to its works. Pages fold when
they share a title and a performer; two catalogue numbers are two releases, and
a page without one joins a release only when it is linked to exactly one, so
no page url's sort order decides which release a page belongs to. Both passes
rebuild their tables from scratch, so they can be re-run after new loads, and
both end by refreshing `composer_programmes`: how many concerts and recordings
each composer's works are on, which `/v1/composers` lists, counts and sorts by.

Concert and recording ids are **stable**: each is a uuid5 of the kind, the
source's name and the source's own key (`event_uuid` in `composer-models`), not
a row number, so a new concert doesn't move the others and
`/v1/concerts/{id}` links survive every derive and promote. A merged recording
takes the key of its fullest member, so its id moves only if a fuller page for
the same release turns up later.

## Genres and movements

Genres and movements are vocabulary terms, and Wikidata names nearly all of
them, so an entity of either kind with a QID is keyed on `wikidata:QID` rather
than its label (`entity_key` in `composer-models`): a renamed label stays one
entity. The `wikidata` source tags composers by QID, and `wikidata_genres`
supplies each genre's label, English aliases and `subclass_of` claims to its
P279 parents — the hierarchy that lets "dance music" find a composer tagged
only with "waltz".

Some genre entities still carry a label key: a genre a non-Wikidata source
names, and every one an older `wikidata` run minted before the query asked for
the QID (a rebuild replays those runs too). `link_label_genres` (`genres.py`,
`composer-ingest link-genres`) points each at the QID-keyed entity of the same
kind whose label or alias it carries, through `canonical_entity_id`, so gold
collapses them onto one. It starts from scratch each run, so the result
doesn't depend on ingest order; a label two QIDs share links nothing.

`composer-ingest genres` reports how far the hierarchy reaches (`genre_report`):
QID-keyed vs label-only entities, how many have a parent, the top-level QIDs
(`composer_models.genres`) missing from silver, and the **orphans** — entities
with no `subclass_of` path to a top-level genre — ranked by how many persons
they tag. Musical forms (a `genre_type` claim of `musical form`: "symphony",
"concerto", "song") have no such path either, because Wikidata files them
under "composed musical work" rather than a genre; they are a separate axis,
not a gap, so the report counts and ranks them apart from the orphans. It also
gives the **reach**: the share of distinct person tags on an entity with a
path to a top level.

## Derived state

`refresh_derived` (`derived.py`) runs every pass that recomputes silver state
from silver itself: splitting persons' names, place linking, genre linking, ensemble anchors, folding the
works a composer's duplicate entities split (`merge_works`), work links, then
concerts, then recordings. It is what
`rebuild-silver`, `composer-ingest promote` and the admin API's Promote call,
so a pass added there reaches all three.

A pass never commits. It writes to the session it is given and leaves the
transaction to its caller, so it can be run and rolled back. The callers that
commit are `refresh_derived` (after each pass, so silver is locked for one pass
at a time), the rebuild (after each step on its staging database) and the
`composer-ingest` commands (once, at the end). Ingest is the exception: it
commits in batches, so a source that fails part-way keeps what it loaded.

The passes take minutes, and most promotes follow a rebuild that has just run
them. So a refresh records a fingerprint of what it read in `derived_state`
(`freshness.py`), and a promote skips the passes while it still matches
(`refresh_stale_derived`). A load, a new person or work match, a review decision
or a change to the code of `composer-warehouse`, `composer-models` or
`composer-schema` makes it differ, and the passes run. So does a load still
running. A row edited by hand in SQL is only noticed in the columns
`freshness.py` lists; run `DELETE FROM derived_state` after such an edit.

## Rebuilding silver

Interpretation (entity resolution, work matching) is applied when a record is
first loaded — improving the heuristics doesn't fix rows already in the
database. `rebuild-silver` closes that gap by replaying the bucket into a fresh
database with the current code, then re-running dedupe and the derived passes (place and genre linking, work folding and links, concerts, recordings):

```sh
uv run composer-ingest rebuild-silver   # bucket → composers.db (atomic swap)
```

What gets replayed is **every source the bucket has data for, and every one of
its loadable document snapshots** — the same union `load` reads, not just
the newest run. The source list comes from the bucket rather than the scraper
registry, so a source whose adapter has since been removed is still replayed.
That includes any LLM-extracted snapshots the retired crawl → extract pipeline
wrote: delete their directories from the bucket to keep them out. Raw
crawled-page snapshots are never loaded.

A bucket with nothing to replay — a path that doesn't exist (the default
`./raw-data` is relative to where you run it), or one whose sources hold only
raw pages — is refused before anything is touched: the rebuild raises
`NothingToReplayError` (a `ValueError`), `composer-ingest rebuild-silver`
exits 1 and `POST /admin/v1/rebuild-silver` answers 400. The database and its
manifest stay exactly as they were, rather than an empty database being
swapped in and reported `completed` (#192).

Human review decisions survive the rebuild: accepted/rejected person pairs
carry over directly (entity ids are deterministic), and manual work matches
are re-resolved by the work's composer + title (created again if matching no
longer produces the work). The run log (`ingest_runs`) starts fresh, and
**work ids may change** across rebuilds — entity, concert and recording ids are
stable.

The swap is atomic on both backends (see [`composer-build`](../composer-build/README.md)). On SQLite it
is a file replace (the staging file is built without waiting for the disk, then
synced once before the swap), and status lands in `composers.db.manifest.json` beside the
database. On Postgres the rebuild builds into a staging schema and promotes it
with `ALTER SCHEMA … RENAME` inside one transaction, and status lands in a
`composer_meta.build_manifest` table, which sits outside everything the swap
touches. Readers follow the swap without a restart.

The manifest also records how long each phase took (`phases`, in seconds, in
the order they ran): each source's load (`load.<source>`), the carried-over
`person_decisions` and `work_decisions`, `dedupe_persons`, every
`refresh_derived` pass (`derived.<pass>`, with `derived.record` for noting what they read) and the `swap`. A failed build keeps
the phases it got through, the last being the one it died in. The manifest
only holds the latest build. `composer-ingest history` keeps them all (see the
[cli](../../apps/cli/README.md#pipeline-history)). Budget roughly twice
silver's size on disk: the demoted schema is dropped just after the rename, not
before it.

## Quality report

`quality.py` measures known defects in silver as it stands, each a fixed
check: people with no plausible lifespan once every source's dates are pooled
(`dates.*`: namesakes merged into one entity, sources that disagree), person
labels still carrying markup, too short or a placeholder, labels over 200
characters (`labels.*`), a claim stored twice by the same source
(`claims.duplicate`), the share of work mentions still `needs_review`, overall
and per source (`mentions.*`), and what the ingest checks refused, per reason
(`rejected.*`). `regressions` compares a measurement with an earlier one and
names the checks that got worse: a count by any amount, a share by more than
one percentage point. `rejected.*` is reported but never gated, since it grows
whenever the ingest checks do their job. `composer-ingest quality` runs it
against the last passing run (see the [cli](../../apps/cli/README.md#quality-report));
on the full silver it takes about 30 seconds.

## Tests

```sh
uv run --directory packages/composer-warehouse pytest --rootdir . --cov=composer_warehouse
```

Sources are in-memory fakes and silver is in-memory SQLite. The tests marked
Postgres below are skipped unless `COMPOSER_TEST_POSTGRES_URL` is set (see
`CLAUDE.md`). Shared fixtures (`session`, `ingest_source`, the document
factories) come from `composer_warehouse.testing`.

**Ingest**

| File | Covers |
| --- | --- |
| `test_ingest.py` | Entities, records and claims from a fake source, the surname-first person labelled in natural order with its name split under the printed label's key; a second source attaching to the same entity; claim objects as deduplicated entities; QID-pinned claims; a claim's qualifiers stored with it, and one edge with two sets of qualifiers stored as two claims, neither twice on re-ingest; a venue keyed on its QID; `mentioned_in` URLs; 1000-record batch commits; a failing source marking the run failed; ensemble-named credits landing as ensembles. |
| `test_ingest_confirm.py` | `last_run_id` advancing only on completion: a run failing partway leaves re-sighted rows on the last completed run and flags the rows it created, a later completed run confirms them, a row no completed run sees again stays flagged, confirmation stays within its source, and the same on Postgres. |
| `test_ingest_reingest.py` | Re-sighted entity records: idempotency, content changes, label updates, the `last_*` timestamps (new popularity counts being no edit), a record repeated within one batch, and a new record's stored and refused claims pointing at it. |
| `test_ingest_retract.py` | Retraction: a restated value and a re-keyed object replacing the old claims, a retraction counting as an edit and being reversible, other sources and unseen records left alone, a claim that another record of the entity still makes moving to it, a run that saw only some of an entity's records keeping the claim, a corrected date moving between `claims` and `rejected_claims`, several versions in one run; and as a Hypothesis property, a second load leaving the claims loading it alone would. |
| `test_ingest_validate.py` | The life-date checks: reading a year from each shape sources write (a partial date, three digits, a negative year, "c."), a death before birth (BC without a sign, swapped years), a lifespan over 122 years, a future or unreadable date, only the alternative that fits nothing refused, a lone date passing; and ingest storing a refused claim in `rejected_claims` instead of `claims`, once across re-sightings. |
| `test_ingest_shared_caches.py` | Cross-source caches shared by runs in a row (#136): after each run they hold what a fresh load would (a work's mention-built features re-read from its stored title and identifiers, a renamed composer's works re-read for the new label), the next source matches a work an earlier one created, and a failed run leaves them to be reloaded. |
| `test_ingest_premieres.py` | A mention's world premiere carried onto its work: a new work, a later source backfilling a NULL, an earlier date winning across sources and within one run, a later one not, a full date refining a year, a corrected mention, the winning source recorded, and house premieres ignored. |
| `test_ingest_language.py` | The language a source states stored with entity records and work mentions, and filled in on a re-sighting of a record stored without one, without re-matching the mention. |
| `test_ingest_mentions.py` | Work mentions: creating a work and alias, matching an existing work, the same title under two composers, re-ingesting with a corrected title or composer, a mention repeated within one batch, and mentions kept when a source fails. |
| `test_ingest_noisy_names.py` | Person labels cleaned at ingest: markdown tag links, bracketed respellings (square or round), wholly bracketed names and arranger/"nach" notes and publisher credit lines handled (but not "(Arrigo Boito)" or a bracket that is no respelling); an older nyphil snapshot's bracketed name folding into the newer plain one; a placeholder behind markup still recognised; a Wikidata blank-node URL minting no person; a markdown record folding into the plain name another source gives, with bronze verbatim; a mention's and a claim's arranger note dropped; a label still carrying markup logged, not dropped. |
| `test_ingest_placeholders.py` | Placeholder names (Anonymous, Traditional, Various, N.N., Audience) never becoming persons: recognised in any spelling but exact on the whole key (Anonymous 4, Anonymous IV stay people); a mention keeping its verbatim attribution with no composer, also when re-sighted; a claim pointing at one dropped; a source record for one kept without an entity. |

**Works**

| File | Covers |
| --- | --- |
| `test_work_extract.py` | Extracting catalogue numbers (BWV, K., Op., with a number within the opus after "No." or a slash), key, type and number from titles, including German titles and their keys (`Es-Dur`, `fis-Moll`, `B` as B flat and `H` as B natural); titles in languages the parser doesn't read giving no key or number rather than a wrong one (`piano 4 hands` is not No. 4); numbers read for the composer (a bare `K` only for Mozart or Scarlatti), structured catalogue fields and pairs a source already normalised (`stated`), and the part/arrangement/version cues that make a parent's number the parent's, a range as one identifier, a set dropped when the title also gives its own number, a shared letter stored per composer (`H:Holst`) but shown bare (`H 125`, #456), several numbers in one title read as one set (two editions' numbers not), "(From the New World)" a nickname rather than a parent, a key after a comma, and the number of an opera a title names after a colon ("Norma: Aria"). |
| `test_work_heuristics.py` | The title details of #184: a sequence (Roman numeral, ordinal word, numeric ordinal, a book number, a number after the first word; a lone "I" a word, a "No." not a sequence, a count not one), voices, a year only at the end (not `BWV 1041`), a count of pieces, a key's note without a mode, instruments (keyboards as one, ranges apart), and the words two wordings share; each differing detail making a new work, a stated year and a left-out instrument no conflict, a bare key on another note never auto-matching, a title that says less, or lacks the other's catalogue number, capped at review; the same-title rule taking the one work of those words, reading past labels ("Opera", "Song", "for piano", "pf") without a number, leaving two numbered titles, a title of only its kind, a part, a number or key on one side only, a shared generic title and a conflict; the only symphony of a number matching with or without its key, a number within an opus not; one opus on two pieces (other forms, letters, an overture of another name, one piece of a set, or another key) kept apart, in two wordings (translations too) matched, and the work of the same name preferred; a suite kept apart from the work it is drawn from, but not from a work that is a suite itself or shares its catalogue number, and a title in the form "[Work]: Piece" kept apart from the work; a numbered overture one work whatever its letter; a second opus in brackets; the same-title rule reading a form in any language, past "for orchestra" and past a piece's place in its opus; two dated versions apart; one title as two archives write it having the same words (`CONCERTO, PIANO`, `Pianoconcert`, `WILLIAM TELL` / `Guillaume Tell`, a "(CONCERT VERSION)" note) and titles of two works not; the numbered one of two works of one name; an opus with its point astray; and a work keeping the opus it gains, letter included, also across a reload. |
| `test_work_catalogue_sources.py` | A catalogue source's records kept apart: two records that would go to review or auto-match by title becoming two works, a concert source still going to review, another source still matching the held work, the mention taking the free candidate instead, a shared catalogue number still matching, and a re-sighted record keeping its own work. |
| `test_work_memory.py` | The searches a run remembers: property-based (Hypothesis), the same answer as a fresh search whatever works are added or gain a number between two mentions; a repeated title scoring only what changed, or everything once its own match did; composers searched apart; and, through an ingest, a repeated title sent to review by a work created in between, and matched by a number its work gained. |
| `test_work_matching.py` | Scoring candidates and deciding auto-match, review or create; K and KV as one Köchel number, catalogue and Wikidata conflicts, old and new Köchel kept apart, derived works never matching their parent, a numbered movement matching neither the whole nor another movement but matching itself in another wording, arrangements by two named people kept apart, a range or list conflicting with a piece inside it (#358), a number of an opera kept apart from the opera and its other numbers, overtures and dances of other names kept apart, two operas that share a name sent to review, a number no work has making a new work rather than a review (unless the near work has a number in another scheme), an oratorio label read past, an external id not counting as a catalogue number (but making a work beside one with neither), a title the composer has only a piece of ("PORGY AND BESS" beside "Summertime") making a work, a musical kept apart from its title song, a title matching by its translation in parentheses, but not by a poet, a scoring or a version there, and the pruned candidate search giving exactly what scoring every candidate gives, with a fraction of the title comparisons (#366). |
| `test_work_matching_properties.py` | Property-based (Hypothesis) over generated titles: the title ratio and the score the same whichever side is the mention, so ingest order can't decide a match (difflib's own ratio is not symmetric); the compiled ratio equal to difflib's; scores in [0, 1]; every work auto-matching itself; the pruned search equal to a full scan, first of equal best scores winning; and `resolve` following the best score, unless `same_title` names the one work of the same words or the title brings a number no work has. |
| `test_work_identity.py` | Identity end to end (#351): the four Mozart No. 40 titles resolving to one work plus a version linked to it, a Brandenburg movement and arrangement linked to BWV 1048 without merging, a numbered movement ("…: 4. Gigue") linked to its partita, or by opus alone to its symphony but not to an overture, an ambiguous parent left unlinked, IMSLP's structured catalogue field and a shared Wikidata item as strong keys (a `wikidata_instrumentation` mention matching on its item too, any source's payload read by its keys, and another source's `item` text not taken for a QID), stored identifiers matching in the next run, Wikidata ids normalised, Wikidata codes read by their catalogue item (Terry's `238/3`, a `wd:<QID>` fallback two items match on, #361), P361 links, `link_works` rebuilding rather than accumulating, and catalogue ranges (#358): pieces linked `part_of` their range rather than merged into it, IMSLP's structured range kept apart from its first piece, a number inside nested sets linked to the smallest, one inside overlapping sets left unlinked, only known catalogue schemes with bounded ranges expanded (#378), and a title listing several concertos not joining them. |
| `test_work_entities.py` | Work entities linked to their work: through a mention under the same id, through a Wikidata mention per composer (`Q1:Q7294`) to every work it resolved, not through an anthology item or another source's id, nothing for an unmatched mention, the link following a re-matched mention and rebuilt rather than kept, one entity two sources share linked once per source, and a folded work's links removed by `merge_works` and restored on the merged work by `refresh_derived`. |
| `test_work_merge.py` | Works across a composer's duplicate entities (#362): KV 550 by "Mozart" and "Wolfgang Amadeus Mozart" folded into one work once the persons are linked (the version still linked to it), composerless works folded into the owner of their catalogue but not into an arranger's or a per-composer scheme's, a shared letter (Chopin's and Dvořák's `B`, Helm's and Holst's `H`) owned per composer (#456), nothing folded without a person link, mentions, identifiers and the earlier premiere moved, idempotent re-runs, a work folded in a later round taking the works it absorbed along, two wordings of one title folded unless either side has two works of it, the target taking the folded work's opus, ingest matching a duplicate's mention against its canonical, and `refresh_derived` folding before it links. |

**People**

| File | Covers |
| --- | --- |
| `test_person_names.py` | Names split at ingest (comma, last word, unsplit), then refined by `refresh_person_names`: a record or work mention printed surname-first (pooled across a QID twin), a source's name fields (and one that is not how the label ends ignored), the label's comma outranking every other source, Wikidata's family names outranking another record's comma (Tan Dun, pooled across a QID twin) and splitting double surnames in the label's spelling while a differently transliterated one is passed over, a record that marks more of the surname than Wikidata states keeping its split, Wikidata's family names making no bare name a known surname, a Wikidata split leaving the person model's input as it was, `stated_names` reading a wikidata record's names, a single name taken as a known surname, splitting and turning round persons minted before the columns existed and settling on a second run, `refresh_derived` running the pass, a renamed record cleaned and split like a new one, and the person model reading the printed name. |
| `test_person_extract.py` | Parsing name labels: comma and plain forms, initials, particles, a trailing "Jr." or "Sr.". |
| `test_person_readings.py` | Alternate readings (#201): surname-first and run-together surnames, none for a comma form or a generational suffix; a surname of three words meeting its plain form (`Michna z Otradovic, Adam`) and counted as rare or common like any other; blocking and scoring a reversed pair (`Ye Xiaogang` / `Xiaogang Ye`) and a run-together one (`Adrian Le Roy` / `Adrian Leroy`) that were gated out before; no pairing on a shared first name, on an initial, through an alias read backwards, or for a name of three words; every pair blocked before still blocked; the Strauss family gaining no auto-link; the dedupe pass proposing a reversed pair. |
| `test_person_compare.py` | Reducing a pair to comparison levels; the regression suite for #173 (initials vs spelled-out names), one vs both sides surname-only (#202), and transliterations of a given name read as one spelling. |
| `test_fellegi_sunter.py` | The linkage engine: weights as log2 Bayes factors, term frequency, the prior estimate, supervised fitting, JSON round-trip. |
| `test_person_low_trust.py` | A low-trust source (`harant`) in the person model: its year dropped beside another source's, read alone but backing nothing, not counted as a source when choosing a canonical record, and never making dates corroborated. |
| `test_person_matching.py` | Scoring and classifying a pair with the shipped model: dates, generations, rare surnames, aliases, cut-points, and a bare surname scoring as evidence but never auto-linking (#202). |
| `test_person_authority.py` | Anchoring on Wikidata (#205): index keys ignoring word order and particles but not initials, no lookup on a bare surname, an item found by alias and by a reversed reading, a name two items hold finding both; a spelling anchored to its one item, an anchor the model scores as distinct left unlinked, a name held by two items (John Williams) staying unlinked when its date is only near one of them, dates from another lifetime ruling an item out (Alexander Varlamov 1801 vs 1904) a record every item is ruled out of naming none, an item chosen because it shares both years (Bach beside an undated namesake), a link to the item not chosen queued, an undated item merely left over (Thomas Butler) not costing a record the one that shares its years, and one shared year, a year one off, low-trust dates or two items with the same years choosing nothing, and the authority / pairwise / unresolved report. |
| `test_person_performing.py` | What a record performed as evidence: a conductor alive at every concert linked below the auto threshold, one concert outside the item's life, a composer namesake or a half-soloist not, a player of the same instrument family linked and one of another instrument, or of a one-off one, not, the only conductor or trumpeter of several namesakes chosen and two conductors left a guess, a birth year a few years off not outweighing the concerts, a conductor spelled another way chosen over the composer spelled the same, the only composer of a name linked (not when the item is no composer, the model doubts it, the years differ or the names are not equal), an empty item no namesake of a composer, a birth year picking one of two composers, a drummer's name not holding back a record that only composes, a link on a rare name alone held back when the item only sings or wasn't alive, how recordings, reissues, missing birth years, unknown instruments and the recording era weigh, the credits read from the concert and recording tables, what the items do read from both Wikidata person sources, and the names `performer_names` lists. |
| `test_person_namesakes.py` | A performer split from a composer of the same name: concerts from another lifetime moved to a namesake and recordings along with them, the same result when derived again, a misdated concert left, each linked to their own item and never to each other, and when credits count as a namesake's (concerts before ten or after death, credits without an instrument, recordings, disputed dates). |
| `test_person_constraints.py` | Cannot-links from distinct QIDs and MusicBrainz ids, and when corroboration discharges them. |
| `test_person_cluster.py` | Turning scored pairs into clusters: chains, cannot-links (also transitive), edge-order independence. |
| `test_dedupe_persons.py` | The `dedupe-persons` pass over a warehouse: auto-link vs review, `--reset`, clusters and canonicals (an authority-anchored member over a fuller name, then more sources over a fuller name, #379), reviewer decisions, QID twins, and a namesake family (Johann Strauss I/II/III) never collapsed onto one member by a bare or undated record (#202); two spellings of a given name scored as one, without costing a record the item spelled its way; the same years and nearly the same name linked, and a "Jr." not linked to his father. |
| `test_person_catalogues.py` | Catalogue evidence (#362): a surname-only entity linked to the composer whose Köchel numbers it shares; conflicting given names, different surnames, rivals, years a generation apart and per-composer schemes (`WoO`) never linked; a dominant partner beating a weak rival; a review-queued pair upgraded; the link surviving the `merge_works` fold it causes and a `--reset` after it; cluster compatibility (two spellings compatible, two Wikidata items not); cannot-links honoured; a title few composers have as evidence, and one many have or between two given names as none. |
| `test_person_training.py` | Fitting the model: automatic labels, comparison vectors, non-match sampling, the prior (and that bare surnames leave it alone, #202), and `train()` end to end (including an empty warehouse). |
| `test_person_evaluation.py` | The labelling rules, the deterministic split, downsampling weights, metrics, the precision and recall floors the shipped model keeps on the committed dataset, and that production never loads the research code. |
| `test_person_properties.py` | Property-based (Hypothesis) over generated names, profiles and edges: name comparisons, year levels, scores and link decisions the same whichever side comes first; agreeing birth years never lowering a score; match weights mapping monotonically into [0, 1] and back; and clustering independent of edge order, honouring every cannot-link, refusing exactly the edges it leaves split, and equal to connected components without constraints; candidate pairs never a record with itself or a pair twice, the same whatever the record order, and exactly the pairs that share a block; and the evaluation split putting each pair on one side whatever the dataset order or which name comes first. |

**Ensembles**

| File | Covers |
| --- | --- |
| `test_anchor_ensembles.py` | The four Vienna Philharmonic spellings folded onto the QID-keyed anchor; the quartet, chamber orchestra and "Members of" kept apart; a shared name split by home city or left ambiguous; idempotent re-runs and stale links cleared; the person/ensemble boundary counts; unanchored ensembles on a programme; the home city landing on the pinned place composers point at; match keys. |

**Concerts, recordings and rebuild**

| File | Covers |
| --- | --- |
| `test_link_places.py` | Linking a bare place to the pinned place of the same name, leaving ambiguous and unmatched names alone, and a re-run dropping a link that became ambiguous. |
| `test_derive_concerts.py` | Grouping mentions into concerts per source, resolving conductors, soloists and the orchestra, choirs credited as soloists, a credit resolved through an ensemble anchor's alias, a credit printed with a respelling in brackets resolved to the cleaned name, re-running, each composer's concert count, ids derived from source + key that a new concert sorting first doesn't move, a new source in a known format, a venue tidied and a blank one left out, a work's title kept apart from the concert's, an archive also loaded under its old name counted once, and a performance with no concert key deriving none. |
| `test_derive_recordings.py` | Grouping release payloads into recordings, merging one album across pages, keeping different performers or catalogue numbers apart, a page linked to two releases joining neither, IMSLP and scraper payloads, each composer's recording count, and ids derived from source + key. |
| `test_recording_cluster_properties.py` | Property-based (Hypothesis) over generated pages: every row in exactly one cluster, never two catalogue numbers in one release, clusters unchanged when page keys are respelled (and so re-sorted), a page with another title changing nothing, and plain connected components of the performer links wherever no block has two catalogue numbers. |
| `test_freshness.py` | Promote's refresh skipped while silver is unchanged, and run after a load (one of the same records too), a person match or link, a review decision, a changed work match, a code change, during a running load, and after a refresh that failed part-way. |
| `test_transactions.py` | No pass over silver commits: each one, and all of them in a row, undone by a rollback; a caller's pending changes surviving the passes that expire the session; and a failing `refresh_derived` keeping the passes that finished. |
| `test_rebuild.py` | `rebuild-silver`: replaying every bucket source and run (each load, the dedupe, the derive passes and the swap timed in the manifest), preserving human decisions (one on a performer split from a namesake too), skipping raw-page snapshots and the copy a renamed source left under its old name, failure keeping the old database, refusing a missing or pages-only bucket with the database and manifest untouched while one loadable source still rebuilds (#192), work links recreated on every rebuild, works split across a composer's duplicate entities folded after the dedupe (#362), the same genre entities and links as a live ingest when old label-only runs are replayed, and the cross-source caches loaded once per rebuild, not once per source (#136). Two cases also run on Postgres, one checking the rebuilt concert keeps its derived id. |
| `test_pipeline_properties.py` | Property-based (Hypothesis) over generated sources (persons, plain, concert and recording mentions from a small shared vocabulary), comparing every silver table by content rather than by id: re-ingesting the same documents changing nothing, before and after the dedupe and derivation passes; the same silver for any source order, apart from what is first-come by design (entity labels, a work's canonical title, each mention's match status, a waiting mention's title and catalogue number counted with the work it waits on); and two `rebuild-silver` runs from one bucket building identical silver. A guard fails when a new table isn't in the comparison. |
| `test_genres.py` | Genres and movements keyed on their QID across label changes, the record and claim paths meeting on one entity, label keys without a QID, linking label-only genres by label or alias (and not when ambiguous), relinking from scratch, the same genre set for any ingest order, and the orphan report's counts and ranking, musical forms counted apart from the orphans, and the share of person tags reached. |
| `test_quality.py` | The quality report: each check's count on a small silver (dates conflicting only once two sources are pooled, label markup, too short and too long, refused claims by reason, the mention share per source), an empty silver measuring zero, and `regressions` naming only gated checks that got worse beyond their tolerance and passing checks the baseline lacks. |

`ingestion/runner.py`'s `create_run` has no test here; the admin API, its only
caller, tests it through its load endpoint.
