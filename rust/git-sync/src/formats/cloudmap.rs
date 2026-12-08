// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! CloudMap [`DataFormat`] implementation.
//!
//! Recognises documents with `kind: CloudMap` and extracts records
//! under the path-prefix sections (`services`, `repositories`,
//! `artifacts`, `components`, `instantiations`, `types`).
//!
//! The helpers port logic from the Python codebase:
//!
//! - [`CloudMapFormat::is_format`] matches `unfurl/cloudmap.py:518`
//!   (`kind == "CloudMap"`).
//! - [`CloudMapFormat::path_prefixes`] matches `unfurl/cloudmap.py:533–565`.
//! - [`CloudMapFormat::find_alias`] ports `VersionedRecord._load_versions`
//!   (`unfurl/tosca_plugins/cloudmap_defs.py:416–441`) plus
//!   `join_resource_url` (`unfurl/tosca_plugins/cloudmap_defs.py:64–92`).
//! - [`CloudMapFormat::graph_entries`] ports `CloudMapGraphWalker._walk_edges`
//!   (`unfurl/reporting.py`), and [`CloudMapFormat::follow_edges`] reads
//!   its URLs and types. It reads a record's JSON in document order, only
//!   for a record that fits its type in [`crate::formats::cloudmap_types`]
//!   (generated from `unfurl/cloudmap/cloudmap-schema.json`). A test checks
//!   the fields it reads against the schema's, so a schema change that
//!   renames or removes one fails it.

use std::collections::{BTreeMap, BTreeSet};
use std::sync::LazyLock;

use url::Url;

use crate::format::{
    DataFormat, Edge, EdgeKind, KeyOrder, SectionKind, Validation, ValidationError,
};
use crate::formats::cloudmap_types as ct;
use crate::{Order, Record};

/// `apiVersion` stamped on a cloudmap this crate creates. Matches
/// `unfurl.util.API_VERSION`; the schema's enum also still accepts the older
/// `unfurl/v1alpha1` for documents written elsewhere.
const API_VERSION: &str = "unfurl/v1.0.0";

/// The scheme of a type's url: `TYPE_URL_PREFIX` in
/// `unfurl/tosca_plugins/cloudmap_defs.py`.
const TYPE_URL_PREFIX: &str = "type:";

/// The name a literate markdown cloudmap carries in its `literate-yaml`
/// front matter. `{name}@{API_VERSION}`, spelled out rather than built,
/// because it is a wire value: a document in the working tree names this
/// exact string and matching it must not drift with the constants.
const LITERATE_NAME: &str = "cloudmap@unfurl/v1.0.0";

const PATH_PREFIXES: &[&str] = &[
    "services",
    "components",
    "repositories",
    "artifacts",
    "instantiations",
    "types",
    "metadata",
];

/// Sections of [`PATH_PREFIXES`] that hold fields rather than a map of
/// records, and so are one record each.
///
/// `metadata` is the cloudmap's own — `title`, `description`, `topics`,
/// `vendor`, `version` per `cloudmap-schema.json`.
const SINGLETON_SECTIONS: &[&str] = &["metadata"];

/// The CloudMap [`DataFormat`] implementation.
///
/// Zero-sized; construct with `CloudMapFormat` or
/// [`CloudMapFormat::new`]. Pre-registered by
/// [`crate::FormatRegistry::with_builtins`].
#[derive(Debug, Default, Clone)]
pub struct CloudMapFormat;

impl CloudMapFormat {
    pub fn new() -> Self {
        Self
    }

    /// Decode the JSON-pointer escape `~0`/`~1` and return the original
    /// segment. Inverse of [`escape_pointer_segment`].
    pub(crate) fn unescape_pointer_segment(seg: &str) -> String {
        // RFC 6901 § 4: `~1` → `/`, `~0` → `~`. The replace order matters.
        seg.replace("~1", "/").replace("~0", "~")
    }

    /// Top-level prefix of a record (e.g. `"repositories"`) — the record
    /// path is just the parent JSON-pointer (e.g. `/repositories`),
    /// so the section is the single segment after the leading slash.
    /// Returns `None` when the record is not under any known prefix.
    fn record_section(record: &Record) -> Option<&'static str> {
        let head = record.path.trim_start_matches('/');
        PATH_PREFIXES.iter().copied().find(|p| *p == head)
    }

    /// The relationships of `record` as the cloudmap graph shows them, in
    /// field order: a port of `CloudMapGraphWalker._walk_edges` in
    /// `unfurl/reporting.py`. A record that doesn't fit its schema type has
    /// none, except an artifact's repository.
    pub fn graph_entries(record: &Record) -> Vec<GraphEntry> {
        let Some(section) = Self::record_section(record) else {
            return Vec::new();
        };
        let json = &record.json;
        let mut entries = GraphEntries::default();
        if check_record_type(section, json).is_none() {
            entries.fields(section, &record.key, json);
        }
        if section == "artifacts" {
            if let Some(repository) = artifact_repository(&record.key) {
                entries.url("repository", repository);
            }
        }
        entries.0
    }

    /// The records `record`'s `versions` hold, each a copy of `record` at
    /// its version's URL, as `VersionedRecord._load_versions` in
    /// `unfurl/tosca_plugins/cloudmap_defs.py` builds them: the version's
    /// fields over `record`'s extension properties, with `record`'s `type`
    /// where the version has none.
    pub fn version_records(record: &Record) -> Vec<Record> {
        let Some(section) = Self::record_section(record).filter(|s| VERSIONED.contains(s)) else {
            return Vec::new();
        };
        let Some(versions) = record.json.get("versions").and_then(|v| v.as_object()) else {
            return Vec::new();
        };
        let extensions = extension_properties(section, &record.json);
        let versioned = |(version, value): (&String, &serde_json::Value)| {
            let mut json = extensions.clone();
            json.extend(value.as_object()?.clone());
            if let Some(types) = record
                .json
                .get("type")
                .filter(|_| !json.contains_key("type"))
            {
                json.insert("type".to_string(), types.clone());
            }
            Some(Record {
                key: join_resource_url(&record.key, version),
                json: serde_json::Value::Object(json),
                ..record.clone()
            })
        };
        versions.iter().filter_map(versioned).collect()
    }

    /// The types `record`'s own `type` declares, in a section whose `type`
    /// is a type reference.
    pub fn record_types(record: &Record) -> Vec<NamedType> {
        match Self::record_section(record) {
            Some(section) if VERSIONED.contains(&section) => {
                record.json.get("type").map(named_types).unwrap_or_default()
            }
            _ => Vec::new(),
        }
    }
}

/// The sections of python's `VersionedRecord`s: each record's `versions`
/// are records of their own, and its `type` is a type reference.
const VERSIONED: &[&str] = &["artifacts", "components", "instantiations", "services"];

/// The properties of a record of `section` that its schema doesn't declare
/// but its extension pattern allows, as python keeps them in `extensions`.
fn extension_properties(
    section: &str,
    json: &serde_json::Value,
) -> serde_json::Map<String, serde_json::Value> {
    let Some((_, pattern)) = EXTENSION_PATTERNS.iter().find(|(s, _)| *s == section) else {
        return serde_json::Map::new();
    };
    let fields = CloudMapFormat.field_order(section);
    json.as_object()
        .into_iter()
        .flatten()
        .filter(|(name, _)| !fields.contains(&name.as_str()) && pattern.find(name).is_some())
        .map(|(name, value)| (name.clone(), value.clone()))
        .collect()
}

/// One entry under a relationship of a record, as the cloudmap graph shows it.
#[derive(Debug, Clone, PartialEq)]
pub struct GraphEntry {
    /// One of [`EDGE_LABELS`], or `extends`.
    pub relationship: &'static str,
    pub item: GraphItem,
}

/// What a [`GraphEntry`] names.
#[derive(Debug, Clone, PartialEq)]
pub enum GraphItem {
    /// A URL, with the types its entry gives it, and for an upstream, how
    /// the record's refs compare with its.
    Url {
        url: String,
        types: Vec<NamedType>,
        upstream: Option<Upstream>,
    },
    /// Types named without a URL, under their entry's label.
    Types {
        label: String,
        types: Vec<NamedType>,
    },
    /// An entry with neither a URL nor types, or the type a type extends.
    Label(String),
}

/// An `upstream_refs` entry: its summary, as `UpstreamRefs.summary` in
/// `unfurl/tosca_plugins/cloudmap_defs.py` gives it, and the entry itself.
#[derive(Debug, Clone, PartialEq)]
pub struct Upstream {
    pub label: String,
    pub refs: serde_json::Value,
}

/// A type an entry names, with its constraints if it has any.
#[derive(Debug, Clone, PartialEq)]
pub struct NamedType {
    pub name: String,
    pub constraints: Option<serde_json::Map<String, serde_json::Value>>,
}

/// How [`GraphEntries::fields`] reads a field.
#[derive(Clone, Copy)]
enum Field {
    /// One URL.
    Url,
    /// A typed-URL map.
    Typed,
    /// A repository's `contains`: a typed-URL map keyed by file path.
    Contained,
    /// A type's `extends`.
    Extends,
    /// A repository's `upstream_refs`, keyed by upstream URL.
    Upstreams,
}

/// The fields each section's graph entries come from, in the order
/// `_walk_edges` in `unfurl/reporting.py` visits them.
const GRAPH_FIELDS: &[(&str, &[(&str, Field)])] = &[
    (
        "repositories",
        &[
            ("contains", Field::Contained),
            ("fork_of", Field::Url),
            ("mirror_of", Field::Url),
            ("moved_to", Field::Url),
            ("service", Field::Url),
            ("upstream_refs", Field::Upstreams),
        ],
    ),
    (
        "artifacts",
        &[
            ("contains", Field::Typed),
            ("references", Field::Typed),
            ("dependencies", Field::Typed),
            ("instantiates", Field::Typed),
            ("instantiated_by", Field::Typed),
        ],
    ),
    (
        "components",
        &[
            ("contains", Field::Typed),
            ("references", Field::Typed),
            ("instantiates", Field::Typed),
            ("dependencies", Field::Typed),
            ("instantiated_by", Field::Typed),
        ],
    ),
    (
        "instantiations",
        &[
            ("source", Field::Url),
            ("instantiated", Field::Typed),
            ("inputs", Field::Typed),
        ],
    ),
    (
        "services",
        &[
            ("connections", Field::Typed),
            ("instantiated_by", Field::Typed),
        ],
    ),
    (
        "types",
        &[
            ("extends", Field::Extends),
            ("source", Field::Url),
            ("model", Field::Url),
        ],
    ),
];

/// The entries [`CloudMapFormat::graph_entries`] collects.
#[derive(Default)]
struct GraphEntries(Vec<GraphEntry>);

impl GraphEntries {
    /// The entries of the fields of a record of `section` at `key`.
    fn fields(&mut self, section: &str, key: &str, json: &serde_json::Value) {
        let fields = GRAPH_FIELDS.iter().find(|(s, _)| *s == section);
        for &(name, field) in fields.map_or(&[][..], |(_, fields)| fields) {
            let value = json.get(name);
            match field {
                Field::Url => self.url_field(name, value),
                Field::Typed => self.typed(name, value),
                Field::Contained => self.contained(key, value),
                Field::Extends => self.extends(key, value),
                Field::Upstreams => self.upstreams(json, value),
            }
        }
    }

    fn url(&mut self, relationship: &'static str, url: String) {
        self.0.push(GraphEntry {
            relationship,
            item: GraphItem::Url {
                url,
                types: Vec::new(),
                upstream: None,
            },
        });
    }

    /// An edge to each upstream a repository's `upstream_refs` names.
    fn upstreams(&mut self, repository: &serde_json::Value, value: Option<&serde_json::Value>) {
        let default_branch = repository
            .get("default_branch")
            .and_then(|v| v.as_str())
            .filter(|branch| !branch.is_empty())
            .unwrap_or("main");
        for (url, refs) in value.and_then(|v| v.as_object()).into_iter().flatten() {
            self.0.push(GraphEntry {
                relationship: "upstream_refs",
                item: GraphItem::Url {
                    url: url.clone(),
                    types: Vec::new(),
                    upstream: Some(Upstream {
                        label: upstream_label(refs, default_branch),
                        refs: refs.clone(),
                    }),
                },
            });
        }
    }

    /// A field holding one URL, if it's a non-empty string.
    fn url_field(&mut self, relationship: &'static str, value: Option<&serde_json::Value>) {
        if let Some(url) = value.and_then(|v| v.as_str()).filter(|url| !url.is_empty()) {
            self.url(relationship, url.to_string());
        }
    }

    /// A typed-URL map's entries, read as `TypeRefs.urls_fromdict` in
    /// `unfurl/tosca_plugins/cloudmap_defs.py` reads one.
    fn typed(&mut self, relationship: &'static str, value: Option<&serde_json::Value>) {
        for (key, value) in value.and_then(|v| v.as_object()).into_iter().flatten() {
            if !is_label(key) {
                self.entry(relationship, "", key, value);
            } else if let Some(urls) = value.as_object().filter(|map| keys_are_urls(map)) {
                for (url, types) in urls {
                    self.entry(relationship, key, url, types);
                }
            } else {
                self.entry(relationship, key, "", value);
            }
        }
    }

    /// A repository's `contains`, whose keys are file paths in it.
    fn contained(&mut self, repository: &str, value: Option<&serde_json::Value>) {
        for (path, types) in value.and_then(|v| v.as_object()).into_iter().flatten() {
            let url = match path.is_empty() {
                true => String::new(),
                false => derive_artifact_url(repository, path),
            };
            self.entry("contains", "", &url, types);
        }
    }

    /// The first type a type extends, other than itself.
    fn extends(&mut self, name: &str, value: Option<&serde_json::Value>) {
        let extended = value
            .and_then(|v| v.as_array())
            .into_iter()
            .flatten()
            .filter_map(|v| v.as_str())
            .find(|extended| *extended != name);
        if let Some(extended) = extended {
            self.0.push(GraphEntry {
                relationship: "extends",
                item: GraphItem::Label(extended.to_string()),
            });
        }
    }

    /// One `(label, url)` entry of a typed-URL map, as `_walk_typed_urls` in
    /// `unfurl/reporting.py` takes it.
    fn entry(
        &mut self,
        relationship: &'static str,
        label: &str,
        url: &str,
        types: &serde_json::Value,
    ) {
        let types = named_types(types);
        let item = if !url.is_empty() {
            GraphItem::Url {
                url: url.to_string(),
                types,
                upstream: None,
            }
        } else if !types.is_empty() {
            GraphItem::Types {
                label: label.to_string(),
                types,
            }
        } else {
            GraphItem::Label(label.to_string())
        };
        self.0.push(GraphEntry { relationship, item });
    }
}

