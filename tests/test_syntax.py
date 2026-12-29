import pprint
import unittest
import json
import os.path

from git import Repo
import pytest
from unfurl.yamlmanifest import YamlManifest
from unfurl.util import UnfurlError, UnfurlValidationError
from unfurl.to_json import (
    to_blueprint,
    to_deployment,
    node_type_to_graphql,
    tosca_schema_to_jsonschema,
)
from unfurl.localenv import LocalEnv
from unfurl.planrequests import _find_implementation
from toscaparser.common.exception import TypeMismatchError
from unfurl.job import Runner, JobOptions

from .utils import examples_package_id

EXAMPLES = examples_package_id()


Atlas = f"Atlas@{EXAMPLES}:include-json-ensemble"
SelfHostedMongoDb = f"SelfHostedMongoDb@{EXAMPLES}:include-json-ensemble"

def test_jsonexport():
    # XXX cli(unfurl export)
    basepath = os.path.join(os.path.dirname(__file__), "examples/")

    # loads yaml with with a json include
    local = LocalEnv(basepath + "include-json-ensemble.yaml")
    # verify to_graphql is working as expected
    jsonExport = to_deployment(local)
    # pprint.pprint(jsonExport)
    manifest = local.get_manifest(skip_validation=True, safe_mode=True)
    topology = manifest.tosca.topology

    rel_type = topology.topology_template.find_type("unfurl.relationships.ConnectsTo.AWSAccount")
    assert rel_type and rel_type._source is None
    rel_json = node_type_to_graphql(topology, rel_type, jsonExport["ResourceType"])
    assert "_sourceinfo" not in rel_json
    # not imported, so only added in types call (with root_url and include_all)
    # print( list(jsonExport["ResourceType"]) )
    assert Atlas in jsonExport["ResourceType"], list(jsonExport["ResourceType"])
    assert "_sourceinfo" not in jsonExport["ResourceType"][Atlas]

    # check that subtypes can remove inherited operations if marked not_implemented
    assert jsonExport["ResourceType"][Atlas]["implementations"] == ["configure"]
    # check the types aren't exported if not referenced by a template
    assert SelfHostedMongoDb not in jsonExport["ResourceType"]
    # check that subtypes inherit interface requirements
    assert jsonExport["ResourceType"][Atlas]["implementation_requirements"] == [
        "unfurl.relationships.ConnectsTo.AWSAccount"
    ]

    with open(basepath + "include-json-full.json") as f:
        expected = json.loads(
            f.read().replace("github.com/onecommons/unfurl.git/tests/examples", EXAMPLES)
        )
        # pprint.pprint(jsonExport["ResourceTemplate"])
        assert jsonExport["ResourceTemplate"] == expected["ResourceTemplate"]
        name = "include-json-ensemble.yaml"
        assert name in jsonExport["DeploymentTemplate"], jsonExport[
            "DeploymentTemplate"
        ]
        # test environmentVariableNames export
        deploymentTemplate = jsonExport["DeploymentTemplate"][name]
        assert deploymentTemplate["environmentVariableNames"] == [
            "APP_IMAGE",
            "APP_DOMAIN",
            "HOST_CPUS",
            "HOST_MEMORY",
            "HOST_STORAGE",
            "RESOLVER_CONSOLE_URL",
        ]
        resource = jsonExport["Resource"]["foo.com"]
        assert resource
        # test explicit "export" metadata
        assert resource["attributes"][0]["name"] == "console_url"
        # make sure console_url doesn't also appear here:
        assert not resource["computedProperties"]

    # the manifest the export loaded
    manifest = local.get_manifest(skip_validation=True, safe_mode=True)
    # verify included json was parsed correctly
    app_container = manifest.tosca.topology.node_templates.get("app_container")
    assert app_container and len(app_container.relationships) == 1, app_container and [
        r.source for r in app_container.relationships
    ]

    # assert app_container and len(app_container.instances) == 1, app_container and app_container.instances
    assert app_container.relationships[
        0
    ].source == manifest.tosca.topology.node_templates.get("the_app")

    # XXX verify that saving the manifest preserves the json include

