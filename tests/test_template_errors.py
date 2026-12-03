"""A template error that no other task can fix is an error, whatever the property's type."""

from pathlib import Path
from typing import List

import pytest
from click.testing import CliRunner

from unfurl.__main__ import cli
from unfurl.job import JobOptions, Runner
from unfurl.support import Status
from unfurl.yamlmanifest import YamlManifest

ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      Source:
        derived_from: tosca:Root
        attributes: {value: {type: %(type)s}}
        interfaces:
          Standard:
            operations:
              configure:
                implementation: Template
                inputs:
                  run: ok
                  done: {status: ok}
                  resultTemplate: {attributes: {value: {a: 1}}}
      App:
        derived_from: tosca:Root
        properties:
          values: {type: %(type)s, default: {eval: {template: "%(template)s"}}}
        interfaces:
          Standard:
            operations:
              configure:
                implementation: Template
                inputs:
                  run: {eval: .::values}
                  done: {status: ok}
    topology_template:
      node_templates:
        app: {type: App}
        source: {type: Source}
"""
BROKEN = "{{ [1] + 'a' }}"
READS_SOURCE = "{{ {'b': '::source::value' | eval | combine({})} }}"


def render(type: str, template: str) -> List[List[str]]:
    manifest = YamlManifest(ENSEMBLE % dict(type=type, template=template))
    requests = Runner(manifest).static_plan(JobOptions(skip_save=True)).render()
    return [[r.target.name for r in group] for group in requests]


@pytest.mark.parametrize("type", ["any", "map", "string"])
def test_a_broken_template_is_an_error(type: str) -> None:
    ready, not_ready, errors = render(type, BROKEN)
    assert errors == ["app"] and not_ready == []


def test_a_template_waits_for_the_task_it_reads_from() -> None:
    ready, not_ready, errors = render("map", READS_SOURCE)
    assert (ready, not_ready, errors) == (["source"], ["app"], [])
    manifest = YamlManifest(ENSEMBLE % dict(type="map", template=READS_SOURCE))
    job = Runner(manifest).run(JobOptions(skip_save=True))
    assert job and job.status == Status.ok, job and job.summary()


@pytest.mark.parametrize("command", [["plan"], ["deploy", "--approve", "--dirty=ok"]])
def test_the_exit_code(command: List[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    (tmp_path / "ensemble.yaml").write_text(ENSEMBLE % dict(type="map", template=BROKEN))
    args = ["--skip-local-install", "--jobexitcode", "abort", "ensemble.yaml"]
    result = CliRunner().invoke(cli, [*command, *args])
    assert result.exit_code == 64, result.output
