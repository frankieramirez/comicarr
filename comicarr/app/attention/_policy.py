#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Private reason classification and admission policy for Needs attention."""

from sqlalchemy import and_, not_, or_

from comicarr.app.downloads.journal import FAILED, MANUAL_REVIEW

ACTION_RETRY = "retry"
ACTION_SEARCH_AGAIN = "search_again"
ACTION_IMPORT = "import"
ACTION_STOP_WANTING = "stop_wanting"

TROUBLE_STAGES = (FAILED, MANUAL_REVIEW)
STAGE_ACTIONS = {
    FAILED: (ACTION_RETRY, ACTION_STOP_WANTING),
    MANUAL_REVIEW: (ACTION_IMPORT, ACTION_SEARCH_AGAIN, ACTION_STOP_WANTING),
}
ATTENTION_ACTIONS = frozenset(action for actions in STAGE_ACTIONS.values() for action in actions)

REASON_PHRASES = {
    "downloaded_invalid_artifact_command": "downloaded file failed post-process checks",
    "invalid_recovered_postprocess_command": "recovered download has a bad post-process command",
    "invalid_postprocess_command": "post-process command is invalid",
    "postprocess_error": "post-processing failed",
    "recovered_postprocess_error": "recovered download failed post-processing",
    "ddl_artifact_state_persistence_error": "could not save download state (direct download)",
    "torrent_artifact_state_persistence_error": "could not save download state (torrent)",
    "nzb_artifact_state_persistence_error": "could not save download state (NZB)",
    "sab_completed_file_not_found": "completed download file was not found (path or storage mapping)",
    "sab_job_missing_from_client": "SABnzbd no longer has this job (removed from queue or history)",
    "reserved_without_persisted_acceptance": "download reserved but never fully accepted",
    "done_signal_without_library_placement": "download finished but was never imported into the library",
    "route_acceptance_missing_identity": "the downloader accepted it without identifying it",
    "submission_outcome_unknown": "submission result unknown — check the downloader",
    "route_not_restart_safe": "sent to a watch folder, where Comicarr can't follow it",
    "download_failed_no_auto_handling": "the download failed",
    "download_failed_several_releases": "three releases of this issue failed to download",
    "download_failed_no_other_release": "the download failed and no other release has turned up yet",
    "submission_rejected": "the downloader rejected the submission",
    "recovery_attempts_exhausted": "post-processing could not finish after several tries",
    "ddl_interrupted_repeatedly": "Comicarr stopped several times during this direct download",
    "no_matching_issue": "no issue in the library matches the downloaded file",
    "download_unreadable": "the downloaded file is damaged or not a comic archive",
    "torrent_monitor_item_rejected": "torrent monitor hit an unexpected error on this download",
    "nzb_monitor_item_rejected": "NZB monitor hit an unexpected error on this download",
    "torrent_monitor_unreachable": "torrent client was unreachable while the download was still in progress",
    "torrent_autosnatch_script_error": "the auto-snatch script failed while retrieving a completed torrent",
    "torrent_error": "the torrent client reports an error for this torrent",
    "torrent_no_progress": "the torrent stopped moving, maybe because nobody shares it any more",
    "torrent_queue_stands_still": "the torrent waits in the client's queue, and nothing before it moves",
    "torrent_removed": "the torrent client no longer has this torrent, and it was never imported",
    "torrent_copy_failed": "Comicarr couldn't copy the finished torrent, so it left its files alone",
}

# Display-only token for a post-process rejection on a row that never recorded
# which release it was. These are mostly records from before downloads were
# journaled with their identity; no setting can make them importable. It is
# never stored, so it stays out of REASON_PHRASES and KNOWN_BASE_TOKENS.
UNTRACEABLE_RECORD = "untraceable_record"
DISPLAY_REASON_PHRASES = {
    UNTRACEABLE_RECORD: "no release name was saved for this download, so there is nothing to import",
}

UNMAPPED_REASON_PHRASE = "something went wrong"

