"""Walking a cloudmap's graph."""

from unfurl.cloudmap import (
    CloudMapDB,
)

from tests.cloudmap_utils import (
    EXPECTED_CLOUDMAP_FIXTURE,
)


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


_LOCAL = "git:///home/me/discourse"
_UNFURL_CLOUD = "git://unfurl.cloud/onecommons/blueprints/discourse.git"
_GITLAB = "git://gitlab.com/onecommons/blueprints/discourse.git"


def _upstreams_db(local: dict) -> CloudMapDB:
    """A cloud map holding the repository at ``_LOCAL`` and the one at
    ``_UNFURL_CLOUD``, but not the one at ``_GITLAB``."""
    return CloudMapDB(
        "",
        contents={
            **CloudMapDB.make_empty_cloudmap(),
            "repositories": {
                _LOCAL: {"protocols": ["file"], **local},
                _UNFURL_CLOUD: {"path": "onecommons/blueprints/discourse"},
            },
        },
        validate=False,
    )


_UPSTREAM_REFS = {
    _UNFURL_CLOUD: {"branches": {"main": {"status": "ahead", "ahead": 1}}},
    _GITLAB: {
        "branches": {
            "main": {"status": "diverged", "ahead": 1, "behind": 3},
            "dev": {"status": "behind", "behind": 2},
        },
        "tags": {"v1": {"status": "missing"}, "v2": {"status": "missing"}},
    },
    "git://example.com/matched.git": {},
}


def test_the_graph_shows_each_upstream_with_a_summary() -> None:
    """``upstream_refs`` leads to each upstream, in the cloud map or not,
    each labelled with how the repository's refs compare with its."""
    from rich.console import Console
    from unfurl.reporting import cloudmap_graph_console

    console = Console(record=True, width=200)
    db = _upstreams_db({"upstream_refs": _UPSTREAM_REFS})
    cloudmap_graph_console(db, _LOCAL, console)
    assert console.export_text().splitlines() == [
        f"Repository {_LOCAL}",
        "└── upstream_refs",
        f"    ├── Repository {_UNFURL_CLOUD}   main: ahead 1",
        f"    ├── {_GITLAB} [missing]   main: diverged (ahead 1, behind 3); 1 branch behind; 2 tags missing",
        "    └── git://example.com/matched.git [missing]   up to date",
    ]


def test_a_long_tree_label_wraps_under_its_node() -> None:
    """On a narrow console, as one that isn't a terminal is, a label too long
    for a line goes on under its node instead of being cut off."""
    from unfurl.logs import getConsole
    from unfurl.reporting import cloudmap_graph_console

    console = getConsole(width=60, record=True)
    db = _upstreams_db({"upstream_refs": {_GITLAB: _UPSTREAM_REFS[_GITLAB]}})
    cloudmap_graph_console(db, _LOCAL, console)
    lines = console.export_text().splitlines()
    assert all(len(line) <= 60 for line in lines), lines
    assert lines[:2] == [f"Repository {_LOCAL}", "└── upstream_refs"]
    assert lines[2].startswith("    └── ")
    assert all(line.startswith("        ") for line in lines[3:]), lines
    label = "main: diverged (ahead 1, behind 3); 1 branch behind; 2 tags missing"
    shown = " ".join(line[8:].strip() for line in lines[2:])
    assert shown.replace(" ", "").endswith(label.replace(" ", "")), lines


def test_the_graph_json_carries_each_upstream_s_entry() -> None:
    """The JSON graph gives each upstream reference the summary and the
    whole ``upstream_refs`` entry, an empty one included."""
    from unfurl.reporting import cloudmap_graph_json

    db = _upstreams_db({"upstream_refs": _UPSTREAM_REFS})
    graph = cloudmap_graph_json(db, _LOCAL)
    rels = graph["sections"]["Repositories"][_LOCAL]["rels"]
    assert rels == {
        "upstream_refs": [
            {
                "url": _UNFURL_CLOUD,
                "kind": "Repository",
                "label": "main: ahead 1",
                "refs": _UPSTREAM_REFS[_UNFURL_CLOUD],
            },
            {
                "url": _GITLAB,
                "missing": True,
                "label": "main: diverged (ahead 1, behind 3); 1 branch behind; 2 tags missing",
                "refs": _UPSTREAM_REFS[_GITLAB],
            },
            {
                "url": "git://example.com/matched.git",
                "missing": True,
                "label": "up to date",
                "refs": {},
            },
        ]
    }


