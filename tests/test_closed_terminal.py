"""A job saves its state when its terminal closes or its output can't be written."""

import contextlib
import os
import select
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterator, List, Optional

import pytest

if sys.platform == "win32":
    pytest.skip("needs a pseudo-terminal", allow_module_level=True)

import fcntl
import pty
import termios

from unfurl.jobruns import find_runs, pid_exists

from . import test_events
from .test_job_runs import _records_the_interruption, interruptible, job_json, running_task, wait_for

assert interruptible  # a fixture
project = test_events.project

QUESTION = "proceed with job? [yN] "
DEPLOY = [sys.executable, "-m", "unfurl", "deploy", "--dirty=ok"]


class Terminal:
    """Runs a command on a pseudo-terminal of its own."""

    def __init__(self, *command: str, cwd: Optional[Path] = None, **env: str) -> None:
        self._fd, child_fd = pty.openpty()
        # so that a key only shows up when the question reads it
        modes = termios.tcgetattr(child_fd)
        modes[3] &= ~termios.ECHO
        termios.tcsetattr(child_fd, termios.TCSANOW, modes)

        def use_terminal() -> None:
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
            signal.signal(signal.SIGINT, signal.SIG_DFL)

        self.process = subprocess.Popen(
            command,
            cwd=cwd,
            env={**os.environ, **env},
            stdin=child_fd,
            stdout=child_fd,
            stderr=child_fd,
            start_new_session=True,
            preexec_fn=use_terminal,
        )
        os.close(child_fd)
        self.output = ""

    def _has_output(self, timeout: float) -> bool:
        poll = select.poll()  # select.select() can't watch a descriptor over 1023
        poll.register(self._fd, select.POLLIN)
        return bool(poll.poll(timeout * 1000))

    def _read(self, timeout: float) -> bool:
        """Read some output. False if there's no more."""
        if self._has_output(timeout):
            try:
                data = os.read(self._fd, 65536)
            except OSError:  # Linux raises it when the command has ended
                return False
            self.output += data.decode(errors="replace").replace("\r\n", "\n")
            return bool(data)
        return True

    def read_until(self, text: str, timeout: float = 60) -> str:
        deadline = time.monotonic() + timeout
        while text not in self.output:
            assert time.monotonic() < deadline and self._read(0.5), self.output
        return self.output

    def send(self, text: str) -> None:
        os.write(self._fd, text.encode())

    def answer(self, key: str) -> None:
        """Press a key until the question shows it: what's typed too early is dropped."""
        self.read_until(QUESTION)
        while f"{QUESTION}{key}" not in self.output:
            self.send(key)
            assert self._read(0.5), self.output

    def wait(self, timeout: float = 60) -> int:
        deadline = time.monotonic() + timeout
        while self._read(0.2) and self.process.poll() is None:
            assert time.monotonic() < deadline, self.output
        while self._has_output(0) and self._read(0):
            pass
        code = self.process.wait(timeout)
        os.close(self._fd)
        return code

    def close(self) -> None:
        """Close the terminal, like its window does."""
        os.close(self._fd)

    def check_nothing_runs(self) -> None:
        """Check that no process of the command's session is left."""

        def gone() -> bool:
            try:
                os.killpg(self.process.pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:  # macOS: only zombies are left
                pass
            return False

        wait_for(gone)


@pytest.fixture
def logging_as_usual(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the tests' setting that raises logging's errors."""
    monkeypatch.delenv("UNFURL_RAISE_LOGGING_EXCEPTIONS", raising=False)


def _trap_hangup(project: Path) -> None:
    """Make the task record its pid, and clean up after a SIGHUP or SIGINT too."""
    path = project / "ensemble.yaml"
    text = path.read_text()
    assert "exit 1' TERM; " in text
    path.write_text(text.replace("exit 1' TERM; ", f"exit 1' TERM HUP INT; echo $$ > {project}/pid; "))


@contextlib.contextmanager
def _running_deploy(project: Path, *command: str) -> Iterator[Terminal]:
    _trap_hangup(project)
    terminal = Terminal(*command)
    task = 0
    try:
        terminal.read_until("started task")
        running_task(project)
        task = int(wait_for((project / "pid").read_text))
        yield terminal
        assert not pid_exists(task)
    finally:
        for stop, pid in ((os.killpg, terminal.process.pid), (os.kill, task)):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                if pid:
                    stop(pid, signal.SIGKILL)


def _saved(project: Path) -> None:
    _records_the_interruption(project, "interrupted", 129)
    assert job_json("status")["outcome"] == "interrupted"  # it wasn't killed or aborted


@pytest.mark.parametrize("shell", [False, True])
def test_a_deploy_saves_its_state(
    interruptible: Path, logging_as_usual: None, shell: bool
) -> None:
    command = [*DEPLOY, "--approve"]
    if shell:
        command = ["/bin/sh", "-c", f"{shlex.join(command)}; exit $?"]
    with _running_deploy(interruptible, *command) as terminal:
        terminal.close()
        assert terminal.process.wait(60) == (-signal.SIGHUP if shell else 129)
        terminal.check_nothing_runs()
    _saved(interruptible)


def test_a_deploy_that_gets_two_hangups(interruptible: Path, logging_as_usual: None) -> None:
    """A terminal and its shell can both send one."""
    with _running_deploy(interruptible, *DEPLOY, "--approve") as terminal:
        os.kill(terminal.process.pid, signal.SIGHUP)
        time.sleep(0.1)
        terminal.close()
        assert terminal.process.wait(60) == 129
        terminal.check_nothing_runs()
    _saved(interruptible)


def test_output_to_a_file_continues(interruptible: Path, tmp_path: Path) -> None:
    """Only output to a terminal is dropped."""
    _trap_hangup(interruptible)
    output = tmp_path / "output"
    with open(output, "w") as f:
        process = subprocess.Popen([*DEPLOY, "--approve"], stdout=f, stderr=f, start_new_session=True)
    running_task(interruptible)
    before = len(output.read_text())
    process.send_signal(signal.SIGHUP)
    assert process.wait(60) == 129
    assert len(output.read_text()) > before
    _saved(interruptible)


def _piped(project: Path, redirect: str) -> List[str]:
    deploy = shlex.join([*DEPLOY, "--approve"])
    return ["/bin/sh", "-c", f"{deploy} {redirect} | tee {project}/output"]


@pytest.mark.parametrize("redirect", ["", "2>&1"])
def test_closing_the_terminal_of_a_piped_deploy(
    interruptible: Path, logging_as_usual: None, redirect: str
) -> None:
    with _running_deploy(interruptible, *_piped(interruptible, redirect)) as terminal:
        terminal.close()
        terminal.process.wait(60)
        terminal.check_nothing_runs()
    _saved(interruptible)


@pytest.mark.parametrize("redirect", ["", "2>&1"])
def test_ctrl_c_in_a_piped_deploy(
    interruptible: Path, logging_as_usual: None, redirect: str
) -> None:
    """It stops the program that reads the output too."""
    with _running_deploy(interruptible, *_piped(interruptible, redirect)) as terminal:
        terminal.send("\x03")
        terminal.wait()
        terminal.check_nothing_runs()
    _records_the_interruption(interruptible, "interrupted", 1)
    assert job_json("status")["outcome"] == "interrupted"


@pytest.mark.parametrize("output", ["text", "json"])
def test_a_deploy_continues_without_a_reader(
    project: Path, logging_as_usual: None, output: str
) -> None:
    path, go = project / "ensemble.yaml", project / "go"
    path.write_text(test_events.ENSEMBLE % f"echo > {project}/up; until [ -e {go} ]; do sleep 0.1; done")
    reader, writer = os.pipe()
    command = [*DEPLOY, "--approve", "--output", output]
    process = subprocess.Popen(command, stdout=writer, stderr=writer, start_new_session=True)
    os.close(writer)
    try:
        running_task(project)
    finally:
        os.close(reader)
        go.touch()
    assert process.wait(60) == 0
    ended = job_json("status")
    assert ended["phase"] == "completed" and ended["exit_code"] == 0
    assert [task["instance"] for task in ended["finished"]] == ["first", "second"]


def test_a_detached_job_continues(project: Path, logging_as_usual: None) -> None:
    path, go = project / "ensemble.yaml", project / "go"
    path.write_text(test_events.ENSEMBLE % f"echo > {project}/up; until [ -e {go} ]; do sleep 0.1; done")
    command = shlex.join([*DEPLOY, "--approve", "--detach"])
    # the shell stays, like the one in a window
    terminal = Terminal("/bin/sh", "-c", f"{command}; echo exit code $?; sleep 100")
    try:
        terminal.read_until("exit code 0")
        found = running_task(project)
        terminal.close()
        terminal.process.wait(60)
        terminal.check_nothing_runs()
        time.sleep(1)
        assert running_task(project).id == found.id
        assert job_json("status")["phase"] == "running"
    finally:
        go.touch()
    ended = job_json("wait", "--timeout", "60")
    assert ended["phase"] == "completed" and ended["exit_code"] == 0
    assert [task["instance"] for task in ended["finished"]] == ["first", "second"]
    assert not (project / "ensemble.yaml.lock").exists()


def test_closing_at_a_detached_jobs_question(
    project: Path, logging_as_usual: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # coverage's SIGTERM handler can deadlock, and the job's process gets a SIGTERM
    monkeypatch.delenv("COVERAGE_PROCESS_START", raising=False)
    terminal = Terminal(*DEPLOY, "--detach", UNFURL_APPROVE="")
    terminal.read_until(QUESTION)
    time.sleep(0.5)  # until it reads a key
    terminal.close()
    assert terminal.process.wait(60)
    terminal.check_nothing_runs()
    # the job's process has a session of its own
    wait_for(lambda: not (project / "ensemble.yaml.lock").exists())
    assert not find_runs(str(project / "ensemble.yaml"))
