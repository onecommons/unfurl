// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Plain-old-data structs returned from the database.
//!
//! Each struct mirrors one row of its corresponding SQL table, plus
//! [`WorkingDir`] (a derived view over the gix repo) and
//! [`SyncOutcome`] (a return value).

use crate::error::{Error, Result};
use serde::{Deserialize, Serialize};

use crate::commit::CommitId;

/// One row of the `worktree` table — a `(origin, branch)` pair the
/// crate has indexed.
///
/// `commit_id` is the most recent HEAD oid observed on the branch; it
/// advances whenever [`crate::SyncedRepo::update_from_working_dir`] or
/// [`crate::SyncedRepo::commit_repository`] runs.
#[derive(Debug, Clone, Serialize, Deserialize, sqlx::FromRow)]
pub struct Worktree {
    /// Auto-assigned primary key.
    pub id: i64,
    /// Stable identity of the repository, as
    /// [`crate::git::normalize_git_url_hard`] renders it — scheme,
    /// credentials, `.git` suffix and fragment removed, host lower-cased,
    /// e.g. `unfurl.cloud/onecommons/cloudmap`. Falls back to the
    /// working-tree path when no remote is configured, and to an empty
    /// string when there is neither (a bare repo without a remote).
    ///
    /// Normalized so that the same repository cloned over https by one
    /// user and ssh by another is one worktree rather than two, which
    /// matters because everything else — records, versions, the audit
    /// trail — hangs off this row. The same function backs python's
    /// repository identity, so the two agree.
    ///
    /// Note it is *one* remote's URL, not a chosen one:
    /// `gix::Repository::remote_names` returns a sorted set, so a
    /// repository with several remotes yields whichever name sorts first
    /// — not necessarily `origin`. A caller needing a specific identity
    /// has to supply it rather than let it be derived.
    pub origin: String,
    /// Short branch name, e.g. `main`.
    pub branch: String,
    /// Last HEAD oid the crate has observed for this `(origin, branch)`.
    pub commit_id: Option<CommitId>,
    /// Working-tree-relative path of the file new records go to when a
    /// CRUD call passes `file_path = None`. Set on the first
    /// [`crate::SyncedRepo::update_from_working_dir`] run; never
    /// overwritten afterwards (operators can pin it manually).
    pub default_file_path: Option<String>,
    /// For a branch [`crate::SyncedRepo::export_conflicts`] hasn't
    /// finished exporting to: the branch of the worktree exporting.
    pub exporting_from: Option<String>,
    /// Whether the repository is public: [`PUBLIC`], [`PRIVATE`], or `None`
    /// until something finds out (see [`crate::db::Db::set_visibility`]).
    pub visibility: Option<String>,
    /// The branch the repository's HEAD names, or `None` until something
    /// finds out (see [`crate::db::Db::set_default_branch`]).
    pub default_branch: Option<String>,
    /// Whether a server cloning the worktrees clones this one's branch at
    /// startup: not one without a checkout (a recovery's, an export's, a
    /// [`crate::SyncedRepo::fork_branch`]'s), nor one brought up on demand.
    pub clone_on_start: bool,
    /// Whether its checkout holds commits its remote doesn't have yet,
    /// which a server pushes at startup.
    pub push_pending: bool,
    /// The path prefix it owns, ending in `/`: the files under it are its
    /// to write (see [`crate::SyncedRepo::set_owned_prefix`]).
    pub owned_prefix: Option<String>,
}

/// What [`crate::SyncedRepo::fork_branch`] made: the worktree, and whether
/// this call created it rather than finding it made.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[non_exhaustive]
pub struct Forked {
    pub worktree_id: i64,
    pub created: bool,
}

/// A [`Worktree::visibility`]: anyone may read the repository.
pub const PUBLIC: &str = "public";
/// A [`Worktree::visibility`]: only those with access may read it.
pub const PRIVATE: &str = "private";

impl Worktree {
    /// Whether the repository is public, or not known to be private.
    pub fn is_public_or_unknown(&self) -> bool {
        self.visibility.as_deref() != Some(PRIVATE)
    }

    /// The repository's default branch: `main` until one is recorded.
    pub fn default_branch(&self) -> &str {
        self.default_branch.as_deref().unwrap_or("main")
    }
}

/// One row of the `file` table — a tracked file within a worktree.
///
/// `format` is the [`crate::DataFormat::name`] that classified the
/// file's contents on the most recent
/// [`crate::SyncedRepo::update_from_working_dir`]; `commit_id` is the
/// last-known commit that touched this path.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[non_exhaustive]
pub struct File {
    /// Foreign key into [`Worktree`].
    pub worktree_id: i64,
    /// Working-tree-relative path of the file.
    pub path: String,
    /// Name of the [`crate::DataFormat`] that classified this file.
    pub format: String,
    /// Last commit oid known to have touched this path.
    pub commit_id: Option<CommitId>,
    /// Blob OID of the exact bytes this file's records were parsed from,
    /// or `None` for a file registered by a record write rather than a
    /// scan.
    ///
    /// Compared against the file's current contents before a write, to
    /// catch an edit the database never took in. `commit_id` cannot
    /// serve: it names the commit that last touched the path, so an
    /// uncommitted edit leaves it unchanged.
    pub source_oid: Option<String>,
    /// Blob OID at the head commit whose records the worktree's
    /// committed segments hold, or `None` when that commit doesn't have
    /// the file. Compared against HEAD's blob by a scan.
    pub committed_oid: Option<String>,
    /// The database owes the worktree a removal of this file.
    ///
    /// Set by [`crate::SyncedRepo::delete_file`], which tombstones every
    /// record in the file alongside it. The next
    /// [`crate::SyncedRepo::save_changes`] removes the file from disk
    /// and the next [`crate::SyncedRepo::commit_repository`] stages that
    /// and drops this row.
    pub deleted: bool,
}

/// A search over a record's JSON contents: the value at `tokens` has to match
/// `value`.
///
/// A scalar `value` matches when the value at the path *is* it or is an array
/// containing it, so an array and a scalar are searched the same way and no
/// knowledge of the record's shape is needed. An array `value` instead means
/// exact equality -- same elements, same order.
///
/// To match a member of an object, put the member's key in the path. Object
/// literals are rejected: postgres compares them structurally while sqlite
/// compares the rendered text, so the two backends would disagree on key
/// order. Wildcards in the path aren't supported.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum QueryOp {
    /// The value at the path is the query value (or contains it, for an
    /// array; or equals it exactly, for an array query value).
    Equals,
    /// The value at the path is a string starting with the query value -- or
    /// an array with an element that does. Non-strings never match.
    StartsWith,
    /// The path resolves at all. A `null` or an empty array/object counts as
    /// existing; only a missing path doesn't. The query value is unused.
    Exists,
    /// The opposite of [`Self::Equals`]: a record matches exactly when
    /// `Equals` wouldn't, so a path that doesn't resolve matches too.
    NotEquals,
    /// The opposite of [`Self::Exists`]: the path doesn't resolve. The query
    /// value is unused.
    Missing,
    /// The opposite of [`Self::StartsWith`].
    NotStartsWith,
    /// One of the values at the path is a name in the query value, an array
    /// of strings. The values are the ones a facet on the path counts: a
    /// string itself, an array's elements, an object's keys. Values that
    /// aren't strings never match.
    In,
    /// The opposite of [`Self::In`].
    NotIn,
}

impl QueryOp {
    /// Whether the operator is the opposite of another: its clause is that
    /// operator's, negated.
    pub fn negates(self) -> bool {
        matches!(
            self,
            Self::NotEquals | Self::Missing | Self::NotStartsWith | Self::NotIn
        )
    }

    /// The operator's opposite.
    pub fn negated(self) -> Self {
        match self {
            Self::Equals => Self::NotEquals,
            Self::NotEquals => Self::Equals,
            Self::StartsWith => Self::NotStartsWith,
            Self::NotStartsWith => Self::StartsWith,
            Self::Exists => Self::Missing,
            Self::Missing => Self::Exists,
            Self::In => Self::NotIn,
            Self::NotIn => Self::In,
        }
    }
}

/// Which way [`JsonQuery::types`] expands a query's names through the
/// `extends` lists of the `/types` records.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TypeClosure {
    /// Each name and every type whose `extends` reaches it.
    Subtypes,
    /// Each name and every type its `extends` reaches.
    Supertypes,
}

