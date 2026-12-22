#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The guides may only name files that exist (scripts/check_doc_paths.py)."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_doc_paths.py"


@pytest.fixture(scope="module")
def guard():
    spec = importlib.util.spec_from_file_location("check_doc_paths", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_real_tree_passes(guard):
    assert guard.main() == 0


def test_a_missing_file_is_reported_with_its_line(guard):
    text = "ok `app/search/engine.py`\nsee `app/search/gone.py` and `old_name.tsx`"

    assert guard.find_missing(text, {"app/search/engine.py"}) == [(2, "app/search/gone.py"), (2, "old_name.tsx")]


def test_patterns_and_globs_are_not_paths(guard):
    text = "`app/<domain>/router.py` `comicarr/*.py` `docs/**/*.md` `tests/unit/test_*_guard.py`"

    assert guard.find_missing(text, set()) == []
