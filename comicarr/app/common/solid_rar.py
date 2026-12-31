#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Read a solid rar in one pass, and a rar that the usual tool cannot read with ``unar``.

A page of a solid rar can only be unpacked after every page before it, and
``rarfile`` starts again from the first page for each one it reads. It also
knows one tool only, and the free ``unrar`` of the Docker image cannot read
many good rars of the older formats.
"""

import contextlib
import itertools
import subprocess
import zlib

import rarfile

from comicarr.app.core import logger

# A member is held in memory while its checksum is compared.
_LARGEST_MEMBER = 256 * 1024 * 1024


def unpack_once(archive, path, members):
    """Yield the data of each of ``members`` from one run of the unpacking tool.

    ``members`` is every file of the open ``archive``, in archive order. Only
    data that has the size and checksum the archive records is yielded. Where
    the tool goes wrong, one run of ``unar`` goes on from there: the free
    ``unrar`` of the Docker image cannot read many good solid rars of the
    older format. It stops early, or yields nothing, when that fails too: the
    archive is not solid, needs a password or is damaged. The caller reads the
    rest through ``archive``.
    """
    if not archive.is_solid() or archive.needs_password():
        return
    try:
        command = rarfile.tool_setup().open_cmdline(None, path)
    except rarfile.Error:
        return
    commands = [command]
    if command[0] != rarfile.UNAR_TOOL:
        # Not the first choice: it fails on many good rars of the newer format.
        commands.append(_unar(path))
    done = 0
    for command in commands:
        with contextlib.closing(_run(command, members)) as unpacked:
            for number, data in enumerate(unpacked):
                if number == done:
                    yield data
                    done += 1
        if done == len(members):
            return


def unpack_after_failure(archive, path, members):
    """Yield as ``unpack_once`` does, once ``rarfile`` failed on ``archive``. A solid rar has nothing left to try."""
    if archive.is_solid() or archive.needs_password():
        return
    try:
        if rarfile.tool_setup().open_cmdline(None, path)[0] == rarfile.UNAR_TOOL:
            return
    except rarfile.Error:
        return
    with contextlib.closing(_run(_unar(path), members)) as unpacked:
        yield from unpacked


def read_all(archive, path, members):
    """Yield the data of each of ``members``, every file of the open rar in archive order. Raises where none is had."""
    done = 0
    with contextlib.closing(unpack_once(archive, path, members)) as unpacked:
        for data in unpacked:
            yield data
            done += 1
    for number in range(done, len(members)):
        try:
            data = archive.read(members[number])
        except rarfile.Error:
            with contextlib.closing(unpack_after_failure(archive, path, members)) as unpacked:
                rest = itertools.islice(unpacked, number, None)
                data = next(rest, None)
                if data is None:
                    raise
                yield data
                left = len(members) - number - 1
                for data in rest:
                    yield data
                    left -= 1
            if left:
                raise
            return
        yield data


def find_damage(archive, path, members):
    """Read every file of the open rar. Returns the name of a damaged one, or raises, or None when all are good."""
    if sum(1 for _ in unpack_once(archive, path, members)) == len(members):
        return None

    def read_with_unar():
        return sum(1 for _ in unpack_after_failure(archive, path, members)) == len(members)

    try:
        damaged = archive.testrar()
    except rarfile.Error:
        if read_with_unar():
            return None
        raise
    return None if damaged is None or read_with_unar() else damaged


def read_member(archive, path, member):
    """Return the data of one file of the open ``archive``, a zip or a rar."""
    try:
        return archive.read(member)
    except rarfile.Error:
        members = [other for other in archive.infolist() if other.is_file()]
        unpack = unpack_once if archive.is_solid() else unpack_after_failure
        with contextlib.closing(unpack(archive, path, members)) as unpacked:
            for other, data in zip(members, unpacked, strict=False):
                if other.filename == member.filename:
                    return data
        raise


def _unar(path):
    return [rarfile.UNAR_TOOL, "-q", "-nr", "-o", "-", path]


def _run(command, members):
    try:
        tool = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as e:
        logger.fdebug("[RAR] Cannot run %s: %s" % (command[0], e))
        return
    with tool:
        try:
            for member in members:
                if member.file_size > _LARGEST_MEMBER:
                    return
                data = tool.stdout.read(member.file_size)
                if len(data) != member.file_size or zlib.crc32(data) != member.CRC:
                    return
                yield data
        finally:
            tool.kill()
