"""Changing a copy of a property's map or list doesn't change the property."""

import json
from pathlib import Path
from typing import Any, Callable, Dict

import pytest

from unfurl.configurator import Configurator, TaskView
from unfurl.eval import RefContext, set_eval_func
from unfurl.job import JobOptions, Runner
from unfurl.localenv import LocalEnv
from unfurl.result import ResultsMap, quoted_dict
from unfurl.support import AttributeManager, Status
from unfurl.util import sensitive_dict, sensitive_list
from unfurl.yamlloader import make_yaml
from unfurl.yamlmanifest import YamlManifest

ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      App:
        derived_from: tosca:Root
        properties:
          values: {type: map, default: {store: {size: 1}, name: n}}
          names: {type: list, default: [a, b]}
    topology_template:
      node_templates:
        app: {type: App}
"""


@pytest.fixture
def attributes() -> Any:
    job = Runner(YamlManifest(ENSEMBLE)).run(JobOptions(skip_save=True, planOnly=True))
    assert job and not job.unexpectedAbort
    job.rootResource.set_attribute_manager(AttributeManager(make_yaml(None)))
    app = job.rootResource.find_instance("app")
    assert app
    return app.attributes


@pytest.mark.parametrize("evaluated", [True, False])
def test_changing_a_copy(attributes: Any, evaluated: bool) -> None:
    values, names = attributes["values"], attributes["names"]
    if evaluated:
        assert values["name"] == "n" and names[0] == "a"
    copied, copied_names = values.copy(), names.copy()
    copied["name"] = "changed"
    copied["added"] = 1
    copied_names[0] = "changed"
    copied_names.append("added")
    assert copied == {"store": {"size": 1}, "name": "changed", "added": 1}
    assert copied_names == ["changed", "b", "added"]
    assert values == {"store": {"size": 1}, "name": "n"}
    assert names == ["a", "b"]
    assert not values.has_diff() and not names.has_diff()


def test_a_copy_of_a_changed_map_keeps_the_change(attributes: Any) -> None:
    values = attributes["values"]
    assert values["name"] == "n"
    values["name"] = "changed"
    copied = values.copy()
    assert copied["name"] == "changed"
    assert copied.get_diff() == values.get_diff() == {"name": "changed"}


class UsesValuesConfigurator(Configurator):
    used: Dict[str, Any] = {}

    def render(self, task: TaskView):
        self.used[task.target.name] = task.inputs.get_copy("values")

    def run(self, task: TaskView):
        yield task.done(True, True)


COMBINE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      Storage:
        derived_from: tosca:Root
        properties:
          chart_values: {type: map, default: {group: {size: 1}}}
        interfaces: &interfaces
          Standard:
            operations:
              configure:
                implementation: UsesValues
                inputs: {values: {eval: .::chart_values}}
      App:
        derived_from: tosca:Root
        properties:
          extra: {type: map, default: {eval: {template: {path: extra.yaml.j2}}}}
          chart_values:
            type: map
            default:
              eval:
                template: >-
                  {{ {'base': 1} | combine('::storage::chart_values' | eval, SELF.extra,
                     recursive=true, list_merge='append_rp') }}
        interfaces: *interfaces
    topology_template:
      node_templates:
        app: {type: App}
        storage: {type: Storage}
"""


WITH_MAP_VALUE = COMBINE.replace(
    "'::storage::chart_values' | eval, SELF.extra,",
    "'::storage::chart_values' | eval | map_value, SELF.extra | map_value,",
)
assert WITH_MAP_VALUE != COMBINE


