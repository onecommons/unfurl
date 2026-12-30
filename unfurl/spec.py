# Copyright (c) 2020 Adam Souzis
# SPDX-License-Identifier: MIT
"""
TOSCA implementation
"""

import copy
from enum import Enum, Flag, auto
import sys
import traceback
from toscaparser.elements.interfaces import OperationDef
from toscaparser.elements.nodetype import NodeType
from toscaparser.elements.relationshiptype import RelationshipType
from .yamlloader import UnfurlSchemaError
from .projectpaths import File, FilePath

from .tosca_plugins import TOSCA_VERSION
from .util import (
    UnfurlError,
    UnfurlValidationError,
    get_base_dir,
    check_class_registry,
    env_var_value,
    validate_tosca_def,
)
from .eval import Ref, SafeRefContext, map_value, analyze_expr
from .result import ExternalValue, ResourceRef, ResultsList, serialize_value
from .merge import copy_dict, patch_dict, merge_dicts
from .logs import get_console_log_level
from .support import is_template, ContainerImage
from toscaparser.topology_template import TopologyTemplate
from toscaparser.tosca_template import ToscaTemplate
from toscaparser.entity_template import EntityTemplate
from toscaparser.nodetemplate import NodeTemplate
from toscaparser.capabilities import Capability
from toscaparser.relationship_template import RelationshipTemplate
from toscaparser.policy import Policy
from toscaparser.properties import Property
from toscaparser.elements.entity_type import EntityType, Namespace
from toscaparser.elements.statefulentitytype import StatefulEntityType
import toscaparser.workflow
import toscaparser.imports
import toscaparser.artifacts
import toscaparser.repositories
from toscaparser.common.exception import (
    ExceptionCollector,
    InvalidSchemaError,
    TOSCAException,
)
import os
from .logs import getLogger, Levels
import re
from typing import (
    TYPE_CHECKING,
    Dict,
    Iterator,
    Iterable,
    List,
    Optional,
    Mapping,
    Set,
    Tuple,
    Union,
    cast,
    Any,
)
from typing_extensions import Self
from ruamel.yaml.comments import CommentedMap
from toscaparser import functions

logger = getLogger("unfurl")


if TYPE_CHECKING:
    from .runtime import EntityInstance, HasInstancesInstance
    from .yamlloader import ImportResolver


class RefFunc(functions.Function):
    def result(self):
        return {self.name: self.args}

    def validate(self):
        pass


for func in ["eval", "ref", "get_artifact", "has_env", "get_env"]:
    functions.function_mappings[func] = RefFunc

toscaIsFunction = functions.is_function


def is_function(function):
    return toscaIsFunction(function) or Ref.is_ref(function) or is_template(function)


functions.is_function = is_function


def validate_unfurl_identifier(name):
    # should match NamedObject in unfurl json schema
    return re.match(r"^[A-Za-z._][A-Za-z0-9._:\-]*$", name) is not None


def encode_unfurl_identifier(name, escape=r"[^A-Za-z0-9._:-]"):
    def encode(match):
        return f"_{ord(match.group(0))}_"

    return re.sub(escape, encode, name)


def decode_unfurl_identifier(name):
    def decode(match):
        return chr(int(match.group(1)))

    return re.sub(r"-([0-9]+)-", decode, name)


def find_standard_interface(op):
    if op in StatefulEntityType.interfaces_node_lifecycle_operations:
        return "Standard"
    elif op in ["check", "discover", "revert"]:
        return "Install"
    elif op in StatefulEntityType.interfaces_relationship_configure_operations:
        return "Configure"
    else:
        return ""


__default_topology = None


def get_default_topology():
    global __default_topology
    if __default_topology is None:
        tpl = dict(
            tosca_definitions_version=TOSCA_VERSION,
            topology_template=dict(
                node_templates={"_default": {"type": "tosca.nodes.Root"}},
                relationship_templates={
                    "_default": {"type": "tosca.relationships.Root"}
                },
            ),
        )
        __default_topology = ToscaTemplate(yaml_dict_tpl=tpl)
    return __default_topology


def _patch(node, patchsrc, quote=False, tpl=None):
    if tpl is None:
        tpl = node.toscaEntityTemplate.entity_tpl
    ctx = SafeRefContext(node, dict(template=tpl))
    ctx.base_dir = getattr(patchsrc, "base_dir", ctx.base_dir)
    if quote:
        patch = copy.deepcopy(patchsrc)
    else:
        patch = serialize_value(map_value(patchsrc, ctx))
    logger.trace("patching node %s was %s", node.name, tpl)
    original = copy_dict(tpl)
    patched = patch_dict(tpl, patch, True)
    logger.trace("patched node %s: now %s", node.name, patched)
    patched.setdefault("metadata", {})["before_patch"] = original
    return patched


