"""Writes queued before a deploy job pushed its results."""

import os
from pathlib import Path
from typing import Any, Dict, Iterator

import pytest
import requests
from click.testing import CliRunner
from git import Repo
from unfurl.yamlloader import yaml
from tests.server_utils import (
    HOST,
    RERUN_ON_SERVER_ERROR,
    _dump_server_logs,
    _get_server_params,
    _terminate_process,
    set_up_deployment,
)
from unfurl.server.job_commits import _only_job_output_differs
from tests.utils import run_job_cmd

pytestmark = RERUN_ON_SERVER_ERROR

ENSEMBLE = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
# a comment
spec:
  service_template:
    topology_template:
      node_templates:
        app:
          type: tosca:Root
          properties:
            size: small
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Cmd
                  inputs:
                    cmd: echo "{{ SELF.size }}"
"""

Request = Dict[str, Any]


def env_request(name: str) -> Request:
    return {
        "endpoint": "update_environment",
        "patch": [{"name": name, "__typename": "DeploymentEnvironment"}],
    }


def resize_request(path: str, size: str) -> Request:
    return {
        "endpoint": "update_ensemble",
        "deployment_path": path,
        "patch": [
            {
                "__typename": "ResourceTemplate",
                "name": "app",
                "type": "tosca:Root",
                "directives": [],
                "properties": [{"name": "size", "value": size}],
            }
        ],
    }


def delete_request(path: str) -> Request:
    return {
        "endpoint": "delete_ensemble",
        "patch": [{"__typename": "DeploymentPath", "name": path, "__deleted": True}],
    }


class Project:
    """A server and ``remote``, a clone of the project it serves."""

    def __init__(self, port: int, commit: str) -> None:
        self.url = f"http://{HOST}:{port}"
        self.commit = commit
        self.repo = Repo("remote")
        # a job refuses a relative url
        self.repo.remotes.origin.set_url(os.path.abspath("remote.git"))

    def batch(self, *batch_requests: Request, commit: str = "") -> requests.Response:
        base = {"latest_commit": commit or self.commit, "branch": "main"}
        return requests.post(
            f"{self.url}/batch_patch?auth_project=remote",
            json={**base, "requests": [{**req, **base} for req in batch_requests]},
        )

    def deploy(self, path: str = "ensemble") -> None:
        """Run a job that commits its results, and push them."""
        _, job, summary = run_job_cmd(
            CliRunner(),
            [
                "--home",
                "",
                "deploy",
                "--approve",
                "--force",
                "--commit",
                f"remote/{path}",
            ],
        )
        assert summary["job"]["ok"] == 1, summary
        self.push()

    def edit(self, path: str, old: str, new: str) -> None:
        file = Path("remote", path)
        text = file.read_text()
        assert old in text
        file.write_text(text.replace(old, new, 1))
        self.repo.git.commit("-qam", f"edit {path}")
        self.push()

    def push(self) -> None:
        self.repo.git.push("-q", "../remote.git", "HEAD:main")

    def pull(self) -> None:
        self.repo.git.pull("-q", "../remote.git", "main")

    def server_fetches(self) -> None:
        """Make the server's clone get the latest commit."""
        head = self.repo.head.commit.hexsha
        res = requests.get(
            f"{self.url}/export?format=environments&auth_project=remote"
            f"&branch=main&latest_commit={head}"
        )
        assert res.status_code == 200, res.text
        assert self.server_head() == head

    def assert_clean_at_remote_head(self) -> None:
        """The server's clone has the remote's latest commit and nothing else."""
        assert self.server_head() == self.remote_head()
        assert not self.server_clone().is_dirty(untracked_files=True)
        assert not Path("server/public/remote/main/.git/rebase-merge").exists()

    def server_head(self) -> str:
        return self.server_clone().head.commit.hexsha

    @staticmethod
    def server_clone() -> Repo:
        return Repo("server/public/remote/main")

    @staticmethod
    def remote_head() -> str:
        return Repo("remote.git").heads["main"].commit.hexsha

    @staticmethod
    def load(path: str) -> Dict[str, Any]:
        return yaml.load(Path("remote", path).read_text())


