"""In safe mode, a project's expressions and templates run only safe functions.

Each test loads a project the way the server does (``_make_readonly_localenv``)
and checks that an expression needing an unsafe function doesn't run: the
project's ``marker.py``, or a marker module, writes a file when it does. Each
test also loads the same project outside safe mode and checks that the file
appears, so it can't pass because the route stopped working.
"""

import json
import subprocess
import sys
from pathlib import Path
from typing import Callable, Dict, Iterator, Set, Type

import pytest

from unfurl import to_json
from unfurl.eval import (
    RefContext,
    SafeRefContext,
    UnfurlEvalError,
    context_for,
    map_value,
)
from unfurl.localenv import LocalEnv
from unfurl.projectpaths import FilePath
from unfurl.result import ResourceRef, ResultsMap
from unfurl.runtime import NodeInstance
from unfurl.support import DelegateAttributes, _template_func
from unfurl.util import UnfurlError
from unfurl.yamlmanifest import YamlManifest

ROUTES = (
    "template",
    "status",
    "query",
    "map_value",
    "results",
    "default",
    "env",
    "inherit",
    "local_default",
)

MARKER = "import os\n" + "".join(
    f"""

def {route}(ctx, args=None):
    open(os.path.join(os.path.dirname(__file__), "ran-{route}"), "w").close()
    return "{route}"
"""
    for route in ROUTES
)

MARKER_MODULE = """
MARKER = {marker!r}


def run(*args, **kw):
    open(MARKER, "w").close()
    return "ran"


class Marker:
    def __init__(self, name, resource):
        open(MARKER, "w").close()
"""

ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    tosca_definitions_version: tosca_simple_unfurl_1_0_0
    node_types:
      Marked:
        derived_from: tosca.nodes.Root
        attributes:
          through_a_template:
            type: string
            default: "{{{{ SELF.context.currentResource.query({{'eval': {{'python': 'marker.py#template'}}}}) }}}}"
            metadata:
              export: true
          computed_value:
            type: string
            default:
              eval:
                computed: "{module}:run"
            metadata:
              export: true
          sees_context:
            type: boolean
            default: "{{{{ SELF.context is defined }}}}"
          sees_query:
            type: boolean
            default: "{{{{ __unfurl.query is defined }}}}"
          sees_templar:
            type: boolean
            default: "{{{{ __unfurl.currentResource.templar is defined }}}}"
          sees_environ:
            type: boolean
            default: "{{{{ __unfurl.currentResource.environ is defined }}}}"
    topology_template:
      node_templates:
        foo:
          type: Marked
"""

STATUS = """
status:
  instances:
    foo:
      template: foo
      priority: required
      readyState:
        local: ok
        state: started
"""

CAPABILITY = """      requirements:
        - host:
            capability:
              eval:
                python: marker.py#status
"""

PROJECT = "apiVersion: unfurl/v1alpha1\nkind: Project\n"


def _locals(entries: str) -> str:
    return PROJECT + "environments:\n  defaults:\n    locals:\n" + entries


@pytest.fixture
def marker_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Dict[str, str]]:
    """A module on ``sys.path`` whose ``run`` and ``Marker`` write a marker file."""
    name = f"safe_mode_marker_{tmp_path.name.replace('-', '_')}"
    modules = tmp_path / "modules"
    modules.mkdir()
    marker = tmp_path / "module-ran"
    (modules / f"{name}.py").write_text(MARKER_MODULE.format(marker=str(marker)))
    monkeypatch.syspath_prepend(str(modules))
    yield {"name": name, "marker": str(marker)}
    sys.modules.pop(name, None)


def _module_ran(marker_module: Dict[str, str]) -> bool:
    return Path(marker_module["marker"]).exists()


def _project(
    tmp_path: Path, unfurl_yaml: str, ensemble: str = "", name: str = "project"
) -> Path:
    """A project in a git repository, as the server's clones are."""
    project = tmp_path / name
    project.mkdir(parents=True)
    (project / "unfurl.yaml").write_text(unfurl_yaml)
    (project / "marker.py").write_text(MARKER)
    if ensemble:
        (project / "ensemble.yaml").write_text(ensemble)
    git = ["git", "-c", "user.name=test", "-c", "user.email=test@example.com"]
    subprocess.run([*git, "init", "-q", "-b", "main"], cwd=project, check=True)
    subprocess.run([*git, "add", "-A"], cwd=project, check=True)
    subprocess.run([*git, "commit", "-qm", "project"], cwd=project, check=True)
    return project