class ToscaSpec:
    InstallerType = "unfurl.nodes.Installer"
    topology: Optional["TopologySpec"] = None
    template: "ToscaTemplate"

    def evaluate_imports(self, toscaDef):
        if not toscaDef.get("imports"):
            return False
        modified = []
        for import_tpl in toscaDef["imports"]:
            if not isinstance(import_tpl, dict) or "when" not in import_tpl:
                modified.append(import_tpl)
                continue

            assert self.topology
            match = Ref(import_tpl["when"]).resolve_one(
                SafeRefContext(self.topology, trace=0)
            )
            if match:
                logger.debug(
                    "include import of %s, match found for %s",
                    import_tpl["file"],
                    import_tpl["when"],
                )
                modified.append(import_tpl)
            else:
                logger.verbose(
                    "skipping import of %s, no match for %s",
                    import_tpl["file"],
                    import_tpl["when"],
                )

        if len(modified) < len(toscaDef["imports"]):
            toscaDef["imports"] = modified
            return True
        return False

    def _overlay(self, overlays):
        ExceptionCollector.start()  # clears previous errors

        def _find_matches():
            assert self.topology
            for expression, _tpl in overlays.items():
                try:
                    match = Ref(expression).resolve_one(
                        SafeRefContext(self.topology, trace=0)
                    )
                    if not match:
                        continue
                    if isinstance(match, (list, ResultsList)):
                        for item in match:
                            yield (item, _tpl)
                    else:
                        yield (match, _tpl)
                except Exception:
                    ExceptionCollector.appendException(
                        UnfurlValidationError(
                            f'error evaluating decorator match expression "{expression}"',
                            log=True,
                        )
                    )

        matches = list(_find_matches())
        return [_patch(*m) for m in matches]

    def _parse_template(
        self,
        path: Optional[str],
        inputs: Optional[Dict[str, Any]],
        toscaDef: Dict[str, Any],
        resolver,
        fragment,
    ):
        # need to set a path for the import loader
        mode = self.validation_mode
        additionalProperties = False
        validate_type_type = False
        if mode is not None:
            additionalProperties = "additionalProperties" in mode
            validate_type_type = "types" in mode
            ToscaTemplate.strict = "reqcheck" in mode
        EntityTemplate.additionalProperties = additionalProperties
        EntityTemplate.validate_type_type = validate_type_type
        if resolver:
            # hack! set this now so the find_matching_node callback is invoked
            resolver.manifest.tosca = self
        input_values = toscaDef.get("input_values")
        if input_values:
            if inputs:
                inputs = dict(input_values, **inputs)
            else:
                inputs = input_values
        self.template = ToscaTemplate(
            path=path,
            parsed_params=inputs,
            yaml_dict_tpl=toscaDef,
            import_resolver=resolver,
            verify=False,  # we display the error messages ourselves so we don't need to verify here
            fragment=fragment,
        )
        ExceptionCollector.collecting = True  # don't stop collecting validation errors
        ExceptionCollector.near = " while instantiating the spec"
        self._topology_templates.clear()  # reset
        assert self.template.topology_template
        self.topology = TopologySpec(
            self.template.topology_template, self, None, inputs
        )
        self.load_imported_default_templates()
        self.load_workflows()
        self.groups = {
            g.name: GroupSpec(g, self.topology)
            for g in self.template.topology_template.groups
        }
        self.policies = {
            p.name: PolicySpec(p, self.topology)
            for p in self.template.topology_template.policies
        }

        # this ToscaSpec is now ready, now we can call validate_relationships()
        # which calls relationships() and may invoke the find_matching_node callback
        self.template.validate_relationships()
        self._post_node_filter_validation()
        ExceptionCollector.collecting = False

    def _apply_environment_defaults(self, toscaDef: Dict[str, Any]) -> bool:
        """Replace imported "default" templates with the environment's instances of the same name.

        Return True if ``toscaDef`` changed. A template that the ensemble declares isn't replaced."""
        resolver = self.template.import_resolver
        context = getattr(resolver and resolver.manifest, "context", None) or {}
        node_templates = toscaDef["topology_template"].setdefault("node_templates", {})
        added = {
            name: tpl
            for name, tpl in (context.get("instances") or {}).items()
            if name in self.default_templates
            and name not in node_templates
            and "imported" not in tpl
        }
        if not added:
            return False
        assert self.topology
        imports = list(toscaDef.get("imports") or [])
        for name, tpl in added.items():
            logger.info('Using "%s" from the environment instead of the default.', name)
            default = self.topology.node_templates[name].toscaEntityTemplate
            node_templates[name] = template = self.instance_to_template(tpl.copy())
            directives = template.get("directives") or []
            if "default" not in directives:
                template["directives"] = [*directives, "default"]
            template["metadata"] = dict(
                template.get("metadata") or {},
                should_implement=default.type_definition.global_name,
            )
            for import_tpl in context.get("imports") or []:
                prefix = import_tpl.get("namespace_prefix")
                if (
                    prefix
                    and template["type"].startswith(prefix + ".")
                    and import_tpl not in imports
                ):
                    imports.append(import_tpl)
        if imports:
            toscaDef["imports"] = imports
        return True

    def _patch(self, toscaDef, path, errorsSoFar):
        matches = None
        decorators = self.load_decorators()
        if decorators:
            logger.debug("found decorators %s", decorators)
            matches = self._overlay(decorators)
            # overlay uses ExceptionCollector
            ExceptionCollector.collecting = False
            # abort if overlay caused errors
            # report previously collected errors too
            self._check_exceptions(False, path)
        modified_imports = self.evaluate_imports(toscaDef)
        return matches or modified_imports

    def _check_exceptions(self, skip_validation, path):
        if get_console_log_level() == Levels.TRACE:
            full: Union[bool, int] = True
        elif get_console_log_level() < Levels.VERBOSE:
            full = 3
        else:
            full = False
        if ExceptionCollector.exceptionsCaught():
            message = "\n".join(ExceptionCollector.getExceptionsReport(full=full))
            if skip_validation:
                logger.warning("Found TOSCA validation failures:\n%s", message)
            else:
                raise UnfurlValidationError(
                    f"TOSCA validation failed for {path}: \n{message}",
                    ExceptionCollector.getExceptions(),
                )

    def __init__(
        self,
        toscaDef: Union[ToscaTemplate, Dict[str, Any]],
        spec: Optional[Dict[str, Any]] = None,
        path: Optional[str] = None,
        resolver=None,
        skip_validation: bool = False,
        fragment: str = "",
        validation_mode: Optional[str] = None,
    ):
        self.discovered: Optional[CommentedMap] = None
        self.nested_discovered: Dict[str, dict] = {}
        self.nested_topologies: List["TopologySpec"] = []
        self._topology_templates: Dict[int, "TopologySpec"] = {}
        self.default_templates: Set[str] = set()
        if validation_mode is None:
            self.validation_mode = os.getenv("UNFURL_VALIDATION_MODE") or ""
        else:
            self.validation_mode = validation_mode

        if spec:
            inputs = cast(Dict[str, Any], spec.get("inputs") or {})
        else:
            inputs = None

        if isinstance(toscaDef, ToscaTemplate):
            self.template: ToscaTemplate = toscaDef
            assert self.template.topology_template
            self.topology = TopologySpec(
                self.template.topology_template, self, None, inputs, path
            )
        else:
            self.template = None  # type: ignore
            topology_tpl = toscaDef.get("topology_template")
            if not topology_tpl:
                toscaDef["topology_template"] = dict(
                    node_templates={}, relationship_templates={}
                )
            if "tosca_definitions_version" not in toscaDef:
                toscaDef["tosca_definitions_version"] = TOSCA_VERSION

            if spec:
                self.load_instances(toscaDef, spec)

            logger.info("Validating TOSCA template at %s", path)
            try:
                self._parse_template(path, inputs, toscaDef, resolver, fragment)
                if self._apply_environment_defaults(toscaDef):
                    self._parse_template(path, inputs, toscaDef, resolver, fragment)
            except Exception:
                if (
                    not ExceptionCollector.exceptionsCaught()
                    or not self.template
                    or not self.topology  # type: ignore
                ):
                    raise  # unexpected error
            finally:
                ExceptionCollector.collecting = False

            # copy errors because self._patch() might clear them
            errorsSoFar = ExceptionCollector.exceptions[:]
            patched = self._patch(toscaDef, path, errorsSoFar)
            if patched:
                # overlay and evaluate_imports modifies tosaDef in-place, try reparsing it
                logger.debug("Applied patches, re-parsing TOSCA template")
                self._parse_template(path, inputs, toscaDef, resolver, fragment)
            else:  # restore previously errors
                ExceptionCollector.exceptions[:0] = errorsSoFar

            # do this after any patching
            exception = (
                "no_jsonschema_check" not in self.validation_mode
                and validate_tosca_def(toscaDef)
            )
            if exception:
                setattr(exception, "trace", traceback.extract_stack()[:-1])
                ExceptionCollector.exceptions.append(exception)
            self._check_exceptions(skip_validation, path)

    def __setstate__(self, state):
        self.__dict__.update(state)
        # Rebuild _topology_templates dict using new id() values as keys
        self._topology_templates = {
            id(ts.topology_template): ts
            for ts in self._topology_templates.values()
            if ts.__dict__
        }

    @property
    def substitution_node(self) -> Optional["NodeSpec"]:
        if self.topology:
            return self.topology.substitution_node
        return None

    @property
    def base_dir(self) -> str:
        if self.template.path is None:
            return ""
        return get_base_dir(self.template.path)

    @property
    def fragment(self) -> str:
        return self.template.fragment

    @property
    def import_resolver(self) -> Optional["ImportResolver"]:
        return self.template.import_resolver

    def _get_project_dir(self, home=False) -> Optional[str]:
        # hacky
        if self.import_resolver:
            manifest = self.import_resolver.manifest
            if manifest and manifest.localEnv:
                if home:
                    if manifest.localEnv.homeProject:
                        return manifest.localEnv.homeProject.projectRoot
                elif manifest.localEnv.project:
                    return manifest.localEnv.project.projectRoot
        return None

    def _get_local_env(self):
        """
        Returns the LocalEnv instance for this spec.
        """
        if self.template.import_resolver and self.template.import_resolver.manifest:
            return self.template.import_resolver.manifest.localEnv
        return None

    def load_decorators(self) -> CommentedMap:
        decorators = CommentedMap()
        for import_tpl, namespace_id in self.template.nested_tosca_tpls.values():
            imported = import_tpl.get("decorators")
            if imported:
                decorators = cast(CommentedMap, merge_dicts(decorators, imported))
        decorators = cast(
            CommentedMap,
            merge_dicts(decorators, self.template.tpl.get("decorators") or {}),
        )
        return decorators

    def load_imported_default_templates(self) -> None:
        assert self.topology
        self.nested_topologies = []  # reset
        for name, topology in self.template.nested_topologies.items():
            topology_spec = TopologySpec(topology, self, self.topology, path=name)
            self.nested_topologies.append(topology_spec)
            for nodeTemplate in list(topology.node_templates.values()):
                if "default" in nodeTemplate.directives:
                    self.default_templates.add(nodeTemplate.name)
                    if nodeTemplate.name not in self.topology.node_templates:
                        # move default template that weren't overridden to the root topology
                        topology.node_templates.pop(nodeTemplate.name)
                        nodeTemplate.topology_template = self.topology.topology_template
                        self.topology.topology_template.node_templates[
                            nodeTemplate.name
                        ] = nodeTemplate
                        nodeSpec = NodeSpec(nodeTemplate, self.topology)
                        self.topology.node_templates[nodeSpec.name] = nodeSpec

    def load_workflows(self) -> None:
        # we want to let different types defining standard workflows like deploy
        # so we need to support importing workflows
        assert self.topology
        workflows = {
            name: [Workflow(w, self.topology)]
            for name, w in self.template.topology_template.workflows.items()
        }
        for topology in self.template.nested_topologies.values():
            for name, w in topology.workflows.items():
                workflows.setdefault(name, []).append(Workflow(w, topology))
        self._workflows = workflows

    def get_workflow(self, workflow: str) -> Optional["Workflow"]:
        # XXX need api to get all the workflows with the same name
        wfs = self._workflows.get(workflow)
        if wfs:
            return wfs[0]
        else:
            return None

    def get_repository_path(self, repositoryName, file="", topology=None):
        assert self.topology
        baseArtifact = ArtifactSpec(
            dict(repository=repositoryName, file=file),
            topology=topology or self.topology,
        )
        if baseArtifact.repository:
            # may resolve repository url to local path (e.g. checkout a remote git repo)
            return baseArtifact.get_path()
        else:
            return None

    def get_all_node_templates(self) -> Iterator["NodeSpec"]:
        assert self.topology
        for node in self.topology.node_templates.values():
            yield node
        for topology in self.nested_topologies:
            for node in topology.node_templates.values():
                if "default" not in node.directives:
                    # default nodes are added to root topology in load_imported_default_templates()
                    yield node

    def get_template(self, name: str) -> Optional["EntitySpec"]:
        return self.topology and self.topology.get_template(name) or None

    def get_topology(self, node_template: NodeTemplate) -> Optional["TopologySpec"]:
        return self._topology_templates.get(id(node_template.topology_template))

    def node_from_template(self, node_template: NodeTemplate) -> Optional["NodeSpec"]:
        topology = self.get_topology(node_template)
        if topology:
            return cast(NodeSpec, topology.get_template(node_template.name))
        # create the missing topology if it is substituting a node
        topology_template = node_template.topology_template
        root_node_template = (
            topology_template.substitution_mappings
            and topology_template.substitution_mappings.sub_mapped_node_template
        )
        if root_node_template:
            parent = self.node_from_template(root_node_template)
            # creates a new TopologySpec
            if parent and parent.substitution:
                return cast(
                    NodeSpec, parent.substitution.get_template(node_template.name)
                )
        return None

    def _get_artifact_declared_tpl(
        self, repositoryName, file
    ) -> Optional[Dict[str, Any]]:
        # see if this is declared in a repository node template with the same name
        # copy the template because this is just like a reference to file in a repository, not an artifact owned by this node
        assert self.topology
        repository = self.topology.get_node_template(repositoryName)
        if repository:
            artifact = repository.artifacts.get(file)
            if artifact:
                return artifact.toscaEntityTemplate.entity_tpl.copy()
        return None

    def _get_artifact_spec_from_name(self, name) -> Dict[str, Any]:
        repository, sep, file = name.partition(":")
        file = decode_unfurl_identifier(file)
        artifact = self._get_artifact_declared_tpl(repository, file)
        if artifact:
            return artifact
        spec = CommentedMap(file=file)
        if repository:
            spec["repository"] = repository
        return spec

    def is_type_name(self, typeName):
        return (
            typeName in self.template.topology_template.custom_defs
            or typeName in EntityType.TOSCA_DEF
        )

    def load_instances(self, toscaDef, tpl):
        """
        Creates node templates for any instances defined in the spec

        .. code-block:: YAML

          spec:
                instances:
                  test:
                    installer: test
                installers:
                  test:
                    operations:
                      default:
                        implementation: TestConfigurator
                        inputs:"""
        node_templates = toscaDef["topology_template"]["node_templates"]
        for name, impl in tpl.get("installers", {}).items():
            if name not in node_templates:
                node_templates[name] = dict(type=self.InstallerType, properties=impl)
            else:
                raise UnfurlValidationError(
                    f'can not add installer "{name}", there is already a node template with that name'
                )

        for name, impl in tpl.get("instances", {}).items():
            if not isinstance(impl, dict):
                continue
            if name in node_templates:
                if "default" not in node_templates[name].get("directives", []):
                    continue  # allow default templates to be overridden
            # add this as a template
            if "template" not in impl:
                node_templates[name] = self.instance_to_template(impl.copy())
            elif isinstance(impl["template"], dict):
                node_templates[name] = impl["template"]

        if "discovered" in tpl:
            # node templates added dynamically by configurators
            self.discovered = tpl["discovered"]
            for nested_name, impl in tpl["discovered"].items():
                custom_types = impl.pop("custom_types", None)
                if ":" in nested_name:
                    self.nested_discovered[nested_name] = impl
                elif nested_name not in node_templates:
                    node_templates[nested_name] = impl
                if custom_types:
                    # XXX check for conflicts, throw error
                    toscaDef.setdefault("types", CommentedMap()).update(custom_types)

    def instance_to_template(self, impl):
        if "type" not in impl:
            impl["type"] = "unfurl.nodes.Default"
        installer = impl.pop("install", None)
        if installer:
            impl["requirements"] = [{"install": installer}]
        return impl

    def get_repository(
        self, name: str
    ) -> Optional[toscaparser.repositories.Repository]:
        return self.template and self.template.repositories.get(name)

    def _post_node_filter_validation(self):
        assert self.topology
        for nodespec in self.topology.node_templates.values():
            ExceptionCollector.near = f' in node template "{nodespec.nested_name}"'
            nodespec.requirements  # needed for substitution mapping
            if nodespec.substitution:
                # since our properties might have changed, apply the property mapping again
                nodespec.substitution.topology_template.substitution_mappings._substitute(
                    nodespec.toscaEntityTemplate, []
                )
            elif not nodespec.abstract:
                nodespec.toscaEntityTemplate.revalidate_properties()

    def _apply_node_filter_properties(
        self,
        source: NodeTemplate,
        target: EntityTemplate,
        target_spec: Optional["EntitySpec"],
        property_filters,
    ):
        for name, value in property_filters:
            if isinstance(value, dict):
                if "eval" in value:
                    if value["eval"] is None:
                        continue
                    value = value.copy()
                    value.setdefault("vars", {})["SOURCE"] = dict(
                        eval="::" + source.name
                    )
                elif "q" in value:
                    value = value["q"]
                else:
                    # add node_filter constraint to property to validate that it conforms to the node_filter criteria
                    # even if the property was computed or is modified
                    # XXX validate now if possible instead of relying on access time validation
                    prop = target.get_properties().get(name)
                    if not prop and target_spec:
                        # not set, so check the value it might get later
                        prop = target_spec.propertyDefs.get(name)
                    if prop:
                        # copy, the type's other templates share the schema
                        schema = prop.schema.schema.copy()
                        schema["constraints"] = [
                            *(schema.get("constraints") or []),
                            value,
                        ]
                        prop.schema.schema = schema
                        prop.schema._constraints_list = None
                    continue
            yield name, value

    def _match_filter(
        self,
        source: NodeTemplate,
        target_node: Optional["NodeSpec"],
        target: EntityTemplate,
        node_filter,
    ):
        # target can be a NodeTemplate, Capability or Artifact
        target_spec: Optional[EntitySpec] = target_node
        if target_node and target_node.toscaEntityTemplate is not target:
            if isinstance(target, Capability):
                target_spec = target_node.capabilities[target.name]
            elif isinstance(target, toscaparser.artifacts.Artifact):
                target_spec = target_node.artifacts[target.name]
            else:
                assert False, (
                    f"Unexpected node filter target {target.name} of type {type(target)}"
                )
        for name, value in self._apply_node_filter_properties(
            source,
            target,
            target_spec,
            get_nodefilters(dict(node_filter=node_filter), "properties"),
        ):
            logger.trace(
                f"applying node_filter to {target.name} on property {name}: {value}"
            )
            if target_spec:
                target_spec._update_property(name, value)
            else:
                target.update_property(name, value)
        return True

    def apply_node_filters(
        self, target: NodeTemplate, req_def: dict, source: NodeTemplate
    ) -> None:
        target_spec = self.node_from_template(target)
        if not req_def.get("node_filter"):
            return
        # apply self._match_filter to the node and any referenced capabilities and artifacts (by name or type)
        target._match_nodefilter(
            req_def["node_filter"],
            lambda entity, node_filter: self._match_filter(
                source, target_spec, entity, node_filter
            ),
        )

        requires = target.requirements
        for name, value in get_nodefilters(req_def, "requirements"):
            # annotate the target's requirements
            for r in requires:
                req_name, req_def = next(iter(r.items()))  # list only has one item
                if req_name == name:
                    r[name] = NodeType.merge_requirement_definition(req_def, value)
                    break
            else:
                if name in target.type_definition.requirement_definitions:  # type: ignore
                    logger.trace(
                        f"applying node_filter to {target.name} on requirement {name}: {value}"
                    )
                    requires.append({name: value})

    def find_matching_node(
        self, relTpl: RelationshipTemplate, req_name, req_def: dict
    ) -> Tuple[Optional[NodeTemplate], Optional[Capability]]:
        assert relTpl.source
        if relTpl.target:
            # found a match already (currently not set)
            self.apply_node_filters(relTpl.target, req_def, relTpl.source)
            return relTpl.target, relTpl.capability
        node: Optional[str] = req_def.get("node")
        capability = req_def.get("capability")
        source = self.node_from_template(relTpl.source)
        if not source:
            return None, None
        # evaluate constraints to find a match
        matches = source._find_requirement_candidates(req_def, node)
        found: Optional[Tuple[NodeTemplate, Capability]] = None
        for match in matches:
            capabilities: List[Capability] = relTpl.get_matching_capabilities(
                match.toscaEntityTemplate, capability, req_def
            )
            if capabilities:
                if found:
                    logger.debug(
                        f"Multiple matches found for requirement {req_name} of {relTpl.source.name}"
                    )
                    return None, None
                found = cast(NodeTemplate, match.toscaEntityTemplate), capabilities[0]
                self.apply_node_filters(
                    cast(NodeTemplate, match.toscaEntityTemplate),
                    req_def,
                    relTpl.source,
                )
        if found:
            return found
        # XXX if node_filter
        return None, None


