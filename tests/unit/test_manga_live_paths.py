#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Live-path wiring for manga sync, blended search, and bare-number settings."""

import ast
import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from comicarr.app.core import runtime
from comicarr.app.library.filechecker import FileChecker
from comicarr.app.manga.acquisition import search_plan_for_series, search_terms_for_target
from comicarr.app.manga.ledger import volume_numbers_match
from comicarr.app.manga.parse import parse_in_series_context, parse_kwargs_for_series
from comicarr.app.manga.sync import arm_manga_sync_job, next_interval_run
from comicarr.app.search import engine as search
from comicarr.app.search.engine import _build_manga_search_terms
from comicarr.app.search.evaluation import manga_volume_satisfies
from comicarr.app.search.rss_feeds import mangaCheck

_LIFECYCLE_PATH = Path(__file__).resolve().parents[2] / "comicarr" / "app" / "core" / "lifecycle.py"
_SEARCH_PATH = Path(__file__).resolve().parents[2] / "comicarr" / "app" / "search" / "engine.py"


def _is_search_init(func):
    """Match both `search_init(...)` and `search.search_init(...)` call forms."""
    if isinstance(func, ast.Name):
        return func.id == "search_init"
    return isinstance(func, ast.Attribute) and func.attr == "search_init"


def _is_search_init_or_nzb(func):
    """Match a call to either search_init(...) or NZB_SEARCH(...)."""
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
    return name in {"search_init", "NZB_SEARCH"}


