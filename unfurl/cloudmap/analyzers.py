# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Set,
    Tuple,
    cast,
)
from typing_extensions import Literal, Required, Self, TypedDict
from toscaparser.nodetemplate import NodeTemplate
from toscaparser.elements.statefulentitytype import StatefulEntityType
from toscaparser.elements.nodetype import NodeType
from toscaparser.elements.relationshiptype import RelationshipType

from . import (
    CloudMapDB,
    RepositoryAnalyzer,
    AnalyzerContext,
    Repository,
    Service,
    get_repository_url,
)
from ..graphql import (
    ResourceType,
    ResourceTypesByName,
    get_deployment_url,
    TypeName,
    Deployment,
    _add_lastjob,
)
from ..spec import NodeSpec, Ref, SafeRefContext, TopologySpec, ToscaSpec, is_function
from ..support import ContainerImage, Status
from ..tosca_plugins.cloudmap_defs import (
    Artifact,
    ArtifactMetadata,
    CloudMapView,
    CloudType,
    TypeRefStatus,
    TypeRefConstraint,
    URLAnalyzer,
    CommonMetadata,
    EntitySchema,
    Instantiation,
    TypeRefs,
    TypedUrls,
    filter_dict,
    build_oci_purl,
    TOSCA_METADATA_EXTENSION,
)
from ..to_json import (
    get_blueprint_path,
    load_service_template,
    mark_leaf_types,
    node_type_to_graphql,
)
from ..util import API_VERSION, UnfurlError, assert_not_none
from ..localenv import LocalEnv
from ..logs import getLogger
from .. import DefaultNames
from ..manifest import Manifest
from ..repo import RepoView, split_git_url
from ..yamlmanifest import YamlManifest

logger = getLogger("unfurl")

_DEPLOY_STATUS_MAP: Dict[Status, TypeRefStatus] = {
    Status.unknown: "unknown",
    Status.ok: "present",
    Status.degraded: "present",
    Status.error: "failed",
    Status.pending: "absent",
    Status.absent: "absent",
}


class ContainerBuilderAnalyzer(RepositoryAnalyzer):
    files = ("Containerfile", "Dockerfile")
    artifact_type = EntitySchema.ContainerFile

    def __init__(
        self,
        folder: str,
        file: str,
        digest: str = "",
    ) -> None:
        super().__init__(folder, file, digest)


# XXX use this
def find_images_k8s(resources: List[Dict[str, Any]]) -> List[str]:
    images: List[str] = []

    def walk(obj: Any) -> None:
        if isinstance(obj, dict):
            image = obj.get("image")
            if isinstance(image, str):
                images.append(image)
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    for resource in resources:
        walk(resource)

    return images


