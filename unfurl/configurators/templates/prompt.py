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
from unfurl.configurators.prompt_outputs import (
    ACCESS_DESCRIPTIONS,
    access_flags,
    effective_access,
    PROVIDERS,
    response_jsonschema,
    enforce_max_access,
    outputs_jsonschema,
    parse_executor,
)
from unfurl.logs import is_sensitive
from unfurl.util import which, wrap_sensitive_value

# Command templates. ``implementation`` is the PromptArtifact.
# Each gets the prompt on stdin, except agy, whose --print takes it as its value.
DEFAULT_PROVIDERS: Dict[str, str] = {
    "claude": "{{ ['claude', '--print', '--output-format', 'json'] + (['--json-schema', implementation.response_schema_json] if implementation.response_schema_json else []) + (['--model', implementation.model] if implementation.model | default('') else []) + (implementation.access_flags['claude'] | list) + (implementation.extra_args['claude'] | list) }}",
    "codex": "{{ ['codex', 'exec', '--output-last-message', implementation.last_message_file] + (['--output-schema', implementation.response_schema_file] if implementation.response_schema_file else []) + (['--model', implementation.model] if implementation.model | default('') else []) + (implementation.access_flags['codex'] | list) + (implementation.extra_args['codex'] | list) + ['-'] }}",
    "agy": "{{ ['agy', '--print=' ~ implementation.input, '--output-format', 'json'] + (['--json-schema', implementation.response_schema_json] if implementation.response_schema_json else []) + (['--model', implementation.model] if implementation.model | default('') else []) + (implementation.access_flags['agy'] | list) + (implementation.extra_args['agy'] | list) }}",
}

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


