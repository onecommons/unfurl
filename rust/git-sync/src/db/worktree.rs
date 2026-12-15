// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! `worktree` table reads and writes.

use crate::commit::CommitId;
use crate::db::Db;
use crate::error::Result;

/// The row for `(origin, branch)`, if there is one.
///
/// `origin` must already be [`crate::git::normalize_git_url_hard`]
/// output — the match is an exact string compare, so a raw URL would
/// create a second row for a repository that already has one, splitting
/// its records and its version counter. Callers derive it via
/// [`crate::git::worktree_meta`] rather than passing a remote URL
/// through.
pub(crate) async fn find(db: &Db, origin: &str, branch: &str) -> Result<Option<i64>> {
    let row: Option<(i64,)> = on_pool!(db, pool => {
        sqlx::query_as(sql!(pool, "SELECT id FROM worktree WHERE origin = ?1 AND branch = ?2"))
            .bind(origin)
            .bind(branch)
            .fetch_optional(pool)
            .await?
    });
    Ok(row.map(|(id,)| id))
}

/// The worktrees of `family` on `branch`, by id: its members needn't share
/// an origin (a checkout with no remote has its path for one).
pub(crate) async fn in_family(db: &Db, family: i64, branch: &str) -> Result<Vec<i64>> {
    let rows: Vec<(i64,)> = on_pool!(db, pool => {
        sqlx::query_as(sql!(
            pool,
            "SELECT id FROM worktree WHERE COALESCE(family_id, id) = ?1 AND branch = ?2 ORDER BY id"
        ))
        .bind(family)
        .bind(branch)
        .fetch_all(pool)
        .await?
    });
    Ok(rows.into_iter().map(|(id,)| id).collect())
}

pub(crate) async fn update_commit(
    db: &Db,
    worktree_id: i64,
    commit: Option<CommitId>,
) -> Result<()> {
    on_pool!(db, pool => {
        sqlx::query(sql!(pool, "UPDATE worktree SET commit_id = ?1 WHERE id = ?2"))
            .bind(commit)
            .bind(worktree_id)
            .execute(pool)
            .await?;
    });
    Ok(())
}

/// Every worktree `filter` matches, by id.
pub(crate) async fn matching(
    db: &Db,
    filter: &crate::model::WorktreeFilter,
) -> Result<Vec<crate::model::Worktree>> {
    const SQL: &str =
        "SELECT w.id, w.origin, w.branch, w.commit_id, w.default_file_path, w.exporting_from, \
         r.visibility, r.default_branch, w.clone_on_start, w.push_pending, w.owned_prefix \
         FROM worktree w LEFT JOIN repository r ON r.origin = w.origin \
         WHERE (CAST(?1 AS TEXT) IS NULL OR w.origin = ?1) \
           AND (CAST(?2 AS TEXT) IS NULL OR w.branch = ?2)";
    let (origin, branch) = filter.normalized();
    let ids = crate::model::WorktreeFilter::ids_sql(Some(filter));
    Ok(on_pool!(db, pool => {
        sqlx::query_as(&crate::db::spell(pool, format!("{SQL}{ids} ORDER BY w.id")))
            .bind(origin)
            .bind(branch)
            .fetch_all(pool)
            .await?
    }))
}

pub(crate) async fn get(db: &Db, worktree_id: i64) -> Result<crate::model::Worktree> {
    const SQL: &str =
        "SELECT w.id, w.origin, w.branch, w.commit_id, w.default_file_path, w.exporting_from, \
         r.visibility, r.default_branch, w.clone_on_start, w.push_pending, w.owned_prefix \
         FROM worktree w LEFT JOIN repository r ON r.origin = w.origin \
         WHERE w.id = ?1";
    Ok(on_pool!(db, pool => {
        sqlx::query_as(sql!(pool, SQL))
            .bind(worktree_id)
            .fetch_one(pool)
            .await?
    }))
}

/// The branches of `origin` the worktree on branch `from` hasn't finished
/// exporting to.
pub(crate) async fn exporting(db: &Db, origin: &str, from: &str) -> Result<Vec<String>> {
    let rows: Vec<(String,)> = on_pool!(db, pool => {
        sqlx::query_as(sql!(
            pool,
            "SELECT branch FROM worktree WHERE origin = ?1 AND exporting_from = ?2 ORDER BY id"
        ))
        .bind(origin)
        .bind(from)
        .fetch_all(pool)
        .await?
    });
    Ok(rows.into_iter().map(|(b,)| b).collect())
}

