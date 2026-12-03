"""A plan names the inputs and attributes that changed since an operation last ran."""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from click.testing import CliRunner

from unfurl.__main__ import cli

ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      Shell:
        derived_from: tosca:Root
        properties:
          one: {type: string, default: {get_env: [TEST_ONE, x]}}
          two: {type: string, default: {get_env: [TEST_TWO, x]}}
        interfaces:
          Standard:
            operations:
              configure:
                implementation: {className: unfurl.configurators.shell.ShellConfigurator}
                inputs:
                  command: {concat: ["echo ", {eval: .::one}]}
                  shell: true
                  arguments: {eval: .::two}
    topology_template:
      node_templates:
        n: {type: Shell}
"""


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("UNFURL_EVENTS", "UNFURL_APPROVE", "TEST_ONE", "TEST_TWO"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    (tmp_path / "ensemble.yaml").write_text(ENSEMBLE)
    assert run("deploy", "--approve", "--dirty=ok").exit_code == 0
    return tmp_path


def run(*args: str) -> Any:
    return CliRunner().invoke(cli, [*args, "--skip-local-install", "ensemble.yaml"])


def plan_text(project: Path) -> str:
    result = run("plan")
    assert result.exit_code == 0, result.output
    log = max((project / "planned").glob("*.log"), key=lambda path: path.stat().st_mtime_ns)
    return log.read_text()


def changed_keys(project: Path) -> Optional[List[str]]:
    """What the plan says in its JSON, checked against its text and the events."""
    result = run("plan", "--output", "json", "--events", "events.jsonl")
    assert result.exit_code == 0, result.output
    events = [json.loads(line) for line in (project / "events.jsonl").read_text().splitlines()]
    (planned,) = [e["plan"] for e in events if e["event"] == "planned"]

    def tasks(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        found = []
        for item in items:
            found += [item] if "task_id" in item else []
            found += tasks(item.get("plan") or item.get("sequence") or [])
        return found

    plans = tasks(planned)
    keys: Optional[List[str]] = plans[0].get("changed_keys") if plans else None
    text = plan_text(project)
    assert (f"changed: {', '.join(keys)}" in text) if keys else ("   changed:" not in text)
    return keys


def test_nothing_changed(project: Path) -> None:
    assert changed_keys(project) is None


def test_changed_inputs(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_ONE", "y")
    keys = changed_keys(project)
    assert keys and "command" in keys and ":::n::one" in keys
    assert not any("two" in key or key in ("shell", "arguments") for key in keys)


def test_the_record(project: Path) -> None:
    (line,) = [l for l in (project / "jobs.tsv").read_text().splitlines() if ":::n" in l]
    fields = dict(f.split("=", 1) for f in line.split("\t") if "=" in f)
    parts = fields["digestParts"].split(",")
    assert len(parts) == len(fields["digestKeys"].split(","))
    assert all(len(part) == 6 for part in parts)


def test_a_record_without_the_digests(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = project / "jobs.tsv"
    fields = [l.split("\t") for l in log.read_text().splitlines()]
    log.write_text(
        "\n".join("\t".join(f for f in l if not f.startswith("digestParts")) for l in fields) + "\n"
    )
    monkeypatch.setenv("TEST_ONE", "y")
    assert changed_keys(project) is None
    assert "reason: reconfigure" in plan_text(project)


def edit(project: Path, old: str, new: str) -> None:
    """Change the template and keep the saved status."""
    path = project / "ensemble.yaml"
    text = path.read_text()
    assert text.count(old) == 1
    path.write_text(text.replace(old, new))


def test_a_removed_input(project: Path) -> None:
    edit(project, "shell: true\n", "shell: true\n                  keeplines: true\n")
    assert run("deploy", "--approve", "--dirty=ok", "--force").exit_code == 0
    assert changed_keys(project) is None
    edit(project, "                  keeplines: true\n", "")
    assert changed_keys(project) == ["keeplines"]