def find_env_vars(props_iter):
    for propdef, attributes in props_iter:
        datatype = propdef.entity
        if (
            datatype.type == "map"
            and propdef.entry_schema_entity
            and propdef.entry_schema_entity.type == "unfurl.datatypes.EnvVar"
        ):
            value = attributes[propdef.name]
            if value:
                for key, item in value.items():
                    yield key, env_var_value(item)
        else:
            if datatype.type == "unfurl.datatypes.EnvVar":
                yield propdef.name, env_var_value(attributes[propdef.name])
            metadata = propdef.schema.get("metadata", {})
            if metadata.get("env_vars"):
                for name in metadata["env_vars"]:
                    yield name, env_var_value(attributes[propdef.name])


def find_props(attributes, propertyDefs: Dict[str, Property], flatten=False):
    if not attributes:
        return
    for propdef in propertyDefs.values():
        if propdef.name not in attributes:
            continue
        if propdef.entity.properties:
            # it's complex datatype
            value = attributes[propdef.name]
            if value:
                # descend into its properties
                yield from find_props(value, propdef.entity.properties, flatten)
            else:
                yield propdef, attributes
        elif not flatten or not propdef.entry_schema:
            yield propdef, attributes
        else:
            # its a list or map
            assert propdef.entry_schema
            properties = propdef.entry_schema_entity.properties
            value = attributes[propdef.name]
            if not value:
                continue
            if propdef.type == "map":
                for key, val in value.items():
                    if properties:
                        # descend into its properties
                        yield from find_props(val, properties, flatten)
                    else:
                        yield propdef, (key, val)
            elif propdef.type == "list":
                for val in value:
                    if properties:
                        # descend into its properties
                        yield from find_props(val, properties, flatten)
                    else:
                        yield propdef, val


class ToscaTypeId:
    """
    Represents a TOSCA type name with equality matching any subtype of the type.
    Exists so that, for example, ``::*::[.type=tosca.nodes.Compute]`` matches all node templates
    that are subtypes of ``tosca.nodes.Compute``.
    """

    def __init__(
        self, type_str: Optional[str], entity_type: Optional[EntityType] = None
    ):
        """
        :param type_str: Only used by eval expression engine, otherwise should be None
        :param entity_type: An EntityType instance representing the type.
        """
        # need to handle str, see eval_test(): "compare = type(value)(key)"
        if type_str is not None:
            self.type_name: Optional[str] = type_str
            assert not entity_type
            self.entity_type = None
        else:
            self.type_name = None
            self.entity_type = entity_type

    def __eq__(self, other) -> bool:
        if isinstance(other, ToscaTypeId):
            entity_type = self.entity_type or other.entity_type
            assert entity_type
            type_str = self.type_name or other.type_name
            assert type_str
            return entity_type.is_derived_from(type_str)
        elif isinstance(other, str):
            if self.entity_type:
                return self.entity_type.is_derived_from(other)
            else:
                return self.type_name == other
        else:
            return False

    def __str__(self) -> str:
        return self.entity_type.type if self.entity_type else self.type_name or ""  # type: ignore


