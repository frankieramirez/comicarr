#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A real RAR 4 archive of uncompressed members, which rarfile reads without an unrar tool."""

import struct
import zlib


def _block(kind, flags, body, data=b""):
    header = struct.pack("<BHH", kind, flags, 7 + len(body)) + body
    return struct.pack("<H", zlib.crc32(header) & 0xFFFF) + header + data


def rar_archive(members: dict[str, bytes]) -> bytes:
    archive = b"Rar!\x1a\x07\x00" + _block(0x73, 0, bytes(6))
    for name, data in members.items():
        sizes = struct.pack("<II", len(data), len(data))
        # Unix, checksum, 2025-01-01, unpacked by version 2.0, stored, name length, mode 0644.
        rest = struct.pack("<BIIBBHI", 3, zlib.crc32(data), 0x5A210000, 20, 0x30, len(name), 0x81A4)
        archive += _block(0x74, 0x8000, sizes + rest + name.encode("ascii"), data)
    return archive + _block(0x7B, 0x4000, b"")
