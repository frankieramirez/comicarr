"""
Unit tests for manga search query construction in comicarr/app/search/engine.py.

Tests cover _build_manga_search_terms() which generates NZB/torrent-provider
query variations for manga chapters and volumes.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from comicarr.app.core import runtime
from comicarr.app.series import service as series_service


# Patch the logger so _build_manga_search_terms can be imported without
# initializing the full comicarr application.
@pytest.fixture(autouse=True)
def _mock_logger():
    with patch("comicarr.app.search.engine.logger") as mock_log:
        mock_log.fdebug = lambda *a, **kw: None
        yield mock_log


def _build():
    from comicarr.app.search.engine import _build_manga_search_terms

    return _build_manga_search_terms


class TestBuildMangaSearchTermsChapterOnly:
    """When only a chapter number is provided (no volume)."""

    def test_integer_chapter(self):
        build = _build()
        terms = build("One Piece", "1044", None)
        assert '"One Piece" c1044' not in terms  # not quoted — raw name
        assert "One Piece c1044" in terms
        assert "One Piece chapter 1044" in terms

    def test_single_digit_chapter_is_zero_padded(self):
        build = _build()
        terms = build("Naruto", "5", None)
        assert "Naruto c005" in terms
        assert "Naruto chapter 005" in terms

    def test_two_digit_chapter_is_zero_padded(self):
        build = _build()
        terms = build("Bleach", "42", None)
        assert "Bleach c042" in terms
        assert "Bleach chapter 042" in terms

    def test_three_digit_chapter_no_extra_padding(self):
        build = _build()
        terms = build("Dragon Ball", "100", None)
        assert "Dragon Ball c100" in terms
        assert "Dragon Ball chapter 100" in terms

    def test_decimal_chapter(self):
        build = _build()
        terms = build("Chainsaw Man", "10.5", None)
        # Decimal chapters get formatted as e.g. "0010.5"
        assert any("c" in t and "10.5" in t for t in terms)
        assert any("chapter" in t and "10.5" in t for t in terms)

    def test_no_volume_term_when_volume_is_none(self):
        build = _build()
        terms = build("Naruto", "700", None)
        assert not any("v" in t.split()[-1] for t in terms if "c" not in t.split()[-1])


class TestBuildMangaSearchTermsVolumeOnly:
    """When only a volume number is provided (no chapter)."""

    def test_single_digit_volume(self):
        build = _build()
        terms = build("Bleach", None, "1")
        assert "Bleach v01" in terms

    def test_two_digit_volume(self):
        build = _build()
        terms = build("One Piece", None, "103")
        assert "One Piece v103" in terms

    def test_no_chapter_terms_when_chapter_is_none(self):
        build = _build()
        terms = build("Bleach", None, "5")
        assert not any("chapter" in t for t in terms)
        assert not any(" c0" in t or " c1" in t for t in terms)


class TestBuildMangaSearchTermsCombined:
    """When both chapter and volume are provided, chapter terms win exclusively."""

    def test_combined_does_not_search_volume_and_chapter_together(self):
        build = _build()
        terms = build("One Piece", "1044", "103")
        assert "One Piece c1044" in terms
        assert "One Piece chapter 1044" in terms
        assert not any("v103" in term for term in terms)

    def test_volume_only_when_chapter_absent(self):
        build = _build()
        terms = build("Naruto", None, "2")
        assert terms == ["Naruto v02", "Naruto vol 02"]


class TestBuildMangaSearchTermsEdgeCases:
    """Edge cases and error handling."""

    def test_empty_series_name_returns_empty(self):
        build = _build()
        assert build("", "1", "1") == []

    def test_none_series_name_returns_empty(self):
        build = _build()
        assert build(None, "1", "1") == []

    def test_both_none_returns_empty(self):
        build = _build()
        assert build("Test", None, None) == []

    def test_whitespace_stripped_from_name(self):
        build = _build()
        terms = build("  One Piece  ", "1", None)
        assert "One Piece c001" in terms

    def test_non_numeric_chapter_used_as_string(self):
        build = _build()
        terms = build("Test Series", "Special", None)
        assert any("cSpecial" in t for t in terms)

    def test_non_numeric_volume_used_as_string(self):
        build = _build()
        terms = build("Test Series", None, "TBD")
        assert any("vTBD" in t for t in terms)

    def test_chapter_zero(self):
        build = _build()
        terms = build("Test", "0", None)
        assert "Test c000" in terms
        assert "Test chapter 000" in terms

    def test_large_chapter_number(self):
        build = _build()
        terms = build("Test", "1500", None)
        assert "Test c1500" in terms

    def test_priority_order(self):
        """A chapter target never also searches the volume form."""
        build = _build()
        terms = build("Series", "10", "5")
        assert terms[0] == "Series c010"
        assert "Series chapter 010" in terms
        assert not any("v05" in term for term in terms)


class TestSeriesContentKindSearchHandoff:
    @pytest.mark.parametrize(
        ("comic_id", "stored_kind", "set_by", "expected_kind"),
        (
            ("134064", "manga", None, "manga"),
            ("md-example", "comic", "operator", "comic"),
            ("md-example", "comic", None, "manga"),
        ),
    )
    def test_search_init_receives_authoritative_series_kind(
        self,
        monkeypatch,
        comic_id,
        stored_kind,
        set_by,
        expected_kind,
    ):
        from comicarr.app.search import engine as search

        monkeypatch.setattr(
            runtime.current(),
            "config",
            SimpleNamespace(
                EXTRA_NEWZNABS=[],
                EXTRA_TORZNABS=[],
                ENABLE_DDL=True,
                ENABLE_GETCOMICS=True,
                ENABLE_EXTERNAL_SERVER=False,
                NEWZNAB=False,
                ENABLE_TORRENT_SEARCH=False,
                ENABLE_TORRENTS=False,
            ),
        )
        search_lock = MagicMock()
        search_lock.locked.return_value = False
        monkeypatch.setattr(runtime.current(), "search_lock", search_lock)
        monkeypatch.setattr(
            search,
            "_search_source_for_issue",
            MagicMock(
                return_value=(
                    {
                        "ComicID": comic_id,
                        "IssueID": "issue-1",
                        "Issue_Number": "1",
                        "IssueDate": "2026-01-01",
                        "ReleaseDate": "2026-01-01",
                        "DigitalDate": "2026-01-01",
                    },
                    "want",
                    False,
                )
            ),
        )
        monkeypatch.setattr(
            search.db,
            "select_one",
            MagicMock(
                return_value={
                    "ComicID": comic_id,
                    "ComicName": "Example Series",
                    "ComicName_Filesafe": "Example_Series",
                    "ComicYear": "2026",
                    "ComicPublisher": "Example",
                    "AlternateSearch": None,
                    "UseFuzzy": None,
                    "ComicVersion": None,
                    "TorrentID_32P": None,
                    "Type": "Print",
                    "Corrected_Type": None,
                    "IgnoreType": 0,
                    "AllowPacks": 0,
                    "ContentType": stored_kind,
                    "ContentKindSetBy": set_by,
                }
            ),
        )
        search_init = MagicMock(return_value=({"status": False}, None))
        monkeypatch.setattr(search, "search_init", search_init)

        search.searchforissue("issue-1", manual=True)

        assert search_init.call_args.kwargs["content_type"] == expected_kind


_DDL_PROVIDER_PLAN = {
    "prov_order": ["DDL(GetComics)", "DDL(External)", "torznab: Nyaa.si", "32p"],
    "torznab_info": [{"provider": "torznab: Nyaa.si", "info": ["Nyaa.si"]}],
    "newznab_info": [],
    "totalproviders": 4,
}


def _search_init_logged_provider_order(monkeypatch, mock_log, *, content_type):
    from comicarr.app.search import engine as search

    orders = []

    def capture(msg, *a, **k):
        text = str(msg)
        if text.startswith("search provider order is"):
            orders.append(text)
            raise RuntimeError("captured-provider-order")

    mock_log.fdebug = capture
    monkeypatch.setattr(series_service, "get_issue_title", lambda *a, **k: None)
    monkeypatch.setattr(
        search,
        "provider_order",
        lambda initial_run=False, comic_id=None: {
            **_DDL_PROVIDER_PLAN,
            "prov_order": list(_DDL_PROVIDER_PLAN["prov_order"]),
        },
    )

    with pytest.raises(RuntimeError, match="captured-provider-order"):
        search.search_init(
            "One Piece",
            "1",
            "1997",
            "1997",
            None,
            "1997-07-22",
            "1997-07-22",
            "issue-1",
            content_type=content_type,
        )
    return orders[0]


class TestProvidersWithoutDdl:
    def test_drops_getcomics_and_external(self):
        from comicarr.app.search.engine import _providers_without_ddl

        original = {
            **_DDL_PROVIDER_PLAN,
            "prov_order": list(_DDL_PROVIDER_PLAN["prov_order"]),
        }
        snapshot = list(original["prov_order"])
        filtered = _providers_without_ddl(original)

        assert filtered["prov_order"] == ["torznab: Nyaa.si", "32p"]
        assert filtered["totalproviders"] == 2
        assert original["prov_order"] == snapshot

    def test_search_init_manga_drops_ddl(self, monkeypatch, _mock_logger):
        logged = _search_init_logged_provider_order(monkeypatch, _mock_logger, content_type="manga")
        assert "DDL(GetComics)" not in logged
        assert "DDL(External)" not in logged
        assert "torznab: Nyaa.si" in logged
        assert "32p" in logged

    def test_search_init_comic_keeps_ddl(self, monkeypatch, _mock_logger):
        logged = _search_init_logged_provider_order(monkeypatch, _mock_logger, content_type="comic")
        assert "DDL(GetComics)" in logged
        assert "DDL(External)" in logged
        assert "torznab: Nyaa.si" in logged
