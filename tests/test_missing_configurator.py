"""Operations that can't be prepared are reported, not left out."""

from pathlib import Path
from typing import Any, List

import pytest
from click import unstyle

from unfurl.support import Status
from unfurl.yamlmanifest import YamlManifest

from . import test_events
from .test_events import read, run
from .test_expect_plan import change

project = test_events.project

ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    artifact_types:
      artifacts.Odd: {derived_from: tosca.artifacts.Root}
    topology_template:
      node_templates:
        broken:
          type: tosca:Root
          artifacts: {odd: {type: artifacts.Odd, file: x}}
          interfaces:
            Standard:
              OPERATION: {implementation: IMPLEMENTATION}
              EXTRA
        web:
          type: tosca:Root
          interfaces:
            Standard:
              configure: {implementation: Cmd, inputs: {cmd: "touch ran"}}
              delete: {implementation: Cmd, inputs: {cmd: "true"}}
"""
MISSING_CLASS = "{className: nosuch_module.Thing}"
IMPLEMENTATIONS = pytest.mark.parametrize(
    "implementation, message",
    [
        (MISSING_CLASS, "could not find configurator class: nosuch_module.Thing"),
        ("odd", "is not associated with a configurator"),
    ],
)


def write(project: Path, operation: str, implementation: str, extra: str = "") -> None:
    text = ENSEMBLE.replace("OPERATION", operation).replace("IMPLEMENTATION", implementation)
    lines = text.replace("EXTRA", extra).splitlines()
    (project / "ensemble.yaml").write_text("\n".join(line for line in lines if line.strip()))


def planned_errors(plan: List[Any], operation: str) -> List[str]:
    """The errors of the ``broken`` node's operation in a JSON plan."""
    (node,) = [item for item in plan if item["instance"] == "broken"]
    tasks = [task for group in node["plan"] for task in group["sequence"]]
    (errors,) = [task["errors"] for task in tasks if task.get("operation") == operation]
    return errors


@IMPLEMENTATIONS
def test_deploy(project: Path, tmp_path: Path, implementation: str, message: str) -> None:
    write(project, "configure", implementation)
    events = tmp_path / "plan.jsonl"
    result = run("plan", "--jobexitcode", "abort", "--events", str(events))
    assert result.exit_code == 64, result.output
    assert "Plan digest" not in result.output
    (planned,) = [e for e in read(events) if e["event"] == "planned"]
    assert message in planned_errors(planned["plan"], "configure")[0]
    result = run("deploy", "--jobexitcode", "error")
    assert result.exit_code == 64, result.output
    assert not list(project.rglob("ran"))


@IMPLEMENTATIONS
def test_teardown(project: Path, tmp_path: Path, implementation: str, message: str) -> None:
    configure = 'configure: {implementation: Cmd, inputs: {cmd: "true"}}'
    write(project, "delete", "Cmd", configure)
    assert run("deploy", "--jobexitcode", "error").exit_code == 0
    change(
        project, "delete: {implementation: Cmd}", f"delete: {{implementation: {implementation}}}"
    )
    events = tmp_path / "plan.jsonl"
    result = run("plan", "--workflow=undeploy", "--jobexitcode=abort", "--events", str(events))
    assert result.exit_code == 64, result.output
    (planned,) = [e for e in read(events) if e["event"] == "planned"]
    assert message in planned_errors(planned["plan"], "delete")[0]
    before = (project / "ensemble.yaml").read_text()
    result = run("undeploy", "--approve", "--dirty=ok", "--jobexitcode=error")
    assert result.exit_code == 64, result.output
    assert (project / "ensemble.yaml").read_text() == before


def test_a_teardown_reports_a_delete_it_cant_render(project: Path) -> None:
    configure = 'configure: {implementation: Cmd, inputs: {cmd: "true"}}'
    write(project, "delete", "Cmd", configure)
    assert run("deploy", "--jobexitcode", "error").exit_code == 0
    broken = "delete: {implementation: Cmd, inputs: {cmd: 'echo {{ nosuch.thing }}'}}"
    change(project, "delete: {implementation: Cmd}", broken)
    result = run("undeploy", "--approve", "--dirty=ok", "--jobexitcode=error")
    assert result.exit_code == 64, result.output
    assert "1 blocked" in unstyle(result.output)
    status = YamlManifest(path=str(project / "ensemble.yaml")).rootResource
    assert status
    found = {i.name: i.local_status for i in status.get_self_and_descendants()}
    assert found["broken"] == Status.ok and found["web"] == Status.absent
