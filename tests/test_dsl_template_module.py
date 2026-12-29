"""A task renders from the cached conversion of the Python file that defined its template.

Each ``unfurl deploy`` runs in its own process: in-process, the first run's conversion
leaves the template's module, its types and its eval functions loaded for the next.
"""

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

import pytest
from click.testing import CliRunner

import unfurl
from unfurl.testing import init_project

EVAL_PLUGIN = """\
from unfurl.eval import set_eval_func

set_eval_func("greeting", lambda args, ctx: "hello")
"""

TYPES_PY = """\
from typing import Dict
import tosca
from unfurl.configurators.shell import ShellConfigurator


class UsesSelf(tosca.nodes.Root):
    host: str = "default-host"

    def configure(self, **kw):
        return ShellConfigurator(command="echo self {{ Self.host }}")


class UsesPlugin(tosca.nodes.Root):
    def configure(self, **kw):
        return ShellConfigurator(command="echo plugin {{ __unfurl.greeting() }}")


class UsesMethod(tosca.nodes.Root):
    shell: Dict[str, str]

    def configure(self, **kw):
        # converting can't expand a property with **, so this runs when the task renders
        return ShellConfigurator(**self.shell)
"""

# the plugin is imported as unfurl.configurators.k8s registers kubectl
TEMPLATES_PY = """\
import dsl_template_module_plugin
{import_types}

uses_self = UsesSelf("uses_self", host="ensemble-host")
uses_plugin = UsesPlugin("uses_plugin")
uses_method = UsesMethod("uses_method", shell={{"command": "echo method ran"}})
"""

ENSEMBLE_YAML = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
{blueprint}spec:
  service_template:
    +?include: {include}
"""

BLUEPRINT = """\
+include-blueprint:
  file: ensemble-template.yaml
  repository: spec
"""

OUTER_TEMPLATES_YAML = """\
apiVersion: unfurl/v1.0.0
spec:
  service_template:
    imports:
      - file: tasktypes.py
    topology_template:
      node_templates:
        uses_self:
          type: UsesSelf
          properties:
            host: outer-host
        uses_plugin:
          type: UsesPlugin
        uses_method:
          type: UsesMethod
          properties:
            shell:
              command: echo outer
"""

OUTER_TEMPLATES_PY = """\
from tosca_repositories.spec.tasktypes import UsesSelf, UsesPlugin, UsesMethod

uses_self = UsesSelf("uses_self", host="outer-host")
uses_plugin = UsesPlugin("uses_plugin")
uses_method = UsesMethod("uses_method", shell={"command": "echo outer"})
"""

OUTER_BLUEPRINT_YAML = """\
apiVersion: unfurl/v1.0.0
spec:
  service_template:
    +?include: service_template.py
