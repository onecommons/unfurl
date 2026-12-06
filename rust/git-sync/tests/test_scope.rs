// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! A handle opened with pathspecs takes in only the files they match and
//! the ones its worktree already holds, and writes only the files they
//! match.

use std::path::Path;

use tempfile::TempDir;
use unfurl_git_sync::{
    git, DbConfig, Error, FormatRegistry, OpenOptions, RecordQuery, ScanOptions, SyncedRepo,
};

const SCOPED: &str = "cloudmap.yaml";
const OTHER: &str = "other/cloudmap.yaml";

fn cloudmap(repo_url: &str) -> Vec<u8> {
    format!(
        "apiVersion: unfurl/v1.0.0\nkind: CloudMap\nrepositories:\n  {repo_url}:\n    path: p\n"
    )
    .into_bytes()
}

/// A repository holding the scoped cloudmap, another cloudmap and a file
/// that doesn't parse, with a file-backed database so it can be reopened.
fn repo() -> (TempDir, String) {
    let tmp = tempfile::tempdir().expect("tempdir");
    git::init_with_files(
        tmp.path(),
        &[
            (SCOPED.to_string(), cloudmap("git://example.com/a.git")),
            (OTHER.to_string(), cloudmap("git://example.com/b.git")),
            ("broken.yaml".to_string(), b"key: [unclosed\n".to_vec()),
        ],
        "initial",
    )
    .expect("init repo");
    let db = format!("sqlite://{}?mode=rwc", tmp.path().join("sync.db").display());
    (tmp, db)
}

async fn open_matching(
    path: &Path,
    db: &str,
    pathspecs: &[&str],
) -> unfurl_git_sync::Result<SyncedRepo> {
    SyncedRepo::open_with(
        path,
        DbConfig::Sqlite { url: db.into() },
        FormatRegistry::with_builtins(),
        git::Trust::Full,
        OpenOptions::default().pathspecs(pathspecs.iter().copied()),
    )
    .await
}

async fn open_scoped(path: &Path, db: &str) -> unfurl_git_sync::Result<SyncedRepo> {
    open_matching(path, db, &[SCOPED]).await
}

async fn keys_in(sync: &SyncedRepo, file_path: &str) -> Vec<String> {
    let query = RecordQuery::default()
        .file_path(file_path)
        .path("/repositories");
    let records = sync.find_records(&query).await.expect("find");
    records.into_iter().map(|r| r.key).collect()
}

#[tokio::test]
async fn a_scoped_scan_reads_only_its_files() {
    let (tmp, db) = repo();
    let sync = open_scoped(tmp.path(), &db).await.expect("open");
    let outcome = sync
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert_eq!(outcome.files_seen, 1, "{outcome:?}");
    assert!(outcome.unparsed.is_empty(), "{outcome:?}");
    assert_eq!(keys_in(&sync, SCOPED).await, ["git://example.com/a.git"]);
    assert!(keys_in(&sync, OTHER).await.is_empty());
}

#[tokio::test]
async fn changes_outside_the_scope_are_not_taken_in() {
    let (tmp, db) = repo();
    let sync = open_scoped(tmp.path(), &db).await.expect("open");
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");

    // on disk, then committed: neither the draft nor the committed side
    // parses it
    std::fs::write(tmp.path().join(OTHER), cloudmap("git://example.com/c.git")).expect("write");
    let outcome = sync
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert_eq!(outcome.files_parsed, 0, "{outcome:?}");
    let repo = git::open_repo(tmp.path()).expect("open repo");
    git::commit_paths(&repo, &[OTHER.to_string()], "change other").expect("commit");
    let outcome = sync
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert_eq!(outcome.files_parsed, 0, "{outcome:?}");
    assert!(keys_in(&sync, OTHER).await.is_empty());
    assert_eq!(keys_in(&sync, SCOPED).await, ["git://example.com/a.git"]);
}

#[tokio::test]
async fn deleting_the_scoped_file_is_taken_in() {
    let (tmp, db) = repo();
    let sync = open_scoped(tmp.path(), &db).await.expect("open");
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    std::fs::remove_file(tmp.path().join(SCOPED)).expect("rm");
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert!(keys_in(&sync, SCOPED).await.is_empty());
}

