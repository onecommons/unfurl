"""Records how often private TOSCA modules are cleared and executed in common scenarios.

Set ``UNFURL_TEST_IMPORT_COUNTS`` to a path to write each scenario's counts and wall time
there as JSON.
"""

import json
import os
import sys
import time
from pathlib import Path
from typing import Callable, Iterator, NamedTuple

import pytest
from click.testing import CliRunner

import tosca.loader
from unfurl.eval import RefContext, map_value
from unfurl.job import JobOptions, Runner
from unfurl.localenv import LocalEnv
from unfurl.planrequests import create_instance_from_spec
from unfurl.support import Status
from unfurl.testing import init_project
from unfurl.to_json import to_deployment

ALTERNATIONS = 5
LOADED_ALTERNATIONS = 20
LIBRARY_MODULES = 25
# the library's modules, its __init__ and the project's tasktypes
MAX_EXECUTIONS_PER_SWITCH = LIBRARY_MODULES + 2
# measured with the import resolver scoped per job and conversion
MAX_PLAN_THEN_DEPLOY_CLEARED = 89
MAX_NESTED_PROJECT_CLEARED = 4
PRIVATE_PREFIXES = ("service_template", "tosca_repositories")

TYPES_PY = """\
import tosca
from unfurl.configurators.shell import ShellConfigurator
from tosca_repositories.lib import modules


class Labelled(tosca.nodes.Root):
    def _label(self) -> str:
        return "{label}" if len(modules) else ""

    label: str = tosca.Computed(factory=_label)

    def configure(self, **kw):
        return ShellConfigurator(command="echo label {{{{ SELF.label }}}}")
"""

ENSEMBLE_PY = """\
from tosca_repositories.spec.tasktypes import Labelled

labelled = Labelled("labelled")
"""

ENSEMBLE_YAML = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
+include-blueprint:
  file: ensemble-template.yaml
  repository: spec
spec:
  service_template:
    repositories:
      lib:
        url: {lib_url}
    +?include: ensemble.py
"""

NESTED_TYPES_PY = """\
import tosca
from unfurl.configurators.shell import ShellConfigurator


class UsesSelf(tosca.nodes.Root):
    host: str = "default-host"

    def configure(self, **kw):
        return ShellConfigurator(command="echo self {{ Self.host }}")
"""

NESTED_ENSEMBLE_PY = """\
from .tasktypes import UsesSelf

uses_self = UsesSelf("uses_self", host="ensemble-host")
"""

NESTED_ENSEMBLE_YAML = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    +?include: ensemble.py
"""

Counts = dict[str, int | float | list[int]]


class ImportCounts(NamedTuple):
    clear_calls: int
    """Calls to ``_clear_private_modules()``."""
    modules_cleared: int
    """Private modules those calls removed from ``sys.modules``."""
    module_executions: int
    """Executions of ``service_template`` and ``tosca_repositories`` module code."""


class ImportCounter:
    """Private module clears and executions counted by the ``import_counter`` fixture."""

    def __init__(self) -> None:
        self.counts = ImportCounts(0, 0, 0)

    def reset(self) -> None:
        self.counts = ImportCounts(0, 0, 0)

    def cleared(self, removed: int) -> None:
        self.counts = self.counts._replace(
            clear_calls=self.counts.clear_calls + 1,
            modules_cleared=self.counts.modules_cleared + removed,
        )

    def executed(self) -> None:
        self.counts = self.counts._replace(
            module_executions=self.counts.module_executions + 1
        )


def _private_module_count() -> int:
    return sum(1 for name in sys.modules if name.startswith(PRIVATE_PREFIXES))


