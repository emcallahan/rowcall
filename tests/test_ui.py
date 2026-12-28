"""The page's server, tested over real HTTP the way the page uses it."""

import base64
import csv
import io
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest
import requests

from rowcall.cli import EXIT_USAGE, main
from rowcall.ui import _file_name, address, make_server

SECRET = "s3cret-token"


@pytest.fixture
def ui(tmp_path):
    httpd = make_server({"TOKEN": SECRET}, tmp_path)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base, key = address(httpd).split("/#")

    def call(path, body=None, **headers):
        headers = {"X-Rowcall-Key": key, **headers}
        if body is None:
            return requests.get(base + path, headers=headers, timeout=10)
        return requests.post(base + path, json=body, headers=headers, timeout=10)

    yield SimpleNamespace(call=call, base=base, app=httpd.app, folder=tmp_path)
    run = httpd.app.run
    if run:
        run.stop.set()
        run.thread.join(10)
    httpd.shutdown()
    httpd.server_close()


def inputs(server, rows, path="/items/{{id}}", token="TOKEN", method="POST", **more):
    text = "id,name\n" + "".join(f"{a},{b}\n" for a, b in rows)
    template = (
        f"method: {method}\nurl: {server.base_url}{path}\n"
        f"headers:\n  Authorization: Bearer ${{{token}}}\n"
        'body:\n  name: "{{name}}"\n'
    )
    return {"csv": base64.b64encode(text.encode()).decode(), "csv_name": "in.csv", "template": template, **more}


def wait_for(ui, done=lambda run: not run["active"]):
    for _ in range(500):
        run = ui.call("/api/run").json()["run"]
        if done(run):
            return run
        time.sleep(0.02)
    raise AssertionError("the run did not get there in time")


