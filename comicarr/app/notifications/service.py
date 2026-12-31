#  Copyright (C) 2012–2024 Mylar3 contributors
#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#  Originally based on Mylar3 (https://github.com/mylar3/mylar3).
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Comicarr is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Comicarr.  If not, see <http://www.gnu.org/licenses/>.

"""Notification senders: one class per service, each with ``notify`` and ``test_notify``.

Moved from ``comicarr/notifiers.py`` (#1202). Payloads, config keys and log lines are
unchanged; ``tests/unit/notifiers/test_snatch_and_download.py`` pins the outgoing requests.
"""

import base64
import itertools
import json
import os
import smtplib
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid
from http.client import HTTPSConnection
from urllib.parse import urlencode

import requests
from urllib3.exceptions import NewConnectionError

from comicarr.app.core import logger, runtime

SERVICES = (
    "PROWL",
    "PUSHOVER",
    "BOXCAR",
    "PUSHBULLET",
    "TELEGRAM",
    "SLACK",
    "MATTERMOST",
    "DISCORD",
    "EMAIL",
    "GOTIFY",
    "MATRIX",
)

# What the message of a finished import begins with; Discord shows the rest as fields.
COMPLETION_PREFIX = "Comicarr has downloaded and post-processed: "

# Seconds to wait for a service to connect or to answer. Without a limit a host
# that drops packets holds a send for minutes, and a silent one for good.
SEND_TIMEOUT = 30
# Mail servers may greet late on purpose and scan a message before they accept it.
EMAIL_TIMEOUT = 60

# Seconds one message may wait for a service that is busy or away, all its pauses
# together. The other services wait behind it.
PATIENCE = 120

# From this many waiting messages on, a message should not hold a full-size cover page.
CROWDED = 20
# From this many on, it should hold no picture at all.
FULL = 200
# Seconds between two waiting messages: about what an import takes. Without it a
# service would get a batch faster than when each import sent its own message.
SEND_GAP = 0.05

# Each waiting message has a small file in this folder of the data folder, so that
# the next start can send what a crash or a stop left. It is deleted right before
# the message goes out: a crash can lose the one being sent, but not send it twice.
KEPT_FOLDER = "waiting_notifications"
# Nobody wants to hear days later that a comic arrived.
MAX_AGE = 24 * 60 * 60

_outbox: deque = deque()
_lock = threading.Lock()
_numbers = itertools.count()
_sending = False
# Set on the notification thread, the only one that may wait for a service.
_here = threading.local()
# Services that used up the patience for a message. The next message is tried once,
# until one gets through, so that a dead service holds nothing up.
_given_up: set = set()
# A stop came during a pause: what waits stays on disk for the next start.
_put_off = False


def send_later(send, *args, keep=None) -> None:
    """Call ``send(*args)`` on a background thread, one call at a time in the order given.

    An import and a grab hold up every download behind them, so they do not wait
    for a notification service. Pass values, not a path or a row: both can be
    gone by the time the message goes out.

    ``keep`` is a kind from ``_kept_sender`` and the plain values it takes. They
    are written to disk until the message goes out, so they must hold no secret.
    """
    global _sending
    if not _any_enabled():
        return
    path = _keep(*keep) if keep else None
    with _lock:
        _outbox.append((send, args, path, time.monotonic()))
        if _sending:
            return
        _sending = True
    try:
        # Not drained with the workers: the shutdown gives the outbox a limit of its own.
        runtime.current().background_workers.start(_send_patiently, name="NOTIFICATIONS", daemon=True, drain=False)
    except RuntimeError:
        # Stopping, or no thread to be had: send here and now.
        _send_outbox()


def attempt(name: str, send) -> None:
    """Call ``send()``, so that an error in one service does not keep the message from the others."""
    try:
        send()
    except Exception as e:
        logger.warn("[NOTIFICATION] Unable to send the %s notification: %s" % (name, e))


def pending() -> int:
    """How many messages are not sent yet, the one being sent included."""
    with _lock:
        return 0 if _put_off else len(_outbox) + _sending


def crowded() -> bool:
    """Whether so many messages wait that the next one should be small."""
    return pending() >= CROWDED


def full() -> bool:
    """Whether so many messages wait that the next one should hold nothing but its text."""
    return pending() >= FULL


def _any_enabled() -> bool:
    config = runtime.current().config
    return any(getattr(config, "%s_ENABLED" % name, False) for name in SERVICES)


