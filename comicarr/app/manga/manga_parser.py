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

"""
Manga filename parser.

Pure-function module that extracts series name, chapter number, volume number,
and optional metadata (scanlation group, quality tags) from manga filenames.

Handles common naming conventions found in manga libraries:
    [Group] Title - c001 (v01) [quality].cbz
    Title v01 c001.cbz
    Title - Chapter 001.cbz
    Title Vol.01 Ch.001.cbz
    Title 001.cbz              (bare number; volumes/chapters/auto)
    Title v01.cbz              (volume only)
    Title Vol.01.2025.cbz      (release_names only; also Title.v01.2025.Digital)
    chapter 001.cbz            (when series_name is supplied)

A title after the number is read past when the number is marked as a volume or
chapter ("Title v01 - The Name.cbz", "Chapter 001 - The Name.cbz").
"""

import os
import re
import unicodedata

VALID_EXTENSIONS = {".cbr", ".cbz", ".cb7", ".pdf"}


_PAT_GROUP_FULL = re.compile(
    r"^\[(?P<group>[^\]]+)\]\s*"
    r"(?P<series>.+?)\s*"
    r"-\s*c(?P<chapter>\d+(?:\.\d+)?)"
    r"(?:\s*-\s*c?\d+(?:\.\d+)?)?"
    r"(?:\s*\(v(?P<volume>\d+)\))?"
    r"(?:\s*\[(?P<quality>[^\]]+)\])?"
    r"\s*$",
    re.IGNORECASE,
)


_PAT_VOL_CH_ABBR = re.compile(
    r"^(?P<series>.+?)\s+"
    r"[Vv]ol\.?\s*(?P<volume>\d+)\s+"
    r"[Cc]h\.?\s*(?P<chapter>\d+(?:\.\d+)?)"
    r"\s*$",
)

_PAT_V_C = re.compile(
    r"^(?P<series>.+?)\s+"
    r"[Vv](?P<volume>\d+)\s+"
    r"[Cc](?P<chapter>\d+(?:\.\d+)?)"
    r"\s*$",
)

_PAT_CHAPTER_LABEL = re.compile(
    r"^(?P<series>.+?)\s*"
    r"-\s*[Cc]hapter\s+(?P<chapter>\d+(?:\.\d+)?)"
    r"\s*$",
)

_PAT_CHAPTER_PREFIX = re.compile(
    r"^(?P<series>.+?)\s+"
    r"[Cc](?P<chapter>\d+(?:\.\d+)?)"
    r"(?:\s*-\s*c?\d+(?:\.\d+)?)?"
    r"\s*$",
)

_PAT_VOLUME_ONLY = re.compile(
    r"^(?P<series>.+?)\s+"
    r"[Vv](?P<volume>\d+)"
    r"\s*$",
)

_PAT_BARE_NUMBER = re.compile(
    r"^(?P<series>.+?)\s+#?"
    r"(?P<chapter>\d+(?:\.\d+)?)"
    r"\s*$",
)

_PAT_CHAPTER_ONLY_LABEL = re.compile(
    r"^(?:[Cc]h(?:apter)?\.?)\s*(?P<chapter>\d+(?:\.\d+)?)"
    r"\s*$",
)

_PAT_CHAPTER_ONLY_NUMBER = re.compile(
    r"^(?P<chapter>\d+(?:\.\d+)?)"
    r"\s*$",
)

_PATTERNS = [
    _PAT_GROUP_FULL,
    _PAT_VOL_CH_ABBR,
    _PAT_V_C,
    _PAT_CHAPTER_LABEL,
    _PAT_CHAPTER_PREFIX,
    _PAT_VOLUME_ONLY,
    _PAT_BARE_NUMBER,
]

# How release names write a volume. Used only for series whose files are
# volumes: elsewhere "Title Vol 19" keeps its bare-number reading.
_PAT_RELEASE_VOLUME = re.compile(
    r"^(?P<series>.+?)[\s.]+"
    r"v(?:ol(?:ume)?[\s.]*)?(?P<volume>\d+)"
    r"\s*$",
    re.IGNORECASE,
)

