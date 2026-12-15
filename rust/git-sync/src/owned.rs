// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Path prefixes a branch owns: the files under one are that branch's to
//! write, and the rest of its family reaches them only through it.

use crate::db::store::Store;
use crate::error::{Error, Result};

/// Where a write to a file goes, by the prefixes its family owns.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum Route {
    /// The writer's own draft.
    Here,
    /// Nowhere: the writer owns `prefix`, and the file isn't under it.
    Outside { prefix: String },
    /// The draft of worktree `owner`, on `branch`, which owns `prefix`.
    Owner {
        owner: i64,
        branch: String,
        prefix: String,
    },
}

impl Route {
    /// The error for a write to `file_path` that can't go this way.
    pub(crate) fn refusal(&self, file_path: &str) -> Option<Error> {
        let within = match self {
            Route::Here => return None,
            Route::Outside { prefix } => format!("`{prefix}`, the prefix this worktree owns"),
            Route::Owner { branch, prefix, .. } => {
                format!("this worktree's files: branch `{branch}` owns `{prefix}`")
            }
        };
        Some(Error::OutOfScope {
            file_path: file_path.to_string(),
            within,
        })
    }
}

/// The prefixes a family's worktrees own, read once in a transaction.
pub(crate) struct Owners {
    prefixes: Vec<(i64, String, String)>,
}

impl Owners {
    /// The prefixes `family`'s worktrees own.
    pub(crate) async fn load<DB: Store>(
        tx: &mut sqlx::Transaction<'_, DB>,
        family: i64,
    ) -> Result<Self> {
        Ok(Owners {
            prefixes: DB::owned_prefixes(tx, family).await?,
        })
    }

    /// Whether worktree `w` owns a prefix.
    pub(crate) fn owns(&self, w: i64) -> bool {
        self.prefixes.iter().any(|(o, ..)| *o == w)
    }

    /// Where worktree `writer`'s write to `file_path` goes.
    pub(crate) fn route(&self, writer: i64, file_path: &str) -> Route {
        if let Some((_, _, own)) = self.prefixes.iter().find(|(w, ..)| *w == writer) {
            return match under(file_path, own) {
                true => Route::Here,
                false => Route::Outside {
                    prefix: own.clone(),
                },
            };
        }
        match self.prefixes.iter().find(|(_, _, p)| under(file_path, p)) {
            Some((owner, branch, prefix)) => Route::Owner {
                owner: *owner,
                branch: branch.clone(),
                prefix: prefix.clone(),
            },
            None => Route::Here,
        }
    }

    /// The prefix another worktree than `w` owns that nests in or around
    /// `prefix`, with that worktree's branch.
    fn overlapping(&self, w: i64, prefix: &str) -> Option<(&str, &str)> {
        self.prefixes
            .iter()
            .find(|(o, _, p)| *o != w && (under(prefix, p) || under(p, prefix)))
            .map(|(_, branch, p)| (branch.as_str(), p.as_str()))
    }
}

/// Whether `path` is under `prefix`, which ends in `/`.
fn under(path: &str, prefix: &str) -> bool {
    path.starts_with(prefix)
}

/// Why a branch can't own `prefix`, if it can't: it must be relative,
/// end in `/`, and name each directory plainly.
fn invalid_prefix(prefix: &str) -> Option<&'static str> {
    let Some(dirs) = prefix.strip_suffix('/') else {
        return Some("it must end in `/`");
    };
    if dirs
        .split('/')
        .any(|d| d.is_empty() || d == "." || d == "..")
    {
        return Some("each directory must be named, not empty, `.` or `..`");
    }
    None
}

/// Worktree `w`, of `family`, owns `prefix`, or none: refused for the
/// family's root, which the rest are read over, and for a prefix in or
/// around another's.
pub(crate) async fn set_in_pool<DB: Store>(
    pool: &sqlx::Pool<DB>,
    family: i64,
    w: i64,
    prefix: Option<&str>,
) -> Result<()> {
    if let Some(why) = prefix.and_then(invalid_prefix) {
        return Err(Error::Other(format!(
            "can't own the prefix {:?}: {why}",
            prefix.unwrap_or_default()
        )));
    }
    let mut tx = crate::db::begin_write(pool).await?;
    DB::lock_family(&mut tx, family).await?;
    if w == family && prefix.is_some() {
        return Err(Error::Other(
            "a family's root worktree can't own a prefix: the rest are read over it".into(),
        ));
    }
    if let Some(prefix) = prefix {
        let owners = Owners::load(&mut tx, family).await?;
        if let Some((branch, theirs)) = owners.overlapping(w, prefix) {
            return Err(Error::Other(format!(
                "can't own `{prefix}`: branch `{branch}` owns `{theirs}`"
            )));
        }
    }
    DB::set_owned_prefix(&mut tx, w, prefix).await?;
    tx.commit().await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn owners() -> Owners {
        Owners {
            prefixes: vec![(2, "acme".into(), "submitted/acme/app/".into())],
        }
    }

    #[test]
    fn the_owner_writes_under_its_prefix_only() {
        let o = owners();
        assert_eq!(o.route(2, "submitted/acme/app/cloudmap.yml"), Route::Here);
        assert!(matches!(o.route(2, "cloudmap.yaml"), Route::Outside { .. }));
    }

    #[test]
    fn another_worktree_under_the_prefix_writes_through_its_owner() {
        let o = owners();
        assert!(matches!(
            o.route(1, "submitted/acme/app/a.yml"),
            Route::Owner { owner: 2, .. }
        ));
        assert_eq!(o.route(1, "cloudmap.yaml"), Route::Here);
        // a sibling directory sharing the prefix's text up to the slash
        assert_eq!(o.route(1, "submitted/acme/application.yml"), Route::Here);
    }

    #[test]
    fn a_prefix_names_each_directory_and_ends_in_a_slash() {
        for bad in ["", "a", "/a/", "a//b/", "a/./b/", "a/../b/"] {
            assert!(invalid_prefix(bad).is_some(), "{bad:?}");
        }
        assert_eq!(invalid_prefix("submitted/acme/app/"), None);
    }

    #[test]
    fn a_prefix_in_or_around_anothers_overlaps() {
        let o = owners();
        assert!(o.overlapping(3, "submitted/").is_some());
        assert!(o.overlapping(3, "submitted/acme/app/x/").is_some());
        assert!(o.overlapping(2, "submitted/").is_none());
        assert!(o.overlapping(3, "submitted/other/").is_none());
    }
}
