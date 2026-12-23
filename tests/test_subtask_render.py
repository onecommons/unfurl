"""A task whose subtask can't be rendered fails, and so does its job."""

import pytest

from unfurl.job import JobOptions, Runner
from unfurl.runtime import Status
from unfurl.yamlmanifest import YamlManifest

ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    interface_types:
      Mine:
        derived_from: tosca.interfaces.Root
        operations:
          broken:
    node_types:
      WithMine:
        derived_from: tosca:Root
        interfaces:
          Mine:
            type: Mine
    topology_template:
      node_templates:
        n:
          type: WithMine
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: {className: unfurl.configurators.DelegateConfigurator}
                  inputs: {operation: Mine.broken}
            Mine:
              type: Mine
              operations:
                broken:
                  implementation: {className: unfurl.configurators.shell.ShellConfigurator}
                  inputs:
                    command: {eval: {template: "{{ 1 / 0 }}"}}
"""


def test_a_subtask_that_cant_render_fails_its_parent() -> None:
    runner = Runner(YamlManifest(ENSEMBLE))
    job = runner.run(JobOptions(startTime=1, skip_save=True))
    tasks = {
        (t.target.name, t.configSpec.operation): t.status for t in job.workDone.values()
    }
    assert tasks == {("n", "configure"): Status.error, ("n", "broken"): Status.error}
    assert job.status == Status.error


def test_a_subtask_that_isnt_ready_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_UNSET_PASSWORD", raising=False)
    manifest = ENSEMBLE.replace(
        "derived_from: tosca:Root\n",
        "derived_from: tosca:Root\n        properties: {password: {type: string}}\n",
    ).replace(
        "type: WithMine\n",
        "type: WithMine\n          properties: {password: {eval: {get_env: TEST_UNSET_PASSWORD}}}\n",
    ).replace('{eval: {template: "{{ 1 / 0 }}"}}', "{eval: .::password}")
    job = Runner(YamlManifest(manifest)).run(JobOptions(startTime=1, skip_save=True))
    (subtask,) = [
        t for t in job.workDone.values() if t.configSpec.operation == "broken"
    ]
    assert subtask.status == Status.error
    assert "password" in subtask.result.result
    assert job.status == Status.error
