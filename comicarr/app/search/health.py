#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Sanitized, restart-durable acquisition health projections."""

import datetime
import math
import os
import re
import time
from dataclasses import replace

from comicarr.app.core import db, logger, runtime
from comicarr.app.core.db import get_engine
from comicarr.app.search import prowlarr, queries
from comicarr.app.search.provider_config import provider_enabled
from comicarr.app.search.providers import effective_provider_plan, enabled_provider_entries, ordered_provider_names
from comicarr.app.search.routes import ROUTES, classify

WORKER_PREFIX = "Worker: "
ROUTE_PREFIX = "Acquisition Route: "
_ROUTES = ROUTES

NO_VIABLE_ROUTE = "no_viable_acquisition_route"

_ROUTE_REASON_RANK = {
    reason: rank
    for rank, reason in enumerate(
        (
            "providers_temporarily_blocked",
            "path_not_ready",
            "client_not_ready",
            "unsupported_restart_correlation",
            "provider_disabled",
            "downloader_disabled",
            "provider_not_configured",
            "disabled",
        )
    )
}


def _truthy(value):
    return str(value or "").strip().lower() in {"1", "true", "yes", "on", "running"}


def _timestamp(value):
    """Return a finite timestamp or ``None`` for legacy/malformed values."""
    try:
        timestamp = float(value)
    except (TypeError, ValueError):
        return None
    return timestamp if math.isfinite(timestamp) and timestamp > 0 else None


def _sanitize(value, fallback=None):
    message = re.sub(r"\s+", " ", str(value or "")).strip()
    message = re.sub(
        r"(?i)(api[ _-]?key|authorization|password|token|passkey)\s*[=:]\s*(?:(?:bearer|basic)\s+)?[^\s,;]+",
        r"\1=[redacted]",
        message,
    )
    message = re.sub(r"(?i)(https?://)[^/@\s]+@", r"\1[redacted]@", message)
    message = re.sub(r"(?i)([?&](?:apikey|api_key|token|password|passkey)=)[^&\s]+", r"\1[redacted]", message)
    return (message[:500] or fallback) if message or fallback else None


def _provider_names(config):
    return ordered_provider_names(config)


def _enabled_extra(entries):
    return any(enabled_provider_entries(entries))


def _route_provider_names(config, provider_stats):
    names = {route: [] for route in _ROUTES}
    for row in provider_stats:
        name = str(row.get("provider") or "").strip()
        if name:
            names[classify(row)].append(name)

    ordered = _provider_names(config)
    if not names["ddl"]:
        names["ddl"] = [name for name in ordered if name.lower().startswith("ddl(")]
    if not names["torrent"]:
        torznab_names = {
            str(entry[0] or entry[1]).lower()
            for entry in (getattr(config, "EXTRA_TORZNABS", None) or [])
            if len(entry) > 1
        }
        names["torrent"] = [name for name in ordered if name.lower() in torznab_names or name.lower() == "torrent"]
    if not names["nzb"]:
        used = set(names["ddl"] + names["torrent"])
        names["nzb"] = [name for name in ordered if name not in used]
    return names


def _path_ready(path):
    return bool(path and os.path.isdir(os.path.realpath(os.path.expanduser(str(path)))))


