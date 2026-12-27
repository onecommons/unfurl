"""A conversion from Python made in safe mode leaves out what operations do, so only safe mode can use it."""

import os
import re
import sys
from pathlib import Path
from typing import Iterator, List

import pytest
import requests
from click.testing import CliRunner, Result
from git import Repo

from tests.server_utils import HOST, _start_gui_server, _terminate_process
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
        deps.write_text(deps.read_text().replace('"format": 3', '"format": 2'))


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
