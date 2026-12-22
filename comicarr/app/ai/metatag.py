#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The two calls post-processing makes into the AI package, around tagging a file.

Both do nothing while AI is off, so an install without it never opens the
archive for them, and neither ever raises: a file is imported whether or not
the AI step worked.
"""

from comicarr.app.ai.enrichment import _read_comicinfo, enrich_metadata
from comicarr.app.ai.reconciliation import reconcile_metadata
from comicarr.app.ai.runtime import get_ai_runtime
from comicarr.app.core import logger


def _ai_is_on():
    ctx = get_ai_runtime()
    return ctx is not None and ctx.ai_client is not None


def before_tagging(path):
    """The file's own ComicInfo values, to hand to ``after_tagging``; None when there are none or AI is off."""
    try:
        return _read_comicinfo(path) if _ai_is_on() else None
    except Exception as e:
        logger.fdebug("[POST-PROCESS] Could not read pre-cmtag ComicInfo.xml: %s" % e)
        return None


def after_tagging(path, issue_id, before):
    """Fill blank fields, then settle fields where the file and ComicVine disagree."""
    try:
        if not _ai_is_on():
            return
        enriched = enrich_metadata(cbz_path=path, issue_id=issue_id)
        if enriched > 0:
            logger.fdebug("[POST-PROCESS] AI enriched %d metadata fields" % enriched)
    except Exception as e:
        logger.error("[POST-PROCESS] AI enrichment error: %s" % e)

    try:
        if before is None:
            return
        reconciled = reconcile_metadata(
            cbz_path=path, issue_id=issue_id, pre_cmtag_info=before, post_cmtag_info=_read_comicinfo(path)
        )
        if reconciled > 0:
            logger.fdebug("[POST-PROCESS] AI reconciled %d metadata fields" % reconciled)
    except Exception as e:
        logger.error("[POST-PROCESS] AI reconciliation error: %s" % e)
