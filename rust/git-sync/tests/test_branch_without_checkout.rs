// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! A branch with no checkout, as `fork_branch` makes, written through
//! `apply_batch_on`, committed through `commit_branch` and brought up to
//! main through `rebase_branch`, on both backends.

mod common;

use common::crud_test;
use tempfile::TempDir;
use unfurl_git_sync::{
    BatchOp, BranchRebased, CommitId, Error, FormatRegistry, OpenOptions, RecordQuery, ScanOptions,
    SyncedRepo, TxnMeta, WorktreeFilter,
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

/// Whether branch `name` has a ref in the repository at `dir`.
fn has_ref(dir: &std::path::Path, name: &str) -> bool {
    std::process::Command::new("git")
        .args(["rev-parse", "--verify", "-q", &format!("refs/heads/{name}")])
        .current_dir(dir)
        .output()
        .expect("git")
        .status
        .success()
}

async fn write(sync: &SyncedRepo, key: &str, name: &str) {
    let meta = TxnMeta {
        author: Some("Analyzer <a@example.com>".into()),
        message: Some("analysis".into()),
    };
    sync.apply_batch_on("sub", vec![upsert(SUBMITTED, key, name)], true, Some(meta))
        .await
        .expect("write");
}

/// The commit carries the branch's draft, onto the commit it forked at,
/// with the batch's author in its rollup; the ref is made; the draft is
/// folded, so a second call makes none.
async fn a_commit_carries_the_branchs_draft(sync: &SyncedRepo, tmp: &TempDir) {
    a_branch(sync).await;
    let fork = git(tmp.path(), &["rev-parse", "HEAD"]);
    write(sync, KEY, "submitted").await;
    let commit = sync
        .commit_branch("sub", "submit")
        .await
        .expect("commit")
        .expect("a commit")
        .to_string();
    assert_eq!(git(tmp.path(), &["rev-parse", "sub"]), commit);
    assert_eq!(git(tmp.path(), &["rev-parse", "sub^"]), fork);
    let file = git(tmp.path(), &["show", &format!("sub:{SUBMITTED}")]);
    assert!(file.contains(KEY), "{file}");
    let body = git(tmp.path(), &["log", "-1", "--format=%B", "sub"]);
    assert!(body.starts_with("submit"), "{body}");
    assert!(body.contains("Analyzer <a@example.com>"), "{body}");
    let again = sync.commit_branch("sub", "again").await.expect("commit");
    assert_eq!(again, None);
}
crud_test!(a_commit_carries_the_branchs_draft);

/// A second commit is made on the first, and the ref moves to it.
async fn a_second_commit_moves_the_ref(sync: &SyncedRepo, tmp: &TempDir) {
    a_branch(sync).await;
    write(sync, KEY, "first").await;
    let first = sync.commit_branch("sub", "first").await.expect("commit");
    write(sync, KEY, "second").await;
    let second = sync.commit_branch("sub", "second").await.expect("commit");
    let (first, second) = (first.expect("first"), second.expect("second"));
    assert_eq!(git(tmp.path(), &["rev-parse", "sub"]), second.to_string());
    assert_eq!(git(tmp.path(), &["rev-parse", "sub^"]), first.to_string());
}
crud_test!(a_second_commit_moves_the_ref);

/// With nothing pending there's no commit, and no ref.
async fn nothing_pending_makes_no_commit(sync: &SyncedRepo, tmp: &TempDir) {
    a_branch(sync).await;
    let none = sync.commit_branch("sub", "nothing").await.expect("commit");
    assert_eq!(none, None);
    assert!(!has_ref(tmp.path(), "sub"));
}
crud_test!(nothing_pending_makes_no_commit);

/// A branch a worktree has checked out is refused, main's included.
async fn a_checked_out_branch_is_refused(sync: &SyncedRepo, tmp: &TempDir) {
    a_branch(sync).await;
    let main = git(tmp.path(), &["rev-parse", "--abbrev-ref", "HEAD"]);
    let refused = sync.commit_branch(&main, "x").await;
    assert!(matches!(refused, Err(Error::Other(_))), "{refused:?}");
    let dir = tempfile::tempdir().expect("tempdir");
    let path = dir.path().join("feature");
    let at = path.to_str().expect("utf8");
    git(tmp.path(), &["worktree", "add", "-q", "-b", "feature", at]);
    let feature = SyncedRepo::open_on(
        &path,
        sync.db().clone(),
        FormatRegistry::with_builtins(),
        unfurl_git_sync::git::Trust::Full,
        OpenOptions::default(),
    )
    .await
    .expect("open");
    feature
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    let refused = sync.commit_branch("feature", "x").await;
    assert!(matches!(refused, Err(Error::Other(_))), "{refused:?}");
}
crud_test!(a_checked_out_branch_is_refused);

/// A ref someone moved off the branch's line is refused; one left behind
/// it, as a commit that stopped before moving it leaves it, is brought up
/// first.
async fn a_ref_off_the_line_is_refused_and_one_behind_caught_up(sync: &SyncedRepo, tmp: &TempDir) {
    a_branch(sync).await;
    let fork = git(tmp.path(), &["rev-parse", "HEAD"]);
    write(sync, KEY, "first").await;
    let first = sync
        .commit_branch("sub", "first")
        .await
        .expect("commit")
        .expect("a commit")
        .to_string();
    git(tmp.path(), &["branch", "-f", "sub", &fork]);
    write(sync, KEY, "second").await;
    let second = sync
        .commit_branch("sub", "second")
        .await
        .expect("caught up");
    assert_eq!(git(tmp.path(), &["rev-parse", "sub^"]), first);
    assert_eq!(
        git(tmp.path(), &["rev-parse", "sub"]),
        second.expect("a commit").to_string()
    );
    sync.upsert_record(
        Some(MAIN_FILE),
        SECTION,
        "git://example.com/m.git",
        serde_json::json!({"name": "m"}),
        None,
        false,
    )
    .await
    .expect("main's write");
    let elsewhere = sync
        .commit_repository("main's", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("a commit")
        .to_string();
    git(tmp.path(), &["branch", "-f", "sub", &elsewhere]);
    write(sync, KEY, "third").await;
    let refused = sync.commit_branch("sub", "third").await;
    assert!(matches!(refused, Err(Error::Other(_))), "{refused:?}");
}
crud_test!(a_ref_off_the_line_is_refused_and_one_behind_caught_up);

/// Main merges the committed branch and keeps its record's id.
async fn main_merges_the_branch_with_its_ids(sync: &SyncedRepo, tmp: &TempDir) {
    let sub = a_branch(sync).await;
    write(sync, KEY, "submitted").await;
    sync.commit_branch("sub", "submit")
        .await
        .expect("commit")
        .expect("a commit");
    let id = |w: i64| async move {
        let only = WorktreeFilter {
            ids: Some(vec![w]),
            ..Default::default()
        };
        let q = RecordQuery::default()
            .path(SECTION)
            .key(KEY)
            .worktrees(only);
        sync.find_records(&q).await.expect("find")[0].id
    };
    let on_branch = id(sub).await;
    git(tmp.path(), &["merge", "-q", "--no-edit", "sub"]);
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert_eq!(id(sync.worktree_id()).await, on_branch);
}
crud_test!(main_merges_the_branch_with_its_ids);

const PREFIX: &str = "submitted/acme/app/";
const OTHER: &str = "git://example.com/acme/other.git";

fn commit_id(text: &str) -> CommitId {
    text.parse().expect("a commit id")
}

/// `key`'s live rows in main's read with branch `sub` over it, owning
/// [`PREFIX`]: `(worktree, name)`.
async fn layered(
    sync: &SyncedRepo,
    sub: i64,
    key: &str,
) -> unfurl_git_sync::Result<Vec<(i64, String)>> {
    let q = RecordQuery::default().path(SECTION).key(key);
    Ok(sync
        .layers(&[sub])
        .find_records(&q)
        .await?
        .into_iter()
        .filter(|r| !r.deleted)
        .map(|r| {
            let name = r.json["name"].as_str().unwrap_or("").to_string();
            (r.worktree_id, name)
        })
        .collect())
}

/// Branch `sub` submits [`KEY`] and commits it, owning `prefix` if one is
/// given: its id and commit.
async fn submitted(sync: &SyncedRepo, prefix: Option<&str>) -> (i64, String) {
    let sub = a_branch(sync).await;
    if let Some(prefix) = prefix {
        sync.set_owned_prefix("sub", Some(prefix))
            .await
            .expect("own");
    }
    write(sync, KEY, "submitted").await;
    let commit = sync
        .commit_branch("sub", "submit")
        .await
        .expect("commit")
        .expect("a commit");
    (sub, commit.to_string())
}

/// Main merges `commit` with the reviewer's change to [`KEY`], and scans.
async fn merge_with_a_change(
    sync: &SyncedRepo,
    tmp: &TempDir,
    commit: &str,
) -> unfurl_git_sync::SyncOutcome {
    git(
        tmp.path(),
        &["merge", "-q", "--no-ff", "--no-commit", commit],
    );
    common::rename_name_in(tmp, SUBMITTED, "submitted", "reviewed");
    git(tmp.path(), &["commit", "-qam", "merge, reviewed"]);
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan")
}

/// A branch main merged with a change takes main in through
/// `rebase_branch`: the reviewer's value, its pending edit kept, its ref at
/// main's commit. One that owns no prefix, which main's scan leaves alone.
async fn a_merged_branch_takes_main_in(sync: &SyncedRepo, tmp: &TempDir) {
    let (sub, commit) = submitted(sync, None).await;
    let scanned = merge_with_a_change(sync, tmp, &commit).await;
    assert!(scanned.caught_up.is_empty(), "{:?}", scanned.caught_up);
    assert_eq!(name_in(sync, sub, KEY).await.as_deref(), Some("submitted"));
    write(sync, OTHER, "pending").await;
    let main = git(tmp.path(), &["rev-parse", "HEAD"]);
    let rebased = sync
        .rebase_branch("sub", commit_id(&main))
        .await
        .expect("rebase");
    let expected = BranchRebased::Moved {
        from: commit_id(&commit),
        to: commit_id(&main),
    };
    assert_eq!(rebased, expected);
    assert_eq!(name_in(sync, sub, KEY).await.as_deref(), Some("reviewed"));
    assert_eq!(name_in(sync, sub, OTHER).await.as_deref(), Some("pending"));
    assert_eq!(git(tmp.path(), &["rev-parse", "sub"]), main);
}
crud_test!(a_merged_branch_takes_main_in);

/// Main's scan of a merge that changed a user branch's file brings that
/// branch up to main: fresh, with the reviewer's value, its ref at main's
/// commit.
async fn mains_scan_catches_up_a_user_branch_it_merged(sync: &SyncedRepo, tmp: &TempDir) {
    let (sub, commit) = submitted(sync, Some(PREFIX)).await;
    let scanned = merge_with_a_change(sync, tmp, &commit).await;
    assert_eq!(scanned.caught_up, ["sub"]);
    let reviewed = layered(sync, sub, KEY).await.expect("fresh");
    assert_eq!(reviewed, [(sub, "reviewed".to_string())]);
    let main = git(tmp.path(), &["rev-parse", "HEAD"]);
    assert_eq!(git(tmp.path(), &["rev-parse", "sub"]), main);
}
crud_test!(mains_scan_catches_up_a_user_branch_it_merged);

/// Main merging a reviewer's commit made on the user branch, as a merge
/// request's reviewer pushes to its source branch, catches the branch up
/// too: its own commit comes in under the reviewer's.
async fn a_reviewers_commit_on_the_branch_catches_it_up(sync: &SyncedRepo, tmp: &TempDir) {
    let (sub, _) = submitted(sync, Some(PREFIX)).await;
    let dir = tempfile::tempdir().expect("tempdir");
    let review = dir.path().join("review");
    let at = review.to_str().expect("utf8");
    git(
        tmp.path(),
        &["worktree", "add", "-q", "-b", "review", at, "sub"],
    );
    let file = review.join(SUBMITTED);
    let text = std::fs::read_to_string(&file).expect("read");
    let reviewed = text.replace("name: submitted", "name: reviewed");
    assert_ne!(reviewed, text);
    std::fs::write(&file, reviewed).expect("write");
    git(&review, &["commit", "-qam", "review"]);
    git(
        tmp.path(),
        &["merge", "-q", "--no-ff", "--no-edit", "review"],
    );
    let scanned = sync
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert_eq!(scanned.caught_up, ["sub"]);
    let fresh = layered(sync, sub, KEY).await.expect("fresh");
    assert_eq!(fresh, [(sub, "reviewed".to_string())]);
}
crud_test!(a_reviewers_commit_on_the_branch_catches_it_up);

/// A fix made on main to a branch's folder after main merged the branch,
/// such as a reviewer's in GitLab, catches the branch up again: the fix,
/// its pending edit kept.
async fn a_later_fix_on_main_catches_the_branch_up(sync: &SyncedRepo, tmp: &TempDir) {
    let (sub, _) = submitted(sync, Some(PREFIX)).await;
    git(tmp.path(), &["merge", "-q", "--no-ff", "--no-edit", "sub"]);
    let merged = sync
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert_eq!(merged.caught_up, ["sub"]);
    write(sync, OTHER, "pending").await;
    common::rename_name_in(tmp, SUBMITTED, "submitted", "fixed");
    git(tmp.path(), &["commit", "-qam", "fix"]);
    let scanned = sync
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert_eq!(scanned.caught_up, ["sub"]);
    let fixed = layered(sync, sub, KEY).await.expect("fresh");
    assert_eq!(fixed, [(sub, "fixed".to_string())]);
    assert_eq!(name_in(sync, sub, OTHER).await.as_deref(), Some("pending"));
}
crud_test!(a_later_fix_on_main_catches_the_branch_up);

/// Main squash-merges `commit` in one commit, as GitLab's fast-forward
/// method does, then scans.
async fn squash_into_main(
    sync: &SyncedRepo,
    tmp: &TempDir,
    commit: &str,
    reviewed: bool,
) -> unfurl_git_sync::SyncOutcome {
    git(tmp.path(), &["merge", "-q", "--squash", commit]);
    if reviewed {
        common::rename_name_in(tmp, SUBMITTED, "submitted", "reviewed");
    }
    git(tmp.path(), &["commit", "-qam", "squashed"]);
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan")
}

/// A squash merge that keeps the branch's files catches the branch up:
/// fresh, its ref at main's commit.
async fn a_clean_squash_catches_up(sync: &SyncedRepo, tmp: &TempDir) {
    let (sub, commit) = submitted(sync, Some(PREFIX)).await;
    let scanned = squash_into_main(sync, tmp, &commit, false).await;
    assert_eq!(scanned.caught_up, ["sub"]);
    let fresh = layered(sync, sub, KEY).await.expect("fresh");
    assert_eq!(fresh, [(sub, "submitted".to_string())]);
    let main = git(tmp.path(), &["rev-parse", "HEAD"]);
    assert_eq!(git(tmp.path(), &["rev-parse", "sub"]), main);
}
crud_test!(a_clean_squash_catches_up);

/// GitLab's merge-commit method with squash makes a squash commit on the
/// branch's base and merges that into main: it catches the branch up too.
async fn a_squash_under_a_merge_commit_catches_up(sync: &SyncedRepo, tmp: &TempDir) {
    let (sub, _) = submitted(sync, Some(PREFIX)).await;
    let base = git(tmp.path(), &["merge-base", "HEAD", "sub"]);
    let dir = tempfile::tempdir().expect("tempdir");
    let path = dir.path().join("squash");
    let at = path.to_str().expect("utf8");
    git(
        tmp.path(),
        &["worktree", "add", "-q", "--detach", at, &base],
    );
    git(&path, &["merge", "-q", "--squash", "sub"]);
    git(&path, &["commit", "-qm", "squashed"]);
    let squash = git(&path, &["rev-parse", "HEAD"]);
    git(
        tmp.path(),
        &["merge", "-q", "--no-ff", "--no-edit", &squash],
    );
    let scanned = sync
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert_eq!(scanned.caught_up, ["sub"]);
    let fresh = layered(sync, sub, KEY).await.expect("fresh");
    assert_eq!(fresh, [(sub, "submitted".to_string())]);
}
crud_test!(a_squash_under_a_merge_commit_catches_up);

/// A squash with the reviewer's change leaves the branch stale until
/// `reset_branch` brings it to main: the reviewer's value, its pending
/// edit kept, its ref at main's commit.
async fn a_squash_with_a_change_waits_for_a_reset(sync: &SyncedRepo, tmp: &TempDir) {
    let (sub, commit) = submitted(sync, Some(PREFIX)).await;
    let scanned = squash_into_main(sync, tmp, &commit, true).await;
    assert!(scanned.caught_up.is_empty(), "{:?}", scanned.caught_up);
    let stale = layered(sync, sub, KEY).await;
    assert!(matches!(stale, Err(Error::Stale { .. })), "{stale:?}");
    let rebased = sync.rebase_branch("sub", commit_id(&git(tmp.path(), &["rev-parse", "HEAD"])));
    assert!(matches!(rebased.await, Ok(BranchRebased::Refused(_))));
    write(sync, OTHER, "pending").await;
    let main = git(tmp.path(), &["rev-parse", "HEAD"]);
    let reset = sync
        .reset_branch("sub", commit_id(&main))
        .await
        .expect("reset");
    let expected = BranchRebased::Moved {
        from: commit_id(&commit),
        to: commit_id(&main),
    };
    assert_eq!(reset, expected);
    let reviewed = layered(sync, sub, KEY).await.expect("fresh");
    assert_eq!(reviewed, [(sub, "reviewed".to_string())]);
    assert_eq!(name_in(sync, sub, OTHER).await.as_deref(), Some("pending"));
    assert_eq!(git(tmp.path(), &["rev-parse", "sub"]), main);
    let again = sync.reset_branch("sub", commit_id(&main)).await;
    assert_eq!(again.expect("reset"), BranchRebased::Ahead);
}
crud_test!(a_squash_with_a_change_waits_for_a_reset);

/// A branch that committed again after the commit main squashed stays
/// where it is.
async fn a_branch_committed_after_the_squash_stays_behind(sync: &SyncedRepo, tmp: &TempDir) {
    let (_, first) = submitted(sync, Some(PREFIX)).await;
    write(sync, OTHER, "later").await;
    let later = sync
        .commit_branch("sub", "later")
        .await
        .expect("commit")
        .expect("a commit")
        .to_string();
    let scanned = squash_into_main(sync, tmp, &first, false).await;
    assert!(scanned.caught_up.is_empty(), "{:?}", scanned.caught_up);
    assert_eq!(git(tmp.path(), &["rev-parse", "sub"]), later);
}
crud_test!(a_branch_committed_after_the_squash_stays_behind);

/// A user branch whose commit the repository lost doesn't stop main's scan
/// of a commit that changes its prefix.
async fn a_branch_whose_commit_is_gone_doesnt_stop_the_scan(sync: &SyncedRepo, tmp: &TempDir) {
    submitted(sync, Some(PREFIX)).await;
    git(tmp.path(), &["branch", "-q", "-D", "sub"]);
    git(tmp.path(), &["reflog", "expire", "--expire=now", "--all"]);
    git(tmp.path(), &["gc", "-q", "--prune=now"]);
    let notes = tmp.path().join(PREFIX).join("notes.txt");
    std::fs::create_dir_all(notes.parent().expect("a parent")).expect("mkdir");
    std::fs::write(&notes, "notes\n").expect("write");
    git(tmp.path(), &["add", "."]);
    git(tmp.path(), &["commit", "-qm", "notes"]);
    let scanned = sync
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert!(scanned.caught_up.is_empty(), "{:?}", scanned.caught_up);
}
crud_test!(a_branch_whose_commit_is_gone_doesnt_stop_the_scan);

/// A clean merge catches the branch up too, which was fresh already.
async fn a_clean_merge_catches_up_too(sync: &SyncedRepo, tmp: &TempDir) {
    let (sub, _) = submitted(sync, Some(PREFIX)).await;
    git(tmp.path(), &["merge", "-q", "--no-ff", "--no-edit", "sub"]);
    let scanned = sync
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert_eq!(scanned.caught_up, ["sub"]);
    let main = git(tmp.path(), &["rev-parse", "HEAD"]);
    assert_eq!(git(tmp.path(), &["rev-parse", "sub"]), main);
    let fresh = layered(sync, sub, KEY).await.expect("fresh");
    assert_eq!(fresh, [(sub, "submitted".to_string())]);
}
crud_test!(a_clean_merge_catches_up_too);

/// A branch that committed again after the commit main merged stays
/// where it is, and stale.
async fn a_branch_with_later_commits_stays_behind(sync: &SyncedRepo, tmp: &TempDir) {
    let (sub, first) = submitted(sync, Some(PREFIX)).await;
    write(sync, OTHER, "later").await;
    let later = sync
        .commit_branch("sub", "later")
        .await
        .expect("commit")
        .expect("a commit")
        .to_string();
    let scanned = merge_with_a_change(sync, tmp, &first).await;
    assert!(scanned.caught_up.is_empty(), "{:?}", scanned.caught_up);
    assert_eq!(git(tmp.path(), &["rev-parse", "sub"]), later);
    let stale = layered(sync, sub, KEY).await;
    assert!(matches!(stale, Err(Error::Stale { .. })), "{stale:?}");
}
crud_test!(a_branch_with_later_commits_stays_behind);

/// A checkout of a new branch `feature`, in the family, scanned: its
/// handle, the directory holding it, and its path.
async fn a_checkout(sync: &SyncedRepo, tmp: &TempDir) -> (SyncedRepo, TempDir, std::path::PathBuf) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    // a commit git-sync makes, whose trailer puts the checkout in the family
    sync.upsert_record(
        Some(MAIN_FILE),
        SECTION,
        OTHER,
        serde_json::json!({"name": "base"}),
        None,
        false,
    )
    .await
    .expect("main's write");
    sync.commit_repository("base", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("a commit");
    let dir = tempfile::tempdir().expect("tempdir");
    let path = dir.path().join("feature");
    let at = path.to_str().expect("utf8");
    git(tmp.path(), &["worktree", "add", "-q", "-b", "feature", at]);
    let feature = SyncedRepo::open_on(
        &path,
        sync.db().clone(),
        FormatRegistry::with_builtins(),
        unfurl_git_sync::git::Trust::Full,
        OpenOptions::default(),
    )
    .await
    .expect("open");
    feature
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    (feature, dir, path)
}

/// A user branch with a checkout is left to its owner: main's scan of its
/// merge doesn't move it.
async fn a_checked_out_user_branch_is_left_alone(sync: &SyncedRepo, tmp: &TempDir) {
    let (feature, _dir, _) = a_checkout(sync, tmp).await;
    sync.set_owned_prefix("feature", Some(PREFIX))
        .await
        .expect("own");
    feature
        .upsert_record(
            Some(SUBMITTED),
            SECTION,
            KEY,
            serde_json::json!({"name": "submitted"}),
            None,
            false,
        )
        .await
        .expect("write");
    let committed = feature
        .commit_repository("submit", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("a commit")
        .to_string();
    let scanned = merge_with_a_change(sync, tmp, "feature").await;
    assert!(scanned.caught_up.is_empty(), "{:?}", scanned.caught_up);
    assert_eq!(git(tmp.path(), &["rev-parse", "feature"]), committed);
}
crud_test!(a_checked_out_user_branch_is_left_alone);

/// A user branch that a branch other than main merges stays where it is:
/// it's read over main.
async fn a_merge_into_another_branch_leaves_it_alone(sync: &SyncedRepo, tmp: &TempDir) {
    let (feature, _dir, path) = a_checkout(sync, tmp).await;
    let (_, commit) = submitted(sync, Some(PREFIX)).await;
    git(&path, &["merge", "-q", "--no-ff", "--no-edit", "sub"]);
    let scanned = feature
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert!(scanned.caught_up.is_empty(), "{:?}", scanned.caught_up);
    assert_eq!(git(tmp.path(), &["rev-parse", "sub"]), commit);
}
crud_test!(a_merge_into_another_branch_leaves_it_alone);

/// Only the branches a merge brought in catch up: another user branch,
/// at a commit main's history holds, stays where it is.
async fn only_merged_branches_catch_up(sync: &SyncedRepo, tmp: &TempDir) {
    let (_, commit) = submitted(sync, Some(PREFIX)).await;
    let head = common::head_commit(sync).await;
    let other = sync
        .fork_branch("other", head)
        .await
        .expect("fork")
        .worktree_id;
    sync.set_owned_prefix("other", Some("submitted/acme/other/"))
        .await
        .expect("own");
    let scanned = merge_with_a_change(sync, tmp, &commit).await;
    assert_eq!(scanned.caught_up, ["sub"]);
    assert_eq!(name_in(sync, other, KEY).await, None);
}
crud_test!(only_merged_branches_catch_up);

/// A branch main hasn't merged is refused, its ref where it was; one whose
/// history holds the target is ahead.
async fn an_unmerged_branch_is_refused(sync: &SyncedRepo, tmp: &TempDir) {
    a_branch(sync).await;
    let fork = git(tmp.path(), &["rev-parse", "HEAD"]);
    write(sync, KEY, "submitted").await;
    let committed = sync
        .commit_branch("sub", "submit")
        .await
        .expect("commit")
        .expect("a commit")
        .to_string();
    let ahead = sync.rebase_branch("sub", commit_id(&fork)).await;
    assert_eq!(ahead.expect("rebase"), BranchRebased::Ahead);
    sync.upsert_record(
        Some(MAIN_FILE),
        SECTION,
        "git://example.com/m.git",
        serde_json::json!({"name": "m"}),
        None,
        false,
    )
    .await
    .expect("main's write");
    let elsewhere = sync
        .commit_repository("main's", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("a commit");
    let refused = sync.rebase_branch("sub", elsewhere).await.expect("rebase");
    assert!(matches!(refused, BranchRebased::Refused(_)), "{refused:?}");
    assert_eq!(git(tmp.path(), &["rev-parse", "sub"]), committed);
}
crud_test!(an_unmerged_branch_is_refused);

/// Catching up rebuilds the branch, which answers an older cursor over
/// the stack with `Reset`.
async fn catching_up_resets_an_old_cursor(sync: &SyncedRepo, tmp: &TempDir) {
    let (sub, commit) = submitted(sync, Some(PREFIX)).await;
    let both = WorktreeFilter {
        ids: Some(vec![sync.worktree_id(), sub]),
        ..Default::default()
    };
    let since = sync.watermark(Some(&both)).await.expect("watermark");
    let scanned = merge_with_a_change(sync, tmp, &commit).await;
    assert_eq!(scanned.caught_up, ["sub"]);
    let q = RecordQuery::default().since_version(since);
    let read = sync.layers(&[sub]).find_records(&q).await;
    assert!(matches!(read, Err(Error::Reset { .. })), "{read:?}");
}
crud_test!(catching_up_resets_an_old_cursor);

/// A branch never committed takes main's later commit in, its pending
/// edit kept, and still has no ref.
async fn a_branch_never_committed_takes_main_in(sync: &SyncedRepo, tmp: &TempDir) {
    let sub = a_branch(sync).await;
    write(sync, KEY, "pending").await;
    sync.upsert_record(
        Some(MAIN_FILE),
        SECTION,
        OTHER,
        serde_json::json!({"name": "main's"}),
        None,
        false,
    )
    .await
    .expect("main's write");
    let later = sync
        .commit_repository("main's", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("a commit");
    let rebased = sync.rebase_branch("sub", later).await.expect("rebase");
    assert!(
        matches!(rebased, BranchRebased::Moved { .. }),
        "{rebased:?}"
    );
    assert!(!has_ref(tmp.path(), "sub"));
    assert_eq!(name_in(sync, sub, OTHER).await.as_deref(), Some("main's"));
    assert_eq!(name_in(sync, sub, KEY).await.as_deref(), Some("pending"));
}
crud_test!(a_branch_never_committed_takes_main_in);
