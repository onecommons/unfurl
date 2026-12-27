"""A conversion from Python made in safe mode leaves out what operations do, so only safe mode can use it."""

import io
import os
import re
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Dict, Iterator, List, Tuple, Type

import pytest
import requests
import tosca
import tosca.loader
from click.testing import CliRunner, Result
from git import Repo

from tosca import ToscaType
from tosca.python2yaml import python_src_to_yaml_obj

from tests.server_utils import HOST, _start_gui_server, _terminate_process
from unfurl import dsl
from unfurl.__main__ import cli
from unfurl.localenv import LocalEnv
from unfurl.repo import GitRepo
from unfurl.yamlmanifest import YamlManifest

SERVICE_TEMPLATE = """\
import tosca
from unfurl.configurators.shell import ShellConfigurator


class Thing(tosca.nodes.Root):
    def configure(self, **kw):
        return ShellConfigurator(command="echo hi")


thing = Thing()
if not tosca.safe_mode():
    extra = Thing()
"""

ENSEMBLE = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    +include: service_template.py
"""

UNFURL_YAML = """\
apiVersion: unfurl/v1.0.0
kind: Project
ensembles:
  - file: ens/ensemble.yaml
    alias: ens
"""


def forget_modules() -> None:
    """Forget the project's modules, as a new process would."""
    for name in list(sys.modules):
        if name.startswith("service_template"):
            del sys.modules[name]


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    # loading an ensemble leaves it set to "runtime"
    monkeypatch.setattr(tosca.global_state, "mode", tosca.global_state.mode)
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    monkeypatch.setenv("UNFURL_HOME", "")
    (tmp_path / "ens").mkdir()
    (tmp_path / "unfurl.yaml").write_text(UNFURL_YAML)
    (tmp_path / "ens" / "ensemble.yaml").write_text(ENSEMBLE)
    (tmp_path / "ens" / "service_template.py").write_text(SERVICE_TEMPLATE)
    monkeypatch.chdir(tmp_path)
    forget_modules()
    yield tmp_path
    forget_modules()


def load(safe_mode: bool) -> List[str]:
    """The names of the templates, loaded as a new process would."""
    forget_modules()
    manifest = LocalEnv("ens/ensemble.yaml").get_manifest(safe_mode=safe_mode)
    return templates(manifest)


def templates(manifest: YamlManifest) -> List[str]:
    assert manifest.tosca and manifest.tosca.topology
    return sorted(manifest.tosca.topology.node_templates)


def run(*args: str) -> Result:
    forget_modules()
    return CliRunner().invoke(cli, [*args, "ens/ensemble.yaml"])


def planned() -> List[str]:
    """The instances that "unfurl plan" would configure."""
    result = run("plan", "--output=json")
    assert result.exit_code == 0, result.output
    return sorted(re.findall(r'"instance": "(\w+)"', result.stdout))


def as_older_version(conversion: Path) -> None:
    """Rewrite a conversion as a version that didn't record the mode wrote it."""
    text = conversion.read_text()
    assert " in safe mode at " in text
    conversion.write_text(text.replace(" in safe mode at ", " at ", 1))
    deps = conversion.with_suffix(".deps.json")
    if deps.exists():
        deps.write_text(deps.read_text().replace('"format": 4', '"format": 2'))


@pytest.mark.parametrize("older_version", [False, True])
@pytest.mark.parametrize("folder", ["__pycache__", "."])
def test_a_plan_converts_again_after_a_safe_load(
    project: Path, monkeypatch: pytest.MonkeyPatch, folder: str, older_version: bool
) -> None:
    # without bytecode, a conversion is saved beside its source
    monkeypatch.setattr(sys, "dont_write_bytecode", folder == ".")
    conversion = project / "ens" / folder / "service_template.yaml"
    assert load(safe_mode=True) == ["thing"]
    assert "implementation: safe_mode" in conversion.read_text()
    if older_version:
        as_older_version(conversion)

    assert planned() == ["extra", "thing"]
    assert "safe_mode" not in conversion.read_text()

    # safe mode can use a normal conversion
    saved = conversion.read_text()
    assert load(safe_mode=True) == ["extra", "thing"]
    assert conversion.read_text() == saved


