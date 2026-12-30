# Copyright (c) 2020 Adam Souzis
# SPDX-License-Identifier: MIT
from __future__ import absolute_import
import copy
import logging
import re
import os
import time
from base64 import b64encode, b64decode
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Tuple, Union, cast

from ansible.module_utils.parsing.convert_bool import boolean
from ..projectpaths import get_path
from ..configurator import (
    Configurator,
    TaskView,
    ConfiguratorResult,
    redact_partly_sensitive,
)
from ..planrequests import ConfigurationSpecKeywords
from ..spec import EntitySpec, RelationshipSpec
from ..support import Status, Priority, to_dns_label, find_connection
from ..runtime import (
    EntityInstance,
    NodeInstance,
    RelationshipInstance,
    CapabilityInstance,
)
from ..logs import SensitiveFilter, sensitive
from ..result import Result, serialize_value
from ..util import UnfurlError, UnfurlTaskError, wrap_sensitive_value, sensitive_dict
from ..merge import merge_dicts
from .ansible import AnsibleConfigurator
from ..yamlloader import yaml
from ..eval import Ref, RefContext, set_eval_func, map_value
from .k8s_ansible import get_api_client
from toscaparser.relationship_template import RelationshipTemplate
from kubernetes.dynamic.exceptions import NotFoundError
import subprocess
import json

if TYPE_CHECKING:
    from ..manifest import ChangeRecordRecord

logger = logging.getLogger("unfurl")


def is_insecure(value: Union[None, bool, str]) -> bool:
    """Whether the ``insecure`` setting turns off certificate checks. Text that isn't a boolean leaves them on."""
    if not value:
        return False
    try:
        return boolean(value)
    except TypeError:
        logger.warning(
            "Kubernetes certificate checks stay on: the insecure setting (KUBE_INSECURE) isn't a boolean."
        )
        return False


def _get_connection_config(
    instance: Union[RelationshipInstance, CapabilityInstance],
) -> Dict[str, Any]:
    "Given an endpoint capability or a connection relationship, return a dictionary of connection settings."
    # this will be merged into the generated ansible playbook
    # https://docs.ansible.com/ansible/latest/collections/kubernetes/core/k8s_module.html
    #  for connection settings
    # https://github.com/ansible-collections/kubernetes.core/blob/7f7008fecc9e5d16340e9b0bff510b7cde2f2cfd/plugins/connection/kubectl.py
    if not instance:
        return {}
    connection: Dict[str, Union[str, bool]] = {}
    if isinstance(instance, RelationshipInstance):
        connect: Mapping = instance.attributes
        # the parent of a relationship will be the capability it connects to
        # or root if relationship is a default connection
        if instance.parent and instance.parent is not instance.root:
            endpoint: Mapping = instance.parent.attributes
        else:
            endpoint = {}
    else:  # assume it's an endpoint capability
        endpoint = instance.attributes
        connect = {}

    # endpoint capability only
    protocol = endpoint.get("protocol")
    ip_address = endpoint.get("ip_address")
    port = endpoint.get("port")
    if ip_address:
        if port:
            connection["host"] = f"{protocol}://{ip_address}:{port}"
        else:
            connection["host"] = f"{protocol}://{ip_address}"

    # connection only:
    api_server = connect.get("api_server")
    if api_server:
        if "//" in api_server:
            connection["host"] = api_server
        else:
            connection["host"] = f"{connect['protocol']}://{api_server}"

    map1 = {
        "KUBECONFIG": "kubeconfig",
        "context": "context",
        "namespace": "namespace",
        "as": "impersonate_user",
        "as-group": "impersonate_groups",
    }
    # relationship overrides capability
    for attributes in [endpoint, connect]:
        for key, value in map1.items():
            if key in attributes:
                connection[value] = attributes[key]

        insecure = is_insecure(attributes.get("insecure"))
        if "insecure" in attributes:
            connection["validate_certs"] = not insecure

        credential = attributes.get("credential")
        if credential:
            if credential.get("token_type") in ["api_key", "password"]:
                connection[credential["token_type"]] = wrap_sensitive_value(
                    credential["token"]
                )
            if "user" in credential:
                connection["username"] = credential["user"]
            if not insecure and "keys" in credential:
                # ["ca_cert", "cert_file", "key_file"]
                connection.update(credential["keys"])

        if attributes.get("token"):
            connection["api_key"] = wrap_sensitive_value(attributes["token"])

        # K8sAnsibleMixin needs you to explicitly omit certs if you set insecure to true
        if (
            not insecure
            and "ca_cert" not in connection
            and attributes.get("cluster_ca_certificate")
        ):
            connection["ca_cert"] = attributes["cluster_ca_certificate_file"]
    return connection


