#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Unit tests for the placement stage.

Covers the four modes against the four on-existing policies, arc and non-arc
mechanics, and the fallback paths that `file_ops` never had coverage for: the
EXDEV hardlink drop to copy and the softlink OSError drop to copy.
"""

import errno
import os
import shutil
import struct
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from comicarr.app.common import placement
from comicarr.app.common.placement import (
    OnExisting,
    Outcome,
    PlacementError,
    Purpose,
    place,
)

MODES = ("copy", "move", "hardlink", "softlink")


class FakeConfig:
    def __init__(self, file_opts="move", arc_fileops="copy", relative=False, imp_file_opts=None):
        self.FILE_OPTS = file_opts
        self.ARC_FILEOPS = arc_fileops
        self.ARC_FILEOPS_SOFTLINK_RELATIVE = relative
        if imp_file_opts is not None:
            self.IMP_FILE_OPTS = imp_file_opts


@pytest.fixture
def paths(tmp_path):
    source = tmp_path / "src" / "Saga 001.cbz"
    source.parent.mkdir()
    source.write_bytes(b"payload")
    destination = tmp_path / "dst" / "Saga 001.cbz"
    destination.parent.mkdir()
    return str(source), str(destination)


# ---------------------------------------------------------------------------
# Mode resolution: the reason this module exists
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("file_opts", MODES)
def test_relocating_a_series_holding_always_moves_it(paths, file_opts):
    # A copy would double the library; a link would tie the new folder to the old one.
    source, destination = paths

    result = place(source, destination, Purpose.RELOCATE, on_existing=OnExisting.REFUSE, config=FakeConfig(file_opts))

    assert result.effective_mode == "move"
    assert result.source_survived is False
    assert not os.path.lexists(source)
    assert open(destination, "rb").read() == b"payload"


def test_parent_traversal_is_refused_before_displacing_a_file(paths, tmp_path):
    source, _ = paths
    existing = tmp_path / "original.cbz"
    existing.write_bytes(b"existing")
    target = tmp_path / "dst" / ".." / existing.name

    with pytest.raises(PlacementError):
        place(source, str(target), Purpose.SERIES, on_existing=OnExisting.DISPLACE, config=FakeConfig())

    assert os.path.isfile(source)
    assert existing.read_bytes() == b"existing"


class TestModeIsReadAtCallTime:
    def test_series_and_import_read_file_opts(self, paths):
        source, destination = paths
        config = FakeConfig(file_opts="copy", arc_fileops="hardlink")

        result = place(source, destination, Purpose.SERIES, on_existing=OnExisting.UNGUARDED, config=config)

        assert result.effective_mode == "copy"

    @pytest.mark.parametrize("unset", (None, "", "None", " none "))
    def test_import_falls_back_to_file_opts_when_imp_file_opts_is_unset(self, paths, unset):
        source, destination = paths
        config = FakeConfig(file_opts="copy", imp_file_opts=unset)

        result = place(source, destination, Purpose.IMPORT, on_existing=OnExisting.UNGUARDED, config=config)

        assert result.effective_mode == "copy"
        assert os.path.exists(source), "falling back to copy must not consume the import source"

    def test_import_uses_imp_file_opts_while_series_stays_on_file_opts(self, tmp_path):
        inbox = tmp_path / "inbox" / "import.cbz"
        grabbed = tmp_path / "download" / "grab.cbz"
        library = tmp_path / "library"
        inbox.parent.mkdir()
        grabbed.parent.mkdir()
        library.mkdir()
        inbox.write_bytes(b"import")
        grabbed.write_bytes(b"grab")
        config = FakeConfig(file_opts="copy", imp_file_opts="move")

        imported = place(
            str(inbox),
            str(library / inbox.name),
            Purpose.IMPORT,
            on_existing=OnExisting.UNGUARDED,
            config=config,
        )
        processed = place(
            str(grabbed),
            str(library / grabbed.name),
            Purpose.SERIES,
            on_existing=OnExisting.UNGUARDED,
            config=config,
        )

        assert imported.effective_mode == "move"
        assert not inbox.exists()
        assert processed.effective_mode == "copy"
        assert grabbed.exists()

    def test_import_mode_ignores_case_and_whitespace(self, paths):
        source, destination = paths
        config = FakeConfig(file_opts="move", imp_file_opts=" Copy ")

        result = place(source, destination, Purpose.IMPORT, on_existing=OnExisting.UNGUARDED, config=config)

        assert result.effective_mode == "copy"
        assert os.path.exists(source)

    @pytest.mark.parametrize("invalid", ("mvoe", 1))
    def test_invalid_import_mode_fails_without_touching_the_source(self, paths, invalid):
        source, destination = paths
        config = FakeConfig(file_opts="copy", imp_file_opts=invalid)

        with pytest.raises(PlacementError):
            place(source, destination, Purpose.IMPORT, on_existing=OnExisting.REFUSE, config=config)

        assert os.path.exists(source)
        assert not os.path.exists(destination)

    def test_one_off_and_arc_read_arc_fileops(self, paths):
        source, destination = paths
        config = FakeConfig(file_opts="move", arc_fileops="copy")

        result = place(source, destination, Purpose.ONE_OFF, on_existing=OnExisting.UNGUARDED, config=config)

        assert result.effective_mode == "copy"
        assert os.path.exists(source), "one-off copy must not consume the source"

    def test_multiple_forces_copy_for_one_off(self, paths):
        source, destination = paths
        config = FakeConfig(arc_fileops="move")

        result = place(
            source,
            destination,
            Purpose.ONE_OFF,
            on_existing=OnExisting.UNGUARDED,
            multiple=True,
            config=config,
        )

        assert result.effective_mode == "copy"
        assert os.path.exists(source)

    def test_a_config_mutated_after_import_is_still_honoured(self, paths):
        """The #303 invariant. Nothing may capture the mode before the call."""
        source, destination = paths
        config = FakeConfig(file_opts="move")
        config.FILE_OPTS = "hardlink"

        result = place(source, destination, Purpose.SERIES, on_existing=OnExisting.UNGUARDED, config=config)

        assert result.effective_mode == "hardlink"
        assert os.path.exists(source)

    def test_place_has_no_parameter_that_accepts_a_mode(self):
        import inspect

        from comicarr.app.common import placement

        parameters = set(inspect.signature(placement.place).parameters)

        assert "mode" not in parameters
        assert "file_opts" not in parameters
        assert "os_detect" not in parameters, "dropped as dead in #334"

    def test_unsupported_mode_raises(self, paths):
        source, destination = paths

        with pytest.raises(PlacementError):
            place(
                source,
                destination,
                Purpose.SERIES,
                on_existing=OnExisting.UNGUARDED,
                config=FakeConfig(file_opts="teleport"),
            )