def _command_is_available(command: Union[str, List[Any]]) -> bool:
    if isinstance(command, str):
        cmd = shlex.split(command)
    elif isinstance(command, list):
        cmd = [str(part) for part in command]
    else:
        return False
    return bool(cmd and which(cmd[0]))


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
    """Providers to try, space-separated. The first one installed is used.
    If unset, the providers --prompt-executor names, or "claude codex agy"."""
    providers: Dict[str, Any] = tosca.Eval(DEFAULT_PROVIDERS)
    """Command template for each provider.
    If UNFURL_PROMPT_MAX_ACCESS is set below full, Unfurl uses its built-in ones."""
    response_formats: Dict[str, str] = tosca.Eval(DEFAULT_RESPONSE_FORMATS)
    "How to read each provider's response: envelope, last_message or json (the default)."
    prompt: str = ""
    model: Union[str, None] = None
    extra_flags: Union[List[str], None] = None
    access: Literal["none", "read", "write", "full"] = "none"
    """What the agent may do: none, read files, write files in its workspace, or anything.
    The environment variable UNFURL_PROMPT_MAX_ACCESS caps it."""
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

    def _access_flags(self, provider: str):
        capped = self._capped()
        tools = None if capped else self.allowed_tools
        flags, warnings = access_flags(provider, self.access, tools, self._max_access())
        if capped and self.allowed_tools:
            warnings.append(
                "allowed_tools is ignored because UNFURL_PROMPT_MAX_ACCESS is set"
            )
        if capped and self.extra_flags:
            warnings.append(
                "extra_flags is ignored because UNFURL_PROMPT_MAX_ACCESS is set"
            )
        return flags, warnings

    def _executor(self) -> Optional[Tuple[str, List[str]]]:
        job = _task(self).job
        return parse_executor(job.jobOptions.prompt_executor if job else "agent")

    def _all_extra_args(self) -> Dict[str, List[str]]:
        # evaluating ``providers`` renders every default template, not just the selected one
        names = set(DEFAULT_PROVIDERS) | set(self._provider_names())
        if self._capped():
            return {name: [] for name in names}
        flags = [str(flag) for flag in self.extra_flags or []]
        executor = self._executor()
        return {
            name: (executor[1] if executor and executor[0] == name else []) + flags
            for name in names
        }

    extra_args: Dict[str, List[str]] = tosca.Computed(factory=_all_extra_args)
    """Each provider's arguments from --prompt-executor, then ``extra_flags``.
    Empty if UNFURL_PROMPT_MAX_ACCESS is set below full."""

    def _all_access_flags(self) -> Dict[str, List[str]]:
        # evaluating ``providers`` renders every default template, not just the selected one
        names = set(DEFAULT_PROVIDERS) | set(self._provider_names())
        return {name: self._access_flags(name)[0] for name in names}

    access_flags: Dict[str, List[str]] = tosca.Computed(factory=_all_access_flags)
    "Each provider's command-line flags for ``access`` and ``allowed_tools``."

    def _provider_names(self) -> List[str]:
        if self.provider:
            return self.provider.split()
        executor = self._executor()
        if executor:
            return [executor[0]]
        return list(PROVIDERS)

    def _select_provider(self) -> str:
        names = self._provider_names()
        if not names:
            raise ValueError("missing AI prompt provider")
        for name in names:
            template = self._provider_template(name)
            if template is not None and _command_is_available(template):
                return name
        raise ValueError(f"none of these AI providers were found: {' '.join(names)}")

    selected_provider: str = tosca.Computed(factory=_select_provider)

    def _provider_template(self, name: str) -> Union[str, List[Any], None]:
        """The provider's evaluated command template; the built-in one if access is capped."""
        if not self._capped():
            return self.providers.get(name)
        if name not in DEFAULT_PROVIDERS:
            return None
        from unfurl.tosca_plugins.expr import get_context

        return map_value(DEFAULT_PROVIDERS[name], get_context(self))

    def _build_command(self) -> Union[str, List[str]]:
        for warning in self._access_flags(self.selected_provider)[1]:
            _task(self).logger.warning(warning)
        executor = self._executor()
        capped = self._capped()
        if executor and executor[1]:
            if capped:
                _task(self).logger.warning(
                    "the --prompt-executor arguments are ignored because UNFURL_PROMPT_MAX_ACCESS is set"
                )
            elif executor[0] != self.selected_provider:
                _task(self).logger.warning(
                    "the --prompt-executor arguments are for %s, so they aren't passed to %s",
                    executor[0],
                    self.selected_provider,
                )
        command = self._provider_template(self.selected_provider)
        if capped and command != self.providers.get(self.selected_provider):
            _task(self).logger.warning(
                "the %s command template is ignored because UNFURL_PROMPT_MAX_ACCESS is set",
                self.selected_provider,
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
            )
        return command if isinstance(command, str) else parts

    command: object = tosca.Computed(factory=_build_command)

    def _outputs_schema_json(self) -> Optional[str]:
        schema = outputs_jsonschema(_task(self).configSpec.output_defs or {})
        return json.dumps(schema) if schema else None

    outputs_schema_json: Union[str, None] = tosca.Computed(factory=_outputs_schema_json)
    "JSON Schema for the outputs the operation declares, or null if it declares none."

    def _tmp_file(self, name: str, contents: Any = "") -> str:
        """Write ``contents`` to the task's folder, serialized by ``name``'s extension."""
        folder = _task(self).set_work_folder("tasks")
        return folder.write_file(contents, name)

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
        return self._tmp_file("response_schema.json", json.loads(schema_json))

    response_schema_file: Union[str, None] = tosca.Computed(
        factory=_response_schema_file
    )

    def _last_message_file(self) -> str:
        return self._tmp_file("last_message.txt")

    last_message_file: str = tosca.Computed(factory=_last_message_file)

    def _standard_preamble(self) -> str:
        task = _task(self)
        target = task.target
        lines = [
            "You are running as an automated step of an Unfurl job: the"
            f' "{task.configSpec.operation}" operation on "{target.name}" (type "{target.template.type}").'
            " No one will answer questions, so don't ask any.",
            ACCESS_DESCRIPTIONS[effective_access(self.access, self._max_access())],
        ]
        if self.outputs_schema_json:
            lines.append(
                "If you can't do what's asked, or can't observe a value you're asked for, set \"error\""
                ' to the reason and "outputs" to null. Never guess a value.'
            )
        return "\n".join(lines)

    def _prompt_input(self) -> str:
        preamble = self._standard_preamble() if self.preamble is None else self.preamble
        parts = [preamble, self.prompt] if preamble else [self.prompt]
        schema_json = self.response_schema_json
        if schema_json:
            parts.append(
                "Respond with only a JSON object that matches this JSON Schema:\n"
                f"{schema_json}\n"
            )
        text = "\n\n".join(parts)
        # formatting drops the prompt's sensitive marking, so carry it over
        if is_sensitive(self.prompt) or is_sensitive(self.preamble):
            return wrap_sensitive_value(text)
        return text

    input: str = tosca.Computed(factory=_prompt_input)

    # inert, like ShellExecutable's: it's only evaluated once the command has run
    outputsTemplate: object = tosca.Property(
        metadata={"inert": True},
        default=tosca.Eval({"eval": {"prompt_outputs": None}}),
    )


__all__ = ["PromptArtifact"]
