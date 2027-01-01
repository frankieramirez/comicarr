"""
Unit tests for comicarr/app/series/comicsync.py — Comic Library Scanner.

Tests cover directory walking, series matching against ComicVine,
scan-then-select flow, and concurrent scan prevention.
"""

import unicodedata
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine

from comicarr.app.core import runtime


@pytest.fixture(autouse=True)
def _mock_globals():
    """Patch comicarr globals so comicsync can be imported without app init."""
    mock_config = MagicMock()
    mock_config.COMIC_DIR = "/comics"
    mock_config.COMICVINE_API = "test-api-key"
    mock_config.FOLDER_FORMAT = "$Series ($Year)"

    with (
        patch.object(runtime.current(), "config", mock_config),
        patch("comicarr.app.series.comicsync.logger") as mock_log,
        patch("comicarr.app.series.comicsync.db") as mock_db,
    ):
        yield {"config": mock_config, "logger": mock_log, "db": mock_db}


@pytest.fixture
def comicsync():
    """Import comicsync fresh for each test and reset globals."""
    from comicarr.app.series import comicsync as cs

    # Reset module-level state
    cs.COMIC_SCAN_STATUS = None
    cs.COMIC_SCAN_PROGRESS = {
        "total_files": 0,
        "processed_files": 0,
        "series_found": 0,
        "series_matched": 0,
        "series_reconciled": 0,
        "current_series": None,
        "errors": [],
    }
    cs.COMIC_SCAN_RESULTS = None
    cs.COMIC_SCAN_ID = None
    # Ensure lock is released
    if cs._SCAN_LOCK.locked():
        cs._SCAN_LOCK.release()
    return cs


class TestCollectSeriesFiles:
    """Tests for _collect_series_files directory walking."""

    def test_groups_files_by_parent_directory(self, comicsync):
        with patch("os.walk") as mock_walk:
            mock_walk.return_value = [
                ("/comics/Batman", [], ["Batman 001.cbz", "Batman 002.cbz"]),
                ("/comics/Spider-Man", [], ["Spider-Man 001.cbr"]),
            ]
            result = comicsync._collect_series_files("/comics")

        assert "Batman" in result
        assert len(result["Batman"]) == 2
        assert "Spider-Man" in result
        assert len(result["Spider-Man"]) == 1

    def test_skips_non_comic_files(self, comicsync):
        with patch("os.walk") as mock_walk:
            mock_walk.return_value = [
                ("/comics/Batman", [], ["Batman 001.cbz", "cover.jpg", "metadata.xml"]),
            ]
            result = comicsync._collect_series_files("/comics")

        assert len(result["Batman"]) == 1

    def test_empty_directory_returns_empty(self, comicsync):
        with patch("os.walk") as mock_walk:
            mock_walk.return_value = [
                ("/comics", [], []),
            ]
            result = comicsync._collect_series_files("/comics")

        assert result == {}

    def test_files_in_root_use_filename_guess(self, comicsync):
        with patch("os.walk") as mock_walk:
            mock_walk.return_value = [
                ("/comics", [], ["Batman 001.cbz"]),
            ]
            result = comicsync._collect_series_files("/comics")

        assert "Batman" in result

    def test_series_folder_with_no_comics_skipped(self, comicsync):
        with patch("os.walk") as mock_walk:
            mock_walk.return_value = [
                ("/comics/EmptySeries", [], ["readme.txt"]),
            ]
            result = comicsync._collect_series_files("/comics")

        assert result == {}


