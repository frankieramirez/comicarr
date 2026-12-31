#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""What the library's file of an issue means for a new file of the same issue."""

import os
import re

from comicarr.app.common import placement
from comicarr.app.core import runtime
from comicarr.app.search import _release_title
from comicarr.app.series.location import retained_locations

_COVERS_ONLY = re.compile(r"(?<![^\W_])covers?[\W_]*only(?![^\W_])", re.IGNORECASE)
_FACSIMILE = re.compile(r"(?<![^\W_])facsimile(?![^\W_])", re.IGNORECASE)


def is_gone(series, issue):
    """True when the file on record for ``issue`` is nowhere in the folders of its series.

    A disk that answers with an error may still have it.
    """
    location, folder = issue["Location"], series["ComicLocation"]
    if not location or not folder:
        return False
    folders = [folder, *retained_locations(series)]
    if str(runtime.current().config.MULTIPLE_DEST_DIRS or "None") != "None":
        from comicarr.app.library.filers import FileHandlers

        folders.append(FileHandlers(ComicID=series["ComicID"]).secondary_folders(folder))
    for candidate in folders:
        try:
            os.stat(os.path.join(candidate, location))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            pass
        return False
    return True


def leaves_its_folder(path):
    """True when importing ``path`` takes it away, so that a folder scan sees each file only once.

    A file that stays is seen at every scan. Once its comic was deleted from the
    library, it would come back each time.
    """
    return placement.downloads_are_moved(runtime.current().config) and os.access(
        os.path.dirname(path), os.W_OK | os.X_OK
    )


def other_edition(path, series, issue):
    """What the name of ``path`` says that makes it another edition than the library's file, or None.

    What the library's own name says too, or the name of the series or the
    issue, tells no difference.
    """
    name = os.path.splitext(os.path.basename(path))[0]
    held = os.path.splitext(os.path.basename(issue["Location"] or ""))[0]
    known = " ".join(str(text) for text in (held, series["ComicName"], issue["IssueName"]) if text)
    for words in (_COVERS_ONLY, _FACSIMILE):
        if (found := words.search(name)) and not words.search(known):
            return found.group().lower()
    # As in the search, the only setting that says what somebody reads.
    wanted = (runtime.current().config.MANGADEX_LANGUAGES or "en").split(",")
    language = _release_title.other_language(name, series["ComicName"], wanted)
    if language and language != _release_title.other_language(held, series["ComicName"], wanted):
        return "language %s" % language
    years = _release_title.years_stated(name)
    if years and str(series["ComicYear"]).isdigit() and years[1] < int(series["ComicYear"]) - 1:
        # A book can be out a little early.
        return "year %s" % years[1]
    return None
