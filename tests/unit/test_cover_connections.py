#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Covers from one host share a few connections, and every check of a single fetch still holds.

A real local server stands in for the image hosts: only the name lookup is replaced.
"""

import datetime
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from comicarr.app.metadata import image_fetch

HOST = "comicvine.gamespot.com"
URL = "http://" + HOST + "/%s.jpg"
CLOSE = object()
SILENCE = object()


def _reply(body, status="200 OK", content_type="image/jpeg", extra=""):
    head = "HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n%s\r\n" % (status, content_type, len(body), extra)
    return head.encode() + body


class FakeHost:
    """An image host. ``answer(path, nth)`` gives the bytes for the nth request on a connection."""

    def __init__(self, tls=None):
        self.answer = lambda path, _nth: _reply(path.encode())
        self.requests = []
        self.connections = 0
        self.open = 0
        self._tls = tls
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._listener = socket.create_server(("127.0.0.1", 0), backlog=128)
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                connection, _peer = self._listener.accept()
            except OSError:
                return
            with self._lock:
                self.connections += 1
                self.open += 1
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection):
        try:
            if self._tls:
                connection = self._tls.wrap_socket(connection, server_side=True)
            nth = 0
            while True:
                request = b""
                while b"\r\n\r\n" not in request:
                    received = connection.recv(65536)
                    if not received:
                        return
                    request += received
                nth += 1
                text = request.decode()
                with self._lock:
                    self.requests.append(text)
                answer = self.answer(text.split()[1], nth)
                if answer is SILENCE:
                    self._stop.wait(5)
                    return
                if answer is CLOSE:
                    return
                connection.sendall(answer)
        except OSError:
            pass
        finally:
            connection.close()
            with self._lock:
                self.open -= 1

    def close(self):
        self._stop.set()
        self._listener.close()


def _start_over():
    image_fetch.forget_failures()
    if image_fetch._closer is not None:
        image_fetch._closer.cancel()
        image_fetch._closer = None


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    _start_over()
    yield
    _start_over()


@pytest.fixture
def names(monkeypatch):
    """Which local port each host name leads to, and every lookup made."""
    found = {"ports": {}, "lookups": []}
    lookup = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        if host == "127.0.0.1":
            return lookup(host, port, *args, **kwargs)
        found["lookups"].append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", found["ports"][host]))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return found


@pytest.fixture
def host(names):
    fake = FakeHost()
    names["ports"][HOST] = fake.port
    yield fake
    fake.close()


def _wait_for(condition):
    deadline = time.monotonic() + 5
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    return condition()


def _fetch(name):
    return image_fetch.fetch_allowed_image(URL % name)


def _image(name):
    return b"/%s.jpg" % str(name).encode(), "image/jpeg"


def test_covers_of_a_page_share_one_connection(host, names):
    assert [_fetch(n) for n in range(20)] == [_image(n) for n in range(20)]
    assert host.connections == 1
    assert names["lookups"] == [HOST]


def test_many_threads_get_their_own_cover_and_leave_few_connections(host):
    with ThreadPoolExecutor(24) as threads:
        assert list(threads.map(_fetch, range(300))) == [_image(n) for n in range(300)]
    assert host.connections < 300
    assert _wait_for(lambda: host.open <= image_fetch.MAX_KEPT_PER_HOST)


def test_cookies_are_neither_kept_nor_sent(host):
    host.answer = lambda path, _nth: _reply(path.encode(), extra="Set-Cookie: seen=1; Path=/\r\n")
    assert [_fetch(n) for n in range(3)] == [_image(n) for n in range(3)]
    assert host.connections == 1
    assert not any("cookie:" in request.lower() for request in host.requests)
    [(_opened_at, session)] = image_fetch._kept["http://" + HOST]
    assert len(session.cookies) == 0


@pytest.mark.parametrize(
    "refused",
    [
        _reply(b"", status="302 Found", extra="Location: http://127.0.0.1/secret\r\n"),
        _reply(b"<html>", content_type="text/html"),
        b"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
        % (image_fetch.MAX_IMAGE_BYTES + 1),
        b"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nTransfer-Encoding: chunked\r\n\r\n"
        + (b"10000\r\n" + b"a" * 65536 + b"\r\n") * 161,
    ],
    ids=["redirect", "content type", "stated size", "real size"],
)
def test_a_kept_connection_has_the_same_checks_and_is_dropped_after_a_refusal(host, names, refused):
    host.answer = lambda path, _nth: refused if "bad" in path else _reply(path.encode())
    assert _fetch("a") == _image("a")
    assert _fetch("bad") is None
    assert len(host.requests) == 2, "a refused answer is final: nothing is asked again or followed"
    assert host.connections == 1

    assert _fetch("b") == _image("b")
    assert host.connections == 2
    assert set(names["lookups"]) == {HOST}


def test_only_allowlisted_hosts_are_reached_and_each_has_its_own_connection(host, names):
    other = FakeHost()
    other.answer = lambda _path, _nth: _reply(b"other")
    names["ports"]["static.metron.cloud"] = other.port
    try:
        assert _fetch("a") == _image("a")
        assert image_fetch.fetch_allowed_image("http://127.0.0.1:%d/secret.jpg" % host.port) is None
        assert image_fetch.fetch_allowed_image("http://%s.evil.example/a.jpg" % HOST) is None
        assert image_fetch.fetch_allowed_image("http://static.metron.cloud/a.jpg") == (b"other", "image/jpeg")
        assert (len(host.requests), len(other.requests)) == (1, 1)
    finally:
        other.close()


def test_a_changed_dns_answer_does_not_move_a_kept_connection(host, names):
    elsewhere = FakeHost()
    try:
        assert _fetch("a") == _image("a")
        names["ports"][HOST] = elsewhere.port
        assert _fetch("b") == _image("b")
        assert (host.connections, elsewhere.connections) == (1, 0)
    finally:
        elsewhere.close()


def test_a_connection_the_host_closed_costs_nothing(host):
    host.answer = lambda path, _nth: _reply(path.encode(), extra="Connection: close\r\n")
    assert [_fetch(n) for n in range(4)] == [_image(n) for n in range(4)]
    assert len(host.requests) == 4


def test_a_connection_closed_under_the_request_is_tried_once_more_on_a_new_one(host):
    host.answer = lambda path, nth: CLOSE if nth == 2 else _reply(path.encode())
    assert _fetch("a") == _image("a")
    assert _fetch("b") == _image("b")
    assert host.connections == 2
    assert image_fetch._host_failures == {}


def test_a_silent_connection_is_given_up_early_and_the_host_is_not_trusted_for_a_while(host, monkeypatch):
    monkeypatch.setattr(image_fetch, "_KEPT_TIMEOUT", (5, 0.2))
    timeouts = []
    read_image = image_fetch._read_image
    monkeypatch.setattr(image_fetch, "_read_image", lambda *args: timeouts.append(args[1]) or read_image(*args))
    host.answer = lambda path, nth: SILENCE if nth == 2 else _reply(path.encode())
    assert [_fetch(n) for n in range(4)] == [_image(n) for n in range(4)]
    assert len(host.requests) == 5, "only the first cover after the silence waits for it"
    assert timeouts == [(5, 10), (5, 0.2), (5, 10), (5, 10), (5, 10)]
    assert host.connections == 4

    host.answer = lambda path, _nth: _reply(path.encode())
    image_fetch._no_reuse_until["http://" + HOST] = time.monotonic() - 1
    assert [_fetch(n) for n in range(2)] == [_image(n) for n in range(2)]
    assert host.connections == 5


def test_a_host_that_goes_down_fails_once_for_each_cover(host):
    assert _fetch("a") == _image("a")
    host.answer = lambda _path, _nth: CLOSE
    assert [_fetch(n) for n in range(5)] == [None] * 5
    assert image_fetch._host_failures[HOST][0] == 3
    assert len(host.requests) == 1 + 1 + 3


def test_nothing_stays_open_when_no_cover_is_asked_for(host, monkeypatch):
    monkeypatch.setattr(image_fetch, "KEPT_CONNECTION_SECONDS", 0.2)
    assert _fetch("a") == _image("a")
    assert _wait_for(lambda: host.connections == 1 and host.open == 0)
    assert _wait_for(lambda: image_fetch._closer is None)


def test_a_connection_is_not_reused_after_its_time_and_never_holds_up_a_stop(host):
    assert _fetch("a") == _image("a")
    assert image_fetch._closer.daemon
    [connection] = image_fetch._kept["http://" + HOST]
    image_fetch._kept["http://" + HOST] = [(connection[0] - image_fetch.KEPT_CONNECTION_SECONDS, connection[1])]
    assert _fetch("b") == _image("b")
    assert host.connections == 2


def test_expired_connections_do_not_take_the_place_of_new_ones(host):
    origin = "http://" + HOST
    old = time.monotonic() - image_fetch.KEPT_CONNECTION_SECONDS
    image_fetch._kept[origin] = [(old, image_fetch._new_session()) for _ in range(image_fetch.MAX_KEPT_PER_HOST)]
    assert [_fetch(n) for n in range(3)] == [_image(n) for n in range(3)]
    assert host.connections == 1
    assert len(image_fetch._kept[origin]) == 1


def test_a_proxy_is_used_from_the_moment_it_is_set(host, monkeypatch):
    proxy = FakeHost()
    proxy.answer = lambda _path, _nth: _reply(b"proxied")
    try:
        assert _fetch("a") == _image("a")
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:%d" % proxy.port)
        assert [_fetch(n) for n in range(3)] == [(b"proxied", "image/jpeg")] * 3
        assert len(host.requests) == 1
        assert proxy.connections == 1
        assert proxy.requests[0].startswith("GET http://%s/0.jpg " % HOST)
    finally:
        proxy.close()


def _certificate(folder):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = folder / "host.pem"
    path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        + certificate.public_bytes(serialization.Encoding.PEM)
    )
    return path


def test_the_certificate_is_checked_on_every_new_connection(names, monkeypatch, tmp_path):
    pem = _certificate(tmp_path)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(pem)
    fake = FakeHost(tls)
    names["ports"][HOST] = names["ports"]["static.metron.cloud"] = fake.port
    url = "https://" + HOST + "/a.jpg"
    try:
        monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(pem))
        assert [image_fetch.fetch_allowed_image(url) for _ in range(3)] == [_image("a")] * 3
        assert fake.connections == 1
        assert image_fetch.fetch_allowed_image("https://static.metron.cloud/a.jpg") is None

        # A kept connection does not carry over to other certificate settings.
        monkeypatch.delenv("REQUESTS_CA_BUNDLE")
        assert image_fetch.fetch_allowed_image(url) is None
        assert len(fake.requests) == 3
    finally:
        fake.close()