"""


def _write(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents)


def _make_project(root: Path, layout: str) -> Path:
    """Write a project whose ensemble's templates are defined in Python, returning the ensemble's path."""
    if layout.startswith("outer"):
        # the outer project's blueprint defines the templates and the nested ensemble's
        # ensemble.py sets their fields
        _write(root / "tasktypes.py", TYPES_PY)
        if layout == "outer-yaml":
            _write(root / "ensemble-template.yaml", OUTER_TEMPLATES_YAML)
        else:
            _write(root / "service_template.py", OUTER_TEMPLATES_PY)
            _write(root / "ensemble-template.yaml", OUTER_BLUEPRINT_YAML)
        ensemble_dir = root / "staging"
        _write(ensemble_dir / "unfurl.yaml", "apiVersion: unfurl/v1.0.0\nkind: Project\n")
        _write(
            ensemble_dir / "ensemble.py",
            TEMPLATES_PY.format(
                import_types="from tosca_repositories.spec.tasktypes import UsesSelf, UsesPlugin, UsesMethod"
            ),
        )
        _write(
            ensemble_dir / "ensemble.yaml",
            ENSEMBLE_YAML.format(blueprint=BLUEPRINT, include="ensemble.py"),
        )
    elif layout == "nested":
        # the ensemble's folder is a project of its own inside the outer project
        ensemble_dir = root / "staging"
        _write(ensemble_dir / "unfurl.yaml", "apiVersion: unfurl/v1.0.0\nkind: Project\n")
        _write(ensemble_dir / "tasktypes.py", TYPES_PY)
        _write(
            ensemble_dir / "ensemble.py",
            TEMPLATES_PY.format(import_types="from .tasktypes import UsesSelf, UsesPlugin, UsesMethod"),
        )
        _write(ensemble_dir / "ensemble.yaml", ENSEMBLE_YAML.format(blueprint="", include="ensemble.py"))
    elif layout == "ensemble":
        # the types come from a repository
        ensemble_dir = root / "ensemble"
        _write(root / "tasktypes.py", TYPES_PY)
        _write(
            ensemble_dir / "ensemble.py",
            TEMPLATES_PY.format(
                import_types="from tosca_repositories.spec.tasktypes import UsesSelf, UsesPlugin, UsesMethod"
            ),
        )
        _write(
            ensemble_dir / "ensemble.yaml",
            ENSEMBLE_YAML.format(blueprint=BLUEPRINT, include="ensemble.py"),
        )
    else:
        # the blueprint's service_template.py, named relative to the project's root
        assert layout == "blueprint"
        ensemble_dir = root / "ensemble"
        _write(
            root / "service_template.py",
            TYPES_PY + TEMPLATES_PY.format(import_types=""),
        )
        _write(
            ensemble_dir / "ensemble.yaml",
            ENSEMBLE_YAML.format(blueprint=BLUEPRINT, include="ensemble.py"),
        )
    return ensemble_dir / "ensemble.yaml"


def _deploy(root: Path, env: Dict[str, str], ensemble: Path, instances: List[str]) -> str:
    args = [sys.executable, "-m", "unfurl", "--home", "", "deploy", str(ensemble)]
    for instance in instances:
        args += ["--instance", instance]
    result = subprocess.run(
        args + ["--force", "--approve"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return result.stdout + result.stderr


@pytest.mark.parametrize("use_cache", ["", "noload", "noload,nosave"])
@pytest.mark.parametrize(
    "layout", ["nested", "ensemble", "blueprint", "outer-yaml", "outer-python"]
)
def test_a_task_renders_from_its_templates_cached_conversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str, use_cache: str
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    init_project(CliRunner(), env=dict(UNFURL_HOME=""))
    plugins = tmp_path / "plugins"
    _write(plugins / "dsl_template_module_plugin.py", EVAL_PLUGIN)
    ensemble = _make_project(root, layout)

    env = dict(os.environ)
    source_root = os.path.dirname(os.path.dirname(os.path.abspath(unfurl.__file__)))
    env["PYTHONPATH"] = os.pathsep.join([source_root, str(plugins)])
    env.update(
        UNFURL_HOME="",
        UNFURL_SKIP_UPSTREAM_CHECK="1",
        UNFURL_USE_CACHE=use_cache,
        UNFURL_LOGGING="verbose",
        COLUMNS="500",
    )

    # converts the Python and saves the conversions
    output = _deploy(root, env, ensemble, ["uses_self", "uses_plugin", "uses_method"])
    assert "self ensemble-host" in output, output
    assert "plugin hello" in output, output
    assert "method ran" in output, output
    assert (ensemble.parent / "__pycache__" / "ensemble.yaml").exists() or (
        root / "__pycache__" / "service_template.yaml"
    ).exists()

    # each operation renders from the saved conversion, with nothing else imported first
    uses_self = _deploy(root, env, ensemble, ["uses_self"])
    uses_plugin = _deploy(root, env, ensemble, ["uses_plugin"])
    uses_method = _deploy(root, env, ensemble, ["uses_method"])
    assert "self ensemble-host" in uses_self, uses_self
    assert "plugin hello" in uses_plugin, uses_plugin
    assert "method ran" in uses_method, uses_method
    later_runs = uses_self + uses_plugin + uses_method
    assert "Can't load the TOSCA templates" not in later_runs
    assert ("Loaded manifest from cache" in later_runs) == (not use_cache)


IMPORTS_GENERATED_YAML = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    repositories:
      library:
        url: file:%s
    imports:
      - file: %s
        repository: library
    topology_template:
      node_templates:
        uses_method:
          type: UsesMethod
          properties:
            shell: {command: echo method ran}
"""


