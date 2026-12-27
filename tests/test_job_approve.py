"""``unfurl job approve`` asks in a terminal before it runs the job that a chat planned."""

import contextlib
import itertools
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import git
import pytest

from unfurl.__main__ import _ask_for_approval
from unfurl.approval import (
    ApprovalRequest,
    StepResult,
    _request_path,
    load_request,
    save_request,
)
from unfurl.job import JobApproval, approve_jobs_setting
from unfurl.jobruns import find_runs, pid_exists
from unfurl.localenv import LocalEnv, Project
from unfurl.repo import GitRepo
from unfurl.reporting import MAX_WILL_RUN, planned_tasks
from unfurl.util import UnfurlError
from unfurl.yamlloader import FileValue

from . import test_events
from .test_closed_terminal import QUESTION, Terminal
from .test_events import read, run
from .test_job_runs import _records_the_interruption, interruptible, job_json, running_task, wait_for
from .test_steps import MANIFEST

assert interruptible  # a fixture
project = test_events.project

WARNING = "WARNING: this plan isn't the one that the chat made."


def approve(*args: str, options: List[str] = [], **env: str) -> Terminal:
    env = {"UNFURL_APPROVE": "1", **env}  # it has no effect
    return Terminal(sys.executable, "-m", "unfurl", *options, "job", "approve", *args, **env)


def ask(
    project: Path,
    workflow: str = "deploy",
    ensemble: str = "ensemble.yaml",
    instances: Optional[List[str]] = None,
    dryrun: bool = False,
    step_results: Optional[Dict[str, StepResult]] = None,
    planned: str = "now",
) -> ApprovalRequest:
    """Plan a job, and save it like the chat's server does."""
    events = project / "plan.jsonl"
    path = project / ensemble
    command = [sys.executable, "-m", "unfurl", "--prompt-executor=caller", "plan"]
    command += [f"--workflow={'undeploy' if workflow == 'teardown' else workflow}"]
    command += [f"--events={events}", *(f"--instance={name}" for name in instances or [])]
    command += ["--dryrun"] if dryrun else []
    for step_id, result in (step_results or {}).items():
        command.append(f"--step-result={step_id}={json.dumps(result)}")
    subprocess.run([*command, str(path)], check=True, capture_output=True)
    (plan,) = [e for e in read(events) if e["event"] == "planned"]
    events.unlink()
    request: ApprovalRequest = {
        "planned": planned,
        "workflow": workflow,
        "instances": instances or [],
        "dryrun": dryrun,
        "step_results": step_results or {},
        "digest": plan["plan_digest"],
        "tasks": planned_tasks(plan["plan"]),
    }
    save_request(str(path), request)
    return request


def request_file(project: Path, ensemble: str = "ensemble.yaml") -> Path:
    return Path(_request_path(str(project / ensemble)))


def change(project: Path, old: str, new: str) -> None:
    path = project / "ensemble.yaml"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


def jobs(project: Path, ensemble: str = "ensemble.yaml") -> List[str]:
    return [found.record["workflow"] for found in find_runs(str(project / ensemble))]


def test_yes_runs_the_job_once(project: Path, tmp_path: Path) -> None:
    ask(project)
    path = request_file(project)
    assert path.parent == project / "jobs" and path.stat().st_mode & 0o777 == 0o600
    assert [entry.name for entry in path.parent.iterdir()] == [path.name]
    assert job_json("list") == []
    log = tmp_path / "my.log"
    # a quiet command shows the job too
    terminal = approve(options=["--quiet", f"--logfile={log}"])
    shown = terminal.read_until(QUESTION)
    assert not jobs(project) and path.exists()
    assert f"Ensemble: {project / 'ensemble.yaml'}\nWorkflow: deploy\n" in shown
    assert "Tasks:\n  configure first\n  configure second\nproceed" in shown
    assert WARNING not in shown and "Only these instances" not in shown
    terminal.answer("y")
    assert terminal.wait() == 0, terminal.output
    assert "Task succeeded" in log.read_text()
    assert not path.exists()
    assert jobs(project) == ["deploy"]

    again = approve()
    assert again.wait() == 1
    assert "No job is waiting for your approval" in again.output and QUESTION not in again.output
    assert jobs(project) == ["deploy"]


def test_no_removes_the_request(project: Path) -> None:
    ask(project)
    terminal = approve()
    terminal.answer("n")
    assert terminal.wait() == 1
    assert not request_file(project).exists() and not jobs(project)


