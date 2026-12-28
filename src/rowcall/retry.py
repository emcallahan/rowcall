"""Pace requests and retry the ones that are safe to retry.

The key rule: never retry in a way that could do something twice.

- If the request never reached the server, retrying is always safe.
- If the server answered 429 (too many requests) or 503 (unavailable), it is
  telling us it did not do the work, so retrying is safe.
- If the request timed out, the connection dropped, or a gateway answered 502
  or 504, the server may already have done the work. Retrying is only safe for
  methods that give the same result when repeated (GET, PUT, DELETE, ...), not
  for POST or PATCH, which could create duplicates.
"""

from __future__ import annotations

import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

from .sender import FAIL_CONNECT, FAIL_DROPPED, FAIL_TIMEOUT, SendResult
from .template import RenderedRequest

RETRY_ANY_METHOD = {429, 503}
RETRY_REPEATABLE_ONLY = {502, 504}
REPEATABLE_METHODS = {"GET", "HEAD", "OPTIONS", "PUT", "DELETE"}


@dataclass
class RetryPolicy:
    max_retries: int = 3
    base_delay: float = 1.0  # first wait when the server gives no Retry-After; doubles each time
    max_wait: float = 60.0  # never wait longer than this for one retry
    # "Too many requests" is about timing, not about this row, and nothing was
    # done. Allow more tries, so rows do not fail while a limit resets.
    rate_limit_retries: int = 8

    def limit(self, result: SendResult) -> int:
        if result.status == 429 and self.max_retries > 0:
            return max(self.max_retries, self.rate_limit_retries)
        return self.max_retries


def is_retryable(method: str, result: SendResult) -> bool:
    if result.ok:
        return False
    if result.failure == FAIL_CONNECT:
        return True
    if result.status in RETRY_ANY_METHOD:
        return True
    if method.upper() in REPEATABLE_METHODS:
        return result.status in RETRY_REPEATABLE_ONLY or result.failure in (FAIL_TIMEOUT, FAIL_DROPPED)
    return False


def retry_delay(policy: RetryPolicy, retry_number: int, retry_after: float | None) -> float:
    if retry_after is not None:
        return retry_after
    return min(policy.base_delay * (2 ** (retry_number - 1)), policy.max_wait)


RATE_UNITS = {"second": 1, "minute": 60, "hour": 3600}
RATE_PATTERN = re.compile(r"\s*(-?\d*\.?\d+)\s*(?:/\s*(s|sec|second|m|min|minute|h|hr|hour)s?)?\s*", re.IGNORECASE)


def parse_rate(text: str) -> float:
    """Requests per second from text like "5", "100/min" or "1000/hour"."""
    match = RATE_PATTERN.fullmatch(text)
    if not match:
        raise ValueError(f"'{text}' is not a rate. Use a number per second, or something like 100/min or 1000/hour")
    unit = next(name for name in RATE_UNITS if name.startswith((match.group(2) or "s").lower()[0]))
    return float(match.group(1)) / RATE_UNITS[unit]


def describe_rate(per_second: float) -> str:
    """The most natural way to say it: 1.6667 per second is "100 per minute"."""
    if per_second <= 0:
        return "no limit"
    choices = [(per_second * seconds, unit) for unit, seconds in RATE_UNITS.items()]
    big_enough = [c for c in choices if c[0] >= 0.9999] or choices[-1:]
    exact = [c for c in big_enough if abs(c[0] * 10 - round(c[0] * 10)) < 1e-6]
    value, unit = (exact or big_enough)[0]
    return f"{round(value, 1 if value < 100 else 0):,g} per {unit}"


