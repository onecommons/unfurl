# Copyright (c) 2020 Adam Souzis
# SPDX-License-Identifier: MIT
"""Loads and saves a ensemble manifest."""

import copy
import glob
import hashlib
import hmac
import io
import json
import pickle
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Optional,
    Tuple,
    TYPE_CHECKING,
    TypedDict,
    cast,
)
from typing_extensions import NotRequired
import sys
from collections.abc import MutableSequence, Mapping
import numbers
import os
import os.path
from pathlib import Path

try:
    # added in python 3.9
    from functools import cache  # type: ignore
except ImportError:
    from functools import lru_cache as cache

from . import DefaultNames, __version__
from .util import (
    get_package_digest,
    API_VERSION,
    UnfurlError,
    UnfurlValidationError,
    get_base_dir,
    get_local_schema,
    substitute_env,
    to_yaml_text,
    filter_env,
    find_unpickleable,
    sensitive,
)
from .merge import patch_dict
from .yamlloader import (
    YamlConfig,
    load_yaml,
    make_yaml,
    cleartext_yaml,
    stamp_files,
)
from .result import serialize_value
from .support import _Import, ResourceChanges, Defaults, Status
from .localenv import LocalEnv
from .jobruns import describe_lock_owner
from .projectpaths import Folders
from .lock import Lock, LockDict
from .manifest import Manifest, relabel_dict, ChangeRecordRecord
from .spec import (
    ArtifactSpec,
    NodeSpec,
    RelationshipSpec,
    ToscaSpec,
    TopologySpec,
    encode_unfurl_identifier,
    find_env_vars,
    get_default_topology,
)
from .runtime import (
    ArtifactInstance,
    EntityInstance,
    NodeInstance,
    TopologyInstance,
    RelationshipInstance,
    InstanceKey,
)
from .eval import map_value, Ref
from .planrequests import create_instance_from_spec
from .logs import SensitiveFilter, getLogger
from .init import get_input_vars
from .repo import normalize_git_url, GitRepo
from tosca import global_state
from ruamel.yaml.comments import CommentedMap
from ansible.parsing.dataloader import DataLoader
from toscaparser.utils.validateutils import validate_version

if TYPE_CHECKING:
    from .job import Job, ConfigTask
    from .configurator import Dependency

logger = getLogger("unfurl")


def save_config_spec(spec):
    saved = CommentedMap([("operation", spec.operation), ("className", spec.className)])
    if spec.majorVersion:
        saved["majorVersion"] = spec.majorVersion
    if spec.minorVersion:
        saved["minorVersion"] = spec.minorVersion
    # if spec.provides:
    #   dotSelf = spec.provides.get('.self')
    #   if dotSelf:
    #     # removed defaults put in by schema
    #     dotSelf.pop('configurations', None)
    #     if not dotSelf.get('attributes'):
    #       dotSelf.pop('attributes', None)
    #   saved["provides"] = spec.provides
    return saved


def save_dependency(dep: "Dependency"):
    saved = CommentedMap()
    if dep.name and dep.name != dep.expr:
        saved["name"] = dep.name
    saved["ref"] = dep.expr
    if dep.expected is not None:
        saved["expected"] = SensitiveFilter.sanitize_value(
            serialize_value(dep.expected, inert=True)
        )
    if dep.schema is not None:
        saved["schema"] = dep.schema
    if dep.required:
        saved["required"] = dep.required
    if dep.wantList:
        saved["wantList"] = dep.wantList
    if dep.write_only:
        saved["writeOnly"] = dep.write_only
    return saved


def save_resource_changes(changes: ResourceChanges):
    d = CommentedMap()
    for k, v in changes.items():
        # k is the resource's key, add its changed attributes
        d[k] = serialize_value(v[ResourceChanges.attributesIndex] or {})
        # add special keys to changes:
        status = cast(Optional[Status], v[ResourceChanges.statusIndex])
        if status is not None:
            d[k][".status"] = status.name
        if v[ResourceChanges.addedIndex]:
            d[k][".added"] = serialize_value(v[ResourceChanges.addedIndex])
    return d


def has_status(operational):
    return operational.last_change or operational.status


def save_status(operational, status: Optional[CommentedMap] = None) -> CommentedMap:
    if status is None:
        status = CommentedMap()
    if not has_status(operational):
        # skip status
        return status

    readyState = CommentedMap()
    if operational.local_status is not None:
        if operational.status != operational.local_status:
            # if different serialize this too
            readyState["effective"] = operational.status.name
        readyState["local"] = operational.local_status.name
    else:
        readyState["effective"] = operational.status.name
    if operational.state is not None:
        readyState["state"] = operational.state.name
    priority = operational.priority
    if isinstance(operational, EntityInstance):
        # don't save the priority calculated from its template
        priority = operational._priority
    if priority is not None:
        status["priority"] = priority.name
    if not status.get("imported"):
        status["readyState"] = readyState

    if operational.last_state_change:
        status["lastStateChange"] = operational.last_state_change
    if operational.last_config_change:
        status["lastConfigChange"] = operational.last_config_change

    return status


def save_result(value):
    if isinstance(value, sensitive):
        return value
    if isinstance(value, Mapping):
        return CommentedMap(
            (key, save_result(v)) for key, v in value.items() if v is not None
        )
    elif isinstance(value, (MutableSequence, tuple)):
        return [save_result(item) for item in value]
    elif value is not None and not isinstance(value, (numbers.Real, bool)):
        return to_yaml_text(value)
    else:
        return value


@cache
def _get_digest_key(password: bytes, uri: str) -> bytes:
    """Derive a key from an ensemble's vault password. Slow, in case the password can be guessed."""
    salt = b"unfurl-secret-digest:" + uri.encode()
    return hashlib.scrypt(password, salt=salt, n=2**14, r=8, p=1, dklen=32)


def _last_applied_digest(task: "ConfigTask") -> Dict[str, Any]:
    """The digest of the last change record for ``task``'s operation on its target.

    A waiting task didn't apply its configuration, so its record carries this digest,
    and the next job still sees any change since then.
    """
    previous = cast("YamlManifest", task._manifest).find_last_operation(
        task.target, task.configSpec.operation
    )
    if not previous:
        return {}
    digest = dict(previous.digest_extras or {})
    for key in ("digestKeys", "digestValue", "digestPut", "digestParts", "digestSecretKeys"):
        value = getattr(previous, key, "")
        if value:
            digest[key] = value
    return digest


def save_task(task: "ConfigTask", skip_result=False) -> CommentedMap:
    """
    Convert dictionary suitable for serializing as yaml
      or creating a Changeset.

    .. code-block:: YAML

      changeId:
      target:
      implementation:
      inputs:
      changes:
      dependencies:
      messages:
      outputs:
      usage:  # what the task consumed, by meter
      result:  # an object or "skipped"
    """
    output = CommentedMap()
    output["changeId"] = task.changeId
    output["startTime"] = task.get_start_time()
    output["endTime"] = task.get_end_time()
    if task.previousId:
        output["previousId"] = task.previousId
    if task.target:
        output["target"] = task.target.nested_key
    save_status(task, output)
    output["implementation"] = save_config_spec(task.configSpec)
    if task.reason:
        output["reason"] = str(task.reason)
    try:
        if task._resolved_inputs:  # only serialize resolved inputs
            output["inputs"] = SensitiveFilter.sanitize_value(
                serialize_value(task._resolved_inputs)
            )
    except Exception:
        logger.error(
            "Error while saving task %s, serializing inputs failed", task, exc_info=True
        )
    changes = save_resource_changes(task._resourceChanges)
    if changes:
        output["changes"] = changes
    if task.messages:
        output["messages"] = SensitiveFilter.sanitize_value(task.messages)
    dependencies = [
        save_dependency(cast("Dependency", val)) for val in task.dependencies
    ]
    if dependencies:
        output["dependencies"] = dependencies
    try:
        if task.result:
            if task.result.outputs:
                output["outputs"] = SensitiveFilter.sanitize_value(
                    save_result(task.result.outputs)
                )
            usage = {meter: amount for meter, amount in task.usage.items() if amount}
            if usage:
                output["usage"] = usage
            if task.result.result and not skip_result:
                output["result"] = SensitiveFilter.sanitize_value(
                    save_result(task.result.result)
                )
        else:
            output["result"] = "skipped"
        if task.waiting:
            digest = _last_applied_digest(task)
        else:
            digest = task.configurator.save_digest(task)
        for key in list(digest):
            # save these at top level for backwards compatibility
            if ChangeRecordRecord.is_digest_key(key):
                output[key] = digest.pop(key)
        output["digest"] = digest
    except Exception:
        logger.error("Error while saving task %s", task, exc_info=True)
    output["changed"] = task.modified_target
    output["summary"] = task.summary()
    return output


