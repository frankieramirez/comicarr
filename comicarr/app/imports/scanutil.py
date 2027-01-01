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
Shared utilities for library scanners (comicsync, mangasync, importinbox).

Provides fuzzy title matching, name normalization, and common constants
used across all scan modules.
"""

import os
import re
import unicodedata
from difflib import SequenceMatcher

COMIC_EXTENSIONS = (".cbr", ".cbz", ".cb7", ".pdf")


def normalize_title(name):
    """Normalize a title for comparison: lowercase, strip punctuation and common particles."""
    name = unicodedata.normalize("NFC", name).lower().strip()
    name = re.sub(r"[^\w\s]", "", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name


# Words a title can share with an unrelated title. They never decide a match:
# "Wizard Magazine" and "MAD Magazine" have only "Magazine" in common (#1068, #1102).
GENERIC_TITLE_WORDS = frozenset({"the", "a", "an", "magazine", "comic", "comics"})


def _similarity(n1, n2, floor):
    s1 = set(n1.split())
    s2 = set(n2.split())
    jaccard = len(s1 & s2) / len(s1 | s2) if (s1 | s2) else 0.0

    containment = 0.0
    if n1 in n2 or n2 in n1:
        containment = min(len(n1), len(n2)) / max(len(n1), len(n2))

    score = max(jaccard, containment)
    # ratio() is 2 * matches / total and takes most of the time. It cannot
    # match more characters than the shorter name has, or than both names share.
    total = len(n1) + len(n2)
    if 2.0 * min(len(n1), len(n2)) / total < floor:
        return score
    if 2.0 * sum(min(n1.count(char), n2.count(char)) for char in set(n1)) / total < floor:
        return score
    return max(SequenceMatcher(None, n1, n2).ratio(), score)


def _without_generic_words(normalized):
    return " ".join(word for word in normalized.split() if word not in GENERIC_TITLE_WORDS)


def name_similarity(name1, name2):
    """Similarity score between two names (0.0 to 1.0).

    Uses SequenceMatcher on normalized strings for character-level similarity,
    combined with Jaccard word overlap to handle word reordering.

    Generic words (``GENERIC_TITLE_WORDS``) cannot lift a score: when both
    names still have other words without them, the score is the lower of the
    full comparison and the comparison of those other words. A name made only
    of generic words is compared as written.
    """
    return normalized_similarity(normalize_title(name1), normalize_title(name2))


def normalized_similarity(n1, n2, floor=0.0):
    """``name_similarity`` of two names already through ``normalize_title``.

    A score of at least ``floor`` is exact. A lower one only means "below
    ``floor``", which lets a search for the best match skip most of the work.
    """
    if not n1 or not n2:
        return 0.0

    if n1 == n2:
        return 1.0

    score = _similarity(n1, n2, floor)
    d1 = _without_generic_words(n1)
    d2 = _without_generic_words(n2)
    if d1 and d2 and (d1 != n1 or d2 != n2):
        score = min(score, _similarity(d1, d2, floor))
    return score


def differs_by_a_word(name1, name2):
    """Whether one name has a word the other lacks, as in "City Stories" and "City Stories Annual".

    A long name with one more word is still a close match for
    ``name_similarity``, but it names another series. Generic words, spelling
    and word order don't count: "Spider Man" and "Spiderman" are the same.
    """
    words1, words2 = (
        [word for word in normalize_title(name).split() if word not in GENERIC_TITLE_WORDS and word != "and"]
        for name in (name1, name2)
    )
    if "".join(words1) == "".join(words2):
        return False
    only1 = "".join(word for word in words1 if word not in words2)
    only2 = "".join(word for word in words2 if word not in words1)
    return only1 != only2 and SequenceMatcher(None, only1, only2).ratio() < 0.7


def find_best_match(search_name, results, name_key="name", alt_titles_key="alt_titles"):
    """Find the best matching result from a search results list.

    Checks primary title and alt titles for each result using fuzzy matching.

    Returns (best_match_dict, best_score) or (None, 0.0).
    """
    best_match = None
    best_score = 0.0
    normalized_search = normalize_title(search_name)

    for result in results:
        candidate_names = [result.get(name_key, "")]
        candidate_names.extend(result.get(alt_titles_key, []))

        for candidate in candidate_names:
            if not candidate:
                continue
            normalized_candidate = normalize_title(candidate)

            if normalized_search == normalized_candidate:
                return result, 1.0

            score = name_similarity(search_name, candidate)
            if score > best_score:
                best_score = score
                best_match = result

    return best_match, best_score


def scanned_folder(root, folder, files):
    """The folder that holds a scanned series, or None when its files lie loose in the scan root."""
    root = os.path.normpath(root)
    if any(os.path.normpath(os.path.dirname(path)) == root for path in files):
        return None
    return os.path.join(root, folder)


def scanned_folders(results):
    """The folder of each matched series. Of several folders of one series, a certain one, then the one with most files."""
    folders = {}

    def order(result):
        return not (result.get("match") or {}).get("unsure"), result.get("file_count", 0)

    for result in sorted(results, key=order):
        if result.get("matched") and result.get("match"):
            folders[result["match"]["comicid"]] = result.get("folder")
    return folders
