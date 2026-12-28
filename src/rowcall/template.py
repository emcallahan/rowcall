"""Load a request template and render it for one CSV row.

A template is a small YAML file:

    method: POST
    url: https://api.example.com/users/{{user_id}}
    headers:
      Authorization: Bearer ${API_TOKEN}
    body:
      email: "{{email}}"

{{column}} is filled in from the CSV row. As a whole JSON value it can also say
what kind of value it is, and that it may be left out:

    age: "{{age | number}}"                 # 42, not "42"
    subscribed: "{{opted in | true/false}}"
    phone: "{{phone | optional}}"           # no "phone" at all if the cell is empty
 ${NAME} is filled in from an
environment variable, so secrets never live in the template or the CSV.

For APIs that use HTTP Basic auth, an `auth` section builds the header:

    auth:
      basic:
        username: ${API_KEY}
        password: ""        # optional, empty if left out
"""

from __future__ import annotations

import base64
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote

import yaml

ALLOWED_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
ALLOWED_KEYS = {"method", "url", "headers", "auth", "body"}

COLUMN_PATTERN = re.compile(r"\{\{[ \t]*([^{}\s](?:[^{}\r\n]*[^{}\s])?)[ \t]*\}\}")
ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
EITHER_PATTERN = re.compile(f"{COLUMN_PATTERN.pattern}|{ENV_PATTERN.pattern}")
NUMBER_PATTERN = re.compile(r"-?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?")

NUMBER = "number"
TRUE_FALSE = "true/false"
OPTIONAL = "optional"
TRUE_WORDS = {"true", "yes", "y", "1"}
FALSE_WORDS = {"false", "no", "n", "0"}

SECRET_MASK = "****"


class TemplateError(Exception):
    """Raised when a template is invalid or cannot be rendered for a row."""


@dataclass(frozen=True)
class ColumnRef:
    """What is inside {{ }}: a column name, then any of number, true/false and optional."""

    name: str
    kind: str = ""  # "" for text, NUMBER, or TRUE_FALSE
    optional: bool = False

    @classmethod
    def parse(cls, inside: str) -> "ColumnRef":
        name, kind, optional = inside.strip(), "", False
        while "|" in name:
            before, _, word = name.rpartition("|")
            word = word.strip().lower()
            if not before.strip():
                break
            if word == OPTIONAL and not optional:
                optional = True
            elif word in (NUMBER, TRUE_FALSE) and not kind:
                kind = word
            else:
                break  # part of the column name
            name = before.strip()
        return cls(name, kind, optional)

    def __str__(self) -> str:
        words = [self.name] + ([self.kind] if self.kind else []) + ([OPTIONAL] if self.optional else [])
        return "{{" + " | ".join(words) + "}}"

    @property
    def plain(self) -> bool:
        return not self.kind and not self.optional


@dataclass
class BasicAuth:
    username: str
    password: str = ""

    def encoded(self, env: Mapping[str, str]) -> str:
        """The part of the header after "Basic ". It can be decoded, so treat it as a secret."""
        username, password = _fill_env(self.username, env), _fill_env(self.password, env)
        if ":" in username:
            raise TemplateError("the basic auth username cannot contain a colon")
        return base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")


@dataclass
class RequestTemplate:
    method: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    body: Any = None
    auth: BasicAuth | None = None

    def columns(self) -> set[str]:
        """Every CSV column name the template refers to."""
        found: set[str] = set()
        _walk_strings([self.url, self.headers, self.body], lambda s: found.update(r.name for r in _refs(s)))
        return found

    def env_vars(self) -> set[str]:
        """Every environment variable name the template refers to."""
        found: set[str] = set()
        texts = [self.url, self.headers, self.body]
        if self.auth:
            texts += [self.auth.username, self.auth.password]
        _walk_strings(texts, lambda s: found.update(ENV_PATTERN.findall(s)))
        return found

    def secret_values(self, env: Mapping[str, str]) -> list[str]:
        """Everything that must never be printed or written to the results file."""
        values = [env[name] for name in self.env_vars()]
        if self.auth:
            values.append(self.auth.encoded(env))
        return values


