import json
import logging
import os
import sys
import datetime
import importlib
from pathlib import Path
from types import ModuleType
import pprint
import pytest
import unfurl
import tosca
from tosca import Size, MB, EvalData, operation
from unfurl.eval import Ref, RefContext, UnfurlEvalError
from unfurl.job import Job, JobOptions, Runner, create_job
from unfurl.localenv import LocalEnv
from unfurl.planrequests import create_instance_from_spec
from unfurl.yamlmanifest import YamlManifest
from unfurl.logs import is_sensitive, getLogger
from unfurl.result import serialize_value
from unfurl.support import Status
from unfurl.testing import runtime_test, create_runner, namespace2manifest
from unfurl.tosca_plugins import expr, functions
from typing import Callable, List, Optional, Tuple, Type
from unfurl.util import UnfurlError
import tosca._tosca
from unfurl.tosca_plugins.expr import tfvar, tfoutput, find_connection
from typing import Any
from unfurl.configurators import DoneDict, TemplateConfigurator, TemplateInputs
from unfurl.configurator import TaskView
from unfurl.tosca_plugins.k8s import (
    unfurl_nodes_K8sCluster,
    unfurl_relationships_ConnectsTo_K8sCluster,
    kube_artifacts,
)
from unfurl.dsl import is_python_file_newer
from tosca import MB, GB, mb, gb, Size, kib, KB
import math

class Service(tosca.nodes.Root):
    host: str = tosca.Attribute()

    url_scheme: str = "https"

    url: str = tosca.Property(
        default=tosca.Eval("{{ SELF.url_scheme }}://{{SELF.host }}"),
    )

    not_required: Optional[str] = None

    parent: "Service" = tosca.find_required_by("connects_to")

    connects_to: Optional["Service"] = tosca.Requirement(
        default=None, relationship=unfurl.relationships.Configures
    )


class MyService(Service):
    def get_scheme(self):
        return "web+" + expr.super()["url_scheme"]

    url_scheme: str = tosca.Eval(get_scheme)


def test_runtime_test():
    tosca.global_state.mode = "parse"

    # Instantiate the objects you want to test in a Namespace
    # (so you can pass it to runtime_test() below)
    class test(tosca.Namespace):
        service = Service()

    assert tosca.global_state.mode == "parse"
    # start in parse mode, where properties always return eval expressions
    assert test.service.url == {"eval": "::test.service::url"}

    assert test.service.get_field("url") == Service.get_field("url")
    # Service.url is a FieldProjection
    assert test.service.get_field("url") == Service.url.field  # type: ignore

    # switch to "runtime" mode, which returns properties' values but computed expressions still are unevaluated
    tosca.global_state.mode = "runtime"
    assert test.service.url == "{{ SELF.url_scheme }}://{{SELF.host }}"

    # runtime_test() builds an ensemble and evaluates the namespace into a topology of resource instances
    topology = runtime_test(test)
    # now properties evaluate to real values and are ready for real testing

    assert topology.service.url == "https://None"

    # assign a value to an attribute
    topology.service.host = "example.com"
    assert topology.service.host == "example.com"
    assert topology.service.url == "https://example.com"
    assert topology.service.host == "example.com"
    assert topology.service.not_required == None


def test_options():
    class MyOption(tosca.Options):
        def __init__(self, val: str):
            super().__init__(dict(my_option=val))

    p = tosca.Property(options=expr.tfvar)
    assert p.metadata == dict(tfvar=True)
    tosca.Attribute(options=expr.tfoutput)
    with pytest.raises(ValueError):
        tosca.Attribute(options=expr.tfvar)
    with pytest.raises(ValueError):
        tosca.Property(options=expr.tfoutput)
    field = tosca.Property(options=expr.tfvar | MyOption("foo"))
    assert field.metadata == dict(tfvar=True, my_option="foo")
    field2 = tosca.Property(options=expr.tfvar)
    assert field2.metadata == dict(tfvar=True)
    field3 = tosca.Property(options=expr.sensitive | expr.set_inert())
    assert field3.metadata == dict(inert=True, sensitive=True)


@pytest.mark.parametrize(
    "requirement,expected_type",
    [
        (Service.connects_to, None),
        ("connects_to", Service),
        (Service.connects_to, Service),
    ],
)
def test_find_required_by(requirement, expected_type: Optional[Type[Service]]):
    tosca.global_state.mode = "parse"

    # Instantiate the objects you want to test in a Namespace
    # (so you can pass it to runtime_test() below)
    class test(tosca.Namespace):
        connection = Service()
        service = Service(connects_to=connection)

    assert test.connection._name == "test.connection"
    assert test.connection.find_required_by(requirement, expected_type) == tosca.Eval({
        "eval": "::test.connection::.sources::connects_to"
    })
    assert test.connection.find_all_required_by(
        requirement, expected_type
    ) == tosca.Eval({
        "eval": "::test.connection::.sources::connects_to",
        "foreach": "$true",
    })

    if expected_type:
        assert test.connection.find_required_by(
            requirement, expected_type
        ).url == tosca.Eval({"eval": "::test.connection::.sources::connects_to::url"})

    with pytest.raises(TypeError):
        test.connection.find_required_by(Service.connects_to, tosca.nodes.Compute)

    with pytest.raises(TypeError):
        test.connection.find_all_required_by(Service.connects_to, tosca.nodes.Compute)

    assert test.connection.find_configured_by(Service.url) == tosca.Eval({
        "eval": "::test.connection::.configured_by::url"
    })

    tosca.global_state.mode = "yaml"
    assert test.service.connects_to == test.connection

    topology = runtime_test(test)

    assert topology.service.connects_to == topology.connection
    assert topology.connection.connects_to == None
    assert (
        topology.connection.find_required_by(requirement, expected_type)
        == topology.service
    )
    assert topology.connection.find_all_required_by(requirement, expected_type) == [
        topology.service
    ]

    assert topology.service.find_all_required_by(requirement, expected_type) == []

    assert topology.connection.parent == topology.service
    # print ( topology.connection._instance.template.sources )

    with pytest.raises(TypeError):
        topology.connection.find_required_by(Service.connects_to, tosca.nodes.Compute)

    with pytest.raises(TypeError):
        topology.connection.find_all_required_by(
            Service.connects_to, tosca.nodes.Compute
        )

    topology.service.host = "example.com"
    assert topology.connection.find_configured_by(Service.url) == "https://example.com"


def test_hosted_on():
    tosca.global_state.mode = "parse"

    class test(tosca.Namespace):
        server = tosca.nodes.Compute(
            os=tosca.capabilities.OperatingSystem(
                architecture="x86_64",
                type="linux",
            ),
        )

        software = tosca.nodes.SoftwareComponent(host=[server])
        setattr(
            software,
            "architecture",
            tosca.find_hosted_on(tosca.nodes.Compute.os).architecture,
        )

    assert test.software.find_hosted_on(
        tosca.nodes.Compute.os
    ).architecture == tosca.Eval({
        "eval": "::test.software::.hosted_on::.capabilities::[.name=os]::architecture"
    })
    assert test.software.architecture == {"eval": "::test.software::architecture"}

    topology = runtime_test(test)
    assert (
        topology.software.find_hosted_on(tosca.nodes.Compute.os).architecture
        == "x86_64"
    )


def validate_pw(password: str) -> bool:
    return len(password) > 4


expressions_yaml = {
    "tosca_definitions_version": "tosca_simple_unfurl_1_0_0",
    "topology_template": {
        "node_templates": {
            "test.service": {
                "type": "Service",
                "metadata": {"module": "tests.test_dsl_integration"},
            },
            "test.test_node": {
                "type": "Test",
                "metadata": {"module": "tests.test_dsl_integration"},
            },
            "test.myService": {
                "type": "MyService",
                "metadata": {"module": "tests.test_dsl_integration"},
            },
        },
        "inputs": {"domain": {"type": "string"}},
    },
    "input_values": {"domain": "example.com"},
    "node_types": {
        "Service": {
            "derived_from": "tosca.nodes.Root",
            "attributes": {"host": {"type": "string"}},
            "properties": {
                "url_scheme": {"type": "string", "default": "https"},
                "url": {
                    "type": "string",
                    "default": "{{ SELF.url_scheme }}://{{SELF.host }}",
                },
                "not_required": {"type": "string", "required": False},
            },
            "requirements": [
                {
                    "parent": {
                        "node": "Service",
                        "node_filter": {"match": [{"eval": ".sources::connects_to"}]},
                    }
                },
                {
                    "connects_to": {
                        "relationship": "unfurl.relationships.Configures",
                        "node": "Service",
                        "occurrences": [0, 1],
                    }
                },
            ],
        },
        "Test": {
            "derived_from": "tosca.nodes.Root",
            "properties": {
                "url": {"type": "string", "default": {"eval": ".uri"}},
                "path1": {
                    "type": "string",
                    "default": {"eval": {"get_dir": ["src", False]}},
                },
                "default_expr": {
                    "type": "string",
                    "default": {"eval": {"or": [None, "foo"], "map_value": 1}},
                },
                "or_expr": {
                    "type": "string",
                    "default": {
                        "eval": {
                            "or": [
                                {"eval": {"or": [None, "foo"], "map_value": 1}},
                                "ignored",
                            ],
                            "map_value": 1,
                        }
                    },
                },
                "label": {
                    "type": "string",
                    "default": {
                        "eval": {
                            "inert": {
                                "eval": {
                                    "allowed": "[a-zA-Z0-9-]",
                                    "start": "[a-zA-Z]",
                                    "replace": "--",
                                    "case": "lower",
                                    "end": "[a-zA-Z0-9]",
                                    "max": 63,
                                    "to_dns_label": {"get_input": ["missing", "fo!o"]},
                                }
                            }
                        }
                    },
                },
                "password": {
                    "type": "string",
                    "default": "default",
                    "metadata": {
                        "sensitive": True,
                        "validation": {
                            "eval": {
                                "validate": "tests.test_dsl_integration:validate_pw"
                            }
                        },
                    },
                },
            },
        },
        "MyService": {
            "derived_from": "Service",
            "properties": {
                "url_scheme": {
                    "type": "string",
                    "default": {
                        "eval": {
                            "computed": "tests.test_dsl_integration:MyService.get_scheme"
                        }
                    },
                }
            },
        },
    },
}


