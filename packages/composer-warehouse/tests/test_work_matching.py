"""Tests for scoring work candidates and deciding match/review/create."""

import random
import uuid
from dataclasses import replace

import pytest
from composer_warehouse.works import match
from composer_warehouse.works.extract import WorkFeatures, extract_features
from composer_warehouse.works.match import (
    AUTO_THRESHOLD,
    REVIEW_THRESHOLD,
    Candidate,
    best_match,
    classify,
    resolve,
    same_title,
    score,
)
from cydifflib import SequenceMatcher


def _candidate(title: str) -> Candidate:
    return Candidate(uuid.uuid4(), extract_features(title))


def test_matching_catalogue_numbers_score_near_certain() -> None:
    a = extract_features("Goldberg Variations, BWV 988")
    b = extract_features("Aria with Diverse Variations, BWV 988")
    s, method = score(a, b)
    assert method == "catalogue"
    assert s >= AUTO_THRESHOLD


def test_conflicting_catalogue_numbers_score_near_zero() -> None:
    a = extract_features("Prelude in C major, BWV 846")
    b = extract_features("Prelude in C minor, BWV 847")
    s, method = score(a, b)
    assert method == "catalogue_conflict"
    assert s < REVIEW_THRESHOLD


def test_same_opus_different_number_is_a_different_work() -> None:
    a = extract_features("String Quartet, Op. 18 No. 1")
    b = extract_features("String Quartet, Op. 18 No. 2")
    s, _ = score(a, b)
    assert s < REVIEW_THRESHOLD


def test_exact_catalogue_auto_matches() -> None:
    cand = _candidate("Symphony No. 5 in C minor, Op. 67")
    feats = extract_features("Sinfonie Nr. 5 c-moll op. 67")
    result = resolve(feats, [cand])
    assert result.status == "auto_matched"
    assert result.work_id == cand.work_id


def test_no_candidates_creates_new_work() -> None:
    result = resolve(extract_features("Symphony No. 5 in C minor, Op. 67"), [])
    assert result.status == "created"
    assert result.work_id is None
    assert result.method == "new"


def test_similar_title_without_hard_identifier_needs_review() -> None:
    # Same composer, similar wording, but no opus/catalogue to confirm identity.
    cand = _candidate("Songs of a Wayfarer")
    feats = extract_features("Songs of a Traveller")
    result = resolve(feats, [cand])
    assert result.status == "needs_review"
    assert result.work_id is None
    assert result.candidate_work_id == cand.work_id
    assert REVIEW_THRESHOLD <= result.score < AUTO_THRESHOLD


@pytest.mark.parametrize(
    ("title", "near", "later"),
    [
        (
            "Vioolconcert in E gr.t., BWV 1042",
            "Violin Concerto No.2 in E-dur (ca. 1718-20?)",
            "CON., VIOLIN, E MAJOR, BWV 1042",
        ),
        ("SYMPHONIE ESPAGNOLE, OP. 21", "Symphonie Espagnole for Violin & Orchestra", "Symphonie, op. 21"),
    ],
)
def test_a_number_no_work_has_makes_a_work(title: str, near: str, later: str) -> None:
    """In review it would have no work, and every later mention of the number
    would land there too."""
    unnumbered, numbered = _candidate(near), extract_features(title)
    assert classify(score(numbered, unnumbered.features)[0]) == "needs_review"
    result = resolve(numbered, [unnumbered])
    assert (result.status, result.method, result.candidate_work_id) == ("created", "new", None)

    created = _candidate(title)
    assert resolve(extract_features(later), [unnumbered, created]).work_id == created.work_id


def test_a_number_in_another_scheme_goes_to_review() -> None:
    composer = "Schubert, Franz"  # whose catalogue D is
    near = Candidate(uuid.uuid4(), extract_features("Forelle, D. 550", composer=composer))
    result = resolve(extract_features("Die Forelle, op. 32", composer=composer), [near])
    assert (result.status, result.candidate_work_id) == ("needs_review", near.work_id)


def _with_item(title: str) -> Candidate:
    """A work with a Wikidata item and a MusicBrainz id, and no catalogue number."""
    ids = frozenset({("wikidata", "Q240240"), ("musicbrainz", "adcdc472-8b19-4e6f-aa4e-be8c6aea5f8a")})
    return Candidate(uuid.uuid4(), replace(extract_features(title), identifiers=ids))