# ---------------------------------------------------------------------------
# Source survival, per mode and purpose
# ---------------------------------------------------------------------------


class TestSourceSurvival:
    @pytest.mark.parametrize("mode", ("copy", "hardlink", "softlink"))
    def test_non_move_modes_leave_the_source_in_place(self, paths, mode):
        source, destination = paths

        result = place(
            source, destination, Purpose.SERIES, on_existing=OnExisting.UNGUARDED, config=FakeConfig(file_opts=mode)
        )

        assert os.path.lexists(source)
        assert result.source_survived is True
        assert os.path.exists(destination)

    def test_move_consumes_the_source(self, paths):
        source, destination = paths

        result = place(
            source, destination, Purpose.SERIES, on_existing=OnExisting.UNGUARDED, config=FakeConfig(file_opts="move")
        )

        assert not os.path.exists(source)
        assert result.source_survived is False
        assert result.effective_mode == "move"

    def test_non_arc_softlink_leaves_a_symlink_at_the_source(self, paths):
        """The sharp edge: the source path survives, but as a link into the library."""
        source, destination = paths

        result = place(
            source,
            destination,
            Purpose.SERIES,
            on_existing=OnExisting.UNGUARDED,
            config=FakeConfig(file_opts="softlink"),
        )

        assert result.source_survived is True
        assert result.source_is_symlink is True
        assert os.path.islink(source)
        assert os.path.realpath(source) == os.path.realpath(destination)

    def test_arc_softlink_leaves_the_source_untouched(self, paths):
        source, destination = paths

        result = place(
            source,
            destination,
            Purpose.ARC,
            on_existing=OnExisting.UNGUARDED,
            config=FakeConfig(arc_fileops="softlink"),
        )

        assert result.source_is_symlink is False
        assert not os.path.islink(source)
        assert os.path.islink(destination)

    def test_arc_move_degrades_to_copy_to_keep_the_series_file(self, paths):
        source, destination = paths

        result = place(
            source, destination, Purpose.ARC, on_existing=OnExisting.UNGUARDED, config=FakeConfig(arc_fileops="move")
        )

        assert result.effective_mode == "copy"
        assert os.path.exists(source)

    def test_arc_relative_softlink_is_relative(self, paths):
        source, destination = paths

        place(
            source,
            destination,
            Purpose.ARC,
            on_existing=OnExisting.UNGUARDED,
            config=FakeConfig(arc_fileops="softlink", relative=True),
        )

        assert not os.path.isabs(os.readlink(destination))
        assert os.path.exists(destination)


# ---------------------------------------------------------------------------
# Fallbacks -- the paths file_ops never had coverage for
# ---------------------------------------------------------------------------


class TestFallbacks:
    def test_hardlink_drops_to_copy_on_exdev(self, paths):
        source, destination = paths

        with patch("comicarr.app.common.placement.os.link", side_effect=OSError(errno.EXDEV, "cross-device")):
            result = place(
                source,
                destination,
                Purpose.SERIES,
                on_existing=OnExisting.UNGUARDED,
                config=FakeConfig(file_opts="hardlink"),
            )

        assert result.effective_mode == "copy", "the caller must be able to see the link never happened"
        assert os.path.exists(destination)
        assert os.path.exists(source)

    def test_hardlink_failure_that_is_not_exdev_raises(self, paths):
        source, destination = paths

        with patch("comicarr.app.common.placement.os.link", side_effect=OSError(errno.EPERM, "no hardlinks here")):
            with pytest.raises(PlacementError):
                place(
                    source,
                    destination,
                    Purpose.SERIES,
                    on_existing=OnExisting.UNGUARDED,
                    config=FakeConfig(file_opts="hardlink"),
                )

    def test_arc_softlink_drops_to_copy_when_symlink_fails(self, paths):
        source, destination = paths

        with patch("comicarr.app.common.placement.os.symlink", side_effect=OSError("nope")):
            result = place(
                source,
                destination,
                Purpose.ARC,
                on_existing=OnExisting.UNGUARDED,
                config=FakeConfig(arc_fileops="softlink"),
            )

        assert result.effective_mode == "copy"
        assert os.path.exists(destination)
        assert not os.path.islink(destination)

    @pytest.mark.parametrize("policy", [OnExisting.UNGUARDED, OnExisting.DISPLACE])
    def test_a_failed_softlink_move_never_copies_back_the_old_destination(self, paths, policy):
        source, destination = paths
        with open(destination, "wb") as handle:
            handle.write(b"previous edition")
        failure = OSError("move failed")
        with (
            patch("comicarr.app.common.placement.shutil.move", side_effect=failure),
            patch("comicarr.app.common.placement._copy") as copy,
            pytest.raises(PlacementError) as caught,
        ):
            place(source, destination, Purpose.SERIES, on_existing=policy, config=FakeConfig(file_opts="softlink"))

        assert caught.value.__cause__ is failure
        assert caught.value.mode == "softlink"
        copy.assert_not_called()
        assert open(source, "rb").read() == b"payload"
        assert open(destination, "rb").read() == b"previous edition"

    def test_a_failed_symlink_after_a_successful_move_restores_the_download_as_a_copy(self, paths):
        source, destination = paths
        with patch("comicarr.app.common.placement.os.symlink", side_effect=OSError("no symlinks")):
            result = place(
                source,
                destination,
                Purpose.SERIES,
                on_existing=OnExisting.UNGUARDED,
                config=FakeConfig(file_opts="softlink"),
            )

        assert result.effective_mode == "copy"
        assert not os.path.islink(source)
        assert open(source, "rb").read() == open(destination, "rb").read() == b"payload"

    def test_a_failed_fallback_still_raises(self, paths):
        source, destination = paths

        with (
            patch("comicarr.app.common.placement.os.link", side_effect=OSError(errno.EXDEV, "cross-device")),
            patch("comicarr.app.common.placement._cloned", return_value=False),
            patch("comicarr.app.common.placement.shutil.copyfile", side_effect=OSError("disk full")),
        ):
            with pytest.raises(PlacementError):
                place(
                    source,
                    destination,
                    Purpose.SERIES,
                    on_existing=OnExisting.UNGUARDED,
                    config=FakeConfig(file_opts="hardlink"),
                )


