# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""Set up an AI provider for a project: write its settings to the project's ``ai`` section and install its Python packages."""

import copy
import os
import re
import subprocess
import sys
from typing import Dict, List, Literal, Mapping, NamedTuple, Optional, Tuple
from urllib.parse import urlsplit

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from ruamel.yaml.comments import CommentedMap
from typing_extensions import TypedDict

from ..localenv import LocalEnv, Project
from .providers import (
    PROVIDERS,
    JsonValue,
    ai_settings,
    api_status,
    is_api_provider,
    packages_for,
    python_too_old,
    to_api_settings,
)

ExecutorPlace = Literal["first", "only", "last"]
EXECUTOR_PLACES: Tuple[ExecutorPlace, ...] = ("first", "only", "last")


def executor_place(value: Optional[str]) -> Optional[ExecutorPlace]:
    """The --executor value as an ExecutorPlace, or None."""
    for place in EXECUTOR_PLACES:
        if place == value:
            return place
    return None

API_KEYS = ("model", "api_base", "client_args", "packages")
CLI_KEYS = ("command", "extra_flags", "response_format")

# a setting whose name says it holds a credential
_SECRET_NAME = re.compile(r"key|token|secret|password|credential|auth", re.IGNORECASE)

DEFAULT_ENVIRONMENT = "defaults"


class Installer(NamedTuple):
    """A command that installs Python packages, and the environment variables it needs."""

    name: Literal["pip", "pipenv"]
    argv: List[str]
    env: Dict[str, str]


class InstallReport(TypedDict):
    packages: List[str]
    installer: Optional[str]
    status: Literal["installed", "already installed", "skipped", "dry run", "failed", "none needed"]
    error: Optional[str]


class SetReport(TypedDict):
    provider: str
    file: str
    environment: str
    settings: Dict[str, JsonValue]
    "The provider's entry in that file after the change."
    executor: Optional[List[str]]
    "The ai.executor list written there, or None if it wasn't changed."
    dryrun: bool
    saved: bool
    install: InstallReport
    warnings: List[str]


class SetupError(ValueError):
    """Raised when the settings can't be written; nothing has changed."""


def python_installer(environ: Mapping[str, str], python: str, prefix: str) -> Installer:
    """pipenv with the Pipfile beside the active virtual environment, if it has one, else pip with ``python``.

    ``prefix`` is the running Python's ``sys.prefix``: a virtual environment that isn't it isn't the one to install into.
    """
    venv = environ.get("VIRTUAL_ENV")
    if venv and os.path.realpath(venv) == os.path.realpath(prefix):
        pipfile = os.path.join(os.path.dirname(venv), "Pipfile")
        if os.path.isfile(pipfile):
            return Installer("pipenv", ["pipenv", "--bare", "install"], {"PIPENV_PIPFILE": pipfile})
    return Installer("pip", [python, "-m", "pip", "install"], {})


