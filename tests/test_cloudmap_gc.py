"""Collecting a cloudmap's orphaned dependencies."""

import json
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set, Tuple
import click
from click.testing import CliRunner
import pytest
from unfurl.__main__ import cli
import git
from unfurl.tosca_plugins.cloudmap_defs import (
    Artifact,
    RECORD_SECTIONS,
)
from unfurl.util import change_cwd
from unfurl.testing import init_project
from unfurl.cloudmap import (
    CloudMapDB,
)

from tests.cloudmap_utils import (
    MemoryStore,
    has_git_sync,
)

Sections = Dict[str, Dict[str, object]]

ROOT = "pkg:generic/root"
# a file in a repository the cloud map has no record of
PART = "git://e.com/parts.git#:part.yaml"
REPO = "git://e.com/r.git"
FILE = "git://e.com/r.git#:f.yaml"
COMP = "https://e.com/component"
SVC = "https://svc.e.com"
INST = "https://ci.e.com/runs/1"
APP = "App@e.com/r"
A = "git://e.com/parts.git#:a.yaml"
B = "git://e.com/parts.git#:b.yaml"


def dependent(
    metadata: Optional[Dict[str, Any]] = None, mark: str = "owners", **record: object
) -> Dict[str, object]:
    metadata = dict(metadata or {})
    discovery = {**(metadata.get("discovery") or {}), "dependent": mark}
    return {**record, "metadata": {**metadata, "discovery": discovery}}


def unmarked(**record: object) -> Dict[str, object]:
    return {**record, "metadata": {"title": "unmarked"}}


def a_type(name: str, **record: object) -> Dict[str, object]:
    return {"name": name, "kind": "component", **record}


def _owned_through(field: str) -> Callable[[bool], Tuple[Sections, str]]:
    """Each builds the sections with or without the ownership edge, and
    names the dependent record it owns."""
    cases: Dict[str, Callable[[bool], Tuple[Sections, str]]] = {
        "artifact contains": lambda edge: (
            {"artifacts": {ROOT: unmarked(contains={PART: None} if edge else {}), PART: dependent()}},
            PART,
        ),
        "component contains": lambda edge: (
            {
                "components": {COMP: unmarked(contains={PART: None} if edge else {})},
                "artifacts": {PART: dependent()},
            },
            PART,
        ),
        "type contains": lambda edge: (
            {
                "types": {"T": a_type("T", contains={PART: None} if edge else {})},
                "artifacts": {PART: dependent()},
            },
            PART,
        ),
        "artifact instantiates": lambda edge: (
            {
                "artifacts": {ROOT: unmarked(instantiates={COMP: None} if edge else {})},
                "components": {COMP: dependent()},
            },
            COMP,
        ),
        "instantiation instantiated": lambda edge: (
            {
                "instantiations": {
                    INST: unmarked(instantiated={"app": {SVC: None}} if edge else {})
                },
                "services": {SVC: dependent()},
            },
            SVC,
        ),
        "instantiated_by": lambda edge: (
            {
                "instantiations": {INST: unmarked()},
                "services": {SVC: dependent(instantiated_by={INST: None} if edge else {})},
            },
            SVC,
        ),
        "instantiation source": lambda edge: (
            {
                "artifacts": {ROOT: unmarked()},
                "instantiations": {INST: dependent(**({"source": ROOT} if edge else {}))},
            },
            INST,
        ),
        "type source": lambda edge: (
            {
                "artifacts": {ROOT: unmarked()},
                "types": {APP: dependent(**a_type(APP, **({"source": ROOT} if edge else {})))},
            },
            APP,
        ),
        "repository contains": lambda edge: (
            {
                "repositories": {
                    REPO: {"path": "r", **({"contains": {"f.yaml": None}} if edge else {})}
                },
                "artifacts": {FILE: dependent()},
            },
            FILE,
        ),
        "a type's namespace": lambda edge: (
            {
                "repositories": {REPO: {"path": "r"}} if edge else {},
                "types": {
                    APP + ":mod": dependent(mark="namespace", **a_type(APP + ":mod"))
                },
            },
            APP + ":mod",
        ),
        "a mirror's namespace": lambda edge: (
            {
                "repositories": {
                    "git://mirror.e.com/r.git": {
                        "path": "r",
                        **({"mirror_of": "https://e.com/r.git"} if edge else {}),
                    }
                },
                "types": {APP: dependent(mark="namespace", **a_type(APP))},
            },
            APP,
        ),
        "a component's namespace": lambda edge: (
            {
                "repositories": {REPO: {"path": "r"}} if edge else {},
                "components": {APP: dependent(mark="namespace")},
            },
            APP,
        ),
        "a file's repository": lambda edge: (
            {
                "repositories": {REPO: {"path": "r"}} if edge else {},
                "artifacts": {FILE: dependent(mark="namespace")},
            },
            FILE,
        ),
        "an instantiation's file": lambda edge: (
            {
                "repositories": {REPO: {"path": "r"}} if edge else {},
                "instantiations": {FILE: dependent(mark="namespace")},
            },
            FILE,
        ),
    }
    return cases[field]


