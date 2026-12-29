# Copyright (c) 2020 Adam Souzis
# SPDX-License-Identifier: MIT
"""
This module defines the core model and implements the runtime operations of the model.

The state of the system is represented as a collection of Instances.
Each instance have a status; attributes that describe its state; and a TOSCA template
which describes its capabilities, relationships and available interfaces for configuring and interacting with it.
"""

from datetime import datetime
import os
from typing import (
    Any,
    Dict,
    Iterable,
    Iterator,
    List,
    Literal,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    Union,
    TYPE_CHECKING,
    cast,
    NewType,
    AnyStr,
)
from typing_extensions import Required, TypedDict
from collections.abc import Mapping

from ansible.parsing.dataloader import DataLoader

from toscaparser.relationship_template import RelationshipTemplate

from .projectpaths import File

from .util import UnfurlError, load_class, to_enum, make_temp_dir, ChainMap
from .result import ChangeRecord, ResourceRef, ChangeAware, ResultsMap, serialize_value

from .support import (
    AttributeManager,
    Defaults,
    Imports,
    Status,
    Priority,
    NodeState,
    Templar,
)
from .spec import (
    EntitySpec,
    CapabilitySpec,
    RelationshipSpec,
    NodeSpec,
    TopologyInputsSpec,
    TopologySpec,
    ArtifactSpec,
)
from .logs import getLogger
from toscaparser.nodetemplate import NodeTemplate

if TYPE_CHECKING:
    from unfurl.configurator import Dependency, TaskView
    import toscaparser.repositories
    from .yamlmanifest import YamlManifest


logger = getLogger("unfurl")


InstanceKey = NewType("InstanceKey", str)


class Operational(ChangeAware):
    """
    This is an abstract base class for Jobs, Resources, and Configurations all have a Status associated with them
    and all use the same algorithm to compute their status from their dependent resources, tasks, and configurations
    """

    # XXX3 add repairable, messages?
    name: str = ""

    # core properties to override
    @property
    def priority(self) -> Priority:
        return Defaults.shouldRun

    @property
    def local_status(self) -> Optional[Status]:
        return Status.unknown

    @property
    def state(self) -> NodeState:
        return NodeState.initial

    def has_state(self, state: NodeState) -> bool:
        if state == NodeState.initial:
            return True
        if self.state is None:
            # self.state is sometimes None even though it shouldn't be
            return False  # type: ignore[unreachable]
        if state == NodeState.error or self.state == NodeState.error:
            return self.state == state
        if state < NodeState.stopping:
            if self.state < NodeState.stopping:
                # progressive states on both sides
                return self.state >= state
            elif self.state in [NodeState.stopping, NodeState.stopped]:
                if state < NodeState.starting:
                    # created, configured, etc. still true even if node is stopped
                    return True
            else:
                assert (
                    self.state in [NodeState.deleting, NodeState.deleted]
                    and state < NodeState.stopping
                ), (self.state.name, state.name)
                return False
        if self.state > NodeState.stopping:
            assert state >= NodeState.stopping
            return self.state >= state
        return False

    def get_operational_dependencies(self) -> Iterable["Operational"]:
        """
        Return an iterator of `Operational` objects that this instance directly depends on to be operational.
        """
        return ()

    def get_operational_dependents(self) -> Iterable["Operational"]:
        """
        Return an iterator of `Operational` objects that directly depend on this instance to be operational.
        """
        return ()

    @property
    def manual_override_status(self) -> Optional[Status]:
        return None

    # derived properties:
    @property
    def operational(self) -> bool:
        return self.status == Status.ok or self.status == Status.degraded

    @property
    def active(self) -> bool:
        # if task.target.has_state(NodeState.created):
        # unknown, ok, degraded
        if self.state and self.state > NodeState.initial:
            return self.has_state(NodeState.created)
        return self.status <= Status.error

    @property
    def present(self) -> bool:
        return self.local_status in [Status.ok, Status.degraded, Status.error]

    @property
    def missing(self) -> bool:
        return self.status == Status.pending or self.status == Status.absent

    def _status(self, seen) -> Status:
        """
        Return the effective status, considering first the local readyState and
        then the aggregate status' of its dependencies (see `aggregate_status()`
        and `get_operational_dependencies()`).

        If the local_status is non-operational, that takes precedence.
        Otherwise the local_status is compared with its aggregate dependent status
        and worser value is choosen.
        """
        status: Optional[Status]
        if self.manual_override_status is not None:
            status = self.manual_override_status
            if status >= Status.error:
                return status
        else:
            status = self.local_status

        if not status:
            return Status.unknown

        if status == Status.error or status == Status.absent:
            # return error, or absent
            return status

        dependentStatus = self.aggregate_status(
            self.get_operational_dependencies(), seen
        )

        if self.is_computed():
            # if local_status is a no op (status purely determined by dependents) set to ok
            status = Status.ok

        if dependentStatus is None:
            # ok + None = ok, which makes sense, since it has no dependendents
            return status  # return local status
        else:
            # local status is ok, degraded
            return max(status, dependentStatus)

    @property
    def status(self) -> Status:
        return self._status({id(self): self})

    @property
    def required(self) -> bool:
        return self.priority == Priority.required

    # `lastConfigChange` indicated the last configuration change applied to the instance.
    # `lastStateChange` is last observed change to the internal state of the instance. This may be reflected in attributes of the instance or completely opaque to the service template's model.

    # The computed attribute `lastChange` is whichever of the above two attributes are more recent.

    @property
    def last_state_change(self) -> Optional[str]:
        return None

    @property
    def last_config_change(self) -> Optional[str]:
        return None

    @property
    def last_change(self) -> Optional[str]:
        if not self.last_state_change:
            return self.last_config_change
        elif not self.last_config_change:
            return self.last_state_change
        else:
            return max(self.last_state_change, self.last_config_change)

    def has_changed(self, changeset: Optional["ChangeRecord"]) -> bool:
        # if changed since the last time we checked
        if not self.last_change:
            return False
        if not changeset:
            return True
        return self.last_change > changeset.changeId

    def is_computed(self) -> bool:
        return False

    @staticmethod
    def aggregate_status(
        statuses: Iterable["Operational"], seen: Dict[int, "Operational"]
    ) -> Optional[Status]:
        """
        Returns: ok, degraded, pending or None

        If there are no instances, return None
        If any required are not operational, return pending or error
        If any other are not operational or degraded, return degraded
        Otherwise return ok.
        (Instances with priority set to "ignore" are ignored.)
        """
        # error if a configuration is required and not operational
        # error if a non-configuration managed child resource is required and not operational
        # degraded if non-required configurations and resources are not operational
        #          or required configurations and resources are degraded
        # ok otherwise

        # any required is pending then aggregate is pending
        # otherwise just set to degraded
        aggregate = None
        for status in statuses:
            assert isinstance(status, Operational), status
            if aggregate is None:
                aggregate = Status.ok
            if status.priority == Priority.ignore:
                continue
            if id(status) in seen:
                logger.trace(
                    f"Circular operational dependency when checking status: {status} already in {seen}",
                    extra=dict(log_once=True),
                )
                continue
            seen[id(status)] = status
            _status = status._status(seen)
            operational = _status == Status.ok or _status == Status.degraded
            if status.required and not operational:
                if _status == Status.pending:
                    aggregate = Status.pending
                else:
                    aggregate = Status.error
                    break
            else:
                if aggregate <= Status.degraded:
                    if not operational or _status == Status.degraded:
                        aggregate = Status.degraded
        return aggregate


