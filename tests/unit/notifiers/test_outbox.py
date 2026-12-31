#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Imports and grabs hand their messages over; one background thread sends them in order."""

import ast
import asyncio
import inspect
import io
import json
import os
import threading
import types
import zipfile
from unittest.mock import MagicMock

import pytest
from PIL import Image
from urllib3.exceptions import NewConnectionError

from comicarr.app import main
from comicarr.app.core import lifecycle, runtime
from comicarr.app.core.context import AppContext
from comicarr.app.downloads import postprocess_pipeline as pipeline
from comicarr.app.library import getimage
from comicarr.app.metadata import tagging
from comicarr.app.notifications import service
from comicarr.app.search import engine

WAIT = 10


class _Hook:
    """A webhook that answers only once it is opened, and records what it got."""

    def __init__(self):
        self.answers = threading.Event()
        self.reached = threading.Event()
        self.got = []

    def post(self, _url, **kwargs):
        self.reached.set()
        assert self.answers.wait(WAIT)
        self.got.append(kwargs)
        return types.SimpleNamespace(status_code=204, text="")

    def texts(self):
        return [json.loads(k["data"] if "data" in k else k["files"]["payload_json"][1])["content"] for k in self.got]


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    context = AppContext(data_dir=str(tmp_path), log_level=0)
    monkeypatch.setattr(runtime, "_bootstrap", context)
    monkeypatch.setattr(runtime, "_runtime", None)
    values = {"%s_ENABLED" % name: False for name in service.SERVICES}
    values.update(
        DISCORD_ENABLED=True,
        DISCORD_ONSNATCH=True,
        DISCORD_WEBHOOK_URL="http://hook.invalid",
        PUSHOVER_IMAGE=False,
        TELEGRAM_IMAGE=False,
        CACHE_DIR=str(tmp_path),
    )
    context.config = types.SimpleNamespace(**values)
    monkeypatch.setattr(service, "SEND_GAP", 0)
    return context


@pytest.fixture
def hook(ctx, monkeypatch):
    hook = _Hook()
    monkeypatch.setattr(service.requests, "post", hook.post)
    yield hook
    hook.answers.set()
    _sent()


def _sent():
    pause = threading.Event()
    for _ in range(WAIT * 100):
        if not service.pending():
            return
        pause.wait(0.01)
    pytest.fail("the outbox was not emptied")


def _comic(path):
    page = io.BytesIO()
    Image.effect_noise((900, 1400), 40).convert("RGB").save(page, "JPEG")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("page 000.jpg", page.getvalue())
    return str(path)


def _item(path):
    return pipeline.PostProcessNotification("Saga", "2012", "1", path, "I1")


def _import(path, number="1"):
    """Run the notify step of an import the way every import does."""
    deps = types.SimpleNamespace(read_cover=getimage.read_cover)
    run = types.SimpleNamespace(module="[POST-PROCESSING]")
    pipeline._notify(
        run,
        deps,
        None,
        series="Saga",
        issue_year="2012",
        issue_number=number,
        placed_path=path,
        issue_id="I1",
    )


def test_an_import_goes_on_while_the_service_is_silent_and_its_cover_is_safe(hook, tmp_path):
    first, second = _comic(tmp_path / "1.cbz"), _comic(tmp_path / "2.cbz")
    pictures = [getimage.extract_image(path, single=True)["rawImage"] for path in (first, second)]

    _import(first, "1")
    assert hook.reached.wait(WAIT)
    _import(second, "2")
    # Both imports are over and nothing was answered. Now the files go away.
    assert hook.got == []
    os.remove(first)
    os.remove(second)
    hook.answers.set()
    _sent()

    assert [text[-1] for text in hook.texts()] == ["1", "2"]
    assert [sent["files"]["file1"][1] for sent in hook.got] == pictures


def test_grabs_imports_and_tagging_errors_keep_their_order(hook, tmp_path):
    engine.notify_snatch("SABnzbd", "Saga", "2012", "1", "Indexer", False)
    tagging.sendnotify("Error - no tag.", "Saga 001.cbz", "[META-TAGGER]")
    _import(str(tmp_path / "gone.cbz"))
    engine.notify_snatch("SABnzbd", "Saga", "2012", "2", "Indexer", False)
    hook.answers.set()
    _sent()

    assert hook.texts() == [
        "Issue snatched!: Saga (2012) #1 from Indexer and SABnzbd",
        "Error - no tag.",
        "Comicarr has downloaded and post-processed: Saga (2012) #1",
        "Issue snatched!: Saga (2012) #2 from Indexer and SABnzbd",
    ]


