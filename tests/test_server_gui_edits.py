"""What the local GUI exports after a file changes while its server runs."""

import json
import os
import subprocess
import sys
import time
from typing import Any, Dict, Iterator, List, Optional

import pytest
import requests
import tosca.loader
from click.testing import CliRunner
from flask_caching import Cache
from git import Repo
from werkzeug.test import TestResponse

from tests.server_utils import (
    HOST,
    RERUN_ON_SERVER_ERROR,
    _start_gui_server,
    _terminate_process,
)
from tests.utils import init_project
from unfurl.localenv import LocalConfig, LocalEnv
from unfurl.localenv import Project as UnfurlProject
from unfurl.repo import GitRepo
from unfurl.server import serve as server
from unfurl.yamlmanifest import YamlManifest
from unfurl.yamlloader import YamlConfig, files_changed, stamp_files, yaml

pytestmark = RERUN_ON_SERVER_ERROR

ENSEMBLE = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    +include: {template}
status: {{}}
"""

TEMPLATE = """\
tosca_definitions_version: tosca_simple_unfurl_1_0_0
imports:
  - types.yaml
topology_template:
  node_templates:
    one: {type: Mine}
"""

TYPES = """\
tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  Mine:
    derived_from: tosca.nodes.Root
    properties:
      first: {type: string, default: a}
"""

PYTHON_TEMPLATE = """\
import tosca
from .helper import LABEL

class Thing(tosca.nodes.Root):
    label: str = LABEL

thing = Thing()
"""

IMPORTS_YML = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
environment:
  external:
    other:
      instance: root
      manifest:
        file: ../yml/ensemble.yaml
spec:
  service_template:
    topology_template:
      node_templates:
        user: {type: tosca.nodes.Root}
status: {}
"""


PROJECT_YML = """\
apiVersion: unfurl/v1.0.0
kind: Project
+?include-local: local/unfurl.yaml
environments:
  defaults: {}
ensembles:
  - {file: deployments/yml/ensemble.yaml, environment: defaults}
  - {file: deployments/py/ensemble.yaml, environment: defaults}
  - {file: deployments/importer/ensemble.yaml, environment: defaults}
  - {file: deployments/own/ensemble.yaml, environment: defaults}
"""

LOCAL_YML = """\
apiVersion: unfurl/v1.0.0
kind: Project
environments:
  localenv: {}
"""

STATUS = """\
status:
  readyState: {local: ok, effective: ok}
lastJob:
  changeId: A0CC1RbAAAAA
  startTime: 2026-12-27-10-00-00
  specDigest: abc
  readyState: {local: ok, effective: ok}
"""


class Project:
    def __init__(self, root: str):
        self.root = root
        self.port = 0

    def path(self, name: str) -> str:
        return os.path.join(self.root, name)

    def write(self, name: str, text: str) -> None:
        os.makedirs(os.path.dirname(self.path(name)), exist_ok=True)
        with open(self.path(name), "w") as f:
            f.write(text)

    def replace(self, name: str, old: str, new: str) -> None:
        with open(self.path(name)) as f:
            text = f.read()
        assert text.count(old) == 1, (name, old)
        self.write(name, text.replace(old, new))

    def add_environment(self, name: str, environment: str) -> None:
        config: Dict[str, object] = dict(apiVersion="unfurl/v1.0.0", kind="Project")
        if os.path.exists(self.path(name)):
            with open(self.path(name)) as f:
                config = yaml.load(f)
        environments = config.get("environments") or {}
        assert isinstance(environments, dict)
        config["environments"] = {
            **environments,
            environment: dict(variables=dict(A="b")),
        }
        os.makedirs(os.path.dirname(self.path(name)), exist_ok=True)
        with open(self.path(name), "w") as f:
            yaml.dump(config, f)

    def read(self, name: str) -> str:
        with open(self.path(name)) as f:
            return f.read()

    @property
    def revision(self) -> str:
        with Repo(self.root) as repo:  # closes its git processes
            return GitRepo(repo).revision

    def commit(self) -> None:
        repo = GitRepo(Repo(self.root))
        repo.add_all(self.root)
        repo.commit("changed")

    def request(
        self, deployment: str = "", suffix: str = "-dirty"
    ) -> requests.Response:
        """Export ``deployment``, or the environments, as the GUI does with uncommitted changes."""
        params = dict(
            format="deployment" if deployment else "environments",
            auth_project=f"local:{self.root}",
            latest_commit=f"{self.revision}{suffix}",
        )
        if deployment:
            params["deployment_path"] = f"deployments/{deployment}/ensemble.yaml"
        return requests.get(
            f"http://{HOST}:{self.port}/export", params=params, timeout=60
        )

    def export(self, deployment: str = "") -> str:
        res = self.request(deployment)
        assert res.status_code == 200, res.text
        return res.text