# ---------------------------------------------------------------------------
# Policies
# ---------------------------------------------------------------------------


class TestUnguarded:
    @pytest.mark.parametrize("mode", ("copy", "move", "softlink"))
    def test_three_of_four_modes_replace_the_destination(self, paths, mode):
        """Measured behaviour, preserved deliberately. Only hardlink refuses."""
        source, destination = paths
        with open(destination, "wb") as handle:
            handle.write(b"stale")

        place(source, destination, Purpose.SERIES, on_existing=OnExisting.UNGUARDED, config=FakeConfig(file_opts=mode))

        assert open(destination, "rb").read() == b"payload"

    def test_hardlink_alone_refuses_an_existing_destination(self, paths):
        source, destination = paths
        with open(destination, "wb") as handle:
            handle.write(b"stale")

        with pytest.raises(PlacementError):
            place(
                source,
                destination,
                Purpose.SERIES,
                on_existing=OnExisting.UNGUARDED,
                config=FakeConfig(file_opts="hardlink"),
            )

        assert open(destination, "rb").read() == b"stale"


class TestSkip:
    def test_an_existing_file_means_no_placement_and_no_error(self, paths):
        source, destination = paths
        with open(destination, "wb") as handle:
            handle.write(b"already here")

        result = place(
            source, destination, Purpose.ARC, on_existing=OnExisting.SKIP, config=FakeConfig(arc_fileops="copy")
        )

        assert result.outcome is Outcome.ALREADY_PLACED
        assert result.source_survived is True
        assert open(destination, "rb").read() == b"already here"

    def test_a_dangling_symlink_is_not_a_file_so_placement_proceeds(self, paths):
        """isfile, not lexists -- matches the storyarcs guard exactly."""
        source, destination = paths
        target = os.path.join(os.path.dirname(destination), "gone.cbz")
        os.symlink(target, destination)

        result = place(
            source, destination, Purpose.ARC, on_existing=OnExisting.SKIP, config=FakeConfig(arc_fileops="copy")
        )

        assert result.outcome is Outcome.PLACED, "SKIP must not short-circuit on a dangling symlink"
        assert open(target, "rb").read() == b"payload"

    def test_an_empty_destination_places_normally(self, paths):
        source, destination = paths

        result = place(
            source, destination, Purpose.ARC, on_existing=OnExisting.SKIP, config=FakeConfig(arc_fileops="copy")
        )

        assert result.outcome is Outcome.PLACED
        assert os.path.exists(destination)


class TestDisplace:
    def test_an_already_placed_file_short_circuits(self, paths):
        source, destination = paths
        os.link(source, destination)

        result = place(
            source,
            destination,
            Purpose.SERIES,
            on_existing=OnExisting.DISPLACE,
            config=FakeConfig(file_opts="hardlink"),
        )

        assert result.outcome is Outcome.ALREADY_PLACED
        assert os.path.exists(source)

    @pytest.mark.parametrize("mode", MODES)
    def test_a_different_file_is_replaced_under_every_mode(self, paths, mode):
        source, destination = paths
        with open(destination, "wb") as handle:
            handle.write(b"stale")

        result = place(
            source, destination, Purpose.SERIES, on_existing=OnExisting.DISPLACE, config=FakeConfig(file_opts=mode)
        )

        assert result.outcome is Outcome.PLACED
        assert open(destination, "rb").read() == b"payload"

    def test_the_displaced_marker_is_cleaned_up_on_success(self, paths):
        source, destination = paths
        with open(destination, "wb") as handle:
            handle.write(b"stale")

        place(source, destination, Purpose.SERIES, on_existing=OnExisting.DISPLACE, config=FakeConfig(file_opts="copy"))

        assert not os.path.exists(destination + ".comicarr-displaced")

    def test_a_failed_placement_restores_the_previous_file(self, paths):
        source, destination = paths
        with open(destination, "wb") as handle:
            handle.write(b"the copy the operator already had")

        with (
            patch("comicarr.app.common.placement._cloned", return_value=False),
            patch("comicarr.app.common.placement.shutil.copyfile", side_effect=OSError("disk full")),
        ):
            with pytest.raises(PlacementError):
                place(
                    source,
                    destination,
                    Purpose.SERIES,
                    on_existing=OnExisting.DISPLACE,
                    config=FakeConfig(file_opts="copy"),
                )

        assert open(destination, "rb").read() == b"the copy the operator already had"
        assert not os.path.exists(destination + ".comicarr-displaced")

    def test_an_orphaned_marker_is_clobbered_rather_than_stranding_the_file(self, paths):
        source, destination = paths
        with open(destination, "wb") as handle:
            handle.write(b"stale")
        with open(destination + ".comicarr-displaced", "wb") as handle:
            handle.write(b"orphan from an earlier crash")

        result = place(
            source, destination, Purpose.SERIES, on_existing=OnExisting.DISPLACE, config=FakeConfig(file_opts="copy")
        )

        assert result.outcome is Outcome.PLACED
        assert open(destination, "rb").read() == b"payload"

    def test_a_failed_displace_raises_before_placing(self, paths):
        source, destination = paths
        with open(destination, "wb") as handle:
            handle.write(b"stale")

        with patch("comicarr.app.common.placement.os.replace", side_effect=OSError("read-only")):
            with pytest.raises(PlacementError):
                place(
                    source,
                    destination,
                    Purpose.SERIES,
                    on_existing=OnExisting.DISPLACE,
                    config=FakeConfig(file_opts="copy"),
                )

        assert open(destination, "rb").read() == b"stale"


