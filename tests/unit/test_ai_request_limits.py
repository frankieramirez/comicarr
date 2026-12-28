#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Every AI feature counts its requests and tokens, and a local server needs no key (#1819)."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from comicarr.app.ai import enrichment, parsing, pull_list, reconciliation, search_expansion, story_arcs
from comicarr.app.ai import service as ai_service
from comicarr.app.ai.client import create_ai_clients, is_configured
from comicarr.app.ai.rate_limiter import AIRateLimiter


def _answer(content="{}", usage=None):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))], usage=usage)


@pytest.fixture
def ai(monkeypatch):
    """The AI runtime with a real limiter: two requests a minute."""
    ctx = MagicMock()
    ctx.ai_rate_limiter = AIRateLimiter(rpm_limit=2, daily_token_limit=1000)
    ctx.ai_client.chat.completions.create.return_value = _answer(
        usage=SimpleNamespace(prompt_tokens=30, completion_tokens=12, total_tokens=42)
    )
    ctx.config.AI_TIMEOUT = 30
    for module in (enrichment, parsing, pull_list, reconciliation, search_expansion, story_arcs):
        monkeypatch.setattr(module, "get_ai_runtime", lambda: ctx)
        monkeypatch.setattr(module, "ai_service", MagicMock(), raising=False)
    monkeypatch.setattr(enrichment, "_read_comicinfo", lambda path: {"Title": "", "Series": "Example"})
    queries = MagicMock()
    queries.get_cache_entry.return_value = None
    queries.get_alternate_search.return_value = None
    monkeypatch.setattr(search_expansion, "ai_queries", queries)
    monkeypatch.setattr(pull_list, "_get_cached_suggestions", lambda: None)
    return ctx


FEATURES = {
    "parsing": lambda: parsing.ai_parse_filename("Example 001.cbz"),
    "enrichment": lambda: enrichment.enrich_metadata("/library/Example 001.cbz", "1"),
    "pull_list": lambda: pull_list.generate_suggestions([{"COMIC": "Example", "ISSUE": "1"}], {"publishers": []}),
    "reconciliation": lambda: reconciliation.reconcile_metadata(
        "/library/Example 001.cbz", "1", {"Title": "One"}, {"Title": "Two"}
    ),
    "search_expansion": lambda: search_expansion.expand_search_queries("1", "Example"),
    "story_arcs": lambda: story_arcs.generate_reading_order("Example"),
}


@pytest.mark.parametrize("feature", FEATURES)
def test_a_feature_is_held_to_the_limits(ai, feature):
    for _ in range(4):
        FEATURES[feature]()

    assert ai.ai_client.chat.completions.create.call_count == 2
    assert ai.ai_rate_limiter.today_tokens == 84


def test_an_answer_without_usage_is_charged_by_its_text():
    limiter = AIRateLimiter()

    assert limiter.record_response(_answer("four"), "prompt") == (6, 4)
    assert limiter.today_tokens == 10


def _config(url, key=None):
    return SimpleNamespace(AI_BASE_URL=url, AI_API_KEY=key, AI_MODEL="model")


@pytest.mark.parametrize("url", ["http://localhost:11434/v1", "http://192.168.0.2:11434/v1", "http://10.0.0.2/v1"])
def test_a_server_on_the_local_network_needs_no_key(url):
    assert is_configured(_config(url))
    with patch("comicarr.app.ai.client.OpenAI") as sync, patch("comicarr.app.ai.client.AsyncOpenAI"):
        client, _ = create_ai_clients(_config(url))
    assert client is sync.return_value
    assert sync.call_args.kwargs["api_key"]


def test_a_server_on_the_internet_needs_a_key():
    assert not is_configured(_config("https://ai.example.test/v1"))
    assert create_ai_clients(_config("https://ai.example.test/v1")) == (None, None)
    assert is_configured(_config("https://ai.example.test/v1", "key"))


def test_the_activity_says_which_actions_failed(monkeypatch):
    rows = [{"id": 1, "success": "true"}, {"id": 2, "success": "false"}]
    monkeypatch.setattr(ai_service.ai_queries, "get_activity", lambda *args: rows)

    assert [row["success"] for row in ai_service.get_activity()] == [True, False]
