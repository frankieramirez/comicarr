#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
System domain service — auth verification, config management, admin ops.

"""

import datetime
import hmac
import os
import platform
import re
import secrets
from collections import deque
from urllib.parse import urlsplit

from apscheduler.triggers.interval import IntervalTrigger

from comicarr.app.common import app_version
from comicarr.app.common.library_roots import import_folder_overlap
from comicarr.app.common.redaction import redact_sensitive_text
from comicarr.app.config import ini as config_ini
from comicarr.app.config.log_level import (
    ACCEPTED_FORMS,
    NAME_FOR_LEVEL,
    SOURCE_SETTINGS,
    parse_level,
    resolve_effective_log_level,
)
from comicarr.app.config.registry import (
    readable_keys,
    writable_keys,
)
from comicarr.app.config.setting_values import check_setting_values
from comicarr.app.core import db, job_history, lifecycle, logger, runtime
from comicarr.app.core.jobs import JOBS
from comicarr.app.core.security import LoginRateLimiter
from comicarr.app.core.tables import comics
from comicarr.app.core.workers import start_background_thread
from comicarr.app.search import prowlarr
from comicarr.app.search.provider_config import (
    SearchProvider,
    normalize_category_list,
    providers_from_config,
    safe_provider_host,
)
from comicarr.app.search.providers import effective_provider_plan
from comicarr.app.system import job_results, log_files

_rate_limiter = LoginRateLimiter()


def login_rate_limiter():
    """The login page's per-IP limiter. Failed MCP API keys count against it too."""
    return _rate_limiter


SETUP_PERSISTENCE_ERROR = "Failed to persist initial credentials"
CONFIG_PERSISTENCE_ERROR = "Failed to persist configuration"
IMP_FILE_OPTS_ERROR = "IMP_FILE_OPTS must be move, copy, hardlink, softlink, or empty to follow FILE_OPTS"
PROVIDER_CONFIG_PERSISTENCE_ERROR = "Failed to persist provider configuration"


# A download client's host and the secret Comicarr sends it. Pointing a client
# at a new server must come with its secret again, or a settings edit could
# send the stored one to a server the operator never vetted.
_CLIENT_SECRET_FOR_HOST = {
    "NZBGET_HOST": ("NZBGET_PASSWORD", "NZBGet password"),
    "QBITTORRENT_HOST": ("QBITTORRENT_PASSWORD", "qBittorrent password"),
    "DELUGE_HOST": ("DELUGE_PASSWORD", "Deluge password"),
    "TRANSMISSION_HOST": ("TRANSMISSION_PASSWORD", "Transmission password"),
}


_CONNECTION_KEY_PREFIXES = (
    "NZB_DOWNLOADER",
    "TORRENT_DOWNLOADER",
    "ENABLE_TORRENTS",
    "ENABLE_DDL",
    "SAB_",
    "NZBGET_",
    "QBITTORRENT_",
    "DELUGE_",
    "TRANSMISSION_",
    "RTORRENT_",
    "UTORRENT_",
    "BLACKHOLE_DIR",
    "LOCAL_WATCHDIR",
    "DDL_LOCATION",
    "NEWZNAB",
    "ENABLE_TORZNAB",
    "TORZNAB",
    "PROWLARR_",
    "ENABLE_PROWLARR",
)


def recheck_connections(ctx):
    """Forget the stored connection checks and run them again now.

    A stored check describes the old settings, so it goes first; then the
    connection job runs within seconds instead of within the hour. Saves that
    follow each other share that run. Until it answers, the dashboard says
    "not checked yet" rather than "ready", and only a real answer turns a
    client or indexer ready.
    """
    from comicarr.app.system import connections

    connections.reset()
    scheduler = getattr(ctx, "scheduler", None)
    try:
        job = scheduler.get_job(connections.JOB_ID) if scheduler is not None else None
        if job is not None and job.next_run_time is not None:
            delay = datetime.timedelta(seconds=connections.SAVES_PAUSE_SECONDS)
            job.modify(next_run_time=datetime.datetime.now(datetime.timezone.utc) + delay)
    except Exception as e:
        logger.warn("[CONNECTIONS] Could not queue a connection check after a settings change: %s" % e)


def _host_key(value):
    """A client host compared by scheme, host and port; Deluge's bare host:port counts too."""
    text = str(value or "").strip()
    if not text or text == "None":
        return None
    origin = _http_origin(text if "://" in text else "http://" + text)
    return origin or text.casefold()


def _secret_is_configured(value):
    """Return True when a config secret has a meaningful stored value."""
    return bool(value and value != "None")


def verify_login(ctx, username, password, ip):
    """Verify login credentials with rate limiting and bcrypt migration.

    Returns dict with 'success' key and optional 'error' or 'username'.
    """
    from comicarr.app.core import encrypted

    if _rate_limiter.is_locked_out(ip):
        logger.info("[AUTH] Login attempt blocked (rate limited) from IP: %s" % ip)
        return {"success": False, "error": "Incorrect username or password."}

    forms_user = getattr(ctx.config, "HTTP_USERNAME", None) if ctx.config else None
    forms_pass = getattr(ctx.config, "HTTP_PASSWORD", None) if ctx.config else None

    if not forms_user or not forms_pass:
        return {"success": False, "error": "Authentication not configured"}

    if not hmac.compare_digest(username, forms_user):
        _rate_limiter.record_failure(ip)
        logger.info("[AUTH-AUDIT] Failed login attempt — invalid username from IP: %s" % ip)
        return {"success": False, "error": "Incorrect username or password."}

    if forms_pass.startswith("$2b$") or forms_pass.startswith("$2a$"):
        if encrypted.verify_password(password, forms_pass):
            _rate_limiter.record_success(ip)
            logger.info("[AUTH-AUDIT] Successful login for user '%s' from IP: %s" % (username, ip))
            return {"success": True, "username": username}
        else:
            _rate_limiter.record_failure(ip)
            logger.info("[AUTH-AUDIT] Failed login — wrong password for '%s' from IP: %s" % (username, ip))
            return {"success": False, "error": "Incorrect username or password."}
    elif forms_pass.startswith("^~$z$"):
        edc = encrypted.Encryptor(forms_pass, logon=True)
        ed_chk = edc.decrypt_it()
        if ed_chk["status"] is True and ed_chk["password"] == password:
            _migrate_password(ctx, password)
            _rate_limiter.record_success(ip)
            logger.info("[AUTH-AUDIT] Successful login for user '%s' from IP: %s" % (username, ip))
            return {"success": True, "username": username}
        else:
            _rate_limiter.record_failure(ip)
            return {"success": False, "error": "Incorrect username or password."}
    else:
        if password == forms_pass:
            _migrate_password(ctx, password)
            _rate_limiter.record_success(ip)
            logger.info("[AUTH-AUDIT] Successful login for user '%s' from IP: %s" % (username, ip))
            return {"success": True, "username": username}
        else:
            _rate_limiter.record_failure(ip)
            return {"success": False, "error": "Incorrect username or password."}


def _migrate_password(ctx, plaintext_password):
    """Auto-migrate password to bcrypt hash."""
    from comicarr.app.core import encrypted

    new_hash = encrypted.hash_password(plaintext_password)
    if ctx.config and ctx.config.apply_transaction({"http_password": new_hash}, configure=False):
        logger.info("[AUTH] Password migrated to bcrypt")
    else:
        logger.error("[AUTH] Failed to persist bcrypt password migration")


def announce_setup_token(setup_token):
    """Announce the first-run setup token, including stdout at level 0."""
    messages = [
        "[SETUP] *** First-run setup required ***",
        "[SETUP] Setup token: %s" % setup_token,
        "[SETUP] Provide this token when setting up credentials via the web interface.",
    ]

    for message in messages:
        logger.info(message, extra=logger.SHOW_SECRET)

    if logger.current_log_level() == 0:
        for message in messages:
            print(message, flush=True)


def initial_setup(ctx, username, password, setup_token):
    """Handle first-run credential setup."""
    from comicarr.app.core import encrypted
    from comicarr.app.core.runtime import set_runtime_field

    if getattr(ctx.config, "HTTP_USERNAME", None) and getattr(ctx.config, "HTTP_PASSWORD", None):
        return {"success": False, "error": "Credentials already configured"}

    if ctx.setup_token is not None:
        if not setup_token or not hmac.compare_digest(setup_token, ctx.setup_token):
            return {"success": False, "error": "Invalid setup token. Check the server console log."}

    if not username or not password:
        return {"success": False, "error": "Username and password required"}

    if len(password) < 8:
        return {"success": False, "error": "Password must be at least 8 characters"}

    try:
        hashed_password = encrypted.hash_password(password)
        persisted = ctx.config.apply_transaction(
            {
                "http_username": username,
                "http_password": hashed_password,
                "authentication": 2,
            }
        )
    except Exception as e:
        logger.error("[AUTH-SETUP] Failed to persist initial credentials: %s" % e)
        persisted = False

    if not persisted:
        return {"success": False, "error": SETUP_PERSISTENCE_ERROR}

    logger.info("[AUTH-SETUP] Initial credentials configured for user: %s" % username)

    set_runtime_field(ctx, "setup_token", None)

    # The new credentials are live in ctx.config and the setup gate opens as
    # soon as the token clears, so sign-in works now. No restart: nothing ever
    # sent one, so asking for it left the setup page waiting for downtime that
    # never came, and parked a "restart" intent that turned the next SIGTERM
    # (docker stop) into a re-exec until the stop timeout killed it (#1352).
    return {"success": True, "username": username, "needs_restart": False}