def test_expressions():
    tosca.global_state.mode = "parse"

    class Inputs(tosca.TopologyInputs):
        domain: str

    class Test(tosca.nodes.Root):
        url: str = expr.uri()
        path1: str = expr.get_dir(None, "src")
        default_expr: str = expr.fallback(None, "foo")
        or_expr: str = expr.or_expr(default_expr, "ignored")
        label: str = expr.inert(
            functions.to_dns_label(expr.get_input("missing", "fo!o"))
        )
        password: str = tosca.Property(
            options=expr.sensitive | expr.validate(validate_pw), default="default"
        )

    class test(tosca.Namespace):
        service = Service()
        test_node = Test()
        myService = MyService()
        inputs = Inputs(domain="example.com")

    assert Inputs.domain == tosca.EvalData({"get_input": "domain"})
    assert test.inputs.domain == "example.com"

    topology = runtime_test(test)
    assert topology._yaml == expressions_yaml
    assert tosca.global_state.mode == "runtime"

    assert expr.get_instance(topology.test_node).status == Status.ok
    expr.get_instance(topology.test_node).local_status = Status.error
    assert expr.get_instance(topology.test_node).status == Status.error
    assert topology.service.url_scheme == "https"
    assert topology.myService.url_scheme == "web+https"

    assert expr.get_env("MISSING", "default") == "default"
    assert not expr.has_env("MISSING")
    assert expr.get_env("PATH")
    assert expr.get_nodes_of_type(Service) == [topology.service, topology.myService]
    assert expr.get_input("MISSING", "default") == "default"
    with pytest.raises(UnfurlError):
        input: str = expr.get_input("MISSING")
    assert topology.inputs.domain == "example.com"

    dir_value = expr.get_dir(topology.service, "src")
    assert dir_value.get() == os.path.dirname(__file__)
    assert serialize_value(dir_value) == {"eval": {"abspath": ["tests", "self"]}}
    # XXX assert topology.test_node.path1 == os.path.dirname(__file__)
    fp = expr.abspath(topology.service, "test_dsl_integration.py", "src")
    assert fp.get() == __file__
    assert serialize_value(fp) == {
        "eval": {"abspath": ["tests/test_dsl_integration.py", "self"]}
    }

    assert expr.uri(None) != topology.test_node.url
    assert expr.uri(topology.test_node) == topology.test_node.url

    assert functions.to_label("fo!oo", replace="_") == "fo_oo"
    assert (
        expr.template(
            topology.test_node,
            contents="{%if 1 %}{{ a }}{%endif%}",
            vars=dict(a="{{ SELF.url }}"),
        )
        == "#:::test.test_node"
    )
    assert (
        expr.template(
            topology.test_node,
            contents="{%if 1 %}{{ a }}{%endif%}",
            vars=dict(a=topology.test_node.url),
        )
        == "#:::test.test_node"
    )
    assert topology.test_node.default_expr == "foo"
    assert topology.test_node.or_expr == "foo"
    assert topology.test_node.label == "fo--o"
    assert (
        "to_dns_label"
        in topology.test_node._instance.attributes.defs["label"].default["eval"][
            "inert"
        ]["eval"]
    )

    assert is_sensitive(topology.test_node.password)
    with pytest.raises(UnfurlError, match=r"validation failed for"):
        topology.test_node.password = ""

    resolved = "ghcr.io/onecommons/unfurl@sha256:acd6c243b16145778f8ed96b7b3b7d26b211664114b1e8dbc5537902cc456afc"
    assert (
        expr.get_artifact(None, "ghcr.io/onecommons/unfurl:v1.1.0").with_digest
        == resolved
    )
    image = expr.container_image("ghcr.io/onecommons/unfurl:v1.1.0")
    assert image
    assert image.get() == "ghcr.io/onecommons/unfurl:v1.1.0"

    with tosca.set_evaluation_mode("parse"):
        evaldata = expr.get_artifact(
            None, "ghcr.io/onecommons/unfurl:v1.1.0"
        ).with_digest
        assert evaldata == {
            "eval": {
                "get_artifact": [None, "ghcr.io/onecommons/unfurl:v1.1.0", None, None]
            },
            "select": "with_digest",
        }
        assert Ref(evaldata.expr).resolve_one(tosca.global_state_context()) == resolved
        evaldata2 = expr.container_image("ghcr.io/onecommons/unfurl:v1.1.0")
        # arg is a string so it is evaluated eagerly
        assert evaldata2.get() == image.get()

    # XXX test:
    # "if_expr", and_expr
    # "lookup",
    # "to_env",
    # "get_ensemble_metadata",
    # "not_",
    # "as_bool",
    # tempfile


@expr.runtime_func
def calc_size(size1: Size, size2: Size) -> Size:
    if size1 is None or size2 is None:
        return None
    # print("calc_size", size1, size2, type(size1)) # max(size1, size2).ceil(GB))
    return GB.as_int(max(size1, size2)) * GB


@pytest.mark.parametrize("safe_mode", [True, False])
def test_units(safe_mode):
    tosca.global_state.safe_mode = safe_mode
    tosca.global_state.mode = "parse"

    g = 2 * gb
    foo: float = float(20 * g)
    bar: Size = g * 2.0
    bar: Size = g * 2
    baz: Size = 20.0 * g
    one_mb = 1 * mb
    assert abs(-one_mb) == one_mb
    assert abs(one_mb) == +one_mb
    assert hash(one_mb)
    assert bool(0 * MB) == bool(0.0)
    assert one_mb.value == 1000000.0
    assert str(one_mb) == "1MB"
    assert repr(one_mb) == "1.0*MB"
    assert one_mb.as_unit == 1.0
    assert one_mb.to_yaml() == "1MB"
    assert str(one_mb * GB) == "0.001GB"
    with pytest.raises(TypeError, match="Hz"):
        str(one_mb * tosca.HZ)

    mem_size: Size = 4000 * MB + 10 * GB
    assert mem_size == 14 * GB
    assert mem_size == 14000000000

    class Topology(tosca.Namespace):
        host = tosca.capabilities.Compute(
            num_cpus=1,
            disk_size=10 * GB,
            mem_size=mem_size,
        )

        class Test(tosca.nodes.Root):
            mem_size: Size = tosca.Attribute()
            host: tosca.capabilities.Compute

        test = Test(host=host)

        assert host.mem_size
        assert host.mem_size == 14 * GB
        compute = tosca.capabilities.Compute(
            num_cpus=1,
            disk_size=host.mem_size * 2,
            mem_size=test.mem_size + test.mem_size,
        )

        assert compute.disk_size
        assert compute.mem_size
        assert isinstance(compute.disk_size * 2, Size)
        # compute.mem_size depends on Test.mem_size which is a tosca attribute so it needs to be EvalData
        assert isinstance(compute.mem_size, tosca.EvalData)
        assert isinstance(compute.mem_size * 2, tosca.EvalData)
        type_pun: Size = calc_size(compute.disk_size, compute.mem_size) + 4 * GB
        assert isinstance(type_pun, tosca.EvalData)
        if not tosca.global_state.safe_mode:
            assert calc_size(compute.disk_size, compute.disk_size) == 28 * GB
        test2 = Test(
            host=tosca.capabilities.Compute(
                mem_size=calc_size(compute.disk_size, compute.mem_size)
            )
        )
        test3 = Test(host=compute)

    topology, runner = create_runner(Topology)
    # make sure we can serialize this
    str_io = runner.manifest.manifest.save()
    # print(str_io.getvalue())
    assert (
        """
        eval:
          computed:
          - tests.test_dsl_integration:calc_size
          - eval:
              scalar: 28000 MB
          - eval: ::Topology.test3::.capabilities::[.name=host]::mem_size
    """.replace(" ", "")
        in str_io.getvalue().replace(" ", "")
    )
    calcd = runner.manifest.rootResource.query(
        "::Topology.test::.capabilities::[.name=host]::mem_size", trace=0
    )
    assert calcd == 14000.0 * MB
    topology.test.mem_size = 2 * MB  # set attribute value so expression resolves
    assert topology.test.mem_size == 2 * MB
    assert topology.test3.host.mem_size == 4 * MB
    expr = EvalData({
        "eval": "::Topology.test3::.capabilities::[.name=host]::.owner::mem_size"
    })
    assert Topology.test3.host.from_owner(Topology.Test.mem_size) == expr
    assert (
        runner.manifest.rootResource.query(
            "::Topology.test::.capabilities::[.name=host]::.owner::mem_size", trace=2
        )
        == 2 * MB
    )
    assert topology.test.host.from_owner(Topology.Test.mem_size) == 2 * MB
    tosca.global_state.safe_mode = False
    result = Ref(topology.type_pun.expr).resolve_one(
        tosca.global_state.context.copy(trace=0)
    )
    assert result == 32 * GB
    assert functions.to_kubernetes_label(result) == "32G"
    assert functions.to_kubernetes_label(1 * KB) == "1k"
    assert functions.to_kubernetes_label(1 * kib) == "1Ki"


