# Copyright (c) 2021 Adam Souzis
# SPDX-License-Identifier: MIT
import base64
import collections
import hashlib
import importlib
import json
import re
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Iterator,
    List,
    Mapping,
    MutableMapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
    cast,
)
from typing_extensions import TypedDict
import shlex
import sys
import os
import os.path
from toscaparser.elements.interfaces import OperationDef
from toscaparser.properties import Property
from toscaparser.nodetemplate import NodeTemplate
from toscaparser.artifacts import Artifact
from .spec import ArtifactSpec, EntitySpec, NodeSpec
import tosca.loader
from tosca import get_annotations

if TYPE_CHECKING:
    from .job import Job, ConfigTask, JobOptions
    from .configurator import Dependency, Configurator
    from .manifest import Manifest

from .util import (
    check_class_registry,
    load_class_from_file,
    lookup_class,
    load_module,
    find_schema_errors,
    UnfurlError,
    UnfurlTaskError,
    to_enum,
)
from .result import (
    Result,
    ResultsList,
    ValueSource,
    ValueSourceKind,
    attribute_ref,
    serialize_value,
)
from .support import Defaults, NodeState, Priority, Reason, Status, DEBUG_EX
from .runtime import (
    ListedStep,
    EntityInstance,
    InstanceKey,
    HasInstancesInstance,
    TopologyInstance,
    NodeInstance,
    RelationshipInstance,
)
from .logs import getLogger
import logging

logger = getLogger("unfurl")


def interface_requirements_ok(root: TopologyInstance, template: EntitySpec) -> bool:
    reqs = template.get_interface_requirements()
    if reqs:
        assert isinstance(reqs, list)
        for req in reqs:
            if not any(
                [
                    rel.template.is_compatible_type(req)
                    for rel in root.default_relationships
                ]
            ):
                logger.debug(
                    'Skipping template "%s": could not find a connection for interface requirements: %s',
                    template.name,
                    reqs,
                )
                return False
    return True


# an expression: the task is skipped if it evaluates to false or to a message saying why
Preconditions = Union[bool, str, Dict[str, Any], None]


class ConfigurationSpecKeywords(TypedDict, total=False):
    operation: str
    className: Optional[str]
    preconditions: Preconditions
    primary: Optional["ArtifactSpec"]
    inputs: Optional[Dict[str, Any]]
    input_defs: Dict[str, Property]
    output_defs: Dict[str, Property]
    base_dir: Optional[str]
    dependencies: List["ArtifactSpec"]
    outputs: Optional[Dict[str, Any]]
    operation_host: Optional[str]
    entry_state: Optional[str]
    workflow: Optional[str]
    interface: Optional[str]
    environment: Optional[Dict[str, str]]
    timeout: Optional[int]
    arguments: Optional[List[str]]
    metadata: Optional[Dict[str, Any]]
    load_error: str  # why there's no configurator


# we want ConfigurationSpec to be independent of our object model and easily serializable
class ConfigurationSpec:
    def __init__(
        self,
        name: str,
        operation: str,
        className: Optional[str] = None,
        majorVersion=0,
        minorVersion="",
        workflow=Defaults.workflow,
        timeout: Optional[float] = None,
        operation_host: Optional[str] = None,
        environment: Optional[Dict[str, str]] = None,
        inputs: Optional[Dict[str, Any]] = None,
        inputSchema=None,
        preconditions: Preconditions = None,
        postconditions=None,
        primary: Optional[ArtifactSpec] = None,
        dependencies: Optional[List[ArtifactSpec]] = None,
        outputs: Optional[Dict[str, Any]] = None,
        interface: Optional[str] = None,
        entry_state: Optional[str] = None,
        base_dir: Optional[str] = None,
        input_defs: Optional[Dict[str, Property]] = None,
        output_defs: Optional[Dict[str, Property]] = None,
        arguments: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        load_error: str = "",
    ):
        assert name and className, "missing required arguments"
        self.name = name
        self.operation = operation
        self.className = className
        self.majorVersion = majorVersion
        self.minorVersion = minorVersion
        self.workflow = workflow
        self.timeout = timeout
        self.operation_host = operation_host
        self.environment = environment
        self.inputs: Dict[str, Any] = inputs or {}
        self.inputSchema = inputSchema
        self.outputs: Dict[str, Any] = outputs or {}
        self.preconditions = preconditions
        self.postconditions = postconditions
        self.artifact = primary
        self.dependencies = dependencies
        self.interface = interface
        self.entry_state = cast(NodeState, to_enum(NodeState, entry_state))
        self.base_dir = base_dir
        self.input_defs: Optional[Dict[str, Property]] = input_defs
        self.output_defs: Optional[Dict[str, Property]] = output_defs
        self.arguments: Optional[List[str]] = arguments
        self.metadata = metadata
        self.load_error = load_error

    def find_invalid_inputs(self, inputs) -> Optional[Tuple[str, List[object]]]:
        if not self.inputSchema:
            return None
        return find_schema_errors(serialize_value(inputs), self.inputSchema)

    def create(self, module_roots: Optional[Mapping[str, str]] = None) -> "Configurator":
        """Create the configurator; ``module_roots`` names the directory each converted ``service_template.*`` module was named relative to."""
        if self.load_error:
            raise UnfurlError(self.load_error)
        className: str = self.className
        if ":" in className:
            from .dsl import DslMethodConfigurator, import_module

            module_name, qualname, action = className.split(":")
            import_resolver = tosca.loader.current_resolver()
            if import_resolver:
                assert not import_resolver.get_safe_mode(), module_name
            else:
                assert not tosca.safe_mode(), module_name
            if module_name not in sys.modules:
                root = module_roots and module_roots.get(module_name)
                if root:
                    with tosca.loader.service_template_root(root):
                        module = import_module(module_name)
                else:
                    module = import_module(module_name)
            else:
                module = sys.modules[module_name]
            parts = qualname.split(".")
            attr_name = parts.pop(0)
            cls = getattr(module, attr_name)
            func = None
            while parts:
                func = getattr(cls, parts.pop(0))
                if parts:
                    cls = func
            assert func
            return DslMethodConfigurator(cls, func, action)

        klass = cast(Optional["Configurator"], lookup_class(className))
        if not klass:
            raise UnfurlError(f"Could not load configurator {self.className}")
        else:
            assert callable(klass)
            return klass()

    def should_run(self) -> Priority:
        return Defaults.shouldRun

    def copy(self, **mods) -> "ConfigurationSpec":
        args = self.__dict__.copy()
        args.update(mods)
        return ConfigurationSpec(**args)

    @property
    def step_key(self) -> str:
        """The key of this operation's entry in an instance's ``pending_steps``."""
        return f"{self.interface}.{self.operation}"

    def __eq__(self, other) -> bool:
        if not isinstance(other, ConfigurationSpec):
            return False
        return (
            self.name == other.name
            and self.operation == other.operation
            and self.className == other.className
            and self.majorVersion == other.majorVersion
            and self.minorVersion == other.minorVersion
            and self.workflow == other.workflow
            and self.timeout == other.timeout
            and self.environment == other.environment
            and self.inputs == other.inputs
            and self.inputSchema == other.inputSchema
            and self.outputs == other.outputs
            and self.preconditions == other.preconditions
            and self.postconditions == other.postconditions
            and self.interface == other.interface
        )