def broadcast(event, body, module="[NOTIFICATION]", metadata=None) -> None:
    """Send one plain text through every enabled notifier, whatever its snatch switch says."""
    config = runtime.current().config
    # Slack, Mattermost, Discord and Matrix show no title.
    text = "%s\n%s" % (event, body)
    senders = {
        "PROWL": lambda: PROWL().notify(body, event, module=module),
        "PUSHOVER": lambda: PUSHOVER().notify(event, message=body, module=module),
        "BOXCAR": lambda: BOXCAR().notify(prline=event, prline2=body, module=module),
        "PUSHBULLET": lambda: PUSHBULLET().notify(snline=event, prline2=body, module=module),
        "TELEGRAM": lambda: TELEGRAM().notify("%s - %s" % (event, body)),
        "SLACK": lambda: SLACK().notify(event, text, module=module),
        "MATTERMOST": lambda: MATTERMOST().notify(event, text, metadata=metadata, module=module),
        "DISCORD": lambda: DISCORD().notify(event, text, module=module),
        "EMAIL": lambda: EMAIL().notify(body, "Comicarr notification - %s" % event, module=module),
        "GOTIFY": lambda: GOTIFY().notify(event, body, module=module),
        "MATRIX": lambda: MATRIX().notify(event, text, module=module),
    }
    for name in SERVICES:
        if getattr(config, "%s_ENABLED" % name, False):
            attempt(name.capitalize(), senders[name])


def _keep(kind, values):
    """Write a waiting message to disk. None, and the message is only in memory, when that fails."""
    try:
        text = json.dumps([kind, values])
        folder = os.path.join(runtime.current().data_dir, KEPT_FOLDER)
        os.makedirs(folder, mode=0o700, exist_ok=True)
        path = os.path.join(folder, "%020d-%06d.json" % (time.time_ns(), next(_numbers)))
        with open(path, "x", encoding="utf-8") as f:
            f.write(text)
        return path
    except Exception as e:
        logger.warn("[NOTIFICATION] A waiting notification could not be saved for the next start: %s" % e)
        return None


def _claim(path) -> bool:
    """Delete the saved copy of a message. False when it is gone: then it was sent already."""
    try:
        os.remove(path)
    except FileNotFoundError:
        return False
    except OSError as e:
        logger.warn("[NOTIFICATION] A saved notification could not be deleted: %s" % e)
    return True


def _kept_sender(kind):
    if kind == "import":
        from comicarr.app.downloads.postprocess_pipeline import send_kept_import

        return send_kept_import
    if kind == "grab":
        from comicarr.app.search.engine import _send_snatch

        return _send_snatch
    if kind == "tagging":
        from comicarr.app.metadata.tagging import _send_error

        return _send_error
    if kind == "notice":
        return broadcast
    raise ValueError("unknown kind of notification")


def send_kept() -> None:
    """Send what the last run left, oldest first. Called once, at start."""
    global _put_off
    _put_off = False
    if not _any_enabled():
        return
    try:
        folder = os.path.join(runtime.current().data_dir, KEPT_FOLDER)
        paths = [os.path.join(folder, name) for name in sorted(os.listdir(folder)) if name.endswith(".json")]
    except FileNotFoundError:
        return
    except Exception as e:
        logger.warn("[NOTIFICATION] Saved notifications could not be read: %s" % e)
        return
    if paths:
        logger.info("[NOTIFICATION] %s notification(s) were still waiting at the last stop" % len(paths))
    for path in paths:
        send_later(_send_kept, path)


def _send_kept(path) -> None:
    age = time.time() - int(os.path.basename(path).split("-")[0]) / 1e9
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
        os.remove(path)
    except FileNotFoundError:
        return
    kind, values = json.loads(text)
    if age > MAX_AGE:
        logger.info("[NOTIFICATION] Not sending a notification that is more than a day old")
        return
    _kept_sender(kind)(*values)


def _send_patiently() -> None:
    _here.patient = True
    _send_outbox()


def _send_outbox() -> None:
    global _sending
    while True:
        with _lock:
            if not _outbox or _put_off:
                _sending = False
                return
            send, args, path, since = _outbox.popleft()
        try:
            if path and not _claim(path):
                continue
            if time.monotonic() - since > MAX_AGE:
                logger.info("[NOTIFICATION] Not sending a notification that is more than a day old")
                continue
            send(*args)
        except Exception as e:
            logger.warn("[NOTIFICATION] Unable to send notification: %s" % e)
        if _outbox:
            time.sleep(SEND_GAP)


def _persist(name, send):
    """Return ``send()``, called again after a pause while the service is busy (429) or cannot be reached.

    A message that may have arrived is never sent again.
    """
    give_up_at = time.monotonic() + PATIENCE
    away_pause = 5
    for attempt_number in itertools.count(1):
        response = error = None
        try:
            response = send()
        except requests.exceptions.ConnectionError as e:
            if not _never_connected(e):
                raise
            error = e
        if error is None and getattr(response, "status_code", None) not in (429, 502, 503):
            _given_up.discard(name)
            return response
        asked = _asked_pause(response)
        if asked is None:
            pause = away_pause
            away_pause *= 3
        else:
            pause = max(asked, attempt_number)
        if not _pause(name, pause, give_up_at):
            if error is not None:
                raise error
            return response


def _never_connected(error) -> bool:
    reason = getattr(error.args[0] if error.args else None, "reason", None)
    return isinstance(error, requests.exceptions.ConnectTimeout) or isinstance(reason, NewConnectionError)


