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

from ..job import ConfigTask, JobOptions, Runner, create_job, local_ai_settings
from ..localenv import LocalEnv
from ..planrequests import PlanRequest, TaskRequest, TaskRequestGroup
from ..yamlmanifest import YamlManifest
from ..configurators.prompt import api_settings
from .providers import (
    DEFAULT_API_PROVIDERS,
    PROVIDERS,
    AiSettings,
    api_status,
    check_executor,
    known_providers,
    choose_executor,
    is_api_provider,
    JsonValue,
    packages_for,
    program_path,
)
from ..configurators.templates.prompt import command_words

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
    "The provider a prompt with access none runs with, or None."
    selected_reason: Optional[str]
    "Why there is none, if there isn't."
    selected_with_tools: Optional[str]
    "The provider a prompt whose access is above none runs with: an agent CLI, or None."
    selected_with_tools_reason: Optional[str]
    providers: List[ProviderRow]


class TestReport(TypedDict):
    provider: Optional[str]
    model: Optional[str]
    seconds: float
    ok: bool
    outputs: Optional[Dict[str, JsonValue]]
    error: Optional[str]


TEST_PROMPT = "This is a test of your connection. Set ready to true."
_NODE = "check"


class CallerModeError(ValueError):
    """Raised when there is no provider to test because prompts are handed out as steps."""


def _node(name: str, access: str, prompt: str, outputs: Dict[str, str]) -> str:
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
        f"                        access: {access}",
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
            status = api_status(name, packages_for(name, operator), environ)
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


def _probe(
    local_env: LocalEnv, directory: str, executor: Optional[str], access: str
) -> Tuple[ConfigTask, bool]:
    """A prompt task with ``access`` in a dry run job with ``executor``, and whether prompts run in caller mode.

    Evaluate the task before probing again: an artifact reads its task from the job that last created one.
    """
    manifest = _manifest(local_env, [_node(_NODE, access, TEST_PROMPT, {})], directory)
    job = create_job(manifest, _job_options(executor, startTime=1, dryrun=True))
    (request,) = _task_requests(job.create_plan())
    task = job.create_task(request.configSpec, request.target)
    return task, job.prompt_executor_setting.caller


def _selected(task: ConfigTask) -> Tuple[Optional[str], Optional[str]]:
    try:
        return task.inputs["selected_provider"], None
    except Exception as err:
        return None, _reason(err)


def _probe_executor(name: str, executor: Union[str, List[str]]) -> str:
    """The executor that tries only ``name``, with the arguments the executor gives it."""
    if isinstance(executor, str):
        words = executor.split(maxsplit=1)
        if words and words[0] == name:
            return executor
    return name


def providers_report(local_env: LocalEnv, user_executor: Optional[str]) -> ProvidersReport:
    """Each provider a prompt in this project can use, whether it's available, and why."""
    settings = local_ai_settings(local_env)
    with tempfile.TemporaryDirectory(prefix="unfurl-ai-") as directory:
        executor, executor_source = choose_executor(user_executor, settings)
        names = provider_names(settings)
        with _quiet_tasks():
            task, caller = _probe(local_env, directory, user_executor, "none")
            job = task.job
            assert job
            report = ProvidersReport(
                environment=local_env.manifest_environment_name,
                executor=executor,
                executor_source=executor_source,
                max_access=job.prompt_max_access,
                max_access_source=job.prompt_cap_source if job.prompt_max_access else None,
                selected=None,
                selected_reason=None,
                selected_with_tools=None,
                selected_with_tools_reason=None,
                providers=[],
            )
            if caller:
                reason = "prompts are handed out as steps (caller mode)"
                report["selected_reason"] = report["selected_with_tools_reason"] = reason
            else:
                report["selected"], report["selected_reason"] = _selected(task)
                tools, _ = _probe(local_env, directory, user_executor, "read")
                (
                    report["selected_with_tools"],
                    report["selected_with_tools_reason"],
                ) = _selected(tools)
            for name in names:
                probe, _ = _probe(local_env, directory, _probe_executor(name, executor), "none")
                report["providers"].append(_provider_row(probe, name, settings))
        return report


def _test_executor(
    local_env: LocalEnv, provider: Optional[str], user_executor: Optional[str]
) -> Tuple[Optional[str], AiSettings]:
    settings = local_ai_settings(local_env)
    executor, _ = choose_executor(user_executor, settings)
    if provider:
        if provider in ("agent", "caller"):
            raise ValueError(f"name a provider to test, not {provider!r}")
        # the provider with the arguments the executor that applies gives it, if any
        value = _probe_executor(provider, executor) if " " not in provider else provider
        check_executor(value, known_providers(settings))
        return value, settings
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
            local_env, [_node("check", "none", TEST_PROMPT, {"ready": "boolean"})], directory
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
        "A prompt with access none runs with: "
        + (report["selected"] or f"none ({report['selected_reason']})"),
        "A prompt that needs tools runs with: "
        + (
            report["selected_with_tools"]
            or f"none ({report['selected_with_tools_reason']})"
        )
        + (" (the access cap takes its tools away)" if report["max_access"] == "none" else ""),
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


def provider_row(local_env: LocalEnv, name: str) -> ProviderRow:
    """Whether provider ``name`` is available to a prompt in this project, and why."""
    settings = local_ai_settings(local_env)
    with tempfile.TemporaryDirectory(prefix="unfurl-ai-") as directory:
        executor, _ = choose_executor(None, settings)
        with _quiet_tasks():
            task, _ = _probe(local_env, directory, _probe_executor(name, executor), "none")
            return _provider_row(task, name, settings)
