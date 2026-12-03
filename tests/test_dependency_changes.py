"""Whether a waiting task's dependencies have changed decides when it runs."""

from typing import Any, Dict, List, Tuple

import pytest

from unfurl.configurator import Configurator, TaskView
from unfurl.job import Job, JobOptions, Runner
from unfurl.support import AttributeManager, Status
from unfurl.yamlloader import make_yaml
from unfurl.yamlmanifest import YamlManifest


class CopiesInputConfigurator(Configurator):
    def render(self, task: TaskView):
        return task.inputs["value"]  # so the task waits for what its input reads

    def run(self, task: TaskView):
        task.target.attributes["value"] = task.rendered
        yield task.done(True, True)


ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      Copies:
        derived_from: tosca:Root
        properties:
          from: {type: string}
        attributes:
          value: {type: any}
        interfaces:
          Standard:
            operations:
              configure:
                implementation: CopiesInput
                inputs:
                  value: {eval: .::from}
    topology_template:
      node_templates:
        a:
          type: Copies
          properties: {from: {get_env: TEST_SOURCE}}
        b:
          type: Copies
          properties: {from: {eval: {concat: [{get_env: TEST_SOURCE}, {eval: "::a::value"}]}}}
        c:
          type: Copies
          properties: {from: {eval: {concat: [{get_env: TEST_SOURCE}, {eval: "::b::value"}]}}}
        d:
          type: Copies
          properties: {from: {eval: {concat: [{get_env: TEST_SOURCE}, {eval: "::c::value"}]}}}
"""


def deploy(ensemble: str) -> Tuple[Job, List[str], Dict[str, Any]]:
    job = Runner(YamlManifest(ensemble)).run(JobOptions())
    assert job and not job.unexpectedAbort, job and job.unexpectedAbort
    assert job.status == Status.ok, job.summary()
    ran = [task.target.name for task in job.workDone.values() if task.result]
    values = {}
    for name in "abcd":
        instance = job.rootResource.find_instance(name)
        assert instance
        values[name] = instance.attributes["value"]
    return job, ran, values


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("TEST_SOURCE", "1")


@pytest.mark.parametrize(
    "old,new",
    [
        ("x", "y"),
        (0, 1),
        (None, "y"),
        ({"k": 1}, {"k": 2}),
        ([], ["y"]),
        (["x"], ["y"]),
        (["x", "y"], ["x", "z"]),
        (["x", "y"], ["x"]),
    ],
)
def test_a_dependency_has_changed_if_its_value_differs(old: Any, new: Any) -> None:
    job, ran, values = deploy(ENSEMBLE)
    root = job.rootResource
    instance = root.find_instance("a")
    assert instance

    def set_value(value: Any) -> AttributeManager:
        manager = AttributeManager(make_yaml(None))
        root.set_attribute_manager(manager)
        instance._attributes["value"] = value
        return manager

    manager = set_value(old)
    instance.attributes["value"]
    (dependency,) = manager.find_live_dependencies()[instance.key]
    set_value(old)
    assert not dependency.has_changed()
    set_value(new)
    assert dependency.has_changed()


def test_waiting_tasks_run_after_what_they_read_has_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job, ran, values = deploy(ENSEMBLE)
    assert values == dict(a="1", b="11", c="111", d="1111")
    monkeypatch.setenv("TEST_SOURCE", "2")
    job, ran, values = deploy(job.out.getvalue())
    assert ran == ["a", "b", "c", "d"]
    assert values == dict(a="2", b="22", c="222", d="2222")
    assert deploy(job.out.getvalue())[1] == []