def _asked_pause(response):
    """The seconds a service asks to wait, or None when it does not say."""
    asked = []
    headers = getattr(response, "headers", None) or {}
    # Old versions of the Discord API gave Retry-After in milliseconds, and this one always in seconds.
    for header in ("Retry-After", "X-RateLimit-Reset-After"):
        try:
            asked.append(float(headers[header]))
        except (KeyError, TypeError, ValueError):
            pass
    if not asked:
        try:
            answer = response.json()
            if "retry_after_ms" in answer:  # Matrix
                asked.append(float(answer["retry_after_ms"]) / 1000)
            else:  # Telegram
                asked.append(float(answer["parameters"]["retry_after"]))
        except Exception:
            return None
    return min(asked)


def _pause(name, seconds, give_up_at) -> bool:
    """Wait, and say whether to try again."""
    global _put_off
    if not getattr(_here, "patient", False) or name in _given_up:
        return False
    if not time.monotonic() + seconds <= give_up_at:
        _given_up.add(name)
        logger.warn(
            "[NOTIFICATION] %s is busy or cannot be reached. This message is lost, the next try would be in %.0f seconds"
            % (name, seconds)
        )
        return False
    logger.fdebug("[NOTIFICATION] %s is busy or cannot be reached, trying again in %.0f seconds" % (name, seconds))
    if runtime.current().stopping.wait(seconds):
        _put_off = True
        logger.info("[NOTIFICATION] Stopping: %s notification(s) go out after the next start" % len(_outbox))
        return False
    return True


class PROWL:
    def __init__(self):
        self.enabled = runtime.current().config.PROWL_ENABLED
        self.keys = runtime.current().config.PROWL_KEYS
        self.priority = runtime.current().config.PROWL_PRIORITY

    def notify(self, message: str, event: str, module: str | None = None) -> bool | None:
        if not runtime.current().config.PROWL_ENABLED:
            return

        if module is None:
            module = ""
        module += "[NOTIFIER]"

        http_handler = HTTPSConnection("api.prowlapp.com", timeout=SEND_TIMEOUT)

        data = {
            "apikey": runtime.current().config.PROWL_KEYS,
            "application": "Comicarr",
            "event": event,
            "description": message.encode("utf-8"),
            "priority": runtime.current().config.PROWL_PRIORITY,
        }

        http_handler.request(
            "POST",
            "/publicapi/add",
            headers={"Content-type": "application/x-www-form-urlencoded"},
            body=urlencode(data),
        )
        response = http_handler.getresponse()
        request_status = response.status

        if request_status == 200:
            logger.info(module + " Prowl notifications sent.")
            return True
        elif request_status == 401:
            logger.info(module + " Prowl auth failed: %s" % response.reason)
            return False
        else:
            logger.info(module + " Prowl notification failed.")
            return False

    def test_notify(self):
        self.notify("ZOMG Lazors Pewpewpew!", "Test Message")


class PUSHOVER:
    def __init__(self, test_apikey=None, test_userkey=None, test_device=None):
        if all([test_apikey is None, test_userkey is None, test_device is None]):
            self.PUSHOVER_URL = "https://api.pushover.net/1/messages.json"
            self.test = False
        else:
            self.PUSHOVER_URL = "https://api.pushover.net/1/users/validate.json"
            self.test = True
        self.enabled = runtime.current().config.PUSHOVER_ENABLED
        if test_apikey is None:
            if runtime.current().config.PUSHOVER_APIKEY is None or runtime.current().config.PUSHOVER_APIKEY == "None":
                logger.warn("No Pushover Apikey is present. Fix it")
                self.apikey = None
            else:
                self.apikey = runtime.current().config.PUSHOVER_APIKEY
        else:
            self.apikey = test_apikey

        if test_device is None:
            self.device = runtime.current().config.PUSHOVER_DEVICE
        else:
            self.device = test_device

        if test_userkey is None:
            self.userkey = runtime.current().config.PUSHOVER_USERKEY
        else:
            self.userkey = test_userkey

        self.priority = runtime.current().config.PUSHOVER_PRIORITY

        self._session = requests.Session()

    def notify(
        self,
        event: str,
        message: str | None = None,
        snatched_nzb: str | None = None,
        prov: str | None = None,
        sent_to: str | None = None,
        module: str | None = None,
        imageFile: str | None = None,
    ) -> bool:
        if self.apikey is None:
            return False

        if module is None:
            module = ""
        module += "[NOTIFIER]"

        if snatched_nzb:
            message = "Comicarr has snatched: " + snatched_nzb + " from " + prov + " and " + sent_to

        data = {
            "token": runtime.current().config.PUSHOVER_APIKEY,
            "user": runtime.current().config.PUSHOVER_USERKEY,
            "message": message.encode("utf-8"),
            "title": event,
            "priority": runtime.current().config.PUSHOVER_PRIORITY,
        }

        files = None
        if imageFile:
            files = {"attachment": ("image.jpeg", base64.b64decode(imageFile), "image/jpeg")}

        if all([self.device is not None, self.device != "None"]):
            data.update({"device": self.device})

        r = self._session.post(self.PUSHOVER_URL, data=data, files=files, verify=True, timeout=SEND_TIMEOUT)

        if r.status_code == 200:
            try:
                response = r.json()
                if "devices" in response and self.test is True:
                    logger.fdebug("%s Available devices: %s" % (module, response))
                    if any([self.device is None, self.device == "None"]):
                        self.device = "all available devices"

                    r = self._session.post(
                        "https://api.pushover.net/1/messages.json", data=data, verify=True, timeout=SEND_TIMEOUT
                    )
                    if r.status_code == 200:
                        logger.info("%s PushOver notifications sent to %s." % (module, self.device))
                    elif r.status_code >= 400 and r.status_code < 500:
                        logger.error("%s PushOver request failed to %s: %s" % (module, self.device, r.content))
                        return False
                    else:
                        logger.error("%s PushOver notification failed serverside." % module)
                        return False
                else:
                    logger.info("%s PushOver notifications sent." % module)
            except Exception as e:
                logger.warn("%s[ERROR] - %s" % (module, e))
                return False
            else:
                return True
        elif r.status_code >= 400 and r.status_code < 500:
            logger.error("%s PushOver request failed: %s" % (module, r.content))
            return False
        else:
            logger.error("%s PushOver notification failed serverside." % module)
            return False

    def test_notify(self):
        return self.notify(event="Test Message", message="Release the Ninjas!")


