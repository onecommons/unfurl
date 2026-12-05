"""An ensemble with its own project gets its own copy of a repository it pins to another revision."""

import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Dict, Iterator, List

import pytest

from unfurl.localenv import LocalEnv
from unfurl.yamlmanifest import YamlManifest

PROJECT = "apiVersion: unfurl/v1.0.0\nkind: Project\n"

LIB_TYPES = """\
tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  Versioned:
    derived_from: tosca.nodes.Root
    properties:
      version:
        type: string
        default: {version}
        metadata:
          user_settable: true  # so an export includes it
"""


def _git(cwd: Path, *args: str) -> str:
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit_version(upstream: Path, version: str) -> None:
    (upstream / "types.yaml").write_text(LIB_TYPES.format(version=version))
    # sizes differ, as Python reuses a .pyc when the source has the same size and
    # modification second, and a checkout can follow the first import within a second
    (upstream / "lib_module.py").write_text(f"VERSION = {version!r}\n" + "#" * len(version * 2))
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-q", "-m", version)


def _ensemble(revision: str) -> str:
    pin = f"\n        revision: {revision}" if revision else ""
    return (
        "apiVersion: unfurl/v1.0.0\nkind: Ensemble\nspec:\n  service_template:\n"
        f"    repositories:\n      lib:\n        url: {{url}}{pin}\n"
        "    imports:\n      - file: types.yaml\n        repository: lib\n"
        "    +?include: ensemble.py\n"
        "    topology_template:\n      node_templates:\n"
        "        from_yaml:\n          type: Versioned\n"
    )


ENSEMBLE_PY = """\
import tosca
from tosca_repositories.lib.lib_module import VERSION


class FromPython(tosca.nodes.Root):
    version: str = tosca.Property(default=VERSION, metadata={"user_settable": True})


from_python = FromPython("from_python")
"""


def _forget_modules() -> None:
    for name in list(sys.modules):
        if name.startswith(("service_template", "tosca_repositories.lib")):
            sys.modules.pop(name, None)


# the pin, and what a declaration without a revision resolves to
REVISIONS = {
    # a package: without a revision, the newest version tag
    "versions": ("v1", ["v1"], ["v2"]),
    # a plain tag: without a revision, the default branch
    "tag": ("old", ["old"], []),
}


@pytest.fixture(params=["own project", "mono"])
def layout(request: pytest.FixtureRequest) -> str:
    """Whether each ensemble's folder has an unfurl.yaml of its own, or is a plain folder
    of the project's (as ``unfurl init --mono`` creates)."""
    return request.param


@pytest.fixture(params=list(REVISIONS))
def project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, layout: str
) -> Iterator[Path]:
    """A project with ensembles "a_pinned" (lib at an old revision) and "unpinned" (lib's newest).
    The walk of the project's folders reaches a_pinned's copy before the shared one."""
    pin, old_tags, new_tags = REVISIONS[request.param]
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "main")
    _commit_version(upstream, "one")
    for tag in old_tags:
        _git(upstream, "tag", tag)
    _commit_version(upstream, "two")
    for tag in new_tags:
        _git(upstream, "tag", tag)

    # a remote url, so the repository is cloned, that git reads from upstream;
    # a different one for each test, as its tags are cached by url
    url = f"https://example.com/{uuid.uuid4().hex}/lib.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{upstream}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", url)

    root = tmp_path / "project"
    root.mkdir()
    (root / "unfurl.yaml").write_text(PROJECT)
    _git(root, "init", "-q", "-b", "main")
    for name, revision in (("a_pinned", pin), ("unpinned", "")):
        folder = root / name
        folder.mkdir()
        if layout == "own project":
            # like an ensemble that `unfurl init` creates without --mono: its own project and repository
            (folder / "unfurl.yaml").write_text(PROJECT)
            _git(folder, "init", "-q", "-b", "main")
        (folder / "ensemble.yaml").write_text(_ensemble(revision).replace("{url}", url))
        (folder / "ensemble.py").write_text(ENSEMBLE_PY)
        if layout == "own project":
            _git(folder, "add", ".")
            _git(folder, "commit", "-q", "-m", "ensemble")
    # an export reads the last commit of each ensemble
    _git(root, "add", "unfurl.yaml", *([] if layout == "own project" else ["a_pinned", "unpinned"]))
    _git(root, "commit", "-q", "-m", "project")
    _forget_modules()
    yield root
    _forget_modules()


def _versions(path: Path) -> Dict[str, str]:
    _forget_modules()
    manifest: YamlManifest = LocalEnv(
        str(path / "ensemble.yaml"),
        homePath="",
        overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True),
    ).get_manifest()
    assert manifest.tosca
    versions = {}
    for name in ("from_yaml", "from_python"):
        template = manifest.tosca.get_template(name)
        assert template, name
        versions[name] = template.properties["version"]
    return versions


def _link(folder: Path) -> str:
    return os.path.realpath(folder / "tosca_repositories" / "lib")


ONE = {"from_yaml": "one", "from_python": "one"}
TWO = {"from_yaml": "two", "from_python": "two"}


