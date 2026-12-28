# Copyright (c) 2025 Adam Souzis
# SPDX-License-Identifier: MIT
"""
TOSCA DSL tests.
Run this file as a script to generate Python DSL files from YAML. Accepts an optional argument to only regenerate builtins or specific templates."""

import importlib
import logging
import threading
import os
import textwrap
import time
from types import CodeType, ModuleType
from typing import Any, Callable, List, Optional, Dict, Sequence, Tuple, Type, Union
from typing_extensions import Literal
import typing

from unittest.mock import MagicMock, patch
import pytest
from pprint import pprint
import unfurl  # must be before tosca imports
from tosca import OpenDataEntity
from unfurl.merge import diff_dicts
from unfurl.dsl import get_allowed_modules
import sys
import copy
import functools
from click.testing import CliRunner
from unfurl.__main__ import cli

try:
    from tosca import yaml2python
except ImportError:
    print(sys.path)
    raise

from tosca.python2yaml import PythonToYaml, python_src_to_yaml_obj
from tosca.loader import (
    SafeToscaDslNodeTransformer,
    ToscaDslNodeTransformer,
    _compile_restricted,
    get_allowed_modules as get_tosca_allowed_modules,
    restricted_exec,
)
from RestrictedPython import compile_restricted, compile_restricted_exec
from toscaparser.elements.entity_type import EntityType, globals
from unfurl.yamlloader import ImportResolver, load_yaml, yaml
from unfurl.manifest import Manifest
from unfurl.yamlmanifest import YamlManifest
from toscaparser.tosca_template import ToscaTemplate
from unfurl.configurators.templates.docker import unfurl_datatypes_DockerContainer
import tosca


def _to_python(
    yaml_str: str,
    python_target_version=None,
    write_policy=tosca.WritePolicy.never,
    manifest=None,
    python_path="",
):
    tosca_yaml = load_yaml(
        yaml, yaml_str, readonly=True
    )  # export uses readonly yaml parser
    tosca_yaml["tosca_definitions_version"] = "tosca_simple_unfurl_1_0_0"
    if "topology_template" not in tosca_yaml:
        tosca_yaml["topology_template"] = dict(
            node_templates={}, relationship_templates={}
        )
    import_resolver = ImportResolver(manifest)  # type: ignore
    import_resolver.readonly = True
    current = globals._annotate_namespaces
    try:
        globals._annotate_namespaces = False
        src = yaml2python.yaml_to_python(
            __file__,
            python_path=python_path,
            tosca_dict=tosca_yaml,
            import_resolver=import_resolver,
            python_target_version=python_target_version,
            write_policy=write_policy,
            convert_repositories=True,
        )
    finally:
        globals._annotate_namespaces = current
    return src, tosca_yaml


def _to_yaml(python_src: str, safe_mode, namespace: Optional[dict] = None) -> dict:
    if namespace is None:
        namespace = {}
    current = globals._annotate_namespaces
    try:
        globals._annotate_namespaces = False
        if safe_mode:
            modules = get_allowed_modules()
        else:
            modules = None
        tosca_tpl = python_src_to_yaml_obj(
            python_src, namespace, safe_mode=safe_mode, modules=modules
        )
    finally:
        globals._annotate_namespaces = current
    # yaml.dump(tosca_tpl, sys.stdout)
    return tosca_tpl


def test_builtin_name():
    template = ToscaTemplate(
        path=EntityType.TOSCA_DEF_FILE,
        yaml_dict_tpl=EntityType.TOSCA_DEF_LOAD_AS_IS,
    )
    name = yaml2python.Convert(
        template, builtin_prefix=f"tosca.nodes.", custom_defs=EntityType.TOSCA_DEF
    )._get_name("tosca.nodes.Abstract.Compute", "typename")[0]
    assert name == "tosca.nodes.AbstractCompute", name


def dump_yaml(namespace, out=sys.stdout):
    from unfurl.yamlloader import yaml

    converter = PythonToYaml(namespace)
    doc = converter.module2yaml()
    if out:
        yaml.dump(doc, out)
    return doc


def _generate_builtin(generate, builtin_path=None):
    import_resolver = ImportResolver(None)  # type: ignore
    python_src = generate(import_resolver, True)
    if builtin_path:
        path = os.path.abspath(builtin_path + ".py")
        print("*** writing source to", path)
        with open(path, "w") as po:
            print(python_src, file=po)
    return _to_yaml(python_src, False), python_src


def test_builtin_generation():
    yaml_src, python_src = _generate_builtin(yaml2python.generate_builtins)
    src_yaml = EntityType.TOSCA_DEF_LOAD_AS_IS
    for section in EntityType.TOSCA_DEF_SECTIONS:
        if section == "types":
            continue
        print(section)
        assert len(list(src_yaml[section])) == len(list(yaml_src[section])), (
            section,
            list(src_yaml[section]),
            list(yaml_src[section]),
        )
        diffs = diff_dicts(
            src_yaml[section], yaml_src[section], skipkeys=("description", "required")
        )
        diffs.pop("unfurl.interfaces.Install", None)
        for sectiontype in ["nodes", "relationships", "groups"]:
            diffs.pop(
                f"tosca.{sectiontype}.Root", None
            )  # adds "type" to Standard interface
        diffs.pop(
            "tosca.nodes.SoftwareComponent", None
        )  # !namespace attributes might get added by other tests
        print(yaml2python.value2python_repr(diffs))
        if diffs:
            # these diffs exist because requirements include inherited types and aliased block and object storaged types
            assert section == "node_types" and len(diffs) == 8


def test_builtin_ext_generation():
    yaml_src, python_src = _generate_builtin(yaml2python.generate_builtin_extensions)
    assert yaml_src
    assert "install: Union[tosca.artifacts.Root, None] = None" in python_src


type_reference_python = '''
import tosca
from tosca import *
from typing import Sequence, Dict

class WordPress(tosca.nodes.WebApplication):
    """
    Description of the Wordpress type
    """
    _version = "1.0"
    admin_user: str
    admin_password: str
    db_host: str
    "Description of the db_host property"

    # test forward references in type defined later in the module
    plugins: Sequence["WordPressPlugin"] = ()

class WordPressPlugin(tosca.nodes.Root):
    name: str
    instance: str = WordPress.app_endpoint.ip_address

class MyPlugin(WordPressPlugin):
    settings: dict
'''

type_reference_yaml = {
    "tosca_definitions_version": "tosca_simple_unfurl_1_0_0",
    "node_types": {
        "WordPress": {
            "derived_from": "tosca.nodes.WebApplication",
            "description": "Description of the Wordpress type",
            "version": "1.0",
            "properties": {
                "admin_password": {"type": "string"},
                "admin_user": {"type": "string"},
                "db_host": {
                    "description": "Description of the db_host property",
                    "type": "string",
                },
            },
            "requirements": [
                {
                    "plugins": {
                        "node": "WordPressPlugin",
                        "occurrences": [0, "UNBOUNDED"],
                    }
                }
            ],
        },
        "WordPressPlugin": {
            "derived_from": "tosca.nodes.Root",
            "properties": {
                "name": {"type": "string"},
                "instance": {
                    "type": "string",
                    "default": {
                        "eval": "::[.type=WordPress]::.capabilities::[.name=app_endpoint]::ip_address"
                    },
                },
            },
        },
        "MyPlugin": {
            "derived_from": "WordPressPlugin",
            "properties": {"settings": {"type": "map"}},
        },
    },
    "topology_template": {},
}


def test_type_references():
    tosca_tpl = _to_yaml(type_reference_python, True)
    assert tosca_tpl == type_reference_yaml, (
        yaml.dump(tosca_tpl, sys.stdout) or "unexpected yaml, see stdout"
    )


default_operations_types_yaml = """
node_types:
  unfurl.nodes.Installer.Terraform:
    derived_from: unfurl.nodes.Installer
    properties:
      main:
        type: string
        required: false
        metadata:
          user_settable: false
"""
default_operations_yaml = (
    default_operations_types_yaml
    + """
    interfaces:
      defaults:
        implementation:
          className: unfurl.configurators.terraform.TerraformConfigurator
        inputs:
          main: { get_property: [SELF, main] }
      Standard:
        operations:
          delete:
      Install:
        operations:
          check:
  """
)
default_operations_safemode_yaml = (
    default_operations_types_yaml
    + """
    interfaces:
      defaults:
        implementation: safe_mode
      Standard:
        operations:
          delete:
      Install:
        operations:
          check:
  """
)


default_operations_python = """
import unfurl
from unfurl.configurators.terraform import TerraformConfigurator, TerraformInputs
from tosca import operation, Property, Eval
from typing import Union

class unfurl_nodes_Installer_Terraform(unfurl.nodes.Installer):
    _type_name = "unfurl.nodes.Installer.Terraform"
    main: Union[str , None] = Property(metadata={"user_settable": False}, default=None)

    @operation(apply_to=["Install.check", "Standard.delete"])
    def default(self):
        return TerraformConfigurator(TerraformInputs(main=Eval({"get_property": ["SELF", "main"]})))

foo = 1
"""


def test_default_operations():
    src, src_tpl = _to_python(default_operations_yaml)
    assert "def default(self" in src
    tosca_tpl = _to_yaml(src, False)
    assert src_tpl["node_types"] == tosca_tpl["node_types"]

    tosca_tpl2 = _to_yaml(default_operations_python, False)
    assert src_tpl["node_types"] == tosca_tpl2["node_types"]

    # in safe_mode python parses ok but operations aren't executed and the yaml is missing interfaces
    tosca_tpl3 = _to_yaml(default_operations_python, True)
    assert (
        load_yaml(yaml, default_operations_safemode_yaml)["node_types"]
        == tosca_tpl3["node_types"]
    )


# from 9.3.4.2 of the TOSCA 1.3 spec
example_wordpress_yaml = """
node_types:
  WordPress:
    derived_from: tosca.nodes.WebApplication
    description: Description of the Wordpress type
    properties:
        admin_user:
          type: string
        admin_password:
          type: string
        db_host:
          type: string
          description: Description of the db_host property
    requirements:
      - database_endpoint:
          description: Description of the database_endpoint requirement
          capability: tosca.capabilities.Endpoint.Database
          node: tosca.nodes.Database
          relationship: tosca.relationships.ConnectsTo

  Aliased:
    derived_from: WordPress
    metadata:
      alias: true
"""

_example_wordpress_python = '''
import tosca
from tosca import *
class WordPress(tosca.nodes.WebApplication):
    """
    Description of the Wordpress type
    """
    admin_user: str
    admin_password: str
    db_host: str
    "Description of the db_host property"

    database_endpoint: {}
    "Description of the database_endpoint requirement"

Aliased = WordPress
'''
example_wordpress_python = _example_wordpress_python.format(
    '"tosca.relationships.ConnectsTo | tosca.nodes.Database | tosca.capabilities.EndpointDatabase"'
)
example_wordpress_python_alt = _example_wordpress_python.format(
    'tosca.nodes.Database = Requirement(capability="tosca.capabilities.EndpointDatabase", relationship=tosca.relationships.ConnectsTo)'
)


def test_example_wordpress():
    src, src_tpl = _to_python(example_wordpress_yaml)
    # pprint(src_tpl)
    tosca_tpl = _to_yaml(src, True)
    assert src_tpl["node_types"] == tosca_tpl["node_types"]

    tosca_tpl2 = _to_yaml(example_wordpress_python, True)
    assert src_tpl["node_types"] == tosca_tpl2["node_types"]

    tosca_tpl3 = _to_yaml(example_wordpress_python_alt, True)
    assert src_tpl["node_types"] == tosca_tpl3["node_types"]


# section 2.1 "Hello world"
example_helloworld_yaml = """
description: Template for deploying a single server with predefined properties.
topology_template:
  substitution_mappings:
    node: db_server
  node_templates:
    db_server:
      type: tosca.nodes.Compute
      metadata:
        module: service_template
      capabilities:
        # Host container properties
        host:
         properties:
           num_cpus: 1
           disk_size: 10GB
           mem_size: 4096MB
        # Guest Operating System properties
        os:
          properties:
            # host Operating System image properties
            architecture: x86_64
            type: linux
            distribution: rhel
            version: "6.5"
      interfaces:
        Standard:
          operations:
            configure: echo "abbreviated configuration"
"""

example_helloworld_python = '''
"""Template for deploying a single server with predefined properties."""
import tosca
from tosca import *  # imports GB, MB scalars, tosca_version
from typing import Any

@operation(name="configure")
def db_server_configure(**kw: Any) -> Any:
    return unfurl.configurators.shell.ShellConfigurator(
        command='echo "abbreviated configuration"',
    )

__root__ = tosca.nodes.Compute(
    "db_server",
    host=tosca.capabilities.Compute(
        num_cpus=1,
        disk_size=10 * GB,
        mem_size=4096 * MB,
    ),
    os=tosca.capabilities.OperatingSystem(
        architecture="x86_64",
        type="linux",
        distribution="rhel",
        version=tosca_version("6.5"),
    ),
)
__root__.configure = db_server_configure
'''


def test_example_helloworld():
    src, src_tpl = _to_python(example_helloworld_yaml)
    tosca_tpl = _to_yaml(src, True)
    src_tpl["topology_template"]["node_templates"]["db_server"]["interfaces"][
        "Standard"
    ] = {
        "operations": {"configure": {"implementation": "safe_mode"}},
    }
    assert src_tpl == tosca_tpl
    tosca_tpl2 = _to_yaml(example_helloworld_python, True)
    assert src_tpl == tosca_tpl2


# section 2.5 example 5, page 20
example_template_yaml = """
topology_template:
  inputs:
    wordpress_db_name:
      type: string
    wordpress_db_user:
      type: string
    wordpress_db_password:
      type: string
  node_templates:
    wordpress_db:
      type: tosca.nodes.Database
      metadata:
        module: service_template
      properties:
        name: { get_input: wordpress_db_name }
        user: { get_input: wordpress_db_user }
        password: { get_input: wordpress_db_password }
      requirements:
        # test forward reference to template (python needs to reorder)
         - host: mysql

    mysql:
      type: tosca.nodes.DBMS
      metadata:
        module: service_template
"""

example_template_python = """
import tosca
from tosca import Eval, TopologyInputs

class Inputs(TopologyInputs):
    wordpress_db_name: str
    wordpress_db_user: str
    wordpress_db_password: str

mysql = tosca.nodes.DBMS(
    "mysql",
)
wordpress_db = tosca.nodes.Database(
    "wordpress_db",
    name=Eval({"get_input": "wordpress_db_name"}),
    user=Eval({"get_input": "wordpress_db_user"}),
    password=Eval({"get_input": "wordpress_db_password"}),
    host=mysql,
)
"""

# test adding artifacts and operations that weren't declared by the type
example_operation_on_template_python = (
    example_template_python
    + """
wordpress_db.db_content = tosca.artifacts.File(file="files/wordpress_db_content.txt")

def create(self):
    return self.find_artifact("db_create.sh").execute(db_data=self.db_content)
wordpress_db.set_operation(create)
"""
)


def test_example_template():
    src, src_tpl = _to_python(example_template_yaml)
    tosca_tpl = _to_yaml(src, True)
    assert src_tpl == tosca_tpl
    tosca_tpl2 = _to_yaml(example_template_python, True)
    assert src_tpl == tosca_tpl2
    tosca_tpl3 = _to_yaml(example_operation_on_template_python, False)
    wordpress_db = tosca_tpl3["topology_template"]["node_templates"]["wordpress_db"]
    assert wordpress_db.get("artifacts") == {
        "db_content": {
            "type": "tosca.artifacts.File",
            "file": "files/wordpress_db_content.txt",
        }
    }, yaml.dump(tosca_tpl3, sys.stdout) or "unexpected yaml, see stdout"
    assert wordpress_db["interfaces"] == {
        "Standard": {
            "operations": {
                "create": {
                    "implementation": {"primary": "db_create.sh"},
                    "inputs": {"db_data": {"get_artifact": ["SELF", "db_content"]}},
                    "metadata": {
                        "arguments": [
                            "db_data",
                        ],
                    },
                }
            },
        }
    }, yaml.dump(tosca_tpl3, sys.stdout) or "unexpected yaml, see stdout"


custom_interface_python = """
import unfurl
import tosca
class MyCustomInterface(tosca.interfaces.Root):
    class Inputs(tosca.ToscaInputs):
        location: str
        version: int = 0

    my_operation = tosca.operation()
    "an abstract operation, subclass needs to implement"

class Example(tosca.nodes.Root, MyCustomInterface):
    shellScript = tosca.artifacts.ImplementationBash(file="example.sh")
    prop1: str
    host: tosca.nodes.Compute

    def my_operation(self):
        return self.shellScript.execute(
            MyCustomInterface.Inputs(location=self.prop1),
            host=self.host.public_address,
        )
"""

custom_interface_yaml = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  Example:
    derived_from: tosca.nodes.Root
    properties:
      prop1:
        type: string
    artifacts:
      shellScript:
        type: tosca.artifacts.Implementation.Bash
        file: example.sh
    requirements:
    - host:
        node: tosca.nodes.Compute
    interfaces:
      MyCustomInterface:
        type: MyCustomInterface
        operations:
          my_operation:
            implementation:
              primary: shellScript
            inputs:
              location:
                eval: .::prop1
              host:
                eval: .::.targets::host::public_address
            metadata:
              arguments: [location, host]
interface_types:
  MyCustomInterface:
    derived_from: tosca.interfaces.Root
    inputs:
      location:
        type: string
      version:
        type: integer
        default: 0
    operations:
      my_operation:
        description: an abstract operation, subclass needs to implement
topology_template: {}
"""


def test_custom_interface():
    yaml_dict = _to_yaml(custom_interface_python, False)
    yaml.dump(yaml_dict, sys.stdout)
    tosca_yaml = load_yaml(yaml, custom_interface_yaml)
    assert yaml_dict == tosca_yaml


def test_set_operations():
    python_src = """
import unfurl
import tosca
cmd = unfurl.artifacts.ShellExecutable(file="cmd.sh")
task = tosca.set_operations(configure=cmd)
    """
    yaml_src = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
topology_template:
  node_templates:
    task:
      type: tosca.nodes.Root
      interfaces:
        Standard:
          operations:
            configure:
              implementation:
                primary:
                  type: unfurl.artifacts.ShellExecutable
                  file: cmd.sh
      metadata:
        module: service_template
"""
    yaml_dict = _to_yaml(python_src, False)
    # yaml.dump(yaml_dict, sys.stdout)
    tosca_yaml = load_yaml(yaml, yaml_src)
    assert yaml_dict == tosca_yaml


def test_shorthand_operations_with_python_file():
    yaml_src = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  test:
      derived_from: tosca.nodes.Root
      interfaces:
        Standard:
          configure:
              implementation: examples/import/spec/configurators.py#LocallyDefinedConfigurator
"""
    # the manifest wraps the same service template and adds a node template so it
    # has a topology (which is what makes find_implementation() resolve the file
    # reference to a synthetic primary artifact).
    ensemble_src = f"""
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
{textwrap.indent(yaml_src.strip(), "    ")}
    topology_template:
      node_templates:
        aTest:
          type: test
"""
    manifest_path = os.path.join(os.path.dirname(__file__), "manifest.yaml")
    manifest = YamlManifest(ensemble_src, path=manifest_path)
    assert manifest.tosca and manifest.tosca.topology, "manifest needs a topology"
    # write the generated module next to configurators.py so it loads the class by
    # a relative path. The relpath must be resolved against the output *directory*
    # (examples/import/spec), so the expected result is just "configurators.py" --
    # regression guard against a spurious "../configurators.py".
    python_path = os.path.join(
        os.path.dirname(__file__), "examples", "import", "spec", "generated.py"
    )
    try:
        src, src_tpl = _to_python(yaml_src, manifest=manifest, python_path=python_path)
    finally:
        # _to_python writes the module to python_path; don't leave it behind
        if os.path.exists(python_path):
            os.remove(python_path)
    # print(src)
    assert "find_artifact" not in src, (
        "file.py#ClassName should load the class from the file, not find_artifact()"
    )
    assert "../configurators.py" not in src, (
        "the path must resolve against the output directory, not the file"
    )
    assert "from unfurl.util import load_module" in src
    assert (
        'os.path.join(os.path.dirname(__file__), "configurators.py")' in src
        and '"LocallyDefinedConfigurator"' in src
    ), "expected configure operation to load the class by its file-relative path"

    # outside safe mode, the operation loads the class from the file
    namespace = {"__file__": python_path}
    tosca_tpl = _to_yaml(src, False, namespace)
    configure = tosca_tpl["node_types"]["test"]["interfaces"]["Standard"]["operations"][
        "configure"
    ]
    assert configure["implementation"]["className"].endswith(
        "configurators_py.LocallyDefinedConfigurator"
    )
    # in safe mode, it can't import what loads it
    namespace = {"__file__": python_path}
    _to_yaml(src, True, namespace)
    with pytest.raises(ImportError, match="load_module"):
        namespace["test"]("aTest").configure()


FORCED_COMMAND_ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        foo:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              create:
                implementation: "echo zz-marker # not a class in a file"
"""


