# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""The tools ``unfurl ai mcp`` gives a chat client, which work on the ensembles in one project.

It keeps no state: the tools run ``unfurl`` commands. Importing it needs Python 3.11 or later."""

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from typing import (
    Annotated,
    Dict,
    Iterator,
    List,
    Literal,
    Optional,
    Sequence,
    Tuple,
    TypeVar,
    Union,
)

import click
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, InputRequiredResult, Tool, ToolAnnotations
from pydantic import ConfigDict, Field, JsonValue, TypeAdapter, with_config
from typing_extensions import NotRequired, TypedDict

from .. import DefaultNames, __version__
from ..approval import job_options, remove_request, save_request
from ..job import JobApproval, approve_jobs_setting
from ..jobruns import find_runs, utc_now
from ..localenv import LocalEnv, Project
from ..logs import SensitiveFilter
from ..reporting import planned_tasks, will_run_summary
from ..util import UnfurlError

T = TypeVar("T")

COMMAND_TIMEOUT = 120  # seconds
PLAN_TIMEOUT = 600  # planning can install tools
MAX_WAIT = 45  # chat apps give up on a call that takes much longer
SHORT_JOB = 10  # how long run_job waits for its job
# errors that only have a tool's arguments, a digest, paths and names. Others can hold sensitive values,
# or be lines that another program printed.
SHOWN_ERRORS = re.compile(
    r"aborting run: the plan isn't the expected one"
    r"|Could not create job: (invalid --step-result|specified instance not found):"
    r"|[^\n]*it needs 3 letters or digits in a row[^\n]*$"
    r"|Lockfile '[^'\n]+' already created by another process \d+\.[^\n]*$"
    r"|No job (\S+ )?ran in this copy of the ensemble$"
    r"|Job \S+ isn't running, it's \w+$"
)

INSTRUCTIONS = """Unfurl deploys services that TOSCA blueprints describe. An ensemble is one deployment of a blueprint, with its recorded state. A job is one run of a workflow, such as deploy, on an ensemble.

The status tools read what Unfurl recorded; they don't check live resources. A job in the phase waiting_for_caller handed out steps: pending_steps shows what each one needs and whether you or the user carries it out."""

JOB_INSTRUCTIONS = """

To change an ensemble, call plan and show the user what will run. They approve each plan, usually in a terminal.

If the plan has approve_command, show the user that command, ask them to run it in a terminal and to tell you when it's done. The job runs there, and run_job refuses it. Don't say that the job ran until you have called job_status after they tell you: if its job is still the plan's latest_job, no new job ran, for example because the user said no. If the plan has why_terminal, tell the user. Never change the approve_jobs setting yourself.

If the plan has no approve_command, the user approves it in the chat. Once they do, call run_job with the plan's ensemble, digest and will_run. If it returns before the job ends, call wait_job until it does. Your client may run tools without asking the user, so never call run_job until the user has approved that plan in the chat.

If a job handed out steps, you do the ones carried_out_by you: don't ask the user for their results. Ask the user for the results of the others. Then call plan again with all the results, and ask the user to approve the new plan."""

EnsembleName = Annotated[
    str,
    Field(description="A name or path from list_ensembles (default: the project's default)"),
]
JobId = Annotated[str, Field(description="Default: the ensemble's latest job")]
Workflow = Annotated[
    Literal["deploy", "teardown", "stop", "check", "discover"],
    Field(
        description="deploy creates or updates the instances, teardown destroys them, stop stops"
        " them, check updates their recorded status from the live resources and discover updates"
        " the ensemble's spec from them"
    ),
]
Instances = Annotated[
    Optional[List[str]], Field(description="Only these instances, by name (default: all)")
]
DryRun = Annotated[
    bool, Field(description="Only simulate the job. A dry run's plan can't be used for a real job")
]


@with_config(ConfigDict(extra="forbid"))
class StepResult(TypedDict):
    """Either the outputs that the step's outputs_schema describes, or an error."""

    outputs: NotRequired[Dict[str, JsonValue]]
    error: NotRequired[str]
    modified: NotRequired[
        Annotated[bool, Field(description="Whether a failed step changed anything")]
    ]


StepResults = Annotated[
    Optional[Dict[Annotated[str, Field(pattern="^[a-z0-9]+$")], StepResult]],
    Field(
        description="The results of pending steps, both yours and the user's, by step_id."
        ' For example: {"2vkcuctb": {"outputs": {"name": "value"}}}'
    ),
]