def test_find_connection():
    class Topology(tosca.Namespace):
        cluster = unfurl_nodes_K8sCluster()
        cluster_connection = unfurl_relationships_ConnectsTo_K8sCluster(
            _default_for=cluster,
            api_server="https://127.0.0.1",
            cluster_ca_certificate_file="cert.crt",
        )

        class ExampleTerraformManagedResource(tosca.nodes.Root):
            @operation(apply_to=["Standard.configure", "Standard.delete"])
            def default(self, **kw: Any):
                connection = find_connection(
                    self.cluster, unfurl_relationships_ConnectsTo_K8sCluster
                )
                if connection:
                    tfvars = dict(
                        cert=connection.cluster_ca_certificate_file,
                        api_server=connection.api_server,
                    )
                else:
                    assert False
                # getLogger(__name__).debug("tfvars %s", tfvars)
                return TemplateConfigurator(
                    TemplateInputs(dryrun=True, done=DoneDict(outputs=tfvars))
                )

            cluster: unfurl_nodes_K8sCluster

        test = ExampleTerraformManagedResource(cluster=cluster)
        assert cluster_connection._default_for is cluster

    topology, runner = create_runner(Topology)
    runner.job = None
    job = runner.run(JobOptions(skip_save=True, check=True, dryrun=True))
    assert job
    assert len(job.workDone) == 2, len(job.workDone)
    task = list(job.workDone.values())[1]
    assert runner.manifest.rootResource.template.relationship_templates
    assert (
        task.outputs
        and task.outputs["cert"] == "cert.crt"
        and task.outputs["api_server"] == "https://127.0.0.1"
    )


# a named relationship template that targets a node: its relationship instances are
# named after the template, not the requirement
class RelationshipTemplateTopology(tosca.Namespace):
    class Connection(tosca.relationships.ConnectsTo):
        url: str

    class Client(tosca.nodes.Root):
        connection: "RelationshipTemplateTopology.Connection"

        def _connection_url(self) -> Optional[str]:
            return self.connection.url if self.connection else None

        url: Optional[str] = tosca.Computed(factory=_connection_url)

    storage = tosca.nodes.ObjectStorage(name="storage")
    storage_connection = Connection("storage_connection", url="http://storage")[storage]
    client = Client(connection=storage_connection)


def test_requirement_with_relationship_template_and_target():
    topology, runner = create_runner(RelationshipTemplateTopology)
    job = runner.run(JobOptions(skip_save=True, dryrun=True))
    assert job
    client = runner.manifest.rootResource.find_instance("RelationshipTemplateTopology.client")
    assert client and client.attributes["url"] == "http://storage"


def _at_render() -> None:
    """Defer the calling operation to render, like one that reads an instance."""
    if tosca.global_state_mode() != "runtime":
        raise RuntimeError("runs at render")


class DryRunTopology(tosca.Namespace):
    class Host(tosca.nodes.Root):
        simulate: bool
        ran: bool = tosca.Attribute()

        def configure(self, **kw: Any) -> TemplateConfigurator:
            _at_render()
            return TemplateConfigurator(
                TemplateInputs(
                    run="configured",
                    dryrun="simulated" if self.simulate else None,
                    resultTemplate=dict(attributes=dict(ran=True)),
                )
            )

    simulated = Host(simulate=True)
    unsupported = Host(simulate=False)


def test_a_dry_run_asks_the_configurator_an_operation_returns():
    topology, runner = create_runner(DryRunTopology)
    runner.run(JobOptions(skip_save=True, dryrun=True))
    root = runner.manifest.rootResource
    ran = {
        name: bool(root.find_instance(f"DryRunTopology.{name}").attributes.get("ran"))
        for name in ["simulated", "unsupported"]
    }
    assert ran == {"simulated": True, "unsupported": False}


class WaitingTopology(tosca.Namespace):
    class Db(tosca.nodes.Root):
        address: str = tosca.Attribute()

        def configure(self, **kw: Any) -> TemplateConfigurator:
            _at_render()
            return TemplateConfigurator(
                TemplateInputs(
                    run="db",
                    dryrun="db",
                    resultTemplate=dict(attributes=dict(address="10.0.0.1")),
                )
            )

    class Host(tosca.nodes.Root):
        db: "WaitingTopology.Db"
        runs: int = tosca.Attribute()
        stale: bool = tosca.Attribute()

        def configure(self, **kw: Any) -> TemplateConfigurator:
            _at_render()
            address = self.db.address
            self.runs = (self.runs or 0) + 1
            # an input only the run that waits returns
            waiting = dict(resultTemplate=dict(attributes=dict(stale=True)))
            return TemplateConfigurator(
                TemplateInputs(
                    run=address,
                    dryrun=dict(address=address),
                    done=DoneDict(outputs=dict(address=address)),
                    **({} if address else waiting),
                )
            )

    class Switcher(tosca.nodes.Root):
        db: "WaitingTopology.Db"
        ran: bool = tosca.Attribute()

        def configure(self, **kw: Any) -> TemplateConfigurator:
            _at_render()
            if not self.db.address:
                return TemplateConfigurator(
                    TemplateInputs(run="waiting", dryrun="waiting")
                )
            # can't dry-run
            return TemplateConfigurator(
                TemplateInputs(run="ran", resultTemplate=dict(attributes=dict(ran=True)))
            )

    class Recorder(tosca.nodes.Root):
        db: "WaitingTopology.Db"
        recorded: str = tosca.Attribute()

        def configure(
            self, **kw: Any
        ) -> Callable[["WaitingTopology.Recorder", TaskView], bool]:
            _at_render()
            self.db.address  # waits for db
            return WaitingTopology.Recorder.record

        def record(self, task: TaskView) -> bool:
            self.recorded = self.db.address
            return True

    db = Db()
    host = Host(db=db)
    switcher = Switcher(db=db)
    recorder = Recorder(db=db)


@pytest.mark.parametrize("dryrun", [False, True])
def test_an_operation_reads_what_it_waited_for(dryrun):
    topology, runner = create_runner(WaitingTopology)
    job = runner.run(JobOptions(skip_save=True, dryrun=dryrun))
    outputs = {task.target.name: task.outputs for task in job.workDone.values()}
    assert outputs["WaitingTopology.host"] == {"address": "10.0.0.1"}
    root = runner.manifest.rootResource
    host = root.find_instance("WaitingTopology.host")
    # nothing from the run that waited remains
    assert host and host.attributes["runs"] == 1 and not host.attributes.get("stale")
    switcher = root.find_instance("WaitingTopology.switcher")
    assert switcher and bool(switcher.attributes.get("ran")) == (not dryrun)
    if not dryrun:  # a function can't dry-run
        recorder = root.find_instance("WaitingTopology.recorder")
        assert recorder and recorder.attributes["recorded"] == "10.0.0.1"


# an operation that depends on an artifact declared on a LocalRepository template
# (deriving from a k8s type imports k8s.yaml, which declares the template)
class ArtifactDependencyTopology(tosca.Namespace):
    class Client(unfurl_nodes_K8sCluster):
        @operation(dependencies=[kube_artifacts.kubectl])
        def configure(self):
            return unfurl.artifacts.ShellExecutable(command="kubectl version --client")

    client = Client()


def test_operation_dependency_on_template_artifact():
    topology, runner = create_runner(ArtifactDependencyTopology)
    job = runner.run(JobOptions(skip_save=True, planOnly=True))
    assert job
    installs = [jr.name for _, reqs in job.external_requests for jr in reqs]
    assert installs == ["__artifact__kube-artifacts--kubectl"]


@tosca.jinja_template(convert_to="yaml")
def email_template(self, T: tosca.TagWriter) -> str:
    return f"{self._name}@example.com"


class Topology(tosca.Namespace):
    class MyArtifact(tosca.artifacts.Root):
        staging: bool = True
        email: str
        volumes: List[Size] = tosca.DEFAULT

        @tosca.jinja_template
        def _contents(self, tag: tosca.TagWriter) -> str:
            max_size = 100 * GB
            min_size = 1 * MB
            tag.add_vars(min_size=min_size)
            return f"""
                server:
                  admin: "{self.email}"
                  host:
                  {tag.if_(self.volumes)}
                      {
                tag.for_(
                    self.volumes,
                    lambda looped: f'''
                          - {tag.index} {calc_size(looped, max_size)}
                          - {tag.expr("looped + 10000")}
                          - nested: {tag.for_(self.volumes, lambda looped2: f"{looped2}, ")}
                          - again: {tag.for_(self.volumes, lambda looped: f"{tag.expr('looped')}, ")}
                              ''',
                )
            }
                  {tag.elif_(self.staging)}
                          - size: {{{{ min_size }}}}
                  {tag.else_}
                          - size: {max_size} 
                  {tag.endif}
                  """

        contents = tosca.Computed(factory=_contents)

    class Example(tosca.nodes.Root):
        artifact: "MyArtifact"

    test = Example(
        artifact=MyArtifact(
            email=tosca.Computed(factory=email_template), volumes=[10 * GB, 20 * GB]
        )
    )


