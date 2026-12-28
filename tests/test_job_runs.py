"""A job writes a run file, so that other processes can see how it's going."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterator, Optional

import pytest
from click.testing import CliRunner

from unfurl.__main__ import cli
from unfurl.configurator import ConfiguratorResult, Status
from unfurl.configurators.shell import _stop_grace_period
from unfurl.job import _interrupted_result
from unfurl.jobruns import JobRun, find_runs

from . import test_events
from .test_events import run

project = test_events.project

ENV_OPTIONS = ["--skip-local-install", "--dirty=ok", "--approve"]


def job(*args: str) -> Any:
    return CliRunner().invoke(cli, ["job", *args])


def job_json(*args: str) -> Any:
    result = job(*args, "--output", "json")
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def wait_for(found: Callable[[], Any], timeout: float = 30) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = found()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out")


def _accept_sigint() -> None:
    # a shell starts its background commands with SIGINT ignored, and the test's jobs inherit that
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def start(project: Path, *args: str, **kw: Any) -> "subprocess.Popen[str]":
    return subprocess.Popen(
        [sys.executable, "-m", "unfurl", *args],
        preexec_fn=_accept_sigint,
        cwd=project,
        text=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **kw,
    )


@pytest.fixture
def slow(project: Path) -> Iterator[Path]:
    """A project whose first task runs until the file "go" exists."""
    path = project / "ensemble.yaml"
    path.write_text(
        path.read_text().replace(
            'command: "true"', f'command: "touch {project}/up; until [ -e {project}/go ]; do sleep 0.1; done"'
        )
    )
    yield project
    (project / "go").touch()  # stop a command that outlived its test


def running_task(project: Path) -> JobRun:
    def found() -> Any:
        runs = find_runs(str(project / "ensemble.yaml"))
        return (project / "up").exists() and runs and runs[0].progress().running and runs[0]

    return wait_for(found)


def test_a_finished_job(project: Path) -> None:
    result = run("deploy", "--var", "password", "hunter2hunter2", "--jobexitcode", "error")
    assert result.exit_code == 0, result.output
    (path,) = (project / "jobs").glob("*.run.json")
    assert path.stat().st_mode & 0o777 == 0o600
    text = path.read_text()
    assert "hunter2" not in text and "password" not in text
    record = json.loads(text)
    assert record["workflow"] == "deploy" and record["exit_code"] == 0
    assert record["options"] == dict(jobexitcode="error", repair="error")
    assert Path(record["log"]).parent == project / "jobs" and Path(record["log"]).exists()
    assert Path(record["events"]).parent == project / "jobs"

    found = job_json("status")
    assert found["phase"] == "completed" and found["job"] == record["job"]
    assert [t["instance"] for t in found["finished"]] == ["first", "second"]
    assert not found["running"] and not found["waiting"]
    (listed,) = job_json("list")
    assert listed["job"] == record["job"] and listed["phase"] == "completed"
    assert f"Job {record['job']}: completed" in job("status", record["job"]).output
    assert record["job"] in job("list").output


def test_the_other_phases(project: Path) -> None:
    assert job_json("list") == []
    assert job("status").exit_code == 1

    assert run("deploy", "--step").exit_code == 0
    found = job_json("status")
    assert found["phase"] == "waiting_for_caller"
    assert [t["instance"] for t in found["waiting"]] == ["second"]

    path = project / "ensemble.yaml"
    path.write_text(path.read_text().replace('command: "true"', 'command: "false"'))
    run("deploy", "--jobexitcode", "error")
    found = job_json("status")
    assert found["phase"] == "failed" and found["exit_code"] == 64
    assert Path(found["log"]).exists()
    assert len(job_json("list")) == 2
    assert len(job_json("list", "--limit", "1")) == 1
    missing = job("status", "A0000000")
    assert missing.exit_code == 1 and "A0000000" in str(missing.exception)


def test_no_run_file_without_a_job(project: Path) -> None:
    assert run("plan").exit_code == 0
    run("deploy", "--no-approve")  # there's no terminal, so it's declined
    assert not list(project.glob("jobs/*.run.json"))


def test_an_unwritable_run_file(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(self: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("unfurl.jobruns.RunFile.save", fail)
    result = run("deploy", "--jobexitcode", "error")
    assert result.exit_code == 0, result.output
    assert not list(project.glob("jobs/*.run.json"))


def test_a_running_job_that_gets_killed(slow: Path, caplog: pytest.LogCaptureFixture) -> None:
    process = start(slow, "deploy", *ENV_OPTIONS, "ensemble.yaml")
    try:
        found = running_task(slow)
        assert found.record["pid"] == process.pid
        shown = job_json("status")
        assert shown["phase"] == "running"
        assert [t["instance"] for t in shown["running"]] == ["first"]
        assert Path(shown["events"]).exists() and Path(shown["log"]).exists()
        assert job_json("list")[0]["phase"] == "running"
    finally:
        process.send_signal(signal.SIGKILL)
        process.communicate()
    shown = job_json("status")
    assert shown["phase"] == "interrupted"
    assert [t["instance"] for t in shown["interrupted"]] == ["first"]
    assert 'Interrupted: "configure" on "first"' in job("status").output

    (slow / "go").touch()
    during = f'job {found.id} was interrupted during "configure" on "first"'
    again = run("deploy")
    # the killed job couldn't remove its lock
    assert again.exit_code == 1
    lock = slow / "ensemble.yaml.lock"
    message = str(again.exception)
    assert "No process on this machine has that ID any more" in message
    assert during in message and f"delete {lock}" in message
    assert lock.exists()
    lock.unlink()
    warnings = [r.getMessage() for r in caplog.records if "half done" in r.getMessage()]
    assert warnings and during in warnings[0]
    caplog.clear()
    assert run("deploy").exit_code == 0
    assert during in caplog.text
    caplog.clear()
    assert run("deploy").exit_code == 0  # the last job wasn't interrupted
    assert "half done" not in caplog.text


def test_the_ensemble_is_locked_by_a_running_job(slow: Path) -> None:
    process = start(slow, "deploy", *ENV_OPTIONS, "ensemble.yaml")
    try:
        found = running_task(slow)
        message = str(run("deploy").exception)
        assert f"already created by another process {process.pid}" in message
        assert f"It's running job {found.id}: \"configure\" on \"first\"" in message
        # the job that couldn't start doesn't hide the running one
        assert job_json("status")["job"] == found.id
    finally:
        (slow / "go").touch()
        process.communicate(timeout=60)
    assert job_json("status")["phase"] == "completed"


def _fake_run(project: Path, **changes: Any) -> Dict[str, Any]:
    run("deploy")
    (path,) = project.glob("jobs/*.run.json")
    record = json.loads(path.read_text())
    for key in ("outcome", "ended", "summary", "exit_code"):
        del record[key]
    Path(record["events"]).unlink()
    path.write_text(json.dumps(dict(record, **changes)))
    return job_json("status")


def test_another_process_has_the_id(project: Path) -> None:
    assert _fake_run(project, pid=os.getpid())["phase"] == "interrupted"


def test_the_hosts_name_changes(slow: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    process = start(slow, "deploy", *ENV_OPTIONS, "ensemble.yaml")
    try:
        running_task(slow)
        monkeypatch.setattr("unfurl.jobruns.socket.gethostname", lambda: "renamed")
        assert job_json("status")["phase"] == "running"
    finally:
        (slow / "go").touch()
        process.communicate(timeout=60)


def test_a_job_on_another_host(project: Path) -> None:
    assert _fake_run(project, host="elsewhere")["phase"] == "unknown"
    assert "elsewhere" in job("status").output


def detach(project: Path, *args: str, approve: bool = True, **kw: Any) -> Any:
    options = [*ENV_OPTIONS] if approve else ENV_OPTIONS[:-1]
    env = {k: v for k, v in os.environ.items() if k != "UNFURL_APPROVE"}
    command = [sys.executable, "-m", "unfurl", "deploy", "--detach", *options, *args]
    return subprocess.run(
        [*command, "ensemble.yaml"],
        cwd=project,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,  # returns once every process that has the pipes closed them
        text=True,
        timeout=60,
        **kw,
    )


def test_a_detached_job_outlives_its_shell(slow: Path) -> None:
    # a shell in a session of its own, so the test can kill its whole process group
    shell = subprocess.Popen(
        f"{sys.executable} -m unfurl deploy --detach --output json --jobexitcode error"
        f" {' '.join(ENV_OPTIONS)} ensemble.yaml; echo; echo =$?; sleep 60",
        shell=True,
        cwd=slow,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    assert shell.stdout
    text = "".join(iter(shell.stdout.readline, "=0\n"))
    started = json.loads(text)
    os.killpg(shell.pid, signal.SIGKILL)
    shell.wait()
    shell.stdout.close()

    assert running_task(slow).id == started["job"]
    assert job("wait", "--timeout", "0.2").exit_code == 75
    jobs = slow / "jobs"
    paths = [Path(started[name]) for name in ("log", "events", "output", "run_file")]
    for path in paths:
        assert path.parent == jobs and path.stat().st_mode & 0o777 == 0o600, path
    (slow / "go").touch()
    waited = job("wait", started["job"], "--timeout", "60", "--output", "json")
    assert waited.exit_code == 0, waited.output
    found = json.loads(waited.stdout)
    assert found["phase"] == "completed" and [Path(found[n]).exists() for n in ("log", "events")]
    assert [found[name] for name in ("log", "events", "output")] == [str(p) for p in paths[:3]]
    assert test_events.read(paths[1])[-1]["event"] == "job_finished"
    log = paths[0].read_text()  # from before and after it moved
    assert "Creating deploy job" in log and "Task succeeded" in log
    assert '"tasks"' in paths[2].read_text()  # the summary


def test_wait_exits_like_the_job(project: Path) -> None:
    path = project / "ensemble.yaml"
    path.write_text(path.read_text().replace('command: "true"', 'command: "false"'))
    started = detach(project, "--jobexitcode", "error")
    assert started.returncode == 0, started.stderr
    assert "is running in the background" in started.stdout
    waited = job("wait", "--timeout", "60")
    assert waited.exit_code == 64 and ": failed" in waited.output
    assert 'Failed: "configure" on "first"' in waited.output


def test_a_detached_job_that_cant_start(project: Path) -> None:
    declined = detach(project, approve=False)
    assert declined.returncode == 1 and "no tty: assuming no" in declined.stdout

    lock = project / "ensemble.yaml.lock"
    lock.write_text(str(os.getpid()))
    locked = detach(project)
    assert locked.returncode == 1 and "already created by another process" in locked.stderr
    lock.unlink()

    path = project / "ensemble.yaml"
    path.write_text(path.read_text().replace("type: Shell", "type: Missing", 1))
    bad = detach(project)
    assert bad.returncode == 64 and "Missing" in bad.stderr
    assert not list(project.glob("jobs/*.run.json"))
    assert not list(project.glob("jobs/*.out"))


def test_an_unwritable_jobs_folder_stops_a_detached_job(project: Path) -> None:
    (project / "jobs").write_text("not a folder")
    result = detach(project)
    assert result.returncode == 1, result.stderr
    assert not (project / "ensemble.yaml.lock").exists()


@pytest.mark.skipif(sys.version_info < (3, 11), reason="Python 3.10 has no -P")
def test_a_detached_job_doesnt_import_from_the_project(project: Path) -> None:
    (project / "colorsys.py").write_text("raise Exception('from the project')")
    command = [sys.executable, "-P", "-m", "unfurl", "deploy", "--detach", *ENV_OPTIONS]
    result = subprocess.run(
        [*command, "ensemble.yaml"], cwd=project, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    assert job("wait").exit_code == 0


def test_detach_with_options_it_cant_have(project: Path) -> None:
    result = run("deploy", "--detach", "--interactive")
    assert result.exit_code == 2 and "--detach" in result.output


def test_cancel_after_the_current_task(slow: Path) -> None:
    started = detach(slow, "--output", "json", "--jobexitcode", "error")
    job_id = json.loads(started.stdout)["job"]
    running_task(slow)
    result = job("cancel", job_id)
    assert result.exit_code == 0 and 'after its current task: "configure" on "first"' in result.output
    assert job_json("status")["phase"] == "running"
    (slow / "go").touch()
    waited = job("wait", "--timeout", "60", "--output", "json")
    assert waited.exit_code == 65
    found = json.loads(waited.stdout)
    assert found["phase"] == found["outcome"] == "cancelled"
    assert [t["instance"] for t in found["finished"]] == ["first"]
    assert [t["instance"] for t in found["waiting"]] == ["second"]
    assert not list(slow.glob("jobs/*.cancel"))
    late = job("cancel", job_id)
    assert late.exit_code == 1 and "isn't running, it's cancelled" in str(late.exception)

    assert run("deploy").exit_code == 0  # continues where it stopped
    assert [t["instance"] for t in job_json("status")["finished"]] == ["second"]


CLEANUP = "trap 'sleep 0.5; touch %s/cleaned; exit 1' TERM; touch %s/up; while :; do sleep 0.1; done"


def _records_the_interruption(project: Path, phase: str, code: int) -> None:
    waited = job("wait", "--timeout", "60", "--output", "json")
    assert waited.exit_code == code
    found = json.loads(waited.stdout)
    assert found["phase"] == phase
    assert [t["instance"] for t in found["interrupted"]] == ["first"]
    assert not found["running"]
    assert (project / "cleaned").exists()
    assert not (project / "ensemble.yaml.lock").exists()
    status = CliRunner().invoke(cli, ["status", "--output", "json", "ensemble.yaml"])
    children = json.loads(status.stdout)["children"]
    (first,) = [child for child in children if child["name"] == "first"]
    assert first["status"] == "error"


@pytest.fixture
def interruptible(project: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project whose first task runs until it gets a signal."""
    # .coveragerc's sigterm setting replaces unfurl's own SIGTERM handler
    monkeypatch.delenv("COVERAGE_PROCESS_START", raising=False)
    path = project / "ensemble.yaml"
    path.write_text(
        path.read_text().replace('command: "true"', f'command: "{CLEANUP % (project, project)}"')
    )
    return project