class PlanRequest:
    error: Union[bool, str] = False
    task: Optional["ConfigTask"] = None
    render_errors: Optional[List[UnfurlTaskError]] = None
    # set if rendering failed with an error no other task in the job can fix
    render_failed = False
    completed = False
    suspended = False
    group: Optional["TaskRequestGroup"] = None
    required: Optional[bool] = None
    is_final_for_workflow: Optional[bool] = None

    def __init__(self, target: "EntityInstance"):
        self.target = target
        self.dependencies: List["Dependency"] = []
        # the instances whose live attributes the last render read
        self.rendered_from: Set[InstanceKey] = set()

    def set_error(self, msg: str) -> None:
        self.error = msg
        if self.task:
            self.task.finished(self.task.done(False, False, Status.error, result=msg))

    @property
    def root(self) -> Optional["EntityInstance"]:
        return cast(EntityInstance, self.target.root) if self.target else None

    def add_dependencies(self, dependencies: List["Dependency"]) -> List["Dependency"]:
        self.dependencies.extend(dependencies)
        return self.dependencies

    def get_operation_artifacts(self) -> List["JobRequest"]:
        return []

    def _warn_if_priority_overrides_template(self) -> None:
        # Unfurl used to save the priority it calculated from the template, always "required" or "ignore"
        saved = self.target._priority
        if saved not in (Priority.required, Priority.ignore) or not self.target.template:
            return
        required = self.target.template.required
        if required != (saved == Priority.required):
            logger.warning(
                'The priority saved for "%s" is "%s", which overrides its template: it is %s by the blueprint.',
                self.target.nested_name,
                saved.name,
                "required" if required else "not required",
                extra=dict(log_once=True),
            )

    def include_in_plan(self) -> bool:
        if self.task and self.task.priority == Priority.critical:
            return True  # XXX hackish, just used for primary_provider
        # calls self.target.template.required if _priority is None
        priority = self.target.priority
        if priority is not None:
            self._warn_if_priority_overrides_template()
            return priority >= Priority.required
        if self.target.created:
            #  if already created then always include the resource
            return True
        return False

    def has_unfulfilled_refs(self) -> bool:
        for dep in self.get_unfulfilled_refs():
            return True
        return False

    def get_unfulfilled_refs(self, check_target="") -> Iterator["Dependency"]:
        for dep in self.dependencies:
            if check_target:
                if not dep.validate():
                    yield dep
                if (
                    check_target == "operational"
                    and dep.target
                    and dep.target != self.target
                ):
                    # also check .operational because abstract instances might not have a local_status
                    if (
                        dep.target.local_status not in [Status.ok, Status.degraded]
                        and not dep.target.operational
                    ):
                        logger.trace(
                            f"{dep} not operational with local status {dep.target.local_status and dep.target.local_status.name}"
                        )
                        yield dep
                # otherwise, dep is fulfilled
            else:
                yield dep
        if not self.render_errors:
            return
        for error in self.render_errors:
            # result.py::_validation_error() creates a UnfurlTaskError with a Dependency
            more_dep = cast(Optional["Dependency"], getattr(error, "dependency", None))
            if more_dep:
                yield more_dep

    def render_error_messages(self) -> List[str]:
        """The messages of the errors that rendering this request found, without repeats."""
        return list(dict.fromkeys(str(error) for error in self.render_errors or []))

    def render_error_types(self) -> List[str]:
        """The types of the errors that rendering this request found, without repeats."""
        return list(dict.fromkeys(error.cause_type() for error in self.render_errors or []))

    def update_unfulfilled_errors(self) -> bool:
        # remove unfulfilled dependencies and errors caused by an unfulfilled dependency
        self.render_errors = list(self._revalidate_unfulfilled_errors())
        # note: this isn't called during the last round because we don't want the has_changed() check
        self.dependencies = [
            dep
            for dep in self.dependencies
            if not dep.validate() or not dep.has_changed()
        ]
        # logger.trace(
        #     f"update_unfulfilled_errors {self.target.name}: {self.dependencies}"
        # )
        return self.has_unfulfilled_refs()

    def _revalidate_unfulfilled_errors(self) -> Iterator["UnfurlTaskError"]:
        if not self.render_errors:
            return
        for error in self.render_errors:
            dep = cast(Optional["Dependency"], getattr(error, "dependency", None))
            if not dep or not dep.validate():
                # if dep:
                #     logger.trace(
                #         f"in render_errors: invalid dep {dep} for {self.target.name}"
                #     )
                yield error

    def _set_dependencies(
        self,
        live_dependencies: Dict[InstanceKey, List["Dependency"]],
        requests: Sequence["PlanRequest"],
    ) -> None:
        # iterate through the live attributes the given task depends
        # if the attribute's instance might be modified by another task, mark that task as a dependency
        self.dependencies = []  # reset
        for r in requests:
            if self.target.key == r.target.key:
                continue  # skip self
            if r.task and r.task.completed:
                continue  # already ran
            if self.required is not None and not self.required:
                logger.trace(f"skipping not required {self}")
                continue  # skip requests that aren't going to run
            dependencies = live_dependencies.get(r.target.key)
            if dependencies:
                logger.trace(
                    "%s dependencies on future task %s: %s",
                    self.target.key,
                    r.target.key,
                    dependencies,
                )
                self.add_dependencies(dependencies)

    @property
    def previous(self) -> Optional["PlanRequest"]:
        return self.group and self.group.get_previous(self) or None

    @property
    def not_ready(self) -> bool:
        if self.previous and self.previous.not_ready:
            return True
        return bool(self.has_unfulfilled_refs())

    @property
    def name(self) -> str:
        return type(self).__name__

    def get_notready_message(self) -> str:
        start = "Never ran: "
        msg = start
        if self.render_errors:
            render_deps = [
                error.dependency.name  # type: ignore
                for error in self.render_errors
                if getattr(error, "dependency", None)
            ]
            if render_deps:
                msg += f" invalid dependencies: {render_deps}"
                msg += f" ({'; '.join(self.render_error_messages())})"
        if self.dependencies:
            not_operational, invalid_deps = [], []
            for dep in self.dependencies:
                if dep.target and dep.target.local_status not in [
                    Status.ok,
                    Status.degraded,
                ]:
                    not_operational.append(dep.name)
                else:
                    invalid_deps.append(dep.name)
            if not_operational:
                if msg != start:
                    msg += " and "
                msg += f"non-operational dependencies: {not_operational}"
            if invalid_deps:
                if msg != start:
                    msg += " and"
                msg += f" unfulfilled dependencies: {invalid_deps}"
        if msg != start:
            return msg
        if self.group and self.group.target.name != self.target.name:
            return f"Never ran: parent resource in error: {self.group.target.name}"
        elif self.previous:
            return f'Never ran: previous operation "{self.previous}" failed or could not run'
        else:
            return "Couldn't run"

    def depends_on_not_ready(self, not_ready: List["PlanRequest"]) -> bool:
        if self in not_ready:
            return True

        for req in not_ready:
            if req.target.template.has_reference(
                self.target.template, EntitySpec.ReferenceType.Requirement
            ):
                for dep in req.get_unfulfilled_refs():
                    if dep.target == self.target:
                        break
                else:
                    # req.target is required by self
                    return True
        return False

    def set_final_for_workflow(self, is_final: bool):
        self.is_final_for_workflow = is_final

    def __str__(self) -> str:
        return f'Planned task {self.name} for "{self.target.name}"'


