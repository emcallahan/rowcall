from datetime import datetime, timezone

import pytest

from rowcall.retry import RateLimiter, RetryingSender, RetryPolicy, describe_rate, is_retryable, parse_rate, retry_delay
from rowcall.sender import (
    FAIL_CONNECT,
    FAIL_DROPPED,
    FAIL_HTTP,
    FAIL_TIMEOUT,
    SendResult,
    parse_retry_after,
)
from rowcall.template import RenderedRequest


def result(status=None, failure=FAIL_HTTP, retry_after=None, ok=False):
    return SendResult(status, ok, "", "" if ok else f"HTTP {status}", 5, failure, retry_after)


OK = SendResult(200, True, "", "", 5)


@pytest.mark.parametrize(
    "method, res, expected",
    [
        ("POST", OK, False),
        ("POST", result(failure=FAIL_CONNECT), True),  # never reached the server
        ("POST", result(429), True),  # server says it did nothing
        ("POST", result(503), True),
        ("POST", result(500), False),  # a real error: retrying will not help
        ("POST", result(400), False),
        # The server may already have acted on these, so only repeatable methods retry.
        ("POST", result(502), False),
        ("POST", result(failure=FAIL_TIMEOUT), False),
        ("PATCH", result(failure=FAIL_DROPPED), False),
        ("PUT", result(502), True),
        ("DELETE", result(504), True),
        ("GET", result(failure=FAIL_TIMEOUT), True),
        ("DELETE", result(failure=FAIL_DROPPED), True),
    ],
)
def test_is_retryable(method, res, expected):
    assert is_retryable(method, res) is expected


def test_retry_delay_doubles_and_caps():
    policy = RetryPolicy(base_delay=1, max_wait=5)
    assert [retry_delay(policy, n, None) for n in (1, 2, 3, 4)] == [1, 2, 4, 5]


def test_retry_delay_uses_retry_after():
    assert retry_delay(RetryPolicy(), 1, 7.0) == 7.0


def test_parse_retry_after():
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    assert parse_retry_after("3") == 3.0
    assert parse_retry_after("Thu, 01 Jan 2026 12:00:10 GMT", now=now) == 10.0
    assert parse_retry_after("Thu, 01 Jan 2026 11:00:00 GMT", now=now) == 0.0
    assert parse_retry_after("soon") is None
    assert parse_retry_after(None) is None


class FakeClock:
    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(round(seconds, 6))
        self.now += seconds


def test_rate_limiter_spaces_requests():
    clock = FakeClock()
    limiter = RateLimiter(4, clock=clock, sleep=clock.sleep)
    for _ in range(3):
        limiter.wait()
    assert clock.sleeps == [0.25, 0.25]


def test_rate_limiter_does_not_wait_when_requests_are_slow():
    clock = FakeClock()
    limiter = RateLimiter(4, clock=clock, sleep=clock.sleep)
    limiter.wait()
    clock.now += 1  # the request itself took a second
    limiter.wait()
    assert clock.sleeps == []


def test_rate_zero_means_no_limit():
    clock = FakeClock()
    limiter = RateLimiter(0, clock=clock, sleep=clock.sleep)
    for _ in range(5):
        limiter.wait()
    assert clock.sleeps == []


def make_sender(responses, max_retries=3, max_wait=60):
    calls = []
    sleeps = []

    def send_fn(request):
        calls.append(request)
        return responses[min(len(calls) - 1, len(responses) - 1)]

    sender = RetryingSender(
        send_fn,
        RetryPolicy(max_retries=max_retries, base_delay=1, max_wait=max_wait),
        RateLimiter(0),
        sleep=sleeps.append,
    )
    return sender, calls, sleeps


REQ = RenderedRequest("POST", "https://x", {}, None)


def test_retries_until_success():
    sender, calls, sleeps = make_sender([result(429), result(503), OK])
    res, attempts = sender.send(REQ)
    assert res.ok and attempts == 3 and len(calls) == 3
    assert sleeps == [1, 2]


