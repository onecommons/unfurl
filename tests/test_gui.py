"""How `unfurl serve --gui` resolves the projects it is asked for.

Two things it used to get wrong, both about where a repository is allowed
to live:

* a project with no ensembles could not resolve a project path at all,
  because `_get_repo` routed every clone through
  `Manifest.find_or_clone_from_url`, which needs a manifest to build its
  import resolver. Package rules are the only thing that path was wanted
  for here, so the replacement applies them off the environment context
  and these tests pin that they still are;
* a `localRepositories` entry pointing outside the served project was
  rejected rather than used. The project doing the serving is trusted and
  its entries apply; a project it serves is not, and gets `safe_mode`,
  where the same entry is ignored.
"""

import os
import subprocess
import urllib.parse
from typing import Optional

import pytest
import requests
from click.testing import CliRunner

from unfurl.localenv import LocalEnv
from git import Repo
from unfurl.repo import GitRepo
from unfurl.server import gui
from unfurl.server import serve
from unfurl.server.serve import app
from unfurl.yamlloader import yaml
from tests.utils import init_project

# the server fixtures live with the other server tests
from tests.server_utils import HOST, _start_gui_server, _terminate_process


def _make_git_repo(path) -> str:
    """A real repo with one commit, usable as a clone source."""
    path.mkdir(parents=True, exist_ok=True)
    run = lambda *a: subprocess.run(a, cwd=str(path), check=True, capture_output=True)
    run("git", "init", "-q", "-b", "main")
    run("git", "config", "user.email", "test@example.com")
    run("git", "config", "user.name", "Test")
    (path / "README.md").write_text("source\n")
    run("git", "add", "README.md")
    run("git", "commit", "-q", "-m", "initial")
    return str(path)


def _localenv_without_ensemble(tmp_path, package_rules: Optional[str] = None):
    project = tmp_path / "project"
    project.mkdir()
    unfurl_yaml = project / "unfurl.yaml"
    variables = ""
    if package_rules:
        variables = (
            "\nenvironments:\n"
            "  defaults:\n"
            "    variables:\n"
            f"      UNFURL_PACKAGE_RULES: {package_rules!r}\n"
        )
    unfurl_yaml.write_text("apiVersion: unfurl/v1.0.0\nkind: Project\n" + variables)
    local_env = LocalEnv(str(unfurl_yaml), can_be_empty=True)
    assert not local_env.manifestPath, "fixture must have no ensemble"
    return local_env


def _server_context():
    """The minimum app config `get_remote_refs_cached` reads.

    `configure_app` sets these in a real server; a bare app context has
    neither, and the tag lookup raises KeyError before reaching git.
    """
    ctx = app.app_context()
    ctx.push()
    app.config.setdefault("UNFURL_LOCAL_PROJECTS", {})
    app.config["UNFURL_CLOUD_SERVER"] = "https://unfurl.cloud"
    app.config["CACHE_DEFAULT_REMOTE_TAGS_TIMEOUT"] = 300
    return ctx


def test_package_rule_rewrites_url_without_an_ensemble(tmp_path):
    """A rule pointing a package id at a local repo must be honoured.

    Asserting on the resolved working_dir rather than on "something was
    cloned": without the rule the url would stay `example.com/pkg` and
    resolve somewhere else entirely.
    """
    source = _make_git_repo(tmp_path / "source")
    local_env = _localenv_without_ensemble(
        tmp_path, package_rules=f"example.com/pkg file://{source}"
    )

    ctx = _server_context()
    try:
        repo = gui._find_or_clone_no_ensemble("https://example.com/pkg", local_env)
    finally:
        ctx.pop()

    assert repo is not None, "the package rule should have resolved to the local repo"
    assert os.path.realpath(repo.working_dir).startswith(
        os.path.realpath(str(tmp_path))
    ), repo.working_dir
    assert os.path.isfile(os.path.join(repo.working_dir, "README.md"))


def test_already_cloned_repo_is_found_without_network(tmp_path):
    """The find-first branch: an url already in workingDirs needs no clone."""
    source = _make_git_repo(tmp_path / "source")
    local_env = _localenv_without_ensemble(tmp_path)
    url = f"file://{source}"
    # register it the way a previous clone would have
    local_env.find_or_create_working_dir(url)

    ctx = _server_context()
    try:
        repo = gui._find_or_clone_no_ensemble(url, local_env)
    finally:
        ctx.pop()
    assert repo is not None
    assert os.path.isfile(os.path.join(repo.working_dir, "README.md"))


