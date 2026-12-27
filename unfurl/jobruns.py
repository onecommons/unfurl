# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""Record the jobs that run on an ensemble, so that another process can see how they're going."""

import contextlib
import glob
import json
import os
import signal
import socket
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, Iterator, List, Optional

from typing_extensions import TypedDict

from .logs import getLogger
from .projectpaths import Folders
from .util import get_base_dir

if sys.platform != "win32":
    import fcntl

if TYPE_CHECKING:
    from .job import Job

logger = getLogger("unfurl")

RUN_EXT = ".run.json"
CANCEL_EXT = ".cancel"  # its existence asks the job to stop

# a job's phase
RUNNING = "running"
WAITING = "waiting_for_caller"
COMPLETED = "completed"
FAILED = "failed"
CANCELLED = "cancelled"
INTERRUPTED = "interrupted"
UNKNOWN = "unknown"

# options that are safe to record: the others can hold secrets
RECORDED_OPTIONS = (
    "instance",
    "template",
    "dryrun",
    "check",
    "force",
    "upgrade",
    "prune",
    "repair",
    "run_until",
    "step",
    "timeout",
    "commit",
    "push",
    "jobexitcode",
    "use_environment",
)


class RunRecord(TypedDict, total=False):
    """The content of a run file."""

    job: str
    ensemble: str
    workflow: str
    dryrun: bool
    pid: int
    host: str
    started: str
    log: str
    events: Optional[str]
    output: str  # what a detached job prints
    options: Dict[str, Any]
    # set when the job ends: "finished", "cancelled", "interrupted" or "aborted"
    ended: str
    outcome: str
    exit_code: int
    summary: Dict[str, Any]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _try_lock(fd: int) -> bool:
    """Lock an open file without waiting. False if another process has locked it."""
    if sys.platform != "win32":
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


class RunFile:
    """The run file of a job in this process.

    It stays locked until the job ends: the operating system unlocks it if the process dies."""

    def __init__(self, job: "Job", log: str, options: Dict[str, Any]) -> None:
        # also for a dry run: the next plan moves the "planned" folder
        self.path = job.log_path(ext=RUN_EXT)
        self.record = RunRecord(
            job=job.changeId,
            ensemble=os.path.realpath(job.manifest.path or ""),
            workflow=job.jobOptions.workflow,
            dryrun=job.dry_run,
            pid=os.getpid(),
            host=socket.gethostname(),
            started=utc_now(),
            options={k: options[k] for k in RECORDED_OPTIONS if options.get(k)},
        )
        self.set_paths(log, job.events.path if job.events else None)
        self._fd: Optional[int] = None

    def set_paths(self, log: str, events: Optional[str]) -> None:
        self.record["log"] = os.path.abspath(log)
        self.record["events"] = os.path.abspath(events) if events else None

    def start(self) -> None:
        """Write the file. The job goes on without one if it can't be written."""
        try:
            self.save()
        except OSError as err:
            logger.warning("Can't write the job's run file %s: %s", self.path, err)

    def save(self) -> None:
        """Replace the file, and lock the new one before others can see it."""
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        new = f"{self.path}.{os.getpid()}.tmp"
        fd = os.open(new, os.O_CREAT | os.O_TRUNC | os.O_RDWR, 0o600)
        try:
            os.write(fd, json.dumps(self.record, indent=2, default=str).encode())
            _try_lock(fd)
            os.replace(new, self.path)
        except BaseException:
            os.close(fd)
            raise
        self.close()
        self._fd = fd

    def is_cancelled(self) -> bool:
        """Whether "unfurl job cancel" asked this job to stop."""
        return os.path.exists(_cancel_path(self.path))

    def remove(self) -> None:
        self.close()
        os.unlink(self.path)

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def finish(
        self,
        outcome: str,
        exit_code: int,
        summary: Dict[str, Any],
        log: str,
        events: Optional[str],
    ) -> None:
        """If the file was written, record how the job ended and where its files are now."""
        if self._fd is None:
            return
        record = self.record
        record["ended"] = utc_now()
        record["outcome"] = outcome
        record["exit_code"] = exit_code
        record["summary"] = summary
        self.set_paths(log, events)
        self.start()
        self.close()
        with contextlib.suppress(OSError):
            os.unlink(_cancel_path(self.path))


