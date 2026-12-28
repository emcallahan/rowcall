"""Show a template as a list of JSON fields, and write changes to that list back into it.

The template text stays the only source of truth. Each field says where a value
goes in the JSON (`customer.address.city`, `items[0].sku`) and where it comes
from: a CSV column, or fixed text. Writing back touches only the parts that
changed, so comments and everything else in the template are kept.
"""

from __future__ import annotations

import re
from typing import Any

import yaml

from .template import COLUMN_PATTERN, NUMBER, TRUE_FALSE, ColumnRef, TemplateError, convert

PATH_PATTERN = re.compile(r"(?:[^.\[\]]+|\[\d+\])(?:\.[^.\[\]]+|\[\d+\])*")
STEP_PATTERN = re.compile(r"\[(\d+)\]|([^.\[\]]+)")

AS_TEXT = "This body can only be edited in the template text"


def describe(text: str) -> dict:
    """The method, url and fields in a template. `reason` says why fields cannot be edited, if so."""
    raw = _load(text)
    body = raw.get("body")
    fields: list[dict] = []
    reason = ""
    if body is not None and not isinstance(body, (dict, list)):
        reason = f"{AS_TEXT} because it isn't JSON."
    elif body:
        try:
            _flatten(body, "", fields)
        except TemplateError as exc:
            fields, reason = [], str(exc)
    return {
        "method": str(raw.get("method", "GET" if raw else "POST")).upper(),
        "url": raw["url"] if isinstance(raw.get("url"), str) else "",
        "fields": fields,
        "reason": reason,
    }


def rewrite(text: str, method: str, url: str, fields: list[dict] | None) -> str:
    """Put a method, url and fields into a template. fields=None leaves the body alone."""
    before = describe(text)
    raw = _load(text)
    if "method" not in raw or method != before["method"]:
        text = _set_key(text, "method", method, position=0)
    if "url" not in raw or url != before["url"]:
        text = _set_key(text, "url", url, position=1)
    if fields is not None:
        if before["reason"]:
            raise TemplateError(before["reason"])
        body = _build(fields)
        if body != (raw.get("body") or None) or _kinds(body) != _kinds(raw.get("body") or None):
            text = _set_key(text, "body", body)
    return text


def with_json_body(text: str, method: str, url: str, body: Any) -> str:
    """Put a JSON body, such as an example from API docs, into the template that was there before."""
    try:
        text = rewrite(text, method, url, None)
    except TemplateError:
        text = rewrite("", method, url, None)  # what was there could not be used anyway
    return _set_key(text, "body", body)


def _load(text: str) -> dict:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise TemplateError(f"template is not valid YAML: {exc}") from None
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise TemplateError("template must be a YAML mapping with at least a 'url' key")
    return raw


def _flatten(value: Any, path: str, fields: list[dict]) -> None:
    if isinstance(value, dict) and value:
        for key, item in value.items():
            name = str(key)
            if not name or name != name.strip() or re.search(r"[.\[\]]", name):
                raise TemplateError(f"{AS_TEXT} because of the field name '{name}'.")
            _flatten(item, f"{path}.{name}" if path else name, fields)
    elif isinstance(value, list) and value:
        for index, item in enumerate(value):
            _flatten(item, f"{path}[{index}]", fields)
    elif isinstance(value, bool):
        fields.append(_fixed(path, str(value).lower(), TRUE_FALSE))
    elif isinstance(value, (int, float)):
        fields.append(_fixed(path, str(value), NUMBER))
    elif isinstance(value, str):
        whole = COLUMN_PATTERN.fullmatch(value)
        if whole:
            ref = ColumnRef.parse(whole.group(1))
            fields.append(
                {"path": path, "column": ref.name, "value": "", "kind": ref.kind, "optional": ref.optional}
            )
        else:
            fields.append(_fixed(path, value, ""))
    else:
        what = "an empty value" if value in (None, {}, []) else f"the unquoted value {value}"
        raise TemplateError(f"{AS_TEXT} because '{path}' has {what}.")


def _fixed(path: str, value: str, kind: str) -> dict:
    return {"path": path, "column": None, "value": value, "kind": kind, "optional": False}


