# -*- coding: utf-8 -*-
#  Copyright (C) 2012–2024 Mylar3 contributors
#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#  Originally based on Mylar3 (https://github.com/mylar3/mylar3).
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

import datetime
import email.utils
import re
import time
from dataclasses import dataclass, field
from wsgiref.handlers import format_date_time

from comicarr.app.common import configured as configured
from comicarr.app.common import numbers as common_numbers
from comicarr.app.common import series_kind
from comicarr.app.config.registry import DEFAULT_IGNORED_SEARCH_WORDS
from comicarr.app.core import logger, runtime
from comicarr.app.library import book_names, filechecker
from comicarr.app.library.title_spelling import LibrarySpelling
from comicarr.app.manga import manga_parser
from comicarr.app.search import _pack_membership, _release_title, prowlarr
from comicarr.app.search._release_identity import generate_id, is_plain_number
from comicarr.app.search.diagnostics import log_evaluation, safe_provider_name

__all__ = ["EvaluationSession", "EvaluationBatch", "ReleaseCandidateEvaluation", "one_per_release"]

_REASON_DEFINITIONS = {
    "accepted.issue": ("Accepted issue match", False, "accepted"),
    "accepted.pack": ("Accepted pack match", False, "accepted"),
    "ignored.search_word": ("Contains a configured ignored word", True, "rejected"),
    "ignored.video_release": ("Looks like a video release", True, "rejected"),
    "rejected.size_below_min": ("Below the configured minimum size", True, "rejected"),
    "rejected.size_above_max": ("Above the configured maximum size", True, "rejected"),
    "rejected.cover_only": ("Looks like a cover-only release", True, "rejected"),
    "invalid.pubdate_missing": ("Provider did not supply a publication date", False, "invalid"),
    "invalid.reference_date_missing": ("Tracked item has no usable reference date", False, "invalid"),
    "invalid.pubdate_unparseable": ("Provider publication date could not be parsed", False, "invalid"),
    "rejected.before_reference_date": ("Published before the tracked item", True, "rejected"),
    "error.matcher_exception": ("Title matcher failed", False, "error"),
    "rejected.series_mismatch": ("Series title does not match", True, "rejected"),
    "rejected.alternate_series": ("Matched only an alternate series name", True, "rejected"),
    "rejected.book_type": ("Publication format does not match", True, "rejected"),
    "rejected.unparseable_title": ("Release title could not be parsed", True, "rejected"),
    "rejected.year_mismatch": ("Series year does not match", True, "rejected"),
    "rejected.volume_mismatch": ("Series volume does not match", True, "rejected"),
    "rejected.pack_issue_absent": ("Pack does not contain the tracked item", True, "rejected"),
    "error.pack_lookup_exception": ("Pack contents could not be evaluated", False, "error"),
    "rejected.issue_mismatch": ("Issue or chapter number does not match", True, "rejected"),
    "blocked.duplicate": ("Duplicate candidate was suppressed", False, "blocked"),
    "error.evaluation_exception": ("Candidate evaluation failed", False, "error"),
}


# Verdicts one issue search keeps for its history; a search over many
# providers can see thousands of entries, and the page shows a handful.
OBSERVED_LIMIT = 500


class _EntryRejected(Exception):
    def __init__(self, reason_code):
        super().__init__(reason_code)
        self.reason_code = reason_code


@dataclass(frozen=True)
class _AcceptedMatch:
    _handoff: dict
    match_kind: str


@dataclass
class ReleaseCandidateEvaluation:
    """One sanitized provider candidate plus its structured match verdict.

    ``_handoff`` and ``exception`` stay server-side. ``as_dict`` is the
    credential-safe representation used by Interactive release search.
    """

    candidate: dict
    verdict: dict
    _handoff: dict | None = field(default=None, repr=False)
    exception: Exception | None = field(default=None, repr=False)
    reconstruction_hint: dict | None = field(default=None, repr=False)
    satisfies: list | None = None
    posted_to_usenet: str | None = field(default=None, repr=False)
    # The provider answers that listed this release.
    answers: frozenset = field(default=frozenset(), repr=False)

    def as_dict(self):
        payload = {"candidate": dict(self.candidate), "verdict": dict(self.verdict)}
        if self.satisfies:
            payload["satisfies"] = [dict(item) for item in self.satisfies]
        return payload


@dataclass(frozen=True)
class EvaluationBatch:
    evaluations: tuple
    _selected: tuple
    _error: Exception | None = field(default=None, repr=False)

    @property
    def selected(self):
        """Candidates for selection/handoff, or the original collection error."""
        if self._error is not None:
            raise self._error
        return list(self._selected)


def _year_before(year, series_year):
    """True when ``year`` is more than a year before the series began; a book can be out a little early."""
    try:
        return int(year) < int(series_year) - 1
    except (TypeError, ValueError):
        return False


def manga_volume_satisfies(found_volume, wanted_number):
    """Does a matched manga volume satisfy the ledger row being searched?

    A manga volume release carries no issue number -- "One-Punch Man v01 (2014)
    (Digital)" -- so the issue-number acceptance arms can never accept it. The
    volume IS the unit being acquired, so the release satisfies the row when
    the two volume numbers agree.

    The comparison itself belongs to the ledger, which already owns what a
    volume number means; this only names the acceptance question.
    """
    from comicarr.app.manga.ledger import volume_numbers_match

    return volume_numbers_match(found_volume, wanted_number)


# "Example.v19.2025" reads as volume 19.2025. "v01.5" is a real half volume.
_VOLUME_THEN_YEAR = re.compile(r"(v?\d+)\.((?:19|20)\d{2})", re.IGNORECASE)


_PUBLISHER_GENERIC = "Media|Comics|Manga|Press|Entertainment"


def without_publisher(title, publisher):
    """``title`` without the series' own publisher in front ("VIZ Media - ", "VIZ Media-"), each way it reads.

    The words before the publisher's first generic one are required: "Seven
    Seas" for "Seven Seas Entertainment". The rest is optional, and a generic
    word may be the title's own unless " - " ends it: "VIZ Media-Example" is
    "Example", then "Media-Example".
    """
    words = str(publisher or "").split()
    if not words:
        return [title]
    generic = re.compile(_PUBLISHER_GENERIC, re.IGNORECASE)
    end = next((n for n, word in enumerate(words) if n and generic.fullmatch(word)), len(words))
    name, rest = (r"\s+".join(map(re.escape, part)) for part in (words[:end], words[end:]))
    optional = "%s|%s" % (rest, _PUBLISHER_GENERIC) if rest else _PUBLISHER_GENERIC
    prefixes = (r"%s(?:\s+(?:%s))?" % (name, optional), r"%s(?!\s+(?:%s)\s+-\s)" % (name, optional))
    titles = [
        re.sub(r"^%s(?:\s*-\s*|\s+)(?=\S)" % prefix, "", title, count=1, flags=re.IGNORECASE) for prefix in prefixes
    ]
    return list(dict.fromkeys(titles))


# Books that number their volumes differently from the ordinary edition.
_EDITIONS = [re.compile(words, re.IGNORECASE) for words in ("omnibus", "colossal", r"\d[\W_]*in[\W_]*\d")]


def _other_edition(title, names):
    """Whether ``title`` is an omnibus, colossal or "3-in-1" edition that no series name mentions."""
    return any(words.search(title) and not any(words.search(name) for name in names) for words in _EDITIONS)


_NAME_KEYS = ("series_name", "series_name_decoded", "alt_series")


# Many Usenet servers keep their posts longer than this, but not all of them do.
_OLD_POST_DAYS = 3500
# How much a release that comes last can be hoped for. The lowest comes first.
_COMIC_EBOOK, _MAY_BE_OLD, _OTHER_LANGUAGE, _HARDLY = 1, 2, 4, 8


def posts_may_be_old(info):
    """Whether the issue came out so long ago that not every Usenet server still has the posts of that time."""
    came_out = [str(info[key])[:10] for key in ("StoreDate", "IssueDate") if str(info.get(key) or "0")[0] != "0"]
    old = (datetime.date.today() - datetime.timedelta(days=_OLD_POST_DAYS)).isoformat()
    return bool(came_out) and min(came_out) < old


def _posted_lately(posted):
    """Whether ``posted``, the day a release came to Usenet, is known and not long ago."""
    try:
        return email.utils.parsedate_to_datetime(posted).date() > datetime.date.today() - datetime.timedelta(
            days=_OLD_POST_DAYS
        )
    except (TypeError, ValueError):
        return False


