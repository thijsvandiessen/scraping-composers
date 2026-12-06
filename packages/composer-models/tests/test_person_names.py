import pytest
from composer_models.normalize import dedup_key
from composer_models.person_names import (
    COMMA,
    HEURISTIC,
    KNOWN_SURNAME,
    PARTICLES,
    PRECEDENCE,
    RECORD,
    SUFFIXES,
    WIKIDATA,
    NameParts,
    best,
    fold_surname,
    split_person_label,
    split_with_family_names,
    split_with_surname,
    surname_alone,
)
from hypothesis import example, given, settings
from hypothesis import strategies as st


@pytest.mark.parametrize(
    ("label", "natural", "given_name", "surname"),
    [
        # the comma is the source saying where the surname ends
        ("Porter, Cole", "Cole Porter", "Cole", "Porter"),
        ("Beethoven, Ludwig van", "Ludwig van Beethoven", "Ludwig", "Beethoven"),
        ("Beethoven, Ludwig Van", "Ludwig Van Beethoven", "Ludwig", "Beethoven"),
        ("van den Horst, Anthon", "Anthon van den Horst", "Anthon", "Horst"),
        ("Falla, Manuel de", "Manuel de Falla", "Manuel", "Falla"),
        ("Bach, J.S.", "J.S. Bach", "J.S.", "Bach"),
        ("Mendelssohn-Bartholdy, Felix", "Felix Mendelssohn-Bartholdy", "Felix", "Mendelssohn-Bartholdy"),
        ("Maxwell Davies, Sir Peter", "Sir Peter Maxwell Davies", "Peter", "Maxwell Davies"),
        ("Hopkins Jr., John Henry", "John Henry Hopkins Jr.", "John Henry", "Hopkins"),
        ("Strauss II, Johann", "Johann Strauss II", "Johann", "Strauss"),
        ("Cliburn, Van", "Van Cliburn", "Van", "Cliburn"),  # a capital "Van" alone is a given name
        ("Carroll, Earl", "Earl Carroll", "Earl", "Carroll"),  # a rank word alone is a given name
        ("Borovsky, I.", "I. Borovsky", "I.", "Borovsky"),  # a lone "I." is an initial
        ("  Mozart,   Wolfgang  Amadeus ", "Wolfgang Amadeus Mozart", "Wolfgang Amadeus", "Mozart"),
        # a natural-order name splits at its last word, particles going with it
        ("Ludwig van Beethoven", "Ludwig van Beethoven", "Ludwig", "Beethoven"),
        ("Johann Sebastian Bach", "Johann Sebastian Bach", "Johann Sebastian", "Bach"),
        ("Johann Strauss II", "Johann Strauss II", "Johann", "Strauss"),
        ("Johann Strauss I", "Johann Strauss I", "Johann", "Strauss"),
        ("Sir Simon Rattle", "Sir Simon Rattle", "Simon", "Rattle"),
        ("Reginald De Koven", "Reginald De Koven", "Reginald", "De Koven"),
        ("Van Cliburn", "Van Cliburn", "Van", "Cliburn"),
        ("Vincent d'Indy", "Vincent d'Indy", "Vincent", "d'Indy"),
        ("J. S. Bach", "J. S. Bach", "J. S.", "Bach"),
        ("Сергей Рахманинов", "Сергей Рахманинов", "Сергей", "Рахманинов"),
    ],
)
def test_a_name_splits_into_given_name_and_surname(
    label: str, natural: str, given_name: str, surname: str
) -> None:
    parts = split_person_label(label)
    assert (parts.label, parts.given_name, parts.surname) == (natural, given_name, surname)