class UnfurlAnalyzer(RepositoryAnalyzer):
    files = (
        DefaultNames.LocalConfig,
        DefaultNames.EnsembleTemplate,
        DefaultNames.Ensemble,
        "dummy-ensemble.yaml",  # std's and unfurl-types' type library
        DefaultNames.ServiceTemplate,  # a type library: a bare service template
    )
    folders = (
        DefaultNames.ProjectDirectory,
        DefaultNames.HiddenProjectDirectory,
        DefaultNames.EnsembleDirectory,
    )
    # the environment projects load in, which only Unfurl sets
    local_env: Optional[LocalEnv] = None

    def __init__(
        self,
        folder: str,
        file: str,
        digest: str = "",
    ) -> None:
        super().__init__(folder, file, digest)
        # XXX set readonly=True after adding representers for AnsibleUnicode etc.

    def analyze(
        self, context: AnalyzerContext, repo_info: Repository, root_path: str
    ) -> Optional[Artifact]:
        logger = context.logger
        path = os.path.join(root_path, self.folder, self.file)
        logger.verbose("analyzing %s", path)
        overrides = dict(self.local_env.overrides) if self.local_env else {}
        # the repository is untrusted
        overrides["safe_mode"] = True
        localenv = LocalEnv(
            path,
            can_be_empty=True,
            parent=self.local_env,
            overrides=overrides,
        )
        artifact: Optional[Artifact] = None
        analyze: Literal["yes", "no"] = "yes" if context.do_analysis else "no"
        if localenv.manifestPath:
            self.artifact_type = self._get_artifacttype(localenv.manifestPath)
            manifest: Manifest
            if os.path.basename(localenv.manifestPath) == DefaultNames.ServiceTemplate:
                if os.path.exists(
                    os.path.join(
                        os.path.dirname(localenv.manifestPath),
                        DefaultNames.EnsembleTemplate,
                    )
                ):
                    # the blueprint's, which its ensemble-template.yaml includes
                    return None
                # not an ensemble: loaded as `unfurl export --format service_template` does
                manifest = load_service_template(localenv, safe_mode=True)
            else:
                if self.artifact_type != EntitySchema.Ensemble:
                    localenv.overrides["format"] = "blueprint"
                manifest = localenv.get_manifest(skip_validation=True, safe_mode=True)
            rel_path = str(Path(localenv.manifestPath).relative_to(Path(root_path)))
            self.folder, self.file = os.path.split(rel_path)
            spec = assert_not_none(manifest.tosca)
            if self.artifact_type == EntitySchema.CloudBlueprint:
                self.fragment = spec.fragment
            metadata = cast(dict, spec.template.tpl).get("metadata") or {}

            # Extract template metadata
            template_name = metadata.get("template_name", "")
            template_version = metadata.get("template_version", "")
            template_description = spec.template.description or ""

            # Prepare type_info and dependencies
            type_info = None
            typename = ""
            dependencies: dict[str, TypeName] = {}
            references: TypedUrls = {}
            for name, repo_view in manifest.repositories.items():
                if name not in ("spec", "self", "project", "unfurl"):
                    if repo_view.url.startswith("git-local://") or os.path.isabs(
                        repo_view.url
                    ):
                        continue
                    if (
                        repo_view.package is None
                        and manifest.tosca
                        and manifest.tosca.import_resolver
                    ):
                        manifest.tosca.import_resolver._resolve_repoview(repo_view)
                    giturl = self._add_repository_reference(repo_view, references)
                    context.analyze_url(giturl, analyze)

            node = self._get_root_node(spec)
            if node:
                types = ResourceTypesByName(
                    repo_info.package_id, spec.template.topology_template.custom_defs
                )
                type_info = self.get_type_info(
                    node.topology,
                    types,
                    assert_not_none(node.toscaEntityTemplate.type_definition),
                )
                typename = type_info.get("name", "")
                dependencies = self.find_dependencies(node, types)
                deployment_blueprints = (
                    manifest.get_deployment_blueprints()
                    if isinstance(manifest, YamlManifest)
                    else {}
                )
                dependencies.update({
                    name: tpl["cloud"]
                    for name, tpl in deployment_blueprints.items()
                    if tpl.get("cloud")
                })
                # Handle container image dependency
                image = self.find_image_dependency(node)
                if image:
                    # XXX directory.add_credentials(image)
                    image_artifact = context.add_image_artifact(image)
                    purl = image_artifact.url
                    references[("", purl)] = None

            # Include any URL fragment (e.g. "#spec/service_template") so the
            # artifact URL distinguishes sub-elements of the same file.
            artifact_url = repo_info.artifact_url(self.path)

            # Create main artifact using helper method
            artifact, _ = create_artifact_from_notable(
                artifact_pkg=artifact_url,
                artifact_type=self.artifact_type,
                name=template_name,
                version=template_version,
                description=template_description,
                thumbnail=repo_info.metadata.thumbnail_url,
                references=references,
                dependencies=TypeRefs.urls_fromdict({
                    name: TypeRefs({v: None}) for name, v in dependencies.items()
                }),
                type_info=type_info,
                ctx=context,
                digest=self.digest,
                instantiates_key=node.name if node else "",
                record_type=False,
            )

            defined: Optional[Set[str]] = None
            if node:
                root_def = assert_not_none(node.toscaEntityTemplate.type_definition)
                # a dependency is named qualified, which find_type doesn't take
                found = (
                    (types._make_typedef(name) if "@" in name else None)
                    or node.topology.find_type(name)
                    for name in dependencies.values()
                )
                # a type is this package's when its template defines it. A
                # deployment's ensemble names its blueprint's types in that
                # package's namespace but at the version it pinned, so it owns
                # none: two owners would take the record from each other on
                # every sync.
                package = _template_package(types.custom_defs)
                deployment = self.artifact_type == EntitySchema.Ensemble
                owned_defs: List[StatefulEntityType] = []
                other_defs: List[StatefulEntityType] = []
                for type_def in (root_def, *found):
                    if type_def is None:
                        continue
                    owned = _type_package(types.get_typename(type_def)) == package
                    if owned and not deployment:
                        owned_defs.append(type_def)
                    else:
                        other_defs.append(type_def)
                defined = {types.get_typename(type_def) for type_def in owned_defs}
                cloud_types = cloud_types_from_tosca(
                    node.topology,
                    types,
                    owned_defs,
                    other_defs,
                    # the artifact names each of them
                    record_all=True,
                    instantiated=[typename],
                    artifact_metadata={
                        "description": template_description,
                        "thumbnail_url": repo_info.metadata.thumbnail_url,
                    },
                    template_metadata=metadata,
                    source=artifact_url,
                    ctx=context,
                )
            elif self.artifact_type == EntitySchema.TOSCASchema:
                cloud_types, defined = self._library_cloud_types(
                    spec, repo_info, metadata, artifact_url, context
                )
            else:
                cloud_types = []
            for cloud_type in cloud_types:
                # the artifact owns what it defines; a stub for another
                # package's type has no source and falls back to its namespace
                context.add_record(
                    cloud_type, dependent="owners" if cloud_type.source else None
                )
            if defined is not None:
                _remove_undefined_types(context, artifact_url, defined)

            # Create Instantiation and Service for Ensemble artifacts
            if self.artifact_type == EntitySchema.Ensemble and typename:
                assert isinstance(manifest, YamlManifest)
                self._create_ensemble_instantiation_and_service(
                    manifest,
                    repo_info,
                    context,
                    typename,
                    artifact,
                    node.name if node else "",
                )
        else:
            self.artifact_type = EntitySchema.UnfurlProject
        return artifact

    def _add_repository_reference(
        self,
        repo_view: RepoView,
        references: TypedUrls,
    ) -> str:
        giturl = get_repository_url(repo_view.url)
        type_ref = None
        if repo_view.package:
            #  treat as a artifact
            giturl += f"#{repo_view.revision_tag}:."
            type_ref = TypeRefs().add(
                EntitySchema.Package, version=repo_view.package.revision or ""
            )
        elif repo_view.path:
            giturl += f"#{repo_view.revision}:{repo_view.path}"
        else:
            if repo_view.revision:
                giturl += f"#{repo_view.revision}"
        references[("", giturl)] = type_ref
        return giturl

    def get_type_info(
        self,
        topology: TopologySpec,
        types: ResourceTypesByName,
        entity_type: StatefulEntityType,
    ) -> ResourceType:
        dep_type_info = node_type_to_graphql(
            topology,
            entity_type,
            types,
            True,
        )

        # Fallback to minimal CloudType if type not found in custom_defs
        if not dep_type_info:
            dep_type_info = ResourceType(
                __typename="ResourceType",
                name=entity_type.global_name,
                title=entity_type.local_name,
                extends=[],
                inputsSchema={},
                requirements=[],
            )

        return dep_type_info

    def _library_cloud_types(
        self,
        spec: ToscaSpec,
        repo_info: Repository,
        metadata: Dict[str, Any],
        source: str,
        context: AnalyzerContext,
    ) -> Tuple[List[CloudType], Set[str]]:
        """The types a type library's package defines, for a template that
        only exists to export them, with ``source``, the library's artifact;
        `cloud_types_from_tosca` decides which are concrete and listed. Also
        the names of all of them."""
        topology = assert_not_none(spec.topology)
        custom_defs = assert_not_none(spec.template.topology_template).custom_defs
        types = ResourceTypesByName(repo_info.package_id, custom_defs)
        package = _template_package(custom_defs)
        package_defs: List[StatefulEntityType] = []
        for local_name in list(custom_defs):
            global_name, _ = custom_defs.get_global_name_and_prefix(local_name)
            if _type_package(global_name) != package:
                continue
            typedef = types._make_typedef(global_name)
            # connection types are relationship types, which the environment
            # check reads; data, capability and other types aren't listed
            if isinstance(typedef, (NodeType, RelationshipType)):
                package_defs.append(typedef)
        cloud_types = cloud_types_from_tosca(
            topology,
            types,
            package_defs,
            template_metadata=metadata,
            source=source,
            ctx=context,
        )
        return cloud_types, {types.get_typename(typedef) for typedef in package_defs}

    @classmethod
    def init(
        cls,
        folder: str,
        file: str,
        digest: str = "",
    ) -> Optional[UnfurlAnalyzer]:
        try:
            return UnfurlAnalyzer(folder, file, digest)
        except UnfurlError:
            logger.info("analysis failed for %s", file, exc_info=True)
            return None

    def find_dependencies(
        self, node: NodeSpec, types: ResourceTypesByName
    ) -> Dict[str, TypeName]:
        return {
            name: types.expand_typename(req.get("node"))
            for name, req in cast(
                NodeTemplate, node.toscaEntityTemplate
            ).missing_requirements.items()
        }

    def find_image_dependency(self, node: NodeSpec) -> Optional[ContainerImage]:
        # hacky, only works with ContainerServices
        container_service = node.get_relationship("container")
        if container_service and container_service.target:
            image_name = container_service.target.properties.get("container", {}).get(
                "image"
            )
            if image_name:
                if is_function(image_name):
                    # treat default like a constraint
                    # evaluate expression as a template expression and if it resolves to
                    image_name = Ref(image_name).resolve(SafeRefContext(node))
                if isinstance(image_name, str):
                    # remove any {{ }} templating
                    image = ContainerImage.make(re.sub(r"\{\{.*\}\}", "", image_name))
                    if image:
                        return image
        return None

    def _create_ensemble_instantiation_and_service(
        self,
        manifest: YamlManifest,
        repo_info: Repository,
        context: AnalyzerContext,
        typename: str,
        artifact: Artifact,
        node_name: str,
    ) -> None:
        """
        Create an Instantiation and Service for Ensemble artifacts.

        Args:
            manifest: The YamlManifest object for the ensemble
            repo_info: Repository information
            context: CloudMapView to add instantiation and service to
            artifact: The ensemble artifact
            node_name: The name of the root node the service is
        """

        # Get spec repository for source information
        spec_repo_view = manifest.repositories.get("spec")
        analyze: Literal["yes", "no"] = "yes" if context.do_analysis else "no"

        # XXX add inputs from lock section
        instantiation = Instantiation(
            url=artifact.url,
            revision=repo_info.get_current_commit(),
            inputs=artifact.references,
        )

        deploy_status = self._apply_lastjob(manifest, instantiation)
        provider = _primary_provider(manifest)
        if provider:
            # the cloud it runs in, recorded as a type's providers are
            instantiation.inputs[(IMPLEMENTATION_REQUIREMENTS_LABEL, provider)] = None

        if spec_repo_view:
            blueprint_path = get_blueprint_path(manifest)
            # Include the spec template's fragment (e.g. ``spec/service_template``)
            # so the source URL identifies the sub-element within the blueprint file
            fragment = manifest.tosca.fragment if manifest.tosca else ""
            if fragment:
                blueprint_path = blueprint_path + "#" + fragment
            instantiation.source = (
                get_repository_url(spec_repo_view.url) + f"#:{quote(blueprint_path)}"
            )
            instantiation.source_ref = spec_repo_view.revision_tag
            instantiation.source_revision = spec_repo_view.get_current_commit()

        # A Service only for a deployment with a url output: the ensemble's own
        # uri is the git url of its file, which nothing can connect to
        deployment_url = get_deployment_url(manifest, None)
        # XXX add connections
        if deployment_url:
            service = Service(
                url=deployment_url,
                type=TypeRefs(
                    types={
                        typename: (
                            TypeRefConstraint(status=deploy_status)
                            if deploy_status
                            else None
                        )
                    }
                ),
                instantiated_by={("", instantiation.url): None},
            )
            context.add_record(service, dependent="owners")
            instantiation.instantiated = {(node_name, deployment_url): None}

        context.add_record(instantiation)
        if instantiation.source and not context.get_artifact(instantiation.source):
            context.analyze_url(instantiation.source, analyze)

    def _apply_lastjob(
        self,
        manifest: YamlManifest,
        instantiation: Instantiation,
    ) -> Optional[TypeRefStatus]:
        """Set the instantiation's status/created/description from the
        ensemble's last job, reusing the GraphQL export's ``_add_lastjob``;
        return the status."""
        if not manifest.lastJob:
            instantiation.type = TypeRefs(types={EntitySchema.Ensemble: None})
            return None
        deployment = cast(Deployment, {})
        _add_lastjob(manifest.lastJob, deployment)
        deploy_status = None
        op_status = deployment.get("status")
        if op_status is not None:
            deploy_status = _DEPLOY_STATUS_MAP.get(op_status)
        instantiation.type = TypeRefs(
            types={EntitySchema.Ensemble: TypeRefConstraint(status=deploy_status)}
        )

        # Record when the deployment last ran and a summary of it.
        deploy_time = deployment.get("deployTime", "")
        if deploy_time:
            instantiation.metadata.created = deploy_time
        summary = deployment.get("summary", "")
        workflow = deployment.get("workflow", "")
        if summary or workflow:
            instantiation.metadata.description = (
                f"{workflow}: {summary}" if workflow else summary
            )
        return deploy_status

    def _get_artifacttype(self, path: str) -> str:
        if path.endswith(DefaultNames.EnsembleTemplate):
            return EntitySchema.CloudBlueprint
        elif path.endswith(("dummy-ensemble.yaml", DefaultNames.ServiceTemplate)):
            return EntitySchema.TOSCASchema
        else:
            return EntitySchema.Ensemble

    def _get_root_node(self, spec: ToscaSpec) -> Optional[NodeSpec]:
        topology = spec.template.topology_template
        assert topology
        node = topology.substitution_mappings and topology.substitution_mappings.node
        if node:
            assert spec.topology
            return spec.topology.get_node_template(node)
        return None


