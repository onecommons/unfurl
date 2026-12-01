# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""A PromptArtifact operation's contract and providers: the JSON Schema an agent is
asked to satisfy, reading its response as the operation's outputs, each agent CLI's
flags, and calling a model's API through any-llm-sdk for an ``api:`` provider.

any-llm is imported only when an ``api:`` provider is used. This lives outside the
DSL template module because the DSL loader runs that module without file access.
"""

import importlib
import importlib.util
import json
import os
import shlex
import sys
from contextlib import contextmanager
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Iterator,
    List,
    Literal,
    Mapping,
    Optional,
    Tuple,
    Type,
    Union,
)

from toscaparser.elements.datatype import DataType
from toscaparser.elements.entity_type import Namespace
from typing_extensions import TypedDict

from ..eval import RefContext, set_eval_func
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


def outputs_jsonschema(output_defs: Dict[str, Any]) -> Optional[Dict[str, Any]]:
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


def parse_object(text: str, source: str) -> Dict[str, Any]:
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
            outputs = parse_object(f.read(), "last message")
    else:
        stdout = ctx.resolve_reference("stdout")
        if not isinstance(stdout, str):
            raise ValueError("the provider's output wasn't text")
        if response_format == "envelope":
            outputs = _parse_envelope(stdout)
        else:
            outputs = parse_object(stdout, "output")
    return outputs_from_reply(outputs, implementation.attributes["outputs_schema_json"])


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

# files in the task's folder that a CLI's command template can name
RESPONSE_SCHEMA_FILE = "response_schema.json"
LAST_MESSAGE_FILE = "last_message.txt"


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
    "claude": "{{ ['claude', '--print', '--output-format', 'json'] + (['--json-schema', implementation.response_schema_json] if implementation.response_schema_json else []) + (['--model', implementation.model] if implementation.model | default('') else []) + (implementation.access_flags['claude'] | list) + (implementation.effort_flags['claude'] | list) + (implementation.extra_args['claude'] | list) }}",
    "codex": "{{ ['codex', 'exec', '--output-last-message', implementation.last_message_file] + (['--output-schema', implementation.response_schema_file] if implementation.response_schema_file else []) + (['--model', implementation.model] if implementation.model | default('') else []) + (implementation.access_flags['codex'] | list) + (implementation.effort_flags['codex'] | list) + (implementation.extra_args['codex'] | list) + ['-'] }}",
    "agy": "{{ ['agy', '--print=' ~ implementation.input, '--output-format', 'json'] + (['--json-schema', implementation.response_schema_json] if implementation.response_schema_json else []) + (['--model', implementation.model] if implementation.model | default('') else []) + (implementation.access_flags['agy'] | list) + (implementation.effort_flags['agy'] | list) + (implementation.extra_args['agy'] | list) }}",
    **DEFAULT_API_PROVIDERS,
}

# every api: provider needs it; a provider's ``packages`` setting names what else it needs.
# Unfurl doesn't install them: the task fails with the pip install command to run.
ANY_LLM_PACKAGE = "any-llm-sdk"

# variables that set where an agent CLI sends its requests, with its key or login
BASE_URL_VARIABLES = ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "GOOGLE_GEMINI_BASE_URL")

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


def packages_for(name: str, entry: JsonValue) -> List[str]:
    """The Python packages an ``api:`` provider needs besides any-llm-sdk: its built-in list, else its entry's."""
    if name in DEFAULT_API_PROVIDERS:
        return DEFAULT_API_PROVIDERS[name].get("packages", [])
    return to_api_settings(name, entry).get("packages", [])


def any_llm_installed() -> bool:
    if "any_llm" in sys.modules:
        return True
    importlib.invalidate_caches()
    return importlib.util.find_spec("any_llm") is not None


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


def base_url_variable(name: str) -> Optional[str]:
    """The environment variable that sets an ``api:`` provider's base URL, if it has one."""
    try:
        cls = provider_class(name)
    except ValueError:
        return None
    return cls.ENV_API_BASE_NAME if cls else None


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


def unavailable_reason(
    name: str, packages: List[str], environ: Mapping[str, str]
) -> Optional[str]:
    """Why an ``api:`` provider can't run in ``environ``, or None if it can."""
    if python_too_old():
        version = ".".join(str(part) for part in sys.version_info[:2])
        minimum = ".".join(str(part) for part in MIN_PYTHON)
        return f"{name} needs Python {minimum} or later, but Unfurl is running on Python {version}"
    if not any_llm_installed():
        install = " ".join(f"'{p}'" for p in [ANY_LLM_PACKAGE] + packages)
        return f"{name} needs Python packages that aren't installed: run pip install {install}"
    try:
        cls = provider_class(name)
    except ValueError as err:
        return f"{name}: {err}"
    if cls is None:
        missing = packages or [f"{ANY_LLM_PACKAGE}[{name[len(API_PREFIX) :]}]"]
        install = " ".join(f"'{p}'" for p in missing)
        return f"{name} needs Python packages that aren't installed: run pip install {install}"
    key_name = _needs_key(cls)
    if key_name and not environ.get(key_name):
        return f"{name} needs {key_name} set in the environment"
    return None


def merge_settings(
    name: str,
    entry: JsonValue,
    artifact_model: Optional[str],
    executor: Dict[str, str],
    capped: bool,
) -> Tuple[ApiSettings, List[str]]:
    """The settings for a call to ``name``, and warnings about the settings a cap leaves out.

    ``entry`` is the provider's entry in a ``providers`` map the blueprint sets, or None.
    """
    builtin = DEFAULT_API_PROVIDERS.get(name, {})
    blueprint = to_api_settings(name, entry)
    # the model: executor, blueprint entry, artifact's model, then the built-in entry
    warnings: List[str] = []
    if capped:
        if blueprint:
            warnings.append(
                f"the {name} settings in providers are ignored because UNFURL_PROMPT_MAX_ACCESS is set"
            )
        if executor:
            warnings.append(
                "the --prompt-executor arguments are ignored because UNFURL_PROMPT_MAX_ACCESS is set"
            )
        blueprint = {}
        executor = {}
    settings: ApiSettings = {**builtin, **blueprint}
    model = (
        executor.get("model")
        or blueprint.get("model")
        or artifact_model
        or builtin.get("model")
    )
    if model:
        settings["model"] = model
    if executor.get("api_base"):
        settings["api_base"] = executor["api_base"]
    return settings, warnings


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


def complete(
    name: str,
    settings: ApiSettings,
    messages: List[Dict[str, str]],
    response_schema: Optional[Dict[str, JsonValue]],
    effort: Optional[Effort],
    max_tokens: int,
    environ: Mapping[str, str],
    timeout: Optional[float] = None,
) -> str:
    """Send ``messages`` to the provider's API and return the reply's text, or raise ValueError."""
    cls = provider_class(name)
    if cls is None:
        raise ValueError(unavailable_reason(name, settings.get("packages", []), environ))
    model = settings.get("model")
    if not model:
        raise ValueError(
            f"{name} has no model: set model in its providers entry or the model property"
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
    choice = response.choices[0]
    if choice.finish_reason == "content_filter" or choice.message.refusal:
        detail = choice.message.refusal or choice.message.content or ""
        raise ValueError(f"the model refused to answer: {detail}".rstrip(": "))
    if choice.finish_reason == "length":
        raise ValueError(
            f"the reply was cut off at max_tokens ({max_tokens}); raise max_tokens or lower effort"
        )
    return choice.message.content or ""


set_eval_func("prompt_outputs", lambda arg, ctx: parse_outputs(ctx))
