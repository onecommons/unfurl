"""Cloudmap records: their model, claims, discovery and applied ownership, and loading them."""

import logging
import os
from pathlib import Path
from typing import Dict, List
import pytest
import yaml
from unfurl.tosca_plugins.cloudmap_defs import (
    Artifact,
    ArtifactMetadata,
    CloudMapRecord,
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
    applied_pointer,
)
from unfurl.util import API_VERSION
from tests.utils import second_write_applied
from unfurl.cloudmap.provenance import (
    AnalyzerRef,
    ProvenanceTrackingContext,
    _applied,
    discovery_sources,
)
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


def test_an_empty_discovery_loads_unmarked(memory_store: MemoryStore) -> None:
    """A record with an empty ``discovery:`` loads, and ``--gc`` takes it as
    unmarked: only the marked type it uses, which nothing owns, goes."""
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
    assert [record.key for record in find_garbage(db)] == ["x.Type"]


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
          git://github.com/onecommons/unfurl.git#:unfurl/cloudmap/oci.py#OCIArtifactAnalyzer:
            applied:
            - metadata/title
            - metadata/homepage_url: https://old.example
            last_changed: "2023-09-24T15:30:00Z"
          git://example.com/analyzers.git#:a.py#A:
            applied: []
            type:
              cloudmap.artifacts.CloudMapAnalyzer:
                version: "1"
            scopes:
              cloudmap.analyzers.ContainerImage:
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
          git://example.com/analyzers.git#:a.py#A:
            applied:
            - metadata/title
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


A = AnalyzerRef("git://e.com/a.git#:a.py#A")
B = AnalyzerRef("git://e.com/b.git#:b.py#B")

# entries with no `applied`, which analysis leaves alone
PLAIN_SOURCES: Dict[str, object] = {
    "https://github.com/o/r/pull/12": {
        "last_changed": "2025-01-01T00:00:00Z",
        "description": "renamed the title",
        "type": {"org.example.Tracker": None},
        "org.example.ticket": "T-1",
    },
    "https://api.example.com/x": None,
}


def _analyze(context, ref: AnalyzerRef, record: CloudMapRecord, source: str = "stub:s"):
    """Write ``record`` as ``ref``'s analysis of ``source``."""
    with context._tracking_provenance(source, new_analysis=True):
        with context._tracking_analyzer(ref):
            context.add_record(record)


def _pointers(record: CloudMapRecord, ref: AnalyzerRef) -> List[str]:
    """The keys ``ref``'s analysis of ``record`` applied."""
    return [applied_pointer(i) for i in _applied(record.asdict()).get(ref.key, [])]


