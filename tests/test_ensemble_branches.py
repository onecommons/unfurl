"""An ensemble on a branch of its project's repository that is unrelated to the main one."""

import os
from pathlib import Path
from typing import Iterator, List

import pytest
from click.testing import CliRunner, Result
from git import Repo
from ruamel.yaml import YAML

from unfurl.__main__ import cli
from unfurl.localenv import LocalEnv
from unfurl.repo import GitRepo

BRANCH = "environments/defaults/one"

# git reads it from project.git: Unfurl ignores the revision in a file: url
URL = "https://unfurl.test/project.git"

BLUEPRINT = """
import tosca


class Thing(tosca.nodes.Root):
    pass


thing = Thing()
"""


def _run(*args: str) -> Result:
    result = CliRunner().invoke(cli, ["--home", "", *args])
    assert result.exit_code == 0, result.output
    return result


def _register(config: str, file: str) -> None:
    """Record in the project file ``config`` that the ensemble ``file`` is on BRANCH."""
    yaml = YAML()
    path = Path(config)
    doc = yaml.load(path)
    doc["ensembles"] = [dict(file=file, alias="one", branch=BRANCH)]
    yaml.dump(doc, path)


def _name_blueprint_branch(ensemble: Path) -> None:
    text = ensemble.read_text()
    assert f"{URL}#:." in text
    ensemble.write_text(text.replace(f"{URL}#:.", f"{URL}#main:."))


def _checkouts(folder: str) -> List[Path]:
    """The repositories cloned into ``folder``."""
    return [p for p in Path(folder).iterdir() if p.is_dir() and (p / ".git").exists()]


def _has_node(ensemble: str, name: str) -> bool:
    manifest = LocalEnv(ensemble, "").get_manifest()
    assert manifest.tosca
    return bool(manifest.tosca.get_template(name))


@pytest.fixture(params=["ensemble.yaml", "other.yaml"])
def name(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def project(name: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Repo]:
    """A project with an ensemble on BRANCH, checked out as the worktree ``project/one``."""
    with CliRunner().isolated_filesystem():
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv(
            "GIT_CONFIG_KEY_0",
            f"url.{Path('project.git').resolve().as_uri()}.insteadOf",
        )
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", URL)
        _run("init", "--empty", "--var", "VAULT_PASSWORD", "", "project")
        repo = Repo("project")
        Path("project/service_template.py").write_text(BLUEPRINT)
        repo.git.add(".")
        repo.git.commit("-m", "Add blueprint")
        repo.clone(os.path.abspath("project.git"), bare=True)
        repo.create_remote("origin", URL)

        os.chdir("project")
        _run("clone", "--var", "VAULT_PASSWORD", "", ".", f"one/{name}")
        os.chdir("..")
        separate = Repo("project/one")
        _register("project/one/unfurl.yaml", name)
        separate.git.commit("-am", "Record the branch")
        repo.git.fetch(separate.working_dir, f"HEAD:refs/heads/{BRANCH}")
        os.rename("project/one", "separate")
        repo.git.worktree("add", "one", BRANCH)
        _register("project/unfurl.yaml", f"one/{name}")
        repo.git.commit("-am", "Add the ensemble")
        # as if both branches had been pushed
        Repo("project.git").git.fetch(repo.working_dir, "+refs/heads/*:refs/heads/*")
        yield repo


def test_a_worktree_uses_the_blueprint_checked_out_in_the_project(
    project: Repo, name: str
) -> None:
    project.git.checkout("-b", "feature")
    Path("project/service_template.py").write_text(BLUEPRINT + "extra = Thing()\n")
    project.git.commit("-am", "Change the blueprint")
    assert _has_node(f"project/one/{name}", "extra")
    os.chdir("project")
    _run("plan", "one")
    assert _checkouts("one") == []
    assert project.active_branch.name == "feature"
    assert Repo("one").active_branch.name == BRANCH


@pytest.mark.parametrize("named", [False, True])
def test_a_clone_of_only_the_ensemble_s_branch_gets_the_blueprint(
    project: Repo, name: str, named: bool
) -> None:
    clone = Repo.clone_from(URL, "alone", branch=BRANCH, single_branch=True)
    if named:
        _name_blueprint_branch(Path("alone", name))
        clone.git.commit("-am", "Name the blueprint's branch")
    assert _has_node(f"alone/{name}", "thing")
    assert clone.active_branch.name == BRANCH
    assert not clone.is_dirty()
    (blueprint,) = _checkouts("alone")
    assert Repo(blueprint).active_branch.name == "main"


def test_each_branch_has_its_own_initial_revision(project: Repo) -> None:
    main = GitRepo(project).get_initial_revision()
    assert main == project.git.rev_list("--max-parents=0", "main")
    one = GitRepo(Repo("project/one")).get_initial_revision()
    assert one == project.git.rev_list("--max-parents=0", BRANCH)
    assert one != main


def test_a_shallow_clone_s_initial_revision_is_the_tagged_commit(project: Repo) -> None:
    shallow = Repo.clone_from(Path("project").resolve().as_uri(), "shallow", depth=1)
    shallow.git.fetch("origin", "tag", "INITIAL", "--depth=1")
    assert (
        GitRepo(shallow).get_initial_revision()
        == GitRepo(project).get_initial_revision()
    )
