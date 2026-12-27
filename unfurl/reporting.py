# Copyright (c) 2022 Adam Souzis
# SPDX-License-Identifier: MIT
import hashlib
import itertools
import json
from typing import (
    Any,
    Collection,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Sequence,
    Set,
    Tuple,
    Union,
    Optional,
    TYPE_CHECKING,
    cast,
    overload,
    Mapping,
)
from typing_extensions import Literal
from .result import Results, is_sensitive_schema, serialize_value
from .runtime import EntityInstance, ListedStep, NodeInstance
from .planrequests import (
    PlanRequest,
    TaskRequest,
    TaskRequestGroup,
    JobRequest,
    get_render_requests,
    is_required,
)
from .support import Reason, Status
from .logs import SensitiveFilter, getLogger, getConsole
from rich.console import Console
from rich.table import Table
from rich.tree import Tree
from rich import box
from rich.segment import Segment
from rich.markup import escape
from rich.text import Text
import re

from .tosca_plugins.cloudmap_defs import (
    CloudMapView,
    CloudMapRecord,
    Repository,
    CloudType,
    Service,
    Component,
    Artifact,
    Instantiation,
    TypeRefs,
    UpstreamRefsDict,
)

if TYPE_CHECKING:
    # importing unfurl.server loads its Flask app, so the functions that need these at runtime import them
    from .server.schemas import (
        GraphJson,
        GraphNodeJson,
        RecordRef,
        RelEntry,
        TypeRefJson,
    )
    from .yamlmanifest import YamlManifest
    from rich.console import RenderableType
    from rich.style import StyleType
    from .job import Job, ConfigTask

logger = getLogger("unfurl")


class JobTable(Table):
    max_extra_lines = 2

    def __init__(self, **kwargs):
        super().__init__(box=box.HORIZONTALS, show_lines=True, expand=True, **kwargs)
        self.hacks = {}

    def _render(self, console: "Console", options, widths):
        new_line = Segment.line()
        _box = self.box
        table_style = console.get_style(self.style or "")
        border_style = table_style + console.get_style(self.border_style or "")
        extra = None
        # width = sum(widths)  # XXX use to center extra
        for segment in super()._render(console, options, widths):
            if not isinstance(segment, Segment):
                yield segment
                continue
            if self._match(segment.text):
                first, extra = self._match(segment.text)
                if first:  # might be empty if the text had styling
                    yield segment._replace(text=first)
            elif extra and segment.text == new_line.text:
                # add line of text that spans across all the columns
                yield segment
                if _box:
                    yield Segment(_box.mid_left, border_style)
                    text = console.render_str(extra)
                    count = 0
                    for segment_list in console.render_lines(
                        text, options.update(no_wrap=False, overflow="fold")
                    ):
                        count += 1
                        if count > self.max_extra_lines:
                            break
                        yield from segment_list
                    yield Segment(_box.mid_right, border_style)
                yield Segment.line()
                extra = None
            else:
                yield segment

    def _match(self, s):
        m = re.match(r"=(.+?)=(.*)", s)
        if m:
            return (m.group(2), self.hacks[m.group(1)])
        return None

    def add_row(
        self,
        *renderables: Optional["RenderableType"],
        style: Optional["StyleType"] = None,
        end_section: bool = False,
        extra: Optional["RenderableType"] = None,
    ) -> None:
        if extra is not None:
            hackid = str(len(self.hacks))
            hack = f"={hackid}={renderables[-1]}"
            self.hacks[hackid] = extra
        super().add_row(
            *(renderables[:-1] + (hack,)), style=style, end_section=end_section
        )


MAX_WILL_RUN = 30
DELETE_REASONS = (Reason.undeploy, Reason.prune, Reason.temporary)


def will_run_summary(plan: Sequence[dict]) -> List[str]:
    """What the tasks in a JSON plan do, such as "configure web", without the skipped ones.

    A long list starts with every task that undeploys an instance, and leaves out some others."""
    lines = list(_will_run_lines(plan, "", ""))
    if len(lines) <= MAX_WILL_RUN:
        return [line for line, _ in lines]
    undeploys = [line for line, undeploying in lines if undeploying]
    others = [line for line, undeploying in lines if not undeploying]
    shown = max(MAX_WILL_RUN - len(undeploys), 0)
    left_out = len(others) - shown
    more = [f"and {left_out} more tasks"] if left_out > 0 else []
    return undeploys + others[:shown] + more


def planned_tasks(plan: Sequence[dict]) -> List[str]:
    """Like `will_run_summary`, but with every task, in the plan's order."""
    return [line for line, _ in _will_run_lines(plan, "", "")]


def _will_run_lines(
    items: Sequence[dict], instance: str, workflow: str
) -> Iterator[Tuple[str, bool]]:
    """Each task that isn't skipped, and whether it undeploys its instance."""
    for item in items:
        name = item.get("instance", instance)
        children = item.get("plan", item.get("sequence"))
        if children is not None:
            yield from _will_run_lines(children, name, item.get("workflow", workflow))
        elif not item.get("skipped"):
            operation = item.get("operation") or item.get("job_request") or "update"
            undeploying = (
                operation == "delete"
                or workflow == "undeploy"
                or item.get("reason") in DELETE_REASONS
            )
            yield f"{operation} {name}", undeploying


