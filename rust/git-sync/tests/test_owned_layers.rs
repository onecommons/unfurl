// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! A read of main with a branch that owns a path prefix over it: the
//! branch's rows under the prefix, main's elsewhere, refused while main's
//! rows under the prefix aren't those of a merge base of the two
//! (docs/branch-segments.md C.23, C.24), on both backends; worktrees of
//! other families read whole beside it; and a file filter restricting one
//! worktree of a read.

mod common;

use common::crud_test;
use tempfile::TempDir;
use unfurl_git_sync::{
    Error, FacetPath, FacetSpec, FormatRegistry, Layers, RecordQuery, ScanOptions, SyncedRepo,
    WorktreeFilter,
};

const PREFIX: &str = "submitted/acme/app/";
const SUBMITTED: &str = "submitted/acme/app/cloudmap.yml";
const MORE: &str = "submitted/acme/app/more.yml";
const MAIN_FILE: &str = "cloudmap.yaml";
const SECTION: &str = "/repositories";
const BASE: &str = "git://example.com/base.git";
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

async fn upsert(sync: &SyncedRepo, file: &str, key: &str, json: serde_json::Value) {
    sync.upsert_record(Some(file), SECTION, key, json, None, false)
        .await
        .expect("write");
}

fn named(n: &str) -> serde_json::Value {
    serde_json::json!({ "name": n })
}

/// A branch `feature` of `sync`'s repository, of its family, owning
/// [`PREFIX`], its checkout at the returned path, held by the `TempDir`.
async fn a_branch(sync: &SyncedRepo, tmp: &TempDir) -> (SyncedRepo, std::path::PathBuf, TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    // a commit git-sync makes, whose trailer names the family
    upsert(sync, MAIN_FILE, BASE, named("base")).await;
    let base = commit(sync, "base").await;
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
    scan(&branch).await;
    sync.set_owned_prefix("feature", Some(PREFIX))
        .await
        .expect("own");
    (branch, path, dir)
}

async fn scan(sync: &SyncedRepo) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
}

async fn commit(sync: &SyncedRepo, message: &str) -> String {
    sync.commit_repository(message, Default::default())
        .await
        .expect("commit")
        .commit
        .expect("a commit")
        .to_string()
}

fn over(sync: &SyncedRepo, branch: &SyncedRepo) -> Layers {
    sync.layers(&[branch.worktree_id()])
}

/// `key`'s live rows in the layered read: `(worktree, file, name)`.
async fn rows(layers: &Layers, key: &str) -> Vec<(i64, String, String)> {
    layers
        .find_records(&RecordQuery::default().path(SECTION).key(key))
        .await
        .expect("find")
        .into_iter()
        .filter(|r| !r.deleted)
        .map(|r| {
            let name = r.json["name"].as_str().unwrap_or("").to_string();
            (r.worktree_id, r.file_path, name)
        })
        .collect()
}

fn stale(result: unfurl_git_sync::Result<impl std::fmt::Debug>) {
    assert!(
        matches!(result, Err(Error::Stale { .. })),
        "expected Stale: {result:?}"
    );
}

/// The branch submits [`KEY`] and commits it, and main merges it.
async fn submitted_and_merged(sync: &SyncedRepo, tmp: &TempDir, branch: &SyncedRepo) {
    upsert(branch, SUBMITTED, KEY, named("submitted")).await;
    commit(branch, "submit").await;
    git(
        tmp.path(),
        &["merge", "-q", "--no-ff", "--no-edit", "feature"],
    );
    scan(sync).await;
}

/// A record main changes outside the prefix after the fork comes back
/// once, main's: the branch's copy from before is its inherited one.
async fn mains_change_outside_the_prefix_comes_back_once(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    upsert(sync, MAIN_FILE, BASE, named("main's")).await;
    commit(sync, "main's").await;
    let main = sync.worktree_id();
    let expected = vec![(main, MAIN_FILE.to_string(), "main's".to_string())];
    assert_eq!(rows(&over(sync, &branch), BASE).await, expected);
    // a pending edit of main's too
    upsert(sync, MAIN_FILE, BASE, named("pending")).await;
    let expected = vec![(main, MAIN_FILE.to_string(), "pending".to_string())];
    assert_eq!(rows(&over(sync, &branch), BASE).await, expected);
}
crud_test!(mains_change_outside_the_prefix_comes_back_once);

/// A record main deletes outside the prefix is absent.
async fn mains_deletion_outside_the_prefix_is_absent(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    sync.delete_record(Some(MAIN_FILE), SECTION, BASE, None, false)
        .await
        .expect("delete");
    assert_eq!(rows(&over(sync, &branch), BASE).await, []);
}
crud_test!(mains_deletion_outside_the_prefix_is_absent);