class BOXCAR:
    def __init__(self):

        self.url = "https://new.boxcar.io/api/notifications"

    def _sendBoxcar(self, msg, title, module):
        """
        Sends a boxcar notification to the address provided

        msg: The message to send (unicode)
        title: The title of the message

        returns: True if the message succeeded, False otherwise
        """

        try:
            data = urllib.parse.urlencode(
                {
                    "user_credentials": runtime.current().config.BOXCAR_TOKEN,
                    "notification[title]": title.encode("utf-8").strip(),
                    "notification[long_message]": msg.encode("utf-8"),
                    "notification[sound]": "done",
                }
            )

            req = urllib.request.Request(self.url)
            handle = urllib.request.urlopen(req, data.encode("ascii"), timeout=SEND_TIMEOUT)
            handle.close()
            return True

        except urllib.error.URLError as e:
            if not hasattr(e, "code"):
                logger.error(module + "Boxcar2 notification failed. %s" % e)
            elif e.code == 400:
                logger.info(module + " Wrong data sent to boxcar")
                logger.info(module + " data:" + data)
            else:
                logger.error(module + " Boxcar2 notification failed. Error code: " + str(e.code))
            return False

    def notify(
        self,
        prline: str | None = None,
        prline2: str | None = None,
        sent_to: str | None = None,
        snatched_nzb: str | None = None,
        force: bool = False,
        module: str | None = None,
        snline: str | None = None,
    ) -> bool:
        """
        Sends a boxcar notification based on the provided info or SB config

        title: The title of the notification to send
        message: The message string to send
        force: If True then the notification will be sent even if Boxcar is disabled in the config
        """
        if module is None:
            module = ""
        module += "[NOTIFIER]"

        if not runtime.current().config.BOXCAR_ENABLED and not force:
            logger.fdebug(module + " Notification for Boxcar not enabled, skipping this notification.")
            return False

        if snatched_nzb:
            title = snline
            message = "Comicarr has snatched: " + snatched_nzb + " and " + sent_to
        else:
            title = prline
            message = prline2

        logger.info(module + " Sending notification to Boxcar2")

        self._sendBoxcar(message, title, module)
        return True

    def test_notify(self):
        self.notify(prline="Test Message", prline2="ZOMG Lazors Pewpewpew!")


class PUSHBULLET:
    def __init__(self, test_apikey=None, channel=None):
        self.PUSH_URL = "https://api.pushbullet.com/v2/pushes"
        if test_apikey is None:
            self.apikey = runtime.current().config.PUSHBULLET_APIKEY
        else:
            self.apikey = test_apikey
        self.deviceid = runtime.current().config.PUSHBULLET_DEVICEID
        self.channel_tag = runtime.current().config.PUSHBULLET_CHANNEL_TAG
        self._json_header = {"Content-Type": "application/json", "Accept": "application/json"}
        self._session = requests.Session()
        self._session.auth = (self.apikey, "")
        self._session.headers = self._json_header

    def get_devices(self):
        return self.notify(method="GET")

    def notify(
        self,
        snline: str | None = None,
        prline: str | None = None,
        prline2: str | None = None,
        snatched: str | None = None,
        sent_to: str | None = None,
        prov: str | None = None,
        module: str | None = None,
        method: str | None = None,
    ) -> dict:
        if module is None:
            module = ""
        module += "[NOTIFIER]"

        if method == "GET":
            data = None
            self.PUSH_URL = "https://api.pushbullet.com/v2/devices"
        else:
            if snatched:
                if snatched[-1] == ".":
                    snatched = snatched[:-1]
                event = snline
                message = "Comicarr has snatched: " + snatched + " from " + prov + " and " + sent_to
            else:
                event = snline or prline + " complete!"
                message = prline2
            data = {"type": "note", "title": event, "body": message}

            if self.channel_tag:
                data["channel_tag"] = self.channel_tag

        r = self._session.post(self.PUSH_URL, data=json.dumps(data), timeout=SEND_TIMEOUT)
        dt = r.json()
        if r.status_code == 200:
            if method == "GET":
                return dt
            else:
                logger.info(module + " PushBullet notifications sent.")
                return {"status": True, "message": "APIKEY verified OK / notification sent"}
        elif r.status_code >= 400 and r.status_code < 500:
            logger.error(module + " PushBullet request failed: %s" % r.content)
            return {"status": False, "message": "[" + str(r.status_code) + "] " + dt["error"]["message"]}
        else:
            logger.error(module + " PushBullet notification failed serverside: %s" % r.content)
            return {"status": False, "message": "[" + str(r.status_code) + "] " + dt["error"]["message"]}

    def test_notify(self):
        return self.notify(prline="Test Message", prline2="Release the Ninjas!")


