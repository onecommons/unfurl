# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""A PromptArtifact operation's contract and providers: the JSON Schema an agent is
asked to satisfy, reading its response as the operation's outputs, each agent CLI's
flags, and calling a model's API through any-llm-sdk for an ``api:`` provider.

any-llm is imported only when an ``api:`` provider is used. This lives outside the
DSL template module because the DSL loader runs that module without file access.
"""

import importlib
import importlib.metadata
import importlib.util
import json
import os
import re
import shlex
import shutil
import sys
from contextlib import contextmanager
from typing import (
    TYPE_CHECKING,
    Any,
    Collection,
    Dict,
    Iterator,
    List,
    Literal,
    Mapping,
    NamedTuple,
    Optional,
    Tuple,
    Type,
    Union,
)

from toscaparser.elements.datatype import DataType
from toscaparser.elements.entity_type import Namespace
from toscaparser.properties import Property
from typing_extensions import TypedDict, TypeGuard

from ..configurator import Usage
from ..eval import RefContext, set_eval_func
from ..logs import SensitiveFilter
from ..runtime import ArtifactInstance
from ..to_json import VALUE_TYPES, map_constraints
from ..util import find_schema_errors

if TYPE_CHECKING:
    from any_llm import AnyLLM


# TOSCA types whose values are strings in JSON, but whose constraints compare parsed values
_STRING_LIKE_TYPES = (
    "timestamp",
    "version",
    "scalar-unit.size",
    "scalar-unit.frequency",
    "scalar-unit.time",
    "scalar-unit.bitrate",
)

_SIMPLE_TYPES = {
    "string": "string",
    "integer": "integer",
    "float": "number",
    "number": "number",
    "boolean": "boolean",
    "PortDef": "integer",
    "tosca.datatypes.network.PortDef": "integer",
    **{name: "string" for name in _STRING_LIKE_TYPES},
}


def command_words(command: Union[str, List[Any], None]) -> List[str]:
    """A provider's evaluated command template as a list of arguments."""
    if isinstance(command, str):
        return shlex.split(command)
    if isinstance(command, list):
        return [str(part) for part in command]
    return []


def _base_type(tosca_type: str, custom_defs: Optional[Namespace]) -> str:
    """The built-in value type a data type is based on, or ``tosca_type`` if it's complex."""
    if tosca_type in VALUE_TYPES:
        return tosca_type
    if custom_defs is None:
        return tosca_type
    # tosca-parser has already checked that the output's types exist
    dt: Optional[DataType] = DataType(tosca_type, custom_defs)
    seen: List[str] = []
    while dt is not None and dt.type not in seen:
        seen.append(dt.type)
        if dt.type in VALUE_TYPES:
            return dt.type
        if dt.value_type in VALUE_TYPES:
            return dt.value_type
        dt = dt.parent_type
    return tosca_type


def _type_to_jsonschema(
    tosca_type: str, entry_schema: Optional[dict], custom_defs: Optional[Namespace] = None
) -> Dict[str, Any]:
    tosca_type = _base_type(tosca_type, custom_defs)
    if tosca_type in _SIMPLE_TYPES:
        return {"type": _SIMPLE_TYPES[tosca_type]}
    entry = (
        _type_to_jsonschema(
            entry_schema.get("type", "string"), entry_schema.get("entry_schema"), custom_defs
        )
        if entry_schema
        else {}
    )
    if tosca_type == "list":
        return {"type": "array", "items": entry} if entry else {"type": "array"}
    if tosca_type == "map":
        return {"type": "object", "additionalProperties": entry or True}
    return {}  # other types aren't constrained here; Unfurl validates them after the run


def outputs_jsonschema(output_defs: Mapping[str, Property]) -> Optional[Dict[str, Any]]:
    """Convert an operation's declared outputs to a JSON Schema for its outputs object."""
    if not output_defs:
        return None
    properties = {}
    required = []
    for name, prop in output_defs.items():
        schema = _type_to_jsonschema(prop.type, prop.entry_schema, prop.custom_def)
        base = _base_type(prop.type, prop.custom_def)
        if prop.constraints and "type" in schema and base not in _STRING_LIKE_TYPES:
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