class RateLimiter:
    """Spaces out request starts so there are at most `per_second` per second.

    With slow_down, it also listens to the server. Each "too many requests"
    answer halves the pace. After a run of good answers the pace creeps back up,
    but stays below the pace that hit the limit, and never above `per_second`.
    """

    MIN_RATE = 1 / 60  # slowing down stops at one request a minute
    GOOD_BEFORE_FASTER = 20
    WATCHED = 10  # how many recent starts to measure the real pace from

    def __init__(
        self,
        per_second: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        slow_down: bool = False,
        nap: float | None = None,
    ):
        self.clock = clock
        self.sleep = sleep
        self.slow_down = slow_down
        self.nap = nap  # sleep in pieces this long, so a change of pace is noticed while waiting
        self.slowed = False
        self._last: float | None = None
        self._starts: deque[float] = deque(maxlen=self.WATCHED)
        self.set_rate(per_second)

    def set_rate(self, per_second: float) -> None:
        """Choose a new pace. Forgets any slowing down so far."""
        self.per_second = per_second  # the pace right now, 0 for no limit
        self.chosen = per_second
        self._ceiling = per_second
        self._good = 0

    def wait(self) -> None:
        now = self.clock()
        while self._last is not None and self.per_second > 0:
            due = self._last + 1 / self.per_second
            if due <= now:
                break
            if self.nap is None:
                self.sleep(due - now)
                now = due
                break
            self.sleep(min(due - now, self.nap))
            now = self.clock()
        self._last = now
        self._starts.append(now)

    def heard(self, result: SendResult) -> bool:
        """Take note of an answer. Returns True if the pace was lowered because of it."""
        if not self.slow_down:
            return False
        if not is_rate_limited(result):
            self._good += 1
            if self._good >= self.GOOD_BEFORE_FASTER and 0 < self.per_second < self._ceiling:
                self.per_second = min(self.per_second * 1.25, self._ceiling)
                self._good = 0
            return False

        before = self._real_pace()
        self._ceiling = min(0.9 * before, self._ceiling or before)
        self.per_second = max(before / 2, min(self.MIN_RATE, before))
        self._good = 0
        self._starts.clear()
        self.slowed = True
        return True

    def _real_pace(self) -> float:
        """The pace requests were really going at. Slow answers can keep it well under the chosen one."""
        pace = self.per_second
        if len(self._starts) > 1 and self._starts[-1] > self._starts[0]:
            measured = (len(self._starts) - 1) / (self._starts[-1] - self._starts[0])
            pace = min(pace, measured) if pace > 0 else measured
        return pace if pace > 0 else 5.0


def is_rate_limited(result: SendResult) -> bool:
    return result.status == 429 or (result.status == 503 and result.retry_after is not None)


SendFn = Callable[..., SendResult]
OnRetry = Callable[[int, int, SendResult, float], None]  # retry number, most allowed, result, wait


class RetryingSender:
    def __init__(
        self,
        send_fn: SendFn,
        policy: RetryPolicy,
        limiter: RateLimiter,
        sleep: Callable[[float], None] = time.sleep,
        on_retry: OnRetry | None = None,
        on_slower: Callable[[float], None] | None = None,
    ):
        self.send_fn = send_fn
        self.policy = policy
        self.limiter = limiter
        self.sleep = sleep
        self.on_retry = on_retry
        self.on_slower = on_slower
        # True once a request for the current row has gone out. Used after
        # Ctrl+C to tell "not sent" apart from "may have been sent".
        self.attempted = False

    def send(self, request: RenderedRequest) -> tuple[SendResult, int]:
        self.attempted = False
        attempts = 0
        while True:
            self.limiter.wait()
            self.attempted = True
            attempts += 1
            result = self.send_fn(request)
            if self.limiter.heard(result) and self.on_slower:
                self.on_slower(self.limiter.per_second)

            if attempts > self.policy.limit(result) or not is_retryable(request.method, result):
                return result, attempts

            delay = retry_delay(self.policy, attempts, result.retry_after)
            if delay > self.policy.max_wait:
                result.error += f" (server asked to wait {delay:g}s, longer than --max-wait)"
                return result, attempts

            if self.on_retry:
                self.on_retry(attempts, self.policy.limit(result), result, delay)
            self.sleep(delay)
