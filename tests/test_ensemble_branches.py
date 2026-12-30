"""An ensemble on a branch of its project's repository that is unrelated to the main one."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Iterator, List

import pytest
from click.termui import unstyle
from click.testing import CliRunner, Result
from git import GitConfigParser, Repo
from ruamel.yaml import YAML

from unfurl import DefaultNames
from unfurl.__main__ import cli
from unfurl.init import clone
from unfurl.localenv import LocalEnv
from unfurl.repo import GitRepo
from unfurl.util import UnfurlError

BRANCH = "environments/defaults/one"

# git reads it from project.git: Unfurl ignores the revision in a file: url
URL = "https://unfurl.test/project.git"

PASSWORD = "a test password"

OPERATION = """
    def configure(self, **kw):
        import unfurl.configurators.shell

        return unfurl.configurators.shell.ShellConfigurator(command="true")
"""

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


def _new_ensemble(path: str, *args: str) -> None:
    """Create an ensemble on its own branch of the project in the current directory."""
    _run("clone", "--ensemble-branch", *args, ".", path)


def _push(repo: Repo) -> None:
    Repo("project.git").git.fetch(repo.working_dir, "+refs/heads/*:refs/heads/*")


def _records(folder: str) -> List[dict]:
    return YAML(typ="safe").load(Path(folder, "unfurl.yaml")).get("ensembles") or []


@pytest.fixture
def blueprint(monkeypatch: pytest.MonkeyPatch) -> Iterator[Repo]:
    """A project without an ensemble, whose repository is ``URL``."""
    with CliRunner().isolated_filesystem():
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv(
            "GIT_CONFIG_KEY_0",
            f"url.{Path('project.git').resolve().as_uri()}.insteadOf",
        )
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", URL)
        _run("init", "--empty", "--var", "VAULT_PASSWORD", PASSWORD, "project")
        repo = Repo("project")
        Path("project/service_template.py").write_text(BLUEPRINT)
        repo.git.add(".")
        repo.git.commit("-m", "Add blueprint")
        repo.clone(os.path.abspath("project.git"), bare=True)
        repo.create_remote("origin", URL)
        yield repo


@pytest.fixture
def project(blueprint: Repo, name: str) -> Repo:
    """``blueprint`` with an ensemble on BRANCH, checked out in the folder of that name."""
    os.chdir("project")
    _new_ensemble(f"{BRANCH}/{name}")
    os.chdir("..")
    _push(blueprint)
    return blueprint


def test_a_worktree_uses_the_blueprint_checked_out_in_the_project(
    project: Repo, name: str
) -> None:
    project.git.checkout("-b", "feature")
    Path("project/service_template.py").write_text(BLUEPRINT + "extra = Thing()\n")
    project.git.commit("-am", "Change the blueprint")
    assert _has_node(f"project/{BRANCH}/{name}", "extra")
    os.chdir("project")
    _run("plan", "one")
    assert _checkouts(BRANCH) == []
    assert project.active_branch.name == "feature"
    assert Repo(BRANCH).active_branch.name == BRANCH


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
    one = GitRepo(Repo(f"project/{BRANCH}")).get_initial_revision()
    assert one == project.git.rev_list("--max-parents=0", f"refs/heads/{BRANCH}")
    assert one != main


def test_a_shallow_clone_s_initial_revision_is_the_tagged_commit(project: Repo) -> None:
    shallow = Repo.clone_from(Path("project").resolve().as_uri(), "shallow", depth=1)
    shallow.git.fetch("origin", "tag", "INITIAL", "--depth=1")
    assert (
        GitRepo(shallow).get_initial_revision()
        == GitRepo(project).get_initial_revision()
    )


def test_a_new_ensemble_is_recorded_with_its_branch(project: Repo, name: str) -> None:
    file = f"{BRANCH}/{name}"
    record = dict(alias="one", default=True, branch=BRANCH)
    assert _records("project") == [dict(record, file=file)]
    assert _records(f"project/{BRANCH}") == [dict(record, file=name)]
    ensemble = Repo(f"project/{BRANCH}")
    for repo in (project, ensemble):
        assert repo.git.status("--porcelain") == ""
    assert not project.git.ls_files("environments")
    metadata = YAML(typ="safe").load(Path("project", file))["metadata"]
    assert metadata["uri"] == f"{URL}#{BRANCH}:{name}"


def test_repositories_in_an_ensemble_s_folder_are_ignored(project: Repo) -> None:
    ensemble = Repo(f"project/{BRANCH}")
    folder = os.path.join(ensemble.working_dir, "nested")
    Repo.init(folder)
    Path(folder, "file").touch()
    assert ensemble.git.status("--porcelain")
    GitRepo.ignore_dir(folder)
    assert ensemble.git.status("--porcelain") == ""


@pytest.mark.parametrize("remote", [False, True])
def test_two_ensembles_have_different_identities(
    blueprint: Repo, remote: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not remote:
        blueprint.delete_remote(blueprint.remote())
    os.chdir("project")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-01-01T00:00:00 +0000")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T00:00:00 +0000")
    uris, revisions = set(), set()
    for name in ("one", "two"):
        _new_ensemble(name)
        manifest = LocalEnv(name, "").get_manifest()
        uris.add(manifest.uri)
        revisions.add(GitRepo(Repo(name)).get_initial_revision())
        assert _has_node(name, "thing")
    assert len(uris) == len(revisions) == 2


def test_init_creates_a_project_with_its_ensemble_on_a_branch() -> None:
    with CliRunner().isolated_filesystem():
        _run("init", "--ensemble-branch", "p")
        assert Repo("p/ensemble").active_branch.name == "ensemble"
        assert [r["branch"] for r in _records("p")] == ["ensemble"]
        for folder in ("p", "p/ensemble"):
            assert Repo(folder).git.status("--porcelain") == ""
        assert LocalEnv("p/ensemble", "").get_vault()
        _run("plan", "p")


def test_the_project_s_password_reads_an_ensemble_s_secret_in_a_clone(
    project: Repo, name: str
) -> None:
    secret = "a secret value"
    folder = Path("project", BRANCH)
    path = folder / name
    vault = LocalEnv(str(path), "").get_vault()
    assert vault
    encrypted = vault.encrypt(secret).decode()
    folder.joinpath("saved").write_text(encrypted)
    ensemble = Repo(folder)
    ensemble.git.add("saved")
    ensemble.git.commit("-m", "Save a secret")
    _push(project)

    _run("clone", "--var", "VAULT_PASSWORD", PASSWORD, URL, "copy")
    cloned = LocalEnv(f"copy/{BRANCH}/{name}", "").get_vault()
    assert cloned
    saved = Path("copy", BRANCH, "saved").read_bytes()
    assert cloned.decrypt(saved).decode() == secret


def test_a_cloned_project_checks_out_ensembles_when_named(
    project: Repo, name: str
) -> None:
    os.chdir("project")
    _new_ensemble("two")
    _new_ensemble("sub/three")
    os.chdir("..")
    _push(project)
    _run("clone", URL, "copy")
    # the first one is the default
    assert Path("copy", BRANCH, name).exists()
    assert not Path("copy/two").exists()
    for export in ("environments", "deployments"):
        _run("export", "--format", export, "copy")
    assert not Path("copy/two").exists()

    assert _has_node("copy/two", "thing")
    os.chdir("copy")
    _run("plan", "three")
    for folder in (BRANCH, "two", "sub/three"):
        assert Repo(folder).active_branch.name == folder
        assert Repo(folder).git.status("--porcelain") == ""
    assert Repo(".").git.status("--porcelain") == ""


def test_a_clone_of_a_local_project_checks_out_its_ensemble() -> None:
    with CliRunner().isolated_filesystem():
        _run("init", "--ensemble-branch", "p")
        _run("clone", "p", "copy")
        assert Repo("copy/ensemble").active_branch.name == "ensemble"
        assert (
            LocalEnv("copy/ensemble", "").get_manifest().uri
            == LocalEnv("p/ensemble", "").get_manifest().uri
        )
        assert [p.name for p in _checkouts("copy")] == ["ensemble"]


def test_a_clone_warns_if_the_ensemble_s_branch_was_not_pushed(
    project: Repo, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    Repo("project.git").git.branch("-D", BRANCH)
    _run("clone", URL, "copy")
    assert "The default ensemble is missing" in caplog.text
    with pytest.raises(UnfurlError, match="no such branch"):
        LocalEnv(f"copy/{BRANCH}/{name}", "")


@pytest.mark.parametrize("option", [[], ["--ensemble-branch"]])
def test_a_new_ensemble_does_not_replace_one_that_is_not_checked_out(
    project: Repo, option: List[str]
) -> None:
    os.chdir("project")
    _new_ensemble("two")
    os.chdir("..")
    _push(project)
    _run("clone", URL, "copy")
    os.chdir("copy")
    _run("clone", *option, ".", "two")
    assert Path("two1/ensemble.yaml").exists()
    assert not Path("two").exists()
    assert _has_node("two", "thing")
    assert Repo("two").active_branch.name == "two"


@pytest.mark.parametrize("source", ["", f"#:{BRANCH}"])
def test_a_safe_mode_clone_checks_out_nothing(project: Repo, source: str) -> None:
    parent = LocalEnv("project", "", overrides=dict(safe_mode=True), can_be_empty=True)
    try:
        clone(URL + source, "copy", home="", parent_localenv=parent)
    except UnfurlError as e:
        assert source and "does not exist" in str(e)
    assert Path("copy/unfurl.yaml").exists()
    assert not Path("copy", BRANCH).exists()


def test_safe_mode_does_not_check_out_an_ensemble_to_fork(project: Repo) -> None:
    # without a template, a new ensemble is a fork of the default one
    for template in ("ensemble-template.yaml", "service_template.py"):
        Path("project", template).unlink()
    parent = LocalEnv("project", "", overrides=dict(safe_mode=True), can_be_empty=True)
    shutil.rmtree(f"project/{BRANCH}")
    clone("project", "project/new", home="", parent_localenv=parent)
    assert not Path("project", BRANCH).exists()


def test_a_forked_ensemble_gets_its_own_branch(project: Repo, name: str) -> None:
    os.chdir("project")
    _run("clone", "--ensemble-branch", f"{BRANCH}/{name}", "fork")
    assert _has_node("fork", "thing")
    assert Repo("fork").active_branch.name == "fork"
    assert LocalEnv("fork", "").get_manifest().uri == f"{URL}#fork:ensemble.yaml"


def test_an_ensemble_has_its_own_password_if_the_project_has_none() -> None:
    with CliRunner().isolated_filesystem():
        _run("init", "--empty", "p")
        os.chdir("p")
        assert not LocalEnv(".", "", can_be_empty=True).get_vault()
        _new_ensemble("one")
        assert LocalEnv("one", "").get_vault()


def _vault_ids(path: str) -> List[str]:
    vault = LocalEnv(path, "").get_vault()
    return [vault_id for vault_id, _ in vault.secrets if vault_id != "+%"] if vault else []


def test_an_ensemble_in_an_existing_repository_has_its_own_password() -> None:
    with CliRunner().isolated_filesystem():
        _run("init", "p")
        os.chdir("p")
        _run("clone", "--existing", ".", "one")
        (vault_id,) = _vault_ids("one")
        assert vault_id.startswith("one")
        assert LocalEnv("one", "").get_manifest()
        repo = Repo(".")
        assert not repo.is_dirty(untracked_files=True)
        tracked = repo.git.ls_files("one").split()
        assert "one/ensemble.yaml" in tracked
        assert not [path for path in tracked if path.startswith(("one/local", "one/secrets"))]

        # these don't get one: a copy of an ensemble, and vaults that are turned off
        for name, *args in (
            ("copy", "one"),
            ("off", "--var", "vaultid", "", "."),
        ):
            _run("clone", "--existing", *args, name)
            assert not _vault_ids(name)
            assert not os.path.exists(f"{name}/local")


@pytest.mark.parametrize("args", [["--existing", "--mono"], ["--mono"]])
def test_mono_saves_a_new_password_in_the_project(args: List[str]) -> None:
    with CliRunner().isolated_filesystem():
        _run("init", "p")
        os.chdir("p")
        _run("clone", *args, ".", "one")
        (vault_id,) = _vault_ids("one")
        assert vault_id.startswith("p")
        assert not os.path.exists("one/local")
        private = Path("local", DefaultNames.LocalConfig)
        is_private = vault_id in private.read_text()
        assert is_private
        assert private.stat().st_mode & 0o777 == 0o600
        assert not Repo(".").is_dirty(untracked_files=True)
        _run("clone", *args, ".", "two")
        assert _vault_ids("two") == [vault_id]


@pytest.mark.parametrize("use_var", [True, False])
@pytest.mark.parametrize("args", [["--existing"], ["--mono"]])
def test_a_clone_reads_secrets_with_the_password_it_is_given(
    monkeypatch: pytest.MonkeyPatch, args: List[str], use_var: bool
) -> None:
    with CliRunner().isolated_filesystem():
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.path.abspath("gitconfig"))
        with GitConfigParser(os.path.abspath("gitconfig"), read_only=False) as config:
            config.set_value("user", "name", "test")
            config.set_value("user", "email", "test@example.com")
            config.set_value(f'url "{os.path.abspath("p")}"', "insteadOf", URL)
        _run("init", "p")
        os.chdir("p")
        _run("clone", *args, "--var", "VAULT_PASSWORD", PASSWORD, ".", "one")
        (vault_id,) = _vault_ids("one")
        vault = LocalEnv("one", "").get_vault()
        assert vault
        encrypted = vault.encrypt("a secret")
        assert not Repo(".").is_dirty(untracked_files=True)

        os.chdir("..")
        if use_var:
            _run("clone", "--var", "VAULT_PASSWORD", PASSWORD, URL, "copy")
        else:
            _run("clone", URL, "copy")
            monkeypatch.setenv(f"UNFURL_VAULT_{vault_id.upper()}_PASSWORD", PASSWORD)
        assert _vault_ids("copy/one") == [vault_id]
        cloned = LocalEnv("copy/one", "").get_vault()
        assert cloned and cloned.decrypt(encrypted) == b"a secret"
        assert not Repo("copy").is_dirty(untracked_files=True)


def test_new_private_files_replace_none_and_stay_in_the_project() -> None:
    with CliRunner().isolated_filesystem():
        _run("init", "p")
        os.chdir("p")
        _run("clone", "--existing", ".", "one")
        private = Path("one", "local", DefaultNames.LocalConfig)
        before = private.read_bytes()
        outside = Path("..", "outside")
        outside.mkdir()
        shutil.copy(Path("one", DefaultNames.LocalConfigTemplate), outside)
        config = Path(DefaultNames.LocalConfig)
        yaml = YAML()
        contents = yaml.load(config)
        contents["ensembles"].append({"file": "../outside/ensemble.yaml"})
        yaml.dump(contents, config)
        shutil.rmtree("local")

        _run("clone", "--existing", ".", "two")
        assert Path("local", DefaultNames.LocalConfig).is_file()
        is_unchanged = private.read_bytes() == before
        assert is_unchanged
        assert not (outside / "local").exists()


def test_mono_saves_no_password_if_git_does_not_ignore_the_private_file() -> None:
    with CliRunner().isolated_filesystem():
        _run("init", "p")
        os.chdir("p")
        Path(".gitignore").write_text("")
        _run("clone", "--existing", "--mono", ".", "one")
        assert not _vault_ids("one")


@pytest.mark.parametrize("included", [True, False])
def test_mono_only_saves_a_password_in_a_file_that_git_ignores(included: bool) -> None:
    """A plain git clone lacks the private file, and the project might not include one."""
    with CliRunner().isolated_filesystem():
        _run("init", "p")
        os.chdir("p")
        shutil.rmtree("local")
        config = Path(DefaultNames.LocalConfig)
        if not included:
            lines = config.read_text().splitlines(keepends=True)
            config.write_text("".join(line for line in lines if "local/" not in line))
        _run("clone", "--existing", "--mono", ".", "one")
        assert bool(_vault_ids("one")) == included
        is_tracked = "vault_secrets" in config.read_text()
        assert not is_tracked
        if included:
            private = Path("local", DefaultNames.LocalConfig)
            assert private.stat().st_mode & 0o777 == 0o600
            assert GitRepo(Repo(".")).is_path_excluded(str(private))


@pytest.mark.parametrize("args", [["--mono"], ["--empty", "--skeleton", "dashboard"]])
def test_an_ensemble_in_an_existing_repository_uses_the_project_s_vault(args: List[str]) -> None:
    """Even if its password isn't set yet, as in a dashboard."""
    with CliRunner().isolated_filesystem():
        _run("init", *args, "p")
        os.chdir("p")
        _run("clone", "--existing", ".", "one")
        assert not os.path.exists("one/local")