# represents a node, capability or relationship
class EntitySpec(ResourceRef):
    _query_properties = ResourceRef._query_properties | frozenset(
        (
            "abstract",
            "artifacts",
            "directives",
            "metadata",
            "nested_name",
            "owner",
            "required",
            "type",
            "uri",
        )
    )

    class ReferenceType(Flag):
        Requirement = auto()
        Property = auto()
        Target = auto()
        OperationHost = auto()

    # XXX need to define __eq__ for spec changes
    def __init__(
        self, toscaNodeTemplate: Optional[EntityTemplate], topology: "TopologySpec"
    ):
        if not toscaNodeTemplate:
            toscaNodeTemplate = next(iter(topology.topology_template.nodetemplates))
        assert toscaNodeTemplate
        self.toscaEntityTemplate: EntityTemplate = toscaNodeTemplate
        self.topology: TopologySpec = topology
        self.spec: ToscaSpec = topology.spec
        self.name: str = toscaNodeTemplate.name
        if not validate_unfurl_identifier(self.name):
            ExceptionCollector.appendException(
                UnfurlValidationError(
                    f'"{self.name}" is not a valid TOSCA template name',
                    log=True,
                )
            )

        self.type = cast(str, toscaNodeTemplate.type)
        # this is referenced by another template or via property traversal
        self._isReferencedBy: Dict[EntitySpec, EntitySpec.ReferenceType] = {}
        # nodes have both properties and attributes
        # as do capability properties and relationships
        # but only property values are declared
        # XXX user should be able to declare default attribute values on templates
        self.propertyDefs: Dict[str, Property] = toscaNodeTemplate.get_properties()
        self.attributeDefs: Dict[str, Property] = {}
        self.properties: CommentedMap = CommentedMap(
            [(prop.name, prop.value) for prop in self.propertyDefs.values()]
        )
        if toscaNodeTemplate.type_definition:
            self.global_type = toscaNodeTemplate.type_definition.global_name
            # add attributes definitions
            attrDefs = toscaNodeTemplate.type_definition.get_attributes_def()
            self.defaultAttributes: Dict[str, Any] = {
                prop.name: prop.default
                for prop in attrDefs.values()
                if prop.name not in ["tosca_id", "state", "tosca_name"]
            }
            for name, aDef in attrDefs.items():
                prop = Property(
                    name,
                    aDef.default,
                    aDef.schema,
                    toscaNodeTemplate.type_definition.custom_def,
                )
                self.propertyDefs[name] = prop
                self.attributeDefs[name] = prop
            # now add any property definitions that haven't been defined yet
            # i.e. missing properties without a default and not required
            props_def = toscaNodeTemplate.type_definition.get_properties_def()
            for pDef in props_def.values():
                if pDef.schema and pDef.name not in self.propertyDefs:
                    self.propertyDefs[pDef.name] = Property(
                        pDef.name,
                        pDef.default,
                        pDef.schema,
                        toscaNodeTemplate.custom_def,
                    )
        else:
            self.global_type = self.type
            self.defaultAttributes = {}

    def add_reference(self, entity: "EntitySpec", ref_type: ReferenceType):
        """
        Add a reference to this EntitySpec from another EntitySpec.
        If the entity is already referenced, update the flags.
        """
        if entity in self._isReferencedBy:
            self._isReferencedBy[entity] |= ref_type
        else:
            self._isReferencedBy[entity] = ref_type

    def has_reference(self, entity: "EntitySpec", ref_type: ReferenceType):
        return self._has_reference(self._isReferencedBy, entity, ref_type)

    @staticmethod
    def _has_reference(
        references: Dict["EntitySpec", "EntitySpec.ReferenceType"],
        entity: "EntitySpec",
        ref_type: ReferenceType,
    ):
        if entity not in references:
            return False
        return references[entity] & ref_type

    def _update_property(self, prop, value):
        # should only be called while parsing
        self.properties[prop] = value
        if prop in self.propertyDefs:
            self.propertyDefs[prop].value = value
        if prop in self.attributeDefs:
            self.attributeDefs[prop].value = value
        was_set = prop in self.toscaEntityTemplate.get_properties()
        self.toscaEntityTemplate.update_property(prop, value)
        added = self.toscaEntityTemplate.get_properties().get(prop)
        if added and not was_set and prop in self.propertyDefs:
            # keep the constraints node_filters added while it was unset
            added.schema = self.propertyDefs[prop].schema

    def _resolve_prop(self, key: str) -> "EntitySpec":
        # Returns the EntitySpec associated with this property.
        # If it's plain property, return self
        # if the property is computed, resolve the expression as a template expression to recursively find the EntitySpec it depends on.
        # called by _resolve
        prop = self.propertyDefs[key]
        value = prop.value or prop.default
        if value and is_function(value):
            # treat default like a constraint
            # evaluate expression as a template expression and if it resolves to
            result = Ref(value).resolve(SafeRefContext(self))
            if result and isinstance(result[0], EntitySpec):
                return result[0]
        return self

    def is_property_set(self, name: str) -> bool:
        return (
            name in self.toscaEntityTemplate._properties_tpl
            if self.toscaEntityTemplate._properties_tpl
            else False
        )

    def _get_prop(self, name: str):
        # name starts with .
        # overrides ResourceRef._get_prop
        if name == ".type":
            return ToscaTypeId(
                None, self.toscaEntityTemplate.type_definition
            )  # handles subtyping
        else:
            return super()._get_prop(name)

    def _resolve(self, key):
        """Expose attributes to eval expressions"""
        # see ResourceRef
        if key in ["name", "type", "uri", "groups", "policies"]:
            return getattr(self, key)
        if key in self.propertyDefs:
            return self._resolve_prop(key)
        raise KeyError(key)

    @property
    def owner(self) -> Self:
        return self

    @property
    def all(self):
        return self.topology.all

    def get_interfaces(self) -> List[OperationDef]:
        return self.toscaEntityTemplate.interfaces

    @property
    def groups(self):
        if not self.spec:
            return
        for g in self.spec.groups.values():
            if self.name in g.members:
                yield g

    @property
    def policies(self) -> Iterable["PolicySpec"]:
        return []

    def is_compatible_target(self, targetStr: str) -> bool:
        if self.name == targetStr:
            return True
        return self.toscaEntityTemplate.is_derived_from(targetStr)

    def is_compatible_type(self, typeStr: str) -> bool:
        return self.toscaEntityTemplate.is_derived_from(typeStr)

    @property
    def uri(self) -> str:
        return self.get_uri()

    def get_uri(self) -> str:
        if (
            not self.topology.parent_topology
            or self.topology.substitute_of
            or not isinstance(self.topology.topology_template.custom_defs, Namespace)
        ):
            # just return the name if we are in the root topology or a nested substituted topology
            # (for the latter we could use nested_name except serialization and loading already knows the topology)
            return self.name  # XXX
        else:
            return f"{self.name}@{self.topology.topology_template.custom_defs.namespace_id}"

    def __repr__(self):
        return f"{self.__class__.__name__}('{self.nested_name}')"

    @property
    def nested_name(self) -> str:
        if self.topology.substitute_of:
            return self.topology.substitute_of.nested_name + ":" + self.name
        return self.name

    @property
    def artifacts(self) -> Dict[str, "ArtifactSpec"]:
        return {}

    def iter_all_artifacts(self) -> Iterator["ArtifactSpec"]:
        """
        Iterator that yields artifacts from this entity's artifacts,
        then from all LocalRepository templates in the topology.
        """
        # First yield artifacts from self.artifacts
        for artifact in self.artifacts.values():
            yield artifact

        # Then yield artifacts from each LocalRepository
        for localStore in self.topology.find_matching_templates(
            "unfurl.nodes.LocalRepository"
        ):
            for artifact in localStore.artifacts.values():
                yield artifact

    def get_template(self, name) -> Optional["EntitySpec"]:
        return self.topology.get_template(name)

    @staticmethod
    def get_name_from_artifact_spec(artifact_tpl: Dict[str, Any]) -> str:
        name = artifact_tpl.get(
            "name", encode_unfurl_identifier(artifact_tpl.get("file", ""))
        )
        repository_name = artifact_tpl.get("repository", "")
        if repository_name:
            return repository_name + "--" + name
        else:
            return name

    def find_or_create_artifact(
        self,
        nameOrTpl: Union[str, Dict[str, str], toscaparser.artifacts.Artifact],
        path=None,
        predefined=False,
    ):
        # nameOrTpl can be a string, a dict with "file" and "repository" keys, or an Artifact
        # if predefined is True only return an existing artifact, otherwise create an anonymous, inline artifact from nameOrTpl if none is found
        if not nameOrTpl:
            return None
        if isinstance(nameOrTpl, toscaparser.artifacts.Artifact):
            current = self.artifacts.get(nameOrTpl.name)
            # add artifact to self if missing
            if current:
                assert current.toscaEntityTemplate == nameOrTpl
                return current
            else:
                current = ArtifactSpec(nameOrTpl, self, path=path)
                self.artifacts[nameOrTpl.name] = current
            return current
        elif isinstance(nameOrTpl, str):
            name = nameOrTpl
            artifact = self.artifacts.get(nameOrTpl)
            if artifact:
                return artifact
            repositoryName: Optional[str] = ""
        else:
            tpl = nameOrTpl
            # inline, anonymous templates can only specify a file and repository
            # because ArtifactInstance don't have way to refer to the inline template
            # and only encode the file and repository in get_name_from_artifact_spec()
            name = nameOrTpl["file"]
            repositoryName = nameOrTpl.get("repository")

        # if the artifact is defined in a repository, make a copy of it
        if not repositoryName:
            # see if artifact is declared in local repository
            for localStore in self.topology.find_matching_templates(
                "unfurl.nodes.LocalRepository"
            ):
                artifact = localStore.artifacts.get(name)
                if artifact:
                    # found, make a inline copy
                    tpl = artifact.toscaEntityTemplate.entity_tpl.copy()
                    tpl["name"] = name
                    tpl["repository"] = localStore.name
                    break  # XXX error if more than one artifact with the same name?
            else:
                if predefined and not check_class_registry(name):
                    # check_class_registry() allows us to treat configurator names as artifacts
                    # (so they can be used in the implementation shorthand)
                    logger.warning(f"no artifact named {name} found")
                    return None

                # otherwise name not found, assume it's a file path or URL
                tpl = dict(file=name)
        else:
            # see if this is declared in a repository node template with the same name
            artifact_tpl = self.spec._get_artifact_declared_tpl(repositoryName, name)
            if artifact_tpl:
                tpl = artifact_tpl
                if "repository" not in tpl:
                    tpl["repository"] = repositoryName
            else:
                if predefined:
                    logger.warning(
                        f"no artifact named {name} in repository {repositoryName} found"
                    )
                    return None
                else:
                    tpl = dict(file=name, repository=repositoryName)

        # create an anonymous, inline artifact
        return ArtifactSpec(tpl, self, path=path)

    @property
    def abstract(self) -> str:
        return ""

    @property
    def directives(self):
        return []

    @property
    def tpl(self) -> Dict[str, Any]:
        return self.toscaEntityTemplate.entity_tpl

    @property
    def metadata(self) -> Dict[str, Any]:
        # return merged template and type metadata
        return self.toscaEntityTemplate.metadata

    def get_interface_requirements(self) -> List[str]:
        return self.toscaEntityTemplate.get_interface_requirements()

    def find_props(self, attributes):
        yield from find_props(attributes, self.propertyDefs)

    @property
    def base_dir(self) -> str:
        base_dir = getattr(
            self.toscaEntityTemplate.entity_tpl,
            "base_dir",
            self.toscaEntityTemplate._source,
        )
        if base_dir:
            return base_dir
        elif self.spec:
            return self.spec.base_dir
        else:
            return ""

    def aggregate_only(self):
        "The template is only the sum of its parts."
        for iDef in self.get_interfaces():
            # XXX need to a much better to indicate that this operation doesn't instantiate a live resource
            if iDef.entry_state != "initial":
                if iDef.interfacename in ("Standard", "Configure"):
                    return False
                if iDef.interfacename == "Install" and iDef.name == "discover":
                    return False
        # no implementations found
        return True

    def validate(self) -> None:
        """
        Raises UnfurlValidationError on failure.
        """
        pass

    @property
    def required(self) -> bool:
        "Return True if this template is required by a non-default template or by the topology root if there is one."
        if self.topology.substitute_of:
            for template in self.topology.node_templates.values():
                template.requirements  # _get_roots() needs the references this adds
        for root in _get_roots(self):
            if self.topology.substitution_node:
                if self.topology.substitution_node is root:
                    # require if a root of this template is the substitution_template
                    if self.topology.substitute_of:
                        return self.topology.substitute_of.required
                    return True
            elif "default" not in root.directives:
                # otherwise require when there is a root that isn't a defaults template
                return True
        return False

    @property
    def environ(self):
        return os.environ