@dataclass
class RenderedRequest:
    method: str
    url: str
    headers: dict[str, str]
    body: Any  # None, a string, or a dict/list that will be sent as JSON

    def body_text(self) -> str | None:
        if self.body is None:
            return None
        if isinstance(self.body, str):
            return self.body
        return json.dumps(self.body, indent=2)


def load_template(path: str | Path) -> RequestTemplate:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise TemplateError(f"template file not found: {path}") from None
    except UnicodeDecodeError:
        raise TemplateError("template is not UTF-8 text") from None
    return parse_template_text(text)


def parse_template_text(text: str) -> RequestTemplate:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise TemplateError(f"template is not valid YAML: {exc}") from None
    return parse_template(raw)


def parse_template(raw: Any) -> RequestTemplate:
    if not isinstance(raw, dict):
        raise TemplateError("template must be a YAML mapping with at least a 'url' key")

    unknown = set(raw) - ALLOWED_KEYS
    if unknown:
        raise TemplateError(
            f"unknown template key(s): {', '.join(sorted(unknown))} "
            f"(allowed: {', '.join(sorted(ALLOWED_KEYS))})"
        )

    method = str(raw.get("method", "GET")).upper()
    if method not in ALLOWED_METHODS:
        raise TemplateError(f"unsupported method '{method}'")

    url = raw.get("url")
    if not isinstance(url, str) or not url.strip():
        raise TemplateError("template needs a 'url'")
    if not re.match(r"^https?://", url):
        raise TemplateError("url must start with http:// or https://")

    headers = raw.get("headers") or {}
    if not isinstance(headers, dict):
        raise TemplateError("'headers' must be a mapping of name: value")
    headers = {str(k): str(v) for k, v in headers.items()}

    body = raw.get("body")
    if body is not None and not isinstance(body, (str, dict, list)):
        raise TemplateError("'body' must be text, a mapping, or a list")
    _check_body(body)
    _walk_strings([url, headers], _need_plain)

    auth = _parse_auth(raw["auth"]) if "auth" in raw else None
    if auth and _has_header(headers, "Authorization"):
        raise TemplateError("use either 'auth' or an Authorization header, not both")

    return RequestTemplate(method=method, url=url.strip(), headers=headers, body=body, auth=auth)


def _refs(text: str) -> list[ColumnRef]:
    return [ColumnRef.parse(inside) for inside in COLUMN_PATTERN.findall(text)]


def _need_plain(text: str) -> None:
    for ref in _refs(text):
        if not ref.plain:
            raise TemplateError(f"{ref} only works as a whole JSON value, like  field: \"{ref}\"")


def _check_body(body: Any) -> None:
    def check(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                _need_plain(str(key))
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)
        elif isinstance(value, str):
            if not COLUMN_PATTERN.fullmatch(value):
                _need_plain(value)
        elif isinstance(value, float) and not math.isfinite(value):
            raise TemplateError(f"{value} cannot be sent as JSON")
        elif value is not None and not isinstance(value, (bool, int, float)):
            # YAML turns an unquoted 2026-01-31 into a date, which JSON does not have.
            raise TemplateError(f"put quotes around {value} in the body so it is sent as text")

    if isinstance(body, str):
        _need_plain(body)
    else:
        check(body)


def convert(text: str, kind: str) -> Any:
    """Turn text into the JSON value `kind` asks for. Raises ValueError if it is not one."""
    if kind == NUMBER:
        # Strict on purpose: "007" is probably an ID, and "1,000" could mean two things.
        if not NUMBER_PATTERN.fullmatch(text):
            raise ValueError("is not a number")
        value = int(text) if re.fullmatch(r"-?\d+", text) else float(text)
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("is too large a number")
        return value
    if kind == TRUE_FALSE:
        if text.lower() in TRUE_WORDS:
            return True
        if text.lower() in FALSE_WORDS:
            return False
        raise ValueError("is not true or false")
    return text


