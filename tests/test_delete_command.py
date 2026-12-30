"""`unfurl delete`"""

import os
import shlex
import shutil
from pathlib import Path
from typing import List

import pytest
from click.testing import CliRunner, Result
from git import GitConfigParser, Repo
from ruamel.yaml import YAML

from unfurl.__main__ import cli
from unfurl.localenv import LocalEnv, Project

ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        thing:
          type: tosca:Root
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Template
                  inputs:
                    done: {status: ok}
                delete:
                  implementation: Template
                  inputs:
                    done: {status: absent}
"""
NESTED = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  Component:
    derived_from: tosca.nodes.Root
topology_template:
  substitution_mappings:
    node: main
  node_templates:
    main:
      type: Component
      requirements: [{dependency: inner}]
    inner:
      type: tosca:Root
      interfaces:
        Standard:
          operations:
            configure:
              implementation: Template
              inputs:
                done: {status: ok}
"""
OUTER = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - file: nested.yaml
    topology_template:
      node_templates:
        outer:
          type: Component
          directives: [substitute]
"""
LAYOUTS = ["--existing", "--mono", "--ensemble-branch"]


def _invoke(*args: str) -> Result:
    return CliRunner().invoke(cli, ["--home", "", *args])


def _run(*args: str) -> str:
    result = _invoke(*args)
    assert result.exit_code == 0, result.output
    return result.output


def _refused(*args: str) -> str:
    """The error of a command that must change nothing."""
    before = _state()
    result = _invoke(*args)
    assert result.exit_code != 0
    assert _state() == before
    return str(result.exception)


def _state() -> List[str]:
    repo = Repo(".")
    refs = [line for line in repo.git.for_each_ref().splitlines() if "refs/remotes" not in line]
    return [*refs, repo.git.status("--porcelain"), repo.git.worktree("list")]


def _recorded() -> List[str]:
    found: List[str] = []
    for path in ("unfurl.yaml", "local/unfurl.yaml"):
        if os.path.exists(path):
            contents = YAML(typ="safe").load(Path(path))
            found.extend(tpl["file"] for tpl in contents.get("ensembles") or [])
            found.extend(contents.get("localRepositories") or [])
    return found


def _is_clean() -> bool:
    return not Repo(".").is_dirty(untracked_files=True)


@pytest.fixture(autouse=True)
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gitconfig = str(tmp_path / "gitconfig")
    with GitConfigParser(gitconfig, read_only=False) as config:
        config.set_value("user", "name", "test")
        config.set_value("user", "email", "test@example.com")
        config.set_value("init", "defaultBranch", "main")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", gitconfig)
    monkeypatch.chdir(tmp_path)
    _run("init", "--empty", "p")
    monkeypatch.chdir("p")


@pytest.fixture
def remote() -> Repo:
    remote = Repo.init("../remote.git", bare=True)
    Repo(".").create_remote("origin", os.path.abspath("../remote.git"))
    Repo(".").git.push("-u", "origin", "HEAD")
    return remote


def _create(*args: str) -> None:
    _run("clone", *args, ".", "env/one")


def _branches(repo: Repo) -> List[str]:
    return repo.git.for_each_ref("--format=%(refname:short)", "refs/heads", "refs/tags/deleted").splitlines()


@pytest.mark.parametrize("option", LAYOUTS)
def test_it_removes_the_record_and_the_files_in_one_commit(option: str) -> None:
    _create(option)
    count = int(Repo(".").git.rev_list("--count", "HEAD"))
    _run("delete", "--approve", "env/one")
    assert not _recorded()
    assert int(Repo(".").git.rev_list("--count", "HEAD")) == count + 1
    assert not Repo(".").git.ls_files("env")
    assert not os.path.exists("env/one/ensemble.yaml")
    assert _is_clean()


def test_an_ensemble_in_its_own_repository_keeps_its_files() -> None:
    _create()
    head = Repo(".").head.commit
    output = _run("delete", "--approve", "env/one")
    assert os.path.abspath("env/one") in output
    assert not _recorded()
    assert Repo(".").head.commit == head
    assert Repo("env/one").git.ls_files("ensemble.yaml")


@pytest.mark.parametrize("option", ["--existing", "--ensemble-branch"])
def test_it_keeps_the_vault_password_and_git_ignores_it(option: str) -> None:
    # so that only the ensemble's own .gitignore covers it
    Path(".gitignore").write_text("/local\n")
    Repo(".").git.commit("-am", "ignore less")
    _create(option)
    private = Path("env/one/local/unfurl.yaml")
    before = private.read_bytes()
    output = _run("delete", "--approve", "env/one")
    is_same = private.read_bytes() == before
    assert is_same
    assert "still in" in output and "local" in output
    assert not Repo(".").git.status("--porcelain", "-uall", "--", "env")


def test_it_removes_empty_folders() -> None:
    _create("--mono")
    _run("delete", "--approve", "env/one")
    assert not os.path.exists("env")


def test_it_tags_the_branch() -> None:
    for expected in ("deleted/env/one", "deleted/env/one-2"):
        _create("--ensemble-branch")
        revision = Repo(".").commit("env/one")
        _run("delete", "--approve", "env/one")
        shutil.rmtree("env")
        assert "env/one" not in _branches(Repo("."))
        assert Repo(".").commit(f"refs/tags/{expected}") == revision
    _create("--ensemble-branch")
    _run("delete", "--approve", "--no-tag", "env/one")
    assert _branches(Repo(".")) == ["main", "deleted/env/one", "deleted/env/one-2"]


def test_a_branch_can_be_restored() -> None:
    _create("--ensemble-branch")
    encrypted = LocalEnv("env/one", "").get_vault().encrypt("a secret")
    output = _run("delete", "--approve", "env/one")
    commands = [line.split() for line in output.splitlines() if line.startswith("  git ")]
    assert len(commands) == 2
    for command in commands:
        Repo(".").git.execute([*command, *(["--no-edit"] if "revert" in command else [])])
    assert LocalEnv("env/one", "").get_manifest()
    assert Repo("env/one").active_branch.name == "env/one"
    assert LocalEnv("env/one", "").get_vault().decrypt(encrypted) == b"a secret"
    assert _is_clean()


@pytest.mark.parametrize("option", LAYOUTS)
@pytest.mark.parametrize("ignore", ["", "/local\n__pycache__\n"])
def test_an_ensemble_can_be_created_again(option: str, ignore: str) -> None:
    if ignore:  # only the ensemble's own .gitignore covers its private files
        Path(".gitignore").write_text(ignore)
        Repo(".").git.commit("-am", "ignore less")
    _create(option)
    _run("delete", "--approve", "env/one")
    shutil.rmtree("env", ignore_errors=True)
    for again in LAYOUTS:
        _create(again)
        assert _recorded() == ["env/one/ensemble.yaml"]
        assert LocalEnv("env/one", "").get_manifest()
        if again == "--ensemble-branch":
            assert Repo("env/one").git.ls_files("ensemble.yaml")
        else:
            assert Repo(".").git.ls_files("env/one/ensemble.yaml")
            Path("env/one/added").touch()
            assert "env/one/added" in Repo(".").untracked_files
            os.remove("env/one/added")
        _run("delete", "--approve", "env/one")
        shutil.rmtree("env", ignore_errors=True)
        assert _is_clean()


@pytest.mark.parametrize("option", LAYOUTS)
def test_it_refuses_if_resources_are_live(option: str) -> None:
    _create(option)
    Path("env/one/ensemble.yaml").write_text(ENSEMBLE)
    _run("deploy", "--approve", "--commit", "--dirty=ok", "env/one")
    error = _refused("delete", "--approve", "env/one")
    assert "thing" in error and "unfurl teardown" in error

    _run("teardown", "--approve", "--commit", "env/one")
    _run("delete", "--approve", "env/one")
    assert not _recorded()


def test_a_failed_deploy_counts_as_live() -> None:
    _create("--mono")
    # it doesn't report a change, so the instance has no "created" field
    operation = """configure:
                  implementation: Template
                  inputs:
                    done: {status: ok}"""
    assert operation in ENSEMBLE
    failing = ENSEMBLE.replace(operation, 'configure: "false"')
    Path("env/one/ensemble.yaml").write_text(failing)
    _invoke("deploy", "--approve", "--commit", "--dirty=ok", "env/one")
    Repo(".").git.add("env")
    Repo(".").git.commit("--allow-empty", "-m", "failed")
    root = LocalEnv("env/one", "").get_manifest().rootResource
    assert root and root.instances[0].created is None
    assert "thing" in _refused("delete", "--approve", "env/one")


def test_live_resources_in_a_nested_topology() -> None:
    _create("--mono")
    Path("env/one/nested.yaml").write_text(NESTED)
    Path("env/one/ensemble.yaml").write_text(OUTER)
    _run("deploy", "--approve", "--dirty=ok", "env/one")
    Repo(".").git.add("env")
    Repo(".").git.commit("--allow-empty", "-m", "deployed")
    assert "outer:inner" in _refused("delete", "--approve", "env/one")


@pytest.mark.parametrize("option", LAYOUTS)
@pytest.mark.parametrize("dirty", [False, True])
def test_a_rejected_commit_changes_nothing(option: str, dirty: bool) -> None:
    Path("notes").write_text("one\n")
    Repo(".").git.add("notes")
    Repo(".").git.commit("-m", "notes")
    _create(option)
    if dirty:
        Path("notes").write_text("two\n")
    hook = Path(".git/hooks/pre-commit")
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    files = [Path("unfurl.yaml"), Path("local/unfurl.yaml"), Path("env/one/ensemble.yaml")]
    before = [path.read_bytes() for path in files]
    _refused("delete", "--approve", "env/one")
    is_same = [path.read_bytes() for path in files] == before
    assert is_same


def test_force_deletes_an_ensemble_that_is_live_or_does_not_load() -> None:
    _create("--mono")
    Path("env/one/ensemble.yaml").write_text("apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec: 1\n")
    Repo(".").git.commit("-am", "break it")
    assert "doesn't load" in _refused("delete", "--approve", "env/one")
    _run("delete", "--approve", "--force", "env/one")
    assert not _recorded()


@pytest.mark.parametrize("option", LAYOUTS)
@pytest.mark.parametrize("change", ["ensemble", "settings", "staged"])
def test_it_refuses_uncommitted_changes(option: str, change: str) -> None:
    _create(option)
    path = {"ensemble": "env/one/ensemble.yaml", "settings": "unfurl.yaml", "staged": "new"}[change]
    with open(path, "a") as f:
        f.write("# changed\n")
    if change == "staged":
        Repo(".").git.add("new")
    assert "changes" in _refused("delete", "--approve", "--force", "env/one")


def test_unrelated_changes_are_left_alone() -> None:
    Path("notes").write_text("one\n")
    Repo(".").git.add("notes")
    Repo(".").git.commit("-m", "notes")
    _create("--mono")
    Path("notes").write_text("two\n")
    _run("delete", "--approve", "env/one")
    assert Repo(".").git.status("--porcelain").split() == ["M", "notes"]
    assert not Repo(".").git.show("HEAD:unfurl.yaml").count("env/one")


def test_it_asks_first() -> None:
    _create("--ensemble-branch")
    before = _state()
    result = _invoke("delete", "env/one")
    assert "Nothing was deleted" in result.output
    assert 'tagging it "deleted/env/one"' in result.output
    assert _state() == before


def test_an_unlisted_ensemble_is_refused() -> None:
    os.makedirs("env/two")
    assert "ensembles" in _refused("delete", "--approve", "env/two")


def test_an_ensemble_in_another_project() -> None:
    _create("--mono")
    _run("init", "--mono", "../other")
    other = Project("../other/unfurl.yaml")
    (path,) = Path("../other").rglob("ensemble.yaml")
    Project("unfurl.yaml").register_ensemble(str(path.resolve()), project=other)
    Repo(".").git.add("unfurl.yaml")
    Repo(".").git.commit("--allow-empty", "-m", "register")
    assert len(_recorded()) == 3
    output = _run("delete", "--approve", str(path))
    assert _recorded() == ["env/one/ensemble.yaml"]
    assert str(path.parent.resolve()) in output
    assert path.exists() and not Repo("../other").is_dirty()


def test_a_missing_ensemble_is_removed_from_the_settings() -> None:
    _create()
    shutil.rmtree("env")
    _run("delete", "--approve", "env/one")
    assert not _recorded()


def test_push_replaces_the_remote_s_branch_with_a_tag(remote: Repo) -> None:
    _create("--ensemble-branch")
    _run("git", "push", "origin", "HEAD")
    assert _branches(remote) == ["env/one", "main"]
    _run("delete", "--approve", "--push", "env/one")
    assert _branches(remote) == ["main", "deleted/env/one"]
    assert remote.commit("main") == Repo(".").head.commit


def test_without_push_the_remote_is_unchanged(remote: Repo) -> None:
    _create("--ensemble-branch")
    _run("git", "push", "origin", "HEAD")
    before = remote.git.for_each_ref()
    assert "still on the remote" in _run("delete", "--approve", "env/one")
    assert remote.git.for_each_ref() == before


def test_push_refuses_to_lose_commits_of_the_remote_s_branch(remote: Repo) -> None:
    _create("--ensemble-branch")
    _run("git", "push", "origin", "HEAD")
    other = Repo.clone_from("../remote.git", "../other", branch="env/one")
    other.git.commit("--allow-empty", "-m", "someone else's job")
    other.git.push()
    before = remote.git.for_each_ref()
    assert "pull them first" in _refused("delete", "--approve", "--push", "env/one")
    assert remote.git.for_each_ref() == before


def test_the_remote_keeps_the_branch_if_main_is_rejected(remote: Repo) -> None:
    _create("--ensemble-branch")
    _run("git", "push", "origin", "HEAD")
    hook = Path("../remote.git/hooks/update")
    hook.parent.mkdir(exist_ok=True)
    hook.write_text('#!/bin/sh\n[ "$1" != refs/heads/main ]\n')
    hook.chmod(0o755)
    result = _invoke("delete", "--approve", "--push", "env/one")
    assert result.exit_code != 0
    assert "env/one" in _branches(remote)
    hook.unlink()
    lines = str(result.exception).splitlines()
    commands = [shlex.split(line) for line in lines if line.startswith("  git ")]
    assert len(commands) == 2
    for command in commands:
        Repo(".").git.execute(command)
    assert _branches(remote) == ["main", "deleted/env/one"]
    assert remote.commit("main") == Repo(".").head.commit


def test_push_merges_new_commits_on_main(remote: Repo) -> None:
    _create("--ensemble-branch")
    _run("git", "push", "origin", "HEAD")
    other = Repo.clone_from("../remote.git", "../other", branch="main")
    other.git.commit("--allow-empty", "-m", "someone else's change")
    other.git.push()
    _run("delete", "--approve", "--push", "env/one")
    assert _branches(remote) == ["main", "deleted/env/one"]
    assert remote.is_ancestor(other.head.commit, remote.commit("main"))


def test_a_branch_that_is_only_on_the_remote(remote: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _create("--ensemble-branch")
    _run("git", "push", "origin", "HEAD")
    Repo.clone_from("../remote.git", "../copy", branch="main")
    monkeypatch.chdir("../copy")
    assert not os.path.exists("env")
    _run("delete", "--approve", "--push", "env/one")
    assert _branches(remote) == ["main", "deleted/env/one"]
    assert not _recorded()
