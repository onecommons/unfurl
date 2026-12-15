// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Sync JSON and YAML records from a git working tree into SQL.
//!
//! The crate parses YAML and JSON files in a working tree, indexes
//! records into SQLite or Postgres via [`sqlx`](https://docs.rs/sqlx), lets callers mutate
//! those records via a CRUD API using git commits as optimistic-concurrency tokens,
//! writes the changes back to disk, and commits them through
//! [`gitoxide`](https://docs.rs/gix). Out-of-the-box support for the
//! cloudmap format ships in [`formats::cloudmap`].
//!
//! # Architecture
//!
//! - [`SyncedRepo`] is the top-level handle, bundling a sqlx pool, the
//!   gix repository path, and a [`FormatRegistry`].
//! - [`DataFormat`] classifies parsed values, declares which top-level
//!   keys hold records, and exposes graph helpers used by
//!   [`SyncedRepo::find_records_follow`].
//! - The shipped concrete format is [`CloudMapFormat`].
//!
//! # YAML round-trip
//!
//! Files are modified in place: [`SyncedRepo::save_changes`] reads the
//! existing file from disk, applies in-flight record changes
//! (`commit_id IS NULL`) — set, replace, or delete — and writes the
//! result back. Untouched keys preserve their original ordering and
//! content. YAML parsing and serialization uses [`serde_saphyr`](https://docs.rs/serde_saphyr),
//! reading YAML 1.2: only `true` and `false` are booleans.
//!
//! # Backends
//!
//! SQLite is always compiled in. Postgres is opt-in via the
//! `postgres` cargo feature. Both backends can be linked together; the
//! [`Db`] enum dispatches at runtime. SQLite ≥ 3.45 is required for
//! its native JSONB type.
//!
//! # Example
//!
//! ```no_run
//! use unfurl_git_sync::{DbConfig, FormatRegistry, RecordQuery, ScanOptions, SyncedRepo};
//!
//! # async fn run() -> unfurl_git_sync::Result<()> {
//! let sync = SyncedRepo::open(
//!     "/path/to/working/dir",
//!     DbConfig::Sqlite { url: "sqlite::memory:".into() },
//!     FormatRegistry::with_builtins(),
//! )
//! .await?;
//!
//! sync.update_from_working_dir(ScanOptions::default()).await?;
//! let repos = sync
//!     .find_records(&RecordQuery::default().path("/repositories"))
//!     .await?;
//! # let _ = repos;
//! # Ok(())
//! # }
//! ```

#![deny(rust_2018_idioms)]

mod branches;
pub mod commit;
mod conflict;
mod crud;
pub mod db;
mod dir;
mod document;
pub mod error;
pub mod export;
mod fork;
pub mod format;
pub mod formats;
pub mod git;
mod ids;
mod layers;
mod merge;
pub mod model;
mod owned;
mod rebase;
pub mod rollup;
mod scan;
mod scope;
mod segments;
pub mod sync;

#[doc(inline)]
pub use commit::CommitId;
#[cfg(feature = "fault-injection")]
pub use db::across::{reading_every_row, walking_rows};
#[doc(inline)]
pub use db::{Db, DbConfig, Pool};
#[doc(inline)]
pub use dir::SyncedDir;
#[doc(inline)]
pub use error::{Error, Result};
#[doc(inline)]
pub use format::{
    DataFormat, Edge, EdgeKind, FormatRegistry, KeyOrder, Order, SectionKind, Validation,
    ValidationAt, ValidationError,
};
#[doc(inline)]
pub use formats::cloudmap::CloudMapFormat;
#[doc(inline)]
pub use layers::Layers;
#[doc(inline)]
pub use model::{
    canonical_facet_key, canonical_json_text, Applied, BatchOp, BatchOutcome, BranchRebased,
    CommitOptions, CommitRollup, Committed, ConflictState, Cursor, Exported, FacetColumnRow,
    FacetPath, FacetRows, FacetSpec, Failed, File, FileFailure, FollowSpec, Followed, Forked,
    HeldRecord, JsonQuery, MergedUpstream, OpenOptions, PathStep, QueryOp, Rebased, Record,
    RecordConflict, RecordConflictKind, RecordQuery, Resolution, RollupTxn, ScanOptions,
    SyncOutcome, Txn, TxnMeta, TxnRecord, TypeClosure, ValidationFailure, WorkingDir, Worktree,
    WorktreeFilter, WriteFileOutcome, WriteOutcome, PREFIX_WILDCARD, WILDCARD,
};
#[doc(inline)]
pub use rollup::parse_commit_rollup;
pub use sync::{CommitRef, SyncedRepo};