App = f"App@{EXAMPLES}:visibility-metadata-ensemble"
ContainerHost = f"ContainerHost@{EXAMPLES}:visibility-metadata-ensemble"

@pytest.mark.parametrize("export_fn", [to_deployment, to_blueprint])
def test_jsonexport_requirement_visibility(export_fn):
    basepath = os.path.join(os.path.dirname(__file__), "examples/")
    local = LocalEnv(basepath + "visibility-metadata-ensemble.yaml")
    jsonExport = export_fn(local)
    assert jsonExport["ResourceTemplate"]["template1"]["dependencies"], pprint.pformat(
        jsonExport["ResourceTemplate"]["template1"]
    )
    assert (
        jsonExport["ResourceTemplate"]["template1"]["dependencies"][0]["constraint"][
            "visibility"
        ]
        == "visible"
    )
    # print(list(jsonExport["ResourceType"]))
    app_type = jsonExport["ResourceType"][App]
    env_prop = jsonExport["ResourceType"][ContainerHost]["inputsSchema"]["properties"][
        "environment"
    ]
    # pprint.pprint(env_prop)
    assert env_prop == {
        "$toscatype": "SomeEnvVars",
        "additionalProperties": {"required": True, "type": "string"},
        # "bar": "default" is a user hidden property defined in SomeEnvVars
        # make sure that it is deleted from the default:
        "default": {"MARIADB_DATABASE": {"eval": "database_name"}, "foo": "foo"},
        "properties": {
            "$toscatype": {"const": "SomeEnvVars"},
            "foo": {
                "default": "foo",
                "required": True,
                "title": "foo",
                "type": "string",
                "user_settable": True,
            },
        },
        "tab_title": "Environment " "Variables",
        "title": "environment",
        "type": "object",
        "user_settable": True,
    }, pprint.pformat(env_prop)

    hostRequirement = app_type["requirements"][0]
    assert hostRequirement["inputsSchema"] == {
        "properties": {"image": None, "domain": {"default": "foo.com"}}
    }
    assert hostRequirement["requirementsFilter"] == [
        {
            "__typename": "RequirementConstraint",
            "name": "host",
            "description": "A compute instance with at least 2000MB RAM",
            "inputsSchema": {
                "properties": {
                    "Memory": {"minimum": 2000, "maximum": 20000},
                    "CPUs": {"default": 2},
                }
            },
            "resourceType": f"ContainerHost@{EXAMPLES}:visibility-metadata-ensemble",
        }
    ]
    assert jsonExport["ResourceTemplate"]["the_app"]["dependencies"], pprint.pformat(
        jsonExport["ResourceTemplate"]["the_app"]
    )
    assert (
        jsonExport["ResourceTemplate"]["the_app"]["dependencies"][0]["constraint"]
        == hostRequirement
    )


class ManifestSyntaxTest(unittest.TestCase):
    def test_hasVersion(self):
        hasVersion = """
    apiVersion: unfurl/v1.0.0
    kind: Ensemble
    spec: {}
    """
        assert YamlManifest(hasVersion)

    def test_validateVersion(self):
        badVersion = """
    apiVersion: 2
    kind: Ensemble
    spec: {}
    """
        with self.assertRaises(UnfurlError) as err:
            YamlManifest(badVersion)
        self.assertIn("apiVersion", str(err.exception))

        missingVersion = """
    spec: {}
    """
        with self.assertRaises(UnfurlError) as err:
            YamlManifest(missingVersion)
        self.assertIn(
            "'apiVersion' is a required property", str(err.exception)
        )  # , <ValidationError: "'kind' is a required property">]''')

    def test_missing_includes(self):
        manifest = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
templates:
  base:
    configurations:
      step1: {}
spec:
    +/templates/production:
"""
        with self.assertRaises(UnfurlError) as err:
            YamlManifest(manifest)
        self.assertIn(
            "missing includes: ['+/templates/production:']", str(err.exception)
        )

    def test_template_inheritance(self):
        manifest = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      Base:
        derived_from: tosca:Root
        properties:
          test_super:
            type: string
            default: base
        interfaces:
          defaults:
            implementation: foo
          Standard:
            operations:
              create:
              configure:
              delete:
        requirements:
        - host:
            metadata:
              base: meta
              title: base host
            relationship: tosca.relationships.DependsOn
            description: A base compute instance
            node: Base

      Derived:
        derived_from: Base
        properties:
          test_super:
            default:
              "{{ '.super::test_super' | eval }} derived"
        interfaces:
          Standard:
            operations:
              create:
              delete: not_implemented
        requirements:
        - host:
            metadata:
              title: derived host
            description: A derived compute instance
            node: Derived

    topology_template:
      node_templates:
        the_app:
          type: Derived
          requirements:
          - host:
              node: the_app

        base:
          type: Base
          properties:
            test_super: "{{ '.super::test_super' | eval }} template"
          requirements:
          - host:
              node: the_app

"""
        manifest = YamlManifest(manifest)
        app_template = manifest.tosca.topology.node_templates["the_app"]
        req_def = (
            app_template.toscaEntityTemplate.type_definition.requirement_definitions[
                "host"
            ]
        )
        assert _find_implementation("Standard", "configure", app_template)

        assert req_def == {
            "metadata": {"base": "meta", "title": "derived host"},
            "relationship": {"type": "tosca.relationships.DependsOn"},
            "description": "A derived compute instance",
            "node": "Derived",
        }

        # make sure "defaults" doesn't mess up _find_implementation
        assert not _find_implementation("Standard", "start", app_template)
        assert not _find_implementation("Standard", "delete", app_template)
        base_template = manifest.tosca.topology.node_templates["base"]
        assert _find_implementation("Standard", "delete", base_template)

        # generate instances
        job = Runner(manifest)
        job = job.run(JobOptions(planOnly=True, skip_save=True))
        assert job
        assert manifest.rootResource and manifest.rootResource.attributes
        base = manifest.rootResource.find_instance("base")
        assert base
        assert base.attributes["test_super"] == "base template"
        the_app = manifest.rootResource.find_instance("the_app")
        assert the_app
        # the_app.attributes.context._trace = 1
        assert the_app.attributes["test_super"] == "base derived"


class ToscaSyntaxTest(unittest.TestCase):
    def test_bad_interface_on_type(self):
        manifest = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      Base:
        derived_from: tosca:Root
        interfaces:
          defaults:
            resultTemplate:
              wrongplace

      Derived:
        derived_from: Base
        interfaces:
          Standard:
            create:

    topology_template:
      node_templates:
        the_app: # type needs to be instantiated to trigger validation
          type: Derived
"""
        with self.assertRaises(UnfurlError) as err:
            YamlManifest(manifest)
        self.assertIn(
            'type "Base" contains unknown field "resultTemplate"', str(err.exception)
        )

    def test_property_default_null(self):
        manifest = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  instances:
    the_app:
      template: the_app
  service_template:
    node_types:
      Base:
        derived_from: tosca:Root
        properties:
          null_default:
            type: string
            default: null
            required: false

    topology_template:
      node_templates:
        the_app:
          type: Base
"""
        ensemble = YamlManifest(manifest)
        root = ensemble.get_root_resource()
        the_app = root.find_instance("the_app")
        assert the_app
        assert the_app.attributes["null_default"] is None


def test_external_ref_schema_validation(tmp_path):
    # test that we can catch schema validation errors from $ref to another schema file
    from unfurl.localenv import LocalConfig

    # unfurl-schema.json references manifest-schema.json#/definitions/environment
    # 'inputs' in environment definition must be an object (via $ref to #/definitions/attributes)
    # in manifest-schema.json, referenced via external $ref
    invalid_unfurl_yaml = tmp_path / "unfurl.yaml"
    invalid_unfurl_yaml.write_text("""
apiVersion: unfurl/v1.0.0
kind: Project
environments:
  defaults:
    inputs: "should_be_object_not_string"
""")

    with pytest.raises(UnfurlError) as exc_info:
        LocalConfig(str(invalid_unfurl_yaml), validate=True)

    assert "is not of type 'object'" in str(exc_info.value)