def _get_roots(node: EntitySpec, seen=None):
    # node can reference each other's properties, so we need to handle circular references
    if seen is None:
        seen = set()
    yield node
    for parent in node._isReferencedBy:
        if parent not in seen:
            seen.add(parent)
            yield from _get_roots(parent, seen)


# (see NodeSpec.requirement_constraints())
# def extract_req(expr, var_list=()) -> str:
#     result = analyze_expr(expr, var_list)
#     if not result:
#         return ""
#     expr_list = result.get_keys()
#     try:
#         i = expr_list.index(".targets")
#         return expr_list[i + 1]
#     except:
#         return ""  # not found


class NodeSpec(EntitySpec):
    _query_properties = EntitySpec._query_properties | frozenset(
        (
            "capabilities",
            "configured_by",
            "hosted_on",
            "relationships",
            "requirements",
            "requirements_dict",
            "sources",
            "substitution",
            "targets",
        )
    )

    # has attributes: tosca_id, tosca_name, state, (3.4.1 Node States p.61)
    def __init__(
        self,
        template: Optional[NodeTemplate] = None,
        topology: Optional["TopologySpec"] = None,
    ):
        if not template:
            template = next(
                iter(get_default_topology().topology_template.nodetemplates)
            )
            spec = ToscaSpec(get_default_topology())
            topology = spec.topology
        assert topology
        EntitySpec.__init__(self, template, topology)
        self._capabilities: Optional[Dict[str, "CapabilitySpec"]] = None
        self._requirements_dict: Optional[Dict[str, "RequirementSpec"]] = None
        self._requirements: Optional[List["RequirementSpec"]] = None
        self._relationships: List["RelationshipSpec"] = []
        self._artifacts: Optional[Dict[str, "ArtifactSpec"]] = None
        self._substitution: Optional["TopologySpec"] = None
        # self._requirement_constraints: Optional[Dict[str, List[str]]] = None

    @property
    def substitution(self) -> Optional["TopologySpec"]:
        if self._substitution is not None:
            return self._substitution
        if self.toscaEntityTemplate.substitution:
            self._substitution = TopologySpec(
                self.toscaEntityTemplate.substitution.topology, self.spec, self.topology
            )
        return self._substitution

    def _resolve(self, key: str):
        try:
            return super()._resolve(key)
        except KeyError:
            req = self.get_requirement(key)
            if not req:
                raise KeyError(key)
            relationship = req.relationship
            if relationship:
                # XXX hack!
                relationship.toscaEntityTemplate.entity_tpl = req.entity_tpl
            return relationship

    @property
    def artifacts(self) -> Dict[str, "ArtifactSpec"]:
        if self._artifacts is None:
            # XXX should artifacts with repository name check if repository is reified and has an associated artifact with file name?
            self._artifacts = {  # type: ignore
                name: ArtifactSpec(artifact, self)
                for name, artifact in self.toscaEntityTemplate.artifacts.items()
            }
        return self._artifacts

    @property
    def policies(self) -> Iterable["PolicySpec"]:
        if not self.spec:
            return
        for p in self.spec.policies.values():
            if p.toscaEntityTemplate.targets_type == "groups":
                # the policy has groups as members, see if this node's groups is one of them
                if p.members & {g.name for g in self.groups}:
                    yield p
            elif p.toscaEntityTemplate.targets_type == "node_templates":
                if self.name in p.members:
                    yield p

    @property
    def targets(self) -> Dict[str, Union[EntitySpec, List[EntitySpec]]]:
        dep: Dict[str, Union[EntitySpec, List[EntitySpec]]] = {}
        for req in self.requirements:
            if req.relationship and req.relationship.target:
                if req.name in dep:
                    target = dep[req.name]
                    if isinstance(target, list):
                        target.append(req.relationship.target)
                    else:
                        dep[req.name] = [target, req.relationship.target]
                else:
                    dep[req.name] = req.relationship.target
        return dep

    @property
    def sources(self) -> Dict[str, Union[EntitySpec, List[EntitySpec]]]:
        dep: Dict[str, Union[EntitySpec, List[EntitySpec]]] = {}
        for cap in self.capabilities.values():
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

    @property
    def requirements(self) -> List["RequirementSpec"]:
        if self._requirements is None:
            self._requirements = []
            nodeTemplate = cast(NodeTemplate, self.toscaEntityTemplate)
            assert self.topology
            has_substitution = self.toscaEntityTemplate.substitution
            for relTpl, req, req_type_def in nodeTemplate.relationships:
                name, value = next(iter(req.items()))
                if has_substitution and relTpl.target:
                    type_req = nodeTemplate.type_definition.get_requirement_definition(
                        name
                    )
                    if type_req and type_req.get("node") == relTpl.target.name:
                        # predefined templates declared on type definition
                        # will be created in the nested topology, not the outer one
                        logger.debug(
                            f'Omitting requirement "{name}" on substituted template "{self.name}": the target node "{relTpl.target.name}" is only declared on the type.'
                        )
                        continue
                if isinstance(value, str):
                    entity_tpl = dict(node=value)
                else:
                    entity_tpl = value
                reqSpec = RequirementSpec(name, entity_tpl, self, req_type_def)
                target = None
                if relTpl.target:
                    # skip conditional template with missing requirements
                    # (use _missing_requirements to avoid triggering requirements resolution early (should have already happened)
                    if (
                        "conditional" not in relTpl.target.directives
                        or not relTpl.target._missing_requirements
                    ):
                        target = relTpl.target
                    else:
                        logger.debug(
                            f'Skipping the target node "{relTpl.target.name}" on requirement "{name}" on template "{self.name}": it is conditional and has missing requirements.'
                        )
                if target:
                    nodeSpec = self.spec.node_from_template(relTpl.target)
                    if nodeSpec:
                        nodeSpec.add_relationship(reqSpec)
                        nodeSpec.add_reference(self, self.ReferenceType.Requirement)
                    else:
                        msg = f'Missing target node "{relTpl.target.name}" for requirement "{name}" on "{self.name}"'
                        ExceptionCollector.appendException(UnfurlValidationError(msg))
                else:
                    relSpec = RelationshipSpec(relTpl, self.topology)
                    reqSpec.relationship = relSpec
                    relSpec.requirement = reqSpec
                    if relTpl.is_default_connection():
                        # add to topology default_requirements:
                        self.topology.add_default_relationship(relSpec)
                self._requirements.append(reqSpec)
        return self._requirements

    @property
    def requirements_dict(self) -> Dict[str, "RequirementSpec"]:
        if self._requirements_dict is None:
            self._requirements_dict = {}
            for reqSpec in self.requirements:
                name = reqSpec.name
                if name in self._requirements_dict:
                    logger.warning(
                        f"More than one requirement for {name} on {self.nested_name} not supported"
                        f" -- replacing {self._requirements_dict[name].entity_tpl} with {reqSpec.entity_tpl}.",
                    )
                self._requirements_dict[name] = reqSpec
        return self._requirements_dict

    def get_requirement(self, name: str) -> Optional["RequirementSpec"]:
        return self.requirements_dict.get(name)

    def get_relationship(self, name: str) -> Optional["RelationshipSpec"]:
        req = self.requirements_dict.get(name)
        if not req:
            return None
        return req.relationship

    @property
    def relationships(self) -> List["RelationshipSpec"]:
        """
        returns a list of RelationshipSpecs that are targeting this node template.
        """
        for r in cast(
            NodeTemplate, self.toscaEntityTemplate
        ).get_relationship_templates():
            assert r.source
            # calling requirement property will ensure the RelationshipSpec is properly linked
            template = self.spec.node_from_template(r.source)
            if template:
                template.requirements
        return self._get_relationship_specs()

    def _get_relationship_specs(self) -> List["RelationshipSpec"]:
        # get_relationship_templates() is a list of RelationshipTemplates that target the node
        rel_templates = cast(
            NodeTemplate, self.toscaEntityTemplate
        ).get_relationship_templates()
        if len(self._relationships) != len(rel_templates):
            rIds = {id(r.toscaEntityTemplate) for r in self._relationships}
            for r in rel_templates:
                if id(r) not in rIds and r.capability:
                    self._relationships.append(RelationshipSpec(r, self.topology, self))
        return self._relationships

    def get_capability_interfaces(self) -> List[OperationDef]:
        idefs = [r.get_interfaces() for r in self._get_relationship_specs()]
        return [i for elem in idefs for i in elem if i.name != "default"]

    def get_requirement_interfaces(self) -> List[OperationDef]:
        idefs = [r.get_interfaces() for r in self.requirements]
        return [i for elem in idefs for i in elem if i.name != "default"]

    @property
    def capabilities(self) -> Dict[str, "CapabilitySpec"]:
        if self._capabilities is None:
            self._capabilities = {
                c.name: CapabilitySpec(self, c)
                for c in self.toscaEntityTemplate.get_capabilities_objects()
            }
        return self._capabilities  # type: ignore

    def get_capability(self, name) -> Optional["CapabilitySpec"]:
        return self.capabilities.get(name)

    def add_relationship(self, reqSpec: "RequirementSpec"):
        # self is the target node, find the source for the give RequirementSpec
        source_topology = reqSpec.parentNode.topology
        substituted = source_topology.parent_topology is self.topology
        if (
            source_topology
            and substituted
            and source_topology.substitution_node
            and reqSpec.parentNode.name == source_topology.substitution_node.name
        ):
            # use the name of the node in the target's topology
            assert source_topology.substitute_of
            req_source_name = source_topology.substitute_of.name
        else:
            req_source_name = reqSpec.parentNode.name
        # find the relationship for this requirement:
        for relSpec in self._get_relationship_specs():
            # the RelationshipTemplate should have had the source node assigned by the tosca parser
            # XXX this won't distinguish between more than one relationship between the same two nodes
            # to fix this have the RelationshipTemplate remember the name of the requirement
            rel_source_name = relSpec.toscaEntityTemplate.source.name
            if (
                relSpec.toscaEntityTemplate.source.topology_template
                is source_topology.topology_template
            ):
                _req_source_name = reqSpec.parentNode.name
            else:
                _req_source_name = req_source_name
            if rel_source_name == _req_source_name:
                reqSpec.relationship = relSpec
                if not relSpec.requirement:
                    relSpec.requirement = reqSpec
                    relSpec.add_reference(self, self.ReferenceType.Target)
                elif relSpec.requirement.name != reqSpec.name:
                    continue
                assert (
                    not relSpec.requirement or relSpec.requirement.name == reqSpec.name
                ), (
                    rel_source_name,
                    relSpec.requirement,
                    reqSpec,
                )
                assert (
                    not reqSpec.relationship
                    or reqSpec.relationship.name == relSpec.name
                ), (
                    reqSpec.relationship,
                    relSpec,
                )
                break
        else:
            msg = f'Relationship not found for requirement "{reqSpec.name}" on "{reqSpec.parentNode}" targeting "{self.name}"'
            ExceptionCollector.appendException(UnfurlValidationError(msg))

    @property
    def abstract(self) -> str:
        for name in (
            "substitute",
            "select",
        ):
            if name in self.toscaEntityTemplate.directives:
                return name
        if self.tpl.get("imported"):
            return "select"
        return ""

    @property
    def directives(self):
        return self.toscaEntityTemplate.directives

    def needs_requirements(self) -> List[str]:
        # return a list of requirement names that are missing a target node template
        return list(self.toscaEntityTemplate.missing_requirements) + list(
            self.toscaEntityTemplate._invalid_requirements
        )

    def validate(self):
        super().validate()
        if "conditional" in self.directives:
            return  # its requirements can be missing: a deploy leaves it out, but it can be deleted
        missing = self.toscaEntityTemplate.missing_requirements
        if missing:
            raise UnfurlValidationError(
                f'Node template "{self.name}" is missing requirements: {",".join(list(missing))}'
            )
        if self.toscaEntityTemplate._invalid_requirements:
            raise UnfurlValidationError(
                f'Node template "{self.name}" has requirements targeting invalid node templates: {self.toscaEntityTemplate._invalid_requirements}'
            )

    # XXX what are the semantics to determine which properties imply this relationship?
    # @property
    # def requirement_constraints(self) -> Dict[str, List[str]]:
    #     if self._requirement_constraints is None:
    #         # for properties that are computed with expressions that depend on a requirement
    #         # build a map of "reverse" expressions from the requirement to the property
    #         # so that if requirement is missing we can compute it from the property if the property was set via another constraint
    #         self._requirement_constraints = {}
    #         for prop in self.propertyDefs.values():
    #             # only consider the default expression declared on the type
    #             if not is_function(prop.default):
    #                 continue
    #             requirement = extract_req(prop.default)
    #             if requirement:  # if the property depends
    #                 self._requirement_constraints.setdefault(requirement, []).append(f".::{prop.name}")

    #         for name, req in self.requirements.items():
    #             for prop, value in req.get_nodefilter_properties():
    #                 if isinstance(value, dict):
    #                     expr = value.get("eval")
    #                     # if expr then this is a constraint, see if it points at a requirement
    #                     # e.g. $SOURCE::.targets::{requirement}
    #                     requirement = extract_req(expr, ["SOURCE"]) if expr else ""
    #                     if requirement:
    #                         # the requirement will match the node that set this property
    #                         self._requirement_constraints.setdefault(requirement, []).append(
    #                             f".targets::{name}::{prop}"
    #                         )
    #     return self._requirement_constraints

    def _find_requirement_candidates(
        self, req_tpl: dict, nodetype: Optional[str]
    ) -> Set["NodeSpec"]:
        "Return a list of nodes that match this requirement's constraints"
        if nodetype and isinstance(self.toscaEntityTemplate.custom_def, Namespace):
            node_type_namespace = self.toscaEntityTemplate.custom_def.find_namespace(
                req_tpl.get("!namespace-node")
            )
            try:
                ExceptionCollector.pause()
                nodetype = StatefulEntityType(
                    nodetype, StatefulEntityType.NODE_PREFIX, node_type_namespace
                ).global_name
            except TOSCAException as e:
                logger.debug(
                    f'requirement node type "%s" not found in namespace "%s"',
                    nodetype,
                    node_type_namespace.namespace_id,
                )
            finally:
                ExceptionCollector.resume()

        matches: Set[NodeSpec] = set()
        for c in get_nodefilter_matches(req_tpl):
            if is_function(c) or (isinstance(c, str) and ("::" in c or "$" in c)):
                results = cast(
                    List[NodeSpec], Ref(c).resolve(SafeRefContext(self, trace=0))
                )
            else:
                match = self.topology.get_node_template(c)
                if not match:
                    continue
                results = [match]
            if nodetype:
                results = [r for r in results if r.is_compatible_type(nodetype)]
            matches.update(results)
        return matches

    def _configured_by(self, seen) -> Iterator["NodeSpec"]:
        for cap in self.capabilities.values():
            for rel in cap.relationships:
                if rel.source:
                    if id(rel.source) in seen:
                        logger.debug(
                            f"Circular operational dependency during configured_by in {seen}",
                            extra=dict(log_once=True),
                        )
                        continue
                    seen[id(rel.source)] = rel.source

                    if rel.is_compatible_type("unfurl.relationships.Configures"):
                        yield rel.source
                    yield from rel.source._configured_by(seen)

    @property
    def configured_by(self) -> List["NodeSpec"]:
        return list(self._configured_by({}))

    def _hosted_on(self, seen) -> Iterator["NodeSpec"]:
        for req in self.requirements:
            if (
                req.relationship
                and req.relationship.target
                and (
                    req.name == "host"
                    or req.relationship.is_compatible_type(
                        "tosca.relationships.HostedOn"
                    )
                )
            ):
                target = req.relationship.target
                if id(target) in seen:
                    logger.debug(
                        f"Circular operational dependency for {target} with hosted_on in {seen}",
                        extra=dict(log_once=True),
                    )
                    continue
                seen[id(target)] = target
                yield target
                yield from target._hosted_on(seen)

    @property
    def hosted_on(self) -> List["NodeSpec"]:
        return list(self._hosted_on({}))