class TaskRequest(PlanRequest):
    """
    Yield this to run a child task. (see :py:meth:`unfurl.configurator.TaskView.create_sub_task`)
    """

    def __init__(
        self,
        configSpec: ConfigurationSpec,
        target: EntityInstance,
        reason: str,
        persist: bool = False,
        required: Optional[bool] = None,
        startState: Optional[NodeState] = None,
    ):
        super().__init__(target)
        self.configSpec = configSpec
        self.reason = reason
        self.persist = persist
        self.required = required
        self.error = configSpec.name == "#error"
        self.startState = startState
        self.task: Optional["ConfigTask"] = None
        # set if its task has no change but read live attributes
        self.unchanged_reads: Dict[InstanceKey, List["Dependency"]] = {}
        # and of those, the instances with a task in this job
        self.may_run_after: List[str] = []
        # set if its task was skipped: the sensitive values that weren't compared
        self.not_compared: List[str] = []
        # set if its task was skipped because changes couldn't be checked: the skip's reason
        self.not_checked = ""
        # set if rendering skipped its task: why
        self.skipped = ""
        self._completed = False

    def __completed():  # type: ignore
        def fget(self) -> bool:
            return bool(self._completed or self.task and self.task.completed)

        def fset(self, value: bool):
            self._completed = value

        return locals()

    completed: bool = property(**__completed())  # type: ignore

    def __suspended():  # type: ignore
        def fget(self) -> bool:
            return bool(self.task and self.task._suspended)

        return locals()

    suspended: bool = property(**__suspended())  # type: ignore

    def reassign_final_for_workflow(self) -> Optional["TaskRequest"]:
        req = self
        group = req.group
        if group and req.is_final_for_workflow:
            previous = group.get_previous(req)
            while previous:
                if (
                    previous.target == req.target
                    and previous.required != False
                    and isinstance(previous, TaskRequest)
                ):
                    previous.is_final_for_workflow = True
                    return previous
                previous = group.get_previous(previous)
        return None

    def finish_workflow(self) -> None:
        # This is called on the last task apply to a resource in a work flow.
        # If the all the task succeeded and if target hasn't had its status set already,
        # set the target status to workflow's desired status.
        task = self.task
        assert task
        assert task.completed  # task.finished() has been called
        if task.local_status == Status.error or task.waiting:
            # if failed then task._update_status() set error state on the target
            # if waiting, the workflow hasn't finished
            return
        workflow = self.group and self.group.workflow
        if not workflow:  # not in a group or not in a mutable workflow
            return
        explicit_status: Optional[Status] = task.result and task.result.status or None
        if explicit_status is None:
            # even though we didn't modify the target this is the last op and the task succeeded
            # so assume the target is that the workflow's final state
            explicit_status = get_success_status(workflow)
            # target's status needs to change
        task.logger.trace(
            "finish workflow with %s status %s for workflow %s with local_status %s created: %s",
            task.target.name,
            "None" if explicit_status is None else explicit_status.name,
            workflow,
            task.target.local_status,  # type: ignore
            task.target.created,
        )
        task._finished_workflow(explicit_status, workflow)

    def _should_deploy(self, entity: EntitySpec) -> bool:
        for i_def in entity.get_interfaces():
            if i_def.interfacename in ["Standard", "Install"] and i_def.name in [
                "create",
                "configure",
                "discover",
            ]:
                return True
        return False

    def _get_artifact_plan(
        self, artifact: Optional[ArtifactSpec]
    ) -> Optional["JobRequest"]:
        # the artifact has an interface so it needs to be installed on the operation_host
        if artifact and self._should_deploy(artifact):
            name = get_artifact_installer_name(artifact)
            operation_host = cast(
                HasInstancesInstance,
                find_operation_host(self.target, self.configSpec.operation_host)
                or self.target.apex,
            )
            existing = operation_host.root.find_instance(name)
            version = conflicting_asdf_version(artifact, existing)
            if version:
                # install this version alongside the one already installed
                name += "--" + version
                existing = operation_host.root.find_instance(name)
            if existing:
                if existing.operational:
                    return None
                else:
                    return JobRequest([existing])
            else:
                assert operation_host.template
                # XXX what if there's another artifact with the same name?
                if not operation_host.template.get_template(name):
                    # template isn't defined, define inline
                    artifact_tpl = artifact.toscaEntityTemplate.entity_tpl
                    if version:
                        artifact_tpl = dict(
                            artifact_tpl,
                            properties=dict(
                                artifact_tpl.get("properties") or {}, set_default=False
                            ),
                        )
                    template = dict(
                        name=name,
                        directives=["protected"],
                        type="unfurl.nodes.ArtifactInstaller",
                        artifacts={"install": artifact_tpl},
                    )
                    artifact_type = artifact_tpl["type"]
                    if (
                        artifact_type
                        not in operation_host.template.topology.topology_template.custom_defs
                        and artifact_type
                        not in artifact.toscaEntityTemplate.type_definition.TOSCA_DEF
                    ):
                        # operation_host must be in an external ensemble that doesn't have the type def
                        artifact_type_def = (
                            self.target.template.topology.topology_template.custom_defs[
                                artifact_type
                            ]
                        )
                        template["custom_types"] = {artifact_type: artifact_type_def}
                else:
                    template = name  # type: ignore

                # Artifacts can't be standalone so create an ArtifactInstaller node to "hold" the artifact
                # ArtifactInstaller uses a DelegateConfigurator to delegate operations to the artifact.
                # then Job.create_plan() will create this instance and its artifact via Job._update_joboption_instances()
                return JobRequest(
                    [operation_host],
                    update=dict(
                        name=name,
                        parent=operation_host.name,
                        template=template,
                        attributes=artifact.properties,
                    ),
                )
        return None

    def get_operation_artifacts(self) -> List["JobRequest"]:
        artifacts = []
        if self.configSpec.dependencies:
            for artifact in self.configSpec.dependencies:
                jobRequest = self._get_artifact_plan(artifact)
                if jobRequest:
                    artifacts.append(jobRequest)
        jobRequest = self._get_artifact_plan(self.configSpec.artifact)
        if jobRequest:
            artifacts.append(jobRequest)
        return artifacts

    @property
    def name(self) -> str:
        if self.configSpec.operation:
            name = self.configSpec.operation
        else:
            name = self.configSpec.name
        if self.reason and self.reason not in name:
            return name + " (reason: " + self.reason + ")"
        return name

    @property
    def pending_step(self) -> Optional[ListedStep]:
        """The step this operation handed out in an earlier job, if it's still waiting for a result, as commands list it."""
        from .configurator import listed_step

        key = self.configSpec.step_key
        step = (self.target.pending_steps or {}).get(key)
        return listed_step(self.target.name, key, step) if step else None

    @property
    def task_id(self) -> str:
        return task_id(self.target, self.configSpec)

    @property
    def changed_keys(self) -> List[str]:
        """The inputs and attributes that changed since this operation last ran, if that's why it runs."""
        return self.task._changed_keys if self.task else []

    def _summary_dict(self, include_rendered=True) -> Dict[str, Any]:
        summary: Dict[str, Any] = dict(
            operation=self.configSpec.operation or self.configSpec.name,
            reason=self.reason,
            task_id=self.task_id,
        )
        if self.pending_step:
            summary["pending_step"] = self.pending_step
        if self.skipped:
            summary["skipped"] = self.skipped
        if self.not_compared:
            summary["not_compared"] = self.not_compared
        if self.unchanged_reads:
            summary["may_run"] = True
        if self.changed_keys:
            summary["changed_keys"] = self.changed_keys
        if self.render_errors:
            summary["errors"] = self.render_error_messages()
            summary["error_types"] = self.render_error_types()
        if self.render_failed:
            summary["render_failed"] = True
        rendered = {}
        if self.task and self.task._workFolders:
            for name, wf in self.task._workFolders.items():
                rendered[name] = wf.cwd
        if include_rendered:
            summary["rendered"] = rendered
        return summary

    def __repr__(self) -> str:
        state = " " + (self.target.state and self.target.state.name or "")
        return (
            f"TaskRequest({self.target}({self.target.status.name}{state}):{self.name})"
        )


def short_id(content: List[Any]) -> str:
    """8 lowercase base32 characters of a SHA-1 hash of ``content``, as JSON."""
    digest = hashlib.sha1(json.dumps(content, sort_keys=True).encode()).digest()
    return base64.b32encode(digest).decode().lower()[:8]


def task_id(target: EntityInstance, configSpec: ConfigurationSpec) -> str:
    """The ID of running ``configSpec``'s operation on ``target``, the same in every job."""
    # the uri names the ensemble too, so two ensembles never share a task ID
    return short_id([target.uri, configSpec.step_key])


class SetStateRequest(PlanRequest):
    def __init__(self, target, state):
        super().__init__(target)
        self.set_state = state

    @property
    def name(self) -> str:
        return self.set_state

    def _summary_dict(self, include_rendered=True) -> Dict[str, Any]:
        return dict(set_state=self.set_state)

    def set_final_for_workflow(self, is_final: bool):
        assert self.group
        previous = self.group.get_previous(self)
        if previous:
            previous.set_final_for_workflow(is_final)


class TaskRequestGroup(PlanRequest):
    """
    A TaskRequestGroup is a list of task requests that need to succeed to advance
    the target NodeInstance to the workflow's desired status (e.g. ok or absent)
    It is created by TOSCA's standard operations or by a custom workflow.
    """

    def __init__(self, target: EntityInstance, workflow: str):
        super().__init__(target)
        self.workflow = workflow
        self.starting_status = target.local_status
        self.children: List[PlanRequest] = []
        # every operation that deploys the target, if a check might find it missing
        self.if_missing: List[TaskRequest] = []

    def get_operation_artifacts(self) -> List["JobRequest"]:
        artifacts: List[JobRequest] = []
        for req in [*self.children, *self.if_missing]:
            artifacts.extend(req.get_operation_artifacts())
        return artifacts

    def add_request(self, req: PlanRequest) -> None:
        self.children.append(req)
        req.group = self

    def add_missing(self) -> List["TaskRequest"]:
        """Plan every operation in ``if_missing`` and return those not already planned."""
        planned = {
            (req.target.key, req.configSpec.step_key): req
            for req in self.children
            if isinstance(req, TaskRequest) and req.reason != Reason.reconfigure
        }
        added: List[TaskRequest] = []
        sequence: List[PlanRequest] = []
        for req in self.if_missing:
            existing = planned.pop((req.target.key, req.configSpec.step_key), None)
            if not existing:
                req.group = self
                added.append(req)
            sequence.append(existing or req)
        self.children = [*planned.values(), *sequence]
        self.if_missing = []
        return added

    def get_previous(self, req) -> Optional[PlanRequest]:
        siblings = self.children
        if req in siblings and siblings[0] != req:
            return siblings[siblings.index(req) - 1]
        return None

    def has_errors(self) -> bool:
        for req in self.children:
            # a blocked task didn't run, so it can't have failed the sequence
            if req.error or (
                req.task
                and not req.task.blocked
                and req.task.local_status == Status.error
            ):
                return True
        return False

    def has_blocked(self) -> bool:
        """Whether a task finished without running (not one deferred behind a
        suspended task)."""
        for req in self.children:
            if req.task and req.task.blocked and req.task.completed:
                return True
        return False

    def has_waiting(self) -> bool:
        for req in self.children:
            if req.task and req.task.waiting:
                return True
        return False

    def has_suspended(self) -> bool:
        for req in self.children:
            if req.suspended:
                return True
        return False

    def set_final_for_workflow(self, is_final: bool) -> None:
        if self.children:
            self.children[-1].set_final_for_workflow(is_final)

    # XXX unused
    def get_unfulfilled_refs(self, check_target="") -> Iterator["Dependency"]:
        for req in self.children:
            yield from req.get_unfulfilled_refs(check_target)

    def update_unfulfilled_errors(self) -> bool:
        for req in self.children:
            req.update_unfulfilled_errors()
        return self.has_unfulfilled_refs()

    def __str__(self) -> str:
        if self.children:
            return f"TaskRequestGroup{self.children}"
        else:
            return f'Planned task group {self.workflow} for "{self.target.name}"'

    def __repr__(self):
        return f"TaskRequestGroup({self.target}:{self.workflow}:{self.children})"