class OperationalInstance(Operational):
    """
    A concrete implementation of Operational
    """

    _lastStatus: Optional[Status] = None

    def __init__(
        self,
        status: Optional[Union["OperationalInstance", int, str]] = None,
        priority: Optional[Union[int, str, Priority]] = None,
        manualOveride: Optional[Union["OperationalInstance", int, str]] = None,
        lastStateChange: Optional[str] = None,
        lastConfigChange: Optional[str] = None,
        state: NodeState = None,
    ) -> None:
        if isinstance(status, OperationalInstance):
            self._localStatus: Optional[Status] = status._localStatus
            self._manualOverideStatus: Optional[Status] = status._manualOverideStatus
            self._priority: Optional[Priority] = status._priority
            self._lastStateChange: Optional[str] = status._lastStateChange
            self._lastConfigChange: Optional[str] = status._lastConfigChange
            self._state: Optional[NodeState] = status._state
            self.dependencies: List["Operational"] = status.dependencies
        else:
            self._localStatus = to_enum(Status, status)
            self._manualOverideStatus = to_enum(Status, manualOveride)
            self._priority = to_enum(Priority, priority)
            self._lastStateChange = lastStateChange
            self._lastConfigChange = lastConfigChange
            self._state = state
            self.dependencies = []
        # self.repairable = False # XXX3
        # self.messages = [] # XXX3

    def get_operational_dependencies(self) -> Iterable["Operational"]:
        return self.dependencies

    def __local_status():  # type: ignore
        doc = "The local_status property."

        def fget(self: "OperationalInstance") -> Optional[Status]:
            return self._localStatus

        def fset(self: "OperationalInstance", value: Status) -> None:
            self._localStatus = value

        def fdel(self: "OperationalInstance") -> None:
            del self._localStatus

        return locals()

    local_status: Optional[Status] = property(**__local_status())  # type: ignore

    def __manual_override_status() -> Dict[str, Any]:  # type: ignore
        doc = "The manualOverideStatus property."

        def fget(self: "OperationalInstance") -> Optional[Status]:
            return self._manualOverideStatus

        def fset(self: "OperationalInstance", value: Status) -> None:
            self._manualOverideStatus = value

        return locals()

    manual_override_status: Optional[Status] = property(**__manual_override_status())  # type: ignore

    def __priority():  # type: ignore
        doc = "The priority property."

        def fget(self: "OperationalInstance") -> Optional[Priority]:
            return self._priority

        def fset(self: "OperationalInstance", value):  # type: ignore
            self._priority = to_enum(Priority, value)

        return locals()

    priority: Optional[Priority] = property(**__priority())  # type: ignore

    @property
    def last_state_change(self) -> Optional[str]:
        return self._lastStateChange

    @property
    def last_config_change(self) -> Optional[str]:
        return self._lastConfigChange

    def __state():  # type: ignore
        doc = "The state property."

        def fget(self: "OperationalInstance") -> Optional[NodeState]:
            return self._state

        def fset(self: "OperationalInstance", value):  # type: ignore
            self._state = to_enum(NodeState, value)

        return locals()

    state: Optional[NodeState] = property(**__state())  # type: ignore


class _ChildResources(Mapping):
    def __init__(self, resource: "HasInstancesInstance"):
        self.resource = resource

    def __getitem__(self, key):
        return self.resource.find_instance(key)

    def __iter__(self):
        return iter(r.name for r in self.resource.get_self_and_descendants())

    def __len__(self):
        return len(tuple(self.resource.get_self_and_descendants()))


class StoredStep(TypedDict, total=False):
    """A pending step as its instance stores it, under its operation's ``Interface.operation`` key."""

    step_id: Required[str]
    changeId: str
    kind: str
    workflow: Optional[str]
    instructions: str
    outputs_schema: Optional[dict]


class ListedStep(StoredStep, total=False):
    """A pending step as commands list it: it names its target, interface and operation."""

    target: Required[str]
    interface: Required[str]
    operation: Required[str]


