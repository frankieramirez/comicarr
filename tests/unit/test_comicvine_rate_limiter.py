#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""How far apart the ComicVine limiter spaces its requests."""

from types import SimpleNamespace

from comicarr.app.metadata import rate_limiter


def test_every_request_waits_its_turn(monkeypatch):
    """#1800: a wait was counted again as earned time, so every second request went straight through."""
    clock = SimpleNamespace(now=100.0)

    def sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(
        rate_limiter, "time", SimpleNamespace(time=lambda: clock.now, monotonic=lambda: clock.now, sleep=sleep)
    )
    limiter = rate_limiter.ComicVineRateLimiter(0.5)
    starts = []
    for _ in range(5):
        limiter.acquire()
        starts.append(clock.now - 100.0)

    assert starts == [0, 2, 4, 6, 8]