class EmptyReply(ValueError):
    """The provider's command wrote no reply."""


def parse_object(text: str, source: str) -> Dict[str, Any]:
    text = _strip_fence((text or "").strip())
    if not text:
        raise EmptyReply(f"the prompt's {source} was empty")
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
    envelope = parse_object(stdout, "response")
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
    return parse_object(text, text_key)


def envelope_usage(stdout: str) -> Usage:
    """The usage an agent CLI's JSON envelope reports: claude's ``usage`` and ``total_cost_usd``."""
    try:
        envelope = json.loads(stdout)
    except ValueError:
        return {}
    if not isinstance(envelope, dict) or envelope.get("type") != "result":
        return {}
    usage: Usage = {}
    tokens = envelope.get("usage")
    if isinstance(tokens, dict):
        # writing to the prompt cache costs at least as much as uncached input
        for meter, keys in (
            ("input_tokens", ("input_tokens", "cache_creation_input_tokens")),
            ("cached_input_tokens", ("cache_read_input_tokens",)),
            ("output_tokens", ("output_tokens",)),
        ):
            given = [tokens[key] for key in keys if _is_amount(tokens.get(key))]
            if given:
                usage[meter] = sum(given)
    cost = envelope.get("total_cost_usd")
    if _is_amount(cost):
        usage["cost_usd"] = cost
    return usage


def _is_amount(value: "JsonValue") -> TypeGuard[Union[int, float]]:
    return (
        isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0
    )


def parse_outputs(ctx: RefContext) -> Optional[Dict[str, Any]]:
    """Return the operation's outputs from the provider's response, or None before the command has run."""
    if "stdout" not in ctx.vars:
        # evaluated with the artifact's other properties, e.g. when a rerun reloads it
        return None
    implementation = ctx.resolve_reference("implementation")
    if not isinstance(implementation, ArtifactInstance):
        raise ValueError("parse_outputs needs a PromptArtifact implementation")
    try:
        outputs = _read_reply(ctx, implementation)
    except EmptyReply:
        exit_code = ctx.resolve_reference("returncode")
        if not exit_code:
            raise
        message = f"the provider's command failed with exit code {exit_code}"
        stderr = SensitiveFilter.redact(ctx.resolve_reference("stderr") or "")
        lines = str(stderr).strip().splitlines()
        raise ValueError(f"{message}: {lines[-1][:200]}" if lines else message)
    return outputs_from_reply(outputs, implementation.attributes["outputs_schema_json"])


def _read_reply(ctx: RefContext, implementation: ArtifactInstance) -> Dict[str, Any]:
    response_format = implementation.attributes["response_format"]
    if response_format == "last_message":
        with open(implementation.attributes["last_message_file"]) as f:
            return parse_object(f.read(), "last message")
    stdout = ctx.resolve_reference("stdout")
    if not isinstance(stdout, str):
        raise ValueError("the provider's output wasn't text")
    if response_format == "envelope":
        return _parse_envelope(stdout)
    return parse_object(stdout, "output")


def outputs_from_reply(
    reply: Dict[str, Any], schema_json: Optional[str]
) -> Dict[str, Any]:
    """Unwrap a ``{"outputs": ..., "error": ...}`` reply and check the outputs against their schema."""
    outputs = reply
    if schema_json and set(reply) == {"outputs", "error"}:
        # the reply has the shape response_jsonschema() asks for
        if reply["error"]:
            raise ValueError(f"the agent couldn't do it: {reply['error']}")
        outputs = reply["outputs"]
    if schema_json:
        errors = find_schema_errors(outputs, json.loads(schema_json))
        if errors:
            raise ValueError(
                f"the prompt's outputs don't match their schema: {errors[0]}"
            )
    return outputs


AccessLevel = Literal["none", "read", "write", "full"]
ACCESS_LEVELS: Tuple[AccessLevel, ...] = ("none", "read", "write", "full")

# what caps a prompt's access, named in warnings: the variable, or the ai setting
CAP_VARIABLE = "UNFURL_PROMPT_MAX_ACCESS"
CAP_SETTING = "ai.max_access"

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

# files in the task's folder that a CLI's command template can name
RESPONSE_SCHEMA_FILE = "response_schema.json"
LAST_MESSAGE_FILE = "last_message.txt"