class TestRefuse:
    @pytest.mark.parametrize("mode", MODES)
    def test_an_existing_destination_is_never_replaced(self, paths, mode):
        source, destination = paths
        with open(destination, "wb") as handle:
            handle.write(b"the operator's file")

        with pytest.raises(PlacementError):
            place(source, destination, Purpose.IMPORT, on_existing=OnExisting.REFUSE, config=FakeConfig(file_opts=mode))

        assert open(destination, "rb").read() == b"the operator's file"
        assert os.path.exists(source), "a refused placement must not consume the source"

    @pytest.mark.parametrize("mode", ("copy", "hardlink", "softlink"))
    def test_source_preserving_modes_keep_the_source_as_a_real_file(self, paths, mode):
        source, destination = paths

        result = place(
            source, destination, Purpose.IMPORT, on_existing=OnExisting.REFUSE, config=FakeConfig(file_opts=mode)
        )

        assert result.source_survived is True
        assert result.source_is_symlink is False, "an import must not replace the inbox file with a link"
        assert not os.path.islink(source)
        assert os.path.exists(destination)

    def test_move_consumes_the_source(self, paths):
        source, destination = paths

        result = place(
            source, destination, Purpose.IMPORT, on_existing=OnExisting.REFUSE, config=FakeConfig(file_opts="move")
        )

        assert result.source_survived is False
        assert not os.path.exists(source)
        assert open(destination, "rb").read() == b"payload"

    def test_move_publishes_through_a_temporary_file_across_filesystems(self, paths):
        source, destination = paths
        real_link = os.link
        calls = []

        def link_once_exdev(src, dst, *args, **kwargs):
            calls.append((src, dst))
            if len(calls) == 1:
                raise OSError(errno.EXDEV, "cross-device")
            return real_link(src, dst, *args, **kwargs)

        with patch("comicarr.app.common.placement.os.link", side_effect=link_once_exdev):
            result = place(
                source, destination, Purpose.IMPORT, on_existing=OnExisting.REFUSE, config=FakeConfig(file_opts="move")
            )

        assert result.effective_mode == "move", "a cross-filesystem move is still a move"
        assert not os.path.exists(source)
        assert open(destination, "rb").read() == b"payload"
        assert not [
            name for name in os.listdir(os.path.dirname(destination)) if name.startswith(".comicarr-import-")
        ], "the temporary file must not be left behind"

    def test_hardlink_degrades_to_an_atomic_copy_across_filesystems(self, paths):
        source, destination = paths
        real_link = os.link
        calls = []

        def link_first_exdev(src, dst, *args, **kwargs):
            calls.append((src, dst))
            if len(calls) == 1:
                raise OSError(errno.EXDEV, "cross-device")
            return real_link(src, dst, *args, **kwargs)

        with patch("comicarr.app.common.placement.os.link", side_effect=link_first_exdev):
            result = place(
                source,
                destination,
                Purpose.IMPORT,
                on_existing=OnExisting.REFUSE,
                config=FakeConfig(file_opts="hardlink"),
            )

        assert result.effective_mode == "copy"
        assert result.source_survived is True
        assert os.path.exists(source)
        assert open(destination, "rb").read() == b"payload"

    def test_a_failed_source_unlink_undoes_the_publish(self, paths):
        source, destination = paths

        real_unlink = os.unlink

        def refuse_to_unlink_the_source(path, *args, **kwargs):
            if path == source:
                raise OSError("busy")
            return real_unlink(path, *args, **kwargs)

        with patch("comicarr.app.common.placement.os.unlink", side_effect=refuse_to_unlink_the_source):
            with pytest.raises(PlacementError):
                place(
                    source,
                    destination,
                    Purpose.IMPORT,
                    on_existing=OnExisting.REFUSE,
                    config=FakeConfig(file_opts="move"),
                )

        assert os.path.exists(source), "the source must survive a failed move"
        assert not os.path.exists(destination), "source and destination must never both exist"

    def test_never_reports_already_placed_even_for_the_same_file(self, paths):
        """REFUSE refuses a same-file destination; it is a conflict, not a success."""
        source, destination = paths
        os.link(source, destination)

        with pytest.raises(PlacementError):
            place(
                source,
                destination,
                Purpose.IMPORT,
                on_existing=OnExisting.REFUSE,
                config=FakeConfig(file_opts="hardlink"),
            )


def _refuse(code):
    def call(*_args, **_kwargs):
        raise OSError(code, os.strerror(code))

    return call