def _cancel_path(run_path: str) -> str:
    return run_path[: -len(RUN_EXT)] + CANCEL_EXT


def _is_locked(path: str) -> bool:
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        return not _try_lock(fd)
    finally:
        os.close(fd)


def pid_exists(pid: int) -> Optional[bool]:
    """Whether a process on this machine has the ID, or None if that can't be checked."""
    if sys.platform == "win32":
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@dataclass
class Progress:
    """What a job's events say about its tasks."""

    running: List[Dict[str, Any]] = field(default_factory=list)
    interrupted: List[Dict[str, Any]] = field(default_factory=list)
    waiting: List[Dict[str, Any]] = field(default_factory=list)
    finished: List[Dict[str, Any]] = field(default_factory=list)
    job_finished: Optional[Dict[str, Any]] = None


def _read_events(path: str) -> Iterator[Dict[str, Any]]:
    try:
        with open(path) as f:
            for line in f:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue  # the line is still being written
                if isinstance(event, dict):
                    yield event
    except OSError:
        return


def read_progress(path: str) -> Progress:
    """Read which tasks run, wait and have finished from an events file."""
    progress = Progress()
    running: Dict[Any, Dict[str, Any]] = {}
    waiting: Dict[Any, Dict[str, Any]] = {}
    for event in _read_events(path):
        name = event.get("event")
        if name == "job_finished":
            progress.job_finished = event
            continue
        if "task_id" not in event:
            continue
        # jobs on external ensembles write to the same file
        key = (event.get("job_id"), event["task_id"])
        task = {k: event.get(k) for k in ("task_id", "instance", "operation")}
        if name == "started":
            waiting.pop(key, None)
            running[key] = dict(task, since=event.get("time"))
        elif name == "interrupted":
            progress.interrupted.append(task)
        elif name == "waiting":
            waiting[key] = dict(task, waits_for=event.get("waits_for"))
        elif name in ("finished", "skipped"):
            running.pop(key, None)
            waiting.pop(key, None)
            summary = event.get("task")
            if isinstance(summary, dict):
                if summary.get("waiting"):
                    step = summary.get("step")
                    waiting[key] = dict(task, step_id=step["step_id"]) if step else task
                else:
                    progress.finished.append(dict(task, status=summary.get("status")))
    progress.running = list(running.values())
    progress.waiting = list(waiting.values())
    return progress


class JobRun:
    """A job found by its run file."""

    def __init__(self, path: str, record: RunRecord) -> None:
        self.path = path
        self.record = record

    @property
    def id(self) -> str:
        return self.record["job"]

    @property
    def on_this_host(self) -> bool:
        return self.record.get("host") == socket.gethostname()

    def is_alive(self) -> Optional[bool]:
        """Whether the job's process is running, or None if that can't be checked."""
        if sys.platform == "win32":
            return None
        # a process can reuse the ID, and a forked child can keep the lock
        if pid_exists(self.record["pid"]) and _is_locked(self.path):
            return True  # also if the host's name changed since
        return False if self.on_this_host else None

    def events_path(self) -> Optional[str]:
        """Where the events file is, also if the job was killed after moving it."""
        path = self.record.get("events")
        if path and not os.path.exists(path):
            jobs, name = os.path.split(self.path)
            moved = name[: -len(RUN_EXT)] + ".events.jsonl"
            found = glob.glob(os.path.join(glob.escape(os.path.dirname(jobs)), "*", moved))
            return found[0] if found else None
        return path

    def progress(self) -> Progress:
        path = self.events_path()
        return read_progress(path) if path else Progress()

    def phase(self, progress: Optional[Progress] = None) -> str:
        """The job's phase: one of the constants in this module."""
        record = self.record
        if "outcome" in record:
            return _finished_phase(record["outcome"], record.get("summary") or {})
        alive = self.is_alive()
        if alive:
            return RUNNING
        current = _read_record(self.path)  # it can have ended since it was read
        if current and "outcome" in current:
            self.record = current
            return self.phase()
        if alive is None:
            return UNKNOWN
        last = (progress or self.progress()).job_finished
        if last:
            return _finished_phase(last["outcome"], last["job"])
        return INTERRUPTED

    def cancel(self, now: bool = False) -> bool:
        """Ask the job to stop after its current task, or with ``now`` interrupt that task.

        False if it's already being interrupted: another signal would kill it before it cleans up."""
        path = _cancel_path(self.path)
        with open(path, "a+") as f:
            f.seek(0)
            if f.read():
                return False
            if now:
                f.write("now")
        if now:
            os.kill(self.record["pid"], signal.SIGTERM)
        return True

    def as_json(self) -> Dict[str, Any]:
        """The run file's content with the job's phase and its tasks."""
        progress = self.progress()
        # first, as it can update the record
        phase = self.phase(progress)
        if phase != RUNNING and "outcome" in self.record:
            progress = self.progress()
        found: Dict[str, Any] = dict(self.record, phase=phase, run_file=self.path)
        found["running"] = [] if phase == INTERRUPTED else progress.running
        found["interrupted"] = _interrupted_tasks(phase, progress)
        found.update(waiting=progress.waiting, finished=progress.finished)
        return found


