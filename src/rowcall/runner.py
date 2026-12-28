"""Check rows and send them. Shared by the command line and the local web page."""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Mapping

import requests

from .csvio import CsvData, Row
from .results import ResultsWriter
from .retry import RateLimiter, RetryingSender, RetryPolicy
from .sender import SendResult, send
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


@dataclass
class RunSettings:
    rate: float = 5.0
    retries: int = 3
    max_wait: float = 60.0
    timeout: float = 30.0


def check_rows(template: RequestTemplate, data: CsvData, env: Mapping[str, str]) -> list[CheckedRow]:
    checked: list[CheckedRow] = []
    for row in data.rows:
        try:
            preview = render(template, row.values, env, mask_secrets=True)
            request = render(template, row.values, env)
        except TemplateError as exc:
            checked.append(CheckedRow(row, None, None, str(exc)))
            continue
        checked.append(CheckedRow(row, request, preview))
    return checked


def default_results_path(csv_path: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Path(f"results-{Path(csv_path).stem}-{stamp}.csv")


def run_rows(
    checked: list[CheckedRow],
    writer: ResultsWriter,
    settings: RunSettings,
    on_row: Callable[[RowOutcome], None],
    on_retry: Callable[[int, SendResult, float], None] | None = None,
    before_row: Callable[[], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    send_fn: Callable[..., SendResult] = send,
) -> RunSummary:
    """Send every ready row in order, recording each one before reporting it.

    Ctrl+C or StopRequested ends the run early, and the remaining rows are
    still written to the results file.
    """
    summary = RunSummary()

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
            limiter=RateLimiter(settings.rate, sleep=sleep),
            sleep=sleep,
            on_retry=on_retry,
        )
        recorded = 0  # how many rows are in the results file
        try:
            for index, item in enumerate(checked):
                sender.attempted = False
                if before_row:
                    before_row()
                if item.problem:
                    record(index, "skipped", item.problem)
                    recorded += 1
                    on_row(RowOutcome(index, item.row.line, "skipped", item.problem))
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
                if item.problem:
                    outcome, error = "skipped", item.problem
                elif index == in_progress:
                    outcome, error = "interrupted", STOPPED_DURING
                else:
                    outcome, error = "not_sent", STOPPED_BEFORE
                record(index, outcome, error)
                on_row(RowOutcome(index, item.row.line, outcome, error))
    return summary