def _downstream_readiness(config, route):
    if route == "ddl":
        return "local", True, _path_ready(getattr(config, "DDL_LOCATION", None)), True
    post_processing = bool(getattr(config, "POST_PROCESSING", False))
    if route == "nzb":
        downloader = int(getattr(config, "NZB_DOWNLOADER", 3) or 0)
        if downloader == 0:
            return (
                "sabnzbd",
                bool(getattr(config, "SAB_HOST", None) and getattr(config, "SAB_APIKEY", None)),
                not post_processing or _usenet_pickup_ready(config, getattr(config, "SAB_DIRECTORY", None)),
                True,
            )
        if downloader == 1:
            return (
                "nzbget",
                bool(getattr(config, "NZBGET_HOST", None)),
                not post_processing or _usenet_pickup_ready(config, getattr(config, "NZBGET_DIRECTORY", None)),
                True,
            )
        if downloader == 2:
            return "blackhole", True, _path_ready(getattr(config, "BLACKHOLE_DIR", None)), False
        return "disabled", False, False, False

    downloader = int(getattr(config, "TORRENT_DOWNLOADER", 0) or 0)
    clients = {
        0: ("watchfolder", "LOCAL_WATCHDIR", True),
        1: ("utorrent", "UTORRENT_HOST", False),
        2: ("rtorrent", "RTORRENT_HOST", False),
        3: ("transmission", "TRANSMISSION_HOST", False),
        4: ("deluge", "DELUGE_HOST", False),
        5: ("qbittorrent", "QBITTORRENT_HOST", False),
    }
    client, key, needs_path = clients.get(downloader, ("disabled", None, False))
    configured = getattr(config, key, None) if key else None
    restart_safe = downloader in {1, 2, 3, 4, 5}
    client_ready = True if needs_path else bool(configured)
    path_keys = {
        2: "RTORRENT_DIRECTORY",
        3: "TRANSMISSION_DIRECTORY",
        4: "DELUGE_DOWNLOAD_DIRECTORY",
        5: "QBITTORRENT_FOLDER",
    }
    if needs_path:
        path_ready = _path_ready(configured)
    elif post_processing and downloader in path_keys:
        path_ready = _torrent_pickup_ready(config, getattr(config, path_keys[downloader], None))
    else:
        path_ready = True
    return client, client_ready, path_ready, restart_safe


def _torrent_pickup_ready(config, client_save_path):
    """Whether Comicarr can read what a torrent client finishes, or None if unknown.

    A client's save path (``QBITTORRENT_FOLDER`` and friends) is a path on the
    client's side. It is often absent inside Comicarr's container, so it says
    nothing about Comicarr. The folder Comicarr reads is ``CHECK_FOLDER`` when
    the Folder Monitor is on; otherwise a save path that also exists here
    counts, and anything else is unknown rather than not ready.
    """
    check_folder = getattr(config, "CHECK_FOLDER", None)
    if _setting_text(check_folder):
        return _path_ready(check_folder)
    if _setting_text(client_save_path) and _path_ready(client_save_path):
        return True
    return None


def _usenet_pickup_ready(config, client_folder):
    """The same for SABnzbd and NZBGet, whose folder settings are optional or a path on the client's side.

    Without a client folder that exists here, nothing would ever import the
    download when Comicarr neither scans a folder nor asks the client.
    """
    if _path_ready(client_folder):
        return True
    if not _imports_finished(config, "nzb"):
        return False
    return _torrent_pickup_ready(config, None)


def _imports_finished(config, route):
    """False when nothing in Comicarr would import a finished download. None for direct downloads."""
    if route == "ddl":
        return None
    if route == "torrent":
        asks_client = getattr(config, "LOCAL_TORRENT_PP", False) or getattr(config, "AUTO_SNATCH", False)
    else:
        downloader = int(getattr(config, "NZB_DOWNLOADER", 3) or 0)
        keys = {0: "SAB_CLIENT_POST_PROCESSING", 1: "NZBGET_CLIENT_POST_PROCESSING"}
        asks_client = downloader in keys and getattr(config, keys[downloader], False)
    # Whoever turned post-processing off does not expect an import.
    return bool(asks_client or not getattr(config, "POST_PROCESSING", False) or _scans_folder(config))


def _scans_folder(config):
    from comicarr.app.downloads.pp_commands import monitored_folders

    return bool(monitored_folders(config)) and int(getattr(config, "DOWNLOAD_SCAN_INTERVAL", 5) or 0) > 0


def _setting_text(value):
    return isinstance(value, str) and value.strip() not in ("", "None")


def _route_enabled(config, route):
    if route == "ddl":
        return bool(
            getattr(config, "ENABLE_DDL", False)
            and (getattr(config, "ENABLE_GETCOMICS", False) or getattr(config, "ENABLE_EXTERNAL_SERVER", False))
        )
    if route == "nzb":
        providers = bool(
            (getattr(config, "NEWZNAB", False) and _enabled_extra(getattr(config, "EXTRA_NEWZNABS", None)))
            or prowlarr.usenet_enabled(config)
        )
        return providers and int(getattr(config, "NZB_DOWNLOADER", 3) or 0) != 3
    providers = bool(
        (getattr(config, "ENABLE_TORZNAB", False) and _enabled_extra(getattr(config, "EXTRA_TORZNABS", None)))
        or prowlarr.configured(config)
    )
    return bool(
        getattr(config, "ENABLE_TORRENT_SEARCH", False) and getattr(config, "ENABLE_TORRENTS", False) and providers
    )