@pytest.fixture
def project(request: pytest.FixtureRequest) -> Iterator[Project]:
    server_env = getattr(request, "param", None)
    runner = CliRunner()
    with runner.isolated_filesystem():
        process, port, _ = set_up_deployment(
            runner, ENSEMBLE, server_env, "job-commits"
        )
        try:
            project = Project(port, "")
            # a second deployment, made by the server
            other = {
                "endpoint": "create_ensemble",
                "patch": [],
                "deployment_path": "deployments/other",
            }
            head = project.remote_head()
            res = project.batch(other, commit=head)
            assert res.status_code == 200, res.text
            project.pull()
            Path("remote/deployments/other/ensemble.yaml").write_text(ENSEMBLE)
            project.repo.git.commit("-qam", "add a template")
            project.push()
            project.server_fetches()
            project.commit = project.remote_head()
            yield project
        finally:
            _dump_server_logs(process, "job-commits")
            if process:
                _terminate_process(process)


@pytest.mark.parametrize("fetched", [False, True])
def test_writes_land_after_a_job(project: Project, fetched: bool) -> None:
    project.deploy()
    project.server_fetches()
    project.commit = project.remote_head()
    project.deploy()
    project.deploy("deployments/other")
    job_commit = project.remote_head()
    if fetched:
        project.server_fetches()

    res = project.batch(
        env_request("staging"),
        resize_request("ensemble", "large"),
    )
    assert res.status_code == 200, res.text
    assert res.json()["commit"] == project.remote_head() == project.server_head()

    project.pull()
    assert project.repo.git.rev_list("--count", "--merges", "HEAD") == "0"
    assert project.repo.git.merge_base(job_commit, "HEAD") == job_commit
    assert "staging" in project.load("unfurl.yaml")["environments"]
    ensemble = project.load("ensemble/ensemble.yaml")
    templates = ensemble["spec"]["service_template"]["topology_template"]
    assert templates["node_templates"]["app"]["properties"]["size"] == "large"
    results = yaml.load(project.repo.git.show(f"{job_commit}:ensemble/ensemble.yaml"))
    assert ensemble["lastJob"] == results["lastJob"]
    assert "lastJob" in project.load("deployments/other/ensemble.yaml")


def test_an_edit_git_cant_merge_is_refused(project: Project) -> None:
    # the first job adds its results right after the lines this edits
    project.deploy()
    res = project.batch(env_request("staging"), resize_request("ensemble", "large"))
    assert res.status_code == 409, res.text
    project.assert_clean_at_remote_head()
    project.pull()
    assert "staging" not in (project.load("unfurl.yaml")["environments"] or {})

    # it lands once the page has the job's commit
    project.commit = project.remote_head()
    res = project.batch(resize_request("ensemble", "large"))
    assert res.status_code == 200, res.text


@pytest.mark.parametrize("fetched", [False, True])
@pytest.mark.parametrize("after_job", [False, True])
@pytest.mark.parametrize(
    "path,old,new",
    [
        ("unfurl.yaml", "kind: Project", "kind: Project\n# changed"),
        ("ensemble/ensemble.yaml", "size: small", "size: large"),
        ("ensemble-template.yaml", "", "# changed\n"),
    ],
)
def test_writes_are_refused_after_an_edit(
    project: Project, path: str, old: str, new: str, after_job: bool, fetched: bool
) -> None:
    if after_job:
        project.deploy()
    project.edit(path, old, new)
    head = project.remote_head()
    if fetched:
        project.server_fetches()

    res = project.batch(env_request("staging"))
    assert res.status_code == 409, res.text
    assert res.json()["message"] == "The project has changed since it was loaded"
    assert res.json()["rolled_back"] is True
    assert project.remote_head() == head
    project.assert_clean_at_remote_head()