@pytest.fixture
def import_counter(monkeypatch: pytest.MonkeyPatch) -> ImportCounter:
    import tosca.python2yaml

    counter = ImportCounter()
    original_exec = tosca.loader.restricted_exec
    original_clear = tosca.loader._clear_private_modules

    def counting_exec(
        python_src: str,
        namespace,
        base_dir: str,
        full_name="service_template",
        modules=None,
        safe_mode=False,
    ) -> tosca.loader.CompileResult:
        if full_name.startswith(PRIVATE_PREFIXES):
            counter.executed()
        return original_exec(
            python_src, namespace, base_dir, full_name, modules, safe_mode
        )

    def counting_clear() -> None:
        before = _private_module_count()
        original_clear()
        counter.cleared(before - _private_module_count())

    # python2yaml imports both by name
    for module in (tosca.loader, tosca.python2yaml):
        monkeypatch.setattr(module, "restricted_exec", counting_exec)
        monkeypatch.setattr(module, "_clear_private_modules", counting_clear)
    return counter


def _write(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents)


def _make_library(path: Path) -> Path:
    """A git repository of small modules that every project's types import as ``tosca_repositories.lib``."""
    import git

    names = [f"m{i}" for i in range(LIBRARY_MODULES)]
    for i, name in enumerate(names):
        _write(path / f"{name}.py", f"VALUE = {i}\n")
    _write(
        path / "__init__.py",
        f"from . import {', '.join(names)}\n\nmodules = [{', '.join(names)}]\n",
    )
    repo = git.Repo.init(path)
    repo.index.add(["__init__.py"] + [f"{name}.py" for name in names])
    repo.index.commit("library")
    return path


def _make_project(root: Path, label: str, lib: Path) -> Path:
    """A project whose ensemble.py imports its types from the project's own repository, returning the ensemble's path."""
    root.mkdir()
    cwd = os.getcwd()
    os.chdir(root)
    try:
        init_project(CliRunner(), env=dict(UNFURL_HOME=""))
    finally:
        os.chdir(cwd)
    _write(root / "tasktypes.py", TYPES_PY.format(label=label))
    ensemble = root / "ensemble" / "ensemble.yaml"
    _write(ensemble.parent / "ensemble.py", ENSEMBLE_PY)
    _write(ensemble, ENSEMBLE_YAML.format(lib_url=lib.as_uri()))
    return ensemble


@pytest.fixture(scope="module")
def recorded() -> Iterator[dict[str, Counts]]:
    results: dict[str, Counts] = {}
    yield results
    path = os.getenv("UNFURL_TEST_IMPORT_COUNTS")
    if path:
        with open(path, "w") as f:
            json.dump(results, f, indent=2, sort_keys=True)
    lines = [
        f"{'scenario':<22} {'clears':>7} {'cleared':>8} {'executed':>9} {'seconds':>8}"
    ]
    for name, counts in results.items():
        lines.append(
            f"{name:<22} {counts['clear_calls']:>7} {counts['modules_cleared']:>8}"
            f" {counts['module_executions']:>9} {counts['seconds']:>8.2f}"
        )
        if "executions_per_switch" in counts:
            lines.append(f"  executions per switch: {counts['executions_per_switch']}")
            lines.append(f"  wrong values: {counts['wrong_values']}")
    print("\nimport counts:\n" + "\n".join(lines))


def _record(
    counter: ImportCounter,
    results: dict[str, Counts],
    name: str,
    scenario: Callable[[], Counts],
    setup: Callable[[], None] = lambda: None,
) -> ImportCounts:
    """Run ``setup`` uncounted, then record ``scenario``'s counts, wall time and the extra values it returns, and return the counts."""
    with tosca.loader.preserve_modules():
        tosca.loader._clear_private_modules()
        setup()
        counter.reset()
        start = time.perf_counter()
        extra = scenario()
        seconds = time.perf_counter() - start
        counts = counter.counts
    results[name] = dict(counts._asdict(), seconds=round(seconds, 3), **extra)
    return counts


