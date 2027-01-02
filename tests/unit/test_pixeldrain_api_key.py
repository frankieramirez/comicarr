#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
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

"""The optional Pixeldrain API key (#2054)."""

import io
import json
from types import SimpleNamespace

import pytest
import requests
from requests.auth import _basic_auth_str

from comicarr.app.config.ini import configured_secrets
from comicarr.app.core import runtime
from comicarr.app.downloads.ddl import pixeldrain

KEY = "0a1b2c3d-key"
BODY = b"comic" * 20
GETCOMICS = "https://getcomics.example/dlds/x"
VIEWER = "https://pixeldrain.com/u/abcd1234"
FILE = "https://pixeldrain.com/api/file/abcd1234"
INFO = FILE + "/info"


class Pixeldrain(requests.adapters.BaseAdapter):
    """Pixeldrain and a GetComics link that leads to it, below ``requests``."""

    def __init__(self, accepted=KEY, mirror=None):
        super().__init__()
        self.accepted = accepted
        self.mirror = mirror
        self.asked = []

    def send(self, request, **_kwargs):
        sent = request.headers.get("Authorization")
        self.asked.append((request.url, sent))
        status, headers, body = 200, {}, b""
        if request.url == GETCOMICS:
            status, headers = 302, {"Location": VIEWER}
        elif request.url.startswith(FILE) and sent not in (None, _basic_auth_str("", self.accepted)):
            status, body = 401, b'{"success": false, "value": "authentication_failed"}'
        elif request.url == INFO:
            info = {"availability": "", "name": "Example.cbz", "size": len(BODY), "can_download": True}
            body = json.dumps(info).encode()
        elif request.url == FILE and self.mirror:
            status, headers = 302, {"Location": self.mirror}
        elif request.url in (FILE, self.mirror):
            body = BODY
        answer = requests.Response()
        answer.status_code, answer.url, answer.request = status, request.url, request
        answer.headers.update(headers)
        answer.raw = io.BytesIO(body)
        return answer

    def close(self):
        pass


@pytest.fixture
def download(tmp_path, monkeypatch):
    def run(key, link=GETCOMICS, **host):
        config = SimpleNamespace(DDL_LOCATION=str(tmp_path), ENABLE_PROXY=False, PIXELDRAIN_API_KEY=key)
        monkeypatch.setattr(runtime.current(), "config", config, raising=False)
        monkeypatch.setattr("comicarr.app.core.db.upsert", lambda *args, **kwargs: None)
        host = Pixeldrain(**host)
        monkeypatch.setattr(requests.Session, "get_adapter", lambda _self, url: host)
        result = pixeldrain.PixelDrain().ddl_download(link, "post", "issue-1")
        assert result["success"] is True
        assert (tmp_path / "Example[__issue-1__].cbz").read_bytes() == BODY
        return host.asked

    return run


@pytest.mark.parametrize("key", [None, "", " ", "None"])
def test_without_a_key_no_request_names_an_account(download, key):
    assert download(key) == [(GETCOMICS, None), (VIEWER, None), (INFO, None), (FILE, None)]


@pytest.mark.parametrize("key", [KEY, " %s\n" % KEY])
def test_the_key_goes_to_pixeldrain_and_not_to_getcomics(download, key):
    sent = _basic_auth_str("", KEY)

    asked = download(key)

    assert asked[0] == (GETCOMICS, None)
    assert asked[-2:] == [(INFO, sent), (FILE, sent)]


@pytest.mark.parametrize("link", ["http://pixeldrain.com/u/abcd1234", "https://pixeldrain.com.example/u/abcd1234"])
def test_the_key_is_not_sent_unencrypted_or_to_a_lookalike(download, link):
    assert download(KEY, link)[0] == (link, None)


def test_the_key_does_not_follow_a_redirect_to_another_host(download):
    mirror = "https://storage.example/abcd1234"

    assert download(KEY, mirror=mirror)[-1] == (mirror, None)


def test_a_refused_key_is_reported_and_the_download_goes_on_without_it(download, caplog):
    asked = download("old-key")

    old = _basic_auth_str("", "old-key")
    assert asked[-3:] == [(INFO, old), (INFO, None), (FILE, None)]
    assert "refused the API key" in caplog.text
    assert "old-key" not in caplog.text


def test_the_key_is_stored_encrypted_and_kept_out_of_logs():
    assert configured_secrets(SimpleNamespace(PIXELDRAIN_API_KEY=KEY)) == [KEY]