class RelationshipSpec(EntitySpec):
    """
    Links a RequirementSpec to a CapabilitySpec.
    """

    _query_properties = EntitySpec._query_properties | frozenset(
        (
            "capability",
            "default_for",
            "source",
            "target",
        )
    )

    ANY = RelationshipTemplate.ANY

    def __init__(
        self,
        template: Optional[RelationshipTemplate] = None,
        topology: Optional["TopologySpec"] = None,
        targetNode: Optional[NodeSpec] = None,
    ):
        # template is a RelationshipTemplate
        # It is a full-fledged entity with a name, type, properties, attributes, interfaces, and metadata.
        # its connected through target, source, capability
        # its RelationshipType has valid_target_types
        if not template:
            template = get_default_topology().topology_template.relationship_templates[
                "_default"
            ]
            spec = ToscaSpec(get_default_topology())
            topology = spec.topology
        assert topology
        EntitySpec.__init__(self, template, topology)
        self.requirement: Optional[RequirementSpec] = None
        self.capability: Optional[CapabilitySpec] = None
        if targetNode:
            assert targetNode.toscaEntityTemplate is template.target, (
                self,
                targetNode.toscaEntityTemplate,
                template.target,
            )
            for c in targetNode.capabilities.values():
                if c.toscaEntityTemplate is template.capability:
                    self.capability = c
                    break
            else:
                raise UnfurlError(
                    "capability %s not found in %s for %s"
                    % (
                        template.capability.name,
                        [c.name for c in targetNode.capabilities.values()],
                        targetNode.name,
                    )
                )

    @property
    def source(self) -> Optional[NodeSpec]:
        return self.requirement.parentNode if self.requirement else None

    @property
    def target(self) -> Optional[NodeSpec]:
        if self.capability:
            return self.capability.parentNode
        else:
            return None

    @property
    def default_for(self) -> Optional[str]:
        return cast(RelationshipTemplate, self.toscaEntityTemplate).default_for

    def is_default_connection(self) -> bool:
        return cast(
            RelationshipTemplate, self.toscaEntityTemplate
        ).is_default_connection()

    def _resolve(self, key):
        try:
            return super()._resolve(key)
        except KeyError:
            if self.capability:
                if self.capability.parentNode.is_compatible_target(key):
                    return self.capability.parentNode
                if self.capability.is_compatible_target(key):
                    return self.capability
            raise KeyError(key)

    def get_uri(self):
        suffix = "~r~" + self.name
        return self.source.uri + suffix if self.source else suffix


class RequirementSpec:
    """
    A Requirement shares a Relationship with a Capability.
    """

    # XXX need __eq__ since this doesn't derive from EntitySpec
    def __init__(
        self, name: str, req: Dict[str, Any], parent: NodeSpec, type_tpl: dict
    ):
        self.source = self.parentNode = parent
        self.spec = parent.spec
        self.name: str = name
        self.entity_tpl: Dict[str, Any] = req  # note: merged with type definition
        self.relationship: Optional[RelationshipSpec] = None
        self.type_tpl = type_tpl
        # entity_tpl may specify:
        # capability (definition name or type name), node (template name or type name), and node_filter,
        # relationship (template name or type name or inline relationship template)
        # occurrences

    def has_relationship_template(self):
        "Was a relationship template assigned to this requirement?"
        declared_rel = self.entity_tpl.get("relationship")
        if declared_rel:
            if isinstance(declared_rel, dict):
                return True
            return not self.spec.is_type_name(declared_rel)
        return False

    def __repr__(self):
        return f"{self.__class__.__name__}('{self.name}'):{self.entity_tpl}"

    @property
    def artifacts(self) -> Dict[str, "ArtifactSpec"]:
        return self.parentNode.artifacts

    def get_uri(self):
        return self.parentNode.uri + "~q~" + self.name

    def get_interfaces(self) -> List[OperationDef]:
        return self.relationship.get_interfaces() if self.relationship else []

    def get_nodefilter_properties(self):
        # XXX should merge type_tpl with entity_tpl
        return get_nodefilters(self.type_tpl, "properties")

    def get_nodefilter_requirements(self):
        # XXX should merge type_tpl with entity_tpl
        return get_nodefilters(self.type_tpl, "requirements")