class RepositoryDef(TypedDict, total=False):
    url: Required[str]
    revision: str


class IncludeDirective(TypedDict):
    file: str
    repository: str


class ServiceTemplateDef(TypedDict):
    repositories: Dict[str, RepositoryDef]


class EnsembleSpecDef(TypedDict):
    service_template: ServiceTemplateDef


EnsembleDoc = TypedDict(
    "EnsembleDoc",
    {
        "apiVersion": Required[str],
        "kind": Required[str],
        "+include-blueprint": IncludeDirective,
        "spec": EnsembleSpecDef,
    },
    total=False,
)


def _repository_def(
    context: CloudMapView, repo_url: str, revision: str
) -> RepositoryDef:
    record = context.get_repository(repo_url)
    url = (record and record.git_url()) or repo_url.replace("git://", "https://", 1)
    repo_def: RepositoryDef = {"url": url}
    if revision:
        repo_def["revision"] = revision
    return repo_def


def _primary_provider(manifest: YamlManifest) -> str:
    """The type of the environment's primary provider: the cloud the ensemble
    deploys into, or "" for one with none (its default provider is
    ComputeMachines: self-hosted)."""
    topology = manifest.tosca.topology if manifest.tosca else None
    provider = topology.primary_provider if topology else None
    name = getattr(provider, "global_type", None)
    return name if isinstance(name, str) else ""


