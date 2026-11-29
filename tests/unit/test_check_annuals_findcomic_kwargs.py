#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Regression guard: ``check_annuals`` must call ``findComic`` with keywords it accepts.

``check_annuals`` runs on every series add and refresh. It once passed
``check_annuals=True`` to ``mb.findComic``, whose keyword is ``annual_check``, so
every add/refresh raised ``TypeError`` and the series stayed at "Loading".
The check reads both modules' source, so nothing is imported or faked.
"""

import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[2] / "comicarr" / "app"


def _function(path, name):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name)


def _find_comic_params():
    args = _function(APP / "search" / "mb.py", "findComic").args
    return {a.arg for a in args.args + args.kwonlyargs}


def _find_comic_calls():
    body = _function(APP / "series" / "comic_add.py", "check_annuals")
    return [
        n
        for n in ast.walk(body)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "findComic"
    ]


def test_check_annuals_calls_find_comic():
    assert _find_comic_calls(), "check_annuals no longer calls findComic; update this test"


def test_check_annuals_passes_only_known_keywords():
    params = _find_comic_params()
    for call in _find_comic_calls():
        unknown = {k.arg for k in call.keywords if k.arg} - params
        assert not unknown, f"findComic() got unexpected keyword(s) {sorted(unknown)} at line {call.lineno}"


def test_check_annuals_requests_annual_mode():
    for call in _find_comic_calls():
        kw = {k.arg: k.value for k in call.keywords}
        assert (
            "annual_check" in kw and isinstance(kw["annual_check"], ast.Constant) and kw["annual_check"].value is True
        )