def get_nodefilter_matches(entity_tpl: dict):
    nodefilter = entity_tpl.get("node_filter")
    matches = nodefilter and nodefilter.get("match")
    if matches:
        for match in matches:
            yield match


def get_nodefilters(entity_tpl, key):
    if not isinstance(entity_tpl, dict):
        return
    nodefilter = entity_tpl.get("node_filter")
    if nodefilter and nodefilter.get(key):
        for filter in nodefilter[key]:
            name, value = next(iter(filter.items()))
            yield name, value


class CapabilitySpec(EntitySpec):
    _query_properties = EntitySpec._query_properties | frozenset(("relationships",))

    def __init__(self, parent: Optional[NodeSpec] = None, capability=None):
        if not parent:
            parent = NodeSpec()
            capability = parent.toscaEntityTemplate.get_capabilities_objects()[0]
        self.parentNode: NodeSpec = parent
        assert capability
        # capabilities.Capability isn't an EntityTemplate but duck types with it
        EntitySpec.__init__(self, capability, parent.topology)

    @property
    def parent(self):  # type:ignore[override]
        return self.parentNode

    @property
    def artifacts(self) -> Dict[str, "ArtifactSpec"]:
        return self.parentNode.artifacts

    def get_interfaces(self) -> List[OperationDef]:
        # capabilities don't have their own interfaces
        return self.parentNode.get_interfaces()

    def get_uri(self):
        # capabilities aren't standalone templates
        # this is demanagled by getTemplate()
        return self.parentNode.uri + "~c~" + self.name

    @property
    def relationships(self):
        return [r for r in self.parentNode.relationships if r.capability is self]

    def is_property_set(self, name: str) -> bool:
        properties = cast(Capability, self.toscaEntityTemplate)._properties
        return name in properties if properties else False

    @property
    def tpl(self) -> Dict[str, Any]:
        return {}  # missing from Capability

    @property
    def metadata(self) -> Dict[str, Any]:
        return {}  # missing from Capability


class _TopologyNodeSpecs(Mapping[str, "NodeSpec"]):
    """Allow navigation across topologies by mapped outer topology nodes."""

    def __init__(self, topology: "TopologySpec"):
        self.topology = topology

    def __getitem__(self, key):
        if key[:1] == ":":
            assert self.topology.spec.topology
            return self.topology.spec.topology.node_templates[key[1:]]
        # if a node is mapped to an outer node, return the outer one.
        outer = self.topology.get_outer_node_replaced_by_inner_node(key)
        if outer:
            return outer
        return self.topology.node_templates[key]

    def __iter__(self):
        for name in self.topology.node_templates:
            yield name

    def __len__(self):
        return len(self.topology.node_templates)


class _PseudoSpec(EntitySpec):
    def __init__(self, spec: ToscaSpec):
        self.spec = spec
        self.properties = CommentedMap()
        self.defaultAttributes = {}
        self.propertyDefs = {}
        self.attributeDefs = {}
        self._isReferencedBy = {}

    def get_interfaces(self) -> List[OperationDef]:
        # doesn't have any interfaces
        return []

    def is_compatible_target(self, targetStr):
        if self.name == targetStr:
            return True
        return False

    def is_compatible_type(self, typeStr):
        return self.type == typeStr

    def _get_prop(self, name):
        if name == ".type":
            return self.type
        else:
            return super()._get_prop(name)

    @property
    def base_dir(self) -> str:
        return self.spec.base_dir

    @property
    def metadata(self) -> Dict[str, Any]:
        metadata = self.tpl.get("metadata")
        if metadata is None:
            return {}
        return metadata

    def is_property_set(self, name: str) -> bool:
        return False


class TopologyInputsSpec(_PseudoSpec):
    def __init__(self, topology: "TopologySpec"):
        super().__init__(topology.spec)
        self.toscaEntityTemplate = topology.toscaEntityTemplate  # hack
        self.topology = topology
        self.name = "inputs"
        self.global_type = self.type = "~inputs"

        self.propertyDefs = {i.name: i for i in topology.topology_template.inputs}
        self.properties = CommentedMap(
            [(prop.name, prop.value) for prop in self.propertyDefs.values()]
        )

    @property
    def tpl(self) -> Dict[str, Any]:
        return self.topology.topology_template._tpl_inputs()


class TopologySpec(_PseudoSpec):
    _query_properties = _PseudoSpec._query_properties | frozenset(
        (
            "primary_provider",
            "substitute_of",
            "substitution_node",
        )
    )

    # has attributes: tosca_id, tosca_name, state, (3.4.1 Node States p.61)
    def __init__(
        self,
        topology: TopologyTemplate,
        spec: ToscaSpec,
        parent: Optional["TopologySpec"] = None,
        inputs: Optional[Dict[str, Any]] = None,
        path: Optional[str] = None,
    ):
        super().__init__(spec)
        self.topology_template = topology
        self.toscaEntityTemplate = topology  # hack
        self.spec._topology_templates[id(topology)] = self
        self.name = "root"
        self.global_type = self.type = "~topology"
        self.topology = self
        self.path = path
        self.parent_topology: Optional["TopologySpec"] = parent
        self._copied_templates = False
        self.node_templates: Dict[str, NodeSpec] = {}
        # user-declared RelationshipTemplates, source and target will be None
        self.relationship_templates: Dict[str, RelationshipSpec] = {}
        for template in topology.nodetemplates:
            if not template.type_definition:
                continue  # invalidate template
            nodeTemplate = NodeSpec(template, self)
            self.node_templates[template.name] = nodeTemplate
        for template in topology.relationship_templates.values():
            relTemplate = RelationshipSpec(template, self)
            self.relationship_templates[template.name] = relTemplate
        inputs = inputs or {}
        self.inputs: Dict[str, Any] = {
            input.name: inputs.get(input.name, input.default)
            for input in topology.inputs
        }
        self.outputs = {output.name: output.value for output in topology.outputs}
        self._default_relationships: List[RelationshipSpec] = []
        self._all = _TopologyNodeSpecs(self)
        self.add_discovered()

    def copy(self) -> "TopologySpec":
        copy = TopologySpec(
            self.topology_template.copy(),
            self.spec,
            self.parent_topology,
            path=self.path,
        )
        copy.inputs = self.inputs.copy()
        return copy

    def get_node_template(self, name: str) -> Optional[NodeSpec]:
        return self.node_templates.get(name)

    def get_node_src(self, name: str) -> Optional[dict]:
        nodespec = self.node_templates.get(name)
        if nodespec:
            return nodespec.toscaEntityTemplate.entity_tpl
        else:
            return None

    def find_type(self, name: str) -> Optional[StatefulEntityType]:
        if self.topology_template:
            return self.topology_template.find_type(name)
        else:
            return None

    def add_discovered(self):
        if not self.substitute_of:
            return
        key = self.substitute_of.nested_name + ":"
        for n, tpl in self.spec.nested_discovered.items():
            if n.startswith(key):
                self.add_template(n[len(key) :], tpl)

    @property
    def substitute_of(self) -> Optional[NodeSpec]:
        """If set, return the node template that this topology is substituting."""
        submap = self.topology_template.substitution_mappings
        if submap and submap.sub_mapped_node_template:
            assert self.parent_topology
            return self.parent_topology.get_node_template(
                submap.sub_mapped_node_template.name
            )
        return None

    @property
    def substitution_node(self) -> Optional[NodeSpec]:
        """If set, return the root node template of this topology."""
        substitution_mappings = self.topology_template.substitution_mappings
        if substitution_mappings and substitution_mappings._node_template:
            return self.get_node_template(substitution_mappings._node_template.name)
        return None

    def get_inner_node_replaced_by_outer_node(
        self, outer_node_name: str
    ) -> Optional[NodeSpec]:
        substitution_mappings = self.topology_template.substitution_mappings
        if substitution_mappings:
            inner_name = substitution_mappings._outer_nodes.get(outer_node_name)
            if inner_name:
                return self.get_node_template(inner_name)
        return None

    def get_outer_node_replaced_by_inner_node(
        self, inner_node_name: str
    ) -> Optional[NodeSpec]:
        substitution_mappings = self.topology_template.substitution_mappings
        if substitution_mappings:
            outer_node = substitution_mappings.get_outer_node(inner_node_name)
            if outer_node:
                return self.spec.node_from_template(outer_node)
        return None

    @property
    def primary_provider(self) -> Optional[RelationshipSpec]:
        return self.relationship_templates.get("primary_provider")

    def add_default_relationship(self, relSpec: RelationshipSpec):
        self._default_relationships.append(relSpec)

    @property
    def base_dir(self) -> str:
        if self.path:
            return get_base_dir(self.path)
        else:
            return self.spec.base_dir

    @property
    def all(self):
        return self._all

    def _resolve(self, key):
        try:
            return super()._resolve(key)
        except KeyError:
            nodeSpec = self.node_templates.get(key)
            if nodeSpec:
                return nodeSpec
            matches = [
                n for n in self.node_templates.values() if n.is_compatible_type(key)
            ]
            if not matches:
                raise KeyError(key)
            return matches

    @property
    def tpl(self) -> Dict[str, Any]:
        return self.topology_template.tpl

    def find_matching_templates(self, typeName) -> Iterator[NodeSpec]:
        for template in self.node_templates.values():
            if template.is_compatible_type(typeName):
                yield template
        if not self.parent_topology or not self.spec.topology:
            return
        # if nested, also check default templates on the root topology
        for template in self.spec.topology.node_templates.values():
            if template.name in self.spec.default_templates:
                if template.is_compatible_type(typeName):
                    yield template

    def get_template(self, name: str) -> Optional["EntitySpec"]:
        if "@" in name:
            # extract namespace from localname@namespace[~rest]
            local_name, sep, rest = name.partition("@")
            namespace, sep, rest = rest.partition("~")
            topology_template = self.spec.template.find_topology_by_namespace_id(
                namespace
            )
            if not topology_template:
                return None
            topology = self.spec._topology_templates.get(id(topology_template))
            if not topology:
                return None
            return topology._get_template(local_name + sep + rest)
        return self._get_template(name)

    def _get_template(self, name: str) -> Optional[EntitySpec]:
        if name == "~topology" or name == "root":
            return self
        elif "~c~" in name:
            nodeName, capability = name.split("~c~")
            nodeTemplate = self.node_templates.get(nodeName)
            if not nodeTemplate:
                return None
            return nodeTemplate.get_capability(capability)
        elif "~r~" in name:
            nodeName, requirement = name.split("~r~")
            if nodeName:
                nodeTemplate = self.node_templates.get(nodeName)
                if not nodeTemplate:
                    return None
                return nodeTemplate.get_relationship(requirement)
            else:
                return self.relationship_templates.get(name)
        elif "~q~" in name:
            nodeName, requirement = name.split("~q~")
            nodeTemplate = self.node_templates.get(nodeName)
            if not nodeTemplate:
                return None
            # note: RequirementSpec is not an EntitySpec
            return nodeTemplate.get_requirement(requirement)  # type: ignore
        elif "~a~" in name:
            nodeTemplate = None
            nodeName, artifactName = name.split("~a~")
            if nodeName:
                nodeTemplate = self.node_templates.get(nodeName)
                if not nodeTemplate:
                    return None
                artifact = nodeTemplate.artifacts.get(artifactName)
                if artifact:
                    return artifact
            # its an anonymous artifact, create inline artifact
            tpl = self.spec._get_artifact_spec_from_name(artifactName)
            # tpl is a dict or an tosca artifact
            return ArtifactSpec(tpl, nodeTemplate, topology=self)
        else:
            return self.node_templates.get(name)

    def add_template(self, name, tpl, discovered=True):
        custom_types = None
        if "custom_types" in tpl:
            custom_types = tpl.pop("custom_types")
            if custom_types:
                # XXX check for conflicts, throw error
                # add to "types" so EntityTemplate validation passes
                cast(dict, self.spec.template.tpl).setdefault("types", {}).update(
                    custom_types
                )
                self.topology_template.custom_defs.update(custom_types)

        nodeSpec = self._add_template(name, tpl)
        if discovered:
            if self.spec.discovered is None:
                self.spec.discovered = CommentedMap()
            self.spec.discovered[nodeSpec.nested_name] = tpl
        # add custom_types back for serialization later
        if custom_types:
            tpl["custom_types"] = custom_types
        return nodeSpec

    def _copy_templates(self) -> None:
        """Stop sharing this topology's templates with the imported document they came from, which the loader caches."""
        tpl = self.topology_template.tpl.copy()
        for key in ("node_templates", "relationship_templates"):
            if tpl.get(key):
                tpl[key] = tpl[key].copy()
        self.topology_template.tpl = tpl
        self._copied_templates = True

    def _add_template(self, name, tpl):
        if self.parent_topology and not self._copied_templates:
            self._copy_templates()
        type_def = self.topology_template.find_type(tpl["type"])
        if not type_def or isinstance(type_def, (NodeType, StatefulEntityType)):
            nodeTemplate = self.topology_template.add_node_template(name, tpl)
            nodeSpec = NodeSpec(nodeTemplate, self)
            self.node_templates[name] = nodeSpec
            return nodeSpec
        elif isinstance(type_def, RelationshipType):
            relationshipTemplate = self.topology_template.add_relationship_template(
                name, tpl
            )
            relationshipSpec = RelationshipSpec(relationshipTemplate, self)
            self.relationship_templates[name] = relationshipSpec
            return relationshipSpec
        else:
            raise UnfurlError(
                f"Unsupported tosca type {type_def.type} for dynamically added template."
            )


