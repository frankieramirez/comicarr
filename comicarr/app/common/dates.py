#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Date/time utilities extracted from helpers.py.

Pure functions — no comicarr imports, no side effects.
"""

import datetime
import os
import time
from datetime import date, timedelta


def today():
    """Return today's date as ISO format string (YYYY-MM-DD)."""
    return datetime.date.isoformat(datetime.date.today())


def current_week(today=None):
    """Return the Sunday-based week and its year that ``today`` is in, as two strings.

    The days before the first Sunday of a year belong to the last week of the year before.
    """
    today = today or datetime.date.today()
    if today.strftime("%U") == "00":
        weekday = 0 if today.isoweekday() == 7 else today.isoweekday()
        sunday = today - datetime.timedelta(days=weekday)
        return sunday.strftime("%U"), sunday.strftime("%Y")

    return today.strftime("%U"), today.strftime("%Y")


def now(format_string=None):
    """Return current datetime as formatted string."""
    if format_string is None:
        format_string = "%Y-%m-%d %H:%M:%S"
    return datetime.datetime.now().strftime(format_string)


def utctimestamp():
    """Return current UTC timestamp as float."""
    return time.time()


def normalize_utc_datetime(value, legacy_naive_timezone=datetime.timezone.utc):
    """Return ``value`` as an aware UTC datetime.

    APScheduler 3 returns aware values while the legacy scheduler persistence
    path stored naive datetimes that were intended to be UTC. Treating both
    forms explicitly avoids aware/naive subtraction errors and preserves the
    historical interpretation of existing rows.
    """
    if not isinstance(value, datetime.datetime):
        raise TypeError("expected a datetime value")
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=legacy_naive_timezone)
    return value.astimezone(datetime.timezone.utc)


def utc_date_to_local(run_time):
    """Convert an aware or legacy-naive UTC datetime to aware local time."""
    return normalize_utc_datetime(run_time).astimezone()


def with_utc_offset(value):
    """Return a stored server time with its UTC offset added, such as ``2026-07-10 12:00:00+00:00``.

    The journal, the download queue and the history store server-local text. A browser
    reads such text as its own local time, so a download that had just failed was "in 8
    hours" in Los Angeles. The stored text stays as the start of the result, for clients
    that cut or compare it. A date without a time, or text that is no time, is unchanged.
    """
    if not isinstance(value, str) or len(value.strip()) <= 10:
        return value
    try:
        parsed = datetime.datetime.fromisoformat(value.strip())
        return value if parsed.tzinfo else parsed.astimezone().isoformat(" ")
    except (ValueError, OverflowError, OSError):
        return value


def convert_milliseconds(ms):
    """Convert milliseconds to HH:MM:SS or MM:SS string."""
    return convert_seconds(ms / 1000)


def convert_seconds(s):
    """Format elapsed time without wrapping at midnight."""
    minutes, seconds = divmod(int(abs(s)), 60)
    hours, minutes = divmod(minutes, 60)
    sign = "-" if s < 0 else ""
    clock = f"{minutes:02}:{seconds:02}"
    return f"{sign}{hours:02}:{clock}" if hours else sign + clock


def fullmonth(monthno):
    """Convert a month number to its full name (e.g., 1 -> 'January')."""
    basmonths = {
        "1": "January",
        "2": "February",
        "3": "March",
        "4": "April",
        "5": "May",
        "6": "June",
        "7": "July",
        "8": "August",
        "9": "September",
        "10": "October",
        "11": "November",
        "12": "December",
    }

    monthconv = None

    for numbs in basmonths:
        if int(numbs) == int(monthno):
            monthconv = basmonths[numbs]

    return monthconv


def humanize_time(amount, units="seconds"):
    """Convert a time amount to a human-readable string."""

    def process_time(amount, units):

        INTERVALS = [
            1,
            60,
            60 * 60,
            60 * 60 * 24,
            60 * 60 * 24 * 7,
            60 * 60 * 24 * 7 * 4,
            60 * 60 * 24 * 7 * 4 * 12,
            60 * 60 * 24 * 7 * 4 * 12 * 100,
            60 * 60 * 24 * 7 * 4 * 12 * 100 * 10,
        ]
        NAMES = [
            ("second", "seconds"),
            ("minute", "minutes"),
            ("hour", "hours"),
            ("day", "days"),
            ("week", "weeks"),
            ("month", "months"),
            ("year", "years"),
            ("century", "centuries"),
            ("millennium", "millennia"),
        ]

        result = []

        unit = [a[1] for a in NAMES].index(units)
        amount = amount * INTERVALS[unit]

        for i in range(len(NAMES) - 1, -1, -1):
            a = amount // INTERVALS[i]
            if a > 0:
                result.append((a, NAMES[i][1 % a]))
                amount -= a * INTERVALS[i]

        return result

    rd = process_time(int(amount), units)
    cont = 0
    for u in rd:
        if u[0] > 0:
            cont += 1

    buf = ""
    i = 0
    for u in rd:
        if u[0] > 0:
            buf += "%d %s" % (u[0], u[1])
            cont -= 1

        if i < (len(rd) - 1):
            if cont > 1:
                buf += ", "
            else:
                buf += " and "

        i += 1

    return buf