def test_a_message_that_fails_does_not_stop_the_next(ctx):
    sent = []
    service.send_later(lambda: 1 / 0)
    service.send_later(sent.append, "next")
    _sent()
    assert sent == ["next"]


def test_without_a_service_nothing_is_queued(ctx, monkeypatch):
    ctx.config.DISCORD_ENABLED = False
    monkeypatch.setattr(ctx.background_workers, "start", MagicMock(side_effect=AssertionError))
    service.send_later(pytest.fail)
    assert service.pending() == 0


def test_no_number_of_waiting_messages_holds_an_import_back(hook, tmp_path, monkeypatch):
    monkeypatch.setattr(service, "CROWDED", 2)
    monkeypatch.setattr(service, "FULL", 4)
    path = _comic(tmp_path / "1.cbz")
    picture = getimage.extract_image(path, single=True)["rawImage"]
    numbers = [str(number) for number in range(1, 9)]

    for number in numbers:
        _import(path, number)
    assert hook.got == []
    hook.answers.set()
    _sent()

    assert [text[-1] for text in hook.texts()] == numbers
    assert [sent["files"]["file1"][1] for sent in hook.got] == [picture] * 8


def test_once_workers_are_refused_a_message_goes_out_on_the_spot(ctx):
    ctx.background_workers.close()
    sent = []
    service.send_later(lambda: sent.append(threading.current_thread()))
    assert sent == [threading.current_thread()]


@pytest.mark.asyncio
@pytest.mark.parametrize("answers", [True, False])
async def test_a_stop_sends_what_waits_but_does_not_wait_for_a_silent_service(ctx, hook, monkeypatch, answers):
    monkeypatch.setattr(main, "get_runtime", lambda: ctx)
    monkeypatch.setattr(main, "NOTIFICATION_DRAIN_TIMEOUT", WAIT if answers else 0.2)
    warned = []
    monkeypatch.setattr("comicarr.app.core.logger.warn", warned.append)
    lifespan = main.lifespan(MagicMock(state=types.SimpleNamespace()))
    await lifespan.__aenter__()
    for number in ("1", "2", "3"):
        engine.notify_snatch("SABnzbd", "Saga", "2012", number, "Indexer", False)
    if answers:
        asyncio.get_running_loop().call_later(0.1, hook.answers.set)

    await asyncio.wait_for(lifespan.__aexit__(None, None, None), WAIT)

    assert len(hook.got) == (3 if answers else 0)
    assert ("[SHUTDOWN] 3 notification(s) could not be sent in time" in "".join(warned)) is not answers


def _saved(ctx):
    folder = os.path.join(ctx.data_dir, service.KEPT_FOLDER)
    return [os.path.join(folder, name) for name in sorted(os.listdir(folder))] if os.path.isdir(folder) else []


def _one_of_each(path):
    _import(path)
    engine.notify_snatch("SABnzbd", "Saga", "2012", "2", "Indexer (newznab)", False)
    engine.notify_snatch("SABnzbd", "Saga", "2012", "1-5", "Indexer", True)
    tagging.sendnotify("Error - no tag.", "Saga 003.cbz", "[META-TAGGER]")


def _requests(hook):
    """What the service got, without the time of day each message holds."""
    requests = []
    for sent in hook.got:
        payload = json.loads(sent["data"] if "data" in sent else sent["files"]["payload_json"][1])
        payload["embeds"][0].pop("timestamp")
        requests.append((payload, sent.get("files", {}).get("file1")))
    return requests


def test_the_next_start_sends_what_a_crash_left_once_and_unchanged(ctx, hook, tmp_path, monkeypatch):
    path = _comic(tmp_path / "1.cbz")
    hook.answers.set()
    _one_of_each(path)
    _sent()
    usual = _requests(hook)
    assert len(usual) == 4 and usual[0][1] is not None
    assert _saved(ctx) == []

    # The first one is on its way when the app dies, so it must not go out again.
    hook.answers.clear()
    hook.reached.clear()
    engine.notify_snatch("SABnzbd", "Saga", "2012", "9", "Indexer", False)
    assert hook.reached.wait(WAIT)
    _one_of_each(path)
    service._outbox.clear()
    assert len(_saved(ctx)) == 4
    hook.answers.set()
    _sent()
    hook.got.clear()

    for name in ("_refresh_imprints", "_check_sab_version"):
        monkeypatch.setattr(lifecycle, name, lambda: None)
    monkeypatch.setattr(lifecycle.versioncheck, "load_release_title", lambda: None)
    lifecycle.start_remote_checks()
    service.send_kept()
    _sent()
    assert _requests(hook) == usual
    assert _saved(ctx) == []


