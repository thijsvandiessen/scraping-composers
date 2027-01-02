"""The title details that settle a work-review case without an identifier (#184):
what each reads, the conflicts that tell two works apart, the cap on a title
that says less than the other, and the same-title rule with its opus memory."""

import uuid

import pytest
from composer_models import RawWorkMention, Work
from composer_warehouse.testing import FakeSource, ingest_source, mention
from composer_warehouse.works import (
    Candidate,
    extract_features,
    load_candidates,
    resolve,
    same_title,
    score,
)
from composer_warehouse.works.match import classify
from sqlalchemy import select
from sqlalchemy.orm import Session


def _decision(a: str, b: str) -> str:
    return classify(score(extract_features(a), extract_features(b))[0])


@pytest.mark.parametrize(
    ("title", "sequence"),
    [
        ("Sonate VI", 6),
        ("Livre d'orgue, Book I", 1),
        ("Il secondo libro de madrigali", 2),
        ("Ricercar del duodecimo tono", 12),
        ("Ricercar of the 2nd tone", 2),
        ("Madrigals, Book 3", 3),
        ("Psalm 23", 23),
        ("I Got Rhythm", None),  # a lone "I" is a word
        ("Symphony No. 5", None),  # a "No." is the number, not a sequence
        ("Fantasie 24 pieces", None),  # a count, not a place in a series
    ],
)
def test_sequence(title: str, sequence: int | None) -> None:
    assert extract_features(title).sequence == sequence


def test_voices_year_count_key_and_instruments() -> None:
    laudate = extract_features("Laudate Dominum, 6vv, 1604")
    assert (laudate.voices, laudate.year) == (6, 1604)
    assert extract_features("Kreisleriana (1838)").year == 1838
    assert extract_features("Violin Concerto in A minor, BWV 1041").year is None  # a number, not a year
    assert extract_features("Three Romances").count == 3
    assert extract_features("Symphony in F").key_letter == "f"
    assert extract_features("Symphony in F major").key_letter is None  # a full key instead
    assert (
        extract_features("Suite for Clavier").instruments == extract_features("Harpsichord Suite").instruments
    )
    assert extract_features("Sonata for alto recorder").instruments == frozenset({"alto recorder"})


def test_words_ignore_order_number_spelling_and_a_stated_year() -> None:
    assert (
        extract_features("ELEGIAC MELODIES, TWO, OP.34").words
        == extract_features("Two Elegiac Melodies").words
    )
    assert extract_features("PLANETS, THE, OP. 32").words == extract_features("[The Planets]").words
    assert extract_features("Kreisleriana (1838)").words == frozenset({"kreisleriana"})


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Sonate VI", "Sonate I"),
        ("Ricercar del quinto tono", "Ricercar del duodecimo tono"),
        ("Laudate Dominum omnes gentes, 6vv", "Laudate Dominum omnes gentes, 4vv"),
        ("Archipel 3", "Archipel 1"),
        ("Madrigals, Book 8, SV 146-167", "Madrigals, Book 9"),
        ("Brandenburg Concertos, BWV 1046-1051", "Brandenburg Concerto No. 1"),
        ("String Quartet (1904)", "String Quartet (1906)"),
        ("7 Songs for Voice and Piano", "3 Songs for Voice and Piano"),
        ("String Quintet in c-moll", "String Quartet in c-moll"),
        ("Concerto for Violin and Orchestra", "Concerto for Piano and Orchestra"),
    ],
)
def test_a_differing_detail_makes_a_new_work(a: str, b: str) -> None:
    assert _decision(a, b) == "created"


def test_a_stated_year_is_not_part_of_the_title() -> None:
    assert _decision("Kreisleriana", "Kreisleriana (1838)") == "auto_matched"