class Ensemble(TypedDict):
    path: str
    name: str
    environment: str
    default: bool


class Instance(TypedDict):
    key: str
    name: str
    type: str
    status: str
    target: NotRequired[Optional[str]]


class EnsembleStatus(TypedDict):
    ensemble: str
    status: str
    instances: List[Instance]


class _StatusNode(Instance):
    """An instance as ``unfurl status --output json`` prints it."""

    computed: bool
    virtual: bool
    children: NotRequired[List["_StatusNode"]]


class Job(TypedDict):
    job: str
    phase: str
    workflow: str
    dryrun: bool
    started: str
    ended: NotRequired[str]
    exit_code: NotRequired[int]
    log: str


class JobTask(TypedDict):
    task_id: NotRequired[str]
    instance: NotRequired[Optional[str]]
    operation: NotRequired[Optional[str]]
    status: NotRequired[Optional[str]]
    step_id: NotRequired[str]


class _Step(TypedDict):
    """A step as ``unfurl steps --output json`` prints it."""

    step_id: str
    kind: NotRequired[str]
    target: str
    interface: str
    operation: str
    workflow: NotRequired[Optional[str]]
    instructions: NotRequired[str]
    outputs_schema: NotRequired[Optional[Dict[str, JsonValue]]]


class PendingStep(_Step):
    carried_out_by: Literal["you", "the user"]


class _JobTasks(Job):
    running: List[JobTask]
    interrupted: List[JobTask]
    waiting: List[JobTask]
    finished: List[JobTask]


class _Summary(TypedDict):
    """``not_deleted`` names instances that a teardown left because templates are missing.
    ``kept`` has the other instances it kept, and why."""

    not_deleted: NotRequired[List[str]]
    kept: NotRequired[Dict[str, str]]


class _FoundJob(_JobTasks):
    """A job as ``unfurl job status --output json`` prints it."""

    summary: NotRequired[_Summary]
    pending_steps: List[_Step]


class JobStatus(_JobTasks):
    summary: NotRequired[_Summary]
    pending_steps: List[PendingStep]


class PlannedStep(TypedDict):
    step_id: str
    kind: NotRequired[str]


class PlannedTask(TypedDict):
    instance: str
    operation: NotRequired[Optional[str]]
    reason: NotRequired[Optional[str]]
    task_id: NotRequired[str]
    changed_keys: NotRequired[List[str]]
    not_compared: NotRequired[List[str]]
    may_run: NotRequired[bool]
    skipped: NotRequired[str]
    errors: NotRequired[List[str]]
    render_failed: NotRequired[bool]
    pending_step: NotRequired[PlannedStep]
    result_reported: NotRequired[bool]
    set_state: NotRequired[Optional[str]]
    job_request: NotRequired[str]


class Plan(TypedDict):
    ensemble: str
    will_run: List[str]
    not_deleted: NotRequired[List[str]]
    kept: NotRequired[Dict[str, str]]
    tasks: List[PlannedTask]
    digest: Optional[str]
    log: NotRequired[str]
    approve_command: NotRequired[str]
    why_terminal: NotRequired[str]
    latest_job: NotRequired[Optional[str]]


class _PlannedEvent(TypedDict):
    """The "planned" event in a job's events file."""

    plan: List[Dict[str, JsonValue]]
    plan_digest: str
    not_deleted: NotRequired[List[str]]
    kept: NotRequired[Dict[str, str]]


class StartedJob(TypedDict):
    job: str
    workflow: str
    dryrun: bool
    log: str


class CloudMapRecords(TypedDict):
    records: Dict[str, Dict[str, JsonValue]]
    more: bool


_STATUS = TypeAdapter(_StatusNode)
_JOBS = TypeAdapter(List[Job])
_JOB = TypeAdapter(_FoundJob)
_STEPS = TypeAdapter(List[_Step])
_CLOUDMAP = TypeAdapter(Dict[str, JsonValue])
_PLANNED = TypeAdapter(_PlannedEvent)
_TASK = TypeAdapter(PlannedTask)
_STARTED = TypeAdapter(StartedJob)

_ERROR = re.compile(r"^(?:Exiting with error: |Error: | *ERROR +UNFURL\S* )", re.M)
_LOG = re.compile(r"^Done, full log written to (.+)$", re.M)
_AFTER_ERROR = re.compile(
    r"^(?: *[A-Z]+ +UNFURL|Done, full log written to |Events written to )", re.M
)


