// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Branches of a worktree without a checkout of their own: forked at a
//! commit its committed chain holds, sharing its segments, and not cloned
//! at startup (docs/branch-segments.md §4.15).

use crate::commit::CommitId;
use crate::crud::{apply_batch_inner, Writer};
use crate::db::store::Store;
use crate::db::tables::FileRow;
use crate::db::{self, on_pool};
use crate::error::{Error, Result};
use crate::model::{BatchOp, BatchOutcome, BranchRebased, Forked, TxnMeta};
use crate::{fork, git, segments, SyncedRepo};

impl SyncedRepo {
    /// A worktree for `branch`, with no checkout, forked from this one at
    /// the commit its head is at, R, sharing every segment up to it. Its
    /// files are as R has them, and it isn't cloned at startup. `pushed` is
    /// where the branch's ref is going: R or a commit on top of it, such as
    /// a merge the database hasn't taken in. Calling it again once it's
    /// made returns the same worktree, as not created by this call: only
    /// that call's caller may take it to be its own to delete.
    ///
    /// # Errors
    ///
    /// [`Error::BranchExists`] when a worktree of `branch` that isn't this
    /// fork, or a local ref of it, exists; [`Error::Other`] when `pushed`
    /// doesn't descend from R, or R moved before the fork.
    pub async fn fork_branch(&self, branch: &str, pushed: CommitId) -> Result<Forked> {
        let _indexed = self.db().after_write();
        let worktree = self.get_worktree().await?;
        let Some(r) = worktree.commit_id else {
            return Err(Error::Other(format!(
                "{branch}: nothing is committed to fork"
            )));
        };
        if let Some(n) = db::worktree::find(self.db(), &worktree.origin, branch).await? {
            let made = db::worktree::get(self.db(), n).await?;
            return match made.commit_id == Some(r) && !made.clone_on_start {
                true => Ok(Forked {
                    worktree_id: n,
                    created: false,
                }),
                false => Err(exists(branch)),
            };
        }
        let repo = self.repo()?;
        if git::branch_tip(&repo, branch)?.is_some() {
            return Err(exists(branch));
        }
        if pushed != r && !git::is_ancestor(&repo, r, pushed)? {
            return Err(Error::Other(format!(
                "{branch}: {pushed} doesn't descend from {r}"
            )));
        }
        let blobs = git::tree_blobs(&repo, r)?;
        let files = self.files_at(&blobs).await?;
        let mut history =
            crate::ids::History::open(self.formats(), repo, self.db(), self.family_id()).await?;
        let at = At {
            origin: &worktree.origin,
            branch,
            commit: r,
            files: &files,
        };
        let n = on_pool!(self.db(), pool => fork_in_pool(self, pool, &mut history, &at).await)?;
        Ok(Forked {
            worktree_id: n,
            created: true,
        })
    }

    /// Delete the worktree of `branch`, one with no checkout of its own
    /// that [`Self::fork_branch`] made, with what only it used; nothing
    /// when there's none.
    ///
    /// # Errors
    ///
    /// [`Error::Other`] when `branch` is this worktree's.
    pub async fn delete_branch(&self, branch: &str) -> Result<()> {
        let worktree = self.get_worktree().await?;
        if branch == worktree.branch {
            return Err(Error::Other(format!("{branch} is this worktree's own")));
        }
        match db::worktree::find(self.db(), &worktree.origin, branch).await? {
            Some(n) => fork::delete(self.db(), n, self.family_id()).await,
            None => Ok(()),
        }
    }

    /// Set whether a server cloning the worktrees clones this one's branch
    /// at startup.
    ///
    /// # Errors
    ///
    /// Returns [`Error::Db`] if the statement fails.
    pub async fn set_clone_on_start(&self, clone: bool) -> Result<()> {
        self.db()
            .set_clone_on_start(self.worktree_id(), clone)
            .await
    }

    /// Let the worktree of `branch`, of this family, own
    /// `prefix`, or none with `None`. The files under a prefix are its
    /// owner's to write: the owner can't write outside it, and another
    /// worktree's write of a record under it goes to the owner's draft.
    /// `prefix` is relative and ends in `/`, like `submitted/acme/app/`.
    ///
    /// # Errors
    ///
    /// [`Error::Other`] when there is no such worktree in the family, or
    /// more than one; for a prefix that isn't relative, doesn't end in `/`, or
    /// names a directory `.`, `..` or not at all; for one in or around
    /// another worktree's; and for the family's root worktree, which the
    /// others are read over.
    pub async fn set_owned_prefix(&self, branch: &str, prefix: Option<&str>) -> Result<()> {
        let w = self.branch_worktree(branch).await?;
        let family = self.family_id();
        on_pool!(self.db(), pool => crate::owned::set_in_pool(pool, family, w, prefix).await)
    }