@pytest.mark.parametrize("gui", [True, False])
def test_only_the_local_gui_s_server_generates_a_password(gui: bool) -> None:
    """A hosted server's checkout is temporary, so the password would be lost."""
    from unfurl.server.endpoints import _create_ensemble

    with CliRunner().isolated_filesystem():
        _run("init", "p")
        os.chdir("p")
        project = os.path.abspath(".")
        path = os.path.join(project, "one")
        _create_ensemble(
            "defaults", "one", LocalEnv(".", ""), path, False, None, "", gui, None
        )
        assert os.path.isfile("one/ensemble.yaml")
        assert os.path.exists("one/local") == gui


def test_a_deleted_folder_is_checked_out_again(project: Repo, name: str) -> None:
    shutil.rmtree(f"project/{BRANCH}")
    assert _has_node(f"project/{BRANCH}/{name}", "thing")


def test_a_job_can_log_to_a_folder_before_it_is_checked_out(
    project: Repo, name: str
) -> None:
    """As Unfurl Cloud's deploy jobs do."""
    folder = Path("project", BRANCH).absolute()
    shutil.rmtree(folder)
    log = folder / "jobs" / "unfurl-ci1.log"
    for command in (["deploy", "--approve"], ["commit", "-mjob"]):
        subprocess.run(
            [sys.executable, "-m", "unfurl", "--home", "", *command, str(folder / name)],
            env={**os.environ, "UNFURL_LOGFILE": str(log)},
            check=True,
            timeout=60,
        )
    # written before the checkout and after it
    lines = log.read_text()
    assert lines.index("Checking out ensemble branch") < lines.index("Loaded project")
    checkout = Repo(folder)
    assert checkout.active_branch.name == BRANCH
    assert not checkout.git.status("--porcelain")
    assert not checkout.git.ls_files("jobs")


