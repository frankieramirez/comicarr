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
import os
import re
import threading
import time
import uuid
from collections.abc import Mapping

from sqlalchemy import select

from comicarr.app.core import db, logger, pacing, runtime
from comicarr.app.core.tables import comics
from comicarr.app.core.workers import start_background_thread
from comicarr.app.metadata import cv, rate_limiter
from comicarr.app.metadata.cv_shared import SharedReads
from comicarr.app.search import mb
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
    from comicarr.app.manga import mangadex_ahead

    ctx = runtime.current()
    ctx.series_being_added = re.sub("^4050-", "", str(comicid))
    try:
        yield
    finally:
        ctx.series_being_added = None
        mangadex_ahead.add_ended()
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
    shared, covers = SharedReads(), _Covers()
    while True:
        if seriesQueue.qsize() >= 1:
            upcoming = seriesQueue.queue[0]
            if upcoming != "exit":
                _pause_between_adds()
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
        elif _run_library_import((seriesQueue, issueWantQueue), shared, covers):
            continue
        elif mass_add_worker_should_retire(seriesQueue, issueWantQueue):
            break
    return False


class _Covers:
    """Fetches the covers that library adds left out, beside the adds, one at a time.

    ``finish_add`` fetches those it did not get to.
    """

    def __init__(self):
        self._waiting = collections.deque()
        self._thread = None

    def fetch(self, comicid):
        self._waiting.append(comicid)
        if self._thread is None or not self._thread.is_alive():
            self._thread = start_background_thread(self._run, name="library-covers")

    def _run(self):
        # The short wait lets a finish_add that is held up by a cover go first.
        while self._waiting and not pacing.stopped_within(0.05):
            comic_add.fetch_cover(self._waiting.popleft())


@rate_limiter.standing_back()
def _run_library_import(queues, shared, covers):
    """Take the next step of a library import; False when none is waiting.

    A step is one shared request, one add, or the end of one, so that what a
    person puts in ``queues`` meanwhile waits for no more than that.
    """
    try:
        item = _next_library_import()
        if item is None:
            return False
        if _waits_for_comicvine(item):
            # Short, so that a single add made meanwhile does not wait.
            time.sleep(3)
            return True
        if item["command_kind"] == "finish_add":
            _finish_library_import(item, queues)
            return True
        started = time.monotonic()
        if not shared.read_next(item["entity_id"], _waiting_library_imports):
            _add_library_import(item, shared, covers)
        elif cv.limit_reached_since(started):
            _start_comicvine_wait()
    except Exception as e:
        logger.error("[MASS-ADD] The library import could not use the database and will try again: %s" % e)
        for _ in range(10):
            if queues[0].empty():
                time.sleep(3)
    return True


def _next_library_import():
    """The next series a library import is waiting to add, or ``None``."""
    from comicarr.app.acquisition.runs import RunLedger

    if not runtime.current().library_import_open:
        return None
    ledger = RunLedger()

    def next_accepted():
        return ledger.next_accepted_item("add") or ledger.next_accepted_item("finish_add")

    item = next_accepted()
    if item is None and _requeue_interrupted_imports(ledger):
        item = next_accepted()
    return item


def _waiting_library_imports():
    """The IDs of the ComicVine series that library imports still have to add, in order."""
    from comicarr.app.acquisition.runs import RunLedger

    items = RunLedger().list_recoverable_items("add")
    return [item["entity_id"] for item in items if item["state"] == "accepted" and item["entity_id"].isdecimal()]


def _requeue_interrupted_imports(ledger):
    """Queue again each series whose outcome was never recorded. Returns how many.

    Call it only while no add is running. The cause is a stopped process or a
    database that failed right after the add.
    """
    from comicarr.app.acquisition.models import ItemOutcome

    requeued = 0
    for item in ledger.list_recoverable_items("add") + ledger.list_recoverable_items("finish_add"):
        if item["state"] != ItemOutcome.RUNNING.value:
            continue
        if ledger.claim_recovery(item):
            ledger.record_requeue(item["run_id"], "series", item["entity_id"], reason="worker restart", replay=True)
            requeued += 1
        elif item["command_kind"] == "add":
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


