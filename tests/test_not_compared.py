"""A plan says which sensitive values weren't compared when it skips an unchanged task."""

import os
from typing import Any, List, Tuple

import pytest

from unfurl.configurator import Configurator, TaskView
from unfurl.job import Job, JobOptions, Runner
from unfurl.support import Status
from unfurl.yamlmanifest import YamlManifest


class ReadsInputsConfigurator(Configurator):
    exclude_from_digest = ("excluded",)

    def should_run(self, task: TaskView):
        return not os.getenv("TEST_DECLINE") and super().should_run(task)

    def render(self, task: TaskView):
        return {name: task.inputs[name] for name in task.inputs}

    def run(self, task: TaskView):
        yield task.done(True, True)


ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      Reads:
        derived_from: tosca:Root
        attributes:
          secret_attribute: {type: string, default: s, metadata: {sensitive: true}}
          plain_attribute: {type: string, default: p}
        interfaces:
          Standard:
            operations:
              configure:
                implementation: ReadsInputs
                inputs: %s
    topology_template:
      node_templates:
        app: {type: Reads}
        other: {type: Reads}
"""
PLAIN = "{image: {get_env: TEST_IMAGE}, excluded: {eval: {sensitive: x}}}"
SECRET = (
    "{image: {get_env: TEST_IMAGE}, excluded: {eval: {sensitive: x}},"
    " password: {eval: {sensitive: {get_env: TEST_PASSWORD}}}}"
)


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("TEST_IMAGE", "v1")
    monkeypatch.setenv("TEST_PASSWORD", "topsecret")


def deploy(ensemble: str) -> Tuple[str, List[str]]:
    job = Runner(YamlManifest(ensemble)).run(JobOptions())
    assert job and not job.unexpectedAbort, job and job.unexpectedAbort
    assert job.status == Status.ok, job.summary()
    ran = [task.target.name for task in job.workDone.values() if task.result]
    return job.out.getvalue(), ran


def plan(ensemble: str, **options: Any) -> Tuple[str, Any, Job]:
    job = Runner(YamlManifest(ensemble)).static_plan(JobOptions(skip_save=True, **options))
    ready, not_ready, errors = job.render()
    assert not errors
    return job._plan_summary(ready + not_ready, [])[0], job._json_plan_summary(), job


def test_the_plan_says_what_wasnt_compared(monkeypatch: pytest.MonkeyPatch) -> None:
    saved, ran = deploy(ENSEMBLE % SECRET)
    assert ran == ["app", "other"]
    assert "digestSecretKeys: password" in saved
    assert "topsecret" not in saved.replace("!vault", "")

    monkeypatch.setenv("TEST_PASSWORD", "changed")
    text, json_plan, job = plan(saved)
    assert "Nothing to do." in text
    assert "Sensitive values that weren't compared: 2, in 2 unchanged task(s) (-v lists them)." in text
    items = [item for node in json_plan for item in node["plan"]]
    assert [item["not_compared"] for item in items] == [["password"], ["password"]]

    text, json_plan, job = plan(saved, verbose=1)
    assert "  app:configure: password" in text and "topsecret" not in text

    # a task that runs is compared with nothing
    monkeypatch.setenv("TEST_IMAGE", "v2")
    text, json_plan, job = plan(saved)
    assert "weren't compared" not in text
    assert "not_compared" not in str(json_plan)


def test_the_json_plan_marks_skipped_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rendering skips unchanged tasks; the JSON plan keeps them, marked with why."""
    saved, ran = deploy(ENSEMBLE % PLAIN)
    text, json_plan, job = plan(saved)
    assert text.endswith("Nothing to do.")
    items = {node["instance"]: item for node in json_plan for item in node["plan"]}
    assert {name: item.get("skipped") for name, item in items.items()} == {
        "app": "no change detected",
        "other": "no change detected",
    }

    monkeypatch.setenv("TEST_IMAGE", "v2")
    text, json_plan, job = plan(saved)
    items = {node["instance"]: item for node in json_plan for item in node["plan"]}
    assert "skipped" not in items["app"]


def test_a_sensitive_attribute_of_another_node_is_named() -> None:
    saved, ran = deploy(ENSEMBLE % "{url: {eval: '::other::secret_attribute'}}")
    text, json_plan, job = plan(saved)
    names = {name for node in json_plan for item in node["plan"] for name in item["not_compared"]}
    assert names == {"url", ":::other::secret_attribute"}


def test_nothing_is_added_if_everything_was_compared() -> None:
    saved, ran = deploy(ENSEMBLE % PLAIN)
    assert "digestSecretKeys" not in saved
    text, json_plan, job = plan(saved)
    assert text.endswith("Nothing to do.")
    assert "not_compared" not in str(json_plan)


def test_a_task_skipped_for_another_reason_isnt_mentioned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved, ran = deploy(ENSEMBLE % SECRET)
    monkeypatch.setenv("TEST_DECLINE", "1")
    text, json_plan, job = plan(saved)
    assert text.endswith("Nothing to do.")


def test_a_record_from_before_has_no_names() -> None:
    saved, ran = deploy(ENSEMBLE % SECRET)
    old = "\n".join(line for line in saved.splitlines() if "digestSecretKeys" not in line)
    assert old != saved
    text, json_plan, job = plan(old)
    assert text.endswith("Nothing to do.")
