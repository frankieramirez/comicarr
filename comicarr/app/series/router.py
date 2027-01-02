#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Series domain router — comic CRUD, issue management, imports.

"""

import asyncio

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from comicarr.app.common import series_kind
from comicarr.app.core import logger
from comicarr.app.core.context import AppContext, get_context
from comicarr.app.core.exceptions import NotFoundError
from comicarr.app.core.responses import LargeJSONResponse
from comicarr.app.core.security import COOKIE_NAME, require_api_key, require_session
from comicarr.app.imports import candidates as import_picks
from comicarr.app.imports import finalization as import_finalization
from comicarr.app.imports import folder_memory
from comicarr.app.series import add_workers, moved_library
from comicarr.app.series import location as series_locations
from comicarr.app.series import queries as series_queries
from comicarr.app.series import service as series_service

router = APIRouter(prefix="/api", tags=["series"])

# A series page looks at the series folder. On a network share that stopped
# answering, that call does not return. These reads have their own limit, so
# they cannot use up the worker threads that every other request needs.
_series_folder_reads = CapacityLimiter(40)


@router.get("/series", dependencies=[Depends(require_session)])
def list_series(
    limit: int = Query(None),
    offset: int = Query(0),
    ctx: AppContext = Depends(get_context),
):
    """List all comic series in the library."""
    return LargeJSONResponse(series_service.list_comics(ctx, limit=limit, offset=offset, shown=True))


@router.get("/series/names", dependencies=[Depends(require_session)])
def list_series_names(ctx: AppContext = Depends(get_context)):
    """List every series as id, name and counts: a small part of ``GET /series``, for finding one by name."""
    return series_service.list_comic_names(ctx)


@router.get("/series/{comic_id}", dependencies=[Depends(require_session)])
async def get_series(comic_id: str, ctx: AppContext = Depends(get_context)):
    """Get a single series with its issues and annuals."""

    def read():
        result = series_service.get_comic_detail(ctx, comic_id)
        if not result["comic"]:
            raise NotFoundError("Comic not found: %s" % comic_id)
        series_service.with_shown_status(result["comic"])
        return LargeJSONResponse(result)

    return await to_thread.run_sync(read, limiter=_series_folder_reads)


@router.get("/series/{comic_id}/add-status", dependencies=[Depends(require_session)])
def get_series_add_status(comic_id: str):
    """Whether the last add of a series is waiting or running, or how it ended."""
    return series_service.get_add_status(comic_id)


@router.post("/series", dependencies=[Depends(require_session)])
def add_series(
    request_body: dict = None,
    ctx: AppContext = Depends(get_context),
):
    """Add a comic to the watchlist."""
    if request_body is None:
        request_body = {}

    comic_id = request_body.get("id") or request_body.get("comic_id")
    if not comic_id:
        return JSONResponse(status_code=400, content={"detail": "Missing comic id"})

    result = series_service.add_comic(ctx, comic_id, folder=request_body.get("folder"))
    if not result["success"]:
        return JSONResponse(status_code=result.get("status", 500), content={"detail": result.get("error")})
    return result


@router.delete("/series/{comic_id}", dependencies=[Depends(require_session)])
def delete_series(
    comic_id: str,
    directory: bool = Query(False),
    ctx: AppContext = Depends(get_context),
):
    """Delete a comic series with optional directory deletion."""
    result = series_service.delete_comic(ctx, comic_id, delete_directory=directory)
    if not result["success"]:
        status = result.get("status") or (404 if "not found" in result.get("error", "").lower() else 500)
        return JSONResponse(status_code=status, content={"detail": result.get("error")})
    return result


@router.patch("/series/{comic_id}/search-settings", dependencies=[Depends(require_session)])
def update_series_search_settings(
    comic_id: str,
    request_body: dict = None,
    ctx: AppContext = Depends(get_context),
):
    """Update per-series search flags (pack matching / booktype override)."""
    if request_body is None:
        request_body = {}

    allow_packs = request_body.get("allow_packs")
    ignore_type = request_body.get("ignore_type")
    bare_number_mode = request_body.get("bare_number_mode")
    monitor_mode = request_body.get("monitor_mode")
    for name, value in (("allow_packs", allow_packs), ("ignore_type", ignore_type)):
        if value is not None and not isinstance(value, bool):
            return JSONResponse(status_code=400, content={"detail": "%s must be a boolean" % name})
    if all(value is None for value in (allow_packs, ignore_type, bare_number_mode, monitor_mode)):
        return JSONResponse(
            status_code=400,
            content={"detail": "Provide at least one of allow_packs, ignore_type, bare_number_mode, monitor_mode"},
        )

    result = series_service.update_search_settings(
        ctx,
        comic_id,
        allow_packs=allow_packs,
        ignore_type=ignore_type,
        bare_number_mode=bare_number_mode,
        monitor_mode=monitor_mode,
    )
    if not result["success"]:
        status = 404 if "not found" in result.get("error", "").lower() else 400
        return JSONResponse(status_code=status, content={"detail": result.get("error")})
    return result


@router.patch("/series/{comic_id}/content-kind", dependencies=[Depends(require_session)])
def update_series_content_kind(
    comic_id: str,
    request_body: dict = None,
    ctx: AppContext = Depends(get_context),
):
    """Set a Series' provider-independent comic, manga or magazine content kind."""
    if request_body is None:
        request_body = {}

    content_type = request_body.get("content_type")
    if not isinstance(content_type, str) or content_type not in series_kind.CONTENT_KINDS:
        return JSONResponse(
            status_code=400,
            content={"detail": "content_type must be one of: %s" % ", ".join(series_kind.CONTENT_KINDS)},
        )

    result = series_service.update_content_kind(ctx, comic_id, content_type)
    if not result["success"]:
        status = 404 if "not found" in result.get("error", "").lower() else 400
        return JSONResponse(status_code=status, content={"detail": result.get("error")})
    return result