CONNECTION_OPTIONS = {
    "namespace": "-n",
    "kubeconfig": "--kubeconfig",
    "context": "--context",
    "host": "--server",
    "username": "--username",
    "password": "--password",
    "client_cert": "--client-certificate",
    "client_key": "--client-key",
    "ca_cert": "--certificate-authority",
    "api_key": "--token",
    "as": "--as",
}


def _names_its_target(relationship: RelationshipSpec) -> bool:
    """Whether this default connection is for a particular cluster or type."""
    default_for = cast(
        RelationshipTemplate, relationship.toscaEntityTemplate
    ).default_for
    return bool(default_for and default_for != RelationshipSpec.ANY)


def _find_clusters_with_connection(instance: EntityInstance) -> List[str]:
    """The names of the clusters the ensemble requires that have a connection of their own."""
    relation = "unfurl.relationships.ConnectsTo.K8sCluster"
    named = [
        cast(RelationshipTemplate, rel.template.toscaEntityTemplate).default_for
        for rel in instance.apex.get_default_relationships(relation)
        if _names_its_target(cast(RelationshipSpec, rel.template))
    ]
    spec = instance.template.spec
    assert spec.topology
    return [
        node.nested_name
        for topology in [spec.topology, *spec.nested_topologies]
        for node in topology.node_templates.values()
        if node.is_compatible_type("unfurl.nodes.K8sCluster")
        and node.required
        and (
            any(
                req.relationship and req.relationship.is_compatible_type(relation)
                for req in node.requirements
            )
            or any(name == node.name or node.is_compatible_type(name) for name in named)
        )
    ]


def _is_cluster_chosen(
    config: Dict[str, Any], connection: Optional[RelationshipInstance]
) -> bool:
    """Whether the connection says which cluster to use, instead of kubectl's current context."""
    if config.get("host") or config.get("context"):
        return True
    return bool(
        config.get("kubeconfig")
        and connection
        # not from $KUBECONFIG
        and connection.template.is_property_set("KUBECONFIG")
    )


def _check_cluster_is_chosen(
    ctx: RefContext,
    config: Dict[str, Any],
    cluster: Optional[NodeInstance],
    connection: Optional[RelationshipInstance],
) -> None:
    """Raise an error or warn if kubectl's current context would decide which cluster the task uses."""
    if _is_cluster_chosen(config, connection):
        return
    instance = cast(EntityInstance, ctx.currentResource)
    if cluster and cluster.is_external_shadow():
        raise UnfurlError(
            f'cluster "{cluster.nested_name}" is imported from "{cluster.imported}", and that ensemble has no connection to it that sets a cluster,'
            f' so "{instance.nested_name}" would use kubectl\'s current context'
        )
    if cluster:
        if connection and _names_its_target(cast(RelationshipSpec, connection.template)):
            # deploying the cluster can set them, so wait if this job will do that
            instance.get_attribute_manager().add_live_read(cluster, "default_connection")
            raise UnfurlError(
                f'the connection to cluster "{cluster.nested_name}" has no settings, so "{instance.nested_name}" would use kubectl\'s current context'
            )
    else:
        clusters = _find_clusters_with_connection(instance)
        if clusters:
            raise UnfurlError(
                f'"{instance.nested_name}" isn\'t hosted on a cluster, so it would use kubectl\'s current context.'
                f" Host it on one of this ensemble's clusters ({', '.join(clusters)}) or set the context on its connection."
            )
    assert ctx.task
    ctx.task.logger.warning(
        'No Kubernetes cluster is set for "%s", using kubectl\'s current context.',
        instance.nested_name,
        extra=dict(log_once=True),
    )