/// Worktree `worktree_id`'s export is finished.
pub(crate) async fn clear_exporting(db: &Db, worktree_id: i64) -> Result<()> {
    on_pool!(db, pool => {
        sqlx::query(sql!(pool, "UPDATE worktree SET exporting_from = NULL WHERE id = ?1"))
            .bind(worktree_id)
            .execute(pool)
            .await?;
    });
    Ok(())
}

/// The root worktree of `worktree_id`'s family: the upstream it and its
/// sibling forks and drafts all draw versions from.
///
/// `COALESCE(family_id, id)` — a worktree with no family recorded is its
/// own, so a row that predates the column, or one written by a path that
/// forgot to set it, still resolves to a usable sequence rather than to
/// NULL.
pub(crate) async fn family_id(db: &Db, worktree_id: i64) -> Result<i64> {
    let row: (i64,) = on_pool!(db, pool => {
        sqlx::query_as(sql!(pool, "SELECT COALESCE(family_id, id) FROM worktree WHERE id = ?1"))
            .bind(worktree_id)
            .fetch_one(pool)
            .await?
    });
    Ok(row.0)
}

/// The next value the family's counter will hand out — one
/// past the highest version stamped so far.
///
/// Read (not drawn) at commit time so the commit message can record the
/// counter's high-water mark. It is a snapshot: a concurrent batch may
/// draw again before the commit lands, which is fine — the value only
/// has to cover the writes this commit carries, and the next commit's
/// trailer covers the rest.
pub(crate) async fn next_version(db: &Db, worktree_id: i64) -> Result<i64> {
    let row: (i64,) = on_pool!(db, pool => {
        sqlx::query_as(sql!(
            pool,
            "SELECT s.next_version FROM version_seq s JOIN worktree w \
             ON s.worktree_id = COALESCE(w.family_id, w.id) WHERE w.id = ?1"
        ))
        .bind(worktree_id)
        .fetch_one(pool)
        .await?
    });
    Ok(row.0)
}

/// Auto-pick `worktree.default_file_path` if not already set.
///
/// Run once at the end of [`crate::SyncedRepo::update_from_working_dir`].
/// `COALESCE` keeps the existing value when set (so operator
/// overrides survive re-syncs) and otherwise drops in the smallest
/// file the worktree has. `MIN()` is deterministic
/// and supported identically on both backends; when no records
/// exist it returns NULL and the column stays NULL.
pub(crate) async fn auto_pick_default_file(db: &Db, worktree_id: i64) -> Result<()> {
    on_pool!(db, pool => {
        sqlx::query(sql!(
            pool,
            "UPDATE worktree \
             SET default_file_path = COALESCE( \
                 default_file_path, \
                 (SELECT MIN(path) FROM file WHERE worktree_id = ?1)) \
             WHERE id = ?1"
        ))
        .bind(worktree_id)
        .execute(pool)
        .await?;
    });
    Ok(())
}

/// Unconditionally set `worktree.default_file_path` (or clear it
/// when `value == None`). Used by operators to override the auto-pick
/// done by `update_from_working_dir` on first run.
pub(crate) async fn set_default_file(db: &Db, worktree_id: i64, value: Option<&str>) -> Result<()> {
    on_pool!(db, pool => {
        sqlx::query(sql!(pool, "UPDATE worktree SET default_file_path = ?2 WHERE id = ?1"))
            .bind(worktree_id)
            .bind(value)
            .execute(pool)
            .await?;
    });
    Ok(())
}

impl Db {
    /// Set whether a server cloning the worktrees clones worktree
    /// `worktree_id`'s branch at startup.
    ///
    /// # Errors
    ///
    /// Returns [`crate::Error::Db`] if the statement fails.
    pub async fn set_clone_on_start(&self, worktree_id: i64, clone: bool) -> Result<()> {
        on_pool!(self, pool => {
            sqlx::query(sql!(pool, "UPDATE worktree SET clone_on_start = ?2 WHERE id = ?1"))
                .bind(worktree_id)
                .bind(clone)
                .execute(pool)
                .await?;
        });
        Ok(())
    }

