"""What the local GUI exports after a file changes while its server runs."""

import os
from typing import Dict, Iterator, List, Optional

import pytest
import requests
from click.testing import CliRunner
from git import Repo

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
            latest_commit=f"{GitRepo(Repo(self.root)).revision}{suffix}",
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
    server = None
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
            server, project.port = _start_gui_server(project.root, name="edits")
            yield project
        finally:
            if server:
                _terminate_process(server)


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
    server, other.port = _start_gui_server(served.root, name="other")
    try:
        assert "first" in other.request(suffix="").text
        other.add_environment("unfurl.yaml", "second")
        other.commit()
        res = other.request(suffix="")
        assert res.status_code == 200 and "second" in res.text, res.text
    finally:
        _terminate_process(server)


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