def test_a_missing_template_without_a_stub_is_found_too(project: Path) -> None:
    """A conversion can leave out a template without having any stub."""
    source = project / "ens" / "service_template.py"
    source.write_text(
        "import tosca\n\nclass Thing(tosca.nodes.Root):\n    pass\n\nthing = Thing()\n"
        "if not tosca.safe_mode():\n    extra = Thing()\n"
    )
    assert load(safe_mode=True) == ["thing"]
    conversion = project / "ens" / "__pycache__" / "service_template.yaml"
    assert "implementation: safe_mode" not in conversion.read_text()
    assert load(safe_mode=False) == ["extra", "thing"]

    conversion.unlink()
    assert load(safe_mode=True) == ["thing"]
    as_older_version(conversion)
    assert load(safe_mode=False) == ["extra", "thing"]


def test_one_process_loads_in_both_modes(project: Path) -> None:
    local_env = LocalEnv("ens/ensemble.yaml")
    assert templates(local_env.get_manifest(safe_mode=True)) == ["thing"]
    forget_modules()
    assert templates(local_env.get_manifest(safe_mode=False)) == ["extra", "thing"]


@pytest.mark.parametrize("command", ["deploy", "plan"])
def test_a_stub_fails_the_job(
    project: Path, caplog: pytest.LogCaptureFixture, command: str
) -> None:
    """An edited conversion is kept, whatever mode made it."""
    load(safe_mode=True)
    conversion = project / "ens" / "__pycache__" / "service_template.yaml"
    os.utime(conversion, (conversion.stat().st_mtime + 3600,) * 2)
    approve = ["--approve"] if command == "deploy" else []
    result = run(command, "--jobexitcode=abort", *approve)
    assert result.exit_code != 0, result.output
    assert "was converted from Python in safe mode" in caplog.text


def test_a_plan_after_a_gui_export(project: Path) -> None:
    GitRepo(Repo.init(project)).commit_files(
        [str(project / "unfurl.yaml"), str(project / "ens" / "ensemble.yaml")], "initial"
    )
    process, port = _start_gui_server(str(project))
    try:
        exported = requests.get(
            f"http://{HOST}:{port}/export",
            params={"format": "environments", "include_all_deployments": "1"},
        )
        assert exported.status_code == 200, exported.text
    finally:
        _terminate_process(process)
    conversion = project / "ens" / "__pycache__" / "service_template.yaml"
    assert "implementation: safe_mode" in conversion.read_text()
    assert planned() == ["extra", "thing"]


SKIP_HINT = ' (use "if not tosca.safe_mode()" to skip this code there)'


@pytest.mark.parametrize(
    "source, line, message",
    [
        ("import os\nos.path.exists('a')", 2, "os.path.exists isn't available in safe mode" + SKIP_HINT),
        ("import os\nos.listdir('.')", 2, "os.listdir isn't available in safe mode" + SKIP_HINT),
        (
            "\nfrom os.path import exists",
            2,
            "os.path.exists isn't available in safe mode" + SKIP_HINT,
        ),
        (
            "import os\ndef check():\n    return os.path.exists('a')\n\ncheck()",
            3,
            "os.path.exists isn't available in safe mode" + SKIP_HINT,
        ),
        ("import os\nos.path.exsts('a')", 2, "module 'os.path' has no attribute 'exsts'"),
    ],
)
def test_the_error_names_what_safe_mode_refused(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    source: str,
    line: int,
    message: str,
) -> None:
    path = tmp_path / "ensemble.py"
    with pytest.raises((AttributeError, ImportError)) as raised:
        python_src_to_yaml_obj(
            source,
            dict(__file__=str(path)),
            str(tmp_path),
            "service_template.ensemble",
            safe_mode=True,
        )
    assert str(raised.value) == message
    assert f"({path}, line {line}): {message}" in caplog.text


