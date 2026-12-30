"""Change detection for a Kubernetes definition that holds sensitive values among others."""

import os
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest

from unfurl.configurator import Configurator, TaskView
from unfurl.configurators.k8s import ResourceConfigurator
from unfurl.configurators.kompose import KomposeConfigurator
from unfurl.job import JobOptions, Runner
from unfurl.planrequests import ConfigurationSpecKeywords
from unfurl.spec import EntitySpec
from unfurl.support import Status
from unfurl.yamlloader import UnfurlVaultLib, VaultLib, make_vault_lib_ex, make_yaml
from unfurl.yamlmanifest import YamlManifest


class SetsDefinitionsConfigurator(Configurator):
    """Like Kompose, sets definitions with a sensitive environment variable."""

    def run(self, task: TaskView):
        inputs = task.inputs
        # text that lost its sensitive marking, which the change record redacts
        unmarked = "".join(list(inputs["secret"]))
        container = dict(
            image=inputs["image"],
            args=["--password", unmarked, f"postgres://user:{unmarked}@db"],
            env=[
                dict(name="PASSWORD", value=task.sensitive(inputs["secret"])),
                dict(name="TOKEN", valueFrom=dict(secretKeyRef=inputs["ref"])),
            ],
        )
        task.target.attributes["definitions"] = dict(
            app=dict(
                kind="StatefulSet",
                metadata=dict(annotations={"kompose.cmd": inputs["kompose"], "other": inputs["annotation"]}),
                containers=[container],
            )
        )
        yield task.done(True, True)


class ReadsDefinitionConfigurator(ResourceConfigurator):
    """Reads its definition as the Kubernetes configurator does, without applying it."""

    @classmethod
    def set_config_spec_args(
        cls, kw: ConfigurationSpecKeywords, template: EntitySpec
    ) -> ConfigurationSpecKeywords:
        return kw

    def render(self, task: TaskView) -> None:
        return None

    def get_generator(self, task: TaskView):
        assert self.get_definition(task)[0]["kind"] == "StatefulSet"
        task.inputs.get("env_digest")
        yield task.done(True, True)


class ReadsSettingsConfigurator(Configurator):
    def run(self, task: TaskView):
        assert task.inputs.get_copy("settings")
        assert task.target.attributes.get_copy("definition")
        yield task.done(True, True)


ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
metadata:
  uri: https://example.com/test.git#:ensemble.yaml
spec:
  service_template:
    node_types:
      Host:
        derived_from: tosca:Root
        attributes:
          definitions: {type: map, default: {}}
        interfaces:
          Standard:
            operations:
              configure:
                implementation: SetsDefinitions
                inputs:
                  image: {get_env: TEST_IMAGE}
                  ref: {get_env: TEST_REF}
                  kompose: {get_env: TEST_KOMPOSE}
                  annotation: {get_env: TEST_ANNOTATION}
                  secret: {eval: {sensitive: {get_env: TEST_SECRET}}}
      App:
        derived_from: tosca:Root
        properties:
          definition: {type: map}
        interfaces:
          Standard:
            operations:
              configure: {implementation: ReadsDefinition}
      NotKubernetes:
        derived_from: tosca:Root
        properties:
          definition: {type: map}
        interfaces:
          Standard:
            operations:
              configure:
                implementation: ReadsSettings
                inputs:
                  settings:
                    image: {get_env: TEST_IMAGE}
                    password: {eval: {sensitive: {get_env: TEST_SECRET}}}
    topology_template:
      node_templates:
        host: {type: Host}
        app:
          type: App
          properties:
            definition: {eval: "::host::definitions::app"}
          requirements: [{dependency: host}]
        other:
          type: NotKubernetes
          properties:
            definition: {eval: "::host::definitions::app"}
          requirements: [{dependency: host}]
