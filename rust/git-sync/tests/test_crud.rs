// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Focused tests for the CRUD APIs and the optimistic-concurrency check.
//!
//! Each scenario is implemented once as `run_<name>` and then exercised
//! against both backends:
//! - an in-memory SQLite fixture (always),
//! - a Postgres fixture when `UNFURL_TEST_PG_URL` is set and the
//!   `postgres` cargo feature is enabled.

mod common;

#[cfg(feature = "postgres")]
use common::pg_fixture;
use common::{
    crud_test, file_backed_fixture, git, head_commit_body, open_at, text_test, upsert_op, DASHBOARD,
};
use tempfile::TempDir;
#[cfg(feature = "postgres")]
use unfurl_git_sync::DbConfig;
use unfurl_git_sync::{
    BatchOp, CommitRef, Error, JsonQuery, RecordQuery, ScanOptions, SyncedRepo, TxnMeta,
    WorktreeFilter,
};

// ---------------------------------------------------------------------------
// Test bodies
// ---------------------------------------------------------------------------

async fn create_update_delete_round_trip(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    // create_record fails on existing path.
    let dup = sync
        .create_record(
            Some("cloudmap.yaml"),
            "/repositories",
            "git://unfurl.cloud/onecommons/std.git",
            serde_json::json!({}),
            None,
            false,
        )
        .await;
    assert!(
        matches!(dup, Err(Error::AlreadyExists { .. })),
        "expected AlreadyExists, got {dup:?}"
    );

    // create on a fresh path.
    let id = sync
        .create_record(
            Some("cloudmap.yaml"),
            "/repositories",
            "new",
            serde_json::json!({"name":"new"}),
            None,
            false,
        )
        .await
        .expect("create");
    assert!(id.id > 0);

    let r = sync
        .get_record("cloudmap.yaml", "/repositories", "new")
        .await
        .expect("get")
        .expect("found");
    assert_eq!(r.json["name"], "new");

    // update_record on a missing path returns NotFound.
    let missing = sync
        .update_record(
            Some("cloudmap.yaml"),
            "/repositories",
            "missing",
            serde_json::json!({}),
            None,
            false,
        )
        .await;
    assert!(
        matches!(missing, Err(Error::NotFound { .. })),
        "expected NotFound, got {missing:?}"
    );

    sync.delete_record(Some("cloudmap.yaml"), "/repositories", "new", None, false)
        .await
        .expect("delete");
    assert!(sync
        .get_record("cloudmap.yaml", "/repositories", "new")
        .await
        .expect("get")
        .is_none());

    // delete_record on a missing path returns NotFound.
    let dne = sync
        .delete_record(Some("cloudmap.yaml"), "/repositories", "new", None, false)
        .await;
    assert!(matches!(dne, Err(Error::NotFound { .. })));
}