# Cause-level copy for the dashboard's "Needs you" rows, which group every
# series sharing one base reason. A headline names the problem once; a hint
# says what usually fixes it; a fix links to the one setting that clears the
# whole cause. Reasons without an entry fall back to their reason phrase.
POSTPROCESS_SETTINGS_FIX = {"label": "Open post-processing", "href": "/settings?section=media"}
_MISCONFIGURED = {
    "headline": "Post-processing is misconfigured",
    "hint": "One settings fix clears them all.",
    "icon": "settings",
    "fix": POSTPROCESS_SETTINGS_FIX,
}
_SHORT_RETENTION_HINT = (
    "If older comics keep failing, your Usenet server may not keep posts that long. "
    "Enter its days in Settings, Indexers and search, Usenet retention."
)
CAUSE_COPY = {
    "invalid_postprocess_command": _MISCONFIGURED,
    "invalid_recovered_postprocess_command": _MISCONFIGURED,
    "downloaded_invalid_artifact_command": _MISCONFIGURED,
    "postprocess_error": {"headline": "Post-processing failed", "icon": "failed"},
    "recovered_postprocess_error": {"headline": "Post-processing failed after a restart", "icon": "failed"},
    "recovery_attempts_exhausted": {
        "headline": "Post-processing couldn't finish after several tries",
        "hint": "Often the library folder is full or Comicarr may not write to it.",
        "icon": "failed",
    },
    "no_matching_issue": {
        "headline": "Downloaded files matched no issue",
        "hint": "The series, number or year in the file name doesn't fit an issue in the library.",
        "icon": "file",
    },
    "download_failed_no_auto_handling": {
        "headline": "The download failed",
        "hint": _SHORT_RETENTION_HINT,
        "icon": "failed",
    },
    "download_unreadable": {
        "headline": "Downloaded files that can't be opened",
        "hint": "They are damaged or cut off. Search again fetches another release.",
        "icon": "file",
    },
    "download_failed_no_other_release": {
        "headline": "The download failed and no other release has turned up yet",
        "hint": "Comicarr keeps searching. You can also pick a release in Interactive Search, or stop wanting the issue. "
        + _SHORT_RETENTION_HINT,
        "icon": "failed",
    },
    "submission_rejected": {"headline": "The downloader rejected these submissions", "icon": "failed"},
    UNTRACEABLE_RECORD: {
        "headline": "Old downloads with no release name",
        "hint": "Nothing can be imported from these. Search again or stop wanting them.",
        "icon": "file",
    },
    "sab_completed_file_not_found": {
        "headline": "A finished download wasn't found on disk",
        "hint": "Usually a path mapping between Comicarr and the client.",
        "icon": "file",
    },
    "sab_job_missing_from_client": {
        "headline": "SABnzbd no longer has these jobs",
        "hint": "They were removed from its queue or history.",
        "icon": "file",
    },
    "done_signal_without_library_placement": {
        "headline": "Finished downloads were never imported",
        "hint": "Comicarr can't find or read them in its Completed downloads folder, or the library folder is full or "
        "Comicarr may not write to it. They are imported once that is put right.",
        "icon": "file",
    },
    "torrent_monitor_unreachable": {
        "headline": "The torrent client was unreachable",
        "hint": "Check that the client is running and reachable from Comicarr.",
        "icon": "failed",
    },
    "torrent_error": {
        "headline": "The torrent client reports an error",
        "hint": "Often a full disk or missing files. If a torrent finishes after all, Comicarr imports it.",
        "icon": "failed",
    },
    "torrent_no_progress": {
        "headline": "Torrents that stopped moving",
        "hint": "Nothing arrived for 12 hours. If one finishes after all, Comicarr imports it.",
        "icon": "failed",
    },
    "torrent_queue_stands_still": {
        "headline": "Torrents that wait behind others in the client",
        "hint": "The torrents before them did not move for 12 hours. Remove those in the client, or set it not to count "
        "them: Ignore slow torrents in Deluge, Do not count slow torrents in these limits in qBittorrent.",
        "icon": "failed",
    },
    "torrent_removed": {
        "headline": "The torrent client no longer has these torrents",
        "hint": "They were removed there before Comicarr could import them.",
        "icon": "file",
    },
    "route_not_restart_safe": {
        "headline": "Nothing came back from the watch folder yet",
        "hint": "Look at these in your download client. They go away when the comic is imported.",
        "icon": "file",
    },
}


