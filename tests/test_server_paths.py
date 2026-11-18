"""A request's paths stay inside its own project's clone, except in GUI mode,
which serves the local user's own files."""

import glob
import os
import shutil
from pathlib import Path
from typing import Dict, Iterator, NamedTuple, Tuple

import pytest
import requests
from click.testing import CliRunner
from git import Repo
from ruamel.yaml import YAML

from tests.server_utils import (
    HOST,
    _start_gui_server,
    _terminate_process,
    deployment,
    server_env,
    set_up_deployment,
)
from tests.utils import init_project
from unfurl.repo import GitRepo

CLOUDMAP = """apiVersion: unfurl/v1.0.0
kind: CloudMap
repositories:
  git://example.com/r.git:
    path: r
"""

# the other project's ensemble sets its VAR to this
OTHER_MARKER = "elsewhere"

PATCH = [
    {"name": "container_service", "__typename": "ResourceTemplate", "title": "changed"}
]

# the hosted server's clones keep a committed link as a plain file
# (core.symlinks=false), so there they can't lead out of the project
LINKS = ("symlink", "intermediate symlink", "ensemble symlink")


class Setup(NamedTuple):
    base: str
    auth_project: str
    branch: str
    last_commit: str
    # the request's project, as the server holds it
    project: str
    # another project's directory, and its repository
    other: str
    other_repo: Repo
    # the server's log files
    logs: Tuple[str, ...] = ()


def _other_project() -> Tuple[str, Repo]:
    other = os.path.abspath("other")
    os.makedirs(other)
    for name, content in (
        ("unfurl.yaml", "apiVersion: unfurl/v1alpha1\nkind: Project\n"),
        ("ensemble.yaml", deployment.format(OTHER_MARKER)),
        ("cloudmap.yaml", CLOUDMAP),
    ):
        with open(os.path.join(other, name), "w") as f:
            f.write(content)
    repo = Repo.init(other)
    repo.index.add(["unfurl.yaml", "ensemble.yaml", "cloudmap.yaml"])
    repo.index.commit("another project")
    return other, repo


def _add_links(project: str, other: str, ensemble: str) -> GitRepo:
    """Links out of ``project``, and a nested deployment and cloudmap, committed."""
    os.symlink(other, os.path.join(project, "escape"))
    # a link in an intermediate directory
    os.symlink(os.path.dirname(other), os.path.join(project, "via"))
    # a deployment directory inside the project whose ensemble is a link out
    os.makedirs(os.path.join(project, "nested", "link"))
    os.symlink(
        os.path.join(other, "ensemble.yaml"),
        os.path.join(project, "nested", "link", "ensemble.yaml"),
    )
    os.makedirs(os.path.join(project, "nested", "app"))
    with open(os.path.join(project, "nested", "app", "ensemble.yaml"), "w") as f:
        f.write(ensemble)
    with open(os.path.join(project, "nested", "cloudmap.yaml"), "w") as f:
        f.write(CLOUDMAP)
    repo = GitRepo(Repo(project))
    repo.add_all(repo.working_dir)
    repo.commit("links out of the project, and a nested deployment")
    return repo


@pytest.fixture(params=server_env)
def hosted(request: pytest.FixtureRequest) -> Iterator[Setup]:
    runner = CliRunner()
    ensemble = deployment.format("initial")
    with runner.isolated_filesystem():
        other, other_repo = _other_project()
        p = None
        try:
            p, port, _ = set_up_deployment(
                runner,
                ensemble,
                server_env=request.param,
                # the test's own cache namespace
                name=request.node.originalname,
            )
            remote = _add_links("remote", other, ensemble)
            remote.repo.git.push("origin", remote.active_branch)
            assert remote.revision
            yield Setup(
                f"http://{HOST}:{port}",
                "remote",
                remote.active_branch,
                remote.revision,
                "",  # the server's clone, which it hasn't made yet
                other,
                other_repo,
                tuple(log for log in (p._py_log_file, p._rust_log_file) if log),
            )
        finally:
            if p:
                _terminate_process(p)


@pytest.fixture
def gui() -> Iterator[Setup]:
    runner = CliRunner()
    ensemble = deployment.format("initial")
    with runner.isolated_filesystem():
        other, other_repo = _other_project()
        init_project(
            runner,
            args=["init", "--mono", "--var", "VAULT_PASSWORD", "", "served"],
            env=dict(UNFURL_HOME=""),
        )
        project = os.path.abspath("served")
        with open(os.path.join(project, "ensemble", "ensemble.yaml"), "w") as f:
            f.write(ensemble)
        repo = _add_links(project, other, ensemble)
        assert repo.revision
        p = None
        try:
            p, port = _start_gui_server(project, name="paths")
            yield Setup(
                f"http://{HOST}:{port}",
                f"local:{project}",
                repo.active_branch,
                repo.revision,
                project,
                other,
                other_repo,
            )
        finally:
            if p:
                _terminate_process(p)


