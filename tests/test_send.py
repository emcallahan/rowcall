import csv
import io
import json

import pytest

from rowcall.cli import EXIT_CANCELLED, EXIT_INTERRUPTED, EXIT_OK, EXIT_ROW_PROBLEMS, EXIT_USAGE, main
from rowcall.runner import RowOutcome, may_have_worked
from rowcall.sender import SendResult, send


def setup(tmp_path, server, rows, path="/items/{{id}}", method="POST"):
    csv_path = tmp_path / "in.csv"
    csv_path.write_text("id,name\n" + "".join(f"{a},{b}\n" for a, b in rows), encoding="utf-8")
    template = tmp_path / "t.yaml"
    template.write_text(
        f"method: {method}\n"
        f"url: {server.base_url}{path}\n"
        "headers:\n"
        "  Authorization: Bearer ${TOKEN}\n"
        "body:\n"
        '  name: "{{name}}"\n',
        encoding="utf-8",
    )
    return csv_path, template, tmp_path / "results.csv"


def run(args, env=None, answer=None, interactive=False, sleeps=None, send_fn=None):
    out = io.StringIO()
    asked = []

    def ask(prompt):
        asked.append(prompt)
        return answer

    # Record waits instead of really sleeping, so tests stay fast.
    sleeps = [] if sleeps is None else sleeps
    extra = {"send_fn": send_fn} if send_fn else {}
    code = main(
        args,
        env=env or {"TOKEN": "s3cret-token"},
        out=out,
        ask=ask,
        interactive=interactive,
        sleep=sleeps.append,
        **extra,
    )
    return code, out.getvalue(), asked


def read_results(path):
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_sends_every_row_and_writes_results(tmp_path, server):
    csv_path, template, results = setup(tmp_path, server, [("1", "a"), ("2", "b")])
    code, out, _ = run(["run", str(csv_path), "-t", str(template), "-o", str(results), "--yes"])

    assert code == EXIT_OK
    assert "Done: 2 succeeded, 0 failed, 0 skipped." in out
    assert [r["path"] for r in server.received] == ["/items/1", "/items/2"]
    first = server.received[0]
    assert first["method"] == "POST"
    assert first["headers"]["Authorization"] == "Bearer s3cret-token"
    assert json.loads(first["body"]) == {"name": "a"}

    rows = read_results(results)
    assert [r["rowcall_outcome"] for r in rows] == ["sent_ok", "sent_ok"]
    assert rows[0]["id"] == "1" and rows[0]["rowcall_status"] == "201" and rows[0]["rowcall_line"] == "2"


def test_failures_are_recorded_and_run_continues(tmp_path, server):
    csv_path, template, results = setup(tmp_path, server, [("1", "a"), ("2", "b")], path="/fail/{{id}}")
    code, out, _ = run(["run", str(csv_path), "-t", str(template), "-o", str(results), "--yes"])

    assert code == EXIT_ROW_PROBLEMS
    assert len(server.received) == 2
    assert "Done: 0 succeeded, 2 failed, 0 skipped." in out
    rows = read_results(results)
    assert rows[0]["rowcall_outcome"] == "sent_failed"
    assert rows[0]["rowcall_status"] == "500"
    assert "something broke" in rows[0]["rowcall_response"]


def test_secrets_echoed_back_are_redacted_in_results(tmp_path, server):
    csv_path, template, results = setup(tmp_path, server, [("1", "a")], path="/echo-auth/{{id}}")
    run(["run", str(csv_path), "-t", str(template), "-o", str(results), "--yes"])

    text = results.read_text(encoding="utf-8")
    assert "s3cret-token" not in text
    assert "Bearer ****" in text


def test_problem_rows_block_sending_by_default(tmp_path, server):
    csv_path, template, results = setup(tmp_path, server, [("1", "a"), ("", "b")])
    code, out, _ = run(["run", str(csv_path), "-t", str(template), "-o", str(results), "--yes"])

    assert code == EXIT_ROW_PROBLEMS
    assert server.received == []
    assert not results.exists()
    assert "--skip-invalid" in out


def test_skip_invalid_sends_good_rows_and_marks_skipped(tmp_path, server):
    csv_path, template, results = setup(tmp_path, server, [("1", "a"), ("", "b")])
    code, out, _ = run(
        ["run", str(csv_path), "-t", str(template), "-o", str(results), "--yes", "--skip-invalid"]
    )

    assert code == EXIT_ROW_PROBLEMS
    assert [r["path"] for r in server.received] == ["/items/1"]
    rows = read_results(results)
    assert [r["rowcall_outcome"] for r in rows] == ["sent_ok", "skipped"]
    assert rows[1]["rowcall_error"] == "column 'id' is empty"