class TestAppliedOwnership:
    """An analyzer only overwrites the fields its analysis wrote last time
    (its ``sources`` entry's ``applied``); any other write takes over the
    fields it changes."""

    @pytest.fixture(autouse=True)
    def _memory_store(self, memory_store: MemoryStore) -> None:
        self.memory_store = memory_store

    KEY = "git://example.com/repo.git#:a.yaml"

    def _context(self, db=None):
        return ProvenanceTrackingContext(db if db is not None else self.memory_store({}))

    def _analyze(self, context, ref=A, source=KEY, **metadata):
        _analyze(context, ref, Artifact(url=self.KEY, metadata=ArtifactMetadata(**metadata)), source)
        return context.get_artifact(self.KEY)

    def _untracked(self, **metadata):
        db = self.memory_store({})
        db.add_record(Artifact(url=self.KEY, metadata=ArtifactMetadata(**metadata)))
        return self._context(db)

    def test_a_manual_change_survives_reanalysis(self):
        context = self._context()
        record = self._analyze(context, title="T", description="analyzed")
        assert _pointers(record, A) == ["metadata/description", "metadata/title"]
        record.metadata.description = "edited"
        context.add_record(record)
        assert _pointers(record, A) == ["metadata/title"]

        record = self._analyze(context, title="T2", description="reanalyzed")
        assert record.metadata.description == "edited"
        assert record.metadata.title == "T2"
        assert _pointers(record, A) == ["metadata/title"]

    def test_taking_over_every_field_isnt_forgotten(self):
        # a record left with no fields analysis owns isn't one analysis has
        # never tracked, which the analysis of its own url owns entirely
        context = self._context()
        record = self._analyze(context, title="analyzed")
        record.metadata.title = "edited"
        context.add_record(record)
        assert _applied(record.asdict()) == {A.key: []}
        for _ in range(2):
            record = self._analyze(context, title="reanalyzed")
            assert record.metadata.title == "edited"
        assert _applied(record.asdict()) == {A.key: []}

    def test_an_entry_that_applies_nothing_isnt_recorded(self):
        # nor does the analyzer own every field of the untracked record next
        # time: the url analysed doesn't name it
        context = self._untracked(title="T")
        other = "https://api.example.com/a"
        for title in ("T", "T2"):
            record = self._analyze(context, source=other, title=title)
            assert record.metadata.title == "T"
            assert _applied(record.asdict()) == {}

    def test_an_extension_survives_reanalysis(self):
        context = self._context()
        record = self._analyze(context, title="analyzed")
        record.extensions["org.example.notes"] = {"by": "hand"}
        context.add_record(record)
        record = self._analyze(context, title="reanalyzed")
        assert record.metadata.title == "reanalyzed"
        assert record.extensions == {"org.example.notes": {"by": "hand"}}

    def test_a_manual_change_to_a_nested_key_is_kept(self):
        context = self._context()
        record = self._analyze_type(context, version="1.0", status="present")
        assert _pointers(record, A) == [
            "type/unfurl.nodes.App/status",
            "type/unfurl.nodes.App/version",
        ]
        record.type = TypeRefs(
            {"unfurl.nodes.App": TypeRefConstraint(version="1.0", status="failed")}
        )
        context.add_record(record)
        assert _pointers(record, A) == ["type/unfurl.nodes.App/version"]
        record = self._analyze_type(context, version="2.0", status="present")
        constraint = record.type.types["unfurl.nodes.App"]
        assert (constraint["version"], constraint["status"]) == ("2.0", "failed")

    def _analyze_type(self, context, **constraint):
        record = Artifact(
            url=self.KEY,
            type=TypeRefs({"unfurl.nodes.App": TypeRefConstraint(**constraint)}),
        )
        _analyze(context, A, record, self.KEY)
        return context.get_artifact(self.KEY)

    def test_unapplied_keys_change_only_at_their_default(self):
        from unfurl.cloudmap.provenance import _default_leaves, _merge_owned

        previous = {
            "metadata": {
                "title": "",  # the default, so analysis can set it
                "description": "someone's",
                "discovery": {"sources": {B.key: {"applied": []}}},
            },
            # an entry of a map is never a default, even with no constraint
            "type": {"unfurl.nodes.App": None},
        }
        incoming = {
            "metadata": {"title": "T", "description": "analyzed"},
            "type": {"unfurl.nodes.App": {"version": "1.0"}},
        }
        merged, others, applied, _ = _merge_owned(
            previous, incoming, A, _default_leaves(Artifact), False
        )
        assert merged == {
            "metadata": {"title": "T", "description": "someone's"},
            "type": {"unfurl.nodes.App": None},
        }
        # the title had its default
        assert applied == [{"metadata/title": ""}]
        assert others == {B.key: {"applied": []}}

    def test_untracked_records(self):
        # a record no analysis has tracked is the analysis's of its own url,
        # with what it had...
        context = self._untracked(title="untracked")
        record = self._analyze(context, title="reanalyzed")
        assert record.metadata.title == "reanalyzed"
        assert _applied(record.asdict()) == {A.key: [{"metadata/title": "untracked"}]}
        # ...but not another url's
        context = self._untracked(title="untracked")
        record = self._analyze(context, source="https://api.example.com/a", title="new")
        assert record.metadata.title == "untracked"

    def test_a_field_no_longer_produced_is_removed(self):
        context = self._context()
        self._analyze(context, title="T", description="analyzed")
        record = self._analyze(context, title="T")
        assert record.metadata.title == "T"
        assert not record.metadata.description

    def test_analyzers_keep_to_their_own_fields(self):
        context = self._context()
        self._analyze(context, title="T")
        record = self._analyze(context, B, title="other", description="D")
        # the title was A's, so B leaves it
        assert (record.metadata.title, record.metadata.description) == ("T", "D")
        assert _pointers(record, B) == ["metadata/description"]
        record = self._analyze(context, title="T2")
        assert (record.metadata.title, record.metadata.description) == ("T2", "D")
        assert _pointers(record, A) == ["metadata/title"]

    def test_changes_made_in_place_are_seen(self):
        db = self.memory_store({})
        db.add_record(
            Repository(
                url="git://example.com/repo.git",
                path="repo",
                metadata=RepositoryMetadata(
                    discovery=Discovery(sources={B.key: {"applied": ["path"]}})
                ),
            )
        )
        context = self._context(db)
        stored = context.get_repository("git://example.com/repo.git")
        assert stored is not None
        # modified as read, before being added back
        stored.contains = TypeRefs.urls_fromdict({"a.yaml": None}, keys_are_urls=True)
        _analyze(context, A, stored)
        assert _pointers(stored, A) == ["contains/a.yaml"]
        assert _pointers(stored, B) == ["path"]

    def test_updating_the_stored_record_takes_the_fields_it_changes(self):
        context = self._context()
        self._analyze(context, B, title="B's", description="D")
        with context._tracking_provenance(self.KEY, new_analysis=True):
            with context._tracking_analyzer(A):
                # retrieved and updated rather than produced anew
                stored = context.get_artifact(self.KEY)
                assert stored
                stored.metadata.title = "T"
                stored.metadata.description = ""
                context.add_record(stored)
        record = context.get_artifact(self.KEY)
        assert (record.metadata.title, record.metadata.description) == ("T", "")
        # with what the record had before B, which added both
        assert _applied(record.asdict()) == {
            A.key: ["metadata/description", "metadata/title"]
        }

    def test_updating_an_untracked_record_keeps_its_fields(self):
        # the untracked record was the analysis's, so the fields it leaves as
        # they were stay its own
        context = self._untracked(title="T", description="D")
        with context._tracking_provenance(self.KEY, new_analysis=True):
            with context._tracking_analyzer(A):
                stored = context.get_artifact(self.KEY)
                assert stored
                stored.metadata.title = "T2"
                context.add_record(stored)
        assert _applied(stored.asdict())[A.key] == [
            {"metadata/description": "D"},
            {"metadata/title": "T"},
        ]


