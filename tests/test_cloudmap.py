import json
import logging
import base64
import os
from pathlib import Path
import difflib
import io
from pprint import pformat
import re
from typing import Any, Callable, Dict, Iterator, List, Protocol, Sequence, Set, Tuple
import traceback
import click
from click.testing import CliRunner
import pytest
from unfurl.__main__ import cli
import git
from unfurl.tosca_plugins.cloudmap_defs import (
    Artifact,
    ArtifactMetadata,
    CloudType,
    CommonMetadata,
    Component,
    Discovery,
    EntitySchema,
    Instantiation,
    is_label,
    join_resource_url,
    Repository,
    RepositoryMetadata,
    TypeRefs,
    TypeRefConstraint,
    Service,
    UpstreamRef,
)
from unfurl.util import UnfurlError, change_cwd, API_VERSION
from unfurl.cloudmap.gitsync_db import SECTIONS, GitSyncCloudMapDB, open_cloudmap_db
from unfurl.logs import getLogger
from ruamel.yaml import YAML
from tests.utils import cloudmap_document, second_write_applied
from unfurl.repo import GitRepo, sanitize_url
from unfurl.testing import init_project, run_cmd, run_job_cmd
from functools import partial
from unittest.mock import Mock, patch
from unfurl.cloudmap.host import ReportedMetadata, ReportedRepository
from unfurl.cloudmap.provenance import ProvenanceTrackingContext
from unfurl.cloudmap import (
    CloudMap,
    Directory,
    GitlabManager,
    GithubManager,
    CloudMapDB,
)

OpenStore = Callable[[str], CloudMapDB]


class MemoryStore(Protocol):
    """Builds a store from an in-memory cloudmap document. ``unsaveable``,
    a reason, leaves a git-sync store out of the round trip on teardown."""

    def __call__(
        self, contents: Dict[str, object], validate: bool = False, *, unsaveable: str = ""
    ) -> CloudMapDB: ...


def _has_git_sync() -> bool:
    try:
        from unfurl import _rust
    except ImportError:
        return False
    return hasattr(_rust, "GitSyncDB")


@pytest.fixture(params=["python", "gitsync"])
def store_kind(request: pytest.FixtureRequest) -> str:
    """The store a test runs on."""
    if request.param == "gitsync" and not _has_git_sync():
        pytest.skip("built without the cloudmap-sync feature")
    return request.param


def _open_git_sync(path: str, db_dir: Path) -> GitSyncCloudMapDB:
    db = open_cloudmap_db(path, None, getLogger("unfurl"), db_dir=str(db_dir))
    # a failure with a new database falls back to CloudMapDB
    assert isinstance(db, GitSyncCloudMapDB), path
    return db


@pytest.fixture
def open_store(store_kind: str, tmp_path_factory: pytest.TempPathFactory) -> OpenStore:
    """Opens the cloudmap at a path with the store ``store_kind`` names: git-sync
    through ``open_cloudmap_db``, with a database for each file."""
    if store_kind == "python":
        return CloudMapDB
    db_dirs: Dict[str, Path] = {}

    def open_git_sync(path: str) -> CloudMapDB:
        if path not in db_dirs:
            db_dirs[path] = tmp_path_factory.mktemp("gitsync")
        return _open_git_sync(path, db_dirs[path])

    return open_git_sync


def _first_difference(want: object, got: object, where: str = "") -> str:
    """Where ``got`` first differs from ``want``, both parsed documents, with
    the two values there; "" if they're equal."""
    if isinstance(want, dict) and isinstance(got, dict):
        for key in [*want, *(k for k in got if k not in want)]:
            found = _first_difference(want.get(key), got.get(key), f"{where}[{key!r}]")
            if found:
                return found
        return ""
    if want == got:
        return ""
    return f"{where or 'document'}:\n  expected: {pformat(want)}\n  got:      {pformat(got)}"


_EMPTY_SECTION = re.compile(r"^\w+: \{\}\n", re.MULTILINE)


def _text_difference(want: str, got: str) -> str:
    """A diff from ``want`` to ``got``, two cloudmap files, without empty
    sections, which CloudMapDB drops and git-sync keeps; "" if they match."""
    want, got = (_EMPTY_SECTION.sub("", text) for text in (want, got))
    diff = difflib.unified_diff(want.splitlines(True), got.splitlines(True), "CloudMapDB", "git-sync")
    return "".join(diff)


def _saved_document(db: GitSyncCloudMapDB) -> Dict[str, object]:
    """``db``'s records and metadata as CloudMapDB would write them."""
    document: Dict[str, object] = {s: db._records_to_save(s) for s in SECTIONS}
    document["metadata"] = db.metadata
    return document


def _round_trip_failure(db: GitSyncCloudMapDB, path: str, db_dir: Path) -> str:
    """How ``db``'s records, saved and reopened from the same database, or the
    file git-sync saved, differ from them as CloudMapDB would write them, in
    value or, empty sections aside, in text."""
    db.save()
    want = _saved_document(db)
    reopened = _open_git_sync(path, db_dir)
    got = _saved_document(reopened)
    found = _first_difference(want, got)
    if found:
        return f"the reopened store differs at {found}"
    python = CloudMapDB(
        "", contents={**CloudMapDB.make_empty_cloudmap(), **want}, validate=False
    )
    python.save()
    written = io.StringIO()
    python.config.dump(written)
    as_python = {k: v for k, v in YAML(typ="safe").load(written.getvalue()).items() if v != {}}
    found = _first_difference(as_python, cloudmap_document(path))
    if found:
        return f"the file differs from CloudMapDB's at {found}"
    diff = _text_difference(written.getvalue(), Path(path).read_text())
    return diff and f"the file's text differs from CloudMapDB's:\n{diff}"


@pytest.fixture
def memory_store(
    store_kind: str,
    tmp_path_factory: pytest.TempPathFactory,
    request: pytest.FixtureRequest,
) -> Iterator[MemoryStore]:
    """Builds a store from an in-memory document: CloudMapDB from the
    document, as ``CloudMapDB("", contents=…)``, or git-sync from a file
    CloudMapDB's writer makes of it (``{}`` as ``make_empty_cloudmap()``). On
    teardown each git-sync store is saved, reopened and checked against
    itself and against what CloudMapDB writes for its records, value and
    text."""
    built: List[Tuple[GitSyncCloudMapDB, str, Path]] = []

    def build(
        contents: Dict[str, object], validate: bool = False, *, unsaveable: str = ""
    ) -> CloudMapDB:
        if store_kind == "python":
            return CloudMapDB("", contents=contents, validate=validate)
        directory = tmp_path_factory.mktemp("memory")
        path = directory / "cloudmap.yaml"
        python = CloudMapDB(
            "", contents=contents or CloudMapDB.make_empty_cloudmap(), validate=validate
        )
        written = io.StringIO()
        python.config.dump(written)
        path.write_text(written.getvalue())
        db = _open_git_sync(str(path), directory / "db")
        if not unsaveable:
            built.append((db, str(path), directory / "db"))
        return db

    yield build
    for db, path, db_dir in built:
        failure = _round_trip_failure(db, path, db_dir)
        if failure:
            pytest.fail(f"{request.node.nodeid}: {failure}", pytrace=False)


# The cloudmap `test_create` expects after syncing with the test provider, and
# the source the graph fixtures are derived from. Rebuild it by running
# `test_create` with $UNFURL_TEST_TMPDIR set and passing the resulting
# cloudmap.yaml to this file's __main__ block -- see its docstring.
EXPECTED_CLOUDMAP_FIXTURE = (
    Path(__file__).parent / "fixtures" / "expected_cloudmap.yaml"
)
expected_cloudmap = EXPECTED_CLOUDMAP_FIXTURE.read_text()

# A cloudmap covering how the graph resolves references, and the graphs of
# it that `cloudmap_graph_json` returns, regenerated by this file's __main__
# block. The Rust /cloudmap/graph is checked against them too.
GRAPH_CASES_FIXTURE = Path(__file__).parent / "fixtures" / "graph_cases_cloudmap.yaml"
GRAPH_CASES = [
    ("cloudmap_graph_cases.json", ""),
    (
        "cloudmap_graph_cases_template.json",
        "git://example.com/org/app.git#:ensemble-template.yaml",
    ),
]

def _capture_graph(db: CloudMapDB, start_url: str = "") -> str:
    """Capture cloudmap_graph_console output as plain text (no color/markup)."""
    from unfurl.reporting import cloudmap_graph_console
    from rich.console import Console
    from io import StringIO

    buf = StringIO()
    console = Console(file=buf, force_terminal=False, no_color=True, width=200)
    cloudmap_graph_console(db, start_url, console=console)
    return buf.getvalue()

def main():
    """Update this file in-place.

    Usage:
        python tests/test_cloudmap.py                  # regenerate expected graph outputs
        python tests/test_cloudmap.py cloudmap.yaml    # update expected_cloudmap.yaml from file contents

    To rebuild "expected_cloudmap" run test_create with $UNFURL_TEST_TMPDIR set, the cloudmap.yaml path will look like:
    $UNFURL_TEST_TMPDIR/tmpkjk37eir/project/cloudmap/cloudmap.yaml
    """
    import json
    import re
    import sys
    from pathlib import Path

    src = Path(__file__).read_text()

    if len(sys.argv) > 1:
        # `expected_cloudmap` is read from this fixture, so updating it is the
        # whole job -- no source rewriting needed.
        cloudmap_file = Path(sys.argv[1])
        EXPECTED_CLOUDMAP_FIXTURE.write_text(cloudmap_file.read_text())
        print(f"expected_cloudmap.yaml: updated from {cloudmap_file}")
        print("now re-run without arguments to regenerate the graph fixtures")
    else:
        # Regenerate expected graph outputs from expected_cloudmap
        fixture_dir = Path(__file__).parent / "fixtures"
        fixture_dir.mkdir(exist_ok=True)
        cloudmap_fixture = EXPECTED_CLOUDMAP_FIXTURE
        db = CloudMapDB(str(cloudmap_fixture))

        graphs = {
            "expected_full_graph": _capture_graph(db),
            "expected_artifact_graph": _capture_graph(
                db,
                "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template",
            ),
            "expected_dual_record_graph": _capture_graph(
                db,
                "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml",
            ),
        }

        # Regenerate JSON graph fixtures
        from unfurl.reporting import cloudmap_graph_json

        for name, start_url in [
            ("cloudmap_graph.json", None),
            (
                "cloudmap_graph_artifact.json",
                "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template",
            ),
            (
                "cloudmap_graph_dual.json",
                "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml",
            ),
        ]:
            result = cloudmap_graph_json(db, start_url)
            fixture_path = fixture_dir / name
            fixture_path.write_text(json.dumps(result, indent=2) + "\n")
            print(f"{name}: updated ({fixture_path})")

        cases_db = CloudMapDB(str(GRAPH_CASES_FIXTURE))
        for name, start_url in GRAPH_CASES:
            fixture_path = fixture_dir / name
            result = cloudmap_graph_json(cases_db, start_url)
            fixture_path.write_text(json.dumps(result, indent=2) + "\n")
            print(f"{name}: updated ({fixture_path})")

        for name, value in graphs.items():
            pattern = rf'({re.escape(name)} = """\\)\n.*?(?=""")'
            replacement = f'{name} = """\\\n{value}'
            src, count = re.subn(pattern, replacement, src, flags=re.DOTALL)
            status = "updated" if count else "NOT FOUND"
            print(f"{name}: {status}")

        Path(__file__).write_text(src)
        print(f"\nUpdated {Path(__file__).name}")


if __name__ == "__main__":
    main()

UNFURL_TEST_CLOUDMAP_URL = os.getenv("UNFURL_TEST_CLOUDMAP_URL")

# Mark to skip integration tests if UNFURL_TEST_CLOUDMAP_URL not set
skip_integration = pytest.mark.skipif(
    not UNFURL_TEST_CLOUDMAP_URL,
    reason="need UNFURL_TEST_CLOUDMAP_URL set to run integration test",
)


@pytest.mark.parametrize(
    "attrs, status",
    [
        ({"archived": False}, None),
        ({"archived": True}, "archived"),
        ({"archived": True, "marked_for_deletion_at": "2026-10-01"}, "deleted"),
        ({"archived": False, "marked_for_deletion_on": "2026-10-01"}, "deleted"),
        ({}, None),
    ],
)
def test_gitlab_project_status(attrs, status):
    import gitlab
    from gitlab.v4.objects import Project
    from unfurl.cloudmap.gitlab import _project_status

    manager = gitlab.Gitlab("https://gitlab.example.com").projects
    assert _project_status(Project(manager, {"id": 1, **attrs})) == status


def test_is_label():
    # labels: word chars, '-', '.'
    assert is_label("web")
    assert is_label("Database")
    assert is_label(".gitlab-ci.yml")  # dotted file names look like labels
    assert is_label("software.Nginx")
    # not labels: urls, paths, global type ids (contain ':' '/' '@')
    assert not is_label("")
    assert not is_label("git://example.com/repo.git")
    assert not is_label("pkg:oci/nginx")
    assert not is_label("ensemble/ensemble.yaml")
    assert not is_label("CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle")


def _schema_properties(node: dict, defs: dict) -> list:
    """Property names of a schema node in declaration order, expanding ``allOf``
    and skipping deprecated properties.

    A ``$ref`` branch contributes the referenced definition's properties at the
    position the branch appears in.
    """
    names = [
        name
        for name, prop in node.get("properties", {}).items()
        if not prop.get("deprecated")
    ]
    for branch in node.get("allOf", []):
        if "$ref" in branch and "properties" not in branch:
            branch = defs[branch["$ref"].rsplit("/", 1)[-1]]
        names += [n for n in _schema_properties(branch, defs) if n not in names]
    return names


def test_old_list_form_sources_say_how_to_convert(caplog):
    # what a server still holding them sends a proxy, which loads unvalidated:
    # the record is skipped, and the log says how to convert it
    doc = CloudMapDB.make_empty_cloudmap()
    doc["artifacts"] = {
        "pkg:generic/x": {"metadata": {"discovery": {"sources": ["https://e.com/api"]}}}
    }
    db = CloudMapDB("", contents=doc, validate=False)
    assert db.get_record("artifacts", "pkg:generic/x") is None
    assert "make each URL a key" in caplog.text


def test_record_discovery_source():
    """Stamping is idempotent, additive, and merges the record it replaces."""
    from unfurl.cloudmap.provenance import (
        discovery_sources,
        record_discovery_source,
    )

    artifact = Artifact(url="pkg:oci/x")
    assert discovery_sources(artifact) == [], "no discovery metadata yet"

    record_discovery_source(artifact, "https://example.com/a")
    record_discovery_source(artifact, "https://example.com/a")
    assert discovery_sources(artifact) == ["https://example.com/a"], "idempotent"

    record_discovery_source(artifact, "https://example.com/b")
    assert discovery_sources(artifact) == [
        "https://example.com/a",
        "https://example.com/b",
    ], "a record can be discovered from several places"

    # An analyzer that rebuilds a record from scratch (create_oci_artifact
    # assigns a fresh Discovery) must not drop what other analyzers recorded.
    rebuilt = Artifact(
        url="pkg:oci/x",
        metadata=ArtifactMetadata(
            discovery=Discovery(sources={"https://registry.example.com/v2/x": None})
        ),
    )
    record_discovery_source(rebuilt, "https://example.com/a", previous=artifact)
    assert discovery_sources(rebuilt) == [
        "https://registry.example.com/v2/x",
        "https://example.com/a",
        "https://example.com/b",
    ]

    # Skipping the source must not skip the merge: an artifact rebuilt from
    # scratch (create_oci_artifact assigns a fresh Discovery) still has to
    # keep what other analyzers recorded, or a sweep could never find it
    # again.
    readded = Artifact(
        url="pkg:oci/x",
        metadata=ArtifactMetadata(
            discovery=Discovery(sources={"https://registry.example.com/v2/x": None})
        ),
    )
    record_discovery_source(readded, "pkg:oci/x", previous=artifact)
    assert discovery_sources(readded) == [
        "https://registry.example.com/v2/x",
        "https://example.com/a",
        "https://example.com/b",
    ], "the record's own url is skipped, the inherited sources are not"

    # A url the record already names isn't worth recording: neither the
    # record itself nor a file inside it (the repository didn't come *from*
    # its own file -- it contains it).
    repository = Repository(url="git://example.com/r.git", path="r")
    record_discovery_source(repository, "git://example.com/r.git#:f.yaml")
    record_discovery_source(repository, "git://example.com/r.git")
    assert discovery_sources(repository) == []
    assert "metadata" not in repository.asdict()

    # metadata is always coerced to the record's own subclass, so stamping
    # works the same on every record type.
    record_discovery_source(repository, "https://example.com/api/r")
    assert isinstance(repository.metadata, RepositoryMetadata)
    assert repository.asdict()["metadata"] == {
        "discovery": {"sources": {"https://example.com/api/r": None}}
    }


def test_dataclass_field_order_matches_schema():
    """The dataclasses and the JSON Schema must declare fields in the same order.

    ``CloudMapDB.save()`` writes each record via ``asdict()``, so the dataclass
    order is the order records land in on disk. The Rust writer derives its
    canonical order from the schema instead (``DataFormat::field_order``), so
    the two agreeing is what keeps a record from being rewritten end to end
    every time the other tool touches it.
    """
    import dataclasses
    import json
    from pathlib import Path

    from unfurl.tosca_plugins import cloudmap_defs

    schema = json.loads(
        (
            Path(cloudmap_defs.__file__).parents[1] / "cloudmap" / "cloudmap-schema.json"
        ).read_text()
    )
    defs = schema.get("$defs") or schema["definitions"]

    pairs = [
        (Repository, defs["repository"]),
        (Artifact, defs["artifact"]),
        (Component, defs["component"]),
        (Service, defs["service"]),
        (Instantiation, defs["instantiation"]),
        (CloudType, defs["type"]),
        (CommonMetadata, defs["metadata"]),
        (Discovery, defs["discovery"]),
        # metadata subclasses, defined inline where they're used
        (ArtifactMetadata, defs["artifact"]["allOf"][1]["properties"]["metadata"]),
        (RepositoryMetadata, defs["repository"]["properties"]["metadata"]),
        (UpstreamRef, defs["upstreamRef"]),
    ]
    for dataclass, node in pairs:
        # `url` is the record's key, never written into the value.
        fields = [f.name for f in dataclasses.fields(dataclass) if f.name != "url"]
        assert fields == _schema_properties(node, defs), dataclass.__name__


def test_typed_urls_fromdict_and_asdict():
    tr = TypeRefs({"software.Nginx": {"version": "1.25"}})

    # 1. plain url form: url -> ("", url)
    d = TypeRefs.urls_fromdict({"git://example.com/repo.git": tr})
    assert d == {("", "git://example.com/repo.git"): tr}
    assert TypeRefs.urls_asdict(d) == {"git://example.com/repo.git": tr.asdict()}

    # 2. label with a plain typeRefs map (keys are type names) -> (label, "")
    d = TypeRefs.urls_fromdict({"Database": {"PostgresDB@ns/x": None}})
    assert d == {("Database", ""): TypeRefs({"PostgresDB@ns/x": None})}
    assert TypeRefs.urls_asdict(d) == {"Database": {"PostgresDB@ns/x": None}}

    # 3. label with a nested {url: typeRefs} map -> (label, url) per nested url
    d = TypeRefs.urls_fromdict({"the_db": {"git://example.com/db.git": None}})
    assert d == {("the_db", "git://example.com/db.git"): TypeRefs(None)}
    assert TypeRefs.urls_asdict(d) == {"the_db": {"git://example.com/db.git": None}}

    # 4. keys_are_urls=True: skip is_label, dotted file names stay url-parts
    d = TypeRefs.urls_fromdict(
        {".gitlab-ci.yml": {"cloudmap.artifacts.GitLabPipeline": None}},
        keys_are_urls=True,
    )
    assert d == {
        ("", ".gitlab-ci.yml"): TypeRefs({"cloudmap.artifacts.GitLabPipeline": None})
    }

    # 5. already-normalized (tuple keys) pass through unchanged
    tuple_keyed = {("lbl", "git://example.com/x.git"): tr}
    assert TypeRefs.urls_fromdict(tuple_keyed) == tuple_keyed


def test_normalize_url():
    # _normalize_url returns (cloudmap_url, key, path)
    normalize = CloudMapDB._normalize_url

    # json pointer fragment form
    assert normalize("#/services/https:~1~1example.com~1", "services") == (
        "",
        "https://example.com/",
        [],
    )
    assert normalize("#/artifacts/foo", "services") == ("", "#/artifacts/foo", [])
    # the keys after the record key are a path into the record
    assert normalize("#/services/blah/blah", "services") == ("", "blah", ["blah"])
    assert normalize("#/services/blah/a~1b/c", "services") == (
        "",
        "blah",
        ["a/b", "c"],
    )

    # opaque-key shorthand: first key has a ":" or "@" so the rest is the key
    assert normalize("service:https://example.com/", "services") == (
        "",
        "https://example.com/",
        [],
    )
    assert normalize("instantiation:https:foo.com/path#version", "instantiations") == (
        "",
        "https:foo.com/path#version",
        [],
    )
    assert normalize("type:Odoo@unfurl.cloud/onecommons/blueprints/odoo", "types") == (
        "",
        "Odoo@unfurl.cloud/onecommons/blueprints/odoo",
        [],
    )
    assert normalize("artifact:pkg:oci:docker.io/library/nginx", "artifacts") == (
        "",
        "pkg:oci:docker.io/library/nginx",
        [],
    )
    # percent-encoding in an opaque key is significant, don't decode it
    assert normalize(
        "artifact:git://example.com/foo.git#:ensemble-template.yaml%23spec/service_template",
        "artifacts",
    ) == (
        "",
        "git://example.com/foo.git#:ensemble-template.yaml%23spec/service_template",
        [],
    )

    # undelimited keys are percent-decoded
    assert normalize("component:Database", "components") == ("", "Database", [])
    assert normalize("component:a%2Fb", "components") == ("", "a/b", [])

    # delimited keys are used verbatim
    assert normalize("service:[https://x]", "services") == ("", "https://x", [])
    assert normalize("service:[https://x]/path", "services") == (
        "",
        "https://x",
        ["path"],
    )
    assert normalize("instantiation:foo/instantiated", "instantiations") == (
        "",
        "foo",
        ["instantiated"],
    )
    # nested brackets: the closing "]" is the one matching the opening "["
    assert normalize("component:[instantiation:[https://x]/foo]", "components") == (
        "",
        "instantiation:[https://x]/foo",
        [],
    )
    # the two equivalent forms in the schema reference resolve the same way
    expected = (
        "",
        "https://pipeline.com/myrepo/34",
        ["instantiated", "component:mycomponent@example.org:foo"],
    )
    assert (
        normalize(
            "#/instantiations/https:~1~1pipeline.com~1myrepo~134/instantiated/component:mycomponent@example.org:foo",
            "instantiations",
        )
        == expected
    )
    assert (
        normalize(
            "instantiation:[https://pipeline.com/myrepo/34]/instantiated/[component:mycomponent@example.org:foo]",
            "instantiations",
        )
        == expected
    )

    # the cloudmap document containing the record can be named explicitly
    assert normalize("cloudmap:[file:cm.yaml]:service:[https://x]", "services") == (
        "file:cm.yaml",
        "https://x",
        [],
    )
    assert normalize(
        "cloudmap:[git://github.com/cloudmap.git#:cloudmap.yaml]:service:https://x/1.2",
        "services",
    ) == ("git://github.com/cloudmap.git#:cloudmap.yaml", "https://x/1.2", [])
    # omitting it means this cloudmap
    assert normalize("cloudmap:service:[https://x]/path", "services") == (
        "",
        "https://x",
        ["path"],
    )

    # record type must match the section we're looking in
    assert normalize("artifact:x@y", "services") == ("", "artifact:x@y", [])
    assert normalize("bogus:x@y", "services") == ("", "bogus:x@y", [])
    assert normalize("cloudmap:[file:cm.yaml]:artifact:x@y", "services") == (
        "",
        "cloudmap:[file:cm.yaml]:artifact:x@y",
        [],
    )
    # not a pseudo-url at all
    assert normalize("pkg:oci:docker.io/library/nginx", "artifacts") == (
        "",
        "pkg:oci:docker.io/library/nginx",
        [],
    )
    assert normalize("https://example.com/", "services") == (
        "",
        "https://example.com/",
        [],
    )
    assert normalize("service:", "services") == ("", "service:", [])

    # malformed references are left alone
    for malformed in (
        "service:[https://x",  # missing the matching "]"
        "service:[https://x]junk",  # trailing characters after a delimited key
        "service:[https://x]/",  # trailing "/"
        "service:foo//bar",  # empty key
        "service:[]",  # empty delimited key
        "service:fo[o",  # undelimited bracket
        "cloudmap:[file:cm.yaml:service:x",  # unterminated cloudmap url
        "cloudmap:[file:cm.yaml]service:x",  # missing ":" after the cloudmap url
        "cloudmap:[]:service:x",  # empty cloudmap url
    ):
        assert normalize(malformed, "services") == ("", malformed, [])


def test_get_record_by_pseudo_url(tmp_path, open_store: OpenStore):
    cloudmap_path = tmp_path / "cloudmap.yaml"
    cloudmap_path.write_text(expected_cloudmap)
    db = open_store(str(cloudmap_path))

    repo_url = "git://unfurl.cloud/feb20a/dashboard.git"
    assert db.get_repository("repository:" + repo_url) is db.repositories[repo_url]

    artifact_url = "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template"
    assert db.get_artifact("artifact:" + artifact_url) is db.artifacts[artifact_url]

    service_url = "https://example.com/oodo"
    assert db.get_service("service:" + service_url) is db.services[service_url]

    inst_url = "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml"
    assert (
        db.get_instantiation("instantiation:" + inst_url) is db.instantiations[inst_url]
    )

    type_name = "Odoo@unfurl.cloud/onecommons/blueprints/odoo"
    assert db.get_type("type:" + type_name) is db.types[type_name]
    # a plain (label-like) key
    relationship = "unfurl.relationships.ConnectsTo.AWSAccount"
    assert db.get_type("type:" + relationship) is db.types[relationship]
    # unprefixed keys still work
    assert db.get_type(type_name) is db.types[type_name]
    assert db.get_service(service_url) is db.services[service_url]
    # wrong record type doesn't resolve
    assert db.get_service("artifact:" + service_url) is None
    # a key path into the record is ignored, the record itself is returned
    assert (
        db.get_service(f"service:[{service_url}]/endpoints") is db.services[service_url]
    )


def test_get_record_by_cloudmap_url(tmp_path, open_store: OpenStore):
    cloudmap_path = tmp_path / "cloudmap.yaml"
    cloudmap_path.write_text(expected_cloudmap)
    db = open_store(str(cloudmap_path))
    assert db.path == str(cloudmap_path)

    service_url = "https://example.com/oodo"
    service = db.services[service_url]
    type_name = "Odoo@unfurl.cloud/onecommons/blueprints/odoo"

    def get_service(cloudmap_url: str):
        return db.get_service(f"cloudmap:[{cloudmap_url}]:service:{service_url}")

    # this cloudmap, named as a path or a file: url, absolute or relative to it
    assert get_service(str(cloudmap_path)) is service
    assert get_service("file:" + str(cloudmap_path)) is service
    assert get_service(cloudmap_path.as_uri()) is service
    assert get_service("cloudmap.yaml") is service
    assert get_service("file:cloudmap.yaml") is service
    assert get_service("file:./cloudmap.yaml") is service
    assert get_service(f"file:../{tmp_path.name}/cloudmap.yaml") is service
    # the directory containing it
    assert get_service(str(tmp_path)) is service
    assert get_service("file:.") is service
    assert (
        db.get_type(f"cloudmap:[{cloudmap_path}]:type:{type_name}")
        is db.types[type_name]
    )

    # another cloudmap document
    assert get_service("file:other.yaml") is None
    assert get_service(str(tmp_path / "sub" / "cloudmap.yaml")) is None
    assert get_service("git://github.com/cloudmap.git#:cloudmap.yaml") is None
    assert get_service("https://example.com/cloudmap.yaml") is None
    # a bare fragment or query isn't a document url
    assert get_service("#foo") is None
    assert get_service("?q") is None
    assert db.get_type(f"cloudmap:[file:other.yaml]:type:{type_name}") is None

    # a "file:" url percent-encodes what a bare path spells out
    spaced_path = tmp_path / "my map.yaml"
    spaced_path.write_text(expected_cloudmap)
    spaced = open_store(str(spaced_path))
    for cloudmap_url in (spaced_path.as_uri(), "file:my%20map.yaml", "my map.yaml"):
        assert (
            spaced.get_service(f"cloudmap:[{cloudmap_url}]:service:{service_url}")
            is not None
        )

    # a cloudmap that wasn't loaded from a file only matches the empty url
    in_memory = CloudMapDB("", contents=db.db, validate=False)
    assert not in_memory.path
    assert in_memory.get_service(f"service:{service_url}") is not None
    assert (
        in_memory.get_service(f"cloudmap:[cloudmap.yaml]:service:{service_url}") is None
    )

    # given contents, the path is just where the cloudmap came from -- it can
    # be relative (e.g. a path in a repository, as the server passes) and the
    # file it names is never read
    with change_cwd(str(tmp_path)):
        preloaded = CloudMapDB("cloudmap.yaml", contents=db.db, validate=False)
        assert preloaded.path == "cloudmap.yaml"
        for cloudmap_url in ("cloudmap.yaml", "file:cloudmap.yaml", "file:."):
            ref = f"cloudmap:[{cloudmap_url}]:service:{service_url}"
            assert preloaded.get_service(ref) is not None
        ref = f"cloudmap:[other.yaml]:service:{service_url}"
        assert preloaded.get_service(ref) is None
        # the file at that path exists but isn't loaded
        empty = CloudMapDB("cloudmap.yaml", contents=CloudMapDB.make_empty_cloudmap())
        assert not empty.services and not empty.repositories


# XXX more tests:
# add readonly public test of --import (doesn't need UNFURL_TEST_CLOUDMAP_URL)
# add local test: unfurl cloudmap --sync local --clone-root local-repos
# add commit in local repo and add a project to upstream cloudmap
# verify that sync updates testProvider properly (and delete the created project)

unfurl_yaml = """
apiVersion: unfurl/v1alpha1
kind: Project
environments:
  defaults:
    repositories:
      cloudmap:
        # this is needed for the configurator
        # we need the "#:." make it clear this is a git url
        url: file:../cloudmap#:.
    cloudmaps:
      repositories:
        cloudmap:
          # the other tests need a regular file url, luckily we can set url here too
          url: file:../cloudmap
          clone_root: ../repos
      hosts:
        testProvider:
          type: gitlab
          url:
            get_env: UNFURL_TEST_CLOUDMAP_URL
          canonical_url: https://unfurl.cloud
"""

ensemble_yaml = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      CloudMapExporter:
        derived_from: tosca.nodes.Root
        interfaces:
          Standard:
            operations:
              configure:
                implementation: CloudMap
                inputs:
                  host:
                    url:
                      get_env: UNFURL_TEST_CLOUDMAP_URL
                  cloudmap: cloudmap
                  namespace: feb20a

    topology_template:
      node_templates:
        cloudmap_exporter:
          type: CloudMapExporter
"""

SAVE_TMP = os.getenv("UNFURL_TEST_TMPDIR")

@pytest.fixture(scope="module")
def runner():
    runner = CliRunner()
    with runner.isolated_filesystem(SAVE_TMP) as test_dir:
        if SAVE_TMP:
            print("saving to", test_dir)
        os.system("git init cloudmap")
        with change_cwd("cloudmap"):
            with open("README", "w") as foo:
                foo.write("empty")
            os.system("git add README")
            os.system("git commit -m'initial commit'")
            # switch branches so we can push to main later
            os.system("git checkout -b ignore")

        os.makedirs("repos")
        init_project(
            runner,
            args=["init", "--mono", "--var", "vaultid", "", "project"],
            env=dict(UNFURL_HOME=""),
        )
        with change_cwd("project"):
            # Create a mock deployment
            with open("unfurl.yaml", "w") as f:
                f.write(unfurl_yaml)

            yield runner


def _without_std_refs(cloudmap: str) -> str:
    """The cloudmap without std's branches and tags, which change as std is developed."""
    yaml = YAML()
    doc = yaml.load(cloudmap)
    std = doc["repositories"]["git://unfurl.cloud/onecommons/std.git"]
    del std["branches"], std["tags"]
    out = io.StringIO()
    yaml.dump(doc, out)
    return out.getvalue()


@skip_integration
def test_create(runner: CliRunner, caplog):
    run_cmd(
        runner,
        ["--home", ""]
        + "cloudmap --commit --sync testProvider --namespace feb20a".split(),
        print_result=True,
    )
    with change_cwd("cloudmap"):
        with open("cloudmap.yaml") as f:
            cloudmap = f.read()
            assert _without_std_refs(cloudmap) == _without_std_refs(expected_cloudmap)
        assert not os.system("git push origin main")

    assert "importing group feb20a" in caplog.text
    assert "importing group feb20a/feb20b" in caplog.text
    assert "syncing to feb20a" in caplog.text
    assert (
        "committed: Update hosts/testProvider with latest from testProvider/feb20a"
        in caplog.text
    )
    assert 'nothing to commit for "synced to testProvider"' in caplog.text


@skip_integration
def test_sync(runner, caplog):
    # run again, should be a no op
    run_cmd(
        runner,
        ["--home", ""]
        + "cloudmap --sync testProvider --commit --namespace feb20a".split(),
    )
    assert UNFURL_TEST_CLOUDMAP_URL
    for msg in [
        "found git repo git://unfurl.cloud/feb20a/dashboard.git",
        'nothing to commit for "Update hosts/testProvider with latest from testProvider/feb20a"',
        "syncing to feb20a",
        f"skipping push: no change detected on branch testProvider/main for {sanitize_url(UNFURL_TEST_CLOUDMAP_URL)}/feb20a/dashboard.git",
        'nothing to commit for "synced to testProvider"',
    ]:
        assert msg in caplog.text


def _cloudmap_on(host_branch: str, commit: bool) -> CloudMap:
    """A cloudmap whose host branch is ``host_branch``, the source branch if
    empty."""
    db = CloudMapDB("", contents=CloudMapDB.make_empty_cloudmap())
    return CloudMap(None, host_branch, commit=commit, db=db)


@pytest.mark.parametrize(
    "host_branch, commit, refused",
    [("hosts/h", False, True), ("hosts/h", True, False), ("", False, False)],
)
def test_a_sync_through_a_host_branch_needs_commit(
    host_branch: str, commit: bool, refused: bool
):
    cloud_map = _cloudmap_on(host_branch, commit)
    with patch.object(CloudMap, "from_host", return_value=False) as from_host, patch.object(
        CloudMap, "to_host", return_value=False
    ) as to_host:
        if refused:
            with pytest.raises(UnfurlError, match="needs --commit"):
                cloud_map.sync(Mock())
            from_host.assert_not_called()
        else:
            cloud_map.sync(Mock())
            to_host.assert_called_once()


