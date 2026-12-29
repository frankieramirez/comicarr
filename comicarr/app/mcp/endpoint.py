#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.


"""The ``/mcp`` route: it loads the MCP server when an agent needs it.

The MCP library takes a second of processor time and 20 MB, and most installs
have ``MCP_ENABLED`` off. So this module imports neither it nor ``server.py``.
With MCP on, the server is loaded at startup. When MCP is switched on later,
the first request loads it, and requests that come meanwhile wait for that.
"""

import asyncio
import json
import threading
from contextlib import asynccontextmanager, suppress


def mcp_enabled(get_ctx):
    config = get_ctx().config
    return bool(getattr(config, "MCP_ENABLED", False)) if config else False


async def send_json(send, status, detail):
    body = json.dumps({"detail": detail}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": body})


class McpEndpoint:
    """The ``/mcp`` ASGI endpoint. Serve it inside ``async with endpoint.run():``."""

    def __init__(self, get_ctx):
        self._get_ctx = get_ctx
        self._load_lock = threading.Lock()
        self._loaded = None
        self._stop = None
        self._serving = None
        self._ready = None

    def _load(self):
        with self._load_lock:
            if self._loaded is None:
                from comicarr.app.mcp.server import LoadedMcpEndpoint

                self._loaded = LoadedMcpEndpoint(self._get_ctx)
            return self._loaded

    @property
    def server(self):
        return self._load().server

    @asynccontextmanager
    async def run(self):
        """Accept requests for one app lifespan. Tests start the same app's lifespan more than once."""
        self._stop = asyncio.Event()
        try:
            if mcp_enabled(self._get_ctx):
                await self._start()
            yield
        finally:
            serving, ready = self._serving, self._ready
            self._stop.set()
            self._stop = self._serving = self._ready = None
            if serving is not None:
                if not ready.done():
                    serving.cancel()
                with suppress(asyncio.CancelledError):
                    await serving

    async def _start(self):
        """Return the running server, or None when the app stops first.

        The first caller starts it and the others wait with it.
        """
        if self._serving is None:
            self._ready = asyncio.get_running_loop().create_future()
            self._serving = asyncio.create_task(self._serve(self._stop, self._ready))
        # A client that gives up must not take the shared future with it.
        return await asyncio.shield(self._ready)

    async def _serve(self, stop, ready):
        """Hold the server's task group open: it has to be closed by the task that opened it."""
        try:
            loaded = await asyncio.to_thread(self._load)
            async with loaded.run():
                ready.set_result(loaded)
                await stop.wait()
        except Exception as e:
            if ready.done():
                raise
            # The next request tries again.
            self._serving = None
            ready.set_exception(e)
        finally:
            if not ready.done():
                ready.set_result(None)

    async def __call__(self, scope, receive, send):
        if not mcp_enabled(self._get_ctx):
            return await send_json(send, 404, "Not Found")
        loaded = await self._start() if self._stop is not None else None
        if loaded is None:
            return await send_json(send, 503, "MCP is starting up")
        await loaded(scope, receive, send)
