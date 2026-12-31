#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Titles that release and file names write in plain letters: "Asterix" for "Ast\u00e9rix".

A name is only given the spelling of a series when the library has nothing of
exactly that name and one title differs from it in accents alone. With both
"Pok\u00e9mon" and "Pokemon" in the library, each name keeps to its own series.
"""

import re
import unicodedata
from functools import cached_property

from sqlalchemy import select

from comicarr.app.common.series_names import dynamic_series_key
from comicarr.app.core import db
from comicarr.app.core.tables import comics

_LETTERS = {
    "\u00df": "ss",
    "\u1e9e": "SS",
    "\u00e6": "ae",
    "\u00c6": "Ae",
    "\u0153": "oe",
    "\u0152": "Oe",
    "\u00f8": "o",
    "\u00d8": "O",
    "\u0142": "l",
    "\u0141": "L",
    "\u0111": "d",
    "\u0110": "D",
    "\u00f0": "d",
    "\u00d0": "D",
    "\u00fe": "th",
    "\u00de": "Th",
    "\u0131": "i",
    "\u2018": "'",
    "\u2026": " ",
}
_ANNUAL = re.compile(r"\b(?:annual|special)\b", re.I)


def plain_letters(title):
    """``title`` without accents on Latin letters. Japanese and the like stay as they are."""

    def plain(letter):
        base = unicodedata.normalize("NFD", letter)[0]
        return _LETTERS.get(letter) or (base if base.isascii() and base.isalpha() else letter)

    return "".join(map(plain, unicodedata.normalize("NFC", title)))


def _plain_key(title):
    return dynamic_series_key(plain_letters(title))


def _forms(name):
    """``name``, and the name of the series when it is that of an annual, each with the word for it."""
    yield name, ""
    annual = _ANNUAL.search(name)
    if annual:
        yield _ANNUAL.sub("", name), " " + annual[0]


def series_titles(name, alternates):
    """The title of a series and its alternate names."""
    titles = [name, *(alternate.partition("!!")[0] for alternate in (alternates or "").split("##"))]
    return [title for title in titles if title and title != "None"]


class LibrarySpelling:
    """Reads the titles of the library once, and only if a name needs them."""

    @cached_property
    def _titles(self):
        """The titles and alternate names, by the plain key and then by the key that files are matched by."""
        titles = {}
        for row in db.select_all(select(comics.c.ComicName, comics.c.AlternateSearch)):
            for title in series_titles(row["ComicName"], row["AlternateSearch"]):
                key = dynamic_series_key(title)
                titles.setdefault(key if title.isascii() else _plain_key(title), {})[key] = title
        return titles

    def of(self, parsed, titles=None):
        """``parsed``, a name that FileChecker read, with its series as the library spells it.

        With ``titles`` only when the series is one of them.
        """
        names = {field: parsed[field] for field in ("series_name", "alt_series") if parsed.get(field)}
        forms = [form for name in names.values() for form, _word in _forms(name)]
        if titles is not None:
            if all(map(str.isascii, [*forms, *titles])):
                return parsed
            keys = set(map(dynamic_series_key, titles))
            if keys.intersection(map(dynamic_series_key, forms)):
                return parsed
            if not set(map(_plain_key, titles)).intersection(map(_plain_key, forms)):
                return parsed
        found = {}
        for form in forms:
            same = self._titles.get(_plain_key(form), {})
            if dynamic_series_key(form) in same:
                return parsed
            found.update(same)
        if len(found) != 1:
            return parsed
        ((key, title),) = found.items()
        if titles is not None and key not in keys:
            return parsed
        spelled = {
            field: next((title + word for form, word in _forms(name) if _plain_key(form) == _plain_key(title)), name)
            for field, name in names.items()
        }
        if "series_name" in spelled:
            spelled["series_name_decoded"] = spelled["series_name"]
        return {**parsed, **spelled}