def test_to_environments_without_an_ensemble(tmp_path):
    """`to_environments` must work on a project that has no ensemble.

    It synthesizes a `YamlManifest` for that case, and a synthetic manifest
    has no `repo` -- so nothing in the shared export path may depend on
    one. This is the same project shape the gui serves above.
    """
    from unfurl.to_json import to_environments

    # An environment must be declared: to_environments loops over
    # project.contexts, so without one the synthetic-manifest branch is
    # never reached and this would pass vacuously.
    project = tmp_path / "project"
    project.mkdir()
    (project / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\n"
        "kind: Project\n"
        "environments:\n"
        "  staging:\n"
        "    variables:\n"
        "      EXAMPLE: value\n"
    )
    local_env = LocalEnv(str(project / "unfurl.yaml"), can_be_empty=True)
    assert not local_env.manifestPath, "fixture must have no ensemble"

    db = to_environments(local_env)
    env = db["DeploymentEnvironment"]["staging"]
    # to_environments catches per-environment failures and stores
    # {"error": ...} under the same key, so presence proves nothing --
    # the absence of that key is what says the export actually ran.
    assert "error" not in env, env.get("details")
    assert env["name"] == "staging"
    assert "connections" in env and "instances" in env


def test_the_stand_in_providers_type_is_hidden(tmp_path):
    """The types derived from it, such as a cloud account's, stay visible."""
    from unfurl.to_json import to_environments

    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\n"
        "kind: Project\n"
        "environments:\n"
        "  no-provider: {}\n"
        "  aws:\n"
        "    connections:\n"
        "      primary_provider:\n"
        "        type: unfurl.relationships.ConnectsTo.AWSAccount\n"
    )
    db = to_environments(LocalEnv(str(tmp_path / "unfurl.yaml"), can_be_empty=True))

    def visibility(environment: str, connection: str) -> str:
        template = db["DeploymentEnvironment"][environment]["connections"][connection]
        return db["ResourceType"][template["type"]]["visibility"]

    assert visibility("no-provider", "_default_provider") == "hidden"
    assert visibility("aws", "primary_provider") == "inherit"


def _add_local_repository(project_root: str, path: str, url: str) -> None:
    """Set a `localRepositories` entry in a project's unfurl.yaml.

    Loaded and re-dumped rather than appended: `unfurl init` leaves the file
    ending inside a commented-out `environments:` block with no trailing
    newline, so appended top-level keys get absorbed into it.
    """
    unfurl_yaml = os.path.join(project_root, "unfurl.yaml")
    with open(unfurl_yaml) as f:
        config = yaml.load(f)
    config.setdefault("localRepositories", {})[path] = {"url": url}
    with open(unfurl_yaml, "w") as f:
        yaml.dump(config, f)


def _read_log(path: str) -> str:
    with open(path, "r", errors="replace") as f:
        return f.read()