def test_ctrl_c_at_the_question_keeps_the_request(project: Path) -> None:
    ask(project)
    terminal = approve()
    terminal.read_until(QUESTION)
    time.sleep(0.5)  # until it reads a key
    terminal.send("\x03")
    assert terminal.wait() == 1
    assert request_file(project).exists() and not jobs(project)


def test_changed_tasks_are_shown(project: Path) -> None:
    ask(project)
    change(project, "        second:", "        other:")
    terminal = approve()
    shown = terminal.read_until(QUESTION)
    assert f"{WARNING}\n  Added: configure other\n  Removed: configure second\n" in shown
    terminal.answer("y")
    assert terminal.wait() == 0
    # the plan that it showed ran
    assert [t["instance"] for t in job_json("status")["finished"]] == ["first", "other"]


def test_changed_inputs_are_shown(project: Path) -> None:
    ask(project)
    change(project, 'command: "true"', 'command: "true again"')
    terminal = approve()
    shown = terminal.read_until(QUESTION)
    assert f"{WARNING}\n  The tasks are the same, but their inputs" in shown
    assert "Added:" not in shown and "Removed:" not in shown
    terminal.answer("n")
    assert terminal.wait() == 1


def test_a_long_plan_is_compared_as_a_whole() -> None:
    plan = [{"instance": str(i), "operation": "check"} for i in range(MAX_WILL_RUN + 5)]
    assert planned_tasks(plan)[-1] == f"check {MAX_WILL_RUN + 4}"


@pytest.mark.parametrize("key", ["y", "n"])
def test_a_request_that_was_replaced(project: Path, key: str) -> None:
    ask(project)
    terminal = approve()
    terminal.read_until(QUESTION)
    ask(project, planned="later")
    terminal.answer(key)
    assert terminal.wait() == 1
    assert ("the chat's request was replaced or removed" in terminal.output) is (key == "y")
    request, _ = load_request(str(project / "ensemble.yaml"))
    assert request and request["planned"] == "later"
    assert not jobs(project) and not (project / "ensemble.yaml.lock").exists()


def test_a_request_that_was_replaced_before_it_was_shown(project: Path) -> None:
    ask(project)
    _, old = load_request(str(project / "ensemble.yaml"))
    ask(project, planned="later")
    terminal = Terminal(
        sys.executable, "-m", "unfurl", "deploy", "--approve", f"--approval-request={old}"
    )
    assert terminal.wait() == 1
    assert QUESTION not in terminal.output and "was replaced or removed" in terminal.output
    assert request_file(project).exists() and not jobs(project)


def test_it_needs_a_terminal(project: Path) -> None:
    ask(project)
    _, request_hash = load_request(str(project / "ensemble.yaml"))
    for args in (
        ["job", "approve"],
        ["deploy", "--approve", f"--approval-request={request_hash}"],
        ["deploy", "--approve", "--approval-request="],
        ["check", f"--approval-request={request_hash}"],
        ["deploy", "--approve", "--detach", f"--approval-request={request_hash}"],
    ):
        done = subprocess.run(
            [sys.executable, "-m", "unfurl", *args],
            input="y\n",
            env={**os.environ, "UNFURL_APPROVE": "1"},
            capture_output=True,
            text=True,
        )
        assert done.returncode == 2 and "needs a terminal" in done.stderr, args
        assert "--approve to" not in done.stdout + done.stderr
        # "job approve" refuses before it plans
        assert ("unfurl job approve needs" in done.stderr) is (args[0] == "job")
    assert request_file(project).exists() and not jobs(project)


def test_there_is_no_approve_option(project: Path) -> None:
    ask(project)
    terminal = approve("--approve")
    assert terminal.wait() == 2 and "No such option" in terminal.output


CHECK = "          Install: {check: {implementation: Cmd, inputs: {cmd: 'true'}}}\n"


@pytest.mark.parametrize("workflow", ["check", "teardown"])
def test_every_workflow_asks(project: Path, workflow: str) -> None:
    standard = "          Standard:\n"
    change(project, standard, CHECK + standard)
    delete = "              delete: {implementation: Cmd, inputs: {cmd: 'true'}}\n"
    change(project, "              configure:\n", delete + "              configure:\n")
    assert run("deploy").exit_code == 0
    ask(project, workflow)
    terminal = approve()
    shown = terminal.read_until(QUESTION)
    assert f"Workflow: {workflow}\n" in shown and WARNING not in shown
    assert jobs(project) == ["deploy"]
    terminal.answer("y")
    assert terminal.wait() == 0
    ran = "undeploy" if workflow == "teardown" else workflow
    assert jobs(project) == [ran, "deploy"]


