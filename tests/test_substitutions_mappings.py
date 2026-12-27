import json
import os
from pathlib import Path
from typing import List, Optional

import pytest
from click.testing import CliRunner
from unfurl.__main__ import cli
from unfurl.job import Job, JobOptions, Runner
from unfurl.runtime import NodeInstance
from unfurl.support import Status
from unfurl.to_json import to_deployment
from unfurl.yamlmanifest import YamlManifest
from unfurl.localenv import LocalEnv
from .utils import init_project, run_job_cmd, run_cmd

#### Behavior notes ###
## properties on the substituted template in the outer topology set/override the inner template's properties
## substitution property mappings (the nested topology's inputs) of only apply to the synthesized _substitution_mapping template
## validation happens on the inner template, not the outer template
## plan creates TopologyInstance and sets shadow if node has substitute directive
## note: Plan.create_shadow_instance() sets "imported"
# serialization save nested topologies inside a "substitution" section of an instance, e.g.:
# foo:
#   type: blah
#   properties: ...
#   substitution:
#     inputs:
#     outputs:
#     instances:
#      omit children that shadow outer template

ensemble = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - file: ./nested1.yaml
    topology_template:
      node_templates:
        external:
          type: nodes.Test
          properties:
            outer: outer

        nested1:
          type: Nested
          directives:
          - substitute
          properties:
            foo: bar
          requirements:
            - host: external
          # XXX test that this overrides the nested default connection and the global default connection":
          #   - cluster:
          #       relationship:
          #          type: unfurl.relationships.ConnectsTo.Ansible
          #          default_for: SELF

        # creates a copy of the nested topology's templates
        nested2:
          type: Nested
          directives:
          - substitute
          properties:
            foo: baz
          requirements:
            - host: external

        cluster:  # test that its default connection is visible to the nested topologies
          type: tosca:Root
          requirements:
            - defaultconnection:
                relationship:
                  type: unfurl.relationships.ConnectsTo.Ansible
                  default_for: tosca.nodes.Root

"""

ensemble_with_root = (
    ensemble
    + """
        the_app:
          type: NestedApp
          directives: []
          properties: {}
          requirements:
          - nested:
              node: nested1

      root:
        node: the_app

    node_types:
      NestedApp:
        derived_from: tosca.nodes.Root
        requirements:
          - nested:
              node: Nested

"""
)

nested_import_types = """
node_types:
  nodes.Test:
    derived_from: tosca.nodes.Root
    interfaces:
      Standard:
       operations:
        create:
          implementation: Template
          inputs:
            done:
              status: ok

  Nested:
    derived_from: tosca.nodes.Root
    properties:
      foo:
        type: string
    attributes:
      nested_attribute:
        type: string
        required: false
    requirements:
      - host:
          relationship: unfurl.relationships.ConfiguringHostedOn
    interfaces:
      Standard:
       operations:
        create:
          implementation: Template
          inputs:
            resultTemplate:
              attributes:
                nested_attribute:
                  eval: .targets::host::outer
            done:
              status: ok
"""
nested_type_import = (
    nested_import_types
    + """
topology_template:
  substitution_mappings:
    node_type: Nested
"""
)

nested_node_import = (
    nested_import_types
    + """
topology_template:
  substitution_mappings:
    node: nested
  node_templates:
    nested:
      type: Nested
      properties:
        foo: ""
      requirements:
        - dependency: inner
        - host: inner

    inner:
      type: nodes.Test
      properties:
        from_outer: "{{ ROOT.host.outer }}"
        from_outer2:
          eval:
            ::nested::.targets::host::outer
"""
)

ensemble_template_dsl = """\
apiVersion: unfurl/v1.0.0
spec:
  service_template:
    # Declare your TOSCA types and topology here.
    # This include allows you to also declare your TOSCA as Python code:
    +?include: ensemble_template.py
"""


def _assert_status(status: Status, **nested: Status) -> None:
    """Check the saved ensemble's status and the status of its nested topologies."""
    manifest = YamlManifest(localEnv=LocalEnv(".", homePath="./unfurl_home"))
    root = manifest.rootResource
    assert root and root.status == status
    found = {i.name: i.shadow.root.status for i in root.descendants if i.shadow}
    assert found == nested


