#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""What automatic search should enqueue for a manga Series."""

import re
from decimal import Decimal, InvalidOperation

from comicarr.app.common import series_kind
from comicarr.app.manga.ledger import last_released_volume, normalize_volume_number

MONITOR_MODES = frozenset({"blended", "volumes", "chapters"})
DEFAULT_MONITOR_MODE = "blended"


def normalize_monitor_mode(value):
    if value is None:
        return DEFAULT_MONITOR_MODE
    mode = str(value).strip().lower()
    return mode if mode in MONITOR_MODES else DEFAULT_MONITOR_MODE


def comicvine_volume_series(series):
    """Whether the issues of this series are volumes: ComicVine manga monitored by volumes.

    A One-Shot is released under its bare title, with no volume to look for.
    """
    return bool(
        series
        and series_kind.is_manga(series)
        and series_kind.provider_of(series) is series_kind.SeriesProvider.COMICVINE
        and normalize_monitor_mode(series.get("MonitorMode")) == "volumes"
        and (series.get("Corrected_Type") or series.get("Type")) != "One-Shot"
    )


def comicvine_volume_number(series, issue):
    """The volume a ComicVine manga issue row stands for, or None.

    ComicVine lists a licensed manga's English volumes as the series' issues:
    the volume is in Issue_Number, and VolumeNumber and ChapterNumber are
    empty. A row numbered "5.5" is not one: it stays an issue.
    """
    if not issue or not comicvine_volume_series(series):
        return None
    if any(normalize_volume_number(issue.get(column)) is not None for column in ("ChapterNumber", "VolumeNumber")):
        return None
    number = str(issue.get("Issue_Number") or "").strip()
    return normalize_volume_number(number) if re.fullmatch(r"[0-9]+", number) else None


def blended_search_targets(
    volumes,
    chapters,
    *,
    owned_volumes=None,
    covered_chapter_ids=None,
    owned_chapter_ids=None,
    mode="blended",
):
    """Return the missing volumes and/or chapters to search.

    blended (default): unowned released volumes + unowned/uncovered chapters
    beyond the last released volume.
    volumes: only missing released volumes.
    chapters: only missing chapters (not covered-by-volume).
    """
    mode = normalize_monitor_mode(mode)
    owned_vols = {normalize_volume_number(item) for item in (owned_volumes or ())}
    owned_vols.discard(None)
    covered = set(covered_chapter_ids or ())
    owned_chs = set(owned_chapter_ids or ())
    last = last_released_volume(volumes)
    last_n = _as_float(last)

    missing_volumes = []
    for volume in volumes or ():
        number = normalize_volume_number(volume.get("VolumeNumber") if isinstance(volume, dict) else volume)
        if number is None or number in owned_vols:
            continue
        missing_volumes.append({"kind": "volume", "number": number})

    missing_chapters = []
    beyond_chapters = []
    for chapter in chapters or ():
        identity = chapter.get("id") or chapter.get("IssueID")
        if identity in owned_chs or identity in covered:
            continue
        volume_n = _as_float(normalize_volume_number(chapter.get("VolumeNumber") or chapter.get("volumeNumber")))
        item = {
            "kind": "chapter",
            "id": identity,
            "number": chapter.get("chapterNumber") or chapter.get("ChapterNumber"),
        }
        missing_chapters.append(item)
        if last_n is None or volume_n is None or volume_n > last_n:
            beyond_chapters.append(item)

    if mode == "volumes":
        return missing_volumes
    if mode == "chapters":
        return missing_chapters
    return missing_volumes + beyond_chapters


def search_terms_for_target(series_name, target):
    """Volume targets search vNN and vol NN; chapter targets search cNNN — never both."""
    if not series_name or not target:
        return []
    name = series_name.strip()
    if target.get("kind") == "volume":
        padded = _pad_volume(target.get("number"))
        return ["%s v%s" % (name, padded), "%s vol %s" % (name, padded)] if padded else []
    padded = _pad_chapter(target.get("number"))
    if not padded:
        return []
    return ["%s c%s" % (name, padded), "%s chapter %s" % (name, padded)]


def booktype_bypasses_format_gates(booktype):
    """Manga is not TPB/HC/GN; it must not be rejected by those gates."""
    return str(booktype or "").strip().lower() == "manga"


_OWNED_STATUSES = frozenset({"Downloaded", "Snatched", "Archived", "Have", "Reserved"})
# Volumes no search looks for: owned or grabbed ones, and those the operator does not want.
_SETTLED_VOLUME_STATUSES = _OWNED_STATUSES | {"Ignored"}
_COVERED_STATUSES = frozenset({"Covered"})
_PLACED_VOLUME_STATUSES = frozenset({"Downloaded", "Archived"})