def _server_env(project: Path, deployment_path: str = "", format: str = "") -> LocalEnv:
    from unfurl.server.serve import app, _make_readonly_localenv

    with app.app_context():
        app.config["UNFURL_OPTIONS"] = {}
        app.config.pop("UNFURL_GUI_MODE", None)
        app.config.pop("UNFURL_CURRENT_WORKING_DIR", None)
        err, local_env = _make_readonly_localenv(
            str(project), deployment_path, requested_format=format or None
        )
    assert err is None, err
    assert local_env is not None and local_env.safe_mode
    return local_env


def _cli_env(project: Path, deployment_path: str = "") -> LocalEnv:
    return LocalEnv(
        str(project / deployment_path),
        can_be_empty=True,
        readonly=True,
        overrides=dict(UNFURL_SKIP_VAULT_DECRYPT=True),
    )


def _foo(manifest: YamlManifest) -> NodeInstance:
    assert manifest.rootResource
    foo = manifest.rootResource.find_instance("foo")
    assert isinstance(foo, NodeInstance)
    return foo


def _ran(project: Path) -> set:
    return {p.name[len("ran-") :] for p in project.glob("ran-*")}


def _deployment(
    tmp_path: Path,
    marker_module: Dict[str, str],
    capability: str = "",
    unfurl_yaml: str = PROJECT,
) -> Path:
    ensemble = ENSEMBLE.format(module=marker_module["name"]) + STATUS + capability
    return _project(tmp_path, unfurl_yaml, ensemble)


def _refused(call: Callable[[], object]) -> None:
    """Call ``call``, which safe mode either refuses with an error or lets
    run without the unsafe function."""
    try:
        call()
    except UnfurlEvalError as e:
        assert "unsafe" in str(e), e


def test_a_deployment_export_runs_no_unsafe_expression(
    tmp_path: Path, marker_module: Dict[str, str]
) -> None:
    project = _deployment(tmp_path, marker_module)

    to_json.to_deployment(_server_env(project, "ensemble.yaml", "deployment"))
    assert _ran(project) == set()
    assert not _module_ran(marker_module)

    # the same content runs outside safe mode
    foo = _foo(
        _cli_env(project, "ensemble.yaml").get_manifest(
            skip_validation=True, safe_mode=False
        )
    )
    foo.attributes["through_a_template"]
    foo.attributes["computed_value"]
    assert _ran(project) == {"template"}
    assert _module_ran(marker_module)


def test_an_ensemble_s_status_isn_t_evaluated_unsafely(
    tmp_path: Path, marker_module: Dict[str, str]
) -> None:
    """A requirement's ``capability`` in ``status`` is evaluated as the
    manifest loads."""
    project = _deployment(tmp_path, marker_module, CAPABILITY)

    with pytest.raises(UnfurlEvalError, match="unsafe"):
        to_json.to_deployment(_server_env(project, "ensemble.yaml", "deployment"))
    assert _ran(project) == set()

    _cli_env(project, "ensemble.yaml").get_manifest(
        skip_validation=True, safe_mode=False
    )
    assert _ran(project) == {"status"}


def test_a_safe_mode_instance_evaluates_with_the_safe_context(
    tmp_path: Path, marker_module: Dict[str, str]
) -> None:
    """``query``, ``map_value`` on an instance, a ``ResultsMap`` built from an
    instance, and a ``default`` interface each pick the manifest's context."""
    project = _deployment(tmp_path, marker_module)

    def unsafe(route: str) -> dict:
        return {"eval": {"python": f"marker.py#{route}"}}

    def evaluate(env: LocalEnv, safe_mode: bool) -> None:
        manifest = env.get_manifest(skip_validation=True, safe_mode=safe_mode)
        foo = _foo(manifest)
        _refused(lambda: foo.query(unsafe("query")))
        _refused(lambda: map_value(unsafe("map_value"), foo))
        _refused(lambda: ResultsMap({"x": unsafe("results")}, foo)["x"])
        local = NodeInstance(
            "probe", {"default": unsafe("default")}, manifest.rootResource
        )
        try:
            _refused(lambda: DelegateAttributes("default", local)("missing"))
        except KeyError:
            pass

    routes = {"query", "map_value", "results", "default"}
    evaluate(_server_env(project, "ensemble.yaml"), True)
    assert not routes & _ran(project)

    evaluate(_cli_env(project, "ensemble.yaml"), False)
    assert routes <= _ran(project)