# The year straight after the volume, with dots for spaces:
# "Title.v01.2025.Digital.Group".
_PAT_VOLUME_YEAR = re.compile(
    r"^(?P<series>.+?)[\s.]+"
    r"v(?:ol(?:ume)?[\s.]*)?(?P<volume>\d+)"
    r"(?:[\s.]+manga)?[\s.]+[(\[]?(?:19|20)\d{2}[)\]]?(?:[\s.]+\D.*)?$",
    re.IGNORECASE,
)

_RELEASE_PATTERNS = [*_PATTERNS[:-1], _PAT_RELEASE_VOLUME, _PAT_VOLUME_YEAR, _PAT_BARE_NUMBER]

# "c012", "Ch.12", "Chapter 12" or "#12", but not the scan tag "c2c".
_CHAPTER_OR_ISSUE = re.compile(r"(?:(?<![a-z0-9])c(?:h(?:apter)?)?[\W_]*|#\s*)\d+(?![a-z0-9])", re.IGNORECASE)


def plain_letters(name):
    """``name`` in the letters release names use: "Pokemon" for "Pok\u00e9mon", "Spy x Family" for "Spy \u00d7 Family".

    Only accents on Latin letters are dropped, so Japanese and the like stay as they are.
    """

    def plain(letter):
        base = unicodedata.normalize("NFD", letter)[0]
        return base if base.isascii() and base.isalpha() else letter

    return "".join(map(plain, unicodedata.normalize("NFC", str(name)).replace("\u00d7", "x")))


def _either_letter(letter):
    plain = plain_letters(letter)
    return letter if plain == letter else "[%s%s]" % (letter, plain)


def series_name_pattern(series_name):
    """A pattern for the series name as release names write it, or None for a name without letters."""
    parts = []
    for part in unicodedata.normalize("NFC", str(series_name or "")).split("\u00d7"):
        # Punctuation inside a word may be missing from the text: "Areas" for "Area's".
        words = [r"[\W_]*".join(re.findall(r"[^\W_]+", word)) for word in part.split()]
        words = ["".join(map(_either_letter, word)) if not word.isascii() else word for word in words if word]
        if words:
            parts.append(r"[\W_]+".join(words))
    return r"(?<![^\W_])%s(?![^\W_])" % r"[\W_]*x?[\W_]*".join(parts) if parts else None


def outside_series_name(text, series_name):
    """``text`` without the series name, whose own numbers ("Area C 5") state no chapter or volume."""
    name = series_name_pattern(series_name)
    return re.sub(name, " ", text, count=1, flags=re.IGNORECASE) if name else text


# Every pattern above anchors its number at the end of the stem, but scene
# releases append metadata groups after it -- "Series v20 (2020) (Digital)
# (Group)".  Stripping those lets the same patterns see the volume/chapter
# token they were written for.
_PAT_TRAILING_TAGS = re.compile(r"(?:\s*[\(\[][^()\[\]]*[\)\]])+\s*$")


def strip_trailing_tags(stem):
    """Return ``stem`` without its trailing ``(...)``/``[...]`` tag groups.

    Returns the stem unchanged when it does not end in a tag group.
    """
    return _PAT_TRAILING_TAGS.sub("", stem).strip()


# A title after the number: "Title v01 - The Name". Only a marked number counts,
# since "Title 20 - The Name" does not say what its number is.
_PAT_TITLE_SEPARATOR = re.compile(r"\s*[-\u2013\u2014]\s+")
_MAX_TITLE_SEPARATORS = 8

# "Title Chapter 12" or "Title Ch. 12", with no dash before the label.
_PAT_CHAPTER_WORD = re.compile(
    r"^(?P<series>.+?)\s+ch(?:apter)?\.?\s*(?P<chapter>\d+(?:\.\d+)?)\s*$",
    re.IGNORECASE,
)

_MARKED_PATTERNS = [*_PATTERNS[:-1], _PAT_CHAPTER_WORD]

# Text that is a number of its own and so not a title: "05", "05 - Name", "v03".
_NOT_A_TITLE = re.compile(r"^\d+(?:\.\d+)?\s*(?:-|$)|(?<![a-z0-9])v(?:ol(?:ume)?)?[\W_]*\d", re.IGNORECASE)