"""


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("TEST_IMAGE", "v1")
    monkeypatch.setenv("TEST_REF", "key1")
    monkeypatch.setenv("TEST_KOMPOSE", "kompose convert -o /one")
    monkeypatch.setenv("TEST_ANNOTATION", "one")
    monkeypatch.setenv("TEST_SECRET", "first-secret")


def make_vault(password: Optional[str]) -> VaultLib:
    if password:
        return make_vault_lib_ex([("default", password)])
    vault = UnfurlVaultLib(secrets=None)
    vault.skip_decode = True
    return vault


def deploy(ensemble: str, password: Optional[str]) -> Tuple[str, List[str]]:
    """Run a deploy job and return the saved ensemble and the names of the instances it configured."""
    job = Runner(YamlManifest(ensemble, vault=make_vault(password))).run(JobOptions())
    assert job and not job.unexpectedAbort, job and job.unexpectedAbort
    assert job.status == Status.ok, job.summary()
    return job.out.getvalue(), [t.target.name for t in job.workDone.values() if t.result]


def digests(saved: str, password: Optional[str]) -> Dict[str, Tuple[str, str]]:
    changes = make_yaml(make_vault(password)).load(saved)["changes"]
    return {
        change["target"].lstrip(":"): (change["digestKeys"], change["digestValue"])
        for change in changes
    }


@pytest.mark.parametrize(
    "name, value, dependents",
    [
        ("TEST_IMAGE", "v2", ["app", "other"]),
        ("TEST_REF", "key2", ["app", "other"]),
        ("TEST_ANNOTATION", "two", ["app", "other"]),
        # only a Kubernetes resource leaves out the kompose command
        ("TEST_KOMPOSE", "kompose convert -o /two", ["other"]),
        ("TEST_SECRET", "second-secret", []),
    ],
)
def test_a_change_to_a_partly_sensitive_definition(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str, dependents: List[str]
) -> None:
    saved, ran = deploy(ENSEMBLE, "pw")
    assert sorted(ran) == ["app", "host", "other"]
    assert deploy(saved, "pw")[1] == []

    monkeypatch.setenv(name, value)
    saved, ran = deploy(saved, "pw")
    # a changed secret isn't detected; the app is checked again after its host runs
    assert sorted(ran) == ([] if name == "TEST_SECRET" else sorted(["host"] + dependents))
    for _ in range(2):
        saved, ran = deploy(saved, "pw")
        assert ran == []


def test_only_the_definition_of_a_kubernetes_resource_is_digested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = digests(deploy(ENSEMBLE, "pw")[0], "pw")
    assert {name: keys for name, (keys, _) in first.items()} == {
        "host": "image,ref,kompose,annotation",
        "app": ":::app::definition",
        # another configurator compares the rest of a partly sensitive value too
        "other": "settings,:::other::definition,:::host::definitions",
    }
    monkeypatch.setenv("TEST_SECRET", "second-secret")
    assert digests(deploy(ENSEMBLE, "pw")[0], "pw") == first
    monkeypatch.setenv("TEST_IMAGE", "v2")
    assert digests(deploy(ENSEMBLE, "pw")[0], "pw")["app"] != first["app"]


def test_without_a_vault_password_the_definition_is_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its secrets reload as "<<REDACTED>>", which a rerun would apply."""
    saved, ran = deploy(ENSEMBLE, None)
    assert digests(saved, None)["app"] == ("", "")
    monkeypatch.setenv("TEST_IMAGE", "v2")
    saved, ran = deploy(saved, None)
    assert ran == ["host"]
    assert deploy(saved, None)[1] == []


@pytest.mark.parametrize("password", ["pw", None])
def test_a_secret_deployed_before_it_had_an_env_digest_is_updated(
    password: Optional[str],
) -> None:
    saved, ran = deploy(ENSEMBLE, password)
    implementation = "configure: {implementation: ReadsDefinition"
    assert saved.count(implementation) == 1
    saved = saved.replace(implementation, implementation + ", inputs: {env_digest: run-1}")
    saved, ran = deploy(saved, password)
    assert ran == ["app"]
    assert deploy(saved, password)[1] == []
    assert deploy(saved.replace("run-1", "run-2"), password)[1] == ["app"]


def test_a_definition_digested_with_a_password_isnt_rerun_without_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved, ran = deploy(ENSEMBLE, "pw")
    assert deploy(saved, "pw")[1] == []
    # the ensemble saved its values encrypted, so load them without decrypting
    assert deploy(saved, None)[1] == []


class ReadsContainerConfigurator(KomposeConfigurator):
    """Reads its inputs as Kompose does, without running it."""

    def render(self, task: TaskView) -> None:
        for name in ("container", "env", "overlays", "labels"):
            task.inputs.get_copy(name)

    def run(self, task: TaskView):
        yield task.done(True, True)

    def get_generator(self, task: TaskView):
        return self.run(task)