@pytest.fixture
def project() -> Iterator[Project]:
    runner = CliRunner()
    process = None
    with runner.isolated_filesystem():
        init_project(
            runner,
            args=["init", "--mono", "--var", "VAULT_PASSWORD", "", "served"],
            env=dict(UNFURL_HOME=""),
        )
        project = Project(os.path.abspath("served"))
        for name, text in {
            "yml/ensemble.yaml": ENSEMBLE.format(template="template.yaml"),
            "yml/template.yaml": TEMPLATE,
            "yml/types.yaml": TYPES,
            "py/ensemble.yaml": ENSEMBLE.format(template="template.py"),
            "py/template.py": PYTHON_TEMPLATE,
            "py/helper.py": "LABEL = 'first'\n",
            "importer/ensemble.yaml": IMPORTS_YML,
        }.items():
            project.write(f"deployments/{name}", text)
        project.commit()
        try:
            process, project.port = _start_gui_server(project.root, name="edits")
            yield project
        finally:
            if process:
                _terminate_process(process)


def test_an_export_shows_an_edited_template(project: Project):
    missed: List[str] = []
    for deployment, name, old, new, marker in [
        ("yml", "types.yaml", "first:", "second:", "second"),
        ("yml", "template.yaml", "one: {", "added: {", "added"),
        ("py", "template.py", "thing = Thing()", "renamed = Thing()", "renamed"),
        ("py", "helper.py", "'first'", "'relabelled'", "relabelled"),
    ]:
        assert marker not in project.export(deployment)
        project.replace(f"deployments/{deployment}/{name}", old, new)
        if marker not in project.export(deployment):
            missed.append(name)
    assert not missed


def test_an_export_shows_an_edited_project_file(project: Project):
    local = project.path("local/unfurl.yaml")
    if os.path.exists(local):
        os.remove(local)
    missed: List[str] = []
    for name, environment in [
        ("unfurl.yaml", "inproject"),
        ("local/unfurl.yaml", "created"),
        ("local/unfurl.yaml", "edited"),
    ]:
        assert environment not in project.export()
        project.add_environment(name, environment)
        if environment not in project.export():
            missed.append(environment)
    assert not missed

    os.remove(local)
    exported = project.export()
    assert "inproject" in exported
    assert "created" not in exported


def test_a_project_file_with_an_error_is_loaded_once_it_is_fixed(project: Project):
    project.export()
    with open(project.path("unfurl.yaml")) as f:
        original = f.read()
    project.write("unfurl.yaml", "environments: [\n")
    assert project.request().status_code == 500
    project.write("unfurl.yaml", original)
    project.add_environment("unfurl.yaml", "afterwards")
    assert "afterwards" in project.export()


def test_an_export_shows_a_commit_in_another_local_project(tmp_path):
    served, other = (
        Project(str(tmp_path / "served")),
        Project(str(tmp_path / "served/other")),
    )
    for project in (other, served):
        project.add_environment("unfurl.yaml", "first")
        project.write(".gitignore", "other/\nlocal/\n")
        Repo.init(project.root)
        project.commit()
    process, other.port = _start_gui_server(served.root, name="other")
    try:
        assert "first" in other.request(suffix="").text
        other.add_environment("unfurl.yaml", "second")
        other.commit()
        res = other.request(suffix="")
        assert res.status_code == 200 and "second" in res.text, res.text
    finally:
        _terminate_process(process)


def test_an_edit_during_the_load_counts_as_a_change(tmp_path, monkeypatch):
    project = Project(str(tmp_path))
    project.add_environment("unfurl.yaml", "first")
    load = LocalConfig.__init__

    def load_then_edit(self: LocalConfig, *args, **kw) -> None:
        load(self, *args, **kw)
        project.add_environment("unfurl.yaml", "second")

    monkeypatch.setattr(LocalConfig, "__init__", load_then_edit)
    loaded = UnfurlProject(project.root)
    monkeypatch.undo()
    assert loaded.config_changed()
    loaded.reload()
    assert "second" in loaded.contexts
    assert not loaded.config_changed()