def test_a_pinned_ensemble_gets_its_own_copy(project: Path) -> None:
    assert _versions(project / "unpinned") == TWO
    shared = _link(project)
    assert os.path.isdir(shared)

    assert _versions(project / "a_pinned") == ONE
    own = _link(project / "a_pinned")
    assert own.startswith(os.path.realpath(project / "a_pinned") + os.sep), own
    # the shared copy and its link are left alone
    assert _link(project) == shared
    assert (Path(shared) / "lib_module.py").read_text().startswith("VERSION = 'two'\n")

    # later runs, in either order, find their own copies
    for name, expected in [("unpinned", TWO), ("a_pinned", ONE), ("a_pinned", ONE), ("unpinned", TWO)]:
        assert _versions(project / name) == expected, name
    assert _link(project) == shared and _link(project / "a_pinned") == own


def test_an_ensemble_doesnt_use_another_ensembles_copy(project: Path) -> None:
    """Not even when it's the only copy."""
    assert _versions(project / "unpinned") == TWO
    assert _versions(project / "a_pinned") == ONE
    shutil.rmtree(_link(project))
    assert _versions(project / "unpinned") == TWO
    assert _link(project) != _link(project / "a_pinned")


def test_a_pin_in_the_projects_environment_switches_the_shared_copy(project: Path) -> None:
    """A revision the ensemble's own YAML doesn't declare checks out in the shared copy, as before."""
    assert _versions(project / "unpinned") == TWO
    shared = _link(project)
    pinned = (project / "a_pinned" / "ensemble.yaml").read_text()
    url = next(line.split("url: ")[1] for line in pinned.splitlines() if "url: " in line)
    revision = next(line.split("revision: ")[1] for line in pinned.splitlines() if "revision: " in line)
    (project / "unfurl.yaml").write_text(
        PROJECT + "environments:\n  defaults:\n    repositories:\n      lib:\n"
        f"        url: {url}\n        revision: {revision}\n"
    )
    # ensemble.py's conversion is converted again from the checked-out revision
    assert _versions(project / "unpinned") == ONE
    assert _link(project) == shared
    assert not (project / "unpinned" / "lib").exists()


def test_pinning_an_ensemble_converts_its_python_again(project: Path) -> None:
    """ensemble.py's conversion was made from the shared copy; now the ensemble has its own."""
    assert _versions(project / "unpinned") == TWO
    pinned = (project / "a_pinned" / "ensemble.yaml").read_text()
    revision = next(line for line in pinned.splitlines() if "revision: " in line)
    ensemble = project / "unpinned" / "ensemble.yaml"
    ensemble.write_text(
        "\n".join(
            line + ("\n" + revision if "url: " in line else "") for line in ensemble.read_text().splitlines()
        )
        + "\n"
    )
    assert _versions(project / "unpinned") == ONE


def test_a_pinned_ensemble_doesnt_make_the_shared_copy(project: Path) -> None:
    """Without any copy yet, the pinned ensemble's goes in its folder, so the others don't use it."""
    assert _versions(project / "a_pinned") == ONE
    assert _link(project / "a_pinned").startswith(os.path.realpath(project / "a_pinned") + os.sep)
    assert not os.path.lexists(project / "tosca_repositories" / "lib")
    assert _versions(project / "unpinned") == TWO
    assert _versions(project / "a_pinned") == ONE


def test_a_pinned_ensemble_gets_its_version_while_the_shared_copy_is_dirty(project: Path) -> None:
    _versions(project / "unpinned")
    shared = Path(_link(project))
    (shared / "lib_module.py").write_text("VERSION = 'edited'\n")
    assert _versions(project / "a_pinned") == ONE
    assert (shared / "lib_module.py").read_text() == "VERSION = 'edited'\n"


def _exported_versions(project: Path, order: List[str]) -> Dict[str, Dict[str, str]]:
    """Export all of the project's deployments in one process, as `unfurl export --format deployments` does."""
    from unfurl.to_json import to_deployments

    (project / "unfurl.yaml").write_text(
        PROJECT
        + "ensembles:\n"
        + "".join(f"  - file: {name}/ensemble.yaml\n    environment: defaults\n" for name in order)
    )
    _forget_modules()
    local_env = LocalEnv(
        str(project), homePath="", can_be_empty=True, overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True)
    )
    db = to_deployments(local_env)
    exported: Dict[str, Dict[str, str]] = {}
    for path, deployment in zip(order, db["deployments"]):
        values = {}
        for name in ("from_yaml", "from_python"):
            type_name = deployment["ResourceTemplate"][name]["type"]
            schema = deployment["ResourceType"][type_name]["inputsSchema"]
            values[name] = schema["properties"]["version"]["default"]
        exported[path] = values
    return exported


@pytest.mark.parametrize("order", [["a_pinned", "unpinned"], ["unpinned", "a_pinned"]])
def test_exporting_all_deployments_uses_each_ensembles_copy(project: Path, order: List[str]) -> None:
    assert _versions(project / "unpinned") == TWO
    assert _versions(project / "a_pinned") == ONE
    shared, own = _link(project), _link(project / "a_pinned")
    copies = sorted(p.name for p in (project / "a_pinned").iterdir())
    assert _exported_versions(project, order) == {"a_pinned": ONE, "unpinned": TWO}
    # nothing cloned again, and the links are where they were
    assert sorted(p.name for p in (project / "a_pinned").iterdir()) == copies
    assert _link(project) == shared and _link(project / "a_pinned") == own
