"""A task that never ran because a dependency wasn't ready hasn't changed anything."""

import os
from pathlib import Path
from typing import Tuple

import pytest

from unfurl.configurator import Configurator, TaskView
from unfurl.job import Job, JobOptions, Runner
from unfurl.localenv import LocalEnv
from unfurl.support import Status


class SetsNameConfigurator(Configurator):
    def render(self, task: TaskView):
        task.target.attributes["name"] = "computed"

    def run(self, task: TaskView):
        succeeded = os.getenv("TEST_FAIL") != task.target.name
        yield task.done(succeeded, succeeded)


ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      Thing:
        derived_from: tosca:Root
        attributes: {name: {type: string, default: ""}}
        requirements:
          - host: {node: tosca:Root, relationship: tosca.relationships.HostedOn, occurrences: [0, 1]}
        interfaces: {Standard: {operations: {configure: {implementation: SetsName}}}}
    topology_template:
      node_templates:
        server: {type: Thing}
        blocked: {type: Thing, requirements: [{host: server}]}
"""


def test_a_blocked_task_isnt_recorded_as_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(ENSEMBLE)

    def deploy() -> Tuple[Job, int]:
        manifest = LocalEnv(
            str(ensemble), homePath="", overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True)
        ).get_manifest()
        job = Runner(manifest).run(JobOptions(skip_local_install=True))
        assert job and not job.unexpectedAbort, job and job.unexpectedAbort
        newest = max(tmp_path.joinpath("changes").iterdir(), key=lambda p: p.stat().st_mtime_ns)
        return job, newest.read_text().count("target: :::blocked")

    monkeypatch.setenv("TEST_FAIL", "server")
    job, recorded = deploy()
    (task,) = [t for t in job.workDone.values() if t.target.name == "blocked"]
    assert task.blocked or "could not run" in str(task.result and task.result.result)
    assert not task.modified_target and not recorded
    instance = job.rootResource.find_instance("blocked")
    assert instance and instance.local_status == Status.pending
    assert instance.last_change is None and instance.created is None

    monkeypatch.setenv("TEST_FAIL", "")
    job, recorded = deploy()
    assert job.status == Status.ok, job.summary()
    instance = job.rootResource.find_instance("blocked")
    assert instance and instance.last_change and instance.created
    assert recorded == 1