def test_asks_before_sending_and_respects_no(tmp_path, server):
    csv_path, template, results = setup(tmp_path, server, [("1", "a")], method="DELETE")
    code, out, asked = run(
        ["run", str(csv_path), "-t", str(template), "-o", str(results)], answer="no", interactive=True
    )

    assert code == EXIT_CANCELLED
    assert "About to send 1 DELETE request(s) to 127.0.0.1:" in out
    assert asked == ["Type yes to continue: "]
    assert server.received == []
    assert not results.exists()


def test_asks_before_sending_and_proceeds_on_yes(tmp_path, server):
    csv_path, template, results = setup(tmp_path, server, [("1", "a")])
    code, _, _ = run(
        ["run", str(csv_path), "-t", str(template), "-o", str(results)], answer="yes", interactive=True
    )
    assert code == EXIT_OK
    assert len(server.received) == 1


def test_will_not_overwrite_existing_results(tmp_path, server):
    csv_path, template, results = setup(tmp_path, server, [("1", "a")])
    results.write_text("keep me", encoding="utf-8")
    code, out, _ = run(["run", str(csv_path), "-t", str(template), "-o", str(results), "--yes"])

    assert code == EXIT_USAGE
    assert "already exists" in out
    assert results.read_text(encoding="utf-8") == "keep me"
    assert server.received == []


def test_connection_error_is_recorded(tmp_path):
    csv_path = tmp_path / "in.csv"
    csv_path.write_text("id\n1\n", encoding="utf-8")
    template = tmp_path / "t.yaml"
    # Port 9 on localhost has nothing listening.
    template.write_text("url: http://127.0.0.1:9/x/{{id}}\n", encoding="utf-8")
    results = tmp_path / "results.csv"
    code, out, _ = run(["run", str(csv_path), "-t", str(template), "-o", str(results), "--yes", "--timeout", "2", "--retries", "0"])

    assert code == EXIT_ROW_PROBLEMS
    rows = read_results(results)
    assert rows[0]["rowcall_outcome"] == "sent_failed"
    assert rows[0]["rowcall_status"] == ""
    assert rows[0]["rowcall_error"].startswith("could not connect")


def test_retries_after_429_and_honors_retry_after(tmp_path, server):
    csv_path, template, results = setup(tmp_path, server, [("1", "a")], path="/flaky/{{id}}")
    sleeps = []
    code, out, _ = run(
        ["run", str(csv_path), "-t", str(template), "-o", str(results), "--yes", "--rate", "0"], sleeps=sleeps
    )

    assert code == EXIT_OK
    assert len(server.received) == 2
    assert sleeps[0] == 2.0  # the server's Retry-After
    assert "retrying in 2s (retry 1 of 8)" in out
    assert read_results(results)[0]["rowcall_attempts"] == "2"


def test_post_is_not_retried_after_bad_gateway(tmp_path, server):
    # A 502 means the server may have created the record; retrying a POST could duplicate it.
    csv_path, template, results = setup(tmp_path, server, [("1", "a")], path="/gateway/{{id}}")
    code, _, _ = run(["run", str(csv_path), "-t", str(template), "-o", str(results), "--yes"])
    assert code == EXIT_ROW_PROBLEMS
    assert len(server.received) == 1


def test_delete_is_retried_after_bad_gateway(tmp_path, server):
    csv_path, template, results = setup(
        tmp_path, server, [("1", "a")], path="/gateway/{{id}}", method="DELETE"
    )
    sleeps = []
    run(["run", str(csv_path), "-t", str(template), "-o", str(results), "--yes", "--rate", "0"], sleeps=sleeps)
    assert len(server.received) == 4  # first try plus 3 retries
    assert sleeps == [1, 2, 4]


def test_gives_up_when_server_wants_too_long_a_wait(tmp_path, server):
    csv_path, template, results = setup(tmp_path, server, [("1", "a")], path="/busy/{{id}}")
    code, _, _ = run(["run", str(csv_path), "-t", str(template), "-o", str(results), "--yes"])
    assert code == EXIT_ROW_PROBLEMS
    assert len(server.received) == 1
    assert "longer than --max-wait" in read_results(results)[0]["rowcall_error"]