_READABLE_KEYS = sorted(readable_keys())


def get_safe_config(ctx):
    """Return configuration as a safe dict (no passwords/keys)."""
    if not ctx.config:
        return {}

    safe_keys = _READABLE_KEYS
    result = {}
    for key in safe_keys:
        val = getattr(ctx.config, key, None)
        if val is not None:
            result[key] = val
    for host_key in ("SAB_HOST", "PROWLARR_HOST", *_CLIENT_SECRET_FOR_HOST):
        if host_key in result:
            result[host_key] = safe_provider_host(result[host_key])
    # The mirror order is a list at runtime and comma-separated text on the wire.
    order = result.pop("DDL_PRIORITY_ORDER", None)
    if isinstance(order, list) and all(isinstance(mirror, str) for mirror in order):
        result["DDL_PRIORITY_ORDER"] = ", ".join(order)

    secret_indicators = {
        "api_key_set": "API_KEY",
        "comicvine_api_set": "COMICVINE_API",
        "ai_api_key_set": "AI_API_KEY",
        "metron_password_set": "METRON_PASSWORD",
        "mal_client_id_set": "MAL_CLIENT_ID",
        "pixeldrain_api_key_set": "PIXELDRAIN_API_KEY",
        "prowl_keys_set": "PROWL_KEYS",
        "slack_webhook_url_set": "SLACK_WEBHOOK_URL",
        "mattermost_webhook_url_set": "MATTERMOST_WEBHOOK_URL",
        "discord_webhook_url_set": "DISCORD_WEBHOOK_URL",
        "sab_apikey_set": "SAB_APIKEY",
        "prowlarr_apikey_set": "PROWLARR_APIKEY",
        "nzbget_password_set": "NZBGET_PASSWORD",
        "qbittorrent_password_set": "QBITTORRENT_PASSWORD",
        "deluge_password_set": "DELUGE_PASSWORD",
        "transmission_password_set": "TRANSMISSION_PASSWORD",
    }
    for output_key, config_key in secret_indicators.items():
        result[output_key] = _secret_is_configured(getattr(ctx.config, config_key, None))

    nzb_labels = {0: "SABnzbd", 1: "NZBGet", 2: "Blackhole", 3: "Disabled"}
    torrent_labels = {0: "Watchfolder", 1: "uTorrent", 2: "rTorrent", 3: "Transmission", 4: "Deluge", 5: "qBittorrent"}
    nzb_val = getattr(ctx.config, "NZB_DOWNLOADER", None)
    torrent_val = getattr(ctx.config, "TORRENT_DOWNLOADER", None)
    if nzb_val is not None:
        result["nzb_downloader_label"] = nzb_labels.get(nzb_val, "None")
    if torrent_val is not None:
        result["torrent_downloader_label"] = torrent_labels.get(torrent_val, "None")

    result = {k.lower(): v for k, v in result.items()}
    version = app_version.get_release_version()
    if version:
        result["version"] = version
    result["newznab"] = _safe_provider_projection(ctx.config, "newznab")
    result["torznab"] = _safe_provider_projection(ctx.config, "torznab")
    # Settings and About print where this install keeps its files; without
    # these the UI fell back to a Docker-shaped "/config/config.ini".
    config_file = getattr(ctx.config, "_config_file", None) or runtime.current().config_file
    if isinstance(config_file, (str, os.PathLike)):
        result["config_path"] = str(config_file)
    data_dir = getattr(ctx, "data_dir", None)
    if isinstance(data_dir, (str, os.PathLike)):
        result["data_dir"] = str(data_dir)
    result["python_version"] = platform.python_version()
    return result


def _http_origin(value):
    """Return a normalized HTTP origin for binding a stored credential."""
    try:
        parsed = urlsplit(str(value or ""))
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname.lower() if parsed.hostname else None
        if scheme not in {"http", "https"} or not hostname:
            return None
        port = parsed.port
    except (TypeError, ValueError):
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, hostname, port


def _safe_provider_projection(config, provider_type):
    """Build the credential-free provider projection returned by the API."""
    enabled_key = "NEWZNAB" if provider_type == "newznab" else "ENABLE_TORZNAB"
    rows = []
    for provider in providers_from_config(config, provider_type):
        row = {
            "name": provider.name,
            "host": safe_provider_host(provider.host),
            "verify": provider.verify,
            "categories": ",".join(provider.categories),
            "enabled": provider.enabled,
            "api_key_set": _secret_is_configured(provider.api_key),
        }
        if provider_type == "newznab":
            row["rss_uid"] = provider.rss_uid
        if provider.id is not None:
            row["id"] = provider.id
        rows.append(row)
    return {"enabled": bool(getattr(config, enabled_key, False)), "providers": rows}


def get_provider_config(ctx):
    """Return credential-free Newznab and Torznab settings for the UI."""
    if not ctx.config:
        return {"newznab": {"enabled": False, "providers": []}, "torznab": {"enabled": False, "providers": []}}
    return {
        "newznab": _safe_provider_projection(ctx.config, "newznab"),
        "torznab": _safe_provider_projection(ctx.config, "torznab"),
    }


def get_provider_order(ctx):
    """Return the enabled Search providers in the order search uses them (#1117).

    Names, kinds and routes only: no host, key or category ever leaves here.
    """
    if not ctx.config:
        return {"providers": []}
    return {
        "providers": [
            {"name": candidate.name, "kind": candidate.kind, "route": candidate.route}
            for candidate in effective_provider_plan(ctx.config)
        ]
    }


def update_provider_order(ctx, body):
    """Save a new global Search provider order (#1117).

    ``body["order"]`` must list every enabled provider exactly once, by name.
    The new order applies from the next search; a Series with its own provider
    order keeps using that.
    """
    if not ctx.config:
        return {"success": False, "error": "Config not loaded"}
    order = body.get("order") if isinstance(body, dict) else None
    if not isinstance(order, list) or not all(isinstance(name, str) for name in order):
        return {"success": False, "error": "Send the provider order as a list of names"}
    canonical = {candidate.name.casefold(): candidate.name for candidate in effective_provider_plan(ctx.config)}
    requested = [name.strip().casefold() for name in order]
    if len(requested) != len(set(requested)) or set(requested) != set(canonical):
        return {"success": False, "error": "The order must list each enabled Search provider exactly once"}
    names = [canonical[name] for name in requested]
    for name in names:
        if "," in name:
            return {
                "success": False,
                "error": 'Rename "%s" under Search first: a provider name in the order cannot contain a comma' % name,
            }
    try:
        persisted = ctx.config.save_provider_order(names)
    except Exception as e:
        logger.error("[PROVIDERS] Failed to persist provider order: %s" % type(e).__name__)
        persisted = False
    if persisted is False:
        return {"success": False, "error": PROVIDER_CONFIG_PERSISTENCE_ERROR}
    logger.info("[PROVIDERS] Search provider order is now: %s" % ", ".join(names))
    return {"success": True, **get_provider_order(ctx)}


WRITABLE_CONFIG_KEYS = writable_keys()


def _validate_library_folder(ctx, value):
    """Refuse a new library folder the server cannot use.

    Settings is now where a fresh install chooses it, so a typo should fail
    here rather than at the first download. An unchanged value is left alone:
    saving another setting must not trip over a folder that went missing.
    """
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return "Library folder cannot be empty"
    if not isinstance(value, str):
        return "Library folder must be a path"
    path = value.strip()
    if path == (getattr(ctx.config, "DESTINATION_DIR", None) or ""):
        return None
    if not os.path.isabs(path):
        return "Library folder must be a full path, such as /comics"
    if not os.path.isdir(path):
        return "Library folder %s does not exist on the server" % path
    return None


# Folders Settings can change besides the library folder. Each may be left
# blank; a new value must be a full path to a folder that already exists.
_OPTIONAL_FOLDER_LABELS = {
    "COMIC_DIR": "Comic folder to scan",
    "MANGA_DIR": "Manga folder to scan",
    "MANGA_DESTINATION_DIR": "Manga library folder",
    "IMPORT_DIR": "Import folder",
    "CHECK_FOLDER": "Completed downloads folder",
}


def _validate_optional_folder(ctx, key, value):
    """Return (normalized value, error) for an optional folder setting."""
    label = _OPTIONAL_FOLDER_LABELS[key]
    if value is None:
        return "", None
    if not isinstance(value, str):
        return None, "%s must be a path" % label
    path = value.strip()
    if path == "" or path == (getattr(ctx.config, key, None) or ""):
        return path, None
    if not os.path.isabs(path):
        return None, "%s must be a full path, such as /comics" % label
    if not os.path.isdir(path):
        return None, "%s %s does not exist on the server" % (label, path)
    return path, None