CONTAINER_ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
metadata:
  uri: https://example.com/test.git#:ensemble.yaml
spec:
  service_template:
    node_types:
      Host:
        derived_from: tosca:Root
        interfaces:
          Standard:
            operations:
              configure:
                implementation: ReadsContainer
                inputs:
                  labels: {a: b}
                  container:
                    image: {get_env: TEST_IMAGE}
                    command: ["--password", {get_env: TEST_SECRET}]
                    environment:
                      LOG_LEVEL: {get_env: TEST_REF}
                      PASSWORD: {eval: {sensitive: {get_env: TEST_SECRET}}}
                      URL: {eval: {concat: ["pg://u:", {eval: {sensitive: {get_env: TEST_SECRET}}}, "@db"]}}
    topology_template:
      node_templates:
        host: {type: Host}
"""


@pytest.mark.parametrize(
    "name, value, reruns",
    [
        ("TEST_IMAGE", "v2", True),
        ("TEST_REF", "debug", True),
        ("TEST_SECRET", "second-secret", False),
    ],
)
def test_a_change_beside_a_secret_in_a_container(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str, reruns: bool
) -> None:
    saved, ran = deploy(CONTAINER_ENSEMBLE, "pw")
    assert ran == ["host"]
    first = digests(saved, "pw")["host"]
    assert sorted(first[0].split(",")) == ["container", "labels"]
    assert deploy(saved, "pw")[1] == []

    monkeypatch.setenv(name, value)
    # the digest doesn't depend on the secret, marked or not
    assert (digests(deploy(CONTAINER_ENSEMBLE, "pw")[0], "pw")["host"] == first) != reruns
    saved, ran = deploy(saved, "pw")
    assert ran == (["host"] if reruns else [])
    assert deploy(saved, "pw")[1] == []


def test_a_container_that_cant_be_compared_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    saved, ran = deploy(CONTAINER_ENSEMBLE, None)
    assert digests(saved, None)["host"][0] == "labels"
    monkeypatch.setenv("TEST_IMAGE", "v2")
    caplog.clear()
    assert deploy(saved, None)[1] == []
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert [w for w in warnings if "Can't tell if container changed for \"host\"" in w]

    # one that can be compared doesn't warn
    saved, ran = deploy(CONTAINER_ENSEMBLE, "pw")
    caplog.clear()
    assert deploy(saved, "pw")[1] == []
    assert "Can't tell if" not in caplog.text


class RendersKomposeConfigurator(KomposeConfigurator):
    """Renders as Kompose does, without deploying what it rendered."""

    def run(self, task: TaskView):
        yield task.done(True, True)


@pytest.fixture
def kompose_stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Put a ``kompose`` that converts nothing first on PATH."""
    stub = tmp_path / "bin" / "kompose"
    stub.parent.mkdir()
    stub.write_text('#!/bin/sh\nif [ "$1" = version ]; then echo 1.38.0; fi\n')
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub.parent}{os.pathsep}{os.environ['PATH']}")


# templates that evaluate to a new map, not one of the template's maps
RENDERED_INPUTS = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
metadata:
  uri: https://example.com/test.git#:ensemble.yaml
spec:
  service_template:
    node_types:
      Host:
        derived_from: tosca:Root
        properties:
          labels:
            type: map
            default: {my.label: value, kompose.service.healthcheck.liveness.tcp_port: null}
          overlays: {type: map, default: {Deployment: {metadata: {labels: {a: b}}}}}
          compose:
            type: map
            default:
              services:
                app: {image: "wordpress:6", ports: ["80:80"], pull_policy: missing}
        interfaces:
          Standard:
            operations:
              configure:
                implementation: RendersKompose
                inputs:
                  labels: "{{ SELF.labels | combine({}) }}"
                  overlays: "{{ SELF.overlays | combine({}) }}"
                  ingress_extras: "{{ {'metadata': {'labels': {'c': 'd'}}} }}"
                  expose: true
%s
    topology_template:
      node_templates:
        host: {type: Host}
"""

CONTAINER_INPUT = """
                  container: "{{ SELF.compose.services.app | combine({}) }}"
"""

FILES_INPUT = """
                  files: "{{ {'docker-compose.yml': SELF.compose | combine({}, recursive=True)} }}"
