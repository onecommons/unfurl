// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! A branch with no checkout, as `fork_branch` makes, written through
//! `apply_batch_on`, on both backends.

mod common;

use common::crud_test;
use tempfile::TempDir;
use unfurl_git_sync::{
    BatchOp, Error, FormatRegistry, OpenOptions, RecordQuery, ScanOptions, SyncedRepo,
    WorktreeFilter,
};

const SECTION: &str = "/repositories";
const KEY: &str = "git://example.com/acme/lib.git";
const MAIN_FILE: &str = "cloudmap.yaml";
const SUBMITTED: &str = "submitted/acme/app/cloudmap.yml";

fn upsert(file: &str, key: &str, name: &str) -> BatchOp {
    BatchOp::Upsert {
        file_path: Some(file.to_string()),
        path: SECTION.to_string(),
        key: key.to_string(),
        json: serde_json::json!({ "name": name }),
        expected: None,
        resolve: false,
    }
}

/// A branch `sub` of `sync`'s, with no checkout, at its head: its id.
async fn a_branch(sync: &SyncedRepo) -> i64 {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    let head = common::head_commit(sync).await;
    sync.fork_branch("sub", head)
        .await
        .expect("fork")
        .worktree_id
}

/// `key`'s name in worktree `w`'s own view, if it shows it.
async fn name_in(sync: &SyncedRepo, w: i64, key: &str) -> Option<String> {
    let only = WorktreeFilter {
        ids: Some(vec![w]),
        ..Default::default()
    };
    let q = RecordQuery::default()
        .path(SECTION)
        .key(key)
        .worktrees(only);
    let found = sync.find_records(&q).await.expect("find");
    found
        .into_iter()
        .find(|r| !r.deleted)
        .map(|r| r.json["name"].as_str().unwrap_or("").to_string())
}

/// The branch's draft takes the writes; main's view doesn't show them.
async fn a_branch_without_a_checkout_takes_writes(sync: &SyncedRepo, _tmp: &TempDir) {
    let sub = a_branch(sync).await;
    let ops = vec![upsert(MAIN_FILE, KEY, "on the branch")];
    let outcome = sync
        .apply_batch_on("sub", ops, true, None)
        .await
        .expect("batch");
    assert_eq!(outcome.applied.len(), 1, "{outcome:?}");
    assert_eq!(outcome.applied[0].outcome.worktree_id, sub);
    assert_eq!(
        name_in(sync, sub, KEY).await.as_deref(),
        Some("on the branch")
    );
    assert_eq!(name_in(sync, sync.worktree_id(), KEY).await, None);
}
crud_test!(a_branch_without_a_checkout_takes_writes);

/// The prefix the branch owns bounds them, as it bounds any write.
async fn its_prefix_bounds_them(sync: &SyncedRepo, _tmp: &TempDir) {
    let sub = a_branch(sync).await;
    sync.set_owned_prefix("sub", Some("submitted/acme/app/"))
        .await
        .expect("own");
    let outside = sync
        .apply_batch_on("sub", vec![upsert(MAIN_FILE, KEY, "x")], true, None)
        .await;
    assert!(
        matches!(outside, Err(Error::OutOfScope { .. })),
        "{outside:?}"
    );
    let under = vec![upsert(SUBMITTED, KEY, "submitted")];
    sync.apply_batch_on("sub", under, true, None)
        .await
        .expect("under its prefix");
    assert_eq!(name_in(sync, sub, KEY).await.as_deref(), Some("submitted"));
}
crud_test!(its_prefix_bounds_them);

/// The pathspecs of the handle writing don't bound another branch's
/// writes.
async fn this_handles_pathspecs_dont_bound_them(sync: &SyncedRepo, tmp: &TempDir) {
    let sub = a_branch(sync).await;
    let scoped = SyncedRepo::open_on(
        tmp.path(),
        sync.db().clone(),
        FormatRegistry::with_builtins(),
        unfurl_git_sync::git::Trust::Full,
        OpenOptions::default().pathspecs([MAIN_FILE]),
    )
    .await
    .expect("open scoped");
    let ops = vec![upsert(SUBMITTED, KEY, "elsewhere")];
    scoped
        .apply_batch_on("sub", ops, true, None)
        .await
        .expect("outside the handle's pathspecs");
    assert_eq!(name_in(sync, sub, KEY).await.as_deref(), Some("elsewhere"));
}
crud_test!(this_handles_pathspecs_dont_bound_them);

/// A branch the family doesn't have is refused.
async fn an_unknown_branch_is_refused(sync: &SyncedRepo, _tmp: &TempDir) {
    let read = sync
        .apply_batch_on("nope", vec![upsert(MAIN_FILE, KEY, "x")], true, None)
        .await;
    assert!(matches!(read, Err(Error::Other(_))), "{read:?}");
}
crud_test!(an_unknown_branch_is_refused);
