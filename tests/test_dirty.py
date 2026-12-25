"""A job that commits doesn't run if there are other uncommitted files."""

import subprocess
from pathlib import Path
from typing import Any, List

import pytest

from . import test_events
from .test_events import run

project = test_events.project

GITIGNORE = Path(__file__).parent.parent / "unfurl" / "skeletons" / "gitignore.j2"


def git(folder: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=folder, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture(params=[".", "my ens"])
def ensemble(project: Path, monkeypatch: pytest.MonkeyPatch, request: Any) -> Path:
    """The folder of an ensemble in a committed project."""
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "x")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "x@example.com")
    folder = project / request.param
    if folder != project:
        folder.mkdir()
        (project / "ensemble.yaml").rename(folder / "ensemble.yaml")
        config = project / "unfurl.yaml"
        config.write_text(config.read_text().replace("ensemble.yaml", "my ens/ensemble.yaml"))
    (folder / "types.yaml").write_text("a: 1\n")
    (project / ".gitignore").write_text(GITIGNORE.read_text())
    git(project, "init", "-q")
    git(project, "add", ".")
    git(project, "commit", "-qm", "start")
    monkeypatch.chdir(folder)
    return folder


def deploy(*args: str) -> Any:
    # without the --dirty=ok that run() adds to a deploy
    return run("deploy", "--no-approve", "--approve", *args)


def commits(folder: Path) -> List[str]:
    return git(folder, "log", "--format=%s").splitlines()


@pytest.mark.parametrize("option", ["--commit", "--dirty=abort"])
@pytest.mark.parametrize("change", ["modified", "staged", "untracked"])
def test_a_job_refuses_uncommitted_files(ensemble: Path, change: str, option: str) -> None:
    (ensemble / ("notes.txt" if change == "untracked" else "types.yaml")).write_text("a: 2\n")
    if change == "staged":
        git(ensemble, "add", ".")
    result = deploy(option)
    assert result.exit_code == 64, result.output
    assert not (ensemble / "jobs.tsv").exists() and commits(ensemble) == ["start"]
    assert not (ensemble / "ensemble.yaml.lock").exists()
    result = deploy(option, "--dirty=ok")
    assert result.exit_code == 0 and (ensemble / "jobs.tsv").exists()


def test_what_jobs_write_doesnt_count(ensemble: Path) -> None:
    assert deploy().exit_code == 0
    left = git(ensemble, "status", "--porcelain", "--untracked-files=all")
    assert "ensemble.yaml" in left and "changes/" in left and "jobs.tsv" in left
    secret = ensemble / "active" / "secrets" / "first" / "state.yaml"
    secret.parent.mkdir(parents=True)
    secret.write_text("a: 1")
    result = deploy("--commit", "--force")
    assert result.exit_code == 0, result.output
    assert len(commits(ensemble)) == 2
    assert deploy("--dirty=abort").exit_code == 0


def test_what_another_ensembles_jobs_write_doesnt_count(
    ensemble: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = Path(git(ensemble, "rev-parse", "--show-toplevel").strip()) / "unfurl.yaml"
    other = config.parent / "other"
    other.mkdir()
    (other / "ensemble.yaml").write_text((ensemble / "ensemble.yaml").read_text())
    config.write_text(config.read_text() + "  - file: other/ensemble.yaml\n")
    git(config.parent, "add", ".")
    git(config.parent, "commit", "-qm", "other")
    monkeypatch.chdir(other)
    assert deploy().exit_code == 0
    monkeypatch.chdir(ensemble)
    assert "other/jobs.tsv" in git(config.parent, "status", "--porcelain")
    result = deploy("--commit")
    assert result.exit_code == 0, result.output
    left = git(config.parent, "status", "--porcelain")
    # a job commits everything in its ensemble's folder
    assert ("other/jobs.tsv" in left) == (ensemble != config.parent)
    (other / "notes.txt").write_text("a")
    assert deploy("--commit", "--force").exit_code == 64


def test_through_a_symlink(
    ensemble: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = tmp_path_factory.mktemp("outside") / "link"
    link.symlink_to(ensemble)
    monkeypatch.chdir(link)
    secret = ensemble / "active" / "secrets" / "state.yaml"
    secret.parent.mkdir(parents=True)
    secret.write_text("a: 1")
    result = deploy("--dirty=abort")
    assert result.exit_code == 0, result.output


def test_a_project_without_a_gitignore(ensemble: Path) -> None:
    git(ensemble, "rm", "-q", ":(top).gitignore")
    git(ensemble, "commit", "-qm", "no ignore")
    assert deploy().exit_code == 0
    result = deploy("--dirty=abort", "--force")
    assert result.exit_code == 0, git(ensemble, "status", "--porcelain")


def test_by_default_uncommitted_files_dont_matter_without_commit(ensemble: Path) -> None:
    (ensemble / "types.yaml").write_text("a: 2\n")
    assert deploy().exit_code == 0
