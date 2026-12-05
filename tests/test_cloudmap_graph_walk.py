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
