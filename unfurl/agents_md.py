# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""Write a project's AGENTS.md, and merge the permission rules for running Unfurl into an agent's settings."""

import json
import os
import re
from typing import Dict, List, Literal, Optional, Tuple

from typing_extensions import TypedDict

from .configurators.prompt_providers import JsonValue
from .util import UnfurlError

AGENTS_MD = "AGENTS.md"
TEMPLATE = "AGENTS.md.j2"
CLAUDE_MD = "CLAUDE.md"
PERMISSIONS_REFERENCE = os.path.join(
    os.path.dirname(__file__), "skills", "use-unfurl", "references", "permissions.md"
)

Client = Literal["claude", "agy", "codex"]
CLIENTS: Tuple[Client, ...] = ("claude", "agy", "codex")
# each client's section heading in the permissions reference
_HEADINGS: Dict[Client, str] = {
    "claude": "Claude Code",
    "agy": "Antigravity CLI",
    "codex": "Codex",
}

class Block(TypedDict):
    language: str
    text: str


class PermissionFile(TypedDict):
    path: str
    status: Literal["created", "updated", "unchanged", "add by hand"]
    added: List[str]
    "The rules and settings added."
    text: Optional[str]
    "The text to add by hand, if the command didn't write the file."


class PermissionsReport(TypedDict):
    client: str
    files: List[PermissionFile]
    notes: List[str]


class AgentsMdReport(TypedDict):
    path: str
    status: Literal["written", "overwritten", "exists"]
    text: str
    warnings: List[str]
    permissions: Optional[PermissionsReport]


def template_vars(projectdir: str) -> Dict[str, bool]:
    """What the AGENTS.md template mentions, from what the project directory holds."""

    def exists(name: str) -> bool:
        return os.path.exists(os.path.join(projectdir, name))

    return dict(
        ensemble_template=exists("ensemble-template.yaml"),
        service_template=exists("service_template.py"),
        has_local=exists("local"),
        has_secrets=exists("secrets"),
    )


def render(projectdir: str, skeleton: Optional[str] = None) -> str:
    """The AGENTS.md text for the project in ``projectdir``, from ``skeleton``'s template or the default one."""
    from .init import write_template

    text = write_template(None, AGENTS_MD, TEMPLATE, template_vars(projectdir), skeleton)
    return text if text.endswith("\n") else text + "\n"


def write_agents_md(projectdir: str, skeleton: Optional[str] = None) -> str:
    """Write AGENTS.md into ``projectdir`` unless it has one, and return its path."""
    path = os.path.join(projectdir, AGENTS_MD)
    if os.path.exists(path):
        return path
    with open(path, "w") as f:
        f.write(render(projectdir, skeleton))
    return path


def claude_md_warning(projectdir: str) -> Optional[str]:
    """A warning if the project's CLAUDE.md doesn't import AGENTS.md, since Claude Code then reads only CLAUDE.md."""
    path = os.path.join(projectdir, CLAUDE_MD)
    if not os.path.isfile(path):
        return None
    with open(path) as f:
        if re.search(r"(^|\s)@AGENTS\.md\b", f.read()):
            return None
    return (
        "This project has a CLAUDE.md that doesn't import AGENTS.md, so Claude Code reads only CLAUDE.md."
        " Add a line with @AGENTS.md to CLAUDE.md."
    )


def agents_md(projectdir: str, force: bool = False) -> AgentsMdReport:
    """Write the project's AGENTS.md unless it has one; with ``force``, replace it."""
    path = os.path.join(projectdir, AGENTS_MD)
    text = render(projectdir)
    exists = os.path.exists(path)
    if exists and not force:
        status: Literal["written", "overwritten", "exists"] = "exists"
    else:
        with open(path, "w") as f:
            f.write(text)
        status = "overwritten" if exists else "written"
    warning = claude_md_warning(projectdir)
    return AgentsMdReport(
        path=path, status=status, text=text, warnings=[warning] if warning else [], permissions=None
    )


