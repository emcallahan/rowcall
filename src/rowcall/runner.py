"""Check rows and send them. Shared by the command line and the local web page."""

from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Mapping

import requests

from .csvio import CsvData, Row
from .results import ResultsWriter
from .retry import OnRetry, RateLimiter, RetryingSender, RetryPolicy
from .sender import FAIL_DROPPED, FAIL_OTHER, FAIL_TIMEOUT, SendResult, send
from .template import RenderedRequest, RequestTemplate, TemplateError, render

STOPPED_DURING = "stopped while this request was in progress; check whether it went through"
STOPPED_BEFORE = "stopped before sending"


class StopRequested(Exception):
    """Raised by `sleep` or `before_row` to stop a run, the same way Ctrl+C does."""


@dataclass
class CheckedRow:
    row: Row
    request: RenderedRequest | None  # real values, used for sending
    preview: RenderedRequest | None  # secrets masked, safe to print
    problem: str = ""
    duplicate_of: int | None = None  # line of the first row this one matches (see Matching)
    key: bytes | None = None  # the same for rows that match, in any file checked the same way

    def skip_reason(self, skip_duplicates: bool) -> str:
        """Why this row will not be sent, or "" if it will be."""
        if self.problem:
            return self.problem
        if skip_duplicates and self.duplicate_of is not None:
            return f"duplicate of line {self.duplicate_of}"
        return ""


@dataclass
class RowOutcome:
    index: int  # position in the list of checked rows
    line: int  # line number in the CSV
    outcome: str  # sent_ok, sent_failed, skipped, interrupted, or not_sent
    error: str = ""
    result: SendResult | None = None
    attempts: int | None = None


@dataclass
class RunSummary:
    counts: Counter = field(default_factory=Counter)
    interrupted: bool = False


@dataclass(frozen=True)
class Matching:
    """When two rows count as duplicates."""

    columns: tuple[str, ...] = ()  # compare these cells; none means compare the finished request
    ignore_case: bool = False

    def key(self, row: Row, request: RenderedRequest) -> bytes | None:
        """The same for rows that match. None if there is nothing to compare."""
        if self.columns:
            parts: list = [row.values[name].strip() for name in self.columns]
            if not any(parts):
                return None  # rows that are blank in every chosen column are not duplicates of each other
        else:
            parts = [request.method, request.url, request.headers, request.body]
        text = json.dumps(parts, ensure_ascii=False, default=str)
        return hashlib.sha256((text.casefold() if self.ignore_case else text).encode("utf-8")).digest()


@dataclass
class RunSettings:
    rate: float = 5.0
    retries: int = 3
    max_wait: float = 60.0
    timeout: float = 30.0
    skip_duplicates: bool = False
    slow_down: bool = True  # go slower when the server says there are too many requests


def check_rows(
    template: RequestTemplate, data: CsvData, env: Mapping[str, str], matching: Matching = Matching()
) -> list[CheckedRow]:
    checked: list[CheckedRow] = []
    first_line: dict[bytes, int] = {}
    for row in data.rows:
        try:
            preview = render(template, row.values, env, mask_secrets=True)
            request = render(template, row.values, env)
        except TemplateError as exc:
            checked.append(CheckedRow(row, None, None, str(exc)))
            continue
        key = matching.key(row, request)
        first = row.line if key is None else first_line.setdefault(key, row.line)
        checked.append(CheckedRow(row, request, preview, duplicate_of=None if first == row.line else first, key=key))
    return checked


