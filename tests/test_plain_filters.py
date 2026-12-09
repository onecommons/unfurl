"""Ansible's combine, to_json and to_yaml filters get plain data, not Results."""

import json
from typing import Any

import pytest

from unfurl.eval import RefContext, map_value
from unfurl.result import to_plain
from unfurl.runtime import NodeInstance
from unfurl.support import apply_template
from unfurl.util import is_sensitive, sensitive_dict, sensitive_list

MAP = {"a": {"b": [1, {"c": 2}]}, "z": 3}


def render(template: str, **attributes: Any) -> Any:
    root = NodeInstance("test", attributes=dict(m=MAP, **attributes))
    return apply_template("{{ %s }}" % template, RefContext(root))


@pytest.mark.parametrize("name", ["to_json", "to_nice_json"])
def test_json(name: str) -> None:
    assert json.loads(str(render(f"SELF.m | {name}"))) == MAP
    assert json.loads(str(render("{'x': SELF.m} | " + name))) == {"x": MAP}


def test_yaml() -> None:
    assert render("SELF.m | to_yaml") == "a:\n  b:\n  - 1\n  - c: 2\nz: 3\n"
    nice = "a:\n    b:\n    - 1\n    -   c: 2\nz: 3\n"
    assert render("SELF.m | to_nice_yaml") == nice


def test_a_pipeline_that_ends_in_a_converted_filter() -> None:
    pipeline = "SELF.m | dict2items | rejectattr('key', 'equalto', 'z') | list | items2dict"
    assert json.loads(str(render(pipeline + " | to_json"))) == {"a": MAP["a"]}
    assert render(pipeline + " | to_yaml") == "a:\n  b:\n  - 1\n  - c: 2\n"


def test_combine() -> None:
    result = render("SELF.m | combine(SELF.other, recursive=true)", other={"a": {"d": 4}})
    assert result == {"a": {"b": [1, {"c": 2}], "d": 4}, "z": 3}
    assert isinstance(result["a"], dict) and isinstance(result["a"]["b"], list)


def test_strings_arent_evaluated_again() -> None:
    braces = "{{ '{' ~ '{ 1 + 1 }' ~ '}' }}"
    assert "{{ 1 + 1 }}" in render("SELF.t | to_json", t={"k": braces})


@pytest.mark.parametrize("convert", [to_plain, lambda v: map_value(v, RefContext(NodeInstance("t")))])
def test_nested_sensitive_values_keep_their_mark(convert: Any) -> None:
    value = convert({"m": sensitive_dict(pw="x"), "l": sensitive_list(["x"]), "n": {"p": 1}})
    assert value == {"m": {"pw": "x"}, "l": ["x"], "n": {"p": 1}}
    assert is_sensitive(value["m"]) and is_sensitive(value["l"])
    assert not is_sensitive(value["n"])


def test_to_nice_yaml_of_a_sensitive_map() -> None:
    attribute = {"s": {"eval": {"sensitive": {"pw": "hush"}}}}
    for template in ("SELF.o | to_nice_yaml", "SELF.o | map_value | to_nice_yaml"):
        assert render(template, o=attribute) == "s:\n    pw: hush\n"


def ruamel_values() -> Any:
    from ruamel.yaml.scalarstring import (
        DoubleQuotedScalarString,
        FoldedScalarString,
        LiteralScalarString,
        SingleQuotedScalarString,
    )
    from unfurl.util import sensitive_str
    from unfurl.yamlloader import yaml

    loaded = yaml.load('volumes: ["/data:/var/www/html"]\nb: {c: 1}\n')
    strings = [
        cls("v")
        for cls in (DoubleQuotedScalarString, SingleQuotedScalarString, LiteralScalarString, FoldedScalarString)
    ]
    return dict(loaded=loaded, strings=strings, secret=sensitive_str("hush"))


@pytest.mark.parametrize("name", ["to_yaml", "to_nice_yaml", "to_json"])
def test_values_loaded_from_yaml(name: str) -> None:
    result = render(f"SELF.r | {name}", r=ruamel_values())
    for text in ("/data:/var/www/html", "hush", "v"):
        assert text in result