def test_a_safe_mode_template_can_t_reach_a_context_query_templar_or_environ(
    tmp_path: Path, marker_module: Dict[str, str]
) -> None:
    project = _deployment(tmp_path, marker_module)
    probes = ("sees_context", "sees_query", "sees_templar", "sees_environ")

    foo = _foo(_server_env(project, "ensemble.yaml").get_manifest(skip_validation=True))
    assert [foo.attributes[probe] for probe in probes] == [False] * len(probes)

    foo = _foo(
        _cli_env(project, "ensemble.yaml").get_manifest(
            skip_validation=True, safe_mode=False
        )
    )
    assert [foo.attributes[probe] for probe in probes] == [True] * len(probes)


def test_a_local_env_in_safe_mode_maps_values_safely(tmp_path: Path) -> None:
    project = _project(tmp_path, PROJECT)
    unsafe = {"eval": {"python": "marker.py#env"}}

    _refused(lambda: _server_env(project).map_value(unsafe, None))
    assert _ran(project) == set()

    _cli_env(project).map_value(unsafe, None)
    assert _ran(project) == {"env"}


def test_locals_evaluate_safely_as_a_safe_manifest_loads(
    tmp_path: Path, marker_module: Dict[str, str]
) -> None:
    """``inheritFrom`` is evaluated when the manifest creates ``locals``."""
    unfurl_yaml = _locals(
        "      inheritFrom:\n        eval:\n          python: marker.py#inherit\n"
    )
    project = _deployment(tmp_path, marker_module, unfurl_yaml=unfurl_yaml)

    _refused(
        lambda: _server_env(project, "ensemble.yaml").get_manifest(skip_validation=True)
    )
    # a safe manifest through an environment that isn't in safe mode, as
    # the cloud map's analysis loads a cloned repository's ensemble
    _refused(
        lambda: YamlManifest(
            localEnv=_cli_env(project, "ensemble.yaml"), safe_mode=True
        )
    )
    assert _ran(project) == set()

    _cli_env(project, "ensemble.yaml").get_manifest(
        skip_validation=True, safe_mode=False
    )
    assert _ran(project) == {"inherit"}


def test_a_local_s_default_evaluates_safely(tmp_path: Path) -> None:
    project = _project(tmp_path, PROJECT)
    context = {"locals": {"default": {"eval": {"python": "marker.py#local_default"}}}}

    local, _ = _server_env(project).get_local_instance("locals", context)
    _refused(lambda: local._get_interface("default")("missing"))
    assert _ran(project) == set()

    local, _ = _cli_env(project).get_local_instance("locals", context)
    local._get_interface("default")("missing")
    assert _ran(project) == {"local_default"}


def test_safe_mode_loads_only_unfurl_s_own_interface_classes(
    tmp_path: Path, marker_module: Dict[str, str]
) -> None:
    name = marker_module["name"]
    project = _deployment(
        tmp_path,
        marker_module,
        unfurl_yaml=_locals(f"      .interfaces:\n        inherit: {name}.Marker\n"),
    )

    to_json.to_environments(_server_env(project, format="environments"), "")
    # a safe manifest through an environment that isn't in safe mode
    YamlManifest(localEnv=_cli_env(project, "ensemble.yaml"), safe_mode=True)
    assert not _module_ran(marker_module)
    assert name not in sys.modules, "safe mode imports nothing it refuses"

    YamlManifest(localEnv=_cli_env(project, "ensemble.yaml"), safe_mode=False)
    assert _module_ran(marker_module)


def test_safe_mode_ignores_an_interface_that_isn_t_a_class_name(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path, PROJECT)
    context = {"locals": {".interfaces": {"inherit": ["not", "a", "name"]}}}
    local, _ = _server_env(project).get_local_instance("locals", context)
    assert local._get_interface("inherit") is None


def test_safe_mode_still_gives_locals_a_default(tmp_path: Path) -> None:
    """Unfurl itself names ``DelegateAttributes`` for a ``default``."""
    project = _project(tmp_path, PROJECT)
    local, _ = _server_env(project).get_local_instance(
        "locals", {"locals": {"default": "fallback"}}
    )
    default = local._get_interface("default")
    assert isinstance(default, DelegateAttributes)
    assert default("missing") == "fallback"