@router.patch("/series/{comic_id}/volumes/{volume_number}", dependencies=[Depends(require_session)])
def set_manga_volume_end(comic_id: str, volume_number: str, request_body: dict = None):
    """Set the chapter a manga volume ends at (``last_chapter``; null clears it), or want it again (``wanted``)."""
    if (request_body or {}).get("wanted") is True:
        result = series_service.want_manga_volume(comic_id, volume_number)
    else:
        result = series_service.set_manga_volume_end(comic_id, volume_number, (request_body or {}).get("last_chapter"))
    if not result["success"]:
        code = 404 if result.get("code") in ("series_not_found", "volume_not_found") else 400
        return JSONResponse(status_code=code, content={"detail": result["error"], "code": result["code"]})
    return result


@router.patch("/series/{comic_id}/search-providers", dependencies=[Depends(require_session)])
def update_series_search_providers(
    comic_id: str,
    request_body: dict = None,
    ctx: AppContext = Depends(get_context),
):
    """Set a Series' search provider order and exclusions; two empty lists clear it."""
    if request_body is None:
        request_body = {}

    order = request_body.get("order", [])
    exclude = request_body.get("exclude", [])
    for name, value in (("order", order), ("exclude", exclude)):
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            return JSONResponse(status_code=400, content={"detail": "%s must be a list of provider names" % name})

    result = series_service.update_provider_override(ctx, comic_id, order, exclude)
    if not result["success"]:
        return JSONResponse(status_code=404, content={"detail": result.get("error")})
    return result