def test_to_yaml_keeps_order_and_block_style() -> None:
    assert render("SELF.o | to_yaml", o={"z": {"y": 1}, "a": [2]}) == "z:\n  y: 1\na:\n- 2\n"
    assert render("SELF.o | to_yaml(sort_keys=True)", o={"z": 1, "a": 2}) == "a: 2\nz: 1\n"


def test_maps_and_lists_loaded_from_yaml_directly() -> None:
    from unfurl.filter_plugins.ref import to_nice_yaml, to_yaml
    from unfurl.yamlloader import yaml

    loaded = yaml.load('b: {c: "x"}\na: [1]\n')
    assert to_yaml(loaded) == 'b:\n  c: "x"\na:\n- 1\n'
    assert type(to_plain(loaded)) is dict and type(to_plain(loaded)["a"]) is list
    assert to_nice_yaml(loaded) == 'a:\n- 1\nb:\n    c: "x"\n'


def test_to_yaml_keeps_the_style_strings_were_loaded_with() -> None:
    from unfurl.filter_plugins.ref import to_yaml
    from unfurl.yamlloader import yaml

    source = (
        'image: "nextcloud:29"\nname: \'app\'\nplain: x\n'
        "command: |\n  echo one\n  echo two\nfolded: >\n  one two\n"
    )
    assert to_yaml(yaml.load(source)) == source
    # PyYAML folds the lines again itself
    assert to_yaml(yaml.load("folded: >\n  one\n  two\n")) == "folded: >\n  one two\n"
    # a template's multi-line string, as Unfurl's own to_yaml wrote it
    built = {"command": "echo one\necho two\n", "a": "yes"}
    assert to_yaml(built) == 'command: "echo one\\necho two\\n"\na: \'yes\'\n'


def marked_values() -> Any:
    from toscaparser.elements.portspectype import PortSpec
    from unfurl.result import quoted_dict

    return dict(
        quoted=quoted_dict(k="q"),
        port=PortSpec(source=80, target=8080),
        pair=("a", 1),
    )


@pytest.mark.parametrize("name", ["to_json", "to_nice_json", "to_yaml", "to_nice_yaml"])
def test_marked_maps_and_tuples_in_filters(name: str) -> None:
    result = str(render(f"SELF.v | {name}", v=marked_values()))
    for text in ("q", "8080", "a"):
        assert text in result


def test_marked_maps_and_tuples_in_combine() -> None:
    result = render("SELF.v | combine({'extra': 1})", v=marked_values())
    assert result["quoted"] == {"k": "q"}
    assert result["port"] == {"source": 80, "target": 8080}
    assert list(result["pair"]) == ["a", 1]


def test_to_plain_keeps_marked_maps_and_tuples() -> None:
    from toscaparser.elements.portspectype import PortSpec
    from unfurl.result import quoted_dict

    value = to_plain(marked_values())
    assert type(value["quoted"]) is quoted_dict
    assert type(value["port"]) is PortSpec
    assert type(value["pair"]) is tuple


@pytest.mark.parametrize("name", ["to_json", "to_nice_json", "to_yaml", "to_nice_yaml"])
def test_a_filters_output_is_sensitive_if_its_input_was(name: str) -> None:
    from unfurl.filter_plugins import ref
    from unfurl.util import sensitive_str

    convert = getattr(ref, name)
    for secret in (sensitive_dict(pw="hush"), sensitive_list(["hush"]), {"pw": sensitive_str("hush")}):
        text = convert({"outer": secret})
        assert "hush" in text and is_sensitive(text)
    assert not is_sensitive(convert({"pw": "plain"}))


def test_ansibles_own_yaml_filter() -> None:
    from ansible.errors import AnsibleFilterError
    from ansible.plugins.filter import core
    from ruamel.yaml.scalarstring import DoubleQuotedScalarString

    values = marked_values()
    values["s"] = DoubleQuotedScalarString("v")
    text = core.to_yaml(values)
    assert "k: q" in text and "target: 8080" in text and 's: "v"' in text
    assert "pair: [a, 1]" in text
    # a secret isn't written where a template didn't ask for it
    with pytest.raises(AnsibleFilterError):
        core.to_yaml({"pw": sensitive_dict(k="hush")})