def test_cancel_now(interruptible: Path, caplog: pytest.LogCaptureFixture) -> None:
    project = interruptible
    path = project / "ensemble.yaml"
    # its command stops when the test says so
    text = path.read_text().replace("sleep 0.5", f"until test -e {project}/go; do sleep 0.1; done")
    path.write_text(text.replace("shell: true", "shell: true\n                  stop_grace_period: 60"))
    job_id = json.loads(detach(project, "--output", "json").stdout)["job"]
    running_task(project)
    assert job("cancel", job_id, "--now").exit_code == 0
    assert "already being interrupted" in job("cancel", job_id, "--now").output
    assert "already being interrupted" in job("cancel", job_id).output
    (project / "go").touch()
    _records_the_interruption(project, "cancelled", 143)

    path.write_text(path.read_text().replace("while :; do sleep 0.1; done", "true"))
    assert run("deploy").exit_code == 0
    assert f'job {job_id} was interrupted during "configure" on "first"' in caplog.text
    assert [t["instance"] for t in job_json("status")["finished"]] == ["first", "second"]


@pytest.mark.parametrize("sig, code", [(signal.SIGTERM, 143), (signal.SIGINT, 1)])
def test_a_signal_saves_what_the_job_did(
    interruptible: Path, sig: signal.Signals, code: int
) -> None:
    project = interruptible
    process = start(project, "deploy", *ENV_OPTIONS, "ensemble.yaml")
    running_task(project)
    process.send_signal(sig)
    process.communicate(timeout=60)
    assert process.returncode == code
    _records_the_interruption(project, "interrupted", code)