@pytest.mark.parametrize(
    ("title", "composer"),
    [
        ("Symphony No.5, GMW 44", "Mahler, Gustav"),
        ("SYMPHONY NO. 5 IN C SHARP MINOR", "Mahler, Gustav"),
        ("Symphony No. 5, Op. 64", "Tchaikovsky, Pyotr"),
    ],
)
def test_an_external_id_is_no_number_of_its_own(title: str, composer: str) -> None:
    """Carnegie Hall gives Mahler's Fifth its Wikidata item and no number, which
    made it a work numbered otherwise than GMW 44."""
    work = _with_item("Symphony No. 5")
    result = resolve(extract_features(title, composer=composer), [work])
    assert (result.status, result.work_id) == ("auto_matched", work.work_id)


def test_a_title_reads_the_same_with_or_without_an_external_id() -> None:
    bare, known = _candidate("Songs of a Wayfarer"), _with_item("Songs of a Wayfarer")
    title = extract_features("Songs of a Wayfarers")
    assert score(title, bare.features) == score(title, known.features)
    assert score(title, known.features)[0] >= AUTO_THRESHOLD


@pytest.mark.parametrize(
    ("whole", "piece"),
    [
        ("PORGY AND BESS", "[Porgy and Bess]: “Summertime”"),
        ("NUTCRACKER, THE", "[The Nutcracker], op. 71: Pas de deux"),
        ("SOUTH PACIFIC", "South Pacific: A Wonderful Guy"),
    ],
)
def test_a_work_the_composer_has_only_a_piece_of_is_new(whole: str, piece: str) -> None:
    result = resolve(extract_features(whole), [_candidate(piece)])
    assert (result.status, result.candidate_work_id) == ("created", None)


def test_a_whole_work_beside_its_piece_still_finds_the_whole() -> None:
    works = [_candidate("[The Nutcracker], op. 71: Pas de deux"), _candidate("The Nutcracker")]
    result = resolve(extract_features("NUTCRACKER, THE"), works)
    assert (result.status, result.work_id) == ("auto_matched", works[1].work_id)


def test_a_musical_is_not_its_title_song() -> None:
    song = _candidate("The Sound of Music: The Sound of Music")
    assert resolve(extract_features("SOUND OF MUSIC, THE"), [song]).status == "created"
    musical = _candidate("The Sound of Music")
    assert resolve(extract_features("SOUND OF MUSIC, THE"), [song, musical]).work_id == musical.work_id


def test_a_title_that_is_only_a_kind_is_not_the_whole_of_a_piece() -> None:
    near = _candidate("Symphony: Finale")
    assert resolve(extract_features("Symphony"), [near]).status != "created"


@pytest.mark.parametrize(
    ("title", "work"),
    [
        ("PINES OF ROME (PINI DI ROMA)", "The Pines of Rome"),
        ("PINES OF ROME (PINI DI ROMA)", "Pini di Roma"),
        ("ROMAN CARNIVAL OVERTURE (LE CARNAVAL ROMAIN)", "Le Carnaval Romain op. 9"),
        ("Das Lied von der Erde (The Song of the Earth)", "[Das Lied von der Erde]"),
        ("SORCERER'S APPRENTICE, THE", "[L’Apprenti sorcier] (The Sorcerer’s Apprentice)"),
        ("Der Zauberlehrling (L'Apprenti sorcier)", "[L’Apprenti sorcier] (The Sorcerer’s Apprentice)"),
    ],
)
def test_a_title_and_its_translation_name_one_work(title: str, work: str) -> None:
    near = _candidate(work)
    for features, candidate in ((extract_features(title), near), (near.features, _candidate(title))):
        result = resolve(features, [candidate])
        assert (result.status, result.work_id) == ("auto_matched", candidate.work_id)