def test_an_export_loads_an_imported_ensemble_again(project: Project):
    project.export("importer")
    project.write("deployments/yml/ensemble.yaml", "spec: [\n")
    assert project.request("importer").status_code == 500


def test_refresh_updates_the_environments_a_nested_project_inherits(tmp_path):
    outer = Project(str(tmp_path / "outer"))
    outer.add_environment("unfurl.yaml", "first")
    outer.add_environment("nested/unfurl.yaml", "own")
    ensemble = "nested/ensemble/ensemble.yaml"
    outer.write(ensemble, "apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec: {}\n")
    local_env = LocalEnv(outer.path(ensemble), homePath=outer.path("unfurl.yaml"))

    def environments() -> Dict[str, dict]:
        assert local_env.project
        return local_env.project.contexts

    assert {"first", "own"} <= set(environments())
    config = local_env.config

    local_env.refresh()
    assert local_env.config is config, "nothing changed"

    outer.add_environment("unfurl.yaml", "second")
    local_env.refresh()
    assert {"first", "second", "own"} <= set(environments())

    outer.add_environment("nested/unfurl.yaml", "third")
    local_env.refresh()
    assert {"second", "own", "third"} <= set(environments())
    assert local_env.project and local_env.config is local_env.project.localConfig


def test_a_config_lists_the_files_it_was_loaded_from(tmp_path):
    main = tmp_path / "main.yaml"
    main.write_text("+include: included.yaml\n+?include: optional.yaml\n")
    (tmp_path / "included.yaml").write_text("a: 1\n")
    config = YamlConfig(path=str(main), validate=False)
    names = [os.path.basename(path) for path in config.get_files()]
    assert sorted(names) == ["included.yaml", "main.yaml", "optional.yaml"]


@pytest.mark.parametrize("change", ["same time", "same size", "delete", "create", None])
def test_files_changed(tmp_path, change: Optional[str]):
    path = tmp_path / "file"
    path.write_text("one")
    missing = tmp_path / "missing"
    stamps = stamp_files([str(path), str(missing)])
    stamp = stamps[str(path)]
    assert stamp
    if change == "same time":
        path.write_text("three")
        os.utime(path, ns=(stamp[0], stamp[0]))
    elif change == "same size":
        path.write_text("two")
        os.utime(path, ns=(1, 1))
    elif change == "delete":
        path.unlink()
    elif change == "create":
        missing.write_text("")
    assert files_changed(stamps) == bool(change)


class Exports(Project):
    """A project whose exports are requested from the server's app in this process."""

    def __init__(self, root: str):
        super().__init__(root)
        self.made: List[str] = []

    def get(self, name: str = "", suffix: str = "", **params: str) -> TestResponse:
        """Export the deployment ``name``, or the environments."""
        query = dict(
            format="deployment" if name else "environments",
            auth_project=f"local:{self.root}",
            latest_commit=f"{self.revision}{suffix}",
        )
        if name:
            query["deployment_path"] = f"deployments/{name}/ensemble.yaml"
        query.update(params)
        res = server.app.test_client().get("/export", query_string=query)
        assert res.status_code == 200, res.get_data(as_text=True)
        return res

    def settle(self) -> None:
        """Wait until the project's files are old enough for an export to be saved."""
        time.sleep(0.05)

    def makes(self, name: str = "", suffix: str = "") -> List[str]:
        """The exports the server had to make to answer a request."""
        self.made.clear()
        self.get(name, suffix)
        return list(self.made)