def run_installer(installer: Installer, packages: List[str]) -> None:
    """Install ``packages``, or raise SetupError with the installer's error output."""
    result = subprocess.run(
        installer.argv + packages,
        env=dict(os.environ, **installer.env),
        capture_output=True,
        text=True,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        if detail and detail[-1].endswith("No module named pip"):
            raise SetupError(
                "Unfurl's Python environment has no pip."
                " Reinstall Unfurl with its ai extra, for example: uv tool install 'unfurl[ai]'"
            )
        raise SetupError(
            f"{installer.name} install failed with exit code {result.returncode}"
            + (f": {detail[-1]}" if detail else "")
        )


# settings that hold a list or a map, written as YAML on the command line
_STRUCTURED = ("extra_flags", "packages", "client_args")


def _value(key: str, text: str) -> JsonValue:
    """The value of a KEY=VALUE word: YAML for a list or map setting (or a command list), else the text itself."""
    if key not in _STRUCTURED and not (key == "command" and text.lstrip().startswith("[")):
        return text
    try:
        value: JsonValue = YAML(typ="safe").load(text)
    except YAMLError as err:
        problem = getattr(err, "problem", None) or "it can't be parsed"
        raise SetupError(f"{key}'s value isn't valid YAML: {problem}")
    return text if value is None else value


def parse_settings(name: str, words: List[str]) -> Dict[str, JsonValue]:
    """The KEY=VALUE words for provider ``name`` as a map; raise SetupError for an unknown or secret setting."""
    allowed = API_KEYS if is_api_provider(name) else CLI_KEYS
    settings: Dict[str, JsonValue] = {}
    for word in words:
        key, sep, text = word.partition("=")
        if not sep:
            raise SetupError(f"expected KEY=VALUE, got {word!r}")
        if _SECRET_NAME.search(key):
            raise SetupError(
                f"{key} looks like a credential. Keep keys in the environment or the project's secrets, not in its settings"
            )
        if key not in allowed:
            raise SetupError(
                f"unknown setting {key!r} for {name}: expected one of {', '.join(allowed)}"
            )
        settings[key] = _value(key, text)
    _refuse_secrets(settings)
    return settings


def _refuse_secrets(settings: Mapping[str, JsonValue]) -> None:
    api_base = settings.get("api_base")
    if isinstance(api_base, str):
        parts = urlsplit(api_base)
        if parts.username or parts.password:
            raise SetupError(
                "api_base carries a user name or password. Keep credentials in the environment or the project's secrets, not in its settings"
            )
    found = _secret_key(settings.get("client_args"), "client_args")
    if found:
        raise SetupError(
            f"{found} looks like a credential. Keep keys in the environment or the project's secrets, not in its settings"
        )


def _secret_key(value: JsonValue, path: str) -> Optional[str]:
    """The path of the first key in ``value``'s maps, at any depth, whose name says it holds a credential."""
    if isinstance(value, dict):
        for key, item in value.items():
            if _SECRET_NAME.search(key):
                return f"{path}.{key}"
            found = _secret_key(item, f"{path}.{key}")
            if found:
                return found
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found = _secret_key(item, f"{path}[{index}]")
            if found:
                return found
    return None


def _child_map(parent: CommentedMap, key: str) -> CommentedMap:
    """``parent[key]``, made a map if it's missing or empty."""
    child = parent.get(key)
    if not isinstance(child, CommentedMap):
        child = CommentedMap()
        parent[key] = child
    return child


def _plain(value: JsonValue) -> JsonValue:
    """``value``, a YAML document's, as plain lists and dicts."""
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


def _executor(
    current: JsonValue, written: JsonValue, name: str, place: ExecutorPlace
) -> List[str]:
    """The new ai.executor list, starting from the file's list or else the effective order."""
    if place == "only":
        return [name]
    base = written if isinstance(written, list) else current
    if base is None or base == "agent":
        order = list(PROVIDERS)
    elif isinstance(base, list):
        order = [str(item) for item in base]
    else:
        raise SetupError(
            f"ai.executor is {base!r}, not a list of providers: edit it by hand, or use --executor only"
        )
    order = [item for item in order if item != name]
    return [name] + order if place == "first" else order + [name]


def _project(local_env: LocalEnv) -> Project:
    project = local_env.project or local_env.homeProject
    if not project:
        raise SetupError("there's no Unfurl project here")
    return project


def set_provider(
    local_env: LocalEnv,
    name: str,
    words: List[str],
    *,
    shared: bool = False,
    environment: Optional[str] = None,
    executor: Optional[ExecutorPlace] = None,
    install: bool = True,
    dryrun: bool = False,
) -> SetReport:
    """Write provider ``name``'s settings into the project's ``ai`` section and install its Python packages.

    Raises SetupError, before anything is written, if the settings are invalid.
    """
    api = is_api_provider(name)
    if api and python_too_old():
        reason = api_status(name, [], os.environ)["reason"]
        raise SetupError(reason or f"{name} needs a newer Python")
    settings = parse_settings(name, words)
    environment = environment or DEFAULT_ENVIRONMENT
    project = _project(local_env)
    config = project.localConfig
    key, document = config.find_config(not shared)
    if not shared and key is None:
        raise SetupError(
            "this project doesn't include a local/unfurl.yaml to write to: add one, or use --shared to write unfurl.yaml"
        )
    path = key or os.path.basename(config.config.path or "unfurl.yaml")
    if not isinstance(document, CommentedMap):
        raise SetupError(f"{path} isn't a map")
    ai_section = _child_map(_child_map(_child_map(document, "environments"), environment), "ai")
    entry = _child_map(_child_map(ai_section, "providers"), name)
    written = _plain(entry)
    proposed: Dict[str, JsonValue] = {**(written if isinstance(written, dict) else {}), **settings}

    effective = _plain(project.get_context(environment).get("ai")) or {}
    if not isinstance(effective, dict):
        effective = {}
    new_effective = copy.deepcopy(effective)
    providers = new_effective.get("providers")
    providers = dict(providers) if isinstance(providers, dict) else {}
    old = providers.get(name)
    providers[name] = {**old, **proposed} if isinstance(old, dict) else proposed
    new_effective["providers"] = providers
    new_executor: Optional[List[str]] = None
    if executor:
        new_executor = _executor(effective.get("executor"), _plain(ai_section.get("executor")), name, executor)
        new_effective["executor"] = list(new_executor)
    try:
        ai_settings(new_effective)
        if api:
            to_api_settings(name, proposed)
    except ValueError as err:
        raise SetupError(str(err))

    report = SetReport(
        provider=name,
        file=path,
        environment=environment,
        settings=proposed,
        executor=new_executor,
        dryrun=dryrun,
        saved=False,
        install=InstallReport(packages=[], installer=None, status="none needed", error=None),
        warnings=[],
    )
    if not dryrun:
        for setting, value in settings.items():
            entry[setting] = value
        if new_executor is not None:
            ai_section["executor"] = new_executor
        config.save_config(key, shared)
        report["saved"] = True
    if api:
        _install(report, name, proposed, install, dryrun)
    return report


def _install(
    report: SetReport, name: str, entry: Dict[str, JsonValue], install: bool, dryrun: bool
) -> None:
    operator = to_api_settings(name, entry)
    status = api_status(name, packages_for(name, operator), os.environ)
    packages = status["missing_packages"]
    result = report["install"]
    result["packages"] = packages
    if not packages:
        result["status"] = "already installed"
        return
    installer = python_installer(os.environ, sys.executable, sys.prefix)
    result["installer"] = installer.name
    if dryrun:
        result["status"] = "dry run"
    elif not install:
        result["status"] = "skipped"
    else:
        try:
            run_installer(installer, packages)
            result["status"] = "installed"
        except (SetupError, OSError) as err:
            result["status"] = "failed"
            result["error"] = str(err)


def format_set(report: SetReport) -> str:
    """``report`` as text for a terminal."""
    verb = "Would write" if report["dryrun"] else "Wrote"
    lines = [
        f"{verb} {report['provider']}'s settings to {report['file']}, in the {report['environment']} environment:"
    ]
    lines += [f"  {key}: {value}" for key, value in report["settings"].items()]
    if report["executor"] is not None:
        lines.append(f"  executor: {', '.join(report['executor'])}")
    install = report["install"]
    packages = " ".join(install["packages"])
    if install["status"] == "installed":
        lines.append(f"Installed {packages} with {install['installer']}.")
    elif install["status"] == "dry run":
        lines.append(f"Would install {packages} with {install['installer']}.")
    elif install["status"] == "skipped":
        lines.append(f"Didn't install {packages} (--no-install).")
    elif install["status"] == "already installed":
        lines.append("Its Python packages are already installed.")
    elif install["status"] == "failed":
        saved = "The settings were saved, but installing" if report["saved"] else "Installing"
        lines.append(f"{saved} {packages} failed: {install['error']}")
    lines += [f"Warning: {warning}" for warning in report["warnings"]]
    lines.append("Run `unfurl ai providers` to check the setup.")
    return "\n".join(lines)