@pytest.mark.parametrize(
    ("title", "work"),
    [
        ("Ständchen (Grillparzer)", "Ständchen"),  # the poet tells two songs apart
        ("OLD AMERICAN SONGS (VOICE AND ORCH.)", "Old American Songs, Set 1"),
        ("SAMSON (CONCERT VERSION)", "Samson: Overture"),
        ("CONCERTO, VIOLA (UNSPECIFIED)", "ARIOSO (UNSPECIFIED)"),
        ("THREE-CORNERED HAT (EL SOMBRERO DE TRES PICOS), SUITE NO. 2", "El sombrero de tres picos"),
        ("Hector's Departure (from The Trojans)", "The Trojans"),  # a piece of it
        ("Libera me (Messa per Rossini)", "Messa per Rossini"),
        ("Il trovatore (arias, fragments)", "Don Carlos (arias, fragments)"),
        ("The Trout (Franz Schubert)", "Aufenthalt (Franz Schubert)"),
    ],
)
def test_other_words_in_parentheses_are_no_translation(title: str, work: str) -> None:
    assert same_title(extract_features(title), [_candidate(work)]) is None


def test_two_works_a_translation_could_mean_are_left_to_a_person() -> None:
    works = [_candidate("The Pines of Rome"), _candidate("Pini di Roma")]
    assert same_title(extract_features("PINES OF ROME (PINI DI ROMA)"), works) is None


@pytest.mark.parametrize(
    ("title", "other"),
    [
        ("PICTURES AT AN EXHIBITION (ARR. Ravel)", "PICTURES AT AN EXHIBITION (ARR. Leonardi)"),
        ("Passacaglia, BWV 582 (arr. Ottorino Respighi)", "PASSACAGLIA, BWV 582 (ARR. Stokowski)"),
        ("Londonderry Air, arranged by Percy Grainger", "Londonderry Air (arr. Kreisler)"),
    ],
)
def test_arrangements_by_two_people_are_two_works(title: str, other: str) -> None:
    result = resolve(extract_features(title), [_candidate(other)])
    assert (result.status, result.candidate_work_id) == ("created", None)
    assert score(extract_features(title), extract_features(other)) == (0.05, "arranger_conflict")


@pytest.mark.parametrize(
    ("title", "other"),
    [
        ("Prelude and Fugue (arr. Schönberg)", "Prelude and Fugue (arr. Arnold Schoenberg)"),
        ("Wesendonck Lieder (ARR. Mottl)", "Wesendonck Lieder (arr. Felix Mottl/Richard Wagner)"),
        ("Marche militaire (ARR. Unspecified)", "Marche militaire (ARR. Damrosch)"),
        ("Marche militaire (arr. for brass quintet)", "Marche militaire (ARR. Damrosch)"),
        ("Marche militaire (Arr. Flute and Piano)", "Marche militaire (ARR. Damrosch)"),
        ("Marche militaire (arr. orquesta)", "Marche militaire (ARR. Damrosch)"),
    ],
)
def test_arrangements_that_may_be_by_one_person_are_compared_by_title(title: str, other: str) -> None:
    assert score(extract_features(title), extract_features(other))[1] == "title_fuzzy"


@pytest.mark.parametrize(
    ("title", "other"),
    [
        ("SYMPHONY NO. 5 IN C MINOR, OP.67", "Symphony No. 5 in C Minor, Op. 67: 1. Allegro con brio"),
        ("EGMONT, OP.84", "Egmont, Op. 84: 4. Freudvoll und leidvoll"),
        ("Partita No. 2, BWV 1004", "Partita No. 2 for Solo Violin, BWV 1004: 4. Gigue"),
        ("SYMPHONY NO. 2 IN C MINOR (RESURRECTION)", 'Symphony No. 2, "Resurrection": 4. Urlicht'),
        ("Symphony No. 5, Op. 67: 2. Andante con moto", "Symphony No. 5, Op. 67: 1. Allegro con brio"),
        ("6 Partsongs, Op. 18: 1. Sortunut ääni", "6 Partsongs, Op. 18: 6. Vale of Tuoni"),
        ("Romances, Op. 38 No. 3", "6 Romances, Op. 38: 2. It Was in the Early Spring"),
        ("6 Lieder, Op. 17, No. 1-6", "6 Lieder, Op. 17: 1. Seitdem dein Aug' in meines schaute"),
        ("Cello Suite No. 1, BWV 1007: 1. Prelude", "Cello Suite No. 4, BWV 1010: 1. Prelude"),
    ],
)
def test_a_movement_is_neither_the_whole_nor_another_movement(title: str, other: str) -> None:
    ours, theirs = extract_features(title), extract_features(other)
    assert score(ours, theirs)[1] in {"movement_conflict", "parent_conflict"}
    assert resolve(ours, [_candidate(other)]).status == "created"
    assert resolve(theirs, [_candidate(title)]).status == "created"