/// The filters of a record search, as one value.
///
/// Every field is optional and `AND`ed with the rest, so
/// [`Default::default()`] searches everything and a caller names only what
/// it wants to narrow, with the builder method named after each field:
///
/// ```
/// use unfurl_git_sync::RecordQuery;
/// let q = RecordQuery::default().path("/artifacts").limit(50);
/// ```
///
/// Grouping them keeps [`crate::SyncedRepo::find_records`] and the SQL
/// builders behind it to a readable argument list, and means adding a
/// filter doesn't ripple through every call site.
#[derive(Debug, Clone, Default, PartialEq)]
#[non_exhaustive]
pub struct RecordQuery {
    /// The worktrees to read: `None` is the handle's own, otherwise every
    /// worktree the filter matches.
    pub worktrees: Option<WorktreeFilter>,
    /// Restrict to one cloudmap file; `None` spans every file in the worktree.
    pub file_path: Option<String>,
    /// The one worktree [`Self::file_path`] restricts: the rows of every
    /// other worktree the read covers pass whole, as do those of a segment
    /// another one's view also holds. `None` restricts every row.
    pub file_worktree: Option<i64>,
    /// Restrict to one section, e.g. `/artifacts`.
    pub path: Option<String>,
    /// Restrict to any of these sections; an empty list matches nothing.
    pub paths: Option<Vec<String>>,
    /// Restrict to one record key.
    pub key: Option<String>,
    /// Restrict to any of these record keys; an empty list matches nothing.
    pub keys: Option<Vec<String>>,
    /// Restrict to these `(path, key)` pairs; an empty list matches nothing.
    pub path_keys: Option<Vec<(String, String)>>,
    /// Also match a record one of whose [`Alias`] rows carries `key`; with
    /// `keys`, any record at the key of one whose alias carries one of them.
    /// A no-op without either.
    pub alias: bool,
    /// Only records whose `version` is greater than this. Refused with
    /// [`crate::Error::Reset`] below the view's `reset_version`, and with
    /// [`crate::Error::CursorAcrossFamilies`] when [`Self::worktrees`]
    /// spans version families.
    pub since_version: Option<i64>,
    /// Only records declaring one of these names as a key of their `type`
    /// object.
    pub type_names: Option<Vec<String>>,
    /// Also match every subtype of `type_names`: every `/types` record
    /// whose `extends` list reaches one of them, transitively, read from
    /// the same worktrees and `file_path` as the records.
    pub subtypes: bool,
    /// Only records whose JSON satisfies *every* one of these
    /// predicates (ANDed; empty means no content filter). Each
    /// predicate is applied independently — two filters may be
    /// satisfied by different elements of the same array.
    pub json_queries: Vec<JsonQuery>,
    /// Only records satisfying at least one predicate of every group: a
    /// group's predicates OR together, and the groups AND with each other
    /// and with [`Self::json_queries`]. An empty group matches nothing.
    pub json_any: Vec<Vec<JsonQuery>>,
    /// Only records containing this text, ignoring the case of ASCII
    /// letters, in their key, a string value, or an object key with a
    /// character outside `[A-Za-z0-9_]` other than their own `type`'s. It
    /// needs 3 letters or digits in a row, no line break or NUL, and at most
    /// 256 characters ([`crate::Error::InvalidSearch`]).
    pub text: Option<String>,
    /// Exclusive lower bound on the result order: the paging cursor.
    /// Being a value rather than a row reference, it stays usable after
    /// the record it names is deleted.
    pub after: Option<Cursor>,
    /// Cap on how many records come back.
    pub limit: Option<i64>,
    /// Never end a page part-way through a `(path, key)`: when `limit`
    /// would cut between two records sharing one, carry on to the end of
    /// that group even though the page then exceeds `limit`.
    ///
    /// Needed by any caller that collapses or merges records sharing a
    /// `(path, key)` — the cloudmap document model does, since a response
    /// is `{section: {key: value}}`. Such a caller has to see a whole
    /// group at once to decide what it becomes, and a group split across
    /// two pages is decided twice, from half the information each time.
    ///
    /// It also lets the cursor stay coarse. Resuming after `(path, key)`
    /// is only correct if the page ended on a group boundary; otherwise
    /// the remainder of a split group is never asked for again, and
    /// vanishes with no error.
    pub whole_groups: bool,
    /// Also return tombstones — records deleted since they were written.
    ///
    /// Off by default, because a live view of a section has no use for
    /// them. Pair it with [`Self::since_version`]: a caller catching up
    /// from a watermark needs to learn that a record *went away*, which
    /// is otherwise unobservable — its row simply stops being returned.
    /// Check [`Record::deleted`] to tell a tombstone from a live record.
    pub include_deleted: bool,
    /// Also return the file's side of conflicted records — see
    /// [`ConflictState`].
    ///
    /// Off by default, so an ordinary read sees one row per record: the
    /// database's own. Turn it on to see both sides at once, and read
    /// [`Record::conflict`] to tell them apart.
    pub include_conflicts: bool,
    /// For a read over a branch that owns a path prefix
    /// ([`crate::Layers`]): that branch, whose rows under the prefix the
    /// read takes, and the worktree it's read over, whose rows elsewhere.
    pub(crate) layered: Option<Layered>,
}

/// What [`crate::SyncedDir::follow_records_with`] walks.
#[derive(Debug, Clone, Default)]
pub struct FollowSpec {
    /// The most records it returns.
    pub limit: u32,
    /// Ids of records the caller holds, which it doesn't return.
    pub exclude: Vec<i64>,
    /// The paths it takes from the starting records, each a relationship
    /// ([`crate::Edge::label`]) per hop, ending at the path's last hop; `None`
    /// for every edge [`crate::DataFormat::follow`] gives, as far as `limit`
    /// allows. A path walk passes through records it doesn't return: the
    /// starting ones, `exclude`'s, and those `since_version` leaves out.
    pub paths: Option<Vec<Vec<String>>>,
}

/// What [`crate::SyncedDir::follow_records_with`] found.
#[derive(Debug, Default)]
pub struct Followed {
    pub records: Vec<Record>,
    /// Whether `limit` stopped the walk before it found everything it
    /// would have.
    pub truncated: bool,
}

/// The two worktrees of a layered read ([`RecordQuery::layered`]).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Layered {
    /// The worktree read under the branch.
    pub(crate) base: i64,
    /// The branch, which owns a path prefix.
    pub(crate) upper: i64,
}

/// Which worktrees in the database a read covers: those matching every
/// field set, so the default matches all of them.
#[derive(Debug, Clone, Default, PartialEq, Eq, Hash)]
pub struct WorktreeFilter {
    /// The repository, in any spelling of its url.
    pub origin: Option<String>,
    /// The branch, with or without `refs/heads/`.
    pub branch: Option<String>,
    /// Only these worktrees, by id; none for an empty list.
    pub ids: Option<Vec<i64>>,
}

impl WorktreeFilter {
    /// `AND w.id IN (..)` for [`Self::ids`], to append to a `WHERE` on the
    /// `worktree` table aliased `w`; empty without them. The ids are
    /// integers, so they're written into the statement as they are.
    pub(crate) fn ids_sql(filter: Option<&WorktreeFilter>) -> String {
        match filter.and_then(|f| f.ids.as_deref()) {
            None => String::new(),
            Some([]) => " AND 1 = 0".to_string(),
            Some(ids) => {
                let ids: Vec<String> = ids.iter().map(i64::to_string).collect();
                format!(" AND w.id IN ({})", ids.join(", "))
            }
        }
    }

    /// `origin` and `branch` as the `worktree` table stores them.
    pub(crate) fn normalized(&self) -> (Option<String>, Option<String>) {
        (
            self.origin
                .as_deref()
                .map(crate::git::normalize_git_url_hard),
            self.branch
                .as_deref()
                .map(|b| b.strip_prefix("refs/heads/").unwrap_or(b).to_string()),
        )
    }
}

/// Where a page of [`crate::SyncedRepo::find_records`] resumes.
///
/// Results are ordered by `(path, key, file_path, worktree_id)` — a
/// total order, because that is the `record` table's unique index
/// rearranged. Keyset paging needs one: with a partial order, ties break
/// however the query planner feels and two runs can disagree about which
/// row a cursor sits after.
///
/// The cursor may be *coarser* than that order, and the right coarseness
/// depends on what the caller treats as one record:
///
/// - `path` and `key` alone resume after every row sharing them. This
///   suits the cloudmap document model, where a response is
///   `{section: {key: value}}` and two records sharing a key cannot both
///   be represented — so a finer cursor would resume mid-group and hand
///   back a record the client already has.
/// - Adding `file_path` distinguishes the two records two files may
///   legitimately hold at the same `(path, key)`.
/// - Adding `worktree_id` as well distinguishes one logical record seen
///   in two worktrees — an upstream and a per-user draft, say — which a
///   caller merging them wants to see both halves of.
///
/// Components apply as a prefix: `worktree_id` is ignored without
/// `file_path`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Cursor {
    /// Parent JSON-pointer of the last record on the previous page.
    pub path: String,
    /// Its record key.
    pub key: String,
    /// Its file, to resume within a `(path, key)` shared by two files.
    pub file_path: Option<String>,
    /// Its worktree, to resume within a `(path, key, file_path)` present
    /// in more than one.
    pub worktree_id: Option<i64>,
}

impl Cursor {
    /// Resume after `(path, key)` regardless of file or worktree.
    pub fn new(path: impl Into<String>, key: impl Into<String>) -> Self {
        Self {
            path: path.into(),
            key: key.into(),
            file_path: None,
            worktree_id: None,
        }
    }

    /// The ordering columns this cursor constrains, as a prefix of the
    /// `ORDER BY`. Shared by both dialects so the comparison and the
    /// bind list cannot disagree about how many values there are.
    pub(crate) fn columns(&self) -> &'static [&'static str] {
        match (&self.file_path, self.worktree_id) {
            (Some(_), Some(_)) => &["r.path", "r.key", "r.file_path", "v.worktree_id"],
            (Some(_), None) => &["r.path", "r.key", "r.file_path"],
            _ => &["r.path", "r.key"],
        }
    }
}

impl RecordQuery {
    /// With [`Self::worktrees`] set to `worktrees`.
    pub fn worktrees(mut self, worktrees: WorktreeFilter) -> Self {
        self.worktrees = Some(worktrees);
        self
    }

    /// With [`Self::file_path`] set to `file_path`.
    pub fn file_path(mut self, file_path: impl Into<String>) -> Self {
        self.file_path = Some(file_path.into());
        self
    }

    /// With [`Self::file_worktree`] set to `worktree_id`.
    pub fn file_worktree(mut self, worktree_id: i64) -> Self {
        self.file_worktree = Some(worktree_id);
        self
    }

    /// With [`Self::path`] set to `path`.
    pub fn path(mut self, path: impl Into<String>) -> Self {
        self.path = Some(path.into());
        self
    }

