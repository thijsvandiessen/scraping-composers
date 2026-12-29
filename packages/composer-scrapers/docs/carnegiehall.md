# carnegiehall

[Carnegie Hall](https://data.carnegiehall.org/) publishes its performance history as linked open data: every event
its archive knows of since 1891, with the works, performers and venue. The orchestra archives here each hold one
orchestra's programmes. This one holds whoever played the building's halls, two of them recital halls, so it is
the source for solo recitals and chamber music. In the December 2026 release Chopin is its most performed composer
by works played.

## Terms and trust

The dataset is dedicated to the public domain ([CC0 1.0](https://github.com/CarnegieHall/linked-data#data-dedication)),
and the archive points people who want all of it to the
[release files](https://data.carnegiehall.org/datalab/announcing-our-bulk-data-release/) this source downloads.
Birthplaces come from GeoNames (CC BY 3.0); this source does not read them.

It is New York again, and so adds to that city's share of the concerts. What it changes is whose programmes are
counted: visiting soloists, quartets and orchestras instead of one resident orchestra.

## Fetch

Six gzipped JSON-LD files from the `latest-data` release of
[CarnegieHall/linked-data](https://github.com/CarnegieHall/linked-data/releases), about 35 MB. A run takes about half
a minute and 1.5 GB of memory. The archive replaces the files every two weeks, so nothing is mirrored. An empty or
missing file fails the run. `--max-pages` does nothing: the files refer to each other.

## Which events

The December 2026 release holds 64,967 events. 35,423 are kept, with 266,681 works. Left out are:

- **13,301 that are not a classical concert.** The archive tags an event with a genre only when it is something else
  (`pop music`, `jazz`, `theatre`); `opera` and `dance` stay. An event whose types are all of the kind `meeting`,
  `lecture`, `screening` or `rehearsal` goes too.
- **10,034 without a work by a named composer.** An item is skipped when it is not music ("Address"), when its
  composer is `Anonymous`, `Unknown …`, `Various Composers` or has a name the archive does not know in full
  (`[first name unknown] Engel`), or when its title is one the programme did not give (`Nocturne (unspecified)`).
- **6,209 by an orchestra whose own archive is a source here** (`ARCHIVED_ELSEWHERE`), which would count twice: the
  New York Philharmonic until the summer of 2017, where the `nyphil` dataset ends, the two orchestras that merged into
  it, the Vienna Philharmonic and the Concertgebouw Orchestra. Of the New York Philharmonic's 5,056 events, 5,037 fall
  on a date its own archive has it at Carnegie Hall. For the New York Symphony that is 730 of 878, so about 150 of its
  concerts are in neither source.

About 7,500 works that events point to have no record in the release, and are missing here.

## Works

A mention's title is the archive's, which names an excerpt after its work (`Tannhäuser: Overture`). A quarter of the
mentions carry the work's Wikidata item and half its MusicBrainz id, which the warehouse matches on before any title.
An id that two works share is not used: the archive gave K. 378 and K. 454 one Wikidata item, and several of Chopin's
and Shostakovich's preludes in the same key one MusicBrainz id.

A performance marked `world premiere` fills `raw["premiere"]`, unless the work is an arrangement. `New York premiere`
and the like stay in `raw["comment"]`.

## People

Composers get a record each. A performer gets one with at least two concerts, or with a Wikidata or MusicBrainz id;
the others, two in three, stay a printed name on their concert. A record claims the professions `composer` and
`conductor`, what the person is credited with playing or singing, their dates and their MusicBrainz id. The warehouse
keys a person on their name, so when two people here share one, neither's dates or id is claimed. Groups are
`ensemble` records.

## Other concert archives looked at (December 2026)

| Archive | Verdict |
| --- | --- |
| [Stockholm Concert Database](https://snd.se/en/catalogue/dataset/2024-108/1/export/pdf), every tenth year 1848–1908 | open (CC BY 4.0), an Access file; a candidate |
| [Felix Meritis, Amsterdam](https://b2find.eudat.eu/dataset/388d6d8d-5b51-5aab-ab3b-8ce4d3b0bb5c), 1832–1888 | open (CC0), 701 programmes in SQL; a candidate |
| [Calendar of London Concerts](https://b2find.eudat.eu/dataset/7dde3aa4-bfdd-5a1e-aa07-0b72e42135cc), 1750–1800 | listed as closed access, non-commercial licence |
| [Musikverein, Vienna](https://musikverein.at/en/archiv/konzertarchiv-erklaert/) | states no licence; composers and works mostly missing after 1880 |
| [Boston Symphony Orchestra](https://www.bso.org/terms-of-use) | its terms forbid automated access |
| [Wigmore Hall, London](https://www.wigmore-hall.org.uk/) | no terms for the website found; ask before collecting |
