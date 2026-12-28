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

from comicarr.app import main
from comicarr.app.core import runtime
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
    with service._changed:
        service._changed.notify_all()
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


@pytest.mark.parametrize("stopping", [False, True])
def test_a_full_outbox_holds_the_import_back_and_loses_nothing(ctx, monkeypatch, stopping):
    monkeypatch.setattr(service, "MAX_WAITING", 2)
    answers, sent = threading.Event(), []
    service.send_later(answers.wait, WAIT)
    # The first is being sent, so two more fill the outbox.
    while len(service._outbox):
        pass
    service.send_later(sent.append, 1)
    service.send_later(sent.append, 2)
    late = threading.Thread(target=service.send_later, args=(sent.append, 3))
    late.start()
    late.join(0.2)
    assert late.is_alive()

    (ctx.stopping if stopping else answers).set()
    late.join(WAIT)
    assert not late.is_alive()
    answers.set()
    _sent()
    assert sent == [1, 2, 3]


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
    assert ("[SHUTDOWN] 3 notification(s) could not be sent in time" in warned) is not answers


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