def _torrent_search_off(config):
    """A torrent client is on and torrent indexers are set up, but the switch that asks them is off.

    Prowlarr counts only when it is not asked at all: searching just its Usenet side is a choice.
    """
    if getattr(config, "ENABLE_TORRENT_SEARCH", False) or not getattr(config, "ENABLE_TORRENTS", False):
        return False
    torznab = getattr(config, "ENABLE_TORZNAB", False) and _enabled_extra(getattr(config, "EXTRA_TORZNABS", None))
    return bool(torznab or (prowlarr.configured(config) and not prowlarr.usenet_enabled(config)))


def search_providers_available(config):
    """Return whether any route has a provider the searcher can run (#1442).

    The search entry points and the health projection share this one test, so
    ``viable_route`` and the "no search providers enabled" gate cannot disagree.
    Prowlarr counts on both sides: its Usenet results need ``PROWLARR_USENET``
    and an NZB client, its torrent results need torrent search turned on.
    """
    return any(_route_enabled(config, route) for route in _ROUTES)


def build_route_readiness(
    config,
    *,
    provider_stats=None,
    provider_blocklist=None,
    maintenance=None,
    route_history=None,
    now=None,
):
    """Build independent DDL/NZB/torrent readiness without exposing config values."""
    provider_stats = [dict(row) for row in (provider_stats or [])]
    provider_blocklist = list(provider_blocklist or [])
    route_history = route_history or {}
    maintenance = maintenance or {}
    now = float(now if now is not None else time.time())
    names = _route_provider_names(config, provider_stats)
    active_blocks = {}
    for entry in provider_blocklist:
        try:
            active = float(entry.get("resume") or 0) > now
        except (TypeError, ValueError):
            active = False
        site = str(entry.get("site") or "").strip()
        if active and site:
            active_blocks[site.casefold()] = site

    def is_blocked(candidate):
        # A failed search saves its block under the label it logs, not under the configured name.
        label = "DDL" if candidate.name == "DDL(GetComics)" else "%s (%s)" % (candidate.name, candidate.kind)
        return candidate.name.casefold() in active_blocks or label.casefold() in active_blocks

    provider_plan = [replace(candidate, blocked=is_blocked(candidate)) for candidate in effective_provider_plan(config)]
    planned_by_route = {
        route: [candidate for candidate in provider_plan if candidate.route == route] for route in _ROUTES
    }
    stats_by_route = {route: [row for row in provider_stats if classify(row) == route] for route in _ROUTES}
    routes = {}

    for route in _ROUTES:
        route_stats = stats_by_route[route]
        stats_by_name = {str(row.get("provider") or "").casefold(): row for row in route_stats}
        diagnostics = []
        for candidate in planned_by_route[route]:
            stat = stats_by_name.get(candidate.name.casefold()) or {}
            last_attempt = _timestamp(stat.get("lastrun"))
            diagnostics.append(
                {
                    "name": candidate.name,
                    "kind": candidate.kind,
                    "blocked": candidate.blocked,
                    "attempted": last_attempt is not None,
                    "last_attempt": last_attempt,
                }
            )
        if diagnostics:
            names[route] = list(dict.fromkeys(names[route] + [item["name"] for item in diagnostics]))
        configured_provider_count = len(diagnostics)
        if route == "nzb":
            configured_provider_count = sum(
                1
                for row in (getattr(config, "EXTRA_NEWZNABS", None) or [])
                if isinstance(row, (list, tuple)) and len(row) >= 6
            )
        enabled = _route_enabled(config, route)
        client, client_ready, path_ready, restart_safe = _downstream_readiness(config, route)
        # None means Comicarr cannot tell, which does not block the route. Nor does a Folder Monitor folder
        # that is missing for now: a finished Usenet download waits in the client's own folder, is imported
        # when the folder is back, and is under Needs you after some hours if it never comes.
        path_blocked = path_ready is False and not (client in ("sabnzbd", "nzbget") and _scans_folder(config))
        downstream_ready = client_ready and not path_blocked
        route_blocks = []
        route_names = {name.lower() for name in names[route]}
        for site_key, site in active_blocks.items():
            if site_key in route_names:
                route_blocks.append(site)
        all_blocked = bool(route_names) and len({name.lower() for name in route_blocks}) >= len(route_names)
        maintenance_reason = maintenance.get("reason") if maintenance.get("blocked") else None
        history = route_history.get(route, {})
        blocked_until = _timestamp(history.get("next_run_timestamp"))
        history_blocked = bool(blocked_until and blocked_until > now and not route_blocks)
        if history_blocked and any(not candidate.blocked for candidate in planned_by_route[route]):
            # The saved row names no provider. The blocks of this run tell which one failed; after a
            # restart they are gone, and the row can only speak for a route with a single provider.
            booked_now = any(classify(site, config) == route for site in active_blocks.values())
            history_blocked = len(planned_by_route[route]) == 1 and not booked_now
        all_blocked = all_blocked or history_blocked
        ready = bool(enabled and downstream_ready and restart_safe and not all_blocked and not maintenance_reason)
        if not enabled:
            if route == "nzb":
                raw_providers = list(getattr(config, "EXTRA_NEWZNABS", None) or [])
                valid_providers = [row for row in raw_providers if isinstance(row, (list, tuple)) and len(row) >= 6]
                enabled_providers = [row for row in valid_providers if provider_enabled(row)]
                downloader = int(getattr(config, "NZB_DOWNLOADER", 3) or 0)
                if downloader == 3:
                    reason = "downloader_disabled"
                elif not valid_providers:
                    reason = "provider_not_configured"
                elif not getattr(config, "NEWZNAB", False) or not enabled_providers:
                    reason = "provider_disabled"
                else:
                    reason = "disabled"
            else:
                reason = "disabled"
        elif maintenance_reason:
            reason = str(maintenance_reason)
        elif not restart_safe:
            reason = "unsupported_restart_correlation"
        elif not client_ready:
            reason = "client_not_ready"
        elif path_blocked:
            reason = "path_not_ready"
        elif all_blocked:
            reason = "providers_temporarily_blocked"
        else:
            reason = "ready"
        attempts = [timestamp for row in route_stats if (timestamp := _timestamp(row.get("lastrun"))) is not None]
        latest_attempt = max(attempts) if attempts else None
        last_error = history.get("last_error")
        if _is_getcomics(last_error) and "DDL(GetComics)" not in {item["name"] for item in diagnostics}:
            # Switched off since: nobody asks it again, so nothing would take this back.
            last_error = None
        last_failure = _timestamp(history.get("last_failure_timestamp"))
        last_success = _timestamp(history.get("last_success_timestamp"))
        if latest_attempt is not None and (last_failure is None or latest_attempt >= last_failure):
            last_success = latest_attempt
        running = any(_truthy(row.get("active")) for row in route_stats)
        routes[route] = {
            "configured": bool(names[route]) or enabled,
            "enabled": enabled,
            "active": running,
            "running": running,
            "blocked": bool(route_blocks) or history_blocked or bool(maintenance_reason),
            "blocked_until": blocked_until,
            "blocked_provider_count": len(route_blocks),
            "downstream": client,
            "client_ready": client_ready,
            "path_ready": path_ready,
            "imports_finished": _imports_finished(config, route),
            "search_off": route == "torrent" and _torrent_search_off(config),
            "downstream_ready": downstream_ready,
            "restart_safe": restart_safe,
            "ready": ready,
            "reason": _sanitize(reason),
            "last_attempt": latest_attempt
            if latest_attempt is not None
            else _timestamp(history.get("prev_run_timestamp")),
            "last_success": last_success,
            "last_failure": last_failure,
            "last_error": _sanitize(last_error),
            "configured_provider_count": configured_provider_count,
            "executable_provider_count": sum(1 for item in diagnostics if enabled and not item["blocked"]),
            "attempted_provider_count": sum(1 for item in diagnostics if item["attempted"]),
            "providers": diagnostics,
        }
    return routes