def _can_finish_later(comicid):
    """Whether the cover and the annuals of a series can follow its add."""
    config = runtime.current().config
    return bool(
        config
        and comicid.isdecimal()  # a ComicVine series
        # These want the cover in the series folder, or the annuals in the search that ends an add.
        and not (config.COMIC_COVER_LOCAL or config.COVER_FOLDER_LOCAL or config.ALTERNATE_LATEST_SERIES_COVERS)
        and not (config.AUTOWANT_ALL and config.ANNUALS_ON)
    )


def _import_folder(item):
    """The folder a scan found this series in, or ``None`` when the add has to choose one."""
    from comicarr.app.series.location import SeriesLocationError, validate_series_folder

    folder = item["payload"].get("folder")
    if not folder or not os.path.isdir(folder):
        return None
    try:
        return validate_series_folder(folder, runtime.current().config, comic_id=item["entity_id"])
    except SeriesLocationError as e:
        logger.warn("[MASS-ADD] Not using the scanned folder of %s: %s" % (item["entity_id"], e))
        return None


def _unpin_default_folder(comicid):
    """Show no custom folder for a series that a scan found where an add would put it."""
    from comicarr.app.series import location

    series = db.select_one(select(comics).where(comics.c.ComicID == comicid))
    if not location.is_location_override(series):
        return
    default = location.default_series_location(series)
    if default and os.path.normpath(default) == os.path.normpath(series["ComicLocation"]):
        db.upsert("comics", {"dirlocked": 0}, {"ComicID": comicid})


def _start_comicvine_wait():
    runtime.current().library_import_waits_until = time.monotonic() + watchlist_refresh.LIMIT_WAIT


def _waits_for_comicvine(item):
    """Whether ComicVine's hourly limit holds this step of an import up. Manga series go on."""
    waits_until = runtime.current().library_import_waits_until
    return waits_until is not None and time.monotonic() < waits_until and item["entity_id"].isdecimal()