    /// Apply `ops` to the draft of the worktree of `branch`, of this family,
    /// as [`crate::SyncedDir::apply_batch`] applies them to this one's: how
    /// a branch with no checkout, such as [`Self::fork_branch`] makes, is
    /// written. A prefix it owns bounds them as it bounds any write
    /// ([`Self::set_owned_prefix`]); this handle's pathspecs don't.
    ///
    /// # Errors
    ///
    /// [`Error::Other`] when there is no such worktree in the family, or
    /// more than one; otherwise as [`crate::SyncedDir::apply_batch`].
    pub async fn apply_batch_on(
        &self,
        branch: &str,
        ops: Vec<BatchOp>,
        atomic: bool,
        meta: Option<TxnMeta>,
    ) -> Result<BatchOutcome> {
        let _indexed = self.db().after_write();
        let writer = Writer {
            worktree_id: self.branch_worktree(branch).await?,
            family_id: self.family_id(),
            formats: self.formats(),
            scope: None,
        };
        on_pool!(self.db(), pool => apply_batch_inner(writer, pool, ops, atomic, false, meta).await)
    }

    /// Commit the draft of the family's worktree on `branch`, which has no
    /// checkout, onto the commit it's at: its edits rendered onto that
    /// commit's files, with the rollup a commit carries. The branch's ref
    /// then names the commit, made if the branch has none. `None` when no
    /// edit is pending, or none changes a file.
    ///
    /// A call that stopped after the database took the commit, before the
    /// ref moved, is finished by the next: a ref behind the branch's
    /// commit moves up to it first.
    ///
    /// # Errors
    ///
    /// [`Error::Other`] when there is no such worktree in the family, or
    /// more than one; when a worktree of the repository has the branch
    /// checked out, to commit with [`Self::commit_repository`] there; or
    /// when the branch's ref names a commit that isn't the branch's or
    /// before it.
    pub async fn commit_branch(&self, branch: &str, message: &str) -> Result<Option<CommitId>> {
        let _indexed = self.db().after_write();
        // the repository is opened for each step between awaits: one held
        // across an await makes this future not `Send`
        let w = self.branch_worktree(branch).await?;
        refuse_checked_out(&self.repo()?, branch)?;
        let Some(base) = db::worktree::get(self.db(), w).await?.commit_id else {
            return Err(Error::Other(format!("{branch}: no commit to commit onto")));
        };
        catch_up_ref(&self.repo()?, branch, base)?;
        let (watermark, edits) = self.pending_edits(w).await?;
        if edits.is_empty() {
            return Ok(None);
        }
        let sib = self.sibling_unscoped(w);
        let files: std::collections::BTreeSet<String> =
            edits.iter().map(|e| e.file_path.clone()).collect();
        let records = edits.into_iter().map(|e| e.into_record(w));
        let changed = sib.render_at(&self.repo()?, base, records)?;
        let (rollup, named) = sib.rollup_for(&files, watermark).await?;
        let commit = match changed.is_empty() {
            true => base,
            false => {
                let message = crate::rollup::build_commit_message(message, &rollup);
                git::commit_files_onto(&self.repo()?, base, &changed, &message)?
            }
        };
        sib.fold_into(commit, &files, watermark, &named).await?;
        if commit == base {
            return Ok(None);
        }
        point_ref(&self.repo()?, branch, base, commit)?;
        Ok(Some(commit))
    }

    /// Worktree `w`'s family's next version, and the edits in `w`'s draft
    /// written below it, oldest first: those written from then on aren't
    /// rendered, so the fold leaves them.
    async fn pending_edits(&self, w: i64) -> Result<(i64, Vec<crate::db::tables::RecordRow>)> {
        let watermark = db::worktree::next_version(self.db(), w).await?;
        let edits = on_pool!(self.db(), pool => crate::export::draft_edits_in_pool(pool, w).await)?
            .into_iter()
            .filter(|e| e.version < watermark)
            .collect();
        Ok((watermark, edits))
    }