@router.patch("/series/{comic_id}/location", dependencies=[Depends(require_session)])
def update_series_location(
    comic_id: str,
    request_body: dict = None,
    ctx: AppContext = Depends(get_context),
):
    """Choose a Series' library folder, or return it to the automatic one with null."""
    if not request_body or "folder" not in request_body:
        return JSONResponse(
            status_code=400,
            content={"detail": "Provide folder: a server path, or null for the automatic folder"},
        )
    folder = request_body["folder"]
    move_files = request_body.get("move_files", False)
    if folder is not None and not isinstance(folder, str):
        return JSONResponse(status_code=400, content={"detail": "folder must be a server path or null"})
    if not isinstance(move_files, bool):
        return JSONResponse(status_code=400, content={"detail": "move_files must be a boolean"})

    try:
        result = series_locations.change_series_location(ctx, comic_id, folder, move_files=move_files)
    except series_locations.SeriesLocationError as e:
        return JSONResponse(status_code=e.status, content={"detail": e.detail})
    if not result["success"]:
        return JSONResponse(status_code=500, content={"detail": result["error"], **result})
    return result


@router.get("/library/moved-folders", dependencies=[Depends(require_session)])
def preview_moved_folders(fresh: bool = Query(False)):
    """Count the series whose stored folder is an old place of the library."""
    return moved_library.preview(fresh)


@router.post("/library/moved-folders", dependencies=[Depends(require_session)])
def follow_moved_folders():
    """Point those series at their folder in the library folders of now."""
    try:
        return {"success": True, "changed": moved_library.follow()}
    except series_locations.SeriesLocationError as e:
        return JSONResponse(status_code=e.status, content={"detail": e.detail})


def _write_response(result):
    """Map a service mutation result to HTTP. Missing rows are 404."""
    if isinstance(result, dict) and result.get("success") is False:
        return JSONResponse(
            status_code=int(result.get("status_code") or 400),
            content={"detail": result.get("error")},
        )
    return result


def _bulk_series_status(ids, mutate):
    count = 0
    for comic_id in ids:
        if mutate(comic_id).get("success"):
            count += 1
    return {"success": count > 0, "count": count}


@router.put("/series/{comic_id}/pause", dependencies=[Depends(require_session)])
def pause_series(comic_id: str, ctx: AppContext = Depends(get_context)):
    """Pause a comic series."""
    return _write_response(series_service.pause_comic(ctx, comic_id))


@router.put("/series/{comic_id}/resume", dependencies=[Depends(require_session)])
def resume_series(comic_id: str, ctx: AppContext = Depends(get_context)):
    """Resume a comic series."""
    return _write_response(series_service.resume_comic(ctx, comic_id))


MAX_BULK_IDS = 100


def _validate_bulk_ids(request_body):
    """Validate and extract IDs from a bulk operation request body."""
    if not isinstance(request_body, dict):
        return None, JSONResponse(status_code=422, content={"detail": "Request body must be a JSON object"})
    ids = request_body.get("ids")
    if not ids or not isinstance(ids, list):
        return None, JSONResponse(status_code=400, content={"detail": "Missing ids array"})
    if len(ids) > MAX_BULK_IDS:
        return None, JSONResponse(
            status_code=422, content={"detail": "Maximum %d IDs per bulk operation" % MAX_BULK_IDS}
        )
    if not all(isinstance(i, str) and i.strip() for i in ids):
        return None, JSONResponse(status_code=422, content={"detail": "All IDs must be non-empty strings"})
    return ids, None


@router.post("/series/bulk-delete", dependencies=[Depends(require_session)])
def bulk_delete_series(
    request_body: dict = None,
    ctx: AppContext = Depends(get_context),
):
    """Delete multiple series at once."""
    ids, error = _validate_bulk_ids(request_body)
    if error:
        return error

    results = []
    for comic_id in ids:
        result = series_service.delete_comic(ctx, comic_id)
        results.append({"id": comic_id, "success": result.get("success", False)})

    succeeded = sum(1 for r in results if r["success"])
    return {"success": succeeded > 0, "deleted": succeeded, "total": len(ids), "results": results}


@router.post("/series/bulk-pause", dependencies=[Depends(require_session)])
def bulk_pause_series(
    request_body: dict = None,
    ctx: AppContext = Depends(get_context),
):
    """Pause multiple series at once."""
    ids, error = _validate_bulk_ids(request_body)
    if error:
        return error

    return _bulk_series_status(ids, lambda comic_id: series_service.pause_comic(ctx, comic_id))


