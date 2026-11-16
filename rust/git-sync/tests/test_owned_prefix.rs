// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! A branch that owns a path prefix: it writes only under it, and another
//! worktree's write of a record under it goes to the branch's draft, made
//! over what that worktree saw (docs/branch-segments.md C.23), on both
//! backends.

mod common;

use common::{crud_test, head_commit_body};
use tempfile::TempDir;
use unfurl_git_sync::{
    BatchOp, CommitRef, Error, FormatRegistry, RecordQuery, ScanOptions, SyncedRepo, TxnMeta,
};

const PREFIX: &str = "submitted/acme/app/";
const SUBMITTED: &str = "submitted/acme/app/cloudmap.yml";
const MAIN_FILE: &str = "cloudmap.yaml";
const SECTION: &str = "/repositories";
const KEY: &str = "git://example.com/acme/lib.git";

fn git(dir: &std::path::Path, args: &[&str]) -> String {
    let out = std::process::Command::new("git")
        .args(["-c", "user.name=t", "-c", "user.email=t@example.com"])
        .args(["-c", "commit.gpgsign=false"])
        .args(args)
        .current_dir(dir)
        .output()
        .expect("git");
    assert!(out.status.success(), "git {args:?}: {out:?}");
    String::from_utf8_lossy(&out.stdout).trim().to_string()
}