OWNERSHIP_FIELDS = [
    "artifact contains",
    "component contains",
    "type contains",
    "artifact instantiates",
    "instantiation instantiated",
    "instantiated_by",
    "instantiation source",
    "type source",
    "repository contains",
    "a type's namespace",
    "a mirror's namespace",
    "a component's namespace",
    "a file's repository",
    "an instantiation's file",
]

# each leaves the dependent record it names with no owner
NOT_OWNERSHIP: Dict[str, Tuple[Sections, str]] = {
    "a reference": (
        {"artifacts": {ROOT: unmarked(references={PART: None}), PART: dependent()}},
        PART,
    ),
    "a dependency": (
        {"artifacts": {ROOT: unmarked(dependencies={"db": {PART: None}}), PART: dependent()}},
        PART,
    ),
    "another mention": (
        {"artifacts": {ROOT: {**unmarked(), "org.example.uses": PART}, PART: dependent()}},
        PART,
    ),
    "a type name": (
        {
            "artifacts": {ROOT: unmarked(instantiates={"app": {"Some.Type": None}})},
            "types": {"Some.Type": dependent(**a_type("Some.Type"))},
        },
        "Some.Type",
    ),
    "a plain source": (
        {
            "artifacts": {
                ROOT: unmarked(),
                PART: dependent(metadata={"discovery": {"sources": {ROOT: None}}}),
            }
        },
        PART,
    ),
    "an analysis": (
        {
            "artifacts": {
                ROOT: unmarked(),
                PART: dependent(
                    metadata={
                        "title": "part",
                        "discovery": {"sources": {ROOT: {"applied": ["metadata/title"]}}},
                    }
                ),
            }
        },
        PART,
    ),
    "a namespace, for a type with a source": (
        {
            "repositories": {REPO: {"path": "r"}},
            "types": {APP: dependent(**a_type(APP, source="pkg:generic/gone"))},
        },
        APP,
    ),
    "instantiated_by naming an artifact": (
        {
            "artifacts": {ROOT: unmarked()},
            "services": {SVC: dependent(instantiated_by={ROOT: None})},
        },
        SVC,
    ),
    "a file's repository, without contains": (
        {"repositories": {REPO: {"path": "r"}}, "artifacts": {FILE: dependent()}},
        FILE,
    ),
    "an ownership edge, for a namespace record": (
        {
            "artifacts": {ROOT: unmarked(instantiates={COMP: None})},
            "components": {COMP: dependent(mark="namespace")},
        },
        COMP,
    ),
    "contains naming what isn't a file": (
        {
            "artifacts": {
                ROOT: unmarked(contains={"pkg:generic/x": None}),
                "pkg:generic/x": dependent(),
            }
        },
        "pkg:generic/x",
    ),
    "itself": ({"artifacts": {PART: dependent(contains={PART: None})}}, PART),
}


