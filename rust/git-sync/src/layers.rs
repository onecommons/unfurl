// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Reads of a worktree with a branch that owns a path prefix over it: the
//! branch's rows under the prefix, the worktree's elsewhere
//! (docs/branch-segments.md C.23), and beside them, whole, worktrees of
//! other families the query names.

use crate::db::across::Covered;
use crate::db::store::Store;
use crate::error::{Error, Result};
use crate::model::{FacetRows, FacetSpec, Layered, Record, RecordQuery, WorktreeFilter};
use crate::sync::SyncedRepo;

/// A read of a handle's worktree with branches over it, named per read.
/// Only one branch, which owns a path prefix
/// ([`SyncedRepo::set_owned_prefix`]), so far.
#[derive(Clone)]
pub struct Layers {
    sync: SyncedRepo,
    stack: Vec<i64>,
}

impl SyncedRepo {
    /// This worktree's view with the worktrees `stack` over it, the last on
    /// top. Each read refuses a `stack` that isn't one worktree of this
    /// family, other than this one, owning a path prefix.
    ///
    /// A query's [`RecordQuery::worktrees`], by id alone, adds worktrees of
    /// other families, one of each, read whole beside the stack; naming
    /// this worktree or the stack's there adds nothing.
    pub fn layers(&self, stack: &[i64]) -> Layers {
        Layers {
            sync: self.clone(),
            stack: stack.to_vec(),
        }
    }
}

impl Layers {
    /// The branch over the handle's worktree.
    fn upper(&self) -> Result<i64> {
        match self.stack[..] {
            [u] if u != self.sync.worktree_id() => Ok(u),
            [_] => Err(Error::Other(
                "a layered read's stack names the worktree it's read over".into(),
            )),
            _ => Err(Error::Other(
                "a layered read takes one worktree over the handle's, so far".into(),
            )),
        }
    }

    /// `q` over the stack, with the worktrees it names by id beside it.
    fn query(&self, q: &RecordQuery) -> Result<RecordQuery> {
        over(self.sync.worktree_id(), self.upper()?, q)
    }

    /// [`SyncedRepo::find_records`] over the stack. Pages end on a whole
    /// `(path, key)`, so a page holds every copy of a record: one under the
    /// branch's prefix and another in the worktree's files.
    ///
    /// # Errors
    ///
    /// [`Error::Stale`] when the worktree's rows under the prefix aren't
    /// those the branch's view was made from; [`Error::Other`] for a stack
    /// or query it refuses, including other worktrees named but by id, one
    /// of the stack's family, and two of one family;
    /// [`Error::CursorAcrossFamilies`] for a branch of another family, and
    /// for a `since_version` with other families beside the stack; and as
    /// [`SyncedRepo::find_records`].
    pub async fn find_records(&self, q: &RecordQuery) -> Result<Vec<Record>> {
        self.sync
            .find_records(&find_query(self.sync.worktree_id(), self.upper()?, q)?)
            .await
    }

    /// [`SyncedRepo::facet_records`] over the stack: a record held both
    /// under the branch's prefix and in the worktree's files counts once
    /// in each cell.
    ///
    /// # Errors
    ///
    /// As [`Self::find_records`].
    pub async fn facet_records(&self, q: &RecordQuery, spec: &FacetSpec) -> Result<FacetRows> {
        self.sync.facet_records(&self.query(q)?, spec).await
    }

    /// [`SyncedRepo::list_changes`] over the stack: the branch's changes
    /// under its prefix and the worktree's elsewhere, by version.
    ///
    /// # Errors
    ///
    /// As [`Self::find_records`], and [`Error::Reset`] for a `since` below
    /// either worktree's `reset_version`.
    pub async fn list_changes(
        &self,
        since: Option<i64>,
        include_conflicts: bool,
    ) -> Result<Vec<Record>> {
        let (base, upper) = (self.sync.worktree_id(), self.upper()?);
        crate::db::record::list_changes_layered(
            self.sync.db(),
            base,
            upper,
            since,
            include_conflicts,
        )
        .await
    }
}

/// `q` over worktree `base` with `upper` over it, and beside them the
/// worktrees `q` names by id: refused where it names them otherwise.
pub(crate) fn over(base: i64, upper: i64, q: &RecordQuery) -> Result<RecordQuery> {
    let beside = match &q.worktrees {
        None => Vec::new(),
        Some(WorktreeFilter {
            origin: None,
            branch: None,
            ids: Some(ids),
        }) => ids.clone(),
        Some(_) => {
            return Err(Error::Other(
                "a layered read names the worktrees beside its stack by id alone".into(),
            ))
        }
    };
    let mut ids = vec![base, upper];
    for id in beside {
        if !ids.contains(&id) {
            ids.push(id);
        }
    }
    Ok(RecordQuery {
        worktrees: Some(WorktreeFilter {
            ids: Some(ids),
            ..Default::default()
        }),
        layered: Some(Layered { base, upper }),
        ..q.clone()
    })
}

/// [`over`] for [`Layers::find_records`]: pages end on a whole
/// `(path, key)`.
pub(crate) fn find_query(base: i64, upper: i64, q: &RecordQuery) -> Result<RecordQuery> {
    Ok(RecordQuery {
        whole_groups: true,
        ..over(base, upper, q)?
    })
}

/// In a read's transaction, that `pair`'s branch can be read over its base:
/// of its family, owning a prefix, and not stale, which the base's rows
/// under the prefix are where they match those of a merge base of the two
/// (C.24); and that each other worktree of `worktrees` is the only one of
/// its family in the read. The prefix.
pub(crate) async fn check<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    pair: Layered,
    worktrees: Option<&WorktreeFilter>,
) -> Result<String> {
    let Layered { base, upper } = pair;
    let (family, _) = DB::family_and_prefix(tx, base).await?;
    let (theirs, prefix) = DB::family_and_prefix(tx, upper).await?;
    if theirs != family {
        return Err(Error::CursorAcrossFamilies { families: 2 });
    }
    let Some(prefix) = prefix else {
        return Err(Error::Other(format!(
            "worktree {upper} owns no prefix to be read over another"
        )));
    };
    let beside = worktrees
        .and_then(|w| w.ids.as_deref())
        .unwrap_or_default()
        .iter()
        .filter(|id| **id != base && **id != upper);
    // git's rule for copies is off in a layered read, so no family may hold
    // two of its worktrees
    let mut families = vec![(family, upper)];
    for id in beside {
        let (theirs, _) = DB::family_and_prefix(tx, *id).await?;
        if let Some((_, other)) = families.iter().find(|(f, _)| *f == theirs) {
            return Err(Error::Other(format!(
                "a layered read takes one worktree of each family beside its \
                 stack; worktrees {other} and {id} are of one"
            )));
        }
        families.push((theirs, *id));
    }
    // fresh against any merge base: main changed nothing under the prefix
    // since a state the branch's view descends from
    let both = WorktreeFilter::ids_sql(Some(&WorktreeFilter {
        ids: Some(vec![base, upper]),
        ..Default::default()
    }));
    let covered = Covered::load(tx, None, None, None, &both).await?;
    for state in covered.merge_base_states(base, upper) {
        if !DB::stale_against(tx, base, upper, &prefix, &state).await? {
            return Ok(prefix);
        }
    }
    Err(Error::Stale { worktree_id: upper })
}
