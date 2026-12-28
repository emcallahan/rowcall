"""rowcall ui: a page in your browser, served only to this computer.

The page follows the same steps as the command line: check every row, confirm,
send, and write a results file. It listens on 127.0.0.1 only, and every request
must carry a random key that is part of the address printed at startup, so
other websites and other users of this computer cannot drive it.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import math
import secrets as random_secrets
import threading
import webbrowser
from collections import Counter
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any, Mapping, TextIO
from urllib.parse import parse_qs, urlparse

from . import curl, mapping
from .csvio import CsvData, CsvError, parse_csv
from .results import ResultsWriter
from .runner import (
    CheckedRow,
    Matching,
    RowOutcome,
    RunSettings,
    SentRows,
    StopRequested,
    check_rows,
    default_results_path,
    every_request_failed,
    find_sent,
    run_rows,
)
from .retry import RateLimiter, describe_rate
from .sender import SendResult
from .setups import SetupError, Setups, settings_folder
from .template import TemplateError, parse_template_text

MAX_UPLOAD = 200 * 1024 * 1024
MAX_PREVIEWS = 50
SAMPLE_ROWS = 3
MAX_EVENTS_PER_REPLY = 2000
RESPONSE_SHOWN = 300

PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
}


class UiError(Exception):
    """A problem to show on the page."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class Check:
    """What the last check found. Sending uses exactly this, never the page's current inputs."""

    id: str
    csv_name: str
    method: str
    hosts: list[str]
    data: CsvData
    rows: list[CheckedRow]
    secrets: list[str]
    skip_duplicates: bool
    sent: SentRows  # filled in while sending
    across_files: bool

    @property
    def problems(self) -> int:
        return sum(1 for item in self.rows if item.problem)


@dataclass
class Run:
    """One file in the queue: waiting, being sent, or finished."""

    id: str
    csv_name: str
    method: str
    hosts: list[str]
    lines: list[int]
    settings: RunSettings
    sent: SentRows  # kept while the file is on the list, for later files to compare with
    check: Check | None  # dropped when finished, along with the secrets in it
    status: str = "queued"  # then running, then done, stopped, or crashed
    path: Path | None = None
    writer: ResultsWriter | None = None
    limiter: RateLimiter | None = None
    events: list[dict] = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)
    retrying: str = ""
    pace: dict = field(default_factory=dict)  # how it stood at the end, as the limiter may be shared
    crash: str = ""
    stop: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None

    @property
    def active(self) -> bool:
        return self.status == "running"