def _parse_telegram_target(userid: object) -> tuple[str | None, int | None]:
    """Split ``chat_id:topic_id`` targets used for forum topics (#787)."""
    if userid is None:
        return None, None
    raw = str(userid).strip()
    if ":" not in raw:
        return raw, None
    chat_id, topic_id = raw.rsplit(":", 1)
    if topic_id.isascii() and topic_id.isdigit():
        return chat_id, int(topic_id)
    return raw, None


class TELEGRAM:
    def __init__(self, test_userid=None, test_token=None):
        self.TELEGRAM_API = "https://api.telegram.org/bot%s/%s"
        raw_userid = runtime.current().config.TELEGRAM_USERID if test_userid is None else test_userid
        self.userid, self.message_thread_id = _parse_telegram_target(raw_userid)
        if test_token is None:
            self.token = runtime.current().config.TELEGRAM_TOKEN
        else:
            self.token = test_token

    def _payload(self, **fields):
        payload = dict(fields)
        if self.message_thread_id is not None:
            payload["message_thread_id"] = self.message_thread_id
        return payload

    def notify(self, message: str, imageFile: str | None = None) -> bool:
        payload = self._payload(chat_id=self.userid, text=message)
        sendMethod = "sendMessage"
        files = None

        if imageFile:
            try:
                files = {"photo": base64.b64decode(imageFile)}
                payload = self._payload(chat_id=self.userid, caption=message)
                sendMethod = "sendPhoto"
            except Exception as e:
                logger.info("Telegram notify failed to decode image: " + str(e))

        try:
            if files is None:
                response = _persist(
                    "Telegram",
                    lambda: requests.post(
                        self.TELEGRAM_API % (self.token, sendMethod), json=payload, verify=True, timeout=SEND_TIMEOUT
                    ),
                )
            else:
                response = _persist(
                    "Telegram",
                    lambda: requests.post(
                        self.TELEGRAM_API % (self.token, sendMethod),
                        payload,
                        files=files,
                        verify=True,
                        timeout=SEND_TIMEOUT,
                    ),
                )
            sent_successfully = True
        except Exception as e:
            logger.info("Telegram notify failed: " + str(e))
            sent_successfully = False

        if sent_successfully:
            if not response.status_code == 200:
                logger.info(
                    "Could not send notification to TelegramBot (token=%s). Response: [%s]"
                    % (self.token, response.text)
                )
                sent_successfully = False

        if not sent_successfully and sendMethod != "sendMessage":
            return self.notify(message)

        if sent_successfully:
            logger.info("Telegram notifications sent.")
        return sent_successfully

    def test_notify(self):
        return self.notify("Test Message: Release the Ninjas!")


class EMAIL:
    def __init__(
        self,
        test_emailfrom=None,
        test_emailto=None,
        test_emailsvr=None,
        test_emailport=None,
        test_emailuser=None,
        test_emailpass=None,
        test_emailenc=None,
    ):
        self.emailfrom = runtime.current().config.EMAIL_FROM if test_emailfrom is None else test_emailfrom
        self.emailto = runtime.current().config.EMAIL_TO if test_emailto is None else test_emailto
        self.emailsvr = runtime.current().config.EMAIL_SERVER if test_emailsvr is None else test_emailsvr
        self.emailport = runtime.current().config.EMAIL_PORT if test_emailport is None else test_emailport
        self.emailuser = runtime.current().config.EMAIL_USER if test_emailuser is None else test_emailuser
        self.emailpass = runtime.current().config.EMAIL_PASSWORD if test_emailpass is None else test_emailpass
        self.emailenc = runtime.current().config.EMAIL_ENC if test_emailenc is None else int(test_emailenc)

    def notify(self, message: str, subject: str, module: str | None = None) -> bool:
        if module is None:
            module = ""
        module += "[NOTIFIER]"
        sent_successfully = False

        try:
            logger.debug(
                module
                + " Sending email notification. From: [%s] - To: [%s] - Server: [%s] - Port: [%s] - Username: [%s] - Password: [********] - Encryption: [%s] - Message: [%s]"
                % (self.emailfrom, self.emailto, self.emailsvr, self.emailport, self.emailuser, self.emailenc, message)
            )
            msg = MIMEMultipart()
            msg["From"] = str(self.emailfrom)
            msg["To"] = str(self.emailto)
            msg["Subject"] = subject
            msg["Date"] = formatdate()
            msg["Message-ID"] = make_msgid("comicarr")
            msg.attach(MIMEText(message, "plain"))

            if self.emailenc == 1:
                sock = smtplib.SMTP_SSL(self.emailsvr, str(self.emailport), timeout=EMAIL_TIMEOUT)
            else:
                sock = smtplib.SMTP(self.emailsvr, str(self.emailport), timeout=EMAIL_TIMEOUT)

            if self.emailenc == 2:
                sock.starttls()

            if self.emailuser or self.emailpass:
                sock.login(str(self.emailuser), str(self.emailpass))

            sock.sendmail(str(self.emailfrom), str(self.emailto), msg.as_string())
            sock.quit()
            sent_successfully = True

        except Exception as e:
            logger.warn(module + " Oh no!! Email notification failed: " + str(e))

        return sent_successfully

    def test_notify(self):
        return self.notify("Test Message: With great power comes great responsibility.", "Comicarr notification - Test")


