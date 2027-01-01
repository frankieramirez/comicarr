#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Whether two entries of ComicVine are one issue: one that it lists twice, or has made again under a new id.

Some series really have two issues with one number: a weekly starts at 1 each year, and a mail-away or
a preview can share a number. So everything must fit, or the two are treated as two issues.
"""

import datetime

# Two entries of one issue may give the day it is sold in two countries. A weekly has seven days between two issues.
DAYS_APART = 3

OWNED = ("Downloaded", "Archived")
ON_ITS_WAY = ("Snatched", "Reserved")
TURNED_DOWN = ("Skipped", "Ignored")

# ``comics.cv_removed`` of a series that ComicVine took most issues out of, or all. A person was told of it then.
# 1 is a series that gave way to another one.
MOST_TAKEN_OUT, ALL_TAKEN_OUT = 3, 4
# The mark of Mylar3 for a series that stays though ComicVine removed it. Post-processing reads it.
STAYS = 2


def _number(row):
    return str(row["Issue_Number"] or "").strip().lower()


def _title(row):
    title = "".join(char for char in str(row["IssueName"] or "").lower() if char.isalnum())
    return "" if title == "none" else title


def _days_apart(one, other):
    """By the day in the shops, and by the cover date when an entry does not give that day."""
    for field in ("ReleaseDate", "IssueDate"):
        try:
            days = [datetime.datetime.strptime(str(row[field]), "%Y-%m-%d") for row in (one, other)]
        except ValueError:
            continue
        return abs((days[0] - days[1]).days)
    return None


def _same(one, other):
    """Two entries with one number. With a title at one of them only, the day must be the same."""
    titles = {_title(one), _title(other)}
    apart = _days_apart(one, other)
    if apart is None or len(titles - {""}) > 1:
        return False
    return apart <= (DAYS_APART if len(titles) == 1 else 0)


def _by_number(rows):
    """The rows of each number, per volume: an annual is stored with its series, but has a volume of its own."""
    found = {}
    for row in rows:
        if _number(row):
            found.setdefault((row.get("ReleaseComicID"), _number(row)), []).append(row)
    return found


def _person_chose(row):
    return str(row["AcquisitionIntent"] or "policy").lower() != "policy" or row["Status"] == "Ignored"


def has_or_chose(row):
    """Whether a person has this issue, waits for its download, or decided about it."""
    return row["Status"] in (*OWNED, *ON_ITS_WAY) or _person_chose(row)


def turned_down(row):
    return row["Status"] in TURNED_DOWN and _person_chose(row)


def _taken_over(gone, known):
    """What the issue ``gone`` leaves to its new entry, or None. ``known`` is that entry if it was stored before."""
    waited = ON_ITS_WAY if known is None else (*ON_ITS_WAY, "Failed")
    status = "Wanted" if gone["Status"] in waited else gone["Status"]
    if status not in (*OWNED, "Wanted") and not turned_down(gone):
        return None
    if known is not None:
        # The rest was decided for the new entry itself, by a person, a download or the pull list.
        undecided = ("Skipped", "Wanted") if status in OWNED else ("Skipped",)
        if _person_chose(known) or known["Status"] not in undecided:
            return None
    # A download on its way knows the old id only, and the new one would stay Snatched for ever.
    return {**{field: gone[field] for field in ("AcquisitionIntent", "Location", "ComicSize")}, "Status": status}


def under_new_ids(stored, listed):
    """``stored``, the issues before a refresh, with the new id of each one that ComicVine has made again.

    That is an issue whose id is gone, when its number stood for it alone and stands for one entry in ``listed`` now.
    The new entry may have been stored already, as a double or by the pull list.
    """
    ids, known_ids = {row["IssueID"] for row in listed}, {row["IssueID"] for row in stored}
    before, moved = _by_number(stored), {}
    for key, entries in _by_number(listed).items():
        new_id = entries[0]["IssueID"]
        gone = [row for row in before.get(key, ()) if row["IssueID"] not in ids]
        known = [row for row in before.get(key, ()) if row["IssueID"] == new_id]
        if len(entries) != 1 or len(gone) != 1 or not _same(gone[0], (known or entries)[0]):
            continue
        if len(before[key]) != 1 + len(known) or bool(known) != (new_id in known_ids):
            continue  # An entry that is still listed had this number, or this one had another.
        state = _taken_over(gone[0], known[0] if known else None)
        if state is not None:
            moved[new_id] = {**(known or gone)[0], **state, "IssueID": new_id}
            moved[gone[0]["IssueID"]] = None
    return [row for row in stored if row["IssueID"] not in moved] + [row for row in moved.values() if row]


def doubled_ids(rows):
    """The issues of a series that nobody decided about, and that are a second entry of one it has or waits for.

    A search asks for a number and a year, so it would bring the same comic again.
    """
    doubled = set()
    for entries in _by_number(rows).values():
        known = [row for row in entries if row["Status"] in (*OWNED, *ON_ITS_WAY, "Wanted") or turned_down(row)]
        other = [row for row in entries if row["Status"] in (None, "Skipped") and not _person_chose(row)]
        if len(entries) == 2 and len(known) == len(other) == 1 and _same(*entries):
            doubled.add(other[0]["IssueID"])
    return doubled


def taken_out(stored, listed, again=False):
    """The issues a person has or wants that ComicVine no longer lists, if they are most of those of the series.

    One wrong entry that goes is not most. ``again`` is for a series that lost most of them in an earlier
    refresh: what it kept then stays, also when the series has grown since. An issue that a person turned
    down stays the first time only. The volume it moved to can take it over until then, and turning an issue
    down is how to let go of one that ComicVine was right to remove.
    """
    ids, numbers = {row["IssueID"] for row in listed}, set(_by_number(listed))
    mine = [row for row in stored if has_or_chose(row)]
    gone = [
        row for row in mine if row["IssueID"] not in ids and (row.get("ReleaseComicID"), _number(row)) not in numbers
    ]
    kept = [row for row in gone if not turned_down(row)]
    if again:
        return kept
    return gone if len(kept) > 1 and 2 * len(kept) > sum(not turned_down(row) for row in mine) else []
