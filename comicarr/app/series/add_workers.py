#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The mass-add and refresh worker queues.

Moved from ``comicarr/importer.py`` (#1464). ``queue_series_adds`` was
``importer_thread``, ``queue_issue_wants`` was ``issue_watcher_thread``,
``queue_refreshes`` was ``refresh_thread`` and ``run_mass_add_queue`` was
``addvialist``. The refresh worker itself is
``app/series/watchlist_refresh.run_refresh_queue``.
"""

import collections
import contextlib
import datetime
import re
import threading
import time
import uuid
from collections.abc import Mapping

from comicarr.app.core import logger, runtime
from comicarr.app.series import comic_add, watchlist_refresh
from comicarr.app.series.add_activity import emit_add_activity


def _mass_add_runtime_context():
    """Return the active canonical runtime, if the process has one."""
    from comicarr.app.core.runtime import get_runtime_if_initialized

    ctx = get_runtime_if_initialized()
    return ctx if ctx is not None and not ctx.disposed else None


def _set_mass_add_pool(ctx, pool):
    """Publish the mass-add worker reference on the runtime context."""
    (ctx if ctx is not None else runtime.current()).mass_add_pool = pool


def _set_mass_refresh_pool(ctx, pool):
    """Publish the mass-refresh worker reference on the runtime context."""
    (ctx if ctx is not None else runtime.current()).mass_refresh_pool = pool


_ADD_PAUSE_SECONDS = 3


def _pause_between_adds():
    """Keep adds apart. The first one after a quiet time has nothing to wait for."""
    ended = runtime.current().last_series_add_ended
    if ended is not None:
        time.sleep(max(0, ended + _ADD_PAUSE_SECONDS - time.monotonic()))


@contextlib.contextmanager
def _adding(comicid):
    """Name the series being added while it runs, see ``is_being_added``."""
    ctx = runtime.current()
    ctx.series_being_added = re.sub("^4050-", "", str(comicid))
    try:
        yield
    finally:
        ctx.series_being_added = None
        ctx.last_series_add_ended = time.monotonic()


def is_being_added(comicid):
    """True while the mass-add worker is on this series.

    A refresh or a delete now would work on the rows the add is still writing.
    """
    return runtime.current().series_being_added == str(comicid)


def is_add_pending(comicid):
    """True while an add of this series waits for the mass-add worker or runs."""
    ctx = _mass_add_runtime_context()
    add_list = ctx.add_list if ctx is not None else runtime.current().add_list
    with add_list.mutex:
        waiting = [str(item["comicid"]) for item in add_list.queue if item != "exit"]
    return str(comicid) in [re.sub("^4050-", "", waiting_id) for waiting_id in waiting] or is_being_added(comicid)


def run_mass_add_queue(seriesQueue, issueWantQueue):
    while True:
        if seriesQueue.qsize() >= 1:
            _pause_between_adds()
            upcoming = seriesQueue.queue[0]
            if upcoming != "exit":
                # Named before it leaves the queue, so that ``is_add_pending`` never misses it.
                runtime.current().series_being_added = re.sub("^4050-", "", str(upcoming["comicid"]))
            item = seriesQueue.get(True)
            if item == "exit":
                break
            seriesyear = item.get("seriesyear")
            if item["comicname"] is not None:
                if seriesyear is not None:
                    logger.info(
                        "[MASS-ADD][1/%s] Now adding %s (%s) [%s] "
                        % (seriesQueue.qsize() + 1, item["comicname"], seriesyear, item["comicid"])
                    )
                else:
                    logger.info(
                        "[MASS-ADD][1/%s] Now adding %s [%s] "
                        % (seriesQueue.qsize() + 1, item["comicname"], item["comicid"])
                    )
            else:
                logger.info("[MASS-ADD][1/%s] Now adding ComicID: %s " % (seriesQueue.qsize() + 1, item["comicid"]))

            with _adding(item["comicid"]):
                try:
                    add_kwargs = {}
                    if "suppress_addall" in item.keys():
                        add_kwargs["suppress_addall"] = item["suppress_addall"]
                    if item.get("location"):
                        add_kwargs["location"] = item["location"]
                    if item.get("announce"):
                        add_kwargs["announce"] = True
                    result = comic_add.add_comic(item["comicid"], **add_kwargs)
                    _report_unfinished_add(item["comicid"], item.get("comicname"), result)
                    if item.get("want"):
                        # Riding on the add item keeps the want behind its add with
                        # no second queue for the worker to retire past.
                        comic_add.mark_series_wanted(re.sub("^4050-", "", str(item["comicid"])))
                except Exception as e:
                    logger.error("[MASS-ADD] Failed adding %s: %s" % (item["comicid"], e))
                    emit_add_activity("failed", item["comicid"], comicname=item.get("comicname"), reason_detail=str(e))
        elif issueWantQueue.qsize() > 0:
            time.sleep(1)
            issueItem = issueWantQueue.get(True)
            comic_add.mark_issue_wanted(issueItem)
        elif _run_library_import(seriesQueue):
            continue
        elif mass_add_worker_should_retire(seriesQueue, issueWantQueue):
            break
    return False


def _run_library_import(series_queue):
    """Add the next series a library import is waiting for; False when none is."""
    try:
        item = _next_library_import()
        if item is None:
            return False
        _add_library_import(item)
    except Exception as e:
        logger.error("[MASS-ADD] The library import could not use the database and will try again: %s" % e)
        for _ in range(10):
            if series_queue.empty():
                time.sleep(3)
    return True


def _next_library_import():
    """The next series a library import is waiting to add, or ``None``."""
    from comicarr.app.acquisition.runs import RunLedger

    if not runtime.current().library_import_open:
        return None
    ledger = RunLedger()
    item = ledger.next_accepted_item("add")
    if item is None and _requeue_interrupted_imports(ledger):
        item = ledger.next_accepted_item("add")
    return item


def _requeue_interrupted_imports(ledger):
    """Queue again each series whose outcome was never recorded. Returns how many.

    Call it only while no add is running. The cause is a stopped process or a
    database that failed right after the add.
    """
    from comicarr.app.acquisition.models import ItemOutcome

    requeued = 0
    for item in ledger.list_recoverable_items("add"):
        if item["state"] != ItemOutcome.RUNNING.value:
            continue
        if ledger.claim_recovery(item):
            ledger.record_requeue(item["run_id"], "series", item["entity_id"], reason="worker restart", replay=True)
            requeued += 1
        else:
            emit_add_activity(
                "failed",
                item["entity_id"],
                comicname=item["payload"]["comicname"],
                reason_detail="Comicarr stopped several times while adding this series.",
            )
    return requeued


def _report_unfinished_add(comicid, name, result):
    """Tell the operator about an add that stopped early; return why, or None when it is complete."""
    result = result if isinstance(result, dict) else {}
    if result.get("status") == "complete":
        return None
    error = result.get("error")
    # A failed metadata fetch and a refused duplicate already told the operator.
    if not result.get("reported") and result.get("status") != "duplicate":
        detail = error or "The add did not finish. See the server log for details."
        emit_add_activity("failed", comicid, comicname=name, reason_detail=detail)
    return error or ("metadata_fetch_failed" if result.get("reported") else "add_unfinished")


def _add_library_import(item):
    """Add one series a library import picked, and record how it went."""
    from comicarr.app.acquisition.models import ItemOutcome
    from comicarr.app.acquisition.runs import RunLedger

    comicid, name = item["entity_id"], item["payload"]["comicname"]
    ledger = RunLedger()
    if not ledger.claim_item(item["run_id"], "series", comicid):
        return
    logger.info("[MASS-ADD] Now adding %s [%s] from a library import" % (name, comicid))
    failure = None
    try:
        with _adding(comicid):
            result = comic_add.add_comic(comicid)
        failure = _report_unfinished_add(comicid, name, result)
    except Exception as e:
        failure = str(e) or type(e).__name__
        emit_add_activity("failed", comicid, comicname=name, reason_detail=failure)
    if failure:
        logger.error("[MASS-ADD] Failed adding %s [%s]: %s" % (name, comicid, failure))
    outcome = ItemOutcome.FAILED if failure else ItemOutcome.SUCCEEDED
    try:
        ledger.record_outcome(item["run_id"], "series", comicid, outcome, reason=failure)
    except ValueError:
        logger.info("[MASS-ADD] %s [%s] was stopped on Activity after its add had begun" % (name, comicid))


_MASS_ADD_WORKER_LOCK = threading.RLock()


def mass_add_worker_should_retire(series_queue, issue_queue):
    """Atomically decide whether an idle mass-add worker may exit.

    Producers hold the same lock while enqueueing and checking liveness, so an
    add cannot land between the worker's empty check and its retirement and
    then sit on the queue with no worker to run it (#1322).
    """
    with _MASS_ADD_WORKER_LOCK:
        if not series_queue.empty() or not issue_queue.empty():
            return False
        try:
            if _next_library_import() is not None:
                return False
        except Exception:
            # The worker loop reads again, and waits when it still fails.
            return False
        runtime.current().library_import_open = False
        ctx = _mass_add_runtime_context()
        worker = ctx.mass_add_pool if ctx is not None else runtime.current().mass_add_pool
        if worker is threading.current_thread():
            _set_mass_add_pool(ctx, None)
        return True


def _mass_add_worker_alive():
    ctx = _mass_add_runtime_context()
    pool = ctx.mass_add_pool if ctx is not None else runtime.current().mass_add_pool
    return pool is not None and getattr(pool, "is_alive", lambda: False)()


def queue_series_adds(serieslist):

    if type(serieslist) != list:
        serieslist = [(serieslist)]

    with _MASS_ADD_WORKER_LOCK:
        ctx = _mass_add_runtime_context()
        add_list = ctx.add_list if ctx is not None else runtime.current().add_list
        issue_watch_list = ctx.issue_watch_list if ctx is not None else runtime.current().issue_watch_list

        for series in serieslist:
            add_list.put(series)

        if _mass_add_worker_alive():
            logger.info(
                "[MASS-ADD] Mass-add thread already running. Adding an additional %s items to existing queue"
                % len(serieslist)
            )
            return

        logger.info("[MASS-ADD] Mass-add thread not started. Started & submitting.")
        pool = threading.Thread(target=run_mass_add_queue, args=(add_list, issue_watch_list), name="mass-add")
        _set_mass_add_pool(ctx, pool)
        pool.start()


def _start_library_import():
    runtime.current().library_import_open = True
    # Adds nothing to add_list; starts the worker when none is running.
    queue_series_adds([])


def queue_library_import(serieslist):
    """Record the series a library import picked and let the mass-add worker add them.

    They wait in the run ledger instead of ``add_list``, so a restart does not
    lose them and a single add made meanwhile does not wait behind them.
    """
    from comicarr.app.acquisition.models import DispatchState
    from comicarr.app.acquisition.runs import RunLedger

    ledger = RunLedger()
    with _MASS_ADD_WORKER_LOCK:
        waiting = {item["entity_id"] for item in ledger.list_recoverable_items("add")}
        payloads = [series for series in serieslist if series["comicid"] not in waiting]
        if payloads:
            run_id = str(uuid.uuid4())
            ledger.create_run(run_id, command_kind="add", trigger="library_import", scope_type="series_batch")
            ledger.record_dispatch(run_id, DispatchState.ACCEPTED)
            ledger.accept_series(run_id, payloads)
        _start_library_import()


def resume_library_imports():
    """After a restart, carry on with the library imports that had not finished."""
    from comicarr.app.acquisition.runs import RunLedger

    ledger = RunLedger()
    with _MASS_ADD_WORKER_LOCK:
        if _mass_add_worker_alive():
            return 0
        _requeue_interrupted_imports(ledger)
        waiting = len(ledger.list_recoverable_items("add"))
        if waiting:
            _start_library_import()
    return waiting


_LIBRARY_IMPORT_SHOWN_FOR = datetime.timedelta(days=1)
_LIBRARY_IMPORT_FAILURES_SHOWN = 20


def _recent_library_import():
    """The latest item of each series in the imports still running or finished lately."""
    from comicarr.app.acquisition.runs import RunLedger

    since = datetime.datetime.now(datetime.timezone.utc) - _LIBRARY_IMPORT_SHOWN_FOR
    items = RunLedger().list_recent_items("add", since.isoformat())
    return list({item["entity_id"]: item for item in items}.values())


def _failed_imports(items):
    return [item for item in items if item["state"] in ("failed", "quarantined")]


def library_import_status():
    """What the Import page shows: how far the import is and what it could not add."""
    items = _recent_library_import()
    states = collections.Counter(item["state"] for item in items)
    failed = _failed_imports(items)
    return {
        "waiting": states["accepted"] + states["running"],
        "added": states["succeeded"],
        "stopped": states["cancelled"],
        "failed": len(failed),
        "failures": [
            {"comicid": item["entity_id"], "name": item["payload"]["comicname"], "reason": item["reason"]}
            for item in failed[:_LIBRARY_IMPORT_FAILURES_SHOWN]
        ],
    }


def stop_library_import():
    """Drop the series still waiting. The one being added finishes."""
    from comicarr.app.acquisition.runs import RunLedger

    stopped = RunLedger().cancel_accepted_items("add")
    logger.info("[MASS-ADD] Library import stopped with %s series still waiting" % stopped)
    return {"stopped": stopped}


def retry_library_import():
    """Queue the series the recent imports could not add once more."""
    payloads = [item["payload"] for item in _failed_imports(_recent_library_import())]
    if payloads:
        queue_library_import(payloads)
    return {"queued": len(payloads)}


def queue_issue_wants(issuelist):

    with _MASS_ADD_WORKER_LOCK:
        ctx = _mass_add_runtime_context()
        issue_watch_list = ctx.issue_watch_list if ctx is not None else runtime.current().issue_watch_list
        for issue in issuelist:
            issue_watch_list.put(issue)


_REFRESH_WORKER_LOCK = threading.RLock()


def _start_refresh_worker():
    """Start the on-demand worker under the same lock used for retirement."""
    with _REFRESH_WORKER_LOCK:
        ctx = _mass_add_runtime_context()
        worker = ctx.mass_refresh_pool if ctx is not None else runtime.current().mass_refresh_pool
        if worker is not None and getattr(worker, "is_alive", lambda: False)():
            return False
        logger.info("[MASS-REFRESH] Mass-refresh thread not started. Started & submitting.")
        refresh_queue = ctx.refresh_queue if ctx is not None else runtime.current().refresh_queue
        worker = threading.Thread(
            target=watchlist_refresh.run_refresh_queue, args=(refresh_queue,), name="mass-refresh"
        )
        _set_mass_refresh_pool(ctx, worker)
        worker.start()
        return True


def refresh_worker_should_retire(refresh_queue):
    """Atomically decide whether an idle refresh worker may exit.

    Producers hold the same lock while enqueueing and checking liveness, so a
    command cannot land between the worker's empty check and its retirement.
    """
    with _REFRESH_WORKER_LOCK:
        if not refresh_queue.empty():
            return False
        ctx = _mass_add_runtime_context()
        worker = ctx.mass_refresh_pool if ctx is not None else runtime.current().mass_refresh_pool
        if worker is threading.current_thread():
            _set_mass_refresh_pool(ctx, None)
        return True


def _handoff_refresh_items(queue_items, *, start_worker, maintenance=None):
    from comicarr.app.acquisition.maintenance import MaintenanceController

    if not queue_items:
        return
    controller = maintenance or MaintenanceController()
    with controller.lease(
        "refresh-producer",
        work_kind="refresh_queue_handoff",
        entity_type="run",
        entity_id=queue_items[0]["run_id"],
    ) as lease:
        controller.assert_lease_current(lease)
        with _REFRESH_WORKER_LOCK:
            ctx = _mass_add_runtime_context()
            refresh_queue = ctx.refresh_queue if ctx is not None else runtime.current().refresh_queue
            for queue_item in queue_items:
                refresh_queue.put(queue_item)
            if start_worker:
                _start_refresh_worker()


def _refresh_payload(raw_values):
    if not isinstance(raw_values, Mapping):
        raise ValueError("refresh command must be an object")
    values = {str(key).lower(): value for key, value in raw_values.items()}
    comicid = values.get("comicid")
    if comicid in (None, ""):
        raise ValueError("refresh command is missing comicid")
    payload = {
        "comicid": str(comicid),
        "comicname": values.get("comicname"),
        "seriesyear": values.get("seriesyear"),
    }
    for field in ("r_mode", "calledfrom", "serieslast_updated", "manual_comicid"):
        if field in values:
            payload[field] = values[field]
    return payload


def queue_refreshes(
    serieslist,
    *,
    ledger=None,
    run_id=None,
    trigger="refresh_thread",
    start_worker=True,
    maintenance=None,
):
    """Persist refresh obligations before handing them to the worker queue."""
    from comicarr.app.acquisition.models import DispatchState
    from comicarr.app.acquisition.runs import RunLedger

    if not isinstance(serieslist, list):
        serieslist = [serieslist]
    if not serieslist:
        return None

    ledger = ledger or RunLedger()
    effective_run_id = str(run_id or uuid.uuid4())
    ledger.create_run(effective_run_id, command_kind="refresh", trigger=trigger, scope_type="series_batch")
    queued = []
    for raw_item in serieslist:
        payload = _refresh_payload(raw_item)
        ledger.accept_item(
            effective_run_id,
            entity_type="series",
            entity_id=payload["comicid"],
            payload=payload,
        )
        queue_item = {**payload, "run_id": effective_run_id}
        queued.append(queue_item)
    try:
        _handoff_refresh_items(queued, start_worker=start_worker, maintenance=maintenance)
    except Exception:
        ledger.record_dispatch(effective_run_id, DispatchState.ERROR)
        raise
    ledger.record_dispatch(effective_run_id, DispatchState.ACCEPTED)
    return effective_run_id


def replay_refresh_obligations(*, ledger=None, start_worker=True, maintenance=None):
    """Restore accepted/running refresh obligations after a process restart."""
    from comicarr.app.acquisition.models import DispatchState, ItemOutcome
    from comicarr.app.acquisition.runs import RunLedger

    ledger = ledger or RunLedger()
    queue_items = []
    replayed_run_ids = set()
    for item in ledger.list_recoverable_items("refresh"):
        run_id = item["run_id"]
        entity_id = item["entity_id"]
        if not ledger.claim_recovery(item):
            continue
        try:
            payload = _refresh_payload(item["payload"] or {})
        except ValueError as e:
            ledger.record_outcome(run_id, "series", entity_id, ItemOutcome.QUARANTINED, reason=str(e))
            continue
        if item["state"] == ItemOutcome.RUNNING.value:
            ledger.record_requeue(run_id, "series", entity_id, reason="worker restart", replay=True)
        queue_items.append({**payload, "run_id": run_id})
        replayed_run_ids.add(run_id)
    _handoff_refresh_items(queue_items, start_worker=start_worker, maintenance=maintenance)
    for run_id in replayed_run_ids:
        ledger.record_dispatch(run_id, DispatchState.ACCEPTED)
    return len(queue_items)
