import base64
import csv
import io

import pytest

from rowcall.cli import EXIT_OK, EXIT_ROW_PROBLEMS, EXIT_USAGE, main
from rowcall.template import TemplateError, parse_template, render

KEY = "user-api-key-123"
ENCODED = base64.b64encode(f"{KEY}:".encode()).decode()
URL = "https://api.example.com/x"


def template(**basic):
    return parse_template({"url": URL, "auth": {"basic": basic}})


def test_key_as_username_with_empty_password():
    # Same header as the usual base64("api_key:"), with the trailing colon.
    for made in (template(username="${KEY}"), template(username="${KEY}", password=""), template(username="${KEY}", password=None)):
        assert render(made, {}, {"KEY": KEY}).headers["Authorization"] == f"Basic {ENCODED}"


def test_username_and_password():
    made = template(username="${USER}", password="${PASS}")
    assert made.env_vars() == {"USER", "PASS"}
    header = render(made, {}, {"USER": "me", "PASS": "a:b"}).headers["Authorization"]
    assert base64.b64decode(header.split()[1]) == b"me:a:b"


def test_preview_hides_the_encoded_key():
    header = render(template(username="${KEY}"), {}, {"KEY": KEY}, mask_secrets=True).headers["Authorization"]
    assert header == "Basic ****"


@pytest.mark.parametrize(
    "auth, says",
    [
        (None, "must contain 'basic'"),
        ({"bearer": "x"}, "must contain 'basic'"),
        ({"basic": {"password": "x"}}, "needs a username"),
        ({"basic": {"username": "x", "pass": "y"}}, "unknown basic auth key"),
        ({"basic": {"username": "{{key}}"}}, "cannot use CSV columns"),
        ({"basic": {"username": ["x"]}}, "must be text"),
    ],
)
def test_mistakes_are_explained(auth, says):
    with pytest.raises(TemplateError, match=says):
        parse_template({"url": URL, "auth": auth})


def test_auth_and_authorization_header_conflict():
    with pytest.raises(TemplateError, match="not both"):
        parse_template({"url": URL, "headers": {"authorization": "x"}, "auth": {"basic": {"username": "x"}}})


def run(tmp_path, url, env, *extra):
    (tmp_path / "in.csv").write_text("email\na@example.com\n", encoding="utf-8")
    (tmp_path / "t.yaml").write_text(
        f'method: POST\nurl: {url}\nauth:\n  basic:\n    username: ${{KEY}}\nbody:\n  email: "{{{{email}}}}"\n',
        encoding="utf-8",
    )
    out = io.StringIO()
    args = ["run", str(tmp_path / "in.csv"), "-t", str(tmp_path / "t.yaml"), "-o", str(tmp_path / "out.csv"), *extra]
    return main(args, env=env, out=out), out.getvalue()


def test_sent_header(tmp_path, server):
    code, _ = run(tmp_path, f"{server.base_url}/items", {"KEY": KEY}, "--yes")
    assert code == EXIT_OK
    assert server.received[0]["headers"]["Authorization"] == f"Basic {ENCODED}"


def test_encoded_key_echoed_by_the_api_is_hidden(tmp_path, server):
    code, out = run(tmp_path, f"{server.base_url}/echo-auth", {"KEY": KEY}, "--yes")
    assert code == EXIT_ROW_PROBLEMS
    with (tmp_path / "out.csv").open(newline="", encoding="utf-8") as f:
        response = next(csv.DictReader(f))["rowcall_response"]
    assert "Basic ****" in response
    assert ENCODED not in response + out


def test_missing_key_is_named(tmp_path):
    code, out = run(tmp_path, URL, {}, "--dry-run")
    assert code == EXIT_USAGE and "KEY" in out