@pytest.mark.parametrize(
    ("label", "shown"),
    [
        # one name, or words that are not all names
        ("Josquin", "Josquin"),
        ("Johann and Josef Strauss", "Johann and Josef Strauss"),
        ("José Ortega y Gasset", "José Ortega y Gasset"),
        ("Amadeu Vives i Roig", "Amadeu Vives i Roig"),
        ("坂本龍一", "坂本龍一"),
        ("Johann S.", "Johann S."),  # the surname is an initial
        ("de Falla", "de Falla"),  # a surname with no given name
        # the comma means something else: left as printed
        ("Easley Blackwood, Jr.", "Easley Blackwood, Jr."),
        ("Strauss, Johann II", "Strauss, Johann II"),
        ("Thibaut, IV", "Thibaut, IV"),
        ("Robert, Graf von Gallenberg", "Robert, Graf von Gallenberg"),
        ("Ferdinand III, Holy Roman Emperor", "Ferdinand III, Holy Roman Emperor"),
        ("Johann Strauß II., Josef Strauß", "Johann Strauß II., Josef Strauß"),  # two people
        ("Strauss, Johann, II", "Strauss, Johann, II"),
        ("Debussy, arr. Jake Heggie", "Debussy, arr. Jake Heggie"),
        ("Erslev, Emil (?)", "Erslev, Emil (?)"),
        ('Wiggins, Thomas "Blind Tom"', 'Wiggins, Thomas "Blind Tom"'),
        ("Leisentrit, Johann / Quack, Erhard", "Leisentrit, Johann / Quack, Erhard"),
        (",", ","),
    ],
)
def test_a_name_with_no_safe_split_stays_unsplit(label: str, shown: str) -> None:
    parts = split_person_label(label)
    assert parts == NameParts(label=shown)


def test_a_surname_first_label_keeps_its_printed_form_as_the_sort_name() -> None:
    """The person model reads the printed form, so it is kept word for word."""
    assert split_person_label("van den Horst, Anthon") == NameParts(
        "Anthon van den Horst", "Anthon", "Horst", "van den Horst, Anthon", COMMA
    )
    # turned round, but no given name left to give
    assert split_person_label("Klezmer Conservatory Band, The") == NameParts(
        "The Klezmer Conservatory Band", sort_name="Klezmer Conservatory Band, The", source=COMMA
    )
    # an empty side just goes
    assert split_person_label("ACT,") == NameParts("ACT", sort_name="ACT,", source=COMMA)
    assert split_person_label(", Jan Rijspoort") == NameParts(
        "Jan Rijspoort", sort_name=", Jan Rijspoort", source=COMMA
    )


def test_a_natural_order_name_builds_its_sort_name_from_the_parts() -> None:
    assert split_person_label("Ludwig van Beethoven") == NameParts(
        "Ludwig van Beethoven", "Ludwig", "Beethoven", "Beethoven, Ludwig van", HEURISTIC
    )
    assert split_person_label("Johann Strauss II").sort_name == "Strauss, Johann II"


def test_another_records_surname_splits_where_the_last_word_would_not() -> None:
    assert split_with_surname("Ralph Vaughan Williams", "Vaughan Williams", RECORD) == NameParts(
        "Ralph Vaughan Williams", "Ralph", "Vaughan Williams", "Vaughan Williams, Ralph", RECORD
    )
    # matched loosely, the label's own spelling kept
    assert split_with_surname("Antonín Dvořák", "Dvorak", RECORD) == NameParts(
        "Antonín Dvořák", "Antonín", "Dvořák", "Dvořák, Antonín", RECORD
    )
    assert split_with_surname("Ludwig van Beethoven", "van Beethoven", RECORD) == NameParts(
        "Ludwig van Beethoven", "Ludwig", "Beethoven", "Beethoven, Ludwig van", RECORD
    )
    # not how the label ends, or the whole label: no split
    assert split_with_surname("Ralph Vaughan Williams", "Vaughan", RECORD) is None
    assert split_with_surname("Brahms", "Brahms", RECORD) is None
    assert split_with_surname("Porter, Cole", "Porter", RECORD) is None


def test_a_single_name_is_a_surname_when_others_are_split_at_it() -> None:
    surnames = frozenset({fold_surname("Brahms"), fold_surname("Vaughan Williams")})
    assert surname_alone("Brahms", surnames) == NameParts(
        "Brahms", surname="Brahms", sort_name="Brahms", source=KNOWN_SURNAME
    )
    assert surname_alone("Vaughan Williams", surnames) == NameParts(
        "Vaughan Williams", surname="Vaughan Williams", sort_name="Vaughan Williams", source=KNOWN_SURNAME
    )
    assert surname_alone("Josquin", surnames) is None
    assert surname_alone("Brahms - Joachim", surnames) is None


