"""The connections of a deployed resource in the JSON export."""

from pathlib import Path

import pytest
from git import Repo

from unfurl.job import JobOptions, Runner
from unfurl.localenv import LocalEnv
from unfurl.support import Status
from unfurl.to_json import to_deployment
from unfurl.yamlmanifest import YamlManifest

ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    tosca_definitions_version: tosca_simple_unfurl_1_0_0
    node_types:
      Plugin:
        derived_from: tosca.nodes.Root
        interfaces:
          Standard:
            operations:
              configure: echo plugin
      Site:
        derived_from: tosca.nodes.Root
        requirements:
          - main:
              node: Plugin
          - plugin:
              node: Plugin
              occurrences: [0, UNBOUNDED]
        interfaces:
          Standard:
            operations:
              configure: echo site
    topology_template:
      node_templates:
        site:
          type: Site
          requirements:
            - main: cache
            - plugin: seo
            - plugin: forms
        cache: {type: Plugin}
        seo: {type: Plugin}
        forms: {type: Plugin}
"""


def test_every_match_of_a_requirement_is_exported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    Repo.init(tmp_path).index.commit("initial")
    (tmp_path / "unfurl.yaml").write_text("apiVersion: unfurl/v1.0.0\nkind: Project\n")
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(ENSEMBLE)
    job = Runner(YamlManifest(localEnv=LocalEnv(str(ensemble)))).run(
        JobOptions(startTime=1)
    )
    assert job and job.status == Status.ok, job and job.summary()

    exported = to_deployment(LocalEnv(str(ensemble)))
    connections = exported["Resource"]["site"]["connections"]
    assert [(c["name"], c["match"], c["target"]) for c in connections] == [
        ("main", "cache", "cache"),
        ("plugin", "seo", "seo"),
        ("plugin", "forms", "forms"),
    ]
    dependencies = exported["ResourceTemplate"]["site"]["dependencies"]
    assert not any("target" in d for d in dependencies)
