#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Which language a release name states, and which names only sound like it."""

import pytest

from comicarr.app.search._release_title import other_language


@pytest.mark.parametrize(
    ("tag", "language"),
    [
        ("(French)", "fr"),
        ("[ES]", "es"),
        ("(Digital) (Spanish Scan)", "es"),
        ("[ITA]", "it"),
        ("(Digital-FR)", "fr"),
        ("(PT-BR)", "pt"),
        ("(Espa\u00f1ol)", "es"),
        ("(French/German)", "fr"),
        ("(Raw)", "ja"),
        # With English in it, or no language at all.
        ("(French-English)", None),
        ("(French) (English)", None),
        ("[EN/FR]", None),
        ("(German) (MULTI)", None),
        ("(French Variant)", None),
        ("(Polish Cleaner-DCP)", None),
        ("(De La Cruz-Group)", None),
        ("(IT-Group)", None),
        ("(Digital) (Zone-Empire)", None),
    ],
)
def test_a_tag_of_its_own_states_the_language(tag, language):
    assert other_language("Absolute Batman 008 (2025) " + tag, "Absolute Batman") == language


@pytest.mark.parametrize(
    ("title", "language"),
    [
        ("Absolute.Batman.008.2025.GERMAN.COMiC.CBZ", "de"),
        ("Absolute.Batman.2024.No.08.2025.FRENCH.HYBRID.COMIC-GRP", "fr"),
        ("Absolute.Batman.008.The.Spanish.Main.2025.Digital", None),
        ("ABSOLUTE.BATMAN.008.THE.SPANISH.MAIN.2025", None),
        ("THE.SPANISH.MAIN.008.2025.COMiC", None),
    ],
)
def test_a_scene_name_states_it_in_capitals_after_the_number(title, language):
    assert other_language(title, "Absolute Batman") == language


@pytest.mark.parametrize("name", ["The French Dispatch", "German Shepherd", "Polish", "Raw", "The Italian Job"])
@pytest.mark.parametrize("form", ["%s 003 (2024) (Digital)", "%s (2024) 003", "[%s] 003"])
def test_the_name_of_the_series_does_not(name, form):
    assert other_language(form % name, name) is None


@pytest.mark.parametrize(
    ("name", "tag"),
    [
        ("La Espada Salvaje de Conan", "(Spanish)"),
        ("L'Uomo Ragno: Il Segreto Del Vetro", "[ITA]"),
        ("Das Monster von Frankenstein", "(German)"),
        ("Les L\u00e9gendaires", "(French)"),
        ("German Shepherd", "(German)"),
    ],
)
def test_a_series_in_that_language_is_wanted_in_it(name, tag):
    assert other_language(name + " 003 (2019) " + tag, name) is None
    assert other_language(name + " 003 (2019) (Polish)", name) == "pl"


@pytest.mark.parametrize("wanted", [["es-la"], ["en", " ES"]])
def test_a_language_of_the_setting_is_wanted(wanted):
    assert other_language("Absolute Batman 008 [ES]", "Absolute Batman", wanted) is None
    assert other_language("Absolute Batman 008 [FR]", "Absolute Batman", wanted) == "fr"
