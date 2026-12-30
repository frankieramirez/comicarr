#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Activity Center read service — shapes query results for HTTP handlers."""

from comicarr.app.acquisition.models import ItemOutcome
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.activity import queries
from comicarr.app.activity.producers import emit_search_cancelled
from comicarr.app.core import logger
from comicarr.app.downloads import grabs, journal
from comicarr.app.downloads import queries as dl_queries


def get_timeline(limit=None, offset=None, scope_type=None, scope_id=None):
    """Paginated narrative timeline events (not pre-grouped stories)."""
    return queries.list_timeline_events(
        limit=limit,
        offset=offset,
        scope_type=scope_type,
        scope_id=scope_id,
    )


def get_status():
    """Open-work counts for the global quiet-counts status indicator."""
    return queries.get_open_work_counts()


def get_in_flight():
    """Rows counted as in-flight — same membership as ``get_status()['in_flight']``."""
    items = queries.list_in_flight_items()
    stuck = sum(1 for item in items if item["stuck"])
    return {"results": items, "total": len(items), "stuck": stuck, "moving": len(items) - stuck}


class InFlightCancelError(ValueError):
    """Operator cancel could not be applied to the named in-flight item."""

    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.status_code = status_code


def cancel_in_flight(kind, item_id=None, release_key=None, actor=None):
    """Stop an in-flight run item or journal row into the existing cancelled state.

    ``actor`` names who asked when it was not the web UI (``"mcp"``); it lands
    on the run item's ``search.cancelled`` row.
    """
    kind = str(kind or "").strip().lower()
    if kind == "run":
        if item_id in (None, ""):
            raise InFlightCancelError("item_id is required for a run item")
        ledger = RunLedger()
        try:
            item = ledger.get_item_by_id(item_id)
        except (TypeError, ValueError) as e:
            raise InFlightCancelError("item_id is invalid") from e
        if item is None:
            raise InFlightCancelError("in-flight item not found", status_code=404)
        current = ItemOutcome(item["state"])
        if current.terminal:
            raise InFlightCancelError("item is no longer in flight", status_code=409)
        ledger.record_outcome(
            item["run_id"],
            item["entity_type"],
            item["entity_id"],
            ItemOutcome.CANCELLED,
            reason="cancelled_by_operator",
        )
        try:
            # The narrative row says that a search stopped, which an import is not.
            if item["command_kind"] not in ("add", "finish_add"):
                emit_search_cancelled(
                    item["entity_type"],
                    item["entity_id"],
                    label=item.get("entity_id"),
                    actor=actor,
                )
        except Exception as e:
            logger.fdebug("[ACTIVITY] search.cancelled emit skipped: %s" % e)
        updated = ledger.get_item_by_id(item["item_id"])
        return {
            "ok": True,
            "kind": "run",
            "item_id": item["item_id"],
            "state": (updated or {}).get("state") or ItemOutcome.CANCELLED.value,
        }

    if kind == "journal":
        key = str(release_key or "").strip()
        if not key:
            raise InFlightCancelError("release_key is required for a journal item")
        row = journal.read_one(key)
        if row is None:
            raise InFlightCancelError("in-flight item not found", status_code=404)
        if journal.is_terminal(row.get("stage")):
            raise InFlightCancelError("item is no longer in flight", status_code=409)
        payload = journal.load_payload(row.get("payload_json"))
        won = journal.record_transition(
            key,
            journal.CANCELLED,
            payload=payload,
            issueid=row.get("issueid"),
            provider=row.get("provider"),
            downloader_type=row.get("downloader_type"),
        )
        if not won:
            raise InFlightCancelError("item is no longer in flight", status_code=409)
        try:
            if row.get("downloader_type") == "ddl":
                # After a restart it can wait for the download worker again.
                dl_queries.drop_queued_ddl((payload or {}).get("ddl_id") or (payload or {}).get("id"))
            grabs.release_stopped(row, payload or {})
        except Exception as e:
            # The download is stopped all the same.
            logger.error("[ACTIVITY] Could not release the issue of the stopped download %s: %s" % (key, e))
        return {
            "ok": True,
            "kind": "journal",
            "release_key": key,
            "state": journal.CANCELLED,
        }

    raise InFlightCancelError("kind must be run or journal")
