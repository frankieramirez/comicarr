#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Comicarr is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Comicarr.  If not, see <http://www.gnu.org/licenses/>.

"""Issue-number padding: the zero-suppression prefix (#796) and Chapter digits.

Regression for issue #796: post-processing raised UnboundLocalError for every numeric issue when
ZERO_LEVEL was enabled but ZERO_LEVEL_N was unset (its registry default),
because the guard checked ``ZERO_LEVEL is None`` instead of
``ZERO_LEVEL_N is None``.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from comicarr.app.common.numbers import pad_issue_number, zero_suppression_prefix
from comicarr.app.core import runtime
from comicarr.app.downloads.postprocess_pipeline import _pretty_issue_number


class TestZeroSuppressionPrefix:
    def test_disabled_returns_empty(self):
        assert zero_suppression_prefix(False, "00x") == ""

    @pytest.mark.parametrize("level_n", [None, "none"])
    def test_enabled_with_unset_or_none_returns_empty(self, level_n):
        # The #796 case: ZERO_LEVEL enabled, ZERO_LEVEL_N never configured.
        assert zero_suppression_prefix(True, level_n) == ""

    def test_single_zero_padding(self):
        assert zero_suppression_prefix(True, "0x") == "0"

    def test_double_zero_padding(self):
        assert zero_suppression_prefix(True, "00x") == "00"

    def test_unknown_value_is_total_not_an_error(self):
        assert zero_suppression_prefix(True, "banana") == ""

    def test_zero_level_none_treated_as_disabled(self):
        assert zero_suppression_prefix(None, "00x") == ""


class TestPadIssueNumber:
    @pytest.mark.parametrize(
        ("number", "digits", "expected"),
        [
            ("1", 4, "0001"),
            ("356.1", 4, "0356.1"),
            ("0.01", 4, "0000.01"),
            (".5", 3, "000.5"),
            ("12.0", 4, "0012"),
            ("1202", 3, "1202"),
            ("7", "3", "007"),
            ("1", 10, "0000000001"),
        ],
    )
    def test_pads_the_whole_part(self, number, digits, expected):
        assert pad_issue_number(number, digits) == expected

    @pytest.mark.parametrize("digits", [0, None, False, True, "", "x", "\u00b2", "\u0664", "-2", -2, MagicMock()])
    def test_padding_off_returns_none(self, digits):
        assert pad_issue_number("1", digits) is None

    @pytest.mark.parametrize("number", [None, "", "AU", "-1", "5AU", "1.x", "\u00b2", "1.\u00b2"])
    def test_non_plain_numbers_return_none(self, number):
        assert pad_issue_number(number, 4) is None


class TestChapterDigitsInComicRename:
    def _pretty(self, issuenum, issue_except="None", **config):
        settings = SimpleNamespace(ZERO_LEVEL=True, ZERO_LEVEL_N="00x", CHAPTER_DIGITS=0)
        settings.__dict__.update(config)
        run = SimpleNamespace(module="[PP]", narrate=lambda *a, **k: None)
        with patch.object(runtime.current(), "config", settings):
            return _pretty_issue_number(run, issuenum, issue_except)[0]

    def test_chapter_digits_overrides_zero_suppression(self):
        assert self._pretty("7", CHAPTER_DIGITS=4) == "0007"
        assert self._pretty("150", CHAPTER_DIGITS=4) == "0150"
        assert self._pretty("12.5", CHAPTER_DIGITS=4) == "0012.5"

    def test_chapter_digits_keeps_the_issue_suffix(self):
        assert self._pretty("5", issue_except=" AU", CHAPTER_DIGITS=3) == "005 AU"

    def test_zero_suppression_still_applies_when_chapter_digits_is_off(self):
        assert self._pretty("7") == "007"
        assert self._pretty("150") == "150"
