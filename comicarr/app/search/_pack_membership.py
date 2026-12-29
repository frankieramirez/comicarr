#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Private library lookup and legacy queue claims for release evaluation."""

import re

from comicarr.app.common import series_kind
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import comics, issues
from comicarr.app.manga.ledger import is_volume_target, volume_numbers_match


def _pack_row_matches(row, int_iss, iss_item, kind):
    """Decide whether one issues-table row belongs to a pack range entry.

    A volume pack (e.g. ``v01-14``) covers rows by their ``VolumeNumber``
    — including manga chapter rows that belong to a covered volume — but
    must never claim a chapter numbered like a volume (a chapter 7 with
    an unknown volume is not volume 7). Rows without volume metadata
    (TPB/GN-tracked series) fall back to the plain issue-number match.
    Issue/chapter packs symmetrically never claim volume rows.
    """
    volume = row.get("VolumeNumber")
    chapter = row.get("ChapterNumber")
    if kind == "volume":
        if volume not in (None, ""):
            return volume_numbers_match(volume, iss_item)
        if chapter not in (None, ""):
            return False
    elif is_volume_target(chapter, volume):
        return False
    return row["Int_IssueNumber"] == int_iss


def _register_pack_claims(write_valids, valid):
    if valid:
        claims = runtime.current().pack_issueids_dont_queue
        for wv in write_valids:
            # A pack can be grabbed while slower providers still answer. Their packs must not take its claims.
            if claims.get(wv["issueid"]) not in runtime.current().ddl_queued:
                claims[wv["issueid"]] = wv["pack_id"]


def chapter_satisfies(IssueID, volume):
    """Whether a release of one chapter, from ``volume`` or None, can be this item.

    A wanted volume is not the chapter of the same number. And some series
    count their chapters from 1 again in every volume, so a stated volume has
    to be the chapter's own; if the library does not know that, only volume 1
    is let through.
    """
    from sqlalchemy import select

    row = db.select_one(select(issues.c.ChapterNumber, issues.c.VolumeNumber).where(issues.c.IssueID == IssueID)) or {}
    known = row.get("VolumeNumber")
    if is_volume_target(row.get("ChapterNumber"), known):
        return False
    return volume is None or volume_numbers_match(volume, known if known not in (None, "") else "1")


def _row_released_after(row, cutoff_year):
    """True when the row's first usable date is later than cutoff_year.

    A pack whose title span ends in ``cutoff_year`` cannot contain anything
    published after it. Rows with no parseable date (or the 0000-00-00
    sentinel) are not excluded — the pack keeps the benefit of the doubt.
    """
    for field in ("ReleaseDate", "IssueDate", "DigitalDate"):
        value = str(row.get(field) or "")
        if len(value) >= 4 and value[:4].isdigit() and int(value[:4]) > 0:
            return int(value[:4]) > cutoff_year
    return False


_BRACKETED = re.compile(r"[(\[{]([^()\[\]{}]*)")
# "1972-1976", "1972" or the start of "2011-Present".
_YEARS = re.compile(r"\b((?:19|20)\d{2})\b(?:\s*[-–]\s*((?:19|20)\d{2})\b)?")


def _issue_years(store_date, cover_date, digital_date=None):
    """The years a release may give an issue: its year of sale and its cover year.

    Covers are dated ahead, so the two differ around new year. If only one
    date is known, the months next to new year allow the other year too. A
    digital-first issue also has the year of its digital release.
    """
    sold, cover, digital = (
        (int(date[1]), int(date[2])) if date else None
        for date in (
            re.match(r"((?:19|20)\d{2})-(\d{2})", str(date or "")) for date in (store_date, cover_date, digital_date)
        )
    )
    years = {date[0] for date in (sold, cover) if date}
    if cover is None and sold and sold[1] >= 10:
        years.add(sold[0] + 1)
    elif sold is None and cover and cover[1] <= 3:
        years.add(cover[0] - 1)
    if digital and digital[0] < min(years, default=9999):
        years.add(digital[0])
    return years