def reference_section(client: Client) -> Tuple[str, List[Block]]:
    """The client's section of the permissions reference, and its fenced blocks."""
    with open(PERMISSIONS_REFERENCE) as f:
        reference = f.read()
    sections = re.split(r"^## ", reference, flags=re.MULTILINE)
    heading = _HEADINGS[client]
    for section in sections:
        if section.startswith(heading):
            blocks = [
                Block(language=match.group(1), text=match.group(2))
                for match in re.finditer(r"^```(\w*)\n(.*?)^```", section, re.MULTILINE | re.DOTALL)
            ]
            return section, blocks
    raise UnfurlError(f"{PERMISSIONS_REFERENCE} has no section for {heading}")


def claude_rules() -> Dict[str, JsonValue]:
    """The Claude Code settings from the permissions reference."""
    _, blocks = reference_section("claude")
    for block in blocks:
        if block["language"] == "json":
            rules = json.loads(block["text"])
            if not isinstance(rules, dict) or not isinstance(rules.get("permissions"), dict):
                raise UnfurlError(f"the Claude Code settings in {PERMISSIONS_REFERENCE} have no permissions")
            return rules
    raise UnfurlError(f"{PERMISSIONS_REFERENCE} has no Claude Code settings")


def merge_claude_settings(
    settings: Dict[str, JsonValue], rules: Dict[str, JsonValue]
) -> List[str]:
    """Add ``rules``'s permissions and env to ``settings``, keeping everything there; return what was added."""
    added: List[str] = []
    permissions = settings.setdefault("permissions", {})
    wanted = rules.get("permissions")
    if not isinstance(permissions, dict) or not isinstance(wanted, dict):
        raise UnfurlError("permissions must be a map")
    for kind, entries in wanted.items():
        current = permissions.setdefault(kind, [])
        if not isinstance(current, list) or not isinstance(entries, list):
            raise UnfurlError(f"permissions.{kind} must be a list")
        for entry in entries:
            if entry not in current:
                current.append(entry)
                added.append(f"{kind}: {entry}")
    env = rules.get("env")
    if isinstance(env, dict):
        current_env = settings.setdefault("env", {})
        if not isinstance(current_env, dict):
            raise UnfurlError("env must be a map")
        for name, value in env.items():
            if name not in current_env:
                current_env[name] = value
                added.append(f"env: {name}={value}")
    return added


def _claude_settings_path(projectdir: str) -> str:
    return os.path.join(projectdir, ".claude", "settings.json")


def _claude_settings(path: str) -> Dict[str, JsonValue]:
    """The settings in ``path``, or {} if it doesn't exist; raise UnfurlError if it isn't a JSON object."""
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        try:
            loaded = json.load(f)
        except json.JSONDecodeError as err:
            raise UnfurlError(f"{path} isn't valid JSON: {err}")
    if not isinstance(loaded, dict):
        raise UnfurlError(f"{path} isn't a JSON object")
    return loaded


def check_permissions(projectdir: str, client: Client) -> None:
    """Raise UnfurlError if ``client``'s settings can't be merged into, before anything is written."""
    if client == "claude":
        _claude_settings(_claude_settings_path(projectdir))
        claude_rules()


def _claude(projectdir: str) -> PermissionsReport:
    path = _claude_settings_path(projectdir)
    created = not os.path.exists(path)
    settings = _claude_settings(path)
    added = merge_claude_settings(settings, claude_rules())
    if added:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(settings, f, indent=2)
            f.write("\n")
    notes = []
    if any(item.startswith("env: UNFURL_PROMPT_EXECUTOR=") for item in added):
        notes.append(
            "Added UNFURL_PROMPT_EXECUTOR=caller to env: Claude Code sets it for each command it runs,"
            " so prompt operations hand their prompts back to it as steps."
        )
    status: Literal["created", "updated", "unchanged", "add by hand"] = (
        "created" if created else "updated" if added else "unchanged"
    )
    return PermissionsReport(
        client="claude",
        files=[PermissionFile(path=path, status=status, added=added, text=None)],
        notes=notes,
    )