    /// With [`Self::paths`] set to `paths`.
    pub fn paths<S: Into<String>>(mut self, paths: impl IntoIterator<Item = S>) -> Self {
        self.paths = Some(paths.into_iter().map(Into::into).collect());
        self
    }

    /// With [`Self::key`] set to `key`.
    pub fn key(mut self, key: impl Into<String>) -> Self {
        self.key = Some(key.into());
        self
    }

    /// With [`Self::keys`] set to `keys`.
    pub fn keys(mut self, keys: impl IntoIterator<Item = String>) -> Self {
        self.keys = Some(keys.into_iter().collect());
        self
    }

    /// With [`Self::since_version`] set to `since_version`.
    pub fn since_version(mut self, since_version: i64) -> Self {
        self.since_version = Some(since_version);
        self
    }

    /// With [`Self::after`] set to `after`.
    pub fn after(mut self, after: Cursor) -> Self {
        self.after = Some(after);
        self
    }

    /// With [`Self::limit`] set to `limit`.
    pub fn limit(mut self, limit: i64) -> Self {
        self.limit = Some(limit);
        self
    }

    /// With [`Self::type_names`] set to `names`.
    pub fn type_names<S: Into<String>>(mut self, names: impl IntoIterator<Item = S>) -> Self {
        self.type_names = Some(names.into_iter().map(Into::into).collect());
        self
    }

    /// With [`Self::text`] set to `text`.
    pub fn text(mut self, text: impl Into<String>) -> Self {
        self.text = Some(text.into());
        self
    }

    /// With [`Self::json_queries`] set to `queries`.
    pub fn json_queries(mut self, queries: impl IntoIterator<Item = JsonQuery>) -> Self {
        self.json_queries = queries.into_iter().collect();
        self
    }

    /// With [`Self::path_keys`] set to `pairs`.
    pub fn path_keys(mut self, pairs: impl IntoIterator<Item = (String, String)>) -> Self {
        self.path_keys = Some(pairs.into_iter().collect());
        self
    }

    /// With [`Self::json_any`] set to `groups`.
    pub fn json_any(mut self, groups: impl IntoIterator<Item = Vec<JsonQuery>>) -> Self {
        self.json_any = groups.into_iter().collect();
        self
    }

    /// With [`Self::alias`] set to `alias`.
    pub fn alias(mut self, alias: bool) -> Self {
        self.alias = alias;
        self
    }

    /// With [`Self::subtypes`] set to `subtypes`.
    pub fn subtypes(mut self, subtypes: bool) -> Self {
        self.subtypes = subtypes;
        self
    }

    /// With [`Self::whole_groups`] set to `whole_groups`.
    pub fn whole_groups(mut self, whole_groups: bool) -> Self {
        self.whole_groups = whole_groups;
        self
    }

    /// With [`Self::include_deleted`] set to `include_deleted`.
    pub fn include_deleted(mut self, include_deleted: bool) -> Self {
        self.include_deleted = include_deleted;
        self
    }

    /// With [`Self::include_conflicts`] set to `include_conflicts`.
    pub fn include_conflicts(mut self, include_conflicts: bool) -> Self {
        self.include_conflicts = include_conflicts;
        self
    }

    /// Whether the alias OR-clause applies: it is a no-op without a key.
    pub(crate) fn alias_active(&self) -> bool {
        self.alias && self.key.is_some()
    }