/// A branch `feature` of `sync`'s repository at a commit git-sync made, so
/// it joins `sync`'s family, owning [`PREFIX`]. Its checkout is held by the
/// returned `TempDir`.
async fn a_branch(sync: &SyncedRepo, tmp: &TempDir) -> (SyncedRepo, TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    // a commit git-sync makes, whose trailer names the family
    upsert(
        sync,
        Some(MAIN_FILE),
        "git://example.com/base.git",
        "base",
        None,
    )
    .await
    .expect("write");
    let base = sync
        .commit_repository("base", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("a commit")
        .to_string();
    let dir = tempfile::tempdir().expect("tempdir");
    let path = dir.path().join("feature");
    let at = path.to_str().expect("utf8");
    git(
        tmp.path(),
        &["worktree", "add", "-q", "-b", "feature", at, &base],
    );
    let branch = SyncedRepo::open_on(
        &path,
        sync.db().clone(),
        FormatRegistry::with_builtins(),
        unfurl_git_sync::git::Trust::Full,
        unfurl_git_sync::OpenOptions::default(),
    )
    .await
    .expect("open");
    branch
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    sync.set_owned_prefix("feature", Some(PREFIX))
        .await
        .expect("own");
    (branch, dir)
}

fn named(n: &str) -> serde_json::Value {
    serde_json::json!({ "name": n })
}

async fn upsert(
    sync: &SyncedRepo,
    file: Option<&str>,
    key: &str,
    n: &str,
    token: Option<CommitRef>,
) -> unfurl_git_sync::Result<unfurl_git_sync::WriteOutcome> {
    sync.upsert_record(file, SECTION, key, named(n), token, false)
        .await
}

/// `key`'s name in `sync`'s own view, if it shows it.
async fn name_of(sync: &SyncedRepo, key: &str) -> Option<String> {
    let found = sync
        .find_records(&RecordQuery::default().path(SECTION).key(key))
        .await
        .expect("find");
    found
        .into_iter()
        .find(|r| !r.deleted)
        .map(|r| r.json["name"].as_str().unwrap_or("").to_string())
}

fn outside(result: unfurl_git_sync::Result<impl std::fmt::Debug>, within: &str) {
    match result {
        Err(Error::OutOfScope { within: w, .. }) => {
            assert!(w.contains(within), "{w:?} doesn't name {within:?}")
        }
        other => panic!("expected OutOfScope naming {within:?}: {other:?}"),
    }
}

fn conflict(result: unfurl_git_sync::Result<impl std::fmt::Debug>) {
    assert!(
        matches!(result, Err(Error::Conflict { .. })),
        "expected a conflict: {result:?}"
    );
}

/// The branch records its prefix, and no other worktree has one.
async fn a_branch_records_its_prefix(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    let own = branch.get_worktree().await.expect("worktree");
    assert_eq!(own.owned_prefix.as_deref(), Some(PREFIX));
    let main = sync.get_worktree().await.expect("worktree");
    assert_eq!(main.owned_prefix, None);
    sync.set_owned_prefix("feature", None).await.expect("clear");
    let own = branch.get_worktree().await.expect("worktree");
    assert_eq!(own.owned_prefix, None);
}
crud_test!(a_branch_records_its_prefix);

/// Main owns nothing, an unknown branch nothing, and a prefix can't nest
/// in or around another's, nor be malformed.
async fn a_prefix_is_refused_where_it_cant_be_owned(sync: &SyncedRepo, tmp: &TempDir) {
    let (_branch, _dir) = a_branch(sync, tmp).await;
    let main = sync.get_worktree().await.expect("worktree").branch;
    let refused = |r: unfurl_git_sync::Result<()>, what: &str| {
        assert!(matches!(r, Err(Error::Other(_))), "{what}: {r:?}");
    };
    refused(sync.set_owned_prefix(&main, Some("x/")).await, "the root");
    refused(
        sync.set_owned_prefix("nope", Some("x/")).await,
        "no worktree",
    );
    refused(
        sync.set_owned_prefix("feature", Some("a/../b/")).await,
        "..",
    );
    refused(
        sync.set_owned_prefix("feature", Some("a")).await,
        "no slash",
    );
    let head = common::head_commit(sync).await;
    sync.fork_branch("other", head).await.expect("fork");
    refused(
        sync.set_owned_prefix("other", Some("submitted/")).await,
        "around",
    );
    refused(
        sync.set_owned_prefix("other", Some("submitted/acme/app/x/"))
            .await,
        "in",
    );
    sync.set_owned_prefix("other", Some("submitted/other/"))
        .await
        .expect("a prefix of its own");
}
crud_test!(a_prefix_is_refused_where_it_cant_be_owned);

/// The owner writes under its prefix, and nowhere else: not a named file,
/// not through its default file, not by deleting or resolving one.
async fn the_owner_writes_under_its_prefix_only(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    let out = upsert(&branch, Some(SUBMITTED), KEY, "submitted", None)
        .await
        .expect("under its prefix");
    assert_eq!(out.worktree_id, branch.worktree_id());
    outside(
        upsert(&branch, Some(MAIN_FILE), KEY, "x", None).await,
        PREFIX,
    );
    let default = branch.get_worktree().await.expect("wt").default_file_path;
    assert_eq!(default.as_deref(), Some(MAIN_FILE), "the scan's pick");
    outside(
        upsert(&branch, None, "git://example.com/new.git", "x", None).await,
        PREFIX,
    );
    outside(branch.delete_file(MAIN_FILE, None).await, PREFIX);
    outside(
        branch
            .resolve_conflict(
                MAIN_FILE,
                SECTION,
                KEY,
                unfurl_git_sync::Resolution::Ours,
                None,
            )
            .await,
        PREFIX,
    );
}
crud_test!(the_owner_writes_under_its_prefix_only);

/// Main's write under the prefix lands in the owner's draft: the owner's
/// view shows it, main's doesn't, and its outcome names the owner.
async fn mains_write_under_a_prefix_lands_in_the_owners_draft(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    let out = upsert(sync, Some(SUBMITTED), KEY, "from main", None)
        .await
        .expect("sent on");
    assert_eq!(out.worktree_id, branch.worktree_id());
    assert_eq!(name_of(&branch, KEY).await.as_deref(), Some("from main"));
    assert_eq!(name_of(sync, KEY).await, None);
    let main = upsert(sync, Some(MAIN_FILE), KEY, "main's own", None)
        .await
        .expect("main's file");
    assert_eq!(main.worktree_id, sync.worktree_id());
}
crud_test!(mains_write_under_a_prefix_lands_in_the_owners_draft);

/// Main replaces its own write there only with that write's token: one
/// made since, or none, conflicts.
async fn mains_second_write_needs_its_first_writes_token(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    let first = upsert(sync, Some(SUBMITTED), KEY, "first", None)
        .await
        .expect("first");
    conflict(upsert(sync, Some(SUBMITTED), KEY, "second", None).await);
    let later = upsert(sync, Some(MAIN_FILE), "git://example.com/x.git", "x", None)
        .await
        .expect("a later write elsewhere");
    let later_token = Some(CommitRef::Pending(later.version));
    conflict(upsert(sync, Some(SUBMITTED), KEY, "second", later_token).await);
    let token = Some(CommitRef::Pending(first.version));
    let second = upsert(sync, Some(SUBMITTED), KEY, "second", token)
        .await
        .expect("with the first's token");
    assert_eq!(second.worktree_id, branch.worktree_id());
    assert_eq!(name_of(&branch, KEY).await.as_deref(), Some("second"));
}
crud_test!(mains_second_write_needs_its_first_writes_token);

/// The project's pending edit is one main never saw: main's write there
/// conflicts, and in a batch only that op fails.
async fn mains_write_over_the_projects_pending_edit_conflicts(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    upsert(&branch, Some(SUBMITTED), KEY, "the project's", None)
        .await
        .expect("the project's edit");
    conflict(upsert(sync, Some(SUBMITTED), KEY, "main's", None).await);
    let op = |file: &str, key: &str, n: &str| BatchOp::Upsert {
        file_path: Some(file.to_string()),
        path: SECTION.to_string(),
        key: key.to_string(),
        json: named(n),
        expected: None,
        resolve: false,
    };
    let ops = vec![
        op(SUBMITTED, KEY, "main's"),
        op(MAIN_FILE, "git://example.com/y.git", "main's own"),
    ];
    let outcome = sync.apply_batch(ops, false, None).await.expect("batch");
    assert_eq!(outcome.failed.len(), 1, "{outcome:?}");
    assert!(matches!(outcome.failed[0].error, Error::Conflict { .. }));
    assert_eq!(outcome.applied.len(), 1, "{outcome:?}");
    assert_eq!(
        name_of(&branch, KEY).await.as_deref(),
        Some("the project's")
    );
    let y = name_of(sync, "git://example.com/y.git").await;
    assert_eq!(y.as_deref(), Some("main's own"));
}
crud_test!(mains_write_over_the_projects_pending_edit_conflicts);

/// A batch writing in main's draft and the owner's leaves an audit row in
/// each, so the owner's commit names the batch's author.
async fn a_batch_audits_each_worktree_it_wrote(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, dir) = a_branch(sync, tmp).await;
    let op = |file: &str, key: &str| BatchOp::Upsert {
        file_path: Some(file.to_string()),
        path: SECTION.to_string(),
        key: key.to_string(),
        json: named("audited"),
        expected: None,
        resolve: false,
    };
    let ops = vec![op(MAIN_FILE, "git://example.com/y.git"), op(SUBMITTED, KEY)];
    let meta = TxnMeta {
        author: Some("Analyzer <a@example.com>".into()),
        message: Some("analysis".into()),
    };
    let outcome = sync
        .apply_batch(ops, true, Some(meta))
        .await
        .expect("batch");
    assert!(outcome.failed.is_empty(), "{outcome:?}");
    branch
        .commit_repository("submitted", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("a commit");
    let body = head_commit_body(&dir.path().join("feature"));
    assert!(body.contains("Analyzer <a@example.com>"), "{body}");
    assert!(body.contains(KEY), "{body}");
}
crud_test!(a_batch_audits_each_worktree_it_wrote);

/// Main can't delete or resolve a file under the prefix: those aren't
/// sent on.
async fn mains_delete_file_under_a_prefix_is_refused(sync: &SyncedRepo, tmp: &TempDir) {
    let (_branch, _dir) = a_branch(sync, tmp).await;
    outside(sync.delete_file(SUBMITTED, None).await, "feature");
}
crud_test!(mains_delete_file_under_a_prefix_is_refused);

/// A scan isn't a write: main takes in the branch's file when it merges
/// the branch.
async fn mains_scan_takes_in_a_merged_submission(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    upsert(&branch, Some(SUBMITTED), KEY, "submitted", None)
        .await
        .expect("submit");
    branch
        .commit_repository("submit", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("a commit");
    git(tmp.path(), &["merge", "-q", "--no-edit", "feature"]);
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert_eq!(name_of(sync, KEY).await.as_deref(), Some("submitted"));
}
crud_test!(mains_scan_takes_in_a_merged_submission);

/// With the prefix cleared, main's write there is main's again.
async fn clearing_the_prefix_returns_its_files(sync: &SyncedRepo, tmp: &TempDir) {
    let (_branch, _dir) = a_branch(sync, tmp).await;
    sync.set_owned_prefix("feature", None).await.expect("clear");
    let out = upsert(sync, Some(SUBMITTED), KEY, "main's", None)
        .await
        .expect("main's");
    assert_eq!(out.worktree_id, sync.worktree_id());
}
crud_test!(clearing_the_prefix_returns_its_files);

/// The live keys `sync`'s view holds in `file`.
async fn keys_in(sync: &SyncedRepo, file: &str) -> Vec<String> {
    let found = sync
        .find_records(&RecordQuery::default().file_path(file))
        .await
        .expect("find");
    found
        .into_iter()
        .filter(|r| !r.deleted)
        .map(|r| r.key)
        .collect()
}

/// The owner's write of a record main holds with the same content makes
/// no copy, alone or in a batch: its outcome names main's record. A write
/// that changes it makes one.
async fn an_owners_unchanged_copy_of_mains_record_isnt_made(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    // main's, from a_branch
    let base = "git://example.com/base.git";
    let out = upsert(&branch, Some(SUBMITTED), base, "base", None)
        .await
        .expect("unchanged");
    assert_eq!(out.worktree_id, sync.worktree_id());
    assert!(keys_in(&branch, SUBMITTED).await.is_empty());
    let op = |key: &str, n: &str| BatchOp::Upsert {
        file_path: Some(SUBMITTED.to_string()),
        path: SECTION.to_string(),
        key: key.to_string(),
        json: named(n),
        expected: None,
        resolve: false,
    };
    let ops = vec![op(base, "base"), op(KEY, "new")];
    let outcome = branch.apply_batch(ops, true, None).await.expect("batch");
    assert_eq!(outcome.applied.len(), 2, "{outcome:?}");
    assert_eq!(keys_in(&branch, SUBMITTED).await, [KEY]);
    let out = upsert(&branch, Some(SUBMITTED), base, "changed", None)
        .await
        .expect("a copy");
    assert_eq!(out.worktree_id, branch.worktree_id());
    let mut keys = keys_in(&branch, SUBMITTED).await;
    keys.sort();
    assert_eq!(keys, [KEY, base]);
}
crud_test!(an_owners_unchanged_copy_of_mains_record_isnt_made);
