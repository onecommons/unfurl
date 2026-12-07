// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Pluggable [`DataFormat`] trait and its [`FormatRegistry`].
//!
//! A `DataFormat` describes one kind of YAML/JSON document: how to
//! recognise it, where its records live, and how records cross-reference
//! each other. The crate ships [`crate::CloudMapFormat`]; callers can
//! plug in additional implementations.

use std::collections::BTreeMap;

use crate::Record;

/// An outgoing edge of a record, as [`DataFormat::follow_edges`] gives it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Edge {
    /// The relationship it's under, e.g. `references`, which
    /// [`crate::FollowSpec::paths`] names.
    pub label: &'static str,
    pub key: String,
    pub kind: EdgeKind,
}

/// How a walk treats an [`Edge`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EdgeKind {
    /// A key the record holds, matched in every section.
    Key,
    /// A type the record names without a url, matched in `section` alone;
    /// only a walk naming its relationship takes it.
    Type { section: &'static str },
    /// A key [`DataFormat::follow`] adds for one the record holds -- the
    /// bare repository of a `git:` url -- which only a walk naming no
    /// relationships takes.
    Implied,
}

/// One validation complaint from [`DataFormat::validate_document`].
///
/// `Send + Sync` because it leaves via [`crate::SyncOutcome`], which is
/// returned across await points and handled on a threaded runtime.
pub type ValidationError = Box<dyn std::error::Error + Send + Sync>;

/// What a complaint is about: the section, and the record within it when
/// the complaint belongs to one record rather than the whole section.
///
/// The section carries no leading slash, as in
/// [`DataFormat::path_prefixes`] and [`DataFormat::section_kind`].
/// `(section, None)` is a fault no record can own -- a section that is
/// not a mapping, so nothing under it is enumerable. A
/// [`SectionKind::Singleton`] section is always addressed that way: the
/// section *is* the record, so there is no sub-key to name it by.
pub type ValidationAt = (String, Option<String>);

/// What [`DataFormat::validate_document`] found, graded by how much of
/// the document each complaint implicates.
///
/// The grades exist so a document that is wrong in one place still
/// contributes everything it gets right, and so the scan never reads a
/// violation as evidence that records were deleted.
#[derive(Debug, Default)]
pub struct Validation {
    /// The document cannot be read as this format at all. The scan skips
    /// the file whole: nothing indexed, and nothing deleted either,
    /// because a document it cannot interpret says nothing about which
    /// records are gone.
    pub fatal: Vec<ValidationError>,
    /// Sections and records that do not conform. Each is skipped: not
    /// indexed, so a row already in the database is never replaced by a
    /// value known to be wrong, and not pruned either, so a section that
    /// enumerates as empty because it is malformed does not read as
    /// "every record here was removed".
    pub errors: BTreeMap<ValidationAt, ValidationError>,
    /// Complaints that do not stop a section or record being indexed.
    /// Reported in [`crate::SyncOutcome::invalid`] and nothing more.
    pub warnings: BTreeMap<ValidationAt, ValidationError>,
}

impl Validation {
    /// Nothing to report at any grade.
    pub fn is_empty(&self) -> bool {
        self.fatal.is_empty() && self.errors.is_empty() && self.warnings.is_empty()
    }

    /// The document cannot be read as this format; the scan skips it.
    pub fn is_fatal(&self) -> bool {
        !self.fatal.is_empty()
    }

    /// Whether the record at `(section, key)` was rejected, either in its
    /// own right or by its section being rejected whole.
    pub fn rejects(&self, section: &str, key: &str) -> bool {
        self.errors.contains_key(&(section.to_string(), None))
            || self
                .errors
                .contains_key(&(section.to_string(), Some(key.to_string())))
    }

    /// Sections rejected whole, without a leading slash. Their existing
    /// rows are the ones a scan must not prune.
    pub fn rejected_sections(&self) -> impl Iterator<Item = &str> {
        self.errors
            .iter()
            .filter(|((_, key), _)| key.is_none())
            .map(|((section, _), _)| section.as_str())
    }
}

/// Where a key the file doesn't have yet goes among an object's keys, as
/// [`DataFormat::key_order`] gives it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum KeyOrder {
    /// After the keys already there, in the order the new ones arrived.
    Arrival,
    /// By the order the format declares these keys in; a key it doesn't
    /// declare goes after them.
    Listed(&'static [&'static str]),
    /// Among keys kept sorted.
    Sorted,
}