def _interrupted_tasks(phase: str, progress: Progress) -> List[Dict[str, Any]]:
    # a process that was killed couldn't say which tasks it was running
    return progress.interrupted + (progress.running if phase == INTERRUPTED else [])


def _finished_phase(outcome: str, summary: Dict[str, Any]) -> str:
    if outcome in (CANCELLED, INTERRUPTED):
        return outcome
    if outcome == "aborted" or summary.get("status") == "error":
        return FAILED
    if summary.get("waiting") and not summary.get("error"):
        return WAITING
    return COMPLETED


def _read_record(path: str) -> Optional[RunRecord]:
    try:
        with open(path) as f:
            record = json.load(f)
    except (OSError, ValueError):
        return None
    if isinstance(record, dict) and "job" in record and "pid" in record:
        return RunRecord(**record)
    return None


def find_runs(ensemble_path: str) -> List[JobRun]:
    """The jobs that ran on the ensemble in this checkout, newest first."""
    jobs = os.path.join(glob.escape(get_base_dir(ensemble_path)), Folders.jobs)
    ensemble = os.path.realpath(ensemble_path)
    runs = []
    for path in glob.glob(os.path.join(jobs, "*" + RUN_EXT)):
        record = _read_record(path)
        # ensembles in the same folder share its jobs folder
        if record and record.get("ensemble") == ensemble:
            runs.append(JobRun(path, record))
    runs.sort(key=lambda run: run.record.get("started", ""), reverse=True)
    return runs


def interrupted_job(ensemble_path: str) -> str:
    """Which task the last job on the ensemble was interrupted in, if it was, or ""."""
    for run in find_runs(ensemble_path):
        if run.record.get("dryrun"):
            continue
        progress = run.progress()
        phase = run.phase(progress)
        tasks = _interrupted_tasks(phase, progress)
        if phase != INTERRUPTED and not tasks:
            return ""
        during = f" during {task_names(tasks)}" if tasks else ""
        return f"job {run.id} was interrupted{during}"
    return ""


def describe_lock_owner(ensemble_path: str, lock_path: str, pid: int) -> str:
    """Say whether the process that locked the ensemble still runs, and which job it is."""
    run = next((r for r in find_runs(ensemble_path) if r.record["pid"] == pid), None)
    if run and "outcome" not in run.record and run.is_alive() is None:
        return f"It's running job {run.id} on {run.record.get('host')}."
    alive: Optional[bool] = pid_exists(pid)
    if run and "outcome" not in run.record:
        progress = run.progress()
        alive = run.is_alive()
        if alive:
            running = f': {task_names(progress.running)}' if progress.running else ""
            return f"It's running job {run.id}{running}."
    if alive is not False:
        return ""
    interrupted = interrupted_job(ensemble_path)
    was = f" ({interrupted})" if interrupted else ""
    return (
        f"No process on this machine has that ID any more{was}. "
        f"If no other machine is running a job on this ensemble, delete {lock_path} to unlock it."
    )


def task_names(tasks: List[Dict[str, Any]]) -> str:
    return ", ".join(f'"{task["operation"]}" on "{task["instance"]}"' for task in tasks)