def test_a_message_is_off_the_disk_before_it_goes_out(ctx, monkeypatch):
    left = []
    monkeypatch.setattr(service.requests, "post", lambda *_args, **_kwargs: left.append(_saved(ctx)))
    engine.notify_snatch("SABnzbd", "Saga", "2012", "1", "Indexer", False)
    _sent()
    assert left == [[]]


def test_a_message_that_the_next_start_already_took_is_not_sent_again(ctx, hook):
    engine.notify_snatch("SABnzbd", "Saga", "2012", "1", "Indexer", False)
    assert hook.reached.wait(WAIT)
    engine.notify_snatch("SABnzbd", "Saga", "2012", "2", "Indexer", False)
    os.remove(_saved(ctx)[0])
    hook.answers.set()
    _sent()
    assert ["#1" in text for text in hook.texts()] == [True]


def _leave(ctx, *numbers, age=0):
    """Leave saved grabs behind, as a run that ended *age* seconds ago does."""
    for number in numbers:
        path = service._keep("grab", ("SABnzbd", "Saga", "2012", number, "Indexer", False))
        name = os.path.basename(path)
        os.rename(path, os.path.join(os.path.dirname(path), "%020d%s" % (int(name[:20]) - age * 10**9, name[20:])))


def test_a_saved_message_is_dropped_after_a_day(ctx, hook):
    hook.answers.set()
    _leave(ctx, "1", age=25 * 3600)
    _leave(ctx, "2", age=23 * 3600)
    service.send_kept()
    _sent()
    assert hook.texts() == ["Issue snatched!: Saga (2012) #2 from Indexer and SABnzbd"]
    assert _saved(ctx) == []


def test_a_message_that_waited_a_day_for_a_dead_service_is_dropped(ctx, hook, monkeypatch):
    engine.notify_snatch("SABnzbd", "Saga", "2012", "1", "Indexer", False)
    assert hook.reached.wait(WAIT)
    engine.notify_snatch("SABnzbd", "Saga", "2012", "2", "Indexer", False)
    monkeypatch.setattr(service, "MAX_AGE", -1)
    hook.answers.set()
    _sent()
    assert ["#1" in text for text in hook.texts()] == [True]
    assert _saved(ctx) == []


def test_a_saved_message_goes_out_without_a_picture_when_the_file_is_gone(ctx, hook, tmp_path):
    hook.answers.set()
    service._keep("import", [vars(_item(str(tmp_path / "gone.cbz")))])
    service.send_kept()
    _sent()
    assert hook.texts() == ["Comicarr has downloaded and post-processed: Saga (2012) #1"]
    assert "files" not in hook.got[0]


@pytest.mark.parametrize("damaged", ["", '["grab", ["SAB', '["other", []]', '["grab", [1]]', "7"])
def test_a_damaged_saved_message_does_not_stop_the_next_or_come_back(ctx, hook, damaged):
    hook.answers.set()
    _leave(ctx, "1", "2")
    with open(_saved(ctx)[0], "w") as f:
        f.write(damaged)
    service.send_kept()
    _sent()
    assert hook.texts() == ["Issue snatched!: Saga (2012) #2 from Indexer and SABnzbd"]
    assert _saved(ctx) == []


def test_a_message_still_goes_out_when_it_cannot_be_saved(ctx, hook, tmp_path):
    (tmp_path / service.KEPT_FOLDER).write_text("in the way")
    hook.answers.set()
    engine.notify_snatch("SABnzbd", "Saga", "2012", "1", "Indexer", False)
    _sent()
    assert len(hook.got) == 1


def test_a_saved_message_that_cannot_be_deleted_is_not_sent_at_every_start(ctx, hook, monkeypatch):
    hook.answers.set()
    _leave(ctx, "1")
    monkeypatch.setattr(service.os, "remove", MagicMock(side_effect=PermissionError))
    service.send_kept()
    _sent()
    assert hook.got == []