def test_substitution_with_type():
    cli_runner = CliRunner()
    with cli_runner.isolated_filesystem():
        init_project(
            cli_runner,
            args=["init", "--mono", "--skeleton=aws"],
            env=dict(UNFURL_HOME=""),
        )
        with open("ensemble-template.yaml", "w") as f:
            f.write(ensemble)

        with open("nested1.yaml", "w") as f:
            f.write(nested_type_import)

        manifest = YamlManifest(localEnv=LocalEnv(".", homePath="./unfurl_home"))
        node1 = manifest.tosca.get_template("nested1")
        assert node1
        assert node1.substitution and node1.topology is not node1.substitution
        sub_mapped_node_template = node1.substitution.topology_template.substitution_mappings.sub_mapped_node_template
        assert sub_mapped_node_template and sub_mapped_node_template.name == "nested1"
        assert node1.substitution.substitute_of is node1
        assert sub_mapped_node_template is node1.toscaEntityTemplate
        inner_template = (
            node1.substitution.topology_template.substitution_mappings._node_template
        )
        assert inner_template
        inner_nodespec = node1.substitution.get_node_template(inner_template.name)
        assert inner_nodespec.nested_name == "nested1:_substitution_mapping"
        assert inner_nodespec.get_requirement("host").entity_tpl["node"] == "external", (
            inner_nodespec.get_requirement("host").entity_tpl
        )
        assert node1.get_requirement("host").entity_tpl["node"] == "external", (
            node1.get_requirement("host").entity_tpl
        )
        external = manifest.tosca.get_template("external")
        assert [r.source.name for r in external.relationships] == ["nested1", "nested2"]

        node2 = manifest.tosca.get_template("nested2")
        assert node2
        assert node2.substitution and node2.topology is not node2.substitution
        assert (
            node1.topology is node2.topology
            and node1.substitution is not node2.substitution
        )
        assert node2.substitution.substitute_of is node2
        sub_mapped_node_template = node2.substitution.topology_template.substitution_mappings.sub_mapped_node_template
        assert sub_mapped_node_template and sub_mapped_node_template.name == "nested2"
        result, job, summary = run_job_cmd(cli_runner)
        assert job.json_summary() == {
            "job": {
                "id": "A01110000000",
                "status": "ok",
                "total": 3,
                "ok": 3,
                "error": 0,
                "unknown": 0,
                "skipped": 0,
                "changed": 3,
            },
            "outputs": {},
            "tasks": [
                {
                    "status": "ok",
                    "target": "external",
                    "operation": "create",
                    "template": "external",
                    "type": "nodes.Test",
                    "targetStatus": "ok",
                    "targetState": "created",
                    "changed": True,
                    "configurator": "unfurl.configurators.TemplateConfigurator",
                    "priority": "required",
                    "reason": "add",
                },
                {
                    "status": "ok",
                    "target": "_substitution_mapping",
                    "operation": "create",
                    "template": "_substitution_mapping",
                    "type": "Nested",
                    "targetStatus": "ok",
                    "targetState": "created",
                    "changed": True,
                    "configurator": "unfurl.configurators.TemplateConfigurator",
                    "priority": "required",
                    "reason": "add",
                },
                {
                    "status": "ok",
                    "target": "_substitution_mapping",
                    "operation": "create",
                    "template": "_substitution_mapping",
                    "type": "Nested",
                    "targetStatus": "ok",
                    "targetState": "created",
                    "changed": True,
                    "configurator": "unfurl.configurators.TemplateConfigurator",
                    "priority": "required",
                    "reason": "add",
                },
            ],
        }
        # print("plan", job._json_plan_summary(True))
        # with open("ensemble/ensemble.yaml") as f:
        #     print(f.read())
        _assert_status(Status.ok, nested1=Status.ok, nested2=Status.ok)
        manifest2 = YamlManifest(localEnv=LocalEnv(".", homePath="./unfurl_home"))
        nested_root_node = manifest2.rootResource.find_instance(
            "nested2:_substitution_mapping"
        )
        assert nested_root_node
        assert nested_root_node.root is not manifest2.rootResource
        assert (
            len(
                nested_root_node.get_default_relationships(
                    "unfurl.relationships.ConnectsTo.Ansible"
                )
            )
            == 1
        )

        expected = ["root", "external", "nested1", "nested2", "cluster"]
        assert expected == [
            i.name for i in manifest2.rootResource.get_self_and_descendants()
        ]
        assert (
            "outer"
            == manifest2.rootResource.find_instance("nested1").attributes[
                "nested_attribute"
            ]
        )
        jsonExport = to_deployment(manifest2.localEnv)
        nested_type = [
            v
            for (t, v) in jsonExport["ResourceType"].items()
            if t.startswith("Nested@")
        ][0]
        assert nested_type["directives"] == ["substitute"]
        assert list(jsonExport["Resource"]) == [
            "external",
            "nested1",
            "nested2",
            "cluster",
        ]


