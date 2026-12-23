"""``--force`` reruns instances without ignoring their dependencies, and both it
and ``--ignore-dependency`` apply to the ``--instance`` they follow."""

import json
import shlex
from pathlib import Path
from typing import Dict, Tuple

import pytest
from click.testing import CliRunner, Result

from tests.test_relationship_dependencies import (
    FAILING,
    RECORDING,
    Ran,
    configured_by,
    ensemble,
    node,
    ran,
)
from unfurl.__main__ import _latestJobs, cli, deploy as deploy_command

# "release" requires a mandatory upgrade, and both require the maintenance page
UPGRADE = node("page") + node("stop", "page") + node("release", "page", "stop")
FAILING_STOP = (
    node("page")
    + node("stop", "page", extra=configured_by(FAILING))
    + node("release", "page", "stop")
)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_NORUNTIME", "1")
    (tmp_path / "ensemble.yaml").write_text(ensemble(UPGRADE, ops=()))
    return tmp_path


def deploy(options: str = "", command: str = "deploy") -> Tuple[Ran, Result]:
    """Run the command and return its tasks, as ``ran()`` does, and its result."""
    approve = [] if command == "check" else ["--approve"]  # check never asks
    result = CliRunner().invoke(
        cli, [command, *approve, *shlex.split(options), "ensemble.yaml"]
    )
    assert _latestJobs, result.output
    return ran(_latestJobs[-1]), result


def outcomes(tasks: Ran) -> Dict[str, str]:
    return {name: outcome for name, _, outcome in tasks}


@pytest.mark.parametrize(
    "args, force, ignore",
    [
        ("", False, {}),
        ("--force", True, {}),
        ("--force -i a -i b", True, {}),
        ("-i a --force -i b", ["a"], {}),
        ("-i a -i b --force", ["b"], {}),
        ("-i a --force --instance=b --force", ["a", "b"], {}),
        ("--force -i a --force", True, {}),
        ("--ignore-dependency x", False, {"*": ["x"]}),
        (
            "--ignore-dependency x -i a --ignore-dependency y ens"
            " -i b --ignore-dependency=y --ignore-dependency z",
            False,
            {"*": ["x"], "a": ["y"], "b": ["y", "z"]},
        ),
    ],
)
def test_options_apply_to_the_instance_they_follow(args, force, ignore) -> None:
    ctx = deploy_command.make_context("deploy", shlex.split(args))
    assert ctx.params["force"] == force
    assert ctx.params["ignore_dependency"] == ignore


def test_force_doesnt_run_an_instance_before_its_dependencies(project: Path) -> None:
    tasks, result = deploy("--force -i stop -i release")
    assert outcomes(tasks) == {"stop": "blocked", "release": "blocked"}
    # the message ends with options that run them, leaving out the blocked "stop"
    hint = "--instance stop --ignore-dependency page --instance release --ignore-dependency page"
    assert result.output.count(hint) == 1
    assert "--ignore-dependency stop" not in result.output

    tasks, result = deploy("--force -i stop -i release " + hint)
    assert outcomes(tasks) == {"stop": "ok", "release": "ok"}
    assert "To run them anyway" not in result.output


def test_force_doesnt_run_an_instance_whose_dependency_failed(project: Path) -> None:
    (project / "ensemble.yaml").write_text(ensemble(FAILING_STOP, ops=()))
    tasks, result = deploy("--force")
    assert outcomes(tasks) == {"page": "ok", "stop": "error", "release": "blocked"}
    assert "To run them anyway" not in result.output, "it shouldn't suggest skipping a failure"
    tasks, _ = deploy("--force -i release")
    assert outcomes(tasks) == {"release": "blocked"}
    tasks, _ = deploy("-i release --force --ignore-dependency stop")
    assert outcomes(tasks) == {"release": "ok"}