    /// The type filter to apply, if any.
    ///
    /// An empty name list matches nothing under `?|` / `IN ()`, so it is
    /// reported as "no filter" instead — callers building a list from a
    /// subtype expansion don't have to special-case an empty result.
    pub(crate) fn effective_type_names(&self) -> Option<&[String]> {
        self.type_names.as_deref().filter(|t| !t.is_empty())
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct JsonQuery {
    /// Unescaped JSON-Pointer reference tokens, e.g.
    /// `["metadata", "discovery", "sources"]`. A [`WILDCARD`] token steps
    /// into every member of an object and every element of an array, and
    /// the query matches if it matches at any of them.
    pub tokens: Vec<String>,
    /// The value to compare against.
    pub value: serde_json::Value,
    /// How to compare it.
    pub op: QueryOp,
    /// For [`QueryOp::In`] and [`QueryOp::NotIn`]: expand the names in
    /// `value` this way before the search, from the `/types` records in the
    /// same worktrees and `file_path` as the records searched. A name without
    /// a type record expands to itself.
    pub types: Option<TypeClosure>,
    /// Compare the string `value` with the record's key and the keys of its
    /// [`Alias`] rows instead of a value in its JSON; `tokens` is then
    /// empty. Its operator is one of [`QueryOp::Equals`],
    /// [`QueryOp::StartsWith`] and their opposites, and the opposites match a
    /// record none of whose keys matches.
    pub record_key: bool,
}

/// The [`JsonQuery::tokens`] token written `*` in a filter: every member of
/// an object and every element of an array. A path segment can't be empty,
/// so the empty string is free to stand for it.
pub const WILDCARD: &str = "";

/// The first character of a [`JsonQuery::tokens`] token written `<prefix>*`
/// in a filter, which [`PathStep::Prefix`] reads. A path segment can't hold a
/// backslash, so the character is free to mark one.
pub const PREFIX_WILDCARD: char = '\\';

/// A step of a [`JsonQuery`] path, read from its token.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PathStep<'a> {
    /// The member of an object at this key.
    Member(&'a str),
    /// Every member of an object and every element of an array: [`WILDCARD`].
    Any,
    /// Every member of an object whose key starts with this prefix: a token
    /// starting with [`PREFIX_WILDCARD`].
    Prefix(&'a str),
}

impl<'a> PathStep<'a> {
    /// The step `token` stands for.
    pub fn of(token: &'a str) -> Self {
        match token.strip_prefix(PREFIX_WILDCARD) {
            Some(prefix) => Self::Prefix(prefix),
            None if token == WILDCARD => Self::Any,
            None => Self::Member(token),
        }
    }

    /// Whether the step is a wildcard, either kind.
    pub fn is_wildcard(self) -> bool {
        !matches!(self, Self::Member(_))
    }
}

/// The message for a query [`JsonQuery::new`] and [`JsonQuery::one_of`]
/// refuse a wildcard in.
const WILDCARD_REFUSED: &str = "a path with `*` can't take an array value, `<:` or `:>`";

/// Reject reference tokens the SQL path syntax can't express: empties, and
/// tokens containing a quote or backslash, which `$."…"` paths have no
/// escape for; with `wildcards`, a token may be a wildcard [`PathStep`]
/// instead. Shared by [`JsonQuery::new`] and [`FacetPath::new`].
fn validate_path_tokens(tokens: &[String], wildcards: bool) -> Result<()> {
    let named = |t: &&String| !wildcards || !PathStep::of(t).is_wildcard();
    if tokens.is_empty() || tokens.iter().filter(named).any(|t| t.is_empty()) {
        return Err(Error::Other(
            "json query needs a path of non-empty segments".to_string(),
        ));
    }
    let unquotable = |t: &&String| t.contains('"') || t.contains('\\');
    if let Some(bad) = tokens.iter().filter(named).find(unquotable) {
        return Err(Error::Other(format!(
            "json query path segment {bad:?} can't contain a quote or backslash"
        )));
    }
    Ok(())
}

/// Reference tokens as SQL/JSON path syntax:
/// `$."metadata"."discovery"."sources"`. Every token is quoted so that
/// tokens containing "." or " " resolve; see [`validate_path_tokens`].
///
/// A [`PathStep::Any`] is `.**{1}`, which gives an object's member values
/// and an array's elements; lax mode's `.*` unwraps an array first. A
/// [`PathStep::Prefix`] is `.keyvalue()` filtered on the key, behind a test
/// that the member steps since the last wildcard reach an object:
/// `.keyvalue()` unwraps an array too, and raises on a scalar, which ends
/// the whole `@?` with NULL.
fn sql_path_from(tokens: &[String]) -> String {
    let mut path = String::from("$");
    let mut run = String::new();
    for token in tokens {
        match PathStep::of(token) {
            PathStep::Member(name) => run.push_str(&format!(".\"{name}\"")),
            PathStep::Any => {
                path.push_str(&run);
                path.push_str(".**{1}");
                run.clear();
            }
            PathStep::Prefix(prefix) => {
                let literal = serde_json::Value::from(prefix).to_string();
                path.push_str(&format!(
                    " ? (@{run}.type() == \"object\"){run}.keyvalue() \
                     ? (@.key starts with {literal}).value"
                ));
                run.clear();
            }
        }
    }
    path.push_str(&run);
    path
}

impl JsonQuery {
    /// The path as SQL/JSON path syntax: `$."metadata"."discovery"."sources"`.
    ///
    /// Every token is quoted so that tokens containing "." or " " resolve, and
    /// tokens are rejected up front (see [`JsonQuery::new`]) if they contain a
    /// quote or a backslash, which the path syntax has no escape for.
    pub fn sql_path(&self) -> String {
        sql_path_from(&self.tokens)
    }

    /// The path as SQLite paths, which have no wildcard: the path up to the
    /// first wildcard [`PathStep`], then the path from each wildcard to the
    /// next or to the end, `$` where that is empty.
    ///
    /// ```
    /// use unfurl_git_sync::{JsonQuery, WILDCARD};
    /// let tokens = ["a", WILDCARD, "b", "\\p\"", "c"].map(String::from).to_vec();
    /// let query = JsonQuery::new(tokens, "x".into()).unwrap();
    /// assert_eq!(query.sql_paths(), [r#"$."a""#, r#"$."b""#, r#"$."c""#]);
    /// assert_eq!(
    ///     query.sql_path(),
    ///     r#"$."a".**{1} ? (@."b".type() == "object")."b".keyvalue() ? (@.key starts with "p\"").value."c""#
    /// );
    /// ```
    pub fn sql_paths(&self) -> Vec<String> {
        self.tokens
            .split(|token| PathStep::of(token).is_wildcard())
            .map(sql_path_from)
            .collect()
    }

    /// The path's steps, one per token.
    pub fn steps(&self) -> impl Iterator<Item = PathStep<'_>> {
        self.tokens.iter().map(|token| PathStep::of(token))
    }

    /// The postgres SQL/JSON path for this query, with the value written into
    /// it: `$."metadata"."version"[*] ? (@ == "1.0")`.
    ///
    /// `@?` takes no variables, so the value has to be part of the path. It is
    /// serialized as JSON, which is also jsonpath literal syntax, so strings
    /// arrive quoted and escaped and `true` / `null` / numbers stay bare.
    /// `[*]` is what makes an array and a scalar behave the same: in `lax`
    /// mode (the default) it unwraps an array and wraps a scalar. A query
    /// whose operator [negates](QueryOp::negates) another gets that
    /// operator's path, which its clause negates: jsonpath's own `!=` would
    /// match `["a","b"]` for "a", since one element differs.
    pub fn jsonpath(&self) -> String {
        let literal = serde_json::to_string(&self.value).unwrap_or_else(|_| "null".to_string());
        match self.op {
            // A bare path is an existence test. Postgres can't serve it from a
            // GIN index (the extractor has no value to look up), so this plans
            // as a sequential scan -- see the 20260101000003 migration.
            // `In` reads the values at the path in SQL, not with a jsonpath
            QueryOp::Exists | QueryOp::Missing | QueryOp::In | QueryOp::NotIn => self.sql_path(),
            QueryOp::Equals | QueryOp::NotEquals => {
                format!("{}[*] ? (@ == {literal})", self.sql_path())
            }
            // `starts with` only applies to strings, so a number or a boolean
            // at the path never matches -- which is what the sqlite side gets
            // from its `jq.type = 'text'` guard.
            QueryOp::StartsWith | QueryOp::NotStartsWith => {
                format!("{}[*] ? (@ starts with {literal})", self.sql_path())
            }
        }
    }

    /// The names of an [`QueryOp::In`] or [`QueryOp::NotIn`] query.
    pub fn names(&self) -> Vec<String> {
        let names = self.value.as_array().map(Vec::as_slice).unwrap_or_default();
        names
            .iter()
            .filter_map(|n| n.as_str().map(str::to_string))
            .collect()
    }

    /// Whether this query is an exact match on an array (or, for
    /// [`QueryOp::NotEquals`], its opposite) rather than the "equals or
    /// contains" test a scalar gets.
    pub fn is_exact(&self) -> bool {
        matches!(self.op, QueryOp::Equals | QueryOp::NotEquals) && self.value.is_array()
    }

    /// The value nested under the path, e.g. `{"metadata":{"topics":["a"]}}`.
    ///
    /// Used as postgres' `@>` pre-filter for an exact-array query: containment
    /// is a superset of equality, so it never drops a match, and unlike the
    /// equality test itself it can be served by the GIN index.
    pub fn containment(&self) -> serde_json::Value {
        let mut nested = self.value.clone();
        for token in self.tokens.iter().rev() {
            nested = serde_json::json!({ token.as_str(): nested });
        }
        nested
    }

    /// Build a query, rejecting tokens the path syntax can't express.
    pub fn new(tokens: Vec<String>, value: serde_json::Value) -> Result<Self> {
        validate_path_tokens(&tokens, true)?;
        if value.is_array() && tokens.iter().any(|t| PathStep::of(t).is_wildcard()) {
            return Err(Error::Other(WILDCARD_REFUSED.to_string()));
        }
        if value.is_object() {
            return Err(Error::Other(
                "json query value can't be an object: address a member by putting \
                 its key in the path"
                    .to_string(),
            ));
        }
        Ok(Self {
            tokens,
            value,
            op: QueryOp::Equals,
            types: None,
            record_key: false,
        })
    }

    /// A [`Self::record_key`] query: the record's key, or an alias's, is
    /// `key`.
    pub fn key_equals(key: String) -> Self {
        Self {
            tokens: Vec::new(),
            value: serde_json::Value::String(key),
            op: QueryOp::Equals,
            types: None,
            record_key: true,
        }
    }

    /// A [`Self::record_key`] query: the record's key, or an alias's, starts
    /// with `prefix`.
    pub fn key_starts_with(prefix: String) -> Self {
        let mut query = Self::key_equals(prefix);
        query.op = QueryOp::StartsWith;
        query
    }

    /// A [`QueryOp::In`] query: one of the values at the path is one of
    /// `names`, or with `types`, one of their subtypes or supertypes.
    ///
    /// # Errors
    ///
    /// When `names` is empty, or the path is one [`Self::new`] rejects.
    pub fn one_of(
        tokens: Vec<String>,
        names: Vec<String>,
        types: Option<TypeClosure>,
    ) -> Result<Self> {
        if names.is_empty() {
            return Err(Error::Other(
                "json query needs at least one name".to_string(),
            ));
        }
        if tokens.iter().any(|t| PathStep::of(t).is_wildcard()) {
            return Err(Error::Other(WILDCARD_REFUSED.to_string()));
        }
        let mut query = Self::new(tokens, names.into())?;
        query.op = QueryOp::In;
        query.types = types;
        Ok(query)
    }

    /// This query's opposite: a record matches exactly when this one wouldn't.
    pub fn negate(mut self) -> Self {
        self.op = self.op.negated();
        self
    }

    /// An existence query: the path resolves, whatever it holds.
    pub fn exists(tokens: Vec<String>) -> Result<Self> {
        let mut query = Self::new(tokens, serde_json::Value::Null)?;
        query.op = QueryOp::Exists;
        Ok(query)
    }

    /// The key this existence test (or, for [`QueryOp::Missing`], its
    /// opposite) looks for in the discovery sources map, which an index of
    /// the map's keys serves; `None` for any other query.
    pub fn indexed_key(&self) -> Option<&str> {
        match self.tokens.as_slice() {
            [metadata, discovery, sources, key]
                if matches!(self.op, QueryOp::Exists | QueryOp::Missing)
                    && !PathStep::of(key).is_wildcard()
                    && metadata == "metadata"
                    && discovery == "discovery"
                    && sources == "sources" =>
            {
                Some(key)
            }
            _ => None,
        }
    }

    /// A prefix query: the value at the path is a string starting with
    /// `prefix`, or an array with an element that does.
    pub fn starts_with(tokens: Vec<String>, prefix: String) -> Result<Self> {
        let mut query = Self::new(tokens, serde_json::Value::String(prefix))?;
        query.op = QueryOp::StartsWith;
        Ok(query)
    }

    /// A [`QueryOp::NotEquals`] query, rejecting what [`Self::new`] does.
    pub fn not_equals(tokens: Vec<String>, value: serde_json::Value) -> Result<Self> {
        let mut query = Self::new(tokens, value)?;
        query.op = QueryOp::NotEquals;
        Ok(query)
    }

    /// A [`QueryOp::Missing`] query: the path doesn't resolve.
    pub fn missing(tokens: Vec<String>) -> Result<Self> {
        let mut query = Self::exists(tokens)?;
        query.op = QueryOp::Missing;
        Ok(query)
    }
}

/// One extraction path of a facet aggregation (see
/// [`crate::SyncedRepo::facet_records`]).
///
/// The value at the path is unwrapped one level, the same way the
/// `json_query` filter reads a path: an array contributes each element,
/// an object contributes each *key*, a scalar contributes itself, and a
/// record without the path contributes nothing.
#[derive(Debug, Clone, PartialEq)]
pub struct FacetPath {
    /// Unescaped JSON-Pointer reference tokens, e.g. `["metadata", "topics"]`.
    pub tokens: Vec<String>,
    /// Count each extracted value under itself and every ancestor type
    /// its `/types` record's `extends` list reaches, transitively, read
    /// from the query's worktrees and `file_path`.
    pub rollup: bool,
    /// Extract the record's own [`Record::path`] as a string instead of a
    /// value inside it; `tokens` is then empty.
    pub record_path: bool,
}

impl FacetPath {
    /// Build a path, rejecting tokens the SQL path syntax can't express
    /// (the same rule as [`JsonQuery::new`]).
    pub fn new(tokens: Vec<String>, rollup: bool) -> Result<Self> {
        validate_path_tokens(&tokens, false)?;
        Ok(Self {
            tokens,
            rollup,
            record_path: false,
        })
    }

    /// The path extracting each record's [`Record::path`], e.g. `"/artifacts"`.
    pub fn record_path() -> Self {
        Self {
            tokens: Vec::new(),
            rollup: false,
            record_path: true,
        }
    }

    /// The path as SQL/JSON path syntax (see [`JsonQuery::sql_path`]).
    pub(crate) fn sql_path(&self) -> String {
        sql_path_from(&self.tokens)
    }
}

/// The dimensions of a facet aggregation: one grouping path, any number
/// of facet columns -- each one or more member paths, a multi-member
/// column counting the per-record combinations of its members' values.
#[derive(Debug, Clone, PartialEq)]
pub struct FacetSpec {
    /// The path records are grouped by.
    pub group: FacetPath,
    /// The facet columns, each a list of member paths.
    pub columns: Vec<Vec<FacetPath>>,
    /// Also return each row's first `sample` records, as
    /// [`FacetColumnRow::sample`].
    pub sample: Option<usize>,
    /// Count a record with no value at a path -- the path doesn't resolve,
    /// or holds an empty array or object -- under `None` rather than leave
    /// it out.
    pub missing: bool,
}

/// Render a JSON value as canonical text: minified, object keys sorted
/// byte-wise at every depth. Two spellings of the same value -- e.g.
/// `{"os":…,"architecture":…}` and its reversal -- render identically,
/// which is what lets facet callers merge sqlite's stored-key-order
/// buckets and what makes response keys parse back to the same JSON on
/// every backend. (This crate's `serde_json` has `preserve_order` on,
/// so plain `to_string` would keep whatever order the value carried.)
pub fn canonical_json_text(value: &serde_json::Value) -> String {
    fn write(value: &serde_json::Value, out: &mut String) {
        match value {
            serde_json::Value::Object(map) => {
                let mut keys: Vec<&String> = map.keys().collect();
                keys.sort();
                out.push('{');
                for (i, key) in keys.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    out.push_str(&serde_json::Value::String((*key).clone()).to_string());
                    out.push(':');
                    write(&map[key.as_str()], out);
                }
                out.push('}');
            }
            serde_json::Value::Array(items) => {
                out.push('[');
                for (i, item) in items.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    write(item, out);
                }
                out.push(']');
            }
            scalar => out.push_str(&scalar.to_string()),
        }
    }
    let mut out = String::new();
    write(value, &mut out);
    out
}