def test_a_signal_stops_a_background_task(interruptible: Path) -> None:
    project = interruptible
    path = project / "ensemble.yaml"
    path.write_text(path.read_text().replace("shell: true", "shell: true\n                  background: true"))
    process = start(project, "deploy", *ENV_OPTIONS, "ensemble.yaml")
    wait_for((project / "up").exists)
    time.sleep(0.5)  # let the job suspend the task
    process.send_signal(signal.SIGTERM)
    process.communicate(timeout=60)
    _records_the_interruption(project, "interrupted", 143)


@pytest.mark.parametrize(
    "cmd, seconds",
    [("helm upgrade x", 60), (["/usr/bin/tofu", "apply"], 60), ("echo helm", 5), ([], 5)],
)
def test_how_long_a_command_gets_to_stop(cmd: Any, seconds: float) -> None:
    task: Any = SimpleNamespace(inputs={})
    assert _stop_grace_period(task, cmd) == seconds
    task.inputs["stop_grace_period"] = 1
    assert _stop_grace_period(task, cmd) == 1


@pytest.mark.parametrize("operation, status", [("check", None), ("create", Status.error)])
def test_an_interrupted_check_keeps_the_status(operation: str, status: Optional[Status]) -> None:
    task: Any = SimpleNamespace(configSpec=SimpleNamespace(operation=operation))
    result = _interrupted_result(task, ConfiguratorResult(False, None))
    assert result.status is status and result.modified is (False if status is None else None)