class JobReporter:
    @staticmethod
    def _job_request_summary(
        requests: List[JobRequest], manifest: Optional["YamlManifest"]
    ) -> Iterable[dict]:
        for request in requests:
            # XXX better reporting
            node = dict(instance=request.name)
            if manifest:
                node["job_request"] = manifest.path or ""
            else:
                node["job_request"] = "local"
            if request.target:
                node["status"] = str(request.target.local_status)
            yield node

    @staticmethod
    def _switch_target(
        target: NodeInstance, old_summary_list: List[dict]
    ) -> List[dict]:
        new_summary_list: List[dict] = []
        node = dict(
            instance=target.nested_name,
            status=str(target.status),
            state=str(target.state),
            managed=target.created,
            plan=new_summary_list,
        )
        old_summary_list.append(node)
        return new_summary_list

    @staticmethod
    def _list_plan_summary(
        requests: Sequence[Union[PlanRequest, JobRequest]],
        target: Optional[NodeInstance],
        parent_summary_list: List[dict],
        include_rendered: bool,
        job: "Job",
        step_results: Collection[str] = (),
    ) -> None:
        summary_list = parent_summary_list
        for request in requests:
            if isinstance(request, JobRequest):
                summary_list.extend(JobReporter._job_request_summary([request], None))
                continue
            if isinstance(request, TaskRequestGroup) and not request.children:
                continue  # don't include in the plan
            if request.target is not target:
                if not is_required(job, request):
                    continue
                # target changed, add it to the parent's list
                # switch to the "plan" member of the new target
                target = cast(NodeInstance, request.target)
                summary_list = JobReporter._switch_target(target, parent_summary_list)
            if isinstance(request, TaskRequestGroup):
                sequence: List = []
                group: Dict[str, Any] = {}
                if request.workflow:
                    group["workflow"] = str(request.workflow)
                group["sequence"] = sequence
                summary_list.append(group)
                JobReporter._list_plan_summary(
                    request.children,
                    target,
                    sequence,
                    include_rendered,
                    job,
                    step_results,
                )
            else:
                if hasattr(request, "_summary_dict"):
                    item = request._summary_dict(include_rendered)
                    step = item.get("pending_step")
                    if step:
                        item["result_reported"] = step["step_id"] in step_results
                    summary_list.append(item)

    @staticmethod
    def json_plan_summary(
        job: "Job", pretty: bool = False, include_rendered: bool = True
    ) -> Union[str, list]:
        """
        Return a list of items that look like:

          {
          instance: target_name,
          status: target_status,
          plan: [
              {"operation": "check"
                "sequence": [
                    <items like these>
                  ]
              }
            ]
          }
        """
        summary = JobReporter._plan_summary_list(job, include_rendered)
        if not pretty:
            return summary
        else:
            return json.dumps(summary, indent=2)

    @staticmethod
    def will_run(job: "Job") -> List[str]:
        """What the tasks in the job's plan do. See `will_run_summary`."""
        return will_run_summary(JobReporter._plan_summary_list(job, False))

    @staticmethod
    def planned_tasks(job: "Job") -> List[str]:
        """Every task in the job's plan that isn't skipped. See `planned_tasks`."""
        return planned_tasks(JobReporter._plan_summary_list(job, False))

    @staticmethod
    def _plan_summary_list(job: "Job", include_rendered: bool) -> List[dict]:
        summary: List[dict] = []
        if job.external_requests:
            for m, requests in job.external_requests:
                summary.extend(JobReporter._job_request_summary(requests, m))
        if job.plan_requests:
            JobReporter._list_plan_summary(
                job.plan_requests,
                None,
                summary,
                include_rendered,
                job,
                job.step_results,
            )
        return summary

    @staticmethod
    def plan_digest(job: "Job") -> str:
        """A digest of the plan's tasks and of the inputs that are known before they run."""
        plan: List[dict] = []
        inputs: List[Any] = []
        if job.plan_requests:
            JobReporter._list_plan_summary(job.plan_requests, None, plan, False, job)
            for req in get_render_requests(job.plan_requests):
                if isinstance(req, TaskRequest):
                    inputs.append(JobReporter._planned_inputs(req))
        content = [job.jobOptions.workflow, job.dry_run, plan, inputs]
        encoded = json.dumps(content, sort_keys=True, default=str).encode()
        return hashlib.sha256(encoded).hexdigest()[:16]

    @staticmethod
    def _planned_inputs(req: TaskRequest) -> List[Any]:
        spec = req.configSpec
        defined = {
            name: serialize_value(value, redact=True)
            for name, value in spec.inputs.items()
            if not is_sensitive_schema(spec.input_defs or {}, name)
        }
        task = None if spec.load_error else req.task
        return [defined, task.configurator.digest_planned_inputs(task) if task else {}]

    @overload
    @staticmethod
    def stats(tasks, asMessage: Literal[False]) -> Dict[str, int]: ...

    @overload
    @staticmethod
    def stats(tasks) -> Dict[str, int]: ...

    @overload
    @staticmethod
    def stats(tasks, asMessage: Literal[True]) -> str: ...

    @overload
    @staticmethod
    def stats(tasks, asMessage: bool) -> Union[Dict[str, int], str]: ...

    @staticmethod
    def stats(tasks: List["ConfigTask"], asMessage=False):
        # note: the status of the task, not the target resource
        key = lambda t: (
            Status.pending
            if t.waiting
            else Status.absent
            if t.blocked
            else (
                Status.error
                if t.target_status == Status.error
                else t._localStatus or Status.unknown
            )
        )
        tasks = sorted(tasks, key=key)
        stats = dict(total=len(tasks), ok=0, error=0, unknown=0, skipped=0)
        for k, g in itertools.groupby(tasks, key):
            if not k:  # is a Status
                stats["skipped"] = len(list(g))
            elif k == Status.absent:
                stats["blocked"] = len(list(g))
            elif k == Status.pending:
                stats["waiting"] = len(list(g))
            else:
                stats[k.name] = len(list(g))
        stats["changed"] = len([t for t in tasks if t.modified_target])
        if asMessage:
            return JobReporter.format_stats(stats)
        return stats

    @staticmethod
    def format_stats(stats: Dict[str, int]) -> str:
        if "blocked" not in stats:
            stats["blocked"] = 0
        # only mention waiting tasks when there are some, so other jobs' summaries don't change
        waiting = f", {stats['waiting']} waiting" if stats.get("waiting") else ""
        return "{total} tasks ({changed} changed, {ok} ok, {error} failed, {blocked} blocked{waiting}, {unknown} unknown, {skipped} skipped)".format(
            **{**stats, "waiting": waiting}
        )

    @staticmethod
    def plan_summary(
        job: "Job",
        plan_requests: Sequence[PlanRequest],
        external_requests: Iterable[Tuple[Any, Any]],
        verbose=False,
    ) -> Tuple[str, int]:
        """
        Node "site" (status, state, created):
          check: Install.check
          workflow: # if group
            Standard.create (reason add)
            Standard.configure (reason add)
        """
        INDENT = 4
        count = 0

        def _summary(
            requests: Sequence[Union[JobRequest, PlanRequest]],
            target: Optional[EntityInstance],
            indent: int,
        ) -> None:
            nonlocal count
            for request in requests:
                if isinstance(request, TaskRequestGroup):
                    group = request
                else:
                    group = None
                if group and not group.children:
                    continue
                if isinstance(request, JobRequest):
                    count += 1
                    nodeStr = f'Job for "{request.name}":'
                    output.append(" " * indent + nodeStr)
                    continue
                if not is_required(job, request):
                    logger.trace(
                        'excluding "%s" from plan: not required',
                        request.target.template.nested_name,
                    )
                    continue
                if request.target is not target:
                    target = request.target
                    assert target
                    status = ", ".join(
                        filter(
                            None,
                            (
                                target.local_status.name
                                if target.local_status is not None
                                else "",
                                target.state.name if target.state is not None else "",
                                "managed" if target.created else "",
                            ),
                        )
                    )
                    nodeStr = f'Node "{target.template.nested_name}" ({status}):'
                    output.append(" " * indent + nodeStr)
                if group:
                    output.append(
                        "%s- %s:" % (" " * indent, (group.workflow or "sequence"))
                    )
                    _summary(group.children, target, indent + INDENT)
                else:
                    count += 1
                    task_id = getattr(request, "task_id", None)
                    label = f" (task {task_id})" if task_id else ""
                    output.append(" " * indent + f"- operation {request.name}{label}")
                    step = getattr(request, "pending_step", None)
                    if step and step.get("kind") == "pause":
                        output.append(" " * indent + "   paused in an earlier job")
                    elif step:
                        if step["step_id"] in job.step_results:
                            output.append(
                                " " * indent
                                + f"   result reported for step {step['step_id']}"
                            )
                        else:
                            output.append(
                                " " * indent
                                + f"   waiting for step {step['step_id']}: {step['instructions']}"
                            )
                    changed_keys = getattr(request, "changed_keys", None)
                    if changed_keys:
                        output.append(" " * indent + f"   changed: {', '.join(changed_keys)}")
                    if request.task:
                        if request.task._workFolders:
                            for wf in request.task._workFolders.values():
                                output.append(" " * indent + f"   rendered at {wf.cwd}")
                        if isinstance(request, TaskRequest) and request.unchanged_reads:
                            after = ", ".join(request.may_run_after)
                            output.append(
                                " " * indent
                                + f"   (may run after {after}: no change yet, but it reads from a task that will run first)"
                            )
                        elif request.not_ready:
                            errors = request.render_error_messages()
                            if request.dependencies:
                                msg = "render waiting for dependents"
                            else:
                                msg = "render deferred due to errors"
                            for error in errors:
                                output.append(" " * indent + f"   (can't render yet: {error})")
                            if verbose:
                                output.append(" " * indent + f"   {msg}:")
                                output.append(
                                    " " * indent
                                    + f"   {[d.name for d in request.get_unfulfilled_refs()]}"
                                )
                            elif not errors:
                                output.append(" " * indent + f"   ({msg})")
                        elif request.task._errors or request.render_errors:
                            errors = request.render_error_messages() or [
                                str(error) for error in request.task._errors
                            ]
                            for error in errors:
                                output.append(" " * indent + f"   (can't render: {error})")

        opts = job.jobOptions.get_user_settings()
        options = ",".join([f"{k} = {opts[k]}" for k in opts if k != "planOnly"])
        header = f"Plan for {job.jobOptions.workflow}"
        if options:
            header += f" ({options})"
        output: List[str] = [header + ":\n"]

        for m, jr in external_requests:
            if jr:
                count += 1
                output += [f" External jobs on {m.path}:"]
                for j in jr:
                    output.append(" " * INDENT + j.name)

        _summary(plan_requests, None, 0)
        if not count:
            output.append("Nothing to do.")
        output.extend(JobReporter._not_checked_summary(job))
        output.extend(JobReporter._not_compared_summary(job))
        return "\n".join(output), count

    @staticmethod
    def _not_checked_summary(job: "Job") -> List[str]:
        skipped = [
            request
            for request in get_render_requests(job.plan_requests or [])
            if isinstance(request, TaskRequest) and request.not_checked
        ]
        if not skipped:
            return []
        return ["", "Skipped:"] + [
            f"  {r.target.nested_name}:{r.configSpec.operation}: {r.not_checked}"
            for r in skipped
        ]

    @staticmethod
    def _not_compared_summary(job: "Job") -> List[str]:
        skipped = [
            request
            for request in get_render_requests(job.plan_requests or [])
            if isinstance(request, TaskRequest) and request.not_compared
        ]
        if not skipped:
            return []
        total = sum(len(request.not_compared) for request in skipped)
        verbose = job.jobOptions.verbose > 0
        line = f"Sensitive values that weren't compared: {total}, in {len(skipped)} unchanged task(s)"
        if not verbose:
            return ["", line + " (-v lists them)."]
        return ["", line + ":"] + [
            f"  {r.target.nested_name}:{r.configSpec.operation}: {', '.join(r.not_compared)}"
            for r in skipped
        ]

    @staticmethod
    def summary_table(job: "Job") -> str:
        console = getConsole(record=True)
        if not job.workDone:
            console.print(
                f"Job {job.changeId} completed: [{job.status.color}]{job.status.name}[/]. No tasks ran."
            )
            return console.export_text()

        logger.info("", extra=dict(json=job.json_summary(add_rendered=True)))
        title = "Job %s completed in %.3fs: [%s]%s[/]. %s:\n    " % (
            job.changeId,
            job.time_elapsed,
            job.status.color,
            job.status.name,
            job.stats(asMessage=True),
        )
        console.print(title)
        table = JobTable()
        table.add_column("Task", justify="right", style="cyan", no_wrap=True)
        table.add_column("Resource", style="magenta")
        table.add_column("Operation", style="magenta")
        table.add_column("Reason", style="magenta")
        table.add_column("Status", style="magenta")
        table.add_column("State", style="magenta")
        table.add_column("Changed", style="magenta")

        for i, task in enumerate(job.workDone.values()):
            if task.waiting:
                task_success = "[yellow]waiting[/]"
            elif task.result:
                if task.result.success:
                    task_success = "[green]success[/]"
                elif task.blocked:
                    task_success = "[red]blocked[/]"
                else:
                    task_success = "[red]failed[/]"
            else:
                task_success = "[white]skipped[/]"
            operation = task.configSpec.operation
            reason = task.reason or ""
            resource = task.target.nested_name
            if task.target_status is None:
                status = ""
            else:
                target_status = task.target.status
                if target_status != task.target_status:
                    status = f"[{task.target_status.color}]{task.target_status.name}[/]/[{target_status.color}]{target_status.name}[/]"
                else:
                    status = f"[{task.target_status.color}]{task.target_status.name.upper()}[/]"
            state = (task.target_state and task.target_state.name) or ""
            changed = "[green]Yes[/]" if task.modified_target else "[white]No[/]"
            if task.result and task.result.result:
                output = task.result.result
                if isinstance(output, Mapping) and "step_id" in output:
                    output = str(output.get("instructions", ""))
                elif isinstance(output, Mapping):
                    # sort dict so that the longest values are last if a string, list, or dict otherwise preserve key order
                    if output.get("msg"):
                        output = output["msg"]
                    else:
                        output = {
                            k: v.map_all() if isinstance(v, Results) else v
                            for i, (k, v) in sorted(
                                enumerate(output.items()),
                                key=lambda x: (
                                    len(x[1][1])
                                    if isinstance(x[1][1], (str, list, dict))
                                    else x[0]
                                ),
                            )
                        }
                result = escape(f"Output: {SensitiveFilter.redact(output)}")
            else:
                result = ""
            table.add_row(
                f"{i + 1} ({task_success})",
                resource,
                operation,
                reason,
                status,
                state,
                changed,
                extra=result,
            )
        console.print(table)
        paused = sum(
            1
            for task in job.workDone.values()
            if task.waiting and task.result and task.result.result == "paused"
        )
        if paused:
            console.print(
                f"{paused} task{'s are' if paused > 1 else ' is'} paused. Rerun the same command to continue."
            )
        for line in usage_lines(job):
            console.print(escape(line))
        steps = job.json_summary().get("pending_steps")
        if steps:
            caller = job.prompt_executor_source if job.prompt_executor_setting.caller else None
            from_chat = job.jobOptions.approval_request is not None
            console.print(escape(format_pending_steps(steps, caller, from_chat)))
        return console.export_text()