class TestPublisherFolderFormat:
    """#1657: a "$Publisher/$Series ($Year)" library groups by the series folder."""

    WALK = [
        ("/comics/DC Comics/Batman (2016)", [], ["Batman (2016) #001.cbz", "Batman (2016) #002.cbz"]),
        ("/comics/DC Comics/Bat-Mite (2015)", [], ["Bat-Mite (2015) #005.cbz"]),
        ("/comics/Marvel/Example Series (2024)", [], ["Example Series (2024) #001.cbz"]),
    ]

    def test_publisher_level_is_not_a_series(self, comicsync, _mock_globals):
        _mock_globals["config"].FOLDER_FORMAT = "$Publisher/$Series ($Year)"
        with patch("os.walk", return_value=self.WALK):
            result = comicsync._collect_series_files("/comics")

        assert sorted(result) == [
            "DC Comics/Bat-Mite (2015)",
            "DC Comics/Batman (2016)",
            "Marvel/Example Series (2024)",
        ]
        assert len(result["DC Comics/Batman (2016)"]) == 2

    def test_same_series_name_under_two_publishers_stays_apart(self, comicsync, _mock_globals):
        _mock_globals["config"].FOLDER_FORMAT = "$Publisher/$Series"
        walk = [
            ("/comics/Dark Horse/Hellboy", [], ["Hellboy 001.cbz"]),
            ("/comics/IDW/Hellboy", [], ["Hellboy 001.cbz"]),
        ]
        with patch("os.walk", return_value=walk):
            result = comicsync._collect_series_files("/comics")

        assert sorted(result) == ["Dark Horse/Hellboy", "IDW/Hellboy"]

    def test_default_format_keeps_grouping_by_top_folder(self, comicsync):
        walk = [("/comics/Batman (2016)/Annuals", [], ["Batman Annual 001.cbz"])]
        with patch("os.walk", return_value=walk):
            result = comicsync._collect_series_files("/comics")

        assert list(result) == ["Batman (2016)"]

    def test_flat_library_still_scans_under_a_publisher_format(self, comicsync, _mock_globals):
        _mock_globals["config"].FOLDER_FORMAT = "$Publisher/$Series ($Year)"
        walk = [("/comics/Batman (2016)", [], ["Batman (2016) #001.cbz"])]
        with patch("os.walk", return_value=walk):
            result = comicsync._collect_series_files("/comics")

        assert list(result) == ["Batman (2016)"]

    def test_scan_searches_with_the_series_folder_name(self, comicsync, _mock_globals):
        _mock_globals["config"].FOLDER_FORMAT = "$Publisher/$Series ($Year)"
        with (
            patch("os.path.isdir", return_value=True),
            patch("os.walk", return_value=self.WALK),
            patch.object(comicsync, "_load_existing_series", return_value={}),
            patch("comicarr.app.search.mb.findComic", return_value={"results": []}) as find_comic,
        ):
            result = comicsync.comicScan("/comics")

        searched = sorted(call.args[0] for call in find_comic.call_args_list)
        assert searched == ["Bat-Mite", "Batman", "Example Series"]
        assert sorted(r["series_name"] for r in result["scan_results"]) == [
            "Bat-Mite (2015)",
            "Batman (2016)",
            "Example Series (2024)",
        ]


class TestFolderYearSearch:
    """#1655: the folder's trailing year is not part of the ComicVine query."""

    def test_year_is_stripped_and_picks_the_matching_volume(self, comicsync):
        cv_results = {
            "results": [
                {"name": "Scott Pilgrim", "comicid": "1", "comicyear": "2012"},
                {"name": "Scott Pilgrim", "comicid": "2", "comicyear": "2004"},
            ]
        }
        with patch("comicarr.app.search.mb.findComic", return_value=cv_results) as find_comic:
            result = comicsync._match_series(
                "Scott Pilgrim (2004)", ["/comics/Scott Pilgrim (2004)/Scott Pilgrim 001.cbz"], {}
            )

        assert find_comic.call_args.args[0] == "Scott Pilgrim"
        assert result["matched"] is True
        assert result["match"]["comicid"] == "2"

    def test_folder_without_year_searches_its_name(self, comicsync):
        with patch("comicarr.app.search.mb.findComic", return_value={"results": []}) as find_comic:
            comicsync._match_series("Saga", ["/comics/Saga/Saga 001.cbz"], {})

        assert find_comic.call_args.args[0] == "Saga"


class TestGuessSeriesFromFilename:
    """Tests for _guess_series_from_filename."""

    def test_strips_issue_number(self, comicsync):
        assert comicsync._guess_series_from_filename("Batman 001.cbz") == "Batman"

    def test_strips_year_in_parens(self, comicsync):
        assert comicsync._guess_series_from_filename("Batman (2016) 001.cbz") == "Batman"

    def test_strips_hash_issue(self, comicsync):
        assert comicsync._guess_series_from_filename("Batman #42.cbr") == "Batman"

    def test_returns_none_for_empty(self, comicsync):
        assert comicsync._guess_series_from_filename(".cbz") is None