def test_a_task_renders_when_the_generated_yaml_is_imported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An import can name the YAML generated beside a Python file, in a folder that isn't a git repository."""
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    init_project(CliRunner(), env=dict(UNFURL_HOME=""))
    library = root / "library"
    _write(library / "tasktypes.py", TYPES_PY)
    ensemble = root / "ensemble" / "ensemble.yaml"

    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.abspath(unfurl.__file__)))
    env.update(UNFURL_HOME="", UNFURL_SKIP_UPSTREAM_CHECK="1", COLUMNS="500")
    # converting the Python file saves the YAML it generated
    _write(ensemble, IMPORTS_GENERATED_YAML % (library, "tasktypes.py"))
    output = _deploy(root, env, ensemble, ["uses_method"])
    assert "method ran" in output, output
    generated = (library / "__pycache__" / "tasktypes.yaml").read_text()
    assert " as service_template.tasktypes " in generated.splitlines()[0]
    _write(library / "tasktypes.yaml", generated)

    _write(ensemble, IMPORTS_GENERATED_YAML % (library, "tasktypes.yaml"))
    for _ in range(2):
        output = _deploy(root, env, ensemble, ["uses_method"])
        assert "method ran" in output, output
    assert (library / "tasktypes.yaml").read_text() == generated  # it wasn't converted again


def test_template_module_root(tmp_path: Path) -> None:
    from unfurl.dsl import _template_module_root

    _write(tmp_path / "sub" / "types.py", "")
    _write(tmp_path / "ensemble.py", "")
    # an included file's folder is below the folder its module is named relative to
    assert _template_module_root("service_template.sub.types", str(tmp_path / "sub")) == str(tmp_path)
    assert _template_module_root("service_template.ensemble", str(tmp_path)) == str(tmp_path)
    # the name doesn't match the folder, or no file is there
    assert _template_module_root("service_template.other.types", str(tmp_path / "sub")) is None
    assert _template_module_root("service_template.missing", str(tmp_path)) is None
    assert _template_module_root("tosca_repositories.spec.ensemble", str(tmp_path)) is None
    assert _template_module_root("service_template.ensemble", "https://example.com/x") is None


@pytest.mark.parametrize(
    "module_name, reason",
    [
        ("service_template.no_such_module", "No module named 'service_template.no_such_module'"),
        ("service_template.a_folder", "it resolved to a directory, not a file"),
    ],
)
def test_find_template_warns_when_the_templates_module_cant_load(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, module_name: str, reason: str
) -> None:
    import tosca.loader
    from unfurl.dsl import find_template
    from unfurl.spec import ToscaSpec

    (tmp_path / "a_folder").mkdir()
    tpl = dict(
        tosca_definitions_version="tosca_simple_unfurl_1_0_0",
        topology_template=dict(
            node_templates=dict(
                node=dict(type="tosca.nodes.Root", metadata=dict(module=module_name))
            )
        ),
    )
    spec = ToscaSpec(tpl, path=str(tmp_path / "ensemble.yaml"))
    template = spec.topology.node_templates["node"]
    with tosca.loader.preserve_modules(), tosca.loader.using_resolver(None, str(tmp_path)):
        with caplog.at_level("WARNING", logger="unfurl"):
            assert find_template(template) is None
    warnings = [r.getMessage() for r in caplog.records if "Can't load the TOSCA" in r.getMessage()]
    assert len(warnings) == 1, warnings
    assert module_name in warnings[0] and reason in warnings[0], warnings[0]