/// Render one facet value as a response key: strings stay bare, any
/// other value becomes its [`canonical_json_text`] -- so structured
/// keys parse back to JSON and every server implementation produces
/// the same spelling.
pub fn canonical_facet_key(value: &serde_json::Value) -> String {
    match value {
        serde_json::Value::String(s) => s.clone(),
        other => canonical_json_text(other),
    }
}

/// One row of a facet aggregation: a (group value, member values)
/// combination and its distinct-record count. A group's own row has no
/// members.
#[derive(Debug, Clone, PartialEq)]
#[non_exhaustive]
pub struct FacetColumnRow {
    /// The (possibly rolled-up) group value this combination fell under;
    /// `None` for no value ([`FacetSpec::missing`]).
    pub group: Option<serde_json::Value>,
    /// One extracted value per member path, in column order; `None` as for
    /// `group`.
    pub members: Vec<Option<serde_json::Value>>,
    /// Distinct records contributing this combination.
    pub count: i64,
    /// The `(path, key)` of the row's first [`FacetSpec::sample`] records,
    /// ordered byte-wise as [`crate::SyncedRepo::find_records`] pages them;
    /// empty without `sample`.
    pub sample: Vec<(String, String)>,
}

/// The raw rows of a facet aggregation, values as extracted -- no
/// canonicalization or key rendering; that is the caller's business.
#[derive(Debug, Clone, Default, PartialEq)]
#[non_exhaustive]
pub struct FacetRows {
    /// Records matching the query's filters, whether or not they
    /// produced a group value.
    pub total: i64,
    /// One row per group value, with no members.
    pub groups: Vec<FacetColumnRow>,
    /// Per facet column, in [`FacetSpec::columns`] order.
    pub columns: Vec<Vec<FacetColumnRow>>,
}

/// Records sit at `obj[path][key]` inside their owning file, where
/// `path` is the JSON-pointer to the parent map (e.g. `/repositories`)
/// and `key` is the literal map key. `commit_id == None` means no commit
/// holds the value: an in-flight edit, or one taken in from a file no
/// commit holds.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Record {
    /// The record's id, the same for every version of it.
    pub id: i64,
    /// Foreign key into [`Worktree`].
    pub worktree_id: i64,
    /// Working-tree-relative path of the file this record came from.
    pub file_path: String,
    /// JSON-pointer to the parent map this record lives under (e.g.
    /// `/repositories`).
    pub path: String,
    /// Unescaped key under [`Record::path`]; stored verbatim — no
    /// JSON-pointer escaping.
    pub key: String,
    /// Last commit oid that committed this record's value; `None` when no
    /// commit holds this value: an in-flight edit, or a value taken in from
    /// a file no commit holds.
    pub commit_id: Option<CommitId>,
    /// The record's JSON payload.
    pub json: serde_json::Value,
    /// Tombstone flag.
    ///
    /// A row with `deleted == true` AND `commit_id == None` is an
    /// in-flight delete waiting for the next
    /// [`crate::SyncedRepo::commit_repository`] to purge it.
    /// [`crate::SyncedRepo::get_record`] and
    /// [`crate::SyncedRepo::find_records`] hide tombstones; only
    /// [`crate::SyncedRepo::get_record_by_id`] returns them.
    pub deleted: bool,
    /// Monotonic version, drawn from the counter shared by this
    /// worktree's family — the upstream it was forked from, together
    /// with that upstream's other forks and drafts. Family-wide rather
    /// than per-worktree because a read can merge a draft's edits over
    /// the upstream they came from, and this doubles as both an
    /// optimistic-concurrency token and a cursor: from independent
    /// counters, one number would name two different rows.
    ///
    /// Bumped on every CRUD write and
    /// preserved across commit roll-forward, so it doubles as both the
    /// optimistic-concurrency token (see
    /// [`crate::CommitRef::Pending`]) and a cursor for
    /// [`crate::SyncedRepo::list_changes`].
    pub version: i64,
    /// `None` on the database's own row — the one the CRUD API reads and
    /// writes. `Some(..)` marks the *file's* side of a record the two
    /// disagree about; see [`ConflictState`].
    ///
    /// Only returned by queries that opt in
    /// ([`RecordQuery::include_conflicts`],
    /// [`crate::SyncedRepo::list_conflicts`]).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub conflict: Option<ConflictState>,
}

/// What a conflict row holds — the file's view of a record the database
/// disagrees with, kept alongside the database's own row so that neither
/// side is overwritten before someone resolves.
///
/// Materialized by a scan or a write that finds the file diverging from
/// an in-flight edit, and carried in the `record.conflict` column. Until
/// it is resolved (see [`crate::SyncedRepo::resolve_conflict`]) the API
/// keeps serving the database's row while git and the working tree keep
/// serving this one — deliberately, so a divergence is never decided by
/// whichever side happened to be written last.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ConflictState {
    /// Unresolved: the file's value, as of the scan or write that last
    /// saw the divergence. A write leaves the record alone while this
    /// stands, and a commit stamps this row rather than its sibling —
    /// this is what the commit actually carries.
    Conflict,
    /// The client has declared the database's row the winner. The file's
    /// value is kept as the snapshot the resolution was made against:
    /// the next write applies the record only if the file still holds
    /// it, and flips back to [`Self::Conflict`] if it has moved again.
    Resolved,
}

/// How [`crate::SyncedRepo::resolve_conflict`] settles a conflicted
/// record.
///
/// Every variant clears the divergence; they differ in what the record
/// becomes. `Ours` is the only one that defers — it records the decision
/// and leaves the file check to the next write, because the record's
/// value is not being restated and so nothing has re-validated it
/// against the file. The rest name a value (or its absence) explicitly,
/// which the next scan re-checks against the file anyway.
#[derive(Debug, Clone, PartialEq)]
pub enum Resolution {
    /// Keep the database's row as it stands. Marks the conflict
    /// [`ConflictState::Resolved`]; the next write applies the record
    /// if the file still holds the snapshotted value, and re-opens the
    /// conflict if it has moved again.
    Ours,
    /// Take the file's value — the record is rewritten to it (or
    /// tombstoned, when the file no longer has the record).
    Theirs,
    /// Take a hand-merged value. The usual outcome of a real three-way
    /// resolution, where neither side is wholly right.
    Merged(serde_json::Value),
    /// Drop the record from both sides: the row becomes a tombstone and
    /// the next write removes the key from the file.
    Delete,
}

/// Options for opening a handle — see [`crate::SyncedRepo::open_with`].
#[derive(Debug, Clone, Default, PartialEq, Eq)]
#[non_exhaustive]
pub struct OpenOptions {
    /// Git pathspecs limiting the handle to the files they match, relative
    /// to the working tree, such as `cloudmap.yaml`, `cloudmaps/`, `*.yaml`
    /// or `:!vendor/`, parsed with git's defaults whatever the environment
    /// says. Scans read and hash only those files, and the ones the worktree
    /// already holds, as if the repository held only them; writes go only
    /// to the files they match. If empty, every file is scanned.
    pub pathspecs: Vec<String>,
    /// The remote whose url identifies the repository, if it has one,
    /// before `origin` and then the other remotes by name. A database
    /// keyed under another of its remotes is carried over on open.
    pub remote: Option<String>,
    /// Scans also take in the files the pathspecs match that are on disk
    /// but not in the index. Only with [`Self::pathspecs`].
    pub untracked: bool,
}

impl OpenOptions {
    /// With [`Self::untracked`] set to `untracked`.
    pub fn untracked(mut self, untracked: bool) -> Self {
        self.untracked = untracked;
        self
    }

    /// With [`Self::remote`] set to `name`.
    pub fn remote(mut self, name: impl Into<String>) -> Self {
        self.remote = Some(name.into());
        self
    }

    /// With [`Self::pathspecs`] set to `pathspecs`.
    pub fn pathspecs<S: Into<String>>(mut self, pathspecs: impl IntoIterator<Item = S>) -> Self {
        self.pathspecs = pathspecs.into_iter().map(Into::into).collect();
        self
    }
}