/// The branch's records in any file under its prefix come from it, and
/// its edit of a record it committed shows once.
async fn the_branchs_records_under_its_prefix_are_its_own(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    upsert(&branch, SUBMITTED, KEY, named("submitted")).await;
    upsert(
        &branch,
        MORE,
        "git://example.com/acme/more.git",
        named("more"),
    )
    .await;
    commit(&branch, "submit").await;
    upsert(&branch, SUBMITTED, KEY, named("edited")).await;
    let layers = over(sync, &branch);
    let b = branch.worktree_id();
    let expected = vec![(b, SUBMITTED.to_string(), "edited".to_string())];
    assert_eq!(rows(&layers, KEY).await, expected);
    let more = rows(&layers, "git://example.com/acme/more.git").await;
    assert_eq!(more, [(b, MORE.to_string(), "more".to_string())]);
}
crud_test!(the_branchs_records_under_its_prefix_are_its_own);

/// After main merges the branch unchanged, the branch is fresh with no
/// rebase, and its next edit of the accepted record shows once.
async fn after_a_clean_merge_the_branchs_edit_shows_once(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    submitted_and_merged(sync, tmp, &branch).await;
    let layers = over(sync, &branch);
    let b = branch.worktree_id();
    let expected = vec![(b, SUBMITTED.to_string(), "submitted".to_string())];
    assert_eq!(rows(&layers, KEY).await, expected);
    upsert(&branch, SUBMITTED, KEY, named("resubmitted")).await;
    let expected = vec![(b, SUBMITTED.to_string(), "resubmitted".to_string())];
    assert_eq!(rows(&layers, KEY).await, expected);
}
crud_test!(after_a_clean_merge_the_branchs_edit_shows_once);

/// After main fast-forwards onto the branch, the branch is fresh.
async fn after_main_fast_forwards_the_branch_is_fresh(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    upsert(&branch, SUBMITTED, KEY, named("submitted")).await;
    commit(&branch, "submit").await;
    git(tmp.path(), &["merge", "-q", "--ff-only", "feature"]);
    scan(sync).await;
    let b = branch.worktree_id();
    let expected = vec![(b, SUBMITTED.to_string(), "submitted".to_string())];
    assert_eq!(rows(&over(sync, &branch), KEY).await, expected);
}
crud_test!(after_main_fast_forwards_the_branch_is_fresh);

/// A merge the reviewer changed is stale until the branch takes it in,
/// here by a fast-forward onto main.
async fn a_merge_the_reviewer_changed_is_stale_until_taken_in(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, path, _dir) = a_branch(sync, tmp).await;
    upsert(&branch, SUBMITTED, KEY, named("submitted")).await;
    commit(&branch, "submit").await;
    git(
        tmp.path(),
        &["merge", "-q", "--no-ff", "--no-commit", "feature"],
    );
    common::rename_name_in(tmp, SUBMITTED, "submitted", "reviewed");
    git(tmp.path(), &["commit", "-qam", "merge, reviewed"]);
    scan(sync).await;
    let layers = over(sync, &branch);
    stale(layers.find_records(&RecordQuery::default()).await);
    let main = git(tmp.path(), &["rev-parse", "--abbrev-ref", "HEAD"]);
    git(&path, &["merge", "-q", "--ff-only", &main]);
    scan(&branch).await;
    let b = branch.worktree_id();
    let expected = vec![(b, SUBMITTED.to_string(), "reviewed".to_string())];
    assert_eq!(rows(&layers, KEY).await, expected);
}
crud_test!(a_merge_the_reviewer_changed_is_stale_until_taken_in);

/// A merge of main into the branch takes main's change in too: the branch,
/// with a commit of its own since, is fresh again.
async fn merging_main_into_the_branch_takes_its_change_in(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, path, _dir) = a_branch(sync, tmp).await;
    upsert(&branch, SUBMITTED, KEY, named("submitted")).await;
    commit(&branch, "submit").await;
    git(
        tmp.path(),
        &["merge", "-q", "--no-ff", "--no-commit", "feature"],
    );
    common::rename_name_in(tmp, SUBMITTED, "submitted", "reviewed");
    git(tmp.path(), &["commit", "-qam", "merge, reviewed"]);
    scan(sync).await;
    upsert(
        &branch,
        MORE,
        "git://example.com/acme/more.git",
        named("more"),
    )
    .await;
    commit(&branch, "more").await;
    let layers = over(sync, &branch);
    stale(layers.find_records(&RecordQuery::default()).await);
    let main = git(tmp.path(), &["rev-parse", "--abbrev-ref", "HEAD"]);
    git(&path, &["merge", "-q", "--no-ff", "--no-edit", &main]);
    scan(&branch).await;
    let b = branch.worktree_id();
    let expected = vec![(b, SUBMITTED.to_string(), "reviewed".to_string())];
    assert_eq!(rows(&layers, KEY).await, expected);
}
crud_test!(merging_main_into_the_branch_takes_its_change_in);

