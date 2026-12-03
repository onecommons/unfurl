"""A task whose subtask can't be rendered fails, and so does its job."""

from unfurl.job import JobOptions, Runner
from unfurl.runtime import Status
from unfurl.yamlmanifest import YamlManifest

ENSEMBLE = """
apiVersion: unfurl/v1alpha1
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