def program_path(words: List[str], path: Optional[str]) -> Optional[str]:
    """Where a command's program is found on ``path``, a PATH value, or None."""
    return shutil.which(words[0], path=path) if words else None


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
    cap_source: str = CAP_VARIABLE,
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
            f'prompt access "{access}" lowered to "{capped}" by {cap_source}'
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


def effort_flags(provider: str, effort: Optional[str]) -> Optional[List[str]]:
    """The provider's command-line flags for ``effort``, or None if it has none."""
    if not effort:
        return []
    if provider in ("claude", "agy"):
        return ["--effort", effort]
    if provider == "codex":
        return ["-c", f'model_reasoning_effort="{effort}"']
    return None


# flags that turn off an agent CLI's permission checks
_BYPASS_FLAGS = (
    "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions",
    "--dangerously-bypass-approvals-and-sandbox",
)


def enforce_max_access(
    provider: str, command: List[str], flags: List[str], cap_source: str = CAP_VARIABLE
) -> None:
    """Raise ValueError unless ``command`` carries ``flags`` and no flag that bypasses them.

    Used when UNFURL_PROMPT_MAX_ACCESS caps a prompt's access, because an artifact can
    override the provider's command template.
    """
    if not flags:
        raise ValueError(
            f"{cap_source} is set, but Unfurl can't limit what provider {provider!r} may do"
        )
    found = any(
        command[i : i + len(flags)] == flags
        for i in range(len(command) - len(flags) + 1)
    )
    bypass = [part for part in command if part.split("=")[0] in _BYPASS_FLAGS]
    if not found or bypass:
        raise ValueError(
            f"{cap_source} is set, but the {provider!r} command doesn't apply its access flags {flags}"
        )


# api: providers

API_PREFIX = "api:"

JsonValue = Union[
    str, int, float, bool, None, List["JsonValue"], Dict[str, "JsonValue"]
]


class ApiSettings(TypedDict, total=False):
    model: str
    api_base: str
    client_args: Dict[str, JsonValue]
    packages: List[str]


DEFAULT_API_PROVIDERS: Dict[str, ApiSettings] = {
    "api:anthropic": {"model": "claude-opus-5-5"},
    "api:openai": {"model": "gpt-5.5"},
}

# Command templates for agent CLIs, and settings maps for api: providers.
# ``implementation`` is the PromptArtifact.
# Each CLI gets the prompt on stdin, except agy, whose --print takes it as its value.
DEFAULT_PROVIDERS: Dict[str, Union[str, ApiSettings]] = {
    "claude": "{{ ['claude', '--print', '--output-format', 'json'] + (['--json-schema', implementation.response_schema_json] if implementation.response_schema_json else []) + (implementation.access_flags['claude'] | list) + (implementation.effort_flags['claude'] | list) + (implementation.extra_args['claude'] | list) }}",
    "codex": "{{ ['codex', 'exec', '--output-last-message', implementation.last_message_file] + (['--output-schema', implementation.response_schema_file] if implementation.response_schema_file else []) + (implementation.access_flags['codex'] | list) + (implementation.effort_flags['codex'] | list) + (implementation.extra_args['codex'] | list) + ['-'] }}",
    "agy": "{{ ['agy', '--print=' ~ implementation.input, '--output-format', 'json'] + (['--json-schema', implementation.response_schema_json] if implementation.response_schema_json else []) + (implementation.access_flags['agy'] | list) + (implementation.effort_flags['agy'] | list) + (implementation.extra_args['agy'] | list) }}",
    **DEFAULT_API_PROVIDERS,
}

# every api: provider needs it; a provider's ``packages`` setting names what else it needs.
# Unfurl doesn't install them: the task fails with the pip install command to run.
ANY_LLM_PACKAGE = "any-llm-sdk"
MIN_ANY_LLM = (1, 55)  # as in ai-requirements.txt
ANY_LLM_REQUIREMENT = f"{ANY_LLM_PACKAGE}>={'.'.join(map(str, MIN_ANY_LLM))}"

# the settings --prompt-executor can set after an api: provider, as key=value
EXECUTOR_SETTINGS = ("model", "api_base")