/// The statuses of an `upstreamRef`, in the schema's order.
const UPSTREAM_STATUSES: &[&str] = &[
    "identical",
    "ahead",
    "behind",
    "diverged",
    "unrelated",
    "missing",
    "differs",
    "unknown",
];

/// One line saying how a repository's refs compare with an upstream's:
/// `default_branch`'s status in full, the other refs counted by status,
/// e.g. `main: ahead 1; 2 branches behind; 5 tags missing`.
pub fn upstream_label(refs: &serde_json::Value, default_branch: &str) -> String {
    let refs_of = |kind: &str| {
        refs.get(kind)
            .and_then(|v| v.as_object())
            .into_iter()
            .flatten()
    };
    let mut parts = Vec::new();
    let default = refs_of("branches").find(|(name, _)| *name == default_branch);
    if let Some((_, compared)) = default.filter(|(_, c)| status_of(c) != "identical") {
        parts.push(format!("{default_branch}: {}", describe_ref(compared)));
    }
    let others = refs_of("branches").filter(|(name, _)| *name != default_branch);
    parts.extend(count_refs("branch", "branches", others.map(|(_, c)| c)));
    parts.extend(count_refs("tag", "tags", refs_of("tags").map(|(_, c)| c)));
    match parts.is_empty() {
        true => "up to date".to_string(),
        false => parts.join("; "),
    }
}

fn status_of(compared: &serde_json::Value) -> &str {
    compared
        .get("status")
        .and_then(|v| v.as_str())
        .unwrap_or("")
}

/// A ref's status with its commit counts, e.g. `diverged (ahead 1, behind 3)`.
fn describe_ref(compared: &serde_json::Value) -> String {
    let count = |name: &str| compared.get(name).and_then(|v| v.as_u64());
    match (status_of(compared), count("ahead"), count("behind")) {
        ("ahead", Some(ahead), _) => format!("ahead {ahead}"),
        ("behind", _, Some(behind)) => format!("behind {behind}"),
        ("diverged", Some(ahead), Some(behind)) => {
            format!("diverged (ahead {ahead}, behind {behind})")
        }
        (status, _, _) => status.to_string(),
    }
}

/// `N branches ahead` for each status of `refs` but `identical`, in
/// [`UPSTREAM_STATUSES`] order.
fn count_refs<'a>(
    one: &str,
    many: &str,
    refs: impl Iterator<Item = &'a serde_json::Value>,
) -> Vec<String> {
    let mut counts: std::collections::HashMap<&str, usize> = Default::default();
    for compared in refs {
        *counts.entry(status_of(compared)).or_default() += 1;
    }
    UPSTREAM_STATUSES[1..]
        .iter()
        .filter_map(|status| {
            let n = *counts.get(status)?;
            Some(format!("{n} {} {status}", if n == 1 { one } else { many }))
        })
        .collect()
}

/// Whether `map` is non-empty and every key starts with a URL scheme, as
/// `_keys_are_urls` in `unfurl/tosca_plugins/cloudmap_defs.py` decides.
fn keys_are_urls(map: &serde_json::Map<String, serde_json::Value>) -> bool {
    !map.is_empty() && map.keys().all(|key| url_scheme(key).is_some())
}

/// The types a type reference names, as `TypeRefs` in
/// `unfurl/tosca_plugins/cloudmap_defs.py` reads it: a name alone, or a map
/// from names to constraints, whose `metadata` key isn't a type.
fn named_types(value: &serde_json::Value) -> Vec<NamedType> {
    match value {
        serde_json::Value::String(name) => vec![NamedType {
            name: name.clone(),
            constraints: None,
        }],
        serde_json::Value::Object(types) => types
            .iter()
            .filter(|(name, _)| *name != "metadata")
            .map(|(name, constraints)| NamedType {
                name: name.clone(),
                constraints: constraints.as_object().filter(|c| !c.is_empty()).cloned(),
            })
            .collect(),
        _ => Vec::new(),
    }
}

/// Deserializes one record of `section` into its schema type, returning
/// the failure if it does not fit.
///
/// The same six types [`CloudMapFormat::follow`] walks, so a record this
/// rejects is exactly a record the graph walk would silently contribute
/// no edges for. Only the first fault in a record is reported: serde
/// returns one error and stops, and the path inside it is what names the
/// offending field. A record that fits its type is then checked by
/// [`check_property_names`].
fn validate_record(section: &str, json: &serde_json::Value) -> Option<ValidationError> {
    check_record_type(section, json).or_else(|| check_property_names(section, json))
}

fn check_record_type(section: &str, json: &serde_json::Value) -> Option<ValidationError> {
    fn check<T: serde::de::DeserializeOwned>(json: &serde_json::Value) -> Option<ValidationError> {
        // `serde_path_to_error` because serde reports a `Value` failure as
        // "line 0 column 0"; the path is the only thing naming the field.
        match serde_path_to_error::deserialize::<_, T>(json) {
            Ok(_) => None,
            Err(err) => {
                let path = err.path().to_string();
                Some(if path.is_empty() || path == "." {
                    format!("{}", err.inner()).into()
                } else {
                    format!("{}: {}", path, err.inner()).into()
                })
            }
        }
    }
    match section {
        "repositories" => check::<ct::Repository>(json),
        "artifacts" => check::<ct::Artifact>(json),
        "components" => check::<ct::Component>(json),
        "services" => check::<ct::Service>(json),
        "instantiations" => check::<ct::Instantiation>(json),
        "types" => check::<ct::CloudMapSchemaTypesValue>(json),
        "metadata" => check::<ct::Metadata>(json),
        // A section the format claims but this function does not know is
        // a section added to `PATH_PREFIXES` without a type to check it
        // against. Unvalidated rather than rejected: refusing records
        // over a gap here would be the one outcome nobody wants.
        _ => None,
    }
}

/// The compiled [`EXTENSION_PATTERNS`](crate::formats::cloudmap_field_order::EXTENSION_PATTERNS).
static EXTENSION_PATTERNS: LazyLock<Vec<(&str, regress::Regex)>> = LazyLock::new(|| {
    crate::formats::cloudmap_field_order::EXTENSION_PATTERNS
        .iter()
        .map(|(section, pattern)| {
            let regex = regress::Regex::new(pattern)
                .unwrap_or_else(|e| panic!("{section} pattern {pattern:?}: {e}"));
            (*section, regex)
        })
        .collect()
});

/// The compiled [`METADATA_FIELDS`](crate::formats::cloudmap_field_order::METADATA_FIELDS).
static METADATA_NAMES: LazyLock<Vec<(&str, &[&str], regress::Regex)>> = LazyLock::new(|| {
    crate::formats::cloudmap_field_order::METADATA_FIELDS
        .iter()
        .map(|(section, fields, pattern)| {
            let regex = regress::Regex::new(pattern)
                .unwrap_or_else(|e| panic!("{section} metadata pattern {pattern:?}: {e}"));
            (*section, *fields, regex)
        })
        .collect()
});

/// Names the first property of a record of `section`, or of one of its
/// `versions`, or of their `metadata`, that the schema neither declares
/// nor allows by its extension pattern. The generated types accept any
/// property, so this is what enforces the schema's `additionalProperties:
/// false` and `unevaluatedProperties: false`.
fn check_property_names(section: &str, json: &serde_json::Value) -> Option<ValidationError> {
    let (_, pattern) = EXTENSION_PATTERNS.iter().find(|(s, _)| *s == section)?;
    let fields = CloudMapFormat.field_order(section);
    let mut pending = vec![(String::new(), json)];
    while let Some((at, record)) = pending.pop() {
        let Some(obj) = record.as_object() else {
            continue;
        };
        for (name, value) in obj {
            if !fields.contains(&name.as_str()) && pattern.find(name).is_none() {
                return Some(
                    format!(
                        "{at}{name:?}: undeclared property needs an authority prefix, \
                         e.g. \"org.example.{name}\""
                    )
                    .into(),
                );
            }
            if name == "metadata" {
                if let Some(err) = check_metadata_names(section, &at, value)
                    .or_else(|| check_source_names(&at, value))
                {
                    return Some(err);
                }
            }
            if name == "versions" {
                if let Some(versions) = value.as_object() {
                    pending.extend(
                        versions
                            .iter()
                            .map(|(key, version)| (format!("{at}versions.{key}: "), version)),
                    );
                }
            }
        }
    }
    None
}

/// Names the first key of the `metadata` of a record of `section` that the
/// schema neither declares for that kind of record nor allows by its
/// extension pattern.
fn check_metadata_names(
    section: &str,
    at: &str,
    metadata: &serde_json::Value,
) -> Option<ValidationError> {
    let (_, fields, pattern) = METADATA_NAMES.iter().find(|(s, _, _)| *s == section)?;
    let name = metadata
        .as_object()?
        .keys()
        .find(|name| !fields.contains(&name.as_str()) && pattern.find(name).is_none())?;
    Some(
        format!(
            "{at}metadata.{name:?}: undeclared metadata property needs an authority \
             prefix, e.g. \"org.example.{name}\""
        )
        .into(),
    )
}

/// The compiled pattern of [`SOURCE_FIELDS`](crate::formats::cloudmap_field_order::SOURCE_FIELDS).
static SOURCE_PATTERN: LazyLock<regress::Regex> = LazyLock::new(|| {
    let pattern = crate::formats::cloudmap_field_order::SOURCE_FIELDS.1;
    regress::Regex::new(pattern).unwrap_or_else(|e| panic!("source pattern {pattern:?}: {e}"))
});

/// Names the first key of an entry of `metadata.discovery.sources` that the
/// schema neither declares nor allows by its extension pattern.
fn check_source_names(at: &str, metadata: &serde_json::Value) -> Option<ValidationError> {
    let fields = crate::formats::cloudmap_field_order::SOURCE_FIELDS.0;
    let sources = metadata.pointer("/discovery/sources")?.as_object()?;
    sources.iter().find_map(|(url, entry)| {
        let name = entry
            .as_object()?
            .keys()
            .find(|name| !fields.contains(&name.as_str()) && SOURCE_PATTERN.find(name).is_none())?;
        Some(
            format!(
                "{at}metadata.discovery.sources.{url:?}.{name:?}: undeclared property \
                 needs an authority prefix, e.g. \"org.example.{name}\""
            )
            .into(),
        )
    })
}

/// Checks a section key against the pattern its schema declares for it.
///
/// A key is faulted as its own record rather than as the section: the
/// section's other keys are unaffected, and rejecting the section would
/// discard every good record in it as well.
fn validate_key(section: &str, key: &str) -> Option<ValidationError> {
    fn check<T: serde::de::DeserializeOwned>(key: &str) -> Option<ValidationError> {
        let as_json = serde_json::Value::String(key.to_string());
        match serde_json::from_value::<T>(as_json) {
            Ok(_) => None,
            Err(err) => Some(format!("key {key:?}: {err}").into()),
        }
    }
    match section {
        "repositories" => check::<ct::CloudMapSchemaRepositoriesKey>(key),
        "artifacts" => check::<ct::CloudMapSchemaArtifactsKey>(key),
        "components" => check::<ct::CloudMapSchemaComponentsKey>(key),
        "services" => check::<ct::CloudMapSchemaServicesKey>(key),
        "instantiations" => check::<ct::CloudMapSchemaInstantiationsKey>(key),
        "types" => check::<ct::CloudMapSchemaTypesKey>(key),
        _ => None,
    }
}

impl DataFormat for CloudMapFormat {
    fn name(&self) -> &str {
        "cloudmap"
    }

    fn is_format(&self, json: &serde_json::Value) -> bool {
        // `unfurl/cloudmap.py:518`: default_db sets kind = "CloudMap".
        json.get("kind").and_then(|v| v.as_str()) == Some("CloudMap")
    }

    fn is_literate_format(&self, name: &str) -> bool {
        name == LITERATE_NAME
    }

    /// A write that changes a field listed in the `metadata.applied` of one
    /// of the record's `metadata.discovery.sources` takes it over from the
    /// analysis that wrote it, so it's removed from there, and the mark only
    /// analysis sets
    /// (`dependent`) is dropped -- unless the writer maintains it itself,
    /// as it says with `unfurl.server.keep_applied`.
    fn prepare_write(
        &self,
        _path: &str,
        previous: Option<&serde_json::Value>,
        json: &mut serde_json::Value,
    ) {
        let keep = match json {
            serde_json::Value::Object(map) => matches!(
                map.remove(KEEP_APPLIED),
                Some(serde_json::Value::Bool(true))
            ),
            _ => return,
        };
        if !keep {
            if let Some(previous) = previous {
                strip_applied(previous, json);
            }
            strip_analysis_marks(json);
        }
    }

    fn validate_record(&self, path: &str, json: &serde_json::Value) -> Option<ValidationError> {
        validate_record(path.trim_start_matches('/'), json)
    }

    /// Drops the analyzer claims among the `metadata.discovery.sources`, the
    /// top-level `metadata.discovery.applied` of a cloud map written before
    /// sources were keyed by analyzer, and each source's `version`.
    fn prepare_read(&self, json: &mut serde_json::Value) {
        drop_old_discovery(json);
    }

    fn validate_document(&self, json: &serde_json::Value) -> Validation {
        let mut v = Validation::default();
        let Some(obj) = json.as_object() else {
            v.fatal.push(format!("not a mapping: {json}").into());
            return v;
        };

        // A document whose `apiVersion` names a schema we don't know is
        // one we cannot read: every section below is interpreted against
        // *this* version's shape, so a wrong guess is worse than no
        // answer. Absence is not a fault -- a literate document is named
        // by its front matter, which carries the version, and `is_format`
        // gates every other route here on `kind`.
        if let Some(declared) = obj.get("apiVersion") {
            if let Err(err) =
                serde_json::from_value::<ct::CloudMapSchemaApiVersion>(declared.clone())
            {
                v.fatal.push(format!("apiVersion: {err}").into());
                return v;
            }
        }

        for prefix in PATH_PREFIXES {
            let Some(section) = obj.get(*prefix) else {
                continue;
            };
            let at = |key: Option<&str>| ((*prefix).to_string(), key.map(str::to_string));
            // A singleton section is itself the record, so it has no
            // sub-key to be faulted by: whatever is wrong with it is the
            // section's.
            if SINGLETON_SECTIONS.contains(prefix) {
                if let Some(err) = validate_record(prefix, section) {
                    v.errors.insert(at(None), err);
                }
                continue;
            }
            // Not a mapping: no record can own this, and nothing under it
            // is enumerable -- which is exactly the shape that would
            // otherwise read as "every record here was removed".
            let Some(records) = section.as_object() else {
                v.errors
                    .insert(at(None), format!("not a mapping: {section}").into());
                continue;
            };
            for (key, child) in records {
                if let Some(err) = validate_key(prefix, key) {
                    v.errors.insert(at(Some(key)), err);
                    continue;
                }
                if let Some(err) = validate_record(prefix, child) {
                    v.errors.insert(at(Some(key)), err);
                }
            }
        }
        v
    }

