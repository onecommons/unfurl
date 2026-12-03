"""Properties with "tfvar" metadata are written to the Terraform variables file."""

import json
from typing import Any, Dict

import pytest

from unfurl.configurator import TaskView
from unfurl.configurators.terraform import TerraformConfigurator
from unfurl.job import JobOptions, Runner
from unfurl.yamlmanifest import YamlManifest


class OnlyTfvarsConfigurator(TerraformConfigurator):
    """Writes the variables file without running Terraform."""

    def render(self, task: TaskView):
        return self._prepare_vars(task, task.set_work_folder("tasks", preserve=True))

    def can_dry_run(self, task: TaskView) -> bool:
        return True

    def check_digest(self, task: TaskView, changeset) -> bool:
        return False

    def get_digest(self, task: TaskView, *args, **kw) -> Dict[str, Any]:
        return {}

    def run(self, task: TaskView):
        with open(task.rendered) as f:
            yield task.done(True, outputs=dict(written=json.load(f)))


ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      Stack:
        derived_from: tosca:Root
        properties:
          var:
            type: any
            metadata: {tfvar: true}
        interfaces:
          Standard:
            operations:
              configure:
                implementation: OnlyTfvars
    topology_template:
      node_templates:
        other:
          type: tosca:Root
          properties: {name: from-other}
        stack:
          type: Stack
          properties:
            var: %s
"""


def deploy(ensemble: str, monkeypatch: pytest.MonkeyPatch, tmp_path) -> Any:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.chdir(tmp_path)
    manifest = YamlManifest(ensemble, str(tmp_path / "ensemble.yaml"))
    job = Runner(manifest).run(JobOptions(skip_save=True))
    assert job and not job.unexpectedAbort, job and job.unexpectedAbort
    (task,) = [t for t in job.workDone.values() if t.target.name == "stack"]
    assert task.result
    return task.result.outputs["written"]["var"]


@pytest.mark.parametrize(
    "value,expected",
    [
        ("text", "text"),
        ([], []),
        (["one"], ["one"]),
        (["one", "two"], ["one", "two"]),
        ({}, {}),
        ({"key": "value"}, {"key": "value"}),
        ({"key": ["one"], "map": {"a": [{"b": 1}]}}, {"key": ["one"], "map": {"a": [{"b": 1}]}}),
        ([{"eval": "::other::name"}], ["from-other"]),
        ({"key": {"eval": "::other::name"}}, {"key": "from-other"}),
    ],
    ids=json.dumps,
)
def test_tfvar_properties(
    value: Any, expected: Any, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    assert deploy(ENSEMBLE % json.dumps(value), monkeypatch, tmp_path) == expected
