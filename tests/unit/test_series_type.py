#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

import pytest

from comicarr.app.metadata.series_type import collected_edition_type, resolve_series_edition


def test_volume_metadata_promotes_single_issue_print_to_tpb():
    assert (
        resolve_series_edition(
            series_type="Print",
            issue_count=1,
            series_year=2024,
            current_year=2026,
            volume="1",
        )
        == "TPB"
    )


def test_book_or_vol_language_promotes_single_issue_print_to_tpb():
    assert (
        resolve_series_edition(
            series_type="Print",
            issue_count=1,
            series_year=2024,
            current_year=2026,
            description="Book 1 of the Shepherdess Warriors series.",
        )
        == "TPB"
    )
    assert collected_edition_type(description="Shepherdess Warriors Vol. 1 collects the first album.") == "TPB"


def test_trade_paperback_description_promotes_to_tpb():
    assert (
        resolve_series_edition(
            series_type="Print",
            issue_count=1,
            series_year=2023,
            current_year=2026,
            description="This trade paperback reprints the original French album.",
        )
        == "TPB"
    )


def test_past_year_single_issue_without_volume_signals_stays_oneshot():
    assert (
        resolve_series_edition(
            series_type="Print",
            issue_count=1,
            series_year=2024,
            current_year=2026,
            description="It's been 10 years since the men of the village left.",
        )
        == "One-Shot"
    )


def test_explicit_cv_types_are_preserved():
    assert (
        resolve_series_edition(
            series_type="One-Shot",
            issue_count=1,
            series_year=2020,
            current_year=2026,
            volume="1",
        )
        == "One-Shot"
    )
    assert (
        resolve_series_edition(
            series_type="TPB",
            issue_count=1,
            series_year=2020,
            current_year=2026,
        )
        == "TPB"
    )


def test_multi_issue_series_volume_is_not_forced_to_tpb_or_oneshot():
    assert (
        resolve_series_edition(
            series_type="Print",
            issue_count=12,
            series_year=2016,
            current_year=2026,
            volume="3",
        )
        == "Print"
    )


def test_current_year_single_issue_is_not_forced_to_oneshot():
    assert (
        resolve_series_edition(
            series_type="Print",
            issue_count=1,
            series_year=2026,
            current_year=2026,
        )
        == "Print"
    )


@pytest.mark.parametrize(
    "reference",
    [
        "A paperback version can be found elsewhere.",
        "Hardcover editions can be found elsewhere.",
        "The trade paperback can be found here.",
        "A graphic novel edition can be found here.",
        "The TPB can be found in Book 2 of the collected series.",
    ],
)
def test_references_to_other_editions_do_not_classify_this_series(reference):
    description = "Print edition. " + "A story about warriors. " * 4 + reference
    assert (
        resolve_series_edition(
            series_type="Print",
            issue_count=1,
            series_year=2024,
            current_year=2026,
            description=description,
        )
        == "One-Shot"
    )


def test_reference_does_not_hide_affirmative_edition_metadata():
    assert (
        collected_edition_type(
            description="A paperback version can be found elsewhere. This hardcover collects issues 1-4."
        )
        == "HC"
    )
    assert (
        collected_edition_type(
            description="A hardcover edition can be found elsewhere.",
            deck="Trade paperback collecting the first four issues.",
        )
        == "TPB"
    )


def _new_series(current_month=6, series_year=2026, series_type="Print", issue_count=1, volume="8", **text):
    return resolve_series_edition(
        series_type=series_type,
        issue_count=issue_count,
        series_year=series_year,
        current_year=2026,
        current_month=current_month,
        volume=volume,
        **text,
    )


@pytest.mark.parametrize(
    "description, issue_name",
    [
        ("Volume 8.", "The Red Fist"),
        ("Eighth volume.", None),
        ("Vol. 3. Ongoing series.", "Chapter One"),
        ("Volume 2. Collected Editions: none yet.", "None"),
    ],
)
def test_a_volume_number_alone_does_not_make_a_new_run_a_book(description, issue_name):
    assert _new_series(description=description, first_issue_name=issue_name) == "Print"
    assert _new_series(description=description, first_issue_name=issue_name, series_year=2027) == "Print"


def test_a_run_that_began_in_december_is_still_new_until_its_second_issue_is_listed():
    assert _new_series(series_year=2025, current_month=1, description="Volume 8.") == "Print"
    assert _new_series(series_year=2025, current_month=3, description="Volume 8.") == "Print"
    assert _new_series(series_year=2025, current_month=4, description="Volume 8.") == "TPB"
    assert _new_series(series_year=2024, current_month=1, description="Volume 8.") == "TPB"


@pytest.mark.parametrize(
    "expected, text",
    [
        ("TPB", {"description": "Trade paperback collecting #1-5. Volume 2."}),
        ("TPB", {"description": "Volume 2.", "deck": "Hardcover."}),
        ("TPB", {"description": "Original graphic novel. Vol. 2."}),
        ("TPB", {"description": "Volume 3 collects issues 11-15."}),
        ("TPB", {"description": "Volume 2. Collected edition."}),
        ("TPB", {"description": "Volume 2 of the French album."}),
        ("TPB", {"description": "Volume 2.", "deck": "Book 2 of the series."}),
        ("TPB", {"description": "Volume 2.", "first_issue_name": "Volume 2"}),
        ("TPB", {"description": "Volume 2.", "first_issue_name": "Vol. 2: The Wolf"}),
        ("TPB", {"description": "Volume 2.", "first_issue_name": "HC"}),
        ("TPB", {"description": "Volume 2.", "issue_names": ["Book 2"]}),
        ("TPB", {"series_name": "Shepherdess Warriors Vol. 2"}),
        ("One-Shot", {"description": "Volume 2.", "series_type": "One-Shot"}),
    ],
)
def test_a_new_book_that_says_so_keeps_its_type(expected, text):
    assert _new_series(**text) == expected


@pytest.mark.parametrize(
    "volume, description", [("1", "Volume 1."), ("v1", None), (None, "Vol. 1."), ("2", "Volume 1.")]
)
def test_volume_1_of_a_new_series_stays_a_book(volume, description):
    assert _new_series(volume=volume, description=description, first_issue_name="The Wolf") == "TPB"


def test_the_first_issue_name_changes_nothing_for_older_series():
    assert _new_series(series_year=2024, volume=None, description="A story.", first_issue_name="Volume 1") == "One-Shot"