@pytest.mark.parametrize("is_remote", [False, True])
@pytest.mark.parametrize("in_the_way", ["thing.txt", "ignored.log"])
def test_checking_out_a_branch_never_overwrites_a_file(
    tmp_path: Path, in_the_way: str, is_remote: bool
) -> None:
    repo = Repo.init(tmp_path / "origin", initial_branch="main")
    repo.index.commit("main")
    repo.git.checkout("-b", "envs/one")
    for tracked in ("thing.txt", "ignored.log"):
        (tmp_path / "origin" / tracked).write_text("the branch's")
        repo.git.add("-f", tracked)
    repo.index.commit("one")
    repo.git.checkout("main")
    if is_remote:
        repo = repo.clone(str(tmp_path / "clone"))
    # a branch's worktree shares this file but not the .gitignore on main
    Path(repo.git_dir, "info", "exclude").write_text("*.log\n")
    folder = Path(repo.working_dir, "envs", "one")
    folder.mkdir(parents=True)
    (folder / "notes").write_text("mine")
    (folder / in_the_way).write_text("mine")
    branches = repo.git.branch()

    with pytest.raises(UnfurlError, match=in_the_way):
        GitRepo(repo).add_worktree(str(folder), "envs/one")
    assert sorted(os.listdir(folder)) == sorted(["notes", in_the_way])
    assert (folder / in_the_way).read_text() == "mine"
    assert os.listdir(folder.parent) == ["one"]
    assert repo.git.branch() == branches
    assert len(repo.git.worktree("list").splitlines()) == 1

    (folder / in_the_way).unlink()
    checkout = GitRepo(repo).add_worktree(str(folder), "envs/one").repo
    assert checkout.git.status("--porcelain") == "?? notes"
    assert (folder / in_the_way).read_text() == "the branch's"
    assert not repo.git.status("--porcelain")
    repo.git.worktree("prune", "--expire", "now")
    assert checkout.active_branch.name == "envs/one"
    assert str(folder.resolve()) in repo.git.worktree("list")


