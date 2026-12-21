// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Source-tracking YAML node tree and loader.

use crate::yaml11::{self, yaml_error};
use crate::MergeError;
use indexmap::IndexMap;
use std::path::{Path, PathBuf};
use std::sync::Arc;

/// Provenance for a [`Node::Mapping`]: which file the mapping was
/// originally loaded from and where in that file it begins.
///
/// Used by include resolution to compute directories for relative
/// `+include:` paths, and by diagnostics to point users at the right
/// source location.
#[derive(Clone, Debug)]
pub struct Source {
    /// Path to the source file. `Arc<PathBuf>` so propagating the
    /// path through nested mappings is a cheap refcount bump.
    pub file: Arc<PathBuf>,
    /// Line where this node begins, as reported by `saphyr`
    /// (1-based; 0 means unknown / synthetic).
    pub line: usize,
    /// Column where this node begins (1-based; 0 means unknown).
    pub col: usize,
}

impl Source {
    /// Directory containing [`file`](Self::file). Falls back to `.`
    /// when the path has no parent (e.g. a bare filename).
    pub fn base_dir(&self) -> &Path {
        self.file.parent().unwrap_or_else(|| Path::new("."))
    }
}

/// A YAML node carrying per-mapping source provenance.
///
/// Mirrors [`serde_json::Value`] but attaches a [`Source`] (file +
/// line + col) to every mapping. Sequences and scalars are not
/// annotated; they inherit their enclosing mapping's source by
/// lookup.
#[derive(Clone, Debug)]
pub enum Node {
    Null,
    Bool(bool),
    Number(serde_json::Number),
    String(String),
    Sequence(Vec<Node>),
    Mapping {
        entries: IndexMap<String, Node>,
        source: Source,
    },
}

/// Structural equality. Intentionally ignores [`Source`] on
/// mappings so two trees loaded from different files compare equal
/// when their data matches — what tests and merge dedup-checks
/// almost always want.
impl PartialEq for Node {
    fn eq(&self, other: &Node) -> bool {
        match (self, other) {
            (Node::Null, Node::Null) => true,
            (Node::Bool(a), Node::Bool(b)) => a == b,
            (Node::Number(a), Node::Number(b)) => a == b,
            (Node::String(a), Node::String(b)) => a == b,
            (Node::Sequence(a), Node::Sequence(b)) => a == b,
            (Node::Mapping { entries: ae, .. }, Node::Mapping { entries: be, .. }) => ae == be,
            _ => false,
        }
    }
}

impl Node {
    /// Deserialize this node into any `T: DeserializeOwned`.
    ///
    /// Routes through [`to_json_value`](Self::to_json_value) so the
    /// caller gets full Serde derive support (structs, enums,
    /// `Option`, `Vec`, etc.) at the cost of one intermediate
    /// allocation. Error messages identify the offending field by
    /// JSON-pointer-style path but do not carry source line numbers
    /// — implement `serde::Deserializer` for `&Node` if you need
    /// those.
    pub fn deserialize_into<T: serde::de::DeserializeOwned>(&self) -> Result<T, serde_json::Error> {
        serde_json::from_value(self.to_json_value())
    }

    /// Convert to [`serde_json::Value`], discarding source info.
    ///
    /// Storage and existing crate APIs operate on `Value`; this is
    /// the boundary conversion at write time.
    pub fn to_json_value(&self) -> serde_json::Value {
        use serde_json::Value;
        match self {
            Node::Null => Value::Null,
            Node::Bool(b) => Value::Bool(*b),
            Node::Number(n) => Value::Number(n.clone()),
            Node::String(s) => Value::String(s.clone()),
            Node::Sequence(items) => Value::Array(items.iter().map(Self::to_json_value).collect()),
            Node::Mapping { entries, .. } => {
                let mut obj = serde_json::Map::new();
                for (k, v) in entries {
                    obj.insert(k.clone(), v.to_json_value());
                }
                Value::Object(obj)
            }
        }
    }
}

/// Load a YAML file into a [`Node`] tree, attaching [`Source`] to
/// every mapping.
///
/// Multi-document YAML files take the first document; an empty file
/// loads as [`Node::Null`].
pub fn load_file(path: &Path) -> Result<Node, MergeError> {
    load_text(&std::fs::read_to_string(path)?, path)
}

/// Load YAML `text` as though it had been read from `path`.
///
/// `path` is not read; it is what every mapping's [`Source`] names, so
/// `+include` directives resolve relative to its directory.
pub fn load_text(text: &str, path: &Path) -> Result<Node, MergeError> {
    load_str(text, &Arc::new(path.to_path_buf()), path)
}

fn load_str(text: &str, file: &Arc<PathBuf>, path: &Path) -> Result<Node, MergeError> {
    // Scalars stay as text so they can be resolved by YAML 1.1 rules.
    let mut loader = saphyr::YamlLoader::<saphyr::MarkedYaml<'_>>::default();
    loader.early_parse(false);
    saphyr_parser::Parser::new_from_str(text)
        .load(&mut loader, true)
        .map_err(|e| yaml_error(path, e.to_string()))?;
    let mut docs = loader.into_documents();
    if docs.is_empty() {
        return Ok(Node::Null);
    }
    from_marked(docs.remove(0), file, path)
}

