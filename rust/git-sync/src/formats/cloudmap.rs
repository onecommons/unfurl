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
//! - [`CloudMapFormat::follow`] ports `CloudMapGraphWalker._walk_edges`
//!   (`unfurl/reporting.py:658–740`). It deserializes each record's
//!   JSON into the typed structs in [`crate::formats::cloudmap_types`]
//!   (generated from `unfurl/cloudmap/cloudmap-schema.json`) and walks
//!   the typed fields, so a schema change that renames or removes a
//!   field surfaces as a compile error here rather than silently
//!   producing empty follow-edges.

use std::collections::{BTreeMap, BTreeSet};
use std::sync::LazyLock;

use url::Url;

use crate::format::{DataFormat, Edge, EdgeKind, SectionKind, Validation, ValidationError};
use crate::formats::cloudmap_types as ct;
use crate::{Order, Record};

/// `apiVersion` stamped on a cloudmap this crate creates. Matches
/// `unfurl.util.API_VERSION`; the schema's enum also still accepts the older
/// `unfurl/v1alpha1` for documents written elsewhere.
const API_VERSION: &str = "unfurl/v1.0.0";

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
    /// segment. Inverse of [`escape_pointer_segment`]. Kept available
    /// for callers still parsing externally-supplied pointers.
    #[allow(dead_code)]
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
        "types" => check::<ct::Type>(json),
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
                if let Some(err) = check_metadata_names(section, &at, value) {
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

    /// A write that changes a field listed in the record's
    /// `metadata.discovery.applied` takes it over from the analysis that
    /// wrote it, so it's removed from there, and the mark only analysis sets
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
        if Self::record_section(record).is_none() {
            return Vec::new();
        }
        // The parent URL is now the unescaped key directly.
        let parent_key = record.key.as_str();

        let Some(versions) = record.json.get("versions").and_then(|v| v.as_object()) else {
            return Vec::new();
        };

        let mut out = Vec::new();
        for version_key in versions.keys() {
            // Ports `_load_versions`: child url = join_resource_url(parent_url, version_key).
            let joined = join_resource_url(parent_key, version_key);
            out.push((record.path.clone(), joined));
        }
        out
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
        // Equivalent to CloudMapGraphWalker._walk_edges in `unfurl/reporting.py`.
        // Records are deserialized into the typed structs in
        // `cloudmap_types` so field names are checked against the JSON
        // Schema at compile time.
        let Some(prefix) = Self::record_section(record) else {
            return Vec::new();
        };
        let mut edges = Edges::default();
        let json = &record.json;
        let parent_key = record.key.as_str();

        match prefix {
            "repositories" => {
                if let Ok(repo) = serde_json::from_value::<ct::Repository>(json.clone()) {
                    edges.url("fork_of", repo.fork_of);
                    edges.url("mirror_of", repo.mirror_of);
                    edges.url("moved_to", repo.moved_to);
                    edges.url("service", repo.service);
                    // `Repository.contains` keys are repo-relative file
                    // paths (with optional `#fragment`); the artifact URL
                    // they refer to is derived from the repository key.
                    if let Some(contains) = repo.contains {
                        for key in contains.0.keys() {
                            edges.url("contains", Some(derive_artifact_url(parent_key, key)));
                        }
                    }
                }
            }
            "artifacts" => {
                if let Ok(art) = serde_json::from_value::<ct::Artifact>(json.clone()) {
                    edges.typed("contains", art.contains.as_ref());
                    edges.typed("references", art.references.as_ref());
                    edges.typed("dependencies", art.dependencies.as_ref());
                    edges.typed("instantiated_by", art.instantiated_by.as_ref());
                    edges.typed("instantiates", art.instantiates.as_ref());
                }
                edges.url("repository", artifact_repository(parent_key));
            }
            "components" => {
                if let Ok(comp) = serde_json::from_value::<ct::Component>(json.clone()) {
                    edges.typed("contains", comp.contains.as_ref());
                    edges.typed("references", comp.references.as_ref());
                    edges.typed("dependencies", comp.dependencies.as_ref());
                    edges.typed("instantiates", comp.instantiates.as_ref());
                    edges.typed("instantiated_by", comp.instantiated_by.as_ref());
                }
            }
            "instantiations" => {
                if let Ok(inst) = serde_json::from_value::<ct::Instantiation>(json.clone()) {
                    edges.url("source", inst.source);
                    edges.typed("instantiated", inst.instantiated.as_ref());
                    edges.typed("inputs", inst.inputs.as_ref());
                }
            }
            "services" => {
                if let Ok(svc) = serde_json::from_value::<ct::Service>(json.clone()) {
                    edges.typed("connections", svc.connections.as_ref());
                    edges.typed("instantiated_by", svc.instantiated_by.as_ref());
                }
            }
            "types" => {
                if let Ok(ty) = serde_json::from_value::<ct::Type>(json.clone()) {
                    edges.url("source", ty.source);
                    edges.url("model", ty.model);
                    // `extends` is type-name labelled, not URL-shaped — skip.
                }
            }
            _ => {}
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
        // Generated from cloudmap-schema.json; see `build.rs`. The
        // schema declares its properties in the order Python's
        // `CloudMapDB.save()` emits them, so a record created here and
        // one written by `unfurl cloudmap` look the same on disk.
        crate::formats::cloudmap_field_order::FIELD_ORDER
            .iter()
            .find(|(section, _)| *section == path)
            .map_or(&[][..], |(_, fields)| fields)
    }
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

    /// The urls of a [`ct::TypedUrLs`] map under `label`, and the types
    /// it names under a label without one, as `_walk_typed_urls` in
    /// `unfurl/reporting.py` does.
    fn typed(&mut self, label: &'static str, typed: Option<&ct::TypedUrLs>) {
        let Some(typed) = typed else {
            return;
        };
        for (key, value) in typed.0.iter() {
            let key = key.to_string();
            if is_url(&key) {
                self.url(label, Some(key));
                continue;
            }
            match value {
                // a label's type reference: its keys are type names
                ct::TypedUrLsValue::Variant1(types) => {
                    for name in types.keys() {
                        self.0.push(Edge {
                            label,
                            key: name.to_string(),
                            kind: EdgeKind::Type { section: "/types" },
                        });
                    }
                }
                // a label's nested map: its keys are urls
                ct::TypedUrLsValue::Variant2(urls) => {
                    for url in urls.keys() {
                        self.url(label, Some(url.to_string()));
                    }
                }
                ct::TypedUrLsValue::Variant0 => {}
            }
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

/// Removes the fields `record` changes from `previous` from its
/// `metadata.discovery.applied`.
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
    let Some(discovery) = record
        .pointer_mut("/metadata/discovery")
        .and_then(serde_json::Value::as_object_mut)
    else {
        return;
    };
    let Some(applied) = discovery
        .get_mut("applied")
        .and_then(serde_json::Value::as_object_mut)
    else {
        return;
    };
    // a source left with no fields keeps its entry: a record without
    // `applied` is one analysis has never tracked
    for fields in applied.values_mut() {
        if let Some(fields) = fields.as_array_mut() {
            fields.retain(|p| p.as_str().is_none_or(|p| !changed.contains(p)));
        }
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
                "discovery": {"applied": {"git://x/r.git": ["metadata/description", "status"]}},
            },
        });
        let changed = |description: &str| {
            let mut next = previous.clone();
            next["metadata"]["description"] = json!(description);
            next
        };

        let mut next = changed("edited");
        CloudMapFormat.prepare_write("/repositories", Some(&previous), &mut next);
        assert_eq!(
            next["metadata"]["discovery"]["applied"],
            json!({"git://x/r.git": ["status"]})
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

        // taking over every field leaves the source with none
        let mut all = changed("edited");
        all["status"] = json!("archived");
        CloudMapFormat.prepare_write("/repositories", Some(&previous), &mut all);
        assert_eq!(
            all["metadata"]["discovery"]["applied"],
            json!({"git://x/r.git": []})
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
}
