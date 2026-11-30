# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""The configurator for :class:`PromptArtifact`.

In agent mode (``--prompt-executor agent``, the default) it runs the provider's
command like :class:`ShellConfigurator`. In caller mode it hands the prompt out as a
pending step, and applies the result reported for it with ``--step-result``.
"""

import json
from typing import Any, Dict, Optional, Union

from ..configurator import TaskView
from ..logs import is_sensitive
from ..util import UnfurlTaskError
from ..runtime import RelationshipInstance
from .shell import ShellConfigurator


def _caller_mode(task: TaskView) -> bool:
    job = task.job
    return bool(job and job.jobOptions.prompt_executor == "caller")


class PromptConfigurator(ShellConfigurator):
    def can_run(self, task: TaskView) -> Union[bool, str]:
        if not _caller_mode(task):
            return super().can_run(task)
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
        return super().render(task)

    def run(self, task: TaskView):
        if not _caller_mode(task):
            yield from super().run(task)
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