class App:
    """Holds the last check and the queue of files. One file is sent at a time."""

    def __init__(self, env: Mapping[str, str], results_dir: Path):
        self.env = env
        self.results_dir = results_dir
        self.setups = Setups(settings_folder(env))
        self.lock = threading.Lock()
        self.checks: dict[str, Check] = {}
        self.queue: list[Run] = []
        self.run: Run | None = None  # the file started last
        self.hold = ""  # why the files still waiting are not being started

    def list_setups(self) -> dict:
        try:
            return {"setups": self.setups.all()}
        except SetupError as exc:
            raise UiError(str(exc)) from None

    def save_setup(self, body: dict) -> dict:
        try:
            return {"name": self.setups.save(body.get("name"), body.get("setup")), **self.list_setups()}
        except SetupError as exc:
            raise UiError(str(exc)) from None

    def delete_setup(self, body: dict) -> dict:
        try:
            self.setups.delete(body.get("name"))
        except SetupError as exc:
            raise UiError(str(exc)) from None
        return self.list_setups()

    def read_columns(self, body: dict) -> dict:
        data = _csv_from(body)
        sample = [[row.values[name][:200] for name in data.columns] for row in data.rows[:SAMPLE_ROWS]]
        return {"columns": data.columns, "rows": len(data.rows), "sample": sample}

    def read_example(self, body: dict) -> dict:
        """Turn a pasted curl command or JSON body into a template."""
        text = str(body.get("example") or "")
        try:
            if not curl.is_curl(text):
                try:
                    example = json.loads(text)
                except ValueError as exc:
                    raise UiError(f"This looks like JSON, but it isn't valid: {exc}") from None
                before = [str(body.get(key) or "") for key in ("before", "method", "url")]
                return {"template": mapping.with_json_body(*before, example), "todo": []}
            template, todo = curl.to_template(text)
        except TemplateError as exc:
            raise UiError(str(exc)) from None
        return {"template": template, "todo": todo}

    def read_fields(self, body: dict) -> dict:
        try:
            return mapping.describe(str(body.get("template") or ""))
        except TemplateError as exc:
            raise UiError(str(exc)) from None

    def write_fields(self, body: dict) -> dict:
        fields = body.get("fields")
        if fields is not None and not (isinstance(fields, list) and all(isinstance(f, dict) for f in fields)):
            raise UiError("Bad request.")
        text = str(body.get("template") or "")
        try:
            return {"template": mapping.rewrite(text, str(body.get("method")), str(body.get("url") or ""), fields)}
        except TemplateError as exc:
            raise UiError(str(exc)) from None

    def check_inputs(self, body: dict) -> dict:
        # Whatever was checked before no longer matches the page, unless this is
        # the next of several files being checked together.
        if body.get("keep") is not True:
            with self.lock:
                self.checks.clear()

        data = _csv_from(body)
        try:
            template = parse_template_text(_text(body, "template"))
        except TemplateError as exc:
            raise UiError(str(exc)) from None

        entered = body.get("secrets")
        entered = entered if isinstance(entered, dict) else {}
        env = {}
        for name in template.env_vars():
            value = self.env.get(name) or str(entered.get(name) or "").strip()
            if value:
                env[name] = value

        needed = sorted(name for name in template.env_vars() if not self.env.get(name))
        missing_columns = sorted(template.columns() - set(data.columns))
        reply: dict[str, Any] = {
            "secrets_needed": needed,
            "secrets_missing": [name for name in needed if name not in env],
            "missing_columns": missing_columns,
        }
        if missing_columns or reply["secrets_missing"]:
            return reply

        try:
            secrets = template.secret_values(env)
        except TemplateError as exc:
            raise UiError(str(exc)) from None
        skip, across, matching = _duplicates(body, data)
        csv_name = str(body.get("csv_name") or "data.csv")
        rows = check_rows(template, data, env, matching)
        ready = [item for item in rows if not item.problem]
        check = Check(
            id=random_secrets.token_hex(8),
            csv_name=csv_name,
            method=template.method,
            # Hosts come from the masked previews, in case a secret is part of one.
            hosts=sorted({urlparse(item.preview.url).netloc for item in ready}),
            data=data,
            rows=rows,
            secrets=secrets,
            skip_duplicates=skip,
            sent=SentRows(csv_name, template, matching),
            across_files=across,
        )
        with self.lock:
            self.checks[check.id] = check
        reply.update(
            check_id=check.id,
            method=check.method,
            hosts=check.hosts[:5],
            host_count=len(check.hosts),
            lines=[item.row.line for item in rows],
            ready=len(ready),
            problems=[{"index": i, "error": item.problem} for i, item in enumerate(rows) if item.problem],
            skip_duplicates=skip,
            across_files=across,
            repeats=[{"index": i, "of": item.duplicate_of} for i, item in enumerate(rows) if item.duplicate_of is not None],
            previews=[_preview(item) for item in ready[:MAX_PREVIEWS]],
        )
        return reply

    def start(self, body: dict) -> dict:
        """Put a checked file in the queue. It starts right away if nothing else is waiting or running."""
        settings = _settings(body)
        with self.lock:
            check = self.checks.get(str(body.get("check_id")))
            if check is None:
                raise UiError("The rows need to be checked again before sending.", 409)
            if check.problems and body.get("skip_invalid") is not True:
                raise UiError("Some rows have problems. Fix them, or choose to skip them.")
            if check.problems == len(check.rows):
                raise UiError("There are no ready rows to send.")

            # A check can be sent once. A second click or tab cannot repeat it.
            del self.checks[check.id]
            settings.skip_duplicates = check.skip_duplicates
            run = Run(
                id=random_secrets.token_hex(8),
                csv_name=check.csv_name,
                method=check.method,
                hosts=check.hosts,
                lines=[item.row.line for item in check.rows],
                settings=settings,
                sent=check.sent,
                check=check,
            )
            self.queue.append(run)
            self._start_next()
        return self.state(run.id, 0)

    def _start_next(self) -> None:
        """Start the next waiting file, if it is time to. Call with the lock held."""
        waiting = [run for run in self.queue if run.status == "queued"]
        if not waiting:
            self.hold = ""
        if not waiting or self.hold or any(run.active for run in self.queue):
            return
        run, before = waiting[0], self.run
        if before and before.limiter and _same_pace(before, run):
            run.limiter = before.limiter  # keep the pace learned from the file before
            run.limiter.slowed = False
        else:
            run.limiter = RateLimiter(
                run.settings.rate, sleep=lambda s: _sleep(run, s), slow_down=run.settings.slow_down, nap=0.25
            )
        run.limiter.sleep = lambda seconds: _sleep(run, seconds)
        run.status = "running"
        self.run = run
        run.thread = threading.Thread(target=self._work, args=(run,), name="rowcall-run")
        run.thread.start()

    def _finish(self, run: Run, status: str) -> None:
        with self.lock:
            run.pace = _pace(run)
            run.status, run.retrying, run.check = status, "", None
            if run.writer:
                run.writer.secrets = []
            if status == "crashed":
                self.hold = f"{run.csv_name} ended unexpectedly."
            elif run.stop.is_set():
                self.hold = f"You stopped {run.csv_name}."
            elif every_request_failed(run.counts):
                self.hold = f"Every request in {run.csv_name} failed, so something may be wrong with the setup."
            self._start_next()

    def _work(self, run: Run) -> None:
        def before_row() -> None:
            if run.stop.is_set():
                raise StopRequested

        def on_retry(attempt: int, most: int, result: SendResult, delay: float) -> None:
            reason = run.writer.redact(result.error)
            run.retrying = f"{reason}. Retrying in {delay:g}s (retry {attempt} of {most})"

        def on_row(done: RowOutcome) -> None:
            event: dict[str, Any] = {
                "index": done.index,
                "line": done.line,
                "outcome": done.outcome,
                "error": run.writer.redact(done.error),
            }
            if done.result:
                event["status"] = done.result.status
                event["ms"] = done.result.elapsed_ms
                event["attempts"] = done.attempts
                # Redact before cutting, so a secret is never left half-visible.
                event["response"] = run.writer.redact(" ".join(done.result.response_text.split()))[:RESPONSE_SHOWN]
            run.sent.add(run.check.rows[done.index], done)
            run.retrying = ""
            run.counts[done.outcome] += 1
            run.events.append(event)

        def already_sent(key: bytes) -> str:
            earlier = [r.sent for r in list(self.queue) if r is not run]
            return find_sent(earlier, run.sent.scope, key)

        try:
            run.path = default_results_path(_file_name(run.csv_name), self.results_dir.resolve())
            run.writer = ResultsWriter(run.path, run.check.data.columns, run.check.secrets)
            with run.writer:
                summary = run_rows(
                    run.check.rows,
                    run.writer,
                    run.settings,
                    on_row=on_row,
                    on_retry=on_retry,
                    before_row=before_row,
                    sleep=lambda seconds: _sleep(run, seconds),
                    limiter=run.limiter,
                    already_sent=already_sent if run.check.across_files else None,
                )
            status = "stopped" if summary.interrupted else "done"
        except Exception as exc:  # shown on the page, which would otherwise wait forever
            message = f"{type(exc).__name__}: {exc}"
            run.crash = run.writer.redact(message) if run.writer else message
            status = "crashed"
        self._finish(run, status)

    def state(self, run_id: str | None = None, since: int = 0) -> dict:
        with self.lock:
            queue = [
                {"id": r.id, "name": r.csv_name, "status": r.status, "total": len(r.lines), "counts": dict(r.counts)}
                for r in self.queue
            ]
            about: dict[str, Any] = {"queue": queue, "hold": self.hold, "run": None}
            run = next((r for r in self.queue if r.id == run_id), None) if run_id else self.run
        if run is None:
            return about
        # Read the status before the events, so a finished run never looks finished with events missing.
        status = run.status
        active = status == "running"
        events = run.events[since : since + MAX_EVENTS_PER_REPLY]
        reply = {
            "id": run.id,
            "status": status,
            "active": active,
            "since": since,
            "stopping": active and run.stop.is_set(),
            "retrying": run.retrying,
            "crash": run.crash,
            **(run.pace or _pace(run)),
            "interrupted": status == "stopped",
            "total": len(run.lines),
            "events": events,
            "next": since + len(events),
            "more": since + len(events) < len(run.events),
            "path": str(run.path or ""),
            "csv_name": run.csv_name,
            "method": run.method,
            "hosts": run.hosts[:5],
            "host_count": len(run.hosts),
        }
        if since == 0:
            reply["lines"] = run.lines
        return {**about, "run": reply}

    def request_stop(self) -> dict:
        """Stop the file being sent. The ones waiting stay in the queue until continue_queue."""
        with self.lock:
            if self.run and self.run.active:
                self.run.stop.set()
        return {}

    def continue_queue(self) -> dict:
        with self.lock:
            self.hold = ""
            self._start_next()
        return {}

    def remove(self, body: dict) -> dict:
        """Take a file off the list. Results files stay where they are."""
        with self.lock:
            run = next((r for r in self.queue if r.id == body.get("id")), None)
            if run and run.active:
                raise UiError("This file is being sent. Stop it first.", 409)
            if run:
                self.queue.remove(run)
                self._start_next()
        return {}

    def close(self) -> Run | None:
        """Stop for good. Returns the run that was going, if any."""
        with self.lock:
            self.hold = "rowcall is closing."
            self.queue = [r for r in self.queue if r.status != "queued"]
            if self.run and self.run.active:
                self.run.stop.set()
                return self.run
        return None

    def change_rate(self, body: dict) -> dict:
        rate = _number(body, "rate", "The pace", 0)
        if self.run and self.run.active:
            self.run.limiter.set_rate(rate)
        return {}

    def results(self, run_id: str | None = None) -> tuple[str, bytes]:
        run = next((r for r in self.queue if r.id == run_id), None) if run_id else self.run
        if run is None or run.path is None:
            raise UiError("There are no results yet.", 404)
        try:
            return run.path.name, run.path.read_bytes()
        except OSError as exc:
            raise UiError(f"Cannot read {run.path}: {exc}", 404) from None


