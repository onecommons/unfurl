"""A job can require that its plan is the one that was reviewed."""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from . import test_events
from .test_events import read, run

project = test_events.project


def plan(*args: str) -> str:
    result = run("plan", *args)
    assert result.exit_code == 0, result.output
    return result.output.split("Plan digest: ")[1].split()[0]


def deploy(digest: str, *args: str) -> Any:
    return run("deploy", "--expect-plan", digest, *args)


def change(project: Path, old: str, new: str) -> None:
    path = project / "ensemble.yaml"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


def test_the_expected_plan_runs(project: Path) -> None:
    digest = plan()
    assert plan() == digest
    result = deploy(digest)
    assert result.exit_code == 0, result.output
    assert list((project / "jobs").glob("*.log"))
    # there's nothing left to do, so it's another plan now
    assert plan() != digest
    assert deploy(digest).exit_code == 64
    assert deploy(plan()).exit_code == 0


def test_the_digest_is_the_same_in_another_process(project: Path) -> None:
    digests = set()
    for seed in ("1", "2"):
        done = subprocess.run(
            [sys.executable, "-m", "unfurl", "plan", "--skip-local-install", "ensemble.yaml"],
            env={**os.environ, "PYTHONHASHSEED": seed},
            capture_output=True,
            text=True,
            check=True,
        )
        digests.add((done.stdout + done.stderr).split("Plan digest: ")[1].split()[0])
    assert digests == {plan()}


def test_a_changed_input_is_refused(project: Path) -> None:
    digest = plan()
    change(project, 'command: "true"', 'command: "true again"')
    result = deploy(digest)
    assert result.exit_code == 64
    assert not (project / "jobs").exists() and not (project / "jobs.tsv").exists()
    assert not (project / "ensemble.yaml.lock").exists()


def test_a_changed_input_of_an_update_is_refused(project: Path) -> None:
    """The same task runs for the same reason, with another value."""
    assert run("deploy").exit_code == 0
    change(project, 'command: "true"', 'command: "true 1"')
    digest = plan()
    change(project, 'command: "true 1"', 'command: "true 2"')
    assert deploy(digest).exit_code == 64
    change(project, 'command: "true 2"', 'command: "true 1"')
    assert deploy(digest).exit_code == 0


def test_a_teardown_needs_its_own_plan(project: Path) -> None:
    deploy_digest = plan()
    assert deploy(deploy_digest).exit_code == 0
    approve = ["--approve", "--dirty=ok", "--expect-plan"]
    assert run("undeploy", *approve, deploy_digest).exit_code == 64
    result = run("undeploy", *approve, plan("--workflow", "undeploy"))
    assert result.exit_code == 0, result.output


def test_a_check_can_expect_a_plan(project: Path) -> None:
    check = "{implementation: Cmd, inputs: {cmd: 'true'}}"
    standard = "          Standard:\n"
    change(project, standard, f"          Install: {{check: {check}}}\n{standard}")
    digest = plan("--workflow", "check")
    assert run("check", "--expect-plan", plan()).exit_code == 64
    assert not (project / "jobs").exists()
    result = run("check", "--expect-plan", digest)
    assert result.exit_code == 0, result.output
    assert list((project / "jobs").glob("*.log"))


def test_a_dry_run_isnt_the_expected_plan(project: Path) -> None:
    assert deploy(plan(), "--dryrun").exit_code == 64
    assert deploy(plan("--dryrun"), "--dryrun").exit_code == 0


def test_a_detached_job(project: Path) -> None:
    def detach(digest: str) -> "subprocess.CompletedProcess[str]":
        command = [sys.executable, "-m", "unfurl", "deploy", "--detach", "--approve", "--dirty=ok"]
        command += ["--skip-local-install", "--expect-plan", digest, "--output", "json"]
        return subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL)

    refused = detach("0123")
    assert refused.returncode == 64 and "run_file" not in refused.stdout
    assert "the plan isn't the expected one" in refused.stderr and plan() in refused.stderr
    started = detach(plan())
    assert started.returncode == 0, started.stderr
    assert "run_file" in json.loads(started.stdout)
    done = subprocess.run([sys.executable, "-m", "unfurl", "job", "wait"], check=True)
    assert done.returncode == 0


def test_where_the_digest_is(project: Path, tmp_path: Path) -> None:
    path = tmp_path / "plan.jsonl"
    command = [sys.executable, "-m", "unfurl", "plan", "--output", "json", "--events", str(path)]
    done = subprocess.run(
        [*command, "--skip-local-install"], capture_output=True, text=True, check=True
    )
    digest = done.stderr.split("Plan digest: ")[1].split()[0]
    assert isinstance(json.loads(done.stdout), list)
    (planned,) = [e for e in read(path) if e["event"] == "planned"]
    assert planned["plan_digest"] == digest


def test_a_changed_secret_doesnt_change_the_digest(project: Path) -> None:
    secret = "second: {type: Shell, properties: {command: {eval: {sensitive: "
    change(project, secret + '"true # hush"', secret + '{get_env: HUSH}')
    with pytest.MonkeyPatch.context() as env:
        env.setenv("HUSH", "true # one")
        digest = plan()
        env.setenv("HUSH", "true # two")
        assert plan() == digest