def cause_copy(token):
    """Return headline, hint, icon and fix for one base reason."""
    copy = CAUSE_COPY.get(token or "", {})
    phrase = REASON_PHRASES.get(token or "", UNMAPPED_REASON_PHRASE)
    return {
        "headline": copy.get("headline") or phrase[:1].upper() + phrase[1:],
        "hint": copy.get("hint"),
        "icon": copy.get("icon", "failed"),
        "fix": dict(copy["fix"]) if copy.get("fix") else None,
    }


NON_ACTIONABLE_FLAT = frozenset(
    {
        "download_gone",
        "download_failed_researching",
        "download_failed_next_release",
        "ddl_download_or_artifact_validation_failed",
        "ddl-worker-rejected",
        "ddl_stalled",
        "torrent_hash_not_in_client",
        "torrent_invalid_hash",
        "legacy_downloading_without_correlation",
        "ambiguous_ddl_acceptance_after_restart",
    }
)

NON_ACTIONABLE_COMPOSITE = frozenset({"immutable_payload_conflict"})

RECONCILIATION = {
    "download_gone": "blocklist_and_rewant",
    "ddl_download_or_artifact_validation_failed": "blocklist_and_rewant",
    "ddl-worker-rejected": "rewant",
    "ddl_stalled": "rewant",
    "torrent_hash_not_in_client": "rewant",
    "torrent_invalid_hash": "rewant",
    "ambiguous_ddl_acceptance_after_restart": "rewant",
    "immutable_payload_conflict": "rewant_and_log",
    "legacy_downloading_without_correlation": "rewant_if_issue",
    "download_failed_researching": "none",
    "download_failed_next_release": "rewant",
}

KNOWN_BASE_TOKENS = frozenset(REASON_PHRASES) | NON_ACTIONABLE_FLAT | NON_ACTIONABLE_COMPOSITE


def base_reason(fail_reason):
    """Return the classifiable token before the first ``:``."""
    if fail_reason in (None, ""):
        return None
    token = str(fail_reason).strip()
    if not token:
        return None
    return token.split(":", 1)[0]


_POSTPROCESS_COMMAND_TOKENS = frozenset(
    {"invalid_postprocess_command", "invalid_recovered_postprocess_command", "downloaded_invalid_artifact_command"}
)


def _has_release_name(row, payload):
    payload = payload if isinstance(payload, dict) else {}
    for value in (row.get("nzbname"), payload.get("nzb_name"), payload.get("nzbname")):
        if value is not None and str(value).strip() not in ("", "None"):
            return True
    return False


def display_reason(row, payload=None):
    """The base reason a Needs-you row is grouped and worded by.

    A post-process command rejection on a row with no release name is not a
    settings problem: the validator rejects it for ``nzb_name is required``
    whatever the configuration. It gets its own cause instead of "Post-processing
    is misconfigured", whose settings link cannot clear it.
    """
    token = base_reason((row or {}).get("fail_reason"))
    if token in _POSTPROCESS_COMMAND_TOKENS and not _has_release_name(row or {}, payload):
        return UNTRACEABLE_RECORD
    return token


def reason_phrase(fail_reason):
    """Return operator-facing wording for a raw failure reason."""
    return REASON_PHRASES.get(base_reason(fail_reason) or "", UNMAPPED_REASON_PHRASE)


def is_actionable(fail_reason):
    """Admit unknown reasons and exclude only explicitly reconciled reasons."""
    token = base_reason(fail_reason)
    return token not in NON_ACTIONABLE_FLAT and token not in NON_ACTIONABLE_COMPOSITE


def reconciliation_for(fail_reason):
    """Return the reconciliation obligation for an excluded reason."""
    return RECONCILIATION.get(base_reason(fail_reason))


def actionable_reason_condition(column):
    """Build the portable, NULL-safe SQL admission clause."""
    non_actionable_tokens = sorted(NON_ACTIONABLE_FLAT | NON_ACTIONABLE_COMPOSITE)
    non_actionable = or_(
        column.in_(non_actionable_tokens),
        *[column.like("%s:%%" % base) for base in non_actionable_tokens],
    )
    return or_(column.is_(None), and_(column.isnot(None), not_(non_actionable)))
