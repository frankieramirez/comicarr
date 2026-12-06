#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Post-processing scripts that ran inside the download client (#1615).

ComicRN and nzbToMylar asked the server to post-process a finished download
through the Mylar3 ``forceProcess`` command. Comicarr does not have that
command, so neither script can do anything. Completed Download Handling used
to step aside when it saw one of them on a download; it now carries on, and
the sighting is kept so Activity > Health can tell the operator to remove the
script from the client.
"""

from comicarr.app.core import logger, runtime

RETIRED_SCRIPTS = {"comicrn": "ComicRN", "nzbtomylar": "nzbToMylar"}


def retired_script_in(*texts):
    """Return the retired script named in any of ``texts``, or None."""
    for text in texts:
        lowered = str(text or "").lower()
        for needle, name in RETIRED_SCRIPTS.items():
            if needle in lowered:
                return name
    return None


def note_seen(script, client):
    """Remember that ``client`` still runs ``script``, and warn once per start."""
    ctx = runtime.current()
    seen = (script, client)
    if seen in ctx.retired_scripts_seen:
        return
    ctx.retired_scripts_seen.add(seen)
    logger.warn(
        "%s is still set as a script in %s. Comicarr no longer accepts its request, so the script does nothing. "
        "Completed Download Handling processed this download instead. Remove %s from your %s category."
        % (script, client, script, client)
    )


def seen():
    """True when a download client ran a retired script since Comicarr started."""
    return bool(runtime.current().retired_scripts_seen)
