"""An environment's instance replaces an imported "default" template with the same name."""

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from unfurl import DefaultNames
from unfurl.job import JobOptions, Runner
from unfurl.localenv import LocalEnv
from unfurl.support import Status
from unfurl.to_json import to_deployment, to_environments
from unfurl.util import UnfurlValidationError
from unfurl.yamlloader import yaml

LIB_URL = "https://unfurl.test/lib.git"

LIB = """
from typing import Dict, Union
import tosca
import unfurl
from unfurl.configurators.shell import ShellConfigurator

class Ingress(tosca.nodes.Root):
    annotations: Dict[str, str] = tosca.DEFAULT

    def configure(self, **kw):
        return ShellConfigurator(command="echo {{ SELF.annotations | to_json | quote }}")

class SpecialIngress(Ingress):
    pass

default_ingress = Ingress("default_ingress", _directives=["default"], annotations={})

class Host(tosca.nodes.Root):
    ingress: Union[Ingress, None] = tosca.Requirement(default=default_ingress)
"""

NESTED = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
imports:
  - file: lib.py
node_types:
  Component:
    derived_from: tosca.nodes.Root
topology_template:
  substitution_mappings:
    node_type: Component
  node_templates:
    inner: {type: Host}
"""


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "lib.py").write_text(LIB)
    (lib / "nested.yaml").write_text(NESTED)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "x"]):
        subprocess.run([*git, *args], cwd=lib, check=True)
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.file://{lib}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", LIB_URL)
    path = tmp_path / "project"
    path.mkdir()
    for args in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run([*git, *args], cwd=path, check=True)
    return path


def write_environment(
    project: Path,
    type_name: str = "k8s.Ingress",
    issuer: str = "one",
    connection: bool = False,
    **instance: Any,
) -> None:
    ingress = dict(type=type_name, properties=dict(annotations=dict(issuer=issuer)))
    environment: Dict[str, Any] = dict(
        repositories=dict(lib=dict(url=LIB_URL)),
        imports=[
            dict(file="lib.py", repository="lib", namespace_prefix="k8s"),
            dict(file="tosca_plugins/k8s.yaml", repository="unfurl", namespace_prefix="k8s"),
        ],
        instances=dict(
            default_ingress={**ingress, **instance},
            unrelated=dict(type="k8s.Missing"),
        ),
    )
    if connection:
        environment["connections"] = dict(
            primary_provider=dict(type="k8s.unfurl.relationships.ConnectsTo.K8sCluster")
        )
    config = dict(
        apiVersion="unfurl/v1.0.0",
        kind="Project",
        ensembles=[dict(file="ensemble.yaml", environment="production")],
        environments=dict(production=environment),
    )
    (project / DefaultNames.LocalConfig).write_text(json.dumps(config))


def write_ensemble(project: Path, file: str = "lib.py", **templates: dict) -> None:
    ensemble = dict(
        apiVersion="unfurl/v1.0.0",
        kind="Ensemble",
        spec=dict(
            service_template=dict(
                repositories=dict(lib=dict(url=LIB_URL)),
                imports=[dict(file=file, repository="lib")],
                topology_template=dict(node_templates=templates or dict(app=dict(type="Host"))),
            )
        ),
    )
    (project / "ensemble.yaml").write_text(json.dumps(ensemble))


def get_ingress(project: Path) -> Tuple[str, Dict[str, str]]:
    """The type and annotations of the template that the app's requirement finds."""
    tosca = LocalEnv(str(project), homePath="").get_manifest().tosca
    assert tosca and tosca.topology
    assert "unrelated" not in tosca.topology.node_templates
    requirement = tosca.topology.node_templates["app"].get_requirement("ingress")
    assert requirement and requirement.relationship and requirement.relationship.target
    target = requirement.relationship.target
    return target.type, dict(target.properties["annotations"])


@pytest.mark.parametrize("connection", [True, False])
@pytest.mark.parametrize("type_name", ["k8s.Ingress", "k8s.SpecialIngress"])
def test_an_environment_s_instance_replaces_a_default(
    project: Path, type_name: str, connection: bool
) -> None:
    write_ensemble(project)
    write_environment(project, type_name, connection=connection)
    assert get_ingress(project) == (type_name, {"issuer": "one"})


def test_other_templates_are_kept(project: Path) -> None:
    write_environment(project)
    own = dict(type="Ingress", properties=dict(annotations=dict(issuer="own")))
    write_ensemble(project, app=dict(type="Host"), default_ingress=own)
    assert get_ingress(project) == ("Ingress", {"issuer": "own"})

    # an instance shared by another ensemble isn't a template
    write_ensemble(project)
    write_environment(project, imported="other:default_ingress")
    assert get_ingress(project) == ("Ingress", {})


@pytest.mark.parametrize(
    "type_name, message",
    [
        ("k8s.Missing", 'No definition for type "k8s.Missing"'),
        ("tosca.nodes.Root", 'must be of type "Ingress@'),
    ],
)
def test_an_invalid_instance_stops_the_load(
    project: Path, type_name: str, message: str
) -> None:
    write_ensemble(project)
    write_environment(project, type_name)
    with pytest.raises(UnfurlValidationError, match=message):
        get_ingress(project)


@pytest.mark.parametrize("nested", [False, True])
def test_deploying_an_environment_s_instance(project: Path, nested: bool) -> None:
    """A change to the environment is deployed, and isn't saved in the ensemble."""
    if nested:
        write_ensemble(project, "nested.yaml", app=dict(type="Component", directives=["substitute"]))
    else:
        write_ensemble(project)
    ensemble = project / "ensemble.yaml"
    spec = yaml.load(ensemble.read_text())["spec"]

    def deploy() -> List[Optional[str]]:
        manifest = LocalEnv(str(project), homePath="").get_manifest()
        job = Runner(manifest).run(JobOptions(skip_save="never"))
        assert job.status == Status.ok, job.summary()
        assert yaml.load(ensemble.read_text())["spec"] == spec
        return [
            task.result.result["stdout"].strip()
            for task in job.workDone.values()
            if task.target.name == "default_ingress" and task.result and task.result.result
        ]

    write_environment(project, issuer="one")
    assert deploy() == ['{"issuer": "one"}']
    assert deploy() == []
    write_environment(project, issuer="two")
    assert deploy() == ['{"issuer": "two"}']


def test_exports(project: Path) -> None:
    write_ensemble(project)
    write_environment(project)
    exported = to_deployment(LocalEnv(str(project), homePath="", overrides=dict(safe_mode=True)))
    ingress = exported["ResourceTemplate"]["default_ingress"]
    assert ingress["visibility"] == "hidden"
    assert ingress["properties"] == [dict(name="annotations", value=dict(issuer="one"))]
    environments = to_environments(LocalEnv(str(project), homePath=""))["DeploymentEnvironment"]
    instance = environments["production"]["instances"]["default_ingress"]
    assert instance["properties"] == [dict(name="annotations", value=dict(issuer="one"))]