def test_some_instances_and_a_dry_run(project: Path) -> None:
    change(project, "shell: true", "shell: true\n                  dryrun: --dry")
    ask(project, instances=["first"], dryrun=True)
    terminal = approve()
    shown = terminal.read_until(QUESTION)
    assert "Workflow: deploy (dry run)\nOnly these instances: first\n" in shown
    assert WARNING not in shown
    terminal.answer("y")
    assert terminal.wait() == 0
    found = job_json("status")
    assert found["dryrun"] and [t["instance"] for t in found["finished"]] == ["first"]


def test_two_ensembles_in_one_folder(project: Path) -> None:
    text = (project / "ensemble.yaml").read_text()
    (project / "other.yaml").write_text(text.replace("first", "uno"))
    ask(project)
    ask(project, ensemble="other.yaml")
    terminal = approve("other.yaml")
    assert "Tasks:\n  configure uno\n" in terminal.read_until(QUESTION)
    terminal.answer("y")
    assert terminal.wait() == 0
    assert request_file(project).exists() and not request_file(project, "other.yaml").exists()
    assert jobs(project) == [] and jobs(project, "other.yaml") == ["deploy"]


def _steps(project: Path) -> str:
    """Run a job that hands out a step, and return the step's ID."""
    manifest = MANIFEST.replace("CHANGE", "the DNS change").replace("INSTRUCTIONS", "Approve it")
    (project / "ensemble.yaml").write_text(manifest)
    ask(project)
    terminal = approve()
    terminal.answer("y")
    assert terminal.wait() == 65
    assert "To continue, tell the chat that the job is done." in terminal.output
    assert "--step-result" not in terminal.output
    (step,) = job_json("status")["pending_steps"]
    return step["step_id"]


def test_step_results(project: Path) -> None:
    step_id = _steps(project)
    ticket = "\x1b[2J\u202eMARKER"
    ask(project, step_results={step_id: {"outputs": {"ticket": ticket}}})
    terminal = approve()
    shown = terminal.read_until(QUESTION)
    result = '{"outputs": {"ticket": "\\u001b[2J\\u202eMARKER"}}'
    assert f"Result of step {step_id} (configure manual): {result}\n" in shown
    assert "\x1b[2J" not in shown and "\u202e" not in shown
    terminal.answer("y")
    assert terminal.wait() == 0
    assert job_json("status")["phase"] == "completed"


@pytest.mark.parametrize("closed", [True, False])
def test_a_closed_terminal_isnt_a_no(
    project: Path, monkeypatch: pytest.MonkeyPatch, closed: bool
) -> None:
    """Reading a terminal that just closed can return nothing before the SIGHUP arrives."""
    ask(project)
    _, request_hash = load_request(str(project / "ensemble.yaml"))
    monkeypatch.setattr("unfurl.approval.describe_request", lambda job, request: "")
    monkeypatch.setattr("unfurl.__main__.yesno", lambda prompt: False)
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: not closed))
    job: Any = SimpleNamespace(manifest=SimpleNamespace(path=str(project / "ensemble.yaml")))
    assert not _ask_for_approval(job, request_hash)
    assert request_file(project).exists() is closed


def test_the_requests_text_is_escaped(project: Path) -> None:
    request = ask(project)
    request["tasks"] = ["configure first", "configure second", "delete \x1b[8mx\nfake line"]
    save_request(str(project / "ensemble.yaml"), request)
    terminal = approve()
    assert "  Removed: delete \\u001b[8mx\\nfake line\n" in terminal.read_until(QUESTION)
    assert "\x1b[8m" not in terminal.output
    terminal.answer("n")
    terminal.wait()
    request["instances"] = ["first", "\x1b[8mx"]
    save_request(str(project / "ensemble.yaml"), request)
    terminal = approve()
    shown = terminal.read_until(QUESTION)
    assert "Only these instances: first, \\u001b[8mx\n" in shown and "\x1b[8m" not in shown
    terminal.answer("n")
    assert terminal.wait() == 1