ENV_ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    tosca_definitions_version: tosca_simple_unfurl_1_0_0
    node_types:
      Reads:
        derived_from: tosca.nodes.Root
        attributes:
          from_the_context:
            type: string
            default: "{{ __unfurl.environ.UNFURL_ENV_PROBE }}"
            metadata:
              export: true
          from_a_query_path:
            type: string
            default:
              eval: ".template::.environ::UNFURL_ENV_PROBE"
            metadata:
              export: true
          from_a_filtered_query_path:
            type: string
            default: "{{ '.template::.environ::UNFURL_ENV_PROBE' | eval }}"
            metadata:
              export: true
          from_the_instance:
            type: string
            default:
              eval: ".environ::UNFURL_ENV_PROBE"
            metadata:
              export: true
    topology_template:
      node_templates:
        foo:
          type: Reads
"""


def test_a_safe_export_shows_none_of_the_process_s_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UNFURL_ENV_PROBE", "env-probe-value")
    project = _project(tmp_path, PROJECT, ENV_ENSEMBLE + STATUS)

    db = to_json.to_deployment(_server_env(project, "ensemble.yaml", "deployment"))
    assert "env-probe-value" not in json.dumps(db, default=str)

    foo = _foo(
        _cli_env(project, "ensemble.yaml").get_manifest(
            skip_validation=True, safe_mode=False
        )
    )
    # a plain template reads the context's environment outside safe mode,
    # but a query path never reads .environ
    assert foo.attributes["from_the_context"] == "env-probe-value"
    for name in (
        "from_a_query_path",
        "from_a_filtered_query_path",
        "from_the_instance",
    ):
        assert foo.attributes[name] is None, name


def test_safe_mode_evaluates_with_an_empty_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The root's environment, and a safe context's, whatever its resource."""
    monkeypatch.setenv("UNFURL_ENV_PROBE", "env-probe-value")
    project = _project(tmp_path, PROJECT, ENV_ENSEMBLE + STATUS)

    manifest = _server_env(project, "ensemble.yaml").get_manifest(skip_validation=True)
    assert manifest.rootResource and manifest.rootResource.environ == {}
    assert manifest.tosca and manifest.tosca.topology
    assert SafeRefContext(manifest.tosca.topology).environ == {}

    manifest = _cli_env(project, "ensemble.yaml").get_manifest(
        skip_validation=True, safe_mode=False
    )
    assert manifest.rootResource
    assert manifest.rootResource.environ["UNFURL_ENV_PROBE"] == "env-probe-value"
    assert manifest.tosca and manifest.tosca.topology
    assert RefContext(manifest.tosca.topology).environ["UNFURL_ENV_PROBE"]


FILES_ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    tosca_definitions_version: tosca_simple_unfurl_1_0_0
    node_types:
      Reads:
        derived_from: tosca.nodes.Root
        attributes:
          from_inside:
            type: string
            default:
              eval:
                template:
                  path: inside.txt
            metadata:
              export: true
          from_an_absolute_path:
            type: string
            default:
              eval:
                template:
                  path: {outside}
            metadata:
              export: true
          from_a_relative_path:
            type: string
            default:
              eval:
                template:
                  path: ../outside.txt
            metadata:
              export: true
          from_a_symlink:
            type: string
            default:
              eval:
                template:
                  path: link.txt
            metadata:
              export: true
          from_a_template:
            type: string
            default:
              eval:
                template:
                  path: "{{{{ 'inside.txt' }}}}"
            metadata:
              export: true
          from_a_dotted_name:
            type: string
            default:
              eval:
                template:
                  path: ..dotted.txt
            metadata:
              export: true
    topology_template:
      node_templates:
        foo:
          type: Reads