def _amount(amount: Union[int, float]) -> str:
    if isinstance(amount, int) or amount.is_integer():
        return f"{int(amount):,}"
    return f"{amount:,.6f}".rstrip("0")


def usage_lines(job: "Job") -> List[str]:
    """The job's usage of each meter, and each budget that paused tasks."""
    lines = []
    used = [(meter, amount) for meter, amount in job.usage.items() if amount]
    if used:
        lines.append(
            "Usage: " + ", ".join(f"{_amount(amount)} {meter}" for meter, amount in used)
        )
    for reached in job.budgets_reached():
        count = reached["paused"]
        lines.append(
            f"Budget reached: {reached['meter']} {_amount(reached['used'])} of {_amount(reached['budget'])}."
            f" {count} task{'s' if count != 1 else ''} paused; a rerun continues with a fresh budget."
        )
    if job.budgets_unreported:
        lines.append(
            f"Budget not enforced: some tasks reported no {', '.join(job.budgets_unreported)}, so the budget doesn't limit them."
        )
    return lines


def _placeholder(schema: Mapping) -> Any:
    """An example value for ``schema``, to show the shape of a step's result."""
    kind = str(schema.get("type", ""))
    if kind == "object":
        properties = schema.get("properties") or {}
        return {name: _placeholder(prop) for name, prop in properties.items()}
    return {"string": "...", "integer": 0, "number": 0, "boolean": False, "array": []}.get(
        kind, "..."
    )


