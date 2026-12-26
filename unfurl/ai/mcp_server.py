# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""The tools ``unfurl ai mcp`` gives a chat client, which work on the ensembles in one project.

It keeps no state: the tools run ``unfurl`` commands. Importing it needs the ``mcp`` package."""

import os
import re
import subprocess
import sys
import threading
from typing import Annotated, Dict, Iterator, List, Literal, Optional, Tuple, TypeVar

import click
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field, JsonValue, TypeAdapter
from typing_extensions import NotRequired, TypedDict

from .. import DefaultNames, __version__
from ..localenv import LocalEnv, Project
from ..logs import SensitiveFilter
from ..util import UnfurlError

T = TypeVar("T")

COMMAND_TIMEOUT = 120  # seconds

INSTRUCTIONS = """Unfurl deploys services that TOSCA blueprints describe. An ensemble is one deployment of a blueprint, with its recorded state. A job is one run of a workflow, such as deploy, on an ensemble.

These tools read what Unfurl recorded; they don't check live resources. A job in the phase waiting_for_caller handed out steps: pending_steps shows what each one needs and whether you or the user carries it out."""

EnsembleName = Annotated[
    str,
    Field(description="A name or path from list_ensembles (default: the project's default)"),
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


class _FoundJob(_JobTasks):
    """A job as ``unfurl job status --output json`` prints it."""

    pending_steps: List[_Step]


class JobStatus(_JobTasks):
    pending_steps: List[PendingStep]


class CloudMapRecords(TypedDict):
    records: Dict[str, Dict[str, JsonValue]]
    more: bool


_STATUS = TypeAdapter(_StatusNode)
_JOBS = TypeAdapter(List[Job])
_JOB = TypeAdapter(_FoundJob)
_STEPS = TypeAdapter(List[_Step])
_CLOUDMAP = TypeAdapter(Dict[str, JsonValue])


def _error_message(stderr: str, code: int) -> str:
    """The error that ended an unfurl command, without secrets."""
    errors = re.split(r"^(?:Exiting with error|Error): ", click.unstyle(stderr), flags=re.M)
    if len(errors) == 1:
        return f"unfurl exited with {code}"
    message = SensitiveFilter.sanitize_str(errors[-1].strip())
    return re.sub(r"://[^/\s@]+@", "://XXXXX@", message)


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

    def read(self, output: "TypeAdapter[T]", *args: str) -> T:
        """Run an unfurl command and return its JSON output."""
        try:
            done = subprocess.run(
                # -P: don't import modules from the project's directory
                [sys.executable, "-P", "-m", "unfurl", *args],
                cwd=self.root,
                stdin=subprocess.DEVNULL,  # the server's holds the client's messages
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf-8",
                errors="replace",
                timeout=COMMAND_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            raise ToolError(f"unfurl took longer than {COMMAND_TIMEOUT} seconds") from None
        if done.returncode:
            raise ToolError(_error_message(done.stderr, done.returncode))
        return output.validate_json(done.stdout)


def create_server(project_path: str) -> MCPServer:
    """An MCP server for the project at ``project_path``."""
    commands = ProjectCommands(project_path)
    server = MCPServer("unfurl", instructions=INSTRUCTIONS, version=__version__())
    local = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    @server.tool(annotations=local)
    def list_ensembles() -> List[Ensemble]:
        """List the project's ensembles."""
        return list(commands.ensembles().values())

    @server.tool(annotations=local)
    def ensemble_status(ensemble: EnsembleName = "") -> EnsembleStatus:
        """Show the recorded status of an ensemble and each of its instances."""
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

        carried_out_by says who does the step. Don't do the user's steps: show them the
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
        job_id: Annotated[str, Field(description="Default: the ensemble's latest job")] = "",
        ensemble: EnsembleName = "",
    ) -> JobStatus:
        """Show how a job is going: its phase, its tasks, and the steps it handed out.

        The phase is running, waiting_for_caller (it ended with tasks that wait for a result
        or are paused), completed, failed, cancelled, interrupted or unknown (it ran on
        another machine). log is a file on the user's computer."""
        file, _ = commands.find_ensemble(ensemble)
        args = ["--", job_id] if job_id else []
        found = commands.read(_JOB, "job", "status", "--output=json", f"--ensemble={file}", *args)
        steps = [_pending_step(step) for step in found["pending_steps"]]
        return {**found, "pending_steps": steps}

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