def _find_cluster_connection(
    ctx: RefContext,
) -> Tuple[Optional[NodeInstance], Optional[RelationshipInstance], Dict[str, Any]]:
    """The cluster the context's instance is hosted on, the connection to use and its settings."""
    cluster = cast(
        Optional[NodeInstance],
        Ref(".hosted_on::[.type=unfurl.nodes.K8sCluster]").resolve_one(ctx),
    )
    relation = "unfurl.relationships.ConnectsTo.K8sCluster"
    if cluster:
        rel_instance = find_connection(ctx, cluster, relation)
        if (
            rel_instance
            and cluster.is_external_shadow()
            and rel_instance.parent is cluster.root
        ):
            # this ensemble's default connections are for its own clusters
            rel_instance = None
    else:
        relationships = cast(
            EntityInstance, ctx.currentResource
        ).get_default_relationships(relation)
        if relationships:
            rel_instance = relationships[0]
        else:
            rel_instance = None
    config = _get_connection_config(rel_instance) if rel_instance else {}
    return cluster, rel_instance, config


def _can_dry_run_contact_cluster(task: TaskView) -> bool:
    """Whether a cluster is set for the task's target. Warn if not, a dry run doesn't use the current context."""
    ctx = task.inputs.context
    ctx = ctx.copy(cast(EntityInstance, ctx.currentResource).owner)
    cluster, connection, config = _find_cluster_connection(ctx)
    if _is_cluster_chosen(config, connection):
        return True
    if cluster:
        # deploying the cluster can set its connection, so wait if this job will do that
        task.target.get_attribute_manager().add_live_read(cluster, "default_connection")
    task.logger.warning(
        'No Kubernetes cluster is set for "%s", so this dry run doesn\'t contact one.',
        task.target.nested_name,
        extra=dict(log_once=True),
    )
    return False


def _get_connection(ctx: RefContext, check: bool = True) -> dict:
    # get the cluster that the target resource is hosted on
    ctx = ctx.copy(cast(EntityInstance, ctx.currentResource).owner)
    cluster, rel_instance, config = _find_cluster_connection(ctx)
    empty_config = not config
    if check and ctx.task:
        _check_cluster_is_chosen(ctx, config, cluster, rel_instance)
    # check if we are in a namespace
    namespace = Ref(".hosted_on::[.type=unfurl.nodes.K8sNamespace]").resolve(ctx)
    if namespace:
        config["namespace"] = cast(NodeInstance, namespace[0]).attributes["name"]
    if ctx.task:
        if empty_config:
            ctx.task.logger.verbose(
                "Empty k8s config, falling back to current kube context (if present), searched connection %s, cluster %s, namespace %s for %s",
                rel_instance,
                cluster,
                namespace,
                ctx.currentResource,
            )
        else:
            ctx.task.logger.debug(
                "Found k8s connection: %s from connection %s, cluster %s, namespace %s for %s",
                SensitiveFilter.redact(config),  # UNFURL_RAW_LOGS skips redaction
                rel_instance,
                cluster,
                namespace,
                ctx.currentResource,
            )
    return config


set_eval_func(
    "kubernetes_current_namespace",
    lambda args, ctx: _get_connection(ctx, check=False).get("namespace"),
)


def check_helm_cluster(ctx: RefContext) -> None:
    """Apply the same rule as for kubectl, unless Helm's own settings choose the cluster."""
    if not any(
        ctx.environ.get(name) for name in ("HELM_KUBECONTEXT", "HELM_KUBEAPISERVER")
    ):
        _get_connection(ctx)


def get_kubectl_args(ctx: RefContext):
    connection = _get_connection(ctx)
    options = []
    for key, value in connection.items():
        if value and key in CONNECTION_OPTIONS:
            options.append(CONNECTION_OPTIONS[key])
            options.append(value)
    if "validate_certs" in connection and not connection["validate_certs"]:
        options.append("--insecure-skip-tls-verify")
    groups = connection.get("as-group") or []
    for group in groups:
        options.append("--as-group")
        options.append(group)
    return options


def kubectl(cmd, ctx: RefContext):
    cmd = map_value(cmd, ctx)
    args = get_kubectl_args(ctx)
    if not isinstance(cmd, list):
        cmd = cmd.split()
    full_cmd = ["kubectl"] + args + cmd
    if ctx.kw.get("execute"):
        return subprocess.run(full_cmd, capture_output=True).stdout
    else:
        return full_cmd


set_eval_func("kubectl", kubectl)