def _match_before_title(stem, patterns):
    """Match the part of ``stem`` before a title, returning ``(match, pattern)``."""
    stem = strip_trailing_tags(stem)
    for separator in list(_PAT_TITLE_SEPARATOR.finditer(stem))[:_MAX_TITLE_SEPARATORS]:
        head, title = stem[: separator.start()], stem[separator.end() :]
        if not title or _NOT_A_TITLE.search(title) or _CHAPTER_OR_ISSUE.search(title):
            continue
        for candidate in dict.fromkeys((head, strip_trailing_tags(head))):
            for pattern in patterns:
                m = pattern.match(candidate)
                if m:
                    return m, pattern
    return None, None


def _match_patterns(stem, patterns=_PATTERNS):
    """Match ``stem`` against ``patterns``, returning ``(match, pattern)``.

    The full stem is tried first, so any filename that already parsed keeps
    its existing result.  Only when nothing matches is the stem retried with
    trailing release tags removed.  A marked number before a title wins over
    a bare number that ends the title ("Title v01 - Part 2").
    """
    stripped = strip_trailing_tags(stem)
    for candidate in dict.fromkeys((stem, stripped)):
        if not candidate:
            continue
        for pattern in patterns:
            m = pattern.match(candidate)
            if m and pattern is _PAT_BARE_NUMBER:
                titled = _match_before_title(stem, _MARKED_PATTERNS)
                return titled if titled[0] else (m, pattern)
            if m:
                return m, pattern

    return _match_before_title(stem, _MARKED_PATTERNS)


def parse_manga_filename(
    filename,
    series_name=None,
    bare_number_mode="auto",
    bare_numbers=None,
    volume_count=None,
    chapter_count=None,
    release_names=False,
):
    """Parse a manga filename and return extracted metadata.

    Args:
        filename: The filename (with or without directory path) to parse.
        series_name: Optional folder-derived series name. When supplied, the
            parser can infer chapter-only names like ``chapter 1.cbz`` without
            replacing the caller's series name.
        bare_number_mode: ``volumes``, ``chapters``, or ``auto``.
        bare_numbers: Folder-level bare numbers used by auto.
        volume_count: Known volume-ledger size for auto.
        chapter_count: Known chapter-ledger size for auto.
        release_names: Also read volumes the way release names write them,
            and read no volume from a name that has a chapter or issue too.

    Returns:
        A dict with keys ``series_name``, ``chapter_number`` (float or None),
        ``volume_number`` (int or None), ``group`` (str or None), and
        ``quality`` (str or None).  Returns ``None`` when the filename
        cannot be parsed or has an invalid extension.
    """
    basename = os.path.basename(filename)

    stem, ext = os.path.splitext(basename)
    if ext.lower() not in VALID_EXTENSIONS:
        return None

    stem = stem.strip()
    if not stem or len(stem) > 512:
        return None

    chapter_only = _parse_chapter_only_stem(stem)
    if chapter_only is None:
        # A chapter-only name carries release tags too, and the tags are the
        # only reason the stem stops looking chapter-only.  Retry on the
        # stripped stem, or "chapter 1 (Digital).cbz" falls through to the
        # bare-number pattern and reports "chapter" as the series.
        stripped = strip_trailing_tags(stem)
        if stripped and stripped != stem:
            chapter_only = _parse_chapter_only_stem(stripped)
    if chapter_only is not None:
        if not series_name:
            return None
        return _build_context_result(series_name, chapter_only)

    from comicarr.app.manga.bare_numbers import apply_bare_number, interpret_bare_numbers

    resolved_mode = interpret_bare_numbers(
        bare_number_mode,
        bare_numbers=bare_numbers,
        volume_count=volume_count,
        chapter_count=chapter_count,
    )
    m, pattern = _match_patterns(stem, _RELEASE_PATTERNS if release_names else _PATTERNS)
    if m:
        result = _build_result(m)
        if (
            release_names
            and result is not None
            and result["chapter_number"] is None
            and _CHAPTER_OR_ISSUE.search(outside_series_name(stem, series_name))
        ):
            return None
        if result is not None and pattern is _PAT_BARE_NUMBER:
            return apply_bare_number(result, resolved_mode)
        return result

    return None


