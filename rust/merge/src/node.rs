// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Source-tracking YAML node tree and loader.

use crate::events;
use crate::scalars::{self, Scalar, ScalarError, Schema};
use crate::{MergeError, Unsupported};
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
    /// A scalar the YAML 1.2 mode keeps as its tag and text for the caller
    /// to build: a vault value ([`VAULT_TAGS`]) or a timestamp
    /// ([`TIMESTAMP_TAG`]). As JSON, `{tag: text}`.
    Tagged {
        tag: String,
        text: String,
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
            (Node::Tagged { tag: at, text: ax }, Node::Tagged { tag: bt, text: bx }) => {
                at == bt && ax == bx
            }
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
            Node::Tagged { tag, text } => {
                let mut obj = serde_json::Map::new();
                obj.insert(tag.clone(), Value::String(text.clone()));
                Value::Object(obj)
            }
        }
    }
}

/// Which Python loader's rules a load follows.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum YamlVersion {
    /// YAML 1.1 as PyYAML reads it: Unfurl's readonly (AnsibleLoader) path.
    #[default]
    V1_1,
    /// YAML 1.2 as ruamel.yaml's round-trip loader reads it (or 1.1 under a
    /// `%YAML 1.1` directive): Unfurl's writable path. Documents using what
    /// this mode doesn't reproduce exactly fail with
    /// [`MergeError::Unsupported`], so the caller can load them with ruamel.
    V1_2,
}

/// How to load a document.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct LoadOptions {
    /// Which loader's rules to follow.
    pub version: YamlVersion,
    /// [`YamlVersion::V1_2`] only: copy each alias's value in place and apply
    /// `<<` merge keys in ruamel's key order, instead of declining the
    /// document. Only for documents that won't be written back: saving one
    /// needs ruamel's own anchors and merge keys.
    pub expand_aliases: bool,
}

/// The tag of a timestamp in [`YamlVersion::V1_2`], kept as
/// [`Node::Tagged`] with its source text.
pub const TIMESTAMP_TAG: &str = "!!timestamp";

/// The vault tags [`YamlVersion::V1_2`] keeps as [`Node::Tagged`].
pub const VAULT_TAGS: [&str; 3] = ["!vault", "!vault-json", "!vault-binary"];

/// Load a YAML file into a [`Node`] tree, attaching [`Source`] to
/// every mapping.
///
/// Multi-document YAML files take the first document; an empty file
/// loads as [`Node::Null`].
pub fn load_file(path: &Path) -> Result<Node, MergeError> {
    load_file_with(path, &LoadOptions::default())
}

/// [`load_file`] following `opts`.
pub fn load_file_with(path: &Path, opts: &LoadOptions) -> Result<Node, MergeError> {
    load_text_with(&std::fs::read_to_string(path)?, path, opts)
}

/// Load YAML `text` as though it had been read from `path`.
///
/// `path` is not read; it is what every mapping's [`Source`] names, so
/// `+include` directives resolve relative to its directory.
pub fn load_text(text: &str, path: &Path) -> Result<Node, MergeError> {
    load_text_with(text, path, &LoadOptions::default())
}

/// [`load_text`] following `opts`.
pub fn load_text_with(text: &str, path: &Path, opts: &LoadOptions) -> Result<Node, MergeError> {
    let file = Arc::new(path.to_path_buf());
    let schema = match opts.version {
        YamlVersion::V1_1 => Schema::PyYaml11,
        YamlVersion::V1_2 => scalars::ruamel_schema(text)
            .map_err(|detail| unsupported(path, Unsupported::YamlVersion, detail))?,
    };
    let ctx = Ctx {
        file: &file,
        path,
        schema,
    };
    // Scalars stay as text so they can be resolved by the schema's rules.
    let mut loader = saphyr::YamlLoader::<saphyr::MarkedYaml<'_>>::default();
    loader.early_parse(false);
    let mut docs = if schema == Schema::PyYaml11 {
        parse(text, path, &mut loader)?;
        loader.into_documents()
    } else {
        let mut checker = events::Checker::new(loader, schema, opts.expand_aliases);
        parse(text, path, &mut checker)?;
        checker
            .into_documents()
            .map_err(|(reason, detail)| unsupported(path, reason, detail))?
    };
    if docs.is_empty() {
        return Ok(Node::Null);
    }
    ctx.node(docs.remove(0))
}

fn parse<'input, R: saphyr_parser::SpannedEventReceiver<'input>>(
    text: &'input str,
    path: &Path,
    receiver: &mut R,
) -> Result<(), MergeError> {
    saphyr_parser::Parser::new_from_str(text)
        .load(receiver, true)
        .map_err(|e| yaml_error(path, e.to_string()))
}

fn unsupported(path: &Path, reason: Unsupported, detail: String) -> MergeError {
    MergeError::Unsupported {
        path: path.display().to_string(),
        reason,
        detail,
    }
}

/// What converting saphyr's tree needs: where it came from and the
/// schema it follows.
struct Ctx<'a> {
    file: &'a Arc<PathBuf>,
    path: &'a Path,
    schema: Schema,
}

