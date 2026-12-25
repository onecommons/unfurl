# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""Write what happens in a job to a file, one JSON object per line, for a person or an agent to follow."""

import json
import os
import shutil
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, Optional

from .logs import SensitiveFilter, getLogger

if TYPE_CHECKING:
    from .job import ConfigTask

logger = getLogger("unfurl")

MAX_OUTPUT = 500


class EventLog:
    """A file of events. A job goes on if it can't be written."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._failed = False
        self._write("", "w")

    def _write(self, text: str, mode: str) -> None:
        if self._failed:
            return
        try:
            directory = os.path.dirname(self.path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            # owner-only: redaction can miss secrets
            with open(self.path, mode, opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
                f.write(text)
        except OSError as err:
            self._failed = True
            logger.warning("Can't write the events file %s: %s", self.path, err)

    def move(self, path: str) -> None:
        """Write to ``path`` from now on, after the events so far."""
        if not self._failed:
            shutil.move(self.path, path)
            self.path = path

    def emit(self, event: str, job_id: str, **fields: Any) -> None:
        line: Dict[str, Any] = dict(
            event=event,
            time=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            job_id=job_id,
        )
        line.update(fields)
        self._write(json.dumps(line, default=str) + "\n", "a")


def _short_status(summary: Dict[str, Any]) -> Dict[str, Any]:
    return dict(
        name=summary["name"],
        type=summary["type"].partition("@")[0],  # without its namespace
        status=summary["status"],
    )


def status_tree(summary: Dict[str, Any], parent: str = "") -> Dict[str, Any]:
    """The nodes of a JSON status summary and what they connect to, in short."""
    tree = _short_status(summary)
    if summary["local_status"] not in ("", summary["status"]):
        tree["local_status"] = summary["local_status"]
    if summary.get("pending_steps"):
        tree["pending_steps"] = summary["pending_steps"]
    connections = [
        dict(_short_status(child), **({"target": target} if target else {}))
        for child in summary.get("children", [])
        if child["class"] == "RelationshipInstance"
        # the tree shows its parent; an environment's connection has no target
        and (target := child["target"]) != parent
    ]
    if connections:
        tree["connections"] = connections
    children = [
        status_tree(child, summary["name"])
        for child in summary.get("children", [])
        if child["class"] in ("NodeInstance", "TopologyInstance")
    ]
    if children:
        tree["children"] = children
    return tree


def failed_output(task: "ConfigTask") -> Optional[str]:
    """The end of what a failed command wrote to stderr, redacted."""
    result = task.result and task.result.result
    stderr = result.get("stderr") if isinstance(result, dict) else None
    if not isinstance(stderr, str) or not stderr.strip():
        return None
    # redact before cutting, so that a cut can't hide the start of a secret
    text = SensitiveFilter.sanitize_str(str(SensitiveFilter.redact(stderr))).strip()
    return text if len(text) <= MAX_OUTPUT else "... " + text[-MAX_OUTPUT:]
