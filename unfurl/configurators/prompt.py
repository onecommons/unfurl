# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""The configurator for :class:`PromptArtifact`.

In agent mode (``--prompt-executor agent``, the default) it runs the provider's
command like :class:`ShellConfigurator`, or calls the model's API for an ``api:``
provider. In caller mode it hands the prompt out as a pending step, and applies the
result reported for it with ``--step-result``.
"""

import json
from typing import Any, Dict, List, Optional, Tuple, Union

from ..configurator import ConfiguratorResult, TaskView
from ..logs import is_sensitive
from ..util import UnfurlTaskError
from ..runtime import RelationshipInstance
from .prompt_providers import (
    access_flags,
    ApiSettings,
    CAP_VARIABLE,
    complete,
    DEFAULT_MAX_TOKENS,
    Effort,
    EFFORTS,
    executor_settings,
    from_api_value,
    is_api_provider,
    LAST_MESSAGE_FILE,
    merge_settings,
    outputs_from_reply,
    parse_object,
    response_jsonschema,
    RESPONSE_SCHEMA_FILE,
    supports_timeout,
    to_api_schema,
)
from .shell import ShellConfigurator


def _caller_mode(task: TaskView) -> bool:
    job = task.job
    return bool(job and job.prompt_executor_setting.caller)


def _api_provider(task: TaskView) -> Optional[str]:
    name = task.inputs["selected_provider"]
    return name if is_api_provider(name) else None


def _effort(value: Optional[str]) -> Optional[Effort]:
    for effort in EFFORTS:
        if effort == value:
            return effort
    if value:
        raise ValueError(
            f"unknown effort {value!r}, expected one of {', '.join(EFFORTS)}"
        )
    return None


def api_settings(task: TaskView, name: str) -> Tuple[ApiSettings, List[str]]:
    """The settings for calling ``name``'s API, and warnings about what Unfurl leaves out or ignores."""
    job = task.job
    executor = job.prompt_executor_setting.arguments if job else None
    operator = job.ai_settings.get("api_providers", {}).get(name, {}) if job else {}
    settings_args = (
        executor_settings(name, executor[1]) if executor and executor[0] == name else {}
    )
    warnings: List[str] = []
    # the same warning an agent CLI's access flags give when a cap lowers the access
    access = task.inputs.get("access") or "none"
    cap = job.prompt_max_access if job else None
    warnings += access_flags(name, access, None, cap, job.prompt_cap_source if job else CAP_VARIABLE)[1]
    if task.inputs.get("allowed_tools"):
        warnings.append(f"allowed_tools is ignored because {name} runs no command")
    return merge_settings(name, settings_args, operator), warnings


def _api_settings(task: TaskView, name: str) -> ApiSettings:
    """The settings for calling ``name``'s API, logging what Unfurl leaves out or ignores."""
    settings, warnings = api_settings(task, name)
    for warning in warnings:
        task.logger.warning(warning)
    return settings


def _call_api(task: TaskView, name: str, settings: ApiSettings) -> ConfiguratorResult:
    """Call ``name``'s API with the task's prompt and return the task's result."""
    timeout = task.configSpec.timeout
    if timeout and not supports_timeout(name):
        task.logger.warning(
            "%s can't limit how long a request takes, so the operation's timeout doesn't apply",
            name,
        )
        timeout = None
    schema_json = task.inputs.get("outputs_schema_json")
    outputs_schema = json.loads(schema_json) if schema_json else None
    response_schema = (
        response_jsonschema(to_api_schema(outputs_schema)) if outputs_schema else None
    )
    texts = task.inputs.get_copy("messages") or {}
    messages = [
        {"role": role, "content": str(texts[role])}
        for role in ("system", "user")
        if texts.get(role)
    ]
    text = complete(
        name,
        settings,
        messages,
        response_schema,
        _effort(task.inputs.get("effort")),
        int(task.inputs.get("max_tokens") or DEFAULT_MAX_TOKENS),
        task.environ,
        timeout,
    )
    if not outputs_schema:
        return task.done(True, modified=True, result=text)
    reply = parse_object(text, "reply")
    if set(reply) == {"outputs", "error"} and isinstance(reply["outputs"], dict):
        reply["outputs"] = from_api_value(reply["outputs"], outputs_schema)
    return task.done(True, modified=True, outputs=outputs_from_reply(reply, schema_json))


class PromptConfigurator(ShellConfigurator):
    def can_run(self, task: TaskView) -> Union[bool, str]:
        if not _caller_mode(task):
            return True if _api_provider(task) else super().can_run(task)
        if isinstance(task.target, RelationshipInstance):
            return "a relationship's operation can't hand out a prompt step (--prompt-executor caller)"
        return True

    def can_dry_run(self, task: TaskView) -> bool:
        return _caller_mode(task) or super().can_dry_run(task)

    def render(self, task: TaskView):
        if _caller_mode(task):
            # no provider command: the prompt goes to whoever ran the job
            return None
        # check before the command and its input are evaluated, so neither is saved
        if is_sensitive(task.inputs["prompt"]) or is_sensitive(task.inputs.get("preamble")):
            raise UnfurlTaskError(
                task,
                "this prompt contains a sensitive value, so it won't be sent to an agent",
            )
        if _api_provider(task):
            return None
        # a command template can name these, so they exist before the command runs
        folder = task.set_work_folder("tasks")
        folder.write_file("", LAST_MESSAGE_FILE)
        response_schema_json = task.inputs.get("response_schema_json")
        if response_schema_json:
            folder.write_file(json.loads(response_schema_json), RESPONSE_SCHEMA_FILE)
        return super().render(task)

    def run(self, task: TaskView):
        if not _caller_mode(task):
            name = _api_provider(task)
            if not name:
                yield from super().run(task)
                return
            try:
                settings = _api_settings(task, name)
                if task.dry_run:
                    done = task.done(
                        True,
                        False,
                        result=f"dry run: would call the {name} API with model {settings.get('model')}",
                    )
                else:
                    done = _call_api(task, name, settings)
            except ValueError as err:
                task.logger.error("%s", err)
                done = task.done(False, result=str(err))
            yield done
            return
        if task.dry_run:
            yield task.done(
                True, False, result="dry run: would hand out the prompt as a step"
            )
            return
        # the rendered prompt, which keeps Unfurl's sensitive marking, so awaiting() can refuse it
        prompt = task.inputs["prompt"]
        schema_json = task.inputs.get("outputs_schema_json")
        schema: Optional[Dict[str, Any]] = (
            json.loads(schema_json) if schema_json else None
        )
        result = task.step_result(prompt, schema)
        if result is None:
            yield task.awaiting(prompt, schema, kind="prompt")
        elif "error" in result:
            yield task.done(
                False, modified=result.get("modified"), result=result["error"]
            )
        else:
            yield task.done(True, modified=True, outputs=result["outputs"])