    fn new_document(&self) -> serde_json::Value {
        // Same header as Python's `CloudMapDB._load` default_db. Both keys
        // are `required` by `unfurl/cloudmap/cloudmap-schema.json`, and
        // `kind` is what `is_format` above matches on.
        serde_json::json!({ "apiVersion": API_VERSION, "kind": "CloudMap" })
    }

    fn path_prefixes(&self) -> &[&str] {
        PATH_PREFIXES
    }

    fn section_kind(&self, path: &str) -> SectionKind {
        if SINGLETON_SECTIONS.contains(&path) {
            SectionKind::Singleton
        } else {
            SectionKind::Map
        }
    }

    fn find_alias(&self, record: &Record) -> Vec<(String, String)> {
        // Versioned records (services, instantiations, types in some
        // cases — and repositories via their `versions` field, see
        // `unfurl/tosca_plugins/cloudmap_defs.py:416–441`) expose one
        // alias per (parent_url, version_key) pair, computed via
        // `join_resource_url` (`cloudmap_defs.py:64–92`).
        let Some(section) = Self::record_section(record) else {
            return Vec::new();
        };
        let Some(versions) = record.json.get("versions").and_then(|v| v.as_object()) else {
            return Vec::new();
        };
        versions
            .keys()
            .map(|version_key| {
                (
                    record.path.clone(),
                    version_key_of(section, &record.key, version_key),
                )
            })
            .collect()
    }

    fn follow(&self, record: &Record) -> Vec<String> {
        let keys: BTreeSet<String> = self
            .follow_edges(record)
            .into_iter()
            .filter(|edge| !matches!(edge.kind, EdgeKind::Type { .. }))
            .map(|edge| edge.key)
            .collect();
        keys.into_iter().collect()
    }

    fn follow_edges(&self, record: &Record) -> Vec<Edge> {
        let mut edges = Edges::default();
        for entry in Self::graph_entries(record) {
            match entry.item {
                GraphItem::Url { url, .. } => edges.url(entry.relationship, Some(url)),
                GraphItem::Types { types, .. } => edges.types(entry.relationship, types),
                GraphItem::Label(_) => {}
            }
        }
        edges.0
    }

    fn get_order(&self, path: &str) -> Order {
        // Only the top-level cloudmap sections (`repositories`,
        // `artifacts`, etc.) get key-sorted so git diffs stay stable
        // across runs and clients. Anything else (e.g. envelope keys
        // like `apiVersion`/`kind`, or sections added by a future
        // schema extension we don't know about) keeps its existing
        // key order.
        if PATH_PREFIXES.contains(&path) && !SINGLETON_SECTIONS.contains(&path) {
            Order::Sort
        } else {
            Order::PreserveOrder
        }
    }

    fn field_order(&self, path: &str) -> &[&str] {
        record_fields(path)
    }

    /// Where `CloudMapDB.save()` puts a key: a record's fields, its
    /// `metadata`'s and its `metadata.discovery`'s in their declared order,
    /// and the type names of its `type` sorted.
    fn key_order(&self, section: &str, path: &[String]) -> KeyOrder {
        match path {
            [] => KeyOrder::Listed(record_fields(section)),
            [metadata] if metadata == "metadata" => METADATA_NAMES
                .iter()
                .find(|(s, _, _)| *s == section)
                .map_or(KeyOrder::Arrival, |(_, fields, _)| KeyOrder::Listed(fields)),
            [metadata, discovery] if metadata == "metadata" && discovery == "discovery" => {
                KeyOrder::Listed(&DISCOVERY_FIELDS)
            }
            [type_refs] if type_refs == "type" => KeyOrder::Sorted,
            _ => KeyOrder::Arrival,
        }
    }
}

/// The fields of a record of `section` in their declared order, or with
/// `""` the document's sections. Generated from cloudmap-schema.json; see
/// `build.rs`. The schema declares its properties in the order Python's
/// `CloudMapDB.save()` emits them, so a record created here and one written
/// by `unfurl cloudmap` look the same on disk.
fn record_fields(section: &str) -> &'static [&'static str] {
    crate::formats::cloudmap_field_order::FIELD_ORDER
        .iter()
        .find(|(name, _)| *name == section)
        .map_or(&[][..], |(_, fields)| fields)
}

/// The fields of `metadata.discovery` in the order `CloudMapDB.save()`
/// emits them. Must match the fields of `Discovery` in
/// `unfurl/tosca_plugins/cloudmap_defs.py`.
const DISCOVERY_FIELDS: [&str; 4] = ["last_checked", "last_changed", "sources", "dependent"];

/// The key of the version at `version_key` of the record at `key`: a port
/// of `_version_key` in `unfurl/cloudmap/db.py`. A type's key is its name,
/// and its url the name with a `type:` scheme.
fn version_key_of(section: &str, key: &str, version_key: &str) -> String {
    if section == "types" {
        let joined = join_resource_url(&format!("{TYPE_URL_PREFIX}{key}"), version_key);
        return joined
            .strip_prefix(TYPE_URL_PREFIX)
            .map_or(joined.clone(), str::to_string);
    }
    join_resource_url(key, version_key)
}

/// If `url` starts with `git:` and contains a `#` fragment, return the
/// bare repository URL: everything before the first `#`, with `.git`
/// appended when the stripped path doesn't already end in `.git`.
///
/// Cloudmap repository keys conventionally include the `.git` suffix
/// (e.g. `git://unfurl.cloud/onecommons/std.git`), but reference URLs
/// in artifacts often omit it (e.g.
/// `git://unfurl.cloud/onecommons/unfurl-types#v0.7.7:.`). Normalising
/// the stripped form to always end in `.git` lets follow-edges resolve
/// to the canonical repository record.
/// The repository a `git://` artifact's key names: port of
/// `Artifact.get_repository_url` in `unfurl/tosca_plugins/cloudmap_defs.py`.
fn artifact_repository(key: &str) -> Option<String> {
    if !key.starts_with("git://") {
        return None;
    }
    let head = fragment_start(key).map_or(key, |end| &key[..end]);
    if head.ends_with(".git") || trailing_template(head).is_some() {
        Some(head.to_string())
    } else {
        Some(format!("{head}.git"))
    }
}

fn strip_git_fragment(url: &str) -> Option<String> {
    if !url.starts_with("git:") {
        return None;
    }
    let head = &url[..fragment_start(url)?];
    // an expression can expand into the ".git" suffix, so leave it alone
    if head.ends_with(".git") || trailing_template(head).is_some() {
        Some(head.to_string())
    } else {
        Some(format!("{head}.git"))
    }
}

/// A URL starts with a valid URI scheme followed by `:` (RFC 3986 § 3.1:
/// `ALPHA *( ALPHA / DIGIT / "+" / "-" / "." )`) or with a URI template
/// expression, which can expand into the scheme.
/// Simple test to distinguish global type names from URLs; the Python side
/// makes the same distinction with `is_label` in
/// `unfurl/tosca_plugins/cloudmap_defs.py` (a key that isn't a label is a URL).
/// This matches the `typedURLs` propertyNames pattern in `unfurl/cloudmap/cloudmap-schema.json`.
pub fn is_url(s: &str) -> bool {
    // a URI template expands into a url, and can expand into the scheme itself
    // (e.g. "{+urlvar}"), so a key containing one is a url rather than a label
    url_scheme(s).is_some() || has_uri_template(s)
}

/// Port of `url_scheme` in `unfurl/tosca_plugins/cloudmap_defs.py`: the scheme
/// of `s` (RFC 3986 § 3.1: `ALPHA *( ALPHA / DIGIT / "+" / "-" / "." )`), or
/// None if it doesn't have one.
fn url_scheme(s: &str) -> Option<&str> {
    let (scheme, _rest) = s.split_once(':')?;
    let mut chars = scheme.chars();
    match chars.next() {
        Some(c) if c.is_ascii_alphabetic() => {}
        _ => return None,
    }
    chars
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.'))
        .then_some(scheme)
}

/// Predicate from `is_label` in `unfurl/tosca_plugins/cloudmap_defs.py`:
/// A key is a label if every character matches `[\w.-]`. URLs and file paths
/// (which contain `:` or `/`) are not labels.
pub fn is_label(s: &str) -> bool {
    !s.is_empty()
        && s.chars()
            .all(|c| c.is_alphanumeric() || matches!(c, '_' | '-' | '.'))
}

/// A reference to a record of one section, split by [`record_reference`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RecordReference {
    /// The cloudmap document the reference names, or "" for this one.
    pub cloudmap_url: String,
    /// The record's key in its section.
    pub key: String,
    /// The keys of the element the reference names inside the record.
    pub path: Vec<String>,
}

/// The record of `section` (e.g. `"services"`) that `url` names, as
/// `CloudMapDB._normalize_url` in `unfurl/cloudmap/db.py` reads it: a
/// `#/<section>/<key>` JSON pointer, a pseudo-URL such as
/// `service:https://example.com/`, or else the key itself.
pub fn record_reference(url: &str, section: &str) -> RecordReference {
    let unchanged = || RecordReference {
        cloudmap_url: String::new(),
        key: url.to_string(),
        path: Vec::new(),
    };
    if let Some(pointer) = url.strip_prefix(&format!("#/{section}/")) {
        let mut keys = pointer
            .split('/')
            .map(CloudMapFormat::unescape_pointer_segment);
        return RecordReference {
            cloudmap_url: String::new(),
            key: keys.next().unwrap_or_default(),
            path: keys.collect(),
        };
    }
    match split_cloudmap_ref(url) {
        Some((cloudmap_url, ref_section, mut keys)) if ref_section == section => {
            let key = keys.remove(0);
            RecordReference {
                cloudmap_url: cloudmap_url.to_string(),
                key,
                path: keys,
            }
        }
        _ => unchanged(),
    }
}

/// Whether `cloudmap_url`, a [`RecordReference`]'s, names the cloudmap
/// document at `file_path` in its worktree, as `CloudMapDB._matches_cloudmap_url`
/// in `unfurl/cloudmap/db.py` decides for a cloudmap the server names by its
/// path in the repository: "" or that path, or a relative path or `file:` URL
/// naming the file or the directory holding it, resolved lexically. An
/// absolute path, which a URL with a host always has, or one climbing out of
/// the worktree, names a file on the server's own disk, never this document.
pub fn names_document(cloudmap_url: &str, file_path: &str) -> bool {
    if cloudmap_url.is_empty() || cloudmap_url == file_path {
        return true;
    }
    let Some(path) = document_path(cloudmap_url) else {
        return false;
    };
    if path.starts_with('/') {
        return false;
    }
    let dir = file_path.rsplit_once('/').map_or("", |(dir, _)| dir);
    match normalized_path(&format!("{dir}/{path}")) {
        Some(referenced) => referenced == file_path || referenced == dir,
        None => false,
    }
}

/// The path of a document URL with no scheme or a `file:` one, percent-decoded
/// for `file:`, as `urlparse` reads it, with any host; `None` for any other
/// URL or an empty path.
fn document_path(url: &str) -> Option<String> {
    let url = url.split('#').next().unwrap_or_default();
    let url = url.split('?').next().unwrap_or_default();
    let (file, path) = match url_scheme(url) {
        Some(scheme) if scheme.eq_ignore_ascii_case("file") => (true, &url[scheme.len() + 1..]),
        Some(_) => return None,
        None => (false, url),
    };
    if path.is_empty() {
        return None;
    }
    Some(match file {
        true => percent_encoding::percent_decode_str(path)
            .decode_utf8_lossy()
            .into_owned(),
        false => path.to_string(),
    })
}

/// `path` with its `.` and empty segments dropped and each `..` taking off
/// the segment before it; `None` if a `..` climbs above the start.
fn normalized_path(path: &str) -> Option<String> {
    let mut segments: Vec<&str> = Vec::new();
    for segment in path.split('/') {
        match segment {
            "" | "." => {}
            ".." => {
                segments.pop()?;
            }
            _ => segments.push(segment),
        }
    }
    Some(segments.join("/"))
}

/// The section each record type of a pseudo-URL names, as
/// `CLOUDMAP_RECORD_TYPES` in `unfurl/tosca_plugins/cloudmap_defs.py`.
const RECORD_TYPES: &[(&str, &str)] = &[
    ("repository", "repositories"),
    ("artifact", "artifacts"),
    ("component", "components"),
    ("service", "services"),
    ("instantiation", "instantiations"),
    ("type", "types"),
];

/// A pseudo-URL's cloudmap document ("" for none), section and keys, the
/// record's first: a port of `split_cloudmap_ref` in
/// `unfurl/tosca_plugins/cloudmap_defs.py`. `None` if `reference` names no
/// record type or is malformed.
fn split_cloudmap_ref(reference: &str) -> Option<(&str, &'static str, Vec<String>)> {
    let mut rest = reference;
    let mut cloudmap_url = "";
    if let Some(after) = rest.strip_prefix("cloudmap:") {
        rest = after;
        if rest.starts_with('[') {
            // an end before 2 is an empty url
            let end = matching_bracket(rest).filter(|end| *end >= 2)?;
            cloudmap_url = &rest[1..end];
            rest = rest[end + 1..].strip_prefix(':')?;
        }
    }
    let (record_type, keys) = rest.split_once(':')?;
    let (_, section) = RECORD_TYPES.iter().find(|(name, _)| *name == record_type)?;
    if keys.is_empty() {
        return None;
    }
    let first = keys.split('/').next().unwrap_or_default();
    if !keys.starts_with('[') && (first.contains(':') || first.contains('@')) {
        // an opaque key: the rest of the reference is the key
        return Some((cloudmap_url, section, vec![keys.to_string()]));
    }
    Some((cloudmap_url, section, split_cloudmap_keys(keys)?))
}

/// The byte index of the `]` matching the `[` that starts `s`.
fn matching_bracket(s: &str) -> Option<usize> {
    let mut depth = 0usize;
    for (i, c) in s.char_indices() {
        match c {
            '[' => depth += 1,
            ']' => {
                depth = depth.checked_sub(1)?;
                if depth == 0 {
                    return Some(i);
                }
            }
            _ => {}
        }
    }
    None
}

/// The `/`-separated keys of a pseudo-URL's path, a port of
/// `_split_cloudmap_keys` in `unfurl/tosca_plugins/cloudmap_defs.py`: a key
/// in brackets is taken verbatim, any other is percent-decoded. `None` if
/// the path is malformed.
fn split_cloudmap_keys(mut path: &str) -> Option<Vec<String>> {
    let mut keys = Vec::new();
    while !path.is_empty() {
        let (key, rest) = if path.starts_with('[') {
            let end = matching_bracket(path)?;
            let rest = &path[end + 1..];
            if !rest.is_empty() && !rest.starts_with('/') {
                return None;
            }
            (path[1..end].to_string(), rest)
        } else {
            let end = path.find('/').unwrap_or(path.len());
            let key = &path[..end];
            if key.contains(['[', ']']) {
                return None;
            }
            let decoded = percent_encoding::percent_decode_str(key).decode_utf8_lossy();
            (decoded.into_owned(), &path[end..])
        };
        if key.is_empty() {
            return None;
        }
        keys.push(key);
        if rest.is_empty() {
            return Some(keys);
        }
        path = &rest[1..];
    }
    None
}

