"""A property declared as a list gets a list from an expression, whatever number of items it has."""

import json
from typing import Any, List

import pytest
import tosca
from tosca import Computed

from unfurl.job import JobOptions, Runner
from unfurl.logs import is_sensitive
from unfurl.support import AttributeManager
from unfurl.testing import runtime_test
from unfurl.util import UnfurlError
from unfurl.yamlloader import make_yaml
from unfurl.yamlmanifest import YamlManifest

ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      Source:
        derived_from: tosca:Root
        properties:
          items: {type: list, default: %(items)s}
          text: {type: string, default: one}
      Reader:
        derived_from: tosca:Root
        properties:
          value: {type: %(type)s, required: false}
    topology_template:
      inputs:
        names: {type: list, default: %(items)s}
        secrets: {type: list, default: %(items)s, metadata: {sensitive: true}}
        map: {type: map, default: {k: [x]}}
      node_templates:
        source: {type: Source}
        reader:
          type: Reader
          properties:
            value: %(expr)s
"""


def evaluate(expr: str, items: Any = (), type: str = "list") -> Any:
    ensemble = ENSEMBLE % dict(items=json.dumps(list(items)), expr=expr, type=type)
    job = Runner(YamlManifest(ensemble)).run(JobOptions(skip_save=True, planOnly=True))
    assert job and not job.unexpectedAbort
    job.rootResource.set_attribute_manager(AttributeManager(make_yaml(None)))
    reader = job.rootResource.find_instance("reader")
    assert reader
    value = reader.attributes["value"]
    return value.map_all() if hasattr(value, "map_all") else value


@pytest.mark.parametrize(
    "items",
    [[], ["x"], ["x", "y"], [["a"]], [["a", "b"]], [[]], [{"a": 1}], [None]],
    ids=json.dumps,
)
@pytest.mark.parametrize(
    "expr",
    ["{get_input: names}", "{get_property: [source, items]}", "{eval: '::source::items'}"],
)
def test_a_list_keeps_its_items(expr: str, items: List[Any]) -> None:
    assert evaluate(expr, items) == items


@pytest.mark.parametrize("items", [["secret"], ["secret", "other"]], ids=json.dumps)
def test_a_sensitive_list_stays_sensitive(items: List[str]) -> None:
    value = evaluate("{get_input: secrets}", items)
    assert value == items and is_sensitive(value)


def test_one_match_of_a_path_is_a_list() -> None:
    assert evaluate("{eval: '::source::text'}") == ["one"]
    assert evaluate("{eval: '::nosuch::text'}") is None


@pytest.mark.parametrize(
    "expr",
    ["{get_input: map}", "{get_property: [source, text]}", "{eval: \"{{ 'a' }}\"}", "text"],
)
def test_a_value_that_isnt_a_list_is_still_refused(expr: str) -> None:
    with pytest.raises(UnfurlError, match="is not a list"):
        evaluate(expr)


def test_other_types_arent_affected() -> None:
    assert evaluate("{get_input: names}", ["x"], type="any") == "x"
    assert evaluate("{eval: '::source::text'}", type="string") == "one"


class ComputedLists(tosca.Namespace):
    class Reader(tosca.nodes.Root):
        count: int

        def _items(self) -> List[str]:
            return ["x", "y"][: self.count]

        items: List[str] = Computed(factory=_items)

    none = Reader(count=0)
    one = Reader(count=1)
    two = Reader(count=2)


def test_a_computed_list_keeps_its_items() -> None:
    topology = runtime_test(ComputedLists)
    assert list(topology.none.items) == []
    assert list(topology.one.items) == ["x"]
    assert list(topology.two.items) == ["x", "y"]
