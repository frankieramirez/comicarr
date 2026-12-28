#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Which RAR files the download check calls readable."""

import struct
import zlib

import pytest

from comicarr.app.downloads.service import check_file_condition
from tests.fakes.rar import rar_archive

RAR4 = b"Rar!\x1a\x07\x00"
RAR5 = b"Rar!\x1a\x07\x01\x00"


def _vint(value):
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    return bytes([*out, value])


def _block5(kind, flags, body, data=b""):
    size = _vint(len(data)) if data else b""
    header = _vint(kind) + _vint(flags | (2 if data else 0)) + size + body
    header = _vint(len(header)) + header
    return struct.pack("<I", zlib.crc32(header)) + header + data


def _rar5(*names, end=True):
    archive = RAR5 + _block5(1, 0, _vint(0))
    for name in names:
        data = b"page" * 100
        body = _vint(4) + _vint(len(data)) + _vint(0o100644) + struct.pack("<I", zlib.crc32(data))
        body += _vint(0) + _vint(1) + _vint(len(name)) + name.encode()
        archive += _block5(2, 0, body, data)
    return archive + (_block5(5, 0, _vint(0)) if end else b"")


def _check(tmp_path, content):
    path = tmp_path / "Saga 001.cbr"
    path.write_bytes(content)
    return check_file_condition(str(path))["status"]


@pytest.mark.parametrize("content", [rar_archive({"a.jpg": b"a"}), _rar5("a.jpg", "b.jpg")], ids=["rar4", "rar5"])
def test_a_whole_rar_passes(tmp_path, content):
    assert _check(tmp_path, content) is True


@pytest.mark.parametrize("signature", [RAR4, RAR5], ids=["rar4", "rar5"])
@pytest.mark.parametrize("rest", [b"", bytes(3000), b"\x9c\x41\x07\xf3" * 750], ids=["nothing", "zeros", "noise"])
def test_a_signature_with_nothing_readable_behind_it_fails(tmp_path, signature, rest):
    assert _check(tmp_path, signature + rest) is False


def test_a_rar5_cut_off_after_a_page_fails(tmp_path):
    assert _check(tmp_path, _rar5("a.jpg", end=False)) is False


def test_a_rar4_without_an_end_marker_still_passes(tmp_path):
    """Older RAR versions may leave it out of a whole archive."""
    assert _check(tmp_path, rar_archive({"a.jpg": b"a"})[:-7]) is True