def commit_change_record(change: CommentedMap) -> bool:
    if "readyState" not in change:
        return False  # never ran (skipped)
    if not change["changed"] and change["readyState"].get("local") == "error":
        return False  # don't include failed tasks that didn't make changes
    return True


def _extract_committed_changes(
    changes: List[CommentedMap],
) -> List[CommentedMap]:
    committed_changes = []
    for change in changes:
        if not commit_change_record(change):
            continue
        change = change.copy()
        if "result" in change and change["result"] != "skipped":
            change.pop("result")
        committed_changes.append(change)
    return committed_changes


class LfsSettings(TypedDict):
    lock: NotRequired[str]  # require, no, try
    name: NotRequired[str]  # name of the lock $ensemble or $environment
    url: NotRequired[str]  # otherwise use the ensemble's git repository

def default_manifest_yaml() -> Dict[str, Any]:
    return dict(apiVersion=API_VERSION, kind="Manifest", spec={})

class ReadOnlyManifest(Manifest):
    """Loads an ensemble from a manifest but doesn't instantiate the instance model."""

    def __init__(
        self,
        manifest: Optional[Mapping[str, Any]] = None,
        path: Optional[str] = None,
        validate=True,
        localEnv: Optional[LocalEnv] = None,
        vault=None,
        safe_mode: Optional[bool] = None,
    ):
        path = path or (localEnv.manifestPath if localEnv else None)
        if path:
            path = os.path.abspath(path)
        super().__init__(path, localEnv)
        self._importedManifests: Dict[int, Tuple["YamlManifest", _Import]] = {}
        # Save overrides for pickle cache invalidation checks
        # self.overrides: dict = localEnv.overrides.copy() if localEnv else {}
        readonly = bool(localEnv and localEnv.readonly)
        if safe_mode is None:
            safe_mode = bool(localEnv and localEnv.safe_mode)
        self.safe_mode = safe_mode
        schema = get_local_schema(
            localEnv and localEnv.overrides.get("format") or "", "manifest-schema.json"
        )
        self.manifest = YamlConfig(
            manifest or default_manifest_yaml(),
            self.path,
            validate,
            schema,
            self.load_yaml_include,
            vault,
            readonly,
            self.safe_mode,
        )
        if self.manifest.path:
            logger.debug("loaded ensemble manifest at %s", self.manifest.path)
        manifest = self.manifest.expanded
        self.apiVersion = manifest.get("apiVersion") or ""
        spec = manifest.get("spec", {})
        self.context = manifest.get("environment", CommentedMap())
        if localEnv:
            self.context = localEnv.get_context(self.context)
        self._update_inputs(spec)
        # _update_repositories might not have been called while parsing
        # call it now to make sure we set up the built-in repositories
        self._update_repositories(manifest)

    def _update_inputs(self, spec: dict) -> None:
        inputs = spec.get("inputs") or {}
        context_inputs = self.context.get("inputs")
        if context_inputs:
            inputs.update(context_inputs)
        if self.localEnv:
            # overrides is set by job from --var options
            s = get_input_vars(self.localEnv.overrides)
            if s:
                job_inputs = load_yaml(
                    self.manifest.yaml, io.StringIO(s), None, self.manifest.readonly
                )
                inputs.update(job_inputs)
        spec["inputs"] = inputs

    @property
    def uris(self) -> List[str]:
        uris: List[str] = []
        if self.manifest.config and "metadata" in self.manifest.config:
            uri = self.metadata.get("uri")
            uris = self.metadata.get("aliases") or []
            if uri:
                return [uri] + uris
        return uris

    @property
    def uri(self) -> str:
        uris = self.uris
        if uris:
            return uris[0]
        else:
            return ""

    def digest_secrets(self, name: str, values: Mapping[str, str]) -> Optional[str]:
        vault = self.manifest.vault
        secrets = {
            vault_id: secret.bytes
            for vault_id, secret in (vault and vault.secrets or [])
            if vault_id != "+%" and secret.bytes
        }
        if not secrets:
            return None
        password = secrets.get("default") or next(iter(secrets.values()))
        text = json.dumps([name, values], sort_keys=True).encode()
        return hmac.new(_get_digest_key(password, self.uri), text, "sha256").hexdigest()

    def has_uri(self, uri) -> bool:
        return uri in self.uris

    @property
    def metadata(self) -> Dict[str, Any]:
        return self.manifest.config.setdefault("metadata", CommentedMap())

    @property
    def version(self) -> Optional[str]:
        return (
            self.tosca.template.metadata.get("template_version") if self.tosca else None
        )

    @property
    def yaml(self):
        return self.manifest.yaml

    def get_base_dir(self) -> str:
        if self.path:
            return get_base_dir(self.path)
        elif self.localEnv and self.localEnv.project:
            return self.localEnv.project.projectRoot
        else:
            return "."

    def is_path_to_self(self, path) -> bool:
        if self.path is None or path is None:
            return False
        return os.path.abspath(self.path) == os.path.abspath(path)

    def get_saved_outputs(self):
        return self.manifest.expanded.get("status", {}).get("outputs")

    # def addRepo(self, name, repo):
    #     self._getRepositories(self.manifest.config)[name] = repo

    def dump(self, out=sys.stdout):
        self.manifest.dump(out)

def clone(localEnv: LocalEnv, destPath) -> ReadOnlyManifest:
    clone = ReadOnlyManifest(localEnv=localEnv)
    config = cast(dict, clone.manifest.config)
    for key in ["status", "changes", "lastJob", "lock"]:
        config.pop(key, None)
    if "metadata" in config:
        config["metadata"].pop("uri", None)
        config["metadata"].pop("aliases", None)
    repositories = Manifest._get_repositories(config)
    repositories.pop("self", None)
    clone.path = destPath
    clone.manifest.path = destPath
    return clone


def _match_deployment_blueprints(deployment_blueprints, context):
    primary_provider_name = context.get("primary_provider", "primary_provider")
    connections = context.get("connections") or {}
    primary_provider = connections.get(primary_provider_name)
    if not primary_provider or "type" not in primary_provider:
        return None
    for name, tpl in deployment_blueprints.items():
        if tpl.get("cloud") == primary_provider["type"]:
            return name
    return None


def job_output_paths(ensemble: str) -> List[str]:
    """The files and folders jobs write to besides the ensemble's own file, ``ensemble``."""
    folder = os.path.dirname(ensemble)
    names = (
        "changes",
        DefaultNames.JobsLog,
        Folders.active,
        Folders.planned,
        Folders.failed,
        Folders.jobs,
    )
    return [ensemble + ".lock", *(os.path.join(folder, name) for name in names)]


