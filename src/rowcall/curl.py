"""Turn a curl command, like the examples in API docs, into a template.

Keys in the command are not copied. They become ${NAME}, so they are asked for
or read from the environment, and never end up in a saved template.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import shlex
from typing import Any
from urllib.parse import urlsplit

import yaml

from .template import TemplateError

CURL_PATTERN = re.compile(r"\s*(?:\$\s+)?curl(?:\.exe)?\s", re.IGNORECASE)
VARIABLE_PATTERN = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")
SECRET_HEADER = re.compile(r"(^|[-_])(api-?key|key|token|secret|cookie|password)$", re.IGNORECASE)
# Parts of a URL that docs leave for you to fill in: {id}, <id>, :id, list_id
FILL_IN = re.compile(r"\{[^{}]+\}|<[^<>]+>|:[A-Za-z_]\w*|(?:[A-Za-z]\w*_)?id", re.IGNORECASE)

SHORT = {"X": "request", "H": "header", "d": "data", "u": "user", "G": "get", "F": "form", "I": "head"}
DATA = {"data", "data-raw", "data-binary", "data-ascii", "json"}
# Options that take a value and make no difference to the request itself.
IGNORED_WITH_VALUE = {
    "output", "max-time", "connect-timeout", "retry", "retry-delay", "retry-max-time", "write-out", "proxy",
    "cacert", "cert", "key", "dump-header", "o", "m", "w", "x", "D", "E", "c",
}  # fmt: skip


def is_curl(text: str) -> bool:
    return bool(CURL_PATTERN.match(text))


def to_template(text: str) -> tuple[str, list[str]]:
    """The template for a curl command, and what is left for the person to fill in."""
    found = _read(text)
    url = found["url"]
    if not url:
        raise TemplateError("This curl command has no URL.")
    if not re.match(r"https?://", url, re.IGNORECASE):
        url = f"https://{url}"
    if found["form"]:
        raise TemplateError("This curl command uploads a form (-F), which rowcall can't send.")

    body, raw_text = _body(found["data"])
    if found["get"] and found["data"]:
        url, body, raw_text = f"{url}{'&' if '?' in url else '?'}{'&'.join(found['data'])}", None, False
    template: dict[str, Any] = {"method": (found["method"] or ("POST" if body is not None else "GET")).upper(), "url": url}

    headers: dict[str, str] = {}
    auth = _login(found["user"]) if found["user"] else None
    for line in found["headers"]:
        name, _, value = line.partition(":")
        name, value = name.strip(), value.strip()
        if not name or not value:
            continue
        if name.lower() == "authorization":
            if auth:
                continue
            scheme, _, rest = value.partition(" ")
            if scheme.lower() == "basic":
                auth = _basic(rest.strip())
                continue
            value = f"{scheme} {_hide(rest, 'API_TOKEN')}" if rest else _hide(value, "API_KEY")
        elif SECRET_HEADER.search(name):
            value = _hide(value, re.sub(r"\W+", "_", name).upper())
        elif name.lower() == "content-type" and not raw_text and "json" in value.lower():
            continue  # rowcall adds this for a JSON body
        headers[name] = value
    if raw_text and not any(name.lower() == "content-type" for name in headers):
        headers["Content-Type"] = "application/x-www-form-urlencoded"  # what curl sends

    if auth:
        template["auth"] = {"basic": auth}
    if headers:
        template["headers"] = headers
    if body is not None:
        template["body"] = body

    todo = [
        f"Put the real value for {part} in the URL."
        for part in urlsplit(url).path.split("/")
        if FILL_IN.fullmatch(part)
    ]
    if not auth and "${" not in str(headers):
        todo.append("The example has no API key. If the API needs one, add it.")
    return yaml.safe_dump(template, sort_keys=False, allow_unicode=True, width=float("inf")), todo


def _read(text: str) -> dict[str, Any]:
    # A line can be continued with \ (Mac, Linux), ^ (Windows Command Prompt) or ` (PowerShell).
    text = re.sub(r"[ \t]*[\\^`][ \t]*\r?\n", " ", text.strip())
    try:
        words = shlex.split(text.removeprefix("$ "))[1:]
    except ValueError:
        raise TemplateError("This curl command looks cut off: a quote is never closed.") from None

    found: dict[str, Any] = {"method": "", "url": "", "user": "", "headers": [], "data": [], "form": False, "get": False}
    words.reverse()

    def value() -> str:
        if not words:
            raise TemplateError("This curl command looks cut off: its last option has no value.")
        return words.pop()

    while words:
        word = words.pop()
        if word.startswith("--"):
            name = word[2:]
        elif word.startswith("-") and len(word) > 1:
            letter = word[1]
            name = SHORT.get(letter, letter)
            takes_value = name in {"request", "header", "data", "user", "form"} or name in IGNORED_WITH_VALUE
            if len(word) > 2:
                # -XPUT is one option with its value. -sG is two options.
                words.append(word[2:] if takes_value else f"-{word[2:]}")
        else:
            found["url"] = found["url"] or word
            continue

        if name == "request":
            found["method"] = value()
        elif name == "url":
            found["url"] = value()
        elif name == "header":
            found["headers"].append(value())
        elif name in DATA:
            text = value()
            if text.startswith("@") and name != "data-raw":
                raise TemplateError(f"This curl command reads its data from a file ({text[1:]}). Paste the data in its place.")
            found["data"].append(text)
        elif name == "user":
            found["user"] = value()
        elif name == "get":
            found["get"] = True
        elif name == "head":
            found["method"] = found["method"] or "HEAD"
        elif name in ("form", "form-string"):
            value()
            found["form"] = True
        elif name == "data-urlencode":
            raise TemplateError("rowcall can't convert --data-urlencode. Write the body in the template instead.")
        elif name in IGNORED_WITH_VALUE:
            value()
        # Anything else is a switch such as --silent or --location.
    return found


def _body(data: list[str]) -> tuple[Any, bool]:
    """The body, and whether it is plain text and not JSON."""
    if not data:
        return None, False
    text = "&".join(data)
    try:
        body = json.loads(text)
    except ValueError:
        return text, True
    return (body, False) if isinstance(body, (dict, list)) else (text, True)


def _hide(value: str, name: str) -> str:
    variable = VARIABLE_PATTERN.fullmatch(value.strip())
    return f"${{{variable.group(1) if variable else name}}}"


def _login(user: str) -> dict[str, str]:
    username, _, password = user.partition(":")
    login = {"username": _hide(username, "API_KEY"), "password": ""}
    if password:
        login = {"username": _hide(username, "API_USERNAME"), "password": _hide(password, "API_PASSWORD")}
    return login


def _basic(encoded: str) -> dict[str, str]:
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (binascii.Error, ValueError):
        decoded = ""  # a stand-in such as <encoded_api_key>
    return _login(decoded if ":" in decoded else "key:")
