"""A render error that no task in the job can fix fails the job before any task runs."""

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from unfurl.__main__ import cli

ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      Shell:
        derived_from: tosca:Root
        properties:
          command: {type: string}
          password: {type: string}
        attributes: {value: {type: string}}
        interfaces:
          Standard:
            operations:
              configure:
                implementation: {className: unfurl.configurators.shell.ShellConfigurator}
                inputs:
                  command: {eval: {concat: [{eval: .::command}, " ", {eval: .::password}]}}
                  shell: true
                  resultTemplate:
                    attributes: %s
    topology_template:
      node_templates:
        first: {type: Shell, properties: {command: "echo", password: "first-pw"}}
        second: {type: Shell, properties: {command: "echo", password: %s}}
"""

NULL_PASSWORD = 'Property "password" on "second" cannot be null.'


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("UNFURL_HOME", "")
    for name in ("UNFURL_EVENTS", "UNFURL_APPROVE", "TEST_UNSET_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "unfurl.yaml").write_text(
        """apiVersion: unfurl/v1.0.0
kind: Project
ensembles:
  - file: ensemble.yaml
environments:
  defaults:
    secrets:
      attributes:
        other_secret: hush
"""
    )
    return tmp_path


def run(
    project: Path,
    command: str,
    password: str,
    result_attributes: str = "{value: '{{ stdout | trim }}'}",
) -> Any:
    (project / "ensemble.yaml").write_text(ENSEMBLE % (result_attributes, password))
    options = ["--skip-local-install", "--events", "events.jsonl", "ensemble.yaml"]
    if command == "deploy":
        options = ["--approve", "--dirty=ok", *options]
    return CliRunner().invoke(cli, [command, *options])


def events(project: Path) -> List[Dict[str, Any]]:
    return [json.loads(line) for line in (project / "events.jsonl").read_text().splitlines()]


def planned(project: Path, instance: str) -> Dict[str, Any]:
    (event,) = [e for e in events(project) if e["event"] == "planned"]
    (node,) = [n for n in event["plan"] if n["instance"] == instance]
    ((task,),) = [group["sequence"] for group in node["plan"]]
    return task


def test_a_missing_secret_fails_the_plan(project: Path) -> None:
    result = run(project, "plan", "{eval: {secret: gateway_password}}")
    assert "Plan has errors: 1 task(s)" in result.output, result.output
    assert f"second: Validation failure" in result.output
    assert NULL_PASSWORD in result.output
    (failed,) = [e for e in events(project) if e["event"] == "render_failed"]
    assert failed["instance"] == "second" and failed["operation"] == "configure"
    assert any(NULL_PASSWORD in error for error in failed["errors"])
    task = planned(project, "second")
    assert task["render_failed"] is True
    assert any(NULL_PASSWORD in error for error in task["errors"])
    assert "errors" not in planned(project, "first")


def test_a_missing_secret_stops_the_deploy_before_any_task_runs(project: Path) -> None:
    result = run(project, "deploy", "{eval: {secret: gateway_password}}")
    assert "No tasks ran" in result.output, result.output
    assert not [e for e in events(project) if e["event"] == "started"]
    assert events(project)[-1]["outcome"] == "aborted"


def test_a_value_another_task_sets_is_waited_for(project: Path) -> None:
    result = run(project, "deploy", '{eval: "::first::value"}')
    assert result.exit_code == 0, result.output
    names = [(e["event"], e.get("instance")) for e in events(project)]
    assert ("render_failed", "second") not in names
    assert names.index(("finished", "first")) < names.index(("started", "second"))
    job = events(project)[-1]["job"]
    assert job["ok"] == 2 and job["error"] == 0


def test_an_attribute_another_task_creates_is_waited_for(project: Path) -> None:
    """``created`` isn't declared, so it doesn't exist until the first task sets it."""
    result = run(
        project,
        "deploy",
        '{eval: "::first::created"}',
        result_attributes="{value: '{{ stdout | trim }}', created: '{{ stdout | trim }}'}",
    )
    assert result.exit_code == 0, result.output
    names = [(e["event"], e.get("instance")) for e in events(project)]
    assert ("render_failed", "second") not in names
    assert names.index(("finished", "first")) < names.index(("started", "second"))
    assert events(project)[-1]["job"]["ok"] == 2


def test_an_environment_variable_is_waited_for(project: Path) -> None:
    """A task may set the variable, so the task waits and ends blocked, with the reason."""
    result = run(project, "deploy", "{eval: {get_env: TEST_UNSET_PASSWORD}}")
    assert result.exit_code == 0, result.output
    names = [(e["event"], e.get("instance")) for e in events(project)]
    assert ("render_failed", "second") not in names and ("started", "first") in names
    (waiting,) = [e for e in events(project) if e["event"] == "waiting"]
    assert waiting["instance"] == "second"
    assert any(NULL_PASSWORD in error for error in waiting["errors"])
    (finished,) = [
        e for e in events(project) if e["event"] == "finished" and e["instance"] == "second"
    ]
    assert NULL_PASSWORD in finished["task"]["error"]


def test_the_plan_says_why_a_task_waits(project: Path) -> None:
    result = run(project, "plan", "{eval: {get_env: TEST_UNSET_PASSWORD}}")
    assert "Plan has errors" not in result.output
    (log,) = (project / "planned").glob("*.log")
    text = log.read_text()
    assert "(can't render yet: Validation failure" in text and NULL_PASSWORD in text
    assert "render deferred due to errors" not in text