/// Options for a working-tree scan — see
/// [`crate::SyncedRepo::update_from_working_dir_with`].
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
#[non_exhaustive]
pub struct ScanOptions {
    /// Let the file win over every in-flight edit: pending rows are
    /// overwritten from disk and conflict rows are dropped.
    ///
    /// The blanket form of the per-record `Git-Sync-Resolves-Version`
    /// trailer, for an operator who has decided the working tree is
    /// authoritative. It also bypasses the unchanged-file skip — a
    /// pending row diverges from the file whatever the file's bytes
    /// have done since the last take-in, so skipping on unchanged bytes
    /// would make this a no-op on exactly the files it is meant to
    /// resolve.
    pub force: bool,
    /// Rebuild the worktree's committed view from HEAD even when the commit
    /// it last saw isn't in the repository and that loses committed
    /// records; without it the scan fails with
    /// [`crate::Error::CommitMissing`] and changes nothing. A rebuild that
    /// loses nothing, or one after a rewrite, doesn't need it.
    pub rebuild_missing: bool,
    /// Instead, where a rebuild would lose records commits the repository
    /// doesn't have made, they are saved to a branch forked at the commit
    /// they were made on, `git-sync/recovered-<commit>`, and it rebuilds:
    /// [`crate::SyncOutcome::recovered`] reports it. It wins over
    /// `rebuild_missing`. A record such a commit deleted isn't recovered:
    /// the commit left no row for it, and it comes back.
    pub recover_missing: bool,
}

impl ScanOptions {
    /// With [`Self::force`] set to `force`.
    pub fn force(mut self, force: bool) -> Self {
        self.force = force;
        self
    }

    /// With [`Self::rebuild_missing`] set to `rebuild`.
    pub fn rebuild_missing(mut self, rebuild: bool) -> Self {
        self.rebuild_missing = rebuild;
        self
    }

    /// With [`Self::recover_missing`] set to `recover`.
    pub fn recover_missing(mut self, recover: bool) -> Self {
        self.recover_missing = recover;
        self
    }
}

/// Attribution for a batch write: who asked for it and why.
///
/// Passed to [`crate::SyncedRepo::apply_batch`] to opt that batch into
/// the `txn` audit table. Both fields are optional — a caller that knows
/// neither can still pass `TxnMeta::default()` to get a row recording
/// just the version range and timestamp.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct TxnMeta {
    /// Free-form author string, e.g. `Name <email>`. Stored verbatim.
    pub author: Option<String>,
    /// The caller's description of the batch. Reproduced in the body of
    /// the git commit message that carries these writes.
    pub message: Option<String>,
}

/// Options for [`crate::SyncedRepo::commit_repository`].
#[derive(Debug, Clone, Default)]
#[non_exhaustive]
pub struct CommitOptions {
    /// Export the conflicts the commit's scan finds to this branch
    /// ([`crate::SyncedRepo::export_conflicts`]) instead of leaving them
    /// pending.
    pub conflicts_to_branch: Option<String>,
}

impl CommitOptions {
    /// With [`Self::conflicts_to_branch`] set to `branch`.
    pub fn conflicts_to_branch(mut self, branch: impl Into<String>) -> Self {
        self.conflicts_to_branch = Some(branch.into());
        self
    }
}

/// What one [`crate::SyncedRepo::commit_repository`] call committed.
#[derive(Debug, Clone)]
#[non_exhaustive]
pub struct Committed {
    /// The new commit on this worktree's branch, or `None` when there was
    /// nothing new to commit.
    pub commit: Option<CommitId>,
    /// The commit `commit` was made on: HEAD as the commit's own scan found
    /// it, which may be one no earlier scan took in.
    pub parent: Option<CommitId>,
    /// The branch the conflicts went to, when they were exported.
    pub exported: Option<Exported>,
}

/// What [`crate::SyncedRepo::merge_upstream`] did.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MergedUpstream {
    /// The merge commit, which no ref names yet: fast-forward to it while
    /// HEAD is still `head`, then push and scan. `held` are the records both
    /// sides changed that the merge held this side's value of, as a pending
    /// edit in conflict with upstream's, merged. One with an edit pending
    /// already isn't: that edit, not the commit's value, is in conflict.
    Merged {
        commit: CommitId,
        head: CommitId,
        held: Vec<HeldRecord>,
    },
    /// HEAD is upstream or behind it: fast-forward instead.
    FastForward,
    /// Upstream is in HEAD's history already.
    Ahead,
    /// Nothing changed: why the merge can't be made, so the caller diverts.
    Refused(String),
}

/// A record both sides of a merge changed: the file, section and key.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub struct HeldRecord {
    pub file_path: String,
    pub path: String,
    pub key: String,
}

/// What [`crate::SyncedRepo::rebase_onto`] did.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Rebased {
    /// The local commits' edits are in the draft, based at `base`, and the
    /// head is rebuilt onto upstream: reset the working tree to it, only
    /// while HEAD is still `head`, then scan and commit. `head` stays
    /// reachable from `refs/git-sync/rebased/<branch>` until the branch's
    /// next rebase.
    Unfolded {
        base: CommitId,
        head: CommitId,
        edits: usize,
    },
    /// HEAD is upstream or behind it: fast-forward instead.
    FastForward,
    /// Upstream is in HEAD's history already.
    Ahead,
    /// Nothing changed: the reason the local commits can't be rebased here.
    Refused(String),
}

/// What [`crate::SyncedRepo::rebase_branch`] did.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum BranchRebased {
    /// The branch's head is rebuilt on `to` from `from`, its draft kept,
    /// and its ref, if it has one, moved to `to`.
    Moved { from: CommitId, to: CommitId },
    /// The commit is in the branch's history already: nothing changed.
    Ahead,
    /// Nothing changed: the reason the branch can't be moved there.
    Refused(String),
}

/// What [`crate::SyncedRepo::export_conflicts`] made: the branch the
/// conflicted edits went to, its worktree in the database, its commit, and
/// the records moved there.
#[derive(Debug, Clone)]
#[non_exhaustive]
pub struct Exported {
    /// The branch name, without `refs/heads/`.
    pub branch: String,
    /// The branch's worktree, which has no checkout.
    pub worktree_id: i64,
    /// The branch's commit: the export base with the edits applied, or the
    /// base itself when they change nothing there.
    pub commit: CommitId,
    /// The records moved, as the commit's rollup names them.
    pub records: Vec<TxnRecord>,
}

/// One row of the `txn` table — the audit trail of a batch write.
///
/// Written by [`crate::SyncedRepo::apply_batch`] when given a
/// [`TxnMeta`], read back by [`crate::SyncedRepo::list_transactions`],
/// and reported in the commit-message body by
/// [`crate::SyncedRepo::commit_repository`].
#[derive(Debug, Clone, Serialize, Deserialize, sqlx::FromRow)]
#[non_exhaustive]
pub struct Txn {
    /// Auto-assigned primary key.
    pub id: i64,
    /// Foreign key into [`Worktree`].
    pub worktree_id: i64,
    /// Lowest [`Record::version`] the batch stamped.
    pub first_version: i64,
    /// Highest [`Record::version`] the batch stamped. Equal to
    /// `first_version` for a one-op batch.
    pub last_version: i64,
    /// Author and message, as supplied to
    /// [`crate::SyncedRepo::apply_batch`].
    #[serde(flatten)]
    #[sqlx(flatten)]
    pub meta: TxnMeta,
    /// RFC 3339 timestamp with the local offset, taken when the batch
    /// was applied.
    pub created_at: String,
    /// Commit oid that carried this batch's writes to git, or `None`
    /// while the batch is still outstanding.
    pub commit_id: Option<CommitId>,
}

/// One record whose value a commit changes.
///
/// Under a batch, matched by `record.version` against the batch's range,
/// so it lists what the batch contributed to *this commit* -- a write
/// that a later batch in the same commit overwrote is not here, and is
/// reported as a shortfall instead (see [`RollupTxn::unaccounted`]).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TxnRecord {
    /// Parent JSON-pointer, e.g. `/repositories`.
    pub path: String,
    /// Record key within that section.
    pub key: String,
    /// The version the batch stamped on the row.
    pub version: i64,
    /// Whether the row is a tombstone -- the op was a delete.
    pub deleted: bool,
    /// The record's `key_id` in the database [`CommitRollup::database`]
    /// names. `None` in a rollup written before ids were.
    pub key_id: Option<i64>,
    /// The file holding the record. `None` where `key_id` is.
    pub file_path: Option<String>,
}

/// A commit message's rollup -- built by
/// [`crate::SyncedRepo::commit_repository`] on the way out and returned
/// by [`crate::parse_commit_rollup`] on the way back in.
///
/// The commit message itself is the machine-readable form; there is no
/// separate encoded copy. See
/// [`crate::SyncedRepo::commit_repository`] for the grammar.
#[derive(Debug, Clone, PartialEq)]
#[non_exhaustive]
pub struct CommitRollup {
    /// [`Worktree::origin`] of the worktree that made these writes,
    /// from the `Git-Sync-Origin` trailer. `None` when that trailer is
    /// absent.
    ///
    /// With `branch` on each entry it says which worktree made these
    /// writes — not decoration: merging a branch brings its rollup
    /// commits into another branch's history, so a reader walking a log
    /// sees rollups it did not make.
    ///
    /// It is *not* sufficient to decide whether the ranges are usable.
    /// Versions are drawn per family — an upstream together with its
    /// forks and drafts — so a fork's history contains upstream rollups
    /// whose origin differs but whose ranges are the same sequence and
    /// are perfectly usable, while a merge from an unrelated repository
    /// carries ranges that are not. Nothing in the message distinguishes
    /// those two cases today; a rebuild that cares needs the family
    /// recorded as well.
    ///
    /// It is [`Worktree::origin`], so it arrives already normalized by
    /// [`crate::git::normalize_git_url_hard`] and an equality test is
    /// sound — the same repository spelled `ssh://` in one commit and
    /// `https://` in another still compares equal.
    pub origin: Option<String>,
    /// [`Worktree::origin`] of the family's root — the upstream this
    /// worktree and its sibling forks and drafts all draw versions from
    /// — read from the `Git-Sync-Family` trailer. `None` when that
    /// trailer is absent.
    ///
    /// This, not [`Self::origin`], is what says whether the ranges in a
    /// rollup belong to the sequence a reader is reconstructing. A
    /// fork's history contains upstream rollups written under a
    /// different origin but drawn from the same counter, and a merge
    /// from an unrelated repository carries rollups drawn from a
    /// different one; only the family tells them apart. It is the root's
    /// origin rather than its row id because a row id means nothing
    /// outside the database that assigned it.
    pub family: Option<String>,
    /// The `Git-Sync-Database` trailer: the database whose `key_id`s the
    /// record lines name. A reader takes the ids only when it's its own.
    pub database: Option<String>,
    /// The `Git-Sync-Next-Version` trailer: the worktree's version
    /// counter as of this commit. Present on every git-sync commit,
    /// which is what makes the message recognisable as parseable.
    pub next_version: i64,
    /// The batches this commit carries, oldest version range first.
    /// Empty when the commit carried no batch writes.
    pub txns: Vec<RollupTxn>,
    /// The other records whose value the commit changes, in version
    /// order: ones taken in from the working tree, or written outside a
    /// batch.
    pub records: Vec<TxnRecord>,
}

