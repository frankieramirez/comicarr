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

"""CI gate: the agent and contributor guides name only files that exist.

Agents follow these files before they read code, so a path left behind by a
move or a deletion sends them to the wrong place. Every source or doc file named
in ``GUIDES`` must match a real file: the whole path, or a path's tail
(``app/search/engine.py`` matches ``comicarr/app/search/engine.py``).

To name a file that is gone on purpose, reword the sentence without its
extension. There is no allowlist beyond ``NOT_A_REPO_FILE``.

Contributor-facing only — no changeset (CLAUDE.md).

Wire-in: ``npm run lint:guards``.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

GUIDES = ("CLAUDE.md", "AGENTS.md", "CONTRIBUTING.md", "CONTEXT.md", "DESIGN.md", "comicarr/CLAUDE.md")

SKIP_DIR_NAMES = {".git", ".venv", "node_modules", "dist", "__pycache__"}

# `<domain>/router.py` and `{a,b}.py` are patterns, so a name must not follow one.
PATH_RE = re.compile(r"(?<![\w<>*{}$./-])((?:[\w.-]+/)*[\w.-]+\.(?:py|tsx|ts|mjs|css|md|toml))(?![\w/*-])")

# Named in the guides, but created on the reader's machine or an example.
NOT_A_REPO_FILE: frozenset[str] = frozenset()


def repo_files() -> set[str]:
    """Every path in the tree, plus each of its tails."""
    tails = set()
    stack = [ROOT]
    while stack:
        for entry in stack.pop().iterdir():
            if entry.is_dir():
                if entry.name not in SKIP_DIR_NAMES:
                    stack.append(entry)
                continue
            parts = entry.relative_to(ROOT).parts
            tails.update("/".join(parts[i:]) for i in range(len(parts)))
    return tails


def find_missing(text: str, files: set[str]) -> list[tuple[int, str]]:
    missing = []
    for number, line in enumerate(text.splitlines(), start=1):
        for name in PATH_RE.findall(line):
            if name not in files and name not in NOT_A_REPO_FILE:
                missing.append((number, name))
    return missing


def main() -> int:
    files = repo_files()
    failures = [
        "%s:%d: %s does not exist" % (guide, number, name)
        for guide in GUIDES
        for number, name in find_missing((ROOT / guide).read_text(encoding="utf-8"), files)
    ]
    if failures:
        print("Doc path guard failed:", file=sys.stderr)
        for failure in failures:
            print("  " + failure, file=sys.stderr)
        return 1
    print("Doc paths OK: every file named in %d guides exists" % len(GUIDES))
    return 0


if __name__ == "__main__":
    sys.exit(main())