def test_an_upstream_already_reached_keeps_its_label() -> None:
    """An upstream that is also the repository's ``fork_of`` is reached
    there first; under ``upstream_refs`` it's seen, with its label."""
    from unfurl.reporting import cloudmap_graph_json

    refs = {_UNFURL_CLOUD: _UPSTREAM_REFS[_UNFURL_CLOUD]}
    db = _upstreams_db({"fork_of": _UNFURL_CLOUD, "upstream_refs": refs})
    rels = cloudmap_graph_json(db, _LOCAL)["sections"]["Repositories"][_LOCAL]["rels"]
    assert rels["fork_of"] == [{"url": _UNFURL_CLOUD, "kind": "Repository"}]
    assert rels["upstream_refs"] == [
        {
            "url": _UNFURL_CLOUD,
            "kind": "Repository",
            "label": "main: ahead 1",
            "refs": refs[_UNFURL_CLOUD],
        }
    ]


def test_a_rels_walk_follows_upstream_refs() -> None:
    """``rels`` can name ``upstream_refs``, which reaches the upstreams in
    the cloud map; other relationships don't."""
    from unfurl.reporting import EDGE_LABELS, CollectVisitor, walk_cloudmap_graph_from
    from unfurl.server.cloudmap import _parse_rels

    assert _parse_rels("upstream_refs,fork_of") == [("upstream_refs",), ("fork_of",)]
    db = _upstreams_db({"upstream_refs": _UPSTREAM_REFS})
    root = ("repositories", _LOCAL)
    for rels, reached in [
        (["upstream_refs"], [_UNFURL_CLOUD]),
        (["fork_of"], []),
        (None, [_UNFURL_CLOUD]),
    ]:
        visitor = CollectVisitor({root}, limit=10)
        walk_cloudmap_graph_from(db, visitor, [root], rels)
        assert list(visitor.result.get("repositories", {})) == reached, rels
    assert "upstream_refs" in EDGE_LABELS


def test_an_upstream_summary_gives_the_default_branch_and_counts_the_rest() -> None:
    """The default branch's status in full; every other ref counted by
    status, branches then tags, in the schema's status order."""
    from unfurl.tosca_plugins.cloudmap_defs import UpstreamRefs

    def summary(refs: dict, default_branch: str = "main") -> str:
        return UpstreamRefs.fromdict(refs).summary(default_branch)

    def state(status: str) -> dict:
        return {"status": status}

    assert summary({}) == "up to date"
    assert summary({"branches": {"main": {"status": "behind", "behind": 2}}}) == "main: behind 2"
    assert (
        summary({"branches": {"main": {"status": "diverged", "ahead": 1, "behind": 3}}})
        == "main: diverged (ahead 1, behind 3)"
    )
    assert summary({"branches": {"main": state("diverged")}}) == "main: diverged"
    assert summary({"branches": {"main": state("missing")}}) == "main: missing"
    many = {
        "branches": {
            "main": {"status": "diverged", "ahead": 1, "behind": 3},
            "b": state("ahead"),
            "a": state("ahead"),
            "c": state("diverged"),
            "d": state("identical"),
        },
        "tags": {
            **{f"v{i}": state("missing") for i in range(1, 6)},
            "v6": state("unknown"),
        },
    }
    assert summary(many) == (
        "main: diverged (ahead 1, behind 3); 2 branches ahead; 1 branch diverged; "
        "5 tags missing; 1 tag unknown"
    )
    assert (
        summary({"branches": {"dev": state("unrelated"), "main": state("identical")}})
        == "1 branch unrelated"
    )
    assert summary({"branches": {"main": state("differs")}}, "trunk") == "1 branch differs"


def test_the_graph_uses_the_repository_s_default_branch() -> None:
    """A repository's ``default_branch`` is the branch its labels give in
    full; without one, ``main`` is."""
    from unfurl.reporting import cloudmap_graph_json

    branches = {
        "trunk": {"status": "ahead", "ahead": 2},
        "main": {"status": "behind", "behind": 4},
    }
    refs = {_GITLAB: {"branches": branches}}
    for local, label in [
        ({"default_branch": "trunk"}, "trunk: ahead 2; 1 branch behind"),
        ({}, "main: behind 4; 1 branch ahead"),
    ]:
        db = _upstreams_db({**local, "upstream_refs": refs})
        node = cloudmap_graph_json(db, _LOCAL)["sections"]["Repositories"][_LOCAL]
        assert [ref["label"] for ref in node["rels"]["upstream_refs"]] == [label]