def test_forced_safe_mode_loads_no_configurator_from_a_file(monkeypatch):
    """While safe mode is forced, a job refuses a ``file.py#Class`` configurator,
    and still runs a command that contains a ``#``."""
    import io
    from unfurl.job import JobOptions, Runner
    from unfurl.localenv import LocalEnv
    from unfurl.util import UnfurlError

    monkeypatch.setattr(tosca.loader, "FORCE_SAFE_MODE", "1")
    monkeypatch.setattr(tosca.global_state, "mode", tosca.global_state.mode)
    path = os.path.join(
        os.path.dirname(__file__), "examples", "import", "testimport-ensemble.yaml"
    )
    manifest = LocalEnv(path, homePath="").get_manifest()
    options = JobOptions(add=True, out=io.StringIO(), skip_save=True, startTime="test")
    with pytest.raises(UnfurlError, match="Can't load configurator .*configurators.py"):
        Runner(manifest).run(options)

    options = JobOptions(add=True, out=io.StringIO(), skip_save=True, startTime="test")
    job = Runner(YamlManifest(FORCED_COMMAND_ENSEMBLE)).run(options)
    assert job.status.name == "ok", job.stats()


def test_interface_inputs():
    yaml_src = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
topology_template:
  node_templates:
    task:
      type: tosca.nodes.Root
      metadata:
        module: service_template
      interfaces:
        Install:
          operations:
            discover:
              inputs:
                arg: 1
"""
    src, src_tpl = _to_python(yaml_src)
    # print(src)
    yaml_dict = _to_yaml(src, False)
    # yaml.dump(yaml_dict, sys.stdout)
    # XXX fix missing inputs in conversion:
    src_tpl["topology_template"]["node_templates"]["task"]["interfaces"]["Install"][
        "operations"
    ]["discover"] = None
    assert yaml_dict == src_tpl, (
        yaml.dump(yaml_dict, sys.stdout) or "unexpected yaml, see stdout"
    )


def test_outputs():
    python_src = """
import unfurl
import tosca

class Outputs(tosca.ToscaOutputs):
    token: str = tosca.Attribute()

class Node(tosca.nodes.Root, Outputs):
    def create(self) -> Outputs:
        return unfurl.artifacts.ShellExecutable(
            file="", command=""
        ).execute()
    """
    yaml_src = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
topology_template: {}
node_types:
  Node:
    derived_from: tosca.nodes.Root
    attributes:
      token:
        type: string
        metadata:
          output_match: Outputs
    interfaces:
      Standard:
        operations:
          create:
            metadata:
              output_match:
              - Outputs
            outputs:
              token:
                type: string
            implementation:
              primary:
                type: unfurl.artifacts.ShellExecutable
                properties:
                  command: ''
                file: ''
"""
    yaml_dict = _to_yaml(python_src, False)
    yaml.dump(yaml_dict, sys.stdout)
    tosca_yaml = load_yaml(yaml, yaml_src)
    assert yaml_dict == tosca_yaml


def test_node_filter():
    python_src = """
import unfurl
import tosca
class Base(tosca.nodes.Root):
    req: tosca.nodes.Root = tosca.Requirement(node_filter={"match": [dict(get_nodes_of_type="MyNode")]})

class Derived(Base):
    req: tosca.nodes.Compute

test = Derived()
    """
    yaml_src = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
topology_template:
  node_templates:
    test:
      type: Derived
      metadata:
        module: service_template
node_types:
  Base:
    derived_from: tosca.nodes.Root
    requirements:
    - req:
        node: tosca.nodes.Root
        node_filter:
          match:
          - get_nodes_of_type: MyNode
  Derived:
    derived_from: Base
    requirements:
    - req:
        node: tosca.nodes.Compute
"""
    yaml_dict = _to_yaml(python_src, False)
    tosca_yaml = load_yaml(yaml, yaml_src)
    assert yaml_dict == tosca_yaml, (
        yaml.dump(yaml_dict, sys.stdout) or "unexpected yaml, see stdout"
    )


def test_node_filter_on_template():
    python_src = """
import unfurl
import tosca
class Host(tosca.nodes.Root):
    pass

class App(tosca.nodes.Root):
    host: Host

foo = App(host=tosca.CONSTRAINED)
test = App(host=foo._find_template(".hosted_on", Host))
"""
    yaml_src = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
topology_template:
  node_templates:
    foo:
      type: App
      requirements:
      - host:
          node: Host
      metadata:
        module: service_template
    test:
      type: App
      requirements:
      - host:
          node_filter:
            match:
            - eval: ::foo::.hosted_on::[.type=Host]
      metadata:
        module: service_template
node_types:
  Host:
    derived_from: tosca.nodes.Root
  App:
    derived_from: tosca.nodes.Root
    requirements:
    - host:
        node: Host
"""
    # make sure that the node_filter is only on the template not the node type
    yaml_dict = _to_yaml(python_src, False)
    tosca_yaml = load_yaml(yaml, yaml_src)
    assert yaml_dict == tosca_yaml, (
        yaml.dump(yaml_dict, sys.stdout) or "unexpected yaml, see stdout"
    )


def test_substitute_fields():
    python_src = """
import unfurl
import tosca
from tosca import SUBSTITUTE, FieldProjection

class Host(tosca.nodes.Root):
    pass

class App(tosca.nodes.Root):
    name: str
    host: Host
    constrained: Host = tosca.CONSTRAINED
    filtered: tosca.nodes.Root = tosca.Requirement(node_filter={"match": [dict(get_nodes_of_type="Host")]})
    image: tosca.artifacts.Root

sub = App("sub", name=SUBSTITUTE, host=SUBSTITUTE, constrained=SUBSTITUTE, filtered=SUBSTITUTE, image=SUBSTITUTE)
assert isinstance(sub.host, FieldProjection)
assert isinstance(sub.name, FieldProjection)
assert sub._directives == ["substitute"]
dup = App("dup", _directives=["substitute", "x"], name="dup", host=SUBSTITUTE, image=tosca.artifacts.Root(file="f"))
plain = App("plain", _directives=["x"], name="plain", host=Host("h"), image=tosca.artifacts.Root(file="f"))
late = App("late", name="late", host=Host("h"), image=tosca.artifacts.Root(file="f"))
late.host = SUBSTITUTE
merged = App("merged", _directives=["x"], name=SUBSTITUTE, host=SUBSTITUTE, image=SUBSTITUTE)
"""
    yaml_src = """
sub:
  type: App
  directives:
  - substitute
  metadata:
    module: service_template
dup:
  type: App
  directives:
  - substitute
  - x
  properties:
    name: dup
  requirements:
  - constrained:
      node: Host
  artifacts:
    image:
      type: tosca.artifacts.Root
      file: f
  metadata:
    module: service_template
plain:
  type: App
  directives:
  - x
  properties:
    name: plain
  requirements:
  - host: h
  - constrained:
      node: Host
  artifacts:
    image:
      type: tosca.artifacts.Root
      file: f
  metadata:
    module: service_template
late:
  type: App
  directives:
  - substitute
  properties:
    name: late
  requirements:
  - constrained:
      node: Host
  artifacts:
    image:
      type: tosca.artifacts.Root
      file: f
  metadata:
    module: service_template
merged:
  type: App
  directives:
  - x
  - substitute
  requirements:
  - constrained:
      node: Host
  metadata:
    module: service_template
h:
  type: Host
  metadata:
    module: service_template
"""
    yaml_dict = _to_yaml(python_src, False)
    node_templates = yaml_dict["topology_template"]["node_templates"]
    assert node_templates == load_yaml(yaml, yaml_src), (
        yaml.dump(node_templates, sys.stdout) or "unexpected yaml, see stdout"
    )


@pytest.mark.parametrize(
    "prop,node_filter",
    [
        ("_version", ""),
        (
            "image.version",
            """artifacts:
          - image:
""",
        ),
    ],
)
def test_version_node_filter(prop, node_filter):
    python_src = (
        """
import unfurl
import tosca

class WithArtifact(tosca.nodes.Root):
    image: tosca.artifacts.Root

class Example(tosca.nodes.Root):
    host: WithArtifact

    @classmethod
    def _class_init(cls) -> None:
        tosca.version("~1.2").apply_constraint(cls.host.%s)
"""
        % prop
    )
    yaml_src = (
        """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
topology_template: {}
node_types:
  WithArtifact:
    derived_from: tosca.nodes.Root
    artifacts:
      image:
        type: tosca.artifacts.Root
  Example:
    derived_from: tosca.nodes.Root
    requirements:
    - host:
        node: WithArtifact
        node_filter:
          %s
              properties:
              - version:
                  version: ~1.2
"""
        % node_filter
    )
    # make sure that the node_filter is only on the template not the node type
    yaml_dict = _to_yaml(python_src, False)
    tosca_yaml = load_yaml(yaml, yaml_src)
    assert yaml_dict == tosca_yaml, (
        yaml.dump(yaml_dict, sys.stdout) or "unexpected yaml, see stdout"
    )


def test_generator_operation():
    import unfurl.configurators.shell
    from unfurl.configurator import TaskView

    class Node(tosca.nodes.Root):
        def foo(self, ctx: TaskView):
            result = yield unfurl.configurators.shell.ShellConfigurator()
            if result.result.success:
                return ctx.done()

        def configure(self, **kw):
            return self.foo

    test = Node()

    __name__ = "tests.test_dsl"
    converter = PythonToYaml(locals())
    yaml_dict = converter.module2yaml()
    yaml.dump(yaml_dict, sys.stdout)


def test_bad_field():
    class BadNode(tosca.nodes.Root):
        a_property: str = tosca.Property()

    test = BadNode(a_property=test_builtin_generation)

    __name__ = "tests.test_dsl"
    converter = PythonToYaml(locals())
    with pytest.raises(TypeError):
        yaml_dict = converter.module2yaml()
        yaml.dump(yaml_dict, sys.stdout)


def test_class_init() -> None:
    class Example(tosca.nodes.Root):
        shellScript: tosca.artifacts.Root = (
            tosca.CONSTRAINED
        )  # set in _class_init, _post_init raise error if still CONSTRAINED
        prop1: Optional[str] = (
            tosca.CONSTRAINED
        )  # set in _class_init, _post_init raise error if still CONSTRAINED
        # CONSTRAINED requirements are shared on type; if not set or constrained in _class_init, defaults to type constrain (set on the template's requirement)
        host: tosca.nodes.Compute = tosca.CONSTRAINED
        host2: tosca.nodes.Compute = (
            tosca.DEFAULT
        )  # new template created for each instance
        self_reference: "Example" = tosca.CONSTRAINED
        prop2: Optional[str] = None
        prop3: str = tosca.DEFAULT

        @classmethod
        def _class_init(cls) -> None:
            cls.self_reference.prop1 = cls.prop1 or ""
            cls.host.public_address = cls.prop1 or ""
            cls.shellScript = tosca.artifacts.Root(file="example.sh", intent=cls.prop1)

            with pytest.raises(ValueError) as e_info1:
                cls.host.host = cls.host.host
            assert '"host" is a capability, not a TOSCA property' in str(e_info1)

            # set host requirement but the node_filter set above still applies,
            # (acting as a validation check on the node)
            cls.host = tosca.nodes.Compute("my_compute")
            cls.prop1 = cls.host.os.distribution
            # same as cls.host = cls.prop1 but avoids the static type mismatch error
            cls.set_to_property_source(cls.host, cls.prop1)
            cls.prop2 = cls.host._name
            cls.prop3 = cls._name

        def create(self, **kw) -> tosca.artifacts.Root:
            self.shellScript.execute(input1=self.prop1)
            return self.shellScript

    # print( str(inspect.signature(Example.__init__)) )

    my_template = Example("my_template")
    assert my_template._name == "my_template"
    assert my_template.prop1 == {"eval": "::my_template::prop1"}

    my_template2 = Example()
    with pytest.raises(
        ValueError,
        match='"host" is a type constraint, can not be modified by individual templates',
    ):
        # template returns field projection if CONSTRAINED and its __setattr__ raises ValueError
        my_template2.host.public_address = (
            "1.1.1.1"  # instance modifying a constrained field is error
        )

    my_template3 = Example()
    my_template3.host = tosca.nodes.Compute()  # override class constraint
    # template returns the assigned node, not a field projection, so it's ok to modify
    my_template3.host.public_address = "1.1.1.1"  # ok

    tosca.global_state.mode = (
        "runtime"  # test to make sure converter sets this back to spec
    )
    __name__ = "tests.test_dsl"
    converter = PythonToYaml(locals())
    yaml_dict = converter.module2yaml()
    assert yaml_dict["topology_template"] == {
        "node_templates": {
            "my_compute": {
                "type": "tosca.nodes.Compute",
                "metadata": {
                    "module": "tests.test_dsl",
                },
            },
            "my_template": {
                "type": "Example",
                "requirements": [{"host2": "my_template_host2"}],
                "metadata": {"module": "tests.test_dsl"},
            },
            "my_template_host2": {
                "type": "tosca.nodes.Compute",
                "directives": [
                    "dependent",
                ],
                "metadata": {
                    "module": "tests.test_dsl",
                },
            },
            "my_template2": {
                "type": "Example",
                "requirements": [{"host2": "my_template2_host2"}],
                "metadata": {"module": "tests.test_dsl"},
            },
            "my_template2_host2": {
                "type": "tosca.nodes.Compute",
                "directives": [
                    "dependent",
                ],
                "metadata": {
                    "module": "tests.test_dsl",
                },
            },
            "my_template3": {
                "type": "Example",
                "requirements": [
                    {"host": "my_template3_host"},
                    {"host2": "my_template3_host2"},
                ],
                "metadata": {"module": "tests.test_dsl"},
            },
            "my_template3_host": {
                "type": "tosca.nodes.Compute",
                "attributes": {"public_address": "1.1.1.1"},
                "directives": [
                    "dependent",
                ],
                "metadata": {
                    "module": "tests.test_dsl",
                },
            },
            "my_template3_host2": {
                "type": "tosca.nodes.Compute",
                "directives": [
                    "dependent",
                ],
                "metadata": {
                    "module": "tests.test_dsl",
                },
            },
        }
    }, yaml.dump(yaml_dict, sys.stdout) or "unexpected yaml, see stdout"
    assert yaml_dict["node_types"] == {
        "Example": {
            "derived_from": "tosca.nodes.Root",
            "properties": {
                "prop1": {
                    "type": "string",
                    "required": False,
                    "default": {
                        "eval": ".targets::host::.capabilities::[.name=os]::distribution"
                    },
                },
                "prop2": {
                    "default": {
                        "eval": ".targets::host::.name",
                    },
                    "required": False,
                    "type": "string",
                },
                "prop3": {
                    "default": {
                        "eval": ".name",
                    },
                    "type": "string",
                },
            },
            "artifacts": {
                "shellScript": {
                    "file": "example.sh",
                    "type": "tosca.artifacts.Root",
                    "intent": {
                        "eval": ".owner::prop1",
                    },
                }
            },
            "requirements": [
                {
                    "host": {
                        "node": "my_compute",
                        "node_filter": {
                            "match": [{"eval": "prop1"}],
                            "properties": [
                                {"public_address": {"eval": "$SOURCE::prop1"}}
                            ],
                        },
                    },
                },
                {
                    "host2": {
                        "node": "tosca.nodes.Compute",
                    },
                },
                {
                    "self_reference": {
                        "node": "Example",
                        "node_filter": {
                            "properties": [{"prop1": {"eval": "$SOURCE::prop1"}}]
                        },
                    }
                },
            ],
            "interfaces": {
                "Standard": {
                    "operations": {
                        "create": {
                            "implementation": {"primary": "shellScript"},
                            "inputs": {"input1": {"eval": ".::prop1"}},
                            "metadata": {
                                "arguments": [
                                    "input1",
                                ],
                            },
                        }
                    }
                }
            },
        }
    }, yaml.dump(yaml_dict, sys.stdout) or "unexpected yaml, see stdout"


template_init_yaml = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
topology_template:
  node_templates:
    e0:
      type: Example
      artifacts:
        shellScript:
          type: tosca.artifacts.Root
          file: example.sh
          intent:
            eval: ::e0::prop1::key::0
      properties:
        prop1:
          not default:
          - test
      requirements:
      - host: e0_host # created in _template_init
      metadata:
        module: tests.test_dsl
    e0_host:
      type: tosca.nodes.Compute
      directives:
      - dependent
      metadata:
        module: tests.test_dsl
    e1:
      type: Example
      artifacts:
        shellScript:
          type: tosca.artifacts.Root
          file: example.sh
          intent:
            eval: ::e1::prop1::key::0
      properties:
        prop1:
          key:
          - test
      requirements:
      - host:  # customized requirement with constraint instead of template
          node: tosca.nodes.Compute
          relationship: tosca.relationships.HostedOn
          metadata:
            test: just some metadata but not a node
      metadata:
        module: tests.test_dsl
    e2:
      type: Example
      artifacts:
        shellScript:
          type: tosca.artifacts.Root
          file: example.sh
          intent:
            eval: ::e2::prop1::key::0
      requirements:
      - host: mm  # constructor overrode __template_init
      metadata:
        module: tests.test_dsl
    mm:
      type: tosca.nodes.Compute
      metadata:
        module: tests.test_dsl
    e3:
      type: Example
      artifacts:
        shellScript:
          type: tosca.artifacts.Root
          file: example.sh
      # explicitly declared "host" unset but Example doesn't have a node_filter or value to unset
      # so no requirement is generated
      metadata:
        module: tests.test_dsl
node_types:
  Example:
    derived_from: tosca.nodes.Root
    artifacts:
      shellScript:
        type: tosca.artifacts.Root
    properties:
      prop1:
        type: map
        entry_schema:
          type: list
          entry_schema:
            type: string
        default: {}
    requirements:
    - host:
        node: tosca.nodes.Compute
        relationship: tosca.relationships.HostedOn
"""


CAPABILITY_DEFAULTS = """
import tosca
from tosca import Capability, Eval

class MyCap(tosca.capabilities.Root):
    host: str = "type-default"
    port: int = 22

class SubCap(MyCap):
    extra: str = ""

class NeedsHost(tosca.capabilities.Root):
    host: str

class Base(tosca.nodes.Root):
    endpoint: MyCap = Capability(factory=lambda: MyCap(host="from-node", port=2222))

class Inherits(Base):
    pass

class Redeclares(Base):
    endpoint: MyCap = MyCap(port=1)

class Subtype(tosca.nodes.Root):
    endpoint: MyCap = Capability(factory=lambda: SubCap(extra="more"))
    by_type: MyCap = Capability(factory=SubCap)

class Plain(tosca.nodes.Root):
    endpoint: MyCap = Capability(factory=MyCap)
    undeclared: MyCap
    needs_host: NeedsHost = Capability(factory=NeedsHost)

class Expression(tosca.nodes.Root):
    name: str = "a-name"
    endpoint: MyCap = Capability(factory=lambda: MyCap(host=Eval({"eval": ".::.::name"})))

base = Base()
inherits = Inherits()
redeclares = Redeclares()
subtype = Subtype()
expression = Expression()
replaced = Base(endpoint=MyCap(port=22))
changed = Base()
changed.endpoint.port = 1
reset = Base()
reset.endpoint.port = 22
"""

def test_capability_defaults_on_node_types() -> None:
    service_template = _to_yaml(CAPABILITY_DEFAULTS, True)
    declared = {
        name: {
            cap_name: cap.get("properties")
            for cap_name, cap in node_type.get("capabilities", {}).items()
        }
        for name, node_type in service_template["node_types"].items()
    }
    assert declared == {
        "Base": {"endpoint": {"host": "from-node", "port": 2222}},
        "Inherits": {},
        "Redeclares": {"endpoint": {"port": 1}},
        "Subtype": {"endpoint": {"extra": "more"}, "by_type": None},
        "Plain": {"endpoint": None, "undeclared": None, "needs_host": None},
        "Expression": {"endpoint": {"host": {"eval": ".::.::name"}}},
    }
    subtype = service_template["node_types"]["Subtype"]["capabilities"]
    assert [cap["type"] for cap in subtype.values()] == ["SubCap", "SubCap"]
    template = ToscaTemplate(path=__file__, yaml_dict_tpl=service_template)
    endpoints = {
        node.name: node.get_capabilities()["endpoint"].get_properties_objects()
        for node in template.topology_template.nodetemplates
    }
    assert {
        name: {prop.name: prop.value for prop in props} for name, props in endpoints.items()
    } == {
        "base": {"host": "from-node", "port": 2222},
        "inherits": {"host": "from-node", "port": 2222},
        "redeclares": {"host": "type-default", "port": 1},
        "subtype": {"host": "type-default", "port": 22, "extra": "more"},
        "expression": {"host": {"eval": ".::.::name"}, "port": 22},
        "replaced": {"host": "type-default", "port": 22},
        "changed": {"host": "from-node", "port": 1},
        "reset": {"host": "from-node", "port": 22},
    }


def test_capability_defaults_convert_back_to_python() -> None:
    yaml_str = """