def parse_manga_chapter_number(filename):
    """Return an inferred chapter number from a manga filename, or None."""
    basename = os.path.basename(filename)
    stem, ext = os.path.splitext(basename)
    if ext.lower() not in VALID_EXTENSIONS:
        return None

    stem = stem.strip()
    if not stem or len(stem) > 512:
        return None

    m, _pattern = _match_patterns(stem)
    if m:
        return _to_chapter_number(m.groupdict().get("chapter"))

    return _parse_chapter_only_stem(stem)


def _parse_chapter_only_stem(stem):
    """Parse chapter-only filename stems."""
    for pattern in (_PAT_CHAPTER_ONLY_LABEL, _PAT_CHAPTER_ONLY_NUMBER):
        m = pattern.match(stem)
        if m:
            return _to_chapter_number(m.group("chapter"))
    m, _pattern = _match_before_title(stem, [_PAT_CHAPTER_ONLY_LABEL])
    return _to_chapter_number(m.group("chapter")) if m else None


def _build_context_result(series_name, chapter):
    series = str(series_name).strip()
    if not series:
        return None
    return {
        "series_name": series,
        "chapter_number": chapter,
        "volume_number": None,
        "group": None,
        "quality": None,
    }


def _build_result(match):
    """Build a result dict from a regex match object."""
    groups = match.groupdict()

    series = groups.get("series")
    if series:
        series = series.strip().rstrip("-").strip()
    if not series:
        return None

    chapter_raw = groups.get("chapter")
    chapter = _to_chapter_number(chapter_raw)

    volume_raw = groups.get("volume")
    volume = int(volume_raw) if volume_raw is not None else None

    group = groups.get("group")
    if group:
        group = group.strip() or None

    quality = groups.get("quality")
    if quality:
        quality = quality.strip() or None

    if chapter is None and volume is None:
        return None

    return {
        "series_name": series,
        "chapter_number": chapter,
        "volume_number": volume,
        "group": group,
        "quality": quality,
    }


def _to_chapter_number(raw):
    """Convert a raw chapter string to a float, or None if absent."""
    if raw is None:
        return None
    try:
        value = float(raw)
        return value
    except (ValueError, TypeError):
        return None


# A chapter in a release title: "c023", "Ch. 23", "(c023)", "v03 - Chapter 023.5", "c023v2".
# A lone "c" has to touch its number: "Area C 5" is issue 5 of "Area C".
_CHAPTER = re.compile(
    r"(?:[\s._\-([]+v(?:ol(?:ume)?)?[\s._]*(?P<volume>\d{1,3}(?:\.\d{1,2}(?!\d))?)[)\]]?)?"
    r"[\s._,\-([]+(?:c\.?|ch(?:ap(?:ter)?)?[\s._-]*)(?P<chapter>\d{1,4}(?:\.\d{1,2}(?!\d))?)(?:v\d)?(?![a-z0-9])"
    r"(?:[\s_]*[(\[]?v(?P<later_volume>\d{2,3})[)\]](?![a-z0-9]))?",
    re.IGNORECASE,
)
# A range or list of chapters, but not a title: "c023 - 100 Nights".
_MORE_CHAPTERS = re.compile(
    r"(?!\s+[-\u2013]\s+[1-9]\d*\s+[^\W\d])\s*[-\u2013+&,~]\s*(?:c(?:h(?:ap(?:ter)?)?)?[\s.]*)?\d",
    re.IGNORECASE,
)
_TAGS = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")
_TAGGED_YEAR = re.compile(r"[(\[]\s*((?:19|20)\d{2})(?!\d)")
_NEXT_YEAR = re.compile(r"[\s._]+((?:19|20)\d{2})(?!\d)")


