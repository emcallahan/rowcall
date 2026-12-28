import base64

import pytest
import yaml

from rowcall.curl import is_curl, to_template
from rowcall.template import TemplateError, parse_template_text

FROM_DOCS = """curl --request PUT \\
     --url https://api.example.com/v1/lists/add_user/list_id \\
     --header 'accept: application/json' \\
     --header 'content-type: application/json' \\
     --data '
{
  "identifier_key": "email"
}
'
"""


def convert(text):
    template, todo = to_template(text)
    parse_template_text(template)  # must be usable
    return yaml.safe_load(template), todo


def test_example_from_docs():
    assert is_curl(FROM_DOCS)
    template, todo = convert(FROM_DOCS)
    assert template == {
        "method": "PUT",
        "url": "https://api.example.com/v1/lists/add_user/list_id",
        "headers": {"accept": "application/json"},
        "body": {"identifier_key": "email"},
    }
    assert todo == [
        "Put the real value for list_id in the URL.",
        "The example has no API key. If the API needs one, add it.",
    ]


@pytest.mark.parametrize("end", ["\\", "^", "`"])
def test_line_continuations_on_each_system(end):
    template, _ = convert(f'curl -X DELETE {end}\r\n  "https://x.example/1" {end}\r\n  -H "X-Team: a"')
    assert template == {"method": "DELETE", "url": "https://x.example/1", "headers": {"X-Team": "a"}}


ENCODED = base64.b64encode(b"real-key:").decode()


@pytest.mark.parametrize(
    "option, auth, headers",
    [
        ("-u real-key:", {"username": "${API_KEY}", "password": ""}, None),
        ("--user me:real-key", {"username": "${API_USERNAME}", "password": "${API_PASSWORD}"}, None),
        (f"-H 'Authorization: Basic {ENCODED}'", {"username": "${API_KEY}", "password": ""}, None),
        ("-H 'authorization: Basic <encoded_api_key>'", {"username": "${API_KEY}", "password": ""}, None),
        ("-H 'Authorization: Bearer real-key'", None, {"Authorization": "Bearer ${API_TOKEN}"}),
        ('-H "Authorization: Bearer $MY_TOKEN"', None, {"Authorization": "Bearer ${MY_TOKEN}"}),
        ("-H 'X-Api-Key: real-key'", None, {"X-Api-Key": "${X_API_KEY}"}),
    ],
)
def test_keys_are_never_copied(option, auth, headers):
    text, todo = to_template(f"curl https://x.example/a {option}")
    template = yaml.safe_load(text)
    assert "real-key" not in text and ENCODED not in text
    assert template.get("auth") == ({"basic": auth} if auth else None)
    assert template.get("headers") == headers
    assert todo == []


def test_short_options_and_defaults():
    assert convert("$ curl -sSL -XPATCH x.example/a -d '{\"a\": 1}' -o out.json")[0] == {
        "method": "PATCH", "url": "https://x.example/a", "body": {"a": 1},
    }  # fmt: skip
    assert convert("curl https://x.example")[0]["method"] == "GET"
    form = convert("curl https://x.example -d a=1 -d b=2")[0]
    assert form["method"] == "POST" and form["body"] == "a=1&b=2"
    assert form["headers"] == {"Content-Type": "application/x-www-form-urlencoded"}
    assert convert("curl -G https://x.example -d a=1")[0] == {"method": "GET", "url": "https://x.example?a=1"}


@pytest.mark.parametrize(
    "text, says",
    [
        ("curl -X PUT", "no URL"),
        ("curl https://x.example -d '{", "never closed"),
        ("curl https://x.example -H", "no value"),
        ("curl https://x.example -d @body.json", "body.json"),
        ("curl https://x.example -F a=b", "form"),
    ],
)
def test_what_cannot_be_converted_is_explained(text, says):
    with pytest.raises(TemplateError, match=says):
        to_template(text)


def test_ordinary_templates_are_not_curl():
    assert not is_curl("method: GET") and not is_curl("curler: x")