def _escapes(setup: Setup, file: str = "") -> Dict[str, str]:
    """Paths from the request's project that lead to the other project."""
    target = os.path.join(setup.other, file) if file else setup.other
    suffix = "/" + file if file else ""
    return {
        "absolute": target,
        "dotdot": "../" * 20 + target.lstrip("/"),
        "symlink": "escape" + suffix,
        "intermediate symlink": "via/" + os.path.basename(setup.other) + suffix,
    }


def _refused(name: str, res: requests.Response) -> None:
    if name in LINKS:
        # a plain file there, so it fails as one
        assert res.status_code != 200, (name, res.text)
    else:
        assert res.status_code == 400, (name, res.text)


def _other_state(setup: Setup) -> Tuple[str, str, str]:
    """The other project's files, its HEAD and its status."""
    files = ""
    for name in ("ensemble.yaml", "cloudmap.yaml"):
        with open(os.path.join(setup.other, name)) as f:
            files += f.read()
    status = setup.other_repo.git.status("--porcelain", "--untracked-files=all")
    return files, setup.other_repo.head.commit.hexsha, status


def _project_dir(setup: Setup) -> str:
    if setup.project:
        return setup.project
    # the clone root's <visibility>/<project>/<branch>
    [clone] = glob.glob(f"server/*/remote/{setup.branch}")
    return os.path.abspath(clone)


def _ensemble_escapes(setup: Setup) -> Dict[str, str]:
    escapes = _escapes(setup)
    escapes["ensemble symlink"] = "nested/link"
    escapes["nul"] = "ensemble\0"
    return escapes


def test_a_patch_stays_inside_its_project(hosted: Setup) -> None:
    setup = hosted
    url = f"{setup.base}/update_ensemble?auth_project={setup.auth_project}"
    body = {"patch": PATCH, "branch": setup.branch, "latest_commit": setup.last_commit}
    before = _other_state(setup)
    for name, path in _ensemble_escapes(setup).items():
        res = requests.post(url, json=dict(body, deployment_path=path))
        _refused(name, res)
        assert _other_state(setup) == before, name

    for path in ("ensemble", "nested/app"):
        res = requests.post(url, json=dict(body, deployment_path=path))
        assert res.status_code == 200, (path, res.text)
        body["latest_commit"] = res.json()["commit"]

    # even inside the project, the path is relative to it
    inside = os.path.join(_project_dir(setup), "ensemble")
    res = requests.post(url, json=dict(body, deployment_path=inside))
    assert res.status_code == 400, res.text


def test_an_export_stays_inside_its_project(hosted: Setup) -> None:
    setup = hosted
    url = f"{setup.base}/export"
    params = {
        "auth_project": setup.auth_project,
        "format": "deployment",
        "latest_commit": setup.last_commit,
    }
    for name, path in _ensemble_escapes(setup).items():
        res = requests.get(url, params=dict(params, deployment_path=path))
        _refused(name, res)
        assert OTHER_MARKER not in res.text, name

    for path in ("ensemble", "nested/app"):
        res = requests.get(url, params=dict(params, deployment_path=path))
        assert res.status_code == 200, (path, res.text)

    inside = os.path.join(_project_dir(setup), "ensemble")
    res = requests.get(url, params=dict(params, deployment_path=inside))
    assert res.status_code == 400, res.text


def test_a_cloudmap_stays_inside_its_project(hosted: Setup) -> None:
    setup = hosted
    url = f"{setup.base}/cloudmap?auth_project={setup.auth_project}"
    entry = {"git://example.com/r.git": {"path": "r", "name": "changed"}}
    before = _other_state(setup)
    for name, path in _escapes(setup, "cloudmap.yaml").items():
        res = requests.get(url, params={"cloudmap_path": path})
        _refused(name, res)
        res = requests.post(url, json={"cloudmap_path": path, "repositories": entry})
        _refused(name, res)
        assert _other_state(setup) == before, name

    # a file that doesn't exist yet, which the write creates without loading it
    for name, path in _escapes(setup, "new-cloudmap.yaml").items():
        res = requests.post(url, json={"cloudmap_path": path, "repositories": entry})
        _refused(name, res)
        assert not os.path.exists(os.path.join(setup.other, "new-cloudmap.yaml")), name

    for path in ("cloudmap.yaml", "nested/cloudmap.yaml"):
        res = requests.post(url, json={"cloudmap_path": path, "repositories": entry})
        assert res.status_code == 200, (path, res.text)
        res = requests.get(url, params={"cloudmap_path": path})
        assert res.status_code == 200, (path, res.text)