def test_an_import_outside_a_job_uses_its_templates_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The template's module imports from a repository that only its manifest's resolver can find."""
    import tosca.loader
    from unfurl.dsl import find_template
    from unfurl.localenv import LocalEnv

    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("UNFURL_HOME", "")
    init_project(CliRunner(), env=dict(UNFURL_HOME=""))
    plugins = tmp_path / "plugins"
    _write(plugins / "dsl_template_module_plugin.py", EVAL_PLUGIN)
    monkeypatch.syspath_prepend(str(plugins))
    ensemble = _make_project(root, "ensemble")
    with tosca.loader.preserve_modules():
        manifest = LocalEnv(str(ensemble)).get_manifest()
        assert manifest.tosca and manifest.tosca.topology
        template = manifest.tosca.topology.node_templates["uses_self"]
        module_name = template.metadata.get("module")
        assert module_name
        tosca.loader._clear_private_modules()
        monkeypatch.setattr(tosca.global_state, "_all_templates", {})
        monkeypatch.chdir(tmp_path)
        assert tosca.loader.current_resolver() is None
        with caplog.at_level("WARNING", logger="unfurl"):
            find_template(template)
        assert "Can't load the TOSCA templates" not in caplog.text
        assert hasattr(sys.modules.get(module_name), "uses_self")


RECORDER_PY = """\
import tosca


class Recorder(tosca.nodes.Root):
    recorded: str = tosca.Attribute()

    def configure(self, **kw):
        return Recorder.record

    def record(self, task) -> bool:
        from tosca_repositories.lib import helper

        self.recorded = helper.VALUE
        return True


recorder = Recorder("recorder")
"""

RECORDER_ENSEMBLE_YAML = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    repositories:
      lib:
        url: {url}
    +?include: ensemble.py
"""


def test_a_jobs_operation_imports_with_the_jobs_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operation imports a repository that no conversion imported, which only the job's resolver can find."""
    import git
    import tosca.loader
    from unfurl.job import JobOptions, Runner
    from unfurl.localenv import LocalEnv

    lib = tmp_path / "lib"
    _write(lib / "helper.py", 'VALUE = "from the library"\n')
    repo = git.Repo.init(lib)
    repo.index.add(["helper.py"])
    repo.index.commit("library")
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("UNFURL_HOME", "")
    init_project(CliRunner(), env=dict(UNFURL_HOME=""))
    ensemble = root / "ensemble" / "ensemble.yaml"
    _write(ensemble.parent / "ensemble.py", RECORDER_PY)
    _write(ensemble, RECORDER_ENSEMBLE_YAML.format(url=lib.as_uri()))
    with tosca.loader.preserve_modules():
        manifest = LocalEnv(str(ensemble)).get_manifest()
        assert "tosca_repositories.lib" not in sys.modules
        job = Runner(manifest).run(JobOptions(skip_save=True, instance="recorder"))
        assert job
        recorder = manifest.rootResource.find_instance("recorder")
        assert recorder and recorder.attributes.get("recorded") == "from the library", job.summary()


ARTIFACT_TYPES_PY = """\
import tosca
import unfurl


class RecordingArtifact(unfurl.artifacts.HasConfigurator):
    className: str = "service_template.recorder:Recorder.record:run"

    def execute(self) -> None:
        self.set_inputs(note="executed")


class UsesArtifact(tosca.nodes.Root):
    recorded: str = tosca.Attribute()

    def configure(self, **kw):
        return RecordingArtifact("recording").execute()
"""

RECORDER_MODULE_PY = """\
from tosca_repositories.spec.tasktypes import UsesArtifact


class Recorder(UsesArtifact):
    def record(self, task) -> bool:
        self.recorded = "recorded"
        return True
"""

ARTIFACT_ENSEMBLE_YAML = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
+include-blueprint:
  file: ensemble-template.yaml
  repository: spec
spec:
  service_template:
    imports:
      - file: recorder.py
    +?include: ensemble.py