def format_pending_steps(
    steps: List[ListedStep], caller: Optional[str] = None, from_chat: bool = False
) -> str:
    """Describe each pending step and how to report its result.

    ``caller`` names what put prompts in caller mode, if anything did.
    ``from_chat`` is true for a job that a chat planned.
    """
    from .ai.providers import EXECUTOR_SETTING

    count = len(steps)
    lines = [f"{count} step{'s are' if count > 1 else ' is'} waiting for a result:"]
    for step in steps:
        schema = step.get("outputs_schema")
        outputs = _placeholder(schema) if schema else {}
        lines += [
            f"  {step['operation']} on {step['target']}, {step.get('kind', 'manual')} step {step['step_id']}:",
            f"    {step['instructions']}",
        ]
        if not from_chat:
            result = json.dumps({"outputs": outputs})
            lines.append(f"    Result: --step-result {step['step_id']}='{result}'")
    if from_chat:
        lines.append(
            "To continue, tell the chat that the job is done. It plans the next job with the"
            ' results, and you approve that one with "unfurl job approve".'
        )
        return "\n".join(lines)
    lines.append(
        "To report a result, rerun the command that handed out the step,"
        " with the same ensemble and options, and add its --step-result."
    )
    if caller == EXECUTOR_SETTING:
        lines.append(
            "The environment's ai.executor is caller, so the rerun hands prompts out as steps too."
        )
    elif caller:
        lines.append(
            "Keep --prompt-executor caller (or UNFURL_PROMPT_EXECUTOR=caller),"
            " or the rerun runs a prompt step with an agent CLI instead."
        )
    return "\n".join(lines)


class InventedArtifact(Artifact):
    """An artifact the graph walk gives a URL with an artifact type that the
    cloudmap holds no record at, so the walk reaches its repository."""


class CloudMapGraphVisitor:
    """Visitor interface for traversing a CloudMap graph.

    Override methods to customize how records and edges are rendered or processed.
    """

    def start_graph(self, title: str) -> None:
        """Called once at the beginning of a full graph traversal."""

    def end_graph(self, empty: bool) -> None:
        """Called once at the end of a full graph traversal."""

    def start_section(self, name: str) -> None:
        """Called at the start of each collection section (Repositories, Artifacts, etc.)."""

    def visit_record(
        self,
        kind: str,
        url: str,
        record: "CloudMapRecord",
        *,
        seen: bool = False,
        type_refs: Optional[TypeRefs] = None,
        walk_only: bool = False,
        label: str = "",
        refs: Optional[UpstreamRefsDict] = None,
    ) -> bool:
        """Called for each record node.

        Args:
            type_refs: Type reference pairs ``(name, constraints)`` from a typed-URL
                       entry whose key resolved to this record.
            walk_only: When True the record is being walked only so its edges
                       are discovered; a ``visit_type_ref`` has already been
                       emitted for it and no additional ref should be added.
            label: A summary of the edge that reached the record.
            refs: The ``upstream_refs`` entry of an ``upstream_refs`` edge.
        Returns:
            True to stop walking further, False to continue.
        """
        return False

    def leave_record(self, kind: str, url: str, record: "CloudMapRecord") -> None:
        """Called after all edges of a record have been visited."""

    def visit_relationship(self, label: str) -> None:
        """Called when entering an edge group (e.g. 'fork_of', 'notable')."""

    def leave_relationship(self, label: str) -> None:
        """Called when leaving an edge group."""

    def visit_label(
        self,
        label: str,
    ) -> None:
        """Called for a URL reference that is not resolved as a child record."""

    def visit_ref(
        self,
        url: str,
        *,
        missing: bool = False,
        type_refs: Optional[TypeRefs] = None,
        label: str = "",
        refs: Optional[UpstreamRefsDict] = None,
    ) -> None:
        """Called for a URL reference that is not resolved as a child record.
        ``label`` and ``refs`` are as :meth:`visit_record` takes them."""

    def visit_type_ref(
        self,
        name: str,
        constraints: Optional[Dict[str, Any]] = None,
        *,
        label: str = "",
    ) -> None:
        """Called for a type reference."""

    def leave_type_ref(self) -> None:
        """Called after a visit_type_ref and its associated record walk."""

    def not_found(self, url: str) -> None:
        """Called when a start_url is not found in the db."""

    def root(self, kind: str, key: str) -> None:
        """Called with each record a walk from given records starts from, by
        its own key, before the walk visits any."""


def _merge_typerefs(
    record: "CloudMapRecord", type_refs: Optional[TypeRefs] = None
) -> Optional[TypeRefs]:
    record_type = getattr(record, "type", None)
    if isinstance(record_type, TypeRefs):
        if type_refs:
            # Merge type_refs from typed-URL with record's own type refs, prioritising the former
            merged_types = dict(record_type.types)
            merged_types.update(type_refs.types)
            type_refs = TypeRefs(types=merged_types)
        else:
            type_refs = record_type
    return type_refs


EDGE_LABELS = frozenset(
    {
        "connections",
        "contains",
        "dependencies",
        "fork_of",
        "inputs",
        "instantiated",
        "instantiated_by",
        "instantiates",
        "mirror_of",
        "model",
        "moved_to",
        "references",
        "repository",
        "service",
        "source",
        "upstream_refs",
    }
)
"""The relationships a walk's ``rels`` may name, as the rust format's
``EDGE_LABELS`` lists them."""

# Where a ``rels`` walk has reached: each (index of a path, how many of its
# hops it has taken) a record was reached at.
Hops = FrozenSet[Tuple[int, int]]


