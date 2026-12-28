#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
RPM + daily token budget rate limiter for AI provider calls.

Two limits enforced:
  1. Requests per minute (sliding window)
  2. Daily token budget (resets on date change)
"""

import datetime
import threading
import time


class AIRateLimiter:
    def __init__(self, rpm_limit=20, daily_token_limit=100000):
        self._rpm_limit = rpm_limit
        self._daily_token_limit = daily_token_limit
        self._request_timestamps = []
        self._today_tokens = 0
        self._today_requests = 0
        self._current_date = datetime.date.today().isoformat()
        self._lock = threading.Lock()

    def can_request(self):
        with self._lock:
            self._maybe_reset_daily()
            self._prune_rpm_window()

            if len(self._request_timestamps) >= self._rpm_limit:
                return False
            if self._today_tokens >= self._daily_token_limit:
                return False
            return True

    def reserve_request(self):
        """Atomically claim an RPM slot before sending a provider request."""
        with self._lock:
            self._maybe_reset_daily()
            self._prune_rpm_window()
            if len(self._request_timestamps) >= self._rpm_limit or self._today_tokens >= self._daily_token_limit:
                return False
            self._request_timestamps.append(time.time())
            self._today_requests += 1
            return True

    def record_usage(self, tokens):
        """Charge response tokens for a previously reserved request."""
        with self._lock:
            self._maybe_reset_daily()
            self._today_tokens += max(0, int(tokens or 0))

    def record_response(self, response, prompt=""):
        """Charge a reserved request what its answer says it used; return (prompt, completion) tokens."""
        used = getattr(response, "usage", None)
        if used is None:
            # One UTF-8 byte per token is a conservative budget estimate for
            # OpenAI-compatible tokenizers when a provider omits usage.
            try:
                raw = response.choices[0].message.content or ""
            except (AttributeError, IndexError, TypeError):
                raw = ""
            tokens = len(prompt.encode("utf-8")), len(raw.encode("utf-8"))
        else:
            sent = int(getattr(used, "prompt_tokens", 0) or 0)
            received = int(getattr(used, "completion_tokens", 0) or 0)
            total = int(getattr(used, "total_tokens", 0) or 0)
            tokens = sent, max(received, total - sent)
        self.record_usage(sum(tokens))
        return tokens

    def record_request(self, tokens):
        with self._lock:
            self._maybe_reset_daily()
            now = time.time()
            self._request_timestamps.append(now)
            self._today_tokens += tokens
            self._today_requests += 1

    def update_limits(self, rpm_limit, daily_token_limit):
        with self._lock:
            self._rpm_limit = rpm_limit
            self._daily_token_limit = daily_token_limit

    @property
    def today_tokens(self):
        with self._lock:
            self._maybe_reset_daily()
            return self._today_tokens

    @property
    def today_requests(self):
        with self._lock:
            self._maybe_reset_daily()
            return self._today_requests

    def _prune_rpm_window(self):
        """Remove timestamps older than 60 seconds.

        Must be called while holding self._lock.
        """
        cutoff = time.time() - 60
        self._request_timestamps = [t for t in self._request_timestamps if t > cutoff]

    def _maybe_reset_daily(self):
        """Reset daily counters when the date changes.

        Must be called while holding self._lock.
        """
        today = datetime.date.today().isoformat()
        if today != self._current_date:
            self._current_date = today
            self._today_tokens = 0
            self._today_requests = 0