class TestSharesWithoutLinksOrModes:
    """An import on exFAT, or on a share of another user, puts the whole file there and replaces nothing."""

    @pytest.fixture(params=("no-replace", "check"))
    def no_links(self, request, monkeypatch):
        """A disk without hard links, with and without a rename that refuses a taken name."""
        monkeypatch.setattr(placement.os, "link", _refuse(errno.EPERM))
        if request.param == "check":
            monkeypatch.setattr(placement, "_renamed_if_free", lambda *_: False)

    @pytest.fixture
    def other_disk(self, monkeypatch):
        """The import folder is on another disk than the library, which refuses modes and times."""
        real_link = os.link

        def link(src, dst):
            if os.path.dirname(src) != os.path.dirname(dst):
                _cross_device()
            real_link(src, dst)

        monkeypatch.setattr(placement.os, "link", link)
        monkeypatch.setattr(placement.os, "utime", _refuse(errno.EPERM))
        monkeypatch.setattr(placement.os, "chmod", _refuse(errno.EPERM))
        monkeypatch.setattr(placement, "_cloned", lambda *_: False)

    def _import(self, paths, mode):
        config = FakeConfig(imp_file_opts=mode)
        return place(*paths, Purpose.IMPORT, on_existing=OnExisting.REFUSE, config=config)

    @pytest.mark.parametrize("mode", ("move", "copy"))
    def test_an_import_reaches_a_disk_without_hard_links(self, paths, no_links, mode):
        source, destination = paths

        result = self._import(paths, mode)

        assert open(destination, "rb").read() == b"payload"
        assert result.source_survived is os.path.exists(source) is (mode == "copy")
        assert os.listdir(os.path.dirname(destination)) == [os.path.basename(destination)]

    @pytest.mark.parametrize("mode", ("move", "copy"))
    def test_a_taken_name_is_refused_without_hard_links_too(self, paths, no_links, mode):
        source, destination = paths
        with open(destination, "wb") as handle:
            handle.write(b"mine")

        with pytest.raises(PlacementError, match="exists"):
            self._import(paths, mode)

        assert open(source, "rb").read() == b"payload"
        assert open(destination, "rb").read() == b"mine"
        assert os.listdir(os.path.dirname(destination)) == [os.path.basename(destination)]

    @pytest.mark.skipif(sys.platform != "linux", reason="only Linux is asked for such a rename")
    def test_a_name_taken_at_the_last_moment_is_refused_by_the_rename_itself(self, paths, monkeypatch):
        source, destination = paths
        with open(destination, "wb") as handle:
            handle.write(b"mine")
        monkeypatch.setattr(placement.os, "link", _refuse(errno.EPERM))
        monkeypatch.setattr(placement.os, "lstat", _refuse(errno.ENOENT))

        with pytest.raises(FileExistsError):
            placement.publish_new(source, destination)

        assert open(destination, "rb").read() == b"mine"

    def test_a_folder_is_not_taken_for_a_file_on_a_disk_without_hard_links(self, tmp_path):
        (tmp_path / "folder").mkdir()

        with pytest.raises(OSError):
            placement.publish_new(str(tmp_path / "folder"), str(tmp_path / "Saga 001.cbz"))

        assert os.listdir(tmp_path) == ["folder"]

    def test_two_jobs_that_want_one_name_lose_no_file(self, paths, monkeypatch):
        source, destination = paths
        other = source + ".other"
        with open(other, "wb") as handle:
            handle.write(b"other")
        real_lstat = os.lstat

        def slow_lstat(path):
            try:
                return real_lstat(path)
            finally:
                if path == destination:
                    time.sleep(0.05)

        monkeypatch.setattr(placement.os, "link", _refuse(errno.EPERM))
        monkeypatch.setattr(placement, "_renamed_if_free", lambda *_: False)
        monkeypatch.setattr(placement.os, "lstat", slow_lstat)

        with ThreadPoolExecutor(2) as jobs:
            errors = [
                job.exception() for job in [jobs.submit(placement.publish_new, p, destination) for p in (source, other)]
            ]

        assert sorted(type(error) for error in errors if error) == [FileExistsError]
        assert os.path.exists(destination)
        assert os.path.exists(source) != os.path.exists(other)

    def test_a_name_that_cannot_be_checked_is_not_taken(self, paths, monkeypatch):
        source, destination = paths
        with open(destination, "wb") as handle:
            handle.write(b"mine")
        monkeypatch.setattr(placement.os, "link", _refuse(errno.EIO))
        monkeypatch.setattr(placement.os, "lstat", _refuse(errno.EIO))
        monkeypatch.setattr(placement, "_renamed_if_free", lambda *_: False)

        with pytest.raises(OSError):
            placement.publish_new(source, destination)

        assert open(source, "rb").read() == b"payload"
        assert open(destination, "rb").read() == b"mine"

    @pytest.mark.parametrize("mode", ("move", "copy", "hardlink"))
    def test_an_import_from_another_disk_reaches_a_share_that_refuses_modes_and_times(self, paths, other_disk, mode):
        source, destination = paths
        as_a_new_file = os.stat(source).st_mode

        result = self._import(paths, mode)

        assert open(destination, "rb").read() == b"payload"
        assert result.source_survived is os.path.exists(source) is (mode != "move")
        # A share may keep the first mode of a file, so that must not be the one of a private file.
        assert os.stat(destination).st_mode == as_a_new_file
        assert os.listdir(os.path.dirname(destination)) == [os.path.basename(destination)]

    @pytest.mark.parametrize("mode", ("move", "copy"))
    @pytest.mark.parametrize("fault", ("disk full", "a short copy"))
    def test_an_incomplete_copy_fails_there_and_leaves_the_original(self, paths, other_disk, monkeypatch, mode, fault):
        source, destination = paths

        def short(_src, dst, **_):
            with open(dst, "wb") as handle:
                handle.write(b"pay")
            if fault == "disk full":
                raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(placement.shutil, "copyfile", short)

        with pytest.raises(OSError):
            self._import(paths, mode)

        assert open(source, "rb").read() == b"payload"
        assert os.listdir(os.path.dirname(destination)) == []

    @pytest.mark.parametrize("mode", ("move", "copy"))
    @pytest.mark.parametrize("code", (errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL))
    def test_a_share_that_does_not_know_modes_or_times_gets_the_file(self, paths, other_disk, monkeypatch, mode, code):
        source, destination = paths
        monkeypatch.setattr(placement.os, "utime", _refuse(code))
        monkeypatch.setattr(placement.os, "chmod", _refuse(code))

        self._import(paths, mode)

        assert open(destination, "rb").read() == b"payload"
        assert os.path.exists(source) is (mode == "copy")

    @pytest.mark.parametrize("mode", ("move", "copy"))
    @pytest.mark.parametrize("code", (errno.ESTALE, errno.EIO))
    def test_a_share_that_drops_out_while_modes_are_set_fails_the_import(
        self, paths, other_disk, monkeypatch, mode, code
    ):
        source, destination = paths
        monkeypatch.setattr(placement.os, "utime", _refuse(code))

        with pytest.raises(OSError):
            self._import(paths, mode)

        assert open(source, "rb").read() == b"payload"
        assert os.listdir(os.path.dirname(destination)) == []

    def test_an_undone_import_returns_the_file_without_hard_links(self, paths, no_links):
        source, destination = paths
        self._import(paths, "move")

        placement.restore_moved_file(destination, source)

        assert open(source, "rb").read() == b"payload"
        assert os.listdir(os.path.dirname(destination)) == []

    def test_a_source_that_stays_undoes_the_import_without_hard_links(self, paths, monkeypatch):
        """The copy has lost its first name by then, so it is known by its state after the rename."""
        source, destination = paths
        real_unlink = os.unlink
        errors = iter((errno.EXDEV, errno.EPERM))
        monkeypatch.setattr(placement.os, "link", lambda *_: _refuse(next(errors))())
        monkeypatch.setattr(
            placement.os, "unlink", lambda path: _refuse(errno.EROFS)() if path == source else real_unlink(path)
        )

        with pytest.raises(PlacementError, match="consume"):
            self._import(paths, "move")

        assert open(source, "rb").read() == b"payload"
        assert os.listdir(os.path.dirname(destination)) == []


