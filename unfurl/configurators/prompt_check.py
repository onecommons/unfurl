# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""Check which AI providers a project's prompts can use, and send one a test prompt.

Both run prompt operations on an ensemble that exists only in memory, with the
project's environment, so selection, settings, the access cap and keys are what a
job in that project gets.
"""

import json
import logging
import os
import tempfile
import time
from contextlib import contextmanager
from typing import Dict, Iterator, List, Literal, Optional, Sequence, Tuple, Union

from typing_extensions import TypedDict

from ..job import ConfigTask, JobOptions, Runner, create_job, read_ai_settings
from ..localenv import LocalEnv
from ..planrequests import PlanRequest, TaskRequest, TaskRequestGroup
from ..yamlmanifest import YamlManifest
from .prompt import api_settings
from .prompt_providers import (
    DEFAULT_API_PROVIDERS,
    PROVIDERS,
    AiSettings,
    api_status,
    check_executor,
    choose_executor,
    is_api_provider,
    JsonValue,
    packages_for,
    program_path,
)
from .templates.prompt import command_words

ProviderKind = Literal["agent CLI", "API"]


class ProviderRow(TypedDict):
    name: str
    kind: ProviderKind
    available: bool
    reason: Optional[str]
    "Why it can't run, or None if it can."
    program: Optional[str]
    "An agent CLI's program, where the task's PATH finds it."
    model: Optional[str]
    key_variable: Optional[str]
    key_set: Optional[bool]
    pip_command: Optional[str]


class ProvidersReport(TypedDict):
    environment: Optional[str]
    executor: Union[str, List[str]]
    executor_source: str
    max_access: Optional[str]
    max_access_source: Optional[str]
    selected: Optional[str]
    "The provider a prompt that names none runs with, or None."
    selected_reason: Optional[str]
    "Why there is none, if there isn't."
    providers: List[ProviderRow]


class TestReport(TypedDict):
    provider: Optional[str]
    model: Optional[str]
    seconds: float
    ok: bool
    outputs: Optional[Dict[str, JsonValue]]
    error: Optional[str]


TEST_PROMPT = "This is a test of your connection. Set ready to true."
_SELECTED = "selected"


class CallerModeError(ValueError):
    """Raised when there is no provider to test because prompts are handed out as steps."""


def _node(name: str, provider: Optional[str], prompt: str, outputs: Dict[str, str]) -> str:
    lines = [
        f"        {name}:",
        "          type: tosca.nodes.Root",
        "          interfaces:",
        "            Standard:",
        "              operations:",
        "                configure:",
        "                  implementation:",
        "                    primary:",
        "                      type: unfurl.artifacts.PromptArtifact",
        "                      file: prompt",
        "                      properties:",
        f"                        provider: {json.dumps(provider)}",
        f"                        prompt: {json.dumps(prompt)}",
        # keep a command's output off stdout, where the command's own output goes
        "                  inputs:",
        "                    echo: false",
    ]
    if outputs:
        lines.append("                  outputs:")
        lines += [
            f"                    {output}: {{type: {kind}}}"
            for output, kind in outputs.items()
        ]
    return "\n".join(lines)


def _manifest(local_env: LocalEnv, nodes: List[str], directory: str) -> YamlManifest:
    """An ensemble in ``directory`` with ``nodes``, in the project's environment; it's never saved."""
    doc = "\n".join(
        [
            "apiVersion: unfurl/v1.0.0",
            "kind: Ensemble",
            "spec:",
            "  service_template:",
            "    imports:",
            "      - repository: unfurl",
            "        file: configurators/templates/prompt.py",
            "    topology_template:",
            "      node_templates:",
            *nodes,
        ]
    )
    return YamlManifest(
        doc, path=os.path.join(directory, "ensemble.yaml"), localEnv=local_env
    )


def _task_requests(
    requests: Sequence[PlanRequest],
) -> Iterator[TaskRequest]:
    for request in requests:
        if isinstance(request, TaskRequestGroup):
            yield from _task_requests(request.children)
        elif isinstance(request, TaskRequest):
            yield request


def _job_options(executor: Optional[str], **options: Union[bool, int]) -> JobOptions:
    if executor:
        return JobOptions(skip_save=True, prompt_executor=executor, **options)
    return JobOptions(skip_save=True, **options)


def _reason(err: Exception) -> str:
    """The reason in a task's error, without the evaluation's prefix."""
    message = str(err)
    for prefix in ("error evaluating computed: ",):
        if message.startswith(prefix):
            message = message[len(prefix) :]
    found = "none of these AI providers were found: "
    if message.startswith(found):
        # one provider: its own reason says it best
        name, sep, rest = message[len(found) :].partition("; ")
        if sep and " " not in name:
            return rest
    return message


def _model(task: ConfigTask, name: str) -> Optional[str]:
    if not is_api_provider(name):
        return None
    try:
        return api_settings(task, name)[0].get("model")
    except ValueError:
        return None


def _provider_row(task: ConfigTask, name: str, settings: AiSettings) -> ProviderRow:
    api = is_api_provider(name)
    row = ProviderRow(
        name=name,
        kind="API" if api else "agent CLI",
        available=False,
        reason=None,
        program=None,
        model=None,
        key_variable=None,
        key_set=None,
        pip_command=None,
    )
    environ = task.environ
    if api:
        operator = settings.get("api_providers", {}).get(name)
        try:
            status = api_status(name, packages_for(name, None, operator), environ)
        except ValueError as err:
            row["reason"] = str(err)
            return row
        row["key_variable"] = status["key_variable"]
        row["key_set"] = status["key_set"] if status["key_variable"] else None
        row["pip_command"] = status["pip_command"]
    try:
        task.inputs["selected_provider"]
        if not api:
            words = command_words(task.inputs.get_copy("command"))
            row["program"] = program_path(words, environ.get("PATH"))
    except Exception as err:
        row["reason"] = _reason(err)
        return row
    row["available"] = True
    row["model"] = _model(task, name)
    return row


@contextmanager
def _quiet_tasks() -> Iterator[None]:
    """Hide the warnings tasks log while they're only evaluated, not run."""
    logger = logging.getLogger("unfurl.task")
    level = logger.level
    logger.setLevel(logging.ERROR)
    try:
        yield
    finally:
        logger.setLevel(level)


