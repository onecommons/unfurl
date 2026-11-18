// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Crate-wide [`Error`] enum and [`Result`] alias.
//!
//! Every public fallible operation in the crate returns
//! [`Result<T, Error>`](Result). The variants distinguish I/O,
//! database, git, and parser failures from semantic CRUD errors
//! (`NotFound`, `AlreadyExists`, `Conflict`).

use crate::CommitRef;

/// All errors surfaced by the public API.
///
/// Variants split into three groups:
///
/// 1. **Underlying-layer failures** wrap errors from the database
///    layer ([`Db`](Self::Db), [`Migrate`](Self::Migrate)), git
///    ([`Git`](Self::Git)), I/O ([`Io`](Self::Io)), or the document
///    parsers ([`Yaml`](Self::Yaml), [`Json`](Self::Json)).
/// 2. **Semantic CRUD failures**: [`NotFound`](Self::NotFound),
///    [`AlreadyExists`](Self::AlreadyExists), and
///    [`Conflict`](Self::Conflict) — the last is raised when the
///    optimistic-concurrency token supplied to a CRUD call doesn't
///    match the row's recorded commit.
/// 3. **Misuse**: [`UnknownFormat`](Self::UnknownFormat),
///    [`InvalidPointer`](Self::InvalidPointer), [`OutOfScope`](Self::OutOfScope),
///    [`InvalidPathspec`](Self::InvalidPathspec),
///    [`InvalidSearch`](Self::InvalidSearch), [`Other`](Self::Other).
///
/// `Conflict` always rolls back its enclosing transaction before being
/// returned, so the database is left untouched.
#[derive(Debug, thiserror::Error)]
#[non_exhaustive]
pub enum Error {
    /// A `sqlx` query, decode, or pool error.
    #[error("database error: {0}")]
    Db(#[from] sqlx::Error),
    /// A schema migration failed.
    #[error("migration error: {0}")]
    Migrate(#[from] sqlx::migrate::MigrateError),
    /// The working tree's HEAD is on another branch than the handle was
    /// opened for: reopen to work on that branch.
    #[error("the working tree moved from branch {expected} to {found}; reopen it")]
    BranchChanged {
        /// The branch the handle was opened for.
        expected: String,
        /// The branch HEAD is on now.
        found: String,
    },
    /// A read's `since_version` is below the view's `reset_version`: rows
    /// it saw may have left the view without a tombstone, so re-read it
    /// whole.
    #[error("since_version {since} is before the view was reset at {reset_version}; re-read it")]
    Reset {
        /// The cursor the read was given.
        since: i64,
        /// The view's `reset_version`.
        reset_version: i64,
    },
    /// The working tree's HEAD is detached (a rebase or bisect in
    /// progress, a commit checked out): scan again once a branch is.
    #[error("the working tree's HEAD is detached; check out {branch} to scan it")]
    Detached {
        /// The branch the handle was opened for.
        branch: String,
    },
    /// A `since_version` cursor, or a watermark, over worktrees of more
    /// than one version family: their versions are separate counters.
    #[error(
        "a version cursor can't span {families} version families; narrow the read to one origin"
    )]
    CursorAcrossFamilies {
        /// How many families the read's worktrees belong to.
        families: i64,
    },
    /// Deleting a family's root worktree while other worktrees belong to
    /// the family: their segments draw versions from its sequence.
    #[error("the worktree is the root of a family {members} other worktrees belong to")]
    FamilyInUse {
        /// How many other worktrees belong to the family.
        members: i64,
    },
    /// A `gitoxide` operation failed; the inner string is the
    /// upstream gix error formatted for display.
    #[error("git error: {0}")]
    Git(String),
    /// Filesystem I/O failed (typically while reading or writing
    /// tracked files inside the working tree).
    #[error("io error: {0}")]
    Io(#[from] std::io::Error),
    /// YAML parse failure. `path` identifies the offending file;
    /// `message` is the upstream parser diagnostic.
    #[error("yaml error in {path}: {message}")]
    Yaml {
        /// Working-tree-relative path of the offending file.
        path: String,
        /// Upstream parser diagnostic.
        message: String,
    },
    /// JSON parse failure. `path` identifies the offending file;
    /// `source` is the underlying [`serde_json::Error`].
    #[error("json parse error in {path}: {source}")]
    Json {
        /// Working-tree-relative path of the offending file.
        path: String,
        /// Underlying serde_json parse error.
        #[source]
        source: serde_json::Error,
    },
    /// A failure from [`unfurl_merge`] — reading or rewriting a
    /// document, including the literate markdown path.
    #[error(transparent)]
    Merge(#[from] unfurl_merge::MergeError),

    /// A caller asked for a [`crate::DataFormat`] that isn't
    /// registered in the [`crate::FormatRegistry`].
    #[error("unknown format: {0}")]
    UnknownFormat(String),
    /// A JSON-pointer string couldn't be parsed.
    #[error("invalid JSON pointer: {0}")]
    InvalidPointer(String),
    /// A CRUD call targets a record that doesn't exist (or is a
    /// tombstoned row, which surfaces as not-present).
    #[error("record not found: {file_path}#{path}")]
    NotFound {
        /// Working-tree-relative path of the file the record lives in.
        file_path: String,
        /// Parent JSON-pointer the record was looked up under.
        path: String,
    },
    /// A write naming no file is of a key live in more than one: it has
    /// to name the one it means.
    #[error("{path}/{key} is in more than one file ({}): name the one to write", files.join(", "))]
    Ambiguous {
        /// Parent JSON-pointer the records sit under.
        path: String,
        /// Their key within it.
        key: String,
        /// The files holding a live record at it.
        files: Vec<String>,
    },
    /// `create_record` was called for a `(file_path, path, key)` that
    /// is already present and live (not tombstoned).
    #[error("record already exists: {file_path}#{path}")]
    AlreadyExists {
        /// Working-tree-relative path of the file.
        file_path: String,
        /// Parent JSON-pointer the conflicting record sits under.
        path: String,
    },
    /// Optimistic-concurrency check failed; the enclosing transaction
    /// was rolled back before this error was returned.
    ///
    /// `expected` is the [`CommitRef`] the caller passed; `actual` is
    /// the row's current `commit_id` (`None` when the row is pending
    /// or absent).
    #[error("commit conflict at {file_path}#{path}: expected {expected:?}, actual {actual:?}")]
    Conflict {
        /// Working-tree-relative path of the file.
        file_path: String,
        /// Parent JSON-pointer the row sits under.
        path: String,
        /// Token supplied by the caller.
        expected: CommitRef,
        /// Row's current `commit_id` (or `None` if pending / absent).
        actual: Option<String>,
    },
    /// A record written by [`crate::SyncedRepo::apply_batch_checked`]
    /// fails its format's [`crate::DataFormat::validate_record`]. The
    /// batch was rolled back, so nothing in it was written.
    #[error("invalid record {file_path}#{path}/{key}: {message}")]
    Invalid {
        /// Working-tree-relative path of the file.
        file_path: String,
        /// Parent JSON-pointer the record sits under.
        path: String,
        /// The record's key.
        key: String,
        /// What the format found wrong with it.
        message: String,
    },
    /// `HEAD` moved after the scan a commit was based on, so nothing was
    /// committed; [`crate::SyncedRepo::commit_repository`] can be retried,
    /// and scans again first.
    #[error("HEAD moved from {expected:?} to {found:?} before the commit was made")]
    HeadMoved {
        /// The commit the scan took in, or `None` for an unborn branch.
        expected: Option<String>,
        /// Where `HEAD` is now.
        found: Option<String>,
    },
    /// [`crate::SyncedRepo::write_file`] lost the race to write `file_path`
    /// to another writer every time it rendered it.
    #[error("{file_path} kept changing while it was being written")]
    FileChanged {
        /// Working-tree-relative path of the file.
        file_path: String,
    },
    /// A branch can't be created under `branch`: the ref, or a worktree of
    /// that branch, already exists.
    #[error("branch {branch} already exists")]
    BranchExists {
        /// The branch name, without `refs/heads/`.
        branch: String,
    },
    /// The commit the worktree last saw isn't in the repository, a new
    /// clone of a remote that never got it, say, and rebuilding the
    /// worktree's committed view from HEAD would lose `lost` records
    /// committed since. Nothing changed; [`crate::ScanOptions::rebuild_missing`]
    /// rebuilds anyway. A deletion since isn't counted: the record comes
    /// back.
    #[error("the worktree's last commit {commit} isn't in the repository: rebuilding from HEAD would lose {lost} committed records")]
    CommitMissing {
        /// The commit the worktree last saw.
        commit: String,
        /// How many committed records the rebuild would lose.
        lost: usize,
        /// A `since_version` whose read includes them: every record written
        /// after the nearest commit HEAD has that this database made.
        /// `None` when HEAD has none.
        since: Option<i64>,
    },
    /// A write to `file_path`, which is outside what its writer may write:
    /// the pathspecs a handle was opened with (see
    /// [`crate::SyncedRepo::open_with`]), or a path prefix (see
    /// [`crate::SyncedRepo::set_owned_prefix`]).
    #[error("{file_path} is outside {within}")]
    OutOfScope {
        /// Working-tree-relative path of the file.
        file_path: String,
        /// What it's outside, as the message names it.
        within: String,
    },
    /// A read over a branch that owns a path prefix ([`crate::Layers`])
    /// can't take the branch's view there: main's rows under the prefix
    /// aren't those the branch's view was made from, as after a merge that
    /// changed them, or main's own edit there. Rebase the branch onto
    /// main's head.
    #[error("worktree {worktree_id} is stale: main's rows under its prefix changed")]
    Stale {
        /// The branch.
        worktree_id: i64,
    },
    /// A [`crate::RecordQuery::text`] that can't be searched for.
    #[error("can't search for {text:?}: {reason}")]
    InvalidSearch {
        /// The text, shortened if it's too long.
        text: String,
        /// What it lacks or has.
        reason: String,
    },
    /// A pathspec given to [`crate::SyncedRepo::open_with`] doesn't parse,
    /// uses attribute magic, or reaches outside the working tree.
    #[error("invalid pathspec {pathspec:?}: {message}")]
    InvalidPathspec {
        /// The pathspec as given.
        pathspec: String,
        /// What's wrong with it.
        message: String,
    },
    /// Catch-all for failure cases that don't fit the variants above.
    #[error("{0}")]
    Other(String),
}

/// Convenience alias for `std::result::Result<T, Error>`.
pub type Result<T> = std::result::Result<T, Error>;