def test_deployment_blueprint():
    dp_yaml = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
environment:
  deployment_blueprint: test
spec:
  service_template:
    tosca_definitions_version: tosca_simple_unfurl_1_0_0
    node_types:
      Node:
        derived_from: tosca.nodes.Root
      Derived:
        derived_from: Node
      Unrelated:
        derived_from: tosca.nodes.Root

    topology_template:
      node_templates:
        node:
          type: Node
        node2:
          type: Node
    deployment_blueprints:
      test:
        node_templates:
          node:
            type: %s
    """
    with pytest.raises(UnfurlValidationError, match='TypeMismatchError: node template "node" must be of type "Node". in node template "node"'):
        ensemble = YamlManifest(dp_yaml % "Unrelated")
    ensemble = YamlManifest(dp_yaml % "Derived")
    assert ensemble.context["deployment_blueprint"] == "test"
    assert ensemble.get_deployment_blueprints()
    assert ensemble.get_root_resource()


TWO_NODES = """apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    tosca_definitions_version: tosca_simple_unfurl_1_0_0
    topology_template:
      node_templates:
        bar:
          type: tosca.nodes.Root
        foo:
          type: tosca.nodes.Root
          requirements:
            - dependency: bar
"""


def test_a_cached_manifest_exports_alike_twice(tmp_path) -> None:
    """The export adds a ``__primary`` template to the manifest's spec."""
    import git

    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\n"
    )
    (tmp_path / "ensemble.yaml").write_text(TWO_NODES)
    repo = git.Repo.init(tmp_path, initial_branch="main")
    repo.index.add(["unfurl.yaml", "ensemble.yaml"])
    repo.index.commit("project")
    local = LocalEnv(str(tmp_path / "ensemble.yaml"), can_be_empty=True)
    first = to_deployment(local)
    second = to_deployment(local)

    def roots(db) -> list:
        primary = db["ResourceTemplate"]["__primary"]
        return [dependency["name"] for dependency in primary["dependencies"]]

    assert roots(first) == roots(second) == ["foo"]
    assert json.dumps(first, sort_keys=True, default=str) == json.dumps(
        second, sort_keys=True, default=str
    )


_SIMPLE_DATATYPES = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  instances:
    the_app:
      template: the_app
  service_template:
    data_types:
      Port:
        derived_from: integer
        constraints:
          - in_range: [1, 65535]
      HighPort:
        derived_from: Port
        constraints:
          - greater_than: 1024
      Alias:
        derived_from: Port
    node_types:
      Base:
        derived_from: tosca:Root
        properties:
          port:
            type: Port
          high:
            type: HighPort
          alias:
            type: Alias
    topology_template:
      node_templates:
        the_app:
          type: Base
          properties:
            port: 80
            high: %s
            alias: %s