def _build(fields: list[dict]) -> Any:
    """The JSON body for a list of fields, or None if there are none."""
    root: dict = {}  # keys are names, or numbers for places in a list
    for field in fields:
        path = str(field.get("path") or "").strip()
        if not path:
            raise TemplateError("Every field needs a JSON name.")
        if not PATH_PATTERN.fullmatch(path):
            raise TemplateError(f"'{path}' is not a valid JSON field. Use names like email, address.city or items[0].sku.")
        steps = [int(n) if n else name.strip() for n, name in STEP_PATTERN.findall(path)]
        if "" in steps:
            raise TemplateError(f"'{path}' has an empty name in it.")
        here = root
        for step in steps[:-1]:
            here = here.setdefault(step, {})
            if not isinstance(here, dict):
                raise TemplateError(f"'{path}' can't be inside a field that already has a value.")
        if steps[-1] in here:
            raise TemplateError(f"'{path}' is used more than once.")
        here[steps[-1]] = _Leaf(_value(field, path))
    return _finish(root, "") if root else None


class _Leaf:
    def __init__(self, value: Any):
        self.value = value


def _finish(node: Any, path: str) -> Any:
    if isinstance(node, _Leaf):
        return node.value
    numbers = [key for key in node if isinstance(key, int)]
    if not numbers:
        return {key: _finish(item, f"{path}.{key}" if path else key) for key, item in node.items()}
    where = f"'{path}'" if path else "The JSON"
    if len(numbers) != len(node):
        raise TemplateError(f"{where} can't be a list and have named fields.")
    if sorted(numbers) != list(range(len(numbers))):
        raise TemplateError(f"{where} is a list, so its places must run [0], [1], [2] with none missing.")
    return [_finish(node[n], f"{path}[{n}]") for n in range(len(numbers))]


def _value(field: dict, path: str) -> Any:
    kind = field.get("kind") or ""
    if kind not in ("", NUMBER, TRUE_FALSE):
        raise TemplateError(f"'{path}' has an unknown type.")
    column = field.get("column")
    if column:
        text = str(ColumnRef(str(column), kind, bool(field.get("optional"))))
        found = COLUMN_PATTERN.fullmatch(text)
        if not found or ColumnRef.parse(found.group(1)).name != column:
            raise TemplateError(f"The column name '{column}' can't be used in a template. Rename it in the CSV.")
        return text
    text = str(field.get("value") or "")
    if not kind:
        return text
    try:
        return convert(text.strip(), kind)
    except ValueError as exc:
        raise TemplateError(f"The fixed value for '{path}' {exc}.") from None


def _kinds(value: Any) -> Any:
    """Tells 1 from true and 1.0, which Python counts as equal, and one key order from another."""
    if isinstance(value, dict):
        return [(key, _kinds(item)) for key, item in value.items()]
    if isinstance(value, list):
        return [_kinds(item) for item in value]
    return type(value).__name__


def _set_key(text: str, key: str, value: Any, position: int | None = None) -> str:
    """Replace, add, or (with None) remove one top-level key, leaving the rest of the text as it is."""
    new = "" if value is None else _dump({key: value})
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    if root is None:
        # Nothing but comments, or nothing at all.
        return (text.rstrip() + "\n" if text.strip() else "") + new
    if root.flow_style:
        raw = _load(text)
        raw.pop(key, None) if value is None else raw.update({key: value})
        return _dump(raw)

    spans = [(k.value, k.start_mark.index, v.end_mark.index) for k, v in root.value]
    for name, start, end in spans:
        if name == key:
            # The parser counts blank lines and comments after a block as part of it. Keep those.
            lines = text[start:end].splitlines(keepends=True)
            kept: list[str] = []
            while len(lines) > 1 and (not lines[-1].strip() or lines[-1].startswith("#")):
                kept.insert(0, lines.pop())
            rest = "".join(kept) + text[end:]
            if not lines[-1].endswith("\n"):
                # The value ended partway through a line: keep a comment that follows it.
                tail, newline, rest = rest.partition("\n")
                if new and tail.strip() and "\n" not in new.rstrip("\n"):
                    new = new.rstrip("\n") + tail + "\n"
            return text[:start] + new + rest

    if position is not None and position < len(spans):
        at = spans[position][1]
        return text[:at] + new + text[at:]
    return text.rstrip("\n") + "\n" + new


def _dump(value: dict) -> str:
    return yaml.safe_dump(value, sort_keys=False, allow_unicode=True, default_flow_style=False, width=float("inf"))
