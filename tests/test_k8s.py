from base64 import b64decode
import io
import logging
import os
import os.path
import re
import sys
import unittest
import warnings
import itertools
import json
import subprocess
from shutil import which
import pytest
import time
import yaml
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from unittest.mock import Mock

from unfurl.configurator import Configurator, TaskView
from unfurl.yamlloader import load_yaml, make_vault_lib_ex, yaml as unfurl_yaml
from unfurl.job import Job, JobOptions, Runner, create_job
from unfurl.localenv import LocalEnv
from unfurl.logs import add_log_file, is_sensitive
from unfurl.runtime import CapabilityInstance, NodeInstance, Status
from unfurl.yamlmanifest import YamlManifest
import ansible.template
from unfurl.configurators.k8s import (
    ResourceConfigurator,
    _get_connection,
    _get_connection_config,
    get_kubectl_args,
)
from unfurl.configurators import kompose
from unfurl.configurators.kompose import render_compose
from unfurl.planrequests import create_instance_from_spec, create_task_request
from unfurl.result import serialize_value
from unfurl.util import UnfurlError, UnfurlTaskError

from .utils import lifecycle, Step, init_project, run_job_cmd
from click.testing import CliRunner

if not sys.warnoptions:
    # Ansible generates tons of ResourceWarnings
    warnings.simplefilter("ignore", ResourceWarning)

TEST_NS = "octest"
# XXX add test with invalid namespace name
KOMPOSE_NS = "octest-kompose"
# fyi: on failure you may need to:
# kubectl delete namespace octest
# kubectl delete namespace octest-kompose

if "k8s" in os.getenv("UNFURL_TEST_SKIP", ""):
    pytest.skip("UNFURL_TEST_SKIP set", allow_module_level=True)

class TestK8s(unittest.TestCase):
    def test_k8s_config(self):
        os.environ["TEST_SECRET"] = "a secret"
        manifest = YamlManifest(MANIFEST1)
        job = Runner(manifest).run(JobOptions(add=True, startTime=1))
        assert not job.unexpectedAbort
        assert job.status == Status.ok, job.summary()
        # print(job.summary())
        # print(job.out.getvalue())

        # verify secret contents isn't saved in config
        assert "a secret" not in job.out.getvalue()
        assert "YSBzZWNyZXQ" not in job.out.getvalue()  # base64 of "a secret"
        # print (job.out.getvalue())
        assert "<<REDACTED>>" in job.out.getvalue()
        assert not job.unexpectedAbort
        assert job.status == Status.ok, job.summary()
        results = job.json_summary()
        assert results["job"] == {
            "id": "A01110000000",
            "status": "ok",
            "total": 3,
            "ok": 3,
            "error": 0,
            "unknown": 0,
            "skipped": 0,
            "changed": 3,
        }

        manifest = YamlManifest(job.out.getvalue())
        job2 = Runner(manifest).run(JobOptions(workflow="undeploy", startTime=2))
        results = job2.json_summary()
        assert not job2.unexpectedAbort
        assert job2.status == Status.ok, job2.summary()
        assert results == {
            "job": {
                "id": "A01120000000",
                "status": "ok",
                "total": 2,
                "ok": 2,
                "error": 0,
                "unknown": 0,
                "skipped": 0,
                "changed": 2,
            },
            "outputs": {},
            "tasks": [
                {
                    "status": "ok",
                    "target": "testSecret",
                    "operation": "delete",
                    "template": "testSecret",
                    "type": "unfurl.nodes.K8sSecretResource",
                    "targetStatus": "absent",
                    "targetState": "deleted",
                    "changed": True,
                    "configurator": "unfurl.configurators.k8s.ResourceConfigurator",
                    "priority": "required",
                    "reason": "undeploy",
                },
                {
                    "status": "ok",
                    "target": "k8sNamespace",
                    "operation": "delete",
                    "template": "k8sNamespace",
                    "type": "unfurl.nodes.K8sNamespace",
                    "targetStatus": "absent",
                    "targetState": "deleted",
                    "changed": True,
                    "configurator": "unfurl.configurators.k8s.ResourceConfigurator",
                    "priority": "required",
                    "reason": "undeploy",
                },
            ],
        }
        assert len(results["tasks"]) == 2, results

def test_namespace_on_connection():
    manifest = YamlManifest(NO_CLUSTER)
    job = Runner(manifest).run(JobOptions(workflow="check"))
    assert not job.unexpectedAbort
    assert job.status == Status.ok, job.summary()
    config_map_instance = manifest.rootResource.find_instance("a_config_map")
    assert config_map_instance and config_map_instance.attributes["namespace"] == TEST_NS
    assert config_map_instance.query(dict(eval={"is_function_defined": "kubernetes_current_namespace"}))
    assert TEST_NS == config_map_instance.query(dict(eval=dict(kubernetes_current_namespace=None)))

def test_a_dry_run_sets_the_resource_it_would_apply():
    manifest = YamlManifest(
        NO_CLUSTER
        + """
          interfaces:
            Standard:
              inputs:
                dryrun_resource:
                  status:
                    phase: Simulated
"""
    )
    job = Runner(manifest).run(JobOptions(dryrun=True))
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    instance = manifest.rootResource.find_instance("a_config_map")
    assert instance
    resource = instance.attributes["apiResource"]
    assert resource["kind"] == "ConfigMap" and resource["data"] == {"key": "3"}
    assert resource["status"] == {"phase": "Simulated"}


DEFINITION_FROM_THE_APP = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: tosca_plugins/k8s.yaml
    node_types:
      App:
        derived_from: tosca.nodes.Root
        properties:
          service: {type: map}
    topology_template:
      substitution_mappings:
        node: app
      relationship_templates:
        k8sConnection:
          default_for: ANY
          type: unfurl.relationships.ConnectsTo.K8sCluster
          properties:
            context: no-such-context
            namespace: octest-ns
      node_templates:
        app:
          type: App
          requirements:
            - dependency: a_service
          properties:
            service:
              apiVersion: v1
              kind: Service
              spec: {ports: [{name: http, port: 80}]}
        a_service:
          type: unfurl.nodes.K8sResource
          properties:
            definition: "{{ ROOT.app.service }}"
"""


@pytest.mark.skipif(
    not hasattr(ansible.template, "_check_known_types"),
    reason="only ansible-core 2.16.20 checks a template's result types",
)
@pytest.mark.parametrize(
    "properties, name, data",
    [
        ({"definition": {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "given"}, "data": {"a": "Yg=="}}}, "given", {"a": "Yg=="}),
        ({"data": {"a": "b"}}, "app", {"a": "Yg=="}),
    ],
)
def test_a_secret_from_a_definition_or_data(
    monkeypatch: pytest.MonkeyPatch, properties: dict, name: str, data: dict
) -> None:
    applied = []
    make_playbook = ResourceConfigurator.find_playbook

    def find_playbook(self: ResourceConfigurator, task: TaskView) -> list:
        playbook = make_playbook(self, task)
        applied.append(playbook[-1]["kubernetes.core.k8s"]["resource_definition"])
        return playbook

    monkeypatch.setattr(ResourceConfigurator, "find_playbook", find_playbook)
    manifest = START + f"""
      node_templates:
        app:
          type: unfurl.nodes.K8sSecretResource
          properties: {json.dumps(properties)}
"""
    job = Runner(YamlManifest(manifest)).run(JobOptions(dryrun=True, skip_save=True))
    assert job.status == Status.ok, job.summary()
    assert applied[-1]["metadata"]["name"] == name
    assert dict(applied[-1]["data"]) == data


def test_a_definition_from_a_template_doesnt_warn(monkeypatch: pytest.MonkeyPatch) -> None:
    # Display.warning shows a message once per process, so collect every call
    warnings: List[str] = []
    monkeypatch.setattr(ansible.template.display, "warning", warnings.append)
    manifest = YamlManifest(DEFINITION_FROM_THE_APP)
    job = Runner(manifest).run(JobOptions(dryrun=True))
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    instance = manifest.rootResource.find_instance("a_service")
    assert instance
    assert instance.attributes["apiResource"]["spec"] == {"ports": [{"name": "http", "port": 80}]}
    assert warnings == []


CLUSTER_CHOICE_START = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: tosca_plugins/k8s.yaml
    topology_template:
      relationship_templates:
        fallback:
          type: unfurl.relationships.ConnectsTo.K8sCluster
          default_for: %s
      node_templates:
        a_config_map:
          type: unfurl.nodes.K8sRawResource
          %s
          properties:
            definition:
              apiVersion: v1
              kind: ConfigMap
              data:
                key: "3"
"""

CONNECTED_CLUSTER = """
        connected:
          type: unfurl.nodes.K8sCluster
          %s
          requirements:
            - default_connection:
                relationship:
                  type: unfurl.relationships.ConnectsTo.K8sCluster
                  default_for: SELF
                  %s
"""

PLAIN_CLUSTER = """
        plain:
          type: unfurl.nodes.K8sCluster
"""

ON_CONNECTED = "requirements: [{host: connected}]"
ON_PLAIN = "requirements: [{host: plain}]"
DISCOVER = "directives: [discover]"
CONTEXT = "properties: {context: a-context}"


@pytest.mark.parametrize("kubeconfig", ["", "/from/the/environment"])
@pytest.mark.parametrize(
    "default_for, hosted, clusters, refused, warned",
    [
        # not hosted on a cluster:
        ("other", "", CONNECTED_CLUSTER % ("", CONTEXT), "isn't hosted on a cluster", False),
        ("other", "", CONNECTED_CLUSTER % ("directives: [default]", CONTEXT), "", True),
        ("plain", "", PLAIN_CLUSTER, "isn't hosted on a cluster", False),
        ("other", "", PLAIN_CLUSTER, "", True),
        ("ANY", "", PLAIN_CLUSTER, "", True),
        ("other", "", "", "", True),
        # hosted on a cluster:
        ("other", ON_CONNECTED, CONNECTED_CLUSTER % (DISCOVER, CONTEXT), "", False),
        ("other", ON_CONNECTED, CONNECTED_CLUSTER % (DISCOVER, ""), "has no settings", False),
        ("other", ON_CONNECTED, CONNECTED_CLUSTER % (DISCOVER, "properties: {KUBECONFIG: /its/own}"), "", False),
        ("other", ON_PLAIN, PLAIN_CLUSTER + "          directives: [discover]\n", "", True),
        ("ANY", ON_PLAIN, PLAIN_CLUSTER + "          directives: [discover]\n", "", True),
    ],
)
def test_which_cluster_is_used(
    kubeconfig: str,
    default_for: str,
    hosted: str,
    clusters: str,
    refused: str,
    warned: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)  # the dry run writes a "planned" folder
    for name in ("KUBECONFIG", "KUBE_CONFIG_PATH", "KUBE_CTX"):
        monkeypatch.delenv(name, raising=False)
    if kubeconfig:
        # its current context isn't the ensemble's choice
        monkeypatch.setenv("KUBECONFIG", kubeconfig)
    ensemble = CLUSTER_CHOICE_START % (default_for, hosted) + clusters
    manifest = YamlManifest(ensemble)
    job = create_job(manifest, JobOptions(skip_save=True, skip_local_install=True))
    # its host first
    for name in sorted(manifest.tosca.topology.node_templates, key=lambda n: n == "a_config_map"):
        if not manifest.rootResource.find_instance(name):
            create_instance_from_spec(manifest, manifest.rootResource, name, dict(template=name))
    target = manifest.rootResource.find_instance("a_config_map")
    request = create_task_request(job.jobOptions, "Standard.configure", target, "test")
    assert request
    task = job.create_task(request.configSpec, target)
    task.target.root.set_attribute_manager(task._attributeManager)
    if refused:
        with pytest.raises(UnfurlError, match=refused):
            get_kubectl_args(task.inputs.context)
    else:
        get_kubectl_args(task.inputs.context)
    assert ("using kubectl's current context." in caplog.text) is warned

    # a dry run doesn't need a cluster, and doesn't use the current context
    caplog.clear()
    job = Runner(YamlManifest(ensemble)).run(JobOptions(dryrun=True, skip_save=True))
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    assert job.status == Status.ok, job.summary()
    assert ("so this dry run doesn't contact one." in caplog.text) is bool(refused or warned)
    assert "using kubectl's current context." not in caplog.text