def test_code_that_safe_mode_skips(tmp_path: Path) -> None:
    (tmp_path / "backup").write_text("")
    source = """\
import os
import tosca

if not tosca.safe_mode():
    from os.path import exists

    if exists(os.path.join(os.path.dirname(__file__), "backup")):
        restore = tosca.nodes.Root()
"""
    for safe_mode in (True, False):
        converted = python_src_to_yaml_obj(
            source,
            dict(__file__=str(tmp_path / "ensemble.py")),
            str(tmp_path),
            "service_template.ensemble",
            safe_mode=safe_mode,
        )
        templates = converted.get("topology_template", {}).get("node_templates", {})
        assert ("restore" in templates) is not safe_mode


READS = {
    "an attribute": "import os\nextra = Thing() if os.getenv('EXTRA') else None",
    "an imported name": "from os import getenv as env\nextra = Thing() if env('EXTRA') else None",
    "a helper": "import os\ndef helper():\n    return os.environ.get('EXTRA')\n"
    "extra = Thing() if helper() else None",
    "another module": "from .other import EXTRA\nextra = Thing() if EXTRA else None",
}
THING = "import tosca\nclass Thing(tosca.nodes.Root):\n    pass\nthing = Thing()\n"


def saved_files(project: Path) -> List[bool]:
    """Whether the conversion and the manifest cache are there."""
    conversion = project / "ens" / "__pycache__" / "service_template.yaml"
    cache = YamlManifest.get_manifest_cache_path(str(project / "ens" / "ensemble.yaml"))
    return [conversion.exists(), os.path.exists(cache)]


def load_and_cache() -> List[str]:
    forget_modules()
    overrides = {"UNFURL_SKIP_UPSTREAM_CHECK": True}
    manifest = LocalEnv("ens/ensemble.yaml", overrides=overrides).get_manifest()
    manifest._save_cache()
    return templates(manifest)


@pytest.mark.parametrize("source", READS.values(), ids=READS)
def test_a_blueprint_that_reads_something_outside(
    project: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, source: str
) -> None:
    monkeypatch.setattr(dsl, "_warned_reads", set())
    blueprint = project / "ens" / "service_template.py"
    blueprint.write_text(THING)
    assert load_and_cache() == ["thing"]
    assert saved_files(project) == [True, True]

    blueprint.write_text(THING + source)
    os.utime(blueprint, (time.time() + 5, time.time() + 5))
    (project / "ens" / "other.py").write_text("import os\nEXTRA = os.getenv('EXTRA')\n")
    monkeypatch.delenv("EXTRA", raising=False)
    assert load_and_cache() == ["thing"]
    assert saved_files(project) == [True, False]
    monkeypatch.setenv("EXTRA", "1")
    assert load_and_cache() == ["extra", "thing"]
    os.utime(blueprint, (time.time() - 5, time.time() - 5))
    assert load_and_cache() == ["extra", "thing"]
    # safe mode can't read it, so it uses the last result
    monkeypatch.delenv("EXTRA")
    assert load(safe_mode=True) == ["extra", "thing"]
    assert load_and_cache() == ["thing"]
    assert caplog.text.count("its generated TOSCA template cannot be cached") == 1
    name = "other.py" if "other" in source else "service_template.py"
    assert re.search(rf"{name} calls os\.(getenv|environ) \(line \d\)", caplog.text)


