"""Command-line entry point.

    rowcall run data.csv --template call.yaml [--dry-run]
    rowcall ui
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path
from typing import Callable, Mapping, TextIO
from urllib.parse import urlparse

from . import __version__
from .csvio import CsvError, read_csv
from .results import ResultsWriter
from .retry import RateLimiter, describe_rate, parse_rate
from .runner import CheckedRow, Matching, RowOutcome, RunSettings, check_rows, default_results_path, run_rows
from .sender import SendResult, send
from .template import TemplateError, load_template

EXIT_OK = 0
EXIT_ROW_PROBLEMS = 1
EXIT_USAGE = 2
EXIT_CANCELLED = 3
EXIT_INTERRUPTED = 130  # the usual exit code for a program stopped with Ctrl+C

MAX_PROBLEMS_SHOWN = 10


def _rate(text: str) -> float:
    try:
        return parse_rate(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rowcall",
        description="Make one API call per row of a CSV file, safely.",
    )
    parser.add_argument("--version", action="version", version=f"rowcall {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a template against every row of a CSV")
    run.add_argument("csv", help="input CSV file (first line must be column names, unless --no-header is given)")
    run.add_argument("-t", "--template", required=True, help="request template (YAML)")
    run.add_argument(
        "--no-header",
        action="store_true",
        help="the first line is data, not column names; use {{column_1}}, {{column_2}}, ... in the template",
    )
    run.add_argument(
        "--dry-run",
        action="store_true",
        help="check every row and preview the requests without sending anything",
    )
    run.add_argument(
        "--show",
        type=int,
        default=3,
        metavar="N",
        help="number of requests to preview in a dry run (default: 3)",
    )
    run.add_argument(
        "-o",
        "--results",
        metavar="FILE",
        help="where to write the results CSV (default: results-<csv name>-<time>.csv)",
    )
    run.add_argument(
        "--skip-invalid",
        action="store_true",
        help="send the good rows even if some rows have problems (they are marked skipped)",
    )
    run.add_argument(
        "--skip-duplicates",
        action="store_true",
        help="when several rows make the same request, send only the first (the rest are marked skipped)",
    )
    run.add_argument(
        "--match-on",
        action="append",
        default=[],
        metavar="COLUMN",
        help="with --skip-duplicates, compare this column instead of the whole request (repeat for more columns)",
    )
    run.add_argument(
        "--ignore-case",
        action="store_true",
        help="with --skip-duplicates, treat upper and lower case as the same",
    )
    run.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation before sending")
    run.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        metavar="SECONDS",
        help="how long to wait for each response (default: 30)",
    )
    run.add_argument(
        "--rate",
        type=_rate,
        default=5.0,
        metavar="RATE",
        help="fastest pace, retries included: a number per second, or like 100/min or 1000/hour "
        "(default: 5, 0 = no limit)",
    )
    run.add_argument(
        "--fixed-rate",
        action="store_true",
        help="keep to --rate even when the server answers that there are too many requests",
    )
    run.add_argument(
        "--retries",
        type=int,
        default=3,
        metavar="N",
        help="retries per row when it is safe to retry (default: 3, 0 = never retry)",
    )
    run.add_argument(
        "--max-wait",
        type=float,
        default=60.0,
        metavar="SECONDS",
        help="longest wait before one retry; give up if the server asks for longer (default: 60)",
    )

    ui = sub.add_parser("ui", help="open rowcall as a page in your browser (runs only on this computer)")
    ui.add_argument("--port", type=int, default=0, metavar="N", help="port to use (default: any free port)")
    ui.add_argument(
        "--results-dir", default=".", metavar="FOLDER", help="where to write results files (default: this folder)"
    )
    ui.add_argument("--no-browser", action="store_true", help="print the address instead of opening it")
    return parser


def main(
    argv: list[str] | None = None,
    env: Mapping[str, str] | None = None,
    out: TextIO | None = None,
    ask: Callable[[str], str] | None = None,
    interactive: bool | None = None,
    sleep: Callable[[float], None] = time.sleep,
    send_fn: Callable[..., SendResult] = send,
) -> int:
    out = out or sys.stdout
    env = os.environ if env is None else env
    ask = ask or input
    if interactive is None:
        interactive = sys.stdin.isatty()
    args = build_parser().parse_args(argv)

    if args.command == "run":
        return run_command(args, env, out, ask, interactive, sleep, send_fn)
    if args.command == "ui":
        from .ui import serve

        return serve(args, env, out)
    return EXIT_USAGE


def run_command(
    args: argparse.Namespace,
    env: Mapping[str, str],
    out: TextIO,
    ask: Callable[[str], str],
    interactive: bool,
    sleep: Callable[[float], None],
    send_fn: Callable[..., SendResult],
) -> int:
    def say(line: str = "") -> None:
        print(line, file=out, flush=True)

    if args.retries < 0 or args.rate < 0 or args.max_wait < 0 or args.timeout <= 0:
        say("Error: --retries, --rate and --max-wait cannot be negative, and --timeout must be above 0.")
        return EXIT_USAGE

    if (args.match_on or args.ignore_case) and not args.skip_duplicates:
        say("Error: --match-on and --ignore-case only work together with --skip-duplicates.")
        return EXIT_USAGE

    try:
        template = load_template(args.template)
        data = read_csv(args.csv, header=not args.no_header)
    except (TemplateError, CsvError) as exc:
        say(f"Error: {exc}")
        return EXIT_USAGE

    say(f"Template: {template.method} {template.url}")
    say(f"CSV:      {len(data.rows)} rows, columns: {', '.join(data.columns)}")

    missing_columns = sorted(template.columns() - set(data.columns))
    if missing_columns:
        say(f"Error: the template uses column(s) not in the CSV: {', '.join(missing_columns)}")
        return EXIT_USAGE

    unknown = [name for name in args.match_on if name not in data.columns]
    if unknown:
        say(f"Error: --match-on names column(s) not in the CSV: {', '.join(unknown)}")
        return EXIT_USAGE

    missing_env = sorted(name for name in template.env_vars() if not env.get(name))
    if missing_env:
        say(f"Error: set these environment variable(s) first: {', '.join(missing_env)}")
        return EXIT_USAGE

    if not data.rows:
        say("Nothing to do: the CSV has no data rows.")
        return EXIT_OK

    checked = check_rows(template, data, env, Matching(tuple(args.match_on), args.ignore_case))
    problems = [c for c in checked if c.problem]
    repeats = [c for c in checked if c.duplicate_of is not None]
    ready = [c for c in checked if not c.skip_reason(args.skip_duplicates)]

    if args.dry_run:
        show_previews(say, ready[: max(args.show, 0)])

    say()
    say(f"Checked {len(checked)} rows: {len(ready)} ready, {len(problems)} with problems.")
    show_problems(say, problems)
    if repeats and args.skip_duplicates:
        say(f"{len(repeats)} row(s) are duplicates of an earlier row and will be skipped.")
    elif repeats:
        say(f"{len(repeats)} row(s) make the same request as an earlier row. Add --skip-duplicates to send each once.")

    if args.dry_run:
        say()
        say("Dry run only. No requests were sent.")
        return EXIT_ROW_PROBLEMS if problems else EXIT_OK

    if problems and not args.skip_invalid:
        say()
        say("Nothing was sent. Fix the rows above, or rerun with --skip-invalid to send only the ready rows.")
        return EXIT_ROW_PROBLEMS

    if not ready:
        say("Nothing to send.")
        return EXIT_ROW_PROBLEMS

    hosts = sorted({urlparse(c.request.url).netloc for c in ready})
    target = hosts[0] if len(hosts) == 1 else f"{len(hosts)} different hosts"
    say()
    say(f"About to send {len(ready)} {template.method} request(s) to {target}.")
    if problems:
        say(f"{len(problems)} row(s) with problems will be skipped.")
    if args.rate > 0:
        minutes = len(ready) / args.rate / 60
        if minutes >= 90:
            estimate = f"about {minutes / 60:.1f} hours"
        else:
            estimate = f"about {minutes:.0f} minute(s)" if minutes >= 1 else "under a minute"
        say(f"Pace: up to {describe_rate(args.rate)}, {estimate} without retries.")

    if not args.yes:
        if not interactive:
            say("Not running in an interactive terminal. Rerun with --yes to confirm sending.")
            return EXIT_USAGE
        if ask("Type yes to continue: ").strip().lower() != "yes":
            say("Cancelled. Nothing was sent.")
            return EXIT_CANCELLED

    results_path = Path(args.results) if args.results else default_results_path(args.csv)
    secrets = template.secret_values(env)
    try:
        writer = ResultsWriter(results_path, data.columns, secrets)
    except FileExistsError:
        say(f"Error: {results_path} already exists. Choose another name with --results.")
        return EXIT_USAGE
    except OSError as exc:
        say(f"Error: cannot create {results_path}: {exc}")
        return EXIT_USAGE

    total = len(ready)
    number = 0

    def on_retry(attempt: int, most: int, result: SendResult, delay: float) -> None:
        reason = writer.redact(result.error)
        say(f"      {reason}, retrying in {delay:g}s (retry {attempt} of {most})")

    def on_slower(per_second: float) -> None:
        say(f"      Going too fast for this server. Slowing down to {describe_rate(per_second)}.")

    def on_row(done: RowOutcome) -> None:
        nonlocal number
        if done.result is None:
            return  # skipped or never sent: counted in the summary below
        number += 1
        result = done.result
        tries = f", {done.attempts} attempts" if done.attempts > 1 else ""
        if result.ok:
            say(f"  [{number}/{total}] line {done.line}: {result.status} ({result.elapsed_ms} ms{tries})")
        else:
            say(f"  [{number}/{total}] line {done.line}: FAILED {writer.redact(result.error)}{tries}")

    limiter = RateLimiter(args.rate, sleep=sleep, slow_down=not args.fixed_rate)
    say()
    with writer:
        finished = run_rows(
            checked,
            writer,
            RunSettings(
                rate=args.rate,
                retries=args.retries,
                max_wait=args.max_wait,
                timeout=args.timeout,
                skip_duplicates=args.skip_duplicates,
            ),
            on_row=on_row,
            on_retry=on_retry,
            on_slower=on_slower,
            limiter=limiter,
            sleep=sleep,
            send_fn=send_fn,
        )
    counts, interrupted = finished.counts, finished.interrupted

    say()
    if interrupted:
        say("Stopped by Ctrl+C. Every row is in the results file, including the ones not sent.")
    summary = f"{counts['sent_ok']} succeeded, {counts['sent_failed']} failed, {counts['skipped']} skipped"
    if interrupted:
        summary += f", {counts['interrupted']} interrupted, {counts['not_sent']} not sent"
    say(f"Done: {summary}.")
    if limiter.slowed:
        say(f"Pace at the end: {describe_rate(limiter.per_second)}. Use a lower --rate next time to avoid the slowdown.")
    say(f"Results: {results_path}")
    if interrupted:
        return EXIT_INTERRUPTED
    return EXIT_OK if counts["sent_failed"] == 0 and not problems else EXIT_ROW_PROBLEMS


def show_previews(say: Callable[[str], None], items: list[CheckedRow]) -> None:
    if not items:
        return
    say()
    say(f"Preview of the first {len(items)} request(s):")
    for item in items:
        request = item.preview
        say()
        say(f"  [line {item.row.line}] {request.method} {request.url}")
        for name, value in request.headers.items():
            say(f"    {name}: {value}")
        body = request.body_text()
        if body is not None:
            for body_line in body.splitlines():
                say(f"    {body_line}")


def show_problems(say: Callable[[str], None], problems: list[CheckedRow]) -> None:
    for item in problems[:MAX_PROBLEMS_SHOWN]:
        say(f"  line {item.row.line}: {item.problem}")
    if len(problems) > MAX_PROBLEMS_SHOWN:
        say(f"  ...and {len(problems) - MAX_PROBLEMS_SHOWN} more")


if __name__ == "__main__":
    sys.exit(main())
