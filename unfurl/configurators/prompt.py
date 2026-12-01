# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""The configurator for :class:`PromptArtifact`.

In agent mode (``--prompt-executor agent``, the default) it runs the provider's
command like :class:`ShellConfigurator`, or calls the model's API for an ``api:``
provider. In caller mode it hands the prompt out as a pending step, and applies the
result reported for it with ``--step-result``.
"""

import json
from collections.abc import Mapping
from typing import Any, Dict, List, Optional, Tuple, Union

from ..configurator import ConfiguratorResult, TaskView
from ..result import Results
from ..logs import is_sensitive
from ..util import UnfurlTaskError
from ..runtime import RelationshipInstance
from .prompt_providers import (
    ApiSettings,
    base_url_variable,
    BASE_URL_VARIABLES,
    complete,
    DEFAULT_MAX_TOKENS,
    DEFAULT_PROVIDERS,
    Effort,
    EFFORTS,
    executor_settings,
    from_api_value,
    is_api_provider,
    JsonValue,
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


def _runner_base_urls(task: TaskView, env: Dict[str, str], names: List[str]) -> Dict[str, str]:
    """``env``, with ``names`` set as where Unfurl runs, if the prompt access cap is below full."""
    job = task.job
    if not job or not job.prompt_max_access or job.prompt_max_access == "full":
        return env
    runner = job.prompt_runner_environ
    pinned = dict(env)
    for name in names:
        if env.get(name) != runner.get(name):
            task.logger.warning(
                "%s from the task's environment is ignored because %s is set",
                name,
                job.prompt_cap_source,
            )
        if name in runner:
            pinned[name] = runner[name]
        else:
            pinned.pop(name, None)
    return pinned


def _effort(value: Optional[str]) -> Optional[Effort]:
    for effort in EFFORTS:
        if effort == value:
            return effort
    if value:
        raise ValueError(
            f"unknown effort {value!r}, expected one of {', '.join(EFFORTS)}"
        )
    return None


def _blueprint_entry(task: TaskView, name: str) -> JsonValue:
    """``name``'s entry in the ``providers`` map the blueprint sets, evaluating only that entry."""
    artifact = task.configSpec.artifact
    # the blueprint can set it in the artifact or in a type derived from PromptArtifact
    if not artifact or artifact.properties.get("providers") == DEFAULT_PROVIDERS:
        return None
    providers = task.inputs.get("providers")
    if isinstance(providers, Results):
        return providers.get_copy(name)
    return providers.get(name) if isinstance(providers, Mapping) else None


def api_settings(task: TaskView, name: str) -> Tuple[ApiSettings, List[str]]:
    """The settings for calling ``name``'s API, and warnings about what Unfurl leaves out or ignores."""
    job = task.job
    capped = bool(job and job.prompt_max_access and job.prompt_max_access != "full")
    executor = job.prompt_executor_setting.arguments if job else None
    operator = job.ai_settings.get("api_providers", {}).get(name, {}) if job else {}
    settings_args: Dict[str, str] = {}
    mismatch: List[str] = []
    if executor and executor[1]:
        if executor[0] == name:
            settings_args = executor_settings(name, executor[1])
        else:
            mismatch.append(
                f"the --prompt-executor arguments are for {executor[0]}, so they aren't passed to {name}"
            )
    settings, warnings = merge_settings(
        name,
        _blueprint_entry(task, name),
        task.inputs.get("model"),
        settings_args,
        operator,
        job.prompt_cap_source if job and capped else None,
    )
    access = task.inputs.get("access") or "none"
    if access != "none":
        warnings.append(
            f'{name} calls the model\'s API, which runs no tools, so access "{access}" has no effect'
        )
    for unused in ("allowed_tools", "extra_flags"):
        if task.inputs.get(unused):
            warnings.append(f"{unused} is ignored because {name} runs no command")
    return settings, mismatch + warnings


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
    base_variable = base_url_variable(name)
    names = list(BASE_URL_VARIABLES)
    if base_variable and base_variable not in names:
        names.append(base_variable)
    text = complete(
        name,
        settings,
        messages,
        response_schema,
        _effort(task.inputs.get("effort")),
        int(task.inputs.get("max_tokens") or DEFAULT_MAX_TOKENS),
        _runner_base_urls(task, task.environ, names),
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

    def _resolve_run_inputs(self, task: TaskView):
        cmd, cwd, shell, keeplines, input, env = super()._resolve_run_inputs(task)
        env = _runner_base_urls(task, env, list(BASE_URL_VARIABLES))
        return cmd, cwd, shell, keeplines, input, env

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