@pytest.mark.parametrize(
    ("a", "b"),
    [
        # leaving an instrument out, or naming the keyboard otherwise
        ("Sonata for violin in A major", "Sonata for violin and piano in A major"),
        ("Suite for Clavier in D minor", "Suite for Harpsichord in D minor"),
    ],
)
def test_what_is_no_conflict(a: str, b: str) -> None:
    assert _decision(a, b) != "created"


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Overture in G minor", "Overture"),
        ("Symphony No. 75 (1779)", "Symphony in D major"),
        # Charpentier wrote ten: whether the composer has one is same_title's to check
        ("Magnificat, H. 74", "Magnificat"),
    ],
)
def test_a_title_that_says_less_never_auto_matches(a: str, b: str) -> None:
    assert _decision(a, b) != "auto_matched"


def _candidates(*titles: str) -> list[Candidate]:
    return [Candidate(uuid.uuid4(), extract_features(title)) for title in titles]


def test_same_title_takes_the_one_work_of_those_words() -> None:
    # too unlike by title for the fuzzy score; the same words once reordered
    candidates = _candidates("[The Planets]", "Egdon Heath")
    result = resolve(extract_features("PLANETS, THE, OP. 32"), candidates)
    assert (result.status, result.method, result.work_id) == (
        "auto_matched",
        "same_title",
        candidates[0].work_id,
    )


def test_same_title_leaves_two_numbers_to_themselves() -> None:
    assert same_title(extract_features("Kreisleriana, Op. 16"), _candidates("Kreisleriana, Op. 16a")) is None


@pytest.mark.parametrize(
    ("title", "candidate"),
    [
        ("Kreisleriana", "Kreisleriana (1838)"),
        ("BARTERED BRIDE, THE", "The Bartered Bride"),
        ("TRISTAN UND ISOLDE", "Opera `Tristan und Isolde` (1854-59)"),
        ("Mondnacht", "Song `Mondnacht`"),
        ("Bohemian Polka", "Bohemian Polka for piano"),
        ("Music of Changes, pf", "`Music of Changes` (1951)"),
    ],
)
def test_same_title_reads_past_labels_without_a_number(title: str, candidate: str) -> None:
    candidates = _candidates(candidate)
    assert same_title(extract_features(title), candidates) == candidates[0].work_id


@pytest.mark.parametrize(
    ("title", "candidate"),
    [
        ("Impromptu for piano", "Impromptu"),  # only its kind: which impromptu?
        ("CANDIDE", "[Candide]: Overture"),  # an overture is a part
        ("Capriccio", "Capriccio No. 2"),  # a number on one side only
        ("Tantum ergo", "Tantum ergo in A"),  # a key on one side only
    ],
)
def test_same_title_without_a_number_leaves(title: str, candidate: str) -> None:
    assert same_title(extract_features(title), _candidates(candidate)) is None


def test_same_title_leaves_a_title_several_works_share() -> None:
    candidates = _candidates("String Quartet (1883)", "String Quartet (1891)")
    assert same_title(extract_features("String Quartet, Op. 44"), candidates) is None


def test_same_title_leaves_a_conflict_or_a_part() -> None:
    assert same_title(extract_features("Symphony in D, Op. 4"), _candidates("Symphony in F")) is None
    assert same_title(extract_features("Allegro (from Sonata, Op. 2)"), _candidates("Allegro")) is None


@pytest.mark.parametrize(
    ("title", "candidates"),
    [
        ("Symphony No. 5 in C sharp minor", ("Symphony No. 5", "Symphony No. 4")),
        ("Symphony No. 5", ("Symphony No. 5 in C minor, Op. 67", "Symphony No. 4, Op. 60")),
    ],
)
def test_same_title_takes_the_only_symphony_of_a_number(title: str, candidates: tuple[str, ...]) -> None:
    works = _candidates(*candidates)
    assert same_title(extract_features(title), works) == works[0].work_id