def test_gives_up_after_max_retries():
    sender, calls, sleeps = make_sender([result(503)], max_retries=2)
    res, attempts = sender.send(REQ)
    assert not res.ok and attempts == 3
    assert sleeps == [1, 2]


def test_does_not_retry_unsafe_failure():
    sender, calls, sleeps = make_sender([result(failure=FAIL_TIMEOUT)])
    res, attempts = sender.send(REQ)
    assert attempts == 1 and sleeps == []


def test_gives_up_when_server_asks_to_wait_too_long():
    sender, calls, sleeps = make_sender([result(503, retry_after=600)], max_wait=60)
    res, attempts = sender.send(REQ)
    assert attempts == 1 and sleeps == []
    assert "longer than --max-wait" in res.error


def test_too_many_requests_gets_more_retries_unless_retries_are_off():
    sender, _, sleeps = make_sender([result(429)] * 6 + [OK])
    res, attempts = sender.send(REQ)
    assert res.ok and attempts == 7 and sleeps == [1, 2, 4, 8, 16, 32]
    sender, _, _ = make_sender([result(429)], max_retries=0)
    assert sender.send(REQ)[1] == 1


@pytest.mark.parametrize(
    "text, per_second, said",
    [
        ("5", 5, "5 per second"),
        ("2.5/s", 2.5, "2.5 per second"),
        ("100/min", 100 / 60, "100 per minute"),
        ("1000 / hour", 1000 / 3600, "1,000 per hour"),
        ("30/hr", 30 / 3600, "30 per hour"),
        ("0", 0, "no limit"),
    ],
)
def test_rates_with_units(text, per_second, said):
    assert parse_rate(text) == pytest.approx(per_second)
    assert describe_rate(per_second) == said


@pytest.mark.parametrize("text", ["fast", "5/day", "", "5 per minute", "nan"])
def test_bad_rates(text):
    with pytest.raises(ValueError):
        parse_rate(text)


def paced(limiter, clock, count, answer=OK):
    for _ in range(count):
        limiter.wait()
        limiter.heard(answer)


def test_slows_down_then_recovers_below_the_pace_that_hit_the_limit():
    clock = FakeClock()
    limiter = RateLimiter(10, clock=clock, sleep=clock.sleep, slow_down=True)
    paced(limiter, clock, 5)
    limiter.wait()
    assert limiter.heard(result(429))
    assert limiter.per_second == pytest.approx(5)
    paced(limiter, clock, 19)
    assert limiter.per_second == pytest.approx(5)
    paced(limiter, clock, 300)
    assert limiter.per_second == pytest.approx(9)  # 90% of the pace that was too fast


def test_slows_from_the_real_pace_when_answers_are_slow():
    clock = FakeClock()
    limiter = RateLimiter(100, clock=clock, sleep=clock.sleep, slow_down=True)
    for _ in range(5):
        limiter.wait()
        clock.now += 0.5  # really only 2 per second
    limiter.heard(result(429))
    assert limiter.per_second == pytest.approx(1)


def test_slowing_down_has_a_floor_and_works_with_no_limit_and_can_be_off():
    clock = FakeClock()
    limiter = RateLimiter(0, clock=clock, sleep=clock.sleep, slow_down=True)
    limiter.wait()
    limiter.heard(result(503, retry_after=1))
    assert limiter.per_second == 2.5
    for _ in range(50):
        limiter.heard(result(429))
    assert limiter.per_second == pytest.approx(1 / 60)
    limiter.set_rate(3)
    assert limiter.per_second == limiter.chosen == 3
    assert not RateLimiter(5).heard(result(429))


def test_ordinary_errors_do_not_slow_it_down():
    limiter = RateLimiter(5, slow_down=True)
    assert not any(limiter.heard(result(code)) for code in (400, 500, 503))
    assert limiter.per_second == 5


def test_new_pace_applies_while_waiting():
    clock = FakeClock()

    def sleep(seconds):
        clock.sleep(seconds)
        limiter.set_rate(1)

    limiter = RateLimiter(1 / 3600, clock=clock, sleep=sleep, nap=0.25)
    limiter.wait()
    limiter.wait()
    assert clock.now == pytest.approx(101)