def test_substitution_with_node():
    cli_runner = CliRunner()
    tmp_base = os.getenv("UNFURL_TEST_TMPDIR")
    with cli_runner.isolated_filesystem(tmp_base) as tmp:
        print(tmp)
        init_project(
            cli_runner,
            args=["init", "--mono", "--skeleton=aws"],
            env=dict(UNFURL_HOME=""),
        )
        with open("ensemble-template.yaml", "w") as f:
            f.write(ensemble)

        with open("nested1.yaml", "w") as f:
            f.write(nested_node_import)

        # convert to python so we can test that too
        run_cmd(
            cli_runner,
            ["export", "--format", "python", "ensemble-template.yaml"],
            True,
            dict(UNFURL_EXPORT_PYTHON_STYLE="concise", UNFURL_LOGGING="trace"),
        )
        # print(open("ensemble_template.py").read())
        with open("ensemble-template.yaml", "w") as f:
            f.write(ensemble_template_dsl)

        manifest = YamlManifest(localEnv=LocalEnv(".", homePath="./unfurl_home"))
        node1 = manifest.tosca.get_template("nested1")
        assert node1
        assert node1.substitution and node1.topology is not node1.substitution
        sub_mapped_node_template = node1.substitution.topology_template.substitution_mappings.sub_mapped_node_template
        assert sub_mapped_node_template and sub_mapped_node_template.name == "nested1"
        assert node1.substitution.substitute_of is node1
        assert sub_mapped_node_template is node1.toscaEntityTemplate
        inner_template = (
            node1.substitution.topology_template.substitution_mappings._node_template
        )
        assert inner_template
        inner_nodespec = node1.substitution.get_node_template(inner_template.name)
        assert inner_nodespec.nested_name == "nested1:nested"
        assert inner_nodespec.get_requirement("host").entity_tpl["node"] == "external"
        assert node1.get_requirement("host").entity_tpl["node"] == "external"
        external = manifest.tosca.get_template("external")
        assert [r.source.name for r in external.relationships] == ["nested1", "nested2"]

        result, job, summary = run_job_cmd(cli_runner)
        assert job.json_summary()["job"] == {
            "id": "A01110000000",
            "status": "ok",
            "total": 5,
            "ok": 5,
            "error": 0,
            "unknown": 0,
            "skipped": 0,
            "changed": 5,
        }

        nested_root_node = job.rootResource.find_instance("nested1:inner")
        assert nested_root_node
        assert nested_root_node.root is not job.rootResource
        assert nested_root_node.query(".apex::.all::cluster")
        assert not nested_root_node.query("::cluster")
        assert nested_root_node.query(":::cluster")
        assert (
            len(
                nested_root_node.get_default_relationships(
                    "unfurl.relationships.ConnectsTo.Ansible"
                )
            )
            == 1
        )

        # test serialization and loading:
        _assert_status(Status.ok, nested1=Status.ok, nested2=Status.ok)
        manifest2 = YamlManifest(localEnv=LocalEnv(".", homePath="./unfurl_home"))

        inner = manifest2.rootResource.find_instance(":nested1:inner")
        assert inner
        assert inner.attributes["from_outer2"] == "outer"
        assert inner.attributes["from_outer"] == "outer"
        assert inner.nested_key == ":::nested1:inner"
        assert inner == manifest2.rootResource.query(inner.nested_key)
        assert inner == inner.query(inner.nested_key)

        inner2 = manifest2.rootResource.find_instance("nested2:nested")
        assert inner2
        assert inner2.nested_key == ":::nested2:nested"
        assert inner2 == manifest2.rootResource.query(inner2.nested_key)
        assert inner2 == inner2.query(inner2.nested_key)
        assert inner2.parent.nested_key == ":::nested2:root"
        assert inner2.parent == manifest2.rootResource.query(":::nested2:root")

        expected = ["root", "external", "nested1", "nested2", "cluster"]
        assert expected == [
            i.name for i in manifest2.rootResource.get_self_and_descendants()
        ]
        assert (
            "outer"
            == manifest2.rootResource.find_instance("nested1").attributes[
                "nested_attribute"
            ]
        )
        jsonExport = to_deployment(manifest2.localEnv)
        nested_type = [
            v
            for (t, v) in jsonExport["ResourceType"].items()
            if t.startswith("Nested@")
        ][0]
        assert nested_type["directives"] == ["substitute"]
        assert list(jsonExport["Resource"]) == [
            "external",
            "nested1",
            "nested1:inner",
            "nested2",
            "nested2:inner",
            "cluster",
        ]