def test_artifact():
    topology, runner = create_runner(Topology)
    service_template = runner.manifest.manifest.expanded["spec"]["service_template"]
    # pprint.pprint(service_template, indent=2)
    pprint.pprint(topology.test.artifact.contents, indent=2)
    assert topology.test.artifact.contents == (
        "server:\n"
        '                  admin: "artifact@example.com"\n'
        "                  host:\n"
        "                  \n"
        "                      \n"
        "                          - 0 100GB\n"
        "                          - 10.00001GB\n"
        "                          - nested: 10GB, 20GB, \n"
        "                          - again: 10GB, 20GB, \n"
        "                              \n"
        "                          - 1 100GB\n"
        "                          - 20.00001GB\n"
        "                          - nested: 10GB, 20GB, \n"
        "                          - again: 10GB, 20GB, \n"
        "                              \n"
        "                  "
    )
    service_template.pop("repositories")
    assert service_template == {
        "tosca_definitions_version": "tosca_simple_unfurl_1_0_0",
        "topology_template": {
            "node_templates": {
                "Topology.test": {
                    "type": "Example",
                    "artifacts": {
                        "artifact": {
                            "type": "MyArtifact",
                            "properties": {
                                "email": {
                                    "eval": {
                                        "computed": [
                                            "tests.test_dsl_integration:email_template:method"
                                        ]
                                    }
                                },
                                "volumes": ["10GB", "20GB"],
                            },
                            "file": "",
                            "contents": {
                                "eval": {
                                    "computed": [
                                        "tests.test_dsl_integration:Topology.MyArtifact._contents:method"
                                    ]
                                },
                            },
                        }
                    },
                    "metadata": {"module": "tests.test_dsl_integration"},
                }
            }
        },
        "artifact_types": {
            "MyArtifact": {
                "derived_from": "tosca.artifacts.Root",
                "properties": {
                    "staging": {"type": "boolean", "default": True},
                    "email": {"type": "string"},
                    "volumes": {
                        "type": "list",
                        "entry_schema": {"type": "scalar-unit.size"},
                        "default": [],
                    },
                },
            }
        },
        "node_types": {
            "Example": {
                "derived_from": "tosca.nodes.Root",
                "artifacts": {"artifact": {"type": "MyArtifact"}},
            }
        },
    }

def test_convert():
    path = os.path.dirname(__file__) + "/fixtures/autogenerate."
    os.system(f"touch -d 2025-04-26T15:47:36 {path}yaml")
    with open(path + "yaml") as f:
        assert (
            is_python_file_newer(f.read(), path + "yaml", None, os.path.dirname(path))
            == path + "py"
        )



@pytest.mark.parametrize("variant", ["pycache", "stale_yaml", "stale_cache"])
def test_imported_module_relative_imports(tmp_path, monkeypatch, variant):
    # b.py imports c.py; b.py is converted and cached in __pycache__
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    pkg_name = f"relimportpkg_{variant}"
    pkg_dir = tmp_path / pkg_name
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("")
    (pkg_dir / "c.py").write_text(
        "import tosca\n\nclass CType(tosca.nodes.Root):\n    c_prop: str = 'c'\n"
    )
    (pkg_dir / "b.py").write_text(
        "from .c import CType\n\nclass BType(CType):\n    b_prop: str = 'b'\n"
    )
    if variant != "pycache":
        # an out-of-date conversion that lacks CType
        if variant == "stale_yaml":
            stale_yaml = pkg_dir / "c.yaml"
        else:
            (pkg_dir / "__pycache__").mkdir()
            stale_yaml = pkg_dir / "__pycache__" / "c.yaml"
        stale_yaml.write_text(
            "# Generated by tosca.python2yaml from c.py at 2020-01-01T00:00:00 overwrite not modified\n"
            "tosca_definitions_version: tosca_simple_unfurl_1_0_0\n"
        )
        generated = datetime.datetime.fromisoformat("2020-01-01T00:00:00").timestamp()
        os.utime(stale_yaml, (generated, generated))
    monkeypatch.syspath_prepend(str(tmp_path))
    BType = importlib.import_module(f"{pkg_name}.b").BType

    tosca.global_state.mode = "parse"

    class test(tosca.Namespace):
        node = BType()

    try:
        # the second run loads the yaml cached by the first
        for _ in range(2):
            manifest, doc = namespace2manifest(test)
            assert (pkg_dir / "__pycache__" / "b.yaml").is_file()
            assert manifest.tosca and manifest.tosca.template
            topology_template = manifest.tosca.template.topology_template
            assert topology_template
            custom_defs = topology_template.custom_defs
            assert "CType" in custom_defs
            assert "BType" in custom_defs
            # the converted b.yaml's imports are relative to b.py, not __pycache__
            c_file = "c.yaml" if variant == "stale_yaml" else "__pycache__/c.yaml"
            assert custom_defs["CType"]["_source"]["file"] == c_file
    finally:
        for name in (pkg_name, f"{pkg_name}.b", f"{pkg_name}.c"):
            sys.modules.pop(name, None)


CACHED_LIB = """
import tosca


class Part(tosca.nodes.Root):
    label: str = ""


class Thing(tosca.nodes.Root):
    part: Part = tosca.DEFAULT

    def _template_init(self) -> None:
        if self.has_default(self.__class__.part):
            self.part = Part("thing_part", label="%s")
"""


def test_a_cached_conversion_is_regenerated_when_an_imported_module_changes(
    tmp_path, monkeypatch
):
    """The templates an imported class's _template_init creates are written into the
    including module's conversion, so a change to the imported module makes it stale."""
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    (tmp_path / "lib.py").write_text(CACHED_LIB % "one")
    (tmp_path / "service_template.py").write_text(
        "from .lib import Thing\n\nthing = Thing('thing')\n"
    )
    (tmp_path / "ensemble.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec:\n"
        "  service_template:\n    +include: service_template.py\n"
    )
    cache = tmp_path / "__pycache__" / "service_template.yaml"

    def forget_modules() -> None:
        # as a new process would: a module imported by an earlier load would be reused
        for name in list(sys.modules):
            if name.startswith("service_template"):
                sys.modules.pop(name, None)

    def load() -> str:
        forget_modules()
        YamlManifest(path=str(tmp_path / "ensemble.yaml"))
        return cache.read_text()

    try:
        assert "label: one" in load()
        generated = cache.stat().st_mtime_ns
        # unchanged, it's reused
        assert "label: one" in load()
        assert cache.stat().st_mtime_ns == generated

        # what it depends on is recorded beside it
        deps = json.loads((tmp_path / "__pycache__" / "service_template.deps.json").read_text())
        assert deps["sources"] == [os.path.realpath(tmp_path / "lib.py")]

        (tmp_path / "lib.py").write_text(CACHED_LIB % "two")
        # changed after the conversion (and before now, as an edit would be)
        later = generated + 1_000_000
        os.utime(tmp_path / "lib.py", ns=(later, later))
        assert "label: two" in load()
        regenerated = cache.stat().st_mtime_ns
        assert "label: two" in load()
        assert cache.stat().st_mtime_ns == regenerated

        # converted by another version of unfurl
        deps_path = tmp_path / "__pycache__" / "service_template.deps.json"
        deps = json.loads(deps_path.read_text())
        deps["unfurl"] = "0.0.1"
        deps_path.write_text(json.dumps(deps))
        load()
        assert cache.stat().st_mtime_ns != regenerated
        assert json.loads(deps_path.read_text())["unfurl"] != "0.0.1"
    finally:
        forget_modules()


REPEATED_ITEMS_TEMPLATE = """
from typing import Any, Dict, List, Sequence
import tosca


class Bucket(tosca.nodes.Root):
    pass


class Server(tosca.nodes.Root):
    ingress_from: List[Dict[str, Any]]
    buckets: Sequence[Bucket]


def peer(app: str) -> Dict[str, Any]:
    return dict(podSelector=dict(matchLabels=dict(app=app)))


server = Server(
    "server",
    ingress_from=[peer("tyk"), peer("webservice"), peer("sidekiq")],
    buckets=[Bucket("lfs"), Bucket("artifacts"), Bucket("uploads")],
)
"""


def test_a_template_included_twice_keeps_its_list_items(tmp_path, monkeypatch):
    """overrides.py's conversion repeats the templates it imports from service_template.py."""
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    (tmp_path / "service_template.py").write_text(REPEATED_ITEMS_TEMPLATE)
    (tmp_path / "overrides.py").write_text("from .service_template import server\n")
    (tmp_path / "ensemble-template.yaml").write_text(
        "spec:\n  service_template:\n    +include: service_template.py\n"
    )
    (tmp_path / "ensemble.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Ensemble\n+include: ensemble-template.yaml\n"
        "spec:\n  service_template:\n    +include: overrides.py\n"
    )
    try:
        manifest = YamlManifest(path=str(tmp_path / "ensemble.yaml"))
    finally:
        for name in list(sys.modules):
            if name.startswith("service_template"):
                sys.modules.pop(name, None)
    converted = (tmp_path / "__pycache__" / "overrides.yaml").read_text()
    assert "server:" in converted, "the template should be in both documents"
    assert manifest.tosca and manifest.tosca.topology
    server = manifest.tosca.topology.get_node_template("server")
    assert server
    tpl = server.toscaEntityTemplate.entity_tpl
    assert [
        peer["podSelector"]["matchLabels"]["app"]
        for peer in tpl["properties"]["ingress_from"]
    ] == ["tyk", "webservice", "sidekiq"]
    assert [dict(req) for req in tpl["requirements"]] == [
        {"buckets": "lfs"},
        {"buckets": "artifacts"},
        {"buckets": "uploads"},
    ]


HOSTS_ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      Host:
        derived_from: tosca:Root
        capabilities:
          host:
            type: tosca.capabilities.Container
      Hosted:
        derived_from: Host
        requirements:
          - host:
              node: Host
              relationship: tosca.relationships.HostedOn
              occurrences: [0, 1]
    topology_template:
      node_templates:
        cluster: {type: Host}
        other_cluster: {type: Host}
        namespace:
          type: Hosted
          requirements: [{host: cluster}]
        other_namespace:
          type: Hosted
          requirements: [{host: other_cluster}]
        other_release:
          type: Hosted
          requirements: [{host: other_namespace}]
        # lists what it depends on before its host
        release:
          type: Hosted
          requirements:
            - dependency: other_release
            - host: namespace
        # depends on its host too
        depends_on_host:
          type: Hosted
          requirements:
            - dependency: namespace
            - host: namespace
        only_depends:
          type: Hosted
          requirements: [{dependency: release}]