impl Ctx<'_> {
    fn node(&self, y: saphyr::MarkedYaml<'_>) -> Result<Node, MergeError> {
        let start = y.span.start;
        match y.data {
            saphyr::YamlData::Representation(text, style, tag) => {
                self.scalar(text.into_owned(), style, tag.as_deref())
            }
            saphyr::YamlData::Sequence(items) => items
                .into_iter()
                .map(|item| self.node(item))
                .collect::<Result<_, _>>()
                .map(Node::Sequence),
            saphyr::YamlData::Mapping(map) => Ok(Node::Mapping {
                entries: self.mapping_entries(map)?,
                source: Source {
                    file: self.file.clone(),
                    line: start.line(),
                    col: start.col(),
                },
            }),
            saphyr::YamlData::Tagged(_tag, inner) => self.node(*inner),
            // An alias to an unknown anchor loads as `BadValue`; `Value` and
            // `Alias` don't occur with `early_parse` off.
            other => Err(yaml_error(
                self.path,
                format!("invalid YAML value: {other:?}"),
            )),
        }
    }

    fn scalar(
        &self,
        text: String,
        style: saphyr::ScalarStyle,
        tag: Option<&saphyr::Tag>,
    ) -> Result<Node, MergeError> {
        if let (Some(tag), false) = (tag, self.schema == Schema::PyYaml11) {
            if let Some(vault) = vault_tag(tag) {
                return Ok(Node::Tagged {
                    tag: vault.to_string(),
                    text,
                });
            }
        }
        let scalar = self.resolve_scalar(&text, style, tag)?;
        Ok(match scalar {
            Scalar::Null => Node::Null,
            Scalar::Bool(b) => Node::Bool(b),
            Scalar::Number(n) => Node::Number(n),
            Scalar::Timestamp => Node::Tagged {
                tag: TIMESTAMP_TAG.to_string(),
                text,
            },
            Scalar::Str => Node::String(text),
        })
    }

    /// A scalar's value: plain untagged scalars by the schema's implicit
    /// resolvers, core-schema tags by their constructors, and everything
    /// else (quoted, block, other tags) as a string.
    fn resolve_scalar(
        &self,
        text: &str,
        style: saphyr::ScalarStyle,
        tag: Option<&saphyr::Tag>,
    ) -> Result<Scalar, MergeError> {
        let schema = self.schema;
        let built = match tag {
            Some(tag) if tag.is_yaml_core_schema() => schema.construct_tagged(&tag.suffix, text),
            Some(tag) if schema != Schema::PyYaml11 => {
                Err(ScalarError::Unsupported(format!("the tag {tag}")))
            }
            Some(_) => Ok(Scalar::Str),
            None if style == saphyr::ScalarStyle::Plain => {
                schema.construct(schema.resolve(text), text)
            }
            None => Ok(Scalar::Str),
        };
        built.map_err(|e| self.scalar_error(e))
    }

    /// PyYAML mode reports a scalar it can't build as a YAML error; the
    /// ruamel modes as unsupported, so the caller loads it with ruamel.
    fn scalar_error(&self, e: ScalarError) -> MergeError {
        if self.schema == Schema::PyYaml11 {
            yaml_error(self.path, e.message().to_string())
        } else {
            unsupported(self.path, Unsupported::Value, e.message().to_string())
        }
    }

    /// A mapping's entries, with `<<` merge keys applied as PyYAML's
    /// `flatten_mapping` does: merged entries come first, in source order,
    /// and the mapping's own keys override them. Where two merged mappings
    /// share a key, the later one wins (PyYAML's rule for keys longer than
    /// one character; it dedups by string identity). The ruamel modes
    /// decline `<<` before this runs.
    fn mapping_entries(
        &self,
        map: saphyr::AnnotatedMapping<'_, saphyr::MarkedYaml<'_>>,
    ) -> Result<IndexMap<String, Node>, MergeError> {
        let mut merged: Vec<(String, Node)> = Vec::new();
        let mut own: Vec<(String, Node)> = Vec::with_capacity(map.len());
        for (k, v) in map {
            if is_merge_key(&k) {
                merged.extend(merge_sources(self.node(v)?, self.path)?);
            } else {
                own.push((self.scalar_key(k)?, self.node(v)?));
            }
        }
        let mut entries = IndexMap::with_capacity(merged.len() + own.len());
        if self.schema == Schema::PyYaml11 {
            entries.extend(merged);
            entries.extend(own);
        } else {
            // ruamel: the mapping's own keys, then each merged key it lacks,
            // the first merged mapping that has it winning
            entries.extend(own);
            for (key, value) in merged {
                entries.entry(key).or_insert(value);
            }
        }
        Ok(entries)
    }

    /// A mapping key as a string: scalars resolve as values do, then
    /// non-strings are written as `json.dumps` writes Python's keys.
    fn scalar_key(&self, y: saphyr::MarkedYaml<'_>) -> Result<String, MergeError> {
        match y.data {
            saphyr::YamlData::Representation(text, style, tag) => {
                let scalar = self.resolve_scalar(&text, style, tag.as_deref())?;
                Ok(scalars::key_text(&scalar, &text))
            }
            saphyr::YamlData::Tagged(_tag, inner) => self.scalar_key(*inner),
            other => Err(yaml_error(
                self.path,
                format!("non-scalar mapping key not supported: {other:?}"),
            )),
        }
    }
}

/// The name of a vault tag (`!vault`, ...), if `tag` is one.
pub(crate) fn vault_tag(tag: &saphyr::Tag) -> Option<&'static str> {
    if tag.handle != "!" {
        return None;
    }
    VAULT_TAGS
        .into_iter()
        .find(|name| name.strip_prefix('!') == Some(tag.suffix.as_str()))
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

/// A loader error for `path`.
pub(crate) fn yaml_error(path: &Path, message: String) -> MergeError {
    MergeError::Yaml {
        path: path.display().to_string(),
        message,
    }
}