def is_other_run(title, post_year, ComicID, series_year, store_date, cover_date, digital_date):
    """Whether the years of an issue pack show that it holds another run of the series.

    A pack of this run starts no earlier than the run itself, and its years
    include the wanted issue's. The start is only checked if the start year of
    the series is known, because the first dated issue may be a later one.
    A lone year is taken as the first one. Without a year in the title only a
    span in the post's Year field counts, because a lone year there can be the
    year of the post. A pack without years can't be told apart and gets the
    benefit of the doubt, and so does manga.
    """
    from sqlalchemy import select

    spans = [span for part in _BRACKETED.findall(title) for span in _YEARS.findall(part)]
    spans = spans or [span for span in _YEARS.findall(str(post_year)) if span[1]]
    wanted = _issue_years(store_date, cover_date, digital_date)
    if not spans or not wanted:
        return False
    if series_kind.is_manga(db.select_one(select(comics).where(comics.c.ComicID == ComicID)) or ComicID):
        return False
    first = min(_issue_years(series_year and "%s-06" % series_year, None), default=0)
    if first:
        rows = db.select_all(
            select(issues.c.ReleaseDate, issues.c.IssueDate, issues.c.DigitalDate).where(issues.c.ComicID == ComicID)
        )
        first = min(
            {first}.union(*(_issue_years(row["ReleaseDate"], row["IssueDate"], row["DigitalDate"]) for row in rows))
        )
    return not any(
        int(start) >= first and any(int(start) <= year <= int(end or year) for year in wanted) for start, end in spans
    )


def issue_find_ids(ComicName, ComicID, pack, IssueNumber, pack_id, kind="issue", span_end=None, claim=True):
    from sqlalchemy import select

    from comicarr.app.common.configured import issuedigits

    pack = re.sub(r"\s*-\s*", "-", pack)

    issuelist = db.select_all(select(issues).where(issues.c.ComicID == ComicID))

    if kind == "series":
        try:
            cutoff = int(span_end)
        except (TypeError, ValueError):
            cutoff = None
        Int_IssueNumber = issuedigits(IssueNumber)
        issueinfo = []
        write_valids = []
        valid = False
        for xb in issuelist:
            if xb["Status"] == "Downloaded":
                continue
            if cutoff is not None and _row_released_after(xb, cutoff):
                continue
            if Int_IssueNumber == xb["Int_IssueNumber"]:
                valid = True
            issueinfo.append(
                {
                    "issueid": xb["IssueID"],
                    "int_iss": xb["Int_IssueNumber"],
                    "issuenumber": xb["Issue_Number"],
                }
            )
            write_valids.append({"issueid": xb["IssueID"], "pack_id": pack_id})
        _register_pack_claims(write_valids, valid and claim)
        return {
            "issues": issueinfo,
            "issue_range": [x["issuenumber"] for x in issueinfo],
            "valid": valid,
        }

    if "Annual" not in pack:
        if "," not in pack:
            packlist = pack.split()
        else:
            packlist = [x.strip() for x in pack.split(",")]
        plist = []
        pack_issues = []
        for pl in packlist:
            pl = re.sub("#", "", pl).strip()
            if "-" in pl:
                le_range = list(range(int(pl[: pl.find("-")]), int(pl[pl.find("-") + 1 :]) + 1))
                for x in le_range:
                    if not [y for y in plist if y == x]:
                        plist.append(int(x))
            else:
                if not [x for x in plist if x == int(pl)]:
                    plist.append(int(pl))

        for pi in plist:
            if type(pi) == list:
                for x in pi:
                    pack_issues.append(x)
            else:
                pack_issues.append(pi)
        pack_issues.sort()
    else:
        tmp_pack = re.sub("[annual/annuals/+]", "", pack.lower()).strip()
        pack_issues_numbers = re.findall(r"\d+", tmp_pack)
        pack_issues = list(range(int(pack_issues_numbers[0]), int(pack_issues_numbers[1]) + 1))

    iss = {}
    issueinfo = []
    write_valids = []

    Int_IssueNumber = issuedigits(IssueNumber)
    valid = False
    for iss_item in pack_issues:
        int_iss = issuedigits(str(iss_item))
        for xb in issuelist:
            if xb["Status"] != "Downloaded":
                if _pack_row_matches(xb, int_iss, iss_item, kind):
                    if Int_IssueNumber == xb["Int_IssueNumber"]:
                        valid = True
                    issueinfo.append({"issueid": xb["IssueID"], "int_iss": int_iss, "issuenumber": xb["Issue_Number"]})
                    write_valids.append({"issueid": xb["IssueID"], "pack_id": pack_id})
                    if kind != "volume":
                        break

    _register_pack_claims(write_valids, valid and claim)

    iss["issues"] = issueinfo

    if len(iss["issues"]) == len(pack_issues):
        logger.fdebug(
            "[PACK-MEMBERSHIP] Complete issue count of %s issues are available within this pack for %s"
            % (len(pack_issues), ComicName)
        )

    iss["issue_range"] = pack_issues
    iss["valid"] = valid
    return iss
