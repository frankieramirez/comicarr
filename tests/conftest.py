"""
Global pytest fixtures and configuration for Comicarr tests.
"""

import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from comicarr.app.core import runtime

# Add project root to Python path
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


# =============================================================================
# Mock Missing Optional Dependencies
# =============================================================================
# Comicarr has many optional dependencies that may not be installed during testing.
# Keep this list limited to integrations that are still genuinely optional.

# Create mock modules for optional dependencies
MOCK_MODULES = [
    "mediafire",
    "megaup",
    "openai",
]

for mod_name in MOCK_MODULES:
    if mod_name not in sys.modules:
        mock = MagicMock()
        sys.modules[mod_name] = mock


# =============================================================================
# Time Mocking Fixtures
# =============================================================================


@pytest.fixture
def frozen_time():
    """
    Fixture for freezing time in tests.

    Usage:
        def test_time_based(frozen_time):
            with frozen_time("2024-01-15 12:00:00"):
                # ... test code
    """
    from freezegun import freeze_time

    return freeze_time


# =============================================================================
# Utility Fixtures
# =============================================================================


@pytest.fixture(autouse=True)
def _no_folder_watch_left_over(monkeypatch):
    """Start each test without the folder watch that an earlier test's startup left on the shared context.

    The next grab would start its thread, which asks the fake download client
    while the test counts how often the client is asked.
    """
    monkeypatch.setattr(runtime.current(), "folder_watch", None)


@pytest.fixture
def capture_logs(caplog):
    """
    Capture log output for assertions.

    Usage:
        def test_logging(capture_logs):
            # ... code that logs
            assert "Expected message" in capture_logs.text
    """
    import logging

    caplog.set_level(logging.DEBUG)

    # comicarr's custom logger gates fdebug/debug/info on runtime.current().log_level
    # (fdebug only emits when LOG_LEVEL > 1) and sets propagate=False once
    # initLogger() runs. Both are process-global and order-dependent, so a
    # capture_logs test can silently see nothing depending on what ran before
    # it. Force LOG_LEVEL high and bind caplog's handler directly to the
    # "comicarr" logger so capture is independent of global state / test order,
    # then restore everything on teardown for isolation.
    comicarr_logger = logging.getLogger("comicarr")
    prev_propagate = comicarr_logger.propagate
    prev_level = comicarr_logger.level
    prev_log_level = runtime.current().log_level
    runtime.current().log_level = 2
    comicarr_logger.propagate = True
    comicarr_logger.setLevel(logging.DEBUG)
    comicarr_logger.addHandler(caplog.handler)
    try:
        yield caplog
    finally:
        comicarr_logger.removeHandler(caplog.handler)
        comicarr_logger.propagate = prev_propagate
        comicarr_logger.setLevel(prev_level)
        runtime.current().log_level = prev_log_level


@pytest.fixture
def files_have_settled(monkeypatch):
    """The import inbox scan takes the files a test has just written, as if they landed an hour ago."""
    from comicarr.app.imports import arriving

    monkeypatch.setattr(arriving, "time", SimpleNamespace(time=lambda: time.time() + 3600, monotonic=time.monotonic))
    # The comics of these tests are a few bytes without an end.
    monkeypatch.setattr(arriving, "UNFINISHED_SECONDS", 0)


@pytest.fixture(autouse=True)
def _no_inbox_watch(monkeypatch):
    """A test that runs the startup must not leave a thread behind that looks at later tests' folders."""
    from comicarr.app.imports import inbox_watch

    monkeypatch.setattr(inbox_watch, "watch", lambda: None)


def placement_result(destination="", *, outcome=None, effective_mode="move", purpose=None, already=False):
    """Build a PlacementResult for tests that stub the placement stage.

    The seam used to return a bare True/False; it now returns a result or
    raises, so stubs need a result object rather than a boolean.
    """
    from comicarr.app.common.placement import OnExisting, Outcome, PlacementResult, Purpose

    if outcome is None:
        outcome = Outcome.ALREADY_PLACED if already else Outcome.PLACED
    return PlacementResult(
        outcome=outcome,
        effective_mode=effective_mode,
        destination=destination,
        purpose=purpose or Purpose.SERIES,
        on_existing=OnExisting.DISPLACE,
        source_survived=effective_mode != "move",
        source_is_symlink=False,
    )