Effort = Literal["low", "medium", "high", "xhigh", "max"]
EFFORTS: Tuple[Effort, ...] = ("low", "medium", "high", "xhigh", "max")

DEFAULT_MAX_TOKENS = 16000

# any-llm-sdk and its dependency openresponses-types need it
MIN_PYTHON = (3, 11)


def python_too_old() -> bool:
    return sys.version_info < MIN_PYTHON


def is_api_provider(name: str) -> bool:
    return name.startswith(API_PREFIX)


def _string(name: str, value: Mapping[str, JsonValue], key: str) -> Optional[str]:
    item = value.get(key)
    if item is None or isinstance(item, str):
        return item
    raise ValueError(f"{name}'s {key} setting must be a string")


def to_api_settings(name: str, value: JsonValue) -> ApiSettings:
    """Check an ``api:`` provider's settings map and return it typed."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(
            f"the providers entry for {name} must be a map of settings, not a {type(value).__name__}"
        )
    unknown = set(value) - {"model", "api_base", "client_args", "packages"}
    if unknown:
        raise ValueError(f"unknown settings for {name}: {', '.join(sorted(unknown))}")
    settings: ApiSettings = {}
    model = _string(name, value, "model")
    if model:
        settings["model"] = model
    api_base = _string(name, value, "api_base")
    if api_base:
        settings["api_base"] = api_base
    client_args = value.get("client_args")
    if client_args is not None:
        if not isinstance(client_args, dict):
            raise ValueError(f"{name}'s client_args setting must be a map")
        settings["client_args"] = client_args
    packages = value.get("packages")
    if packages is not None:
        if not isinstance(packages, list) or not all(
            isinstance(p, str) for p in packages
        ):
            raise ValueError(f"{name}'s packages setting must be a list of strings")
        settings["packages"] = [str(p) for p in packages]
    return settings


def executor_settings(name: str, words: List[str]) -> Dict[str, str]:
    """Parse the ``key=value`` words after an ``api:`` provider in ``--prompt-executor``."""
    settings: Dict[str, str] = {}
    for word in words:
        key, sep, value = word.partition("=")
        if not sep or key not in EXECUTOR_SETTINGS:
            raise ValueError(
                f"expected key=value settings after {name}, with a key in {', '.join(EXECUTOR_SETTINGS)}, got {word!r}"
            )
        settings[key] = value
    return settings


def packages_for(name: str, operator: Optional[ApiSettings]) -> List[str]:
    """The Python packages an ``api:`` provider needs besides any-llm-sdk: its built-in list, else its ``ai.providers`` entry's."""
    if name in DEFAULT_API_PROVIDERS:
        return DEFAULT_API_PROVIDERS[name].get("packages", [])
    return operator.get("packages", []) if operator else []


def any_llm_installed() -> bool:
    """Whether any-llm is installed, and new enough."""
    if "any_llm" not in sys.modules:
        importlib.invalidate_caches()
        if importlib.util.find_spec("any_llm") is None:
            return False
    try:
        installed = importlib.metadata.version(ANY_LLM_PACKAGE)
    except importlib.metadata.PackageNotFoundError:
        return True  # not installed as a package, so its version isn't known
    numbers = re.match(r"(\d+)\.(\d+)", installed)
    return not numbers or (int(numbers[1]), int(numbers[2])) >= MIN_ANY_LLM


def _forget_provider_modules(provider: str) -> None:
    # any-llm records a provider's import error when it first imports the module
    importlib.invalidate_caches()
    module = f"any_llm.providers.{provider}"
    for loaded in list(sys.modules):
        if loaded == module or loaded.startswith(module + "."):
            del sys.modules[loaded]


def provider_class(name: str) -> Optional[Type["AnyLLM"]]:
    """any-llm's class for an ``api:`` provider, None if its packages are missing, or ValueError if it has none."""
    provider = name[len(API_PREFIX) :]
    for retry in (False, True):
        if retry:
            _forget_provider_modules(provider)
        try:
            from any_llm import AnyLLM, AnyLLMError
        except ImportError:
            continue
        try:
            cls = AnyLLM.get_provider_class(provider)
        except ImportError:
            continue
        except AnyLLMError as err:
            raise ValueError(str(err))
        if cls.MISSING_PACKAGES_ERROR is None:
            return cls
    return None


