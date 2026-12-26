"""An ensemble's status is worked out from its instances."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from unfurl.__main__ import cli
from unfurl.yamlloader import yaml

ENSEMBLE = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        group:  # has no operations of its own
          type: tosca:Root
          requirements: [{dependency: server}]
        server:
          type: tosca:Root
          interfaces:
            Install:
              check:
                implementation: Cmd
                inputs:
                  cmd: test -f server.txt
                  shell: true
                  cwd: PROJECT
                  resultTemplate: "{% if not success %}{readyState: absent}{% endif %}"
            Standard:
              configure: {implementation: Cmd, inputs: {cmd: touch PROJECT/server.txt}}
              delete: {implementation: Cmd, inputs: {cmd: rm PROJECT/server.txt}}
        hosted:
          type: tosca:Root
          requirements: [{host: server}]
          interfaces:
            Standard:
              configure: {implementation: Cmd, inputs: {cmd: "true"}}
              delete: {implementation: Cmd, inputs: {cmd: "true"}}
"""
KEPT = """\
        kept:  # has no delete operation
          type: tosca:Root
          interfaces:
            Standard:
              configure: {implementation: Cmd, inputs: {cmd: "true"}}
"""


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("UNFURL_HOME", "")
    write(tmp_path)
    return tmp_path


def write(project: Path, manifest: str = ENSEMBLE) -> None:
    (project / "ensemble.yaml").write_text(manifest.replace("PROJECT", str(project)))


def run(*args: str) -> str:
    result = CliRunner(mix_stderr=False).invoke(cli, [*args, "ensemble.yaml"])
    assert result.exit_code == 0, result.stderr
    return result.stdout


def status() -> str:
    return json.loads(run("status", "--output=json"))["status"]


def test_status_follows_the_instances(project: Path) -> None:
    assert status() == "unknown"
    run("deploy", "--approve", "--dirty=ok")
    assert status() == "ok"
    saved = yaml.load((project / "ensemble.yaml").read_text())["status"]
    assert "instances" in saved and "readyState" not in saved
    run("undeploy", "--approve", "--dirty=ok")
    assert status() == "absent"
    run("check", "--dirty=ok")
    assert status() == "absent"


def test_an_instance_that_disappeared_is_an_error(project: Path) -> None:
    run("deploy", "--approve", "--dirty=ok")
    (project / "server.txt").unlink()
    run("check", "--dirty=ok")
    assert status() == "error"


def test_a_failed_hosted_instance_is_an_error(project: Path) -> None:
    before, _, after = ENSEMBLE.rpartition(
        'configure: {implementation: Cmd, inputs: {cmd: "true"}}'
    )
    write(project, before + 'configure: {implementation: Cmd, inputs: {cmd: "false"}}' + after)
    run("deploy", "--approve", "--dirty=ok")
    assert status() == "error"


def test_deleted_instances_dont_count_if_others_remain(project: Path) -> None:
    write(project, ENSEMBLE + KEPT)
    run("deploy", "--approve", "--dirty=ok")
    run("undeploy", "--approve", "--dirty=ok")
    assert status() == "ok"