class EntityInstance(OperationalInstance, ResourceRef):
    # Operational's status, then an instance's own
    _query_properties = ResourceRef._query_properties | frozenset(
        (
            "priority",
            "local_status",
            "state",
            "manual_override_status",
            "operational",
            "active",
            "present",
            "missing",
            "status",
            "required",
            "last_state_change",
            "last_config_change",
            "last_change",
            "apex",
            "artifacts",
            "attributes",
            "created",
            "customized",
            "deployment",
            "names",
            "nested_key",
            "nested_name",
            "owner",
            "protected",
            "repository",
            "shadow",
            "template",
            "tosca_id",
            "tosca_name",
            "type",
            "uri",
        )
    )

    attributeManager: Optional[AttributeManager] = None
    created: Optional[Union[Literal[False], str]] = None
    protected: Optional[bool] = None
    customized: Optional[Union[bool, str]] = None
    # steps handed out by waiting operations, keyed by "Interface.operation"
    pending_steps: Optional[Dict[str, StoredStep]] = None
    imports: Optional[Imports] = None
    imported: Optional[str] = None
    _baseDir = ""
    templateType = EntitySpec  # must defined by subtype
    parentRelation = ""
    proxy = None

    def __init__(
        self,
        name="",
        attributes=None,
        parent: Optional["EntityInstance"] = None,
        template=None,
        status=Status.ok,
    ):
        # default to Status.ok because that has the semantics of only relying on dependents
        # note: NodeInstances always a explicit status and so instead default to unknown
        OperationalInstance.__init__(self, status)
        self.name = name
        self._attributes = attributes or {}
        self.parent = parent
        if parent and self.parentRelation:
            p = getattr(parent, self.parentRelation)
            p.append(self)

        self.template: EntitySpec = template or self.templateType(
            None, cast(TopologySpec, None)
        )
        assert isinstance(self.template, self.templateType)
        self._properties: Dict[str, Any] = {}

    @property
    def repository(self) -> Optional["toscaparser.repositories.Repository"]:
        return None

    def _get_prop(self, name):
        # hack because `.repository` isn't a ResourceRef and so can't be evaluated in expressions
        if name == ".repository":
            if self.repository:
                return self.repository.tpl
            else:
                return None
        elif name == ".type":
            return self.template._get_prop(name)
        else:
            return super()._get_prop(name)

    def _resolve(self, key):
        # force resolve, might return a Result
        return self.attributes._getresult(key)

    def __getitem__(self, key):
        # allow attribute access in jinja2 templates
        return self.names[key]

    def query(self, expr, vars=None, wantList=False, trace=None):
        from .eval import Ref, context_for

        return Ref(expr).resolve(context_for(self, vars=vars, trace=trace), wantList)

    def out_of_sync(self):
        instance_keys = set(self._properties)
        template_keys = set(self.template.properties)
        if instance_keys - template_keys:
            # deleted properties (missing in template)
            return instance_keys - template_keys
        template_props = ResultsMap(self.template.properties, self)
        instance_props = ResultsMap(self._properties, self)  # serialized values
        instance_attrs = ResultsMap(self._attributes, self)  # serialized values
        overridden = set(self._attributes) & template_keys
        for key in overridden:
            # attribute overrides property and is different
            if instance_attrs[key] != template_props[key]:  # evaluates
                return key
        # check if previously evaluated, non-overridden properties have changed
        for key in instance_keys - overridden:
            if instance_props[key] != template_props[key]:  # evaluates
                # property changed since last save
                return key
        return False

    def __priority():  # type: ignore
        doc = "The priority property."

        def fget(self) -> Optional[Priority]:
            if self._priority is None and self.template:
                return Priority.required if self.template.required else Priority.ignore
            else:
                return self._priority

        def fset(self, value):  # type: ignore
            self._priority = to_enum(Priority, value)

        return locals()

    priority: Optional[Priority] = property(**__priority())  # type: ignore

    def __local_status():  # type: ignore
        doc = "The working_dir property."

        def fget(self):
            return self._localStatus

        def fset(self, value):
            if self.root.attributeManager:
                self.root.attributeManager.set_status(self, value)
            self._localStatus = value

        def fdel(self):
            del self._localStatus

        return locals()

    local_status: Optional[Status] = property(**__local_status())  # type: ignore

    def get_operational_dependencies(self) -> Iterable[Operational]:
        if self.parent and self.parent is not self.root:
            yield self.parent

        for d in self.dependencies:
            yield d

    def is_computed(self) -> bool:
        return self.template.aggregate_only()

    def was_deleted(self) -> bool:
        """Whether a job deleted it, and it didn't just go missing."""
        if self.shadow:
            return self.shadow.was_deleted()
        return self.local_status == Status.absent and self.state == NodeState.deleted

    def is_managed(self) -> bool:
        return isinstance(self.created, str) and not ChangeRecord.is_change_id(
                self.created
            )

    @property
    def key(self) -> InstanceKey:
        assert self.parent and self.parentRelation
        return cast(
            InstanceKey, f"{self.parent.key}::.{self.parentRelation[1:]}::{self.name}"
        )

    def as_ref(self, options=None):
        return {"eval": self.key}

    @property
    def tosca_id(self):
        return self.key

    @property
    def tosca_name(self) -> str:
        return self.template.name

    @property
    def type(self) -> str:
        return self.template.type

    @property
    def base_dir(self):
        if self.shadow:
            return self.shadow.base_dir
        else:
            return self.root._baseDir

    @property
    def owner(self) -> "EntityInstance":
        return self

    @property
    def _manifest(self) -> Optional["YamlManifest"]:
        import_resolver = self.template.spec.import_resolver
        if import_resolver:
            return cast(Optional["YamlManifest"], import_resolver.manifest)
        return None

    @property
    def uri(self) -> str:
        manifest = self._manifest
        if not manifest:
            return "#" + self.nested_key
        if "#" in manifest.uri:
            return manifest.uri + "?" + self.nested_key
        else:
            return manifest.uri + "#" + self.nested_key

    @property
    def deployment(self) -> str:
        manifest = self._manifest
        return manifest.deployment if manifest else ""

    @property
    def artifacts(self):
        return {}

    def get_attribute_manager(self) -> AttributeManager:
        if not self.apex.attributeManager:
            if not self.attributeManager:
                # inefficient but create a local one for now
                self.attributeManager = AttributeManager()
            return self.attributeManager
        return self.apex.attributeManager

    @property
    def attributes(self) -> ResultsMap:
        """attributes are live values but attributes._attributes will be the serialized value"""
        return self.get_attribute_manager().get_attributes(self)

    @property
    def names(self):
        return self.attributes

    def get_default_relationships(
        self, relation: Optional[str] = None
    ) -> List["RelationshipInstance"]:
        return self.root.get_default_relationships(relation)

    @property
    def shadow(self) -> Optional["EntityInstance"]:
        # shadowed node from an external manifest or a nested topology
        if self.imported:
            imports = self.root.imports
            if imports and self.imported in imports:
                return imports[self.imported].external_instance
            else:
                raise UnfurlError(
                    f'could not find imported instance "{self.imported}" for local instance "{self.name}"'
                )
        return None

    def is_external_shadow(self) -> bool:
        # if it starts with ":" its from a nested topology (see `Imports`)
        return bool(self.imported and not self.imported.startswith(":"))

    @property
    def nested_name(self) -> str:
        if self.template.topology.substitute_of:
            return self.template.topology.substitute_of.nested_name + ":" + self.name
        return self.name

    @property
    def nested_key(self) -> InstanceKey:
        # key() is relative to a topology (starts with ::)
        # nested_key() relative to the apex (starts with :::)
        if self.template.topology.substitute_of:
            return cast(
                InstanceKey,
                f":::{self.template.topology.substitute_of.nested_name}:{self.key.lstrip(':')}",
            )
        return cast(InstanceKey, ":" + self.key)

    @property
    def readonly(self) -> bool:
        return bool(self.imported)  # imported instances are readonly

    @property
    def apex(self) -> "TopologyInstance":
        if isinstance(self.root, TopologyInstance):
            if self.root.parent_topology:
                return self.root.parent_topology.apex
        return cast(TopologyInstance, self.root)

    @property
    def environ(self) -> Dict[str, str]:
        # nested topologies share the outermost topology's environment
        return self.apex._environ

    def validate(self) -> None:
        """
        Raises UnfurlValidationError on failure.
        """
        if self.shadow:
            self.shadow.validate()
        elif self.template:
            self.template.validate()

    def __eq__(self, other):
        if self is other:
            return True
        if self.__class__ != other.__class__:
            return False
        if self.root is not other.root:
            if self.shadow and self.shadow == other:
                return True
            if other.shadow and other.shadow == self:
                return True
            else:
                return False
        if not self.last_change:
            # only support equality if resource has a changeid
            return False
        return self.last_change == other.last_change and self.key == other.key

    def __getstate__(self):
        state = self.__dict__.copy()
        # Remove the unpicklable entries.
        if state.get("_templar"):
            del state["_templar"]
        if state.get("_interfaces"):
            state["_interfaces"] = {}
        if "attributeManager" in state:
            del state["attributeManager"]
        if "proxy" in state:
            del state["proxy"]
        # don't write environment variables to disk, YamlManifest._restore() resets them
        if "_environ" in state:
            state["_environ"] = {}
        if "_saved_environs" in state:
            state["_saved_environs"] = []
        return state

    def __repr__(self):
        return f"{self.__class__.__name__}('{self.nested_key}')"