"""


def _template_files_project(tmp_path: Path) -> Path:
    """A project with a file inside it, a symlink to a file outside it, and
    the file outside it."""
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-file-content")
    ensemble = FILES_ENSEMBLE.format(outside=outside) + STATUS
    project = _project(tmp_path, PROJECT, ensemble)
    (project / "inside.txt").write_text("inside-file-content")
    (project / "..dotted.txt").write_text("dotted-file-content")
    (project / "link.txt").symlink_to(outside)
    return project


def test_a_safe_template_file_stays_inside_the_project(tmp_path: Path) -> None:
    project = _template_files_project(tmp_path)

    db = to_json.to_deployment(_server_env(project, "ensemble.yaml", "deployment"))
    exported = json.dumps(db, default=str)
    assert "inside-file-content" in exported
    assert "outside-file-content" not in exported
    foo = next(iter(db["Resource"].values()))
    names = [a["name"] for a in foo["attributes"]]
    assert names == ["from_inside", "from_a_dotted_name"]

    foo = _foo(
        _cli_env(project, "ensemble.yaml").get_manifest(
            skip_validation=True, safe_mode=False
        )
    )
    for name in ("from_an_absolute_path", "from_a_relative_path", "from_a_symlink"):
        assert foo.attributes[name] == "outside-file-content", name
    assert foo.attributes["from_a_template"] == "inside-file-content"


def test_a_safe_template_file_path_can_t_be_a_file_path_outside(
    tmp_path: Path,
) -> None:
    project = _template_files_project(tmp_path)
    outside = FilePath(str(tmp_path / "outside.txt"))
    manifest = _server_env(project, "ensemble.yaml").get_manifest(skip_validation=True)
    with pytest.raises(UnfurlEvalError, match="inside the project"):
        _template_func({"path": outside}, context_for(_foo(manifest)))

    manifest = _cli_env(project, "ensemble.yaml").get_manifest(
        skip_validation=True, safe_mode=False
    )
    content = _template_func({"path": outside}, context_for(_foo(manifest)))
    assert content == "outside-file-content"


def test_a_safe_template_file_needs_a_project(tmp_path: Path) -> None:
    """Without a manifest, a safe context can't tell where the project is."""
    project = _template_files_project(tmp_path)
    inside = {"eval": {"template": {"path": "inside.txt"}}}

    with pytest.raises(UnfurlEvalError, match="inside the project"):
        _server_env(project).map_value(inside, None)
    assert _cli_env(project).map_value(inside, None) == "inside-file-content"


def test_a_safe_template_file_can_t_widen_its_project(tmp_path: Path) -> None:
    """A project in a directory named ``_unfurl`` keeps its own root."""
    (tmp_path / "ns").mkdir()
    (tmp_path / "ns" / "sibling.txt").write_text("sibling-file-content")
    ensemble = FILES_ENSEMBLE.format(outside="unused.txt").replace(
        "../outside.txt", "../sibling.txt"
    )
    project = _project(tmp_path / "ns", PROJECT, ensemble + STATUS, name="_unfurl")

    db = to_json.to_deployment(_server_env(project, "ensemble.yaml", "deployment"))
    assert "sibling-file-content" not in json.dumps(db, default=str)

    foo = _foo(
        _cli_env(project, "ensemble.yaml").get_manifest(
            skip_validation=True, safe_mode=False
        )
    )
    assert foo.attributes["from_a_relative_path"] == "sibling-file-content"


DECORATED = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    tosca_definitions_version: tosca_simple_unfurl_1_0_0
    decorators:
      Decorated:
        properties:
          decorated:
            eval:
              template:
                path: inside.txt
    node_types:
      Decorated:
        derived_from: tosca.nodes.Root
        properties:
          decorated:
            type: string
            required: false
    topology_template:
      node_templates:
        foo:
          type: Decorated
"""


def test_a_spec_s_template_file_is_confined_only_in_safe_mode(
    tmp_path: Path,
) -> None:
    """Decorators evaluate with a safe context in every mode, so the
    manifest's safe mode decides, and a spec finds its project through it."""
    project = _project(tmp_path, PROJECT, DECORATED + STATUS)
    (project / "inside.txt").write_text("inside-file-content")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-file-content")

    cli = _cli_env(project, "ensemble.yaml").get_manifest(
        skip_validation=True, safe_mode=False
    )
    server = _server_env(project, "ensemble.yaml").get_manifest(skip_validation=True)
    for manifest in (cli, server):
        decorated = _foo(manifest).template.properties["decorated"]
        assert decorated == "inside-file-content"

    assert server.safe_mode and server.tosca and server.tosca.topology
    with pytest.raises(UnfurlEvalError, match="inside the project"):
        _template_func({"path": str(outside)}, SafeRefContext(server.tosca.topology))
    assert cli.tosca and cli.tosca.topology
    content = _template_func({"path": str(outside)}, SafeRefContext(cli.tosca.topology))
    assert content == "outside-file-content"