def test_rate_limit_spaces_out_requests(tmp_path, server):
    csv_path, template, results = setup(tmp_path, server, [("1", "a"), ("2", "b"), ("3", "c")])
    sleeps = []
    code, out, _ = run(
        ["run", str(csv_path), "-t", str(template), "-o", str(results), "--yes", "--rate", "2"], sleeps=sleeps
    )
    assert code == EXIT_OK
    # Starts are scheduled at 0s, 0.5s and 1.0s. Sleeps are faked here, so the real clock
    # does not move and the second wait covers the time until the 1.0s slot.
    assert len(sleeps) == 2
    assert 0 < sleeps[0] <= 0.5 and 0.5 < sleeps[1] <= 1.0
    assert "up to 2 per second" in out


def test_ctrl_c_marks_every_row_and_stops(tmp_path, server):
    csv_path, template, results = setup(tmp_path, server, [("1", "a"), ("2", "b"), ("3", "c"), ("4", "d")])
    calls = []

    def send_fn(request, session, timeout):
        calls.append(request.url)
        if len(calls) == 2:
            raise KeyboardInterrupt  # as if Ctrl+C was pressed while row 2 was in flight
        return send(request, session, timeout)

    code, out, _ = run(
        ["run", str(csv_path), "-t", str(template), "-o", str(results), "--yes"], send_fn=send_fn
    )

    assert code == EXIT_INTERRUPTED
    assert len(server.received) == 1
    rows = read_results(results)
    assert [r["rowcall_outcome"] for r in rows] == ["sent_ok", "interrupted", "not_sent", "not_sent"]
    assert "Stopped by Ctrl+C" in out
    assert "1 succeeded, 0 failed, 0 skipped, 1 interrupted, 2 not sent" in out


def test_bad_numbers_are_rejected(tmp_path, server):
    csv_path, template, results = setup(tmp_path, server, [("1", "a")])
    code, out, _ = run(["run", str(csv_path), "-t", str(template), "--yes", "--retries", "-1"])
    assert code == EXIT_USAGE
    assert server.received == []


def test_repeated_requests_are_sent_unless_skipping_duplicates(tmp_path, server):
    rows = [("1", "a"), ("1 ", "a"), ("1", "b")]  # the first two make the same request
    csv_path, template, results = setup(tmp_path, server, rows)
    args = ["run", str(csv_path), "-t", str(template), "-o", str(results), "--yes"]

    code, out, _ = run([*args, "--dry-run"])
    assert code == EXIT_OK and "1 row(s) make the same request" in out and "--skip-duplicates" in out

    code, out, _ = run([*args, "--skip-duplicates"])
    assert code == EXIT_OK
    assert "About to send 2 POST" in out and "Done: 2 succeeded, 0 failed, 1 skipped." in out
    assert [json.loads(r["body"])["name"] for r in server.received] == ["a", "b"]
    saved = read_results(results)
    assert [r["rowcall_outcome"] for r in saved] == ["sent_ok", "skipped", "sent_ok"]
    assert saved[1]["rowcall_error"] == "duplicate of line 2"

    results.unlink()
    server.received.clear()
    run(args)
    assert len(server.received) == 3


def test_no_header_sends_the_first_line_too(tmp_path, server):
    csv_path, template, results = setup(tmp_path, server, [])
    csv_path.write_text("1,a\n2,b\n", encoding="utf-8")
    text = template.read_text(encoding="utf-8").replace("{{id}}", "{{column_1}}").replace("{{name}}", "{{column_2}}")
    template.write_text(text, encoding="utf-8")
    code, _, _ = run(["run", str(csv_path), "-t", str(template), "-o", str(results), "--yes", "--no-header"])
    assert code == EXIT_OK
    assert [r["path"] for r in server.received] == ["/items/1", "/items/2"]
    assert [r["rowcall_line"] for r in read_results(results)] == ["1", "2"]


@pytest.mark.parametrize(
    "options, sent",
    [
        ([], ["a@x.com", "A@X.com", "a@x.com", "b@x.com"]),
        (["--ignore-case"], ["a@x.com", "a@x.com", "b@x.com"]),
        (["--match-on", "name"], ["a@x.com", "A@X.com", "b@x.com"]),
        (["--match-on", "name", "--ignore-case"], ["a@x.com", "b@x.com"]),
        (["--match-on", "id", "--match-on", "name", "--ignore-case"], ["a@x.com", "a@x.com", "b@x.com"]),
    ],
)
def test_choosing_what_counts_as_a_duplicate(tmp_path, server, options, sent):
    rows = [("1", "a@x.com"), ("1", "A@X.com"), ("2", "a@x.com"), ("3", "b@x.com")]
    csv_path, template, results = setup(tmp_path, server, rows)
    args = ["run", str(csv_path), "-t", str(template), "-o", str(results), "--yes", "--skip-duplicates", "--rate", "0"]
    code, _, _ = run([*args, *options])
    assert code == EXIT_OK
    assert [json.loads(r["body"])["name"] for r in server.received] == sent


