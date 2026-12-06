// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! A tracked file a save wrote edits into has the last word over them
//! until a commit takes them: a scan that finds the file holding another
//! value, or none, drops the edit, with no conflict.

use std::path::Path;
use std::sync::{Arc, Mutex};

use serde_json::json;
use tempfile::TempDir;
use tracing_subscriber::layer::SubscriberExt;
use unfurl_git_sync::{git, DbConfig, FormatRegistry, ScanOptions, SyncedRepo};

const FILE: &str = "cloudmap.yaml";
const REPOS: &str = "/repositories";
const A: &str = "git://e.com/a.git";
const B: &str = "git://e.com/b.git";
const C: &str = "git://e.com/c.git";

fn cloudmap(records: &[(&str, &str)]) -> String {
    let mut text = "apiVersion: unfurl/v1.0.0\nkind: CloudMap\nrepositories:\n".to_string();
    for (key, path) in records {
        text.push_str(&format!("  {key}:\n    path: {path}\n"));
    }
    text
}

fn committed() -> String {
    cloudmap(&[(A, "a"), (B, "b")])
}

/// A repository whose one commit holds [`committed`], scanned.
async fn repo() -> (TempDir, String, SyncedRepo) {
    let tmp = tempfile::tempdir().expect("tempdir");
    git::init_with_files(
        tmp.path(),
        &[(FILE.to_string(), committed().into_bytes())],
        "initial",
    )
    .expect("init repo");
    let db = format!("sqlite://{}?mode=rwc", tmp.path().join("sync.db").display());
    let sync = SyncedRepo::open(
        tmp.path(),
        DbConfig::Sqlite { url: db.clone() },
        FormatRegistry::with_builtins(),
    )
    .await
    .expect("open");
    scan(&sync).await;
    (tmp, db, sync)
}

async fn scan(sync: &SyncedRepo) -> unfurl_git_sync::SyncOutcome {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan")
}

async fn path_of(sync: &SyncedRepo, key: &str) -> Option<serde_json::Value> {
    sync.get_record(FILE, REPOS, key)
        .await
        .expect("get")
        .map(|r| r.json["path"].clone())
}

async fn set(sync: &SyncedRepo, key: &str, path: &str) {
    sync.upsert_record(Some(FILE), REPOS, key, json!({"path": path}), None, false)
        .await
        .expect("upsert");
}

async fn save(sync: &SyncedRepo) {
    let saved = sync.save_changes().await.expect("save");
    assert!(
        saved.failed.is_empty() && saved.conflicts.is_empty(),
        "{saved:?}"
    );
}

fn write(dir: &Path, text: &str) {
    std::fs::write(dir.join(FILE), text).expect("write");
}

async fn pending(sync: &SyncedRepo) -> Vec<String> {
    sync.list_changes(None, false)
        .await
        .expect("changes")
        .into_iter()
        .map(|r| r.key)
        .collect()
}

async fn written_version(db: &str) -> Option<i64> {
    let pool = sqlx::SqlitePool::connect(db).await.expect("connect");
    sqlx::query_scalar("SELECT written_version FROM file WHERE path = ?1")
        .bind(FILE)
        .fetch_one(&pool)
        .await
        .expect("file row")
}

/// The scan's warnings: each message, with its fields.
#[derive(Clone, Default)]
struct Warnings(Arc<Mutex<Vec<Warning>>>);

/// A warning's message, and its fields as name and value.
type Warning = (String, Vec<(String, String)>);

struct Fields(Vec<(String, String)>, String);

impl tracing::field::Visit for Fields {
    fn record_debug(&mut self, field: &tracing::field::Field, value: &dyn std::fmt::Debug) {
        let value = format!("{value:?}");
        match field.name() {
            "message" => self.1 = value,
            name => self.0.push((name.to_string(), value)),
        }
    }

    fn record_str(&mut self, field: &tracing::field::Field, value: &str) {
        self.0.push((field.name().to_string(), value.to_string()));
    }
}

