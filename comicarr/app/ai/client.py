#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
AI client factory — creates OpenAI-compatible sync and async clients.

Validates configuration before constructing clients:
  - base URL must use http or https (https required for non-localhost)
  - API key must not be an undecrypted Fernet token (starts with gAAAAA)
"""

from urllib.parse import urlparse

from comicarr.app.core import logger


def _is_local(base_url):
    try:
        hostname = urlparse(base_url).hostname or ""
    except ValueError:
        return False
    return hostname in ("localhost", "127.0.0.1", "::1") or hostname.startswith(("192.168.", "10."))


def is_configured(config):
    """Whether the AI settings are enough to send a request: a server on the local network needs no key."""
    base_url = getattr(config, "AI_BASE_URL", None)
    return bool(
        base_url and getattr(config, "AI_MODEL", None) and (getattr(config, "AI_API_KEY", None) or _is_local(base_url))
    )


def create_ai_clients(config):
    """Return (sync_client, async_client) or (None, None) if not configured."""
    base_url = getattr(config, "AI_BASE_URL", None)
    # The client library wants some key; a server that needs none ignores it.
    api_key = getattr(config, "AI_API_KEY", None) or "no-key"

    if not is_configured(config):
        logger.fdebug("[AI-CLIENT] AI not configured — missing base_url, api_key, or model")
        return (None, None)

    try:
        parsed = urlparse(base_url)
    except Exception as e:
        logger.error("[AI-CLIENT] Invalid AI_BASE_URL: %s" % e)
        return (None, None)

    if parsed.scheme not in ("http", "https"):
        logger.error("[AI-CLIENT] AI_BASE_URL must use http or https, got: %s" % parsed.scheme)
        return (None, None)

    if parsed.scheme != "https" and not _is_local(base_url):
        logger.error("[AI-CLIENT] AI_BASE_URL requires https for non-local hosts: %s" % base_url)
        return (None, None)

    if api_key.startswith("gAAAAA"):
        logger.error("[AI-CLIENT] AI_API_KEY appears to be an undecrypted Fernet token — skipping")
        return (None, None)

    # Loading the library takes a second of CPU time, and every page asks whether AI is set up.
    from openai import AsyncOpenAI, OpenAI

    try:
        sync_client = OpenAI(base_url=base_url, api_key=api_key)
        async_client = AsyncOpenAI(base_url=base_url, api_key=api_key)
        logger.fdebug("[AI-CLIENT] Clients created for %s" % base_url)
        return (sync_client, async_client)
    except Exception as e:
        logger.error("[AI-CLIENT] Failed to create AI clients: %s" % e)
        return (None, None)