class TestGarbageCollection:
    """``find_garbage`` and ``collect``: the records marked dependent that no
    record owns."""

    @pytest.fixture(autouse=True)
    def _memory_store(self, memory_store: MemoryStore) -> None:
        self.memory_store = memory_store

    def _db(self, sections: Sections) -> CloudMapDB:
        # in the order CloudMapDB writes them, which the git-sync store's
        # teardown check compares with
        record_types = {section: cls for cls, section in RECORD_SECTIONS}
        written = {
            section: {
                key: record_types[section](
                    **{"name" if section == "types" else "url": key, **data}
                ).asdict()
                for key, data in sorted(records.items())
            }
            for section, records in sections.items()
        }
        return self.memory_store({**CloudMapDB.make_empty_cloudmap(), **written})

    def _garbage(self, db: CloudMapDB) -> Set[str]:
        from unfurl.cloudmap.gc import find_garbage

        return {record.key for record in find_garbage(db)}

    @pytest.mark.parametrize("field", OWNERSHIP_FIELDS)
    def test_an_ownership_field_keeps_what_it_names(self, field: str) -> None:
        owned_through = _owned_through(field)
        sections, owned = owned_through(True)
        assert self._garbage(self._db(sections)) == set()
        sections, owned = owned_through(False)
        assert self._garbage(self._db(sections)) == {owned}

    @pytest.mark.parametrize("case", list(NOT_OWNERSHIP))
    def test_what_doesnt_own(self, case: str) -> None:
        sections, orphan = NOT_OWNERSHIP[case]
        assert self._garbage(self._db(sections)) == {orphan}

    def test_a_record_is_orphaned_only_when_no_owner_is_left(self) -> None:
        db = self._db(
            {
                "artifacts": {
                    "pkg:generic/a": unmarked(contains={PART: None}),
                    "pkg:generic/b": unmarked(instantiates={PART: None}),
                    PART: dependent(),
                }
            }
        )
        for owner in ("pkg:generic/a", "pkg:generic/b"):
            assert self._garbage(db) == set()
            found = db.get_artifact(owner)
            assert found
            db.delete_record(found)
        assert self._garbage(db) == {PART}

    def test_removal_repeats_until_nothing_is_orphaned(self) -> None:
        from unfurl.cloudmap.gc import collect

        db = self._db(
            {
                "artifacts": {
                    ROOT: unmarked(contains={A: None}),
                    A: dependent(contains={B: None}),
                    B: dependent(instantiates={COMP: None, SVC: None}),
                    # still owns the service
                    "pkg:generic/other": unmarked(instantiates={SVC: None}),
                    "pkg:generic/c": unmarked(),
                },
                "components": {COMP: dependent(instantiates={"pkg:generic/c": None})},
                "services": {SVC: dependent()},
            }
        )
        root = db.get_artifact(ROOT)
        assert root
        assert self._garbage(db) == set()
        root.contains = {}
        db.add_record(root)
        garbage = {A, B, COMP}
        assert self._garbage(db) == garbage
        assert {record.key for record in collect(db)} == garbage
        assert self._garbage(db) == set()
        assert {record.key for record in db.records()} == {
            ROOT,
            "pkg:generic/other",
            "pkg:generic/c",
            SVC,
        }

    def test_records_that_own_each_other_go_unless_reached(self) -> None:
        cycle = {A: dependent(contains={B: None}), B: dependent(contains={A: None})}
        db = self._db({"artifacts": cycle})
        assert self._garbage(db) == {A, B}
        reached = {**cycle, ROOT: unmarked(contains={B: None})}
        assert self._garbage(self._db({"artifacts": reached})) == set()

    def test_a_namespace_record_goes_with_its_repository(self) -> None:
        from unfurl.cloudmap.gc import collect

        db = self._db(
            {
                # a dependent repository a file of another repository owns
                "repositories": {REPO: dependent(path="r", contains={"f.yaml": None})},
                "artifacts": {
                    "git://e.com/root.git#:main.yaml": unmarked(contains={REPO: None}),
                    FILE: dependent(mark="namespace"),
                },
                "types": {APP: dependent(mark="namespace", **a_type(APP))},
                "components": {APP + ":c": dependent(mark="namespace")},
            }
        )
        # a repository isn't a file, so contains doesn't own it
        assert self._garbage(db) == {REPO, FILE, APP, APP + ":c"}
        db = self._db(
            {
                "repositories": {REPO: {"path": "r"}},
                "artifacts": {FILE: dependent(mark="namespace")},
                "types": {APP: dependent(mark="namespace", **a_type(APP))},
            }
        )
        assert self._garbage(db) == set()
        repository = db.get_repository(REPO)
        assert repository
        db.delete_record(repository)
        assert {record.key for record in collect(db)} == {FILE, APP}

    def test_a_version_belongs_to_its_record(self) -> None:
        from unfurl.cloudmap.gc import collect

        lib = "pkg:generic/lib"
        db = self._db(
            {
                "artifacts": {
                    lib: dependent(versions={"v1": {"instantiates": {COMP: None}}}),
                },
                "components": {COMP: dependent()},
            }
        )
        found = db.get_artifact(lib)
        assert found
        version = next(iter(found.versions.values())).url
        user = Artifact(url="pkg:generic/user", instantiates={("", version): None})
        db.add_record(user)
        # owning the version owns the record, and what its version owns
        assert self._garbage(db) == set()
        db.delete_record(user)
        assert {record.key for record in collect(db)} == {lib, COMP}
        assert list(db.records()) == []


