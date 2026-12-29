"""An ensemble at the top of its own repository."""

import os
from typing import Dict

import pytest
import requests
from click.testing import CliRunner, Result
from git import Repo

from tests.server_utils import (
    HOST,
    _terminate_process,
    _wait_for_new_commit,
    deployment,
    server_env,
    set_up_deployment,
)
from unfurl.__main__ import cli
from unfurl.graphql import DeploymentPath
from unfurl.localenv import LocalEnv
from unfurl.to_json import get_deploymentpaths

NO_VAULT = ["--var", "VAULT_PASSWORD", ""]


def _run(*args: str) -> Result:
    result = CliRunner().invoke(cli, ["--home", "", *args])
    assert result.exit_code == 0, result.output
    return result


def _deployment_paths(path: str) -> Dict[str, DeploymentPath]:
    project = LocalEnv(path, "", can_be_empty=True).project
    assert project
    return get_deploymentpaths(project)


@pytest.mark.parametrize(
    "target,name", [("second", "ensemble.yaml"), ("second/other.yaml", "other.yaml")]
)
def test_a_clone_of_an_ensemble_repository_lists_its_ensemble(
    target: str, name: str
) -> None:
    with CliRunner().isolated_filesystem():
        _run("init", *NO_VAULT, "main")
        os.chdir("main")
        _run("clone", *NO_VAULT, ".", target)
        assert not Repo("second").is_dirty(untracked_files=True)
        # not in the main project: a clone of it doesn't have the ensemble
        assert list(_deployment_paths(".")) == []

        os.chdir("..")
        Repo.clone_from("main/second", "alone")
        assert list(_deployment_paths("alone")) == [name]
        manifest_path = LocalEnv("alone", "").manifestPath
        assert manifest_path and os.path.basename(manifest_path) == name


@pytest.mark.parametrize("env", server_env)
@pytest.mark.parametrize("name", ["ensemble.yaml", "other.yaml"])
def test_the_server_lists_exports_and_saves_a_top_level_ensemble(
    env: str, name: str
) -> None:
    runner = CliRunner()
    with runner.isolated_filesystem():
        p = None
        try:
            p, port, _ = set_up_deployment(runner, None, server_env=env, name=name)
            repo = Repo("remote")
            with open(f"remote/{name}", "w") as f:
                f.write(deployment.format("initial"))
            if name != "ensemble.yaml":
                with open("remote/unfurl.yaml", "a") as f:
                    f.write(f"\nensembles:\n  - file: {name}\n")
            repo.git.add(".")
            repo.git.commit("-m", "Add ensemble")
            repo.git.push("origin", repo.active_branch.name)
            base = f"http://{HOST}:{port}"
            branch = repo.active_branch.name
            params = dict(auth_project="remote", branch=branch)

            res = requests.get(
                f"{base}/export",
                params=dict(params, format="environments", include_all_deployments="1"),
            )
            assert res.status_code == 200, res.text
            assert list(res.json()["DeploymentPath"]) == [name]
            (exported,) = res.json()["deployments"]
            assert "container_service" in exported["ResourceTemplate"]
            # the GUI finds a deployment's path by its name
            assert list(exported["Deployment"]) == [name]

            commit = repo.head.commit.hexsha
            title = {
                "name": "container_service",
                "__typename": "ResourceTemplate",
                "title": "changed",
            }
            body = dict(branch=branch, latest_commit=commit, patch=[title])
            res = requests.post(
                f"{base}/update_ensemble",
                params=dict(auth_project="remote"),
                json=dict(body, deployment_path="ensemble/ensemble.yaml"),
            )
            if "rust" not in env:  # the Rust server answers before the save runs
                assert res.status_code == 400, res.text
                assert "in its own repository" in res.json()["message"]
            res = requests.post(
                f"{base}/update_ensemble",
                params=dict(auth_project="remote"),
                json=dict(body, deployment_path=name),
            )
            assert res.status_code == 200, res.text
            _wait_for_new_commit("remote.git", commit)
            assert "changed" in Repo("remote.git").git.show(f"HEAD:{name}")
        finally:
            if p:
                _terminate_process(p)


def test_updating_a_top_level_deployment_registers_its_file() -> None:
    from unfurl.server.endpoints import update_deployment

    with CliRunner().isolated_filesystem():
        _run("init", "--empty", *NO_VAULT, "alone")
        with open("alone/ensemble.yaml", "w") as f:
            f.write(deployment.format("initial"))
        project = LocalEnv("alone", "").project
        assert project
        update_deployment(
            project, "ensemble.yaml", dict(incremental_deploy=True), False
        )
        (path,) = get_deploymentpaths(project).values()
        assert path["name"] == "ensemble.yaml"
        assert path["incremental_deploy"]