class CloudMapGraphWalker:
    """Walk a CloudMap graph calling visitor methods for each record and edge.

    With ``rels``, paths each naming a relationship per hop, the walk takes
    only those paths from the records it starts from, ending at each path's
    last hop. A bare relationship is a one-hop path.
    """

    def __init__(
        self,
        view: "CloudMapView",
        visitor: CloudMapGraphVisitor,
        rels: Optional[Iterable[Union[str, Sequence[str]]]] = None,
    ) -> None:
        self.view = view
        self.visitor = visitor
        self.paths: Optional[List[Tuple[str, ...]]] = (
            None
            if rels is None
            else [(path,) if isinstance(path, str) else tuple(path) for path in rels]
        )

    def _start(self) -> Hops:
        """The hops of a record the walk starts from: none without paths."""
        return frozenset((p, 0) for p in range(len(self.paths or ())))

    def _advance(self, hops: Hops, label: str) -> Optional[Hops]:
        """The hops an edge under ``label`` leads to from a record reached at
        ``hops``; None where the walk doesn't take it."""
        if self.paths is None:
            return hops
        paths = self.paths
        taken = frozenset(
            (p, i + 1) for p, i in hops if paths[p][i : i + 1] == (label,)
        )
        return taken or None

    def _unvisited(
        self, kind: str, url: str, hops: Hops, visited: set
    ) -> Optional[Hops]:
        """Mark the record reached at ``hops`` visited, returning the hops it
        wasn't already visited at; None if none."""
        if self.paths is None:
            if (kind, url) in visited:
                return None
            visited.add((kind, url))
            return hops
        new = frozenset(hop for hop in hops if (kind, url, hop) not in visited)
        visited.update((kind, url, hop) for hop in new)
        return new or None

    def _walk_on(self, hops: Hops) -> Optional[Hops]:
        """The hops to walk on from a record visited at ``hops``: all of them
        without paths, else those whose path goes on; None if none."""
        if self.paths is None:
            return hops
        paths = self.paths
        going_on = frozenset((p, i) for p, i in hops if i < len(paths[p]))
        return going_on or None

    @staticmethod
    def _record_key(record: Any) -> str:
        """Key used by visitors and `visited` tracking. CloudType uses ``name``,
        every other record uses ``url``."""
        return record.name if isinstance(record, CloudType) else record.url

    def walk(self, start_url: str = "") -> None:
        """Walk the graph, optionally starting from a specific URL.

        With a url this is :meth:`walk_from` over that one record; without
        one it enumerates the whole document instead, which is a different
        traversal rather than a walk from every record.
        """
        if start_url:
            self.walk_from([("", start_url)])
        else:
            self.visitor.start_graph("CloudMap")
            visited: Set[Tuple[str, str]] = set()
            sections: List[Tuple[str, str, Iterable[Any]]] = [
                ("Repositories", "Repository", self.view.find_repositories()),
                ("Artifacts", "Artifact", self.view.find_artifacts()),
                ("Components", "Component", self.view.find_components()),
                ("Instantiations", "Instantiation", self.view.find_instantiations()),
                ("Services", "Service", self.view.find_services()),
                ("Types", "Type", self.view.find_types()),
            ]
            for section_name, kind, records in sections:
                started_section = False
                for record in records:
                    if not started_section:
                        started_section = True
                        self.visitor.start_section(section_name)
                    key = self._record_key(record)
                    if (kind, key) in visited:
                        if self.visitor.visit_record(
                            kind,
                            key,
                            record,
                            seen=True,
                            type_refs=_merge_typerefs(record),
                        ):
                            break
                        continue
                    visited.add((kind, key))
                    if self.visitor.visit_record(
                        kind, key, record, type_refs=_merge_typerefs(record)
                    ):
                        break
                    self._walk_edges(record, kind, visited, self._start())
                    self.visitor.leave_record(kind, key, record)
            self.visitor.end_graph(empty=not visited)

    def walk_from(self, roots: Sequence[Tuple[str, str]]) -> None:
        """Walk outward from the record of each ``(section, key)`` in
        ``roots``, or from every record at the key where the section is "",
        sharing one visit set.

        The multi-root form of :meth:`walk`, for a caller that has already
        selected a set of records and wants their neighbourhood — where
        :meth:`walk` with no url instead enumerates the whole document.

        Every root is marked visited before the walk starts, so an edge
        leading back into the starting set isn't reported as a discovery:
        the caller already holds those records. A root that resolves to
        nothing is reported through :meth:`CloudMapGraphVisitor.not_found`.
        """
        starts = [
            (
                url,
                [
                    (kind, record)
                    for kind, record in self._find_all_records(url)
                    if not section or _CLOUDMAP_KIND_TO_SECTION.get(kind) == section
                ],
            )
            for section, url in roots
        ]
        # a path walk can reach a root again further along a path
        visited: set = (
            {
                (kind, self._record_key(record))
                for _, found in starts
                for kind, record in found
            }
            if self.paths is None
            else set()
        )
        for _, found in starts:
            for kind, record in found:
                self.visitor.root(kind, self._record_key(record))
        for url, found in starts:
            if not found:
                self.visitor.not_found(url)
                continue
            for kind, record in found:
                key = self._record_key(record)
                if self.visitor.visit_record(
                    kind, key, record, type_refs=_merge_typerefs(record)
                ):
                    return
                self._walk_edges(record, kind, visited, self._start())
                self.visitor.leave_record(kind, key, record)

    def _find_all_records(
        self, url: str, type_refs: Optional[TypeRefs] = None
    ) -> List[Tuple[str, Any]]:
        from .cloudmap.db import CloudMapDB

        results: List[Tuple[str, Any]] = []
        cloud_type = self.view.get_type(url)
        # the key a JSON pointer or pseudo-URL names, whose "#" is its own
        _, repository_key, _ = CloudMapDB._normalize_url(url, "repositories")
        for kind, getter in (
            ("Instantiation", self.view.get_instantiation),
            ("Artifact", self.view.get_artifact),
            ("Component", self.view.get_component),
            ("Service", self.view.get_service),
            ("Repository", self.view.get_repository),
        ):
            if kind == "Repository" and (
                "#" in repository_key or cloud_type is not None
            ):
                # get_repository() normalizes git urls, so it would match an
                # artifact's url (it has a # fragment) or a type's name
                # ("Name@host/path") to the repository they're in
                continue
            found = getter(url)
            if found is not None:
                results.append((kind, found))
        if cloud_type is not None:
            results.append(("Type", cloud_type))
        if not results and type_refs:
            pairs = type_refs.aslist()
            if pairs and pairs[0][0].startswith("cloudmap.artifacts."):
                # add an artifact record even though its missing
                results.append(
                    ("Artifact", InventedArtifact(url=url, type=type_refs))
                )
            # XXX if type in get_types() construct a record from type kind
        return results

    def _walk_typed_urls(
        self,
        label: str,
        typed_urls: Dict[Tuple[str, str], Any],
        visited: set,
        hops: Hops,
    ) -> None:
        next_hops = self._advance(hops, label) if typed_urls else None
        if next_hops is None:
            return
        self.visitor.visit_relationship(label)
        # keys are (entry_label, url) tuples; only the url is followed, the
        # label part of the key is not.
        for (entry_label, url), tr in typed_urls.items():
            if url:
                # walk the url as a record ref with type_refs metadata
                self._walk_child(url, visited, next_hops, type_refs=tr)
            elif isinstance(tr, TypeRefs) and tr.types:
                # no followable url — each type name becomes a type ref
                for name, constraint in tr.aslist():
                    self.visitor.visit_type_ref(
                        name, constraint, label=entry_label or url
                    )
                    self._walk_child(name, visited, next_hops, _walk_only=True)
                    self.visitor.leave_type_ref()
            else:
                self.visitor.visit_label(entry_label or url)
        self.visitor.leave_relationship(label)

    def _walk_urls(self, label: str, urls: List[str], visited: set, hops: Hops) -> None:
        next_hops = self._advance(hops, label) if urls else None
        if next_hops is None:
            return
        self.visitor.visit_relationship(label)
        for url in urls:
            self._walk_child(url, visited, next_hops)
        self.visitor.leave_relationship(label)

    def _walk_upstreams(self, record: Repository, visited: set, hops: Hops) -> None:
        """Walk to each upstream repository ``record.upstream_refs`` names,
        labelling each edge with a summary of its entry."""
        next_hops = self._advance(hops, "upstream_refs")
        if next_hops is None:
            return
        self.visitor.visit_relationship("upstream_refs")
        default_branch = record.get_default_branch()
        for url, upstream in record.upstream_refs.items():
            self._walk_child(
                url,
                visited,
                next_hops,
                label=upstream.summary(default_branch),
                refs=upstream.asdict(),
            )
        self.visitor.leave_relationship("upstream_refs")

    def _walk_edges(self, record: Any, kind: str, visited: set, hops: Hops) -> None:
        edges: List[Tuple[str, List[str]]] = []

        if kind == "Repository":
            assert isinstance(record, Repository)
            if record.fork_of:
                edges.append(("fork_of", [record.fork_of]))
            if record.mirror_of:
                edges.append(("mirror_of", [record.mirror_of]))
            if record.moved_to:
                edges.append(("moved_to", [record.moved_to]))
            if record.service:
                edges.append(("service", [record.service]))
            if record.contains:
                # contains url keys are file paths within the repository
                # (optionally followed by ``#<fragment>``); derive the artifact
                # URL for navigation, preserving the entry's label
                contains_urls = {
                    (entry_label, record.contains_artifact_url(url) if url else ""): type_refs
                    for (entry_label, url), type_refs in record.contains.items()
                }
                self._walk_typed_urls("contains", contains_urls, visited, hops)

        elif kind == "Artifact":
            assert isinstance(record, Artifact)
            if record.contains:
                self._walk_typed_urls("contains", record.contains, visited, hops)
            if record.references:
                self._walk_typed_urls("references", record.references, visited, hops)
            if record.dependencies:
                self._walk_typed_urls(
                    "dependencies", record.dependencies, visited, hops
                )
            if record.instantiates:
                self._walk_typed_urls(
                    "instantiates", record.instantiates, visited, hops
                )
            if record.instantiated_by:
                self._walk_typed_urls(
                    "instantiated_by", record.instantiated_by, visited, hops
                )
            repo_url = record.get_repository_url()
            if repo_url:
                edges.append(("repository", [repo_url]))

        elif kind == "Instantiation":
            assert isinstance(record, Instantiation)
            if record.source:
                self._walk_urls("source", [record.source], visited, hops)
            if record.instantiated:
                self._walk_typed_urls(
                    "instantiated", record.instantiated, visited, hops
                )
            if record.inputs:
                self._walk_typed_urls("inputs", record.inputs, visited, hops)

        elif kind == "Service":
            assert isinstance(record, Service)
            if record.connections:
                self._walk_typed_urls("connections", record.connections, visited, hops)
            if record.instantiated_by:
                self._walk_typed_urls(
                    "instantiated_by", record.instantiated_by, visited, hops
                )

        elif kind == "Component":
            assert isinstance(record, Component)
            if record.contains:
                self._walk_typed_urls("contains", record.contains, visited, hops)
            if record.references:
                self._walk_typed_urls("references", record.references, visited, hops)
            if record.instantiates:
                self._walk_typed_urls(
                    "instantiates", record.instantiates, visited, hops
                )
            if record.dependencies:
                self._walk_typed_urls(
                    "dependencies", record.dependencies, visited, hops
                )
            if record.instantiated_by:
                self._walk_typed_urls(
                    "instantiated_by", record.instantiated_by, visited, hops
                )

        elif kind == "Type":
            assert isinstance(record, CloudType)
            if record.extends:
                filtered = [n for n in record.extends if n != record.name]
                if filtered:
                    self.visitor.visit_relationship("extends")
                    for name in filtered[:1]:
                        self.visitor.visit_label(name)
                    self.visitor.leave_relationship("extends")
            if record.source:
                edges.append(("source", [record.source]))
            if record.model:
                edges.append(("model", [record.model]))

        for label, urls in edges:
            self._walk_urls(label, urls, visited, hops)
        if isinstance(record, Repository) and record.upstream_refs:
            self._walk_upstreams(record, visited, hops)

    def _walk_child(
        self,
        url: str,
        visited: set,
        hops: Hops,
        type_refs: Optional[TypeRefs] = None,
        _walk_only: bool = False,
        label: str = "",
        refs: Optional[UpstreamRefsDict] = None,
    ) -> None:
        """Walk the records at ``url``, every section's, reached at ``hops``,
        reporting each under its own key.

        When *_walk_only* is True the record's edges are walked (to populate
        sections) but no ref is added to the current relationship list — a
        ``visit_type_ref`` call should have already been made. ``label`` and
        ``refs`` describe the edge, as :meth:`CloudMapGraphVisitor.visit_record`
        takes them.
        """
        if _walk_only:
            # ``url`` names a type, which get_repository() would take for a
            # git url ("Name@host/path")
            cloud_type = self.view.get_type(url)
            found: List[Tuple[str, Any]] = [("Type", cloud_type)] if cloud_type else []
        else:
            found = self._find_all_records(url, type_refs)
        if not found:
            if not _walk_only:
                self.visitor.visit_ref(
                    url, missing=True, type_refs=type_refs, label=label, refs=refs
                )
            return
        for child_kind, child_record in found:
            # another spelling of the url, a JSON pointer or a pseudo-URL
            # still names this one record
            key = self._record_key(child_record)
            new = self._unvisited(child_kind, key, hops, visited)
            if new is None:
                if not _walk_only:
                    self.visitor.visit_record(
                        child_kind,
                        key,
                        child_record,
                        seen=True,
                        type_refs=_merge_typerefs(child_record, type_refs),
                        label=label,
                        refs=refs,
                    )
                continue
            if self.visitor.visit_record(
                child_kind,
                key,
                child_record,
                type_refs=_merge_typerefs(child_record, type_refs),
                walk_only=_walk_only,
                label=label,
                refs=refs,
            ):
                return
            going_on = self._walk_on(new)
            if going_on is not None:
                self._walk_edges(child_record, child_kind, visited, going_on)
            self.visitor.leave_record(child_kind, key, child_record)