    /// Set whether worktree `worktree_id`'s checkout holds commits its
    /// remote doesn't have yet.
    ///
    /// # Errors
    ///
    /// Returns [`crate::Error::Db`] if the statement fails.
    pub async fn set_push_pending(&self, worktree_id: i64, pending: bool) -> Result<()> {
        on_pool!(self, pool => {
            sqlx::query(sql!(pool, "UPDATE worktree SET push_pending = ?2 WHERE id = ?1"))
                .bind(worktree_id)
                .bind(pending)
                .execute(pool)
                .await?;
        });
        Ok(())
    }

    /// Record whether the repository `origin`, in any spelling of its url,
    /// is public: [`crate::model::PUBLIC`] or [`crate::model::PRIVATE`], or
    /// `None` for not known. Its worktrees, those created later included,
    /// read it.
    ///
    /// # Errors
    ///
    /// Returns [`crate::Error::Db`] if the statement fails, as it does for
    /// any other visibility.
    pub async fn set_visibility(&self, origin: &str, visibility: Option<&str>) -> Result<()> {
        let origin = crate::git::normalize_git_url_hard(origin);
        on_pool!(self, pool => {
            sqlx::query(sql!(
                pool,
                "INSERT INTO repository (origin, visibility) VALUES (?1, ?2) \
                 ON CONFLICT (origin) DO UPDATE SET visibility = excluded.visibility"
            ))
            .bind(&origin)
            .bind(visibility)
            .execute(pool)
            .await?;
        });
        Ok(())
    }

    /// Record the branch the repository `origin`'s HEAD names, in any
    /// spelling of its url, or `None` for not known. Its worktrees, those
    /// created later included, read it.
    ///
    /// # Errors
    ///
    /// Returns [`crate::Error::Db`] if the statement fails.
    pub async fn set_default_branch(&self, origin: &str, branch: Option<&str>) -> Result<()> {
        let origin = crate::git::normalize_git_url_hard(origin);
        on_pool!(self, pool => {
            sqlx::query(sql!(
                pool,
                "INSERT INTO repository (origin, default_branch) VALUES (?1, ?2) \
                 ON CONFLICT (origin) DO UPDATE SET default_branch = excluded.default_branch"
            ))
            .bind(&origin)
            .bind(branch)
            .execute(pool)
            .await?;
        });
        Ok(())
    }
}

/// Rename the repository `from` to `to` wherever the database keys it by
/// origin: its worktrees, its `repository` row and its credential grants.
/// Nothing changes, and it returns `false`, when a worktree already has the
/// origin `to`.
pub(crate) async fn rekey_origin(db: &Db, from: &str, to: &str) -> Result<bool> {
    on_pool!(db, pool => {
        let mut tx = crate::db::begin_write(pool).await?;
        let taken: Option<(i64,)> =
            sqlx::query_as(sql!(pool, "SELECT id FROM worktree WHERE origin = ?1 LIMIT 1"))
                .bind(to)
                .fetch_optional(&mut *tx)
                .await?;
        if taken.is_some() {
            return Ok(false);
        }
        sqlx::query(sql!(pool, "UPDATE worktree SET origin = ?2 WHERE origin = ?1"))
            .bind(from)
            .bind(to)
            .execute(&mut *tx)
            .await?;
        sqlx::query(sql!(
            pool,
            "UPDATE repository SET origin = ?2 WHERE origin = ?1 \
             AND NOT EXISTS (SELECT 1 FROM repository WHERE origin = ?2)"
        ))
        .bind(from)
        .bind(to)
        .execute(&mut *tx)
        .await?;
        sqlx::query(sql!(
            pool,
            "UPDATE credential_grant SET origin = ?2 WHERE origin = ?1 \
             AND NOT EXISTS (SELECT 1 FROM credential_grant g \
                 WHERE g.origin = ?2 AND g.token_digest = credential_grant.token_digest)"
        ))
        .bind(from)
        .bind(to)
        .execute(&mut *tx)
        .await?;
        tx.commit().await?;
        Ok(true)
    })
}
