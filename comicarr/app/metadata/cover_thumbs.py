#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Small copies of the cached series covers and story arc pictures, for lists and grids.

A cached cover is a full-size image of 100 kB or more, and a list draws it a
few dozen pixels wide. Each copy is made on first request and kept beside the
covers. It carries its cover's modification time, so a replaced cover, older
or newer, makes the copy stale. Every failure falls back to the full cover.
"""

import os
from contextlib import suppress
from enum import IntEnum
from io import BytesIO
from uuid import uuid4

from anyio import CapacityLimiter, move_on_after, to_thread
from fastapi import Response
from fastapi.responses import FileResponse
from PIL import ExifTags, Image

from comicarr.app.core import logger

THUMBS_FOLDER = "cover_thumbs"
MAX_SOURCE_PIXELS = 16_000_000

# Decoding is CPU work, and one page can ask for dozens of covers at once. The
# waiters hold no worker thread, so other requests keep running.
_generators = CapacityLimiter(2)

# A server too busy to start a copy in this time sends the full cover instead.
_MAX_QUEUE_SECONDS = 1


class CoverWidth(IntEnum):
    """The slot widths a cover can be asked for, in device pixels."""

    ROW = 120
    CARD = 240
    LARGE = 360


def _thumb_path(cover_path, width):
    folder, filename = os.path.split(cover_path)
    return os.path.join(folder, THUMBS_FOLDER, "%s.%d.jpg" % (os.path.splitext(filename)[0], width))


def _fresh_thumb(cover_path, width):
    """Return the stored copy when it was made from the cover as it is now."""
    thumb = _thumb_path(cover_path, width)
    with suppress(OSError):
        stored = os.stat(thumb)
        # A power cut can leave a new file empty.
        if stored.st_size and stored.st_mtime_ns == os.stat(cover_path).st_mtime_ns:
            return thumb
    return None


def _render(cover_path, width):
    """Return JPEG bytes that fill a 2:3 slot of ``width``, or None when the cover should be served as it is."""
    with Image.open(cover_path) as img:
        scale = max(width / img.width, width * 1.5 / img.height)
        rotated = img.getexif().get(ExifTags.Base.Orientation, 1) != 1
        if scale >= 1 or rotated or img.has_transparency_data or img.width * img.height > MAX_SOURCE_PIXELS:
            return None
        size = (round(img.width * scale), round(img.height * scale))
        # The JPEG decoder then skips detail that the copy cannot show, for half the CPU.
        img.draft("RGB", size)
        small = img.convert("RGB").resize(size, Image.Resampling.LANCZOS)
    out = BytesIO()
    small.save(out, "JPEG", quality=80)
    return out.getvalue()


def make_thumb(cover_path, width):
    """Return the path to serve for ``width``: a stored or new copy, or the cover itself."""
    thumb = _fresh_thumb(cover_path, width)
    if thumb:
        return thumb
    temp = None
    try:
        before = os.stat(cover_path)
        thumb = _thumb_path(cover_path, width)
        folder = os.path.dirname(thumb)
        os.makedirs(folder, exist_ok=True)
        # Without this, a read-only cache would pay for the copy on every request.
        if not os.access(folder, os.W_OK):
            return cover_path
        data = _render(cover_path, width)
        if data is None:
            return cover_path
        temp = "%s.%s.tmp" % (thumb, uuid4().hex)
        with open(temp, "wb") as f:
            f.write(data)
        os.utime(temp, ns=(before.st_mtime_ns, before.st_mtime_ns))
        os.replace(temp, thumb)
        return thumb
    except Exception as e:
        logger.fdebug("[METADATA-artwork] Serving the full cover, no small copy of %s: %s" % (cover_path, e))
        if temp:
            with suppress(OSError):
                os.remove(temp)
        return cover_path


async def sized_cover(cover_path, width):
    """Return the file to serve for a cover at ``width``, making the small copy if needed."""
    thumb = await to_thread.run_sync(_fresh_thumb, cover_path, width)
    if thumb:
        return thumb
    with move_on_after(_MAX_QUEUE_SECONDS):
        return await to_thread.run_sync(make_thumb, cover_path, width, limiter=_generators)
    return cover_path


async def cover_response(request, cover_path, width=None):
    """Send a cover, small when a width is given, or 304 when the browser has this one."""
    if width is not None:
        cover_path = await sized_cover(cover_path, width)
    response = FileResponse(
        cover_path,
        media_type="image/jpeg",
        stat_result=await to_thread.run_sync(os.stat, cover_path),
    )
    etag = response.headers["etag"]
    if etag in [tag.strip().removeprefix("W/") for tag in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers={"ETag": etag})
    return response


def remove_thumbs(cache_dir, comic_id):
    """Delete a series' small covers. The full cover is left alone."""
    if not cache_dir:
        return
    for width in CoverWidth:
        try:
            os.remove(_thumb_path(os.path.join(cache_dir, "%s.jpg" % comic_id), width))
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warn("[METADATA-artwork] Could not delete a small cover of %s: %s" % (comic_id, e))