@pytest.mark.parametrize(
    "source",
    [
        "import os\nx = os.path.join('a', 'b')",
        "import os\ndef unused():\n    return os.getenv('EXTRA')",
        "from os import getenv",
        "from urllib.parse import urlparse\nx = urlparse('http://a').netloc",
        "import os, shlex\nx = shlex.quote('a') + os.sep",
        "from pathlib import Path\nfrom typing import List\ndef f(a: Path, *b: Path) -> List[Path]:\n"
        "    c: Path = a\n    return [c]\nx: List[Path] = f(None)",
        "from os import getenv\ndef f(getenv):\n    return getenv\nx = f(1)",
        "from os import getenv\nx = [getenv for getenv in (1, 2)]",
        "from os import getenv\ngetenv = 1\nx = getenv",
        "import logging, json, datetime\nlog = logging.getLogger('a')\nx = datetime.datetime.now()",
        "import os\nclass Other(Thing):\n    def configure(self, **kw):\n        def run(task):\n"
        "            return os.getenv('EXTRA')\n        return run\nother = Other()",
    ],
)
def test_a_blueprint_that_reads_nothing_outside(
    project: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, source: str
) -> None:
    monkeypatch.setattr(dsl, "_warned_reads", set())
    (project / "ens" / "service_template.py").write_text(THING + source)
    names = load_and_cache()
    assert saved_files(project) == [True, True]
    conversion = project / "ens" / "__pycache__" / "service_template.yaml"
    saved = conversion.stat().st_mtime_ns
    assert load(safe_mode=False) == names
    assert conversion.stat().st_mtime_ns == saved
    assert "cannot be cached" not in caplog.text