def test_rows_blank_in_the_matched_column_are_all_sent(tmp_path, server):
    csv_path, template, results = setup(tmp_path, server, [("", "a"), ("", "b")], path="/items")
    run(["run", str(csv_path), "-t", str(template), "-o", str(results), "--yes", "--skip-duplicates", "--match-on", "id"])
    assert len(server.received) == 2


def test_duplicate_options_are_checked(tmp_path, server):
    csv_path, template, _ = setup(tmp_path, server, [("1", "a")])
    args = ["run", str(csv_path), "-t", str(template), "--dry-run"]
    code, out, _ = run([*args, "--ignore-case"])
    assert code == EXIT_USAGE and "--skip-duplicates" in out
    code, out, _ = run([*args, "--skip-duplicates", "--match-on", "nope"])
    assert code == EXIT_USAGE and "nope" in out


def several(tmp_path, server, monkeypatch, *files, path="/items/{{id}}"):
    _, template, _ = setup(tmp_path, server, [], path=path)
    monkeypatch.chdir(tmp_path)
    for name, ids in files:
        (tmp_path / name).write_text("id,name\n" + "".join(f"{i},n\n" for i in ids), encoding="utf-8")
    return ["run", *(name for name, _ in files), "-t", str(template), "--yes", "--rate", "0"]


def test_several_files_are_sent_in_order(tmp_path, server, monkeypatch):
    args = several(tmp_path, server, monkeypatch, ("a.csv", "12"), ("b.csv", "3"))
    code, out, _ = run(args)
    assert code == EXIT_OK
    assert "About to send 3 POST request(s) from 2 files, one after another, to 127.0.0.1" in out
    assert "File 2 of 2: b.csv" in out
    assert [r["path"] for r in server.received] == ["/items/1", "/items/2", "/items/3"]
    assert sorted(len(read_results(p)) for p in tmp_path.glob("results-*.csv")) == [1, 2]


def test_nothing_is_sent_if_any_file_has_a_problem(tmp_path, server, monkeypatch):
    args = several(tmp_path, server, monkeypatch, ("a.csv", "1"), ("b.csv", ["", "2"]))
    assert run(args)[0] == EXIT_ROW_PROBLEMS
    assert run([*args, "-o", "x.csv"])[0] == EXIT_USAGE
    assert run(["run", "a.csv", "missing.csv", *args[3:]])[0] == EXIT_USAGE
    assert server.received == []


def test_queue_stops_when_every_request_in_a_file_failed(tmp_path, server, monkeypatch):
    code, out, _ = run(several(tmp_path, server, monkeypatch, ("a.csv", "1"), ("b.csv", "2"), path="/fail/{{id}}"))
    assert code == EXIT_ROW_PROBLEMS
    assert "Not started: b.csv" in out and len(server.received) == 1


def test_duplicates_across_files(tmp_path, server, monkeypatch):
    args = several(tmp_path, server, monkeypatch, ("a.csv", "12"), ("b.csv", "2334"))
    assert run([*args, "--across-files"])[0] == EXIT_USAGE  # needs --skip-duplicates
    assert run([*args, "--skip-duplicates", "--across-files"])[0] == EXIT_OK
    assert [r["path"] for r in server.received] == ["/items/1", "/items/2", "/items/3", "/items/4"]
    second = next(rows for rows in map(read_results, tmp_path.glob("results-b-*.csv")))
    assert [r["rowcall_error"] for r in second] == ["already sent from a.csv, line 3", "", "duplicate of line 3", ""]

    server.received.clear()
    run([*args, "--skip-duplicates"])
    assert len(server.received) == 5  # without the option, each file is on its own


@pytest.mark.parametrize(
    "outcome, status, failure, expected",
    [
        ("sent_ok", 200, "", True),
        ("interrupted", None, "", True),
        ("sent_failed", 502, "http", True),
        ("sent_failed", None, "timeout", True),
        ("sent_failed", 401, "http", False),
        ("sent_failed", None, "connect", False),
        ("not_sent", None, "", False),
        ("skipped", None, "", False),
    ],
)
def test_what_counts_as_already_sent(outcome, status, failure, expected):
    result = SendResult(status, False, "", "", 1, failure) if outcome.startswith("sent") else None
    assert may_have_worked(RowOutcome(0, 2, outcome, "", result, 1)) is expected
