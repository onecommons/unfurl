# Copyright (c) 2020 Adam Souzis
# SPDX-License-Identifier: MIT
from collections.abc import Mapping
import datetime
import os.path
import hashlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import (
    Dict,
    Iterable,
    List,
    Optional,
    Any,
    Sequence,
    TYPE_CHECKING,
    Tuple,
    Type,
    TypeVar,
    cast,
)
from urllib.parse import urlparse
from ruamel.yaml.comments import CommentedMap

from .lock import Lock

from .spec import EntitySpec, NodeSpec, ToscaSpec, TOSCA_VERSION, ArtifactSpec

from .support import (
    ResourceChanges,
    AttributeManager,
    Status,
    Priority,
    NodeState,
    Imports,
)
from .runtime import (
    EntityInstance,
    HasInstancesInstance,
    OperationalInstance,
    NodeInstance,
    CapabilityInstance,
    RelationshipInstance,
    ArtifactInstance,
    TopologyInstance,
)
from .util import (
    API_VERSION,
    UnfurlError,
    assert_not_none,
    is_relative_to,
    to_enum,
    sensitive_str,
    get_base_dir,
)
from .repo import Repo, normalize_git_url, split_git_url, RepoView, GitRepo
from .localenv import RepoViewPath
from .packages import (
    Package,
    PackageSpec,
    PackagesType,
    find_canonical,
    get_package_id_from_url,
    is_package_rule_key,
    is_semver,
)
from .merge import merge_dicts
from .result import ChangeRecord, ResourceRef, _Missing
from .yamlloader import (
    LoadIncludeAction,
    YamlConfig,
    yaml,
    ImportResolver,
    SimpleCacheResolver,
)
from .logs import getLogger, get_console_log_level
from . import DEFAULT_CLOUD_SERVER, __version__, semver_version
import toscaparser.imports
from toscaparser.repositories import Repository
from toscaparser.nodetemplate import NodeTemplate
import tosca
from tosca.loader import using_resolver

if TYPE_CHECKING:
    from .localenv import LocalEnv
    from ansible.parsing.dataloader import DataLoader
    from .yamlmanifest import YamlManifest

logger = getLogger("unfurl")

NOT_CACHEABLE = -1.0  # in place of a file's time

_basepath = os.path.abspath(os.path.dirname(__file__))

_TI = TypeVar("_TI", bound=EntityInstance)


def relabel_dict(
    environment: Dict[str, Dict[str, Any]], localEnv: "LocalEnv", key: str
) -> Dict[str, Any]:
    """Retrieve environment dictionary and remap any values that are strings in the dictionary by treating them as keys into an environment."""
    connections = environment.get(key)
    if not connections:
        return {}
    assert isinstance(connections, dict)
    environments: Dict[str, Dict[str, Any]] = {}
    if localEnv:
        project = localEnv.project or localEnv.homeProject
        if project:
            environments = project.contexts

    # handle items like newname : oldname to alias merged connections
    def follow_alias(v):
        if isinstance(v, str):
            env, sep, name = v.partition(":")
            if sep:  # found a ":"
                v = environments[env][key][name]
            else:  # look in current dict
                v = connections[env]
            return follow_alias(v)  # follow
        else:
            return v

    return dict((n, follow_alias(v)) for n, v in connections.items())


class ChangeRecordRecord(ChangeRecord, OperationalInstance):
    target: str = ""
    operation: str = ""
    digestValue: str = ""
    digestKeys: str = ""
    digestPut: str = ""
    digestParts: str = ""  # a short digest for each of digestKeys
    digestSecretKeys: str = ""
    digest_extras: Optional[Dict[str, str]] = None
    inputs: Optional[Dict[str, Any]] = None
    changes: Optional[ResourceChanges] = None
    changed: Optional[bool] = None
    summary: Optional[str] = None

    def __init__(
        self,
        jobId: Optional[str] = None,
        startTime: Optional[datetime.datetime] = None,
        taskId: int = 0,
        previousId: Optional[str] = None,
        parse: Optional[str] = None,
    ) -> None:
        # ChangeRecord.__init__ doesn't call super().__init__(); a parsed
        # record's attributes override these defaults
        OperationalInstance.__init__(self)
        ChangeRecord.__init__(self, jobId, startTime, taskId, previousId, parse)

    @staticmethod
    def is_digest_key(key: str) -> bool:
        return key.startswith("digest") and key != "digest"

    @property
    def applied(self) -> bool:
        """Whether the task ran without failing, so its inputs are what was deployed."""
        status = self.local_status
        if status is None:
            # parsed from the jobs log: "local" is there when "status" is the effective one
            text = self.__dict__.get("local") or self.__dict__.get("status")
            if not text:
                return False  # skipped
            status = to_enum(Status, text)
        return status != Status.error


def _declares_revision(tpl: Any) -> bool:
    """Whether a repository declaration names a revision, as ``revision`` or in its url's fragment."""
    if isinstance(tpl, str):
        return bool(split_git_url(tpl)[2])
    if isinstance(tpl, Mapping):
        return bool(tpl.get("revision") or split_git_url(tpl.get("url") or "")[2])
    return False


