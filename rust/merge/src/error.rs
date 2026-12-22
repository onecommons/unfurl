// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Crate-wide [`MergeError`] enum and [`Result`] alias.

/// Errors surfaced by the public API.
#[derive(Debug, thiserror::Error)]
pub enum MergeError {
    /// Filesystem I/O failed while reading an input or include file.
    #[error("io error: {0}")]
    Io(#[from] std::io::Error),

    /// YAML parse failure. `path` identifies the offending file;
    /// `message` is the upstream parser diagnostic.
    #[error("yaml error in {path}: {message}")]
    Yaml {
        /// Path of the offending file.
        path: String,
        /// Upstream parser diagnostic.
        message: String,
    },

    /// A literate markdown document could not be read or updated.
    /// `path` identifies it; `message` says what stood in the way.
    #[error("{path}: {message}")]
    Markdown {
        /// Path of the offending document.
        path: String,
        /// What could not be done, and why.
        message: String,
    },

    /// The document uses something the YAML 1.2 (ruamel) mode doesn't
    /// reproduce exactly; the caller should load it with ruamel instead.
    #[error("unsupported: {reason}: {detail} in {path}")]
    Unsupported {
        /// Path of the document.
        path: String,
        /// What it uses.
        reason: Unsupported,
        /// Where or what, for a person reading the message.
        detail: String,
    },

    /// A merge was rejected — typically because the overlay
    /// specified `+%: error` on a key that exists in the base.
    #[error("merge rejected: {0}")]
    MergeRejected(String),
}

/// Convenience alias for `std::result::Result<T, MergeError>`.
pub type Result<T> = std::result::Result<T, MergeError>;

/// Why the YAML 1.2 mode declines a document. [`code`](Self::code) is
/// stable, for callers that count or branch on it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Unsupported {
    /// An anchor (`&name`).
    Anchor,
    /// An alias (`*name`).
    Alias,
    /// A `<<` merge key.
    MergeKey,
    /// The same key twice in one mapping.
    DuplicateKey,
    /// A key that isn't a string.
    NonStringKey,
    /// A sequence or mapping as a key.
    ComplexKey,
    /// A tag other than the core-schema scalars and the vault tags.
    Tag,
    /// More than one document.
    MultipleDocuments,
    /// A `%YAML` directive for a version other than 1.1 or 1.2.
    YamlVersion,
    /// A scalar this loader can't build as ruamel does.
    Value,
    /// A key ruamel loads as a `ScalarString` that can't be carried here
    /// ([`crate::LoadOptions::keep_formats`]).
    QuotedKey,
}

impl Unsupported {
    /// A stable, machine-readable name.
    pub fn code(self) -> &'static str {
        match self {
            Unsupported::Anchor => "anchor",
            Unsupported::Alias => "alias",
            Unsupported::MergeKey => "merge-key",
            Unsupported::DuplicateKey => "duplicate-key",
            Unsupported::NonStringKey => "non-string-key",
            Unsupported::ComplexKey => "complex-key",
            Unsupported::Tag => "tag",
            Unsupported::MultipleDocuments => "multiple-documents",
            Unsupported::YamlVersion => "yaml-version",
            Unsupported::Value => "value",
            Unsupported::QuotedKey => "quoted-key",
        }
    }
}

impl std::fmt::Display for Unsupported {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.code())
    }
}
