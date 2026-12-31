"""The server with ensembles on their own branches."""

import io
import json
import os
import shutil
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List
from urllib.parse import quote

import pytest
import requests
from cachelib import SimpleCache
from click.testing import CliRunner
from git import GitCommandError, Repo

from tests.server_utils import (
    HOST,
    RERUN_ON_SERVER_ERROR,
    UNFURL_TEST_REDIS_URL,
    _dump_server_logs,
    _get_server_params,
    _start_gui_server,
    _terminate_process,
    _variant_prefix,
    set_up_deployment,
)
from tests.test_ensemble_branches import BLUEPRINT
from tests.test_server_job_commits import (
    ENSEMBLE,
    Request,
    delete_request,
    env_request,
    resize_request,
)
from tests.utils import run_job_cmd
from unfurl.__main__ import cli
from unfurl.repo import GitRepo
from unfurl.server import endpoints, ensemble_branches, serve
from unfurl.util import assert_not_none
from unfurl.yamlloader import make_vault_lib, make_yaml, yaml

pytestmark = RERUN_ON_SERVER_ERROR

ONE = "environments/defaults/one"
TWO = "environments/defaults/two"

JSON = Dict[str, Any]

VAULT = assert_not_none(make_vault_lib("a test password"))


def _size(export: JSON) -> str:
    properties = export["ResourceTemplate"]["app"]["properties"]
    return next(prop["value"] for prop in properties if prop["name"] == "size")


class Project:
    """``remote``, a project with ``ensemble`` in a folder and two ensembles on branches."""

    def __init__(self) -> None:
        self.url = ""
        self.repo = Repo("remote")
        self.repo.remotes.origin.set_url(os.path.abspath("remote.git"))

    def add_ensemble(self, path: str, template: str = ENSEMBLE) -> None:
        """Create an ensemble on its own branch, with ``template`` if it isn't empty."""
        cwd = os.getcwd()
        os.chdir("remote")
        try:
            args = ["--ensemble-branch", "--use-environment", "staging", ".", path]
            result = CliRunner().invoke(cli, ["--home", "", "clone", *args])
            assert result.exit_code == 0, result.output
        finally:
            os.chdir(cwd)
        if template:
            Path("remote", path, "ensemble.yaml").write_text(template)
        self.commit(path, "add a template")

    def commit(self, path: str, message: str) -> str:
        """Commit and push what is checked out at ``path``."""
        repo = Repo(Path("remote", path))
        repo.git.commit("-qam", message, "--allow-empty")
        repo.git.push("-q", "-f", "origin", f"HEAD:{self.branch(path)}")
        return repo.head.commit.hexsha

    def set_environment(self, **environment: JSON) -> None:
        self.edit(lambda config: config.update(environments={"staging": environment}))

    def edit(self, edit: Callable[[JSON], object]) -> None:
        """Change the project's ``unfurl.yaml`` with ``edit``, then commit and push it."""
        path = Path("remote/unfurl.yaml")
        config = yaml.load(path.read_text())
        edit(config)
        with path.open("w") as f:
            yaml.dump(config, f)
        self.commit(".", "edit the project")

    @staticmethod
    def branch(path: str) -> str:
        return "main" if path == "." else path

    def head(self, path: str) -> str:
        return Repo("remote.git").commit(f"refs/heads/{self.branch(path)}").hexsha

    def resize(self, path: str, size: str) -> str:
        file = Path("remote", path, "ensemble.yaml")
        config = yaml.load(file.read_text())
        templates = config["spec"]["service_template"]["topology_template"]
        templates["node_templates"]["app"]["properties"]["size"] = size
        with file.open("w") as f:
            yaml.dump(config, f)
        return self.commit(path, f"make it {size}")

    def get(
        self, endpoint: str = "export", etag: str = "", **params: str
    ) -> requests.Response:
        headers = {"If-None-Match": etag} if etag else {}
        return requests.get(
            f"{self.url}/{endpoint}",
            params=dict(auth_project="remote", **params),
            headers=headers,
        )

    def export(self, path: str, **params: str) -> JSON:
        """Export a deployment on its own branch."""
        res = self.get(**self.names(path), format="deployment", **params)
        assert res.status_code == 200, res.text
        assert res.json()["branch"] == path
        return res.json()

    @staticmethod
    def names(path: str) -> Dict[str, str]:
        return dict(deployment_path=path, branch=path, project_branch="main")

    def post(self, endpoint: str, body: JSON) -> requests.Response:
        return requests.post(
            f"{self.url}/{endpoint}", params=dict(auth_project="remote"), json=body
        )

    def batch(
        self, path: str, commit: str, *batch_requests: Request
    ) -> requests.Response:
        """Send writes to the ensemble at ``path`` as the Rust server batches them."""
        base = dict(branch=path, latest_commit=commit)
        writes = [{**self.names(path), **req, **base} for req in batch_requests]
        return self.post("batch_patch", {**base, "requests": writes})

    def save(self, path: str, size: str, commit: str, **body: Any) -> requests.Response:
        write = {**resize_request(path, size), **self.names(path)}
        return self.post("update_ensemble", {**write, "latest_commit": commit, **body})

    def deploy(self, path: str) -> str:
        """Run a job that commits its results, and push them."""
        args = ["--home", "", "deploy", "--approve", "--force", "--commit"]
        _, _, summary = run_job_cmd(CliRunner(), [*args, f"remote/{path}"])
        assert summary["job"]["ok"] == 1, summary
        repo = Repo(Path("remote", path))
        repo.git.push("-q", "origin", f"HEAD:{path}")
        return repo.head.commit.hexsha

    def saved(self, path: str) -> JSON:
        """The ensemble on the remote."""
        text = Repo("remote.git").git.show(f"refs/heads/{path}:ensemble.yaml")
        return yaml.load(text)

    def saved_size(self, path: str) -> str:
        template = self.saved(path)["spec"]["service_template"]["topology_template"]
        return template["node_templates"]["app"]["properties"]["size"]

    def assert_clean_at_remote_head(self, path: str) -> None:
        """The server's checkout has the remote's latest commit and nothing else."""
        checkout = Repo(Path("server/public/remote/main", path))
        assert checkout.head.commit.hexsha == self.head(path)
        assert not checkout.is_dirty(untracked_files=True)

    def dashboard(self, **params: str) -> requests.Response:
        res = self.get(
            format="environments",
            include_all_deployments="1",
            branch="main",
            latest_commit=self.head("."),
            **params,
        )
        assert res.status_code in (200, 304), res.text
        return res

    def report_push(self, path: str) -> requests.Response:
        """What GitLab sends after a push."""
        return requests.post(
            f"{self.url}/populate_cache",
            params=dict(
                auth_project="remote",
                branch=f"refs/heads/{path}",
                latest_commit=self.head(path),
                visibility="public",
                sethead="1",
            ),
            json={"files": [{"path": "ensemble.yaml"}]},
        )


