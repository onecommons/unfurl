"""Imports in a service template merged from files in different directories, by ``+include-blueprint``."""

import sys
from pathlib import Path
from typing import Dict, Iterator

import pytest

from unfurl.localenv import LocalEnv
from unfurl.yamlmanifest import YamlManifest

HEADER = "apiVersion: unfurl/v1.0.0\nkind: Ensemble\n"
PROJECT = "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble/ensemble.yaml\n"
INCLUDE_BLUEPRINT = "+include-blueprint:\n  file: blueprint.yaml\n  repository: spec\n"


def _types(*names: str) -> str:
    return "tosca_definitions_version: tosca_simple_unfurl_1_0_0\nnode_types:\n" + "".join(
        f"  {name}:\n    derived_from: tosca.nodes.Root\n" for name in names
    )


def _templates(**types: str) -> str:
    return "    topology_template:\n      node_templates:\n" + "".join(
        f"        {name}:\n          type: {type}\n" for name, type in types.items()
    )


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    (tmp_path / "unfurl.yaml").write_text(PROJECT)
    (tmp_path / "ensemble").mkdir()
    yield tmp_path
    for name in list(sys.modules):
        if name.startswith("service_template"):
            sys.modules.pop(name, None)


def _load(project: Path, files: Dict[str, str]) -> YamlManifest:
    for name, text in files.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text(text)
    return LocalEnv(
        str(project / "ensemble" / "ensemble.yaml"),
        homePath="",
        overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True),
    ).get_manifest()


def test_the_blueprints_import_and_the_ensembles_are_both_loaded(project: Path) -> None:
    manifest = _load(
        project,
        {
            "blueprint.yaml": HEADER + "spec:\n  service_template:\n    imports:\n      - file: bp_types.yaml\n",
            "bp_types.yaml": _types("FromBlueprint"),
            "ensemble/types.yaml": _types("FromEnsemble"),
            "ensemble/ensemble.yaml": HEADER
            + INCLUDE_BLUEPRINT
            + "spec:\n  service_template:\n    imports:\n      - +%: append\n        file: types.yaml\n"
            + _templates(a="FromBlueprint", b="FromEnsemble"),
        },
    )
    assert manifest.tosca
    assert manifest.tosca.get_template("a") and manifest.tosca.get_template("b")


def test_a_conversion_imports_a_module_beside_its_source(project: Path) -> None:
    """ensemble.py's conversion imports __pycache__/spec_types.yaml, relative to ensemble/."""
    (project / "ensemble" / "__pycache__").mkdir()
    manifest = _load(
        project,
        {
            "blueprint.yaml": HEADER + "spec:\n  service_template: {}\n",
            "ensemble/spec_types.py": "import tosca\n\n\nclass Shared(tosca.nodes.Root):\n    size: int = 1\n",
            "ensemble/ensemble.py": "from .spec_types import Shared\n\nshared = Shared('shared')\n",
            "ensemble/ensemble.yaml": HEADER
            + INCLUDE_BLUEPRINT
            + "spec:\n  service_template:\n    +?include: ensemble.py\n",
        },
    )
    assert manifest.tosca and manifest.tosca.get_template("shared")


def test_an_import_found_relative_to_the_blueprint_is_used(project: Path) -> None:
    """Imports that resolve today resolve the same way: the merged template's base is tried first."""
    manifest = _load(
        project,
        {
            "blueprint.yaml": HEADER + "spec:\n  service_template: {}\n",
            "types.yaml": _types("InTheBlueprintsDirectory"),
            "ensemble/types.yaml": _types("BesideTheEnsemble"),
            "ensemble/ensemble.yaml": HEADER
            + INCLUDE_BLUEPRINT
            + "spec:\n  service_template:\n    imports:\n      - file: types.yaml\n"
            + _templates(a="InTheBlueprintsDirectory"),
        },
    )
    assert manifest.tosca and manifest.tosca.get_template("a")


def test_an_imported_files_import_is_relative_to_it(project: Path) -> None:
    manifest = _load(
        project,
        {
            "ensemble/lib/types.yaml": "tosca_definitions_version: tosca_simple_unfurl_1_0_0\n"
            "imports:\n  - file: base_types.yaml\n",
            "ensemble/lib/base_types.yaml": _types("FromLib"),
            # same name in the ensemble's directory, which isn't the imported file's
            "ensemble/base_types.yaml": _types("Decoy"),
            "ensemble/ensemble.yaml": HEADER
            + "spec:\n  service_template:\n    imports:\n      - file: lib/types.yaml\n"
            + _templates(a="FromLib"),
        },
    )
    assert manifest.tosca and manifest.tosca.get_template("a")