"""

# a template's map that holds one of the template's maps
NESTED_FILES_INPUT = """
                  files: "{{ {'docker-compose.yml': SELF.compose} }}"
"""

FILES_MAP_INPUT = """
                  files:
                    docker-compose.yml:
                      services:
                        app: {image: "wordpress:6", ports: ["80:80"], pull_policy: missing}
"""


@pytest.mark.parametrize(
    "compose_input",
    [CONTAINER_INPUT, FILES_INPUT, NESTED_FILES_INPUT, FILES_MAP_INPUT],
    ids=["container", "files", "nested-files", "files-map"],
)
def test_kompose_doesnt_change_its_inputs(kompose_stub: None, compose_input: str) -> None:
    saved, ran = deploy(RENDERED_INPUTS % compose_input, None)
    assert ran == ["host"]
    inputs = make_yaml(make_vault(None)).load(saved)["changes"][0]["inputs"]
    assert inputs["labels"] == {"my.label": "value", "kompose.service.healthcheck.liveness.tcp_port": None}
    assert inputs["overlays"] == {"Deployment": {"metadata": {"labels": {"a": "b"}}}}
    service = {"image": "wordpress:6", "ports": ["80:80"], "pull_policy": "missing"}
    if "container" in inputs:
        assert inputs["container"] == service
    else:
        assert inputs["files"] == {"docker-compose.yml": {"services": {"app": service}}}
    assert deploy(saved, None)[1] == []


def test_an_ensemble_deployed_before_extra_containers_doesnt_warn(
    kompose_stub: None, caplog: pytest.LogCaptureFixture
) -> None:
    saved, ran = deploy(RENDERED_INPUTS % CONTAINER_INPUT, None)
    assert ran == ["host"]
    before = "expose: true\n"
    assert saved.count(before) == 2  # the operation's and the change record's
    added = before + " " * 18 + "extra_containers: %s\n"
    caplog.clear()
    assert deploy(saved.replace(before, added % "null", 1), None)[1] == []
    assert "Can't tell if" not in caplog.text
    assert deploy(saved.replace(before, added % "[{image: busybox}]", 1), None)[1] == []
    assert "Can't tell if extra_containers changed" in caplog.text


APPLIES = """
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
          default_for: ANY
          type: unfurl.relationships.ConnectsTo.K8sCluster
          properties:
            context: no-such-context
            namespace: octest-redacted
      node_templates:
        resource:
          type: %s
          properties:
            name: resource
            %s
"""
CONFIG_MAP = "definition: {apiVersion: v1, kind: ConfigMap, data: {key: '%s'}}"


@pytest.mark.parametrize(
    "type, properties, refused",
    [
        ("unfurl.nodes.K8sResource", CONFIG_MAP % "value", False),
        ("unfurl.nodes.K8sResource", CONFIG_MAP % "<<REDACTED>>", True),
        ("unfurl.nodes.K8sResource", CONFIG_MAP % "postgres://u:<<REDACTED>>@db", True),
        ("unfurl.nodes.K8sSecretResource", "data: {password: value}", False),
        ("unfurl.nodes.K8sSecretResource", "data: {password: <<REDACTED>>}", True),
    ],
)
def test_a_definition_with_redacted_text_isnt_applied(
    type: str, properties: str, refused: bool, caplog: pytest.LogCaptureFixture
) -> None:
    job = Runner(YamlManifest(APPLIES % (type, properties))).run(JobOptions(dryrun=True))
    # the job stops before it runs any task
    assert ('can\'t apply "resource"' in caplog.text) == refused
    assert bool(job.workDone) != refused, job.summary()
    assert (job.status == Status.error) == refused, job.summary()


def test_a_resource_with_redacted_text_is_deleted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ensemble = APPLIES % ("unfurl.nodes.K8sResource", CONFIG_MAP % "<<REDACTED>>")
    ensemble += """
status:
  instances:
    resource:
      template: resource
      created: true
      readyState: {local: ok, state: started}
"""
    job = Runner(YamlManifest(ensemble)).run(JobOptions(dryrun=True, workflow="undeploy"))
    assert [t.configSpec.operation for t in job.workDone.values()] == ["delete"], caplog.text
    assert "can't apply" not in caplog.text