@pytest.mark.parametrize(
    "args, refused",
    [
        (["--sync", "h"], True),
        (["--import", "h", "--export", "h"], True),
        (["--sync", "h", "--commit"], False),
        (["--import", "h"], False),
        (["--export", "h"], False),
    ],
)
def test_the_cli_syncs_through_a_host_branch_only_with_commit(
    tmp_path: Path, monkeypatch, args: List[str], refused: bool
):
    monkeypatch.chdir(tmp_path)
    cloud_map = _cloudmap_on("hosts/h", "--commit" in args)
    with patch.object(
        CloudMap, "get_host", return_value=Mock(host_branch="hosts/h")
    ), patch.object(CloudMap, "from_name", return_value=cloud_map), patch.object(
        CloudMap, "from_host", return_value=False
    ) as from_host, patch.object(CloudMap, "to_host", return_value=False):
        result = CliRunner().invoke(cli, ["--home", "", "cloudmap", *args])
    if refused:
        assert result.exit_code != 0
        assert "needs --commit" in str(result.exception)
        from_host.assert_not_called()
    else:
        assert result.exit_code == 0, result.output


@skip_integration
def test_configurator(runner, caplog):
    """Test using CloudMapConfigurator from an ensemble"""
    assert UNFURL_TEST_CLOUDMAP_URL
    # run configurator (exports to cloud)
    with open("ensemble.yaml", "w") as f:
        f.write(ensemble_yaml)

    result, job, summary = run_job_cmd(
        runner,
        ["--home", "", "deploy", "ensemble.yaml"],
    )
    expected = {
        "job": {
            "id": "A01110000000",
            "status": "ok",
            "total": 1,
            "ok": 1,
            "error": 0,
            "unknown": 0,
            "skipped": 0,
            "changed": 1,
        },
        "outputs": {},
        "tasks": [
            {
                "status": "ok",
                "target": "cloudmap_exporter",
                "operation": "configure",
                "template": "cloudmap_exporter",
                "type": "CloudMapExporter",
                "targetStatus": "ok",
                "targetState": "configured",
                "changed": True,
                "configurator": "unfurl.cloudmap.CloudMapConfigurator",
                "priority": "required",
                "reason": "add",
            }
        ],
    }
    assert summary == expected
    result, job, summary = run_job_cmd(
        runner,
        ["--home", "", "deploy", "ensemble.yaml"],
    )
    # no change
    expected["job"]["id"] = "A01110GC0000"
    expected["job"]["changed"] = 0
    expected["job"]["ok"] = 0
    expected["job"]["skipped"] = 1
    expected["tasks"][0]["reason"] = "reconfigure"
    expected["tasks"][0]["status"] = None
    expected["tasks"][0]["changed"] = False
    assert summary == expected


expected_types_cloudmap = f"""apiVersion: {API_VERSION}
kind: CloudMap
repositories:
  git://unfurl.cloud/onecommons/blueprints/cronicle.git:
    path: onecommons/blueprints/cronicle
    name: Cronicle
    protocols:
    - https
    - ssh
    internal_id: '504'
    project_url: https://unfurl.cloud/onecommons/blueprints/cronicle
    metadata:
      description: A simple, distributed task scheduler and runner with a web based
        UI.
      issues_url: https://unfurl.cloud/onecommons/blueprints/cronicle/-/issues
      homepage_url: https://unfurl.cloud/onecommons/blueprints/cronicle
      thumbnail_url: https://unfurl.cloud/onecommons/blueprints/cronicle/-/avatar
    default_branch: main
    branches:
      main: c927e49f0fa1bc6c957cc16ca9d554b46d1abe73
    tags:
      v1.0.0: c927e49f0fa1bc6c957cc16ca9d554b46d1abe73
      v0.1.0: 2f9288e491d47ab0d976c135a5a17475bc9c746a
    contains:
      ensemble-template.yaml#spec/service_template:
        {EntitySchema.CloudBlueprint}:
artifacts:
  git://unfurl.cloud/onecommons/blueprints/cronicle.git#:ensemble-template.yaml%23spec/service_template:
    type:
      {EntitySchema.CloudBlueprint}:
    contains:
      pkg:oci/cronicle?repository_url=docker.io/soulteary:
    instantiates:
      cronicle:
        CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle:
    metadata:
      description: A simple, distributed task scheduler and runner with a web based
        UI.
      title: Cronicle
      version: '0.1'
      thumbnail_url: https://unfurl.cloud/onecommons/blueprints/cronicle/-/avatar
types:
  CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle:
    name: CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle
    kind: component
    metadata:
      title: CronicleApp
      discussion_url: https://unfurl.cloud/onecommons/blueprints/cronicle/-/issues/1
    extends:
    - CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle
    - unfurl.nodes.WebApp@unfurl.cloud/onecommons/std:generic_types
    - WebApp@unfurl.cloud/onecommons/std:generic_types
    - _ContainerAppBase@unfurl.cloud/onecommons/std:generic_types
    - App@unfurl.cloud/onecommons/std:generic_types
    - tosca.nodes.Root
    - tosca.capabilities.Node
    - tosca.capabilities.Root
"""


@pytest.mark.skipif(GithubManager is None, reason="PyGithub not installed")
class TestGithubManager:
    """Unit tests for GithubManager using mock GitHub API objects."""

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_init_github_com(self, mock_auth, mock_github_class):
        """Test GithubManager initialization with github.com."""
        config = {
            "type": "github",
            "url": "https://github.com",
            "password": "test_token_123",
        }

        manager = GithubManager("test_github", config)

        assert manager.name == "test_github"
        assert manager.hostname == "github.com"
        assert manager.token == "test_token_123"
        assert manager.base_url == "https://github.com"
        mock_auth.Token.assert_called_once_with("test_token_123")
        mock_github_class.assert_called_once()

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_init_github_enterprise(self, mock_auth, mock_github_class):
        """Test GithubManager initialization with GitHub Enterprise."""
        config = {
            "type": "github",
            "url": "https://github.company.com",
            "password": "enterprise_token",
        }

        manager = GithubManager("test_enterprise", config)

        assert manager.hostname == "github.company.com"
        assert manager.base_url == "https://github.company.com"
        # Verify Enterprise API endpoint was used
        call_kwargs = mock_github_class.call_args[1]
        assert call_kwargs["base_url"] == "https://github.company.com/api/v3"

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_has_repository_github_url(self, mock_auth, mock_github_class):
        """Test has_repository identifies GitHub repos correctly."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}
        manager = GithubManager("test", config)

        repo = Repository(
            name="test-repo",
            url="git://github.com/user/test-repo.git",
            path="user/test-repo",
            initial_revision="",
            protocols=["https"],
            default_branch="main",
        )

        assert manager.has_repository(repo)

        repo2 = Repository(
            name="test-repo",
            url="git://gitlab.com/user/test-repo.git",
            path="user/test-repo",
            initial_revision="",
            protocols=["https"],
            default_branch="main",
        )

        assert not manager.has_repository(repo2)

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_github_repository_to_repository(self, mock_auth, mock_github_class):
        """Test conversion from PyGithub Repository to cloudmap Repository."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}
        manager = GithubManager("test", config)

        # Mock PyGithub Repository object
        mock_repo = Mock()
        mock_repo.name = "test-repo"
        mock_repo.full_name = "testuser/test-repo"
        mock_repo.description = "Test repository"
        mock_repo.private = False
        mock_repo.archived = False
        mock_repo.clone_url = "https://github.com/testuser/test-repo.git"
        mock_repo.ssh_url = "git@github.com:testuser/test-repo.git"
        mock_repo.html_url = "https://github.com/testuser/test-repo"
        mock_repo.default_branch = "main"
        mock_repo.homepage = "https://example.com"
        mock_repo.get_topics.return_value = ["python", "testing"]
        mock_repo.id = 12345

        # Mock license
        mock_license = Mock()
        mock_license.spdx_id = "MIT"
        mock_repo.license = mock_license

        # Mock owner
        mock_owner = Mock()
        mock_owner.login = "testuser"
        mock_repo.owner = mock_owner
        mock_repo.has_issues = True

        # Mock branches
        mock_branch_main = Mock()
        mock_branch_main.name = "main"
        mock_branch_main.commit = Mock()
        mock_branch_main.commit.sha = "abc123"

        mock_branch_dev = Mock()
        mock_branch_dev.name = "develop"
        mock_branch_dev.commit = Mock()
        mock_branch_dev.commit.sha = "def456"

        mock_repo.get_branches.return_value = [mock_branch_main, mock_branch_dev]

        # Mock tags
        mock_tag_v1 = Mock()
        mock_tag_v1.name = "v1.0.0"
        mock_tag_v1.commit = Mock()
        mock_tag_v1.commit.sha = "tag123"

        mock_tag_v2 = Mock()
        mock_tag_v2.name = "v2.0.0"
        mock_tag_v2.commit = Mock()
        mock_tag_v2.commit.sha = "tag456"

        mock_repo.get_tags.return_value = [mock_tag_v1, mock_tag_v2]

        # an import overwrites only the metadata reported, so every key must
        # be, even when empty; GitHub has no thumbnails or CI variables
        _, metadata = manager.github_repository_fields(mock_repo)
        assert set(metadata) == ReportedMetadata.__optional_keys__ - {
            "thumbnail_url",
            "ci_variables",
        }

        # Convert to cloudmap Repository
        result = manager.github_repository_to_repository(mock_repo)

        assert result.name == "test-repo"
        assert result.url == "git://github.com/testuser/test-repo.git"
        assert result.path == "testuser/test-repo"
        assert result.private is False
        assert result.status is None
        assert result.default_branch == "main"
        assert result.metadata.description == "Test repository"
        assert result.metadata.topics == ["python", "testing"]
        assert result.metadata.spdx_licenses == "MIT"
        assert result.metadata.homepage_url == "https://example.com"
        assert (
            result.metadata.issues_url == "https://github.com/testuser/test-repo/issues"
        )
        # Verify branches and tags
        assert result.branches == {"main": "abc123", "develop": "def456"}
        assert result.tags == {"v1.0.0": "tag123", "v2.0.0": "tag456"}

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_get_owner_user(self, mock_auth, mock_github_class):
        """Test get_owner returns authenticated user."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}

        # Mock authenticated user
        mock_user = Mock()
        mock_user.login = "testuser"
        mock_github_instance = mock_github_class.return_value
        mock_github_instance.get_user.return_value = mock_user

        manager = GithubManager("test", config, namespace="")

        result = manager.get_owner("")

        assert result == mock_user
        mock_github_instance.get_user.assert_called_once()

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_get_owner_organization(self, mock_auth, mock_github_class):
        """Test get_owner returns organization."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}

        # Mock organization
        mock_org = Mock()
        mock_org.login = "testorg"
        mock_github_instance = mock_github_class.return_value
        mock_github_instance.get_organization.return_value = mock_org

        manager = GithubManager("test", config, namespace="testorg")

        result = manager.get_owner("testorg")

        assert result == mock_org
        mock_github_instance.get_organization.assert_called_once_with("testorg")

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_get_owner_org_not_found(self, mock_auth, mock_github_class):
        """Test get_owner raises error when organization not found."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}

        # Mock GithubException for 404
        from github import GithubException

        mock_exception = GithubException(404, {"message": "Not found"}, None)
        mock_github_instance = mock_github_class.return_value
        mock_github_instance.get_organization.side_effect = mock_exception
        mock_github_instance.get_user.side_effect = mock_exception

        manager = GithubManager("test", config)
        assert manager.get_owner("nonexistent") is None

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_github_repository_to_repository_conversion(
        self, mock_auth, mock_github_class
    ):
        """Test converting PyGithub Repository to cloudmap Repository with all features."""
        config = {
            "type": "github",
            "url": "https://github.com",
            "password": "token",
            "save_internal": True,
        }
        manager = GithubManager("test", config)

        # Mock PyGithub Repository with all features
        mock_owner = Mock()
        mock_owner.login = "testuser"

        mock_license = Mock()
        mock_license.spdx_id = "MIT"

        mock_repo = Mock()
        mock_repo.name = "test-repo"
        mock_repo.full_name = "testuser/test-repo"
        mock_repo.description = "Test repository with all features"
        mock_repo.private = True
        mock_repo.archived = True
        mock_repo.clone_url = "https://github.com/testuser/test-repo.git"
        mock_repo.ssh_url = "git@github.com:testuser/test-repo.git"
        mock_repo.html_url = "https://github.com/testuser/test-repo"
        mock_repo.default_branch = "develop"
        mock_repo.homepage = "https://example.com"
        mock_repo.get_topics.return_value = ["python", "testing"]
        mock_repo.license = mock_license
        mock_owner.avatar_url = "https://avatars.githubusercontent.com/u/12345"
        mock_repo.owner = mock_owner
        mock_repo.has_issues = True
        mock_repo.id = 12345

        # Mock multiple branches
        mock_branch_main = Mock()
        mock_branch_main.name = "main"
        mock_branch_main.commit = Mock()
        mock_branch_main.commit.sha = "abc123def456"

        mock_branch_dev = Mock()
        mock_branch_dev.name = "develop"
        mock_branch_dev.commit = Mock()
        mock_branch_dev.commit.sha = "789ghi012jkl"

        mock_repo.get_branches.return_value = [mock_branch_main, mock_branch_dev]

        # Mock multiple tags
        mock_tag_v1 = Mock()
        mock_tag_v1.name = "v1.0.0"
        mock_tag_v1.commit = Mock()
        mock_tag_v1.commit.sha = "tag111aaa222"

        mock_tag_v2 = Mock()
        mock_tag_v2.name = "v2.0.0"
        mock_tag_v2.commit = Mock()
        mock_tag_v2.commit.sha = "tag333bbb444"

        mock_repo.get_tags.return_value = [mock_tag_v1, mock_tag_v2]

        # an import overwrites only the metadata reported, so every key must
        # be, even when empty; GitHub has no thumbnails or CI variables
        _, metadata = manager.github_repository_fields(mock_repo)
        assert set(metadata) == ReportedMetadata.__optional_keys__ - {
            "thumbnail_url",
            "ci_variables",
        }

        # Convert to cloudmap Repository
        result = manager.github_repository_to_repository(mock_repo)

        # Verify basic properties
        assert result.name == "test-repo"
        assert result.url == "git://github.com/testuser/test-repo.git"
        assert result.path == "testuser/test-repo"
        assert result.private is True
        assert result.status == "archived"
        assert result.default_branch == "develop"
        assert result.metadata.description == "Test repository with all features"
        assert result.metadata.topics == ["python", "testing"]
        assert result.metadata.homepage_url == "https://example.com"
        assert result.metadata.spdx_licenses == "MIT"
        # a license file GitHub couldn't identify
        mock_license.spdx_id = "NOASSERTION"
        _, metadata = manager.github_repository_fields(mock_repo)
        assert metadata["spdx_licenses"] == ""

        # Verify internal_id is saved when save_internal=True
        assert result.internal_id == "12345"

        # Verify branches were correctly extracted
        assert result.branches == {"main": "abc123def456", "develop": "789ghi012jkl"}

        # Verify tags were correctly extracted
        assert result.tags == {"v1.0.0": "tag111aaa222", "v2.0.0": "tag333bbb444"}

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_create_project_organization(self, mock_auth, mock_github_class):
        """Test creating a repository in an organization."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}
        manager = GithubManager("test", config)
        manager.dryrun = False

        # Mock organization
        mock_org = Mock()
        mock_org.login = "testorg"

        # Mock created repo with all required attributes
        mock_created_repo = Mock()
        mock_created_repo.full_name = "testorg/new-repo"
        mock_created_repo.description = "New repository"
        mock_created_repo.private = True
        mock_created_repo.get_topics.return_value = []  # Return list for get_topics
        mock_org.create_repo.return_value = mock_created_repo

        # Mock repo to create
        repo_info = Repository(
            name="new-repo",
            url="git://github.com/testorg/new-repo.git",
            path="testorg/new-repo",
            initial_revision="",
            protocols=["https"],
            default_branch="main",
            metadata=RepositoryMetadata(
                description="New repository",
                topics=["new"],
            ),
            private=True,
        )

        result = manager.create_project(repo_info, mock_org)

        assert result == mock_created_repo
        mock_org.create_repo.assert_called_once_with(
            name="new-repo",
            description="New repository",
            private=True,
            auto_init=False,
        )

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_create_project_user(self, mock_auth, mock_github_class):
        """Test creating a repository for authenticated user."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}

        # Mock authenticated user
        mock_user = Mock()
        mock_user.login = "testuser"

        # Mock created repo with all required attributes
        mock_created_repo = Mock()
        mock_created_repo.full_name = "testuser/user-repo"
        mock_created_repo.description = "User repository"
        mock_created_repo.private = False
        mock_created_repo.get_topics.return_value = []  # Return list for get_topics
        mock_user.create_repo.return_value = mock_created_repo

        manager = GithubManager("test", config)
        manager.dryrun = False

        # Mock repo to create
        repo_info = Repository(
            name="user-repo",
            url="git://github.com/testuser/user-repo.git",
            path="testuser/user-repo",
            initial_revision="",
            protocols=["https"],
            default_branch="main",
            metadata=RepositoryMetadata(
                description="User repository",
                topics=[],
            ),
            private=False,
        )

        result = manager.create_project(repo_info, mock_user)

        assert result == mock_created_repo
        mock_user.create_repo.assert_called_once_with(
            name="user-repo",
            description="User repository",
            private=False,
            auto_init=False,
        )

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_create_project_private_unset_is_public(self, mock_auth, mock_github_class):
        """A record only records ``private`` when it's true, so unset is public."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}
        mock_user = Mock()
        mock_user.login = "testuser"
        mock_user.create_repo.return_value = Mock(get_topics=Mock(return_value=[]))
        manager = GithubManager("test", config)
        manager.dryrun = False
        repo_info = Repository(
            name="user-repo",
            url="git://github.com/testuser/user-repo.git",
            path="testuser/user-repo",
        )
        manager.create_project(repo_info, mock_user)
        assert mock_user.create_repo.call_args.kwargs["private"] is False

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_update_project_metadata(self, mock_auth, mock_github_class):
        """Test updating repository metadata."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}
        manager = GithubManager("test", config)
        manager.dryrun = False

        # Mock existing repo
        mock_repo = Mock()
        mock_repo.full_name = "testuser/test-repo"
        mock_repo.description = "Old description"
        mock_repo.private = True
        mock_repo.get_topics.return_value = ["old"]

        # New metadata
        repo_info = Repository(
            name="test-repo",
            url="git://github.com/testuser/test-repo.git",
            path="testuser/test-repo",
            initial_revision="",
            protocols=["https"],
            default_branch="main",
            metadata=RepositoryMetadata(
                description="New description",
                topics=["new", "updated"],
            ),
            private=False,
        )

        result = manager.update_project_metadata(repo_info, mock_repo)

        assert result is True
        mock_repo.edit.assert_called()  # Called for description and visibility
        mock_repo.replace_topics.assert_called_once_with(["new", "updated"])

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_git_url_with_auth(self, mock_auth, mock_github_class):
        """Test generating authenticated git URL."""
        config = {
            "type": "github",
            "url": "https://github.com",
            "password": "secret_token",
        }
        manager = GithubManager("test", config)

        mock_repo = Mock()
        mock_repo.clone_url = "https://github.com/user/repo.git"

        result = manager.git_url_with_auth(mock_repo)

        assert result == "https://secret_token@github.com/user/repo.git"

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_canonize_with_canonical_url(self, mock_auth, mock_github_class):
        """Test URL canonization with canonical URL set."""
        config = {
            "type": "github",
            "url": "https://github.com",
            "password": "token",
            "canonical_url": "https://canonical.example.com",
        }
        manager = GithubManager("test", config)

        url = "https://github.com/user/repo.git"
        result = manager.canonize(url)

        assert result == "https://canonical.example.com/user/repo.git"

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_canonize_without_canonical_url(self, mock_auth, mock_github_class):
        """Test URL canonization without canonical URL."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}
        manager = GithubManager("test", config)

        url = "https://github.com/user/repo.git"
        result = manager.canonize(url)

        assert result == url

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_url_credentials_priority(self, mock_auth, mock_github_class):
        """Test that URL credentials take priority over config credentials."""
        config = {
            "type": "github",
            "url": "https://urluser:urltoken@github.com",
            "user": "configuser",
            "password": "configtoken",
        }
        manager = GithubManager("test", config)

        assert manager.user == "urluser"
        assert manager.token == "urltoken"

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_config_credentials_fallback(self, mock_auth, mock_github_class):
        """Test that config credentials are used when URL has none."""
        config = {
            "type": "github",
            "url": "https://github.com",
            "user": "configuser",
            "password": "configtoken",
        }
        manager = GithubManager("test", config)

        assert manager.user == "configuser"
        assert manager.token == "configtoken"

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_url_user_only_priority(self, mock_auth, mock_github_class):
        """Test that URL username takes priority even without URL password."""
        config = {
            "type": "github",
            "url": "https://urluser@github.com",
            "user": "configuser",
            "password": "configtoken",
        }
        manager = GithubManager("test", config)

        assert manager.user == "urluser"
        assert manager.token == "configtoken"  # Falls back to config password


class TestGitlabManager:
    """Unit tests for GitlabManager using mock GitLab API objects."""

    @patch("unfurl.cloudmap.gitlab.gitlab.Gitlab")
    def test_url_credentials_priority(self, mock_gitlab_class):
        """Test that URL credentials take priority over config credentials."""
        config = {
            "type": "gitlab",
            "url": "https://urluser:urltoken@gitlab.example.com/namespace",
            "user": "configuser",
            "password": "configtoken",
        }

        # Mock the Gitlab instance to avoid auth attempt
        mock_gitlab_instance = Mock()
        mock_gitlab_class.return_value = mock_gitlab_instance

        manager = GitlabManager("test", config)

        assert manager.user == "urluser"
        assert manager.token == "urltoken"

    @patch("unfurl.cloudmap.gitlab.gitlab.Gitlab")
    def test_config_credentials_fallback(self, mock_gitlab_class):
        """Test that config credentials are used when URL has none."""
        config = {
            "type": "gitlab",
            "url": "https://gitlab.example.com/namespace",
            "user": "configuser",
            "password": "configtoken",
        }

        # Mock the Gitlab instance to avoid auth attempt
        mock_gitlab_instance = Mock()
        mock_gitlab_class.return_value = mock_gitlab_instance

        manager = GitlabManager("test", config)

        assert manager.user == "configuser"
        assert manager.token == "configtoken"

    @patch("unfurl.cloudmap.gitlab.gitlab.Gitlab")
    def test_url_user_only_priority(self, mock_gitlab_class):
        """Test that URL username takes priority even without URL password."""
        config = {
            "type": "gitlab",
            "url": "https://urluser@gitlab.example.com/namespace",
            "user": "configuser",
            "password": "configtoken",
        }

        # Mock the Gitlab instance to avoid auth attempt
        mock_gitlab_instance = Mock()
        mock_gitlab_class.return_value = mock_gitlab_instance

        manager = GitlabManager("test", config)

        assert manager.user == "urluser"
        assert manager.token == "configtoken"  # Falls back to config password

    @patch("unfurl.cloudmap.gitlab.gitlab.Gitlab")
    def test_no_credentials(self, mock_gitlab_class):
        """Test manager initialization with no credentials at all."""
        config = {
            "type": "gitlab",
            "url": "https://gitlab.example.com/namespace",
        }

        # Mock the Gitlab instance to avoid auth attempt
        mock_gitlab_instance = Mock()
        mock_gitlab_class.return_value = mock_gitlab_instance

        manager = GitlabManager("test", config)

        assert manager.user is None
        assert manager.token is None


def test_join_resource_url_merges_query_params_with_join_precedence():
    merged = join_resource_url(
        "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest&source=base",
        "?tag=1.0&new=value",
    )
    assert (
        merged
        == "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&source=base&tag=1.0&new=value"
    )


def test_join_resource_url_replaces_repeated_base_key_with_join_values():
    merged = join_resource_url(
        "pkg:oci/name?tag=base1&tag=base2&keep=yes", "?tag=a&tag=b"
    )
    assert merged == "pkg:oci/name?keep=yes&tag=a&tag=b"


def test_join_resource_url_uri_template_version_keys():
    """A version key that is a URI template sets the url part its operator names."""
    # "?" starts a query string, "&" continues one -- either way the parameters
    # the expression sets replace the base's, like literal query keys do
    purl = "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest"
    merged = "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo{&tag}"
    assert join_resource_url(purl, "{?tag}") == merged
    assert join_resource_url(purl, "{&tag}") == merged
    assert (
        join_resource_url("pkg:oci/name?tag=base1&tag=base2&keep=yes", "{?tag,digest}")
        == "pkg:oci/name?keep=yes{&tag,digest}"
    )
    assert (
        join_resource_url("https://example.com/app", "{?tag}")
        == "https://example.com/app{?tag}"
    )
    assert (
        join_resource_url("https://example.com/app?a=1#frag", "{?tag}")
        == "https://example.com/app?a=1{&tag}#frag"
    )
    # a url has one query and one fragment, so an expression setting the same
    # part of the base is replaced, not appended to
    assert (
        join_resource_url("https://example.com/app{?tag,digest}", "{?tag}")
        == "https://example.com/app{?tag}"
    )
    assert (
        join_resource_url("https://example.com/app?a=1{&tag}", "{?tag}")
        == "https://example.com/app?a=1{&tag}"
    )
    assert (
        join_resource_url("https://example.com/app{#version}", "{#v2}")
        == "https://example.com/app{#v2}"
    )
    # "#" is the fragment, "/", ";" and "." extend the path
    assert (
        join_resource_url("https://example.com/app#v1", "{#version}")
        == "https://example.com/app{#version}"
    )
    assert join_resource_url("git://x.com/r.git", "{#branch}") == (
        "git://x.com/r.git{#branch}"
    )
    assert (
        join_resource_url("https://example.com/app?a=1", "{/segment}")
        == "https://example.com/app{/segment}?a=1"
    )
    assert (
        join_resource_url("https://example.com/app", "{;matrix}")
        == "https://example.com/app{;matrix}"
    )
    assert (
        join_resource_url("https://example.com/app", "{.label}")
        == "https://example.com/app{.label}"
    )
    # "+" can expand into a whole url, so the key is used as-is
    assert join_resource_url("https://example.com/app", "{+urlvar}") == "{+urlvar}"
    assert join_resource_url("git://a.com/x.git", "{+urlvar}") == "{+urlvar}"
    # the default operator expands to a single percent-encoded value, so the key
    # is merged like a bare version key: a git ref for a git url, else as-is
    assert join_resource_url("https://example.com/app", "{version}") == "{version}"
    assert join_resource_url("git://a.com/x.git", "{version}") == (
        "git://a.com/x.git#{version}"
    )
    assert join_resource_url("git://a.com/x.git#:f.yaml", "{version}") == (
        "git://a.com/x.git#{version}:f.yaml"
    )
    # the operators RFC 6570 reserves aren't valid, so those keys are plain too
    assert (
        join_resource_url("git://a.com/x.git", "{=var}") == "git://a.com/x.git#{=var}"
    )
    assert join_resource_url("https://example.com/app", "{,var}") == "{,var}"


def test_uri_template_artifact_urls():
    """Artifact keys can be URI templates; an expression isn't a label."""
    assert Artifact(url="git://a.com/x.git{#ref}").get_repository_url() == (
        "git://a.com/x.git{#ref}"
    )
    # an expression can expand into the ".git" suffix, so it isn't added
    assert Artifact(url="git://a.com/x{#ref}#v1.0:.").get_repository_url() == (
        "git://a.com/x{#ref}"
    )
    assert Artifact(url="git://a.com/x#v1.0:.").get_repository_url() == (
        "git://a.com/x.git"
    )
    # a template key is not a label, so it is treated as a url (rust's is_url()
    # makes the same distinction)
    assert not is_label("{+urlvar}")
    assert not is_label("docker.io/{name}")
    assert not is_label("{version}")
    assert is_label("v1.0")


def test_the_url_s_own_record_written_again_keeps_its_applied(
    memory_store: MemoryStore,
) -> None:
    """``analyze_url`` writes the record it returns a second time, unmarked,
    and that write leaves its ``applied`` as it was."""
    cloud_map = CloudMap(None, "", skip_analysis=True, db=memory_store({}))
    before, after = second_write_applied(cloud_map, "pkg:npm/express@4.18.2")
    assert before and before == after


def test_claims_under_source_urls_round_trip(memory_store: MemoryStore) -> None:
    """The analyzers behind each source url -- a built-in, a published custom
    one with a version, one in a repository without a remote -- load and save
    beside a source with no claim, which reads as the same urls."""
    from unfurl.cloudmap.provenance import discovery_sources

    def claim(analyzer: str, **constraint: object) -> Dict[str, object]:
        return {
            EntitySchema.CloudMapAnalyzer: {**constraint, "instantiated_by": {analyzer: None}}
        }

    # sorted, as CloudMapDB writes them
    sources = {
        "git://example.com/acme/legacy.git": None,
        "git://example.com/acme/x.git": claim(
            "git://github.com/onecommons/unfurl.git#v1.4.0:unfurl/cloudmap/analyzers.py#UnfurlAnalyzer"
        ),
        "git://example.com/acme/y.git": claim(
            "git://github.com/user/myrepo.git#:path/to/analyzer.py#ClassName",
            version="2.10",
            properties={"unfurl_version": "1.4.0"},
        ),
        "git://example.com/acme/z.git": claim(
            "git-local://0cfeee6571c4276ce1a63dc37aa8cbf8b8085d60#:analyzers/custom.py#MyAnalyzer",
            version="2.0",
        ),
    }
    db = memory_store(
        {
            **CloudMapDB.make_empty_cloudmap(),
            "artifacts": {"pkg:generic/x": {"metadata": {"discovery": {"sources": sources}}}},
        },
        validate=True,
    )
    x = db.get_artifact("pkg:generic/x")
    assert x and x.metadata.discovery
    assert discovery_sources(x) == list(sources)
    assert x.metadata.discovery.asdict()["sources"] == sources


def test_a_record_is_found_under_a_claimed_and_an_unclaimed_source(
    memory_store: MemoryStore,
) -> None:
    """``find_by_source`` and ``--gc``'s producer edges see a source url whether
    it names an analyzer or not."""
    from unfurl.cloudmap.gc import find_garbage

    legacy, claimed = "git://example.com/acme/legacy.git", "git://example.com/acme/x.git"
    analyzer = "git://github.com/onecommons/unfurl.git#v0.0.0-test:unfurl/cloudmap/analyzers.py#UnfurlAnalyzer"
    sources = {
        legacy: None,
        claimed: {EntitySchema.CloudMapAnalyzer: {"instantiated_by": {analyzer: None}}},
    }
    db = memory_store(
        {
            **CloudMapDB.make_empty_cloudmap(),
            "artifacts": {
                "pkg:generic/product": {
                    "metadata": {"discovery": {"sources": sources, "dependent": True}}
                }
            },
        },
        validate=True,
    )
    for url in (legacy, claimed):
        assert {key for _, key in db.find_by_source(url)} == {"pkg:generic/product"}, url
    assert [record.key for record in find_garbage(db)] == ["pkg:generic/product"]
    for url in (legacy, claimed):
        root = Repository(url=url, path="acme/x")
        db.add_record(root)
        assert find_garbage(db) == [], url
        db.delete_record(root)


def test_an_empty_discovery_loads_unmarked(memory_store: MemoryStore) -> None:
    """A record with an empty ``discovery:`` loads, and ``--gc`` takes it as
    unmarked: a marked type it uses stays."""
    from unfurl.cloudmap.gc import find_garbage

    db = memory_store(
        {
            **CloudMapDB.make_empty_cloudmap(),
            "artifacts": {
                "pkg:generic/x": {"type": {"x.Type": None}, "metadata": {"discovery": None}}
            },
            "types": {
                "x.Type": {
                    "name": "x.Type",
                    "kind": "component",
                    "metadata": {"discovery": {"dependent": True}},
                }
            },
        },
        validate=True,
    )
    x = db.get_artifact("pkg:generic/x")
    assert x and x.metadata.discovery is None
    assert find_garbage(db) == []


def test_what_counts_as_analyzed() -> None:
    """The urls an analysis analyzed, and its own url when it names the same
    revision and file; a sweep runs for a url that is, or is within, one of
    them."""
    context = ProvenanceTrackingContext(
        CloudMapDB("", contents=CloudMapDB.make_empty_cloudmap())
    )
    repo, sent = "git://e.com/r.git", "git://sent.example.com/r.git"
    with context._tracking_provenance(repo + "#feature", new_analysis=True) as provenance:
        context._analyzed(repo)  # the default branch
    assert provenance.analyzed == {repo}
    with context._tracking_provenance(sent, new_analysis=True) as provenance:
        context._analyzed(repo)  # a host's canonical url for it
    assert provenance.analyzed == {repo, sent}
    with context._tracking_provenance(repo, new_analysis=True) as provenance:
        context._analyzed(repo + "#:a.txt")  # one file of it
    assert provenance.analyzed == {repo + "#:a.txt"}
    with context._tracking_provenance("pkg:generic/x", new_analysis=True) as provenance:
        context._analyzed()
    assert provenance.analyzed == {"pkg:generic/x"}


def test_nested_analyses_fail_and_take_part_alone():
    """A nested analysis's analyzers don't take part in the outer one, but an
    analyzer running when one of them raises fails with it."""
    from unfurl.cloudmap.provenance import AnalyzerRef

    context = ProvenanceTrackingContext(
        CloudMapDB("", contents=CloudMapDB.make_empty_cloudmap())
    )
    outer = AnalyzerRef("git://e.com/a.git#v1:a.py#A")
    nested = AnalyzerRef("git://e.com/n.git#v1:n.py#N")
    with context._tracking_provenance("stub:outer", new_analysis=True) as provenance:
        with context._tracking_analyzer(outer):
            with context._tracking_provenance("stub:nested", new_analysis=True):
                with context._tracking_analyzer(nested):
                    pass
                context._mark_failed(nested)
    assert provenance.analyzers == {outer.identity}
    assert provenance.failed == {outer.identity, nested.identity}
    assert provenance.errors == 0

    # a nested step with no analyzer of its own fails the outer analyzer only
    with context._tracking_provenance("stub:outer", new_analysis=True) as provenance:
        with context._tracking_analyzer(outer):
            with context._tracking_provenance("stub:nested", new_analysis=True):
                context._mark_failed()
    assert (provenance.failed, provenance.errors) == ({outer.identity}, 0)
    # with no analyzer running, the whole analysis
    with context._tracking_provenance("stub:outer", new_analysis=True) as provenance:
        context._mark_failed()
    assert (provenance.failed, provenance.errors) == (set(), 1)
    # outside any analysis, nothing takes part
    context._took_part(outer)
    assert provenance.analyzers == set()