def test_gui_local_repository_outside_project():
    """`unfurl serve --gui` resolves a localRepositories entry outside the project.

    The scenario: a project served with --gui declares

        localRepositories:
          /path/to/onecommons/std:
            url: https://unfurl.cloud/onecommons/std

    and the browser asks for that project. This used to fail with
    "<path> not allowed outside of project" -- the path confinement applied
    to the project being served rather than to the one doing the serving.
    Now the entry is honoured and the local checkout is used instead of
    cloning.

    The other half is the contrast: an *upstream* project is untrusted, so
    `_make_readonly_localenv` gives it `safe_mode` and the same yaml in its
    own unfurl.yaml is ignored with a warning. The gui's own project is not
    loaded that way, so its entry still applies.

    `remote:<git-url>` is used as the project path because in gui mode it
    bypasses treating the id as a cloud-server project, which keeps this
    test off the network.
    """
    runner = CliRunner()
    p = None
    with runner.isolated_filesystem():
        try:
            # The repository the gui project points at. It is an unfurl
            # project itself, and carries the same kind of entry -- pointing
            # further out -- so the safe_mode branch has something to ignore.
            init_project(
                runner, args=["init", "--empty", "upstream"], env=dict(UNFURL_HOME="")
            )
            upstream_root = os.path.abspath("upstream")
            outside_upstream = os.path.abspath("elsewhere")
            os.makedirs(outside_upstream)
            _add_local_repository(
                upstream_root, outside_upstream, "https://example.com/elsewhere.git"
            )
            upstream_repo = GitRepo(Repo(upstream_root))
            upstream_repo.add_all(upstream_root)
            upstream_repo.commit("add localRepositories")

            # The project served with --gui, pointing at the one above.
            init_project(
                runner, args=["init", "--empty", "guiproject"], env=dict(UNFURL_HOME="")
            )
            gui_root = os.path.abspath("guiproject")
            _add_local_repository(gui_root, upstream_root, f"file://{upstream_root}")
            gui_repo = GitRepo(Repo(gui_root))
            gui_repo.add_all(gui_root)
            gui_repo.commit("add localRepositories")

            p, port = _start_gui_server(gui_root, name="localrepos")

            project_path = f"remote:file://{upstream_root}"
            url = (
                f"http://{HOST}:{port}/api/v4/projects/"
                f"{urllib.parse.quote(project_path, safe='/')}"
                "/repository/branches"
            )
            res = requests.get(url)
            assert res.status_code == 200, f"{res.status_code}: {res.text}"
            branches = res.json()
            assert branches, res.text
            assert branches[0]["commit"]["id"] == upstream_repo.revision

            # one branch, by name
            res = requests.get(f"{url}/{branches[0]['name']}")
            assert res.status_code == 200, f"{res.status_code}: {res.text}"
            assert res.json() == branches[0]
            assert requests.get(f"{url}/feature/missing").status_code == 404
            upstream_repo.repo.git.checkout("-b", "feature/x")
            res = requests.get(f"{url}/feature/x")
            assert res.status_code == 200, f"{res.status_code}: {res.text}"
            assert res.json()["name"] == "feature/x"
            upstream_repo.repo.git.checkout(branches[0]["name"])

            log = _read_log(p._py_log_file)
            # the bug this fixes
            assert "not allowed outside of project" not in log, log[-4000:]
            # it used the checkout rather than cloning it
            assert not os.path.isdir(os.path.join(gui_root, "upstream")), (
                "should have resolved the local repository, not cloned"
            )
            # ...and the gui project's own entry was honoured, which is only
            # meaningful because the same yaml is ignored below.
            assert "Ignoring localRepositories entry" not in log, log[-4000:]

            # Now export the upstream project. `_make_readonly_localenv` loads
            # it with safe_mode, so *its* localRepositories entry -- pointing
            # at `elsewhere`, outside itself -- must be dropped with a warning.
            res = requests.get(
                f"http://{HOST}:{port}/export",
                params={"auth_project": project_path, "format": "blueprint"},
            )
            assert res.status_code == 200, f"{res.status_code}: {res.text}"
            log = _read_log(p._py_log_file)
            assert "Ignoring localRepositories entry outside of project" in log, log[
                -4000:
            ]
            assert outside_upstream in log, log[-4000:]
        finally:
            if p:
                _terminate_process(p)


@pytest.mark.parametrize("upstream", [True, False])
def test_the_local_ui_can_turn_the_cloudmap_off(tmp_path, monkeypatch, upstream):
    """``cloudmaps.enabled: false`` makes ``gon.cloudmap`` false, so the
    front end reads no cloud map, upstream or not."""
    import json
    from types import SimpleNamespace

    import yaml as pyyaml

    cloudmaps: dict = {"enabled": False}
    if upstream:
        cloudmaps["servers"] = {"cloudmap": {"url": "https://up.example/"}}
    (tmp_path / "unfurl.yaml").write_text(
        pyyaml.safe_dump(
            {
                "apiVersion": "unfurl/v1.0.0",
                "kind": "Project",
                "environments": {"defaults": {"cloudmaps": cloudmaps}},
            }
        )
    )
    local_env = LocalEnv(str(tmp_path), homePath="", can_be_empty=True)
    monkeypatch.setitem(app.config, "UNFURL_LOCAL_ENV", local_env)
    with app.app_context():
        params = gui._cloudmap_params(
            "user/dashboard", SimpleNamespace(working_dir=str(tmp_path))
        )
    assert params is False
    page = gui.dashboard_template.render(
        home_project="user/dashboard", working_dir_project="", cloudmap=params
    )
    (line,) = [line for line in page.splitlines() if "gon.cloudmap =" in line]
    assert json.loads(line.split("=", 1)[1]) is False