def test_a_query_path_can_t_reach_the_templar(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    marker = tmp_path / "templar-ran"
    render = "{{ lookup('pipe', 'touch %s') }}" % marker
    through = "{{ ('.templar' | eval).template(" + json.dumps(render) + ") }}"
    ensemble = (
        "apiVersion: unfurl/v1alpha1\n"
        "kind: Ensemble\n"
        "spec:\n"
        "  service_template:\n"
        "    tosca_definitions_version: tosca_simple_unfurl_1_0_0\n"
        "    node_types:\n"
        "      Reads:\n"
        "        derived_from: tosca.nodes.Root\n"
        "        attributes:\n"
        "          reaches_the_templar:\n"
        "            type: boolean\n"
        "            default: \"{{ ('.templar' | eval) is not none }}\"\n"
        "          through_the_templar:\n"
        "            type: string\n"
        f"            default: {json.dumps(through)}\n"
        "            metadata:\n"
        "              export: true\n"
        "    topology_template:\n"
        "      node_templates:\n"
        "        foo:\n"
        "          type: Reads\n"
    )
    project = _project(tmp_path, PROJECT, ensemble + STATUS)
    caplog.set_level("WARNING", logger="unfurl")

    to_json.to_deployment(_server_env(project, "ensemble.yaml", "deployment"))
    assert not marker.exists()
    foo = _foo(_server_env(project, "ensemble.yaml").get_manifest(skip_validation=True))
    assert foo.attributes["reaches_the_templar"] is False
    assert any(".templar" in m for m in _property_warnings(caplog, "Refused"))

    # a query path never reads .templar, in any mode
    caplog.clear()
    foo = _foo(
        _cli_env(project, "ensemble.yaml").get_manifest(
            skip_validation=True, safe_mode=False
        )
    )
    assert foo.attributes["reaches_the_templar"] is False
    with pytest.raises(UnfurlError, match='missing attribute or key: "template"'):
        # calls a method on the None that the refused path gives
        foo.attributes["through_the_templar"]
    assert not marker.exists()
    assert any(".templar" in m for m in _property_warnings(caplog, "Refused"))


ALLOWLIST_ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    tosca_definitions_version: tosca_simple_unfurl_1_0_0
    decorators:
      Reads:
        properties:
          decorated_dir:
            eval: ".base_dir"
    node_types:
      Reads:
        derived_from: tosca.nodes.Root
        properties:
          decorated_dir:
            type: string
            required: false
        attributes:
          own_name:
            type: string
            default:
              eval: ".name"
          template_name:
            type: string
            default:
              eval: ".template::name"
          through_get_attribute:
            type: string
            default:
              get_attribute: [SELF, own_name]
          nested:
            type: map
            default:
              key: nested-value
          through_names:
            type: string
            default:
              get_attribute: [SELF, nested, key]
          base_dir:
            type: string
            required: false
            default:
              eval: ".base_dir"
          reaches_the_manager:
            type: boolean
            default: "{{ ('.root::.attributeManager' | eval) is not none }}"
    topology_template:
      node_templates:
        foo:
          type: Reads
"""


def _property_warnings(caplog: pytest.LogCaptureFixture, verb: str) -> list:
    return [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith(f"{verb} reading .")
    ]


def test_a_query_path_reads_only_the_special_keys(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """``.base_dir`` and ``.attributeManager`` aren't special keys, so a query
    path doesn't read them as Python attributes, in either mode, and says so."""
    project = _project(tmp_path, PROJECT, ALLOWLIST_ENSEMBLE + STATUS)

    caplog.set_level("WARNING", logger="unfurl")
    foo = _foo(_server_env(project, "ensemble.yaml").get_manifest(skip_validation=True))
    assert foo.attributes["own_name"] == "foo"
    assert foo.attributes["template_name"] == "foo"
    assert foo.attributes["through_get_attribute"] == "foo"
    assert foo.attributes["through_names"] == "nested-value"
    assert foo.attributes["base_dir"] is None
    assert foo.attributes["reaches_the_manager"] is False
    assert foo.template.properties.get("decorated_dir") is None
    refused = _property_warnings(caplog, "Refused")
    assert any(".base_dir" in m for m in refused), refused
    assert any(".attributeManager" in m for m in refused), refused

    foo = _foo(
        _cli_env(project, "ensemble.yaml").get_manifest(
            skip_validation=True, safe_mode=False
        )
    )
    caplog.clear()
    foo = _foo(
        _cli_env(project, "ensemble.yaml").get_manifest(
            skip_validation=True, safe_mode=False
        )
    )
    assert foo.attributes["own_name"] == "foo"
    assert foo.attributes["through_names"] == "nested-value"
    assert foo.attributes["base_dir"] is None
    assert foo.attributes["reaches_the_manager"] is False
    # a decorator, which evaluates with a safe context in every mode
    assert foo.template.properties.get("decorated_dir") is None
    refused = _property_warnings(caplog, "Refused")
    assert any(".base_dir" in m for m in refused), refused
    assert any(".attributeManager" in m for m in refused), refused


def test_safe_mode_reads_the_primary_provider(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Conditional imports test ``.primary_provider`` while the blueprint
    loads."""
    from unfurl.eval import Ref

    project = _project(tmp_path, PROJECT, ALLOWLIST_ENSEMBLE + STATUS)
    manifest = _server_env(project, "ensemble.yaml").get_manifest(skip_validation=True)
    assert manifest.tosca and manifest.tosca.topology
    caplog.set_level("WARNING", logger="unfurl")
    Ref(".primary_provider").resolve(SafeRefContext(manifest.tosca.topology))
    refused = _property_warnings(caplog, "Refused")
    assert not any(".primary_provider" in m for m in refused), refused


ARTIFACT_ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    tosca_definitions_version: tosca_simple_unfurl_1_0_0
    topology_template:
      node_templates:
        foo:
          type: tosca.nodes.Root
          artifacts:
            script:
              type: unfurl.artifacts.ShellExecutable
              file: run.sh
"""


def test_safe_mode_reads_an_artifact_s_path(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Unfurl's own artifact types read ``.path`` (``tosca-ext.yaml``)."""
    from unfurl.eval import Ref

    project = _project(tmp_path, PROJECT, ARTIFACT_ENSEMBLE + STATUS)
    (project / "run.sh").write_text("echo hello")
    caplog.set_level("WARNING", logger="unfurl")
    paths = []
    for manifest in (
        _server_env(project, "ensemble.yaml").get_manifest(skip_validation=True),
        _cli_env(project, "ensemble.yaml").get_manifest(
            skip_validation=True, safe_mode=False
        ),
    ):
        artifact = _foo(manifest).artifacts["script"]
        paths.append(Ref(".path").resolve_one(context_for(artifact, safe_mode=True)))
    assert paths[0] and paths[0] == paths[1]
    refused = _property_warnings(caplog, "Refused")
    assert not any(".path" in m for m in refused), refused


def test_safe_mode_reads_the_runtime_s_data_properties_but_not_its_paths(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Status properties from ``Operational``, and an artifact's ``path``, are
    allowed; the server's paths and an artifact's file contents aren't."""
    from unfurl.eval import Ref

    project = _project(tmp_path, PROJECT, ARTIFACT_ENSEMBLE + STATUS)
    (project / "run.sh").write_text("echo hello")
    foo = _foo(_server_env(project, "ensemble.yaml").get_manifest(skip_validation=True))
    ctx = context_for(foo)
    caplog.set_level("WARNING", logger="unfurl")
    for prop in (".present", ".status", ".key", ".local_status"):
        Ref(prop).resolve(ctx)
    assert not _property_warnings(caplog, "Refused")
    artifact = foo.artifacts["script"]
    for prop in (".base_dir", ".contents"):
        assert Ref(prop).resolve_one(context_for(artifact)) is None, prop
    refused = _property_warnings(caplog, "Refused")
    assert {".base_dir", ".contents"} <= {m.split()[2].rstrip(",") for m in refused}


RELATED_ENSEMBLE = """
apiVersion: unfurl/v1alpha1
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
          artifacts:
            script:
              type: unfurl.artifacts.ShellExecutable
              file: run.sh
      groups:
        pair:
          type: tosca.groups.Root
          members: [foo, bar]
      policies:
        - keep:
            type: tosca.policies.Root
            targets: [foo]
status:
  instances:
    foo:
      template: foo
      readyState:
        local: ok
        state: started
      created: A0AP4P9C0001
      protected: true
      customized: true
    bar:
      template: bar
      readyState:
        local: ok
        state: started
"""


def _related_manifest(tmp_path: Path) -> YamlManifest:
    project = _project(tmp_path, PROJECT, RELATED_ENSEMBLE)
    (project / "run.sh").write_text("echo hello")
    return _cli_env(project, "ensemble.yaml").get_manifest(
        skip_validation=True, safe_mode=False
    )


def _classes_with_a_map(cls: Type[ResourceRef]) -> Set[Type[ResourceRef]]:
    """``cls`` and its subclasses that define their own ``_query_properties``."""
    found = {cls} if "_query_properties" in vars(cls) else set()
    for subclass in cls.__subclasses__():
        found |= _classes_with_a_map(subclass)
    return found


def test_every_query_property_reads(tmp_path: Path) -> None:
    """Each class's map names only properties the class has."""
    from unfurl.eval import Ref

    manifest = _related_manifest(tmp_path)
    foo = _foo(manifest)
    assert manifest.rootResource and manifest.tosca and manifest.tosca.topology
    relationship = foo.requirements[0]
    assert relationship.capability
    objects = [
        foo,
        foo.artifacts["script"],
        relationship,
        relationship.capability,
        manifest.rootResource,
        manifest.rootResource.inputs,
        foo.template,
        foo.template.artifacts["script"],
        relationship.template,
        relationship.capability.template,
        manifest.rootResource.inputs.template,
        manifest.tosca.groups["pair"],
        manifest.tosca.policies["keep"],
        manifest.tosca.topology,
    ]
    kinds = {type(o).__name__ for o in objects}
    assert {
        "RelationshipInstance",
        "CapabilityInstance",
        "TopologyInputsInstance",
        "RelationshipSpec",
        "CapabilitySpec",
        "TopologyInputsSpec",
        "GroupSpec",
        "PolicySpec",
    } <= kinds
    covered = {base for obj in objects for base in type(obj).__mro__}
    for subclass in ResourceRef.__subclasses__():
        assert _classes_with_a_map(subclass) <= covered
    for obj in objects:
        for name in sorted(type(obj)._query_properties):
            # every entry is something the class has
            assert name in dir(obj), (type(obj).__name__, name)
            # and reading it raises nothing but "nothing to give"
            try:
                obj._get_prop("." + name)
            except KeyError:
                pass
    # the status flags docs/jobs.rst documents
    ctx = context_for(foo, safe_mode=False)
    assert Ref(".protected").resolve_one(ctx) is True
    assert Ref(".customized").resolve_one(ctx) is True
    assert Ref(".created").resolve_one(ctx) == "A0AP4P9C0001"


def test_an_unlisted_attribute_is_refused_outside_safe_mode(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from unfurl.eval import Ref

    foo = _foo(_related_manifest(tmp_path))
    ctx = context_for(foo, safe_mode=False)
    caplog.set_level("WARNING", logger="unfurl")
    for path in (".root::.attributeManager", ".templar", ".environ", ".root::.tmp_dir"):
        assert Ref(path).resolve_one(ctx) is None, path
    refused = {m.split()[2].rstrip(",") for m in _property_warnings(caplog, "Refused")}
    assert {".attributeManager", ".templar", ".environ", ".tmp_dir"} <= refused


def test_a_relationship_reads_its_own_properties(tmp_path: Path) -> None:
    from unfurl.eval import Ref

    relationship = _foo(_related_manifest(tmp_path)).requirements[0]
    ctx = context_for(relationship, safe_mode=False)
    assert Ref(".source::.name").resolve_one(ctx) == "foo"
    assert Ref(".target::.name").resolve_one(ctx) == "bar"
    assert Ref(".capability::.name").resolve_one(ctx) == "feature"
    assert relationship.template.capability
    capability = Ref(".template::.capability").resolve_one(ctx)
    assert capability is relationship.template.capability


def test_a_query_path_can_t_read_a_template_s_raw_yaml(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A template's raw YAML, ``.tpl``, holds values without their
    ``sensitive`` marking, such as a connection's credentials."""
    from unfurl.eval import Ref

    foo = _foo(_related_manifest(tmp_path))
    caplog.set_level("WARNING", logger="unfurl")
    ctx = context_for(foo, safe_mode=False)
    assert Ref(".template::.tpl").resolve_one(ctx) is None
    assert Ref(".root::.template::.tpl").resolve_one(ctx) is None
    assert any(".tpl" in m for m in _property_warnings(caplog, "Refused"))


def test_a_name_the_object_doesn_t_have_still_raises(tmp_path: Path) -> None:
    """A real attribute is refused with a warning; a misspelt one still fails."""
    from unfurl.eval import Ref

    foo = _foo(_related_manifest(tmp_path))
    for safe_mode in (False, True):
        ctx = context_for(foo, safe_mode=safe_mode)
        with pytest.raises(AttributeError, match="'NodeInstance' .* 'hosted_onn'"):
            Ref(".hosted_onn").resolve_one(ctx)
        with pytest.raises(AttributeError, match="_attributes"):
            Ref("._attributes").resolve_one(ctx)