class TestNameSimilarity:
    """Tests for fuzzy name matching (via scanutil)."""

    def test_exact_match(self):
        from comicarr.app.imports.scanutil import name_similarity

        assert name_similarity("Batman", "Batman") == 1.0

    def test_case_insensitive(self):
        from comicarr.app.imports.scanutil import name_similarity

        assert name_similarity("batman", "BATMAN") == 1.0

    def test_partial_match(self):
        from comicarr.app.imports.scanutil import name_similarity

        score = name_similarity("Batman", "Batman: Year One")
        assert score > 0.5

    def test_no_match(self):
        from comicarr.app.imports.scanutil import name_similarity

        score = name_similarity("Batman", "Naruto")
        assert score < 0.5

    def test_empty_string(self):
        from comicarr.app.imports.scanutil import name_similarity

        assert name_similarity("", "Batman") == 0.0


class TestComicScan:
    """Tests for the main comicScan function."""

    def test_load_existing_series_indexes_legacy_comic_dynamic_name(self, comicsync, _mock_globals):
        engine = create_engine("sqlite://")
        comicsync.comics.create(engine)
        row = {
            "ComicID": "45678",
            "ComicName": "Different Series",
            "ComicSortName": "Different Series",
            "DynamicComicName": "absolutebatman",
            "ComicYear": "2024",
            "ComicLocation": "/comics/Absolute Batman (2024)",
            "ContentType": None,
        }
        with engine.begin() as conn:
            conn.execute(comicsync.comics.insert(), row)
        _mock_globals["db"].get_engine.return_value = engine

        result = comicsync._load_existing_series()

        assert result["different series"][0]["ComicID"] == row["ComicID"]
        assert result["absolutebatman"][0]["ComicID"] == row["ComicID"]

    def test_reconciles_existing_series_matched_by_folder_year(self, comicsync):
        existing_series = {
            "absolute batman": [
                {
                    "ComicID": "45678",
                    "ComicName": "Absolute Batman",
                    "ComicYear": "2024",
                    "ComicLocation": "/old-library/Absolute Batman",
                }
            ]
        }

        with (
            patch.object(
                comicsync,
                "_series_directory",
                return_value="/comics/Absolute Batman (2024)",
            ),
            patch.object(comicsync.db, "upsert") as upsert,
            patch.object(comicsync, "rescan_series") as force_rescan,
            patch("comicarr.app.search.mb.findComic") as find_comic,
        ):
            result = comicsync._match_series(
                "Absolute Batman (2024)",
                ["/comics/Absolute Batman (2024)/Absolute Batman 1.cbz"],
                existing_series,
            )

        assert result["already_in_library"] is True
        assert result["reconciled"] is True
        assert result["existing_comic_id"] == "45678"
        upsert.assert_called_once_with(
            "comics",
            {"ComicLocation": "/comics/Absolute Batman (2024)"},
            {"ComicID": "45678"},
        )
        force_rescan.assert_called_once_with("45678")
        find_comic.assert_not_called()

    @pytest.mark.parametrize(
        "form, library, folder, found",
        [
            # A Mac can store an accent as a character of its own.
            ("NFD", ["Astérix 1961"], "Astérix (1961)", "Astérix 1961"),
            ("NFD", ["Asterix 1961"], "Astérix (1961)", "Asterix 1961"),
            ("NFD", ["Asterix 1961"], "Astérix", "Asterix 1961"),
            ("NFD", ["Asterix 1961", "Astérix 1961"], "Astérix (1961)", "Astérix 1961"),
            ("NFD", ["Asterix 1961", "Astérix 2013"], "Astérix (1961)", "Asterix 1961"),
            ("NFD", ["Asterix 1961", "Asterix 1961"], "Astérix (1961)", None),
            ("NFD", ["Asterix 2013"], "Astérix (1961)", None),
            # Other systems store one character, and then the accent counts.
            ("NFC", ["Astérix 1961"], "Astérix (1961)", "Astérix 1961"),
            ("NFC", ["Asterix 1961"], "Astérix (1961)", None),
            ("NFC", ["ハハ 2001"], "パパ (2001)", None),
        ],
    )
    def test_a_folder_finds_its_series_with_accents_as_a_mac_stores_them(self, comicsync, form, library, folder, found):
        existing = {}
        for number, name in enumerate(library):
            title, year = name.split()
            row = {"ComicID": str(number), "ComicName": title, "ComicYear": year}
            existing.setdefault(comicsync.normalize_title(title), []).append(row)

        series = comicsync._find_existing_series(unicodedata.normalize(form, folder), existing)

        assert (series and "%s %s" % (series["ComicName"], series["ComicYear"])) == found

    def test_a_folder_with_mac_accents_stays_with_the_run_that_has_it(self, comicsync):
        folder = "/comics/" + unicodedata.normalize("NFD", "Astérix")
        runs = [
            {"ComicID": year, "ComicName": "Asterix", "ComicYear": year, "ComicLocation": place}
            for year, place in (("1961", folder), ("2013", "/comics/Asterix (2013)"))
        ]

        with (
            patch.object(comicsync, "rescan_series") as rescan,
            patch.object(comicsync, "_is_of_another_year", return_value=False),
        ):
            result = comicsync._match_series(folder[8:], [folder + "/Asterix 1.cbz"], {"asterix": runs})

        assert result["existing_comic_id"] == "1961"
        rescan.assert_called_once_with("1961")

    def test_scan_reports_reconciled_existing_series(self, comicsync):
        existing_series = {
            "absolute batman": [
                {
                    "ComicID": "45678",
                    "ComicName": "Absolute Batman",
                    "ComicYear": "2024",
                    "ComicLocation": "/old-library/Absolute Batman",
                }
            ]
        }

        with (
            patch("os.path.isdir", return_value=True),
            patch.object(
                comicsync,
                "_collect_series_files",
                return_value={"Absolute Batman (2024)": ["/comics/Absolute Batman (2024)/Absolute Batman 1.cbz"]},
            ),
            patch.object(comicsync, "_load_existing_series", return_value=existing_series),
            patch.object(
                comicsync,
                "_series_directory",
                return_value="/comics/Absolute Batman (2024)",
            ),
            patch.object(comicsync.db, "upsert"),
            patch.object(comicsync, "rescan_series"),
        ):
            result = comicsync.comicScan("/comics")

        assert result["series_reconciled"] == 1
        assert comicsync.COMIC_SCAN_PROGRESS["series_reconciled"] == 1
        assert result["scan_results"][0]["reconciled"] is True

    def test_existing_reconciliation_skips_unchanged_location(self, comicsync):
        existing_series = {
            "absolute batman": [
                {
                    "ComicID": "45678",
                    "ComicName": "Absolute Batman",
                    "ComicYear": "2024",
                    "ComicLocation": "/comics/Absolute Batman (2024)/",
                }
            ]
        }

        with (
            patch.object(
                comicsync,
                "_series_directory",
                return_value="/comics/Absolute Batman (2024)",
            ),
            patch.object(comicsync.db, "upsert") as upsert,
            patch.object(comicsync, "rescan_series") as force_rescan,
        ):
            result = comicsync._match_series(
                "Absolute Batman (2024)",
                ["/comics/Absolute Batman (2024)/Absolute Batman 1.cbz"],
                existing_series,
            )

        assert result["reconciled"] is True
        upsert.assert_not_called()
        force_rescan.assert_called_once_with("45678")

    def test_existing_reconciliation_restores_location_after_rescan_failure(self, comicsync):
        existing = {
            "ComicID": "45678",
            "ComicName": "Absolute Batman",
            "ComicYear": "2024",
            "ComicLocation": "/old-library/Absolute Batman",
        }

        with (
            patch.object(
                comicsync,
                "_series_directory",
                return_value="/comics/Absolute Batman (2024)",
            ),
            patch.object(comicsync.db, "upsert") as upsert,
            patch.object(
                comicsync,
                "rescan_series",
                side_effect=RuntimeError("rescan failed"),
            ),
            pytest.raises(RuntimeError, match="rescan failed"),
        ):
            comicsync._reconcile_existing_series(
                existing,
                ["/comics/Absolute Batman (2024)/Absolute Batman 1.cbz"],
            )

        assert upsert.call_args_list == [
            (("comics", {"ComicLocation": "/comics/Absolute Batman (2024)"}, {"ComicID": "45678"}), {}),
            (("comics", {"ComicLocation": "/old-library/Absolute Batman"}, {"ComicID": "45678"}), {}),
        ]

    def test_does_not_reconcile_same_title_with_different_year(self, comicsync):
        existing_series = {
            "absolute batman": [
                {
                    "ComicID": "45678",
                    "ComicName": "Absolute Batman",
                    "ComicYear": "2025",
                    "ComicLocation": "/comics/Absolute Batman (2025)",
                }
            ]
        }

        with patch("comicarr.app.search.mb.findComic", return_value={"results": []}) as find_comic:
            result = comicsync._match_series(
                "Absolute Batman (2024)",
                ["/comics/Absolute Batman (2024)/Absolute Batman 1.cbz"],
                existing_series,
            )

        assert result["already_in_library"] is False
        find_comic.assert_called_once()

    def test_happy_path_matches_series(self, comicsync, _mock_globals):
        mock_engine = MagicMock()
        mock_conn = MagicMock()
        mock_conn.execute.return_value = []
        mock_engine.connect.return_value.__enter__ = lambda s: mock_conn
        mock_engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        _mock_globals["db"].get_engine.return_value = mock_engine

        cv_results = {
            "results": [
                {
                    "name": "Batman",
                    "comicid": "12345",
                    "comicyear": "2016",
                    "publisher": "DC Comics",
                    "issues": "100",
                    "comicthumb": "http://example.com/thumb.jpg",
                    "comicimage": "http://example.com/image.jpg",
                },
            ],
            "pagination": {"total": 1, "limit": 5, "offset": 0, "returned": 1},
        }

        with (
            patch("os.path.isdir", return_value=True),
            patch.object(
                comicsync,
                "_collect_series_files",
                return_value={
                    "Batman": ["/comics/Batman/001.cbz", "/comics/Batman/002.cbz"],
                },
            ),
            patch("comicarr.app.search.mb.findComic", return_value=cv_results),
        ):
            result = comicsync.comicScan("/comics")

        assert result["status"] == "completed"
        assert result["series_found"] == 1
        assert result["series_matched"] == 1
        assert len(result["scan_results"]) == 1
        assert result["scan_results"][0]["match"]["comicid"] == "12345"
        assert result["scan_results"][0]["folder"] == "/comics/Batman"
        assert comicsync.COMIC_SCAN_ID is not None

    def test_empty_directory(self, comicsync):
        with (
            patch("os.path.isdir", return_value=True),
            patch.object(comicsync, "_collect_series_files", return_value={}),
        ):
            result = comicsync.comicScan("/comics")

        assert result["status"] == "completed"
        assert result["series_found"] == 0
        assert result["scan_results"] == []

    def test_comicvine_unreachable(self, comicsync, _mock_globals):
        mock_engine = MagicMock()
        mock_conn = MagicMock()
        mock_conn.execute.return_value = []
        mock_engine.connect.return_value.__enter__ = lambda s: mock_conn
        mock_engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        _mock_globals["db"].get_engine.return_value = mock_engine

        with (
            patch("os.path.isdir", return_value=True),
            patch.object(
                comicsync,
                "_collect_series_files",
                return_value={
                    "Batman": ["/comics/Batman/001.cbz"],
                },
            ),
            patch("comicarr.app.search.mb.findComic", side_effect=Exception("API unreachable")),
        ):
            result = comicsync.comicScan("/comics")

        assert result["status"] == "completed"
        assert result["series_found"] == 1
        assert result["series_matched"] == 0
        assert len(result["errors"]) == 0  # Error captured in scan_results, not fatal
        assert result["scan_results"][0]["error"] is not None
        assert "API unreachable" not in result["scan_results"][0]["error"]

    def test_series_error_keeps_exception_text_out_of_progress(self, comicsync, _mock_globals):
        """CodeQL #323/#324: the progress payload reaches the browser, so it carries a generic error."""
        with (
            patch("os.path.isdir", return_value=True),
            patch.object(comicsync, "_collect_series_files", return_value={"Batman": ["/comics/Batman/001.cbz"]}),
            patch.object(comicsync, "_load_existing_series", side_effect=RuntimeError("/secret/path leaked")),
        ):
            result = comicsync.comicScan("/comics")

        payload = repr(comicsync.get_scan_progress()) + repr(result)
        assert "/secret/path" not in payload
        assert comicsync.COMIC_SCAN_PROGRESS["errors"]

    def test_concurrent_scan_rejected(self, comicsync):
        comicsync._SCAN_LOCK.acquire()
        try:
            result = comicsync.comicScan("/comics")
            assert result["status"] == "already_running"
        finally:
            comicsync._SCAN_LOCK.release()

    def test_no_comic_dir_configured(self, comicsync, _mock_globals):
        _mock_globals["config"].COMIC_DIR = None
        result = comicsync.comicScan()
        assert result["status"] == "skipped"