@pytest.fixture
def exports(tmp_path, monkeypatch) -> Iterator[Exports]:
    project = Exports(os.path.realpath(tmp_path / "served"))
    for name, text in {
        "yml/ensemble.yaml": ENSEMBLE.format(template="template.yaml"),
        "yml/template.yaml": TEMPLATE,
        "yml/types.yaml": TYPES,
        "py/ensemble.yaml": ENSEMBLE.format(template="template.py"),
        "py/template.py": PYTHON_TEMPLATE,
        "py/helper.py": "LABEL = 'first'\n",
        "importer/ensemble.yaml": IMPORTS_YML,
        "own/ensemble.yaml": ENSEMBLE.format(template="template.yaml"),
        "own/template.yaml": TEMPLATE,
        "own/types.yaml": TYPES,
    }.items():
        project.write(f"deployments/{name}", text)
    project.write("README.md", "one\n")
    project.write(".gitignore", "local/\n__pycache__/\ndeployments/own/\n")
    project.write("unfurl.yaml", PROJECT_YML)
    for folder in ("deployments/own", ""):
        Repo.init(project.path(folder))
        Project(project.path(folder)).commit()

    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_SERVE_PATH", project.root)
    monkeypatch.setattr(tosca.loader, "FORCE_SAFE_MODE", "1")
    config = dict(server.app.config)
    monkeypatch.setattr(server, "_cache", None)
    server.app.config["CACHE_TYPE"] = "simple"
    monkeypatch.setattr(server, "_cache", Cache(server.app))
    real = server._do_export

    def do_export(project_id, requested_format, deployment_path, *args):
        project.made.append(
            os.path.basename(os.path.dirname(deployment_path)) or requested_format
        )
        return real(project_id, requested_format, deployment_path, *args)

    monkeypatch.setattr(server, "_do_export", do_export)
    try:
        server.app.config.update(
            UNFURL_OPTIONS=dict(home=""),
            UNFURL_CLONE_ROOT=str(tmp_path / "clones"),
            UNFURL_CLOUD_SERVER="https://unfurl.cloud",
            UNFURL_SECRET=None,
            CACHE_DEFAULT_PULL_TIMEOUT=120,
            CACHE_DEFAULT_REMOTE_TAGS_TIMEOUT=300,
            CACHE_CONTROL_SERVE_STALE=0,
        )
        local_env = server.set_current_ensemble_git_url(gui=True)
        assert local_env
        server.set_local_projects(local_env, str(tmp_path / "clones"), True)
        server.app.config["UNFURL_GUI_MODE"] = local_env
        project.settle()
        yield project
    finally:
        server.app.config.clear()
        server.app.config.update(config)


ALL = ["", "yml", "py", "importer", "own"]


@pytest.mark.parametrize("suffix", ["", "-dirty"])
def test_an_export_is_reused_until_one_of_its_files_changes(
    exports: Exports, suffix: str
):
    def made() -> List[str]:
        exports.settle()
        return [name for name in ALL if exports.makes(name, suffix)]

    assert made() == ALL
    assert made() == []

    exports.write("README.md", "two\n")
    exports.write("deployments/yml/unrelated.yaml", "a: 1\n")
    assert made() == []

    exports.replace("deployments/yml/types.yaml", "first:", "second:")
    assert made() == ["yml", "importer"]
    assert "second" in exports.get("yml", suffix).get_data(as_text=True)

    exports.replace("deployments/py/helper.py", "'first'", "'relabelled'")
    assert made() == ["py"]
    assert "relabelled" in exports.get("py", suffix).get_data(as_text=True)

    exports.write("local/unfurl.yaml", LOCAL_YML)
    assert made() == ALL
    assert "localenv" in exports.get("", suffix).get_data(as_text=True)
    assert made() == []


def test_a_deploy_only_exports_its_ensemble_again(exports: Exports):
    """What a deploy from the CLI does: it saves ensemble.yaml and doesn't commit."""
    for name in ALL:
        exports.get(name)
    exports.replace("deployments/yml/ensemble.yaml", "status: {}", STATUS)
    exports.settle()
    # importer imports it
    assert [name for name in ALL if exports.makes(name)] == ["yml", "importer"]
    deployment = exports.get("yml").get_json()["Deployment"]["yml"]
    assert deployment["status"] == 1, deployment


def test_a_commit_in_a_deployments_own_repository_exports_it_again(exports: Exports):
    before = exports.get("own").get_json()
    exports.replace("deployments/own/template.yaml", "one: {", "added: {")
    Project(exports.path("deployments/own")).commit()
    after = exports.get("own")
    assert "added" in after.get_data(as_text=True)
    assert (
        after.get_json()["latest_commit"] == before["latest_commit"] == exports.revision
    )


def test_committing_an_ensemble_updates_its_commit_time(exports: Exports):
    def commit_time() -> str:
        templates = exports.get("yml").get_json()["DeploymentTemplate"].values()
        (found,) = {t["commitTime"] for t in templates if "commitTime" in t}
        return found

    before = commit_time()
    exports.replace("deployments/yml/ensemble.yaml", "status: {}", STATUS)
    assert commit_time() == before
    time.sleep(1.1)  # a commit's time is in seconds
    exports.commit()
    assert commit_time() > before


