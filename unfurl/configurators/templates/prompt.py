# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""
An artifact type that implements an operation with a prompt run by an agent CLI.

The operation's declared ``outputs`` become a JSON Schema that the provider is
asked to satisfy, and the provider's response becomes the operation's outputs.
"""

import json
import shlex
from typing import Any, Dict, List, Literal, Optional, Tuple, Union

import tosca

import unfurl
from unfurl.configurator import TaskView
from unfurl.eval import map_value
from unfurl.configurators.prompt_providers import (
    ACCESS_DESCRIPTIONS,
    access_flags,
    CAP_VARIABLE,
    CliSettings,
    DEFAULT_PROVIDERS,
    DEFAULT_MAX_TOKENS,
    effective_access,
    Effort,
    effort_flags,
    enforce_max_access,
    is_api_provider,
    JsonValue,
    LAST_MESSAGE_FILE,
    outputs_jsonschema,
    packages_for,
    program_path,
    PROVIDERS,
    response_jsonschema,
    RESPONSE_SCHEMA_FILE,
    unavailable_reason,
)
from unfurl.logs import is_sensitive
from unfurl.util import wrap_sensitive_value

# How to read each provider's response:
#   "envelope": a JSON object on stdout with the answer in ``structured_output``, or as
#               a JSON string in ``result`` (claude) or ``response`` (agy)
#   "last_message": the answer is the JSON written to ``--output-last-message``
#   "json": stdout is the outputs object itself
DEFAULT_RESPONSE_FORMATS: Dict[str, str] = {
    "claude": "envelope",
    "agy": "envelope",
    "codex": "last_message",
}


def command_words(command: Union[str, List[Any], None]) -> List[str]:
    """A provider's evaluated command template as a list of arguments."""
    if isinstance(command, str):
        return shlex.split(command)
    if isinstance(command, list):
        return [str(part) for part in command]
    return []


def _task(obj) -> TaskView:
    from unfurl.tosca_plugins.expr import get_context

    task = get_context(obj).task
    if task is None:
        raise ValueError("PromptArtifact can only be evaluated while running a task")
    return task