def saved(run):
    with open(run["path"], newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_check_sends_nothing_and_masks_secrets(ui, server):
    reply = ui.call("/api/check", inputs(server, [("1", "a"), ("", "b"), ("3", "c")]))
    found = reply.json()
    assert found["ready"] == 2
    assert found["problems"] == [{"index": 1, "error": "column 'id' is empty"}]
    assert found["lines"] == [2, 3, 4]
    assert ["Authorization", "Bearer ****"] in found["previews"][0]["headers"]
    assert SECRET not in reply.text
    assert server.received == []


def test_sends_checked_rows_and_writes_results(ui, server):
    check = ui.call("/api/check", inputs(server, [("1", "a"), ("2", "b")])).json()
    assert ui.call("/api/run", {"check_id": check["check_id"], "rate": 0}).status_code == 200
    run = wait_for(ui)
    assert [e["outcome"] for e in run["events"]] == ["sent_ok", "sent_ok"]
    assert [r["path"] for r in server.received] == ["/items/1", "/items/2"]
    assert server.received[0]["headers"]["Authorization"] == f"Bearer {SECRET}"
    assert [r["rowcall_outcome"] for r in saved(run)] == ["sent_ok", "sent_ok"]
    download = ui.call("/api/results")
    assert len(list(csv.reader(io.StringIO(download.text)))) == 3


def test_a_check_can_only_be_sent_once(ui, server):
    check = ui.call("/api/check", inputs(server, [("1", "a")])).json()
    body = {"check_id": check["check_id"], "rate": 0}
    ui.call("/api/run", body)
    wait_for(ui)
    assert ui.call("/api/run", body).status_code == 409
    assert len(server.received) == 1


def test_a_failed_new_check_cancels_the_old_one(ui, server):
    check = ui.call("/api/check", inputs(server, [("1", "a")])).json()
    assert ui.call("/api/check", {**inputs(server, [("1", "a")]), "template": "nope"}).status_code == 400
    assert ui.call("/api/run", {"check_id": check["check_id"]}).status_code == 409
    assert server.received == []


def test_problem_rows_block_sending_unless_skipped(ui, server):
    check = ui.call("/api/check", inputs(server, [("1", "a"), ("", "b")])).json()
    body = {"check_id": check["check_id"], "rate": 0}
    assert ui.call("/api/run", body).status_code == 400
    assert server.received == []
    ui.call("/api/run", {**body, "skip_invalid": True})
    run = wait_for(ui)
    assert [r["rowcall_outcome"] for r in saved(run)] == ["sent_ok", "skipped"]


def test_repeats_are_reported_and_skipped_only_if_asked(ui, server):
    for skip, sent in ((False, 3), (True, 2)):
        server.received.clear()
        check = ui.call("/api/check", inputs(server, [("1", "a"), ("2", "b"), ("1", "a")], duplicates={"skip": skip})).json()
        assert check["repeats"] == [{"index": 2, "of": 2}]
        ui.call("/api/run", {"check_id": check["check_id"], "rate": 0})
        run = wait_for(ui)
        assert len(server.received) == sent
        ui.app.run = None  # both runs can land in the same second
        os.remove(run["path"])


def test_duplicates_by_column_ignoring_case(ui, server):
    rows = [("1", "a@x.com"), ("2", "A@x.com"), ("3", "b@x.com")]
    wanted = {"skip": True, "columns": ["name"], "ignore_case": True}
    check = ui.call("/api/check", inputs(server, rows, duplicates=wanted)).json()
    assert check["repeats"] == [{"index": 1, "of": 2}]
    ui.call("/api/run", {"check_id": check["check_id"], "rate": 0})
    assert [r["rowcall_outcome"] for r in saved(wait_for(ui))] == ["sent_ok", "skipped", "sent_ok"]
    for bad in ([], ["nope"]):
        assert ui.call("/api/check", inputs(server, rows, duplicates={"skip": True, "columns": bad})).status_code == 400


def test_entered_secret_is_used_and_hidden(ui, server):
    body = inputs(server, [("1", "a")], path="/echo-auth/{{id}}", token="OTHER")
    found = ui.call("/api/check", body).json()
    assert found["secrets_missing"] == ["OTHER"] and "check_id" not in found

    found = ui.call("/api/check", {**body, "secrets": {"OTHER": " typed-in-secret\n"}}).json()
    ui.call("/api/run", {"check_id": found["check_id"], "rate": 0})
    run = wait_for(ui)
    assert server.received[0]["headers"]["Authorization"] == "Bearer typed-in-secret"
    assert "bad token" in run["events"][0]["response"]
    assert "typed-in-secret" not in str(run)
    assert "typed-in-secret" not in str(saved(run))


def test_basic_auth_key_is_asked_for_and_hidden_when_encoded(ui, server):
    body = inputs(server, [("1", "a")])
    body["template"] = f"method: POST\nurl: {server.base_url}/echo-auth\nauth:\n  basic:\n    username: ${{API_KEY}}\n"
    assert ui.call("/api/check", body).json()["secrets_missing"] == ["API_KEY"]
    found = ui.call("/api/check", {**body, "secrets": {"API_KEY": "abc"}}).json()
    assert ["Authorization", "Basic ****"] in found["previews"][0]["headers"]
    ui.call("/api/run", {"check_id": found["check_id"], "rate": 0})
    run = wait_for(ui)
    assert server.received[0]["headers"]["Authorization"] == "Basic YWJjOg=="
    assert "YWJjOg" not in str(run) + str(saved(run))


def test_stop_accounts_for_every_row(ui, server):
    check = ui.call("/api/check", inputs(server, [(str(n), "a") for n in range(5)])).json()
    ui.call("/api/run", {"check_id": check["check_id"], "rate": 0.05})  # 20 seconds between rows
    wait_for(ui, lambda run: len(run["events"]) == 1)
    ui.call("/api/stop", {})
    run = wait_for(ui)
    assert run["interrupted"]
    assert [r["rowcall_outcome"] for r in saved(run)] == ["sent_ok"] + ["not_sent"] * 4
    assert len(server.received) == 1


def test_stop_while_waiting_to_retry_marks_row_interrupted(ui, server):
    check = ui.call("/api/check", inputs(server, [("1", "a"), ("2", "b")], path="/busy/{{id}}")).json()
    ui.call("/api/run", {"check_id": check["check_id"], "rate": 0, "max_wait": 900})
    run = wait_for(ui, lambda run: run["retrying"])
    assert "HTTP 503" in run["retrying"]
    assert ui.call("/api/run", {"check_id": check["check_id"]}).status_code == 409
    ui.call("/api/stop", {})
    assert [r["rowcall_outcome"] for r in saved(wait_for(ui))] == ["interrupted", "not_sent"]


def test_no_header_and_sample(ui, server):
    content = base64.b64encode(b"1,a\n2,b\n").decode()
    found = ui.call("/api/columns", {"csv": content, "header": False}).json()
    assert found == {"columns": ["column_1", "column_2"], "rows": 2, "sample": [["1", "a"], ["2", "b"]]}
    template = f"url: {server.base_url}/{{{{column_1}}}}"
    assert ui.call("/api/check", {"csv": content, "header": False, "template": template}).json()["lines"] == [1, 2]


def test_mapped_fields_become_the_json_that_is_sent(ui, server):
    fields = [
        {"path": "person.id", "column": "id", "kind": "number"},
        {"path": "person.names[0]", "column": "name", "optional": True},
        {"path": "source", "column": None, "value": "csv"},
    ]
    reply = ui.call("/api/template", {"template": "", "method": "POST", "url": f"{server.base_url}/x", "fields": fields}).json()
    assert [f["path"] for f in ui.call("/api/fields", reply).json()["fields"]] == [f["path"] for f in fields]
    check = ui.call("/api/check", {**inputs(server, [("1", "a"), ("2", "")]), **reply}).json()
    ui.call("/api/run", {"check_id": check["check_id"], "rate": 0})
    wait_for(ui)
    assert [json.loads(r["body"]) for r in server.received] == [
        {"person": {"id": 1, "names": ["a"]}, "source": "csv"},
        {"person": {"id": 2, "names": []}, "source": "csv"},
    ]
    assert ui.call("/api/template", {"fields": "nope"}).status_code == 400


def test_slows_down_and_pace_can_be_changed_during_a_run(ui, server):
    check = ui.call("/api/check", inputs(server, [(str(n), "a") for n in range(3)], path="/flaky/{{id}}")).json()
    ui.call("/api/run", {"check_id": check["check_id"], "rate": 100})
    run = wait_for(ui, lambda run: run["slowed"])
    assert run["pace"] != run["chosen_pace"] == "100 per second"
    ui.call("/api/rate", {"rate": 50})
    assert ui.call("/api/rate", {"rate": -1}).status_code == 400
    assert wait_for(ui, lambda run: not run["active"] or run["chosen_pace"] == "50 per second")
    ui.call("/api/stop", {})


def test_missing_column_is_named(ui, server):
    found = ui.call("/api/check", inputs(server, [("1", "a")], path="/{{nope}}")).json()
    assert found["missing_columns"] == ["nope"]


def test_csv_that_is_not_utf8_says_what_to_do(ui):
    content = base64.b64encode("id,name\n1,Zoë\n".encode("cp1252")).decode()
    reply = ui.call("/api/columns", {"csv": content})
    assert reply.status_code == 400 and "CSV UTF-8" in reply.json()["error"]


@pytest.mark.parametrize("bad", [{"rate": -1}, {"timeout": 0}, {"retries": "3"}, {"rate": True}])
def test_bad_settings_are_refused(ui, server, bad):
    check = ui.call("/api/check", inputs(server, [("1", "a")])).json()
    assert ui.call("/api/run", {"check_id": check["check_id"], **bad}).status_code == 400
    assert server.received == []


def test_other_sites_and_programs_are_refused(ui):
    assert ui.call("/api/run", **{"X-Rowcall-Key": "wrong"}).status_code == 403
    assert ui.call("/api/stop", {}, **{"X-Rowcall-Key": ""}).status_code == 403
    assert ui.call("/", Host="evil.example").status_code == 403


def test_page_is_served_without_secrets(ui):
    page = requests.get(ui.base + "/", timeout=10)
    assert page.status_code == 200 and "<title>rowcall</title>" in page.text
    assert "default-src 'none'" in page.headers["Content-Security-Policy"]
    assert SECRET not in page.text


def test_file_names_cannot_leave_the_results_folder():
    assert _file_name("..\\..\\x:y.csv") == "x_y.csv"
    assert "/" not in _file_name("../../etc/passwd")


def test_results_folder_must_exist(tmp_path):
    out = io.StringIO()
    assert main(["ui", "--no-browser", "--results-dir", str(tmp_path / "nope")], env={}, out=out) == EXIT_USAGE
    assert "does not exist" in out.getvalue()