def _search_init_call_keywords(function_name, path):
    """Keyword names passed to every search_init() call inside `function_name`.

    search_init() is reached only through provider configuration and a global
    search lock, so the wiring is asserted from source instead -- the same
    approach test_init_arms_manga_sync_after_pause() takes.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or node.name != function_name:
            continue
        return [
            {kw.arg for kw in call.keywords}
            for call in ast.walk(node)
            if isinstance(call, ast.Call) and _is_search_init(call.func)
        ]
    raise AssertionError("%s not found in %s" % (function_name, path.name))


def test_next_interval_run_fires_now_when_overdue():
    now = 1_700_000_000
    when = next_interval_run(now - 3600, 30, now_ts=now)
    assert when == datetime.datetime.utcfromtimestamp(now)


def test_next_interval_run_waits_out_the_remaining_interval():
    now = 1_700_000_000
    when = next_interval_run(now - 600, 30, now_ts=now)
    assert when == datetime.datetime.utcfromtimestamp(now + 1200)


def test_arm_manga_sync_job_modifies_next_run_unless_paused():
    scheduler = MagicMock()
    when = arm_manga_sync_job(scheduler, "Waiting", None, 60)
    scheduler.modify.assert_called_once_with(next_run_time=when)
    scheduler.reset_mock()
    assert arm_manga_sync_job(scheduler, "Paused", None, 60) is None
    scheduler.modify.assert_not_called()


def test_init_arms_manga_sync_after_pause():
    tree = ast.parse(_LIFECYCLE_PATH.read_text(encoding="utf-8"))
    source = _LIFECYCLE_PATH.read_text(encoding="utf-8")
    assert "manga_sync_job.pause()" in source
    assert "arm_manga_sync_job" in source
    helper_ids = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id == "_add_recurring_job":
            for keyword in node.keywords:
                if keyword.arg == "id" and isinstance(keyword.value, ast.Constant):
                    helper_ids.add(keyword.value.value)
    assert "manga_sync" in helper_ids


def test_blended_plan_skips_chapters_inside_released_volumes():
    series = {"MonitorMode": "blended"}
    issues = [
        {"IssueID": "md-x-ch1", "ChapterNumber": "1", "VolumeNumber": "1", "Status": "Wanted"},
        {"IssueID": "md-x-ch2", "ChapterNumber": "2", "VolumeNumber": "1", "Status": "Wanted"},
        {"IssueID": "md-x-ch100", "ChapterNumber": "100", "VolumeNumber": "2", "Status": "Wanted"},
        {"IssueID": "md-x-ch101", "ChapterNumber": "101", "VolumeNumber": None, "Status": "Wanted"},
    ]
    targets = search_plan_for_series(series, issues)
    kinds = {(item["kind"], str(item.get("number"))) for item in targets}
    assert ("volume", "1") in kinds
    assert ("volume", "2") in kinds
    assert ("chapter", "101") in kinds
    assert ("chapter", "1") not in kinds
    assert ("chapter", "2") not in kinds


def test_volumes_mode_does_not_search_wanted_chapters():
    series = {"MonitorMode": "volumes"}
    issues = [
        {"IssueID": "md-x-ch1", "ChapterNumber": "1", "VolumeNumber": "1", "Status": "Wanted"},
    ]
    targets = search_plan_for_series(series, issues)
    assert targets == [{"kind": "volume", "number": "1"}]


def test_owned_volume_drops_that_volume_from_the_plan():
    series = {"MonitorMode": "blended"}
    issues = [
        {"IssueID": "md-x-v1", "ChapterNumber": None, "VolumeNumber": "1", "Status": "Downloaded"},
        {"IssueID": "md-x-ch2", "ChapterNumber": "20", "VolumeNumber": "2", "Status": "Wanted"},
        {"IssueID": "md-x-ch21", "ChapterNumber": "21", "VolumeNumber": None, "Status": "Wanted"},
    ]
    targets = search_plan_for_series(series, issues)
    assert {"kind": "volume", "number": "1"} not in targets
    assert {"kind": "volume", "number": "2"} in targets
    assert any(item.get("id") == "md-x-ch21" for item in targets)


def test_manga_check_searches_blended_targets_not_every_wanted_chapter():
    series = {
        "ComicID": "md-abc",
        "ComicName": "One Piece",
        "ComicYear": "1999",
        "ComicPublisher": "Shueisha",
        "AlternateSearch": None,
        "UseFuzzy": None,
        "ComicVersion": None,
        "ComicName_Filesafe": "One Piece",
        "MonitorMode": "blended",
    }
    issues = [
        {"ComicID": "md-abc", "IssueID": "md-abc-ch1", "ChapterNumber": "1", "VolumeNumber": "1", "Status": "Wanted"},
        {
            "ComicID": "md-abc",
            "IssueID": "md-abc-ch100",
            "ChapterNumber": "100",
            "VolumeNumber": None,
            "Status": "Wanted",
        },
    ]
    with (
        patch.object(runtime.current(), "config", MagicMock(FAILED_DOWNLOAD_HANDLING=False, FAILED_AUTO=False)),
        patch("comicarr.app.search.rss_feeds.series_service") as mock_helpers,
        patch("comicarr.app.search.rss_feeds.db") as mock_db,
        patch("comicarr.app.search.engine.search_init") as mock_search,
    ):
        mock_db.select_all.side_effect = [[series], issues, []]
        mock_helpers.issue_status.return_value = False
        mangaCheck()

    assert mock_search.call_count == 2
    volume_call = mock_search.call_args_list[0]
    chapter_call = mock_search.call_args_list[1]
    assert volume_call.kwargs["volume_number"] == "1"
    assert volume_call.kwargs.get("chapter_number") in (None, "")
    assert chapter_call.kwargs["chapter_number"] == "100"
    assert chapter_call.kwargs.get("volume_number") in (None, "")
    assert volume_call.kwargs["booktype"] == "manga"


def test_build_manga_search_terms_is_exclusive_volume_or_chapter():
    volume_terms = _build_manga_search_terms("One Piece", None, "10")
    assert volume_terms == ["One Piece v10", "One Piece vol 10"]
    chapter_terms = _build_manga_search_terms("One Piece", "1161", "103")
    assert "One Piece c1161" in chapter_terms
    assert "One Piece chapter 1161" in chapter_terms
    assert not any("v103" in term for term in chapter_terms)


def test_parse_in_series_context_uses_persisted_volumes_mode():
    result = parse_in_series_context(
        "Naruto 12.cbr",
        series={"BareNumberMode": "volumes"},
        filenames=["Naruto 12.cbr", "Naruto 13.cbr"],
    )
    assert result["volume_number"] == 12
    assert result["chapter_number"] is None


def test_parse_kwargs_auto_passes_folder_bare_numbers():
    kwargs = parse_kwargs_for_series(
        {"BareNumberMode": "auto"},
        ["Naruto 1.cbr", "Naruto 2.cbr", "Naruto v10.cbz"],
        volume_count=72,
        chapter_count=700,
    )
    assert kwargs["bare_number_mode"] == "auto"
    assert kwargs["bare_numbers"] == ["1", "2"]
    assert kwargs["volume_count"] == 72


def test_a_manga_rescan_reads_folder_siblings_and_the_ledger_once():
    from comicarr.app.manga import parse, rescan

    names = ["Naruto %d.cbr" % number for number in range(1, 21)]
    issues = [{"VolumeNumber": str(number)} for number in range(1, 23)]
    with (
        patch.object(parse, "collect_folder_bare_numbers", wraps=parse.collect_folder_bare_numbers) as siblings,
        patch.object(parse, "ledger_counts_from_issues", wraps=parse.ledger_counts_from_issues) as ledger,
    ):
        parsed = rescan.parse_folder_files({"ComicName": "Naruto"}, names, issues=issues)

    assert [result["volume_number"] for _path, result in parsed] == list(range(1, 21))
    assert (siblings.call_count, ledger.call_count) == (1, 1)


def test_searchforissue_passes_manga_numbers_to_search_init():
    """searchforissue() must supply the numbers manga search terms are built from.

    search_init() turns chapter_number/volume_number into "<series> v01" or
    "<series> c001" via _build_manga_search_terms(). Omit them and that helper
    receives (None, None) and returns [], so a manga Series is searched by
    issue number and volume-named releases are never queried -- silently, with
    no [SEARCH-MANGA] line to show for it.
    """
    calls = _search_init_call_keywords("searchforissue", _SEARCH_PATH)
    assert calls, "searchforissue() no longer calls search_init()"
    for keywords in calls:
        assert "content_type" in keywords
        assert "chapter_number" in keywords
        assert "volume_number" in keywords


def test_manga_volume_satisfies_defers_to_the_ledger_comparison():
    """Acceptance asks the ledger; it does not carry its own volume rules.

    The spellings and edge cases are covered once, in test_manga_ledger.py.
    This only pins that acceptance uses that comparison -- a second copy here
    is exactly how the two would drift apart.
    """
    assert manga_volume_satisfies("v01", "1") is volume_numbers_match("v01", "1")
    assert manga_volume_satisfies("v02", "1") is volume_numbers_match("v02", "1")
    assert manga_volume_satisfies(None, "1") is False


def test_nzb_search_accepts_and_receives_manga_volume_terms():
    """The bare-volume signal must reach NZB_SEARCH, or the suffix is appended.

    NZB_SEARCH builds "<series>%20<issue>" for anything with an IssueNumber. A
    manga volume target already carries its number in the name, so without this
    parameter the query becomes "<series> v01 001" and matches nothing.
    """
    tree = ast.parse(_SEARCH_PATH.read_text(encoding="utf-8"))
    signature = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "NZB_SEARCH")
    assert "manga_volume_terms" in {arg.arg for arg in signature.args.kwonlyargs + signature.args.args}

    handoff = next(
        node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "search_the_matrix"
    )
    passed = {
        kw.arg
        for call in ast.walk(handoff)
        if isinstance(call, ast.Call) and _is_search_init_or_nzb(call.func)
        for kw in call.keywords
    }
    assert "manga_volume_terms" in passed


def test_manga_rss_path_passes_manga_numbers_to_search_init():
    """The RSS lane already honours the contract; it guards against regression."""
    rss_path = Path(__file__).resolve().parents[2] / "comicarr" / "app" / "search" / "rss_feeds.py"
    calls = _search_init_call_keywords("mangaCheck", rss_path)
    assert calls, "mangaCheck() no longer calls search_init()"
    for keywords in calls:
        assert {"content_type", "chapter_number", "volume_number"} <= keywords


def test_gen_altnames_shreds_a_volume_term_carried_in_alternatesearch():
    """Characterises WHY volume terms cannot ride AlternateSearch.

    gen_altnames() splits that string on `!` and `#` (and reads `!!` as an
    alt-priority marker), so a series whose title contains one never survives
    the round trip. This is the reason manga_volume_altnames() builds the terms
    from the finished name list instead.
    """
    names = [x["ComicName"] for x in search.gen_altnames("Gantz!", "Gantz! v01", None, "want")]
    assert "Gantz! v01" not in names


def test_manga_volume_altnames_leaves_no_bare_name_to_search_by_issue_number():
    """Every pass for a volume target must be a volume query.

    NZB_SEARCH appends the issue number to any name that is not a volume term,
    and search_the_matrix stops on the first hit -- so leaving the bare series
    name in the list lets "One-Punch Man 030", a CHAPTER release, snatch the
    volume 30 row before the v30 pass ever runs.
    """
    altnames = [
        {"ComicName": "One-Punch Man", "unaltered_ComicName": "One-Punch Man"},
        {"ComicName": "Onepunchman", "unaltered_ComicName": "Onepunchman"},
    ]

    entries, terms = search.manga_volume_altnames(altnames, "30")

    assert [x["ComicName"] for x in entries] == [
        "One-Punch Man v30",
        "One-Punch Man vol 30",
        "Onepunchman v30",
        "Onepunchman vol 30",
    ]
    # alternates keep their coverage rather than being dropped
    assert terms == {
        "One-Punch Man v30": "One-Punch Man",
        "One-Punch Man vol 30": "One-Punch Man",
        "Onepunchman v30": "Onepunchman",
        "Onepunchman vol 30": "Onepunchman",
    }


def test_manga_volume_altnames_keeps_a_bang_title_unsplit():
    """ "Gantz!" and "Working!!" must produce a usable volume term.

    The term is what NZB_SEARCH looks up to decide this is a volume pass, and
    what the matcher maps back to the real series name. A split term matches
    neither, so the lookup silently misses and the pass reverts to an
    issue-number search.
    """
    altnames = search.gen_altnames("Gantz!", None, None, "want")

    entries, terms = search.manga_volume_altnames(altnames, "1")

    assert [x["ComicName"] for x in entries] == ["Gantz! v01", "Gantz! vol 01"]
    assert terms["Gantz! v01"] == "Gantz!"


def test_manga_volume_altnames_falls_back_when_no_term_can_be_built():
    """An unusable volume number must not leave the series unsearchable."""
    altnames = [{"ComicName": "Berserk", "unaltered_ComicName": "Berserk"}]

    entries, terms = search.manga_volume_altnames(altnames, None)

    assert entries == altnames
    assert terms == {}


def test_half_volume_keeps_its_fraction_through_search_and_match():
    """A v01.5 release must be searched for, parsed, and accepted.

    _pad_volume() used to truncate through int(), so a 1.5 volume searched
    "v01" and then failed the exact volume comparison (1 against 1.5) -- the
    row could never snatch.
    """
    assert search_terms_for_target("Kanojo", {"kind": "volume", "number": "1.5"}) == ["Kanojo v01.5", "Kanojo vol 01.5"]
    # whole volumes keep their existing zero-padded form
    assert search_terms_for_target("Kanojo", {"kind": "volume", "number": "2"}) == ["Kanojo v02", "Kanojo vol 02"]

    assert volume_numbers_match("v01.5", "1.5") is True
    # and the truncated form must NOT satisfy the half volume
    assert volume_numbers_match("v01", "1.5") is False


@pytest.mark.parametrize(
    "name, volume, number",
    [
        ("Kanojo v01.5 (2020) (Digital)", "v01.5", ".5"),
        ("Kanojo v01 (2020) (Digital)", "v01", None),
        ("Kanojo v01", "v01", None),
        # What follows a dot here is the year or the issue.
        ("Kanojo.v01.2020.Digital", "v01", None),
        ("Kanojo.Vol.01.2020.Digital", "v01", None),
        ("Kanojo.v2020.007.2021.Digital", "v2020", "007"),
        ("Kanojo.v2.007.2021.Digital", "v2", "007"),
    ],
)
def test_filechecker_reads_only_a_short_fraction_into_the_volume(monkeypatch, name, volume, number):
    config = SimpleNamespace(IGNORE_SEARCH_WORDS=[], ANNUALS_ON=False, READ2FILENAME=False, ENABLE_TORRENTS=False)
    monkeypatch.setattr(runtime.current(), "config", config)
    parsed = FileChecker(file=name + ".cbz").listFiles()
    assert (parsed["series_name"], parsed["series_volume"], parsed["issue_number"]) == ("Kanojo", volume, number)


@pytest.mark.parametrize(
    "name, chapter",
    [
        ("Kanojo.c048.2026.Digital.1r0n", "048"),
        ("Kanojo.Ch.048.2026.WEB", "048"),
        ("Kanojo.Chapter.48.2026.Digital", "48"),
        ("Kanojo.v05.c048.2026.Digital", "048"),
        ("Kanojo.c048.5.2026.Digital", "048.5"),
        ("Kanojo c048.5 (2026) (Digital)", "048.5"),
        ("Kanojo c048.25 (2026)", "048.25"),
        ("Kanojo c048 (2026) (Digital)", "048"),
        ("Kanojo c048", "048"),
    ],
)
def test_filechecker_reads_only_a_short_fraction_into_the_chapter(monkeypatch, name, chapter):
    """ "048.2026" was downloaded and then filed nowhere, because no series has such a chapter."""
    config = SimpleNamespace(IGNORE_SEARCH_WORDS=[], ANNUALS_ON=False, READ2FILENAME=False, ENABLE_TORRENTS=False)
    monkeypatch.setattr(runtime.current(), "config", config)
    parsed = FileChecker(file=name + ".cbz").listFiles()
    assert parsed["issue_number"] == chapter


def test_search_init_wires_volume_queries_instead_of_alternatesearch():
    """The wiring the two findings above depend on, asserted at the seam.

    search_init() is reached only through provider configuration and a global
    search lock, so this is asserted from source -- the same approach
    test_manga_volume_arm_precedes_the_comic_version_comparison() takes.
    """
    source = _SEARCH_PATH.read_text(encoding="utf-8")

    # both rss and api rewrite the finished name list once per searchmode,
    # before the provider × padding loops iterate it (#957 hoisted the call).
    rewrite = "altnames, manga_volume_terms = manga_volume_altnames(altnames, volume_number)"
    assert source.count(rewrite) == 1, "search_init no longer rewrites altnames for volume targets"
    rewrite_at = source.index(rewrite)
    mode_loop = source.index("while srchloop <= searchcnt:")
    provider_loop = source.index("while tmp_prov_count > prov_count:")
    assert mode_loop < rewrite_at < provider_loop, (
        "volume altnames must be rewritten once per rss/api pass, before providers iterate them"
    )

    # gen_altnames() splits AlternateSearch on "!" and "#", so no generated term goes through it
    assert "manga_alt_str" not in source, "manga terms are being injected into AlternateSearch again"


def test_a_multi_digit_fraction_survives_padding():
    """A volume/chapter fraction is carried as text, not through float rounding.

    `round(value % 1, 1)` keeps only ONE fractional digit, so 1.25 searched
    "v01.2" and 1.75 searched "v01.8" -- not truncations of the wanted volume
    but DIFFERENT ones, which the exact comparison then rejects, so the row
    could never snatch.
    """
    from comicarr.app.manga.acquisition import _pad_chapter, _pad_volume

    assert _pad_volume("1.25") == "01.25"
    assert _pad_volume("1.75") == "01.75"
    assert _pad_volume("1.05") == "01.05"
    assert _pad_chapter("1.25") == "001.25"
    assert _pad_chapter("1.75") == "001.75"

    # and the existing forms are unchanged
    assert _pad_volume("1.5") == "01.5"
    assert _pad_volume("2") == "02"
    assert _pad_chapter("165") == "165"


def test_a_fractional_volume_search_term_round_trips():
    """The term that is searched must satisfy the volume that was wanted."""

    (term, _vol_term) = search_terms_for_target("Kanojo", {"kind": "volume", "number": "1.25"})

    assert term == "Kanojo v01.25"
    assert volume_numbers_match("v01.25", "1.25") is True
    # the number the old rounding would have searched must NOT satisfy it
    assert volume_numbers_match("v01.2", "1.25") is False


def test_folder_scan_numbers_a_watchlisted_manga_series_by_volume():
    """The folder scan must ask whether a series is numbered by volume.

    Deriving the number inline meant a manga series fell through to the issue
    branch, so a volume file yielded no number and matched no issue.
    """
    pp_path = Path(__file__).resolve().parents[2] / "comicarr" / "app" / "downloads" / "postprocess_match.py"
    tree = ast.parse(pp_path.read_text(encoding="utf-8"))

    called = {node.func.id for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
    assert "volume_identifies_file" in called, "the folder scan no longer consults the volume predicate"
    assert "numbered_by_volume" in called, "the scan's issue-number checks no longer consult the exemption"
    # the year gate must actually be reached, and must be reached through the
    # composed helper -- not handed a flag the scan computed for another purpose
    assert "volume_settles_year_for_match" in called, "the scan no longer consults the volume year gate"
    assert "chapter_named_file" in called, (
        "the scan no longer distinguishes a chapter file from a volume file, so a "
        "defaulted v1 will locate c181 as issue 1 again"
    )
    assert "manga_volume_rows" in called, (
        "the scan no longer resolves a manga volume on VolumeNumber, so v20 will attach to chapter 20 on MangaDex again"
    )

    settles_year_args = [
        node.args
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "volume_match_settles_year"
    ]
    assert settles_year_args, "volume_match_settles_year is never called"
    for args in settles_year_args:
        names = {arg.id for arg in args if isinstance(arg, ast.Name)}
        assert "lonevol" not in names, (
            "the year gate is keyed off lonevol again -- manga has no ComicVersion, "
            "so that defaults to 1 and only v01 would pass"
        )

    watch_value_keys = [
        key.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        for key in node.keys
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    ]
    assert watch_value_keys.count("IsManga") == watch_value_keys.count("IsArc"), (
        "every WatchValues row must carry the manga signal, not just the watchlist one"
    )


def test_every_volume_predicate_is_guarded_against_a_chapter_named_file():
    """EVERY volume branch must exclude a chapter-named file, not just one.

    The check above only asserts `chapter_named_file` is called somewhere in
    the module, so a branch that reads `series_volume` without it stays green
    on the strength of a different branch that has it. That is exactly how the
    arc scan and the one-off scan ended up taking the FileChecker-defaulted
    "v1" and filing c181 as issue 1.

    `volume_identifies_file` is what widens these branches to cover all manga,
    so wherever it decides a branch, the chapter exclusion has to decide it
    too.
    """
    pp_path = Path(__file__).resolve().parents[2] / "comicarr" / "app" / "downloads" / "postprocess_match.py"
    tree = ast.parse(pp_path.read_text(encoding="utf-8"))

    def calls(node, name):
        return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name

    def is_chapter_guard(node):
        return (
            isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not) and calls(node.operand, "chapter_named_file")
        )

    total = sum(1 for node in ast.walk(tree) if calls(node, "volume_identifies_file"))
    assert total, "the volume predicate is never called"

    guarded = 0
    for node in ast.walk(tree):
        if not (isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And)):
            continue
        here = sum(1 for value in node.values if calls(value, "volume_identifies_file"))
        if not here:
            continue
        assert any(is_chapter_guard(value) for value in node.values), (
            "a volume branch on line %d consults volume_identifies_file without "
            "excluding a chapter-named file, so a defaulted v1 will file c181 as issue 1" % node.lineno
        )
        guarded += here

    assert guarded == total, (
        "%d of %d volume_identifies_file calls stand alone rather than in an `and not "
        "chapter_named_file(...)` conjunction" % (total - guarded, total)
    )


def test_the_volume_numbered_type_list_has_a_single_owner():
    """The scan tested a hardcoded TPB/GN/HC/One-Shot list in eight places.

    Each copy silently omitted manga, so a manga volume file failed a different
    check depending on which copy it reached. The list now lives in one tuple.

    Asserted over the AST rather than the raw source: a source-text count is
    blind to a duplicate written with single quotes, and fails on a mere
    mention of TPB in a comment or docstring.
    """
    pp_path = Path(__file__).resolve().parents[2] / "comicarr" / "app" / "downloads" / "postprocess_match.py"
    tree = ast.parse(pp_path.read_text(encoding="utf-8"))

    definitions = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_COLLECTED_TYPES" for target in node.targets)
    ]
    assert len(definitions) == 1, "_COLLECTED_TYPES must be defined exactly once"

    value = definitions[0].value
    assert isinstance(value, ast.Tuple), "_COLLECTED_TYPES must stay a literal tuple"
    assert [element.value for element in value.elts] == ["TPB", "HC", "GN"]

    # and no other literal "TPB" may exist -- quote style is irrelevant to the
    # AST, and a comment or docstring mentioning TPB is not a Constant of it
    literals = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value == "TPB"
    ]
    assert len(literals) == 1, "the volume-numbered type list has been duplicated again"


def test_a_recorded_volume_drops_out_of_the_plan():
    """Volumes live in manga_volumes, not issues; a grabbed one is not searched again (#1278)."""
    series = {"MonitorMode": "blended"}
    issues = [
        {"IssueID": "md-x-ch1", "ChapterNumber": "1", "VolumeNumber": "1", "Status": "Wanted"},
        {"IssueID": "md-x-ch2", "ChapterNumber": "2", "VolumeNumber": "2", "Status": "Wanted"},
    ]
    targets = search_plan_for_series(series, issues, volume_states={"1": "Snatched"})
    assert targets == [{"kind": "volume", "number": "2"}]


def test_chapter_mode_skips_chapters_a_downloaded_volume_covers():
    """#1278: a placed volume covers its chapters; a Snatched one does not yet."""
    series = {"MonitorMode": "chapters"}
    issues = [
        {"IssueID": "md-x-ch1", "ChapterNumber": "1", "VolumeNumber": "01", "Status": "Wanted"},
        {"IssueID": "md-x-ch2", "ChapterNumber": "2", "VolumeNumber": "2", "Status": "Wanted"},
    ]
    downloaded = search_plan_for_series(series, issues, volume_states={"1": "Downloaded"})
    assert all(target.get("id") != "md-x-ch1" for target in downloaded)
    snatched = search_plan_for_series(series, issues, volume_states={"1": "Snatched"})
    assert len(snatched) == len(search_plan_for_series(series, issues))