@pytest.mark.parametrize(
    ("title", "candidates"),
    [
        # two works already claim the number
        ("Symphony No. 5 in C sharp minor", ("Symphony No. 5", "Symphony No. 5 in D")),
        ("Symphony No. 5 in C sharp minor", ("Symphony No. 5 in D",)),
        ("Symphony No. 5", ("Symphony in C minor",)),
        # a number within an opus is no number among the composer's works
        ("Concerto No. 8", ("Concerto, Op. 3 No. 8",)),
        ("Quartet No. 1", ("Quartet, Op. 59 No. 1",)),
    ],
)
def test_same_title_leaves_a_number_that_does_not_settle_it(title: str, candidates: tuple[str, ...]) -> None:
    assert same_title(extract_features(title), _candidates(*candidates)) is None


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("[Fidelio]: Overture, op. 72b", 'Overture No. 3 to "Fidelio" ("Leonora Overture"), op. 72b'),
        ("Kuolema, op. 44", "VALSE TRISTE, OP. 44, NO. 1"),
        ("Leonore oder Der Triumph der ehelichen Liebe, op. 72", "Ouverture 'Leonore' nr. 3, op. 72"),
        ("CAPRICCIO BRILLANTE FOR PIANO AND ORCHESTRA, OP.22", "Serenade for Strings in E, Op.22"),
        ("Suite for Piano in A major, op. 98", "Suite for Orchestra in A major, op. 98b"),
    ],
)
def test_one_opus_on_two_different_pieces_is_reviewed(a: str, b: str) -> None:
    assert _decision(a, b) == _decision(b, a) == "needs_review"


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Variations on a Theme by Haydn, op. 56", "Variations on a Theme by Haydn, op. 56a"),
        ("Coriolan, op. 62", "Coriolan Overture, op. 62"),
        ("The Hebrides, op. 26", "Ouverture 'Die Hebriden', op. 26"),
        ("[Academic Festival Overture], op. 80", "Akademische Festouvertüre, op. 80"),
        ("Scheherazade, op. 35", "Scheherazade, symphonic suite, op. 35"),
        ("Das Lied von der Erde, op. 9", "The Song of the Earth, op. 9"),
        ("Symphony No. 9 in E minor, Op. 95", "SYMPHONY NO. 9, E MINOR, OP.95 (FROM THE NEW WORLD)"),
    ],
)
def test_one_opus_in_two_wordings_matches(a: str, b: str) -> None:
    assert _decision(a, b) == "auto_matched"


def test_two_letters_of_one_opus_are_two_works() -> None:
    assert _decision("Leonore Overture, op. 72a", "Leonore Overture, op. 72b") == "created"
    assert extract_features("Romeo and Juliet, op. 64bis").opus_letter == "bis"
    assert extract_features("Nocturne, op. 9n2").opus_letter is None


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Fidelio, op. 72", "Leonore Overture No. 3, op. 72"),
        ("[Fidelio]: Overture, op. 72b", "LEONORE OVERTURE NO. 3, OP. 72B"),
        ("Leonore Overture No. 2, op. 72a", "Leonore Overture No. 3, op. 72a"),
        # one piece of a set, or a piece in another key
        ("6 Romances, op. 38", "AT THE BALL, OP. 38, NO. 3"),
        ("Slavonic Dances, op. 46", "Slawischer Tanz in As-Dur, op. 46/3"),
        ("String Quartets op. 18", "QUARTET, STRING, OP. 18, NO. 4, C MINOR"),
        ("Concerto grosso in F major, op. 6", "CONCERTO GROSSO, OP. 6, NO. 12, B MINOR"),
    ],
)
def test_one_opus_on_two_pieces_the_titles_tell_apart_makes_two_works(a: str, b: str) -> None:
    assert score(extract_features(a), extract_features(b)) == (0.15, "opus_number_conflict")
    assert _decision(a, b) == _decision(b, a) != "auto_matched"