def _redact(message: str) -> str:
    message = SensitiveFilter.sanitize_str(message)
    return re.sub(r"://[^/\s@]+@", "://XXXXX@", message)


def _log_path(done: "subprocess.CompletedProcess[str]") -> str:
    """Where an unfurl command says it wrote its log, if it does."""
    found = _LOG.findall(click.unstyle(f"{done.stderr}\n{done.stdout}"))
    return found[-1] if found else ""


def _command_error(done: "subprocess.CompletedProcess[str]") -> ToolError:
    return ToolError(_error_message(done.stderr, done.returncode, _log_path(done)))


def _error_message(stderr: str, code: int, log: str = "") -> str:
    """The last error that an unfurl command printed or logged, or where to find it if it could hold
    sensitive values."""
    stderr = click.unstyle(stderr)
    errors = list(_ERROR.finditer(stderr))
    if not errors:
        return f"unfurl exited with {code}"
    message = _AFTER_ERROR.split(stderr[errors[-1].end() :])[0].strip()
    if SHOWN_ERRORS.match(message):
        return _redact(message)
    where = f"in {log}" if log else "by running unfurl in a terminal"
    return (
        f"unfurl exited with {code}. Its error isn't shown here because it can hold sensitive"
        f" values: the user can read it {where}"
    )


def _planned_tasks(items: Sequence[JsonValue], instance: JsonValue = "") -> Iterator[PlannedTask]:
    """The tasks in a plan, which nests them by instance and workflow."""
    for item in items:
        if not isinstance(item, dict):
            continue
        children = item.get("plan", item.get("sequence"))
        if isinstance(children, list):
            yield from _planned_tasks(children, item.get("instance", instance))
        else:
            found = {"instance": instance, **item}
            if "errors" in found:  # their messages can hold sensitive values
                found["errors"] = item.get("error_types", [])
            yield _TASK.validate_python(found)


def _pending_step(listed: _Step) -> PendingStep:
    manual = listed.get("kind") == "manual"
    return {**listed, "carried_out_by": "the user" if manual else "you"}


def _concrete_instances(node: _StatusNode) -> Iterator[Instance]:
    for child in node.get("children", []):
        if not child["computed"] and not child["virtual"]:
            instance: Instance = {
                "key": child["key"],
                "name": child["name"],
                "type": child["type"],
                "status": child["status"],
            }
            if child.get("target"):
                instance["target"] = child["target"]
            yield instance
        yield from _concrete_instances(child)


def _approve_command(file: str) -> str:
    return f"unfurl job approve {shlex.quote(file)}"


def _reviewed_digest(will_run: List[str], step_results: Optional[Dict[str, StepResult]]) -> str:
    """Identify what the user reviews besides the plan's own digest."""
    reviewed = json.dumps([will_run, step_results or {}], sort_keys=True)
    return hashlib.sha256(reviewed.encode()).hexdigest()[:16]