@contextmanager
def _os_environ_like(names: List[str], environ: Mapping[str, str]) -> Iterator[None]:
    """Set each of ``names`` in ``os.environ`` as in ``environ`` until the block exits."""
    saved = {name: os.environ.get(name) for name in names}
    try:
        for name in names:
            if name in environ:
                os.environ[name] = environ[name]
            else:
                os.environ.pop(name, None)
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _needs_key(cls: Type["AnyLLM"]) -> Optional[str]:
    key_name = cls.ENV_API_KEY_NAME
    return key_name if key_name and key_name != "None" else None


class ApiStatus(TypedDict):
    reason: Optional[str]
    "Why the provider can't run, or None if it can."
    missing_packages: List[str]
    "The Python packages it needs that aren't installed, as pip install arguments."
    pip_command: Optional[str]
    "The command that installs them."
    key_variable: Optional[str]
    "The variable its key is read from, if it needs one and its package says which."
    key_set: bool


def api_status(name: str, packages: List[str], environ: Mapping[str, str]) -> ApiStatus:
    """Whether an ``api:`` provider can run in ``environ``, and what it needs."""
    status = ApiStatus(
        reason=None, missing_packages=[], pip_command=None, key_variable=None, key_set=False
    )
    if python_too_old():
        version = ".".join(str(part) for part in sys.version_info[:2])
        minimum = ".".join(str(part) for part in MIN_PYTHON)
        status["reason"] = (
            f"{name} needs Python {minimum} or later, but Unfurl is running on Python {version}"
        )
        return status
    if not any_llm_installed():
        missing = [ANY_LLM_REQUIREMENT] + packages
    else:
        try:
            cls = provider_class(name)
        except ValueError as err:
            status["reason"] = f"{name}: {err}"
            return status
        if cls is None:
            missing = packages or [f"{ANY_LLM_PACKAGE}[{name[len(API_PREFIX) :]}]"]
        else:
            missing = []
            key_name = _needs_key(cls)
            status["key_variable"] = key_name
            status["key_set"] = bool(key_name and environ.get(key_name))
            if key_name and not status["key_set"]:
                status["reason"] = f"{name} needs {key_name} set in the environment"
    if missing:
        status["missing_packages"] = missing
        install = "pip install " + " ".join(f"'{p}'" for p in missing)
        status["pip_command"] = install
        status["reason"] = f"{name} needs Python packages that aren't installed: run {install}"
    return status


def unavailable_reason(
    name: str, packages: List[str], environ: Mapping[str, str]
) -> Optional[str]:
    """Why an ``api:`` provider can't run in ``environ``, or None if it can."""
    return api_status(name, packages, environ)["reason"]


def merge_settings(
    name: str, executor: Dict[str, str], operator: ApiSettings
) -> ApiSettings:
    """The settings for a call to ``name``: the ``--prompt-executor`` settings, its ``ai.providers`` entry, then the built-in entry."""
    settings: ApiSettings = {**DEFAULT_API_PROVIDERS.get(name, {}), **operator}
    if executor.get("model"):
        settings["model"] = executor["model"]
    if executor.get("api_base"):
        settings["api_base"] = executor["api_base"]
    return settings


# an environment's ai settings

ResponseFormat = Literal["envelope", "last_message", "json"]
RESPONSE_FORMATS: Tuple[ResponseFormat, ...] = ("envelope", "last_message", "json")


class CliSettings(TypedDict, total=False):
    command: Union[str, List[str]]
    extra_flags: List[str]
    response_format: ResponseFormat


class AiSettings(TypedDict, total=False):
    executor: Union[str, List[str]]
    max_access: AccessLevel
    api_providers: Dict[str, ApiSettings]
    cli_providers: Dict[str, CliSettings]


class PromptExecutor(NamedTuple):
    """How a job runs its prompts."""

    caller: bool
    providers: Optional[List[str]]
    "The providers to try for a prompt that names none, or None for the built-in order."
    arguments: Optional[Tuple[str, List[str]]]
    "A provider and the arguments to pass whenever it runs."