LOOKUP = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: tosca_plugins/k8s.yaml
    topology_template:
      node_templates:
        a_node:
          type: unfurl.nodes.K8sRawResource
          directives: [discover]
          requirements: [{host: cluster}]
          properties:
            definition: {apiVersion: v1, kind: Node, metadata: {labels: {role: a-role}}}
          interfaces:
            Install:
              operations:
                discover:
                  implementation: {className: unfurl.configurators.k8s.ResourceConfigurator}
                  inputs: %s
        reads_it:
          type: tosca:Root
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Template
                  inputs:
                    dryrun: {read: {eval: "::a_node::apiResource::metadata::name"}}
                    done: {status: ok}
        cluster:
          type: unfurl.nodes.K8sCluster
          directives: [discover]
          requirements:
            - default_connection:
                relationship:
                  type: unfurl.relationships.ConnectsTo.K8sCluster
                  default_for: SELF
                  %s
"""
FOUND_NODE = dict(apiVersion="v1", kind="Node", metadata=dict(name="found"))


@pytest.mark.parametrize(
    "inputs,connection,lookup,contacted,name,warning",
    [
        ("{}", CONTEXT, "found", True, "found", ""),
        ("{}", CONTEXT, "missing", True, None, "wasn't found"),
        ("{}", CONTEXT, "failed", True, None, "couldn't be reached"),
        # never kubectl's current context
        ("{}", "", "found", False, None, "no cluster is set"),
        ("{dryrun_resource: {metadata: {name: simulated}}}", "", "found", False, "simulated", ""),
        ("{dryrun_resource: {metadata: {name: simulated}}}", CONTEXT, "found", False, "simulated", ""),
        ("{playbook: {register: x}}", CONTEXT, "found", False, None, "might change something"),
    ],
)
def test_a_dry_run_looks_up_resources(
    inputs: str,
    connection: str,
    lookup: str,
    contacted: bool,
    name: str,
    warning: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)
    for variable in ("KUBECONFIG", "KUBE_CONFIG_PATH", "KUBE_CTX"):
        monkeypatch.delenv(variable, raising=False)
    ran = []

    def run(self, task: TaskView):
        ran.append(task.target.name)
        if lookup == "found":
            task.target.attributes["apiResource"] = FOUND_NODE
        elif lookup == "failed":
            UnfurlTaskError(task, "connection refused")
        statuses = dict(found=Status.ok, missing=Status.absent, failed=None)
        yield task.done(lookup != "failed", False, statuses[lookup])

    monkeypatch.setattr(ResourceConfigurator, "run", run)
    manifest = YamlManifest(LOOKUP % (inputs, connection))
    job = Runner(manifest).run(JobOptions(dryrun=True, skip_save=True))
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    assert ran == (["a_node"] if contacted else [])
    node = job.rootResource.find_instance("a_node")
    assert node and node.local_status != Status.error, job.summary()
    resource = node.attributes.get("apiResource")
    assert (resource and resource["metadata"].get("name")) == name
    assert "using kubectl's current context" not in caplog.text
    if warning:
        assert 'This dry run continues without "a_node"' in caplog.text
        assert warning in caplog.text
    else:
        assert "This dry run continues without" not in caplog.text
    # what depends on it runs too
    assert job.status == Status.ok, job.summary()
    assert node.local_status == Status.ok
    (reader,) = [t for t in job.workDone.values() if t.target.name == "reads_it"]
    assert reader.local_status == Status.ok
    assert reader.rendered == dict(read=name)


# the cluster's address is an attribute its configure operation sets
CREATED_CLUSTER = """
        created:
          type: unfurl.nodes.K8sCluster
          requirements:
            - default_connection:
                relationship:
                  type: unfurl.relationships.ConnectsTo.K8sCluster
                  default_for: SELF
                  properties:
                    api_server:
                      eval: .source::api_server
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Template
                  inputs:
                    dryrun: ok
                    done:
                      status: ok
                    resultTemplate:
                      attributes:
                        api_server: https://127.0.0.1:1
"""


def test_a_resource_waits_for_the_address_of_its_new_cluster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in ("KUBECONFIG", "KUBE_CONFIG_PATH", "KUBE_CTX"):
        monkeypatch.delenv(name, raising=False)
    manifest = YamlManifest(
        CLUSTER_CHOICE_START % ("other", "requirements: [{host: created}]")
        + CREATED_CLUSTER
    )
    job = Runner(manifest).run(JobOptions(dryrun=True, skip_save=True))
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    assert job.status == Status.ok, job.summary()
    assert [task.target.name for task in job.workDone.values()] == [
        "created",
        "a_config_map",
    ]
    assert "127.0.0.1:1" in caplog.text
    assert "kubectl's current context" not in caplog.text


class SetsConnectionConfigurator(Configurator):
    """Deploys a cluster and sets the settings of its connection, as std's clusters do."""

    def can_dry_run(self, task: TaskView) -> bool:
        return True

    def run(self, task: TaskView):
        assert isinstance(task.target, NodeInstance)
        if not task.inputs.get("fail"):
            if task.inputs.get("context"):
                (connection,) = task.target.get_requirements("default_connection")
                connection.attributes["context"] = task.inputs["context"]
            yield task.done(True, True, status=Status.ok)
        else:
            yield task.done(False, False, status=Status.error)


DEPLOYED_CLUSTER = """
        created:
          type: unfurl.nodes.K8sCluster
          requirements:
            - default_connection:
                relationship:
                  type: unfurl.relationships.ConnectsTo.K8sCluster
                  default_for: SELF
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: SetsConnection
                  inputs: %s
"""