class JobRequest:
    """
    Yield this to run a child job.
    """

    def __init__(
        self,
        resources: Sequence[EntityInstance],
        errors: Optional[Sequence[UnfurlError]] = None,
        update=None,
    ):
        self.instances = resources
        self.errors = errors or []
        self.update = update

    def set_error(self, msg: str) -> None:
        cast(list, self.errors).append(UnfurlError(msg))

    def get_instance_specs(self) -> List[str]:
        if self.update:
            return [self.update]
        else:
            return [r.name for r in self.instances]

    @property
    def name(self) -> str:
        if self.update:
            return self.update["name"]
        elif self.instances:
            return self.instances[0].name
        else:
            return ""

    @property
    def target(self) -> Optional[EntityInstance]:
        # XXX replace instances with target
        if self.instances:
            return self.instances[0]
        else:
            return None

    @property
    def root(self) -> Optional[EntityInstance]:
        if self.instances:
            # all instances need the same root
            assert (
                len(self.instances) == 1
                or len(set(id(i.root) for i in self.instances)) == 1
            )
            return self.instances[0].root
        else:
            return None

    def __repr__(self) -> str:
        return f"JobRequest({self.name})"


def _asdf_version(artifact: Optional[ArtifactSpec]) -> str:
    """The exact version an ``artifact.AsdfTool`` declares, or ""."""
    if not artifact or not artifact.is_compatible_type("artifact.AsdfTool"):
        return ""
    version = (
        artifact.toscaEntityTemplate.entity_tpl.get("version")
        or artifact.properties.get("version")
        or ""
    )
    return "" if version == "latest" else str(version)


def conflicting_asdf_version(
    artifact: ArtifactSpec, existing: Optional[EntityInstance]
) -> str:
    """The version ``artifact`` declares if ``existing``, the instance that installed it, has another one, or ""."""
    if not existing or not isinstance(existing.template, NodeSpec):
        return ""
    declared = _asdf_version(artifact)
    installed = _asdf_version(existing.template.artifacts.get("install"))
    return declared if declared and installed and declared != installed else ""


def get_artifact_installer_name(artifact: ArtifactSpec) -> str:
    # the same global artifact can have different local names when declared on a node template
    # but are uniquely identified by (file, repository) so use that to generate a unique node template name
    return "__artifact__" + artifact.get_name_from_artifact_spec(
        artifact.as_import_spec()
    )


def find_operation_host(
    target, operation_host: Optional[str]
) -> Optional[HasInstancesInstance]:
    # SELF, HOST, ORCHESTRATOR, SOURCE, TARGET
    if not operation_host or operation_host in ["localhost", "ORCHESTRATOR"]:
        return target.root.find_instance_or_external("localhost")
    if operation_host == "SELF":
        return target
    if operation_host == "HOST":
        # XXX should search all ancestors to find parent that can handle the given operation
        # e.g. ansible configurator should find ancestor compute node
        return target.parent
    if operation_host == "SOURCE":
        return target.source
    if operation_host == "TARGET":
        return target.target
    return target.root.find_instance_or_external(operation_host)


def get_render_requests(
    requests: Sequence[PlanRequest],
) -> Iterator[PlanRequest]:
    # returns requests that can be rendered grouped by its top-most task group
    for req in requests:
        if isinstance(req, TaskRequestGroup):
            for child in get_render_requests(req.children):
                yield child  # yields root as parent
        elif isinstance(req, (TaskRequest, SetStateRequest)):
            yield req
        else:
            assert not req, f"unexpected type of request: {req}"


def set_fulfilled(
    upcoming: List[PlanRequest],
) -> Tuple[List[PlanRequest], List[PlanRequest]]:
    # find the requests that are ready to run
    # requests, completed are top level requests

    # Note:
    # to avoid circular dependencies we want to be eager and run as soon as a task changed required attribute to a valid state
    # but then another task could change the attribute later in the job.
    # to fix, the user can declare an explicit dependency on the resource
    # so that the task won't run after all the resource operations have run (i.e. its task group finished)

    ready, notReady = [], []
    for req in upcoming:
        if req.completed or req.suspended:
            continue
        _not_ready = False
        previous = req.previous
        if previous and previous.not_ready:
            logger.trace(
                f"Previous {previous} not ready: {previous.get_notready_message()}"
            )
            _not_ready = True
        # see if these changes fulfilled the dependencies on a pending task
        elif req.update_unfulfilled_errors():
            _not_ready = True  # still has unfulfilled dependencies
        if _not_ready:
            notReady.append(req)
        else:  # list is now empty so request is ready
            ready.append(req)
    return ready, notReady


def set_fulfilled_stragglers(
    upcoming: List[PlanRequest],
    check_target: str,
) -> Tuple[List[PlanRequest], List[PlanRequest]]:
    # we ran all the tasks we could so now we can run left-over tasks
    # that depend on live attributes that we no longer have to worry about changing
    ready, notReady = [], []
    for req in upcoming:
        if req.completed:
            continue
        ok = True
        previous = req.previous
        if previous and previous.not_ready:
            # logger.trace(
            #     f"Previous {previous} not ready in final round: {previous.get_notready_message()}."
            # )
            ok = False
        elif check_target == "operational":
            for dep in req.get_unfulfilled_refs(check_target):
                ok = False  # not ready yet
                # logger.trace(
                #     f"Dependency for {req} not ready in final round: {req.get_notready_message()}."
                # )
                break
        if ok:
            ready.append(req)
            continue
        # found one, so not ready
        notReady.append(req)
    return ready, notReady


# what should_run_task() returns for a task that doesn't need to be reconfigured
NO_CHANGE = "no change detected"
# what it returns for one with no earlier record to compare with
NOT_CHECKED = "changes couldn't be checked"


def skip_request(job: "Job", req: TaskRequest, msg: str, note: str = "") -> None:
    assert req.task
    req.unchanged_reads = {}
    req.may_run_after = []
    req.required = False
    if msg == NO_CHANGE:
        waited_for = job.deferred.get(req.task_id)
        if waited_for and not note:
            note = f" when checked again after {', '.join(waited_for)} ran"
        previous = req.task.find_previous_changeset()
        if previous and previous.digestSecretKeys:
            req.not_compared = previous.digestSecretKeys.split(",")
    elif msg == NOT_CHECKED:
        # the name --instance finds it by
        name = req.target.nested_name
        error = req.task.not_checked_error
        why = (
            f"{error.rstrip('.')}."
            if error
            else "there's no earlier record of this operation to compare with."
        )
        msg = f"{NOT_CHECKED}: {why} If it should run, run it with --instance {name} --force"
        req.not_checked = msg
        logger.warning(
            'Skipping "%s" on "%s": %s', req.configSpec.operation, name, msg
        )
    req.skipped = msg
    reassigned = req.reassign_final_for_workflow()
    logger.debug(
        "skipping task %s for instance %s with state %s and status %s (reassigned: %s): %s",
        req.configSpec.operation,
        req.target.name,
        req.target.state,
        req.target.status,
        reassigned,
        msg + note,
    )
    # we want to track and save skipped tasks
    job.add_work(req.task)
    job.emit_task(
        "skipped",
        req.task,
        reason=msg + note,
        **(dict(not_compared=req.not_compared) if req.not_compared else {}),
    )