def _parse_auth(raw: Any) -> BasicAuth:
    if not isinstance(raw, dict) or set(raw) != {"basic"} or not isinstance(raw["basic"], dict):
        raise TemplateError("'auth' must contain 'basic' with a username, and a password if the API needs one")
    basic = raw["basic"]
    unknown = set(basic) - {"username", "password"}
    if unknown:
        raise TemplateError(f"unknown basic auth key(s): {', '.join(sorted(map(str, unknown)))}")

    username, password = ("" if basic.get(k) is None else basic[k] for k in ("username", "password"))
    if isinstance(username, (dict, list)) or isinstance(password, (dict, list)):
        raise TemplateError("basic auth username and password must be text")
    username, password = str(username), str(password)
    if not username:
        raise TemplateError("basic auth needs a username")
    if COLUMN_PATTERN.search(username + password):
        raise TemplateError("'auth' cannot use CSV columns. Use ${NAME} so secrets stay out of the CSV")
    return BasicAuth(username, password)


_LEFT_OUT = object()  # stands in for an optional value whose cell is empty


def render(
    template: RequestTemplate,
    row: Mapping[str, str],
    env: Mapping[str, str],
    mask_secrets: bool = False,
) -> RenderedRequest:
    """Fill in the template for one row.

    Raises TemplateError if a column is missing or empty, or an environment
    variable is not set. With mask_secrets=True, environment values are
    replaced with **** so the result is safe to print.
    """

    def cell(ref: ColumnRef) -> str:
        if ref.name not in row:
            raise TemplateError(f"unknown column '{ref.name}'")
        value = (row[ref.name] or "").strip()
        if value == "" and not ref.optional:
            raise TemplateError(f"column '{ref.name}' is empty")
        return value

    def fill(text: str, url_encode: bool = False) -> str:
        def replace(match: re.Match) -> str:
            if match.group(1) is None:
                return _env_value(match.group(2), env, mask_secrets)
            value = cell(ColumnRef.parse(match.group(1)))
            return quote(value, safe="") if url_encode else value

        # One pass, so ${NAME} inside a CSV cell is ordinary text and never becomes a secret.
        return EITHER_PATTERN.sub(replace, text)

    def fill_any(value: Any) -> Any:
        if isinstance(value, str):
            whole = COLUMN_PATTERN.fullmatch(value)
            if not whole:
                return fill(value)
            ref = ColumnRef.parse(whole.group(1))
            text = cell(ref)
            if text == "":
                return _LEFT_OUT
            try:
                return convert(text, ref.kind)
            except ValueError as exc:
                raise TemplateError(f"column '{ref.name}' {exc}: {text[:80]}") from None
        if isinstance(value, dict):
            filled = ((fill(str(k)), fill_any(v)) for k, v in value.items())
            return {k: v for k, v in filled if v is not _LEFT_OUT}
        if isinstance(value, list):
            return [v for v in map(fill_any, value) if v is not _LEFT_OUT]
        return value

    url = fill(template.url, url_encode=True)
    headers = {fill(k): fill(v) for k, v in template.headers.items()}
    if template.auth:
        token = template.auth.encoded(env)
        headers["Authorization"] = f"Basic {SECRET_MASK if mask_secrets else token}"
    body = fill(template.body) if isinstance(template.body, str) else fill_any(template.body)

    if isinstance(body, (dict, list)) and not _has_header(headers, "Content-Type"):
        headers["Content-Type"] = "application/json"

    return RenderedRequest(method=template.method, url=url, headers=headers, body=body)


def _fill_env(text: str, env: Mapping[str, str], mask_secrets: bool = False) -> str:
    return ENV_PATTERN.sub(lambda match: _env_value(match.group(1), env, mask_secrets), text)


def _env_value(name: str, env: Mapping[str, str], mask_secrets: bool) -> str:
    if name not in env or env[name] == "":
        raise TemplateError(f"environment variable {name} is not set")
    return SECRET_MASK if mask_secrets else env[name]


def _has_header(headers: Mapping[str, str], name: str) -> bool:
    return any(k.lower() == name.lower() for k in headers)


def _walk_strings(value: Any, visit) -> None:
    if isinstance(value, str):
        visit(value)
    elif isinstance(value, dict):
        for k, v in value.items():
            visit(str(k))
            _walk_strings(v, visit)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _walk_strings(v, visit)
