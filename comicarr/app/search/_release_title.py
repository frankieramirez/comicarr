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

"""Read the release-title shapes the filename parser cannot.

Everything here is anchored on the series being searched for: a prefix is
only dropped when the series name follows it. It must also look like a prefix,
because "1602 Witch Hunter Angela" and "Marvel Two-in-One" are series of their
own.
"""

import html
import re

_SEPARATOR = r"[\s._-]+"

# "059 - ", "059 " or a cover month such as "199603 ".
_READING_ORDER = r"(?:\d{2,4}\s+-\s+|(?:0\d{1,4}|(?:19|20)\d{2}(?:0[1-9]|1[0-2]))[\s._-]+)"

# Publishers seen in front of a series name ("Marvel-Scarlet.Witch...").
_PUBLISHERS = (
    "marvel",
    "dc",
    "image",
    "idw",
    "dark horse",
    "boom",
    "dynamite",
    "valiant",
    "oni press",
    "titan",
    "vertigo",
)

# A bare "webrip" is not in this list on purpose: comic scans are often
# labelled "(Webrip)". It counts as video only next to a video resolution.
_VIDEO = re.compile(
    r"(?<![a-z0-9])(?:"
    r"web[-. ]?dl|blu[-. ]?ray|bd[-. ]?rip|br[-. ]?rip|dvd[-. ]?rip|hdtv|[xh][-. ]?26[45]"
    r"|(?:sd|hd|uhd|\d{3,4}p)[-. ]web[-. ]?rip"
    r"|web[-. ]?rip[-. ](?:sd|hd|uhd|\d{3,4}p)"
    r")(?![a-z0-9])",
    re.IGNORECASE,
)

# How groups on Usenet close the name of a comic: "HYBRID.COMIC.eBook-GRP". A novel says neither
# "comic" nor "manga" there, or names a format that holds text.
_COMIC_EBOOK = re.compile(
    r"(?<![^\W_])(?:comics?|manga)[\s._-]+(?:(?:digital|retail|hybrid)[\s._-]+)*ebook(?![^\W_])", re.IGNORECASE
)
_NOVEL = re.compile(r"(?<![^\W_])(?:epub|mobi|azw3?|novels?)(?![^\W_])", re.IGNORECASE)

# What is left of "&amp;" when an indexer drops the "&" or escapes it twice.
_LOST_AMPERSAND = re.compile(r"(?<!\w)&?amp;", re.IGNORECASE)

# The languages a release name states, with the short forms used in a tag, by the first half of their MangaDex code.
_LANGUAGES = {
    "ar": ("arabic",),
    "cs": ("czech",),
    "da": ("danish",),
    "de": ("german", "deutsch", "de", "ger", "deu"),
    "el": ("greek",),
    "es": ("spanish", "espanol", "espa\u00f1ol", "castellano", "es", "esp", "spa"),
    "fi": ("finnish",),
    "fr": ("french", "francais", "fran\u00e7ais", "vf", "fr", "fra"),
    "hu": ("hungarian",),
    "id": ("indonesian",),
    "it": ("italian", "italiano", "it", "ita"),
    "ja": ("japanese", "raw", "raws", "jp", "jpn"),
    "ko": ("korean", "kor"),
    "nl": ("dutch", "nederlands", "nl"),
    "no": ("norwegian",),
    "pl": ("polish", "polski", "pl", "pol"),
    "pt": ("portuguese", "portugues", "portugu\u00eas", "pt", "por", "ptbr"),
    "ru": ("russian", "ru", "rus"),
    "sv": ("swedish",),
    "th": ("thai",),
    "tr": ("turkish", "tr"),
    "vi": ("vietnamese",),
    "zh": ("chinese", "zh", "chi"),
}
_LANGUAGE_OF = {word: code for code, words in _LANGUAGES.items() for word in words}
# Small words that tell the language of a series title, such as "La Espada Salvaje de Conan".
_SMALL_WORDS = {
    "de": ("der", "die", "das", "und", "von"),
    "es": ("el", "la", "los", "las", "del"),
    "fr": ("le", "la", "les", "des", "du", "une", "et", "aux"),
    "it": ("il", "la", "gli", "della", "di", "del"),
    "pt": ("os", "uma", "dos", "da"),
}
_TAG = re.compile(r"[(\[{]([^()\[\]{}]*)[)\]}]")
# What stands beside the language in one tag, as in "(Digital-FR)" and "(Spanish Scan)".
_BESIDE_LANGUAGE = {"digital", "retail", "webrip", "hd", "scan", "scans", "edition", "version", "br", "la"}
_WITH_ENGLISH = re.compile(r"(?<![^\W_])(?:english|multi|multilingual)(?![^\W_])", re.IGNORECASE)