def _prepare_request(
    job: "Job",
    req: PlanRequest,
    errors: List[PlanRequest],
    configure: Optional["TaskRequest"] = None,
) -> bool:
    """Check whether ``req`` should run. ``configure`` is its node's configure, if ``req`` follows it."""
    if not isinstance(req, TaskRequest):
        return True
    req.unchanged_reads = {}
    req.may_run_after = []
    req.skipped = ""
    if req.task:
        task = req.task
        from .dsl import DslMethodConfigurator

        if isinstance(task._configurator, DslMethodConfigurator):
            # rendering again: run the operation again too, to read what it waited for
            task._configurator._discard(task)
        assert task._attributeManager
        task._attributeManager._reset()
        task.target.root.set_attribute_manager(task._attributeManager)
    else:
        task = req.task = job.create_task(req.configSpec, req.target, reason=req.reason)
    task.follows_configure = configure is not None
    error = None
    try:
        task._rendering = True
        task.set_envvars()
        proceed, msg = job.should_run_task(task)
        if proceed and configure:
            proceed, msg = _follow_configure(req, configure)
        if not proceed:
            if task._errors:
                error = task._errors[0]
            else:
                job.clear_pause(req)
                if msg == NO_CHANGE and not req.unchanged_reads:  # set if it follows configure
                    req.unchanged_reads = {
                        key: deps
                        for key, deps in task._attributeManager.find_live_dependencies().items()
                        if key != req.target.key
                    }
            if not req.unchanged_reads:
                skip_request(job, req, msg)
    except Exception:
        proceed = False
        error = UnfurlTaskError(task, "should_run_task failed", logging.DEBUG)
        # it isn't rendered again in this job
        logger.warning(
            'Task "%s" on "%s" won\'t run: %s',
            req.configSpec.operation,
            req.target.nested_name,
            str(error),
        )
    finally:
        task.restore_envvars()
        task._rendering = False
    if error:
        errors.append(req)
        task._reset()  # rollback changes
    elif task.not_checked_error:
        task._reset()  # the check didn't finish
    else:
        task.commit_changes()
    return proceed


def _unfixable_errors(
    req: PlanRequest, requests: Sequence[PlanRequest]
) -> List[UnfurlTaskError]:
    """The validation errors that no task left in the job can fix.

    Such an error's expression read no live value of an instance with a task
    still to run (``req.dependencies``), no missing attribute of one (which
    its task may create), and called no eval function that isn't fixed for
    the job, e.g. a missing ``secret``."""
    live = {dep.name for dep in req.dependencies}
    pending = {
        r.target.key
        for r in requests
        if r.target.key != req.target.key and not (r.task and r.task.completed)
    }

    def might_change(source: ValueSource) -> bool:
        if source.kind is ValueSourceKind.function:
            return True
        if source.kind is ValueSourceKind.missing_attribute:
            return source.instance_key in pending
        # find_live_dependencies names a live attribute's Dependency the same way
        return attribute_ref(source.instance_key, source.name) in live

    unfixable = []
    for error in req.render_errors or []:
        dep = cast(Optional["Dependency"], getattr(error, "dependency", None))
        sources = dep.sources if dep else None
        if sources is None:
            continue  # unknown, so it might
        if not any(might_change(source) for source in sources):
            unfixable.append(error)
    return unfixable


def _render_request(
    job: "Job",
    req: PlanRequest,
    requests: Sequence[PlanRequest],
    check_target: str,
) -> Tuple[Optional[bool], Optional[UnfurlError]]:
    # req is a taskrequests, future_requests are (grouprequest, taskrequest) pairs
    assert req.task
    task = req.task
    task._attributeManager._reset()
    task.target.root.set_attribute_manager(task._attributeManager)

    error = None
    error_info = None
    try:
        task.logger.debug(
            "rendering %s %s %s %s",
            task.target.name,
            task.name,
            task._artifact and task._artifact.type,
            task.configurator.__class__.__name__,
        )
        task._rendering = True
        task.configurator  # make sure it runs before task.inputs
        task.inputs
        task.set_envvars()
        assert task._inputs is not None and not task._inputs.context.strict
        task.rendered = task.configurator.render(task)
    except Exception:
        # note: failed rendering may be re-tried later if it has dependencies
        error_info = sys.exc_info()
        error = UnfurlTaskError(task, "Configurator render failed", False)
    finally:
        task.restore_envvars()
    if task._errors:
        # we turned off strictness so templating errors got saved here instead
        req.render_errors = task._errors
        error = task._errors[0]
        if not error_info:
            error_info = error.stackInfo  # type: ignore
        task._errors = []
    task._rendering = False
    task._attributeManager.mark_referenced_templates(task.target.template)

    workflow = req.group and req.group.workflow
    dependent_refs: Optional[Sequence[Union[str, UnfurlTaskError]]] = None
    if workflow != "undeploy":
        # when removing an instance don't worry about depending values changing in the future
        # key => (instance, list<attribute name>)
        liveDependencies = task._attributeManager.find_live_dependencies()
        task.logger.trace(f"live dependencies for {task.target}: {liveDependencies}")
        req.rendered_from = set(liveDependencies)
        # a future request may change the value of these attributes
        req._set_dependencies(liveDependencies, requests)
        dependent_refs = [dep.name for dep in req.get_unfulfilled_refs(check_target)]
        if not req.dependencies and any(
            not getattr(e, "dependency", None) for e in req.render_errors or []
        ):
            # no task this one waits for can fix that error, such as a template's
            dependent_refs = None
        unfixable = _unfixable_errors(req, requests)
        if unfixable:
            dependent_refs = None
            error = unfixable[0]
    elif not task.configSpec.load_error:
        dependent_refs = req.render_errors
    if dependent_refs:
        if req.dependencies:
            task.logger.info(
                "Cannot render yet, depends on %s",
                dependent_refs,
            )
        elif dependent_refs is not req.render_errors and error:
            task.logger.info(
                f"Cannot render yet, errors while evaluating the following static dependencies (probable configuration error):\n  {dependent_refs}:\nErrors include:\n   {error}",
            )
        else:
            task.logger.info(
                "Can not render yet, found errors %s",
                req.render_errors,
            )
        # rollback changes:
        task._errors = []
        task._reset()
        task.discard_work_folders()
        return bool(dependent_refs), None
    elif error:
        task.fail_work_folders()
        task._reset()  # rollback changes
        # str() so the log's filter redacts it
        cause = str(error_info[1] if error_info and error_info[1] else error)
        task.logger.warning("Configurator render failed: %s", cause, exc_info=error_info)
        return None, error
    else:
        task.logger.trace(f"committing changes from rendering task {task.target}")
        task.commit_changes()
        return None, None


def is_required(job: "Job", request: PlanRequest) -> bool:
    # we dont require default templates that aren't referenced
    # (but skip this check if the job already specified specific instances)
    return job.jobOptions.workflow != "deploy" or job.is_filtered() or request.include_in_plan()


def _reconfigured_with(req: PlanRequest) -> Optional[TaskRequest]:
    """The node's configure task that a relationship operation planned with a reconfigure runs with."""
    if not (
        isinstance(req, TaskRequest)
        and req.reason == Reason.reconfigure
        and req.configSpec.interface == "Configure"
        and req.group
    ):
        return None
    for sibling in req.group.children:
        if (
            isinstance(sibling, TaskRequest)
            and sibling.configSpec.interface == "Standard"
            and sibling.configSpec.operation == "configure"
        ):
            return sibling
    return None


def _follow_configure(req: TaskRequest, configure: TaskRequest) -> Tuple[bool, str]:
    """Skip or defer ``req`` with its node's configure."""
    if configure.unchanged_reads:  # deferred until what it reads may have changed
        req.unchanged_reads = configure.unchanged_reads
        return False, NO_CHANGE
    if configure.skipped:
        return False, configure.skipped
    if configure.error or (configure.task and configure.task._errors):
        return False, f"{configure.target.nested_name}'s configure won't run"
    return True, "its node's configure runs"