    /// Fold this worktree's draft rows below `watermark` in `files` into
    /// its head at `commit`, which carries them (C.12), with the ids
    /// `named` by its rollup.
    async fn fold_into(
        &self,
        commit: CommitId,
        files: &std::collections::BTreeSet<String>,
        watermark: i64,
        named: &std::collections::BTreeMap<crate::db::tables::Place, i64>,
    ) -> Result<()> {
        let known: std::collections::HashMap<String, crate::model::File> =
            db::file::list(self.db(), self.worktree_id())
                .await?
                .into_iter()
                .map(|f| (f.path.clone(), f))
                .collect();
        let head_side = self.head_files(&self.repo()?, Some(commit), &known, false)?;
        let carried = crate::scan::Carried {
            commit,
            files,
            removed: &[],
            watermark,
            head_files: &head_side.files,
            named,
        };
        on_pool!(self.db(), pool => crate::scan::commit_in_pool(self, pool, &carried).await)
    }

    /// Bring the family's worktree on `branch`, which has no checkout, up to
    /// `onto`, a commit whose history holds the branch's: its head rebuilt
    /// there (§4.8), its draft kept, re-linked over the new chain, so an
    /// edit pending at a place `onto` changed wins there. Its ref, if it has
    /// one, fast-forwards. This is how a branch takes in main after main
    /// merged it, as a branch with a checkout does with git.
    ///
    /// [`BranchRebased::Moved`] when done, [`BranchRebased::Ahead`] when
    /// `onto` is in the branch's history already, and
    /// [`BranchRebased::Refused`], with nothing changed, when the branch's
    /// commit isn't in `onto`'s: the rebuild keeps only the draft, so its
    /// commits would drop out.
    ///
    /// # Errors
    ///
    /// [`Error::Other`] when there is no such worktree in the family, or
    /// more than one; when a worktree of the repository has the branch
    /// checked out; when its ref names a commit that isn't its own or
    /// before it; or when its commit moved meanwhile.
    pub async fn rebase_branch(&self, branch: &str, onto: CommitId) -> Result<BranchRebased> {
        let _indexed = self.db().after_write();
        let w = self.branch_worktree(branch).await?;
        self.rebase_worktree(w, branch, onto).await
    }

    /// Bring the family's worktree on `branch`, which has no checkout, to
    /// `onto` as [`Self::rebase_branch`] does, whether or not `onto`'s
    /// history holds the branch's commit: the branch's commits it lacks drop
    /// out, with any records only they held, and its ref, if it has one,
    /// moves to `onto`.
    ///
    /// [`BranchRebased::Moved`] when done, and [`BranchRebased::Ahead`] when
    /// `onto` is in the branch's history already.
    ///
    /// # Errors
    ///
    /// As [`Self::rebase_branch`].
    pub async fn reset_branch(&self, branch: &str, onto: CommitId) -> Result<BranchRebased> {
        let _indexed = self.db().after_write();
        let w = self.branch_worktree(branch).await?;
        self.reset_worktree(w, branch, onto).await
    }

    /// After a scan brought the family's root up to `head`, bring each of
    /// `owners`, worktrees owning a path prefix, with no checkout, up to it
    /// as its [`CatchUp`] says: the branches it moved. A failure is logged
    /// and leaves that one as it was, since the scan is done.
    pub(crate) async fn catch_up_branches(
        &self,
        owners: &[(i64, CatchUp)],
        head: CommitId,
    ) -> Vec<String> {
        let mut moved = Vec::new();
        for &(w, how) in owners {
            match self.catch_up(w, how, head).await {
                Ok(Some(branch)) => moved.push(branch),
                Ok(None) => {}
                Err(e) => tracing::warn!(worktree = w, "catching up after a merge: {e}"),
            }
        }
        moved
    }

    /// [`Self::catch_up_branches`] of worktree `w`: its branch, if it moved.
    async fn catch_up(&self, w: i64, how: CatchUp, head: CommitId) -> Result<Option<String>> {
        let worktree = db::worktree::get(self.db(), w).await?;
        if git::checked_out(&self.repo()?, &worktree.branch)? {
            return Ok(None);
        }
        let moved = match how {
            CatchUp::Rebase => self.rebase_worktree(w, &worktree.branch, head).await?,
            CatchUp::Reset => self.reset_worktree(w, &worktree.branch, head).await?,
        };
        Ok(matches!(moved, BranchRebased::Moved { .. }).then_some(worktree.branch))
    }