@pytest.mark.parametrize(
    ("title", "other"),
    [
        ("Cello Suite No. 1, BWV 1007: 4. Sarabande", "Suite No. 1 for Solo Cello, BWV 1007: 4. Sarabande"),
        ("Lieder und Gesänge, Op. 59: 5. Agnes", "Lieder und Gesänge, Op. 59: 4. Agnes"),
        ("Nocturne in E flat major, Op. 9 No. 2", "3 Nocturnes, Op. 9: 2. Nocturne in E-flat Major"),
        ("10 Chorale Preludes: 8. In dir ist Freude, BWV 615", "In dir ist Freude BWV 615"),
    ],
)
def test_one_movement_in_two_wordings_matches(title: str, other: str) -> None:
    assert resolve(extract_features(title), [_candidate(other)]).status == "auto_matched"


def test_a_shared_item_outweighs_a_movement_number() -> None:
    title, other = "Pictures at an Exhibition", "Pictures at an Exhibition: 15. The Great Gate of Kiev"
    assert score(_with_item(title).features, _with_item(other).features)[1] == "wikidata"


def test_an_external_id_no_work_has_makes_a_work() -> None:
    near = _candidate("Songs of a Wayfarer")
    result = resolve(_with_item("Songs of a Traveller").features, [near])
    assert (result.status, result.candidate_work_id) == ("created", None)


def test_an_external_id_beside_a_numbered_work_goes_to_review() -> None:
    near = _candidate("Songs of a Wayfarer, Op. 3")
    result = resolve(_with_item("Songs of a Wayfarers").features, [near])
    assert (result.status, result.candidate_work_id) == ("needs_review", near.work_id)


def test_an_external_id_does_not_say_which_work_of_its_kind_it_is() -> None:
    result = resolve(extract_features("Impromptu"), [_with_item("Impromptu for piano")])
    assert result.status != "auto_matched"


def test_an_oratorio_label_is_no_part_of_the_name() -> None:
    work = _candidate("Oratorio `Solomon` (1749)")
    result = resolve(extract_features("Solomon, HWV 67"), [work])
    assert (result.method, result.work_id) == ("same_title", work.work_id)


MOZART = "Mozart, Wolfgang Amadeus"


def test_k_and_kv_match_as_one_koechel_number() -> None:
    a = extract_features("Symphony no. 40 in G minor K. 550", composer=MOZART)
    b = extract_features("Symfonie nr. 40 in g kl.t., KV 550", composer=MOZART)
    assert score(a, b) == (0.97, "catalogue")


def test_different_koechel_numbers_conflict() -> None:
    a = extract_features("Symphony No. 40, K. 550", composer=MOZART)
    b = extract_features("Symphony No. 41, KV 551", composer=MOZART)
    assert score(a, b)[1] == "catalogue_conflict"


def test_different_catalogues_neither_match_nor_conflict() -> None:
    # Old and new Köchel numbers are different schemes: no shared key, no conflict
    a = extract_features("Symphony No. 25, K. 183", composer=MOZART)
    b = extract_features("Symphony No. 25, K. 173dB", composer=MOZART)
    assert score(a, b)[1] == "title_fuzzy"


def test_a_shared_wikidata_item_is_near_certain() -> None:
    a = replace(extract_features("Eine kleine Nachtmusik"), identifiers=frozenset({("wikidata", "Q201234")}))
    b = replace(extract_features("Serenade No. 13"), identifiers=frozenset({("wikidata", "Q201234")}))
    assert score(a, b) == (0.99, "wikidata")


def test_different_wikidata_items_conflict() -> None:
    a = replace(extract_features("Serenade"), identifiers=frozenset({("wikidata", "Q1")}))
    b = replace(extract_features("Serenade"), identifiers=frozenset({("wikidata", "Q2")}))
    assert score(a, b) == (0.05, "external_conflict")