fn from_marked(
    y: saphyr::MarkedYaml<'_>,
    file: &Arc<PathBuf>,
    path: &Path,
) -> Result<Node, MergeError> {
    let start = y.span.start;
    match y.data {
        saphyr::YamlData::Representation(text, style, tag) => {
            let scalar = resolve_scalar(&text, style, tag.as_deref())
                .map_err(|message| yaml_error(path, message))?;
            Ok(scalar_node(scalar, text.into_owned()))
        }
        saphyr::YamlData::Sequence(items) => items
            .into_iter()
            .map(|item| from_marked(item, file, path))
            .collect::<Result<_, _>>()
            .map(Node::Sequence),
        saphyr::YamlData::Mapping(map) => Ok(Node::Mapping {
            entries: mapping_entries(map, file, path)?,
            source: Source {
                file: file.clone(),
                line: start.line(),
                col: start.col(),
            },
        }),
        saphyr::YamlData::Tagged(_tag, inner) => from_marked(*inner, file, path),
        // An alias to an unknown anchor loads as `BadValue`; `Value` and
        // `Alias` don't occur with `early_parse` off.
        other => Err(yaml_error(path, format!("invalid YAML value: {other:?}"))),
    }
}

/// A scalar's value under YAML 1.1: plain untagged scalars by PyYAML's
/// implicit resolvers, core-schema tags by their constructors, and
/// everything else (quoted, block, other tags) as a string.
fn resolve_scalar(
    text: &str,
    style: saphyr::ScalarStyle,
    tag: Option<&saphyr::Tag>,
) -> Result<yaml11::Scalar, String> {
    match tag {
        Some(tag) if tag.is_yaml_core_schema() => yaml11::construct_tagged(&tag.suffix, text),
        Some(_) => Ok(yaml11::Scalar::Str),
        None if style == saphyr::ScalarStyle::Plain => {
            yaml11::construct(yaml11::resolve(text), text)
        }
        None => Ok(yaml11::Scalar::Str),
    }
}

fn scalar_node(scalar: yaml11::Scalar, text: String) -> Node {
    match scalar {
        yaml11::Scalar::Null => Node::Null,
        yaml11::Scalar::Bool(b) => Node::Bool(b),
        yaml11::Scalar::Number(n) => Node::Number(n),
        yaml11::Scalar::Str => Node::String(text),
    }
}

/// A mapping's entries, with `<<` merge keys applied as PyYAML's
/// `flatten_mapping` does: merged entries come first, in source order,
/// and the mapping's own keys override them. Where two merged mappings
/// share a key, the later one wins (PyYAML's rule for keys longer than
/// one character; it dedups by string identity).
fn mapping_entries(
    map: saphyr::AnnotatedMapping<'_, saphyr::MarkedYaml<'_>>,
    file: &Arc<PathBuf>,
    path: &Path,
) -> Result<IndexMap<String, Node>, MergeError> {
    let mut merged: Vec<(String, Node)> = Vec::new();
    let mut own: Vec<(String, Node)> = Vec::with_capacity(map.len());
    for (k, v) in map {
        if is_merge_key(&k) {
            merged.extend(merge_sources(from_marked(v, file, path)?, path)?);
        } else {
            own.push((scalar_key(k, path)?, from_marked(v, file, path)?));
        }
    }
    let mut entries = IndexMap::with_capacity(merged.len() + own.len());
    entries.extend(merged);
    entries.extend(own);
    Ok(entries)
}

fn is_merge_key(key: &saphyr::MarkedYaml<'_>) -> bool {
    match &key.data {
        saphyr::YamlData::Representation(text, saphyr::ScalarStyle::Plain, None) => text == "<<",
        saphyr::YamlData::Representation(_, _, Some(tag)) => {
            tag.is_yaml_core_schema() && tag.suffix == "merge"
        }
        _ => false,
    }
}

/// The entries a `<<` value contributes: a mapping's, or those of each
/// mapping in a sequence.
fn merge_sources(value: Node, path: &Path) -> Result<Vec<(String, Node)>, MergeError> {
    let not_a_mapping = || {
        yaml_error(
            path,
            "expected a mapping or list of mappings for merging".into(),
        )
    };
    match value {
        Node::Mapping { entries, .. } => Ok(entries.into_iter().collect()),
        Node::Sequence(items) => {
            let mut out = Vec::new();
            for item in items {
                let Node::Mapping { entries, .. } = item else {
                    return Err(not_a_mapping());
                };
                out.extend(entries);
            }
            Ok(out)
        }
        _ => Err(not_a_mapping()),
    }
}

/// A mapping key as a string: scalars resolve as values do, then
/// non-strings are written as `json.dumps` writes Python's keys.
fn scalar_key(y: saphyr::MarkedYaml<'_>, path: &Path) -> Result<String, MergeError> {
    match y.data {
        saphyr::YamlData::Representation(text, style, tag) => {
            let scalar = resolve_scalar(&text, style, tag.as_deref())
                .map_err(|message| yaml_error(path, message))?;
            Ok(yaml11::key_text(&scalar, &text))
        }
        saphyr::YamlData::Tagged(_tag, inner) => scalar_key(*inner, path),
        other => Err(yaml_error(
            path,
            format!("non-scalar mapping key not supported: {other:?}"),
        )),
    }
}