@router.post("/series/bulk-resume", dependencies=[Depends(require_session)])
def bulk_resume_series(
    request_body: dict = None,
    ctx: AppContext = Depends(get_context),
):
    """Resume multiple series at once."""
    ids, error = _validate_bulk_ids(request_body)
    if error:
        return error

    return _bulk_series_status(ids, lambda comic_id: series_service.resume_comic(ctx, comic_id))


@router.post("/series/{comic_id}/refresh", dependencies=[Depends(require_session)])
def refresh_series(comic_id: str, ctx: AppContext = Depends(get_context)):
    """Refresh series metadata from provider."""
    result = series_service.refresh_comic(ctx, comic_id)
    if not result["success"]:
        return JSONResponse(status_code=400, content={"detail": result.get("error")})
    return result


def _session_identity(request: Request, username: str):
    """Bind one-shot mutating previews to the authenticated browser session."""
    return request.cookies.get(COOKIE_NAME) or username


@router.get("/series/{comic_id}/search-missing/preview", dependencies=[Depends(require_session)])
def preview_search_all_missing(
    comic_id: str,
    request: Request,
    username: str = Depends(require_session),
    ctx: AppContext = Depends(get_context),
):
    """Preview eligible/excluded counts for series-scoped Search all missing."""
    result = series_service.preview_search_all_missing(
        ctx,
        comic_id,
        actor=username,
        session_id=_session_identity(request, username),
    )
    if result.get("success") is False:
        return JSONResponse(status_code=int(result.get("status_code") or 400), content=result)
    return result


@router.post("/series/{comic_id}/search-missing", dependencies=[Depends(require_session)])
async def search_all_missing(
    comic_id: str,
    request: Request,
    username: str = Depends(require_session),
    ctx: AppContext = Depends(get_context),
):
    """Queue eligible missing issues once and coalesce a durable search run."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    confirm = bool(body.get("confirm"))
    result = await asyncio.to_thread(
        series_service.search_all_missing,
        ctx,
        comic_id,
        audit_identity=username,
        confirm=confirm,
        preview_token=body.get("preview_token") or body.get("previewToken"),
        fingerprint=body.get("fingerprint"),
        session_id=_session_identity(request, username),
    )
    if result.get("success") is False:
        return JSONResponse(status_code=int(result.get("status_code") or 400), content=result)
    return result


@router.put("/series/issues/{issue_id}/queue")
def queue_issue(
    issue_id: str,
    username: str = Depends(require_session),
    ctx: AppContext = Depends(get_context),
):
    """Mark an issue as Wanted and trigger search."""
    return _write_response(series_service.queue_issue(ctx, issue_id, audit_identity=username))


@router.put("/series/issues/{issue_id}/unqueue")
def unqueue_issue(
    issue_id: str,
    username: str = Depends(require_session),
    ctx: AppContext = Depends(get_context),
):
    """Mark an issue as Skipped."""
    return _write_response(series_service.unqueue_issue(ctx, issue_id, audit_identity=username))


@router.put("/series/issues/{issue_id}/status")
def set_issue_status(
    issue_id: str,
    request_body: dict = None,
    username: str = Depends(require_session),
    ctx: AppContext = Depends(get_context),
):
    """Set an issue/annual's status (wanted, skipped, ignored, archived)."""
    if request_body is None:
        request_body = {}
    status = request_body.get("status")
    if not status or not isinstance(status, str):
        return JSONResponse(status_code=400, content={"detail": "Missing status"})
    result = series_service.set_issue_status(
        ctx,
        issue_id,
        status,
        audit_identity=username,
        entity_type=request_body.get("entity_type"),
    )
    if result.get("success") is False:
        return JSONResponse(
            status_code=int(result.get("status_code") or 400),
            content={"detail": result.get("error")},
        )
    return result