def test_a_sweep_retracts_claims_under_each_claim_type(memory_store: MemoryStore):
    """A sweep retracts a claim under a subtype of ``CloudMapAnalyzer`` as it
    does one under the type itself, and keeps a url left with no claim while
    Unfurl, which holds none, still writes the record."""
    from unfurl.cloudmap.provenance import AnalyzerRef

    url = "git://e.com/repo.git"
    took_part = AnalyzerRef("git://e.com/a.git#v1:a.py#A")
    absent = "git://e.com/b.git#v1:b.py#B"
    subtype = "example.MyAnalyzer"

    def claimed(type_name: str, *analyzers: str) -> Dict[str, object]:
        return {type_name: {"instantiated_by": {a: None for a in analyzers}}}

    def sources(key: str) -> Dict[str, object]:
        record = db.get_artifact(key)
        assert record and record.metadata.discovery
        return {
            source: refs.types
            for (_, source), refs in record.metadata.discovery.sources.items()
        }

    def artifact(claims: Dict[str, object]) -> Dict[str, object]:
        return {"metadata": {"title": "t", "discovery": {"sources": {url: claims}}}}

    two = {**claimed(EntitySchema.CloudMapAnalyzer, took_part.url), **claimed(subtype, absent)}

    db = memory_store(
        {
            **CloudMapDB.make_empty_cloudmap(),
            "types": {
                subtype: {
                    "name": subtype,
                    "kind": "artifact",
                    "extends": [EntitySchema.CloudMapAnalyzer],
                }
            },
            "artifacts": {
                "pkg:generic/lone": artifact(
                    claimed(EntitySchema.CloudMapAnalyzer, took_part.url)
                ),
                "pkg:generic/null": artifact({}),
                "pkg:generic/other": artifact({}),
                "pkg:generic/sub": artifact(claimed(subtype, took_part.url, absent)),
                "pkg:generic/two": artifact(two),
                "pkg:generic/written": artifact(
                    claimed(EntitySchema.CloudMapAnalyzer, took_part.url)
                ),
            },
        }
    )
    db.logger = getLogger("unfurl")
    context = ProvenanceTrackingContext(db)
    with context._tracking_provenance(url, new_analysis=True) as provenance:
        context._analyzed()
        context._took_part(took_part)
        # Unfurl writes it back unchanged
        written = context.get_artifact("pkg:generic/written")
        assert written
        context.add_record(written)
        context.get_artifact("pkg:generic/null")
        with context._tracking_analyzer(took_part):
            context.get_artifact("pkg:generic/lone")
    context.replace_from_source(url, provenance)
    assert sources("pkg:generic/lone") == {
        url: claimed(EntitySchema.CloudMapAnalyzer, took_part.url)
    }
    assert sources("pkg:generic/written") == {url: {}}
    assert sources("pkg:generic/sub") == {url: claimed(subtype, absent)}
    assert sources("pkg:generic/two") == {url: claimed(subtype, absent)}

    # a run that doesn't touch them, while another analyzer fails
    with context._tracking_provenance(url, new_analysis=True) as provenance:
        context._analyzed()
        context._took_part(took_part)
        context._mark_failed(AnalyzerRef("git://e.com/c.git#v1:c.py#C"))
        context.get_artifact("pkg:generic/other")
    context.replace_from_source(url, provenance)
    # a url whose last claim goes is retracted; one with none waits for a
    # run in which nothing failed
    assert sources("pkg:generic/lone") == {}
    assert sources("pkg:generic/written") == {url: {}}
    assert sources("pkg:generic/null") == {url: {}}
    assert sources("pkg:generic/sub") == {url: claimed(subtype, absent)}

    # and then one in which nothing did
    with context._tracking_provenance(url, new_analysis=True) as provenance:
        context._analyzed()
        context.get_artifact("pkg:generic/other")
    context.replace_from_source(url, provenance)
    assert sources("pkg:generic/written") == {}
    assert sources("pkg:generic/null") == {}
    assert sources("pkg:generic/sub") == {url: claimed(subtype, absent)}


def test_backfill_dependent(memory_store: MemoryStore):
    """A record from before every record analysis created was marked gets
    ``dependent`` if a source other than its own URL wrote fields to it, and
    loses the sources of analyses in other repositories that only reached it."""
    from unfurl.cloudmap.provenance import (
        UNFURL_REPOSITORY,
        Provenance,
        ProvenanceTrackingContext,
        backfill_dependent,
        discovery_sources,
    )

    std = "git://e.com/std.git"
    revision = "git://e.com/std#v1.0:."
    live, gone = "git://e.com/live.git", "git://e.com/gone.git"
    blueprint = "git://e.com/blueprint.git"
    template = blueprint + "#:t.yaml"
    registry = "https://registry.example.com/v2/img"

    # a claim the backfill keeps
    claim = {
        EntitySchema.CloudMapAnalyzer: {
            "instantiated_by": {"git://e.com/tools.git#:analyzers/t.py#T": None}
        }
    }

    def discovery(sources, applied=None, claims=None):
        found: Dict[str, object] = {"sources": {s: (claims or {}).get(s) for s in sources}}
        if applied is not None:
            found["applied"] = applied
        return {"discovery": found}

    db = memory_store(
        {
            **CloudMapDB.make_empty_cloudmap(),
            "repositories": {
                std: {
                    "path": "std",
                    "metadata": discovery([blueprint, template], {revision: [], std: ["path"]}),
                }
            },
            "artifacts": {
                std + "#:f.yaml": {
                    "metadata": discovery([blueprint, revision], {std + "#:f.yaml": ["type"]})
                },
                # a sweep left gone's file entry dormant; `gone` is a reach
                # source another analysis left, as in legacy data
                "pkg:generic/dormant": {
                    "metadata": discovery(
                        [live, live + "#:l.yaml", gone],
                        {gone + "#:g.yaml": ["type"], live + "#:l.yaml": ["type"]},
                    )
                },
                "pkg:generic/readded": {
                    "metadata": {"title": "readded", **discovery([blueprint], {blueprint: []})}
                },
                "pkg:generic/untracked": {
                    "metadata": {"title": "untracked", **discovery([blueprint])}
                },
                "pkg:oci/img": {
                    "metadata": discovery([registry, blueprint], {"pkg:oci/img": ["type"]})
                },
            },
            "types": {
                "Blueprint": {
                    "name": "Blueprint",
                    "kind": "component",
                    "metadata": discovery(
                        [blueprint, template], {template: ["kind"]}, {template: claim}
                    ),
                }
            },
        }
    )
    assert backfill_dependent(db) == 5
    assert backfill_dependent(db) == 0
    if isinstance(db, GitSyncCloudMapDB):
        db.save()
        db.reload()

    def found(record):
        assert record
        discovery = record.metadata.discovery
        return bool(discovery and discovery.dependent), discovery_sources(record)

    # named by its own entries only: asked for by name, or reached
    assert found(db.get_repository(std)) == (False, [])
    assert found(db.get_artifact(std + "#:f.yaml")) == (True, [revision])
    # its own url's entry: asked for by name, as live analysis leaves it
    assert found(db.get_artifact("pkg:oci/img")) == (False, [registry])
    assert found(db.get_artifact("pkg:generic/untracked")) == (False, [blueprint])
    assert found(db.get_artifact("pkg:generic/readded")) == (False, [blueprint])
    # the repositories kept don't come from a dormant entry
    assert found(db.get_artifact("pkg:generic/dormant")) == (
        True,
        [live, live + "#:l.yaml"],
    )
    assert found(db.get_type("Blueprint")) == (True, [blueprint, template])
    blueprint_type = db.get_type("Blueprint")
    assert blueprint_type and blueprint_type.metadata.discovery
    assert blueprint_type.metadata.discovery.sources[("", template)].types == claim

    # the blueprint no longer produces anything here
    db.logger = getLogger("unfurl")
    provenance = Provenance()
    provenance.touched.add((("Artifact", "pkg:generic/elsewhere"), UNFURL_REPOSITORY))
    provenance.analyzed.update({blueprint, template})
    ProvenanceTrackingContext(db).replace_from_source(blueprint, provenance)
    assert found(db.get_repository(std)) == (False, [])
    assert found(db.get_artifact("pkg:generic/untracked")) == (False, [])
    assert found(db.get_artifact("pkg:generic/readded")) == (False, [])
    # its claim is T's, which took no part
    assert found(db.get_type("Blueprint")) == (True, [template])
    provenance.analyzers.add("git://e.com/tools.git#:analyzers/t.py#T")
    ProvenanceTrackingContext(db).replace_from_source(template, provenance)
    assert found(db.get_type("Blueprint")) == (True, []), "created by the blueprint"


class TestGarbageCollection:
    """``find_garbage`` and ``collect``: the records marked dependent that no
    unmarked record leads to."""

    @pytest.fixture(autouse=True)
    def _memory_store(self, memory_store: MemoryStore) -> None:
        self.memory_store = memory_store

    DEP = "git://e.com/dep.git"
    FILE = "git://e.com/dep.git#:f.yaml"
    C = "https://c.example.com"
    INST = "https://e.com/inst"
    NAMED = "Named.Type@e.com/lib"
    BARE = "Bare.Type@e.com/lib"

    def _db(self) -> CloudMapDB:
        def dependent(title: str = "", **discovery: object) -> Dict[str, object]:
            title_ = {"title": title} if title else {}
            return {"metadata": {**title_, "discovery": {**discovery, "dependent": True}}}

        return self.memory_store(
            {
                **CloudMapDB.make_empty_cloudmap(),
                "repositories": {
                    self.DEP: {"path": "dep", **dependent(), "contains": {"f.yaml": None}}
                },
                "artifacts": {
                    # reached only through the repository's `contains`
                    self.FILE: {
                        "instantiated_by": {self.INST: None},
                        **dependent(title="f"),
                    },
                    "pkg:generic/alone": {"metadata": {"title": "alone"}},
                    "pkg:generic/root": {
                        "references": {self.DEP + "#v1:.": None},
                        # types reached only by name
                        "instantiates": {"app": {self.NAMED: None}},
                        "dependencies": {"cloud": {"Bare.Type": None}},
                        "metadata": {"title": "root"},
                        # the only reference to it
                        "versions": {"v2": {"references": {self.C: None}}},
                    },
                },
                "services": {
                    "https://a.example.com": {
                        "connections": {"https://b.example.com": None},
                        **dependent(),
                    },
                    "https://b.example.com": {
                        "connections": {"https://a.example.com": None},
                        **dependent(),
                    },
                    self.C: dependent(title="c"),
                },
                "instantiations": {self.INST: {"source": self.FILE, **dependent()}},
                "types": {
                    self.BARE: {"name": self.BARE, "kind": "component", **dependent()},
                    # reached only through the file that produced it
                    "Dep.Type": {
                        "name": "Dep.Type",
                        "kind": "component",
                        **dependent(sources={self.FILE: None}),
                    },
                    self.NAMED: {"name": self.NAMED, "kind": "component", **dependent()},
                },
            }
        )

    def _garbage(self, db: CloudMapDB) -> Set[str]:
        from unfurl.cloudmap.gc import find_garbage

        return {record.key for record in find_garbage(db)}

    CYCLE = {"https://a.example.com", "https://b.example.com"}

    def test_what_a_root_leads_to_stays(self) -> None:
        # the repository through a reference, its file through `contains`, and
        # the type through the file that produced it
        assert self._garbage(self._db()) == self.CYCLE

    def test_a_dependency_nothing_refers_to_goes(self) -> None:
        from unfurl.cloudmap.gc import collect

        db = self._db()
        root = db.get_artifact("pkg:generic/root")
        assert root
        root.references = {}
        db.add_record(root)
        garbage = {self.DEP, self.FILE, self.INST, "Dep.Type"} | self.CYCLE
        assert self._garbage(db) == garbage
        assert {record.key for record in collect(db)} == garbage
        assert self._garbage(db) == set()
        assert {record.key for record in db.records()} == {
            "pkg:generic/alone",
            "pkg:generic/root",
            self.C,
            self.NAMED,
            self.BARE,
        }

    def test_a_type_name_leads_to_its_type(self) -> None:
        db = self._db()
        root = db.get_artifact("pkg:generic/root")
        assert root
        root.instantiates = {}
        root.dependencies = {}
        db.add_record(root)
        assert self._garbage(db) == {self.NAMED, self.BARE} | self.CYCLE

    def test_an_edited_file_keeps_its_repository(self) -> None:
        db = self._db()
        root = db.get_artifact("pkg:generic/root")
        assert root
        root.references = {}
        db.add_record(root)
        edited = db.get_artifact(self.FILE)
        assert edited and edited.metadata.discovery
        edited.metadata.discovery.dependent = False
        db.add_record(edited)
        assert self._garbage(db) == self.CYCLE

    def test_a_version_belongs_to_its_record(self) -> None:
        lib = "git://e.com/lib.git#:lib.yaml"
        def dependent(title: str) -> Dict[str, object]:
            return {"metadata": {"title": title, "discovery": {"dependent": True}}}

        db = self.memory_store(
            {
                **CloudMapDB.make_empty_cloudmap(),
                "artifacts": {
                    lib: {
                        **dependent("lib"),
                        "versions": {"v1": {"references": {self.C: None}}},
                    },
                },
                "services": {self.C: dependent("c")},
            }
        )
        from unfurl.cloudmap.gc import collect

        found = db.get_artifact(lib)
        assert found
        version = next(iter(found.versions.values())).url
        user = Artifact(url="pkg:generic/user", references={("", version): None})
        db.add_record(user)
        # a reference to the version keeps it
        assert self._garbage(db) == set()
        db.delete_record(user)
        # what its version refers to goes with it
        assert {record.key for record in collect(db)} == {lib, self.C}
        assert list(db.records()) == []


def test_what_a_record_leads_to() -> None:
    """Each dependent here is reached from the root one way only, but
    ``control``, which nothing refers to, and ``producer``, which only the
    root's provenance names."""
    from unfurl.cloudmap.gc import find_garbage

    def dependent(**record: object) -> Dict[str, object]:
        sources = record.pop("sources", None)
        discovery = {"dependent": True, **({"sources": sources} if sources else {})}
        return {**record, "metadata": {"discovery": discovery}}

    def a_type(name: str) -> Dict[str, object]:
        return dependent(name=name, kind="component")

    db = CloudMapDB(
        "",
        contents={
            **CloudMapDB.make_empty_cloudmap(),
            "repositories": {
                "git://e.com/dep.git": dependent(path="dep"),
                # kept by nothing but their own keys
                "git://e.com/file-repo.git": dependent(path="file-repo"),
                "git://e.com/producer.git": {"path": "producer"},
            },
            "artifacts": {
                "pkg:generic/root": {
                    "type": {"Stored.Bare@e.com/lib": None},
                    "references": {
                        "https://slash.example.com/": None,
                        "type:Pseudo.Type": None,
                        "#/types/Pointer.Type": None,
                        "stub:renamed": None,
                        "git://e.com/dep#v1:.": None,
                        "http://[::1": None,
                    },
                    "dependencies": {"cloud": {"Ns.Type": None}},
                    "release_schedule": [{"url": "https://schedule.example.com"}],
                    "metadata": {
                        "title": "root",
                        "fork_of": "pkg:generic/forked",
                        # where it came from, which it doesn't keep
                        "discovery": {"sources": {"pkg:generic/producer": None}},
                    },
                    "org.example.uses": "pkg:generic/extension",
                },
                "git://e.com/file-repo.git#:f.yaml": {"metadata": {"title": "f"}},
                "pkg:generic/forked": dependent(),
                "pkg:generic/extension": dependent(),
                # analyzing what the root refers to produced it
                "pkg:generic/renamed": dependent(sources={"stub:renamed": None}),
                "pkg:generic/control": dependent(),
                "pkg:generic/producer": dependent(),
            },
            "services": {
                "https://slash.example.com": dependent(),
                "https://schedule.example.com": dependent(),
            },
            "types": {
                name: a_type(name)
                for name in (
                    "Pseudo.Type",
                    "Pointer.Type",
                    "Stored.Bare",
                    "Ns.Type@e.com/lib",
                )
            }
            | {
                "Produced.Type": dependent(
                    name="Produced.Type",
                    kind="component",
                    sources={"git://e.com/producer.git": None},
                )
            },
        },
        validate=False,
    )
    assert {record.key for record in find_garbage(db)} == {
        "pkg:generic/control",
        "pkg:generic/producer",
    }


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
    """``--gc`` on a configured cloudmap repository, and what it refuses."""
    runner = CliRunner()

    def gc(*args: str) -> Tuple[int, str]:
        result = runner.invoke(cli, ["--home", "", "cloudmap", "--gc", *args])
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
            assert code == 2 and "--gc needs --commit" in output
            code, output = gc("--commit", "--add", "pkg:generic/x")
            assert code == 2 and "can't be combined with --add" in output

            code, output = gc("--dryrun")
            assert code == 0 and "would remove Artifact pkg:generic/orphan" in output
            if _has_git_sync():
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

SEARCH_PROJECT = """
apiVersion: unfurl/v1.0.0
kind: Project
environments:
  defaults:
    cloudmaps:
      repositories:
        cloudmap:
          url: {url}
          backend: python
"""

_ODOO_ENSEMBLE = "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml"
_ODOO_TEMPLATE = "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template"
_PIPELINES = [
    f"git://unfurl.cloud/{project}.git#:.gitlab-ci.yml"
    for project in (
        "feb20a/dashboard",
        "onecommons/blueprints/odoo",
        "onecommons/std",
        "onecommons/unfurl-types",
    )
]


def _search(tmp_path: Path, *args: str) -> Tuple[int, str]:
    """``unfurl search`` on the project in ``tmp_path``, whose cloudmap is a
    copy of ``expected_cloudmap.yaml``: its exit code and unstyled output."""
    project = tmp_path / "project"
    if not project.exists():
        fixture = Path(__file__).parent / "fixtures" / "expected_cloudmap.yaml"
        (tmp_path / "cloudmap.yaml").write_text(fixture.read_text())
        project.mkdir()
        (project / "unfurl.yaml").write_text(
            SEARCH_PROJECT.format(url=tmp_path / "cloudmap.yaml")
        )
    result = CliRunner().invoke(
        cli, ["--home", "", "search", "--project", str(project), *args]
    )
    # rich-click styles its errors when GITHUB_ACTIONS is set
    return result.exit_code, click.unstyle(result.output)


@pytest.mark.parametrize(
    "args, keys",
    [
        (
            ["--kind", "artifacts", "--type", "cloudmap.artifacts.GitLabPipeline"],
            [("artifacts", key) for key in _PIPELINES],
        ),
        (
            ["--kind", "artifacts", "--filter", "/metadata/title=Odoo"],
            [("artifacts", _ODOO_ENSEMBLE), ("artifacts", _ODOO_TEMPLATE)],
        ),
        (
            ["--exists", "/metadata/spdx_licenses"],
            [
                ("repositories", "git://unfurl.cloud/onecommons/std.git"),
                ("repositories", "git://unfurl.cloud/onecommons/unfurl-types.git"),
            ],
        ),
        (
            ["--kind", "artifacts", "--text", "odoo"],
            [
                ("artifacts", _ODOO_ENSEMBLE),
                # by its key alone
                ("artifacts", "git://unfurl.cloud/onecommons/blueprints/odoo.git#:.gitlab-ci.yml"),
                ("artifacts", _ODOO_TEMPLATE),
                ("artifacts", "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest"),
            ],
        ),
        (
            ["--type", "Odoo@unfurl.cloud/onecommons/blueprints/odoo"],
            [("services", "https://example.com/oodo")],
        ),
        (
            [
                "--kind",
                "artifacts",
                "--type",
                "cloudmap.artifacts.oci.Image",
                "--type",
                "cloudmap.artifacts.GitLabPipeline",
            ],
            [("artifacts", key) for key in _PIPELINES]
            + [("artifacts", "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest")],
        ),
        (["--text", "no such text"], []),
        (
            ["--key", _ODOO_ENSEMBLE],
            [("artifacts", _ODOO_ENSEMBLE), ("instantiations", _ODOO_ENSEMBLE)],
        ),
        (["--kind", "instantiations", "--key", _ODOO_ENSEMBLE], [("instantiations", _ODOO_ENSEMBLE)]),
        (["--key", "git://unfurl.cloud/nosuch.git"], []),
        (
            ["--any", "/private=true,/metadata/topics=library"],
            [
                ("repositories", "git://unfurl.cloud/feb20a/dashboard.git"),
                ("repositories", "git://unfurl.cloud/onecommons/std.git"),
            ],
        ),
        (
            [
                "--kind",
                "repositories",
                "--any",
                "/private=true,/metadata/topics=library",
                "--any",
                "/metadata/topics",
            ],
            [("repositories", "git://unfurl.cloud/onecommons/std.git")],
        ),
    ],
)
def test_search_on_the_command_line(
    tmp_path: Path, args: List[str], keys: List[Tuple[str, str]]
) -> None:
    code, output = _search(tmp_path, *args, "--output", "json")
    assert code == 0, output
    doc = json.loads(output)
    assert (doc["apiVersion"], doc["kind"]) == (API_VERSION, "CloudMap")
    found = [
        (section, key)
        for section, records in doc.items()
        if isinstance(records, dict)
        for key in records
    ]
    assert found == keys


def test_search_prints_yaml_text_and_at_most_its_limit(tmp_path: Path) -> None:
    pipelines = ["--kind", "artifacts", "--type", "cloudmap.artifacts.GitLabPipeline"]
    code, output = _search(tmp_path, *pipelines, "--output", "json")
    as_json = json.loads(output)
    code, output = _search(tmp_path, *pipelines, "--output", "yaml")
    assert code == 0, output
    assert YAML(typ="safe").load(output) == as_json

    code, output = _search(tmp_path, *pipelines)
    assert code == 0, output
    for key in _PIPELINES:
        assert key in output
    code, output = _search(tmp_path, "--text", "no such text")
    assert code == 0 and "No records match." in output

    code, output = _search(tmp_path, *pipelines, "--limit", "2", "--output", "json")
    assert code == 0, output
    limited = json.loads(output)["artifacts"]
    assert len(limited) == 2 and set(limited) <= set(_PIPELINES)


def test_a_text_matches_the_key_and_data_keys() -> None:
    """``text`` matches a record's key and its map keys with a character
    outside ``[A-Za-z0-9_]``, as git-sync's index does; not a field name, a
    label, or a key of the record's own ``type``."""
    from unfurl.cloudmap.db import _record_matcher

    key = "git://example.com/org/quokka.git"
    record = {
        "type": {"cloudmap.artifacts.Zebrafinch": None},
        "dependencies": {
            "implementation_requirements": {"Pangolin@unfurl.cloud/onecommons/std": None}
        },
        "references": {
            "git://example.com/org/narwhal.git#:pkg.yaml": {
                "cloudmap.artifacts.Package": {"vintagefield": "1.0"}
            }
        },
        "metadata": {"discovery": {"sources": {"git://example.com/org/okapi.git": None}}},
        "tags": [{"Axolotl.Thing": 1}],
        "the_labelled": {"plain_label": 2},
    }
    found = [
        "quokka",
        "org/quo",
        "PANGOLIN@unfurl",
        "narwhal.git#:pkg",
        "okapi",
        "axolotl.thing",
        "artifacts.package",
    ]
    missed = [
        "zebrafinch",
        "implementation_req",
        "the_labelled",
        "plain_label",
        "dependencies",
        "vintagefield",
    ]
    for text in found + missed:
        matcher = _record_matcher({}, (), (), text=text)
        assert matcher is not None
        assert matcher("artifacts", key, record) == (text in found), text


@pytest.mark.parametrize("self_first", [True, False])
def test_a_type_term_matches_as_git_sync_does(self_first: bool) -> None:
    """``<:`` and ``:>`` match a string, an array element or an object key at
    the path that is one of the names or, through ``extends``, a subtype or a
    supertype of one: git-sync's ``find_records_by_type_closure`` cases. An
    older record's ``extends`` lists the type itself first; a newer one's
    doesn't."""
    from unfurl.cloudmap.db import _record_matcher

    ancestors = {
        "Top": [],
        "Mid": ["Top"],
        # not flattened: Leaf reaches Top through Mid
        "Leaf": ["Mid"],
    }
    types: Dict[str, Any] = {
        name: {"extends": ([name] if self_first else []) + parents}
        for name, parents in ancestors.items()
    }
    types.update({"Cyc1": {"extends": ["Cyc2"]}, "Cyc2": {"extends": ["Cyc1"]}})
    things: Dict[str, Any] = {
        "string": {"type": {"Leaf": {}}, "reqs": "Mid"},
        "array": {"reqs": ["Leaf", 3]},
        "object": {"reqs": {"Top": None}},
        "nested": {"reqs": [{"Mid": 1}]},
        "number": {"reqs": 5},
        "missing": {},
        "unknown": {"reqs": {"Nowhere": None}},
        "cycle": {"reqs": "Cyc1"},
        "scalar": "Mid",
        "root": {"type": {"Top": {}}},
    }

    def found(
        filters: Sequence[str] = (),
        any: Sequence[str] = (),
        type_names: Sequence[str] = (),
    ) -> Set[str]:
        matcher = _record_matcher(types, type_names, filters, any_exprs=any)
        assert matcher is not None
        return {
            key for key, record in things.items() if matcher("artifacts", key, record)
        }

    cases = [
        ("/reqs<:Mid", {"string", "array"}),
        ("/reqs<:Top", {"string", "array", "object"}),
        ("/reqs:>Mid", {"string", "object"}),
        ("/reqs:>Leaf", {"string", "array", "object"}),
        ("/reqs:>Nowhere", {"unknown"}),
        ("/reqs<:Cyc2", {"cycle"}),
        ("/reqs:>Cyc1", {"cycle"}),
        ('/reqs<:["Leaf","Nowhere"]', {"array", "unknown"}),
    ]
    for expr, expected in cases:
        assert found([expr]) == expected, expr
        assert found(["!" + expr]) == set(things) - expected, expr
    assert found(any=["/reqs:>Mid"]) == {"string", "object"}
    assert found(type_names=["Top"]) == {"root", "string"}
    for bad in ("/reqs<:[]", "/reqs<:[1]", '/reqs:>["Top"]x', "!/reqs!=Top"):
        with pytest.raises(ValueError):
            _record_matcher(types, (), [bad])


def test_search_finds_a_record_by_its_key(tmp_path: Path) -> None:
    code, output = _search(tmp_path, "--text", "example.com/OODO", "--output", "json")
    assert code == 0, output
    doc = json.loads(output)
    assert {s: list(r) for s, r in doc.items() if isinstance(r, dict)} == {
        "services": ["https://example.com/oodo"],
        "instantiations": [
            "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/"
            "onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml"
        ],
    }


def test_search_finds_the_record_holding_a_version_at_a_key() -> None:
    db = CloudMapDB(str(GRAPH_CASES_FIXTURE))
    for kind in ("", "artifacts"):
        found = [r.key for r in db.search(kind=kind, key="pkg:npm/lib@1.0")]
        assert found == ["pkg:npm/lib"], kind
    assert list(db.search(kind="components", key="pkg:npm/lib@1.0")) == []
    assert list(db.search(key="pkg:npm/lib@2.0")) == []

    from unfurl.cloudmap.db import _record_matcher

    # the server matches the raw document, where an unquoted version isn't a string
    matches = _record_matcher({}, (), (), key="pkg:npm/lib@1.0")
    assert matches is not None
    assert not matches("artifacts", "pkg:npm/lib", {"versions": {1.0: {}}})
    assert matches("artifacts", "pkg:npm/lib", {"versions": {1.0: {}, "@1.0": {}}})


def test_search_reads_the_file_path_names(tmp_path: Path) -> None:
    other = tmp_path / "other.yaml"
    other.write_text(
        json.dumps(
            {
                **CloudMapDB.make_empty_cloudmap(),
                "repositories": {"git://example.com/only/in-other.git": {"path": "x"}},
            }
        )
    )
    code, output = _search(tmp_path, "--path", str(other), "--output", "json")
    assert code == 0, output
    assert list(json.loads(output)["repositories"]) == ["git://example.com/only/in-other.git"]


@pytest.mark.parametrize(
    "args, message",
    [
        (["--filter", '/metadata/title={"a": 1}'], "filter value can't be an object"),
        (["--any", "/private=[1,"], "is not valid JSON"),
        (["--text", "ab"], "needs 3 letters or digits in a row"),
        (["--kind", "nonsense"], "'nonsense' is not one of"),
    ],
)
def test_search_refuses_what_the_endpoint_would(
    tmp_path: Path, args: List[str], message: str
) -> None:
    code, output = _search(tmp_path, *args)
    assert code == 2 and message in output, output


def test_search_prints_a_tree_for_each_record_found(tmp_path: Path) -> None:
    """Not for the instantiation at an artifact's url too."""
    code, output = _search(
        tmp_path, "--kind", "artifacts", "--filter", "/metadata/title=Odoo"
    )
    assert code == 0, output
    roots = [line for line in output.splitlines() if line[:1].isalpha()]
    assert [root.split()[0] for root in roots] == ["Artifact", "Artifact"]
    assert _ODOO_ENSEMBLE in roots[0] or _ODOO_ENSEMBLE[:60] in roots[0]


def test_uri_template_record_keys(memory_store: MemoryStore):
    """URI templates are usable as record keys, including as version keys."""
    doc = {
        "apiVersion": API_VERSION,
        "kind": "CloudMap",
        "artifacts": {
            "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest": {
                "versions": {"{?tag}": {}}
            },
            # a template can expand into the whole url, including the scheme
            "{+urlvar}": {},
        },
        "services": {
            "https://example.com/app": {"versions": {"{#version}": {}}},
        },
    }
    db = memory_store(doc)
    assert set(db.artifacts) == {
        "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest",
        "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo{&tag}",
        "{+urlvar}",
    }
    assert set(db.services) == {
        "https://example.com/app",
        "https://example.com/app{#version}",
    }
    # and they can be looked up by pseudo-URL
    assert db.get_artifact("artifact:{+urlvar}") is db.artifacts["{+urlvar}"]
    version_url = "https://example.com/app{#version}"
    assert db.get_service(f"service:[{version_url}]") is db.services[version_url]


def test_cloudmap_schema_typed_url_keys():
    """A typedURLs key is a url, a URI template or a type name -- never two of them.

    The nested ``{label: {url: typeRef}}`` form is a ``oneOf`` between a map of
    type names and a map of urls, so a key matching both patterns invalidates
    the whole document.
    """
    from unfurl.util import UnfurlSchemaError

    def validates(references) -> bool:
        doc = {
            "apiVersion": API_VERSION,
            "kind": "CloudMap",
            "artifacts": {"pkg:oci/x": {"references": references}},
        }
        try:
            CloudMapDB("cloudmap.yaml", contents=doc, validate=True)
            return True
        except UnfurlSchemaError:
            return False

    for key in (
        "git://x/r.git",  # a url
        "pkg:oci/n",
        "{+urlvar}",  # a URI template, which is a url, not a type name
        "{?tag}",
        "software.Nginx",  # a type name
        "WebApp@unfurl.cloud/onecommons/std:generic",
    ):
        assert validates({"the_db": {key: None}}), key
        assert validates({key: None}), key
    # a label is only a key of the outer map, and whitespace is never a key
    assert validates({"the_db": None})
    assert not validates({"has space": None})
    assert not validates({"the_db": {"has space": None}})


