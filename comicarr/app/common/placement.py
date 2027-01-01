#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The one place a file is put somewhere.

Callers pass **intent** -- a `Purpose` and an `OnExisting` policy -- never a
resolved file-operation mode. The mode is read from config *inside* `place()`,
at call time, so a caller cannot bind a stale value: there is no public callable
that accepts one. That is the whole point of the module. Reading `FILE_OPTS`
early and passing it down is what let manga post-processing destroy the
operator's download while the setting said `hardlink`.

Config is injected as a *source* (`config`), defaulting to `runtime.current().config`, so
tests swap the object rather than the values.

Failures always raise `PlacementError`. It subclasses `OSError` so callers that
already catch `OSError` keep working unchanged.
"""

import contextlib
import ctypes
import errno
import logging
import os
import re
import shutil
import stat
import struct
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path

if sys.platform == "linux":
    import fcntl

log = logging.getLogger("comicarr")

DISPLACED_SUFFIX = ".comicarr-displaced"

# A copy is called this until it is complete. It has no extension, so scans pass it by.
UNFINISHED_PREFIX = ".comicarr-import-"
_UNFINISHED_NAME = re.compile(re.escape(UNFINISHED_PREFIX) + "[0-9a-f]{32}")  # as `place_under_free_name` makes it

# FICLONERANGE from linux/fs.h.
_CLONE_RANGE = 0x4020940D

# From linux/fcntl.h and linux/fs.h.
_AT_FDCWD = -100
_RENAME_NOREPLACE = 1

_RENAME_LOCK = threading.Lock()


class Purpose(Enum):
    """Why a file is being placed. Selects the config key and the mechanics."""

    SERIES = auto()
    IMPORT = auto()
    ONE_OFF = auto()
    ARC = auto()
    RELOCATE = auto()


class OnExisting(Enum):
    """What to do when the destination is already occupied."""

    UNGUARDED = auto()
    DISPLACE = auto()
    SKIP = auto()
    REFUSE = auto()


class Outcome(Enum):
    PLACED = auto()
    ALREADY_PLACED = auto()


class PlacementError(OSError):
    """A placement did not happen.

    Subclasses OSError deliberately: `storyarcs/service.py` catches the narrow
    `(OSError, IOError)`, so migration stays mechanical rather than
    behaviour-changing.
    """

    def __init__(self, message, *, purpose=None, mode=None, source=None, destination=None):
        super().__init__(message)
        self.purpose = purpose
        self.mode = mode
        self.source = source
        self.destination = destination


@dataclass(frozen=True)
class PlacementResult:
    """What actually happened. Describes success only -- failures raise.

    `source_survived` and `source_is_symlink` are recorded by the mechanic that
    ran rather than re-derived from the mode, because the same mode does
    different things to the source depending on purpose and policy: non-arc
    `softlink` moves the file and leaves a symlink behind at the source path,
    arc `softlink` does not touch the source at all, and the REFUSE publish uses
    a third shape again. Deriving that from `(purpose, effective_mode)` was the
    original plan and it is not derivable.
    """

    outcome: Outcome
    effective_mode: str
    destination: str
    purpose: Purpose
    on_existing: OnExisting
    source_survived: bool
    source_is_symlink: bool


def place(source, destination, purpose, *, on_existing, multiple=False, config=None) -> PlacementResult:
    """Place `source` at `destination` according to intent.

    `on_existing` is required and has no default. UNGUARDED covers five of the
    eight call sites and would be the obvious default, which is exactly why it
    is not one -- it is the policy nobody chose, and a default would let new
    callers inherit it silently.
    """
    if config is None:
        from comicarr.app.core import runtime

        config = runtime.current().config

    mode = _resolve_mode(config, purpose, multiple)
    arc = purpose is Purpose.ARC
    softlink_type = _resolve_softlink_type(config, purpose)

    if os.pardir in Path(destination).parts or os.path.basename(destination) in ("", "."):
        _fail("invalid placement destination", purpose=purpose, mode=mode, source=source, destination=destination)

    if on_existing is OnExisting.SKIP:
        if os.path.isfile(destination):
            return _already_placed(destination, purpose, on_existing, mode)

    elif on_existing is OnExisting.UNGUARDED:
        if is_same_file(source, destination):
            return _already_placed(destination, purpose, on_existing, mode)

    elif on_existing is OnExisting.DISPLACE:
        return _place_displacing(
            source, destination, purpose, on_existing, mode=mode, arc=arc, softlink_type=softlink_type
        )

    elif on_existing is OnExisting.REFUSE:
        return _place_refusing(source, destination, purpose, on_existing, mode=mode)

    effective, survived, is_symlink = _apply(
        source, destination, purpose=purpose, mode=mode, arc=arc, softlink_type=softlink_type
    )
    return PlacementResult(
        outcome=Outcome.PLACED,
        effective_mode=effective,
        destination=destination,
        purpose=purpose,
        on_existing=on_existing,
        source_survived=survived,
        source_is_symlink=is_symlink,
    )


def is_same_file(source, destination):
    """True when `destination` already names `source`'s file: a hardlink to it or a link back to it.

    A seeding download that Folder Monitor sees again is already in the library
    under a hardlink (#1647). Placing it a second time fails with EEXIST, so the
    caller must learn it is done instead. A different file at the destination
    is not the same file, and keeps failing as before.
    """
    try:
        return os.path.samefile(source, destination)
    except OSError:
        return False


def _already_placed(destination, purpose, on_existing, mode) -> PlacementResult:
    return PlacementResult(
        outcome=Outcome.ALREADY_PLACED,
        effective_mode=mode,
        destination=destination,
        purpose=purpose,
        on_existing=on_existing,
        source_survived=True,
        source_is_symlink=False,
    )


def _unset_file_opts(value):
    """True when IMP_FILE_OPTS should follow FILE_OPTS.

    The empty registry default, a missing attribute, and the Mylar-era
    string ``None`` are all "not set". Invalid values are left alone so
    ``place()`` fails the same way a bad FILE_OPTS does.
    """
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    return value.strip().casefold() in ("", "none")


def _resolve_mode(config, purpose, multiple):
    """Read the operative mode from config. Called once per `place()`, never cached."""
    if purpose is Purpose.RELOCATE:
        return "move"
    if purpose in (Purpose.ONE_OFF, Purpose.ARC):
        if multiple is True:
            return "copy"
        return config.ARC_FILEOPS
    if purpose is Purpose.IMPORT:
        import_mode = getattr(config, "IMP_FILE_OPTS", None)
        if not _unset_file_opts(import_mode):
            return import_mode.strip().casefold() if isinstance(import_mode, str) else import_mode
    return config.FILE_OPTS


def imports_are_moved(config) -> bool:
    """True when placing an imported file takes it out of the import folder."""
    return _resolve_mode(config, Purpose.IMPORT, None) == "move"


def downloads_are_moved(config) -> bool:
    """True when placing a download in its series folder takes it out of the download folder."""
    return _resolve_mode(config, Purpose.SERIES, None) == "move"


def _resolve_softlink_type(config, purpose):
    if purpose in (Purpose.ONE_OFF, Purpose.ARC):
        if config.ARC_FILEOPS_SOFTLINK_RELATIVE is True:
            return "relative"
    return "absolute"


def _fail(message, *, purpose, mode, source, destination, cause=None):
    error = PlacementError(message, purpose=purpose, mode=mode, source=source, destination=destination)
    if cause is not None:
        raise error from cause
    raise error


def _cloned(source, destination):
    """Make `destination` a clone of `source` that shares its blocks. True only when it is complete.

    Two Docker volumes on one disk refuse a rename and a hardlink between them,
    but Btrfs and XFS can still give both files the same blocks, so nothing has
    to be read or written. On False the caller copies the bytes, which replaces
    whatever this left behind.

    `os.copy_file_range` would reach a few more systems, but it can stop half
    way or report an end that is not there on some network filesystems. A clone
    of a stated length is refused instead.
    """
    if sys.platform != "linux":
        return False
    try:
        # Opening a named pipe would wait for its other end.
        if not os.path.isfile(source) or (os.path.lexists(destination) and not os.path.isfile(destination)):
            return False
        with (
            open(source, "rb") as src,
            open(os.open(destination, os.O_WRONLY | os.O_CREAT, 0o666), "wb") as dst,
        ):
            size = os.fstat(src.fileno()).st_size
            # Opened without truncating: a destination with bytes in it may be the source itself.
            if size == 0 or os.fstat(dst.fileno()).st_size != 0:
                return False
            fcntl.ioctl(dst, _CLONE_RANGE, struct.pack("=qQQQ", src.fileno(), 0, size, 0))
            return os.fstat(dst.fileno()).st_size == size == os.fstat(src.fileno()).st_size
    except OSError:
        return False


def _copy(source, destination):
    """`shutil.copy`, for a share that refuses modes too, and without moving the bytes when the disk can share them."""
    return _copy_with(shutil.copymode, source, destination)


def _copy2(source, destination):
    """`shutil.copy2`, for a share that refuses times too, and without moving the bytes when the disk can share them."""
    return _copy_with(shutil.copystat, source, destination)


def _copy_with(attributes, source, destination):
    if os.path.isdir(destination):  # As `shutil.copy` has it.
        destination = os.path.join(destination, os.path.basename(source))
    if not _cloned(source, destination):
        shutil.copyfile(source, destination)
    _keep_attributes(attributes, source, destination)
    return destination


def copy_with_mode(source, destination):
    """Copy a file and its mode. A share that refuses the mode still gets the whole file."""
    _copy(source, destination)


def _swap_in(source, destination):
    """Give `destination` the bytes of `source` in one step. False if that is not possible here.

    A copy that stops half way, on a full disk or a kill, then leaves neither half a comic that
    a rescan counts as downloaded nor a damaged earlier file.
    """
    existing = None
    try:
        existing = os.lstat(destination)
        # A swap would part the names of one file, such as the hardlink in a story-arc folder.
        if not stat.S_ISREG(existing.st_mode) or existing.st_nlink > 1:
            return False
    except FileNotFoundError:
        pass
    except OSError:
        return False

    folder = os.path.dirname(destination)
    fresh = os.path.join(folder, UNFINISHED_PREFIX + uuid.uuid4().hex)
    _remove_unfinished_copies(folder)
    try:
        open(fresh, "x").close()
    except OSError as e:
        if e.errno in (errno.ENOSPC, errno.EDQUOT):
            raise
        # The folder takes no new file, but a file that is there may still be written to.
        return False
    try:
        if not _cloned(source, fresh):
            if existing is not None:
                size, free = os.stat(source).st_size, shutil.disk_usage(folder).free
                # An upgrade that only fits in place of the old file must not fail for that.
                if free < size <= free + existing.st_size:
                    return False
            shutil.copyfile(source, fresh)
        if existing is not None:
            # Writing over the old file kept its owner. Windows has no `chown`.
            with contextlib.suppress(OSError, AttributeError):
                os.chown(fresh, existing.st_uid, existing.st_gid)
        try:
            os.replace(fresh, destination)
            return True
        except OSError as e:
            # Another program may hold the old file open, or the share cannot rename.
            log.warning("[PLACEMENT] Unable to rename the copy, so writing to %s itself: %s" % (destination, e))
            return False
    finally:
        with contextlib.suppress(OSError):
            os.remove(fresh)


def _copy_whole(source, destination):
    if not _swap_in(source, destination):
        return _copy(source, destination)
    # Only now, as some shares refuse this and the library has the file by then.
    _keep_attributes(shutil.copymode, source, destination)
    return destination


def _copy2_whole(source, destination):
    if not _swap_in(source, destination):
        return _copy2(source, destination)
    _keep_attributes(shutil.copystat, source, destination)
    return destination


def _keep_attributes(copy, source, destination):
    """Give a complete copy the mode or times of its source. Some shares refuse that, each with its own error."""
    try:
        copy(source, destination)
    except OSError as e:
        # A disk or share that fails may not have the bytes either.
        if e.errno in (errno.EIO, errno.ESTALE) or os.path.getsize(source) != os.path.getsize(destination):
            raise
        log.warning("[PLACEMENT] Unable to set the mode or times of %s: %s" % (destination, e))


def _move_or_copy(source, destination):
    """Move a file, or only copy it when it can't be removed. Returns whether it is still there.

    A download that belongs to another user, or is mounted read-only, can be read
    but not removed. The library has the comic then, so this is no failed import:
    calling it one brought the same copy back at every scan.
    """
    complete = False

    def copy(src, dst):
        nonlocal complete
        _copy2_whole(src, dst)
        complete = True

    try:
        shutil.move(source, destination, copy_function=copy)
    except OSError as e:
        if not (complete and os.path.isfile(source) and os.path.isfile(destination)):
            raise
        log.warning("[PLACEMENT] %s is in the library, but %s can't be removed: %s" % (destination, source, e))
        return True
    return False


def _apply(path, dst, *, purpose, mode, arc, softlink_type):
    """The legacy mechanics, preserved. Returns (effective_mode, source_survived, source_is_symlink)."""
    if mode == "copy" or (arc and mode in ("copy", "move")):
        try:
            _copy_whole(path, dst)
        except Exception as e:
            log.error("[%s] error : %s" % (mode, e))
            _fail("copy failed: %s" % e, purpose=purpose, mode=mode, source=path, destination=dst, cause=e)
        return "copy", True, False

    # Softlink recovery can copy back from dst only after a successful move.
    if mode == "move" or (mode == "softlink" and not arc):
        stays = False
        try:
            if mode == "move":
                stays = _move_or_copy(path, dst)
            else:
                shutil.move(path, dst, copy_function=_copy2_whole)
        except Exception as e:
            log.error("[MOVE] error : %s" % e)
            _fail("move failed: %s" % e, purpose=purpose, mode=mode, source=path, destination=dst, cause=e)
        if mode == "move":
            return ("copy", True, False) if stays else ("move", False, False)

    if mode == "hardlink":
        return _apply_hardlink(path, dst, purpose=purpose, mode=mode)

    if mode == "softlink":
        return _apply_softlink(path, dst, purpose=purpose, mode=mode, arc=arc, softlink_type=softlink_type)

    _fail("unsupported file operation: %r" % (mode,), purpose=purpose, mode=mode, source=path, destination=dst)


def _apply_hardlink(path, dst, *, purpose, mode):
    try:
        os.link(path, dst)
    except OSError as e:
        if e.errno == errno.EXDEV:
            log.warning(
                "[%s] Hardlinking failure. Could not create hardlink - dropping down to copy mode so that this "
                "operation can complete. Intervention is required if you wish to continue using hardlinks." % e
            )
            try:
                _copy_whole(path, dst)
            except Exception as copy_error:
                log.error("[COPY] error : %s" % copy_error)
                _fail(
                    "hardlink fell back to copy and the copy failed: %s" % copy_error,
                    purpose=purpose,
                    mode=mode,
                    source=path,
                    destination=dst,
                    cause=copy_error,
                )
            log.debug("Successfully copied file to : " + dst)
            return "copy", True, False

        log.warning(
            "[%s] Hardlinking failure. Could not create hardlink - Intervention is required if you wish to "
            "continue using hardlinks." % e
        )
        _fail("hardlink failed: %s" % e, purpose=purpose, mode=mode, source=path, destination=dst, cause=e)

    hardlinks = os.lstat(dst).st_nlink
    if hardlinks > 1:
        log.info("Created hard link [" + str(hardlinks) + "] successfully!! (" + dst + ")")
    else:
        log.warning("Hardlink cannot be verified. You should probably verify that it is created properly.")
    return "hardlink", True, False


def _apply_softlink(path, dst, *, purpose, mode, arc, softlink_type):
    try:
        if not arc:
            if os.path.lexists(path):
                os.remove(path)
            if softlink_type == "absolute":
                os.symlink(dst, path)
                log.debug("Successfully created softlink [" + dst + " --> " + path + "]")
            else:
                os.symlink(os.path.relpath(dst, os.path.dirname(path)), path)
                log.debug(
                    "Successfully created (relative) softlink [%s --> %s]"
                    % (os.path.relpath(dst, os.path.dirname(path)), path)
                )
        else:
            if softlink_type == "absolute":
                os.symlink(path, dst)
                log.debug("Successfully created softlink [" + path + " --> " + dst + "]")
            else:
                os.symlink(os.path.relpath(path, os.path.dirname(dst)), dst)
                log.debug(
                    "Successfully created (relative) softlink [%s --> %s]"
                    % (os.path.relpath(path, os.path.dirname(dst)), dst)
                )
    except OSError as e:
        log.warning(
            "[%s] Unable to create symlink. Dropping down to copy mode so that this operation can continue." % e
        )
        try:
            if arc:
                _copy_whole(path, dst)
                log.debug("Successfully copied file [" + path + " --> " + dst + "]")
            else:
                _copy_whole(dst, path)
                log.debug("Successfully copied file [" + dst + " --> " + path + "]")
        except Exception as copy_error:
            log.error("[COPY] error : %s" % copy_error)
            _fail(
                "softlink fell back to copy and the copy failed: %s" % copy_error,
                purpose=purpose,
                mode=mode,
                source=path,
                destination=dst,
                cause=copy_error,
            )
        return "copy", True, False

    return "softlink", True, not arc


def _place_displacing(source, destination, purpose, on_existing, *, mode, arc, softlink_type):
    """Rename what is there aside, place, then delete it or put it back.

    Deliberately not a delete-first: copy and move truncate the destination as
    they write, so an up-front delete would leave the library with nothing while
    the database still reports the issue as Downloaded. A rename frees the
    destination for every mode and keeps the old file restorable.
    """
    displaced = destination + DISPLACED_SUFFIX
    if os.path.lexists(destination):
        try:
            if os.path.samefile(source, destination):
                return _already_placed(destination, purpose, on_existing, mode)
        except OSError:
            pass

        if os.path.lexists(displaced):
            log.warning("Replacing an orphaned displaced file: %s" % displaced)
        try:
            os.replace(destination, displaced)
        except OSError as e:
            _fail(
                "could not displace the existing file: %s" % e,
                purpose=purpose,
                mode=mode,
                source=source,
                destination=destination,
                cause=e,
            )
    elif not os.path.lexists(displaced):  # Else a process that was killed left the old file there.
        displaced = None

    try:
        effective, survived, is_symlink = _apply(
            source, destination, purpose=purpose, mode=mode, arc=arc, softlink_type=softlink_type
        )
    except PlacementError:
        if displaced is not None:
            try:
                os.replace(displaced, destination)
                log.info("Restored the previous %s after a failed placement" % destination)
            except OSError as restore_error:
                log.error("Failed to restore the previous %s: %s" % (destination, restore_error))
        raise

    if displaced is not None:
        try:
            os.remove(displaced)
        except OSError as e:
            log.warning("Failed to clean up %s: %s" % (displaced, e))

    return PlacementResult(
        outcome=Outcome.PLACED,
        effective_mode=effective,
        destination=destination,
        purpose=purpose,
        on_existing=on_existing,
        source_survived=survived,
        source_is_symlink=is_symlink,
    )


def _place_refusing(source, destination, purpose, on_existing, *, mode):
    """Never replace an existing destination, and prove it atomically.

    The guarantee is atomicity, not refusal. `os.link` and `os.symlink` fail with
    EEXIST as part of creating the destination, so there is no window between
    checking and writing. A caller-side `os.path.exists` check is not an
    acceptable substitute and must not replace this.
    """
    if mode == "move":
        effective = _publish_move(source, destination, purpose=purpose, mode=mode)
        return PlacementResult(
            outcome=Outcome.PLACED,
            effective_mode=effective,
            destination=destination,
            purpose=purpose,
            on_existing=on_existing,
            source_survived=False,
            source_is_symlink=False,
        )

    if mode == "copy":
        _publish_copy(source, destination, purpose=purpose, mode=mode)
        effective = "copy"

    elif mode == "hardlink":
        try:
            os.link(source, destination)
            effective = "hardlink"
        except OSError as e:
            if e.errno != errno.EXDEV:
                _fail(
                    "hardlink failed: %s" % e,
                    purpose=purpose,
                    mode=mode,
                    source=source,
                    destination=destination,
                    cause=e,
                )
            log.warning("[%s] Cannot hardlink across filesystems - dropping down to copy mode." % e)
            _publish_copy(source, destination, purpose=purpose, mode=mode)
            effective = "copy"

    elif mode == "softlink":
        try:
            os.symlink(source, destination)
            effective = "softlink"
        except OSError as e:
            _fail(
                "softlink failed: %s" % e,
                purpose=purpose,
                mode=mode,
                source=source,
                destination=destination,
                cause=e,
            )

    else:
        _fail(
            "unsupported file operation: %r" % (mode,),
            purpose=purpose,
            mode=mode,
            source=source,
            destination=destination,
        )

    return PlacementResult(
        outcome=Outcome.PLACED,
        effective_mode=effective,
        destination=destination,
        purpose=purpose,
        on_existing=on_existing,
        source_survived=True,
        source_is_symlink=False,
    )


def place_under_free_name(source, folder, names, *, same_book, config=None):
    """Place a series file under the first of `names` that is free, once it is complete.

    Nothing in the library is replaced. If `same_book(source, path)` accepts a
    file that is there already, it stays and only the download is finished.
    Returns the path and whether a file was placed. Once the library has the
    file, a download that can't be removed or linked just stays. Raises if that
    file has gone again before the download is removed.
    """
    if config is None:
        from comicarr.app.core import runtime

        config = runtime.current().config

    purpose = Purpose.SERIES
    mode = _resolve_mode(config, purpose, False)
    paths = [os.path.join(folder, name) for name in names]
    if mode not in ("move", "copy", "hardlink", "softlink"):
        _fail(
            "unsupported file operation: %r" % (mode,), purpose=purpose, mode=mode, source=source, destination=paths[0]
        )
    for path in paths:
        if is_same_file(source, path):
            # Two names of one file: an earlier attempt was stopped before it finished the download.
            if _is_hard_link(source, path) and not _is_in_folder(source, folder):
                _finish_download(source, path, mode, os.stat(source))
            return path, False
    for path in paths:
        if os.path.isfile(path):
            compared = os.stat(path)
            if _is_same_book(source, path, same_book):
                # A softlink would change what this download contains if only the pages are the same.
                if mode == "move" and not _is_in_folder(source, folder):
                    _finish_download(source, path, mode, compared, same_name=True)
                return path, False

    _remove_unfinished_copies(folder)
    # Under this name the file is complete before it gets a real one.
    fresh = os.path.join(folder, UNFINISHED_PREFIX + uuid.uuid4().hex)
    try:
        _link_or_copy(source, fresh, mode)
        complete = os.stat(fresh)
        placed = next((path for path in paths if _publish_if_free(fresh, path)), None)
        if placed is None:
            _fail("every name is taken", purpose=purpose, mode=mode, source=source, destination=paths[0])
    finally:
        try:
            if os.path.lexists(fresh):
                os.remove(fresh)
        except OSError as e:
            log.warning("[PLACEMENT] Failed to clean up %s: %s" % (fresh, e))

    _finish_download(source, placed, mode, complete)
    return placed, True


def _is_hard_link(source, path):
    return os.path.samestat(os.lstat(source), os.lstat(path))


def _is_in_folder(source, folder):
    """Whether `source` is a file of the library folder itself, also if that is reached through another mount."""
    if is_same_file(os.path.dirname(source), folder):
        return True
    probe = UNFINISHED_PREFIX + uuid.uuid4().hex
    try:
        with open(os.path.join(folder, probe), "x"):
            return os.path.lexists(os.path.join(os.path.dirname(source), probe))
    except OSError as e:
        log.warning("[PLACEMENT] Unable to write to %s, so the download stays: %s [%s]" % (folder, source, e))
        return True
    finally:
        with contextlib.suppress(OSError):
            os.remove(os.path.join(folder, probe))


def _finish_download(source, placed, mode, expected, *, same_name=False):
    """What `mode` does with the download once the library has the file, which had the status `expected`.

    With `same_name`, that status was read under the name `placed`, so any difference is a change.
    """
    if mode not in ("move", "softlink"):
        return
    try:
        found = os.stat(placed)
    except FileNotFoundError as e:
        _fail(
            "the library file has gone", purpose=Purpose.SERIES, mode=mode, source=source, destination=placed, cause=e
        )
    except OSError as e:
        log.warning("[PLACEMENT] Unable to check %s, so the download stays: %s [%s]" % (placed, source, e))
        return
    # Not the inode, which can change with the name on network disks. Some disks keep times to 2 seconds only.
    changed = found.st_size != expected.st_size or abs(found.st_mtime - expected.st_mtime) > 2
    if same_name:
        # The change time also shows a write that sets the old modification time again.
        changed = changed or (found.st_mtime_ns, found.st_ctime_ns) != (expected.st_mtime_ns, expected.st_ctime_ns)
    if changed:
        log.warning("[PLACEMENT] %s was changed by another program, so the download stays: %s" % (placed, source))
        return
    link = os.path.join(os.path.dirname(source), UNFINISHED_PREFIX + uuid.uuid4().hex)
    try:
        if mode == "move":
            os.remove(source)
        else:
            os.symlink(placed, link)
            os.replace(link, source)
    except FileNotFoundError:
        pass  # Gone already.
    except OSError as e:
        log.warning("[PLACEMENT] %s is in the library, but the download stays a file: %s [%s]" % (placed, source, e))
        with contextlib.suppress(OSError):
            os.remove(link)


def _is_same_book(source, path, same_book):
    try:
        return same_book(source, path)
    except OSError as e:
        log.warning("[PLACEMENT] Unable to compare %s with %s, so it is left alone: %s" % (source, path, e))
        return False


def _link_or_copy(source, fresh, mode):
    if mode != "copy":
        try:
            os.link(source, fresh)
            return
        except OSError as e:
            # As in `_apply_hardlink`, only another disk turns a hardlink into a copy.
            if mode == "hardlink" and e.errno != errno.EXDEV:
                raise
    _copy2(source, fresh)


def _publish_if_free(fresh, path):
    """Give a complete file its name. False if the name is taken or too long."""
    try:
        publish_new(fresh, path)
    except OSError as e:
        if is_same_file(fresh, path):
            return True
        if e.errno in (errno.EEXIST, errno.ENAMETOOLONG):
            return False
        raise
    return True


def publish_new(source, destination):
    """Give a complete file the name `destination`, never in place of another file.

    Returns whether it still has its old name as well. That is so after a hard
    link. exFAT and some shares have none, so the file is renamed there.
    """
    try:
        os.link(source, destination)
        return True
    except OSError as e:
        # No disk links a folder, so that is refused as before.
        if e.errno in (errno.EEXIST, errno.ENOENT, errno.EXDEV, errno.ENAMETOOLONG) or os.path.isdir(source):
            raise
    if not _renamed_if_free(source, destination):
        # Two steps, so only the lock keeps another job of ours out. An empty file could hold the
        # name against other programs, but a stop in between would leave it as a comic without pages.
        with _RENAME_LOCK:
            try:
                os.lstat(destination)
            except FileNotFoundError:
                os.rename(source, destination)
            else:
                raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), destination)
    return False


def _renamed_if_free(source, destination):
    """Rename in one step that fails when the name is taken. False where the system or the disk can't do that."""
    if sys.platform != "linux":
        return False
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except (OSError, AttributeError):
        return False
    if not rename(_AT_FDCWD, os.fsencode(source), _AT_FDCWD, os.fsencode(destination), _RENAME_NOREPLACE):
        return True
    if ctypes.get_errno() == errno.EEXIST:
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), destination)
    return False