def _comes_last(match, info):
    """0, or how late a release comes that may well not arrive.

    Nobody shares it, or the person's Usenet server may not reach back to it. The
    usual date of a post does not settle that: a Usenet indexer may give the day it
    listed the post, years later. If it does not name the day of the post as well,
    only the issue tells how old it can be.
    """
    if info.get("RSS") == "yes":
        return 0
    provider_type = (info.get("provider_stat") or {}).get("type")
    if provider_type == "torznab":
        return _HARDLY if match.candidate["metrics"].get("seeders") == 0 else 0
    # Whoever sets the days of their server gets nothing older than that anyway.
    if provider_type != "newznab" or runtime.current().config.USENET_RETENTION:
        return 0
    if not prowlarr.within_retention([{"pubdate": match.candidate["published_at"]}], _OLD_POST_DAYS):
        return _HARDLY
    return _MAY_BE_OLD if posts_may_be_old(info) and not _posted_lately(match.posted_to_usenet) else 0


def _in_another_language(match, info):
    """Whether the release says that it is in a language that nobody here is known to read."""
    # The setting is made for names and chapters of manga. It is also the only one that says what somebody reads.
    wanted = (getattr(runtime.current().config, "MANGADEX_LANGUAGES", None) or "en").split(",")
    name = info.get("manga_match_name") or info.get("ComicName")
    return _release_title.other_language(match.candidate["title"], name, wanted) is not None


def _same_release(left, right):
    identity = "provider_item_id"
    return (
        left.candidate["provider"] == right.candidate["provider"]
        and left.candidate["title"] == right.candidate["title"]
        and left.reconstruction_hint.get(identity) == right.reconstruction_hint.get(identity)
    )


def _means_a_novel(title, from_feed):
    """Whether the ignored word "ebook" refuses ``title``. It does wherever somebody chose the words.

    Nobody chose the default list, and it keeps novels out. A comic in a feed is
    left to the search, which first looks for a copy that is not an eBook.
    """
    if list(runtime.current().config.IGNORE_SEARCH_WORDS) != list(DEFAULT_IGNORED_SEARCH_WORDS):
        return True
    return _release_title.says_ebook(title) and (from_feed or not _release_title.is_comic_ebook(title))


def _looks_alike(left, right):
    """The same title and size from one Newznab or Torznab provider, under GUIDs that are plain numbers.

    Some indexer managers make the GUID anew for each answer, so nothing else says that it is one release.
    """

    def numbered(evaluation):
        hint = evaluation.reconstruction_hint or {}
        return hint.get("provider_type") in ("newznab", "torznab") and is_plain_number(hint.get("provider_item_id"))

    same = all(left.candidate[key] == right.candidate[key] for key in ("provider", "title", "size_bytes", "pack"))
    return same and bool(left.candidate["size_bytes"]) and numbered(left) and numbered(right)


def _add_once(listed, outcomes):
    """Add verdicts, keeping one per release: the accepted one if there is one."""
    for outcome in outcomes:
        at = next((n for n, known in enumerate(listed) if _same_release(known, outcome)), None)
        if at is None:
            listed.append(outcome)
            continue
        answers = listed[at].answers | outcome.answers
        if outcome.verdict["accepted"] and not listed[at].verdict["accepted"]:
            listed[at] = outcome
        listed[at].answers = answers


def one_per_release(evaluations):
    """The evaluations without those of a release that an earlier one stands for under another GUID.

    Two that look alike are one release only if no answer has both. The accepted one is kept.
    """
    kept = []
    for evaluation in evaluations:
        for place in kept:
            if place[1].isdisjoint(evaluation.answers) and _looks_alike(place[0], evaluation):
                if evaluation.verdict["accepted"] and not place[0].verdict["accepted"]:
                    place[0] = evaluation
                place[1] |= evaluation.answers
                break
        else:
            kept.append([evaluation, evaluation.answers])
    return [evaluation for evaluation, _answers in kept]