def has_viable_route(routes):
    """Return whether at least one centralized route is currently handoff-ready."""
    return any(bool(route.get("ready")) for route in routes.values())


def blocking_route_reason(routes):
    """Return the most actionable reason no route is handoff-ready.

    Routes report why they individually fall short; callers gate on the fleet.
    Rank the blockers so the operator sees the route closest to ready rather
    than whichever one happens to sort first, and let an unrecognized reason
    (a maintenance hold, which suppresses every route at once) outrank the
    per-route ones because it is the true cause.
    """
    reasons = [
        reason
        for route in _ROUTES
        if (reason := str((routes.get(route) or {}).get("reason") or "").strip()) and reason != "ready"
    ]
    if not reasons:
        return NO_VIABLE_ROUTE
    return min(reasons, key=lambda reason: _ROUTE_REASON_RANK.get(reason, -1))


def get_acquisition_health(engine=None):
    """Project dispatch and item completion independently for each command kind."""
    engine = engine or get_engine()
    rows = queries.get_acquisition_run_rows(engine)
    oldest = queries.get_oldest_acquisition_backlogs(engine)
    latest = {}
    for row in rows:
        latest.setdefault(row["command_kind"], row)

    result = {}
    for kind, row in latest.items():
        result[kind] = {
            "run_id": row["run_id"],
            "trigger": row["trigger"],
            "dispatch": {"state": row["dispatch_state"]},
            "completion": {"state": row["completion_state"], "completed_at": row["completed_at"]},
            "accepted": int(row["accepted_count"] or 0),
            "processed": int(row["terminal_count"] or 0),
            "matched": int(row["succeeded_count"] or 0),
            "no_match": int(row["no_match_count"] or 0),
            "deferred": int(row["blocked_count"] or 0),
            "failed": int(row["failed_count"] or 0),
            "oldest_backlog": oldest.get(kind),
            "updated_at": row["updated_at"],
        }
    return result