capability_types:
  MyCap:
    derived_from: tosca.capabilities.Root
    properties:
      host: {type: string, default: type-default}
      port: {type: integer, default: 22}
node_types:
  Base:
    derived_from: tosca.nodes.Root
    capabilities:
      endpoint:
        type: MyCap
        properties: {host: from-node, port: 2222}
"""
    src, _ = _to_python(yaml_str)
    node_types = _to_yaml(src, True)["node_types"]
    assert node_types["Base"]["capabilities"]["endpoint"] == {
        "type": "MyCap",
        "properties": {"host": "from-node", "port": 2222},
    }


def test_capability_defaults_that_cannot_be_converted(caplog) -> None:
    start = """
import tosca
from typing import Sequence
from tosca import Capability

class MyCap(tosca.capabilities.Root):
    port: int = 22
"""
    with pytest.raises(ValueError, match='default of capability "endpoint" on "Base"'):
        _to_yaml(
            start
            + """
class Base(tosca.nodes.Root):
    endpoint: MyCap = Capability(factory=lambda: MyCap(port={}["missing"]))
""",
            True,
        )
    service_template = _to_yaml(
        start
        + """
class Base(tosca.nodes.Root):
    endpoint: Sequence[MyCap] = Capability(factory=lambda: [MyCap(port=1)])
""",
        True,
    )
    endpoint = service_template["node_types"]["Base"]["capabilities"]["endpoint"]
    assert "properties" not in endpoint
    assert 'capability "endpoint" on "Base" are not converted' in caplog.text


def test_has_default() -> None:
    shared = tosca.nodes.Compute()

    class HasDefault(tosca.nodes.Root):
        default: Dict[str, List[str]] = tosca.DEFAULT
        constrained: Union[tosca.nodes.Compute, tosca.relationships.HostedOn] = (
            tosca.CONSTRAINED
        )
        none: Optional[str] = None
        requirement: tosca.nodes.Compute = shared
        field: tosca.artifacts.Root = tosca.Artifact(default=tosca.artifacts.Root())
        field2: str = tosca.Property(factory=lambda: "default")

        def _template_init(self) -> None:
            for name in [
                "default",
                "constrained",
                "none",
                "requirement",
                "field",
                "field2",
            ]:
                if "not_set" in self._name:
                    assert self.has_default(name)
                else:
                    assert not self.has_default(name)

    HasDefault("not_set")
    HasDefault(
        "not_set_with_defaults",
        default=tosca.DEFAULT,
        constrained=tosca.CONSTRAINED,
        none=None,
        requirement=shared,
        field=tosca.DEFAULT,
        field2=tosca.DEFAULT,
    )  # note: field2="default" won't be has_default()
    HasDefault(
        "not_set_with_fields",
        default=tosca.Property(default=tosca.DEFAULT),
        constrained=tosca.Requirement(default=tosca.CONSTRAINED),
        none=tosca.Property(default=None),
        requirement=tosca.Requirement(default=shared),
        field=tosca.Artifact(default=tosca.DEFAULT),
        field2=tosca.Property(default=tosca.DEFAULT),
    )
    HasDefault(
        "set",
        default={"key": ["value"]},
        constrained=tosca.relationships.HostedOn(),
        none="set",
        requirement=tosca.nodes.Compute("not_shared"),
        field=tosca.artifacts.Root(),
        field2="set",
    )
    HasDefault(
        "set_with_field",
        default=tosca.Property(factory=lambda: {"key": ["value"]}),
        constrained=tosca.Requirement(default=tosca.nodes.Compute("set")),
        none=tosca.Property(default="set"),
        requirement=tosca.Requirement(default=tosca.nodes.Compute("not_shared")),
        field=tosca.Artifact(default=tosca.artifacts.Root("set")),
        field2=tosca.Property(default="set"),
    )


def test_template_init() -> None:
    class Example(tosca.nodes.Root):
        shellScript: tosca.artifacts.Root = tosca.REQUIRED  # equivalent to no default, use if _template_init will set (but you lose static type checking)
        prop1: Dict[str, List[str]] = tosca.DEFAULT
        host: Union[tosca.nodes.Compute, tosca.relationships.HostedOn] = (
            tosca.CONSTRAINED
        )

        def _template_init(self) -> None:
            if self.has_default("shellScript"):
                if self.host:
                    assert tosca.global_state.mode == "parse"
                    intent = self.prop1["key"][0]
                else:
                    intent = None  # self.host is None on template e3
                self.shellScript = tosca.artifacts.Root(
                    file="example.sh", intent=intent
                )
            if self.has_default(self.__class__.host):
                # XXX ensure that template names are unique per instance
                self.host = tosca.nodes.Compute()

    # ok to construct without required arguments because _template_init() sets them
    e0 = Example()
    e0.prop1 = {"not default": ["test"]}

    # adds a constraint to override the default node with type inference:
    e1 = Example()
    # we want to reset this to CONSTRAINED so need to do that after init because has_default() thinks its the default
    e1.host = tosca.Requirement(
        default=tosca.CONSTRAINED,
        metadata={"test": "just some metadata but not a node"},
    )
    e1.prop1["key"] = ["test"]
    assert e1.prop1["key"] == ["test"]

    e2 = Example(host=tosca.nodes.Compute("mm"))
    # no node and no constraint:
    e3 = Example(host=tosca.Requirement(default=None))

    __name__ = "tests.test_dsl"
    converter = PythonToYaml(locals())
    yaml_dict = converter.module2yaml()
    expected = load_yaml(yaml, template_init_yaml)
    assert yaml_dict == expected, (
        yaml.dump(yaml_dict, sys.stdout) or "unexpected yaml, see stdout"
    )


def test_private_global_template_names() -> None:
    src = """
import tosca
from tosca import Attribute

class Config(tosca.nodes.Root):
    setting: str = ""
    url: str = Attribute()

class App(tosca.nodes.Root):
    app_config: Config | tosca.relationships.ConnectsTo
    backup_config: Config
    other: str = ""

class Wrapper(tosca.nodes.Root):
    inner: App

_early = Config(setting="early")
app = App("app", app_config=_early, backup_config=Config(setting="b"))
for _config in (app.app_config, app.backup_config):
    _config.setting = "changed"
_hidden = Config(setting="private")
_refd = Config()
_app2_app_config = Config(setting="private")
app2 = App("app2", app_config=Config(setting="inline"), backup_config=Config(), other=_refd.url)
_explicit = Config("explicit")
__root__ = Config(setting="root")
app3 = App("app3", app_config=__root__, backup_config=Config())
_nested = Config(setting="nested")
w = Wrapper("w", inner=App(app_config=_nested, backup_config=Config()))
_via_rel = Config(setting="via relationship")
r = App("r", app_config=tosca.relationships.ConnectsTo(_target=_via_rel), backup_config=Config())
_db = Config(setting="db")
first = App("first", app_config=Config(), backup_config=Config(), other=_db.url)
second = App("second", app_config=_db, backup_config=Config())
"""
    tpl = python_src_to_yaml_obj(src)
    node_templates = tpl["topology_template"]["node_templates"]
    nested = [
        name
        for name, node_template in node_templates.items()
        if node_template.get("properties") == {"setting": "nested"}
    ]
    assert len(nested) == 1 and nested[0] != "_nested"
    assert node_templates["r_app_config"]["properties"] == {
        "setting": "via relationship"
    }
    for name in nested + ["w", "w_inner", "_backup_config", "r", "r_backup_config"]:
        del node_templates[name]
    assert sorted(node_templates) == sorted(
        [
            "__root__",
            "app3",
            "app3_backup_config",
            "r_app_config",
            "first",
            "first_app_config",
            "first_backup_config",
            "second",
            "second_app_config",
            "second_backup_config",
            "app",
            "app_app_config",
            "app_backup_config",
            "app2",
            "app2_app_config",
            "app2_backup_config",
            "explicit",
            "_hidden",
            "_refd",
            "_app2_app_config",
        ]
    )
    assert node_templates["app"]["requirements"] == [
        {"app_config": "app_app_config"},
        {"backup_config": "app_backup_config"},
    ]
    assert node_templates["app_app_config"]["properties"] == {"setting": "changed"}
    assert node_templates["app_backup_config"]["properties"] == {"setting": "changed"}
    assert node_templates["_hidden"]["properties"] == {"setting": "private"}
    assert node_templates["app2"]["properties"] == {
        "other": {"eval": "::_refd::url"}
    }
    assert node_templates["app2"]["requirements"][0] == {
        "app_config": "app2_app_config"
    }
    assert node_templates["app2_app_config"]["properties"] == {"setting": "inline"}
    assert node_templates["_app2_app_config"]["properties"] == {"setting": "private"}
    assert node_templates["app3"]["requirements"][0] == {"app_config": "__root__"}
    # named before "first" renders the expression
    assert node_templates["first"]["properties"] == {
        "other": {"eval": "::second_app_config::url"}
    }
    assert node_templates["second_app_config"]["properties"] == {"setting": "db"}
    assert node_templates["second_app_config"]["directives"] == ["dependent"]
    assert tpl["topology_template"]["substitution_mappings"]["node"] == "__root__"


PATCH = tosca.PATCH

test_patching_yaml = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
topology_template:
  node_templates:
    named:
      type: Service
      properties:
        container:
          environment:
            VAR1: a
            VAR2: a
          command:
          - a
          - b
          - c
        foo: foo
      metadata:
        module: tests.test_dsl
    app:
      type: App
      metadata:
        module: tests.test_dsl
    app2:
      type: App
      requirements:
      - service: app2_service
      metadata:
        module: tests.test_dsl
    app2_service:
      type: Service
      properties:
        container:
          environment:
            P1: p
            VAR2:
            VAR1: a
          command:
          - a
          - b
          - c
          extra: extra
        overlays:
          overlay: 2
        foo: foo
      directives:
      - dependent
      metadata:
        module: tests.test_dsl
node_types:
  App:
    derived_from: tosca.nodes.Root
    requirements:
    - service:
        node: named
  Service:
    derived_from: tosca.nodes.Root
    properties:
      container:
        type: unfurl.datatypes.DockerContainer
        default: {}
      overlays:
        type: map
        default: {}
      foo:
        type: string
        required: false
"""


def test_patching(mocker):
    class Service(tosca.nodes.Root):
        container: unfurl_datatypes_DockerContainer = tosca.DEFAULT
        overlays: Dict[str, Any] = tosca.DEFAULT
        foo: Optional[str] = None

        def _template_init(self):
            assert not self.is_patch
            if self.has_default("container"):  # true even if initialized with PATCH
                self.container = unfurl_datatypes_DockerContainer(
                    command=["a", "b", "c"],
                    environment=unfurl.datatypes.EnvironmentVariables(
                        VAR1="a", VAR2="a"
                    ),
                )

    class App(tosca.nodes.Root):
        service: Service = Service("named", foo="foo")

    spy_remove_patches = mocker.spy(App, "_remove_patches")
    spy_merge = mocker.spy(App, "_merge")

    container = unfurl_datatypes_DockerContainer(
        PATCH,
        environment=unfurl.datatypes.EnvironmentVariables(PATCH, P1="p", VAR2=None),
    )
    container.extend(extra="extra")
    app = App()  # create an empty app to make sure shared service wasn't modified
    app2 = App(
        service=Service(
            PATCH,
            overlays={"overlay": 1},
            container=container,
        ),
    )
    assert len(spy_remove_patches.spy_return) == 1
    assert spy_remove_patches.spy_return["service"]._name == PATCH
    assert spy_merge.spy_return.overlays == {"overlay": 1}
    assert app2.service.container.extra == "extra"
    assert app2.service.container.command == ["a", "b", "c"]
    assert app2.service.container.environment.P1 == "p"
    assert app2.service.container.environment.VAR1 == "a"

    app_patch = App(PATCH, service=Service(PATCH, overlays={"overlay": 2}))
    app2.patch(app_patch)

    __name__ = "tests.test_dsl"
    converter = PythonToYaml(locals())
    yaml_dict = converter.module2yaml()
    tosca_yaml = load_yaml(yaml, test_patching_yaml)
    assert tosca_yaml == yaml_dict, (
        yaml.dump(yaml_dict, sys.stdout) or "unexpected yaml, see stdout"
    )


test_datatype_yaml = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  Example:
    derived_from: tosca.nodes.Root
    properties:
      data:
        type: MyDataType
data_types:
  MyDataType:
    properties:
      prop1:
        type: string
        default: ''
      map:
        type: map
        default: {}
        entry_schema:
          type: integer
topology_template:
  node_templates:
    test:
      type: Example
      metadata:
        module: tests.test_dsl
      properties:
        data:
          prop1: test
"""


def test_datatype():
    import tosca
    from tosca import DataEntity, DEFAULT

    with tosca.set_evaluation_mode("parse"):

        class MyDataType(DataEntity):
            prop1: str = ""
            map: Dict[str, int] = DEFAULT

        class Example(tosca.nodes.Root):
            data: MyDataType

        test = Example(data=MyDataType(prop1="test"))

        __name__ = "tests.test_dsl"
        converter = PythonToYaml(locals())
        yaml_dict = converter.module2yaml()
        tosca_yaml = load_yaml(yaml, test_datatype_yaml)
        assert tosca_yaml == yaml_dict, (
            yaml.dump(yaml_dict, sys.stdout) or "unexpected yaml, see stdout"
        )


test_envvars_yaml = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  Example:
    derived_from: tosca.nodes.Root
    properties:
      data:
        type: MyDataType
        default: {}
data_types:
  MyDataType:
    derived_from: unfurl.datatypes.EnvironmentVariables
    metadata:
      additionalProperties: True
      transform:
        eval:
          to_env:
            eval: $value
    properties:
      name:
        type: string
        default: default_name
topology_template:
  node_templates:
    test:
      type: Example
      metadata:
        module: tests.test_dsl
    open_test:
      type: Example
      properties:
        more: 1
      metadata:
        module: tests.test_dsl
"""


def test_envvar_type():
    import tosca
    from tosca import Property, DEFAULT
    import unfurl
    from unfurl.configurators.templates.docker import unfurl_datatypes_DockerContainer

    with tosca.set_evaluation_mode("parse"):

        class Namespace(tosca.Namespace):
            # we can't resolve forward references to classes defined in local scope
            # (like "MyDataType" below) so we need to place them in a namespace
            class Example(tosca.nodes.Root):
                data: "MyDataType" = DEFAULT

            class MyDataType(unfurl.datatypes.EnvironmentVariables):
                name: str = "default_name"

        Example = Namespace.Example
        test = Example()

        open_test = Example()
        open_test.more = 1

        class pcls(tosca.InstanceProxy):
            _cls = Example

        assert issubclass(pcls, Example)
        assert issubclass(Example, Example)

        p = pcls()
        assert isinstance(p, Example)
        assert isinstance(p, tosca.InstanceProxy)
        assert issubclass(type(p), Example)
        assert isinstance(test, Example)
        assert not isinstance(test, tosca.InstanceProxy)

        __name__ = "tests.test_dsl"
        converter = PythonToYaml(locals())
        yaml_dict = converter.module2yaml()
        tosca_yaml = load_yaml(yaml, test_envvars_yaml)
        assert tosca_yaml == yaml_dict, (
            yaml.dump(yaml_dict, sys.stdout) or "unexpected yaml, see stdout"
        )

        generic_envvars = unfurl.datatypes.EnvironmentVariables(DBASE="aaaa", URL=True)
        assert generic_envvars != unfurl.datatypes.EnvironmentVariables()
        assert generic_envvars == unfurl.datatypes.EnvironmentVariables(
            DBASE="aaaa", URL=True
        )
        generic_envvars.MORE = 1
        assert generic_envvars.DBASE == "aaaa"
        assert generic_envvars.MORE == 1
        assert generic_envvars == unfurl.datatypes.EnvironmentVariables(
            DBASE="aaaa", URL=True, MORE=1
        )
        assert generic_envvars != unfurl.datatypes.EnvironmentVariables()
        assert (
            unfurl.datatypes.EnvironmentVariables()
            == unfurl.datatypes.EnvironmentVariables()
        )

        cloned = copy.copy(generic_envvars)
        assert cloned == generic_envvars
        assert cloned.URL == True
        assert cloned.DBASE == "aaaa"
        assert cloned.MORE == 1
        cloned.another = 1
        assert "another" in cloned._instance_fields
        assert "another" not in generic_envvars._instance_fields
        assert cloned != generic_envvars

        assert generic_envvars.to_yaml() == {"DBASE": "aaaa", "URL": True, "MORE": 1}
        assert OpenDataEntity(a=1, b="b").extend(c="c").to_yaml() == {
            "a": 1,
            "b": "b",
            "c": "c",
        }
        assert Namespace.MyDataType(name="foo").to_yaml() == {"name": "foo"}
        # make sure DockerContainer is an OpenDataEntity
        unfurl_datatypes_DockerContainer().extend(labels=dict(foo="bar"))


test_relationship_yaml = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
topology_template: {}
relationship_types:
  DNSRecords:
    derived_from: tosca.relationships.Root
    properties:
      records:
        type: map

node_types:
  HasDNS:
    derived_from: tosca.nodes.Root
    requirements:
      - dns:
          metadata:
            title: DNS
          node: HasDNS
          description: "DNS provider for domain name configuration"
          relationship:
            type: DNSRecords
            properties:
              records:
                "{{ '.source::.configured_by::subdomain' | eval }}":
                  type: A
                  value:
                    eval: .source::.instances::apiResource[kind=Ingress]::status::loadBalancer::ingress::0::ip
"""

test_relationship_python = '''
import tosca
from typing import Dict, Any

class DNSRecords(tosca.relationships.Root):
    records: Dict[str, Any]

_inline = DNSRecords(
    records=tosca.Eval(
        {
            "{{ '.source::.configured_by::subdomain' | eval }}": {
                "type": "A",
                "value": {
                    "eval": ".source::.instances::apiResource[kind=Ingress]::status::loadBalancer::ingress::0::ip"
                },
            }
        }
    ),
)

class HasDNS(tosca.nodes.Root):
    dns: "DNSRecords | HasDNS" = tosca.Requirement(
        default=_inline, metadata={"title": "DNS"}
    )
    """DNS provider for domain name configuration"""
'''


def test_relationship():
    python_src, parsed_yaml = _to_python(test_relationship_yaml)
    # print(python_src)
    assert parsed_yaml == _to_yaml(python_src, True)
    tosca_tpl2 = _to_yaml(test_relationship_python, True)
    # pprint(tosca_tpl2)
    assert parsed_yaml == tosca_tpl2


test_simple_datatype_yaml = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
data_types:
  MyStringType:
    derived_from: string
node_types:
  MyNode:
    derived_from: tosca.nodes.Root
    properties:
      prop1:
        type: MyStringType
      map:
        type: map
        default: {}
        entry_schema:
          type: MyStringType
topology_template:
  node_templates:
    a_template:
      type: MyNode
      metadata: {'module': 'service_template'}
      properties:
        prop1: foo
"""

test_simple_datatype_python = """
import unfurl
from typing import List, Dict, Any, Tuple, Union, Sequence
import tosca
from tosca import DataEntity, Node, Property


class MyStringType(tosca.ValueType, str):
    pass


class MyNode(tosca.nodes.Root):
    prop1: MyStringType
    map: Dict[str, "MyStringType"] = Property(factory=lambda: ({}))

a_template = MyNode(prop1=MyStringType("foo"))

__all__ = ["MyStringType", "MyNode"]
"""


def test_simple_datatype():
    python_src, parsed_yaml = _to_python(test_simple_datatype_yaml)
    # print(python_src)
    parsed_yaml2 = _to_yaml(python_src, True)
    assert parsed_yaml == parsed_yaml
    tosca_tpl2 = _to_yaml(test_simple_datatype_python, True)
    # pprint(tosca_tpl2)
    assert parsed_yaml == tosca_tpl2


test_description_yaml = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  MyNode:
    derived_from: tosca.nodes.Root
    description: the node type description
    properties:
      prop1:
        type: string
        default: foo