class SLACK:
    def __init__(self, test_webhook_url=None):
        self.webhook_url = runtime.current().config.SLACK_WEBHOOK_URL if test_webhook_url is None else test_webhook_url

    def notify(
        self,
        text: str,
        attachment_text: str,
        snatched_nzb: str | None = None,
        prov: str | None = None,
        sent_to: str | None = None,
        module: str | None = None,
    ) -> bool:
        if module is None:
            module = ""
        module += "[NOTIFIER]"

        if snatched_nzb is not None:
            snatched_text = "%s: %s" % (attachment_text, snatched_nzb)
            if all([sent_to is not None, prov is not None]):
                snatched_text += " from %s and %s" % (prov, sent_to)
            elif sent_to is None:
                snatched_text += " from %s" % prov
            attachment_text = snatched_text

        payload = {"text": attachment_text}

        try:
            response = _persist(
                "Slack", lambda: requests.post(self.webhook_url, json=payload, verify=True, timeout=SEND_TIMEOUT)
            )
        except Exception as e:
            logger.info(module + "Slack notify failed: " + str(e))
            return False

        sent_successfuly = True
        if not response.status_code == 200:
            logger.info(
                module
                + "Could not send notification to Slack (webhook_url=%s). Response: [%s]"
                % (self.webhook_url, response.text)
            )
            sent_successfuly = False
        else:
            logger.info(module + "Slack notifications sent.")
        return sent_successfuly

    def test_notify(self):
        return self.notify("Test Message", "Release the Ninjas!")


class MATTERMOST:
    def __init__(self, test_webhook_url=None):
        self.test_hook = test_webhook_url is not None
        logger.debug(self.test_hook)
        self.webhook_url = (
            runtime.current().config.MATTERMOST_WEBHOOK_URL if test_webhook_url is None else test_webhook_url
        )

    def notify(
        self,
        text: str,
        attachment_text: str,
        snatched_nzb: str | None = None,
        prov: str | None = None,
        sent_to: str | None = None,
        module: str | None = None,
        metadata: dict | None = None,
        imageFile: str | None = None,
    ) -> bool:
        if module is None:
            module = ""
        module += "[NOTIFIER]"

        if snatched_nzb is not None:
            snatched_text = "%s: %s" % (attachment_text, snatched_nzb)
            if all([sent_to is not None, prov is not None]):
                snatched_text += " from %s and %s" % (prov, sent_to)
            elif sent_to is None:
                snatched_text += " from %s" % prov
            attachment_text = snatched_text

        if not self.test_hook and metadata is not None:
            attachments = [
                {
                    "title": f"{metadata['series']} ({metadata['year']}) - Issue {metadata['issue']}",
                    "fields": [
                        {"short": True, "title": "Series", "value": metadata["series"]},
                        {"short": True, "title": "Issue No.", "value": metadata["issue"]},
                        {"short": True, "title": "Year", "value": metadata["year"]},
                    ],
                }
            ]
        else:
            attachments = []

        payload = {
            "text": attachment_text,
            "username": "Comicarr",
            "icon_url": "https://github.com/frankieramirez/comicarr/raw/master/data/images/comicarrlogo.png",
            "footer": "Powered by [Comicarr](https://github.com/frankieramirez/comicarr)",
            "footer_icon": "https://github.com/frankieramirez/comicarr/raw/master/data/images/comicarrlogo.png",
            "attachments": attachments,
        }
        try:
            response = _persist(
                "Mattermost", lambda: requests.post(self.webhook_url, json=payload, verify=True, timeout=SEND_TIMEOUT)
            )
        except Exception as e:
            # The text of the error holds the webhook's path, which is its secret.
            logger.info(module + "Mattermost notify failed: " + type(e).__name__)
            return False

        sent_successfuly = True
        if not response.status_code == 200:
            logger.info(
                module
                + "Could not send notification to Mattermost (webhook_url=%s). Response: [%s]"
                % (self.webhook_url, response.text)
            )
            sent_successfuly = False
        else:
            logger.info(module + "Mattermost notifications sent.")
        return sent_successfuly

    def test_notify(self):
        return self.notify("Test Message", "Release the Ninjas!")


