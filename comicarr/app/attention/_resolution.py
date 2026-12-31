#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Private resolution orchestration for Needs attention."""

from collections.abc import Sequence

from comicarr.app.attention._policy import (
    ACTION_IMPORT,
    ACTION_RETRY,
    ACTION_SEARCH_AGAIN,
    ACTION_STOP_WANTING,
    ATTENTION_ACTIONS,
    STAGE_ACTIONS,
    TROUBLE_STAGES,
    base_reason,
)
from comicarr.app.attention.contracts import (
    BATCH_CAP,
    ImportSource,
    InvalidAttentionRequest,
    ResolutionItem,
    ResolutionReport,
    ResolutionRequest,
)
from comicarr.app.core import logger, runtime
from comicarr.app.downloads import journal
from comicarr.app.downloads.release_evidence import is_comic_name


class _RuntimeResolutionEffects:
    """Production adapter for effects outside the Attention implementation."""

    def __init__(self, ctx):
        self.ctx = ctx

    def search_health(self):
        from comicarr.app.search import routes as search_routes

        return search_routes.route_health(self.ctx, routes_only=True)

    def rewant(self, issue_id, actor, *, entity_type=None):
        from comicarr.app.series import queries as series_queries

        return series_queries.update_obligation_intent(issue_id, actor, intent="wanted", entity_type=entity_type)

    def search(self, issue_id, trigger, *, entity_type=None):
        from comicarr.app.search import service as search_service

        return search_service.search_issue(self.ctx, issue_id, trigger=trigger, entity_type=entity_type)

    def forgive_rejected_submission(self, issue_id, provider):
        from comicarr.app.downloads import queries as download_queries

        removed = download_queries.forgive_rejected_submission(issue_id, provider)
        if removed:
            logger.info(
                "[ATTENTION] Cleared %s bad-download mark(s) for issue %s from %s so the retry can pick it again"
                % (removed, issue_id, provider)
            )
        return removed

    def refuse_release(self, row):
        from comicarr.app.downloads import grabs

        grabs.refuse_release(row)

    def locate_job_folder(self, nzb_name):
        from comicarr.app.downloads import sab_reconcile

        return sab_reconcile.locate_job_folder(nzb_name)

    def stop_wanting(self, issue_id, actor, *, entity_type=None):
        from comicarr.app.series import queries as series_queries

        return series_queries.update_obligation_intent(issue_id, actor, intent="ignored", entity_type=entity_type)

    def enqueue_import(self, item):
        from comicarr.app.downloads.pp_commands import PostProcessCommandError, validate_postprocess_item

        try:
            validated = validate_postprocess_item(item)
        except PostProcessCommandError as e:
            return {"success": False, "problem": "invalid_import_source", "message": str(e)}
        band_key = item.get("attention_release_key")
        if isinstance(band_key, str) and "|import:" in band_key:
            attempt_key = band_key
        else:
            attempt_key = journal.import_attempt_key(
                validated.get("issueid"),
                item.get("provider"),
                attempt_id=band_key,
            )
        runtime.current().pp_queue.put(
            {
                "nzb_name": validated["nzb_name"],
                "nzb_folder": validated["nzb_folder"],
                "issueid": validated.get("issueid"),
                "comicid": validated.get("comicid"),
                "ddl": validated.get("ddl") or False,
                "oneoff": validated.get("oneoff") or False,
                "failed": validated.get("failed") or False,
                "apicall": True,
                "journal_release_key": attempt_key,
                "provider": item.get("provider"),
                "attention_release_key": band_key,
                "file_chosen": item.get("file_chosen") or False,
            }
        )
        return {
            "success": True,
            "queued": True,
            "attempt_key": attempt_key,
            "message": "Import queued",
        }


def _issue_id(row):
    value = row.get("issueid")
    if value not in (None, ""):
        return str(value)
    try:
        payload = journal.load_payload(row.get("payload_json"))
    except Exception as e:
        logger.fdebug("[ATTENTION] payload decode for issue id failed: %s" % e)
        payload = None
    if isinstance(payload, dict):
        for key in ("issueid", "IssueID"):
            value = payload.get(key)
            if value not in (None, ""):
                return str(value)
    return None


def _payload(row):
    value = journal.load_payload(row.get("payload_json"))
    return value if isinstance(value, dict) else {}


def _entity_type_from_row(row):
    from comicarr.app.series.queries import normalize_obligation_entity_type

    return normalize_obligation_entity_type(_payload(row).get("mode"))


def _failure(key, problem, message, *, status="failed", issue_id=None, stamp_written=None):
    return ResolutionItem(
        release_key=key,
        ok=False,
        status=status,
        problem=problem,
        message=message,
        issue_id=issue_id,
        stamp_written=stamp_written,
    )