/// The relationships [`CloudMapFormat::follow_edges`] gives edges under,
/// which a walk's [`crate::FollowSpec::paths`] may name.
pub const EDGE_LABELS: &[&str] = &[
    "connections",
    "contains",
    "dependencies",
    "fork_of",
    "inputs",
    "instantiated",
    "instantiated_by",
    "instantiates",
    "mirror_of",
    "model",
    "moved_to",
    "references",
    "repository",
    "service",
    "source",
    "upstream_refs",
];

/// The edges [`CloudMapFormat::follow_edges`] collects.
#[derive(Default)]
struct Edges(Vec<Edge>);

impl Edges {
    /// `url` under `label`, and the bare repository of a `git:` one.
    fn url(&mut self, label: &'static str, url: Option<impl Into<String>>) {
        let Some(url) = url.map(Into::into).filter(|url| is_url(url)) else {
            return;
        };
        // matching CloudMapGraphWalker, which finds a `git:` url's
        // repository through the url itself
        if let Some(bare) = strip_git_fragment(&url) {
            self.0.push(Edge {
                label,
                key: bare,
                kind: EdgeKind::Implied,
            });
        }
        self.0.push(Edge {
            label,
            key: url,
            kind: EdgeKind::Key,
        });
    }

    /// The types an entry names without a URL, under `label`.
    fn types(&mut self, label: &'static str, types: Vec<NamedType>) {
        for named in types {
            self.0.push(Edge {
                label,
                key: named.name,
                kind: EdgeKind::Type { section: "/types" },
            });
        }
    }
}

/// Build an artifact URL from a repository key and a `contains` entry.
///
/// `Repository.contains` keys are repo-relative file paths (optionally
/// followed by `#<fragment>`); the artifact URL is derived by
/// URL-encoding the path and appending it to the repo URL with `#:`.
/// Mirrors `Repository.artifact_url()` in
/// `unfurl/tosca_plugins/cloudmap_defs.py`.
/// The record marker a writer sends when it maintains
/// `metadata.discovery.applied` itself.
const KEEP_APPLIED: &str = "unfurl.server.keep_applied";

fn escape_pointer(token: &str) -> String {
    token.replace('~', "~0").replace('/', "~1")
}

/// Fields that are one leaf however they're structured: a repository host's
/// refs, which change wholesale and aren't edited one at a time.
const WHOLE_FIELDS: [&str; 2] = ["branches", "tags"];
/// Fields whose members are each one leaf: one comparison per upstream.
const WHOLE_MEMBER_FIELDS: [&str; 1] = ["upstream_refs"];

/// Whether the value at `pointer` is one leaf however it's structured.
fn is_whole(pointer: &str) -> bool {
    WHOLE_FIELDS.contains(&pointer)
        || pointer.split_once('/').is_some_and(|(field, member)| {
            WHOLE_MEMBER_FIELDS.contains(&field) && !member.contains('/')
        })
}

/// The leaves of a record, by JSON pointer without the leading "/", as
/// `metadata.discovery.applied` names them: every value that isn't a
/// non-empty object -- so an array is one leaf, and so are the top-level
/// `branches` and `tags` and each entry of `upstream_refs` -- except
/// `metadata.discovery`.
///
/// Must match `field_pointers` in `unfurl/cloudmap/provenance.py`.
fn field_pointers(record: &serde_json::Value) -> BTreeMap<String, &serde_json::Value> {
    fn walk<'a>(
        value: &'a serde_json::Value,
        pointer: String,
        fields: &mut BTreeMap<String, &'a serde_json::Value>,
    ) {
        match value.as_object() {
            Some(members) if !members.is_empty() && !is_whole(&pointer) => {
                for (key, member) in members {
                    if pointer == "metadata" && key == "discovery" {
                        continue;
                    }
                    walk(member, format!("{pointer}/{}", escape_pointer(key)), fields);
                }
            }
            _ => {
                fields.insert(pointer, value);
            }
        }
    }
    let mut fields = BTreeMap::new();
    if let Some(record) = record.as_object() {
        for (key, value) in record {
            walk(value, escape_pointer(key), &mut fields);
        }
    }
    fields
}

/// Removes the fields `record` changes from `previous` from the
/// `metadata.applied` of each of its `metadata.discovery.sources` entries.
///
/// Must match `strip_applied` in `unfurl/cloudmap/provenance.py`.
fn strip_applied(previous: &serde_json::Value, record: &mut serde_json::Value) {
    let changed: BTreeSet<String> = {
        let before = field_pointers(previous);
        let after = field_pointers(record);
        before
            .keys()
            .chain(after.keys())
            .filter(|p| before.get(*p) != after.get(*p))
            .cloned()
            .collect()
    };
    if let Some(sources) = record
        .pointer_mut("/metadata/discovery/sources")
        .and_then(serde_json::Value::as_object_mut)
    {
        strip_entries(sources, &changed);
    }
}

/// Removes `changed` from the `applied` of each analysis in `sources`. An
/// analysis left with no keys keeps its entry, so the record doesn't read as
/// one analysis has never tracked.
fn strip_entries(
    sources: &mut serde_json::Map<String, serde_json::Value>,
    changed: &BTreeSet<String>,
) {
    for entry in sources.values_mut() {
        if let Some(applied) = entry
            .get_mut("applied")
            .and_then(serde_json::Value::as_array_mut)
        {
            applied.retain(|item| applied_pointer(item).is_none_or(|p| !changed.contains(p)));
        }
    }
}

/// The pointer an `applied` item names: the item itself, or the one key of
/// a map to the value it had.
///
/// Must match `applied_pointer` in `unfurl/tosca_plugins/cloudmap_defs.py`.
fn applied_pointer(item: &serde_json::Value) -> Option<&str> {
    match item {
        serde_json::Value::String(pointer) => Some(pointer),
        serde_json::Value::Object(old) => old.keys().next().map(String::as_str),
        _ => None,
    }
}

/// The type an analyzer's claim was under in the typed-URL `sources` of a
/// cloud map written before they were keyed by analyzer.
const OLD_CLAIM_TYPE: &str = "cloudmap.artifacts.CloudMapAnalyzer";

/// Whether the `sources` entry `entry` is an old analyzer claim. Must match
/// `is_old_claim` in `unfurl/tosca_plugins/cloudmap_defs.py`.
fn is_old_claim(entry: &serde_json::Value) -> bool {
    entry
        .as_object()
        .is_some_and(|entry| entry.contains_key(OLD_CLAIM_TYPE))
}

/// Drops from each record of the cloud map `document`, and its versions,
/// the `metadata.discovery` an older form of the format wrote: a top-level
/// `applied`, the analyzer claims among the `sources` and the `version` of a
/// `sources` entry. A `dependent:
/// true` becomes `"owners"`, and `false` is dropped. Must match
/// `drop_old_discovery` in `unfurl/cloudmap/db.py`.
fn drop_old_discovery(document: &mut serde_json::Value) {
    let Some(document) = document.as_object_mut() else {
        return;
    };
    for (section, records) in document.iter_mut() {
        let section = section.as_str();
        if !PATH_PREFIXES.contains(&section) || SINGLETON_SECTIONS.contains(&section) {
            continue;
        }
        if let Some(records) = records.as_object_mut() {
            records.values_mut().for_each(drop_old_record_discovery);
        }
    }
}

/// [`drop_old_discovery`] for one record and its versions.
fn drop_old_record_discovery(record: &mut serde_json::Value) {
    if let Some(discovery) = record
        .pointer_mut("/metadata/discovery")
        .and_then(serde_json::Value::as_object_mut)
    {
        discovery.remove("applied");
        match discovery.get("dependent") {
            Some(serde_json::Value::Bool(true)) => {
                discovery.insert("dependent".into(), "owners".into());
            }
            Some(serde_json::Value::Bool(false)) => {
                discovery.remove("dependent");
            }
            _ => {}
        }
        if let Some(sources) = discovery
            .get_mut("sources")
            .and_then(serde_json::Value::as_object_mut)
        {
            sources.retain(|_, entry| !is_old_claim(entry));
            for entry in sources.values_mut() {
                if let Some(entry) = entry.as_object_mut() {
                    entry.remove("version");
                }
            }
        }
    }
    if let Some(versions) = record
        .get_mut("versions")
        .and_then(serde_json::Value::as_object_mut)
    {
        versions.values_mut().for_each(drop_old_record_discovery);
    }
}

/// What only analysis sets in `metadata.discovery`. Must match
/// `strip_analysis_marks` in `unfurl/cloudmap/provenance.py`.
const ANALYSIS_MARKS: [&str; 1] = ["dependent"];

/// Removes [`ANALYSIS_MARKS`] from `record`, and `metadata.discovery` and
/// `metadata` if that leaves them empty.
fn strip_analysis_marks(record: &mut serde_json::Value) {
    let Some(record) = record.as_object_mut() else {
        return;
    };
    let Some(metadata) = record
        .get_mut("metadata")
        .and_then(serde_json::Value::as_object_mut)
    else {
        return;
    };
    let Some(discovery) = metadata
        .get_mut("discovery")
        .and_then(serde_json::Value::as_object_mut)
    else {
        return;
    };
    for mark in ANALYSIS_MARKS {
        discovery.remove(mark);
    }
    if discovery.is_empty() {
        metadata.remove("discovery");
    }
    if metadata.is_empty() {
        record.remove("metadata");
    }
}

fn derive_artifact_url(repo_url: &str, file_path: &str) -> String {
    // A `#<branch>:<path>` key is a file on a branch other than the default,
    // as `Repository.contains_key` makes them.
    let (revision, file_path) = match file_path.strip_prefix('#') {
        Some(rest) => rest.split_once(':').unwrap_or((rest, "")),
        None => ("", file_path),
    };
    // `quote()` in Python encodes `#` and most special chars; for the
    // small set of characters typically found in a repo file path
    // (alphanum + `/._-`), only `#` actually needs encoding here. The
    // walker is lenient — if the derived URL doesn't match any record,
    // `_walk_child` simply emits a missing-ref and moves on.
    let encoded = file_path.replace('#', "%23");
    format!("{repo_url}#{revision}:{encoded}")
}

/// JSON-pointer escape per RFC 6901 § 4: `~` → `~0`, `/` → `~1`.
/// Retained for callers that still need to construct external pointer
/// strings; the in-DB representation now stores keys verbatim, so this
/// helper is no longer used by the sync layer itself.
#[allow(dead_code)]
pub(crate) fn escape_pointer_segment(seg: &str) -> String {
    seg.replace('~', "~0").replace('/', "~1")
}

/// Operators a URI template expression can start with (RFC 6570 § 2.2). The
/// ones the RFC reserves for future extensions ("=,!@|") aren't valid in a
/// template, so an expression starting with one has no operator as far as this
/// is concerned.
const TEMPLATE_OPERATORS: &str = "+#./;?&";
/// Operators that set the same part of a url as the operator they are listed for.
const QUERY_OPERATORS: &[char] = &['?', '&'];
const FRAGMENT_OPERATORS: &[char] = &['#'];

/// Port of `has_uri_template` in `unfurl/tosca_plugins/cloudmap_defs.py`.
fn has_uri_template(s: &str) -> bool {
    match s.find('{') {
        Some(start) => s[start..].contains('}'),
        None => false,
    }
}

/// Split a URI template expression at the start of `s` into its operator (if
/// any) and its variable list, e.g. `"{?tag,digest}"` → `(Some('?'), "tag,digest")`.
///
/// Ports the `_URI_TEMPLATE_EXPRESSION.match()` call in `join_resource_url`.
fn leading_template_expression(s: &str) -> Option<(Option<char>, &str)> {
    let body = s.strip_prefix('{')?;
    let end = body.find('}')?;
    let body = &body[..end];
    match body.chars().next() {
        Some(operator) if TEMPLATE_OPERATORS.contains(operator) => {
            Some((Some(operator), &body[operator.len_utf8()..]))
        }
        _ => Some((None, body)),
    }
}

/// Port of `_split_url_parts` in `unfurl/tosca_plugins/cloudmap_defs.py`:
/// split `url` into the part before its query, its query and its fragment.
///
/// A "?" or "#" inside a URI template expression is part of the expression, not
/// a delimiter, so [`Url`] can't be used here.
fn split_url_parts(url: &str) -> (&str, &str, &str) {
    let fragment_at = fragment_start(url);
    let end = fragment_at.unwrap_or(url.len());
    let fragment = fragment_at.map_or("", |i| &url[i + 1..]);
    let head = &url[..end];
    match delimiter_start(head, '?') {
        Some(i) => (&head[..i], &head[i + 1..], fragment),
        None => (head, "", fragment),
    }
}

/// The offset of the "#" that starts `url`'s fragment, if it has one.
///
/// Ports `split_url_fragment` in `unfurl/util.py`.
fn fragment_start(url: &str) -> Option<usize> {
    delimiter_start(url, '#')
}

/// The offset of the first `delimiter` in `url` that isn't the operator of a
/// URI template expression.
///
/// An expression's operator is the character after its "{" (`{#var}`,
/// `{?var}`), so a delimiter there belongs to the expression.
fn delimiter_start(url: &str, delimiter: char) -> Option<usize> {
    url.char_indices()
        .find(|&(i, c)| c == delimiter && !url[..i].ends_with('{'))
        .map(|(i, _)| i)
}

/// The offset of a trailing URI template expression in `part` and its operator,
/// if `part` ends with one.
fn trailing_template(part: &str) -> Option<(usize, Option<char>)> {
    let start = part.rfind('{')?;
    let body = part.strip_suffix('}')?.get(start + 1..)?;
    if body.contains('{') || body.contains('}') {
        return None;
    }
    let operator = body
        .chars()
        .next()
        .filter(|c| TEMPLATE_OPERATORS.contains(*c));
    Some((start, operator))
}

/// Port of `_strip_trailing_template`: the offset of a trailing expression in
/// `part` whose operator sets the same part of a url, if there is one.
fn trailing_template_start(part: &str, operators: &[char]) -> Option<usize> {
    let (start, operator) = trailing_template(part)?;
    // an expression without an operator doesn't set a part of the url
    operators.contains(&operator?).then_some(start)
}