class EvaluationSession:
    """Evaluate one search's candidates without shared match state.

    Batch evaluation resets duplicate history. Preferred selection retains
    the preceding batch's history, as GetComics did, and only consumes as
    much of a provider iterator as its search mode requires.

    ``override_reason`` lets a rejection pass. With ``overridden``, a function
    of the provider's item id and the candidate, it does so only for the releases it names.
    """

    def __init__(self, *, review=False, override_reason=None, overridden=None, searched_item=None, eligible=None):
        if override_reason is not None:
            definition = _REASON_DEFINITIONS.get(str(override_reason))
            if definition is None or not definition[1]:
                raise ValueError("release candidate rejection is not overrideable")
        self.review = review
        self._override_reason = self._requested_override = override_reason
        self._overridden = overridden
        self._accepted = []
        self.matches = []
        self.evaluations = []
        self._searched_item = searched_item
        self._eligible = eligible
        self._observed = []
        self._unshared = []
        # Set by the search: whether only Usenet indexers are left to ask, and whether old posts must wait.
        self.only_usenet_left = False
        self.old_posts_wait = lambda: False

    def _reject(self, reason_code, *, cause=None):
        if self._override_reason == reason_code:
            return
        rejection = _EntryRejected(reason_code)
        if cause is not None:
            raise rejection from cause
        raise rejection

    def start_search(self):
        """Start a new provider search while retaining collected review results."""
        self._accepted = []
        self.matches = []
        self._unshared = []

    def without_unshared(self, matches, is_info):
        """``matches`` but for what comes last, kept for ``take_unshared``.

        That is a torrent without seeders, a post that may be very old, a release in
        another language, and the eBook of a comic, mostly a PDF.
        """
        info = is_info or {}
        late = [
            (
                match,
                _comes_last(match, info)
                + _OTHER_LANGUAGE * _in_another_language(match, info)
                + _COMIC_EBOOK * _release_title.is_comic_ebook(match.candidate["title"]),
            )
            for match in matches
        ]
        if any(when == _MAY_BE_OLD for _match, when in late) and self._old_post_is_the_best_left():
            late = [(match, 0 if when == _MAY_BE_OLD else when) for match, when in late]
        # The next spelling of the query finds the same releases again.
        known = [match for _late, answer, _info in self._unshared for match in answer]
        for how_late in sorted({when for _match, when in late if when}):
            new = [m for m, when in late if when == how_late and not any(_same_release(m, other) for other in known)]
            if new:
                self._unshared.append((how_late, new, is_info))
        return tuple(match for match, when in late if not when)

    def _old_post_is_the_best_left(self):
        """Whether nothing can come before a post that may be old, so that waiting only costs requests.

        The age of the issue says it, so every Usenet post of the issue may be old. The
        first one found is then the one taken at the end, whatever else is asked.
        """
        return (
            self.only_usenet_left
            and all(how_late >= _MAY_BE_OLD for how_late, _matches, _info in self._unshared)
            and not self.old_posts_wait()
        )

    @staticmethod
    def may_be_too_old(matches, info):
        """Whether the person's Usenet server may not reach back to one of these posts."""
        usenet = (info.get("provider_stat") or {}).get("type") == "newznab"
        return usenet and any(_comes_last(match, info) for match in matches)

    def take_unshared(self):
        """What ``without_unshared`` kept, the better ones first: the matches of each answer, with what was asked."""
        unshared, self._unshared = sorted(self._unshared, key=lambda kept: kept[0]), []
        return [(matches, info) for _late, matches, info in unshared]

    def evaluate(self, entries, is_info=None, *, prefer_pack=None):
        """Return ordered verdicts and selected candidates for one collection.

        With no preference, select every accepted candidate and reset batch
        duplicate history. A preference selects one candidate, consuming the
        complete iterator only in review mode. Selection raises the original
        evaluator exception in the same modes as the historical callers.
        """
        batch = prefer_pack is None
        if batch:
            self._accepted = []
            self.matches = []
        elif self.review:
            # GetComics materialized its iterator before evaluating entries.
            entries = list(entries)
        answer = frozenset([object()])
        outcomes = []
        selected = []
        error = None
        fallback = None
        stopped = "end"
        for entry in entries:
            evaluation = self._evaluate_entry(entry, is_info)
            if self._searched_item is not None:
                evaluation.satisfies = self._satisfies(evaluation)
            evaluation.answers = answer
            outcomes.append(evaluation)
            if evaluation.exception is not None and (batch or not self.review):
                error = evaluation.exception
                stopped = "error"
                break
            if evaluation._handoff is None:
                continue
            if batch:
                self._accepted.append(evaluation._handoff)
                self.matches.append(evaluation)
                selected.append(evaluation)
            elif self.review:
                selected.append(evaluation)
            elif bool(evaluation._handoff["pack"]) is bool(prefer_pack):
                selected = [evaluation]
                stopped = "preferred"
                break
            else:
                fallback = evaluation
        if not batch:
            if self.review:
                preferred = [e for e in selected if bool(e._handoff["pack"]) is bool(prefer_pack)]
                selected = (preferred or selected)[:1]
            elif not selected and fallback is not None:
                selected = [fallback]
        if self.review and error is None:
            query = is_info or {}
            if query.get("manga_match_name") or query.get("manga_chapter_target") or query.get("plain_spelling"):
                # The "vNN" and "vol NN" (or "cNNN" and "chapter NNN") queries can return the same release,
                # and so can both spellings of a title. A grab needs exactly one match.
                _add_once(self.evaluations, outcomes)
            else:
                self.evaluations.extend(outcomes)
        room = OBSERVED_LIMIT - len(self._observed)
        if room > 0:
            self._observed.extend(outcomes[:room])
        log_evaluation(is_info, outcomes, selected, stopped)
        return EvaluationBatch(tuple(outcomes), tuple(selected), error)

    def take_observed(self):
        """Every verdict since the last call, for the issue's search history.

        Observation never changes selection; it is a read-only copy of the
        public projection so the issue page can list what a search saw.
        """
        observed, self._observed = self._observed, []
        return [evaluation.as_dict() for evaluation in observed]

    def _satisfies(self, evaluation):
        match_data = evaluation._handoff or {}
        pack_info = match_data.get("pack_issuelist")
        found = []
        eligible = self._eligible or {}
        if match_data.get("pack") and isinstance(pack_info, dict):
            for issue in pack_info.get("issues") or []:
                issue_id = str(issue.get("issueid") or issue.get("IssueID") or "")
                match = eligible.get(("issue", issue_id))
                if match is not None:
                    found.append(
                        {
                            "entity_type": "issue",
                            "entity_id": issue_id,
                            "issue_number": match.get("issue_number") or issue.get("issuenumber"),
                        }
                    )
            if found:
                return found
        searched = self._searched_item
        match = eligible.get((searched["entity_type"], str(searched["entity_id"])))
        if match is None:
            return []
        return [
            {
                "entity_type": match["entity_type"],
                "entity_id": match["entity_id"],
                "issue_number": match.get("issue_number"),
            }
        ]

    @staticmethod
    def _entry_value(entry, key, default=None):
        try:
            return entry.get(key, default)
        except AttributeError:
            try:
                return entry[key]
            except Exception:
                return default

    def _normalized_candidate(self, entry, is_info):
        info = is_info or {}
        provider, source_kind = safe_provider_name(info, self._entry_value(entry, "site"))

        raw_size = self._entry_value(entry, "length")
        if raw_size in (None, "", "0", 0):
            raw_size = self._entry_value(entry, "size")
        try:
            size_bytes = int(raw_size)
        except (TypeError, ValueError):
            try:
                size_bytes = common_numbers.human2bytes(str(raw_size))
            except (AssertionError, TypeError, ValueError):
                size_bytes = None

        metrics = {}
        for key in ("seeders", "peers", "leechers", "grabs", "files"):
            value = self._entry_value(entry, key)
            if value not in (None, ""):
                try:
                    metrics[key] = int(value)
                except (TypeError, ValueError):
                    continue

        return {
            "title": str(self._entry_value(entry, "title") or "Untitled release"),
            "provider": provider,
            "source_kind": source_kind,
            "published_at": self._entry_value(entry, "updated") or self._entry_value(entry, "pubdate"),
            "size_bytes": size_bytes,
            "pack": bool(self._entry_value(entry, "pack", False)),
            "metrics": metrics,
        }

    @staticmethod
    def _verdict(reason_code, match_kind="none"):
        message, overrideable, status = _REASON_DEFINITIONS[reason_code]
        return {
            "status": status,
            "accepted": status == "accepted",
            "overrideable": overrideable,
            "reason_code": reason_code,
            "reasons": [{"code": reason_code, "message": message}],
            "match_kind": match_kind,
        }

    def _reconstruction_hint(self, entry, is_info):
        """Retain only the raw identity inputs needed for safe persistence.

        The persistence module still validates and hashes these values before
        writing them. Keeping this hint private lets overrideable rejections be
        found again even though they never produce an accepted legacy match.
        """

        info = is_info or {}
        provider_stat = info.get("provider_stat") or {}
        if not isinstance(provider_stat, dict):
            provider_stat = {}
        raw_identity = self._entry_value(entry, "id")
        if raw_identity in (None, ""):
            raw_identity = self._entry_value(entry, "link")
        return {
            "provider_config_id": provider_stat.get("id"),
            "provider_type": provider_stat.get("type"),
            "provider_item_id": raw_identity,
        }

    def _evaluate_entry(self, entry, is_info=None):
        """Evaluate one raw provider entry without exposing provider secrets."""

        candidate = self._normalized_candidate(entry, is_info)
        reconstruction_hint = self._reconstruction_hint(entry, is_info)
        if self._overridden is not None:
            chosen = self._overridden(reconstruction_hint["provider_item_id"], candidate)
            self._override_reason = self._requested_override if chosen else None
        try:
            accepted = self._match_entry(entry, is_info)
        except _EntryRejected as rejection:
            # An indexer's pack is only recognised as one by the match.
            if self._entry_value(entry, "pack", False):
                reconstruction_hint["pack"] = True
            return ReleaseCandidateEvaluation(
                candidate,
                self._verdict(rejection.reason_code),
                reconstruction_hint=reconstruction_hint,
            )
        except Exception as e:
            return ReleaseCandidateEvaluation(
                candidate,
                self._verdict("error.evaluation_exception"),
                exception=e,
                reconstruction_hint=reconstruction_hint,
            )

        match = accepted._handoff
        identity_entry = match.get("entry") or {}
        raw_identity = self._entry_value(identity_entry, "id")
        if reconstruction_hint.get("provider_item_id") in (None, ""):
            reconstruction_hint["provider_item_id"] = raw_identity or match.get("nzbid") or match.get("link")
        provider_stat = match.get("provider_stat") or {}
        reconstruction_hint["provider_type"] = provider_stat.get("type") or reconstruction_hint.get("provider_type")
        if provider_stat.get("id") is not None:
            reconstruction_hint["provider_config_id"] = provider_stat["id"]
        reason_code = "accepted.pack" if accepted.match_kind == "pack" else "accepted.issue"
        return ReleaseCandidateEvaluation(
            candidate,
            self._verdict(reason_code, match_kind=accepted.match_kind),
            _handoff=accepted._handoff,
            reconstruction_hint=reconstruction_hint,
            posted_to_usenet=self._day_of_the_post(entry, candidate),
        )

    def _day_of_the_post(self, entry, candidate):
        posted = (self._entry_value(entry, "newznab") or {}).get("usenetdate")
        # Only Prowlarr writes this element, whatever its address is. It leaves the day out, and gives it as the date.
        if not posted and self._entry_value(entry, "prowlarrindexer"):
            posted = candidate["published_at"]
        return posted

    def _match_entry(self, entry, is_info):
        if is_info:
            ComicName = is_info["ComicName"]
            # A manga volume pass searches "<series> v01", but the release
            # parses as the plain series name, so comparing against the query
            # would fail every result. Match against the real name instead.
            match_name = is_info.get("manga_match_name") or ComicName
            manga_volume_pass = bool(is_info.get("manga_match_name"))
            manga_chapter_target = bool(is_info.get("manga_chapter_target"))
            nzbprov = is_info["nzbprov"]
            RSS = is_info["RSS"]
            UseFuzzy = is_info["UseFuzzy"]
            StoreDate = is_info["StoreDate"]
            IssueDate = is_info["IssueDate"]
            digitaldate = is_info["digitaldate"]
            booktype = is_info["booktype"]
            ignore_booktype = is_info["ignore_booktype"]
            SeriesYear = is_info["SeriesYear"]
            ComicVersion = is_info["ComicVersion"]
            IssDateFix = is_info["IssDateFix"]
            ComicYear = comyear = is_info["ComicYear"]
            IssueID = is_info["IssueID"]
            ComicID = is_info["ComicID"]
            IssueNumber = is_info["IssueNumber"]
            manual = is_info["manual"]
            newznab_host = is_info["newznab_host"]
            torznab_host = is_info["torznab_host"]
            oneoff = is_info["oneoff"]
            tmpprov = is_info["tmpprov"]
            SARC = is_info["SARC"]
            IssueArcID = is_info["IssueArcID"]
            cmloopit = is_info["cmloopit"]
            findcomiciss = is_info["findcomiciss"]
            intIss = is_info["intIss"]
            chktpb = is_info["chktpb"]
            provider_stat = is_info["provider_stat"]
            allow_packs = is_info.get("allow_packs") in (1, "1", True)

        try:
            pack = entry["pack"]
        except Exception:
            pack = False
        detected_pack = None
        chapter_release = volume_release = None

        alt_match = False

        logger.fdebug("checking search result: %s" % entry["title"])
        except_list = [
            "releases",
            "gold line",
            "distribution",
            "0-day",
            "0 day",
        ]
        splitTitle = entry["title"].split('"')
        _digits = re.compile(r"\d")

        ComicTitle = entry["title"]
        for subs in splitTitle:
            logger.fdebug("sub: %s" % subs)
            try:
                if (
                    len(subs) >= len(ComicName)
                    and not any(d in subs.lower() for d in except_list)
                    and bool(_digits.search(subs)) is True
                ):
                    if subs.lower().startswith("for"):
                        if ComicName.lower().startswith("for"):
                            pass
                        else:
                            continue
                    ComicTitle = subs
                    break
            except Exception:
                break

        ignored = []
        for x in runtime.current().config.IGNORE_SEARCH_WORDS:
            if x.lower() in ComicTitle.lower():
                ignored.append(x)
        if ignored == ["ebook"] and not _means_a_novel(ComicTitle, from_feed=RSS == "yes"):
            ignored = []

        if ignored:
            logger.fdebug(
                "[IGNORE_SEARCH_WORDS] %s exists within the search result (%s). Ignoring this result."
                % (ignored, ComicTitle)
            )
            self._reject("ignored.search_word")

        if _release_title.is_video_release(ComicTitle, match_name):
            logger.fdebug("Video release detected. Ignoring this result: %s" % ComicTitle)
            self._reject("ignored.video_release")

        if is_info.get("manga_names") or manga_chapter_target:
            book_size = int(entry["size"]) if self._entry_value(entry, "only_a_book") else None
            if manga_parser.may_be_prose(ComicTitle, match_name, book_size, is_volume=manga_volume_pass):
                logger.fdebug("This may be the light novel. Ignoring this result: %s" % ComicTitle)
                self._reject("rejected.book_type")

        ComicTitle = _release_title.normalize_title(ComicTitle, match_name, SeriesYear)

        comsize_m = 0
        if nzbprov != "dognzb":
            if RSS == "yes":
                comsize_b = entry["length"]
            else:
                if nzbprov == "experimental":
                    comsize_b = entry["length"]
                else:
                    try:
                        if entry["site"] == "DDL(GetComics)":
                            comsize_b = entry["size"]
                            if comsize_b is not None:
                                cb2 = re.sub(r"[^0-9]", "", comsize_b).strip()
                                if cb2 == "":
                                    logger.warn("Invalid filesize encountered. Ignoring")
                                    comsize_b = None
                                else:
                                    comsize_b = common_numbers.human2bytes(entry["size"])
                        elif entry["site"] == "DDL(External)":
                            comsize_b = "0"
                    except Exception:
                        tmpsz = entry.enclosures[0]
                        comsize_b = tmpsz["length"]

            logger.fdebug("comsize_b: %s" % comsize_b)

            if comsize_b is None or comsize_b == "0":
                logger.fdebug("Size of file cannot be retrieved. Ignoring size-comparison and continuing.")
            else:
                if entry["title"][:17] != "0-Day Comics Pack":
                    comsize_m = common_numbers.human_size(comsize_b)
                    logger.fdebug("size given as: %s" % comsize_m)
                    if runtime.current().config.USE_MINSIZE:
                        conv_minsize = common_numbers.human2bytes(runtime.current().config.MINSIZE + "M")
                        logger.fdebug("comparing Min threshold %s .. to .. nzb %s" % (conv_minsize, comsize_b))
                        if int(conv_minsize) > int(comsize_b):
                            logger.fdebug("Failure to meet the Minimum size threshold - skipping")
                            self._reject("rejected.size_below_min")
                    if runtime.current().config.USE_MAXSIZE:
                        conv_maxsize = common_numbers.human2bytes(runtime.current().config.MAXSIZE + "M")
                        logger.fdebug("comparing Max threshold %s .. to .. nzb %s" % (conv_maxsize, comsize_b))
                        if int(comsize_b) > int(conv_maxsize):
                            logger.fdebug("Failure to meet the Maximium size threshold - skipping")
                            self._reject("rejected.size_above_max")

        if runtime.current().config.IGNORE_COVERS is True:
            cvrchk = re.sub(r"[\s\s+\_\.]", "", entry["title"]).lower()
            if any(["coversonly" in cvrchk, "coveronly" in cvrchk]):
                logger.fdebug("Cover(s) only detected. Ignoring result.")
                self._reject("rejected.cover_only")

        if nzbprov == "experimental":
            pubdate = entry["pubdate"]
        else:
            try:
                pubdate = entry["updated"]
            except Exception:
                try:
                    pubdate = entry["pubdate"]
                except Exception as e:
                    logger.fdebug("Invalid date found. Unable to continue - skipping result. Error returned: %s" % e)
                    self._reject("invalid.pubdate_missing", cause=e)

        if UseFuzzy == "1" or manga_volume_pass:
            if manga_volume_pass:
                # The store-date comparison exists because a periodical's issue
                # NUMBER recycles across runs -- #6 of a 2016 run and #6 of a
                # 1998 one are both "6" -- so the street date is the tiebreak.
                # A volume number does not recycle, and manga_volume_satisfies()
                # below still has to match it, so here the date adds no
                # disambiguation and only subtracts: digital manga is routinely
                # posted BEFORE the street date ComicVine records (which for a
                # manga volume is often weeks late), and the gate then throws
                # away the one correct file. Observed: "One-Punch Man v06 (2015)
                # (Digital) (BlackManta-Empire)", posted 2016-04-13, rejected
                # against a store date of 2016-04-27.
                logger.fdebug(
                    "[MANGA] Volume pass - the volume number identifies the book,"
                    " ignoring store date comparison entirely."
                )
            else:
                logger.fdebug("Year has been fuzzied for this series, ignoring store date comparison entirely.")
        else:
            if StoreDate is None or StoreDate == "0000-00-00":
                if IssueDate is None or IssueDate == "0000-00-00":
                    logger.fdebug(
                        "Invalid store date & issue date detected - you"
                        " probably should refresh the series or wait for CV"
                        " to correct the data"
                    )
                    self._reject("invalid.reference_date_missing")
                else:
                    stdate = IssueDate
                logger.fdebug("issue date used is : %s" % stdate)
            else:
                stdate = StoreDate
                logger.fdebug("store date used is : %s" % stdate)
            logger.fdebug("date used is : %s" % stdate)

            postdate_int = None
            if all(["DDL" in nzbprov, len(pubdate) == 10]):
                postdate_int = pubdate
                logger.fdebug("[%s] postdate_int (%s): %s" % (nzbprov, type(postdate_int), postdate_int))
            if any([postdate_int is None, type(postdate_int) != int]) or not RSS == "no":
                dateconv = email.utils.parsedate_tz(pubdate)

                try:
                    dateconv2 = datetime.datetime(*dateconv[:6])
                except TypeError as e:
                    logger.warn("Unable to convert timestamp from : %s [%s]" % ((dateconv,), e))
                try:
                    if dateconv[-1] is not None:
                        postdate_int = time.mktime(dateconv[: len(dateconv) - 1]) - dateconv[-1]
                    else:
                        postdate_int = time.mktime(dateconv[: len(dateconv) - 1])
                except Exception as e:
                    logger.warn(
                        "Unable to parse posting date from provider result set"
                        " for : %s. Error returned: %s" % (entry["title"], e)
                    )
                    self._reject("invalid.pubdate_unparseable", cause=e)

            if all([digitaldate != "0000-00-00", digitaldate is not None]):
                i = 0
            else:
                digitaldate_int = "00000000"
                i = 1

            while i <= 1:
                if i == 0:
                    usedate = digitaldate
                else:
                    usedate = stdate
                logger.fdebug("usedate: %s" % usedate)
                issue_converted = datetime.datetime.strptime(usedate.rstrip(), "%Y-%m-%d")
                issue_convert = issue_converted + datetime.timedelta(days=-1)
                try:
                    stamp = time.mktime(issue_convert.timetuple())
                    issconv = format_date_time(stamp)
                except OverflowError as e:
                    logger.fdebug("Error converting the timestamp into a generic format: %s" % e)
                    issconv = issue_convert.strftime("%a, %d %b %Y %H:%M:%S")
                econv = email.utils.parsedate_tz(issconv)
                econv2 = datetime.datetime(*econv[:6])
                try:
                    usedate_int = time.mktime(econv[: len(econv) - 1])
                except OverflowError:
                    logger.fdebug("Unable to convert timestamp to integer format. Forcing things through.")
                    isyear = econv[1]
                    epochyr = "1970"
                    if int(isyear) <= int(epochyr):
                        tm = datetime.datetime(1970, 1, 1)
                        try:
                            usedate_int = int(time.mktime(tm.timetuple()))
                        except Exception as e:
                            logger.warn("[%s] Failed to convert tm of [%s]" % (e, tm))
                            logger.fdebug("issconv: %s" % issconv)
                            diff = issue_convert - tm
                            logger.fdebug("diff: %s" % diff)
                            usedate_int = diff.total_seconds()
                    else:
                        continue
                if i == 0:
                    digitaldate_int = usedate_int
                    digconv2 = econv2
                else:
                    issuedate_int = usedate_int
                    issconv2 = econv2
                i += 1

            try:
                if digitaldate != "0000-00-00" and dateconv2.date() >= digconv2.date():
                    logger.fdebug("%s is after DIGITAL store date of %s" % (pubdate, digitaldate))
                elif dateconv2.date() < issconv2.date():
                    logger.fdebug("[CONV] pubdate: %s  < storedate: %s" % (dateconv2.date(), issconv2.date()))
                    logger.fdebug(
                        "%s is before store date of %s. Ignoring search result"
                        " as this is not the right issue." % (pubdate, stdate)
                    )
                    self._reject("rejected.before_reference_date")
                else:
                    logger.fdebug("[CONV] %s is after store date of %s" % (pubdate, stdate))
            except _EntryRejected:
                raise
            except Exception:
                if digitaldate is not None and all([digitaldate != "0000-00-00", postdate_int >= digitaldate_int]):
                    logger.fdebug("%s is after DIGITAL store date of %s" % (pubdate, digitaldate))
                elif postdate_int < issuedate_int:
                    logger.fdebug("[INT]pubdate: %s  < storedate: %s" % (postdate_int, issuedate_int))
                    logger.fdebug(
                        "%s is before store date of %s. Ignoring search result"
                        " as this is not the right issue." % (pubdate, stdate)
                    )
                    self._reject("rejected.before_reference_date")
                else:
                    logger.fdebug("[INT] %s is after store date of %s" % (pubdate, stdate))
        if "(digital first)" in ComicTitle.lower():
            dig_moving = re.sub(r"\(digital first\)", "", ComicTitle.lower()).strip()
            dig_moving = re.sub(r"[\s+]", " ", dig_moving)
            dig_mov_end = "%s (Digital First)" % dig_moving
            thisentry = dig_mov_end
        else:
            thisentry = ComicTitle

        logger.fdebug("Entry: %s" % thisentry)
        cleantitle = thisentry

        if "mixed format" in cleantitle.lower():
            cleantitle = re.sub("mixed format", "", cleantitle).strip()
            logger.fdebug("removed extra information after issue # that is not necessary: %s" % cleantitle)
        if pack is True and "DDL" in entry["site"]:
            logger.fdebug("parsing pack...")
            ffc = filechecker.FileChecker()
            dnr = ffc.dynamic_replace(entry["series"])
            parsed_comic = {
                "booktype": entry["gc_booktype"],
                "comicfilename": entry["filename"],
                "series_name": entry["series"],
                "series_name_decoded": entry["series"],
                "issueid": None,
                "dynamic_name": dnr["mod_seriesname"],
                "issues": entry["issues"],
                "series_volume": None,
                "alt_series": None,
                "alt_issue": None,
                "issue_year": entry["year"],
                "issue_number": None,
                "scangroup": None,
                "reading_order": None,
                "sub": None,
                "comiclocation": None,
                "parse_status": "success",
            }

        else:
            from comicarr.app.manga.acquisition import booktype_bypasses_format_gates as _manga_bypass

            if pack is not True and not manga_volume_pass and (manga_chapter_target or _manga_bypass(booktype)):
                chapter_release = manga_parser.chapter_release(ComicTitle, match_name, SeriesYear)
            if pack is not True and manga_volume_pass:
                volume_release = manga_parser.volume_release(ComicTitle, match_name, SeriesYear)
            if pack is not True and allow_packs and "DDL" not in nzbprov:
                from comicarr.app.search.packs import parse_pack_title, parse_series_pack_title

                detected_pack = parse_pack_title(ComicTitle)
                if detected_pack is not None and detected_pack["kind"] == "volume":
                    volume_ok = booktype in ("TPB", "HC", "GN", "TPB/GN/HC/One-Shot") or _manga_bypass(booktype)
                    if not volume_ok:
                        detected_pack = None
                if detected_pack is None and _manga_bypass(booktype):
                    detected_pack = parse_series_pack_title(ComicTitle)
            if detected_pack is not None:
                logger.fdebug(
                    "[PACK-DETECT] %s detected as a multi-%s release covering %s"
                    % (ComicTitle, detected_pack["kind"], detected_pack["issues"])
                )
                pack = True
                entry["pack"] = True
                entry["issues"] = detected_pack["issues"]
                entry["series"] = detected_pack["series"]
                entry["year"] = detected_pack["year"]
                if "filename" not in entry:
                    entry["filename"] = entry["title"]
                ffc = filechecker.FileChecker()
                dnr = ffc.dynamic_replace(detected_pack["series"])
                parsed_comic = {
                    "booktype": detected_pack["booktype"],
                    "comicfilename": entry["title"],
                    "series_name": detected_pack["series"],
                    "series_name_decoded": detected_pack["series"],
                    "issueid": None,
                    "dynamic_name": dnr["mod_seriesname"],
                    "issues": detected_pack["issues"],
                    "series_volume": None,
                    "alt_series": None,
                    "alt_issue": None,
                    "issue_year": detected_pack["year"],
                    "issue_number": None,
                    "scangroup": None,
                    "reading_order": None,
                    "sub": None,
                    "comiclocation": None,
                    "parse_status": "success",
                }
            elif chapter_release is not None or volume_release is not None:
                release = chapter_release or volume_release
                parsed_comic = {
                    "booktype": "manga",
                    "comicfilename": ComicTitle,
                    "series_name": release["series"],
                    "series_name_decoded": release["series"],
                    "issueid": None,
                    "series_volume": "v%s" % volume_release["volume"] if volume_release else None,
                    "alt_series": None,
                    "alt_issue": None,
                    "issue_year": release["year"],
                    "issue_number": release.get("chapter"),
                    "scangroup": None,
                    "sub": None,
                    "comiclocation": None,
                    "parse_status": "success",
                }
            else:
                name_read = ComicTitle
                if booktype in book_names.BOOK_TYPES:
                    name_read = book_names.without_volume(ComicTitle, match_name, ComicID)
                p_comic = filechecker.FileChecker(file=name_read, watchcomic=match_name)
                parsed_comic = p_comic.listFiles()
                # A GetComics post names its year in the Year field even when the title has none.
                post_year = str(entry.get("year") or "")
                if parsed_comic["issue_year"] is None and re.fullmatch(r"(19|20)\d{2}", post_year):
                    parsed_comic["issue_year"] = post_year
                if parsed_comic["issue_year"] is None:
                    parsed_comic["issue_year"] = _release_title.bracketed_year(ComicTitle)
                if parsed_comic["issue_year"] is None and (years := _release_title.years_stated(ComicTitle)):
                    # "(1998-2001)" is the whole run. One that ended before this series began is another run.
                    if _year_before(years[1], SeriesYear):
                        parsed_comic["issue_year"] = str(years[1])
                if manga_volume_pass:
                    dated = _VOLUME_THEN_YEAR.fullmatch(parsed_comic["series_volume"] or "")
                    if dated:
                        parsed_comic = dict(parsed_comic, series_volume=dated[1], issue_year=dated[2])

        logger.fdebug("parsed_info: %s" % parsed_comic)
        logger.fdebug(
            "booktype: %s / parsed_booktype: %s [ignore_booktype: %s]"
            % (booktype, parsed_comic["booktype"], ignore_booktype)
        )
        from comicarr.app.manga.acquisition import booktype_bypasses_format_gates

        manga_booktype = booktype_bypasses_format_gates(booktype) or booktype_bypasses_format_gates(
            parsed_comic.get("booktype")
        )
        if parsed_comic["parse_status"] == "success" and (
            all([booktype is None, parsed_comic["booktype"] == "issue"])
            or all([booktype == "Print", parsed_comic["booktype"] == "issue"])
            or all(
                [
                    booktype == "One-Shot",
                    any([parsed_comic["booktype"] == "issue", "One-Shot" in parsed_comic["booktype"]]),
                ]
            )
            or manga_booktype
            or all([booktype != parsed_comic["booktype"], ignore_booktype is True])
            or self._override_reason == "rejected.book_type"
            or re.sub("None", "issue", str(booktype)) in parsed_comic["booktype"]
        ):
            try:
                if manga_volume_pass or manga_chapter_target or booktype_bypasses_format_gates(booktype):
                    # Release names seldom carry the accents or the "\u00d7" of a title.
                    release = chapter_release or volume_release
                    if release and not release.get("other_name") and not match_name.isascii():
                        parsed_comic["series_name"] = parsed_comic["series_name_decoded"] = match_name
                    match_name = manga_parser.plain_letters(match_name)
                    parsed_comic = {
                        key: manga_parser.plain_letters(value) if key in _NAME_KEYS and value else value
                        for key, value in parsed_comic.items()
                    }
                else:
                    # The import goes by the library as well, so what is accepted here also arrives.
                    parsed_comic = LibrarySpelling().of(parsed_comic, [match_name])
                fcomic = filechecker.FileChecker(watchcomic=match_name)
                filecomic = fcomic.matchIT(parsed_comic)
                if manga_volume_pass and filecomic["process_status"] == "fail":
                    for title in without_publisher(parsed_comic["series_name"], is_info.get("Publisher")):
                        filecomic = fcomic.matchIT(
                            dict(parsed_comic, series_name=title, series_name_decoded=title, alt_series=None)
                        )
                        if filecomic["process_status"] != "fail":
                            break
            except Exception as e:
                logger.error("[PARSE-ERROR]: %s" % e)
                self._reject("error.matcher_exception", cause=e)
            else:
                logger.fdebug("match_check: %s" % filecomic)
                if filecomic["process_status"] == "fail":
                    logger.fdebug("%s was not a match to %s (%s)" % (cleantitle, ComicName, SeriesYear))
                    self._reject("rejected.series_mismatch")
                    filecomic = dict(filecomic)
                    filecomic["process_status"] = "match"
                    if not filecomic.get("justthedigits"):
                        filecomic["justthedigits"] = filecomic.get("issue_number") or parsed_comic.get("issue_number")
                elif filecomic["process_status"] == "alt_match":
                    logger.fdebug(
                        "%s was a match due to alternate matching.  Continuing"
                        " to search, but retaining this result just in case." % ComicTitle
                    )
                    alt_match = True
        elif booktype != parsed_comic["booktype"] and ignore_booktype is False:
            logger.fdebug(
                "Booktypes do not match. Looking for %s, this is a %s."
                " Ignoring this result." % (booktype, parsed_comic["booktype"])
            )
            self._reject("rejected.book_type")
            self._reject("rejected.unparseable_title")
        else:
            logger.fdebug("Unable to parse name properly: %s. Ignoring this result" % parsed_comic)
            self._reject("rejected.unparseable_title")

        vers4year = "no"
        vers4vol = "no"
        versionfound = "no"

        if ComicVersion:
            ComVersChk = re.sub("[^0-9]", "", ComicVersion)
            if ComVersChk == "" or ComVersChk == "1":
                ComVersChk = 0
        else:
            ComVersChk = 0

        fndcomicversion = None

        # FileChecker fills in "v1" for a name with no volume at all, and the
        # arms below cannot tell that default from a real v1. Scene releases
        # of modern runs rarely carry a vN, so every one of them failed
        # "Versions wrong" against a v2+ series (Scarlet Witch 002 (2024)
        # against the v4 run, #1643). When the volume is only the default and
        # the series is v2 or later, drop it: the year check decides instead,
        # which keeps other runs of the same name out. A v1 series keeps the
        # default, so its matching is unchanged. Without a year there is
        # nothing to tell the runs apart, so that release still fails. A
        # collected edition keeps the default as its book number; its year is
        # checked below.
        if (
            parsed_comic.get("series_volume_implied")
            and ComVersChk != 0
            and booktype not in ("TPB", "HC", "GN", "TPB/GN/HC/One-Shot")
            and parsed_comic["issue_year"] is not None
            and manga_volume_pass is False
        ):
            logger.fdebug(
                "No volume in the release name; matching %s by year instead of the default v1." % ComicVersion
            )
            parsed_comic = dict(parsed_comic, series_volume=None)

        if parsed_comic["series_volume"] is not None:
            versionfound = "yes"
            if len(parsed_comic["series_volume"][1:]) == 4 and (parsed_comic["series_volume"][1:].isdigit()):
                logger.fdebug("[Vxxxx] Version detected as %s" % (parsed_comic["series_volume"]))
                vers4year = "yes"
                fndcomicversion = parsed_comic["series_volume"]
            elif len(parsed_comic["series_volume"][1:]) == 1 and (parsed_comic["series_volume"][1:].isdigit()):
                logger.fdebug("[Vx] Version detected as %s" % parsed_comic["series_volume"])
                vers4vol = parsed_comic["series_volume"]
                fndcomicversion = parsed_comic["series_volume"]
            # Digits AFTER the v, matching the two arms above. Measuring the
            # whole string here made `v100` 4 characters, so it failed `< 4`
            # although its 3 digits are plainly a volume and not a year. It
            # then matched no arm at all, left fndcomicversion None and lost
            # the year bypass -- One Piece v100, labelled 2021 against a 1997
            # series year, was rejected for it. Four digits after the v is
            # still a year, and is still claimed by the [Vxxxx] arm above.
            elif parsed_comic["series_volume"][1:].isdigit() and len(parsed_comic["series_volume"][1:]) < 4:
                logger.fdebug("[Vxxx] Version detected as %s" % parsed_comic["series_volume"])
                vers4vol = parsed_comic["series_volume"]
                fndcomicversion = parsed_comic["series_volume"]
            elif parsed_comic["series_volume"].isdigit() and len(parsed_comic["series_volume"]) <= 4:
                if len(parsed_comic["series_volume"]) == 4:
                    vers4year = "yes"
                    fndcomicversion = parsed_comic["series_volume"]
                elif len(parsed_comic["series_volume"]) == 1:
                    vers4vol = parsed_comic["series_volume"]
                    fndcomicversion = parsed_comic["series_volume"]

        # Every first run is "v1", so against a series with no later volume a
        # stated v1 does not say which run this is. A year in the name does,
        # and either the issue's year or the run's start year is fine. A manga's
        # v1 is the book number. So is a collected edition's, whose file often
        # carries the later year of a digital edition: only a year from before
        # the series counts against it, unless the name states no volume. For a
        # one-shot only such an early year counts.
        older_book = False
        if booktype in ("TPB", "HC", "GN", "TPB/GN/HC/One-Shot"):
            # Such a year is that of an older edition for every book number.
            older_book = _year_before(parsed_comic["issue_year"], SeriesYear)
            v1_needs_year = bool(parsed_comic.get("series_volume_implied")) or older_book
        elif booktype == "One-Shot":
            v1_needs_year = _year_before(parsed_comic["issue_year"], SeriesYear)
        else:
            v1_needs_year = ComVersChk == 0 and parsed_comic["booktype"] == "issue" and booktype in (None, "Print")
        ambiguous_v1 = (
            v1_needs_year
            and vers4vol != "no"
            and (older_book or int(re.sub("[^0-9]", "", vers4vol)) == 1)
            and parsed_comic["issue_year"] is not None
            and manga_volume_pass is False
        )

        yearmatch = False
        if chapter_release is not None and ComVersChk == 0:
            # A chapter number does not start again every year, and the year may be that of the series.
            yearmatch = not _year_before(parsed_comic["issue_year"], SeriesYear)
        elif ambiguous_v1 and parsed_comic["issue_year"] == str(SeriesYear):
            logger.fdebug("The year is the start year of the series. Bypassing Year Match.")
            yearmatch = True
        elif (vers4vol != "no" or vers4year != "no") and not ambiguous_v1:
            logger.fdebug(
                "Series Year not provided but Series Volume detected of %s. Bypassing Year Match." % fndcomicversion
            )
            yearmatch = True
        elif ComVersChk == 0 and parsed_comic["issue_year"] is None:
            logger.fdebug(
                "Series version detected as V1 (only series in existance with that title). Bypassing Year/Volume check"
            )
            yearmatch = True
        elif (
            any(
                [
                    UseFuzzy == "0",
                    UseFuzzy == "2",
                    UseFuzzy is None,
                    IssDateFix != "no",
                ]
            )
            and parsed_comic["issue_year"] is not None
        ):
            if any(
                [
                    parsed_comic["issue_year"][:-2] == "19",
                    parsed_comic["issue_year"][:-2] == "20",
                ]
            ):
                if str(comyear) == parsed_comic["issue_year"]:
                    logger.fdebug("%s - right years match baby!" % comyear)
                    yearmatch = True
                else:
                    logger.fdebug("%s - not right - years do not match" % comyear)
                    yearmatch = False
                    if UseFuzzy == "2":
                        ComUp = int(ComicYear) + 1
                        ComDwn = int(ComicYear) - 1
                        if str(ComUp) in parsed_comic["issue_year"] or str(ComDwn) in parsed_comic["issue_year"]:
                            logger.fdebug(
                                "Fuzzy Logicd the Year and matched to a year of %s" % parsed_comic["issue_year"]
                            )
                            yearmatch = True
                        else:
                            logger.fdebug("%s Fuzzy logicd the Year and year still did not match." % comyear)
                    if IssDateFix != "no" and UseFuzzy != "2":
                        if IssDateFix == "01" or IssDateFix == "02" or IssDateFix == "03":
                            ComicYearFix = int(ComicYear) - 1
                            if str(ComicYearFix) in parsed_comic["issue_year"]:
                                logger.fdebug(
                                    "Further analysis reveals this was"
                                    " published inbetween Nov-Jan, decreasing"
                                    " year to %s has resulted in a match!" % ComicYearFix
                                )
                                yearmatch = True
                            else:
                                logger.fdebug("%s- not the right year." % comyear)
                        else:
                            ComicYearFix = int(ComicYear) + 1
                            if str(ComicYearFix) in parsed_comic["issue_year"]:
                                logger.fdebug(
                                    "Further analysis reveals this was"
                                    " published inbetween Nov-Jan, incrementing"
                                    " year to %s has resulted in a match!" % ComicYearFix
                                )
                                yearmatch = True
                            else:
                                logger.fdebug("%s - not the right year." % comyear)
        elif UseFuzzy == "1":
            yearmatch = True

        if yearmatch is False and pack is False:
            self._reject("rejected.year_mismatch")

        if (
            chapter_release is not None
            and configured.issuedigits(chapter_release["chapter"]) == intIss
            and not _pack_membership.chapter_satisfies(IssueID, chapter_release["volume"])
        ):
            self._reject("rejected.volume_mismatch")

        annualize = False
        if "annual" in ComicName.lower():
            logger.fdebug("IssueID of : %s This is an annual...let's adjust." % IssueID)
            annualize = True

        D_ComicVersion = 1
        F_ComicVersion = None

        if versionfound == "yes" or annualize is True:
            logger.fdebug("volume detection commencing - adjusting length.")
            logger.fdebug("watch comicversion is %s" % ComicVersion)
            logger.fdebug("version found: %s" % fndcomicversion)
            logger.fdebug("vers4year: %s" % vers4year)
            logger.fdebug("vers4vol: %s" % vers4vol)

            if vers4year != "no" or vers4vol != "no":
                if ComVersChk == 0:
                    D_ComicVersion = 1
                else:
                    D_ComicVersion = ComVersChk

            S_ComicVersion = 0
            if all([SeriesYear is not None, annualize is False]):
                S_ComicVersion = str(SeriesYear)

            if fndcomicversion:
                F_ComicVersion = re.sub("[^0-9]", "", fndcomicversion)
                if F_ComicVersion == "0":
                    if annualize is True:
                        F_ComicVersion = parsed_comic["issue_year"]
                    else:
                        F_ComicVersion = "1"
            else:
                F_ComicVersion = "1"

            logger.fdebug("FCVersion: %s" % F_ComicVersion)
            logger.fdebug("DCVersion: %s" % D_ComicVersion)
            logger.fdebug("SCVersion: %s" % S_ComicVersion)
            logger.fdebug("ComicYear: %s" % ComicYear)

            # fndcomicversion or the parsed volume: the version arms above only
            # recognise an all-digit vNN, so a FRACTIONAL volume leaves
            # fndcomicversion None even though FileChecker parsed `v01.5`
            # perfectly well. The comparison then failed and the half volume
            # this branch exists to accept was rejected before the post-gate
            # fallback could run.
            parsed_volume = fndcomicversion or parsed_comic.get("series_volume")
            if manga_volume_pass and manga_volume_satisfies(parsed_volume, findcomiciss):
                # "vNN" means different things in the two formats. In a comic
                # release it is which RUN of the series this is (Amazing
                # Spider-Man v2), which is why the arms below compare it to the
                # series' ComicVersion or year. In manga it is which BOOK --
                # volume 30 of one continuous series -- so the only meaningful
                # comparison is against the volume being searched for.
                #
                # Without this, a manga volume matches only when the series'
                # ComicVersion happens to equal the volume number, i.e. volume 1
                # of a v1 series, and every later volume is discarded with
                # "Versions wrong" despite being the exact release requested.
                logger.fdebug("[MANGA] volume %s matches the volume searched for" % fndcomicversion)
            elif all(
                [
                    annualize is True,
                    parsed_comic["issue_number"] is not None,
                ]
            ) and any(
                [
                    int(ComicYear) == int(F_ComicVersion),
                    int(ComicYear) == int(parsed_comic["issue_number"]),
                ]
            ):
                logger.fdebug(
                    "We matched on versions for annuals %s (%s = %s = %s)"
                    % (ComicYear, fndcomicversion, F_ComicVersion, parsed_comic["issue_number"])
                )
            elif all(
                [
                    booktype != "TPB",
                    booktype != "HC",
                    booktype != "GN",
                    booktype != "TPB/GN/HC/One-Shot",
                ]
            ) and (int(F_ComicVersion) == int(D_ComicVersion) or int(F_ComicVersion) == int(S_ComicVersion)):
                logger.fdebug("We matched on versions...%s" % fndcomicversion)
            else:
                if any(
                    [
                        booktype == "TPB",
                        booktype == "HC",
                        booktype == "GN",
                        booktype == "TPB/GN/HC/One-Shot",
                    ]
                ) and any(
                    [
                        all([int(F_ComicVersion) == int(findcomiciss) and filecomic["justthedigits"] is None]),
                        all([int(F_ComicVersion) == int(findcomiciss) and ComicYear == parsed_comic["issue_year"]]),
                    ]
                ):
                    logger.fdebug(
                        "%s detected - reassigning volume %s to match as the"
                        " issue number based on Volume" % (booktype, fndcomicversion)
                    )
                else:
                    logger.fdebug("Versions wrong. Ignoring possible match.")
                    self._reject("rejected.volume_mismatch")

        if (
            manga_volume_pass
            and series_kind.provider_of(ComicID) is series_kind.SeriesProvider.COMICVINE
            and _other_edition(entry["title"], is_info.get("manga_names") or (match_name,))
        ):
            self._reject("rejected.book_type")

        downloadit = False

        if pack is True and any(["DDL" in nzbprov, detected_pack is not None]):
            logger.fdebug("[PACK-QUEUE] %s Pack detected for %s." % (nzbprov, entry["filename"]))

            pack_issuelist = None
            issueid_info = None
            try:
                if not entry["title"].startswith("0-Day Comics Pack"):
                    # Collected editions are left alone: their years are often those of the reprint.
                    other_run = (
                        self._override_reason is None
                        and UseFuzzy not in ("1", "2")
                        and booktype not in ("TPB", "HC", "GN", "One-Shot")
                        and parsed_comic["booktype"] == "issue"
                        and _pack_membership.is_other_run(
                            parsed_comic["comicfilename"],
                            entry.get("year"),
                            ComicID,
                            SeriesYear,
                            StoreDate,
                            IssueDate,
                            digitaldate,
                        )
                    )
                    pack_issuelist = entry["issues"]
                    pack_kind = detected_pack["kind"] if detected_pack is not None else "issue"
                    pack_ref = entry["id"] if "id" in entry else entry["link"]
                    issueid_info = _pack_membership.issue_find_ids(
                        ComicName,
                        ComicID,
                        pack_issuelist,
                        IssueNumber,
                        pack_ref,
                        kind=pack_kind,
                        span_end=(detected_pack or {}).get("year_end"),
                        claim=not other_run,
                    )
                    if issueid_info["valid"] is not True:
                        logger.fdebug("Issue Number %s does NOT exist within this pack. Skipping" % IssueNumber)
                        self._reject("rejected.pack_issue_absent")
                    elif other_run:
                        logger.fdebug(
                            "[PACK-YEARS] %s is a pack of another run than %s (%s)."
                            % (parsed_comic["comicfilename"], ComicName, SeriesYear)
                        )
                        self._reject("rejected.year_mismatch")
                    else:
                        logger.info("Issue Number %s exists within pack. Continuing." % IssueNumber)
            except _EntryRejected:
                raise
            except Exception as e:
                logger.error("Unable to identify pack range for %s. Error returned: %s" % (entry["title"], e))
                self._reject("error.pack_lookup_exception", cause=e)
            nowrite = False
            if "DDL" in nzbprov:
                if "GetComics" in nzbprov and RSS == "yes":
                    entry["id"] = entry["link"]
                    entry["link"] = "https://getcomics.info/?p=" + str(entry["id"])
                    entry["filename"] = entry["title"]
                nzbid = entry["id"]
            else:
                nzbid = generate_id(provider_stat, entry["link"], ComicName, guid=entry.get("id"))
            if all([manual is not True, alt_match is False]):
                downloadit = True
            else:
                for x in self._accepted:
                    if (
                        all(
                            [
                                x["link"] == entry["link"],
                                x["tmpprov"] == tmpprov,
                            ]
                        )
                        or all([x["nzbid"] == nzbid, x["newznab"] == newznab_host])
                        or all([x["nzbid"] == nzbid, x["torznab"] == torznab_host])
                    ):
                        nowrite = True
                        break

            if nowrite is False:
                if any(
                    [
                        nzbprov == "experimental",
                        "newznab" in nzbprov,
                    ]
                ):
                    tprov = nzbprov
                    kind = "usenet"
                    if newznab_host is not None:
                        tprov = newznab_host[0]
                else:
                    tprov = nzbprov
                    kind = "torrent"
                    if torznab_host is not None:
                        tprov = torznab_host[0]

                return _AcceptedMatch(
                    {
                        "ComicName": ComicName,
                        "ComicID": ComicID,
                        "IssueID": IssueID,
                        "ComicVolume": ComicVersion,
                        "IssueNumber": IssueNumber,
                        "IssueDate": IssueDate,
                        "comyear": comyear,
                        "pack": True,
                        "pack_numbers": pack_issuelist,
                        "pack_issuelist": issueid_info,
                        "modcomicname": entry["title"],
                        "oneoff": oneoff,
                        "nzbprov": nzbprov,
                        "nzbtitle": entry["title"],
                        "nzbid": nzbid,
                        "provider": tprov,
                        "link": entry["link"],
                        "pubdate": pubdate,
                        "size": comsize_m,
                        "tmpprov": tmpprov,
                        "kind": kind,
                        "SARC": SARC,
                        "booktype": booktype,
                        "IssueArcID": IssueArcID,
                        "newznab": newznab_host,
                        "torznab": torznab_host,
                        "downloadit": downloadit,
                        "ComicTitle": ComicTitle,
                        "entry": entry,
                        "provider_stat": provider_stat,
                    },
                    "pack",
                )
            self._reject("blocked.duplicate")
        else:
            if filecomic["process_status"] == "match":
                if cmloopit != 4:
                    logger.fdebug("issue we are looking for is : %s" % findcomiciss)
                    logger.fdebug("integer value of issue we are looking for : %s" % intIss)
                else:
                    if intIss is None and all(
                        [
                            booktype == "One-Shot",
                            configured.issuedigits(parsed_comic["issue_number"]) == 1000,
                        ]
                    ):
                        intIss = 1000
                    else:
                        if annualize is True:
                            # Only a search for annual 1 leaves the number out of its query.
                            # "Annual 98 (1998)" gives the year instead.
                            number = parsed_comic["issue_number"]
                            is_year = bool(number) and number == str(parsed_comic["issue_year"])[-2:]
                            intIss = configured.issuedigits(number) if is_year else 1000
                        else:
                            intIss = 9999999999
                if filecomic["justthedigits"] is not None:
                    logger.fdebug("issue we found for is : %s" % filecomic["justthedigits"])
                    if annualize is True and len(re.sub("[^0-9]", "", filecomic["justthedigits"]).strip()) == 4:
                        comintIss = 1000
                    else:
                        comintIss = configured.issuedigits(filecomic["justthedigits"])
                    # Marvel numbered some issues "8.NOW"; that is still issue 8.
                    now_issue = re.fullmatch(r"(\d+)[\s.]*now", filecomic["justthedigits"].strip(), re.IGNORECASE)
                    if now_issue and comintIss != intIss:
                        comintIss = configured.issuedigits(now_issue.group(1))
                    if not configured.is_numbered(IssueNumber or "1") and not configured.same_issue_number(
                        filecomic["justthedigits"], IssueNumber
                    ):
                        # The wanted issue is called "FCBD", say, and this one "HC".
                        comintIss = 11111111111
                    logger.fdebug("integer value of issue we have found : %s" % comintIss)
                else:
                    comintIss = 11111111111

                if filecomic["justthedigits"] is None:
                    pc_in = None
                else:
                    pc_in = configured.issuedigits(filecomic["justthedigits"])
                if manga_volume_pass and pc_in is not None:
                    # "<series> 005" and "<series> v05 c005" are chapters; a volume has no issue number.
                    self._reject("rejected.issue_mismatch")
                if (
                    all([intIss is not None, comintIss is not None])
                    and int(intIss) == int(comintIss)
                    or (
                        any(
                            [
                                filecomic["booktype"] == "TPB",
                                filecomic["booktype"] == "GN",
                                filecomic["booktype"] == "HC",
                                filecomic["booktype"] == "TPB/GN/HC/One-Shot",
                            ]
                        )
                        and all(
                            [
                                chktpb != 0,
                                pc_in is None,
                                configured.issuedigits(F_ComicVersion) == intIss,
                            ]
                        )
                    )
                    or (
                        any(
                            [
                                filecomic["booktype"] == "TPB",
                                filecomic["booktype"] == "GN",
                                filecomic["booktype"] == "HC",
                                filecomic["booktype"] == "TPB/GN/HC/One-Shot",
                            ]
                        )
                        and all(
                            [
                                chktpb == 2,
                                pc_in is None,
                                cmloopit == 1,
                            ]
                        )
                    )
                    or all([cmloopit == 4, findcomiciss is None, pc_in is None])
                    or all([cmloopit == 4, findcomiciss is None, pc_in == 1])
                    or all([cmloopit == 4, findcomiciss == 1, pc_in is None])
                    or all(
                        [
                            manga_volume_pass,
                            pc_in is None,
                            manga_volume_satisfies(
                                filecomic.get("volume") or filecomic.get("series_volume"),
                                findcomiciss,
                            ),
                        ]
                    )
                ):
                    nowrite = False
                    logger.info(
                        "[nzbprov:%s] provider_stat: %s"
                        % (
                            nzbprov,
                            provider_stat,
                        )
                    )
                    if nzbprov == "torznab" or provider_stat["type"] == "torznab":
                        nzbid = generate_id(provider_stat, entry["id"], ComicName)
                    elif "DDL" in nzbprov:
                        if "GetComics" in nzbprov:
                            if RSS == "yes":
                                entry["id"] = entry["link"]
                                entry["link"] = "https://getcomics.info/?p=" + str(entry["id"])
                                entry["filename"] = entry["title"]
                            if "/cat/" in entry["link"]:
                                entry["link"] = "https://getcomics.info/?p=%s" % entry["id"]
                        entry["title"] = entry["filename"]
                        nzbid = entry["id"]
                    else:
                        try:
                            logger.fdebug("title_id: %s" % (entry["id"],))
                            if "details" in entry["id"]:
                                nzbid = generate_id(provider_stat, entry["id"], ComicName)
                            else:
                                nzbid = generate_id(provider_stat, entry["link"], ComicName, guid=entry.get("id"))
                        except Exception:
                            nzbid = generate_id(provider_stat, entry["link"], ComicName)
                    if all([manual is not True, alt_match is False]):
                        downloadit = True
                    else:
                        for x in self._accepted:
                            if (
                                all(
                                    [
                                        x["link"] == entry["link"],
                                        x["tmpprov"] == tmpprov,
                                    ]
                                )
                                or all(
                                    [
                                        x["nzbid"] == nzbid,
                                        x["newznab"] == newznab_host,
                                    ]
                                )
                                or all(
                                    [
                                        x["nzbid"] == nzbid,
                                        x["torznab"] == torznab_host,
                                    ]
                                )
                            ):
                                nowrite = True
                                break

                    if annualize is True:
                        modcomicname = "%s Annual" % ComicName
                    else:
                        modcomicname = ComicName

                    if IssueID is None:
                        cyear = ComicYear
                    else:
                        cyear = comyear

                    if nowrite is False:
                        if any(
                            [
                                nzbprov == "experimental",
                                "newznab" in nzbprov,
                                provider_stat["type"] == "newznab",
                            ]
                        ):
                            tprov = nzbprov
                            kind = "usenet"
                            if newznab_host is not None:
                                tprov = newznab_host[0]
                        else:
                            kind = "torrent"
                            tprov = nzbprov
                            if torznab_host is not None:
                                tprov = torznab_host[0]

                        return _AcceptedMatch(
                            {
                                "ComicName": ComicName,
                                "ComicID": ComicID,
                                "IssueID": IssueID,
                                "ComicVolume": ComicVersion,
                                "IssueNumber": IssueNumber,
                                "IssueDate": IssueDate,
                                "comyear": cyear,
                                "pack": False,
                                "pack_numbers": None,
                                "pack_issuelist": None,
                                "modcomicname": modcomicname,
                                "oneoff": oneoff,
                                "nzbprov": nzbprov,
                                "provider": tprov,
                                "nzbtitle": entry["title"],
                                "nzbid": nzbid,
                                "link": entry["link"],
                                "pubdate": pubdate,
                                "size": comsize_m,
                                "tmpprov": tmpprov,
                                "kind": kind,
                                "booktype": booktype,
                                "SARC": SARC,
                                "IssueArcID": IssueArcID,
                                "newznab": newznab_host,
                                "torznab": torznab_host,
                                "downloadit": downloadit,
                                "ComicTitle": ComicTitle,
                                "entry": entry,
                                "provider_stat": provider_stat,
                            },
                            "standard",
                        )
                    self._reject("blocked.duplicate")
        if alt_match:
            self._reject("rejected.alternate_series")
        self._reject("rejected.issue_mismatch")