def _remove_unfinished_copies(folder):
    """Remove what a process that was killed while copying left. A day old, so nothing is writing it."""
    try:
        names = os.listdir(folder)
    except OSError as e:
        log.warning("[PLACEMENT] Unable to look for unfinished copies in %s: %s" % (folder, e))
        return
    for name in names:
        path = os.path.join(folder, name)
        try:
            if _UNFINISHED_NAME.fullmatch(name) and os.lstat(path).st_ctime < time.time() - 86400:
                os.remove(path)
        except OSError as e:
            log.warning("[PLACEMENT] Unable to remove the unfinished copy %s: %s" % (path, e))


def _publish_copy(source, destination, *, purpose, mode):
    """Copy to a private file on the target filesystem, then publish atomically."""
    temporary_path = os.path.join(os.path.dirname(destination), UNFINISHED_PREFIX + uuid.uuid4().hex)
    try:
        _copy2(source, temporary_path)
        publish_new(temporary_path, destination)
    except OSError as e:
        _fail(
            "could not publish %s: %s" % (destination, e),
            purpose=purpose,
            mode=mode,
            source=source,
            destination=destination,
            cause=e,
        )
    finally:
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass


def _publish_move(source, destination, *, purpose, mode):
    """Move without ever replacing an existing destination.

    Hard-link publication gives same-filesystem moves an atomic no-clobber
    boundary. Cross-filesystem moves first copy to a private file on the target
    filesystem, then publish that complete file through the same boundary.
    `publish_new` says what happens on a disk without hard links.
    """
    temporary_path = None
    published = None
    try:
        try:
            if not publish_new(source, destination):
                return "move"
        except OSError as e:
            if e.errno != errno.EXDEV:
                _fail(
                    "could not publish %s: %s" % (destination, e),
                    purpose=purpose,
                    mode=mode,
                    source=source,
                    destination=destination,
                    cause=e,
                )

            temporary_path = os.path.join(os.path.dirname(destination), UNFINISHED_PREFIX + uuid.uuid4().hex)
            _copy2(source, temporary_path)
            publish_new(temporary_path, destination)

        try:
            published = os.lstat(destination)
            os.unlink(source)
        except OSError as e:
            if published:
                _remove_transfer_destination(destination, published)
            _fail(
                "published %s but could not consume the source: %s" % (destination, e),
                purpose=purpose,
                mode=mode,
                source=source,
                destination=destination,
                cause=e,
            )
    finally:
        if temporary_path:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass

    return "move"


def restore_moved_file(destination: str, source: str) -> None:
    """Undo a `move` placement by publishing the file back to where it came from.

    The inverse of a `move`, and only of a `move`. The source-preserving modes
    are undone by unlinking the destination, because their source never left --
    under `hardlink` the two paths are one inode, so moving "back" would at best
    do nothing and at worst destroy the only remaining name. Callers decide
    which undo applies by reading `PlacementResult.source_survived`, never by
    re-reading config.

    Uses the same atomic no-clobber publish as the forward move, so a file that
    reappeared at the source path in the meantime is never overwritten.
    """
    _publish_move(destination, source, purpose=Purpose.IMPORT, mode="move")


def _remove_transfer_destination(destination_path: str, published: os.stat_result) -> None:
    """Remove a destination only while it still names this transfer's file.

    Reachable only from the move publish, where a successful publish is followed
    by a failed source unlink. The source-preserving modes never unlink the
    source, so they never undo a publish this way.
    """
    try:
        if os.path.samestat(os.lstat(destination_path), published):
            os.unlink(destination_path)
    except FileNotFoundError:
        pass