@pytest.mark.parametrize(
    "upstream, home_project, has_file, expected",
    [
        (True, "user/dashboard", True, ("user/dashboard", "cloudmap.yaml")),
        (True, "user/dashboard", False, ("user/dashboard", None)),
        (True, None, True, (None, None)),
        # the upstream knows no checkout of this machine's
        (True, "local:/tmp/ufsv", True, (None, None)),
        (False, "user/dashboard", True, (None, None)),
    ],
)
def test_the_local_ui_tells_the_front_end_how_to_read_the_cloudmap(
    tmp_path, monkeypatch, upstream, home_project, has_file, expected
):
    """``gon.cloudmap`` names the dashboard, and its cloudmap.yaml if it has
    one, only when an upstream cloud map server is configured, so that
    otherwise the front end's read names no project and this server answers
    it from its own cloud map."""
    import json
    from types import SimpleNamespace

    environment = {"cloudmaps": {"servers": {"cloudmap": {"url": "https://up.example/"}}}}
    import yaml as pyyaml

    (tmp_path / "unfurl.yaml").write_text(
        pyyaml.safe_dump(
            {
                "apiVersion": "unfurl/v1.0.0",
                "kind": "Project",
                "environments": {"defaults": environment if upstream else {}},
            }
        )
    )
    if has_file:
        (tmp_path / "cloudmap.yaml").write_text("apiVersion: unfurl/v1.0.0\nkind: CloudMap\n")
    local_env = LocalEnv(str(tmp_path), homePath="", can_be_empty=True)
    monkeypatch.setitem(app.config, "UNFURL_LOCAL_ENV", local_env)
    with app.app_context():
        params = gui._cloudmap_params(home_project, SimpleNamespace(working_dir=str(tmp_path)))
    assert params == dict(auth_project=expected[0], branch=None, file_path=expected[1])
    page = gui.dashboard_template.render(
        home_project=home_project, working_dir_project="", cloudmap=params
    )
    (line,) = [line for line in page.splitlines() if "gon.cloudmap =" in line]
    assert json.loads(line.split("=", 1)[1]) == params


@pytest.mark.parametrize(
    "init_args, page", [(["init"], "dashboard"), (["init", "--empty"], "project")]
)
def test_dev_mode_page_takes_its_head_from_the_dev_server(
    tmp_path, monkeypatch, init_args, page
):
    """With UNFURL_GUI_WEBPACK_ORIGIN set, each page's <head> is the dev
    server's own build of that page, which alone names its entry and CSS."""
    from types import SimpleNamespace

    requested = []

    def dev_server_get(url, **kwargs):
        requested.append(url)
        name = url.rsplit("/", 1)[1].removesuffix(".html")
        return SimpleNamespace(
            status_code=200,
            text=f'<html><head><script src="/js/{name}.js"></script></head></html>',
        )

    monkeypatch.setattr(gui.requests, "get", dev_server_get)
    runner = CliRunner()
    with runner.isolated_filesystem(temp_dir=tmp_path):
        init_project(runner, args=init_args + ["proj"], env=dict(UNFURL_HOME=""))
        local_env = LocalEnv("proj", homePath="", can_be_empty=True)
        ctx = _server_context()
        try:
            html = gui.serve_project_page(
                "", local_env, "http://localhost:8080", str(tmp_path)
            )
        finally:
            ctx.pop()
    assert requested == [f"http://localhost:8080/{page}.html"]
    assert f'<script src="/js/{page}.js"></script>' in html


def test_dev_server_proxy_asks_only_for_encodings_requests_decodes(monkeypatch):
    """requests decodes the body and the Content-Encoding header is dropped, so
    forwarding the browser's "br" passed brotli bytes through as the body."""
    from types import SimpleNamespace

    sent = {}

    def dev_server_request(**kwargs):
        sent.update(kwargs)
        return SimpleNamespace(
            content=b"", status_code=200, raw=SimpleNamespace(headers={})
        )

    monkeypatch.setattr(gui.requests, "request", dev_server_request)
    with app.test_request_context(
        "/js/project.js", headers={"Accept-Encoding": "gzip, deflate, br, zstd"}
    ):
        gui.proxy_request("http://localhost:8080/js/project.js")
    assert "accept-encoding" not in {k.lower() for k in sent["headers"]}
