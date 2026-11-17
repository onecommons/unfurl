"""In safe mode, a project's expressions and templates run only safe functions.

Each test loads a project the way the server does (``_make_readonly_localenv``)
and checks that an expression needing an unsafe function doesn't run: the
project's ``marker.py``, or a marker module, writes a file when it does. Each
test also loads the same project outside safe mode and checks that the file
appears, so it can't pass because the route stopped working.
"""

import subprocess
import sys
from pathlib import Path
from typing import Callable, Dict, Iterator

import pytest

from unfurl import to_json
from unfurl.eval import UnfurlEvalError, map_value
from unfurl.localenv import LocalEnv
from unfurl.result import ResultsMap
from unfurl.runtime import NodeInstance
from unfurl.support import DelegateAttributes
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


def _project(tmp_path: Path, unfurl_yaml: str, ensemble: str = "") -> Path:
    """A project in a git repository, as the server's clones are."""
    project = tmp_path / "project"
    project.mkdir()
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


def test_a_safe_mode_template_can_t_reach_a_context_query_or_templar(
    tmp_path: Path, marker_module: Dict[str, str]
) -> None:
    project = _deployment(tmp_path, marker_module)
    probes = ("sees_context", "sees_query", "sees_templar")

    foo = _foo(_server_env(project, "ensemble.yaml").get_manifest(skip_validation=True))
    assert [foo.attributes[probe] for probe in probes] == [False, False, False]

    foo = _foo(
        _cli_env(project, "ensemble.yaml").get_manifest(
            skip_validation=True, safe_mode=False
        )
    )
    assert [foo.attributes[probe] for probe in probes] == [True, True, True]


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