def _push_project(message: str) -> str:
    """Commit and push the hosted server's project, as changed."""
    repo = GitRepo(Repo("remote"))
    repo.add_all(repo.working_dir)
    repo.commit(message)
    repo.repo.git.push("origin", repo.active_branch)
    assert repo.revision
    return repo.revision


def _project_naming(other: str) -> str:
    """unfurl.yaml for a project whose only ensemble is ``other``'s."""
    return (
        "apiVersion: unfurl/v1alpha1\nkind: Project\nensembles:\n"
        f"  - file: {os.path.join(other, 'ensemble.yaml')}\n"
        "    default: true\n"
    )


def test_a_default_ensemble_stays_inside_its_project(hosted: Setup) -> None:
    """The project's own configuration can name its ensemble elsewhere: here a
    pushed unfurl.yaml whose only ensemble is another project's."""
    setup = hosted
    with open(os.path.join("remote", "unfurl.yaml"), "w") as f:
        f.write(_project_naming(setup.other))
    shutil.rmtree(os.path.join("remote", "ensemble"))
    last_commit = _push_project("the default ensemble is another project's")
    before = _other_state(setup)

    # unfurl.yaml, which loads the ensemble it names as the default
    res = requests.get(
        f"{setup.base}/export",
        params={
            "auth_project": setup.auth_project,
            "format": "environments",
            "latest_commit": last_commit,
        },
    )
    assert res.status_code == 400, res.text
    res = requests.post(
        f"{setup.base}/update_ensemble?auth_project={setup.auth_project}",
        json={"patch": PATCH, "branch": setup.branch, "latest_commit": last_commit},
    )
    assert res.status_code == 400, res.text
    assert _other_state(setup) == before


def test_a_nested_project_s_ensemble_stays_inside_its_project(hosted: Setup) -> None:
    """A patch's deployment path can name a directory with its own unfurl.yaml."""
    setup = hosted
    os.makedirs(os.path.join("remote", "nested", "project"))
    with open(os.path.join("remote", "nested", "project", "unfurl.yaml"), "w") as f:
        f.write(_project_naming(setup.other))
    last_commit = _push_project("a nested project whose ensemble is another's")
    before = _other_state(setup)

    res = requests.post(
        f"{setup.base}/update_ensemble?auth_project={setup.auth_project}",
        json={
            "patch": PATCH,
            "branch": setup.branch,
            "deployment_path": "nested/project",
            "latest_commit": last_commit,
        },
    )
    assert res.status_code == 400, res.text
    assert _other_state(setup) == before
    res = requests.post(
        f"{setup.base}/create_ensemble?auth_project={setup.auth_project}",
        json={
            "patch": [],
            "branch": setup.branch,
            "deployment_path": "nested/project",
            "latest_commit": last_commit,
        },
    )
    assert res.status_code == 400, res.text
    assert _other_state(setup) == before


def test_a_patch_is_refused_before_its_project_is_fetched(hosted: Setup) -> None:
    url = f"{hosted.base}/update_ensemble?auth_project={hosted.auth_project}"
    for name in ("absolute", "dotdot"):
        path = _escapes(hosted)[name]
        res = requests.post(
            url,
            json={
                "patch": PATCH,
                "branch": "no-such-branch",
                "deployment_path": path,
                "latest_commit": hosted.last_commit,
            },
        )
        assert res.status_code == 400, (name, res.text)
        assert "must be a path inside the project" in res.text, (name, res.text)


def _local_blueprints(other: str) -> Dict[str, str]:
    """Forms of ``blueprint_url`` that read this machine's files."""
    return {
        "absolute": other,
        "ensemble file": os.path.join(other, "ensemble.yaml"),
        "relative": "../" * 20 + other.lstrip("/"),
        "home": "~/" + os.path.basename(other),
        "file url": "file://" + other,
        "file url with host": "file://localhost" + other,
        "git+file": "git+file://" + other,
        "dot git": other + ".git",
        "fragment": other + "#main:ensemble.yaml",
        "at sign": other + "@x",
        "cloudmap": "cloudmap:other",
        "no host": "https://" + other,
        "option": "--upload-pack@localhost:x",
    }