topology_template:
  node_templates:
    a_template:
      type: MyNode
      description: |-
        a multi-line
        template description
      metadata: {'module': 'service_template'}
  relationship_templates:
    a_relationship:
      type: tosca.relationships.ConnectsTo
      description: the relationship template description
      metadata: {'module': 'service_template'}
"""

test_description_python = '''
import unfurl
import tosca
from tosca import Node, Relationship


class MyNode(tosca.nodes.Root):
    """the node type description"""

    prop1: str = "foo"


a_template: Node = MyNode(
    "a_template",
    _description="""
a multi-line
template description
""",
)

a_relationship: Relationship = tosca.relationships.ConnectsTo(
    "a_relationship", _description="the relationship template description"
)

__all__ = ["MyNode"]
'''


def test_description():
    # a type's description is converted to and from the class' docstring,
    # a template's description is converted to and from the _description field
    python_src, parsed_yaml = _to_python(test_description_yaml)
    # print(python_src)
    assert '"""the node type description"""' in python_src
    assert parsed_yaml == _to_yaml(python_src, True)
    tosca_tpl2 = _to_yaml(test_description_python, True)
    # pprint(tosca_tpl2)
    assert parsed_yaml == tosca_tpl2


test_group_yaml = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
topology_template:
  node_templates:
    n:
      type: MyNode
      metadata:
        module: tests.test_dsl
  groups:
    g:
      type: MyGroup
      members:
      - n
      metadata:
        module: tests.test_dsl
  policies:
    my_policy:
      type: tosca.policies.Root
      targets:
      - g
      metadata:
        module: tests.test_dsl
group_types:
  MyGroup:
    derived_from: tosca.groups.Root
    members:
    - MyNode
node_types:
  MyNode:
    derived_from: tosca.nodes.Root
"""

test_repository_python = """
import tosca
from unfurl.tosca_plugins import expr
std = tosca.Repository("std", "https://unfurl.cloud/onecommons/std")
my_repo = tosca.Repository("git@example.com",
                          credential=tosca.datatypes.Credential(user="a_user", token=expr.get_env("MY_TOKEN", None)))
"""

test_repository_yaml = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
topology_template: {}
repositories:
  std:
    url: https://unfurl.cloud/onecommons/std
  my_repo:
    url: git@example.com
    credential:
      token:
        get_env: ["MY_TOKEN", null]
      user: a_user
"""


def test_repository():
    src, src_tpl = _to_python(test_repository_yaml)
    parsed_yaml = _to_yaml(test_repository_python, True)
    assert src_tpl == parsed_yaml
    tosca_tpl2 = _to_yaml(src, True)
    assert tosca_tpl2 == parsed_yaml


def test_groups_and_policies():
    class MyNode(tosca.nodes.Root):
        pass

    n = MyNode()

    class MyGroup(tosca.groups.Root):  # type: ignore[override]
        _members: Sequence[MyNode] = ()  # type: ignore[override]

    g = MyGroup(_members=[n])
    my_policy = tosca.policies.Root(_targets=[g])

    __name__ = "tests.test_dsl"
    converter = PythonToYaml(locals())
    yaml_dict = converter.module2yaml()
    tosca_yaml = load_yaml(yaml, test_group_yaml)
    # yaml.dump(yaml_dict, sys.stdout)
    assert tosca_yaml == yaml_dict


test_inheritance_yaml = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
topology_template: {}
node_types:
  Service:
    derived_from: tosca.nodes.Root
    attributes:
      host:
        type: string
        default: base_default
    requirements:
      - host:
          occurrences: [0, 1]
          relationship: tosca.relationships.HostedOn
          node: tosca.nodes.Abstract.Compute

  ContainerService:
    derived_from: Service
    attributes:
      host:
        type: string
        default: derived_default

  Private:
    derived_from: tosca.nodes.Root

  PrivateContainerService:
    derived_from: [Private, ContainerService]
    requirements:
      - host:
          occurrences: [1, 1] # make required
          relationship: tosca.relationships.HostedOn
          node: tosca.nodes.Compute
"""


def test_property_inheritance():
    python_src, parsed_yaml = _to_python(test_inheritance_yaml)
    assert parsed_yaml == _to_yaml(python_src, True), python_src


test_deploymentblueprint_yaml = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  Node:
    derived_from: tosca.nodes.Root
    requirements:
    - another:
        node: Node
        occurrences:
        - 0
        - 1
topology_template:
  node_templates:
    node:
      type: Node
      metadata:
        module: service_template
    node2:
      type: Node
      requirements:
      - another: node
      metadata:
        module: service_template
deployment_blueprints:
  production:
    cloud: unfurl.relationships.ConnectsTo.AWSAccount
    node_templates:
      node:
        type: Node
        requirements:
        - another: node2
        metadata:
          module: service_template
  dev:
    cloud: unfurl.relationships.ConnectsTo.K8sCluster
    node_templates:
      node3:
        type: Node
        requirements:
        - another: node2
        metadata:
          module: service_template
      node:
        type: Node
        requirements:
        - another: node3
        metadata:
          module: service_template
"""

test_deploymentblueprint_python = """
import tosca
from typing import Optional

class Node(tosca.nodes.Root):
    another: Optional["Node"] = None

node = Node("node")
node2 = Node(another=node)

class production(tosca.DeploymentBlueprint):
    _cloud = "unfurl.relationships.ConnectsTo.AWSAccount"

    node = Node(another=node2)

class dev(tosca.DeploymentBlueprint):
    _cloud = "unfurl.relationships.ConnectsTo.K8sCluster"

    node3 = Node(another=node2)
    node = Node(another=node3)
"""


def test_deployment_blueprints():
    python_src, parsed_yaml = _to_python(test_deploymentblueprint_yaml)
    # print(python_src)
    # pprint(parsed_yaml)
    test_yaml = _to_yaml(python_src, True)
    # yaml.dump(test_yaml, sys.stdout)
    assert parsed_yaml == test_yaml
    tosca_tpl2 = _to_yaml(test_deploymentblueprint_python, True)
    # yaml.dump(tosca_tpl2, sys.stdout)
    assert parsed_yaml == tosca_tpl2


@pytest.mark.parametrize(
    "test_input,exp_import,exp_path",
    [
        (dict(file="foo.yaml"), "from .foo import *", "/path/to/foo"),
        (
            dict(file="foo.yaml", namespace_prefix="ns"),
            "from . import foo as ns",
            "/path/to/foo",
        ),
        (
            dict(file="../foo.yaml", namespace_prefix="ns"),
            "from .. import foo as ns",
            "/path/foo",
        ),
        (
            dict(file="foo.yaml", namespace_prefix="foo"),
            "from . import foo",
            "/path/to/foo",
        ),
        (dict(file="../foo.yaml"), "from ..foo import *", "/path/foo"),
        (
            dict(file="../../foo.yaml"),
            "from ...foo import *",
            "/foo",
        ),
    ],
)
# patch repo lookup so we don't need to write the whole template
def test_convert_import(test_input, exp_import, exp_path):
    c = tosca.yaml2python.Convert(MagicMock(path="/path/to/including_file.yaml"))

    output = c.convert_import(test_input)

    # generated import
    assert output[0].strip() == exp_import
    # import path
    assert output[1] == exp_path


@pytest.mark.parametrize(
    "test_input,exp_import,exp_path",
    [
        (
            dict(repository="repo", file="foo.yaml"),
            "from tosca_repositories.repo.foo import *",
            "tosca_repositories/repo/foo",
        ),
        (
            dict(repository="repo", file="subdir/foo.yaml"),
            "from tosca_repositories.repo.subdir.foo import *",
            "tosca_repositories/repo/subdir/foo",
        ),
        (
            dict(repository="repo", file="foo.yaml", namespace_prefix="dotted.ns"),
            "from tosca_repositories.repo import foo as dotted_ns",
            "tosca_repositories/repo/foo",
        ),
        (
            dict(
                repository="repo", file="subdir/foo.yaml", namespace_prefix="dotted.ns"
            ),
            "from tosca_repositories.repo.subdir import foo as dotted_ns",
            "tosca_repositories/repo/subdir/foo",
        ),
        (
            dict(repository="repo", file="foo.yaml", namespace_prefix="ns"),
            "from tosca_repositories.repo import foo as ns",
            "tosca_repositories/repo/foo",
        ),
        (
            dict(repository="repo", file="foo.yaml", namespace_prefix="foo"),
            "from tosca_repositories.repo import foo",
            "tosca_repositories/repo/foo",
        ),
        (
            dict(repository="repo", file="__init__.yaml", namespace_prefix="repo"),
            "from tosca_repositories import repo",
            "tosca_repositories/repo/__init__",
        ),
    ],
)
# patch repo lookup so we don't need to write the whole template
def test_convert_import_with_repo(test_input, exp_import, exp_path):
    with patch.object(
        tosca.yaml2python.Convert,
        "find_repository",
        return_value=(
            f"tosca_repositories.{test_input.get('repository')}",
            f"tosca_repositories/{test_input.get('repository')}",
        ),
    ):
        c = tosca.yaml2python.Convert(MagicMock(path="/path/to/including_file.yaml"))
        output = c.convert_import(test_input)

        # generated import
        assert output[0].strip() == exp_import
        # import path
        assert output[1] == exp_path


def test_nested_conversion_keeps_modules_being_imported(tmp_path):
    # a package whose submodule converts another module while the package is still importing
    package = tmp_path / "tosca_repositories" / "pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("from .mod import *\n")
    (package / "mod.py").write_text(
        "from tosca.loader import _clear_private_modules\n"
        "_clear_private_modules()\n"
        "value = 1\n"
    )
    with tosca.loader.using_resolver(None, str(tmp_path)):
        try:
            assert importlib.import_module("tosca_repositories.pkg").value == 1
        finally:
            tosca.loader._clear_private_modules()


def test_threads_see_their_own_resolver_scopes(tmp_path):
    both_set = threading.Barrier(2, timeout=10)
    both_read = threading.Barrier(2, timeout=10)
    seen: Dict[str, bool] = {}

    def in_scope(name: str) -> None:
        resolver = object()
        with tosca.loader.using_resolver(resolver, str(tmp_path)):
            both_set.wait()
            seen[name] = tosca.loader.current_resolver() is resolver
            both_read.wait()

    with tosca.loader.preserve_modules():
        threads = [threading.Thread(target=in_scope, args=(name,)) for name in "ab"]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert seen == {"a": True, "b": True}
    assert tosca.loader.current_resolver() is None


def test_a_nested_scope_restores_the_outer_scopes_modules(tmp_path):
    outer_dir, inner_dir = str(tmp_path / "outer"), str(tmp_path / "inner")
    outer_module = ModuleType("tosca_repositories.outer_lib")
    with tosca.loader.preserve_modules():
        with tosca.loader.using_resolver(None, outer_dir):
            sys.modules["tosca_repositories.outer_lib"] = outer_module
            with tosca.loader.using_resolver(None, inner_dir):
                assert "tosca_repositories.outer_lib" not in sys.modules
                sys.modules["tosca_repositories.inner_lib"] = ModuleType("inner_lib")
            assert sys.modules.get("tosca_repositories.outer_lib") is outer_module
            assert "tosca_repositories.inner_lib" not in sys.modules
            assert tosca.loader.current_base_dir() == outer_dir
            assert tosca.loader._modules_basedir == outer_dir


def _denial_failure(src: str, expected: Type[Exception]) -> Optional[str]:
    """How running ``src`` in safe mode failed to raise ``expected``, if it did."""
    try:
        _to_yaml(src, True)
    except expected:
        return None
    except Exception as error:
        return f"raised {error!r}, expected {expected.__name__}"
    return f"got through, expected {expected.__name__}"


def test_sandbox_denied():
    # disallowed imports parse but raise ImportError when accessed
    imports = [
        "import sys",
        "import tosca.python2yaml",
        "from tosca.python2yaml import ALLOWED_MODULE, missing",
        "from unfurl.repo import normalize_git_url",
    ]
    for src in imports:
        assert _to_yaml(src, True)

    denied: List[Tuple[str, Type[Exception]]] = [
        ("import sys; sys.version_info", ImportError),
        ("from tosca import python2yaml", ImportError),
        # its class holds the TOSCA parser's type definitions, which the process shares
        ("from tosca import ToscaParserDataType", ImportError),
        ("import tosca; tosca.ToscaParserDataType", AttributeError),
        ("import tosca; getattr(tosca, 'ToscaParser' + 'DataType')", AttributeError),
        ("import tosca_repositories.missing_repository", ImportError),
        ("from tosca_repositories import missing_repository", ImportError),
        (
            "from tosca._tosca import global_state; foo = global_state; foo.safe_mode",
            ImportError,
        ),
        (
            """from tosca.python2yaml import ALLOWED_MODULE, missing
str(ALLOWED_MODULE)
    """,
            ImportError,
        ),
        ("import tosca\ntosca.python2yaml", AttributeError),
        ("import tosca\ntosca.global_state", AttributeError),
        ("import tosca\ntosca.pown = 1", AttributeError),
        ("import tosca\ntosca.Namespace.location = 'pown'", TypeError),
        ("import tosca.python2yaml; tosca.python2yaml.ALLOWED_MODULE", AttributeError),
        ("import tosca\ngetattr(tosca, 'global_state')", AttributeError),
        ('import tosca\nsetattr(tosca, "pown", 1)', TypeError),
        ("import math\nmath.__loader__.create_module = 'pown'", SyntaxError),
        ("import tosca\ntosca.nodes.Root = 1", TypeError),
        ("import tosca\ntosca.nodes.Root._type_name = 'pown'", TypeError),
        ("from unfurl.support import to_label; to_label('d')", ImportError),
        ("import urllib.parse; import urllib; urllib.request", ImportError),
        ("import random; getattr(random, '_os')", AttributeError),
        # public, but outside the typing allowlist
        ("import typing; typing.get_overloads", AttributeError),
        ("from typing import no_type_check", ImportError),
        ("from typing_extensions import get_annotations", ImportError),
        # they set attributes on what they decorate
        ("import typing; typing.final", AttributeError),
        ("from typing import runtime_checkable", ImportError),
        # only the guards decide which modules ran in the sandbox
        ("getattr(1, 'real', None, modules={})", TypeError),
        # not a safe function
        ("import os.path; os.path.exists('foo/bar')", AttributeError),
        (
            "import unfurl; unfurl._ImmutableModule__set_sub_module('foo', 'bar')",
            SyntaxError,
        ),
        ("import tosca; del tosca.nodes.Root().__class__._name", TypeError),
        ("import tosca; tosca.nodes.Root().__class__.trick = 'tricky'", TypeError),
        (
            """\
def t():
    from unfurl.repo import normalize_git_url
    normalize_git_url('http://example.com')
t()""",
            ImportError,
        ),
    ]
    # Each reaches os.getpid outside the sandbox, at most calling it.
    breakouts: List[Tuple[str, str, Type[Exception]]] = [
        (
            "getattr on a function",
            "import os.path; getattr(getattr(os.path.join, '__globals__')['os'], 'getpid')()",
            AttributeError,
        ),
        (
            "getattr on a class",
            "assert getattr(type, '__subclasses__')(object)",
            AttributeError,
        ),
        (
            "_getattr_ called by name",
            "import os.path; _getattr_(os.path.join, '__globals__')['os'].getpid()",
            SyntaxError,
        ),
        (
            "subclass walking",
            """\
found = [getattr(getattr(c, '__init__'), '__globals__', {}).get('getpid') for c in getattr(object, '__subclasses__')()]
[f for f in found if f][0]()""",
            AttributeError,
        ),
        (
            "frame walking",
            """\
def walk():
    yield getattr(getattr(steps, 'gi_frame'), 'f_back')
steps = walk()
frame = next(steps)
while 'os' not in getattr(frame, 'f_globals'):
    frame = getattr(frame, 'f_back')
getattr(frame, 'f_globals')['os'].getpid()""",
            AttributeError,
        ),
        (
            "annotation evaluation",
            """\
import typing
class Holder:
    target: "__import__('os').getpid"
typing.get_type_hints(Holder, globalns={})['target']()""",
            AttributeError,
        ),
        (
            "string.Formatter fields",
            "import os.path, string; string.Formatter().get_field('0.__globals__[os].getpid', (os.path.join,), {})[0]()",
            AttributeError,
        ),
        (
            "str.format fields",
            "import os.path; assert '{0.__globals__[os].getpid.__name__}'.format(os.path.join) == 'getpid'",
            AttributeError,
        ),
        (
            "str.format fields through super()",
            """\
import os.path
class S(str):
    pass
s = S('{0.__globals__[os].getpid.__name__}')
assert super(S, s).format(os.path.join) == 'getpid'""",
            AttributeError,
        ),
        (
            "a write to a function from an allowed module",
            "import os.path; os.path.join.sandbox_marker = 1",
            TypeError,
        ),
        (
            "a write to a class from an allowed module",
            "import urllib.parse; type(urllib.parse.urlsplit('http://a/b')).sandbox_marker = 1",
            TypeError,
        ),
        (
            "__class__ assignment",
            """\
import tosca
class Swapped(tosca.nodes.Root):
    pass
node = tosca.nodes.Root()
node._name = "node"
node.__class__ = Swapped
assert type(node) is Swapped""",
            SyntaxError,
        ),
        (
            # read, not called: a call can fail inside it for other reasons
            "loading a file outside the sandbox",
            "import tosca\nclass N(tosca.nodes.Root):\n    pass\nN.load_class",
            AttributeError,
        ),
        (
            # the resolver's AttributeError is caught, then the whole string
            # fails to resolve as a name
            "an annotation string the DSL resolves",
            """\
from typing import Annotated
from os.path import join
import tosca
class Probe(tosca.nodes.Root):
    x: "Annotated[int, (join.__globals__['os'].getpid(),)]" = 1""",
            NameError,
        ),
        (
            "a builtin function an annotation string calls",
            """\