@pytest.mark.parametrize(
    "changes",
    [{"workflow": "run"}, {"step_results": {"../x": {"error": "no"}}}, {"tasks": None}],
)
def test_an_invalid_request(project: Path, changes: Dict[str, object]) -> None:
    ask(project)
    path = request_file(project)
    path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))
    with pytest.raises(UnfurlError, match="isn't a valid request"):
        load_request(str(project / "ensemble.yaml"))
    path.write_text("{")
    terminal = approve()
    assert terminal.wait() == 1 and "isn't a valid request" in terminal.output


def test_a_job_that_cant_start_keeps_the_request(project: Path) -> None:
    ask(project)
    lock = project / "ensemble.yaml.lock"
    lock.write_text(str(os.getpid()))
    terminal = approve()
    terminal.answer("y")
    assert terminal.wait() == 1 and "already created by another process" in terminal.output
    assert request_file(project).exists() and not jobs(project)
    lock.unlink()
    assert run("deploy").exit_code == 0
    terminal = approve()
    assert terminal.wait() == 0
    assert "nothing to do, so no job started" in terminal.output
    assert QUESTION not in terminal.output and jobs(project) == ["deploy"]


def test_a_failed_job(project: Path) -> None:
    change(project, 'command: "true"', 'command: "false"')
    ask(project)
    terminal = approve()
    terminal.answer("y")
    assert terminal.wait() == 64
    assert job_json("status")["phase"] == "failed"


def _runtime(project: Path) -> Path:
    """A venv runtime that runs this Python and records that it was used."""
    bin = project / ".venv" / "bin"
    bin.mkdir(parents=True)
    python = bin / "python"
    used = project / "used"
    python.write_text(
        f'#!/bin/sh\necho "$*" >> {shlex.quote(str(used))}\nexec {shlex.quote(sys.executable)} "$@"\n'
    )
    python.chmod(0o755)
    return used


