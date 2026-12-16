"""An export of every deployment gives each one its own environment."""

import subprocess
from pathlib import Path

import pytest
from cachelib import SimpleCache

from unfurl.server import serve as server

PROJECT = """apiVersion: unfurl/v1.0.0
kind: Project
environments:
  defaults: {{}}
  first:
    connections:
      primary_provider:
        type: unfurl.relationships.ConnectsTo.ComputeMachines
  second:
    connections:
      primary_provider:
        type: unfurl.relationships.ConnectsTo.ComputeMachines
ensembles:
{ensembles}
"""

ENSEMBLE = """apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template: {}
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(remote: Path, deployments: list[str]) -> str:
    entries = []
    for folder in deployments:
        (remote / folder).mkdir(parents=True, exist_ok=True)
        (remote / folder / "ensemble.yaml").write_text(ENSEMBLE)
        entries.append(
            f"- file: {folder}/ensemble.yaml\n  environment: {folder.split('/')[1]}"
        )
    (remote / "unfurl.yaml").write_text(PROJECT.format(ensembles="\n".join(entries)))
    _git(remote, "add", ".")
    _git(remote, "commit", "-q", "-m", f"{len(deployments)} deployments")
    return _git(remote, "rev-parse", "HEAD")


@pytest.fixture
def served(monkeypatch, tmp_path):
    cache = SimpleCache()
    monkeypatch.setattr(server, "get_cache", lambda: cache)
    monkeypatch.setattr(server, "_cache", cache)
    monkeypatch.setattr(server, "clear_cache", lambda cache, prefix: [])
    monkeypatch.setitem(
        server.app.config, "UNFURL_CLONE_ROOT", str(tmp_path / "clones")
    )
    monkeypatch.setitem(server.app.config, "UNFURL_CLOUD_SERVER", str(tmp_path) + "/")
    monkeypatch.setitem(server.app.config, "UNFURL_OPTIONS", {})
    monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_PROJECTS", {})
    monkeypatch.setitem(server.app.config, "UNFURL_GUI_MODE", None)
    monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_CLOUDMAP_URL", None)
    monkeypatch.setitem(server.app.config, "CACHE_DEFAULT_PULL_TIMEOUT", 120)
    monkeypatch.setitem(server.app.config, "CACHE_DEFAULT_REMOTE_TAGS_TIMEOUT", 300)
    monkeypatch.setitem(server.app.config, "CACHE_CONTROL_SERVE_STALE", 0)
    monkeypatch.delenv("UNFURL_SERVE_PATH", raising=False)
    remote = tmp_path / "proj.git"
    remote.mkdir()
    _git(remote, "init", "-q", "-b", "main")
    return remote, cache


def test_every_deployment_in_an_export_keeps_its_environment(served) -> None:
    """A deployment added after another deployment's LocalEnv was cached
    still gets its own environment in the export of every deployment."""
    remote, cache = served
    client = server.app.test_client()

    def export(commit: str, **params: str) -> dict:
        res = client.get(
            "/export",
            query_string=dict(
                auth_project="proj",
                branch="main",
                latest_commit=commit,
                format="environments",
                **params,
            ),
        )
        assert res.status_code == 200, res.get_data(as_text=True)
        return res.get_json()

    first = _commit(remote, ["environments/first/a"])
    export(first)
    # the environments export is cached, so the loop loads "a"'s own LocalEnv
    export(first, include_all_deployments="1")

    second = _commit(remote, ["environments/first/a", "environments/second/b"])
    export(second)
    # as a change to a package the deployments import does
    for key in [k for k in cache._cache if k.endswith(":deployment")]:
        del cache._cache[key]
    deployments = export(second, include_all_deployments="1")["deployments"]

    providers = {
        next(iter(d["Deployment"])): d["DeploymentEnvironment"]["primary_provider"][
            "name"
        ]
        for d in deployments
    }
    assert providers == {"a": "primary_provider", "b": "primary_provider"}, providers