class PromptArtifact(unfurl.artifacts.ShellExecutable):
    _type_name = "unfurl.artifacts.PromptArtifact"
    className: str = "unfurl.configurators.prompt.PromptConfigurator"

    provider: Union[str, None] = None
    """Providers to try, space-separated. The first one available is used.
    If unset, the providers --prompt-executor or the environment's ai.executor names, or "claude codex agy"."""
    providers: Dict[str, Any] = tosca.Eval(DEFAULT_PROVIDERS)
    """Command template for each agent CLI, and a map of settings for each api: provider.
    The environment's ai.providers settings override them.
    If prompt access is capped below full, Unfurl uses its built-in ones."""
    response_formats: Dict[str, str] = tosca.Eval(DEFAULT_RESPONSE_FORMATS)
    "How to read each provider's response: envelope, last_message or json (the default)."
    prompt: str = ""
    model: Union[str, None] = None
    effort: Union[Effort, None] = None
    "How hard the model thinks: low, medium, high, xhigh or max. If unset, the provider chooses."
    max_tokens: int = DEFAULT_MAX_TOKENS
    "The most tokens an api: provider's reply may use."
    extra_flags: Union[List[str], None] = None
    access: Literal["none", "read", "write", "full"] = "none"
    """What the agent may do: none, read files, write files in its workspace, or anything.
    UNFURL_PROMPT_MAX_ACCESS and the environment's ai.max_access setting cap it."""
    allowed_tools: Union[List[str], None] = None
    'Tools or commands to allow as well, like "Bash(glab api *)". Only claude enforces it.'
    preamble: Union[str, None] = None
    """Text Unfurl puts before the prompt when an agent CLI runs it.
    If unset, Unfurl describes the job, what the agent may do and how to report failure. "" leaves it out."""

    def _max_access(self) -> Optional[str]:
        job = _task(self).job
        return job.prompt_max_access if job else None

    def _capped(self) -> bool:
        cap = self._max_access()
        return bool(cap) and cap != "full"

    def _cap_source(self) -> str:
        job = _task(self).job
        return job.prompt_cap_source if job else CAP_VARIABLE

    def _operator(self, name: str) -> CliSettings:
        """The agent CLI's settings in the environment's ``ai.providers``."""
        job = _task(self).job
        return job.ai_settings.get("cli_providers", {}).get(name, {}) if job else {}

    def _access_flags(self, provider: str):
        capped = self._capped()
        tools = None if capped else self.allowed_tools
        flags, warnings = access_flags(
            provider, self.access, tools, self._max_access(), self._cap_source()
        )
        if capped and self.allowed_tools:
            warnings.append(
                f"allowed_tools is ignored because {self._cap_source()} is set"
            )
        if capped and self.extra_flags:
            warnings.append(
                f"extra_flags is ignored because {self._cap_source()} is set"
            )
        return flags, warnings

    def _executor(self) -> Optional[Tuple[str, List[str]]]:
        job = _task(self).job
        return job.prompt_executor_setting.arguments if job else None

    def _all_extra_args(self) -> Dict[str, List[str]]:
        # evaluating ``providers`` renders every default template, not just the selected one
        names = set(DEFAULT_PROVIDERS) | set(self._provider_names())
        operator = {name: self._operator(name).get("extra_flags", []) for name in names}
        if self._capped():
            return operator
        flags = [str(flag) for flag in self.extra_flags or []]
        executor = self._executor()
        return {
            name: (executor[1] if executor and executor[0] == name else [])
            + operator[name]
            + flags
            for name in names
        }

    extra_args: Dict[str, List[str]] = tosca.Computed(factory=_all_extra_args)
    """Each provider's arguments from --prompt-executor, its extra_flags in the environment's
    ai.providers, then ``extra_flags``. Only the ai.providers ones if prompt access is capped below full."""

    def _all_access_flags(self) -> Dict[str, List[str]]:
        # evaluating ``providers`` renders every default template, not just the selected one
        names = set(DEFAULT_PROVIDERS) | set(self._provider_names())
        return {name: self._access_flags(name)[0] for name in names}

    access_flags: Dict[str, List[str]] = tosca.Computed(factory=_all_access_flags)
    "Each provider's command-line flags for ``access`` and ``allowed_tools``."

    def _all_effort_flags(self) -> Dict[str, List[str]]:
        names = set(DEFAULT_PROVIDERS) | set(self._provider_names())
        return {name: effort_flags(name, self.effort) or [] for name in names}

    effort_flags: Dict[str, List[str]] = tosca.Computed(factory=_all_effort_flags)
    "Each provider's command-line flags for ``effort``."

    def _provider_names(self) -> List[str]:
        if self.provider:
            return self.provider.split()
        job = _task(self).job
        if job and job.prompt_executor_setting.providers:
            return list(job.prompt_executor_setting.providers)
        return list(PROVIDERS)

    def _select_provider(self) -> str:
        names = self._provider_names()
        if not names:
            raise ValueError("missing AI prompt provider")
        reasons = []
        for name in names:
            template = self._provider_template(name)
            if is_api_provider(name):
                try:
                    job = _task(self).job
                    operator = (
                        job.ai_settings.get("api_providers", {}).get(name)
                        if job
                        else None
                    )
                    reason = unavailable_reason(
                        name,
                        packages_for(name, template, operator),
                        _task(self).environ,
                    )
                except ValueError as err:  # a malformed providers entry
                    reason = str(err)
                if reason is None:
                    return name
                reasons.append(reason)
            elif not isinstance(template, dict):
                words = command_words(template)
                # where the task will run it, which may differ from Unfurl's own PATH
                if program_path(words, _task(self).environ.get("PATH")):
                    return name
                reasons.append(
                    f"{words[0]} isn't on PATH" if words else f"{name} has no command"
                )
        message = f"none of these AI providers were found: {' '.join(names)}"
        raise ValueError("; ".join([message] + reasons))

    selected_provider: str = tosca.Computed(factory=_select_provider)

    def _provider_template(
        self, name: str
    ) -> Union[str, List[Any], Dict[str, JsonValue], None]:
        """The provider's evaluated command template or settings.

        An agent CLI's command in the environment's ``ai.providers`` wins.
        Otherwise it's the artifact's, or the built-in one if access is capped.
        """
        from unfurl.tosca_plugins.expr import get_context

        command = self._operator(name).get("command")
        if command is not None:
            return map_value(command, get_context(self))
        if not self._capped():
            if is_api_provider(name):
                # a plain map rather than the evaluated ResultsMap
                return map_value(self.providers.get(name), get_context(self))
            return self.providers.get(name)
        if name not in DEFAULT_PROVIDERS:
            return None
        return map_value(DEFAULT_PROVIDERS[name], get_context(self))

    def _build_command(self) -> Union[str, List[str]]:
        if is_api_provider(self.selected_provider):
            return []  # Unfurl calls the API itself
        if self.effort and effort_flags(self.selected_provider, self.effort) is None:
            _task(self).logger.warning(
                "%s has no effort setting, so effort is ignored", self.selected_provider
            )
        for warning in self._access_flags(self.selected_provider)[1]:
            _task(self).logger.warning(warning)
        executor = self._executor()
        capped = self._capped()
        if executor and executor[1]:
            if capped:
                _task(self).logger.warning(
                    "the --prompt-executor arguments are ignored because %s is set",
                    self._cap_source(),
                )
            elif executor[0] != self.selected_provider:
                _task(self).logger.warning(
                    "the --prompt-executor arguments are for %s, so they aren't passed to %s",
                    executor[0],
                    self.selected_provider,
                )
        command = self._provider_template(self.selected_provider)
        overridden = "command" in self._operator(self.selected_provider)
        if (
            capped
            and not overridden
            and command != self.providers.get(self.selected_provider)
        ):
            _task(self).logger.warning(
                "the %s command template is ignored because %s is set",
                self.selected_provider,
                self._cap_source(),
            )
        if isinstance(command, str):
            parts = shlex.split(command)
        elif isinstance(command, list):
            parts = [str(part) for part in command]
        else:
            raise ValueError(
                f"provider template for {self.selected_provider!r} must evaluate to a string or list"
            )
        if capped:
            enforce_max_access(
                self.selected_provider,
                parts,
                self._access_flags(self.selected_provider)[0],
                self._cap_source(),
            )
        return command if isinstance(command, str) else parts

    command: object = tosca.Computed(factory=_build_command)

    def _outputs_schema_json(self) -> Optional[str]:
        schema = outputs_jsonschema(_task(self).configSpec.output_defs or {})
        return json.dumps(schema) if schema else None

    outputs_schema_json: Union[str, None] = tosca.Computed(factory=_outputs_schema_json)
    "JSON Schema for the outputs the operation declares, or null if it declares none."

    def _tmp_path(self, name: str) -> str:
        """The path of ``name`` in the task's folder; the configurator writes it before a CLI runs."""
        return _task(self).set_work_folder("tasks").get_current_path(name)

    def _response_schema_json(self) -> Optional[str]:
        schema_json = self.outputs_schema_json
        if not schema_json:
            return None
        return json.dumps(response_jsonschema(json.loads(schema_json)))

    response_schema_json: Union[str, None] = tosca.Computed(
        factory=_response_schema_json
    )
    """JSON Schema for an agent's reply: the outputs, or an error saying why it has none."""

    def _response_schema_file(self) -> Optional[str]:
        schema_json = self.response_schema_json
        if not schema_json:
            return None
        return self._tmp_path(RESPONSE_SCHEMA_FILE)

    response_schema_file: Union[str, None] = tosca.Computed(
        factory=_response_schema_file
    )

    def _last_message_file(self) -> str:
        return self._tmp_path(LAST_MESSAGE_FILE)

    last_message_file: str = tosca.Computed(factory=_last_message_file)

    def _standard_preamble(self, access: str) -> str:
        task = _task(self)
        target = task.target
        lines = [
            "You are running as an automated step of an Unfurl job: the"
            f' "{task.configSpec.operation}" operation on "{target.name}" (type "{target.template.type}").'
            " No one will answer questions, so don't ask any.",
            ACCESS_DESCRIPTIONS[access],
        ]
        if self.outputs_schema_json:
            lines.append(
                "If you can't do what's asked, or can't observe a value you're asked for, set \"error\""
                ' to the reason and "outputs" to null. Never guess a value.'
            )
        return "\n".join(lines)

    def _prompt_parts(self, api: bool) -> Tuple[str, str]:
        """The preamble for an agent CLI or, if ``api``, a model's API, and the prompt with the reply's schema."""
        access = "none" if api else effective_access(self.access, self._max_access())
        preamble = (
            self._standard_preamble(access) if self.preamble is None else self.preamble
        )
        parts = [self.prompt]
        schema_json = self.response_schema_json
        # an API gets the schema as its response format, in a form that differs from this one
        if schema_json and not api:
            parts.append(
                "Respond with only a JSON object that matches this JSON Schema:\n"
                f"{schema_json}\n"
            )
        return preamble, "\n\n".join(parts)

    def _prompt_input(self) -> str:
        preamble, body = self._prompt_parts(api=False)
        text = f"{preamble}\n\n{body}" if preamble else body
        # formatting drops the prompt's sensitive marking, so carry it over
        if is_sensitive(self.prompt) or is_sensitive(self.preamble):
            return wrap_sensitive_value(text)
        return text

    input: str = tosca.Computed(factory=_prompt_input)

    def _messages(self) -> Dict[str, str]:
        preamble, body = self._prompt_parts(api=True)
        return {"system": preamble, "user": body}

    messages: Dict[str, str] = tosca.Computed(factory=_messages)
    "What an api: provider is sent: the preamble as the system message and the prompt as the user message."

    # inert, like ShellExecutable's: it's only evaluated once the command has run
    outputsTemplate: object = tosca.Property(
        metadata={"inert": True},
        default=tosca.Eval({"eval": {"prompt_outputs": None}}),
    )


__all__ = ["PromptArtifact"]
