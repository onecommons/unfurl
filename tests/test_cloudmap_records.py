"""Cloudmap records: their model, claims, discovery and applied ownership, and loading them."""

import logging
import os
from pathlib import Path
from typing import Dict
import pytest
from unfurl.tosca_plugins.cloudmap_defs import (
    Artifact,
    ArtifactMetadata,
    CloudType,
    CommonMetadata,
    Component,
    Discovery,
    EntitySchema,
    Instantiation,
    Repository,
    RepositoryMetadata,
    TypeRefs,
    TypeRefConstraint,
    Service,
    UpstreamRef,
)
from unfurl.util import API_VERSION
from unfurl.cloudmap.gitsync_db import GitSyncCloudMapDB
from unfurl.logs import getLogger
from tests.utils import second_write_applied
from unfurl.cloudmap.provenance import ProvenanceTrackingContext
from unfurl.cloudmap import (
    CloudMap,
    CloudMapDB,
)

from tests.cloudmap_utils import (
    OpenStore,
    MemoryStore,
    UNLOADABLE_DOCUMENT,
)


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