nested_with_placeholder_import = """
node_types:
  nodes.Test:
    derived_from: tosca.nodes.Root
    interfaces:
      Standard:
       operations:
        create:
          implementation: Template
          inputs:
            done:
              status: ok

  NestedWithPlaceHolder:
    derived_from: tosca:Root
    requirements:
    - placeholder:
        node: placeholder
    interfaces:
      Standard:
       operations:
        create:
          implementation: Template
          inputs:
            done:
              status: ok

topology_template:
  substitution_mappings:
    node_type: NestedWithPlaceHolder

  node_templates:
    placeholder:
      type: nodes.Test
      directives:
      - default

    inner:
      type: nodes.Test
      requirements:
        - host: placeholder
"""

replaceholder_ensemble = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - file: ./nested1.yaml
    topology_template:
      node_templates:
        replacement:
          type: nodes.Test
          # XXX plan should create this instance despite this directive
          # directives:
          # - dependent

        nested1:
          type: NestedWithPlaceHolder
          directives:
          - substitute
          requirements:
            - placeholder: replacement
"""


def test_replace_placeholder():
    cli_runner = CliRunner()
    with cli_runner.isolated_filesystem():
        init_project(
            cli_runner,
            args=["init", "--mono", "--skeleton=aws"],
            env=dict(UNFURL_HOME=""),
        )
        with open("ensemble-template.yaml", "w") as f:
            f.write(replaceholder_ensemble)

        with open("nested1.yaml", "w") as f:
            f.write(nested_with_placeholder_import)

        manifest = YamlManifest(localEnv=LocalEnv(".", homePath="./unfurl_home"))
        node1 = manifest.tosca.get_template("nested1")
        assert node1 and node1.substitution and node1.topology is not node1.substitution
        inner_nodespec = node1.substitution.get_node_template("inner")
        assert inner_nodespec
        assert (
            inner_nodespec.get_requirement("host").relationship.target.name
            == "replacement"
        )
        # verify inner matches with external not placeholder

        result, job, summary = run_job_cmd(cli_runner, print_result=True)
        inner = job.rootResource.find_instance("nested1:inner")
        assert inner
        assert inner.query(".targets::host::.name") == "replacement"
        replacement = job.rootResource.find_instance("replacement")
        assert replacement
        assert replacement.query(".sources::host::.name") == "inner"

        assert summary["job"] == {
            "id": "A01110000000",
            "status": "ok",
            "total": 2,
            "ok": 2,
            "error": 0,
            "unknown": 0,
            "skipped": 0,
            "changed": 2,
        }

        # # test serialization and loading:
        _assert_status(Status.ok, nested1=Status.ok)
        manifest2 = YamlManifest(localEnv=LocalEnv(".", homePath="./unfurl_home"))
        inner = manifest2.rootResource.find_instance("nested1:inner")
        assert inner
        assert inner.query(".targets::host::.name") == "replacement"
        replacement = manifest2.rootResource.find_instance("replacement")
        assert replacement
        assert replacement.query(".sources::host::.name") == "inner"


def test_substitution_plan():
    cli_runner = CliRunner()
    with cli_runner.isolated_filesystem():
        init_project(
            cli_runner,
            args=["init", "--mono", "--skeleton=aws"],
            env=dict(UNFURL_HOME=""),
        )
        with open("ensemble-template.yaml", "w") as f:
            f.write(ensemble_with_root)

        with open("nested1.yaml", "w") as f:
            f.write(nested_node_import)

        manifest = YamlManifest(localEnv=LocalEnv(".", homePath="./unfurl_home"))
        node1 = manifest.tosca.get_template("nested1")
        assert node1 and node1.substitution and node1.topology is not node1.substitution
        inner_nodespec = node1.substitution.get_node_template("inner")
        assert inner_nodespec
        result, job, summary = run_job_cmd(cli_runner, print_result=True)
        assert job.json_summary()["job"] == {
            "id": "A01110000000",
            "status": "ok",
            "total": 3,
            "ok": 3,
            "error": 0,
            "unknown": 0,
            "skipped": 0,
            "changed": 3,
        }
        # nothing requires nested2
        _assert_status(Status.ok, nested1=Status.ok, nested2=Status.unknown)


def test_failed_nested_instance():
    cli_runner = CliRunner()
    with cli_runner.isolated_filesystem():
        init_project(
            cli_runner,
            args=["init", "--mono", "--skeleton=aws"],
            env=dict(UNFURL_HOME=""),
        )
        with open("ensemble-template.yaml", "w") as f:
            f.write(ensemble)
        before, after = nested_type_import.rsplit("status: ok", 1)
        with open("nested1.yaml", "w") as f:
            f.write(before + "status: error" + after)

        run_cmd(cli_runner, ["deploy", "--approve", "--dirty=ok"])
        _assert_status(Status.error, nested1=Status.error, nested2=Status.error)


_DELETABLE = """
        stop:
          implementation: Template
          inputs: {done: {status: pending}}
        delete:
          implementation: Template
          inputs: {done: {status: absent}}
        create:
"""


@pytest.fixture
def nested_project(request: pytest.FixtureRequest):
    """A deployed ensemble with two copies of a nested topology whose nodes can be deleted."""
    cli_runner = CliRunner()
    with cli_runner.isolated_filesystem():
        init_project(
            cli_runner,
            args=["init", "--mono", "--skeleton=aws"],
            env=dict(UNFURL_HOME=""),
        )
        Path("ensemble-template.yaml").write_text(getattr(request, "param", ensemble))
        operations = _DELETABLE.lstrip("\n")
        nested = nested_node_import.replace("        create:\n", operations)
        Path("nested1.yaml").write_text(nested)
        assert _run_tasks("deploy")
        yield


def _run_tasks(*args: str) -> List[str]:
    """Run a job and return its tasks, e.g. "nested1:inner delete"."""
    result = CliRunner(mix_stderr=False).invoke(
        cli, ["--home", "", *args, "--approve", "--dirty=ok", "--output=json"]
    )
    assert result.exit_code == 0, result.stderr
    tasks = json.loads(result.stdout)["tasks"]
    return [f"{task['target']} {task['operation']}" for task in tasks]


_DELETE_NESTED = ["nested delete", "inner delete"]


@pytest.mark.parametrize("cached", [True, False])
def test_teardown_deletes_nested_instances_before_their_host(nested_project, cached: bool):
    if not cached:
        with open("nested1.yaml", "a") as f:
            f.write("# changed, so the ensemble is parsed again\n")
    assert _run_tasks("teardown") == [*_DELETE_NESTED, *_DELETE_NESTED, "external delete"]
    _assert_status(Status.absent, nested1=Status.absent, nested2=Status.absent)
    assert len(_run_tasks("deploy")) == 5
    _assert_status(Status.ok, nested1=Status.ok, nested2=Status.ok)


@pytest.mark.parametrize("nested_project", [ensemble_with_root], indirect=True)
def test_teardown_with_an_unused_nested_topology(nested_project):
    assert _run_tasks("teardown") == [*_DELETE_NESTED, "external delete"]
    _assert_status(Status.absent, nested1=Status.absent, nested2=Status.unknown)


def test_a_plan_names_the_topology_of_nested_instances(nested_project):
    args = ["--home", "", "plan", "--workflow=undeploy", "--output=json"]
    result = CliRunner(mix_stderr=False).invoke(cli, args)
    assert result.exit_code == 0, result.stderr
    names = [node["instance"] for node in json.loads(result.stdout)]
    assert names == ["nested1:nested", "nested1:inner", "nested2:nested", "nested2:inner", "external"]


def test_teardown_one_nested_topology(nested_project):
    assert _run_tasks("teardown", "--instance", "nested1") == _DELETE_NESTED
    _assert_status(Status.ok, nested1=Status.absent, nested2=Status.ok)


def test_a_protected_nested_instance_keeps_its_host(nested_project):
    path = Path("nested1.yaml")
    inner = "    inner:\n      type: nodes.Test\n"
    text = path.read_text()
    assert inner in text
    path.write_text(text.replace(inner, inner + "      directives: [protected]\n"))
    assert _run_tasks("teardown") == ["nested delete", "nested delete"]


def test_prune_keeps_nested_instances(nested_project):
    assert _run_tasks("deploy", "--prune") == []
    _assert_status(Status.ok, nested1=Status.ok, nested2=Status.ok)


def test_a_removed_nested_topology_keeps_its_host(nested_project):
    path = Path("ensemble-template.yaml")
    text = path.read_text()
    start, end = text.index("        # creates a copy"), text.index("        cluster:")
    path.write_text(text[:start] + text[end:])
    assert _run_tasks("teardown") == _DELETE_NESTED
    _assert_status(Status.ok, nested1=Status.absent)
    manifest = YamlManifest(localEnv=LocalEnv(".", homePath="./unfurl_home"))
    assert manifest.rootResource
    names = [left.name for left in manifest.rootResource.get_all_leftovers()]
    assert names == ["nested2:inner", "nested2:nested"]
    path.write_text(text)
    args = [arg for name in names for arg in ("--instance", name)]
    assert _run_tasks("teardown", *args) == _DELETE_NESTED


def test_a_node_removed_from_a_nested_topology_keeps_its_host(nested_project):
    path = Path("nested1.yaml")
    text = path.read_text()
    path.write_text(
        text[: text.index("    inner:\n")].replace("inner", "other")
        + "    other: {type: tosca:Root}\n"
    )
    assert _run_tasks("teardown") == ["nested delete", "nested delete"]
    _assert_status(Status.ok, nested1=Status.ok, nested2=Status.ok)


def test_stop_reaches_nested_instances(nested_project):
    tasks = _run_tasks("stop")
    assert tasks == ["nested stop", "inner stop"] * 2 + ["external stop"]


attribute_access_ensemble = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - file: ./nested1.yaml

    topology_template:
      node_templates:
        nested1:
          type: NestedApp
          directives:
          - substitute
          requirements:
            - db: external
            # replace dockerhost in nested topology:
            - dockerhost: containerhost

        containerhost:
          type: ComputeContainerHost

        external:
          type: DBHost
          interfaces:
            Standard:
              operations:
                create:
                  implementation: Template
                  inputs:
                    resultTemplate:
                      attributes:
                        ip_address: 10.10.10.1
                    done:
                      status: ok
      outputs:
        db_host:
          value:
            eval: ::containerhost::user_data::DB_HOST
"""

