#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Every setting the backend reads is one the config registry defines.

``config.NAME`` for a name nobody registered raises only when that line runs,
and a test that builds its own config can hide it (#1774).
"""

import ast
import re
from pathlib import Path

import comicarr
from comicarr.app.config import ini

SETTING = re.compile(r"[A-Z][A-Z0-9_]+")


def _reads_and_writes():
    reads, writes = {}, set()
    for path in Path(comicarr.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Attribute) or not SETTING.fullmatch(node.attr):
                continue
            owner = getattr(node.value, "attr", None) or getattr(node.value, "id", None)
            if owner != "config" and not (owner == "self" and path.name == "ini.py"):
                continue
            if isinstance(node.ctx, ast.Load):
                reads.setdefault(node.attr, "%s:%s" % (path.name, node.lineno))
            else:
                writes.add(node.attr)
    return reads, writes


def test_every_setting_read_is_defined():
    reads, writes = _reads_and_writes()
    known = set(ini._CONFIG_DEFINITIONS) | writes

    assert len(reads) > 100
    assert {name: where for name, where in reads.items() if name not in known} == {}