def update_config(ctx, key_values):
    """Update configuration key-values and trigger scheduler reconfiguration."""
    from comicarr.app.config.ini import config_transaction_lock

    if not ctx.config:
        return {"success": False, "error": "Config not loaded"}

    key_values = {k.upper(): v for k, v in key_values.items()}

    rejected = [k for k in key_values if k not in WRITABLE_CONFIG_KEYS]
    if rejected:
        logger.info("[CONFIG] Rejected non-writable keys: %s" % rejected)
    filtered = {k: v for k, v in key_values.items() if k in WRITABLE_CONFIG_KEYS}
    if not filtered:
        return {"success": False, "error": "No valid config keys provided"}

    level_notices = []
    if "LOG_LEVEL" in filtered:
        level, level_notices = parse_level(filtered["LOG_LEVEL"], SOURCE_SETTINGS)
        if level is None:
            return {
                "success": False,
                "error": "LOG_LEVEL must be %s" % ACCEPTED_FORMS,
            }
        filtered["LOG_LEVEL"] = level

    refusal = check_setting_values(ctx.config, filtered)
    if refusal:
        return refusal

    if "NZB_DOWNLOADER" in filtered:
        nzb_downloader = filtered["NZB_DOWNLOADER"]
        if isinstance(nzb_downloader, bool) or not isinstance(nzb_downloader, int) or not 0 <= nzb_downloader <= 3:
            return {"success": False, "error": "NZB_DOWNLOADER must be an integer between 0 and 3"}

    if "TORRENT_DOWNLOADER" in filtered:
        torrent_downloader = filtered["TORRENT_DOWNLOADER"]
        if (
            isinstance(torrent_downloader, bool)
            or not isinstance(torrent_downloader, int)
            or not 0 <= torrent_downloader <= 5
        ):
            return {"success": False, "error": "TORRENT_DOWNLOADER must be an integer between 0 and 5"}

    for host_key, (secret_key, secret_label) in _CLIENT_SECRET_FOR_HOST.items():
        if host_key not in filtered:
            continue
        if _host_key(filtered[host_key]) == _host_key(getattr(ctx.config, host_key, None)):
            continue
        if _secret_is_configured(getattr(ctx.config, secret_key, None)) and not _secret_is_configured(
            filtered.get(secret_key)
        ):
            return {"success": False, "error": "%s is required when changing the server" % secret_label}

    if "IMP_FILE_OPTS" in filtered:
        import_mode = filtered["IMP_FILE_OPTS"]
        if import_mode is None:
            import_mode = ""
        if not isinstance(import_mode, str):
            return {"success": False, "error": IMP_FILE_OPTS_ERROR}
        import_mode = import_mode.strip().casefold()
        if import_mode == "none":
            import_mode = ""
        if import_mode not in ("", "move", "copy", "hardlink", "softlink"):
            return {"success": False, "error": IMP_FILE_OPTS_ERROR}
        filtered["IMP_FILE_OPTS"] = import_mode

    if "DESTINATION_DIR" in filtered:
        library_error = _validate_library_folder(ctx, filtered["DESTINATION_DIR"])
        if library_error:
            return {"success": False, "error": library_error}

    for folder_key in _OPTIONAL_FOLDER_LABELS:
        if folder_key not in filtered:
            continue
        folder, folder_error = _validate_optional_folder(ctx, folder_key, filtered[folder_key])
        if folder_error:
            return {"success": False, "error": folder_error}
        filtered[folder_key] = folder

    overlap = import_folder_overlap(ctx.config, filtered)
    if overlap:
        return {
            "success": False,
            "error": "Import folder cannot be inside, or contain, %s" % overlap,
        }

    if "SAB_HOST" in filtered:
        new_origin = _http_origin(filtered["SAB_HOST"])
        if new_origin is None:
            return {"success": False, "error": "SABnzbd server must be a valid HTTP or HTTPS URL"}
        old_origin = _http_origin(getattr(ctx.config, "SAB_HOST", None))
        stored_key = getattr(ctx.config, "SAB_APIKEY", None)
        replacement_key = filtered.get("SAB_APIKEY")
        if (
            old_origin != new_origin
            and _secret_is_configured(stored_key)
            and not _secret_is_configured(replacement_key)
        ):
            return {
                "success": False,
                "error": "SABnzbd API key is required when changing the server origin",
            }

    prowlarr_error = _validate_prowlarr_update(ctx, filtered)
    if prowlarr_error:
        return {"success": False, "error": prowlarr_error}

    interval_changed = not _JOB_CONFIG_KEYS.isdisjoint(filtered)

    with config_transaction_lock():
        switches_before = _job_switches(ctx.config)
        ai_before = _setting_values(ctx.config, _AI_KEYS)
        metron_before = _setting_values(ctx.config, _METRON_KEYS)
        try:
            persisted = ctx.config.apply_transaction(filtered)
        except Exception as e:
            logger.error("[CONFIG] Failed to persist configuration update: %s" % e)
            persisted = False

        if not persisted:
            return {"success": False, "error": CONFIG_PERSISTENCE_ERROR}

        runtime.current().config = ctx.config
        switched = [job_id for job_id, value in _job_switches(ctx.config).items() if value != switches_before[job_id]]

        if "LOG_LEVEL" in filtered:
            _apply_log_level_now(filtered["LOG_LEVEL"])

        # Under the lock, so that a client is never made from half of another save.
        if _setting_values(ctx.config, _AI_KEYS) != ai_before:
            _apply_ai_settings(ctx)
        if _setting_values(ctx.config, _METRON_KEYS) != metron_before:
            _apply_metron_settings(ctx)

    if interval_changed:
        _reconfigure_schedulers(ctx)

    _apply_job_switches(ctx, switched)

    if any(k.startswith(_CONNECTION_KEY_PREFIXES) for k in filtered):
        recheck_connections(ctx)

    for notice in level_notices:
        logger.warn("[CONFIG] %s" % notice)

    return {"success": True}


_AI_KEYS = tuple(sorted(key for key in WRITABLE_CONFIG_KEYS if key.startswith("AI_")))
_METRON_KEYS = ("USE_METRON_SEARCH", "METRON_USERNAME", "METRON_PASSWORD")


def _setting_values(config, keys):
    return [getattr(config, key, None) for key in keys]


def _apply_ai_settings(ctx):
    """Use the saved AI settings from the next request on. Never raises: the save is already done."""
    try:
        runtime.refresh_ai_clients(ctx)
    except Exception as e:
        logger.error("[CONFIG] Saved the AI settings but could not apply them until restart: %s" % type(e).__name__)


def _apply_metron_settings(ctx):
    """Use the saved Metron login and switch from the next request on. Never raises, for the same reason."""
    from comicarr.app.metadata import metron
    from comicarr.app.weekly import metron_source

    try:
        metron_source.forget_client()
        # Switched off, the client stays for results that are still on screen. Searches read the switch.
        if ctx.config.USE_METRON_SEARCH or ctx.metron_api is not None:
            ctx.metron_api = metron.initialize_metron_api()
    except Exception as e:
        logger.error("[CONFIG] Saved the Metron settings but could not apply them until restart: %s" % type(e).__name__)


def _apply_log_level_now(level):
    """Make a saved log level take effect immediately, without a restart.

    The point of raising verbosity is to catch a problem *while it is
    happening* (#610); a dial that waits for a restart destroys the state the
    operator was trying to capture. `logger.configure_log_level` has always
    done the live reconfigure — until now its only caller was maintenance
    mode, so the settings key was writable, invisible, and inert until startup.

    Persisting comes first and stays committed even if this fails: a level that
    survives the restart but is not yet live is a far smaller failure than a
    live level the next start forgets. Rebuilding the handlers can fail on a
    log directory that has become unwritable, and that is not a reason to
    report the save itself as failed.
    """
    try:
        logger.configure_log_level(level)
    except Exception as e:
        logger.error("[CONFIG] Saved log level %s but could not apply it until restart: %s" % (level, e))


def regenerate_api_key(ctx, username, ip):
    """Regenerate and persist the full API key."""

    if not ctx.config:
        return {"success": False, "error": "Config not loaded"}

    new_api_key = secrets.token_hex(16)
    try:
        if ctx.config.apply_transaction({"api_key": new_api_key}) is False:
            raise OSError("config write failed")
    except Exception as e:
        logger.error("[API-KEY] Failed to persist regenerated API key: %s" % e)
        return {"success": False, "error": "Failed to persist new API key"}

    runtime.current().config = ctx.config

    logger.info("[AUTH-AUDIT] API key regenerated by user '%s' from IP: %s" % (username, ip))

    return {"success": True, "api_key": new_api_key}


_PROWLARR_PROVIDER_NAMES = {prowlarr.PROWLARR_NAME.casefold(), prowlarr.PROWLARR_USENET_NAME.casefold()}