def _text(body: dict, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise UiError(f"Add a {key} first.")
    return value


def _csv_from(body: dict) -> CsvData:
    try:
        content = base64.b64decode(body.get("csv") or "", validate=True)
    except (binascii.Error, TypeError, ValueError):
        raise UiError("The CSV did not arrive intact. Choose the file again.") from None
    try:
        data = parse_csv(content, header=body.get("header") is not False)
    except CsvError as exc:
        raise UiError(str(exc)) from None
    if not data.rows:
        raise UiError("The CSV has column names but no data rows. If its first row is data, untick the box for column names.")
    return data


def _duplicates(body: dict, data: CsvData) -> tuple[bool, bool, Matching]:
    wanted = body.get("duplicates")
    if not isinstance(wanted, dict) or wanted.get("skip") is not True:
        return False, False, Matching()
    names = wanted.get("columns")
    if names is not None:
        if not isinstance(names, list) or not names:
            raise UiError("Choose at least one column to find duplicates by, or compare the whole request.")
        if any(name not in data.columns for name in names):
            raise UiError("A column chosen for finding duplicates isn't in the CSV.")
    return True, wanted.get("across_files") is True, Matching(tuple(names or ()), wanted.get("ignore_case") is True)


def _file_name(name: str) -> str:
    """Just the file name, whatever the browser sent, with nothing a file system could object to."""
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    return "".join(c if c.isalnum() or c in " ._-" else "_" for c in name)[:100] or "data.csv"


def _pace(run: Run) -> dict:
    now = run.limiter.per_second if run.limiter else run.settings.rate
    chosen = run.limiter.chosen if run.limiter else run.settings.rate
    return {
        "pace": describe_rate(now),
        "chosen_pace": describe_rate(chosen),
        "chosen_rate": chosen,
        "slowed": bool(run.limiter and run.limiter.slowed),
    }


def _same_pace(a: Run, b: Run) -> bool:
    return (a.settings.rate, a.settings.slow_down, a.hosts) == (b.settings.rate, b.settings.slow_down, b.hosts)


def _sleep(run: Run, seconds: float) -> None:
    if run.stop.wait(seconds):
        raise StopRequested


def _number(body: dict, key: str, label: str, fallback: float) -> float:
    value = body.get(key, fallback)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise UiError(f"{label} must be a number, 0 or higher.")
    if value > 86400:
        raise UiError(f"{label} is too large.")
    return value


def _settings(body: dict) -> RunSettings:
    default = RunSettings()
    settings = RunSettings(
        rate=_number(body, "rate", "The pace", default.rate),
        retries=int(_number(body, "retries", "Retries", default.retries)),
        max_wait=_number(body, "max_wait", "Longest retry wait", default.max_wait),
        timeout=_number(body, "timeout", "Response timeout", default.timeout),
        slow_down=body.get("slow_down") is not False,
    )
    if settings.timeout == 0:
        raise UiError("Response timeout must be above 0.")
    return settings


def _preview(item: CheckedRow) -> dict:
    request = item.preview
    return {
        "line": item.row.line,
        "method": request.method,
        "url": request.url,
        "headers": list(request.headers.items()),
        "body": request.body_text(),
    }


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    app: App
    key: str


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def do_GET(self) -> None:
        self._respond(self._get)

    def do_POST(self) -> None:
        self._respond(self._post)

    def _respond(self, action) -> None:
        try:
            self._check_host()
            action()
        except UiError as exc:
            self._send_json({"error": str(exc)}, exc.status)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the tab was closed or reloaded

    def _get(self) -> None:
        url = urlparse(self.path)
        if url.path == "/":
            # The page itself holds nothing private, so it does not need the key.
            page = resources.files("rowcall").joinpath("ui.html").read_bytes()
            self._send(page, "text/html; charset=utf-8", PAGE_HEADERS)
            return
        self._check_key()
        if url.path == "/api/run":
            query = parse_qs(url.query)
            since = query.get("since", ["0"])[0]
            run_id = query.get("id", [None])[0]
            self._send_json(self.server.app.state(run_id, int(since) if since.isdecimal() else 0))
        elif url.path == "/api/setups":
            self._send_json(self.server.app.list_setups())
        elif url.path == "/api/results":
            _, content = self.server.app.results(parse_qs(url.query).get("id", [None])[0])
            self._send(content, "text/csv; charset=utf-8")
        else:
            raise UiError("Not found.", 404)

    def _post(self) -> None:
        self._check_key()
        app = self.server.app
        actions = {
            "/api/setups/save": app.save_setup,
            "/api/setups/delete": app.delete_setup,
            "/api/columns": app.read_columns,
            "/api/example": app.read_example,
            "/api/fields": app.read_fields,
            "/api/template": app.write_fields,
            "/api/check": app.check_inputs,
            "/api/run": app.start,
            "/api/rate": app.change_rate,
            "/api/continue": lambda body: app.continue_queue(),
            "/api/remove": app.remove,
            "/api/stop": lambda body: app.request_stop(),
        }
        action = actions.get(self.path)
        if action is None:
            raise UiError("Not found.", 404)
        self._send_json(action(self._read_json()))

    def _check_host(self) -> None:
        # Stops other websites from reaching this server through a name that points at 127.0.0.1.
        port = self.server.server_address[1]
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            raise UiError("Open rowcall at the address it printed.", 403)

    def _check_key(self) -> None:
        given = self.headers.get("X-Rowcall-Key") or ""
        if not hmac.compare_digest(given.encode(), self.server.key.encode()):
            raise UiError("This page is out of date. Open the address rowcall printed when it started.", 403)

    def _read_json(self) -> dict:
        length = self.headers.get("Content-Length") or "0"
        if not length.isdecimal():
            raise UiError("Bad request.")
        if int(length) > MAX_UPLOAD:
            raise UiError("That file is too large for the page. Use rowcall run instead.", 413)
        try:
            body = json.loads(self.rfile.read(int(length)) or b"{}")
        except ValueError:
            raise UiError("Bad request.") from None
        if not isinstance(body, dict):
            raise UiError("Bad request.")
        return body

    def _send_json(self, value: dict, status: int = 200) -> None:
        self._send(json.dumps(value).encode("utf-8"), "application/json", status=status)

    def _send(self, content: bytes, kind: str, headers: Mapping[str, str] = {}, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *args) -> None:
        pass  # keep the terminal quiet


def make_server(env: Mapping[str, str], results_dir: Path, port: int = 0) -> _Server:
    server = _Server(("127.0.0.1", port), _Handler)
    server.app = App(env, results_dir)
    server.key = random_secrets.token_urlsafe(24)
    return server


def address(server: _Server) -> str:
    # After the #, so the browser never sends the key in a request line.
    return f"http://127.0.0.1:{server.server_address[1]}/#{server.key}"


def serve(args, env: Mapping[str, str], out: TextIO) -> int:
    from .cli import EXIT_OK, EXIT_USAGE

    def say(line: str) -> None:
        print(line, file=out, flush=True)

    results_dir = Path(args.results_dir)
    if not results_dir.is_dir():
        say(f"Error: the results folder does not exist: {results_dir}")
        return EXIT_USAGE
    try:
        server = make_server(env, results_dir, args.port)
    except (OSError, OverflowError) as exc:
        say(f"Error: cannot use port {args.port}: {exc}")
        return EXIT_USAGE

    say(f"rowcall is open at {address(server)}")
    say(f"Results files go to {results_dir.resolve()}")
    say("Press Ctrl+C here to close it.")
    if not args.no_browser:
        webbrowser.open(address(server))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        run = server.app.close()
        if run:
            say("Stopping. Waiting for the request in progress to finish...")
            run.thread.join()
            say(f"Results: {run.path}")
        server.server_close()
    return EXIT_OK