def test_the_most_trusted_split_wins() -> None:
    record = split_with_surname("Ralph Vaughan Williams", "Vaughan Williams", RECORD)
    guess = split_person_label("Ralph Vaughan Williams")
    assert record is not None and best([guess, record]) == record
    assert best([NameParts("Josquin")]) is None


def test_wikidata_ranks_below_the_labels_own_comma_and_above_another_records() -> None:
    assert PRECEDENCE.index(COMMA) < PRECEDENCE.index(WIKIDATA) < PRECEDENCE.index(RECORD)
    stated = split_with_family_names("Tan Dun", ["Tan"])
    printed = split_with_surname("Tan Dun", "Dun", RECORD)
    assert stated is not None and printed is not None
    assert best([printed, stated]) == stated


# The spot checks of #519, with the names Wikidata states for them (live, 2026-12).
@pytest.mark.parametrize(
    ("label", "family", "given", "expected"),
    [
        # family names that end the label
        ("Johannes Brahms", ["Brahms"], ["Johannes"], ("Johannes", "Brahms", "Brahms, Johannes")),
        (
            "Johann Sebastian Bach",
            ["Bach"],
            ["Johann", "Sebastian"],
            ("Johann Sebastian", "Bach", "Bach, Johann Sebastian"),
        ),
        (
            "Ludwig van Beethoven",
            ["van Beethoven"],
            ["Ludwig"],
            ("Ludwig", "Beethoven", "Beethoven, Ludwig van"),
        ),
        ("Manuel de Falla", ["Falla"], ["Manuel"], ("Manuel", "Falla", "Falla, Manuel de")),
        # two family names, unordered: whichever order the label has
        (
            "Ralph Vaughan Williams",
            ["Williams", "Vaughan"],
            ["Ralph"],
            ("Ralph", "Vaughan Williams", "Vaughan Williams, Ralph"),
        ),
        ("Antonín Dvořák", ["Dvorak"], [], ("Antonín", "Dvořák", "Dvořák, Antonín")),  # the label's spelling
        ("Johann Strauss II", ["Strauss"], ["Johann"], ("Johann", "Strauss", "Strauss, Johann II")),
        # a Spanish double surname with only its first half stated
        (
            "Pedro Sanjuán Nortes",
            ["Sanjuán"],
            ["Pedro"],
            ("Pedro", "Sanjuán Nortes", "Sanjuán Nortes, Pedro"),
        ),
        # family-name-first, with or without the given name stated
        ("Tan Dun", ["Tan"], [], ("Dun", "Tan", "Tan, Dun")),
        ("Bartók Béla", ["Bartók"], ["Béla"], ("Béla", "Bartók", "Bartók, Béla")),
        # a capitalised particle before the stated name stays in the surname
        ("Frank De Vol", ["Vol"], ["Frank"], ("Frank", "De Vol", "De Vol, Frank")),
    ],
)
def test_wikidata_family_names_split_the_label(
    label: str, family: list[str], given: list[str], expected: tuple[str, str, str]
) -> None:
    parts = split_with_family_names(label, family, given)
    assert parts is not None and parts.label == label and parts.source == WIKIDATA
    assert (parts.given_name, parts.surname, parts.sort_name) == expected