def classify_series_issues(issues, volume_states=None):
    """Split a series issue list into ledger rows and ownership sets.

    ``volume_states`` is ``{volume number: status}`` from ``manga_volumes``;
    a grabbed or downloaded volume is owned as a volume (#1278).
    """
    volumes = []
    seen_volumes = set()
    chapters = []
    owned_volumes = set()
    owned_chapter_ids = set()
    covered_chapter_ids = set()
    for issue in issues or ():
        volume = normalize_volume_number(issue.get("VolumeNumber"))
        if volume is not None and volume not in seen_volumes:
            seen_volumes.add(volume)
            volumes.append({"VolumeNumber": volume})
        identity = issue.get("IssueID") or issue.get("id")
        chapter_number = issue.get("ChapterNumber") if issue.get("ChapterNumber") not in (None, "") else None
        status = issue.get("Status")
        item = {
            "id": identity,
            "IssueID": identity,
            "chapterNumber": chapter_number or issue.get("Issue_Number"),
            "VolumeNumber": volume,
            "Status": status,
        }
        if chapter_number is not None:
            chapters.append(item)
            if status in _OWNED_STATUSES:
                owned_chapter_ids.add(identity)
            if status in _COVERED_STATUSES:
                covered_chapter_ids.add(identity)
        elif volume is not None and status in _OWNED_STATUSES:
            owned_volumes.add(volume)
    for number, status in (volume_states or {}).items():
        volume = normalize_volume_number(number)
        if volume is not None and status in _SETTLED_VOLUME_STATUSES:
            owned_volumes.add(volume)
    # A volume whose file is here covers its chapters, so chapter-mode
    # searches skip them too. A Snatched volume covers nothing yet.
    placed = {
        normalize_volume_number(number)
        for number, status in (volume_states or {}).items()
        if status in _PLACED_VOLUME_STATUSES
    }
    placed.discard(None)
    for chapter in chapters:
        if chapter["VolumeNumber"] in placed:
            covered_chapter_ids.add(chapter["id"])
    return {
        "volumes": volumes,
        "chapters": chapters,
        "owned_volumes": owned_volumes,
        "owned_chapter_ids": owned_chapter_ids,
        "covered_chapter_ids": covered_chapter_ids,
    }


def search_plan_for_series(series, issues, volume_states=None):
    """Blended-frontier search targets for one series' issue list.

    ``volume_states`` is the series' recorded ``manga_volumes``: the rows
    themselves (with any operator-set end chapter), or the older
    ``{volume number: status}`` map. The caller reads it with the issues.

    Each chapter is filed under the volume its number falls in
    (``coverage.volume_ranges``, estimates included) before the frontier is
    worked out, so search and the series page agree: a chapter inside an
    owned volume is skipped, a chapter inside any released volume is left to
    that volume in blended mode, and every volume up to the highest known
    one is a target.

    ComicVine rows that are volumes themselves are the plan: each Wanted one
    is a volume target that keeps its issue id.
    """
    from comicarr.app.manga import coverage

    if isinstance(volume_states, dict):
        rows = [{"VolumeNumber": number, "Status": status} for number, status in volume_states.items()]
    else:
        rows = list(volume_states or ())
    volume_issues = [(comicvine_volume_number(series, issue), issue) for issue in issues or ()]
    if any(number is not None for number, _issue in volume_issues):
        owned = {
            normalize_volume_number(row["VolumeNumber"])
            for row in rows
            if row.get("Status") in _SETTLED_VOLUME_STATUSES
        }
        return [
            {"kind": "volume", "id": issue.get("IssueID"), "number": number}
            for number, issue in volume_issues
            if number is not None and number not in owned and issue.get("Status") == "Wanted"
        ]
    ranges = coverage.volume_ranges(issues, rows)
    holding = {identity: volume for volume, entry in ranges.items() for identity in entry["chapters"]}
    filed = [
        {**issue, "VolumeNumber": holding.get(issue.get("IssueID") or issue.get("id"), issue.get("VolumeNumber"))}
        for issue in issues or ()
    ]
    classified = classify_series_issues(filed, {row["VolumeNumber"]: row.get("Status") for row in rows})
    return blended_search_targets(
        [{"VolumeNumber": number} for number in ranges] or classified["volumes"],
        classified["chapters"],
        owned_volumes=classified["owned_volumes"],
        covered_chapter_ids=classified["covered_chapter_ids"],
        owned_chapter_ids=classified["owned_chapter_ids"],
        mode=normalize_monitor_mode((series or {}).get("MonitorMode")),
    )


def _pad_number(number, width):
    """Zero-pad a volume or chapter number, keeping its fraction EXACTLY.

    Half instalments are real ("v01.5", "c001.5"), and truncating one searches
    the wrong book -- the exact comparison in _pack_row_matches then rejects
    the 1 it got against the 1.5 it wanted, so the row can never snatch.

    The fraction is carried as text rather than through float arithmetic.
    `round(value % 1, 1)` keeps only ONE fractional digit, so it silently
    rewrote the number it was meant to preserve: 1.25 searched "v01.2" and
    1.75 searched "v01.8" -- not a truncation of the wanted volume but a
    DIFFERENT one, which the same exact comparison then rejects.

    A non-numeric value is returned as given: some series number instalments
    in ways no padding rule can improve on, and inventing one would be worse
    than leaving it alone.
    """
    if number in (None, ""):
        return None
    text = str(number).strip()
    try:
        value = Decimal(text)
    except (InvalidOperation, TypeError, ValueError):
        return text
    if value == value.to_integral_value():
        return "%0*d" % (width, int(value))
    whole, _, fraction = format(value, "f").partition(".")
    return "%0*d.%s" % (width, int(whole), fraction)


def _pad_volume(number):
    return _pad_number(number, 2)


def _pad_chapter(number):
    return _pad_number(number, 3)


def _as_float(value):
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