def test_a_numbered_overture_is_one_work_whatever_its_letter() -> None:
    works = _candidates(
        "Leonore Overture for Orchestra no. 2",
        "Leonore Overture for Orchestra no. 3",
        "[Fidelio]: Overture, op. 72b",
    )
    for title in ("LEONORE OVERTURE NO. 3, OP. 72B", "Ouverture 'Leonore' nr. 3, op. 72a"):
        assert resolve(extract_features(title), works).work_id == works[1].work_id
    assert _decision("Leonore Overture No. 3, op. 72b", "Ouverture 'Leonore' nr. 3 in C, op. 72a") == (
        "auto_matched"
    )


def test_a_second_opus_in_brackets_is_the_same_works_other_number() -> None:
    title = "CONCERTO, VIOLIN, NO. 1, A MINOR, OP. 99 (OP. 77)"
    assert (extract_features(title).opus_number, extract_features(title).other_opus) == ("99", "77")
    assert _decision("Violin Concerto No. 1 in A minor, op. 77", title) == "auto_matched"
    assert extract_features("Symphony, op. 47 (op. 47)").other_opus is None


def test_a_piece_of_an_opus_is_the_work_of_its_name() -> None:
    works = _candidates("Legend", "Chant")
    result = resolve(extract_features("LEGEND, OP. 54 NO. 5"), works)
    assert (result.method, result.work_id) == ("same_title", works[0].work_id)


def test_same_title_reads_a_form_in_any_language() -> None:
    works = _candidates("[Guillaume Tell]: Overture")
    assert same_title(extract_features("Ouverture 'Guillaume Tell'"), works) == works[0].work_id
    # a title in the same language goes first, and a work of the same number
    works = _candidates("Symphonie no. 7", "Symphony No. 7 in E major", "Symphony in F minor")
    assert same_title(extract_features("SYMPHONY NO. 7, E MAJOR"), works) == works[1].work_id


@pytest.mark.parametrize(
    ("title", "other"),
    [
        ("CONCERTO, PIANO, NO. 2, A MAJOR", "Concerto for Piano and Orchestra No. 2 in A major"),
        ("CONCERTO, PIANO, F MAJOR", "Concerto in F, pf, orch"),
        ("Konzert für Violine und Orchester D-Dur", "Violinkonzert D-Dur"),
        ("Pianoconcert nr. 2", "Klavierkonzert Nr. 2"),
        ("Concert voor orkest", "Concerto for Orchestra"),
        ("Cellosonate", "Sonata for Violoncello"),
        ("Ouv. Die Zauberflöte", "Die Zauberflöte: Overture"),
        ("WILLIAM TELL", "Guillaume Tell"),
        ("IPHIGENIE IN AULIS", "Iphigénie en Aulide"),
        ("RUSLAN AND LUDMILA", "Opera `Ruslan and Lyudmila` (1837-42)"),
        ("SAMSON AND DELILAH", "Samson et Dalila"),
        ("ORFEO ED EURIDICE (GENERAL)", "Orfeo ed Euridice"),
        ("PELLEAS ET MELISANDE (CONCERT VERSION)", "Pelléas et Mélisande"),
    ],
)
def test_one_title_as_two_archives_write_it_has_the_same_words(title: str, other: str) -> None:
    assert extract_features(title).words == extract_features(other).words


@pytest.mark.parametrize(
    ("title", "other"),
    [
        ("Concerto for Orchestra", "Concerto"),
        ("Concert Overture", "Concerto Overture"),
        ("IPHIGENIE IN AULIS", "Iphigénie en Tauride"),
        ("Piano Concerto", "Violin Concerto"),
        ("General Lavine", "Lavine"),
    ],
)
def test_titles_of_two_works_keep_their_own_words(title: str, other: str) -> None:
    assert extract_features(title).words != extract_features(other).words


def test_an_opus_with_its_point_astray_is_an_opus() -> None:
    assert extract_features("CONCERTO, VIOLIN, D MINOR, OP .47").opus_number == "47"