def walk_cloudmap_graph(
    view: "CloudMapView",
    visitor: CloudMapGraphVisitor,
    start_url: str = "",
) -> None:
    """Walk the CloudMap graph calling visitor methods for each record and edge."""
    CloudMapGraphWalker(view, visitor).walk(start_url)


def walk_cloudmap_graph_from(
    view: "CloudMapView",
    visitor: CloudMapGraphVisitor,
    roots: Iterable[Tuple[str, str]],
    rels: Optional[Iterable[Union[str, Sequence[str]]]] = None,
) -> None:
    """Walk the CloudMap graph outward from several records at once, each a
    ``(section, key)``, along only the paths ``rels`` names if given.

    See :meth:`CloudMapGraphWalker.walk_from`.
    """
    CloudMapGraphWalker(view, visitor, rels).walk_from(list(roots))


def _wrapped(markup: str) -> Text:
    """A tree label that wraps at the console's width instead of being cut off."""
    text = Text.from_markup(markup, overflow="fold")
    text.no_wrap = False
    return text


class RichTreeVisitor(CloudMapGraphVisitor):
    """Visitor that builds a rich.Tree for console output."""

    _KIND_STYLES: Dict[str, str] = {
        "Repository": "green",
        "Artifact": "cyan",
        "Component": "bright_cyan",
        "Instantiation": "yellow",
        "Service": "magenta",
        "Type": "blue",
    }

    def __init__(self, console: Optional[Console] = None) -> None:
        self.console = console or getConsole()
        self._stack: List[Tree] = []
        self._root: Optional[Tree] = None
        self._type_ref_depth: int = 0

    def _current(self) -> Tree:
        return self._stack[-1]

    def _label(
        self,
        kind: str,
        url: str,
        record: "CloudMapRecord",
        guide_style: str = "",
        type_refs: Optional[TypeRefs] = None,
        edge_label: str = "",
    ) -> str:
        title = ""
        if hasattr(record, "metadata") and hasattr(record.metadata, "title"):
            title = record.metadata.title or ""
        elif hasattr(record, "name"):
            title = record.name
        prefix = f"{title} " if title and title != url else ""
        type_str = ""
        if type_refs:
            names = [
                f"{name}{(' v' + str(ref['version'])).lstrip('v') if ref and 'version' in ref else ''}"
                for name, ref in type_refs.types.items()
            ]
            if names or prefix:
                pad = " " * len(kind)
                styled_pipe = f"[{guide_style}]\u2502[/]" if guide_style else "\u2502"
                type_str = (
                    f"\n{styled_pipe}{pad}{escape(prefix)}({escape(', '.join(names))})"
                )
        suffix = f"   {escape(edge_label)}" if edge_label else ""
        return f"[bold]{kind}[/] {escape(url)}{suffix}{type_str}"

    def start_graph(self, title: str) -> None:
        self._root = Tree(_wrapped(f"[bold]{title}[/]"))
        self._stack = [self._root]

    def end_graph(self, empty: bool) -> None:
        if empty:
            self.console.print("[dim]No records found in CloudMap.[/]")
        elif self._root:
            self.console.print(self._root)

    def start_section(self, name: str) -> None:
        section = self._stack[0].add(_wrapped(f"[bold]{name}[/]"))
        # Replace stack to: [root, section]
        self._stack = [self._stack[0], section]

    def visit_record(
        self,
        kind: str,
        url: str,
        record: "CloudMapRecord",
        *,
        seen: bool = False,
        type_refs: Optional[TypeRefs] = None,
        walk_only: bool = False,
        label: str = "",
        refs: Optional[UpstreamRefsDict] = None,
    ) -> bool:
        style = self._KIND_STYLES.get(kind, "")
        label = self._label(kind, url, record, style, type_refs, label)
        if seen:
            parent = self._stack[-1] if self._stack else None
            if parent:
                parent.add(_wrapped(f"{label} [dim]\\[seen][/]"))
            return False
        if walk_only:
            # Record is being walked only for its edges — visit_type_ref
            # already pushed a node, so just reuse it.
            return False
        if self._stack:
            node = self._stack[-1].add(_wrapped(label), guide_style=style)
        else:
            node = Tree(_wrapped(label), guide_style=style)
            self._root = node
            # For start_url mode, print each root immediately
            self._deferred_print = node
        self._stack.append(node)
        return False

    def leave_record(self, kind: str, url: str, record: "CloudMapRecord") -> None:
        left = self._stack.pop()
        if not self._stack and hasattr(self, "_deferred_print"):
            self.console.print(self._deferred_print)
            del self._deferred_print

    def visit_relationship(self, label: str) -> None:
        branch = self._current().add(_wrapped(f"[dim]{label}[/]"))
        self._stack.append(branch)

    def leave_relationship(self, label: str) -> None:
        self._stack.pop()

    def visit_label(
        self,
        label: str,
    ) -> None:
        self._current().add(_wrapped(f"[dim italic]{escape(label)}[/]"))

    def visit_ref(
        self,
        url: str,
        *,
        missing: bool = False,
        type_refs: Optional[TypeRefs] = None,
        label: str = "",
        refs: Optional[UpstreamRefsDict] = None,
    ) -> None:
        suffix = ""
        if type_refs:
            names = ", ".join(n for n, _ in type_refs.aslist())
            suffix = f" ({escape(names)})"
        if missing:
            suffix += " \\[missing]"
        if label:
            suffix += f"   {escape(label)}"
        self._current().add(_wrapped(f"[dim italic]{escape(url)}{suffix}[/]"))

    def visit_type_ref(
        self,
        name: str,
        constraints: Optional[Dict[str, Any]] = None,
        *,
        label: str = "",
    ) -> None:
        prefix = f"{label}: " if label else ""
        version = ""
        if constraints and "version" in constraints:
            version = f" v{constraints['version']}"
        text = f"[dim italic]{escape(prefix)}{escape(name)}{escape(version)}[/]"
        node = self._current().add(_wrapped(text))
        # Push so that a subsequent walk_only record nests its edges here;
        # _type_ref_depth tracks the stack depth so leave_type_ref knows
        # whether leave_record already popped it.
        self._stack.append(node)
        self._type_ref_depth = len(self._stack)

    def leave_type_ref(self) -> None:
        # Only pop if leave_record hasn't already done so
        if len(self._stack) >= self._type_ref_depth:
            self._stack.pop()
        self._type_ref_depth = 0

    def not_found(self, url: str) -> None:
        self.console.print(f"[red]Record not found:[/] {escape(url)}")