attribute_access_import = """
node_types:
  DBHost:
    derived_from: tosca.nodes.Root
    attributes:
      ip_address:
        type: string

  ContainerHost:
    derived_from: tosca.nodes.Root

  Container:
    derived_from: tosca.nodes.Root
    properties:
      env:
        type: map
    requirements:
    - host:
        relationship: unfurl.relationships.ConfiguringHostedOn
        node: ContainerHost

  ComputeContainerHost:
    derived_from: ContainerHost
    attributes:
      container_env:
        type: map
        required: false
        default:
          eval: .sources::host::env
    interfaces:
      Standard:
        operations:
          create:
            implementation: Template
            inputs:
              done:
                status: ok
              resultTemplate:
                attributes:
                  user_data: "{{ SELF.container_env }}"

  NestedApp:
    derived_from: tosca.nodes.Root
    requirements:
      - db:
          relationship: unfurl.relationships.Configures
          node: DBHost 
      - container: 
          relationship: unfurl.relationships.Configures
          node: container

topology_template:
  node_templates:
    nested:
      type: NestedApp

    dockerhost:
      type: ContainerHost

    container:
      type: Container
      properties:
        env:
          eval:
            to_env:
              DB_HOST:
                eval:
                  .configured_by::.targets::db::ip_address
      requirements:
        - host:
            node: dockerhost

  substitution_mappings:
    node: nested
"""