/// Port of `_join_template_url` in `unfurl/tosca_plugins/cloudmap_defs.py`:
/// merge a version key that starts with a URI template expression into `base_url`.
///
/// The expression's operator says which part of the base url the key sets: "?"
/// and "&" the query, "#" the fragment, and "/", ";" and "." the path. "+"
/// expands to reserved characters too, so the key can be a whole url and
/// doesn't say what part of the url it is; such a key is returned unchanged.
fn join_template_url(base_url: &str, join_url: &str, operator: char, varnames: &str) -> String {
    if operator == '+' {
        return join_url.to_string();
    }
    let (mut prefix, base_query, base_fragment) = split_url_parts(base_url);
    let mut query = base_query.to_string();
    let mut fragment = base_fragment;
    let mut join_url = join_url.to_string();

    if operator == '#' {
        fragment = "";
    } else if matches!(operator, '?' | '&') && !query.is_empty() && !has_uri_template(&query) {
        // Drop the parameters the expression sets, the way literal keys merge.
        let names: BTreeSet<&str> = varnames
            .split(',')
            .map(|name| name.split(':').next().unwrap_or(name).trim_end_matches('*'))
            .collect();
        let kept: Vec<(String, String)> = parse_qsl(&query)
            .into_iter()
            .filter(|(key, _)| !names.contains(key.as_str()))
            .collect();
        query = urlencode(&kept);
    }

    // A url has one query and one fragment, so an expression already setting
    // that part is replaced instead of appended to.
    if matches!(operator, '?' | '&' | '#') {
        let same_part = if operator == '#' {
            FRAGMENT_OPERATORS
        } else {
            QUERY_OPERATORS
        };
        if !query.is_empty() && operator != '#' {
            if let Some(start) = trailing_template_start(&query, same_part) {
                query.truncate(start);
            }
        } else if let Some(start) = trailing_template_start(prefix, same_part) {
            prefix = &prefix[..start];
        }
    }

    if matches!(operator, '?' | '&') {
        // A query string starts with "?" and continues with "&".
        let wanted = if query.is_empty() { '?' } else { '&' };
        if operator != wanted {
            join_url = format!("{{{wanted}{}", &join_url[1 + operator.len_utf8()..]);
        }
    }

    let mut joined = String::from(prefix);
    if matches!(operator, '/' | ';' | '.') {
        joined.push_str(&join_url); // a path segment, parameter or label
    }
    if !query.is_empty() {
        joined.push('?');
        joined.push_str(&query);
    }
    if matches!(operator, '?' | '&') {
        joined.push_str(&join_url);
    }
    if !fragment.is_empty() {
        joined.push('#');
        joined.push_str(fragment);
    }
    if operator == '#' {
        joined.push_str(&join_url);
    }
    joined
}

/// Port of `join_resource_url` in `unfurl/tosca_plugins/cloudmap_defs.py`
///
/// - If `base_url` has no scheme → return `join_url`.
/// - If `base_url` is `git://` and `join_url` has no scheme → use git-URL
///   join semantics (replace the fragment outright if `join_url` has
///   one; otherwise treat `join_url` as a revision and rebuild via
///   [`git_url_join`], ensuring the repo URL ends in `.git`).
/// - If `join_url` is absolute, or has neither fragment / query / `@` →
///   return `join_url`.
/// - Otherwise replace fragment, merge query, handle `@`-prefixed path.
pub(crate) fn join_resource_url(base_url: &str, join_url: &str) -> String {
    if join_url.is_empty() {
        return join_url.to_string();
    }
    if url_scheme(base_url).is_none() {
        // Python's `not url_scheme(base_url)` check.
        return join_url.to_string();
    }
    if let Some((Some(operator), varnames)) = leading_template_expression(join_url) {
        // The key is a URI template; its operator says what part of the url it
        // is. `Url` normalises away (and percent-encodes) expressions, so this
        // is merged textually. (The default operator is percent-encoded so it
        // expands to a single value, like a bare version key: fall through and
        // treat it as one.)
        return join_template_url(base_url, join_url, operator, varnames);
    }
    let Ok(base) = Url::parse(base_url) else {
        return join_url.to_string();
    };
    // Accept join URLs that the Python branch treats literally.
    let join_parsed = Url::parse(join_url).ok();

    let join_fragment = match &join_parsed {
        Some(j) => j.fragment().map(str::to_string),
        None => parse_fragment(join_url),
    };
    let join_query = match &join_parsed {
        Some(j) => j.query().map(str::to_string),
        None => parse_query(join_url),
    };
    let join_path = match &join_parsed {
        Some(j) => Some(j.path().to_string()),
        None => Some(strip_fragment_query(join_url)),
    };

    let join_has_at = join_path.as_deref().is_some_and(|p| p.contains('@'));
    let join_has_scheme = join_parsed.as_ref().is_some_and(|j| !j.scheme().is_empty());

    // Git-scheme special case (matches `cloudmap_defs.py:72-79`). When
    // the base is a `git://` URL and `join_url` carries no scheme of
    // its own, the join is interpreted through git-URL conventions.
    if base.scheme() == "git" && !join_has_scheme {
        let (mut repo_url, file_path, _revision) = split_git_url(base_url);
        if let Some(frag) = join_fragment.as_deref() {
            return format!("{repo_url}#{frag}");
        }
        // Treat `join_url` as a git ref (revision); ensure the repo URL
        // ends in `.git` so `git_url_join` produces a canonical key.
        if !repo_url.ends_with(".git") {
            repo_url.push_str(".git");
        }
        return git_url_join(&repo_url, &file_path, join_url);
    }

    // "absolute URL or a bare name without a purl version" → return as-is.
    if join_has_scheme {
        return join_url.to_string();
    }
    if join_fragment.is_none() && join_query.is_none() && !join_has_at {
        return join_url.to_string();
    }

    // Build replacement.
    let mut new_url = base.clone();

    if let Some(frag) = join_fragment.as_deref() {
        new_url.set_fragment(Some(frag));
    }

    if let Some(jq) = join_query.as_deref() {
        if let Some(bq) = base.query() {
            if jq.contains('=') {
                let base_pairs: Vec<(String, String)> = parse_qsl(bq);
                let join_pairs: Vec<(String, String)> = parse_qsl(jq);
                let join_keys: BTreeSet<String> =
                    join_pairs.iter().map(|(k, _)| k.clone()).collect();
                let mut merged: Vec<(String, String)> = base_pairs
                    .into_iter()
                    .filter(|(k, _)| !join_keys.contains(k))
                    .collect();
                merged.extend(join_pairs);
                new_url.set_query(Some(&urlencode(&merged)));
            } else {
                new_url.set_query(Some(jq));
            }
        } else {
            new_url.set_query(Some(jq));
        }
    }

    if let Some(jp) = join_path.as_deref() {
        if !jp.is_empty() {
            if let Some(rest) = jp.strip_prefix('@') {
                // Treat as PURL version: append to base path with @.
                let base_path = base.path();
                let cut = base_path.find('@').unwrap_or(base_path.len());
                let new_path = format!("{}@{}", &base_path[..cut], rest);
                set_path_preserving(&mut new_url, &new_path);
            } else {
                set_path_preserving(&mut new_url, jp);
            }
        }
    }

    new_url.to_string()
}

/// Port of `split_git_url` in `unfurl/repo.py:165` (restricted to
/// `git://` / `https://` URLs — the `git-local:` and `--`-flag handling
/// in Python isn't reachable from cloudmap data).
///
/// Splits a URL with a git-style fragment (`#[<revision>[~<commit>]][:<path>]`)
/// into `(repository_url_without_fragment, file_path, revision)`. The
/// commit suffix is dropped; the file path is percent-decoded.
fn split_git_url(url: &str) -> (String, String, String) {
    let Some(at) = fragment_start(url) else {
        return (url.to_string(), String::new(), String::new());
    };
    let (head, frag) = (&url[..at], &url[at + 1..]);
    let (rev_part, path_part) = match frag.split_once(':') {
        Some((r, p)) => (r.to_string(), p.to_string()),
        None => (frag.to_string(), String::new()),
    };
    let revision = match rev_part.split_once('~') {
        Some((r, _)) => r.to_string(),
        None => rev_part,
    };
    (head.to_string(), percent_decode(&path_part), revision)
}

/// Port of `git_url_join` in `unfurl/repo.py:173`. Builds a git-style
/// fragment from `(url, path, revision)`:
///
/// - revision + path → `url#revision:path`
/// - revision only → `url#revision`
/// - path only → `url#:path`
/// - neither → `url`
fn git_url_join(url: &str, path: &str, revision: &str) -> String {
    if !revision.is_empty() && !path.is_empty() {
        format!("{url}#{revision}:{path}")
    } else if !revision.is_empty() {
        format!("{url}#{revision}")
    } else if !path.is_empty() {
        format!("{url}#:{path}")
    } else {
        url.to_string()
    }
}

