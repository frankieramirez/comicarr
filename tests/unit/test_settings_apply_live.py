#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""AI, Metron, Mattermost and ComicVine settings do what the page says as soon as they are saved."""

import configparser
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from comicarr.app.ai import chat, parsing
from comicarr.app.config import ini as config_module
from comicarr.app.core import encrypted, runtime
from comicarr.app.core.context import AppContext
from comicarr.app.metadata import metron
from comicarr.app.notifications import service as notifiers
from comicarr.app.search import engine, mb
from comicarr.app.system import service as system_service
from comicarr.app.weekly import metron_source

FIRST = {"ai_base_url": "https://one.example/v1", "ai_api_key": "sk-first-provider", "ai_model": "m1"}
SECOND = {"ai_base_url": "https://two.example/v1", "ai_api_key": "sk-second-provider", "ai_model": "m2"}


class _Client:
    def __init__(self, base_url, api_key):
        self.base_url, self.api_key = base_url, api_key
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=None))


def _start(tmp_path, monkeypatch, settings=""):
    (tmp_path / "secure").mkdir()
    ini = tmp_path / "config.ini"
    ini.write_text(
        "[General]\nconfig_version = 19\nsecure_dir = %s\n%s\n" % (tmp_path / "secure", settings), encoding="utf-8"
    )
    monkeypatch.setattr(config_module, "config", configparser.ConfigParser())
    monkeypatch.setattr(encrypted, "_fernet_instance", None)
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=_Client, AsyncOpenAI=_Client))
    monkeypatch.setattr(config_module.lifecycle, "queue_schedule", lambda *_args, **_kwargs: None)
    ctx = AppContext(scheduler=MagicMock())
    ctx.data_dir = ctx.prog_dir = str(tmp_path)
    monkeypatch.setattr(runtime, "_runtime", ctx)
    monkeypatch.setattr(metron_source, "_api", [None])
    cfg = config_module.Config(str(ini))
    monkeypatch.setattr(cfg, "provider_sequence", lambda *args, **kwargs: None)
    ctx.config = cfg
    cfg.read()
    return ctx


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    return _start(tmp_path, monkeypatch)


def _save(ctx, **settings):
    assert system_service.update_config(ctx, settings) == {"success": True}


def _provider(client):
    return client.base_url, client.api_key


# -- AI ----------------------------------------------------------------------


def test_ai_works_from_the_first_save_and_follows_a_new_provider(ctx):
    _save(ctx, **FIRST)
    for client in (ctx.ai_client, ctx.ai_async_client):
        assert _provider(client) == ("https://one.example/v1", "sk-first-provider")

    _save(ctx, **SECOND)
    for client in (ctx.ai_client, ctx.ai_async_client):
        assert _provider(client) == ("https://two.example/v1", "sk-second-provider")


def test_a_new_provider_is_asked_although_the_old_one_kept_failing(ctx):
    _save(ctx, **FIRST)
    for _ in range(5):
        ctx.ai_circuit_breaker.record_failure()
    assert ctx.ai_circuit_breaker.allow_request() is False

    _save(ctx, **SECOND)

    assert ctx.ai_circuit_breaker.allow_request() is True


def test_new_limits_count_what_was_used_today(ctx):
    _save(ctx, **FIRST)
    ctx.ai_rate_limiter.record_request(700)
    assert ctx.ai_rate_limiter.can_request() is True

    _save(ctx, ai_rpm_limit=1)
    assert ctx.ai_rate_limiter.can_request() is False

    _save(ctx, ai_rpm_limit=20, ai_daily_token_limit=700)
    assert ctx.ai_rate_limiter.can_request() is False
    assert ctx.ai_rate_limiter.today_tokens == 700


@pytest.mark.asyncio
async def test_a_chat_after_ai_was_switched_off_asks_nobody(ctx):
    _save(ctx, **FIRST)
    ctx.ai_client = ctx.ai_async_client = _Client(FIRST["ai_base_url"], FIRST["ai_api_key"])

    _save(ctx, ai_base_url="")
    events = [event async for event in chat.stream_chat_response([{"role": "user", "content": "Hi"}], ctx)]

    assert ctx.ai_client is None and ctx.ai_async_client is None
    assert [event["type"] for event in events] == ["error", "done"]
    assert "not configured" in events[0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [SECOND, {"ai_base_url": ""}], ids=["another-provider", "off"])
async def test_a_running_chat_ends_with_the_provider_it_started_with(ctx, monkeypatch, change):
    _save(ctx, **FIRST)
    monkeypatch.setattr(chat, "_build_system_prompt", lambda: "")
    monkeypatch.setattr(chat.ai_service, "log_activity", MagicMock())
    asked = []

    async def answer(**request):
        asked.append(request["model"])
        _save(ctx, **change)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Hello"))],
            usage=SimpleNamespace(prompt_tokens=30, completion_tokens=12),
        )

    old_client = ctx.ai_async_client
    monkeypatch.setattr(old_client.chat.completions, "create", answer)

    events = [event async for event in chat.stream_chat_response([{"role": "user", "content": "Hi"}], ctx)]

    assert {"type": "text", "content": "Hello"} in events
    assert asked == ["m1"]
    assert chat.ai_service.log_activity.call_args.kwargs["model"] == "m1"
    assert ctx.ai_async_client is not old_client
    assert ctx.ai_rate_limiter.today_tokens == 42