# ---------------------------------------------------------------------------
# The failure contract
# ---------------------------------------------------------------------------


class TestFailuresAlwaysRaise:
    def test_placement_error_is_an_oserror(self):
        assert issubclass(PlacementError, OSError)

    def test_a_narrow_oserror_handler_still_catches_it(self, paths):
        """storyarcs catches (OSError, IOError); migration must stay mechanical."""
        source, destination = paths

        caught = False
        try:
            place(
                source,
                destination,
                Purpose.SERIES,
                on_existing=OnExisting.UNGUARDED,
                config=FakeConfig(file_opts="move"),
            )
            place(
                source,
                destination,
                Purpose.SERIES,
                on_existing=OnExisting.UNGUARDED,
                config=FakeConfig(file_opts="move"),
            )
        except (OSError, IOError):
            caught = True

        assert caught

    def test_the_error_carries_the_context_a_log_line_needs(self, paths):
        source, destination = paths

        with pytest.raises(PlacementError) as excinfo:
            place(
                source,
                destination,
                Purpose.IMPORT,
                on_existing=OnExisting.UNGUARDED,
                config=FakeConfig(file_opts="teleport"),
            )

        assert excinfo.value.purpose is Purpose.IMPORT
        assert excinfo.value.mode == "teleport"
        assert excinfo.value.source == source
        assert excinfo.value.destination == destination

    def test_no_placement_returns_a_falsy_value(self, paths):
        """The swallow-and-return-False shape is what let #303 stay invisible."""
        source, destination = paths

        result = place(
            source, destination, Purpose.SERIES, on_existing=OnExisting.UNGUARDED, config=FakeConfig(file_opts="copy")
        )

        assert result


class TestOnExistingIsRequired:
    def test_place_refuses_to_run_without_a_policy(self, paths):
        source, destination = paths

        with pytest.raises(TypeError):
            place(source, destination, Purpose.SERIES, config=FakeConfig())


# ---------------------------------------------------------------------------
# A destination that is already the source (#1647)
# ---------------------------------------------------------------------------


class TestDestinationIsAlreadyTheSource:
    """Folder Monitor re-seeing a seeding download it already hardlinked must not abort."""

    def test_an_existing_hardlink_to_the_source_is_already_placed(self, paths):
        source, destination = paths
        os.link(source, destination)

        result = place(
            source,
            destination,
            Purpose.SERIES,
            on_existing=OnExisting.UNGUARDED,
            config=FakeConfig(file_opts="hardlink"),
        )

        assert result.outcome is Outcome.ALREADY_PLACED
        assert result.source_survived is True
        assert os.path.samefile(source, destination)

    def test_an_existing_symlink_to_the_source_is_already_placed(self, paths):
        source, destination = paths
        os.symlink(source, destination)

        result = place(
            source,
            destination,
            Purpose.SERIES,
            on_existing=OnExisting.UNGUARDED,
            config=FakeConfig(file_opts="softlink"),
        )

        assert result.outcome is Outcome.ALREADY_PLACED
        assert os.path.islink(destination)
        assert os.path.isfile(source) and not os.path.islink(source)

    @pytest.mark.parametrize("mode", ("copy", "move"))
    def test_other_modes_leave_both_names_in_place(self, paths, mode):
        source, destination = paths
        os.link(source, destination)

        result = place(
            source, destination, Purpose.SERIES, on_existing=OnExisting.UNGUARDED, config=FakeConfig(file_opts=mode)
        )

        assert result.outcome is Outcome.ALREADY_PLACED
        assert os.path.exists(source) and os.path.exists(destination)


# ---------------------------------------------------------------------------
# Sharing blocks across two mounts of one filesystem
# ---------------------------------------------------------------------------