def _sizes(dashboard: requests.Response) -> List[str]:
    deployments = dashboard.json()["deployments"]
    return [d["error"] if "error" in d else _size(d) for d in deployments]


@pytest.fixture(params=_get_server_params())
def server_env(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def project(server_env: str) -> Iterator[Project]:
    runner = CliRunner()
    with runner.isolated_filesystem():
        process, port, _ = set_up_deployment(
            runner, ENSEMBLE, server_env, "ensemble-branches"
        )
        try:
            project = Project()
            project.url = f"http://{HOST}:{port}"
            project.set_environment()
            project.add_ensemble(ONE)
            project.add_ensemble(TWO)
            project.repo.git.push("-q", "origin", "HEAD:main")
            yield project
        finally:
            _dump_server_logs(process, "ensemble-branches")
            _terminate_process(process)


def test_exports_a_deployment_at_its_branch_s_commit(project: Project) -> None:
    exported = project.export(ONE, latest_commit=project.head(ONE))
    assert exported["latest_commit"] == project.head(ONE)
    assert _size(exported) == "small"

    commit = project.resize(ONE, "large")
    exported = project.export(ONE, latest_commit=commit)
    assert exported["latest_commit"] == commit
    assert _size(exported) == "large"
    # from the cache
    assert project.export(ONE, latest_commit=commit) == exported
    assert _size(project.export(TWO, latest_commit=project.head(TWO))) == "small"


def test_an_export_without_a_commit(project: Project) -> None:
    exported = project.export(ONE)
    assert exported["latest_commit"] == project.head(ONE)
    commit = project.resize(ONE, "large")
    assert project.export(ONE, stale="never")["latest_commit"] == commit


def test_a_commit_fetched_for_another_ensemble_is_checked_out(project: Project) -> None:
    project.export(ONE, latest_commit=project.head(ONE))
    clone = Repo("server/public/remote/main")
    commit = project.resize(ONE, "large")
    clone.git.fetch("origin", "+refs/heads/*:refs/remotes/origin/*")
    assert clone.commit(commit)
    assert _size(project.export(ONE, latest_commit=commit)) == "large"


@pytest.mark.parametrize("cloned", [False, True])
def test_a_shallow_clone_without_the_cached_commit(
    project: Project, cloned: bool
) -> None:
    project.export(ONE, latest_commit=project.head(ONE))
    commit = project.resize(ONE, "large")
    shutil.rmtree("server/public/remote/main")
    if cloned:
        # git ignores depth when it clones a path
        Repo.clone_from(
            Path("remote.git").resolve().as_uri(),
            "server/public/remote/main",
            branch="main",
            depth=1,
            no_single_branch=True,
        )
    exported = project.export(ONE, latest_commit=commit)
    assert exported["latest_commit"] == commit
    assert _size(exported) == "large"


def test_an_ensemble_that_uses_the_project_s_blueprint(project: Project) -> None:
    Path("remote/service_template.py").write_text(BLUEPRINT)
    project.repo.git.add("service_template.py")
    project.commit(".", "add a blueprint")
    project.add_ensemble("three", template="")
    project.repo.git.push("-q", "origin", "HEAD:main")
    exported = project.export("three", latest_commit=project.head("three"))
    assert "thing" in exported["ResourceTemplate"]


def test_the_dashboard_has_each_ensemble_s_latest_commit(
    project: Project, server_env: str
) -> None:
    first = project.dashboard()
    paths = first.json()["DeploymentPath"]
    assert {name: path.get("branch") for name, path in paths.items()} == {
        ONE: ONE,
        TWO: TWO,
    }
    assert _sizes(first) == ["small", "small"]
    assert first.json()["latest_commit"] == project.head(".")
    assert first.headers["Cache-Control"] == "no-cache"
    etag = first.headers["Etag"]
    assert project.dashboard(etag=etag).status_code == 304

    # main doesn't change
    project.resize(TWO, "large")
    assert project.report_push(TWO).text == "OK"
    params = {"stale": "never"} if server_env == "no-redis" else {}
    second = project.dashboard(etag=etag, **params)
    assert second.status_code == 200
    assert _sizes(second) == ["small", "large"]
    assert second.headers["Etag"] != etag


def test_environments_come_from_the_project(project: Project) -> None:
    project.export(ONE, latest_commit=project.head(ONE))
    project.set_environment(
        instances={"shared": {"type": "tosca:Root", "imported": "app"}}
    )
    project.dashboard()  # pulls main

    commit = project.resize(ONE, "large")
    exported = project.export(ONE, latest_commit=commit)
    environment = exported["DeploymentEnvironment"]
    assert "shared" in str(environment), environment


def test_a_branch_made_again_is_exported(project: Project) -> None:
    project.export(ONE, latest_commit=project.head(ONE))
    repo = Repo(Path("remote", ONE))
    tree = repo.head.commit.tree.hexsha
    repo.git.reset("--hard", repo.git.commit_tree(tree, "-m", "Start again"))
    commit = project.resize(ONE, "large")
    assert _size(project.export(ONE, latest_commit=commit)) == "large"


def test_an_ensemble_no_longer_recorded_is_removed(project: Project) -> None:
    project.export(ONE, latest_commit=project.head(ONE))
    clone = Path("server/public/remote/main")
    assert (clone / ONE / "ensemble.yaml").exists()

    removed: List[JSON] = []

    def remove(config: JSON) -> None:
        records = config["ensembles"]
        index = [record.get("branch") for record in records].index(ONE)
        removed.append(records.pop(index))

    project.edit(remove)
    assert _sizes(project.dashboard()) == ["small"]
    assert not (clone / ONE).exists()
    assert ONE not in [head.name for head in Repo(clone).heads]

    project.edit(lambda config: config["ensembles"].extend(removed))
    commit = project.resize(ONE, "large")
    assert _size(project.export(ONE, latest_commit=commit)) == "large"


def test_a_missing_branch_is_one_deployment_s_error(project: Project) -> None:
    Repo("remote.git").git.branch("-D", ONE)
    dashboard = project.dashboard()
    assert _sizes(dashboard) == ["Internal Error", "small"]
    assert "Etag" not in dashboard.headers


@pytest.mark.parametrize(
    "deployment_path,branch,message",
    [
        (ONE, "main", f'is on its own branch, "{ONE}"'),
        (ONE, TWO, f'has no ensemble in "{ONE}" on the branch "{TWO}"'),
        ("ensemble", ONE, 'has no ensemble in "ensemble"'),
        ("../" + ONE, ONE, "has no ensemble in"),
    ],
)
def test_the_branch_has_to_be_the_ensemble_s(
    project: Project, deployment_path: str, branch: str, message: str
) -> None:
    project.dashboard()
    res = project.get(
        format="deployment",
        deployment_path=deployment_path,
        branch=branch,
        project_branch="main",
        latest_commit=project.head(branch if branch != "main" else "."),
    )
    assert res.status_code == 400, res.text
    assert message in res.json()["message"]


def test_types_follow_the_ensemble_s_branch(project: Project) -> None:
    params = dict(file=f"{ONE}/ensemble.yaml", branch=ONE, project_branch="main")
    res = project.get("types", latest_commit=project.head(ONE), **params)
    assert res.status_code == 200, res.text
    file = Path("remote", ONE, "ensemble.yaml")
    config = yaml.load(file.read_text())
    config["spec"]["service_template"]["node_types"] = {
        "Added": {"derived_from": "tosca.nodes.Root"}
    }
    with file.open("w") as f:
        yaml.dump(config, f)
    commit = project.commit(ONE, "add a type")
    res = project.get("types", latest_commit=commit, **params)
    assert res.status_code == 200, res.text
    assert any(name.startswith("Added") for name in res.json()["ResourceType"])


def test_a_push_to_an_ensemble_s_branch_makes_no_clone(project: Project) -> None:
    project.dashboard()
    project.resize(ONE, "large")
    assert project.report_push(ONE).text == "OK"
    assert os.listdir("server/public/remote") == ["main"]


def test_updating_the_record_keeps_its_branch(project: Project) -> None:
    commit = project.head(".")
    res = requests.post(
        f"{project.url}/batch_patch?auth_project=remote",
        json={
            "latest_commit": commit,
            "branch": "main",
            "requests": [
                {
                    **env_request("defaults"),
                    "latest_commit": commit,
                    "branch": "main",
                    "patch": [
                        {
                            "__typename": "DeploymentPath",
                            "name": ONE,
                            "environment": "defaults",
                            "pipelines": [{"id": 1}],
                        }
                    ],
                }
            ],
        },
    )
    assert res.status_code == 200, res.text
    path = project.dashboard().json()["DeploymentPath"][ONE]
    assert path["pipelines"] == [{"id": 1}]
    assert path["branch"] == ONE


def test_a_deployment_in_a_folder_is_unchanged(project: Project) -> None:
    res = project.get(
        format="deployment",
        deployment_path="ensemble",
        branch="main",
        latest_commit=project.head("."),
    )
    assert res.status_code == 200, res.text
    assert _size(res.json()) == "small"
    assert res.json()["latest_commit"] == project.head(".")


@pytest.mark.parametrize("batched", [False, True])
def test_saves_to_the_ensemble_s_branch(
    project: Project, server_env: str, batched: bool
) -> None:
    main, two, commit = project.head("."), project.head(TWO), project.head(ONE)
    assert _size(project.export(ONE, latest_commit=commit)) == "small"
    assert _sizes(project.dashboard()) == ["small", "small"]
    if batched:
        res = project.batch(ONE, commit, resize_request(ONE, "large"))
    else:
        res = project.save(ONE, "large", commit)
    assert res.status_code == 200, res.text
    assert res.json()["commit"] == project.head(ONE) != commit
    assert project.saved_size(ONE) == "large"
    assert (project.head("."), project.head(TWO)) == (main, two)
    exported = project.export(ONE, latest_commit=project.head(ONE))
    assert _size(exported) == "large"
    params = {"stale": "never"} if server_env == "no-redis" else {}
    assert _sizes(project.dashboard(**params)) == ["large", "small"]
    project.assert_clean_at_remote_head(ONE)


def test_a_batch_of_saves(project: Project) -> None:
    writes = [resize_request(ONE, size) for size in ("medium", "large")]
    res = project.batch(ONE, project.head(ONE), *writes)
    assert res.status_code == 200, res.text
    assert project.saved_size(ONE) == "large"


def test_a_save_after_an_unseen_edit_of_the_project(project: Project) -> None:
    project.export(ONE, latest_commit=project.head(ONE))
    project.set_environment(variables={"A": "b"})
    res = project.save(ONE, "large", project.head(ONE))
    assert res.status_code == 200, res.text


@pytest.mark.parametrize("fetched", [False, True])
def test_a_save_lands_after_a_job(project: Project, fetched: bool) -> None:
    commit = project.deploy(ONE)
    project.export(ONE, latest_commit=commit)
    job_commit = project.deploy(ONE)
    if fetched:
        project.export(ONE, latest_commit=job_commit)
    res = project.batch(ONE, commit, resize_request(ONE, "large"))
    assert res.status_code == 200, res.text
    assert res.json()["commit"] == project.head(ONE)
    remote = Repo("remote.git")
    assert remote.git.rev_parse(f"{project.head(ONE)}~1") == job_commit
    assert project.saved_size(ONE) == "large"
    results = yaml.load(remote.git.show(f"{job_commit}:ensemble.yaml"))
    assert project.saved(ONE)["lastJob"] == results["lastJob"]
    project.assert_clean_at_remote_head(ONE)


@pytest.mark.parametrize("fetched", [False, True])
def test_a_save_after_an_unseen_edit_is_refused(
    project: Project, fetched: bool
) -> None:
    commit = project.head(ONE)
    project.export(ONE, latest_commit=commit)
    edited = project.resize(ONE, "medium")
    if fetched:
        project.export(ONE, latest_commit=edited)
    res = project.batch(ONE, commit, resize_request(ONE, "large"))
    assert res.status_code == 409, res.text
    assert project.head(ONE) == edited
    project.assert_clean_at_remote_head(ONE)


@pytest.fixture
def always_pull(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CACHE_DEFAULT_PULL_TIMEOUT", "0")


@pytest.mark.parametrize("batched", [False, True])
def test_an_edit_pulled_with_the_project_is_seen(
    always_pull: None, project: Project, batched: bool
) -> None:
    commit = project.head(ONE)
    project.export(ONE, latest_commit=commit)
    edited = project.resize(ONE, "medium")
    if batched:
        res = project.batch(ONE, commit, resize_request(ONE, "large"))
    else:
        res = project.save(ONE, "large", commit)
    assert res.status_code == 409, res.text
    assert project.head(ONE) == edited


def test_a_stale_direct_save_is_refused(project: Project) -> None:
    commit = project.head(ONE)
    edited = project.resize(ONE, "medium")
    project.export(ONE, latest_commit=edited)
    res = project.save(ONE, "large", commit)
    assert res.status_code == 409, res.text
    assert project.head(ONE) == edited


def test_a_rejected_push_is_rolled_back(project: Project) -> None:
    commit = project.head(ONE)
    project.export(ONE, latest_commit=commit)
    hook = Path("remote.git/hooks/pre-receive")
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    res = project.save(ONE, "large", commit)
    assert res.status_code == 500, res.text
    project.assert_clean_at_remote_head(ONE)


def _add_secret(project: Project, password: str) -> str:
    """Add an encrypted property to an ensemble that's on its own branch.

    ``password`` is what the project has for its vault id."""
    secrets = {"vault_secrets": {"default": password}}
    project.edit(
        lambda config: config.update(environments={"defaults": {"secrets": secrets}})
    )
    # not the ensemble's own password, which the server doesn't have
    encrypted = VAULT.encrypt("a test secret").decode()
    file = Path("remote", ONE, "ensemble.yaml")
    lines = "".join(f"\n              {line}" for line in encrypted.splitlines())
    size = "            size: small"
    text = file.read_text()
    assert size in text
    file.write_text(text.replace(size, f"{size}\n            key: !vault |{lines}"))
    return project.commit(ONE, "add a secret")


def _assert_saved(size: str, key: str) -> None:
    text = Repo("remote.git").git.show(f"refs/heads/{ONE}:ensemble.yaml")
    is_leaked = key in text
    assert not is_leaked
    saved = make_yaml(VAULT).load(text)["spec"]["service_template"]
    app = saved["topology_template"]["node_templates"]["app"]
    assert app["properties"]["size"] == size
    is_saved = app["properties"]["key"] == key
    assert is_saved


@pytest.mark.parametrize("sent", ["<<REDACTED>>", "a new secret"])
def test_a_save_keeps_a_secret_encrypted(project: Project, sent: str) -> None:
    commit = _add_secret(project, "a test password")

    for _ in range(2):  # the second is from the cache
        exported = project.export(ONE, latest_commit=commit)
        properties = exported["ResourceTemplate"]["app"]["properties"]
        assert {"name": "key", "value": "<<REDACTED>>"} in properties
        assert "ANSIBLE_VAULT" not in str(exported)
    request = resize_request(ONE, "large")
    request["patch"][0]["properties"].append({"name": "key", "value": sent})
    res = project.batch(ONE, commit, request)
    assert res.status_code == 200, res.text
    _assert_saved("large", "a test secret" if sent == "<<REDACTED>>" else sent)


def test_a_new_secret_is_encrypted_with_a_cloud_variable(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = _add_secret(project, "")
    project.export(ONE, latest_commit=commit)
    url = "https://unfurl.test/api/v4/projects/1/variables?private_token=a-token"
    fetched: List[str] = []

    def urlopen(url: str) -> io.BytesIO:
        fetched.append(url)
        variable = {"key": "UNFURL_VAULT_DEFAULT_PASSWORD", "value": "a test password"}
        return io.BytesIO(json.dumps([{**variable, "masked": True}]).encode())

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    # the running server's clones, in this process
    monkeypatch.setattr(endpoints, "_rejected_cloud_vars_url", lambda url: "")
    monkeypatch.setattr(serve, "_cache", SimpleCache())
    config = dict(
        UNFURL_CLONE_ROOT=os.path.abspath("server"),
        UNFURL_CLOUD_SERVER=os.path.abspath("remote.git"),
        UNFURL_OPTIONS={"home": ""},
        UNFURL_GUI_MODE=None,
        CACHE_DEFAULT_PULL_TIMEOUT=120,
    )
    for key, value in config.items():
        monkeypatch.setitem(serve.app.config, key, value)
    request = {**resize_request(ONE, "large"), **Project.names(ONE)}
    request.update(latest_commit=commit, cloud_vars_url=url, environment="staging")
    request["patch"][0]["properties"].append({"name": "key", "value": "a new secret"})
    res = serve.app.test_client().post(
        "/update_ensemble?auth_project=remote", json=request
    )
    assert res.status_code == 200, res.get_data(as_text=True)
    assert url in fetched
    _assert_saved("large", "a new secret")


@pytest.mark.parametrize("batched", [False, True])
def test_a_save_locks_the_project_s_clone(
    monkeypatch: pytest.MonkeyPatch, batched: bool
) -> None:
    locked: List[str] = []

    @contextmanager
    def git_lock(cache: object, folder: str) -> Iterator[None]:
        locked.append(folder)
        yield

    monkeypatch.setattr(endpoints, "git_lock", git_lock)
    names = Project.names(ONE)
    body: JSON = dict(branch=ONE, requests=[names]) if batched else {**names}
    with serve.app.test_request_context("/?auth_project=remote", json=body):
        endpoints._holds_checkout_lock(lambda: "")()
        assert locked == [endpoints._get_project_repo_dir("remote", "main", body)]


def test_a_failed_batch_is_rolled_back(project: Project) -> None:
    commit = project.head(ONE)
    bad = {**resize_request(ONE, "large"), "cloud_vars_url": "file:///etc/passwd"}
    res = project.batch(ONE, commit, resize_request(ONE, "large"), bad)
    assert res.status_code == 400, res.text
    assert project.head(ONE) == commit
    project.assert_clean_at_remote_head(ONE)


def test_writes_that_name_the_wrong_branch(project: Project) -> None:
    main, one = project.head("."), project.head(ONE)
    project.dashboard()
    res = project.save(ONE, "large", main, branch="main", project_branch="")
    assert res.status_code == 400, res.text
    assert f'is on its own branch, "{ONE}"' in res.json()["message"]

    create = {**resize_request(ONE, "large"), "blueprint_url": "https://unfurl.test/a"}
    create.update(environment="staging", branch="main", latest_commit=main)
    create["endpoint"] = "create_ensemble"
    for res in (
        project.post("create_ensemble", create),
        project.post("batch_patch", {**create, "requests": [create]}),
    ):
        assert res.status_code == 400, res.text
        assert f'is on its own branch, "{ONE}"' in res.json()["message"]
    project.assert_clean_at_remote_head(ONE)

    res = project.save(TWO, "large", one, branch=ONE)
    assert res.status_code == 400, res.text

    environment = {**env_request("staging"), **project.names(ONE)}
    res = project.post("update_environment", {**environment, "latest_commit": one})
    assert res.status_code == 400, res.text

    res = project.batch(
        ONE, one, resize_request(ONE, "large"), {**environment, "project_branch": ""}
    )
    assert res.status_code == 400, res.text
    assert (project.head("."), project.head(ONE)) == (main, one)


NEW = "environments/staging/new"


def _create(project: Project, batched: bool, **body: Any) -> requests.Response:
    create = {**resize_request(NEW, "large"), "ensemble_branch": True}
    create.update(environment="staging", branch="main", endpoint="create_ensemble")
    create.update({"latest_commit": project.head("."), **body})
    if not batched:
        return project.post("create_ensemble", create)
    batch = {key: create[key] for key in ("branch", "latest_commit")}
    return project.post("batch_patch", {**batch, "requests": [create]})


def _assert_nothing_created(project: Project, main: str) -> None:
    assert project.head(".") == main
    assert NEW not in Repo("remote.git").git.branch("--list")
    clone = Repo("server/public/remote/main")
    assert clone.head.commit.hexsha == main and not clone.is_dirty()
    assert NEW not in clone.git.branch("--list")
    assert not Path(clone.working_dir, NEW).exists()


@pytest.mark.parametrize("batched", [False, True])
def test_create_makes_a_branch(project: Project, batched: bool) -> None:
    main = project.head(".")
    res = _create(project, batched)
    assert res.status_code == 200, res.text
    assert res.json()["commit"] == project.head(".") != main

    remote = Repo("remote.git")
    assert remote.git.diff("--name-only", main, "main") == "unfurl.yaml"
    config = yaml.load(remote.git.show("main:unfurl.yaml"))
    record = next(r for r in config["ensembles"] if r.get("branch") == NEW)
    assert record["file"] == f"{NEW}/ensemble.yaml"
    assert record["environment"] == "staging"
    own = yaml.load(remote.git.show(f"{NEW}:unfurl.yaml"))
    assert [r["branch"] for r in own["ensembles"]] == [NEW]
    assert own["default_environment"] == "staging"
    files = remote.git.ls_tree("-r", "--name-only", NEW).splitlines()
    assert "ensemble.yaml" in files
    assert not any(name.startswith(("local/", "secrets/")) for name in files)
    has_password = "vault_secrets" in str(own.get("environments"))
    assert not has_password
    project.assert_clean_at_remote_head(NEW)

    exported = project.export(NEW)
    assert exported["latest_commit"] == project.head(NEW)
    paths = project.dashboard().json()["DeploymentPath"]
    assert paths[NEW]["branch"] == NEW
    # and what the server does with other ensembles works with this one
    res = project.batch(NEW, project.head(NEW), resize_request(NEW, "small"))
    assert res.status_code == 200, res.text
    assert project.saved_size(NEW) == "small"
    project.assert_clean_at_remote_head(NEW)


def test_create_is_refused_if_it_exists(project: Project) -> None:
    project.dashboard()
    main = project.head(".")
    # the server hasn't fetched this one
    project.repo.git.push("-q", "origin", "HEAD:refs/heads/unknown")
    for path in (ONE, "has a space", "ensemble", "unknown", "new.yaml"):
        res = _create(project, True, deployment_path=path)
        assert res.status_code == 400, res.text
    assert project.head(".") == main
    project.assert_clean_at_remote_head(ONE)


@pytest.mark.parametrize("batched", [False, True])
def test_a_refused_create_leaves_nothing(project: Project, batched: bool) -> None:
    project.dashboard()
    main = project.head(".")
    hook = Path("remote.git/hooks/update")
    # refuses only the new branch, which is what has to keep main from changing
    hook.write_text(f'#!/bin/sh\n[ "$1" != "refs/heads/{NEW}" ]\n')
    hook.chmod(0o755)
    res = _create(project, batched)
    assert res.status_code == 500, res.text
    _assert_nothing_created(project, main)

    project.assert_clean_at_remote_head(ONE)

    hook.unlink()
    res = _create(project, batched)
    assert res.status_code == 200, res.text
    project.assert_clean_at_remote_head(NEW)


@pytest.fixture
def blueprint(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    """The url of a blueprint that servers started after this can clone."""
    path = tmp_path / "blueprint"
    result = CliRunner().invoke(cli, ["--home", "", "init", "--empty", str(path)])
    assert result.exit_code == 0, result.output
    (path / "service_template.py").write_text(BLUEPRINT)
    Repo(path).git.add("service_template.py")
    Repo(path).git.commit("-qam", "add a blueprint")
    url = "https://unfurl.test/blueprint"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{path}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", url)
    return url


def test_create_again_after_a_delete_elsewhere(project: Project) -> None:
    assert _create(project, True).status_code == 200
    # as another clone deletes it
    project.repo.git.pull("-q", "origin", "main")
    project.edit(
        lambda config: config["ensembles"].remove(
            next(r for r in config["ensembles"] if r.get("branch") == NEW)
        )
    )
    project.repo.git.push("-q", "origin", "--delete", NEW)
    clone = Repo("server/public/remote/main")
    assert clone.git.rev_parse("--verify", f"refs/remotes/origin/{NEW}")
    res = _create(project, True)
    assert res.status_code == 200, res.text
    project.assert_clean_at_remote_head(NEW)


@pytest.mark.parametrize("single", [False, True])
def test_the_first_branch_in_a_shallow_clone(
    project: Project, server_env: str, single: bool
) -> None:
    project.edit(lambda config: config.update(ensembles=[]))
    for path in (ONE, TWO):
        project.repo.git.push("-q", "origin", "--delete", path)
    Repo.clone_from(
        Path("remote.git").resolve().as_uri(),
        "server/public/remote/main",
        branch="main",
        depth=1,
        single_branch=single,
    )
    res = _create(project, True)
    assert res.status_code == 200, res.text
    res = project.batch(NEW, project.head(NEW), resize_request(NEW, "small"))
    assert res.status_code == 200, res.text

    project.repo.git.fetch("-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
    project.repo.git.worktree("add", "-q", NEW, NEW)
    commit = project.resize(NEW, "medium")
    exported = project.export(NEW, latest_commit=commit)
    assert exported["latest_commit"] == commit and _size(exported) == "medium"

    project.repo.git.pull("-q", "origin", "main")
    project.edit(lambda config: config.update(ensembles=[]))
    res = project.batch(".", project.head("."), env_request("production"))
    project.dashboard()
    clone = Repo("server/public/remote/main")
    assert not Path(clone.working_dir, NEW).exists()
    assert NEW not in clone.git.branch("--list")


def test_create_from_a_blueprint(blueprint: str, project: Project) -> None:
    res = _create(project, True, patch=[], blueprint_url=blueprint)
    assert res.status_code == 200, res.text
    project.assert_clean_at_remote_head(NEW)
    assert "thing" in project.export(NEW)["ResourceTemplate"]


def test_a_failed_batch_removes_the_new_branch(project: Project) -> None:
    project.dashboard()
    main = project.head(".")
    create = {**resize_request(NEW, "large"), "ensemble_branch": True}
    create.update(environment="staging", endpoint="create_ensemble")
    bad = {**resize_request("missing", "large")}
    base = dict(branch="main", latest_commit=main)
    writes = [{**req, **base} for req in (create, bad)]
    res = project.post("batch_patch", {**base, "requests": writes})
    assert res.status_code == 400, res.text
    _assert_nothing_created(project, main)


def test_a_batch_with_several_new_branches(project: Project) -> None:
    main = project.head(".")
    base = dict(branch="main", latest_commit=main)
    paths = [NEW, "environments/staging/newer"]
    writes: List[Request] = [env_request("staging")]
    for path in paths:
        create = {**resize_request(path, "large"), "ensemble_branch": True}
        writes.append(
            {**create, "environment": "staging", "endpoint": "create_ensemble"}
        )
    writes.append(env_request("production"))
    writes = [{**req, **base} for req in writes]
    res = project.post("batch_patch", {**base, "requests": writes})
    assert res.status_code == 200, res.text
    config = yaml.load(Repo("remote.git").git.show("main:unfurl.yaml"))
    assert {"staging", "production"} <= set(config["environments"])
    assert {ONE, TWO, *paths} <= {r.get("branch") for r in config["ensembles"]}
    for path in paths:
        assert project.saved_size(path) == "large"
        project.assert_clean_at_remote_head(path)


def test_create_after_a_job_changed_the_project(project: Project) -> None:
    project.dashboard()
    main = project.head(".")
    jobs = Path("remote/ensemble/jobs.tsv")
    jobs.write_text("a job\n")
    project.repo.git.add("-f", "ensemble/jobs.tsv")
    moved = project.commit(".", "a job")
    res = _create(project, True, latest_commit=main)
    assert res.status_code == 200, res.text
    assert project.repo.git.ls_remote("origin", "main")
    assert moved in Repo("remote.git").git.rev_list("main").split()
    project.assert_clean_at_remote_head(NEW)


def _delete(
    project: Project, batched: bool, path: str = ONE, **body: Any
) -> requests.Response:
    base = {"branch": "main", "latest_commit": project.head(".")}
    delete = {**delete_request(path), **base, **body}
    if not batched:
        return project.post("delete_ensemble", delete)
    return project.post("batch_patch", {**base, "requests": [delete]})


def _remote_refs() -> Dict[str, str]:
    lines = Repo("remote.git").git.for_each_ref("--format=%(refname) %(objectname)")
    return dict(line.split() for line in lines.splitlines())


def _recorded_branches() -> List[str]:
    config = yaml.load(Repo("remote.git").git.show("main:unfurl.yaml"))
    return [r["branch"] for r in config["ensembles"] if "branch" in r]


def _assert_removed_from_clone(path: str) -> None:
    clone = Repo("server/public/remote/main")
    assert path not in clone.git.for_each_ref("refs/heads", "refs/remotes")
    assert not Path(clone.working_dir, path).exists()
    assert path not in Path(clone.git_dir, "info/exclude").read_text()
    assert not clone.is_dirty(untracked_files=True)


@pytest.mark.parametrize("batched", [False, True])
def test_delete_removes_the_branch(project: Project, batched: bool) -> None:
    project.export(ONE)
    # a job the server hasn't fetched
    last = project.resize(ONE, "large")
    main = project.head(".")
    res = _delete(project, batched)
    assert res.status_code == 200, res.text
    assert res.json()["commit"] == project.head(".") != main
    if not batched:
        [deleted] = res.json()["deleted_ensembles"]
        assert deleted["deployment_path"] == ONE and deleted["kept_reason"] == ""
        assert deleted["files_deleted"] > 1

    refs = _remote_refs()
    assert f"refs/heads/{ONE}" not in refs
    assert refs[f"refs/tags/deleted/{ONE}"] == last
    assert _recorded_branches() == [TWO]
    remote = Repo("remote.git")
    assert remote.git.diff("--name-only", main, "main") == "unfurl.yaml"
    _assert_removed_from_clone(ONE)
    project.assert_clean_at_remote_head(".")
    assert ONE not in project.dashboard().json()["DeploymentPath"]
    res = project.save(ONE, "small", last)
    assert res.status_code >= 400, res.text
    assert f"refs/heads/{ONE}" not in _remote_refs()


@pytest.mark.parametrize("batched", [False, True])
def test_delete_without_a_tag(project: Project, batched: bool) -> None:
    res = _delete(project, batched, no_tag=True)
    assert res.status_code == 200, res.text
    assert ONE not in str(_remote_refs())


def test_delete_the_same_name_again(project: Project) -> None:
    for tag in (NEW, f"{NEW}-2"):
        assert _create(project, True).status_code == 200
        commit = project.head(NEW)
        res = _delete(project, True, NEW)
        assert res.status_code == 200, res.text
        assert _remote_refs()[f"refs/tags/deleted/{tag}"] == commit
    # and an ordinary deployment can take its place
    res = _create(project, True, ensemble_branch=False)
    assert res.status_code == 200, res.text
    files = Repo("remote.git").git.ls_tree("-r", "--name-only", "main")
    assert f"{NEW}/ensemble.yaml" in files.splitlines()


@pytest.mark.parametrize("batched", [False, True])
def test_a_refused_delete_changes_nothing(project: Project, batched: bool) -> None:
    project.dashboard()
    refs = _remote_refs()
    hook = Path("remote.git/hooks/update")
    # refuses only the deletion, which is what has to keep the rest from changing
    hook.write_text(
        f'#!/bin/sh\n[ "$1" != "refs/heads/{ONE}" ] || {{ echo is protected; exit 1; }}\n'
    )
    hook.chmod(0o755)
    res = _delete(project, batched)
    assert res.status_code == 500, res.text
    assert "is protected" in res.json()["message"]
    assert _remote_refs() == refs
    project.assert_clean_at_remote_head(".")
    project.assert_clean_at_remote_head(ONE)

    hook.unlink()
    res = _delete(project, batched)
    assert res.status_code == 200, res.text
    _assert_removed_from_clone(ONE)


@pytest.mark.parametrize("batched", [False, True])
def test_a_job_pushes_during_a_delete(project: Project, batched: bool) -> None:
    project.dashboard()
    job = project.commit(ONE, "a job")
    Repo("remote.git").git.update_ref(f"refs/heads/{ONE}", f"{job}~1")
    # moves the branch once, after the server has looked at it
    hook = Path("server/public/remote/main/.git/hooks/pre-push")
    hook.parent.mkdir(exist_ok=True)
    git_dir = os.path.abspath("remote.git")
    hook.write_text(
        f'#!/bin/sh\nrm "$0"\ngit --git-dir={git_dir} update-ref refs/heads/{ONE} {job}\n'
    )
    hook.chmod(0o755)
    res = _delete(project, batched)
    assert res.status_code == 200, res.text
    assert not hook.exists()
    refs = _remote_refs()
    assert refs[f"refs/tags/deleted/{ONE}"] == job
    assert f"refs/heads/{ONE}" not in refs


@pytest.mark.parametrize("branch", ["main", TWO, "-x"])
def test_delete_refuses_a_branch_that_isnt_the_ensemble_s(
    project: Project, branch: str
) -> None:
    def edit(config: JSON) -> None:
        record = next(r for r in config["ensembles"] if r.get("branch") == ONE)
        record["branch"] = branch

    project.edit(edit)
    refs = _remote_refs()
    res = _delete(project, True)
    assert res.status_code == 400, res.text
    assert "can't delete the branch" in res.json()["message"]
    assert _remote_refs() == refs


def test_a_failed_batch_keeps_the_deleted_branch(project: Project) -> None:
    project.dashboard()
    refs = _remote_refs()
    base = dict(branch="main", latest_commit=project.head("."))
    writes = [
        {**req, **base}
        for req in (delete_request(ONE), resize_request("missing", "large"))
    ]
    res = project.post("batch_patch", {**base, "requests": writes})
    assert res.status_code == 400, res.text
    assert _remote_refs() == refs
    project.assert_clean_at_remote_head(".")
    project.assert_clean_at_remote_head(ONE)


def test_a_batch_that_creates_and_deletes(project: Project) -> None:
    base = dict(branch="main", latest_commit=project.head("."))
    create = {**resize_request(NEW, "large"), "ensemble_branch": True}
    create.update(environment="staging", endpoint="create_ensemble")
    deletes = [delete_request(path) for path in (NEW, ONE, TWO)]
    writes = [{**req, **base} for req in (create, *deletes)]
    res = project.post("batch_patch", {**base, "requests": writes})
    assert res.status_code == 200, res.text
    refs = _remote_refs()
    assert NEW not in str(refs)
    assert [ref for ref in refs if ref.startswith("refs/heads/")] == ["refs/heads/main"]
    assert {f"refs/tags/deleted/{ONE}", f"refs/tags/deleted/{TWO}"} <= set(refs)
    for path in (NEW, ONE, TWO):
        _assert_removed_from_clone(path)


def test_delete_if_the_branch_is_gone(project: Project) -> None:
    project.dashboard()
    project.repo.git.push("-q", "origin", "--delete", ONE)
    res = _delete(project, True)
    assert res.status_code == 200, res.text
    assert ONE not in str(_remote_refs())
    assert _recorded_branches() == [TWO]
    _assert_removed_from_clone(ONE)


@pytest.mark.parametrize("single", [False, True])
def test_delete_in_a_shallow_clone(project: Project, single: bool) -> None:
    last = project.commit(ONE, "a job")
    Repo.clone_from(
        Path("remote.git").resolve().as_uri(),
        "server/public/remote/main",
        branch="main",
        depth=1,
        single_branch=single,
    )
    res = _delete(project, True)
    assert res.status_code == 200, res.text
    assert _remote_refs()[f"refs/tags/deleted/{ONE}"] == last
    assert Repo("remote.git").git.rev_list("--count", last) != "1"
    _assert_removed_from_clone(ONE)


def test_a_deleted_branch_s_head_is_forgotten(
    project: Project, server_env: str
) -> None:
    if server_env == "no-redis":
        pytest.skip("only recorded in Redis")
    import redis

    cache = redis.Redis.from_url(assert_not_none(UNFURL_TEST_REDIS_URL))
    prefix = _variant_prefix(f"ensemble-branches-{server_env}")
    project.dashboard()
    assert project.report_push(ONE).status_code == 200
    assert cache.exists(f"{prefix}head:remote:{ONE}")
    assert _delete(project, True).status_code == 200
    assert not cache.exists(f"{prefix}head:remote:{ONE}")


def test_a_deleted_ensemble_s_tag_isnt_cloned(project: Project) -> None:
    assert _delete(project, True).status_code == 200
    tag = f"refs/tags/deleted/{ONE}"
    res = requests.post(
        f"{project.url}/populate_cache",
        params=dict(
            auth_project="remote",
            branch=tag,
            latest_commit=_remote_refs()[tag],
            visibility="public",
        ),
        json={"files": [{"path": "ensemble.yaml"}]},
    )
    assert res.status_code == 200, res.text
    assert os.listdir("server/public/remote") == ["main"]


@pytest.mark.skipif("queue-rust" not in _get_server_params(), reason="needs the queue")
@pytest.mark.parametrize("server_env", ["queue-rust"], indirect=True)
def test_a_read_waits_for_a_queued_save(project: Project) -> None:
    commit = project.head(ONE)
    project.export(ONE, latest_commit=commit)
    res = project.save(ONE, "large", commit, queueid=0)
    assert res.status_code == 200, res.text
    queueid = str(res.json()["queueid"])
    exported = project.export(ONE, latest_commit=commit, queueid=queueid)
    assert _size(exported) == "large"
    assert exported["latest_commit"] == project.head(ONE) != commit


@pytest.mark.skipif("queue-rust" not in _get_server_params(), reason="needs the queue")
@pytest.mark.parametrize("server_env", ["queue-rust"], indirect=True)
def test_a_save_queued_after_a_delete(project: Project) -> None:
    main, one = project.head("."), project.head(ONE)
    project.dashboard()
    res = _delete(project, False, queueid=0)
    assert res.status_code == 200, res.text
    save = project.save(ONE, "large", one, queueid=0)
    assert save.status_code == 200, save.text
    queueid = str(res.json()["queueid"])
    res = project.get(
        format="environments", branch="main", latest_commit=main, queueid=queueid
    )
    assert res.status_code == 200, res.text
    assert ONE not in res.json()["DeploymentPath"]

    queueid = str(save.json()["queueid"])
    res = project.get(
        **project.names(ONE), format="deployment", latest_commit=one, queueid=queueid
    )
    assert res.status_code >= 400, res.text
    refs = _remote_refs()
    assert f"refs/heads/{ONE}" not in refs
    assert refs[f"refs/tags/deleted/{ONE}"] == one


@pytest.fixture
def local_project() -> Iterator[Project]:
    runner = CliRunner()
    with runner.isolated_filesystem():
        process, _, _ = set_up_deployment(runner, ENSEMBLE, None, "local-branches")
        _terminate_process(process)
        project = Project()
        project.set_environment()
        project.add_ensemble(ONE)
        gui, port = _start_gui_server(os.path.abspath("remote"), "local-branches")
        try:
            project.url = f"http://{HOST}:{port}"
            yield project
        finally:
            _dump_server_logs(gui, "local-branches")
            _terminate_process(gui)


def test_the_local_gui_creates_a_branch(local_project: Project) -> None:
    repo = local_project.repo
    main = repo.head.commit.hexsha
    pushed = local_project.head(".")
    create = {**resize_request(NEW, "large"), "ensemble_branch": True}
    create.update(environment="staging", branch="main", latest_commit=main)
    local = "local:" + os.path.abspath("remote")
    res = requests.post(
        f"{local_project.url}/create_ensemble",
        params=dict(auth_project=local),
        json=create,
    )
    assert res.status_code == 200, res.text
    assert res.json()["commit"] == repo.head.commit.hexsha != main
    checkout = Repo(Path("remote", NEW))
    assert checkout.active_branch.name == NEW and not checkout.is_dirty()
    assert "large" in checkout.git.show("HEAD:ensemble.yaml")
    assert not repo.is_dirty()
    assert local_project.head(".") == pushed


@pytest.mark.parametrize("dirty", [False, True])
def test_the_local_gui_removes_a_failed_create(
    local_project: Project, monkeypatch: pytest.MonkeyPatch, dirty: bool
) -> None:
    create = {**resize_request(NEW, "large"), "ensemble_branch": True}
    create.update(environment="staging", branch="main")
    create["latest_commit"] = local_project.repo.head.commit.hexsha
    params = dict(auth_project="local:" + os.path.abspath("remote"))
    url = f"{local_project.url}/create_ensemble"
    bad = {**create, "blueprint_url": os.path.abspath("missing")}
    hook = Path("remote/.git/hooks/post-checkout")
    if dirty:
        with Path("remote/unfurl.yaml").open("a") as f:
            f.write("# edited\n")
        create["latest_commit"] += "-dirty"
        bad["latest_commit"] = create["latest_commit"]
    else:
        # fails after the branch exists
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        bad = create
    res = requests.post(url, params=params, json=bad)
    assert res.status_code >= 400, res.text
    assert NEW not in local_project.repo.git.branch("--list")
    assert not Path("remote", NEW).exists()

    hook.unlink(missing_ok=True)
    res = requests.post(url, params=params, json=create)
    assert res.status_code == 200, res.text
    assert "large" in Path("remote", NEW, "ensemble.yaml").read_text()
    assert "# edited" in Path("remote/unfurl.yaml").read_text() or not dirty


def test_the_local_gui_exports_the_checkout(local_project: Project) -> None:
    local = "local:" + os.path.abspath("remote")
    for params in (local_project.names(ONE), dict(deployment_path=ONE, branch="main")):
        res = requests.get(
            f"{local_project.url}/export",
            params=dict(params, format="deployment", auth_project=local),
        )
        assert res.status_code == 200, res.text
        assert _size(res.json()) == "small"
        path = ONE if params["branch"] == ONE else "."
        checkout = Repo(Path("remote", path))
        assert res.json()["latest_commit"].startswith(checkout.head.commit.hexsha)


def test_the_local_gui_saves_and_finds_the_branch(local_project: Project) -> None:
    local = "local:" + os.path.abspath("remote")
    repo = Repo(Path("remote", ONE))
    url = f"{local_project.url}/api/v4/projects/{quote(local, safe='')}"

    def branch(name: str) -> requests.Response:
        return requests.get(f"{url}/repository/branches/{quote(name, safe='')}")

    assert branch("missing").status_code == 404
    commit = branch(ONE).json()["commit"]["id"]
    assert commit == repo.head.commit.hexsha
    main = branch("main").json()["commit"]["id"]
    write = {**resize_request(ONE, "large"), **local_project.names(ONE)}
    res = requests.post(
        f"{local_project.url}/update_ensemble",
        params=dict(auth_project=local),
        json={**write, "latest_commit": commit},
    )
    assert res.status_code == 200, res.text
    assert res.json()["commit"] == repo.head.commit.hexsha != commit
    assert branch(ONE).json()["commit"]["id"] == repo.head.commit.hexsha
    assert branch("main").json()["commit"]["id"] == main
    Path("remote", ONE, "ensemble.yaml").open("a").write("# edited\n")
    assert branch(ONE).json()["commit"]["id"] == f"{repo.head.commit.hexsha}-dirty"


def test_a_deletion_is_only_of_the_commit_it_saw(local_project: Project) -> None:
    repo = GitRepo(local_project.repo)
    deleted = [ensemble_branches.DeletedBranch(ONE, ONE, True)]
    refspecs, leases = ensemble_branches.prepare_deletion(repo, deleted)
    local_project.commit(ONE, "a job")
    refs = _remote_refs()
    with pytest.raises(GitCommandError, match="stale info"):
        repo.push(
            pull_on_rejected=False,
            refspec=refspecs,
            atomic=True,
            force_with_lease=leases,
        )
    assert _remote_refs() == refs


@pytest.mark.parametrize("no_tag", [False, True])
def test_the_local_gui_deletes_a_branch(local_project: Project, no_tag: bool) -> None:
    repo = local_project.repo
    refs = _remote_refs()
    commit = Repo(Path("remote", ONE)).head.commit.hexsha
    secret = Path("remote", ONE, "local/unfurl.yaml")
    secret.parent.mkdir(exist_ok=True)
    secret.write_text("mine")
    delete = {**delete_request(ONE), "branch": "main", "no_tag": no_tag}
    delete["latest_commit"] = repo.head.commit.hexsha
    params = dict(auth_project="local:" + os.path.abspath("remote"))
    url = f"{local_project.url}/delete_ensemble"

    ensemble = Path("remote", ONE, "ensemble.yaml")
    text = ensemble.read_text()
    ensemble.write_text(text + "# edited\n")
    res = requests.post(url, params=params, json=delete)
    assert res.status_code == 409, res.text
    assert "has uncommitted changes" in res.json()["message"]
    assert ensemble.exists()

    ensemble.write_text(text)
    res = requests.post(url, params=params, json=delete)
    assert res.status_code == 200, res.text
    assert res.json()["deleted_ensembles"][0]["kept_reason"] == ""
    assert ONE not in repo.git.branch("--list")
    tags = repo.git.for_each_ref("--format=%(refname) %(objectname)", "refs/tags/deleted")
    assert tags == ("" if no_tag else f"refs/tags/deleted/{ONE} {commit}")
    assert not ensemble.exists() and secret.read_text() == "mine"
    assert "environments" not in repo.git.status("--porcelain")
    assert _remote_refs() == refs


def test_the_local_gui_keeps_the_branch_if_it_cant_commit(
    local_project: Project,
) -> None:
    with Path("remote/unfurl.yaml").open("a") as f:
        f.write("# edited\n")
    repo = local_project.repo
    delete = {**delete_request(ONE), "branch": "main"}
    delete["latest_commit"] = f"{repo.head.commit.hexsha}-dirty"
    res = requests.post(
        f"{local_project.url}/delete_ensemble",
        params=dict(auth_project="local:" + os.path.abspath("remote")),
        json=delete,
    )
    assert res.status_code == 200, res.text
    [deleted] = res.json()["deleted_ensembles"]
    assert deleted["kept_reason"] == "the project has uncommitted changes"
    assert ONE in repo.git.branch("--list")
    assert not repo.git.tag("--list", "deleted/*")
    assert Path("remote", ONE, "ensemble.yaml").exists()
