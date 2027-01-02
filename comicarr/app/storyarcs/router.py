#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Story Arcs domain router — arc CRUD, reading list, upcoming endpoints.

Small, well-bounded, minimal cross-domain dependencies (Phase 3).
"""

import asyncio
import datetime

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from comicarr.app.core.exceptions import NotFoundError
from comicarr.app.core.security import require_session
from comicarr.app.metadata.cover_thumbs import CoverWidth, cover_response
from comicarr.app.storyarcs import service as arc_service

router = APIRouter(prefix="/api", tags=["storyarcs"])


@router.post("/storyarcs/generate", dependencies=[Depends(require_session)])
async def generate_story_arc(request: Request):
    """Generate a reading order from a natural language arc description using AI."""
    from comicarr.app.ai import story_arcs

    body = await request.json()
    description = body.get("description", "")

    if not description or len(description.strip()) < 3:
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "Description must be at least 3 characters"},
        )

    result = await asyncio.to_thread(story_arcs.generate_reading_order, description)
    if not result["success"]:
        return JSONResponse(content=result)

    issues = await asyncio.to_thread(story_arcs.enrich_with_providers, result["issues"])

    issues = await asyncio.to_thread(story_arcs.map_to_library, issues)

    return JSONResponse(content={"success": True, "issues": issues, "description": description})


@router.post("/storyarcs/generate/save", dependencies=[Depends(require_session)])
async def save_generated_arc(request: Request):
    """Save a previously generated reading order to the storyarcs table."""
    from comicarr.app.ai import story_arcs

    body = await request.json()
    arc_name = body.get("arc_name", "")
    issues = body.get("issues", [])

    if not arc_name or not issues:
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "arc_name and issues are required"},
        )

    result = await asyncio.to_thread(story_arcs.save_arc, arc_name, issues)
    return JSONResponse(content=result)


@router.get("/storyarcs/images/{cv_arc_id}", dependencies=[Depends(require_session)])
async def get_arc_image(
    cv_arc_id: str,
    request: Request,
    w: CoverWidth | None = Query(None, description="Slot width in device pixels; omit for the full picture"),
):
    """The picture of a story arc."""
    image = await asyncio.to_thread(arc_service.arc_image, cv_arc_id)
    if image is None:
        raise NotFoundError("No picture for story arc: %s" % cv_arc_id)
    return await cover_response(request, image, w)


@router.post("/storyarcs", dependencies=[Depends(require_session)])
async def add_story_arc(request: Request):
    """Add a story arc from arc search; the work runs in the background."""
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"detail": "Expected a JSON object"})
    result = await asyncio.to_thread(arc_service.add_arc, body)
    if not result["success"]:
        return JSONResponse(status_code=400, content={"detail": result.get("error")})
    return result


@router.get("/storyarcs", dependencies=[Depends(require_session)])
def list_story_arcs(
    custom_only: bool = Query(False, alias="customOnly"),
):
    """List all tracked story arcs with aggregated stats."""
    return arc_service.list_arcs(custom_only=custom_only)


@router.get("/storyarcs/{arc_id}", dependencies=[Depends(require_session)])
def get_story_arc(arc_id: str):
    """Get a single story arc with all issues in reading order."""
    result = arc_service.get_arc_detail(arc_id)
    if result is None:
        raise NotFoundError("Story arc not found")
    return result


@router.delete("/storyarcs/{arc_id}", dependencies=[Depends(require_session)])
def delete_story_arc(arc_id: str):
    """Delete an entire story arc."""
    return arc_service.delete_arc(arc_id)


@router.put("/storyarcs/{arc_id}/issues/{issue_arc_id}/status")
def set_arc_issue_status(
    arc_id: str,
    issue_arc_id: str,
    request_body: dict = None,
    username: str = Depends(require_session),
):
    """Set the status of an individual arc issue."""
    if request_body is None:
        request_body = {}

    status = request_body.get("status", "")
    if not status:
        return JSONResponse(status_code=400, content={"detail": "Missing status"})

    result = arc_service.set_issue_status(issue_arc_id, status, audit_identity=username)
    if not result["success"]:
        return JSONResponse(
            status_code=int(result.get("status_code") or 400),
            content={"detail": result.get("error")},
        )
    return result


@router.delete(
    "/storyarcs/{arc_id}/issues/{issue_arc_id}",
    dependencies=[Depends(require_session)],
)
def delete_arc_issue(
    arc_id: str,
    issue_arc_id: str,
):
    """Remove a single issue from a story arc (soft-delete)."""
    result = arc_service.delete_arc_issue(issue_arc_id)
    if not result["success"]:
        return JSONResponse(
            status_code=int(result.get("status_code") or 400),
            content={"detail": result.get("error")},
        )
    return result


@router.post("/storyarcs/{arc_id}/want-all")
def want_all_arc_issues(arc_id: str, username: str = Depends(require_session)):
    """Mark all non-downloaded arc issues as Wanted and trigger search."""
    return arc_service.want_all_issues(arc_id, audit_identity=username)


@router.get("/storyarcs/{arc_id}/missing", dependencies=[Depends(require_session)])
def get_missing_arc_series(arc_id: str):
    """List arc series absent from the library, each resolved to a ComicVine match."""
    result = arc_service.resolve_missing_series(arc_id)
    if result is None:
        raise NotFoundError("Story arc not found")
    return {"success": True, "series": result}


@router.post("/storyarcs/{arc_id}/add-missing", dependencies=[Depends(require_session)])
def add_missing_arc_series(
    arc_id: str,
    request_body: dict = None,
):
    """Add confirmed missing series and mark the arc's issues Wanted."""
    if request_body is None:
        request_body = {}

    additions = request_body.get("additions")
    if not isinstance(additions, list) or not additions:
        return JSONResponse(status_code=400, content={"detail": "additions must be a non-empty list"})

    result = arc_service.add_missing_series(arc_id, additions)
    if not result["success"]:
        status = 404 if "not found" in result.get("error", "").lower() else 400
        return JSONResponse(status_code=status, content={"detail": result.get("error")})
    return result