def test_attribute_access():
    cli_runner = CliRunner()
    with cli_runner.isolated_filesystem():
        init_project(
            cli_runner,
            args=["init", "--mono", "--skeleton=aws"],
            env=dict(UNFURL_HOME=""),
        )
        with open("ensemble-template.yaml", "w") as f:
            f.write(attribute_access_ensemble)

        with open("nested1.yaml", "w") as f:
            f.write(attribute_access_import)

        manifest = YamlManifest(localEnv=LocalEnv(".", homePath="./unfurl_home"))
        result, job, summary = run_job_cmd(cli_runner, print_result=True)
        assert job.get_outputs() == {"db_host": "10.10.10.1"}
        assert job.json_summary()["job"] == {
            "id": "A01110000000",
            "status": "ok",
            "total": 2,
            "ok": 2,
            "error": 0,
            "unknown": 0,
            "skipped": 0,
            "changed": 2,
        }
        _assert_status(Status.ok, nested1=Status.ok)


environ_project = """
apiVersion: unfurl/v1.0.0
kind: Project
environments:
  defaults:
    variables:
      CONFIGURED_VAR: configured
      DERIVED_VAR:
        get_env: PROCESS_VAR
    locals:
      local_var:
        get_env: PROCESS_VAR
ensembles:
  - file: ensemble.yaml
"""

environ_project_with_connection = environ_project.replace(
    "    locals:",
    """\
      DIGITALOCEAN_TOKEN: configured-token
    connections:
      digitalocean:
        type: unfurl.relationships.ConnectsTo.DigitalOcean
    locals:""",
)

environ_ensemble = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - file: ./nested1.yaml
    topology_template:
      node_templates:
        nested1:
          type: Nested
          directives:
          - substitute
"""

environ_import = """
node_types:
  Nested:
    derived_from: tosca.nodes.Root

  ReadsEnviron:
    derived_from: tosca.nodes.Root
    attributes:
      configured:
        type: string
        required: false
      connection_token:
        type: string
        required: false
    interfaces:
      Standard:
       operations:
        create:
          implementation: Template
          inputs:
            resultTemplate:
              attributes:
                configured:
                  get_env: CONFIGURED_VAR
                connection_token:
                  eval: $connections::digitalocean::DIGITALOCEAN_TOKEN
            done:
              status: ok

topology_template:
  substitution_mappings:
    node: nested
  node_templates:
    nested:
      type: Nested
      requirements:
        - dependency: inner

    inner:
      type: ReadsEnviron