def _create_requests(setup: Setup, blueprint_url: str) -> Iterator[requests.Response]:
    """A create of "created" from ``blueprint_url``, alone and in a batch."""
    body = {
        "patch": [],
        "branch": setup.branch,
        "latest_commit": setup.last_commit,
        "deployment_path": "created",
        "blueprint_url": blueprint_url,
    }
    yield requests.post(
        f"{setup.base}/create_ensemble?auth_project={setup.auth_project}", json=body
    )
    yield requests.post(
        f"{setup.base}/batch_patch?auth_project={setup.auth_project}",
        json={
            "branch": setup.branch,
            "latest_commit": setup.last_commit,
            "requests": [dict(body, endpoint="create_ensemble")],
        },
    )


def test_a_blueprint_url_names_a_remote_repository(hosted: Setup) -> None:
    setup = hosted
    before = _other_state(setup)
    pushed = Repo("remote.git").head.commit.hexsha
    for name, blueprint_url in _local_blueprints(setup.other).items():
        for res in _create_requests(setup, blueprint_url):
            assert res.status_code == 400, (name, res.text)
            assert "blueprint_url" in res.text, (name, res.text)
    assert _other_state(setup) == before
    assert Repo("remote.git").head.commit.hexsha == pushed
    assert not os.path.exists(os.path.join(_project_dir(setup), "created"))


def test_a_remote_blueprint_url_creates_the_deployment(hosted: Setup) -> None:
    from tests.server_utils import _wait_for_new_commit
    from tests.test_repo import _http_server, _serve_git

    setup = hosted
    served = os.path.abspath("served-blueprints")
    os.makedirs(served)
    Repo.clone_from(setup.other, os.path.join(served, "other.git"), bare=True)
    pushed = Repo("remote.git").head.commit.hexsha
    with _http_server(lambda handler: _serve_git(handler, served)) as port:
        blueprint_url = f"http://127.0.0.1:{port}/other.git#:ensemble.yaml"
        res = next(_create_requests(setup, blueprint_url))
        assert res.status_code == 200, res.text
        _wait_for_new_commit("remote.git", pushed)
    created = Repo("remote.git").git.show("HEAD:created/ensemble.yaml")
    assert OTHER_MARKER in created


def test_a_deployment_path_name_stays_inside_its_project(hosted: Setup) -> None:
    setup = hosted
    url = f"{setup.base}/update_environment?auth_project={setup.auth_project}"
    for name, path in _escapes(setup).items():
        if name in LINKS:
            continue  # a plain file inside the clone
        patch = [{"__typename": "DeploymentPath", "name": path, "default": True}]
        res = requests.post(
            url,
            json={
                "patch": patch,
                "branch": setup.branch,
                "latest_commit": setup.last_commit,
            },
        )
        assert res.status_code == 400, (name, res.text)
    with open(os.path.join(_project_dir(setup), "unfurl.yaml")) as f:
        assert setup.other not in f.read()


def test_gui_mode_serves_the_user_s_own_files(gui: Setup) -> None:
    """Including an ensemble registered outside the project."""
    export = f"{gui.base}/export"
    params = {
        "auth_project": gui.auth_project,
        "format": "deployment",
        "latest_commit": gui.last_commit,
    }
    for name, path in _escapes(gui).items():
        res = requests.get(export, params=dict(params, deployment_path=path))
        assert res.status_code == 200, (name, res.text)
        assert OTHER_MARKER in res.text, name

    patch = [{"__typename": "DeploymentPath", "name": _escapes(gui)["dotdot"]}]
    res = requests.post(
        f"{gui.base}/update_environment?auth_project={gui.auth_project}",
        json={"patch": patch, "branch": gui.branch, "latest_commit": gui.last_commit},
    )
    assert res.status_code == 200, res.text

    after = gui._replace(last_commit=res.json()["commit"])
    res = next(_create_requests(after, os.path.join(gui.other, "ensemble.yaml")))
    assert res.status_code == 200, res.text


def test_a_link_out_of_the_root_is_outside_it(tmp_path: Path) -> None:
    """Hosted clones hold no links, so the realpath check is tested directly."""
    from unfurl.server.serve import _is_relative_inside, _resolves_inside

    root, other = tmp_path / "root", tmp_path / "other"
    (root / "nested").mkdir(parents=True)
    other.mkdir()
    (root / "escape").symlink_to(other)
    (root / "via").symlink_to(tmp_path)
    (root / "inside").symlink_to(root / "nested")
    assert _is_relative_inside("nested", str(root))
    assert _is_relative_inside("inside", str(root))
    assert _is_relative_inside("", str(root))
    assert not _is_relative_inside("escape", str(root))
    assert not _is_relative_inside("via/other", str(root))
    assert not _is_relative_inside("../other", str(root))
    assert not _is_relative_inside(str(root / "nested"), str(root))
    assert not _is_relative_inside("nested\0", str(root))
    assert not _resolves_inside(str(other / "ensemble.yaml"), str(root))