class TestRetraction:
    """An analysis undoes what the analyses it replaces applied and it
    doesn't: a key they added is removed, one they replaced or deleted gets
    its old value back."""

    KEY = "pkg:generic/x"

    @pytest.fixture(autouse=True)
    def _memory_store(self, memory_store: MemoryStore) -> None:
        self.memory_store = memory_store

    def _context(self, record: Dict[str, object]) -> ProvenanceTrackingContext:
        db = self.memory_store(
            {**CloudMapDB.make_empty_cloudmap(), "artifacts": {self.KEY: record}}
        )
        return ProvenanceTrackingContext(db)

    def _record(self, context: ProvenanceTrackingContext) -> Artifact:
        record = context.get_artifact(self.KEY)
        assert record
        return record

    def test_an_analysis_undoes_what_its_last_one_applied(self):
        context = self._context(
            {
                # A added the description, replaced the title, deleted the
                # homepage url and the type x.T, which had no constraint
                "type": {"y.T": None},
                "metadata": {
                    "title": "new",
                    "description": "added",
                    "discovery": {
                        "sources": {
                            A.key: {
                                "applied": [
                                    "metadata/description",
                                    {"metadata/homepage_url": "https://old.example"},
                                    {"metadata/title": "orig"},
                                    {"type/x.T": None},
                                ]
                            }
                        }
                    },
                },
            }
        )
        _analyze(context, A, Artifact(url=self.KEY, metadata=ArtifactMetadata(version="2")))
        record = self._record(context)
        assert record.metadata.title == "orig"
        assert record.metadata.description == ""
        assert record.metadata.homepage_url == "https://old.example"
        assert record.type == TypeRefs({"x.T": None, "y.T": None})
        assert _applied(record.asdict()) == {A.key: ["metadata/version"]}

    def test_a_key_a_person_changed_since_is_left_alone(self):
        applied = ["metadata/description", {"metadata/title": "orig"}]
        context = self._context(
            {
                "metadata": {
                    "title": "new",
                    "description": "added",
                    "homepage_url": "https://a.example",
                    "discovery": {
                        "sources": {
                            A.key: {"applied": [*applied, "metadata/homepage_url"]}
                        }
                    },
                }
            }
        )
        record = self._record(context)
        record.metadata.title = "a person's"
        record.metadata.homepage_url = ""  # deleted: not restored either
        context.add_record(record)
        assert _applied(self._record(context).asdict()) == {A.key: ["metadata/description"]}
        _analyze(context, A, Artifact(url=self.KEY))
        record = self._record(context)
        assert (record.metadata.title, record.metadata.homepage_url) == ("a person's", "")
        assert record.metadata.description == ""

    def test_the_same_analyzer_s_newer_run_replaces_its_analysis(self):
        older = AnalyzerRef(A.url, (EntitySchema.CloudMapAnalyzer, "1"))
        newer = AnalyzerRef(A.url, (EntitySchema.CloudMapAnalyzer, "2"))
        context = self._context({})
        _analyze(context, older, Artifact(url=self.KEY, metadata=ArtifactMetadata(title="1")))
        assert _applied(self._record(context).asdict()) == {A.key: ["metadata/title"]}
        _analyze(
            context, newer, Artifact(url=self.KEY, metadata=ArtifactMetadata(description="2"))
        )
        record = self._record(context)
        assert (record.metadata.title, record.metadata.description) == ("", "2")
        sources = record.asdict()["metadata"]["discovery"]["sources"]
        assert list(sources) == [A.key]
        assert sources[A.key]["applied"] == ["metadata/description"]
        assert sources[A.key]["type"] == {EntitySchema.CloudMapAnalyzer: {"version": "2"}}

    def test_an_analysis_records_its_analyzer_s_type(self):
        """The type an analyzer declares, with its version, or the default
        type with none."""
        custom = AnalyzerRef(A.url, ("example.analyzers.Custom", "2.1"))
        context = self._context({})
        _analyze(context, custom, Artifact(url=self.KEY, metadata=ArtifactMetadata(title="A")))
        _analyze(context, B, Artifact(url=self.KEY, metadata=ArtifactMetadata(vendor="B")))
        sources = self._sources(context)
        assert sources[A.key]["type"] == {"example.analyzers.Custom": {"version": "2.1"}}
        assert sources[B.key]["type"] == {EntitySchema.CloudMapAnalyzer: None}

    def test_an_analysis_records_its_type_only_when_it_changes_the_record(self):
        """A newer analyzer's analysis that changes nothing keeps the type
        and ``last_changed`` the record has; one that changes it records its
        own."""
        context = self._context({})
        title = ArtifactMetadata(title="A")
        _analyze(context, AnalyzerRef(A.url, (EntitySchema.CloudMapAnalyzer, "1")), Artifact(url=self.KEY, metadata=title))
        first = self._sources(context)[A.key]
        assert first["type"] == {EntitySchema.CloudMapAnalyzer: {"version": "1"}}

        newer = AnalyzerRef(A.url, (EntitySchema.CloudMapAnalyzer, "2"))
        _analyze(context, newer, Artifact(url=self.KEY, metadata=ArtifactMetadata(title="A")))
        assert self._sources(context)[A.key] == first

        _analyze(context, newer, Artifact(url=self.KEY, metadata=ArtifactMetadata(title="A2")))
        assert self._sources(context)[A.key]["type"] == {
            EntitySchema.CloudMapAnalyzer: {"version": "2"}
        }

    def test_a_write_that_changes_nothing_keeps_the_type_within_an_analysis(self):
        """In one analysis, a newer analyzer that writes what the record
        already says after another changed it, or that changes the record
        and changes it back, keeps the type the record had."""
        old = AnalyzerRef(A.url, (EntitySchema.CloudMapAnalyzer, "1"))
        newer = AnalyzerRef(A.url, (EntitySchema.CloudMapAnalyzer, "2"))
        context = self._context({})
        _analyze(context, old, Artifact(url=self.KEY, metadata=ArtifactMetadata(title="A")))
        first = self._sources(context)[A.key]

        def write(ref: AnalyzerRef, **metadata: str) -> None:
            with context._tracking_analyzer(ref):
                context.add_record(Artifact(url=self.KEY, metadata=ArtifactMetadata(**metadata)))

        with context._tracking_provenance("stub:s", new_analysis=True):
            write(B, vendor="B")
            write(newer, title="A")
        assert self._sources(context)[A.key] == first

        with context._tracking_provenance("stub:s", new_analysis=True):
            write(newer, title="A2")
            write(newer, title="A")
        assert self._sources(context)[A.key] == first

    def test_a_replaced_analysis_loses_its_type(self):
        """An analysis that replaces another analyzer's removes its ``type``
        with the rest of what it applied, keeping what a person wrote."""
        note = {"description": "a person's note"}
        context = self._context(
            {
                "metadata": {
                    "title": "A's",
                    "discovery": {
                        "sources": {
                            A.key: {
                                **note,
                                "applied": ["metadata/title"],
                                "type": {EntitySchema.CloudMapAnalyzer: {"version": "1"}},
                                "scopes": {"s.Scope": None},
                            }
                        }
                    },
                }
            }
        )
        sharing = AnalyzerRef(B.url, scopes=("s.Scope",))
        _analyze(context, sharing, Artifact(url=self.KEY, metadata=ArtifactMetadata(vendor="B")))
        sources = self._sources(context)
        assert sources[A.key] == note
        assert sources[B.key]["type"] == {EntitySchema.CloudMapAnalyzer: None}

    def test_a_shared_scope_replaces_another_analyzer_s_analysis(self):
        scoped = AnalyzerRef(A.url, scopes=("s.Scope",))
        sharing = AnalyzerRef(B.url, scopes=("s.Scope",))
        elsewhere = AnalyzerRef("git://e.com/c.git#:c.py#C", scopes=("t.Scope",))
        idle = AnalyzerRef("git://e.com/d.git#:d.py#D")
        context = self._context({})
        _analyze(context, scoped, Artifact(url=self.KEY, metadata=ArtifactMetadata(title="A")))
        _analyze(
            context,
            elsewhere,
            Artifact(url=self.KEY, metadata=ArtifactMetadata(description="C")),
        )
        _analyze(
            context, idle, Artifact(url=self.KEY, metadata=ArtifactMetadata(vendor="D"))
        )
        _analyze(
            context,
            sharing,
            Artifact(url=self.KEY, metadata=ArtifactMetadata(version="B")),
        )
        record = self._record(context)
        # A's title is undone; C's scope differs and D didn't run
        assert record.metadata.title == ""
        assert (record.metadata.description, record.metadata.vendor) == ("C", "D")
        sources = record.asdict()["metadata"]["discovery"]["sources"]
        assert set(sources) == {sharing.key, elsewhere.key, idle.key}
        assert sources[sharing.key] == {
            "applied": ["metadata/version"],
            "last_changed": sources[sharing.key]["last_changed"],
            "type": {EntitySchema.CloudMapAnalyzer: None},
            "scopes": {"s.Scope": None},
        }

    def _shared(self) -> ProvenanceTrackingContext:
        """B writes the title A applied, as it is, and a description of its own."""
        context = self._context(
            {
                "metadata": {
                    "title": "A's",
                    "discovery": {"sources": {A.key: {"applied": [{"metadata/title": "orig"}]}}},
                }
            }
        )
        _analyze(
            context,
            B,
            Artifact(url=self.KEY, metadata=ArtifactMetadata(title="A's", description="B")),
        )
        assert _applied(self._record(context).asdict()) == {
            A.key: [{"metadata/title": "orig"}],
            B.key: ["metadata/description", {"metadata/title": "orig"}],
        }
        return context

    def test_a_shared_key_is_undone_only_when_no_analysis_applies_it(self):
        context = self._shared()
        # A no longer writes it, but B still applies it
        _analyze(context, A, Artifact(url=self.KEY))
        record = self._record(context)
        assert record.metadata.title == "A's"
        assert _applied(record.asdict()) == {
            B.key: ["metadata/description", {"metadata/title": "orig"}]
        }
        # nor does B: back to what the record had before either
        _analyze(
            context, B, Artifact(url=self.KEY, metadata=ArtifactMetadata(description="B"))
        )
        record = self._record(context)
        assert record.metadata.title == "orig"
        assert _applied(record.asdict()) == {B.key: ["metadata/description"]}

    def test_an_analysis_that_changes_a_shared_key_takes_it_over(self):
        context = self._shared()
        _analyze(context, A, Artifact(url=self.KEY, metadata=ArtifactMetadata(title="A2")))
        assert _applied(self._record(context).asdict()) == {
            A.key: [{"metadata/title": "orig"}],
            B.key: ["metadata/description"],
        }
        # undoing A goes back to what the record had before either
        _analyze(context, A, Artifact(url=self.KEY))
        assert self._record(context).metadata.title == "orig"

    def test_a_person_s_change_to_a_shared_key_leaves_every_analysis(self):
        context = self._shared()
        record = self._record(context)
        record.metadata.title = "a person's"
        context.add_record(record)
        assert _applied(self._record(context).asdict()) == {
            A.key: [],
            B.key: ["metadata/description"],
        }

    def test_a_take_over_carries_what_the_record_had_before(self):
        context = self._context(
            {
                "metadata": {
                    "title": "A's",
                    "discovery": {"sources": {A.key: {"applied": [{"metadata/title": "orig"}]}}},
                }
            }
        )
        with context._tracking_provenance("stub:s", new_analysis=True):
            with context._tracking_analyzer(B):
                stored = context.get_artifact(self.KEY)
                assert stored
                stored.metadata.title = "B's"
                context.add_record(stored)
        assert _applied(self._record(context).asdict()) == {
            B.key: [{"metadata/title": "orig"}]
        }
        # undoing B restores what was there before any analysis
        _analyze(context, B, Artifact(url=self.KEY))
        assert self._record(context).metadata.title == "orig"

    def _with_plain_sources(self) -> ProvenanceTrackingContext:
        """A applied the title, beside :data:`PLAIN_SOURCES`."""
        return self._context(
            {
                "metadata": {
                    "title": "A's",
                    "discovery": {
                        "sources": {
                            **PLAIN_SOURCES,
                            A.key: {"applied": [{"metadata/title": "orig"}]},
                        }
                    },
                }
            }
        )

    def _sources(self, context: ProvenanceTrackingContext) -> Dict[str, object]:
        return self._record(context).asdict()["metadata"]["discovery"]["sources"]

    def _plain(self, context: ProvenanceTrackingContext) -> Dict[str, object]:
        sources = self._sources(context)
        return {k: v for k, v in sources.items() if k in PLAIN_SOURCES}

    def test_a_retraction_leaves_plain_sources(self):
        context = self._with_plain_sources()
        _analyze(context, A, Artifact(url=self.KEY))
        assert self._record(context).metadata.title == "orig"
        assert self._sources(context) == PLAIN_SOURCES

    def test_an_unchanged_analysis_leaves_plain_sources(self):
        context = self._with_plain_sources()
        _analyze(context, A, Artifact(url=self.KEY, metadata=ArtifactMetadata(title="A's")))
        assert set(self._sources(context)) == {*PLAIN_SOURCES, A.key}
        assert self._plain(context) == PLAIN_SOURCES

    def test_a_take_over_leaves_plain_sources(self):
        context = self._with_plain_sources()
        with context._tracking_provenance("stub:s", new_analysis=True):
            with context._tracking_analyzer(B):
                stored = context.get_artifact(self.KEY)
                assert stored
                stored.metadata.title = "B's"
                context.add_record(stored)
        assert _applied(self._record(context).asdict()) == {
            B.key: [{"metadata/title": "orig"}]
        }
        assert set(self._sources(context)) == {*PLAIN_SOURCES, B.key}
        assert self._plain(context) == PLAIN_SOURCES

    def test_a_person_s_write_leaves_plain_sources(self):
        context = self._with_plain_sources()
        record = self._record(context)
        record.metadata.title = "a person's"
        context.add_record(record)
        assert self._sources(context) == {**PLAIN_SOURCES, A.key: {"applied": []}}

    def test_an_analysis_merges_into_its_analyzer_s_entry(self):
        note = {"description": "a person's note", "org.example.ticket": "T-1"}
        context = self._context({"metadata": {"discovery": {"sources": {A.key: note}}}})
        _analyze(context, A, Artifact(url=self.KEY, metadata=ArtifactMetadata(title="T")))
        entry = self._sources(context)[A.key]
        assert entry == {
            **note,
            "applied": ["metadata/title"],
            "last_changed": entry["last_changed"],
            "type": {EntitySchema.CloudMapAnalyzer: None},
        }
        # retracting the title leaves what a person wrote there
        _analyze(context, A, Artifact(url=self.KEY))
        assert self._record(context).metadata.title == ""
        assert self._sources(context) == {A.key: note}

    def test_a_retracted_entry_with_only_analysis_fields_is_removed(self):
        context = self._context(
            {
                "metadata": {
                    "title": "A's",
                    "discovery": {
                        "sources": {
                            A.key: {
                                "applied": ["metadata/title"],
                                "last_changed": "2026-01-01T00:00:00Z",
                                "type": {EntitySchema.CloudMapAnalyzer: {"version": "1"}},
                                "scopes": {"s.Scope": None},
                            },
                            "https://api.example.com/x": None,
                        }
                    },
                }
            }
        )
        _analyze(context, A, Artifact(url=self.KEY))
        assert self._sources(context) == {"https://api.example.com/x": None}

    def test_a_hand_edited_applied_is_honoured(self):
        pr = "https://github.com/o/r/pull/12"
        context = self._context(
            {
                "metadata": {
                    "title": "a person's",
                    "discovery": {
                        "sources": {
                            pr: {"applied": ["metadata/title"], "description": "set the title"}
                        }
                    },
                }
            }
        )
        # the title is the PR entry's, so another analysis leaves it
        _analyze(
            context, B, Artifact(url=self.KEY, metadata=ArtifactMetadata(title="B's"))
        )
        assert self._record(context).metadata.title == "a person's"
        assert _applied(self._record(context).asdict()) == {pr: ["metadata/title"]}
        # a write outside analysis takes it from the entry, keeping the rest
        record = self._record(context)
        record.metadata.title = "edited"
        context.add_record(record)
        assert self._sources(context)[pr] == {"description": "set the title", "applied": []}

    def test_an_entry_another_analysis_takes_everything_from_keeps_the_rest(self):
        pr = "https://github.com/o/r/pull/12"
        context = self._context(
            {
                "metadata": {
                    "title": "a person's",
                    "discovery": {
                        "sources": {
                            pr: {"applied": ["metadata/title"], "description": "set the title"}
                        }
                    },
                }
            }
        )
        with context._tracking_provenance("stub:s", new_analysis=True):
            with context._tracking_analyzer(B):
                stored = context.get_artifact(self.KEY)
                assert stored
                stored.metadata.title = "B's"
                context.add_record(stored)
        sources = self._sources(context)
        assert sources[pr] == {"description": "set the title"}
        assert sources[B.key]["applied"] == ["metadata/title"]

    def test_a_new_record_keeps_its_plain_sources(self):
        context = self._context({})
        record = Artifact(
            url="pkg:generic/new",
            metadata=ArtifactMetadata(
                title="T", discovery=Discovery(sources=dict(PLAIN_SOURCES))
            ),
        )
        _analyze(context, A, record)
        stored = context.get_artifact("pkg:generic/new")
        assert stored
        sources = stored.asdict()["metadata"]["discovery"]["sources"]
        assert {k: v for k, v in sources.items() if k in PLAIN_SOURCES} == PLAIN_SOURCES
        assert sources[A.key]["applied"] == ["metadata/title"]