class Manifest(AttributeManager):
    """
    Base class for managing an ensemble.
    Derived classes handle loading and serialization.
    """

    rootResource: Optional[TopologyInstance] = None

    def __init__(self, path: Optional[str], localEnv: Optional["LocalEnv"] = None):
        super().__init__(yaml)
        self.localEnv = localEnv
        # save separate reference for pickling cache
        self.overrides: Dict[str, Any] = localEnv.overrides if localEnv else {}
        self.path: Optional[str] = path
        self.repo: Optional["Repo"] = self._find_repo()
        self.currentCommitId: Optional[str] = self.repo and self.repo.revision or None
        # self.revisions = RevisionManager(self)
        self.changeSets: Optional[Dict[str, ChangeRecordRecord]] = None
        self.tosca: Optional[ToscaSpec] = None
        self.specDigest: Optional[str] = None
        self.repositories: Dict[str, RepoView] = {}
        self.package_specs: List[PackageSpec] = []
        self.packages: PackagesType = {}
        self.cache_mtimes: Dict[str, float]
        if self.localEnv:
            # before we start parsing the manifest, add the repositories in the environment
            self._add_repositories_from_environment()
            self.cache = self.localEnv.loader_cache
            self.cache_mtimes = self.localEnv.loader_cache_mtimes
        else:
            self.cache = {}
            self.cache_mtimes = {}
        self.imports = Imports()
        self.imports.manifest = self
        self.modules: Optional[Dict] = None
        self._patched_templates: Dict[Tuple[str, str], tosca.ToscaType] = {}
        # service_template.* module name -> the directory it was named relative to
        self.module_roots: Dict[str, str] = {}
        self.apiVersion = API_VERSION
        self._load_errors = False
        # set while instances are created from the ensemble's status
        self._loading_status = False

    def digest_secrets(self, name: str, values: Mapping[str, str]) -> Optional[str]:
        """Digest secret ``values`` with a key, or return None if there's no vault password."""
        return None

    def __getstate__(self):
        state = super().__getstate__()
        state["modules"] = None
        state["localEnv"] = None
        # converted documents can be stale even if their own file did not change
        state["cache"] = {}
        # only used during yaml generation so ok to drop from pickle
        state["_patched_templates"] = {}
        return state

    @property
    def project_base_path(self):
        return (
            self.localEnv.project.projectRoot
            if self.localEnv and self.localEnv.project
            else self.get_base_dir()
        )

    def _add_repositories_from_environment(self) -> None:
        assert self.localEnv
        repositories, package_specs = self.localEnv.get_repositories_and_package_specs()
        self.package_specs.extend(package_specs)
        resolver = self.get_import_resolver()
        for name, tpl in repositories.items():
            toscaRepository = resolver.get_repository(name, tpl)
            assert toscaRepository
            self.repositories[name] = RepoView(toscaRepository, None)

    def _set_spec(self, spec, more_spec=None, skip_validation=False, fragment=""):
        """
        Set the TOSCA service template.
        """
        repositories = {
            name: repo.repository.tpl for name, repo in self.repositories.items()
        }
        self.tosca = self._load_spec(
            spec, self.path, repositories, more_spec, skip_validation, fragment
        )
        self.specDigest = self.get_spec_digest(spec)
        tosca.global_state.mode = "runtime"

    def _find_repo(self) -> Optional["Repo"]:
        repo = self.localEnv and self.localEnv.instance_repoview
        if repo:
            return repo.repo
        return None

    def _load_spec(
        self, spec, path, repositories, more_spec, skip_validation, fragment
    ) -> ToscaSpec:
        if "service_template" in spec:
            toscaDef = spec["service_template"] or {}
            fragment += "/service_template"
        elif "tosca" in spec:  # backward compat
            toscaDef = spec["tosca"] or {}
            fragment += "/tosca"
        else:
            toscaDef = {}
            fragment = ""

        repositoriesTpl = toscaDef.setdefault("repositories", CommentedMap())
        for name, value in repositories.items():
            if name not in repositoriesTpl:
                repositoriesTpl[name] = value

        validation_mode = os.getenv("UNFURL_VALIDATION_MODE") or ""
        # make sure this is present
        if "tosca_definitions_version" not in toscaDef:
            toscaDef["tosca_definitions_version"] = TOSCA_VERSION
        api_version = self.apiVersion[len("unfurl/") :]
        if is_semver(api_version):  # old version with non-semver syntax is less strict
            if "notypecheck" not in validation_mode:
                validation_mode += " types"

            # if overriding a template, make sure it is compatible with the old one by adding "should_implement" hint
            def replaceStrategy(key, old, new):
                old_type = old.get("type")
                if old_type:
                    new.setdefault("metadata", {})["should_implement"] = old_type
                return new
        else:
            replaceStrategy = "replace"  # type: ignore
            # don't do schema validation for old versions
            validation_mode += " no_jsonschema_check"

        if more_spec:
            # don't merge individual templates
            toscaDef = merge_dicts(
                toscaDef,
                more_spec,
                replaceKeys=["node_templates", "relationship_templates"],
                replaceStrategy=replaceStrategy,
            )
        if not isinstance(toscaDef, CommentedMap):
            toscaDef = CommentedMap(toscaDef.items())
        if getattr(toscaDef, "base_dir", None) and (
            not path or toscaDef.base_dir != os.path.dirname(path)  # type: ignore
        ):
            # note: we only recorded the baseDir not the name of the included file
            path = toscaDef.base_dir  # type: ignore
        return ToscaSpec(
            toscaDef,
            spec,
            path,
            self.get_import_resolver(expand=True),
            skip_validation,
            fragment,
            validation_mode,
        )

    def get_spec_digest(self, spec):
        m = hashlib.sha1()  # use same digest function as git
        assert self.tosca
        t = self.tosca.template
        for tpl in [spec, t.topology_template.custom_defs, t.nested_tosca_tpls]:
            m.update(json.dumps(tpl, sort_keys=True).encode("utf-8"))
        return m.hexdigest()

    def disable_cache(self, path: str) -> None:
        """Don't save this manifest, or one that imports it, in the manifest cache, because of the file at ``path``."""
        # not the path itself, whose time the loader records
        self.cache_mtimes[f"{path}#reads"] = NOT_CACHEABLE

    @property
    def cacheable(self) -> bool:
        return NOT_CACHEABLE not in self.cache_mtimes.values()

    def find_invalidated_cache(self) -> Iterable[str]:
        for path, cached_mtime in self.cache_mtimes.items():
            try:
                current_mtime = os.path.getmtime(path)
                if current_mtime != cached_mtime:
                    yield path
            except OSError:
                # File no longer exists, yield it
                yield path

    def remove_invalidated_cache(self) -> int:
        """Stop watching the files that changed since the manifest was saved.

        Returns:
            Number of files that changed.
        """
        invalidated = list(self.find_invalidated_cache())
        for path in invalidated:
            self.cache_mtimes.pop(path, None)

        return len(invalidated)

    def _ready(self, rootResource):
        """
        Set the instance model.
        """
        self.rootResource = rootResource
        if rootResource:
            rootResource.set_attribute_manager(self)

    def get_root_resource(self) -> Optional[TopologyInstance]:
        return self.rootResource

    def get_base_dir(self) -> str:
        return "."

    @property
    def deployment(self) -> str:
        return os.path.basename(os.path.dirname(self.path)) if self.path else ""

    @property
    def loader(self) -> Optional["DataLoader"]:
        return (
            self.rootResource
            and self.rootResource.templar
            and self.rootResource.templar._loader
        )

    def save_job(self, job) -> Any:
        pass

    def prepare_to_save(self) -> None:
        """Called when a job starts running tasks that it will save."""

    def load_error(self, msg: str, exc_info=None) -> None:
        self._load_errors = True
        logger.error(msg, exc_info=exc_info)

    def _keep_orphaned_instance(
        self,
        parent: HasInstancesInstance,
        name: str,
        template_name: str,
        status: Dict[str, Any],
    ) -> None:
        """Record the status of a node instance whose template is missing so saving the ensemble keeps it."""
        self._load_errors = True
        parent.orphans[name] = status
        msg = (
            "missing template definition for '%s' while instantiating instance '%s': "
            "keeping its status, but it can't be deleted until its template is put back or its status is removed by hand"
        )
        if self.localEnv and self.localEnv.external:
            # the importer can't fix it
            logger.verbose(msg, template_name, name)
        else:
            logger.warning(msg, template_name, name)

    def load_template(
        self, name: str, parent: Optional[EntityInstance], lastChange=None
    ) -> Optional[EntitySpec]:
        if lastChange:
            return None
            # XXX implement revisions
            # try:
            #     return self.revisions.get_revision(lastChange).tosca.get_template(name)
            # except Exception:
            #     return None
        elif parent:
            return parent.template.get_template(name)
        elif self.tosca:
            return self.tosca.get_template(name)
        else:
            return None

    #  load instances
    #    create a resource with the given template
    #  or generate a template setting interface with the referenced implementations

    @staticmethod
    def load_status(status, instance: Optional[OperationalInstance] = None):
        if not instance:
            instance = OperationalInstance()
        if not status:
            return instance

        instance._priority = to_enum(Priority, status.get("priority"))
        instance._lastStateChange = status.get("lastStateChange")
        instance._lastConfigChange = status.get("lastConfigChange")

        readyState = status.get("readyState")
        if not isinstance(readyState, Mapping):
            instance._localStatus = to_enum(Status, readyState)
        else:
            instance._localStatus = to_enum(Status, readyState.get("local"))
            instance._state = to_enum(NodeState, readyState.get("state"))
            instance._lastStatus = to_enum(Status, readyState.get("effective"))
        return instance

    @staticmethod
    def load_resource_changes(changes):
        resourceChanges = ResourceChanges()
        if changes:
            for k, change in changes.items():
                change = change.copy()
                status = change.pop(".status", None)
                if isinstance(status, dict):
                    status = Manifest.load_status(status).local_status
                else:
                    status = to_enum(Status, status)
                resourceChanges[k] = [
                    status,
                    change.pop(".added", None),
                    change,
                ]
        return resourceChanges

    def load_config_change(self, changeSet: dict) -> ChangeRecordRecord:
        """
        Reconstruct the Configuration that was applied in the past
        """
        from .configurator import Dependency

        configChange = ChangeRecordRecord()
        Manifest.load_status(changeSet, configChange)
        configChange.changeId = changeSet.get("changeId", 0)
        configChange.previousId = changeSet.get("previousId")
        configChange.target = changeSet.get("target", "")
        assert isinstance(configChange.target, str)
        configChange.operation = changeSet.get("implementation", {}).get(
            "operation", ""
        )
        assert isinstance(configChange.operation, str)

        configChange.inputs = changeSet.get("inputs")
        configChange.digest_extras = changeSet.get("digest")
        for key in changeSet.keys():
            # 'digestKeys', 'digestValue', 'digestPut' but configurator can set more:
            if configChange.is_digest_key(key):
                setattr(configChange, key, changeSet[key])

        configChange.changed = changeSet.get("changed")
        configChange.summary = changeSet.get("summary")

        configChange.dependencies = []
        for val in changeSet.get("dependencies", []):
            if "expected" in val:
                value = val["expected"]
            else:
                value = _Missing
            configChange.dependencies.append(
                Dependency(
                    val["ref"],
                    val.get("schema"),
                    val.get("name"),
                    val.get("required"),
                    val.get("writeOnly"),
                    expected_expr=value,
                )
            )

        if "changes" in changeSet:
            configChange.changes = self.load_resource_changes(changeSet["changes"])

        configChange.result = changeSet.get("result")  # type: ignore
        configChange.messages = changeSet.get("messages", [])  # type: ignore

        # XXX
        # ('action', ''),
        # ('target', ''), # nodeinstance key
        # implementationType: configurator resource | artifact | configurator class
        # implementation: repo:key#commitid | className:version
        return configChange

    # XXX this is only used by commented out Taskview.createConfigurationSpec()
    # def loadConfigSpec(self, configName, spec):
    #  # XXX need to update configurationSpec in json schema:
    #  #"workflow": { "type": "string" },
    #  #"inputs": { "$ref": "#/definitions/attributes", "default": {} },
    #  #"preconditions": { "$ref": "#/definitions/schema", "default": {} }
    #     return ConfigurationSpec(
    #         configName,
    #         spec["operation"],
    #         spec["className"],
    #         spec.get("majorVersion"),
    #         spec.get("minorVersion", ""),
    #         workflow=spec.get("workflow", Defaults.workflow),
    #         inputs=spec.get("inputs"),
    #         inputSchema=spec.get("inputSchema"),
    #         preconditions=spec.get("preconditions"),
    #         postconditions=spec.get("postconditions"),
    #     )

    def _create_requirement(
        self, key, val, root: HasInstancesInstance
    ) -> Optional[RelationshipInstance]:
        capability_id = val.get("capability")
        if not capability_id:
            nodeId = val.get("node")
            if not nodeId:
                logger.warning(
                    f"skipping requirement {key}: no node or capability specified"
                )
            return None
        else:
            if capability_id == "::root":
                capability = root  # its a default connection
            else:
                # parent will be the capability, should have already been created
                capability = root.query(capability_id)
                if not capability or not isinstance(capability, CapabilityInstance):
                    self.load_error(f"can not find capability {capability_id}")
                    return None
                if capability._relationships is None:
                    capability._relationships = []
                # resolving a node's requirements may have instantiated this
                # template's relationship already (CapabilityInstance.relationships
                # instantiates them all), so replace that one with the loaded one
                template = self.load_template(val.get("template", key), capability)
                for rel in capability._relationships:
                    if template is not None and rel.template is template:
                        capability._relationships.remove(rel)
                        break
            return self._create_entity_instance(
                RelationshipInstance, key, val, capability
            )

    def _create_substituted_topology(
        self, rname: str, resourceSpec: dict, parent: Optional[EntityInstance]
    ) -> Optional[TopologyInstance]:
        root = cast(
            TopologyInstance, parent.root if parent else self.get_root_resource()
        )
        templateName = resourceSpec.get("template", rname)
        template = cast(Optional[NodeSpec], self.load_template(templateName, parent))
        if template is None:
            return None  # _create_entity_instance() reports the missing template
        substitution = template.substitution
        if substitution is None:
            self.load_error(
                f"missing substitution in template while instantiating instance '{rname}'"
            )
            return None
        status = resourceSpec["substitution"]
        operational = self.load_status(status)
        topology_instance = root.create_nested_topology(substitution, operational)
        assert root.imports is not None
        inner_name = (
            substitution.substitution_node and substitution.substitution_node.name
        )
        for key, val in status.get("instances", {}).items():
            self.create_node_instance(key, val, topology_instance)
        if inner_name:
            inner = topology_instance.find_instance(inner_name)
            if inner:
                root.imports.add_import(":" + inner.template.nested_name, inner)
        return topology_instance

    def create_node_instance(
        self,
        rname: str,
        resourceSpec: Dict[str, Any],
        parent: HasInstancesInstance,
    ) -> Optional[NodeInstance]:
        # if parent property is set it overrides the parent argument
        root: HasInstancesInstance = assert_not_none(parent.root)
        pname = resourceSpec.get("parent")
        if pname:
            _parent = root.find_instance(pname)
            if _parent is None:
                self.load_error(f"can not find parent instance {pname} for {rname}")
            else:
                parent = _parent

        if resourceSpec.get("substitution"):
            # need to create the nested topology before a NodeInstance that has "imported"
            self._create_substituted_topology(rname, resourceSpec, parent)

        resource = self._create_entity_instance(
            NodeInstance, rname, resourceSpec, parent
        )
        if not resource:
            return None
        if resourceSpec.get("capabilities"):
            for key, val in resourceSpec["capabilities"].items():
                self._create_entity_instance(CapabilityInstance, key, val, resource)

        if resourceSpec.get("requirements"):
            for req in resourceSpec["requirements"]:
                key, val = next(iter(req.items()))
                requirement = self._create_requirement(key, val, root)
                if not requirement:
                    continue
                requirement._source = resource
                if requirement.parent is root:
                    resource._requirements.append(requirement)
                else:
                    # and the one it replaced in the capability
                    resource._requirements = [
                        requirement if r.template is requirement.template else r
                        for r in resource._requirements
                    ]
                    assert requirement in resource.requirements, (
                        f"{requirement} not in {resource.requirements} for {rname}"
                    )

        if resourceSpec.get("artifacts"):
            for key, val in resourceSpec["artifacts"].items():
                artifact = self._create_entity_instance(
                    ArtifactInstance, key, val, resource
                )
                if artifact:
                    cast(ArtifactSpec, artifact.template)._inline = False

        for key, val in resourceSpec.get("instances", {}).items():
            self.create_node_instance(key, val, resource)

        return resource

    def _get_last_config_job_record(self, operational) -> Optional[ChangeRecordRecord]:
        if not operational.last_config_change:
            return None
        if not self.changeSets:  # XXX load changesets if None
            return None
        jobId = ChangeRecord.get_job_id(operational.last_config_change)
        return self.changeSets.get(jobId)

    def _create_entity_instance(
        self, ctor: Type[_TI], name: str, status: Dict[str, Any], parent: EntityInstance
    ) -> Optional[_TI]:
        templateName = status.get("template", name)

        imported = None
        importName = status.get("imported")
        if importName is not None:
            imported = self.imports.find_instance(importName)
            if not imported:
                self.load_error(f"missing import {importName}")

        if imported:
            imported_status = dict(
                readyState=dict(
                    local=imported.local_status,
                    effective=imported._lastStatus,
                )
            )
            operational = self.load_status(imported_status)
        else:
            operational = self.load_status(status)
        if isinstance(templateName, str):
            template = self.load_template(templateName, parent)
        elif templateName:
            # special case inline artifact template
            assert isinstance(templateName, dict)
            assert ctor is ArtifactInstance
            if not templateName.get("name"):
                templateName["name"] = name
            try:
                template = ArtifactSpec(templateName, parent.template)
            except Exception:
                self.load_error(
                    f"Error instantiating inline artifact template {name}",
                    exc_info=True,
                )
                return None
        else:
            template = None

        if template is None:
            # not defined in the current model any more, try to retrieve the old version
            if operational.last_config_change:
                changerecord = self._get_last_config_job_record(operational)
                # XXX not implemented yet
                template = self.load_template(templateName, parent, changerecord)
        if not template:
            if (
                self._loading_status
                and ctor is NodeInstance
                and isinstance(parent, HasInstancesInstance)
                and isinstance(templateName, str)
            ):
                self._keep_orphaned_instance(parent, name, templateName, status)
            else:
                self.load_error(
                    f"missing template definition for '{templateName}' while instantiating instance '{name}'"
                )
            return None
        # logger.debug("creating instance for template %s: %s", templateName, template)

        # omit keys that match <<REDACTED>> so can we use the computed property
        attributes = {
            k: v
            for k, v in status.get("attributes", {}).items()
            if v != sensitive_str.redacted_str
        }
        instance = ctor(name, attributes, parent, template, operational)
        if "created" in status:
            instance.created = status["created"]
        if "protected" in status:
            instance.protected = status["protected"]
        if "customized" in status:
            instance.customized = status["customized"]
        if status.get("pending_steps"):
            instance.pending_steps = dict(status["pending_steps"])
        if imported:
            assert isinstance(importName, str)
            instance.imported = importName
            assert isinstance(instance, NodeInstance)
            self.imports.set_shadow(importName, instance, imported)
        properties = status.get("properties")
        if isinstance(properties, dict):
            instance._properties = properties
        return instance

    @staticmethod
    def is_instantiated(resource, checkstatus=True, check_referenced=False) -> bool:
        if "virtual" in resource.template.directives:
            return False
        if check_referenced and resource.template._isReferencedBy:
            return True
        if not resource.last_change and (
            not resource.local_status
            or (
                checkstatus
                and resource.local_status in [Status.unknown, Status.ok, Status.pending]
            )
        ):
            return False
        return True

    def _show_task_status(self, target):
        if target.local_status is not None and target.local_status != target.status:
            return f"{target.local_status.name}/{target.status.name}"
        else:
            return f"{target.status.name}"

    def status_summary(self, verbose=False):
        def summary(instance, indent, show_all=True):
            obj = SimpleNamespace()
            obj.computed = instance.is_computed()
            obj.virtual = "virtual" in instance.template.directives
            concrete = not obj.virtual and not obj.computed
            obj.status = "" if instance.status is None else instance.status.name
            obj.local_status = (
                "" if instance.local_status is None else instance.local_status.name
            )
            state = instance.state and instance.state.name or ""
            obj.created_on = None
            obj.created_by = None
            if instance.created:
                if isinstance(instance.created, bool):
                    created = "managed"
                else:
                    prep = "by" if instance.created.startswith("::") else "on"
                    created = f"created {prep} {instance.created}"
                    setattr(obj, "created_" + prep, instance.created)
            else:
                created = ""
            instance_label = f"{instance.__class__.__name__}('{instance.nested_name}')"
            setattr(obj, "class", instance.__class__.__name__)
            obj.name = instance.nested_name
            obj.key = instance.nested_key
            if isinstance(instance, RelationshipInstance):
                obj.target = instance.target and instance.target.nested_name
            if verbose:
                instance_label += f"({instance.template.global_type})"
            obj.type = instance.template.global_type
            obj.template = instance.template.uri
            computed_label = " computed " if obj.computed else ""
            vlabel = " virtual" if obj.virtual else ""
            status = self._show_task_status(instance)
            if concrete or verbose:
                output.append(
                    f"{' ' * indent}{instance_label}{vlabel}{computed_label} {status} {state} {created}"
                )
                indent += 4
            elif show_all:  # un-verbose summary of not concrete instances
                output.append(
                    f"{' ' * indent}{instance_label} {vlabel}{computed_label}"
                )
                indent += 4
            if instance.pending_steps:
                from .configurator import listed_step

                obj.pending_steps = [
                    listed_step(instance.name, key, step)
                    for key, step in instance.pending_steps.items()
                ]
                for step in obj.pending_steps:
                    output.append(
                        f"{' ' * indent}{step['operation']} is paused (task {step['step_id']})"
                        if step.get("kind") == "pause"
                        else f"{' ' * indent}{step['operation']} is waiting for step {step['step_id']}: {step['instructions']}"
                    )
            if isinstance(instance, HasInstancesInstance):
                obj.children = []
                for rel in instance.requirements:
                    obj.children.append(summary(rel, indent, False).__dict__)
                if getattr(instance.template, "substitution", None) and instance.shadow:
                    nested = summary(instance.shadow.root, indent)
                    obj.children.append(nested.__dict__)
                for child in instance.instances:
                    obj.children.append(summary(child, indent).__dict__)
                add_leftovers(obj, instance, indent)
                if verbose:
                    for child in instance.artifacts.values():
                        obj.children.append(summary(child, indent).__dict__)
            return obj

        def add_leftovers(obj: SimpleNamespace, instance: HasInstancesInstance, indent: int):
            for left in instance.get_leftovers():
                output.append(
                    f"{' ' * indent}NodeInstance('{left.name}') {left.status.name}, but its template is missing"
                )
                obj.children.append({
                    "class": "NodeInstance",
                    "name": left.name,
                    "key": f":::{left.name}",
                    "type": "",
                    "template": left.template,
                    "computed": False,
                    "virtual": False,
                    "status": left.status.name,
                    "local_status": left.status.name,
                    "missing_template": True,
                    "children": [],
                })

        output: List[str] = []
        obj = summary(self.rootResource, 0)
        return "\n".join(output), obj.__dict__

    def last_commit_time(self) -> Optional[datetime.datetime]:
        # return seconds (0 if not found)
        repo = self.repo
        if not isinstance(repo, GitRepo):
            return None
        try:
            # find the revision that last modified this file before or equal to the current revision
            # (use current revision to handle branches)
            commits = list(
                repo.repo.iter_commits(repo.revision, self.path or "", max_count=1)
            )
        except ValueError:
            return None
        if commits:
            return commits[0].committed_datetime
        return None

    def get_package_url(self) -> str:
        if self.repo:
            url = self.repo.url
        else:
            url = (
                self.tosca.topology.path or ""
                if self.tosca and self.tosca.topology
                else ""
            )
        if url and self.package_specs:
            namespace_id, _, _ = get_package_id_from_url(url)
            canonical = urlparse(DEFAULT_CLOUD_SERVER).hostname
            if namespace_id and canonical:
                return find_canonical(self.package_specs, canonical, namespace_id)
        return url or ""

    def find_path_in_repos(
        self, path, importLoader=None
    ) -> RepoViewPath:
        """
        Check if the file path is inside a folder that is managed by a repository.
        If the revision is pinned and doesn't match the repo, it might be bare
        """
        if self.localEnv:
            return self.localEnv.find_path_in_repos(path, importLoader)
        elif self.repo:
            repo = self.repo
            filePath = repo.find_repo_path(path)
            if filePath is not None:
                return RepoViewPath(repo.as_repo_view(), filePath, repo.revision, False)
        return RepoViewPath(None, None, None, None)

    # NOTE: all the methods below may be called during config parse time via loadYamlInclude()

    def find_or_clone_repo(
        self, repo_view: RepoView, base: str
    ) -> Tuple[Optional[Repo], Optional[bool]]:
        """Find or clone the repo for the given RepoView.
        Returns a tuple of (Repo, created) where created is True if the repo was cloned."""
        url, _, _ = split_git_url(repo_view.url)
        if not url:
            raise UnfurlError(f"invalid git URL {repo_view.url}")
        if not self.localEnv:  # can happen in unit tests
            repo = Repo.find_containing_repo_with_url(
                self.path or "", url
            ) or Repo.find_containing_repo_with_url(base, url)
            if repo:
                return repo, None
            else:
                logger.warning(
                    "Can't resolve repository %s because there's no localenv.", url
                )
                return None, None
        if not self.localEnv.project and self.path:
            # This can happen when the server exports a
            # repository that isn't an Unfurl project (e.g onecommons/std)
            # but the localenv will already be in that repository
            repo = Repo.find_containing_repo_with_url(self.path, url)
            if repo:
                logger.debug(
                    "resolved %s repository without an unfurl project to: %s",
                    url,
                    repo.working_dir,
                )
                return repo, None
        repo, _, created = self.localEnv.find_or_create_working_dir(
            url,
            repo_view.revision_tag,
            base,
            package=repo_view.package or None,
            pinned_by_ensemble=repo_view.pinned_by_ensemble,
        )
        return repo, created

    def add_repository(self, toscaRepository: Repository, file_name: str) -> RepoView:
        # add or replace the repository
        repository: Optional[RepoView] = self.repositories.get(toscaRepository.name)
        if repository:
            # already exist, make sure it's the same repo
            # full compatibility check is done in resolve_url
            if (
                repository.repository.tpl != toscaRepository.tpl
                or repository.path != file_name
            ):
                raise UnfurlError(
                    f'Repository "{toscaRepository.name}" already defined'
                )
            return repository
        repository = RepoView(toscaRepository, None, file_name)
        self.repositories[toscaRepository.name] = repository
        return repository

    def _update_repositories(
        self, config, inlineRepositories=None, resolver: Optional[ImportResolver] = None
    ) -> None:
        # Called during parse time when including files
        if not resolver:
            resolver = self.get_import_resolver()
        # we need to fetch this every call since the config might have changed:
        repositories = self._get_repositories(config)
        self._add_package_rules_from_ensemble(config)
        lock = config.get("lock")
        if lock and "package_rules" in lock and not self.package_specs:
            package_specs = [
                PackageSpec(*spec.split()) for spec in lock.get("package_rules", [])
            ]
            if package_specs:
                # only use lock section package rules if the environment didn't set some already
                logger.debug(
                    "applying package rules from lock section: %s", package_specs
                )
                self.package_specs = package_specs

        for name, tpl in repositories.items():
            # only set if we haven't seen this repository before
            toscaRepository = resolver.get_repository(name, tpl)
            existing = self.repositories.get(name)
            if existing and existing.repository is toscaRepository:
                # already registered under this name, e.g. "spec" as the project's
                # repository, which has no name of its own
                continue
            if toscaRepository:
                try:
                    repo_view = self.add_repository(toscaRepository, "")
                    if _declares_revision(tpl):
                        repo_view.pinned_by_ensemble = True
                except UnfurlError:
                    # warn if the repository is redefined
                    rv = self.repositories.get(toscaRepository.name)
                    assert rv, toscaRepository.name
                    # don't warn if the only difference was rv.path wasn't set
                    if rv.repository.tpl != tpl or rv.path:
                        logger.warning(
                            "Ignoring redefinition of repository '%s' to %s, was: %s",
                            name,
                            tpl,
                            rv.repository.tpl,
                        )

        if inlineRepositories:
            for name, repository in inlineRepositories.items():
                if name in self.repositories:
                    logger.verbose(
                        'skipping inline repository definition for "%s", it was previously defined',
                        name,
                    )
                    continue
                if isinstance(repository, dict):
                    repository = resolver.get_repository(name, repository)
                inline_repoview = self.add_repository(repository, "")
                inline_repoview.repository.tpl.setdefault("metadata", {})["inline"] = (
                    True
                )
        self._set_builtin_repositories()

    def _set_repository_links(self) -> None:
        if self.localEnv and not self.localEnv.readonly:
            repos = {normalize_git_url(r.url): r for r in self.localEnv._get_repos()}
            for name, repo_view in self.repositories.items():
                if not repo_view.repo and repo_view.url in repos:
                    repo_view.repo = repos[repo_view.url]
                if repo_view.repo and name not in ["self", "project"]:
                    if repo_view.repository.tpl.get("metadata", {}).get("inline"):
                        continue
                    # create tosca_repositories symlink if needed:
                    # in the ensemble's folder for its own copy
                    link_base = self.localEnv.link_base_for(repo_view.repo) or (
                        self.localEnv.project.projectRoot
                        if self.localEnv.project
                        else self.get_base_dir()
                    )
                    repo_view.get_link(link_base, name)

    @staticmethod
    def _get_repositories(tpl) -> Dict:
        repositories = ((tpl.get("spec") or {}).get("service_template") or {}).get(
            "repositories"
        ) or {}
        # these take priority:
        repositories.update(
            (name, value)
            for name, value in Manifest._get_environment_repositories(tpl).items()
            if not is_package_rule_key(name)
        )
        return repositories

    @staticmethod
    def _get_environment_repositories(tpl) -> Dict:
        return (tpl.get("environment") or {}).get("repositories") or {}

    def _add_package_rules_from_ensemble(self, config) -> None:
        """Add the package rules in the ensemble's ``environment`` section ahead of the project's."""
        package_specs = []
        for name, tpl in self._get_environment_repositories(config).items():
            if is_package_rule_key(name):
                spec = PackageSpec(name, tpl.get("url"), tpl.get("revision"))
                if spec not in self.package_specs:
                    package_specs.append(spec)
        self.package_specs[:0] = package_specs

    def _set_builtin_repositories(self):
        """Sets "unfurl", "self", "spec", and "project" repositories if not declared.
        Also adds a package rule for the unfurl package that points to the local installation of unfurl."""
        repositories = self.repositories
        if "github.com/onecommons/unfurl" not in self.packages:
            # add a package rule so the unfurl package uses the local installed location
            # (note that it can't set the revision because don't want to overwrite the request version
            unfurl_package_spec = PackageSpec(
                "github.com/onecommons/unfurl", "file:" + _basepath, None
            )
            self.package_specs.append(unfurl_package_spec)
            # add a package with the installed version so that package resolution will detect version incompatibility
            unfurl_package = Package(
                "github.com/onecommons/unfurl", "file:" + _basepath, semver_version()
            )
            repository = RepoView(
                Repository("unfurl", dict(url=unfurl_package.url)),
                None,
            )
            unfurl_package.add_reference(repository)
            self.packages["github.com/onecommons/unfurl"] = unfurl_package
            if "unfurl" not in repositories:
                # the user didn't declare one
                repositories["unfurl"] = repository
        if "self" not in repositories:
            # this is called too early to use self.getBaseDir()
            path = get_base_dir(self.path) if self.path else "."
            if self.repo:
                url = self.repo.get_url_with_path(path)
                path = ""
            else:
                url = "file:" + path
            repository = RepoView(
                Repository("self", dict(url=url)),
                self.repo,
                path,
            )
            repository.package = False
            repositories["self"] = repository

        inProject = False
        repo = None
        if self.localEnv and self.localEnv.project:
            if self.localEnv.project is self.localEnv.homeProject:
                inProject = bool(
                    self.path and self.localEnv.project.projectRoot in self.path
                )
            else:
                inProject = True
            repo = inProject and self.localEnv.project.project_repoview or None
        if repo and "project" not in repositories:
            repositories["project"] = repo
            repositories["project"].package = False

        if "spec" not in repositories:
            # if not found assume it points the project root or self if not in a project
            if repo:
                repositories["spec"] = repo
            else:
                repositories["spec"] = repositories["self"]
            repositories["spec"].package = False

    def repositories_as_tpl(self) -> Dict[str, Dict[str, Any]]:
        return {name: repo.repository.tpl for name, repo in self.repositories.items()}

    def load_yaml_include(
        self,
        yamlConfig: YamlConfig,
        templatePath,
        baseDir,
        warnWhenNotFound=False,
        expanded=None,
        action: Optional[LoadIncludeAction] = None,
        repository_root=None,
    ):
        """
        This is called while the YAML config is being loaded.
        Returns (url or fullpath, parsed yaml)
        """

        inlineRepository = None
        if isinstance(templatePath, dict):
            artifactTpl = templatePath.copy()
            path = artifactTpl["file"]
            repo = artifactTpl.get("repository")
            if isinstance(repo, dict):
                # a full repository spec maybe part of the include
                reponame = repo.get("name", os.path.basename(path))
                # replace spec with just its name
                artifactTpl["repository"] = reponame
                assert repo.get("url"), f"bad inline repository definition: {repo}"
                inlineRepository = {reponame: dict(url=repo["url"])}
        else:
            artifactTpl = dict(file=templatePath)

        if action:
            if action.get_key:
                return action.get_key
            if action.check_include:
                if not inlineRepository and "repository" in artifactTpl:
                    reponame = artifactTpl["repository"]
                    if reponame in ["spec", "self", "unfurl"]:  # builtin
                        return True
                    repositories = self._get_repositories(expanded)
                    return reponame in repositories
                return True
            return None  # unsupported action

        if not artifactTpl["file"]:
            msg = f"document include {templatePath} missing file (base: {baseDir})"
            if warnWhenNotFound:
                logger.warning(msg)
                return "", None
            raise UnfurlError(msg)

        resolver = self.get_import_resolver(warnWhenNotFound, config=expanded)
        self._update_repositories(
            expanded or yamlConfig.config, inlineRepository, resolver
        )
        for path, included, directive in yamlConfig._cachedDocIncludes.values():
            self._update_repositories(included, None, resolver)
        repositories = self.repositories_as_tpl()
        base_dir = get_base_dir(baseDir)
        if repository_root is None:
            if self.localEnv and self.localEnv.project:
                repository_root = self.localEnv.project.projectRoot
            else:
                repository_root = self.get_base_dir()
            if not is_relative_to(baseDir, repository_root):
                # when including relative files inside a repository we don't know the repository we are in
                # but we might already be out of the project root
                # in that case, repository_root to the base_dir
                # this prevents visiting a parent directory but it is safe if we have gotten this far already
                repository_root = base_dir
        with using_resolver(resolver, repository_root):
            loader = toscaparser.imports.ImportsLoader(
                None,
                base_dir,
                repositories=repositories,
                resolver=resolver,
                repository_root=repository_root,
            )
            import_spec = dict(
                file=artifactTpl["file"], repository=artifactTpl.get("repository")
            )
            base, path, doc = loader.load_yaml(import_spec)
            if doc is None:
                logger.warning(
                    f"document include {templatePath} does not exist (base: {baseDir})"
                )
        return path, doc

    def get_import_resolver(
        self,
        ignoreFileNotFound: bool = False,
        expand: bool = False,
        config: Optional[dict] = None,
    ) -> ImportResolver:
        if self.localEnv and self.localEnv.make_resolver:
            return self.localEnv.make_resolver(self, ignoreFileNotFound, expand, config)
        return SimpleCacheResolver(self, ignoreFileNotFound, expand, config)

    def resolve_select(self, node_template: NodeTemplate) -> NodeTemplate:
        # "select" templates are incomplete, we need to update them with enough of selected (imported) template
        # so that the solver matches this template properly: i.e. the node type, capabilities, properties (for node_filters).
        # An important consideration is what to include as part of the template specification
        # -- we don't want to over-specify with details from the external ensemble that should be private.
        # so requirements are excluded (and so node_filter match expressions won't work)

        instance = self.find_external_instance(
            node_template, is_external_template_compatible
        )
        if not instance:
            return node_template
        imported_tpl = node_template.entity_tpl
        imported_type = (
            node_template.custom_def
            and node_template.custom_def.get_local_name(instance.template.global_type)
        )
        if imported_type and imported_type != node_template.type:
            imported_tpl.setdefault("metadata", {})["select_type"] = node_template.type
            imported_tpl["type"] = imported_type
        # XXX else: find closest super type that is in this template's scope.

        # we don't eval expressions (we don't want them applied to this topology) so use serialized values
        # Note that live instances use properties and capabilities in the imported manifest so aren't affected by this.
        if instance._properties:
            imported_tpl["properties"] = instance._properties
        if imported_tpl.get("capabilities"):
            logger.warning(
                f'Ignoring capabilities defined on imported node template "{node_template.name}" with "select" directive, the imported node\'s capabilities are used instead.'
            )
        for cap_name in cast(NodeSpec, instance.template).capabilities:
            cap_instances = instance.get_capabilities(cap_name)
            if cap_instances:
                cap_tpl = imported_tpl.setdefault("capabilities", {}).setdefault(
                    cap_name, {}
                )
                if cap_instances[0]._properties:
                    cap_tpl["properties"] = cap_instances[0]._properties
        return node_template

    def find_external_instance(
        self, template: NodeTemplate, match
    ) -> Optional[NodeInstance]:
        # Updates self.imports and sets "imported" on template yaml if needed
        assert "select" in template.directives
        imported = template.entity_tpl.get("imported")
        assert self.imports is not None
        logger.debug(f"searching for {imported} / {template.name}")
        if imported:
            try:
                _import = self.imports.find_import(imported)
            except UnfurlError as err:
                _warn_unloaded(imported.partition(":")[0], template, err)
                return None
            if not _import:
                return None
            return cast(NodeInstance, _import.external_instance)

        searchAll = []
        for name, record in self.imports.copy().items():
            external = record.external_instance
            if not external:
                assert record.spec
                try:
                    # assume this is a YamlManifest
                    cast("YamlManifest", self).load_external_ensemble(name, record.spec)
                except UnfurlError as err:
                    _warn_unloaded(name, template, err)
                    continue
                external = self.imports[name].external_instance
            assert external
            if match(name, external.template, template):
                template.entity_tpl["imported"] = name
                self.imports.add_import(name, external)
                return cast(NodeInstance, external)
            if record.spec.get("instance") in ["root", "*"]:
                # add root instance
                searchAll.append((name, external))

        # look in the topologies where were are importing everything
        for name, root in searchAll:
            for external_descendant in root.get_self_and_descendants():
                if match(name, external_descendant.template, template):
                    import_name = name + ":" + external_descendant.name
                    self.imports.add_import(import_name, external_descendant)
                    template.entity_tpl["imported"] = import_name
                    return cast(NodeInstance, external_descendant)
        return None