@pytest.fixture
def deploy(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[Any], Any]:
    """Deploy the ensemble with the given "extra" map and return what the app used."""
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(request.param)

    def _deploy(extra: Any) -> Any:
        (tmp_path / "extra.yaml.j2").write_text("{{ %s }}" % json.dumps(extra))
        UsesValuesConfigurator.used.clear()
        manifest = LocalEnv(
            str(ensemble), homePath="", overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True)
        ).get_manifest()
        job = Runner(manifest).run(JobOptions(skip_local_install=True, force=True))
        assert job and job.status == Status.ok, job and job.summary()
        storage = job.rootResource.find_instance("storage")
        assert storage and "chart_values" not in storage._attributes
        assert UsesValuesConfigurator.used["storage"] == {"group": {"size": 1}}
        return UsesValuesConfigurator.used["app"]

    return _deploy


@pytest.mark.parametrize("deploy", [COMBINE, WITH_MAP_VALUE], ids=["", "map_value"], indirect=True)
def test_combine_doesnt_change_the_property_it_reads(deploy: Callable[[Any], Any]) -> None:
    for _ in range(2):
        used = deploy({"group": {"add": ["none"]}})
        assert used == {"base": 1, "group": {"size": 1, "add": ["none"]}}


@pytest.mark.parametrize("deploy", [COMBINE, WITH_MAP_VALUE], ids=["", "map_value"], indirect=True)
def test_a_changed_or_removed_key_reaches_the_task(deploy: Callable[[Any], Any]) -> None:
    deploy({"group": {"add": ["none"]}})
    used = deploy({"group": {"add": ["nofollow"]}})
    assert used == {"base": 1, "group": {"size": 1, "add": ["nofollow"]}}
    assert deploy({"group": {"other": 1}}) == {"base": 1, "group": {"size": 1, "other": 1}}


set_eval_func("test_results_copy_value", lambda args, ctx: ctx.vars["value"])
# a function's sensitive map or list isn't wrapped in a Results
FUNCTION = {"eval": {"test_results_copy_value": None}}
TWO = "'{' ~ '{ 1 + 1 }' ~ '}'"  # a template's text, not one it renders


@pytest.mark.parametrize(
    "expr, value, copied_type, expected",
    [
        ("{{ {'a': {'b': ['x']}} }}", None, quoted_dict, {"a": {"b": ["x"]}}),
        ("{{ [{'a': 'x'}, %s] }}" % TWO, None, list, [{"a": "x"}, "{{ 1 + 1 }}"]),
        (FUNCTION, sensitive_dict(a={"b": "{{ 1 + 1 }}"}), sensitive_dict, {"a": {"b": "{{ 1 + 1 }}"}}),
        (FUNCTION, sensitive_list([{"a": "{{ 1 + 1 }}"}]), sensitive_list, [{"a": "{{ 1 + 1 }}"}]),
    ],
    ids=["quoted_dict", "list", "sensitive_dict", "sensitive_list"],
)
def test_get_copy_of_an_expressions_map_or_list(
    attributes: Any, expr: Any, value: Any, copied_type: type, expected: Any
) -> None:
    context = RefContext(attributes.context.currentResource, vars=dict(value=value))
    inputs = ResultsMap({"value": expr}, context)
    original = inputs._get("value")
    assert type(original) is copied_type
    copied = inputs.get_copy("value")
    assert type(copied) is copied_type
    # not evaluated again
    assert copied == expected
    nested = copied["a"] if isinstance(copied, dict) else copied[0]
    nested.clear()
    copied.clear()
    assert inputs._get("value") is original
    assert original == expected


def test_get_copy_evaluates_a_results_in_an_expressions_map(attributes: Any) -> None:
    expr = "{{ {'map': SELF['values'], 'list': [SELF.names]} }}"
    inputs = ResultsMap({"value": expr}, attributes.context)
    copied = inputs.get_copy("value")
    assert copied == {"map": {"store": {"size": 1}, "name": "n"}, "list": [["a", "b"]]}
    assert type(copied["map"]) is dict and type(copied["list"][0]) is list
    copied["map"]["store"]["size"] = 2
    copied["list"][0].append("c")
    assert attributes["values"]["store"]["size"] == 1
    assert attributes["names"] == ["a", "b"]
    assert not attributes["values"].has_diff() and not attributes["names"].has_diff()