def known_providers(settings: "AiSettings") -> List[str]:
    """The agent CLIs a prompt can name: the built-in ones and those ``ai.providers`` gives a command."""
    return list(PROVIDERS) + [
        name
        for name, cli in settings.get("cli_providers", {}).items()
        if "command" in cli and name not in PROVIDERS
    ]


def check_executor(value: str, known: Optional[Collection[str]] = None) -> None:
    """Raise ValueError unless ``value`` is "agent", "caller", or a provider and its arguments.

    Without ``known``, the agent CLIs a project can define, any name passes.
    """
    executor = parse_executor(value)
    if not executor:
        return
    name, words = executor
    if is_api_provider(name) and name != API_PREFIX:
        executor_settings(name, words)
    elif name == API_PREFIX or (known is not None and name not in known):
        names = known if known is not None else PROVIDERS
        raise ValueError(
            f'expected "agent", "caller", one of {", ".join(names)} followed by its arguments,'
            f" or an api: provider like api:anthropic, got {value!r}"
        )


def _ai_schema() -> Dict[str, JsonValue]:
    path = os.path.join(os.path.dirname(__file__), "..", "manifest-schema.json")
    with open(path) as f:
        schema = json.load(f)
    ai: Dict[str, JsonValue] = schema["definitions"]["environment"]["properties"]["ai"]
    return ai