@pytest.mark.parametrize("force", [True, False])
def test_a_blocked_dependency_that_was_ok_blocks_its_dependents(
    project: Path, monkeypatch: pytest.MonkeyPatch, force: bool
) -> None:
    ensemble_path = project / "ensemble.yaml"
    before = node("stop") + node("release", "stop")
    ensemble_path.write_text(ensemble(before, ops=()))
    assert outcomes(deploy()[0]) == {"stop": "ok", "release": "ok"}

    # now "stop" also requires a page the job doesn't select
    after = node("page") + node("stop", "page") + node("release", "stop")
    saved = ensemble_path.read_text()
    deployed = saved[saved.index("\nstatus:") + 1 :]
    ensemble_path.write_text(ensemble(after, ops=()) + deployed)
    if not force:
        monkeypatch.setenv("VERSION", "2")
    options = ("--force " if force else "") + "-i stop -i release"
    tasks, result = deploy(options)
    assert outcomes(tasks) == {"stop": "blocked", "release": "blocked"}
    # only what blocked "stop" is suggested
    assert "add:\n  --instance stop --ignore-dependency page\n" in result.output

    tasks, _ = deploy(options + " --ignore-dependency stop")
    assert outcomes(tasks) == {"stop": "blocked", "release": "ok"}


def test_ignore_dependency_applies_only_to_its_instance(project: Path) -> None:
    tasks, result = deploy("-i stop -i release --ignore-dependency page --ignore-dependency stop")
    assert outcomes(tasks) == {"stop": "blocked", "release": "ok"}
    assert "--instance stop --ignore-dependency page" in result.output


def test_ignore_dependency_without_an_instance_applies_to_all(project: Path) -> None:
    tasks, _ = deploy("--ignore-dependency page -i stop -i release")
    assert outcomes(tasks) == {"stop": "ok", "release": "ok"}


def test_an_unknown_dependency_is_reported(
    project: Path, caplog: pytest.LogCaptureFixture
) -> None:
    deploy("--ignore-dependency pgae --ignore-dependency page")
    assert 'dependency to ignore not found: "pgae"' in caplog.text
    assert 'not found: "page"' not in caplog.text


def test_force_applies_only_to_its_instance(project: Path) -> None:
    tasks, _ = deploy()
    assert outcomes(tasks) == {"page": "ok", "stop": "ok", "release": "ok"}

    # its dependencies are ok, though the job doesn't select them
    assert deploy("--force -i release")[0] == [("release", "configure", "ok")]
    assert deploy("-i stop -i release --force")[0] == [("release", "configure", "ok")]
    tasks, _ = deploy("--force -i stop -i release")
    assert outcomes(tasks) == {"stop": "ok", "release": "ok"}


def test_the_summary_stays_json(project: Path) -> None:
    result = CliRunner(mix_stderr=False).invoke(
        cli, ["deploy", "--approve", "--output", "json", "-i", "release", "ensemble.yaml"]
    )
    assert json.loads(result.stdout)["job"]["blocked"] == 1
    # "stop" isn't blocked: the job doesn't select it
    assert (
        "--instance release --ignore-dependency page --ignore-dependency stop"
        in result.stderr
    )


@pytest.mark.parametrize("instance", ["-i app", ""])
def test_check_reports_the_instances_it_skips(project: Path, instance: str) -> None:
    check = f"""\
          interfaces:
            Install:
              operations:
                check:
                  implementation:
                    className: {RECORDING}
"""
    (project / "ensemble.yaml").write_text(
        ensemble(node("db") + node("app", "db", extra=check), ops=())
    )
    # "db" isn't deployed yet
    tasks, result = deploy(f"--jobexitcode error {instance}", command="check")
    assert not tasks
    assert result.exit_code == 0, result.output
    assert (
        "Not checked:\n  app: required dependencies not operational: db is not created yet\n"
        in result.output
    )

    tasks, result = deploy(f"{instance} --ignore-dependency db", command="check")
    assert outcomes(tasks) == {"app": "ok"}
    assert "Not checked" not in result.output