def default_results_path(csv_path: str, folder: Path = Path(".")) -> Path:
    """A name that is not taken yet, even by another file with the same name sent in the same second."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = f"results-{Path(csv_path).stem}-{stamp}"
    path, number = folder / f"{name}.csv", 2
    while path.exists():
        path, number = folder / f"{name}-{number}.csv", number + 1
    return path


class SentRows:
    """The rows of one file that were sent, so a later file can skip rows that match them.

    Only counts requests that worked or may have worked. A row that was never
    sent, or that the server clearly turned down, can still be sent from a later file.
    """

    def __init__(self, file_name: str, template: RequestTemplate, matching: Matching):
        self.file_name = file_name
        # Files are only compared when they make the same kind of request and match rows
        # the same way. Deleting a customer is not a duplicate of updating them.
        # Hashed, because a template can have secrets written into it.
        self.scope = hashlib.sha256(repr((template, matching)).encode("utf-8")).hexdigest()
        self._lines: dict[bytes, int] = {}

    def add(self, item: CheckedRow, done: RowOutcome) -> None:
        if item.key and may_have_worked(done):
            self._lines.setdefault(item.key, done.line)

    def find(self, key: bytes) -> str:
        line = self._lines.get(key)
        return "" if line is None else f"already sent from {self.file_name}, line {line}"


def find_sent(earlier: Iterable[SentRows], scope: str, key: bytes) -> str:
    return next((found for sent in earlier if sent.scope == scope and (found := sent.find(key))), "")


def may_have_worked(done: RowOutcome) -> bool:
    if done.outcome != "sent_failed":
        return done.outcome in ("sent_ok", "interrupted")
    return done.result.failure in (FAIL_TIMEOUT, FAIL_DROPPED, FAIL_OTHER) or done.result.status in (502, 504)


def every_request_failed(counts: Counter) -> bool:
    """A sign that something is wrong with the setup, such as a bad key, and not with the rows."""
    return counts["sent_failed"] > 0 and counts["sent_ok"] == 0


def run_rows(
    checked: list[CheckedRow],
    writer: ResultsWriter,
    settings: RunSettings,
    on_row: Callable[[RowOutcome], None],
    on_retry: OnRetry | None = None,
    on_slower: Callable[[float], None] | None = None,
    before_row: Callable[[], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    send_fn: Callable[..., SendResult] = send,
    limiter: RateLimiter | None = None,
    already_sent: Callable[[bytes], str] | None = None,
) -> RunSummary:
    """Send every ready row in order, recording each one before reporting it.

    Ctrl+C or StopRequested ends the run early, and the remaining rows are
    still written to the results file. `already_sent` is asked just before each
    row, and says why to skip it, or "".
    """
    summary = RunSummary()
    limiter = limiter or RateLimiter(settings.rate, sleep=sleep, slow_down=settings.slow_down)

    def record(index: int, outcome: str, error: str = "", result: SendResult | None = None, attempts=None) -> None:
        row = checked[index].row
        writer.write(
            row.line,
            row.values,
            outcome,
            status=result.status if result else None,
            error=error,
            response=result.response_text if result else "",
            elapsed_ms=result.elapsed_ms if result else None,
            attempts=attempts,
        )
        summary.counts[outcome] += 1

    with requests.Session() as session:
        sender = RetryingSender(
            send_fn=lambda request: send_fn(request, session, settings.timeout),
            policy=RetryPolicy(max_retries=settings.retries, max_wait=settings.max_wait),
            limiter=limiter,
            sleep=sleep,
            on_retry=on_retry,
            on_slower=on_slower,
        )
        recorded = 0  # how many rows are in the results file
        try:
            for index, item in enumerate(checked):
                sender.attempted = False
                if before_row:
                    before_row()
                reason = item.skip_reason(settings.skip_duplicates)
                if not reason and already_sent and item.key:
                    reason = already_sent(item.key)
                if reason:
                    record(index, "skipped", reason)
                    recorded += 1
                    on_row(RowOutcome(index, item.row.line, "skipped", reason))
                    continue
                result, attempts = sender.send(item.request)
                outcome = "sent_ok" if result.ok else "sent_failed"
                record(index, outcome, result.error, result, attempts)
                sender.attempted = False  # this row is settled, even if we are stopped while reporting it
                recorded += 1
                on_row(RowOutcome(index, item.row.line, outcome, result.error, result, attempts))
        except (KeyboardInterrupt, StopRequested):
            summary.interrupted = True
            in_progress = recorded if sender.attempted else None
            for index in range(recorded, len(checked)):
                item = checked[index]
                reason = item.skip_reason(settings.skip_duplicates)
                if reason:
                    outcome, error = "skipped", reason
                elif index == in_progress:
                    outcome, error = "interrupted", STOPPED_DURING
                else:
                    outcome, error = "not_sent", STOPPED_BEFORE
                record(index, outcome, error)
                on_row(RowOutcome(index, item.row.line, outcome, error))
    return summary