/// A commit of main's own changing a file under the prefix makes the
/// branch stale, for facets and changes too.
async fn an_outside_commit_under_the_prefix_is_stale(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    submitted_and_merged(sync, tmp, &branch).await;
    common::rename_name_in(tmp, SUBMITTED, "submitted", "by hand");
    git(tmp.path(), &["commit", "-qam", "by hand"]);
    scan(sync).await;
    let layers = over(sync, &branch);
    stale(layers.find_records(&RecordQuery::default()).await);
    let spec = FacetSpec {
        group: FacetPath::new(vec!["name".into()], false).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    stale(layers.facet_records(&RecordQuery::default(), &spec).await);
    stale(layers.list_changes(None, false).await);
}
crud_test!(an_outside_commit_under_the_prefix_is_stale);

/// A fork splitting main's head, where the merge's rows are, leaves the
/// branch fresh.
async fn a_split_of_mains_head_leaves_the_branch_fresh(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    submitted_and_merged(sync, tmp, &branch).await;
    let merge = git(tmp.path(), &["rev-parse", "HEAD"]);
    upsert(sync, MAIN_FILE, BASE, named("later")).await;
    commit(sync, "later").await;
    let dir = tempfile::tempdir().expect("tempdir");
    let path = dir.path().join("other");
    let at = path.to_str().expect("utf8");
    git(
        tmp.path(),
        &["worktree", "add", "-q", "-b", "other", at, &merge],
    );
    let other = SyncedRepo::open_on(
        &path,
        sync.db().clone(),
        FormatRegistry::with_builtins(),
        unfurl_git_sync::git::Trust::Full,
        unfurl_git_sync::OpenOptions::default(),
    )
    .await
    .expect("open");
    scan(&other).await;
    let b = branch.worktree_id();
    let expected = vec![(b, SUBMITTED.to_string(), "submitted".to_string())];
    assert_eq!(rows(&over(sync, &branch), KEY).await, expected);
}
crud_test!(a_split_of_mains_head_leaves_the_branch_fresh);

/// A prefix matches its own text: `_` in it is no wildcard.
async fn a_prefix_matches_its_text_only(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    sync.set_owned_prefix("feature", Some("submitted/a_b/"))
        .await
        .expect("own");
    let file = "submitted/axb/cloudmap.yml";
    upsert(sync, file, KEY, named("main's")).await;
    let main = sync.worktree_id();
    let expected = vec![(main, file.to_string(), "main's".to_string())];
    assert_eq!(rows(&over(sync, &branch), KEY).await, expected);
}
crud_test!(a_prefix_matches_its_text_only);

/// A record held under the prefix and in main's file is two rows, both on
/// a page of one.
async fn a_record_in_both_is_two_rows_on_one_page(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    upsert(&branch, SUBMITTED, BASE, named("changed")).await;
    let page = over(sync, &branch)
        .find_records(&RecordQuery::default().path(SECTION).key(BASE).limit(1))
        .await
        .expect("find");
    let mut files: Vec<String> = page.into_iter().map(|r| r.file_path).collect();
    files.sort();
    assert_eq!(files, [MAIN_FILE, SUBMITTED]);
}
crud_test!(a_record_in_both_is_two_rows_on_one_page);

/// A facet counts a record held in both once in a cell both land in.
async fn a_facet_counts_a_record_held_twice_once(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    let tiered = |n: &str| serde_json::json!({ "name": n, "tier": "gold" });
    upsert(sync, MAIN_FILE, BASE, tiered("main's")).await;
    upsert(&branch, SUBMITTED, BASE, tiered("the branch's")).await;
    let spec = FacetSpec {
        group: FacetPath::new(vec!["tier".into()], false).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let facets = over(sync, &branch)
        .facet_records(&RecordQuery::default().path(SECTION), &spec)
        .await
        .expect("facet");
    let gold = facets
        .groups
        .iter()
        .find(|row| row.group == Some(serde_json::json!("gold")))
        .map(|row| row.count);
    assert_eq!(gold, Some(1), "{facets:?}");
}
crud_test!(a_facet_counts_a_record_held_twice_once);

/// A cursor over the stack sees both sides' later changes, each side's
/// own: main's outside the prefix, though the branch has taken it in too,
/// and the branch's under it.
async fn a_cursor_sees_both_sides_later_writes(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, path, _dir) = a_branch(sync, tmp).await;
    let both = WorktreeFilter {
        ids: Some(vec![sync.worktree_id(), branch.worktree_id()]),
        ..Default::default()
    };
    let since = sync.watermark(Some(&both)).await.expect("watermark");
    upsert(sync, MAIN_FILE, BASE, named("later")).await;
    commit(sync, "later").await;
    // main's commit in the branch's view too, outside its prefix: main's
    // change, not the branch's
    let main = git(tmp.path(), &["rev-parse", "--abbrev-ref", "HEAD"]);
    git(&path, &["merge", "-q", "--ff-only", &main]);
    scan(&branch).await;
    upsert(&branch, SUBMITTED, KEY, named("later")).await;
    let layers = over(sync, &branch);
    let changed = |records: Vec<unfurl_git_sync::Record>| {
        let mut seen: Vec<(i64, String)> = records
            .into_iter()
            .map(|r| (r.worktree_id, r.key))
            .collect();
        seen.sort();
        seen
    };
    let (main, b) = (sync.worktree_id(), branch.worktree_id());
    let expected = vec![(main, BASE.to_string()), (b, KEY.to_string())];
    let listed = layers.list_changes(Some(since), false).await.expect("list");
    assert_eq!(changed(listed), expected);
    let found = layers
        .find_records(&RecordQuery::default().path(SECTION).since_version(since))
        .await
        .expect("find");
    assert_eq!(changed(found), expected);
}
crud_test!(a_cursor_sees_both_sides_later_writes);

/// A rebuild of the branch answers an older cursor with `Reset`.
async fn a_rebuild_of_the_branch_resets_a_cursor(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, path, _dir) = a_branch(sync, tmp).await;
    upsert(&branch, SUBMITTED, KEY, named("submitted")).await;
    commit(&branch, "submit").await;
    let both = WorktreeFilter {
        ids: Some(vec![sync.worktree_id(), branch.worktree_id()]),
        ..Default::default()
    };
    let since = sync.watermark(Some(&both)).await.expect("watermark");
    git(&path, &["reset", "-q", "--hard", "HEAD~1"]);
    scan(&branch).await;
    let read = over(sync, &branch)
        .find_records(&RecordQuery::default().since_version(since))
        .await;
    assert!(matches!(read, Err(Error::Reset { .. })), "{read:?}");
}
crud_test!(a_rebuild_of_the_branch_resets_a_cursor);