def _provider_named_prowlarr(config):
    """The Newznab or Torznab indexer whose name clashes with Prowlarr search, if any."""
    for kind in ("newznab", "torznab"):
        for record in providers_from_config(config, kind):
            if str(record.name or "").strip().casefold() in _PROWLARR_PROVIDER_NAMES:
                return record
    return None


def _validate_prowlarr_update(ctx, filtered):
    """Check a settings update that touches the Prowlarr connection."""
    if "PROWLARR_HOST" in filtered:
        host = filtered["PROWLARR_HOST"]
        if host in (None, ""):
            filtered["PROWLARR_HOST"] = ""
        else:
            if _http_origin(host) is None:
                return "Prowlarr URL must be a valid HTTP or HTTPS URL"
            if host == safe_provider_host(getattr(ctx.config, "PROWLARR_HOST", None)):
                filtered["PROWLARR_HOST"] = getattr(ctx.config, "PROWLARR_HOST", None)
            if (
                _http_origin(host) != _http_origin(getattr(ctx.config, "PROWLARR_HOST", None))
                and _secret_is_configured(getattr(ctx.config, "PROWLARR_APIKEY", None))
                and not _secret_is_configured(filtered.get("PROWLARR_APIKEY"))
            ):
                return "Prowlarr API key is required when changing the server origin"
    if "PROWLARR_CATEGORIES" in filtered:
        filtered["PROWLARR_CATEGORIES"] = ",".join(prowlarr.categories(filtered["PROWLARR_CATEGORIES"]))
    clash = _provider_named_prowlarr(ctx.config)
    turning_on = filtered.get("ENABLE_PROWLARR") is True or filtered.get("PROWLARR_USENET") is True
    if turning_on and clash is not None:
        return 'Rename the indexer named "%s" under Search before turning on Prowlarr search' % clash.name
    return None


def check_prowlarr_connection(ctx, body):
    """Test a Prowlarr URL and API key, falling back to the stored key."""
    body = body if isinstance(body, dict) else {}
    stored_host = getattr(ctx.config, "PROWLARR_HOST", None) if ctx.config else None
    host = str(body.get("host") or "").strip() or stored_host
    if host == safe_provider_host(stored_host):
        host = stored_host
    api_key = str(body.get("api_key") or "").strip()
    if not api_key and ctx.config and _http_origin(host) == _http_origin(stored_host):
        api_key = getattr(ctx.config, "PROWLARR_APIKEY", None) or ""
    if _http_origin(host) is None:
        return {"success": False, "error": "Prowlarr URL must be a valid HTTP or HTTPS URL"}
    verify = body.get("verify")
    if not isinstance(verify, bool):
        verify = bool(getattr(ctx.config, "PROWLARR_VERIFY", True)) if ctx.config else True
    result = prowlarr.check_connection(host, api_key, verify=verify)
    if not result.get("success"):
        result["error"] = redact_sensitive_text(result.get("error"), secrets=(api_key,))
    return result


def update_providers(ctx, provider_data):
    """Update Newznab/Torznab provider configuration.

    Object-payload ``verify`` and ``enabled`` — on each provider row and the
    top-level enablement flag — must be JSON booleans when present. Non-boolean
    values are rejected so a string like ``"false"`` cannot silently enable a
    provider.

    ``changed_ids`` names the saved indexers that the sender edited or removed.
    Any other stays as it is stored: Prowlarr or another tab may have added,
    changed or removed it since the sender read the list. Without it the list is
    replaced.
    """

    if not ctx.config:
        return {"success": False, "error": "Config not loaded"}

    if not isinstance(provider_data, dict):
        return {"success": False, "error": "Invalid provider payload"}

    provider_type = provider_data.get("type")
    providers = provider_data.get("providers", [])
    object_payload = any(isinstance(row, dict) for row in providers) if isinstance(providers, list) else False

    if provider_type not in ("newznab", "torznab"):
        return {"success": False, "error": "Invalid provider type"}
    if not isinstance(providers, list):
        return {"success": False, "error": "Invalid provider list"}
    if "enabled" in provider_data and not isinstance(provider_data["enabled"], bool):
        return {"success": False, "error": "Provider enabled must be a boolean"}

    config_key = "EXTRA_NEWZNABS" if provider_type == "newznab" else "EXTRA_TORZNABS"
    if prowlarr.configured(ctx.config):
        for row in providers:
            name = str(row.get("name") or "").strip() if isinstance(row, dict) else ""
            if name.casefold() in _PROWLARR_PROVIDER_NAMES:
                return {
                    "success": False,
                    "error": '"%s" is the name of Prowlarr search; choose another indexer name' % name,
                }
    changed_ids = provider_data.get("changed_ids")
    changed_ids = {str(changed) for changed in changed_ids} if isinstance(changed_ids, list) else None
    existing = providers_from_config(ctx.config, provider_type)
    if object_payload:
        by_id = {str(record.id): record for record in existing if record.id is not None}
        by_identity = {(record.name, safe_provider_host(record.host)): record for record in existing}
        normalized = []
        for row in providers:
            if not isinstance(row, dict):
                return {"success": False, "error": "Invalid provider configuration"}
            if "enabled" in row and not isinstance(row["enabled"], bool):
                return {"success": False, "error": "Provider enabled must be a boolean"}
            if "verify" in row and not isinstance(row["verify"], bool):
                return {"success": False, "error": "Provider verify must be a boolean"}
            if changed_ids is not None and row.get("id") is not None and str(row["id"]) not in changed_ids:
                if str(row["id"]) in by_id:
                    normalized.append(list(by_id[str(row["id"])].to_entry()))
                continue
            old = by_id.get(str(row.get("id"))) or by_identity.get(
                (str(row.get("name") or ""), safe_provider_host(row.get("host")))
            )
            credential = row.get("api_key", row.get("apikey"))
            if changed_ids is not None and old is None and row.get("id") is not None and credential in (None, ""):
                # Removed since it was read, and its key with it.
                continue
            host = str(row.get("host") or "")
            new_origin = _http_origin(host)
            if new_origin is None:
                return {"success": False, "error": "Provider URL must use HTTP or HTTPS"}
            if credential in (None, "") and old is not None and _secret_is_configured(old.api_key):
                if _http_origin(old.host) != new_origin:
                    return {
                        "success": False,
                        "error": "A new API key is required when changing a provider origin",
                    }
                credential = old.api_key
            if old is not None and host == safe_provider_host(old.host):
                host = old.host
            rss_uid = None
            if provider_type == "newznab":
                rss_uid = row.get("rss_uid")
                if rss_uid in (None, ""):
                    rss_uid = old.rss_uid if old is not None else None
            provider_id = row.get("id") if row.get("id") is not None else (old.id if old is not None else None)
            record = SearchProvider(
                kind=provider_type,
                name=row.get("name", ""),
                host=host,
                verify=bool(row.get("verify")),
                api_key=credential or "",
                categories=tuple(normalize_category_list(row.get("categories"))),
                enabled=bool(row.get("enabled")),
                rss_uid=rss_uid,
                id=provider_id,
            )
            normalized.append(list(record.to_entry()))
        providers = normalized
    if changed_ids is not None:
        listed = changed_ids | {str(entry[6]) for entry in providers if len(entry) > 6}
        providers = providers + [
            list(record.to_entry()) for record in existing if record.id is not None and str(record.id) not in listed
        ]
    try:
        ctx.config.validate_provider_extra_value(config_key, providers)
    except (TypeError, ValueError):
        return {"success": False, "error": "Invalid provider configuration"}
    values = {config_key: providers}
    if "enabled" in provider_data:
        enabled_key = "NEWZNAB" if provider_type == "newznab" else "ENABLE_TORZNAB"
        values[enabled_key] = provider_data["enabled"]
    try:
        persisted = ctx.config.apply_transaction(values, configure=False)
    except Exception as e:
        logger.error("[PROVIDERS] Failed to persist provider configuration: %s" % type(e).__name__)
        persisted = False

    if persisted is False:
        return {"success": False, "error": PROVIDER_CONFIG_PERSISTENCE_ERROR}

    recheck_connections(ctx)
    result = {"success": True}
    if object_payload:
        result.update(_safe_provider_projection(ctx.config, provider_type))
    return result


def check_indexer_connection(ctx, body):
    """Test one Newznab or Torznab indexer from Settings, saved or not.

    A blank API key uses the stored key of the saved indexer with the same id,
    but only while the URL still points at the same server, so a stored key is
    never sent somewhere new.
    """
    from comicarr.app.system import connections

    body = body if isinstance(body, dict) else {}
    kind = body.get("type")
    if kind not in ("newznab", "torznab"):
        return {"success": False, "error": "Invalid provider type"}
    old = None
    if ctx.config is not None and body.get("id") is not None:
        old = next(
            (p for p in providers_from_config(ctx.config, kind) if str(p.id) == str(body.get("id"))),
            None,
        )
    host = str(body.get("host") or "").strip()
    if old is not None and host == safe_provider_host(old.host):
        host = old.host
    if _http_origin(host) is None:
        return {"success": False, "error": "Indexer URL must be a valid HTTP or HTTPS URL"}
    api_key = str(body.get("api_key") or "").strip()
    if not api_key and old is not None and _http_origin(old.host) == _http_origin(host):
        api_key = old.api_key or ""
    if not api_key:
        return {"success": False, "error": "Enter the indexer API key to test it"}
    verify = body.get("verify")
    if not isinstance(verify, bool):
        verify = True
    return connections.check_indexer(kind, host, api_key, verify=verify, name=body.get("name"))


