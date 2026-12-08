"""The cloudmap schema: what it checks, metadata keys and extensions."""

import json
from pathlib import Path
import re
from typing import Iterator, Set
import pytest
from unfurl.tosca_plugins.cloudmap_defs import (
    Artifact,
    CloudType,
)
from unfurl.util import API_VERSION
from unfurl.cloudmap import (
    CloudMapDB,
)

from tests.cloudmap_utils import (
    OpenStore,
)


def test_field_pointers_match_rust():
    """Shared with `field_pointers_match_python` in
    rust/git-sync/src/formats/cloudmap.rs."""
    import json
    from unfurl.cloudmap.provenance import field_pointers

    fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "field_pointers.json").read_text()
    )
    assert sorted(field_pointers(fixture["record"])) == fixture["pointers"]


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


_SOURCES = [
    # a discovery.sources entry, and whether the schema accepts it
    (None, True),
    ({"description": "renamed it", "org.example.ticket": "T-1", "type": {"org.example.Tracker": None}}, True),
    ({"applied": [], "type": {"cloudmap.artifacts.CloudMapAnalyzer": {"version": "1.0"}}}, True),
    ({"ticket": "T-1"}, False),
]


@pytest.mark.parametrize("route", ["post", "file"])
@pytest.mark.parametrize("entry, accepted", _SOURCES)
def test_sources_take_plain_entries(
    entry: object, accepted: bool, route: str, tmp_path: Path
) -> None:
    from pydantic import ValidationError
    from unfurl.util import UnfurlSchemaError

    key, record = _MINIMAL_RECORDS["artifacts"]
    metadata = {"discovery": {"sources": {"https://github.com/o/r/pull/12": entry}}}
    records = {"artifacts": {key: dict(record, metadata=metadata)}}
    if accepted:
        _load_records(route, records, tmp_path)
    else:
        with pytest.raises((ValidationError, UnfurlSchemaError), match="ticket"):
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
        "Discovery.sources": ("discovery", "properties", "sources"),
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
