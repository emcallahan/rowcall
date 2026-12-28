import pytest
import yaml

from rowcall.mapping import describe, rewrite
from rowcall.template import TemplateError

URL = "https://api.example.com/x"
TEXT = f"""# what this is for
method: POST  # create
url: {URL}

headers:
  X-Token: ${{TOKEN}}   # secret

body:
  email: "{{{{email}}}}"
  age: "{{{{Age | number | optional}}}}"
  profile:
    address:
      city: "{{{{city}}}}"
    source: import
    active: true
    score: 1.5
  items:
    - sku: "{{{{sku}}}}"
    - sku: fixed-{{{{sku}}}}

# the end
"""


def column(path, name, kind="", optional=False):
    return {"path": path, "column": name, "value": "", "kind": kind, "optional": optional}


def fixed(path, value, kind=""):
    return {"path": path, "column": None, "value": value, "kind": kind, "optional": False}


def body(fields, text=""):
    return yaml.safe_load(rewrite(text, "POST", URL, fields)).get("body")


def test_describes_nested_fields():
    found = describe(TEXT)
    assert (found["method"], found["url"], found["reason"]) == ("POST", URL, "")
    assert found["fields"] == [
        column("email", "email"),
        column("age", "Age", "number", True),
        column("profile.address.city", "city"),
        fixed("profile.source", "import"),
        fixed("profile.active", "true", "true/false"),
        fixed("profile.score", "1.5", "number"),
        column("items[0].sku", "sku"),
        fixed("items[1].sku", "fixed-{{sku}}"),
    ]


def test_writing_back_unchanged_fields_changes_nothing():
    assert rewrite(TEXT, "POST", URL, describe(TEXT)["fields"]) == TEXT


def test_changes_keep_comments_and_other_keys():
    fields = describe(TEXT)["fields"] + [column("name.first", "First Name")]
    text = rewrite(TEXT, "PUT", URL + "/{{id}}", fields)
    for kept in ("# what this is for", "# create", "X-Token: ${TOKEN}   # secret", "# the end"):
        assert kept in text
    assert describe(text)["fields"] == fields
    assert describe(text)["method"] == "PUT" and describe(text)["url"] == URL + "/{{id}}"


def test_starts_from_nothing_and_back():
    text = rewrite("", "POST", URL, [column("a.b[0]", "x"), column("a.b[1]", "y")])
    assert yaml.safe_load(text) == {"method": "POST", "url": URL, "body": {"a": {"b": ["{{x}}", "{{y}}"]}}}
    assert "body" not in yaml.safe_load(rewrite(text, "POST", URL, []))


def test_whole_body_can_be_a_list():
    assert body([column("[0].id", "id")]) == [{"id": "{{id}}"}]


def test_number_and_true_are_told_apart():
    text = rewrite("", "POST", URL, [fixed("a", "1", "number")])
    assert yaml.safe_load(rewrite(text, "POST", URL, [fixed("a", "yes", "true/false")]))["body"] == {"a": True}


@pytest.mark.parametrize(
    "fields, says",
    [
        ([column("", "x")], "needs a JSON name"),
        ([column("a..b", "x")], "not a valid JSON field"),
        ([column("a", "x"), column("a", "y")], "more than once"),
        ([column("a", "x"), column("a.b", "y")], "already has a value"),
        ([column("a.b", "x"), column("a", "y")], "more than once"),
        ([column("a[0]", "x"), column("a[2]", "y")], "none missing"),
        ([column("a[0]", "x"), column("a.b", "y")], "list and have named fields"),
        ([fixed("a", "lots", "number")], "is not a number"),
        ([column("a", "we}ird")], "can't be used"),
        ([column("a", "x | number")], "can't be used"),
    ],
)
def test_mistakes_are_explained(fields, says):
    with pytest.raises(TemplateError, match=says):
        rewrite("", "POST", URL, fields)


@pytest.mark.parametrize("text", ["body: just text", "body: {a: null}", "body: {a: []}", "body: {a.b: 1}"])
def test_bodies_the_fields_cannot_show_are_left_alone(text):
    assert describe(text)["reason"]
    assert yaml.safe_load(rewrite(text, "POST", URL, None))["body"] == yaml.safe_load(text)["body"]
    with pytest.raises(TemplateError):
        rewrite(text, "POST", URL, [column("a", "x")])