@router.post("/series/issues/bulk-status")
def bulk_set_issue_status(
    request_body: dict = None,
    username: str = Depends(require_session),
    ctx: AppContext = Depends(get_context),
):
    """Set the same status on multiple issues or annuals at once."""
    ids, error = _validate_bulk_ids(request_body)
    if error:
        return error
    status = request_body.get("status")
    if not status or not isinstance(status, str):
        return JSONResponse(status_code=400, content={"detail": "Missing status"})
    result = series_service.bulk_set_issue_status(
        ctx,
        ids,
        status,
        audit_identity=username,
        entity_type=request_body.get("entity_type"),
    )
    # Only a rejected request has a status_code. Ids that failed are in results.
    if "status_code" in result:
        return _write_response(result)
    return result


@router.get("/series/issues/{issue_id}/story", dependencies=[Depends(require_session)])
async def get_issue_story_details(issue_id: str, ctx: AppContext = Depends(get_context)):
    """Attempts, last search's candidates, matching log lines and the manual-import source."""
    from comicarr.app.series import issue_story

    return await asyncio.to_thread(issue_story.story_details, ctx, issue_id)


@router.get("/series/issues/{issue_id}/search-preview", dependencies=[Depends(require_session)])
def preview_wanted_issue_search(
    issue_id: str,
    request: Request,
    username: str = Depends(require_session),
):
    result = series_service.preview_wanted_issue(
        issue_id,
        actor=username,
        session_id=_session_identity(request, username),
    )
    if result.get("success") is False:
        return JSONResponse(status_code=int(result.get("status_code") or 400), content=result)
    return result


@router.post("/series/issues/{issue_id}/search", dependencies=[Depends(require_session)])
async def search_one_wanted_issue(
    issue_id: str,
    request: Request,
    username: str = Depends(require_session),
):
    try:
        body = await request.json()
    except Exception:
        body = {}
    result = await asyncio.to_thread(
        series_service.search_wanted_issue,
        issue_id,
        username,
        preview_token=(body or {}).get("preview_token"),
        fingerprint=(body or {}).get("fingerprint"),
        session_id=_session_identity(request, username),
    )
    if result.get("success") is False:
        return JSONResponse(status_code=int(result.get("status_code") or 400), content=result)
    return result


@router.get("/wanted/series", dependencies=[Depends(require_session)])
def get_wanted_by_series(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    q: str = Query(None, max_length=200),
    state: str = Query("all", pattern="^(all|not_found|searching|queued)$"),
    kind: str = Query("all", pattern="^(all|comic|manga)$"),
    sort: str = Query("problems", pattern="^(problems|missing|name)$"),
    ctx: AppContext = Depends(get_context),
):
    """Wanted folded by series: missing count, which issues, and why.

    ``counts`` gives the issue count per reason across the whole filtered
    set, so the tabs keep their numbers while one is selected.
    """
    return series_service.get_wanted_by_series(
        ctx, limit=limit, offset=offset, search=q, state=state, kind=kind, sort=sort
    )


@router.get("/wanted", dependencies=[Depends(require_session)])
def get_wanted(
    limit: int = Query(None),
    offset: int = Query(0),
    q: str = Query(None, max_length=200),
    story_arcs: bool = Query(False, alias="story_arcs"),
    comic_id: str = Query(None, max_length=128),
    ctx: AppContext = Depends(get_context),
):
    """Get all wanted issues with optional story arcs and annuals.

    ``q`` is a case-insensitive substring match on series name or issue
    number and is applied before pagination.
    """
    result = series_service.get_wanted(
        ctx,
        limit=limit,
        offset=offset,
        include_story_arcs=story_arcs,
        search=q,
        comic_id=comic_id,
    )
    return LargeJSONResponse(result)


@router.get("/import", dependencies=[Depends(require_session)])
def get_import_pending(
    limit: int = Query(50),
    offset: int = Query(0),
    include_ignored: bool = Query(False, alias="include_ignored"),
    bucket: str | None = Query(None),
    q: str | None = Query(None),
    ctx: AppContext = Depends(get_context),
):
    """Get pending import files grouped by series.

    ``bucket`` is one of ``needs_pick``, ``confident`` or ``ignored``; ``q`` filters by name.
    """
    return series_service.get_import_pending(
        ctx, limit=limit, offset=offset, include_ignored=include_ignored, bucket=bucket, search=q
    )