def _agy() -> PermissionsReport:
    section, blocks = reference_section("agy")
    match = re.search(r"Add to `([^`]+)`", section)
    path = match.group(1) if match else "the Antigravity CLI settings file"
    text = "\n".join(block["text"] for block in blocks if block["language"] == "json")
    return PermissionsReport(
        client="agy",
        files=[PermissionFile(path=path, status="add by hand", added=[], text=text)],
        notes=[
            f"{path} is in your home directory, so Unfurl doesn't edit it. Add these rules to it yourself."
        ],
    )


def _add_text(path: str, text: str, present: str) -> PermissionFile:
    """Create ``path`` with ``text``, append it if ``present`` isn't in the file, or leave the file alone."""
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        return PermissionFile(path=path, status="created", added=[text.strip()], text=None)
    with open(path) as f:
        current = f.read()
    if present in current:
        return PermissionFile(path=path, status="unchanged", added=[], text=None)
    with open(path, "a") as f:
        f.write(("\n" if current and not current.endswith("\n") else "") + "\n" + text)
    return PermissionFile(path=path, status="updated", added=[text.strip()], text=None)


def _codex(projectdir: str) -> PermissionsReport:
    _, blocks = reference_section("codex")
    files: List[PermissionFile] = []
    notes: List[str] = []
    for block in blocks:
        if block["language"] == "toml":
            path = os.path.join(projectdir, ".codex", "config.toml")
            if os.path.exists(path):
                with open(path) as f:
                    current = f.read()
                if "UNFURL_PROMPT_EXECUTOR" not in current and "shell_environment_policy" in current:
                    # the file sets that table somehow (a header, a dotted key or an inline table),
                    # so appending the reference's table could define it twice
                    files.append(
                        PermissionFile(path=path, status="add by hand", added=[], text=block["text"])
                    )
                    continue
            files.append(_add_text(path, block["text"], "UNFURL_PROMPT_EXECUTOR"))
        elif block["language"] == "python":
            path = os.path.join(projectdir, ".codex", "rules", "unfurl.rules")
            files.append(_add_text(path, block["text"], block["text"].strip()))
    notes.append("Codex reads these project files only if you trust the project. Restart Codex after changing its rules.")
    return PermissionsReport(client="codex", files=files, notes=notes)


def add_permissions(projectdir: str, client: Client) -> PermissionsReport:
    """Merge the rules for running Unfurl into ``client``'s project settings, or say where to add them by hand."""
    if client == "claude":
        return _claude(projectdir)
    if client == "agy":
        return _agy()
    return _codex(projectdir)


def client(value: str) -> Client:
    """``value`` as a Client, or raise UnfurlError."""
    for name in CLIENTS:
        if name == value:
            return name
    raise UnfurlError(f"unknown client {value!r}: expected one of {', '.join(CLIENTS)}")


def _shown(path: str) -> str:
    return os.path.relpath(path)


def format_report(report: AgentsMdReport) -> str:
    """``report`` as text for a terminal."""
    lines: List[str] = []
    if report["status"] == "exists":
        lines += [
            f"{_shown(report['path'])} already exists, so it wasn't changed. Merge in what you want from this, or use --force to replace it:",
            "",
            report["text"],
        ]
    else:
        lines.append(f"Wrote {_shown(report['path'])}.")
    lines += [f"Warning: {warning}" for warning in report["warnings"]]
    permissions = report["permissions"]
    if permissions:
        for item in permissions["files"]:
            if item["status"] == "add by hand":
                lines += [f"Add this to {item['path']}:", item["text"] or ""]
            elif item["status"] == "unchanged":
                lines.append(f"{_shown(item['path'])} already has the rules.")
            else:
                lines.append(f"{item['status'].capitalize()} {_shown(item['path'])}, adding:")
                lines += [f"  {line}" for added in item["added"] for line in added.splitlines()]
        lines += permissions["notes"]
    return "\n".join(lines)