# Saving one of these changes when a scheduled job runs, or whether it runs at all.
_JOB_CONFIG_KEYS = {key for spec in JOBS.values() for key in (spec.interval_key, spec.gate_key) if key}

_INTERVAL_PARKED_JOBS = set()


def _job_may_run(ctx, job_id):
    """Whether job_id is allowed to run at all, mirroring lifecycle.start()'s gates.

    These are the conditions that have nothing to do with the interval, so they
    still hold for a job this module parked itself.
    """
    if getattr(ctx, "acquisition_workers_blocked", False):
        return False

    required_key = JOBS[job_id].gate_key
    if required_key and not getattr(ctx.config, required_key, None):
        return False

    return True


def _job_switches(config):
    """The value of each setting that turns a job off while it is empty, by job id."""
    return {job_id: getattr(config, key, None) or None for job_id, key in job_history.SWITCHES.items()}


def _apply_job_switches(ctx, job_ids):
    """Run or pause the jobs whose switch a save changed. A start reads the switch only once.

    Never raises, for the same reason as _reconfigure_schedulers.
    """
    scheduler = getattr(ctx, "scheduler", None)
    if scheduler is None:
        return

    for job_id in job_ids:
        try:
            job = scheduler.get_job(job_id)
            if job is None:
                continue
            if not getattr(ctx.config, job_history.SWITCHES[job_id], None):
                job.pause()
            elif _job_may_run(ctx, job_id) and job_id not in _INTERVAL_PARKED_JOBS:
                job.modify(next_run_time=datetime.datetime.now(datetime.timezone.utc))
        except Exception as e:
            logger.error("[SYSTEM] Could not switch %s: %s" % (JOBS[job_id].name, e))


def _reconfigure_schedulers(ctx):
    """Apply changed intervals to the running scheduler.

    Returns the job ids that were rescheduled. Never raises: the durable config
    write has already happened by the time this runs, so a scheduler failure
    must not turn a successful save into a failed response.
    """
    scheduler = getattr(ctx, "scheduler", None)
    if scheduler is None or not ctx.config:
        return ()

    now = datetime.datetime.now(datetime.timezone.utc)
    rescheduled = []
    for job_id, spec in JOBS.items():
        config_key = spec.interval_key
        if config_key is None:
            continue
        try:
            minutes = int(getattr(ctx.config, config_key, None))
        except (TypeError, ValueError):
            logger.error(
                "[SYSTEM] Could not reschedule %s: %s is not a usable interval (%r)"
                % (job_id, config_key, getattr(ctx.config, config_key, None))
            )
            continue

        try:
            job = scheduler.get_job(job_id)
            if job is None:
                continue
            if minutes <= 0:
                scheduler.pause_job(job_id)
                _INTERVAL_PARKED_JOBS.add(job_id)
                continue

            trigger = IntervalTrigger(minutes=minutes, timezone="UTC")
            pending = job.next_run_time
            if pending is None:
                # Only its interval or its empty setting pauses a job with a gate, perhaps at the start.
                if (spec.gate_key or job_id in _INTERVAL_PARKED_JOBS) and _job_may_run(ctx, job_id):
                    job.modify(trigger=trigger, next_run_time=now + datetime.timedelta(minutes=minutes))
                    _INTERVAL_PARKED_JOBS.discard(job_id)
                else:
                    job.modify(trigger=trigger)
            else:
                _INTERVAL_PARKED_JOBS.discard(job_id)
                job.modify(
                    trigger=trigger,
                    next_run_time=min(pending, now + datetime.timedelta(minutes=minutes)),
                )
            rescheduled.append(job_id)
        except Exception as e:
            logger.error("[SYSTEM] Could not reschedule %s: %s" % (job_id, e))

    if rescheduled:
        logger.fdebug("[SYSTEM] Rescheduled jobs after config change: %s" % ", ".join(rescheduled))
    return tuple(rescheduled)


def get_version_info(ctx):
    """Return version information.

    Update availability is Changesets semver (``update_state``), not commit lag.
    ``release_version`` is the local release line; ``current_version`` remains
    the install/build identity (often a SHA).
    """
    update_state = getattr(ctx, "update_state", None) or "unknown"
    update_reason = getattr(ctx, "update_reason", None)
    if update_state != "unknown":
        update_reason = None
    elif update_reason is None:
        update_reason = "never_checked"
    from comicarr.app.system.whats_new import resolve_pending_whats_new

    pending_whats_new = resolve_pending_whats_new(ctx)

    return {
        "current_version": ctx.current_version,
        "current_version_name": ctx.current_version_name,
        "current_release_name": ctx.current_release_name,
        "latest_version": ctx.latest_version,
        "release_version": app_version.get_release_version(),
        "update_state": update_state,
        "update_reason": update_reason,
        "install_type": ctx.install_type,
        "current_branch": ctx.current_branch,
        "build": get_build_identity(ctx),
        "pending_whats_new": pending_whats_new,
    }


def get_release_notes(ctx, after, through):
    """Return structured release-note sections for ``(after, through]``.

    Mechanical transform of local CHANGELOG.md (and optional cached remote
    body when the operator is behind). See ``comicarr.app.system.changelog_notes``.
    """
    from comicarr.app.system.changelog_notes import get_release_notes as _get_notes

    return _get_notes(ctx, after=after, through=through)


def dismiss_whats_new(ctx):
    """Acknowledge What's New — write LAST_SEEN_VERSION = current."""
    from comicarr.app.system.whats_new import dismiss_whats_new as _dismiss

    return _dismiss(ctx)


def get_whats_new_archive(ctx):
    """Settings → About archive: floored/padded sections + pending range."""
    from comicarr.app.system.whats_new import get_archive_notes

    return get_archive_notes(ctx)


def force_version_check(ctx):
    """Run one release check, ignoring the automatic-check switch.

    ``CHECK_GITHUB`` off means no unsolicited traffic, not "refuse when asked".
    Auth is the caller's responsibility (router uses require_session).
    """
    from comicarr.app.system import versioncheckit

    runner = versioncheckit.CheckVersion()
    check_result = runner.run(scheduled_job=False) or {}
    info = get_version_info(ctx)
    message = check_result.get("message")
    if message:
        info = {**info, "message": message}
    return info


def get_build_identity(ctx):
    """Return deploy identity without treating runtime fallbacks as verified."""
    declared_build_id = (os.environ.get("COMICARR_BUILD_ID") or "").strip() or None
    declared_build_commit = (os.environ.get("COMICARR_BUILD_COMMIT") or "").strip() or None
    build_id = declared_build_id
    build_commit = declared_build_commit
    source = "environment" if declared_build_id or declared_build_commit else "runtime"
    runtime_commit = getattr(ctx, "current_version", None)
    if not build_commit and runtime_commit and re.fullmatch(r"[0-9a-fA-F]{7,64}", str(runtime_commit)):
        build_commit = str(runtime_commit)
    release = getattr(ctx, "current_version_name", None) or getattr(ctx, "current_release_name", None)
    version = getattr(ctx, "current_version", None)
    if not build_id:
        build_id = release or version or "unknown"
    return {
        "id": str(build_id),
        "commit": str(build_commit) if build_commit else None,
        "release": release,
        "version": version,
        "source": source,
        "verified": bool(declared_build_id and declared_build_commit),
    }


DEFAULT_LOG_LINES = 200
MAX_LOG_LINES = 5000


def _log_level_context(ctx):
    """The three levels the Settings dial has to be honest about.

    `saved` is what the dial edits, `effective` is what the process is logging
    at this second, and `restart` is what the startup chain resolves to next
    time. They can all differ, and #610 is what happens when the UI shows only
    the first one.
    """
    config_level = getattr(ctx.config, "LOG_LEVEL", None) if ctx.config else None
    effective = resolve_effective_log_level(logger.current_log_level(), config_level=config_level)
    return {
        "effective": effective.level,
        "effective_name": NAME_FOR_LEVEL[effective.level],
        "saved": effective.saved,
        "saved_name": NAME_FOR_LEVEL[effective.saved],
        "restart_level": effective.restart_level,
        "restart_name": NAME_FOR_LEVEL[effective.restart_level],
        "restart_source": effective.restart_source,
        "pinned": effective.pinned,
    }


def _log_dir(ctx):
    return (getattr(ctx.config, "LOG_DIR", None) if ctx.config else None) or (
        os.path.join(ctx.data_dir, "logs") if ctx.data_dir else None
    )


def list_log_files(ctx):
    return log_files.list_files(_log_dir(ctx))


