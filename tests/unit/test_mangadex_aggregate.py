#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Regression coverage for MangaDex aggregate shape quirks (#765).

The aggregate endpoint returns "volumes" (and sometimes "chapters") as a keyed
object normally, but as a bare JSON array when empty. Calling .items() on the
array aborted manga import for chapterless series with
"'list' object has no attribute 'items'".
"""

from unittest.mock import patch

import pytest

MANGA_ID = "15edb207-8ef9-4392-81b1-4ac92b31496b"


class TestGetHighestChapterNumber:
    @patch("comicarr.app.manga.mangadex._make_request")
    def test_highest_chapter_across_volumes(self, mock_request):
        from comicarr.app.manga import mangadex

        mock_request.return_value = {
            "result": "ok",
            "volumes": {
                "1": {"chapters": {"1": {"chapter": "1"}, "2": {"chapter": "2"}}},
                "2": {"chapters": {"3": {"chapter": "3"}}},
            },
        }

        assert mangadex.get_highest_chapter_number(MANGA_ID) == 3

    @patch("comicarr.app.manga.mangadex._make_request")
    def test_empty_volumes_list_returns_zero(self, mock_request):
        # MangaDex returns "volumes": [] (a list) when a manga has no chapters.
        from comicarr.app.manga import mangadex

        mock_request.return_value = {"result": "ok", "volumes": []}

        assert mangadex.get_highest_chapter_number(MANGA_ID) == 0

    @patch("comicarr.app.manga.mangadex._make_request")
    def test_volumes_as_list_of_volume_objects(self, mock_request):
        from comicarr.app.manga import mangadex

        mock_request.return_value = {
            "result": "ok",
            "volumes": [
                {"chapters": {"1": {"chapter": "1"}}},
                {"chapters": {"2": {"chapter": "2"}}},
            ],
        }

        assert mangadex.get_highest_chapter_number(MANGA_ID) == 2

    @patch("comicarr.app.manga.mangadex._make_request")
    def test_chapters_as_list_inside_volume(self, mock_request):
        from comicarr.app.manga import mangadex

        mock_request.return_value = {
            "result": "ok",
            "volumes": {"1": {"chapters": [{"chapter": "1"}, {"chapter": "2.5"}]}},
        }

        assert mangadex.get_highest_chapter_number(MANGA_ID) == 2

    @patch("comicarr.app.manga.mangadex._make_request")
    def test_failed_request_returns_zero(self, mock_request):
        from comicarr.app.manga import mangadex

        mock_request.return_value = None

        assert mangadex.get_highest_chapter_number(MANGA_ID) == 0

    @patch("comicarr.app.manga.mangadex._make_request")
    def test_part_chapters_do_not_inflate_the_last_chapter(self, mock_request):
        # #1607: a series that splits chapters into parts lists many more
        # chapter numbers than its last chapter. 3 chapters in 7 parts is 3.
        from comicarr.app.manga import mangadex

        parts = ["1", "1.1", "1.2", "2", "2.1", "3", "3.1"]
        mock_request.return_value = {
            "result": "ok",
            "volumes": {"1": {"chapters": {p: {"chapter": p} for p in parts}}},
        }

        assert mangadex.get_highest_chapter_number(MANGA_ID) == 3

    @patch("comicarr.app.manga.mangadex._make_request")
    def test_unnumbered_chapters_are_ignored(self, mock_request):
        from comicarr.app.manga import mangadex

        mock_request.return_value = {
            "result": "ok",
            "volumes": {"none": {"chapters": [{"chapter": "Extra"}, {"chapter": None}, {"chapter": "4"}]}},
        }

        assert mangadex.get_highest_chapter_number(MANGA_ID) == 4


class TestWholeChapterNumber:
    @pytest.mark.parametrize(
        ("label", "expected"),
        [
            ("86.1", 86),
            ("87", 87),
            (" 12 ", 12),
            ("0.5", 0),
            ("Extra", 0),
            (None, 0),
            ("-1", 0),
            ("nan", 0),
            ("inf", 0),
        ],
    )
    def test_labels(self, label, expected):
        from comicarr.app.manga import mangadex

        assert mangadex.whole_chapter_number(label) == expected


class TestAggregateValues:
    def test_dict_yields_values(self):
        from comicarr.app.manga import mangadex

        assert list(mangadex._aggregate_values({"a": 1, "b": 2})) == [1, 2]

    def test_list_passes_through(self):
        from comicarr.app.manga import mangadex

        assert mangadex._aggregate_values([1, 2]) == [1, 2]

    def test_none_yields_nothing(self):
        from comicarr.app.manga import mangadex

        assert list(mangadex._aggregate_values(None)) == []