"""


@pytest.mark.parametrize(
    "name, hosts",
    [
        ("release", ["namespace", "cluster"]),
        ("depends_on_host", ["namespace", "cluster"]),
        ("only_depends", []),
    ],
)
def test_hosted_on_only_follows_hosts(name: str, hosts: List[str]) -> None:
    manifest = YamlManifest(HOSTS_ENSEMBLE)
    assert manifest.tosca
    template = manifest.tosca.get_template(name)
    assert template
    assert [node.name for node in template.hosted_on] == hosts
    runner = Runner(manifest)
    runner.run(JobOptions(skip_save=True, template=name))
    root = runner.manifest.rootResource
    assert root
    for node in manifest.tosca.topology.node_templates:
        if not root.find_instance(node):
            create_instance_from_spec(manifest, root, node, dict(template=node))
    instance = root.find_instance(name)
    assert instance
    assert [node.name for node in instance.hosted_on] == hosts


def test_an_external_job_keeps_the_jobs_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As when a plan first installs a tool with a job on the home project."""
    loader = tosca.loader
    resolver = object()
    module = ModuleType("tosca_repositories.mylib")
    job = create_job(
        YamlManifest("apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec: {}\n"),
        JobOptions(skip_save=True),
    )

    def run_on_another_project(self: Job, **opts: Any) -> List[Job]:
        loader._clear_private_modules()
        sys.modules["tosca_repositories.other"] = ModuleType("other")
        return []

    monkeypatch.setattr(Job, "_run_external", run_on_another_project)
    with loader.preserve_modules(), loader.using_resolver(resolver, str(tmp_path)):
        sys.modules["tosca_repositories.mylib"] = module
        job.run_external()
        assert loader.current_resolver() is resolver
        assert loader.current_base_dir() == str(tmp_path)
        assert sys.modules["tosca_repositories.mylib"] is module
        assert "tosca_repositories.other" not in sys.modules


def test_an_include_restores_the_outer_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import toscaparser.imports

    loader = tosca.loader
    (tmp_path / "included.yaml").write_text(
        "topology_template:\n  node_templates:\n    node:\n      type: tosca.nodes.Root\n"
    )
    (tmp_path / "ensemble.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec:\n"
        "  service_template:\n    +include: included.yaml\n"
    )
    during = []
    load_yaml = toscaparser.imports.ImportsLoader.load_yaml

    def record_resolver(self, *args: Any, **kw: Any) -> Any:
        during.append(loader.current_resolver())
        return load_yaml(self, *args, **kw)

    monkeypatch.setattr(toscaparser.imports.ImportsLoader, "load_yaml", record_resolver)
    outer = object()
    with loader.preserve_modules(), loader.using_resolver(outer, str(tmp_path)):
        manifest = YamlManifest(path=str(tmp_path / "ensemble.yaml"))
        assert loader.current_resolver() is outer
    assert manifest.tosca and manifest.tosca.get_template("node")
    assert during and all(resolver is not outer for resolver in during)


def test_manifest_cache_notices_a_template_removed_from_an_imported_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ensemble.py imports service_template.py, which imports cloud.py.

    A conversion of ensemble.py beside ensemble.yaml isn't saved, so nothing records what it imported.
    """
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "abort")
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    (tmp_path / "__pycache__").mkdir()
    cloud = tmp_path / "cloud.py"
    thing = "import tosca\n\n\nclass Thing(tosca.nodes.Root):\n    pass\n\n\nkeep = Thing('keep')\n"
    cloud.write_text(thing + "gone = Thing('gone')\n")
    (tmp_path / "service_template.py").write_text(
        "from typing import Sequence\nimport tosca\nfrom . import cloud\nfrom .cloud import Thing\n\n\n"
        "class Top(tosca.nodes.Root):\n    parts: Sequence[Thing] = ()\n\n\n"
        "things = [getattr(cloud, name, None) for name in ('keep', 'gone')]\n"
        "top = Top('top', parts=[thing for thing in things if thing])\n"
    )
    (tmp_path / "ensemble.py").write_text("from .service_template import top\n")
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec:\n"
        "  service_template:\n    +include: ensemble.py\n"
    )

    def load() -> List[str]:
        for name in list(sys.modules):
            if name.startswith("service_template"):
                sys.modules.pop(name, None)
        manifest = LocalEnv(
            str(ensemble), homePath="", overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True)
        ).get_manifest()
        manifest._save_cache()
        assert manifest.tosca and manifest.tosca.topology
        templates = manifest.tosca.topology.node_templates
        return sorted(name for name in templates if name in ("keep", "gone", "top"))

    try:
        assert load() == ["gone", "keep", "top"]
        cloud.write_text(thing)
        later = cloud.stat().st_mtime_ns + 1_000_000_000
        os.utime(cloud, ns=(later, later))
        assert load() == ["keep", "top"]
        assert load() == ["keep", "top"]
    finally:
        for name in list(sys.modules):
            if name.startswith("service_template"):
                sys.modules.pop(name, None)


@pytest.mark.parametrize("safe_mode", [False, True])
@pytest.mark.parametrize("use_cache", ["abort", "noload,nosave"])
@pytest.mark.parametrize("imported_by", ["blueprint", "type", "module of constants"])
def test_a_changed_constant_is_noticed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    imported_by: str,
    use_cache: str,
    safe_mode: bool,
) -> None:
    """A module that only defines constants isn't converted, but its values are in the conversions."""
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", use_cache)
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    (tmp_path / "__pycache__").mkdir()
    constants = tmp_path / "constants.py"
    constants.write_text("IMAGE = 'one'\n")
    app = "import tosca\nfrom .%s import IMAGE\n\n\nclass App(tosca.nodes.Root):\n    image: str = %s\n"
    if imported_by == "type":
        (tmp_path / "app_types.py").write_text(app % ("constants", "IMAGE"))
        blueprint = "from .app_types import App\n\napp = App('app')\n"
    elif imported_by == "blueprint":
        blueprint = app % ("constants", "''") + "\n\napp = App('app', image=IMAGE)\n"
    else:
        (tmp_path / "more.py").write_text("from .constants import IMAGE\n")
        blueprint = app % ("more", "''") + "\n\napp = App('app', image=IMAGE)\n"
    (tmp_path / "service_template.py").write_text(blueprint)
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec:\n"
        "  service_template:\n    +include: service_template.py\n"
    )

    def forget_modules() -> None:
        for name in list(sys.modules):
            if name.startswith("service_template"):
                sys.modules.pop(name, None)

    def load() -> str:
        forget_modules()
        caplog.clear()
        manifest = LocalEnv(
            str(ensemble), homePath="", overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True)
        ).get_manifest(safe_mode=safe_mode)
        manifest._save_cache()
        assert manifest.tosca
        template = manifest.tosca.get_template("app")
        assert template
        return template.properties["image"]

    def set_time(path: Path, after: Path) -> None:
        # after every conversion the load wrote, as a real edit would be
        later = max(f.stat().st_mtime_ns for f in after.parent.iterdir()) + 1_000_000
        os.utime(path, ns=(later, later))

    conversion = tmp_path / "__pycache__" / "service_template.yaml"
    try:
        assert load() == "one"
        # an unchanged project is loaded from a cache
        assert load() == "one"
        assert "converting Python to YAML" not in caplog.text

        constants.write_text("IMAGE = 'two'\n")
        set_time(constants, conversion)
        assert load() == "two"

        # a list of sources from an older version only has modules with types
        deps_path = conversion.with_suffix(".deps.json")
        deps = json.loads(deps_path.read_text())
        assert str(constants.resolve()) in deps["sources"]
        del deps["format"]
        deps_path.write_text(json.dumps(dict(deps, sources=[])))
        constants.write_text("IMAGE = 'three'\n")
        set_time(constants, conversion)
        assert load() == "three"
    finally:
        forget_modules()


READ_ONLY_BLUEPRINT = """
from typing import Any, Dict, List, Union
import unfurl
import tosca
from tosca import Attribute, Computed, Eval, Property
from unfurl.configurators.templates.docker import unfurl_datatypes_DockerContainer


class App(tosca.nodes.Root):
    container: unfurl_datatypes_DockerContainer = Property(
        factory=lambda: unfurl_datatypes_DockerContainer(image="i", entrypoint=["VERSION"])
    )
    names: List[str] = Property(factory=lambda: ["x", "y"])
    maps: Dict[str, Any] = Property(
        factory=lambda: {"v": "VERSION", "items": Eval({"eval": ".::names", "foreach": {"k": "$item"}})}
    )

    def _summary(self) -> Dict[str, Any]:
        # deploy, command and pull_policy aren't set
        c = self.container
        return dict(entrypoint=list(c.entrypoint or []), unset=[c.deploy, c.command, c.pull_policy])

    summary: Dict[str, Any] = Computed(factory=_summary)

    def configure(self, **kw: Any) -> Any:
        return unfurl.configurators.TemplateConfigurator(
            unfurl.configurators.TemplateInputs(
                run=Eval({"eval": ".::summary"}),
                done=unfurl.configurators.DoneDict(status=Eval("ok")),
                resultTemplate=Eval("{{ SELF.maps | map_value | to_json and '' }}"),
            )
        )


app = App("app")
"""


