"""A failed dump doesn't change what the same YAML object writes next."""

import io
from typing import Any

import pytest
from ruamel.yaml.representer import RepresenterError

from unfurl.eval import RefContext
from unfurl.runtime import NodeInstance
from unfurl.support import apply_template
from unfurl.util import UnfurlError
from unfurl.yamlloader import cleartext_yaml, make_yaml


class Unknown:
    pass


def dump(yaml: Any, value: Any) -> str:
    output = io.StringIO()
    yaml.dump(value, output)
    return output.getvalue()


def test_dump_after_a_failed_dump() -> None:
    yaml = make_yaml()
    shared = {"b": [1]}
    # fails with part of the document already represented
    failed_output = io.StringIO()
    with pytest.raises(RepresenterError):
        yaml.dump({"a": shared, "bad": Unknown()}, failed_output)
    written = failed_output.getvalue()
    shared["b"].append(2)  # not the value it had in the failed dump
    for _ in range(2):
        assert dump(yaml, {"a": shared}) == "a:\n  b:\n  - 1\n  - 2\n"
    assert failed_output.getvalue() == written
    assert yaml.load("a: 1") == {"a": 1}


def test_a_failed_to_yaml_doesnt_empty_the_next() -> None:
    root = NodeInstance("test", attributes=dict(m={"a": {"b": [1]}}))
    with pytest.raises(UnfurlError):
        apply_template("{{ {'x': __unfurl} | to_yaml }}", RefContext(root))
    result = apply_template("{{ {'a': 1} | to_yaml }}", RefContext(root))
    assert result == "a: 1\n"
    assert dump(cleartext_yaml, {"a": 1}) == "a: 1\n"