class DISCORD:
    def __init__(self, test_webhook_url=None):
        if test_webhook_url is None:
            self.webhook_url = runtime.current().config.DISCORD_WEBHOOK_URL
            self.test = False
        else:
            self.webhook_url = test_webhook_url
            self.test = True

    def notify(
        self,
        text: str,
        attachment_text: str,
        snatched_nzb: str | None = None,
        prov: str | None = None,
        sent_to: str | None = None,
        module: str | None = None,
        imageFile: str | None = None,
        error: bool = False,
    ) -> bool:
        if module is None:
            module = ""
        module += "[NOTIFIER]"

        timestamp = str(datetime.utcnow())

        payload = {
            "username": "Comicarr",
            "avatar_url": "https://github.com/frankieramirez/comicarr/raw/master/data/images/comicarrlogo.png",
        }
        if self.test:
            payload["content"] = attachment_text
        else:
            if snatched_nzb is not None:
                snatched_text = "%s: %s" % (attachment_text, snatched_nzb)
                if all([sent_to is not None, prov is not None]):
                    snatched_text += " from %s and %s" % (prov, sent_to)
                    sent_to_split = sent_to.split()
                    if "DDL" in sent_to:
                        sent_to = "DDL"
                    elif "client" in sent_to:
                        sent_to = sent_to_split[len(sent_to_split) - 2]
                    else:
                        sent_to = sent_to_split[len(sent_to_split) - 1]
                elif sent_to is None:
                    snatched_text += " from %s" % prov
                split_snatched_nzb = snatched_nzb.split()
                issue = split_snatched_nzb[len(split_snatched_nzb) - 1]
                split_snatched_nzb.pop()
                series = " ".join(map(str, split_snatched_nzb))
                payload["content"] = snatched_text
                payload["embeds"] = [
                    {
                        "author": {"name": "Grabbed by Comicarr"},
                        "description": attachment_text,
                        "color": 49151,
                        "fields": [
                            {"name": "Series", "value": series, "inline": "true"},
                            {"name": "Issue", "value": issue, "inline": "true"},
                            {"name": chr(173), "value": chr(173)},
                            {"name": "Indexer", "value": prov, "inline": "true"},
                            {"name": "Sent to", "value": sent_to, "inline": "true"},
                        ],
                        "timestamp": timestamp,
                    }
                ]
            elif error:
                payload["content"] = attachment_text
                payload["embeds"] = [
                    {
                        "author": {"name": "Comicarr Error"},
                        "description": attachment_text,
                        "color": 16705372,
                        "fields": [{"name": "File", "value": text}],
                        "timestamp": timestamp,
                    }
                ]
            elif not attachment_text.startswith(COMPLETION_PREFIX):
                payload["content"] = attachment_text
            else:
                logger.info("attachment_text:%s" % (attachment_text,))
                series_num = attachment_text.removeprefix(COMPLETION_PREFIX)
                series_num_split = series_num.split()
                issue = series_num_split[len(series_num_split) - 1]
                series_num_split.pop()
                series = " ".join(map(str, series_num_split))

                if imageFile is not None:
                    payload["content"] = attachment_text
                    payload["embeds"] = [
                        {
                            "author": {"name": "Downloaded by Comicarr"},
                            "description": "Issue downloaded!",
                            "color": 32768,
                            "fields": [
                                {"name": "Series", "value": series, "inline": "true"},
                                {"name": "Issue", "value": issue, "inline": "true"},
                            ],
                            "image": {"url": "attachment://image.jpg"},
                            "timestamp": timestamp,
                        }
                    ]
                else:
                    payload["content"] = attachment_text
                    payload["embeds"] = [
                        {
                            "author": {"name": "Downloaded by Comicarr"},
                            "description": "Issue downloaded!",
                            "color": 32768,
                            "fields": [
                                {"name": "Series", "value": series, "inline": "true"},
                                {"name": "Issue", "value": issue, "inline": "true"},
                            ],
                            "timestamp": timestamp,
                        }
                    ]

        response = None
        if imageFile is not None:
            files = {"payload_json": (None, json.dumps(payload)), "file1": ("image.jpg", base64.b64decode(imageFile))}
            try:
                response = _persist(
                    "Discord", lambda: requests.post(self.webhook_url, files=files, verify=True, timeout=SEND_TIMEOUT)
                )
            except Exception as e:
                logger.info(module + "Discord notify failed: " + str(e))
        else:
            try:
                response = _persist(
                    "Discord",
                    lambda: requests.post(
                        self.webhook_url,
                        data=json.dumps(payload),
                        headers={"Content-Type": "application/json"},
                        verify=True,
                        timeout=SEND_TIMEOUT,
                    ),
                )
            except Exception as e:
                logger.info(module + "Discord notify failed: " + str(e))

        if response is None:
            return False
        sent_successfuly = True
        if response.status_code not in (200, 204):
            logger.info(
                module
                + "Could not send notification to Discord (webhook_url=%s). Response: [%s]"
                % (self.webhook_url, response.text)
            )
            sent_successfuly = False
        else:
            logger.info(module + "Discord notifications sent.")
        return sent_successfuly

    def test_notify(self):
        return self.notify("Test Message", "Release the Ninjas!")