/// One batch within a [`CommitRollup`] — a [`Txn`] minus the columns
/// that are local to the database that wrote it (`id`, `worktree_id`)
/// or already implied by the commit carrying it (`commit_id`).
#[derive(Debug, Clone, PartialEq)]
#[non_exhaustive]
pub struct RollupTxn {
    /// Lowest version the batch drew.
    pub first_version: i64,
    /// Highest version the batch drew. This is the *draw* range, so it
    /// can exceed what [`RollupTxn::records`] accounts for: an op that
    /// failed its optimistic-concurrency check after drawing leaves a
    /// number belonging to no record.
    pub last_version: i64,
    /// [`Worktree::branch`] the writes were made on.
    pub branch: String,
    /// RFC 3339 timestamp, verbatim from [`Txn::created_at`].
    pub created_at: String,
    /// Author and message, verbatim from [`Txn::meta`].
    pub meta: TxnMeta,
    /// The records still carrying a version from this batch, in version
    /// order.
    pub records: Vec<TxnRecord>,
}

impl RollupTxn {
    /// Versions this batch drew that no record in [`Self::records`]
    /// accounts for.
    ///
    /// Three things land here and they cannot be told apart after the
    /// fact: a write a later batch in the same commit overwrote, a write
    /// that left the committed value as it was, and an op that was
    /// allocated a version and then failed. A batch reserves
    /// its whole range up front, so *any* failed op leaves a gap, not
    /// only one rejected after a version was drawn for it. (Only a
    /// non-atomic batch can do that -- an atomic one rolls back whole
    /// and records no row at all.)
    ///
    /// It is reported rather than ignored because the alternative is a
    /// lie: an upsert replaces the entire record, so a client that read
    /// an earlier value and sent it back carries those edits into the
    /// surviving one. Listing only the last writer would credit them
    /// with work that is partly someone else's. This says "something of
    /// this batch is not visible here" without pretending to know what.
    pub fn unaccounted(&self) -> i64 {
        (self.last_version - self.first_version + 1) - self.records.len() as i64
    }
}

/// Snapshot of the gix working tree this [`crate::SyncedRepo`] is bound to.
///
/// Returned by [`crate::SyncedRepo::get_working_dir`]. `head_commit` is
/// `None` for an empty / unborn repository.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[non_exhaustive]
pub struct WorkingDir {
    /// Absolute filesystem path to the working directory.
    pub repo_path: std::path::PathBuf,
    /// Branch name (e.g. `main`), or `HEAD` for a detached HEAD.
    pub branch: String,
    /// Current HEAD commit oid as a hex string. `None` for an unborn
    /// or empty repository.
    pub head_commit: Option<CommitId>,
}

/// Result of a CRUD write
/// ([`crate::SyncedRepo::create_record`] /
/// [`crate::SyncedRepo::update_record`] /
/// [`crate::SyncedRepo::upsert_record`] /
/// [`crate::SyncedRepo::delete_record`]).
///
/// `version` is the worktree-scoped monotonic counter stamped on this
/// write — pass it back as a [`crate::CommitRef::Pending`] token on the
/// next request to scope the optimistic-concurrency check.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub struct WriteOutcome {
    /// Primary key of the affected `record` row. For `delete_record`,
    /// this is the id of the row that was tombstoned.
    pub id: i64,
    /// Worktree-scoped monotonic version stamped on this write.
    pub version: i64,
    /// The worktree whose draft the write landed in: the writer's, or the
    /// branch owning the prefix it wrote under
    /// ([`crate::SyncedRepo::set_owned_prefix`]). For an owner's write of a
    /// record its family's root holds with the same content, which makes
    /// no copy, the root, and `id` the root's record.
    pub worktree_id: i64,
}

/// Outcome of a sync in either direction — one shape for
/// [`crate::SyncedRepo::update_from_working_dir`] (which fills the
/// scan counters) and [`crate::SyncedRepo::save_changes`] (which fills
/// [`Self::written`] / [`Self::failed`]), so a library client reads
/// [`Self::conflicts`] the same way whichever function found them.
///
/// A pure scan leaves the write lists empty; a pure save leaves the
/// scan counters zero. `files_updated` ≤ `files_seen`;
/// `records_upserted` and `records_deleted` are totals across the
/// whole pass.
#[derive(Debug, Default)]
#[non_exhaustive]
pub struct SyncOutcome {
    /// The branch [`ScanOptions::recover_missing`] took the records a
    /// rebuild would have lost to.
    pub recovered: Option<Exported>,
    /// The branches this scan of the family's root brought up to the commit
    /// it took in: each owns a path prefix and has no checkout. One whose
    /// commit a merge brought in is rebased, as by
    /// [`crate::SyncedRepo::rebase_branch`]; one whose files under its prefix
    /// the scan made those of its commit, as a squash or rebase merge does,
    /// is reset, as by [`crate::SyncedRepo::reset_branch`]; one whose files
    /// there the scan changed otherwise is rebased, if the commit holds the
    /// branch's.
    pub caught_up: Vec<String>,
    /// The worktrees owning a path prefix this scan of the family's root
    /// brings in, and how to catch each up.
    pub(crate) to_catch_up: Vec<(i64, crate::branches::CatchUp)>,
    /// Tracked files visited by the sync pass.
    pub files_seen: usize,
    /// Files whose database state was refreshed — records re-extracted
    /// from changed bytes, or commit attribution updated for unchanged
    /// bytes whose git state moved.
    pub files_updated: usize,
    /// Files skipped whole: same bytes and same git state as the last
    /// take-in, so there was nothing to re-extract. A skipped file is
    /// not re-classified against the format registry.
    pub files_unchanged: usize,
    /// Documents parsed in this pass, HEAD's copies included. A document
    /// found in no format isn't parsed again until it changes.
    pub files_parsed: usize,
    /// Total records inserted or refreshed in this pass. A record in a
    /// changed file whose value and commit attribution both already
    /// match the database is not rewritten and not counted — its
    /// `version` stays put, so `Pending` OCC tokens and `list_changes`
    /// cursors see only records that actually changed.
    pub records_upserted: usize,
    /// Records hard-deleted because they disappeared from disk.
    pub records_deleted: usize,
    /// In-flight client edits the scan left untouched rather than
    /// overwriting from disk — includes every row in [`Self::conflicts`]
    /// plus the quiet cases (unsaved creates, edits matching the file).
    /// Rows in files skipped as unchanged are not counted; see
    /// [`Self::files_unchanged`].
    pub records_preserved: usize,
    /// Rows the sync found the file disagreeing with a pending edit on.
    /// Each one also exists as a conflict row in the database (see
    /// [`ConflictState`]), so this list is a report of state that
    /// persists rather than the only record of it. Settle them with
    /// [`crate::SyncedRepo::resolve_conflict`]; until then a write
    /// leaves the file's value in place and the record unsaved.
    pub conflicts: Vec<RecordConflict>,
    /// Files that parsed only as JSON5 — a comment, a trailing comma, an
    /// unquoted key — rather than as strict JSON. Counts only files
    /// actually parsed this pass, not skipped ones.
    ///
    /// They are read fine. It is the *write* side that makes this worth
    /// reporting: a rewrite emits strict JSON, so the first change to a
    /// record in such a file normalizes it and drops its comments.
    pub files_needing_json5: usize,
    /// Files changed on disk by a save. Absent means failed, or
    /// unchanged — the rendered bytes matched what was already there.
    pub written: Vec<std::path::PathBuf>,
    /// How many of [`Self::written`] were removals rather than
    /// rewrites. See [`crate::SyncedRepo::delete_file`].
    pub files_deleted: usize,
    /// Files a scan recognised as moved rather than deleted-and-added,
    /// as `(old path, new path)`. Pairs rather than a count because
    /// only the pairing is actionable — the records kept their ids and
    /// versions, so a caller holding either can follow them across.
    pub files_renamed: Vec<(String, String)>,
    /// Files a save could not write, each with the reason. Per file
    /// because one failure says nothing about the rest, and reading
    /// this is the only way to learn which files a partly-successful
    /// save left modified on disk.
    pub failed: Vec<FileFailure>,
    /// Files a scan could not parse, each with the reason. Reported
    /// rather than returned as an error because one unreadable file
    /// says nothing about the rest of the tree: failing the scan over
    /// it would leave every other file unindexed.
    ///
    /// Such a file keeps whatever rows it already had, which now go
    /// stale — the same gap a file no format claims any more leaves,
    /// and for the same reason: a parse failure means broken, not
    /// emptied, so its records cannot be cleared on the strength of it.
    pub unparsed: Vec<FileFailure>,
    /// Files that do not conform to the schema of the format that claimed
    /// them, each with what was found and at what grade.
    ///
    /// What the scan did about it is graded per complaint -- see
    /// [`crate::Validation`]. A `fatal` file was skipped whole; a section
    /// or record in `errors` was left out of the index *and* left
    /// un-pruned, so the row already there survives; `warnings` changed
    /// nothing. Distinct from [`Self::unparsed`], which could not be read
    /// at all.
    ///
    /// Worth reading even for a record that was indexed: the typed walk
    /// behind [`crate::SyncedRepo::find_records_follow`] deserializes
    /// each record into the same schema shape and silently emits no
    /// edges for one that doesn't fit, so a record reported here is
    /// missing from the graph whether or not it reached the index.
    pub invalid: Vec<ValidationFailure>,
}

