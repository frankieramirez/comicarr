#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Security — JWT auth, API key auth, OPDS Basic Auth, rate limiting.

Uses PyJWT (not python-jose — abandoned with CVE-2024-33663).
Algorithm is pinned to HS256 to prevent algorithm confusion attacks.
"""

import hmac
import os
import re
import secrets
import tempfile
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import APIKeyHeader, HTTPBasic, HTTPBasicCredentials

from comicarr.app.core import logger
from comicarr.app.core.context import AppContext, get_context

JWT_ALGORITHM = "HS256"
COOKIE_NAME = "comicarr_session"

http_basic = HTTPBasic(auto_error=False)
api_key_header = APIKeyHeader(name="X-Api-Key", auto_error=False)


class LoginRateLimiter(object):
    def __init__(self, max_attempts=5, lockout_seconds=300):
        self._attempts = defaultdict(list)
        self._lock = threading.Lock()
        self.max_attempts = max_attempts
        self.lockout_seconds = lockout_seconds

    def is_locked_out(self, ip):
        with self._lock:
            now = time.monotonic()
            cutoff = now - self.lockout_seconds
            recent = [t for t in self._attempts[ip] if t > cutoff]
            if recent:
                self._attempts[ip] = recent
            else:
                self._attempts.pop(ip, None)
            return len(recent) >= self.max_attempts

    def record_failure(self, ip):
        with self._lock:
            self._attempts[ip].append(time.monotonic())
            if len(self._attempts) > 10000:
                self._prune_stale()

    def _prune_stale(self):
        """Remove all expired entries. Called under lock."""
        now = time.monotonic()
        cutoff = now - self.lockout_seconds
        stale_ips = [ip for ip, times in self._attempts.items() if not any(t > cutoff for t in times)]
        for ip in stale_ips:
            del self._attempts[ip]

    def record_success(self, ip):
        with self._lock:
            self._attempts.pop(ip, None)


# Apart from the login page's limiter: behind a reverse proxy every client has
# one address, so a reading app with an old password would lock the web login.
_OPDS_LIMITER = LoginRateLimiter()


JWT_KEY_BYTES = 32
JWT_KEY_FILENAME = "jwt.key"


def _jwt_key_path(secure_dir):
    if not secure_dir:
        raise RuntimeError("Persistent JWT key storage is unavailable")
    return os.path.join(secure_dir, JWT_KEY_FILENAME)


def _replace_jwt_key(secure_dir, key):
    """Publish a JWT key through a mode-0600 same-directory atomic replace."""
    if len(key) != JWT_KEY_BYTES:
        raise ValueError("JWT keys must contain exactly %d bytes" % JWT_KEY_BYTES)

    key_path = _jwt_key_path(secure_dir)
    temp_fd = None
    temp_path = None
    try:
        temp_fd, temp_path = tempfile.mkstemp(prefix=".jwt.key.", dir=secure_dir)
        os.chmod(temp_path, 0o600)
        with os.fdopen(temp_fd, "wb") as temp_file:
            temp_fd = None
            temp_file.write(key)
            temp_file.flush()
            os.fsync(temp_file.fileno())

        os.replace(temp_path, key_path)
        temp_path = None
    finally:
        if temp_fd is not None:
            os.close(temp_fd)
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except FileNotFoundError:
                pass
            except OSError as e:
                logger.warn("[AUTH] Unable to remove JWT key temp file: %s" % type(e).__name__)


def load_or_create_jwt_key(secure_dir):
    """Load JWT key from SECURE_DIR/jwt.key, or generate one.

    Separate from the Fernet master key — limits blast radius.
    """
    key_path = _jwt_key_path(secure_dir)
    if os.path.exists(key_path):
        with open(key_path, "rb") as f:
            key = f.read()
        if len(key) != JWT_KEY_BYTES:
            raise ValueError("Persisted JWT key must contain exactly %d bytes" % JWT_KEY_BYTES)
        return key

    key = os.urandom(JWT_KEY_BYTES)
    _replace_jwt_key(secure_dir, key)
    return key


def rotate_jwt_key(secure_dir):
    """Atomically replace the persisted key used to sign UI sessions."""
    key = os.urandom(JWT_KEY_BYTES)
    _replace_jwt_key(secure_dir, key)
    return key


def rotate_runtime_jwt_key(ctx):
    """Rotate durable and in-memory session authority as one serialized action."""
    with ctx.runtime_lock:
        key = rotate_jwt_key(ctx.jwt_secure_dir)
        ctx.jwt_secret_key = key
        return key


def create_session_token(username, secret_key, generation, login_timeout=43800):
    """Create JWT with revocation support via generation counter."""
    expire = datetime.now(tz=timezone.utc) + timedelta(minutes=login_timeout)
    return jwt.encode(
        {"sub": username, "exp": expire, "gen": generation},
        secret_key,
        algorithm=JWT_ALGORITHM,
    )


def validate_jwt_token(token, secret_key, current_generation):
    """Validate a JWT session token for the FastAPI application.

    Returns the username on success, None on failure.
    """
    try:
        payload = jwt.decode(token, secret_key, algorithms=[JWT_ALGORITHM])
        if payload.get("gen") != current_generation:
            return None
        return payload["sub"]
    except jwt.InvalidTokenError:
        return None


def require_session(request: Request, ctx: AppContext = Depends(get_context)):
    """Dependency: require a valid JWT session cookie."""
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    username = validate_jwt_token(token, ctx.jwt_secret_key, ctx.jwt_generation)
    if username is None:
        raise HTTPException(status_code=401, detail="Session expired or invalid")
    return username


def require_api_key(scope="full"):
    """Factory: creates a dependency that validates an API key for the given scope.

    Scopes: "full" (persistent config key), "download" (ephemeral per-session),
    "sse" (ephemeral per app start).
    """

    def dependency(
        api_key: str = Depends(api_key_header),
        ctx: AppContext = Depends(get_context),
    ):
        if api_key is None:
            raise HTTPException(status_code=401, detail="API key required")
        key_map = {
            "full": getattr(ctx.config, "API_KEY", None) if ctx.config else None,
            "sse": ctx.sse_key,
        }
        expected = key_map.get(scope)
        if not expected or not hmac.compare_digest(api_key, expected):
            raise HTTPException(status_code=401, detail="Invalid API key")

    return dependency


def _opds_challenge(detail):
    """401 for OPDS with a Basic challenge, so readers prompt for credentials."""
    return HTTPException(
        status_code=401,
        detail=detail,
        headers={"WWW-Authenticate": 'Basic realm="Comicarr OPDS", charset="UTF-8"'},
    )


def require_opds_auth(
    request: Request,
    credentials: HTTPBasicCredentials = Depends(http_basic),
    ctx: AppContext = Depends(get_context),
):
    """Dependency: HTTP Basic auth for OPDS feeds.

    Supports bcrypt hashes, legacy base64, and plaintext (with auto-upgrade).
    """
    if not (ctx.config and getattr(ctx.config, "OPDS_ENABLE", False)):
        # Answer before checking credentials, so a disabled feed cannot be
        # used to test the web UI password.
        raise HTTPException(status_code=404, detail="OPDS not enabled")
    if credentials is None:
        raise _opds_challenge("OPDS authentication required")

    ip = request.client.host if request.client else "unknown"
    if _OPDS_LIMITER.is_locked_out(ip):
        raise HTTPException(status_code=429, detail="Too many failed sign-in attempts")
    try:
        username = _check_opds_credentials(credentials, ctx)
    except HTTPException:
        _OPDS_LIMITER.record_failure(ip)
        raise
    _OPDS_LIMITER.record_success(ip)
    return username


# Reading apps send the password with every page, and one bcrypt check takes
# longer than sending the page. A match is remembered for a few minutes as a
# keyed digest that covers the stored hash read for this request, so a changed
# username or password never meets an old entry.
_OPDS_VERIFIED_SECONDS = 300
_OPDS_VERIFIED_MAX = 8
_OPDS_VERIFIED_KEY = os.urandom(32)
_opds_verified = {}
_opds_verified_lock = threading.Lock()


def _verify_opds_bcrypt(username, password, stored):
    from comicarr.app.core import encrypted

    # The password goes last: it is the only part a client can put a NUL in.
    message = "\0".join((username, stored, password)).encode("utf-8")
    digest = hmac.digest(_OPDS_VERIFIED_KEY, message, "sha256")
    with _opds_verified_lock:
        known, expires = _opds_verified.get(username, (b"", 0.0))
    if hmac.compare_digest(known, digest) and time.monotonic() < expires:
        return True
    if not encrypted.verify_password(password, stored):
        return False
    with _opds_verified_lock:
        if len(_opds_verified) >= _OPDS_VERIFIED_MAX:
            _opds_verified.clear()
        _opds_verified[username] = (digest, time.monotonic() + _OPDS_VERIFIED_SECONDS)
    return True


def _check_opds_credentials(credentials, ctx):
    from comicarr.app.core import encrypted

    username = credentials.username
    password = credentials.password

    valid_users = {}
    if ctx.config:
        opds_user = getattr(ctx.config, "OPDS_USERNAME", None)
        opds_pass = getattr(ctx.config, "OPDS_PASSWORD", None)
        if opds_user:
            valid_users[opds_user] = opds_pass
        http_user = getattr(ctx.config, "HTTP_USERNAME", None)
        http_pass = getattr(ctx.config, "HTTP_PASSWORD", None)
        if http_user and http_user != opds_user:
            valid_users[http_user] = http_pass

    stored = valid_users.get(username)
    if stored is None:
        raise _opds_challenge("Invalid credentials")

    if stored.startswith("$2b$") or stored.startswith("$2a$"):
        if not _verify_opds_bcrypt(username, password, stored):
            raise _opds_challenge("Invalid credentials")
    elif stored.startswith("^~$z$"):
        edc = encrypted.Encryptor(stored, logon=True)
        ed_chk = edc.decrypt_it()
        if not (ed_chk["status"] is True and ed_chk["password"] == password):
            raise _opds_challenge("Invalid credentials")
    else:
        if password != stored:
            raise _opds_challenge("Invalid credentials")

    return username


def generate_ephemeral_key():
    """Generate a random hex key for download/SSE API keys."""
    return secrets.token_hex(16)


def apiremove(apistring, apitype):
    if apitype == "nzb":
        value_regex = re.compile("(?<=apikey=)(?P<value>.*?)(?=$)")
        apiremoved = value_regex.sub("xUDONTNEEDTOKNOWTHISx", apistring)
    else:
        value_regex1 = re.compile("(?<=%26i=1%26r=)(?P<value>.*?)(?=" + str(apitype) + ")")
        apiremoved1 = value_regex1.sub("xUDONTNEEDTOKNOWTHISx", apistring)
        value_regex = re.compile("(?<=apikey=)(?P<value>.*?)(?=" + str(apitype) + ")")
        apiremoved = value_regex.sub("xUDONTNEEDTOKNOWTHISx", apiremoved1)

    return apiremoved