def _prepare_requests(
    job: "Job",
    requests: Sequence[PlanRequest],
    future_requests: Sequence[PlanRequest],
    errors: List[PlanRequest],
) -> List[PlanRequest]:
    """Return the requests that will run, and those that will if a task they read from makes a change."""
    prepared = list(get_render_requests(requests))
    configures = {id(r): c for r in prepared if (c := _reconfigured_with(r))}
    # check each configure before the relationship operations that follow it
    included = {
        id(r)
        for r in sorted(prepared, key=lambda r: id(r) in configures)
        if _prepare_request(job, r, errors, configures.get(id(r)))
    }
    may_change = {
        r.target.key
        for r in (*(r for r in prepared if id(r) in included), *get_render_requests(future_requests))
        if not r.completed and is_required(job, r)
    }
    unchanged = [r for r in prepared if isinstance(r, TaskRequest) and r.unchanged_reads]
    while True:
        # a task that reads from one of these may change too
        waiting = [r for r in unchanged if not may_change.isdisjoint(r.unchanged_reads)]
        if not waiting:
            break
        unchanged = [r for r in unchanged if r not in waiting]
        included.update(id(r) for r in waiting)
        may_change.update(r.target.key for r in waiting)
    names = {
        r.target.key: r.target.nested_name
        for r in (*prepared, *get_render_requests(future_requests))
    }
    for request in prepared:
        if (
            isinstance(request, TaskRequest)
            and request.unchanged_reads
            and id(request) in included
        ):
            request.may_run_after = sorted(
                {names[key] for key in request.unchanged_reads if key in may_change}
            )
            if is_required(job, request):
                job.defer(request)
    for request in unchanged:
        skip_request(job, request, NO_CHANGE)
    return [r for r in prepared if id(r) in included]


def _add_to_req_list(reqs, request):
    if request not in reqs:
        reqs.append(request)


def _reevaluate_not_required(
    not_required: List[PlanRequest], render_requests
) -> List[PlanRequest]:
    # keep rendering if a not_required template was referenced and is now required
    new_not_required: List[PlanRequest] = []
    for request in not_required:
        if request.include_in_plan():
            request.target.validate()
            render_requests.append(request)
        else:
            new_not_required.append(request)
    return new_not_required


RenderRequests = Tuple[List[PlanRequest], List[PlanRequest], List[PlanRequest]]

UNNEEDED_TEMPORARY = "no other task in the job needs this temporary instance"


def _is_temporary(req: PlanRequest) -> bool:
    return "temporary" in req.target.template.directives


def _requires(source: EntitySpec, template: EntitySpec) -> bool:
    """Whether ``source`` requires ``template``, directly or through its requirements."""
    from .plan import get_ancestor_templates

    if not isinstance(source, NodeSpec):
        return False
    return any(t is template for t in get_ancestor_templates([source], {}) if t is not source)


def skip_unneeded_temporary(
    job: "Job", ready: List[PlanRequest], notReady: List[PlanRequest]
) -> Tuple[List[PlanRequest], List[PlanRequest]]:
    """Skip the tasks that would create, then delete, a temporary instance no other task needs.

    Without a topology root, any other task needs it; with one, a task on an
    instance that depends on it does."""
    requests = [r for r in ready + notReady if isinstance(r, TaskRequest)]
    others = [r for r in requests if not _is_temporary(r)]
    unneeded: Set[int] = set()
    for req in requests:
        target = req.target
        if not _is_temporary(req) or id(target) in unneeded:
            continue
        if target.local_status not in [Status.absent, Status.pending]:
            continue  # it exists, so it's deleted whatever else runs
        template = target.template
        if template.topology.substitution_node:
            needed = any(_requires(r.target.template, template) for r in others)
        else:
            needed = bool(others)
        if not needed:
            unneeded.add(id(target))
    if not unneeded:
        return ready, notReady
    for req in requests:
        if id(req.target) in unneeded:
            skip_request(job, req, UNNEEDED_TEMPORARY)
    return (
        [r for r in ready if id(r.target) not in unneeded],
        [r for r in notReady if id(r.target) not in unneeded],
    )


def do_render_requests(
    job,
    requests: Sequence[PlanRequest],
    future_requests: List[PlanRequest] = [],
    check_target: str = "",
) -> RenderRequests:
    ready: List[PlanRequest] = []
    notReady: List[PlanRequest] = []
    errors: List[PlanRequest] = []
    flattened_requests = _prepare_requests(job, requests, future_requests, errors)
    not_required: List[PlanRequest] = []
    render_requests = collections.deque(flattened_requests)

    notready_group: Any = None
    while render_requests:
        request = render_requests.popleft()
        if request.completed or request.suspended:
            continue
        if not is_required(job, request):
            logger.trace("request isn't required by the plan, skipping: %s", request)
            not_required.append(request)
        else:
            request.target.validate()
            if notready_group and notready_group == request.group:
                # group children run sequentially
                _add_to_req_list(notReady, request)
                continue
            if not request.task:
                # i.e (for now): a setstate request
                _add_to_req_list(ready, request)
                continue
            if isinstance(request, TaskRequest) and request.unchanged_reads:
                # it's checked again when those tasks have run
                request._set_dependencies(
                    request.unchanged_reads, flattened_requests + future_requests
                )
                _add_to_req_list(notReady, request)
                continue
            deps, error = _render_request(
                job, request, flattened_requests + future_requests, check_target
            )
            if error:
                request.render_failed = True
                errors.append(request)
            elif deps:
                notready_group = request.group
                _add_to_req_list(notReady, request)
            else:
                _add_to_req_list(ready, request)
            not_required = _reevaluate_not_required(not_required, render_requests)

    for request in not_required:
        _add_to_req_list(notReady, request)
    return ready, notReady, errors


def get_selecting_names(target: EntityInstance) -> List[str]:
    """The names that select ``target`` with ``--instance``: its own, and those of
    the instances it's nested in. For a relationship, its nodes' names too."""
    names = [target.nested_name]
    if isinstance(target, RelationshipInstance):
        # its operations run in the configure sequence of the node on either end
        names += [node.nested_name for node in (target.source, target.target) if node]
    return names + [name.partition(":")[0] for name in names if ":" in name]


def filter_config(opts: "JobOptions", workflow: str, target: EntityInstance):
    if opts.readonly and workflow != "discover":
        return "read only"
    # if opts.requiredOnly and not config.required:
    #     return None, "required"
    names = [target.nested_name]
    if isinstance(target, RelationshipInstance):
        # its operations run in the configure sequence of the node on either end
        names += [node.nested_name for node in (target.source, target.target) if node]
    if opts.instance and opts.instance not in names:
        return f"instance {opts.instance}"
    if opts.instances and not any(
        name in opts.instances for name in get_selecting_names(target)
    ):
        return f"instances {opts.instances}"
    return ""


def filter_task_request(
    jobOptions: "JobOptions", req: TaskRequest
) -> Optional[TaskRequest]:
    configSpec = req.configSpec
    filterReason = filter_config(jobOptions, configSpec.workflow, req.target)
    if filterReason:
        if not filterReason.startswith("instance"):
            logger.debug(
                "skipping configspec '%s' for '%s': doesn't match filter: '%s'",
                configSpec.name,
                req.target.nested_name,
                filterReason,
            )
        return None  # treat as filtered step
    return req


def _find_implementation(
    interface: str, operation: str, template: EntitySpec, include_default=False
) -> Optional[OperationDef]:
    default = None
    for iDef in template.get_interfaces():
        if iDef.interfacename == interface or iDef.type == interface:
            if iDef.name == operation:
                return iDef
            if iDef.name == "default":
                default = iDef
    if include_default:
        return default
    return None


def find_resources_from_template_name(
    root: HasInstancesInstance, name: str
) -> Iterator[HasInstancesInstance]:
    # XXX make faster
    for resource in root.get_self_and_descendants():
        if resource.template.name == name:
            yield resource


def find_parent_template(source: NodeTemplate) -> Optional[NodeTemplate]:
    for rel, req, reqDef in source.relationships:
        # special case "host" so it can be declared without full set of relationship / capability types
        if (
            rel.target
            and rel.is_derived_from("tosca.relationships.HostedOn")
            or "host" in req
        ):
            return rel.target
    return None


def find_parent_resource(
    root: TopologyInstance, source: EntitySpec
) -> Tuple[Optional[HasInstancesInstance], Optional[NodeTemplate]]:
    source_nodetemplate = cast(NodeTemplate, source.toscaEntityTemplate)
    parentTemplate = find_parent_template(source_nodetemplate)
    source_root = root.get_root_instance(source_nodetemplate)
    if not parentTemplate or parentTemplate is source_nodetemplate:
        return source_root, parentTemplate
    root = root.get_root_instance(parentTemplate)
    if root is not source_root:
        # parent must be in the same topology
        return source_root, parentTemplate
    for parent in find_resources_from_template_name(root, parentTemplate.name):
        # XXX need to evaluate matches
        return parent, parentTemplate
    return None, parentTemplate