def test_an_operation_that_reads_something_outside(
    project: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    source = SERVICE_TEMPLATE.replace('"echo hi"', 'os.getenv("COMMAND", "one")')
    (project / "ens" / "service_template.py").write_text("import os\n" + source)
    conversion = project / "ens" / "__pycache__" / "service_template.yaml"
    load(safe_mode=False)
    assert "command: one" in conversion.read_text()
    monkeypatch.setenv("COMMAND", "two")
    load(safe_mode=False)
    assert "command: two" in conversion.read_text()
    # safe mode doesn't run operations
    assert "The GUI can't load" not in caplog.text


@pytest.mark.parametrize("name", ["service_template.py", "other.py"])
def test_a_normal_load_warns_that_safe_mode_would_fail(
    project: Path, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    ensemble = project / "ens"
    (ensemble / "service_template.py").write_text(THING + "from . import other\n")
    (ensemble / "other.py").write_text("")
    refused = ensemble / name
    first = refused.read_text()
    refused.write_text(first + "import os\nHERE = os.getcwd()\n")
    line = first.count("\n") + 2
    warning = "os.getcwd isn't available in safe mode"
    assert load(safe_mode=False) == ["thing"]
    assert caplog.text.count(warning) == 1
    assert "ERROR" not in caplog.text
    imported_by = "" if name == "service_template.py" else f"{ensemble / 'service_template.py'}: "
    expected = f"The GUI can't load {imported_by}{refused}, line {line}: {warning}"
    assert expected in caplog.text
    # only when something changed
    caplog.clear()
    assert load(safe_mode=False) == ["thing"]
    assert warning not in caplog.text
    guarded = "import os, tosca\nif not tosca.safe_mode():\n    HERE = os.getcwd()\n"
    refused.write_text(first + guarded)
    os.utime(refused, (time.time() + 5, time.time() + 5))
    assert load(safe_mode=False) == ["thing"]
    assert "The GUI can't load" not in caplog.text


def test_the_check_is_skipped_after_a_safe_load(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checked: List[str] = []

    def check(source: str, path: str, *args: object) -> str:
        checked.append(path)
        return ""

    monkeypatch.setattr(tosca.loader, "safe_mode_error", check)
    load(safe_mode=True)
    load(safe_mode=False)
    assert not checked
    source = project / "ens" / "service_template.py"
    os.utime(source, (time.time() + 5, time.time() + 5))
    load(safe_mode=False)
    assert checked == [str(source)]


def test_the_check_leaves_nothing_behind(project: Path) -> None:
    ensemble = project / "ens"
    source = "from .other import Other\nother = Other()\nif tosca.safe_mode():\n    stub = Thing()\n"
    (ensemble / "service_template.py").write_text(THING + source)
    (ensemble / "other.py").write_text(
        "import tosca\nclass Other(tosca.nodes.Root):\n    safe: bool = tosca.safe_mode()\n"
    )
    forget_modules()
    tosca.reset_safe_mode()
    manifest = LocalEnv("ens/ensemble.yaml").get_manifest()
    assert templates(manifest) == ["other", "thing"]
    names = [name for _, name in tosca.global_state._all_templates["node_templates"]]
    assert "thing" in names and "stub" not in names
    assert not tosca.global_state.safe_mode and not manifest.get_import_resolver().get_safe_mode()
    converted = (ensemble / "__pycache__" / "other.yaml").read_text()
    assert not tosca.WritePolicy.generated_in_safe_mode(converted)
    assert "default: false" in converted


def test_a_safe_load_doesnt_cache_what_a_blueprint_read(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = THING + READS["an attribute"]
    (project / "ens" / "service_template.py").write_text(source)
    monkeypatch.setenv("EXTRA", "1")
    assert load_and_cache() == ["extra", "thing"]
    # as an edit in the GUI does
    forget_modules()
    overrides = {"UNFURL_SKIP_UPSTREAM_CHECK": True, "use_local_cache": True}
    manifest = LocalEnv("ens/ensemble.yaml", overrides=overrides).get_manifest(safe_mode=True)
    assert templates(manifest) == ["extra", "thing"]
    manifest._save_cache()
    assert saved_files(project) == [True, False]
    monkeypatch.delenv("EXTRA")
    assert load_and_cache() == ["thing"]


def test_a_new_yaml_module_can_be_imported(
    project: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ensemble = project / "ens"
    (ensemble / "service_template.py").write_text("from .types import MyType\nthing = MyType()\n")
    (ensemble / "types.yaml").write_text(
        "tosca_definitions_version: tosca_simple_unfurl_1_0_0\n"
        "node_types:\n  MyType:\n    derived_from: tosca.nodes.Root\n"
    )
    # the first load generates types.py
    assert load(safe_mode=False) == ["thing"]
    assert "The GUI can't load" not in caplog.text
    assert load(safe_mode=False) == ["thing"]


def test_a_helper_in_a_module_with_types_that_reads(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = "from .other import Other, helper\nother = Other()\nextra = Other() if helper() else None\n"
    (project / "ens" / "service_template.py").write_text(source)
    (project / "ens" / "other.py").write_text(
        "import os, tosca\nclass Other(tosca.nodes.Root):\n    pass\n"
        "def helper():\n    return os.getenv('EXTRA')\n"
    )
    monkeypatch.delenv("EXTRA", raising=False)
    assert load_and_cache() == ["other"]
    assert saved_files(project) == [True, False]
    monkeypatch.setenv("EXTRA", "1")
    assert load_and_cache() == ["extra", "other"]


def test_a_read_that_was_removed_is_forgotten(project: Path) -> None:
    blueprint, other = (project / "ens" / name for name in ("service_template.py", "other.py"))
    blueprint.write_text(THING + "from . import other\n")
    other.write_text("import os\nHERE = os.getenv('EXTRA')\n")
    load_and_cache()
    assert saved_files(project) == [True, False]
    other.write_text("HERE = None\n")
    os.utime(other, (time.time() + 5, time.time() + 5))
    load_and_cache()
    assert saved_files(project) == [True, True]


def test_each_file_that_safe_mode_refuses_is_reported_once(
    project: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ensemble = project / "ens"
    (ensemble / "service_template.py").write_text(THING + "from .first import LATE\n")
    (ensemble / "first.py").write_text("import os\nHERE = os.getcwd()\nLATE = 1\n")
    (ensemble / "second.py").write_text(THING + "from .first import LATE\n")
    service_template = "+include-2: second.py\n    +include"
    text = (ensemble / "ensemble.yaml").read_text()
    assert text.count("+include") == 1
    (ensemble / "ensemble.yaml").write_text(text.replace("+include", service_template))
    load(safe_mode=False)
    warnings = [r.getMessage() for r in caplog.records if "The GUI can't load" in r.getMessage()]
    assert len(warnings) == 2
    assert all("os.getcwd isn't available" in warning for warning in warnings)


@pytest.mark.parametrize("refused", [False, True])
def test_the_safe_mode_check_changes_nothing(project: Path, refused: bool) -> None:
    ensemble = project / "ens"
    blueprint = ensemble / "service_template.py"
    read = "import os\nHERE = os.getcwd()\n" if refused else ""
    source = f"from .other import Other\nother = Other()\n{read}"
    blueprint.write_text(source)
    (ensemble / "other.py").write_text(THING.replace("Thing", "Other").replace("thing =", "a ="))
    manifest = LocalEnv("ens/ensemble.yaml").get_manifest()
    assert templates(manifest) == ["other"]
    (ensemble / "__pycache__" / "other.yaml").unlink()
    modules = dsl.get_allowed_modules()

    def state() -> Tuple[Dict[str, ModuleType], Dict[str, Type[ToscaType]], List[Path]]:
        private = {name: m for name, m in sys.modules.items() if name.startswith("service_template")}
        return private, dict(ToscaType._all__types), sorted(ensemble.rglob("*"))

    before, allowed = state(), dict(modules)
    assert before[0]
    created = dict(tosca.global_state._all_templates)
    name = "service_template.service_template"
    resolver = manifest.get_import_resolver()
    with tosca.loader.using_resolver(resolver, str(ensemble)):
        error = tosca.loader.safe_mode_error(source, str(blueprint), str(ensemble), name, modules)
    assert ("os.getcwd" in error) == refused
    assert state() == before
    assert tosca.global_state._all_templates == created
    if refused:
        assert modules == allowed


def test_a_yaml_module_that_only_safe_mode_imports(project: Path) -> None:
    ensemble = project / "ens"
    (ensemble / "service_template.py").write_text(
        THING + "if tosca.safe_mode():\n    from .late import Late\n"
    )
    (ensemble / "late.yaml").write_text(
        "tosca_definitions_version: tosca_simple_unfurl_1_0_0\n"
        "node_types:\n  Late:\n    derived_from: tosca.nodes.Root\n"
    )
    assert load(safe_mode=False) == ["thing"]
    assert "service_template.late" not in sys.modules


def test_a_blueprint_prints_once(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (project / "ens" / "service_template.py").write_text(
        THING + "from . import other\nprint('from the blueprint')\n"
    )
    (project / "ens" / "other.py").write_text("print('from an import')\n")
    load(safe_mode=False)
    output = capsys.readouterr().out
    assert output.count("from the blueprint") == output.count("from an import") == 1
    # it isn't disabled afterwards
    os.utime(project / "ens" / "service_template.py", (time.time() + 5, time.time() + 5))
    load(safe_mode=True)
    assert "from the blueprint" in capsys.readouterr().out


@pytest.mark.parametrize("safe_mode", [False, True])
def test_print_in_a_blueprint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], safe_mode: bool
) -> None:
    source = """
class Output:
    text = ""
    def write(self, text):
        Output.text = Output.text + text
print("a", 1)
print()
print("b", "c", sep="-", end="!")
print("d", file=Output(), flush=False)
print([Output.text])
def f():
    print("e", flush=True)
f()
"""
    namespace = dict(__file__=str(tmp_path / "service_template.py"))
    modules = dsl.get_allowed_modules() if safe_mode else None
    python_src_to_yaml_obj(source, namespace, str(tmp_path), safe_mode=safe_mode, modules=modules)
    assert capsys.readouterr().out == "a 1\n\nb-c!['d\\n']\ne\n"


@pytest.mark.parametrize("refused", ["write", "flush"])
def test_print_only_calls_what_the_blueprint_can_read(refused: str) -> None:
    def guarded_getattr(target: object, name: str) -> object:
        if name == refused:
            raise AttributeError(name)
        return getattr(target, name)

    output = io.StringIO()
    with pytest.raises(AttributeError):
        tosca.loader.PrintCollector(guarded_getattr)._call_print("a", file=output, flush=True)
    assert not output.getvalue()
