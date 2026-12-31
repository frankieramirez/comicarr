#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Canonical HTTP interface for Needs attention."""

import os

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from comicarr.app.attention import (
    PREVIEW_CAP,
    PROBLEM_STATUS,
    ImportSource,
    InvalidAttentionRequest,
    ResolutionRequest,
    Scope,
    read,
    resolve,
)
from comicarr.app.attention._serialization import serialize_view as _serialize_view
from comicarr.app.core.context import AppContext, get_context
from comicarr.app.core.security import require_session

router = APIRouter(prefix="/api/attention", tags=["attention"])


def serialize_view(view):
    """Serialize a domain view; preview policy belongs to the HTTP adapter."""
    return _serialize_view(view, preview_cap=PREVIEW_CAP)


def _scope_from_query(scope_type, scope_id):
    if scope_type is None and scope_id is None:
        return None
    return Scope(type=scope_type or "", id=scope_id or "")


def _item_wire(item):
    return {
        "release_key": item.release_key,
        "ok": item.ok,
        "status": item.status,
        "error": None if item.ok else item.message,
        "problem": None if item.ok else item.problem,
        "status_code": None if item.ok else PROBLEM_STATUS.get(item.problem, 500),
    }


def serialize_report(report):
    """Serialize one-or-many resolution outcomes into the stable wire shape."""
    body = {
        "success": report.success,
        "partial": report.partial,
        "action": report.action,
        "requested": report.requested,
        "processed": report.processed,
        "succeeded": report.succeeded,
        "failed": report.failed,
        "capped": report.capped,
        "skipped_for_cap": report.skipped_for_cap,
        "cap": report.cap,
        "results": [_item_wire(item) for item in report.results],
    }
    if not report.success:
        body["error"] = "No rows could be resolved"
        body["detail"] = body["error"]
    return body


def _resolution_request(body, actor):
    source_body = body.get("import_source")
    if source_body is None:
        source = None
    elif isinstance(source_body, dict):
        unknown = set(source_body) - {"nzb_name", "nzb_folder"}
        if unknown:
            raise InvalidAttentionRequest("unknown import_source fields")
        source = ImportSource(
            nzb_name=source_body.get("nzb_name"),
            nzb_folder=source_body.get("nzb_folder"),
        )
    else:
        raise InvalidAttentionRequest("import_source must be an object")
    return ResolutionRequest(
        action=body.get("action"),
        release_keys=body.get("release_keys") or (),
        actor=actor,
        import_source=source,
    )


@router.get("", dependencies=[Depends(require_session)])
def get_attention(
    scope_type: str | None = Query(None, max_length=32),
    scope_id: str | None = Query(None, max_length=255),
):
    """Return unresolved actionable obligations grouped for operator triage."""
    try:
        view = read(scope=_scope_from_query(scope_type, scope_id))
    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return serialize_view(view)


def _located_folder(payload, row):
    from comicarr.app.downloads import sab_reconcile

    name = payload.get("nzb_name") or payload.get("nzbname") or row.get("nzbname")
    return sab_reconcile.locate_job_folder(name)


@router.get("/import-source", dependencies=[Depends(require_session)])
def get_import_source(release_key: str = Query(..., min_length=1, max_length=512)):
    """Where a download waiting for a manual import was expected to be.

    The Import manually dialog starts from these values; the operator may
    point it somewhere else before ``POST /resolve`` with ``import_source``.

    A download with one comic is shown by the name of that file: naming a file
    imports it as the issue ``filed_as``. ``files`` are the comics when there
    are several, which nobody can choose from but the operator.
    """
    from comicarr.app.downloads import journal, release_evidence

    row = journal.read_one(release_key)
    if not row or row.get("stage") != journal.MANUAL_REVIEW:
        return JSONResponse(status_code=404, content={"detail": "Nothing is waiting for a manual import there."})
    payload = journal.load_payload(row.get("payload_json")) or {}
    name = payload.get("nzb_name") or payload.get("nzbname") or row.get("nzbname") or None
    folder = payload.get("nzb_folder") or _located_folder(payload, row)
    issue = release_evidence.missing_issue(row.get("issueid") or payload.get("issueid"))
    files = release_evidence.waiting_comics(row, name, folder) if issue else []
    if len(files) == 1 and not os.path.isfile(folder):
        folder, name = os.path.split(files[0])
    return {
        "release_key": release_key,
        "nzb_name": name,
        "nzb_folder": folder,
        "filed_as": "%s #%s" % (issue["ComicName"], issue["Issue_Number"]) if issue else None,
        "files": sorted(map(os.path.basename, files)) if len(files) > 1 else [],
    }


@router.post("/resolve")
def resolve_attention(
    request_body: dict,
    username: str = Depends(require_session),
    ctx: AppContext = Depends(get_context),
):
    """Apply one operator action to one or many admitted obligations."""
    try:
        report = resolve(ctx, _resolution_request(request_body, username))
    except InvalidAttentionRequest as e:
        return JSONResponse(status_code=400, content={"detail": str(e)})
    body = serialize_report(report)
    if report.success:
        return body
    return JSONResponse(status_code=409, content=body)