async fn save_changes_round_trips_to_disk(sync: &SyncedRepo, tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    let path = "/repositories";

    // 1) Update one record.
    let updated_key = "git://unfurl.cloud/onecommons/std.git";
    let updated_id = sync
        .update_record(
            Some("cloudmap.yaml"),
            path,
            updated_key,
            serde_json::json!({"name": "renamed"}),
            None,
            false,
        )
        .await
        .expect("update");

    // 2) Delete an existing record.
    let deleted_key = "git://unfurl.cloud/feb20a/dashboard.git";
    sync.delete_record(Some("cloudmap.yaml"), path, deleted_key, None, false)
        .await
        .expect("delete");

    // 3) Add a brand-new record.
    let added_key = "git://example.com/added.git";
    sync.create_record(
        Some("cloudmap.yaml"),
        path,
        added_key,
        serde_json::json!({
            "name": "added",
            "path": "example/added",
        }),
        None,
        false,
    )
    .await
    .expect("create");

    // save_changes rewrites the YAML file on disk.
    let written = sync.save_changes().await.expect("save_changes").written;
    assert_eq!(written.len(), 1);

    // Compare the on-disk YAML against the fixture.
    let actual = std::fs::read_to_string(tmp.path().join("cloudmap.yaml")).expect("read");
    let expected_path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests/fixtures/expected_cloudmap_after_save.yaml");
    if std::env::var("UPDATE_FIXTURES").is_ok() {
        std::fs::write(&expected_path, &actual).expect("write fixture");
    }
    let expected = std::fs::read_to_string(&expected_path).expect("read fixture");
    assert_eq!(
        actual,
        expected,
        "on-disk YAML did not match fixture {}",
        expected_path.display()
    );

    // commit_repository → records, file row, and worktree row should
    // all advance to the new HEAD oid.
    let oid = sync
        .commit_repository("save_changes round-trip", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("commit returned");

    // Sanity: HEAD really does point at the new oid in the gix repo.
    let wd = sync.get_working_dir().await.expect("get_working_dir");
    assert_eq!(
        wd.head_commit,
        Some(oid),
        "HEAD oid does not match commit_repository return"
    );

    let updated = sync
        .get_record_by_id(updated_id.id)
        .await
        .expect("get")
        .expect("present");
    assert_eq!(updated.commit_id, Some(oid), "modified record commit_id");
    let added = sync
        .get_record("cloudmap.yaml", path, added_key)
        .await
        .expect("get")
        .expect("present");
    assert_eq!(added.commit_id, Some(oid), "new record commit_id");

    let file = sync
        .get_file("cloudmap.yaml")
        .await
        .expect("get_file")
        .expect("present");
    assert_eq!(file.commit_id, Some(oid), "file commit_id");

    let worktree = sync.get_worktree().await.expect("get_worktree");
    assert_eq!(worktree.commit_id, Some(oid), "worktree commit_id");
}

/// Top-level keys of a JSON object, in order.
fn field_order(value: &serde_json::Value) -> Vec<&str> {
    value
        .as_object()
        .expect("object")
        .keys()
        .map(String::as_str)
        .collect()
}

/// The field order *inside* a record is authored content, like the
/// order of the records themselves: a client that rewrites one field
/// must not reshuffle the rest of the block, or every edit lands in git
/// as a whole-record diff.
///
/// The file is where that order lives, not the database — a record read
/// back out carries the writing client's order on SQLite and JSONB's
/// normalised order (by key length, then bytewise) on Postgres. So the
/// order is asserted on disk, after the write, which is what git sees;
/// `get_record` is only checked for content. Running under `crud_test!`
/// is the point: the two backends disagree about what comes out of the
/// database, and must still agree about what lands in the file.
async fn record_field_order_survives_the_db(sync: &SyncedRepo, tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    let path = "/repositories";
    let key = "git://unfurl.cloud/onecommons/blueprints/odoo.git";
    // As authored in the fixture. Postgres's JSONB ordering would give
    // name, path, tags, branches, contains, metadata, protocols,
    // project_url, default_branch — nothing like it, so this record
    // discriminates the two backends.
    let authored = [
        "path",
        "name",
        "protocols",
        "project_url",
        "metadata",
        "default_branch",
        "branches",
        "tags",
        "contains",
    ];

    // 1) The record round-trips through the database intact. Its key
    //    order at this point is the backend's, not the file's --
    //    `serde_json::Value` compares objects by content, not order.
    let mut rec = sync
        .get_record("cloudmap.yaml", path, key)
        .await
        .expect("get")
        .expect("present");
    let on_disk: serde_json::Value =
        serde_saphyr::from_str(&std::fs::read_to_string(tmp.path().join("cloudmap.yaml")).unwrap())
            .expect("parse fixture");
    assert_eq!(rec.json, on_disk["repositories"][key], "get_record content");

    // 2) The read-modify-write an editing client actually performs:
    //    change one field, put the whole record back, save.
    rec.json["name"] = serde_json::json!("Odoo ERP");
    sync.update_record(
        Some("cloudmap.yaml"),
        path,
        key,
        rec.json.clone(),
        None,
        false,
    )
    .await
    .expect("update");
    let written = sync.save_changes().await.expect("save_changes").written;
    assert_eq!(written.len(), 1);

    let text = std::fs::read_to_string(tmp.path().join("cloudmap.yaml")).expect("read");
    let saved: serde_json::Value = serde_saphyr::from_str(&text).expect("parse saved yaml");
    let saved_rec = &saved["repositories"][key];
    assert_eq!(saved_rec["name"], "Odoo ERP", "the edit was applied");
    assert_eq!(
        field_order(saved_rec),
        authored,
        "on-disk after save_changes"
    );
}

/// A record the file doesn't already have has no order to preserve, so
/// it gets the format's canonical one — the same order Python's
/// `CloudMapDB.save()` writes, both being derived from the schema.
/// Without it a new record would land in whatever order the database
/// returned, which differs per backend and matches neither tool.
async fn new_record_gets_the_canonical_field_order(sync: &SyncedRepo, tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    // Sent in an order that is neither the schema's nor either
    // backend's, so this can't pass by accident: JSONB would sort these
    // to name, path, branches, protocols, default_branch.
    sync.create_record(
        Some("cloudmap.yaml"),
        "/repositories",
        "git://example.com/new.git",
        serde_json::json!({
            "branches": {"main": "abc123"},
            "default_branch": "main",
            "not_in_the_schema": true,
            "protocols": ["https"],
            "name": "new",
            "path": "example/new",
        }),
        None,
        false,
    )
    .await
    .expect("create");
    sync.save_changes().await.expect("save_changes");

    let text = std::fs::read_to_string(tmp.path().join("cloudmap.yaml")).expect("read");
    let saved: serde_json::Value = serde_saphyr::from_str(&text).expect("parse saved yaml");
    assert_eq!(
        field_order(&saved["repositories"]["git://example.com/new.git"]),
        [
            "path",
            "name",
            "protocols",
            "default_branch",
            "branches",
            // Fields the schema doesn't declare keep their arrival
            // order, after the ones it does.
            "not_in_the_schema",
        ],
    );
}

async fn commit_conflict_is_detected(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let oid_a = sync
        .get_working_dir()
        .await
        .expect("get_working_dir")
        .head_commit
        .expect("repo has a commit");

    let path = "/repositories";
    let key = "git://unfurl.cloud/onecommons/std.git";

    // Edit + commit so the record's commit_id becomes oid_b ≠ oid_a.
    sync.update_record(
        Some("cloudmap.yaml"),
        path,
        key,
        serde_json::json!({"name":"v2"}),
        None,
        false,
    )
    .await
    .expect("update v2");
    let oid_b = sync
        .commit_repository("v2", Default::default())
        .await
        .expect("commit v2")
        .commit
        .expect("commit returned");
    assert_ne!(oid_a, oid_b);

    // A caller still holding oid_a tries to update → Conflict.
    let res = sync
        .update_record(
            Some("cloudmap.yaml"),
            path,
            key,
            serde_json::json!({"name":"v3"}),
            Some(CommitRef::Commit(oid_a.to_string())),
            false,
        )
        .await;
    assert!(
        matches!(res, Err(Error::Conflict { .. })),
        "expected Conflict, got {res:?}"
    );

    // Pending check with a stale version → Conflict. (Pending(v) tokens
    // are valid only when the row's `version` column matches; version=0
    // is below the smallest bumped version, so it's guaranteed stale.)
    let res = sync
        .update_record(
            Some("cloudmap.yaml"),
            path,
            key,
            serde_json::json!({"name":"v3"}),
            Some(CommitRef::Pending(0)),
            false,
        )
        .await;
    assert!(matches!(res, Err(Error::Conflict { .. })));

    // Correct token succeeds and clears commit_id back to NULL.
    let id = sync
        .update_record(
            Some("cloudmap.yaml"),
            path,
            key,
            serde_json::json!({"name":"v3"}),
            Some(CommitRef::Commit(oid_b.to_string())),
            false,
        )
        .await
        .expect("update with correct oid");
    let r = sync
        .get_record_by_id(id.id)
        .await
        .expect("get")
        .expect("present");
    assert!(r.commit_id.is_none(), "commit_id was {:?}", r.commit_id);

    // After save_changes + commit_repository the conflict token rolls forward.
    sync.save_changes().await.expect("save");
    let oid_c = sync
        .commit_repository("v3", Default::default())
        .await
        .expect("commit v3")
        .commit
        .expect("returned");
    let r = sync
        .get_record_by_id(id.id)
        .await
        .expect("get")
        .expect("present");
    assert_eq!(r.commit_id, Some(oid_c));
}

async fn conflict_rolls_back_alias_writes(sync: &SyncedRepo, _tmp: &TempDir) {
    // Regression: the conflict check + mutation + alias refresh must
    // happen in a single transaction. Before the fix, a Conflict
    // returned partway through left stale alias rows in the DB.
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    let target_path = "/repositories";
    let target_key = "git://unfurl.cloud/onecommons/std.git";
    let before = sync
        .get_record("cloudmap.yaml", target_path, target_key)
        .await
        .expect("get")
        .expect("present");

    // Try to update with a bogus expected_commit → Conflict. The
    // all-zeros sha1 won't match any real commit.
    let bogus = "0000000000000000000000000000000000000000".to_string();
    let res = sync
        .update_record(
            Some("cloudmap.yaml"),
            target_path,
            target_key,
            serde_json::json!({"name": "should-not-stick"}),
            Some(CommitRef::Commit(bogus)),
            false,
        )
        .await;
    assert!(
        matches!(res, Err(Error::Conflict { .. })),
        "expected Conflict, got {res:?}"
    );

    // The record's JSON must be unchanged (write was rolled back).
    let after = sync
        .get_record("cloudmap.yaml", target_path, target_key)
        .await
        .expect("get")
        .expect("present");
    assert_eq!(
        before.json, after.json,
        "record JSON was mutated despite Conflict"
    );
    assert_eq!(
        before.commit_id, after.commit_id,
        "commit_id was changed despite Conflict"
    );
}

async fn create_resurrects_tombstone(sync: &SyncedRepo, tmp: &TempDir) {
    // delete_record only marks `deleted = TRUE` (a tombstone). A
    // subsequent create_record at the same (path, key) must succeed —
    // resurrecting the row — rather than seeing the tombstone as an
    // existing record and returning AlreadyExists.
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    let path = "/repositories";
    let key = "git://unfurl.cloud/onecommons/std.git";

    // Tombstone the existing record.
    sync.delete_record(Some("cloudmap.yaml"), path, key, None, false)
        .await
        .expect("delete");
    assert!(
        sync.get_record("cloudmap.yaml", path, key)
            .await
            .expect("get")
            .is_none(),
        "tombstone should be hidden from get_record"
    );

    // Re-create the same key with brand-new content. Should succeed,
    // NOT return AlreadyExists.
    let id = sync
        .create_record(
            Some("cloudmap.yaml"),
            path,
            key,
            serde_json::json!({"name": "resurrected"}),
            None,
            false,
        )
        .await
        .expect("create resurrects tombstone");
    assert!(id.id > 0);

    // The resurrected row must be visible and live (deleted = false).
    let r = sync
        .get_record("cloudmap.yaml", path, key)
        .await
        .expect("get")
        .expect("present");
    assert_eq!(r.json["name"], "resurrected");
    assert!(!r.deleted, "resurrected row must not be a tombstone");
    assert!(r.commit_id.is_none(), "resurrected row should be pending");

    // Persist + commit; on-disk file should have the new value, not a
    // missing key (which is what we'd see if the tombstone hadn't been
    // cleared).
    let written = sync.save_changes().await.expect("save_changes").written;
    assert_eq!(written.len(), 1);
    let oid = sync
        .commit_repository("resurrect", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("returned");

    let on_disk = std::fs::read_to_string(tmp.path().join("cloudmap.yaml")).expect("read");
    let parsed: serde_json::Value = serde_saphyr::from_str(&on_disk).expect("yaml");
    let value = parsed
        .get("repositories")
        .and_then(|v| v.get(key))
        .expect("resurrected key present on disk");
    assert_eq!(
        value.get("name").and_then(|v| v.as_str()),
        Some("resurrected")
    );

    // After commit, the resurrected record carries the new oid and
    // there are no leftover tombstones for this worktree.
    let after = sync
        .get_record_by_id(id.id)
        .await
        .expect("get")
        .expect("present");
    assert_eq!(after.commit_id, Some(oid));
    assert!(!after.deleted);
}

async fn create_with_pending_token_on_committed_file_is_conflict(
    sync: &SyncedRepo,
    _tmp: &TempDir,
) {
    // create_record's expected_commit checks the file's commit when the
    // record row is absent. A `Pending(v)` token requires the row to
    // exist *and* its version to match — neither holds here, so any
    // value yields Conflict.
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let res = sync
        .create_record(
            Some("cloudmap.yaml"),
            "/repositories",
            "brand-new",
            serde_json::json!({"name":"x"}),
            Some(CommitRef::Pending(0)),
            false,
        )
        .await;
    assert!(
        matches!(res, Err(Error::Conflict { .. })),
        "expected Conflict, got {res:?}"
    );
}

async fn find_records_type_filter(sync: &SyncedRepo, _tmp: &TempDir) {
    // `type_names` matches records whose `type` typeRef object
    // declares one of the given names as a key.
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    let pipelines = sync
        .find_records(
            &RecordQuery::default().type_names(vec!["cloudmap.artifacts.ci.GitLabPipeline"]),
        )
        .await
        .expect("type filter");
    assert_eq!(
        pipelines.len(),
        4,
        "fixture has four .gitlab-ci.yml artifacts: {:?}",
        pipelines.iter().map(|r| &r.key).collect::<Vec<_>>()
    );
    assert!(pipelines
        .iter()
        .all(|r| r.path == "/artifacts" && r.key.ends_with(".gitlab-ci.yml")));

    // Multiple names OR together and compose with the `path` filter.
    let multi = sync
        .find_records(&RecordQuery::default().path("/services").type_names(vec![
            "Odoo@unfurl.cloud/onecommons/blueprints/odoo",
            "no.such.Type",
        ]))
        .await
        .expect("multi type filter");
    assert_eq!(multi.len(), 1);
    assert_eq!(multi[0].key, "https://example.com/oodo");

    // Unknown name matches nothing.
    let none = sync
        .find_records(&RecordQuery::default().type_names(vec!["no.such.Type"]))
        .await
        .expect("unknown type");
    assert!(none.is_empty());

    // An empty name list is treated as "no filter", not "match none".
    let all = sync
        .find_records(&RecordQuery::default().type_names(Vec::<String>::new()))
        .await
        .expect("empty type list");
    let unfiltered = sync
        .find_records(&RecordQuery::default())
        .await
        .expect("unfiltered");
    assert_eq!(all.len(), unfiltered.len());

    // With `subtypes`, a name also matches every type whose `extends`
    // list reaches it, transitively: through direct-parents-only lists,
    // past a type listing itself, and around a cycle. An `extends` that
    // isn't a list is ignored.
    for (key, extends) in [
        ("test.Base", serde_json::json!(["test.Base"])),
        ("test.Mid", serde_json::json!(["test.Mid", "test.Base"])),
        ("test.Leaf", serde_json::json!(["test.Mid"])),
        (
            "test.CycleA",
            serde_json::json!(["test.CycleB", "test.Leaf"]),
        ),
        ("test.CycleB", serde_json::json!(["test.CycleA"])),
        ("test.NotAList", serde_json::json!("test.Base")),
    ] {
        sync.upsert_record(
            Some("cloudmap.yaml"),
            "/types",
            key,
            serde_json::json!({"name": key, "extends": extends}),
            None,
            false,
        )
        .await
        .expect("upsert type record");
    }
    for (key, type_name) in [
        ("base", "test.Base"),
        ("leaf", "test.Leaf"),
        ("cycle", "test.CycleB"),
        ("stray", "test.NotAList"),
    ] {
        sync.create_record(
            Some("cloudmap.yaml"),
            "/subtypetest",
            key,
            serde_json::json!({"type": {type_name: {}}}),
            None,
            false,
        )
        .await
        .expect("create typed record");
    }
    let keys = |type_name: &'static str, subtypes: bool| async move {
        sync.find_records(
            &RecordQuery::default()
                .path("/subtypetest")
                .type_names([type_name])
                .subtypes(subtypes),
        )
        .await
        .expect("find")
        .into_iter()
        .map(|r| r.key)
        .collect::<Vec<_>>()
    };
    assert_eq!(keys("test.Base", false).await, ["base"]);
    assert_eq!(keys("test.Base", true).await, ["base", "cycle", "leaf"]);
    assert_eq!(keys("test.Mid", true).await, ["cycle", "leaf"]);
    assert_eq!(keys("test.CycleA", true).await, ["cycle"]);
    assert!(keys("no.such.Type", true).await.is_empty());

    // The expansion reads the section as it is now: deleting Leaf's type
    // record cuts Leaf and the cycle below it off from Base.
    sync.delete_record(Some("cloudmap.yaml"), "/types", "test.Leaf", None, false)
        .await
        .expect("delete type record");
    assert_eq!(keys("test.Base", true).await, ["base"]);
}

async fn find_records_alias_lookup(sync: &SyncedRepo, _tmp: &TempDir) {
    // The fixture's pkg:oci/odoo OCI artifact has a `versions` map
    // (`@sha256:…`, `?tag=latest`); CloudMapFormat::find_alias turns
    // each into an alias row at (record.path, joined_url). Looking up
    // those alias keys with `alias=true` should resolve to the parent
    // OCI artifact record.
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    let parent_path = "/artifacts";
    let parent_key = "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo";

    // Sanity: the parent record exists.
    let direct = sync
        .find_records(&RecordQuery::default().path(parent_path).key(parent_key))
        .await
        .expect("find_records direct");
    assert_eq!(direct.len(), 1, "parent OCI record should be found");
    let parent_id = direct[0].id;

    // The version `?tag=latest` joins onto the parent URL by merging
    // the query string → alias key
    // `pkg:oci/odoo?repository_url=…&tag=latest`. Without `alias=true`
    // a search for the alias key returns nothing.
    let alias_key = "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest";
    let no_alias = sync
        .find_records(&RecordQuery::default().path(parent_path).key(alias_key))
        .await
        .expect("find_records without alias");
    assert!(
        no_alias.is_empty(),
        "without alias=true, an alias key should not match"
    );

    // With `alias=true`, the same lookup resolves to the parent record.
    let via_alias = sync
        .find_records(
            &RecordQuery::default()
                .path(parent_path)
                .key(alias_key)
                .alias(true),
        )
        .await
        .expect("find_records via alias");
    assert_eq!(via_alias.len(), 1, "alias lookup should hit the parent");
    assert_eq!(
        via_alias[0].id, parent_id,
        "alias should point at the OCI artifact record"
    );
    assert_eq!(via_alias[0].key, parent_key);

    // alias=true is a no-op when key is None — should give the same
    // result as alias=false.
    let any_artifact = sync
        .find_records(&RecordQuery::default().path(parent_path).alias(true))
        .await
        .expect("find_records no key, alias=true");
    let any_artifact_no_alias = sync
        .find_records(&RecordQuery::default().path(parent_path))
        .await
        .expect("find_records no key, alias=false");
    assert_eq!(
        any_artifact.len(),
        any_artifact_no_alias.len(),
        "alias is a no-op when key is None"
    );
}

/// A key query matches a record whose key, or one of whose aliases' keys,
/// equals or starts with its value; its negation, a record none of whose
/// keys does. A prefix is compared exactly: `%` and `_` aren't wildcards.
async fn key_queries_match_the_key_or_an_alias(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let path = "/artifacts";
    for (key, json) in [
        ("pkg:npm/lib", serde_json::json!({"versions": {"@1.0": {}}})),
        ("key%x", serde_json::json!({"marker": 1})),
        ("key_y", serde_json::json!({})),
        ("keyAz", serde_json::json!({})),
        ("Key%z", serde_json::json!({})),
    ] {
        sync.create_record(Some("cloudmap.yaml"), path, key, json, None, false)
            .await
            .expect("create");
    }
    let keys = |groups: Vec<Vec<JsonQuery>>| async move {
        let query = RecordQuery::default().path(path).json_any(groups);
        let found = sync.find_records(&query).await.expect("find");
        let mut keys: Vec<String> = found.into_iter().map(|r| r.key).collect();
        keys.sort();
        keys
    };
    let eq = |key: &str| JsonQuery::key_equals(key.to_string());
    let prefix = |key: &str| JsonQuery::key_starts_with(key.to_string());
    let everything = keys(Vec::new()).await;
    let but =
        |key: &str| -> Vec<String> { everything.iter().filter(|k| *k != key).cloned().collect() };
    let lib = "pkg:npm/lib";

    assert_eq!(keys(vec![vec![eq(lib)]]).await, [lib]);
    assert_eq!(
        keys(vec![vec![eq("pkg:npm/lib@1.0")]]).await,
        [lib],
        "an alias"
    );
    assert_eq!(
        keys(vec![vec![prefix("pkg:npm/lib@1")]]).await,
        [lib],
        "an alias"
    );
    assert!(keys(vec![vec![eq("pkg:npm/lib@2.0")]]).await.is_empty());
    assert_eq!(
        keys(vec![vec![prefix("key%")]]).await,
        ["key%x"],
        "`%` is literal"
    );
    assert_eq!(
        keys(vec![vec![prefix("key_")]]).await,
        ["key_y"],
        "`_` is literal"
    );
    assert_eq!(
        keys(vec![vec![prefix("key")]]).await,
        ["key%x", "keyAz", "key_y"],
        "case matters"
    );
    assert_eq!(keys(vec![vec![eq(lib).negate()]]).await, but(lib));
    assert_eq!(
        keys(vec![vec![eq("pkg:npm/lib@1.0").negate()]]).await,
        but(lib),
        "the negation matches none of a record's keys"
    );
    assert_eq!(
        keys(vec![vec![prefix("pkg:npm/lib@").negate()]]).await,
        but(lib)
    );
    assert_eq!(
        keys(vec![vec![prefix("key%"), prefix("key_")]]).await,
        ["key%x", "key_y"],
        "two prefixes ORed"
    );
    let marked = JsonQuery::exists(vec!["marker".to_string()]).expect("query");
    assert_eq!(
        keys(vec![vec![marked, prefix("Key")]]).await,
        ["Key%z", "key%x"],
        "with a JSON query"
    );
    assert_eq!(
        keys(vec![vec![prefix("key")], vec![eq("key_y").negate()]]).await,
        ["key%x", "keyAz"],
        "two groups AND"
    );
}

/// The `(path, key)` of the records at any of `keys`, sorted.
async fn found_by_keys(sync: &SyncedRepo, keys: &[&str], alias: bool) -> Vec<(String, String)> {
    let query = RecordQuery::default()
        .keys(keys.iter().map(|key| key.to_string()))
        .alias(alias);
    let mut found: Vec<(String, String)> = sync
        .find_records(&query)
        .await
        .expect("find_records by keys")
        .into_iter()
        .map(|r| (r.path, r.key))
        .collect();
    found.sort();
    found
}

/// `keys` finds the records at any of several keys, in every section, and
/// with `alias` also the record one of them is an alias of.
async fn find_records_by_keys(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let image = "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo";
    // a version of the image, which `find_alias` makes an alias of it
    let tagged = "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest";
    let std = "git://unfurl.cloud/onecommons/std.git";
    let both = vec![
        ("/artifacts".to_string(), image.to_string()),
        ("/repositories".to_string(), std.to_string()),
    ];
    assert_eq!(
        found_by_keys(sync, &[image, std, "git://nowhere.example/x.git"], false).await,
        both
    );
    assert!(found_by_keys(sync, &[tagged], false).await.is_empty());
    assert_eq!(found_by_keys(sync, &[tagged, std], true).await, both);
    assert!(found_by_keys(sync, &[], true).await.is_empty());
}
crud_test!(find_records_by_keys);

async fn find_records_follow_walk(sync: &SyncedRepo, _tmp: &TempDir) {
    // find_records_follow walks DataFormat::follow edges from each
    // initial match, breadth-first, returning at most `follow` newly
    // visited records.
    //
    // Start: /repositories # git://unfurl.cloud/onecommons/blueprints/odoo.git
    //
    // Breadth-first expectation:
    //
    // 1. Each `Repository.contains[<file-path>]` key resolves (via
    //    `Repository.artifact_url()`) to an artifact URL. The odoo repo
    //    has three entries (`.gitlab-ci.yml`, `ensemble-template.yaml#…`,
    //    `unfurl.yaml`); the first two have matching artifact records.
    //
    // 2. The `ensemble-template.yaml%23spec/service_template` artifact's
    //    `references` block has two URLs:
    //    a. `git://…/unfurl-types#v0.7.7:.` — strip + normalise to
    //       `git://…/unfurl-types.git`, which matches the repository.
    //    b. `pkg:oci/odoo?…&tag=latest` — alias-resolves to the OCI
    //       artifact `pkg:oci/odoo?repository_url=docker.io/bitnami/odoo`.
    //
    // 3. The unfurl-types repository's `contains` keys resolve to:
    //    `/artifacts # git://…/unfurl-types.git#:.gitlab-ci.yml` and
    //    `/artifacts # git://…/unfurl-types.git#:dummy-ensemble.yaml`.
    //
    // 4. The OCI image and the dummy-ensemble TypeLibrary have no
    //    follow-shaped fields. BFS ends.
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    let start_path = "/repositories";
    let start_key = "git://unfurl.cloud/onecommons/blueprints/odoo.git";

    // BFS now batches per-level (one `key IN (...)` query per
    // frontier), so within each level the database returns rows in
    // its `ORDER BY path, key` order. That puts the 2nd-level
    // entries `/artifacts pkg:oci/odoo` before
    // `/repositories git://…unfurl-types.git` here.
    let expected_walk: Vec<(&str, &str)> = vec![
        (
            "/artifacts",
            "git://unfurl.cloud/onecommons/blueprints/odoo.git#:.gitlab-ci.yml",
        ),
        (
            "/artifacts",
            "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template",
        ),
        (
            "/artifacts",
            "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo",
        ),
        (
            "/repositories",
            "git://unfurl.cloud/onecommons/unfurl-types.git",
        ),
        (
            "/artifacts",
            "git://unfurl.cloud/onecommons/unfurl-types.git#:.gitlab-ci.yml",
        ),
        (
            "/artifacts",
            "git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml",
        ),
    ];

    // follow=0 → the followed Vec is empty, regardless of edges.
    let (init, follow0) = sync
        .find_records_follow(
            &RecordQuery::default().path(start_path).key(start_key),
            0,
            Vec::new(),
        )
        .await
        .expect("follow 0");
    assert_eq!(init.len(), 1);
    assert_eq!(init[0].path, start_path);
    assert_eq!(init[0].key, start_key);
    assert!(follow0.is_empty(), "follow=0 returns no walked records");

    // follow=10 → walk up to 10 reachable records (more than enough).
    let (init, walked) = sync
        .find_records_follow(
            &RecordQuery::default().path(start_path).key(start_key),
            10,
            Vec::new(),
        )
        .await
        .expect("follow 10");
    assert_eq!(init.len(), 1);
    assert_eq!(init[0].path, start_path);
    assert_eq!(init[0].key, start_key);

    let walked_ids: Vec<(&str, &str)> = walked
        .iter()
        .map(|r| (r.path.as_str(), r.key.as_str()))
        .collect();
    assert_eq!(
        walked_ids, expected_walk,
        "follow walk should reach the expected records",
    );

    // Spot-check a few payloads to confirm these are the expected
    // records (and not coincidental key matches).
    let ensemble_template = &walked[1];
    assert_eq!(
        ensemble_template
            .json
            .get("type")
            .and_then(|t| t.as_object())
            .and_then(|t| t.keys().next())
            .map(|s| s.as_str()),
        Some("cloudmap.artifacts.tosca.ServiceTemplate"),
    );
    let oci = &walked[2];
    assert_eq!(
        oci.json
            .get("type")
            .and_then(|t| t.as_object())
            .and_then(|t| t.keys().next())
            .map(|s| s.as_str()),
        Some("cloudmap.artifacts.oci.Image"),
    );
    let unfurl_types_repo = &walked[3];
    assert_eq!(
        unfurl_types_repo.json.get("name").and_then(|n| n.as_str()),
        Some("unfurl-types"),
    );
    assert!(
        oci.json.get("versions").is_some(),
        "the OCI artifact still has its versions block"
    );
    let dummy_ensemble = &walked[5];
    assert_eq!(
        dummy_ensemble
            .json
            .get("type")
            .and_then(|t| t.as_object())
            .and_then(|t| t.keys().next())
            .map(|s| s.as_str()),
        Some("cloudmap.artifacts.tosca.TypeLibrary"),
    );

    // follow=1 → BFS truncates after the first hop (`.gitlab-ci.yml`,
    // which is alphabetically the first `contains` entry of the start
    // repository).
    let (_, walked_small) = sync
        .find_records_follow(
            &RecordQuery::default().path(start_path).key(start_key),
            1,
            Vec::new(),
        )
        .await
        .expect("follow 1");
    let walked_small_ids: Vec<(&str, &str)> = walked_small
        .iter()
        .map(|r| (r.path.as_str(), r.key.as_str()))
        .collect();
    assert_eq!(walked_small_ids, vec![expected_walk[0]]);
}

async fn pending_token_distinguishes_concurrent_updates(sync: &SyncedRepo, _tmp: &TempDir) {
    // Two writers race on the same in-flight record. They both read
    // `Pending(v)` for the same `v`, but only one's update succeeds —
    // the other's `version` no longer matches and gets a Conflict.
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    let path = "/repositories";
    let key = "git://unfurl.cloud/onecommons/std.git";

    // First update lifts the row to in-flight (commit_id = NULL) and
    // bumps `version` to v1.
    sync.update_record(
        Some("cloudmap.yaml"),
        path,
        key,
        serde_json::json!({"name": "v1"}),
        None,
        false,
    )
    .await
    .expect("update v1");
    let v1 = sync
        .get_record("cloudmap.yaml", path, key)
        .await
        .expect("get")
        .expect("present")
        .version;

    // Both writers observe `Pending(v1)`. Writer A wins.
    sync.update_record(
        Some("cloudmap.yaml"),
        path,
        key,
        serde_json::json!({"name": "v2-A"}),
        Some(CommitRef::Pending(v1)),
        false,
    )
    .await
    .expect("A: update with valid Pending(v1)");

    // Writer B still holds Pending(v1) — but the row's version is now
    // v2 (post-A). Conflict.
    let res = sync
        .update_record(
            Some("cloudmap.yaml"),
            path,
            key,
            serde_json::json!({"name": "v2-B"}),
            Some(CommitRef::Pending(v1)),
            false,
        )
        .await;
    assert!(
        matches!(res, Err(Error::Conflict { .. })),
        "expected Conflict for stale Pending(v1), got {res:?}"
    );

    // Writer B re-reads, picks up v2, retries — succeeds.
    let v2 = sync
        .get_record("cloudmap.yaml", path, key)
        .await
        .expect("get")
        .expect("present")
        .version;
    assert!(v2 > v1, "version should have advanced past v1");
    sync.update_record(
        Some("cloudmap.yaml"),
        path,
        key,
        serde_json::json!({"name": "v3-B"}),
        Some(CommitRef::Pending(v2)),
        false,
    )
    .await
    .expect("B: retry with valid Pending(v2)");
}

async fn pending_token_survives_commit_roll_forward(sync: &SyncedRepo, _tmp: &TempDir) {
    // A `Pending(v)` token doesn't depend on `commit_id` — once issued,
    // it stays valid as long as nobody else has rewritten the row,
    // even after `commit_repository` rolls forward.
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    let path = "/repositories";
    let key = "git://unfurl.cloud/onecommons/std.git";

    sync.update_record(
        Some("cloudmap.yaml"),
        path,
        key,
        serde_json::json!({"name": "edited"}),
        None,
        false,
    )
    .await
    .expect("update");
    let v = sync
        .get_record("cloudmap.yaml", path, key)
        .await
        .expect("get")
        .expect("present")
        .version;

    // Save + commit → record now has a non-null commit_id but version
    // is preserved.
    sync.save_changes().await.expect("save");
    let oid = sync
        .commit_repository("v", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("returned");
    let after = sync
        .get_record("cloudmap.yaml", path, key)
        .await
        .expect("get")
        .expect("present");
    assert_eq!(after.commit_id, Some(oid));
    assert_eq!(after.version, v, "version preserved across commit");

    // Pending(v) still wins post-commit.
    sync.update_record(
        Some("cloudmap.yaml"),
        path,
        key,
        serde_json::json!({"name": "edited-again"}),
        Some(CommitRef::Pending(v)),
        false,
    )
    .await
    .expect("Pending(v) still valid after commit");
}

async fn list_changes_pending_only(sync: &SyncedRepo, _tmp: &TempDir) {
    // `list_changes(None, false)` returns only the in-flight (commit_id IS
    // NULL) records — exactly what `commit_repository` would write.
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    assert!(
        sync.list_changes(None, false)
            .await
            .expect("list")
            .is_empty(),
        "no pending changes after a fresh update_from_working_dir"
    );

    sync.update_record(
        Some("cloudmap.yaml"),
        "/repositories",
        "git://unfurl.cloud/onecommons/std.git",
        serde_json::json!({"name": "edited"}),
        None,
        false,
    )
    .await
    .expect("update");
    sync.delete_record(
        Some("cloudmap.yaml"),
        "/repositories",
        "git://unfurl.cloud/feb20a/dashboard.git",
        None,
        false,
    )
    .await
    .expect("delete");

    let pending = sync.list_changes(None, false).await.expect("list");
    let kinds: Vec<(&str, &str, bool)> = pending
        .iter()
        .map(|r| (r.path.as_str(), r.key.as_str(), r.deleted))
        .collect();
    assert_eq!(
        kinds,
        vec![
            (
                "/repositories",
                "git://unfurl.cloud/onecommons/std.git",
                false,
            ),
            (
                "/repositories",
                "git://unfurl.cloud/feb20a/dashboard.git",
                true,
            ),
        ],
        "pending list should include the update and the tombstone, in version order"
    );
    assert!(
        pending.iter().all(|r| r.commit_id.is_none()),
        "list_changes(None, false) only yields commit_id IS NULL records"
    );

    // After commit, the listing is empty again (tombstones are purged,
    // updates roll forward).
    sync.save_changes().await.expect("save");
    sync.commit_repository("v", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("returned");
    assert!(
        sync.list_changes(None, false)
            .await
            .expect("list")
            .is_empty(),
        "no pending changes after commit"
    );
}

async fn list_changes_since_version(sync: &SyncedRepo, _tmp: &TempDir) {
    // `list_changes(Some(v), false)` returns records (committed or not) whose
    // version is greater than `v`. Useful for "sync me forward."
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    let path = "/repositories";
    let key_a = "git://unfurl.cloud/onecommons/std.git";

    // Read the current head version: snapshot all records and take the
    // max — anything written after is what we want to enumerate.
    let after_initial = sync
        .list_changes(Some(0), false)
        .await
        .expect("list since 0")
        .iter()
        .map(|r| r.version)
        .max()
        .expect("at least one record after initial sync");

    // Two writes after the snapshot: one update + one delete.
    sync.update_record(
        Some("cloudmap.yaml"),
        path,
        key_a,
        serde_json::json!({"name": "edited"}),
        None,
        false,
    )
    .await
    .expect("update");
    sync.delete_record(
        Some("cloudmap.yaml"),
        path,
        "git://unfurl.cloud/feb20a/dashboard.git",
        None,
        false,
    )
    .await
    .expect("delete");

    let since = sync
        .list_changes(Some(after_initial), false)
        .await
        .expect("list since head");
    let keys: Vec<(&str, bool)> = since.iter().map(|r| (r.key.as_str(), r.deleted)).collect();
    assert_eq!(
        keys,
        vec![
            ("git://unfurl.cloud/onecommons/std.git", false),
            ("git://unfurl.cloud/feb20a/dashboard.git", true),
        ],
        "since={after_initial} should yield the two new writes in version order"
    );

    // Versions are monotonic and strictly greater than the cursor.
    assert!(since.iter().all(|r| r.version > after_initial));
    assert!(since[0].version < since[1].version);

    // A cursor at the very last version yields nothing further.
    let head = since.iter().map(|r| r.version).max().unwrap();
    assert!(sync
        .list_changes(Some(head), false)
        .await
        .expect("list since head")
        .is_empty());
}

/// A save that puts a record back where HEAD has it keeps what's only on
/// disk: HEAD's bytes would drop the uncommitted comment.
async fn a_save_back_to_head_keeps_an_uncommitted_comment(sync: &SyncedRepo, tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan");
    let head = sync
        .get_record("cloudmap.yaml", "/repositories", DASHBOARD)
        .await
        .expect("get")
        .expect("seeded")
        .json;
    let file = tmp.path().join("cloudmap.yaml");
    let text = std::fs::read_to_string(&file).expect("read");
    let edited = text.replace("name: dashboard", "name: changed");
    assert_ne!(
        edited, text,
        "fixture shape changed; the edit matched nothing"
    );
    std::fs::write(&file, format!("# my uncommitted note\n{edited}")).expect("write");
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("scan the edit");

    sync.upsert_record(
        Some("cloudmap.yaml"),
        "/repositories",
        DASHBOARD,
        head,
        None,
        false,
    )
    .await
    .expect("write back");
    sync.save_changes().await.expect("save");
    let after = std::fs::read_to_string(&file).expect("read");
    assert!(after.starts_with("# my uncommitted note\n"), "{after}");
    assert!(after.contains("name: dashboard"), "{after}");
}

async fn default_file_path_set_on_first_update(sync: &SyncedRepo, _tmp: &TempDir) {
    // The fresh fixture has only `cloudmap.yaml`. After the first
    // `update_from_working_dir` run, that should become the default
    // file path. A subsequent run must NOT clobber a manually-set
    // value.
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let wt = sync.get_worktree().await.expect("get_worktree");
    assert_eq!(wt.default_file_path.as_deref(), Some("cloudmap.yaml"));

    // Manually pin a different value, then re-run.
    sync.set_default_file_path(Some("pinned.yaml"))
        .await
        .expect("manual override");
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update again");
    let wt2 = sync.get_worktree().await.expect("get_worktree");
    assert_eq!(
        wt2.default_file_path.as_deref(),
        Some("pinned.yaml"),
        "operator override should not be clobbered by a re-sync"
    );
}

async fn crud_with_none_file_path_resolves_existing(sync: &SyncedRepo, _tmp: &TempDir) {
    // `update_record(None, ...)` should look up the existing record
    // by `(path, key)` and use *its* file_path.
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    let path = "/repositories";
    let key = "git://unfurl.cloud/onecommons/std.git";

    let id = sync
        .update_record(
            None,
            path,
            key,
            serde_json::json!({"name": "via-none"}),
            None,
            false,
        )
        .await
        .expect("update with file_path=None");

    let r = sync
        .get_record_by_id(id.id)
        .await
        .expect("get")
        .expect("present");
    assert_eq!(r.file_path, "cloudmap.yaml");
    assert_eq!(r.json["name"], "via-none");
}

async fn crud_with_none_file_path_uses_default_for_new(sync: &SyncedRepo, _tmp: &TempDir) {
    // `upsert_record(None, ...)` for a *new* (path, key) falls back
    // to `worktree.default_file_path`.
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    let path = "/repositories";
    let key = "git://example.com/brand-new.git";

    let id = sync
        .upsert_record(
            None,
            path,
            key,
            serde_json::json!({"name": "brand-new"}),
            None,
            false,
        )
        .await
        .expect("upsert with file_path=None");

    let r = sync
        .get_record_by_id(id.id)
        .await
        .expect("get")
        .expect("present");
    assert_eq!(r.file_path, "cloudmap.yaml");
}

async fn crud_none_file_path_no_default_returns_not_found(sync: &SyncedRepo, _tmp: &TempDir) {
    // Sync (which auto-sets default_file_path), then explicitly clear
    // it. `upsert_record(None, ...)` for a brand-new key now has no
    // file to fall back on → NotFound.
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    sync.set_default_file_path(None)
        .await
        .expect("clear default");

    let res = sync
        .upsert_record(
            None,
            "/repositories",
            "git://example.com/no-default.git",
            serde_json::json!({}),
            None,
            false,
        )
        .await;
    assert!(
        matches!(res, Err(Error::NotFound { .. })),
        "expected NotFound, got {res:?}"
    );
}

// ---------------------------------------------------------------------------
// Backend wrappers
// ---------------------------------------------------------------------------
//
// For each `run_<name>` body we generate one SQLite test (always) and
// one Postgres test (skipped at runtime when `UNFURL_TEST_PG_URL` is
// unset, and compiled away entirely without the `postgres` feature).

async fn apply_batch_atomic_success(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    let ops = vec![
        BatchOp::Upsert {
            file_path: Some("cloudmap.yaml".into()),
            path: "/repositories".into(),
            key: "batch-a".into(),
            json: serde_json::json!({"name": "a"}),
            expected: None,
            resolve: false,
        },
        BatchOp::Upsert {
            file_path: Some("cloudmap.yaml".into()),
            path: "/repositories".into(),
            key: "batch-b".into(),
            json: serde_json::json!({"name": "b"}),
            expected: None,
            resolve: false,
        },
    ];
    let outcome = sync
        .apply_batch(ops, true, None)
        .await
        .expect("apply_batch");
    assert!(outcome.failed.is_empty(), "failed: {:?}", outcome.failed);
    assert_eq!(outcome.applied.len(), 2);
    assert!(outcome.last_version.is_some());
    // Both records readable post-commit.
    for k in ["batch-a", "batch-b"] {
        let rec = sync
            .get_record("cloudmap.yaml", "/repositories", k)
            .await
            .expect("get")
            .expect("found");
        assert_eq!(rec.json["name"], k.split('-').nth(1).unwrap());
    }
}

async fn apply_batch_checked_validates_records(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let op = |key: &str, json: serde_json::Value| BatchOp::Upsert {
        file_path: Some("cloudmap.yaml".into()),
        path: "/repositories".into(),
        key: key.into(),
        json,
        expected: None,
        resolve: false,
    };
    // An unprefixed custom property fails the whole batch, atomic or not:
    // the valid record ahead of it is rolled back too.
    for atomic in [true, false] {
        let err = sync
            .apply_batch_checked(
                vec![
                    op("checked-ok", serde_json::json!({"name": "ok"})),
                    op(
                        "checked-bad",
                        serde_json::json!({"name": "bad", "notes": "x"}),
                    ),
                ],
                atomic,
                None,
            )
            .await
            .expect_err("an unprefixed property is invalid");
        assert!(
            matches!(&err, Error::Invalid { key, .. } if key == "checked-bad"),
            "{err:?}"
        );
        for key in ["checked-ok", "checked-bad"] {
            let found = sync
                .get_record("cloudmap.yaml", "/repositories", key)
                .await
                .expect("get");
            assert!(found.is_none(), "atomic={atomic}: {key} was written");
        }
    }

    let prefixed = serde_json::json!({"name": "ok", "org.example.notes": "x"});
    let outcome = sync
        .apply_batch_checked(vec![op("checked-ok", prefixed)], true, None)
        .await
        .expect("an authority-prefixed property is valid");
    assert_eq!(outcome.applied.len(), 1);

    // apply_batch doesn't check
    let unchecked = serde_json::json!({"name": "u", "notes": "x"});
    sync.apply_batch(vec![op("unchecked", unchecked)], true, None)
        .await
        .expect("apply_batch");
}

async fn apply_batch_atomic_conflict_rolls_back(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    // First batch: stage record so we have a known version for the
    // OCC token. Capture the version.
    let first = sync
        .apply_batch(
            vec![BatchOp::Upsert {
                file_path: Some("cloudmap.yaml".into()),
                path: "/repositories".into(),
                key: "tracked".into(),
                json: serde_json::json!({"name": "v1"}),
                expected: None,
                resolve: false,
            }],
            true,
            None,
        )
        .await
        .expect("first");
    let v1 = first.applied[0].outcome.version;

    // Now mutate "tracked" out-of-band so the next OCC token (=v1) is
    // stale.
    sync.update_record(
        Some("cloudmap.yaml"),
        "/repositories",
        "tracked",
        serde_json::json!({"name": "v2"}),
        None,
        false,
    )
    .await
    .expect("oob update");

    // Submit a batch of two upserts: "fresh" (no conflict) and
    // "tracked" with the stale OCC token. Atomic mode must roll back
    // both.
    let ops = vec![
        BatchOp::Upsert {
            file_path: Some("cloudmap.yaml".into()),
            path: "/repositories".into(),
            key: "fresh".into(),
            json: serde_json::json!({"name": "fresh"}),
            expected: None,
            resolve: false,
        },
        BatchOp::Upsert {
            file_path: Some("cloudmap.yaml".into()),
            path: "/repositories".into(),
            key: "tracked".into(),
            json: serde_json::json!({"name": "stomp"}),
            expected: Some(CommitRef::Pending(v1)),
            resolve: false,
        },
    ];
    let outcome = sync
        .apply_batch(ops, true, None)
        .await
        .expect("apply_batch");
    assert!(outcome.applied.is_empty(), "atomic rollback expected");
    assert_eq!(outcome.failed.len(), 1);
    assert_eq!(outcome.failed[0].key, "tracked");
    assert!(matches!(outcome.failed[0].error, Error::Conflict { .. }));
    // The "fresh" record must NOT exist — atomic rollback.
    assert!(sync
        .get_record("cloudmap.yaml", "/repositories", "fresh")
        .await
        .expect("get")
        .is_none());
}

async fn apply_batch_non_atomic_partial(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    let first = sync
        .apply_batch(
            vec![BatchOp::Upsert {
                file_path: Some("cloudmap.yaml".into()),
                path: "/repositories".into(),
                key: "tracked".into(),
                json: serde_json::json!({"name": "v1"}),
                expected: None,
                resolve: false,
            }],
            true,
            None,
        )
        .await
        .expect("first");
    let v1 = first.applied[0].outcome.version;

    sync.update_record(
        Some("cloudmap.yaml"),
        "/repositories",
        "tracked",
        serde_json::json!({"name": "v2"}),
        None,
        false,
    )
    .await
    .expect("oob update");

    let ops = vec![
        BatchOp::Upsert {
            file_path: Some("cloudmap.yaml".into()),
            path: "/repositories".into(),
            key: "fresh".into(),
            json: serde_json::json!({"name": "fresh"}),
            expected: None,
            resolve: false,
        },
        BatchOp::Upsert {
            file_path: Some("cloudmap.yaml".into()),
            path: "/repositories".into(),
            key: "tracked".into(),
            json: serde_json::json!({"name": "stomp"}),
            expected: Some(CommitRef::Pending(v1)),
            resolve: false,
        },
        BatchOp::Upsert {
            file_path: Some("cloudmap.yaml".into()),
            path: "/repositories".into(),
            key: "after".into(),
            json: serde_json::json!({"name": "after"}),
            expected: None,
            resolve: false,
        },
    ];
    let outcome = sync
        .apply_batch(ops, false, None)
        .await
        .expect("apply_batch");
    assert_eq!(outcome.applied.len(), 2, "{:?}", outcome.applied);
    assert_eq!(outcome.failed.len(), 1);
    assert_eq!(outcome.failed[0].key, "tracked");
    let applied_keys: Vec<&str> = outcome.applied.iter().map(|a| a.key.as_str()).collect();
    assert!(applied_keys.contains(&"fresh"));
    assert!(applied_keys.contains(&"after"));
    // "tracked" must keep its v2 OOB value (not stomped).
    let rec = sync
        .get_record("cloudmap.yaml", "/repositories", "tracked")
        .await
        .expect("get")
        .expect("found");
    assert_eq!(rec.json["name"], "v2");
    // "fresh" and "after" persisted.
    for k in ["fresh", "after"] {
        assert!(sync
            .get_record("cloudmap.yaml", "/repositories", k)
            .await
            .expect("get")
            .is_some());
    }
}

/// Page a whole section with `after` + `limit` and check the walk is
/// exactly the unpaged result: no record skipped, none seen twice.
async fn find_records_paging(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    let all = sync
        .find_records(&RecordQuery::default().path("/artifacts"))
        .await
        .expect("unpaged");
    assert!(all.len() > 3, "fixture should have several artifacts");
    let expected: Vec<String> = all.iter().map(|r| r.key.clone()).collect();

    // Walk it two at a time, following the cursor.
    let mut seen: Vec<String> = Vec::new();
    let mut after: Option<unfurl_git_sync::Cursor> = None;
    for _ in 0..100 {
        let page = sync
            .find_records(&{
                let mut query = RecordQuery::default().path("/artifacts").limit(3);
                query.after = after.clone();
                query
            })
            .await
            .expect("page");
        if page.is_empty() {
            break;
        }
        let last = page.last().expect("non-empty");
        after = Some(unfurl_git_sync::Cursor {
            path: last.path.clone(),
            key: last.key.clone(),
            file_path: Some(last.file_path.clone()),
            worktree_id: Some(last.worktree_id),
        });
        seen.extend(page.iter().map(|r| r.key.clone()));
    }
    assert_eq!(seen, expected, "pages must reassemble the unpaged scan");

    // `limit` alone caps the result and preserves the ordering.
    let capped = sync
        .find_records(&RecordQuery::default().path("/artifacts").limit(2))
        .await
        .expect("limit");
    assert_eq!(capped.len(), 2);
    assert_eq!(
        capped.iter().map(|r| r.key.clone()).collect::<Vec<_>>(),
        expected[..2].to_vec()
    );

    // A cursor naming a record that no longer exists still resumes: the
    // bound is a value, not a row reference.
    let ghost = Some(unfurl_git_sync::Cursor::new(
        "/artifacts",
        format!("{}\u{1}gone", expected[0]),
    ));
    let resumed = sync
        .find_records(&{
            let mut query = RecordQuery::default().path("/artifacts");
            query.after = ghost;
            query
        })
        .await
        .expect("ghost cursor");
    assert_eq!(
        resumed.iter().map(|r| r.key.clone()).collect::<Vec<_>>(),
        expected[1..].to_vec()
    );
}

/// The page cursor promises byte-wise `(path, key)` ordering. Postgres'
/// default collation is locale-dependent and would sort "e-with-acute"
/// before "z"; the `COLLATE "C"` in `find_pg` is what keeps a token
/// minted by sqlite or python meaning the same thing there.
async fn find_records_paging_is_byte_ordered(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    for key in ["z-repo", "\u{e9}-repo"] {
        sync.create_record(
            Some("cloudmap.yaml"),
            "/repositories",
            key,
            serde_json::json!({"name": key}),
            None,
            false,
        )
        .await
        .expect("create");
    }

    let rows = sync
        .find_records(&RecordQuery::default().path("/repositories"))
        .await
        .expect("find");
    let keys: Vec<&str> = rows.iter().map(|r| r.key.as_str()).collect();
    let z = keys.iter().position(|k| *k == "z-repo").expect("z-repo");
    let e = keys
        .iter()
        .position(|k| *k == "\u{e9}-repo")
        .expect("e-repo");
    assert!(
        z < e,
        "UTF-8 byte order puts 'z' (0x7a) before 'e-acute' (0xc3a9): {keys:?}"
    );

    // And a cursor lands between them accordingly.
    let after = Some(unfurl_git_sync::Cursor::new("/repositories", "z-repo"));
    let rest = sync
        .find_records(&{
            let mut query = RecordQuery::default().path("/repositories");
            query.after = after;
            query
        })
        .await
        .expect("after z");
    assert_eq!(
        rest.iter().map(|r| r.key.as_str()).collect::<Vec<_>>(),
        vec!["\u{e9}-repo"],
        "resuming after 'z-repo' yields only the byte-greater key"
    );
}

/// A record that was deleted is invisible to a normal search but must be
/// reachable by a client catching up from a watermark -- otherwise the
/// delete is unobservable, since the row simply stops being returned.
async fn find_records_reports_tombstones(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let key = "doomed";
    sync.create_record(
        Some("cloudmap.yaml"),
        "/repositories",
        key,
        serde_json::json!({"name": key}),
        None,
        false,
    )
    .await
    .expect("create");

    let before = sync
        .find_records(&RecordQuery::default())
        .await
        .expect("find")
        .iter()
        .map(|r| r.version)
        .max()
        .expect("records");

    sync.delete_record(Some("cloudmap.yaml"), "/repositories", key, None, false)
        .await
        .expect("delete");

    // The default view hides it, exactly as before.
    let live = sync
        .find_records(&RecordQuery::default().path("/repositories"))
        .await
        .expect("live");
    assert!(
        !live.iter().any(|r| r.key == key),
        "a deleted record must not appear in a live view"
    );

    // Catching up from the watermark surfaces it, flagged.
    let caught_up = sync
        .find_records(
            &RecordQuery::default()
                .since_version(before)
                .include_deleted(true),
        )
        .await
        .expect("catch up");
    let tomb = caught_up
        .iter()
        .find(|r| r.key == key)
        .expect("the tombstone should be reported");
    assert!(tomb.deleted, "and be marked as one: {tomb:?}");
    assert!(
        tomb.version > before,
        "with a version past the watermark, so it is seen exactly once"
    );
}

/// Facet aggregation: extraction rule (array elements / object keys /
/// scalars), distinct-record counting, composite columns, rollup
/// remapping, and composition with the shared record filters. The same
/// body runs on both backends; object-valued cells are compared after
/// canonicalize-and-merge because sqlite legitimately splits them by
/// stored key order (the documented approximation the server merges).
async fn facet_records(sync: &SyncedRepo, _tmp: &TempDir) {
    use std::collections::BTreeMap;
    use unfurl_git_sync::{FacetColumnRow, FacetPath, FacetSpec};

    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    // A path outside the fixture's sections keeps the counts hermetic.
    for (key, json) in [
        // two topics; two platform objects; one declared type
        (
            "a1",
            serde_json::json!({"type": {"Derived": {}},
                "metadata": {"topics": ["db", "web"],
                "platforms": [{"os": "linux", "architecture": "amd64"},
                              {"os": "windows", "architecture": "arm64"}]}}),
        ),
        // duplicate array element: must still count once per bucket
        (
            "a2",
            serde_json::json!({"type": {"Base": {}},
                "metadata": {"topics": ["db", "db"]}}),
        ),
        // two declared types; platform spelled in the *other* key order
        (
            "a3",
            serde_json::json!({"type": {"Derived": {}, "Other": {}},
                "metadata": {"topics": ["web"],
                "platforms": [{"architecture": "amd64", "os": "linux"}]}}),
        ),
        // no topics, no type: counts toward total only
        ("a4", serde_json::json!({"metadata": {"name": "quiet"}})),
        // declared type with no type record: rolls up to itself only
        ("a5", serde_json::json!({"type": {"Unknown": {}}})),
        // scalar and boolean facet values exercise the non-container arms
        ("a6", serde_json::json!({"flag": true, "level": 3})),
    ] {
        sync.create_record(Some("cloudmap.yaml"), "/facettest", key, json, None, false)
            .await
            .expect("create facet record");
    }
    for (key, extends) in [
        ("Base", serde_json::json!(["Base"])),
        ("Derived", serde_json::json!(["Derived", "Base"])),
        // not listing itself: must still count as itself
        ("Other", serde_json::json!(["Base"])),
    ] {
        sync.upsert_record(
            Some("cloudmap.yaml"),
            "/types",
            key,
            serde_json::json!({"name": key, "extends": extends}),
            None,
            false,
        )
        .await
        .expect("upsert type record");
    }

    let query = RecordQuery::default().path("/facettest");
    let path = |tokens: &[&str], rollup: bool| {
        FacetPath::new(tokens.iter().map(|t| t.to_string()).collect(), rollup)
            .expect("valid facet path")
    };
    // Canonicalize-and-merge, summing counts -- exact here because no
    // record spells the same value two ways.
    fn group_counts(rows: &[FacetColumnRow]) -> BTreeMap<String, i64> {
        let mut out = BTreeMap::new();
        for (key, n) in rows.iter().map(common::group_count) {
            *out.entry(key).or_insert(0) += n;
        }
        out
    }
    fn cell_counts(rows: &[FacetColumnRow]) -> BTreeMap<(String, Vec<String>), i64> {
        let mut out = BTreeMap::new();
        for row in rows {
            let key = (
                common::facet_key(&row.group),
                row.members.iter().map(common::facet_key).collect(),
            );
            *out.entry(key).or_insert(0) += row.count;
        }
        out
    }
    let expect = |pairs: &[(&str, i64)]| -> BTreeMap<String, i64> {
        pairs.iter().map(|(k, n)| (k.to_string(), *n)).collect()
    };

    // 1. Group over an array path: elements fan out, duplicates count once.
    let spec = FacetSpec {
        group: path(&["metadata", "topics"], false),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let rows = sync.facet_records(&query, &spec).await.expect("facet");
    assert_eq!(rows.total, 6, "every record counts toward total");
    assert_eq!(rows.columns, Vec::<Vec<FacetColumnRow>>::new());
    assert_eq!(
        group_counts(&rows.groups),
        expect(&[("db", 2), ("web", 2)]),
        "a2's duplicate 'db' must not double-count"
    );

    // 2. Group over the `type` map: keys are the facet values.
    let spec = FacetSpec {
        group: path(&["type"], false),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let rows = sync.facet_records(&query, &spec).await.expect("facet");
    assert_eq!(
        group_counts(&rows.groups),
        expect(&[("Base", 1), ("Derived", 2), ("Other", 1), ("Unknown", 1)])
    );

    // 3. Scalar and boolean group values.
    let spec = FacetSpec {
        group: path(&["flag"], false),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let rows = sync.facet_records(&query, &spec).await.expect("facet");
    assert_eq!(group_counts(&rows.groups), expect(&[("true", 1)]));
    let spec = FacetSpec {
        group: path(&["level"], false),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let rows = sync.facet_records(&query, &spec).await.expect("facet");
    assert_eq!(group_counts(&rows.groups), expect(&[("3", 1)]));

    // 4. Rollup: Derived and Other count under Base too, per the /types
    //    records, and still under themselves; Unknown has no record.
    let spec = FacetSpec {
        group: path(&["type"], true),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let rows = sync.facet_records(&query, &spec).await.expect("facet");
    assert_eq!(
        group_counts(&rows.groups),
        expect(&[("Base", 3), ("Derived", 2), ("Other", 1), ("Unknown", 1)]),
        "Base's bucket = its own record plus a1 and a3, a3 once"
    );
    // ... which is exactly what the type filter with subtypes matches.
    let base = sync
        .find_records(&query.clone().type_names(["Base"]).subtypes(true))
        .await
        .expect("find");
    assert_eq!(base.len(), 3);

    // 5. Facet column with rollup on the member: per-topic type
    //    breakdown, rolled up.
    let spec = FacetSpec {
        group: path(&["metadata", "topics"], false),
        columns: vec![vec![path(&["type"], true)]],
        sample: None,
        missing: false,
    };
    let rows = sync.facet_records(&query, &spec).await.expect("facet");
    assert_eq!(group_counts(&rows.groups), expect(&[("db", 2), ("web", 2)]));
    let cells = cell_counts(&rows.columns[0]);
    let cell = |g: &str, vs: &[&str]| (g.to_string(), vs.iter().map(|v| v.to_string()).collect());
    assert_eq!(
        cells,
        [
            (cell("db", &["Base"]), 2),
            (cell("db", &["Derived"]), 1),
            (cell("web", &["Base"]), 2),
            (cell("web", &["Derived"]), 2),
            (cell("web", &["Other"]), 1),
        ]
        .into_iter()
        .collect::<BTreeMap<_, _>>()
    );

    // 6. Composite column: per-record cross product of type × platform;
    //    a record missing either member is absent from the column, and
    //    the two platform spellings land in one bucket after
    //    canonicalization (pg merges them in SQL, sqlite in the merge).
    let spec = FacetSpec {
        group: path(&["metadata", "topics"], false),
        columns: vec![vec![
            path(&["type"], false),
            path(&["metadata", "platforms"], false),
        ]],
        sample: None,
        missing: false,
    };
    let rows = sync.facet_records(&query, &spec).await.expect("facet");
    let cells = cell_counts(&rows.columns[0]);
    let linux = r#"{"architecture":"amd64","os":"linux"}"#;
    let windows = r#"{"architecture":"arm64","os":"windows"}"#;
    assert_eq!(
        cells,
        [
            (cell("db", &["Derived", linux]), 1),
            (cell("db", &["Derived", windows]), 1),
            (cell("web", &["Derived", linux]), 2),
            (cell("web", &["Derived", windows]), 1),
            (cell("web", &["Other", linux]), 1),
        ]
        .into_iter()
        .collect::<BTreeMap<_, _>>(),
        "web×Derived×linux reaches 2 via a1 and a3's shuffled spelling"
    );

    // 7. The shared filters compose: a json_query narrows total, groups
    //    and columns alike.
    let narrowed = RecordQuery::default()
        .path("/facettest")
        .json_queries(vec![JsonQuery::new(
            vec!["metadata".into(), "topics".into()],
            serde_json::json!("db"),
        )
        .expect("query")]);
    let spec = FacetSpec {
        group: path(&["metadata", "topics"], false),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let rows = sync.facet_records(&narrowed, &spec).await.expect("facet");
    assert_eq!(rows.total, 2, "only a1 and a2 match the filter");
    assert_eq!(group_counts(&rows.groups), expect(&[("db", 2), ("web", 1)]));

    // 8. A path no record has: empty groups, full total.
    let spec = FacetSpec {
        group: path(&["nowhere"], false),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let rows = sync.facet_records(&query, &spec).await.expect("facet");
    assert_eq!(rows.total, 6);
    assert!(rows.groups.is_empty());

    // 9. The record's own path: every record has one, next to a rolled-up
    //    `type` member, and in a composite with a JSON path.
    let spec = FacetSpec {
        group: FacetPath::record_path(),
        columns: vec![
            vec![path(&["type"], true)],
            vec![FacetPath::record_path(), path(&["type"], false)],
        ],
        sample: None,
        missing: false,
    };
    let rows = sync.facet_records(&query, &spec).await.expect("facet");
    assert_eq!(group_counts(&rows.groups), expect(&[("/facettest", 6)]));
    assert_eq!(
        cell_counts(&rows.columns[0]),
        [
            (cell("/facettest", &["Base"]), 3),
            (cell("/facettest", &["Derived"]), 2),
            (cell("/facettest", &["Other"]), 1),
            (cell("/facettest", &["Unknown"]), 1),
        ]
        .into_iter()
        .collect::<BTreeMap<_, _>>()
    );
    assert_eq!(
        cell_counts(&rows.columns[1]),
        [
            (cell("/facettest", &["/facettest", "Base"]), 1),
            (cell("/facettest", &["/facettest", "Derived"]), 2),
            (cell("/facettest", &["/facettest", "Other"]), 1),
            (cell("/facettest", &["/facettest", "Unknown"]), 1),
        ]
        .into_iter()
        .collect::<BTreeMap<_, _>>()
    );
    // Across every path, each group counts what a query for its path does.
    let spec = FacetSpec {
        group: FacetPath::record_path(),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let rows = sync
        .facet_records(&RecordQuery::default(), &spec)
        .await
        .expect("facet");
    assert!(rows.groups.len() > 1, "{:?}", rows.groups);
    for (value, count) in rows.groups.iter().map(common::group_count) {
        let one = RecordQuery::default().path(&value);
        let total = sync.facet_records(&one, &spec).await.expect("facet").total;
        assert_eq!(count, total, "{value}");
    }

    // 10. `paths` keeps the records at any of its paths, in facets and
    //     finds alike; an empty list keeps none.
    let two = RecordQuery::default().paths(["/facettest", "/types"]);
    let rows = sync.facet_records(&two, &spec).await.expect("facet");
    let types = sync
        .facet_records(&RecordQuery::default().path("/types"), &spec)
        .await
        .expect("facet")
        .total;
    assert_eq!(
        group_counts(&rows.groups),
        expect(&[("/facettest", 6), ("/types", types)])
    );
    assert_eq!(rows.total, 6 + types);
    let found = sync.find_records(&two).await.expect("find");
    assert_eq!(found.len() as i64, 6 + types);
    let none = RecordQuery::default().paths(Vec::<String>::new());
    assert_eq!(
        sync.facet_records(&none, &spec).await.expect("facet").total,
        0
    );
    assert!(sync.find_records(&none).await.expect("find").is_empty());
}

/// A rescan must not undo record edits that haven't reached disk yet.
/// The file is byte-for-byte what the last scan parsed, so it carries no
/// news -- yet the scan re-derives every record in it from those bytes.
async fn rescan_keeps_pending_edits(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let path = "/repositories";
    let edited = "git://unfurl.cloud/onecommons/std.git";
    let removed = "git://unfurl.cloud/feb20a/dashboard.git";

    sync.update_record(
        Some("cloudmap.yaml"),
        path,
        edited,
        serde_json::json!({"name": "edited"}),
        None,
        false,
    )
    .await
    .expect("update");
    sync.create_record(
        Some("cloudmap.yaml"),
        path,
        "git://example.com/added.git",
        serde_json::json!({"name": "added"}),
        None,
        false,
    )
    .await
    .expect("create");
    sync.delete_record(Some("cloudmap.yaml"), path, removed, None, false)
        .await
        .expect("delete");
    assert_eq!(
        sync.list_changes(None, false).await.expect("list").len(),
        3,
        "three in-flight edits before the rescan"
    );

    // Nothing was written to disk, so this scan re-reads the same bytes
    // the previous one did.
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("rescan");

    // Read all three back before asserting, so a run reports every
    // edit the rescan lost rather than stopping at the first.
    let update_survived = sync
        .get_record("cloudmap.yaml", path, edited)
        .await
        .expect("get")
        .is_some_and(|r| r.json["name"] == "edited");
    let create_survived = sync
        .get_record("cloudmap.yaml", path, "git://example.com/added.git")
        .await
        .expect("get")
        .is_some();
    let delete_survived = sync
        .get_record("cloudmap.yaml", path, removed)
        .await
        .expect("get")
        .is_none();
    let pending = sync.list_changes(None, false).await.expect("list").len();
    assert!(
        update_survived && create_survived && delete_survived && pending == 3,
        "rescan lost pending edits: update kept={update_survived}, \
         create kept={create_survived}, delete kept={delete_survived}, \
         {pending} of 3 still queued for save_changes"
    );
}

crud_test!(create_update_delete_round_trip);
crud_test!(save_changes_round_trips_to_disk);
crud_test!(record_field_order_survives_the_db);
crud_test!(new_record_gets_the_canonical_field_order);
crud_test!(commit_conflict_is_detected);
crud_test!(conflict_rolls_back_alias_writes);
crud_test!(create_resurrects_tombstone);
crud_test!(create_with_pending_token_on_committed_file_is_conflict);
crud_test!(find_records_alias_lookup);
crud_test!(key_queries_match_the_key_or_an_alias);
crud_test!(wildcard_queries_match_any_member_or_element);
crud_test!(prefix_wildcards_match_the_keys_with_the_prefix);

/// A [`PREFIX_WILDCARD`] token steps into the members of an object whose
/// key starts with its prefix, compared exactly, but not into an array.
async fn prefix_wildcards_match_the_keys_with_the_prefix(sync: &SyncedRepo, _tmp: &TempDir) {
    use serde_json::json;
    use unfurl_git_sync::{PREFIX_WILDCARD, WILDCARD};
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let path = "/artifacts";
    let prod = "git://unfurl.cloud/a";
    let staging = "git://staging.unfurl.cloud/b";
    let branch = |status: &str| json!({"branches": {"main": {"status": status}}});
    for (key, record) in [
        (
            "p1",
            json!({"upstream_refs": {prod: branch("ahead"), staging: branch("diverged")}}),
        ),
        ("p2", json!({"upstream_refs": {staging: branch("ahead")}})),
        (
            "p3",
            json!({"upstream_refs": {"git://unfurl.cloud/": branch("diverged")}}),
        ),
        (
            "p4",
            json!({"weird": {"a%_\"\\.x": 1, "a%Zx": 2, "A%_\"\\.y": 3, "a*": 7}}),
        ),
        (
            "p5",
            json!({"upstream_refs": [{"git://unfurl.cloud/c": branch("ahead")}]}),
        ),
        (
            "p6",
            json!({"metadata": {"discovery": {"sources": {"zz://only/here": null}}}}),
        ),
    ] {
        sync.create_record(Some("cloudmap.yaml"), path, key, record, None, false)
            .await
            .expect("create");
    }
    let keys = |query: JsonQuery| async move {
        let query = RecordQuery::default().path(path).json_queries([query]);
        let found = sync.find_records(&query).await.expect("find");
        let mut keys: Vec<String> = found.into_iter().map(|r| r.key).collect();
        keys.sort();
        keys
    };
    // `+` marks a wildcard here, as `*` does in a filter
    let tokens = |path: &[&str]| -> Vec<String> {
        path.iter()
            .map(|t| match t.strip_suffix('+') {
                Some("") => WILDCARD.to_string(),
                Some(prefix) => format!("{PREFIX_WILDCARD}{prefix}"),
                None => t.to_string(),
            })
            .collect()
    };
    let eq = |path: &[&str], value: serde_json::Value| {
        JsonQuery::new(tokens(path), value).expect("query")
    };
    let status = |prefix: &str| -> Vec<String> {
        let upstream = format!("{prefix}+");
        tokens(&["upstream_refs", &upstream, "branches", "+", "status"])
    };
    let at = |prefix: &str, value: &str| JsonQuery::new(status(prefix), json!(value)).expect("q");
    assert_eq!(keys(at("git://unfurl.cloud/", "ahead")).await, ["p1"]);
    assert_eq!(
        keys(at("git://unfurl.cloud/", "diverged")).await,
        ["p3"],
        "a key that is the prefix"
    );
    assert_eq!(keys(at("git://", "ahead")).await, ["p1", "p2"]);
    let not_ahead = keys(at("git://unfurl.cloud/", "ahead").negate()).await;
    assert!(!not_ahead.contains(&"p1".to_string()), "{not_ahead:?}");
    for other in ["p2", "p3", "p4", "p5"] {
        assert!(
            not_ahead.contains(&other.to_string()),
            "{other}: {not_ahead:?}"
        );
    }
    // a wildcard under the sources map isn't the key its index serves
    for source in ["+", "zz://only/+"] {
        let path = tokens(&["metadata", "discovery", "sources", source]);
        let present = keys(JsonQuery::exists(path.clone()).expect("q")).await;
        assert!(present.contains(&"p6".to_string()), "{source}: {present:?}");
        let absent = keys(JsonQuery::missing(path).expect("q")).await;
        assert!(!absent.contains(&"p6".to_string()), "{source}: {absent:?}");
    }
    let index = tokens(&["upstream_refs", "0+"]);
    assert!(
        keys(JsonQuery::exists(index).expect("q")).await.is_empty(),
        "an index isn't a key"
    );
    let upstream = tokens(&["upstream_refs", "git://unfurl.cloud/+"]);
    assert_eq!(
        keys(JsonQuery::exists(upstream).expect("q")).await,
        ["p1", "p3"]
    );
    assert_eq!(keys(eq(&["weird", "a%_\"\\.+"], json!(1))).await, ["p4"]);
    assert!(
        keys(eq(&["weird", "a%_\"\\.+"], json!(2))).await.is_empty(),
        "`%`, `_`"
    );
    assert!(
        keys(eq(&["weird", "a%_\"\\.+"], json!(3))).await.is_empty(),
        "case"
    );
    assert_eq!(keys(eq(&["weird", "a+"], json!(7))).await, ["p4"]);
    let prefix = JsonQuery::starts_with(status("git://unfurl.cloud/"), "div".to_string());
    assert_eq!(keys(prefix.expect("q")).await, ["p3"]);
    assert!(JsonQuery::new(tokens(&["weird", "a+"]), json!([1])).is_err());
}

/// A [`WILDCARD`] token steps into every member of an object and every
/// element of an array; the query matches if it matches at any of them, and
/// its negation if it matches at none. A `*` token is a member named `*`.
async fn wildcard_queries_match_any_member_or_element(sync: &SyncedRepo, _tmp: &TempDir) {
    use serde_json::json;
    use unfurl_git_sync::WILDCARD;
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let path = "/artifacts";
    let branch = |status: serde_json::Value| json!({"branches": {"main": {"status": status}}});
    for (key, record) in [
        (
            "w1",
            json!({"upstream_refs": {"r1": branch(json!("ahead")), "r2": branch(json!("behind"))}}),
        ),
        (
            "w2",
            json!({"upstream_refs": {"r1": {"branches": {
                "main": {"status": "diverged"}, "x": {"status": ["ahead"]}}}}}),
        ),
        ("w3", json!({"upstream_refs": {"*": branch(json!("even"))}})),
        ("w4", json!({"upstream_refs": [branch(json!("ahead"))]})),
        ("w5", json!({"upstream_refs": "ahead"})),
        ("w6", json!({"flags": {"a": true, "b": null, "n": 5}})),
    ] {
        sync.create_record(Some("cloudmap.yaml"), path, key, record, None, false)
            .await
            .expect("create");
    }
    let keys = |query: JsonQuery| async move {
        let query = RecordQuery::default().path(path).json_queries([query]);
        let found = sync.find_records(&query).await.expect("find");
        let mut keys: Vec<String> = found.into_iter().map(|r| r.key).collect();
        keys.sort();
        keys
    };
    let tokens = |path: &str| -> Vec<String> {
        path.split('/')
            .map(|t| if t == "+" { WILDCARD } else { t }.to_string())
            .collect()
    };
    let eq = |path: &str, value: serde_json::Value| JsonQuery::new(tokens(path), value).expect("q");
    let status = "upstream_refs/+/branches/+/status";

    assert_eq!(keys(eq(status, json!("ahead"))).await, ["w1", "w2", "w4"]);
    let not_ahead = keys(eq(status, json!("ahead")).negate()).await;
    assert!(
        not_ahead
            .iter()
            .all(|k| !["w1", "w2", "w4"].contains(&k.as_str()))
            && ["w3", "w5", "w6"]
                .iter()
                .all(|k| not_ahead.contains(&k.to_string())),
        "{not_ahead:?}"
    );
    let prefix = JsonQuery::starts_with(tokens(status), "div".to_string()).expect("q");
    assert_eq!(keys(prefix).await, ["w2"]);
    let exists = |path: &str| JsonQuery::exists(tokens(path)).expect("q");
    assert_eq!(
        keys(exists("upstream_refs/+/branches")).await,
        ["w1", "w2", "w3", "w4"]
    );
    assert_eq!(
        keys(exists("upstream_refs/+")).await,
        ["w1", "w2", "w3", "w4"]
    );
    assert_eq!(
        keys(eq("+", json!("ahead"))).await,
        ["w5"],
        "a top-level wildcard"
    );
    assert_eq!(keys(eq(status, json!("even"))).await, ["w3"]);
    assert_eq!(
        keys(eq("upstream_refs/*/branches/main/status", json!("even"))).await,
        ["w3"],
        "a `*` token is a member named `*`"
    );
    assert!(
        keys(eq("upstream_refs/*/branches/main/status", json!("ahead")))
            .await
            .is_empty()
    );
    for value in [json!(true), json!(null), json!(5)] {
        assert_eq!(keys(eq("flags/+", value.clone())).await, ["w6"], "{value}");
    }
    assert!(keys(eq("flags/+", json!(false))).await.is_empty());
    assert!(JsonQuery::new(tokens("flags/+"), json!(["a"])).is_err());
    assert!(JsonQuery::one_of(tokens("flags/+"), vec!["a".to_string()], None).is_err());
}
crud_test!(find_records_follow_walk);

/// The keys a walk from `init` along `paths` returns.
async fn followed_keys(
    sync: &SyncedRepo,
    init: &[unfurl_git_sync::Record],
    paths: &[&[&str]],
    exclude: Vec<i64>,
    since_version: Option<i64>,
) -> std::collections::BTreeSet<String> {
    let spec = unfurl_git_sync::FollowSpec {
        limit: 100,
        exclude,
        paths: Some(
            paths
                .iter()
                .map(|path| path.iter().map(|hop| hop.to_string()).collect())
                .collect(),
        ),
    };
    let followed = sync
        .follow_records_with(init, &spec, since_version, None)
        .await
        .expect("follow");
    followed.records.into_iter().map(|r| r.key).collect()
}

/// A path walk takes the relationship each hop names, as deep as the path
/// goes, resolving an alias at any hop, and passes through records it
/// doesn't return. The fixture's chain: odoo.git `contains` the template,
/// whose `references` name the OCI image by an alias. (They also name a
/// tag of unfurl-types, whose bare repository only a walk naming no
/// relationships takes.)
async fn follow_records_takes_paths(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let odoo = "git://unfurl.cloud/onecommons/blueprints/odoo.git";
    let ci = "git://unfurl.cloud/onecommons/blueprints/odoo.git#:.gitlab-ci.yml";
    let template = "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template";
    let oci = "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo";
    let keys = |keys: &[&str]| -> std::collections::BTreeSet<String> {
        keys.iter().map(|k| k.to_string()).collect()
    };
    let init = sync
        .find_records(&RecordQuery::default().path("/repositories").key(odoo))
        .await
        .expect("find");
    assert_eq!(init.len(), 1);

    // a bare label is one hop
    let one = followed_keys(sync, &init, &[&["contains"]], vec![], None).await;
    assert_eq!(one, keys(&[ci, template]));
    // two hops, the second through an alias; the path ends there
    let two = followed_keys(sync, &init, &[&["contains", "references"]], vec![], None).await;
    assert_eq!(two, keys(&[ci, template, oci]));
    // a path ending at the template doesn't stop another going on from it
    let both = &[&["contains"][..], &["contains", "references"][..]];
    let both = followed_keys(sync, &init, both, vec![], None).await;
    assert_eq!(both, two);

    // through a record the caller holds
    let held = sync
        .find_records(&RecordQuery::default().path("/artifacts").key(template))
        .await
        .expect("find");
    let held: Vec<i64> = held.iter().map(|r| r.id).collect();
    let past = followed_keys(sync, &init, &[&["contains", "references"]], held, None).await;
    assert_eq!(past, keys(&[ci, oci]));

    // through records unchanged since `since_version`, returning the one
    // that changed
    let all = sync
        .find_records(&RecordQuery::default())
        .await
        .expect("find");
    let since = all.iter().map(|r| r.version).max();
    let image = all.iter().find(|r| r.key == oci).expect("the OCI image");
    let mut json = image.json.clone();
    json["metadata"] = serde_json::json!({"title": "changed"});
    sync.update_record(Some(&image.file_path), "/artifacts", oci, json, None, false)
        .await
        .expect("update");
    let changed = followed_keys(sync, &init, &[&["contains", "references"]], vec![], since).await;
    assert_eq!(changed, keys(&[oci]));
}

crud_test!(follow_records_takes_paths);
crud_test!(facet_records);

/// A facet row's sample is its first records in the byte-wise order
/// `find_records` pages in; `missing` counts the records without a value
/// at a path -- missing, `[]` or `{}` -- under `None`; `path_keys` reads
/// several records at once.
async fn facet_samples_and_missing(sync: &SyncedRepo, _tmp: &TempDir) {
    use serde_json::json;
    use std::collections::{BTreeMap, BTreeSet};
    use unfurl_git_sync::{canonical_facet_key, FacetColumnRow, FacetPath, FacetSpec};

    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    for (key, value) in [
        ("a1", json!({"tags": ["x", "y"]})),
        ("a2", json!({"tags": ["x"]})),
        ("a3", json!({"tags": []})),
        ("a4", json!({})),
        ("a5", json!({"tags": null})),
        ("a6", json!({"tags": {}})),
        ("a7", json!({"tags": ["x"], "os": "linux"})),
        // byte-wise "Zeta" comes before "alpha", which a locale puts first
        ("alpha", json!({"tags": ["z"]})),
        ("Zeta", json!({"tags": ["z"]})),
    ] {
        sync.create_record(
            Some("cloudmap.yaml"),
            "/sampletest",
            key,
            value,
            None,
            false,
        )
        .await
        .expect("create");
    }
    let query = RecordQuery::default().path("/sampletest");
    let path = |tokens: &[&str]| {
        FacetPath::new(tokens.iter().map(|t| t.to_string()).collect(), false).expect("path")
    };
    let label = |value: &Option<serde_json::Value>| {
        value
            .as_ref()
            .map(canonical_facet_key)
            .unwrap_or_else(|| "<none>".to_string())
    };
    // each row by its group and member labels: its count and sample's keys
    type Cells = BTreeMap<Vec<String>, (i64, Vec<String>)>;
    let cells = |rows: &[FacetColumnRow]| -> Cells {
        rows.iter()
            .map(|row| {
                let mut at = vec![label(&row.group)];
                at.extend(row.members.iter().map(label));
                for (path, _) in &row.sample {
                    assert_eq!(path, "/sampletest");
                }
                let keys = row.sample.iter().map(|(_, key)| key.clone()).collect();
                (at, (row.count, keys))
            })
            .collect()
    };
    let expect = |rows: &[(&[&str], i64, &[&str])]| -> Cells {
        rows.iter()
            .map(|(at, n, keys)| {
                let at = at.iter().map(|s| s.to_string()).collect();
                (at, (*n, keys.iter().map(|k| k.to_string()).collect()))
            })
            .collect()
    };
    let facet = |columns: Vec<Vec<FacetPath>>, sample: Option<usize>, missing: bool| {
        let spec = FacetSpec {
            group: path(&["tags"]),
            columns,
            sample,
            missing,
        };
        let query = query.clone();
        async move { sync.facet_records(&query, &spec).await.expect("facet") }
    };

    let rows = facet(vec![], Some(2), false).await;
    assert_eq!(rows.total, 9);
    assert_eq!(
        cells(&rows.groups),
        expect(&[
            (&["null"], 1, &["a5"]),
            (&["x"], 3, &["a1", "a2"]),
            (&["y"], 1, &["a1"]),
            (&["z"], 2, &["Zeta", "alpha"]),
        ])
    );
    let rows = facet(vec![], Some(1), true).await;
    assert_eq!(
        cells(&rows.groups),
        expect(&[
            (&["<none>"], 3, &["a3"]),
            (&["null"], 1, &["a5"]),
            (&["x"], 3, &["a1"]),
            (&["y"], 1, &["a1"]),
            (&["z"], 2, &["Zeta"]),
        ]),
        "missing: a missing path, [] and {{}}, but not null"
    );
    let rows = facet(vec![vec![path(&["os"])]], Some(1), true).await;
    assert_eq!(
        cells(&rows.columns[0]),
        expect(&[
            (&["<none>", "<none>"], 3, &["a3"]),
            (&["null", "<none>"], 1, &["a5"]),
            (&["x", "<none>"], 2, &["a1"]),
            (&["x", "linux"], 1, &["a7"]),
            (&["y", "<none>"], 1, &["a1"]),
            (&["z", "<none>"], 2, &["Zeta"]),
        ])
    );
    // without `sample`, counts alone; without `missing`, a record missing
    // a member is left out of the column
    let both = || vec![vec![path(&["tags"]), path(&["os"])]];
    let rows = facet(both(), None, false).await;
    assert_eq!(
        cells(&rows.columns[0]),
        expect(&[(&["x", "x", "linux"], 1, &[])])
    );
    let rows = facet(both(), None, true).await;
    assert_eq!(
        cells(&rows.columns[0])
            .into_iter()
            .filter(|(at, _)| at[0] == "x")
            .collect::<Cells>(),
        expect(&[
            (&["x", "x", "<none>"], 2, &[]),
            (&["x", "x", "linux"], 1, &[]),
            (&["x", "y", "<none>"], 1, &[]),
        ])
    );

    let found = |pairs: &[(&str, &str)]| {
        let query = RecordQuery::default()
            .path_keys(pairs.iter().map(|(p, k)| (p.to_string(), k.to_string())));
        async move {
            sync.find_records(&query)
                .await
                .expect("find")
                .into_iter()
                .map(|r| r.key)
                .collect::<BTreeSet<_>>()
        }
    };
    assert_eq!(
        found(&[
            ("/sampletest", "a1"),
            ("/sampletest", "a4"),
            ("/sampletest", "nope"),
            ("/other", "a2"),
        ])
        .await,
        BTreeSet::from(["a1".to_string(), "a4".to_string()])
    );
    assert!(found(&[]).await.is_empty(), "no pairs, no records");
}

crud_test!(facet_samples_and_missing);
async fn find_records_json_query(sync: &SyncedRepo, _tmp: &TempDir) {
    // A `JsonQuery` is pushed into the SQL WHERE clause. The same predicate has
    // to mean the same thing on both backends, which is what running this test
    // under `crud_test!` checks: sqlite uses `json_each`, postgres the `@?`
    // jsonpath operator (in lax mode, so `[*]` covers arrays and scalars
    // alike).
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    let find = |tokens: Vec<&str>, value: serde_json::Value| {
        let q = JsonQuery::new(tokens.into_iter().map(str::to_string).collect(), value)
            .expect("valid query");
        async move {
            sync.find_records(&RecordQuery::default().json_queries(vec![q]))
                .await
                .expect("json query")
        }
    };

    // An array: `metadata/topics` contains the value.
    let hits = find(
        vec!["metadata", "topics"],
        serde_json::json!("documentation"),
    )
    .await;
    assert_eq!(
        hits.iter().map(|r| r.key.as_str()).collect::<Vec<_>>(),
        vec!["git://unfurl.cloud/onecommons/std.git"],
        "array contains"
    );

    // A scalar at the same shape of path: `metadata/homepage_url` equals it.
    let hits = find(
        vec!["metadata", "homepage_url"],
        serde_json::json!("https://unfurl.cloud/feb20a/dashboard"),
    )
    .await;
    assert_eq!(
        hits.iter().map(|r| r.key.as_str()).collect::<Vec<_>>(),
        vec!["git://unfurl.cloud/feb20a/dashboard.git"],
        "scalar equals"
    );

    // A member of an object is addressed by putting its key in the path --
    // `branches` maps a branch name to a sha. Searching the object's *values*
    // (a `.*` jsonpath) isn't supported: postgres can't serve it from a GIN
    // index, so neither backend does it.
    let hits = find(
        vec!["branches", "main"],
        serde_json::json!("4551885dfab39991cfdb958cb79fcb6aa282481d"),
    )
    .await;
    assert_eq!(
        hits.iter().map(|r| r.key.as_str()).collect::<Vec<_>>(),
        vec!["git://unfurl.cloud/feb20a/dashboard.git"],
        "member addressed by key"
    );
    assert!(
        find(
            vec!["branches"],
            serde_json::json!("4551885dfab39991cfdb958cb79fcb6aa282481d"),
        )
        .await
        .is_empty(),
        "the object itself doesn't match one of its members"
    );

    // An array of strings.
    let hits = find(vec!["metadata", "topics"], serde_json::json!("library")).await;
    assert!(
        hits.iter()
            .any(|r| r.key == "git://unfurl.cloud/onecommons/std.git"),
        "array of topics: {:?}",
        hits.iter().map(|r| &r.key).collect::<Vec<_>>()
    );

    // An array *literal* is an exact match rather than a containment test:
    // same elements, same order. The fixture's std.git has
    // `metadata/topics: [documentation, library]`.
    let std_repo = "git://unfurl.cloud/onecommons/std.git";
    let hits = find(
        vec!["metadata", "topics"],
        serde_json::json!(["documentation", "library"]),
    )
    .await;
    assert_eq!(
        hits.iter().map(|r| r.key.as_str()).collect::<Vec<_>>(),
        vec![std_repo],
        "exact array"
    );
    // a subset isn't equal...
    assert!(
        find(vec!["metadata", "topics"], serde_json::json!(["library"]))
            .await
            .is_empty(),
        "a subset is not an exact match"
    );
    // ...nor is the same set in a different order
    assert!(
        find(
            vec!["metadata", "topics"],
            serde_json::json!(["library", "documentation"]),
        )
        .await
        .is_empty(),
        "element order matters"
    );
    // while a scalar still means "contains"
    let hits = find(vec!["metadata", "topics"], serde_json::json!("library")).await;
    assert_eq!(
        hits.iter().map(|r| r.key.as_str()).collect::<Vec<_>>(),
        vec![std_repo],
        "scalar still means contains"
    );

    // `^=` (a `StartsWith` query) matches a string prefix, and -- like the
    // scalar `=` form -- any element of an array at the path.
    let prefix = |tokens: Vec<&str>, value: &str| {
        let q = JsonQuery::starts_with(
            tokens.into_iter().map(str::to_string).collect(),
            value.to_string(),
        )
        .expect("valid prefix query");
        async move {
            sync.find_records(&RecordQuery::default().json_queries(vec![q]))
                .await
                .expect("prefix query")
        }
    };
    let hits = prefix(
        vec!["metadata", "homepage_url"],
        "https://unfurl.cloud/feb20a",
    )
    .await;
    assert_eq!(
        hits.iter().map(|r| r.key.as_str()).collect::<Vec<_>>(),
        vec!["git://unfurl.cloud/feb20a/dashboard.git"],
        "prefix of a scalar"
    );
    let hits = prefix(vec!["metadata", "topics"], "doc").await;
    assert_eq!(
        hits.iter().map(|r| r.key.as_str()).collect::<Vec<_>>(),
        vec![std_repo],
        "prefix of an array element"
    );
    assert!(
        prefix(vec!["metadata", "homepage_url"], "https://nope")
            .await
            .is_empty(),
        "a prefix that matches nothing"
    );
    assert!(
        prefix(vec!["metadata", "homepage_url"], "HTTPS://unfurl.cloud")
            .await
            .is_empty(),
        "a prefix matches case and all, as postgres' `starts with` does"
    );
    // A number never matches a prefix: sqlite would compare it as text
    // without the clause's `jq.type = 'text'` guard, postgres' `starts with`
    // is string-only.
    assert!(
        prefix(vec!["metadata", "version"], "0.").await.is_empty(),
        "a number is not a string with that prefix"
    );
    // "%" and "_" are literal, not wildcards.
    assert!(
        prefix(vec!["metadata", "homepage_url"], "https://%")
            .await
            .is_empty(),
        "LIKE metacharacters in the prefix are escaped"
    );

    // A bare path (no value) is an existence test. Both backends count a
    // `null` and an empty container as present -- only a path that doesn't
    // resolve is absent.
    let exists = |tokens: Vec<&str>| {
        let q = JsonQuery::exists(tokens.into_iter().map(str::to_string).collect())
            .expect("valid existence query");
        async move {
            sync.find_records(&RecordQuery::default().json_queries(vec![q]))
                .await
                .expect("existence query")
        }
    };
    assert_eq!(
        exists(vec!["metadata", "topics"])
            .await
            .iter()
            .map(|r| r.key.as_str())
            .collect::<Vec<_>>(),
        vec![std_repo],
        "only std.git has metadata/topics"
    );
    // `contains` holds null-valued members, so the path resolves to a null
    assert!(
        !exists(vec!["contains"]).await.is_empty(),
        "a null-valued member still exists"
    );
    assert!(
        exists(vec!["metadata", "no_such_field"]).await.is_empty(),
        "a path that doesn't resolve"
    );
    // a source: postgres serves it from the index over the sources map's
    // keys, sqlite the same way as any other path
    let source =
        "git://github.com/onecommons/unfurl.git#:unfurl/cloudmap/oci.py#OCIArtifactAnalyzer";
    assert_eq!(
        exists(vec!["metadata", "discovery", "sources", source])
            .await
            .iter()
            .map(|r| r.key.as_str())
            .collect::<Vec<_>>(),
        vec!["pkg:oci/odoo?repository_url=docker.io/bitnami/odoo"],
        "the record with that source"
    );
    assert!(
        exists(vec![
            "metadata",
            "discovery",
            "sources",
            "https://elsewhere/"
        ])
        .await
        .is_empty(),
        "no record has that source"
    );

    // An object literal is rejected: postgres compares objects structurally
    // and sqlite by rendered text, so the backends would disagree.
    assert!(JsonQuery::new(
        vec!["metadata".to_string()],
        serde_json::json!({"title": "x"}),
    )
    .is_err());

    // A value that isn't there matches nothing, and neither does a path that
    // doesn't resolve.
    assert!(find(
        vec!["metadata", "homepage_url"],
        serde_json::json!("https://nope.example.com")
    )
    .await
    .is_empty());
    assert!(
        find(vec!["metadata", "nope", "deeper"], serde_json::json!("x"))
            .await
            .is_empty()
    );

    // Types are compared as JSON: the string "1" is not the number 1.
    let numeric = find(vec!["metadata", "version"], serde_json::json!(1)).await;
    let stringy = find(vec!["metadata", "version"], serde_json::json!("1")).await;
    assert_eq!(
        numeric.len(),
        0,
        "fixture has no numeric version 1: {:?}",
        numeric.iter().map(|r| &r.key).collect::<Vec<_>>()
    );
    assert_eq!(stringy.len(), 0);

    // Multiple queries AND together — every one must match. The
    // discriminating case: two filters that each match a record on
    // their own but never the same record must yield nothing (an OR,
    // or applying only the first clause, would return records).
    let find_all = |queries: Vec<(Vec<&str>, serde_json::Value)>| {
        let qs: Vec<JsonQuery> = queries
            .into_iter()
            .map(|(tokens, value)| {
                JsonQuery::new(tokens.into_iter().map(str::to_string).collect(), value)
                    .expect("valid query")
            })
            .collect();
        async move {
            sync.find_records(&RecordQuery::default().json_queries(qs))
                .await
                .expect("anded queries")
        }
    };
    let hits = find_all(vec![
        (vec!["private"], serde_json::json!(true)),
        (
            vec!["branches", "main"],
            serde_json::json!("4551885dfab39991cfdb958cb79fcb6aa282481d"),
        ),
    ])
    .await;
    assert_eq!(
        hits.iter().map(|r| r.key.as_str()).collect::<Vec<_>>(),
        vec!["git://unfurl.cloud/feb20a/dashboard.git"],
        "both filters hold for the dashboard repo"
    );
    assert!(
        find_all(vec![
            (vec!["private"], serde_json::json!(true)),
            (
                vec!["metadata", "homepage_url"],
                serde_json::json!("https://unfurl.cloud/onecommons/blueprints/odoo"),
            ),
        ])
        .await
        .is_empty(),
        "each filter matches a record, but no record matches both"
    );
}

crud_test!(find_records_json_query);

/// A `NotEquals` query matches exactly the records its `Equals` twin
/// doesn't, those without the path among them, and `json_any` ORs a group's
/// queries and ANDs the groups, in a find and a facet alike.
async fn find_records_not_equals_and_any(sync: &SyncedRepo, _tmp: &TempDir) {
    use serde_json::json;
    use std::collections::BTreeSet;
    use unfurl_git_sync::{FacetPath, FacetSpec};

    let source = "https://example.com/grid-source";
    let grid = [
        ("missing", json!({"grid": true})),
        ("null", json!({"grid": true, "tags": null})),
        ("empty", json!({"grid": true, "tags": []})),
        ("a", json!({"grid": true, "tags": ["a"]})),
        ("ab", json!({"grid": true, "tags": ["a", "b"]})),
        (
            "b",
            json!({"grid": true, "tags": ["b"],
                   "metadata": {"discovery": {"sources": {source: {}}}}}),
        ),
        ("string-a", json!({"grid": true, "tags": "a"})),
        ("string-[]", json!({"grid": true, "tags": "[]"})),
    ];
    for (key, value) in grid {
        sync.create_record(Some("cloudmap.yaml"), "/artifacts", key, value, None, false)
            .await
            .expect("create");
    }
    let tags = || vec!["tags".to_string()];
    let in_grid = || JsonQuery::new(vec!["grid".to_string()], json!(true)).expect("query");
    let keys = |groups: Vec<Vec<JsonQuery>>| async move {
        sync.find_records(
            &RecordQuery::default()
                .json_queries([in_grid()])
                .json_any(groups),
        )
        .await
        .expect("find")
        .into_iter()
        .map(|r| r.key)
        .collect::<BTreeSet<_>>()
    };
    let set = |names: &[&str]| names.iter().map(|n| n.to_string()).collect::<BTreeSet<_>>();
    let all = set(&[
        "missing",
        "null",
        "empty",
        "a",
        "ab",
        "b",
        "string-a",
        "string-[]",
    ]);
    let ne = |value: serde_json::Value| JsonQuery::not_equals(tags(), value).expect("query");
    let eq = |value: serde_json::Value| JsonQuery::new(tags(), value).expect("query");

    for value in [json!("a"), json!([]), json!(null), json!(["a"])] {
        let equal = keys(vec![vec![eq(value.clone())]]).await;
        let unequal = keys(vec![vec![ne(value.clone())]]).await;
        assert!(
            equal.is_disjoint(&unequal),
            "{value}: {equal:?} {unequal:?}"
        );
        assert_eq!(&equal | &unequal, all, "{value}");
    }
    assert_eq!(
        keys(vec![vec![ne(json!("a"))]]).await,
        set(&["missing", "null", "empty", "b", "string-[]"]),
        "!= a leaves out a value or an array holding it"
    );
    // the string "[]" isn't the empty array, on either backend
    assert_eq!(keys(vec![vec![eq(json!([]))]]).await, set(&["empty"]));

    let source_tokens = ["metadata", "discovery", "sources", source].map(str::to_string);
    let has_source = || JsonQuery::exists(source_tokens.to_vec()).expect("query");
    assert_eq!(
        keys(vec![vec![eq(json!("a")), eq(json!(null))]]).await,
        set(&["null", "a", "ab", "string-a"]),
        "a group ORs its queries"
    );
    assert_eq!(
        keys(vec![
            vec![eq(json!("b")), eq(json!(null))],
            vec![ne(json!("a")), has_source()]
        ])
        .await,
        set(&["null", "b"]),
        "the groups AND together"
    );
    assert_eq!(
        keys(vec![vec![has_source(), eq(json!(["a"]))]]).await,
        set(&["a", "b"]),
        "the sources index and an exact array inside a group"
    );
    assert!(keys(vec![vec![]]).await.is_empty(), "an empty group");

    let missing = |tokens: Vec<String>| JsonQuery::missing(tokens).expect("query");
    let present = keys(vec![vec![JsonQuery::exists(tags()).expect("query")]]).await;
    let absent = keys(vec![vec![missing(tags())]]).await;
    assert_eq!(absent, set(&["missing"]), "a null or an empty list exists");
    assert!(present.is_disjoint(&absent));
    assert_eq!(&present | &absent, all);
    assert_eq!(
        keys(vec![vec![missing(tags()), eq(json!([]))]]).await,
        set(&["missing", "empty"]),
        "no tags, or an empty list"
    );
    assert_eq!(
        keys(vec![vec![missing(source_tokens.to_vec())]]).await,
        &all - &set(&["b"]),
        "a missing source"
    );
    // a source sits in the sources map itself, not behind an array, on
    // Postgres too, whose lax jsonpath would walk through one
    sync.create_record(
        Some("cloudmap.yaml"),
        "/artifacts",
        "nested-source",
        json!({"nested": true, "metadata": [{"discovery": {"sources": {source: {}}}}]}),
        None,
        false,
    )
    .await
    .expect("create");
    let nested = JsonQuery::new(vec!["nested".to_string()], json!(true)).expect("query");
    let hits = sync
        .find_records(
            &RecordQuery::default().json_queries([nested, missing(source_tokens.to_vec())]),
        )
        .await
        .expect("find");
    assert_eq!(hits.len(), 1, "an array in the path holds no source");

    // a facet binds its own values around the filter's
    let spec = FacetSpec {
        group: FacetPath::new(tags(), false).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let query = RecordQuery::default()
        .json_queries([in_grid(), ne(json!([]))])
        .json_any([vec![eq(json!("a")), has_source()]]);
    let rows = sync.facet_records(&query, &spec).await.expect("facet");
    assert_eq!(rows.total, 4, "a, ab, b and string-a");
}

crud_test!(find_records_not_equals_and_any);

/// An `In` query with [`TypeClosure`] matches a string, an array element or
/// an object key at the path that is one of its names or, walking the
/// `/types` records' `extends` transitively, a subtype or a supertype of
/// one. A name without a record is itself only, and a cycle ends.
async fn find_records_by_type_closure(sync: &SyncedRepo, _tmp: &TempDir) {
    type_closure_cases(sync, true).await;
}

/// The same closure from `extends` lists without the type itself, as an
/// analyzer records them now: a root type then has no edges at all.
async fn find_records_by_type_closure_of_ancestors(sync: &SyncedRepo, _tmp: &TempDir) {
    type_closure_cases(sync, false).await;
}

async fn type_closure_cases(sync: &SyncedRepo, self_first: bool) {
    use serde_json::json;
    use std::collections::{BTreeMap, BTreeSet};
    use unfurl_git_sync::{FacetPath, FacetSpec, TypeClosure};

    let types: [(&str, &[&str]); 5] = [
        ("Top", &[]),
        ("Mid", &["Top"]),
        // not flattened: Leaf reaches Top through Mid
        ("Leaf", &["Mid"]),
        ("Cyc1", &["Cyc2"]),
        ("Cyc2", &["Cyc1"]),
    ];
    for (name, ancestors) in types {
        let own = if self_first && !name.starts_with("Cyc") {
            vec![name]
        } else {
            vec![]
        };
        let extends: Vec<&str> = own.into_iter().chain(ancestors.iter().copied()).collect();
        sync.upsert_record(
            Some("cloudmap.yaml"),
            "/types",
            name,
            json!({ "name": name, "extends": extends }),
            None,
            false,
        )
        .await
        .expect("type");
    }
    let things = [
        ("string", json!({"type": {"Leaf": {}}, "reqs": "Mid"})),
        ("array", json!({"reqs": ["Leaf", 3]})),
        ("object", json!({"reqs": {"Top": null}})),
        ("nested", json!({"reqs": [{"Mid": 1}]})),
        ("number", json!({"reqs": 5})),
        ("missing", json!({})),
        ("unknown", json!({"reqs": {"Nowhere": null}})),
        ("cycle", json!({"reqs": "Cyc1"})),
        ("scalar", json!("Mid")),
        ("root", json!({"type": {"Top": {}}})),
    ];
    for (key, value) in things {
        sync.create_record(Some("cloudmap.yaml"), "/things", key, value, None, false)
            .await
            .expect("create");
    }
    let term = |names: &[&str], direction: TypeClosure| {
        let names = names.iter().map(|n| n.to_string()).collect();
        JsonQuery::one_of(vec!["reqs".to_string()], names, Some(direction)).expect("query")
    };
    let keys = |query: RecordQuery| async move {
        sync.find_records(&query.path("/things"))
            .await
            .expect("find")
            .into_iter()
            .map(|r| r.key)
            .collect::<BTreeSet<_>>()
    };
    let with = |jq: JsonQuery| RecordQuery::default().json_queries([jq]);
    let set = |names: &[&str]| names.iter().map(|n| n.to_string()).collect::<BTreeSet<_>>();
    use TypeClosure::{Subtypes, Supertypes};

    let cases: [(&[&str], TypeClosure, &[&str], &str); 8] = [
        (&["Mid"], Subtypes, &["string", "array"], "Mid and Leaf"),
        (
            &["Top"],
            Subtypes,
            &["string", "array", "object"],
            "the whole tree",
        ),
        (&["Mid"], Supertypes, &["string", "object"], "Mid and Top"),
        (
            &["Leaf"],
            Supertypes,
            &["string", "array", "object"],
            "through Mid",
        ),
        (
            &["Nowhere"],
            Supertypes,
            &["unknown"],
            "a name without a record",
        ),
        (&["Cyc2"], Subtypes, &["cycle"], "a cycle ends"),
        (&["Cyc1"], Supertypes, &["cycle"], "a cycle ends"),
        (
            &["Leaf", "Nowhere"],
            Subtypes,
            &["array", "unknown"],
            "any of the names",
        ),
    ];
    let all = keys(RecordQuery::default()).await;
    for (names, direction, expected, why) in cases {
        let found = keys(with(term(names, direction))).await;
        assert_eq!(found, set(expected), "{names:?} {direction:?}: {why}");
        let opposite = keys(with(term(names, direction).negate())).await;
        assert_eq!(opposite, &all - &found, "{names:?} {direction:?} negated");
    }

    // the term expands whether or not `type_names` does
    let own_type_mid = RecordQuery::default().type_names(["Mid"]);
    let query = own_type_mid
        .clone()
        .json_queries([term(&["Top"], Subtypes)]);
    assert!(
        keys(query.clone()).await.is_empty(),
        "no record is exactly a Mid"
    );
    assert_eq!(keys(query.subtypes(true)).await, set(&["string"]));
    assert_eq!(
        keys(RecordQuery::default().type_names(["Top"]).subtypes(true)).await,
        set(&["root", "string"]),
        "type= matches the type itself and its subtypes"
    );
    assert_eq!(
        keys(RecordQuery::default().json_any([vec![term(&["Mid"], Supertypes)]])).await,
        set(&["string", "object"]),
        "inside a group"
    );

    let spec = FacetSpec {
        group: FacetPath::new(vec!["reqs".to_string()], false).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let rows = sync
        .facet_records(&with(term(&["Top"], Subtypes)).path("/things"), &spec)
        .await
        .expect("facet");
    assert_eq!(rows.total, 3, "a facet expands the term too");

    // the rollup puts a record in its own type's bucket even when that type
    // has no `extends` edges
    let by_type = FacetSpec {
        group: FacetPath::new(vec!["type".to_string()], true).expect("path"),
        columns: vec![],
        sample: None,
        missing: false,
    };
    let rows = sync
        .facet_records(&RecordQuery::default().path("/things"), &by_type)
        .await
        .expect("facet by type");
    let counts: BTreeMap<String, i64> = rows.groups.iter().map(common::group_count).collect();
    let expected: BTreeMap<String, i64> = [("Leaf", 1), ("Mid", 1), ("Top", 2)]
        .into_iter()
        .map(|(name, n)| (name.to_string(), n))
        .collect();
    assert_eq!(counts, expected);
}

crud_test!(find_records_by_type_closure);
crud_test!(find_records_by_type_closure_of_ancestors);
crud_test!(find_records_type_filter);
crud_test!(pending_token_distinguishes_concurrent_updates);
crud_test!(pending_token_survives_commit_roll_forward);
crud_test!(list_changes_pending_only);
crud_test!(list_changes_since_version);
crud_test!(a_save_back_to_head_keeps_an_uncommitted_comment);
crud_test!(default_file_path_set_on_first_update);
crud_test!(crud_with_none_file_path_resolves_existing);
crud_test!(crud_with_none_file_path_uses_default_for_new);
crud_test!(crud_none_file_path_no_default_returns_not_found);
crud_test!(apply_batch_atomic_success);
crud_test!(apply_batch_checked_validates_records);
crud_test!(apply_batch_atomic_conflict_rolls_back);
crud_test!(apply_batch_non_atomic_partial);
crud_test!(find_records_paging);
crud_test!(rescan_keeps_pending_edits);
crud_test!(find_records_paging_is_byte_ordered);

/// A float Postgres's jsonb gives back as an integer (1e16 as
/// 10000000000000000) is the same value: a write over it, alone or in a
/// batch, doesn't find the draft it read changed.
async fn a_large_float_is_the_value_jsonb_gives_back(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let float = |name: &str| serde_json::json!({ "name": name, "stars": 1e16 });
    let key = "git://example.com/float.git";
    for name in ["first", "second"] {
        sync.upsert_record(
            Some("cloudmap.yaml"),
            "/repositories",
            key,
            float(name),
            None,
            false,
        )
        .await
        .expect("upsert");
    }
    let ops = ["third", "fourth"]
        .map(|name| BatchOp::Upsert {
            file_path: Some("cloudmap.yaml".into()),
            path: "/repositories".into(),
            key: key.into(),
            json: float(name),
            expected: None,
            resolve: false,
        })
        .to_vec();
    let outcome = sync.apply_batch(ops, true, None).await.expect("batch");
    assert_eq!(outcome.applied.len(), 2, "{:?}", outcome.failed);
    sync.delete_record(Some("cloudmap.yaml"), "/repositories", key, None, false)
        .await
        .expect("delete");
}
crud_test!(a_large_float_is_the_value_jsonb_gives_back);

/// The `COLLATE "C"` guard, run against a column that is *not* C-collated.
///
/// `find_records_paging_is_byte_ordered` above can't catch a missing
/// `COLLATE "C"` on its own: it only discriminates when the database's
/// default collation is locale-based, and a test database is usually
/// created with `C`. So force the adverse condition -- retype the two
/// ordering columns to a locale collation, under which "e-acute" sorts
/// *before* "z" -- and check the query still returns byte order.
#[cfg(feature = "postgres")]
#[tokio::test]
async fn find_records_paging_overrides_a_locale_column_collation() {
    use sqlx::Executor as _;

    let Some((sync, tmp, scope)) = pg_fixture().await else {
        eprintln!("skip: UNFURL_TEST_PG_URL not set");
        return;
    };
    let DbConfig::Postgres { url, .. } = scope.db_config() else {
        unreachable!("pg_fixture yields a postgres config")
    };
    let pool = sqlx::PgPool::connect(&url).await.expect("connect");
    // Servers without this locale can't run the check; skip rather than fail.
    let has_locale: bool = sqlx::query_scalar(
        "SELECT EXISTS (SELECT 1 FROM pg_collation WHERE collname = 'en_US.UTF-8')",
    )
    .fetch_one(&pool)
    .await
    .expect("collation probe");
    if !has_locale {
        eprintln!("skip: server has no en_US.UTF-8 collation");
        drop(sync);
        drop(tmp);
        scope.teardown().await;
        return;
    }
    pool.execute(
        "ALTER TABLE record \
         ALTER COLUMN path TYPE text COLLATE \"en_US.UTF-8\", \
         ALTER COLUMN key TYPE text COLLATE \"en_US.UTF-8\"",
    )
    .await
    .expect("retype columns to a locale collation");
    // scanned only now, so no plan cached over the old types is reused
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");

    for key in ["z-repo", "\u{e9}-repo"] {
        sync.create_record(
            Some("cloudmap.yaml"),
            "/repositories",
            key,
            serde_json::json!({"name": key}),
            None,
            false,
        )
        .await
        .expect("create");
    }

    let rows = sync
        .find_records(&RecordQuery::default().path("/repositories"))
        .await
        .expect("find");
    let keys: Vec<&str> = rows.iter().map(|r| r.key.as_str()).collect();
    let z = keys.iter().position(|k| *k == "z-repo").expect("z-repo");
    let e = keys
        .iter()
        .position(|k| *k == "\u{e9}-repo")
        .expect("e-repo");
    assert!(
        z < e,
        "the query must impose byte order even on locale-collated columns: {keys:?}"
    );

    // And the cursor agrees, so a token minted by sqlite or python resumes
    // in the same place here.
    let after = Some(unfurl_git_sync::Cursor::new("/repositories", "z-repo"));
    let rest = sync
        .find_records(&{
            let mut query = RecordQuery::default().path("/repositories");
            query.after = after;
            query
        })
        .await
        .expect("after z");
    assert_eq!(
        rest.iter().map(|r| r.key.as_str()).collect::<Vec<_>>(),
        vec!["\u{e9}-repo"]
    );

    drop(sync);
    drop(tmp);
    scope.teardown().await;
}
crud_test!(find_records_reports_tombstones);

async fn resync_deletes_missing_records(sync: &SyncedRepo, tmp: &TempDir) {
    let stats = sync
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    assert!(stats.records_upserted >= 5, "stats: {stats:?}");
    assert_eq!(stats.records_deleted, 0, "stats: {stats:?}");

    // Remove one repository from the file on disk and re-sync: the
    // vanished record must be hard-deleted, everything else kept.
    let removed_key = "git://unfurl.cloud/feb20a/dashboard.git";
    let kept_key = "git://unfurl.cloud/onecommons/std.git";
    let cloudmap_path = tmp.path().join("cloudmap.yaml");
    let text = std::fs::read_to_string(&cloudmap_path).expect("read cloudmap");
    let mut value: serde_json::Value = serde_saphyr::from_str(&text).expect("parse yaml");
    value
        .get_mut("repositories")
        .and_then(|v| v.as_object_mut())
        .expect("repositories section")
        .remove(removed_key)
        .expect("fixture contains the repository");
    std::fs::write(
        &cloudmap_path,
        serde_saphyr::to_string(&value).expect("emit yaml"),
    )
    .expect("write cloudmap");

    let stats = sync
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("re-sync");
    assert_eq!(stats.records_deleted, 1, "stats: {stats:?}");
    assert!(sync
        .get_record("cloudmap.yaml", "/repositories", removed_key)
        .await
        .expect("get removed")
        .is_none());
    assert!(sync
        .get_record("cloudmap.yaml", "/repositories", kept_key)
        .await
        .expect("get kept")
        .is_some());
}
crud_test!(resync_deletes_missing_records);

// ---------------------------------------------------------------------------
// origin normalization
// ---------------------------------------------------------------------------
//
// These need two `SyncedRepo` handles sharing one database, so they use a
// file-backed sqlite rather than the `:memory:` fixture, and run once
// instead of through `crud_test!`.

/// One repository reached two ways is one worktree, not two.
#[tokio::test]
async fn url_spellings_resolve_to_one_worktree() {
    let (tmp, db) = file_backed_fixture().await;
    git(
        tmp.path(),
        &[
            "remote",
            "add",
            "origin",
            "https://unfurl.cloud/onecommons/cloudmap.git",
        ],
    );

    let https = open_at(tmp.path(), &db).await;
    https
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("sync");
    https
        .upsert_record(
            Some("cloudmap.yaml"),
            "/repositories",
            "shared",
            serde_json::json!({"name": "shared"}),
            None,
            false,
        )
        .await
        .expect("write");
    drop(https);

    // The same person switching their remote to ssh for key auth is the
    // everyday trigger: it must not strand the records or restart the
    // version counter.
    git(
        tmp.path(),
        &[
            "remote",
            "set-url",
            "origin",
            "ssh://git@unfurl.cloud/onecommons/cloudmap.git",
        ],
    );
    let ssh = open_at(tmp.path(), &db).await;
    let found = ssh
        .get_record("cloudmap.yaml", "/repositories", "shared")
        .await
        .expect("get")
        .expect("the https handle's write belongs to this worktree too");
    assert_eq!(found.json["name"], "shared");

    let rows: Vec<(i64, String)> = sqlx::query_as("SELECT id, origin FROM worktree ORDER BY id")
        .fetch_all(&sqlx::SqlitePool::connect(&db).await.expect("connect"))
        .await
        .expect("query");
    assert_eq!(rows.len(), 1, "one repository, one row: {rows:?}");
    assert_eq!(rows[0].1, "unfurl.cloud/onecommons/cloudmap");
}

/// One database holds several worktrees, and a handle for one reads the
/// others by origin and branch -- without a checkout of them.
#[tokio::test]
async fn reads_other_worktrees_in_the_same_database() {
    let db_dir = tempfile::tempdir().expect("tempdir");
    let db = format!(
        "sqlite://{}?mode=rwc",
        db_dir.path().join("sync.db").display()
    );
    let mut checkouts = Vec::new();
    for origin in [
        "https://unfurl.cloud/org/a.git",
        "https://unfurl.cloud/org/b.git",
    ] {
        let tmp = tempfile::tempdir().expect("tempdir");
        common::init_repo_with_fixture(tmp.path()).await;
        git(tmp.path(), &["remote", "add", "origin", origin]);
        let sync = open_at(tmp.path(), &db).await;
        sync.update_from_working_dir(ScanOptions::default())
            .await
            .expect("sync");
        checkouts.push((sync, tmp));
    }
    let (a, b) = (&checkouts[0].0, &checkouts[1].0);
    let b_row = b.get_worktree().await.expect("worktree");
    let in_b = WorktreeFilter {
        // any spelling of the url, either form of the branch
        origin: Some("git@unfurl.cloud:org/b".into()),
        branch: Some(format!("refs/heads/{}", b_row.branch)),
        ids: None,
    };

    let ids = |rows: Vec<unfurl_git_sync::Worktree>| rows.iter().map(|w| w.id).collect::<Vec<_>>();
    assert_eq!(ids(a.worktrees(&in_b).await.expect("list")), [b_row.id]);
    assert_eq!(
        ids(a.worktrees(&WorktreeFilter::default()).await.expect("list")).len(),
        2
    );
    let elsewhere = WorktreeFilter {
        branch: Some("no-such-branch".into()),
        ..in_b.clone()
    };
    assert!(a.worktrees(&elsewhere).await.expect("list").is_empty());
    // and without a checkout, from the database alone
    let config = unfurl_git_sync::DbConfig::Sqlite { url: db.clone() };
    let bare = unfurl_git_sync::Db::connect(&config)
        .await
        .expect("connect");
    assert_eq!(ids(bare.worktrees(&in_b).await.expect("list")), [b_row.id]);

    b.upsert_record(
        Some("cloudmap.yaml"),
        "/repositories",
        "only-in-b",
        serde_json::json!({ "name": "only-in-b" }),
        None,
        false,
    )
    .await
    .expect("write");

    let only_in_b = RecordQuery::default().key("only-in-b");
    assert!(a.find_records(&only_in_b).await.expect("find").is_empty());
    let found = a
        .find_records(&only_in_b.worktrees(in_b.clone()))
        .await
        .expect("find");
    assert_eq!(found.len(), 1);
    assert_eq!(found[0].worktree_id, b_row.id);

    // the subtype expansion reads its types from the worktrees read too
    b.upsert_record(
        Some("cloudmap.yaml"),
        "/types",
        "test.Sub",
        serde_json::json!({ "name": "test.Sub", "extends": ["test.Top"] }),
        None,
        false,
    )
    .await
    .expect("write");
    b.create_record(
        Some("cloudmap.yaml"),
        "/subtypetest",
        "sub",
        serde_json::json!({ "type": { "test.Sub": {} } }),
        None,
        false,
    )
    .await
    .expect("write");
    a.create_record(
        Some("cloudmap.yaml"),
        "/subtypetest",
        "sub",
        serde_json::json!({ "type": { "test.Sub": {} } }),
        None,
        false,
    )
    .await
    .expect("write");
    let top = |worktrees: Option<WorktreeFilter>| {
        let mut query = RecordQuery::default()
            .type_names(vec!["test.Top"])
            .subtypes(true);
        query.worktrees = worktrees;
        query
    };
    let in_b_found = a
        .find_records(&top(Some(in_b.clone())))
        .await
        .expect("find");
    assert_eq!(in_b_found.len(), 1);
    assert_eq!(in_b_found[0].worktree_id, b_row.id);
    assert!(a.find_records(&top(None)).await.expect("find").is_empty());
    // as does a type term's
    let top_term = |worktrees: Option<WorktreeFilter>| {
        let term = JsonQuery::one_of(
            vec!["type".to_string()],
            vec!["test.Top".to_string()],
            Some(unfurl_git_sync::TypeClosure::Subtypes),
        )
        .expect("query");
        let mut query = RecordQuery::default().json_queries([term]);
        query.worktrees = worktrees;
        query
    };
    let in_b_found = a
        .find_records(&top_term(Some(in_b.clone())))
        .await
        .expect("find");
    assert_eq!(in_b_found.len(), 1);
    assert_eq!(in_b_found[0].worktree_id, b_row.id);
    assert!(a
        .find_records(&top_term(None))
        .await
        .expect("find")
        .is_empty());

    // both checkouts hold the fixture, so every worktree has this record
    let odoo = RecordQuery::default()
        .path("/repositories")
        .key("git://unfurl.cloud/onecommons/blueprints/odoo.git");
    let everywhere = a
        .find_records(&odoo.clone().worktrees(WorktreeFilter::default()))
        .await
        .expect("find");
    let mut worktree_ids: Vec<i64> = everywhere.iter().map(|r| r.worktree_id).collect();
    worktree_ids.sort();
    assert_eq!(worktree_ids, [a.worktree_id(), b_row.id]);

    // the follow walk stays in the worktrees read
    let (initial, followed) = a
        .find_records_follow(&odoo.worktrees(in_b), 10, Vec::new())
        .await
        .expect("follow");
    assert_eq!(initial.len(), 1);
    assert!(!followed.is_empty());
    assert!(
        followed.iter().all(|r| r.worktree_id == b_row.id),
        "{followed:?}"
    );
}

/// Two files holding the same `(path, key)` are two records, and paging
/// must return both.
async fn paging_spans_duplicate_keys_across_files(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    // The same key in two files. The unique index is per
    // (worktree, file, path, key), so this is legal storage even though
    // the cloudmap document model would collapse the pair.
    let dup = "git://example.com/same-key.git";
    for file in ["cloudmap.yaml", "second.yaml"] {
        sync.upsert_record(
            Some(file),
            "/repositories",
            dup,
            serde_json::json!({"name": file}),
            None,
            false,
        )
        .await
        .expect("write");
    }

    // Walk one at a time, so a page boundary lands inside the pair --
    // the case a `(path, key)` cursor silently skips.
    let mut seen: Vec<(String, String)> = Vec::new();
    let mut after: Option<unfurl_git_sync::Cursor> = None;
    for _ in 0..50 {
        let page = sync
            .find_records(&{
                let mut query = RecordQuery::default().path("/repositories").limit(1);
                query.after = after.clone();
                query
            })
            .await
            .expect("page");
        let Some(last) = page.last() else { break };
        after = Some(unfurl_git_sync::Cursor {
            path: last.path.clone(),
            key: last.key.clone(),
            file_path: Some(last.file_path.clone()),
            worktree_id: Some(last.worktree_id),
        });
        seen.extend(page.iter().map(|r| (r.file_path.clone(), r.key.clone())));
    }

    let both: Vec<&(String, String)> = seen.iter().filter(|(_, k)| k == dup).collect();
    assert_eq!(
        both.len(),
        2,
        "both files' records must survive the walk, got {both:?}"
    );
    assert!(both.iter().any(|(f, _)| f == "cloudmap.yaml"), "{both:?}");
    assert!(both.iter().any(|(f, _)| f == "second.yaml"), "{both:?}");

    // ...and no record is returned twice.
    let mut sorted = seen.clone();
    sorted.sort();
    sorted.dedup();
    assert_eq!(sorted.len(), seen.len(), "a record repeated: {seen:?}");
}

crud_test!(paging_spans_duplicate_keys_across_files);

/// With `whole_groups`, a coarse `(path, key)` cursor walks losslessly:
/// the page overshoots `limit` rather than splitting a group, so
/// resuming past that `(path, key)` can never skip a straggler.
async fn whole_groups_keeps_a_coarse_cursor_lossless(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let dup = "git://example.com/same-key.git";
    for file in ["cloudmap.yaml", "second.yaml"] {
        sync.upsert_record(
            Some(file),
            "/repositories",
            dup,
            serde_json::json!({"name": file}),
            None,
            false,
        )
        .await
        .expect("write");
    }

    // limit = 1, so every page boundary lands inside the duplicated pair.
    let mut seen: Vec<(String, String)> = Vec::new();
    let mut after: Option<unfurl_git_sync::Cursor> = None;
    let mut overshot = false;
    for _ in 0..50 {
        let page = sync
            .find_records(&{
                let mut query = RecordQuery::default()
                    .path("/repositories")
                    .limit(1)
                    .whole_groups(true);
                query.after = after.clone();
                query
            })
            .await
            .expect("page");
        let Some(last) = page.last() else { break };
        if page.len() > 1 {
            overshot = true;
        }
        // Deliberately coarse -- the granularity the cloudmap document
        // model and the server's page token can express.
        after = Some(unfurl_git_sync::Cursor::new(
            last.path.clone(),
            last.key.clone(),
        ));
        seen.extend(page.iter().map(|r| (r.file_path.clone(), r.key.clone())));
    }

    assert!(
        overshot,
        "the duplicated pair must arrive as one page over the limit: {seen:?}"
    );
    let both: Vec<&(String, String)> = seen.iter().filter(|(_, k)| k == dup).collect();
    assert_eq!(
        both.len(),
        2,
        "no half of the group may be dropped: {both:?}"
    );
    let mut sorted = seen.clone();
    sorted.sort();
    sorted.dedup();
    assert_eq!(sorted.len(), seen.len(), "a record repeated: {seen:?}");

    // Without it, the same walk silently loses one -- the behaviour this
    // flag exists to avoid.
    let lossy = sync
        .find_records(&RecordQuery::default().path("/repositories").limit(1))
        .await
        .expect("page");
    assert_eq!(lossy.len(), 1, "limit is a hard cap without whole_groups");
}

crud_test!(whole_groups_keeps_a_coarse_cursor_lossless);

// ---------------------------------------------------------------------------
// shared version sequence
// ---------------------------------------------------------------------------

/// A clone of `upstream` whose `origin` is a fork's: its history holds
/// the upstream's git-sync commits, whose trailers name their family.
fn clone_as_fork(upstream: &std::path::Path) -> TempDir {
    let tmp = tempfile::tempdir().expect("tempdir");
    let dir = tmp.path().to_str().expect("utf8");
    git(upstream, &["clone", "-q", ".", dir]);
    git(
        tmp.path(),
        &[
            "remote",
            "set-url",
            "origin",
            "https://unfurl.cloud/someone/cloudmap-fork.git",
        ],
    );
    tmp
}

/// Worktrees in one family draw from one sequence, so a version means
/// the same row wherever it turns up. A fork joins its upstream's family
/// through the `Git-Sync-Family` trailer in its history.
#[tokio::test]
async fn a_family_shares_one_version_sequence() {
    let (tmp, db) = file_backed_fixture().await;
    git(
        tmp.path(),
        &[
            "remote",
            "add",
            "origin",
            "https://unfurl.cloud/onecommons/cloudmap.git",
        ],
    );
    let upstream = open_at(tmp.path(), &db).await;
    upstream
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("sync");
    let first = upstream
        .upsert_record(
            Some("cloudmap.yaml"),
            "/repositories",
            "upstream-write",
            serde_json::json!({"name": "u"}),
            None,
            false,
        )
        .await
        .expect("write")
        .version;
    upstream
        .commit_repository("Update cloudmap", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("dirty");

    let tmp2 = clone_as_fork(tmp.path());
    let fork = open_at(tmp2.path(), &db).await;
    fork.update_from_working_dir(ScanOptions::default())
        .await
        .expect("sync");
    let forked = fork
        .upsert_record(
            Some("cloudmap.yaml"),
            "/repositories",
            "fork-write",
            serde_json::json!({"name": "f"}),
            None,
            false,
        )
        .await
        .expect("write")
        .version;

    assert!(
        forked > first,
        "the fork must continue the family's sequence, not restart: \
         upstream stamped {first}, fork stamped {forked}"
    );

    // And the upstream carries on above the fork rather than reissuing.
    let after = upstream
        .upsert_record(
            Some("cloudmap.yaml"),
            "/repositories",
            "upstream-again",
            serde_json::json!({"name": "u2"}),
            None,
            false,
        )
        .await
        .expect("write")
        .version;
    assert!(
        after > forked,
        "a version must never be handed out twice in a family: \
         fork stamped {forked}, upstream then stamped {after}"
    );

    // One sequence row backs both.
    let pool = sqlx::SqlitePool::connect(&db).await.expect("connect");
    let seqs: Vec<(i64,)> = sqlx::query_as("SELECT worktree_id FROM version_seq ORDER BY 1")
        .fetch_all(&pool)
        .await
        .expect("query");
    assert_eq!(seqs.len(), 1, "one per family root, forks reuse: {seqs:?}");
}

/// A batch takes its versions in one contiguous block.
async fn batch_allocates_a_contiguous_range(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let outcome = sync
        .apply_batch(
            vec![upsert_op("a"), upsert_op("b"), upsert_op("c")],
            true,
            None,
        )
        .await
        .expect("batch");
    let versions: Vec<i64> = outcome.applied.iter().map(|a| a.outcome.version).collect();
    assert_eq!(versions.len(), 3);
    for pair in versions.windows(2) {
        assert_eq!(
            pair[1],
            pair[0] + 1,
            "a batch's range must be gapless so the rollup can name it: {versions:?}"
        );
    }

    // And the batch must *consume* the range it numbered within, not
    // just count off it: a block draw that advanced the counter by less
    // than it handed out would reissue these to the next writer.
    let after = sync
        .upsert_record(
            Some("cloudmap.yaml"),
            "/repositories",
            "after-batch",
            serde_json::json!({"name": "after"}),
            None,
            false,
        )
        .await
        .expect("write")
        .version;
    assert!(
        after > *versions.last().expect("non-empty"),
        "the next write must land past the batch: batch took {versions:?}, then {after}"
    );
}

crud_test!(batch_allocates_a_contiguous_range);

/// A fork's commits name the upstream as their family, so a reader can
/// tell its ranges came from the sequence it is reconstructing even
/// though the origin differs.
#[tokio::test]
async fn a_fork_records_its_family_in_the_rollup() {
    let (tmp, db) = file_backed_fixture().await;
    git(
        tmp.path(),
        &[
            "remote",
            "add",
            "origin",
            "https://unfurl.cloud/onecommons/cloudmap.git",
        ],
    );
    let upstream = open_at(tmp.path(), &db).await;
    upstream
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("sync");
    upstream
        .upsert_record(
            Some("cloudmap.yaml"),
            "/repositories",
            "upstream-write",
            serde_json::json!({"name": "u"}),
            None,
            false,
        )
        .await
        .expect("write");
    upstream
        .commit_repository("Update cloudmap", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("dirty");

    let tmp2 = clone_as_fork(tmp.path());
    let fork = open_at(tmp2.path(), &db).await;
    fork.update_from_working_dir(ScanOptions::default())
        .await
        .expect("sync");
    fork.apply_batch(
        vec![upsert_op("from-the-fork")],
        true,
        Some(TxnMeta {
            author: Some("Ada <ada@example.com>".into()),
            message: Some("Edit on a fork".into()),
        }),
    )
    .await
    .expect("batch");
    fork.commit_repository("Update cloudmap", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("dirty");

    let body = head_commit_body(tmp2.path());
    let parsed = unfurl_git_sync::parse_commit_rollup(&body)
        .expect("parses")
        .expect("a git-sync commit");
    assert_eq!(
        parsed.origin.as_deref(),
        Some("unfurl.cloud/someone/cloudmap-fork"),
        "origin names the writer: {body}"
    );
    assert_eq!(
        parsed.family.as_deref(),
        Some("unfurl.cloud/onecommons/cloudmap"),
        "family names the sequence, which is the upstream's: {body}"
    );
    assert_ne!(
        parsed.family, parsed.origin,
        "this is the case origin alone cannot decide: {body}"
    );
}

// ---------------------------------------------------------------------------
// json5 / jsonc
// ---------------------------------------------------------------------------

/// A cloudmap written as JSON5 -- comments, trailing commas, unquoted
/// keys, single quotes -- is read, and a write to it produces a file
/// that still parses.
#[tokio::test]
async fn json5_and_jsonc_round_trip() {
    let tmp = tempfile::tempdir().expect("tempdir");
    // JSONC is JSON plus comments and trailing commas; JSON5 adds the
    // unquoted keys and single quotes. One parser covers both, so each
    // file leans on the part of the syntax its extension implies.
    let jsonc = br#"{
  // which cloudmap this is
  "apiVersion": "unfurl/v1alpha1",
  "kind": "CloudMap",
  "repositories": {
    "git://example.com/from-jsonc.git": {
      "name": "from-jsonc", /* trailing comma next */
      "path": "in/jsonc",
    },
  },
}"#;
    let json5 = br#"{
  apiVersion: 'unfurl/v1alpha1',
  kind: 'CloudMap',
  repositories: {
    'git://example.com/from-json5.git': { name: 'from-json5', path: 'in/json5' },
  },
}"#;
    unfurl_git_sync::git::init_with_files(
        tmp.path(),
        &[
            ("a.jsonc".to_string(), jsonc.to_vec()),
            ("b.json5".to_string(), json5.to_vec()),
        ],
        "initial",
    )
    .expect("init repo");

    let db = format!("sqlite://{}?mode=rwc", tmp.path().join("sync.db").display());
    let sync = open_at(tmp.path(), &db).await;
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("sync");

    for (file, key) in [
        ("a.jsonc", "git://example.com/from-jsonc.git"),
        ("b.json5", "git://example.com/from-json5.git"),
    ] {
        let rec = sync
            .get_record(file, "/repositories", key)
            .await
            .expect("get")
            .unwrap_or_else(|| panic!("{file} should have been read"));
        assert_eq!(rec.json["path"], format!("in/{}", &file[2..]));
    }

    // Writing back produces something that parses again -- which is the
    // point, since the emitted syntax is plain JSON rather than the
    // JSON5 that came in.
    sync.upsert_record(
        Some("b.json5"),
        "/repositories",
        "git://example.com/added.git",
        serde_json::json!({"name": "added"}),
        None,
        false,
    )
    .await
    .expect("write");
    sync.save_changes().await.expect("save");

    let text = std::fs::read_to_string(tmp.path().join("b.json5")).expect("read");
    let reparsed: serde_json::Value = json5::from_str(&text).expect("still valid json5");
    assert!(
        reparsed["repositories"]
            .get("git://example.com/added.git")
            .is_some(),
        "{text}"
    );
    // Strict JSON too, so a `.jsonc`/`.json5` file stays readable by a
    // plain JSON parser after a rewrite.
    serde_json::from_str::<serde_json::Value>(&text).expect("also valid json");

    // Re-reading sees the write, so the extension still resolves.
    let sync = open_at(tmp.path(), &db).await;
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("resync");
    assert!(sync
        .get_record("b.json5", "/repositories", "git://example.com/added.git")
        .await
        .expect("get")
        .is_some());
}

/// A plain `.json` file with comments and a trailing comma is read --
/// most JSON-with-comments in the wild has a `.json` extension -- and
/// the sync reports that it needed the lenient parser.
#[tokio::test]
async fn a_dot_json_file_may_use_json5_syntax_and_says_so() {
    let tmp = tempfile::tempdir().expect("tempdir");
    let commented = br#"{
  // a plain .json with a comment, as tsconfig.json and friends have
  "apiVersion": "unfurl/v1alpha1",
  "kind": "CloudMap",
  "repositories": {
    "git://example.com/loose.git": {"name": "loose"},
  }
}"#;
    let strict = br#"{"apiVersion": "unfurl/v1alpha1", "kind": "CloudMap",
  "repositories": {"git://example.com/strict.git": {"name": "strict"}}}"#;
    unfurl_git_sync::git::init_with_files(
        tmp.path(),
        &[
            ("loose.json".to_string(), commented.to_vec()),
            ("strict.json".to_string(), strict.to_vec()),
        ],
        "initial",
    )
    .expect("init repo");

    let db = format!("sqlite://{}?mode=rwc", tmp.path().join("sync.db").display());
    let sync = open_at(tmp.path(), &db).await;
    let stats = sync
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("sync");

    assert!(sync
        .get_record("loose.json", "/repositories", "git://example.com/loose.git")
        .await
        .expect("get")
        .is_some());
    // Only the one that needed it is counted -- the strict file must not
    // be reported as lenient, or the signal says nothing.
    assert_eq!(
        stats.files_needing_json5, 1,
        "exactly the commented file: {stats:?}"
    );
}

/// A `.json` that is broken rather than merely lenient reports the JSON
/// error, not a JSON5 one about a file nobody meant to be JSON5.
#[tokio::test]
async fn a_broken_dot_json_reports_the_json_error() {
    let tmp = tempfile::tempdir().expect("tempdir");
    unfurl_git_sync::git::init_with_files(
        tmp.path(),
        &[("bad.json".to_string(), b"{\"kind\": ".to_vec())],
        "initial",
    )
    .expect("init repo");
    let db = format!("sqlite://{}?mode=rwc", tmp.path().join("sync.db").display());
    let sync = open_at(tmp.path(), &db).await;
    let stats = sync
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("a file that cannot parse is reported, not returned");
    assert_eq!(stats.unparsed.len(), 1, "{stats:?}");
    assert_eq!(stats.unparsed[0].file_path, "bad.json");
    assert!(
        matches!(stats.unparsed[0].error, unfurl_git_sync::Error::Json { .. }),
        "expected the strict parser's error, got {:?}",
        stats.unparsed[0].error
    );
}

// ---------------------------------------------------------------------------
// blob hashing
// ---------------------------------------------------------------------------

/// The OID matches what git itself computes, and hashing does not write
/// an object.
#[tokio::test]
async fn hashing_a_blob_matches_git_and_writes_nothing() {
    let (tmp, db) = file_backed_fixture().await;
    // Content that exists nowhere in the repository's history, so if the
    // sync stores it while hashing, `cat-file -e` will find it.
    let novel = "kind: NotACloudMap\nunique: never-committed-anywhere\n";
    std::fs::write(tmp.path().join("scratch.yaml"), novel).expect("write");
    git(tmp.path(), &["add", "scratch.yaml"]);

    let expected = std::process::Command::new("git")
        .args(["hash-object", "-t", "blob", "--stdin"])
        .current_dir(tmp.path())
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut c| {
            use std::io::Write as _;
            c.stdin
                .as_mut()
                .expect("stdin")
                .write_all(novel.as_bytes())?;
            c.wait_with_output()
        })
        .expect("git hash-object");
    let expected = String::from_utf8_lossy(&expected.stdout).trim().to_string();

    let repo = unfurl_git_sync::git::open_repo(tmp.path()).expect("open");
    let got = unfurl_git_sync::git::blob_oid_for_bytes(&repo, novel.as_bytes()).expect("hash");
    assert_eq!(got.to_string(), expected, "must agree with git's own hash");

    // Hashing is pure: the object must not have been stored. `git add`
    // above does store it, so check against a *second* content that was
    // never staged.
    let unstaged = b"kind: NotACloudMap\nunique: never-staged-either\n";
    let oid = unfurl_git_sync::git::blob_oid_for_bytes(&repo, unstaged).expect("hash");
    let out = std::process::Command::new("git")
        .args(["cat-file", "-e", &oid.to_string()])
        .current_dir(tmp.path())
        .output()
        .expect("git cat-file");
    assert!(
        !out.status.success(),
        "hashing must not store the object; {oid} exists in the odb"
    );

    // And a sync of a dirty file leaves no stray object behind either.
    let dirty = "apiVersion: unfurl/v1alpha1\nkind: CloudMap\nrepositories:\n  \
                 git://example.com/dirty.git: {name: dirty}\n";
    std::fs::write(tmp.path().join("cloudmap.yaml"), dirty).expect("write");
    let sync = open_at(tmp.path(), &db).await;
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("sync");
    let dirty_oid =
        unfurl_git_sync::git::blob_oid_for_bytes(&repo, dirty.as_bytes()).expect("hash");
    let out = std::process::Command::new("git")
        .args(["cat-file", "-e", &dirty_oid.to_string()])
        .current_dir(tmp.path())
        .output()
        .expect("git cat-file");
    assert!(
        !out.status.success(),
        "a sync must not store the blobs it hashes; {dirty_oid} was written"
    );
    // The dirty file's records still landed, so the sync did its job.
    assert!(sync
        .get_record(
            "cloudmap.yaml",
            "/repositories",
            "git://example.com/dirty.git"
        )
        .await
        .expect("get")
        .is_some());
}

/// A commit keeps the executable bit of a file it rewrites.
async fn a_commit_keeps_a_files_mode(sync: &SyncedRepo, tmp: &TempDir) {
    git(tmp.path(), &["update-index", "--chmod=+x", "cloudmap.yaml"]);
    git(tmp.path(), &["commit", "-q", "-m", "mode"]);
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("sync");
    sync.upsert_record(
        Some("cloudmap.yaml"),
        "/repositories",
        DASHBOARD,
        serde_json::json!({"name": "x"}),
        None,
        false,
    )
    .await
    .expect("write");
    sync.commit_repository("x", Default::default())
        .await
        .expect("commit");
    let out = std::process::Command::new("git")
        .args(["ls-tree", "HEAD", "cloudmap.yaml"])
        .current_dir(tmp.path())
        .output()
        .expect("git");
    assert!(
        String::from_utf8_lossy(&out.stdout).starts_with("100755"),
        "{out:?}"
    );
}
crud_test!(a_commit_keeps_a_files_mode);

/// A write naming no file, of a key two files hold, is refused, naming
/// both; one naming a file writes that file's record.
async fn a_write_of_a_key_in_two_files_names_one(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let dup = "git://example.com/same-key.git";
    for file in ["cloudmap.yaml", "second.yaml"] {
        sync.upsert_record(
            Some(file),
            "/repositories",
            dup,
            serde_json::json!({"name": file}),
            None,
            false,
        )
        .await
        .expect("write");
    }
    let unnamed = sync
        .upsert_record(
            None,
            "/repositories",
            dup,
            serde_json::json!({"name": "x"}),
            None,
            false,
        )
        .await;
    match unnamed {
        Err(Error::Ambiguous { mut files, .. }) => {
            files.sort();
            assert_eq!(files, ["cloudmap.yaml", "second.yaml"]);
        }
        other => panic!("{other:?}"),
    }
    sync.upsert_record(
        Some("second.yaml"),
        "/repositories",
        dup,
        serde_json::json!({"name": "named"}),
        None,
        false,
    )
    .await
    .expect("a named file's record");
}

crud_test!(a_write_of_a_key_in_two_files_names_one);

/// A facet counts a key held in two files once, under each value its
/// copies hold.
async fn facets_count_a_key_in_two_files_once(sync: &SyncedRepo, _tmp: &TempDir) {
    use std::collections::BTreeMap;
    use unfurl_git_sync::{FacetPath, FacetSpec};
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let query = RecordQuery::default().path("/repositories");
    let path = |token: &str| FacetPath::new(vec![token.to_string()], false).expect("path");
    let spec = FacetSpec {
        group: path("tier"),
        columns: vec![vec![path("tier")]],
        sample: None,
        missing: false,
    };
    let scanned = sync.facet_records(&query, &spec).await.expect("facet");
    for (file, key, tier) in [
        ("cloudmap.yaml", "git://example.com/differ.git", "gold"),
        ("second.yaml", "git://example.com/differ.git", "silver"),
        ("cloudmap.yaml", "git://example.com/agree.git", "bronze"),
        ("second.yaml", "git://example.com/agree.git", "bronze"),
        ("cloudmap.yaml", "git://example.com/single.git", "gold"),
    ] {
        sync.upsert_record(
            Some(file),
            "/repositories",
            key,
            serde_json::json!({"name": key, "tier": tier}),
            None,
            false,
        )
        .await
        .expect("write");
    }
    let rows = sync.facet_records(&query, &spec).await.expect("facet");
    assert_eq!(rows.total, scanned.total + 3, "three keys, five rows");
    let groups: BTreeMap<String, i64> = rows.groups.iter().map(common::group_count).collect();
    let expected: BTreeMap<String, i64> = [("bronze", 1), ("gold", 2), ("silver", 1)]
        .into_iter()
        .map(|(k, n)| (k.to_string(), n))
        .collect();
    assert_eq!(groups, expected);
    let cells: BTreeMap<String, i64> = rows.columns[0].iter().map(common::group_count).collect();
    assert_eq!(cells, expected, "a column's cells count keys too");
}
crud_test!(facets_count_a_key_in_two_files_once);

/// `CommitRef::Absent` passes only where no live record is: it creates
/// one, refuses a record another writer made, and takes a deleted one's
/// place, on its own and in a batch.
async fn an_absent_token_creates_only(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let (file, path) = (Some("cloudmap.yaml"), "/repositories");
    let key = "git://example.com/new.git";
    let upsert = |name: &str| {
        sync.upsert_record(
            file,
            path,
            key,
            serde_json::json!({ "name": name }),
            Some(CommitRef::Absent),
            false,
        )
    };
    upsert("first").await.expect("nothing there");
    let refused = upsert("second").await;
    assert!(
        matches!(refused, Err(Error::Conflict { .. })),
        "{refused:?}"
    );
    sync.delete_record(file, path, key, None, false)
        .await
        .expect("delete");
    let op = |name: &str| BatchOp::Upsert {
        file_path: file.map(str::to_string),
        path: path.to_string(),
        key: key.to_string(),
        json: serde_json::json!({ "name": name }),
        expected: Some(CommitRef::Absent),
        resolve: false,
    };
    let after_delete = sync
        .apply_batch(vec![op("third")], false, None)
        .await
        .expect("batch");
    assert!(after_delete.failed.is_empty(), "{:?}", after_delete.failed);
    let again = sync
        .apply_batch(vec![op("fourth")], false, None)
        .await
        .expect("batch");
    assert_eq!(again.failed.len(), 1);
    assert!(matches!(again.failed[0].error, Error::Conflict { .. }));
    let found = sync
        .find_records(&RecordQuery::default().path(path).key(key))
        .await
        .expect("find");
    let names: Vec<_> = found.iter().map(|r| r.json["name"].clone()).collect();
    assert_eq!(names, [serde_json::json!("third")]);
}
crud_test!(an_absent_token_creates_only);

const TEXT_FILE: &str = "cloudmap.yaml";

/// Write `json` at `key` under `section` in the fixture's file.
async fn put_text(sync: &SyncedRepo, section: &str, key: &str, json: serde_json::Value) {
    sync.upsert_record(Some(TEXT_FILE), section, key, json, None, false)
        .await
        .expect("write");
}

/// Ready `sync` for a search: with background indexing on, wait for it
/// and check it left nothing queued; with it off, check something is.
async fn settled(sync: &SyncedRepo) {
    let db = sync.db();
    if db.indexes_text_in_background() {
        db.wait_for_text_index().await;
        assert_eq!(db.pending_text().await.expect("count"), 0, "all indexed");
    } else {
        assert!(db.pending_text().await.expect("count") > 0, "some queued");
    }
}

/// The keys of the records `query` finds, once [`settled`].
async fn keys_found(sync: &SyncedRepo, query: RecordQuery) -> Vec<String> {
    settled(sync).await;
    keys_of(sync, query).await
}

/// The keys of the records `query` finds.
async fn keys_of(sync: &SyncedRepo, query: RecordQuery) -> Vec<String> {
    sync.find_records(&query)
        .await
        .expect("find")
        .into_iter()
        .map(|r| r.key)
        .collect()
}

/// A facet of records by their `name`.
fn by_name() -> unfurl_git_sync::FacetSpec {
    unfurl_git_sync::FacetSpec {
        group: unfurl_git_sync::FacetPath::new(vec!["name".to_string()], false)
            .expect("facet path"),
        columns: vec![],
        sample: None,
        missing: false,
    }
}

/// A text matches a substring of one string value, across `/` and `.` and
/// ignoring the case of ASCII letters alone; not one spanning two values, a
/// number or a field name.
async fn a_text_search_finds_a_substring_of_one_string_value(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let key = "git://example.com/wombat.git";
    let json = serde_json::json!({
        "url": "https://gitlab.example.org/zyxqv/wombat.lib",
        "name": "Qorvo",
        "note": "plumb",
        "school": "ÉCOLE Zyxqv",
        "count": 4242,
        "glorpkey": {"inner": "x"},
        "tags": ["arraytagged", {"deep": ["nestedvalue"]}],
    });
    put_text(sync, "/repositories", key, json).await;
    let search = |text: &str| keys_found(sync, RecordQuery::default().text(text));
    for text in [
        "wombat",
        "zyxqv/wom",
        "at.lib",
        "QORVO",
        "qorvo",
        "Écol",
        "ÉCOL",
        "arraytag",
        "nestedval",
    ] {
        assert_eq!(search(text).await, [key], "{text}");
    }
    // `é` isn't an ASCII letter: no case folding for it
    for text in ["qorvoplumb", "4242", "glorpkey", "inner", "écol"] {
        assert!(search(text).await.is_empty(), "{text}");
    }
}
text_test!(a_text_search_finds_a_substring_of_one_string_value);

/// A text matches the record's key and its object keys with a character
/// outside `[A-Za-z0-9_]`, such as URLs and qualified type names; not a
/// field name, a label, or a key of the record's own `type`. A record whose
/// json is a string has its key and that string.
async fn a_text_search_matches_the_key_and_data_keys(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let key = "git://example.com/org/quokka.git";
    let json = serde_json::json!({
        "type": {"cloudmap.artifacts.Zebrafinch": null},
        "dependencies": {"implementation_requirements": {
            "Pangolin@unfurl.cloud/onecommons/std": null}},
        "references": {"git://example.com/org/narwhal.git#:pkg.yaml": {
            "cloudmap.artifacts.Package": {"vintagefield": "1.0"}}},
        "metadata": {"discovery": {"sources": {"git://example.com/org/okapi.git": null}}},
        "tags": [{"Axolotl.Thing": 1}],
        "the_labelled": {"plain_label": 2},
    });
    put_text(sync, "/repositories", key, json).await;
    let search = |text: &str| keys_found(sync, RecordQuery::default().text(text));
    for text in [
        "quokka",
        "org/quo",
        "PANGOLIN@unfurl",
        "narwhal.git#:pkg",
        "okapi",
        "axolotl.thing",
        "artifacts.package",
    ] {
        assert_eq!(search(text).await, [key], "{text}");
    }
    for text in [
        "zebrafinch",
        "implementation_req",
        "the_labelled",
        "plain_label",
        "dependencies",
        "vintagefield",
    ] {
        assert!(search(text).await.is_empty(), "{text}");
    }
    let scalar = "git://example.com/org/lemur.git";
    put_text(sync, "/repositories", scalar, serde_json::json!("ringtail")).await;
    for text in ["lemur", "ringtail"] {
        assert_eq!(search(text).await, [scalar], "{text}");
    }
}
text_test!(a_text_search_matches_the_key_and_data_keys);

/// `%`, `_`, `*`, `"` and `\` in a text are matched as themselves.
async fn a_text_search_matches_special_characters_literally(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let key = "git://example.com/special.git";
    let json = serde_json::json!({"name": r#"100%_off "quoted" *star* back\slash"#});
    put_text(sync, "/repositories", key, json).await;
    // has "quoted" but not with quotes around it
    let unquoted = serde_json::json!({"name": "unquoted words"});
    put_text(
        sync,
        "/repositories",
        "git://example.com/plain.git",
        unquoted,
    )
    .await;
    let search = |text: &str| keys_found(sync, RecordQuery::default().text(text));
    for text in [
        "100%_off",
        r#""quoted""#,
        r#"off "quo"#,
        "*star*",
        r"back\sla",
    ] {
        assert_eq!(search(text).await, [key], "{text}");
    }
    // as wildcards, these would match the first record
    for text in ["100%off", "10_%_off", "quo*ed"] {
        assert!(search(text).await.is_empty(), "{text}");
    }
}
text_test!(a_text_search_matches_special_characters_literally);

/// A text without 3 letters or digits in a row, counted in characters,
/// with a line break or a NUL, or over 256 characters, is refused by every
/// read that takes it.
async fn an_unsearchable_text_is_refused(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let spec = by_name();
    let long = "x".repeat(300);
    for text in [
        "ab",
        "éé",
        "://",
        "a.b.c",
        "word\nwrap",
        "abc\0def",
        long.as_str(),
    ] {
        let query = RecordQuery::default().text(text);
        let found = sync.find_records(&query).await;
        assert!(
            matches!(found, Err(Error::InvalidSearch { .. })),
            "{text}: {found:?}"
        );
        let faceted = sync.facet_records(&query, &spec).await;
        assert!(
            matches!(faceted, Err(Error::InvalidSearch { .. })),
            "{text}"
        );
    }
    for text in ["ééé", "git://x"] {
        let found = sync.find_records(&RecordQuery::default().text(text)).await;
        assert!(found.is_ok(), "{text}: {found:?}");
    }
}
crud_test!(an_unsearchable_text_is_refused);

/// After an edit, the text it replaced no longer finds the record and the
/// new text does; after a delete, neither does.
async fn a_text_search_follows_edits_and_deletes(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let key = "git://example.com/frob.git";
    let search = |text: &str| keys_found(sync, RecordQuery::default().text(text));
    put_text(
        sync,
        "/repositories",
        key,
        serde_json::json!({"name": "frobnicate-alpha"}),
    )
    .await;
    sync.commit_repository("alpha", Default::default())
        .await
        .expect("commit");
    assert_eq!(search("frobnicate-alpha").await, [key]);
    put_text(
        sync,
        "/repositories",
        key,
        serde_json::json!({"name": "frobnicate-beta"}),
    )
    .await;
    assert!(search("frobnicate-alpha").await.is_empty());
    assert_eq!(search("frobnicate-beta").await, [key]);
    sync.delete_record(Some(TEXT_FILE), "/repositories", key, None, false)
        .await
        .expect("delete");
    assert!(search("frobnicate").await.is_empty());
}
text_test!(a_text_search_follows_edits_and_deletes);

/// The text filter narrows with the others: path, type names, a limit and
/// a cursor; and a facet counts only the records it matches.
async fn a_text_search_combines_with_the_other_filters(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let typed = serde_json::json!({"name": "snorkelfish", "type": {"snorkel.Type": null}});
    put_text(sync, "/repositories", "git://example.com/a.git", typed).await;
    for key in ["git://example.com/b.git", "git://example.com/c.git"] {
        put_text(
            sync,
            "/repositories",
            key,
            serde_json::json!({"name": "snorkelfish"}),
        )
        .await;
    }
    put_text(
        sync,
        "/artifacts",
        "pkg:snorkel/x",
        serde_json::json!({"name": "snorkelfish"}),
    )
    .await;
    let text = || RecordQuery::default().text("snorkelfish");

    let in_repositories = keys_found(sync, text().path("/repositories")).await;
    let all = [
        "git://example.com/a.git",
        "git://example.com/b.git",
        "git://example.com/c.git",
    ];
    assert_eq!(in_repositories, all);
    let typed = keys_found(sync, text().type_names(["snorkel.Type"])).await;
    assert_eq!(typed, ["git://example.com/a.git"]);

    settled(sync).await;
    let first = sync
        .find_records(&text().path("/repositories").limit(2))
        .await
        .expect("page");
    assert_eq!(
        first.iter().map(|r| r.key.as_str()).collect::<Vec<_>>(),
        all[..2]
    );
    let last = first.last().expect("a page");
    let cursor = unfurl_git_sync::Cursor {
        path: last.path.clone(),
        key: last.key.clone(),
        file_path: Some(last.file_path.clone()),
        worktree_id: Some(last.worktree_id),
    };
    let rest = keys_found(sync, text().path("/repositories").after(cursor)).await;
    assert_eq!(rest, all[2..]);

    let spec = by_name();
    settled(sync).await;
    let rows = sync
        .facet_records(&text().path("/repositories"), &spec)
        .await
        .expect("facet");
    assert_eq!(rows.total, 3);
}
text_test!(a_text_search_combines_with_the_other_filters);

/// In a read across two worktrees, the text filter finds what the same
/// test of a value does. Main's draft changed the record, so its copy shows
/// and the branch's unchanged one doesn't, as in git's three-dot diff.
async fn a_text_search_across_worktrees_matches_a_value_test(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let key = "git://example.com/spiny.git";
    put_text(
        sync,
        "/repositories",
        key,
        serde_json::json!({"name": "porcupine"}),
    )
    .await;
    sync.commit_repository("porcupine", Default::default())
        .await
        .expect("commit");
    let head = common::head_commit(sync).await;
    let sub = sync
        .fork_branch("sub", head)
        .await
        .expect("fork")
        .worktree_id;
    put_text(
        sync,
        "/repositories",
        key,
        serde_json::json!({"name": "hedgehog"}),
    )
    .await;

    let both = WorktreeFilter {
        ids: Some(vec![sync.worktree_id(), sub]),
        ..Default::default()
    };
    let found = |query: RecordQuery| {
        let query = query.worktrees(both.clone());
        async move {
            settled(sync).await;
            let mut found: Vec<(i64, String)> = sync
                .find_records(&query)
                .await
                .expect("find")
                .into_iter()
                .map(|r| (r.worktree_id, r.key))
                .collect();
            found.sort();
            found
        }
    };
    let main = sync.worktree_id();
    for (name, expected) in [
        ("porcupine", vec![]),
        ("hedgehog", vec![(main, key.to_string())]),
    ] {
        let by_value =
            JsonQuery::new(vec!["name".to_string()], serde_json::json!(name)).expect("query");
        let by_text = found(RecordQuery::default().text(name)).await;
        assert_eq!(
            by_text,
            found(RecordQuery::default().json_queries([by_value])).await,
            "{name}"
        );
        assert_eq!(by_text, expected, "{name}");
    }
}
text_test!(a_text_search_across_worktrees_matches_a_value_test);

/// The ids of the rows `sql` selects on `db`, as each backend spells it.
async fn ids_on(db: &unfurl_git_sync::Db, sqlite: &str, postgres: &str) -> Vec<i64> {
    // unread without the postgres feature
    let _ = postgres;
    match db.pool() {
        unfurl_git_sync::Pool::Sqlite(pool) => sqlx::query_scalar(sqlite)
            .fetch_all(pool)
            .await
            .expect(sqlite),
        #[cfg(feature = "postgres")]
        unfurl_git_sync::Pool::Postgres(pool) => sqlx::query_scalar(postgres)
            .fetch_all(pool)
            .await
            .expect(postgres),
    }
}

/// Run each of the statements for `db`'s backend.
async fn run_on(db: &unfurl_git_sync::Db, sqlite: &[&str], postgres: &[&str]) {
    // unread without the postgres feature
    let _ = postgres;
    match db.pool() {
        unfurl_git_sync::Pool::Sqlite(pool) => {
            for sql in sqlite {
                sqlx::query(sql).execute(pool).await.expect(sql);
            }
        }
        #[cfg(feature = "postgres")]
        unfurl_git_sync::Pool::Postgres(pool) => {
            for sql in postgres {
                sqlx::query(sql).execute(pool).await.expect(sql);
            }
        }
    }
}

/// The text index's row ids.
async fn indexed_ids(db: &unfurl_git_sync::Db) -> Vec<i64> {
    ids_on(
        db,
        "SELECT rowid FROM record_text ORDER BY rowid",
        "SELECT id FROM record_text ORDER BY id",
    )
    .await
}

/// Check each `record` row, and no other, is in the text index or its
/// queue; then index the queue, two at a time, and check the index alone
/// holds them. Returns the record ids.
async fn check_text_index(db: &unfurl_git_sync::Db, label: &str) -> Vec<i64> {
    let all = "SELECT id FROM record ORDER BY id";
    let records = ids_on(db, all, all).await;
    let covered = ids_on(
        db,
        "SELECT rowid FROM record_text UNION SELECT id FROM record_text_pending ORDER BY 1",
        "SELECT id FROM record_text UNION SELECT id FROM record_text_pending ORDER BY 1",
    )
    .await;
    assert_eq!(covered, records, "{label}: indexed or queued");
    let queued = db.pending_text().await.expect("count");
    let mut indexed = 0;
    loop {
        let n = db.index_pending_text(2).await.expect("index");
        assert!(n <= 2, "{label}: {n}");
        if n == 0 {
            break;
        }
        indexed += n;
    }
    assert_eq!(indexed as i64, queued, "{label}: the queue's rows");
    assert_eq!(db.pending_text().await.expect("count"), 0, "{label}");
    assert_eq!(indexed_ids(db).await, records, "{label}: indexed");
    records
}

/// The text index and its queue hold a row for each `record` row and no
/// other, through a delete, a commit, a branch's deletion, whose rows go by
/// `ON DELETE CASCADE`, and a rewrite of a row's json; indexing the queue
/// indexes each by its text now.
async fn the_text_index_follows_the_record_table(sync: &SyncedRepo, _tmp: &TempDir) {
    let db = sync.db();
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    check_text_index(db, "scanned").await;

    let head = common::head_commit(sync).await;
    sync.fork_branch("sub", head).await.expect("fork");
    let op = BatchOp::Upsert {
        file_path: Some(TEXT_FILE.to_string()),
        path: "/repositories".to_string(),
        key: "git://example.com/sub.git".to_string(),
        json: serde_json::json!({"name": "branchonly"}),
        expected: None,
        resolve: false,
    };
    sync.apply_batch_on("sub", vec![op], true, None)
        .await
        .expect("branch write");
    let key = "git://example.com/gone.git";
    put_text(
        sync,
        "/repositories",
        key,
        serde_json::json!({"name": "goner"}),
    )
    .await;
    sync.delete_record(Some(TEXT_FILE), "/repositories", key, None, false)
        .await
        .expect("delete");
    sync.commit_repository("gone", Default::default())
        .await
        .expect("commit");
    check_text_index(db, "written, deleted and committed").await;

    let branch = "SELECT id FROM record WHERE key = 'git://example.com/sub.git'";
    assert!(!ids_on(db, branch, branch).await.is_empty());
    sync.delete_branch("sub").await.expect("delete branch");
    assert!(
        ids_on(db, branch, branch).await.is_empty(),
        "the branch's rows go by cascade"
    );
    let records = check_text_index(db, "a branch deleted").await;

    // a rewrite of a row's json, as `rebase_edit` makes of a tombstone's
    let id = *records.last().expect("a record");
    run_on(
        db,
        &[&format!(
            "UPDATE record SET json = jsonb('{{\"name\": \"Rewritten\"}}') WHERE id = {id}"
        )],
        &[&format!(
            "UPDATE record SET json = '{{\"name\": \"Rewritten\"}}'::jsonb WHERE id = {id}"
        )],
    )
    .await;
    check_text_index(db, "a row's json rewritten").await;
    let found = ids_on(
        db,
        "SELECT rowid FROM record_text WHERE record_text MATCH '\"rewritten\"'",
        "SELECT id FROM record_text WHERE body LIKE '%rewritten%'",
    )
    .await;
    assert_eq!(found, [id]);

    // a new key alone, as `relocate` gives an edit
    let renamed = "UPDATE record SET key = 'git://example.com/Relocated.git' WHERE id = ";
    run_on(
        db,
        &[&format!("{renamed}{id}")],
        &[&format!("{renamed}{id}")],
    )
    .await;
    check_text_index(db, "a row's key rewritten").await;
    for (text, expected) in [("relocated", vec![id]), ("rewritten", vec![id])] {
        let found = ids_on(
            db,
            &format!("SELECT rowid FROM record_text WHERE record_text MATCH '\"{text}\"'"),
            &format!("SELECT id FROM record_text WHERE body LIKE '%{text}%'"),
        )
        .await;
        assert_eq!(found, expected, "{text}");
    }
}
crud_test!(the_text_index_follows_the_record_table);

/// Migration 15 indexes the records a database already holds: its backfill,
/// on a database put back as it was before it; 17 then leaves the queue
/// empty.
async fn the_text_index_migration_indexes_existing_records(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let json = serde_json::json!({"name": "backfilled"});
    put_text(sync, "/repositories", "git://example.com/old.git", json).await;
    let db = sync.db();
    run_on(
        db,
        &[
            "DROP TRIGGER record_text_insert",
            "DROP TRIGGER record_text_update",
            "DROP TRIGGER record_text_delete",
            "DROP TABLE record_text_pending",
            "DROP TABLE record_text",
            "DROP VIEW record_body",
            "DELETE FROM _sqlx_migrations WHERE version IN (20260101000015, 20260101000017)",
        ],
        &[
            "DROP TRIGGER record_text_insert ON record",
            "DROP TRIGGER record_text_update ON record",
            "DROP TABLE record_text_pending",
            "DROP TABLE record_text",
            "DROP FUNCTION record_text_inserted(), record_text_rewritten(), record_body(text, jsonb)",
            "DELETE FROM _sqlx_migrations WHERE version IN (20260101000015, 20260101000017)",
        ],
    )
    .await;
    match db.pool() {
        unfurl_git_sync::Pool::Sqlite(pool) => sqlx::migrate!("./migrations/sqlite")
            .run(pool)
            .await
            .expect("migrate"),
        #[cfg(feature = "postgres")]
        unfurl_git_sync::Pool::Postgres(pool) => sqlx::migrate!("./migrations/postgres")
            .run(pool)
            .await
            .expect("migrate"),
    }
    assert_eq!(db.pending_text().await.expect("count"), 0, "nothing queued");
    let all = "SELECT id FROM record ORDER BY id";
    assert_eq!(indexed_ids(db).await, ids_on(db, all, all).await);
    for text in ["backfilled", "old.git"] {
        let found = keys_of(sync, RecordQuery::default().text(text)).await;
        assert_eq!(found, ["git://example.com/old.git"], "{text}");
    }
}
crud_test!(the_text_index_migration_indexes_existing_records);

/// Index every queued record's text.
async fn index_all(db: &unfurl_git_sync::Db) {
    db.index_pending_text(usize::MAX).await.expect("index");
    assert_eq!(db.pending_text().await.expect("count"), 0);
}

/// The id of the row at `key` in the fixture's file.
async fn row_id(db: &unfurl_git_sync::Db, key: &str) -> i64 {
    let sql = format!("SELECT id FROM record WHERE key = '{key}' AND NOT deleted");
    let ids = ids_on(db, &sql, &sql).await;
    assert_eq!(ids.len(), 1, "{key}: {ids:?}");
    ids[0]
}

/// A record whose json changed after its text was indexed, as `rebase_edit`
/// changes a tombstone's, matches its new text and not the old the index
/// still holds.
async fn a_queued_update_matches_its_new_text_alone(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let db = sync.db();
    let key = "git://example.com/quagga.git";
    put_text(
        sync,
        "/repositories",
        key,
        serde_json::json!({"name": "quaggaold"}),
    )
    .await;
    index_all(db).await;
    let id = row_id(db, key).await;
    run_on(
        db,
        &[&format!(
            "UPDATE record SET json = jsonb('{{\"name\": \"quagganew\"}}') WHERE id = {id}"
        )],
        &[&format!(
            "UPDATE record SET json = '{{\"name\": \"quagganew\"}}'::jsonb WHERE id = {id}"
        )],
    )
    .await;
    assert_eq!(db.pending_text().await.expect("count"), 1);
    let stale = ids_on(
        db,
        "SELECT rowid FROM record_text WHERE record_text MATCH '\"quaggaold\"'",
        "SELECT id FROM record_text WHERE body LIKE '%quaggaold%'",
    )
    .await;
    assert_eq!(stale, [id], "the index has the old text");
    let search = |text: &str| keys_of(sync, RecordQuery::default().text(text));
    assert!(search("quaggaold").await.is_empty());
    assert_eq!(search("quagganew").await, [key]);
    index_all(db).await;
    assert!(search("quaggaold").await.is_empty());
    assert_eq!(search("quagganew").await, [key]);
}
crud_test!(a_queued_update_matches_its_new_text_alone);

/// A record deleted before its text was indexed leaves neither an index
/// entry nor a place in the queue, and doesn't match.
async fn a_record_deleted_while_queued_leaves_no_trace(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let db = sync.db();
    index_all(db).await;
    let key = "git://example.com/fleeting.git";
    put_text(
        sync,
        "/repositories",
        key,
        serde_json::json!({"name": "fleetingly"}),
    )
    .await;
    let id = row_id(db, key).await;
    assert_eq!(db.pending_text().await.expect("count"), 1);
    sync.delete_record(Some(TEXT_FILE), "/repositories", key, None, false)
        .await
        .expect("delete");
    let gone = format!("SELECT id FROM record WHERE id = {id}");
    assert!(
        ids_on(db, &gone, &gone).await.is_empty(),
        "the row is deleted"
    );
    let orphans = "SELECT p.id FROM record_text_pending p LEFT JOIN record r ON r.id = p.id \
                   WHERE r.id IS NULL";
    assert!(ids_on(db, orphans, orphans).await.is_empty());
    let found = keys_of(sync, RecordQuery::default().text("fleetingly")).await;
    assert!(found.is_empty(), "{found:?}");
    check_text_index(db, "deleted while queued").await;
}
crud_test!(a_record_deleted_while_queued_leaves_no_trace);

/// With background indexing on, the writes that follow leave the queue
/// empty once it's done, however they overlap it.
async fn the_background_index_empties_the_queue(sync: &SyncedRepo, _tmp: &TempDir) {
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let db = sync.db();
    assert!(
        db.pending_text().await.expect("count") > 0,
        "off by default"
    );
    db.index_text_in_background(true);
    for i in 0..20 {
        let json = serde_json::json!({"name": format!("drained{i:02}")});
        put_text(
            sync,
            "/repositories",
            &format!("git://example.com/d{i}.git"),
            json,
        )
        .await;
    }
    let waited = std::time::Duration::from_secs(20);
    tokio::time::timeout(waited, db.wait_for_text_index())
        .await
        .expect("the drain ends");
    assert_eq!(db.pending_text().await.expect("count"), 0);
    let all = "SELECT id FROM record ORDER BY id";
    assert_eq!(indexed_ids(db).await, ids_on(db, all, all).await);
    let id = row_id(db, "git://example.com/d7.git").await;
    let found = ids_on(
        db,
        "SELECT rowid FROM record_text WHERE record_text MATCH '\"drained07\"'",
        "SELECT id FROM record_text WHERE body LIKE '%drained07%'",
    )
    .await;
    assert_eq!(found, [id]);
}
crud_test!(the_background_index_empties_the_queue);

/// On a database file, a write whose transaction reads before it writes,
/// such as a file's deletion, waits for the background index's
/// transactions rather than failing with the database locked.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_write_that_reads_first_waits_for_the_background_index() {
    let (tmp, url) = file_backed_fixture().await;
    let sync = open_at(tmp.path(), &url).await;
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    sync.db().index_text_in_background(true);
    for round in 0..10 {
        let ops = (0..300)
            .map(|i| BatchOp::Upsert {
                file_path: Some(TEXT_FILE.to_string()),
                path: "/repositories".to_string(),
                key: format!("git://example.com/r{round}-{i}.git"),
                json: serde_json::json!({"name": format!("round{round} record{i}")}),
                expected: None,
                resolve: false,
            })
            .collect();
        sync.apply_batch(ops, true, None).await.expect("batch");
        sync.delete_file(TEXT_FILE, None)
            .await
            .unwrap_or_else(|e| panic!("round {round}: {e}"));
    }
    sync.db().wait_for_text_index().await;
    assert_eq!(sync.db().pending_text().await.expect("count"), 0);
}

/// Two handles on one database file, each writing a batch and then
/// deleting the file, whose transaction reads before it writes: each waits
/// for the other's write lock rather than failing with the database locked.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn writers_contending_on_a_read_first_write_wait_for_each_other() {
    let (tmp, url) = file_backed_fixture().await;
    let first = open_at(tmp.path(), &url).await;
    first
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let second = open_at(tmp.path(), &url).await;
    let write = |sync: SyncedRepo, name: &'static str| async move {
        for round in 0..30 {
            let ops = (0..10)
                .map(|i| BatchOp::Upsert {
                    file_path: Some(TEXT_FILE.to_string()),
                    path: "/repositories".to_string(),
                    key: format!("git://example.com/{name}{round}-{i}.git"),
                    json: serde_json::json!({"name": name}),
                    expected: None,
                    resolve: false,
                })
                .collect();
            sync.apply_batch(ops, true, None)
                .await
                .unwrap_or_else(|e| panic!("{name} round {round}: {e}"));
            match sync.delete_file(TEXT_FILE, None).await {
                Ok(_) | Err(Error::NotFound { .. }) => {}
                Err(e) => panic!("{name} round {round}: {e}"),
            }
        }
    };
    let (a, b) = tokio::join!(
        tokio::spawn(write(first, "first")),
        tokio::spawn(write(second, "second"))
    );
    a.expect("first writer");
    b.expect("second writer");
}

/// While one handle's background index drains a queue of several
/// transactions on a database file, another handle's writes all go
/// through: the drain lets go of the write lock between transactions.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn writes_go_through_while_a_long_queue_drains() {
    const QUEUED: usize = 8000;
    let (tmp, url) = file_backed_fixture().await;
    let draining = open_at(tmp.path(), &url).await;
    draining
        .update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let ops = (0..QUEUED)
        .map(|i| BatchOp::Upsert {
            file_path: Some(TEXT_FILE.to_string()),
            path: "/repositories".to_string(),
            key: format!("git://example.com/queued{i}.git"),
            json: serde_json::json!({"name": format!("queued record {i}")}),
            expected: None,
            resolve: false,
        })
        .collect();
    draining.apply_batch(ops, true, None).await.expect("batch");
    let queued = draining.db().pending_text().await.expect("count");
    assert!(queued >= QUEUED as i64, "{queued}");
    let writer = open_at(tmp.path(), &url).await;
    draining.db().index_text_in_background(true);
    put_text(
        &draining,
        "/repositories",
        "git://example.com/start.git",
        serde_json::json!({"name": "start"}),
    )
    .await;
    let done = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
    let waiter = {
        let (db, done) = (draining.db().clone(), done.clone());
        tokio::spawn(async move {
            db.wait_for_text_index().await;
            done.store(true, std::sync::atomic::Ordering::SeqCst);
        })
    };
    let mut rounds = 0;
    while !done.load(std::sync::atomic::Ordering::SeqCst) {
        let ops = (0..10)
            .map(|i| BatchOp::Upsert {
                file_path: Some(TEXT_FILE.to_string()),
                path: "/repositories".to_string(),
                key: format!("git://example.com/w{rounds}-{i}.git"),
                json: serde_json::json!({"name": "written"}),
                expected: None,
                resolve: false,
            })
            .collect();
        writer
            .apply_batch(ops, true, None)
            .await
            .unwrap_or_else(|e| panic!("write {rounds}, while draining: {e}"));
        rounds += 1;
    }
    waiter.await.expect("waiter");
    // the other handle's last writes, queued after the drain
    put_text(
        &draining,
        "/repositories",
        "git://example.com/end.git",
        serde_json::json!({"name": "end"}),
    )
    .await;
    draining.db().wait_for_text_index().await;
    assert_eq!(draining.db().pending_text().await.expect("count"), 0);
}

/// The write-ahead log files beside the SQLite database `file`.
fn wal_files(file: &std::path::Path) -> Vec<std::path::PathBuf> {
    ["-wal", "-shm"]
        .into_iter()
        .map(|suffix| {
            let mut name = file.as_os_str().to_os_string();
            name.push(suffix);
            std::path::PathBuf::from(name)
        })
        .filter(|f| f.exists())
        .collect()
}

/// After reads and writes through several of the pool's connections at
/// once, closing the database leaves no `-wal` or `-shm` file beside it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn closing_a_database_removes_its_write_ahead_log() {
    let (tmp, url) = file_backed_fixture().await;
    let sync = open_at(tmp.path(), &url).await;
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let writes = (0..4).map(|i| {
        let sync = sync.clone();
        tokio::spawn(async move {
            let key = format!("git://example.com/wal{i}.git");
            put_text(
                &sync,
                "/repositories",
                &key,
                serde_json::json!({"name": "wal"}),
            )
            .await;
            sync.find_records(&RecordQuery::default().path("/repositories"))
                .await
                .expect("find");
        })
    });
    for write in writes.collect::<Vec<_>>() {
        write.await.expect("write");
    }
    let file = tmp.path().join("sync.db");
    assert!(
        !wal_files(&file).is_empty(),
        "the pool wrote through its log"
    );
    sync.db().close().await;
    let left = wal_files(&file);
    assert!(left.is_empty(), "still there: {left:?}");
}

/// Closing a database while its background index drains a long queue
/// waits for the drain's transaction, not the queue: the drain has
/// stopped when it returns, what's left stays queued, and the next open
/// with background indexing on drains it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn closing_a_database_stops_its_drain_at_a_transaction() {
    const QUEUED: usize = 5000;
    let (tmp, url) = file_backed_fixture().await;
    let sync = open_at(tmp.path(), &url).await;
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    let ops = (0..QUEUED)
        .map(|i| BatchOp::Upsert {
            file_path: Some(TEXT_FILE.to_string()),
            path: "/repositories".to_string(),
            key: format!("git://example.com/queued{i}.git"),
            json: serde_json::json!({"name": format!("queued record {i}")}),
            expected: None,
            resolve: false,
        })
        .collect();
    sync.apply_batch(ops, true, None).await.expect("batch");
    let db = sync.db().clone();
    let queued = db.pending_text().await.expect("count");
    db.index_text_in_background(true);
    let start = serde_json::json!({"name": "start"});
    put_text(&sync, "/repositories", "git://example.com/start.git", start).await;
    // the drain has made a start
    while db.pending_text().await.expect("count") >= queued {
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
    let closing = std::time::Instant::now();
    db.close().await;
    let took = closing.elapsed();
    assert!(
        took < std::time::Duration::from_secs(3),
        "close took {took:?}"
    );
    assert!(!db.indexes_text_in_background());
    tokio::time::timeout(
        std::time::Duration::from_millis(100),
        db.wait_for_text_index(),
    )
    .await
    .expect("no drain runs after close");
    drop(sync);

    let reopened = open_at(tmp.path(), &url).await;
    let left = reopened.db().pending_text().await.expect("count");
    assert!(left > 0, "a close stops the drain before it ends");
    let all = "SELECT count(*) FROM record";
    let records: i64 = match reopened.db().pool() {
        unfurl_git_sync::Pool::Sqlite(pool) => sqlx::query_scalar(all).fetch_one(pool).await,
        #[cfg(feature = "postgres")]
        unfurl_git_sync::Pool::Postgres(_) => unreachable!("a SQLite file"),
    }
    .expect("count");
    let indexed: i64 = match reopened.db().pool() {
        unfurl_git_sync::Pool::Sqlite(pool) => {
            sqlx::query_scalar("SELECT count(*) FROM record_text")
                .fetch_one(pool)
                .await
        }
        #[cfg(feature = "postgres")]
        unfurl_git_sync::Pool::Postgres(_) => unreachable!("a SQLite file"),
    }
    .expect("count");
    assert_eq!(indexed + left, records, "each record indexed or queued");
    reopened.db().index_text_in_background(true);
    let end = serde_json::json!({"name": "end"});
    put_text(&reopened, "/repositories", "git://example.com/end.git", end).await;
    reopened.db().wait_for_text_index().await;
    assert_eq!(reopened.db().pending_text().await.expect("count"), 0);
}

/// A database opened read-only, which can't index its queue, finds a queued
/// record by its text.
#[tokio::test]
async fn a_read_only_database_finds_queued_records() {
    use std::fs::{set_permissions, Permissions};
    use std::os::unix::fs::PermissionsExt;

    let tmp = tempfile::tempdir().expect("tempdir");
    common::init_repo_with_fixture(tmp.path()).await;
    let dir = tempfile::tempdir().expect("tempdir");
    let url = format!("sqlite://{}?mode=rwc", dir.path().join("sync.db").display());
    let sync = open_at(tmp.path(), &url).await;
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .expect("update");
    index_all(sync.db()).await;
    let key = "git://example.com/readonly.git";
    put_text(
        &sync,
        "/repositories",
        key,
        serde_json::json!({"name": "unindexedzebu"}),
    )
    .await;
    sync.db().close().await;
    drop(sync);
    let left = wal_files(&dir.path().join("sync.db"));
    assert!(left.is_empty(), "still there: {left:?}");
    set_permissions(dir.path(), Permissions::from_mode(0o555)).expect("chmod");
    let reopened = SyncedRepo::open(
        tmp.path(),
        unfurl_git_sync::DbConfig::Sqlite { url },
        unfurl_git_sync::FormatRegistry::with_builtins(),
    )
    .await;
    let found = match &reopened {
        Ok(sync) => Some((
            sync.db().pending_text().await,
            sync.find_records(&RecordQuery::default().text("unindexedzebu"))
                .await,
            sync.db().index_pending_text(10).await,
        )),
        Err(_) => None,
    };
    set_permissions(dir.path(), Permissions::from_mode(0o755)).expect("chmod");
    reopened.expect("open read-only");
    let (pending, found, indexed) = found.expect("read");
    assert_eq!(pending.expect("count"), 1);
    let keys: Vec<String> = found.expect("find").into_iter().map(|r| r.key).collect();
    assert_eq!(keys, [key]);
    assert!(indexed.is_err(), "can't index: {indexed:?}");
}