@pytest.mark.parametrize(
    "section,key,derived",
    [
        ("artifacts", "git://h/r.git#:f.yaml", True),
        ("artifacts", "git://h/r.git#main:d/f.yaml", True),
        ("artifacts", "git://h/r.git#:f.yaml%23spec/t", True),
        ("artifacts", "git://h/r.git#v1:.", False),
        ("artifacts", "git://h/r.git#v1", False),
        ("artifacts", "git://h/r.git", False),
        ("artifacts", "git://h/{#x}", False),
        ("artifacts", "https://h/r.git#:f.yaml", False),
        ("artifacts", "pkg:generic/x", False),
        ("instantiations", "git://h/r.git#:f.yaml", True),
        ("services", "git://h/r.git#main:f.yaml", True),
        ("components", "git://h/r.git#:f.yaml", True),
        ("types", "App@h/o/r:mod", True),
        ("types", "App@h/o/r#v1", True),
        ("types", "tosca.nodes.Root", False),
        ("types", "App@", False),
        ("components", "App@h/o/r", True),
        ("services", "App@h/o/r", False),
        ("repositories", "git://h/r.git#:f.yaml", False),
    ],
)
def test_derived_key(section: str, key: str, derived: bool) -> None:
    from unfurl.cloudmap.provenance import derived_key

    assert derived_key(section, key) == derived


def test_a_derived_key_s_repository() -> None:
    from unfurl.cloudmap.provenance import namespace_repository

    assert namespace_repository("artifacts", "git://h/r#:f.yaml") == "git://h/r.git"
    assert namespace_repository("types", "App@h/o/r:mod#v1") == "git://h/o/r.git"


def test_true_loads_as_owners(tmp_path: Path) -> None:
    """A cloud map written when ``dependent`` was a boolean loads and
    validates, ``true`` as ``owners``, in both stores, versions included."""
    from tests.cloudmap_utils import open_git_sync_db

    path = tmp_path / "cloudmap.yaml"
    marked = {"metadata": {"discovery": {"dependent": True}}}
    document = {
        **CloudMapDB.make_empty_cloudmap(),
        "artifacts": {
            "pkg:generic/a": {**marked, "versions": {"v1": marked}},
            "pkg:generic/b": {"metadata": {"discovery": {"dependent": False}}},
        },
    }
    path.write_text(json.dumps(document))
    stores = [CloudMapDB(str(path), validate=True)]
    if has_git_sync():
        git_sync = open_git_sync_db(str(path), tmp_path / "db")
        assert not git_sync.invalid
        stores.append(git_sync)
    for db in stores:
        a = db.get_artifact("pkg:generic/a")
        assert a and a.metadata.discovery, type(db).__name__
        assert a.metadata.discovery.dependent == "owners", type(db).__name__
        version = next(iter(a.versions.values()))
        assert version.metadata.discovery and version.metadata.discovery.dependent == "owners"
        b = db.get_artifact("pkg:generic/b")
        assert b and not (b.metadata.discovery and b.metadata.discovery.dependent)