def _normalize_match_import_ids(imp_ids):
    """Normalize import IDs while preserving the legacy empty-match response."""
    if isinstance(imp_ids, str):
        imp_ids = imp_ids.split(",")

    normalized = []
    seen = set()
    for imp_id in imp_ids:
        if imp_id is None:
            continue
        imp_id = str(imp_id).strip()
        if imp_id and imp_id not in seen:
            normalized.append(imp_id)
            seen.add(imp_id)
    return normalized


@router.post("/import/match", dependencies=[Depends(require_session)])
def match_import(
    request_body: dict = None,
    ctx: AppContext = Depends(get_context),
):
    """Manually match import files to a comic series."""
    if request_body is None:
        request_body = {}

    imp_ids = request_body.get("imp_ids", [])
    comic_id = request_body.get("comic_id")

    if not imp_ids:
        return JSONResponse(status_code=400, content={"detail": "Missing imp_ids"})
    if not comic_id:
        return JSONResponse(status_code=400, content={"detail": "Missing comic_id"})

    issue_id = request_body.get("issue_id")
    comic_name = request_body.get("comic_name")
    imp_ids = _normalize_match_import_ids(imp_ids)
    if not imp_ids:
        return {
            "success": True,
            "matched": 0,
            "imported": 0,
            "comic_id": comic_id,
            "comic_name": series_queries.get_comic_name(comic_id) or comic_name or "Unknown",
            "moved": 0,
            "archived": 0,
        }

    try:
        folder = folder_memory.folder_of(imp_ids)
    except Exception as e:
        logger.fdebug("[IMPORT-MEMORY] Unable to read the folder for this match: %s" % e)
        folder = None
    try:
        result = import_finalization.finalize_manual_match(
            ctx,
            imp_ids,
            comic_id,
            series_name=comic_name,
            fallback_issue_id=issue_id,
            add_missing=request_body.get("add_missing") is True,
        )
    except import_finalization.ImportFinalizationError as e:
        return JSONResponse(status_code=500, content={"detail": str(e)})
    if result.matched:
        folder_memory.remember(folder, result.series_id, result.series_name)
    return {
        "success": True,
        "matched": result.matched,
        "imported": result.matched,
        "comic_id": result.series_id,
        "comic_name": result.series_name,
        "moved": result.moved,
        "archived": result.archived,
    }


def _imp_id_list(raw):
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, list):
        return []
    return _normalize_match_import_ids(raw)


@router.post("/import/candidates", dependencies=[Depends(require_session)])
def import_candidates(request_body: dict = None, ctx: AppContext = Depends(get_context)):
    """The pick panel for one review group: its files, why it stopped, and library series it could be."""
    imp_ids = _imp_id_list((request_body or {}).get("imp_ids"))
    if not imp_ids:
        return JSONResponse(status_code=400, content={"detail": "Missing imp_ids"})
    result = import_picks.group_candidates(ctx, imp_ids)
    if result is None:
        return JSONResponse(status_code=404, content={"detail": "Import records not found"})
    return result


@router.post("/import/candidates/remote", dependencies=[Depends(require_session)])
def import_remote_candidates(request_body: dict = None, ctx: AppContext = Depends(get_context)):
    """Series not in the library yet that a review group could be, from a provider search."""
    body = request_body or {}
    imp_ids = _imp_id_list(body.get("imp_ids"))
    if not imp_ids:
        return JSONResponse(status_code=400, content={"detail": "Missing imp_ids"})
    result = import_picks.remote_candidates(ctx, imp_ids, content_type=body.get("content_type"))
    if result is None:
        return JSONResponse(status_code=404, content={"detail": "Import records not found"})
    return result


@router.post("/import/confident", dependencies=[Depends(require_session)])
def import_confident(ctx: AppContext = Depends(get_context)):
    """Import every Confident group as its suggested series."""
    return import_picks.import_confident(ctx)