# A volume in a release title: "v03", "Vol. 3", "- Volume 03", "[Volume 3]", "v03v2", but not "v01.5".
_VOLUME = re.compile(
    r"[\s._,\-([]+v(?:ol(?:ume)?)?[\s._-]*(?P<volume>\d{1,3})(?!\.\d{1,2}(?!\d))(?:v\d)?[)\]]?(?![a-z0-9])",
    re.IGNORECASE,
)
# A range or list of volumes, or an unmarked chapter ("v05 005"), but not a title: "v19 - 365 Days".
_MORE_VOLUMES = re.compile(
    r"[\s._]+(?!(?:19|20)\d\d(?!\d))\d|"
    r"(?!\s+[-\u2013]\s+[1-9]\d*\s+[^\W\d])\s*[-\u2013+&,~]\s*(?:v(?:ol(?:ume)?)?[\s.]*)?\d{1,3}(?!\d)",
    re.IGNORECASE,
)
# What makes it another book, or a part of one: "v01 (Light Novel)", "(Deluxe Edition) v01", "v01 Sample".
_OTHER_BOOK = re.compile(
    r"novel|deluxe|omnibus|colossal|colou?r|edition|in[\W_]*1(?!\d)|book|sample|preview|extra"
    r"|(?<![a-z])(?:raws?|french|german|spanish|italian|portuguese|japanese|chinese|korean|russian|arabic|polish)(?![a-z])",
    re.IGNORECASE,
)


# "v02 [LN] (2018)", "(Light Novel) v02". The short form counts only in capitals.
_LIGHT_NOVEL = re.compile(r"(?<![^\W_])(?:(?i:light[\W_]*novels?)|LN)(?![^\W_])")
# Formats, shops and publishers of prose. Some of them also stand in the name of a manga.
_PROSE = re.compile(
    r"(?<![^\W_])(?:(?i:k?epub|mobi|azw3?|pdf|e[\W_]?books?|kindle|kobo|audiobooks?|m4b|mp3|novels?"
    r"|yen[\W_]*on|j[\W_]*novel)|WN)(?![^\W_])"
)
_SCANNED = re.compile(r"(?<![^\W_])(?:digital|c2c|cb[rz]|scans?)(?![^\W_])", re.IGNORECASE)
# Nyaa also lists chapters here that nobody has translated yet.
_RAW = re.compile(r"(?<![^\W_])raws?(?![^\W_])", re.IGNORECASE)
_SMALLEST_VOLUME = 30 * 1024 * 1024


def may_be_prose(title, series_name, book_size=None, *, is_volume=False):
    """Whether a release may be the light novel, which often has the name and the volume numbers of its manga.

    ``book_size`` is the size of a result that its site lists as a book and not as a comic, else None.
    There more words count, the release must say "Digital" or a chapter, and a volume must be larger than text.
    An untranslated ("raw") release is refused there too: it comes out before the translation and would end the search.
    """
    start = _series_at_start(title, series_name)
    if start:
        title = "%s %s" % (title[: start.start("name")], title[start.end() :])
    if _LIGHT_NOVEL.search(title) and (start or not _LIGHT_NOVEL.search(series_name or "")):
        return True
    if book_size is None:
        return False
    looks_like_comic = _SCANNED.search(title) or _CHAPTER.search(title)
    refused = _PROSE.search(title) or _RAW.search(title)
    return bool(refused or not looks_like_comic or (is_volume and 0 < book_size < _SMALLEST_VOLUME))


def volume_release(title, series_name, series_year=None):
    """Read a title that says which volume it is right after ``series_name``, or None when it does not say so.

    A number in the series' own name ("Example No. 8 v01") or in the book's
    ("v19 - 365 Days") is not the issue's. A chapter, several volumes, another
    edition and another series ("Example 2 v01") are not read here.
    """
    start = _series_at_start(title, series_name)
    found = start and _VOLUME.search(title, start.end())
    if (
        not found
        or _MORE_VOLUMES.match(title, found.end())
        or _VOLUME.search(title, found.end())
        or _CHAPTER.search(title, start.end())
        or _CHAPTER_OR_ISSUE.search(title, start.end())
        or _OTHER_BOOK.search(title, start.end())
    ):
        return None
    between = re.sub(r"[\W_]+", " ", _TAGS.sub(" ", title[start.end() : found.start()])).strip()
    if between not in ("", str(series_year)):
        return None
    year = _NEXT_YEAR.match(title, found.end()) or _TAGGED_YEAR.search(title, start.end())
    return {"series": start["name"], "volume": found["volume"], "year": year[1] if year else None}