@pytest.mark.parametrize(
    ("label", "family", "given"),
    [
        (
            "Sergei Rachmaninoff",
            ["Rakhmaninov"],
            ["Sergey"],
        ),  # transliterated otherwise: left to the other rules
        ("Pedro Sanjuán Nortes", ["Sanjuán"], []),  # a middle name with no given names to vouch for the start
        ("Tan Dun", ["Tan"], ["Wei"]),  # the rest is not the stated given name
        ("Brahms", ["Brahms"], []),  # the whole label
        ("Beethoven, Ludwig van", ["van Beethoven"], ["Ludwig"]),  # the comma is the label's own split
        ("Johann and Josef Strauss", ["Strauss"], []),  # not one person's name
        ("Ludwig van Beethoven", [""], []),
        ("Rouget de Lisle", ["Rouget", "de Lisle"], ["Claude"]),  # family names alone
        # a stated family name that is also a given name does not start a double surname
        ("Juan Bautista Comes", ["Bautista"], ["Juan Bautista"]),
        ("Anthony Wong Yiu-ming", ["Wong"], ["Anthony", "Yiu-ming"]),  # nor is one followed by a given name
    ],
)
def test_wikidata_family_names_that_do_not_fit_the_label_split_nothing(
    label: str, family: list[str], given: list[str]
) -> None:
    assert split_with_family_names(label, family, given) is None


#: Words a name is made of: names, particles, styles, suffixes and the odd
#: initial, so the properties meet the shapes the rules are about.
_WORDS = st.sampled_from(
    ["Ludwig", "Johann", "Bach", "Beethoven", "Strauss", "van", "de", "Van", "Sir", "II", "Jr.", "J.", "Ye"]
)
_NAMES = st.lists(_WORDS, min_size=1, max_size=4).map(" ".join)
_LABELS = st.one_of(
    st.text(),
    _NAMES,
    st.tuples(_NAMES, _NAMES).map(", ".join),
)


@settings(deadline=None)
@given(_LABELS)
@example("Porter, Cole")
@example("Beethoven, Ludwig van")
@example(", ")
@example("ACT,")
def test_a_split_keeps_the_key_and_the_words(label: str) -> None:
    """Turning a label round never changes its dedup key (the entity id), the
    parts are words of the label, in order, and splitting the result again
    leaves its label as it is."""
    parts = split_person_label(label)
    assert dedup_key(parts.label) == dedup_key(label)
    assert split_person_label(parts.label).label == parts.label
    if parts.split:
        assert parts.surname is not None
        words = parts.label.split()
        surname = parts.surname.split()
        given_words = (parts.given_name or "").split()
        # the surname is how the label ends, before any suffix; the given names come first
        end = max(i for i in range(len(words) - len(surname) + 1) if words[i : i + len(surname)] == surname)
        assert all(w in words[:end] for w in given_words)
        if parts.source != COMMA:  # a printed sort name is the label as the source wrote it
            assert parts.sort_name is not None and parts.sort_name.startswith(parts.surname + ",")


@settings(deadline=None)
@given(_NAMES, _NAMES)
@example("Beethoven", "Ludwig van")
@example("van den Horst", "Anthon")
def test_a_comma_yields_the_comma_surname(before: str, after: str) -> None:
    """When a "Surname, Given" label splits, the surname is what came before the
    comma, less a lower-case particle in front and a suffix behind, and the
    printed label is kept as the sort name."""
    parts = split_person_label(f"{before}, {after}")
    if not parts.split:
        return
    assert parts.source == COMMA
    assert parts.sort_name == f"{before}, {after}"
    words = before.split()
    while words and words[-1].strip(".").casefold() in SUFFIXES:
        words.pop()
    while words and words[0].islower() and words[0] in PARTICLES:
        words.pop(0)
    assert parts.surname == " ".join(words)


@settings(deadline=None)
@given(_NAMES, st.lists(_NAMES, max_size=3), st.lists(_NAMES, max_size=2))
@example("Tan Dun", ["Tan"], [])
@example("Ludwig van Beethoven", ["van Beethoven"], ["Ludwig"])
def test_a_wikidata_split_keeps_the_label_and_its_words(
    label: str, family: list[str], given: list[str]
) -> None:
    """Wikidata's names never change the label (so neither the key nor what the
    person model reads), and the parts are words of the label."""
    parts = split_with_family_names(label, family, given)
    if parts is None:
        return
    assert parts.label == " ".join(label.split())
    assert parts.surname is not None and parts.given_name is not None
    words = parts.label.split()
    assert all(w in words for w in [*parts.surname.split(), *parts.given_name.split()])
    assert parts.sort_name is not None and parts.sort_name.startswith(parts.surname + ", ")