class GOTIFY:
    def __init__(self, test_webhook_url=None):
        self.webhook_url = (
            runtime.current().config.GOTIFY_SERVER_URL + "message?token=" + runtime.current().config.GOTIFY_TOKEN
            if test_webhook_url is None
            else test_webhook_url
        )

    def notify(
        self,
        text: str,
        attachment_text: str,
        snatched_nzb: str | None = None,
        prov: str | None = None,
        sent_to: str | None = None,
        module: str | None = None,
        imageFile: str | None = None,
        metadata: dict | None = None,
    ) -> bool:
        if module is None:
            module = ""
        module += "[NOTIFIER]"

        if snatched_nzb is not None:
            snatched_text = "%s: %s" % (attachment_text, snatched_nzb)
            if all([sent_to is not None, prov is not None]):
                snatched_text += " from %s and %s" % (prov, sent_to)
            elif sent_to is None:
                snatched_text += " from %s" % prov
            attachment_text = snatched_text

        if imageFile is None:
            payload = {"title": text, "message": attachment_text}
        else:
            markdown = attachment_text + "\n\n" + f"![](data:image/jpeg;base64,{imageFile})"
            payload = {
                "title": text,
                "message": markdown,
                "extras": {"client::display": {"contentType": "text/markdown"}},
            }
            issue_id = str(metadata["issueid"])
            if issue_id.isdecimal():
                # A MangaDex chapter or a whole volume has no page at ComicVine.
                url = "https://comicvine.gamespot.com/issue/4000-" + issue_id + "/"
                payload["extras"]["client::notification"] = {"click": {"url": url}}

        try:
            response = _persist(
                "Gotify", lambda: requests.post(self.webhook_url, json=payload, verify=True, timeout=SEND_TIMEOUT)
            )
        except Exception as e:
            logger.info(module + "Gotify notify failed: " + str(e))
            return False

        sent_successfuly = True
        if not response.status_code == 200:
            logger.info(
                module
                + "Could not send notification to Gotify (webhook_url=%s). Response: [%s]"
                % (self.webhook_url, response.text)
            )
            sent_successfuly = False
        else:
            logger.info(module + "Gotify notifications sent.")
        return sent_successfuly

    def test_notify(self):
        return self.notify("Test Message", "Release the Ninjas!")


class MATRIX:
    def __init__(self, test_homeserver=None, test_access_token=None, test_room_id=None):
        if all([test_homeserver is None, test_access_token is None, test_room_id is None]):
            self.homeserver = runtime.current().config.MATRIX_HOMESERVER
            self.access_token = runtime.current().config.MATRIX_ACCESS_TOKEN
            self.room_id = runtime.current().config.MATRIX_ROOM_ID
            self.test = False
        else:
            self.homeserver = test_homeserver
            self.access_token = test_access_token
            self.room_id = test_room_id
            self.test = True

    def notify(
        self,
        text: str,
        attachment_text: str,
        snatched_nzb: str | None = None,
        prov: str | None = None,
        sent_to: str | None = None,
        module: str | None = None,
    ) -> bool:
        if module is None:
            module = ""
        module += "[NOTIFIER]"

        if snatched_nzb is not None:
            snatched_text = "%s: %s" % (attachment_text, snatched_nzb)
            if all([sent_to is not None, prov is not None]):
                snatched_text += " from %s and %s" % (prov, sent_to)
            elif sent_to is None:
                snatched_text += " from %s" % prov
            attachment_text = snatched_text

        txn_id = str(int(time.time() * 1000))
        url = f"{self.homeserver.rstrip('/')}/_matrix/client/r0/rooms/{self.room_id}/send/m.room.message/{txn_id}"

        headers = {"Authorization": f"Bearer {self.access_token}", "Content-Type": "application/json"}

        payload = {"msgtype": "m.text", "body": attachment_text}

        sent_successfuly = True
        try:
            response = _persist(
                "Matrix", lambda: requests.put(url, json=payload, headers=headers, verify=True, timeout=SEND_TIMEOUT)
            )
            if response.status_code not in [200, 201]:
                logger.info(
                    module
                    + " Could not send notification to Matrix (homeserver=%s, room=%s). Response: [%s] %s"
                    % (self.homeserver, self.room_id, response.status_code, response.text)
                )
                sent_successfuly = False
            else:
                logger.info(module + " Matrix notification sent.")
        except Exception as e:
            logger.info(module + " Matrix notify failed: " + str(e))
            sent_successfuly = False

        return sent_successfuly

    def test_notify(self):
        return self.notify("Test Message", "Release the Ninjas!")
