#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The guides may only name files that exist (scripts/check_font_sizes.py)."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_font_sizes.py"


@pytest.fixture(scope="module")
def guard():
    spec = importlib.util.spec_from_file_location("check_font_sizes", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_real_tree_passes(guard):
    assert guard.main() == 0


def test_the_named_steps_are_free_and_other_sizes_count(guard):
    text = 'a "text-[11px] text-[13px] text-[15px] text-xs"\nb "md:text-[28px] text-[12px]"'

    assert guard.off_scale(text) == [(2, "28"), (2, "12")]


def test_a_new_size_and_a_stale_baseline_both_fail(guard):
    found = {"a.tsx": [(1, "12"), (2, "10")]}

    assert guard.check(found, {"a.tsx": 2}) == []
    assert "baseline 1" in guard.check(found, {"a.tsx": 1})[0]
    assert "lower it" in guard.check(found, {"a.tsx": 3})[0]


def test_a_fractional_size_fails_even_inside_the_baseline(guard):
    assert "fraction" in guard.check({"a.tsx": [(4, "12.5")]}, {"a.tsx": 1})[0]