RATE_LIMITED = (
    "<response><error>Rate limit exceeded. Slow down cowboy.</error><number_of_total_results>0"
    "</number_of_total_results><status_code>107</status_code><results></results></response>"
)
NOTHING = (
    "<response><error>OK</error><number_of_total_results>0</number_of_total_results>"
    "<status_code>1</status_code><results></results></response>"
)
VOLUME = (
    "<response><error>OK</error><number_of_total_results>1</number_of_total_results><status_code>1</status_code>"
    "<results><volume><count_of_issues>5</count_of_issues><id>7</id><name>Found</name><site_detail_url>u"
    "</site_detail_url><start_year>2001</start_year></volume></results></response>"
)


class TestComicVineRefusal:
    """A folder ComicVine did not answer for is not a folder without a match."""

    @pytest.fixture
    def scan(self, comicsync, _mock_globals, monkeypatch):
        from comicarr.app.search import mb

        config = _mock_globals["config"]
        config.USE_METRON_SEARCH = False
        config.IGNORED_PUBLISHERS = []
        limiter = MagicMock()
        monkeypatch.setattr(runtime.current(), "cv_url", "https://comicvine.gamespot.com/api/")
        monkeypatch.setattr(runtime.current(), "cv_rate_limiter", limiter)
        monkeypatch.setattr(mb, "listLibrary", lambda: {})
        monkeypatch.setattr(comicsync, "_load_existing_series", lambda: {})
        monkeypatch.setattr(comicsync, "_reconcile_existing_series", MagicMock())

        def run(names, *answers):
            session = MagicMock()
            session.get.side_effect = [
                answer
                if isinstance(answer, Exception)
                else MagicMock(status_code=answer[0], content=answer[1].encode())
                for answer in answers
            ]
            monkeypatch.setattr(runtime.current(), "cv_session", session)
            monkeypatch.setattr(
                comicsync, "_collect_series_files", lambda _dir: {name: ["/c/%s/1.cbz" % name] for name in names}
            )
            with patch("os.path.isdir", return_value=True):
                result = comicsync.comicScan("/comics")
            assert result["status"] == "completed"
            assert comicsync.COMIC_SCAN_ID is not None
            assert session.get.call_count == len(answers) == limiter.acquire.call_count
            return result

        return run

    @pytest.mark.parametrize(
        "refusal",
        [
            (200, RATE_LIMITED),
            (420, RATE_LIMITED),
            (420, "<html>Enhance your calm"),
            (429, "{}"),
            (200, "<html><title>Abnormal Traffic Detected</title><br></html"),
        ],
    )
    def test_no_folder_is_searched_for_after_a_refusal(self, comicsync, scan, refusal):
        result = scan(["Found", "Second", "Third", "Fourth"], (200, VOLUME), refusal)

        first, *others = result["scan_results"]
        assert first["matched"] is True
        assert [(row["matched"], row["error_code"]) for row in others] == [(False, "comicvine_refused")] * 3
        assert [error["series"] for error in result["errors"]] == ["Second", "Third", "Fourth"]
        assert comicsync.COMIC_SCAN_PROGRESS["errors"] == [comicsync._REFUSED_ERROR]

    def test_series_in_the_library_are_still_reconciled(self, comicsync, scan, monkeypatch):
        monkeypatch.setattr(
            comicsync, "_find_existing_series", lambda name, _existing: {"ComicID": "9"} if name == "Mine" else None
        )
        result = scan(["Second", "Mine"], (200, RATE_LIMITED))
        assert result["scan_results"][1]["reconciled"] is True
        assert "error" not in result["scan_results"][1]

    def test_no_answer_is_an_error_of_that_folder_only(self, comicsync, scan):
        invalid_key = NOTHING.replace(">1</status_code>", ">100</status_code>")
        result = scan(
            ["One", "Two", "Three", "Four", "Found"],
            OSError("down"),
            (502, "<html><br>"),
            (200, invalid_key),
            (200, NOTHING),
            (200, VOLUME),
        )
        rows = result["scan_results"]
        assert ["error" in row for row in rows] == [True, True, True, False, False]
        assert not any("error_code" in row for row in rows)
        assert rows[4]["matched"] is True

    def test_other_searches_answer_as_before(self, scan, monkeypatch):
        from comicarr.app.search import mb

        monkeypatch.setattr(runtime.current(), "cv_session", MagicMock())
        for status, body in ((200, RATE_LIMITED), (420, "<html><br>"), (200, NOTHING)):
            runtime.current().cv_session.get.return_value = MagicMock(status_code=status, content=body.encode())
            assert mb.findComic("One", "series", None, limit=5)["results"] == []