impl<S: tracing::Subscriber> tracing_subscriber::Layer<S> for Warnings {
    fn on_event(&self, e: &tracing::Event<'_>, _: tracing_subscriber::layer::Context<'_, S>) {
        if *e.metadata().level() != tracing::Level::WARN {
            return;
        }
        let mut fields = Fields(Vec::new(), String::new());
        e.record(&mut fields);
        self.0.lock().expect("lock").push((fields.1, fields.0));
    }
}

impl Warnings {
    fn with(&self, message: &str) -> Vec<Vec<(String, String)>> {
        self.0
            .lock()
            .expect("lock")
            .iter()
            .filter(|(m, _)| m == message)
            .map(|(_, f)| f.clone())
            .collect()
    }
}

fn field<'a>(fields: &'a [(String, String)], name: &str) -> &'a str {
    fields
        .iter()
        .find(|(n, _)| n == name)
        .map(|(_, v)| v.as_str())
        .unwrap_or_else(|| panic!("no {name} in {fields:?}"))
}

const ONE: &str = "the file's value replaces a saved, uncommitted edit";
const SUMMARY: &str = "the file's values replace saved, uncommitted edits";

/// A revert to the committed bytes after a save drops what it wrote: a
/// create, an edit and a deletion, each reported once.
#[tokio::test(flavor = "current_thread")]
async fn a_revert_after_a_save_drops_its_edits() {
    let (tmp, _db, sync) = repo().await;
    set(&sync, A, "edited").await;
    set(&sync, C, "created").await;
    sync.delete_record(Some(FILE), REPOS, B, None, false)
        .await
        .expect("delete");
    save(&sync).await;
    write(tmp.path(), &committed());

    let warnings = Warnings::default();
    let _guard =
        tracing::subscriber::set_default(tracing_subscriber::registry().with(warnings.clone()));
    let outcome = scan(&sync).await;
    assert!(outcome.conflicts.is_empty(), "{:?}", outcome.conflicts);
    assert!(
        pending(&sync).await.is_empty(),
        "{:?}",
        pending(&sync).await
    );
    assert_eq!(path_of(&sync, A).await, Some(json!("a")));
    assert_eq!(path_of(&sync, B).await, Some(json!("b")));
    assert_eq!(path_of(&sync, C).await, None);
    assert!(sync.list_conflicts(None).await.expect("list").is_empty());

    let mut changes: Vec<(String, String)> = warnings
        .with(ONE)
        .iter()
        .map(|f| {
            assert_eq!(field(f, "file"), FILE);
            assert_eq!(field(f, "path"), REPOS);
            (
                field(f, "record").to_string(),
                field(f, "change").to_string(),
            )
        })
        .collect();
    changes.sort();
    assert_eq!(
        changes,
        [
            (A.to_string(), "changed".to_string()),
            (B.to_string(), "restored".to_string()),
            (C.to_string(), "removed".to_string()),
        ]
    );
    assert!(warnings.with(SUMMARY).is_empty());
}

/// A hand edit of a saved record replaces it, with no conflict row.
#[tokio::test]
async fn a_hand_edit_after_a_save_wins() {
    let (tmp, _db, sync) = repo().await;
    set(&sync, A, "saved").await;
    save(&sync).await;
    write(tmp.path(), &cloudmap(&[(A, "by-hand"), (B, "b")]));
    let outcome = scan(&sync).await;
    assert!(outcome.conflicts.is_empty(), "{:?}", outcome.conflicts);
    assert_eq!(path_of(&sync, A).await, Some(json!("by-hand")));
    assert!(sync.list_conflicts(None).await.expect("list").is_empty());
}

/// A record a save created and a hand edit deleted stays deleted.
#[tokio::test]
async fn a_hand_deleted_saved_record_stays_deleted() {
    let (tmp, _db, sync) = repo().await;
    set(&sync, C, "created").await;
    save(&sync).await;
    write(tmp.path(), &cloudmap(&[(A, "a"), (B, "b")]));
    let outcome = scan(&sync).await;
    assert!(outcome.conflicts.is_empty(), "{:?}", outcome.conflicts);
    assert_eq!(path_of(&sync, C).await, None);
    assert!(pending(&sync).await.is_empty());
}