def _warn_unloaded(name: str, template: NodeTemplate, err: UnfurlError) -> None:
    logger.warning(
        'Can not import external ensemble "%s" for "%s", leaving it unresolved: %s',
        name,
        template.name,
        err,
    )


def is_external_template_compatible(
    import_name: str, external: EntitySpec, template: NodeTemplate
) -> bool:
    # match by template name unless a node_filter is set
    imported = external.tpl.get("imported")
    if imported:
        i_name, sep, t_name = imported.partition(":")
        if i_name != import_name:
            return False
    else:
        t_name = template.name

    node_filter = template.entity_tpl.get("node_filter")
    if node_filter:
        return isinstance(
            external.toscaEntityTemplate, NodeTemplate
        ) and external.toscaEntityTemplate.match_nodefilter(node_filter)

    if external.name == t_name:
        if not external.is_compatible_type(template.type):
            raise UnfurlError(
                f'external template "{template.name}" not compatible with local template'
            )
        return True
    return False


# unused
# class SnapShotManifest(Manifest):
#     def __init__(self, manifest, commitId):
#         super().__init__(manifest.path, self.localEnv)
#         self.commitId = commitId
#         oldManifest = manifest.repo.show(manifest.path, commitId)
#         self.repo = manifest.repo
#         self.localEnv = manifest.localEnv
#         self.manifest = YamlConfig(
#             oldManifest, manifest.path, loadHook=self.load_yaml_include
#         )
#         self._update_repositories(oldManifest)
#         expanded = self.manifest.expanded
#         # just needs the spec, not root resource
#         self._set_spec(expanded.get("spec", {}))
#         self._ready(None)