class ProjectCommands:
    """Runs unfurl commands on the ensembles in one project."""

    def __init__(self, project_path: str) -> None:
        self._lock = threading.Lock()  # the tools run in threads
        self.root = os.path.abspath(project_path)
        self.root = self._load_project().projectRoot

    def _load_project(self) -> Project:
        project = LocalEnv(
            self.root,
            readonly=True,
            can_be_empty=True,
            overrides={"skip_default_ensemble": True},
        ).project
        if not project:
            raise UnfurlError(
                f"Can't find an Unfurl project in {self.root}: name one with --project"
            )
        return project

    def ensembles(self) -> Dict[str, Ensemble]:
        """The project's own ensembles by file, as its configuration is now."""
        with self._lock:
            project = self._load_project()
        entries = [e for e in project.localConfig.ensembles if e.get("file") and "project" not in e]
        # the ensemble a command uses when it's given the project's directory
        default = {"file": DefaultNames.Ensemble}
        if not os.path.isfile(os.path.join(project.projectRoot, DefaultNames.Ensemble)):
            default = project.localConfig.get_default_manifest_tpl() or {
                "file": project.search_for_default_manifest() or ""
            }
        if default.get("file") and "project" not in default:
            entries.append(default)
        root = os.path.realpath(project.projectRoot)
        found: Dict[str, Ensemble] = {}
        for entry in entries:
            file = os.path.realpath(os.path.join(root, entry["file"]))
            if not file.startswith(os.path.join(root, "")) or not os.path.isfile(file):
                continue
            path = os.path.relpath(file, root)
            if os.path.basename(path) == DefaultNames.Ensemble:
                path = os.path.dirname(path) or "."
            ensemble = found.setdefault(
                file,
                {
                    "path": path,
                    "name": entry.get("alias") or path,
                    "environment": entry.get("environment") or "defaults",
                    "default": False,
                },
            )
            if entry is default:
                ensemble["default"] = True
        return found

    def find_ensemble(self, name: str) -> Tuple[str, Ensemble]:
        """The file of the project's ensemble with this path or name, or of its default one."""
        ensembles = self.ensembles()
        if name:
            found = [item for item in ensembles.items() if item[1]["path"] == name] or [
                item for item in ensembles.items() if item[1]["name"] == name
            ]
        else:
            found = [item for item in ensembles.items() if item[1]["default"]]
        if len(found) != 1:
            paths = ", ".join(e["path"] for e in ensembles.values()) or "none"
            problem = f'"{name}" isn\'t the name of one' if name else "Say which"
            raise ToolError(f"{problem} ensemble in this project. Its ensembles: {paths}")
        return found[0]

    def run(self, *args: str, timeout: int = COMMAND_TIMEOUT) -> "subprocess.CompletedProcess[str]":
        """Run an unfurl command."""
        try:
            return subprocess.run(
                # -P: don't import modules from the project's directory
                [sys.executable, "-P", "-m", "unfurl", *args],
                cwd=self.root,
                stdin=subprocess.DEVNULL,  # the server's holds the client's messages
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise ToolError(f"unfurl took longer than {timeout} seconds") from None

    def read(self, output: "TypeAdapter[T]", *args: str) -> T:
        """Run an unfurl command and return its JSON output."""
        done = self.run(*args)
        if done.returncode:
            raise _command_error(done)
        return output.validate_json(done.stdout)

    def plan(
        self,
        file: str,
        workflow: str,
        instances: Optional[List[str]],
        dryrun: bool,
        step_results: Optional[Dict[str, StepResult]],
    ) -> Plan:
        """Plan a job. There's no digest if it can't run.

        If the user approves jobs in a terminal, save it for ``unfurl job approve``."""
        remove_request(file)
        approval = self.job_approval(file)
        with tempfile.TemporaryDirectory() as folder:
            events = os.path.join(folder, "events.jsonl")
            done = self.run(
                "--prompt-executor=caller",
                "plan",
                f"--workflow={'undeploy' if workflow == 'teardown' else workflow}",
                "--jobexitcode=abort",
                f"--events={events}",
                *job_options(folder, instances, dryrun, step_results),
                file,
                timeout=PLAN_TIMEOUT,
            )
            lines: List[str] = []
            if os.path.exists(events):
                with open(events, encoding="utf-8") as f:
                    lines = [line for line in f if json.loads(line)["event"] == "planned"]
        if not lines:
            raise _command_error(done)
        planned = _PLANNED.validate_json(lines[-1])
        tasks = list(_planned_tasks(planned["plan"]))
        will_run = will_run_summary(planned["plan"])
        reviewed = _reviewed_digest(will_run, step_results)
        not_deleted = planned.get("not_deleted")
        found: Plan = {
            "ensemble": self.ensembles()[file]["path"],
            "will_run": will_run,
            "tasks": tasks,
            "digest": None if done.returncode else f"{planned['plan_digest']}-{reviewed}",
        }
        if not_deleted:
            found["not_deleted"] = not_deleted
        if kept := planned.get("kept"):
            found["kept"] = kept
        log = _log_path(done)
        if log and any("errors" in task for task in tasks):
            found["log"] = log
        if approval.where == "terminal" and not done.returncode:
            save_request(
                file,
                {
                    "planned": utc_now(),
                    "workflow": workflow,
                    "instances": instances or [],
                    "dryrun": dryrun,
                    "step_results": step_results or {},
                    "digest": planned["plan_digest"],
                    "tasks": planned_tasks(planned["plan"]),
                },
            )
            runs = find_runs(file)
            found["approve_command"] = _approve_command(file)
            if approval.why:
                found["why_terminal"] = approval.why
            found["latest_job"] = runs[0].id if runs else None
        return found

    def job_approval(self, file: str) -> JobApproval:
        """Where the user approves the ensemble's jobs, as its settings are now."""
        try:
            with self._lock:
                return approve_jobs_setting(LocalEnv(file, readonly=True))
        except UnfurlError:
            # the error can quote a setting's value
            raise ToolError(
                "The ai settings of this ensemble's environment can't be read or are invalid, so no"
                f" job can run. The user can see why with: unfurl ai providers --ensemble {shlex.quote(file)}"
            ) from None

    def start_job(
        self,
        file: str,
        workflow: str,
        digest: str,
        will_run: List[str],
        instances: Optional[List[str]],
        dryrun: bool,
        step_results: Optional[Dict[str, StepResult]],
    ) -> StartedJob:
        """Start a job in the background if its own plan has this digest and will_run."""
        approval = self.job_approval(file)
        if approval.where == "terminal":
            raise ToolError(
                "No job started: the user approves this ensemble's jobs in a terminal. After you"
                f" call plan, ask them to run this command there: {_approve_command(file)}"
                + (f"\n{approval.why}" if approval.why else "")
            )
        plan_digest, _, reviewed = digest.partition("-")
        if reviewed != _reviewed_digest(will_run, step_results):
            raise ToolError(
                "will_run or step_results aren't the ones in the plan with this digest."
                " Pass the same step_results as to plan, and the will_run it returned."
            )
        with tempfile.TemporaryDirectory() as folder:
            done = self.run(
                "--prompt-executor=caller",
                workflow,
                "--detach",
                *([] if workflow == "check" else ["--approve"]),  # check never asks
                "--output=json",
                "--jobexitcode=error",
                f"--expect-plan={plan_digest}",
                # the digest isn't a secret: a chat can make one up that matches another will_run
                f"--expect-tasks={json.dumps(will_run)}",
                *job_options(folder, instances, dryrun, step_results),
                file,
                timeout=PLAN_TIMEOUT,
            )
        if done.returncode:
            raise _command_error(done)
        if "run_file" not in json.loads(done.stdout):
            raise ToolError("The plan has nothing to do, so no job started")
        return _STARTED.validate_json(done.stdout)

    def wait_for_short_job(self, file: str, job_id: str, seconds: float) -> JobStatus:
        """Wait up to this many seconds for a job that just started, then show how it's going."""
        try:
            return self.job("wait", file, job_id, f"--timeout={max(seconds, 0):.1f}")
        except ToolError as err:
            raise ToolError(f"Job {job_id} started. Follow it with wait_job: {err}") from None

    def job(
        self, command: Literal["status", "wait"], file: str, job_id: str, *args: str
    ) -> JobStatus:
        """Show a job, whatever its exit code is."""
        job_args = ["--", job_id] if job_id else []
        done = self.run("job", command, "--output=json", f"--ensemble={file}", *args, *job_args)
        if not done.stdout.strip():
            raise _command_error(done)
        found = _JOB.validate_json(done.stdout)
        if not found.get("summary"):
            found.pop("summary", None)
        steps = [_pending_step(step) for step in found["pending_steps"]]
        return {**found, "pending_steps": steps}

    def cancel_job(self, file: str, job_id: str, now: bool) -> str:
        """Ask a job to stop, and return what the command said."""
        args = ["--now"] if now else []
        done = self.run("job", "cancel", f"--ensemble={file}", *args, "--", job_id)
        if done.returncode:
            raise _command_error(done)
        return done.stdout.strip()


def _add_job_tools(server: MCPServer, commands: ProjectCommands) -> None:
    """Add the tools that plan, run and cancel jobs."""

    @server.tool(
        # planning renders files and can install tools
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        )
    )
    def plan(
        workflow: Workflow,
        ensemble: EnsembleName = "",
        instances: Instances = None,
        dryrun: DryRun = False,
        step_results: StepResults = None,
    ) -> Plan:
        """Show what a job would do, without running it.

        The user can't see this result, so tell them what ensemble and will_run say. run_job needs
        ensemble, will_run and digest, which identifies the plan. If there are no tasks, or all of them are skipped,
        there's nothing to run. If digest is null, the job can't run. A
        task's errors has only their types: the user can read the messages in the file that log
        names. If there is a digest, a task with errors may not run, but the others do. Tell the user about
        not_deleted: instances that a teardown leaves because templates are missing, and about
        kept: the other instances it leaves running, and why.

        If there is an approve_command, as there is by default, don't call run_job: show the user
        that command, ask them to run it in a terminal, and to tell you when it's done. Then call
        job_status. If its job is still latest_job, the ensemble's last job before this plan, no
        new job ran. If there is a why_terminal, tell the user: it says why a setting that asks for
        approval in the chat doesn't apply."""
        file, _ = commands.find_ensemble(ensemble)
        return commands.plan(file, workflow, instances, dryrun, step_results)

    @server.tool(
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        )
    )
    def run_job(
        workflow: Workflow,
        digest: Annotated[
            str,
            Field(pattern="^[0-9a-f]{16}-[0-9a-f]{16}$", description="The plan's digest"),
        ],
        will_run: Annotated[
            List[str],
            Field(description="The plan's will_run, unchanged, for the user to approve"),
        ],
        ensemble: Annotated[
            str, Field(min_length=1, description="The plan's ensemble, for the user to approve")
        ],
        instances: Instances = None,
        dryrun: DryRun = False,
        step_results: StepResults = None,
    ) -> JobStatus:
        """Run a plan that the user approved in the chat. This changes or destroys real resources.

        It refuses a plan that has an approve_command: the user runs that command instead. That's
        the default, unless the user sets approve_jobs to chat.

        Call plan first, show the user what will run and any step results you will report, and
        wait for their yes in the chat: your client may not ask them. Every plan needs its own
        approval, also one that continues a job that handed out steps.

        Users: don't choose "always allow" for this tool, and turn off any mode that runs tools
        without asking, such as auto mode. Unfurl can't tell whether you approved a plan in the
        chat. To approve jobs in a terminal, remove approve_jobs from your settings.

        Pass the same arguments as to plan. If they're different, or the plan has changed since,
        nothing runs. The job runs in the background. The result is the same as wait_job's: while
        the phase is running, call wait_job. If this call fails without saying why, look for the
        job with list_jobs before you try again."""
        file, _ = commands.find_ensemble(ensemble)
        begun = time.monotonic()
        started = commands.start_job(
            file, workflow, digest, will_run, instances, dryrun, step_results
        )
        left = MAX_WAIT - (time.monotonic() - begun)
        return commands.wait_for_short_job(file, started["job"], min(SHORT_JOB, left))

    @server.tool(
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=True,
            open_world_hint=True,
        )
    )
    def cancel_job(
        job_id: str,
        ensemble: EnsembleName = "",
        now: Annotated[
            bool,
            Field(description="Interrupt the current task, which can leave its change half done"),
        ] = False,
    ) -> str:
        """Ask a job to stop after its current task. Another job can do the rest later.

        This returns at once: wait_job waits until the job has stopped."""
        file, _ = commands.find_ensemble(ensemble)
        return commands.cancel_job(file, job_id, now)


