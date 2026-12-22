#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Secrets never reach a log sink: file, console or the Web UI list."""

import io
import logging
from types import SimpleNamespace

import pytest

from comicarr.app.config import ini
from comicarr.app.core import logger as comicarr_logger
from comicarr.app.core import runtime

SAB_KEY = "sabkey0123456789abcdef"
WEBHOOK = "https://discord.example/api/webhooks/123/tok-en-value"
NZBGET_PASSWORD = "hunter2-nzbget"
INDEXER_KEY = "customindexerkey42"


@pytest.fixture
def configured(tmp_path, monkeypatch):
    config = SimpleNamespace(
        SAB_APIKEY=SAB_KEY,
        DISCORD_WEBHOOK_URL=WEBHOOK,
        NZBGET_PASSWORD=NZBGET_PASSWORD,
        EXTRA_NEWZNABS=[("Custom", "https://indexer.example", "1", INDEXER_KEY, "", "1")],
        EXTRA_TORZNABS=[],
    )
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    monkeypatch.setattr(runtime.current(), "log_level", 1, raising=False)
    monkeypatch.setitem(comicarr_logger._secrets_cache, "config", None)

    lg = logging.getLogger("comicarr")
    saved = lg.handlers[:], lg.level, lg.propagate
    loglist = []
    monkeypatch.setattr(runtime.current(), "loglist", loglist, raising=False)
    comicarr_logger.initLogger(console=True, log_dir=str(tmp_path), loglevel=1)
    console = io.StringIO()
    for handler in lg.handlers:
        if type(handler) is logging.StreamHandler:
            handler.setStream(console)
    try:
        yield SimpleNamespace(log=tmp_path / "comicarr.log", loglist=loglist, console=console)
    finally:
        for handler in lg.handlers[:]:
            lg.removeHandler(handler)
            handler.close()
        for handler in saved[0]:
            lg.addHandler(handler)
        lg.setLevel(saved[1])
        lg.propagate = saved[2]


def _everything_written(sinks):
    for handler in logging.getLogger("comicarr").handlers:
        handler.flush()
    return "\n".join([sinks.log.read_text(), sinks.console.getvalue(), *(entry[1] for entry in sinks.loglist)])


def test_configured_secret_values_are_redacted_in_every_sink(configured):
    comicarr_logger.info("SAB call with %s then posting to %s", SAB_KEY, WEBHOOK)
    logging.getLogger("comicarr.downloads").warning("NZBGet login %s failed", NZBGET_PASSWORD)
    comicarr_logger.info("searching custom indexer with key %s", INDEXER_KEY)

    written = _everything_written(configured)

    for secret in (SAB_KEY, WEBHOOK, NZBGET_PASSWORD, INDEXER_KEY):
        assert secret not in written
    assert written.count("[redacted]") >= 3 * 4
    assert "SAB call with" in written


def test_tracebacks_are_redacted(configured):
    try:
        raise RuntimeError("request to http://host/api?apikey=%s failed" % SAB_KEY)
    except RuntimeError:
        comicarr_logger.exception("download client error")

    written = _everything_written(configured)

    assert SAB_KEY not in written
    assert "RuntimeError" in written


def test_credential_shaped_text_is_redacted_without_config(configured, monkeypatch):
    monkeypatch.setattr(runtime.current(), "config", None, raising=False)
    monkeypatch.setitem(comicarr_logger._secrets_cache, "config", object())

    comicarr_logger.info("GET http://user:pw@example/api?apikey=abcdef123456&t=search")

    written = _everything_written(configured)

    assert "abcdef123456" not in written
    assert "user:pw@" not in written


def test_configured_secrets_covers_every_encrypted_item():
    config = SimpleNamespace(**{name: "value-%s" % name for name in ini.ENCRYPTED_CONFIG_ITEMS})
    config.EXTRA_NEWZNABS = [("A", "h", "1", "nzbkey", "", "1")]
    config.EXTRA_TORZNABS = [("B", "h", "1", "torkey", "", "1")]
    config.SAB_APIKEY = "gAAAAAstill-encrypted"
    config.API_KEY = ""

    secrets = ini.configured_secrets(config)

    assert "value-DISCORD_WEBHOOK_URL" in secrets
    assert "value-DATABASE_URL" in secrets
    assert {"nzbkey", "torkey"} <= set(secrets)
    assert "gAAAAAstill-encrypted" not in secrets
    assert "" not in secrets


def test_first_run_setup_token_stays_readable(configured):
    """Nobody can finish setup without it, and it is only shown in the log."""
    from comicarr.app.system import service

    service.announce_setup_token("setup-token-abc123")

    for written in (configured.log.read_text(), configured.console.getvalue()):
        assert "[SETUP] Setup token: setup-token-abc123" in written