impl KeyOrder {
    /// Where in `object` the new `key` goes.
    pub fn position(self, object: &serde_json::Map<String, serde_json::Value>, key: &str) -> usize {
        let rank = |name: &str| match self {
            KeyOrder::Listed(order) => order.iter().position(|n| *n == name),
            _ => None,
        };
        let after = match self {
            KeyOrder::Arrival => None,
            KeyOrder::Sorted => object.keys().position(|k| k.as_str() > key),
            KeyOrder::Listed(_) => {
                rank(key).and_then(|at| object.keys().position(|k| rank(k).is_some_and(|r| r > at)))
            }
        };
        after.unwrap_or(object.len())
    }
}

/// Per-section ordering policy for serialized output.
///
/// Returned by [`DataFormat::get_order`] and consulted by
/// [`crate::SyncedRepo::write_file`] after pending edits are merged
/// into the on-disk document. ``Sort`` triggers a key-sort on that
/// section before serialization; ``PreserveOrder`` leaves the
/// existing key order alone (matching the file's pre-edit layout
/// modulo any inserts).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Order {
    /// Keep the section's existing key order; new keys append.
    PreserveOrder,
    /// Lexicographically sort the section's keys after applying edits.
    Sort,
}

/// What one of a format's sections holds.
///
/// Returned by [`DataFormat::section_kind`]. Decides how a record in
/// that section is addressed inside the document — see
/// [`crate::document::record_in`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SectionKind {
    /// The section's direct children are records, each keyed by its own
    /// map key: `value[section][key]`.
    Map,
    /// The section is itself one record, keyed by the section's name:
    /// `value[section]`.
    ///
    /// For a section that holds fields rather than records — a
    /// cloudmap's `metadata` — where treating each field as a record
    /// would be wrong and leaving it unclaimed makes it unaddressable.
    Singleton,
}

/// Defines one JSON/YAML on-disk format the crate can index.
///
/// Implementations classify a parsed value (`is_format`), declare which
/// top-level keys hold individual records (`path_prefixes`), and expose
/// graph helpers used by [`crate::SyncedRepo::find_records`] (`find_alias`)
/// and [`crate::SyncedRepo::find_records_follow`] (`follow`). Implementors
/// must be `Send + Sync` so a registry can be shared across tasks.
pub trait DataFormat: Send + Sync {
    /// The format's unique name (e.g. `"cloudmap"`).
    ///
    /// Stored in the `file.format` column and looked up via
    /// [`FormatRegistry::by_name`].
    fn name(&self) -> &str;

    /// Returns `true` if the supplied parsed value matches this format.
    ///
    /// Used by [`FormatRegistry::detect`] to classify newly-seen files.
    /// Implementations typically inspect a `kind` or `apiVersion`
    /// header.
    fn is_format(&self, json: &serde_json::Value) -> bool;

    /// Adjusts a record written through the CRUD api before it's stored,
    /// given the record it replaces, if any.
    ///
    /// Not called for records a scan reads from a file. The default leaves
    /// the record as it is.
    fn prepare_write(
        &self,
        _path: &str,
        _previous: Option<&serde_json::Value>,
        _json: &mut serde_json::Value,
    ) {
    }

    /// Checks one record under `path` against the format's schema, after
    /// [`Self::prepare_write`].
    ///
    /// Called only for writes made with
    /// [`crate::SyncedRepo::apply_batch_checked`]. The default accepts
    /// everything.
    fn validate_record(&self, _path: &str, _json: &serde_json::Value) -> Option<ValidationError> {
        None
    }

    /// Returns `true` if `name` — the `literate-yaml` front-matter value
    /// of a markdown document — names this format.
    ///
    /// Used by [`FormatRegistry::detect_literate`] in place of
    /// [`Self::is_format`], which cannot classify a literate document:
    /// its YAML is spread across fenced code blocks and carries no
    /// header, so the front matter is the only thing that names a
    /// format. Matched in full rather than derived from [`Self::name`],
    /// because the literate name carries a schema version the bare
    /// format name does not.
    ///
    /// The default is `false`: a format that does not publish itself
    /// this way is never asked to read prose.
    fn is_literate_format(&self, _name: &str) -> bool {
        false
    }

