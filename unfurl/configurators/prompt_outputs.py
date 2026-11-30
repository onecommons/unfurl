# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""The outputs contract of a PromptArtifact operation: the JSON Schema an agent CLI
is asked to satisfy, and reading its response as the operation's outputs.

This lives outside the DSL template module because the DSL loader runs that module
without file access.
"""

import json
import shlex
from typing import Any, Dict, List, Optional, Tuple

from ..eval import RefContext, set_eval_func
from ..runtime import ArtifactInstance
from ..to_json import map_constraints
from ..util import find_schema_errors


_SIMPLE_TYPES = {
    "string": "string",
    "integer": "integer",
    "float": "number",
    "boolean": "boolean",
}


def _type_to_jsonschema(
    tosca_type: str, entry_schema: Optional[dict]
) -> Dict[str, Any]:
    if tosca_type in _SIMPLE_TYPES:
        return {"type": _SIMPLE_TYPES[tosca_type]}
    entry = (
        _type_to_jsonschema(
            entry_schema.get("type", "string"), entry_schema.get("entry_schema")
        )
        if entry_schema
        else {}
    )
    if tosca_type == "list":
        return {"type": "array", "items": entry} if entry else {"type": "array"}
    if tosca_type == "map":
        return {"type": "object", "additionalProperties": entry or True}
    return {}  # other types aren't constrained here; Unfurl validates them after the run


def outputs_jsonschema(output_defs: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Convert an operation's declared outputs to a JSON Schema for its outputs object."""
    if not output_defs:
        return None
    properties = {}
    required = []
    for name, prop in output_defs.items():
        schema = _type_to_jsonschema(prop.type, prop.entry_schema)
        if prop.constraints and "type" in schema:
            json_type = "number" if schema["type"] == "integer" else schema["type"]
            schema.update(map_constraints(json_type, prop.constraints, schema))
        if prop.description:
            schema["description"] = prop.description
        properties[name] = schema
        if prop.required and prop.default is None:
            required.append(name)
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _strip_fence(text: str) -> str:
    """Remove a markdown code fence that wraps the whole response."""
    if text.startswith("```") and text.endswith("```"):
        text = text[3:-3]
        if text.startswith("json"):
            text = text[4:]
    return text.strip()


def _parse_object(text: str, source: str) -> Dict[str, Any]:
    text = _strip_fence((text or "").strip())
    if not text:
        raise ValueError(f"the prompt's {source} was empty")
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        preview = text[:200].replace("\n", " ")
        raise ValueError(f"the prompt's {source} wasn't a JSON object: {preview}")
    if not isinstance(value, dict):
        raise ValueError(
            f"the prompt's {source} was a {type(value).__name__}, not a JSON object"
        )
    return value


def _parse_envelope(stdout: str) -> Dict[str, Any]:
    envelope = _parse_object(stdout, "response")
    # claude reports is_error and subtype, agy reports status
    text_key = "result" if "result" in envelope else "response"
    if (
        envelope.get("is_error")
        or envelope.get("subtype", "success") != "success"
        or envelope.get("status", "SUCCESS") != "SUCCESS"
    ):
        detail = (
            envelope.get(text_key) or envelope.get("subtype") or envelope.get("status")
        )
        raise ValueError(f"the provider reported an error: {detail}")
    structured = envelope.get("structured_output")
    if structured is not None:
        if not isinstance(structured, dict):
            raise ValueError("the provider's structured_output wasn't a JSON object")
        return structured
    text = envelope.get(text_key, "")
    if not isinstance(text, str):
        raise ValueError(f"the provider's {text_key} wasn't a string")
    return _parse_object(text, text_key)


def parse_outputs(ctx: RefContext) -> Optional[Dict[str, Any]]:
    """Return the operation's outputs from the provider's response, or None before the command has run."""
    if "stdout" not in ctx.vars:
        # evaluated with the artifact's other properties, e.g. when a rerun reloads it
        return None
    implementation = ctx.resolve_reference("implementation")
    if not isinstance(implementation, ArtifactInstance):
        raise ValueError("parse_outputs needs a PromptArtifact implementation")
    provider = implementation.attributes["selected_provider"]
    response_format = implementation.attributes["response_formats"].get(
        provider, "json"
    )
    if response_format == "last_message":
        with open(implementation.attributes["last_message_file"]) as f:
            outputs = _parse_object(f.read(), "last message")
    else:
        stdout = ctx.resolve_reference("stdout")
        if not isinstance(stdout, str):
            raise ValueError("the provider's output wasn't text")
        if response_format == "envelope":
            outputs = _parse_envelope(stdout)
        else:
            outputs = _parse_object(stdout, "output")
    schema_json = implementation.attributes["outputs_schema_json"]
    if (
        schema_json
        and isinstance(outputs, dict)
        and set(outputs) == {"outputs", "error"}
    ):
        # the reply has the shape response_jsonschema() asks for
        if outputs["error"]:
            raise ValueError(f"the agent couldn't do it: {outputs['error']}")
        outputs = outputs["outputs"]
    if schema_json:
        errors = find_schema_errors(outputs, json.loads(schema_json))
        if errors:
            raise ValueError(
                f"the prompt's outputs don't match their schema: {errors[0]}"
            )
    return outputs