def search_logs(ctx, selector="current", query="", component="", severity=None, limit=DEFAULT_LOG_LINES):
    return {
        **log_files.search_file(
            _log_dir(ctx), selector, query, component, severity, limit, config_ini.configured_secrets(ctx.config)
        ),
        "level": _log_level_context(ctx),
    }


def search_current_log_each(ctx, queries, limit, numbered=()):
    """Search the current log for several texts in one read; yields one file search result per text."""
    return log_files.search_file_each(
        _log_dir(ctx),
        "current",
        queries,
        limit=limit,
        provider_secrets=config_ini.configured_secrets(ctx.config),
        numbered=numbered,
    )


def download_log(ctx, selector):
    return log_files.download_file(_log_dir(ctx), selector, config_ini.configured_secrets(ctx.config))


def get_recent_logs(ctx, lines=DEFAULT_LOG_LINES):
    """Legacy current-file tail; selected whole-record searches use search_logs."""
    requested = max(1, min(int(lines or DEFAULT_LOG_LINES), MAX_LOG_LINES))
    level = _log_level_context(ctx)

    log_dir = _log_dir(ctx)

    if not log_dir:
        return {"logs": [], "level": level, "requested": requested, "path": None}

    log_file = os.path.join(log_dir, "comicarr.log")
    if not os.path.exists(log_file):
        return {"logs": [], "level": level, "requested": requested, "path": log_file}

    try:
        with open(log_file, "r") as f:
            tail = deque(f, maxlen=requested)
        secrets = config_ini.configured_secrets(ctx.config)
        return {
            "logs": [redact_sensitive_text(line, secrets) for line in tail],
            "level": level,
            "requested": requested,
            "path": log_file,
        }
    except Exception as e:
        logger.error("[SYSTEM] Error reading logs: %s" % e)
        return {
            "logs": [],
            "level": level,
            "requested": requested,
            "path": log_file,
            "error": "Cannot read the current log file. Check permissions and Refresh.",
        }


def start_new_log(ctx):
    """Roll `comicarr.log` over so the viewer starts clean (#743).

    One verb on purpose: from the log viewer's perspective "clear the log" and
    "start a new file" are the same outcome. The previous file survives as
    `comicarr.log.1` under the retention settings — nothing is deleted, so an
    operator who rotates by accident has lost nothing.
    """
    try:
        rotated = logger.rotate_log_file()
    except Exception as e:
        logger.error("[SYSTEM] Error starting a new log file: %s" % e)
        return {"success": False, "rotated": False, "error": str(e)}
    if rotated:
        logger.info("[SYSTEM] Started a new log file at operator request; previous log kept as a rotated archive")
    return {"success": True, "rotated": rotated}


def get_job_info(ctx, include_acquisition=True):
    """Return scheduled job information."""
    acquisition = None
    if include_acquisition:
        try:
            from comicarr.app.search.health import get_acquisition_health

            acquisition = get_acquisition_health()
        except Exception as e:
            acquisition = {"unavailable": {"reason": "schema_unavailable", "error": job_history.sanitize_job_error(e)}}
    if not ctx.scheduler:
        result = {"jobs": []}
        if include_acquisition:
            result["acquisition"] = acquisition
        return result

    scheduled = list(ctx.scheduler.get_jobs())
    histories = job_history.read_many(job.name for job in scheduled)
    jobs = []
    for job in scheduled:
        history = histories.get(str(job.name), {})
        status = history.get("status") or "Waiting"
        if job.next_run_time is None:
            status = "Paused"
        job_info = {
            "id": job.id,
            "name": job.name,
            "next_run_time": str(job.next_run_time) if job.next_run_time else None,
            "trigger": str(job.trigger),
            "status": status,
            "state": _weekly_state(status),
            "dispatch": {
                "state": _weekly_state(status),
                "last_attempt": history.get("prev_run_timestamp"),
                "last_success": history.get("last_success_timestamp"),
                "last_failure": history.get("last_failure_timestamp"),
                "last_error": job_history.sanitize_job_error(history.get("last_error"))
                if history.get("last_error")
                else None,
            },
        }
        summary = job_results.summarize(job.id, history.get("prev_run_timestamp"))
        job_info["result"] = summary
        job_info["result_partial"] = bool(getattr(summary, "partial", False))
        if job.id == "weekly":
            if not history.get("status"):
                status = runtime.current().weekly_status
                job_info["status"] = status
                job_info["state"] = _weekly_state(status)
                job_info["dispatch"]["state"] = _weekly_state(status)
            job_info.update(
                {
                    "last_success_timestamp": history.get("last_success_timestamp"),
                    "last_failure_timestamp": history.get("last_failure_timestamp"),
                    "last_error": job_history.sanitize_job_error(history.get("last_error"))
                    if history.get("last_error")
                    else None,
                }
            )
        jobs.append(job_info)
    result = {"jobs": jobs}
    if include_acquisition:
        result["acquisition"] = acquisition
    return result


def _weekly_state(status):
    """Normalize persisted scheduler status for API consumers."""
    return (status or "Waiting").strip().lower()


def request_job_run(ctx, job_id):
    """Move one scheduled job's next run to now, the way weekly refresh does.

    Returns ``None`` for a job that is not runnable from Activity > Health.
    """
    spec = JOBS.get(job_id)
    if spec is None or not spec.runnable:
        return None
    if job_id == "weekly":
        return request_weekly_refresh(ctx)
    scheduler = getattr(ctx, "scheduler", None)
    job = scheduler.get_job(job_id) if scheduler is not None else None
    if job is None:
        return {"accepted": False, "state": "unavailable", "error": "That job is not scheduled"}
    if job.next_run_time is None:
        return {"accepted": False, "state": "paused", "error": "That job is paused"}
    next_run_time = datetime.datetime.now(datetime.timezone.utc)
    job.modify(next_run_time=next_run_time)
    logger.info("[SCHEDULER] %s queued to run now from Activity" % job.name)
    return {"accepted": True, "state": "queued", "next_run_time": str(next_run_time)}


def request_weekly_refresh(ctx):
    """Queue the existing weekly APScheduler job for an immediate, coalesced run."""
    from comicarr.app.core.runtime import set_runtime_field

    with job_history.weekly_refresh_lock():
        scheduler = getattr(ctx, "scheduler", None)
        if scheduler is None:
            return {"accepted": False, "state": "unavailable", "error": "Weekly scheduler is unavailable"}

        job = scheduler.get_job("weekly")
        if job is None:
            return {"accepted": False, "state": "unavailable", "error": "Weekly scheduler job is unavailable"}

        state = _weekly_state(ctx.weekly_status)
        if state == "running":
            return {
                "accepted": False,
                "state": "running",
                "next_run_time": str(job.next_run_time) if job.next_run_time else None,
            }
        if job.next_run_time is None:
            return {"accepted": False, "state": "paused", "error": "Weekly refresh is paused"}
        if state == "queued":
            return {
                "accepted": False,
                "state": "queued",
                "next_run_time": str(job.next_run_time),
            }

        next_run_time = datetime.datetime.utcnow()
        set_runtime_field(ctx, "weekly_manual_next_run", job.next_run_time)
        job.modify(next_run_time=next_run_time)
        set_runtime_field(ctx, "weekly_status", "Queued")
        try:
            db.upsert("jobhistory", {"status": "Queued"}, {"JobName": JOBS["weekly"].name})
        except Exception as e:
            logger.warn("[WEEKLY] Could not persist refresh request state: %s" % e)

        return {
            "accepted": True,
            "state": "queued",
            "next_run_time": str(next_run_time),
        }


def get_startup_diagnostics(ctx, include_acquisition=True):
    """Return startup diagnostics (db empty, migration dismissed).

    db_empty is computed live so it reflects the current library state rather
    than the boot-time snapshot — adding series via the normal flow flips it
    without requiring a restart. It also reads True while a Mylar3 import that a
    stop cut off is unfinished, so that the wizard offers it again.
    """
    from sqlalchemy import func, select

    from comicarr.app.system import migration

    try:
        with db.get_engine().connect() as conn:
            count = conn.execute(select(func.count()).select_from(comics)).scalar() or 0
            db_empty = count == 0 or migration.import_was_interrupted()
    except Exception as e:
        logger.warn("[DIAGNOSTICS] Live db_empty check failed, falling back to startup flag: %s" % e)
        db_empty = ctx.db_empty

    result = {
        "db_empty": db_empty,
        "migration_dismissed": getattr(ctx.config, "MIGRATION_DISMISSED", False) if ctx.config else False,
        "build": get_build_identity(ctx),
    }
    if include_acquisition:
        try:
            from comicarr.app.search.health import get_search_health

            result["acquisition"] = get_search_health(
                ctx.config,
                provider_blocklist=ctx.provider_blocklist,
            )
        except Exception as e:
            result["acquisition"] = {
                "blocked": True,
                "reason": "health_unavailable",
                "error": job_history.sanitize_job_error(e),
            }
    return result