def create_instance_from_spec(
    _manifest: "Manifest",
    target: EntityInstance,
    rname: str,
    resourceSpec: MutableMapping[str, Any],
) -> Optional[NodeInstance]:
    pname = resourceSpec.get("parent")
    # get the actual parent if pname is a reserved name:
    if pname in [".self", "SELF"]:
        pname = resourceSpec["parent"] = target.name
    elif pname == "HOST":
        if target.parent:
            pname = resourceSpec["parent"] = target.parent.name  # type: ignore  # unreachable
        else:
            pname = resourceSpec["parent"] = "root"

    template = resourceSpec.get("template")
    if isinstance(template, dict):
        # inline node template, add it to the spec
        tname = resourceSpec["template"].pop("name", rname)
        if pname and pname != "root":
            requirements = template.setdefault("requirements", [])
            for req in requirements:
                if "host" in req:
                    break  # don't mess with this
            else:
                requirements.append(dict(host=pname))
        nodeSpec = target.template.topology.add_template(tname, template)
        if not isinstance(nodeSpec, NodeSpec):
            return None
        resourceSpec["template"] = nodeSpec.name

    if resourceSpec.get("readyState") and "created" not in resourceSpec:
        # setting "created" to the target's key indicates that
        # the target is responsible for deletion
        # if "created" is not defined, set it if readyState is set
        resourceSpec["created"] = target.key

    if "parent" not in resourceSpec and "template" in resourceSpec:
        tname = resourceSpec["template"]
        nodeSpec = target.template.topology.get_template(tname)
        if not nodeSpec:
            raise UnfurlError(
                f'Can not find template "{tname}" when trying to create instance "{rname}".'
            )
        parent, parent_template = find_parent_resource(
            cast(TopologyInstance, target.root), nodeSpec
        )
        if not parent:
            raise UnfurlError(
                f"could not find parent instance {parent_template and parent_template.name} for child {nodeSpec.name}"
            )
    else:
        parent = target.root
    # note: if resourceSpec[parent] is set it overrides the parent keyword
    assert parent
    return _manifest.create_node_instance(
        rname, cast(dict, resourceSpec), parent=parent
    )


def _maybe_mock(iDef, template):
    if not os.getenv("UNFURL_MOCK_DEPLOY"):
        return iDef
    mock = _find_implementation("Mock", iDef.name, template)
    if mock:
        return mock
    # mock operation not found, so patch iDef
    if not isinstance(iDef.implementation, dict):
        # it's a string naming an artifact
        iDef.implementation = dict(primary=iDef.implementation)
    iDef.implementation["className"] = "unfurl.configurator.MockConfigurator"
    return iDef


def get_success_status(workflow) -> Optional[Status]:
    if workflow == "deploy":
        return Status.ok
    elif workflow == "stop":
        return Status.pending
    elif workflow == "undeploy":
        return Status.absent
    return None


def _find_operation(interface, action, resource, inputs):
    iDef = _find_implementation(interface, action, resource.template)
    if iDef and iDef.name != "default":
        iDef = _maybe_mock(iDef, resource.template)
        assert iDef
        # merge inputs
        if inputs and iDef.inputs:
            cls = getattr(iDef.inputs, "mapCtor", iDef.inputs.__class__)
            inputs = cls(iDef.inputs, **inputs)
        else:
            inputs = iDef.inputs or inputs or {}
        if iDef.invoke:
            # replace iDef with iDef.invoke
            # get the implementation from the operation specified with the "invoke" key
            iinterface, sep, iaction = iDef.invoke.rpartition(".")
            iDef = _find_implementation(iinterface, iaction, resource.template)
            if iDef:
                if iDef.inputs:
                    cls = getattr(iDef.inputs, "mapCtor", iDef.inputs.__class__)
                    inputs = cls(iDef.inputs, **inputs)
                iDef.invoker = action  # type: ignore[assignment]
    return iDef, inputs


def create_task_request(
    jobOptions: "JobOptions",
    operation: str,
    resource: "EntityInstance",
    reason: Optional[str] = None,
    inputs: Optional[Dict[str, Any]] = None,
    startState=None,
    operation_host=None,
    skip_filter=False,
) -> Optional[TaskRequest]:
    """implementation can either be a named artifact (including a python configurator class),
    or a file path"""
    interface, sep, action = operation.rpartition(".")
    iDef, inputs = _find_operation(interface, action, resource, inputs)

    kw: Optional[ConfigurationSpecKeywords] = None
    if iDef:
        assert inputs is not None
        kw = _get_config_spec_args_from_implementation(
            iDef,
            inputs,
            resource.template,
            operation_host,
            jobOptions.dryrun,
            root=resource.root,
        )
    if kw:
        kw["interface"] = interface
        if reason:
            name = f"for {reason}: {interface}.{action}"
            if reason == jobOptions.workflow:
                # set the task's workflow instead of using the default ("deploy")
                kw["workflow"] = reason
        else:
            name = f"{interface}.{action}"
        configSpec = ConfigurationSpec(name, **kw)
        logger.debug(
            "creating configuration %s with %s for %s: %s",
            configSpec.name,
            (
                tuple(f"{n}: {str(v)[:50]}" for n, v in configSpec.inputs.items())
                if configSpec.inputs
                else ()
            ),
            resource.name,
            reason or action,
        )
    else:
        if DEBUG_EX:
            errorMsg = f'unable to find an implementation for operation "{action}" on node "{resource.template.name}"'
            logger.trace(errorMsg)
        return None

    if not startState and iDef:
        startState = iDef.entry_state
    req = TaskRequest(configSpec, resource, reason or action, startState=startState)
    if skip_filter:
        return req
    else:
        return filter_task_request(jobOptions, req)


def set_default_command(
    kw: ConfigurationSpecKeywords, implementation: str
) -> ConfigurationSpecKeywords:
    inputs = kw.get("inputs") or {}
    if not implementation:
        implementation = inputs.get("cmd", "")
        if not implementation:
            return kw

    # is it a shell script or a command line?
    shell = inputs.get("shell")
    if shell is None:
        # no special shell characters
        shell = not re.match(r"[\w.-]+\Z", implementation)

    operation_host = kw.get("operation_host")
    implementation = implementation.lstrip()
    if not operation_host or operation_host == "localhost":
        className = "unfurl.configurators.shell.ShellConfigurator"
        if shell:
            shellArgs: Dict[str, Any] = dict(command=implementation)
        else:
            shellArgs = dict(command=[implementation])
    else:
        className = "unfurl.configurators.ansible.AnsibleConfigurator"
        module = "shell" if shell else "command"
        playbookTask = dict(cmd=implementation)
        cwd = inputs.get("cwd")
        if cwd:
            playbookTask["chdir"] = cwd
        if shell and isinstance(shell, str):
            playbookTask["executable"] = shell
        shellArgs = dict(playbook=[{module: playbookTask}])

    kw["className"] = className
    if inputs:
        shellArgs.update(inputs)
    kw["inputs"] = shellArgs
    return kw


