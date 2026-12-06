"""A relative import in a repository a package rule moved resolves in the clone it loaded from."""

import sys
import uuid
from pathlib import Path

import pytest

from unfurl.localenv import LocalEnv
from tests.test_ensemble_repository_versions import PROJECT, _git

TYPES = """\
tosca_definitions_version: tosca_simple_unfurl_1_0_0
imports:
  - file: generic.yaml
"""

GENERIC = """\
tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  Generic:
    derived_from: tosca.nodes.Root
"""

ENSEMBLE = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    repositories:
      lib:
        url: {url}
    imports:
      - file: types.yaml
        repository: lib
    topology_template:
      node_templates:
        generic:
          type: Generic
"""


def test_an_import_resolves_in_the_clone_a_package_rule_chose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "main")
    (upstream / "types.yaml").write_text(TYPES)
    (upstream / "generic.yaml").write_text(GENERIC)
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-q", "-m", "types")

    # the declared url and the one a package rule replaces it with, both read
    # from upstream; unique, as remote tags are cached by url
    unique = uuid.uuid4().hex
    declared = f"https://example.com/{unique}/lib.git"
    replacement = f"https://example.org/{unique}/lib.git"
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{upstream}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", declared)
    monkeypatch.setenv("GIT_CONFIG_KEY_1", f"url.{upstream}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", replacement)
    monkeypatch.setenv("UNFURL_PACKAGE_RULES", f"example.com/{unique}/lib {replacement}")

    root = tmp_path / "project"
    root.mkdir()
    (root / "unfurl.yaml").write_text(PROJECT)
    _git(root, "init", "-q", "-b", "main")
    # a clone of the url the package rule chooses, and an old clone of the
    # declared url, which the project's search also finds
    _git(root, "clone", "-q", replacement, "shared/lib")
    _git(root, "clone", "-q", declared, "vendor/lib")
    ensemble = root / "ensemble"
    ensemble.mkdir()
    (ensemble / "ensemble.yaml").write_text(ENSEMBLE.format(url=declared))

    manifest = LocalEnv(
        str(ensemble / "ensemble.yaml"),
        homePath="",
        overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True),
    ).get_manifest()
    assert manifest.tosca
    generic = manifest.tosca.get_template("generic")
    assert generic and generic.type == "Generic"
    lib = manifest.repositories["lib"]
    assert lib.repo and Path(lib.working_dir).resolve() == (root / "shared" / "lib").resolve()