class Workflow:
    def __init__(self, workflow, topology: TopologySpec):
        self.workflow = workflow
        self.topology = topology

    def __str__(self):
        return f"Workflow({self.workflow.name})"

    def initial_steps(self):
        preceeding = set()
        for step in self.workflow.steps.values():
            preceeding.update(step.on_success + step.on_failure)
        return [
            step for step in self.workflow.steps.values() if step.name not in preceeding
        ]

    def get_step(self, stepName):
        return self.workflow.steps.get(stepName)

    def match_step_filter(self, stepName, resource):
        step = self.get_step(stepName)
        if step:
            return all(filter.evaluate(resource.attributes) for filter in step.filter)
        return None

    def match_preconditions(self, resource: "EntityInstance") -> bool:
        for precondition in self.workflow.preconditions:
            target = cast("HasInstancesInstance", resource).root.find_instance(
                precondition.target
            )
            # XXX if precondition.target_relationship
            if not target:
                # XXX target can be a group
                return False
            if not all(
                filter.evaluate(target.attributes) for filter in precondition.condition
            ):
                return False
        return True


class ArtifactSpec(EntitySpec):
    _query_properties = EntitySpec._query_properties | frozenset(
        (
            "dependencies",
            "file",
        )
    )

    buildin_fields = (
        "file",
        "repository",
        "deploy_path",
        "version",
        "checksum",
        "checksum_algorithm",
        "mime_type",
        "file_extensions",
        "permissions",
        "intent",
        "target",
        "order",
        "contents",
        "dependencies",
    )

    def __init__(
        self,
        artifact_tpl: Union[toscaparser.artifacts.Artifact, Dict[str, Any]],
        template: Optional[EntitySpec] = None,
        topology: Optional[TopologySpec] = None,
        path=None,
    ):
        # 3.6.7 Artifact definition p. 84
        self.parentNode = template
        if not topology:
            assert template
            topology = template.topology
        spec = topology.spec
        if isinstance(artifact_tpl, toscaparser.artifacts.Artifact):
            artifact = artifact_tpl
            self._inline = False
        else:
            # inline artifact
            name = self.get_name_from_artifact_spec(artifact_tpl)
            artifact_tpl.pop("name", None)  # "name" isn't a valid key
            custom_defs = (
                spec
                and spec.template.topology_template
                and spec.template.topology_template.custom_defs
                or {}
            )
            if (
                not artifact_tpl.get("type")
                and template
                and template.toscaEntityTemplate.type_definition
            ):
                required_artifacts: Dict[str, dict] = {}
                NodeTemplate.find_artifacts_on_type(
                    template.toscaEntityTemplate.type_definition,
                    {},
                    required_artifacts,
                    False,
                )
                required_type = (required_artifacts.get(name) or {}).get("type")
                if required_type:
                    artifact_tpl["type"] = required_type
            artifact = toscaparser.artifacts.Artifact(
                name, artifact_tpl, custom_defs, path
            )
            self._inline = True
        EntitySpec.__init__(self, artifact, topology)
        self.repository: Optional[toscaparser.repositories.Repository] = None
        if artifact.repository:
            if spec:
                self.repository = spec.get_repository(artifact.repository)
            if isinstance(artifact.custom_def, Namespace):
                repository_tpl = artifact.custom_def.repositories.get(
                    artifact.repository
                )
                if repository_tpl and (
                    not self.repository or self.repository.tpl != repository_tpl
                ):
                    self.repository = toscaparser.repositories.Repository(
                        artifact.repository, repository_tpl
                    )
        # map artifacts fields into properties
        for prop in self.buildin_fields:
            self.defaultAttributes[prop] = getattr(artifact, prop)

    def get_uri(self) -> str:
        if self.parentNode:
            return self.parentNode.uri + "~a~" + self.name
        else:
            return "~a~" + self.name

    @property
    def file(self) -> str:
        return self.toscaEntityTemplate.file

    @property
    def dependencies(self) -> Optional[List[Union[str, Dict[str, str]]]]:
        return self.toscaEntityTemplate.dependencies

    @property
    def base_dir(self) -> str:
        if self.toscaEntityTemplate._source:
            return get_base_dir(self.toscaEntityTemplate._source)
        else:
            return super().base_dir

    def get_path(self, resolver: Optional["ImportResolver"] = None) -> Optional[str]:
        return self.get_path_and_fragment(resolver)[0]

    def get_path_and_fragment(
        self, resolver: Optional["ImportResolver"] = None
    ) -> Tuple[Optional[str], Optional[str]]:
        if not resolver:
            assert self.spec
            resolver = self.spec.import_resolver

        assert resolver
        repository = self.toscaEntityTemplate.repository
        repositories = None
        if repository:
            if (
                isinstance(self.toscaEntityTemplate.custom_def, Namespace)
                and repository in self.toscaEntityTemplate.custom_def.repositories
            ):
                repositories = self.toscaEntityTemplate.custom_def.repositories
            elif not resolver.get_repository(
                repository, None
            ) and self.topology.get_node_template(repository):
                repository = None  # it's a virtual, reified repository
        path, fragment = resolver.resolve_to_local_path(
            self.base_dir, self.file, repository, repositories
        )
        return path, fragment

    def name_or_spec(self):
        if self._inline:
            return self.as_import_spec()
        else:
            return self.name

    def as_import_spec(self):
        return dict(file=self.file, repository=self.toscaEntityTemplate.repository)

    def as_value(self) -> Optional[ExternalValue]:
        if self.is_compatible_type("tosca.artifacts.Deployment.Image.Container.Docker"):
            artifactDef = cast(toscaparser.artifacts.Artifact, self.toscaEntityTemplate)
            assert (
                not artifactDef.checksum or artifactDef.checksum_algorithm == "sha256"
            )
            kw = dict(tag=self.properties.get("tag"), digest=artifactDef.checksum)
            if self.repository:
                kw["registry_host"] = self.repository.hostname
                if self.repository.credential:
                    kw["username"] = self.repository.credential.get("user")
                    kw["password"] = self.repository.credential.get("token")
            return ContainerImage(artifactDef.file, **kw)
        else:
            path = self.get_path()
            if path:
                if os.path.isfile(path):
                    # XXX get loader and yaml from self.spec.template.import_resolver
                    return File(path)
                else:
                    fp = FilePath(path)
                    if self.spec.import_resolver and self.spec.import_resolver.manifest:
                        file, repository = fp._rel_to(self)
                        fp._set_from_artifact(file, repository)
                    return fp
        return None


class GroupSpec(EntitySpec):
    _query_properties = EntitySpec._query_properties | frozenset(("member_groups",))

    def __init__(self, template: EntityTemplate, topology: TopologySpec):
        EntitySpec.__init__(self, template, topology)
        self.members = template.members

    # XXX getNodeTemplates() getInstances(), getChildren()

    @property
    def member_groups(self):
        return [self.spec.groups[m] for m in self.members if m in self.spec.groups]

    @property
    def policies(self) -> Iterable["PolicySpec"]:
        if not self.spec:
            return
        for p in self.spec.policies.values():
            if cast(Policy, p.toscaEntityTemplate).targets_type == "groups":
                if self.name in p.members:
                    yield p


class PolicySpec(EntitySpec):
    def __init__(self, template: Policy, topology: TopologySpec):
        EntitySpec.__init__(self, template, topology)
        self.members: Set[str] = set(template.targets or [])