class _StrictServer(MCPServer):
    """A server whose tools refuse arguments they don't have, such as a misspelled dryrun."""

    async def list_tools(self) -> List[Tool]:
        tools = await super().list_tools()
        for tool in tools:
            tool.input_schema = {**tool.input_schema, "additionalProperties": False}
        return tools

    async def call_tool(
        self, name: str, arguments: Dict[str, JsonValue], context: Optional[Context] = None
    ) -> Union[CallToolResult, InputRequiredResult]:
        for tool in await self.list_tools():
            unknown = sorted(set(arguments) - set(tool.input_schema.get("properties", {})))
            if tool.name == name and unknown:
                raise ToolError(f"{name} has no argument named {', '.join(unknown)}")
        return await super().call_tool(name, arguments, context)


def create_server(project_path: str, read_only: bool = False) -> MCPServer:
    """An MCP server for the project at ``project_path``.

    ``read_only`` leaves out the tools that plan, run and cancel jobs."""
    commands = ProjectCommands(project_path)
    instructions = INSTRUCTIONS if read_only else INSTRUCTIONS + JOB_INSTRUCTIONS
    server = _StrictServer("unfurl", instructions=instructions, version=__version__())
    if not read_only:
        _add_job_tools(server, commands)
    local = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    @server.tool(annotations=local)
    def list_ensembles() -> List[Ensemble]:
        """List the project's ensembles."""
        return list(commands.ensembles().values())

    @server.tool(annotations=local)
    def ensemble_status(ensemble: EnsembleName = "") -> EnsembleStatus:
        """Show the recorded status of an ensemble and each of its instances.

        It doesn't look at live resources: if the user asks whether something is really there,
        plan the check workflow."""
        file, found = commands.find_ensemble(ensemble)
        root = commands.read(_STATUS, "status", "--output=json", file)
        return {
            "ensemble": found["path"],
            "status": root["status"],
            "instances": list(_concrete_instances(root)),
        }

    @server.tool(annotations=local)
    def pending_steps(ensemble: EnsembleName = "") -> List[PendingStep]:
        """List the steps an ensemble's jobs handed out that still need a result.

        carried_out_by says who does the step. If it's you, don't ask the user for its result. Don't do the user's steps: show them the
        instructions and ask for the outputs that outputs_schema describes."""
        file, _ = commands.find_ensemble(ensemble)
        return [_pending_step(s) for s in commands.read(_STEPS, "steps", "--output=json", file)]

    @server.tool(annotations=local)
    def list_jobs(
        ensemble: EnsembleName = "",
        limit: Annotated[int, Field(ge=1, le=100)] = 10,
    ) -> List[Job]:
        """List an ensemble's running and past jobs, newest first."""
        file, _ = commands.find_ensemble(ensemble)
        return commands.read(_JOBS, "job", "list", "--output=json", f"--limit={limit}", file)

    @server.tool(annotations=local)
    def job_status(
        job_id: JobId = "",
        ensemble: EnsembleName = "",
    ) -> JobStatus:
        """Show how a job is going: its phase, its tasks, and the steps it handed out.

        The phase is running, waiting_for_caller (it ended with tasks that wait for a result
        or are paused), completed, failed, cancelled, interrupted or unknown (it ran on
        another machine). log is a file on the user's computer. If the job lists pending_steps,
        do the ones carried_out_by you: don't ask the user for their results."""
        file, _ = commands.find_ensemble(ensemble)
        return commands.job("status", file, job_id)

    @server.tool(annotations=local)
    def wait_job(
        job_id: JobId = "",
        ensemble: EnsembleName = "",
        seconds: Annotated[int, Field(ge=0, le=MAX_WAIT)] = 30,
    ) -> JobStatus:
        """Wait until a job ends, or for this many seconds, then show how it's going.

        Call it again while the phase is running. The result is the same as job_status's. If it
        lists pending_steps, don't ask the user for the results of the ones carried_out_by you."""
        file, _ = commands.find_ensemble(ensemble)
        return commands.job("wait", file, job_id, f"--timeout={seconds}")

    @server.tool(
        # a search can clone the cloud map
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        )
    )
    def search_cloudmap(
        text: Annotated[
            str, Field(description="Text in a record's key or values, at least 3 letters or digits")
        ] = "",
        kind: Annotated[
            Literal[
                "", "repositories", "artifacts", "components", "services", "instantiations", "types"
            ],
            Field(description="Only records in this section"),
        ] = "",
        type: Annotated[
            str, Field(description="Only records of this TOSCA type or one that extends it")
        ] = "",
        filters: Annotated[
            Optional[List[str]],
            Field(
                description="Only records that match all of these. PATH is a JSON Pointer:"
                " PATH=VALUE, PATH!=VALUE, PATH^=PREFIX, PATH<:TYPE (is TYPE or a subtype),"
                " PATH (exists), !EXPR"
            ),
        ] = None,
        key: Annotated[str, Field(description="Only the records at this key")] = "",
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
    ) -> CloudMapRecords:
        """Search the project's cloud map, or the public one if it doesn't configure one.
        The first search can clone it into the project.

        It records repositories, artifacts, components, services, instantiations and types.
        more is true if other records match too."""
        args = [
            f"--{name}={value}"
            for name, value in (("text", text), ("kind", kind), ("type", type), ("key", key))
            if value
        ]
        args += [f"--filter={expr}" for expr in filters or []]
        found = commands.read(
            _CLOUDMAP,
            "cloudmap",
            "search",
            f"--project={commands.root}",
            "--output=json",
            f"--limit={limit + 1}",
            *args,
        )
        sections = {name: section for name, section in found.items() if isinstance(section, dict)}
        records: Dict[str, Dict[str, JsonValue]] = {}
        count = 0
        for name, section in sections.items():
            for record_key, record in section.items():
                count += 1
                if count <= limit:
                    records.setdefault(name, {})[record_key] = record
        return {"records": records, "more": count > limit}

    return server