"""


def _load_environ_manifest(project: Path, safe_mode: bool = False) -> YamlManifest:
    return LocalEnv(
        str(project / "ensemble.yaml"),
        homePath="",
        overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True),
    ).get_manifest(safe_mode=safe_mode)


def _nested_inner(manifest: YamlManifest) -> NodeInstance:
    assert manifest.rootResource
    inner = manifest.rootResource.find_instance("nested1:inner")
    assert isinstance(inner, NodeInstance)
    assert inner.root is not manifest.rootResource
    return inner


def _deploy_environ_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project: str = environ_project
) -> Job:
    """Deploy an ensemble with a nested topology and save it to the manifest cache."""
    for name in ("CONFIGURED_VAR", "DERIVED_VAR", "DIGITALOCEAN_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "abort")
    monkeypatch.setenv("PROCESS_VAR", "process-var-1")
    (tmp_path / "unfurl.yaml").write_text(project)
    (tmp_path / "ensemble.yaml").write_text(environ_ensemble)
    (tmp_path / "nested1.yaml").write_text(environ_import)
    job = Runner(_load_environ_manifest(tmp_path)).run(JobOptions(startTime=1))
    assert job and not job.unexpectedAbort, job and job.unexpectedAbort
    return job


def test_nested_task_sees_configured_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _deploy_environ_project(
        tmp_path, monkeypatch, environ_project_with_connection
    )
    assert job.json_summary()["job"]["ok"] == 1, job.json_summary()
    attributes = _nested_inner(job.manifest).attributes
    assert attributes["configured"] == "configured"
    assert attributes["connection_token"] == "configured-token"


def test_cached_nested_topology_sees_changed_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _deploy_environ_project(tmp_path, monkeypatch)
    restored: List[Optional[YamlManifest]] = []
    restore = YamlManifest.restore_from_pickle

    def spy(pickle_path: str, local_env: LocalEnv) -> Optional[YamlManifest]:
        restored.append(restore(pickle_path, local_env))
        return restored[-1]

    monkeypatch.setattr(YamlManifest, "restore_from_pickle", staticmethod(spy))
    monkeypatch.setenv("PROCESS_VAR", "process-var-2")
    manifest = _load_environ_manifest(tmp_path)
    assert len(restored) == 1 and restored[0] is manifest
    inner = _nested_inner(manifest)
    assert inner.query({"get_env": "PROCESS_VAR"}) == "process-var-2"
    assert inner.query({"get_env": "DERIVED_VAR"}) == "process-var-2"
    assert inner.query({"get_env": "CONFIGURED_VAR"}) == "configured"
    assert manifest.rootResource
    assert manifest.rootResource.query({"get_env": "PROCESS_VAR"}) == "process-var-2"
    assert manifest.rootResource.query({"local": "local_var"}) == "process-var-2"


def test_manifest_cache_omits_environment_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UNRELATED_SECRET", "dummy-secret")
    _deploy_environ_project(tmp_path, monkeypatch)
    cache_path = YamlManifest.get_manifest_cache_path(str(tmp_path / "ensemble.yaml"))
    assert b"dummy-secret" not in Path(cache_path).read_bytes()
    assert os.stat(cache_path).st_mode & 0o777 == 0o600


def test_safe_mode_nested_topology_has_no_process_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _deploy_environ_project(tmp_path, monkeypatch)
    inner = _nested_inner(_load_environ_manifest(tmp_path, safe_mode=True))
    assert inner.environ == {}
    assert inner.root.environ == {}
    assert inner.root._environ == {}


# inner records an instance with an inline template, as a Helm release does
recording_import = """
node_types:
  Nested:
    derived_from: tosca.nodes.Root

  Records:
    derived_from: tosca.nodes.Root
    interfaces:
      Standard:
       operations:
        create:
          implementation: Template
          inputs:
            resultTemplate: |
              - name: recorded
                template:
                  type: tosca.nodes.Root
                  RECORDED_REQUIREMENT
                readyState: ok
            done:
              status: ok

topology_template:
  substitution_mappings:
    node: nested
  node_templates:
    nested:
      type: Nested
      requirements:
        - dependency: inner

    inner:
      type: Records
"""


@pytest.mark.parametrize(
    "requirement, status",
    [("", Status.ok), ("requirements: [{host: missing}]", Status.error)],
)
def test_recorded_templates_stay_out_of_the_cached_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requirement: str, status: Status
) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "abort")
    (tmp_path / "unfurl.yaml").write_text(environ_project)
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(environ_ensemble)
    (tmp_path / "nested1.yaml").write_text(
        recording_import.replace("RECORDED_REQUIREMENT", requirement)
    )
    manifest = _load_environ_manifest(tmp_path)
    job = Runner(manifest).run(JobOptions(startTime=1, skip_save=True))
    assert job and not job.unexpectedAbort, job and job.unexpectedAbort
    assert job.status == status, job.summary()
    manifest._save_cache()
    nested = [doc for (_, (path, _)), (doc, *_) in manifest.cache.items() if "nested1" in path]
    assert nested
    for doc in nested:
        assert list(doc["topology_template"]["node_templates"]) == ["nested", "inner"]
    # an unrelated change rebuilds the manifest from the cached documents
    os.utime(ensemble, (1, 1))
    reloaded = _load_environ_manifest(tmp_path)
    assert reloaded is not manifest and reloaded.tosca
    nested1 = reloaded.tosca.get_template("nested1")
    assert nested1 and nested1.substitution
    names = set(nested1.substitution.node_templates)
    assert "inner" in names and "recorded" not in names