def _upsert_history(engine, job_name, values):
    with engine.begin() as conn:
        db.upsert_conn(conn, "jobhistory", values, {"JobName": job_name})


def record_route_outcome(route, *, success, error=None, timestamp=None, blocked_until=None, engine=None):
    """Persist sanitized route attempt/success/failure state for restart diagnostics."""
    route = str(route).strip().lower()
    if route not in _ROUTES:
        raise ValueError("unknown acquisition route")
    engine = engine or get_engine()
    timestamp = float(timestamp if timestamp is not None else time.time())
    values = {
        "status": "Ready" if success else "Error",
        "prev_run_timestamp": timestamp,
        "prev_run_datetime": datetime.datetime.fromtimestamp(timestamp, tz=datetime.timezone.utc).isoformat(),
        "next_run_timestamp": float(blocked_until) if blocked_until is not None else None,
        "last_error": None if success else _sanitize(error, "Route attempt failed."),
    }
    if success:
        values["last_success_timestamp"] = timestamp
    else:
        values["last_failure_timestamp"] = timestamp
    _upsert_history(engine, ROUTE_PREFIX + route, values)


def clear_route_block(route, *, engine=None):
    """Clear only a temporary route block without fabricating a successful attempt."""
    route = str(route).strip().lower()
    if route not in _ROUTES:
        raise ValueError("unknown acquisition route")
    _upsert_history(
        engine or get_engine(),
        ROUTE_PREFIX + route,
        {"status": "Waiting", "next_run_timestamp": None, "last_error": None},
    )


def note_getcomics_answer(reason):
    """Show on the health page why GetComics gave no answer, or take that back when *reason* is None.

    The route stays open: this only tells, and no search waits for it.
    """
    try:
        rows = queries.get_health_history_rows(get_engine(), ROUTE_PREFIX + "ddl")
        told = any(_is_getcomics(row.get("last_error")) for row in rows)
        if reason:
            record_route_outcome("ddl", success=False, error=reason)
        elif told:
            clear_route_block("ddl")
    except Exception as e:
        logger.fdebug("[SEARCH] Unable to note whether GetComics answered: %s" % e)


def _is_getcomics(error):
    return "getcomics" in str(error or "").lower()


def record_worker_heartbeat(worker, *, state, error=None, timestamp=None, engine=None):
    """Persist a bounded worker heartbeat so restarts do not erase the last outcome."""
    engine = engine or get_engine()
    timestamp = float(timestamp if timestamp is not None else time.time())
    when = datetime.datetime.fromtimestamp(timestamp, tz=datetime.timezone.utc).isoformat()
    values = {
        "status": str(state).strip().lower(),
        "prev_run_timestamp": timestamp,
        "prev_run_datetime": when,
        "last_error": _sanitize(error),
    }
    if error:
        values["last_failure_timestamp"] = timestamp
    elif str(state).strip().lower() in {"idle", "waiting", "succeeded"}:
        values["last_success_timestamp"] = timestamp
    _upsert_history(engine, WORKER_PREFIX + str(worker).strip().lower(), values)


