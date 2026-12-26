"""A signal that arrives while a command starts stops it."""

import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Iterator, List

import pytest

from unfurl.configurators import shell
from unfurl.configurators.shell import ShellConfigurator, _hold_signals

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX signals")


@pytest.fixture(autouse=True)
def accept_sigint() -> Iterator[None]:
    # a shell starts its background commands with SIGINT ignored
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, before)


def test_a_signal_waits_for_the_end_of_the_context() -> None:
    reached = False
    with pytest.raises(KeyboardInterrupt):
        with _hold_signals():
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.01)
            reached = True
    assert reached and signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_a_handler_can_replace_itself() -> None:
    def handler(signum: int, frame: Any) -> None:
        signal.signal(signum, signal.SIG_DFL)
        raise SystemExit(143)

    before = signal.signal(signal.SIGTERM, handler)
    try:
        with pytest.raises(SystemExit):
            with _hold_signals():
                os.kill(os.getpid(), signal.SIGTERM)
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
    finally:
        signal.signal(signal.SIGTERM, before)


def test_ignored_and_default_signals_are_left_alone() -> None:
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with _hold_signals():
            assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, before)


def test_it_does_nothing_in_another_thread() -> None:
    errors: List[BaseException] = []

    def hold() -> None:
        try:
            with _hold_signals():
                pass
        except BaseException as err:
            errors.append(err)

    thread = threading.Thread(target=hold)
    thread.start()
    thread.join()
    assert not errors


@pytest.mark.parametrize("start", ["_start_process", "run_process"])
def test_a_signal_while_the_command_starts_stops_it(
    monkeypatch: pytest.MonkeyPatch, start: str
) -> None:
    started: List["subprocess.Popen[Any]"] = []

    class InterruptedPopen(subprocess.Popen):
        def __init__(self, *args: Any, **kw: Any) -> None:
            super().__init__(*args, **kw)
            started.append(self)
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.01)  # an exception here would leave the caller without the process

    monkeypatch.setattr(shell.subprocess, "Popen", InterruptedPopen)
    with pytest.raises(KeyboardInterrupt):
        if start == "_start_process":
            shell._start_process(["sleep", "30"], 1)
        else:
            ShellConfigurator.run_process(object.__new__(ShellConfigurator), ["sleep", "30"])
    (proc,) = started
    assert proc.returncode == -signal.SIGTERM