@pytest.mark.asyncio
async def test_a_chat_during_the_save_does_not_ask_the_old_provider_for_the_new_model(ctx, monkeypatch):
    _save(ctx, **FIRST)
    monkeypatch.setattr(chat, "_build_system_prompt", lambda: "")
    monkeypatch.setattr(chat.ai_service, "log_activity", MagicMock())
    create = AsyncMock(side_effect=OSError("no answer"))
    monkeypatch.setattr(ctx.ai_async_client.chat.completions, "create", create)

    # The settings are in memory before the file is written, and the client comes after that.
    ctx.config.AI_MODEL = SECOND["ai_model"]
    [event async for event in chat.stream_chat_response([{"role": "user", "content": "Hi"}], ctx)]

    assert create.call_args.kwargs["model"] == "m1"


def test_work_in_the_background_survives_ai_being_switched_off(ctx, monkeypatch):
    _save(ctx, **FIRST)
    monkeypatch.setattr(parsing, "ai_service", MagicMock())

    def refuse(**_request):
        _save(ctx, ai_base_url="")
        raise OSError("connection lost")

    monkeypatch.setattr(ctx.ai_client.chat.completions, "create", refuse)

    assert parsing.ai_parse_filename("Example 001.cbz") is None
    assert ctx.ai_client is None


def test_saving_something_else_leaves_the_clients_alone(ctx):
    _save(ctx, **FIRST)
    before = ctx.ai_client, ctx.ai_async_client, ctx.ai_circuit_breaker
    assert before[0] is not None

    _save(ctx, rename_files=True, ai_base_url=FIRST["ai_base_url"])

    assert (ctx.ai_client, ctx.ai_async_client, ctx.ai_circuit_breaker) == before


def test_a_save_that_fails_keeps_the_old_provider(ctx, monkeypatch):
    _save(ctx, **FIRST)
    before = ctx.ai_client
    assert before is not None
    monkeypatch.setattr(ctx.config, "writeconfig", lambda *_args, **_kwargs: False)

    assert system_service.update_config(ctx, SECOND)["success"] is False

    assert ctx.ai_client is before
    assert ctx.config.AI_API_KEY == "sk-first-provider"


def test_a_client_that_cannot_be_made_does_not_fail_the_save_or_log_the_key(ctx, monkeypatch):
    errors = []
    monkeypatch.setattr(system_service.logger, "error", errors.append)
    monkeypatch.setattr(runtime, "refresh_ai_clients", MagicMock(side_effect=ValueError("sk-first-provider")))

    _save(ctx, **FIRST)

    assert ctx.config.AI_API_KEY == "sk-first-provider"
    assert any("AI settings" in line and "ValueError" in line for line in errors)
    assert not any("sk-first" in line for line in errors)


# -- Metron ------------------------------------------------------------------


def test_metron_is_searched_from_the_save_on(ctx):
    assert mb.provider_of_series_search() == "comicvine"

    _save(ctx, use_metron_search=True, metron_username="reader", metron_password="wrong")
    assert mb.provider_of_series_search() == "metron"
    assert (ctx.metron_api.username, ctx.metron_api.passwd) == ("reader", "wrong")

    _save(ctx, metron_password="right")
    assert ctx.metron_api.passwd == "right"

    _save(ctx, use_metron_search=False)
    assert mb.provider_of_series_search() == "comicvine"


def test_the_pull_list_uses_a_corrected_metron_password(ctx):
    _save(ctx, metron_username="reader", metron_password="wrong")
    assert metron_source._client().passwd == "wrong"

    _save(ctx, metron_password="right")

    assert metron_source._client().passwd == "right"


def test_metron_without_a_password_leaves_the_search_at_comicvine(ctx, monkeypatch):
    made = MagicMock(side_effect=metron.initialize_metron_api)
    monkeypatch.setattr(metron, "initialize_metron_api", made)

    _save(ctx, use_metron_search=True, metron_username="reader")

    made.assert_called_once_with()
    assert mb.provider_of_series_search() == "comicvine"


# -- Mattermost --------------------------------------------------------------


def test_mattermost_is_told_about_a_grab(ctx, monkeypatch):
    post = MagicMock(return_value=SimpleNamespace(status_code=200, text=""))
    monkeypatch.setattr(notifiers.requests, "post", post)
    grab = ("SABnzbd", "Harbor Lights", "2026", "1", "Indexer (newznab)", False)
    _save(ctx, mattermost_enabled=True, mattermost_webhook_url="https://chat.example/hooks/secret")
    engine._send_snatch(*grab)
    post.assert_not_called()

    _save(ctx, mattermost_onsnatch=True)
    engine._send_snatch(*grab)

    assert post.call_args.kwargs["json"]["text"] == "Issue snatched!: Harbor Lights (2026) #1 from Indexer and SABnzbd"


def test_a_mattermost_that_is_away_does_not_put_its_secret_address_in_the_log(ctx, monkeypatch):
    lines = []
    monkeypatch.setattr(notifiers.logger, "info", lines.append)
    monkeypatch.setattr(notifiers.requests, "post", MagicMock(side_effect=OSError("no route to /hooks/secret")))
    _save(ctx, mattermost_webhook_url="https://chat.example/hooks/secret")

    assert notifiers.MATTERMOST().notify("Snatched", "Issue snatched!") is False

    assert any("Mattermost notify failed: OSError" in line for line in lines)
    assert not any("hooks/secret" in line for line in lines)


# -- ComicVine ---------------------------------------------------------------


def test_comic_vine_only_can_no_longer_be_off(tmp_path, monkeypatch):
    ctx = _start(tmp_path, monkeypatch, "[CV]\ncv_only = False")
    assert ctx.config.CV_ONLY is True

    # A page that was open during the update still sends the switch.
    _save(ctx, cv_only=False)
    assert ctx.config.CV_ONLY is True