def preview_migration(ctx, path):
    """Validate a Mylar3 source path and return preview data."""
    if not path:
        return {"success": False, "error": "path parameter is required"}

    from comicarr.app.system import migration

    m = migration.Mylar3Migration(path)
    result = m.validate()
    if result.get("valid"):
        return result
    error = result.get("error", "Invalid Mylar3 data path")
    refusal = {"success": False, "error": error}
    code = _MIGRATION_PATH_CODES.get(error) or migration.DATABASE_PROBLEM_CODES.get(error)
    if code:
        # The UI words these itself. Docker users usually have not mounted the
        # Mylar3 folder, so say whether the path was checked inside a
        # container (#1498).
        in_container = runtime.current().install_type == "docker"
        refusal.update({"code": code, "path": path, "in_container": in_container})
        if code == "not_a_directory":
            where = " inside the Comicarr container" if in_container else ""
            refusal["error"] = "No folder at %s%s." % (path, where)
    return refusal


_MIGRATION_PATH_CODES = {
    "Path is not a directory": "not_a_directory",
    "No mylar.db found at path": "no_database",
    "No config.ini found at path": "no_config",
}


def start_migration(ctx, path):
    """Start a migration only after globally fencing acquisition work."""

    if not path:
        return {"success": False, "error": "path parameter is required"}

    if runtime.current().migration_in_progress:
        return {"success": False, "error": "Migration already in progress"}

    import time
    import uuid

    from comicarr.app.acquisition.maintenance import (
        MaintenanceConflict,
        MaintenanceController,
        set_reconciliation_state,
    )
    from comicarr.app.system import migration

    m = migration.Mylar3Migration(path)
    result = m.validate()
    if not result.get("valid"):
        return {"success": False, "error": "Invalid Mylar3 data path"}

    controller = MaintenanceController(db.get_engine())
    initial = controller.status()
    if initial.active and (initial.owner != "migration" or not str(initial.run_id or "").startswith("migration-")):
        return {"success": False, "error": "Acquisition maintenance is owned by another operation", "status_code": 423}
    if initial.active_leases and not initial.active:
        return {"success": False, "error": "Acquisition workers must drain before migration", "status_code": 423}

    run_id = "migration-%s" % uuid.uuid4()
    try:
        fence = controller.acquire_fence("migration", run_id, "Mylar3 migration")
    except MaintenanceConflict as e:
        return {"success": False, "error": str(e), "status_code": 423}

    set_reconciliation_state("migrating", "Mylar3 migration is waiting for acquisition quiescence", db.get_engine())

    def _run_fenced_migration():
        try:
            runtime.current().migration_status = "waiting_for_quiescence"
            deadline = time.monotonic() + 300
            while not controller.status().drained:
                controller.heartbeat_fence("migration", run_id, fence.epoch)
                if time.monotonic() >= deadline:
                    runtime.current().migration_status = "blocked"
                    runtime.current().migration_error = "Acquisition workers did not drain before migration"
                    set_reconciliation_state(
                        "failed",
                        "Acquisition workers did not drain before migration; operator review required",
                        db.get_engine(),
                    )
                    return
                time.sleep(0.25)
            success = bool(m.execute())
            if not success:
                set_reconciliation_state(
                    "failed",
                    "Mylar3 migration failed; operator review required before acquisition resumes",
                    db.get_engine(),
                )
        except Exception as e:
            logger.error("[MIGRATION] Fenced migration runner failed: %s" % e)
            runtime.current().migration_status = "error"
            runtime.current().migration_error = "Migration runner failed"
            try:
                set_reconciliation_state(
                    "failed",
                    "Mylar3 migration runner failed; operator review required",
                    db.get_engine(),
                )
            except Exception as state_error:
                logger.error("[MIGRATION] Unable to record runner failure: %s" % state_error)
        finally:
            status = controller.status()
            if status.active and status.owner == "migration" and status.run_id == run_id and status.drained:
                try:
                    controller.release_fence("migration", run_id, status.epoch)
                except MaintenanceConflict as e:
                    logger.error("[MIGRATION] Unable to release migration fence: %s" % e)
            try:
                from comicarr.app.acquisition.maintenance import get_reconciliation_status, refresh_runtime_state

                gate = refresh_runtime_state(ctx.config, db.get_engine())
                runtime.current().migration_reconciliation = get_reconciliation_status(db.get_engine())
                if gate.blocked:
                    logger.info("[MIGRATION] Acquisition remains blocked: %s" % gate.reason)
            except Exception as gate_error:
                from comicarr.app.core.runtime import set_runtime_acquisition_status

                set_runtime_acquisition_status(
                    workers_blocked=True,
                    block_reason="migration_reconciliation_gate_unavailable",
                )
                logger.error("[MIGRATION] Unable to refresh acquisition reconciliation gate: %s" % gate_error)

    start_background_thread(
        _run_fenced_migration,
        name="MigrationThread",
        daemon=True,
        registry=ctx.background_workers,
    )
    return {"status": "started", "run_id": run_id}


def get_migration_progress(ctx):
    """Return current migration progress."""

    try:
        from comicarr.app.acquisition.maintenance import get_reconciliation_status

        reconciliation = get_reconciliation_status(db.get_engine())
        runtime.current().migration_reconciliation = reconciliation
    except Exception as e:
        reconciliation = {"state": "unavailable", "reason": "reconciliation status unavailable"}
        logger.error("[MIGRATION] Unable to read reconciliation state: %s" % e)

    return {
        "status": runtime.current().migration_status,
        "current_table": runtime.current().migration_current_table,
        "tables_complete": runtime.current().migration_tables_complete,
        "tables_total": runtime.current().migration_tables_total,
        "error": runtime.current().migration_error,
        "reconciliation": reconciliation,
    }


def _apply_imported_settings(config):
    """Make the settings that an import brought work without a restart.

    The import writes them as text. Until they are saved or read again the passwords
    and keys stay encrypted in memory, SABnzbd or NZBGet stays unused and the ignored
    words match every release, so the work that a resume starts would find nothing.
    """
    try:
        applied = config.apply_transaction({})
    except Exception as e:
        logger.error("[MIGRATION] The imported settings need a restart: %s" % type(e).__name__)
    else:
        if not applied:
            logger.error("[MIGRATION] The imported settings need a restart: they could not be saved")


def mark_reconciliation_ready(ctx, *, actor, reason):
    """Explicitly lift the durable post-migration acquisition gate."""
    if not reason or not str(reason).strip():
        return {"success": False, "error": "a reconciliation release reason is required", "status_code": 400}
    try:
        from comicarr.app.acquisition.maintenance import (
            MaintenanceController,
            get_reconciliation_status,
            refresh_runtime_state,
            set_reconciliation_state,
        )

        controller = MaintenanceController(db.get_engine())
        if controller.status().active:
            return {
                "success": False,
                "error": "release acquisition maintenance before resuming automatic work",
                "status_code": 423,
            }
        current = get_reconciliation_status(db.get_engine())
        if current["state"] == "migrating":
            return {"success": False, "error": "migration is still running", "status_code": 409}
        if current["state"] != "ready":
            _apply_imported_settings(ctx.config)
        reconciliation = set_reconciliation_state(
            "ready",
            "operator %s: %s" % (str(actor)[:80], str(reason)[:160]),
            db.get_engine(),
        )
        gate = refresh_runtime_state(ctx.config, db.get_engine())
        try:
            resumed = lifecycle.resume_acquisition_runtime(ctx.config)
        except Exception as e:
            reconciliation = set_reconciliation_state(
                "failed",
                "automatic acquisition resume failed: %s" % type(e).__name__,
                db.get_engine(),
            )
            gate = refresh_runtime_state(ctx.config, db.get_engine())
            runtime.current().migration_reconciliation = reconciliation
            logger.error("[MIGRATION] Automatic acquisition resume failed closed: %s" % type(e).__name__)
            return {
                "success": False,
                "error": "automatic acquisition could not be resumed; the gate remains closed",
                "status_code": 500,
                "reconciliation": reconciliation,
                "gate": gate.as_dict(),
            }
        runtime.current().migration_reconciliation = reconciliation
        return {
            "success": True,
            "reconciliation": reconciliation,
            "gate": gate.as_dict(),
            "runtime": resumed,
        }
    except Exception as e:
        logger.error("[MIGRATION] Unable to mark reconciliation ready: %s" % e)
        return {"success": False, "error": "unable to resume acquisition", "status_code": 500}