_SECTION_FOR_KIND: Dict[str, str] = {
    "Repository": "Repositories",
    "Artifact": "Artifacts",
    "Instantiation": "Instantiations",
    "Service": "Services",
    "Type": "Types",
    "Component": "Components",
}


class JsonGraphVisitor(CloudMapGraphVisitor):
    """Visitor that builds a JSON-serializable graph representation.

    Records are stored in ``sections`` (keyed by kind → url → node).
    Relationship lists contain lightweight ``RecordRef`` or ``TypeRefJson`` entries.
    """

    def __init__(self) -> None:
        # _stack holds (node, rel_label) pairs; rel_label is the key on node's
        # rels dict where entries should be appended, or "" for the root level.
        self._stack: List[Tuple[GraphNodeJson, str]] = []
        self._current_section_name: str = ""
        self.result: GraphJson = {}

    def _sections(self) -> "Dict[str, Dict[str, GraphNodeJson]]":
        return self.result.setdefault("sections", {})

    def _ensure_record(self, kind: str, url: str) -> "GraphNodeJson":
        """Return the node for *url*, creating it in the appropriate section if new."""
        section_name = _SECTION_FOR_KIND.get(kind, kind)
        section = self._sections().setdefault(section_name, {})
        if url not in section:
            from .server.schemas import GraphNodeJson

            section[url] = GraphNodeJson(kind=kind, url=url)
        return section[url]

    def _current_rel_list(self) -> "Optional[List[RelEntry]]":
        """Get the rels list where new entries should be appended, or None at section top-level."""
        if not self._stack:
            if "roots" in self.result:
                return cast("List[RelEntry]", self.result["roots"])
            return None
        node, rel_label = self._stack[-1]
        if rel_label:
            rels = node.setdefault("rels", {})
            return rels.setdefault(rel_label, [])
        return None

    def start_graph(self, title: str) -> None:
        self.result = {}

    def end_graph(self, empty: bool) -> None:
        pass

    def start_section(self, name: str) -> None:
        self._current_section_name = name
        self._sections().setdefault(name, {})

    def visit_record(
        self,
        kind: str,
        url: str,
        record: "CloudMapRecord",
        *,
        seen: bool = False,
        type_refs: Optional[TypeRefs] = None,
        walk_only: bool = False,
        label: str = "",
        refs: Optional[UpstreamRefsDict] = None,
    ) -> bool:
        node = self._ensure_record(kind, url)
        if not walk_only:
            # Add a ref to the current rels list (roots or parent rel); skip at section top-level
            rel_list = self._current_rel_list()
            if rel_list is not None:
                from .server.schemas import RecordRef

                ref = RecordRef(url=url, kind=kind)
                if type_refs:
                    ref["type_refs"] = [
                        _make_type_ref_json(n, c) for n, c in type_refs.aslist()
                    ]
                _add_edge_detail(ref, label, refs)
                rel_list.append(ref)

        if not seen:
            self._stack.append((node, ""))
        return False

    def leave_record(self, kind: str, url: str, record: "CloudMapRecord") -> None:
        self._stack.pop()

    def visit_relationship(self, label: str) -> None:
        # Push the current record node again with this rel label,
        # so entries are added under node.rels[label].
        node = self._stack[-1][0]
        self._stack.append((node, label))

    def leave_relationship(self, label: str) -> None:
        self._stack.pop()

    def visit_label(
        self,
        label: str,
    ) -> None:
        rel_list = self._current_rel_list()
        if rel_list is not None:
            rel_list.append(label)

    def visit_ref(
        self,
        url: str,
        *,
        missing: bool = False,
        type_refs: Optional[TypeRefs] = None,
        label: str = "",
        refs: Optional[UpstreamRefsDict] = None,
    ) -> None:
        rel_list = self._current_rel_list()
        if rel_list is not None:
            from .server.schemas import RecordRef

            ref = RecordRef(url=url)
            if missing:
                ref["missing"] = missing
            if type_refs:
                ref["type_refs"] = [
                    _make_type_ref_json(n, c) for n, c in type_refs.aslist()
                ]
            _add_edge_detail(ref, label, refs)
            rel_list.append(ref)

    def visit_type_ref(
        self,
        name: str,
        constraints: Optional[Dict[str, Any]] = None,
        *,
        label: str = "",
    ) -> None:
        rel_list = self._current_rel_list()
        if rel_list is not None:
            rel_list.append(_make_type_ref_json(name, constraints, label))

    def not_found(self, url: str) -> None:
        from .server.schemas import GraphJson

        self.result = GraphJson(error=f"Record not found: {url}")