@pytest.mark.parametrize("fetched", [False, True])
def test_deleting_a_deployment_after_a_job(project: Project, fetched: bool) -> None:
    project.deploy("deployments/other")
    if fetched:
        project.server_fetches()
    head = project.remote_head()
    if fetched:
        # only the delete is refused; this doesn't commit anything
        res = project.batch({**env_request("staging"), "patch": []})
        assert res.status_code == 200, res.text
    res = project.batch(delete_request("deployments/other"))
    assert res.status_code == 409, res.text
    assert res.json()["message"] == (
        "A job has run on deployments/other since it was loaded"
    )
    assert project.remote_head() == head

    # a job on another deployment doesn't matter
    project.commit = head
    project.server_fetches()
    project.deploy()
    if fetched:
        project.server_fetches()
    res = project.batch(delete_request("deployments/other"))
    assert res.status_code == 200, res.text
    project.pull()
    assert not os.path.exists("remote/deployments/other/ensemble.yaml")
    assert "lastJob" in project.load("ensemble/ensemble.yaml")


@pytest.mark.skipif("queue-rust" not in _get_server_params(), reason="needs the queue")
@pytest.mark.parametrize("project", ["queue-rust"], indirect=True)
def test_a_queued_write_lands_after_a_job(project: Project) -> None:
    project.deploy("deployments/other")
    job_commit = project.remote_head()
    res = requests.post(
        f"{project.url}/update_environment?auth_project=remote",
        json={
            "patch": env_request("staging")["patch"],
            "latest_commit": project.commit,
            "branch": "main",
            "queueid": 0,
        },
    )
    assert res.status_code == 200, res.text

    # a read from the old commit waits for the write and gets the new one
    res = requests.get(
        f"{project.url}/export",
        params={
            "format": "environments",
            "auth_project": "remote",
            "branch": "main",
            "latest_commit": project.commit,
            "queueid": str(res.json()["queueid"]),
        },
    )
    assert res.status_code == 200, res.text
    assert "staging" in res.json()["DeploymentEnvironment"]
    assert res.json()["latest_commit"] == project.remote_head() != job_commit
    project.pull()
    assert "lastJob" in project.load("deployments/other/ensemble.yaml")


@pytest.mark.parametrize(
    "old,new,same",
    [
        ("a: 1", "a: 1\nstatus: {b: 2}\nlastJob: x\nlock: {}\njobsLog: j", True),
        ("spec: {a: 1}\nchanges: [1]", "spec: {discovered: {b: 1}, a: 1}", True),
        ("a: [1, {b: c}] # x", "a:\n- 1\n- b: c", True),
        ("a: 1", "a: 2", False),
        ("a: 1", "a: '1'", False),
        ("a: [1]", "a: [1, 2]", False),
        ("a: 1", "a: 1\nb: 1", False),
        ("spec: {status: 1}", "spec: {status: 2}", False),
        ("a: !vault x", "a: !vault y", False),
        ("a: !vault x", "a: x", False),
        ("a: &b [1]\nc: *b", "a: &b [1]\nc: [1]", True),
        ("a: {b: 1, b: 2}", "a: {b: 1, b: 2}", False),
        ("a: [", "a: [", False),
        ("", "a: 1", False),
    ],
)
def test_only_job_output_differs(old: str, new: str, same: bool) -> None:
    assert _only_job_output_differs(old, new) is same


def test_comparing_repeated_aliases_is_fast() -> None:
    levels = [f"a{i}: &a{i} [{', '.join([f'*a{i - 1}'] * 9)}]" for i in range(1, 30)]
    text = "\n".join(["a0: &a0 [x]", *levels])
    assert _only_job_output_differs(text, text)
    assert not _only_job_output_differs(text, text.replace("[x]", "[y]"))