class Leftover(NamedTuple):
    """An instance that a job created and that may still exist, but whose template is missing."""

    name: str  # its nested name
    template: str
    status: Status
    priority: Optional[str]


def _find_leftovers(
    orphans: Dict[str, Dict[str, Any]], topology_name: str
) -> Iterator[Leftover]:
    """Find leftovers in the saved status of instances whose templates are missing."""
    for name, saved in orphans.items():
        nested_name = topology_name + name
        ready = saved.get("readyState")
        local = ready.get("local") if isinstance(ready, Mapping) else ready
        status = to_enum(Status, local)
        created = saved.get("created")
        # if another instance created it, it's gone when that one is
        by_job = created is True or ChangeRecord.is_change_id(created)
        if by_job and status is not None and status != Status.absent:
            template = saved.get("template", name)
            yield Leftover(nested_name, template, status, saved.get("priority"))
        yield from _find_leftovers(saved.get("instances") or {}, topology_name)
        nested = saved.get("substitution") or {}
        yield from _find_leftovers(nested.get("instances") or {}, nested_name + ":")


class HasInstancesInstance(EntityInstance):
    _query_properties = EntityInstance._query_properties | frozenset(
        (
            "descendants",
            "instances",
            "requirements",
        )
    )

    parentRelation = "instances"

    def __init__(
        self, name="", attributes=None, parent=None, template=None, status=None
    ):
        if parent:
            # only node instances have unique names
            if parent.root.find_resource(name):
                raise UnfurlError(
                    f'can not create node instance "{name}", its name is already in use'
                )

        self.instances: List[HasInstancesInstance] = []
        # the saved status of its child instances whose templates are missing
        self.orphans: Dict[str, Dict[str, Any]] = {}
        EntityInstance.__init__(self, name, attributes, parent, template, status)
        if self.root is self:
            self._all = _ChildResources(self)
            self._templar = Templar(DataLoader())
            self._environ = os.environ.copy()

    @property
    def key(self) -> InstanceKey:
        return cast(InstanceKey, f"::{self.name}")

    def get_leftovers(self) -> List[Leftover]:
        """The leftovers directly on this instance, and the ones on those."""
        outer = self.template.topology.substitute_of
        return list(_find_leftovers(self.orphans, outer.nested_name + ":" if outer else ""))

    def get_self_and_descendants(self) -> Iterator["HasInstancesInstance"]:
        "Recursive descendants including self"
        yield self
        for r in self.instances:
            yield from r.get_self_and_descendants()

    @property
    def descendants(self):
        return list(self.get_self_and_descendants())

    # XXX use find_instance instead and remove find_resource
    def find_resource(self, qualified_name) -> Optional["HasInstancesInstance"]:
        if qualified_name[:1] == ":":
            return cast(HasInstancesInstance, self.apex).find_resource(
                qualified_name[1:]
            )
        resourceid, sep, inner = qualified_name.partition(":")
        if self.name == resourceid:
            if inner:
                if self.shadow:
                    return self.shadow.root.find_resource(inner)
                return None
            return self
        for r in self.instances:
            child = r.find_resource(resourceid)
            if child:
                if inner:
                    if child.shadow:
                        return child.shadow.root.find_resource(inner)
                    return None
                return child
        return None

    find_instance = find_resource

    def find_instance_or_external(self, resourceid) -> Optional["HasInstancesInstance"]:
        instance = self.find_instance(resourceid)
        if instance:
            return instance
        instance = self.apex.find_instance(resourceid)
        if instance:
            return instance
        if self.imports:
            return self.imports.find_instance(resourceid)
        return None

    @property
    def requirements(self) -> List["RelationshipInstance"]:
        return []

    def get_requirements(
        self,
        match: Union[
            None, str, "NodeInstance", "ArtifactInstance", "CapabilityInstance", "RelationshipInstance"
        ],
    ) -> List["RelationshipInstance"]:
        if match is None:
            return self.requirements
        if isinstance(match, str):
            return [r for r in self.requirements if r.template.name == match]
        elif isinstance(match, NodeInstance):
            return [r for r in self.requirements if r.target == match]
        elif isinstance(match, CapabilityInstance):
            return [r for r in self.requirements if r.parent == match]
        elif isinstance(match, RelationshipInstance):
            return [r for r in self.requirements if r == match]
        elif isinstance(match, ArtifactInstance):
            return []
        else:
            raise UnfurlError(f'invalid match for get_requirements: "{match}"')

    def get_operational_dependents(self, seen=None):
        if seen is None:
            seen = set()
        for instance in self.instances:
            if id(instance) not in seen:
                seen.add(id(instance))
                yield instance


