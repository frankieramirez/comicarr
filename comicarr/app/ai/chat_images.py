#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Validation, normalization, and safe storage for Library Chat images."""

import asyncio
import base64
import io
import os
import re
import shutil
import uuid
import warnings
from pathlib import Path

from anyio import CapacityLimiter, to_thread
from PIL import Image, ImageOps, UnidentifiedImageError

from comicarr.app.core import logger, runtime

MAX_IMAGES = 4
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
MAX_LONG_EDGE = 2048
MAX_FILENAME_LENGTH = 120
ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}

# A decoded photo can take 160 MB, and catch_warnings is not safe in two threads.
_one_at_a_time = CapacityLimiter(1)

_UNSAFE_FILENAME_CHARS = re.compile(r'[\x00-\x1f\x7f"]')


class InvalidChatImage(ValueError):
    pass


def safe_filename(filename):
    """Reduce an uploaded filename to a bare, printable, length-capped name."""
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = _UNSAFE_FILENAME_CHARS.sub("_", name).strip()
    return name[:MAX_FILENAME_LENGTH] or "image"


def attachment_root():
    return Path(runtime.current().data_dir).resolve() / "chat_attachments"


def resolve_relative_path(relative_path):
    """Resolve a stored attachment path, refusing anything outside the attachment root.

    The path is normalized with ``realpath`` and checked by prefix, so ``..``
    segments and symlinks cannot escape the root.
    """
    expected_root = os.path.realpath(attachment_root())
    candidate = os.path.realpath(os.path.join(os.path.realpath(runtime.current().data_dir), relative_path))
    if candidate != expected_root and not candidate.startswith(expected_root + os.sep):
        raise InvalidChatImage("Invalid attachment path")
    return Path(candidate)


def _save_normalized(raw, path):
    """Check, shrink and store one upload; return its width, height and size in bytes."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as probe:
                if probe.format not in ALLOWED_FORMATS:
                    raise InvalidChatImage("Only JPEG, PNG, and WebP images are supported")
                if probe.width * probe.height > MAX_IMAGE_PIXELS:
                    raise InvalidChatImage("Image dimensions are too large")
                if getattr(probe, "n_frames", 1) != 1:
                    raise InvalidChatImage("Animated images are not supported")
                probe.verify()
            with Image.open(io.BytesIO(raw)) as source:
                source.seek(0)
                image = ImageOps.exif_transpose(source)
                image.load()
                image.thumbnail((MAX_LONG_EDGE, MAX_LONG_EDGE), Image.Resampling.LANCZOS)
                if image.mode not in ("RGB", "RGBA"):
                    image = image.convert("RGBA" if "transparency" in image.info else "RGB")
                normalized = image.copy()
    except InvalidChatImage:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise InvalidChatImage("Image dimensions are too large") from None
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError):
        raise InvalidChatImage("Image is corrupt or unsupported") from None
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized.save(path, format="WEBP", quality=88, method=4, exif=b"")
    return normalized.width, normalized.height, path.stat().st_size


async def save_uploads(thread_id, uploads):
    if len(uploads) > MAX_IMAGES:
        raise InvalidChatImage("A maximum of 4 images is allowed")

    saved = []
    written = []
    try:
        for upload in uploads:
            raw = await upload.read(MAX_IMAGE_BYTES + 1)
            if len(raw) > MAX_IMAGE_BYTES:
                raise InvalidChatImage("Each image must be 10 MB or smaller")
            if not raw:
                raise InvalidChatImage("Images must not be empty")

            attachment_id = uuid.uuid4().hex
            relative_path = Path("chat_attachments") / thread_id / (attachment_id + ".webp")
            path = resolve_relative_path(str(relative_path))
            written.append(str(relative_path))
            width, height, byte_size = await to_thread.run_sync(_save_normalized, raw, path, limiter=_one_at_a_time)
            saved.append(
                {
                    "id": attachment_id,
                    "filename": safe_filename(upload.filename),
                    "media_type": "image/webp",
                    "byte_size": byte_size,
                    "width": width,
                    "height": height,
                    "relative_path": str(relative_path),
                }
            )
    except (Exception, asyncio.CancelledError):
        delete_paths(written)
        raise
    return saved


def delete_paths(relative_paths):
    failed = []
    for relative_path in relative_paths:
        try:
            path = resolve_relative_path(relative_path)
            path.unlink(missing_ok=True)
            try:
                path.parent.rmdir()
            except OSError:
                pass
        except (OSError, InvalidChatImage) as e:
            failed.append(relative_path)
            logger.error("[AI-CHAT] Failed to delete attachment %s: %s" % (relative_path, e))
    return failed


def quarantine_thread(thread_id):
    """Atomically hide a thread directory so database deletion can be rolled back."""
    source = resolve_relative_path(str(Path("chat_attachments") / thread_id))
    if not source.exists():
        return None
    quarantine_root = attachment_root() / ".trash"
    quarantine_root.mkdir(parents=True, exist_ok=True)
    target = quarantine_root / uuid.uuid4().hex
    source.replace(target)
    return source, target


def restore_quarantine(quarantine):
    if quarantine is None:
        return
    source, target = quarantine
    if target.exists():
        source.parent.mkdir(parents=True, exist_ok=True)
        target.replace(source)


def delete_quarantine(quarantine):
    if quarantine is None:
        return True
    _, target = quarantine
    try:
        shutil.rmtree(target)
        return True
    except OSError as e:
        logger.error("[AI-CHAT] Failed to remove quarantined thread attachments %s: %s" % (target, e))
        return False


def as_data_url(relative_path):
    path = resolve_relative_path(relative_path)
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return "data:image/webp;base64," + encoded
