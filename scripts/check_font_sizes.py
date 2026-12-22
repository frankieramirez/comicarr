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

"""CI gate: no new arbitrary font sizes in the frontend.

``DESIGN.md`` names three pixel steps for v2 text: 11px for labels and
metadata, 13px for rows and controls, 15px for section titles. Everything else
is the Tailwind scale (``text-xs``, ``text-sm``, ...) or ``mono-label`` /
``mono-meta``. Nothing enforced that, and the count of arbitrary sizes grew
from 367 to 474 while the guide said it was falling.

* A fractional size (``text-[12.5px]``) always fails. None are left.
* Any other size off the three steps is counted per file against ``BASELINE``,
  which only ever shrinks.

Contributor-facing only — no changeset (CLAUDE.md).

Wire-in: ``npm run lint:guards``.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "frontend" / "src"
SCAN_SUFFIXES = {".ts", ".tsx"}

SIZE_RE = re.compile(r"(?<![\w-])text-\[(\d+(?:\.\d+)?)px\]")
STEPS = {"11", "13", "15"}

# Paths are relative to frontend/src. This list only ever shrinks.
BASELINE: dict[str, int] = {
    "components/ErrorBoundary.tsx": 3,
    "components/RouteLoader.tsx": 2,
    "components/activity/timeline/AttentionBand.tsx": 1,
    "components/activity/timeline/TimelineView.tsx": 2,
    "components/ai/ChatActionCard.tsx": 1,
    "components/ai/ChatComposer.tsx": 2,
    "components/ai/ChatExamplePrompts.tsx": 1,
    "components/ai/ChatResultCard.tsx": 1,
    "components/ai/ChatThreadList.tsx": 1,
    "components/import/LibraryScanSection.tsx": 2,
    "components/layout/AppSidebar.tsx": 4,
    "components/layout/CommandPalette.tsx": 6,
    "components/layout/Layout.tsx": 1,
    "components/layout/MobileTabBar.tsx": 1,
    "components/layout/VersionChip.tsx": 10,
    "components/onboarding/OnboardingDialog.tsx": 19,
    "components/releases/IndustryReleasesView.tsx": 1,
    "components/releases/ReleaseReviewSheet.tsx": 5,
    "components/search/SearchResultsGrid.tsx": 1,
    "components/search/SearchResultsTable.tsx": 1,
    "components/series/MangaVolumes.tsx": 4,
    "components/settings/AboutTab.tsx": 1,
    "components/settings/AcquisitionHealthTab.tsx": 23,
    "components/settings/LogsTab.tsx": 2,
    "components/settings/ProviderOrderSettings.tsx": 4,
    "components/settings/ProwlarrSettings.tsx": 2,
    "components/settings/SearchProviderEditor.tsx": 3,
    "components/settings/SearchTab.tsx": 2,
    "components/settings/SettingField.tsx": 2,
    "components/shelf/ShelfSheet.tsx": 3,
    "components/storyarcs/ArcHeader.tsx": 1,
    "components/storyarcs/ArcSearch.tsx": 1,
    "components/ui/EmptyState.tsx": 3,
    "components/ui/FilterField.tsx": 1,
    "components/ui/badge.tsx": 1,
    "components/ui/button.tsx": 2,
    "components/ui/kbd.tsx": 1,
    "components/whats-new/ReleaseNotesList.tsx": 2,
    "components/whats-new/WhatsNewArchive.tsx": 4,
    "components/whats-new/WhatsNewModal.tsx": 5,
    "pages/ActivityPage.tsx": 1,
    "pages/AttentionPage.tsx": 13,
    "pages/IssueDetailPage.tsx": 1,
    "pages/LoginPage.tsx": 6,
    "pages/SeriesDetailPage.tsx": 16,
    "pages/ShelfPage.tsx": 2,
}


def off_scale(text: str) -> list[tuple[int, str]]:
    """``(line, size)`` for every arbitrary size that is not one of the steps."""
    return [
        (lineno, size)
        for lineno, line in enumerate(text.splitlines(), 1)
        for size in SIZE_RE.findall(line)
        if size not in STEPS
    ]


def check(found: dict[str, list[tuple[int, str]]], baseline: dict[str, int]) -> list[str]:
    """One message per problem; empty when the tree matches the baseline."""
    problems = []
    for rel, hits in sorted(found.items()):
        problems += ["%s:%d: text-[%spx] is a fraction of a pixel" % (rel, n, s) for n, s in hits if "." in s]
        allowed = baseline.get(rel, 0)
        if len(hits) > allowed:
            examples = ", ".join("line %d: %spx" % hit for hit in hits[:3])
            problems.append("%s: %d off-scale sizes, baseline %d (%s)" % (rel, len(hits), allowed, examples))
    for rel, allowed in sorted(baseline.items()):
        now = len(found.get(rel, ()))
        if now < allowed:
            problems.append("%s: %d now, baseline says %d; lower it" % (rel, now, allowed))
    return problems


def main() -> int:
    found = {}
    for path in sorted(SRC.rglob("*")):
        if path.suffix in SCAN_SUFFIXES and path.is_file():
            hits = off_scale(path.read_text(encoding="utf-8"))
            if hits:
                found[path.relative_to(SRC).as_posix()] = hits

    problems = check(found, BASELINE)
    if not problems:
        total = sum(len(hits) for hits in found.values())
        print("Font size guard: ok (%d legacy sizes in %d files, none new)" % (total, len(found)))
        return 0
    print("Font sizes off the 11/13/15px steps (see DESIGN.md):", file=sys.stderr)
    for problem in problems:
        print("  " + problem, file=sys.stderr)
    print("Use text-[11px], text-[13px], text-[15px], text-xs or text-sm.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
