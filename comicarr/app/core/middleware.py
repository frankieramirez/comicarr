#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
FastAPI middleware — CSRF protection, security headers, setup gate, compression.

CSRF is global middleware (not per-route), so it is impossible to forget
when adding new routes.
"""

import gzip

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from comicarr.app.core.image_hosts import csp_img_src_origins

CSRF_EXEMPT_PREFIXES = (
    "/opds",
    "/api/health",
    "/mcp",
)


class CSRFMiddleware(BaseHTTPMiddleware):
    """Require X-Requested-With header on state-changing requests.

    Combined with SameSite=Strict cookies, this provides CSRF protection.
    Cross-origin requests with custom headers trigger CORS preflight,
    which is rejected (no CORS policy configured).
    """

    async def dispatch(self, request: Request, call_next):
        if request.method in ("POST", "PUT", "DELETE", "PATCH"):
            path = request.url.path
            exempt = any(path == prefix or path.startswith(prefix + "/") for prefix in CSRF_EXEMPT_PREFIXES)
            if not exempt:
                if request.headers.get("X-Requested-With") != "ComicarrFrontend":
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "CSRF validation failed"},
                    )
        return await call_next(request)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add security headers to all responses."""

    CSP = "; ".join(
        [
            "default-src 'self'",
            "script-src 'self'",
            "style-src 'self' 'unsafe-inline'",
            "img-src 'self' data: blob: " + csp_img_src_origins(),
            "font-src 'self'",
            "connect-src 'self'",
            "frame-ancestors 'none'",
            "base-uri 'self'",
            "form-action 'self'",
            "object-src 'none'",
        ]
    )

    async def dispatch(self, request: Request, call_next):
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["X-XSS-Protection"] = "0"
        response.headers["Content-Security-Policy"] = self.CSP

        ctx = getattr(request.app.state, "ctx", None)
        if ctx and ctx.config and getattr(ctx.config, "ENABLE_HTTPS", False):
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        return response


class SetupGateMiddleware(BaseHTTPMiddleware):
    """Block all requests except setup-related paths when first-run setup is pending."""

    ALLOWED_PREFIXES = (
        "/",
        "/index.html",
        "/login",
        "/api/auth/setup",
        "/api/auth/check-setup",
        "/assets",
        "/favicon.ico",
        "/logo.svg",
        "/theme-init.js",
        "/api/health",
    )

    async def dispatch(self, request: Request, call_next):
        ctx = getattr(request.app.state, "ctx", None)
        if ctx and ctx.setup_token is not None:
            path = request.url.path
            allowed = any(path == prefix or path.startswith(prefix + "/") for prefix in self.ALLOWED_PREFIXES)
            if not allowed:
                return JSONResponse(
                    status_code=503,
                    content={"detail": "Setup required. Please configure credentials via the setup page."},
                )
        return await call_next(request)


def accepts_encoding(scope, coding):
    """True when the request's Accept-Encoding names ``coding`` and does not refuse it with ``q=0``."""
    for item in ",".join(Headers(scope=scope).getlist("accept-encoding")).split(","):
        name, _, params = item.partition(";")
        if name.strip().lower() == coding:
            quality = params.strip().lower().removeprefix("q=")
            return quality.strip("0.") != "" or quality == ""
    return False


class CompressionMiddleware:
    """Gzip complete JSON responses for clients that accept it.

    JSON is what the web UI loads. OPDS feeds stay as they are, because reading
    apps vary in what they can decode and a feed page is small.

    Only a response that declares its Content-Length up front is considered.
    That leaves every stream alone: Server-Sent Events, AI chat, and MCP
    responses are sent with no length, and holding their headers back until the
    first event would delay the browser's ``open`` event. A response with an
    ETag is a file, whose bytes and ranges must match that ETag; the static
    mount serves its own precompressed copies.

    BREACH needs a response that repeats an attacker's input beside a secret,
    fetched with the victim's credentials. The session cookie is
    SameSite=Strict and settings and logs are masked. The one listing that
    holds indexer keys (``/api?cmd=listProviders``) is ``no-store``, which is
    never compressed.
    """

    MINIMUM_SIZE = 1000
    # Level 5 doubles the CPU time of level 3 to save about 10% more bytes.
    LEVEL = 3

    def __init__(self, app):
        self.app = app

    def _compressible(self, headers):
        return (
            int(headers.get("content-length", 0)) >= self.MINIMUM_SIZE
            and headers.get("content-type", "").startswith("application/json")
            and "no-store" not in headers.get("cache-control", "")
            and "content-encoding" not in headers
            and "etag" not in headers
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] == "HEAD":
            await self.app(scope, receive, send)
            return

        start = None

        async def send_compressed(message):
            nonlocal start
            if message["type"] == "http.response.start":
                headers = MutableHeaders(raw=message["headers"])
                if self._compressible(headers):
                    headers.add_vary_header("Accept-Encoding")
                    if accepts_encoding(scope, "gzip"):
                        start = message
                        return
            elif start is not None:
                if not message.get("more_body"):
                    # Off the event loop: a large library's history takes tens of milliseconds.
                    body = await run_in_threadpool(gzip.compress, message["body"], self.LEVEL, mtime=0)
                    message = {**message, "body": body}
                    headers = MutableHeaders(raw=start["headers"])
                    headers["Content-Encoding"] = "gzip"
                    headers["Content-Length"] = str(len(body))
                await send(start)
                start = None
            await send(message)

        await self.app(scope, receive, send_compressed)