def weekly_info(
    week=None,
    year=None,
    current=None,
    weekfolder_loc=None,
    destination_dir=None,
    weekfolder_format=None,
    sched_weekly_last=None,
):
    """Calculate week start/end dates and navigation info.

    Takes config values as parameters to stay free of global state.
    The wrapper in app/common/configured.py passes in the comicarr globals.
    """
    todaydate = datetime.datetime.today()
    if todaydate.year == 2025:
        current_weeknumber = todaydate.isocalendar()[1]
    else:
        current_weeknumber = int(todaydate.strftime("%U"))
    if current is not None:
        c_weeknumber = int(current[: current.find("-")])
        c_weekyear = int(current[current.find("-") + 1 :])
    else:
        c_weeknumber = week
        c_weekyear = year

    if week:
        weeknumber = int(week)
        year = int(year)
    else:
        weeknumber = current_weeknumber
        year = int(todaydate.strftime("%Y"))
        if weeknumber == 0:
            # Releases counts these days to the last week of the year before. An issue is stored
            # in one week only, so a week of their own took the issues off that page.
            weeknumber, year = (int(value) for value in current_week(todaydate.date()))
            current_weeknumber = weeknumber

    if all([weeknumber == 52, c_weeknumber == 51, c_weekyear == 2018]):
        weeknumber = 0
        year = 2019
    elif all([weeknumber == 52, c_weeknumber == 0, c_weekyear == 2019]):
        weeknumber = 51
        year = 2018

    if all([weeknumber == 52, c_weeknumber == 51, c_weekyear == 2019]) or all([weeknumber == "52", year == "2019"]):
        weeknumber = 0
        year = 2020
    elif all([weeknumber == 52, c_weeknumber == 0, c_weekyear == 2020]):
        weeknumber = 51
        year = 2019

    if all([int(weeknumber) == 0, int(year) == 2021]) or all([int(weeknumber) == 52, int(year) == 2020]):
        weeknumber = 52
        year = 2020

    if all([int(weeknumber) == 0, int(year) == 2022]) or all([int(weeknumber) == 52, int(year) == 2021]):
        weeknumber = 52
        year = 2021

    if all([weeknumber == 52, c_weeknumber == 51, c_weekyear == 2024]) or all([weeknumber == "52", year == "2024"]):
        weeknumber = 1
        year = 2025
    elif any([weeknumber == 52, weeknumber == 0]) and all([c_weeknumber == 1, c_weekyear == 2025]):
        weeknumber = 51
        year = 2024

    startofyear = date(year, 1, 1)
    week0 = startofyear - timedelta(days=startofyear.isoweekday())
    stweek = datetime.datetime.strptime(week0.strftime("%Y-%m-%d"), "%Y-%m-%d")
    if year == 2025:
        startweek = stweek + timedelta(weeks=weeknumber - 1)
    else:
        startweek = stweek + timedelta(weeks=weeknumber)

    midweek = startweek + timedelta(days=3)
    endweek = startweek + timedelta(days=6)

    if all([weeknumber == 1, year == 2021]):
        prev_week = 52
        prev_year = 2020
    elif all([weeknumber == 0, year == 2025]):
        prev_week = 51
        prev_year = 2024
    else:
        prev_week = int(weeknumber) - 1
        prev_year = year
        if prev_week < 1:
            prev_week, prev_year = (int(value) for value in current_week(startweek.date() - timedelta(days=7)))

    next_week = int(weeknumber) + 1
    next_year = year
    if next_week > 52:
        next_year = int(year) + 1
        if all([weeknumber == 52, year == 2020]):
            next_week = "1"
        elif all([weeknumber == 52, year == 2021]):
            next_week = "1"
        else:
            next_week = datetime.date(int(next_year), 1, 1).strftime("%U")

    date_fmt = "%B %d, %Y"
    try:
        con_startweek = "" + startweek.strftime(date_fmt)
        con_endweek = "" + endweek.strftime(date_fmt)
    except Exception:
        con_startweek = "" + startweek.strftime(date_fmt)
        con_endweek = "" + endweek.strftime(date_fmt)

    if weekfolder_loc is not None:
        weekdst = weekfolder_loc
    else:
        weekdst = destination_dir

    if sched_weekly_last is not None:
        weekly_stamp = datetime.datetime.fromtimestamp(sched_weekly_last)
        weekly_last = weekly_stamp.replace(microsecond=0)
    else:
        weekly_last = "None"

    weekinfo = {
        "weeknumber": weeknumber,
        "startweek": con_startweek,
        "midweek": midweek.strftime("%Y-%m-%d"),
        "endweek": con_endweek,
        "year": year,
        "prev_weeknumber": prev_week,
        "prev_year": prev_year,
        "next_weeknumber": next_week,
        "next_year": next_year,
        "current_weeknumber": current_weeknumber,
        "last_update": weekly_last,
    }

    if weekdst is not None:
        if weekfolder_format == 0:
            weekn = weeknumber
            if len(str(weekn)) == 1:
                weekn = "%s%s" % ("0", str(weekn))
            weekfold = os.path.join(weekdst, "%s-%s" % (weekinfo["year"], weekn))
        else:
            weekfold = os.path.join(weekdst, str(str(weekinfo["midweek"])))
    else:
        weekfold = None

    weekinfo["week_folder"] = weekfold

    return weekinfo