def test_collect_returns_only_what_it_removed(caplog: pytest.LogCaptureFixture) -> None:
    from unfurl.cloudmap.gc import collect

    dependent = {"metadata": {"discovery": {"dependent": True}}}
    db = CloudMapDB(
        "",
        contents={
            **CloudMapDB.make_empty_cloudmap(),
            # stored under a key other than the one its class gives it
            "artifacts": {"docker.io/library/nginx": dependent},
            # a type is its key's, whatever its name says
            "types": {"K": {"name": "N", "kind": "component", **dependent}},
        },
        validate=False,
    )
    assert [record.name for record in collect(db)] == ["K"]
    assert "couldn't remove Artifact" in caplog.text


def test_gc_on_the_command_line(tmp_path: Path) -> None:
    """``cloudmap gc`` on a configured cloudmap repository, and what it refuses."""
    runner = CliRunner()

    def gc(*args: str) -> Tuple[int, str]:
        result = runner.invoke(cli, ["--home", "", "cloudmap", "gc", *args])
        # rich-click styles its errors when GITHUB_ACTIONS is set
        output = click.unstyle(result.output)
        if isinstance(result.exception, SystemExit) or not result.exception:
            return result.exit_code, output
        return result.exit_code, output + repr(result.exception)

    with change_cwd(str(tmp_path)):
        code, output = gc("--dryrun")
        assert code == 2 and "no cloudmap repository is configured" in output, output

        upstream = git.Repo.init("cloudmap", initial_branch="main")
        orphan = {"metadata": {"discovery": {"dependent": True}}}
        artifacts = {"pkg:generic/kept": {"metadata": {"title": "kept"}}}

        def commit_upstream(**more: Dict[str, object]) -> None:
            artifacts.update(more)
            doc = {**CloudMapDB.make_empty_cloudmap(), "artifacts": artifacts}
            with open(tmp_path / "cloudmap" / "cloudmap.yaml", "w") as f:
                json.dump(doc, f)
            upstream.index.add(["cloudmap.yaml"])
            upstream.index.commit("a cloudmap")

        commit_upstream(**{"pkg:generic/orphan": orphan})
        init_project(
            runner,
            args=["init", "--mono", "--var", "vaultid", "", "project"],
            env=dict(UNFURL_HOME=""),
        )
        with change_cwd("project"):
            with open("unfurl.yaml", "w") as f:
                f.write(GC_PROJECT)
            code, output = gc()
            assert code == 2 and "gc needs --commit" in output

            code, output = gc("--dryrun")
            assert code == 0 and "would remove Artifact pkg:generic/orphan" in output
            if has_git_sync():
                commit_upstream(**{"pkg:generic/invalid": {"type": "not a map"}})
                code, output = gc("--dryrun")
                assert code == 1 and "git-sync rejected" in output, output
                del artifacts["pkg:generic/invalid"]
            # the clone pulls it
            commit_upstream(**{"pkg:generic/orphan2": orphan})
            code, output = gc("--commit")
            assert code == 0 and "removed Artifact pkg:generic/orphan2" in output, output
            clone = git.Repo("cloudmap")
            assert clone.remotes.origin.url.endswith("/cloudmap")
            message = str(clone.head.commit.message)
            assert message.startswith("Collect 2 orphaned dependencies: "), message
            with open("cloudmap/cloudmap.yaml") as f:
                assert "pkg:generic/orphan" not in f.read()
            code, output = gc("--dryrun")
            assert code == 0 and "nothing to collect" in output
            # the clone's commit isn't pushed, so it can't fast-forward to this
            commit_upstream(**{"pkg:generic/orphan3": orphan})
            code, output = gc("--dryrun")
            assert code == 1 and "fast-forward" in output, output

            with open("cloudmap/cloudmap.yaml", "a") as f:
                f.write("\n")
            code, output = gc("--dryrun")
            assert code == 1 and "uncommitted" in output, output


GC_PROJECT = """
apiVersion: unfurl/v1alpha1
kind: Project
environments:
  defaults:
    cloudmaps:
      repositories:
        cloudmap:
          url: file:../cloudmap
"""
