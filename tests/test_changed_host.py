"""A template's host changed after its instance was saved under the old one."""

import io
import os
from typing import Any, List, Optional, Tuple

import pytest

from unfurl.configurator import Configurator, TaskView
from unfurl.job import Job, JobOptions, Runner
from unfurl.support import Status
from unfurl.util import UnfurlError
from unfurl.yamlloader import make_yaml
from unfurl.yamlmanifest import YamlManifest


class RunsConfigurator(Configurator):
    def run(self, task: TaskView):
        failed = os.getenv("TEST_FAIL") == task.target.name
        yield task.done(not failed, not failed, status=Status.error if failed else None)


ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      Thing:
        derived_from: tosca:Root
        requirements:
          - host: {node: tosca:Root, relationship: tosca.relationships.HostedOn, occurrences: [0, 1]}
        interfaces:
          Standard:
            operations:
              configure: {implementation: Runs}
              delete: {implementation: Runs}
    topology_template:
      node_templates:
        old: {type: Thing}
        new: {type: Thing}
        ns:
          type: Thing
          requirements: [{host: %s}]
        child:
          type: Thing
          requirements: [{host: ns}]
"""


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("TEST_FAIL", "")


def run(ensemble: str, **options: Any) -> Tuple[Job, List[str]]:
    job = Runner(YamlManifest(ensemble)).run(JobOptions(**options))
    assert job and not job.unexpectedAbort, job and job.unexpectedAbort
    return job, [task.target.name for task in job.workDone.values() if task.result]


def change_host(saved: str) -> str:
    assert saved.count("host: old") == 1
    return saved.replace("host: old", "host: new")


def parent_of(job: Job, name: str) -> Optional[str]:
    instance = job.rootResource.find_instance(name)
    return instance.parent.name if instance and instance.parent else None


@pytest.fixture
def never_created(monkeypatch: pytest.MonkeyPatch) -> str:
    """old failed, so ns and child are saved under it but were never created."""
    monkeypatch.setenv("TEST_FAIL", "old")
    job, ran = run(ENSEMBLE % "old")
    monkeypatch.setenv("TEST_FAIL", "")
    ns = job.rootResource.find_instance("ns")
    assert ns and ns.local_status == Status.pending and not ns.created
    assert parent_of(job, "ns") == "old"
    return job.out.getvalue()


def test_an_instance_that_was_never_created_moves_to_its_new_host(
    never_created: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TEST_FAIL", "old")  # it doesn't block them anymore
    job, ran = run(change_host(never_created))
    assert {"ns", "child"} <= set(ran)
    assert 'moved "ns" from "old" to "new"' in caplog.text
    assert (parent_of(job, "ns"), parent_of(job, "child")) == ("new", "ns")
    manifest = YamlManifest(job.out.getvalue())
    root = manifest.get_root_resource()
    assert root
    ns = root.find_instance("ns")
    assert ns and ns.parent and ns.parent.name == "new" and ns.local_status == Status.ok


@pytest.mark.parametrize("workflow", ["deploy", "undeploy"])
@pytest.mark.parametrize("force", [False, True])
def test_an_instance_that_was_created_is_refused(workflow: str, force: bool) -> None:
    job, ran = run(ENSEMBLE % "old")
    assert job.status == Status.ok and set(ran) == {"old", "new", "ns", "child"}
    changed = change_host(job.out.getvalue())
    with pytest.raises(UnfurlError, match='"ns" was created on "old", but its template\'s host is now "new".*deletes it and any data'):
        run(changed, workflow=workflow, force=force)
    # unrelated instances can still be selected
    job, ran = run(changed, workflow=workflow, instances=["child"], force=True)
    assert ran == ["child"]


def test_removing_its_entry_creates_it_on_the_new_host() -> None:
    """As the error says."""
    job, ran = run(ENSEMBLE % "old")
    doc = make_yaml(None).load(change_host(job.out.getvalue()))
    del doc["status"]["instances"]["old"]["instances"]["ns"]
    out = io.StringIO()
    make_yaml(None).dump(doc, out)
    job, ran = run(out.getvalue())
    # nothing is deleted, and what was in it is created again too
    assert ran == ["ns", "child"] and job.status == Status.ok
    operations = {task.configSpec.operation for task in job.workDone.values() if task.result}
    assert operations == {"configure"}
    assert (parent_of(job, "ns"), parent_of(job, "child")) == ("new", "ns")


def test_the_host_can_change_after_an_undeploy() -> None:
    job, ran = run(ENSEMBLE % "old")
    job, ran = run(job.out.getvalue(), workflow="undeploy", instances=["ns", "child"])
    assert set(ran) == {"ns", "child"}
    ns = job.rootResource.find_instance("ns")
    assert ns and ns.local_status == Status.absent
    job, ran = run(change_host(job.out.getvalue()))
    assert set(ran) == {"ns", "child"} and job.status == Status.ok
    assert parent_of(job, "ns") == "new"


def test_a_created_child_of_a_pending_instance_is_refused(never_created: str) -> None:
    changed = change_host(never_created)
    manifest = YamlManifest(changed)
    root = manifest.get_root_resource()
    assert root
    child = root.find_instance("child")
    assert child
    child.local_status = Status.ok
    with pytest.raises(UnfurlError, match="was created on"):
        Runner(manifest).run(JobOptions())


def test_an_unchanged_host_is_fine() -> None:
    job, ran = run(ENSEMBLE % "old")
    saved = job.out.getvalue()
    assert run(saved)[1] == []
    assert set(run(saved, workflow="undeploy")[1]) == {"old", "new", "ns", "child"}