def provider_names(settings: AiSettings) -> List[str]:
    """The built-in providers, then the ones the settings name."""
    names = list(PROVIDERS) + list(DEFAULT_API_PROVIDERS)
    executor = settings.get("executor")
    for name in (
        list(settings.get("cli_providers", {}))
        + list(settings.get("api_providers", {}))
        + (executor if isinstance(executor, list) else [])
    ):
        if name not in names:
            names.append(name)
    return names


def providers_report(local_env: LocalEnv, user_executor: Optional[str]) -> ProvidersReport:
    """Each provider a prompt in this project can use, whether it's available, and why."""
    with tempfile.TemporaryDirectory(prefix="unfurl-ai-") as directory:
        # the settings come from the project, so read them before choosing the nodes
        probe = _manifest(local_env, [], directory)
        settings = read_ai_settings(probe)
        names = provider_names(settings)
        nodes = [
            _node(f"p{index}", name, TEST_PROMPT, {}) for index, name in enumerate(names)
        ]
        nodes.append(_node(_SELECTED, None, TEST_PROMPT, {}))
        manifest = _manifest(local_env, nodes, directory)
        job = create_job(manifest, _job_options(user_executor, startTime=1, dryrun=True))
        executor, executor_source = choose_executor(user_executor, settings)
        report = ProvidersReport(
            environment=local_env.manifest_environment_name,
            executor=executor,
            executor_source=executor_source,
            max_access=job.prompt_max_access,
            max_access_source=job.prompt_cap_source if job.prompt_max_access else None,
            selected=None,
            selected_reason=None,
            providers=[],
        )
        rows: Dict[str, ProviderRow] = {}
        with _quiet_tasks():
            for request in _task_requests(job.create_plan()):
                task = job.create_task(request.configSpec, request.target)
                node = request.target.name
                if node != _SELECTED:
                    name = names[int(node[1:])]
                    rows[name] = _provider_row(task, name, settings)
                elif job.prompt_executor_setting.caller:
                    report["selected_reason"] = "prompts are handed out as steps (caller mode)"
                else:
                    try:
                        report["selected"] = task.inputs["selected_provider"]
                    except Exception as err:
                        report["selected_reason"] = _reason(err)
        report["providers"] = [rows[name] for name in names if name in rows]
        return report


