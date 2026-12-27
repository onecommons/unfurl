# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""The jobs that a chat planned and that wait for the user's approval in a terminal."""

import contextlib
import hashlib
import json
import os
import signal
import subprocess
import tempfile
from collections import Counter
from typing import TYPE_CHECKING, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from typing_extensions import TypedDict

from .projectpaths import Folders
from .reporting import JobReporter
from .util import JsonValue, UnfurlError, find_schema_errors

if TYPE_CHECKING:
    from .job import Job

REQUEST_EXT = ".approval.json"


class StepResult(TypedDict, total=False):
    outputs: Dict[str, JsonValue]
    error: str
    modified: bool


class ApprovalRequest(TypedDict):
    """A job that a chat planned."""

    planned: str
    workflow: str
    instances: List[str]
    dryrun: bool
    step_results: Dict[str, StepResult]
    digest: str
    tasks: List[str]


_STRINGS: Dict[str, JsonValue] = {"type": "array", "items": {"type": "string"}}
_REQUEST_SCHEMA: Dict[str, JsonValue] = {
    "type": "object",
    "required": list(ApprovalRequest.__annotations__),
    "properties": {
        "planned": {"type": "string"},
        "workflow": {"enum": ["deploy", "teardown", "stop", "check", "discover"]},
        "instances": _STRINGS,
        "dryrun": {"type": "boolean"},
        # the step IDs are file names in job_options()
        "step_results": {
            "type": "object",
            "propertyNames": {"pattern": "^[a-z0-9]+$"},
            "additionalProperties": {"type": "object"},
        },
        "digest": {"type": "string"},
        "tasks": _STRINGS,
    },
}


def _request_path(ensemble: str) -> str:
    folder, name = os.path.split(os.path.realpath(ensemble))
    return os.path.join(folder, Folders.jobs, name + REQUEST_EXT)


def save_request(ensemble: str, request: ApprovalRequest) -> None:
    """Replace the ensemble's request."""
    path = _request_path(ensemble)
    folder, name = os.path.split(path)
    os.makedirs(folder, exist_ok=True)
    fd, new = tempfile.mkstemp(".tmp", name, folder)  # only the owner can read it
    with os.fdopen(fd, "w") as f:
        json.dump(request, f, indent=2)
    os.replace(new, path)


def remove_request(ensemble: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(_request_path(ensemble))


def _read_request(ensemble: str) -> Tuple[bytes, str]:
    try:
        with open(_request_path(ensemble), "rb") as f:
            content = f.read()
    except FileNotFoundError:
        return b"", ""
    return content, hashlib.sha256(content).hexdigest()


def load_request(ensemble: str) -> Tuple[Optional[ApprovalRequest], str]:
    """The ensemble's request, if it has one, and the hash that identifies it."""
    content, request_hash = _read_request(ensemble)
    if not request_hash:
        return None, ""
    try:
        request: ApprovalRequest = json.loads(content)
        valid = not find_schema_errors(request, _REQUEST_SCHEMA)
    except ValueError:
        valid = False
    if not valid:
        raise UnfurlError(
            f"{_request_path(ensemble)} isn't a valid request: ask the chat to plan the job again"
        )
    return request, request_hash


def take_request(ensemble: str, request_hash: str) -> bool:
    """Remove the ensemble's request if it's the one with this hash."""
    if _read_request(ensemble)[1] != request_hash:
        return False
    try:
        os.unlink(_request_path(ensemble))
    except FileNotFoundError:  # another terminal took it
        return False
    return True


def job_options(
    folder: str,
    instances: Optional[List[str]],
    dryrun: bool,
    step_results: Optional[Mapping[str, StepResult]],
) -> List[str]:
    """The options that a job and its plan share. Results go in files in ``folder``."""
    options = [f"--instance={name}" for name in instances or []]
    if dryrun:
        options.append("--dryrun")
    for step_id, result in (step_results or {}).items():
        path = os.path.join(folder, f"{step_id}.json")
        with open(path, "w") as f:
            json.dump(result, f)
        options.append(f"--step-result={step_id}=@{path}")
    return options


def run_and_wait(
    command: Union[str, List[str]], env: Optional[Dict[str, str]] = None, shell: bool = False
) -> int:
    """Run a command and return its exit code. After a signal, wait until it has cleaned up."""
    process = subprocess.Popen(command, env=env, shell=shell)
    while True:
        try:
            code = process.wait()
        except KeyboardInterrupt:
            continue
        except SystemExit as err:
            if err.code != 129:
                process.terminate()
            elif os.getsid(0) == os.getpid():
                # the terminal closed. Only its session's leader gets a SIGHUP: a shell passes it on
                os.killpg(0, signal.SIGHUP)
            process.wait()
            raise
        return code if code >= 0 else 128 - code  # a signal killed it


def _escape(text: str) -> str:
    """``text`` without characters that a terminal could interpret."""
    return json.dumps(text)[1:-1]


def _difference(request: ApprovalRequest, digest: str, tasks: Sequence[str]) -> List[str]:
    """How a plan with this digest and these tasks differs from the one that the chat made."""
    before, now = Counter(request["tasks"]), Counter(tasks)
    if before == now:
        if digest == request["digest"]:
            return []
        detail = ["  The tasks are the same, but their inputs or the reasons they run aren't."]
    else:
        detail = [f"  Added: {_escape(task)}" for task in (now - before).elements()]
        detail += [f"  Removed: {_escape(task)}" for task in (before - now).elements()]
    return ["WARNING: this plan isn't the one that the chat made.", *detail]


def describe_request(job: "Job", request: ApprovalRequest) -> str:
    """What the user approves: the job, its tasks and step results, and what changed since the chat's plan."""
    options = job.jobOptions
    workflow = "teardown" if options.workflow == "undeploy" else options.workflow
    dryrun = " (dry run)" if job.dry_run else ""
    lines = ["", "A chat asks to run this job:"]
    # first, so that a long result doesn't hide the rest
    for step_id, result in request["step_results"].items():
        step = job.reported_steps.get(step_id)
        name = _escape(f" ({step['operation']} {step['target']})") if step else ""
        lines.append(f"Result of step {step_id}{name}: {json.dumps(result)}")
    lines.append(f"Ensemble: {_escape(job.manifest.path or '')}")
    lines.append(f"Workflow: {_escape(workflow)}{dryrun}")
    if options.instances:
        names = ", ".join(_escape(str(name)) for name in options.instances)
        lines.append(f"Only these instances: {names}")
    tasks = JobReporter.planned_tasks(job)
    lines.append("Tasks:")
    lines += [f"  {_escape(task)}" for task in tasks]
    lines += _difference(request, job.plan_digest or "", tasks)
    return "\n".join(lines)