/// A stack of none, of main itself, of a branch with no prefix, or of
/// another family's worktree is refused, as is a query naming worktrees.
async fn a_stack_is_refused_where_it_cant_be_read(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    let q = RecordQuery::default();
    let other = |r: unfurl_git_sync::Result<Vec<unfurl_git_sync::Record>>, what: &str| {
        assert!(matches!(r, Err(Error::Other(_))), "{what}: {r:?}");
    };
    other(sync.layers(&[]).find_records(&q).await, "none");
    other(
        sync.layers(&[sync.worktree_id()]).find_records(&q).await,
        "main",
    );
    let head = common::head_commit(sync).await;
    let forked = sync.fork_branch("plain", head).await.expect("fork");
    other(
        sync.layers(&[forked.worktree_id]).find_records(&q).await,
        "no prefix",
    );
    let named_worktrees = q.clone().worktrees(WorktreeFilter::default());
    other(
        over(sync, &branch).find_records(&named_worktrees).await,
        "worktrees",
    );
    let (elsewhere, _dir) = another_family(sync).await;
    let read = sync
        .layers(&[elsewhere.worktree_id()])
        .find_records(&q)
        .await;
    assert!(
        matches!(read, Err(Error::CursorAcrossFamilies { .. })),
        "{read:?}"
    );
}
crud_test!(a_stack_is_refused_where_it_cant_be_read);

/// Another repository on `sync`'s database, scanned: a worktree of another
/// family, held by the `TempDir`.
async fn another_family(sync: &SyncedRepo) -> (SyncedRepo, TempDir) {
    let dir = tempfile::tempdir().expect("tempdir");
    common::init_repo_with_fixture(dir.path()).await;
    let elsewhere = SyncedRepo::open_on(
        dir.path(),
        sync.db().clone(),
        FormatRegistry::with_builtins(),
        unfurl_git_sync::git::Trust::Full,
        unfurl_git_sync::OpenOptions::default(),
    )
    .await
    .expect("open");
    scan(&elsewhere).await;
    (elsewhere, dir)
}

fn by_id(ids: &[i64]) -> WorktreeFilter {
    WorktreeFilter {
        ids: Some(ids.to_vec()),
        ..Default::default()
    }
}

/// `key`'s live rows in the layered read with `beside` named by id:
/// `(worktree, file, name)`, sorted.
async fn rows_beside(layers: &Layers, key: &str, beside: &[i64]) -> Vec<(i64, String, String)> {
    let q = RecordQuery::default()
        .path(SECTION)
        .key(key)
        .worktrees(by_id(beside));
    found(layers, &q).await
}