def _test_executor(
    local_env: LocalEnv, provider: Optional[str], user_executor: Optional[str]
) -> Tuple[Optional[str], AiSettings]:
    with tempfile.TemporaryDirectory(prefix="unfurl-ai-") as directory:
        settings = read_ai_settings(_manifest(local_env, [], directory))
    if provider:
        known = list(PROVIDERS) + [
            name
            for name, cli in settings.get("cli_providers", {}).items()
            if "command" in cli and name not in PROVIDERS
        ]
        check_executor(provider, known)
        return provider, settings
    executor, _ = choose_executor(user_executor, settings)
    if executor == "caller":
        raise CallerModeError(
            "prompts run in caller mode here, so there's no provider to test: name one, like unfurl ai test claude"
        )
    return user_executor, settings


def run_test(
    local_env: LocalEnv, provider: Optional[str], user_executor: Optional[str]
) -> TestReport:
    """Send a small prompt the way a job would, through ``provider`` or the one a prompt would use."""
    executor, settings = _test_executor(local_env, provider, user_executor)
    with tempfile.TemporaryDirectory(prefix="unfurl-ai-") as directory:
        manifest = _manifest(
            local_env, [_node("check", None, TEST_PROMPT, {"ready": "boolean"})], directory
        )
        start = time.monotonic()
        runner = Runner(manifest)
        job = runner.run(_job_options(executor, startTime=1))
        seconds = time.monotonic() - start
        assert job
        report = TestReport(
            provider=None, model=None, seconds=round(seconds, 1), ok=False, outputs=None, error=None
        )
        # a task that failed to render, as when no provider is available, never ran
        failed: List[PlanRequest] = list(runner.rendered[2]) if runner.rendered else []
        tasks = list(job.workDone.values()) + [
            request.task for request in failed if request.task
        ]
        if not tasks:
            report["error"] = "the test prompt didn't run"
            return report
        task = tasks[0]
        try:
            name = task.inputs["selected_provider"]
        except Exception as err:
            report["error"] = _reason(err)
            return report
        report["provider"] = name
        report["model"] = _model(task, name)
        result = task.result
        report["ok"] = bool(result and result.success)
        if report["ok"]:
            report["outputs"] = dict(task.outputs or {})
        else:
            detail = result.result if result else None
            report["error"] = str(detail) if detail else "the test prompt failed"
        return report



def _detail(row: ProviderRow) -> str:
    if row["reason"]:
        return row["reason"]
    parts = []
    if row["program"]:
        parts.append(row["program"])
    if row["model"]:
        parts.append(f"model {row['model']}")
    if row["key_variable"]:
        parts.append(f"{row['key_variable']} is set")
    return ", ".join(parts)


def _executor_text(executor: Union[str, List[str]]) -> str:
    return ", ".join(executor) if isinstance(executor, list) else executor


def format_providers(report: ProvidersReport) -> str:
    """``report`` as text for a terminal."""
    lines = [
        f"Environment: {report['environment'] or 'defaults'}",
        f"Executor: {_executor_text(report['executor'])} (from {report['executor_source']})",
        "Max access: "
        + (
            f"{report['max_access']} (from {report['max_access_source']})"
            if report["max_access"]
            else "not capped"
        ),
        "A prompt that names no provider runs with: "
        + (report["selected"] or f"none ({report['selected_reason']})"),
        "",
    ]
    rows = report["providers"]
    width = max((len(row["name"]) for row in rows), default=0)
    for row in rows:
        status = "available" if row["available"] else "unavailable"
        lines.append(
            f"{row['name']:<{width}}  {row['kind']:<9}  {status:<11}  {_detail(row)}".rstrip()
        )
    return "\n".join(lines)


def format_test(report: TestReport) -> str:
    """``report`` as text for a terminal."""
    provider = report["provider"] or "none available"
    if report["model"]:
        provider += f" (model {report['model']})"
    lines = [f"Provider: {provider}", f"Time: {report['seconds']}s"]
    if report["ok"]:
        lines.append(f"Outputs: {json.dumps(report['outputs'])}")
    else:
        lines.append(f"Failed: {report['error']}")
    return "\n".join(lines)