def test_a_failed_checkout_leaves_only_what_was_there(project: Repo) -> None:
    folder = Path("project", BRANCH).absolute()
    shutil.rmtree(folder)
    folder.mkdir()
    (folder / "notes").write_text("mine")
    hook = Path(project.git_dir, "hooks", "post-checkout")
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(UnfurlError, match="Can not check out"):
        GitRepo(project).add_worktree(str(folder), BRANCH)
    assert os.listdir(folder) == ["notes"]
    (folder / "notes").unlink()
    folder.rmdir()
    with pytest.raises(UnfurlError, match="Can not check out"):
        GitRepo(project).add_worktree(str(folder), BRANCH)
    assert not folder.exists()


def test_an_existing_branch_is_not_reused(blueprint: Repo) -> None:
    blueprint.git.branch("one")
    os.chdir("project")
    result = CliRunner().invoke(
        cli, ["--home", "", "clone", "--ensemble-branch", ".", "one"]
    )
    assert result.exit_code != 0
    assert "already exists" in str(result.exception)
    assert not Path("one").exists()
    assert blueprint.git.status("--porcelain") == ""


@pytest.mark.parametrize(
    "file, branch, message",
    [
        ("../outside/ensemble.yaml", "two", "outside of its project"),
        ("link/two/ensemble.yaml", "two", "outside of its project"),
        (".git/new/ensemble.yaml", "two", "outside of its project"),
        (".GIT/new/ensemble.yaml", "two", "outside of its project"),
        ("two/ensemble.yaml", "--detach", "no such branch"),
        ("two/ensemble.yaml", "missing", "no such branch"),
    ],
)
def test_a_bad_record_checks_out_nothing(
    blueprint: Repo,
    file: str,
    branch: str,
    message: str,
) -> None:
    os.chdir("project")
    blueprint.git.branch("two")
    os.mkdir("../elsewhere")
    os.symlink("../elsewhere", "link")
    yaml = YAML()
    doc = yaml.load(Path("unfurl.yaml"))
    doc["ensembles"] = [dict(file=file, branch=branch, alias="bad")]
    yaml.dump(doc, Path("unfurl.yaml"))
    with pytest.raises(UnfurlError, match=message):
        LocalEnv("bad", "")
    assert not Path("../outside").exists()
    assert not Path(".git/new").exists()
    assert not os.listdir("../elsewhere")
    assert len(blueprint.git.worktree("list").splitlines()) == 1


