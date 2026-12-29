#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Send a comic file, and stop reading it when the client goes away."""

import anyio
from starlette.responses import FileResponse


class ComicFileResponse(FileResponse):
    """A ``FileResponse`` that ends when its client leaves.

    ``FileResponse`` never asks whether the client is still there, and uvicorn
    drops what is sent to a closed connection without an error. A download
    that ends early would read the rest of the comic from disk for nobody.

    Starlette's pieces of 64 KB cost more processor time than the reading and
    sending itself. A client slower than the disk keeps a few pieces in memory.
    """

    chunk_size = 1024 * 1024

    async def __call__(self, scope, receive, send):
        # The server reports a disconnect after a complete response too, so the
        # background task runs outside the part that a disconnect cancels.
        background, self.background = self.background, None
        failure = None
        started = anyio.Event()

        async def send_and_note_the_start(message):
            await send(message)
            started.set()

        async with anyio.create_task_group() as tasks:

            async def stop_when_the_client_leaves():
                try:
                    while (await receive())["type"] != "http.disconnect":
                        pass
                except Exception:
                    return  # Nothing is known about the client: send the whole file.
                # The middleware raises an error for a response that never started.
                await started.wait()
                tasks.cancel_scope.cancel()

            tasks.start_soon(stop_when_the_client_leaves)
            try:
                await super().__call__(scope, receive, send_and_note_the_start)
            except Exception as e:
                failure = e  # Raised below: the task group would wrap it in an ExceptionGroup.
            tasks.cancel_scope.cancel()

        if failure is not None:
            raise failure
        if background is not None:
            await background()