"""


def test_simple_datatypes_take_their_value_type_and_constraints_from_their_types():
    ensemble = YamlManifest(_SIMPLE_DATATYPES % (2000, 443))
    the_app = ensemble.get_root_resource().find_instance("the_app")
    assert the_app.attributes["high"] == 2000

    for values, message in (
        ((80, 443), 'must be greater than "1024"'),
        ((70000, 443), "out of range"),
        ((2000, 0), "out of range"),
        (("x", 443), "is not an integer"),
    ):
        with pytest.raises(UnfurlValidationError, match=message):
            YamlManifest(_SIMPLE_DATATYPES % values)

    base = ensemble.tosca.topology.topology_template.find_type("Base")
    schemas = {
        p.name: tosca_schema_to_jsonschema(p, base.custom_def)
        for p in base.get_properties_def_objects()
    }
    limits = dict(minimum=1, maximum=65535)
    assert schemas["port"] == dict(title="port", required=True, type="number", **{"$toscatype": "integer"}, **limits)
    assert schemas["alias"] == dict(schemas["port"], title="alias")
    assert schemas["high"]["type"] == "number"
    assert schemas["high"]["allOf"] == [limits, dict(exclusiveMinimum=1024)]


def test_export_service_template():
    """`unfurl export --format service_template` exports the types a bare TOSCA
    service template defines and imports: no ensemble needed."""
    from click.testing import CliRunner
    from unfurl.testing import run_cmd

    runner = CliRunner()
    with runner.isolated_filesystem():
        run_cmd(
            runner,
            ["--home", "", "init", "--empty", "--var", "VAULT_PASSWORD", "", "lib"],
        )
        os.remove("lib/ensemble-template.yaml")
        os.makedirs("lib/types")
        with open("lib/types/base.yaml", "w") as f:
            f.write(
                """tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  LibraryBase:
    derived_from: tosca.nodes.Root
"""
            )
        with open("lib/service_template.yaml", "w") as f:
            f.write(
                """tosca_definitions_version: tosca_simple_unfurl_1_0_0
imports:
  - file: types/base.yaml
node_types:
  LibraryType:
    derived_from: LibraryBase
    metadata:
      title: Library Type
"""
            )
        run_cmd(
            runner,
            [
                "--home",
                "",
                "export",
                "--format",
                "service_template",
                "--file",
                "types.json",
                "lib/service_template.yaml",
            ],
        )
        with open("types.json") as f:
            data = json.load(f)
        assert set(data) == {"ResourceType", "Overview"}, list(data)
        types = {name.split("@")[0]: t for name, t in data["ResourceType"].items()}
        assert types["LibraryType"]["title"] == "Library Type"
        assert "LibraryBase" in types["LibraryType"]["extends"][1]
        assert types["LibraryBase"]["_sourceinfo"]["file"] == "types/base.yaml"


def test_the_v1alpha1_api_version_still_loads(tmp_path, monkeypatch) -> None:
    """Projects and ensembles written with the old ``apiVersion`` still load."""
    monkeypatch.setenv("UNFURL_HOME", "")
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1alpha1\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    (tmp_path / "ensemble.yaml").write_text(
        """apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        node: {type: tosca:Root}
"""
    )
    manifest = LocalEnv(str(tmp_path)).get_manifest()
    assert manifest.manifest.config["apiVersion"] == "unfurl/v1alpha1"
    assert manifest.tosca.get_template("node")


def test_jsonexport_capability_visibility(tmp_path):
    """A capability's metadata is exported, including on types derived from its type."""
    (tmp_path / "machine_types.py").write_text("""\
import tosca
import unfurl

class Machine(tosca.nodes.Root):
    endpoint: "unfurl.capabilities.EndpointSSH" = tosca.Capability(
        factory=unfurl.capabilities.EndpointSSH, metadata={"visibility": "hidden"}
    )
    shown: "unfurl.capabilities.EndpointSSH" = tosca.Capability(
        factory=unfurl.capabilities.EndpointSSH
    )

class DerivedMachine(Machine):
    pass
""")
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text("""\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - file: machine_types.py
    topology_template:
      node_templates:
        machine: {type: Machine}
        derived: {type: DerivedMachine}
""")
    repo = Repo.init(tmp_path)
    repo.git.add("--all")
    repo.git.commit("--no-gpg-sign", "-m", "test")
    types = to_deployment(LocalEnv(str(ensemble)))["ResourceType"]
    checked = 0
    for name, resource_type in types.items():
        if name.split("@")[0] in ("Machine", "DerivedMachine"):
            properties = resource_type["inputsSchema"]["properties"]
            assert properties["endpoint"]["visibility"] == "hidden"
            assert properties["endpoint"]["type"] == "object"
            assert "visibility" not in properties["shown"]
            checked += 1
    assert checked == 2, list(types)