/// A handle opened narrower than what the worktree holds scans the other
/// files too, so a rebuild from a rewritten HEAD keeps their records, but
/// still doesn't write them.
#[tokio::test]
async fn opening_scoped_over_other_files_keeps_them() {
    let (tmp, db) = repo();
    let unscoped = SyncedRepo::open(
        tmp.path(),
        DbConfig::Sqlite { url: db.clone() },
        FormatRegistry::with_builtins(),
    )
    .await
    .expect("open");
    unscoped
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert_eq!(keys_in(&unscoped, OTHER).await, ["git://example.com/b.git"]);
    drop(unscoped);

    // a HEAD the recorded commit doesn't lead to, so the scan rebuilds
    std::fs::write(tmp.path().join(SCOPED), cloudmap("git://example.com/c.git")).expect("write");
    for args in [
        &["add", SCOPED][..],
        &["commit", "-q", "--amend", "-m", "amended"],
    ] {
        let out = std::process::Command::new("git")
            .args(["-c", "user.name=t", "-c", "user.email=t@t"])
            .args(args)
            .current_dir(tmp.path())
            .output()
            .expect("git");
        assert!(out.status.success(), "git {args:?}: {out:?}");
    }

    let scoped = open_scoped(tmp.path(), &db).await.expect("open scoped");
    scoped
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert_eq!(keys_in(&scoped, SCOPED).await, ["git://example.com/c.git"]);
    assert_eq!(keys_in(&scoped, OTHER).await, ["git://example.com/b.git"]);
    let write = scoped
        .upsert_record(
            Some(OTHER),
            "/repositories",
            "git://example.com/d.git",
            serde_json::json!({"path": "q"}),
            None,
            false,
        )
        .await;
    assert!(
        matches!(&write, Err(Error::OutOfScope { file_path, .. }) if file_path == OTHER),
        "{:?}",
        write.err()
    );
}

/// A file another handle takes in after a scoped handle opened is in the
/// scoped handle's scope by its next scan, so a rebuild from a rewritten
/// HEAD keeps that file's records.
#[tokio::test]
async fn a_file_taken_in_after_opening_survives_a_rebuild() {
    let (tmp, db) = repo();
    let scoped = open_scoped(tmp.path(), &db).await.expect("open");
    scoped
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    let other = open_matching(tmp.path(), &db, &[OTHER])
        .await
        .expect("open other");
    other
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert_eq!(keys_in(&other, OTHER).await, ["git://example.com/b.git"]);

    let out = std::process::Command::new("git")
        .args(["-c", "user.name=t", "-c", "user.email=t@t"])
        .args(["commit", "-q", "--amend", "-m", "amended"])
        .current_dir(tmp.path())
        .output()
        .expect("git");
    assert!(out.status.success(), "{out:?}");
    // the rebuild
    scoped
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    other
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert_eq!(keys_in(&other, OTHER).await, ["git://example.com/b.git"]);
}