# both have occurrences
# only need to configure capabilities as required by a relationship
class CapabilityInstance(EntityInstance):
    _query_properties = EntityInstance._query_properties | frozenset(("relationships",))

    # 3.7.2 Capability definition p. 97
    # 3.8.1 Capability assignment p. 114
    parentRelation = "_capabilities"
    templateType = CapabilitySpec  # type: ignore
    _relationships: Optional[List["RelationshipInstance"]] = None

    @property
    def relationships(self) -> List["RelationshipInstance"]:
        if self._relationships is None:
            self._relationships = []
        assert isinstance(self.template, CapabilitySpec)
        if len(self._relationships) != len(self.template.relationships):
            # instantiate missing relationships (they are only added, never deleted)
            instantiated = {id(c.template) for c in self._relationships}
            for template in self.template.relationships:
                if id(template) not in instantiated:
                    rel = RelationshipInstance(
                        template.name, parent=self, template=template
                    )
                    assert rel in self._relationships
                    # find the node instance that uses this requirement

        return self._relationships

    @property
    def owner(self) -> EntityInstance:
        return self.parent or self

    @property
    def key(self) -> InstanceKey:
        # XXX implement something like _ChildResources to enable ::name instead of [.name]
        assert self.parent
        # an external shadow's "capabilities" are the external instance's
        relation = (
            "own_capabilities" if self.parent.is_external_shadow() else "capabilities"
        )
        return cast(
            InstanceKey, f"{self.parent.key}::.{relation}::[.name={self.name}]"
        )


class RelationshipInstance(EntityInstance):
    _query_properties = EntityInstance._query_properties | frozenset(
        (
            "capability",
            "source",
            "target",
        )
    )

    # 3.7.3 Requirements definition p. 99
    # 3.8.2 Requirements assignment p. 115
    parentRelation = "_relationships"
    templateType = RelationshipSpec  # type: ignore
    if TYPE_CHECKING:
        template = templateType()
    _source: Optional["NodeInstance"] = None

    def __init__(
        self,
        name="",
        attributes=None,
        parent=None,
        template=None,
        status=Status.pending,
    ):
        EntityInstance.__init__(self, name, attributes, parent, template, status)

    @property
    def target(self) -> Optional["NodeInstance"]:
        # parent is a capability, return it's parent (a Node)
        if self.parent and self.parent.parent:
            return cast(NodeInstance, self.parent.parent)
        else:
            return None

    @property
    def source(self) -> Optional["NodeInstance"]:
        if self._source is None:
            if self.template.source:
                sourceNode = self.root.get_root_instance(
                    self.template.source.toscaEntityTemplate
                ).find_instance(self.template.source.name)
                if sourceNode:
                    self._source = sourceNode
        return self._source

    @property
    def owner(self) -> EntityInstance:
        return self.source or self

    @property
    def capability(self) -> Optional[CapabilityInstance]:
        return cast(Optional[CapabilityInstance], self.parent)

    @property
    def key(self) -> InstanceKey:
        # XXX implement something like _ChildResources to enable ::name instead of [.name=name]
        if self.source:
            return cast(
                InstanceKey, f"{self.source.key}::.requirements::[.name={self.name}]"
            )
        elif not self.parent or self.parent is self.root:  # it's a default relationship
            return cast(InstanceKey, f"::.requirements::[.name={self.name}]")
        else:  # capability is parent
            return cast(
                InstanceKey, f"{self.parent.key}::.relationships::[.name={self.name}]"
            )

    def merge_props(self, matchfn, delete_if_none=False) -> Dict[str, str]:
        env: Dict[str, str] = {}
        capability = self.parent
        if capability:
            for name, val in matchfn(
                capability.template.find_props(capability.attributes)
            ):
                if val is None:
                    if delete_if_none:
                        env.pop(name, None)
                else:
                    env[name] = val
        for name, val in matchfn(self.template.find_props(self.attributes)):
            if val is None:
                if delete_if_none:
                    env.pop(name, None)
            else:
                env[name] = val
        return env

    def matches_target(self, capability: "CapabilityInstance") -> bool:
        """Does this relationship be apply to the capability we are trying to connect to (target)?"""
        rel_template = cast(RelationshipTemplate, self.template.toscaEntityTemplate)
        default_for = rel_template.default_for
        if not default_for:
            return False
        assert capability.parent
        nodeTemplate = capability.parent.template.toscaEntityTemplate
        if default_for == "SELF":
            # SELF finds the target from its source
            assert self.source
            default_for = self.source.name

        check_name = True
        if self.root != capability.root:
            # This connection was either imported or the capability is in a nested topology.
            # Check if the default_for target node is visible, either because it was imported or because it was mapped to the nested topology
            # if the default_for target was a top-level import don't switch to ANY
            if not self.root.imports or default_for not in self.root.imports:
                nested = cast(
                    TopologySpec, capability.root.template
                ).get_inner_node_replaced_by_outer_node(default_for)
                if nested:
                    default_for = nested.name
                else:
                    check_name = False

        # XXX defaultFor might be type, resolve to global
        if (
            default_for == RelationshipSpec.ANY
            or nodeTemplate.is_derived_from(default_for)
            or capability.template.toscaEntityTemplate.is_derived_from(default_for)
        ):
            return True

        if check_name:
            if default_for == nodeTemplate.name or default_for == capability.name:
                return True

        return False


class ArtifactInstance(EntityInstance):
    # not contents, which reads the artifact's file
    _query_properties = EntityInstance._query_properties | frozenset(
        (
            "artifact_dependencies",
            "deploy_path",
            "file",
            "intent",
            "order",
            "path",
            "permissions",
            "target",
        )
    )

    parentRelation = "_artifacts"
    templateType = ArtifactSpec  # type: ignore # XXX type error doesn't make sense
    if TYPE_CHECKING:
        template = ArtifactSpec({})

    def __init__(
        self, name="", attributes=None, parent=None, template=None, status=None
    ):
        EntityInstance.__init__(self, name, attributes, parent, template, status)

    @property
    def base_dir(self) -> str:
        base_dir = self.template.base_dir
        if not base_dir or base_dir == ".":
            return super().base_dir
        return base_dir

    @property
    def owner(self) -> EntityInstance:
        return self.parent or self

    @property
    def file(self) -> str:
        return cast(ArtifactSpec, self.template).file

    @property
    def path(self) -> Optional[str]:
        return cast(ArtifactSpec, self.template).get_path()

    @property
    def repository(self) -> Optional["toscaparser.repositories.Repository"]:
        # XXX add specially handling for this and file if contents is set?
        return cast(ArtifactSpec, self.template).repository

    @property
    def artifact_dependencies(self) -> Optional[List[Union[str, Dict[str, str]]]]:
        return cast(ArtifactSpec, self.template).dependencies

    @property
    def deploy_path(self) -> str:
        return self.attributes.get("deploy_path") or ""

    @property
    def intent(self) -> str:
        return self.attributes.get("intent") or ""

    @property
    def permissions(self) -> str:
        return self.attributes.get("permissions") or ""

    @property
    def target(self) -> str:
        return self.attributes.get("target") or ""

    @property
    def order(self) -> int:
        return self.attributes.get("order") or 0

    @property
    def contents(self) -> Union[str, bytes]:
        if "contents" in self.attributes:
            logger.trace(
                'getting inline contents for artifact "%s": %s',
                self.nested_key,
                self.attributes["contents"],
            )
            return self.attributes["contents"]
        external_val = cast(ArtifactSpec, self.template).as_value()
        if isinstance(external_val, File):
            return external_val.get_contents()
        else:
            return ""

    def as_import_spec(self):
        return self.template.as_import_spec()

    def get_operational_dependencies(self) -> Iterable["Operational"]:
        # skip dependency on the parent
        for d in self.dependencies:
            yield d

    def __repr__(self):
        return f"ArtifactInstance('{self.nested_name}')"