    /// [`Self::rebase_branch`] of worktree `w`, on `branch`.
    async fn rebase_worktree(&self, w: i64, branch: &str, onto: CommitId) -> Result<BranchRebased> {
        let base = self.unchecked_base(w, branch).await?;
        let repo = self.repo()?;
        if base == onto || git::is_ancestor(&repo, onto, base)? {
            return Ok(BranchRebased::Ahead);
        }
        if !git::is_ancestor(&repo, base, onto)? {
            return Ok(BranchRebased::Refused(format!(
                "{branch}'s commit {base} isn't in {onto}'s history: merge it there first"
            )));
        }
        self.move_worktree(&Move { w, base, onto }, branch).await
    }

    /// [`Self::reset_branch`] of worktree `w`, on `branch`.
    async fn reset_worktree(&self, w: i64, branch: &str, onto: CommitId) -> Result<BranchRebased> {
        let base = self.unchecked_base(w, branch).await?;
        if base == onto || git::is_ancestor(&self.repo()?, onto, base)? {
            return Ok(BranchRebased::Ahead);
        }
        self.move_worktree(&Move { w, base, onto }, branch).await
    }

    /// The commit of worktree `w`, on `branch`, which no worktree of the
    /// repository has checked out.
    async fn unchecked_base(&self, w: i64, branch: &str) -> Result<CommitId> {
        refuse_checked_out(&self.repo()?, branch)?;
        db::worktree::get(self.db(), w)
            .await?
            .commit_id
            .ok_or_else(|| Error::Other(format!("{branch}: no commit to rebase")))
    }

    /// Worktree `m.w`, on `branch`, rebuilt from `m.base` onto `m.onto`, and
    /// its ref, if it has one, moved there.
    async fn move_worktree(&self, m: &Move, branch: &str) -> Result<BranchRebased> {
        let repo = self.repo()?;
        catch_up_ref(&repo, branch, m.base)?;
        let files = self
            .sibling_unscoped(m.w)
            .head_files(&repo, Some(m.onto), &Default::default(), false)?
            .files;
        let mut history =
            crate::ids::History::open(self.formats(), self.repo()?, self.db(), self.family_id())
                .await?;
        let family = self.family_id();
        on_pool!(self.db(), pool => branch_onto_in_pool(pool, &mut history, family, m, &files).await)?;
        if git::branch_tip(&repo, branch)?.is_some() {
            git::move_branch(&repo, branch, m.base, m.onto)?;
        }
        Ok(BranchRebased::Moved {
            from: m.base,
            to: m.onto,
        })
    }

    /// The worktree of `branch` in this family: [`Error::Other`] for none,
    /// or more than one. A family's members needn't share an origin: a
    /// checkout with no remote has its path for one.
    async fn branch_worktree(&self, branch: &str) -> Result<i64> {
        match db::worktree::in_family(self.db(), self.family_id(), branch).await?[..] {
            [w] => Ok(w),
            [] => Err(Error::Other(format!(
                "{branch}: no worktree of this family"
            ))),
            _ => Err(Error::Other(format!(
                "{branch}: more than one worktree of this family"
            ))),
        }
    }

    /// Set whether this checkout holds commits its remote doesn't have yet.
    ///
    /// # Errors
    ///
    /// Returns [`Error::Db`] if the statement fails.
    pub async fn set_push_pending(&self, pending: bool) -> Result<()> {
        self.db()
            .set_push_pending(self.worktree_id(), pending)
            .await
    }
}

/// How a scan of the family's root brings a branch owning a path prefix up
/// to its new head.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum CatchUp {
    /// The scan brought in the branch's commit, or changed the files under
    /// its prefix to other than its commit's: [`SyncedRepo::rebase_branch`].
    Rebase,
    /// The scan made the files under the branch's prefix those of its
    /// commit, as a squash or rebase merge does: [`SyncedRepo::reset_branch`].
    Reset,
}

/// A branch's worktree `w`, at `base`, rebuilt onto `onto`.
struct Move {
    w: i64,
    base: CommitId,
    onto: CommitId,
}