/// The live rows of `q` in the layered read: `(worktree, file, name)`,
/// sorted.
async fn found(layers: &Layers, q: &RecordQuery) -> Vec<(i64, String, String)> {
    let mut rows: Vec<(i64, String, String)> = layers
        .find_records(q)
        .await
        .expect("find")
        .into_iter()
        .filter(|r| !r.deleted)
        .map(|r| {
            let name = r.json["name"].as_str().unwrap_or("").to_string();
            (r.worktree_id, r.file_path, name)
        })
        .collect();
    rows.sort();
    rows
}

/// A worktree of another family named beside the stack reads whole, its
/// files under the branch's prefix too, while the stack keeps its filter:
/// the branch's inherited copy of main's record stays out.
async fn another_familys_rows_read_whole_beside_the_stack(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    let (elsewhere, _other) = another_family(sync).await;
    upsert(&branch, SUBMITTED, KEY, named("submitted")).await;
    upsert(&elsewhere, SUBMITTED, KEY, named("elsewhere")).await;
    let layers = over(sync, &branch);
    let (main, b, e) = (
        sync.worktree_id(),
        branch.worktree_id(),
        elsewhere.worktree_id(),
    );
    let mut expected = vec![
        (b, SUBMITTED.to_string(), "submitted".to_string()),
        (e, SUBMITTED.to_string(), "elsewhere".to_string()),
    ];
    expected.sort();
    assert_eq!(rows_beside(&layers, KEY, &[e]).await, expected);
    let mains = vec![(main, MAIN_FILE.to_string(), "base".to_string())];
    assert_eq!(rows_beside(&layers, BASE, &[e]).await, mains);
    // naming the stack's own worktrees beside it adds nothing
    assert_eq!(rows_beside(&layers, KEY, &[main, b, e]).await, expected);
}
crud_test!(another_familys_rows_read_whole_beside_the_stack);