@pytest.mark.parametrize("detached", [False, True])
def test_a_dry_run(project: Path, detached: bool) -> None:
    path = project / "ensemble.yaml"
    path.write_text(path.read_text().replace("shell: true", "shell: true\n                  dryrun: --dry"))
    result = detach(project, "--dryrun") if detached else run("deploy", "--dryrun")
    assert (result.returncode if detached else result.exit_code) == 0
    assert job("wait", "--timeout", "60").exit_code == 0
    found = job_json("status")
    assert found["dryrun"] and found["phase"] == "completed"
    for name in ("log", "events"):
        assert Path(found[name]).parent == project / "planned" and Path(found[name]).exists()


def test_a_detached_job_with_nothing_to_do(project: Path) -> None:
    assert run("deploy").exit_code == 0
    result = detach(project, "--output", "json")
    assert result.returncode == 0, result.stderr
    assert "run_file" not in json.loads(result.stdout)
    assert len(job_json("list")) == 1


def test_a_detached_job_that_stops_before_its_tasks(project: Path) -> None:
    path = project / "ensemble.yaml"
    good = path.read_text()
    path.write_text(good.replace('command: "true"', "command: {eval: {secret: missing}}"))
    result = detach(project)
    assert result.returncode == 64, result.stderr
    other = project / "other"
    other.mkdir()
    (other / "file").write_text("1")
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"]):
        user = ["-c", "user.name=x", "-c", "user.email=x@example.com"]
        subprocess.run(["git", *user, *args], cwd=other, check=True)
    (other / "file").write_text("2")
    path.write_text(
        good.replace("    node_types:", "    repositories: {other: {url: 'file:other'}}\n    node_types:", 1)
    )
    result = detach(project, "--dirty=abort")
    assert result.returncode == 64 and "uncommitted files" in result.stderr + result.stdout
    assert not list(project.glob("jobs/*.run.json"))


def test_a_job_that_cant_be_saved(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(self: Any, job: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("unfurl.yamlmanifest.YamlManifest.commit_job", fail)
    assert run("deploy").exit_code == 1
    found = job_json("status")
    assert found["phase"] == "failed" and found["exit_code"] == 1
    assert Path(found["log"]).exists()