/// Two handles on one worktree, each scoped to its own file, save and
/// commit only their own: another's saved edits stay out of the commit, and
/// another's conflict doesn't fail the save.
#[tokio::test]
async fn a_scoped_handle_saves_and_commits_only_its_files() {
    let (tmp, db) = repo();
    let scoped = open_scoped(tmp.path(), &db).await.expect("open");
    let other = open_matching(tmp.path(), &db, &[OTHER])
        .await
        .expect("open other");
    for sync in [&scoped, &other] {
        sync.update_from_working_dir(ScanOptions::default())
            .await
            .expect("scan");
    }
    let upsert = |sync: &SyncedRepo, file: &'static str, key: &'static str| {
        let sync = sync.clone();
        async move {
            sync.upsert_record(
                Some(file),
                "/repositories",
                key,
                serde_json::json!({"path": "q"}),
                None,
                false,
            )
            .await
            .expect("upsert");
        }
    };
    upsert(&other, OTHER, "git://example.com/saved.git").await;
    other.save_changes().await.expect("save other");
    upsert(&scoped, SCOPED, "git://example.com/committed.git").await;
    let committed = scoped
        .commit_repository("scoped", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("a commit");
    let out = std::process::Command::new("git")
        .args(["show", "--name-only", "--format=", &committed.to_string()])
        .current_dir(tmp.path())
        .output()
        .expect("git");
    assert_eq!(String::from_utf8_lossy(&out.stdout).trim(), SCOPED);

    // a standing conflict in the other file: an unsaved create the file
    // adds by hand too
    upsert(&other, OTHER, "git://example.com/contested.git").await;
    let path = tmp.path().join(OTHER);
    let text = std::fs::read_to_string(&path).expect("read");
    std::fs::write(
        &path,
        text.replacen(
            "repositories:\n",
            "repositories:\n  git://example.com/contested.git:\n    path: by-hand\n",
            1,
        ),
    )
    .expect("write");
    let scanned = other
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert!(!scanned.conflicts.is_empty(), "{scanned:?}");
    upsert(&scoped, SCOPED, "git://example.com/after.git").await;
    let saved = scoped.save_changes().await.expect("save");
    assert!(
        saved.conflicts.is_empty() && saved.failed.is_empty(),
        "{saved:?}"
    );
}

#[tokio::test]
async fn writing_outside_the_scope_is_refused() {
    let (tmp, db) = repo();
    let sync = open_scoped(tmp.path(), &db).await.expect("open");
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    let record = serde_json::json!({"path": "q"});
    let outside = sync
        .upsert_record(
            Some(OTHER),
            "/repositories",
            "git://example.com/d.git",
            record.clone(),
            None,
            false,
        )
        .await;
    assert!(
        matches!(&outside, Err(Error::OutOfScope { file_path, .. }) if file_path == OTHER),
        "{:?}",
        outside.err()
    );
    sync.upsert_record(
        Some(SCOPED),
        "/repositories",
        "git://example.com/d.git",
        record,
        None,
        false,
    )
    .await
    .expect("write in scope");
    let mut keys = keys_in(&sync, SCOPED).await;
    keys.sort();
    assert_eq!(keys, ["git://example.com/a.git", "git://example.com/d.git"]);
}

#[tokio::test]
async fn another_handles_files_survive_a_scoped_scan() {
    let (tmp, db) = repo();
    let scoped = open_scoped(tmp.path(), &db).await.expect("open");
    scoped
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    // an unscoped handle on the same worktree takes in the other file
    let unscoped = SyncedRepo::open(
        tmp.path(),
        DbConfig::Sqlite { url: db.clone() },
        FormatRegistry::with_builtins(),
    )
    .await
    .expect("open");
    unscoped
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");

    // the scoped handle doesn't see it, so mustn't read it as deleted
    scoped
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert_eq!(keys_in(&unscoped, OTHER).await, ["git://example.com/b.git"]);
}

#[tokio::test]
async fn deletes_outside_the_scope_are_refused_before_any_lookup() {
    let (tmp, db) = repo();
    let scoped = open_scoped(tmp.path(), &db).await.expect("open");
    scoped
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    // another handle takes in the other file, so it exists to delete
    let unscoped = SyncedRepo::open(
        tmp.path(),
        DbConfig::Sqlite { url: db.clone() },
        FormatRegistry::with_builtins(),
    )
    .await
    .expect("open");
    unscoped
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");

    let file = scoped.delete_file(OTHER, None).await;
    assert!(
        matches!(&file, Err(Error::OutOfScope { .. })),
        "{:?}",
        file.err()
    );
    // no such record: still refused for its file, not reported missing
    let record = scoped
        .delete_record(
            Some(OTHER),
            "/repositories",
            "git://example.com/none.git",
            None,
            false,
        )
        .await;
    assert!(
        matches!(&record, Err(Error::OutOfScope { .. })),
        "{:?}",
        record.err()
    );
    assert_eq!(keys_in(&unscoped, OTHER).await, ["git://example.com/b.git"]);
}

#[tokio::test]
async fn a_removed_file_outside_the_scope_does_not_block_opening() {
    let (tmp, db) = repo();
    let unscoped = SyncedRepo::open(
        tmp.path(),
        DbConfig::Sqlite { url: db.clone() },
        FormatRegistry::with_builtins(),
    )
    .await
    .expect("open");
    unscoped
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    unscoped.delete_file(OTHER, None).await.expect("delete");
    drop(unscoped);
    open_scoped(tmp.path(), &db).await.expect("open scoped");
}

/// Each case opens its own database, so none holds another's files.
async fn files_seen(tmp: &TempDir, case: &str, pathspecs: &[&str]) -> usize {
    let db = format!(
        "sqlite://{}?mode=rwc",
        tmp.path().join(format!("{case}.db")).display()
    );
    let sync = open_matching(tmp.path(), &db, pathspecs)
        .await
        .expect("open");
    let outcome = sync
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert!(outcome.unparsed.is_empty(), "{case}: {outcome:?}");
    outcome.files_seen
}

#[tokio::test]
async fn pathspecs_match_as_git_matches_them() {
    let (tmp, _) = repo();
    assert_eq!(files_seen(&tmp, "dir", &["other/"]).await, 1);
    assert_eq!(files_seen(&tmp, "dot", &["./cloudmap.yaml"]).await, 1);
    // `*` crosses directories in a pathspec, as in `git ls-files`
    assert_eq!(
        files_seen(&tmp, "glob", &["*.yaml", ":!broken.yaml"]).await,
        2
    );
}

#[tokio::test]
async fn a_pathspec_that_cant_be_matched_is_refused() {
    let (tmp, db) = repo();
    for bad in [
        ":(attr:a)cloudmap.yaml",
        ":(nonsense)cloudmap.yaml",
        "../outside.yaml",
    ] {
        let opened = open_matching(tmp.path(), &db, &[bad]).await;
        assert!(
            matches!(&opened, Err(Error::InvalidPathspec { pathspec, .. }) if pathspec == bad),
            "{bad:?}: {:?}",
            opened.err()
        );
    }
}