def ensemble_from_instantiation(
    instantiation: Instantiation, context: CloudMapView
) -> EnsembleDoc:
    """Build an ensemble.yaml document from an Instantiation created by
    :class:`UnfurlAnalyzer`, including the blueprint from the "spec" repository.

    Lossy: inputs, the lock section, resource state and the names of
    repositories other than "spec" are not recorded in the Instantiation.
    """
    repositories: Dict[str, RepositoryDef] = {}
    for _, input_url in instantiation.inputs:
        if not input_url.startswith("git://"):
            continue  # e.g. a container image purl
        repo_url, _, revision = split_git_url(input_url)
        base = os.path.basename(repo_url)
        if base.endswith(".git"):
            base = base[: -len(".git")]
        name = base = base or "repo"
        suffix = 1
        while name in repositories or name in ("spec", "self", "project", "unfurl"):
            suffix += 1
            name = f"{base}{suffix}"
        repositories[name] = _repository_def(context, repo_url, revision)

    doc: EnsembleDoc = {"apiVersion": API_VERSION, "kind": "Ensemble"}
    if instantiation.source:
        repo_url, blueprint_path, _ = split_git_url(instantiation.source)
        repositories["spec"] = _repository_def(
            context, repo_url, instantiation.source_ref
        )
        # +include-blueprint includes the whole file, so drop the fragment
        doc["+include-blueprint"] = {
            "file": blueprint_path.partition("#")[0],
            "repository": "spec",
        }
    doc["spec"] = {"service_template": {"repositories": repositories}}
    return doc


std_categories = {
    "compute": "Compute",
    "db": "Database",
    "kv_store": "Key-Value Store",
    "dns": "DNS",
    "mail": "Mail",
    "app": "Application",
    "volume": "Volume",
    "repository": "Repository",
}


def create_cloud_type_from_type_info(
    type_info: ResourceType, ctx: Optional[AnalyzerContext] = None
) -> Optional[CloudType]:
    """
    Create a CloudType from type_info dict unless the cloudmap already has it.

    Args:
        type_info: Dict with 'name', 'title', 'extends' keys
        ctx: Optional CloudMapView used to check for an existing type

    Returns:
        CloudType to add, None if type_info is empty or the existing type
        already holds everything it would say
    """
    type_name = type_info.get("name", "")
    if not type_name:
        return None

    metadata = CommonMetadata()
    if type_info.get("description"):
        metadata.description = type_info["description"]
    type_metadata = type_info.get("metadata")
    if type_metadata and type_metadata.get("category"):
        topic = type_metadata["category"]
        metadata.topics = [std_categories.get(topic) or topic]
    if type_info.get("title"):
        metadata.title = type_info["title"]
    if type_info.get("icon"):
        metadata.thumbnail_url = type_info["icon"]

    extensions: Dict[str, Any] = {}
    # absent means unknown, unlike [] (abstract)
    if "implementations" in type_info:
        extensions[TOSCA_METADATA_EXTENSION] = {
            "implementations": list(type_info["implementations"])
        }

    # XXX include properties schema
    # properties_schema = type_info.get("computedPropertiesSchema", {})
    # properties_schema.update(type_info.get("inputsSchema", {}))
    cloud_type = CloudType(
        name=type_name,
        kind="component",  # XXX inferred from artifact_type
        metadata=metadata,
        # properties=properties_schema,
        extends=_ancestors(type_info),
        **extensions,
    )
    return _unless_held(cloud_type, ctx)