def _set_config_spec_args(
    kw: ConfigurationSpecKeywords,
    guessing: str,
    template: Optional[EntitySpec],
    base_dir: str,
    dry_run: bool,
    root: Optional[TopologyInstance] = None,
) -> Optional[ConfigurationSpecKeywords]:
    # if no artifact or className, an error
    artifact = kw.get("primary")
    className = kw.get("className")
    if not className:
        if not artifact and not guessing:  # malformed implementation
            if template:
                # if no template no need to warn, this is expected
                logger.error(
                    "No artifact or className set on operation for %s: %s",
                    template.name,
                    kw,
                )
            return None
        if artifact:
            execute_op = _find_implementation(
                "unfurl.interfaces.Executable", "execute", artifact, True
            )
            if execute_op and isinstance(execute_op.implementation, dict):
                execute_class = execute_op.implementation.get("className", "")
                if ":" in execute_class:
                    # the artifact has an execute operation that needs to be run
                    # so set this as the className so the DSLConfigurator runs it
                    if not execute_class.endswith(":run"):
                        # note: this can happen when converting the artifact's execute operation from python to yaml
                        # change render-time actions to "execute"
                        execute_class = execute_class.rpartition(":")[0] + ":execute"
                    className = execute_class
            if not className:
                className = artifact.properties.get("className")
            if not className and artifact.type != "tosca.artifacts.Root":
                # don't assume typed artifacts are shell commands
                tname = template and template.name or ""
                operation = kw.get("operation")
                # typed artifact needs classname
                kw["className"] = artifact.type
                kw["load_error"] = (
                    f'Artifact "{artifact.name}" of type {artifact.type} on operation "{operation}" for "{tname}" is not associated with a configurator.'
                )
                logger.error(kw["load_error"])
                return kw
    if not className:
        className = guessing
    assert className

    # load the configurator class
    if _names_a_file_class(className) and tosca.loader.get_safe_mode():
        # it runs the project's code with the task; a guess would run it as a command
        raise UnfurlError(f'Can\'t load configurator "{className}" in safe mode')
    try:
        if _names_a_file_class(className):
            klass = load_class_from_file(className, base_dir)
        elif ":" in className and len(shlex.split(className)) == 1:
            # its a dsl method, handle in ConfigurationSpec.create
            if dry_run and template:
                mock_op = _find_implementation(
                    "Mock", kw.get("operation") or "", template
                )
                if mock_op:
                    return _get_config_spec_args_from_implementation(
                        mock_op,
                        mock_op.inputs or {},
                        template,
                        kw.get("operation_host"),
                        root=root,
                    )
            kw["className"] = className
            return kw
        else:
            klass = lookup_class(className)
    except Exception:
        klass = None
        if guessing:
            logger.debug(
                "exception instantiating %s while guessing at operation implementation",
                className,
                exc_info=True,
            )
        else:
            raise UnfurlError(f"exception while instantiating {className}")

    # invoke configurator classmethod to give configurator a chance to customize configspec (e.g. add dependencies)
    if klass:
        kw["className"] = f"{klass.__module__}.{klass.__name__}"
        if template:
            if dry_run and not klass.get_dry_run(kw.get("inputs", {}), template):  # type: ignore
                mock_op = _find_implementation(
                    "Mock", kw.get("operation") or "", template
                )
                if mock_op:
                    return _get_config_spec_args_from_implementation(
                        mock_op,
                        mock_op.inputs or {},
                        template,
                        kw.get("operation_host"),
                        root=root,
                    )
            return klass.set_config_spec_args(kw, template)  # type: ignore
        else:
            return kw
    elif guessing:
        # otherwise assume it's a shell command line
        logger.debug("interpreting 'implementation' as a shell command: %s", guessing)
        return set_default_command(kw, guessing)
    else:
        # error couldn't resolve className
        kw["className"] = className
        kw["load_error"] = f"could not find configurator class: {className}"
        logger.warning(kw["load_error"])
        return kw


def _names_a_file_class(className: str) -> bool:
    """Whether ``className`` names a class in a file, as ``file.py#Class``."""
    try:
        return "#" in className and len(shlex.split(className)) == 1
    except ValueError:  # unbalanced quotes
        return False


def _is_abstract_artifact(artifact: ArtifactSpec) -> bool:
    if not artifact.is_compatible_type("unfurl.artifacts.Executable"):
        return False
    execute_op = _find_implementation(
        "unfurl.interfaces.Executable", "execute", artifact, True
    )
    return bool(not execute_op or not execute_op.implementation)


def _resolve_implementation_artifact(
    template: EntitySpec,
    artifact_tpl: Union[str, Dict[str, str], Artifact],
    base_dir: str,
    predefined: bool,
    root: Optional[TopologyInstance],
) -> Optional[ArtifactSpec]:
    """
    Helper function that first checks if artifactTpl is a dict with "type" key.
    If it is, use iter_all_artifacts() to find an artifact with compatible type.
    If none are found, then call find_or_create_artifact() as before.
    """
    if isinstance(artifact_tpl, Artifact):
        artifact = ArtifactSpec(artifact_tpl, template)
        if artifact_tpl.stub:  # only an artifact type was declared
            artifact_type = artifact.type
            # Search through all artifacts for one with compatible type
            candidate: Optional[ArtifactSpec] = None
            for artifact in template.iter_all_artifacts():
                if artifact.is_compatible_type(artifact_type):
                    if root is None:
                        return artifact

                    if interface_requirements_ok(root, artifact):
                        if artifact.get_interface_requirements():  # more specific
                            if (
                                not candidate
                                or not candidate.get_interface_requirements()
                            ):
                                candidate = artifact
                            elif candidate:
                                break  # conflict
                        elif candidate:
                            if not candidate.get_interface_requirements():
                                break  # conflict
                            # else less specific than candidate
                        else:
                            candidate = artifact
            else:  # no break
                if not candidate:
                    return None
                artifact = candidate
                if artifact.parentNode is not template:
                    # found in a LocalRepository, create copy for this template
                    tpl = artifact.toscaEntityTemplate.entity_tpl.copy()
                    tpl["name"] = artifact.name
                    artifact = ArtifactSpec(tpl, template)
                    template.artifacts[artifact.name] = artifact
                return artifact
            logger.error(
                "Found multiple compatible artifacts for type %s: %s and %s",
                artifact_type,
                candidate.name,
                artifact.name,
            )
            return None
    else:
        artifact = template.find_or_create_artifact(artifact_tpl, base_dir, predefined)
    if artifact:
        if root is not None and not interface_requirements_ok(root, artifact):
            return None
    return artifact


def _get_config_spec_args_from_implementation(
    iDef: OperationDef,
    inputs: Dict[str, Any],
    template: Optional[EntitySpec],
    operation_host: Optional[str],
    dry_run: bool = False,
    safe_mode: bool = False,
    parse_dependencies: bool = True,
    root: Optional[TopologyInstance] = None,
) -> Optional[ConfigurationSpecKeywords]:
    # if template is omitted artifacts aren't resolved
    implementation = iDef.implementation
    assert iDef.name
    kw: ConfigurationSpecKeywords = {
        "operation": getattr(iDef, "invoker", iDef.name),
        "inputs": inputs,
        "outputs": iDef.outputs,
        "operation_host": operation_host,
        "entry_state": iDef.entry_state,
        "input_defs": iDef.get_declared_inputs(),
        "output_defs": iDef.get_declared_outputs(),
        "metadata": iDef.metadata,
    }
    if iDef.metadata:
        kw["arguments"] = iDef.metadata.get("arguments")
    artifactTpl: Union[str, dict, Artifact, None] = None
    dependencies = None
    predefined = False
    guessing = ""
    if implementation == "safe_mode" and not safe_mode:
        # "safe_mode" is a special value that is used for implementation when generating TOSCA YAML in safe mode.
        kw["className"] = implementation
        kw["load_error"] = (
            f'Operation "{iDef.name}" was converted from Python in safe mode, which leaves out what it does.'
            " Delete the generated YAML file to convert it again."
        )
        logger.error(kw["load_error"])
        return kw
    if isinstance(implementation, dict):
        # operation_instance = find_operation_host(
        #     target, implementation.get("operation_host") or operation_host
        # )
        for name, value in implementation.items():
            if name == "primary":
                artifactTpl = iDef.primary or value
                predefined = True
            elif name == "dependencies":
                dependencies = value
            elif name in get_annotations(ConfigurationSpecKeywords):
                # sets operation_host, environment, timeout, className, etc.
                kw[name] = value  # type: ignore
    elif isinstance(implementation, str):
        if check_class_registry(implementation):
            kw["className"] = implementation
        else:
            # "either because it refers to a named artifact specified in the artifacts section of a type or template,
            # or because it represents the name of a script in the CSAR file that contains the definition."
            artifactTpl = implementation
            # operation_instance = find_operation_host(target, operation_host)

    # if not operation_instance:
    #     operation_instance = operation_instance or target.root
    base_dir = getattr(iDef.value, "base_dir", iDef._source)
    if not base_dir:
        base_dir = getattr(iDef.ntype.defs, "base_dir", None)
        if not base_dir:
            base_dir = template.base_dir if template else "."
    kw["base_dir"] = base_dir
    artifact: Optional[ArtifactSpec] = None
    if artifactTpl:
        if template:
            artifact = _resolve_implementation_artifact(
                template, artifactTpl, base_dir, predefined, root
            )
            if artifact:
                guessing = artifact.file
        else:
            if isinstance(artifactTpl, str):
                guessing = artifactTpl
            elif isinstance(artifactTpl, Artifact):
                artifact = ArtifactSpec(artifactTpl)
            else:
                guessing = artifactTpl.get("file") or ""
    kw["primary"] = artifact
    if artifact and artifact.dependencies:
        dependencies = set(artifact.dependencies + (dependencies or []))
    if dependencies:
        if template and parse_dependencies:
            kw["dependencies"] = [
                dep
                for dep in [
                    _resolve_implementation_artifact(
                        template, artifactTpl, base_dir, True, root
                    )
                    for artifactTpl in dependencies
                ]
                if dep
            ]
        else:
            kw["dependencies"] = dependencies
    else:
        kw["dependencies"] = []

    if safe_mode:
        return kw
    return _set_config_spec_args(kw, guessing, template, base_dir, dry_run, root)