def test_a_part_never_matches_its_parent() -> None:
    parent = extract_features("Brandenburg Concerto No. 3 in G major, BWV 1048")
    part = extract_features("Allegro (From Brandenburg Concerto No. 3, BWV 1048)")
    arrangement = extract_features("Brandenburg Concerto No. 3, BWV 1048 (arr. for woodwind quintet)")
    assert score(parent, part) == (0.05, "derivation_conflict")
    assert score(parent, arrangement) == (0.05, "derivation_conflict")
    assert score(part, arrangement) == (0.05, "derivation_conflict")


def test_parts_of_different_parents_conflict() -> None:
    a = extract_features("Allegro (from Brandenburg Concerto No. 3, BWV 1048)")
    b = extract_features("Allegro (from Brandenburg Concerto No. 4, BWV 1049)")
    assert score(a, b) == (0.05, "parent_conflict")


def test_two_parts_of_one_parent_are_told_apart_by_title() -> None:
    a = extract_features("Allegro (from Brandenburg Concerto No. 3, BWV 1048)")
    b = extract_features("Adagio (from Brandenburg Concerto No. 3, BWV 1048)")
    s, method = score(a, b)
    assert method == "title_fuzzy"
    assert s < AUTO_THRESHOLD


BACH = "Bach, Johann Sebastian"


def test_a_range_and_a_piece_inside_it_conflict() -> None:
    collection = extract_features("6 Brandenburg Concertos, BWV 1046-1051", composer=BACH)
    piece = extract_features("Brandenburg Concerto No.1, BWV 1046", composer=BACH)
    assert score(collection, piece) == (0.05, "catalogue_conflict")
    result = resolve(piece, [Candidate(uuid.uuid4(), collection)])
    assert result.status == "created"


def test_a_list_and_its_first_piece_conflict() -> None:
    pair = extract_features("Brandenburg Concertos, BWV 1046, 1047", composer=BACH)
    piece = extract_features("Brandenburg Concerto No.1, BWV 1046", composer=BACH)
    assert score(pair, piece) == (0.05, "catalogue_conflict")


def test_the_same_range_however_spelled_matches() -> None:
    a = extract_features("15 Inventions, BWV 772-786", composer=BACH)
    b = extract_features("Fifteen Two-Part Inventions BWV 772\u2013786", composer=BACH)
    assert score(a, b) == (0.97, "catalogue")


def test_a_structured_range_conflicts_with_the_first_piece() -> None:
    collection = extract_features("12 Concerti Grossi, Op.6", structured=["Op.6 ; HWV 319-330"])
    piece = extract_features("Concerto grosso in G major HWV 319")
    assert score(collection, piece)[1] == "catalogue_conflict"


def _score_every_candidate(
    features: WorkFeatures, candidates: list[Candidate]
) -> tuple[float, str, uuid.UUID | None]:
    """What ``best_match`` must return: ``score`` against each candidate in
    turn, the first of equal best scores winning."""
    best: tuple[float, str, uuid.UUID | None] = (0.0, "new", None)
    for cand in candidates:
        value, method = score(features, cand.features)
        if value > best[0]:
            best = (value, method, cand.work_id)
    return best


_WORDS = (
    "Walzer",
    "Polka",
    "Symphony",
    "Sonata",
    "Ouverture",
    "Rosen",
    "aus",
    "dem",
    "Süden",
    "Wiener",
    "Blut",
)
_DECORATIONS = (
    "",
    " No. 2",
    " No. 5",
    " in A major",
    " in c-moll",
    ", Op. 92",
    ", Op. 314",
    ", K. 550",
    ", BWV 1048",
    ", BWV 1046",
    ", BWV 1046-1051",
    ", BWV 1046, 1047",
)


def _title(rng: random.Random) -> str:
    words = " ".join(rng.choice(_WORDS) for _ in range(rng.randint(1, 4)))
    title = words + rng.choice(_DECORATIONS)
    return f"Allegro (from {title})" if rng.random() < 0.1 else title