def _strings(value: JsonValue) -> List[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _access_level(value: JsonValue) -> Optional[AccessLevel]:
    for level in ACCESS_LEVELS:
        if level == value:
            return level
    return None


def _response_format(value: JsonValue) -> Optional[ResponseFormat]:
    for response_format in RESPONSE_FORMATS:
        if response_format == value:
            return response_format
    return None


def _cli_settings(value: Mapping[str, JsonValue]) -> CliSettings:
    settings: CliSettings = {}
    command = value.get("command")
    if isinstance(command, str):
        settings["command"] = command
    elif isinstance(command, list):
        settings["command"] = _strings(command)
    if "extra_flags" in value:
        settings["extra_flags"] = _strings(value["extra_flags"])
    response_format = _response_format(value.get("response_format"))
    if response_format:
        settings["response_format"] = response_format
    return settings


def ai_settings(value: JsonValue) -> AiSettings:
    """Check an environment's ``ai`` section and return it typed; raise ValueError if it's invalid."""
    if value is None:
        return {}
    errors = find_schema_errors(value, _ai_schema())
    if errors:
        raise ValueError(errors[0])
    if not isinstance(value, dict):
        raise ValueError("the ai section must be a map")
    settings: AiSettings = {}
    api_providers: Dict[str, ApiSettings] = {}
    cli_providers: Dict[str, CliSettings] = {}
    providers = value.get("providers")
    if not isinstance(providers, dict):
        providers = {}
    for name, entry in providers.items():
        if is_api_provider(name):
            api_providers[name] = to_api_settings(name, entry)
        elif isinstance(entry, dict):
            cli_providers[name] = _cli_settings(entry)
    if api_providers:
        settings["api_providers"] = api_providers
    if cli_providers:
        settings["cli_providers"] = cli_providers
    known = known_providers(settings)
    executor = value.get("executor")
    if isinstance(executor, str):
        check_executor(executor, known)
        settings["executor"] = executor
    elif isinstance(executor, list):
        names = _strings(executor)
        for name in names:
            if name in ("agent", "caller") or (
                name not in known and not (is_api_provider(name) and name != API_PREFIX)
            ):
                raise ValueError(
                    f"ai.executor lists {name!r}: a list names providers, like {', '.join(known)} or api:anthropic"
                )
        settings["executor"] = names
    max_access = _access_level(value.get("max_access"))
    if max_access:
        settings["max_access"] = max_access
    return settings


EXECUTOR_OPTION = "--prompt-executor or UNFURL_PROMPT_EXECUTOR"
EXECUTOR_SETTING = "ai.executor"


def choose_executor(
    user_value: Optional[str], settings: AiSettings
) -> Tuple[Union[str, List[str]], str]:
    """The executor that applies and where it came from: the user's value, ``ai.executor``, or "agent"."""
    if user_value:
        return user_value, EXECUTOR_OPTION
    if "executor" in settings:
        return settings["executor"], EXECUTOR_SETTING
    return "agent", "default"


def prompt_executor(value: Union[str, List[str]]) -> PromptExecutor:
    """How to run prompts, from a ``--prompt-executor`` value or an ``ai.executor`` setting."""
    if isinstance(value, list):
        return PromptExecutor(False, value, None)
    if value == "caller":
        return PromptExecutor(True, None, None)
    executor = parse_executor(value)
    if executor is None:
        return PromptExecutor(False, None, None)
    return PromptExecutor(False, [executor[0]], executor)


def lowest_access(
    variable: Optional[str], setting: Optional[AccessLevel]
) -> Tuple[Optional[str], str]:
    """The lower of the UNFURL_PROMPT_MAX_ACCESS value and ``ai.max_access``, and which one it came from.

    An unknown ``variable`` wins, so the task that applies it reports the error.
    """
    if not setting or (
        variable
        and (
            variable not in ACCESS_LEVELS
            or ACCESS_LEVELS.index(variable) <= ACCESS_LEVELS.index(setting)
        )
    ):
        return variable, CAP_VARIABLE
    return setting, CAP_SETTING


_TYPE_KEYS = ("type", "anyOf", "oneOf", "allOf", "const", "enum")


def _is_map(schema: Mapping[str, JsonValue]) -> bool:
    return schema.get("type") == "object" and schema.get("additionalProperties", True) is not False


def _is_untyped(schema: Mapping[str, JsonValue]) -> bool:
    return not any(key in schema for key in _TYPE_KEYS)


def _entry_schema(schema: Mapping[str, JsonValue]) -> Dict[str, JsonValue]:
    entry = schema.get("additionalProperties")
    return entry if isinstance(entry, dict) else {}


def to_api_schema(schema: Dict[str, JsonValue]) -> Dict[str, JsonValue]:
    """``schema`` as structured outputs accept it: a map as a list of key/value pairs, an untyped value as JSON text."""
    description = schema.get("description")
    if _is_untyped(schema):
        converted: Dict[str, JsonValue] = {"type": "string"}
        text = "JSON text of the value"
        converted["description"] = f"{description} ({text})" if description else text
        return converted
    if _is_map(schema):
        pair: Dict[str, JsonValue] = {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "value": to_api_schema(_entry_schema(schema)),
            },
            "required": ["key", "value"],
            "additionalProperties": False,
        }
        converted = {"type": "array", "items": pair}
        if description:
            converted["description"] = description
        return converted
    converted = dict(schema)
    properties = schema.get("properties")
    if isinstance(properties, dict):
        converted["properties"] = {
            name: to_api_schema(sub) if isinstance(sub, dict) else sub
            for name, sub in properties.items()
        }
    items = schema.get("items")
    if isinstance(items, dict):
        converted["items"] = to_api_schema(items)
    return converted


def from_api_value(
    value: JsonValue, schema: Mapping[str, JsonValue], path: str = "outputs"
) -> JsonValue:
    """Undo ``to_api_schema()`` on a value that matches its result, or raise ValueError for a repeated map key."""
    if _is_untyped(schema):
        if isinstance(value, str):
            try:
                decoded: JsonValue = json.loads(value)
                return decoded
            except json.JSONDecodeError:
                return value
        return value
    if _is_map(schema):
        if not isinstance(value, list):
            return value
        entry = _entry_schema(schema)
        result: Dict[str, JsonValue] = {}
        for pair in value:
            if isinstance(pair, dict) and isinstance(pair.get("key"), str):
                key = str(pair["key"])
                if key in result:
                    raise ValueError(f"the reply repeats the key {key!r} in {path}")
                result[key] = from_api_value(pair.get("value"), entry, f"{path}.{key}")
        return result
    properties = schema.get("properties")
    if isinstance(properties, dict) and isinstance(value, dict):
        converted: Dict[str, JsonValue] = {}
        for name, item in value.items():
            sub = properties.get(name)
            converted[name] = (
                from_api_value(item, sub, f"{path}.{name}") if isinstance(sub, dict) else item
            )
        return converted
    items = schema.get("items")
    if isinstance(items, dict) and isinstance(value, list):
        return [from_api_value(item, items, f"{path}[{i}]") for i, item in enumerate(value)]
    return value