def test_no_secret_is_saved(ctx, hook):
    ctx.config.DISCORD_WEBHOOK_URL = "http://hook.invalid/s3cret-hook"
    engine.notify_snatch("SABnzbd", "Saga", "2012", "1", "Indexer", False)
    assert hook.reached.wait(WAIT)
    _import("/library/Saga 001.cbz")
    engine.notify_snatch("SABnzbd", "Saga", "2012", "2", "Indexer", False)
    tagging.sendnotify("Error - https://cv.invalid/api/?api_key=s3cret-key&x=1", "Saga 003.cbz", "[META-TAGGER]")
    saved = []
    for path in _saved(ctx):
        with open(path) as f:
            saved.append(f.read())
    assert len(saved) == 3
    assert "s3cret" not in "".join(saved)


def test_every_sender_has_a_time_limit():
    senders = {"post", "put", "get", "request", "urlopen", "SMTP", "SMTP_SSL", "HTTPSConnection", "HTTPConnection"}
    calls = 0
    for node in ast.walk(ast.parse(inspect.getsource(service))):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "attr", getattr(node.func, "id", None))
        if name not in senders or ast.unparse(node.func) == "http_handler.request":
            continue
        calls += 1
        assert "timeout" in {keyword.arg for keyword in node.keywords}, ast.unparse(node)
    assert calls >= 14


class _Clock:
    """Stands in for ``time`` and for the stop event: a pause takes no time, and is recorded."""

    def __init__(self):
        self.now = 1000.0
        self.pauses = []
        self.stop_in_pause = None

    def monotonic(self):
        return self.now

    def sleep(self, _seconds):
        pass

    def time(self):
        return 1.8e9 + self.now

    def time_ns(self):
        return int(self.time() * 1e9)

    def is_set(self):
        return False

    def wait(self, seconds):
        self.pauses.append(seconds)
        self.now += seconds
        return len(self.pauses) == self.stop_in_pause


class _Limited:
    """A service that takes ``free`` messages and then one for each ``every`` seconds."""

    def __init__(self, clock, free, every, answer=None):
        self.clock, self.free, self.every, self.last = clock, free, every, clock.now
        self.answer = answer or (lambda wait: ({"Retry-After": str(int(wait) + 1)}, {}))
        self.got = []
        self.calls = 0

    def __call__(self, _url, **kwargs):
        self.calls += 1
        if self.free < 1:
            wait = self.last + self.every - self.clock.now
            if wait > 0:
                headers, body = self.answer(wait)
                return types.SimpleNamespace(status_code=429, text="slow down", headers=headers, json=lambda: body)
            self.free = 1
        self.free -= 1
        self.last = self.clock.now
        self.got.append(json.loads(kwargs["data"])["content"].rpartition("#")[2].split()[0])
        return types.SimpleNamespace(status_code=204, text="", headers={})