def test_reading_a_property_doesnt_save_it_as_an_attribute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A saved attribute hides a default that changes later, even with --force."""
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    (tmp_path / "__pycache__").mkdir()
    blueprint = tmp_path / "service_template.py"
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec:\n"
        "  service_template:\n    +include: service_template.py\n"
    )

    def forget_modules() -> None:
        for name in list(sys.modules):
            if name.startswith("service_template"):
                sys.modules.pop(name, None)

    def deploy(version: str, **options: Any) -> Tuple[List[str], Any]:
        forget_modules()
        contents = READ_ONLY_BLUEPRINT.replace("VERSION", version)
        if not blueprint.exists() or blueprint.read_text() != contents:
            blueprint.write_text(contents)
        manifest = LocalEnv(
            str(ensemble), homePath="", overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True)
        ).get_manifest()
        job = Runner(manifest).run(JobOptions(skip_local_install=True, **options))
        assert job and not job.unexpectedAbort, job and job.unexpectedAbort
        assert job.status == Status.ok, job.summary()
        app = job.rootResource.find_instance("app")
        assert app
        assert not {"container", "maps"} & set(app._attributes)
        tasks = [task for task in job.workDone.values() if task.result]
        return [task.target.name for task in tasks], app.attributes

    try:
        ran, attributes = deploy("one")
        assert ran == ["app"]
        assert attributes["maps"]["v"] == "one"
        assert deploy("one")[0] == []
        ran, attributes = deploy("two", force=True)
        assert ran == ["app"]
        assert attributes["container"]["entrypoint"] == ["two"]
        assert attributes["maps"]["v"] == "two"
    finally:
        forget_modules()


COMPUTED_COPY_BLUEPRINT = """
from typing import Any, Callable, Dict, Optional
import tosca
from tosca import Attribute, Computed, Eval, Property
from unfurl.configurator import TaskView
from unfurl.tosca_plugins import expr


class TopInputs(tosca.TopologyInputs):
    version: str = "VERSION"


class Base(tosca.nodes.Root):
    base: Dict[str, str] = Property(factory=lambda: {"A": "a"})
    merged: Dict[str, str] = Eval(
        expr.template(
            contents="{% set x = a.copy() %}{% set _ = x.update(b) %}{{ x }}",
            vars=dict(a=Eval({"eval": ".::base"}), b={"V": TopInputs.version, "N": {"k": "v"}}),
        )
    )
    rendered: Optional[str] = Attribute(default=None)


class App(Base):
    def configure(self, **kw: Any) -> Callable[["App", TaskView], bool]:
        return App.render

    def render(self, task: TaskView) -> bool:
        self.rendered = task.query(".::merged")["V"]
        return True


class CopyApp(App):
    def _merged(self) -> Dict[str, str]:
        d = self.base.copy()
        d["V"] = "VERSION"
        d["N"] = {"k": "v"}
        return d

    merged: Dict[str, str] = Computed(factory=_merged)


class Reader(tosca.nodes.Root):
    app: Base
    rendered: Optional[str] = Attribute(default=None)

    def configure(self, **kw: Any) -> Callable[["Reader", TaskView], bool]:
        return Reader.render

    def render(self, task: TaskView) -> bool:
        self.rendered = self.app.merged["V"]
        return True


class Setter(App):
    seen: Optional[str] = Attribute(default=None)

    def configure(self, **kw: Any) -> Callable[["Setter", TaskView], bool]:
        return Setter.edit

    def edit(self, task: TaskView) -> bool:
        merged = task.target.attributes["merged"]
        self.seen = merged.get("SET")
        merged["SET"] = "v"
        merged["A"] = "edited"
        return True


class CopySetter(CopyApp):
    def configure(self, **kw: Any) -> Callable[["CopySetter", TaskView], bool]:
        return CopySetter.edit

    def edit(self, task: TaskView) -> bool:
        merged = task.target.attributes["merged"]
        merged["N"]["k"] = "z"
        return True


class AliasApp(Base):
    alias: Dict[str, str] = Eval({"eval": ".::base"})
    alias_has_y: Optional[bool] = Attribute(default=None)

    def configure(self, **kw: Any) -> Callable[["AliasApp", TaskView], bool]:
        return AliasApp.edit

    def edit(self, task: TaskView) -> bool:
        self.rendered = task.target.attributes["base"].get("X")
        task.target.attributes["base"]["X"] = "x"
        assert task.target.attributes["alias"]["X"] == "x"
        task.target.attributes["base"]["Y"] = "y"
        self.alias_has_y = "Y" in task.target.attributes["alias"]
        return True


class AliasReader(tosca.nodes.Root):
    app: AliasApp
    rendered: Optional[str] = Attribute(default=None)

    def configure(self, **kw: Any) -> Callable[["AliasReader", TaskView], bool]:
        return AliasReader.render

    def render(self, task: TaskView) -> bool:
        self.rendered = self.app.alias["X"]
        return True


app = App("app")
copyapp = CopyApp("copyapp")
shared = Base("shared")
reader = Reader("reader", app=shared)
EXTRA
"""

# the same template as Base.merged, in YAML
YAML_APP = """
    topology_template:
      node_templates:
        yamlapp:
          type: App
          properties:
            merged:
              eval:
                template: "{% set x = a.copy() %}{% set _ = x.update(b) %}{{ x }}"
              vars:
                a:
                  eval: .::base
                b:
                  V:
                    get_input: version
                  N:
                    k: v
"""


def _computed_copy_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    (tmp_path / "__pycache__").mkdir()
    blueprint = tmp_path / "service_template.py"
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec:\n"
        "  service_template:\n    +include: service_template.py\n" + YAML_APP
    )

    def forget_modules() -> None:
        for name in list(sys.modules):
            if name.startswith("service_template"):
                sys.modules.pop(name, None)

    def deploy(version: str, extra: str = "", **options: Any) -> Any:
        forget_modules()
        contents = COMPUTED_COPY_BLUEPRINT.replace("VERSION", version).replace(
            "EXTRA", extra
        )
        if not blueprint.exists() or blueprint.read_text() != contents:
            blueprint.write_text(contents)
        manifest = LocalEnv(
            str(ensemble), homePath="", overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True)
        ).get_manifest()
        job = Runner(manifest).run(JobOptions(skip_local_install=True, **options))
        assert job and not job.unexpectedAbort, job and job.unexpectedAbort
        assert job.status == Status.ok, job.summary()
        return job

    return deploy, forget_modules


def test_reading_a_computed_copy_doesnt_save_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Edits an expression makes to a copy while it's evaluated don't make a task's read a change."""
    deploy, forget_modules = _computed_copy_project(tmp_path, monkeypatch)
    try:
        for version, options in [("one", {}), ("two", dict(force=True))]:
            job = deploy(version, **options)
            ran = sorted(task.target.name for task in job.workDone.values() if task.result)
            assert ran == ["app", "copyapp", "reader", "yamlapp"]
            saved, stale = [], []
            for name in ["app", "copyapp", "yamlapp", "shared"]:
                instance = job.rootResource.find_instance(name)
                assert instance
                if "merged" in instance._attributes:
                    saved.append(name)
                if instance.attributes["merged"] != {"A": "a", "V": version, "N": {"k": "v"}}:
                    stale.append(name)
                if name != "shared" and instance.attributes["rendered"] != version:
                    stale.append(name + ".rendered")
            reader = job.rootResource.find_instance("reader")
            assert reader
            if reader.attributes["rendered"] != version:
                stale.append("reader.rendered")
            assert (version, saved, stale) == (version, [], [])
    finally:
        forget_modules()


def test_a_task_editing_a_computed_map_saves_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deploy, forget_modules = _computed_copy_project(tmp_path, monkeypatch)
    try:
        expected = {"A": "edited", "V": "one", "N": {"k": "v"}, "SET": "v"}
        copy_expected = {"A": "a", "V": "one", "N": {"k": "z"}}
        extra = 'setter = Setter("setter")\ncopysetter = CopySetter("copysetter")'
        job = deploy("one", extra)
        setter = job.rootResource.find_instance("setter")
        assert setter
        assert setter.attributes["seen"] is None
        assert setter._attributes["merged"] == expected
        copysetter = job.rootResource.find_instance("copysetter")
        assert copysetter
        assert copysetter._attributes.get("merged") == copy_expected

        job = deploy("two", extra, force=True)
        setter = job.rootResource.find_instance("setter")
        assert setter
        assert setter.attributes["seen"] == "v"
        assert setter.attributes["merged"] == expected
        copysetter = job.rootResource.find_instance("copysetter")
        assert copysetter
        assert copysetter.attributes["merged"] == copy_expected
    finally:
        forget_modules()


def test_an_expression_reading_an_edited_map_doesnt_lose_the_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deploy, forget_modules = _computed_copy_project(tmp_path, monkeypatch)
    extra = 'aliasapp = AliasApp("aliasapp")\naliasreader = AliasReader("aliasreader", app=aliasapp)'
    try:
        for options in [{}, dict(force=True)]:
            job = deploy("one", extra, **options)
            aliasapp = job.rootResource.find_instance("aliasapp")
            assert aliasapp
            assert aliasapp._attributes["base"] == {"A": "a", "X": "x", "Y": "y"}
            assert "alias" not in aliasapp._attributes
            aliasreader = job.rootResource.find_instance("aliasreader")
            assert aliasreader
            assert aliasreader.attributes["rendered"] == "x"
        assert aliasapp.attributes["rendered"] == "x"
        assert aliasapp.attributes["alias_has_y"] is True
    finally:
        forget_modules()


def test_manifest_cache_notices_an_edit_that_keeps_the_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "abort")
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec:\n"
        "  service_template:\n    topology_template:\n      node_templates:\n"
        "        thing:\n          type: tosca:Root\n          metadata:\n"
        "            label: one\n"
    )

    def load() -> YamlManifest:
        return LocalEnv(
            str(ensemble), homePath="", overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True)
        ).get_manifest()

    def label(manifest: YamlManifest) -> str:
        assert manifest.tosca
        thing = manifest.tosca.get_template("thing")
        assert thing
        return thing.toscaEntityTemplate.entity_tpl["metadata"]["label"]

    manifest = load()
    manifest._save_cache()
    assert label(manifest) == "one"
    ensemble.write_text(ensemble.read_text().replace("one", "two"))
    later = ensemble.stat().st_mtime_ns + 1_000_000_000
    os.utime(ensemble, ns=(later, later))
    assert label(load()) == "two"