def _series_at_start(title, series_name):
    """The match of ``series_name`` at the start of a release title, behind any tags, or None."""
    # "Tom & Jane" is also written "Tom and Jane".
    parts = [series_name_pattern(part) for part in re.split(r"\s+(?:&|and)\s+", series_name or "", flags=re.IGNORECASE)]
    name = r"[\W_]+(?:and[\W_]+)?".join(part for part in parts if part)
    if not name:
        return None
    return re.match(r"[\s_]*(?:(?:\([^()]*\)|\[[^\[\]]*\])[\s_]*)*(?P<name>%s)" % name, title, re.IGNORECASE)


def chapter_release(title, series_name, series_year=None):
    """Read a title that says which chapter it is, or None when it does not say so after ``series_name``.

    Returns the series as the title names it, the chapter, the volume or None,
    and the year or None. Only tags and the series' year may stand between the
    name and the chapter; anything else is ``other_name`` and makes it another
    series ("Example 2 c023"). A range or list of chapters is not read here.
    """
    start = _series_at_start(title, series_name)
    if start is None:
        return None
    found = _CHAPTER.search(title, start.end())
    if found is None or _MORE_CHAPTERS.match(title, found.end()):
        return None
    as_file = parse_manga_filename(
        "%s.cbz" % re.sub(r"\.cb[rz7]$", "", title.strip(), flags=re.IGNORECASE), series_name
    )
    if as_file is not None and as_file["chapter_number"] != float(found["chapter"]):
        # An import would file it as something else: "Example c023 v2" reads as volume 2.
        return None
    between = title[start.end() : found.start()]
    other_name = re.sub(r"[\W_]+", " ", _TAGS.sub(" ", between)).strip()
    if other_name == str(series_year):
        other_name = ""
    year = (
        _NEXT_YEAR.match(title, found.end()) or _TAGGED_YEAR.search(title, found.end()) or _TAGGED_YEAR.search(between)
    )
    return {
        "series": ("%s %s" % (start["name"], other_name)).strip(),
        "other_name": other_name,
        "chapter": found["chapter"],
        "volume": found["volume"] or found["later_volume"],
        "year": year[1] if year else None,
    }


# "_172_GROUP" after the series name: a bare number that only a group in capitals or tags may follow.
_UNDERSCORED_NUMBER = re.compile(
    r"_+(?!(?:19|20)\d\d(?!\d))(?P<chapter>\d{1,4}(?:\.\d{1,2})?)(?:_+[A-Z]{2,12})?(?:_*(?:\([^()]*\)|\[[^\[\]]*\]))*_*"
)


def parse_underscored_number(filename, series_name, bare_number_mode):
    """Read "Example_Tales_172_GROUP.cbz" as "Example Tales 172.cbz", or None for any other name."""
    from comicarr.app.manga.bare_numbers import apply_bare_number

    stem, ext = os.path.splitext(os.path.basename(filename))
    if ext.lower() not in VALID_EXTENSIONS or len(stem) > 512 or " " in stem:
        return None
    start = _series_at_start(stem, series_name)
    found = start and _UNDERSCORED_NUMBER.fullmatch(stem, start.end())
    if not found or _OTHER_BOOK.search(stem, found.end("chapter")):
        return None
    result = {
        "series_name": start["name"],
        "chapter_number": float(found["chapter"]),
        "volume_number": None,
        "group": None,
        "quality": None,
    }
    return apply_bare_number(result, bare_number_mode)


def parse_release_filename(filename, series_name):
    """``chapter_release`` or ``volume_release`` for a file, in the shape of ``parse_manga_filename``; else None."""
    stem, ext = os.path.splitext(os.path.basename(filename))
    if ext.lower() not in VALID_EXTENSIONS or len(stem) > 512:
        return None
    release = chapter_release(stem, series_name) or volume_release(stem, series_name)
    if release is None or release.get("other_name"):
        return None
    return {
        "series_name": release["series"],
        "chapter_number": float(release["chapter"]) if "chapter" in release else None,
        "volume_number": int(float(release["volume"])) if release["volume"] else None,
        "group": None,
        "quality": None,
    }
