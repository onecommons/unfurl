"""A task that looks unchanged waits if it read an attribute that another task in the job may still change."""

import io
import logging
import re
from typing import Any, Dict, List, Tuple

import pytest

from unfurl.configurator import Configurator, TaskView
from unfurl.job import Job, JobOptions, Runner
from unfurl.support import Status
from unfurl.yamlloader import make_yaml
from unfurl.yamlmanifest import YamlManifest


class SetsValueConfigurator(Configurator):
    """Sets its target's "value" from its input."""

    def render(self, task: TaskView):
        return task.inputs.get("value")  # so the task waits for what its input reads

    def run(self, task: TaskView):
        if task.inputs.get("fail"):
            yield task.done(False, status=Status.error)
            return
        task.target.attributes["value"] = task.inputs["value"]
        yield task.done(True, True)


NODE = """
        %s:
          type: Sets
          properties: {from: %s}
"""
ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      Sets:
        derived_from: tosca:Root
        properties:
          from: {type: string}
        attributes:
          value: {type: string}
        interfaces:
          Standard:
            operations:
              configure:
                implementation: SetsValue
                inputs:
                  value: {eval: .::from}
                  fail: {eval: {if: {eq: [{get_env: TEST_FAIL}, {eval: .name}]}, then: true, else: false}}
    topology_template:
      node_templates:%s
"""
SOURCE = "{get_env: TEST_SOURCE}"


def template(*nodes: Tuple[str, str]) -> str:
    return ENSEMBLE % "".join(
        NODE % (name, "{eval: '::%s::value'}" % source if source != SOURCE else source)
        for name, source in nodes
    )


CHAIN = [("a", SOURCE), ("b", "a"), ("c", "b")]


def deploy(ensemble: str, **options: Any) -> Tuple[Job, List[str], Dict[str, Any]]:
    job = Runner(YamlManifest(ensemble)).run(JobOptions(**options))
    assert job and not job.unexpectedAbort, job and job.unexpectedAbort
    ran = [task.target.name for task in job.workDone.values() if task.result]
    values = {
        name: job.rootResource.find_instance(name).attributes["value"]  # type: ignore
        for name in "abc"
        if job.rootResource.find_instance(name)
    }
    return job, ran, values


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("TEST_SOURCE", "one")
    monkeypatch.setenv("TEST_FAIL", "")


@pytest.mark.parametrize("order", ["abc", "cba"])
def test_a_change_reaches_its_dependents_in_one_job(
    monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    job, ran, values = deploy(template(*CHAIN))
    assert job.status == Status.ok, job.summary()
    assert values == dict(a="one", b="one", c="one")
    doc = make_yaml(None).load(job.out.getvalue())
    topology = doc["spec"]["service_template"]["topology_template"]
    topology["node_templates"] = {name: topology["node_templates"][name] for name in order}
    out = io.StringIO()
    make_yaml(None).dump(doc, out)
    saved = out.getvalue()
    assert deploy(saved)[1] == []

    monkeypatch.setenv("TEST_SOURCE", "two")
    job, ran, values = deploy(saved)
    assert job.status == Status.ok, job.summary()
    assert ran == ["a", "b", "c"]
    assert values == dict(a="two", b="two", c="two")
    assert deploy(job.out.getvalue())[1] == []


def test_a_task_that_runs_without_changing_anything_doesnt_run_its_dependents() -> None:
    job, ran, values = deploy(template(*CHAIN))
    manifest = YamlManifest(job.out.getvalue())
    root = manifest.get_root_resource()
    assert root
    a = root.find_instance("a")
    assert a
    a.local_status = Status.error  # so it's repaired
    job = Runner(manifest).run(JobOptions())
    assert job and not job.unexpectedAbort, job and job.unexpectedAbort
    assert [t.target.name for t in job.workDone.values() if t.result] == ["a"]
    assert job.status == Status.ok, job.summary()


def test_the_plan_says_a_dependent_may_run(monkeypatch: pytest.MonkeyPatch) -> None:
    job, ran, values = deploy(template(*CHAIN))
    saved = job.out.getvalue()

    def plan() -> str:
        planned = Runner(YamlManifest(saved)).static_plan(JobOptions(skip_save=True))
        ready, not_ready, errors = planned.render()
        assert not errors
        return planned._plan_summary(ready + not_ready, [])[0]

    assert "Nothing to do" in plan()
    monkeypatch.setenv("TEST_SOURCE", "two")
    text = plan()
    assert text.count("operation configure") == 3
    assert text.count("(may run after a:") == 1
    assert text.count("(may run after b:") == 1


def test_the_log_says_a_dependent_is_checked_again(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    saved = deploy(template(*CHAIN))[0].out.getvalue()
    monkeypatch.setenv("TEST_SOURCE", "two")
    with caplog.at_level(logging.DEBUG, logger="unfurl"):
        deploy(saved)
    assert "Digests matched, no change detected" not in caplog.text
    for name, source in [("b", "a"), ("c", "b")]:
        assert f'"{name}" is unchanged so far; will check again after {source} runs' in caplog.text


def test_a_source_the_plan_doesnt_require_changes_nothing() -> None:
    job, ran, values = deploy(template(*CHAIN))
    doc = make_yaml(None).load(job.out.getvalue())
    # a needs to be reconfigured, but it's ignored
    doc["status"]["instances"]["a"]["priority"] = "ignore"
    doc["status"]["instances"]["a"]["readyState"]["local"] = "error"
    out = io.StringIO()
    make_yaml(None).dump(doc, out)
    planned = Runner(YamlManifest(out.getvalue())).static_plan(JobOptions(skip_save=True))
    ready, not_ready, errors = planned.render()
    assert not errors
    assert "Nothing to do" in planned._plan_summary(ready + not_ready, [])[0]
    assert deploy(out.getvalue())[1] == []


def test_a_failed_task_doesnt_affect_unchanged_dependents(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    job, ran, values = deploy(template(*CHAIN))
    monkeypatch.setenv("TEST_SOURCE", "two")
    monkeypatch.setenv("TEST_FAIL", "a")
    with caplog.at_level(logging.DEBUG, logger="unfurl"):
        job, ran, values = deploy(job.out.getvalue())
    for name, source in [("b", "a"), ("c", "b")]:
        reason = f"no change detected; not checked again because {source} didn't run successfully"
        assert re.search(f"for instance {name} .*: {reason}$", caplog.text, re.M), name
    assert ran == ["a"]
    assert values == dict(a="one", b="one", c="one")
    counts = job.json_summary()["job"]
    assert counts["error"] == 1 and "blocked" not in counts, counts
    skipped = [task.target.name for task in job.workDone.values() if not task.result]
    assert sorted(skipped) == ["b", "c"]
    for name in "bc":
        instance = job.rootResource.find_instance(name)
        assert instance and instance.local_status == Status.ok, name