class NodeInstance(HasInstancesInstance):
    _query_properties = HasInstancesInstance._query_properties | frozenset(
        (
            "capabilities",
            "configured_by",
            "hosted_on",
            "own_capabilities",
            "sources",
            "targets",
        )
    )

    templateType = NodeSpec  # type: ignore

    def _get_prop(self, name: str) -> Any:
        if name in (".instances", ".descendants"):
            # deploying it creates these, so a render reading them waits for it
            self.get_attribute_manager().add_live_read(self, name)
        return super()._get_prop(name)

    if TYPE_CHECKING:
        template = templateType()

    def __init__(
        self, name="", attributes=None, parent=None, template=None, status=None
    ):
        if parent:
            # only node instances have unique names
            if parent.root.find_resource(name):
                raise UnfurlError(
                    f'can not create node instance "{name}", its name is already in use'
                )

        # next three may be initialized either by Manifest.createNodeInstance or by its property
        self._capabilities = []
        self._requirements: List["RelationshipInstance"] = []
        self._artifacts: List[ArtifactInstance] = []
        self._named_artifacts = None
        HasInstancesInstance.__init__(self, name, attributes, parent, template, status)

        self._interfaces = {}

    def _find_relationship(
        self, relationship: RelationshipSpec
    ) -> Optional[RelationshipInstance]:
        """
        Find RelationshipInstance that has the give relationship template
        """
        if not relationship.target and relationship.is_default_connection():
            def_rels = [
                rel
                for rel in cast(TopologyInstance, self.root).default_relationships
                if rel.template is relationship
            ]
            return def_rels[0] if def_rels else None
        # find the Capability instance that corresponds to this relationship template's capability
        if not relationship.capability or not relationship.target:
            return None
        targetNodeInstance = self.root.get_root_instance(
            relationship.target.toscaEntityTemplate
        ).find_resource(relationship.target.name)
        if not targetNodeInstance:
            logger.warning(
                f'target instance "{relationship.target.nested_name}" should have already been created -- is "{self.name}" out of sync with latest templates?',
                extra=dict(log_once=True),
            )
            return None
        assert isinstance(targetNodeInstance, NodeInstance)
        for cap in targetNodeInstance.own_capabilities:
            if cap.template is relationship.capability:
                for relInstance in cap.relationships:
                    if relInstance.template is relationship:
                        return relInstance
        return None

    def forget(self) -> None:
        """Remove this instance, and the requirements of other instances that target it."""
        for capability in self.capabilities:
            for rel in capability.relationships:
                source = rel.source
                if isinstance(source, NodeInstance):
                    source._requirements = [r for r in source._requirements if r is not rel]
        cast(HasInstancesInstance, self.parent).instances.remove(self)

    @property
    def requirements(self) -> List[RelationshipInstance]:
        assert isinstance(self.template, NodeSpec)
        if self.is_external_shadow():
            if self.template.tpl.get("requirements"):
                logger.warning(
                    f'Ignoring requirements defined on imported node template "{self.template.name}" with "select" directive, the imported node\'s requirements are used instead.'
                )
            return cast(NodeInstance, self.shadow).requirements
        if len(self._requirements) != len(self.template.requirements):
            # instantiate missing relationships (they are only added, never deleted)
            instantiated = {id(r.template) for r in self._requirements}
            for template in self.template.requirements:
                if not template.relationship:
                    continue
                if id(template.relationship) not in instantiated:
                    if not template.relationship.target:
                        rel = RelationshipInstance(
                            template.name,
                            parent=self.root,
                            template=template.relationship,
                        )
                        rel._source = self
                        self._requirements.append(rel)
                        continue
                    relInstance = self._find_relationship(template.relationship)
                    if not relInstance:
                        logger.warning(
                            f'can not find relation instance for requirement "{template.name}" on node "{self.name}"',
                            extra=dict(log_once=True),
                        )
                        continue
                    assert template.relationship is relInstance.template, (
                        template.relationship,
                        relInstance.template,
                    )
                    assert relInstance.template.source
                    assert (
                        self.template.nested_name
                        == relInstance.template.source.nested_name
                        or self.template.topology.substitute_of
                        is relInstance.template.source
                        or self.template
                        is relInstance.template.source.topology.substitute_of
                    ), (
                        self.template,
                        relInstance.template.source,
                    )
                    self._requirements.append(relInstance)

        return self._requirements

    @property
    def capabilities(self) -> List[CapabilityInstance]:
        if self.is_external_shadow():
            return cast(NodeInstance, self.shadow).capabilities
        return self.own_capabilities

    @property
    def own_capabilities(self) -> List[CapabilityInstance]:
        """The capabilities of this instance's template, even if it shadows an external instance."""
        if len(self._capabilities) != len(self.template.capabilities):
            # instantiate missing capabilities (they are only added, never deleted)
            instantiated = {id(c.template) for c in self._capabilities}
            for name, template in self.template.capabilities.items():
                if id(template) not in instantiated:
                    # if capabilities:
                    #    # append index to name if multiple Capabilities exist for that name
                    #    name += str(len(capabilities))
                    # the new instance will be added to _capabilities
                    cap = CapabilityInstance(
                        template.name, parent=self, template=template
                    )
                    assert cap in self._capabilities

        return self._capabilities

    def get_capabilities(self, name) -> List[CapabilityInstance]:
        return [
            capability
            for capability in self.capabilities
            if capability.template.name == name
        ]

    @property
    def artifacts(self) -> dict:
        if self.is_external_shadow():
            if self.template.tpl.get("artifacts"):
                logger.warning(
                    f'Ignoring artifacts defined on imported node template "{self.template.name}" with "select" directive, the imported node\'s artifacts are used instead.'
                )
            # XXX create shadow artifacts
            return cast(NodeInstance, self.shadow).artifacts
        if self._named_artifacts is None:
            self._named_artifacts = {}
            instantiated = {a.name: a for a in self._artifacts if a.name}
            for name, template in self.template.artifacts.items():
                artifact = instantiated.pop(name, None)
                if not artifact:
                    artifact = ArtifactInstance(
                        template.name, parent=self, template=template
                    )
                    assert artifact in self._artifacts
                self._named_artifacts[template.name] = artifact
            self._named_artifacts.update(instantiated)
        return self._named_artifacts

    @property
    def repository(self) -> Optional["toscaparser.repositories.Repository"]:
        if self.template.is_compatible_type("unfurl.nodes.Repository"):
            # this is a reified repository -- return the Repository with the same name
            return self.template.spec.get_repository(self.template.name)
        return None

    def _get_default_relationships(self, relation: Optional[str] = None):
        if self.root is self:
            return
        found: Set[int] = set()
        if self.is_external_shadow():
            # the external ensemble's connections to it take precedence
            for rel in cast(NodeInstance, self.shadow)._get_default_relationships(
                relation
            ):
                found.add(id(rel))
                yield rel
        for rel in cast(EntityInstance, self.root).get_default_relationships(relation):
            if id(rel) in found:
                continue
            for capability in self.capabilities:
                if rel.matches_target(capability):
                    yield rel
                    break

    def get_default_relationships(
        self, relation: Optional[str] = None
    ) -> List[RelationshipInstance]:
        return list(self._get_default_relationships(relation))

    @property
    def sources(self) -> Dict[str, Union[EntityInstance, List[EntityInstance]]]:
        dep: Dict[str, Union[EntityInstance, List[EntityInstance]]] = {}
        for cap in self.capabilities:
            for rel in cap.relationships:
                if rel.source:
                    if rel.name in dep:
                        val = dep[rel.name]
                        if isinstance(val, list):
                            val.append(rel.source)
                        else:
                            dep[rel.name] = [val, rel.source]
                    else:
                        dep[rel.name] = rel.source
        return dep

    def _configured_by(self, seen) -> Iterator["NodeInstance"]:
        for cap in self.capabilities:
            for rel in cap.relationships:
                if rel.source:
                    if id(rel.source) in seen:
                        continue
                    seen[id(rel.source)] = rel.source

                    if rel.template.is_compatible_type(
                        "unfurl.relationships.Configures"
                    ):
                        yield rel.source
                    yield from rel.source._configured_by(seen)

    @property
    def configured_by(self) -> List["NodeInstance"]:
        return list(self._configured_by({}))

    def _hosted_on(self, seen) -> Iterator["NodeInstance"]:
        for rel in self.requirements:
            if rel.target and (
                rel.name == "host"
                or rel.template.is_compatible_type("tosca.relationships.HostedOn")
            ):
                if id(rel.target) in seen:
                    continue
                seen[id(rel.target)] = rel.target
                yield rel.target
                yield from rel.target._hosted_on(seen)

    @property
    def hosted_on(self) -> List["NodeInstance"]:
        return list(self._hosted_on({}))

    @property
    def targets(self) -> Dict[str, Union["NodeInstance", List["NodeInstance"]]]:
        dep: Dict[str, Union[NodeInstance, List[NodeInstance]]] = {}
        for rel in self.requirements:
            if rel.target:
                if rel.name in dep:
                    target = dep[rel.name]
                    if isinstance(target, list):
                        target.append(rel.target)
                    else:
                        dep[rel.name] = [target, rel.target]
                else:
                    dep[rel.name] = rel.target
        return dep

    @property
    def names(self):
        # matches TOSCA logic for get_attribute lookup
        return ChainMap(
            self.attributes,
            {r.name: r.parent for r in self.requirements},
            {c.name: c for c in self.capabilities},
        )

    def _resolve(self, key):
        # might return a Result
        try:
            # force resolve
            return self.attributes._getresult(key)
        except KeyError:
            try:
                inherit = self._interfaces.get("inherit")  # pre-loaded
                if inherit:
                    return inherit(key)
                else:
                    raise
            except KeyError:
                default = self._interfaces.get("default")  # pre-loaded
                if default:
                    return default(key)
                else:
                    raise

    def get_operational_dependencies(self) -> Iterable["Operational"]:
        yield from super().get_operational_dependencies()

        for instance in self.requirements:
            # super() yields self.parent so skip that one
            if instance.target is not self.parent:
                yield instance

    def get_operational_dependents(self, seen=None):
        if seen is None:
            seen = set()
        for cap in self.capabilities:
            for rel in cap.relationships:
                dep = rel.source
                if dep and id(dep) not in seen:
                    seen.add(id(dep))
                    yield dep

        yield from super().get_operational_dependents(seen)

    def add_interface(self, klass, name=None):
        if not isinstance(klass, str):
            klass = klass.__module__ + "." + klass.__name__
        current = self._attributes.setdefault(".interfaces", {})
        current[name or klass] = klass
        return current

    def _get_interface(self, name):
        # note: jinja2 sandbox environment disallows attribute access starting with "_"
        if ".interfaces" not in self._attributes:
            return None  # no interfaces

        if not isinstance(name, str):
            name = name.__module__ + "." + name.__name__
        instance = self._interfaces.get(name)
        if instance:
            return instance
        else:
            className = self._attributes[".interfaces"].get(name)
            if className:
                instance = load_class(className)(name, self)  # type: ignore
                self._interfaces[name] = instance
                return instance
        return None

    def __repr__(self):
        return f"NodeInstance('{self.nested_name}')"