    /// The header a brand-new document of this format needs, merged in
    /// ahead of the records when [`crate::SyncedRepo::write_file`]
    /// synthesises a file that isn't on disk yet.
    ///
    /// Whatever [`Self::is_format`] inspects belongs here — a synthesised
    /// file without it wouldn't be recognised as this format by the next
    /// [`crate::SyncedRepo::update_from_working_dir`] scan, and its records
    /// would drop out of the index. The default is an empty header, for
    /// formats identified some other way.
    fn new_document(&self) -> serde_json::Value {
        serde_json::Value::Object(serde_json::Map::new())
    }

    /// Drops from a document what an older form of the format wrote and
    /// this one no longer reads, before it's validated and its records are
    /// read. The file itself is left as it is. The default drops nothing.
    fn prepare_read(&self, _json: &mut serde_json::Value) {}

    /// Checks `json` against the format's schema.
    ///
    /// Complaints are graded by what the scan should do about them --
    /// skip the file, skip a section or record, or only report. See
    /// [`Validation`]. The default declares no schema and accepts
    /// everything.
    fn validate_document(&self, _json: &serde_json::Value) -> Validation {
        Validation::default()
    }

    /// Lists the top-level keys that hold this format's records.
    ///
    /// During [`crate::SyncedRepo::update_from_working_dir`] each entry
    /// `(prefix, key, value)` under `value[prefix]` becomes one
    /// [`Record`] with `path = "/{prefix}"` and the literal map `key`
    /// — unless [`Self::section_kind`] calls the section a
    /// [`SectionKind::Singleton`], which yields one record for the
    /// whole section instead.
    fn path_prefixes(&self) -> &[&str];

    /// What the section at `path` holds. The default is
    /// [`SectionKind::Map`]: its children are the records.
    ///
    /// `path` is the section name without a leading slash, as in
    /// [`Self::get_order`].
    fn section_kind(&self, _path: &str) -> SectionKind {
        SectionKind::Map
    }

    /// Returns alternate `(path, key)` lookups that should resolve to
    /// `record`.
    ///
    /// Used to populate the `alias` table during
    /// [`crate::SyncedRepo::update_from_working_dir`]. `path` is the
    /// parent JSON-pointer (e.g. `/repositories`); `key` is the
    /// unescaped alias key. Returning an empty `Vec` means the record
    /// has no aliases.
    fn find_alias(&self, record: &Record) -> Vec<(String, String)>;

    /// Returns the keys this record points at.
    ///
    /// Used by [`crate::SyncedRepo::find_records_follow`] to walk
    /// outgoing edges; each returned key is matched against
    /// `record.key` and (alias-resolved) `alias.key` across every
    /// record in the worktree. Implementations should only return
    /// URL-shaped (or otherwise resolvable) references; label-only
    /// references should be skipped.
    fn follow(&self, record: &Record) -> Vec<String>;

    /// [`Self::follow`]'s keys with the relationship each is under, and
    /// the types the record names without a url.
    fn follow_edges(&self, record: &Record) -> Vec<Edge> {
        self.follow(record)
            .into_iter()
            .map(|key| Edge {
                label: "",
                key,
                kind: EdgeKind::Key,
            })
            .collect()
    }

    /// Per-section key-ordering policy applied at write time.
    ///
    /// Called by [`crate::SyncedRepo::write_file`] for each top-level
    /// section after pending edits have been merged into the on-disk
    /// document. Returning [`Order::Sort`] sorts that section's keys
    /// lexicographically before serialization; [`Order::PreserveOrder`]
    /// (the default) leaves them as-is.
    ///
    /// `path` is the section name without leading slash (e.g.
    /// `"repositories"`) — same shape as
    /// [`DataFormat::path_prefixes`] entries.
    fn get_order(&self, _path: &str) -> Order {
        Order::PreserveOrder
    }

    /// Canonical order for the fields *inside* a record of section
    /// `path`, or an empty slice to impose none (the default).
    ///
    /// Where [`Self::get_order`] governs the order of records within a
    /// section, this governs the order of a record's own keys. It is
    /// consulted by [`crate::SyncedRepo::write_file`] only for a record
    /// the file doesn't already contain: one that does is written in
    /// the order the file already had it in, which needs no format
    /// knowledge and preserves whatever the author (or the other tool
    /// writing these files) chose. A new record has no such order to
    /// copy, and would otherwise be written in the database's — the
    /// client's insertion order on SQLite, `JSONB`'s normalised order
    /// on Postgres.
    ///
    /// Only the record's top-level fields are ordered; nested objects
    /// keep the order they arrived in. `path` is the section name
    /// without a leading slash, as in [`DataFormat::get_order`], or `""`
    /// for the document itself: the order of its sections, which places
    /// a section the file doesn't have yet.
    fn field_order(&self, _path: &str) -> &[&str] {
        &[]
    }