def test_the_i_of_the_king_and_i_is_no_numeral() -> None:
    assert extract_features("The King and I").sequence is None
    assert extract_features("Sonata I").sequence == 1


def test_of_two_works_of_one_name_the_numbered_one_is_meant() -> None:
    unnumbered, numbered = _candidates("Overture `Roman Carnival` (1844)", "Le Carnaval Romain op. 9")
    title = extract_features("ROMAN CARNIVAL OVERTURE (LE CARNAVAL ROMAIN)")
    assert same_title(title, [unnumbered, numbered]) == numbered.work_id


def test_two_numbered_works_of_one_name_are_left_to_a_person() -> None:
    works = _candidates("Fantasiestücke, Op. 12", "Fantasiestücke, Op. 73")
    assert same_title(extract_features("Fantasiestücke"), works) is None


def test_same_title_drops_for_orchestra_but_not_from_a_concerto() -> None:
    works = _candidates("Kaisermarsch for orchestra (1871)")
    assert same_title(extract_features("KAISERMARSCH"), works) == works[0].work_id
    assert "orchestra" in extract_features("Concerto for Orchestra").words


def test_a_lettered_suite_is_not_the_ballet() -> None:
    assert _decision("The Nutcracker, op. 71", "Nutcracker Suite, op. 71a") == "created"
    assert _decision("Fidelio, op. 72", "Leonore Overture No. 3, op. 72b") == "created"


@pytest.mark.parametrize(
    ("whole", "suite"),
    [
        ("Der Rosenkavalier, op. 59", "Der Rosenkavalier: Suite, op. 59"),
        ("ROSENKAVALIER, DER, OP. 59", "ROSENKAVALIER, DER: SUITE"),
        ("Der Rosenkavalier", "Der Rosenkavalier, Konzertsuite"),
        ("COUNT OF LUXEMBOURG, THE", "COUNT OF LUXEMBOURG: SUITE"),
        ("PEER GYNT", "PEER GYNT SUITE NO. 1"),
        ("PORGY AND BESS", "PORGY AND BESS: CATFISH ROW SUITE"),
    ],
)
def test_a_suite_is_not_the_work_it_is_drawn_from(whole: str, suite: str) -> None:
    assert score(extract_features(whole), extract_features(suite)) == (0.15, "suite_conflict")
    assert score(extract_features(suite), extract_features(whole)) == (0.15, "suite_conflict")


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Karelia, op. 11", "KARELIA SUITE, OP. 11"),
        ("The Planets, op. 32", "The Planets, suite for large orchestra, op. 32"),
        ("Pelléas et Mélisande, op. 80", "PELLÉAS ET MÉLISANDE, SUITE, OP.80"),
        ("Antar, op. 9", "Antar, suite symphonique, op. 9"),
        (
            "From Holbergs Time for String Orchestra op. 40",
            "From Holberg's Time, Suite in the old style op. 40",
        ),
        ("Shylock op. 57", "Shylock, suite, Op.57"),
        ("Kung Kristian II, op.27", "King Christian II (suite), Op.27"),
        # a piece from a suite is no suite
        ("[Valse triste], op. 44", "Valse triste aus der Suite Kuolema, op. 44"),
        # no name in common: a translation, as for any other title of one opus
        ("Aus Holbergs Zeit, op. 40", "Holberg Suite, op. 40"),
    ],
)
def test_a_work_that_is_a_suite_matches_with_and_without_the_word(a: str, b: str) -> None:
    assert _decision(a, b) == _decision(b, a) == "auto_matched"


def test_a_piece_of_a_work_is_not_that_work() -> None:
    piece = "[The Love for Three Oranges]: March"
    whole = "The Love for Three Oranges"
    assert score(extract_features(piece), extract_features(whole)) == (0.15, "piece_conflict")
    assert score(extract_features(whole), extract_features(piece)) == (0.15, "piece_conflict")
    # the whole gets a work of its own, which its other wordings then find
    works = _candidates(piece, whole)
    for title in ("Opera `The Love for Three Oranges` (1919)", "The Love For Three Oranges. Op.33"):
        assert resolve(extract_features(title), works).work_id == works[1].work_id
    assert _decision("[Coriolan]: Overture", "Coriolan") == "needs_review"