def test_cloudmap_schema_with_artifacts_and_services(tmp_path, open_store: OpenStore):
    """Test CloudMapDB validates artifacts and services sections with new schema."""
    cloudmap_yaml = f"""apiVersion: {API_VERSION}
kind: CloudMap
repositories:
  git://github.com/onecommons/unfurl.git:
    path: onecommons/unfurl
    name: unfurl
    protocols:
    - https
    - ssh
    default_branch: main
    branches:
      main: f5da8de13ae2dcce293508c4ccac9b373e66dd49
    tags:
      v1.1.0: abc123def456
instantiations:
  "2023-09-24T15:30:00Z":
    type:
      cloudmap.artifacts.IntotoAttestation: null
    source: https://github.com/onecommons/unfurl#:.
    source_revision: f5da8de13ae2dcce293508c4ccac9b373e66dd49
  "2023-09-24T15:31:00Z":
    type:
      cloudmap.artifacts.unfurl.Ensemble: null
    source: git://unfurl.cloud/onecommons/unfurl_cloud_prod.git#:v1:prod
    revision: f5da8de13ae2dcce293508c4ccac9b373e66dd49
artifacts:
  pkg:oci:docker.io/library/nginx:
    type:
      cloudmap.artifacts.oci.Image:
    contains:
      pkg:oci:ghcr.io/library/alpine:
    instantiates:
      web:
        software.WebServer:
          version: "1.25"
      http:
        software.HTTPServer:
    dependencies:
      "os":
        software.Linux:
          version: ">=5.0"
    instantiated_by:
      "#/instantiations/2023-09-24T15:30:00Z":
    digest: sha256:abc123
    immutable: false
    metadata:
      title: Nginx Web Server
      description: High-performance HTTP server and reverse proxy
      created: "2023-09-24T15:30:00Z"
      platforms:
      - architecture: amd64
        os: linux
      - architecture: arm64
        os: linux
      spdx_licenses: BSD-2-Clause
      vendor: Nginx Inc.
      version: 1.25.3
      homepage_url: https://nginx.org
      documentation_url: https://nginx.org/en/docs/
      thumbnail_url: https://nginx.org/images/nginx-logo.png
      discovery:
        last_checked: "2023-09-24T15:30:00Z"
        sources:
          https://ghcr.io/v2/nginx/manifests/latest:
          https://github.com/nginx/nginx/releases:
    versions:
      "@sha256:f5da8de13ae2dcce293508c4ccac9b373e66dd49":
        digest: sha256:f5da8de13ae2dcce293508c4ccac9b373e66dd49
        immutable: true
      ?tag=latest:
        digest: sha256:f5da8de13ae2dcce293508c4ccac9b373e66dd49
        immutable: false
        metadata:
          version: latest
services:
  https://unfurl.cloud:
    type:
      WebApp@unfurl.cloud/onecommons/std:generic_types:
        version: "1.0"
      capabilities.GitOps:
      capabilities.CICD:
        version: ">=2.0"
    endpoints:
      https://unfurl.cloud/api/v4:
        GitLabAPI:
          version: "4"
    connections:
      https://github.com:
    metadata:
      title: Unfurl Cloud
      description: Open-source platform for collaboratively developing cloud applications
      vendor: OneCommons
      version: 1.0.0
      documentation_url: https://docs.unfurl.cloud
      thumbnail_url: https://unfurl.cloud/unfurl-logo.svg
      source_url: https://github.com/onecommons/unfurl-cloud
      spdx_licenses: MIT
      discovery:
        last_checked: "2023-09-24T15:30:00Z"
        sources:
          https://unfurl.cloud/api/v1/metadata:
    policies:
      terms_of_service: https://unfurl.cloud/terms
      privacy_policy: https://unfurl.cloud/privacy
    instantiated_by:
      "#/instantiations/2023-09-24T15:31:00Z":
types:
  Zulip@unfurl.cloud/onecommons/blueprints/zulip:
    kind: component
    source: git://unfurl.cloud/onecommons/blueprints/zulip.git#:types/app.yaml
    metadata:
      title: Zulip
    extends:
    - unfurl.nodes.WebApp@unfurl.cloud/onecommons/std:generic_types
    - WebApp@unfurl.cloud/onecommons/std:generic_types
  software.Nginx@unfurl.cloud/onecommons/std:
    kind: component
    metadata:
      title: Nginx Web Server
    extends:
    - software.WebServer@unfurl.cloud/onecommons/std:generic_types
"""

    temp_path = str(tmp_path / "cloudmap.yml")
    Path(temp_path).write_text(cloudmap_yaml)

    try:
        # This should validate the schema successfully
        db = open_store(temp_path)

        # Verify repositories loaded correctly
        assert len(db.repositories) == 1
        assert "git://github.com/onecommons/unfurl.git" in db.repositories

        # Verify artifacts loaded correctly
        assert "artifacts" in db.db
        assert "pkg:oci:docker.io/library/nginx" in db.artifacts
        artifact = db.get_artifact("pkg:oci:docker.io/library/nginx")
        assert artifact
        assert isinstance(artifact.type, TypeRefs)
        assert "cloudmap.artifacts.oci.Image" in artifact.type.types
        assert artifact.immutable is False
        assert len(artifact.contains) == 1
        assert len(artifact.instantiated_by) == 1

        # Verify instantiations loaded correctly
        assert "instantiations" in db.db
        assert len(db.instantiations) == 2

        # Get the build instantiation (ignore exact timestamp key)
        build_instantiation = None
        for key, inst in db.instantiations.items():
            if "cloudmap.artifacts.IntotoAttestation" in inst.type.types:
                build_instantiation = inst
                assert inst.source == "https://github.com/onecommons/unfurl#:."
                assert (
                    inst.source_revision == "f5da8de13ae2dcce293508c4ccac9b373e66dd49"
                )
                break
        assert build_instantiation is not None, "Build instantiation not found"

        # Verify instantiates uses typedURLs structure
        instantiates = artifact.instantiates
        assert isinstance(instantiates, dict)
        # label-form entries are keyed by (label, "")
        assert ("web", "") in instantiates
        web = instantiates[("web", "")]
        assert isinstance(web, TypeRefs)
        assert web.types["software.WebServer"]["version"] == "1.25"
        assert ("http", "") in instantiates
        http = instantiates[("http", "")]
        assert isinstance(http, TypeRefs)
        assert http.types["software.HTTPServer"] is None

        # Verify dependencies uses typeRef structure
        assert artifact.dependencies == {
            ("os", ""): TypeRefs({"software.Linux": {"version": ">=5.0"}})
        }

        assert artifact.metadata.title == "Nginx Web Server"
        assert len(artifact.metadata.platforms) == 2
        assert artifact.metadata.discovery.last_checked == "2023-09-24T15:30:00Z"
        assert len(artifact.metadata.discovery.sources) == 2

        # Verify versions loaded correctly
        versions = artifact.versions
        assert len(versions) == 2
        version_by_digest = db.get_artifact(
            "pkg:oci:docker.io/library/nginx@sha256:f5da8de13ae2dcce293508c4ccac9b373e66dd49"
        )
        assert version_by_digest, list(db.artifacts)
        assert "@sha256:f5da8de13ae2dcce293508c4ccac9b373e66dd49" in versions
        # assert "pkg:oci:docker.io/library/nginx:latest" in versions

        # Verify version by digest
        assert (
            version_by_digest.digest
            == "sha256:f5da8de13ae2dcce293508c4ccac9b373e66dd49"
        )
        assert version_by_digest.immutable is True

        # Verify version by tag
        version_latest = db.get_artifact("pkg:oci:docker.io/library/nginx?tag=latest")
        assert version_latest, list(db.artifacts)
        assert (
            version_latest.digest == "sha256:f5da8de13ae2dcce293508c4ccac9b373e66dd49"
        )
        assert version_latest.immutable is False
        assert version_latest.metadata.version == "latest"

        # Verify services loaded correctly
        assert "services" in db.db
        assert "https://unfurl.cloud" in db.services
        service = db.services["https://unfurl.cloud"]

        # Verify type uses typeRef structure
        service_type = service.type
        assert isinstance(service_type, TypeRefs)
        assert "WebApp@unfurl.cloud/onecommons/std:generic_types" in service_type.types
        assert (
            service_type.types["WebApp@unfurl.cloud/onecommons/std:generic_types"][
                "version"
            ]
            == "1.0"
        )

        # Verify capabilities uses typeRef structure (capabilities are in service.type)
        assert "capabilities.GitOps" in service_type.types
        assert service_type.types["capabilities.GitOps"] is None
        assert "capabilities.CICD" in service_type.types
        assert service_type.types["capabilities.CICD"]["version"] == ">=2.0"

        assert len(service.endpoints) == 1
        assert len(service.connections) == 1
        assert service.metadata.title == "Unfurl Cloud"
        assert service.metadata.spdx_licenses == "MIT"
        assert len(service.instantiated_by) == 1
        assert service.metadata.discovery.last_checked == "2023-09-24T15:30:00Z"
        assert len(service.metadata.discovery.sources) == 1

        # Get the deployment instantiation (ignore exact timestamp key)
        deployment_instantiation = None
        for key, inst in db.instantiations.items():
            if "cloudmap.artifacts.unfurl.Ensemble" in inst.type.types:
                deployment_instantiation = inst
                assert (
                    inst.source
                    == "git://unfurl.cloud/onecommons/unfurl_cloud_prod.git#:v1:prod"
                )
                assert inst.revision == "f5da8de13ae2dcce293508c4ccac9b373e66dd49"
                break
        assert deployment_instantiation is not None, (
            "Deployment instantiation not found"
        )

        # Verify types loaded correctly
        assert "types" in db.db
        assert len(db.types) == 2

        # Verify Zulip service type
        assert "Zulip@unfurl.cloud/onecommons/blueprints/zulip" in db.types
        zulip_type = db.types["Zulip@unfurl.cloud/onecommons/blueprints/zulip"]
        assert zulip_type.kind == "component"
        assert zulip_type.metadata.title == "Zulip"
        assert (
            zulip_type.source
            == "git://unfurl.cloud/onecommons/blueprints/zulip.git#:types/app.yaml"
        )

        # Verify extends is an array of strings
        extends = zulip_type.extends
        assert isinstance(extends, list)
        assert len(extends) == 2
        assert (
            "unfurl.nodes.WebApp@unfurl.cloud/onecommons/std:generic_types" in extends
        )
        assert "WebApp@unfurl.cloud/onecommons/std:generic_types" in extends

        # Verify Nginx software type
        assert "software.Nginx@unfurl.cloud/onecommons/std" in db.types
        nginx_type = db.types["software.Nginx@unfurl.cloud/onecommons/std"]
        assert nginx_type.kind == "component"
        assert nginx_type.metadata.title == "Nginx Web Server"
        assert not nginx_type.source  # Optional field not provided

        # Verify extends for Nginx is an array
        nginx_extends = nginx_type.extends
        assert isinstance(nginx_extends, list)
        assert len(nginx_extends) == 1
        assert (
            "software.WebServer@unfurl.cloud/onecommons/std:generic_types"
            in nginx_extends
        )

    finally:
        # Clean up temp file
        os.unlink(temp_path)


@pytest.mark.parametrize("self_first", [True, False])
def test_get_cloudmap_types(mocker, self_first: bool):
    """Test get_cloudmap_types with mocked load_yaml_from_cache. A type's
    ``extends`` starts with the type itself whether or not its record's
    does, as an older record's did."""
    from unfurl.server.cache import get_cloudmap_types, CLOUDMAP_BRANCH
    from unfurl.server.cloudmap import CLOUDMAP_PROJECT
    import yaml

    # Parse the expected_types_cloudmap YAML string
    cloudmap_doc = yaml.safe_load(expected_types_cloudmap)
    if not self_first:
        for name, record in cloudmap_doc["types"].items():
            record["extends"] = [n for n in record["extends"] if n != name]

    # Variable to capture the CloudMapDB instance
    captured_db = None

    # Create a wrapper for CloudMapDB to capture the instance
    original_cloudmapdb = CloudMapDB

    def cloudmapdb_wrapper(*args, **kwargs):
        nonlocal captured_db
        captured_db = original_cloudmapdb(*args, **kwargs)
        return captured_db

    # Mock load_yaml_from_cache to return the parsed cloudmap
    with patch("unfurl.server.cache.load_yaml_from_cache") as mock_load_yaml:
        mock_load_yaml.return_value = (None, cloudmap_doc)

        # Spy on CloudMapDB to capture the instance
        with patch("unfurl.server.cache.CloudMapDB", side_effect=cloudmapdb_wrapper):
            # Create a mock CacheEntry (we just need something to pass in)
            mock_cache_entry = Mock()

            # Call the function, as a request handler would
            from unfurl.server.serve import app

            with app.test_request_context():
                err, types = get_cloudmap_types(CLOUDMAP_PROJECT, mock_cache_entry, True)

            # Verify load_yaml_from_cache was called correctly
            mock_load_yaml.assert_called_once_with(
                CLOUDMAP_PROJECT,
                CLOUDMAP_BRANCH,
                "cloudmap.yaml",
                mock_cache_entry,
                None,
            )

            # Verify no error
            assert err is None

            # Verify the db was captured
            assert isinstance(captured_db, CloudMapDB)
            assert captured_db.get_repository(
                "git://unfurl.cloud/onecommons/blueprints/cronicle.git#:ensemble-template.yaml%23spec/service_template"
            )

            # Verify we got the expected type
            assert "CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle" in types

            # Verify the type has the expected properties
            cronicle_type = types[
                "CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle"
            ]
            assert cronicle_type == {
                "__typename": "ResourceType",
                "name": "CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle",
                "requirements": [],
                "extends": [
                    "CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle",
                    "unfurl.nodes.WebApp@unfurl.cloud/onecommons/std:generic_types",
                    "WebApp@unfurl.cloud/onecommons/std:generic_types",
                    "_ContainerAppBase@unfurl.cloud/onecommons/std:generic_types",
                    "App@unfurl.cloud/onecommons/std:generic_types",
                    "tosca.nodes.Root",
                    "tosca.capabilities.Node",
                    "tosca.capabilities.Root",
                ],
                "title": "CronicleApp",
                "_sourceinfo": {
                    "file": "ensemble-template.yaml#spec/service_template",
                    "url": "https://unfurl.cloud/onecommons/blueprints/cronicle.git",
                    "incomplete": True,
                },
                "inputsSchema": {},
                "description": "A simple, distributed task scheduler and runner with a web based UI.",
                "implementations": ["connect", "create"],
                "directives": ["substitute"],
                "icon": "https://unfurl.cloud/onecommons/blueprints/cronicle/-/avatar",
            }


def test_get_cloudmap_types_reads_what_the_analyzer_recorded() -> None:
    """A type's recorded implementations and thumbnail win; a type analyzed
    before they were recorded keeps the defaults."""
    from unfurl.server.cache import _get_cloudmap_types
    from unfurl.tosca_plugins.cloudmap_defs import TOSCA_METADATA_EXTENSION

    blueprint = {"cloudmap.artifacts.tosca.ServiceTemplate": {"version": 0.1}}
    doc = CloudMapDB.make_empty_cloudmap()
    doc["artifacts"] = {
        "git://example.com/org/new.git#:ensemble-template.yaml": {
            "type": blueprint,
            "instantiates": {"app": {"New@example.com/org/new": None}},
            "metadata": {"thumbnail_url": "https://example.com/repo.png"},
        },
        "git://example.com/org/old.git#:ensemble-template.yaml": {
            "type": blueprint,
            "instantiates": {"app": {"Old@example.com/org/old": None}},
            "metadata": {"thumbnail_url": "https://example.com/old-repo.png"},
        },
    }
    doc["types"] = {
        "New@example.com/org/new": {
            "name": "New@example.com/org/new",
            "kind": "component",
            "metadata": {"thumbnail_url": "https://example.com/type.png"},
            TOSCA_METADATA_EXTENSION: {"implementations": ["create"]},
        },
        "Old@example.com/org/old": {"name": "Old@example.com/org/old", "kind": "component"},
    }
    types = _get_cloudmap_types(CloudMapDB("", contents=doc))

    new = types["New@example.com/org/new"]
    assert new["implementations"] == ["create"]
    assert new["icon"] == "https://example.com/type.png"
    assert new["directives"] == ["substitute"]
    old = types["Old@example.com/org/old"]
    assert old["implementations"] == ["connect", "create"]
    assert old["icon"] == "https://example.com/old-repo.png"



def test_get_cloudmap_types_through_a_proxy_reads_repositories_alone() -> None:
    """Through a cloudmap server the types are the same, and each blueprint's
    repository is fetched without the records it leads to."""
    import yaml
    from unfurl.cloudmap.proxy import CloudMapProxy
    from unfurl.server.cache import get_cloudmap_types
    from unfurl.server.cloudmap import CLOUDMAP_PROJECT
    from unfurl.server.serve import app

    doc = yaml.safe_load(expected_types_cloudmap)
    follows: List[str] = []

    def get(url: str, params: List[Tuple[str, str]], **kw: object) -> Mock:
        query = dict(params)
        section = query["kind"]
        records = doc.get(section) or {}
        if "key" in query:
            follows.append(query["follow"])
            records = {k: v for k, v in records.items() if k == query["key"]}
        response = Mock(status_code=200, ok=True, text="")
        response.json.return_value = {"result": {section: records}}
        return response

    session = Mock()
    session.get.side_effect = get
    proxy = CloudMapProxy("https://server.example.com", session=session)
    with app.test_request_context():
        with patch("unfurl.server.cache.get_cloudmap_proxy", return_value=proxy):
            _, types = get_cloudmap_types(CLOUDMAP_PROJECT, Mock())
        with patch(
            "unfurl.server.cache.load_yaml_from_cache", return_value=(None, doc)
        ):
            _, expected = get_cloudmap_types(CLOUDMAP_PROJECT, Mock())
    assert types and types == expected
    assert follows and set(follows) == {"0"}, follows


# ---------------------------------------------------------------------------
# /cloudmap endpoint tests
#
# Mirror the Rust integration tests in
# rust/server/tests/test_cloudmap.rs. They follow the
# test_get_cloudmap_types() pattern: mock load_yaml_from_cache so the handler
# operates on a fixed cloudmap dict, then exercise the route via
# Flask's test client.
#
# We load the same fixture used by the Rust crate so the BFS expectations
# stay in lock-step across both implementations.
# ---------------------------------------------------------------------------


def _load_cloudmap_fixture():
    """Read tests/fixtures/expected_cloudmap.yaml."""
    import yaml as _yaml

    here = os.path.dirname(os.path.abspath(__file__))
    fixture_path = os.path.join(here, "fixtures", "expected_cloudmap.yaml")
    with open(fixture_path) as f:
        return _yaml.safe_load(f)


@pytest.fixture
def cloudmap_test_client():
    """Yield a Flask test client wired to the unfurl server app, with
    `unfurl.server.cache.load_yaml_from_cache` patched to return the cloudmap
    fixture from ``tests/fixtures/``."""
    from unfurl.server.serve import app

    cloudmap_doc = _load_cloudmap_fixture()
    with patch("unfurl.server.cache.load_yaml_from_cache") as mock_load_yaml:
        mock_load_yaml.return_value = (None, cloudmap_doc)
        with app.test_client() as client:
            yield client


def test_cloudmap_endpoint_full_document(cloudmap_test_client):
    resp = cloudmap_test_client.get("/cloudmap")
    assert resp.status_code == 200
    body = resp.get_json()
    assert isinstance(body, dict)
    primary = body["result"]
    assert "repositories" in primary
    assert "artifacts" in primary
    # no key was supplied, so nothing was followed and the key is absent
    assert "followed" not in body


def test_cloudmap_endpoint_kind_only(cloudmap_test_client):
    resp = cloudmap_test_client.get("/cloudmap?kind=repositories")
    assert resp.status_code == 200
    body = resp.get_json()
    primary = body["result"]
    assert "repositories" in primary
    assert "artifacts" not in primary
    assert "followed" not in body


def test_cloudmap_endpoint_kind_and_key(cloudmap_test_client):
    from urllib.parse import quote

    key = "git://unfurl.cloud/onecommons/blueprints/odoo.git"
    resp = cloudmap_test_client.get(f"/cloudmap?kind=repositories&key={quote(key)}")
    assert resp.status_code == 200
    body = resp.get_json()
    primary = body["result"]
    assert list(primary["repositories"].keys()) == [key]
    assert "followed" not in body


def test_cloudmap_endpoint_missing_key(cloudmap_test_client):
    resp = cloudmap_test_client.get(
        "/cloudmap?kind=repositories&key=git://no/such/repo.git"
    )
    assert resp.status_code == 404


def test_cloudmap_endpoint_follow_walks_graph(cloudmap_test_client):
    from urllib.parse import quote

    key = "git://unfurl.cloud/onecommons/blueprints/odoo.git"
    resp = cloudmap_test_client.get(
        f"/cloudmap?kind=repositories&key={quote(key)}&follow=10"
    )
    assert resp.status_code == 200
    body = resp.get_json()
    followed = body["followed"]
    assert followed, "follow=10 should reach at least one record"

    # Collect every key across every section in the followed dict.
    keys = []
    for section, records in followed.items():
        for k in records:
            keys.append(k)
    keys.sort()
    # The Python CloudMapGraphWalker traverses more edges than the Rust
    # BFS — it follows type references and the original (un-normalised)
    # artifact URLs — so the reachable set is larger and slightly
    # different from rust/server/tests/test_cloudmap.rs.
    # an artifact's own repository is an edge, so the unfurl-types package,
    # which the cloudmap holds no record of, leads to its repository and
    # what that contains without being returned itself
    expected = sorted([
        "Odoo@unfurl.cloud/onecommons/blueprints/odoo",
        "PostgresDB@unfurl.cloud/onecommons/unfurl-types",
        "git://unfurl.cloud/onecommons/blueprints/odoo.git#:.gitlab-ci.yml",
        "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template",
        "git://unfurl.cloud/onecommons/unfurl-types.git",
        "git://unfurl.cloud/onecommons/unfurl-types.git#:.gitlab-ci.yml",
        "git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml",
        "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest",
        "unfurl.relationships.ConnectsTo.AWSAccount",
        "unfurl.relationships.ConnectsTo.GoogleCloudProject",
    ])
    assert keys == expected
    # a type reference is followed to the type, never to a repository its
    # name parses as ("Odoo@unfurl.cloud/..." as a git url)
    assert "Odoo@unfurl.cloud/onecommons/blueprints/odoo" in followed["types"]
    assert "Odoo@unfurl.cloud/onecommons/blueprints/odoo" not in followed["repositories"]

    ensemble = followed["artifacts"][
        "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template"
    ]
    assert "type" in ensemble


def test_cloudmap_endpoint_follow_caps_record_count(cloudmap_test_client):
    from urllib.parse import quote

    key = "git://unfurl.cloud/onecommons/blueprints/odoo.git"
    resp = cloudmap_test_client.get(
        f"/cloudmap?kind=repositories&key={quote(key)}&follow=2"
    )
    assert resp.status_code == 200
    body = resp.get_json()
    total = sum(len(records) for records in body["followed"].values())
    assert total == 2