/// Decode `%xx` escapes in a path-like string (sufficient for git
/// `#:<path>` fragments — no `+` to space translation, no UTF-8 strict
/// validation). Matches Python's `unquote` for the inputs we care about.
fn percent_decode(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let (Some(h), Some(l)) = (hex_digit(bytes[i + 1]), hex_digit(bytes[i + 2])) {
                out.push((h << 4) | l);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn hex_digit(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

fn parse_fragment(s: &str) -> Option<String> {
    s.split_once('#').map(|(_, frag)| frag.to_string())
}

fn parse_query(s: &str) -> Option<String> {
    let head = s.split_once('#').map(|(h, _)| h).unwrap_or(s);
    head.split_once('?').map(|(_, q)| q.to_string())
}

fn strip_fragment_query(s: &str) -> String {
    let no_frag = s.split_once('#').map(|(h, _)| h).unwrap_or(s);
    let no_query = no_frag.split_once('?').map(|(h, _)| h).unwrap_or(no_frag);
    no_query.to_string()
}

fn parse_qsl(q: &str) -> Vec<(String, String)> {
    q.split('&')
        .filter(|s| !s.is_empty())
        .map(|pair| match pair.split_once('=') {
            Some((k, v)) => (k.to_string(), v.to_string()),
            None => (pair.to_string(), String::new()),
        })
        .collect()
}

fn urlencode(pairs: &[(String, String)]) -> String {
    // Python uses `urlencode(safe=":/@")`; the Python helper here only
    // produces the merged query, which is round-tripped as text. To
    // match the Python output the safe set is preserved verbatim.
    pairs
        .iter()
        .map(|(k, v)| {
            if v.is_empty() {
                k.clone()
            } else {
                format!("{}={}", k, v)
            }
        })
        .collect::<Vec<_>>()
        .join("&")
}

/// Set a URL's path while preserving the rest of the URL. `Url::set_path`
/// handles relative paths the way we want (it keeps host/scheme).
fn set_path_preserving(u: &mut Url, new_path: &str) {
    u.set_path(new_path);
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// Shared with `tests/test_cloudmap.py`, so the two implementations
    /// agree on which fields `metadata.discovery.applied` names.
    #[test]
    fn field_pointers_match_python() {
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../../../../tests/fixtures/field_pointers.json"
        ))
        .expect("fixture is json");
        let pointers: Vec<String> = field_pointers(&fixture["record"]).into_keys().collect();
        let expected: Vec<&str> = fixture["pointers"]
            .as_array()
            .expect("pointers")
            .iter()
            .filter_map(serde_json::Value::as_str)
            .collect();
        assert_eq!(pointers, expected);
    }

    #[test]
    fn writes_take_over_the_fields_they_change() {
        let previous = json!({
            "path": "p",
            "status": "active",
            "metadata": {
                "description": "old",
                "discovery": {"sources": {
                    "git://x/a.git#:a.py#A": {
                        "applied": ["metadata/description", {"status": "planned"}],
                        "last_changed": "2026-01-01T00:00:00Z",
                    },
                    "git://x/b.git#:b.py#B": {"applied": [{"status": null}]},
                }},
            },
        });
        let applied = |record: &serde_json::Value| {
            let sources = &record["metadata"]["discovery"]["sources"];
            (
                sources["git://x/a.git#:a.py#A"]["applied"].clone(),
                sources["git://x/b.git#:b.py#B"]["applied"].clone(),
            )
        };
        let changed = |description: &str| {
            let mut next = previous.clone();
            next["metadata"]["description"] = json!(description);
            next
        };

        let mut next = changed("edited");
        CloudMapFormat.prepare_write("/repositories", Some(&previous), &mut next);
        assert_eq!(
            applied(&next),
            (json!([{"status": "planned"}]), json!([{"status": null}]))
        );

        // a writer that maintains `applied` itself says so
        let mut kept = changed("edited");
        kept[KEEP_APPLIED] = json!(true);
        CloudMapFormat.prepare_write("/repositories", Some(&previous), &mut kept);
        assert!(kept.get(KEEP_APPLIED).is_none());
        assert_eq!(
            kept["metadata"]["discovery"],
            previous["metadata"]["discovery"]
        );

        // taking over every field leaves each analysis with none
        let mut all = changed("edited");
        all["status"] = json!("archived");
        CloudMapFormat.prepare_write("/repositories", Some(&previous), &mut all);
        assert_eq!(applied(&all), (json!([]), json!([])));
        assert_eq!(
            all["metadata"]["discovery"]["sources"]["git://x/a.git#:a.py#A"]["last_changed"],
            json!("2026-01-01T00:00:00Z")
        );

        // nothing to take over from a new record
        let mut created = changed("edited");
        CloudMapFormat.prepare_write("/repositories", None, &mut created);
        assert_eq!(
            created["metadata"]["discovery"],
            previous["metadata"]["discovery"]
        );
    }

    #[test]
    fn writes_strip_only_the_applied_of_each_entry() {
        let plain = json!({
            "https://github.com/o/r/pull/12": {
                "description": "renamed the title",
                "org.example.ticket": "T-1",
            },
            "https://api.example.com/x": null,
        });
        let previous = json!({
            "path": "p",
            "metadata": {
                "title": "old",
                "discovery": {"sources": {
                    "git://x/a.git#:a.py#A": {"applied": ["metadata/title"]},
                }},
            },
        });
        let mut next = previous.clone();
        next["metadata"]["title"] = json!("new");
        let sources = next["metadata"]["discovery"]["sources"]
            .as_object_mut()
            .expect("sources");
        sources.extend(plain.as_object().expect("plain").clone());
        // a hand-written entry with an `applied` of its own
        sources.insert(
            "https://github.com/o/r/pull/13".into(),
            json!({"applied": ["metadata/title"], "description": "set the title"}),
        );
        CloudMapFormat.prepare_write("/repositories", Some(&previous), &mut next);
        let mut expected = plain.as_object().expect("plain").clone();
        expected.insert("git://x/a.git#:a.py#A".into(), json!({"applied": []}));
        expected.insert(
            "https://github.com/o/r/pull/13".into(),
            json!({"applied": [], "description": "set the title"}),
        );
        assert_eq!(
            next["metadata"]["discovery"]["sources"],
            serde_json::Value::Object(expected)
        );
    }

    #[test]
    fn source_properties_are_declared_or_prefixed() {
        let record = |entry: serde_json::Value| {
            json!({
                "name": "r",
                "metadata": {"discovery": {"sources": {"https://e.com/pull/1": entry}}},
            })
        };
        for entry in [
            json!(null),
            json!({"description": "d", "type": {"org.example.Tracker": null}, "org.example.ticket": "T-1"}),
            json!({"applied": [], "type": {"cloudmap.artifacts.CloudMapAnalyzer": {"version": "1"}}}),
        ] {
            assert!(
                validate_record("repositories", &record(entry.clone())).is_none(),
                "{entry}"
            );
        }
        let err = validate_record("repositories", &record(json!({"ticket": "T-1"})))
            .expect("an unprefixed property is rejected");
        assert!(err.to_string().contains("ticket"), "{err}");
    }

    #[test]
    fn writes_clear_what_only_analysis_sets() {
        let previous = json!({
            "path": "p",
            "metadata": {"discovery": {"dependent": true}},
        });
        let edited = || {
            let mut next = previous.clone();
            next["path"] = json!("q");
            next
        };

        // a person's or the host's write
        let mut next = edited();
        CloudMapFormat.prepare_write("/repositories", Some(&previous), &mut next);
        assert!(next.get("metadata").is_none(), "nothing left empty: {next}");

        // analysis keeps it
        let mut kept = edited();
        kept[KEEP_APPLIED] = json!(true);
        CloudMapFormat.prepare_write("/repositories", Some(&previous), &mut kept);
        assert_eq!(
            kept["metadata"]["discovery"],
            previous["metadata"]["discovery"]
        );

        // a new record can't arrive claiming analysis created it
        let mut created = edited();
        created["metadata"]["discovery"]["sources"] = json!({"git://x/b.git": null});
        CloudMapFormat.prepare_write("/repositories", None, &mut created);
        assert_eq!(
            created["metadata"]["discovery"],
            json!({"sources": {"git://x/b.git": null}})
        );
    }

    #[test]
    fn reading_turns_an_old_dependent_into_owners() {
        let marked = |dependent: serde_json::Value| json!({"metadata": {"discovery": {"dependent": dependent}}});
        let mut document = json!({
            "kind": "CloudMap",
            "artifacts": {
                "pkg:generic/a": marked(json!(true)),
                "pkg:generic/b": marked(json!(false)),
                "pkg:generic/c": {
                    "metadata": {"discovery": {"dependent": "namespace"}},
                    "versions": {"v1": marked(json!(true))},
                },
            },
        });
        CloudMapFormat.prepare_read(&mut document);
        let dependent = |key: &str| {
            document["artifacts"][key]["metadata"]["discovery"]
                .get("dependent")
                .cloned()
        };
        assert_eq!(dependent("pkg:generic/a"), Some(json!("owners")));
        assert_eq!(dependent("pkg:generic/b"), None);
        assert_eq!(dependent("pkg:generic/c"), Some(json!("namespace")));
        assert_eq!(
            document["artifacts"]["pkg:generic/c"]["versions"]["v1"]["metadata"]["discovery"]
                ["dependent"],
            json!("owners")
        );
    }

    #[test]
    fn reading_drops_a_source_s_version() {
        let mut document = json!({
            "kind": "CloudMap",
            "artifacts": {
                "pkg:generic/a": {"metadata": {"discovery": {"sources": {
                    "git://x/a.git#:a.py#A": {"applied": ["metadata/title"], "version": "1"},
                    "https://api.example.com/x": null,
                }}}},
            },
        });
        CloudMapFormat.prepare_read(&mut document);
        assert_eq!(
            document["artifacts"]["pkg:generic/a"]["metadata"]["discovery"]["sources"],
            json!({
                "git://x/a.git#:a.py#A": {"applied": ["metadata/title"]},
                "https://api.example.com/x": null,
            })
        );
    }

    #[test]
    fn derive_artifact_url_for_branch_keys() {
        assert_eq!(
            derive_artifact_url("git://x/r.git", "ensemble-template.yaml#spec"),
            "git://x/r.git#:ensemble-template.yaml%23spec"
        );
        assert_eq!(
            derive_artifact_url("git://x/r.git", "#feature:ensemble/ensemble.yaml"),
            "git://x/r.git#feature:ensemble/ensemble.yaml"
        );
    }

    #[test]
    fn follow_repository_links() {
        let record = Record {
            id: 1,
            worktree_id: 1,
            file_path: "cloudmap.yaml".into(),
            path: "/repositories".into(),
            key: "git://example.com/old/repo.git".into(),
            commit_id: None,
            json: json!({
                "path": "old/repo",
                "fork_of": "git://example.com/upstream/repo.git",
                "status": "moved",
                "moved_to": "git://example.com/new/repo.git",
            }),
            deleted: false,
            version: 1,
            conflict: None,
        };
        assert_eq!(
            CloudMapFormat.follow(&record),
            [
                "git://example.com/new/repo.git",
                "git://example.com/upstream/repo.git",
            ]
        );
    }

    /// Every section this format claims must have a canonical field
    /// order, or records created through the API land in whatever order
    /// the database handed back. The generated table is keyed off the
    /// schema's own section list, so this is what catches a section
    /// being added to one and not the other.
    #[test]
    fn every_section_has_a_field_order() {
        for section in PATH_PREFIXES {
            assert!(
                !CloudMapFormat.field_order(section).is_empty(),
                "no field order generated for `{section}`"
            );
        }
        assert!(
            CloudMapFormat.field_order("apiVersion").is_empty(),
            "envelope keys are not record sections"
        );
        assert_eq!(
            CloudMapFormat.field_order(""),
            [
                "apiVersion",
                "kind",
                "metadata",
                "repositories",
                "artifacts",
                "components",
                "services",
                "instantiations",
                "types",
            ],
            "the document's sections, in the order CloudMapDB.save() writes them"
        );
    }

    /// Pins the generated order against the Python dataclasses, whose
    /// declaration order is what `CloudMapDB.save()` writes. The Python
    /// half of this pin is `test_dataclass_field_order_matches_schema`
    /// in `tests/test_cloudmap.py`; between them the schema, the
    /// dataclasses and this table can't drift apart. Deprecated properties
    /// (the repository's `git` and `notable`) come last and have no
    /// dataclass field.
    #[test]
    fn field_order_matches_the_python_dataclasses() {
        assert_eq!(
            CloudMapFormat.field_order("repositories"),
            [
                "path",
                "initial_revision",
                "name",
                "service",
                "protocols",
                "internal_id",
                "project_url",
                "metadata",
                "mirror_of",
                "fork_of",
                "private",
                "status",
                "moved_to",
                "default_branch",
                "branches",
                "tags",
                "upstream_refs",
                "contains",
                "git",
                "notable",
            ]
        );
        assert_eq!(
            CloudMapFormat.field_order("artifacts"),
            [
                "type",
                "contains",
                "references",
                "instantiates",
                "dependencies",
                "instantiated_by",
                "digest",
                "immutable",
                "status",
                "release_schedule",
                "metadata",
                "tags",
                "versions",
            ]
        );
        assert_eq!(
            CloudMapFormat.field_order("components"),
            [
                "type",
                "contains",
                "references",
                "instantiates",
                "dependencies",
                "instantiated_by",
                "metadata",
                "status",
                "versions",
            ]
        );
        assert_eq!(
            CloudMapFormat.field_order("types"),
            [
                "name",
                "kind",
                "source",
                "extends",
                "status",
                "model",
                "metadata",
                "properties",
                "contains",
                "references",
                "instantiates",
                "dependencies",
                "instantiated_by",
                "versions",
            ]
        );
    }

    #[test]
    fn join_uri_template_version_keys() {
        // "?" starts a query string, "&" continues one -- either way the
        // parameters the expression sets replace the base's, like literal
        // query keys do.
        let purl = "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest";
        let merged = "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo{&tag}";
        assert_eq!(join_resource_url(purl, "{?tag}"), merged);
        assert_eq!(join_resource_url(purl, "{&tag}"), merged);
        assert_eq!(
            join_resource_url("pkg:oci/name?tag=base1&tag=base2&keep=yes", "{?tag,digest}"),
            "pkg:oci/name?keep=yes{&tag,digest}"
        );
        assert_eq!(
            join_resource_url("https://example.com/app", "{?tag}"),
            "https://example.com/app{?tag}"
        );
        assert_eq!(
            join_resource_url("https://example.com/app?a=1#frag", "{?tag}"),
            "https://example.com/app?a=1{&tag}#frag"
        );
        // A url has one query and one fragment, so an expression setting the
        // same part of the base is replaced, not appended to.
        assert_eq!(
            join_resource_url("https://example.com/app{?tag,digest}", "{?tag}"),
            "https://example.com/app{?tag}"
        );
        assert_eq!(
            join_resource_url("https://example.com/app?a=1{&tag}", "{?tag}"),
            "https://example.com/app?a=1{&tag}"
        );
        assert_eq!(
            join_resource_url("https://example.com/app{#version}", "{#v2}"),
            "https://example.com/app{#v2}"
        );
        // "#" is the fragment, "/", ";" and "." extend the path.
        assert_eq!(
            join_resource_url("https://example.com/app#v1", "{#version}"),
            "https://example.com/app{#version}"
        );
        assert_eq!(
            join_resource_url("git://x.com/r.git", "{#branch}"),
            "git://x.com/r.git{#branch}"
        );
        assert_eq!(
            join_resource_url("https://example.com/app?a=1", "{/segment}"),
            "https://example.com/app{/segment}?a=1"
        );
        assert_eq!(
            join_resource_url("https://example.com/app", "{;matrix}"),
            "https://example.com/app{;matrix}"
        );
        assert_eq!(
            join_resource_url("https://example.com/app", "{.label}"),
            "https://example.com/app{.label}"
        );
        // "+" can expand into a whole url, so the key is used as-is.
        assert_eq!(
            join_resource_url("https://example.com/app", "{+urlvar}"),
            "{+urlvar}"
        );
        assert_eq!(
            join_resource_url("git://a.com/x.git", "{+urlvar}"),
            "{+urlvar}"
        );
        // The default operator expands to a single percent-encoded value, so
        // the key is merged like a bare version key: a git ref for a git url,
        // else as-is.
        assert_eq!(
            join_resource_url("https://example.com/app", "{version}"),
            "{version}"
        );
        assert_eq!(
            join_resource_url("git://a.com/x.git", "{version}"),
            "git://a.com/x.git#{version}"
        );
        // The operators RFC 6570 reserves aren't valid, so those keys are plain too.
        assert_eq!(
            join_resource_url("git://a.com/x.git", "{=var}"),
            "git://a.com/x.git#{=var}"
        );
        assert_eq!(
            join_resource_url("https://example.com/app", "{,var}"),
            "{,var}"
        );
        // A templated base isn't parsed as a url, so it survives verbatim.
        assert_eq!(
            join_resource_url("https://example.com/{v}/app", "{?tag}"),
            "https://example.com/{v}/app{?tag}"
        );
    }

    #[test]
    fn join_at_version() {
        // `("git://x.git", "@v1") → "git://x.git@v1"` per the plan.
        let got = join_resource_url("git://x.git/", "@v1");
        // url crate normalises trailing slash; the join semantics we
        // care about is that `@v1` is appended to the base path.
        assert!(got.ends_with("@v1"), "got: {}", got);
    }

    #[test]
    fn join_no_scheme_returns_join() {
        assert_eq!(join_resource_url("x", "y"), "y");
    }

    #[test]
    fn join_absolute_returns_join() {
        assert_eq!(
            join_resource_url("git://a.com/", "https://b.com/"),
            "https://b.com/"
        );
    }

    #[test]
    fn join_bare_name_git_treats_as_revision() {
        // Matches `cloudmap_defs.py:72-79`: a bare join under a
        // `git://` base is interpreted as a git revision, so the
        // result is `<repo>.git#<revision>` (the `.git` suffix is
        // added when missing).
        assert_eq!(
            join_resource_url("git://a.com/x", "bare"),
            "git://a.com/x.git#bare",
        );
        // `.git` already present → not re-added.
        assert_eq!(
            join_resource_url("git://a.com/x.git", "v1.0"),
            "git://a.com/x.git#v1.0",
        );
    }

    #[test]
    fn join_git_with_fragment_replaces_fragment() {
        // `cloudmap_defs.py:74-75`: a join with a `#fragment` under a
        // `git://` base replaces the base's fragment outright.
        assert_eq!(
            join_resource_url("git://a.com/x.git#main:foo", "#v2"),
            "git://a.com/x.git#v2",
        );
    }

    #[test]
    fn join_git_with_revision_and_path() {
        // Base has a `#:path` fragment; bare join overlays the revision.
        assert_eq!(
            join_resource_url("git://a.com/x.git#:foo/bar", "v1.0"),
            "git://a.com/x.git#v1.0:foo/bar",
        );
    }

    #[test]
    fn join_non_git_bare_name_returns_join() {
        // Non-git bases keep the original "bare name → as-is" semantics.
        assert_eq!(join_resource_url("https://a.com/x", "bare"), "bare",);
    }

    #[test]
    fn split_git_url_round_trip() {
        let (u, p, r) = split_git_url("git://a.com/x.git#main:src/foo");
        assert_eq!(
            (u.as_str(), p.as_str(), r.as_str()),
            ("git://a.com/x.git", "src/foo", "main")
        );
        let (u, p, r) = split_git_url("git://a.com/x.git#:src/foo");
        assert_eq!(
            (u.as_str(), p.as_str(), r.as_str()),
            ("git://a.com/x.git", "src/foo", "")
        );
        // Commit suffix is dropped (matches Python's split_git_url which
        // returns only the first three elements of split_git_url_with_commit).
        let (u, p, r) = split_git_url("git://a.com/x.git#main~abc123:src");
        assert_eq!(
            (u.as_str(), p.as_str(), r.as_str()),
            ("git://a.com/x.git", "src", "main")
        );
        let (u, p, r) = split_git_url("git://a.com/x.git");
        assert_eq!(
            (u.as_str(), p.as_str(), r.as_str()),
            ("git://a.com/x.git", "", "")
        );
        // Percent-decoded path.
        let (_, p, _) = split_git_url("git://a.com/x.git#:foo%23bar");
        assert_eq!(p, "foo#bar");
    }

    #[test]
    fn is_url_predicate() {
        assert!(is_url("git://x"));
        assert!(is_url("https://x"));
        assert!(is_url("pkg:oci/odoo"));
        assert!(is_url("git+https://x"));
        assert!(!is_url("just-a-name"));
        assert!(!is_url(""));
        // type names contain ':' (namespace) but the prefix is not a scheme
        assert!(!is_url("WebApp@unfurl.cloud/onecommons/std:generic_types"));
        assert!(!is_url("software.Nginx"));
        // a leading ':' or non-alpha scheme start is not a url
        assert!(!is_url(":foo"));
        assert!(!is_url("1abc:foo"));
        // a URI template can expand into a url (Python's is_label agrees:
        // these keys aren't labels, so they are urls)
        assert!(is_url("{+urlvar}"));
        assert!(is_url("docker.io/{name}"));
        assert!(is_url("{version}"));
        assert!(!is_url("v1.0"));
    }

    #[test]
    fn git_fragment_ignores_uri_templates() {
        // a "#" inside an expression is part of the expression, not the fragment
        let (u, p, r) = split_git_url("git://a.com/x.git{#ref}");
        assert_eq!(
            (u.as_str(), p.as_str(), r.as_str()),
            ("git://a.com/x.git{#ref}", "", "")
        );
        let (u, p, r) = split_git_url("git://a.com/x.git#{+ref}:src/{name}");
        assert_eq!(
            (u.as_str(), p.as_str(), r.as_str()),
            ("git://a.com/x.git", "src/{name}", "{+ref}")
        );
        assert_eq!(strip_git_fragment("git://a.com/x.git{#ref}"), None);
        // an expression can expand into the ".git" suffix, so it isn't added
        assert_eq!(
            strip_git_fragment("git://a.com/x{#ref}#v1.0:."),
            Some("git://a.com/x{#ref}".to_string())
        );
    }

    #[test]
    fn cloudmap_is_format() {
        let f = CloudMapFormat;
        assert!(f.is_format(&json!({"kind":"CloudMap"})));
        assert!(!f.is_format(&json!({"kind":"Other"})));
        assert!(!f.is_format(&json!({})));
    }

    #[test]
    fn strip_git_fragment_normalises_to_dot_git() {
        // .git suffix is preserved when present.
        assert_eq!(
            strip_git_fragment("git://unfurl.cloud/x/y.git#v1.0:."),
            Some("git://unfurl.cloud/x/y.git".to_string()),
        );
        // .git suffix is appended when missing.
        assert_eq!(
            strip_git_fragment("git://unfurl.cloud/x/y#v1.0:."),
            Some("git://unfurl.cloud/x/y.git".to_string()),
        );
        // No fragment → no strip.
        assert_eq!(strip_git_fragment("git://unfurl.cloud/x/y.git"), None);
        // Non-git URLs are not normalised.
        assert_eq!(strip_git_fragment("https://example.com/x#frag"), None,);
        assert_eq!(strip_git_fragment("pkg:oci/x?repo=y&tag=z"), None);
    }

    #[test]
    fn pointer_escape_round_trip() {
        // The escape helpers are retained even though the sync layer
        // no longer escapes record keys: keys are stored verbatim in
        // the dedicated `key` column.
        let raw = "git://example.com/x.git";
        let esc = escape_pointer_segment(raw);
        assert_eq!(esc, "git:~1~1example.com~1x.git");
        let back = CloudMapFormat::unescape_pointer_segment(&esc);
        assert_eq!(back, raw);
    }

    /// One minimal valid record for each section of records.
    fn minimal_records() -> [(&'static str, &'static str, serde_json::Value); 6] {
        [
            (
                "repositories",
                "git://example.com/org/repo.git",
                json!({"path": "org/repo"}),
            ),
            (
                "artifacts",
                "pkg:npm/example",
                json!({"digest": "sha256:0"}),
            ),
            (
                "components",
                "label@example.com",
                json!({"status": "production"}),
            ),
            (
                "services",
                "https://svc.example.com",
                json!({"access": "public"}),
            ),
            (
                "instantiations",
                "https://ci.example.com/run/1",
                json!({"revision": "abc"}),
            ),
            (
                "types",
                "Thing@example.com",
                json!({"name": "Thing@example.com", "kind": "component"}),
            ),
        ]
    }

    fn validate_one(section: &str, key: &str, record: serde_json::Value) -> Validation {
        let mut doc = CloudMapFormat.new_document();
        doc[section] = json!({ key: record });
        CloudMapFormat.validate_document(&doc)
    }

    #[test]
    fn custom_properties_with_an_authority_are_accepted() {
        for (section, key, mut record) in minimal_records() {
            record["org.foo.custom-property"] = json!({"any": ["value"]});
            let v = validate_one(section, key, record);
            assert!(v.fatal.is_empty(), "{section}: {:?}", v.fatal);
            assert!(v.errors.is_empty(), "{section}: {:?}", v.errors);
        }
    }

    /// Asserts `v` accepted the record if `accepted`, else that it rejected
    /// it naming `name`.
    fn assert_judged(v: &Validation, accepted: bool, name: &str, what: &str) {
        assert!(v.fatal.is_empty(), "{what}: {:?}", v.fatal);
        if accepted {
            assert!(v.errors.is_empty(), "{what}: {:?}", v.errors);
        } else {
            let errors = format!("{:?}", v.errors);
            assert!(errors.contains(name), "{what} accepted {name:?}: {errors}");
        }
    }

    /// A URL python's `validate_url` would refuse, with whitespace in it,
    /// is refused, in a field or as a key of a map keyed by URL.
    #[test]
    fn a_url_with_whitespace_is_refused() {
        let repo = "git://example.com/x.git";
        let cases = [
            (
                "repositories",
                repo,
                json!({ "project_url": "https://example.com/a b" }),
                "project_url",
            ),
            (
                "repositories",
                repo,
                json!({ "metadata": { "homepage_url": "a b" } }),
                "homepage_url",
            ),
            (
                "repositories",
                repo,
                json!({ "upstream_refs": { "git://example.com/a b.git": {} } }),
                "upstream_refs",
            ),
            (
                "instantiations",
                "https://example.com/i",
                json!({ "source": "x y" }),
                "source",
            ),
            (
                "types",
                "T@example.com/x",
                json!({ "kind": "component", "model": "x y" }),
                "model",
            ),
            (
                "services",
                "https://example.com/s",
                json!({ "policies": { "privacy_policy": "x y" } }),
                "privacy_policy",
            ),
        ];
        for (section, key, record, name) in cases {
            let mut clean = record.clone();
            let text = clean.to_string().replace(' ', "");
            clean = serde_json::from_str(&text).expect("json");
            assert_judged(&validate_one(section, key, clean), true, name, section);
            assert_judged(&validate_one(section, key, record), false, name, section);
        }
        let tab = json!({ "project_url": "https://example.com/a\tb" });
        assert_judged(
            &validate_one("repositories", repo, tab),
            false,
            "project_url",
            "a tab",
        );
    }

    #[test]
    fn metadata_takes_only_its_own_kinds_keys() {
        let every: &[&str] = &[
            "repositories",
            "artifacts",
            "components",
            "services",
            "instantiations",
            "types",
        ];
        let cases: [(&str, serde_json::Value, &[&str]); 5] = [
            ("title", json!("t"), every),
            ("org.foo.custom-property", json!(1), every),
            ("bogus", json!(1), &[]),
            ("license_url", json!("u"), &["repositories"]),
            ("platforms", json!([{"os": "linux"}]), &["artifacts"]),
        ];
        for (name, value, accepted_by) in &cases {
            for (section, key, mut record) in minimal_records() {
                record["metadata"] = json!({});
                record["metadata"][*name] = value.clone();
                let v = validate_one(section, key, record);
                assert_judged(&v, accepted_by.contains(&section), name, section);
            }
        }
    }

    #[test]
    fn a_versions_metadata_is_checked() {
        let record = json!({
            "status": "production",
            "versions": {"v1": {"metadata": {"license_url": "u"}}}
        });
        let v = validate_one("components", "label@example.com", record);
        assert_judged(&v, false, "license_url", "components");
    }

    #[test]
    fn the_documents_metadata_takes_only_shared_keys() {
        for (name, accepted) in [
            ("title", true),
            ("org.foo.custom-property", true),
            ("bogus", false),
            ("license_url", false),
        ] {
            let mut doc = CloudMapFormat.new_document();
            doc["metadata"] = json!({});
            doc["metadata"][name] = json!("x");
            let v = CloudMapFormat.validate_document(&doc);
            assert_judged(&v, accepted, name, "the document");
        }
    }

    #[test]
    fn custom_properties_without_an_authority_are_rejected() {
        for (section, key, record) in minimal_records() {
            for unqualified in ["custom-property", "foo.custom-property"] {
                let mut record = record.clone();
                record[unqualified] = json!(1);
                let v = validate_one(section, key, record);
                assert!(
                    v.errors
                        .contains_key(&(section.to_string(), Some(key.to_string()))),
                    "{section} accepted {unqualified:?}"
                );
            }
        }
    }

    #[test]
    fn property_names_are_checked_in_versions() {
        let version = |name: &str| json!({"versions": {"v1": {"digest": "d", name: 1}}});
        let ok = validate_one("artifacts", "pkg:npm/example", version("org.foo.bar"));
        assert!(ok.errors.is_empty(), "{:?}", ok.errors);
        let bad = validate_one("artifacts", "pkg:npm/example", version("bogus"));
        let err = bad
            .errors
            .get(&("artifacts".to_string(), Some("pkg:npm/example".to_string())))
            .expect("rejected");
        assert!(err.to_string().contains("versions.v1"), "{err}");
    }

    #[test]
    fn a_type_version_is_an_alias_of_its_name() {
        let name = "ContainerImage@github.com/onecommons/unfurl:tosca_plugins/artifacts.py";
        let record = Record {
            id: 1,
            worktree_id: 1,
            file_path: "cloudmap.yaml".into(),
            path: "/types".into(),
            key: name.into(),
            commit_id: None,
            json: json!({"kind": "artifact", "versions": {"#v1": {}}}),
            deleted: false,
            version: 1,
            conflict: None,
        };
        assert_eq!(
            CloudMapFormat.find_alias(&record),
            [("/types".to_string(), format!("{name}#v1"))]
        );
    }

    #[test]
    fn an_artifact_follows_its_own_repository() {
        let artifact = |key: &str| Record {
            id: 1,
            worktree_id: 1,
            file_path: "cloudmap.yaml".into(),
            path: "/artifacts".into(),
            key: key.into(),
            commit_id: None,
            json: json!({}),
            deleted: false,
            version: 1,
            conflict: None,
        };
        assert_eq!(
            CloudMapFormat.follow(&artifact("git://example.com/org/repo#:dir/file.yaml")),
            ["git://example.com/org/repo.git"]
        );
        assert!(CloudMapFormat
            .follow(&artifact("pkg:npm/example"))
            .is_empty());
    }

    #[test]
    fn follow_edges_name_their_relationships_and_types() {
        let record = Record {
            id: 1,
            worktree_id: 1,
            file_path: "cloudmap.yaml".into(),
            path: "/artifacts".into(),
            key: "git://example.com/org/app.git#:ensemble-template.yaml".into(),
            commit_id: None,
            json: json!({
                "instantiates": {"the_app": {"App@example.com/org/app": null}},
                "references": {"pkg:oci/app": null},
            }),
            deleted: false,
            version: 1,
            conflict: None,
        };
        let edges = CloudMapFormat.follow_edges(&record);
        let edge = |label, key: &str, kind| Edge {
            label,
            key: key.to_string(),
            kind,
        };
        let section = "/types";
        for expected in [
            edge(
                "instantiates",
                "App@example.com/org/app",
                EdgeKind::Type { section },
            ),
            edge("references", "pkg:oci/app", EdgeKind::Key),
            edge("repository", "git://example.com/org/app.git", EdgeKind::Key),
        ] {
            assert!(edges.contains(&expected), "{expected:?} in {edges:?}");
        }
        // a walk naming no relationships takes no types
        assert_eq!(
            CloudMapFormat.follow(&record),
            ["git://example.com/org/app.git", "pkg:oci/app"]
        );
    }

    #[test]
    fn follow_reads_a_record_with_custom_properties() {
        let record = Record {
            id: 1,
            worktree_id: 1,
            file_path: "cloudmap.yaml".into(),
            path: "/artifacts".into(),
            key: "pkg:npm/example".into(),
            commit_id: None,
            json: json!({
                "contains": {"https://example.com/inner": null},
                "org.foo.custom-property": 1,
            }),
            deleted: false,
            version: 1,
            conflict: None,
        };
        assert_eq!(
            CloudMapFormat.follow(&record),
            ["https://example.com/inner"]
        );
    }

    fn graph_record(path: &str, key: &str, json: serde_json::Value) -> Record {
        Record {
            id: 1,
            worktree_id: 1,
            file_path: "cloudmap.yaml".into(),
            path: path.into(),
            key: key.into(),
            commit_id: None,
            json,
            deleted: false,
            version: 1,
            conflict: None,
        }
    }

    fn entry(relationship: &'static str, item: GraphItem) -> GraphEntry {
        GraphEntry { relationship, item }
    }

    fn url(url: &str, types: &[(&str, serde_json::Value)]) -> GraphItem {
        GraphItem::Url {
            url: url.into(),
            types: named(types),
            upstream: None,
        }
    }

    fn named(types: &[(&str, serde_json::Value)]) -> Vec<NamedType> {
        types
            .iter()
            .map(|(name, constraints)| NamedType {
                name: name.to_string(),
                constraints: constraints.as_object().cloned(),
            })
            .collect()
    }

    #[test]
    fn graph_entries_read_typed_urls_as_python_does() {
        let record = graph_record(
            "/artifacts",
            "git://example.com/org/app.git#:ensemble.yaml",
            json!({
                "references": {
                    "pkg:oci/app": {"cloudmap.artifacts.Image": {"version": "1"}},
                    "the_db": {"Db@example.com/types": {"version": "2"}, "metadata": null},
                    "mirrors": {"https://a.example/x": null, "https://b.example/y": {"T": null}},
                    "just_a_label": null,
                    "dir/file.yaml": {"T2": null},
                },
                "contains": {"git://example.com/org/app.git#:dir/x.yaml": {"cloudmap.artifacts.File": {}}},
            }),
        );
        if let Some(err) = check_record_type("artifacts", &record.json) {
            panic!("the record doesn't fit: {err:?}");
        }
        assert_eq!(
            CloudMapFormat::graph_entries(&record),
            [
                entry(
                    "contains",
                    url(
                        "git://example.com/org/app.git#:dir/x.yaml",
                        &[("cloudmap.artifacts.File", json!(null))]
                    )
                ),
                entry(
                    "references",
                    url(
                        "pkg:oci/app",
                        &[("cloudmap.artifacts.Image", json!({"version": "1"}))]
                    )
                ),
                entry(
                    "references",
                    GraphItem::Types {
                        label: "the_db".into(),
                        types: named(&[("Db@example.com/types", json!({"version": "2"}))]),
                    }
                ),
                entry("references", url("https://a.example/x", &[])),
                entry(
                    "references",
                    url("https://b.example/y", &[("T", json!(null))])
                ),
                entry("references", GraphItem::Label("just_a_label".into())),
                entry("references", url("dir/file.yaml", &[("T2", json!(null))])),
                entry("repository", url("git://example.com/org/app.git", &[])),
            ]
        );
    }

    #[test]
    fn graph_entries_of_a_repository_and_a_type() {
        let key = "git://example.com/org/app.git";
        let repository = graph_record(
            "/repositories",
            key,
            json!({
                "git": key,
                "contains": {"dir/x.yaml": {"cloudmap.artifacts.File": null}},
                "fork_of": "git://example.com/other/app.git",
                "moved_to": "",
            }),
        );
        assert_eq!(
            CloudMapFormat::graph_entries(&repository),
            [
                entry(
                    "contains",
                    url(
                        &derive_artifact_url(key, "dir/x.yaml"),
                        &[("cloudmap.artifacts.File", json!(null))]
                    )
                ),
                entry("fork_of", url("git://example.com/other/app.git", &[])),
            ]
        );
        let name = "App@example.com/org/app";
        let ty = graph_record(
            "/types",
            name,
            json!({
                "name": name,
                "kind": "component",
                "extends": [name, "Base@example.com/types", "Root@example.com/types"],
                "source": "git://example.com/org/app.git#:app.py",
            }),
        );
        assert_eq!(
            CloudMapFormat::graph_entries(&ty),
            [
                entry("extends", GraphItem::Label("Base@example.com/types".into())),
                entry("source", url("git://example.com/org/app.git#:app.py", &[])),
            ]
        );
    }

    #[test]
    fn graph_entries_lead_to_each_upstream_with_its_summary() {
        let key = "git:///home/me/app";
        let upstream = "git://example.com/org/app.git";
        let entry_refs = json!({"branches": {"trunk": {"status": "ahead", "ahead": 1}}});
        let repository = graph_record(
            "/repositories",
            key,
            json!({
                "default_branch": "trunk",
                "fork_of": upstream,
                "upstream_refs": {upstream: entry_refs, "git://example.com/other.git": {}},
            }),
        );
        if let Some(err) = check_record_type("repositories", &repository.json) {
            panic!("the record doesn't fit: {err:?}");
        }
        let upstream_entry = |url: &str, label: &str, refs: serde_json::Value| {
            entry(
                "upstream_refs",
                GraphItem::Url {
                    url: url.into(),
                    types: Vec::new(),
                    upstream: Some(Upstream {
                        label: label.into(),
                        refs,
                    }),
                },
            )
        };
        assert_eq!(
            CloudMapFormat::graph_entries(&repository),
            [
                entry("fork_of", url(upstream, &[])),
                upstream_entry(upstream, "trunk: ahead 1", entry_refs),
                upstream_entry("git://example.com/other.git", "up to date", json!({})),
            ]
        );
        let followed: Vec<_> = CloudMapFormat
            .follow_edges(&repository)
            .into_iter()
            .filter(|edge| edge.label == "upstream_refs")
            .map(|edge| edge.key)
            .collect();
        assert_eq!(followed, [upstream, "git://example.com/other.git"]);
        assert!(EDGE_LABELS.contains(&"upstream_refs"));
    }

    #[test]
    fn an_upstream_label_gives_the_default_branch_and_counts_the_rest() {
        let label = |refs: serde_json::Value| upstream_label(&refs, "main");
        let state = |status: &str| json!({"status": status});
        assert_eq!(label(json!({})), "up to date");
        assert_eq!(
            label(json!({"branches": {"main": {"status": "behind", "behind": 2}}})),
            "main: behind 2"
        );
        assert_eq!(
            label(json!({"branches": {"main": {"status": "diverged", "ahead": 1, "behind": 3}}})),
            "main: diverged (ahead 1, behind 3)"
        );
        // without its counts, a status is shown alone
        assert_eq!(
            label(json!({"branches": {"main": state("diverged")}})),
            "main: diverged"
        );
        assert_eq!(
            label(json!({"branches": {"main": state("missing")}})),
            "main: missing"
        );
        assert_eq!(
            label(json!({
                "branches": {
                    "main": {"status": "diverged", "ahead": 1, "behind": 3},
                    "b": state("ahead"), "a": state("ahead"), "c": state("diverged"),
                    "d": state("identical"),
                },
                "tags": {
                    "v1": state("missing"), "v2": state("missing"), "v3": state("missing"),
                    "v4": state("missing"), "v5": state("missing"), "v6": state("unknown"),
                },
            })),
            "main: diverged (ahead 1, behind 3); 2 branches ahead; 1 branch diverged; \
             5 tags missing; 1 tag unknown"
        );
        // the default branch absent, or identical: only the counts
        assert_eq!(
            label(json!({"branches": {"dev": state("unrelated"), "main": state("identical")}})),
            "1 branch unrelated"
        );
        assert_eq!(
            upstream_label(&json!({"branches": {"main": state("differs")}}), "trunk"),
            "1 branch differs"
        );
    }

    #[test]
    fn graph_entries_skip_a_record_that_doesnt_fit_its_type() {
        let record = graph_record(
            "/artifacts",
            "git://example.com/org/app.git#:ensemble.yaml",
            json!({"references": {"pkg:oci/app": null}, "contains": 5}),
        );
        assert_eq!(
            CloudMapFormat::graph_entries(&record),
            [entry(
                "repository",
                url("git://example.com/org/app.git", &[])
            )]
        );
    }

    #[test]
    fn a_version_is_a_record_with_its_parents_type() {
        let parent = graph_record(
            "/artifacts",
            "pkg:npm/lib",
            json!({
                "type": {"cloudmap.artifacts.unfurl.Package": null},
                "org.example.note": "kept",
                "versions": {
                    "@1.0": {"references": {"https://example.com/nowhere": null}},
                    "@2.0": {"type": {"cloudmap.artifacts.Other": null}},
                    "@3.0": null,
                },
            }),
        );
        let versions = CloudMapFormat::version_records(&parent);
        let keys: Vec<&str> = versions.iter().map(|r| r.key.as_str()).collect();
        assert_eq!(keys, ["pkg:npm/lib@1.0", "pkg:npm/lib@2.0"]);
        assert_eq!(
            versions[0].json,
            json!({
                "org.example.note": "kept",
                "references": {"https://example.com/nowhere": null},
                "type": {"cloudmap.artifacts.unfurl.Package": null},
            })
        );
        // a version fits its section's type, so it has entries of its own
        assert_eq!(
            CloudMapFormat::graph_entries(&versions[0])[0],
            entry("references", url("https://example.com/nowhere", &[]))
        );
        let names = |record: &Record| -> Vec<String> {
            CloudMapFormat::record_types(record)
                .into_iter()
                .map(|t| t.name)
                .collect()
        };
        assert_eq!(names(&versions[1]), ["cloudmap.artifacts.Other"]);

        // repositories and types have neither versions as records nor a
        // type reference
        let repository = graph_record(
            "/repositories",
            "git://example.com/org/lib.git",
            json!({"type": {"T": null}, "versions": {"v1": {}}}),
        );
        assert!(CloudMapFormat::version_records(&repository).is_empty());
        assert!(names(&repository).is_empty());
        let shorthand = graph_record("/services", "https://x", json!({"type": "App"}));
        assert_eq!(names(&shorthand), ["App"]);
    }

    #[test]
    fn graph_fields_are_schema_fields() {
        for (section, fields) in GRAPH_FIELDS {
            let declared = CloudMapFormat.field_order(section);
            for (name, _) in *fields {
                assert!(declared.contains(name), "{section}: {name}");
                assert!(
                    *name == "extends" || EDGE_LABELS.contains(name),
                    "{section}: {name}"
                );
            }
        }
    }

    /// The cases of `test_normalize_url` in `tests/test_cloudmap.py`, and
    /// how Python's `unquote` decodes a key.
    #[test]
    fn record_references_read_as_python_reads_them() {
        /// The cloudmap url, key and path a reference splits into.
        type Split = (&'static str, &'static str, &'static [&'static str]);
        let cases: &[(&str, &str, Split)] = &[
            (
                "#/services/https:~1~1example.com~1",
                "services",
                ("", "https://example.com/", &[]),
            ),
            ("#/artifacts/foo", "services", ("", "#/artifacts/foo", &[])),
            ("#/services/blah/blah", "services", ("", "blah", &["blah"])),
            (
                "#/services/blah/a~1b/c",
                "services",
                ("", "blah", &["a/b", "c"]),
            ),
            ("#/services/", "services", ("", "", &[])),
            (
                "service:https://example.com/",
                "services",
                ("", "https://example.com/", &[]),
            ),
            (
                "instantiation:https:foo.com/path#version",
                "instantiations",
                ("", "https:foo.com/path#version", &[]),
            ),
            (
                "type:Odoo@unfurl.cloud/onecommons/blueprints/odoo",
                "types",
                ("", "Odoo@unfurl.cloud/onecommons/blueprints/odoo", &[]),
            ),
            (
                "artifact:pkg:oci:docker.io/library/nginx",
                "artifacts",
                ("", "pkg:oci:docker.io/library/nginx", &[]),
            ),
            (
                "artifact:git://example.com/foo.git#:ensemble-template.yaml%23spec/service_template",
                "artifacts",
                (
                    "",
                    "git://example.com/foo.git#:ensemble-template.yaml%23spec/service_template",
                    &[],
                ),
            ),
            ("component:Database", "components", ("", "Database", &[])),
            ("component:a%2Fb", "components", ("", "a/b", &[])),
            ("component:caf%C3%A9", "components", ("", "café", &[])),
            ("component:bad%FFbyte", "components", ("", "bad\u{FFFD}byte", &[])),
            ("component:a+b", "components", ("", "a+b", &[])),
            ("service:[https://x]", "services", ("", "https://x", &[])),
            (
                "service:[https://x]/path",
                "services",
                ("", "https://x", &["path"]),
            ),
            (
                "instantiation:foo/instantiated",
                "instantiations",
                ("", "foo", &["instantiated"]),
            ),
            (
                "instantiation:[a[b]c]/x",
                "instantiations",
                ("", "a[b]c", &["x"]),
            ),
            (
                "component:[instantiation:[https://x]/foo]",
                "components",
                ("", "instantiation:[https://x]/foo", &[]),
            ),
            (
                "#/instantiations/https:~1~1pipeline.com~1myrepo~134/instantiated/component:mycomponent@example.org:foo",
                "instantiations",
                (
                    "",
                    "https://pipeline.com/myrepo/34",
                    &["instantiated", "component:mycomponent@example.org:foo"],
                ),
            ),
            (
                "instantiation:[https://pipeline.com/myrepo/34]/instantiated/[component:mycomponent@example.org:foo]",
                "instantiations",
                (
                    "",
                    "https://pipeline.com/myrepo/34",
                    &["instantiated", "component:mycomponent@example.org:foo"],
                ),
            ),
            (
                "cloudmap:[file:cm.yaml]:service:[https://x]",
                "services",
                ("file:cm.yaml", "https://x", &[]),
            ),
            (
                "cloudmap:[git://github.com/cloudmap.git#:cloudmap.yaml]:service:https://x/1.2",
                "services",
                (
                    "git://github.com/cloudmap.git#:cloudmap.yaml",
                    "https://x/1.2",
                    &[],
                ),
            ),
            (
                "cloudmap:service:[https://x]/path",
                "services",
                ("", "https://x", &["path"]),
            ),
            ("artifact:x@y", "services", ("", "artifact:x@y", &[])),
            ("bogus:x@y", "services", ("", "bogus:x@y", &[])),
            (
                "cloudmap:[file:cm.yaml]:artifact:x@y",
                "services",
                ("", "cloudmap:[file:cm.yaml]:artifact:x@y", &[]),
            ),
            (
                "pkg:oci:docker.io/library/nginx",
                "artifacts",
                ("", "pkg:oci:docker.io/library/nginx", &[]),
            ),
            (
                "https://example.com/",
                "services",
                ("", "https://example.com/", &[]),
            ),
            ("service:", "services", ("", "service:", &[])),
        ];
        for (url, section, (cloudmap_url, key, path)) in cases {
            let expected = RecordReference {
                cloudmap_url: cloudmap_url.to_string(),
                key: key.to_string(),
                path: path.iter().map(|k| k.to_string()).collect(),
            };
            assert_eq!(record_reference(url, section), expected, "{url}");
        }
        for malformed in [
            "service:[https://x",
            "service:[https://x]junk",
            "service:[https://x]/",
            "service:foo//bar",
            "service:[]",
            "service:fo[o",
            "cloudmap:[file:cm.yaml:service:x",
            "cloudmap:[file:cm.yaml]service:x",
            "cloudmap:[]:service:x",
        ] {
            let unchanged = RecordReference {
                cloudmap_url: String::new(),
                key: malformed.to_string(),
                path: Vec::new(),
            };
            assert_eq!(
                record_reference(malformed, "services"),
                unchanged,
                "{malformed}"
            );
        }
    }

    /// The cases of `test_get_record_by_cloudmap_url` in
    /// `tests/test_cloudmap.py`, for a cloudmap named by its path in the
    /// repository.
    #[test]
    fn a_reference_names_its_own_document_by_path() {
        let cases: &[(&str, &[&str], &[&str])] = &[
            (
                "cloudmap.yaml",
                &[
                    "",
                    "cloudmap.yaml",
                    "file:cloudmap.yaml",
                    "file:./cloudmap.yaml",
                    "./cloudmap.yaml",
                    ".",
                    "file:.",
                    "FILE:cloudmap.yaml",
                    "cloudmap.yaml#frag",
                    // resolved lexically: Python asks the filesystem whether
                    // `deep` is a directory to step back out of
                    "deep/..",
                ],
                &[
                    "file:other.yaml",
                    "sub/cloudmap.yaml",
                    "git://github.com/cloudmap.git#:cloudmap.yaml",
                    "https://example.com/cloudmap.yaml",
                    "#foo",
                    "?q",
                    "/cloudmap.yaml",
                    "file:///cloudmap.yaml",
                    "file://localhost/cloudmap.yaml",
                    "file://host/cloudmap.yaml",
                    "../cloudmap.yaml",
                    "C:/cloudmap.yaml",
                ],
            ),
            (
                "sub/my map.yaml",
                &[
                    "my map.yaml",
                    "file:my%20map.yaml",
                    "../sub/my map.yaml",
                    "./",
                    "../sub",
                ],
                &["my%20map.yaml", "file:..", "..", "other/my map.yaml"],
            ),
        ];
        for (file_path, names, others) in cases {
            for url in *names {
                assert!(names_document(url, file_path), "{url:?} names {file_path}");
            }
            for url in *others {
                assert!(!names_document(url, file_path), "{url:?} isn't {file_path}");
            }
        }
    }
}