impl SyncOutcome {
    /// The first write failure, if any. For a caller that wants to
    /// stop on the first problem while still seeing what was written.
    pub fn first_error(&self) -> Option<&crate::Error> {
        self.failed.first().map(|f| &f.error)
    }
}

/// One record where the file disagrees with an in-flight client edit.
///
/// Both sides are preserved: the database keeps serving its own row and
/// the file keeps serving its value, with the latter materialized as a
/// conflict row (see [`ConflictState`]) that this report mirrors. Until
/// [`crate::SyncedRepo::resolve_conflict`] settles it, a write skips the
/// record rather than overwriting either side.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub struct RecordConflict {
    /// Working-tree-relative path of the file.
    pub file_path: String,
    /// Parent JSON-pointer the record sits under.
    pub path: String,
    /// The record's key within that section.
    pub key: String,
    /// Which pair of changes collided.
    pub kind: RecordConflictKind,
    /// Commit the pending edit is based on — the merge base for
    /// resolving against git history. `None` for [`RecordConflictKind::AddAdd`].
    pub base_commit_id: Option<CommitId>,
    /// The file's version of the record — `None` when the file side
    /// deleted it ([`RecordConflictKind::ModifyDelete`]). Carried here
    /// because a subsequent write replaces it with the pending edit:
    /// for an uncommitted disk change this report is then the only
    /// place the value survives, and rewriting the record to it (or
    /// deleting the record) is how a caller resolves in the file's
    /// favor.
    pub theirs: Option<serde_json::Value>,
}

/// The colliding pair behind a [`RecordConflict`], named
/// ours-then-theirs: the pending edit first, the disk-side change
/// second.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum RecordConflictKind {
    /// Pending edit vs. a different value in the file.
    ModifyModify,
    /// Pending create vs. the same key added to the file independently.
    AddAdd,
    /// Pending delete vs. an edit in the file — the record being
    /// deleted is not the one the client saw.
    DeleteModify,
    /// Pending edit vs. the key removed from the file.
    ModifyDelete,
}

/// Result of one [`crate::SyncedRepo::write_file`] call.
#[derive(Debug, Default)]
#[non_exhaustive]
pub struct WriteFileOutcome {
    /// Path changed on disk, or `None` when there was nothing to write,
    /// the rendered bytes matched what was already there, or a file
    /// this call would have removed was already gone.
    pub written: Option<std::path::PathBuf>,
    /// The change was a removal: the database had this file deleted and
    /// nothing live or contested was left in it. See
    /// [`crate::SyncedRepo::delete_file`].
    pub deleted: bool,
    /// Records the write left alone because the two sides disagree:
    /// divergences already on record as conflict rows, plus any the
    /// write itself found by applying over a stale on-disk document.
    /// `theirs` holds the file's value, which is what stays in the
    /// file. Settle one with
    /// [`crate::SyncedRepo::resolve_conflict`].
    pub conflicts: Vec<RecordConflict>,
}

/// One file a scan could not parse, or a save could not write.
#[derive(Debug)]
#[non_exhaustive]
pub struct FileFailure {
    /// Working-tree-relative path of the file.
    pub file_path: String,
    /// Why it failed.
    pub error: crate::Error,
}

/// One file that does not conform to the schema of the format that
/// claimed it, as reported by [`crate::DataFormat::validate_document`].
#[derive(Debug)]
#[non_exhaustive]
pub struct ValidationFailure {
    /// Working-tree-relative path of the file.
    pub file_path: String,
    /// Name of the format that validated it.
    pub format: String,
    /// What the format found, graded by blast radius.
    ///
    /// Shared rather than owned because the scan acts on this very
    /// validation while the report is being accumulated: the outcome
    /// cannot hand out a borrow into itself, and a
    /// [`crate::ValidationError`] is not `Clone`.
    pub validation: std::sync::Arc<crate::Validation>,
}

/// The fewest letters or digits in a row a [`RecordQuery::text`] needs.
pub(crate) const MIN_SEARCH_CHARS: usize = 3;

/// The most characters a [`RecordQuery::text`] can have.
pub(crate) const MAX_SEARCH_CHARS: usize = 256;

/// `text` with `\\`, `%` and `_` escaped by `\\`, to match literally in a
/// LIKE pattern.
#[cfg(feature = "postgres")]
pub(crate) fn escape_like(text: &str) -> String {
    text.replace('\\', "\\\\")
        .replace('%', "\\%")
        .replace('_', "\\_")
}

/// One operation in a batch passed to
/// [`crate::SyncedRepo::apply_batch`].
#[derive(Debug, Clone)]
pub enum BatchOp {
    /// Insert-or-update — same semantics as
    /// [`crate::SyncedRepo::upsert_record`].
    Upsert {
        /// Effective file path; `None` falls back to the existing
        /// record's file then the worktree's `default_file_path`.
        file_path: Option<String>,
        /// Parent JSON-pointer the record sits under.
        path: String,
        /// Record key.
        key: String,
        /// Record payload.
        json: serde_json::Value,
        /// Optional OCC token gating the write.
        expected: Option<crate::CommitRef>,
        /// Settle any conflict on this record; see
        /// [`crate::SyncedRepo::upsert_record`].
        resolve: bool,
    },
    /// Tombstone — same semantics as
    /// [`crate::SyncedRepo::delete_record`].
    Delete {
        /// Effective file path; `None` falls back to the existing
        /// record's file (deletes have no default-path fallback).
        file_path: Option<String>,
        /// Parent JSON-pointer.
        path: String,
        /// Record key.
        key: String,
        /// Optional OCC token gating the delete.
        expected: Option<crate::CommitRef>,
        /// Settle any conflict on this record; see
        /// [`BatchOp::Upsert::resolve`].
        resolve: bool,
    },
}

impl BatchOp {
    /// Parent JSON-pointer this op targets.
    pub fn path(&self) -> &str {
        match self {
            BatchOp::Upsert { path, .. } | BatchOp::Delete { path, .. } => path,
        }
    }
    /// Record key this op targets.
    pub fn key(&self) -> &str {
        match self {
            BatchOp::Upsert { key, .. } | BatchOp::Delete { key, .. } => key,
        }
    }
}

/// A single [`BatchOp`] that landed successfully.
#[derive(Debug, Clone)]
#[non_exhaustive]
pub struct Applied {
    /// Index of the op in the original batch.
    pub index: usize,
    /// Op's parent JSON-pointer.
    pub path: String,
    /// Op's record key.
    pub key: String,
    /// `(id, version)` stamped on the row.
    pub outcome: WriteOutcome,
    /// Whether the op was a [`BatchOp::Delete`]. A delete tombstones the
    /// row rather than removing it, so the two outcomes are otherwise
    /// indistinguishable to a caller reading this list.
    pub deleted: bool,
}

/// A single [`BatchOp`] that did not land.
///
/// In atomic mode, a populated `failed` always means the whole batch
/// was rolled back (so [`BatchOutcome::applied`] is empty). In
/// non-atomic mode, ``failed`` and ``applied`` may both be non-empty:
/// the failed records were skipped, the others committed.
#[derive(Debug)]
#[non_exhaustive]
pub struct Failed {
    /// Index of the op in the original batch.
    pub index: usize,
    /// Op's parent JSON-pointer.
    pub path: String,
    /// Op's record key.
    pub key: String,
    /// The error raised when applying this op.
    pub error: crate::Error,
}

/// Result of [`crate::SyncedRepo::apply_batch`].
#[derive(Debug, Default)]
#[non_exhaustive]
pub struct BatchOutcome {
    /// Records successfully applied (committed to the database).
    pub applied: Vec<Applied>,
    /// Records that were skipped.
    pub failed: Vec<Failed>,
    /// Largest `version` stamped during this batch, or ``None`` when
    /// nothing was applied.
    pub last_version: Option<i64>,
}

/// A `credential_grant` row: a user's credential for a repository, kept
/// for work done after the request that brought it. The caller encrypts
/// `token` and computes `token_digest`; git-sync never sees the credential.
#[derive(Debug, Clone, PartialEq, Eq, sqlx::FromRow)]
pub struct Grant {
    /// Random, chosen by the caller.
    pub id: String,
    pub username: String,
    /// The repository, normalized by
    /// [`crate::git::normalize_git_url_hard`] when stored, and so as read
    /// back.
    pub origin: String,
    /// Empty until a grant's scopes are needed.
    pub scopes: String,
    /// The encrypted credential.
    pub token: Vec<u8>,
    /// Which key `token` is encrypted with.
    pub key_id: String,
    /// A digest of the credential keyed by the caller (so a dump of the
    /// table can't be checked against guesses), by which the same
    /// credential brought again finds its grant.
    pub token_digest: String,
    /// Seconds since the Unix epoch.
    pub created_at: i64,
    pub last_used_at: i64,
    pub expires_at: i64,
}