class YamlManifest(ReadOnlyManifest):
    _operationIndex: Optional[Dict[Tuple[str, str], str]] = None
    lockfilepath = None
    lockfile = None
    lfs_locked: Optional[str] = None
    lfs_url: Optional[str] = None
    CACHE_VERSION = 12

    def __init__(
        self,
        manifest=None,
        path=None,
        validate=True,  # json schema validation
        localEnv: Optional[LocalEnv] = None,
        vault=None,
        skip_validation=False,  # tosca parser validation
        safe_mode: Optional[bool] = None,
    ):
        if skip_validation:
            global_state._enforce_required_fields = False
        super().__init__(manifest, path, validate, localEnv, vault, safe_mode)
        self.cache_version = YamlManifest._get_cache_version()
        self.validate = not skip_validation  # see AttributeManager.validate
        # instantiate the tosca template
        manifest = self.manifest.expanded
        if self.manifest.path:
            self.lockfilepath = self.manifest.path + ".lock"
        spec_key = "spec"
        spec = manifest.get(spec_key, {})
        # load_env_instances is only set when exporting environments
        # otherwise don't include environment instances in the environment
        load_env_instances = self.localEnv and self.localEnv.overrides.get(
            "load_env_instances"
        )
        more_spec = self.load_context(self.context, localEnv, load_env_instances)
        deployment_blueprint = self.context.get("deployment_blueprint")
        deployment_blueprints = self.get_deployment_blueprints()
        if deployment_blueprints:
            if (
                not deployment_blueprint
                and localEnv
                and localEnv.manifest_environment_name != "defaults"
            ):
                deployment_blueprint = _match_deployment_blueprints(
                    deployment_blueprints, self.context
                )
            if deployment_blueprint:
                if self._add_deployment_blueprint_template(
                    deployment_blueprints, deployment_blueprint, more_spec
                ):
                    logger.info('Using deployment blueprint "%s"', deployment_blueprint)
            else:
                logger.warning(
                    "This ensemble contains deployment blueprints but none were specified for use."
                )

        # need to load external ensembles before we cal _set_spec
        importsSpec = self.context.get("external", {})
        # note: external "localhost" is defined in UNFURL_HOME's context by convention
        connections = []
        for name, value in importsSpec.items():
            connections.extend(self.maybe_load_external_ensemble(name, value))
        self.imports.connections = connections

        if self.context.get("instances") and load_env_instances:
            # add context instances to spec instances but skip ones that are just in there because they were shared
            env_instances = {
                k: v.copy()
                for k, v in self.context["instances"].items()
                if "imported" not in v
            }
            self._load_resource_templates(
                env_instances, spec.setdefault("instances", {}), True
            )
        self._set_spec(spec, more_spec, skip_validation, spec_key)
        assert self.tosca
        if self.localEnv:
            msg = f'Loading ensemble "{self.path}" in environment "{self.localEnv.manifest_environment_name}"'
            if self.tosca.topology and self.tosca.topology.primary_provider:
                msg += f' with a primary_provider of type "{self.tosca.topology.primary_provider.type}"'
            logger.info(msg)

        status = manifest.get("status", {})
        self.changeLogPath: str = manifest.get("jobsLog") or ""
        if not self.changeLogPath and localEnv and manifest.get("changes") is None:
            # save changes to a separate file if we're in a local environment
            self.changeLogPath = DefaultNames.JobsLog
        self.load_changes(manifest.get("changes"), self.changeLogPath)
        if localEnv:
            files = self.manifest.get_files()
            if self.changeLogPath:
                files.append(self.get_change_log_path())
            if isinstance(self.repo, GitRepo):
                # has the urls of its remotes
                files.append(os.path.join(self.repo.repo.common_dir, "config"))
            localEnv.add_files_read(stamp_files(files))
            localEnv.add_config_files_read()

        self.lastJob: Optional[dict] = manifest.get("lastJob")

        if localEnv:
            for name in ["locals", "secrets"]:
                instance, local_spec = localEnv.get_local_instance(
                    name, self.context, self.safe_mode
                )
                self.imports.add_import(name.rstrip("s"), instance, local_spec)

        rootResource = self.create_topology_instance(status)
        self._loading_status = True
        try:
            for key, val in status.get("instances", {}).items():
                self.create_node_instance(key, val, rootResource)
        finally:
            self._loading_status = False
        # create an new instances declared in the spec:
        for name, instance_tpl in spec.get("instances", {}).items():
            if not rootResource.find_resource(name):
                if "readyState" not in instance_tpl:
                    instance_tpl["readyState"] = "ok"
                create_instance_from_spec(self, rootResource, name, instance_tpl)

        if (
            self._load_errors
            and not skip_validation
            and (mode := os.getenv("UNFURL_VALIDATION_MODE"))
            and mode is not None
            and "strict_load" in mode
        ):
            raise UnfurlValidationError(
                "Error loading ensemble, see logs for errors",
            )
        self._configure_root(rootResource)
        self._set_repository_links()
        self._ready(rootResource)

    def __getstate__(self):
        state = super().__getstate__()
        state["lockfile"] = None  # File handle
        return state

    def get_deployment_blueprints(self) -> Dict[str, dict]:
        spec = self.manifest.expanded.get("spec", {})
        deployment_blueprints = spec.get("deployment_blueprints") or {}
        if spec.get("service_template", {}).get("deployment_blueprints"):
            st_dps = spec["service_template"].get("deployment_blueprints")
            if st_dps:
                # outer deployment_blueprints override the service_template one (UI sets the outer one)
                st_dps.update(deployment_blueprints)
                return st_dps
        return deployment_blueprints

    def _add_deployment_blueprint_template(
        self, deployment_blueprints, deployment_blueprint, more_spec
    ):
        if deployment_blueprint not in deployment_blueprints:
            msg = f"Can not find requested deployment blueprint: '{deployment_blueprint}' is missing from the ensemble."
            if self.validate:
                raise UnfurlError(msg)
            else:
                logger.error(msg)
            return False
        deployment_blueprint_tpl = deployment_blueprints[deployment_blueprint]
        resource_templates = deployment_blueprint_tpl.get(
            "resource_templates"
        ) or deployment_blueprint_tpl.get("node_templates")
        resourceTemplates = deployment_blueprint_tpl.get("resourceTemplates")
        if resourceTemplates is not None:
            # resourceTemplates and ResourceTemplate keys exist when imported from json
            resource_templates = {}
            local_resource_templates = (
                deployment_blueprint_tpl.get("ResourceTemplate") or {}
            )
            for template_name in resourceTemplates:
                if template_name in local_resource_templates:
                    resource_templates[template_name] = local_resource_templates[
                        template_name
                    ]
        if resource_templates:
            node_templates = more_spec["topology_template"]["node_templates"]
            self._load_resource_templates(resource_templates, node_templates, False)
        return True

    def _configure_root(self, rootResource: TopologyInstance) -> None:
        assert rootResource._templar
        if (
            self.manifest.vault and self.manifest.vault.secrets
        ):  # setBaseDir() may create a new templar
            rootResource._templar._loader.set_vault_secrets(self.manifest.vault.secrets)
        if not self.localEnv:
            return

        if self.localEnv.overrides.get("skip_secret_files"):
            return
        # use the password associated with the project the repository appears in.
        repos = set(self.repositories.values())
        project = self.localEnv.project or self.localEnv.homeProject
        while project:
            loader = DataLoader()
            vault = project.make_vault_lib()
            if vault:
                yaml = make_yaml(vault)
                loader.set_vault_secrets(vault.secrets)
                for repoview in project.workingDirs.values():
                    if repoview in repos:
                        repoview.load_secrets(loader)
                        repoview.yaml = yaml
                        repos.remove(repoview)
            project = project.parentProject

        # left over:
        for repository in repos:
            repository.load_secrets(rootResource._templar._loader)
            repository.yaml = self.yaml

    def _set_root_environ(self) -> None:
        assert not self.safe_mode
        # We need to set the environment as early as possible but not too early
        # Each ensemble maintains its own set of environment variables that is used when evaluating expressions (e.g get_env)
        # but os.environ is only set to this when a task is active.
        root = self.rootResource
        assert root
        # a copy: the manifest cache compares the context with a fresh one
        rules = copy.copy(self.context.get("variables") or CommentedMap())
        _previous_validate = self.validate
        # values maybe wrong before we set up the env vars so disable validation to suppress validation exceptions
        self.validate = False
        try:
            # Apply manifest rules first so get_env() during map_value() don't use os.environ
            root._environ = filter_env(rules, os.environ)
            # a load from YAML runs this before the node templates' inline connections exist,
            # so leave them out when a restored manifest already has them
            inline = cast(TopologySpec, root.template)._default_relationships
            for rel in root.default_relationships:
                if rel.template not in inline:
                    rules.update(rel.merge_props(find_env_vars, True))
            rules = cast(
                dict, serialize_value(map_value(rules, root), resolveExternal=True)
            )
            root._environ = filter_env(rules, root._environ)
        finally:
            self.validate = _previous_validate
        if self.localEnv:
            paths = self.localEnv.get_paths()
            if paths:
                path = os.pathsep.join(paths)
                if path not in root._environ["PATH"]:  # avoid setting twice
                    root._environ["PATH"] = (
                        path + os.pathsep + root._environ.get("PATH", "")
                    )
                    logger.debug("PATH set to %s", root._environ["PATH"])
                    return
            logger.trace("PATH already includes: %s", paths)

    def create_topology_instance(self, status: dict) -> TopologyInstance:
        """
        If an instance of the topology is recorded in status, load it,
        otherwise create a new resource using the the topology as its template
        """
        # XXX use the substitution_mapping (3.8.12) represent the resource
        operational = self.load_status(status)
        topology = self.tosca and self.tosca.topology
        assert topology
        root = TopologyInstance(topology, operational)
        root.set_attribute_manager(self)
        if os.environ.get("UNFURL_WORKDIR"):
            root.set_base_dir(os.environ["UNFURL_WORKDIR"])
        elif not self.path:
            root.set_base_dir(root.tmp_dir)
        else:
            root.set_base_dir(self.get_base_dir())

        # need to set rootResource before createNodeInstance() is called
        self.rootResource = root
        root.imports = self.imports
        if not self.safe_mode:
            self._set_root_environ()
        else:
            # the process's environment isn't the project's to read
            root._environ = {}
            logger.trace(
                "Safe mode is enabled, skipping setting environment variables on root resource"
            )
        return root

    def _load_resource_templates(self, templates, node_templates, virtual):
        # "resource_templates" are node templates that aren't included in the topology_template
        # but are referenced by the deployment blueprints
        # or are instances that are part of the environment
        # XXX these might not be node_templates, need to check type
        for name, tpl in templates.items():
            # hacky way to exclude being part of the deployment plan and the manifest's status
            if virtual:
                directives = tpl.setdefault("directives", [])
                if "virtual" not in directives:
                    directives.append("virtual")
            node_templates[name] = tpl

    @staticmethod
    def load_context(context, localEnv, include_all_imports=True):
        imports: List[dict] = context.get("imports") or []
        prefixes: Dict[str, list] = {}
        if imports and not include_all_imports:
            # only include imports that match a prefix required by a connection
            all_imports = list(imports)
            imports = []
            for imp_def in all_imports:
                prefix = imp_def.get("namespace_prefix")
                if prefix:
                    prefixes.setdefault(prefix + ".", []).append(imp_def)
                else:
                    imports.append(imp_def)
        connections = relabel_dict(context, localEnv, "connections")
        for name, c in connections.items():
            for prefix, imp_defs in prefixes.items():
                if c["type"].startswith(prefix):
                    imports.extend(imp_defs)
            # a copy: the manifest cache compares the context with a fresh one
            c = connections[name] = copy.copy(c)
            if "default_for" not in c:
                c["default_for"] = "ANY"
            metadata = c["metadata"] = dict(c.get("metadata") or {})
            metadata["from_environment"] = True
        if "primary_provider" not in connections:
            connections["_default_provider"] = dict(
                type="unfurl.relationships.ConnectsTo.ComputeMachines",
                default_for=RelationshipSpec.ANY,
            )
        tosca: Dict[str, Any] = dict(
            topology_template=dict(
                node_templates={}, relationship_templates=connections
            ),
        )
        if imports:
            tosca["imports"] = imports
        return tosca

    def maybe_load_external_ensemble(
        self, name: str, value: Dict[str, Any]
    ) -> List["RelationshipInstance"]:
        if not value.get("connections") and not value.get("instance"):
            # if not explicitly referencing a connection or instance defer loading manifest until a template references it
            self.imports.add_import(name, None, value)
            return []
        return self.load_external_ensemble(name, value)

    def load_external_ensemble(
        self, name: str, value: Dict[str, Any]
    ) -> List["RelationshipInstance"]:
        """
        :manifest: artifact template (file and optional repository name)
        :instance: "*" or name # default is root
        :schema: expected schema for attributes
        :url: uri of manifest
        """
        # load the manifest for the imported resource
        location = value.get("manifest")
        if not location:
            raise UnfurlError(
                f"Can not import external ensemble '{name}': no manifest specified"
            )

        if "project" in location:
            importedManifest = self.localEnv and self.localEnv.get_external_manifest(
                location, skip_validation=not self.validate, safe_mode=self.safe_mode
            )
            if not importedManifest:
                raise UnfurlError(
                    f"Can not import external ensemble '{name}': can't find project '{location['project']}'"
                )
            path = importedManifest.path
        else:
            # ensemble is in the same project
            baseDir = getattr(location, "base_dir", self.get_base_dir())
            artifact_tpl = dict(file=location["file"])
            resolver = self.get_import_resolver(expand=True)
            if "repository" in location:
                repository = location["repository"]
                if not resolver.resolves_files_in(repository):
                    # checked first: resolving the file would look up the repository's tags
                    raise UnfurlError(
                        f"Can not import external ensemble '{name}': files in repository '{repository}' aren't available here"
                    )
                artifact_tpl["repository"] = repository
            artifact = ArtifactSpec(
                artifact_tpl,
                path=baseDir,
                topology=(self.tosca and self.tosca.topology)
                or ToscaSpec(get_default_topology()).topology,
            )
            path = artifact.get_path(resolver)
            if not path:
                # LocalEnv would fall back to the current directory's ensemble
                where = (
                    f" in repository '{location['repository']}'"
                    if "repository" in location
                    else ""
                )
                raise UnfurlError(
                    f"Can not import external ensemble '{name}': can't find '{location['file']}'{where}"
                )
            localEnv = LocalEnv(
                path,
                parent=self.localEnv,
                override_environment=location.get("environment", ""),
            )
            if self.is_path_to_self(localEnv.manifestPath):
                # don't import self (might happen when context is shared)
                return []
            logger.verbose("loading external ensemble at %s", localEnv.manifestPath)
            localEnv.external = True
            importedManifest = localEnv.get_manifest(
                skip_validation=not self.validate, safe_mode=self.safe_mode
            )
        external_path = importedManifest.manifest.path
        if external_path and os.path.isfile(external_path):
            # it isn't loaded as an import, which would record it
            self.cache_mtimes.setdefault(external_path, os.path.getmtime(external_path))

        uri = value.get("uri")
        if uri and not importedManifest.has_uri(uri):
            raise UnfurlError(
                f"Error importing external ensemble at '{path}', uri mismatch for '{uri}'"
            )
        rname = value.get("instance", "root")
        if rname == "*":
            rname = "root"
        # use find_instance_or_external() not find_resource() to handle export instances transitively
        # e.g. to allow us to layer localhost manifests
        root = importedManifest.get_root_resource()
        resource = root and root.find_instance_or_external(rname)
        if not root or not resource:
            raise UnfurlError(
                f"Can not import external ensemble '{name}': instance '{rname}' not found"
            )
        version = value.get("version")
        if version:
            imported_version = importedManifest.version
            if not imported_version:
                raise UnfurlError(
                    f"Can not import external ensemble '{name}': requires version '{version}' and ensemble doesn't specify a version."
                )
            else:
                if not validate_version(version, imported_version):
                    raise UnfurlError(
                        f"Can not import external ensemble '{name}': ensemble's version '{imported_version}' isn't compatible with '{version}'"
                    )
        _import = self.imports.add_import(name, resource, value)
        self._importedManifests[id(root)] = (importedManifest, _import)
        matches = []
        connections = value.get("connections")
        if connections:
            for rel in root.default_relationships:
                if rel.source:
                    if f"{rel.source.name}::{rel.name}" in connections:
                        matches.append(rel)
                elif rel.name in connections:
                    matches.append(rel)
        return matches

    def load_changes(self, changes: Optional[List[dict]], changeLogPath: str) -> bool:
        if changes is not None:
            self.changeSets = {
                c.changeId: c
                for c in (self.load_config_change(changeSet) for changeSet in changes)
            }
        elif changeLogPath:
            fullLogPath = self.get_change_log_path()
            if os.path.isfile(fullLogPath):
                with open(fullLogPath) as f:
                    self.changeSets = {
                        c.changeId: c
                        for c in (
                            ChangeRecordRecord(parse=line.strip())
                            for line in f.readlines()
                            if not line.strip().startswith("#")
                        )
                        if not hasattr(c, "startCommit")  # not a job record
                    }
        return self.changeSets is not None

    def lfs_settings(self) -> Tuple[bool, bool, str, Optional[str]]:
        local = self.manifest.expanded.get("environment", {}).get("lfs_lock")
        env = self.context.get("lfs_lock", {}).copy()
        # give ensemble priority:
        if local:
            env.update(local)
        lock = cast(LfsSettings, env)
        enable = lock.get("lock", "no")
        assert enable in ("require", "no", "try")
        if not lock or enable == "no":
            return False, False, "", None
        else:
            lfs_try = True
            lfs_required = enable == "require"
            lfs_url = lock.get("url", "")
        lfs_lock_path = lock.get("name")
        if lfs_lock_path and self.localEnv:
            lock_vars = dict(
                environment=self.localEnv.manifest_environment_name,
                ensemble_uri=self.uri,
            )
            if self.repo:
                lock_vars["local_lock_path"] = os.path.relpath(
                    self.lockfilepath or "", self.repo.working_dir
                )
            lfs_lock_path = substitute_env(lfs_lock_path, lock_vars)
        elif self.lockfilepath and self.repo:
            lfs_lock_path = os.path.relpath(self.lockfilepath, self.repo.working_dir)
        else:
            lfs_lock_path = self.uri
        escaped_lfs_lock_path = encode_unfurl_identifier(lfs_lock_path, r"[^\w/-]")
        return lfs_try, lfs_required, escaped_lfs_lock_path, lfs_url

    def _lock_lfs(self) -> bool:
        lfs_try, lfs_required, lfs_lock_path, lfs_url = self.lfs_settings()
        if lfs_try:
            if isinstance(self.repo, GitRepo) and self.repo.is_lfs_enabled(lfs_url):
                if self.repo.lock_lfs(lfs_lock_path, lfs_url):
                    self.lfs_locked = lfs_lock_path
                    self.lfs_url = lfs_url
                    logger.debug(f"git lfs locked {self.lockfilepath}")
                    return True
                else:
                    msg = f"Ensemble {self.path} is remotely locked at {lfs_lock_path}"
                    raise UnfurlError(msg)
            elif lfs_required:
                msg = "git lfs is not available but is required to use this ensemble"
                raise UnfurlError(msg)
        return False

    def lock(self) -> bool:
        # implement simple local file locking -- no waiting on the lock
        # lock() should never be called when already holding a lock, raise error if it does
        msg = f"Ensemble {self.path} was already locked -- is there a circular reference between external ensembles?"
        if self.lockfile:
            raise UnfurlError(msg)
        if not self.lockfilepath:
            return False
        if os.path.exists(self.lockfilepath):
            with open(self.lockfilepath) as lf:
                pid = lf.read()
                if os.getpid() == int(pid):
                    raise UnfurlError(msg)
                else:
                    owner = describe_lock_owner(self.path or "", self.lockfilepath, int(pid))
                    raise UnfurlError(
                        f"Lockfile '{self.lockfilepath}' already created by another process {pid}. {owner}".rstrip()
                    )
        else:
            # open exclusively, ok if we race here, we'll just raise an error
            self.lockfile = open(self.lockfilepath, "xb", buffering=0)
            self.lockfile.write(bytes(str(os.getpid()), "ascii"))  # type: ignore
            try:
                self._lock_lfs()
            except Exception:
                self.unlock()
                raise
            return True

    def unlock(self):
        if isinstance(self.repo, GitRepo) and self.lfs_locked:
            self.repo.unlock_lfs(self.lfs_locked, self.lfs_url)
            self.lfs_locked = None
        if self.lockfile and self.lockfilepath:
            # unlink first to avoid race (this will fail on Windows)
            os.unlink(self.lockfilepath)
            self.lockfile.close()
            self.lockfile = None
            return True
        return False

    def get_tosca_file_path(self) -> str:
        if not self.tosca:
            return ""
        assert self.tosca.template
        if self.repo:
            file_path = self.repo.find_path(self.tosca.template.path or "")[0] or ""
        else:
            file_path = self.tosca.template.path or ""
        if self.tosca.fragment:
            return file_path + "#" + self.tosca.fragment
        return file_path

    def find_last_operation(
        self, target: EntityInstance, operation: str
    ) -> Optional[ChangeRecordRecord]:
        if self._operationIndex is None:
            operationIndex: Dict[Tuple[str, str], str] = {}
            if self.changeSets:
                for change in reversed(self.changeSets.values()):
                    if not change.target or not change.operation or not change.applied:
                        continue
                    key = (change.target, change.operation)
                    last = operationIndex.setdefault(key, change.changeId)
                    if last < change.changeId:
                        operationIndex[key] = change.changeId
            self._operationIndex = operationIndex
        changeId = self._operationIndex.get((target.nested_key, operation))
        if changeId is None:  # backward compatibility
            changeId = self._operationIndex.get((target.key, operation))
        if changeId is not None and self.changeSets:
            return self.changeSets[changeId]
        return None

    def save_entity_instance(self, resource: EntityInstance) -> Tuple[str, Dict]:
        status = CommentedMap()
        status["template"] = resource.template.get_uri()

        # only save the attributes that were set by the instance, not spec properties or attribute defaults
        # particularly, because these will get loaded in later runs and mask any spec properties with the same name
        if resource._attributes:
            status["attributes"] = resource._attributes
        # save computed values for properties as they were observed
        if resource._properties:
            status["properties"] = resource._properties
        if resource.imported:
            status["imported"] = resource.imported
        save_status(resource, status)
        if resource.created is not None:
            status["created"] = resource.created
        if resource.protected is not None:
            status["protected"] = resource.protected
        if resource.customized is not None:
            status["customized"] = resource.customized
        if resource.pending_steps:
            status["pending_steps"] = resource.pending_steps
        return (resource.name, status)

    def save_artifact(self, resource: ArtifactInstance) -> Optional[Tuple[str, Dict]]:
        if cast(ArtifactSpec, resource.template)._inline:
            return None
        if resource.parent and resource.name not in resource.parent.template.artifacts:
            name, status = self.save_entity_instance(resource)
            # this artifact was dynamically added and is not part of the node template
            # so add the template spec inline
            status["template"] = resource.template.toscaEntityTemplate.entity_tpl
            return name, status
        else:
            return self._save_entity_if_instantiated(resource)

    def save_requirement(self, resource) -> Optional[Dict[str, Dict]]:
        if not resource.last_change and not resource.pending_steps and (
            not resource.local_status
            or resource.local_status <= Status.ok
            or resource.local_status == Status.pending
        ):
            # no reason to serialize requirements that haven't been instantiated
            return None
        name, status = self.save_entity_instance(resource)
        status["capability"] = resource.parent.key
        return {name: status}

    def _save_entity_if_instantiated(
        self, resource, checkstatus=True, check_referenced=False
    ) -> Optional[Tuple[str, Dict]]:
        try:
            if not self.is_instantiated(resource, checkstatus, check_referenced):
                # no reason to serialize entities that haven't been instantiated
                return None
            return self.save_entity_instance(resource)
        except Exception:
            logger.error(
                'Unexpected error saving "%s"', resource.nested_key, exc_info=True
            )
            return None

    def save_resource(
        self, resource: NodeInstance, discovered: Dict[str, Any]
    ) -> Optional[Tuple[str, Dict]]:
        # XXX checkstatus break unit tests so skip mostly
        checkstatus = (
            resource.template.type == "unfurl.nodes.LocalRepository"
            or "default" in resource.template.directives
            or resource.template.toscaEntityTemplate.is_replaced_by_outer()
        )
        ret = self._save_entity_if_instantiated(resource, checkstatus, True)
        if not ret:
            return ret
        name, status = ret

        if (
            self.tosca
            and self.tosca.discovered
            and resource.template.nested_name in self.tosca.discovered
        ):
            discovered[resource.template.nested_name] = self.tosca.discovered[
                resource.template.nested_name
            ]

        if resource._capabilities:
            capabilities = list(
                filter(
                    None,
                    map(self._save_entity_if_instantiated, resource._capabilities),
                )
            )
            if capabilities:
                status["capabilities"] = CommentedMap(capabilities)

        if resource._requirements:
            requirements = list(
                filter(None, map(self.save_requirement, resource.requirements))
            )
            if requirements:
                status["requirements"] = requirements

        if resource._artifacts:
            # assumes names are unique!
            artifacts = list(filter(None, map(self.save_artifact, resource._artifacts)))
            if artifacts:
                status["artifacts"] = CommentedMap(artifacts)

        if cast(NodeSpec, resource.template).substitution and resource.shadow:
            assert resource.shadow.root is not resource.root, (
                resource is resource.shadow,
                resource.root,
            )
            status["substitution"] = self.save_root_resource(
                cast(TopologyInstance, resource.shadow.root), discovered
            )

        if resource.instances or resource.orphans:
            status["instances"] = CommentedMap(
                filter(
                    None,
                    map(
                        lambda r: self.save_resource(r, discovered),  # type: ignore
                        resource.instances,
                    ),
                )
            )
            self._add_orphaned_status(status["instances"], resource.orphans)
        return (name, status)

    @staticmethod
    def _add_orphaned_status(
        instances: CommentedMap, orphans: Dict[str, Dict[str, Any]]
    ) -> None:
        for orphan_name, orphan_status in orphans.items():
            instances.setdefault(orphan_name, orphan_status)

    def save_root_resource(
        self, root: TopologyInstance, discovered: Dict[str, Any]
    ) -> CommentedMap:
        status = CommentedMap()
        # record the input and output values
        status["inputs"] = root.inputs._attributes
        status["outputs"] = serialize_value(root.attributes["outputs"])

        if root.local_status is not None:  # otherwise it's calculated from its instances
            save_status(root, status)
        status["instances"] = CommentedMap(
            filter(
                None,
                map(
                    lambda r: self.save_resource(r, discovered),
                    cast(Iterable[NodeInstance], root.get_operational_dependencies()),
                ),
            )
        )
        self._add_orphaned_status(status["instances"], root.orphans)
        return status

    def save_job_record(self, job: "Job") -> CommentedMap:
        """
        .. code-block:: YAML

          changeId: 1
          startCommit: # commit when job began
          startTime:
          workflow:
          options: # job options set by the user
          changed:
          summary:
          usage:  # what the job's tasks consumed, by meter
          specDigest:
          readyState:
          # added later:
          changelog: changes/job<timestamp>-<changeid>.yaml
        """
        output = CommentedMap()
        output["changeId"] = job.changeId
        output["startTime"] = job.get_start_time()
        output["endTime"] = job.get_end_time()
        if job.previousId:
            output["previousId"] = job.previousId
        if job.jobOptions.masterJob:
            master_job = job.jobOptions.masterJob
            # if this was run by another ensemble's job
            masterJob = CommentedMap()
            masterJob["path"] = master_job.manifest.path
            masterJob["changeId"] = master_job.changeId
            if master_job.manifest.currentCommitId:
                masterJob["startCommit"] = master_job.manifest.currentCommitId
            output["masterJob"] = masterJob
        options = job.jobOptions.get_user_settings()
        output["workflow"] = options.pop("workflow", Defaults.workflow)
        output["options"] = options
        stats = job.stats()
        output["changed"] = stats["changed"]
        output["summary"] = job.format_stats(stats)
        from .job import shown_usage

        usage = shown_usage(job.usage)
        if usage:
            output["usage"] = usage
        if self.currentCommitId:
            output["startCommit"] = self.currentCommitId
        output["specDigest"] = self.specDigest
        return save_status(job, output)

    def update_repositories(self) -> bool:
        # update repositories if a git remote url was added or changed
        changed = False
        repositories = self._get_repositories(self.manifest.config)
        for name, tpl in repositories.items():
            url = tpl.get("url")
            repo_view = self.repositories.get(name)
            if repo_view and repo_view.repo:
                repo = repo_view.repo
                if repo.is_local_only():
                    continue  # no remote url to update to
                if not url or not repo.find_remote_url(url=url):
                    if repo_view.path:
                        # the repository is a folder inside the git repo
                        new_url = repo.get_url_with_path(
                            repo_view.path, revision=repo_view.revision or ""
                        )
                    else:
                        new_url = normalize_git_url(repo.url)
                    logger.verbose(
                        "updating repository %s's url from %s to %s",
                        name,
                        url,
                        new_url,
                    )
                    tpl["url"] = new_url
                    changed = True
        return changed

    def prepare_to_save(self) -> None:
        # the ruamel parse a save needs runs while the job waits on its tasks
        self.manifest.start_save_parse()

    def save_lock(self) -> None:
        # modify original to preserve structure and comments
        lock = Lock(self).lock()
        if not self.manifest.config.get("lock"):
            self.manifest.config["lock"] = lock
        else:
            patch_dict(self.manifest.config["lock"], lock)

    def get_lock_section(self) -> Optional[LockDict]:
        return self.manifest.config.get("lock")

    def save_job(
        self, job: "Job"
    ) -> Tuple[CommentedMap, List[CommentedMap], List[CommentedMap]]:
        discovered = CommentedMap()
        assert self.rootResource
        new_status = self.save_root_resource(self.rootResource, discovered)
        # update changed with includes, this may change objects with references to these objects
        # self.manifest.restore_includes(new_status) # FIXME
        assert self.manifest.config
        self.update_repositories()
        # only saved discovered templates that are still referenced
        spec = self.manifest.config.setdefault("spec", {})
        old_discovered = spec.pop("discovered", None) or {}
        # changed = self.manifest.expanded.get("status") != new_status or old_discovered != discovered
        if discovered:
            spec["discovered"] = discovered

        self.save_lock()

        # modify original to preserve structure and comments
        if "status" not in self.manifest.config:
            self.manifest.config["status"] = {}
        if not self.manifest.config["status"]:
            self.manifest.config["status"] = new_status
        else:
            patch_dict(self.manifest.config["status"], new_status)

        jobRecord = self.save_job_record(job)
        if job.workDone:
            # don't save result.results into this yaml, it might contain sensitive data
            exclude_result = not self.changeLogPath and not job.save_as_dry_run()
            changes = list(
                map(lambda t: save_task(t, exclude_result), job.workDone.values())
            )
            committed_changes = _extract_committed_changes(changes)
            if self.changeLogPath and self.path is not None:
                self.manifest.config["jobsLog"] = self.changeLogPath  # jobs.tsv
                self._save_last_job(job, jobRecord, bool(committed_changes))
            else:
                self.manifest.config.setdefault("changes", []).extend(changes)
                self.manifest.config["lastJob"] = jobRecord
                self.lastJob = jobRecord
            if changes:
                # used when restoring from pickle
                if self.changeSets is None:
                    self.changeSets = {}
                for c in changes:
                    change_set = self.load_config_change(c)
                    self.changeSets[change_set.changeId] = change_set
                self._operationIndex = None  # reset operation index
        else:
            # no work was done
            changes, committed_changes = [], []
        self._save_manifest(job)
        return jobRecord, changes, committed_changes

    @staticmethod
    def restore_from_pickle(
        pickle_path: str, local_env: "LocalEnv"
    ) -> Optional["YamlManifest"]:
        """Load a YamlManifest from a pickle file and restore its localEnv and vault."""
        if not local_env.overrides.get("UNFURL_SKIP_UPSTREAM_CHECK"):
            logger.debug("cache invalidated: upstream check not skipped")
            return None

        with open(pickle_path, "rb") as f:
            manifest: YamlManifest = pickle.load(f)

        if manifest._restore(local_env):
            logger.verbose(f"Loaded manifest from cache: {pickle_path}")
            return manifest
        return None

    def _restore(self, local_env: "LocalEnv") -> bool:
        cache_version = YamlManifest._get_cache_version()
        if self.cache_version != cache_version:
            logger.debug(
                "cache invalidated: cache version changed (was %s, now %s)",
                self.cache_version,
                cache_version,
            )
            return False

        if local_env.overrides.get("UNFURL_PACKAGE_RULES") != self.overrides.get(
            "UNFURL_PACKAGE_RULES"
        ):
            logger.debug("cache invalidated: UNFURL_PACKAGE_RULES override present")
            return False

        for _ in self.find_invalidated_cache():
            logger.debug("cache invalidated: file(s) changed")
            return False

        if self.manifest.config_file_changed():
            logger.debug("cache invalidated: manifest file changed")
            return False

        if self.overrides != local_env.overrides:
            self.overrides["UNFURL_SKIP_UPSTREAM_CHECK"] = (
                local_env.overrides.setdefault("UNFURL_SKIP_UPSTREAM_CHECK", "")
            )
            if self.overrides != local_env.overrides:
                logger.debug(
                    "cache invalidated: overrides changed: old=%r new=%r",
                    self.overrides,
                    local_env.overrides,
                )
                return False

        if self.context != local_env.get_context(
            self.manifest.expanded.get("environment") or {}
        ):
            logger.debug("cache invalidated: environment changed")
            return False

        if not local_env.parent:
            # the loader cache is shared across manifests; only now, as a load
            # after a failed check would keep the times of the files that changed
            local_env.loader_cache = self.cache
            local_env.loader_cache_mtimes = self.cache_mtimes

        # Restore the localEnv and vault that were excluded from pickle
        self.localEnv = local_env
        self._renew_import_resolver()
        if not self._restore_external_manifests():
            logger.debug("cache invalidated: imported manifest changed")
            if not local_env.parent:
                local_env.loader_cache = {}
                local_env.loader_cache_mtimes = {}
            return False

        vault = local_env.get_vault()
        self.manifest.vault = vault
        self.manifest.readonly = bool(local_env.readonly)
        self.manifest.loadHook = self.load_yaml_include
        # as _set_spec() does on a load from YAML
        global_state.mode = "runtime"
        # XXX: RepoViews won't have yaml set, only used by commit(), so set there if needed
        if self.rootResource:
            # the pickle leaves it out, so its instances would evaluate unsafely;
            # attach it as a fresh load does, without what the last job cached
            self.attributes = {}
            self.statuses = {}
            self.super_maps = {}
            self.rootResource.set_attribute_manager(self)
            # reset computed outputs:
            self.rootResource._attributes = dict(
                outputs=cast(TopologySpec, self.rootResource.template).outputs
            )
            if not self.safe_mode:
                # the pickle leaves out environment variables
                for name in ("local", "secret"):
                    local_import = self.imports.get(name)
                    if local_import and local_import.external_instance:
                        local_import.external_instance._environ = os.environ.copy()
                self._set_root_environ()
        return True

    def _renew_import_resolver(self) -> None:
        """Give the spec a new import resolver from ``self.localEnv``."""
        if self.tosca and self.tosca.template.import_resolver:
            old = self.tosca.template.import_resolver
            self.tosca.template.import_resolver = self.get_import_resolver(
                old.ignoreFileNotFound, old.expand, old.config
            )

    def _restore_external_manifests(self) -> bool:
        assert self.localEnv
        external_manifests = list(self._importedManifests.values())
        for external, _import in external_manifests:
            if external.localEnv:
                continue
            if external.path is None:
                return False

            child_local_env = _import.find_local_env(self.localEnv, external.path)
            if not child_local_env:
                return False
            if not external._restore(child_local_env):
                return False

        self._importedManifests = {
            id(external[0].get_root_resource()): external
            for external in external_manifests
        }
        return True

    @staticmethod
    def _get_cache_version() -> str:
        """Identify the cache format and the version of Unfurl."""
        version = f"{YamlManifest.CACHE_VERSION} {__version__(True)}"
        if "commit" in (os.getenv("UNFURL_USE_CACHE") or ""):
            version += f" {get_package_digest()}"
        return version

    def _save_cache(self) -> None:
        """Pickle the YamlManifest object for faster loading."""
        use_cache = os.getenv("UNFURL_USE_CACHE") or ""
        if "nosave" not in use_cache and self.manifest.path:
            pickle_path = self.get_manifest_cache_path(self.manifest.path)
            if not self.cacheable:
                if os.path.exists(pickle_path):
                    os.remove(pickle_path)
                return
            os.makedirs(os.path.dirname(pickle_path), mode=0o700, exist_ok=True)
            # config_file_changed() only compares the file's size
            self.cache_mtimes[self.manifest.path] = os.path.getmtime(self.manifest.path)
            try:
                # owner-only: it can contain decrypted secrets
                with open(
                    pickle_path, "wb", opener=lambda p, flags: os.open(p, flags, 0o600)
                ) as f:
                    # the opener's mode applies only to a new file
                    os.fchmod(f.fileno(), 0o600)
                    pickle.dump(self, f, protocol=pickle.HIGHEST_PROTOCOL)
                logger.info(f"Saved manifest cache: {pickle_path}")
            except Exception as e:
                # Debug: find which attribute can't be pickled
                logger.warning(f"Failed to save cache", exc_info=True)
                logger.warning("Searching for unpickleable objects...")
                if "abort" in use_cache:
                    raise e
                find_unpickleable(self)
                # Delete corrupt pickle file
                if os.path.exists(pickle_path) and "keep_corrupt" not in use_cache:
                    try:
                        os.remove(pickle_path)
                        logger.debug(f"Removed corrupt pickle file: {pickle_path}")
                    except Exception:
                        pass

    @staticmethod
    def get_manifest_cache_path(manifest_path: str) -> str:
        """Get path to manifest cache for a given manifest path (e.g. ensemble/local/ensemble.yaml.pkl)."""
        dirpath, filename = os.path.split(manifest_path)
        return os.path.join(
            dirpath,
            "local",
            filename + ".pkl",
        )

    def _save_manifest(self, job: "Job") -> None:
        output = job.out or job.jobOptions.out
        if output:
            self.dump(output)
        else:
            if job.save_as_dry_run():
                dry_run_ensemble_path = job.log_path("planned", ".ensemble.yaml")
                logger.info(
                    "saving copy of ensemble as modified by this dry run to %s",
                    dry_run_ensemble_path,
                )
                output = io.StringIO()
                self.dump(output)
                ensemble_dir = os.path.dirname(dry_run_ensemble_path)
                if not os.path.exists(ensemble_dir):
                    os.makedirs(ensemble_dir)
                with open(dry_run_ensemble_path, "w") as f:
                    f.write(output.getvalue())
                job.out = output
            else:
                job.out = self.manifest.save()
                self._save_cache()
            # else:
            #     logger.verbose(
            #         "No changes detected to %s", self.path
            #     )

    def _save_last_job(
        self, job: "Job", jobRecord: CommentedMap, changed: bool
    ) -> None:
        # only save lastJob in manifest if something changed or dryrun
        if job.save_as_dry_run():
            jobLogPath = job.log_path("planned", ".yaml")
            self.lastJob = self.manifest.config["lastJob"] = jobRecord
        elif changed:
            jobLogPath = job.log_path("changes", ".yaml")
            self.lastJob = self.manifest.config["lastJob"] = jobRecord
        else:
            jobLogPath = job.log_path("jobs", ".yaml")
        jobLogRelPath = os.path.relpath(jobLogPath, self.get_base_dir())
        jobRecord["changelog"] = jobLogRelPath

    def commit_job(self, job: "Job") -> None:
        if job.jobOptions.planOnly:
            return
        jobRecord, changes, committed_changes = self.save_job(job)
        if not changes:
            logger.info("job run didn't make any changes; nothing to commit")
            return

        not_modified = job.save_as_dry_run() or not committed_changes
        if self.changeLogPath:
            jobLogPath = os.path.join(self.get_base_dir(), jobRecord["changelog"])
            if not_modified:
                # skip adding to "changes" folder, which is committed to git
                self.save_change_log(jobLogPath, jobRecord, changes, cleartext_yaml)
            else:
                # save two version of the changelog and append to the job log
                self.save_change_log(
                    job.log_path("jobs", ext=".yaml"),
                    jobRecord,
                    changes,
                    cleartext_yaml,
                )
                self.save_change_log(jobLogPath, jobRecord, committed_changes)
                self._append_log(job, jobRecord, committed_changes, jobLogPath, "")

        if not_modified:
            if job.jobOptions.commit:
                logger.info("Skipping commit because the job didn't make any changes.")
            return

        if job.jobOptions.commit and self.repo:
            if job.jobOptions.message is not None:
                message = job.jobOptions.message
            else:
                message = self.get_default_commit_message()

            # only commit the ensemble repository:
            ensembleRepo = self.repositories["self"]
            if ensembleRepo.is_dirty():
                ensembleRepo.commit(message, True)
                if job.jobOptions.push and ensembleRepo.gitrepo:
                    ensembleRepo.gitrepo.push()
                    self._warn_if_project_is_unpushed(ensembleRepo.gitrepo)

    def _warn_if_project_is_unpushed(self, ensemble_repo: GitRepo) -> None:
        """If the ensemble is on its own branch, warn if the project it's in has commits to push."""
        project = self.localEnv and self.localEnv.project
        if not project or not project.has_ensemble_branch(self.get_base_dir()):
            return
        project_repo = ensemble_repo.get_main_worktree()
        if project_repo is ensemble_repo:
            return
        count = project_repo.count_unpushed()
        if count:
            logger.warning(
                'Pushed the ensemble\'s branch "%s", but "%s" in %s has %s that Unfurl didn\'t push. '
                "Without them, a clone of the project may not list the ensemble, or has an older blueprint.",
                ensemble_repo.active_branch,
                project_repo.active_branch,
                os.path.normpath(project_repo.working_dir),
                "1 commit" if count == 1 else f"{count} commits",
            )

    def get_default_commit_message(self):
        jobRecord = self.manifest.config.get("lastJob")
        if jobRecord:
            return f"Updating status for job {jobRecord['changeId']}"
        else:
            return "Commit by Unfurl"

    def get_repo_status(self, dirty=False) -> str:
        return "".join([r.get_repo_status(dirty) for r in self.repositories.values()])

    def add_all(self) -> None:
        for repository in self.repositories.values():
            if not repository.read_only and repository.is_dirty():
                repository.add_all()

    def save_secrets(self) -> List[Path]:
        saved: List[Path] = []
        for repository in self.repositories.values():
            if not repository.read_only:
                more = repository.save_secrets()
                if more and not repository.repo:
                    logger.warning(
                        "encrypted secrets in %s which is not in a git repository",
                        repository.working_dir,
                    )
                saved.extend(more)
        return saved

    def commit(
        self,
        msg: str,
        add_all: bool = False,
        save_secrets=True,
        *,
        ensemble_only=False,
        author: Optional[str] = None,
    ) -> int:
        """Commit the dirty repositories this manifest references.

        Args:
            msg: the commit message.
            add_all: stage all changes in the repository, not just the tracked ones.
            save_secrets: encrypt and stage secret files before committing.
            ensemble_only: only commit the ensemble's own repository.
            author: optional git author, e.g. ``"Name <email>"``, defaults to git's config.
        """
        committed = 0
        save_secrets = save_secrets and (
            not self.localEnv or not self.localEnv.overrides.get("skip_secret_files")
        )
        if not ensemble_only:
            for repository in self.repositories.values():
                if repository.repo == self.repo:
                    continue
                if not repository.read_only and repository.is_dirty():
                    retVal = repository.commit(msg, add_all, save_secrets, author)
                    committed += retVal
                    if retVal:
                        logger.info("committed to %s: %s", repository.working_dir, msg)
        # if manifest was changed: # e.g. calling commit after a job was run
        #    if commits were made writeLock and save updated manifest??
        #    (note: endCommit will be omitted as changes.yaml isn't updated)
        ensembleRepo = self.repositories["self"]
        if ensembleRepo.is_dirty():
            retVal = ensembleRepo.commit(msg, add_all, save_secrets, author)
            committed += retVal
            if retVal:
                logger.info("committed to %s: %s", ensembleRepo.working_dir, msg)
        return committed

    def get_job_output_paths(self) -> List[str]:
        """The files and folders jobs write to, for this ensemble and the others in its project."""
        paths = [self.get_change_log_path()]
        ensembles = [self.path] if self.path else []
        project = self.localEnv and self.localEnv.project
        if project:
            files = [tpl.get("file") for tpl in project.localConfig.ensembles]
            ensembles.extend(os.path.join(project.projectRoot, f) for f in files if f)
        for ensemble in ensembles:
            paths.append(ensemble)
            paths.extend(job_output_paths(ensemble))
        return paths

    def get_change_log_path(self, folder="") -> str:
        "Path to jobs.tsv or custom named equivalent."
        return os.path.join(
            self.get_base_dir(), folder, self.changeLogPath or DefaultNames.JobsLog
        )

    def get_job_log_path(self, startTime, folder_name, ext=".yaml") -> str:
        name = os.path.basename(self.get_change_log_path())
        # try to figure out any custom name pattern from changelogPath:
        defaultName = os.path.splitext(DefaultNames.JobsLog)[0]
        currentName = os.path.splitext(name)[0]
        prefix, _, suffix = currentName.partition(defaultName)
        fileName = prefix + "job" + startTime + suffix + ext
        return os.path.join(self.get_base_dir(), folder_name, fileName)

    @cache
    def _load_job(self, changeId, folder, ext):
        pattern = self.get_job_log_path("*-" + changeId, folder, ext)
        paths = glob.glob(pattern)
        if not paths:
            logger.warning("job.yaml not found %s", pattern)
            return None
        logger.verbose("loading job.yaml %s", paths[0])
        with open(paths[0]) as job_file:
            return load_yaml(self.manifest.yaml, job_file.read(), None, True)

    def load_full_change_record(
        self, c: ChangeRecordRecord, folder="changes", ext=".yaml"
    ) -> Optional[ChangeRecordRecord]:
        if self.manifest.expanded.get("changes"):
            return c  # yaml already has the full change record
        job_yaml = self._load_job(c.changeId[:-4], folder, ext)
        if job_yaml:
            for changeSet in job_yaml["changes"]:
                if changeSet["changeId"] == c.changeId:
                    return self.load_config_change(changeSet)
        return None

    def _append_log(self, job, jobRecord, changes, job_path, folder):
        # append jobs.tsv
        if not changes:
            return
        log_path = self.get_change_log_path(folder)
        log_dir = os.path.dirname(log_path)
        jobLogRelPath = os.path.relpath(job_path, log_dir)
        if not os.path.isdir(log_dir):
            os.makedirs(log_dir)
        logger.info("saving changelog to %s", log_path)
        with open(log_path, "a") as f:
            attrs = dict(status=job.status.name)
            attrs.update(
                {
                    k: jobRecord[k]
                    for k in (
                        "status",
                        "startTime",
                        "specDigest",
                        "startCommit",
                        "summary",
                    )
                    if k in jobRecord
                }
            )
            attrs["changelog"] = jobLogRelPath
            f.write(job.log(attrs))

            for change in changes:
                readyState = change["readyState"]
                status = readyState.get("effective") or readyState.get("local")
                attrs = dict(
                    previousId=change.get("previousId", ""),
                    status=status,
                    target=change["target"],
                    operation=change["implementation"]["operation"],
                    changed=change["changed"],
                )
                if readyState.get("effective") and readyState.get("local"):
                    attrs["local"] = readyState["local"]
                for key in change.keys():
                    if ChangeRecordRecord.is_digest_key(key):
                        attrs[key] = change[key]
                attrs["summary"] = change["summary"]
                line = ChangeRecordRecord.format_log(change["changeId"], attrs)
                f.write(line)

    def save_change_log(self, fullPath, jobRecord, newChanges, yaml=None) -> None:
        try:
            changelog = CommentedMap()
            if self.manifest.path is not None:
                changelog["manifest"] = os.path.relpath(
                    self.manifest.path, os.path.dirname(fullPath)
                )
            changelog["job"] = jobRecord
            changelog["changes"] = list(newChanges)
            output = io.StringIO()
            (yaml or self.yaml).dump(changelog, output)
            if not os.path.isdir(os.path.dirname(fullPath)):
                os.makedirs(os.path.dirname(fullPath))
            logger.info("saving job changes to %s", fullPath)
            # owner-only: sanitizing can miss secrets
            with open(
                fullPath, "w", opener=lambda p, flags: os.open(p, flags, 0o600)
            ) as f:
                f.write(output.getvalue())
        except Exception:
            raise UnfurlError(f"Error saving changelog {self.changeLogPath}", True)