class TopologyInputsInstance(EntityInstance):
    @property
    def key(self) -> InstanceKey:
        assert self.parent
        return cast(InstanceKey, f"{self.parent.key}::inputs")

    def as_ref(self, options=None):
        # serialize the attributes directly instead of creating an eval expression
        return serialize_value(self._attributes, **(options or {}))


class TopologyInstance(HasInstancesInstance):
    _query_properties = HasInstancesInstance._query_properties | frozenset(
        ("default_relationships",)
    )

    templateType = TopologySpec  # type: ignore

    def __init__(
        self,
        template: "TopologySpec",
        status=None,
        parent_topology: Optional["TopologyInstance"] = None,
    ):
        # create a pseudo instance so we can track accesses to individual inputs.
        self.inputs = TopologyInputsInstance(
            "inputs", template.inputs, self, TopologyInputsSpec(template)
        )
        attributes = dict(outputs=template.outputs)
        HasInstancesInstance.__init__(self, "root", attributes, None, template, status)

        self._relationships: List["RelationshipInstance"] = []
        self._rel_counter = 0
        self._tmpDir: Optional[str] = None
        self.parent_topology = parent_topology
        # what each set_envvars() replaced, innermost last
        self._saved_environs: List[Tuple[Optional["TaskView"], Dict[str, str]]] = []

    def set_envvars(self, env: Dict[str, str], owner: Optional["TaskView"] = None) -> None:
        """
        Update os.environ with the given env and save the current one, so that `restore_envvars` with the same ``owner`` can restore it.
        """
        self._saved_environs.append((owner, os.environ.copy()))
        for key in os.environ:
            current = env.get(key)
            if current is None:
                del os.environ[key]
        for key, value in env.items():
            if value is not None:
                os.environ[key] = str(value)

    def restore_envvars(self, owner: Optional["TaskView"] = None) -> None:
        """Restore os.environ to what it was before ``owner``'s `set_envvars`, and forget anything saved since. Does nothing if ``owner`` saved nothing."""
        for index in range(len(self._saved_environs) - 1, -1, -1):
            if self._saved_environs[index][0] is owner:
                saved = self._saved_environs[index][1]
                del self._saved_environs[index:]
                break
        else:
            return
        for key in os.environ:
            current = saved.get(key)
            if current is None:
                del os.environ[key]
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = str(value)

    def _resolve(self, key):
        if key == "inputs":  # special case inputs
            return self.inputs
        return self.attributes._getresult(key)

    def set_base_dir(self, baseDir: str) -> None:
        self._baseDir = baseDir
        if (
            not self._templar
            or not self._templar._loader
            or self._templar._loader.get_basedir() != baseDir
        ):
            loader = DataLoader()
            loader.set_basedir(baseDir)
            self._templar = Templar(loader)

    def set_attribute_manager(
        self, attribute_manager: Optional[AttributeManager]
    ) -> None:
        self.attributeManager = attribute_manager
        if self.parent_topology:
            self.parent_topology.set_attribute_manager(attribute_manager)

    @property
    def requirements(self) -> List[RelationshipInstance]:
        """
        Return the root node RelationshipInstances representing default relationship templates defined in its topology.
        Use self.default_relationships to get all visible defaults relationships.
        """
        # XXX default relationships are not serialized
        topology = cast(TopologySpec, self.template)
        rel_templates = topology.relationship_templates
        if len(rel_templates) != self._rel_counter:
            instantiated = {id(r.template) for r in self._relationships}
            for template in rel_templates.values():
                if (
                    cast(RelationshipTemplate, template.toscaEntityTemplate).default_for
                    and id(template) not in instantiated
                ):
                    # this constructor will add itself to _relationships
                    RelationshipInstance(template.name, parent=self, template=template)
            self._rel_counter = len(rel_templates)
        return self._relationships

    @property
    def default_relationships(self) -> List[RelationshipInstance]:
        """Return a list of the default relationships visible in this topology
        including connections defined in the environment and imported connections.
        Nested topologies inherit its parent topology's default relationships.
        So unlike self.requirements these relationships are not necessarily children of the topology or part of its ensemble.
        """
        topology = cast(TopologySpec, self.template)
        for rel_spec in topology._default_relationships:
            # these are default relationships defined in inline in a requirement of its source node template
            assert rel_spec.source
            node = self.find_instance(rel_spec.source.name)
            if node:  # might not be instantiated yet
                node.requirements  # this will add to self._requirements if needed

        if self.parent_topology:
            # nested topologies inherit its parent topology's default relationships
            # (which will include the environment's connections and imported connections)
            return self.requirements + self.parent_topology.default_relationships
        else:
            imported = (
                self.imports.connections
                if self.imports and self.imports.connections
                else []
            )
            return self.requirements + imported

    def get_default_relationships(
        self, relation: Optional[str] = None
    ) -> List[RelationshipInstance]:
        # for root, this is the same as self.requirements
        if not relation:
            return self.default_relationships
        return [
            rel
            for rel in self.default_relationships
            if rel.template.is_compatible_type(relation)
        ]

    def get_operational_dependencies(self) -> Iterable["Operational"]:
        for instance in self.instances:
            yield instance

    def get_all_leftovers(self) -> List[Leftover]:
        """The leftovers in this topology and the ones nested in it."""
        found: List[Leftover] = []
        for instance in self.get_self_and_descendants():
            found.extend(instance.get_leftovers())
            nested_root = get_nested_root(instance)
            if nested_root:
                found.extend(nested_root.get_all_leftovers())
        return found

    def _status(self, seen: Dict[int, Operational]) -> Status:
        """The aggregate status of its instances, ignoring the ones a job deleted."""
        if self.local_status is not None or self.manual_override_status is not None:
            return super()._status(seen)
        instances = [i for i in self.descendants[1:] if i.priority != Priority.ignore]
        counted = [
            i
            for i in instances
            # the others only reflect the status of the instances they depend on
            if not i.is_computed() or i.local_status in (Status.absent, Status.error)
        ]
        remaining: List[Operational] = [i for i in counted if not i.was_deleted()]
        remaining += [
            OperationalInstance(left.status, left.priority) for left in self.get_all_leftovers()
        ]
        if counted and not remaining:
            return Status.absent
        return self.aggregate_status(remaining or instances, seen) or Status.unknown

    @property
    def tmp_dir(self):
        if not self._tmpDir:
            self._tmpDir = make_temp_dir()
        return self._tmpDir

    def create_nested_topology(
        self, topology: TopologySpec, status=None
    ) -> "TopologyInstance":
        nested_root = TopologyInstance(topology, status, self)
        nested_root._environ = {}  # unused, see EntityInstance.environ
        nested_root.set_attribute_manager(self.attributeManager)
        nested_root.set_base_dir(self._baseDir)
        nested_root.imports = self.imports
        if self.imports:
            self.imports.add_import(":" + topology.nested_name, nested_root)
        return nested_root

    def get_root_instance(self, source: "NodeTemplate") -> "TopologyInstance":
        topology = self.template.spec.get_topology(source)
        assert topology
        if self.template.topology is not topology:
            assert self.imports is not None
            nested_root = self.imports.find_instance(":" + topology.nested_name)
            if nested_root:
                return cast(TopologyInstance, nested_root)
            else:
                return self.create_nested_topology(topology)
        return self


def get_nested_root(resource: EntityInstance) -> Optional[TopologyInstance]:
    """The root of the nested topology that ``resource`` is substituted by, if any."""
    template = resource.template
    if isinstance(template, NodeSpec) and template.substitution and resource.shadow:
        root = resource.shadow.root
        return root if isinstance(root, TopologyInstance) else None
    return None