def test_a_shared_identifier_outweighs_the_word_suite() -> None:
    a = extract_features("Der Rosenkavalier, TrV 227", composer="Strauss, Richard")
    b = extract_features("Der Rosenkavalier: Suite, TrV 227", composer="Strauss, Richard")
    assert score(a, b)[1] == "catalogue"


def test_the_spellings_of_a_suite_gather_on_one_work() -> None:
    works = _candidates("Der Rosenkavalier, op. 59", "ROSENKAVALIER, DER: SUITE")
    for title in ("Rosenkavalier-Suite, op. 59", "Der Rosenkavalier, Orchestersuite, op. 59"):
        assert resolve(extract_features(title), works).work_id == works[1].work_id
    for title in ("ROSENKAVALIER, DER, OP. 59", "Der Rosenkavalier"):
        assert resolve(extract_features(title), works).work_id == works[0].work_id


def test_one_opus_prefers_the_work_of_the_same_name_and_form() -> None:
    works = _candidates("Der Bürger als Edelmann, suite, op. 60", "Ariadne auf Naxos, op. 60")
    assert resolve(extract_features("ARIADNE AUF NAXOS, OP. 60"), works).work_id == works[1].work_id
    works = _candidates("Serenade, op. 7", "Serenade for winds, op. 7")
    assert resolve(extract_features("SERENADE, WINDS, OP. 7"), works).work_id == works[1].work_id
    works = _candidates("Swan Lake: Suite, op. 20", "Swan Lake, op. 20")
    assert resolve(extract_features("SWAN LAKE, OP. 20"), works).work_id == works[1].work_id


def test_two_dated_versions_are_two_works() -> None:
    assert _decision("PETRUSHKA (1911 VERSION)", "PETRUSHKA (1947 VERSION)") == "created"


def test_a_work_keeps_the_opus_it_gains(session: Session) -> None:
    composer = "Duparc, Henri"
    ingest_source(
        session,
        FakeSource(
            (
                mention("Six Romances (1893)", composer, external_id="m1"),
                mention("6 Romances, Op. 57", composer, external_id="m2"),
                mention("6 Romances, Op. 38", composer, external_id="m3"),
            )
        ),
    )
    mentions = {m.external_id: m for m in session.scalars(select(RawWorkMention))}
    assert mentions["m2"].match_method == "same_title"
    assert mentions["m2"].work_id == mentions["m1"].work_id
    # the work now holds Op. 57, so Op. 38 is another collection
    assert mentions["m3"].work_id != mentions["m1"].work_id
    work = session.get(Work, mentions["m1"].work_id)
    assert work is not None and work.opus_number == "57"

    session.commit()
    reloaded = load_candidates(session)
    held = next(c for c in reloaded.of(mentions["m1"].composer_entity_id) if c.work_id == work.id)
    assert held.features.opus_number == "57"


def test_a_work_keeps_the_letter_of_the_opus_it_gains(session: Session) -> None:
    composer = "Tchaikovsky, Pyotr"
    ingest_source(
        session,
        FakeSource(
            (
                mention("The Sleeping Beauty: Suite", composer, external_id="m1"),
                mention("SLEEPING BEAUTY: SUITE, THE, OP. 66A", composer, external_id="m2"),
            )
        ),
    )
    first, second = session.scalars(select(RawWorkMention).order_by(RawWorkMention.external_id))
    assert first.work_id == second.work_id
    work = session.get(Work, first.work_id)
    assert work is not None and work.opus_number == "66a"
    session.commit()
    (held,) = load_candidates(session).of(first.composer_entity_id)
    assert (held.features.opus_number, held.features.opus_letter) == ("66", "a")