@pytest.mark.parametrize(
    "inputs,ran,error",
    [
        ("{context: a-context}", ["created", "a_config_map"], ""),
        ("{context: ''}", ["created", "a_config_map"], ""),
        ("{fail: true}", ["created", "a_config_map"], "Never ran"),
    ],
)
def test_a_resource_waits_for_the_connection_of_its_new_cluster(
    inputs: str,
    ran: List[str],
    error: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in ("KUBECONFIG", "KUBE_CONFIG_PATH", "KUBE_CTX"):
        monkeypatch.delenv(name, raising=False)
    ensemble = (
        CLUSTER_CHOICE_START % ("other", "requirements: [{host: created}]")
        + DEPLOYED_CLUSTER % inputs
    )
    plan = Runner(YamlManifest(ensemble)).static_plan(JobOptions(dryrun=True, skip_save=True))
    ready, not_ready, errors = plan.render()
    assert not errors
    assert [req.target.name for req in not_ready] == ["a_config_map"]

    job = Runner(YamlManifest(ensemble)).run(JobOptions(dryrun=True, skip_save=True))
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    assert [task.target.name for task in job.workDone.values()] == ran
    assert job.status == (Status.error if error else Status.ok), job.summary()
    assert error in caplog.text
    assert "using kubectl's current context." not in caplog.text


class RenewsConnectionConfigurator(Configurator):
    def run(self, task: TaskView):
        assert isinstance(task.target, NodeInstance)
        (connection,) = task.target.get_requirements("default_connection")
        connection.attributes["context"] = task.inputs["context"]
        yield task.done(True, True)


class RendersWithConnectionConfigurator(Configurator):
    def render(self, task: TaskView):
        task.inputs.get("changed")
        return dict(
            context=_get_connection(task.inputs.context).get("context"),
            command=task.inputs["command"],
        )

    def run(self, task: TaskView):
        task.target.attributes["rendered_with"] = task.rendered
        yield task.done(True, True)


RENEWED_CONNECTION = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: tosca_plugins/k8s.yaml
    topology_template:
      node_templates:
        cluster:
          type: unfurl.nodes.K8sCluster
          requirements:
            - default_connection:
                relationship:
                  type: unfurl.relationships.ConnectsTo.K8sCluster
                  default_for: SELF
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: RenewsConnection
                  inputs:
                    context: {get_env: TEST_CONTEXT}
        a_config_map:
          type: unfurl.nodes.K8sRawResource
          requirements:
            - host: cluster
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: RendersWithConnection
                  inputs:
                    command: {eval: {kubectl: [get, pods]}}
                    %s
"""


@pytest.mark.parametrize("own_change", ["changed: {get_env: TEST_CONTEXT}", ""])
def test_a_resource_renders_with_the_connection_its_cluster_renewed(
    own_change: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in ("KUBECONFIG", "KUBE_CONFIG_PATH", "KUBE_CTX"):
        monkeypatch.delenv(name, raising=False)
    ensemble = RENEWED_CONNECTION % own_change
    for context in ("old-context", "new-context"):
        monkeypatch.setenv("TEST_CONTEXT", context)
        job = Runner(YamlManifest(ensemble)).run(JobOptions(startTime=1))
        assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
        assert job.status == Status.ok, job.summary()
        assert [task.target.name for task in job.workDone.values()] == [
            "cluster",
            "a_config_map",
        ]
        instance = job.rootResource.find_instance("a_config_map")
        assert instance
        rendered = instance.attributes["rendered_with"]
        assert rendered["context"] == context
        command = list(rendered["command"])
        assert command[command.index("--context") + 1] == context
        ensemble = job.out.getvalue()


EXTERNAL_CLUSTER = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: tosca_plugins/k8s.yaml
    topology_template:
      node_templates:
        runner_test_cluster:
          type: unfurl.nodes.K8sCluster
          %s
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Template
                  inputs:
                    done: {status: ok}
                    resultTemplate:
                      attributes:
                        api_server: 127.0.0.1:1
"""

ITS_CONNECTION = """requirements:
            - default_connection:
                relationship:
                  type: unfurl.relationships.ConnectsTo.K8sCluster
                  default_for: SELF
                  properties: {context: staging-context}"""

# the host relationship has an operation so its status is saved
IMPORTS_THE_CLUSTER = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
environment:
  external:
    staging:
      manifest:
        file: staging/ensemble.yaml
      instance: runner_test_cluster
spec:
  service_template:
    imports:
      - repository: unfurl
        file: tosca_plugins/k8s.yaml
    relationship_types:
      ConfiguredHost:
        derived_from: tosca.relationships.HostedOn
        interfaces:
          Configure:
            operations:
              post_configure_source:
                implementation: Template
                inputs:
                  dryrun: ok
                  done: {status: ok}
    topology_template:
      relationship_templates:
        its_own:
          type: unfurl.relationships.ConnectsTo.K8sCluster
          default_for: %s
          properties: {context: its-own-context}
      node_templates:
        runner_test_cluster:
          type: unfurl.nodes.K8sCluster
          directives: [select]
        runner_ns:
          type: unfurl.nodes.K8sNamespace
          requirements:
            - host:
                node: runner_test_cluster
                relationship: ConfiguredHost
"""


def _import_a_deployed_cluster(
    connection: str, importers_connection: str
) -> Dict[str, bytes]:
    """Deploy the external ensemble and write the one that imports its cluster; return the external ensemble's files."""
    os.mkdir("staging")
    with open("staging/ensemble.yaml", "w") as f:
        f.write(EXTERNAL_CLUSTER % connection)
    job = Runner(LocalEnv("staging/ensemble.yaml", homePath="").get_manifest()).run(
        JobOptions(startTime=1)
    )
    assert job.status == Status.ok, job.summary()
    # PyYAML's YAML 1.1 would write a hash like 292e2317 unquoted, which Unfurl reads as a float
    with open("staging/ensemble.yaml") as f:
        deployed = load_yaml(unfurl_yaml, f)
    # a capability status the importer mustn't copy
    deployed["status"]["instances"]["runner_test_cluster"]["capabilities"] = dict(
        endpoint=dict(
            template="runner_test_cluster~c~endpoint", readyState=dict(local="degraded")
        )
    )
    with open("staging/ensemble.yaml", "w") as f:
        unfurl_yaml.dump(deployed, f)
    with open("ensemble.yaml", "w") as f:
        f.write(IMPORTS_THE_CLUSTER % importers_connection)
    return _read_dir("staging")


def _read_dir(path: str) -> Dict[str, bytes]:
    return {p: open(p, "rb").read() for p in map(str, Path(path).rglob("*")) if os.path.isfile(p)}


def _deploy_the_namespace() -> Job:
    job = Runner(LocalEnv("ensemble.yaml", homePath="").get_manifest()).run(
        JobOptions(dryrun=True, skip_save="never", skip_local_install=True, startTime=2)
    )
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    assert job.status == Status.ok, job.summary()
    return job


def _kubectl_args(job: Job, target: NodeInstance) -> List[str]:
    """Render with the checks a real run does (a dry run skips them)."""
    request = create_task_request(job.jobOptions, "Standard.configure", target, "test")
    assert request
    task = job.create_task(request.configSpec, target)
    task.target.root.set_attribute_manager(task._attributeManager)
    return get_kubectl_args(task.inputs.context)


# the importer's own connection, for any cluster, isn't used for the imported one
@pytest.mark.parametrize("importers_connection", ["other", "ANY"])
def test_a_namespace_on_an_imported_cluster_uses_the_external_ensembles_connection(
    importers_connection: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in ("KUBECONFIG", "KUBE_CONFIG_PATH", "KUBE_CTX"):
        monkeypatch.delenv(name, raising=False)
    staging = _import_a_deployed_cluster(ITS_CONNECTION, importers_connection)
    job = _deploy_the_namespace()
    assert [(t.target.name, t.configSpec.operation) for t in job.workDone.values()] == [
        ("runner_ns", "configure"),
        ("host", "post_configure_source"),
    ]
    root = job.rootResource
    namespace = root.find_instance("runner_ns")
    cluster = root.find_instance("runner_test_cluster")
    assert isinstance(namespace, NodeInstance) and isinstance(cluster, NodeInstance)
    assert cluster.is_external_shadow()
    assert namespace.hosted_on == [cluster]
    assert isinstance(cluster.shadow, NodeInstance)
    assert not any(c._relationships for c in cluster.shadow.capabilities)
    assert _kubectl_args(job, namespace) == ["--context", "staging-context"]
    assert "using kubectl's current context." not in caplog.text

    assert _read_dir("staging") == staging
    with open("ensemble.yaml") as f:
        saved = yaml.safe_load(f)["status"]["instances"]
    assert "capabilities" not in saved["runner_test_cluster"]
    (host,) = saved["runner_test_cluster"]["instances"]["runner_ns"]["requirements"]
    assert host["host"]["readyState"]["local"] == "ok"

    manifest = LocalEnv("ensemble.yaml", homePath="").get_manifest()
    namespace = manifest.rootResource.find_instance("runner_ns")
    cluster = manifest.rootResource.find_instance("runner_test_cluster")
    assert isinstance(namespace, NodeInstance) and isinstance(cluster, NodeInstance)
    (relationship,) = namespace.requirements
    assert relationship.target is cluster and relationship.status == Status.ok
    assert relationship.root is manifest.rootResource
    assert isinstance(cluster.shadow, NodeInstance)
    assert cluster.shadow.capabilities
    assert not any(c._relationships for c in cluster.shadow.capabilities)

    # from the saved status
    job = _deploy_the_namespace()
    namespace = job.rootResource.find_instance("runner_ns")
    cluster = job.rootResource.find_instance("runner_test_cluster")
    assert isinstance(namespace, NodeInstance) and isinstance(cluster, NodeInstance)
    assert namespace.hosted_on == [cluster]
    assert [r.target for r in namespace.requirements] == [cluster]
    assert _kubectl_args(job, namespace) == ["--context", "staging-context"]
    assert _read_dir("staging") == staging


@pytest.mark.parametrize("importers_connection", ["other", "ANY"])
def test_an_imported_cluster_needs_the_external_ensembles_connection(
    importers_connection: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in ("KUBECONFIG", "KUBE_CONFIG_PATH", "KUBE_CTX"):
        monkeypatch.delenv(name, raising=False)
    _import_a_deployed_cluster("", importers_connection)
    job = _deploy_the_namespace()
    namespace = job.rootResource.find_instance("runner_ns")
    assert isinstance(namespace, NodeInstance)
    with pytest.raises(
        UnfurlError,
        match='cluster "runner_test_cluster" is imported from "staging:runner_test_cluster"',
    ):
        _kubectl_args(job, namespace)
    assert "using kubectl's current context." not in caplog.text


HELM_CHOICE_ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: configurators/templates/helm.yaml
    topology_template:
      node_templates:
        a_release:
          type: unfurl.nodes.HelmRelease
          %s
          properties:
            chart: a-chart
            release_name: a-release
            record_resources: false
"""

HELM_CLUSTERS = """
        first:
          type: unfurl.nodes.K8sCluster
          directives: [discover]
          requirements:
            - default_connection:
                relationship:
                  type: unfurl.relationships.ConnectsTo.K8sCluster
                  default_for: SELF
                  properties: {context: first-context}
        second:
          type: unfurl.nodes.K8sCluster
          directives: [discover]
          requirements:
            - default_connection:
                relationship:
                  type: unfurl.relationships.ConnectsTo.K8sCluster
                  default_for: SELF
                  properties: {context: second-context}
        first_namespace:
          type: unfurl.nodes.K8sNamespace
          directives: [discover]
          requirements: [{host: first}]
          properties: {name: first-ns}
        second_namespace:
          type: unfurl.nodes.K8sNamespace
          directives: [discover]
          requirements: [{host: second}]
          properties: {name: second-ns}
"""


@pytest.mark.parametrize(
    "hosted, clusters, environ, refused, context",
    [
        ("", "", {}, False, ""),
        ("", HELM_CLUSTERS, {}, True, ""),
        ("", HELM_CLUSTERS, {"HELM_KUBECONTEXT": "chosen"}, False, "chosen"),
        ("requirements: [{host: first_namespace}]", HELM_CLUSTERS, {}, False, "first-context"),
        ("requirements: [{host: second_namespace}]", HELM_CLUSTERS, {}, False, "second-context"),
    ],
)
def test_which_cluster_helm_uses(
    hosted: str,
    clusters: str,
    environ: Dict[str, str],
    refused: bool,
    context: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in ("KUBECONFIG", "KUBE_CONFIG_PATH", "KUBE_CTX", "HELM_KUBECONTEXT", "HELM_KUBEAPISERVER"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    manifest = YamlManifest(HELM_CHOICE_ENSEMBLE % hosted + clusters)
    job = create_job(manifest, JobOptions(skip_save=True, skip_local_install=True))
    for name in ("first", "second", "first_namespace", "second_namespace", "a_release"):
        if clusters or name == "a_release":
            release = create_instance_from_spec(
                manifest, manifest.rootResource, name, dict(template=name)
            )
    request = create_task_request(
        job.jobOptions, "Standard.configure", release, "test"
    )
    assert request
    task = job.create_task(request.configSpec, release)
    if refused:
        with pytest.raises(UnfurlError, match="isn't hosted on a cluster"):
            task.get_environment(False)
    else:
        assert task.get_environment(False).get("HELM_KUBECONTEXT", "") == context
    warned = "using kubectl's current context" in caplog.text
    assert warned is (not refused and not context)


INSECURE_ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: configurators/templates/helm.yaml
    topology_template:
      node_templates:
        cluster:
          type: unfurl.nodes.K8sCluster
          directives: [discover]
          requirements:
            - default_connection:
                relationship:
                  type: unfurl.relationships.ConnectsTo.K8sCluster
                  default_for: SELF
                  properties: {context: a-context%s}
        a_namespace:
          type: unfurl.nodes.K8sNamespace
          directives: [discover]
          requirements: [{host: cluster}]
          properties: {name: a-namespace}
        a_config_map:
          type: unfurl.nodes.K8sRawResource
          requirements: [{host: cluster}]
          properties:
            definition: {apiVersion: v1, kind: ConfigMap}
        a_release:
          type: unfurl.nodes.HelmRelease
          requirements: [{host: a_namespace}]
          properties: {chart: a-chart, release_name: a-release, record_resources: false}
"""


@pytest.mark.parametrize(
    "variable, setting, insecure, warned",
    [
        (None, "", False, False),
        ("", "", False, False),
        ("false", "", False, False),
        ("False", "", False, False),
        ("0", "", False, False),
        ("no", "", False, False),
        ("enabled", "", False, True),
        ("true", "", True, False),
        ("True", "", True, False),
        ("1", "", True, False),
        ("y", "", True, False),
        ("true", ", insecure: false", False, False),
        (None, ", insecure: true", True, False),
    ],
)
def test_what_turns_off_certificate_checks(
    variable: Optional[str],
    setting: str,
    insecure: bool,
    warned: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("KUBE_INSECURE", raising=False)
    if variable is not None:
        monkeypatch.setenv("KUBE_INSECURE", variable)
    manifest = YamlManifest(INSECURE_ENSEMBLE % setting)
    job = create_job(manifest, JobOptions(skip_save=True, skip_local_install=True))
    tasks = {}
    for name in ("cluster", "a_namespace", "a_config_map", "a_release"):
        target = create_instance_from_spec(manifest, manifest.rootResource, name, dict(template=name))
        request = create_task_request(job.jobOptions, "Standard.configure", target, "test")
        if request:
            tasks[name] = job.create_task(request.configSpec, target)

    task = tasks["a_config_map"]
    task.target.root.set_attribute_manager(task._attributeManager)
    assert ("--insecure-skip-tls-verify" in get_kubectl_args(task.inputs.context)) is insecure
    assert ("certificate checks stay on" in caplog.text) is warned

    caplog.clear()
    task = tasks["a_release"]
    task.target.root.set_attribute_manager(task._attributeManager)
    task.set_envvars()
    try:
        command = str(task.inputs["command"])
    finally:
        task.restore_envvars()
    assert "a-release" in command
    assert ("--kube-insecure-skip-tls-verify" in command) is insecure
    assert ("certificate checks stay on" in caplog.text) is warned


# a release at the top level and one in a nested topology whose namespace is the outer one
NESTED_HELM_ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: configurators/templates/helm.yaml
      - file: nested.yaml
    topology_template:
      node_templates:
        cluster:
          type: unfurl.nodes.K8sCluster
          directives: [discover]
          requirements:
            - default_connection:
                relationship:
                  type: unfurl.relationships.ConnectsTo.K8sCluster
                  default_for: SELF
                  properties: {api_server: "https://staging.example", token: dummy, context: "", name: ""}
        ns:
          type: unfurl.nodes.K8sNamespace
          requirements: [{host: cluster}]
          properties: {name: outer-ns}
        top_release:
          type: unfurl.nodes.HelmRelease
          requirements: [{host: ns}]
          properties: {chart: c, release_name: top}
        nested1:
          type: Nested
          directives: [substitute]
          requirements: [{ns_placeholder: ns}]
"""

NESTED_HELM_IMPORT = """
imports:
  - repository: unfurl
    file: configurators/templates/helm.yaml
node_types:
  Nested:
    derived_from: tosca.nodes.Root
    requirements:
      - ns_placeholder: {node: unfurl.nodes.K8sNamespace, relationship: tosca.relationships.HostedOn}
topology_template:
  substitution_mappings:
    node: nested
  node_templates:
    nested:
      type: Nested
      requirements:
        - ns_placeholder: ns_placeholder
        - dependency: inner_release
    ns_placeholder:
      type: unfurl.nodes.K8sNamespace
      directives: [default]
    inner_release:
      type: unfurl.nodes.HelmRelease
      requirements: [{host: ns_placeholder}]
      properties: {chart: c, release_name: inner}
"""

STUB_HELM = """#!/bin/sh
echo "$3 server=$HELM_KUBEAPISERVER token=$HELM_KUBETOKEN" >> "$STUB_DIR/calls"
cat <<JSON
{"info": {"status": "deployed"}, "manifest": "---\\napiVersion: v1\\nkind: ServiceAccount\\nmetadata:\\n  name: sa-$3\\n  namespace: outer-ns\\n"}
JSON
"""


def test_a_nested_helm_release_records_its_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "helm").write_text(STUB_HELM)
    (bin_dir / "helm").chmod(0o755)
    for name in list(os.environ):
        if name.startswith(("HELM_", "KUBE")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("STUB_DIR", str(tmp_path))
    # or asdf's helm would come first
    monkeypatch.setenv("ASDF_DATA_DIR", str(tmp_path / "asdf"))
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    (tmp_path / "nested.yaml").write_text(NESTED_HELM_IMPORT)
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(NESTED_HELM_ENSEMBLE)

    def check(manifest: YamlManifest) -> None:
        assert manifest.rootResource
        for name in ("ServiceAccount-outer-ns-sa-top", "nested1:ServiceAccount-outer-ns-sa-inner"):
            resource = manifest.rootResource.find_instance(name)
            assert resource, name
            assert [host.name for host in resource.hosted_on] == ["ns", "cluster"], name

    manifest = LocalEnv(str(ensemble), homePath="").get_manifest()
    job = Runner(manifest).run(JobOptions(dryrun=True, skip_local_install=True, startTime=1))
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    assert job.status == Status.ok, job.summary()
    # both got the cluster's settings
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls == [
        f"{release} server=https://staging.example token=dummy" for release in ("top", "inner")
    ]
    check(manifest)
    # the next job loads what was recorded
    ensemble.write_text(job.out.getvalue())
    check(LocalEnv(str(ensemble), homePath="").get_manifest())


def test_endpoint_token_is_sensitive() -> None:
    endpoint = Mock(spec=CapabilityInstance, attributes=dict(token="dummy-k8s-token"))
    assert is_sensitive(_get_connection_config(endpoint)["api_key"])


def test_connection_token_is_not_logged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("UNFURL_RAW_LOGS", "1")  # check the redaction at the call sites
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(
        NO_CLUSTER.replace(
            f"namespace: {TEST_NS}\n",
            f"namespace: {TEST_NS}\n            api_server: https://127.0.0.1:1\n"
            "            token: dummy-k8s-token\n",
            1,
        )
    )
    logfile = tmp_path / "job.log"
    root_handlers = list(logging.getLogger().handlers)
    add_log_file(str(logfile))
    try:
        with caplog.at_level(logging.DEBUG):
            job = Runner(YamlManifest(path=str(ensemble))).run(JobOptions(dryrun=True))
    finally:
        for handler in logging.getLogger().handlers[:]:
            if handler not in root_handlers:
                logging.getLogger().removeHandler(handler)
                handler.close()
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    log = logfile.read_text()
    assert "Found k8s connection" in log and "dry run: generating playbook" in log
    assert "dummy-k8s-token" not in log
    assert "dummy-k8s-token" not in caplog.text
    captured = capfd.readouterr()
    assert "dummy-k8s-token" not in captured.out + captured.err
    playbooks = list(tmp_path.rglob("playbook.yml"))
    assert playbooks
    for playbook in playbooks:
        assert "dummy-k8s-token" in playbook.read_text()
        assert playbook.stat().st_mode & 0o777 == 0o600


def _get_resources(task):
    # verify resource start (and test get_kubectl_args)
    args = get_kubectl_args(task.inputs.context)
    assert "-n" in args, args
    assert "--insecure-skip-tls-verify" not in args
    cmd = ["kubectl"] + args + "get all -o json".split()
    output = subprocess.run(cmd, capture_output=True).stdout
    return json.loads(output)

def _get_pod_logs(task, name):
    # verify resource start (and test get_kubectl_args)
    args = get_kubectl_args(task.inputs.context)
    cmd = ["kubectl"] + args + ["logs", name, "--tail", "15"]
    proc = subprocess.run(cmd, capture_output=True)
    return proc.stdout, proc.stderr

def _pod_log_test(logs):
    return logs and b"FOO=bar" in logs


STEPS = (
    Step("deploy", Status.ok, changed=-1),  # check that some changes were made
    Step("check", Status.ok, changed=None),
    Step("deploy", Status.ok, changed=0),
    Step("undeploy", Status.absent, changed=-1),
)

@pytest.mark.skipif(
    "k8s" in os.getenv("UNFURL_TEST_SKIP", ""), reason="UNFURL_TEST_SKIP for k8s set"
)
# skip if we don't have kompose installed but require CI to have it
@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
def test_kompose():
    instance_name = "DockerService1"
    manifest = YamlManifest(KOMPOSE_MANIFEST)
    for i, job in enumerate(lifecycle(manifest, STEPS)):
        assert job.status == Status.ok, job.workflow
        task = None
        for task in job.get_operational_dependencies():
            if task.target.name == instance_name:
                break
        else:
            continue

        task.target.root.attributeManager = task._attributeManager
        resources = _get_resources(task)["items"]
        if STEPS[i].workflow == 'undeploy':
            assert not resources, resources
        elif i == 0:
            assert STEPS[i].workflow == 'deploy'
            assert len(resources) == 4, json.dumps(resources, indent=2)
            for resource in resources:
                if resource["kind"] == "Pod":
                    assert resource["spec"]["containers"][0]["livenessProbe"]["tcpSocket"]["port"] == 8001
                    pod_name = resource["metadata"]["name"]
                    logs, stderr = _get_pod_logs(task, pod_name)
                    count = 0
                    while not _pod_log_test(logs):
                        time.sleep(5)
                        logs, stderr = _get_pod_logs(task, pod_name)
                        if count > 5:
                            assert False, f"timeout trying waiting read logs for {pod_name}, got: {logs} {stderr}"
                        count += 1


START = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: tosca_plugins/k8s.yaml
    
    topology_template:
      relationship_templates:
        k8sConnection:
          # if a template defines node or capability it will be used
          # as the default relationship when connecting to that node
          default_for: ANY
          # target: k8sCluster
          type: unfurl.relationships.ConnectsTo.K8sCluster
          properties:
            context: {get_env: [UNFURL_TEST_KUBECONTEXT]}
            KUBECONFIG: {get_env: UNFURL_TEST_KUBECONFIG}
"""

NO_CLUSTER = START + f"""
            namespace: {TEST_NS}

      node_templates:
        a_config_map:
          type: unfurl.nodes.K8sResource
          properties:
            definition:
              apiVersion: v1
              kind: ConfigMap
              data:
                key: "3"
"""


BASE = START + """
      node_templates:
        k8sCluster:
          type: unfurl.nodes.K8sCluster
          directives:
            - discover

        k8sNamespace:
         type: unfurl.nodes.K8sNamespace
         requirements:
           - host: k8sCluster
         properties:
           name: %s
"""

SECRET = """\
        testSecret:
          # add metadata, type: Opaque
          # base64 values and omit data from status
          type: unfurl.nodes.K8sSecretResource
          requirements:
            - host: k8sNamespace
          properties:
              name: test-secret
              data:
                uri: "{{ lookup('env', 'TEST_SECRET') }}"

"""

MANIFEST1 = BASE % TEST_NS + SECRET

KOMPOSE = """\
        DockerService1:
          type: tosca:Root
          properties:
            container:
              image: busybox
              command:
                - bin/sh
                - -c
                - while true; do env; sleep 5; done
              ports:
                - 8001:8001
              environment:
                FOO: bar
              labels:
                kompose.volume.size: 10Mi
                kompose.volume.type: emptyDir
              volumes:
                - a_volume:/a_path
            ingress_annotations:
                kubernetes.io/ingress.class: nginx
                kubernetes.io/ingress.provider: nginx
                cert-manager.io/issuer: issuer
          requirements:
            - host: k8sNamespace
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Kompose
                  inputs:
                    container:
                      eval: .::container
                    annotations:
                      foo.com.mymetadata: "true"
                    labels:
                      # port and healthcheck will be added if missing
                      kompose.service.healthcheck.liveness.tcp_port: null
"""

KOMPOSE_INGRESS = """\
                    expose: foo.com # creates an ingress record
                    ingress_extras:
                      eval:
                        template: |
                          metadata:
                            annotations: {{ ".::ingress_annotations" | eval | map_value | to_json }}                         
                          spec:
                            tls:
                            - hosts:
                                - foo.com
                              secretName: {{ secret is defined or 'tls_secret' }}
"""

# XXX
KOMPOSE2 = """\
        DockerPrivateRegistryService:
          derived_from: unfurl.nodes.DockerHost
          description: run on Kubernetes using Kompose
          properties:
            container:
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Kompose
                  inputs:
                    image: "{{ SELF.container_image }}"
                    registry_url: "{{ REGISTRY.registry_url }}"
                    registry_user: "{{ REGISTRY.registry_user }}"
                    registry_password: "{{ REGISTRY.registry_password }}"

        DockerComposeService:
          derived_from: unfurl.nodes.DockerHost
          description: run on Kubernetes using Kompose
          properties:
            container:
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Kompose
                  inputs:
                    files:
                      docker-compose.yml: "{{ 'fixtures/noversion.yaml' | abspath }}"
                    env: "{{ '.configured_by::env' | eval }}"
"""

KOMPOSE_MANIFEST = BASE % KOMPOSE_NS + KOMPOSE

@pytest.mark.skipif(
    "k8s" in os.getenv("UNFURL_TEST_SKIP", ""), reason="UNFURL_TEST_SKIP for k8s set"
)
# skip if we don't have kompose installed but require CI to have it
@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
def test_kompose_ingress():
    runner = CliRunner()
    with runner.isolated_filesystem():
        init_project(
            runner,
            args=["init", "--mono"],
        )
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(KOMPOSE_MANIFEST + KOMPOSE_INGRESS)
        # suppress logging
        try:
            old_env_level = os.environ.get("UNFURL_LOGGING")
            result, job, summary = run_job_cmd(
                runner,
                ["--quiet", "deploy", "--dryrun"],
                env={"UNFURL_LOGGING": "critical"},
            )
        finally:
            if old_env_level:
                os.environ["UNFURL_LOGGING"] = old_env_level
        # print(job.manifest.status_summary())
        # output = result.output.strip()
        # print( output )
        # dry run job so rendered files stays in planned:
        ingress_playbook = "ensemble/planned/tasks/busybox-ingress/configure/playbook.yml"
        assert os.path.exists(ingress_playbook)
        with open(ingress_playbook) as f:
            ingress = f.read().strip()
            # print("ingress", ingress)
            assert "foo.com.mymetadata:" in ingress
            assert re.search(r"""annotations:\s+"kubernetes.io/ingress.class": "nginx"\n""", ingress) is not None, ingress
            assert re.search(r"""spec:\s+tls:""", ingress) is not None, ingress
            assert "until: rs.result.status.loadBalancer.ingress is defined" in ingress
        # a dry run gives the Ingress a placeholder address, as a cluster would
        instance = job.rootResource.find_instance("busybox-ingress")
        assert instance
        status = instance.attributes["apiResource"]["status"]
        assert status["loadBalancer"]["ingress"][0]["ip"] == "192.0.2.1"
        # a delete's result has no status to wait for
        ops = {op.name: op.inputs for op in instance.template.get_interfaces()}
        assert "playbook" in ops["configure"] and "dryrun_resource" in ops["delete"]
        assert "playbook" not in ops["delete"]


KOMPOSE_INIT = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        app:
          type: tosca:Root
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Kompose
                  inputs:
                    service_name: app
                    container:
                      image: wordpress:6
                      volumes:
                        - /var/app/data/html:/var/www/html
                        - /var/app/data/uploads:/uploads:ro
                    init_containers:
                      - image: busybox
                        entrypoint: ["sh", "-c"]
                        command: ["echo hello > /html/ready"]
                        user: "33:33"
                        environment:
                          GREETING: hello
                          UNSET:
                        volumes:
                          - /var/app/data/html:/html
                          - /var/app/data/uploads:/uploads:ro
                      - container_name: second
                        image: alpine
                        command: sleep 1  # split like compose does
"""


def _env_values(definitions: dict, container: dict) -> dict:
    """The values of a container's environment variables, from the Secrets they refer to."""
    secrets = {d["metadata"]["name"]: d["data"] for d in definitions.values() if d["kind"] == "Secret"}
    values = {}
    for env in container["env"]:
        if "valueFrom" not in env:
            assert not env.get("value")
            values[env["name"]] = ""  # kompose leaves out an empty value
            continue
        # clears the value on resources applied by earlier versions, which had one
        assert env["value"] == ""
        ref = env["valueFrom"]["secretKeyRef"]
        values[env["name"]] = b64decode(secrets[ref["name"]][ref["key"]]).decode()
    return values


def _render_kompose(manifest_src: str, password: Optional[str] = None):
    vault = make_vault_lib_ex([("default", password)]) if password else None
    runner = Runner(YamlManifest(manifest_src, vault=vault))
    job = runner.static_plan()
    ready, not_ready, errors = job.render()
    return [request.task for request in ready], errors


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
def test_kompose_init_containers():
    """Init containers become the workload's initContainers, sharing the app's volumes."""
    tasks, errors = _render_kompose(KOMPOSE_INIT)
    assert tasks and not errors
    definitions = tasks[0].target.attributes["definitions"]
    pod_spec = definitions["app-deployment"]["spec"]["template"]["spec"]
    init_containers = json.loads(json.dumps(serialize_value(pod_spec["initContainers"])))
    assert _env_values(definitions, init_containers[0]) == {"GREETING": "hello"}
    fixture_path = Path(__file__).parent / "fixtures" / "kompose_init_containers.yaml"
    try:
        assert init_containers == yaml.safe_load(fixture_path.read_text())
    except (AssertionError, FileNotFoundError):
        fixture_path.write_text(yaml.safe_dump(init_containers, sort_keys=False))
        raise
    # the mounts refer to the volumes kompose generated for the app
    assert {m["name"] for m in init_containers[0]["volumeMounts"]} == {
        v["name"] for v in pod_spec["volumes"]
    }


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
@pytest.mark.parametrize(
    "change, message",
    [
        (("- /var/app/data/html:/html", "- /var/app/other:/other"), "must also be mounted by the container"),
        (("image: alpine", "image: alpine\n                        ports: ['80:80']"), "can not publish ports"),
    ],
)
def test_kompose_init_containers_errors(change, message, caplog):
    tasks, errors = _render_kompose(KOMPOSE_INIT.replace(*change))
    assert not tasks and errors
    assert message in caplog.text


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
def test_kompose_without_init_containers():
    tasks, errors = _render_kompose(KOMPOSE_INIT.split("                    init_containers:")[0])
    assert tasks and not errors
    definitions = tasks[0].target.attributes["definitions"]
    assert "initContainers" not in definitions["app-deployment"]["spec"]["template"]["spec"]


KOMPOSE_EXTRA = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        app:
          type: tosca:Root
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Kompose
                  inputs:
                    service_name: test-app
                    expose: app.example.com
                    ingress_extras:
                      spec:
                        tls: [{hosts: [app.example.com], secretName: tls}]
                    container:
                      image: mastodon
                      ports: ["8000:3000"]
                      volumes: ["/data/system:/public/system:ro"]
                      environment: {DB_HOST: db}
                    init_containers:
                      - container_name: migrate
                        image: mastodon
                        volumes: ["/data/cache:/cache"]
                    extra_containers:
                      - container_name: sidekiq
                        image: mastodon
                        command: [sh, -c, "echo $HOME"]
                        user: "991:991"
                        environment: {PASSWORD: pa$word, UNSET: null}
                        volumes: ["/data/system:/public/system", "/data/cache:/cache"]
                        healthcheck: {test: "ps | grep $X", interval: 5s, retries: 6}
                        labels: {kompose.volume.size: 5Gi, com.example: ignored}
                        depends_on: {migrate: {condition: service_completed_successfully}}
                      - container_name: streaming
                        image: streaming
                        pull_policy: missing
                        path: /api/v1/streaming
                        expose: ["4000", "4001"]
                        depends_on: [app, sidekiq]
"""


def _plain(value):
    return json.loads(json.dumps(serialize_value(value)))


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
def test_kompose_extra_containers():
    tasks, errors = _render_kompose(KOMPOSE_EXTRA)
    assert tasks and not errors
    definitions = tasks[0].target.attributes["definitions"]
    # nothing is left of the workloads kompose made for the extra containers
    assert sorted((d["kind"], d["metadata"]["name"]) for d in definitions.values()) == [
        ("Deployment", "test-app"),
        ("Ingress", "test-app"),
        ("NetworkPolicy", "test-app"),
        ("PersistentVolumeClaim", "test-app-claim0"),
        ("PersistentVolumeClaim", "test-app-sidekiq-claim0"),
        ("Secret", "test-app-env"),
        ("Service", "test-app"),
    ]
    spec = _plain(definitions["test-app-deployment"]["spec"])
    # the null removes the rollingUpdate Kubernetes adds by default when this patches a Deployment
    assert spec["strategy"] == {"type": "Recreate", "rollingUpdate": None}
    pod_spec = spec["template"]["spec"]
    assert pod_spec["hostAliases"] == [
        {"ip": "127.0.0.1", "hostnames": ["app", "sidekiq", "streaming"]}
    ]
    app, sidekiq, streaming = pod_spec["containers"]
    assert [app["name"], sidekiq["name"], streaming["name"]] == ["test-app", "sidekiq", "streaming"]

    uploads = {"mountPath": "/public/system", "name": "test-app-claim0"}
    cache = {"mountPath": "/cache", "name": "test-app-sidekiq-claim0"}
    assert app["volumeMounts"] == [dict(uploads, readOnly=True)]
    assert sidekiq["volumeMounts"] == [cache, uploads]
    assert pod_spec["initContainers"][0]["volumeMounts"] == [cache]
    assert pod_spec["volumes"] == [
        {"name": name, "persistentVolumeClaim": {"claimName": name}}
        for name in ("test-app-claim0", "test-app-sidekiq-claim0")
    ]
    claim = _plain(definitions["test-app-claim0-persistentvolumeclaim"]["spec"])
    assert claim["accessModes"] == ["ReadWriteOnce"]
    claim = _plain(definitions["test-app-sidekiq-claim0-persistentvolumeclaim"]["spec"])
    assert claim["resources"]["requests"]["storage"] == "5Gi"

    assert sidekiq["args"] == ["sh", "-c", "echo $HOME"]
    assert sidekiq["securityContext"] == {"runAsUser": 991, "runAsGroup": 991}
    assert sidekiq["livenessProbe"] == {
        "exec": {"command": ["sh", "-c", "ps | grep $X"]},
        "periodSeconds": 5,
        "failureThreshold": 6,
    }
    assert _env_values(definitions, sidekiq) == {"PASSWORD": "pa$word"}
    assert sidekiq["imagePullPolicy"] == "Always"
    assert streaming["imagePullPolicy"] == "IfNotPresent"

    service = _plain(definitions["test-app-service"]["spec"])
    assert [(p["name"], p["port"], p["targetPort"]) for p in service["ports"]] == [
        ("8000", 8000, 3000),
        ("4000", 4000, 4000),
    ]
    ingress = _plain(definitions["test-app-ingress"]["spec"])
    assert ingress["tls"][0]["secretName"] == "tls"
    assert len(ingress["rules"]) == 1 and ingress["rules"][0]["host"] == "app.example.com"
    assert [
        (p["path"], p["pathType"], p["backend"]["service"]["name"], p["backend"]["service"]["port"])
        for p in ingress["rules"][0]["http"]["paths"]
    ] == [
        ("/api/v1/streaming", "Prefix", "test-app", {"number": 4000}),
        ("/", "Prefix", "test-app", {"number": 8000}),
    ]
    # a policy matches the container's port, not the service's, and 4001 isn't published
    assert _plain(definitions["test-app-networkpolicy"]["spec"]) == {
        "podSelector": {"matchLabels": spec["selector"]["matchLabels"]},
        "policyTypes": ["Ingress"],
        "ingress": [
            {"ports": [{"protocol": "TCP", "port": 3000}, {"protocol": "TCP", "port": 4000}]}
        ],
    }
    # the policy is there before the pod is
    used = kompose._resources_used(definitions)
    assert "test-app-networkpolicy" in used["test-app-deployment"]


KOMPOSE_SIDECARS = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        app:
          type: tosca:Root
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Kompose
                  inputs:
                    service_name: test-app
                    container:
                      image: web
                      depends_on: {db: {condition: service_healthy}}
                    init_containers:
                      - {container_name: prepare, image: busybox, volumes: ["/data/db:/data"]}
                      - container_name: migrate
                        image: web
                        depends_on: {db: {condition: service_healthy}}
                      - {container_name: seed, image: web}
                    extra_containers:
                      - {container_name: worker, image: web, depends_on: [migrate, db]}
                      - container_name: db
                        image: postgres
                        command: [postgres, -c, "a=$b"]
                        shm_size: 256mb
                        environment: {POSTGRES_USER: me}
                        volumes: ["/data/db:/var/lib/postgresql/data"]
                        healthcheck: {test: [CMD, pg_isready], interval: 5s, retries: 60}
                        depends_on: [config]
                      - {container_name: config, image: config}
"""


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
def test_kompose_init_container_waits_for_an_extra_container():
    """An extra container that an init container needs starts before it and keeps running."""
    tasks, errors = _render_kompose(KOMPOSE_SIDECARS)
    assert tasks and not errors
    definitions = tasks[0].target.attributes["definitions"]
    pod_spec = _plain(definitions["test-app-deployment"]["spec"]["template"]["spec"])
    assert [c["name"] for c in pod_spec["containers"]] == ["test-app", "worker"]
    init_containers = pod_spec["initContainers"]
    assert [(c["name"], c.get("restartPolicy")) for c in init_containers] == [
        ("prepare", None),
        ("config", "Always"),
        ("db", "Always"),
        ("migrate", None),
        ("seed", None),
    ]
    prepare, _, db, *_ = init_containers
    probe = {"exec": {"command": ["pg_isready"]}, "periodSeconds": 5, "failureThreshold": 60}
    assert db["startupProbe"] == db["livenessProbe"] == probe
    assert db["args"] == ["postgres", "-c", "a=$b"]
    assert _env_values(definitions, db) == {"POSTGRES_USER": "me"}
    assert prepare["volumeMounts"][0]["name"] == db["volumeMounts"][0]["name"]
    assert db["volumeMounts"][1] == {"mountPath": "/dev/shm", "name": "test-app-db-shm"}
    assert {
        "name": "test-app-db-shm",
        "emptyDir": {"medium": "Memory", "sizeLimit": str(256 * 1024 * 1024)},
    } in pod_spec["volumes"]
    assert pod_spec["hostAliases"][0]["hostnames"] == ["app", "worker", "db", "config"]


@pytest.mark.parametrize(
    "size, expected",
    [(1024, 1024), ("64", 64), ("64b", 64), ("2k", 2048), ("256mb", 256 << 20), ("1G", 1 << 30)],
)
def test_kompose_parse_size(size, expected):
    assert kompose._parse_size(None, size) == expected


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
def test_kompose_empty_depends_on():
    """An init container that waits for nothing doesn't make an extra container start first."""
    waits = "depends_on: {db: {condition: service_healthy}}\n                      - {container_name: seed"
    src = KOMPOSE_SIDECARS.replace(waits, waits.replace("{db: {condition: service_healthy}}", "{}"))
    src = src.replace("                      depends_on: {db: {condition: service_healthy}}\n                    init", "                    init")
    assert src.count("service_healthy") == 0
    tasks, errors = _render_kompose(src)
    assert tasks and not errors
    pod_spec = tasks[0].target.attributes["definitions"]["test-app-deployment"]["spec"]["template"]["spec"]
    assert [c["name"] for c in pod_spec["initContainers"]] == ["prepare", "migrate", "seed"]
    assert [c["name"] for c in pod_spec["containers"]] == ["test-app", "worker", "db", "config"]


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
@pytest.mark.parametrize(
    "old, new, message",
    [
        ("healthcheck: {test: [CMD, pg_isready], interval: 5s, retries: 60}", "", "it has no healthcheck"),
        ("depends_on: [config]", "depends_on: [seed]", 'init container "seed" must be before'),
        ("depends_on: [config]", "depends_on: [worker]", "wait for each other"),
        ("depends_on: [config]", "depends_on: {config: {condition: service_completed_successfully}}", "is only supported if"),
        ('image: busybox, volumes: ["/data/db:/data"]', "image: busybox, depends_on: [seed]", "must be before"),
    ],
)
def test_kompose_start_order_errors(old, new, message, caplog):
    assert KOMPOSE_SIDECARS.count(old) == 1
    tasks, errors = _render_kompose(KOMPOSE_SIDECARS.replace(old, new))
    assert not tasks and errors
    assert message in caplog.text


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
def test_kompose_extra_container_environment_is_unchanged():
    """Text that YAML could read as another type stays the same in both containers."""
    values = ["yes", "on", "012", "1e3", "12:30", "null", "~", "0x1f", "1_000", "2020-01-01", " a\nb: c\n", "é"]
    environment = {f"VAR{index}": value for index, value in enumerate(values)}
    src = KOMPOSE_EXTRA.replace("{DB_HOST: db}", json.dumps(environment))
    src = src.replace("{PASSWORD: pa$word, UNSET: null}", json.dumps(environment))
    tasks, errors = _render_kompose(src)
    assert tasks and not errors
    definitions = tasks[0].target.attributes["definitions"]
    app, sidekiq, _ = definitions["test-app-deployment"]["spec"]["template"]["spec"]["containers"]
    assert _env_values(definitions, app) == environment
    assert _env_values(definitions, sidekiq) == environment


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
def test_kompose_extra_container_without_a_claim():
    """A tmpfs isn't shared between pods, so the app can still have replicas."""
    src = KOMPOSE_EXTRA.replace(
        'volumes: ["/data/system:/public/system", "/data/cache:/cache"]', "tmpfs: [/tmp]"
    )
    src = src.replace('                        volumes: ["/data/cache:/cache"]\n', "")
    src = src.replace('                      volumes: ["/data/system:/public/system:ro"]\n', "                      deploy: {replicas: 2}\n")
    tasks, errors = _render_kompose(src)
    assert tasks and not errors
    spec = _plain(tasks[0].target.attributes["definitions"]["test-app-deployment"]["spec"])
    assert spec["replicas"] == 2 and "strategy" not in spec
    assert [v["name"] for v in spec["template"]["spec"]["volumes"]] == ["test-app-sidekiq-tmpfs0"]


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
def test_kompose_extra_container_of_a_private_app():
    """Without a published port, no other pod can connect."""
    src = KOMPOSE_EXTRA.replace("                    expose: app.example.com\n", "")
    src = src.replace('                      ports: ["8000:3000"]\n', "")
    src = src.replace("                        path: /api/v1/streaming\n", "")
    src = src[: src.index("                    ingress_extras:")] + src[src.index("                    container:") :]
    tasks, errors = _render_kompose(src)
    assert tasks and not errors
    definitions = tasks[0].target.attributes["definitions"]
    assert not [d for d in definitions.values() if d["kind"] in ("Service", "Ingress")]
    assert _plain(definitions["test-app-networkpolicy"]["spec"]["ingress"]) == []


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
@pytest.mark.parametrize(
    "old, new, message",
    [
        ('expose: ["4000", "4001"]', "ports: ['4000:4000']", "can not publish ports"),
        ('expose: ["4000", "4001"]', "", "must expose a port"),
        ('expose: ["4000", "4001"]', 'expose: ["3000"]', "port 3000 of extra container"),
        ('expose: ["4000", "4001"]', 'expose: ["8000"]', "already published by the main container"),
        ("path: /api/v1/streaming", "path: /api/*", "not a valid path"),
        ("expose: app.example.com", "", '"expose" must be set'),
        ("image: streaming", "cpus: 2", "aren't supported on Kubernetes: cpus"),
        ("image: streaming", "image: streaming\n                        shm_size: 1.5x", 'not a valid size: "1.5x"'),
        ("image: streaming", "", "must specify an image"),
        ('user: "991:991"', "user: mastodon", "must be numeric"),
        ('user: "991:991"', 'restart: "no"', "always restarts"),
        ("com.example: ignored", "kompose.controller.type: daemonset", "can't set the label"),
        ("container_name: streaming", "container_name: app", 'two containers are named "app"'),
        ("container_name: streaming", "container_name: migrate", 'named "migrate"'),
        ("[app, sidekiq]", "[db]", 'depends on "db", which doesn\'t exist'),
        ("[app, sidekiq]", "{sidekiq: {condition: service_healthy}}", "an init container also waits for it"),
        ('volumes: ["/data/cache:/cache"]', "depends_on: [sidekiq]", "wait for each other: migrate, sidekiq"),
        ('volumes: ["/data/cache:/cache"]', "depends_on: [app]", 'can\'t wait for "app"'),
        (
            'volumes: ["/data/cache:/cache"]',
            "depends_on: {streaming: {condition: service_healthy}}",
            'can\'t wait for "app"',
        ),
        (
            "service_name: test-app",
            "service_name: test-app\n                    labels: {kompose.controller.type: daemonset}",
            "can't be more than one replica",
        ),
    ],
)
def test_kompose_extra_containers_errors(old, new, message, caplog):
    assert old in KOMPOSE_EXTRA
    tasks, errors = _render_kompose(KOMPOSE_EXTRA.replace(old, new))
    assert not tasks and errors
    assert message in caplog.text


LITERAL_DOLLARS = ["pa$word", "${X}", "$$", "$(X)", "$", "a $ b"]

KOMPOSE_DOLLARS = f"""
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        app:
          type: tosca:Root
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Kompose
                  inputs:
                    service_name: app
                    container:
                      image: busybox
                      entrypoint: {json.dumps(["sh", *LITERAL_DOLLARS])}
                      command: {json.dumps(["echo", *LITERAL_DOLLARS])}
                      environment: {json.dumps({f"C{i}": v for i, v in enumerate(LITERAL_DOLLARS)})}
                      volumes: ["/var/app/pa$th:/data"]
                    env: {json.dumps({f"E{i}": v for i, v in enumerate(LITERAL_DOLLARS)})}
                    labels: {json.dumps({f"L{i}": v for i, v in enumerate(LITERAL_DOLLARS)})}
                    init_containers:
                      - image: busybox
                        environment: {json.dumps({f"I{i}": v for i, v in enumerate(LITERAL_DOLLARS)})}
                        volumes: ["/var/app/pa$th:/data"]
"""


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
def test_kompose_dollars_are_literal(monkeypatch):
    """A ``$`` in a container value reaches Kubernetes as a literal ``$``."""
    monkeypatch.setenv("X", "interpolated")
    tasks, errors = _render_kompose(KOMPOSE_DOLLARS)
    assert tasks and not errors
    definitions = tasks[0].target.attributes["definitions"]
    pod_spec = definitions["app-deployment"]["spec"]["template"]["spec"]
    container = pod_spec["containers"][0]
    assert container["command"] == ["sh", *LITERAL_DOLLARS]
    assert container["args"] == ["echo", *LITERAL_DOLLARS]
    env = _env_values(definitions, container)
    for i, value in enumerate(LITERAL_DOLLARS):
        assert env[f"C{i}"] == value
        assert env[f"E{i}"] == value
    annotations = definitions["app-deployment"]["metadata"]["annotations"]
    for i, value in enumerate(LITERAL_DOLLARS):
        assert annotations[f"L{i}"] == value
    init_env = _env_values(definitions, pod_spec["initContainers"][0])
    assert init_env == {f"I{i}": v for i, v in enumerate(LITERAL_DOLLARS)}
    assert pod_spec["initContainers"][0]["volumeMounts"] == [
        dict(mountPath="/data", name=container["volumeMounts"][0]["name"])
    ]


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
def test_kompose_pod_args_are_literal():
    as_pod = KOMPOSE_DOLLARS.replace(
        "image: busybox\n", 'image: busybox\n                      restart: "no"\n', 1
    )
    tasks, errors = _render_kompose(as_pod)
    assert tasks and not errors
    pod = tasks[0].target.attributes["definitions"]["app-pod"]
    assert pod["spec"]["containers"][0]["args"] == ["echo", *LITERAL_DOLLARS]


KOMPOSE_ENV = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        app:
          type: tosca:Root
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Kompose
                  inputs:
                    service_name: app
                    annotations: {team: a}
                    container:
                      image: busybox
                      environment: {PASSWORD: a-password, EMPTY: "", PORT: 80}
                    overlays:
                      Deployment:
                        spec: {template: {metadata: {annotations: {mine: kept}}}}
                    init_containers:
                      - image: busybox
                        environment: {PASSWORD: another-password}
"""


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
def test_kompose_env_is_in_a_secret():
    tasks, errors = _render_kompose(KOMPOSE_ENV)
    assert tasks and not errors
    definitions = tasks[0].target.attributes["definitions"]
    deployment = definitions["app-deployment"]
    assert "a-password" not in str(serialize_value(deployment))
    assert "another-password" not in str(serialize_value(deployment))
    secret = definitions["app-deployment-env"]
    assert secret["metadata"]["name"] == "app-env"
    assert secret["metadata"]["annotations"]["team"] == "a"
    assert all(is_sensitive(value) for value in secret["data"].values())

    pod_spec = deployment["spec"]["template"]["spec"]
    # the containers can have different values for the same name
    env = _env_values(definitions, pod_spec["containers"][0])
    assert env == {"PASSWORD": "a-password", "EMPTY": "", "PORT": "80"}
    assert _env_values(definitions, pod_spec["initContainers"][0]) == {"PASSWORD": "another-password"}

    # the workload is created after its Secret and deleted before it
    assert kompose._resources_used(definitions) == {"app-deployment": ["app-deployment-env"]}
    assert deployment["spec"]["template"]["metadata"]["annotations"]["mine"] == "kept"


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
def test_kompose_env_change_restarts_pods():
    """Pods don't restart when only a Secret changes."""
    changed = KOMPOSE_ENV.replace("another-", "changed-")

    def get_digest(manifest: str, password: Optional[str]) -> str:
        tasks, errors = _render_kompose(manifest, password)
        assert tasks and not errors
        attributes = tasks[0].target.attributes
        annotations = attributes["definitions"]["app-deployment"]["spec"]["template"]["metadata"]["annotations"]
        digest = annotations[kompose.ENV_DIGEST_ANNOTATION]
        assert attributes["env_digests"] == {"app-deployment-env": digest}
        return digest

    digest = get_digest(KOMPOSE_ENV, "password")
    assert digest and digest == get_digest(KOMPOSE_ENV, "password")
    assert digest != get_digest(changed, "password")
    # keyed, or whoever can read the annotation could guess at the values
    assert digest != get_digest(KOMPOSE_ENV, "another password")
    # doesn't depend on the values
    assert get_digest(KOMPOSE_ENV, None) == get_digest(changed, None) == "run-1"


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
def test_kompose_without_env_has_no_secret():
    without = KOMPOSE_ENV.replace('environment: {PASSWORD: a-password, EMPTY: "", PORT: 80}', "")
    tasks, errors = _render_kompose(without.split("                    init_containers:")[0])
    assert tasks and not errors
    definitions = tasks[0].target.attributes["definitions"]
    assert not [d for d in definitions.values() if d["kind"] == "Secret"]


def test_render_compose_declares_named_volumes():
    volumes = [
        "data:/data",
        "data:/again:ro",
        "/host:/host",
        "./relative:/relative",
        "~/home:/home",
        "/anonymous",
        dict(type="volume", source="long", target="/long"),
        dict(type="bind", source="/bind", target="/bind"),
    ]
    compose = render_compose(dict(image="busybox", volumes=volumes))
    assert compose["volumes"] == {"data": {}, "long": {}}
    assert "volumes" not in render_compose(dict(image="busybox", volumes=["/host:/host"]))


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
def test_kompose_named_volume():
    named = KOMPOSE_INIT.replace("/var/app/data/html:", "html:")
    tasks, errors = _render_kompose(named)
    assert tasks and not errors
    definitions = tasks[0].target.attributes["definitions"]
    assert definitions["html-persistentvolumeclaim"]["kind"] == "PersistentVolumeClaim"
    pod_spec = definitions["app-deployment"]["spec"]["template"]["spec"]
    claims = {v["name"]: v["persistentVolumeClaim"]["claimName"] for v in pod_spec["volumes"]}
    html_mount = pod_spec["initContainers"][0]["volumeMounts"][0]
    assert html_mount["mountPath"] == "/html"
    assert claims[html_mount["name"]] == "html"


KOMPOSE_STUB = """#!/bin/sh
echo "$@" >> "$KOMPOSE_STUB_LOG"
if [ "$1" = version ]; then echo "$KOMPOSE_STUB_VERSION"; fi
"""


@pytest.fixture
def kompose_stub(tmp_path, monkeypatch):
    """Put a fake ``kompose`` first on PATH and return the file logging its invocations."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "kompose"
    stub.write_text(KOMPOSE_STUB)
    stub.chmod(0o755)
    log = tmp_path / "kompose.log"
    log.touch()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("KOMPOSE_STUB_LOG", str(log))
    monkeypatch.setattr(kompose, "_kompose_versions", {})
    return log


def _stub_calls(log: Path) -> list:
    return [line.split()[0] for line in log.read_text().splitlines()]


def test_kompose_doesnt_change_its_labels_input(kompose_stub):
    """Or the digest saved after it runs never matches the next job's, so it always reruns."""
    labels = {"my.label": "value", "kompose.service.healthcheck.liveness.tcp_port": None}
    inputs = f"labels: {json.dumps(labels)}\n                    service_name: app\n"
    manifest = KOMPOSE_INIT.replace("service_name: app\n", inputs)
    manifest = manifest.replace("image: wordpress:6\n", "image: wordpress:6\n                      ports: ['80:80']\n")
    tasks, errors = _render_kompose(manifest)
    assert tasks and not errors
    # what the digest is made from
    assert serialize_value(tasks[0]._resolved_inputs["labels"]) == labels


@pytest.mark.parametrize("version", ["1.26.1 (a9d05d509)", "v1.27.0"])
def test_kompose_too_old(kompose_stub, monkeypatch, caplog, version):
    monkeypatch.setenv("KOMPOSE_STUB_VERSION", version)
    tasks, errors = _render_kompose(KOMPOSE_INIT)
    assert not tasks and errors
    found = version.split()[0].lstrip("v")
    assert f"kompose {found} is too old: Unfurl requires kompose 1.28.0 or later (found " in caplog.text
    assert _stub_calls(kompose_stub) == ["version"]


@pytest.mark.parametrize("version", ["1.28.0", "1.38.0 (a8f5d1cbd)"])
def test_kompose_new_enough(kompose_stub, monkeypatch, version):
    monkeypatch.setenv("KOMPOSE_STUB_VERSION", version)
    tasks, errors = _render_kompose(KOMPOSE_INIT)
    assert tasks and not errors
    assert _stub_calls(kompose_stub) == ["version", "convert"]


def test_kompose_unknown_version(kompose_stub, monkeypatch, caplog):
    monkeypatch.setenv("KOMPOSE_STUB_VERSION", "dev build")
    tasks, errors = _render_kompose(KOMPOSE_INIT)
    assert tasks and not errors
    assert any(
        "Could not determine the version of kompose" in r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING
    )
    assert _stub_calls(kompose_stub) == ["version", "convert"]


def test_kompose_version_checked_once(kompose_stub, monkeypatch, tmp_path):
    monkeypatch.setenv("KOMPOSE_STUB_VERSION", "1.38.0")
    Runner(YamlManifest(KOMPOSE_INIT)).static_plan()
    assert _stub_calls(kompose_stub) == []
    for _ in range(2):
        tasks, errors = _render_kompose(KOMPOSE_INIT)
        assert tasks and not errors
    assert _stub_calls(kompose_stub) == ["version", "convert", "convert"]
    # a different kompose on PATH is checked again
    other = tmp_path / "other"
    other.mkdir()
    (other / "kompose").write_text(KOMPOSE_STUB)
    (other / "kompose").chmod(0o755)
    monkeypatch.setenv("PATH", f"{other}{os.pathsep}{os.environ['PATH']}")
    tasks, errors = _render_kompose(KOMPOSE_INIT)
    assert tasks and not errors
    assert _stub_calls(kompose_stub) == ["version", "convert", "convert", "version", "convert"]


def test_kompose_container_without_image(caplog):
    unnamed = KOMPOSE_INIT.replace("service_name: app", "").replace("image: wordpress:6", "")
    tasks, errors = _render_kompose(unnamed)
    assert not tasks and errors
    assert "does not specify a container image" in caplog.text


def _with_pull_policy(policy: str) -> str:
    return KOMPOSE_INIT.replace(
        "image: wordpress:6", f"image: wordpress:6\n                      pull_policy: {policy}"
    )


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
@pytest.mark.parametrize(
    "policy, expected",
    [("missing", "IfNotPresent"), ("never", "Never"), ("Always", "Always"), ("IfNotPresent", "IfNotPresent")],
)
def test_kompose_pull_policy(policy, expected):
    tasks, errors = _render_kompose(_with_pull_policy(policy))
    assert tasks and not errors
    definitions = tasks[0].target.attributes["definitions"]
    container = definitions["app-deployment"]["spec"]["template"]["spec"]["containers"][0]
    assert container["imagePullPolicy"] == expected


def test_kompose_unsupported_pull_policy(caplog):
    tasks, errors = _render_kompose(_with_pull_policy("build"))
    assert not tasks and errors
    assert 'pull_policy "build" isn\'t supported on Kubernetes' in caplog.text


KOMPOSE_VOLUME = """\
        app:
          type: tosca:Root
          requirements:
            - host: k8sNamespace
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Kompose
                  inputs:
                    service_name: app
                    container:
                      image: busybox
                      volumes:
                        - /var/app/data/html:/var/www/html
"""


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
def test_kompose_deletes_a_workload_before_its_claim(monkeypatch):
    """Teardown deletes a workload before the claim its pods mount, whatever order kompose's files list in.

    Kubernetes keeps a claim a running pod mounts until the pod is gone, so
    deleting the claim first waits until it times out.
    """
    listdir = os.listdir
    # sorted puts "app-claim0-..." before "app-deployment", the order that failed
    monkeypatch.setattr(kompose.os, "listdir", lambda path: sorted(listdir(path)))
    claim, workload = "app-claim0-persistentvolumeclaim", "app-deployment"

    job = Runner(YamlManifest(BASE % "unfurl-kompose-order" + KOMPOSE_VOLUME)).run(
        JobOptions(dryrun=True, startTime=1)
    )
    assert job.status == Status.ok, job.summary()
    deployed = [t.target.name for t in job.workDone.values() if t.configSpec.operation == "configure"]
    assert deployed.index(claim) < deployed.index(workload), deployed

    job = Runner(YamlManifest(job.out.getvalue())).run(
        JobOptions(workflow="undeploy", dryrun=True, startTime=2)
    )
    assert job.status == Status.ok, job.summary()
    deleted = [t.target.name for t in job.workDone.values() if t.configSpec.operation == "delete"]
    assert deleted.index(workload) < deleted.index(claim), deleted


def _edit_app(manifest: str, **inputs) -> str:
    """Set the app's Kompose inputs, or remove those set to None."""
    doc = unfurl_yaml.load(manifest)
    template = doc["spec"]["service_template"]["topology_template"]["node_templates"]["app"]
    current = template["interfaces"]["Standard"]["operations"]["configure"]["inputs"]
    for name, value in inputs.items():
        if value is None:
            current.pop(name, None)
        else:
            current[name] = value
    out = io.StringIO()
    unfurl_yaml.dump(doc, out)
    return out.getvalue()


@pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)
@pytest.mark.parametrize(
    "first, then", [(None, None), ("a password", "a password"), (None, "a password")]
)
def test_kompose_env_change_updates_its_secret(first: Optional[str], then: Optional[str]) -> None:
    """With or without a vault password, and if one is added after the first deploy."""
    start = itertools.count(1)

    def deploy(manifest: str, password: Optional[str]) -> Tuple[str, List[str], str]:
        vault = make_vault_lib_ex([("default", password)]) if password else None
        job = Runner(YamlManifest(manifest, vault=vault)).run(
            JobOptions(dryrun=True, startTime=next(start))
        )
        assert job.status == Status.ok, job.summary()
        configured = [
            t.target.name for t in job.workDone.values() if t.configSpec.operation == "configure"
        ]
        app = job.rootResource.find_instance("app")
        assert app
        return job.out.getvalue(), configured, app.attributes["env_digests"]["app-deployment-env"]

    container = dict(image="busybox", environment=dict(EMAIL="email1"))
    manifest = BASE % "unfurl-kompose-env" + KOMPOSE_VOLUME
    saved, configured, digest = deploy(_edit_app(manifest, container=container), first)
    assert {"app", "app-deployment", "app-deployment-env"} <= set(configured)
    saved, configured, unchanged = deploy(saved, first)
    assert not configured and unchanged == digest

    for old, new in (("email1", "email2"), ("email2", "email3")):
        previous = digest
        assert f"EMAIL: {old}" in saved
        saved, configured, digest = deploy(saved.replace(f"EMAIL: {old}", f"EMAIL: {new}"), then)
        assert configured == ["app", "app-deployment-env", "app-deployment"]
        assert digest != previous
        saved, configured, _ = deploy(saved, then)
        assert not configured


def _run_app(manifest: str, workflow: str = "deploy", status: Status = Status.ok):
    """Dry run a job; return its saved ensemble, the operations that ran and the child instances."""
    job = Runner(YamlManifest(manifest)).run(JobOptions(workflow=workflow, dryrun=True))
    assert job.status == status, job.summary()
    ran = {
        (t.configSpec.operation, t.target.name)
        for t in job.workDone.values()
        if t.result and t.configSpec.operation != "check"
    }
    assert job.rootResource
    instances = {i.name: i for i in job.rootResource.get_self_and_descendants()}
    return job.out.getvalue(), ran, instances


APP_CLAIM = "app-claim0-persistentvolumeclaim"
APP_CONTAINER = dict(image="busybox", ports=["80:80"])
APP_WITH_VOLUME = dict(APP_CONTAINER, volumes=["/data:/data"])
needs_kompose = pytest.mark.skipif(
    not os.getenv("CI") and not which("kompose"), reason="kompose command not found"
)


def _deploy_with_volume(**inputs) -> str:
    manifest = BASE % "unfurl-kompose-dropped" + KOMPOSE_VOLUME
    return _run_app(_edit_app(manifest, container=APP_WITH_VOLUME, **inputs))[0]


@needs_kompose
def test_kompose_keeps_a_dropped_claim_and_deletes_other_resources():
    deployed = _deploy_with_volume(expose="a.example.com")
    saved, ran, instances = _run_app(_edit_app(deployed, container=APP_CONTAINER, expose=None))
    assert ("delete", "app-ingress") in ran and ("configure", "app-ingress") not in ran
    assert ("delete", APP_CLAIM) not in ran
    assert ("configure", "app-deployment") in ran
    assert "app-ingress" not in instances
    assert instances[APP_CLAIM].protected and instances[APP_CLAIM].status == Status.ok
    workload = instances["app-deployment"]
    # an update ignores missing keys
    assert workload.attributes["definition"]["spec"]["template"]["spec"]["volumes"] == []
    inputs = {op.name: op.inputs for op in workload.template.get_interfaces()}["configure"]
    assert inputs["configuration"]["merge_type"] == ["merge"]

    saved, ran, instances = _run_app(saved)
    assert not ran
    assert instances["app"].status == Status.ok

    _, ran, instances = _run_app(saved, "undeploy")
    assert ran == {("delete", "app-deployment"), ("delete", "app-service")}
    assert instances["k8sNamespace"].status == Status.ok

    # using them again
    saved, ran, instances = _run_app(
        _edit_app(saved, container=APP_WITH_VOLUME, expose="a.example.com")
    )
    assert ("configure", "app-ingress") in ran
    assert instances["app-ingress"].status == Status.ok
    assert not instances[APP_CLAIM].protected
    _, ran, _ = _run_app(saved, "undeploy")
    assert {("delete", APP_CLAIM), ("delete", "app-ingress"), ("delete", "k8sNamespace")} <= ran


@needs_kompose
def test_kompose_updates_a_workload_whose_dependency_was_dropped():
    worker = dict(container_name="worker", image="busybox", expose=["9000"])
    deployed = _deploy_with_volume(extra_containers=[worker])
    _, ran, instances = _run_app(_edit_app(deployed, extra_containers=None))
    assert {("delete", "app-networkpolicy"), ("configure", "app-deployment")} <= ran
    pod_spec = instances["app-deployment"].attributes["definition"]["spec"]["template"]["spec"]
    assert [c["name"] for c in pod_spec["containers"]] == ["app"]
    assert pod_spec["hostAliases"] == []


@needs_kompose
def test_kompose_protect_volumes():
    deployed = _deploy_with_volume()
    saved, ran, instances = _run_app(_edit_app(deployed, protect_volumes=True))
    assert ran  # adding the input is noticed
    assert instances[APP_CLAIM].protected
    saved, ran, instances = _run_app(saved, "undeploy")
    assert ran == {("delete", "app-deployment"), ("delete", "app-service")}
    assert instances[APP_CLAIM].status == Status.ok

    saved, _, instances = _run_app(saved)
    assert instances["app-deployment"].status == Status.ok
    saved, _, instances = _run_app(_edit_app(saved, protect_volumes=False))
    assert not instances[APP_CLAIM].protected
    _, ran, _ = _run_app(saved, "undeploy")
    assert ("delete", APP_CLAIM) in ran


@needs_kompose
def test_kompose_keeps_a_dropped_resource_it_did_not_create():
    doc = unfurl_yaml.load(_deploy_with_volume(expose="a.example.com"))

    def disown(node) -> int:
        found = 0
        for key, value in node.items():
            if key == "app-ingress" and "readyState" in value:
                value["created"] = False
                found += 1
            elif isinstance(value, dict):
                found += disown(value)
        return found

    assert disown(doc["status"]) == 1
    out = io.StringIO()
    unfurl_yaml.dump(doc, out)
    _, ran, instances = _run_app(_edit_app(out.getvalue(), expose=None))
    assert ("delete", "app-ingress") not in ran
    assert instances["app-ingress"].status == Status.ok


@needs_kompose
def test_kompose_retries_deleting_a_dropped_resource(monkeypatch):
    deployed = _deploy_with_volume(expose="a.example.com")
    with monkeypatch.context() as patch:
        patch.setattr(TaskView, "create_sub_task", lambda *args, **kw: None)
        saved, ran, _ = _run_app(_edit_app(deployed, expose=None), status=Status.error)
        assert ("delete", "app-ingress") not in ran
    _, ran, instances = _run_app(saved)
    assert ("delete", "app-ingress") in ran
    assert "app-ingress" not in instances