def test_cloudmap_endpoint_follow_zero(cloudmap_test_client):
    from urllib.parse import quote

    key = "git://unfurl.cloud/onecommons/blueprints/odoo.git"
    resp = cloudmap_test_client.get(
        f"/cloudmap?kind=repositories&key={quote(key)}&follow=0"
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert "followed" not in body


def test_cloudmap_endpoint_follow_without_key_walks_from_the_matches(
    cloudmap_test_client,
):
    """A walk needs no key: it starts from every record the query selected,
    so a filtered query returns its neighbourhood."""
    resp = cloudmap_test_client.get("/cloudmap?kind=repositories&follow=100")
    assert resp.status_code == 200
    body = resp.get_json()
    roots = set(body["result"]["repositories"])
    assert roots, "fixture should have repositories to walk from"

    followed = body["followed"]
    assert followed, "the repositories reference records in other sections"
    # The roots are already in `result`; `followed` is what they reach.
    assert "repositories" not in followed or not (set(followed["repositories"]) & roots)
    assert set(followed) - {"repositories"}, (
        f"should reach other sections: {list(followed)}"
    )


def test_cloudmap_endpoint_follow_caps_a_keyless_walk(cloudmap_test_client):
    resp = cloudmap_test_client.get("/cloudmap?kind=repositories&follow=3")
    assert resp.status_code == 200
    followed = resp.get_json()["followed"]
    total = sum(len(records) for records in followed.values())
    assert total == 3


def test_cloudmap_endpoint_follow_from_every_record_finds_nothing_new(
    cloudmap_test_client,
):
    """With every record a root, the walk returns nothing: it names a record
    by its own key however an edge spells its url, and it doesn't return the
    artifacts it invents for typed urls the cloudmap has no record at."""
    resp = cloudmap_test_client.get("/cloudmap?follow=10")
    assert resp.status_code == 200
    assert resp.get_json()["followed"] == {}


# ---------------------------------------------------------------------------
# GET /cloudmap paging
# ---------------------------------------------------------------------------

from urllib.parse import quote


def _walk_pages(client, url, page_size):
    """Page through ``url`` and return the accumulated (section, key) pairs
    in the order the server returned them, plus the number of requests."""
    seen = []
    token = None
    requests = 0
    while True:
        paged = f"{url}&limit={page_size}"
        if token:
            paged += f"&page_token={quote(token)}"
        resp = client.get(paged)
        requests += 1
        assert resp.status_code == 200, resp.get_data(as_text=True)
        body = resp.get_json()
        assert set(body) <= {"result", "next_page_token"}, (
            "a paged request is keyless, so it never asks to follow"
        )
        for section, entries in body["result"].items():
            for k in entries:
                seen.append((section, k))
        token = body.get("next_page_token")
        if not token:
            return seen, requests
        assert requests < 100, "paging failed to terminate"


def test_cloudmap_endpoint_paged_walk_matches_unpaged(cloudmap_test_client):
    """Pages concatenate to exactly the unpaged section: no gaps, no repeats."""
    unpaged = cloudmap_test_client.get("/cloudmap?kind=repositories").get_json()[
        "result"
    ]
    expected = sorted(unpaged["repositories"])

    seen, requests = _walk_pages(cloudmap_test_client, "/cloudmap?kind=repositories", 2)
    assert requests > 1, "fixture should need several pages at limit=2"
    assert [s for s, _ in seen] == ["repositories"] * len(seen)
    keys = [k for _, k in seen]
    assert keys == sorted(keys), "records come back in key order"
    assert keys == expected


def test_cloudmap_endpoint_paged_full_document(cloudmap_test_client):
    """Paging the whole document spans sections in path order and drops
    the envelope keys, which aren't records."""
    seen, _ = _walk_pages(cloudmap_test_client, "/cloudmap?", 3)
    sections = [s for s, _ in seen]
    assert "apiVersion" not in sections and "metadata" not in sections
    # section order follows "/"-prefixed path order, and each section's
    # records are contiguous
    assert sections == sorted(sections, key=lambda s: "/" + s)
    unpaged = cloudmap_test_client.get("/cloudmap").get_json()["result"]
    expected = {
        (section, k)
        for section, entries in unpaged.items()
        if isinstance(entries, dict) and section not in ("metadata",)
        for k in entries
    }
    assert set(seen) == expected


def test_cloudmap_endpoint_paging_last_page_has_no_token(cloudmap_test_client):
    """A limit at or above the section size answers in one page."""
    unpaged = cloudmap_test_client.get("/cloudmap?kind=repositories").get_json()[
        "result"
    ]
    size = len(unpaged["repositories"])
    for limit in (size, size + 5):
        body = cloudmap_test_client.get(
            f"/cloudmap?kind=repositories&limit={limit}"
        ).get_json()
        assert "next_page_token" not in body, f"limit={limit} should be one page"
        assert len(body["result"]["repositories"]) == size


def test_cloudmap_endpoint_paging_empty_result(cloudmap_test_client):
    """A page with nothing in it is an empty document, not an error."""
    resp = cloudmap_test_client.get(
        "/cloudmap?kind=artifacts&type=no.such.Type&limit=5"
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["result"] == {}
    assert "next_page_token" not in body


def test_cloudmap_endpoint_paging_with_type_filter(cloudmap_test_client):
    """`type` narrows before the page is cut, so a paged walk and an
    unpaged query return the same records."""
    url = "/cloudmap?kind=artifacts&type=cloudmap.artifacts.GitLabPipeline"
    unpaged = cloudmap_test_client.get(url).get_json()["result"]
    expected = sorted(unpaged.get("artifacts", {}))
    assert expected, "fixture should have GitLabPipeline artifacts"

    seen, _ = _walk_pages(cloudmap_test_client, url, 1)
    assert sorted(k for _, k in seen) == expected


def test_cloudmap_endpoint_paging_rejects_key(cloudmap_test_client):
    key = "git://unfurl.cloud/onecommons/blueprints/odoo.git"
    resp = cloudmap_test_client.get(
        f"/cloudmap?kind=repositories&key={quote(key)}&limit=2"
    )
    assert resp.status_code == 400
    body = resp.get_json()
    assert body["code"] == "BAD_REQUEST", body
    assert "limit cannot be combined with key" in body["message"]


def test_graph_endpoint_reports_a_missing_record(cloudmap_test_client):
    """/cloudmap/graph answers a URL it can't find with a `NOT_FOUND` ErrorResponse.

    `cloudmap_graph_json` reports a missing record by returning a document whose
    only key is `error`, which used to be served as the response body as-is --
    a shape found nowhere else and in no schema.
    """
    resp = cloudmap_test_client.get("/cloudmap/graph?url=nonexistent://url")
    assert resp.status_code == 404, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["code"] == "NOT_FOUND", body
    assert "Record not found" in body["message"], body
    assert "error" not in body, body


def test_graph_endpoint_ignores_its_bound(cloudmap_test_client):
    """The Python server takes ``depth`` and ``limit`` and returns the whole
    walk; out of range, they're a 422."""
    url = "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template"
    whole = cloudmap_test_client.get("/cloudmap/graph", query_string={"url": url})
    assert whole.status_code == 200, whole.get_data(as_text=True)
    bounded = cloudmap_test_client.get(
        "/cloudmap/graph", query_string={"url": url, "depth": 1, "limit": 1}
    )
    assert bounded.get_json() == whole.get_json()
    assert "truncated" not in bounded.get_json()
    for bound in ({"depth": -1}, {"limit": 0}, {"limit": 10001}):
        resp = cloudmap_test_client.get(
            "/cloudmap/graph", query_string={"url": url, **bound}
        )
        assert resp.status_code == 422, bound


def test_cloudmap_endpoint_paging_follows_from_the_page(cloudmap_test_client):
    """A paged walk starts from that page's records -- never from one the
    page doesn't contain -- and the cap applies per page."""
    resp = cloudmap_test_client.get("/cloudmap?kind=repositories&limit=2&follow=10")
    assert resp.status_code == 200
    body = resp.get_json()
    page = set(body["result"]["repositories"])
    assert len(page) == 2
    followed = body["followed"]
    assert followed, "the page's repositories reference other records"
    assert sum(len(v) for v in followed.values()) <= 10

    # The neighbourhood belongs to this page: walking the same two records
    # unpaged gives the same followed set.
    unpaged = cloudmap_test_client.get("/cloudmap?kind=repositories&follow=10")
    assert unpaged.status_code == 200
    # (different roots, so only assert the page's own walk is self-consistent)
    again = cloudmap_test_client.get(
        "/cloudmap?kind=repositories&limit=2&follow=10"
    ).get_json()
    assert again["followed"] == followed
    assert set(again["result"]["repositories"]) == page


def test_cloudmap_endpoint_paging_rejects_bad_limit(cloudmap_test_client):
    for bad in ("0", "-1"):
        resp = cloudmap_test_client.get(f"/cloudmap?kind=repositories&limit={bad}")
        assert resp.status_code == 422, f"limit={bad} should fail schema validation"


def test_cloudmap_endpoint_paging_rejects_bad_token(cloudmap_test_client):
    # no delimiter, empty key, and a section that isn't one -- the last
    # would otherwise resume from the wrong place in the ordering
    for bad in ("repositories", quote("repositories/"), "nosuchsection/key"):
        resp = cloudmap_test_client.get(
            f"/cloudmap?kind=repositories&limit=2&page_token={bad}"
        )
        assert resp.status_code == 400, f"page_token={bad} should be rejected"


def test_cloudmap_endpoint_paging_survives_deleted_anchor(cloudmap_test_client):
    """The cursor is a value, not a row reference: dropping the record it
    names still resumes at the right place."""
    from unfurl.server.cloudmap import _encode_page_token

    unpaged = cloudmap_test_client.get("/cloudmap?kind=repositories").get_json()[
        "result"
    ]
    keys = sorted(unpaged["repositories"])
    assert len(keys) > 2
    # a token naming a key that was never in the document at all
    token = _encode_page_token("/repositories", keys[0] + "\x01gone")
    resp = cloudmap_test_client.get(
        f"/cloudmap?kind=repositories&limit=50&page_token={quote(token)}"
    )
    assert resp.status_code == 200
    assert sorted(resp.get_json()["result"]["repositories"]) == keys[1:]


def test_page_token_round_trips_and_is_stable():
    """The wire format is pinned: the rust server mints byte-identical
    tokens, and a walk can cross between the two implementations."""
    from unfurl.server.cloudmap import _decode_page_token, _encode_page_token

    assert _encode_page_token("/artifacts", "pkg:x") == "artifacts/pkg:x"
    assert _decode_page_token(_encode_page_token("/artifacts", "pkg:x")) == (
        "/artifacts",
        "pkg:x",
    )
    # non-ASCII keys survive the round trip
    assert _decode_page_token(_encode_page_token("/types", "é-type")) == (
        "/types",
        "é-type",
    )


def test_instantiation_versions():
    """Test that Instantiation versions property works correctly with type inheritance and serialization."""
    import json

    # Create an Instantiation with versions as dicts
    inst_data = {
        "url": "test-inst",
        "type": {"software.Nginx": None},
        "versions": {
            "v1": {"digest": "sha256:abc123"},
            "v2": {
                "digest": "sha256:def456",
                "type": {"software.Nginx": {"version": "1.25"}},
            },
        },
    }

    inst = Instantiation(**inst_data)

    # Verify versions were converted to Instantiation instances
    assert isinstance(inst.versions["v1"], Instantiation)
    assert isinstance(inst.versions["v2"], Instantiation)

    # Verify type inheritance from parent
    assert inst.versions["v1"].type.types == {"software.Nginx": None}
    # v2 specifies its own type, should not inherit
    assert inst.versions["v2"].type.types == {"software.Nginx": {"version": "1.25"}}

    # Verify other properties
    assert inst.versions["v1"].digest == "sha256:abc123"
    assert inst.versions["v2"].digest == "sha256:def456"

    assert inst.versions["v2"]._parent == inst

    # Test serialization
    result = inst.asdict()
    assert "versions" in result
    assert "v1" in result["versions"]
    assert "v2" in result["versions"]
    assert result["versions"]["v1"]["digest"] == "sha256:abc123"
    assert result["versions"]["v2"]["digest"] == "sha256:def456"

    # Verify the result is JSON serializable
    json_str = json.dumps(result)
    assert json_str  # Should not raise an exception

    # Test round-trip: deserialize and recreate
    recreated = Instantiation(url="test-inst", **result)
    assert isinstance(recreated.versions["v1"], Instantiation)
    assert recreated.versions["v1"].digest == "sha256:abc123"


def test_release_schedule():
    """Test that Service release_schedule property works correctly with serialization."""
    import json

    # Create a Service with release_schedule (formerly migrations)
    service_data = {
        "url": "https://example.com/api",
        "type": {"service.API": None},
        "status": "production",
        "release_schedule": [
            {
                "url": "https://new-example.com/api",
                "status": "production",
                "effective_date": "2026-03-01T00:00:00Z",
            },
            {
                "url": "https://example.com/api/v2",
                "status": "beta",
                "effective_date": "2026-02-15T00:00:00Z",
            },
        ],
    }

    service = Service(**service_data)

    # Verify release_schedule field
    assert len(service.release_schedule) == 2
    assert service.release_schedule[0].url == "https://new-example.com/api"
    assert service.release_schedule[0].status == "production"
    assert service.release_schedule[0].effective_date == "2026-03-01T00:00:00Z"
    assert service.release_schedule[1].url == "https://example.com/api/v2"
    assert service.release_schedule[1].status == "beta"
    assert service.release_schedule[1].effective_date == "2026-02-15T00:00:00Z"

    # Test serialization
    result = service.asdict()
    assert "release_schedule" in result
    assert len(result["release_schedule"]) == 2
    assert result["release_schedule"][0]["url"] == "https://new-example.com/api"
    assert result["release_schedule"][0]["status"] == "production"
    assert result["release_schedule"][1]["url"] == "https://example.com/api/v2"

    # Verify it's JSON serializable
    json_str = json.dumps(result)
    assert json_str  # Should not raise an exception

    # Test round-trip: deserialize and recreate
    recreated = Service(url="https://example.com/api", **result)
    assert len(recreated.release_schedule) == 2
    assert recreated.release_schedule[0].url == "https://new-example.com/api"


def test_is_git_url():
    """Test the _is_git_url static method with various URL formats."""
    from unfurl.cloudmap import CloudMap

    # git scheme or .git suffix
    assert CloudMap._is_git_url("git://github.com/org/repo") is True
    assert CloudMap._is_git_url("git+https://github.com/org/repo") is True
    assert CloudMap._is_git_url("git+ssh://github.com/org/repo") is True
    assert CloudMap._is_git_url("https://github.com/org/repo.git") is True
    assert CloudMap._is_git_url("https://example.com/repo.git") is True
    assert CloudMap._is_git_url("https://example.com/repo.git#:path/file") is True
    # github.com "org/repo" paths are treated as git repos even without .git
    assert CloudMap._is_git_url("https://github.com/org/repo") is True
    assert CloudMap._is_git_url("https://github.com/org/repo/subdir") is True
    # unfurl.cloud project paths (no hyphen) are git repos too
    assert CloudMap._is_git_url("https://unfurl.cloud/org/repo") is True
    assert CloudMap._is_git_url("https://unfurl.cloud/org/repo/name") is True
    assert CloudMap._is_git_url("https://unfurl.cloud/org/repo-name") is True
    assert CloudMap._is_git_url("https://unfurl.cloud/org/repo/-/pipelines") is False
    # other hosts without a git scheme or .git suffix are not git URLs
    assert CloudMap._is_git_url("https://gitlab.com/org/repo") is False
    assert CloudMap._is_git_url("https://example.com/service") is False
    assert (
        CloudMap._is_git_url("pkg:oci/nginx?repository_url=docker.io/library/nginx")
        is False
    )


def test_find_host_config_longest_path_match():
    """_find_host_config should prefer the host whose URL path is the longest prefix match."""
    hosts = {
        "broad": {"url": "https://gitlab.com", "type": "gitlab"},
        "org": {"url": "https://gitlab.com/myorg", "type": "gitlab"},
        "team": {"url": "https://gitlab.com/myorg/team", "type": "gitlab"},
        "other": {"url": "https://other.com/foo", "type": "gitlab"},
    }

    # Exact org match
    name, config = CloudMap._find_host_config(hosts, "gitlab.com", "myorg/repo")
    assert name == "org"

    # Deeper path matches team
    name, config = CloudMap._find_host_config(hosts, "gitlab.com", "myorg/team/repo")
    assert name == "team"

    # Path not under any org falls back to broad
    name, config = CloudMap._find_host_config(hosts, "gitlab.com", "other-org/repo")
    assert name == "broad"

    # No hostname match
    name, config = CloudMap._find_host_config(hosts, "example.com", "foo")
    assert config is None

    # No path given — broad wins as fallback
    name, config = CloudMap._find_host_config(hosts, "gitlab.com")
    assert name == "broad"

    # Different host entirely
    name, config = CloudMap._find_host_config(hosts, "other.com", "foo/bar")
    assert name == "other"

    # Single host, no path in config — always matches
    single = {"only": {"url": "https://gitlab.com", "type": "gitlab"}}
    name, config = CloudMap._find_host_config(single, "gitlab.com", "anything/here")
    assert name == "only"


# fmt: off
expected_full_graph = """\
CloudMap
├── Repositories
│   ├── Repository git://unfurl.cloud/feb20a/dashboard.git
│   │   └── contains
│   │       ├── Artifact git://unfurl.cloud/feb20a/dashboard.git#:.gitlab-ci.yml
│   │       │   │        (cloudmap.artifacts.GitLabPipeline)
│   │       │   └── repository
│   │       │       └── Repository git://unfurl.cloud/feb20a/dashboard.git [seen]
│   │       ├── Artifact git://unfurl.cloud/feb20a/dashboard.git#:ensemble/ensemble.yaml
│   │       │   │        (cloudmap.artifacts.unfurl.Ensemble)
│   │       │   ├── references
│   │       │   │   └── Artifact git://unfurl.cloud/onecommons/std.git#v1.1.1:.
│   │       │   │       │        (cloudmap.artifacts.unfurl.Package v1.1.1)
│   │       │   │       └── repository
│   │       │   │           └── Repository git://unfurl.cloud/onecommons/std.git
│   │       │   │               └── contains
│   │       │   │                   ├── Artifact git://unfurl.cloud/onecommons/std.git#:.devcontainer/Containerfile
│   │       │   │                   │   │        (cloudmap.artifacts.Containerfile)
│   │       │   │                   │   └── repository
│   │       │   │                   │       └── Repository git://unfurl.cloud/onecommons/std.git [seen]
│   │       │   │                   ├── Artifact git://unfurl.cloud/onecommons/std.git#:.gitlab-ci.yml
│   │       │   │                   │   │        (cloudmap.artifacts.GitLabPipeline)
│   │       │   │                   │   └── repository
│   │       │   │                   │       └── Repository git://unfurl.cloud/onecommons/std.git [seen]
│   │       │   │                   └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
│   │       │   │                       │        (cloudmap.artifacts.tosca.TypeLibrary)
│   │       │   │                       └── repository
│   │       │   │                           └── Repository git://unfurl.cloud/onecommons/std.git [seen]
│   │       │   └── repository
│   │       │       └── Repository git://unfurl.cloud/feb20a/dashboard.git [seen]
│   │       ├── Instantiation git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│   │       │   │             (cloudmap.artifacts.unfurl.Ensemble)
│   │       │   ├── source
│   │       │   │   └── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│   │       │   │       │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1)
│   │       │   │       ├── references
│   │       │   │       │   ├── Artifact git://unfurl.cloud/onecommons/unfurl-types#v0.7.7:.
│   │       │   │       │   │   │        (cloudmap.artifacts.unfurl.Package v0.7.7)
│   │       │   │       │   │   └── repository
│   │       │   │       │   │       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git
│   │       │   │       │   │           └── contains
│   │       │   │       │   │               ├── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:.gitlab-ci.yml
│   │       │   │       │   │               │   │        (cloudmap.artifacts.GitLabPipeline)
│   │       │   │       │   │               │   └── repository
│   │       │   │       │   │               │       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git [seen]
│   │       │   │       │   │               └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
│   │       │   │       │   │                   │        (cloudmap.artifacts.tosca.TypeLibrary)
│   │       │   │       │   │                   └── repository
│   │       │   │       │   │                       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git [seen]
│   │       │   │       │   └── Artifact pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest
│   │       │   │       │       │        (cloudmap.artifacts.oci.Image)
│   │       │   │       ├── dependencies
│   │       │   │       │   ├── Database: PostgresDB@unfurl.cloud/onecommons/unfurl-types
│   │       │   │       │   │   └── extends
│   │       │   │       │   │       └── SqlDB@unfurl.cloud/onecommons/unfurl-types
│   │       │   │       │   ├── aws: unfurl.relationships.ConnectsTo.AWSAccount
│   │       │   │       │   │   └── extends
│   │       │   │       │   │       └── unfurl.relationships.ConnectsTo.CloudAccount
│   │       │   │       │   └── gcp: unfurl.relationships.ConnectsTo.GoogleCloudProject
│   │       │   │       │       └── extends
│   │       │   │       │           └── unfurl.relationships.ConnectsTo.CloudAccount
│   │       │   │       ├── instantiates
│   │       │   │       │   └── the_app: Odoo@unfurl.cloud/onecommons/blueprints/odoo
│   │       │   │       │       ├── extends
│   │       │   │       │       │   └── unfurl.nodes.SoftwareService@unfurl.cloud/onecommons/unfurl-types
│   │       │   │       │       └── source
│   │       │   │       │           └── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│   │       │   │       │               │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1) [seen]
│   │       │   │       └── repository
│   │       │   │           └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git
│   │       │   │               └── contains
│   │       │   │                   ├── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:.gitlab-ci.yml
│   │       │   │                   │   │        (cloudmap.artifacts.GitLabPipeline)
│   │       │   │                   │   └── repository
│   │       │   │                   │       └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git [seen]
│   │       │   │                   ├── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│   │       │   │                   │   │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1, tosca.artifacts.File) [seen]
│   │       │   │                   └── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:unfurl.yaml
│   │       │   │                       │        (cloudmap.artifacts.unfurl.Project)
│   │       │   │                       └── repository
│   │       │   │                           └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git [seen]
│   │       │   ├── instantiated
│   │       │   │   └── Service https://example.com/oodo
│   │       │   │       │       (Odoo@unfurl.cloud/onecommons/blueprints/odoo)
│   │       │   │       └── instantiated_by
│   │       │   │           ├── Instantiation git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│   │       │   │           │   │             (cloudmap.artifacts.unfurl.Ensemble) [seen]
│   │       │   │           └── Artifact git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│   │       │   │               │        Odoo (cloudmap.artifacts.unfurl.Ensemble v0.1)
│   │       │   │               ├── references
│   │       │   │               │   ├── Artifact git://unfurl.cloud/onecommons/std.git#v1.1.1:.
│   │       │   │               │   │   │        (cloudmap.artifacts.unfurl.Package v1.1.1) [seen]
│   │       │   │               │   └── Artifact pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest
│   │       │   │               │       │        (cloudmap.artifacts.oci.Image) [seen]
│   │       │   │               ├── dependencies
│   │       │   │               │   ├── aws: unfurl.relationships.ConnectsTo.AWSAccount
│   │       │   │               │   ├── gcp: unfurl.relationships.ConnectsTo.GoogleCloudProject
│   │       │   │               │   └── odoo-aws-1: unfurl.relationships.ConnectsTo.AWSAccount
│   │       │   │               ├── instantiates
│   │       │   │               │   └── the_app: Odoo@unfurl.cloud/onecommons/blueprints/odoo
│   │       │   │               └── repository
│   │       │   │                   └── Repository git://unfurl.cloud/feb20a/dashboard.git [seen]
│   │       │   └── inputs
│   │       │       ├── Artifact git://unfurl.cloud/onecommons/std.git#v1.1.1:.
│   │       │       │   │        (cloudmap.artifacts.unfurl.Package v1.1.1) [seen]
│   │       │       ├── Artifact pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest
│   │       │       │   │        (cloudmap.artifacts.oci.Image) [seen]
│   │       │       └── implementation_requirements: unfurl.relationships.ConnectsTo.AWSAccount
│   │       └── Artifact git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│   │           │        Odoo (cloudmap.artifacts.unfurl.Ensemble) [seen]
│   ├── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git [seen]
│   ├── Repository git://unfurl.cloud/onecommons/std.git [seen]
│   └── Repository git://unfurl.cloud/onecommons/unfurl-types.git [seen]
├── Artifacts
│   ├── Artifact git://unfurl.cloud/feb20a/dashboard.git#:.gitlab-ci.yml
│   │   │        (cloudmap.artifacts.GitLabPipeline) [seen]
│   ├── Artifact git://unfurl.cloud/feb20a/dashboard.git#:ensemble/ensemble.yaml
│   │   │        (cloudmap.artifacts.unfurl.Ensemble) [seen]
│   ├── Artifact git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│   │   │        Odoo (cloudmap.artifacts.unfurl.Ensemble v0.1) [seen]
│   ├── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:.gitlab-ci.yml
│   │   │        (cloudmap.artifacts.GitLabPipeline) [seen]
│   ├── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│   │   │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1) [seen]
│   ├── Artifact git://unfurl.cloud/onecommons/std.git#:.devcontainer/Containerfile
│   │   │        (cloudmap.artifacts.Containerfile) [seen]
│   ├── Artifact git://unfurl.cloud/onecommons/std.git#:.gitlab-ci.yml
│   │   │        (cloudmap.artifacts.GitLabPipeline) [seen]
│   ├── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
│   │   │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
│   ├── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:.gitlab-ci.yml
│   │   │        (cloudmap.artifacts.GitLabPipeline) [seen]
│   ├── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
│   │   │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
│   └── Artifact pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest
│       │        (cloudmap.artifacts.oci.Image) [seen]
├── Instantiations
│   └── Instantiation git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│       │             (cloudmap.artifacts.unfurl.Ensemble) [seen]
├── Services
│   └── Service https://example.com/oodo
│       │       (Odoo@unfurl.cloud/onecommons/blueprints/odoo) [seen]
└── Types
    ├── Type AMIBootImage@unfurl.cloud/onecommons/std:aws/compute
    │   └── extends
    │       └── BootImage@unfurl.cloud/onecommons/std:generic_types
    ├── Type APIServiceApp@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── _ContainerAppBase@unfurl.cloud/onecommons/std:generic_types
    ├── Type AWSMetadata@unfurl.cloud/onecommons/std:aws/compute
    │   └── extends
    │       └── tosca.nodes.Root
    ├── Type AWSRedis@unfurl.cloud/onecommons/std:aws/db
    │   └── extends
    │       └── Redis@unfurl.cloud/onecommons/std:generic_types
    ├── Type AWSRedis@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── Redis@unfurl.cloud/onecommons/unfurl-types
    ├── Type AcmeCertIssuer@unfurl.cloud/onecommons/std:k8s
    │   └── extends
    │       └── unfurl.nodes.K8sResource@unfurl:tosca_plugins/k8s
    ├── Type AcmeGoogleCloudDNSSolver@unfurl.cloud/onecommons/std:k8s
    │   └── extends
    │       └── AcmeDnsSolver@unfurl.cloud/onecommons/std:k8s
    ├── Type AcmeHttpSolver@unfurl.cloud/onecommons/std:k8s
    │   └── extends
    │       └── AcmeCertSolver@unfurl.cloud/onecommons/std:k8s
    ├── Type AtlasService@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── MongoDB@unfurl.cloud/onecommons/std:generic_types
    ├── Type AtlasService@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── MongoDB@unfurl.cloud/onecommons/unfurl-types
    ├── Type AwsRdsMariaDB@unfurl.cloud/onecommons/std:aws/db
    │   └── extends
    │       └── MySQLDB@unfurl.cloud/onecommons/std:generic_types
    ├── Type AwsRdsMariaDB@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── MySQLDB@unfurl.cloud/onecommons/unfurl-types
    ├── Type AwsRdsMySQL@unfurl.cloud/onecommons/std:aws/db
    │   └── extends
    │       └── MySQLDB@unfurl.cloud/onecommons/std:generic_types
    ├── Type AwsRdsMySQL@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── MySQLDB@unfurl.cloud/onecommons/unfurl-types
    ├── Type AwsRdsPostgres@unfurl.cloud/onecommons/std:aws/db
    │   └── extends
    │       └── PostgresDB@unfurl.cloud/onecommons/std:generic_types
    ├── Type AwsRdsPostgres@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── PostgresDB@unfurl.cloud/onecommons/unfurl-types
    ├── Type AwsVolume@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── tosca.nodes.BlockStorage
    ├── Type AwsVolumeAttachment@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── tosca.relationships.AttachesTo
    ├── Type AzureBootImage@unfurl.cloud/onecommons/std:azure/compute
    │   └── extends
    │       └── BootImage@unfurl.cloud/onecommons/std:generic_types
    ├── Type AzureCompute@unfurl.cloud/onecommons/std:azure/compute
    │   └── extends
    │       └── Compute@unfurl.cloud/onecommons/std:generic_types
    ├── Type AzureDNSZone@unfurl.cloud/onecommons/std:dns_services
    │   └── extends
    │       └── unfurl.nodes.DNSZone@unfurl:configurators/templates/dns
    ├── Type AzureDNSZone@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.DNSZone@unfurl.cloud/onecommons/unfurl-types
    ├── Type AzurePublicIP@unfurl.cloud/onecommons/std:azure/compute
    │   └── extends
    │       └── FloatingIP@unfurl.cloud/onecommons/std:generic_types
    ├── Type CloudFlareDNSZone@unfurl.cloud/onecommons/std:dns_services
    │   └── extends
    │       └── unfurl.nodes.DNSZone@unfurl:configurators/templates/dns
    ├── Type CloudFlareDNSZone@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.DNSZone@unfurl.cloud/onecommons/unfurl-types
    ├── Type CloudInitGenerator@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── tosca.nodes.Root
    ├── Type ConnectsTo.AzureEnvironment@unfurl.cloud/onecommons/std:azure/compute
    │   └── extends
    │       └── unfurl.relationships.ConnectsTo.Azure
    ├── Type ConnectsTo.AzureEnvironment@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.relationships.ConnectsTo.Azure
    ├── Type ConnectsTo.DigitalOceanEnvironment@unfurl.cloud/onecommons/std:digitalocean/compute
    │   └── extends
    │       └── unfurl.relationships.ConnectsTo.DigitalOcean
    ├── Type ConnectsTo.DigitalOceanEnvironment@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.relationships.ConnectsTo.DigitalOcean
    ├── Type ContainerApp@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── _ContainerAppBase@unfurl.cloud/onecommons/std:generic_types
    ├── Type DigitalOceanCompute@unfurl.cloud/onecommons/std:digitalocean/compute
    │   └── extends
    │       └── Compute@unfurl.cloud/onecommons/std:generic_types
    ├── Type DigitalOceanDNSZone@unfurl.cloud/onecommons/std:dns_services
    │   └── extends
    │       └── unfurl.nodes.DNSZone@unfurl:configurators/templates/dns
    ├── Type DigitalOceanDNSZone@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.DNSZone@unfurl.cloud/onecommons/unfurl-types
    ├── Type EBSVolume@unfurl.cloud/onecommons/std:aws/compute
    │   └── extends
    │       └── Volume@unfurl.cloud/onecommons/std:generic_types
    ├── Type EBSVolumeAttachment@unfurl.cloud/onecommons/std:aws/compute
    │   └── extends
    │       └── VolumeAttachment@unfurl.cloud/onecommons/std:generic_types
    ├── Type EC2Compute@unfurl.cloud/onecommons/std:aws/compute
    │   └── extends
    │       └── Compute@unfurl.cloud/onecommons/std:generic_types
    ├── Type EC2PublicIP@unfurl.cloud/onecommons/std:aws/compute
    │   └── extends
    │       └── FloatingIP@unfurl.cloud/onecommons/std:generic_types
    ├── Type ExternalDNS@unfurl.cloud/onecommons/std:k8s
    │   └── extends
    │       └── unfurl.nodes.HelmRelease@unfurl:configurators/templates/helm
    ├── Type GCPBootImage@unfurl.cloud/onecommons/std:gcp/compute
    │   └── extends
    │       └── BootImage@unfurl.cloud/onecommons/std:generic_types
    ├── Type GCPComputeAddress@unfurl.cloud/onecommons/std:gcp/compute
    │   └── extends
    │       └── FloatingIP@unfurl.cloud/onecommons/std:generic_types
    ├── Type GCPComputeInstance@unfurl.cloud/onecommons/std:gcp/compute
    │   └── extends
    │       └── Compute@unfurl.cloud/onecommons/std:generic_types
    ├── Type GCPMetadata@unfurl.cloud/onecommons/std:gcp/compute
    │   └── extends
    │       └── tosca.nodes.Root
    ├── Type GenericContainerImageRepository@unfurl.cloud/onecommons/std:image_sources
    │   └── extends
    │       └── ContainerImageRepository@unfurl.cloud/onecommons/std:generic_types
    ├── Type GenericContainerImageRepository@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── ContainerImageRepository@unfurl.cloud/onecommons/unfurl-types
    ├── Type GenericContainerService@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── ContainerService@unfurl.cloud/onecommons/std:generic_types
    ├── Type GenericContainerService@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.ContainerService@unfurl.cloud/onecommons/unfurl-types
    ├── Type GenericRedis@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── Redis@unfurl.cloud/onecommons/std:generic_types
    ├── Type GenericRedis@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── Redis@unfurl.cloud/onecommons/unfurl-types
    ├── Type GenericSMTPServer@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── SMTPServer@unfurl.cloud/onecommons/std:generic_types
    ├── Type GenericSMTPServer@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── SMTPServer@unfurl.cloud/onecommons/unfurl-types
    ├── Type GithubMirroredRepoImageSource@unfurl.cloud/onecommons/std:image_sources
    │   └── extends
    │       └── MirroredRepoImageSource@unfurl.cloud/onecommons/std:image_sources
    ├── Type GithubMirroredRepoImageSource@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── MirroredRepoImageSource@unfurl.cloud/onecommons/unfurl-types
    ├── Type GoogleCloudDNSZone@unfurl.cloud/onecommons/std:dns_services
    │   └── extends
    │       └── unfurl.nodes.DNSZone@unfurl:configurators/templates/dns
    ├── Type GoogleCloudDNSZone@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.DNSZone@unfurl.cloud/onecommons/unfurl-types
    ├── Type GoogleCloudExternalDNSProvider@unfurl.cloud/onecommons/std:k8s
    │   └── extends
    │       └── ExternalDNSProvider@unfurl.cloud/onecommons/std:k8s
    ├── Type GoogleComputeDisk@unfurl.cloud/onecommons/std:gcp/compute
    │   └── extends
    │       └── Volume@unfurl.cloud/onecommons/std:generic_types
    ├── Type GoogleComputeDiskAttachment@unfurl.cloud/onecommons/std:gcp/compute
    │   └── extends
    │       └── VolumeAttachment@unfurl.cloud/onecommons/std:generic_types
    ├── Type GoogleRedis@unfurl.cloud/onecommons/std:gcp/db
    │   └── extends
    │       └── Redis@unfurl.cloud/onecommons/std:generic_types
    ├── Type GoogleRedis@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── Redis@unfurl.cloud/onecommons/unfurl-types
    ├── Type GoogleSQLStorageMySQL@unfurl.cloud/onecommons/std:gcp/db
    │   └── extends
    │       └── MySQLDB@unfurl.cloud/onecommons/std:generic_types
    ├── Type GoogleSQLStorageMySQL@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── MySQLDB@unfurl.cloud/onecommons/unfurl-types
    ├── Type GoogleSQLStoragePostgres@unfurl.cloud/onecommons/std:gcp/db
    │   └── extends
    │       └── PostgresDB@unfurl.cloud/onecommons/std:generic_types
    ├── Type GoogleSQLStoragePostgres@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── PostgresDB@unfurl.cloud/onecommons/unfurl-types
    ├── Type GoogleVolume@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── tosca.nodes.BlockStorage
    ├── Type GoogleVolumeAttachment@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── tosca.relationships.AttachesTo
    ├── Type HttpsProxyContainerComputeHost@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── ContainerComputeHost@unfurl.cloud/onecommons/std:generic_types
    ├── Type KubernetesIngressController@unfurl.cloud/onecommons/std:k8s
    │   └── extends
    │       └── tosca.nodes.Root
    ├── Type KubernetesIngressController@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── tosca.nodes.Root
    ├── Type LocalContainerHost@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── tosca.nodes.Container.Application.Docker
    ├── Type LocalImageRepoSource@unfurl.cloud/onecommons/std:image_sources
    │   └── extends
    │       └── __LocalImageRepoSource@unfurl.cloud/onecommons/std:image_sources
    ├── Type LocalImageRepoSource@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── __LocalImageRepoSource@unfurl.cloud/onecommons/unfurl-types
    ├── Type MariaDBInstance@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── MySQLDB@unfurl.cloud/onecommons/std:generic_types
    ├── Type MariaDBInstance@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── MySQLDB@unfurl.cloud/onecommons/unfurl-types
    ├── Type MongoDBInstance@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── MongoDB@unfurl.cloud/onecommons/std:generic_types
    ├── Type MongoDBInstance@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── MongoDB@unfurl.cloud/onecommons/unfurl-types
    ├── Type MongoDBWebApp@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── WebApp@unfurl.cloud/onecommons/std:generic_types
    ├── Type Odoo@unfurl.cloud/onecommons/blueprints/odoo [seen]
    ├── Type PostgresDB@unfurl.cloud/onecommons/unfurl-types [seen]
    ├── Type PostgresDBInstance@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── PostgresDB@unfurl.cloud/onecommons/std:generic_types
    ├── Type PostgresDBInstance@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── PostgresDB@unfurl.cloud/onecommons/unfurl-types
    ├── Type PrivateContainerComputeHost@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── ContainerComputeHost@unfurl.cloud/onecommons/std:generic_types
    ├── Type PrivateK8sContainerHost@unfurl.cloud/onecommons/std:k8s
    │   └── extends
    │       └── K8sContainerHost@unfurl.cloud/onecommons/std:k8s
    ├── Type PublicContainerComputeHost@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── ContainerComputeHost@unfurl.cloud/onecommons/std:generic_types
    ├── Type PublicK8sContainerHost@unfurl.cloud/onecommons/std:k8s
    │   └── extends
    │       └── K8sContainerHost@unfurl.cloud/onecommons/std:k8s
    ├── Type RackspaceDNSZone@unfurl.cloud/onecommons/std:dns_services
    │   └── extends
    │       └── unfurl.nodes.DNSZone@unfurl:configurators/templates/dns
    ├── Type RackspaceDNSZone@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.DNSZone@unfurl.cloud/onecommons/unfurl-types
    ├── Type RedisInstance@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── Redis@unfurl.cloud/onecommons/std:generic_types
    ├── Type RedisInstance@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── Redis@unfurl.cloud/onecommons/unfurl-types
    ├── Type Route53DNSZone@unfurl.cloud/onecommons/std:dns_services
    │   └── extends
    │       └── unfurl.nodes.DNSZone@unfurl:configurators/templates/dns
    ├── Type Route53DNSZone@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.DNSZone@unfurl.cloud/onecommons/unfurl-types
    ├── Type SQLWebApp@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── WebApp@unfurl.cloud/onecommons/std:generic_types
    ├── Type SendGrid@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── SMTPServer@unfurl.cloud/onecommons/std:generic_types
    ├── Type SendGrid@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── SMTPServer@unfurl.cloud/onecommons/unfurl-types
    ├── Type UnfurlCNamedDNSZone@unfurl.cloud/onecommons/std:dns_services
    │   └── extends
    │       └── UnfurlUserDNSZone@unfurl.cloud/onecommons/std:dns_services
    ├── Type UnfurlCNamedDNSZone@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── UnfurlUserDNSZone@unfurl.cloud/onecommons/unfurl-types
    ├── Type UnfurlCloudAPIDefinition@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── unfurl.nodes.K8sResource@unfurl:tosca_plugins/k8s
    ├── Type UnfurlCloudMirroredRepoImageSource@unfurl.cloud/onecommons/std:image_sources
    │   └── extends
    │       └── MirroredRepoImageSource@unfurl.cloud/onecommons/std:image_sources
    ├── Type UnfurlCloudMirroredRepoImageSource@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── MirroredRepoImageSource@unfurl.cloud/onecommons/unfurl-types
    ├── Type UnfurlGoogleCloudServiceAccount@unfurl.cloud/onecommons/std:gcp/compute
    │   └── extends
    │       └── tosca.nodes.Root
    ├── Type UnfurlGoogleCloudServiceAccount@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── tosca.nodes.Root
    ├── Type UnfurlUserDNSZone@unfurl.cloud/onecommons/std:dns_services
    │   └── extends
    │       └── unfurl.nodes.DNSZone@unfurl:configurators/templates/dns
    ├── Type VolumeAttachment@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── tosca.relationships.AttachesTo
    ├── Type unfurl.nodes.AMIBootImage@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.BootImage@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.APIServiceApp@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.ContainerApp@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.AWSMetadata@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── tosca.nodes.Root
    ├── Type unfurl.nodes.AzureBootImage@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.BootImage@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.AzureCompute@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.Compute@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.AzurePublicIP@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.FloatingIP@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.DigitalOceanCompute@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.Compute@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.DockerComputeHost@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.ContainerComputeHost@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.EC2Compute@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.Compute@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.EC2PublicIP@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.FloatingIP@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.GCPBootImage@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.BootImage@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.GCPComputeAddress@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.FloatingIP@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.GCPComputeInstance@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.Compute@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.GCPMetadata@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── tosca.nodes.Root
    ├── Type unfurl.nodes.GoogleCloudFolder@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.GoogleCloudResource@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.GoogleCloudOrganization@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.GoogleCloudResource@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.GoogleCloudProject@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.CloudAccount
    ├── Type unfurl.nodes.GoogleCloudServiceKey@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.GoogleCloudObject@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.K8sCluster@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes._K8sResourceHost@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.K8sNamespace@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes._K8sResourceHost@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.K8sSecretResource@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.K8sResource@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.LocalDockerHost@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.Container.Application.Docker@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.MongoDBWebApp@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.WebApp@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.PublicK8sContainerHost@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.K8sContainerHost@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.SQLWebApp@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.WebApp@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.TraefikDockerComputeHost@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.HttpsProxyContainerComputeHost@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.nodes.UnfurlCloudAPIDefinition@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── unfurl.nodes.K8sResource@unfurl.cloud/onecommons/unfurl-types
    ├── Type unfurl.relationships.ConfiguredBy@unfurl.cloud/onecommons/std:generic_types
    │   └── extends
    │       └── tosca.relationships.Root
    ├── Type unfurl.relationships.ConfiguredBy@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── tosca.relationships.Root
    ├── Type unfurl.relationships.ConnectsTo.AWSAccount [seen]
    ├── Type unfurl.relationships.ConnectsTo.GoogleCloudProject [seen]
    ├── Type unfurl.relationships.ConnectsTo.K8sCluster@unfurl.cloud/onecommons/unfurl-types
    │   └── extends
    │       └── tosca.relationships.ConnectsTo
    └── Type unfurl.relationships.DNSRecords@unfurl.cloud/onecommons/unfurl-types
        └── extends
            └── tosca.relationships.Root
"""

expected_artifact_graph = """\
Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1)
├── references
│   ├── Artifact git://unfurl.cloud/onecommons/unfurl-types#v0.7.7:.
│   │   │        (cloudmap.artifacts.unfurl.Package v0.7.7)
│   │   └── repository
│   │       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git
│   │           └── contains
│   │               ├── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:.gitlab-ci.yml
│   │               │   │        (cloudmap.artifacts.GitLabPipeline)
│   │               │   └── repository
│   │               │       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git [seen]
│   │               └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
│   │                   │        (cloudmap.artifacts.tosca.TypeLibrary)
│   │                   └── repository
│   │                       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git [seen]
│   └── Artifact pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest
│       │        (cloudmap.artifacts.oci.Image)
├── dependencies
│   ├── Database: PostgresDB@unfurl.cloud/onecommons/unfurl-types
│   │   └── extends
│   │       └── SqlDB@unfurl.cloud/onecommons/unfurl-types
│   ├── aws: unfurl.relationships.ConnectsTo.AWSAccount
│   │   └── extends
│   │       └── unfurl.relationships.ConnectsTo.CloudAccount
│   └── gcp: unfurl.relationships.ConnectsTo.GoogleCloudProject
│       └── extends
│           └── unfurl.relationships.ConnectsTo.CloudAccount
├── instantiates
│   └── the_app: Odoo@unfurl.cloud/onecommons/blueprints/odoo
│       ├── extends
│       │   └── unfurl.nodes.SoftwareService@unfurl.cloud/onecommons/unfurl-types
│       └── source
│           └── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│               │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1) [seen]
└── repository
    └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git
        └── contains
            ├── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:.gitlab-ci.yml
            │   │        (cloudmap.artifacts.GitLabPipeline)
            │   └── repository
            │       └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git [seen]
            ├── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
            │   │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1, tosca.artifacts.File) [seen]
            └── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:unfurl.yaml
                │        (cloudmap.artifacts.unfurl.Project)
                └── repository
                    └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git [seen]
"""

# URL that exists as both an Artifact and an Instantiation -- instantiation tree first
expected_dual_record_graph = """\
Instantiation git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│             (cloudmap.artifacts.unfurl.Ensemble)
├── source
│   └── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│       │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1)
│       ├── references
│       │   ├── Artifact git://unfurl.cloud/onecommons/unfurl-types#v0.7.7:.
│       │   │   │        (cloudmap.artifacts.unfurl.Package v0.7.7)
│       │   │   └── repository
│       │   │       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git
│       │   │           └── contains
│       │   │               ├── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:.gitlab-ci.yml
│       │   │               │   │        (cloudmap.artifacts.GitLabPipeline)
│       │   │               │   └── repository
│       │   │               │       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git [seen]
│       │   │               └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
│       │   │                   │        (cloudmap.artifacts.tosca.TypeLibrary)
│       │   │                   └── repository
│       │   │                       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git [seen]
│       │   └── Artifact pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest
│       │       │        (cloudmap.artifacts.oci.Image)
│       ├── dependencies
│       │   ├── Database: PostgresDB@unfurl.cloud/onecommons/unfurl-types
│       │   │   └── extends
│       │   │       └── SqlDB@unfurl.cloud/onecommons/unfurl-types
│       │   ├── aws: unfurl.relationships.ConnectsTo.AWSAccount
│       │   │   └── extends
│       │   │       └── unfurl.relationships.ConnectsTo.CloudAccount
│       │   └── gcp: unfurl.relationships.ConnectsTo.GoogleCloudProject
│       │       └── extends
│       │           └── unfurl.relationships.ConnectsTo.CloudAccount
│       ├── instantiates
│       │   └── the_app: Odoo@unfurl.cloud/onecommons/blueprints/odoo
│       │       ├── extends
│       │       │   └── unfurl.nodes.SoftwareService@unfurl.cloud/onecommons/unfurl-types
│       │       └── source
│       │           └── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│       │               │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1) [seen]
│       └── repository
│           └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git
│               └── contains
│                   ├── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:.gitlab-ci.yml
│                   │   │        (cloudmap.artifacts.GitLabPipeline)
│                   │   └── repository
│                   │       └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git [seen]
│                   ├── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│                   │   │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1, tosca.artifacts.File) [seen]
│                   └── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:unfurl.yaml
│                       │        (cloudmap.artifacts.unfurl.Project)
│                       └── repository
│                           └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git [seen]
├── instantiated
│   └── Service https://example.com/oodo
│       │       (Odoo@unfurl.cloud/onecommons/blueprints/odoo)
│       └── instantiated_by
│           ├── Instantiation git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│           │   │             (cloudmap.artifacts.unfurl.Ensemble) [seen]
│           └── Artifact git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│               │        Odoo (cloudmap.artifacts.unfurl.Ensemble v0.1) [seen]
└── inputs
    ├── Artifact git://unfurl.cloud/onecommons/std.git#v1.1.1:.
    │   │        (cloudmap.artifacts.unfurl.Package v1.1.1)
    │   └── repository
    │       └── Repository git://unfurl.cloud/onecommons/std.git
    │           └── contains
    │               ├── Artifact git://unfurl.cloud/onecommons/std.git#:.devcontainer/Containerfile
    │               │   │        (cloudmap.artifacts.Containerfile)
    │               │   └── repository
    │               │       └── Repository git://unfurl.cloud/onecommons/std.git [seen]
    │               ├── Artifact git://unfurl.cloud/onecommons/std.git#:.gitlab-ci.yml
    │               │   │        (cloudmap.artifacts.GitLabPipeline)
    │               │   └── repository
    │               │       └── Repository git://unfurl.cloud/onecommons/std.git [seen]
    │               └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │                   │        (cloudmap.artifacts.tosca.TypeLibrary)
    │                   └── repository
    │                       └── Repository git://unfurl.cloud/onecommons/std.git [seen]
    ├── Artifact pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest
    │   │        (cloudmap.artifacts.oci.Image) [seen]
    └── implementation_requirements: unfurl.relationships.ConnectsTo.AWSAccount
Artifact git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│        Odoo (cloudmap.artifacts.unfurl.Ensemble v0.1)
├── references
│   ├── Artifact git://unfurl.cloud/onecommons/std.git#v1.1.1:.
│   │   │        (cloudmap.artifacts.unfurl.Package v1.1.1) [seen]
│   └── Artifact pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest
│       │        (cloudmap.artifacts.oci.Image) [seen]
├── dependencies
│   ├── aws: unfurl.relationships.ConnectsTo.AWSAccount
│   ├── gcp: unfurl.relationships.ConnectsTo.GoogleCloudProject
│   └── odoo-aws-1: unfurl.relationships.ConnectsTo.AWSAccount
├── instantiates
│   └── the_app: Odoo@unfurl.cloud/onecommons/blueprints/odoo
└── repository
    └── Repository git://unfurl.cloud/feb20a/dashboard.git
        └── contains
            ├── Artifact git://unfurl.cloud/feb20a/dashboard.git#:.gitlab-ci.yml
            │   │        (cloudmap.artifacts.GitLabPipeline)
            │   └── repository
            │       └── Repository git://unfurl.cloud/feb20a/dashboard.git [seen]
            ├── Artifact git://unfurl.cloud/feb20a/dashboard.git#:ensemble/ensemble.yaml
            │   │        (cloudmap.artifacts.unfurl.Ensemble)
            │   ├── references
            │   │   └── Artifact git://unfurl.cloud/onecommons/std.git#v1.1.1:.
            │   │       │        (cloudmap.artifacts.unfurl.Package v1.1.1) [seen]
            │   └── repository
            │       └── Repository git://unfurl.cloud/feb20a/dashboard.git [seen]
            ├── Instantiation git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
            │   │             (cloudmap.artifacts.unfurl.Ensemble) [seen]
            └── Artifact git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
                │        Odoo (cloudmap.artifacts.unfurl.Ensemble) [seen]
"""
# fmt: on


def test_cloudmap_graph(tmp_path, open_store: OpenStore):
    """Test cloudmap_graph_console renders the expected tree from expected_cloudmap."""
    cloudmap_path = tmp_path / "cloudmap.yaml"
    cloudmap_path.write_text(expected_cloudmap)
    db = open_store(str(cloudmap_path))

    assert _capture_graph(db) == expected_full_graph

    assert (
        _capture_graph(
            db,
            "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template",
        )
        == expected_artifact_graph
    )

    # URL present in both artifacts and instantiations — shows both trees
    assert (
        _capture_graph(
            db,
            "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml",
        )
        == expected_dual_record_graph
    )

    assert "Record not found" in _capture_graph(db, "nonexistent://url")


def test_cloudmap_graph_json(tmp_path, open_store: OpenStore):
    """Test cloudmap_graph_json returns the expected JSON structure."""
    import json
    from pathlib import Path

    from unfurl.reporting import cloudmap_graph_json

    cloudmap_path = tmp_path / "cloudmap.yaml"
    cloudmap_path.write_text(expected_cloudmap)
    db = open_store(str(cloudmap_path))

    # Single artifact query
    fixture_dir = Path(__file__).parent / "fixtures"
    result = cloudmap_graph_json(
        db,
        "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template",
    )
    expected_artifact = json.loads(
        (fixture_dir / "cloudmap_graph_artifact.json").read_text()
    )
    assert result == expected_artifact

    # URL present in both artifacts and instantiations — shows both trees
    dual_result = cloudmap_graph_json(
        db,
        "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml",
    )
    expected_dual = json.loads((fixture_dir / "cloudmap_graph_dual.json").read_text())
    assert dual_result == expected_dual

    # Not found
    assert cloudmap_graph_json(db, "nonexistent://url") == {
        "error": "Record not found: nonexistent://url",
    }

    # Full graph: compare against saved fixture
    full = cloudmap_graph_json(db)
    expected_full = json.loads((fixture_dir / "cloudmap_graph.json").read_text())
    assert full == expected_full


# ---------------------------------------------------------------------------
# GET /cloudmap/facets — mirrors the Rust integration tests in
# rust/server/tests/test_cloudmap.rs (facets_*), on the same fixture
# plus the same seeded records, so the two servers' expectations stay in
# lock-step.
# ---------------------------------------------------------------------------


def _facet_seeds():
    """The controlled dataset the facet tests add on top of the fixture —
    keep in lock-step with ``seed_facet_records`` in
    rust/server/tests/test_cloudmap.rs."""
    types = {
        "FacetBase": {"name": "FacetBase", "extends": ["FacetBase"]},
        "FacetDerived": {
            "name": "FacetDerived",
            "extends": ["FacetDerived", "FacetBase"],
        },
    }
    artifacts = {
        "facet:a1": {
            "type": {"FacetDerived": {}},
            "metadata": {
                "topics": ["db", "web"],
                "platforms": [
                    {"os": "linux", "architecture": "amd64"},
                    {"os": "windows", "architecture": "arm64"},
                ],
            },
        },
        "facet:a2": {
            "type": {"FacetBase": {}},
            "metadata": {"topics": ["db", "db"]},
        },
        "facet:a3": {
            "type": {"FacetDerived": {}},
            "metadata": {
                "topics": ["web"],
                # same platform as a1's first, spelled in the other key
                # order: must land in the same canonical bucket
                "platforms": [{"architecture": "amd64", "os": "linux"}],
            },
        },
        "facet:a4": {"metadata": {"name": "quiet"}},
    }
    return types, artifacts


@pytest.fixture
def facet_test_client():
    """`cloudmap_test_client` with the facet seed records injected."""
    from unfurl.server.serve import app

    cloudmap_doc = _load_cloudmap_fixture()
    types, artifacts = _facet_seeds()
    cloudmap_doc.setdefault("types", {}).update(types)
    cloudmap_doc.setdefault("artifacts", {}).update(artifacts)
    with patch("unfurl.server.cache.load_yaml_from_cache") as mock_load_yaml:
        mock_load_yaml.return_value = (None, cloudmap_doc)
        with app.test_client() as client:
            yield client


def test_cloudmap_facets_group_by_topics(facet_test_client):
    resp = facet_test_client.get(
        "/cloudmap/facets?kind=artifacts&group_by=metadata/topics"
    )
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    assert body["meta"] == {
        "group_by": "/metadata/topics",
        "facets": [],
        "subtypes": False,  # no type column, so no rollup was applied
        "missing": False,
    }
    # 11 fixture artifacts + 4 seeded
    assert body["total"] == 15
    # a2's duplicate "db" counts once; no `facets` key without facet columns
    assert body["groups"] == {"db": {"count": 2}, "web": {"count": 2}}


def test_cloudmap_facets_subtypes_invariant(facet_test_client):
    # The rollup invariant: every type's bucket equals what ?type=T selects.
    resp = facet_test_client.get("/cloudmap/facets?kind=artifacts&group_by=type")
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    assert body["meta"]["subtypes"] is True
    groups = body["groups"]
    assert "FacetBase" in groups, groups
    from urllib.parse import quote

    for type_name, entry in groups.items():
        selected = facet_test_client.get(
            f"/cloudmap?kind=artifacts&type={quote(type_name)}"
        )
        assert selected.status_code == 200
        result = selected.get_json()["result"]
        count = sum(
            len(records) for records in result.values() if isinstance(records, dict)
        )
        assert entry["count"] == count, (
            f"bucket for {type_name!r} must count exactly what ?type= selects"
        )

    # subtypes=false counts exact declared names only
    resp = facet_test_client.get(
        "/cloudmap/facets?kind=artifacts&group_by=type&subtypes=false"
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["meta"]["subtypes"] is False
    assert body["groups"]["FacetBase"]["count"] == 1
    assert body["groups"]["FacetDerived"]["count"] == 2


def test_cloudmap_facets_repeated_and_composite(facet_test_client):
    # Two columns — a composite (type × platforms) and a simple one — via
    # the repeated `facet=` spelling. This is also the guard for the
    # getlist workaround: APIFlask's pydantic adapter binds only the
    # FIRST value of a repeated query key, so if the handler ever reads
    # the bound model instead of request.args.getlist, the second
    # column vanishes and the meta assertion fails.
    resp = facet_test_client.get(
        "/cloudmap/facets?kind=artifacts&group_by=metadata/topics"
        "&facet=type,metadata/platforms&facet=type&subtypes=false"
    )
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    assert body["meta"]["facets"] == [["/type", "/metadata/platforms"], ["/type"]]
    linux = '["FacetDerived",{"architecture":"amd64","os":"linux"}]'
    windows = '["FacetDerived",{"architecture":"arm64","os":"windows"}]'
    # a1's and a3's differently-spelled platforms merge into one
    # canonical bucket; a2 (no platforms) is absent from the composite
    # column but present in the simple one
    assert body["groups"]["web"] == {
        "count": 2,
        "facets": [{linux: 2, windows: 1}, {"FacetDerived": 2}],
    }
    assert body["groups"]["db"] == {
        "count": 2,
        "facets": [{linux: 1, windows: 1}, {"FacetBase": 1, "FacetDerived": 1}],
    }


def test_cloudmap_facets_error_statuses(facet_test_client):
    # Missing required group_by: schema-level, 422 from APIFlask.
    resp = facet_test_client.get("/cloudmap/facets?kind=artifacts")
    assert resp.status_code == 422

    # Empty path segment: semantic, 400.
    resp = facet_test_client.get("/cloudmap/facets?group_by=metadata//topics")
    assert resp.status_code == 400

    # Bad facet member path: 400 too.
    resp = facet_test_client.get("/cloudmap/facets?group_by=type&facet=a//b")
    assert resp.status_code == 400

    # Unknown kind: 422 here (the pydantic Literal rejects it), where the
    # rust handler 404s — the same pre-existing divergence GET /cloudmap
    # has, so the two endpoints at least fail alike per server.
    resp = facet_test_client.get("/cloudmap/facets?kind=nope&group_by=type")
    assert resp.status_code == 422


def test_cloudmap_endpoint_repeated_filters(cloudmap_test_client):
    # `filter=` repeats: every occurrence must match. This is also the
    # getlist guard for get_cloudmap — the pydantic adapter binds only
    # the first value of a repeated key, so if the handler read the
    # bound model the second filter would be dropped and the exclusion
    # case below would wrongly return the dashboard repo.
    from urllib.parse import quote

    both = (
        "/cloudmap?filter="
        + quote("/private=true")
        + "&filter="
        + quote("/branches/main=4551885dfab39991cfdb958cb79fcb6aa282481d")
    )
    resp = cloudmap_test_client.get(both)
    assert resp.status_code == 200
    assert list(resp.get_json()["result"]["repositories"]) == [
        "git://unfurl.cloud/feb20a/dashboard.git"
    ]

    # Each filter matches a record on its own, but no record matches both.
    exclusive = (
        "/cloudmap?filter="
        + quote("/private=true")
        + "&filter="
        + quote(
            "/metadata/homepage_url=https://unfurl.cloud/onecommons/blueprints/odoo"
        )
    )
    resp = cloudmap_test_client.get(exclusive)
    assert resp.status_code == 200
    assert resp.get_json()["result"] == {}


def test_cloudmap_facets_repeated_filters(facet_test_client):
    # The facets handler has its own getlist call; the same exclusion
    # shape guards it.
    from urllib.parse import quote

    resp = facet_test_client.get(
        "/cloudmap/facets?kind=artifacts&group_by=metadata/topics"
        + "&filter="
        + quote("/metadata/topics=db")
        + "&filter="
        + quote("/metadata/topics=web")
    )
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    # only a1 carries both topics; its other values still fan out
    assert body["total"] == 1
    assert body["groups"] == {"db": {"count": 1}, "web": {"count": 1}}


def test_cloudmap_facets_non_ascii_canonical_keys():
    # Canonical keys must carry non-ASCII characters raw, not as \uXXXX
    # escapes: json.dumps defaults to ensure_ascii=True, which would
    # spell this key "café" while the rust server emits "café" —
    # the same literal asserted in facets_non_ascii_canonical_keys in
    # rust/server/tests/test_cloudmap.rs, which is what pins the two
    # implementations to one spelling.
    from unfurl.server.serve import app

    doc = _load_cloudmap_fixture()
    doc.setdefault("artifacts", {})["facet:unicode"] = {
        "type": {"FacetBase": {}},
        "metadata": {"platforms": [{"os": "linux", "variant": "café"}]},
    }
    with patch("unfurl.server.cache.load_yaml_from_cache") as mock_load_yaml:
        mock_load_yaml.return_value = (None, doc)
        with app.test_client() as client:
            resp = client.get(
                "/cloudmap/facets?kind=artifacts&group_by=metadata/platforms"
            )
            assert resp.status_code == 200, resp.get_json()
            body = resp.get_json()
            assert body["groups"] == {'{"os":"linux","variant":"café"}': {"count": 1}}


def test_cloudmap_facets_missing_group_path(facet_test_client):
    resp = facet_test_client.get("/cloudmap/facets?group_by=no/such/path")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["groups"] == {}
    # records without the path still count toward total
    assert body["total"] > 0


def _host_repo(url: str, internal_id: str = "7", **kw) -> Repository:
    return Repository(url=url, path=url.split("/", 3)[-1], internal_id=internal_id, **kw)


REPORTED_FIELDS = ReportedRepository.__required_keys__


def _reported(record: Repository):
    """What a host reporting ``record`` returns."""
    fields = {name: getattr(record, name) for name in REPORTED_FIELDS}
    metadata = {
        name: getattr(record.metadata, name)
        for name in ReportedMetadata.__optional_keys__
    }
    return fields, metadata


class _SyncSession:
    """Imports repositories the way one host sync does: through the host's own
    import method, reusing one host and directory, with only the host API
    conversion stubbed out."""

    def __init__(self, manager_cls, db: CloudMapDB) -> None:
        self.manager_cls = manager_cls
        self.manager = manager_cls.__new__(manager_cls)
        self.manager.logger = Mock()
        self.directory = Mock()
        self.directory.context = db

    def import_repo(self, repo_info: Repository, download: bool = False) -> None:
        if self.manager_cls is GitlabManager:
            with patch.object(
                GitlabManager, "gitlab_project_fields", return_value=_reported(repo_info)
            ):
                self.manager._import_project(Mock(), self.directory, download)
        else:
            with patch.object(
                GithubManager, "github_repository_fields", return_value=_reported(repo_info)
            ):
                self.manager._import_repository(
                    Mock(full_name="x"), self.directory, download
                )


@pytest.mark.parametrize("manager_cls", [GitlabManager, GithubManager])
def test_sync_records_moved_repository(manager_cls, memory_store: MemoryStore):
    old_url = "git://example.com/team/old.git"
    new_url = "git://example.com/team/new.git"
    db = memory_store({})
    db.add_record(_host_repo(old_url))
    # same id on another host is a different repository
    db.add_record(_host_repo("git://other.com/team/old.git"))
    sync = _SyncSession(manager_cls, db)

    sync.import_repo(_host_repo(new_url))
    old = db.get_repository(old_url)
    assert old and (old.status, old.moved_to) == ("moved", new_url)
    other = db.get_repository("git://other.com/team/old.git")
    assert other and other.status is None
    new = db.get_repository(new_url)
    assert new and new.status is None

    # moved back: the record it left behind is marked instead
    sync.import_repo(_host_repo(old_url))
    new = db.get_repository(new_url)
    assert new and (new.status, new.moved_to) == ("moved", old_url)
    old = db.get_repository(old_url)
    assert old and (old.status, old.moved_to) == (None, None)


@pytest.mark.parametrize("manager_cls", [GitlabManager, GithubManager])
def test_sync_runs_before_analysis_analyzers(manager_cls, memory_store: MemoryStore):
    url = "git://example.com/team/repo.git"
    db = memory_store({})
    sync = _SyncSession(manager_cls, db)
    sync.directory.before_analysis = Mock(
        side_effect=lambda r: setattr(r, "mirror_of", "git://github.com/team/repo.git")
    )
    sync.import_repo(_host_repo(url))
    repo = db.get_repository(url)
    assert repo and repo.mirror_of == "git://github.com/team/repo.git"


@pytest.mark.parametrize("local_commit", [False, True])
def test_downloading_a_repository_only_fast_forwards_its_branch(
    tmp_path: Path, local_commit: bool
):
    """A host's newer default branch fast-forwards the local one; a local
    branch with commits the host lacks is kept, and the host's is checked
    out detached."""

    def commit(repo: git.Repo, message: str) -> str:
        path = Path(repo.working_dir) / message
        path.write_text(message)
        repo.index.add([str(path)])
        return repo.index.commit(message).hexsha

    upstream = git.Repo.init(tmp_path / "upstream", initial_branch="main")
    commit(upstream, "first")
    clone = git.Repo.clone_from(upstream.working_dir, tmp_path / "clone")
    local = commit(clone, "local") if local_commit else ""
    host_head = commit(upstream, "second")

    manager = GitlabManager.__new__(GitlabManager)
    manager.logger = Mock()
    directory = Mock()
    directory.find_repo.return_value = GitRepo(clone)
    directory.may_update.return_value = True
    directory.git_env.return_value = {}
    record = _host_repo("git://example.com/team/repo.git", default_branch="main")
    manager._fetch_and_analyze_repo(record, directory, None, upstream.working_dir)

    manager.logger.error.assert_not_called()
    directory.maybe_analyze.assert_called_once()
    assert clone.head.commit.hexsha == host_head
    if local_commit:
        assert clone.head.is_detached
        assert clone.heads.main.commit.hexsha == local
    else:
        assert clone.active_branch.name == "main"
        assert clone.heads.main.commit.hexsha == host_head


@pytest.mark.parametrize("manager_cls", [GitlabManager, GithubManager])
def test_resync_keeps_fields_the_host_doesnt_supply(manager_cls, memory_store: MemoryStore):
    url = "git://example.com/team/repo.git"
    analyzed = url + "#main:ensemble.yaml"
    db = memory_store({})
    stored = _host_repo(
        url,
        status="archived",
        initial_revision="a" * 40,
        mirror_of="git://example.com/original/repo.git",
        metadata=RepositoryMetadata(
            description="old",
            title="Repo",
            documentation_url="https://example.com/docs",
            discovery=Discovery(
                sources={analyzed: None}, applied={analyzed: ["metadata/title"]}
            ),
        ),
    )
    stored.contains = TypeRefs.urls_fromdict({"ensemble.yaml": None}, keys_are_urls=True)
    db.add_record(stored)
    sync = _SyncSession(manager_cls, db)
    sync.directory.context = ProvenanceTrackingContext(db)

    sync.import_repo(
        _host_repo(url, metadata=RepositoryMetadata(description="new"))
    )
    repo = db.get_repository(url)
    # what the host reports replaces what was stored, even when it's empty
    assert repo and repo.metadata.description == "new"
    assert repo.status is None
    kept = {
        "initial_revision": repo.initial_revision,
        "mirror_of": repo.mirror_of,
        "title": repo.metadata.title,
        "documentation_url": repo.metadata.documentation_url,
        "sources": repo.metadata.discovery and list(repo.metadata.discovery.sources),
        "contains": list(repo.contains),
    }
    assert kept == {
        "initial_revision": "a" * 40,
        "mirror_of": "git://example.com/original/repo.git",
        "title": "Repo",
        "documentation_url": "https://example.com/docs",
        "sources": [("", analyzed)],
        "contains": [("", "ensemble.yaml")],
    }


@pytest.mark.parametrize("manager_cls", [GitlabManager, GithubManager])
def test_failed_analysis_on_resync_restores_contains(manager_cls, memory_store: MemoryStore):
    url = "git://example.com/team/repo.git"
    db = memory_store({})
    stored = _host_repo(url)
    stored.contains = TypeRefs.urls_fromdict({"ensemble.yaml": None}, keys_are_urls=True)
    db.add_record(stored)
    sync = _SyncSession(manager_cls, db)
    directory = sync.directory
    directory.context = ProvenanceTrackingContext(db)
    directory.do_analysis = True

    def analyze(repo_info, repo, paths=None):
        repo_info.contains[("", "half-done.yaml")] = None
        raise RuntimeError("analyzer failed")

    directory.analyze = analyze
    directory.maybe_analyze = partial(Directory.maybe_analyze, directory)
    checkout = Mock()
    checkout.repo.references = []
    with patch.object(
        manager_cls, "fetch_repo", return_value=(checkout, False)
    ), patch.object(manager_cls, "git_url_with_auth", return_value=url):
        sync.import_repo(_host_repo(url), download=True)
    repo = db.get_repository(url)
    assert repo and list(repo.contains) == [("", "ensemble.yaml")]


def test_gitlab_reports_all_metadata():
    """An import overwrites only the metadata reported, so every key must be,
    even when empty."""
    manager = GitlabManager.__new__(GitlabManager)
    manager.logger = Mock()
    manager.canonical_url = ""
    manager.token = ""
    manager.save_internal = False
    manager.visibility = "public"
    project = Mock(
        attributes={"license": {"key": "apache-2.0", "name": "Apache License 2.0"}},
        default_branch="main",
        http_url_to_repo="https://gitlab.example.com/g/p.git",
        web_url="https://gitlab.example.com/g/p",
        path_with_namespace="g/p",
        forked_from_project=None,
        avatar_url="",
        issues_enabled=False,
    )
    project.branches.list.return_value = []
    project.branches.get.return_value.commit = {"id": "c"}
    project.tags.list.return_value = []
    _, metadata = manager.gitlab_project_fields(project)
    assert set(metadata) == ReportedMetadata.__optional_keys__
    # GitLab's key for a license is its SPDX id, lower-cased
    assert metadata["spdx_licenses"] == "Apache-2.0"
    project.attributes = {"license": {"key": "gpl-3.0"}}
    _, metadata = manager.gitlab_project_fields(project)
    assert metadata["spdx_licenses"] == "GPL-3.0"

    project.attributes = {"license": {"key": "other", "name": "Other"}}
    _, metadata = manager.gitlab_project_fields(project)
    assert metadata["spdx_licenses"] == ""
    project.attributes = {"license": None}
    _, metadata = manager.gitlab_project_fields(project)
    assert metadata["spdx_licenses"] == ""


def test_gitlab_fetches_a_projects_license():
    manager = GitlabManager.__new__(GitlabManager)
    manager.gitlab = Mock()
    manager.extract_project_path = Mock(return_value="g/p")
    manager._import_project = Mock()
    manager.import_project_url("https://gitlab.example.com/g/p.git", Mock(), False)
    manager.gitlab.projects.get.assert_called_once_with("g/p", license=True)

    manager.gitlab.projects.get.reset_mock()
    manager.repo_filter = ""
    manager.visibility = "public"
    manager.token = ""
    manager._import_projects_from_host([Mock(id=5)], Mock())
    manager.gitlab.projects.get.assert_called_once_with(5, license=True)


@pytest.mark.parametrize("manager_cls", [GitlabManager, GithubManager])
def test_resync_keeps_the_record_keyed_by_its_git_url(manager_cls, memory_store: MemoryStore):
    url = "git://example.com/team/repo.git"
    db = memory_store({})
    db.add_record(_host_repo(url, initial_revision="a" * 40))
    sync = _SyncSession(manager_cls, db)
    sync.directory.context = ProvenanceTrackingContext(db)
    fields, metadata = _reported(_host_repo(url))
    # hosts report the url they serve the repository at
    fields["url"] = "https://example.com/team/repo.git"
    fields["project_url"] = "https://example.com/team/repo"
    with patch.object(
        manager_cls,
        "gitlab_project_fields"
        if manager_cls is GitlabManager
        else "github_repository_fields",
        return_value=(fields, metadata),
    ):
        if manager_cls is GitlabManager:
            sync.manager._import_project(Mock(), sync.directory, False)
        else:
            sync.manager._import_repository(Mock(full_name="x"), sync.directory, False)
    assert list(db.repositories) == [url]
    repo = db.get_repository(url)
    assert repo and repo.url == url and repo.initial_revision == "a" * 40


@pytest.mark.parametrize("manager_cls", [GitlabManager, GithubManager])
def test_forks_are_compared_after_the_import(manager_cls, memory_store: MemoryStore):
    upstream_url = "git://example.com/team/upstream.git"
    fork_url = "git://example.com/team/fork.git"
    db = memory_store({})
    sync = _SyncSession(manager_cls, db)
    directory = sync.directory
    directory.context = ProvenanceTrackingContext(db)
    directory._forks = set()
    for method in ("note_fork", "compare_forks", "compare_upstreams"):
        setattr(directory, method, partial(getattr(Directory, method), directory))
    directory.find_repo = Mock(return_value=None)

    # the fork comes first, before its upstream is in the cloudmap
    sync.import_repo(
        _host_repo(fork_url, internal_id="1", fork_of=upstream_url, branches={"main": "a"})
    )
    sync.import_repo(_host_repo(upstream_url, internal_id="2", branches={"main": "b"}))
    directory.compare_forks()
    fork = db.get_repository(fork_url)
    assert fork and fork.upstream_refs[upstream_url].branches == {
        "main": UpstreamRef("differs", commit="b", local_commit="a")
    }
    upstream = db.get_repository(upstream_url)
    assert upstream and not upstream.upstream_refs


def test_sync_without_internal_id_records_no_move(memory_store: MemoryStore):
    old_url = "git://example.com/team/old.git"
    db = memory_store({})
    db.add_record(_host_repo(old_url))
    _SyncSession(GitlabManager, db).import_repo(
        _host_repo("git://example.com/team/new.git", internal_id="")
    )
    old = db.get_repository(old_url)
    assert old and old.status is None


def test_resync_records_no_move(memory_store: MemoryStore):
    url = "git://example.com/team/repo.git"
    db = memory_store({})
    db.add_record(_host_repo(url))
    _SyncSession(GitlabManager, db).import_repo(_host_repo(url))
    repo = db.get_repository(url)
    assert repo and (repo.status, repo.moved_to) == (None, None)


def test_graph_walk_follows_moved_to(memory_store: MemoryStore):
    from unfurl.reporting import CollectVisitor, walk_cloudmap_graph_from

    old_url = "git://example.com/team/old.git"
    new_url = "git://example.com/team/new.git"
    db = memory_store({})
    db.add_record(_host_repo(old_url, status="moved", moved_to=new_url))
    db.add_record(_host_repo(new_url))
    root = ("repositories", old_url)
    visitor = CollectVisitor({root}, limit=10)
    walk_cloudmap_graph_from(db, visitor, [root])
    assert list(visitor.result.get("repositories", {})) == [new_url]


def test_a_walk_starts_from_its_roots_records_alone() -> None:
    """A root names a section's record, so the instantiation at an artifact's
    url isn't walked from too; without a section, every record at the url is."""
    from unfurl.reporting import JsonGraphVisitor, walk_cloudmap_graph_from

    db = CloudMapDB(str(EXPECTED_CLOUDMAP_FIXTURE))
    url = "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml"
    for section, kinds in [
        ("artifacts", ["Artifact"]),
        ("instantiations", ["Instantiation"]),
        ("", ["Instantiation", "Artifact"]),
    ]:
        visitor = JsonGraphVisitor()
        visitor.result["roots"] = []
        walk_cloudmap_graph_from(db, visitor, [(section, url)])
        assert [root["kind"] for root in visitor.result["roots"]] == kinds, section


def test_the_graph_walks_each_record_at_a_url() -> None:
    """The instantiation at an artifact's url is a record of its own: listed
    after the artifact, it's walked too, not taken as already seen."""
    from unfurl.reporting import cloudmap_graph_json

    url = "git://example.com/org/app.git#:ensemble.yaml"
    source = "git://example.com/org/blueprint.git#:ensemble-template.yaml"
    db = CloudMapDB(
        "",
        contents={
            **CloudMapDB.make_empty_cloudmap(),
            "artifacts": {url: {}, source: {}},
            "instantiations": {url: {"source": source}},
        },
        validate=False,
    )
    instantiation = cloudmap_graph_json(db)["sections"]["Instantiations"][url]
    assert [ref["url"] for ref in instantiation["rels"]["source"]] == [source]


def test_a_walk_names_a_record_by_its_own_key() -> None:
    """Another spelling of a repository's url, a pseudo-URL and a JSON
    pointer each reach one record, named by its own key, in the graph and in
    a follow walk."""
    from unfurl.reporting import (
        CollectVisitor,
        cloudmap_graph_json,
        walk_cloudmap_graph_from,
    )

    app = "git://example.com/org/app.git#:a.yaml"
    lib = "git://example.com/org/lib.git"
    references = {
        "https://example.com/org/lib": None,
        "artifact:[pkg:npm/lib]": None,
        "#/artifacts/pkg:npm~1lib": None,
    }
    db = CloudMapDB(
        "",
        contents={
            **CloudMapDB.make_empty_cloudmap(),
            "repositories": {lib: {"path": "org/lib", "name": "lib"}},
            "artifacts": {app: {"references": references}, "pkg:npm/lib": {}},
        },
        validate=False,
    )
    sections = cloudmap_graph_json(db)["sections"]
    assert sorted(sections["Artifacts"]) == [app, "pkg:npm/lib"]
    assert list(sections["Repositories"]) == [lib]
    reached = sections["Artifacts"][app]["rels"]["references"]
    assert [ref["url"] for ref in reached] == [lib, "pkg:npm/lib", "pkg:npm/lib"]

    root = ("artifacts", app)
    visitor = CollectVisitor({root}, limit=10)
    walk_cloudmap_graph_from(db, visitor, [root])
    assert {section: sorted(records) for section, records in visitor.result.items()} == {
        "repositories": [lib],
        "artifacts": ["pkg:npm/lib"],
    }


def test_a_follow_walk_doesnt_return_its_root() -> None:
    """A walk from another spelling of a repository's url doesn't return the
    repository it started from, only what that leads to."""
    from unfurl.reporting import CollectVisitor, walk_cloudmap_graph_from

    lib = "git://example.com/org/lib.git"
    package = lib + "#:pkg.yaml"
    db = CloudMapDB(
        "",
        contents={
            **CloudMapDB.make_empty_cloudmap(),
            "repositories": {
                lib: {"path": "org/lib", "name": "lib", "contains": {"pkg.yaml": None}}
            },
            "artifacts": {package: {}},
        },
        validate=False,
    )
    root = ("", "https://example.com/org/lib")
    visitor = CollectVisitor({root}, limit=10)
    walk_cloudmap_graph_from(db, visitor, [root])
    assert {section: list(records) for section, records in visitor.result.items()} == {
        "artifacts": [package]
    }


def test_a_follow_walk_goes_through_an_invented_artifact() -> None:
    """A typed reference the cloudmap holds no record at is an artifact in
    the graph. A follow walk doesn't return it, but reaches its repository
    through it."""
    from unfurl.reporting import (
        CollectVisitor,
        cloudmap_graph_json,
        walk_cloudmap_graph_from,
    )

    app = "git://example.com/org/app.git#:a.yaml"
    package = "git://example.com/org/lib#v1:."
    lib = "git://example.com/org/lib.git"
    db = CloudMapDB(
        "",
        contents={
            **CloudMapDB.make_empty_cloudmap(),
            "repositories": {lib: {"path": "org/lib", "name": "lib"}},
            "artifacts": {
                app: {
                    "references": {
                        package: {"cloudmap.artifacts.unfurl.Package": None}
                    }
                }
            },
        },
        validate=False,
    )
    assert package in cloudmap_graph_json(db)["sections"]["Artifacts"]

    root = ("artifacts", app)
    visitor = CollectVisitor({root}, limit=10)
    walk_cloudmap_graph_from(db, visitor, [root])
    assert visitor.result == {"repositories": {lib: db.repositories[lib].asdict()}}


@pytest.mark.parametrize("name, start_url", GRAPH_CASES)
def test_cloudmap_graph_cases(name: str, start_url: str) -> None:
    """The graphs of ``graph_cases_cloudmap.yaml`` match their fixtures."""
    from unfurl.reporting import cloudmap_graph_json

    db = CloudMapDB(str(GRAPH_CASES_FIXTURE))
    expected = json.loads((GRAPH_CASES_FIXTURE.parent / name).read_text())
    assert cloudmap_graph_json(db, start_url) == expected


def test_a_graph_reference_keeps_its_entry_s_constraints() -> None:
    """Two artifacts reference a third with different constraints: each
    reference carries its own, whichever the walk reached first."""
    from unfurl.reporting import cloudmap_graph_json

    thing = "cloudmap.artifacts.Thing"
    target = "git://example.com/org/app.git#:x.yaml"
    referrers = {
        "git://example.com/org/app.git#:a.yaml": "1",
        "git://example.com/org/app.git#:b.yaml": "2",
    }
    db = CloudMapDB(
        "",
        contents={
            **CloudMapDB.make_empty_cloudmap(),
            "artifacts": {
                **{
                    url: {
                        "type": {thing: None},
                        "references": {target: {thing: {"version": version}}},
                    }
                    for url, version in referrers.items()
                },
                target: {"type": {thing: None}},
            },
        },
        validate=False,
    )
    artifacts = cloudmap_graph_json(db)["sections"]["Artifacts"]
    for url, version in referrers.items():
        assert artifacts[url]["rels"]["references"] == [
            {
                "url": target,
                "kind": "Artifact",
                "type_refs": [{"type": thing, "constraints": {"version": version}}],
            }
        ], url


def test_a_type_s_name_is_not_read_as_its_repository() -> None:
    """A type's name ("Name@host/path") reads as a git url, which
    get_repository() would match to the repository at host/path; the graph
    at that name is the type's alone."""
    from unfurl.reporting import cloudmap_graph_json

    name = "App@example.com/org/app"
    db = CloudMapDB(
        "",
        contents={
            **CloudMapDB.make_empty_cloudmap(),
            "repositories": {"git://example.com/org/app.git": {"git": "git://example.com/org/app.git"}},
            "types": {name: {"name": name, "kind": "component", "extends": [name]}},
        },
        validate=False,
    )
    assert cloudmap_graph_json(db, name)["roots"] == [{"kind": "Type", "url": name}]


def test_analyze_endpoint_url_guard():
    from unfurl.server.cloudmap import _analyzable_url

    assert _analyzable_url("https://example.com/app") == "https://example.com/app"
    assert _analyzable_url("git://example.com/repo.git") == "git://example.com/repo.git"
    # a bare name is a container image, never a local path
    assert _analyzable_url("/etc").startswith("pkg:oci/")
    assert _analyzable_url("library/nginx").startswith("pkg:oci/nginx")
    for url in ("file:///etc", "git-local://abc:/x", "git+file:///srv/repo"):
        assert _analyzable_url(url) is None, url


def test_analyze_endpoint_changed_sections():
    from unfurl.server.cloudmap import _changed_sections

    before = {"services": {"a": {"x": 1}, "b": {"x": 2}}, "types": {"T": {}}}
    after = {"services": {"a": {"x": 1}, "b": {"x": 3}, "c": {}}, "types": {}}
    assert _changed_sections(before, after) == {
        "services": {"b": {"x": 3}, "c": {}},
        "types": {"T": {"unfurl.server.deleted": True}},
    }


class _GitlabHostFixture:
    """A cloudmap whose GitLab host keys records under a canonical url that
    differs from the urls GitLab itself reports."""

    @pytest.fixture(autouse=True)
    def _memory_store(self, memory_store: MemoryStore) -> None:
        self.memory_store = memory_store

    CANONICAL = "git://unfurl.cloud/group/project.git"
    # what a GitLab instance with canonical_url https://unfurl.cloud sends
    SENT = "http://gdk.test:3000/group/project.git"

    def _cloudmap(self, db: CloudMapDB, with_host: bool = True):
        cloud_map = CloudMap(None, "", db=db)
        if with_host:
            cloud_map.local_env = Mock()
        manager = GitlabManager.__new__(GitlabManager)
        manager.gitlab = Mock()
        manager.hostname = "gdk.test"
        manager.canonical_url = "https://unfurl.cloud"
        manager.logger = Mock()
        return cloud_map, manager

    def _record(self, description: str, **kw) -> Repository:
        return Repository(
            url=self.CANONICAL,
            path="group/project",
            name="project",
            metadata=RepositoryMetadata(description=description),
            **kw,
        )

    def _db_with_existing(self) -> CloudMapDB:
        db = self.memory_store({})
        existing = self._record("old")
        existing.contains = TypeRefs.urls_fromdict(
            {"ensemble.yaml": None}, keys_are_urls=True
        )
        db.add_record(existing)
        return db


class TestAddThroughACanonicalHost(_GitlabHostFixture):
    """``--add`` of a url that a host with ``canonical_url`` keys elsewhere."""

    def test_the_repository_keeps_what_its_analysis_produced(self, tmp_path):
        from unfurl.cloudmap import Directory, LoadedAnalyzer
        from unfurl.cloudmap.gc import find_garbage
        from unfurl.tosca_plugins.cloudmap_defs import CloudType, RepositoryAnalyzer

        # nothing names what these add: only their sources lead to it
        class _Produces(RepositoryAnalyzer):
            def analyze(self, directory, repo_info, root_path):
                directory.add_record(CloudType(name="product.Type", kind="component"))
                return None

        # runs within the import, outside any file's analysis
        class _Early(RepositoryAnalyzer):
            def analyze(self, directory, repo_info, root_path):
                directory.add_record(CloudType(name="early.Type", kind="component"))
                return None

        db = self.memory_store({})
        cloud_map, manager = self._cloudmap(db)
        cloud_map.directory.repos_root = str(tmp_path / "repos")
        cloud_map.custom_analyzers = [_Early]
        cloud_map.analyzer_config = {_Early: LoadedAnalyzer(_Early, "before-analysis", {})}
        checkout = Mock()
        checkout.repo.references = []
        checkout.working_dir = str(tmp_path)
        def analyze() -> Dict[Tuple[str, str], dict]:
            from unfurl.cloudmap.provenance import record_identity

            with patch.object(CloudMap, "get_host", return_value=manager), patch.object(
                GitlabManager, "gitlab_project_fields", return_value=_reported(self._record("new"))
            ), patch.object(GitlabManager, "fetch_repo", return_value=(checkout, False)), patch.object(
                GitlabManager, "git_url_with_auth", return_value=self.SENT
            ), patch.object(Directory, "analyze_repo", return_value=[_Produces("", "f.yaml")]):
                cloud_map.analyze_url(self.SENT, "yes")
            return {record_identity(r): r.asdict() for r in db.records()}

        stale = "pkg:generic/stale"
        db.add_record(
            Artifact(
                url=stale,
                metadata=ArtifactMetadata(
                    discovery=Discovery(sources={CloudMap._canonical_source(self.SENT): None})
                ),
            )
        )
        first = analyze()
        # the import analyzed the repository, so what it no longer produces goes
        stale_record = db.get_artifact(stale)
        assert stale_record and stale_record.metadata.discovery
        assert not stale_record.metadata.discovery.sources
        # analyzing it again changes nothing
        assert analyze() == first

        repository = db.get_repository(self.CANONICAL)
        assert repository
        assert not (repository.metadata.discovery and repository.metadata.discovery.dependent)
        for name in ("product.Type", "early.Type"):
            product = db.get_type(name)
            assert product and product.metadata.discovery, name
            assert product.metadata.discovery.dependent, name
        assert find_garbage(db) == []
        # what the before-analysis analyzer wrote, it claims
        early = db.get_type("early.Type")
        assert early and early.metadata.discovery
        claim = early.metadata.discovery.sources[("", self.CANONICAL)].types
        assert claim[EntitySchema.CloudMapAnalyzer]["instantiated_by"] == {
            cloud_map.analyzer_ref(_Early).url: None
        }


class TestAFailedFetchThroughAHost(_GitlabHostFixture):
    """A repository the host can't fetch isn't analyzed, so ``--analyze yes``
    retracts nothing."""

    def test_the_sweep_is_skipped(self, tmp_path):
        from unfurl.cloudmap.provenance import discovery_sources

        source = CloudMap._canonical_source(self.SENT)
        db = self.memory_store({})
        db.add_record(
            Artifact(
                url="pkg:generic/null",
                metadata=ArtifactMetadata(discovery=Discovery(sources={source: None})),
            )
        )
        cloud_map, manager = self._cloudmap(db)
        cloud_map.directory.repos_root = str(tmp_path / "repos")
        with patch.object(CloudMap, "get_host", return_value=manager), patch.object(
            GitlabManager, "gitlab_project_fields", return_value=_reported(self._record("new"))
        ), patch.object(
            GitlabManager, "fetch_repo", side_effect=git.GitCommandError("fetch", 128)
        ) as fetch, patch.object(
            GitlabManager, "git_url_with_auth", return_value=self.SENT
        ):
            cloud_map.analyze_url(self.SENT, "yes")
        assert fetch.called
        record = db.get_artifact("pkg:generic/null")
        assert record and discovery_sources(record) == [source]

    def test_within_an_analyzer_it_fails_the_analyzer(self, tmp_path: Path) -> None:
        from unfurl.cloudmap.provenance import AnalyzerRef

        db = self.memory_store({})
        cloud_map, manager = self._cloudmap(db)
        cloud_map.directory.repos_root = str(tmp_path / "repos")
        context = cloud_map.directory.context
        ref = AnalyzerRef("git://e.com/a.git#:a.py#A")
        with patch.object(CloudMap, "get_host", return_value=manager), patch.object(
            GitlabManager, "gitlab_project_fields", return_value=_reported(self._record("new"))
        ), patch.object(
            GitlabManager, "fetch_repo", side_effect=git.GitCommandError("fetch", 128)
        ), patch.object(GitlabManager, "git_url_with_auth", return_value=self.SENT):
            with context._tracking_provenance("stub:outer", new_analysis=True) as provenance:
                with context._tracking_analyzer(ref):
                    cloud_map.analyze_url(self.SENT, "yes")
        assert ref.identity in provenance.failed


class TestAnalyzeMetadata(_GitlabHostFixture):
    """``CloudMap.analyze_url(url, "metadata")`` refreshes a repository record
    from its host without cloning it."""

    def _analyze(self, db: CloudMapDB, fresh: Repository, with_host: bool = True):
        cloud_map, manager = self._cloudmap(db, with_host)
        with patch.object(CloudMap, "get_host", return_value=manager), patch.object(
            GitlabManager, "gitlab_project_fields", return_value=_reported(fresh)
        ):
            return cloud_map.analyze_url(self.SENT, "metadata")

    def test_refreshes_existing_record_and_keeps_contains(self):
        db = self._db_with_existing()
        record = self._analyze(db, self._record("new", status="archived"))
        assert record is not None and record.key == self.CANONICAL
        stored = db.get_repository(self.CANONICAL)
        assert stored and stored.metadata.description == "new"
        assert stored.status == "archived"
        assert ("", "ensemble.yaml") in stored.contains

    def test_unchanged_record_is_skipped(self):
        db = self._db_with_existing()
        before = db.get_repository(self.CANONICAL)
        assert self._analyze(db, self._record("old")) is None
        assert db.get_repository(self.CANONICAL) is before

    def test_new_url_is_added(self):
        db = self.memory_store({})
        record = self._analyze(db, self._record("new"))
        assert record is not None
        assert db.get_repository(self.CANONICAL)

    def test_without_a_host_the_record_is_left_alone(self):
        db = self._db_with_existing()
        before = db.get_repository(self.CANONICAL)
        assert self._analyze(db, self._record("new"), with_host=False) is None
        assert db.get_repository(self.CANONICAL) is before

    def test_host_without_the_project_leaves_the_record_alone(self):
        db = self._db_with_existing()
        before = db.get_repository(self.CANONICAL)
        cloud_map, manager = self._cloudmap(db)
        with patch.object(CloudMap, "get_host", return_value=manager), patch.object(
            GitlabManager, "import_project_url", return_value=None
        ):
            assert cloud_map.analyze_url(self.SENT, "metadata") is None
        assert db.get_repository(self.CANONICAL) is before


class TestUpdateRepository(_GitlabHostFixture):
    """``CloudMap.update_repository`` records what happened to a repository
    without contacting its host, under the key the host gives it."""

    def _update(self, db: CloudMapDB, url: str, **kw):
        cloud_map, manager = self._cloudmap(db)
        with patch.object(CloudMap, "get_host", return_value=manager):
            return cloud_map.update_repository(url, **kw)

    def test_deleted_keeps_the_record(self):
        db = self._db_with_existing()
        record = self._update(db, self.SENT, status="deleted")
        assert record is not None and record.key == self.CANONICAL
        stored = db.get_repository(self.CANONICAL)
        assert stored and stored.status == "deleted"
        assert ("", "ensemble.yaml") in stored.contains
        # already deleted: nothing to change
        assert self._update(db, self.SENT, status="deleted") is None

    def test_private(self):
        db = self._db_with_existing()
        assert self._update(db, self.SENT, private=True) is not None
        stored = db.get_repository(self.CANONICAL)
        assert stored and stored.private is True and stored.status is None

    def test_moved_to_is_the_canonical_key(self):
        db = self._db_with_existing()
        record = self._update(
            db,
            self.SENT,
            status="moved",
            moved_to="http://gdk.test:3000/other/project.git",
        )
        assert record is not None
        assert (record.status, record.moved_to) == (
            "moved",
            "git://unfurl.cloud/other/project.git",
        )

    def test_missing_record_is_skipped(self):
        db = self.memory_store({})
        assert self._update(db, self.SENT, status="deleted") is None
        assert db.get_repository(self.CANONICAL) is None


def test_post_cloudmap_merge_directive():
    from unfurl.server.cloudmap import _merge_deletes, _merge_record, _without_field

    assert _merge_deletes(True) == []
    assert _merge_deletes({"delete": ["moved_to", "/metadata/description"]}) == [
        ["moved_to"],
        ["metadata", "description"],
    ]
    for bad in ("yes", {"strategy": "replace"}, {"delete": "x"}, {"delete": ["a//b"]}):
        with pytest.raises(ValueError):
            _merge_deletes(bad)

    existing = {"path": "p", "moved_to": "git://x", "metadata": {"description": "d", "title": "t"}}
    merged = _merge_record(existing, {"status": "active"})
    for tokens in _merge_deletes({"delete": ["moved_to", "/metadata/description"]}):
        merged = _without_field(merged, tokens)
    assert merged == {"path": "p", "status": "active", "metadata": {"title": "t"}}
    # the existing record is left as it was
    assert existing["metadata"] == {"description": "d", "title": "t"}


def test_analyze_endpoint_clone_root():
    from unfurl.server.cloudmap import _analysis_clone_root
    from unfurl.server.serve import app

    configured = Mock()
    configured.project.projectRoot = "/projects/p"
    configured.get_context.return_value = {
        "cloudmaps": {
            "repositories": {
                "cloudmap": {"url": "https://example.com/cloudmap.git", "clone_root": "repos"}
            }
        }
    }
    unconfigured = Mock()
    unconfigured.get_context.return_value = {
        "cloudmaps": {"repositories": {"cloudmap": {"url": "https://example.com/cloudmap.git"}}}
    }
    with app.app_context(), patch.dict(app.config, UNFURL_CLONE_ROOT="/srv/clones"):
        # relative to the project's root, as from_name resolves it
        assert _analysis_clone_root(configured) == "/projects/p/repos"
        assert _analysis_clone_root(unconfigured) == "/srv/clones"
        assert _analysis_clone_root(None) == "/srv/clones"


class _Writes:
    """A repository analyzer that adds the artifacts ``produces`` names for its
    file, looks up those ``reads`` names, then raises if ``fails``."""

    produces: Dict[str, List[str]] = {}
    reads: List[str] = []
    fails = False

    @classmethod
    def set(cls, produces: Dict[str, List[str]], reads: List[str] = [], fails: bool = False) -> None:
        cls.produces, cls.reads, cls.fails = produces, reads, fails


def _writing_analyzer(name: str, file: str) -> type:
    from unfurl.tosca_plugins.cloudmap_defs import RepositoryAnalyzer

    def analyze(self, context, repo_info, root_path):
        for url in type(self).produces.get(self.path, ()):
            context.add_record(Artifact(url=url))
        for url in type(self).reads:
            context.get_artifact(url)
        if type(self).fails:
            raise RuntimeError("boom")
        return None

    return type(name, (_Writes, RepositoryAnalyzer), {"files": (file,), "analyze": analyze})


_A = _writing_analyzer("_A", "a.txt")
_B = _writing_analyzer("_B", "b.txt")


class TestAnalyzeCheckout:
    """``CloudMap.analyze_checkout`` analyzes a checkout as it is."""

    @pytest.fixture(autouse=True)
    def _memory_store(self, memory_store: MemoryStore) -> None:
        self.memory_store = memory_store

    URL = "git://unfurl.cloud/group/project.git"

    def _checkout(self, tmp_path):
        repo = git.Repo.init(tmp_path / "project", initial_branch="main")
        repo.create_remote("origin", "https://unfurl.cloud/group/project.git")
        (tmp_path / "project" / "Dockerfile").write_text("FROM scratch\n")
        (tmp_path / "project" / ".gitlab-ci.yml").write_text("{}\n")
        repo.index.add(["Dockerfile", ".gitlab-ci.yml"])
        repo.index.commit("initial")
        return repo

    def _analyze(self, db, repo, branch, paths, analyzers=(), skip_analysis=False):
        from unfurl.repo import GitRepo

        cloud_map = CloudMap(None, "", db=db, skip_analysis=skip_analysis)
        for cls in analyzers:
            cloud_map.directory.analyzer.add_notable_class(cls)
        return cloud_map.analyze_checkout(self.URL, GitRepo(repo), branch, paths)

    def _checkout_ab(self, tmp_path):
        repo = git.Repo.init(tmp_path / "ab", initial_branch="main")
        repo.create_remote("origin", "https://unfurl.cloud/group/project.git")
        for name in ("a.txt", "b.txt"):
            (tmp_path / "ab" / name).write_text(name)
        repo.index.add(["a.txt", "b.txt"])
        repo.index.commit("initial")
        return repo

    def _claims(self, db, url: str) -> Dict[str, Set[str]]:
        """The analyzers named under each of the artifact ``url``'s sources."""
        record = db.get_artifact(url)
        assert record
        discovery = record.metadata.discovery
        return {
            source: set(
                (refs.types.get(EntitySchema.CloudMapAnalyzer) or {}).get("instantiated_by")
                or {}
            )
            for (_, source), refs in (discovery.sources.items() if discovery else ())
        }

    def _dump(self, db) -> Dict[Tuple[str, str], dict]:
        from unfurl.cloudmap.provenance import record_identity

        return {record_identity(r): r.asdict() for r in db.records()}

    def test_reanalyzing_unchanged_files_changes_nothing(self, tmp_path):
        db = self._db()
        repo = self._checkout(tmp_path)
        self._analyze(db, repo, "main", [])
        first = self._dump(db)
        self._analyze(db, repo, "main", [])
        assert self._dump(db) == first
        self._analyze(db, repo, "main", ["Dockerfile"])
        assert self._dump(db) == first

    def test_a_failed_analyzer_keeps_its_claims(self, tmp_path):
        """The claims of an analyzer that raised stay; those of the others
        that took part and no longer produce a record go."""
        db = self._db()
        repo = self._checkout_ab(tmp_path)
        _A.set({"a.txt": ["pkg:generic/ra"]})
        _B.set({"b.txt": ["pkg:generic/rb"]})
        self._analyze(db, repo, "main", [], (_A, _B))
        claimed = self._claims(db, "pkg:generic/rb")
        assert claimed == {
            self.URL: {CloudMap(None, "", db=db).analyzer_ref(_B).url},
            f"{self.URL}#:b.txt": {CloudMap(None, "", db=db).analyzer_ref(_B).url},
        }
        assert self._claims(db, "pkg:generic/ra")
        _A.set({})
        _B.set({}, fails=True)
        self._analyze(db, repo, "main", [], (_A, _B))
        assert self._claims(db, "pkg:generic/ra") == {}
        assert self._claims(db, "pkg:generic/rb") == claimed

    def test_an_analyzer_that_finds_no_files_retracts_its_claims(self, tmp_path):
        db = self._db()
        repo = self._checkout_ab(tmp_path)
        _A.set({})
        _B.set({"b.txt": ["pkg:generic/rb"]})
        self._analyze(db, repo, "main", [], (_A, _B))
        assert self._claims(db, "pkg:generic/rb")
        repo.index.remove(["b.txt"], working_tree=True)
        repo.index.commit("drop b")
        self._analyze(db, repo, "main", [], (_A, _B))
        assert self._claims(db, "pkg:generic/rb") == {}

    def test_a_project_without_the_analyzer_keeps_its_claims(self, tmp_path):
        """A record only a custom analyzer produced keeps its claim when a
        project that lacks the analyzer analyzes the repository."""
        db = self._db()
        repo = self._checkout_ab(tmp_path)
        _A.set({"a.txt": ["pkg:generic/ra"]})
        self._analyze(db, repo, "main", [], (_A,))
        claimed = self._claims(db, "pkg:generic/ra")
        assert claimed
        self._analyze(db, repo, "main", [])
        assert self._claims(db, "pkg:generic/ra") == claimed

    def test_a_deleted_generic_file_loses_its_claim(self, tmp_path):
        """A file no analyzer matches is claimed by the fallback analyzer, which
        takes part in analyzing the whole repository."""
        db = self._db()
        repo = self._checkout_ab(tmp_path)
        generic = f"{self.URL}#:a.txt"
        # already an artifact, so a push re-analyzes just this file
        db.add_record(Artifact(url=generic))
        self._analyze(db, repo, "main", ["a.txt"])
        assert self._claims(db, generic) == {
            self.URL: {
                "git://github.com/onecommons/unfurl.git#v0.0.0-test:"
                "unfurl/tosca_plugins/cloudmap_defs.py#RepositoryAnalyzer"
            }
        }
        repo.index.remove(["a.txt"], working_tree=True)
        repo.index.commit("drop a")
        self._analyze(db, repo, "main", [])
        assert self._claims(db, generic) == {}

    def test_a_record_another_analyzer_reads_keeps_its_url(self, tmp_path):
        """When the analyzer that claims a record no longer produces it but
        another still looks it up, the claim goes and the url stays, until a
        run that doesn't look it up."""
        db = self._db()
        repo = self._checkout_ab(tmp_path)
        _A.set({"a.txt": ["pkg:generic/t"]})
        _B.set({}, reads=["pkg:generic/t"])
        self._analyze(db, repo, "main", [], (_A, _B))
        a = CloudMap(None, "", db=db).analyzer_ref(_A).url
        file = f"{self.URL}#:a.txt"
        assert self._claims(db, "pkg:generic/t") == {self.URL: {a}, file: {a}}
        _A.set({})
        self._analyze(db, repo, "main", [], (_A, _B))
        assert self._claims(db, "pkg:generic/t") == {self.URL: set(), file: set()}
        _B.set({})
        self._analyze(db, repo, "main", [], (_A, _B))
        assert self._claims(db, "pkg:generic/t") == {}

    def test_choosing_what_to_reanalyze_is_no_use_of_the_artifact(self, tmp_path):
        """Looking a pushed file's artifact up, to tell whether to re-analyze
        just the files, doesn't keep a url its analyzer no longer claims."""
        db = self._db()
        repo = self._checkout_ab(tmp_path)
        file = f"{self.URL}#:a.txt"
        _A.set({"a.txt": [file]})
        self._analyze(db, repo, "main", [], (_A,))
        assert self._claims(db, file) == {
            self.URL: {CloudMap(None, "", db=db).analyzer_ref(_A).url}
        }
        _A.set({})
        # b.txt isn't an artifact, so the whole repository is analyzed
        self._analyze(db, repo, "main", ["a.txt", "b.txt"], (_A,))
        assert self._claims(db, file) == {}

    def test_a_run_that_skips_analysis_retracts_nothing(self, tmp_path: Path) -> None:
        db = self._db()
        repo = self._checkout_ab(tmp_path)
        db.add_record(
            Artifact(
                url="pkg:generic/old",
                metadata=ArtifactMetadata(discovery=Discovery(sources={self.URL: None})),
            )
        )
        self._analyze(db, repo, "main", [], skip_analysis=True)
        assert self._claims(db, "pkg:generic/old") == {self.URL: set()}

    def test_a_failure_outside_every_analyzer_skips_the_sweep(self, tmp_path):
        db = self._db()
        repo = self._checkout_ab(tmp_path)
        db.add_record(
            Artifact(
                url="pkg:generic/old",
                metadata=ArtifactMetadata(discovery=Discovery(sources={self.URL: None})),
            )
        )
        with patch.object(Directory, "analyze_repo", side_effect=RuntimeError("boom")):
            self._analyze(db, repo, "main", [])
        assert self._claims(db, "pkg:generic/old") == {self.URL: set()}

    def test_a_push_retracts_unfurl_s_claims(self, tmp_path):
        """Unfurl takes part in a push analysis of paths."""
        db = self._db()
        repo = self._checkout_ab(tmp_path)
        file = f"{self.URL}#:a.txt"
        unfurl = "git://github.com/onecommons/unfurl.git#v0.0.0-test"
        db.add_record(Artifact(url=file))
        db.add_record(
            Artifact(
                url="pkg:generic/u",
                metadata=ArtifactMetadata(
                    discovery=Discovery(
                        sources={
                            file: {
                                EntitySchema.CloudMapAnalyzer: {"instantiated_by": {unfurl: None}}
                            }
                        }
                    )
                ),
            )
        )
        _A.set({})
        self._analyze(db, repo, "main", ["a.txt"], (_A,))
        assert self._claims(db, "pkg:generic/u") == {}

    def test_a_url_no_analyzer_is_named_under_goes_as_before(self, tmp_path):
        """Not while an analyzer failed, nor from a record the analysis
        touched."""
        db = self._db()
        repo = self._checkout_ab(tmp_path)
        for url in ("pkg:generic/old", "pkg:generic/read"):
            db.add_record(
                Artifact(
                    url=url,
                    metadata=ArtifactMetadata(discovery=Discovery(sources={self.URL: None})),
                )
            )
        _A.set({}, reads=["pkg:generic/read"])
        _B.set({}, fails=True)
        self._analyze(db, repo, "main", [], (_A, _B))
        assert self._claims(db, "pkg:generic/old") == {self.URL: set()}
        _B.set({})
        self._analyze(db, repo, "main", [], (_A, _B))
        assert self._claims(db, "pkg:generic/old") == {}
        assert self._claims(db, "pkg:generic/read") == {self.URL: set()}

    def _db(self):
        db = self.memory_store({})
        db.add_record(Repository(url=self.URL, path="group/project", default_branch="main"))
        return db

    def test_new_file_analyzes_the_whole_repository(self, tmp_path):
        db = self._db()
        record = self._analyze(db, self._checkout(tmp_path), "main", ["Dockerfile"])
        assert record is not None
        assert db.get_artifact(f"{self.URL}#:Dockerfile")
        assert db.get_artifact(f"{self.URL}#:.gitlab-ci.yml")
        assert {key for _, key in record.contains} == {"Dockerfile", ".gitlab-ci.yml"}

    def test_known_files_are_reanalyzed_alone(self, tmp_path):
        db = self._db()
        repo = self._checkout(tmp_path)
        self._analyze(db, repo, "main", [])
        ci = db.get_artifact(f"{self.URL}#:.gitlab-ci.yml")
        assert ci
        db.delete_record(ci)
        record = self._analyze(db, repo, "main", ["Dockerfile"])
        assert db.get_artifact(f"{self.URL}#:Dockerfile")
        # the whole repository wasn't re-analyzed
        assert db.get_artifact(f"{self.URL}#:.gitlab-ci.yml") is None
        # and the other files' entries are left in contains
        assert record and ("", ".gitlab-ci.yml") in record.contains
        # a path that isn't an artifact yet: the whole repository is
        (tmp_path / "project" / "notes.txt").write_text("x")
        self._analyze(db, repo, "main", ["Dockerfile", "notes.txt"])
        assert db.get_artifact(f"{self.URL}#:.gitlab-ci.yml")

    def test_what_an_analysis_produced_carries_its_url(self, tmp_path):
        # a sweep finds what it replaces by matching the URL exactly
        db = self._db()
        repo = self._checkout(tmp_path)
        self._analyze(db, repo, "main", [])
        files = {f"{self.URL}#:Dockerfile", f"{self.URL}#:.gitlab-ci.yml"}
        assert {key for _, key in db.find_by_source(self.URL)} == files
        # re-analyzing one file still attributes its records to the repository
        self._analyze(db, repo, "main", ["Dockerfile"])
        assert {key for _, key in db.find_by_source(self.URL)} == files
        # off the default branch, the branch is in the URL
        repo.git.checkout("-q", "-b", "feature")
        self._analyze(db, repo, "feature", [])
        assert {key for _, key in db.find_by_source(f"{self.URL}#feature")} == {
            f"{self.URL}#feature:Dockerfile",
            f"{self.URL}#feature:.gitlab-ci.yml",
        }

    def test_the_analyzed_repository_is_unmarked(self, tmp_path):
        # created by another analysis, which marked it
        db = self.memory_store({})
        db.add_record(
            Repository(
                url=self.URL,
                path="group/project",
                default_branch="main",
                metadata=RepositoryMetadata(discovery=Discovery(dependent=True)),
            )
        )
        record = self._analyze(db, self._checkout(tmp_path), "main", [])
        assert record and record.metadata.discovery
        assert not record.metadata.discovery.dependent

    def test_replace_retracts_deleted_files(self, tmp_path):
        db = self._db()
        repo = self._checkout(tmp_path)
        self._analyze(db, repo, "main", [])
        ci = f"{self.URL}#:.gitlab-ci.yml"
        assert ci in {key for _, key in db.find_by_source(self.URL)}
        repo.index.remove([".gitlab-ci.yml"], working_tree=True)
        (tmp_path / "project" / "notes.txt").write_text("x")
        repo.index.add(["notes.txt"])
        repo.index.commit("delete ci")
        self._analyze(db, repo, "main", ["notes.txt"])
        assert {key for _, key in db.find_by_source(self.URL)} == {
            f"{self.URL}#:Dockerfile"
        }
        assert db.get_artifact(ci), "a sweep doesn't delete"

    def test_replace_keeps_to_its_branch(self, tmp_path):
        db = self._db()
        repo = self._checkout(tmp_path)
        self._analyze(db, repo, "main", [])
        on_main = {f"{self.URL}#:Dockerfile", f"{self.URL}#:.gitlab-ci.yml"}
        branch = f"{self.URL}#feature"
        repo.git.checkout("-b", "feature")
        self._analyze(db, repo, "feature", [])
        assert db.get_artifact(f"{branch}:.gitlab-ci.yml")
        repo.index.remove([".gitlab-ci.yml"], working_tree=True)
        repo.index.commit("delete ci on the branch")
        self._analyze(db, repo, "feature", [])
        assert {key for _, key in db.find_by_source(branch)} == {f"{branch}:Dockerfile"}
        # the default branch's artifacts aren't the branch's to retract
        assert {key for _, key in db.find_by_source(self.URL)} == on_main
        repo.git.checkout("main")
        self._analyze(db, repo, "main", [])
        # nor the branch's the default branch's
        assert {key for _, key in db.find_by_source(branch)} == {f"{branch}:Dockerfile"}

    def test_other_branches_are_qualified(self, tmp_path):
        db = self._db()
        repo = self._checkout(tmp_path)
        self._analyze(db, repo, "main", [])
        repo.git.checkout("-b", "feature")
        record = self._analyze(db, repo, "feature", ["Dockerfile"])
        assert record is not None
        assert db.get_artifact(f"{self.URL}#feature:Dockerfile")
        assert {key for _, key in record.contains} == {
            "Dockerfile",
            ".gitlab-ci.yml",
            "#feature:Dockerfile",
            "#feature:.gitlab-ci.yml",
        }
        assert record.revision == ""
        assert record.contains_artifact_url("#feature:Dockerfile") == (
            f"{self.URL}#feature:Dockerfile"
        )


_CREDENTIALS = {"X-Git-Credentials": base64.b64encode(b"user:s3cret").decode()}


def _server_config(clones: Path) -> Dict[str, str]:
    return dict(UNFURL_CLONE_ROOT=str(clones), UNFURL_CLOUD_SERVER="https://unfurl.cloud")


def test_analyze_endpoint_repo_locator(tmp_path):
    from werkzeug.exceptions import HTTPException

    from unfurl.server.cloudmap import _analysis_repo_locator
    from unfurl.server.serve import app

    clones, other = tmp_path / "clones", tmp_path / "other"
    (other / "example.com").mkdir(parents=True)
    (other / "example.com" / "link").symlink_to(tmp_path)
    # a host's directory that leads into the server's checkouts
    (clones / "private/group").mkdir(parents=True)
    (clones / "evil.example").symlink_to(clones / "private/group")
    with app.test_request_context(), patch.dict(app.config, _server_config(clones)):
        locate = _analysis_repo_locator(str(other))
        # the server's own checkout of a project on the unfurl cloud server
        assert locate("git://unfurl.cloud/group/project.git", "main", False) == str(
            clones / "public/group/project/main"
        )
        # anything else by host and path
        assert locate("git://github.com/owner/repo.git", "main", True) == str(
            other / "github.com/owner/repo"
        )
        for url in (
            "git://github.com/../private/group/project/main.git",
            "git://github.com/owner//repo.git",
            "git://../private/group/project/main.git",
            "git:///group/project.git",
            "git://example.com/link/elsewhere/repo.git",
            "git://github.com/owner/re\0po.git",
            "git://unfurl.cloud/.git",
            # nor a clone into the server's checkouts
            "git://unfurl.cloud/group/project.git#clone",
        ):
            with pytest.raises(HTTPException):
                locate(url.removesuffix("#clone"), "main", url.endswith("#clone"))
        # never in the server's checkouts, from any root
        for root, url in (
            (clones, "git://private/group/project/main.git"),
            (clones, "git://public/group/project/main.git"),
            (tmp_path, "git://clones/private/group/project/main.git"),
            (clones, "git://evil.example/project/main.git"),
        ):
            with pytest.raises(HTTPException):
                _analysis_repo_locator(str(root))(url, "main", False)


def test_analysis_takes_no_local_path(tmp_path, memory_store: MemoryStore):
    """With located repositories, as the server's are, a url without a scheme
    isn't a path on its filesystem."""
    checkout = tmp_path / "checkout"
    git.Repo.init(checkout, initial_branch="main").create_remote(
        "origin", "https://example.com/group/project.git"
    )
    (checkout / "Dockerfile").write_text("FROM scratch\n")
    cloud_map = CloudMap(
        None,
        "",
        localrepo_root=str(tmp_path / "root"),
        db=memory_store({}),
        repo_locator=lambda url, branch, clone: str(tmp_path / "located"),
    )
    url, from_path = cloud_map._normalize_analyzed_url(str(checkout / "Dockerfile"))
    assert not from_path and url.startswith("pkg:oci"), url
    assert not cloud_map.directory.repos


def test_analysis_reads_a_private_checkout_only_with_access(tmp_path):
    """The server's private checkout of a project, only for a request whose
    credentials can read the project, checked once per request."""
    from unfurl.server import cloudmap as server_cloudmap
    from unfurl.server.serve import app

    clones = tmp_path / "clones"
    private = clones / "private/group/project/main"
    (private / ".git").mkdir(parents=True)
    public = clones / "public/group/project/main"
    url = "git://unfurl.cloud/group/project.git"
    checks: List[Tuple[str, Tuple[str, str]]] = []
    access = False

    def readable(project_id: str, credentials: Tuple[str, str]) -> bool:
        checks.append((project_id, credentials))
        return access

    for access, headers, expected in (
        (True, {}, public),
        (False, _CREDENTIALS, public),
        (True, _CREDENTIALS, private),
    ):
        checks.clear()
        with app.test_request_context(headers=headers), patch.dict(
            app.config, _server_config(clones)
        ), patch.object(server_cloudmap, "_readable", readable):
            locate = server_cloudmap._analysis_repo_locator(str(tmp_path / "other"))
            assert locate(url, "main", False) == str(expected), headers
            assert locate(url, "main", False) == str(expected), headers
        assert checks == ([("group/project", ("user", "s3cret"))] if headers else [])


def test_the_read_check_keeps_credentials_out_of_sight(caplog):
    """The read check gives git the request's credentials in its environment,
    not its command line, and never logs them."""
    from unfurl.server.cloudmap import _readable
    from unfurl.server.serve import app

    calls: List[Tuple[List[str], Dict[str, str]]] = []

    def execute(self, command, **kw):
        calls.append((list(command), dict(self._environment)))
        raise git.GitCommandError(
            command, 128, stderr="can't read https://user:s3cret@unfurl.cloud/"
        )

    with app.app_context(), patch.dict(
        app.config, UNFURL_CLOUD_SERVER="https://unfurl.cloud"
    ), patch.object(git.cmd.Git, "execute", execute), caplog.at_level(logging.DEBUG):
        assert not _readable("group/project", ("user", "s3cret"))
    [(command, env)] = calls
    assert "ls-remote" in command and "https://unfurl.cloud/group/project.git" in command
    assert "s3cret" not in " ".join(command)
    assert any("s3cret" in value for value in env.values()), env
    assert "group/project" in caplog.text
    assert "s3cret" not in caplog.text


def test_directory_takes_only_the_url_s_checkout(tmp_path, memory_store: MemoryStore):
    """A located checkout of another repository isn't found, nor kept for
    another lookup to find."""
    located = tmp_path / "located"
    git.Repo.init(located, initial_branch="main").create_remote(
        "origin", "https://example.com/group/other.git"
    )
    directory = CloudMap(
        None,
        "",
        localrepo_root=str(tmp_path / "root"),
        db=memory_store({}),
        repo_locator=lambda url, branch, clone: str(located),
    ).directory
    assert directory.find_repo("git://example.com/group/project.git", "") is None
    assert not directory.repos
    found = directory.find_repo("git://example.com/group/other.git", "")
    assert found and os.path.samefile(found.working_dir, located)


def test_analysis_never_clones_into_the_server_s_checkouts(
    tmp_path, memory_store: MemoryStore
):
    """A host's download for analysis goes in that host's directory, never in
    the server's own checkouts, though they share a root."""
    from werkzeug.exceptions import HTTPException

    from unfurl.cloudmap.host import RepositoryHost
    from unfurl.server.cloudmap import _analysis_repo_locator
    from unfurl.server.serve import app

    upstream = git.Repo.init(tmp_path / "upstream", initial_branch="main")
    (tmp_path / "upstream" / "f").write_text("x")
    upstream.index.add(["f"])
    upstream.index.commit("initial")
    clone_from = git.Repo.clone_from

    def fetch(url: str, to_path: str, **kw) -> git.Repo:
        return clone_from(str(tmp_path / "upstream"), to_path, **kw)

    clones = tmp_path / "clones"
    host = RepositoryHost("", "", "", getLogger("unfurl"))
    with app.test_request_context(), patch.dict(
        app.config, _server_config(clones)
    ), patch.object(git.Repo, "clone_from", fetch):
        directory = CloudMap(
            None,
            "",
            localrepo_root=str(clones),
            db=memory_store({}),
            repo_locator=_analysis_repo_locator(str(clones)),
        ).directory
        server_project = Repository(
            url="git://unfurl.cloud/group/project.git", path="group/project"
        )
        with pytest.raises(HTTPException) as refused:
            host.fetch_repo(
                "https://unfurl.cloud/group/project.git", server_project, directory
            )
        assert refused.value.response
        assert "can't clone" in refused.value.response.get_json()["message"]
        assert not (clones / "public").exists() and not (clones / "private").exists()
        elsewhere = Repository(url="git://example.com/group/project.git", path="group/project")
        cloned, _ = host.fetch_repo(
            "https://example.com/group/project.git", elsewhere, directory
        )
        assert cloned and os.path.samefile(
            cloned.working_dir, clones / "example.com/group/project"
        )


def test_directory_repo_locator(tmp_path, memory_store: MemoryStore):
    """With a locator, a directory finds and clones repositories where the
    locator says rather than searching its root."""
    url = "git://example.com/group/project.git"
    located = tmp_path / "located"

    clones: List[bool] = []

    def locate(repo_url, branch, clone):
        assert (repo_url, branch) == (url, "main")
        clones.append(clone)
        return str(located)

    upstream = git.Repo.init(tmp_path / "upstream", initial_branch="main")
    (tmp_path / "upstream" / "f").write_text("x")
    upstream.index.add(["f"])
    upstream.index.commit("initial")
    # a checkout under the root that only a search would find
    stray = git.Repo.clone_from(str(tmp_path / "upstream"), tmp_path / "root" / "stray")
    stray.remotes.origin.set_url("https://example.com/group/project.git")

    db = memory_store({})
    cloud_map = CloudMap(
        None, "", localrepo_root=str(tmp_path / "root"), db=db, repo_locator=locate
    )
    directory = cloud_map.directory
    assert directory.find_repo(url, "") is None

    repo_info = Repository(url=url, path="group/project")
    cloned = directory.clone_repo(repo_info, str(tmp_path / "upstream"))
    assert os.path.samefile(cloned.working_dir, located)
    cloned.repo.remotes.origin.set_url("https://example.com/group/project.git")
    found = CloudMap(
        None, "", localrepo_root=str(tmp_path / "root"), db=db, repo_locator=locate
    ).directory.find_repo(url, "")
    assert found and os.path.samefile(found.working_dir, located)
    assert clones == [False, True, False]


def test_matches_source_by_branch():
    from unfurl.cloudmap.provenance import ProvenanceTrackingContext

    matches = ProvenanceTrackingContext.matches_source
    repo = "git://example.com/r.git"
    assert matches(f"{repo}#:f.yaml", repo)
    assert matches(f"{repo}#feature:f.yaml", f"{repo}#feature")
    # each branch collects only its own files
    assert not matches(f"{repo}#feature:f.yaml", repo)
    assert not matches(f"{repo}#:f.yaml", f"{repo}#feature")
    assert not matches(f"{repo}#feature2:f.yaml", f"{repo}#feature")
    # a file's url doesn't collect other paths
    assert not matches(f"{repo}#feature:f.yaml.bak", f"{repo}#feature:f.yaml")


def test_field_pointers_match_rust():
    """Shared with `field_pointers_match_python` in
    rust/git-sync/src/formats/cloudmap.rs."""
    import json
    from unfurl.cloudmap.provenance import field_pointers

    fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "field_pointers.json").read_text()
    )
    assert sorted(field_pointers(fixture["record"])) == fixture["pointers"]


class TestAppliedOwnership:
    """Analysis only overwrites the fields it wrote last time
    (``metadata.discovery.applied``); any other write takes over the fields it
    changes."""

    @pytest.fixture(autouse=True)
    def _memory_store(self, memory_store: MemoryStore) -> None:
        self.memory_store = memory_store

    REPO = "git://example.com/repo.git"
    KEY = "git://example.com/repo.git#:a.yaml"

    def _context(self):
        from unfurl.cloudmap.provenance import ProvenanceTrackingContext

        return ProvenanceTrackingContext(self.memory_store({}))

    def _analyze(self, context, source, **metadata):
        with context._tracking_provenance(source):
            context.add_record(
                Artifact(url=self.KEY, metadata=ArtifactMetadata(**metadata))
            )
        return context.get_artifact(self.KEY)

    def _applied(self, record, source):
        return record.metadata.discovery.applied.get(source, [])

    def test_a_manual_change_survives_reanalysis(self):
        context = self._context()
        record = self._analyze(context, self.REPO, title="T", description="analyzed")
        assert self._applied(record, self.REPO) == [
            "metadata/description",
            "metadata/title",
        ]
        record.metadata.description = "edited"
        context.add_record(record)
        assert self._applied(record, self.REPO) == ["metadata/title"]

        record = self._analyze(context, self.REPO, title="T2", description="reanalyzed")
        assert record.metadata.description == "edited"
        assert record.metadata.title == "T2"
        assert self._applied(record, self.REPO) == ["metadata/title"]

    def test_taking_over_every_field_isnt_forgotten(self):
        # a record left with no fields analysis owns isn't one analysis has
        # never tracked, which it would own entirely
        context = self._context()
        record = self._analyze(context, self.REPO, title="analyzed")
        record.metadata.title = "edited"
        context.add_record(record)
        assert record.metadata.discovery.applied == {self.REPO: []}
        record = self._analyze(context, self.REPO, title="reanalyzed")
        assert record.metadata.title == "edited"

    def test_an_untracked_record_stays_tracked_after_an_empty_write(self):
        # writing nothing still starts tracking, or the writer, now a source,
        # would own every field of an untracked record next time
        db = self.memory_store({})
        db.add_record(
            Artifact(
                url=self.KEY,
                metadata=ArtifactMetadata(
                    title="T", discovery=Discovery(sources={self.REPO: None})
                ),
            )
        )
        from unfurl.cloudmap.provenance import ProvenanceTrackingContext

        context = ProvenanceTrackingContext(db)
        other = "https://api.example.com/a"
        record = self._analyze(context, other, title="T")
        assert record.metadata.discovery.applied == {other: []}
        record = self._analyze(context, other, title="T2")
        assert record.metadata.title == "T"
        assert record.metadata.discovery.applied == {other: []}

    def test_an_extension_survives_reanalysis(self):
        context = self._context()
        record = self._analyze(context, self.REPO, title="analyzed")
        record.extensions["org.example.notes"] = {"by": "hand"}
        context.add_record(record)
        record = self._analyze(context, self.REPO, title="reanalyzed")
        assert record.metadata.title == "reanalyzed"
        assert record.extensions == {"org.example.notes": {"by": "hand"}}

    def test_a_manual_change_to_a_nested_key_is_kept(self):
        context = self._context()
        record = self._analyze_type(context, version="1.0", status="present")
        assert self._applied(record, self.REPO) == [
            "type/unfurl.nodes.App/status",
            "type/unfurl.nodes.App/version",
        ]
        record.type = TypeRefs(
            {"unfurl.nodes.App": TypeRefConstraint(version="1.0", status="failed")}
        )
        context.add_record(record)
        assert self._applied(record, self.REPO) == ["type/unfurl.nodes.App/version"]
        record = self._analyze_type(context, version="2.0", status="present")
        constraint = record.type.types["unfurl.nodes.App"]
        assert (constraint["version"], constraint["status"]) == ("2.0", "failed")

    def _analyze_type(self, context, **constraint):
        with context._tracking_provenance(self.REPO):
            context.add_record(
                Artifact(
                    url=self.KEY,
                    type=TypeRefs({"unfurl.nodes.App": TypeRefConstraint(**constraint)}),
                )
            )
        return context.get_artifact(self.KEY)

    def test_unapplied_keys_change_only_at_their_default(self):
        from unfurl.cloudmap.provenance import _default_leaves, _merge_owned

        defaults = _default_leaves(Artifact)
        source = self.REPO
        previous = {
            "metadata": {
                "title": "",  # the default, so analysis can set it
                "description": "someone's",
                "discovery": {
                    "sources": {"https://api.example.com/a": None},
                    "applied": {"https://api.example.com/a": []},
                },
            },
            # an entry of a map is never a default, even with no constraint
            "type": {"unfurl.nodes.App": None},
        }
        incoming = {
            "metadata": {"title": "T", "description": "analyzed"},
            "type": {"unfurl.nodes.App": {"version": "1.0"}},
        }
        merged, written = _merge_owned(
            previous, incoming, source, defaults, False, self.KEY
        )
        assert merged == {
            "metadata": {"title": "T", "description": "someone's"},
            "type": {"unfurl.nodes.App": None},
        }
        assert written == ["metadata/title"]

    def test_untracked_records(self):
        # a record written before `applied` was kept is its producer's...
        from unfurl.cloudmap.provenance import ProvenanceTrackingContext

        for source, sources, expected in (
            (self.REPO, [self.REPO], "reanalyzed"),
            # a record analyzed from its own url doesn't list it
            (self.KEY, [], "reanalyzed"),
            # ...but not a record another source, or a person, wrote
            (self.REPO, ["https://api.example.com/a"], "untracked"),
            (self.REPO, [], "untracked"),
        ):
            db = self.memory_store({})
            db.add_record(
                Artifact(
                    url=self.KEY,
                    metadata=ArtifactMetadata(
                        title="untracked", discovery=Discovery(sources={url: None for url in sources})
                    ),
                )
            )
            record = self._analyze(
                ProvenanceTrackingContext(db), source, title="reanalyzed"
            )
            assert record.metadata.title == expected, (source, sources)

    def test_a_field_no_longer_produced_is_removed(self):
        context = self._context()
        self._analyze(context, self.REPO, title="T", description="analyzed")
        record = self._analyze(context, self.REPO, title="T")
        assert record.metadata.title == "T"
        assert not record.metadata.description

    def test_sources_keep_to_their_own_fields(self):
        context = self._context()
        other = "https://api.example.com/a"
        self._analyze(context, self.REPO, title="T")
        record = self._analyze(context, other, title="other", description="D")
        # the title was the repository's, so the other source leaves it
        assert (record.metadata.title, record.metadata.description) == ("T", "D")
        assert self._applied(record, other) == ["metadata/description"]
        record = self._analyze(context, self.REPO, title="T2")
        assert (record.metadata.title, record.metadata.description) == ("T2", "D")
        assert self._applied(record, self.REPO) == ["metadata/title"]

    def test_changes_made_in_place_are_seen(self):
        from unfurl.cloudmap.provenance import ProvenanceTrackingContext

        db = self.memory_store({})
        other = "https://api.example.com/repo"
        db.add_record(
            Repository(
                url=self.REPO,
                path="repo",
                metadata=RepositoryMetadata(
                    discovery=Discovery(sources={other: None}, applied={other: ["path"]})
                ),
            )
        )
        context = ProvenanceTrackingContext(db)
        stored = context.get_repository(self.REPO)
        assert stored is not None
        # modified as read, before being added back
        stored.contains = TypeRefs.urls_fromdict({"a.yaml": None}, keys_are_urls=True)
        with context._tracking_provenance(self.REPO):
            context.add_record(stored)
        assert self._applied(stored, self.REPO) == ["contains/a.yaml"]
        assert self._applied(stored, other) == ["path"]

    def test_updating_the_stored_record_isnt_restricted(self):
        context = self._context()
        other = "https://api.example.com/a"
        self._analyze(context, other, title="other's", description="D")
        stored = self._analyze(context, self.REPO, title="T")
        assert stored.metadata.title == "other's"
        # retrieved and updated rather than produced anew
        stored.metadata.title = "T"
        stored.metadata.description = ""
        with context._tracking_provenance(self.REPO):
            context.add_record(stored)
        record = context.get_artifact(self.KEY)
        assert (record.metadata.title, record.metadata.description) == ("T", "")
        assert self._applied(record, self.REPO) == ["metadata/title"]
        assert self._applied(record, other) == []

    def test_updating_an_untracked_record_keeps_its_fields(self):
        # the untracked record was the source's, so the fields it leaves as
        # they were stay its own
        db = self.memory_store({})
        db.add_record(
            Artifact(
                url=self.KEY,
                metadata=ArtifactMetadata(
                    title="T", description="D", discovery=Discovery(sources={self.REPO: None})
                ),
            )
        )
        from unfurl.cloudmap.provenance import ProvenanceTrackingContext

        context = ProvenanceTrackingContext(db)
        stored = context.get_artifact(self.KEY)
        stored.metadata.title = "T2"
        with context._tracking_provenance(self.REPO):
            context.add_record(stored)
        assert self._applied(stored, self.REPO) == [
            "metadata/description",
            "metadata/title",
        ]


def test_schema_files_are_checked_once(monkeypatch, tmp_path):
    """A schema read from a file is checked against the metaschema the first
    time only; one without a file, every time."""
    from jsonschema import Draft7Validator
    from unfurl.util import find_schema_errors

    checked = []
    monkeypatch.setattr(Draft7Validator, "check_schema", checked.append)
    schema = {"type": "object"}
    path = str(tmp_path / "schema.json")
    for _ in range(2):
        assert find_schema_errors({}, schema, path) is None
    assert len(checked) == 1
    for _ in range(2):
        assert find_schema_errors({}, schema) is None
    assert len(checked) == 3


_MINIMAL_RECORDS = {
    "repositories": ("git://example.com/org/repo.git", {"path": "org/repo"}),
    "artifacts": ("pkg:npm/example", {"digest": "sha256:0"}),
    "components": ("label@example.com", {"status": "production"}),
    "services": ("https://svc.example.com", {"access": "public"}),
    "instantiations": ("https://ci.example.com/run/1", {"revision": "abc"}),
    "types": ("Thing@example.com", {"name": "Thing@example.com", "kind": "component"}),
}


def _load_records(route: str, records: dict, tmp_path: Path) -> None:
    """Validates ``records`` as a ``POST /cloudmap`` body or loads them from a
    cloudmap file, as ``route`` says."""
    from unfurl.server.schemas import PostCloudmapRequest

    if route == "post":
        PostCloudmapRequest(**records)
    else:
        path = tmp_path / "cloudmap.yaml"
        document = {"apiVersion": API_VERSION, "kind": "CloudMap", **records}
        path.write_text(json.dumps(document))
        CloudMapDB(str(path))


@pytest.mark.parametrize("section", sorted(_MINIMAL_RECORDS))
def test_custom_record_properties_need_an_authority(section: str) -> None:
    from pydantic import ValidationError
    from unfurl.server.schemas import PostCloudmapRequest

    key, record = _MINIMAL_RECORDS[section]

    def post(extra: dict) -> PostCloudmapRequest:
        return PostCloudmapRequest(**{section: {key: dict(record, **extra)}})

    post({"org.foo.custom-property": 1})
    if section not in ("repositories", "types"):
        post({"versions": {"v1": {"org.foo.custom-property": 1}}})
    for unqualified in ("custom-property", "foo.custom-property", "1org.foo.bar"):
        with pytest.raises(ValidationError, match="does not match any of the regexes"):
            post({unqualified: 1})


_METADATA_KEYS = [
    # metadata, and the sections whose records may carry it
    ({"title": "t"}, set(_MINIMAL_RECORDS)),
    ({"org.foo.custom-property": 1}, set(_MINIMAL_RECORDS)),
    ({"bogus": 1}, set()),
    ({"license_url": "u"}, {"repositories"}),
    ({"license_url": 5}, set()),
    ({"platforms": [{"os": "linux"}]}, {"artifacts"}),
    ({"platforms": "x"}, set()),
]


@pytest.mark.parametrize("route", ["post", "file"])
@pytest.mark.parametrize("metadata, accepted_by", _METADATA_KEYS)
@pytest.mark.parametrize("section", sorted(_MINIMAL_RECORDS))
def test_metadata_takes_only_its_own_kinds_keys(
    section: str, metadata: dict, accepted_by: Set[str], route: str, tmp_path: Path
) -> None:
    from pydantic import ValidationError
    from unfurl.util import UnfurlSchemaError

    key, record = _MINIMAL_RECORDS[section]
    records = {section: {key: dict(record, metadata=metadata)}}
    if section in accepted_by:
        _load_records(route, records, tmp_path)
    else:
        with pytest.raises(
            (ValidationError, UnfurlSchemaError), match=re.escape(next(iter(metadata)))
        ):
            _load_records(route, records, tmp_path)


@pytest.mark.parametrize("route", ["post", "file"])
def test_a_type_needs_a_kind(route: str, tmp_path: Path) -> None:
    from pydantic import ValidationError
    from unfurl.util import UnfurlSchemaError

    records = {"types": {"Thing@example.com": {"name": "Thing@example.com"}}}
    with pytest.raises(
        (ValidationError, UnfurlSchemaError), match="'kind' is a required property"
    ):
        _load_records(route, records, tmp_path)


@pytest.mark.parametrize(
    "section, key, record, unexpected",
    [
        ("artifacts", "pkg:npm/example", {"metadata": {"bogus": 1}}, "bogus"),
        ("types", "Thing@example.com", {"kind": "component", "x": 1}, "x"),
    ],
)
def test_an_undeclared_key_is_reported_with_the_extension_pattern(
    section: str, key: str, record: dict, unexpected: str
) -> None:
    """Also where the record or its metadata takes its properties through
    ``allOf``, which jsonschema reports as unevaluated properties."""
    from unfurl.server.schemas import load_cloudmap_schema
    from unfurl.util import find_schema_errors

    doc = {"apiVersion": "unfurl/v1.0.0", "kind": "CloudMap", section: {key: record}}
    found = find_schema_errors(doc, load_cloudmap_schema())
    assert found is not None
    message = found[0]
    assert f"'{unexpected}' was unexpected" in message, message
    assert "does not match any of the regexes" in message, message


_METADATA_EXTENSIONS = {
    "org.foo.custom-property": "x",
    "org.foo.nested": {"a": [1, {"b": None}]},
    "org.foo.zero": 0,
}


def test_metadata_extensions_round_trip(tmp_path: Path, open_store: OpenStore) -> None:
    from ruamel.yaml import YAML

    metadata = {"title": "t", **_METADATA_EXTENSIONS}
    document = {
        "apiVersion": API_VERSION,
        "kind": "CloudMap",
        **{
            section: {key: dict(record, metadata=metadata)}
            for section, (key, record) in _MINIMAL_RECORDS.items()
        },
    }
    cloudmap_path = tmp_path / "cloudmap.yaml"
    # block style: saved back in flow style, a url key is left unquoted,
    # which libyaml (ruamel's C parser) can't read
    yaml = YAML(typ="safe")
    yaml.default_flow_style = False
    yaml.dump(document, cloudmap_path)
    db = open_store(str(cloudmap_path))
    for section, (key, _) in _MINIMAL_RECORDS.items():
        record = getattr(db, section)[key]
        assert record.metadata.extensions == _METADATA_EXTENSIONS, section
    db.save()

    saved = YAML(typ="safe").load(cloudmap_path.read_text())
    reloaded = open_store(str(cloudmap_path))
    for section, (key, _) in _MINIMAL_RECORDS.items():
        assert saved[section][key]["metadata"] == metadata, section
        assert getattr(reloaded, section)[key] == getattr(db, section)[key], section


_EXTENSIONS = {"org.foo.custom-property": "x", "org.foo.nested": {"a": [1, {"b": None}]}}
# a version's own values, so they're saved rather than inherited
_VERSION_EXTENSIONS = {"org.foo.custom-property": "y", "org.foo.nested": {"a": [2]}}

_EXTENDED_CLOUDMAP = f"""
apiVersion: {API_VERSION}
kind: CloudMap
repositories:
  git://example.com/org/repo.git:
    path: org/repo
    org.foo.custom-property: x
    org.foo.nested: {{a: [1, {{b: null}}]}}
artifacts:
  pkg:npm/example:
    digest: sha256:0
    org.foo.custom-property: x
    org.foo.nested: {{a: [1, {{b: null}}]}}
    versions:
      "@1.0":
        digest: sha256:1
        org.foo.custom-property: y
        org.foo.nested: {{a: [2]}}
components:
  label@example.com:
    status: production
    org.foo.custom-property: x
    org.foo.nested: {{a: [1, {{b: null}}]}}
    versions:
      v1:
        status: beta
        org.foo.custom-property: y
        org.foo.nested: {{a: [2]}}
services:
  https://svc.example.com:
    access: public
    org.foo.custom-property: x
    org.foo.nested: {{a: [1, {{b: null}}]}}
    versions:
      v1:
        access: private
        org.foo.custom-property: y
        org.foo.nested: {{a: [2]}}
instantiations:
  https://ci.example.com/run/1:
    revision: abc
    org.foo.custom-property: x
    org.foo.nested: {{a: [1, {{b: null}}]}}
    versions:
      "2":
        revision: def
        org.foo.custom-property: y
        org.foo.nested: {{a: [2]}}
types:
  Thing@example.com:
    name: Thing@example.com
    kind: component
    org.foo.custom-property: x
    org.foo.nested: {{a: [1, {{b: null}}]}}
"""


def _version_records(section: dict) -> Iterator[dict]:
    for record in section.values():
        yield from (record.get("versions") or {}).values()


def test_record_extensions_round_trip(tmp_path: Path, open_store: OpenStore) -> None:
    from ruamel.yaml import YAML

    cloudmap_path = tmp_path / "cloudmap.yaml"
    cloudmap_path.write_text(_EXTENDED_CLOUDMAP)
    db = open_store(str(cloudmap_path))
    assert db.artifacts["pkg:npm/example"].extensions == _EXTENSIONS
    db.save()

    saved = YAML(typ="safe").load(cloudmap_path.read_text())
    sections = [
        "repositories",
        "artifacts",
        "components",
        "services",
        "instantiations",
        "types",
    ]
    for section in sections:
        for record in saved[section].values():
            assert {k: record.get(k) for k in _EXTENSIONS} == _EXTENSIONS, section
        for version in _version_records(saved[section]):
            assert {k: version.get(k) for k in _EXTENSIONS} == _VERSION_EXTENSIONS
    assert len(list(_version_records(saved["artifacts"]))) == 1
    reloaded = open_store(str(cloudmap_path))
    assert reloaded.types["Thing@example.com"].extensions == _EXTENSIONS
    assert reloaded.services["https://svc.example.com"].versions[
        "v1"
    ].extensions == (_VERSION_EXTENSIONS)


def test_versions_inherit_extensions(tmp_path: Path, open_store: OpenStore) -> None:
    from ruamel.yaml import YAML

    cloudmap_path = tmp_path / "cloudmap.yaml"
    cloudmap_path.write_text(
        f"""
apiVersion: {API_VERSION}
kind: CloudMap
artifacts:
  pkg:npm/example:
    org.foo.owner: team-a
    org.foo.tier: 1
    versions:
      "@1.0":
        digest: sha256:1
      "@2.0":
        org.foo.tier: 2
"""
    )
    artifact = open_store(str(cloudmap_path)).artifacts["pkg:npm/example"]
    inherited = artifact.versions["@1.0"]
    overridden = artifact.versions["@2.0"]
    assert inherited.extensions == {"org.foo.owner": "team-a", "org.foo.tier": 1}
    assert overridden.extensions == {"org.foo.owner": "team-a", "org.foo.tier": 2}

    db = open_store(str(cloudmap_path))
    db.save()
    saved = YAML(typ="safe").load(cloudmap_path.read_text())
    versions = saved["artifacts"]["pkg:npm/example"]["versions"]
    assert versions["@1.0"] == {"digest": "sha256:1"}
    assert versions["@2.0"] == {"org.foo.tier": 2}


def test_type_versions(tmp_path: Path, open_store: OpenStore) -> None:
    from ruamel.yaml import YAML
    from unfurl.cloudmap.db import _record_matcher

    name = "Foo@example.com/types:foo.py"
    versions = {"#v1": {"source": "git://example.com/types.git#v1:foo.py"}, "#v2": {"kind": "facet"}}
    cloudmap_path = tmp_path / "cloudmap.yaml"
    cloudmap_path.write_text(
        json.dumps(
            {
                "apiVersion": API_VERSION,
                "kind": "CloudMap",
                "types": {
                    name: {
                        "kind": "component",
                        "extends": ["Base@example.com/types:base.py"],
                        "versions": versions,
                    }
                },
            }
        )
    )
    db = open_store(str(cloudmap_path))
    v1, v2 = db.types[name + "#v1"], db.types[name + "#v2"]
    assert (v1.name, v1.kind, v1.extends) == (name + "#v1", "component", [])
    assert v2.kind == "facet"
    assert [r.key for r in db.search(kind="types", key=name + "#v1")] == [name]

    db.save()
    saved = YAML(typ="safe").load(cloudmap_path.read_text())
    assert list(saved["types"]) == [name]
    assert saved["types"][name]["versions"] == versions

    # a type's version key joins onto its name, not onto a url
    matches = _record_matcher({}, (), (), key=name + "#v1")
    assert matches is not None
    raw = saved["types"][name]
    assert matches("types", name, raw)
    assert not matches("artifacts", name, raw)

    db.delete_record(db.types[name])
    assert not db.types
    with pytest.raises(ValueError, match="must start with '#'"):
        CloudType(name=name, kind="component", versions={"v1": {}})


def test_record_extensions_need_an_authority(tmp_path: Path, open_store: OpenStore) -> None:
    from unfurl.util import UnfurlSchemaError

    cloudmap_path = tmp_path / "cloudmap.yaml"
    cloudmap_path.write_text(
        _EXTENDED_CLOUDMAP.replace("org.foo.custom-property", "custom-property", 1)
    )
    if open_store is CloudMapDB:
        with pytest.raises(UnfurlSchemaError, match="custom-property"):
            open_store(str(cloudmap_path))
    else:
        from unfurl.cloudmap.gitsync_db import GitSyncCloudMapDB

        # git-sync validates each record: only the repository is rejected
        db = open_store(str(cloudmap_path))
        assert isinstance(db, GitSyncCloudMapDB)
        assert db.invalid == ["cloudmap.yaml"]
        assert "git://example.com/org/repo.git" not in db.repositories
        assert "pkg:npm/example" in db.artifacts
    with pytest.raises(TypeError, match='"org.example.custom-property"'):
        Artifact(url="pkg:npm/example", **{"custom-property": 1})


def test_extension_pattern_matches_the_schema() -> None:
    from unfurl.tosca_plugins.cloudmap_defs import EXTENSION_PROPERTY_PATTERN
    from unfurl.util import load_cloudmap_schema

    definitions = load_cloudmap_schema()["definitions"]
    for name in (
        "repository",
        "artifact",
        "component",
        "service",
        "instantiation",
        "type",
        "sharedMetadata",
    ):
        patterns = list(definitions[name]["patternProperties"])
        assert patterns == [EXTENSION_PROPERTY_PATTERN.pattern], name


def test_every_url_python_checks_the_schema_checks() -> None:
    """Each URL ``validate_url`` checks in a record is one the schema refuses
    whitespace in, so git-sync saves no record python can't load."""
    import unfurl.tosca_plugins.cloudmap_defs as defs_module
    from unfurl.util import load_cloudmap_schema

    definitions = load_cloudmap_schema()["definitions"]

    def refuses_whitespace(pattern: str) -> bool:
        return re.fullmatch(pattern, "x") is not None and not any(
            re.fullmatch(pattern, f"a{c}b") for c in " \t\n"
        )

    assert refuses_whitespace(definitions["urlString"]["pattern"])
    # where each check's value is: a field, or the keys of a map
    fields = {
        "{shared}": ("sharedMetadata", "properties"),
        "Repository": ("repository", "properties"),
        "RepositoryMetadata": ("repository", "properties", "metadata", "allOf", 1, "properties"),
        "CloudType": ("type", "properties"),
        "Instantiation": ("instantiation", "properties"),
        "ScheduledRelease": ("release_schedule", "items", "properties"),
        "ServicePolicies": ("service", "properties", "policies", "properties"),
    }
    keys = {
        "Repository.upstream_refs": ("repository", "properties", "upstream_refs"),
        "Discovery.applied": ("discovery", "properties", "applied"),
        "Discovery.sources": ("typedURLs",),
    }
    # a record's key, which the schema doesn't see, or no record's field
    unchecked = {"Service.url", "Component.url", "Namespace.url", "Namespace.thumbnail_url"}
    source = Path(defs_module.__file__).read_text()
    checked = set(
        re.findall(r'validate_url\(\s*[^,]+,\s*f?"([^"]+)"', source)
    ) - {"ArtifactMetadata.{field_name}"}  # analysis, from labels
    assert len(checked) > 20
    for name in sorted(checked - unchecked):
        owner, field = name.replace("{self.__class__.__name__}", "{shared}").split(".")
        if name in keys:
            node = definitions
            for step in keys[name]:
                node = node[step]
            assert refuses_whitespace(node["propertyNames"]["pattern"]), name
            continue
        assert owner in fields, f"{name}: no schema location for {owner}"
        node = definitions
        for step in fields[owner]:
            node = node[step]
        assert node[field].get("$ref") == "#/definitions/urlString", name


def test_record_equality_compares_extensions() -> None:
    def artifact(**extensions: object) -> Artifact:
        return Artifact(url="pkg:npm/example", **extensions)

    assert artifact() == artifact()
    assert artifact(**{"org.foo.a": 1}) == artifact(**{"org.foo.a": 1})
    assert artifact(**{"org.foo.a": 1}) != artifact(**{"org.foo.a": 2})
    assert artifact(**{"org.foo.a": 1}) != artifact()
    assert artifact() != Artifact(url="pkg:npm/other")


def test_legacy_repository_keys_are_migrated(tmp_path: Path) -> None:
    from ruamel.yaml import YAML

    cloudmap_path = tmp_path / "cloudmap.yaml"
    cloudmap_path.write_text(
        f"""
apiVersion: {API_VERSION}
kind: CloudMap
repositories:
  github.com/org/repo:
    git: github.com/org/repo.git
    path: org/repo
    notable:
      Dockerfile:
        artifact_type: artifact.Dockerfile
        name: app
      ensemble-template.yaml:
        type:
          unfurl.nodes.Blueprint:
"""
    )
    db = CloudMapDB(str(cloudmap_path))
    repo_url = "git://github.com/org/repo.git"
    repo = db.repositories[repo_url]
    assert set(key for _, key in repo.contains) == {"Dockerfile", "ensemble-template.yaml"}
    assert repo.artifact_url("Dockerfile") in db.artifacts
    db.save()
    saved = YAML(typ="safe").load(cloudmap_path.read_text())
    record = saved["repositories"][repo_url]
    assert "git" not in record and "notable" not in record
    assert set(record["contains"]) == {"Dockerfile", "ensemble-template.yaml"}


# a type naming another key for itself, and records their classes refuse
UNLOADABLE_DOCUMENT: Dict[str, Any] = {
    "apiVersion": "unfurl/v1.0.0",
    "kind": "CloudMap",
    "types": {
        "Z@unfurl.cloud/user1/x": {
            "name": "Compute@unfurl.cloud/onecommons/std",
            "kind": "component",
            "source": "https://example.com/submitters",
        },
        "Compute@unfurl.cloud/onecommons/std": {
            "kind": "component",
            "source": "https://example.com/real",
        },
    },
    "artifacts": {
        "https://unfurl.cloud/user1/x": {},
        "git://unfurl.cloud/user1/x.git": {},
    },
    "repositories": {
        "git://unfurl.cloud/user1/bad.git": {"project_url": "a b"},
        "git://unfurl.cloud/user1/good.git": {},
        "git://unfurl.cloud/user1/renamed.git": {"git": "git://github.com/victim/x.git"},
    },
}


def test_a_record_is_its_keys_and_one_python_cant_build_is_skipped(caplog) -> None:
    """A record is keyed by its key whatever its ``name`` says, and one its
    class refuses is skipped, logged, rather than failing the load."""
    import copy

    caplog.set_level(logging.WARNING)
    db = CloudMapDB("", contents=copy.deepcopy(UNLOADABLE_DOCUMENT), validate=False)
    real = db.get_record("types", "Compute@unfurl.cloud/onecommons/std")
    assert real is not None and real.source == "https://example.com/real"
    submitted = db.get_record("types", "Z@unfurl.cloud/user1/x")
    assert submitted is not None and submitted.name == "Z@unfurl.cloud/user1/x"
    assert db.get_record("artifacts", "git://unfurl.cloud/user1/x.git") is not None
    assert db.get_record("artifacts", "https://unfurl.cloud/user1/x") is None
    assert db.get_record("repositories", "git://unfurl.cloud/user1/good.git") is not None
    assert db.get_record("repositories", "git://unfurl.cloud/user1/bad.git") is None
    assert db.get_record("repositories", "git://unfurl.cloud/user1/renamed.git")
    assert db.get_record("repositories", "git://github.com/victim/x.git") is None
    skipped = [r.getMessage() for r in caplog.records if "skipping" in r.getMessage()]
    assert len(skipped) == 2, skipped


def test_a_record_python_cant_build_is_saved_as_it_was(
    tmp_path: Path, open_store: OpenStore
) -> None:
    """A record skipped on load is written back unchanged by a save, so a
    save doesn't delete what it couldn't read, even a section's only one."""
    from ruamel.yaml import YAML

    unbuildable = "https://unfurl.cloud/user1/x"
    good = "git://unfurl.cloud/user1/good.git"
    path = tmp_path / "cloudmap.yaml"
    document = {
        **CloudMapDB.make_empty_cloudmap(),
        "artifacts": {unbuildable: {"metadata": {"title": "unbuildable"}}},
        "repositories": {good: {"path": "user1/good"}},
    }
    # block style, as in test_metadata_extensions_round_trip
    yaml = YAML(typ="safe")
    yaml.default_flow_style = False
    yaml.dump(document, path)
    db = open_store(str(path))
    assert db.get_record("artifacts", unbuildable) is None
    db.get_record("repositories", good).path = "user1/edited"
    assert db.save()
    saved = YAML(typ="safe").load(path.read_text())
    assert saved["artifacts"] == {unbuildable: {"metadata": {"title": "unbuildable"}}}
    assert saved["repositories"][good]["path"] == "user1/edited"
    assert not open_store(str(path)).save()
