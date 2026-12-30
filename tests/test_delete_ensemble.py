"""`EnsembleDeletion` without the server, as a CLI command would run it."""

import os
from pathlib import Path
from typing import List, Optional

import pytest
from git import Repo
from ruamel.yaml import YAML

from click.testing import CliRunner

from tests.server_utils import ENSEMBLE_STUB, init_ensembles_project, tracked_files
from unfurl.__main__ import cli
from unfurl.delete_ensemble import DeleteRefused, EnsembleDeletion
from unfurl.localenv import LocalEnv, Project


def _project(tmp_path):
    path = str(tmp_path / "project")
    repo = init_ensembles_project(
        path,
        [{"file": "dep1/ensemble.yaml"}, {"file": "dep2/ensemble.yaml"}],
        {"dep1/ensemble.yaml": ENSEMBLE_STUB, "dep2/ensemble.yaml": ENSEMBLE_STUB},
    )
    project = LocalEnv(path, "", can_be_empty=True).project
    assert project
    return path, repo, project


def test_a_local_commit_removes_the_entry_and_the_files(tmp_path):
    path, repo, project = _project(tmp_path)
    deletion = EnsembleDeletion(project, repo, ["dep1"])

    assert deletion.run(lambda: bool(repo.commit("delete dep1")))

    assert deletion.folders[0].files_deleted == 1
    assert tracked_files(path) == ["dep2/ensemble.yaml", "unfurl.yaml"]
    assert [e["file"] for e in project.localConfig.ensembles] == ["dep2/ensemble.yaml"]
    assert Repo(path).git.status("--porcelain") == ""


def test_a_failed_commit_restores_the_entry_and_the_files(tmp_path):
    path, repo, project = _project(tmp_path)
    start = Repo(path).head.commit.hexsha

    assert not EnsembleDeletion(project, repo, ["dep1"]).run(lambda: False)

    assert Repo(path).head.commit.hexsha == start
    assert Repo(path).git.status("--porcelain") == ""
    assert os.path.exists(os.path.join(path, "dep1", "ensemble.yaml"))
    assert len(project.localConfig.ensembles) == 2


def test_a_refusal_changes_nothing(tmp_path):
    path, repo, project = _project(tmp_path)
    with pytest.raises(DeleteRefused) as refused:
        EnsembleDeletion(project, repo, ["dep*"])
    assert refused.value.code == "BAD_REQUEST"
    assert Repo(path).git.status("--porcelain") == ""


def test_a_failed_commit_restores_an_untracked_unfurl_yaml(tmp_path):
    """git refuses a checkout naming a path it doesn't know; the folders come back anyway."""
    path, repo, project = _project(tmp_path)
    git_repo = Repo(path)
    git_repo.git.rm("-q", "--cached", "unfurl.yaml")
    git_repo.git.commit("-q", "-m", "untrack unfurl.yaml")
    with open(os.path.join(path, "unfurl.yaml")) as f:
        before = f.read()

    assert not EnsembleDeletion(project, repo, ["dep1"]).run(lambda: False)

    assert os.path.exists(os.path.join(path, "dep1", "ensemble.yaml"))
    assert git_repo.git.status("--porcelain") == "?? unfurl.yaml"
    with open(os.path.join(path, "unfurl.yaml")) as f:
        assert f.read() == before


def test_a_failed_commit_in_a_dirty_repository_restores_unfurl_yaml(tmp_path):
    path, repo, project = _project(tmp_path)
    with open(os.path.join(path, "dep2", "ensemble.yaml"), "a") as f:
        f.write("# edited\n")
    with open(os.path.join(path, "unfurl.yaml")) as f:
        before = f.read()

    def commit() -> bool:
        raise RuntimeError("commit failed")

    with pytest.raises(RuntimeError):
        EnsembleDeletion(project, repo, ["dep1"]).run(commit)

    with open(os.path.join(path, "unfurl.yaml")) as f:
        assert f.read() == before
    assert len(project.localConfig.ensembles) == 2
    assert Repo(path).git.status("--porcelain") == " M dep2/ensemble.yaml"


@pytest.mark.parametrize(
    "name,registered",
    [("ensemble.yaml", False), ("ensemble.yaml", True), ("other.yaml", True)],
)
def test_an_ensemble_at_the_top_of_the_project_is_refused(tmp_path, name, registered):
    path = str(tmp_path / "project")
    repo = init_ensembles_project(
        path, [{"file": name}] if registered else [], {name: ENSEMBLE_STUB}
    )
    project = LocalEnv(path, "", can_be_empty=True).project
    assert project
    with pytest.raises(DeleteRefused, match="must be in a folder inside the project"):
        EnsembleDeletion(project, repo, [name])
    assert tracked_files(path) == sorted([name, "unfurl.yaml"])


@pytest.mark.parametrize("target", ["dep/one", "dep/one/other.yaml"])
def test_an_ensemble_with_its_own_settings_is_deleted(tmp_path, monkeypatch, target):
    monkeypatch.chdir(tmp_path)
    for args in (["init", "p"], ["clone", "--existing", "p", "p/" + target]):
        result = CliRunner().invoke(cli, ["--home", "", *args])
        assert result.exit_code == 0, result.output
    assert os.path.isfile("p/dep/one/unfurl.yaml")
    assert os.path.isfile("p/dep/one/local/unfurl.yaml")
    project = LocalEnv("p", "", can_be_empty=True).project
    assert project
    repo = project.project_repoview.gitrepo
    assert repo

    deletion = EnsembleDeletion(project, repo, [target])
    assert deletion.run(lambda: bool(repo.commit("delete it")))

    assert not [path for path in tracked_files("p") if path.startswith("dep/")]
    assert Repo("p").git.status("--porcelain") == ""