def test_analyses_round_trip(memory_store: MemoryStore) -> None:
    """Each analysis, keyed by its analyzer, loads and saves with its
    ``applied``, bare and with the old values, ``last_changed``, ``type``
    and ``scopes``; an entry without ``applied`` with what it has, or nothing."""
    sources = {
        A.key: {
            "applied": ["metadata/title", {"metadata/description": "old"}, {"type/x.T": None}],
            "last_changed": "2026-01-01T00:00:00Z",
            "type": {EntitySchema.CloudMapAnalyzer: {"version": "1"}},
            "scopes": {"s.Scope": None},
        },
        # a person took over everything B applied
        B.key: {"applied": []},
        **PLAIN_SOURCES,
    }
    discovery = {"last_changed": "2026-01-01T00:00:00Z", "sources": sources, "dependent": True}
    db = memory_store(
        {
            **CloudMapDB.make_empty_cloudmap(),
            "artifacts": {
                "pkg:generic/x": {
                    "metadata": {"title": "T", "discovery": discovery}
                }
            },
        },
        validate=True,
    )
    x = db.get_artifact("pkg:generic/x")
    assert x and x.metadata.discovery
    assert discovery_sources(x) == list(sources)
    assert x.metadata.discovery.asdict()["sources"] == sources
    assert x.asdict()["metadata"]["discovery"]["sources"] == sources
    assert list(x.asdict()["metadata"]["discovery"]) == list(discovery)