def test_the_commit_reported_is_the_projects_now(exports: Exports):
    def reported(suffix: str = "") -> str:
        exports.settle()
        res = exports.get("yml", suffix)
        assert res.headers["Cache-Control"] == "no-store"
        assert "Etag" not in res.headers
        return res.get_json()["latest_commit"]

    first = exports.revision
    assert reported() == first
    exports.made.clear()
    exports.write("README.md", "two\n")
    assert reported() == f"{first}-dirty"
    exports.commit()
    assert exports.revision != first
    assert reported() == exports.revision
    assert reported("-dirty") == exports.revision, "a page from before the commit"
    assert exports.made == [], "reused each time"


def test_an_export_of_all_deployments_reuses_them(exports: Exports):
    res = exports.get(include_all_deployments="1")
    assert len(res.get_json()["deployments"]) == 4
    exports.settle()
    exports.replace("deployments/yml/types.yaml", "first:", "second:")
    exports.made.clear()
    again = exports.get(include_all_deployments="1")
    assert exports.made == ["yml", "importer"]
    assert "second" in json.dumps(again.get_json()["deployments"])
    assert "deployments" not in exports.get().get_json(), (
        "the saved export isn't modified"
    )


def test_an_export_made_during_an_edit_isnt_saved(exports: Exports, monkeypatch):
    load_changes = YamlManifest.load_changes

    def edit_then_load(self: YamlManifest, *args) -> bool:
        if os.path.dirname(self.path or "").endswith("yml"):
            # the imported ensemble has been read, but not recorded yet
            exports.replace("deployments/yml/ensemble.yaml", "status: {}", STATUS)
        return load_changes(self, *args)

    monkeypatch.setattr(YamlManifest, "load_changes", edit_then_load)
    assert exports.makes("importer") == ["importer"]
    monkeypatch.setattr(YamlManifest, "load_changes", load_changes)
    assert "status: {}" not in exports.read("deployments/yml/ensemble.yaml")
    exports.settle()
    assert exports.makes("importer") == ["importer"]
    assert exports.makes("importer") == []


def test_an_export_from_another_process_isnt_used(exports: Exports, monkeypatch):
    exports.get("yml")
    exports.settle()
    assert exports.makes("yml") == []
    monkeypatch.setattr(server, "_process_id", "another")
    assert exports.makes("yml") == ["yml"]


def test_creating_a_file_an_export_looked_for(exports: Exports):
    """A project in the ensemble's folder, an optional include, a default ensemble."""
    exports.replace(
        "deployments/yml/ensemble.yaml",
        "kind: Ensemble\n",
        "kind: Ensemble\n+?include: more.yaml\n",
    )
    for created, name, text in [
        ("deployments/yml/more.yaml", "yml", "kind: Ensemble\n"),
        ("deployments/py/unfurl.yaml", "py", PROJECT_YML.partition("ensembles:")[0]),
        (
            "ensemble/ensemble.yaml",
            "",
            ENSEMBLE.format(template="../deployments/yml/template.yaml"),
        ),
    ]:
        exports.settle()
        exports.get(name)
        assert exports.makes(name) == [], created
        exports.write(created, text)
        assert exports.makes(name), created


_opened: Optional[List[str]] = None


def _record_opened(event: str, args: tuple) -> None:
    if _opened is not None and event in ("open", "os.listdir", "os.scandir"):
        if args and isinstance(args[0], str):
            _opened.append(os.path.realpath(args[0]))


def test_every_file_an_export_opens_is_recorded(exports: Exports, monkeypatch):
    global _opened
    recorded: List[str] = []
    save = server.ValueFromFiles.__new__

    def record(cls, process, files, *args):
        recorded.extend(os.path.realpath(path) for path in files)
        return save(cls, process, files, *args)

    monkeypatch.setattr(server.ValueFromFiles, "__new__", record)
    sys.addaudithook(_record_opened)  # it can't be removed
    exports.write("deployments/yml/jobs.tsv", "")
    exports.settle()
    # the server writes a .gitignore in tosca_repositories, to link to repositories
    ignored = (".git", "__pycache__", ".gitignore")
    # the second time, parsed files come from the loader's cache
    for name in [*ALL, *ALL]:
        recorded.clear()
        server.assert_not_none(server.get_cache()).clear()
        _opened = []
        try:
            exports.get(name)
        finally:
            opened, _opened = _opened, None
        in_project = {
            os.path.relpath(path, exports.root)
            for path in opened
            if path.startswith(exports.root + os.sep)
        }
        read = {
            path
            for path in in_project
            if not set(path.split(os.sep)).intersection(ignored)
        }
        assert read or not name, "the hook works"
        missing = read - {os.path.relpath(path, exports.root) for path in recorded}
        assert not missing, (name, missing)