def _remove_undefined_types(
    context: AnalyzerContext, source: str, defined: Set[str]
) -> None:
    """Delete the types whose ``source`` is ``source`` that aren't in
    ``defined``, leaving those the analyzer may not delete."""
    found = context.search("types", filter=["/source=" + json.dumps(source)])
    for cloud_type in list(found):
        if not isinstance(cloud_type, CloudType) or cloud_type.name in defined:
            continue
        try:
            context.delete_record(cloud_type)
        except UnfurlError as err:
            logger.debug("keeping type %s: %s", cloud_type.name, err)


def _unless_held(
    cloud_type: CloudType, ctx: Optional[AnalyzerContext]
) -> Optional[CloudType]:
    """``cloud_type``, or None when the cloudmap's record already holds all of it.

    Reading the record through ``ctx`` is also what keeps it from being swept.
    A record from before a field was recorded is written again to add it, and
    the analysis merges that into the stored record.
    """
    existing = ctx.get_type(cloud_type.name) if ctx is not None else None
    if existing is not None and _holds(existing.asdict(), cloud_type.asdict()):
        return None
    return cloud_type


def _holds(stored: Any, produced: Any) -> bool:
    """Whether ``stored`` already has every value in ``produced``."""
    if isinstance(produced, dict):
        return isinstance(stored, dict) and all(
            _holds(stored.get(key), value) for key, value in produced.items()
        )
    return stored == produced


def _ancestors(info: ResourceType) -> List[str]:
    """``info``'s ``extends`` without the type itself, which it lists first."""
    extends = cast(List[str], info.get("extends", []))
    if extends and extends[0] == info.get("name"):
        return extends[1:]
    return list(extends)


IMPLEMENTATION_REQUIREMENTS_LABEL = "implementation_requirements"
"""The ``dependencies`` label under which a type lists the providers (the
connection types) it needs, as TOSCA's interface requirements."""


def _type_package(type_name: str) -> str:
    """The package a qualified type name (``Local@package:module``) comes from."""
    return type_name.partition("@")[2].partition(":")[0]


def _template_package(custom_defs: Any) -> str:
    """The package the analyzed template's own types are named for.

    Not the repository record's: a mirror checked out from another host names
    its types for that host (``Baserow@gitlab.com/...`` in a repository recorded
    as ``unfurl.cloud/...``), and they are still this template's.
    """
    return str(getattr(custom_defs, "namespace_id", "") or "").partition(":")[0]


def _documentation_url(type_name: str, template: str) -> str:
    """``template`` (a ``documentation_url_template``) filled in for ``type_name``,
    as unfurl-gui's ``typeToTemplateParams`` does, or "" if the name lacks a part."""
    local, _, package_spec = type_name.partition("@")
    package_id, _, module_path = package_spec.partition(":")
    parts = package_id.split("/") if package_id else []
    params = {
        "host": parts[0] if parts else "",
        "type": local,
        "module": module_path.replace("/", "."),
        "project": parts[-1] if parts else "",
        "namespace": ".".join(parts[1:-1]),
    }
    if not all(params.values()):
        return ""
    url = re.sub(r"{(\w+)}", lambda m: params.get(m.group(1), m.group(0)), template)
    if "{" in url:
        return ""  # names a parameter only a browser page has
    # a protocol-relative template works in a page, not as data
    return "https:" + url if url.startswith("//") else url


def _catalog_cloud_type(
    info: ResourceType,
    typedef: StatefulEntityType,
    category_titles: Mapping[str, str],
    documentation_url_template: str,
    source: str,
    operations: List[str],
    instantiated: bool,
    artifact_metadata: Mapping[str, str],
) -> CloudType:
    """The full record for a type its package owns: what /cloud reads.

    ``operations`` are the ones the type implements, inherited ones included;
    they only decide ``deployable``. The exported ``implementations`` are
    those adjusted by ``mark_leaf_types``: ``create`` for a leaf built from
    its requirements alone, none for an abstract type.
    ``instantiated``: the analyzed artifact instantiates it (a blueprint's
    root type), which then takes the artifact's description and thumbnail
    (``artifact_metadata``) where the type has none of its own."""
    name = info["name"]
    fallback = artifact_metadata if instantiated else {}
    metadata = CommonMetadata()
    if info.get("title"):
        metadata.title = info["title"]
    description = info.get("description") or fallback.get("description")
    if description:
        metadata.description = description
    thumbnail = info.get("icon") or fallback.get("thumbnail_url")
    if thumbnail:
        metadata.thumbnail_url = thumbnail
    # inherited: get_value merges each ancestor's keys in, the nearest first
    category = (typedef.get_value("metadata", parent=True) or {}).get("category")
    if category:
        metadata.topics = [category_titles.get(category) or category]
    documentation_url = info.get("details_url") or (
        _documentation_url(name, documentation_url_template)
        if documentation_url_template
        else ""
    )
    if documentation_url:
        metadata.documentation_url = documentation_url
    providers = info.get("implementation_requirements") or []
    implementations = list(info.get("implementations") or [])
    extensions: Dict[str, Any] = {
        TOSCA_METADATA_EXTENSION: {
            "implementations": implementations,
            "deployable": _deployable(
                info, category, implementations, operations, instantiated
            ),
        }
    }
    return CloudType(
        name=name,
        kind="component",  # XXX inferred from artifact_type
        source=source,
        metadata=metadata,
        extends=_ancestors(info),
        dependencies=TypeRefs.urls_fromdict(
            {IMPLEMENTATION_REQUIREMENTS_LABEL: TypeRefs({p: None for p in providers})}
            if providers
            else {}
        ),
        **extensions,
    )