@pytest.mark.parametrize(
    "saved_with, loaded_with, change, reused",
    [
        ("", "", None, True),
        ("", "", "version", False),
        ("", "", "commit", True),
        ("", "", "format", False),
        # saved before the cache recorded the version of Unfurl
        ("", "", "unrecorded", False),
        ("commit", "commit", None, True),
        ("commit", "commit", "version", False),
        ("commit", "commit", "commit", False),
        ("", "commit", None, False),
        ("commit", "", None, False),
    ],
)
def test_manifest_cache_notices_another_version_of_unfurl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    saved_with: str,
    loaded_with: str,
    change: Optional[str],
    reused: bool,
) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "abort," + saved_with)
    monkeypatch.setattr("unfurl.yamlmanifest.__version__", lambda prerelease: "1.0")
    monkeypatch.setattr("unfurl.yamlmanifest.get_package_digest", lambda: "aaaa")
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text("apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec: {}\n")

    def load() -> YamlManifest:
        return LocalEnv(
            str(ensemble), homePath="", overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True)
        ).get_manifest()

    manifest = load()
    if change == "unrecorded":
        setattr(manifest, "cache_version", YamlManifest.CACHE_VERSION)
    manifest._save_cache()
    monkeypatch.setenv("UNFURL_USE_CACHE", "abort," + loaded_with)
    if change == "version":
        monkeypatch.setattr("unfurl.yamlmanifest.__version__", lambda prerelease: "1.1")
    elif change == "commit":
        monkeypatch.setattr("unfurl.yamlmanifest.get_package_digest", lambda: "bbbb")
    elif change == "format":
        monkeypatch.setattr(
            YamlManifest, "CACHE_VERSION", YamlManifest.CACHE_VERSION + 1
        )
    load()
    assert ("Loaded manifest from cache" in caplog.text) == reused
    assert ("cache version changed" in caplog.text) != reused


@pytest.mark.parametrize("include", [False, True])
@pytest.mark.parametrize("ensemble_changed", [False, True])
def test_manifest_cache_notices_a_changed_imported_module(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ensemble_changed: bool,
    include: bool,
) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "abort")
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    (tmp_path / "__pycache__").mkdir()
    lib = tmp_path / "lib.py"
    # Other's default is only in the YAML converted from lib.py
    other = '\n\nclass Other(tosca.nodes.Root):\n    value: str = "%s"\n'
    lib.write_text(CACHED_LIB % "one" + other % "one")
    (tmp_path / "service_template.py").write_text(
        "from .lib import Other, Thing\n\n"
        "thing = Thing('thing')\nother = Other('other')\n"
    )
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec:\n"
        "  service_template:\n"
        + (
            "    +include: service_template.py\n"
            if include
            else "    imports:\n      - file: service_template.py\n"
        )
    )
    cache = tmp_path / "__pycache__" / "service_template.yaml"

    def load() -> YamlManifest:
        for name in list(sys.modules):
            if name.startswith("service_template"):
                sys.modules.pop(name, None)
        return LocalEnv(
            str(ensemble), homePath="", overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True)
        ).get_manifest()

    restored: List[Optional[YamlManifest]] = []
    restore = YamlManifest.restore_from_pickle

    def spy(pickle_path: str, local_env: LocalEnv) -> Optional[YamlManifest]:
        restored.append(restore(pickle_path, local_env))
        return restored[-1]

    monkeypatch.setattr(YamlManifest, "restore_from_pickle", staticmethod(spy))
    load()._save_cache()
    assert "label: one" in cache.read_text()
    # an unchanged project is loaded from the cache
    assert load() is restored[-1]

    lib.write_text(CACHED_LIB % "two" + other % "two")
    # after every conversion the load wrote, as a real edit would be
    later = max(f.stat().st_mtime_ns for f in cache.parent.iterdir()) + 1_000_000
    os.utime(lib, ns=(later, later))
    if ensemble_changed:
        ensemble.write_text(ensemble.read_text() + "\n# changed\n")
    manifest = load()
    assert restored[-1] is None
    assert "label: two" in cache.read_text()
    assert manifest.tosca and manifest.tosca.topology
    labels = [
        template.properties["label"]
        for template in manifest.tosca.topology.node_templates.values()
        if "label" in template.properties
    ]
    # a TOSCA import doesn't add the imported file's templates to the topology
    assert labels == (["two"] if include else []), labels
    if include:
        other_template = manifest.tosca.get_template("other")
        assert other_template and other_template.properties["value"] == "two"


@pytest.mark.parametrize("variant", ["edited", "regenerated", "handwritten"])
def test_edited_generated_yaml_warning(tmp_path, monkeypatch, caplog, variant):
    # c.yaml is imported by the yaml converted from b.py, shadowing c.py if it isn't regenerated
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    caplog.set_level(logging.WARNING, logger="unfurl")
    pkg_name = f"editedyamlpkg_{variant}"
    pkg_dir = tmp_path / pkg_name
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("")
    (pkg_dir / "c.py").write_text(
        "import tosca\n\nclass CType(tosca.nodes.Root):\n    c_prop: str = 'c'\n"
    )
    (pkg_dir / "b.py").write_text(
        "from .c import CType\n\nclass BType(CType):\n    b_prop: str = 'b'\n"
    )
    header = (
        ""
        if variant == "handwritten"
        else "# Generated by tosca.python2yaml from c.py at 2020-01-01T00:00:00 overwrite not modified\n"
    )
    c_yaml = pkg_dir / "c.yaml"
    c_yaml.write_text(
        header
        + """tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  CType:
    derived_from: tosca.nodes.Root
    properties:
      c_yaml_prop:
        type: string
        default: yaml
"""
    )
    generated = datetime.datetime.fromisoformat("2020-01-01T00:00:00").timestamp()
    if variant != "regenerated":
        generated += 86400  # edited a day later, but still older than c.py
    os.utime(c_yaml, (generated, generated))
    monkeypatch.syspath_prepend(str(tmp_path))
    BType = importlib.import_module(f"{pkg_name}.b").BType

    tosca.global_state.mode = "parse"

    class test(tosca.Namespace):
        node = BType()

    try:
        for _ in range(2):
            manifest, doc = namespace2manifest(test)
            assert manifest.tosca and manifest.tosca.template
            topology_template = manifest.tosca.template.topology_template
            assert topology_template
            c_props = topology_template.custom_defs["CType"]["properties"]
            if variant == "regenerated":
                assert "c_prop" in c_props
            else:
                assert "c_yaml_prop" in c_props
        warnings = [
            r for r in caplog.records if "which was edited after it was generated" in r.getMessage()
        ]
        if variant == "edited":
            assert len(warnings) == 1
            message = warnings[0].getMessage()
            assert str(c_yaml) in message and str(pkg_dir / "c.py") in message
        else:
            assert not warnings
    finally:
        for name in (pkg_name, f"{pkg_name}.b", f"{pkg_name}.c"):
            sys.modules.pop(name, None)



def raise_type_error() -> str:
    raise TypeError("computed type error")


def raise_key_error() -> str:
    raise KeyError("computed key error")


computed_error_manifest = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      Source:
        derived_from: tosca.nodes.Root
        properties:
          prop:
            type: string
            required: false
    topology_template:
      node_templates:
        source:
          type: Source
          properties:
            prop:
              eval:
                computed: tests.test_dsl_integration:%s
        consumer:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Template
                  inputs:
                    run:
                      eval: %s
                    done:
                      outputs:
                        out:
                          eval: $inputs::run
"""


@pytest.mark.parametrize(
    "func,message",
    [
        ("raise_type_error", "computed type error"),
        ("raise_key_error", "computed key error"),
    ],
)
def test_computed_error_fails_render(
    func: str, message: str, caplog: pytest.LogCaptureFixture
) -> None:
    manifest = YamlManifest(computed_error_manifest % (func, "::source::prop"))
    job = Runner(manifest).run(JobOptions(skip_save=True))
    assert job and job.status == Status.error
    render_errors = [
        r.exc_info[1]
        for r in caplog.records
        if "Configurator render failed" in r.getMessage() and r.exc_info
    ]
    assert len(render_errors) == 1
    assert str(render_errors[0]).startswith("error evaluating computed: ")
    assert message in str(render_errors[0])


def test_missing_key_evaluates_to_none() -> None:
    manifest = YamlManifest(
        computed_error_manifest % ("raise_type_error", "::source::no_such_prop")
    )
    job = Runner(manifest).run(JobOptions(skip_save=True))
    assert job
    (task,) = job.workDone.values()
    assert task.target.name == "consumer"
    assert task.result.success
    assert task.outputs == {"out": None}


not_found_manifest = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      Box:
        derived_from: tosca.nodes.Root
        capabilities:
          host:
            type: tosca.capabilities.Compute
      Probe:
        derived_from: tosca.nodes.Root
        requirements:
          - host:
              node: Box
              relationship: tosca.relationships.HostedOn
              occurrences: [0, 1]
        properties:
          port:
            type: integer
            default: 80
          m:
            type: map
            default: {a: 1}
          tags:
            type: list
            default: [web]
          opt:
            type: string
            required: false
          opt_size:
            type: scalar-unit.size
            required: false
          opt_list:
            type: list
            required: false
          value:
            type: any
            required: false
    topology_template:
      node_templates:
        box:
          type: Box
        other:
          type: Probe
        probe:
          type: Probe
          requirements:
            - host: box
          properties:
            value: %(expr)s
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Template
                  inputs:
                    run: %(expr)s
                    done:
                      outputs:
                        out: {eval: $inputs::run}
"""