def make_pull_secret(name, hostname, username, password) -> str:
    data = dict(
        auths={
            hostname: dict(
                username=username,
                password=password,
                auth=b64encode(f"{username}:{password}".encode()).decode(),
            )
        }
    )
    return f"""
    apiVersion: v1
    kind: Secret
    metadata:
      name: {name}
    type: kubernetes.io/dockerconfigjson
    data:
      .dockerconfigjson: {b64encode(json.dumps(data).encode()).decode()}
    """


class ClusterConfigurator(Configurator):
    @staticmethod
    def _get_host(connectionConfig):
        client = get_api_client(**connectionConfig)
        url = client.configuration.host
        if url:
            return re.sub("^https?://", "", url)
        return url

    def can_run(self, task: TaskView):
        if task.configSpec.operation not in ["check", "discover"]:
            return "Configurator can't perform this operation (only supports check and discover)"
        return True

    def can_dry_run(self, task):
        return True

    def run(self, task: TaskView):
        cluster = task.target
        # the endpoint on the cluster will have connection info
        instances = cast(NodeInstance, cluster).get_capabilities("endpoint")
        if instances:
            connectionConfig = _get_connection_config(instances[0])
        else:
            connectionConfig = {}
        if not instances or not connectionConfig:
            # no endpoint, look for a default connection for this cluster
            rel_instances = cluster.get_default_relationships(
                "unfurl.relationships.ConnectsTo.K8sCluster"
            )
            if rel_instances:
                connectionConfig = _get_connection_config(rel_instances[0])
        else:
            rel_instances = []

        if cluster.attributes.get("api_server"):
            # api_server was set before, don't let it change --
            # if the connection has a different host, its pointing at a different cluster
            connectionConfig["host"] = "https://" + cluster.attributes["api_server"]

        task.logger.debug(
            "checking cluster connection %s from %s",
            SensitiveFilter.redact(connectionConfig),
            rel_instances or instances,
        )
        if task.dry_run:
            yield task.done(True, False, Status.ok)
            return
        try:
            # try connect and save the resolved host
            cluster.attributes["api_server"] = self._get_host(connectionConfig)
        except Exception:
            yield task.done(
                False,
                False,
                captureException="error while trying to establish connection to cluster",
            )
        else:
            # we aren't modifying this cluster but we do want to assert that its ok
            yield task.done(True, False, Status.ok)


class ConnectionConfigurator(ClusterConfigurator):
    def should_run(self, task):
        return Priority.critical  # abort if unable to connect to the cluster

    def run(self, task: TaskView):
        connection = task.target
        assert isinstance(connection, RelationshipInstance)
        connectionConfig = _get_connection_config(connection)
        if task.dry_run and not _is_cluster_chosen(connectionConfig, connection):
            task.logger.warning(
                'Connection "%s" doesn\'t set a Kubernetes cluster, so this dry run doesn\'t contact one.',
                connection.nested_name,
            )
            yield task.done(True, False, Status.ok)
            return
        try:
            # try connect and save the resolved host
            task.logger.debug(
                "k8s connection configuration: %s",
                SensitiveFilter.redact(connectionConfig),
            )
            connection.attributes["api_server"] = self._get_host(connectionConfig)
        except Exception:
            if task.dry_run:
                task.logger.warning(
                    "ignoring k8s connection check failure during dry run: %s",
                    SensitiveFilter.redact(connectionConfig),
                )
                yield task.done(True, False, Status.ok)
            else:
                yield task.done(
                    False,
                    False,
                    captureException="error while trying to establish connection to cluster",
                )
        else:
            # we aren't modifying this connection but we do want to assert that its ok
            yield task.done(True, False, Status.ok)