@pytest.fixture
def clock(ctx, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(service, "time", clock)
    monkeypatch.setattr(service, "_put_off", False)
    monkeypatch.setattr(service, "_given_up", set())
    ctx.stopping = clock
    return clock


def _grabs(*numbers):
    for number in numbers:
        engine.notify_snatch("SABnzbd", "Saga", "2012", str(number), "Indexer", False)


@pytest.mark.parametrize(
    "answer",
    [
        lambda wait: ({"Retry-After": str(int(wait) + 1)}, {}),
        lambda wait: ({"Retry-After": str(int(wait * 1000)), "X-RateLimit-Reset-After": str(wait)}, {}),
        lambda wait: ({}, {"errcode": "M_LIMIT_EXCEEDED", "retry_after_ms": int(wait * 1000) + 1}),
        lambda wait: ({}, {"ok": False, "parameters": {"retry_after": int(wait) + 1}}),
        lambda wait: ({}, None),
    ],
)
def test_a_batch_over_the_limit_arrives_whole_and_in_order(clock, monkeypatch, answer):
    limited = _Limited(clock, 10, 5, answer)
    monkeypatch.setattr(service.requests, "post", limited)
    _grabs(*range(60))
    _sent()
    assert limited.got == [str(n) for n in range(60)]
    assert max(clock.pauses) <= 45


def test_a_service_that_asks_for_an_hour_does_not_get_it(clock, monkeypatch):
    limited = _Limited(clock, 1, 3600)
    monkeypatch.setattr(service.requests, "post", limited)
    _grabs(*range(1000))
    _sent()
    assert clock.pauses == []
    assert (limited.got, limited.calls) == (["0"], 1000)

    clock.now += 3600
    _grabs("new")
    _sent()
    assert limited.got == ["0", "new"]


def test_a_service_that_refuses_for_ever_holds_the_others_up_once(clock, monkeypatch):
    calls = []

    def post(_url, **_kwargs):
        calls.append(1)
        return types.SimpleNamespace(status_code=429, text="", headers={"Retry-After": "0"})

    monkeypatch.setattr(service.requests, "post", post)
    _grabs(*range(1000))
    _sent()
    assert sum(clock.pauses) <= service.PATIENCE
    assert len(calls) < 1020


def _away(kind=None):
    reason = kind or NewConnectionError(None, "refused")
    return service.requests.exceptions.ConnectionError(types.SimpleNamespace(reason=reason))


@pytest.mark.parametrize("away", [_away(), service.requests.exceptions.ConnectTimeout("slow"), 502, 503])
def test_a_message_to_a_service_that_is_down_for_a_moment_arrives(ctx, clock, monkeypatch, away):
    got = []

    def post(_url, **_kwargs):
        if clock.now < 1040:
            if isinstance(away, int):
                return types.SimpleNamespace(status_code=away, text="", headers={})
            raise away
        got.append(1)
        return types.SimpleNamespace(status_code=204, text="")

    monkeypatch.setattr(service.requests, "post", post)
    _grabs(1, 2)
    _sent()
    assert (len(got), clock.pauses) == (2, [5, 15, 45])


@pytest.mark.parametrize(
    "error", [service.requests.exceptions.ReadTimeout("silent"), _away(ConnectionResetError()), 500, 504]
)
def test_a_message_that_may_have_arrived_is_not_sent_twice(clock, monkeypatch, error):
    post = MagicMock(
        side_effect=[types.SimpleNamespace(status_code=error, text="", headers={}) if isinstance(error, int) else error]
    )
    monkeypatch.setattr(service.requests, "post", post)
    _grabs(1)
    _sent()
    assert (post.call_count, clock.pauses) == (1, [])


def test_a_stop_during_a_pause_keeps_what_waits_for_the_next_start(ctx, clock, monkeypatch):
    limited = _Limited(clock, 2, 30)
    monkeypatch.setattr(service.requests, "post", limited)
    clock.stop_in_pause = 1
    begin = threading.Event()
    service.send_later(begin.wait, WAIT)
    _grabs(*range(6))
    begin.set()
    _sent()
    # The third was on its way. The other three are on disk, and the stop has nothing to wait for.
    assert limited.got == ["0", "1"]
    assert len(_saved(ctx)) == 3

    _grabs(6)
    assert len(_saved(ctx)) == 4, "a message that comes during the stop is kept too"
    service._outbox.clear()
    service.send_kept()
    _sent()
    assert limited.got == ["0", "1", "3", "4", "5", "6"]


def test_only_the_notification_thread_waits(ctx, clock, monkeypatch):
    monkeypatch.setattr(service.requests, "post", _Limited(clock, 0, 60))
    assert service.DISCORD().notify("Release", "A new version") is False
    ctx.background_workers.close()
    _grabs(1)
    assert clock.pauses == []


@pytest.mark.parametrize("name", ["SLACK", "MATTERMOST", "GOTIFY"])
def test_a_refused_message_is_not_logged_as_sent(ctx, monkeypatch, name):
    ctx.config.GOTIFY_SERVER_URL = "http://hook.invalid/"
    ctx.config.GOTIFY_TOKEN = ctx.config.SLACK_WEBHOOK_URL = ctx.config.MATTERMOST_WEBHOOK_URL = "x"
    logged = []
    monkeypatch.setattr(service.logger, "info", logged.append)
    for status in (404, 200):
        monkeypatch.setattr(
            service.requests, "post", lambda *_a, **_k: types.SimpleNamespace(status_code=status, text="", headers={})
        )
        assert getattr(service, name)().notify("Snatched", "Saga") is (status == 200)
        assert ["notifications sent." in line for line in logged] == [status == 200]
        logged.clear()
