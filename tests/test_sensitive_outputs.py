"""A sensitive operation output isn't written in plain text to the files that are committed."""

from pathlib import Path
from typing import List

import pytest

from unfurl.job import JobOptions, Runner
from unfurl.localenv import LocalEnv
from unfurl.util import sensitive

SECRET = "zq7madeupvalue9x"

PROJECT = """
apiVersion: unfurl/v1.0.0
kind: Project
ensembles:
  - file: ensemble.yaml
"""
VAULT = """
environments:
  defaults:
    secrets:
      vault_secrets: {default: pw}
"""
ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      Shell:
        derived_from: tosca:Root
        attributes:
          saved: {type: any, metadata: {sensitive: true}}
          plain: {type: any}
        interfaces:
          Standard:
            operations:
              configure:
                implementation:
                  primary:
                    type: unfurl.artifacts.ShellExecutable
                    file: dummy.sh
                    contents: |
                      v=$(echo REVERSED | rev);
                      printf '{"token": VALUE, "other": "visible"}' "$v"
                    properties:
                      outputsTemplate: "{{ stdout | from_json }}"
                outputs:
                  token: OUTPUT
                  other: {type: string, mapping: [SELF, plain]}
    topology_template:
      node_templates:
        stack: {type: Shell}
"""


def committed_files(project: Path) -> List[Path]:
    # jobs, planned and local aren't committed, so they can have plain text
    paths = [project / "ensemble.yaml", project / "jobs.tsv"]
    paths += [p for name in ("changes", "active") for p in (project / name).rglob("*")]
    return [path for path in paths if path.is_file()]


@pytest.mark.parametrize("vault", [VAULT, ""], ids=["vault", "no vault"])
@pytest.mark.parametrize(
    "value,output",
    [
        ('"%s"', "{type: string, metadata: {sensitive: true}}"),
        ('{"k": "%s"}', "{type: map, metadata: {sensitive: true}}"),
        ('["%s"]', "{type: list, metadata: {sensitive: true}}"),
        # the task fails but its outputs are saved
        ('"%s"', "{type: integer, metadata: {sensitive: true}}"),
        # only the attribute it's saved as is sensitive
        ('"%s"', "{type: string, mapping: [SELF, saved]}"),
        ('{"k": "%s"}', "{type: map, mapping: saved}"),
    ],
    ids=["string", "map", "list", "invalid", "attribute", "attribute map"],
)
def test_sensitive_outputs_arent_committed_in_plain_text(
    value: str, output: str, vault: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    (tmp_path / "unfurl.yaml").write_text(PROJECT + vault)
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(
        ENSEMBLE.replace("VALUE", value).replace("OUTPUT", output).replace("REVERSED", SECRET[::-1])
    )
    monkeypatch.chdir(tmp_path)
    manifest = LocalEnv(
        str(ensemble), homePath="", overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True)
    ).get_manifest()
    job = Runner(manifest).run(JobOptions(skip_local_install=True))
    assert job and not job.unexpectedAbort, job and job.unexpectedAbort
    (task,) = job.workDone.values()
    assert task.result and task.result.outputs
    assert isinstance(task.result.outputs["token"], sensitive)
    assert not isinstance(task.result.outputs["other"], sensitive)

    (changes,) = [p for p in committed_files(tmp_path) if p.parent.name == "changes"]
    record = changes.read_text()
    assert "other: visible" in record
    assert ("!vault" if vault else "<<REDACTED>>") in record.partition("outputs:")[2]
    found = [str(p) for p in committed_files(tmp_path) if SECRET in p.read_text()]
    assert not found