def test_a_project_with_another_ensemble_in_the_folder_is_refused(tmp_path):
    path = str(tmp_path / "project")
    repo = init_ensembles_project(
        path,
        [{"file": "dep1/ensemble.yaml"}],
        {
            "dep1/ensemble.yaml": ENSEMBLE_STUB,
            "dep1/unfurl.yaml": "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n- file: other/ensemble.yaml\n",
            "dep1/other/ensemble.yaml": ENSEMBLE_STUB,
        },
    )
    project = LocalEnv(path, "", can_be_empty=True).project
    assert project
    with pytest.raises(DeleteRefused, match="another project's"):
        EnsembleDeletion(project, repo, ["dep1"])


def _cli(*args: str) -> None:
    result = CliRunner().invoke(cli, ["--home", "", *args])
    assert result.exit_code == 0, result.output


def _raw_files(folder: str, key: str) -> List[Optional[list]]:
    """What the project's own file and its private one have for ``key``."""
    values = []
    for path in ("unfurl.yaml", "local/unfurl.yaml"):
        with open(os.path.join(folder, path)) as f:
            value = YAML(typ="safe").load(f).get(key)
        values.append(value and [v["file"] for v in value] if key == "ensembles" else value and list(value))
    return values


@pytest.fixture
def private_and_tracked(tmp_path, monkeypatch):
    """A project with an ensemble in its own repository, which is only in the private file."""
    monkeypatch.chdir(tmp_path)
    _cli("init", "--empty", "p")
    _cli("clone", "p", "p/private")
    _cli("clone", "--mono", "p", "p/tracked")
    assert _raw_files("p", "ensembles") == [["tracked/ensemble.yaml"], ["private/ensemble.yaml"]]
    project = Project("p/unfurl.yaml")
    repo = project.project_repoview.gitrepo
    assert repo
    return project, repo


def _commit(repo) -> bool:
    if repo.is_dirty():
        repo.commit("delete it")
    return True


def test_a_private_record_is_removed_from_the_private_file(private_and_tracked):
    project, repo = private_and_tracked
    head = repo.revision
    deletion = EnsembleDeletion(project, repo, ["private"])
    assert deletion.run(lambda: _commit(repo))
    assert _raw_files("p", "ensembles") == [["tracked/ensemble.yaml"], []]
    assert repo.revision == head and not repo.is_dirty()
    assert os.path.isfile("p/private/ensemble.yaml")
    # and it's still gone when loaded again
    assert [e["file"] for e in Project("p/unfurl.yaml").localConfig.ensembles] == ["tracked/ensemble.yaml"]


def test_private_records_stay_out_of_the_tracked_file(private_and_tracked):
    project, repo = private_and_tracked
    assert EnsembleDeletion(project, repo, ["tracked"]).run(lambda: _commit(repo))
    assert _raw_files("p", "ensembles") == [[], ["private/ensemble.yaml"]]


@pytest.mark.parametrize("name", ["private", "tracked"])
def test_a_failed_commit_restores_both_files(private_and_tracked, name):
    project, repo = private_and_tracked
    files = [Path("p/unfurl.yaml"), Path("p/local/unfurl.yaml")]
    before = [path.read_bytes() for path in files]
    assert not EnsembleDeletion(project, repo, [name]).run(lambda: False)
    is_same = [path.read_bytes() for path in files] == before
    assert is_same
    assert not repo.is_dirty()
    assert len(project.localConfig.ensembles) == 2


def _register_repository(project: Project, folder: str) -> None:
    """Add the ``localRepositories`` record that Unfurl keeps for a project in its own repository."""
    project.register_project(Project(os.path.join(folder, "unfurl.yaml")), save=True)


def test_the_ensemble_s_local_repository_is_removed(private_and_tracked):
    project, repo = private_and_tracked
    _cli("init", "--empty", "other")
    _register_repository(project, "p/private")
    _register_repository(project, "other")
    paths = [os.path.join(os.path.abspath(name), "") for name in ("p/private", "other")]
    assert _raw_files("p", "localRepositories") == [None, paths]
    repo.commit("register", True)

    project = Project("p/unfurl.yaml")
    assert EnsembleDeletion(project, repo, ["private"]).run(lambda: _commit(repo))
    assert _raw_files("p", "localRepositories") == [None, paths[1:]]


@pytest.mark.parametrize("key", ["project", "managedBy"])
def test_a_local_repository_that_another_ensemble_needs_is_kept(private_and_tracked, key):
    project, repo = private_and_tracked
    _register_repository(project, "p/private")
    (record,) = Project("p/unfurl.yaml").localConfig.localRepositories.values()
    project.localConfig.config.config["ensembles"].append(
        {"file": "second/ensemble.yaml", key: record["project"]}
    )
    project.localConfig.config.save()
    repo.commit("register", True)

    project = Project("p/unfurl.yaml")
    assert EnsembleDeletion(project, repo, ["private"]).run(lambda: _commit(repo))
    assert _raw_files("p", "localRepositories") == [None, [os.path.join(os.path.abspath("p/private"), "")]]


def test_the_repository_of_the_managing_project_is_removed(private_and_tracked):
    project, repo = private_and_tracked
    _cli("init", "--empty", "other")
    project.register_ensemble(
        os.path.abspath("p/tracked/ensemble.yaml"), managedBy=Project("other/unfurl.yaml")
    )
    repo.commit("register", True)
    assert _raw_files("p", "localRepositories")[1]

    project = Project("p/unfurl.yaml")
    assert EnsembleDeletion(project, repo, ["tracked"]).run(lambda: _commit(repo))
    assert _raw_files("p", "localRepositories") == [None, {}]