def _wait_for_comicvine(ledger, item):
    """Queue a series again that ComicVine's hourly limit stopped, and let the import wait."""
    logger.info(
        "[MASS-ADD] ComicVine's hourly limit is reached. The library import goes on with %s [%s] in %s minutes"
        % (item["payload"]["comicname"], item["entity_id"], watchlist_refresh.LIMIT_WAIT // 60)
    )
    _start_comicvine_wait()
    try:
        ledger.record_requeue(item["run_id"], "series", item["entity_id"], reason="comicvine_limit")
    except ValueError:
        logger.info("[MASS-ADD] %s was stopped on Activity after its add had begun" % item["entity_id"])


def _add_library_import(item, shared, covers):
    """Add one series a library import picked, and record how it went."""
    from comicarr.app.acquisition.models import ItemOutcome
    from comicarr.app.acquisition.runs import RunLedger
    from comicarr.app.manga import mangadex_ahead

    comicid, name = item["entity_id"], item["payload"]["comicname"]
    if not mangadex_ahead.import_reads.prepare(comicid):
        # Comicarr is stopping, and the next start goes on with this series.
        time.sleep(0.1)
        return
    ledger = RunLedger()
    if not ledger.claim_item(item["run_id"], "series", comicid):
        mangadex_ahead.add_ended()
        return
    logger.info("[MASS-ADD] Now adding %s [%s] from a library import" % (name, comicid))
    failure = None
    finish_later = _can_finish_later(comicid)
    started = time.monotonic()
    # A manga provider has no part in ComicVine's limit.
    may_wait = comicid.isdecimal() and item["attempt_count"] + 1 < watchlist_refresh.LIMIT_TRIES
    try:
        with _adding(comicid):
            folder = _import_folder(item)
            shared.hand_over(comicid)
            result = comic_add.add_comic(
                comicid,
                location=folder,
                finish_later=finish_later,
                limit_since=started if may_wait else None,
            )
            if folder:
                _unpin_default_folder(comicid)
        status = result.get("status") if isinstance(result, dict) else None
        if status != "complete" and may_wait and cv.limit_reached_since(started):
            _wait_for_comicvine(ledger, item)
            return
        failure = _report_unfinished_add(comicid, name, result)
    except Exception as e:
        failure = str(e) or type(e).__name__
        emit_add_activity("failed", comicid, comicname=name, reason_detail=failure)
    if failure:
        logger.error("[MASS-ADD] Failed adding %s [%s]: %s" % (name, comicid, failure))
    if finish_later:
        # Before the outcome, so a stop in between cannot lose it. A series
        # whose issues could not be stored still gets its cover.
        _queue_finish(ledger, item)
        covers.fetch(comicid)
    outcome = ItemOutcome.FAILED if failure else ItemOutcome.SUCCEEDED
    try:
        ledger.record_outcome(item["run_id"], "series", comicid, outcome, reason=failure)
    except ValueError:
        logger.info("[MASS-ADD] %s [%s] was stopped on Activity after its add had begun" % (name, comicid))


def _queue_finish(ledger, item):
    from comicarr.app.acquisition.models import DispatchState

    run_id = "%s-finish" % item["run_id"]
    ledger.create_run(run_id, command_kind="finish_add", trigger="library_import", scope_type="series_batch")
    if ledger.get_item(run_id, "series", item["entity_id"]) is None:
        ledger.record_dispatch(run_id, DispatchState.ACCEPTED)
        ledger.accept_series(run_id, [item["payload"]])


# ComicVine counts its request limit by the hour: tries this far apart outlast it.
_FINISH_TRIES = 7
_FINISH_PAUSE_SECONDS = 600


def _finish_library_import(item, queues):
    """Get the cover and the annuals of one added series. They are for later, so nothing is reported."""
    from comicarr.app.acquisition.models import ItemOutcome
    from comicarr.app.acquisition.runs import RunLedger

    ledger, comicid = RunLedger(), item["entity_id"]
    if not ledger.claim_item(item["run_id"], "series", comicid):
        return
    failure, again = None, False
    try:
        with _adding(comicid):
            comic_add.finish_add(comicid)
    except Exception as e:
        failure = str(e) or type(e).__name__
        again = isinstance(e, mb.ComicVineError) and item["attempt_count"] + 1 < _FINISH_TRIES
        logger.warn("[MASS-ADD] Could not search for the annuals of %s: %s" % (comicid, failure))
    try:
        if again:
            ledger.record_requeue(item["run_id"], "series", comicid, reason=failure)
            for _ in range(_FINISH_PAUSE_SECONDS // 3):
                if any(queue.qsize() for queue in queues) or ledger.next_accepted_item("add"):
                    break
                time.sleep(3)
        else:
            outcome = ItemOutcome.FAILED if failure else ItemOutcome.SUCCEEDED
            ledger.record_outcome(item["run_id"], "series", comicid, outcome, reason=failure)
    except ValueError:
        logger.info("[MASS-ADD] The end of the add of %s was stopped on Activity after it had begun" % comicid)


_MASS_ADD_WORKER_LOCK = threading.RLock()


def mass_add_worker_should_retire(series_queue, issue_queue):
    """Atomically decide whether an idle mass-add worker may exit.

    Producers hold the same lock while enqueueing and checking liveness, so an
    add cannot land between the worker's empty check and its retirement and
    then sit on the queue with no worker to run it (#1322).
    """
    from comicarr.app.manga import mangadex_ahead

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
        mangadex_ahead.import_reads.forget()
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
        if waiting or ledger.next_accepted_item("finish_add"):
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


# So many refreshes may be in front of the others. Someone who asks for hundreds
# gets the rest in the order of the queue, or a single one would wait for all of them.
MAX_REFRESHES_AHEAD = 10


def refresh_sooner(comicids):
    """Move the waiting refreshes of these series before those that nobody asked for.

    They go behind the ones moved earlier. The order is not kept over a restart.
    """
    ctx = _mass_add_runtime_context()
    refresh_queue = (ctx if ctx is not None else runtime.current()).refresh_queue
    mutex = getattr(refresh_queue, "mutex", None)
    if mutex is None or len(comicids) > MAX_REFRESHES_AHEAD:
        return
    with mutex:
        waiting = refresh_queue.queue
        ahead = 0
        for position, item in enumerate(list(waiting)):
            if not isinstance(item, Mapping):
                continue
            if position == ahead and item.get("asked_for"):
                ahead += 1
            elif ahead < MAX_REFRESHES_AHEAD and str(item.get("comicid")) in comicids:
                del waiting[position]
                waiting.insert(ahead, {**item, "asked_for": True})
                ahead += 1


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
