#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Metadata domain router — metadata lookup, artwork, metatag operations.

Series search lives under ``/api/search``.

"""

import os

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from comicarr.app.core import logger
from comicarr.app.core.context import AppContext, get_context
from comicarr.app.core.exceptions import NotFoundError
from comicarr.app.core.security import require_session
from comicarr.app.metadata import service as metadata_service
from comicarr.app.metadata.cover_thumbs import CoverWidth, sized_cover
from comicarr.app.metadata.image_fetch import fetch_allowed_image

router = APIRouter(prefix="/api/metadata", tags=["metadata"])

# A cover is fetched from its provider while the request waits. The waiters
# hold no worker thread, so a slow image host cannot stop other requests.
_provider_fetches = CapacityLimiter(10)

# The browser shows its copy at once and checks for a new one behind it, so a
# replaced cover appears on the next view and a visit never waits for covers.
_COVER_CACHE = "private, max-age=60, stale-while-revalidate=604800"


@router.get("/comic/{comic_id}", dependencies=[Depends(require_session)])
def get_comic_info(comic_id: str, ctx: AppContext = Depends(get_context)):
    """Get comic metadata from database."""
    result = metadata_service.get_comic_info(ctx, comic_id)
    if result is None:
        raise NotFoundError("No comic found with ID: %s" % comic_id)
    return result


@router.get("/issue/{issue_id}", dependencies=[Depends(require_session)])
def get_issue_info(issue_id: str, ctx: AppContext = Depends(get_context)):
    """Get issue metadata from database."""
    result = metadata_service.get_issue_info(ctx, issue_id)
    if result is None:
        raise NotFoundError("No issue found with ID: %s" % issue_id)
    return result


@router.get("/art/{comic_id}", dependencies=[Depends(require_session)])
async def get_artwork(
    comic_id: str,
    request: Request,
    w: CoverWidth | None = Query(None, description="Slot width in device pixels; omit for the full cover"),
    ctx: AppContext = Depends(get_context),
):
    """Get or cache comic cover artwork. Returns the image file."""
    image_path = await to_thread.run_sync(metadata_service.cached_artwork, ctx, comic_id)
    if image_path is None:
        image_path = await to_thread.run_sync(metadata_service.get_artwork, ctx, comic_id, limiter=_provider_fetches)
    if image_path is None:
        raise NotFoundError("No artwork found for comic: %s" % comic_id)
    if w is not None:
        image_path = await sized_cover(image_path, w)

    response = FileResponse(
        image_path,
        media_type="image/jpeg",
        headers={"Cache-Control": _COVER_CACHE},
        stat_result=await to_thread.run_sync(os.stat, image_path),
    )
    etag = response.headers["etag"]
    if etag in [tag.strip().removeprefix("W/") for tag in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": _COVER_CACHE})
    return response


@router.get("/image-proxy", dependencies=[Depends(require_session)])
def image_proxy(url: str = Query(..., description="External image URL to proxy")):
    """Proxy external cover images to avoid CORS issues.

    Only allows requests to known metadata CDNs (shared allowlist with get_artwork).
    """
    result = fetch_allowed_image(url)
    if result is None:
        from comicarr.app.metadata.image_fetch import is_allowed_image_url

        if not is_allowed_image_url(url):
            return JSONResponse({"error": "Domain not allowed"}, status_code=403)
        logger.error("[IMAGE-PROXY] Failed to fetch %s" % url)
        return JSONResponse({"error": "Failed to fetch image"}, status_code=502)

    content, content_type = result
    return Response(content=content, media_type=content_type)


@router.get("/series-image/{series_id}", dependencies=[Depends(require_session)])
def get_series_image(series_id: str, ctx: AppContext = Depends(get_context)):
    """Get cover image URL for a Metron series (lazy loading)."""
    image_url = metadata_service.get_series_image(ctx, series_id)
    return {"image": image_url}


@router.post("/metatag", dependencies=[Depends(require_session)])
def metatag_issue(
    request_body: dict = None,
    ctx: AppContext = Depends(get_context),
):
    """Tag metadata for a single issue."""
    if request_body is None:
        request_body = {}

    issue_id = request_body.get("issue_id")
    comic_id = request_body.get("comic_id")

    if not issue_id:
        return JSONResponse(status_code=400, content={"detail": "Missing issue_id"})

    result = metadata_service.manual_metatag(ctx, issue_id, comic_id)
    if not result["success"]:
        return JSONResponse(status_code=500, content={"detail": result.get("error", "Metatag failed")})
    return result


@router.post("/metatag/bulk", dependencies=[Depends(require_session)])
def metatag_bulk(
    request_body: dict = None,
    ctx: AppContext = Depends(get_context),
):
    """Tag metadata for multiple issues in a series."""
    if request_body is None:
        request_body = {}

    comic_id = request_body.get("comic_id")
    issue_ids = request_body.get("issue_ids", [])

    if not comic_id:
        return JSONResponse(status_code=400, content={"detail": "Missing comic_id"})
    if not issue_ids:
        return JSONResponse(status_code=400, content={"detail": "Missing issue_ids"})

    if isinstance(issue_ids, str):
        issue_ids = [iid.strip() for iid in issue_ids.split(",") if iid.strip()]

    result = metadata_service.bulk_metatag(ctx, comic_id, issue_ids)
    if not result["success"]:
        return JSONResponse(status_code=500, content={"detail": result.get("error", "Bulk metatag failed")})
    return result


@router.post("/metatag/group", dependencies=[Depends(require_session)])
def metatag_group(
    request_body: dict = None,
    ctx: AppContext = Depends(get_context),
):
    """Tag metadata for all issues in a series."""
    if request_body is None:
        request_body = {}

    comic_id = request_body.get("comic_id")
    if not comic_id:
        return JSONResponse(status_code=400, content={"detail": "Missing comic_id"})

    result = metadata_service.group_metatag(ctx, comic_id)
    if not result["success"]:
        return JSONResponse(status_code=500, content={"detail": result.get("error", "Group metatag failed")})
    return result