@router.post("/storyarcs/{arc_id}/refresh", dependencies=[Depends(require_session)])
def refresh_story_arc(arc_id: str):
    """Refresh a story arc from ComicVine."""
    result = arc_service.refresh_arc(arc_id)
    if not result["success"]:
        return JSONResponse(status_code=404, content={"detail": result.get("error")})
    return result


@router.get("/readlist", dependencies=[Depends(require_session)])
def get_readlist():
    """Get all reading list entries."""
    return arc_service.get_readlist()


@router.post("/readlist", dependencies=[Depends(require_session)])
def add_to_readlist(
    request_body: dict = None,
):
    """Add an issue to the reading list."""
    if request_body is None:
        request_body = {}

    issue_id = request_body.get("issue_id")
    if not issue_id:
        return JSONResponse(status_code=400, content={"detail": "Missing issue_id"})

    return arc_service.add_to_readlist(issue_id)


@router.delete("/readlist/{issue_id}", dependencies=[Depends(require_session)])
def remove_from_readlist(issue_id: str):
    """Remove an issue from the reading list."""
    return arc_service.remove_from_readlist(issue_id)


@router.delete("/readlist", dependencies=[Depends(require_session)])
def clear_read_issues():
    """Remove all issues marked as Read from the reading list."""
    return arc_service.clear_read_issues()


@router.get("/upcoming", dependencies=[Depends(require_session)])
def get_upcoming(
    include_downloaded: bool = Query(False, alias="include_downloaded_issues"),
    week: int | None = Query(None),
    year: int | None = Query(None),
    today: datetime.date | None = None,
):
    """Get upcoming issues for one Sunday-based week, the current one by default.

    ``today`` is the reader's own date, which decides what the current week is.
    """
    from comicarr.app.weekly import service as weekly_service

    if (week is None) != (year is None):
        return JSONResponse(status_code=400, content={"detail": "Pass both week and year, or neither."})
    today = weekly_service.reader_day(today)
    if week is None:
        return arc_service.get_upcoming(include_downloaded=include_downloaded, today=today)
    try:
        window = weekly_service.week_window(week, year, today=today)
    except weekly_service.WeekError:
        return JSONResponse(status_code=400, content={"detail": weekly_service.WEEK_RANGE_MESSAGE})
    return arc_service.get_upcoming(
        include_downloaded=include_downloaded,
        week=str(window["week"]).zfill(2),
        year=window["year"],
    )