/// [`SyncedRepo::rebase_branch`]'s transaction: under the family's lock,
/// while the branch is still at its base, its head rebuilt on `onto`, whose
/// tree's files are `files`, and what that leaves unused compacted.
async fn branch_onto_in_pool<DB: Store>(
    pool: &sqlx::Pool<DB>,
    history: &mut crate::ids::History<'_>,
    family: i64,
    m: &Move,
    files: &[crate::scan::HeadFile],
) -> Result<()> {
    let mut tx = crate::db::begin_write(pool).await?;
    DB::lock_family(&mut tx, family).await?;
    if DB::head_commit(&mut tx, m.w).await? != Some(m.base) {
        return Err(Error::Other(format!(
            "worktree {}: its commit moved from {} meanwhile",
            m.w, m.base
        )));
    }
    fork::onto(&mut tx, history, family, m.w, m.onto, files).await?;
    DB::compact(&mut tx, family).await?;
    tx.commit().await?;
    Ok(())
}

/// Point `branch`'s ref at `commit`, made on `base`: made at it, or moved
/// from `base`.
fn point_ref(repo: &gix::Repository, branch: &str, base: CommitId, commit: CommitId) -> Result<()> {
    match git::branch_tip(repo, branch)? {
        None => git::set_ref(repo, &format!("refs/heads/{branch}"), commit),
        Some(_) => git::move_branch(repo, branch, base, commit),
    }
}

/// [`Error::Other`] when a worktree of the repository has `branch` checked
/// out: moving its ref would leave that working tree behind.
fn refuse_checked_out(repo: &gix::Repository, branch: &str) -> Result<()> {
    match git::checked_out(repo, branch)? {
        true => Err(Error::Other(format!(
            "{branch} is checked out in a worktree: work on it there"
        ))),
        false => Ok(()),
    }
}

/// Bring `branch`'s ref up to `commit`, the branch's in the database, where
/// it names one before it, as a commit that stopped before moving it
/// leaves it; [`Error::Other`] where it names any other. A ref that doesn't
/// exist yet is left for the commit to make.
fn catch_up_ref(repo: &gix::Repository, branch: &str, commit: CommitId) -> Result<()> {
    match git::branch_tip(repo, branch)? {
        None => Ok(()),
        Some(tip) if tip == commit => Ok(()),
        Some(tip) if git::is_ancestor(repo, tip, commit)? => {
            git::move_branch(repo, branch, tip, commit)
        }
        Some(tip) => Err(Error::Other(format!(
            "{branch}: its ref names {tip}, which isn't its commit {commit} or before it"
        ))),
    }
}

fn exists(branch: &str) -> Error {
    Error::BranchExists {
        branch: branch.to_string(),
    }
}

/// Where a branch is forked: its worktree's origin and branch, the commit,
/// and the files there (path, format, blob).
struct At<'a> {
    origin: &'a str,
    branch: &'a str,
    commit: CommitId,
    files: &'a [(String, String, String)],
}

async fn fork_in_pool<DB: Store>(
    sync: &SyncedRepo,
    pool: &sqlx::Pool<DB>,
    history: &mut crate::ids::History<'_>,
    at: &At<'_>,
) -> Result<i64> {
    let mut tx = crate::db::begin_write(pool).await?;
    // before any read: SQLite can't take the write lock after one
    DB::lock_family(&mut tx, sync.family_id()).await?;
    let head = DB::head_commit(&mut tx, sync.worktree_id()).await?;
    if head != Some(at.commit) {
        return Err(Error::Other(format!(
            "{}: {} moved from {} before the fork",
            at.branch,
            sync.worktree_id(),
            at.commit
        )));
    }
    let Some(n) = fork::fork_in(
        &mut tx,
        history,
        sync.family_id(),
        at.origin,
        at.branch,
        at.commit,
    )
    .await?
    else {
        return Err(Error::Other(format!(
            "{}: {} falls nowhere in the family",
            at.branch, at.commit
        )));
    };
    // its files, as the commit has them: a fork has none, and this one has
    // no checkout to scan
    for (path, format, blob) in at.files {
        let row = FileRow {
            path,
            format,
            commit_id: Some(Some(at.commit)),
            source_oid: Some(Some(blob)),
            committed_oid: Some(Some(blob)),
        };
        DB::upsert_file(&mut tx, n, &row).await?;
    }
    DB::no_clone_on_start(&mut tx, n).await?;
    segments::relink(&mut tx, n).await?;
    tx.commit().await?;
    Ok(n)
}