get_property_not_found = [
    "{eval: {get_property: [SELF, undefined_prop]}}",
    "{eval: {get_property: [no_such_node, port]}}",
    "{eval: {get_property: [SELF, m, no_such_key]}}",
    "{eval: {get_property: [SELF, tags, 5]}}",
    "{eval: {get_property: [HOST, port]}}",
]


def _resolve_probe_value(expr: str) -> list:
    manifest = YamlManifest(not_found_manifest % dict(expr=expr))
    Runner(manifest).static_plan()
    root = manifest.rootResource
    assert root and root.imports is not None
    other = root.find_resource("other")
    root.imports.add_import("secret", other)
    root.imports.add_import("local", other)
    return Ref("::probe::value").resolve(RefContext(root))


@pytest.mark.parametrize(
    "expr",
    get_property_not_found
    + [
        "{eval: {get_attribute: [SELF, m, no_such_key]}}",
        "{eval: {get_attribute: [no_such_node, m]}}",
        "{eval: {get_property: [other, opt]}}",
        "{eval: {get_env: NO_SUCH_ENV_VAR}}",
        "{eval: {secret: no_such_secret}}",
        "{eval: {local: no_such_local}}",
        "{eval: {get_artifact: [SELF, no_such_artifact]}}",
        "{eval: {to_label: {eval: '.::no_such'}}}",
        "{eval: {and: ['.::no_such', 1]}}",
        "{eval: {token: ['host', ':', 1]}}",
        "{eval: {scalar: {eval: '::other::opt_size'}}}",
        "{eval: {scalar_value: {eval: '::other::opt_size'}, unit: GB}}",
    ],
)
def test_not_found_evaluates_to_none(expr: str) -> None:
    assert _resolve_probe_value(expr) == [None]


def test_foreach_over_missing_is_empty() -> None:
    assert _resolve_probe_value(
        "{eval: {foreach: [{eval: '::other::opt_list'}, '$item']}}"
    ) == _resolve_probe_value("{eval: {foreach: [[], '$item']}}")


@pytest.mark.parametrize("expr", get_property_not_found)
def test_get_property_not_found_operation_input(expr: str) -> None:
    manifest = YamlManifest(not_found_manifest % dict(expr=expr))
    job = Runner(manifest).run(JobOptions(skip_save=True))
    assert job and job.status == Status.ok
    (task,) = [t for t in job.workDone.values() if t.target.name == "probe"]
    assert task.outputs == {"out": None}


def test_operator_on_missing_value_fails() -> None:
    with pytest.raises(UnfurlEvalError, match="error evaluating gt"):
        _resolve_probe_value("{eval: {gt: [{eval: '::other::opt'}, 5]}}")


def test_a_python_blueprint_named_like_its_ensemble_is_converted_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """ensemble.yaml beside an ensemble.py isn't its conversion: that's kept in __pycache__."""
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    caplog.set_level(1)
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    (tmp_path / "ensemble.py").write_text("import tosca\n\napp = tosca.nodes.Root('app')\n")
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec:\n"
        "  service_template:\n    +include: ensemble.py\n"
    )
    original = ensemble.read_text()

    def load() -> None:
        for name in list(sys.modules):
            if name.startswith("service_template"):
                sys.modules.pop(name, None)
        caplog.clear()
        manifest = LocalEnv(
            str(ensemble), homePath="", overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True)
        ).get_manifest()
        assert manifest.tosca and manifest.tosca.get_template("app")

    load()
    assert (tmp_path / "__pycache__" / "ensemble.yaml").exists()
    load()
    assert "converting Python to YAML" not in caplog.text
    assert ensemble.read_text() == original


def test_an_imported_module_is_converted_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Each type a blueprint uses from another module used to convert that module again."""
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    caplog.set_level(logging.INFO)
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    (tmp_path / "app_types.py").write_text(
        "import tosca\n\n\nclass App(tosca.nodes.Root):\n    pass\n\n\n"
        "class Db(tosca.nodes.Root):\n    pass\n"
    )
    (tmp_path / "service_template.py").write_text(
        "from .app_types import App, Db\n\napp = App('app')\ndb = Db('db')\n"
    )
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec:\n"
        "  service_template:\n    +include: service_template.py\n"
    )
    try:
        manifest = LocalEnv(
            str(ensemble), homePath="", overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True)
        ).get_manifest()
        assert manifest.tosca and manifest.tosca.get_template("db")
    finally:
        for name in list(sys.modules):
            if name.startswith("service_template"):
                sys.modules.pop(name, None)
    saved = [r for r in caplog.records if "saving imported python module as YAML at" in r.getMessage()]
    assert [r.getMessage().rsplit("/", 1)[-1] for r in saved] == ["app_types.yaml"]


def test_manifest_cache_is_used_with_connections_in_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Loading added a connection's settings and variables to the context the cache compares."""
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "abort")
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
        "environments:\n  defaults:\n    variables:\n      FROM_PROJECT: one\n"
        "    connections:\n      cluster:\n        type: unfurl.relationships.ConnectsTo.K8sCluster\n"
        "        metadata: {note: kept}\n"
        "        properties:\n          KUBECONFIG: /a/kubeconfig\n"
    )
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec:\n  service_template:\n"
        "    imports:\n      - repository: unfurl\n        file: tosca_plugins/k8s.yaml\n"
        "    topology_template:\n      node_templates:\n        n: {type: tosca.nodes.Root}\n"
    )

    def load() -> YamlManifest:
        return LocalEnv(
            str(ensemble), homePath="", overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True)
        ).get_manifest()

    restored: List[Optional[YamlManifest]] = []
    restore = YamlManifest.restore_from_pickle

    def spy(pickle_path: str, local_env: LocalEnv) -> Optional[YamlManifest]:
        restored.append(restore(pickle_path, local_env))
        return restored[-1]

    monkeypatch.setattr(YamlManifest, "restore_from_pickle", staticmethod(spy))
    first = load()
    assert first.rootResource and first.rootResource._environ.get("KUBECONFIG") == "/a/kubeconfig"
    first._save_cache()
    assert load() is restored[-1]


def test_an_ensemble_importing_a_type_from_its_spec_repository_loads_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The conversion of ensemble.py declares the "spec" repository, which is the project itself."""
    from click.testing import CliRunner
    from unfurl.testing import init_project

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    init_project(CliRunner(), env=dict(UNFURL_HOME=""))
    (tmp_path / "spec_types.py").write_text(
        "import tosca\n\n\nclass Shared(tosca.nodes.Root):\n    size: int = 1\n"
    )
    (tmp_path / "ensemble" / "ensemble.py").write_text(
        "from tosca_repositories.spec.spec_types import Shared\n\nshared = Shared('shared')\n"
    )
    ensemble = tmp_path / "ensemble" / "ensemble.yaml"
    ensemble.write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec:\n  service_template:\n    +?include: ensemble.py\n"
    )
    (tmp_path / "__pycache__").mkdir(exist_ok=True)
    (tmp_path / "ensemble" / "__pycache__").mkdir(exist_ok=True)

    def load() -> YamlManifest:
        for name in list(sys.modules):
            if name.startswith(("service_template", "tosca_repositories.spec")):
                sys.modules.pop(name, None)
        return LocalEnv(
            str(ensemble), homePath="", overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True)
        ).get_manifest()

    try:
        for _ in range(2):  # the second load reuses the conversions
            manifest = load()
            assert manifest.tosca and manifest.tosca.get_template("shared")
            assert "" not in manifest.repositories
    finally:
        for name in list(sys.modules):
            if name.startswith(("service_template", "tosca_repositories.spec")):
                sys.modules.pop(name, None)


def test_a_module_is_converted_again_if_its_repository_cant_be_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The conversion names the repository it came from, which can't be found without a LocalEnv."""
    from git import Repo

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    Repo.init(tmp_path).create_remote("origin", "https://example.com/types.git")
    (tmp_path / "sizes.py").write_text("SIZE = 1\n")
    (tmp_path / "app_types.py").write_text(
        "import tosca\nfrom .sizes import SIZE\n\n\n"
        "class App(tosca.nodes.Root):\n    size: int = SIZE\n"
    )
    ensemble = {
        "apiVersion": "unfurl/v1.0.0",
        "kind": "Ensemble",
        "spec": {
            "service_template": {
                "imports": [{"file": "app_types.py"}],
                "topology_template": {"node_templates": {"app": {"type": "App"}}},
            }
        },
    }
    (tmp_path / "ensemble.yaml").write_text(json.dumps(ensemble))
    (tmp_path / "__pycache__").mkdir()

    def forget_modules() -> None:
        for name in list(sys.modules):
            if name.startswith(("service_template", "tosca_repositories.spec")):
                sys.modules.pop(name, None)

    try:
        LocalEnv(
            str(tmp_path / "ensemble.yaml"),
            homePath="",
            overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True),
        ).get_manifest()
        deps = json.loads((tmp_path / "__pycache__" / "app_types.deps.json").read_text())
        assert deps["repositories"] == {"spec": str(tmp_path.resolve())}

        forget_modules()
        manifest = YamlManifest(ensemble)
        assert manifest.tosca and manifest.tosca.get_template("app")
    finally:
        forget_modules()


def test_semver_match_in_a_template_is_an_expression() -> None:
    tosca.global_state.mode = "parse"
    try:
        check = functions.semver_match("<2.0", expr.get_input("version"))
        assert check == tosca.EvalData(
            {"eval": {"semver_match": ["<2.0", {"get_input": "version"}]}}
        )
        assert functions.semver_match("<2.0", "1.10.0") is True
        with pytest.raises(ValueError):
            functions.semver_match("<two", "1.0.0")
    finally:
        tosca.global_state.mode = "runtime"