"""


def test_an_artifacts_configurator_imports_from_where_it_was_converted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The artifact's className names a module of the nested project, which the job's base dir doesn't contain."""
    import tosca.loader
    from unfurl.job import JobOptions, Runner
    from unfurl.localenv import LocalEnv

    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("UNFURL_HOME", "")
    init_project(CliRunner(), env=dict(UNFURL_HOME=""))
    _write(root / "tasktypes.py", ARTIFACT_TYPES_PY)
    staging = root / "staging"
    _write(staging / "unfurl.yaml", "apiVersion: unfurl/v1.0.0\nkind: Project\n")
    _write(staging / "recorder.py", RECORDER_MODULE_PY)
    _write(
        staging / "ensemble.py",
        "from tosca_repositories.spec.tasktypes import UsesArtifact\n\nnode = UsesArtifact('node')\n",
    )
    _write(staging / "ensemble.yaml", ARTIFACT_ENSEMBLE_YAML)
    with tosca.loader.preserve_modules():
        manifest = LocalEnv(str(staging / "ensemble.yaml")).get_manifest()
        assert manifest.project_base_path != str(staging)
        assert manifest.module_roots.get("service_template.recorder") == str(staging)
        job = Runner(manifest).run(JobOptions(skip_save=True, instance="node"))
        assert job
        node = manifest.rootResource.find_instance("node")
        assert node and node.attributes.get("recorded") == "recorded", job.summary()


LOST_MODULE_ENSEMBLE = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        lost:
          type: tosca.nodes.Root
          metadata:
            module: service_template.{module}
          interfaces:
            Standard:
              configure: echo configured
"""


@pytest.mark.parametrize(
    "module, reason",
    [
        ("no_such_module", "No module named 'service_template.no_such_module'"),
        ("a_folder", "it resolved to a directory, not a file"),
    ],
)
def test_a_template_module_that_cant_load_is_in_the_job_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: str, reason: str
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    init_project(CliRunner(), env=dict(UNFURL_HOME=""))
    ensemble = root / "ensemble" / "ensemble.yaml"
    _write(ensemble, LOST_MODULE_ENSEMBLE.format(module=module))
    # while the job runs, the loader resolves service_template against the project root
    (root / "a_folder").mkdir()
    env = dict(os.environ)
    source_root = os.path.dirname(os.path.dirname(os.path.abspath(unfurl.__file__)))
    env.update(PYTHONPATH=source_root, UNFURL_HOME="", UNFURL_SKIP_UPSTREAM_CHECK="1")
    output = _deploy(root, env, ensemble, ["lost"])
    match = re.search(r"full log written to (\S+\.log)", output)
    assert match, output
    log = Path(match.group(1)).read_text()
    warning = f"Can't load the TOSCA templates defined in module service_template.{module}"
    assert warning in log and reason in log, log


COMPUTED_PY = """\
import tosca


class Labelled(tosca.nodes.Root):
    def _label(self) -> str:
        return "computed-label"

    label: str = tosca.Computed(factory=_label)


labelled = Labelled("labelled")
"""

# reader is YAML, so no task imports ensemble.py's module before the Computed runs
COMPUTED_ENSEMBLE_YAML = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
+include-blueprint:
  file: ensemble-template.yaml
  repository: spec
spec:
  service_template:
    +?include: ensemble.py
    topology_template:
      node_templates:
        reader:
          type: tosca.nodes.Root
          requirements:
            - dependency: labelled
          interfaces:
            Standard:
              configure:
                implementation: Shell
                inputs:
                  command: "echo label {{ '.targets::dependency::label' | eval }}"
"""


@pytest.mark.parametrize("use_cache", ["", "noload"])
def test_a_computed_defined_in_ensemble_py_evaluates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_cache: str
) -> None:
    """``service_template.ensemble`` names ensemble/ensemble.py, not the ensemble/ folder."""
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    init_project(CliRunner(), env=dict(UNFURL_HOME=""))
    ensemble = root / "ensemble" / "ensemble.yaml"
    _write(ensemble.parent / "ensemble.py", COMPUTED_PY)
    _write(ensemble, COMPUTED_ENSEMBLE_YAML)

    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.abspath(unfurl.__file__)))
    env.update(
        UNFURL_HOME="",
        UNFURL_SKIP_UPSTREAM_CHECK="1",
        UNFURL_USE_CACHE=use_cache,
        UNFURL_LOGGING="verbose",
        COLUMNS="500",
    )
    first = _deploy(root, env, ensemble, ["reader"])
    assert "label computed-label" in first, first
    # from the saved conversion, and the manifest cache unless "noload"
    second = _deploy(root, env, ensemble, ["reader"])
    assert "label computed-label" in second, second
    assert ("Loaded manifest from cache" in second) == (not use_cache)