def _add_edge_detail(
    ref: "RecordRef", label: str, refs: Optional[UpstreamRefsDict]
) -> None:
    if label:
        ref["label"] = label
    if refs is not None:
        ref["refs"] = refs


def _make_type_ref_json(
    name: str,
    constraints: Optional[Dict[str, Any]] = None,
    label: str = "",
) -> "TypeRefJson":
    from .server.schemas import TypeRefJson

    ref = TypeRefJson(type=name)
    if constraints:
        ref["constraints"] = constraints
    if label:
        ref["label"] = label
    return ref


def cloudmap_graph_json(view: "CloudMapView", start_url: str = "") -> "GraphJson":
    """Return a JSON-serializable graph of the CloudMap."""
    visitor = JsonGraphVisitor()
    if start_url:
        visitor.result["roots"] = []
    walk_cloudmap_graph(view, visitor, start_url)
    return visitor.result


_CLOUDMAP_KIND_TO_SECTION: Dict[str, str] = {
    "Repository": "repositories",
    "Artifact": "artifacts",
    "Component": "components",
    "Instantiation": "instantiations",
    "Service": "services",
    "Type": "types",
}


class CollectVisitor(CloudMapGraphVisitor):
    """Visitor that collects walked records into a CloudMap-shaped dict.

    Used by the ``/cloudmap`` endpoint to build the followed-records
    portion of its response. Records are grouped by section
    (``repositories``, ``artifacts``, ``services``, ``instantiations``,
    ``types``) and stored as ``record.asdict()`` payloads keyed by URL.
    An :class:`InventedArtifact` isn't collected; the walk goes on through it.

    Args:
        roots: The ``(section, key)`` of each record the walk started from,
            a section of "" for every record at the key; never re-emitted,
            because the caller already has them in the primary half of its
            response.
        limit: Maximum number of records to collect. Once reached,
            subsequent ``visit_record`` calls become no-ops.
        exclude: Optional set of record primary-key ids
            (``unfurl.server.id`` values, stashed on hydrated records
            as ``_unfurl_server_id``) to skip during the walk.
            Records without that attribute fall through unchanged —
            this matches the rust handler's ``id NOT IN (...)``
            filter for clients with a warm cache.
    """

    def __init__(
        self,
        roots: Set[Tuple[str, str]],
        limit: int,
        exclude: Optional[Set[int]] = None,
    ) -> None:
        self.roots = set(roots)
        self.limit = limit
        self.exclude = exclude or set()
        self.result: Dict[str, Dict[str, Any]] = {}
        self._seen: set = set()
        # whether the limit left out a record the walk would have collected
        self.truncated = False

    def root(self, kind: str, key: str) -> None:
        # a root the caller named by another spelling is still a root
        section_name = _CLOUDMAP_KIND_TO_SECTION.get(kind, kind.lower() + "s")
        self.roots.add((section_name, key))

    def visit_record(
        self,
        kind: str,
        url: str,
        record: "CloudMapRecord",
        *,
        seen: bool = False,
        type_refs: Optional[TypeRefs] = None,
        walk_only: bool = False,
        label: str = "",
        refs: Optional[UpstreamRefsDict] = None,
    ) -> bool:
        section_name = _CLOUDMAP_KIND_TO_SECTION.get(kind, kind.lower() + "s")
        pair = (section_name, url)
        if seen or pair in self.roots or ("", url) in self.roots:
            return False
        if isinstance(record, InventedArtifact):
            # not the cloudmap's, but the walk goes on through it
            return False
        # Skip records the caller already holds. The id attr is only
        # set on records hydrated by `CloudMapCache._hydrate_one`
        # (i.e. records that came back from the rust git-sync
        # backend's annotate_record) — pure YAML-loaded records have
        # no id and fall through.
        rid = getattr(record, "_unfurl_server_id", None)
        if isinstance(rid, int) and rid in self.exclude:
            return False
        if pair in self._seen:
            return False
        if len(self._seen) >= self.limit:
            self.truncated = True
            return True
        self._seen.add(pair)
        self.result.setdefault(section_name, {})[url] = record.asdict()
        return False


def cloudmap_graph_console(
    view: "CloudMapView", start_url: str = "", console: Optional["Console"] = None
) -> None:
    """Print a rich.Tree showing how cloudmap records reference each other."""
    visitor = RichTreeVisitor(console)
    walk_cloudmap_graph(view, visitor, start_url)


def cloudmap_graph_console_from(
    view: "CloudMapView",
    roots: Iterable[Tuple[str, str]],
    console: Optional["Console"] = None,
) -> None:
    """Print a rich.Tree for the record at each ``(section, key)`` in
    ``roots``, showing what it references, as :func:`cloudmap_graph_console`
    does for one url."""
    walk_cloudmap_graph_from(view, RichTreeVisitor(console), roots)