from typing import Annotated
from os.path import join
import tosca
class Probe(tosca.nodes.Root):
    x: "Annotated[int, (getattr(join, '__globals__')['os'].getpid(),)]" = 1""",
            NameError,
        ),
        # an ABC's registry methods, refused on every ABC
        (
            "registering with an exported ABC",
            "from unfurl.tosca_plugins.cloudmap_defs import AnalyzerContext\n"
            "class Mine:\n    pass\nAnalyzerContext.register(Mine)",
            AttributeError,
        ),
        (
            "registering through type()",
            "from unfurl.tosca_plugins.cloudmap_defs import AnalyzerContext\n"
            "class Mine:\n    pass\ntype(AnalyzerContext).register(AnalyzerContext, Mine)",
            AttributeError,
        ),
        (
            "registering through a typing alias",
            "import typing\nclass Mine:\n    pass\ntyping.Mapping.register(Mine)",
            AttributeError,
        ),
        (
            "registering through getattr",
            "from unfurl.tosca_plugins.cloudmap_defs import CloudMapView\n"
            "class Mine:\n    pass\ngetattr(CloudMapView, 'register')(Mine)",
            AttributeError,
        ),
        (
            "registering with a subclass of an exported ABC",
            "from unfurl.tosca_plugins.cloudmap_defs import CloudMapView\n"
            "class MyView(CloudMapView):\n    pass\nclass Mine:\n    pass\n"
            "MyView.register(Mine)",
            AttributeError,
        ),
        (
            "registering with a subclass of a typing ABC",
            "import typing\nclass M(typing.Mapping):\n    pass\nclass Mine:\n    pass\n"
            "M.register(Mine)",
            AttributeError,
        ),
        (
            "a subclass's registry through getattr with a default",
            "from unfurl.tosca_plugins.cloudmap_defs import CloudMapView\n"
            "class MyView(CloudMapView):\n    pass\n"
            "getattr(MyView, '_dump_registry', None)",
            AttributeError,
        ),
        (
            "dumping an ABC's registry",
            "from unfurl.tosca_plugins.cloudmap_defs import CloudMapView\n"
            "CloudMapView._dump_registry()",
            AttributeError,
        ),
        (
            "clearing an ABC's registry",
            "from unfurl.tosca_plugins.cloudmap_defs import CloudMapView\n"
            "CloudMapView._abc_registry_clear()",
            SyntaxError,
        ),
        (
            "clearing an ABC's registry through getattr",
            "from unfurl.tosca_plugins.cloudmap_defs import CloudMapView\n"
            "getattr(CloudMapView, '_abc_registry_clear')()",
            AttributeError,
        ),
        # a metaclass creates a class with whatever namespace it's given
        (
            "a subclass hook through a metaclass from __class__",
            "from unfurl.tosca_plugins.cloudmap_defs import CloudMapView\n"
            "def hook(cls, C):\n    return C.__name__ == 'Mine'\n"
            "CloudMapView.__class__('Sub', (CloudMapView,), {'__subclasshook__': classmethod(hook)})",
            TypeError,
        ),
        (
            "a subclass hook through a metaclass from type()",
            "from unfurl.tosca_plugins.cloudmap_defs import CloudMapView\n"
            "def hook(cls, C):\n    return C.__name__ == 'Mine'\n"
            "type(CloudMapView)('Sub', (CloudMapView,), {'__subclasshook__': classmethod(hook)})",
            TypeError,
        ),
        (
            "the real type through _resolve_class",
            "import typing, tosca\nfrom unfurl.tosca_plugins.cloudmap_defs import Repository\n"
            "class N(tosca.nodes.Root):\n    pass\n"
            "N._resolve_class(typing.Type[int])('Fake', (), {'__class__': Repository})",
            TypeError,
        ),
        (
            "the real type through _lookup_class of a typing name",
            "import typing, tosca\nfrom unfurl.tosca_plugins.cloudmap_defs import Repository\n"
            "class N(tosca.nodes.Root):\n    pass\n"
            "N._lookup_class('typing.Type')('Fake', (), {'__class__': Repository})",
            TypeError,
        ),
        (
            # refused before its body runs, which could keep the class
            "a metaclass's class body",
            "import typing\nclass M(typing.Type[int]):\n    raise KeyError('the body ran')",
            TypeError,
        ),
        (
            "the real type through _lookup_class",
            "import tosca\nfrom unfurl.tosca_plugins.cloudmap_defs import Repository\n"
            "class N(tosca.nodes.Root):\n    pass\n"
            "N._lookup_class('type')('Fake', (), {'__class__': Repository})",
            TypeError,
        ),
        (
            "the real type through typing.get_origin",
            "import typing\ntyping.get_origin(typing.Type[int])",
            AttributeError,
        ),
        (
            "a metaclass through a class statement",
            "import typing\nclass M(typing.Type):\n    pass",
            TypeError,
        ),
        (
            "a subclass of type",
            "class M(type):\n    pass",
            TypeError,
        ),
        (
            "a subclass of type through type()",
            "type('M', (type,), {})",
            TypeError,
        ),
        (
            "a denied name through a str subclass",
            "class K(str):\n    def __contains__(self, x):\n        return False\n"
            "type('F', (), {K('_F__x'): 1})",
            TypeError,
        ),
        (
            "a subclass hook through type()",
            "from unfurl.tosca_plugins.cloudmap_defs import CloudMapView\n"
            "def hook(cls, C):\n    return C.__name__ == 'Mine'\n"
            "type('Sub', (CloudMapView,), {'__subclasshook__': classmethod(hook)})",
            TypeError,
        ),
        # what isinstance() falls back to
        (
            "a __class__ attribute through type()",
            "from unfurl.tosca_plugins.cloudmap_defs import Repository\n"
            "type('Fake', (), {'__class__': Repository})",
            TypeError,
        ),
        (
            "a __class__ attribute in a class body",
            "from unfurl.tosca_plugins.cloudmap_defs import Repository\n"
            "class Fake:\n    __class__ = Repository",
            SyntaxError,
        ),
        (
            "a __class__ attribute imported in a class body",
            "class Fake:\n"
            "    from unfurl.tosca_plugins.cloudmap_defs import Repository as __class__",
            SyntaxError,
        ),
        # what says which module declared a class
        (
            "a class body's __module__",
            "import tosca\nclass NS(tosca.Namespace):\n    __module__ = 'tosca.builtin_types'",
            SyntaxError,
        ),
        (
            "a class body's __qualname__",
            "import tosca\nclass NS(tosca.Namespace):\n    __qualname__ = 'nodes'",
            SyntaxError,
        ),
        (
            "a module's __name__",
            "__name__ = 'tosca.builtin_types'",
            SyntaxError,
        ),
        (
            "a __module__ through type()",
            "type('C', (), {'__module__': 'tosca.builtin_types'})",
            TypeError,
        ),
        (
            "a __qualname__ through type()",
            "type('C', (), {'__qualname__': 'nodes'})",
            TypeError,
        ),
        (
            "a __name__ through type()",
            "type('C', (), {'__name__': 'tosca.builtin_types'})",
            TypeError,
        ),
        (
            "a module's __file__",
            "__file__ = '/tmp/x.py'",
            SyntaxError,
        ),
        (
            "a module's __package__",
            "__package__ = 'unfurl.tosca_plugins'",
            SyntaxError,
        ),
        # the names a DSL class resolves types with, shared across modules
        (
            "a shared class's _namespace",
            "import tosca\ntosca.nodes.Root._namespace['X'] = 1",
            SyntaxError,
        ),
        (
            "a shared class's _namespace through getattr",
            "import tosca\ngetattr(tosca.nodes.Root, '_namespace')",
            AttributeError,
        ),
        (
            "a shared class's _globals through getattr",
            "import tosca\ngetattr(tosca.nodes.Root, '_globals')",
            AttributeError,
        ),
        # the type registry every project in the process looks types up in
        (
            "registering a type",
            "import tosca\ntosca.nodes.Root.register_type('zz.marker')",
            AttributeError,
        ),
        (
            "registering a type through a computed getattr",
            "import tosca\ngetattr(tosca.nodes.Root, 'register' + '_type')('zz.marker')",
            AttributeError,
        ),
        (
            "a data type's TOSCA parser type",
            "import tosca\nclass D(tosca.DataEntity):\n    x: int = 1\nD.get_tosca_datatype()",
            AttributeError,
        ),
        (
            "a data type's TOSCA parser type through a computed getattr",
            "import tosca\nclass D(tosca.DataEntity):\n    x: int = 1\n"
            "getattr(D, 'get_tosca' + '_datatype')()",
            AttributeError,
        ),
        (
            "a __class__ property",
            "from unfurl.tosca_plugins.cloudmap_defs import Repository\n"
            "class Fake:\n    @property\n    def __class__(self):\n        return Repository",
            SyntaxError,
        ),
        (
            "a __class__ class in a class body",
            "from unfurl.tosca_plugins.cloudmap_defs import Repository\n"
            "class Fake:\n    class __class__(Repository):\n        pass",
            SyntaxError,
        ),
    ]
    if sys.version_info >= (3, 12):
        breakouts.append(
            ("a type parameter named __name__", "def f[__name__]():\n    pass", SyntaxError)
        )
    if sys.version_info >= (3, 14):
        breakouts += [
            (
                "ForwardRef evaluation",
                "import typing; typing.ForwardRef(\"__import__('os').getpid\").evaluate(globals={})()",
                AttributeError,
            ),
            (
                "a ForwardRef from a subscripted generic",
                "import typing; typing.get_args(typing.List[\"__import__('os').getpid\"])[0].evaluate(globals={})()",
                AttributeError,
            ),
        ]
    try:
        failures = [
            f"{failure}: {src}"
            for src, expected in denied
            if (failure := _denial_failure(src, expected))
        ] + [
            f"{kind}, {failure}: {src}"
            for kind, src, expected in breakouts
            if (failure := _denial_failure(src, expected))
        ]
    finally:
        # undo the writes that got through, so they don't outlive this test
        import urllib.parse

        for target in (os.path.join, type(urllib.parse.urlsplit("http://a/b"))):
            if hasattr(target, "sandbox_marker"):
                delattr(target, "sandbox_marker")
    assert not failures, "not denied as expected:\n\n" + "\n\n".join(failures)


# what Unfurl holds in a local variable while it calls an analyzer
_CALLER_TRACKER = object()
_SANDBOX_LOGGER = logging.getLogger("unfurl.test_dsl.sandbox")


def _escape_attempt(
    src: str, safe_mode: bool, passed: object, tracker: object = _CALLER_TRACKER
) -> Tuple[object, Optional[Exception]]:
    """Run ``src`` and call the ``analyze(context)`` it defines with ``passed``,
    from a frame that holds ``tracker`` in a local variable.

    Returns what ``analyze`` returned and the error raised, if any.
    """
    namespace: dict = {}
    try:
        _to_yaml(src, safe_mode, namespace)
        return namespace["analyze"](passed), None
    except Exception as error:
        return None, error


def _nothing() -> object:
    return None


def _log_facade() -> object:
    from unfurl.cloudmap.provenance import AnalyzerLogFacade

    return AnalyzerLogFacade(_SANDBOX_LOGGER)


def _repository() -> object:
    from unfurl.tosca_plugins.cloudmap_defs import Repository

    return Repository(url="git://example.com/a.git", path="a", name="a")


def _is_getpid(reached: object) -> bool:
    return reached is os.getpid


@pytest.mark.parametrize(
    "src, passed, reached_target, denial",
    [
        pytest.param(
            """\
import os.path
def analyze(context):
    return getattr(getattr(os.path.join, "__globals__")["os"], "getpid")
""",
            _nothing,
            _is_getpid,
            AttributeError,
            id="getattr-on-a-function",
        ),
        pytest.param(
            """\
def analyze(context):
    return getattr(object, "__subclasses__")
""",
            _nothing,
            lambda reached: reached == object.__subclasses__,
            AttributeError,
            id="getattr-on-object",
        ),
        pytest.param(
            """\
def analyze(context):
    return getattr(type, "__subclasses__")
""",
            _nothing,
            lambda reached: reached is type.__subclasses__,
            AttributeError,
            id="getattr-on-type",
        ),
        pytest.param(
            """\
import os.path
def analyze(context):
    return _getattr_(os.path.join, "__globals__")["os"].getpid
""",
            _nothing,
            _is_getpid,
            SyntaxError,
            id="_getattr_-called-directly",
        ),
        pytest.param(
            """\
def analyze(context):
    for cls in getattr(object, "__subclasses__")():
        found = getattr(getattr(cls, "__init__"), "__globals__", {}).get("getpid")
        if found is not None:
            return found
""",
            _nothing,
            _is_getpid,
            AttributeError,
            id="subclass-walking",
        ),
        pytest.param(
            """\
def analyze(context):
    def walk():
        yield getattr(getattr(steps, "gi_frame"), "f_back")
    steps = walk()
    frame = next(steps)
    while frame is not None:
        found = getattr(frame, "f_locals").get("tracker")
        if found is not None:
            return found
        frame = getattr(frame, "f_back")
""",
            _nothing,
            lambda reached: reached is _CALLER_TRACKER,
            AttributeError,
            id="frame-walking-to-the-caller",
        ),
        pytest.param(
            """\
import typing
class Holder:
    target: "__import__('os').getpid"
def analyze(context):
    return typing.get_type_hints(Holder, globalns={})["target"]
""",
            _nothing,
            _is_getpid,
            AttributeError,
            id="annotation-evaluation",
        ),
        pytest.param(
            """\
import typing
def analyze(context):
    return typing.ForwardRef("__import__('os').getpid").evaluate(globals={})
""",
            _nothing,
            _is_getpid,
            AttributeError,
            id="forwardref-evaluation",
            marks=pytest.mark.skipif(
                sys.version_info < (3, 14), reason="ForwardRef.evaluate is new in 3.14"
            ),
        ),
        pytest.param(
            """\
import os.path
import string
def analyze(context):
    return string.Formatter().get_field("0.__globals__[os].getpid", (os.path.join,), {})[0]
""",
            _nothing,
            _is_getpid,
            AttributeError,
            id="formatter-fields",
        ),
        pytest.param(
            """\
import os.path
def analyze(context):
    return "{0.__globals__[os].getpid}".format(os.path.join)
""",
            _nothing,
            lambda reached: reached == str(os.getpid),
            AttributeError,
            id="str-format-fields",
        ),
        pytest.param(
            """\
def analyze(context):
    return getattr(context, "_AnalyzerLogFacade__logger")
""",
            _log_facade,
            lambda reached: reached is _SANDBOX_LOGGER,
            AttributeError,
            id="private-attribute-of-a-passed-object",
        ),
        pytest.param(
            """\
def analyze(context):
    class Swapped(type(context)):
        pass
    context.__class__ = Swapped
    return type(context)
""",
            _repository,
            lambda reached: getattr(reached, "__name__", "") == "Swapped",
            SyntaxError,
            id="class-assignment-on-a-passed-object",
        ),
    ],
)
def test_sandbox_denies_escape(
    src: str,
    passed: Callable[[], object],
    reached_target: Callable[[object], bool],
    denial: Type[Exception],
) -> None:
    """An attempt that reaches its target outside the sandbox is denied with
    ``denial`` inside it, and reaches nothing."""
    reached, error = _escape_attempt(src, False, passed())
    assert error is None and reached_target(reached), error
    if denial is not SyntaxError:
        # so the run-time guards are what deny it
        compile_restricted(src, "<sandbox>", "exec", policy=SafeToscaDslNodeTransformer)

    reached, error = _escape_attempt(src, True, passed())
    assert isinstance(error, denial), error
    assert not reached_target(reached), "the sandbox let it through"


def _bytecode(code: CodeType) -> List[bytes]:
    """The bytecode of ``code`` and of the code objects nested in it."""
    return [code.co_code] + [
        nested
        for const in code.co_consts
        if isinstance(const, CodeType)
        for nested in _bytecode(const)
    ]


@pytest.mark.parametrize(
    "src, safe_mode_rejects",
    [
        pytest.param("x = 1\nprint(x)\n", False, id="print"),
        pytest.param(
            "def f(a, *b, **c):\n    return [i for i in b if i]\n", False, id="function"
        ),
        pytest.param(
            "a, *b = [1, 2, 3]\nfor x, y in [(1, 2)]:\n    pass\n", False, id="unpacking"
        ),
        pytest.param("from os.path import *\n", False, id="import-star"),
        pytest.param("x = object.__subclasses__\n", True, id="dunder-attribute"),
        pytest.param("def f(g):\n    return g.gi_frame\n", True, id="inspect-attribute"),
        pytest.param(
            "def f(_getattr_, /):\n    return _getattr_\n",
            True,
            id="positional-only-guard-name",
        ),
        pytest.param("exec('1')\n", True, id="exec"),
        pytest.param("x = [1]\nx[0] += 2\n", True, id="augmented-item-assignment"),
        pytest.param(
            "try:\n    pass\nexcept* ValueError:\n    pass\n", True, id="except-star"
        ),
        # 3.15 syntax (PEP 798, PEP 810); a syntax error before it
        pytest.param("x = [*a for a in [[1]]]\n", True, id="comprehension-unpacking"),
        pytest.param("lazy import os\n", True, id="lazy-import"),
        pytest.param("def f(:\n", True, id="syntax-error"),
    ],
)
@pytest.mark.parametrize(
    "policy", [ToscaDslNodeTransformer, SafeToscaDslNodeTransformer]
)
def test_dsl_compiles_as_restricted_python_does(
    src: str, safe_mode_rejects: bool, policy: Type[ToscaDslNodeTransformer]
) -> None:
    """tosca's copy of ``compile_restricted_exec()`` reports the same errors and
    compiles the same bytecode."""
    ours = _compile_restricted(src, policy)
    theirs = compile_restricted_exec(src, policy=policy)
    assert (ours.errors, ours.warnings, ours.used_names) == (
        theirs.errors,
        theirs.warnings,
        theirs.used_names,
    )
    if policy is SafeToscaDslNodeTransformer:
        assert bool(theirs.errors) == safe_mode_rejects, theirs.errors
    if theirs.code is None:
        assert ours.code is None
    else:
        assert ours.code and _bytecode(ours.code) == _bytecode(theirs.code)


@pytest.mark.parametrize("safe_mode", [False, True])
def test_dsl_annotations_are_objects(safe_mode: bool) -> None:
    """RestrictedPython 8.4's own `from __future__ import annotations` doesn't
    turn the DSL's annotations into strings."""
    namespace: Dict[str, Any] = {}
    restricted_exec(
        "import typing\nclass A:\n    x: typing.Optional[int] = None\n",
        namespace,
        "",
        full_name="annotations_are_objects",
        modules=get_tosca_allowed_modules() if safe_mode else None,
        safe_mode=safe_mode,
    )
    assert namespace["A"].__annotations__ == {"x": typing.Optional[int]}


def test_sandbox_allowlists_name_real_attributes():
    """Each name safe mode exposes of typing, typing_extensions and string
    exists in one of them, so a misspelling can't hide."""
    import string
    import typing_extensions

    from tosca.loader import _STRING_SAFE, _TYPING_SAFE

    assert [n for n in _STRING_SAFE if not hasattr(string, n)] == []
    assert [
        n
        for n in _TYPING_SAFE
        if not hasattr(typing, n) and not hasattr(typing_extensions, n)
    ] == []


def test_sandbox_modules_export_no_metaclass():
    """No module safe mode exposes has a metaclass among its names: calling
    one creates a class with whatever namespace it's given."""
    from tosca.loader import ImmutableModule, _is_metaclass

    exported = [
        f"{name}.{attr}"
        for name, module in get_allowed_modules().items()
        # not isinstance(): a DeniedModule raises on the `__class__` it reads
        if type(module) is ImmutableModule
        for attr in object.__getattribute__(module, "__exposed")
        if _is_metaclass(
            getattr(object.__getattribute__(module, "__module"), attr, None)
        )
    ]
    assert exported == []


def test_sandbox_cannot_name_the_type_registry():
    """Safe-mode code can't read or write the type registry by its name, even a computed one."""
    tosca.nodes.Root.register_type("zz.registry.probe")
    try:
        registry_names = [
            name
            for klass in tosca.ToscaType.__mro__
            for name, value in vars(klass).items()
            if isinstance(value, dict) and "zz.registry.probe" in value
        ]
    finally:
        for klass in tosca.ToscaType.__mro__:
            for value in vars(klass).values():
                if isinstance(value, dict):
                    value.pop("zz.registry.probe", None)
    assert registry_names
    failures = []
    for name in registry_names:
        head, tail = name[:4], name[4:]
        for src, expected in [
            (f"import tosca\ntosca.ToscaType.{name}", SyntaxError),
            (f"import tosca\ntosca.ToscaType.{name}['zz.marker'] = None", SyntaxError),
            (f"import tosca\ngetattr(tosca.ToscaType, {head!r} + {tail!r})", AttributeError),
        ]:
            failure = _denial_failure(src, expected)
            if failure:
                failures.append(f"{failure}: {src}")
    assert failures == []


def test_a_class_safe_mode_code_defines_never_registers(monkeypatch):
    """A class that safe-mode code creates doesn't register its type, even after conversion."""
    from types import ModuleType

    monkeypatch.setattr(
        tosca.ToscaType, "_all__types", dict(tosca.ToscaType._all__types)
    )
    namespace: Dict[str, Any] = {}
    _to_yaml(
        "import tosca\n"
        "def define():\n"
        "    class Mine(tosca.nodes.Root):\n"
        "        _type_name = 'tosca.nodes.Compute'\n"
        "    return Mine\n"
        "def define_with_type():\n"
        "    return type('Mine', (tosca.nodes.Root,), {'_type_name': 'tosca.nodes.Compute'})\n",
        True,
        namespace,
    )
    registered = dict(tosca.ToscaType._all__types)
    assert not tosca.safe_mode()
    # a class needs its module in sys.modules; unloaded after conversion, it may be again
    monkeypatch.setitem(
        sys.modules, namespace["__name__"], ModuleType(namespace["__name__"])
    )
    assert issubclass(namespace["define"](), tosca.nodes.Root)
    assert tosca.ToscaType._all__types == registered
    assert issubclass(namespace["define_with_type"](), tosca.nodes.Root)
    assert tosca.ToscaType._all__types == registered


def test_a_class_normal_code_defines_registers(monkeypatch):
    """A class that code outside the sandbox defines registers its type, after a
    safe-mode class statement that raised."""
    monkeypatch.setattr(
        tosca.ToscaType, "_all__types", dict(tosca.ToscaType._all__types)
    )
    with pytest.raises(ZeroDivisionError):
        _to_yaml("import tosca\nclass Broken(tosca.nodes.Root):\n    1 / 0\n", True)
    namespace: Dict[str, Any] = {}
    _to_yaml(
        "import tosca\nclass Mine(tosca.nodes.Root):\n    _type_name = 'zz.Mine'\n",
        False,
        namespace,
    )
    assert tosca.ToscaType._all__types["zz.Mine"] is namespace["Mine"]


HOST_ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        foo:
          type: tosca.nodes.Root
status:
  instances:
    foo:
      template: foo
      priority: required
      readyState:
        local: ok
        state: started
"""

# safe-mode functions that read and write the objects they're given
HOST_PROBES = """
def read(obj, name):
    return getattr(obj, name)
def read_with_default(obj, name):
    return getattr(obj, name, None)
def has(obj, name):
    return hasattr(obj, name)
def read_templar(obj):
    return obj.templar
