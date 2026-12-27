#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""JSON answers for routes whose size grows with the library."""

import json

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse


class LargeJSONResponse(JSONResponse):
    """Return this from a sync handler to encode the answer in its worker thread.

    FastAPI otherwise copies the whole answer in Python on the event loop, and
    every other request waits. The bytes are the same: ``jsonable_encoder`` still
    converts any value ``json`` cannot encode, such as a ``Decimal`` from a SQL sum.
    """

    def render(self, content):
        return json.dumps(
            content,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            default=jsonable_encoder,
        ).encode("utf-8")