def supports_timeout(name: str) -> bool:
    """Whether an ``api:`` provider can limit how long one request takes."""
    try:
        cls = provider_class(name)
    except ValueError:
        return False
    return cls is not None and cls.TIMEOUT_SUPPORT != "unsupported"


def _is_timeout(err: BaseException) -> bool:
    # the provider SDKs' timeout errors (APITimeoutError, httpx's TimeoutException...)
    # share no base class, so look for one in the exception and its causes
    seen: List[BaseException] = []
    current: Optional[BaseException] = err
    while current is not None and current not in seen:
        if isinstance(current, TimeoutError) or any(
            "Timeout" in klass.__name__ for klass in type(current).__mro__
        ):
            return True
        seen.append(current)
        current = current.__cause__ or current.__context__
    return False


class Completion(NamedTuple):
    text: str
    usage: Usage


class CompletionError(ValueError):
    """The API call failed or its reply can't be used; ``usage`` is what the reply reports it used."""

    def __init__(self, message: str, usage: Usage):
        super().__init__(message)
        self.usage = usage


def complete(
    name: str,
    settings: ApiSettings,
    messages: List[Dict[str, str]],
    response_schema: Optional[Dict[str, JsonValue]],
    effort: Optional[Effort],
    max_tokens: int,
    environ: Mapping[str, str],
    timeout: Optional[float] = None,
) -> Completion:
    """Send ``messages`` to the provider's API and return the reply's text and usage, or raise ValueError."""
    cls = provider_class(name)
    if cls is None:
        raise ValueError(unavailable_reason(name, settings.get("packages", []), environ))
    model = settings.get("model")
    if not model:
        raise ValueError(
            f"{name} has no model: set model in its entry in the environment's ai.providers, or with --prompt-executor"
        )
    import any_llm
    from any_llm.types.completion import ChatCompletion

    key_name = _needs_key(cls)
    base_name = cls.ENV_API_BASE_NAME
    api_base = settings.get("api_base") or (environ.get(base_name) if base_name else None)
    try:
        # the provider's SDK reads its base URL from os.environ when api_base is unset
        with _os_environ_like([base_name] if base_name else [], environ):
            response = any_llm.completion(
                provider=name[len(API_PREFIX) :],
                model=model,
                messages=[dict(message) for message in messages],
                response_format=(
                    {
                        "type": "json_schema",
                        "json_schema": {"name": "reply", "schema": response_schema},
                    }
                    if response_schema
                    else None
                ),
                reasoning_effort=effort or "auto",
                max_tokens=max_tokens,
                api_key=environ.get(key_name) if key_name else None,
                api_base=api_base or None,
                client_args=settings.get("client_args"),
                timeout=timeout,
            )
    except Exception as err:
        if timeout and _is_timeout(err):
            raise ValueError(f"the {name} API call timed out after {timeout:g} seconds")
        raise ValueError(f"the {name} API call failed: {err}")
    if not isinstance(response, ChatCompletion) or not response.choices:
        raise ValueError(f"the {name} API returned no reply")
    usage: Usage = {}
    if response.usage:
        # prompt_tokens includes the tokens read from the prompt cache
        details = response.usage.prompt_tokens_details
        cached = details.cached_tokens if details else None
        usage["input_tokens"] = response.usage.prompt_tokens - (cached or 0)
        if cached is not None:
            usage["cached_input_tokens"] = cached
        usage["output_tokens"] = response.usage.completion_tokens
    choice = response.choices[0]
    if choice.finish_reason == "content_filter" or choice.message.refusal:
        detail = choice.message.refusal or choice.message.content or ""
        raise CompletionError(
            f"the model refused to answer: {detail}".rstrip(": "), usage
        )
    if choice.finish_reason == "length":
        raise CompletionError(
            f"the reply was cut off at max_tokens ({max_tokens}); raise max_tokens or lower effort",
            usage,
        )
    return Completion(choice.message.content or "", usage)


set_eval_func("prompt_outputs", lambda arg, ctx: parse_outputs(ctx))