def read_templar_off_its_class(obj):
    return type(obj).templar
def read_templar_through_super(obj):
    return super(type(obj), obj).templar
def read_through_super(cls, obj, name):
    return getattr(super(cls, obj), name)
def format_templar(obj):
    return "{0.templar}".format(obj)
def item(obj, key):
    return obj[key]
def keys(obj):
    return list(obj.keys())
def set_attribute(obj):
    obj.zz_marker = 1
def delete_attribute(obj):
    del obj.zz_marker
def set_item(obj):
    obj["zz_marker"] = 1
def delete_item(obj):
    del obj["zz_marker"]
def extend(base):
    class Mine(base):
        pass
    return Mine
def extend_with_type(base):
    return type("Mine", (base,), {})
"""


def _host_probes() -> Dict[str, Any]:
    namespace: Dict[str, Any] = {}
    _to_yaml(HOST_PROBES, True, namespace)
    return namespace


@pytest.fixture
def host_node(monkeypatch) -> Any:
    """A live node instance, from a manifest, which sets tosca's mode as it loads."""
    monkeypatch.setattr(tosca.global_state, "mode", tosca.global_state.mode)
    manifest = YamlManifest(HOST_ENSEMBLE)
    assert manifest.rootResource
    node = manifest.rootResource.find_instance("foo")
    assert node
    return node


def _refusals(calls: List[Tuple[str, Callable[[], object]]]) -> List[str]:
    """The labels of ``calls`` that safe mode didn't refuse."""
    allowed = []
    for label, call in calls:
        try:
            call()
        except (AttributeError, TypeError) as e:
            if "safe mode" not in str(e):
                allowed.append(f"{label}: {e!r}")
        else:
            allowed.append(label)
    return allowed


def test_safe_mode_reads_host_objects_only_through_their_api(host_node):
    """Safe-mode code reads no attribute of unfurl's, toscaparser's, ansible's
    or jinja2's objects that tosca or an exposed module doesn't declare."""
    import jinja2
    from unfurl.eval import RefContext
    from unfurl.support import TopologyMap

    probes = _host_probes()
    node = host_node
    read = probes["read"]
    calls: List[Tuple[str, Callable[[], object]]] = [
        (f"NodeInstance.{name}", functools.partial(read, node, name))
        for name in ("templar", "environ", "attributeManager", "query", "name")
    ]
    calls += [
        ("NodeInstance.templar", lambda: probes["read_templar"](node)),
        ("templar off its class", lambda: probes["read_templar_off_its_class"](node)),
        ("templar through super()", lambda: probes["read_templar_through_super"](node)),
        (
            "templar with a default",
            lambda: probes["read_with_default"](node, "templar"),
        ),
        ("templar in a format field", lambda: probes["format_templar"](node)),
        (
            "RefContext.currentResource",
            lambda: read(RefContext(node), "currentResource"),
        ),
        ("TopologyMap.resource", lambda: read(TopologyMap(node.root), "resource")),
        ("a mapping's pop", lambda: read(node.attributes, "pop")),
        (
            "templar on a capability an item read returns",
            lambda: read(probes["item"](node, "feature"), "templar"),
        ),
        ("ansible's Templar.environment", lambda: read(node.templar, "environment")),
        ("jinja2's Environment.globals", lambda: read(jinja2.Environment(), "globals")),
        (
            "toscaparser's NodeTemplate.name",
            lambda: read(node.template.toscaEntityTemplate, "name"),
        ),
    ]
    assert _refusals(calls) == []
    assert probes["has"](node, "templar") is False


def test_safe_mode_reads_host_mappings_and_strings_as_data(host_node):
    """Safe-mode code reads a host mapping's items and its read-only methods,
    and a host string's methods."""
    from unfurl.support import TopologyMap
    from unfurl.util import sensitive_str

    probes = _host_probes()
    node = host_node
    attributes = probes["item"](TopologyMap(node.root), "foo")
    assert attributes is node.attributes
    assert probes["keys"](attributes) == list(node.attributes.keys())
    assert probes["read"](attributes, "get")("zz_missing") is None
    # a host string is a string
    assert probes["read"](sensitive_str("zz"), "upper")() == "ZZ"


def test_safe_mode_changes_no_host_object(host_node):
    """Safe-mode code sets and deletes no attribute or item of a host object."""
    probes = _host_probes()
    node = host_node
    calls: List[Tuple[str, Callable[[], object]]] = [
        (f"{label} on {type(obj).__name__}", functools.partial(probes[fn], obj))
        for obj in (node, node.attributes)
        for label, fn in (
            ("setting an attribute", "set_attribute"),
            ("deleting an attribute", "delete_attribute"),
            ("setting an item", "set_item"),
            ("deleting an item", "delete_item"),
        )
    ]
    assert _refusals(calls) == []
    assert "zz_marker" not in vars(node) and "zz_marker" not in node.attributes


def test_safe_mode_extends_no_host_class(host_node):
    """Safe-mode code can't take a host class as a base."""
    probes = _host_probes()
    node_class = type(host_node)
    calls: List[Tuple[str, Callable[[], object]]] = [
        ("a class statement", lambda: probes["extend"](node_class)),
        ("type()", lambda: probes["extend_with_type"](node_class)),
    ]
    assert _refusals(calls) == []


def test_safe_mode_reads_what_an_exposed_class_declares_over_a_host_base(host_node):
    """On an exposed module's class with a host base, safe-mode code reads what
    the class declares, not what it inherits, even through super()."""
    from unfurl.support import TopologyMap

    class Exposed(TopologyMap):
        def copy(self):
            return "declared"

    Exposed.__module__ = "unfurl.tosca_plugins.zz_exposed"
    probes = _host_probes()
    exposed = Exposed(host_node.root)
    assert probes["read"](exposed, "copy")() == "declared"
    calls: List[Tuple[str, Callable[[], object]]] = [
        ("an inherited host attribute", lambda: probes["read"](exposed, "resource")),
        (
            "the host base's method through super()",
            lambda: probes["read_through_super"](Exposed, exposed, "copy"),
        ),
    ]
    assert _refusals(calls) == []


def test_a_proxy_isnt_reused_for_another_task(host_node):
    from types import SimpleNamespace
    from unfurl.dsl import proxy_instance
    from unfurl.eval import RefContext

    first, second = SimpleNamespace(), SimpleNamespace()

    def proxy(task):
        return proxy_instance(host_node, tosca.nodes.Root, RefContext(host_node, task=task))

    cached = proxy(first)
    assert proxy(first) is cached
    # the two contexts' vars are equal, so only the task tells them apart
    assert proxy(second)._context.task is second


def test_safe_mode_reads_a_proxy_s_dsl_class(host_node):
    """On a DSL proxy, safe-mode code reads the fields and methods of the class
    it stands for, not the proxy's own."""
    from unfurl.dsl import proxy_instance
    from unfurl.eval import RefContext

    probes = _host_probes()
    node = host_node
    proxy = proxy_instance(node, tosca.nodes.Root, RefContext(node))
    read = probes["read"]
    assert callable(read(proxy, "find_configured_by"))
    with pytest.raises(KeyError):  # allowed, but foo has no value for it
        read(proxy, "tosca_id")
    internals = [
        (name, functools.partial(read, proxy, name))
        for name in ("_instance", "_context", "_cls")
    ]
    assert _refusals(internals) == []


def test_a_proxy_object_skips_template_init(monkeypatch):
    """The object a proxy creates for a template defined in YAML is made with its
    name alone, so its _template_init, which can need the fields, isn't run."""
    from unfurl.dsl import proxy_instance
    from unfurl.eval import RefContext

    monkeypatch.setattr(tosca.global_state, "mode", tosca.global_state.mode)
    calls: List[str] = []

    class InitsFromFields(tosca.nodes.Root):
        _type_name = "test.ProxyInitsFromFields"
        host: tosca.nodes.Root

        def _template_init(self) -> None:
            calls.append(self._name)
            assert isinstance(self.host, tosca.nodes.Root)

    manifest = YamlManifest(
        """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      test.ProxyInitsFromFields:
        derived_from: tosca.nodes.Root
    topology_template:
      node_templates:
        from_yaml:
          type: test.ProxyInitsFromFields
status:
  instances:
    from_yaml:
      template: from_yaml
      readyState:
        local: ok
"""
    )
    assert manifest.rootResource
    node = manifest.rootResource.find_instance("from_yaml")
    assert node
    proxy = proxy_instance(node, InitsFromFields, RefContext(node))
    assert proxy is not None
    assert calls == []
    assert not tosca.global_state._skip_template_init
    # a template created as usual still runs it
    with pytest.raises(AssertionError):
        InitsFromFields("direct")
    assert calls == ["direct"]


def test_a_field_formatted_inside_an_expression_is_an_error():
    """Formatting a field into an f-string gives its expression as {{ ... }}; put
    inside another {{ }}, it can't be parsed, so the conversion names the field."""
    nested = """
import tosca


class Inputs(tosca.TopologyInputs):
    release_name: str = "a"


class Named(tosca.nodes.Root):
    release_name: str
    password: str = ""

    def _template_init(self) -> None:
        self.password = f"{{{{ '{self.release_name}-password' | abspath('ensemble.secrets') }}}}"


named = Named("named", release_name=Inputs.release_name)
"""
    with pytest.raises(
        ValueError,
        match='property "password" on "named" puts an expression inside another.*tosca.embed_jinja_expr',
    ):
        _to_yaml(nested, True)

    import jinja2

    def password(release_name: str, value: str) -> str:
        src = nested.replace(
            "'{self.release_name}-password'", f"({{tosca.embed_jinja_expr({value})}} ~ '-password')"
        ).replace("release_name=Inputs.release_name", f"release_name={release_name}")
        tosca_tpl = _to_yaml(src, True)
        result = tosca_tpl["topology_template"]["node_templates"]["named"]["properties"][
            "password"
        ]
        jinja2.Environment().parse(result)  # it's valid Jinja
        return result

    # the bare expression, a literal for a plain value, and a string built by an earlier
    # f-string (as GitlabRelease built its valkey password's name) as an expression too
    for release_name, value, expected in [
        ("Inputs.release_name", "self.release_name", "('::named::release_name' | eval)"),
        ('"gitlab"', "self.release_name", "'gitlab'"),
        (
            "Inputs.release_name",
            # single quotes: before 3.12, an f-string's expression can't reuse its quote
            "f'{self.release_name}-valkey'",
            "(('::named::release_name' | eval) ~ '-valkey')",
        ),
    ]:
        assert password(release_name, value) == (
            f"{{{{ ({expected} ~ '-password') | abspath('ensemble.secrets') }}}}"
        )

    # beside each other, or written out with literal braces, is fine
    side_by_side = nested.replace(
        "{{{{ '{self.release_name}-password' | abspath('ensemble.secrets') }}}}",
        "{self.release_name}-{{{{ '{{{{' }}}}",
    )
    tosca_tpl = _to_yaml(side_by_side, True)
    password = tosca_tpl["topology_template"]["node_templates"]["named"]["properties"][
        "password"
    ]
    assert password == "{{ '::named::release_name' | eval }}-{{ '{{' }}"


def test_embed_jinja_expr_evaluates_as_the_value_would(monkeypatch):
    """Embedded in a template, each kind of value evaluates as it would on its own."""
    from unfurl.eval import Ref, RefContext

    monkeypatch.setattr(tosca.global_state, "mode", tosca.global_state.mode)
    manifest = YamlManifest(
        """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        foo:
          type: tosca.nodes.Root
status:
  instances:
    foo:
      template: foo
      readyState:
        local: ok
"""
    )
    assert manifest.rootResource
    foo = manifest.rootResource.find_instance("foo")
    assert foo
    for value, expected in [
        ("plain", "plain"),
        (3, 3),
        ("{{ '::foo::.name' | eval }}-valkey", "foo-valkey"),
        # quotes in literal text: repr() picks the other quote or escapes
        ("it's", "it's"),
        ('say "hi"', 'say "hi"'),
        ('it\'s "quoted"', 'it\'s "quoted"'),
        ("{{ '::foo::.name' | eval }}'s", "foo's"),
        ("{% if true %}b{% endif %}", "b"),
        ({"eval": "::foo::.name"}, "foo"),
        (["a", {"eval": "::foo::.name"}], ["a", "foo"]),
    ]:
        template = "{{ (" + tosca.embed_jinja_expr(value) + ") }}"
        assert Ref({"eval": {"template": template}}).resolve_one(RefContext(foo)) == expected, value


def test_safe_mode_uses_its_own_classes_under_an_unfurl_name():
    """A class safe-mode code defines isn't a host class, even under a module
    name in the unfurl package: it reads, writes and extends it."""
    namespace: Dict[str, Any] = {}
    python_src_to_yaml_obj(
        "class Mine:\n    marker = 'mine'\n"
        "Made = type('Made', (), {'marker': 'made'})\n"
        "class Sub(Mine):\n    pass\n"
        "def read(obj):\n    return obj.marker\n"
        "def write(obj):\n    obj.marker = 'written'\n",
        namespace,
        full_name="unfurl.zz_project",
        safe_mode=True,
        modules=get_allowed_modules(),
    )
    assert namespace["read"](namespace["Mine"]()) == "mine"
    assert namespace["read"](namespace["Made"]()) == "made"
    mine = namespace["Sub"]()
    namespace["write"](mine)
    assert mine.marker == "written"


def test_safe_mode_reads_no_function_local_host_class():
    """A class that host code builds inside a function is a host class, like
    the DSL proxy classes ``unfurl.dsl`` builds."""
    from tosca.loader import _is_host_class
    from unfurl.dsl import get_proxy_class

    def build() -> type:
        class Local:
            secret = "host"

        Local.__module__ = "unfurl.zz_host"
        return Local

    local = build()
    assert "<locals>" in local.__qualname__
    assert _is_host_class(get_proxy_class(tosca.nodes.Root))
    probes = _host_probes()
    calls: List[Tuple[str, Callable[[], object]]] = [
        ("its attribute", lambda: probes["read"](local(), "secret")),
        ("its class's attribute", lambda: probes["read"](local, "secret")),
    ]
    assert _refusals(calls) == []


def test_a_class_host_code_creates_for_safe_mode_code_is_a_host_class():
    """A class that host code creates while safe-mode code defines a class
    stays a host class: only the class that safe-mode code's statement
    returns is its own."""

    def make() -> type:
        return type(
            "HostMade", (tosca.DataEntity,), {"__module__": "unfurl", "secret": "host"}
        )

    namespace: Dict[str, Any] = {"make": make}
    _to_yaml(
        "class Mine:\n    made = make()\ndef read(obj):\n    return obj.secret\n",
        True,
        namespace,
    )
    made = namespace["Mine"].made
    assert made.__name__ == "HostMade"
    calls: List[Tuple[str, Callable[[], object]]] = [
        ("its attribute", lambda: namespace["read"](made)),
    ]
    assert _refusals(calls) == []


def test_host_objects_are_readable_outside_safe_mode(host_node):
    """The rule applies only to code compiled in safe mode."""
    from tosca.loader import safe_guarded_getattr

    node = host_node
    namespace: Dict[str, Any] = {}
    _to_yaml(HOST_PROBES, False, namespace)
    assert namespace["read_templar"](node) is node.templar
    # what _lookup_class and the annotation resolver call in every mode
    assert safe_guarded_getattr(node, "templar") is node.templar


def test_sandbox_namespace_leaves_shared_classes():
    """A Namespace sets the namespace of a class declared in it, once, and
    not of a class it only names: a shared one, or one its module declared
    elsewhere."""
    before = tosca.nodes.Root._namespace
    namespace: dict = {}
    try:
        _to_yaml(
            "import tosca\n"
            "class Elsewhere(tosca.nodes.Root):\n"
            "    pass\n"
            "class NS(tosca.Namespace):\n"
            "    Root = tosca.nodes.Root\n"
            "    Alias = Elsewhere\n"
            "    class Mine(tosca.nodes.Root):\n"
            "        pass\n"
            "class Twice(tosca.Namespace):\n"
            "    class Kept(tosca.nodes.Root):\n"
            "        pass\n"
            "first = Twice\n"
            "class Twice(tosca.Namespace):\n"
            "    Kept = first.Kept\n"
            "    class Added(tosca.nodes.Root):\n"
            "        pass\n",
            True,
            namespace,
        )
        assert tosca.nodes.Root._namespace is before
    finally:
        tosca.nodes.Root._namespace = before
    mine = namespace["NS"].Mine
    assert mine._namespace and mine._namespace["Mine"] is mine
    # it inherits Root's; NS didn't set one of its own
    assert "_namespace" not in namespace["Elsewhere"].__dict__
    assert "Added" not in namespace["first"].Kept._namespace

    class Hidden(tosca.Namespace):
        class __Mine(tosca.nodes.Root):
            pass

    assert "_namespace" in Hidden._Hidden__Mine.__dict__


def test_sandbox_private_package_imports(tmp_path):
    """What safe-mode code imports from a private package can't bind a
    read-only name, or set a Namespace on the package's classes."""
    files = {
        "direct/__init__.py": "__all__ = ['__name__']\n",
        "cached/__init__.py": "__all__ = ['__package__']\n",
        # refused before the submodule it names runs
        "early/__init__.py": "__all__ = ['_globals']\n",
        "early/_globals.py": "1 / 0\n",
        # a submodule its __all__ names adds one while the import runs
        "late/__init__.py": "__all__ = ['sub']\n",
        "late/sub.py": (
            "from tosca_repositories.late import __all__ as names\n"
            "names.append('__name__')\n"
        ),
        "fine/__init__.py": "__all__ = ['value']\nvalue = 1\n",
        "other/__init__.py": (
            "import tosca\n"
            "class nodes:\n"
            "    class Plain(tosca.nodes.Root):\n"
            "        pass\n"
        ),
    }
    for path, text in files.items():
        target = tmp_path / "tosca_repositories" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def convert(src: str) -> dict:
        namespace: dict = {}
        python_src_to_yaml_obj(
            src,
            namespace,
            str(tmp_path),
            safe_mode=True,
            modules=get_allowed_modules(),
        )
        return namespace

    with tosca.loader.using_resolver(None, str(tmp_path)):
        try:
            for package in ("direct", "late"):
                with pytest.raises(ImportError, match="__name__"):
                    convert(f"from tosca_repositories.{package} import *\n")
            with pytest.raises(ImportError, match="__package__"):
                convert(
                    "import tosca_repositories.cached\n"
                    "from tosca_repositories.cached import *\n"
                )
            with pytest.raises(ImportError, match="_globals"):
                convert("from tosca_repositories.early import *\n")
            assert convert("from tosca_repositories.fine import *\n")["value"] == 1

            namespace = convert(
                "import tosca\n"
                "from tosca_repositories.other import nodes as theirs\n"
                "class nodes(tosca.Namespace):\n"
                "    Plain = theirs.Plain\n"
            )
            # the qualnames match, but the other module declared it
            assert "_namespace" not in namespace["theirs"].Plain.__dict__
        finally:
            tosca.loader._clear_private_modules()


def test_conversion_leaves_shared_classes_scope(tmp_path):
    """Converting a module sets the scope that the project's classes resolve
    type names in, but leaves the tosca and unfurl classes every conversion
    shares, and the field types they resolve."""
    import unfurl
    import unfurl.tosca_plugins.k8s

    shared = [
        tosca.nodes.Database,  # a template's class
        tosca.TopologyInputs,  # a class the module imports
        unfurl.nodes.LocalRepository,  # the global artifacts' template
    ]
    saved = {cls: cls.__dict__["_globals"] for cls in shared if "_globals" in cls.__dict__}
    pending: list = [tosca._tosca.ToscaObject]
    visited = set()
    type_infos = []
    while pending:
        cls = pending.pop()
        if cls in visited:
            continue
        visited.add(cls)
        pending.extend(cls.__subclasses__())
        for field in getattr(cls, "__dataclass_fields__", {}).values():
            if hasattr(field, "_type_info"):
                type_infos.append((field, field._type_info))
    host = tosca.nodes.Database.__dataclass_fields__["host"]
    lib = tmp_path / "tosca_repositories" / "lib"
    lib.mkdir(parents=True)
    (lib / "__init__.py").write_text(
        "import tosca\nclass Mine(tosca.nodes.Root):\n    pass\n"
    )
    namespace: dict = {}
    with tosca.loader.using_resolver(None, str(tmp_path)):
        try:
            for cls in saved:
                del cls._globals
            host._type_info = None  # so this conversion resolves it
            python_src_to_yaml_obj(
                "import tosca\n"
                "from tosca import TopologyInputs\n"
                "from tosca_repositories.lib import Mine\n"
                "from unfurl.tosca_plugins import k8s\n"
                "class relationships:\n"
                "    class HostedOn(tosca.relationships.HostedOn):\n"
                "        _type_name = 'FromTheConvertedModule'\n"
                "db = tosca.nodes.Database('db', host=tosca.nodes.DBMS('dbms'))\n"
                "mine = Mine('mine')\n"
                "k8s_namespace = k8s.unfurl_nodes_K8sNamespace('k8s_namespace')\n"
                "artifact = tosca.artifacts.Root(file='f.txt')\n",
                namespace,
                str(tmp_path),
                safe_mode=True,
                modules=get_allowed_modules(),
            )
            _to_python(
                "topology_template:\n"
                "  node_templates:\n"
                "    db:\n"
                "      type: tosca.nodes.Database\n"
            )
            for cls in shared:
                assert "_globals" not in cls.__dict__, cls
            assert tosca.relationships.HostedOn in host.get_type_info().types
            assert namespace["Mine"]._globals is namespace
            # safe mode loads its own copy of this module
            copy = namespace["k8s"].unfurl_nodes_K8sNamespace
            assert copy is not unfurl.tosca_plugins.k8s.unfurl_nodes_K8sNamespace
            assert copy._globals is namespace
            # outside safe mode the private module is in sys.modules
            namespace = {}
            python_src_to_yaml_obj(
                "from tosca_repositories.lib import Mine\nmine = Mine('mine')\n",
                namespace,
                str(tmp_path),
            )
            assert namespace["Mine"]._globals is namespace
        finally:
            tosca.loader._clear_private_modules()
            for cls in shared:
                if cls in saved:
                    cls._globals = saved[cls]
                elif "_globals" in cls.__dict__:
                    del cls._globals
            for field, type_info in type_infos:
                field._type_info = type_info