def _admitted_row(key):
    row = journal.read_one(key)
    if row is None:
        return None, _failure(key, "row_not_found", "Journal row not found")
    if row.get("stage") not in TROUBLE_STAGES:
        return None, _failure(key, "not_in_attention", "Row is not in Needs attention")
    if row.get("status") in journal.RESOLVED_STATUSES:
        return None, _failure(key, "already_resolved", "Row is already resolved")
    return row, None


SUBMISSION_REJECTED = "submission_rejected"


def _forgive_rejected_release(row, issue_id, effects):
    """A rejected submission marked the release bad; retrying must be able to pick it again."""
    payload = _payload(row)
    providers = {p for p in (payload.get("provider"), row.get("provider")) if p}
    forgive = getattr(effects, "forgive_rejected_submission", None)
    if forgive is None:
        return
    for provider in providers:
        try:
            forgive(issue_id, provider)
        except Exception as e:
            logger.warn("[ATTENTION] Could not clear the rejected release mark for %s: %s" % (issue_id, e))


# The release came, and it was not the issue. The same one would not be either.
DID_NOT_FIT = ("no_matching_issue", "download_unreadable")


def _refuse_release(row, effects):
    """Search again after a release that did not fit has to find another one."""
    refuse = getattr(effects, "refuse_release", None)
    if refuse is None or base_reason(row.get("fail_reason")) not in DID_NOT_FIT:
        return
    try:
        refuse(row)
    except Exception as e:
        logger.warn("[ATTENTION] Could not put the release of %s aside: %s" % (row["release_key"], type(e).__name__))


def _retry_or_search(row, key, *, action, actor, effects):
    issue_id = _issue_id(row)
    if not issue_id:
        return _failure(key, "missing_issue", "Journal row has no issueid")
    precheck = effects.search_health()
    if not precheck.get("success"):
        return _failure(
            key,
            "search_blocked",
            precheck.get("error") or precheck.get("message") or "Search is blocked",
            status="blocked",
            issue_id=issue_id,
        )
    entity_type = _entity_type_from_row(row)
    wanted = effects.rewant(issue_id, actor, entity_type=entity_type)
    if not wanted.get("ok"):
        return _failure(
            key,
            "issue_not_found",
            "No matching issue, annual, or story-arc row to re-want",
            issue_id=issue_id,
            stamp_written=False,
        )
    resolved_type = wanted.get("entity_type") or entity_type
    if action == ACTION_RETRY and str(row.get("fail_reason") or "").startswith(SUBMISSION_REJECTED):
        _forgive_rejected_release(row, issue_id, effects)
    if action == ACTION_SEARCH_AGAIN:
        _refuse_release(row, effects)
    trigger = "band_retry" if action == ACTION_RETRY else "band_search_again"
    result = effects.search(issue_id, trigger, entity_type=resolved_type)
    if not result.get("success"):
        blocked = result.get("status") == "blocked"
        return _failure(
            key,
            "search_blocked" if blocked else "search_failed",
            result.get("error") or result.get("message") or "Search could not be queued",
            status="blocked" if blocked else (result.get("status") or "failed"),
            issue_id=issue_id,
            stamp_written=False,
        )
    stamped = journal.stamp_resolution(key, journal.STATUS_RETRIED, increment_retry=True)
    return ResolutionItem(
        release_key=key,
        ok=True,
        status="retried",
        message="Issue re-wanted and search queued",
        issue_id=issue_id,
        run_id=result.get("run_id"),
        stamp_written=stamped,
    )


def _stop_wanting(row, key, *, actor, effects):
    issue_id = _issue_id(row)
    if not issue_id:
        return _failure(key, "missing_issue", "Journal row has no issueid")
    entity_type = _entity_type_from_row(row)
    ignored = effects.stop_wanting(issue_id, actor, entity_type=entity_type)
    stamped = journal.stamp_resolution(key, journal.STATUS_IGNORED)
    if ignored.get("ok"):
        message = "Issue will not be searched again until you want it back"
    else:
        message = "No library row to un-want; dismissed from Needs attention"
    return ResolutionItem(
        release_key=key,
        ok=True,
        status="ignored",
        message=message,
        issue_id=issue_id,
        stamp_written=stamped,
    )


