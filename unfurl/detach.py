# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""Run a job in a process that outlives the shell that started it.

The parent starts the same command again in its own session. That child plans the job, asks the
parent to approve it, and tells the parent when it runs. They talk over two pipes, a JSON
object per line."""

import json
import os
import subprocess
import sys
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .job import Job
from .jobruns import RunFile
from .logs import move_log_file
from .util import UnfurlError

_PIPES_VAR = "UNFURL_DETACHED_PIPES"


class DetachedCaller:
    """The child's connection to the command that started it."""

    def __init__(self, read_fd: int, write_fd: int) -> None:
        for fd in (read_fd, write_fd):
            os.set_inheritable(fd, False)
        self._answers = os.fdopen(read_fd)
        self._messages = os.fdopen(write_fd, "w")
        self.started = False

    @staticmethod
    def from_environ() -> Optional["DetachedCaller"]:
        """The connection, or None if this process isn't a detached child."""
        pipes = os.environ.pop(_PIPES_VAR, "")
        if not pipes:
            return None
        read_fd, write_fd = pipes.split(",")
        return DetachedCaller(int(read_fd), int(write_fd))

    def _send(self, **message: Any) -> None:
        self._messages.write(json.dumps(message) + "\n")
        self._messages.flush()

    def ask(self, prompt: str) -> bool:
        """Ask the user. No, if the caller is gone."""
        self._send(ask=prompt)
        return self._answers.readline().strip() == "yes"

    def start(self, job: Job, run_file: RunFile, options: Dict[str, Any]) -> None:
        """Write the job's files next to its run file from now on, then let the caller exit."""
        os.makedirs(os.path.dirname(run_file.path), exist_ok=True)
        if not options.get("_user_logfile"):
            log_path = job.log_path()
            move_log_file(options["logfile"], log_path)
            options["logfile"] = log_path
        if job.events and not options.get("events"):
            job.events.move(job.log_path(ext=".events.jsonl"))
        output = os.path.abspath(job.log_path(ext=".out"))
        run_file.set_paths(options["logfile"], job.events.path if job.events else None)
        run_file.record["output"] = output
        run_file.save()
        try:
            _redirect_output(output)
            self._send(started=dict(run_file.record, run_file=os.path.abspath(run_file.path)))
        except BaseException:
            run_file.remove()  # nobody knows about this job, and it won't run
            raise
        self.started = True
        self._answers.close()
        self._messages.close()


def _redirect_output(path: str) -> None:
    """Write this process's stdout and stderr to a file."""
    sys.stdout.flush()
    sys.stderr.flush()
    # owner-only: redaction can miss secrets
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    os.close(fd)


def unfurl_command(args: Sequence[str]) -> List[str]:
    """The command that runs this Unfurl with other arguments."""
    script = sys.argv[0]
    if os.path.basename(script) == "__main__.py":
        # without -P, the child can import modules from the current directory
        safe = ["-P"] if sys.version_info >= (3, 11) and sys.flags.safe_path else []
        return [sys.executable, *safe, "-m", "unfurl", *args]
    return [sys.executable, script, *args]


def run_detached(
    approve: Callable[[str], bool],
) -> Tuple[Optional[Dict[str, Any]], int]:
    """Run this command again in a process of its own.

    Return the job's run record once it runs, or None and an exit code if it won't."""
    if not hasattr(os, "setsid"):
        raise UnfurlError("--detach isn't supported on this platform")
    child_reads, answers_fd = os.pipe()
    messages_fd, child_writes = os.pipe()
    process = subprocess.Popen(
        unfurl_command(sys.argv[1:]),
        env={**os.environ, _PIPES_VAR: f"{child_reads},{child_writes}"},
        stdin=subprocess.DEVNULL,
        pass_fds=(child_reads, child_writes),
        start_new_session=True,
    )
    os.close(child_reads)
    os.close(child_writes)
    try:
        with os.fdopen(messages_fd) as messages, os.fdopen(answers_fd, "w") as answers:
            for line in messages:
                message = json.loads(line)
                if "started" in message:
                    return message["started"], 0
                answers.write("yes\n" if approve(message["ask"]) else "no\n")
                answers.flush()
        code = process.wait()
    except BaseException:
        # it has its own session, so a Ctrl-C here doesn't reach it
        process.terminate()
        process.wait()
        raise
    return None, code if code >= 0 else 128 - code  # a signal killed it
