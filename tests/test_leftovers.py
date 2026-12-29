"""An instance that a job created and whose template was removed from the blueprint."""

import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
from click.testing import CliRunner

from unfurl.__main__ import cli

ENSEMBLE = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    +include: blueprint.yaml
"""
OPERATIONS = """\
      interfaces:
        Standard:
          configure: {implementation: Template, inputs: {done: {status: ok}}}
          stop: {implementation: Template, inputs: {done: {status: pending}}}
          delete: {implementation: Template, inputs: {done: {status: absent}}}
"""
BLUEPRINT = f"""\
tosca_definitions_version: tosca_simple_unfurl_1_0_0
topology_template:
  node_templates:
    base:
      type: tosca:Root
{OPERATIONS}
    host:
      type: tosca:Root
      requirements: [{{host: base}}]
{OPERATIONS}
    other:
      type: tosca:Root
{OPERATIONS}
"""
BLUEPRINT_WITH_TWO_BASES = (
    BLUEPRINT.replace("[{host: base}]", "[{host: base}, {dependency: base2}]")
    + f"""\
    base2:
      type: tosca:Root
{OPERATIONS}
"""
)
SPARE = f"""\
    spare:
      type: tosca:Root
      requirements: [{{host: host}}]
{OPERATIONS}
"""


def run(*args: str) -> Tuple[int, Dict[str, Any], str]:
    result = CliRunner(mix_stderr=False).invoke(cli, ["--home", "", *args, "--output=json"])
    return result.exit_code, json.loads(result.stdout), result.stderr


def job(*args: str) -> Tuple[int, List[str], Dict[str, Any], str]:
    """Run a job and return its exit code, its tasks, its summary and what it printed."""
    code, found, stderr = run(*args, "--approve", "--dirty=ok", "--jobexitcode=error")
    tasks = [f"{task['target']} {task['operation']}" for task in found["tasks"]]
    return code, tasks, found["job"], stderr


def status() -> Tuple[str, Dict[str, str]]:
    root = run("status")[1]

    def walk(node: Dict[str, Any]) -> Dict[str, str]:
        found = {node["name"]: node["status"]} if node.get("missing_template") else {}
        for child in node.get("children", []):
            found.update(walk(child))
        return found

    return root["status"], walk(root)


@pytest.fixture
def leftover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A deployed ensemble whose blueprint lost a node."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("UNFURL_HOME", "")
    blueprint = tmp_path / "blueprint.yaml"
    (tmp_path / "ensemble.yaml").write_text(ENSEMBLE)
    blueprint.write_text(BLUEPRINT + SPARE)
    assert job("deploy")[0] == 0
    assert status() == ("ok", {})
    blueprint.write_text(BLUEPRINT)
    return blueprint


def test_teardown_reports_what_it_cant_delete(leftover: Path) -> None:
    assert status() == ("ok", {"spare": "ok"})
    code, tasks, summary, stderr = job("teardown")
    assert code == 64
    assert tasks == ["other delete"]
    assert summary["not_deleted"] == ["spare", "host", "base"]
    assert "spare: its template is missing" in stderr
    assert "host: spare may still need it" in stderr
    command = f"unfurl teardown --instance spare {Path('ensemble.yaml').resolve()}"
    assert command in stderr
    assert status() == ("ok", {"spare": "ok"})


@pytest.mark.parametrize("reverse", [False, True])
def test_everything_a_kept_host_needs_is_kept(leftover: Path, reverse: bool) -> None:
    blueprint = BLUEPRINT_WITH_TWO_BASES
    if reverse:
        requirements = "[{dependency: base2}, {host: base}]"
        blueprint = blueprint.replace("[{host: base}, {dependency: base2}]", requirements)
        assert requirements in blueprint
    leftover.write_text(blueprint + SPARE)
    assert job("deploy")[0] == 0
    leftover.write_text(blueprint)
    code, tasks, summary, _ = job("teardown")
    assert (code, tasks) == (64, ["other delete"])
    assert sorted(summary["not_deleted"]) == ["base", "base2", "host", "spare"]


def test_prune_refuses_a_template(leftover: Path, caplog: pytest.LogCaptureFixture) -> None:
    result = CliRunner(mix_stderr=False).invoke(
        cli, ["--home", "", "deploy", "--approve", "--dirty=ok", "--prune", "--template=other"]
    )
    assert result.exit_code == 64
    assert "--prune can't be used with --template" in caplog.text


def test_teardown_of_only_the_host_reports_it(leftover: Path) -> None:
    code, tasks, summary, stderr = job("teardown", "--instance", "host")
    assert (code, tasks, summary["not_deleted"]) == (64, [], ["host"])
    assert "--instance spare" in stderr


def test_a_failed_host_is_kept_too(leftover: Path) -> None:
    ensemble = Path("ensemble.yaml")
    text = ensemble.read_text()
    host = text.index("template: host")
    ensemble.write_text(text[:host] + text[host:].replace("local: ok", "local: error", 1))
    assert job("teardown")[1] == ["other delete"]


def test_stop_reaches_the_host(leftover: Path) -> None:
    code, tasks, summary, _ = job("stop")
    assert sorted(tasks) == ["base stop", "host stop", "other stop"]
    assert code == 0 and "not_deleted" not in summary


def test_teardown_after_putting_the_template_back(leftover: Path) -> None:
    leftover.write_text(BLUEPRINT + SPARE)
    assert job("teardown", "--instance", "spare")[:2] == (0, ["spare delete"])
    leftover.write_text(BLUEPRINT)
    assert status() == ("ok", {})
    code, tasks, summary, _ = job("teardown")
    assert code == 0 and "not_deleted" not in summary
    assert sorted(tasks) == ["base delete", "host delete", "other delete"]
    assert status() == ("absent", {})


def test_force_deletes_the_host(leftover: Path) -> None:
    code, tasks, _, _ = job("teardown", "--force")
    assert code == 64 and sorted(tasks) == ["base delete", "host delete", "other delete"]
    assert status() == ("ok", {"spare": "ok"})


def test_prune_reports_what_it_cant_delete(leftover: Path) -> None:
    code, tasks, summary, stderr = job("deploy", "--prune")
    assert code == 64 and summary["not_deleted"] == ["spare"]
    assert "Not deleted" in stderr
    code, tasks, summary, stderr = job("deploy")
    assert code == 0 and "not_deleted" not in summary
    assert "Not deleted" not in stderr


def test_a_filtered_teardown_doesnt_report_the_others(leftover: Path) -> None:
    code, tasks, summary, _ = job("teardown", "--instance", "other")
    assert (code, tasks) == (0, ["other delete"])
    assert "not_deleted" not in summary


@pytest.fixture
def protected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A deployed ensemble with a protected instance."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("UNFURL_HOME", "")
    done = "done: {status: ok}"
    protect = f"{done}, resultTemplate: {{protected: true}}"
    blueprint = tmp_path / "blueprint.yaml"
    (tmp_path / "ensemble.yaml").write_text(ENSEMBLE)
    blueprint.write_text(BLUEPRINT + SPARE.replace(done, protect))
    assert job("deploy")[0] == 0
    return blueprint


KEPT = {"spare": "protected", "host": "needed by spare", "base": "needed by host"}


def test_teardown_reports_what_it_keeps(protected: Path) -> None:
    assert "kept" not in job("deploy")[2]
    code, tasks, summary, stderr = job("teardown", "--events", "events.jsonl")
    assert (code, tasks, summary["kept"]) == (0, ["other delete"], KEPT)
    assert "not_deleted" not in summary
    assert "Kept:" in stderr
    for name, why in KEPT.items():
        assert f"  {name}: {why}" in stderr
    events = {e["event"]: e for e in map(json.loads, Path("events.jsonl").read_text().splitlines())}
    assert events["planned"]["kept"] == events["job_finished"]["job"]["kept"] == KEPT


def test_a_stop_or_filtered_teardown_doesnt_report_kept_instances(protected: Path) -> None:
    assert "kept" not in job("teardown", "--instance", "other")[2]
    assert job("teardown", "--instance", "host")[2]["kept"] == {"host": "needed by spare"}
    assert "kept" not in job("stop")[2]


def test_a_protected_instance_isnt_kept_if_its_host_is_deleted(protected: Path) -> None:
    _, tasks, summary, _ = job("teardown", "--force")
    assert sorted(tasks) == ["base delete", "host delete", "other delete"]
    assert "kept" not in summary


def test_a_protected_directive_is_reported(protected: Path) -> None:
    protected.write_text(
        BLUEPRINT.replace("    other:\n", "    other:\n      directives: [protected]\n") + SPARE
    )
    assert job("teardown", "--instance", "other")[2]["kept"] == {"other": "protected"}