/// An edit no save wrote keeps today's behaviour: it stands over an
/// unchanged file, and over a revert of one the save did write.
#[tokio::test]
async fn an_unsaved_edit_survives() {
    let (tmp, _db, sync) = repo().await;
    set(&sync, A, "saved").await;
    save(&sync).await;
    set(&sync, C, "unsaved").await;
    scan(&sync).await;
    assert_eq!(path_of(&sync, C).await, Some(json!("unsaved")));

    write(tmp.path(), &committed());
    let outcome = scan(&sync).await;
    assert!(outcome.conflicts.is_empty(), "{:?}", outcome.conflicts);
    assert_eq!(path_of(&sync, A).await, Some(json!("a")));
    assert_eq!(path_of(&sync, C).await, Some(json!("unsaved")));
    assert_eq!(pending(&sync).await, [C.to_string()]);
}

/// A saved edit that a later save, over a hand edit no scan took in, held
/// back as a conflict keeps the conflict that save reported.
#[tokio::test]
async fn a_conflict_a_later_save_found_stands() {
    let (tmp, _db, sync) = repo().await;
    set(&sync, A, "ours").await;
    save(&sync).await;
    write(tmp.path(), &cloudmap(&[(A, "theirs"), (B, "b")]));
    let saved = sync.save_changes().await.expect("save");
    assert_eq!(saved.conflicts.len(), 1, "{saved:?}");
    let outcome = scan(&sync).await;
    assert_eq!(outcome.conflicts.len(), 1, "{:?}", outcome.conflicts);
    assert_eq!(path_of(&sync, A).await, Some(json!("ours")));
}

/// A save that skips an edit leaves it, and every edit after it, unsaved,
/// though it writes a later one.
#[tokio::test]
async fn an_edit_a_save_skips_bounds_what_it_wrote() {
    let (tmp, _db, sync) = repo().await;
    sync.upsert_record(Some(FILE), "/", "rootless", json!({"x": 1}), None, false)
        .await
        .expect("upsert");
    set(&sync, C, "created").await;
    save(&sync).await;
    write(tmp.path(), &committed());
    scan(&sync).await;
    assert_eq!(path_of(&sync, C).await, Some(json!("created")));
    let rootless = sync.get_record(FILE, "/", "rootless").await.expect("get");
    assert!(rootless.is_some());
}

/// A commit clears the file's written version.
#[tokio::test]
async fn a_commit_clears_the_written_version() {
    let (_tmp, db, sync) = repo().await;
    set(&sync, A, "saved").await;
    save(&sync).await;
    assert!(written_version(&db).await.is_some());
    sync.commit_repository("commit", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("a commit");
    assert_eq!(written_version(&db).await, None);
}

/// Past ten records, a file's replaced edits are summed up.
#[tokio::test(flavor = "current_thread")]
async fn many_replaced_edits_are_summed_up() {
    let (tmp, _db, sync) = repo().await;
    let keys: Vec<String> = (0..12).map(|i| format!("git://e.com/n{i}.git")).collect();
    for key in &keys {
        set(&sync, key, "created").await;
    }
    set(&sync, A, "edited").await;
    save(&sync).await;
    write(tmp.path(), &committed());

    let warnings = Warnings::default();
    let _guard =
        tracing::subscriber::set_default(tracing_subscriber::registry().with(warnings.clone()));
    scan(&sync).await;
    assert!(pending(&sync).await.is_empty());
    assert_eq!(warnings.with(ONE).len(), 10);
    let summary = warnings.with(SUMMARY);
    assert_eq!(summary.len(), 1, "{summary:?}");
    assert_eq!(field(&summary[0], "file"), FILE);
    assert_eq!(field(&summary[0], "removed"), "12");
    assert_eq!(field(&summary[0], "changed"), "1");
    assert_eq!(field(&summary[0], "restored"), "0");
}