def test_safe_mode_checks_out_nothing(project: Repo, name: str) -> None:
    shutil.rmtree(f"project/{BRANCH}")
    with pytest.raises(UnfurlError, match="does not exist"):
        LocalEnv(f"project/{BRANCH}/{name}", "", overrides=dict(safe_mode=True))
    assert not Path("project", BRANCH).exists()


@pytest.mark.parametrize("option", ["--mono", "--existing", "--submodule", "--empty"])
def test_conflicting_options(option: str) -> None:
    result = CliRunner().invoke(cli, ["init", "--ensemble-branch", option, "p"])
    assert result.exit_code == 2
    assert f"can't be used with {option}" in " ".join(unstyle(result.output).split())


def _commit(folder: str, message: str) -> None:
    Path(folder, "note").write_text(message)
    repo = Repo(folder)
    repo.git.add("note")
    repo.git.commit("-m", message)


def test_git_runs_in_every_ensemble_checked_out(project: Repo) -> None:
    os.chdir("project")
    _new_ensemble("two")
    _new_ensemble("three")
    shutil.rmtree("three")
    output = _run("git", "rev-parse", "--abbrev-ref", "HEAD").output
    ran = [line.rpartition(" in ")[2] for line in output.splitlines() if line.startswith("***")]
    assert ran == ["'.'", f"'./{BRANCH}'", "'./two'"]
    assert {"main", BRANCH, "two"} <= set(output.splitlines())
    assert not Path("three").exists()
    os.chdir("..")
    assert "'./two'" in _run("git", "--dir", "project", "status").output

    output = _run("git", "--dir", "project/two", "status").output
    assert BRANCH not in output and "two" in output