def get_worker_health(engine=None, *, now=None, stale_after=120):
    """Return durable heartbeat state with an explicit current liveness projection."""
    now = float(now if now is not None else time.time())
    rows = queries.get_health_history_rows(engine, WORKER_PREFIX)
    result = {}
    for row in rows:
        worker = row["JobName"][len(WORKER_PREFIX) :]
        last = row.get("prev_run_timestamp")
        state = str(row.get("status") or "unknown").lower()
        fresh = last is not None and now - float(last) <= float(stale_after)
        alive = bool(fresh and state != "stopped")
        result[worker] = {
            "state": state,
            "alive": alive,
            "live": alive,
            "healthy": bool(alive and state != "failed"),
            "last_heartbeat": last,
            "last_success": row.get("last_success_timestamp"),
            "last_failure": row.get("last_failure_timestamp"),
            "last_error": _sanitize(row.get("last_error")),
        }
    return result


def get_maintenance_health(engine=None):
    """Return the persistent fence/drain state while remaining fail-closed."""
    try:
        from comicarr.app.acquisition.maintenance import MaintenanceController

        status = MaintenanceController(engine).status()
        return {
            "blocked": bool(status.active or runtime.current().acquisition_workers_blocked),
            "reason": status.reason or runtime.current().acquisition_block_reason,
            "owner": status.owner,
            "run_id": status.run_id,
            "epoch": status.epoch,
            "heartbeat_at": status.heartbeat_at,
            "active_leases": status.active_leases,
            "drained": status.drained,
        }
    except Exception as e:
        return {
            "blocked": True,
            "reason": "maintenance_health_unavailable",
            "owner": None,
            "run_id": None,
            "epoch": None,
            "heartbeat_at": None,
            "active_leases": None,
            "drained": False,
            "error": _sanitize(e),
        }


def _waits_for_folder(config, routes):
    from comicarr.app.downloads.left_behind import waits_for_a_folder

    try:
        return waits_for_a_folder(config, routes)
    except Exception:
        return False


def get_search_health(config, *, engine=None, provider_blocklist=None, routes_only=False):
    """Read live route readiness and, by default, all diagnostic summaries."""
    engine = engine or get_engine()
    try:
        raw_provider_stats = queries.get_provider_stats(engine)
    except Exception:
        raw_provider_stats = []
    provider_stats = [
        {
            "id": row.get("id"),
            "provider": _sanitize(row.get("provider")),
            "type": _sanitize(row.get("type")),
            "lastrun": row.get("lastrun"),
            "active": row.get("active"),
            "hits": row.get("hits"),
        }
        for row in raw_provider_stats
    ]
    maintenance = get_maintenance_health(engine)
    try:
        route_rows = queries.get_health_history_rows(engine, ROUTE_PREFIX)
    except Exception:
        route_rows = []
    route_history = {row["JobName"][len(ROUTE_PREFIX) :].lower(): row for row in route_rows}
    routes = build_route_readiness(
        config,
        provider_stats=raw_provider_stats,
        provider_blocklist=provider_blocklist,
        maintenance=maintenance,
        route_history=route_history,
    )
    if routes_only:
        return {"routes": routes, "viable_route": has_viable_route(routes)}

    try:
        acquisition = get_acquisition_health(engine)
    except Exception as e:
        acquisition = {"unavailable": {"reason": "schema_unavailable", "error": _sanitize(e)}}
    try:
        workers = get_worker_health(engine)
    except Exception as e:
        workers = {
            "unavailable": {
                "state": "unavailable",
                "alive": False,
                "live": False,
                "healthy": False,
                "last_error": _sanitize(e),
            }
        }
    return {
        "providers": provider_stats,
        "routes": routes,
        "viable_route": has_viable_route(routes),
        "waits_for_folder": _waits_for_folder(config, routes),
        "acquisition": acquisition,
        "workers": workers,
        "maintenance": maintenance,
        "missing_libraries": sorted(runtime.current().missing_libraries),
        "blocked_producer_count": sum(
            item.get("deferred", 0) for item in acquisition.values() if isinstance(item, dict)
        ),
    }