def test_alternating_exports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded: dict[str, Counts],
    import_counter: ImportCounter,
) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    lib = _make_library(tmp_path / "lib")
    ensembles = [
        _make_project(tmp_path / name, f"label-{name}", lib) for name in ("a", "b")
    ]

    def export_alternately() -> Counts:
        for _ in range(ALTERNATIONS):
            for ensemble in ensembles:
                exported = to_deployment(LocalEnv(str(ensemble)))
                assert "labelled" in exported["ResourceTemplate"], list(exported)
        return {}

    _record(import_counter, recorded, "alternating_exports", export_alternately)


def test_alternating_loaded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded: dict[str, Counts],
    import_counter: ImportCounter,
) -> None:
    """As a server does: load both projects once, then evaluate their templates' computed values in turn."""
    monkeypatch.setenv("UNFURL_HOME", "")
    lib = _make_library(tmp_path / "lib")
    names = ("a", "b")
    ensembles = [_make_project(tmp_path / name, f"label-{name}", lib) for name in names]
    loaded = []

    def load() -> None:
        for ensemble in ensembles:
            manifest = LocalEnv(str(ensemble)).get_manifest()
            assert manifest.rootResource and manifest.tosca and manifest.tosca.topology
            template = manifest.tosca.topology.node_templates["labelled"]
            instance = create_instance_from_spec(
                manifest, manifest.rootResource, "labelled", dict(template="labelled")
            )
            assert instance
            loaded.append((template.properties["label"], instance))

    per_switch: list[int] = []
    wrong: list[str] = []

    def evaluate_alternately() -> Counts:
        for _ in range(LOADED_ALTERNATIONS):
            for name, (computed, instance) in zip(names, loaded):
                before = import_counter.counts.module_executions
                value = map_value(computed, RefContext(instance))
                per_switch.append(import_counter.counts.module_executions - before)
                if value != f"label-{name}":
                    wrong.append(f"{name}: {value}")
        return dict(executions_per_switch=per_switch, wrong_values=len(wrong))

    _record(import_counter, recorded, "alternating_loaded", evaluate_alternately, load)
    assert not wrong, wrong
    assert max(per_switch) <= MAX_EXECUTIONS_PER_SWITCH, per_switch


def test_plan_then_deploy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded: dict[str, Counts],
    import_counter: ImportCounter,
) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    ensemble = _make_project(
        tmp_path / "project", "label-deployed", _make_library(tmp_path / "lib")
    )

    def plan_then_deploy() -> Counts:
        manifest = LocalEnv(str(ensemble)).get_manifest()
        plan = Runner(manifest).run(JobOptions(planOnly=True, skip_save=True))
        assert plan and plan.status != Status.error
        manifest = LocalEnv(str(ensemble)).get_manifest()
        job = Runner(manifest).run(JobOptions(skip_save=True))
        assert job and job.status == Status.ok, job.summary()
        return {}

    counts = _record(import_counter, recorded, "plan_then_deploy", plan_then_deploy)
    # the counters see the deploy import the project's modules
    assert counts.module_executions, counts
    assert counts.modules_cleared <= MAX_PLAN_THEN_DEPLOY_CLEARED, counts


def test_nested_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded: dict[str, Counts],
    import_counter: ImportCounter,
) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")
    root = tmp_path / "project"
    _make_project(root, "unused", _make_library(tmp_path / "lib"))
    staging = root / "staging"
    _write(staging / "unfurl.yaml", "apiVersion: unfurl/v1.0.0\nkind: Project\n")
    _write(staging / "tasktypes.py", NESTED_TYPES_PY)
    _write(staging / "ensemble.py", NESTED_ENSEMBLE_PY)
    _write(staging / "ensemble.yaml", NESTED_ENSEMBLE_YAML)
    monkeypatch.chdir(root)

    def deploy_nested() -> Counts:
        manifest = LocalEnv(str(staging / "ensemble.yaml")).get_manifest()
        job = Runner(manifest).run(JobOptions(skip_save=True))
        assert job and job.status == Status.ok, job.summary()
        return {}

    counts = _record(import_counter, recorded, "nested_project", deploy_nested)
    assert counts.modules_cleared <= MAX_NESTED_PROJECT_CLEARED, counts
