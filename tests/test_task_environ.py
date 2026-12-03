"""A job leaves os.environ as it found it, also when a task runs a subtask."""

import os

from unfurl.job import JobOptions, Runner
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
          inner:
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
                  implementation:
                    className: unfurl.configurators.DelegateConfigurator
                    environment: {PARENT_ONLY: from-the-parent}
                  inputs: {operation: Mine.inner}
            Mine:
              type: Mine
              operations:
                inner:
                  implementation:
                    className: unfurl.configurators.shell.ShellConfigurator
                    environment: {SUBTASK_ONLY: from-the-subtask}
                  inputs:
                    command: echo $PARENT_ONLY $SUBTASK_ONLY
"""


def test_a_job_leaves_os_environ_as_it_found_it() -> None:
    for name in ("PARENT_ONLY", "SUBTASK_ONLY"):
        os.environ.pop(name, None)
    before = dict(os.environ)
    job = Runner(YamlManifest(ENSEMBLE)).run(JobOptions(startTime=1, skip_save=True))
    assert job.json_summary()["job"]["ok"] == 2
    assert dict(os.environ) == before


def test_a_restore_goes_back_to_what_its_owner_replaced() -> None:
    root = YamlManifest(ENSEMBLE).rootResource
    os.environ.pop("STACKED", None)
    outer, inner, stranger = object(), object(), object()
    root.set_envvars(dict(os.environ, STACKED="outer"), outer)
    root.set_envvars(dict(os.environ, STACKED="inner"), inner)
    root.restore_envvars(stranger)  # saved nothing: changes nothing
    assert os.environ["STACKED"] == "inner"
    root.restore_envvars(outer)  # also forgets inner's save
    assert "STACKED" not in os.environ
    root.restore_envvars(inner)
    assert "STACKED" not in os.environ
