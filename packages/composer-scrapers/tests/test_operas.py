"""Tests for the names the Dutch and Swedish programmes' operas go by."""

from __future__ import annotations

import pytest
from composer_scrapers._operas import OPERA_NAMES
from composer_scrapers._titles import rewrite


@pytest.mark.parametrize(
    ("printed", "own"),
    [
        ("De Tooverfluit: Aria", "Die Zauberflöte: Aria"),
        ("die Zauberflote: Aria", "Die Zauberflöte: Aria"),
        ("Trollflöjten: Aria", "Die Zauberflöte: Aria"),
        ("der Freyschutz: Overture", "Der Freischütz: Overture"),
        ("Friskytten: Overture", "Der Freischütz: Overture"),
        ("Figaro's Hochzeit: Aria", "Le nozze di Figaro: Aria"),
        ("Le Barbier de Seville: Aria", "Il barbiere di Siviglia: Aria"),
        ("Barberaren i Sevilla: Aria", "Il barbiere di Siviglia: Aria"),
        ("L'Italienne à l'Alger: Aria", "L'italiana in Algeri: Aria"),
        ("Wilhelm Tell: Overture", "Guillaume Tell: Overture"),
        ("Zum Märchen von der schönen Melusine: Overture", "Die schöne Melusine: Overture"),
        ("Die Fingals Höhle: Overture", "The Hebrides (Fingal's Cave): Overture"),
        ("Lucie: Aria", "Lucia di Lammermoor: Aria"),
        ("Iphiginie en Tauride: Aria", "Iphigénie en Tauride: Aria"),
        # already under its own name
        ("Die Zauberflöte: Aria", "Die Zauberflöte: Aria"),
    ],
)
def test_an_opera_goes_by_one_name(printed: str, own: str) -> None:
    assert rewrite(printed, OPERA_NAMES) == own


@pytest.mark.parametrize(
    "title",
    [
        "Don Juan, Op. 20",  # Strauss's tone poem, not Mozart's opera
        "Meeresstille",  # a song, not Mendelssohn's overture
        "Semiramis: Overture",  # Catel's and Rossini's
        "Figaro-Marsch",
    ],
)
def test_a_name_that_could_be_another_piece_stays(title: str) -> None:
    assert rewrite(title, OPERA_NAMES) == title