    /// Where a key the file lacks goes in the object at `path`, the keys
    /// to it from the top of a record of `section`, when a write adds it to
    /// a record already on disk: there the record's own order is kept, and
    /// this places what's new as the format's writer would. The default
    /// appends it.
    fn key_order(&self, _section: &str, _path: &[String]) -> KeyOrder {
        KeyOrder::Arrival
    }
}

/// Registry of [`DataFormat`] implementations.
///
/// Owns its boxed formats and is consumed (by value) when constructing
/// a [`crate::SyncedRepo`]. Iteration order is registration order; the
/// first format whose [`DataFormat::is_format`] accepts a value wins
/// the [`detect`](Self::detect) call.
#[derive(Default)]
pub struct FormatRegistry {
    formats: Vec<Box<dyn DataFormat>>,
}

/// The `literate-yaml` front-matter value that names no format: the
/// document's own content says which it is, so it is classified by
/// [`FormatRegistry::detect`] like a plain YAML or JSON file rather than
/// by [`FormatRegistry::detect_literate`].
///
/// Front matter is the only thing that can name a format for a literate
/// document whose fenced YAML carries no header. One that does carry a
/// header has no need of it, and would otherwise need its own literate
/// name registered to be indexed at all.
pub const GENERIC_LITERATE_FORMAT: &str = "generic";

impl FormatRegistry {
    /// Create an empty registry.
    pub fn new() -> Self {
        Self::default()
    }

    /// Create a registry pre-loaded with every format the crate ships.
    ///
    /// Currently that's just [`crate::CloudMapFormat`].
    pub fn with_builtins() -> Self {
        let mut r = Self::default();
        r.register(crate::CloudMapFormat);
        r
    }

    /// Register an additional [`DataFormat`] implementation.
    ///
    /// Order matters for [`detect`](Self::detect): formats registered
    /// earlier are tried first.
    pub fn register<F: DataFormat + 'static>(&mut self, fmt: F) {
        self.formats.push(Box::new(fmt));
    }

    /// Return the first registered format whose
    /// [`DataFormat::is_format`] accepts `json`, or `None` if no
    /// format matches.
    pub fn detect(&self, json: &serde_json::Value) -> Option<&dyn DataFormat> {
        self.formats
            .iter()
            .find(|f| f.is_format(json))
            .map(|b| b.as_ref())
    }

    /// Return the first registered format whose
    /// [`DataFormat::is_literate_format`] accepts `name`, or `None` if
    /// no format claims it.
    ///
    /// The literate counterpart of [`Self::detect`]: a markdown
    /// document names its format in front matter rather than being
    /// classified by its content.
    ///
    /// [`GENERIC_LITERATE_FORMAT`] never reaches here — the caller sends
    /// those to [`Self::detect`] instead — so a format claiming that
    /// name would never be asked for it.
    pub fn detect_literate(&self, name: &str) -> Option<&dyn DataFormat> {
        self.formats
            .iter()
            .find(|f| f.is_literate_format(name))
            .map(|b| b.as_ref())
    }

    /// Look up a format by its [`DataFormat::name`], or `None` if no
    /// format with that name is registered.
    pub fn by_name(&self, name: &str) -> Option<&dyn DataFormat> {
        self.formats
            .iter()
            .find(|f| f.name() == name)
            .map(|b| b.as_ref())
    }

    /// Return the first registered format that claims `path`, a record's
    /// parent JSON-pointer (e.g. `"/repositories"`), via its
    /// [`DataFormat::path_prefixes`]; `None` if no format claims it.
    ///
    /// Used to pick the format for a file that doesn't exist yet, when a
    /// write names a `file_path` the worktree hasn't seen.
    pub fn for_path(&self, path: &str) -> Option<&dyn DataFormat> {
        let section = path.trim_start_matches('/');
        self.formats
            .iter()
            .find(|f| f.path_prefixes().contains(&section))
            .map(|b| b.as_ref())
    }
}