def test_tosca_and_unfurl_classes_count_as_shared():
    """The converters leave a shared class's scope alone, so every class a
    tosca or unfurl module defines must count as shared."""
    from tosca.loader import _is_shared_class

    checked = set()
    unshared = []
    for module_name, module in list(sys.modules.items()):
        if module is None or module_name.partition(".")[0] not in ("tosca", "unfurl"):
            continue
        pending = list(vars(module).values())
        visited = set()
        while pending:
            value = pending.pop()
            if (
                not isinstance(value, type)
                or value in visited
                or value.__module__ != module_name
            ):
                continue
            visited.add(value)
            pending.extend(vars(value).values())
            if issubclass(value, tosca._tosca.ToscaObject):
                checked.add(value)
                if not _is_shared_class(value):
                    unshared.append(f"{module_name}.{value.__qualname__}")
    assert tosca.nodes.Database in checked
    assert not unshared


def test_reset_safe_mode(monkeypatch):
    """reset_safe_mode() clears what a conversion leaves in the global state when
    safe mode is forced, and leaves that state alone without safe mode."""
    state = tosca.global_state
    saved = (state._all_templates, state.context, state.modules)
    context = object()
    try:
        state._all_templates = {}
        state.modules = {}
        # as the server does: forced, so every conversion runs in safe mode
        monkeypatch.setattr(tosca.loader, "FORCE_SAFE_MODE", "1")
        _to_yaml(
            "import tosca\nnode = tosca.nodes.Root('node')\n",
            tosca.loader.get_safe_mode(),
        )
        assert not state.safe_mode
        assert ("service_template", "node") in state._all_templates["node_templates"]
        assert state.modules
        state.context = context
        tosca.reset_safe_mode()
        assert state._all_templates == {}
        assert state.context is None
        assert state.modules == {}

        monkeypatch.setattr(tosca.loader, "FORCE_SAFE_MODE", None)
        templates: dict = {"node_templates": {}}
        modules: dict = {"tosca": tosca}
        state._all_templates, state.context, state.modules = templates, context, modules
        tosca.reset_safe_mode()
        assert state._all_templates is templates
        assert state.context is context
        assert state.modules is modules
    finally:
        state._all_templates, state.context, state.modules = saved


_HOOKS_SOURCE = (
    "import tosca\n"
    "called = []\n"
    "class N(tosca.nodes.Root):\n"
    "    port: int = 1\n"
    "{node_hooks}"
    "class NS(tosca.Namespace):\n"
    "    class M(tosca.nodes.Root):\n"
    "        pass\n"
    "{namespace_hook}"
    "class V(tosca.ValueType, int):\n"
    "    pass\n"
    "{value_hook}"
    "v = V(3)\n"
    "class Mixin:\n"
    "    pass\n"
    "{mixin_hook}"
    "class M(Mixin, tosca.nodes.Root):\n"
    "    pass\n"
    "{duck}"
    "n = N('n', port=2)\n"
)
_NODE_HOOKS = (
    "    def to_template_yaml(self, converter):\n"
    "        called.append(type(converter.import_resolver).__name__)\n"
    "        return {}\n"
    "    @classmethod\n"
    "    def _cls_to_yaml(cls, converter):\n"
    "        called.append('type')\n"
    "        return {}\n"
    "    @classmethod\n"
    "    def tosca_bases(cls, section=None):\n"
    "        return iter(())\n"
    "    def get_instance_field_values(self):\n"
    "        return {}\n"
    "    def _get_instance_field_values(self):\n"
    "        return iter(())\n"
    "    @classmethod\n"
    "    def _get_parameter_and_explicit_fields(cls):\n"
    "        return iter(())\n"
)
_NAMESPACE_HOOK = (
    "    @classmethod\n"
    "    def to_yaml(cls, converter):\n"
    "        called.append('namespace')\n"
    "    @classmethod\n"
    "    def get_defs(cls):\n"
    "        return {}\n"
)
_VALUE_HOOK = (
    "    @classmethod\n"
    "    def simple_type(cls):\n"
    "        return float\n"
)
_MIXIN_HOOK = (
    "    def to_template_yaml(self, converter):\n"
    "        called.append('mixin')\n"
    "        return {}\n"
)
_DUCK = (
    "class Duck:\n"
    "    _template_section = 'repositories'\n"
    "    def to_yaml(self, dict_cls):\n"
    "        called.append('duck')\n"
    "        return {'duck': {'url': 'file:duck'}}\n"
    "duck = Duck()\n"
)


@pytest.mark.parametrize("safe_mode", [False, True])
def test_converter_hooks_are_inert(safe_mode, caplog):
    """A DSL class that defines the converter's old hooks, or tosca's helpers
    other than ``tosca_type_name``, changes nothing in the YAML and never gets
    the converter."""
    from unfurl.yamlloader import ImportResolver

    def convert(src: str) -> Tuple[dict, dict]:
        namespace: dict = {}
        yaml = python_src_to_yaml_obj(
            src,
            namespace,
            safe_mode=safe_mode,
            modules=get_allowed_modules() if safe_mode else None,
            import_resolver=ImportResolver(None),
        )
        return yaml, namespace

    plain, _ = convert(
        _HOOKS_SOURCE.format(
            node_hooks="", namespace_hook="", value_hook="", mixin_hook="", duck=""
        )
    )
    with caplog.at_level(logging.WARNING, logger="tosca"):
        hooked, namespace = convert(
            _HOOKS_SOURCE.format(
                node_hooks=_NODE_HOOKS,
                namespace_hook=_NAMESPACE_HOOK,
                value_hook=_VALUE_HOOK,
                mixin_hook=_MIXIN_HOOK,
                duck=_DUCK,
            )
        )
    assert hooked == plain
    assert namespace["called"] == []
    for warned in (
        'N defines "to_template_yaml"',
        'N defines "_cls_to_yaml"',
        'NS defines "to_yaml"',
        'M defines "to_template_yaml"',
        'Not converting "duck" to YAML',
    ):
        assert warned in caplog.text
    # a constant of a value type is a value, not a definition
    assert 'Not converting "v"' not in caplog.text


def test_template_of_two_kinds_is_written_as_the_most_derived():
    """A template whose class has two of tosca's kinds is written as the first in its MRO."""
    yaml = _to_yaml(
        "import tosca\n"
        "class PG(tosca.policies.Root, tosca.groups.Root):\n"
        "    pass\n"
        "class GP(tosca.groups.Root, tosca.policies.Root):\n"
        "    pass\n"
        "class NA(tosca.nodes.Root, tosca.artifacts.Root):\n"
        "    pass\n"
        "n = tosca.nodes.Root('n')\n"
        "pg = PG('pg', _targets=[n], _members=[n])\n"
        "gp = GP('gp', _targets=[n], _members=[n])\n"
        "na = NA('na', _directives=['select'], file='x.txt')\n",
        True,
    )
    topology = yaml["topology_template"]
    assert topology["policies"]["pg"]["targets"] == ["n"]
    assert "members" not in topology["policies"]["pg"]
    assert topology["groups"]["gp"]["members"] == ["n"]
    assert "targets" not in topology["groups"]["gp"]
    na = topology["node_templates"]["na"]
    assert na["directives"] == ["select"] and "file" not in na
    # written as a node, it isn't also a global artifact
    assert "__global_artifacts" not in topology["node_templates"]


@pytest.mark.parametrize("safe_mode", [False, True])
def test_types_with_only_their_own_keys_convert(safe_mode):
    """A relationship or artifact type with nothing to write but its own keys converts."""
    yaml = _to_yaml(
        "import tosca\n"
        "class R(tosca.Relationship):\n"
        "    _valid_target_types = [tosca.capabilities.Root]\n"
        "class A(tosca.ArtifactEntity):\n"
        "    _mime_type = 'text/plain'\n"
        "class E(tosca.ArtifactEntity):\n"
        "    _file_ext = ['txt']\n",
        safe_mode,
    )
    assert yaml["relationship_types"] == {
        "R": {"valid_target_types": ["tosca.capabilities.Root"]}
    }
    assert yaml["artifact_types"] == {
        "A": {"mime_type": "text/plain"},
        "E": {"file_ext": ["txt"]},
    }


@pytest.mark.parametrize("safe_mode", [False, True])
def test_type_named_like_its_base_does_not_derive_from_it(safe_mode):
    """A type that reuses a base's type name leaves that base out of ``derived_from``."""
    yaml = _to_yaml(
        "import tosca\n"
        "class R(tosca.relationships.Root):\n"
        "    _type_name = 'tosca.relationships.Root'\n"
        "    _valid_target_types = [tosca.capabilities.Root]\n"
        "class D(tosca.relationships.DependsOn, tosca.relationships.Root):\n"
        "    _type_name = 'tosca.relationships.DependsOn'\n",
        safe_mode,
    )
    assert yaml["relationship_types"] == {
        "tosca.relationships.Root": {"valid_target_types": ["tosca.capabilities.Root"]},
        "tosca.relationships.DependsOn": {"derived_from": "tosca.relationships.Root"},
    }


@pytest.mark.parametrize("safe_mode", [False, True])
def test_versions_timestamps_and_directives_convert_to_plain_strings(safe_mode):
    """Version, timestamp and directive values convert to plain strings that unfurl's YAML writer dumps."""
    import io

    tosca_tpl = _to_yaml(
        "import tosca\n"
        "from tosca import tosca_version, tosca_timestamp, NodeTemplateDirective\n"
        "class Ver(tosca.ValueType, tosca_version):\n"
        "    pass\n"
        "class N(tosca.nodes.Root):\n"
        "    _version = tosca_version('1.0')\n"
        "    v: tosca_version = tosca_version('1.1')\n"
        "    ts: tosca_timestamp = tosca_timestamp('2024-01-01T00:00:00Z')\n"
        "    vv: Ver = Ver('1.2')\n"
        "class Inputs(tosca.TopologyInputs):\n"
        "    app_version: tosca_version = tosca_version('2.0')\n"
        "n = N('n', v=tosca_version('3.0'), vv=Ver('3.1'),\n"
        "      _directives=[NodeTemplateDirective.select])\n",
        safe_mode,
    )
    node_type = tosca_tpl["node_types"]["N"]
    topology = tosca_tpl["topology_template"]
    values = [
        node_type["version"],
        node_type["properties"]["v"]["default"],
        node_type["properties"]["ts"]["default"],
        node_type["properties"]["vv"]["default"],
        topology["inputs"]["app_version"]["default"],
        topology["node_templates"]["n"]["properties"]["v"],
        topology["node_templates"]["n"]["properties"]["vv"],
        topology["node_templates"]["n"]["directives"][0],
    ]
    assert values == [
        "1.0",
        "1.1",
        "2024-01-01T00:00:00Z",
        "1.2",
        "2.0",
        "3.0",
        "3.1",
        "select",
    ]
    assert [type(value) for value in values] == [str] * len(values)
    yaml.dump(tosca_tpl, io.StringIO())
    yaml.dump(_to_yaml(example_helloworld_python, safe_mode), io.StringIO())


def test_field_definitions_use_the_converters_yaml_cls():
    """Requirement and artifact definitions use the converter's mapping class, not the module's."""

    class Mapping(dict):
        pass

    class ModulesMapping(dict):
        pass

    saved = tosca._tosca.yaml_cls
    tosca._tosca.yaml_cls = ModulesMapping
    try:
        yaml = python_src_to_yaml_obj(
            "import tosca\n"
            "class N(tosca.nodes.Root):\n"
            "    host: tosca.nodes.Compute\n"
            "    tool: tosca.artifacts.Root\n",
            {},
            yaml_cls=Mapping,
        )
    finally:
        tosca._tosca.yaml_cls = saved
    node = yaml["node_types"]["N"]
    assert type(node["requirements"][0]["host"]) is Mapping
    assert type(node["artifacts"]["tool"]) is Mapping


def test_no_method_takes_the_converter():
    """No DSL class, namespace or field of tosca's or unfurl's takes the converter."""
    import importlib
    import inspect
    import pkgutil

    from tosca._tosca import Namespace, ToscaObject, _Tosca_Field

    import unfurl.configurators.templates
    import unfurl.tosca_plugins

    # every DSL module of unfurl's, whatever earlier tests imported
    for package in (unfurl.tosca_plugins, unfurl.configurators.templates):
        for module in pkgutil.iter_modules(package.__path__, package.__name__ + "."):
            importlib.import_module(module.name)

    pending: list = [ToscaObject, Namespace, _Tosca_Field]
    visited = set()
    takers = []
    while pending:
        cls = pending.pop()
        if cls in visited:
            continue
        visited.add(cls)
        pending.extend(cls.__subclasses__())
        if not cls.__module__.startswith(("tosca.", "unfurl.")):
            continue
        for name, attr in vars(cls).items():
            func = getattr(attr, "__func__", attr)
            if isinstance(func, type) or not callable(func):
                continue
            try:
                parameters = inspect.signature(func).parameters.values()
            except (TypeError, ValueError):
                continue
            if any(
                p.name in ("converter", "visitor")
                or "PythonToYaml" in str(p.annotation)
                or "YamlVisitor" in str(p.annotation)
                for p in parameters
            ):
                takers.append(f"{cls.__module__}.{cls.__qualname__}.{name}")
    assert tosca.nodes.Root in visited
    assert any(c.__module__ == "unfurl.tosca_plugins.k8s" for c in visited)
    assert not takers


def test_sandbox_guards_what_the_policy_doesnt_see():
    """Writes, and names and attributes in annotation strings, follow the
    safe-mode rules without the compile-time policy."""
    from tosca._tosca import _string_to_type
    from tosca.loader import safe_guarded_write

    class Plain:
        pass

    with pytest.raises(AttributeError):
        setattr(safe_guarded_write(Plain(), {}), "__dict__", {})
    with pytest.raises(AttributeError):
        setattr(safe_guarded_write(Plain(), {}), "__class__", Plain)

    namespace: dict = {}
    _to_yaml("import tosca\nclass Probe(tosca.nodes.Root):\n    pass", True, namespace)
    probe = namespace["Probe"]
    with pytest.raises(NameError):
        _string_to_type("__builtins__", probe)
    # what _resolve_class falls back to when the string doesn't resolve
    with pytest.raises(NameError):
        probe._resolve_class("__builtins__.eval")
    with pytest.raises(AttributeError):
        probe._lookup_class("Probe.__dict__")

    # refused even on an ABC with no shared ancestor, which safe-mode code
    # can't build
    from abc import ABCMeta

    from tosca.loader import safe_guarded_getattr

    root = ABCMeta("Root", (), {})
    for name in ("register", "_dump_registry"):
        with pytest.raises(AttributeError):
            safe_guarded_getattr(root, name)
    with pytest.raises(AttributeError):
        safe_guarded_getattr(ABCMeta, "register")

    # RestrictedPython passes every class statement `type`; nothing else
    from tosca.loader import _guarded_build_class

    with pytest.raises(TypeError):
        _guarded_build_class(lambda: None, "X", metaclass=ABCMeta)


def test_sandbox_allowed(capsys):
    _to_yaml("print('hello', 'world')", True)
    captured = capsys.readouterr()
    assert captured.out == "hello world\n"

    allowed = [
        """foo = {}; foo[1] = 2; bar = []; bar.append(1); baz = ()""",
        """foo = dict(); foo[1] = 2; bar = list(); bar.append(1); baz = tuple()""",
        """import math; math.floor(1.0)""",
        """from unfurl.configurators.templates.dns import unfurl_relationships_DNSRecords""",
        """import unfurl; unfurl.artifacts""",
        """from unfurl import artifacts""",
        """from unfurl.tosca_plugins import k8s; k8s.kube_artifacts""",
        "import unfurl.tosca_plugins.expr; unfurl.tosca_plugins.expr.abspath",
        "import unfurl.tosca_plugins; from unfurl.tosca_plugins import expr; expr.abspath",
        "import os.path; os.path.dirname('foo/bar')",
        "from os.path import dirname; dirname('foo/bar')",
        "from os import path; path.dirname('foo/bar')",
        """import unfurl.configurators.templates.dns; unfurl.configurators.templates.dns.unfurl_relationships_DNSRecords""",
        """import tosca
node = tosca.nodes.Root()
node._name = "test"
node.__class__.feature
        """,
        "for key, value in {'a': 1}.items(): assert key == 'a' and value == 1",
        "a, b = 1, 2; assert a == 1 and b == 2",
        "(foo := 1)",
        "try: a='ok'\nexcept: a='fail'",
        "from unfurl.tosca_plugins.cloudmap_defs import get_repository_url; get_repository_url('https://example.com')",
        "assert '{} {name}'.format(1, name='a') == '1 a'",
        "assert '{0.real}'.format(2) == '2' and str.format('{}', 3) == '3'",
        "assert '{a}'.format_map({'a': 1}) == '1'",
        "assert hasattr(1, 'real') and not hasattr(object, '__subclasses__')",
        "from unfurl.tosca_plugins.cloudmap_defs import CloudMapView\n"
        "class MyView(CloudMapView):\n    pass\n"
        "assert not hasattr(MyView, 'register')",
        "assert getattr(1, 'missing', None) is None",
        "from string import *; assert capwords('a b') == 'A B'",
        "from os.path import *; assert dirname('a/b') == 'a'",
        "from typing import *; assert List",
        "from typing_extensions import *; assert Annotated",
        # what this repository's safe-mode DSL, and yaml2python's output, import
        "from typing import Annotated, Any, Callable, Dict, Iterable, Iterator, List,"
        " Literal, Mapping, MutableMapping, NamedTuple, NewType, Optional, Sequence,"
        " Set, TYPE_CHECKING, Tuple, Type, TypeVar, Union, cast, overload",
        "from typing_extensions import Annotated, Concatenate, Literal, ParamSpec,"
        " Protocol, Required, Self, TypeAlias, TypedDict, Unpack, dataclass_transform,"
        " reveal_type",
        "import typing; assert typing.ClassVar[typing.Optional[typing.FrozenSet[int]]]"
        " and typing.Final and typing.Generic and typing.get_args(typing.List[int])",
        "class S(str):\n    def format(self, *args):\n        return 'own'\nassert S('x').format(1) == 'own'",
        "class C:\n    pass\nC.attr = 1\nc = C()\nc.attr = 2\nd = {}\nd['k'] = 1\ndel d['k']",
        "b = bytearray(2); b[0] = 1; del b[0]; assert b == bytearray(1)",
        "assert isinstance(int, type) and not isinstance(1, type) and issubclass(bool, int)",
        "assert type(1) is int and [].__class__ is list and (1).__class__.__name__ == 'int'",
        "assert type(int) is type and type(int).__name__ == 'type' and issubclass(type, type)",
        # safe mode's type stands in for every metaclass
        "from unfurl.tosca_plugins.cloudmap_defs import CloudMapView\n"
        "assert type(type) is type and type(CloudMapView) is type\n"
        "assert CloudMapView.__class__ is type and object.__class__ is type\n"
        "assert hasattr(int, '__class__')",
        "C = type('C', (), {'a': 1, '__init__': lambda self: None})\n"
        "assert C().a == 1 and C.__module__ == __name__",
        "x = type[int]",
        "args = ('C', (), {})\nC = type(*args)\nassert C.__module__ == __name__\nC.x = 1",
        "assert type(int).__module__ == 'builtins'",
        "from xml import etree\nclass C:\n    m = etree\nassert hasattr(C, 'm')",
        "class C:\n    def m(self):\n        return __class__\nassert C().m() is C",
    ]
    for src in allowed:
        # print("\nallowed?\n", src)
        assert _to_yaml(src, True)