class TestImportSelectedSeries:
    """Tests for the confirm/import flow."""

    def _scan(self, comicsync):
        comicsync.COMIC_SCAN_ID = "12345"
        comicsync.COMIC_SCAN_RESULTS = [
            {
                "series_name": "Batman",
                "matched": True,
                "match": {"comicid": "100", "name": "Batman", "year": "2011"},
                "file_count": 9,
                "folder": "/comics/Batman",
            },
            {
                "series_name": "Batman x",
                "matched": True,
                "match": {"comicid": "100", "name": "Batman", "year": "2011"},
                "file_count": 1,
                "folder": "/comics/Batman x",
            },
            {"series_name": "Superman", "matched": True, "match": {"comicid": "200", "name": "Superman"}},
        ]

    def test_queues_only_the_selected_series(self, comicsync):
        self._scan(comicsync)

        with patch("comicarr.app.series.comicsync.queue_library_import") as queue_import:
            result = comicsync.import_selected_series(["100", "100"], "12345")

        assert result == {"success": True, "queued": 1}
        queue_import.assert_called_once_with(
            [{"comicid": "100", "comicname": "Batman", "seriesyear": "2011", "folder": "/comics/Batman"}]
        )
        assert comicsync.COMIC_SCAN_RESULTS is None
        assert comicsync.COMIC_SCAN_ID is None

    def test_stale_scan_id_rejected(self, comicsync):
        comicsync.COMIC_SCAN_ID = "99999"
        comicsync.COMIC_SCAN_RESULTS = [{"series_name": "Batman"}]

        result = comicsync.import_selected_series(["cv-100"], "12345")
        assert result["success"] is False
        assert result["stale"] is True

    def test_empty_selection_rejected(self, comicsync):
        comicsync.COMIC_SCAN_ID = "12345"
        comicsync.COMIC_SCAN_RESULTS = [{"series_name": "Batman"}]

        result = comicsync.import_selected_series([], "12345")
        assert result["success"] is False

    def test_id_outside_the_scan_queues_nothing(self, comicsync):
        self._scan(comicsync)

        with patch("comicarr.app.series.comicsync.queue_library_import") as queue_import:
            result = comicsync.import_selected_series(["100", "999"], "12345")

        assert result["success"] is False
        assert result["error"]
        queue_import.assert_not_called()
        assert comicsync.COMIC_SCAN_ID == "12345"

    def test_failure_to_queue_is_reported_and_results_kept(self, comicsync):
        self._scan(comicsync)

        with patch("comicarr.app.series.comicsync.queue_library_import", side_effect=RuntimeError("/secret/path")):
            result = comicsync.import_selected_series(["100"], "12345")

        assert result == {"success": False, "error": comicsync._IMPORT_ERROR}
        assert comicsync.COMIC_SCAN_RESULTS is not None
        assert comicsync.COMIC_SCAN_ID == "12345"


class TestGetScanProgress:
    """Tests for progress polling."""

    def test_returns_current_state(self, comicsync):
        comicsync.COMIC_SCAN_STATUS = "scanning"
        comicsync.COMIC_SCAN_ID = "12345"

        progress = comicsync.get_scan_progress()
        assert progress["status"] == "scanning"
        assert progress["scan_id"] == "12345"
