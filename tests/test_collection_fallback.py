"""Ansible collections install from their fallback sources if Galaxy can't provide them."""

import json
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Iterator, List

import pytest
from tosca import global_state

import unfurl
from unfurl.job import JobOptions, Runner
from unfurl.tosca_plugins import artifacts
from unfurl.util import API_VERSION
from unfurl.yamlloader import yaml
from unfurl.yamlmanifest import YamlManifest

ARTIFACTS = Path(unfurl.__file__).parent / "tosca_plugins" / "artifacts.yaml"

ENSEMBLE = """
apiVersion: %s
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: tosca_plugins/artifacts.yaml
    topology_template:
      node_templates:
        test:
          type: unfurl.nodes.Generic
          artifacts:
            testing.main:
              type: artifact.AnsibleCollection
              file: testing.main
              properties:
                version: "%s"
                fallback: %s
          interfaces:
            Standard:
              operations:
                configure:
                  implementation:
                    className: Template
                    dependencies:
                      - testing.main
                  inputs:
                    done:
                      status: ok
"""


@pytest.fixture
def galaxy_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[List[str]]:
    """The requests that a Galaxy that is down gets, with no collections installed."""
    requests: List[str] = []

    class Down(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            self.send_error(503)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Down)
    Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv(
        "ANSIBLE_GALAXY_SERVER", f"http://127.0.0.1:{server.server_port}"
    )
    monkeypatch.setenv(
        "ANSIBLE_GALAXY_IGNORE", "1"
    )  # don't load the system's certificates
    monkeypatch.setenv("ANSIBLE_HOME", str(tmp_path / "ansible"))
    monkeypatch.setenv("ANSIBLE_COLLECTIONS_PATH", str(tmp_path / "collections"))
    monkeypatch.chdir(tmp_path)
    yield requests
    server.shutdown()
    server.server_close()


def _collection(folder: Path, name: str, dependencies: str = "{}") -> str:
    """Create a git repository with version 1.0.0 of a collection, and return its source."""
    folder.mkdir(parents=True)
    (folder / "galaxy.yml").write_text(
        f"namespace: testing\nname: {name}\nversion: 1.0.0\nreadme: README.md\n"
        f"authors: [x]\ndependencies: {dependencies}\n"
    )
    (folder / "README.md").write_text("x")
    git = ["git", "-c", "user.name=x", "-c", "user.email=x@example.com"]
    for args in (["init"], ["add", "."], ["commit", "-m", "x"], ["tag", "v1.0.0"]):
        subprocess.run([*git, *args], cwd=folder, check=True, capture_output=True)
    return f"git+file://{folder},v1.0.0"


def _installed(tmp_path: Path) -> List[str]:
    manifests = (tmp_path / "collections" / "ansible_collections").glob(
        "testing/*/MANIFEST.json"
    )
    return sorted(manifest.parent.name for manifest in manifests)


@pytest.mark.parametrize("version", ["==1.0.0", ">=1.0.0"])
def test_fallback_if_galaxy_is_down(
    tmp_path: Path, galaxy_requests: List[str], version: str
) -> None:
    sources = [
        _collection(
            tmp_path / "a repo" / "main", "main", "{testing.needed: '>=1.0.0'}"
        ),
        _collection(tmp_path / "a repo" / "needed", "needed"),
    ]
    manifest = YamlManifest(ENSEMBLE % (API_VERSION, version, json.dumps(sources)))
    job = Runner(manifest).run(JobOptions(skip_save=True, out=None))
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    assert job.json_summary()["job"]["ok"] == 1, job.summary()
    assert galaxy_requests  # it was tried first
    assert _installed(tmp_path) == ["main", "needed"]


@pytest.mark.parametrize("missing", ["everything", "a dependency"])
def test_incomplete_fallback(
    tmp_path: Path, galaxy_requests: List[str], missing: str
) -> None:
    sources = []
    if missing == "a dependency":
        sources.append(
            _collection(tmp_path / "main", "main", "{testing.needed: '>=1.0.0'}")
        )
    manifest = YamlManifest(ENSEMBLE % (API_VERSION, "==1.0.0", json.dumps(sources)))
    job = Runner(manifest).run(JobOptions(skip_save=True, out=None))
    assert job.json_summary()["job"]["ok"] == 0, job.summary()
    assert galaxy_requests and not _installed(tmp_path)


def test_builtin_collections(monkeypatch: pytest.MonkeyPatch) -> None:
    # in "parse" mode, attributes are expressions
    monkeypatch.setattr(global_state, "mode", "yaml")
    with open(ARTIFACTS) as f:
        tpl = yaml.load(f)
    node = tpl["topology_template"]["node_templates"]["configurator-artifacts"]
    count = 0
    for name, artifact in node["artifacts"].items():
        if artifact["type"] != "artifact.AnsibleCollection":
            continue
        count += 1
        properties = artifact["properties"]
        repository, tag = properties["fallback"][0].split(",")
        assert repository.endswith(f"/{artifact['file']}.git")
        assert "==" + tag.lstrip("v") == properties["version"]
        # artifacts.py mirrors artifacts.yaml by hand
        mirror = getattr(artifacts.configurator_artifacts, name.replace(".", "_"))
        assert mirror.version == properties["version"]
        assert mirror.fallback == properties["fallback"]
    assert count == 3
    create = tpl["artifact_types"]["artifact.AnsibleCollection"]["interfaces"][
        "Standard"
    ]["create"]
    cmd = artifacts.artifact_AnsibleCollection("c", file="a.b").create()._inputs["cmd"]
    assert getattr(cmd, "expr", cmd) == create["inputs"]["cmd"]
