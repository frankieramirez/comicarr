#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.


"""Which issues of a series a tool means: by number, and by the state MCP calls them."""

import re

from comicarr.app.mcp.contracts import ContractError

_NUMBER = r"[0-9]+(?:\.[0-9]+)?"
_RANGE = re.compile(r"(%s)\s*(?:-|\u2013|to)\s*(%s)" % (_NUMBER, _NUMBER))

# What set_issues_status replaces. An issue in any other state is here, on its way, or was decided on.
SETTABLE_STATUSES = ("Wanted", "Skipped")


def issue_state(row):
    """The state of a projected issue, with Wanted for every issue marked Wanted.

    ``displayState`` says so only when the operator marked it. One that Comicarr marked reads
    Missing there, or Skipped until it is out.
    """
    if row["missing"] and row["monitored"] and row["legacyStatus"] == "Wanted":
        return "Wanted"
    return row["displayState"]


def is_settable(row):
    return bool(row["missing"] and row["legacyStatus"] in SETTABLE_STATUSES and issue_state(row) in SETTABLE_STATUSES)


def _value(number):
    return float(number) if re.fullmatch(_NUMBER, number) else None


class NumberSelection:
    """Issue numbers named by text such as ``1-20, 25``. A range holds whole and decimal numbers only."""

    def __init__(self, text):
        self._names, self._ranges = [], []
        for part in filter(None, (piece.strip().lstrip("#").strip() for piece in text.split(","))):
            found = _RANGE.fullmatch(part)
            if not found:
                self._names.append(part)
                continue
            first, last = float(found[1]), float(found[2])
            if first > last:
                raise ContractError("invalid_argument", "The range %s ends before it starts." % part)
            self._ranges.append((first, last))
        if not self._names and not self._ranges:
            raise ContractError("invalid_argument", "numbers takes issue numbers and ranges, such as 1-20, 25.")
        self._texts = {name.lower() for name in self._names}
        self._values = {_value(name) for name in self._names} - {None}

    def matches(self, row):
        number = str(row.get("number") or "").strip()
        value = _value(number)
        if value is None:
            return number.lower() in self._texts
        return value in self._values or any(first <= value <= last for first, last in self._ranges)

    def unknown(self, rows):
        """The single numbers that none of ``rows`` has."""
        numbers = [str(row.get("number") or "").strip() for row in rows]
        texts, values = {number.lower() for number in numbers}, {_value(number) for number in numbers} - {None}
        return [name for name in self._names if name.lower() not in texts and _value(name) not in values]