def _import(row, key, *, source, effects):
    payload = _payload(row)
    source = source or ImportSource()
    name = source.nzb_name or payload.get("nzb_name") or payload.get("nzbname") or row.get("nzbname")
    folder = source.nzb_folder or payload.get("nzb_folder")
    if name and not folder:
        locate = getattr(effects, "locate_job_folder", None)
        folder = locate(name) if locate is not None else None
    if not name or not folder:
        return _failure(key, "missing_import_source", "Missing nzb_name or nzb_folder for import")
    outcome = effects.enqueue_import(
        {
            "nzb_name": name,
            "nzb_folder": folder,
            "issueid": row.get("issueid") or payload.get("issueid"),
            "comicid": payload.get("comicid"),
            "ddl": bool(payload.get("ddl")),
            "oneoff": bool(payload.get("oneoff")),
            "provider": row.get("provider") or payload.get("provider"),
            "attention_release_key": key,
            # A person who names a comic file says that it is this issue. A bulk import names none.
            "file_chosen": is_comic_name(source.nzb_name),
        }
    )
    if not outcome.get("success"):
        return _failure(
            key,
            outcome.get("problem") or "import_failed",
            outcome.get("message") or "Import could not be queued",
            stamp_written=False,
        )
    return ResolutionItem(
        release_key=key,
        ok=True,
        status="queued",
        message=outcome.get("message") or "Import queued",
        stamp_written=False,
    )


def _resolve_one(request, key, effects):
    row, failure = _admitted_row(key)
    if failure is not None:
        return failure
    action = request.action
    stage = row.get("stage")
    if action not in STAGE_ACTIONS.get(stage, ()):
        return _failure(key, "action_not_allowed", "Action %s is not valid for %s rows" % (action, stage))
    if action in {ACTION_RETRY, ACTION_SEARCH_AGAIN}:
        return _retry_or_search(row, key, action=action, actor=request.actor, effects=effects)
    if action == ACTION_STOP_WANTING:
        return _stop_wanting(row, key, actor=request.actor, effects=effects)
    return _import(row, key, source=request.import_source, effects=effects)


def _normalize(request):
    if not isinstance(request, ResolutionRequest):
        raise InvalidAttentionRequest("request must be a ResolutionRequest")
    if not isinstance(request.actor, str):
        raise InvalidAttentionRequest("actor is required")
    actor = request.actor.strip()
    if not actor:
        raise InvalidAttentionRequest("actor is required")
    if not isinstance(request.action, str):
        raise InvalidAttentionRequest("unknown action")
    action = request.action.strip().lower()
    if action not in ATTENTION_ACTIONS:
        raise InvalidAttentionRequest("unknown action")
    if isinstance(request.release_keys, (str, bytes)) or not isinstance(request.release_keys, Sequence):
        raise InvalidAttentionRequest("release_keys must be a sequence of strings")
    raw_keys = request.release_keys or ()
    keys = []
    seen = set()
    for raw in raw_keys:
        if not isinstance(raw, str):
            raise InvalidAttentionRequest("release_keys must contain only strings")
        key = raw.strip()
        if key and key not in seen:
            seen.add(key)
            keys.append(key)
    if not keys:
        raise InvalidAttentionRequest("no release_keys supplied")
    if request.import_source is not None and not isinstance(request.import_source, ImportSource):
        raise InvalidAttentionRequest("import_source must be an ImportSource")
    if request.import_source is not None:
        values = (request.import_source.nzb_name, request.import_source.nzb_folder)
        if any(value is not None and not isinstance(value, str) for value in values):
            raise InvalidAttentionRequest("import_source values must be strings")
    if request.import_source is not None and (action != ACTION_IMPORT or len(keys) != 1):
        raise InvalidAttentionRequest("import_source is valid only for one-key import")
    return ResolutionRequest(
        action=action,
        release_keys=tuple(keys),
        actor=actor,
        import_source=request.import_source,
    )


def _batch_order(keys):
    stamped = []
    for key in keys:
        row = journal.read_one(key)
        updated = (row or {}).get("updated_date")
        stamped.append((updated is not None, str(updated or ""), key))
    ranked = iter(sorted((item for item in stamped if item[0]), key=lambda item: item[1], reverse=True))
    return [next(ranked)[2] if item[0] else item[2] for item in stamped]


def _resolve(request, effects):
    normalized = _normalize(request)
    ordered = _batch_order(normalized.release_keys)
    processed_keys = ordered[:BATCH_CAP]
    results = tuple(_resolve_one(normalized, key, effects) for key in processed_keys)
    succeeded = sum(1 for result in results if result.ok)
    failed = len(results) - succeeded
    skipped = len(ordered) - len(processed_keys)
    return ResolutionReport(
        action=normalized.action,
        requested=len(ordered),
        processed=len(processed_keys),
        succeeded=succeeded,
        failed=failed,
        capped=skipped > 0,
        skipped_for_cap=skipped,
        cap=BATCH_CAP,
        results=results,
    )


def resolve(ctx, request):
    """Resolve one or many admitted obligations through one command path."""
    return _resolve(request, _RuntimeResolutionEffects(ctx))
