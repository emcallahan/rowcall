import pytest

from rowcall.template import TemplateError, parse_template, render


def make(**raw):
    raw.setdefault("url", "https://api.example.com/items")
    return parse_template(raw)


def test_fills_columns_and_env():
    t = make(
        method="post",
        url="https://api.example.com/users/{{id}}",
        headers={"Authorization": "Bearer ${TOKEN}"},
        body={"email": "{{email}}"},
    )
    r = render(t, {"id": "42", "email": "a@b.com"}, {"TOKEN": "secret"})
    assert r.method == "POST"
    assert r.url == "https://api.example.com/users/42"
    assert r.headers["Authorization"] == "Bearer secret"
    assert r.headers["Content-Type"] == "application/json"
    assert r.body == {"email": "a@b.com"}


def test_masks_secrets_for_preview():
    t = make(headers={"Authorization": "Bearer ${TOKEN}"})
    r = render(t, {}, {"TOKEN": "secret"}, mask_secrets=True)
    assert r.headers["Authorization"] == "Bearer ****"


def test_url_values_are_encoded():
    t = make(url="https://api.example.com/users/{{email}}")
    r = render(t, {"email": "a b/c@d.com"}, {})
    assert r.url == "https://api.example.com/users/a%20b%2Fc%40d.com"


def test_empty_value_is_an_error():
    # An empty id could turn DELETE /users/{{id}} into DELETE /users/
    t = make(method="DELETE", url="https://api.example.com/users/{{id}}")
    with pytest.raises(TemplateError, match="column 'id' is empty"):
        render(t, {"id": "  "}, {})


def test_unknown_column_is_an_error():
    t = make(body={"x": "{{nope}}"})
    with pytest.raises(TemplateError, match="unknown column 'nope'"):
        render(t, {"id": "1"}, {})


def test_missing_env_is_an_error():
    t = make(headers={"X-Key": "${KEY}"})
    with pytest.raises(TemplateError, match="KEY is not set"):
        render(t, {}, {})


def test_keeps_explicit_content_type():
    t = make(headers={"content-type": "application/vnd.api+json"}, body={"a": 1})
    r = render(t, {}, {})
    assert r.headers == {"content-type": "application/vnd.api+json"}


def test_text_body_is_left_as_text():
    t = make(body="name={{name}}")
    r = render(t, {"name": "x"}, {})
    assert r.body == "name=x"
    assert "Content-Type" not in r.headers


def test_lists_columns_and_env_vars():
    t = make(
        url="https://api.example.com/{{a}}",
        headers={"Auth": "${T}"},
        body={"items": [{"v": "{{b}}"}]},
    )
    assert t.columns() == {"a", "b"}
    assert t.env_vars() == {"T"}


@pytest.mark.parametrize(
    "raw, message",
    [
        ("just text", "must be a YAML mapping"),
        ({"method": "GET"}, "needs a 'url'"),
        ({"url": "ftp://x"}, "must start with http"),
        ({"url": "https://x", "method": "FETCH"}, "unsupported method"),
        ({"url": "https://x", "headrs": {}}, "unknown template key"),
        ({"url": "https://x", "body": 5}, "'body' must be"),
    ],
)
def test_rejects_bad_templates(raw, message):
    with pytest.raises(TemplateError, match=message):
        parse_template(raw)


def filled(body, row, env=None):
    return render(parse_template({"url": "https://api.example.com", "body": body}), row, env or {}).body


def test_column_names_with_spaces():
    template = parse_template({"url": "https://api.example.com/{{ First Name }}"})
    assert template.columns() == {"First Name"}
    assert render(template, {"First Name": "Ann B"}, {}).url == "https://api.example.com/Ann%20B"


def test_env_style_text_in_a_cell_is_never_filled_in():
    assert filled({"note": "{{note}}"}, {"note": "${SECRET}"}, {"SECRET": "leaked"}) == {"note": "${SECRET}"}


def test_typed_and_optional_values():
    body = {"n": "{{n | number}}", "f": "{{f|number}}", "b": "{{b | true/false}}", "o": "{{o | optional}}", "l": ["{{o | number | optional}}", "x"]}
    assert filled(body, {"n": "42", "f": "-1.5", "b": "Yes", "o": " "}) == {"n": 42, "f": -1.5, "b": True, "l": ["x"]}


@pytest.mark.parametrize("kind, text", [("number", "007"), ("number", "1,000"), ("number", "abc"), ("number", "1e999"), ("true/false", "maybe")])
def test_values_that_do_not_fit_their_type(kind, text):
    with pytest.raises(TemplateError, match="column 'v' is"):
        filled({"v": "{{v | " + kind + "}}"}, {"v": text})


def test_a_bar_can_be_part_of_a_column_name():
    assert filled({"v": "{{a | b | number}}"}, {"a | b": "1"}) == {"v": 1}


@pytest.mark.parametrize("raw", [{"url": "https://x.example/{{id | number}}"}, {"url": "https://x.example", "body": {"a": "Hi {{n | optional}}"}}, {"url": "https://x.example", "body": "{{n | optional}}"}])
def test_types_only_work_as_whole_json_values(raw):
    with pytest.raises(TemplateError, match="whole JSON value"):
        parse_template(raw)


def test_unquoted_date_in_body_is_explained():
    import datetime

    with pytest.raises(TemplateError, match="quotes around 2026-01-31"):
        parse_template({"url": "https://x.example", "body": {"d": datetime.date(2026, 1, 31)}})