def test_best_match_is_scoring_every_candidate() -> None:
    # The pruned search (#366) must give exactly what the plain scan gives, ties
    # included: repeated titles score equal, and the first of them must win.
    rng = random.Random(366)
    candidates = [
        Candidate(uuid.uuid4(), extract_features(_title(rng), composer=rng.choice((MOZART, BACH))))
        for _ in range(400)
    ]
    candidates.append(Candidate(uuid.uuid4(), extract_features("", composer=MOZART)))
    for _ in range(300):
        features = extract_features(_title(rng), composer=rng.choice((MOZART, BACH)))
        if rng.random() < 0.1:
            features = replace(
                features, identifiers=features.identifiers | {("wikidata", f"Q{rng.randint(1, 3)}")}
            )
        assert best_match(features, candidates) == _score_every_candidate(features, candidates)


def test_best_match_compares_few_titles_against_a_large_catalogue(monkeypatch: pytest.MonkeyPatch) -> None:
    # A prolific composer has thousands of works; comparing a mention with each
    # of them made re-ingesting the Vienna Philharmonic take 44 minutes (#366).
    compared: list[str] = []

    def counting(junk: None, a: str, b: str) -> SequenceMatcher:
        compared.append(b)
        return SequenceMatcher(junk, a, b)

    monkeypatch.setattr(match, "SequenceMatcher", counting)
    rng = random.Random(44)
    titles = {" ".join(rng.choice(_WORDS) for _ in range(rng.randint(1, 6))) for _ in range(5000)}
    candidates = [Candidate(uuid.uuid4(), extract_features(title)) for title in sorted(titles)]
    target = candidates[len(candidates) // 2]

    assert best_match(target.features, candidates) == (1.0, "title_fuzzy", target.work_id)
    assert len(compared) < len(candidates) // 20


@pytest.mark.parametrize(
    ("title", "work"),
    [
        ("Norma: Aria", "NORMA"),
        ("Norma: Aria", "Norma: Duet"),
        ("Robert le diable: Overture", "ROBERT LE DIABLE"),
        ("Lodoïska: Overture", "Overture in G major"),
        ("Overture Jessonda", "Overture Alruna"),
        ("Moses: Overture", "Overture: Jocko"),
        ("Il signor Bruschino: Overture", "L'inganno felice: Overture"),
        ("Sägerlust, polka", "Neujahrs polka"),
    ],
)
def test_a_number_of_another_work_is_a_work_of_its_own(title: str, work: str) -> None:
    result = resolve(extract_features(title), [_candidate(work)])
    assert result.status == "created"


@pytest.mark.parametrize(
    ("title", "work"),
    [
        ("Coriolan: Overture", "Coriolan Overture, Op. 62"),
        ("Euryanthe: Overture", "Overture Euryanthe"),
        ("Aria Norma", "Norma: Aria"),
        ("Guillaume Tell: Overture", "William Tell: Overture"),
        # two names, but one number
        ("Kammersymphonie No. 1, Overture", "Chamber Symphony No. 1, Overture"),
    ],
)
def test_a_number_of_a_work_matches_its_other_wording(title: str, work: str) -> None:
    candidate = _candidate(work)
    assert resolve(extract_features(title), [candidate]).work_id == candidate.work_id


@pytest.mark.parametrize("title", ["Iphigenie in Aulis: Overture", "Iphigénie en Aulide: Overture"])
def test_two_operas_that_share_a_name_go_to_review(title: str) -> None:
    candidate = _candidate("Iphigénie en Tauride: Overture")
    result = resolve(extract_features(title), [candidate])
    assert (result.status, result.candidate_work_id) == ("needs_review", candidate.work_id)


def test_posthumous_is_no_name_of_a_dance() -> None:
    result = resolve(
        extract_features("Waltz, Op.posth"), [_candidate("Waltz, G-flat major, Op. 70, No. 1 (orch)")]
    )
    assert result.status == "needs_review"


@pytest.mark.parametrize("work", ["Coriolan", "Die schöne Melusine", "Meeresstille und glückliche Fahrt"])
def test_a_work_that_is_an_overture_itself_may_be_that_overture(work: str) -> None:
    result = resolve(extract_features(f"{work}: Overture"), [_candidate(work)])
    assert result.status == "needs_review"