def test_a_venv_runtime(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ask(project)
    used = _runtime(project)
    monkeypatch.delenv("UNFURL_NORUNTIME", raising=False)
    terminal = approve()
    assert WARNING not in terminal.read_until(QUESTION)
    terminal.answer("y")
    assert terminal.wait() == 0
    (command,) = used.read_text().splitlines()
    assert "--no-runtime" in command and " deploy " in command and "job approve" not in command
    # a prompt operation goes back to the chat
    assert "--prompt-executor=caller" in command and "--jobexitcode=error" in command
    assert terminal.output.count(QUESTION) == 1 and jobs(project) == ["deploy"]


@pytest.mark.parametrize("runtime", [False, True])
@pytest.mark.parametrize("ctrl_c", [True, False])
def test_an_interrupted_job_saves_what_it_did(
    interruptible: Path, monkeypatch: pytest.MonkeyPatch, runtime: bool, ctrl_c: bool
) -> None:
    project = interruptible
    # a terminal also sends the signal to the task's command
    change(project, "exit 1' TERM", "exit 1' TERM INT HUP")
    ask(project)
    if runtime:
        used = _runtime(project)
        monkeypatch.delenv("UNFURL_NORUNTIME", raising=False)
    terminal = approve()
    terminal.answer("y")
    running_task(project)
    if ctrl_c:
        terminal.send("\x03")
    else:  # "job approve" passes it on, so the job gets it twice
        os.killpg(terminal.process.pid, signal.SIGHUP)
    code = 1 if ctrl_c else 129
    assert terminal.wait() == code
    _records_the_interruption(project, "interrupted", code)
    assert job_json("status")["outcome"] == "interrupted"  # it wasn't killed
    assert not runtime or used.exists()


APPROVE = [sys.executable, "-m", "unfurl", "job", "approve"]
ENDINGS = ["sigterm", "close", "close in a shell"]


@pytest.fixture(params=ENDINGS)
def ending(request: pytest.FixtureRequest) -> str:
    """Only "job approve" gets a SIGTERM, or its terminal closes, which it runs in with or without a shell."""
    return str(request.param)


def _end(ending: str, terminal: Terminal) -> int:
    """End the command, and return its exit code once nothing of it is left."""
    if ending == "sigterm":
        terminal.process.terminate()
        code = terminal.wait()
    else:
        terminal.close()
        code = terminal.process.wait(60)
    terminal.check_nothing_runs()
    return code


@pytest.fixture(params=[False, True], ids=["local", "venv"])
def maybe_runtime(
    request: pytest.FixtureRequest, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if request.param:
        _runtime(project)
        monkeypatch.delenv("UNFURL_NORUNTIME", raising=False)


def _start(ending: str) -> Terminal:
    if ending == "close in a shell":
        return Terminal("/bin/sh", "-c", f"{shlex.join(APPROVE)}; exit $?")
    return Terminal(*APPROVE)


EXIT_CODES = {"sigterm": 143, "close": 129, "close in a shell": -signal.SIGHUP}


def test_the_end_of_a_running_job(interruptible: Path, maybe_runtime: None, ending: str) -> None:
    project = interruptible
    change(project, "exit 1' TERM; ", f"exit 1' TERM HUP; echo $$ > {project}/pid; ")
    ask(project)
    terminal = _start(ending)
    task = 0
    try:
        terminal.answer("y")
        running_task(project)
        task = int(wait_for((project / "pid").read_text))
        assert _end(ending, terminal) == EXIT_CODES[ending]
        assert not pid_exists(task)
    finally:
        for stop, pid in ((os.killpg, terminal.process.pid), (os.kill, task)):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                if pid:
                    stop(pid, signal.SIGKILL)
    code = 143 if ending == "sigterm" else 129
    _records_the_interruption(project, "interrupted", code)
    assert job_json("status")["outcome"] == "interrupted"  # it wasn't killed


def test_the_end_of_the_question(
    project: Path, maybe_runtime: None, ending: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # .coveragerc's sigterm setting replaces unfurl's own SIGTERM handler
    monkeypatch.delenv("COVERAGE_PROCESS_START", raising=False)
    ask(project)
    terminal = _start(ending)
    terminal.read_until(QUESTION)
    time.sleep(0.5)  # until it reads a key
    assert _end(ending, terminal) == EXIT_CODES[ending]
    assert request_file(project).exists() and not jobs(project)
    assert not (project / "ensemble.yaml.lock").exists()


@pytest.mark.parametrize("overlap", [True, False])
def test_two_terminals_answer_at_once(project: Path, overlap: bool) -> None:
    go = project / "go"
    change(project, 'command: "true"', f'command: "echo x >> {project}/ran; until [ -e {go} ]; do sleep 0.1; done"')
    if not overlap:
        go.touch()
    ask(project)
    terminals = [approve(), approve()]
    try:
        for terminal in terminals:
            terminal.read_until(QUESTION)
        time.sleep(0.5)  # until both read a key
        for terminal in terminals:
            terminal.send("y")
        if overlap:  # the other one ends while the job runs

            def one_ended() -> bool:
                for terminal in terminals:
                    terminal._read(0)
                return any(terminal.process.poll() is not None for terminal in terminals)

            wait_for(one_ended)
            wait_for((project / "ran").exists)
            assert (project / "ensemble.yaml.lock").exists()
    finally:
        go.touch()
    codes = [terminal.wait() for terminal in terminals]
    assert sorted(codes) == [0, 1], [terminal.output for terminal in terminals]
    refused = terminals[codes.index(1)].output
    refusals = ("already created by another process", "File exists", "was replaced or removed")
    assert any(refusal in refused for refusal in refusals), refused
    assert (project / "ran").read_text() == "x\n" and jobs(project) == ["deploy"]
    assert [t["instance"] for t in job_json("status")["finished"]] == ["first", "second"]
    assert not request_file(project).exists()
    assert not (project / "ensemble.yaml.lock").exists()


def test_the_request_isnt_an_uncommitted_file(project: Path) -> None:
    _git(project, "init")
    _git(project, "add", ".")
    _git(project, "commit", "-m", "x")
    ask(project)
    status = subprocess.run(["git", "status", "--short"], capture_output=True, text=True).stdout
    assert "jobs/" in status
    command = [sys.executable, "-m", "unfurl", "deploy", "--approve", "--dirty=abort"]
    done = subprocess.run([*command, "ensemble.yaml"], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    (project / "new").write_text("")
    done = subprocess.run([*command, "--force", "ensemble.yaml"], capture_output=True, text=True)
    assert done.returncode == 64 and "uncommitted files" in done.stderr + done.stdout


MAIN, LOCAL, SECRETS = "unfurl.yaml", "local/unfurl.yaml", "secrets/secrets.yaml"
HOME = ("home/" + MAIN, "home/" + LOCAL, "home/" + SECRETS)
ONLY_COUNTS = "It only counts in the home project"


def _git(folder: Path, *args: str) -> None:
    user = ["-c", "user.name=x", "-c", "user.email=x@example.com"]
    allow = ["-c", "protocol.file.allow=always"]
    subprocess.run(["git", *user, *allow, *args], cwd=folder, check=True, capture_output=True)


def _set(path: Path, key: str = "approve_jobs", **environments: Optional[str]) -> None:
    """Write a file with the key in these environments. A project's file also includes the others."""
    path.parent.mkdir(parents=True, exist_ok=True)
    config: Dict[str, Any] = {
        "environments": {name: {"ai": {key: where}} for name, where in environments.items()}
    }
    if path.name == MAIN and path.parent.name not in ("local", "Local", "shared", "source"):
        config["apiVersion"] = "unfurl/v1.0.0"
        config["kind"] = "Project"
        config["ensembles"] = [{"file": "ensemble.yaml", "environment": "production"}]
        config["+?include-secrets"] = SECRETS
        config["+?include-local"] = LOCAL
    path.write_text(json.dumps(config))


def _edit(path: Path, **keys: Any) -> None:
    path.write_text(json.dumps({**json.loads(path.read_text()), **keys}))


@pytest.fixture
def settings(project: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project in a git repository, with a home project."""
    _set(project / MAIN)
    _set(project / "home" / MAIN)
    (project / ".gitignore").write_text("**/local\n**/secrets\nhome\n")
    _git(project, "init")
    _git(project, "add", ".")
    monkeypatch.setenv("UNFURL_HOME", str(project / "home"))
    return project


def _setting(project: Path, ensemble: str = "ensemble.yaml") -> JobApproval:
    return approve_jobs_setting(LocalEnv(str(project / ensemble)))


Files = Dict[str, Dict[str, str]]


@pytest.mark.parametrize(
    "files, expected, why",
    [
        ({}, "terminal", ""),
        # the files where "chat" counts
        ({LOCAL: {"defaults": "chat"}}, "chat", ""),
        ({LOCAL: {"production": "chat"}}, "chat", ""),
        *(({file: {"defaults": "chat"}}, "chat", "") for file in HOME),
        # and where it doesn't
        ({MAIN: {"defaults": "chat"}}, "terminal", MAIN),
        ({MAIN: {"production": "chat"}}, "terminal", MAIN),
        ({SECRETS: {"defaults": "chat"}}, "terminal", SECRETS),
        ({MAIN: {"defaults": "chat"}, LOCAL: {"defaults": "chat"}}, "chat", ""),
        # "terminal" counts in any file, whichever one wins when they're merged
        *(
            ({file: {"defaults": "terminal"}, other: {"production": "chat"}}, "terminal", "wins")
            for file, other in itertools.permutations([MAIN, LOCAL, SECRETS, *HOME], 2)
        ),
        ({LOCAL: {"production": "chat"}, SECRETS: {"production": "terminal"}}, "terminal", "wins"),
        ({MAIN: {"production": "terminal"}, HOME[0]: {"production": "chat"}}, "terminal", "wins"),
        # in one file, the named environment wins over defaults
        ({LOCAL: {"defaults": "terminal", "production": "chat"}}, "chat", ""),
        ({LOCAL: {"defaults": "chat", "production": "terminal"}}, "terminal", ""),
        # other environments
        ({LOCAL: {"staging": "chat"}}, "terminal", ""),
        ({LOCAL: {"defaults": "chat"}, MAIN: {"staging": "terminal"}}, "chat", ""),
    ],
)
def test_the_setting(settings: Path, files: Files, expected: str, why: str) -> None:
    for name, environments in files.items():
        _set(settings / name, **environments)
    found = _setting(settings)
    assert found.where == expected
    assert (why in found.why) if why else not found.why, found.why
    if why and why != "wins":
        assert ONLY_COUNTS in found.why


@pytest.mark.parametrize("file", [LOCAL, HOME[0]])
def test_a_misspelled_setting_means_terminal(settings: Path, file: str) -> None:
    _set(settings / file, key="aprove_jobs", defaults="chat")
    assert _setting(settings) == ("terminal", "")


def test_terminal_in_defaults_next_to_another_setting(settings: Path) -> None:
    _set(settings / LOCAL, defaults="chat")
    _set(settings / MAIN, defaults="terminal")
    environments = json.loads((settings / MAIN).read_text())["environments"]
    environments["production"] = {"ai": {"max_access": "read"}}
    _edit(settings / MAIN, environments=environments)
    assert _setting(settings).where == "terminal"


@pytest.mark.parametrize("file", [MAIN, LOCAL, SECRETS, *HOME])
@pytest.mark.parametrize("other", [LOCAL, HOME[0]])
def test_an_invalid_value_in_any_file(settings: Path, file: str, other: str) -> None:
    _set(settings / other, defaults="chat")
    _set(settings / file, defaults="Terminal")
    with pytest.raises(UnfurlError):
        _setting(settings)


@pytest.mark.parametrize("folder", ["local", "Local"])
def test_chat_in_a_local_config_that_git_tracks(settings: Path, folder: str) -> None:
    """On a case-insensitive filesystem, the project also includes a "Local" folder's file."""
    _set(settings / folder / MAIN, defaults="chat")
    assert _setting(settings).where == ("chat" if (settings / LOCAL).exists() else "terminal")
    _git(settings, "add", "-f", folder)
    assert _setting(settings).where == "terminal"
    if (settings / LOCAL).exists():
        assert ONLY_COUNTS in _setting(settings).why


def test_chat_in_a_local_config_if_git_fails(
    settings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set(settings / LOCAL, defaults="chat")
    monkeypatch.setattr(GitRepo, "run_cmd", lambda *args, **kw: (128, "", "fatal"))
    assert _setting(settings).where == "terminal"


def test_chat_in_a_local_config_without_git(
    settings: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    copy = tmp_path_factory.mktemp("copy")
    _set(copy / MAIN)
    _set(copy / LOCAL, defaults="chat")
    shutil.copy(settings / "ensemble.yaml", copy)
    assert _setting(copy).where == "chat"


@pytest.mark.parametrize("link", ["local", LOCAL])
def test_chat_through_a_link(settings: Path, link: str) -> None:
    """A committed link can lead to another committed file."""
    _set(settings / "shared" / MAIN, defaults="chat")
    (settings / link).parent.mkdir(exist_ok=True)
    (settings / link).symlink_to(settings / ("shared" if link == "local" else "shared/unfurl.yaml"))
    found = _setting(settings)
    assert found.where == "terminal" and ONLY_COUNTS in found.why


def test_chat_in_a_submodule(
    settings: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    source = tmp_path_factory.mktemp("submodule") / "source"
    _set(source / MAIN, defaults="chat")
    _git(source, "init")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "x")
    _git(settings, "submodule", "add", "-f", str(source), "local")
    found = _setting(settings)
    assert found.where == "terminal" and ONLY_COUNTS in found.why


def test_chat_in_a_file_that_the_local_config_includes(settings: Path) -> None:
    _set(settings / "local" / "more.yaml", defaults="chat")
    _set(settings / LOCAL)
    _edit(settings / LOCAL, **{"+include": "more.yaml"})
    found = _setting(settings)
    assert found.where == "terminal" and "more.yaml" in found.why
    # home's own files count
    _edit(settings / HOME[0], **{"+include-more": "../local/more.yaml"})
    assert _setting(settings).where == "terminal"
    _set(settings / "home" / "more.yaml", defaults="chat")
    _edit(settings / HOME[0], **{"+include-more": "more.yaml"})
    assert _setting(settings).where == "chat"


@pytest.mark.parametrize("name", ["production", "defaults"])
def test_a_part_of_the_local_config_doesnt_count(settings: Path, name: str) -> None:
    """A committed file can't apply the user's setting to another environment."""
    _set(settings / LOCAL, staging="chat")
    part = {"+include": f"{LOCAL}#/environments/staging"}
    _edit(settings / MAIN, environments={name: part})
    found = _setting(settings)
    assert found.where == "terminal" and "#/environments/staging" in found.why


def test_an_environment_that_is_the_local_config(settings: Path) -> None:
    _set(settings / LOCAL)
    (settings / LOCAL).write_text(json.dumps({"ai": {"approve_jobs": "chat"}}))
    config = {"apiVersion": "unfurl/v1.0.0", "kind": "Project"}
    config_file = settings / MAIN
    config_file.write_text(json.dumps(config))
    _edit(config_file, environments={"defaults": {"+include": LOCAL}})
    found = _setting(settings)
    assert found.where == "terminal" and ONLY_COUNTS in found.why


@pytest.mark.parametrize("twice", [False, True])
def test_terminal_in_a_nested_include(settings: Path, twice: bool) -> None:
    _set(settings / LOCAL, defaults="chat")
    (settings / "ai.yaml").write_text(json.dumps({"approve_jobs": "terminal"}))
    ai = {"+include": "ai.yaml", "approve_jobs": "chat"}  # chat wins when they're merged
    environments = {"production": {"ai": ai}}
    # the second time, the file is already loaded
    environments = {"staging": {"ai": {"+include": "ai.yaml"}}, **environments} if twice else environments
    _edit(settings / MAIN, environments=environments)
    found = _setting(settings)
    assert found.where == "terminal" and "ai.yaml" in found.why


@pytest.mark.parametrize("file, other", [(MAIN, HOME[0]), (HOME[0], LOCAL)])
def test_terminal_from_another_part_of_the_file(settings: Path, file: str, other: str) -> None:
    _set(settings / other, defaults="chat", production="chat")
    _set(settings / file, staging="terminal")
    environments = json.loads((settings / file).read_text())["environments"]
    environments["production"] = {"ai": {"+/environments/staging/ai": None}}
    _edit(settings / file, environments=environments)
    found = _setting(settings)
    assert found.where == "terminal" and "which wins" in found.why


def test_a_removed_chat_doesnt_count(settings: Path) -> None:
    _set(settings / HOME[1], defaults="chat")
    assert _setting(settings).where == "chat"
    _edit(settings / HOME[0], environments={"defaults": {"ai": {"+%": "whiteout"}}})
    assert _setting(settings).where == "terminal"


def test_a_remote_file_isnt_named(settings: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = "https://user:hunter2@example.com/config.yaml"
    values = [FileValue((), url, "chat")]
    monkeypatch.setattr(Project, "find_own_values", lambda *args: values)
    found = _setting(settings)
    assert found.where == "terminal" and "in a remote file." in found.why


def test_the_setting_in_the_ensembles_own_project(settings: Path) -> None:
    """The outer project's environments are merged with the ensemble's own project's."""
    nested = settings / "nested"
    _set(nested / MAIN)
    shutil.copy(settings / "ensemble.yaml", nested)
    _edit(settings / MAIN, ensembles=[{"file": "nested/ensemble.yaml"}])
    local_env = LocalEnv(str(nested / "ensemble.yaml"))
    assert local_env.project and local_env.project.projectRoot == str(settings)
    for own, other in ((nested, settings), (settings, nested)):
        _set(own / LOCAL, defaults="chat")
        assert _setting(nested).where == "chat"
        _git(settings, "add", "-f", str(own / LOCAL))
        assert _setting(nested).where == "terminal"
        _git(settings, "rm", "--cached", "-f", str(own / LOCAL))
        _set(other / LOCAL, defaults="terminal")
        assert _setting(nested).where == "terminal"
        (own / LOCAL).unlink()
        (other / LOCAL).unlink()
        _edit(own / MAIN, environments={"defaults": {"ai": {"approve_jobs": "chat"}}})
        found = _setting(nested)
        assert found.where == "terminal" and str(own / MAIN) in found.why
        _edit(own / MAIN, environments={})


def test_an_ensemble_that_another_project_manages(
    settings: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """The managing project's environments inherit from the project that lists the ensemble."""
    manager = tmp_path_factory.mktemp("manager")
    _set(manager / MAIN)
    _git(manager, "init")
    _git(manager, "add", ".")
    _git(manager, "commit", "-m", "x")
    _git(settings, "commit", "-m", "x")
    entry = {"file": "ensemble.yaml", "environment": "production", "managedBy": "manager"}
    revision = GitRepo(git.Repo(manager)).get_initial_revision()
    place = {"url": f"file:{manager}", "initial": revision}
    local = {str(manager): {**place, "project": "manager"}}
    _edit(settings / MAIN, ensembles=[entry], projects={"manager": place}, localRepositories=local)
    project = LocalEnv(str(settings / "ensemble.yaml")).project
    assert project and project.projectRoot == str(manager)
    assert _setting(settings).where == "terminal"
    for own, other in ((settings, manager), (manager, settings)):
        _set(own / LOCAL, defaults="chat")
        assert _setting(settings).where == "chat"
        _set(other / LOCAL, defaults="terminal")
        assert _setting(settings).where == "terminal"
        (other / LOCAL).unlink()
        _git(own, "add", "-f", LOCAL)
        assert _setting(settings).where == "terminal"
        (own / LOCAL).unlink()