def _cross_device(*_args, **_kwargs):
    raise OSError(errno.EXDEV, "cross-device")


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux is asked to share blocks")
class TestSharedBlocks:
    """Two Docker volumes on one Btrfs or XFS disk: no rename, no hardlink, but a clone.

    `ioctl` stands in for the filesystem, so the cases run on any disk.
    """

    @pytest.fixture
    def volumes(self, paths):
        source, destination = paths
        with open(source, "wb") as handle:
            handle.write(os.urandom(300_001))
        os.chmod(source, 0o640)
        os.utime(source, (1_000_000_000, 1_000_000_000))
        real_link = os.link

        def link(src, dst):
            if os.path.dirname(src) != os.path.dirname(dst):
                _cross_device()
            real_link(src, dst)

        with (
            patch.object(placement.os, "link", link),
            patch.object(placement.os, "rename", _cross_device),
        ):
            yield source, destination

    @staticmethod
    def _filesystem(share=1.0, before=None):
        """A filesystem that clones the stated length, or only a `share` of it."""

        def ioctl(target, request, argument):
            assert request == 0x4020940D
            source, start, length, offset = struct.unpack("=qQQQ", argument)
            assert start == offset == 0
            if before:
                before()
            os.pwrite(target.fileno(), os.pread(source, int(length * share), 0), 0)

        return patch.object(placement.fcntl, "ioctl", side_effect=ioctl)

    @pytest.mark.parametrize("policy", (OnExisting.UNGUARDED, OnExisting.DISPLACE, OnExisting.REFUSE))
    @pytest.mark.parametrize("mode", ("copy", "move", "hardlink"))
    def test_no_byte_is_copied_when_the_filesystem_shares_them(self, volumes, mode, policy):
        source, destination = volumes
        payload = open(source, "rb").read()

        with (
            self._filesystem() as ioctl,
            patch.object(placement.shutil, "copyfile", side_effect=AssertionError("copied the bytes")),
        ):
            result = place(source, destination, Purpose.SERIES, on_existing=policy, config=FakeConfig(mode))

        assert ioctl.call_count == 1
        assert result.effective_mode == ("move" if mode == "move" else "copy")
        assert os.path.exists(source) is (mode != "move")
        assert open(destination, "rb").read() == payload
        assert os.stat(destination).st_mode & 0o777 == 0o640
        assert os.listdir(os.path.dirname(destination)) == [os.path.basename(destination)]
        if mode == "move":
            assert os.stat(destination).st_mtime == 1_000_000_000

    @pytest.mark.parametrize(
        "code", (errno.EXDEV, errno.EOPNOTSUPP, errno.EINVAL, errno.EPERM, errno.ENOSPC, errno.EIO)
    )
    @pytest.mark.parametrize("mode", ("copy", "move", "hardlink"))
    def test_a_refusal_copies_the_bytes_as_before(self, volumes, mode, code):
        source, destination = volumes
        payload = open(source, "rb").read()

        with patch.object(placement.fcntl, "ioctl", side_effect=OSError(code, "refused")):
            place(source, destination, Purpose.SERIES, on_existing=OnExisting.UNGUARDED, config=FakeConfig(mode))

        assert open(destination, "rb").read() == payload

    @pytest.mark.parametrize("share", (0, 0.5))
    def test_a_short_clone_reported_as_a_success_is_not_believed(self, volumes, share):
        source, destination = volumes
        payload = open(source, "rb").read()

        with self._filesystem(share):
            place(source, destination, Purpose.SERIES, on_existing=OnExisting.UNGUARDED, config=FakeConfig("move"))

        assert not os.path.exists(source)
        assert open(destination, "rb").read() == payload

    def test_a_source_that_grows_meanwhile_is_copied_to_its_new_end(self, volumes):
        source, destination = volumes

        def grow():
            with open(source, "ab") as handle:
                handle.write(b"the last page")

        with self._filesystem(before=grow):
            place(source, destination, Purpose.SERIES, on_existing=OnExisting.UNGUARDED, config=FakeConfig("copy"))

        assert open(destination, "rb").read() == open(source, "rb").read()
        assert open(destination, "rb").read().endswith(b"the last page")

    def test_a_shorter_file_replaces_a_longer_one_completely(self, volumes):
        source, destination = volumes
        with open(destination, "wb") as handle:
            handle.write(b"x" * 900_000)

        with self._filesystem():
            place(source, destination, Purpose.SERIES, on_existing=OnExisting.UNGUARDED, config=FakeConfig("copy"))

        assert open(destination, "rb").read() == open(source, "rb").read()

    def test_a_destination_that_is_the_source_keeps_its_bytes(self, volumes):
        source, destination = volumes
        payload = open(source, "rb").read()
        os.symlink(source, destination)

        with self._filesystem() as ioctl, pytest.raises(shutil.SameFileError):
            placement._copy2(source, destination)

        ioctl.assert_not_called()
        assert open(source, "rb").read() == payload

    def test_a_named_pipe_is_not_waited_for(self, volumes):
        source, destination = volumes
        os.mkfifo(destination)

        with pytest.raises(shutil.SpecialFileError):
            placement._copy2(source, destination)