def test_listed_deployments_stay_inside_the_project(hosted: Setup) -> None:
    """An export of every deployment the project's unfurl.yaml lists."""
    setup = hosted
    config = os.path.join("remote", "unfurl.yaml")
    yaml = YAML()
    with open(config) as f:
        doc = yaml.load(f)
    # an environment lists them as deployments
    for ensemble in doc["ensembles"]:
        ensemble["environment"] = "defaults"
    doc["ensembles"].append(
        {"file": os.path.join(setup.other, "ensemble.yaml"), "environment": "defaults"}
    )
    with open(config, "w") as f:
        yaml.dump(doc, f)
    last_commit = _push_project("lists another project's ensemble")

    res = requests.get(
        f"{setup.base}/export",
        params={
            "auth_project": setup.auth_project,
            "format": "environments",
            "include_all_deployments": "1",
            "latest_commit": last_commit,
        },
    )
    assert res.status_code == 200, res.text
    assert OTHER_MARKER not in res.text
    deployments = res.json()["deployments"]
    assert [d for d in deployments if "error" in d], deployments
    assert [d for d in deployments if "error" not in d], deployments


def test_a_link_in_the_clone_stays_inside_its_project(hosted: Setup) -> None:
    """A link in the server's clone, which checks out committed links as files."""
    setup = hosted
    export = f"{setup.base}/export"
    params = {
        "auth_project": setup.auth_project,
        "format": "deployment",
        "latest_commit": setup.last_commit,
    }
    res = requests.get(export, params=dict(params, deployment_path="ensemble"))
    assert res.status_code == 200, res.text
    os.symlink(setup.other, os.path.join(_project_dir(setup), "planted"))
    before = _other_state(setup)

    res = requests.get(export, params=dict(params, deployment_path="planted"))
    assert res.status_code == 400, res.text
    res = requests.post(
        f"{setup.base}/update_ensemble?auth_project={setup.auth_project}",
        json={
            "patch": PATCH,
            "branch": setup.branch,
            "deployment_path": "planted",
            "latest_commit": setup.last_commit,
        },
    )
    assert res.status_code == 400, res.text
    assert _other_state(setup) == before


def test_a_remote_git_url_is_told_from_a_local_one() -> None:
    from unfurl.server.endpoints import _is_remote_git_url

    for url in (
        "https://unfurl.cloud/group/project.git",
        "https://unfurl.cloud/group/project.git#main:ensemble.yaml",
        "git+https://unfurl.cloud/group/project",
        "git+ssh://git@unfurl.cloud/group/project",
        "ssh://git@unfurl.cloud/group/project",
        "git://unfurl.cloud/group/project",
        "git@github.com:group/project.git",
    ):
        assert _is_remote_git_url(url), url
    for url in _local_blueprints("/srv/other").values():
        assert not _is_remote_git_url(url), url


def test_a_refused_repository_credential_stays_out_of_responses_and_logs(
    hosted: Setup,
) -> None:
    """An import from a repository whose host refuses its credential fails
    with the credential in neither the response nor the server's logs."""
    from base64 import b64encode
    from urllib.parse import quote

    from tests.test_repo import (
        DEP_USER,
        _challenge,
        _dependency_ensemble,
        _http_server,
    )

    setup = hosted
    wrong = "wr0ng=d3p+t"
    sent = []

    def refuse(handler):
        sent.append(handler.headers.get("Authorization"))
        _challenge(handler)

    with _http_server(refuse) as port:
        url = f"http://127.0.0.1:{port}/dep.git"
        with open(os.path.join("remote", "ensemble", "ensemble.yaml"), "w") as f:
            f.write(_dependency_ensemble(url, True, wrong))
        last = _push_project("import from a repository that refuses its credential")
        res = requests.get(
            f"{setup.base}/export",
            params={
                "auth_project": setup.auth_project,
                "format": "deployment",
                "branch": setup.branch,
                "latest_commit": last,
            },
        )
    assert res.status_code == 500 and "types.yaml" in res.text, res.text
    basic = b64encode(f"{DEP_USER}:{wrong}".encode()).decode()
    assert f"Basic {basic}" in sent
    assert setup.logs
    logs = ""
    for log in setup.logs:
        with open(log) as f:
            logs += f.read()
    assert "types.yaml" in logs
    for secret in (wrong, quote(wrong, safe=""), basic):
        assert secret not in res.text
        assert secret not in logs