def test_an_old_shape_record_loads_without_its_provenance(
    tmp_path: Path, open_store: OpenStore
) -> None:
    """A cloud map written before ``sources`` was keyed by analyzer loads
    with its analyzer claims, top-level ``applied`` and analyzer ``version``
    dropped, keeping its plain URLs and any analysis beside them."""
    claim = {
        EntitySchema.CloudMapAnalyzer: {
            "instantiated_by": {"git://github.com/onecommons/unfurl.git#v1:a.py#A": None}
        },
        "metadata": {"last_changed": "2026-01-01T00:00:00Z"},
    }
    doc = {
        **CloudMapDB.make_empty_cloudmap(),
        "artifacts": {
            "git://h/r.git#:a.yml": {
                "type": {"x": None},
                "metadata": {
                    "discovery": {
                        "sources": {
                            "git://h/r.git": claim,
                            "https://api.example.com/x": None,
                            A.key: {"applied": ["type/x"], "version": "1"},
                        },
                        "applied": {"git://h/r.git": ["type/x"]},
                        "dependent": True,
                    }
                },
            }
        },
    }
    path = tmp_path / "cloudmap.yaml"
    path.write_text(yaml.safe_dump(doc))
    db = open_store(str(path))
    record = db.get_record("artifacts", "git://h/r.git#:a.yml")
    assert record is not None
    kept = {"https://api.example.com/x": None, A.key: {"applied": ["type/x"]}}
    assert record.asdict()["metadata"]["discovery"] == {
        "sources": kept,
        "dependent": "owners",
    }
    # as a record built from another store's JSON, such as the proxy's, does
    built = Artifact(
        url="pkg:generic/x",
        metadata=doc["artifacts"]["git://h/r.git#:a.yml"]["metadata"],
    )
    assert built.asdict()["metadata"]["discovery"] == {"sources": kept, "dependent": "owners"}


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