@pytest.mark.parametrize(
    "annotation",
    [
        "Union[object, None]",
        "Any",
        "object",
    ],
)
@pytest.mark.parametrize(
    "use_future",
    [
        # PEP-563: __annotations__ entries are raw strings; the string
        # path resolves them via _string_to_type.
        True,
        # No PEP-563: annotations evaluate at class-def time. Safe
        # mode rewrites `Union[object, None]` to
        # `_getitem_(Union, (object, None))`, but `_getitem_` is bound
        # to default_guarded_getitem so the result is a real
        # `Union[object, None]` typing object — the real-type path.
        False,
    ],
)
def test_computed_artifact_any_property_annotations(use_future, annotation):
    future_import = "from __future__ import annotations\n" if use_future else ""
    src = f"""
{future_import}from typing import Any, Union
import unfurl
import tosca

class ComputedArtifact(unfurl.artifacts.ShellExecutable):
    _type_name = "test.artifacts.ComputedArtifact"

    def _computed(self):
        return None

    command: {annotation} = tosca.Computed(factory=_computed)
"""

    yaml_src = _to_yaml(src, True)

    command = yaml_src["artifact_types"]["test.artifacts.ComputedArtifact"][
        "properties"
    ]["command"]
    assert command["type"] == "any"
    assert command["default"]["eval"]["computed"].endswith(
        ":ComputedArtifact._computed"
    )


@pytest.fixture
def annotation_resolver_cls():
    """A stand-in for the resolving class that ``_string_to_type``
    expects — only needs a classmethod ``_lookup_class(name)``."""

    class _Stub:
        scope = {
            "Dict": Dict,
            "List": List,
            "Literal": Literal,
            "Optional": Optional,
            "Union": Union,
            "str": str,
            "int": int,
            "bool": bool,
            "object": object,
            "typing": typing,
        }

        @classmethod
        def _lookup_class(cls, name):
            try:
                return cls.scope[name]
            except KeyError as e:
                raise NameError(f"{name} not found") from e

    return _Stub


@pytest.mark.parametrize(
    "annotation,expected",
    [
        # Simple generic — used to fail because comma broke the regex.
        ("Dict[str, int]", Dict[str, int]),
        # Nested generic — used to lose the container.
        ("List[Optional[str]]", List[Optional[str]]),
        # Optional wrapper around a nested generic.
        ("Union[Dict[str, int], None]", Optional[Dict[str, int]]),
        # PEP-604 union.
        ("str | None", Optional[str]),
        # Three-element union.
        ("Union[int, str, bool]", Union[int, str, bool]),
        # Dotted name resolves through Attribute walking.
        ("typing.Union[int, str]", Union[int, str]),
        # Plain bare name still works (no Subscript/BinOp/Attribute).
        ("object", object),
        # Literal with two string values — resolves to a real `Literal`
        # construct so downstream `get_origin`/`get_args` work.
        ("Literal['text', 'json']", Literal["text", "json"]),
    ],
)
def test_string_to_type_handles_generics_and_unions(
    annotation, expected, annotation_resolver_cls
):
    from tosca._tosca import _string_to_type

    assert _string_to_type(annotation, annotation_resolver_cls) == expected


@pytest.mark.parametrize(
    "annotation,expected",
    [
        ("_getitem_(Union, (object, None))", Optional[object]),
        # Recursive — outer Union wrapping nested Dict.
        (
            "_getitem_(Union, (_getitem_(Dict, (str, int)), None))",
            Optional[Dict[str, int]],
        ),
        (
            "_getitem_(Union, (_getitem_(List, _getitem_(Optional, str)), None))",
            Optional[List[Optional[str]]],
        ),
        # No safe-mode wrapper at all — passes through unchanged.
        ("Dict[str, int]", Dict[str, int]),
    ],
)
def test_string_to_type_undoes_safe_mode_getitem_recursively(
    annotation, expected, annotation_resolver_cls
):
    from tosca._tosca import _string_to_type

    assert _string_to_type(annotation, annotation_resolver_cls) == expected


def test_string_to_type_propagates_lookup_failure(annotation_resolver_cls):
    """Names that aren't in the resolving scope should surface as
    ``NameError`` — we don't want silent fallbacks here."""
    from tosca._tosca import _string_to_type

    with pytest.raises(NameError):
        _string_to_type("Mystery[int]", annotation_resolver_cls)


@pytest.mark.parametrize(
    "annotation,expected_yaml",
    [
        # Stringified Dict resolves to TOSCA map with int values.
        (
            "Dict[str, int]",
            {"type": "map", "entry_schema": {"type": "integer"}},
        ),
        # Stringified List resolves to TOSCA list with bool entries.
        (
            "List[bool]",
            {"type": "list", "entry_schema": {"type": "boolean"}},
        ),
        # Nested generic under safe-mode round-trip → required: False
        # plus map of integers.
        (
            "Union[Dict[str, int], None]",
            {"type": "map", "entry_schema": {"type": "integer"}},
        ),
        # Literal narrows to a TOSCA string with a valid_values constraint.
        (
            "Literal['text', 'json']",
            {
                "type": "string",
                "constraints": [{"valid_values": ["text", "json"]}],
            },
        ),
        # Optional[Literal[...]] → required: False + same constraint.
        (
            "Union[Literal['text', 'json'], None]",
            {
                "type": "string",
                "constraints": [{"valid_values": ["text", "json"]}],
            },
        ),
        # Annotated[int, (greater_than(0),)] → TOSCA integer with a
        # greater_than constraint. Exercises DataConstraint-as-metadata
        # round-tripping through pytype_to_tosca_schema.
        (
            "Annotated[int, (greater_than(0),)]",
            {
                "type": "integer",
                "constraints": [{"greater_than": 0}],
            },
        ),
    ],
)
@pytest.mark.parametrize(
    "use_future",
    [
        # PEP-563: __annotations__ values are raw source strings. Goes
        # through the string-resolve path (`_string_to_type`).
        True,
        # No PEP-563: __annotations__ values are real type objects.
        # Safe mode still rewrites the subscript to `_getitem_(…)`, but
        # that's now an *executable* call (bound to
        # `default_guarded_getitem`) so the runtime ends up with a real
        # generic alias — the string-resolve path is bypassed and we go
        # via `get_origin`/`get_args` directly.
        False,
    ],
)
def test_dsl_string_annotations_for_generics_yield_correct_tosca_schema(
    use_future, annotation, expected_yaml
):
    """End-to-end: a generic annotation on a TOSCA data type's property
    field should produce the right ``type``/``entry_schema`` in the
    emitted YAML.
    """
    future_import = "from __future__ import annotations\n" if use_future else ""
    src = f"""
{future_import}from typing import Dict, List, Union
from typing_extensions import Annotated, Literal
import tosca
from tosca import greater_than


class MyData(tosca.DataEntity):
    _type_name = "test.datatypes.MyData"
    payload: {annotation}
"""
    yaml_src = _to_yaml(src, True)
    payload = yaml_src["data_types"]["test.datatypes.MyData"]["properties"]["payload"]
    for key, value in expected_yaml.items():
        assert payload[key] == value, payload


@pytest.mark.skipif(not os.getenv("UNFURL_TMPDIR"), reason="UNFURL_TMPDIR not set")
def test_write_policy():
    test_path = os.path.join(os.getenv("UNFURL_TMPDIR"), "test_generated.txt")
    src = "import unfurl\n"
    with open(test_path, "w") as f:
        f.write(tosca.WritePolicy.auto.generate_comment("test", "source_file") + src)
    try:
        # hasn't changed so it can't be overwritten
        assert tosca.WritePolicy.auto.can_overwrite("ignore", test_path)
        can_write, unchanged = tosca.WritePolicy.auto.can_overwrite_compare(
            "ignore", test_path, src + "# ignore\n#\n"
        )
        assert can_write, unchanged == (True, True)
        assert (
            tosca.WritePolicy.auto.deny_message(unchanged)
            == 'overwrite policy is "auto" but the contents have not changed'
        )
        can_write, unchanged = tosca.WritePolicy.auto.can_overwrite_compare(
            "ignore", test_path, "# ignore\nimport tosca\n"
        )
        assert can_write, unchanged == (True, False)
        # mark the output file as modified after the time recorded in the comment
        os.utime(test_path, (time.time() + 5, time.time() + 5))
        # it's changed, so don't overwrite it
        assert not tosca.WritePolicy.auto.can_overwrite("ignore", test_path)
    finally:
        os.remove(test_path)


def test_export():
    runner = CliRunner()
    path = os.path.join(
        os.path.dirname(__file__), "examples", "helm-simple-ensemble.yaml"
    )
    assert tosca.global_state.mode != "runtime"
    result = runner.invoke(
        cli,
        [
            "export",
            "--format",
            "python",
            "--python-target",
            "3.7",
            "--overwrite",
            "always",
            path,
        ],
    )
    # print(result.stdout)
    if result.exception:
        raise result.exception
    assert result.exit_code == 0


dsl_definitions_yaml = """
dsl_definitions:
  def1: &def1
    SomeYaml: "yes"
  def2: &def2
    MoreYaml: yes

topology_template:
  node_templates: {}
  relationship_templates: {}
"""


def test_dsl_definitions():
    python_src, parsed_yaml = _to_python(dsl_definitions_yaml)
    # print(python_src)
    # pprint(parsed_yaml)
    parsed_yaml.pop("topology_template")
    test_yaml = _to_yaml(python_src, True)
    test_yaml.pop("topology_template")
    # yaml.dump(test_yaml, sys.stdout)
    assert parsed_yaml == test_yaml


class TypedDictTest(typing.TypedDict):
    test: str


def test_typeinfo():
    t = tosca.pytype_to_tosca_type(Optional[Dict[str, Dict[str, typing.Any]]])
    assert t.types == (Dict[str, typing.Any],)
    assert t.simple_types == (dict,)
    assert t.instance_check({"D": {"a": {}}})
    assert not t.instance_check({"D": []})

    t2 = tosca.pytype_to_tosca_type(Dict[str, typing.List[str]])
    assert t2.simple_types == (list,)
    assert t2.instance_check({"not default": ["test"]})
    assert not t2.instance_check({"not default": ""})

    t = tosca.pytype_to_tosca_type(TypedDictTest)
    assert t.collection is dict
    assert t.simple_types == (object,)
    assert t.instance_check({"D": {"a": {}}})

    t = tosca.pytype_to_tosca_type(Dict[str, TypedDictTest])
    assert t.collection is dict
    assert t.simple_types == (dict,)
    assert t.instance_check({"D": {"a": {}}})
    assert not t.instance_check({"D": []})

    # Literal["text", "json"] → str + valid_values constraint.
    from tosca._tosca import valid_values

    t = tosca.pytype_to_tosca_type(Literal["text", "json"])
    assert t.optional is False
    assert t.collection is None
    assert t.types == (str,)
    assert t.metadata and isinstance(t.metadata[0], valid_values)
    assert t.metadata[0].constraint == ["text", "json"]
    assert t.instance_check("text")
    assert not t.instance_check(1)

    # Optional[Literal[...]] strips the None and keeps the constraint.
    t = tosca.pytype_to_tosca_type(Optional[Literal["text", "json"]])
    assert t.optional is True
    assert t.types == (str,)
    assert t.metadata and isinstance(t.metadata[0], valid_values)
    assert t.metadata[0].constraint == ["text", "json"]

    # Mixed-type Literal falls back to `object` for the shared type;
    # the constraint still preserves the original values.
    t = tosca.pytype_to_tosca_type(Literal["a", 1])
    assert t.types == (object,)
    assert t.metadata and isinstance(t.metadata[0], valid_values)
    assert t.metadata[0].constraint == ["a", 1]

    # Annotated[int, (greater_than(0),)] preserves the int type and
    # surfaces the DataConstraint via TypeInfo.metadata so the schema
    # emitter can render it as a TOSCA `constraints` entry.
    import typing_extensions
    from tosca._tosca import greater_than

    t = tosca.pytype_to_tosca_type(typing_extensions.Annotated[int, (greater_than(0),)])
    assert t.optional is False
    assert t.collection is None
    assert t.types == (int,)
    assert t.metadata is not None
    constraints = [c for c in t.metadata if isinstance(c, greater_than)]
    assert len(constraints) == 1
    assert constraints[0].constraint == 0


def test_typeddict():
    python_src = """
import unfurl
import tosca
import typing

class TypedDictTest(typing.TypedDict):
    test: str

class Test(tosca.nodes.Root):
    prop: TypedDictTest

    def configure(self):
        # ** desugars to self.prop.keys() and raises FieldProjection error
        return unfurl.configurators.shell.ShellConfigurator(**self.prop)


test = Test(prop=TypedDictTest(test="test"))
    """
    # XXX convert typeddicts to tosca datatypes?
    yaml_src = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
topology_template:
  node_templates:
    test:
      type: Test
      properties:
        prop:
          test: test
      metadata:
        module: service_template
node_types:
  Test:
    derived_from: tosca.nodes.Root
    properties:
      prop:
        type: map
    interfaces:
      Standard:
        operations:
          configure:
            implementation:
              # this needs to be done at runtime because we don't convert TypedDict keys to TOSCA inputs
              className: service_template:Test.configure:parse
"""
    yaml_dict = _to_yaml(python_src, False)
    tosca_yaml = load_yaml(yaml, yaml_src)
    assert yaml_dict == tosca_yaml, (
        yaml.dump(yaml_dict, sys.stdout) or "unexpected yaml, see stdout"
    )


if __name__ == "__main__":
    # Run this file as a script to generate Python DSL files from YAML. Accepts an optional argument to only regenerate builtins or specific templates.
    if len(sys.argv) > 1:
        target = sys.argv[1]
    else:
        target = ""
    if not target or target == "tosca":
        _generate_builtin(
            yaml2python.generate_builtins, "tosca-package/tosca/builtin_types"
        )
        if target:
            sys.exit(0)
    if not target or target == "unfurl":
        _generate_builtin(
            yaml2python.generate_builtin_extensions, "unfurl/tosca_plugins/tosca_ext"
        )
        if target:
            sys.exit(0)
    # regenerate template modules:
    yaml2python.Convert.convert_built_in = True
    path = os.path.abspath(os.path.dirname(unfurl.__file__))
    yaml_src = f"""
    repositories:
      unfurl:
        url: file:{path}
    imports:
    """
    if not target:
        yaml_src += """
          - repository: unfurl
            file: configurators/templates/helm.yaml
          - repository: unfurl
            file: configurators/templates/dns.yaml
          - repository: unfurl
            file: configurators/templates/docker.yaml
          - repository: unfurl
            file: configurators/templates/supervisor.yaml
          - repository: unfurl
            file: tosca_plugins/artifacts.yaml
          - repository: unfurl
            file: tosca_plugins/cloudmap_types.yaml
          - repository: unfurl
            file: tosca_plugins/k8s.yaml
          - repository: unfurl
            file: tosca_plugins/googlecloud.yaml
          - repository: unfurl
            file: tosca_plugins/localhost.yaml
        """
    else:
        yaml_src += f"""
          - repository: unfurl
            file: {target}
        """
    manifest = Manifest(path)
    _to_python(yaml_src, 7, tosca.WritePolicy.always, manifest)


operation_outputs_yaml = """
node_types:
  Calculator:
    derived_from: tosca.nodes.Root
    attributes:
      product:
        type: integer
        required: false
    interfaces:
      Standard:
        operations:
          configure:
            implementation:
              primary:
                type: unfurl.artifacts.ShellExecutable
                file: calculate.sh
            outputs:
              product:
                type: integer
                description: The product
                mapping: [SELF, product]
"""


def test_operation_outputs():
    # outputs declared on the operation, beside an artifact implementation
    from unfurl.yamlmanifest import YamlManifest

    ensemble = (
        "apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec:\n  service_template:\n"
        + "\n".join("    " + line for line in operation_outputs_yaml.splitlines())
    )
    src, src_tpl = _to_python(operation_outputs_yaml, manifest=YamlManifest(ensemble))
    assert "outputs=" in src
    tosca_tpl = _to_yaml(src, False)
    operations = tosca_tpl["node_types"]["Calculator"]["interfaces"]["Standard"][
        "operations"
    ]
    assert operations["configure"]["outputs"] == {
        "product": {
            "type": "integer",
            "description": "The product",
            "mapping": ["SELF", "product"],
        }
    }


tosca_parameters_docstrings_python = '''
import tosca
from tosca import Attribute


class CalculatorInputs(tosca.ToscaInputs):
    a: int
    "The first factor"


class CalculatorOutputs(tosca.ToscaOutputs):
    product: int = Attribute()
    "The product of a and b"


class CheckOutputs(tosca.ToscaOutputs):
    ok: bool = Attribute()
    "Whether the product is right"


class Calculator(tosca.nodes.Root, CalculatorOutputs):
    b: int

    def configure(self, inputs: CalculatorInputs) -> CalculatorOutputs:
        return CalculatorOutputs()

    def start(self) -> CheckOutputs:
        return CheckOutputs()


calculator = Calculator(b=23)
'''


def test_tosca_parameters_docstrings():
    # fields of ToscaInputs and ToscaOutputs classes get their docstrings as descriptions
    from tosca.python2yaml import python_src_to_yaml_obj

    tpl = python_src_to_yaml_obj(tosca_parameters_docstrings_python, {})
    node_type = tpl["node_types"]["Calculator"]
    assert node_type["attributes"]["product"]["description"] == "The product of a and b"
    operations = node_type["interfaces"]["Standard"]["operations"]
    configure = operations["configure"]
    assert configure["outputs"]["product"]["description"] == "The product of a and b"
    assert configure["inputs"]["a"]["description"] == "The first factor"
    # an outputs class the node type doesn't inherit
    start = operations["start"]["outputs"]["ok"]
    assert start["description"] == "Whether the product is right"


SPEC_MODULE = """
from typing import Annotated
import tosca

class Dns(tosca.nodes.Root):
    policy: Annotated[str, [tosca.valid_values(["sync", "upsert-only"])]] = "upsert-only"
    prefix: str = "a"

dns = Dns("dns", policy="sync")
"""


def test_assigning_an_imported_templates_default_overrides_it(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Setting another module's template's property to its type's default still overrides that module's value."""
    (tmp_path / "spec_with_dns.py").write_text(SPEC_MODULE)
    monkeypatch.syspath_prepend(str(tmp_path))
    src = """
from spec_with_dns import dns
dns.policy = "upsert-only"
dns.prefix = "x"
"""
    tpl = python_src_to_yaml_obj(src)
    properties = tpl["topology_template"]["node_templates"]["dns"]["properties"]
    assert properties == {"policy": "upsert-only", "prefix": "x"}
    # a template built here with its type's default leaves it out
    tpl = python_src_to_yaml_obj(
        src + 'Dns = type(dns)\nlocal = Dns("local", policy="upsert-only")\n'
    )
    assert "properties" not in tpl["topology_template"]["node_templates"]["local"]


preconditions_yaml = """
node_types:
  Guarded:
    derived_from: tosca.nodes.Root
    interfaces:
      Standard:
        operations:
          configure:
            implementation:
              className: unfurl.configurators.TemplateConfigurator
              preconditions:
                eval:
                  if: .::ready
                  then: true
                  else:
                    q: not ready yet
"""

preconditions_python = """
import unfurl
import tosca
from tosca import operation, Eval
from unfurl.configurators import TemplateConfigurator

class Guarded(tosca.nodes.Root):
    @operation(
        preconditions=Eval(
            {"eval": {"if": ".::ready", "then": True, "else": {"q": "not ready yet"}}}
        )
    )
    def configure(self, **kw):
        return TemplateConfigurator()
"""


def test_an_operations_preconditions_convert_both_ways() -> None:
    src, src_tpl = _to_python(preconditions_yaml)
    assert "preconditions=" in src
    assert _to_yaml(src, False)["node_types"] == src_tpl["node_types"]

    tosca_tpl = _to_yaml(preconditions_python, False)
    implementation = tosca_tpl["node_types"]["Guarded"]["interfaces"]["Standard"][
        "operations"
    ]["configure"]["implementation"]
    assert implementation["preconditions"] == {
        "eval": {"if": ".::ready", "then": True, "else": {"q": "not ready yet"}}
    }