def abort_acquisition_maintenance(ctx, *, actor, reason, force_stale_leases=False):
    """Audited escape hatch for a drained, abandoned repair/migration fence."""

    if not reason or not str(reason).strip():
        return {"success": False, "error": "a maintenance abort reason is required", "status_code": 400}
    try:
        from comicarr.app.acquisition.maintenance import (
            MaintenanceBlocked,
            MaintenanceConflict,
            MaintenanceController,
        )

        controller = MaintenanceController(db.get_engine())
        status = controller.abort_fence(str(actor), str(reason).strip(), force_stale_leases=bool(force_stale_leases))
        from comicarr.app.acquisition.maintenance import (
            get_reconciliation_status,
            refresh_runtime_state,
            set_reconciliation_state,
        )

        reconciliation = get_reconciliation_status(db.get_engine())
        if reconciliation["state"] == "migrating":
            reconciliation = set_reconciliation_state(
                "failed",
                "migration fence aborted by operator %s: %s" % (str(actor)[:80], str(reason)[:160]),
                db.get_engine(),
            )
        gate = refresh_runtime_state(ctx.config, db.get_engine())
        return {
            "success": True,
            "maintenance": {
                "active": status.active,
                "epoch": status.epoch,
                "owner": status.owner,
                "run_id": status.run_id,
                "reason": status.reason,
                "heartbeat_at": status.heartbeat_at,
                "active_leases": status.active_leases,
            },
            "reconciliation": reconciliation,
            "gate": gate.as_dict(),
        }
    except (MaintenanceBlocked, MaintenanceConflict) as e:
        return {"success": False, "error": str(e), "status_code": 423}
    except Exception as e:
        logger.error("[MAINTENANCE] Unable to abort acquisition maintenance: %s" % e)
        return {"success": False, "error": "unable to abort acquisition maintenance", "status_code": 500}


def _repair_service():
    from comicarr.app.system.acquisition_repair import RepairService

    return RepairService(db.get_engine())


def _repair_error_response(exc):
    from comicarr.app.system.acquisition_repair import (
        RepairBlocked,
        RepairConfirmationError,
        RepairError,
    )

    if isinstance(exc, KeyError):
        return {"success": False, "error": str(exc) or "not found", "status_code": 404}
    if isinstance(exc, RepairConfirmationError):
        return {"success": False, "error": str(exc), "status_code": 409}
    if isinstance(exc, RepairBlocked):
        return {"success": False, "error": str(exc), "status_code": 423}
    if isinstance(exc, (RepairError, ValueError)):
        return {"success": False, "error": str(exc), "status_code": 400}
    logger.error("[REPAIR] Unexpected repair failure: %s" % exc)
    return {"success": False, "error": "repair failed", "status_code": 500}


def preview_acquisition_repair(ctx, series_id, *, actor, session_id):
    """Create a read-only series-scoped repair preview and one-shot token."""
    try:
        result = _repair_service().preview_series(series_id, actor=actor, session_id=session_id)
        result["success"] = True
        return result
    except Exception as e:
        return _repair_error_response(e)


def confirm_acquisition_repair(
    ctx,
    run_id,
    *,
    actor,
    session_id,
    preview_token,
    fingerprint,
    selected_optional_keys=None,
    canary_entity_key=None,
):
    """Freeze an immutable repair manifest with the one-shot preview token."""
    try:
        result = _repair_service().confirm(
            run_id,
            preview_token=preview_token,
            fingerprint=fingerprint,
            actor=actor,
            session_id=session_id,
            selected_optional_keys=selected_optional_keys or (),
            canary_entity_key=canary_entity_key,
        )
        result["success"] = True
        return result
    except Exception as e:
        return _repair_error_response(e)


def apply_acquisition_repair(
    ctx,
    run_id,
    *,
    actor,
    session_id,
    max_items=None,
    canary_only=False,
):
    """Apply a confirmed repair manifest under the maintenance fence."""
    try:
        result = _repair_service().apply(
            run_id,
            actor=actor,
            session_id=session_id,
            max_items=max_items,
            canary_only=bool(canary_only),
        )
        result["success"] = True
        return result
    except Exception as e:
        return _repair_error_response(e)


def get_acquisition_repair_run(ctx, run_id, *, actor, session_id, include_items=True):
    """Return a repair run and its ordered items for the owning session."""
    try:
        service = _repair_service()
        projection = service.read_public_run(
            run_id,
            actor=actor,
            session_id=session_id,
            include_items=bool(include_items),
        )
        if projection is None:
            return {"success": False, "error": "unknown repair run", "status_code": 404}
        return {"success": True, **projection}
    except Exception as e:
        return _repair_error_response(e)


def rollback_acquisition_repair(ctx, run_id, *, actor, session_id, reason):
    """Conditionally roll back applied repair values when they have not drifted."""
    try:
        result = _repair_service().rollback(
            run_id,
            actor=actor,
            session_id=session_id,
            reason=reason,
        )
        result["success"] = True
        return result
    except Exception as e:
        return _repair_error_response(e)


def authorize_acquisition_canary(ctx, run_id, *, actor, session_id, release_key, route):
    """Authorize one named, restart-safe external handoff under maintenance."""
    try:
        result = _repair_service().authorize_acquisition_canary(
            run_id,
            actor=actor,
            session_id=session_id,
            release_key=release_key,
            route=route,
        )
        result["success"] = True
        return result
    except Exception as e:
        return _repair_error_response(e)


def get_acquisition_canary(ctx, permit_id, *, actor, session_id):
    """Return the terminally audited state of the named handoff canary."""
    try:
        result = _repair_service().get_acquisition_canary(permit_id, actor=actor, session_id=session_id)
        result["success"] = True
        return result
    except Exception as e:
        return _repair_error_response(e)


def release_acquisition_canary(ctx, permit_id, *, actor, session_id, reason):
    """Release the canary fence only after inspection or explicit cancellation."""
    try:
        result = _repair_service().release_acquisition_canary(
            permit_id,
            actor=actor,
            session_id=session_id,
            reason=reason,
        )
        result["success"] = True
        return result
    except Exception as e:
        return _repair_error_response(e)


def notify_ddl_stuck(item, age_minutes):
    """
    Send notifications for a stuck DDL download.
    """
    from comicarr.app.notifications import service as notifiers

    stuck_name = "%s (%s)" % (item["series"], item["year"])
    if item["issues"]:
        stuck_name += " #%s" % item["issues"]

    subject = "DDL Queue Stuck!"
    message = "%s has been downloading for %d minutes without progress." % (stuck_name, age_minutes)

    if runtime.current().config.PROWL_ENABLED and runtime.current().config.PROWL_ONSNATCH:
        logger.info("[DDL-HEALTH] Sending Prowl notification")
        prowl = notifiers.PROWL()
        prowl.notify(message, subject)

    if runtime.current().config.PUSHOVER_ENABLED and runtime.current().config.PUSHOVER_ONSNATCH:
        logger.info("[DDL-HEALTH] Sending Pushover notification")
        pushover = notifiers.PUSHOVER()
        pushover.notify(subject, message, None, "DDL", "Comicarr")

    if runtime.current().config.BOXCAR_ENABLED and runtime.current().config.BOXCAR_ONSNATCH:
        logger.info("[DDL-HEALTH] Sending Boxcar notification")
        boxcar = notifiers.BOXCAR()
        boxcar.notify(snatched_nzb=stuck_name, sent_to="DDL", snline=subject)

    if runtime.current().config.PUSHBULLET_ENABLED and runtime.current().config.PUSHBULLET_ONSNATCH:
        logger.info("[DDL-HEALTH] Sending Pushbullet notification")
        pushbullet = notifiers.PUSHBULLET()
        pushbullet.notify(snline=subject, snatched=stuck_name, sent_to="DDL", prov="DDL", method="POST")

    if runtime.current().config.TELEGRAM_ENABLED and runtime.current().config.TELEGRAM_ONSNATCH:
        logger.info("[DDL-HEALTH] Sending Telegram notification")
        telegram = notifiers.TELEGRAM()
        telegram.notify("%s - %s" % (subject, message))

    if runtime.current().config.SLACK_ENABLED and runtime.current().config.SLACK_ONSNATCH:
        logger.info("[DDL-HEALTH] Sending Slack notification")
        slack = notifiers.SLACK()
        slack.notify("DDL Stuck", subject, snatched_nzb=stuck_name, sent_to="DDL", prov="DDL")

    if runtime.current().config.DISCORD_ENABLED and runtime.current().config.DISCORD_ONSNATCH:
        logger.info("[DDL-HEALTH] Sending Discord notification")
        discord = notifiers.DISCORD()
        discord.notify("DDL Stuck", subject, snatched_nzb=stuck_name, sent_to="DDL", prov="DDL")

    if runtime.current().config.EMAIL_ENABLED and runtime.current().config.EMAIL_ONGRAB:
        logger.info("[DDL-HEALTH] Sending email notification")
        email = notifiers.EMAIL()
        email.notify(message, "Comicarr - DDL Queue Stuck", module="[DDL-HEALTH]")

    if runtime.current().config.GOTIFY_ENABLED and runtime.current().config.GOTIFY_ONSNATCH:
        logger.info("[DDL-HEALTH] Sending Gotify notification")
        gotify = notifiers.GOTIFY()
        gotify.notify("DDL Stuck", subject, snatched_nzb=stuck_name, sent_to="DDL", prov="DDL")

    if runtime.current().config.MATRIX_ENABLED and runtime.current().config.MATRIX_ONSNATCH:
        logger.info("[DDL-HEALTH] Sending Matrix notification")
        matrix = notifiers.MATRIX()
        matrix.notify("DDL Stuck", subject, snatched_nzb=stuck_name, sent_to="DDL", prov="DDL")