@router.patch("/import/{imp_id}", dependencies=[Depends(require_session)])
def update_import_metadata(
    imp_id: str,
    request_body: dict = None,
    ctx: AppContext = Depends(get_context),
):
    """Update editable metadata for one pending import file."""
    if request_body is None:
        request_body = {}

    if "issue_number" not in request_body:
        return JSONResponse(status_code=400, content={"detail": "Missing issue_number"})

    result = series_service.update_import_metadata(ctx, imp_id, request_body.get("issue_number"))
    if not result.get("success"):
        if result.get("not_found"):
            status = 404
        elif result.get("imported"):
            status = 409
        else:
            status = 400
        return JSONResponse(status_code=status, content={"detail": result.get("error")})
    return result


@router.post("/import/ignore", dependencies=[Depends(require_session)])
def ignore_import(
    request_body: dict = None,
    ctx: AppContext = Depends(get_context),
):
    """Mark import files as ignored or unignored."""
    if request_body is None:
        request_body = {}

    imp_ids = request_body.get("imp_ids", [])
    if not imp_ids:
        return JSONResponse(status_code=400, content={"detail": "Missing imp_ids"})

    if isinstance(imp_ids, str):
        imp_ids = [iid.strip() for iid in imp_ids.split(",") if iid.strip()]

    ignore = request_body.get("ignore", True)
    return series_service.ignore_import(ctx, imp_ids, ignore=ignore)


@router.delete("/import", dependencies=[Depends(require_session)])
def delete_import(
    request_body: dict = None,
    ctx: AppContext = Depends(get_context),
):
    """Delete import records."""
    if request_body is None:
        request_body = {}

    imp_ids = request_body.get("imp_ids", [])
    if not imp_ids:
        return JSONResponse(status_code=400, content={"detail": "Missing imp_ids"})

    if isinstance(imp_ids, str):
        imp_ids = [iid.strip() for iid in imp_ids.split(",") if iid.strip()]

    return series_service.delete_import(ctx, imp_ids)


@router.post("/import/refresh", dependencies=[Depends(require_session)])
def refresh_import(ctx: AppContext = Depends(get_context)):
    """Trigger an import directory scan."""
    result = series_service.refresh_import(ctx)
    if not result["success"]:
        return JSONResponse(status_code=400, content={"detail": result.get("error")})
    return result


@router.post("/import/manga/scan", dependencies=[Depends(require_session)])
def manga_scan(ctx: AppContext = Depends(get_context)):
    """Trigger a manga library scan."""
    result = series_service.manga_library_scan(ctx)
    if not result["success"]:
        return JSONResponse(status_code=400, content={"detail": result.get("error")})
    return result


@router.get("/import/manga/progress", dependencies=[Depends(require_session)])
def manga_scan_progress(ctx: AppContext = Depends(get_context)):
    """Get manga scan progress."""
    return series_service.manga_scan_progress()


@router.post("/import/manga/confirm", dependencies=[Depends(require_session)])
def manga_scan_confirm(
    request_body: dict = None,
    ctx: AppContext = Depends(get_context),
):
    """Confirm and import selected manga from scan results."""
    if request_body is None:
        request_body = {}

    selected_ids = request_body.get("selected_ids", [])
    scan_id = request_body.get("scan_id")

    if not isinstance(selected_ids, list) or not all(isinstance(i, str) for i in selected_ids):
        return JSONResponse(status_code=400, content={"detail": "selected_ids must be a list of strings"})
    if not selected_ids:
        return JSONResponse(status_code=400, content={"detail": "No series selected"})
    if not scan_id or not isinstance(scan_id, str):
        return JSONResponse(status_code=400, content={"detail": "Missing or invalid scan_id"})

    result = series_service.manga_scan_confirm(ctx, selected_ids, scan_id)
    if not result["success"]:
        status = 409 if result.get("stale") else 400
        return JSONResponse(status_code=status, content={"detail": result.get("error")})
    return result


