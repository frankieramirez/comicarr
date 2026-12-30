#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Whether a file in the import inbox is still on its way there.

Taking such a file files a comic that is cut short and deletes the original.
"""

import os
import struct
import time
import zipfile

import rarfile

# Like postprocess_match.wait_until_settled, which waits for the file instead of leaving it for later.
SETTLE_SECONDS = 10
# A copy can pause for longer than that, and the clock of a share can differ from ours. So a file
# that changed in this time must also have its end. An older one may simply be damaged.
UNFINISHED_SECONDS = 30 * 60


def is_arriving(path):
    try:
        info = os.stat(path)
    except OSError:
        return False
    if changed_just_now(info.st_mtime, info.st_ctime):
        return True
    return time.time() - info.st_ctime < UNFINISHED_SECONDS and not _has_its_end(path, info.st_size)


def changed_just_now(mtime, ctime):
    return abs(time.time() - max(mtime, ctime)) < SETTLE_SECONDS


def _has_its_end(path, size):
    """False for a comic that is cut off, has gaps, or cannot be opened now, as while another computer writes it.

    Reads the parts that say where the pages are, not the pages.
    """
    try:
        with open(path, "rb") as file:
            start = file.read(32)
            if start.startswith(b"Rar!"):
                blocks = []
                with rarfile.RarFile(path, info_callback=blocks.append):
                    return any(block.type == rarfile.RAR_BLOCK_ENDARC for block in blocks)
            if start.startswith(b"7z\xbc\xaf\x27\x1c"):
                offset, length = struct.unpack_from("<QQ", start, 12)
                file.seek(32 + offset)
                # The list of pages comes last. It begins with one of these.
                return file.read(1) in (b"\x01", b"\x17") and 32 + offset + length <= size
            if start.startswith(b"%PDF"):
                file.seek(max(0, size - 1024))
                return b"%%EOF" in file.read()
            with zipfile.ZipFile(file) as archive:
                for page in archive.infolist():
                    file.seek(page.header_offset)
                    if file.read(4) != b"PK\x03\x04":
                        return False
            return True
    except Exception:
        return False