_BRACKETED_YEAR = re.compile(r"\[((?:19|20)\d{2})\]")
_YEARS = re.compile(r"[(\[]\s*((?:19|20)\d{2})(?:\s*[-\u2013]\s*((?:19|20)\d{2}))?\s*[)\]]")


def _name_pattern(name):
    """Match a series name however its words are joined, or None if empty."""
    words = re.findall(r"[^\W_]+|&", name or "")
    return _SEPARATOR.join(re.escape(word) for word in words) if words else None


def normalize_title(title, series_name, series_year=None):
    """Return ``title`` in the plain "Series 008 (2025)" form where it can be.

    Handles HTML entities, a reading-order number or publisher in front of the
    series name, and "Series 2024 No 08 2025", where the first year is the
    start of the run. A run year other than ``series_year`` is left in place,
    so a release from another run still fails to match.
    """
    title = _LOST_AMPERSAND.sub("&", html.unescape(title))
    name = _name_pattern(series_name)
    if name is None:
        return title
    publishers = "|".join(_name_pattern(publisher) for publisher in _PUBLISHERS)
    title = re.sub(
        r"^\s*%s?(?:(?:%s)(?:[\s._]comics)?\s*-\s*)?(?=%s(?![^\W_]))" % (_READING_ORDER, publishers, name),
        "",
        title,
        flags=re.IGNORECASE,
    )
    run_year = r"(?:%s\(?%s\)?)?" % (_SEPARATOR, re.escape(str(series_year))) if series_year else ""
    numbered = re.match(
        r"(%s)%s%sno[\s._]*(\d+(?:\.\d{1,2}(?!\d))?)(?:%s\(?((?:19|20)\d{2})(?!\d)\)?)?"
        % (name, run_year, _SEPARATOR, _SEPARATOR),
        title,
        flags=re.IGNORECASE,
    )
    if numbered is None:
        return title
    series, number, year = numbered.groups()
    plain = "%s %s" % (series, number) + (" (%s)" % year if year else "")
    return plain + title[numbered.end() :]


def is_comic_ebook(title):
    """Tell whether ``title`` calls itself the eBook of a comic, not of a novel."""
    return bool(_COMIC_EBOOK.search(title)) and not _NOVEL.search(title)


def says_ebook(title):
    """Tell whether ``title`` has the word "eBook". The "ebook" of "Sourcebook" and "The Notebook" is not it."""
    return re.search(r"(?<![^\W_])ebook", title, re.IGNORECASE) is not None


def years_stated(title):
    """The first and last year of the one "(1998)" or "(1998-2001)" tag of ``title``, or None."""
    found = {(int(first), int(last or first)) for first, last in _YEARS.findall(title)}
    return found.pop() if len(found) == 1 else None


def bracketed_year(title):
    """Return the year of a "[1999]" tag, or None unless exactly one is given."""
    years = set(_BRACKETED_YEAR.findall(title))
    return years.pop() if len(years) == 1 else None


def is_video_release(title, series_name):
    """Tell whether ``title`` carries a video tag the series name does not."""
    return bool(_VIDEO.search(title)) and not _VIDEO.search(series_name or "")


def other_language(title, series_name, wanted=("en",)):
    """The language that ``title`` says it is in, or None when that is English, unknown or one of ``wanted``.

    Only what cannot be part of a story's name counts: a tag that holds nothing
    but languages ("(French)", "[ES]", "(Digital-FR)"), or a word in capitals
    after the number in a name that is not ("Series.008.GERMAN.2025.COMiC").
    A language that the series name mentions or is written in does not count.
    """
    if _WITH_ENGLISH.search(title):
        return None
    stated = []
    for tag in _TAG.findall(title):
        words = [word for word in re.findall(r"[^\W_]+", tag.lower()) if word not in _BESIDE_LANGUAGE]
        if "en" in words or "eng" in words:
            return None
        if words and all(word in _LANGUAGE_OF for word in words):
            stated += words
    number = re.search(r"\d", title)
    if number and not title[: number.start()].isupper():
        # Short forms are the names of groups as often as languages here.
        capitals = re.findall(r"(?<![^\W_])[A-Z]{5,}(?![^\W_])", title[number.start() :])
        stated += [word.lower() for word in capitals if word.lower() in _LANGUAGE_OF]
    name = set(re.findall(r"[^\W_]+", (series_name or "").lower()))
    fine = {str(code).strip().lower()[:2] for code in wanted}
    fine |= {code for code, words in _SMALL_WORDS.items() if name.intersection(words)}
    fine |= {_LANGUAGE_OF[word] for word in name.intersection(_LANGUAGE_OF)}
    if any(_LANGUAGE_OF[word] in fine for word in stated):
        return None
    return _LANGUAGE_OF[stated[0]] if stated else None