def _deployable(
    info: ResourceType,
    category: Optional[str],
    implementations: List[str],
    operations: List[str],
    instantiated: bool,
) -> bool:
    """Whether a user would deploy the type itself: what /cloud draws.

    It has to be creatable or connectable. An application that is creatable
    only through its requirements is what a blueprint is built from, unless a
    blueprint instantiates it -- its root type is built the same way.
    """
    if _hidden(info) or not implementations:
        return False
    return category != "app" or bool(operations) or instantiated


def _hidden(info: ResourceType) -> bool:
    """Whether a converted type stands in for another, so isn't listed: an
    alias or deprecated (its own metadata, not inherited), as /cloud treats it.
    An ``internal`` type is listed; the export only makes its templates hidden."""
    own = info.get("metadata") or {}
    return bool(own.get("alias") or own.get("deprecated"))


def _listed(info: ResourceType, typedef: StatefulEntityType) -> bool:
    """Whether a library lists a type: a visible one that is concrete, or a
    connection type, which is connected to rather than created, so has no
    operations of its own to make it concrete."""
    return not _hidden(info) and (
        bool(info.get("implementations")) or isinstance(typedef, RelationshipType)
    )


# what the owning package's analysis decides on a type's record; a person or
# another tool may add other metadata and extensions, which it leaves alone
_OWNED_METADATA = (
    "title",
    "description",
    "thumbnail_url",
    "topics",
    "documentation_url",
)


def _owned_record(
    produced: CloudType, ctx: Optional[AnalyzerContext]
) -> Optional[CloudType]:
    """The record to write for a type its package owns, or None if the
    cloudmap's already says it.

    An existing record is updated in place, from the copy the context lends:
    handing that back is a deliberate change of the stored record, so the
    owner takes over the fields it sets even where another source (a
    dependency's stub, an older analysis) wrote them first, and a value it no
    longer produces is removed. Reading it also keeps it from being swept.
    """
    lent = ctx.get_type(produced.name) if ctx is not None else None
    if lent is None:
        return produced
    before = lent.asdict()
    lent.kind = produced.kind
    lent.source = produced.source
    lent.extends = produced.extends
    lent.dependencies = produced.dependencies
    for name in _OWNED_METADATA:
        setattr(lent.metadata, name, getattr(produced.metadata, name))
    if TOSCA_METADATA_EXTENSION in produced.extensions:
        lent.extensions[TOSCA_METADATA_EXTENSION] = produced.extensions[
            TOSCA_METADATA_EXTENSION
        ]
    else:
        lent.extensions.pop(TOSCA_METADATA_EXTENSION, None)
    return None if lent.asdict() == before else lent


def cloud_types_from_tosca(
    topology: TopologySpec,
    types: ResourceTypesByName,
    package_types: Iterable[StatefulEntityType],
    other_types: Iterable[StatefulEntityType] = (),
    *,
    record_all: bool = False,
    instantiated: Iterable[str] = (),
    artifact_metadata: Optional[Mapping[str, str]] = None,
    include_bases: bool = False,
    template_metadata: Optional[Mapping[str, Any]] = None,
    source: str = "",
    ctx: Optional[AnalyzerContext] = None,
) -> List[CloudType]:
    """The cloudmap types to add for TOSCA types an analysis found.

    ``package_types`` are the types the analyzed package defines: they get the
    full record, and "concrete" is decided over all of them at once
    (``mark_leaf_types``), since a type something else in the package extends
    is abstract. A library lists only concrete, visible types and connection
    types (`_listed`); with ``record_all`` (a blueprint's root and the
    dependency types it defines, which its artifact names) every one is
    recorded, with the ``implementations`` it has. ``instantiated`` names the
    types the analyzed artifact instantiates (a blueprint's root), which are
    deployable however they are built, and take the artifact's description
    and thumbnail (``artifact_metadata``: a blueprint's template description
    and repository thumbnail) where they have none of their own.
    ``other_types`` (a
    template's dependency types, and with ``include_bases`` the package types'
    ancestors) belong to other packages, whose own analysis records them: they
    get a stub (name, title, extends) only when the cloudmap has no record.

    ``template_metadata`` is the analyzed service template's ``metadata``: its
    ``categories`` titles a category id (else ``std_categories``), and its
    ``documentation_url_template`` gives a type without a ``details_url`` its
    documentation link. ``source`` is the artifact that defines the package
    types, recorded as each one's ``source``; the stubs for ``other_types``
    have none.

    Every type kept is read through ``ctx``, which keeps its record from being
    swept; a dropped abstract type isn't, so the run's claim on it is
    retracted. The package's own types are written as `_owned_record`
    describes.
    """
    template_metadata = template_metadata or {}
    category_titles = {
        **std_categories,
        **{
            key: value["title"]
            for key, value in (template_metadata.get("categories") or {}).items()
            if isinstance(value, dict) and value.get("title")
        },
    }
    owned: Dict[str, Tuple[ResourceType, StatefulEntityType]] = {}
    for typedef in package_types:
        # not the summary: mark_leaf_types reads requirements
        info = node_type_to_graphql(topology, typedef, types, include_matches=False)
        if info:
            owned[info["name"]] = (info, typedef)
    operations = {
        name: list(info.get("implementations") or [])
        for name, (info, _) in owned.items()
    }
    mark_leaf_types(
        cast(ResourceTypesByName, {name: info for name, (info, _) in owned.items()})
    )

    roots = set(instantiated)
    produced: List[CloudType] = []
    kept = [
        (info, typedef)
        for info, typedef in owned.values()
        if record_all or _listed(info, typedef)
    ]
    for info, typedef in kept:
        cloud_type = _owned_record(
            _catalog_cloud_type(
                info,
                typedef,
                category_titles,
                template_metadata.get("documentation_url_template") or "",
                source,
                operations[info["name"]],
                info["name"] in roots,
                artifact_metadata or {},
            ),
            ctx,
        )
        if cloud_type:
            produced.append(cloud_type)

    others = list(other_types)
    if include_bases:
        for info, _ in kept:
            for base in info.get("extends", [])[1:]:
                base_def = types._make_typedef(base) if "@" in base else None
                if base_def is not None:
                    others.append(base_def)
    seen = set(owned)
    for typedef in others:
        name = types.get_typename(typedef)
        if name in seen:
            continue
        seen.add(name)
        if ctx is not None and ctx.get_type(name) is not None:
            continue  # its own package's analysis owns the record
        info = node_type_to_graphql(topology, typedef, types, True)
        if info:
            produced.append(
                CloudType(
                    name=info["name"],
                    kind="component",
                    metadata=CommonMetadata(title=info.get("title") or ""),
                    extends=_ancestors(info),
                )
            )
    return produced