def _applied_definition(playbook: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The resource definition ``playbook`` applies, if it applies one."""
    for play in playbook:
        module = play.get("kubernetes.core.k8s")
        if module and module.get("state") == "present":
            return copy.deepcopy(dict(module["resource_definition"]))
    return None


def mark_sensitive(task, resource):
    data = resource.get("kind") == "Secret" and resource.get("data")
    if data:
        resource["data"] = {k: task.sensitive(v) for k, v in data.items()}

    obj = resource
    for key in "spec/template/spec".split("/"):
        obj = obj.get(key)
        if not obj:
            break
        if key == "spec":
            for ckey in "containers", "initContainers", "ephemeralContainers":
                containers = obj.get(ckey)
                if containers:
                    for container in containers:
                        for env in container.get("env") or []:
                            if env.get("value"):
                                env["value"] = task.sensitive(env["value"])


ClusterScoped_Kinds = [
    "APIService",
    "CertificateSigningRequest",
    "ClusterIssuer",
    "ClusterRole",
    "ClusterRoleBinding",
    "ComponentStatus",
    "CustomResourceDefinition",
    "IngressClass",
    "MutatingWebhookConfiguration",
    "Namespace",
    "Node",
    "PersistentVolume",
    "PriorityClass",
    "RuntimeClass",
    "StorageClass",
    "ValidatingAdmissionPolicy",
    "ValidatingAdmissionPolicyBinding",
    "ValidatingWebhookConfiguration",
    "VolumeSnapshotClass",
    "VolumeSnapshotContent",
]


def get_job_status(resource: Mapping[str, Any]) -> Optional[Status]:
    """The status of a Kubernetes Job, or None if ``resource`` isn't one."""
    if resource.get("kind") != "Job" or not str(
        resource.get("apiVersion")
    ).startswith("batch/"):
        return None
    for condition in (resource.get("status") or {}).get("conditions") or []:
        if condition.get("status") == "True":
            if condition.get("type") == "Complete":
                return Status.ok
            if condition.get("type") == "Failed":
                return Status.error
    # SuccessCriteriaMet and FailureTarget are set while pods are still stopping
    return Status.pending


def _has_redacted_value(definition: Mapping[str, Any]) -> bool:
    """Whether the definition has "<<REDACTED>>" in it, or a Secret's data has it encoded."""
    text = str(definition)
    encoded = b64encode(sensitive.redacted_bytes).decode()
    return sensitive.redacted_str in text or encoded in text


def _without_kompose_command(value: object) -> object:
    """Remove the annotations that depend on where Kompose ran and on its version."""
    if isinstance(value, Mapping):
        return {
            k: _without_kompose_command(v)
            for k, v in value.items()
            if k not in ("kompose.cmd", "kompose.version")
        }
    if isinstance(value, list):
        return [_without_kompose_command(item) for item in value]
    return value


class ResourceConfigurator(AnsibleConfigurator):
    exclude_from_digest = AnsibleConfigurator.exclude_from_digest + (
        "dryrun_resource",  # only affects dry runs
    )

    def _redacts(self, task: TaskView, key: str) -> bool:
        return key == f"{task.target.nested_key}::definition"

    def check_digest(self, task: TaskView, changeset: "ChangeRecordRecord") -> bool:
        recorded = changeset.digestKeys.split(",")
        if "env_digest" not in recorded and task.inputs.get("env_digest"):
            return True  # it was added after the last deploy
        return super().check_digest(task, changeset)

    def _redact_partly_sensitive(
        self, task: TaskView, key: str, value: Result
    ) -> Optional[object]:
        """Compare the rest of the target's definition when part of it is sensitive."""
        if not self._redacts(task, key):
            return None
        redacted = redact_partly_sensitive(value)
        return None if redacted is None else _without_kompose_command(redacted)

    @classmethod
    def set_config_spec_args(
        cls, kw: ConfigurationSpecKeywords, template: EntitySpec
    ) -> ConfigurationSpecKeywords:
        artifact = template.find_or_create_artifact("kubernetes.core", predefined=True)
        if artifact:
            kw["dependencies"].append(artifact)
        return kw

    def get_generator(self, task: TaskView):
        if task.dry_run:
            return self.dry_run(task)
        else:
            return self.run(task)

    def _dry_run_read(self, task: TaskView):
        """Look up the resource, or use the "dryrun_resource" input. Warn if it can't be found, don't fail."""
        # what a check finds decides if the resource is created, so don't simulate that
        discovering = task.configSpec.operation == "discover"
        simulated = discovering and task.inputs.get_copy("dryrun_resource")
        if simulated:
            resource = merge_dicts(self.get_definition(task)[0], simulated)
            mark_sensitive(task, resource)
            task.target.attributes["apiResource"] = resource
            yield task.done(True, False, Status.ok)
            return
        if task.inputs.get("playbook"):
            reason = 'it has a "playbook" input, which might change something'
        elif not _can_dry_run_contact_cluster(task):
            reason = "no cluster is set for it"
        else:
            error_count = len(task._errors)
            (result,) = self.run(task)
            if result.success and result.status not in (Status.absent, Status.error):
                yield result
                return
            del task._errors[error_count:]
            reason = "it wasn't found or the cluster couldn't be reached"
        task.logger.warning('This dry run continues without "%s": %s.', task.target.nested_name, reason)
        # as if it was discovered, like the resources a dry run would create
        yield task.done(True, False, Status.ok if discovering else None)

    def dry_run(self, task: TaskView):
        if task.configSpec.operation in ["check", "discover"]:
            yield from self._dry_run_read(task)
            return
        playbook = self.find_playbook(task)
        task.logger.info(
            "dry run: generating playbook:\n%s", serialize_value(playbook, redact=True)
        )
        resource = _applied_definition(playbook)
        if resource:
            # in place of what a real run reads back, which others can depend on
            simulated = task.inputs.get_copy("dryrun_resource")
            if simulated:
                resource = merge_dicts(resource, simulated)
            mark_sensitive(task, resource)
            task.target.attributes["apiResource"] = resource
        yield task.done(True)

    def make_secret(self, data: Dict[str, Any], type: str = "Opaque") -> Dict[str, Any]:
        return dict(
            type=type,
            apiVersion="v1",
            kind="Secret",
            data=sensitive_dict({
                k: b64encode(str(v).encode()).decode()
                for k, v in data.items()
                if v is not None
            }),
        )

    def should_run(self, task: TaskView) -> Union[bool, Priority]:
        target = task.target
        if (
            target.local_status == Status.absent
            and "definition" in target.attributes
            and not target.attributes["definition"]
        ):
            return False  # it was deleted and what generated its definition doesn't anymore
        return super().should_run(task)

    def get_definition(self, task: TaskView) -> List[Dict[str, Any]]:
        if task.target.template.is_compatible_type("unfurl.nodes.K8sNamespace"):
            return [dict(apiVersion="v1", kind="Namespace")]

        secret = task.target.template.is_compatible_type(
            "unfurl.nodes.K8sSecretResource"
        )
        # "data" has a default, so it can't replace a definition
        if (
            secret
            and not task.target.attributes.get("definition")
            and isinstance(task.target.attributes.get("data"), Mapping)
        ):
            return [
                self.make_secret(
                    task.target.attributes["data"], task.target.attributes["type"]
                )
            ]

        # get copy so subsequent modifications don't affect the definition
        if "definition" in task.target.attributes:
            definition = task.target.attributes.get_copy("definition") or {}
        elif "src" in task.target.attributes:
            src = task.target.attributes["src"]
            if not os.path.isabs(src):
                src = get_path(task.inputs.context, src, "src")
            with open(src) as f:
                definition = f.read()
        else:
            definition = task.target.attributes.get_copy("apiResource") or {}

        if not definition and secret and task.configSpec.operation == "discover":
            name = task.target.attributes.get("name") or to_dns_label(
                task.target.name
            )
            return [dict(apiVersion="v1", kind="Secret", metadata=dict(name=name))]

        if isinstance(definition, str):
            definition = list(yaml.load_all(definition))
        elif isinstance(definition, dict):
            return [definition]
        return definition

    def update_metadata(self, definition: Dict[str, Any], task: TaskView, namespace):
        "Add name and namespace to metadata if missing from metadata."
        md = definition.setdefault("metadata", {})
        name = task.target.attributes.get("name") or to_dns_label(
            task.target.name
        )
        if "name" in md and md["name"] != name:
            name = task.target.attributes["name"] = md["name"]
        elif task.configSpec.operation != "discover" or task.target.template.is_property_set("name"):
            md["name"] = name

        if (
            namespace
            and "namespace" not in md
            and definition["kind"] not in ClusterScoped_Kinds
        ):
            if namespace:
                md["namespace"] = namespace
            else:
                task.logger.warning(f"No kubernetes namespace set for {name}.")
        # else: error if namespace mismatch?

    def _make_check(self, connectionConfig, definition, extra_configuration):
        "Make a k8s_info play for checking the existence of a resource."
        moduleSpec = connectionConfig.copy()
        moduleSpec["kind"] = definition.get("kind", "")
        if "name" in definition["metadata"]:
            moduleSpec["name"] = definition["metadata"]["name"]
        if moduleSpec["kind"] in ClusterScoped_Kinds:
            moduleSpec.pop("namespace", None)
        elif "namespace" in definition["metadata"]:
            moduleSpec["namespace"] = definition["metadata"]["namespace"]
        if extra_configuration:
            moduleSpec.update(extra_configuration)
        return [{"kubernetes.core.k8s_info": moduleSpec}]

    def _find_host(self, task: TaskView):  # override
        if task.configSpec.operation_host:  # explicitly set
            return super()._find_host(task)
        return None, None  # use local connection, don't search for hosts

    def find_playbook(self, task: TaskView):
        # this is called by AnsibleConfigurator.get_playbook()
        definitions = self.get_definition(task)
        if task.target.template.is_compatible_type("unfurl.nodes.K8sJobResource") and [
            definition.get("kind") for definition in definitions if definition
        ] != ["Job"]:
            raise UnfurlTaskError(
                task, f'the definition of "{task.target.name}" must be one Kubernetes Job'
            )
        playbook = []
        for definition in definitions:
            if definition:
                playbook.extend(self._find_playbook(definition, task))
        if not playbook:
            raise UnfurlTaskError(task, "no Kubernetes resource definitions found")
        return playbook

    def _find_playbook(self, definition, task: TaskView):
        kind = definition.get("kind")
        if not kind:
            raise UnfurlTaskError(
                task, 'invalid Kubernetes resource definition, "kind" is missing'
            )
        # read so that it's recorded: a change to a definition's sensitive values isn't detected
        task.inputs.get("env_digest")
        if kind == "Secret" and "data" in definition:
            definition["data"] = wrap_sensitive_value(definition["data"])

        # a dry run only contacts the cluster to read, see _dry_run_read()
        connectionConfig = _get_connection(task.inputs.context, check=not task.dry_run)
        if task.dry_run:
            _can_dry_run_contact_cluster(task)
        self.update_metadata(definition, task, connectionConfig.get("namespace"))
        extra_configuration = task.inputs.get("configuration")
        extra_playbook = task.inputs.get("playbook")

        if task.configSpec.operation in ["check", "discover"]:
            labels = definition["metadata"].get("labels")
            if task.configSpec.operation == "discover" and labels:
                selectors = [f"{key} = {value}" for key, value in labels.items()]
                if not extra_configuration:
                    extra_configuration = dict(label_selectors=selectors)
                else:
                    extra_configuration.setdefault("label_selectors", []).extend(
                        selectors
                    )
            playbook = self._make_check(connectionConfig, definition, extra_configuration)
            if extra_playbook:
                playbook[0].update(extra_playbook)
            return playbook

        delete = task.configSpec.operation in ["Standard.delete", "delete"]
        if not delete and _has_redacted_value(definition):
            raise UnfurlTaskError(
                task,
                f'can\'t apply "{task.target.name}": its definition has "{sensitive.redacted_str}" in place of a sensitive value, '
                "which was saved without a vault password or loaded without decrypting it. "
                "If another task sets the definition, run that task in the same job.",
            )
        state = "absent" if delete else "present"
        moduleSpec = dict(state=state, **connectionConfig)
        moduleSpec["resource_definition"] = definition

        if extra_configuration:
            moduleSpec.update(extra_configuration)

        playbook = [{"kubernetes.core.k8s": moduleSpec}]
        if extra_playbook:
            playbook[0].update(extra_playbook)
        if definition and (
            task.target.created is None
            and task.target.status in [Status.pending, Status.unknown]
        ):
            # we don't want delete resources that already exist (especially namespaces!)
            # so the first time we try to create the resource check if it exists first,
            # that way we know whether to mark resources as created by us or not
            task.logger.trace(
                "adding k8s resource existence check for %s", task.target.name
            )
            # don't pass the same extra_configuration to make_check
            return self._make_check(connectionConfig, definition, None) + playbook
        else:
            return playbook

    def _wait_for_job(
        self, task: TaskView, job: Dict[str, Any], configuration: Mapping[str, Any]
    ) -> Dict[str, Any]:
        """Return the Job as last read, once it finishes, is deleted or the wait times out."""
        connection = {**_get_connection(task.inputs.context), **configuration}
        timeout = float(configuration.get("wait_timeout") or 120)
        sleep = float(configuration.get("wait_sleep") or 5)
        name, namespace = job["metadata"]["name"], job["metadata"]["namespace"]
        deadline = time.monotonic() + timeout
        while get_job_status(job) == Status.pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(sleep, remaining))
            try:
                api = get_api_client(**connection).resources.get(
                    api_version=job["apiVersion"], kind="Job"
                )
                job = api.get(name=name, namespace=namespace).to_dict()
            except NotFoundError:
                task.logger.warning("Job %s was deleted while waiting for it", name)
                break
            except Exception as err:  # the Job is still running, so keep trying
                task.logger.warning("Couldn't read Job %s: %s", name, type(err).__name__)
        return job

    def _process_applied_job(
        self, task: TaskView, result: ConfiguratorResult, job: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Set the result's status from a Job that was just applied, waiting for it if requested."""
        configuration = task.inputs.get_copy("configuration") or {}
        wait = configuration.get("wait") and not configuration.get("wait_condition")
        if wait:
            job = self._wait_for_job(task, job, configuration)
        result.status = get_job_status(job)
        name = job["metadata"]["name"]
        if result.status == Status.error:
            result.success = False
            UnfurlTaskError(
                task, f"Job {name} failed. Delete it or rename it to run it again."
            )
        elif result.status == Status.pending and wait:
            # fail the task because a successful one would set the status to ok
            result.status = Status.unknown
            result.success = False
            UnfurlTaskError(task, f"Job {name} didn't finish while waiting for it.")
        if task.target.created is None:
            # only set automatically if the status is ok or error
            assert task.job
            task.target.created = task.job.changeId
        return job

    def process_result(
        self, task: TaskView, result: ConfiguratorResult
    ) -> ConfiguratorResult:
        # overrides super().process_result
        # this is only called if the ansible playbook succeeded
        assert isinstance(result.result, dict)
        resource_result = result.result.get("result")
        resources = result.result.get("resources")
        if resources:  # this is set when we have a k8s_info playbook task
            resource = resources[0]
            task.logger.verbose("found existing k8s resource for %s", task.target.name)
            if task.target.created is None:
                # already existed so set this as not created by us
                task.target.created = False
        else:
            resource = resource_result
        reading = task.configSpec.operation in ["check", "discover"]
        if reading and not resource and task.target.attributes.get("run_once"):
            saved = task.target.attributes.get("apiResource")
            if saved and get_job_status(saved) == Status.ok:
                # don't report it as missing: deploying would run it again
                task.logger.verbose("Job %s finished and was deleted", task.target.name)
                result.status = Status.ok
                return result
        if (
            resource_result
            and not reading
            and task.configSpec.operation not in ["Standard.delete", "delete"]
            and get_job_status(resource_result)
        ):
            # resources has the Job as it was before it was applied
            resource = self._process_applied_job(task, result, resource_result)
        task.target.attributes["apiResource"] = resource
        if resource:
            # for now, mark all env values sensitive
            # XXX only mark env values that were marked sensitive in the definition
            mark_sensitive(task, resource)
            job_status = get_job_status(resource)
            if reading and job_status:
                result.status = job_status
            elif reading:
                states = dict(
                    Active=Status.ok,
                    Terminating=Status.absent,
                    Pending=Status.pending,
                    Running=Status.ok,
                    Succeeded=Status.absent,
                    Failed=Status.error,
                    Unknown=Status.unknown,
                )
                if "phase" in resource.get("status", {}):
                    status = resource["status"].get("phase", "Unknown")
                    result.status = states.get(status, Status.unknown)
                else:
                    result.status = Status.ok
                    if task.target.template.is_compatible_type(
                        "unfurl.nodes.K8sSecretResource"
                    ) and isinstance(resource.get("data"), dict):

                        def decode(v):
                            try:
                                return b64decode(v).decode()
                            except UnicodeError:
                                return v  # keep binary data encoded

                        task.target.attributes["data"] = sensitive_dict({
                            k: decode(v) for k, v in resource["data"].items()
                        })
                        task.target.attributes["type"] = resource.get("type")

        elif result.status is None:  # don't change if status already set to error
            result.status = Status.absent
        return result

    def get_result_keys(self, task, results):
        # save first time even if it hasn't changed
        return ["resources", "result", "duration"]  # also "method", "diff", invocation