@router.post("/import/comic/scan", dependencies=[Depends(require_session)])
def comic_scan(ctx: AppContext = Depends(get_context)):
    """Trigger a comic library scan."""
    result = series_service.comic_library_scan(ctx)
    if not result["success"]:
        return JSONResponse(status_code=400, content={"detail": result.get("error")})
    return result


@router.get("/import/comic/progress", dependencies=[Depends(require_session)])
def comic_scan_progress(ctx: AppContext = Depends(get_context)):
    """Get comic scan progress."""
    return series_service.comic_scan_progress()


@router.post("/import/comic/confirm", dependencies=[Depends(require_session)])
def comic_scan_confirm(
    request_body: dict = None,
    ctx: AppContext = Depends(get_context),
):
    """Confirm and import selected comics from scan results."""
    if request_body is None:
        request_body = {}

    selected_ids = request_body.get("selected_ids", [])
    scan_id = request_body.get("scan_id")
    chosen_folders = request_body.get("chosen_folders") or {}

    if not isinstance(selected_ids, list) or not all(isinstance(i, str) for i in selected_ids):
        return JSONResponse(status_code=400, content={"detail": "selected_ids must be a list of strings"})
    if not selected_ids:
        return JSONResponse(status_code=400, content={"detail": "No series selected"})
    if not isinstance(chosen_folders, dict) or not all(isinstance(folder, str) for folder in chosen_folders.values()):
        return JSONResponse(status_code=400, content={"detail": "chosen_folders must be an object of strings"})
    if not scan_id or not isinstance(scan_id, str):
        return JSONResponse(status_code=400, content={"detail": "Missing or invalid scan_id"})

    result = series_service.comic_scan_confirm(ctx, selected_ids, scan_id, chosen_folders)
    if not result["success"]:
        status = 409 if result.get("stale") else 400
        return JSONResponse(status_code=status, content={"detail": result.get("error")})
    return result


@router.get("/import/library", dependencies=[Depends(require_session)])
def library_import_status():
    """How far the background import of scanned series is, and what it could not add."""
    return add_workers.library_import_status()


@router.post("/import/library/stop", dependencies=[Depends(require_session)])
def stop_library_import():
    """Drop the scanned series that are still waiting to be added."""
    return add_workers.stop_library_import()


@router.post("/import/library/retry", dependencies=[Depends(require_session)])
def retry_library_import():
    """Queue the scanned series that could not be added once more."""
    return add_workers.retry_library_import()


@router.get("/watchlist", dependencies=[Depends(require_api_key("full"))])
def rest_watchlist():
    """Return all comics enriched with havetotals data.

    Migrated from REST.Watchlist — authenticates via X-Api-Key header.
    """
    return LargeJSONResponse(series_service.havetotals())


@router.get("/comics", dependencies=[Depends(require_api_key("full"))])
def rest_comics():
    """Return all comics with every column.

    Migrated from REST.Comics — authenticates via X-Api-Key header.
    """
    return LargeJSONResponse(series_queries.list_comics_full())


@router.get("/comic/{comic_id}", dependencies=[Depends(require_api_key("full"))])
def rest_comic(comic_id: str):
    """Return a single comic with all columns.

    Migrated from REST.Comic (no nested path) — authenticates via X-Api-Key header.
    """
    match = series_queries.get_comic_full(comic_id)
    if match:
        return match
    return {"error": "No Comic with that ID"}


@router.get("/comic/{comic_id}/issues", dependencies=[Depends(require_api_key("full"))])
def rest_comic_issues(comic_id: str):
    """Return all issues for a comic.

    Migrated from REST.Comic with issuemode='issues'.
    """
    return LargeJSONResponse(series_queries.get_issues_full(comic_id))


@router.get("/comic/{comic_id}/issue/{issue_id}", dependencies=[Depends(require_api_key("full"))])
def rest_comic_issue(comic_id: str, issue_id: str):
    """Return a single issue by comic and issue ID.

    Migrated from REST.Comic with issuemode='issue' and issue_id.
    """
    return series_queries.get_issue_full(comic_id, issue_id)