@pytest.mark.parametrize("unpushed", [0, 1, 2])
def test_push_warns_if_the_project_has_unpushed_commits(
    project: Repo,
    name: str,
    unpushed: int,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the user's push.autoSetupRemote would hide a push that doesn't name the new branch
    config = Path("gitconfig").resolve()
    config.write_text("[user]\nname = Test\nemail = test@example.com\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    os.chdir("project")
    Path("service_template.py").write_text(
        BLUEPRINT.replace("    pass", OPERATION)
    )
    project.git.commit("-am", "Add an operation")
    _new_ensemble("two")
    project.git.push("origin", "main")
    for i in range(unpushed):
        _commit(".", f"Change {i}")
    main = Repo("../project.git").commit("main")
    assert not Repo("two").active_branch.tracking_branch()
    _run("deploy", "--approve", "--commit", "--push", "two")
    tracking = Repo("two").active_branch.tracking_branch()
    assert tracking and tracking.name == "origin/two"
    remote = Repo("../project.git")
    assert remote.commit("two") == Repo("two").head.commit
    assert remote.commit("main") == main
    warnings = [r.getMessage() for r in caplog.records if "didn't push" in r.getMessage()]
    if unpushed:
        (warning,) = warnings
        count = "1 commit" if unpushed == 1 else "2 commits"
        assert f'"two", but "main" in {project.working_dir} has {count}' in warning
    else:
        assert not warnings


@pytest.mark.parametrize(
    "dest, folder",
    [("copy", "copy"), ("sub/copy", "sub/copy"), ("", "one"), (".", "one")],
)
def test_an_ensemble_cloned_into_another_project(
    project: Repo, name: str, dest: str, folder: str
) -> None:
    _run("init", "--empty", "--var", "VAULT_PASSWORD", PASSWORD, "outer")
    os.chdir("outer")
    _run("clone", f"{URL}#{BRANCH}:", *([dest] if dest else []))
    assert Repo(folder).active_branch.name == BRANCH
    assert not Path("project").exists()
    assert Repo(".").git.status("--porcelain") == ""
    assert _has_node(f"{folder}/{name}", "thing")
    _run("plan", f"{folder}/{name}")

    # cloning it again uses the same checkout
    _run("clone", f"{URL}#{BRANCH}:", "again")
    assert not Path("again").exists()


def test_an_ensemble_is_not_cloned_over_an_existing_folder(project: Repo) -> None:
    _run("init", "--empty", "--var", "VAULT_PASSWORD", PASSWORD, "outer")
    os.chdir("outer")
    Path("copy").mkdir()
    Path("copy/file").touch()
    _run("clone", f"{URL}#{BRANCH}:", "copy")
    assert os.listdir("copy") == ["file"]
    assert Repo("copy1").active_branch.name == BRANCH


def test_a_blueprint_s_branch_cloned_into_a_project_keeps_the_repository_s_name(
    project: Repo,
) -> None:
    _run("init", "--empty", "--var", "VAULT_PASSWORD", PASSWORD, "outer")
    os.chdir("outer")
    _run("clone", f"{URL}#main:", "copy")
    assert [p.name for p in _checkouts(".")] == ["project"]