/// A facet over the stack counts the records of a worktree beside it,
/// under the branch's prefix too.
async fn a_facet_counts_the_rows_beside_the_stack(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    let (elsewhere, _other) = another_family(sync).await;
    let tiered = |n: &str| serde_json::json!({ "name": n, "tier": "gold" });
    upsert(sync, MAIN_FILE, BASE, tiered("main's")).await;
    upsert(&branch, SUBMITTED, KEY, tiered("the branch's")).await;
    let only_there = "git://example.com/elsewhere/only.git";
    upsert(&elsewhere, SUBMITTED, only_there, tiered("elsewhere")).await;
    let spec = FacetSpec {
        group: FacetPath::new(vec!["tier".into()], false).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let q = RecordQuery::default()
        .path(SECTION)
        .worktrees(by_id(&[elsewhere.worktree_id()]));
    let facets = over(sync, &branch)
        .facet_records(&q, &spec)
        .await
        .expect("facet");
    let gold = facets
        .groups
        .iter()
        .find(|row| row.group == Some(serde_json::json!("gold")))
        .map(|row| row.count);
    assert_eq!(gold, Some(3), "{facets:?}");
}
crud_test!(a_facet_counts_the_rows_beside_the_stack);

/// Worktrees beside the stack are refused when named but by id, of the
/// stack's family, or two of one family, and a cursor across families is.
async fn what_the_stack_cant_read_beside_it_is_refused(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    let (elsewhere, _other) = another_family(sync).await;
    let layers = over(sync, &branch);
    let other = |r: unfurl_git_sync::Result<Vec<unfurl_git_sync::Record>>, what: &str| {
        assert!(matches!(r, Err(Error::Other(_))), "{what}: {r:?}");
    };
    let by_origin = WorktreeFilter {
        ids: Some(vec![elsewhere.worktree_id()]),
        origin: Some("git://example.com/elsewhere.git".into()),
        ..Default::default()
    };
    let q = RecordQuery::default();
    other(
        layers.find_records(&q.clone().worktrees(by_origin)).await,
        "by origin",
    );
    let head = common::head_commit(sync).await;
    let sibling = sync.fork_branch("plain", head).await.expect("fork");
    other(
        layers
            .find_records(&q.clone().worktrees(by_id(&[sibling.worktree_id])))
            .await,
        "the stack's family",
    );
    let theirs = common::head_commit(&elsewhere).await;
    let cousin = elsewhere.fork_branch("other", theirs).await.expect("fork");
    let two = by_id(&[elsewhere.worktree_id(), cousin.worktree_id]);
    other(
        layers.find_records(&q.clone().worktrees(two)).await,
        "two of one",
    );
    let spec = FacetSpec {
        group: FacetPath::new(vec!["name".into()], false).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let two = by_id(&[elsewhere.worktree_id(), cousin.worktree_id]);
    let facets = layers.facet_records(&q.clone().worktrees(two), &spec).await;
    assert!(matches!(facets, Err(Error::Other(_))), "facets: {facets:?}");
    let across = q
        .clone()
        .worktrees(by_id(&[elsewhere.worktree_id()]))
        .since_version(0);
    let read = layers.find_records(&across).await;
    assert!(
        matches!(read, Err(Error::CursorAcrossFamilies { .. })),
        "{read:?}"
    );
}
crud_test!(what_the_stack_cant_read_beside_it_is_refused);

async fn write(on: &SyncedRepo, file: &str, path: &str, key: &str, json: serde_json::Value) {
    on.upsert_record(Some(file), path, key, json, None, false)
        .await
        .expect("write");
}

/// A file filter restricting the worktree beside the stack leaves that
/// worktree's other files out and the stack's rows whole, the branch's
/// under its prefix included.
async fn a_file_filter_restricts_the_worktree_beside_alone(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    let (elsewhere, _other) = another_family(sync).await;
    upsert(&branch, SUBMITTED, KEY, named("submitted")).await;
    upsert(&elsewhere, MAIN_FILE, BASE, named("elsewhere's")).await;
    upsert(&elsewhere, "other.yml", KEY, named("elsewhere's other")).await;
    let (main, b, e) = (
        sync.worktree_id(),
        branch.worktree_id(),
        elsewhere.worktree_id(),
    );
    let q = |key: &str| {
        RecordQuery::default()
            .path(SECTION)
            .key(key)
            .worktrees(by_id(&[e]))
            .file_path(MAIN_FILE)
            .file_worktree(e)
    };
    let layers = over(sync, &branch);
    let submitted = vec![(b, SUBMITTED.to_string(), "submitted".to_string())];
    assert_eq!(found(&layers, &q(KEY)).await, submitted);
    let mut bases = vec![
        (main, MAIN_FILE.to_string(), "base".to_string()),
        (e, MAIN_FILE.to_string(), "elsewhere's".to_string()),
    ];
    bases.sort();
    assert_eq!(found(&layers, &q(BASE)).await, bases);
}
crud_test!(a_file_filter_restricts_the_worktree_beside_alone);

/// A subtype expansion under a file filter restricting one worktree reads
/// that worktree's types in the file alone and every other one's whole, in
/// a read across repositories and in one over a stack.
async fn a_file_filter_restricts_one_worktrees_types_alone(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    let (elsewhere, _other) = another_family(sync).await;
    let a_type = |name: &str| serde_json::json!({"name": name, "extends": [name, "test.Top"]});
    let typed = |name: &str| serde_json::json!({"type": {name: {}}});
    write(sync, "types.yml", "/types", "test.Kid", a_type("test.Kid")).await;
    write(sync, MAIN_FILE, "/artifacts", "main's", typed("test.Kid")).await;
    let child = a_type("test.Child");
    write(&elsewhere, "types.yml", "/types", "test.Child", child).await;
    write(
        &elsewhere,
        MAIN_FILE,
        "/artifacts",
        "elsewhere's",
        typed("test.Child"),
    )
    .await;
    let (main, e) = (sync.worktree_id(), elsewhere.worktree_id());
    let under_top = |ids: &[i64]| {
        RecordQuery::default()
            .path("/artifacts")
            .type_names(["test.Top"])
            .subtypes(true)
            .worktrees(by_id(ids))
            .file_path(MAIN_FILE)
            .file_worktree(e)
    };
    let keys = |records: Vec<unfurl_git_sync::Record>| {
        records.into_iter().map(|r| r.key).collect::<Vec<_>>()
    };
    let across = sync.find_records(&under_top(&[main, e])).await;
    assert_eq!(keys(across.expect("across")), ["main's"]);
    let layered = over(sync, &branch).find_records(&under_top(&[e])).await;
    assert_eq!(keys(layered.expect("layered")), ["main's"]);
}
crud_test!(a_file_filter_restricts_one_worktrees_types_alone);

/// The facet of [`a_file_filter_restricts_the_worktree_beside_alone`]'s
/// read counts the rows it returns.
async fn a_facet_counts_what_a_file_filter_for_one_worktree_passes(
    sync: &SyncedRepo,
    tmp: &TempDir,
) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    let (elsewhere, _other) = another_family(sync).await;
    let tiered = |n: &str| serde_json::json!({ "name": n, "tier": "gold" });
    upsert(sync, MAIN_FILE, BASE, tiered("main's")).await;
    upsert(&branch, SUBMITTED, KEY, tiered("the branch's")).await;
    upsert(
        &elsewhere,
        MAIN_FILE,
        "git://example.com/e/in.git",
        tiered("in"),
    )
    .await;
    upsert(
        &elsewhere,
        "other.yml",
        "git://example.com/e/out.git",
        tiered("out"),
    )
    .await;
    let e = elsewhere.worktree_id();
    let q = RecordQuery::default()
        .path(SECTION)
        .worktrees(by_id(&[e]))
        .file_path(MAIN_FILE)
        .file_worktree(e);
    assert_eq!(gold(&over(sync, &branch), &q).await, Some(3));
}
crud_test!(a_facet_counts_what_a_file_filter_for_one_worktree_passes);

/// How many records `q` finds with `"tier": "gold"`, by facet.
async fn gold(layers: &Layers, q: &RecordQuery) -> Option<i64> {
    let spec = FacetSpec {
        group: FacetPath::new(vec!["tier".into()], false).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let facets = layers.facet_records(q, &spec).await.expect("facet");
    facets
        .groups
        .iter()
        .find(|row| row.group == Some(serde_json::json!("gold")))
        .map(|row| row.count)
}

/// A facet across one family's worktrees, git's rule resolving them, counts
/// what a file filter restricting one of them passes, by place and reading
/// every row: rows it shares with main whole, its own in the file alone.
#[test]
fn a_facet_by_the_rule_counts_what_a_file_filter_for_one_worktree_passes() {
    let rt = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("runtime");
    let (sync, tmp) = rt.block_on(common::sqlite_fixture());
    let (branch, _path, _dir) = rt.block_on(a_branch(&sync, &tmp));
    let tiered = |n: &str| serde_json::json!({ "name": n, "tier": "gold" });
    rt.block_on(async {
        upsert(&sync, MAIN_FILE, BASE, tiered("main's")).await;
        upsert(&branch, SUBMITTED, KEY, tiered("in")).await;
        upsert(
            &branch,
            MORE,
            "git://example.com/acme/out.git",
            tiered("out"),
        )
        .await;
    });
    let b = branch.worktree_id();
    let q = RecordQuery::default()
        .path(SECTION)
        .worktrees(by_id(&[sync.worktree_id(), b]))
        .file_path(SUBMITTED)
        .file_worktree(b);
    let spec = FacetSpec {
        group: FacetPath::new(vec!["tier".into()], false).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let count = || {
        let facets = rt.block_on(sync.facet_records(&q, &spec)).expect("facet");
        let gold = facets
            .groups
            .iter()
            .find(|row| row.group == Some(serde_json::json!("gold")))
            .map(|row| row.count);
        (gold, facets.total)
    };
    let by_place = count();
    assert_eq!(by_place.0, Some(2), "{by_place:?}");
    assert_eq!(unfurl_git_sync::reading_every_row(count), by_place);
}

/// Main's delete of a record its view lacks, in a file under a branch's
/// prefix, reaches the branch's record there, pending or committed, given
/// its token: a submission's delete of a record it submitted. Without one,
/// neither an update nor a delete finds it.
async fn mains_delete_under_a_prefix_reaches_the_owners_record(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    let pending = branch
        .upsert_record(Some(SUBMITTED), SECTION, KEY, named("pending"), None, false)
        .await
        .expect("write");
    unseen_by_main(sync, &branch, SUBMITTED, "pending").await;
    let token = Some(unfurl_git_sync::CommitRef::Pending(pending.version));
    sync.delete_record(Some(SUBMITTED), SECTION, KEY, token, false)
        .await
        .expect("main's delete of a pending record");
    assert_eq!(rows(&over(sync, &branch), KEY).await, []);

    let committed = branch
        .upsert_record(Some(MORE), SECTION, KEY, named("committed"), None, false)
        .await
        .expect("write");
    commit(&branch, "submit").await;
    unseen_by_main(sync, &branch, MORE, "committed").await;
    let token = Some(unfurl_git_sync::CommitRef::Pending(committed.version));
    sync.delete_record(Some(MORE), SECTION, KEY, token, false)
        .await
        .expect("main's delete of a committed record");
    assert_eq!(rows(&over(sync, &branch), KEY).await, []);

    let missing = sync
        .delete_record(
            Some(MORE),
            SECTION,
            "git://example.com/none.git",
            None,
            false,
        )
        .await;
    assert!(
        matches!(missing, Err(Error::NotFound { .. })),
        "{missing:?}"
    );
}
crud_test!(mains_delete_under_a_prefix_reaches_the_owners_record);

/// Main's update and delete without a token of `KEY` in `file`, which
/// `branch` alone holds, named `name`: neither finds it.
async fn unseen_by_main(sync: &SyncedRepo, branch: &SyncedRepo, file: &str, name: &str) {
    let updated = sync
        .update_record(Some(file), SECTION, KEY, named("main's"), None, false)
        .await;
    assert!(
        matches!(updated, Err(Error::NotFound { .. })),
        "{updated:?}"
    );
    let deleted = sync
        .delete_record(Some(file), SECTION, KEY, None, false)
        .await;
    assert!(
        matches!(deleted, Err(Error::NotFound { .. })),
        "{deleted:?}"
    );
    let shown: Vec<String> = rows(&over(sync, branch), KEY)
        .await
        .into_iter()
        .map(|(_, _, n)| n)
        .collect();
    assert_eq!(shown, [name]);
}

/// Main's writes naming a file under a branch's prefix, by what holds the
/// record there and the token each names: a token names the branch's
/// record where main's view lacks it, pending or committed, and `Absent`
/// none there; without one,
/// a write over a pending edit is refused, an update or delete of a record
/// main never saw finds none, and an upsert of one the branch committed,
/// or of none, writes.
async fn mains_writes_under_a_prefix_by_what_holds_the_record(sync: &SyncedRepo, tmp: &TempDir) {
    use unfurl_git_sync::CommitRef;
    const MERGED: &str = "submitted/acme/app/merged.yml";
    const OPS: [&str; 3] = ["upsert", "update", "delete"];
    const TOKENS: [&str; 6] = ["none", "right", "wrong", "absent", "newer", "commit"];
    let key =
        |state: &str, op: &str, token: &str| format!("git://example.com/{state}/{op}/{token}.git");
    let cells = |state: &'static str| {
        OPS.iter()
            .flat_map(move |op| TOKENS.iter().map(move |t| (state, *op, *t)))
    };
    let mut right = std::collections::HashMap::new();
    // main's merged copies, in the commit the branch forks from
    for (state, op, token) in cells("M").chain(cells("MP")) {
        let k = key(state, op, token);
        let out = sync
            .upsert_record(Some(MERGED), SECTION, &k, named("merged"), None, false)
            .await
            .expect("write");
        right.insert(k, out.version);
    }
    let (branch, _path, _dir) = a_branch(sync, tmp).await;
    for (state, op, token) in cells("C") {
        let k = key(state, op, token);
        let out = branch
            .upsert_record(
                Some(SUBMITTED),
                SECTION,
                &k,
                named("committed"),
                None,
                false,
            )
            .await
            .expect("write");
        right.insert(k, out.version);
    }
    let committed = commit(&branch, "submit").await;
    for (state, file) in [("P", SUBMITTED), ("MP", MERGED)] {
        for (state, op, token) in cells(state) {
            let k = key(state, op, token);
            let out = branch
                .upsert_record(Some(file), SECTION, &k, named("pending"), None, false)
                .await
                .expect("write");
            right.insert(k, out.version);
        }
    }
    let expected = |state: &str, op: &str, token: &str| -> &'static str {
        match (state, token, op) {
            // the branch's commit names no record main saw
            (_, "commit", _) => "conflict",
            // a newer token is a watermark of main's view, which lacks the
            // branch's record
            ("M", "newer", _) => "ok",
            ("N", "newer", "update" | "delete") => "not found",
            (_, "newer", _) => "conflict",
            ("N", "absent", "upsert") => "ok",
            ("N", "absent", _) => "not found",
            (_, "absent", _) => "conflict",
            (_, "wrong", "upsert") => "conflict",
            ("N", "wrong", _) => "not found",
            (_, "wrong", _) => "conflict",
            (_, "right", _) => "ok",
            ("P", "none", "upsert") | ("MP", "none", _) => "conflict",
            ("P" | "C" | "N", "none", "update" | "delete") => "not found",
            _ => "ok",
        }
    };
    let mut wrong = Vec::new();
    for state in ["P", "C", "M", "MP", "N"] {
        let file = if state.starts_with('M') {
            MERGED
        } else {
            SUBMITTED
        };
        for (state, op, token) in cells(state) {
            if (state == "N" && token == "right") || (state != "C" && token == "commit") {
                continue;
            }
            let k = key(state, op, token);
            let expect = match token {
                "none" => None,
                "right" => Some(CommitRef::Pending(right[&k])),
                "absent" => Some(CommitRef::Absent),
                "commit" => Some(CommitRef::Commit(committed.clone())),
                "newer" => Some(CommitRef::Pending(
                    right.get(&k).map_or(1_000_000, |v| v + 1),
                )),
                // stale: older than what it names
                _ => Some(CommitRef::Pending(right.get(&k).map_or(1, |v| v - 1))),
            };
            let result = match op {
                "upsert" => {
                    sync.upsert_record(Some(file), SECTION, &k, named("main's"), expect, false)
                        .await
                }
                "update" => {
                    sync.update_record(Some(file), SECTION, &k, named("main's"), expect, false)
                        .await
                }
                _ => {
                    sync.delete_record(Some(file), SECTION, &k, expect, false)
                        .await
                }
            };
            let got = match &result {
                Ok(_) => "ok",
                Err(Error::Conflict { .. }) => "conflict",
                Err(Error::NotFound { .. }) => "not found",
                Err(_) => "other",
            };
            if got != expected(state, op, token) {
                wrong.push(format!("{state} {op} {token}: {result:?}"));
            }
        }
    }
    assert!(wrong.is_empty(), "{}", wrong.join("\n"));
}
crud_test!(mains_writes_under_a_prefix_by_what_holds_the_record);