def create_artifact_from_notable(
    artifact_pkg: str,
    artifact_type: str,
    name: str = "",
    version: str = "",
    description: str = "",
    thumbnail: str = "",
    contains: Optional[TypedUrls] = None,
    references: Optional[TypedUrls] = None,
    dependencies: Optional[TypedUrls] = None,
    type_info: Optional[ResourceType] = None,
    ctx: Optional[AnalyzerContext] = None,
    digest: str = "",
    instantiates_key: str = "",
    record_type: bool = True,
) -> Tuple[Artifact, Optional[CloudType]]:
    """
    Create an Artifact from notable metadata fields.

    Args:
        artifact_pkg: Package URL for the artifact
        artifact_type: Type identifier for the artifact
        name: Human-readable name (maps to metadata.title)
        version: Version string (maps to metadata.version)
        description: Description (maps to metadata.description)
        thumbnail: Icon or thumbnail URL (maps to metadata.thumbnail)
        contains: Map of artifact URLs this artifact embeds or incorporates
        references: Map of artifact IDs this artifact references (maps to references)
        dependencies: List of dependencies (maps to requires)
        type_info: Type definition dict with 'name', 'title', 'extends' (creates CloudType)
        ctx: Optional CloudMapView used to check for existing types
        digest: Digest of the artifact (e.g., "git:blob:abc123")
        record_type: False when the caller records ``type_info``'s type itself
            (through `cloud_types_from_tosca`)

    Returns:
        Tuple of (Artifact, Optional[CloudType]) - CloudType is returned if created
    """
    # Build artifact metadata
    metadata = ArtifactMetadata(
        title=name,
        version=version,
        description=description,
        thumbnail_url=thumbnail,
    )

    # Handle type field: create CloudType and add to instantiates.
    # Keyed by a caller-supplied URL/label; normalized when passed to Artifact.
    instantiates: Dict[str, Optional[TypeRefs]] = {}
    cloud_type = None
    if type_info and isinstance(type_info, dict):
        if record_type:
            cloud_type = create_cloud_type_from_type_info(type_info, ctx)
        type_name = type_info.get("name", "")
        if type_name:
            # Add to artifact's instantiates under the caller-supplied URL/label key
            instantiates[instantiates_key] = TypeRefs().add(type_name)

    # Create the artifact
    artifact = Artifact(
        url=artifact_pkg,
        type=TypeRefs().add(artifact_type, version=version),
        contains=contains or {},
        references=references or {},
        instantiates=TypeRefs.urls_fromdict(instantiates),
        dependencies=dependencies or {},
        metadata=metadata,
        digest=digest,
    )

    return artifact, cloud_type


def migrate_old_notable_format(
    db: CloudMapDB, repo: Repository, old_notable: Dict[str, dict]
) -> List[str]:
    """
    Migrate old Repository.notable dictionary format to the new
    ``Repository.contains`` TypedUrls format.

    Creates Artifact instances from old inline notable definitions and adds them
    to db.artifacts and db.types.

    Args:
        db: CloudMapDB instance to add artifacts and types to
        repo: Repository whose ``contains`` should be populated
        old_notable: Old ``notable`` dict mapping file paths to either an
            inline-artifact definition (with ``artifact_type``) or a
            ``{type, artifact}`` entry.

    Returns:
        Artifact URLs that were migrated.
    """
    migrated_artifact_ids: List[str] = []
    for file_path, notable_dict in old_notable.items():
        if "artifact_type" in notable_dict:
            # Create artifact pkg from repository URL + file path
            artifact_pkg = repo.artifact_url(file_path)

            # Create artifact using helper method
            type_info = notable_dict.pop("type", None)
            notable_name = notable_dict.pop("name", "")
            artifact, cloud_type = create_artifact_from_notable(
                artifact_pkg=artifact_pkg,
                artifact_type=notable_dict.pop("artifact_type", ""),
                name=notable_name,
                version=str(notable_dict.pop("version", "") or ""),
                description=notable_dict.pop("description", ""),
                thumbnail=notable_dict.pop("thumbnail_url", "")
                or repo.metadata.thumbnail_url,
                contains={
                    ("", build_oci_purl(ContainerImage.split(ref))): None
                    for ref in notable_dict.pop("artifacts", [])
                },
                dependencies=TypeRefs.urls_fromdict({
                    "": TypeRefs({
                        v: None for v in notable_dict.pop("dependencies", [])
                    })
                }),
                type_info=type_info,
                ctx=None,
                instantiates_key=notable_name,
            )

            # Add CloudType if created
            if cloud_type:
                db.add_record(cloud_type)

            # Add to artifacts dict
            db.artifacts[artifact_pkg] = artifact
            repo.contains[("", file_path)] = artifact.type
            migrated_artifact_ids.append(artifact_pkg)
        else:
            # `{type, artifact}` entry — key by file path, value is the type
            type_dict = notable_dict.get("type")
            repo.contains[("", file_path)] = (
                TypeRefs(types=type_dict) if type_dict else None
            )

    return migrated_artifact_ids


