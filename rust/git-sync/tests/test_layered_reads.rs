// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! A read across two branches of one family: a version one left unchanged
//! since the branch was made, which the other has changed since, is left
//! out, so a record one changed shows only its change, and one both
//! changed comes back once from each (docs/branch-segments.md §4.1), on
//! both backends.

mod common;

use common::{crud_test, DASHBOARD};
use tempfile::TempDir;
use unfurl_git_sync::{FormatRegistry, RecordQuery, ScanOptions, SyncedRepo, WorktreeFilter};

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

/// A branch of `sync`'s repository at a commit git-sync made, so it joins
/// `sync`'s family, opened on the same database and scanned. Its directory
/// is held by the returned `TempDir`.
async fn a_branch(sync: &SyncedRepo, tmp: &TempDir) -> (SyncedRepo, TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    sync.upsert_record(
        Some("cloudmap.yaml"),
        "/repositories",
        "git://example.com/base.git",
        serde_json::json!({"name": "base"}),
        None,
        false,
    )
    .await
    .expect("write");
    let base = sync
        .commit_repository("base", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("a commit");
    let dir = tempfile::tempdir().expect("tempdir");
    let path = dir.path().join("feature");
    let at = path.to_str().expect("utf8");
    git(
        tmp.path(),
        &[
            "worktree",
            "add",
            "-q",
            "-b",
            "feature",
            at,
            &base.to_string(),
        ],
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
    (branch, dir)
}

async fn name(sync: &SyncedRepo, value: &str) {
    sync.upsert_record(
        Some("cloudmap.yaml"),
        "/repositories",
        DASHBOARD,
        serde_json::json!({"name": value}),
        None,
        false,
    )
    .await
    .expect("write");
}

async fn delete(sync: &SyncedRepo) {
    sync.delete_record(
        Some("cloudmap.yaml"),
        "/repositories",
        DASHBOARD,
        None,
        false,
    )
    .await
    .expect("delete");
}

/// The dashboard's live rows in a read across both: `(worktree, name)`,
/// sorted.
async fn read_across(a: &SyncedRepo, b: &SyncedRepo) -> Vec<(i64, String)> {
    let query = RecordQuery::default()
        .worktrees(WorktreeFilter {
            ids: Some(vec![a.worktree_id(), b.worktree_id()]),
            ..Default::default()
        })
        .path("/repositories")
        .key(DASHBOARD);
    let mut rows: Vec<(i64, String)> = a
        .find_records(&query)
        .await
        .expect("find")
        .into_iter()
        .map(|r| match r.deleted {
            true => (r.worktree_id, "deleted".to_string()),
            false => (
                r.worktree_id,
                r.json["name"].as_str().unwrap_or("").to_string(),
            ),
        })
        .collect();
    rows.sort();
    rows
}

/// A record only the branch changed shows only the branch's row: main's,
/// which the branch's edit supersedes, isn't a copy of it.
async fn a_change_on_the_branch_alone_is_its_row(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    name(&branch, "feature").await;
    assert_eq!(
        read_across(sync, &branch).await,
        [(branch.worktree_id(), "feature".into())]
    );
}
crud_test!(a_change_on_the_branch_alone_is_its_row);

/// A record only main changed shows only main's row: the branch's, which
/// it inherited from before, is stale.
async fn a_change_on_main_alone_is_its_row(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    name(sync, "main").await;
    assert_eq!(
        read_across(sync, &branch).await,
        [(sync.worktree_id(), "main".into())]
    );
}
crud_test!(a_change_on_main_alone_is_its_row);

/// A record both changed comes back once from each.
async fn a_change_on_both_is_two_copies(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    name(sync, "main").await;
    name(&branch, "feature").await;
    assert_eq!(
        read_across(sync, &branch).await,
        [
            (sync.worktree_id(), "main".into()),
            (branch.worktree_id(), "feature".into())
        ]
    );
}
crud_test!(a_change_on_both_is_two_copies);

/// A record neither changed is the same row in each: nothing is dropped.
async fn an_unchanged_record_is_the_same_row_in_each(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    let rows = read_across(sync, &branch).await;
    assert_eq!(rows.len(), 2, "{rows:?}");
    assert!(rows.iter().all(|(_, n)| n == "dashboard"), "{rows:?}");
}
crud_test!(an_unchanged_record_is_the_same_row_in_each);

/// A page that ends inside a group `keys` found through an alias gets the
/// rest of the group, which carries the record's own key, not the alias.
async fn a_group_found_through_an_alias_comes_back_whole(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    for (repo, title) in [(sync, "main"), (&branch, "feature")] {
        repo.upsert_record(
            Some("cloudmap.yaml"),
            "/artifacts",
            "pkg:npm/lib",
            serde_json::json!({"metadata": {"title": title}, "versions": {"@1.0": {}}}),
            None,
            false,
        )
        .await
        .expect("write");
    }
    let mut query = RecordQuery::default()
        .keys(["pkg:npm/lib@1.0".to_string()])
        .alias(true)
        .whole_groups(true)
        .limit(1);
    query.worktrees = both(sync, &branch);
    let mut found: Vec<i64> = sync
        .find_records(&query)
        .await
        .expect("find")
        .into_iter()
        .map(|r| r.worktree_id)
        .collect();
    found.sort();
    let mut both_worktrees = vec![sync.worktree_id(), branch.worktree_id()];
    both_worktrees.sort();
    assert_eq!(found, both_worktrees);
}
crud_test!(a_group_found_through_an_alias_comes_back_whole);

/// A record main deleted and the branch left alone is absent, as from a
/// read of main: the branch's copy is stale.
async fn a_deletion_on_main_alone_is_absent(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    delete(sync).await;
    assert_eq!(read_across(sync, &branch).await, []);
}
crud_test!(a_deletion_on_main_alone_is_absent);

/// A record main deleted and the branch edited is the branch's edit: a
/// read without tombstones shows what's live.
async fn a_deletion_and_an_edit_is_the_edit(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    delete(sync).await;
    name(&branch, "feature").await;
    assert_eq!(
        read_across(sync, &branch).await,
        [(branch.worktree_id(), "feature".into())]
    );
}
crud_test!(a_deletion_and_an_edit_is_the_edit);

/// A record both deleted is gone.
async fn a_record_both_deleted_is_gone(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    delete(sync).await;
    delete(&branch).await;
    assert_eq!(read_across(sync, &branch).await, []);
}
crud_test!(a_record_both_deleted_is_gone);

/// Move the dashboard to `other.yaml` on `branch`'s checkout at `dir`,
/// committed in git and scanned: the same record, in another file.
async fn moved(branch: &SyncedRepo, dir: &std::path::Path) {
    let file = dir.join("cloudmap.yaml");
    let text = std::fs::read_to_string(&file).expect("read");
    let doc: serde_json::Value = serde_saphyr::from_str(&text).expect("yaml");
    let record = doc["repositories"][DASHBOARD].clone();
    let mut left = doc.clone();
    left["repositories"]
        .as_object_mut()
        .expect("map")
        .remove(DASHBOARD);
    std::fs::write(&file, serde_saphyr::to_string(&left).expect("yaml")).expect("write");
    let other = serde_json::json!({
        "apiVersion": doc["apiVersion"],
        "kind": doc["kind"],
        "repositories": { DASHBOARD: record },
    });
    std::fs::write(
        dir.join("other.yaml"),
        serde_saphyr::to_string(&other).expect("yaml"),
    )
    .expect("write");
    git(dir, &["add", "-A"]);
    git(dir, &["commit", "-q", "-m", "moved"]);
    branch
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
}

/// The dashboard's rows in a read of `ids`: `(worktree, file, deleted)`.
async fn read_of(sync: &SyncedRepo, ids: Vec<i64>) -> Vec<(i64, String, bool)> {
    let query = RecordQuery::default()
        .worktrees(WorktreeFilter {
            ids: Some(ids),
            ..Default::default()
        })
        .path("/repositories")
        .key(DASHBOARD);
    let mut rows: Vec<_> = sync
        .find_records(&query)
        .await
        .expect("find")
        .into_iter()
        .map(|r| (r.worktree_id, r.file_path, r.deleted))
        .collect();
    rows.sort();
    rows
}

/// A record a branch moved to another file is its live row there: the
/// tombstone it left isn't a deletion, alone or beside main.
async fn a_moved_record_is_its_new_row(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, dir) = a_branch(sync, tmp).await;
    moved(&branch, &dir.path().join("feature")).await;
    let b = branch.worktree_id();
    let moved_row = (b, "other.yaml".to_string(), false);
    assert_eq!(
        read_of(sync, vec![b]).await,
        std::slice::from_ref(&moved_row)
    );
    assert_eq!(
        read_of(sync, vec![sync.worktree_id(), b]).await,
        [moved_row]
    );
}
crud_test!(a_moved_record_is_its_new_row);

/// A facet across both counts what the read shows: the branch's change,
/// not main's row it supersedes.
async fn a_facet_counts_the_branchs_change_alone(sync: &SyncedRepo, tmp: &TempDir) {
    use unfurl_git_sync::{FacetPath, FacetSpec};
    let (branch, _dir) = a_branch(sync, tmp).await;
    name(&branch, "feature").await;
    let query = RecordQuery::default()
        .worktrees(WorktreeFilter {
            ids: Some(vec![sync.worktree_id(), branch.worktree_id()]),
            ..Default::default()
        })
        .path("/repositories")
        .key(DASHBOARD);
    let spec = FacetSpec {
        group: FacetPath::new(vec!["name".into()], false).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let rows = sync.facet_records(&query, &spec).await.expect("facet");
    let groups: Vec<(String, i64)> = rows.groups.iter().map(common::group_count).collect();
    assert_eq!((rows.total, groups), (1, vec![("feature".into(), 1)]));
}
crud_test!(a_facet_counts_the_branchs_change_alone);

/// A type the branch changed to extend nothing is no subtype in a read
/// across both: main's copy, unchanged since, is left out, so neither a
/// type filter with subtypes nor a rolled-up facet finds its records
/// under the type main's copy extends.
async fn a_type_the_branch_changed_is_its_change_alone(sync: &SyncedRepo, tmp: &TempDir) {
    use unfurl_git_sync::{FacetPath, FacetSpec};
    let write = async |on: &SyncedRepo, path: &str, key: &str, json: serde_json::Value| {
        on.upsert_record(Some("cloudmap.yaml"), path, key, json, None, false)
            .await
            .expect("write");
    };
    let a_type =
        |name: &str, extends: &[&str]| serde_json::json!({"name": name, "extends": extends});
    write(
        sync,
        "/types",
        "test.Top",
        a_type("test.Top", &["test.Top"]),
    )
    .await;
    let sub = a_type("test.Sub", &["test.Sub", "test.Top"]);
    write(sync, "/types", "test.Sub", sub).await;
    let typed = serde_json::json!({"type": {"test.Sub": {}}});
    write(sync, "/artifacts", "test-artifact", typed).await;
    let (branch, _dir) = a_branch(sync, tmp).await;
    write(
        &branch,
        "/types",
        "test.Sub",
        a_type("test.Sub", &["test.Sub"]),
    )
    .await;

    let worktrees = Some(WorktreeFilter {
        ids: Some(vec![sync.worktree_id(), branch.worktree_id()]),
        ..Default::default()
    });
    let under_top = {
        let mut query = RecordQuery::default()
            .type_names(vec!["test.Top"])
            .subtypes(true);
        query.worktrees = worktrees.clone();
        query
    };
    let found = sync.find_records(&under_top).await.expect("find");
    assert!(found.is_empty(), "{found:?}");

    let query = {
        let mut query = RecordQuery::default()
            .path("/artifacts")
            .key("test-artifact");
        query.worktrees = worktrees;
        query
    };
    let spec = FacetSpec {
        group: FacetPath::new(vec!["type".into()], true).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let rows = sync.facet_records(&query, &spec).await.expect("facet");
    let groups: Vec<(String, i64)> = rows.groups.iter().map(common::group_count).collect();
    assert_eq!(groups, [("test.Sub".to_string(), 1)]);
}
crud_test!(a_type_the_branch_changed_is_its_change_alone);

/// The same past 300 candidates, where a facet resolves every covered row
/// and takes its types from the rows the rule keeps: a type neither
/// changed rolls up, and one the branch changed rolls up as the branch's.
async fn a_type_the_branch_changed_rolls_up_alone_past_300(sync: &SyncedRepo, tmp: &TempDir) {
    use unfurl_git_sync::{FacetPath, FacetSpec};
    let write = async |on: &SyncedRepo, path: &str, key: &str, json: serde_json::Value| {
        on.upsert_record(Some("cloudmap.yaml"), path, key, json, None, false)
            .await
            .expect("write");
    };
    let a_type =
        |name: &str, extends: &[&str]| serde_json::json!({"name": name, "extends": extends});
    write(
        sync,
        "/types",
        "test.Top",
        a_type("test.Top", &["test.Top"]),
    )
    .await;
    for name in ["test.Sub", "test.Mid"] {
        write(sync, "/types", name, a_type(name, &[name, "test.Top"])).await;
        for i in 0..160 {
            let typed = serde_json::json!({"type": {name: {}}});
            write(sync, "/artifacts", &format!("{name}-{i}"), typed).await;
        }
    }
    let (branch, _dir) = a_branch(sync, tmp).await;
    write(
        &branch,
        "/types",
        "test.Sub",
        a_type("test.Sub", &["test.Sub"]),
    )
    .await;

    let query = {
        let mut query = RecordQuery::default().path("/artifacts");
        query.worktrees = both(sync, &branch);
        query
    };
    let spec = FacetSpec {
        group: FacetPath::new(vec!["type".into()], true).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let rows = sync.facet_records(&query, &spec).await.expect("facet");
    // the fixture's artifacts count under their own types
    let mut groups: Vec<(String, i64)> = rows
        .groups
        .iter()
        .map(common::group_count)
        .filter(|(g, _)| g.starts_with("test."))
        .collect();
    groups.sort();
    let expected = [("test.Mid", 160), ("test.Sub", 160), ("test.Top", 160)];
    assert_eq!(groups, expected.map(|(g, n)| (g.to_string(), n)));
}
crud_test!(a_type_the_branch_changed_rolls_up_alone_past_300);

/// Both worktrees, for a read across them.
fn both(a: &SyncedRepo, b: &SyncedRepo) -> Option<WorktreeFilter> {
    Some(WorktreeFilter {
        ids: Some(vec![a.worktree_id(), b.worktree_id()]),
        ..Default::default()
    })
}

/// A record a read across both follows to, which the branch changed, is
/// the branch's change alone: main's copy, unchanged since, is left out.
async fn a_followed_record_the_branch_changed_is_its_change_alone(
    sync: &SyncedRepo,
    tmp: &TempDir,
) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    let odoo = {
        let mut query = RecordQuery::default()
            .path("/repositories")
            .key("git://unfurl.cloud/onecommons/blueprints/odoo.git");
        query.worktrees = both(sync, &branch);
        query
    };
    let (_, followed) = sync
        .find_records_follow(&odoo, 10, Vec::new())
        .await
        .expect("follow");
    let target = followed.first().expect("a followed record").clone();
    let mut changed = target.json.clone();
    changed["note"] = "changed".into();
    let file = Some(target.file_path.as_str());
    branch
        .upsert_record(file, &target.path, &target.key, changed, None, false)
        .await
        .expect("write");
    let (_, followed) = sync
        .find_records_follow(&odoo, 10, Vec::new())
        .await
        .expect("follow");
    let rows: Vec<(i64, bool)> = followed
        .iter()
        .filter(|r| (&r.path, &r.key) == (&target.path, &target.key))
        .map(|r| (r.worktree_id, r.json.get("note").is_some()))
        .collect();
    assert_eq!(rows, [(branch.worktree_id(), true)]);
}
crud_test!(a_followed_record_the_branch_changed_is_its_change_alone);

/// A read naming one worktree is its own view: the records, and a facet's
/// total and groups, of a read naming none, a version its own edit hides
/// left out.
async fn a_read_of_one_worktree_is_its_own_view(sync: &SyncedRepo, tmp: &TempDir) {
    use unfurl_git_sync::{FacetPath, FacetSpec};
    let (_branch, _dir) = a_branch(sync, tmp).await;
    name(sync, "main").await;
    let own = RecordQuery::default().path("/repositories");
    let named = own.clone().worktrees(WorktreeFilter {
        ids: Some(vec![sync.worktree_id()]),
        ..Default::default()
    });
    let rows = async |query: &RecordQuery| -> Vec<(String, String, serde_json::Value)> {
        let found = sync.find_records(query).await.expect("find");
        found
            .into_iter()
            .map(|r| (r.file_path, r.key, r.json))
            .collect()
    };
    assert_eq!(rows(&named).await, rows(&own).await);
    let spec = FacetSpec {
        group: FacetPath::new(vec!["name".into()], false).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let facet = async |query: &RecordQuery| {
        let found = sync.facet_records(query, &spec).await.expect("facet");
        (found.total, found.groups)
    };
    let (total, groups) = facet(&own).await;
    assert_eq!(facet(&named).await, (total, groups.clone()));
    assert!(
        !groups
            .iter()
            .any(|row| row.group == Some("dashboard".into())),
        "{groups:?}"
    );
}
crud_test!(a_read_of_one_worktree_is_its_own_view);

/// A filter only main's stale copy matches finds nothing across both, and
/// a facet over it counts nothing.
async fn a_filter_on_the_stale_copy_finds_nothing(sync: &SyncedRepo, tmp: &TempDir) {
    use unfurl_git_sync::{FacetPath, FacetSpec, JsonQuery, QueryOp};
    let (branch, _dir) = a_branch(sync, tmp).await;
    name(&branch, "feature").await;
    let query = {
        let mut query = RecordQuery::default()
            .path("/repositories")
            .json_queries(vec![JsonQuery {
                tokens: vec!["name".into()],
                value: "dashboard".into(),
                op: QueryOp::Equals,
                types: None,
                record_key: false,
            }]);
        query.worktrees = both(sync, &branch);
        query
    };
    let found = sync.find_records(&query).await.expect("find");
    assert!(found.is_empty(), "{found:?}");
    let spec = FacetSpec {
        group: FacetPath::new(vec!["name".into()], false).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let facet = sync.facet_records(&query, &spec).await.expect("facet");
    assert_eq!((facet.total, facet.groups.len()), (0, 0));
}
crud_test!(a_filter_on_the_stale_copy_finds_nothing);

/// A record the branch moved to another file, unchanged, while main edited
/// it where it was, is main's edit alone, and a filter only the moved copy
/// matches finds nothing: the rule reads the rows at every place the
/// record has, not just those the filter matched.
async fn a_moved_copy_main_edited_is_left_out(sync: &SyncedRepo, tmp: &TempDir) {
    use unfurl_git_sync::{FacetPath, FacetSpec, JsonQuery, QueryOp};
    let (branch, dir) = a_branch(sync, tmp).await;
    moved(&branch, &dir.path().join("feature")).await;
    name(sync, "main").await;
    let (main, b) = (sync.worktree_id(), branch.worktree_id());
    assert_eq!(
        read_of(sync, vec![main, b]).await,
        [(main, "cloudmap.yaml".to_string(), false)]
    );
    let query = {
        let mut query = RecordQuery::default()
            .path("/repositories")
            .json_queries(vec![JsonQuery {
                tokens: vec!["name".into()],
                value: "dashboard".into(),
                op: QueryOp::Equals,
                types: None,
                record_key: false,
            }]);
        query.worktrees = both(sync, &branch);
        query
    };
    let found = sync.find_records(&query).await.expect("find");
    assert!(found.is_empty(), "{found:?}");
    let spec = FacetSpec {
        group: FacetPath::new(vec!["name".into()], false).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let facet = sync.facet_records(&query, &spec).await.expect("facet");
    assert_eq!((facet.total, facet.groups.len()), (0, 0));
}
crud_test!(a_moved_copy_main_edited_is_left_out);

/// The branch's save of the dashboard unchanged but for its keys' order is
/// no change: main's edit alone comes back.
async fn a_save_reordering_keys_is_no_change(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    let shown = branch
        .get_record("cloudmap.yaml", "/repositories", DASHBOARD)
        .await
        .expect("get")
        .expect("present");
    let fields = shown.json.as_object().expect("an object");
    assert!(fields.len() > 1, "{fields:?}");
    let reordered: serde_json::Map<String, serde_json::Value> = fields
        .iter()
        .rev()
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    branch
        .upsert_record(
            Some("cloudmap.yaml"),
            "/repositories",
            DASHBOARD,
            reordered.into(),
            None,
            false,
        )
        .await
        .expect("save");
    name(sync, "main").await;
    assert_eq!(
        read_across(sync, &branch).await,
        [(sync.worktree_id(), "main".into())]
    );
}
crud_test!(a_save_reordering_keys_is_no_change);

/// A read across both with tombstones shows main's deletion, and not the
/// branch's copy, unchanged since.
async fn a_deletion_on_main_alone_is_its_tombstone(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    delete(sync).await;
    let query = {
        let mut query = RecordQuery::default()
            .path("/repositories")
            .key(DASHBOARD)
            .include_deleted(true);
        query.worktrees = both(sync, &branch);
        query
    };
    let found = sync.find_records(&query).await.expect("find");
    let rows: Vec<(i64, bool)> = found.iter().map(|r| (r.worktree_id, r.deleted)).collect();
    assert_eq!(rows, [(sync.worktree_id(), true)]);
}
crud_test!(a_deletion_on_main_alone_is_its_tombstone);

/// A read across both with conflicts shows main's edit and the file's side
/// it conflicts with, and not the branch's copy, unchanged since.
async fn a_conflict_on_main_comes_back_with_its_edit(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    common::stand_up_conflict(sync, tmp).await;
    let query = {
        let mut query = RecordQuery::default()
            .path("/repositories")
            .key(DASHBOARD)
            .include_conflicts(true);
        query.worktrees = both(sync, &branch);
        query
    };
    let found = sync.find_records(&query).await.expect("find");
    let mut rows: Vec<(i64, String, bool)> = found
        .iter()
        .map(|r| {
            let name = r.json["name"].as_str().unwrap_or("").to_string();
            (r.worktree_id, name, r.conflict.is_some())
        })
        .collect();
    rows.sort();
    let main = sync.worktree_id();
    assert_eq!(
        rows,
        [(main, "ours".into(), false), (main, "theirs".into(), true)]
    );
}
crud_test!(a_conflict_on_main_comes_back_with_its_edit);

/// A read across both of more places than the rule reads one by one, each
/// side having changed some records: a record one side changed is that
/// change alone, in a find and a facet, and every other comes back from
/// both.
async fn a_read_of_many_places_is_resolved_whole(sync: &SyncedRepo, tmp: &TempDir) {
    use unfurl_git_sync::{FacetPath, FacetSpec};
    let key = |i: usize| format!("git://example.com/r{i:03}.git");
    let write = async |on: &SyncedRepo, i: usize, name: &str| {
        let json = serde_json::json!({"name": name});
        on.upsert_record(
            Some("cloudmap.yaml"),
            "/repositories",
            &key(i),
            json,
            None,
            false,
        )
        .await
        .expect("write");
    };
    for i in 0..320 {
        write(sync, i, &key(i)).await;
    }
    let (branch, _dir) = a_branch(sync, tmp).await;
    for i in 0..10 {
        write(&branch, i, "branch").await;
        write(sync, i + 10, "main").await;
    }
    let (main, b) = (sync.worktree_id(), branch.worktree_id());
    let query = {
        let mut query = RecordQuery::default().path("/repositories");
        query.worktrees = both(sync, &branch);
        query
    };
    let found = sync.find_records(&query).await.expect("find");
    let rows: std::collections::BTreeSet<(i64, String, String)> = found
        .into_iter()
        .filter(|r| r.key.starts_with("git://example.com/r"))
        .map(|r| {
            (
                r.worktree_id,
                r.key,
                r.json["name"].as_str().unwrap_or("").into(),
            )
        })
        .collect();
    let want: std::collections::BTreeSet<(i64, String, String)> = (0..320)
        .flat_map(|i| match i {
            0..10 => vec![(b, key(i), "branch".to_string())],
            10..20 => vec![(main, key(i), "main".to_string())],
            _ => vec![(main, key(i), key(i)), (b, key(i), key(i))],
        })
        .collect();
    assert_eq!(rows, want);

    let spec = FacetSpec {
        group: FacetPath::new(vec!["name".into()], false).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let facet = sync.facet_records(&query, &spec).await.expect("facet");
    let groups: std::collections::BTreeMap<String, i64> =
        facet.groups.iter().map(common::group_count).collect();
    assert_eq!(
        (groups.get("branch"), groups.get("main")),
        (Some(&10), Some(&10))
    );
    assert!(
        !groups.contains_key(&key(0)) && !groups.contains_key(&key(10)),
        "{groups:?}"
    );
}
crud_test!(a_read_of_many_places_is_resolved_whole);

/// A branch of `sync`'s repository at its HEAD as it is, with nothing
/// committed first, opened on the same database and scanned: it joins
/// `sync`'s family if git-sync made that commit.
async fn a_branch_at_head(sync: &SyncedRepo, tmp: &TempDir) -> (SyncedRepo, TempDir) {
    let head = git(tmp.path(), &["rev-parse", "HEAD"]);
    let dir = tempfile::tempdir().expect("tempdir");
    let path = dir.path().join("feature");
    let at = path.to_str().expect("utf8");
    git(
        tmp.path(),
        &["worktree", "add", "-q", "-b", "feature", at, &head],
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
    (branch, dir)
}

/// Main saves a record unchanged, the branch is made, main commits, which
/// changes nothing, then the branch edits the record: main's copy is the
/// row the edit hides, so it isn't returned beside the edit.
async fn a_no_op_commit_leaves_main_on_the_shared_row(sync: &SyncedRepo, tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    // a commit git-sync made, so the branch joins main's family
    sync.upsert_record(
        Some("cloudmap.yaml"),
        "/repositories",
        "git://example.com/base.git",
        serde_json::json!({"name": "base"}),
        None,
        false,
    )
    .await
    .expect("write");
    sync.commit_repository("base", Default::default())
        .await
        .expect("commit");
    let shown = sync
        .find_records(&RecordQuery::default().path("/repositories").key(DASHBOARD))
        .await
        .expect("find");
    sync.upsert_record(
        Some("cloudmap.yaml"),
        "/repositories",
        DASHBOARD,
        shown[0].json.clone(),
        None,
        false,
    )
    .await
    .expect("save unchanged");
    let (branch, _dir) = a_branch_at_head(sync, tmp).await;
    let committed = sync
        .commit_repository("no-op", Default::default())
        .await
        .expect("commit");
    assert_eq!(committed.commit, None, "nothing changed");
    name(&branch, "edited").await;
    assert_eq!(
        read_across(sync, &branch).await,
        [(branch.worktree_id(), "edited".into())]
    );
}
crud_test!(a_no_op_commit_leaves_main_on_the_shared_row);

/// A client's token from saving a record unchanged still passes after a
/// commit that changes nothing drops that save: the record's version is
/// then the older committed one.
async fn a_no_op_commit_keeps_a_saves_token(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    let shown = sync
        .find_records(&RecordQuery::default().path("/repositories").key(DASHBOARD))
        .await
        .expect("find");
    let saved = sync
        .upsert_record(
            Some("cloudmap.yaml"),
            "/repositories",
            DASHBOARD,
            shown[0].json.clone(),
            None,
            false,
        )
        .await
        .expect("save unchanged");
    let committed = sync
        .commit_repository("no-op", Default::default())
        .await
        .expect("commit");
    assert_eq!(committed.commit, None, "nothing changed");
    sync.upsert_record(
        Some("cloudmap.yaml"),
        "/repositories",
        DASHBOARD,
        serde_json::json!({"name": "edited"}),
        Some(unfurl_git_sync::CommitRef::Pending(saved.version)),
        false,
    )
    .await
    .expect("the save's token still passes");
}
crud_test!(a_no_op_commit_keeps_a_saves_token);

/// The branch edits a record and main saves it unchanged: main's save is a
/// copy of what the branch's edit was made over, so it's hidden too.
async fn mains_unchanged_save_under_a_branchs_edit_is_hidden(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    name(&branch, "feature").await;
    let shown = sync
        .find_records(&RecordQuery::default().path("/repositories").key(DASHBOARD))
        .await
        .expect("find");
    sync.upsert_record(
        Some("cloudmap.yaml"),
        "/repositories",
        DASHBOARD,
        shown[0].json.clone(),
        None,
        false,
    )
    .await
    .expect("save unchanged");
    assert_eq!(
        read_across(sync, &branch).await,
        [(branch.worktree_id(), "feature".into())]
    );
}
crud_test!(mains_unchanged_save_under_a_branchs_edit_is_hidden);

/// The branch edits a record, main changes it and commits, then a revert
/// made outside the database brings main's earlier value back: that value
/// is what the branch's edit was made over, so it's hidden.
async fn a_value_main_brings_back_under_a_branchs_edit_is_hidden(sync: &SyncedRepo, tmp: &TempDir) {
    let (branch, _dir) = a_branch(sync, tmp).await;
    name(&branch, "feature").await;
    name(sync, "changed").await;
    sync.commit_repository("change", Default::default())
        .await
        .expect("commit");
    git(tmp.path(), &["revert", "--no-edit", "HEAD"]);
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    assert_eq!(
        read_across(sync, &branch).await,
        [(branch.worktree_id(), "feature".into())]
    );
}
crud_test!(a_value_main_brings_back_under_a_branchs_edit_is_hidden);

/// A read across two repositories, which share no merge base, is each
/// one's own view: the records both hold at the same places come back
/// from each, and a facet counts each place once.
async fn separate_repositories_are_each_their_own_view(sync: &SyncedRepo, _tmp: &TempDir) {
    use unfurl_git_sync::{FacetPath, FacetSpec};
    let dir = tempfile::tempdir().expect("tempdir");
    common::init_repo_with_fixture(dir.path()).await;
    let other = SyncedRepo::open_on(
        dir.path(),
        sync.db().clone(),
        FormatRegistry::with_builtins(),
        unfurl_git_sync::git::Trust::Full,
        unfurl_git_sync::OpenOptions::default(),
    )
    .await
    .expect("open");
    for repo in [sync, &other] {
        repo.update_from_working_dir(ScanOptions::default())
            .await
            .expect("scan");
    }
    let own = RecordQuery::default().path("/repositories");
    let both = own.clone().worktrees(WorktreeFilter {
        ids: Some(vec![sync.worktree_id(), other.worktree_id()]),
        ..Default::default()
    });
    let keys = |records: Vec<unfurl_git_sync::Record>| -> Vec<(i64, String)> {
        let mut out: Vec<(i64, String)> = records
            .into_iter()
            .map(|r| (r.worktree_id, r.key))
            .collect();
        out.sort();
        out
    };
    let mut expected = keys(sync.find_records(&own).await.expect("find"));
    expected.extend(keys(other.find_records(&own).await.expect("find")));
    expected.sort();
    assert!(!expected.is_empty(), "the fixture has repositories");
    assert_eq!(
        keys(sync.find_records(&both).await.expect("find")),
        expected
    );

    let spec = FacetSpec {
        group: FacetPath::new(vec!["name".into()], false).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let one = sync.facet_records(&own, &spec).await.expect("facet");
    let across = sync.facet_records(&both, &spec).await.expect("facet");
    assert_eq!((across.total, across.groups), (one.total, one.groups));

    // and rolled up by type, which reads the types the rule keeps
    let records = [
        ("/types", "Base", serde_json::json!({"extends": ["Base"]})),
        (
            "/types",
            "Derived",
            serde_json::json!({"extends": ["Derived", "Base"]}),
        ),
        (
            "/artifacts",
            "a1",
            serde_json::json!({"type": {"Derived": {}}}),
        ),
        (
            "/artifacts",
            "a2",
            serde_json::json!({"type": {"Base": {}}}),
        ),
    ];
    for repo in [sync, &other] {
        for (path, key, json) in &records {
            repo.upsert_record(Some("cloudmap.yaml"), path, key, json.clone(), None, false)
                .await
                .expect("write");
        }
    }
    let typed = |q: &RecordQuery| q.clone().path("/artifacts");
    let spec = FacetSpec {
        group: FacetPath::new(vec!["type".into()], true).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let one = sync
        .facet_records(&typed(&own), &spec)
        .await
        .expect("facet");
    let across = sync
        .facet_records(&typed(&both), &spec)
        .await
        .expect("facet");
    let base = serde_json::json!("Base");
    assert!(
        one.groups
            .iter()
            .any(|row| row.group.as_ref() == Some(&base) && row.count == 2),
        "Derived rolls up to Base: {:?}",
        one.groups
    );
    assert_eq!((across.total, across.groups), (one.total, one.groups));
}
crud_test!(separate_repositories_are_each_their_own_view);