def test_exports_for_different_environments_are_different(exports: Exports):
    exports.write("local/unfurl.yaml", LOCAL_YML)
    exports.settle()
    exports.made.clear()
    for environment in ("defaults", "localenv", "defaults", "localenv"):
        exports.get("yml", environment=environment)
    assert exports.made == ["yml", "yml"]


def test_a_blueprint_is_reused_until_one_of_its_files_changes(exports: Exports):
    def names() -> List[str]:
        exports.settle()
        exports.made.clear()
        exported = exports.get(format="blueprint").get_json()
        return list(exported["ResourceType"])

    exports.write("service_template.yaml", TEMPLATE)
    exports.write("types.yaml", TYPES)
    first = names()
    assert exports.made == ["blueprint"]
    assert names() == first
    assert exports.made == []

    # it's used instead of service_template.yaml
    exports.write(
        "ensemble-template.yaml", ENSEMBLE.format(template="deployments/py/template.py")
    )
    assert names() != first
    assert exports.made == ["blueprint"]


def test_types_added_to_a_response_arent_saved(exports: Exports, monkeypatch):
    from unfurl.server import cache as server_cache

    exports.write("service_template.yaml", TEMPLATE)
    exports.write("types.yaml", TYPES)
    exports.settle()
    added = {"Added": {"name": "Added"}}
    monkeypatch.setattr(server_cache, "get_cloudmap_types", lambda *args: (None, added))

    def types(**params: str) -> Dict[str, Any]:
        query = dict(
            auth_project=f"local:{exports.root}", latest_commit=exports.revision
        )
        res = server.app.test_client().get("/types", query_string={**query, **params})
        assert res.status_code == 200, res.get_data(as_text=True)
        return res.get_json()["ResourceType"]

    assert "Added" in types(cloudmap="some/cloudmap")
    assert "Added" not in types()
    assert "Added" in types(cloudmap="some/cloudmap")
    assert exports.made == ["blueprint"]


def test_a_template_that_reads_other_files(exports: Exports, monkeypatch):
    """An export uses the template the CLI generated, until the CLI generates it again."""
    exports.write(
        "deployments/py/template.py",
        "import os\nimport tosca\n"
        f"found = os.path.exists({exports.path('marker')!r})\n"
        "class Mine(tosca.nodes.Root):\n"
        "    label: str = 'with marker' if found else 'no marker'\n"
        "one = Mine()\n",
    )

    def load_with_cli() -> None:
        with monkeypatch.context() as patch:
            patch.setattr(tosca.loader, "FORCE_SAFE_MODE", "")
            path = exports.path("deployments/py/ensemble.yaml")
            LocalEnv(path, homePath="").get_manifest(skip_validation=True)

    load_with_cli()
    exports.settle()
    assert exports.makes("py") == ["py"]
    assert exports.makes("py") == []
    assert "no marker" in exports.get("py").get_data(as_text=True)

    exports.write("marker", "")
    load_with_cli()
    exports.settle()
    assert exports.makes("py") == ["py"]
    assert "with marker" in exports.get("py").get_data(as_text=True)


def test_an_environment_pickled_without_files_read(exports: Exports):
    """One that an earlier version of Unfurl saved can still be a parent."""
    local_env = server.app.config["UNFURL_GUI_MODE"]
    state = local_env.__getstate__()
    assert "files_read" not in state
    restored = LocalEnv.__new__(LocalEnv)
    restored.__setstate__(state)
    path = exports.path("deployments/yml/ensemble.yaml")
    child = LocalEnv(path, parent=restored, readonly=True)
    assert child.files_read is restored.files_read


def test_a_reused_export_skips_the_garbage_collection(exports: Exports, monkeypatch):
    def git_processes() -> int:
        found = subprocess.run(
            ["pgrep", "-P", str(os.getpid()), "-x", "git"], capture_output=True
        )
        return len(found.stdout.split())

    collected: List[str] = []
    monkeypatch.setattr(server.gc, "collect", lambda: collected.append("collected"))
    exports.get("yml")
    exports.get()
    assert len(collected) == 2
    running = git_processes()
    for _ in range(5):
        exports.get("yml")
        exports.get()
        assert git_processes() <= running
    assert exports.made == ["yml", "environments"]
    assert len(collected) == 2
