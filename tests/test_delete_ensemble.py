"""`EnsembleDeletion` without the server, as a CLI command would run it."""

import os

import pytest
from git import Repo

from click.testing import CliRunner

from tests.server_utils import ENSEMBLE_STUB, init_ensembles_project, tracked_files
from unfurl.__main__ import cli
from unfurl.delete_ensemble import DeleteRefused, EnsembleDeletion
from unfurl.localenv import LocalEnv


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