class TestWholeCopies:
    """Two volumes: a copy has the final name only once it is complete."""

    OLD = b"the comic that was there before"

    @pytest.fixture
    def volumes(self, paths):
        real_link = os.link

        def link(src, dst):
            if os.path.dirname(src) != os.path.dirname(dst):
                _cross_device()
            real_link(src, dst)

        with (
            patch.object(placement.os, "link", link),
            patch.object(placement.os, "rename", _cross_device),
            patch.object(placement, "_cloned", return_value=False),
        ):
            yield paths

    def _library(self, destination):
        folder = os.path.dirname(destination)
        return {name: open(os.path.join(folder, name), "rb").read() for name in os.listdir(folder)}

    def _place(self, source, destination, mode="move", policy=OnExisting.UNGUARDED):
        return place(source, destination, Purpose.SERIES, on_existing=policy, config=FakeConfig(mode))

    @pytest.mark.parametrize("old", (False, True))
    @pytest.mark.parametrize("mode", ("copy", "move", "softlink", "hardlink"))
    def test_a_copy_that_stops_half_way_changes_nothing(self, volumes, mode, old):
        source, destination = volumes
        if old and mode == "hardlink":
            pytest.skip("a hardlink never replaces a file")
        if old:
            with open(destination, "wb") as handle:
                handle.write(self.OLD)
        before = self._library(destination)
        meanwhile = []

        def half(src, dst, **_):
            with open(dst, "wb") as handle:
                handle.write(b"pay")
            library = self._library(destination)
            meanwhile.append(library.get(os.path.basename(destination)))
            # A scan goes by the extension.
            assert not [name for name in library.keys() - before.keys() if os.path.splitext(name)[1]]
            raise OSError(errno.ENOSPC, "No space left on device")

        with patch.object(placement.shutil, "copyfile", half), pytest.raises(PlacementError):
            self._place(source, destination, mode)

        assert meanwhile == [self.OLD if old else None]
        assert self._library(destination) == before
        assert open(source, "rb").read() == b"payload"

    def test_a_softlink_that_becomes_a_copy_puts_no_half_comic_back(self, paths):
        source, destination = paths

        def half(src, dst, **_):
            with open(dst, "wb") as handle:
                handle.write(b"pay")
            raise OSError(errno.ENOSPC, "No space left on device")

        with (
            patch.object(placement.os, "symlink", side_effect=OSError(errno.EPERM, "no links here")),
            patch.object(placement, "_cloned", return_value=False),
            patch.object(placement.shutil, "copyfile", half),
            pytest.raises(PlacementError),
        ):
            self._place(source, destination, "softlink")

        assert os.listdir(os.path.dirname(source)) == []
        assert open(destination, "rb").read() == b"payload"

    def test_what_a_killed_copy_left_is_removed_a_day_later(self, volumes):
        source, destination = volumes
        folder = os.path.dirname(destination)
        ours = ".comicarr-import-" + "0a" * 16
        for name in (ours, ".comicarr-import-notes", "Saga 000.cbz"):
            open(os.path.join(folder, name), "wb").close()

        with patch.object(placement.time, "time", return_value=os.stat(folder).st_ctime + 86_300):
            self._place(source, destination, "copy")
        assert ours in os.listdir(folder)
        with patch.object(placement.time, "time", return_value=os.stat(folder).st_ctime + 86_500):
            self._place(source, destination, "copy")

        assert sorted(os.listdir(folder)) == [".comicarr-import-notes", "Saga 000.cbz", "Saga 001.cbz"]

    @pytest.mark.parametrize("works", (True, False))
    def test_a_file_that_a_kill_left_moved_aside_is_not_left_there(self, volumes, works):
        source, destination = volumes
        with open(destination + ".comicarr-displaced", "wb") as handle:
            handle.write(self.OLD)

        if works:
            self._place(source, destination, policy=OnExisting.DISPLACE)
        else:
            with (
                patch.object(placement.shutil, "copyfile", side_effect=OSError(errno.ENOSPC, "full")),
                pytest.raises(PlacementError),
            ):
                self._place(source, destination, policy=OnExisting.DISPLACE)

        assert self._library(destination) == {os.path.basename(destination): b"payload" if works else self.OLD}

    # The cases below hold without the swap too: each names where it has to stand back.

    def test_the_hardlink_in_an_arc_folder_stays_the_same_file(self, volumes):
        source, destination = volumes
        with open(destination, "wb") as handle:
            handle.write(self.OLD)
        arc = os.path.join(os.path.dirname(destination), "001-Saga 001.cbz")
        os.link(destination, arc)

        self._place(source, destination)

        assert open(arc, "rb").read() == b"payload"
        assert os.path.samefile(destination, arc)

    @pytest.mark.parametrize("free, in_place", ((6, True), (7, False)))
    def test_an_upgrade_that_only_fits_in_place_of_the_old_file_still_works(self, volumes, free, in_place):
        source, destination = volumes
        with open(destination, "wb") as handle:
            handle.write(b"o")
        inode = os.stat(destination).st_ino

        with patch.object(placement.shutil, "disk_usage", return_value=shutil._ntuple_diskusage(100, 0, free)):
            self._place(source, destination)

        assert self._library(destination) == {os.path.basename(destination): b"payload"}
        assert (os.stat(destination).st_ino == inode) is in_place

    @pytest.mark.parametrize("refused", ("a new file", "the rename"))
    def test_a_folder_that_refuses_the_swap_gets_the_file_as_before(self, volumes, refused):
        source, destination = volumes
        with open(destination, "wb") as handle:
            handle.write(self.OLD)
        real_open, real_replace = open, os.replace

        def opened(name, mode="r", *args, **kwargs):
            if "x" in mode and refused == "a new file":
                raise PermissionError(errno.EACCES, "refused")
            return real_open(name, mode, *args, **kwargs)

        def replace(src, dst):
            if refused == "the rename":
                raise PermissionError(errno.EPERM, "refused")
            real_replace(src, dst)

        with (
            patch.object(placement, "open", opened, create=True),
            patch.object(placement.os, "replace", replace),
        ):
            self._place(source, destination)

        assert self._library(destination) == {os.path.basename(destination): b"payload"}
        assert not os.path.exists(source)

    @pytest.mark.parametrize("allowed", (True, False))
    def test_a_replaced_file_keeps_its_owner_where_that_is_allowed(self, volumes, allowed):
        source, destination = volumes
        with open(destination, "wb") as handle:
            handle.write(self.OLD)
        old = os.stat(destination)

        refused = None if allowed else PermissionError(errno.EPERM, "refused")
        with patch.object(placement.os, "chown", side_effect=refused) as chown:
            self._place(source, destination)

        assert [call.args[1:] for call in chown.call_args_list] == [(old.st_uid, old.st_gid)]
        assert self._library(destination) == {os.path.basename(destination): b"payload"}

    def test_a_share_that_refuses_the_file_mode_still_gets_the_comic(self, volumes):
        source, destination = volumes

        with patch.object(placement.shutil, "copystat", side_effect=PermissionError(errno.EPERM, "refused")):
            result = self._place(source, destination)

        assert self._library(destination) == {os.path.basename(destination): b"payload"}
        assert result.effective_mode == "move"
        assert not os.path.exists(source)

    @pytest.mark.parametrize("error", (errno.EACCES, errno.EPERM, errno.EROFS))
    @pytest.mark.parametrize("on_existing", (OnExisting.UNGUARDED, OnExisting.DISPLACE))
    def test_a_download_that_cannot_be_removed_is_in_the_library_and_stays(self, volumes, error, on_existing):
        source, destination = volumes

        with patch.object(placement.os, "unlink", side_effect=OSError(error, "refused", source)):
            result = self._place(source, destination, policy=on_existing)

        assert (result.effective_mode, result.source_survived) == ("copy", True)
        assert self._library(destination) == {os.path.basename(destination): b"payload"}
        assert open(source, "rb").read() == b"payload"

    def test_on_one_volume_the_file_is_only_renamed(self, paths):
        source, destination = paths
        inode = os.stat(source).st_ino

        with patch.object(placement, "_remove_unfinished_copies", side_effect=AssertionError("looked")):
            self._place(source, destination)

        assert os.stat(destination).st_ino == inode