class GitLabPipelineAnalyzer(RepositoryAnalyzer):
    files = (".gitlab-ci.yml",)
    artifact_type = EntitySchema.GitLabPipeline


class GitHubWorkflowAnalyzer(RepositoryAnalyzer):
    folders = (".github",)
    artifact_type = EntitySchema.GitHubWorkflow

    def analyze(
        self, context: AnalyzerContext, repo_info: Repository, root_path: str
    ) -> Optional[Artifact]:
        # Emit a separate artifact and `contains` entry for each workflow file
        # in .github/workflows.
        workflows_rel = os.path.join(self.folder, "workflows")
        if workflows_rel.startswith("./"):
            workflows_rel = workflows_rel[2:]
        workflows_dir = os.path.join(root_path, workflows_rel)
        # populated even when empty so add_notables records no spurious
        # directory-level entry (self.contains overrides the default self.path).
        self.contains = {}
        if not os.path.isdir(workflows_dir):
            return None
        for entry in sorted(os.listdir(workflows_dir)):
            if not entry.endswith((".yml", ".yaml")):
                continue
            if not os.path.isfile(os.path.join(workflows_dir, entry)):
                continue
            rel_path = os.path.join(workflows_rel, entry)
            type_refs = TypeRefs({self.artifact_type: None})
            context.add_record(
                Artifact(
                    url=repo_info.artifact_url(rel_path),
                    type=TypeRefs({self.artifact_type: None}),
                ),
                dependent="owners",
            )
            self.contains[repo_info.contains_key(rel_path)] = type_refs
        # artifacts were added above via context.add_record
        return None


Analyzers = (
    UnfurlAnalyzer,
    ContainerBuilderAnalyzer,
    GitLabPipelineAnalyzer,
    GitHubWorkflowAnalyzer,
)


# ---------------------------------------------------------------------------
# URL-based analyzers
# ---------------------------------------------------------------------------


class OCIArtifactAnalyzer(URLAnalyzer):
    """Handle ``pkg:oci`` and ``pkg:docker`` URLs.

    Parses the PURL into a :class:`ContainerImage` and delegates to the
    existing :func:`unfurl.oci.create_oci_artifact` to construct the artifact
    and (optionally) an :class:`Instantiation` describing how the image was
    built. The instantiation is written to the cloudmap as a side effect.
    """

    url_schemes = ("pkg:oci", "pkg:docker")
    artifact_type = EntitySchema.OCIImage

    def __init__(self, url: str, image: ContainerImage):
        self.url = url
        self.image = image

    @classmethod
    def init_from_url(cls, url, parsed) -> Optional[Self]:
        # path is e.g. "oci/nginx@sha256:..." or "docker/library/nginx@latest"
        pkg_type, _, name_and_version = parsed.path.partition("/")
        if pkg_type not in ("oci", "docker"):
            return None
        name_part, _, version = name_and_version.partition("@")
        version = unquote(version)  # sha256%3A... → sha256:...
        query = parse_qs(parsed.query)
        is_digest = version.startswith("sha256:")
        digest = version if is_digest else None
        tag: Optional[str]
        registry_host: str
        image_name: str

        if pkg_type == "oci":
            # pkg:oci/<name>@<digest>?repository_url=<registry>/<repo>&tag=<tag>
            repository_url = query.get("repository_url", [""])[0]
            tag = query.get("tag", [None])[0]
            if not is_digest and version:
                tag = tag or version
            if repository_url:
                repo_parts = urlparse("https://" + repository_url)
                registry_host = repo_parts.hostname or ""
                image_name = repo_parts.path.lstrip("/")
            else:
                registry_host = ""
                image_name = name_part
        else:
            # pkg:docker/<namespace>/<name>@<version>?repository_url=<registry>
            registry_host = query.get("repository_url", [""])[0]
            tag = None if is_digest else (version or None)
            image_name = name_part

        image = ContainerImage(
            name=image_name,
            tag=tag,
            digest=digest,
            registry_host=registry_host or None,
        )
        return cls(url, image)

    def analyze_url(self, context: AnalyzerContext) -> Optional[Artifact]:
        return context.add_image_artifact(self.image)


class GenericPkgArtifactAnalyzer(URLAnalyzer):
    """Fallback handler for any ``pkg:`` URL not matched by a more specific analyzer."""

    url_schemes = ("pkg:",)
    artifact_type = EntitySchema.GenericPackage

    def __init__(self, artifact: Artifact):
        self.artifact = artifact

    @classmethod
    def init_from_url(cls, url, parsed) -> Optional[Self]:
        # pkg:<type>/<namespace>/<name>@<version>?<qualifiers>#<subpath>
        _pkg_type, _, name_and_version = parsed.path.partition("/")
        name_part, _, version = name_and_version.partition("@")
        version = unquote(version)
        # name_part may include namespace: "namespace/name"
        name = name_part.rpartition("/")[2]
        metadata_kwargs = {}
        if name:
            metadata_kwargs["title"] = name
        if version:
            metadata_kwargs["version"] = version
        artifact = Artifact(
            url=url,
            type=TypeRefs({cls.artifact_type: None}),
            metadata=ArtifactMetadata(**metadata_kwargs),
        )
        return cls(artifact)

    def analyze_url(self, context: AnalyzerContext) -> Optional[Artifact]:
        return self.artifact


URLAnalyzers = (
    OCIArtifactAnalyzer,
    GenericPkgArtifactAnalyzer,
)