ACCESS_LEVELS = ("none", "read", "write", "full")

ACCESS_DESCRIPTIONS = dict(
    none="Answer from this prompt alone: don't use tools or change anything.",
    read="You may read files, but don't change anything.",
    write="You may read and change files in the working directory.",
    full="You may run commands. This job holds the deployment's lock, so don't run"
    " unfurl commands that start a job (deploy, teardown, check, discover, run);"
    " `unfurl status --output json` shows the deployment's current state.",
)


def effective_access(access: str, max_access: Optional[str]) -> str:
    """``access``, lowered to ``max_access`` if that's lower."""
    if max_access and ACCESS_LEVELS.index(access) > ACCESS_LEVELS.index(max_access):
        return max_access
    return access


def response_jsonschema(outputs_schema: Dict[str, Any]) -> Dict[str, Any]:
    """The schema an agent's reply must match: ``{"outputs": ..., "error": ...}``, one of them null."""
    return {
        "type": "object",
        "properties": {
            "outputs": {"anyOf": [outputs_schema, {"type": "null"}]},
            "error": {"type": ["string", "null"]},
        },
        "required": ["outputs", "error"],
        "additionalProperties": False,
    }


PROVIDERS = ("claude", "codex", "agy")


def parse_executor(value: str) -> Optional[Tuple[str, List[str]]]:
    """Split a ``--prompt-executor`` value into a provider and its arguments.

    Returns None for "agent" and "caller". Raises ValueError if it's empty.
    """
    if value in ("agent", "caller"):
        return None
    words = shlex.split(value)
    if not words:
        raise ValueError('expected "agent", "caller", or a provider and its arguments')
    return words[0], words[1:]


_READ_TOOLS = ["Read", "Grep", "Glob"]


def access_flags(
    provider: str,
    access: str,
    allowed_tools: Optional[List[str]],
    max_access: Optional[str],
) -> Tuple[List[str], List[str]]:
    """Return the provider's command-line flags for ``access``, and any warnings.

    ``max_access`` caps ``access``. ``allowed_tools`` names tools or commands to allow,
    like "Bash(glab api *)"; only claude can enforce it.
    """
    for level in (access, max_access):
        if level is not None and level not in ACCESS_LEVELS:
            raise ValueError(
                f"unknown prompt access level {level!r}, expected one of {ACCESS_LEVELS}"
            )
    warnings = []
    capped = effective_access(access, max_access)
    if capped != access:
        warnings.append(
            f'prompt access "{access}" lowered to "{capped}" by UNFURL_PROMPT_MAX_ACCESS'
        )
        access = capped
    tools = allowed_tools or []
    if tools and provider != "claude":
        warnings.append(
            f"{provider} can't limit which tools a prompt uses, so allowed_tools "
            f'is ignored and access "{access}" applies'
        )
    if provider == "claude":
        if access in ("none", "read"):
            available = _READ_TOOLS[:] if access == "read" else []
            for tool in tools:
                name = tool.partition("(")[0]
                if name not in available:
                    available.append(name)
            flags = ["--tools", ",".join(available), "--strict-mcp-config"]
        elif access == "write":
            flags = ["--permission-mode", "acceptEdits"]
        else:
            flags = ["--dangerously-skip-permissions"]
        if tools:
            flags += ["--allowedTools", ",".join(tools)]
    elif provider == "codex":
        flags = dict(
            none=["--sandbox", "read-only"],
            read=["--sandbox", "read-only"],
            write=["--sandbox", "workspace-write"],
            full=["--dangerously-bypass-approvals-and-sandbox"],
        )[access]
        if access == "none":
            warnings.append("codex can't turn off its tools, so it runs read-only")
    elif provider == "agy":
        flags = dict(
            none=["--mode", "plan"],
            read=["--mode", "plan"],
            write=["--mode", "accept-edits", "--sandbox"],
            full=["--dangerously-skip-permissions"],
        )[access]
        if access == "none":
            warnings.append("agy can't turn off its tools, so it runs in plan mode")
    else:
        flags = []
    return flags, warnings


# flags that turn off an agent CLI's permission checks
_BYPASS_FLAGS = (
    "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions",
    "--dangerously-bypass-approvals-and-sandbox",
)


def enforce_max_access(provider: str, command: List[str], flags: List[str]) -> None:
    """Raise ValueError unless ``command`` carries ``flags`` and no flag that bypasses them.

    Used when UNFURL_PROMPT_MAX_ACCESS caps a prompt's access, because an artifact can
    override the provider's command template.
    """
    if not flags:
        raise ValueError(
            f"UNFURL_PROMPT_MAX_ACCESS is set, but Unfurl can't limit what provider {provider!r} may do"
        )
    found = any(
        command[i : i + len(flags)] == flags
        for i in range(len(command) - len(flags) + 1)
    )
    bypass = [part for part in command if part.split("=")[0] in _BYPASS_FLAGS]
    if not found or bypass:
        raise ValueError(
            f"UNFURL_PROMPT_MAX_ACCESS is set, but the {provider!r} command doesn't apply its access flags {flags}"
        )


set_eval_func("prompt_outputs", lambda arg, ctx: parse_outputs(ctx))
