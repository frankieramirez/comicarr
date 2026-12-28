#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Read a solid rar in one pass.

A page of a solid rar can only be unpacked after every page before it, and
``rarfile`` starts again from the first page for each one it reads.
"""

import subprocess
import zlib

import rarfile

# A member is held in memory while its checksum is compared.
_LARGEST_MEMBER = 256 * 1024 * 1024


def unpack_once(archive, path, members):
    """Yield the data of each of ``members`` from one run of the unpacking tool.

    ``members`` is every file of the open ``archive``, in archive order. Only
    data that has the size and checksum the archive records is yielded. It
    stops early, or yields nothing, when it cannot say that: the archive is
    not solid, needs a password or is damaged, or the tool wrote something
    else. The caller reads the rest through ``archive``.
    """
    if not archive.is_solid() or archive.needs_password():
        return
    try:
        command = rarfile.tool_setup().open_cmdline(None, path)
        tool = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except (rarfile.Error, OSError):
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
