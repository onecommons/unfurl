// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Integration tests for `GET /cloudmap` against a real `SyncedRepo`
//! seeded from the cloudmap fixture in
//! `rust/git-sync/tests/fixtures/expected_cloudmap.yaml`.
//!
//! Reuses the fixture-loading helpers from `rust/git-sync/tests/common`
//! by referencing the same fixture file (relative path) and calling
//! `unfurl_git_sync::git::init_with_files` directly.

use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;
use std::sync::Arc;

use axum::{
    body::Body,
    http::{Request, StatusCode},
    routing::get,
    Router,
};
use serde_json::Value;
use tempfile::TempDir;
use tower::util::ServiceExt;
use unfurl_git_sync::{DbConfig, FormatRegistry, SyncedRepo};
use unfurl_server::cloudmap::{
    encode_page_token, handle_cloudmap, handle_cloudmap_facets, post_cloudmap_local,
    post_cloudmap_proxy, CloudMapState,
};
use unfurl_server::config::Config;
use unfurl_server::AppState;

/// The database a test runs against: Postgres when `UNFURL_TEST_PG_URL`
/// is set, in a schema of its own that's dropped with this; otherwise
/// SQLite, in memory, or `shared` in a file every handle given it uses.
struct TestDb {
    url: String,
    /// The server and the schema, to drop.
    pg: Option<(String, String)>,
    _file: Option<TempDir>,
}

impl TestDb {
    async fn new(shared: bool) -> Self {
        #[cfg(feature = "postgres")]
        if let Some(base) = std::env::var("UNFURL_TEST_PG_URL")
            .ok()
            .filter(|url| !url.is_empty())
        {
            use std::sync::atomic::{AtomicU64, Ordering};
            static NEXT: AtomicU64 = AtomicU64::new(0);
            let schema = format!(
                "server_test_{}_{}",
                std::process::id(),
                NEXT.fetch_add(1, Ordering::Relaxed)
            );
            let pool = sqlx::PgPool::connect(&base).await.expect("connect");
            sqlx::query(&format!("CREATE SCHEMA \"{schema}\""))
                .execute(&pool)
                .await
                .expect("create schema");
            let sep = if base.contains('?') { '&' } else { '?' };
            return TestDb {
                // named for its schema, so teardown can find its sessions
                url: format!(
                    "{base}{sep}options=-c%20search_path%3D{schema}&application_name={schema}"
                ),
                pg: Some((base, schema)),
                _file: None,
            };
        }
        if !shared {
            return TestDb {
                url: "sqlite::memory:".into(),
                pg: None,
                _file: None,
            };
        }
        let dir = tempfile::tempdir().expect("tempdir");
        TestDb {
            url: format!("sqlite://{}?mode=rwc", dir.path().join("sync.db").display()),
            pg: None,
            _file: Some(dir),
        }
    }

    fn config(&self) -> DbConfig {
        match &self.pg {
            #[cfg(feature = "postgres")]
            Some(_) => DbConfig::Postgres {
                url: self.url.clone(),
                max_connections: None,
            },
            _ => DbConfig::Sqlite {
                url: self.url.clone(),
            },
        }
    }
}

impl Drop for TestDb {
    fn drop(&mut self) {
        let Some((base, schema)) = self.pg.take() else {
            return;
        };
        // This runs inside the test's runtime, so the cleanup gets its own.
        std::thread::spawn(move || {
            tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .expect("runtime")
                .block_on(async {
                    let pool = sqlx::PgPool::connect(&base).await.expect("connect");
                    end_sessions_in_a_transaction(&pool, &schema).await;
                    sqlx::query(&format!("DROP SCHEMA \"{schema}\" CASCADE"))
                        .execute(&pool)
                        .await
                        .expect("drop schema");
                })
        })
        .join()
        .expect("drop schema");
    }
}

/// End the test's sessions still idle in a transaction, whose locks would
/// keep its schema from dropping. A dropped sqlx transaction's rollback is
/// sent as its connection goes back to the pool, in a task on the test's
/// runtime; this runs in the test's `Drop`, which blocks that runtime's one
/// thread, so the task can't run until Postgres ends the session at
/// `idle_in_transaction_session_timeout`, a minute later.
async fn end_sessions_in_a_transaction(pool: &sqlx::PgPool, application_name: &str) {
    sqlx::query(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity \
         WHERE application_name = $1 AND state = 'idle in transaction'",
    )
    .bind(application_name)
    .execute(pool)
    .await
    .expect("end sessions");
}

/// A test's checkout, with the database it's indexed in.
struct TestDir {
    tmp: TempDir,
    _db: TestDb,
}

impl TestDir {
    fn path(&self) -> &Path {
        self.tmp.path()
    }
}

const FIXTURE: &str = "../git-sync/tests/fixtures/expected_cloudmap.yaml";
/// The python tests' cloudmap, which current analysis writes.
const PYTHON_FIXTURE: &str = "../../tests/fixtures/expected_cloudmap.yaml";

fn default_config() -> Config {
    Config {
        host: "127.0.0.1".into(),
        port: 0,
        backend_url: None,
        redis_url: None,
        redis_host: None,
        redis_port: 6379,
        redis_password: None,
        redis_db: 0,
        cache_key_prefix: "test::".into(),
        secret: String::new(),
        grant_key_file: None,
        grant_key_fd: None,
        grant_ttl_days: 30,
        proxy_timeout_secs: 1,
        redis_timeout_secs: 1,
        package_digest: String::new(),
        max_body_bytes: 10 * 1024 * 1024,
        batch_window_secs: 0.0,
        worker_poll_interval_secs: 0.05,
        queue_key_ttl_secs: 3600,
        events_budget_secs: 10,
        branch_poll_interval_ms: 50,
        cloudmap_repo: None,
        cloudmap_db_url: None,
        cloudmap_db_pool_size: None,
        clone_root: None,
        cloud_server: "https://unfurl.cloud".into(),
        cloudmap_force: false,
        cloudmap_recover: false,
        trust_checkouts: false,
        pull_timeout: 120,
        push_interval: 60,
        commit_interval: None,
        default_cloudmaps: Vec::new(),
        cloudmap_skip_scan: false,
        scan_abort_level: unfurl_server::config::ScanAbortLevel::Report,
        log_style: None,
        // These fixtures stand in for a server started on a local checkout
        // (`unfurl serve <path>`), which is what turns off the auth_project
        // check. The auth_project tests below build a strict config instead.
        local: Some("/tmp/checkout".into()),
        cors_origins: None,
        command: None,
    }
}

/// A multi-tenant config: `auth_project` is checked against the repository.
fn strict_config() -> Config {
    Config {
        local: None,
        ..default_config()
    }
}

fn make_strict_state(cm: CloudMapState) -> AppState {
    AppState {
        config: Arc::new(strict_config()),
        ..make_state(cm)
    }
}

/// Stand up a fresh git repo seeded with the cloudmap fixture, an
/// in-memory SQLite database, and a configured `SyncedRepo`.
async fn open_cloudmap_state() -> (CloudMapState, TestDir) {
    open_cloudmap_state_from(FIXTURE).await
}

/// [`open_cloudmap_state`] seeded with the cloudmap at `fixture`.
async fn open_cloudmap_state_from(fixture: &str) -> (CloudMapState, TestDir) {
    let fixture =
        std::fs::read(Path::new(env!("CARGO_MANIFEST_DIR")).join(fixture)).expect("fixture exists");
    open_cloudmap_state_with(&[("cloudmap.yaml".to_string(), fixture)]).await
}

/// [`open_cloudmap_state`] seeded with `files`, each a path and its content.
async fn open_cloudmap_state_with(files: &[(String, Vec<u8>)]) -> (CloudMapState, TestDir) {
    let tmp = tempfile::tempdir().expect("tempdir");
    unfurl_git_sync::git::init_with_files(tmp.path(), files, "initial").expect("init repo");

    let db = TestDb::new(false).await;
    let synced = SyncedRepo::open(tmp.path(), db.config(), FormatRegistry::with_builtins())
        .await
        .expect("open SyncedRepo");
    synced
        .update_from_working_dir(unfurl_git_sync::ScanOptions::default())
        .await
        .expect("update_from_working_dir");

    // Re-derive a CloudMapState from the same repo. CloudMapState::open
    // is the public path used in production.
    let cm = CloudMapState::from_synced(synced);
    (cm, TestDir { tmp, _db: db })
}

fn router(state: AppState) -> Router {
    let cloudmap_route = if state.cloudmap.is_some() {
        get(handle_cloudmap).post(post_cloudmap_local)
    } else {
        get(handle_cloudmap).post(post_cloudmap_proxy)
    };
    Router::new()
        .route("/cloudmap", cloudmap_route)
        .route("/cloudmap/facets", get(handle_cloudmap_facets))
        .with_state(state)
}

async fn get_json(app: Router, uri: &str) -> (StatusCode, Value) {
    let req = Request::builder()
        .method("GET")
        .uri(uri)
        .body(Body::empty())
        .unwrap();
    let resp = app.oneshot(req).await.expect("handler");
    let status = resp.status();
    let body_bytes = axum::body::to_bytes(resp.into_body(), 16 * 1024 * 1024)
        .await
        .expect("read body");
    let body: Value = serde_json::from_slice(&body_bytes)
        .unwrap_or(Value::String(String::from_utf8_lossy(&body_bytes).into()));
    (status, body)
}

/// POST with an `auth_project` naming the repo under test. The fixture repos
/// have no remote, so any value satisfies the check; passing one keeps these
/// tests representative of a real client.
async fn post_json(app: Router, body: Value) -> (StatusCode, Value) {
    post_json_as(app, body, Some("onecommons/cloudmap")).await
}

async fn post_json_as(app: Router, body: Value, auth_project: Option<&str>) -> (StatusCode, Value) {
    post_json_with_headers(app, body, auth_project, &[]).await
}

/// [`post_json_as`] plus arbitrary request headers, for the ones the
/// handler reads off the request itself (`X-Unfurl-User`).
async fn post_json_with_headers(
    app: Router,
    body: Value,
    auth_project: Option<&str>,
    headers: &[(&str, &str)],
) -> (StatusCode, Value) {
    let uri = match auth_project {
        Some(p) => format!("/cloudmap?auth_project={}", urlencoding::encode(p)),
        None => "/cloudmap".to_string(),
    };
    let mut builder = Request::builder()
        .method("POST")
        .uri(uri)
        .header("content-type", "application/json");
    for (name, value) in headers {
        builder = builder.header(*name, *value);
    }
    let req = builder
        .body(Body::from(serde_json::to_vec(&body).unwrap()))
        .unwrap();
    let resp = app.oneshot(req).await.expect("handler");
    let status = resp.status();
    let body_bytes = axum::body::to_bytes(resp.into_body(), 16 * 1024 * 1024)
        .await
        .expect("read body");
    let body: Value = serde_json::from_slice(&body_bytes)
        .unwrap_or(Value::String(String::from_utf8_lossy(&body_bytes).into()));
    (status, body)
}

fn make_state(cm: CloudMapState) -> AppState {
    AppState {
        config: Arc::new(default_config()),
        client: reqwest::Client::new(),
        redis: None,
        cloudmap: Some(cm),
        grants: None,
    }
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[tokio::test]
async fn full_document_returns_all_sections() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let (status, body) = get_json(app, "/cloudmap").await;
    assert_eq!(status, StatusCode::OK);
    let obj = body.as_object().expect("response object");
    let result = &obj["result"];
    // The result must contain the cloudmap-shaped sections present in the fixture.
    assert!(result.get("repositories").is_some());
    assert!(result.get("artifacts").is_some());
    // No key was supplied, so nothing was followed and the key is absent.
    assert!(!obj.contains_key("followed"));
}

#[tokio::test]
async fn kind_only_returns_one_section() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let (status, body) = get_json(app, "/cloudmap?kind=repositories").await;
    assert_eq!(status, StatusCode::OK);
    let primary = &body["result"];
    assert!(primary.get("repositories").is_some());
    assert!(
        primary.get("artifacts").is_none(),
        "kind=repositories must not include artifacts"
    );
    assert!(
        body.get("followed").is_none(),
        "no follow was requested, so the key is absent"
    );
}

#[tokio::test]
async fn kind_and_key_returns_single_record() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let key = "git://unfurl.cloud/onecommons/blueprints/odoo.git";
    let uri = format!(
        "/cloudmap?kind=repositories&key={}",
        urlencoding::encode(key)
    );
    let (status, body) = get_json(app, &uri).await;
    assert_eq!(status, StatusCode::OK);
    let primary = &body["result"];
    let repos = primary.get("repositories").expect("repositories section");
    assert_eq!(repos.as_object().unwrap().len(), 1);
    assert!(repos.get(key).is_some(), "expected key under repositories");
    assert!(
        body.get("followed").is_none(),
        "no follow was requested, so the key is absent"
    );
}

#[tokio::test]
async fn missing_key_returns_404() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let (status, _body) = get_json(
        app,
        "/cloudmap?kind=repositories&key=git://no/such/repo.git",
    )
    .await;
    assert_eq!(status, StatusCode::NOT_FOUND);
}

#[tokio::test]
async fn follow_walks_graph_when_key_supplied() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let key = "git://unfurl.cloud/onecommons/blueprints/odoo.git";
    let uri = format!(
        "/cloudmap?kind=repositories&key={}&follow=10",
        urlencoding::encode(key)
    );
    let (status, body) = get_json(app, &uri).await;
    assert_eq!(status, StatusCode::OK);
    let followed = &body["followed"];
    let followed_obj = followed.as_object().expect("followed is object");
    assert!(
        !followed_obj.is_empty(),
        "follow=10 should reach at least one record"
    );

    // The four records expected by the git-sync test fixture (matches
    // run_find_records_follow_walk in test_crud.rs).
    let mut keys: Vec<&str> = Vec::new();
    for (_section, records) in followed_obj {
        for k in records.as_object().expect("records").keys() {
            keys.push(k.as_str());
        }
    }
    keys.sort();
    let mut expected = vec![
        "git://unfurl.cloud/onecommons/blueprints/odoo.git#:.gitlab-ci.yml",
        "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template",
        "git://unfurl.cloud/onecommons/unfurl-types.git",
        "git://unfurl.cloud/onecommons/unfurl-types.git#:.gitlab-ci.yml",
        "git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml",
        "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo",
    ];
    expected.sort();
    assert_eq!(keys, expected);

    // Spot-check: the artifact under odoo.git should declare a TOSCA type.
    let artifacts = followed_obj
        .get("artifacts")
        .and_then(|v| v.as_object())
        .expect("artifacts in followed");
    let ensemble = artifacts
        .get("git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template")
        .expect("ensemble-template artifact");
    assert!(ensemble.get("type").is_some(), "artifact has a type field");

    // Each record carries OCC tokens the client can echo back as a
    // CommitRef on subsequent writes.
    assert!(
        ensemble["unfurl.server.version"].is_i64(),
        "version token present"
    );
    assert!(
        ensemble.get("unfurl.server.commit").is_some(),
        "commit token present (may be null when in-flight)"
    );
}

#[tokio::test]
async fn records_carry_occ_tokens() {
    // Every record in the response — primary or followed — gets
    // `unfurl.server.version` and `unfurl.server.commit` keys.
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let (status, body) = get_json(app, "/cloudmap").await;
    assert_eq!(status, StatusCode::OK);
    let primary = &body["result"];
    let repos = primary
        .get("repositories")
        .and_then(|v| v.as_object())
        .expect("repositories section");
    assert!(!repos.is_empty(), "fixture has at least one repository");
    for (k, record) in repos {
        let obj = record.as_object().expect("record is an object");
        let v = obj
            .get("unfurl.server.version")
            .expect("version token")
            .as_i64()
            .expect("version is i64");
        assert!(v > 0, "{k} has positive version, got {v}");
        // commit token is present (and may be a string OR null).
        let commit = obj.get("unfurl.server.commit").expect("commit token");
        assert!(
            commit.is_string() || commit.is_null(),
            "{k} commit token should be string or null, got {commit:?}"
        );
    }
}

#[tokio::test]
async fn follow_caps_record_count() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let key = "git://unfurl.cloud/onecommons/blueprints/odoo.git";
    // Request follow=2 — only two records should come back even though
    // the BFS could reach more.
    let uri = format!(
        "/cloudmap?kind=repositories&key={}&follow=2",
        urlencoding::encode(key)
    );
    let (status, body) = get_json(app, &uri).await;
    assert_eq!(status, StatusCode::OK);
    let followed = &body["followed"];
    let total: usize = followed
        .as_object()
        .unwrap()
        .values()
        .map(|sec| sec.as_object().map(|m| m.len()).unwrap_or(0))
        .sum();
    assert_eq!(total, 2, "follow=2 caps the followed set at 2 records");
}

#[tokio::test]
async fn follow_zero_omits_followed() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let key = "git://unfurl.cloud/onecommons/blueprints/odoo.git";
    let uri = format!(
        "/cloudmap?kind=repositories&key={}&follow=0",
        urlencoding::encode(key)
    );
    let (status, body) = get_json(app, &uri).await;
    assert_eq!(status, StatusCode::OK);
    assert!(
        body.get("followed").is_none(),
        "follow=0 asks for no walk, so the key is absent"
    );
}

#[tokio::test]
async fn follow_without_key_walks_from_the_matches() {
    // A walk needs no starting key: it seeds from every record the query
    // selected, so a filtered query returns its neighbourhood.
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let (status, body) = get_json(app, "/cloudmap?kind=repositories&follow=100").await;
    assert_eq!(status, StatusCode::OK);
    let roots = body["result"]["repositories"]
        .as_object()
        .expect("repositories");
    assert!(!roots.is_empty(), "fixture should have roots to walk from");

    let followed = body["followed"].as_object().expect("followed");
    assert!(
        !followed.is_empty(),
        "the repositories reference records in other sections: {body:?}"
    );
    let reached: Vec<&String> = followed.keys().collect();
    assert!(
        reached.iter().any(|s| *s != "repositories"),
        "should reach other sections: {reached:?}"
    );
}

#[tokio::test]
async fn follow_caps_a_keyless_walk() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let (status, body) = get_json(app, "/cloudmap?kind=repositories&follow=3").await;
    assert_eq!(status, StatusCode::OK);
    let total: usize = body["followed"]
        .as_object()
        .expect("followed")
        .values()
        .map(|sec| sec.as_object().map(|m| m.len()).unwrap_or(0))
        .sum();
    assert_eq!(total, 3, "follow caps the walk regardless of root count");
}

/// A record's text as `text=` searches it, with its ASCII letters lowered:
/// its key, its map keys with a character outside `[A-Za-z0-9_]` except its
/// own `type`'s, and its strings.
fn record_text(key: &str, record: &Value) -> String {
    fn data_key(name: &str) -> bool {
        name.chars().any(|c| !c.is_ascii_alphanumeric() && c != '_')
    }
    fn walk(value: &Value, keys: bool, items: &mut Vec<String>) {
        match value {
            Value::String(s) => items.push(s.clone()),
            Value::Array(values) => values.iter().for_each(|v| walk(v, keys, items)),
            Value::Object(map) => {
                for (name, v) in map {
                    if keys && data_key(name) {
                        items.push(name.clone());
                    }
                    walk(v, keys, items);
                }
            }
            _ => {}
        }
    }
    let mut items = vec![key.to_string()];
    match record {
        Value::Object(map) => {
            for (name, v) in map {
                if name != "type" && data_key(name) {
                    items.push(name.clone());
                }
                walk(v, name != "type", &mut items);
            }
        }
        _ => walk(record, true, &mut items),
    }
    items.join("\n").to_ascii_lowercase()
}

/// The `(section, key)` of each record a `/cloudmap` response returned.
fn returned(body: &Value) -> Vec<(String, String)> {
    let mut found = Vec::new();
    for (section, records) in body["result"].as_object().into_iter().flatten() {
        for key in records.as_object().into_iter().flatten().map(|(k, _)| k) {
            found.push((section.clone(), key.clone()));
        }
    }
    found
}

/// `text=` finds the records whose text contains it, ignoring the case of
/// ASCII letters; one with no match finds none.
#[tokio::test]
async fn get_text_searches_a_records_text() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let (status, body) = get_json(router(make_state(cm.clone())), "/cloudmap?text=oDoO").await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert!(!returned(&body).is_empty(), "{body:?}");
    for records in body["result"]
        .as_object()
        .into_iter()
        .flatten()
        .map(|(_, r)| r)
    {
        for (key, record) in records.as_object().into_iter().flatten() {
            assert!(record_text(key, record).contains("odoo"), "{key}: {record}");
        }
    }

    let (status, body) = get_json(router(make_state(cm)), "/cloudmap?text=zzqqxxnomatch").await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(returned(&body), Vec::<(String, String)>::new());
}

/// A text that can't be searched for is the client's error, on both
/// endpoints that take one.
#[tokio::test]
async fn get_text_that_cant_be_searched_for_is_a_400() {
    let (cm, _tmp) = open_cloudmap_state().await;
    for uri in [
        "/cloudmap?text=ab",
        "/cloudmap/facets?group_by=/type&text=ab",
    ] {
        let (status, body) = get_json(router(make_state(cm.clone())), uri).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{uri}: {body:?}");
        assert!(
            body.to_string().contains("letters or digits"),
            "{uri}: {body:?}"
        );
    }
}

/// `text=` combines with `filter`: a record has to match both.
#[tokio::test]
async fn get_text_combines_with_filter() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let (_, by_text) = get_json(router(make_state(cm.clone())), "/cloudmap?text=unfurl").await;
    assert!(returned(&by_text).len() > 1, "{by_text:?}");
    let uri = format!(
        "/cloudmap?text=unfurl&filter={}",
        urlencoding::encode("/metadata/topics=documentation")
    );
    let (status, body) = get_json(router(make_state(cm)), &uri).await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    let std = (
        "repositories".to_string(),
        "git://unfurl.cloud/onecommons/std.git".to_string(),
    );
    assert_eq!(returned(&body), [std]);
}

#[tokio::test]
async fn get_filter_searches_record_contents() {
    // `filter=<json pointer>=<value>` is pushed into the SQL WHERE clause
    // (`json_each`), so the database does the filtering. The same predicate
    // covers arrays, objects and scalars: no record shape is assumed.
    let (cm, _tmp) = open_cloudmap_state().await;

    // an array: `metadata/topics` contains the value
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(
        app,
        &format!(
            "/cloudmap?filter={}",
            urlencoding::encode("/metadata/topics=documentation")
        ),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let repositories = body["result"]["repositories"]
        .as_object()
        .expect("repositories matched");
    assert_eq!(
        repositories.keys().collect::<Vec<_>>(),
        vec!["git://unfurl.cloud/onecommons/std.git"],
        "unexpected match: {body:?}"
    );
    assert!(
        body["result"].get("artifacts").is_none(),
        "sections without a match are omitted: {body:?}"
    );

    // `exists`: a path read whole, here a key under the sources map
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(
        app,
        &format!(
            "/cloudmap?exists={}",
            urlencoding::encode(
                "/metadata/discovery/sources/git:~1~1github.com~1onecommons~1unfurl.git#:unfurl~1cloudmap~1oci.py#OCIArtifactAnalyzer"
            )
        ),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let artifacts = body["result"]["artifacts"]
        .as_object()
        .expect("artifacts matched");
    assert_eq!(
        artifacts.keys().collect::<Vec<_>>(),
        vec!["pkg:oci/odoo?repository_url=docker.io/bitnami/odoo"],
        "unexpected match: {body:?}"
    );

    // a scalar: `metadata/homepage_url` equals the url
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(
        app,
        &format!(
            "/cloudmap?filter={}",
            urlencoding::encode("/metadata/homepage_url=https://unfurl.cloud/feb20a/dashboard")
        ),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        body["result"]["repositories"].as_object().map(|m| m.len()),
        Some(1),
        "one repository should match: {body:?}"
    );

    // combines with `kind`
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(
        app,
        &format!(
            "/cloudmap?kind=repositories&filter={}",
            urlencoding::encode("/metadata/homepage_url=https://unfurl.cloud/feb20a/dashboard")
        ),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        body["result"]["repositories"].as_object().map(|m| m.len()),
        Some(1)
    );

    // no match -> empty document, not an error
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(
        app,
        &format!(
            "/cloudmap?filter={}",
            urlencoding::encode("/metadata/homepage_url=https://nope.example.com")
        ),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert!(
        body["result"]
            .as_object()
            .map(|m| m.is_empty())
            .unwrap_or(false),
        "no matches should return an empty document: {body:?}"
    );

    // malformed filter -> 400. A filter with no "=" is an existence test
    // rather than an error, so this uses an empty path segment instead.
    let app = router(make_state(cm));
    let (status, body) = get_json(app, "/cloudmap?filter=//empty/segment").await;
    assert_eq!(status, StatusCode::BAD_REQUEST, "{body:?}");
}

// ---------------------------------------------------------------------------
// POST /cloudmap tests
// ---------------------------------------------------------------------------

/// Helper: read the current `version` of an existing record via GET.
async fn read_version(cm: CloudMapState, kind: &str, key: &str) -> i64 {
    let app = router(make_state(cm));
    let uri = format!("/cloudmap?kind={}&key={}", kind, urlencoding::encode(key));
    let (status, body) = get_json(app, &uri).await;
    assert_eq!(status, StatusCode::OK);
    body["result"][kind][key]["unfurl.server.version"]
        .as_i64()
        .expect("version present")
}

#[tokio::test]
async fn post_upsert_writes_record() {
    let (cm, tmp) = open_cloudmap_state().await;
    let key = "git://unfurl.cloud/onecommons/std.git";
    let head = head_oid(tmp.path());

    let v_before = read_version(cm.clone(), "repositories", key).await;

    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({
        "repositories": {
            key: { "name": "renamed-via-post" },
        }
    });
    let (status, response) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK);
    // The Rust handler stages records as in-flight (no git commit yet), so
    // `commit` reports the repository's unchanged HEAD — same as the Python
    // handler answering with `repo.revision` when it didn't commit either. The
    // OCC token for a staged write is `queueid`, not this.
    assert_eq!(
        response.get("commit").and_then(Value::as_str),
        Some(head.as_str()),
        "staged write should report the unchanged HEAD: {response:?}"
    );

    // GET confirms the new value is visible and the row's version
    // advanced past `v_before`.
    let v_after = read_version(cm, "repositories", key).await;
    assert!(
        v_after > v_before,
        "version should advance: {v_before} → {v_after}"
    );
}

#[tokio::test]
async fn post_and_get_every_section() {
    // The handler keeps two independent lists of cloudmap sections -- `KIND_TO_PATH`
    // for reads and the `collect!` calls for writes -- and a section missing from
    // either fails silently: the POST answers 200 and writes nothing, or the GET
    // can't map the kind. `components` was missing from both.
    //
    // The list below is deliberately *not* derived from the handler's: a test that
    // iterated over `KIND_TO_PATH` would skip exactly the section that went missing.
    let cases: Vec<(&str, &str, serde_json::Value)> = vec![
        (
            "repositories",
            "git://example.com/new-repo.git",
            serde_json::json!({ "path": "example/new-repo" }),
        ),
        (
            "artifacts",
            "pkg:oci/new-image?repository_url=docker.io/library/new-image",
            serde_json::json!({ "digest": "sha256:abc" }),
        ),
        (
            "components",
            "software.PostgresSchema@example.org",
            serde_json::json!({}),
        ),
        (
            "services",
            "https://example.com/new-service",
            serde_json::json!({ "access": "public" }),
        ),
        (
            "instantiations",
            "https://ci.example.com/runs/42",
            serde_json::json!({ "revision": "abc123" }),
        ),
        (
            "types",
            "NewType@example.org",
            serde_json::json!({ "kind": "component" }),
        ),
    ];

    let (cm, _tmp) = open_cloudmap_state().await;
    for (kind, key, extra) in cases {
        let title = format!("posted-{kind}");
        let mut record = extra.as_object().cloned().unwrap_or_default();
        record.insert(
            "metadata".to_string(),
            serde_json::json!({ "title": title }),
        );
        let body = serde_json::json!({ kind: { key: record } });

        let (status, response) = post_json(router(make_state(cm.clone())), body).await;
        assert_eq!(status, StatusCode::OK, "POST {kind} failed: {response:?}");

        let uri = format!("/cloudmap?kind={kind}&key={}", urlencoding::encode(key));
        let (status, got) = get_json(router(make_state(cm.clone())), &uri).await;
        assert_eq!(status, StatusCode::OK, "GET {kind} failed: {got:?}");
        assert_eq!(
            got["result"][kind][key]["metadata"]["title"].as_str(),
            Some(title.as_str()),
            "{kind}/{key} did not round trip: {got:?}"
        );
    }
}

#[tokio::test]
async fn post_creates_new_record_in_default_file() {
    use unfurl_git_sync::SyncedRepo;

    // Construct the SyncedRepo separately so the test can inspect
    // file_path on the new record.
    let tmp = tempfile::tempdir().expect("tempdir");
    let fixture =
        std::fs::read(Path::new(env!("CARGO_MANIFEST_DIR")).join(FIXTURE)).expect("fixture exists");
    unfurl_git_sync::git::init_with_files(
        tmp.path(),
        &[("cloudmap.yaml".to_string(), fixture)],
        "initial",
    )
    .expect("init repo");
    let _db = TestDb::new(false).await;
    let synced = SyncedRepo::open(
        tmp.path(),
        _db.config(),
        unfurl_git_sync::FormatRegistry::with_builtins(),
    )
    .await
    .expect("open SyncedRepo");
    synced
        .update_from_working_dir(unfurl_git_sync::ScanOptions::default())
        .await
        .expect("update");

    // Default file path was set on first sync.
    let wt = synced.get_worktree().await.expect("get_worktree");
    assert_eq!(wt.default_file_path.as_deref(), Some("cloudmap.yaml"));

    let cm = CloudMapState::from_synced(synced.clone());
    let app = router(make_state(cm));
    let new_url = "git://example.com/brand-new.git";
    let body = serde_json::json!({
        "repositories": {
            new_url: { "name": "brand-new" },
        }
    });
    let (status, _echo) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK);

    // The new record's file_path must be the worktree default.
    let rec = synced
        .get_record("cloudmap.yaml", "/repositories", new_url)
        .await
        .expect("get_record")
        .expect("present");
    assert_eq!(rec.file_path, "cloudmap.yaml");
    assert_eq!(rec.json["name"], "brand-new");
}

#[tokio::test]
async fn post_deleted_marker_deletes_record() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let key = "git://unfurl.cloud/onecommons/std.git";
    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({
        "repositories": {
            key: {"unfurl.server.deleted": true},
        }
    });
    let (status, echo) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK);
    assert!(echo["repositories"][key].is_null());

    // The record is now hidden (tombstoned) — GET returns 404 for the
    // single-key filter.
    let app = router(make_state(cm));
    let (status, _) = get_json(
        app,
        &format!(
            "/cloudmap?kind=repositories&key={}",
            urlencoding::encode(key)
        ),
    )
    .await;
    assert_eq!(status, StatusCode::NOT_FOUND);
}

#[tokio::test]
async fn post_with_stale_version_returns_409() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let key = "git://unfurl.cloud/onecommons/std.git";
    let v_before = read_version(cm.clone(), "repositories", key).await;

    // First write succeeds and bumps the version.
    let app = router(make_state(cm.clone()));
    let _ = post_json(
        app,
        serde_json::json!({
            "repositories": { key: { "name": "v2" } }
        }),
    )
    .await;

    // Second write submits the *stale* version → 409.
    let app = router(make_state(cm));
    let body = serde_json::json!({
        "repositories": {
            key: {
                "name": "v3",
                "unfurl.server.version": v_before,
            }
        }
    });
    let (status, body) = post_json(app, body).await;
    assert_eq!(status, StatusCode::CONFLICT);
    assert_eq!(body["error"], "conflict");
    assert_eq!(body["section"], "repositories");
    assert_eq!(body["key"], key);
}

/// A write with `unfurl.server.version: 0` adds a record: it goes through
/// where the key is new, and is refused where a record is already there.
#[tokio::test]
async fn post_with_version_zero_adds_only_a_new_record() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let added = "git://example.com/added.git";
    let body = |key: &str, name: &str| {
        serde_json::json!({
            "repositories": { key: { "name": name, "unfurl.server.version": 0 } }
        })
    };
    let (status, _) = post_json(router(make_state(cm.clone())), body(added, "first")).await;
    assert_eq!(status, StatusCode::OK);

    let (status, body) = post_json(router(make_state(cm.clone())), body(added, "second")).await;
    assert_eq!(status, StatusCode::CONFLICT);
    assert_eq!(body["error"], "conflict");
    assert_eq!(body["key"], added);

    let existing = "git://unfurl.cloud/onecommons/std.git";
    let (status, _) = post_json(
        router(make_state(cm)),
        serde_json::json!({
            "repositories": { existing: { "name": "mine", "unfurl.server.version": 0 } }
        }),
    )
    .await;
    assert_eq!(status, StatusCode::CONFLICT);
}

#[tokio::test]
async fn post_with_oid_token_succeeds_when_matches() {
    use unfurl_git_sync::SyncedRepo;

    // Need to commit first so a real oid exists. Reconstruct so we
    // can drive `commit_repository`.
    let tmp = tempfile::tempdir().expect("tempdir");
    let fixture =
        std::fs::read(Path::new(env!("CARGO_MANIFEST_DIR")).join(FIXTURE)).expect("fixture exists");
    unfurl_git_sync::git::init_with_files(
        tmp.path(),
        &[("cloudmap.yaml".to_string(), fixture)],
        "initial",
    )
    .expect("init repo");
    let _db = TestDb::new(false).await;
    let synced = SyncedRepo::open(
        tmp.path(),
        _db.config(),
        unfurl_git_sync::FormatRegistry::with_builtins(),
    )
    .await
    .expect("open SyncedRepo");
    synced
        .update_from_working_dir(unfurl_git_sync::ScanOptions::default())
        .await
        .expect("update");

    let key = "git://unfurl.cloud/onecommons/std.git";
    // Mutate, save, commit so the record now has a non-null commit_id.
    synced
        .upsert_record(
            None,
            "/repositories",
            key,
            serde_json::json!({"name": "via-test"}),
            None,
            false,
        )
        .await
        .expect("upsert");
    synced.save_changes().await.expect("save");
    let oid = synced
        .commit_repository("test", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("returned");
    let rec = synced
        .get_record("cloudmap.yaml", "/repositories", key)
        .await
        .expect("get")
        .expect("present");
    assert_eq!(rec.commit_id, Some(oid));

    // POST with the matching commit oid → success.
    let cm = CloudMapState::from_synced(synced);
    let app = router(make_state(cm));
    let body = serde_json::json!({
        "repositories": {
            key: {
                "name": "post-commit",
                "unfurl.server.commit": oid,
            }
        }
    });
    let (status, _) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK);
}

#[tokio::test]
async fn post_schema_violation_returns_422() {
    // The cloudmap schema declares `protocols` as an array of
    // strings; a string fails serde-deser into the typed
    // `generated::CloudMapDocument`. axum's `Json` extractor
    // returns 422 automatically on shape mismatch.
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let key = "git://unfurl.cloud/onecommons/std.git";
    let body = serde_json::json!({
        "repositories": {
            key: {
                "path": "onecommons/std",
                "protocols": "not-an-array",
            }
        }
    });
    let (status, _body) = post_json(app, body).await;
    assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY);
}

#[tokio::test]
async fn post_another_kinds_metadata_key_returns_422() {
    // `license_url` is repository metadata, so a component can't carry it,
    // and Python would refuse to load a cloudmap file that held this record.
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({
        "components": {
            "label@example.com": {
                "status": "production",
                "metadata": { "license_url": "https://example.com/LICENSE" }
            }
        }
    });
    let (status, body) = post_json(app, body).await;
    assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY, "{body:?}");
    assert_eq!(body["code"], "VALIDATION_ERROR", "{body:?}");
    let message = body["message"].as_str().unwrap_or_default();
    assert!(message.contains("license_url"), "{body:?}");
    let app = router(make_state(cm));
    let (s, _) = get_json(app, "/cloudmap?kind=components&key=label@example.com").await;
    assert_eq!(s, StatusCode::NOT_FOUND, "the component was written");
}

#[tokio::test]
async fn post_unprefixed_custom_property_returns_422() {
    // A record property the schema doesn't declare needs an authority
    // prefix. git-sync's `validate_record` checks it, and an invalid record
    // fails the whole request: the valid one beside it isn't written either.
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({
        "repositories": {
            "fresh-key": { "name": "fresh" },
            "custom-key": { "name": "custom", "notes": "x" },
        }
    });
    let (status, body) = post_json(app, body).await;
    assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY, "{body:?}");
    assert_eq!(body["code"], "VALIDATION_ERROR", "{body:?}");
    let message = body["message"].as_str().unwrap_or_default();
    assert!(
        message.contains("custom-key") && message.contains("notes"),
        "{body:?}"
    );
    for key in ["fresh-key", "custom-key"] {
        let app = router(make_state(cm.clone()));
        let (s, _) = get_json(app, &format!("/cloudmap?kind=repositories&key={key}")).await;
        assert_eq!(s, StatusCode::NOT_FOUND, "{key} was written");
    }

    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({
        "repositories": { "custom-key": { "name": "custom", "org.example.notes": "x" } }
    });
    let (status, body) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    let app = router(make_state(cm));
    let (s, body) = get_json(app, "/cloudmap?kind=repositories&key=custom-key").await;
    assert_eq!(s, StatusCode::OK);
    assert_eq!(
        body["result"]["repositories"]["custom-key"]["org.example.notes"], "x",
        "{body:?}"
    );
}

#[tokio::test]
async fn post_default_atomic_rolls_back_partial_batch() {
    // Default mode (atomic flag absent → true): a single conflict in
    // the batch must roll back every other write.
    let (cm, _tmp) = open_cloudmap_state().await;
    let tracked_key = "git://unfurl.cloud/onecommons/std.git";
    let v_before = read_version(cm.clone(), "repositories", tracked_key).await;

    // Out-of-band update advances the version on `tracked_key` so the
    // batch's stale token will conflict.
    let app = router(make_state(cm.clone()));
    let _ = post_json(
        app,
        serde_json::json!({
            "repositories": { tracked_key: { "name": "v2" } }
        }),
    )
    .await;

    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({
        "repositories": {
            "fresh-key": { "name": "fresh" },
            tracked_key: {
                "name": "v3",
                "unfurl.server.version": v_before, // stale
            },
        }
    });
    let (status, body) = post_json(app, body).await;
    assert_eq!(status, StatusCode::CONFLICT);
    assert_eq!(body["error"], "conflict");
    // Atomic rollback: applied is empty, fresh-key did not commit.
    assert_eq!(
        body["applied"].as_array().expect("applied array").len(),
        0,
        "atomic mode: applied must be empty, got {body:?}"
    );
    // The fresh key must not exist.
    let app = router(make_state(cm.clone()));
    let (s, _) = get_json(app, "/cloudmap?kind=repositories&key=fresh-key").await;
    assert_eq!(s, StatusCode::NOT_FOUND);
}

#[tokio::test]
async fn post_non_atomic_skips_failures_and_commits_rest() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let tracked_key = "git://unfurl.cloud/onecommons/std.git";
    let v_before = read_version(cm.clone(), "repositories", tracked_key).await;

    // OOB update so the stale token will conflict.
    let app = router(make_state(cm.clone()));
    let _ = post_json(
        app,
        serde_json::json!({
            "repositories": { tracked_key: { "name": "v2" } }
        }),
    )
    .await;

    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({
        "atomic": false,
        "repositories": {
            "fresh-key": { "name": "fresh" },
            tracked_key: {
                "name": "v3",
                "unfurl.server.version": v_before,
            },
            "another-fresh": { "name": "after" },
        }
    });
    let (status, body) = post_json(app, body).await;
    assert_eq!(status, StatusCode::CONFLICT, "{body}");
    let applied = body["applied"].as_array().expect("applied array");
    assert_eq!(
        applied.len(),
        2,
        "expected fresh + after to land, got {body}"
    );
    let applied_keys: Vec<&str> = applied
        .iter()
        .map(|a| a["key"].as_str().expect("key str"))
        .collect();
    assert!(applied_keys.contains(&"fresh-key"));
    assert!(applied_keys.contains(&"another-fresh"));
    let failed = body["failed"].as_array().expect("failed array");
    assert_eq!(failed.len(), 1);
    assert_eq!(failed[0]["key"], tracked_key);
    assert_eq!(failed[0]["error"], "conflict");
    // The fresh records should be retrievable.
    for k in ["fresh-key", "another-fresh"] {
        let app = router(make_state(cm.clone()));
        let (s, _) = get_json(
            app,
            &format!("/cloudmap?kind=repositories&key={}", urlencoding::encode(k)),
        )
        .await;
        assert_eq!(s, StatusCode::OK, "expected {k} to exist");
    }
}

#[tokio::test]
async fn post_success_returns_applied_list() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let body = serde_json::json!({
        "repositories": {
            "k1": { "name": "one" },
            "k2": { "name": "two" },
        }
    });
    let (status, body) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK);
    let applied = body["applied"].as_array().expect("applied array");
    assert_eq!(applied.len(), 2);
    let keys: std::collections::BTreeSet<&str> = applied
        .iter()
        .map(|a| a["key"].as_str().expect("key str"))
        .collect();
    assert!(keys.contains("k1"));
    assert!(keys.contains("k2"));
    for entry in applied {
        assert_eq!(entry["section"], "repositories");
        assert!(entry["version"].is_i64());
    }
}

#[tokio::test]
async fn post_proxies_when_cloudmap_unconfigured() {
    // No cloudmap state → proxy::forward runs. The default_config()
    // backend points at 127.0.0.1:1 (port 0 + 1) which isn't
    // listening, so the proxy should return 502 Bad Gateway.
    let state = AppState {
        config: Arc::new(default_config()),
        client: reqwest::Client::new(),
        redis: None,
        cloudmap: None,
        grants: None,
    };
    let app = router(state);
    let body = serde_json::json!({});
    let (status, _) = post_json(app, body).await;
    assert!(
        status.is_server_error() || status == StatusCode::BAD_GATEWAY,
        "expected proxy failure (no python backend running), got {status}"
    );
}

// ---------------------------------------------------------------------------
// `type` query filter
// ---------------------------------------------------------------------------

#[tokio::test]
async fn type_filter_matches_declared_type() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let (status, body) = get_json(app, "/cloudmap?type=cloudmap.artifacts.ci.GitLabPipeline").await;
    assert_eq!(status, StatusCode::OK);
    let primary = body["result"].as_object().expect("primary object");
    assert_eq!(
        primary.keys().collect::<Vec<_>>(),
        vec!["artifacts"],
        "only artifacts declare the pipeline type"
    );
    let artifacts = primary["artifacts"].as_object().expect("artifacts");
    assert_eq!(artifacts.len(), 4, "keys: {:?}", artifacts.keys());
    assert!(artifacts.keys().all(|k| k.ends_with(".gitlab-ci.yml")));
    assert!(
        body.get("followed").is_none(),
        "no follow was requested, so the key is absent"
    );
}

#[tokio::test]
async fn type_filter_matches_subtypes_via_extends() {
    // services/https://example.com/oodo declares type `Odoo@…`, whose
    // type record (transitively) extends `SoftwareService@…` —
    // querying the base type must match the subtype-declaring record.
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let t = "SoftwareService@unfurl.cloud/onecommons/std:generic_types";
    let (status, body) = get_json(app, &format!("/cloudmap?type={}", urlencoding::encode(t))).await;
    assert_eq!(status, StatusCode::OK);
    let primary = body["result"].as_object().expect("primary object");
    assert_eq!(primary.keys().collect::<Vec<_>>(), vec!["services"]);
    let services = primary["services"].as_object().expect("services");
    assert!(services.contains_key("https://example.com/oodo"));
}

#[tokio::test]
async fn type_filter_repeats_as_any_of() {
    // unlike a repeated `filter`, a record of any one of the types is
    // selected, a subtype's included
    let (cm, _tmp) = open_cloudmap_state().await;
    let state = make_state(cm);
    let types = format!(
        "type=cloudmap.artifacts.ci.GitLabPipeline&type={}",
        urlencoding::encode("SoftwareService@unfurl.cloud/onecommons/std:generic_types")
    );
    let (status, body) = get_json(router(state.clone()), &format!("/cloudmap?{types}")).await;
    assert_eq!(status, StatusCode::OK);
    let primary = body["result"].as_object().expect("primary object");
    assert_eq!(
        primary["artifacts"].as_object().expect("artifacts").len(),
        4
    );
    assert!(primary["services"]
        .get("https://example.com/oodo")
        .is_some());

    let (status, body) = get_json(
        router(state),
        &format!("/cloudmap/facets?group_by=type&{types}"),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["total"], 5, "{body}");
}

// ---------------------------------------------------------------------------
// `rels`: the relationships a follow walk takes
// ---------------------------------------------------------------------------

const BLUEPRINTS: &str = "/cloudmap?kind=artifacts&type=cloudmap.artifacts.tosca.ServiceTemplate";
const ODOO_TEMPLATE: &str =
    "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template";

/// Each section of a cloudmap document, with its keys.
fn sections(doc: &Value) -> BTreeMap<String, BTreeSet<String>> {
    doc.as_object()
        .expect("a document")
        .iter()
        .map(|(section, records)| {
            let keys = records.as_object().expect("records").keys().cloned();
            (section.clone(), keys.collect())
        })
        .collect()
}

#[tokio::test]
async fn rels_follows_the_relationships_named_one_hop_out() {
    let (cm, _tmp) = open_cloudmap_state_from(PYTHON_FIXTURE).await;
    let state = make_state(cm);
    let uri = format!(
        "{BLUEPRINTS}&follow=100&rels=instantiates,repository\
         &select=/instantiates,/dependencies,/metadata/title,/name,/extends,/protocols"
    );
    let (status, body) = get_json(router(state.clone()), &uri).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    let template = BTreeMap::from([(
        "artifacts".to_string(),
        BTreeSet::from([ODOO_TEMPLATE.to_string()]),
    )]);
    assert_eq!(sections(&body["result"]), template);
    let followed = BTreeMap::from([
        (
            "repositories".to_string(),
            BTreeSet::from(["git://unfurl.cloud/onecommons/blueprints/odoo.git".to_string()]),
        ),
        (
            "types".to_string(),
            BTreeSet::from(["Odoo@unfurl.cloud/onecommons/blueprints/odoo".to_string()]),
        ),
    ]);
    assert_eq!(sections(&body["followed"]), followed);
    assert!(body.get("followed_truncated").is_none(), "{body}");

    // one hop: odoo.git's own `contains` isn't walked
    let uri = format!("{BLUEPRINTS}&follow=100&rels=repository,contains");
    let (_, body) = get_json(router(state), &uri).await;
    let repository = BTreeMap::from([(
        "repositories".to_string(),
        BTreeSet::from(["git://unfurl.cloud/onecommons/blueprints/odoo.git".to_string()]),
    )]);
    assert_eq!(sections(&body["followed"]), repository);
}

#[tokio::test]
async fn followed_truncated_says_the_limit_left_records_out() {
    let (cm, _tmp) = open_cloudmap_state_from(PYTHON_FIXTURE).await;
    let state = make_state(cm);
    let uri = format!("{BLUEPRINTS}&follow=1&rels=instantiates,repository");
    let (status, body) = get_json(router(state.clone()), &uri).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    let found: usize = sections(&body["followed"])
        .values()
        .map(BTreeSet::len)
        .sum();
    assert_eq!(found, 1);
    assert_eq!(body["followed_truncated"], true);

    // without `rels` too
    let repository = format!(
        "/cloudmap?kind=repositories&key={}",
        urlencoding::encode("git://unfurl.cloud/onecommons/blueprints/odoo.git")
    );
    let (_, body) = get_json(router(state.clone()), &format!("{repository}&follow=2")).await;
    assert_eq!(body["followed_truncated"], true, "{body}");
    let (_, body) = get_json(router(state), &format!("{repository}&follow=1000")).await;
    assert!(body.get("followed_truncated").is_none(), "{body}");
}

#[tokio::test]
async fn rels_names_only_relationships_the_walk_has() {
    let (cm, _tmp) = open_cloudmap_state_from(PYTHON_FIXTURE).await;
    let state = make_state(cm);
    let (status, body) = get_json(
        router(state.clone()),
        &format!("{BLUEPRINTS}&follow=10&rels=instantiates,nosuch"),
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
    assert!(body.to_string().contains("nosuch"), "{body}");
    // without a walk there's nothing for it to restrict
    let (status, body) = get_json(router(state), &format!("{BLUEPRINTS}&rels=nosuch")).await;
    assert_eq!(status, StatusCode::OK, "{body}");
}

#[tokio::test]
async fn rels_paths_take_a_relationship_per_hop() {
    let (cm, _tmp) = open_cloudmap_state_from(PYTHON_FIXTURE).await;
    let state = make_state(cm.clone());
    let odoo = "git://unfurl.cloud/onecommons/blueprints/odoo.git";
    let from_instantiation = "/cloudmap?kind=instantiations&follow=10";

    // the instantiation's source, then on to that artifact's repository
    let uri = format!("{from_instantiation}&rels=source");
    let (status, body) = get_json(router(state.clone()), &uri).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    let source = BTreeMap::from([(
        "artifacts".to_string(),
        BTreeSet::from([ODOO_TEMPLATE.to_string()]),
    )]);
    assert_eq!(sections(&body["followed"]), source);
    let template_id = body["followed"]["artifacts"][ODOO_TEMPLATE]["unfurl.server.id"].clone();
    let uri = format!("{from_instantiation}&rels=source/repository");
    let (status, body) = get_json(router(state.clone()), &uri).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    let repository = BTreeMap::from([(
        "repositories".to_string(),
        BTreeSet::from([odoo.to_string()]),
    )]);
    let mut both = source.clone();
    both.extend(repository.clone());
    assert_eq!(sections(&body["followed"]), both);

    // through the source when the client already holds it
    let uri = format!("{from_instantiation}&rels=source/repository&exclude={template_id}");
    let (status, body) = get_json(router(state.clone()), &uri).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(sections(&body["followed"]), repository);

    // a type's source, then the types that artifact's dependencies name
    let key = "PathTest@example.org";
    let (status, _) = post_json(
        router(state.clone()),
        serde_json::json!({"types": {key: {"name": key, "kind": "component", "source": ODOO_TEMPLATE}}}),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let uri = format!("/cloudmap?kind=types&key={key}&follow=20&rels=source/dependencies");
    let (status, body) = get_json(router(state.clone()), &uri).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    let mut dependencies = source.clone();
    dependencies.insert(
        "types".to_string(),
        BTreeSet::from([
            "PostgresDB@unfurl.cloud/onecommons/unfurl-types".to_string(),
            "unfurl.relationships.ConnectsTo.AWSAccount".to_string(),
            "unfurl.relationships.ConnectsTo.GoogleCloudProject".to_string(),
        ]),
    );
    assert_eq!(sections(&body["followed"]), dependencies, "{body}");

    // every hop names a relationship, and the walk is bounded
    for rels in [
        "source/nosuch",
        "source//repository",
        "source/repository/contains/contains/contains",
        "source,model,repository,contains,references,dependencies,inputs,service,connections",
    ] {
        let uri = format!("{from_instantiation}&rels={rels}");
        let (status, body) = get_json(router(state.clone()), &uri).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{rels}: {body}");
    }
}

#[tokio::test]
async fn type_filter_without_matches_returns_empty_doc() {
    // `tosca.relationships.ConnectsTo` has subtypes in /types
    // (AWSAccount, GoogleCloudProject) but no record *declares* any of
    // them as its own `type` — they only appear as dependency
    // constraints. The filter applies and matches nothing.
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let (status, body) = get_json(app, "/cloudmap?type=tosca.relationships.ConnectsTo").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["result"], serde_json::json!({}));
    assert!(
        body.get("followed").is_none(),
        "no follow was requested, so the key is absent"
    );
}

#[tokio::test]
async fn type_filter_with_kind_and_key() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let state = make_state(cm);
    let key = "https://example.com/oodo";

    // Matching type (via extends: Odoo@… extends tosca.nodes.Root).
    let uri = format!(
        "/cloudmap?kind=services&key={}&type=tosca.nodes.Root",
        urlencoding::encode(key)
    );
    let (status, body) = get_json(router(state.clone()), &uri).await;
    assert_eq!(status, StatusCode::OK);
    assert!(body["result"]["services"].get(key).is_some());

    // Record exists but its type doesn't satisfy the filter → 404.
    let uri = format!(
        "/cloudmap?kind=services&key={}&type=cloudmap.artifacts.oci.Image",
        urlencoding::encode(key)
    );
    let (status, _body) = get_json(router(state), &uri).await;
    assert_eq!(status, StatusCode::NOT_FOUND);
}

#[tokio::test]
async fn type_filter_cache_invalidated_when_types_change() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let state = make_state(cm);
    let uri = "/cloudmap?type=cloudmap.artifacts.tosca.TypeLibrary";

    // Warm the closure cache.
    let (status, body) = get_json(router(state.clone()), uri).await;
    assert_eq!(status, StatusCode::OK);
    let before = body["result"]["artifacts"]
        .as_object()
        .expect("artifacts")
        .len();
    assert_eq!(before, 2, "fixture has two TypeLibrary artifacts");

    // Write a new subtype into /types plus an artifact declaring it.
    let (status, post_body) = post_json(
        router(state.clone()),
        serde_json::json!({
            "types": {
                "test.SubTypeLibrary": {
                    "kind": "artifact",
                    "extends": ["cloudmap.artifacts.tosca.TypeLibrary"]
                }
            },
            "artifacts": {
                "https://example.com/newlib": {
                    "type": {"test.SubTypeLibrary": null}
                }
            }
        }),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "post failed: {post_body}");

    // The probe must notice the /types change, rebuild the closure,
    // and pick up the record declaring the new subtype.
    let (status, body) = get_json(router(state), uri).await;
    assert_eq!(status, StatusCode::OK);
    let artifacts = body["result"]["artifacts"].as_object().expect("artifacts");
    assert_eq!(artifacts.len(), before + 1, "keys: {:?}", artifacts.keys());
    assert!(artifacts.contains_key("https://example.com/newlib"));
}

// ---------------------------------------------------------------------------
// `select` query projection
// ---------------------------------------------------------------------------

#[tokio::test]
async fn select_projects_records_to_requested_properties() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let (status, body) = get_json(app, "/cloudmap?kind=artifacts&select=/type,$key").await;
    assert_eq!(status, StatusCode::OK);
    let artifacts = body["result"]["artifacts"].as_object().expect("artifacts");
    assert!(!artifacts.is_empty());
    for (key, record) in artifacts {
        let record = record.as_object().expect("record object");
        // Exactly the selected properties — no digest, metadata, or
        // `unfurl.server.*` annotations.
        assert!(record.len() <= 2, "unexpected keys: {:?}", record.keys());
        assert_eq!(record["$key"], Value::from(key.as_str()));
        assert!(record.get("type").is_some(), "artifacts declare a type");
    }
}

#[tokio::test]
async fn select_reconstructs_nested_paths_and_drops_missing() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let key = "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template";
    let uri = format!(
        "/cloudmap?kind=artifacts&key={}&select=/metadata/title,/no/such/path",
        urlencoding::encode(key)
    );
    let (status, body) = get_json(app, &uri).await;
    assert_eq!(status, StatusCode::OK);
    let record = &body["result"]["artifacts"][key];
    assert_eq!(
        record,
        &serde_json::json!({"metadata": {"title": "Odoo"}}),
        "nested structure kept, unresolvable path omitted"
    );
}

#[tokio::test]
async fn select_applies_to_followed_records_too() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let key = "git://unfurl.cloud/onecommons/blueprints/odoo.git";
    let uri = format!(
        "/cloudmap?kind=repositories&key={}&follow=10&select=$key",
        urlencoding::encode(key)
    );
    let (status, body) = get_json(app, &uri).await;
    assert_eq!(status, StatusCode::OK);
    let followed = body["followed"].as_object().expect("followed object");
    assert!(!followed.is_empty(), "follow=10 reaches records");
    for (_section, records) in followed {
        for (k, record) in records.as_object().expect("records") {
            assert_eq!(
                record,
                &serde_json::json!({"$key": k}),
                "followed records are projected too"
            );
        }
    }
}

#[tokio::test]
async fn select_prefix_dedup_and_bare_paths() {
    // `/metadata` covers `/metadata/title`; a path without a leading
    // slash gets one prepended; `unfurl.server.*` keys are selectable
    // because projection runs after annotation.
    let (cm, _tmp) = open_cloudmap_state().await;
    let state = make_state(cm);
    let key = "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template";

    let uri = format!(
        "/cloudmap?kind=artifacts&key={}&select=/metadata,/metadata/title",
        urlencoding::encode(key)
    );
    let (status, body) = get_json(router(state.clone()), &uri).await;
    assert_eq!(status, StatusCode::OK);
    let metadata = &body["result"]["artifacts"][key]["metadata"];
    assert_eq!(metadata["title"], "Odoo");
    assert_eq!(metadata["version"], 0.1, "whole subtree selected");

    let uri = format!(
        "/cloudmap?kind=artifacts&key={}&select=digest,unfurl.server.version",
        urlencoding::encode(key)
    );
    let (status, body) = get_json(router(state), &uri).await;
    assert_eq!(status, StatusCode::OK);
    let record = body["result"]["artifacts"][key]
        .as_object()
        .expect("record");
    assert!(record["digest"].is_string());
    assert!(record["unfurl.server.version"].is_i64());
    assert_eq!(record.len(), 2, "keys: {:?}", record.keys());
}

// ---------------------------------------------------------------------------
// cloudmap_path — scoping reads and writes to one file
// ---------------------------------------------------------------------------

/// A second, minimal cloudmap document living alongside the fixture.
/// `CloudMapFormat::is_format` keys off `kind: CloudMap`, not the file
/// name, so this is indexed as its own file in the same worktree.
const ALT_FILE: &str = "alt-cloudmap.yaml";
const ALT_KEY: &str = "git://example.com/only-in-alt.git";

/// Repo seeded with two cloudmap files: the shared fixture at
/// `cloudmap.yaml` and [`ALT_FILE`] holding a single repository record.
async fn open_two_file_state() -> (CloudMapState, SyncedRepo, TestDir) {
    let tmp = tempfile::tempdir().expect("tempdir");
    let fixture =
        std::fs::read(Path::new(env!("CARGO_MANIFEST_DIR")).join(FIXTURE)).expect("fixture exists");
    let alt = format!(
        "apiVersion: unfurl/v1alpha1\nkind: CloudMap\nrepositories:\n  {ALT_KEY}:\n    git: {ALT_KEY}\n    path: only/in-alt\n    name: only-in-alt\n"
    );
    unfurl_git_sync::git::init_with_files(
        tmp.path(),
        &[
            ("cloudmap.yaml".to_string(), fixture),
            (ALT_FILE.to_string(), alt.into_bytes()),
        ],
        "initial",
    )
    .expect("init repo");
    let db = TestDb::new(false).await;
    let synced = SyncedRepo::open(tmp.path(), db.config(), FormatRegistry::with_builtins())
        .await
        .expect("open SyncedRepo");
    synced
        .update_from_working_dir(unfurl_git_sync::ScanOptions::default())
        .await
        .expect("update");
    (
        CloudMapState::from_synced(synced.clone()),
        synced,
        TestDir { tmp, _db: db },
    )
}

#[tokio::test]
async fn get_without_cloudmap_path_spans_every_file() {
    let (cm, _synced, _tmp) = open_two_file_state().await;
    let app = router(make_state(cm));
    let (status, body) = get_json(app, "/cloudmap?kind=repositories").await;
    assert_eq!(status, StatusCode::OK);
    let repos = &body["result"]["repositories"];
    assert!(
        repos.get(ALT_KEY).is_some(),
        "unscoped read should include the alt file's record: {repos:?}"
    );
    assert!(
        repos.as_object().expect("object").len() > 1,
        "unscoped read should also include the fixture's records"
    );
}

#[tokio::test]
async fn get_with_cloudmap_path_scopes_to_that_file() {
    let (cm, _synced, _tmp) = open_two_file_state().await;
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(
        app,
        &format!("/cloudmap?kind=repositories&cloudmap_path={ALT_FILE}"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let repos = body["result"]["repositories"].as_object().expect("object");
    assert_eq!(
        repos.keys().collect::<Vec<_>>(),
        vec![ALT_KEY],
        "scoped read should return only the alt file's record"
    );

    // ... and the fixture file doesn't see the alt record.
    let app = router(make_state(cm));
    let (status, body) = get_json(
        app,
        "/cloudmap?kind=repositories&cloudmap_path=cloudmap.yaml",
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert!(
        body["result"]["repositories"].get(ALT_KEY).is_none(),
        "cloudmap.yaml must not report the alt file's record"
    );
}

#[tokio::test]
async fn get_with_cloudmap_path_and_key_404s_across_files() {
    let (cm, _synced, _tmp) = open_two_file_state().await;
    let app = router(make_state(cm));
    // ALT_KEY exists, but not in cloudmap.yaml.
    let (status, _body) = get_json(
        app,
        &format!(
            "/cloudmap?kind=repositories&cloudmap_path=cloudmap.yaml&key={}",
            urlencoding::encode(ALT_KEY)
        ),
    )
    .await;
    assert_eq!(status, StatusCode::NOT_FOUND);
}

#[tokio::test]
async fn post_with_cloudmap_path_writes_to_that_file() {
    let (cm, synced, _tmp) = open_two_file_state().await;
    let app = router(make_state(cm));
    let new_url = "git://example.com/written-to-alt.git";
    let body = serde_json::json!({
        "cloudmap_path": ALT_FILE,
        "repositories": {
            new_url: { "name": "written-to-alt" },
        }
    });
    let (status, _echo) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK);

    // It landed in the requested file, not the worktree default.
    let rec = synced
        .get_record(ALT_FILE, "/repositories", new_url)
        .await
        .expect("get_record")
        .expect("present in the alt file");
    assert_eq!(rec.file_path, ALT_FILE);
    assert!(
        synced
            .get_record("cloudmap.yaml", "/repositories", new_url)
            .await
            .expect("get_record")
            .is_none(),
        "the record must not also appear in the default file"
    );
}

#[tokio::test]
async fn post_with_new_cloudmap_path_creates_the_file() {
    let (cm, synced, tmp) = open_two_file_state().await;
    let app = router(make_state(cm));
    let new_file = "brand-new-cloudmap.yaml";
    let new_url = "git://example.com/in-new-file.git";
    let body = serde_json::json!({
        "cloudmap_path": new_file,
        "repositories": {
            new_url: { "path": "in/new-file", "name": "in-new-file" },
        }
    });
    let (status, echo) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK, "response: {echo:?}");

    let rec = synced
        .get_record(new_file, "/repositories", new_url)
        .await
        .expect("get_record")
        .expect("record staged against the new file");
    assert_eq!(rec.file_path, new_file);

    // Flushing pending records synthesises the file on disk.
    let written = synced.write_file(new_file).await.expect("write_file");
    assert!(
        written.written.is_some(),
        "write_file should have created the file"
    );
    let on_disk = std::fs::read_to_string(tmp.path().join(new_file)).expect("file exists");
    assert!(on_disk.contains("in-new-file"), "{on_disk}");

    // The synthesised document must be a *valid cloudmap*, not just the
    // records: `apiVersion` and `kind` are both required by
    // `unfurl/cloudmap/cloudmap-schema.json`, and `kind: CloudMap` is what
    // `CloudMapFormat::is_format` keys off — without it the next
    // `update_from_working_dir` scan skips the file entirely and the records
    // fall out of the index.
    let doc: serde_json::Value = serde_saphyr::from_str(&on_disk).expect("parses as YAML");
    assert_eq!(
        doc.get("kind").and_then(|v| v.as_str()),
        Some("CloudMap"),
        "synthesised file needs the cloudmap `kind` header: {on_disk}"
    );
    assert_eq!(
        doc.get("apiVersion").and_then(|v| v.as_str()),
        Some("unfurl/v1.0.0"),
        "synthesised file needs the `apiVersion` header: {on_disk}"
    );

    // ... and a rescan of the worktree recognises it as a cloudmap, so the
    // record survives a round-trip through the scanner.
    synced
        .update_from_working_dir(unfurl_git_sync::ScanOptions::default())
        .await
        .expect("rescan");
    let rescanned = synced
        .get_record(new_file, "/repositories", new_url)
        .await
        .expect("get_record")
        .expect("record still indexed after a rescan");
    assert_eq!(rescanned.json["name"], "in-new-file");
}

#[tokio::test]
async fn commit_repository_commits_a_newly_created_cloudmap() {
    let (cm, synced, tmp) = open_two_file_state().await;
    let app = router(make_state(cm));
    // A path whose parent directory isn't in HEAD's tree either.
    let new_file = "maps/nested/brand-new-cloudmap.yaml";
    let new_url = "git://example.com/committed-from-new-file.git";
    let (status, echo) = post_json(
        app,
        serde_json::json!({
            "cloudmap_path": new_file,
            "repositories": { new_url: { "path": "in/new", "name": "committed" } },
        }),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "response: {echo:?}");

    let oid = synced
        .commit_repository("add a new cloudmap", Default::default())
        .await
        .expect("commit_repository")
        .commit
        .expect("something was dirty, so a commit was made");

    // The file is in the commit's tree even though it was never tracked:
    // `git::commit_paths` builds the tree directly, inserting missing
    // subtrees, rather than staging through the index.
    let out = std::process::Command::new("git")
        .args(["ls-tree", "-r", "--name-only", &oid.to_string()])
        .current_dir(tmp.path())
        .output()
        .expect("git ls-tree");
    let listed = String::from_utf8_lossy(&out.stdout);
    assert!(
        listed.lines().any(|l| l == new_file),
        "{new_file} missing from commit {oid}:\n{listed}"
    );

    // ... and its content round-trips as a valid cloudmap.
    let on_disk = std::fs::read_to_string(tmp.path().join(new_file)).expect("on disk");
    let doc: serde_json::Value = serde_saphyr::from_str(&on_disk).expect("parses");
    assert_eq!(doc.get("kind").and_then(|v| v.as_str()), Some("CloudMap"));
    assert!(doc["repositories"].get(new_url).is_some(), "{on_disk}");
}

// ---------------------------------------------------------------------------
// commit flag
// ---------------------------------------------------------------------------

/// HEAD's oid, for asserting whether a commit actually happened.
fn head_oid(dir: &Path) -> String {
    let out = std::process::Command::new("git")
        .args(["rev-parse", "HEAD"])
        .current_dir(dir)
        .output()
        .expect("git rev-parse");
    String::from_utf8_lossy(&out.stdout).trim().to_string()
}

/// Without a `Freshener`, as in dev mode, a write without `commit` stays
/// staged.
#[tokio::test]
async fn post_without_commit_stays_staged_in_dev_mode() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let before = head_oid(tmp.path());
    let app = router(make_state(cm));
    let key = "git://unfurl.cloud/onecommons/std.git";
    let (status, response) = post_json(
        app,
        serde_json::json!({ "repositories": { key: { "name": "staged-only" } } }),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        response.get("commit").and_then(Value::as_str),
        Some(before.as_str()),
        "default is still in-flight staging, so HEAD is reported unchanged: {response:?}"
    );
    assert_eq!(head_oid(tmp.path()), before, "HEAD must not have moved");
}

/// A write `key` failed, its token stale, and `fresh` passing: the
/// response to `atomic` and `commit: true`.
async fn post_with_a_stale_record(cm: &CloudMapState, atomic: bool) -> (StatusCode, Value) {
    let key = "git://unfurl.cloud/onecommons/std.git";
    let stale = read_version(cm.clone(), "repositories", key).await;
    let app = router(make_state(cm.clone()));
    let _ = post_json(
        app,
        serde_json::json!({ "repositories": { key: { "name": "v2" } } }),
    )
    .await;
    let app = router(make_state(cm.clone()));
    post_json(
        app,
        serde_json::json!({
            "atomic": atomic,
            "commit": true,
            "repositories": {
                "fresh": { "name": "fresh" },
                key: { "name": "v3", "unfurl.server.version": stale },
            },
        }),
    )
    .await
}

/// A non-atomic write some of whose records failed commits those that
/// landed, and its 409 names the commit.
#[tokio::test]
async fn post_non_atomic_commits_what_landed() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let before = head_oid(tmp.path());
    let (status, body) = post_with_a_stale_record(&cm, false).await;
    assert_eq!(status, StatusCode::CONFLICT, "{body}");
    let oid = body["commit"].as_str().expect("a commit oid");
    assert_ne!(oid, before);
    assert_eq!(head_oid(tmp.path()), oid);
    let out = std::process::Command::new("git")
        .args(["log", "-1", "--format=%s"])
        .current_dir(tmp.path())
        .output()
        .expect("git log");
    assert_eq!(
        String::from_utf8_lossy(&out.stdout).trim(),
        "Update cloudmap"
    );
    let committed = std::process::Command::new("git")
        .args(["show", "HEAD", "--", "cloudmap.yaml"])
        .current_dir(tmp.path())
        .output()
        .expect("git show");
    assert!(String::from_utf8_lossy(&committed.stdout).contains("fresh"));
}

/// An atomic one, which applied nothing, commits nothing.
#[tokio::test]
async fn post_atomic_conflict_commits_nothing() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let before = head_oid(tmp.path());
    let (status, body) = post_with_a_stale_record(&cm, true).await;
    assert_eq!(status, StatusCode::CONFLICT, "{body}");
    assert!(body.get("commit").is_none(), "{body}");
    assert_eq!(head_oid(tmp.path()), before);
}

#[tokio::test]
async fn post_with_commit_flag_commits() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let before = head_oid(tmp.path());
    let app = router(make_state(cm));
    let key = "git://unfurl.cloud/onecommons/std.git";
    let (status, response) = post_json(
        app,
        serde_json::json!({
            "commit": true,
            "commit_msg": "committed by the handler",
            "repositories": { key: { "name": "committed-by-handler" } },
        }),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{response:?}");
    let oid = response["commit"].as_str().expect("a commit oid");
    assert_ne!(oid, before, "HEAD should have advanced");
    assert_eq!(head_oid(tmp.path()), oid);

    // `commit_msg` from the request body is used for the commit.
    let out = std::process::Command::new("git")
        .args(["log", "-1", "--format=%s"])
        .current_dir(tmp.path())
        .output()
        .expect("git log");
    assert_eq!(
        String::from_utf8_lossy(&out.stdout).trim(),
        "committed by the handler"
    );

    // The change reached the file on disk, too.
    let on_disk = std::fs::read_to_string(tmp.path().join("cloudmap.yaml")).expect("read");
    assert!(on_disk.contains("committed-by-handler"), "{on_disk}");
}

/// The configured checkout, the operator's own, isn't pushed: a write's
/// commit there gets no push, or record of one.
#[tokio::test]
async fn a_configured_checkouts_commit_isnt_pushed() {
    let (cm, _synced, _tmp) = open_two_file_state().await;
    let settings = unfurl_server::fresh::Settings {
        timeout: 3600,
        cache_key_prefix: "test:".into(),
        cloud_server: "https://unfurl.cloud".into(),
        clone_root: None,
        grants: None,
        locks: None,
        trust: unfurl_git_sync::git::Trust::Full,
        push_interval: 3600,
        commit_interval: 3600,
        record_ttl: 0,
    };
    let cm = cm.with_freshener(unfurl_server::fresh::Freshener::new(None, settings, |_| {
        true
    }));
    let app = router(make_state(cm.clone()));
    let (status, response) = post_json(
        app,
        serde_json::json!({
            "commit": true,
            "repositories": { "git://unfurl.cloud/onecommons/std.git": { "name": "pushed-later" } },
        }),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{response:?}");
    let oid = response["commit"].as_str().expect("a commit oid");
    assert_eq!(cm.push_outcome(oid).await, None);
    tokio::time::sleep(std::time::Duration::from_millis(300)).await;
    assert_eq!(cm.pushes_started(), 0);
}

/// `cm` with a `Freshener` that commits staged writes at once.
fn committing_at_once(cm: CloudMapState) -> CloudMapState {
    let settings = unfurl_server::fresh::Settings {
        timeout: 3600,
        cache_key_prefix: "test:".into(),
        cloud_server: "https://unfurl.cloud".into(),
        clone_root: None,
        grants: None,
        locks: None,
        trust: unfurl_git_sync::git::Trust::Full,
        push_interval: 3600,
        commit_interval: 0,
        record_ttl: 0,
    };
    cm.with_freshener(unfurl_server::fresh::Freshener::new(None, settings, |_| {
        true
    }))
}

/// Whether HEAD moves from `before` within a few seconds.
async fn head_moves(dir: &Path, before: &str) -> bool {
    for _ in 0..100 {
        if head_oid(dir) != before {
            return true;
        }
        tokio::time::sleep(std::time::Duration::from_millis(50)).await;
    }
    false
}

/// A write without `commit` is committed in the background; the
/// configured checkout's commit isn't pushed.
#[tokio::test]
async fn post_without_commit_is_committed_later() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let cm = committing_at_once(cm);
    let before = head_oid(tmp.path());
    let key = "git://unfurl.cloud/onecommons/std.git";
    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({ "repositories": { key: { "name": "later" } } });
    let (status, response) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK, "{response:?}");
    assert_eq!(
        response["commit"].as_str(),
        Some(before.as_str()),
        "answered staged"
    );
    assert!(head_moves(tmp.path(), &before).await);
    let on_disk = std::fs::read_to_string(tmp.path().join("cloudmap.yaml")).expect("read");
    assert!(on_disk.contains("later"), "{on_disk}");
    assert_eq!(cm.pushes_started(), 0);
}

/// `commit: false` stages without scheduling a commit.
#[tokio::test]
async fn post_with_commit_false_stays_staged() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let cm = committing_at_once(cm);
    let before = head_oid(tmp.path());
    let key = "git://unfurl.cloud/onecommons/std.git";
    let app = router(make_state(cm.clone()));
    let body =
        serde_json::json!({ "commit": false, "repositories": { key: { "name": "staged" } } });
    let (status, response) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK, "{response:?}");
    assert!(!head_moves(tmp.path(), &before).await, "nothing commits it");
}

/// A non-atomic write without `commit`, some of whose records failed,
/// schedules a commit of those that landed.
#[tokio::test]
async fn post_non_atomic_without_commit_commits_what_landed_later() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let key = "git://unfurl.cloud/onecommons/std.git";
    let stale = read_version(cm.clone(), "repositories", key).await;
    let app = router(make_state(cm.clone()));
    let _ = post_json(
        app,
        serde_json::json!({ "commit": false, "repositories": { key: { "name": "v2" } } }),
    )
    .await;
    let cm = committing_at_once(cm);
    let before = head_oid(tmp.path());
    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({
        "atomic": false,
        "repositories": {
            "fresh": { "name": "fresh" },
            key: { "name": "v3", "unfurl.server.version": stale },
        },
    });
    let (status, response) = post_json(app, body).await;
    assert_eq!(status, StatusCode::CONFLICT, "{response:?}");
    assert!(head_moves(tmp.path(), &before).await);
}

/// A client's `latest_commit` from before the server's own background
/// commit of its write still passes: the response moves it to the new
/// HEAD.
#[tokio::test]
async fn latest_commit_survives_the_servers_own_commit() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let cm = committing_at_once(cm);
    let read_at = head_oid(tmp.path());
    let key = "git://unfurl.cloud/onecommons/std.git";
    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({
        "latest_commit": read_at,
        "repositories": { key: { "name": "first" } },
    });
    let (status, response) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK, "{response:?}");
    assert_eq!(response["commit"].as_str(), Some(read_at.as_str()));
    // the database's head, which moves after the commit on disk
    let mut committed = false;
    for _ in 0..100 {
        if cm.head_commit().await.expect("head").as_deref() != Some(read_at.as_str()) {
            committed = true;
            break;
        }
        tokio::time::sleep(std::time::Duration::from_millis(50)).await;
    }
    assert!(committed, "committed in the background");
    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({
        "latest_commit": read_at,
        "repositories": { key: { "name": "second" } },
    });
    let (status, response) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK, "{response:?}");
    assert_eq!(
        response["commit"].as_str(),
        Some(head_oid(tmp.path()).as_str())
    );
}

/// So does one from before another client's commit through the server.
#[tokio::test]
async fn latest_commit_survives_another_clients_commit() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let cm = committing_at_once(cm);
    let read_at = head_oid(tmp.path());
    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({
        "commit": true,
        "repositories": { "git://example.com/other.git": { "name": "other" } },
    });
    let (status, response) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK, "{response:?}");
    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({
        "latest_commit": read_at,
        "repositories": { "git://unfurl.cloud/onecommons/std.git": { "name": "mine" } },
    });
    let (status, response) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK, "{response:?}");
}

/// An outside commit the server's own commit was made on, unscanned
/// until then, still refuses a `latest_commit` from before it.
#[tokio::test]
async fn latest_commit_from_before_an_unscanned_outside_commit_is_refused() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let cm = committing_at_once(cm);
    let read_at = head_oid(tmp.path());
    std::fs::write(tmp.path().join("notes.txt"), "outside").expect("write");
    for args in [
        &["add", "notes.txt"][..],
        &["commit", "-q", "-m", "outside"],
    ] {
        let out = std::process::Command::new("git")
            .args(["-c", "user.name=t", "-c", "user.email=t@example.com"])
            .args(args)
            .current_dir(tmp.path())
            .output()
            .expect("git");
        assert!(out.status.success(), "{out:?}");
    }
    let outside = head_oid(tmp.path());
    let key = "git://unfurl.cloud/onecommons/std.git";
    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({ "repositories": { key: { "name": "first" } } });
    let (status, response) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK, "{response:?}");
    assert!(
        head_moves(tmp.path(), &outside).await,
        "committed on the outside one"
    );
    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({
        "latest_commit": read_at,
        "repositories": { key: { "name": "second" } },
    });
    let (status, response) = post_json(app, body).await;
    assert_eq!(status, StatusCode::CONFLICT, "{response:?}");
}

/// At startup the configured checkout commits the writes a process
/// before left staged.
#[tokio::test]
async fn a_restart_commits_the_configured_checkouts_staged_writes() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let before = head_oid(tmp.path());
    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({
        "commit": false,
        "repositories": { "git://unfurl.cloud/onecommons/std.git": { "name": "left" } },
    });
    let (status, response) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK, "{response:?}");
    let cm = committing_at_once(cm);
    cm.resume_pushes().await;
    assert!(head_moves(tmp.path(), &before).await);
}

/// A commit made outside the server still refuses a `latest_commit` from
/// before it.
#[tokio::test]
async fn latest_commit_from_before_an_outside_commit_is_refused() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let cm = committing_at_once(cm);
    let read_at = head_oid(tmp.path());
    std::fs::write(tmp.path().join("notes.txt"), "outside").expect("write");
    for args in [
        &["add", "notes.txt"][..],
        &["commit", "-q", "-m", "outside"],
    ] {
        let out = std::process::Command::new("git")
            .args(["-c", "user.name=t", "-c", "user.email=t@example.com"])
            .args(args)
            .current_dir(tmp.path())
            .output()
            .expect("git");
        assert!(out.status.success(), "{out:?}");
    }
    cm.synced()
        .update_from_working_dir(Default::default())
        .await
        .expect("scan");
    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({
        "latest_commit": read_at,
        "repositories": { "git://unfurl.cloud/onecommons/std.git": { "name": "x" } },
    });
    let (status, response) = post_json(app, body).await;
    assert_eq!(status, StatusCode::CONFLICT, "{response:?}");
}

/// `ALT_KEY` in both files: its record copied into `cloudmap.yaml`.
async fn a_key_in_two_files() -> (CloudMapState, TestDir) {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let app = router(make_state(cm.clone()));
    let body = serde_json::json!({
        "cloudmap_path": "cloudmap.yaml",
        "repositories": { ALT_KEY: { "name": "copied" } },
    });
    let (status, response) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK, "{response:?}");
    (cm, tmp)
}

/// A read of a key two files hold has it once in `result`, and every
/// copy under `conflicts`, by file, though it didn't ask for conflicts.
#[tokio::test]
async fn get_reports_copies_of_a_key_in_two_files() {
    let (cm, _tmp) = a_key_in_two_files().await;
    let app = router(make_state(cm));
    let uri = format!(
        "/cloudmap?kind=repositories&key={}",
        urlencoding::encode(ALT_KEY)
    );
    let (status, body) = get_json(app, &uri).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    // the first in sort order: alt-cloudmap.yaml's
    let shown = &body["result"]["repositories"][ALT_KEY];
    assert_eq!(shown["name"], "only-in-alt", "{body}");
    let groups = body["conflicts"].as_array().expect("conflicts");
    assert!(groups.iter().all(|g| g["kind"] == "copies"), "{body}");
    let mut files: Vec<&str> = groups.iter().filter_map(|g| g["file"].as_str()).collect();
    files.sort();
    assert_eq!(files, [ALT_FILE, "cloudmap.yaml"], "{body}");
    for g in groups {
        assert!(g["records"]["repositories"][ALT_KEY].is_object(), "{g}");
        assert!(g["branch"].is_string(), "{g}");
    }
}

/// A read with no copies has no `conflicts`.
#[tokio::test]
async fn get_without_copies_has_no_conflicts() {
    let (cm, _synced, _tmp) = open_two_file_state().await;
    let app = router(make_state(cm));
    let (status, body) = get_json(app, "/cloudmap?kind=repositories").await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert!(body.get("conflicts").is_none(), "{body}");
}

/// A write naming no file, of a key two files hold, is a 409 naming both.
#[tokio::test]
async fn post_of_a_key_in_two_files_names_neither_is_refused() {
    let (cm, _tmp) = a_key_in_two_files().await;
    let app = router(make_state(cm));
    let body = serde_json::json!({ "repositories": { ALT_KEY: { "name": "which" } } });
    let (status, response) = post_json(app, body).await;
    assert_eq!(status, StatusCode::CONFLICT, "{response}");
    let message = response["message"].as_str().expect("message");
    assert!(
        message.contains(ALT_FILE) && message.contains("cloudmap.yaml"),
        "{message}"
    );
    assert_eq!(response["failed"][0]["error"], "ambiguous", "{response}");
}

/// A read reports the head it was made at, not the older commit its
/// records last changed in, so a write based on it passes the
/// `latest_commit` check.
#[tokio::test]
async fn read_reports_the_head_for_latest_commit() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let app = router(make_state(cm));
    let (status, response) = post_json(
        app.clone(),
        serde_json::json!({
            "commit": true,
            "repositories": { "git://unfurl.cloud/onecommons/std.git": { "name": "moved-head" } },
        }),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{response:?}");
    let head = head_oid(tmp.path());

    let uri = format!(
        "/cloudmap?kind=repositories&key={}",
        urlencoding::encode(ALT_KEY)
    );
    let (status, body) = get_json(app.clone(), &uri).await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(body["commit"].as_str(), Some(head.as_str()), "{body:?}");
    let record = &body["result"]["repositories"][ALT_KEY];
    assert_ne!(
        record["unfurl.server.commit"].as_str(),
        Some(head.as_str()),
        "{ALT_FILE} wasn't in the last commit"
    );

    let (status, response) = post_json(
        app,
        serde_json::json!({
            "latest_commit": head,
            "repositories": { ALT_KEY: { "path": "only/in-alt", "name": "renamed" } },
        }),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{response:?}");
}

/// The commit message body (everything after the subject) of HEAD.
fn head_commit_body(dir: &Path) -> String {
    let out = std::process::Command::new("git")
        .args(["log", "-1", "--format=%b"])
        .current_dir(dir)
        .output()
        .expect("git log");
    assert!(out.status.success(), "{out:?}");
    String::from_utf8_lossy(&out.stdout).to_string()
}

#[tokio::test]
async fn commit_body_attributes_the_write_to_the_x_unfurl_user_header() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let app = router(make_state(cm));
    let key = "git://unfurl.cloud/onecommons/std.git";
    let (status, response) = post_json_with_headers(
        app,
        serde_json::json!({
            "commit": true,
            "commit_msg": "Recover from tuple patterns",
            "repositories": { key: { "name": "attributed" } },
        }),
        Some("onecommons/cloudmap"),
        &[("X-Unfurl-User", "Adam Souzis <adam@souzis.com>")],
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{response:?}");

    let body = head_commit_body(tmp.path());
    assert!(
        body.starts_with("Rollup of 1 git-sync transaction:\n"),
        "{body}"
    );
    assert!(body.contains("Adam Souzis <adam@souzis.com>\n"), "{body}");
    // `commit_msg` is both the subject and this batch's own message.
    assert!(
        body.contains("\n   | Recover from tuple patterns\n"),
        "{body}"
    );
    // And the header value reaches the audit trail intact, not just the
    // prose: `%b` drops the subject, so restore one to parse.
    let rollup = unfurl_git_sync::parse_commit_rollup(&format!("x\n\n{body}"))
        .expect("parses")
        .expect("a git-sync commit");
    assert_eq!(rollup.txns.len(), 1, "{body}");
    assert_eq!(
        rollup.txns[0].meta.author.as_deref(),
        Some("Adam Souzis <adam@souzis.com>")
    );
    assert_eq!(rollup.txns[0].records.len(), 1, "{body}");
    assert_eq!(rollup.txns[0].records[0].path, "/repositories", "{body}");
}

#[tokio::test]
async fn commit_body_rolls_up_every_staged_writers_attribution() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let std_key = "git://unfurl.cloud/onecommons/std.git";
    let other_key = "git://unfurl.cloud/feb20a/dashboard.git";

    // Two staged writes by different people, on distinct keys; neither
    // commits. Without the audit table only the third request's message
    // would survive into the commit.
    for (author, key, name, msg) in [
        (
            "Ada <ada@example.com>",
            std_key,
            "by-ada",
            Some("Point std at the new branch"),
        ),
        // No `commit_msg` — the handler's default is recorded instead.
        ("bob@example.com", other_key, "by-bob", None),
    ] {
        let mut body = serde_json::json!({
            "repositories": { key: { "name": name } },
        });
        if let Some(msg) = msg {
            body["commit_msg"] = serde_json::json!(msg);
        }
        let app = router(make_state(cm.clone()));
        let (status, response) = post_json_with_headers(
            app,
            body,
            Some("onecommons/cloudmap"),
            &[("X-Unfurl-User", author)],
        )
        .await;
        assert_eq!(status, StatusCode::OK, "{response:?}");
    }

    // A bare `commit: true` carries both staged batches into one commit.
    let app = router(make_state(cm));
    let (status, response) = post_json(app, serde_json::json!({ "commit": true })).await;
    assert_eq!(status, StatusCode::OK, "{response:?}");

    let body = head_commit_body(tmp.path());
    assert!(
        body.starts_with("Rollup of 2 git-sync transactions:\n"),
        "{body}"
    );
    assert!(body.contains("Ada <ada@example.com>\n"), "{body}");
    assert!(
        body.contains("\n   | Point std at the new branch\n"),
        "{body}"
    );
    assert!(body.contains("bob@example.com\n"), "{body}");
    assert!(body.contains("\n   | Update cloudmap\n"), "{body}");
    // The handler's writes are attributed to each author's own batch.
    let rollup = unfurl_git_sync::parse_commit_rollup(&format!("x\n\n{body}"))
        .expect("parses")
        .expect("a git-sync commit");
    assert_eq!(rollup.txns.len(), 2, "{body}");
    assert_eq!(
        rollup.txns[0].meta.author.as_deref(),
        Some("Ada <ada@example.com>")
    );
    assert_eq!(
        rollup.txns[1].meta.author.as_deref(),
        Some("bob@example.com")
    );
    for txn in &rollup.txns {
        assert_eq!(txn.records.len(), 1, "one record each: {body}");
        assert!(!txn.records[0].deleted, "{body}");
    }
}

#[tokio::test]
async fn empty_post_with_commit_flag_commits_whatever_is_staged() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let before = head_oid(tmp.path());
    let key = "git://unfurl.cloud/onecommons/std.git";

    // First request stages without committing (the default).
    let app = router(make_state(cm.clone()));
    let (status, _) = post_json(
        app,
        serde_json::json!({ "repositories": { key: { "name": "staged-then-committed" } } }),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(head_oid(tmp.path()), before);

    // Second request carries no records at all — just `commit: true`.
    let app = router(make_state(cm.clone()));
    let (status, response) = post_json(app, serde_json::json!({ "commit": true })).await;
    assert_eq!(status, StatusCode::OK, "{response:?}");
    let oid = response["commit"].as_str().expect("a commit oid");
    assert_ne!(oid, before);
    let on_disk = std::fs::read_to_string(tmp.path().join("cloudmap.yaml")).expect("read");
    assert!(on_disk.contains("staged-then-committed"), "{on_disk}");

    // Nothing left staged, so a repeat commit is a no-op.
    let app = router(make_state(cm));
    let (status, response) = post_json(app, serde_json::json!({ "commit": true })).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        response.get("commit").and_then(Value::as_str),
        Some(oid),
        "nothing dirty -> no new commit, HEAD reported as-is: {response:?}"
    );
    assert_eq!(head_oid(tmp.path()), oid, "HEAD must not have moved again");
}

#[tokio::test]
async fn commit_leaves_the_working_tree_clean() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let app = router(make_state(cm));
    let key = "git://unfurl.cloud/onecommons/std.git";
    let (status, response) = post_json(
        app,
        serde_json::json!({
            "commit": true,
            "repositories": { key: { "name": "clean-after-commit" } },
        }),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{response:?}");

    // `commit_paths` builds the tree directly instead of staging through the
    // index, so the index has to be rewritten from the new tree — otherwise
    // git reports the committed file as modified both staged and unstaged.
    let out = std::process::Command::new("git")
        .args(["status", "--porcelain"])
        .current_dir(tmp.path())
        .output()
        .expect("git status");
    let status_out = String::from_utf8_lossy(&out.stdout);
    assert!(
        status_out.trim().is_empty(),
        "working tree should be clean after commit, got:\n{status_out}"
    );
}

// ---------------------------------------------------------------------------
// auth_project scoping
// ---------------------------------------------------------------------------

const REMOTE_PROJECT: &str = "onecommons/cloudmap";

/// Like [`open_cloudmap_state`] but with an `origin` remote configured, so the
/// worktree has a project identity to check `auth_project` against. Without a
/// remote the check can't discriminate and everything is served locally.
async fn open_state_with_remote() -> (CloudMapState, TestDir) {
    let tmp = tempfile::tempdir().expect("tempdir");
    let fixture =
        std::fs::read(Path::new(env!("CARGO_MANIFEST_DIR")).join(FIXTURE)).expect("fixture exists");
    unfurl_git_sync::git::init_with_files(
        tmp.path(),
        &[("cloudmap.yaml".to_string(), fixture)],
        "initial",
    )
    .expect("init repo");
    let out = std::process::Command::new("git")
        .args([
            "remote",
            "add",
            "origin",
            &format!("https://unfurl.cloud/{REMOTE_PROJECT}.git"),
        ])
        .current_dir(tmp.path())
        .output()
        .expect("git remote add");
    assert!(out.status.success(), "{out:?}");

    let db = TestDb::new(false).await;
    let synced = SyncedRepo::open(tmp.path(), db.config(), FormatRegistry::with_builtins())
        .await
        .expect("open SyncedRepo");
    synced
        .update_from_working_dir(unfurl_git_sync::ScanOptions::default())
        .await
        .expect("update");
    (CloudMapState::from_synced(synced), TestDir { tmp, _db: db })
}

#[tokio::test]
async fn post_without_auth_project_is_rejected_when_repo_has_a_remote() {
    let (cm, _tmp) = open_state_with_remote().await;
    let app = router(make_strict_state(cm));
    let (status, body) = post_json_as(
        app,
        serde_json::json!({ "repositories": {} }),
        None, // no auth_project
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST, "{body:?}");
    assert_eq!(body["code"], "BAD_REQUEST");
    assert!(
        body["message"]
            .as_str()
            .unwrap_or("")
            .contains("auth_project"),
        "{body:?}"
    );
}

#[tokio::test]
async fn post_with_matching_auth_project_is_served_locally() {
    let (cm, _tmp) = open_state_with_remote().await;
    let app = router(make_strict_state(cm));
    let key = "git://unfurl.cloud/onecommons/std.git";
    let (status, body) = post_json_as(
        app,
        serde_json::json!({ "repositories": { key: { "name": "scoped-write" } } }),
        Some(REMOTE_PROJECT),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
}

#[tokio::test]
async fn requests_for_another_project_are_proxied() {
    let (cm, _tmp) = open_state_with_remote().await;
    // No python backend is running in this test, so a proxied request fails at
    // the connection — a 502 is how we observe that the handler did *not*
    // answer from its own repository.
    let app = router(make_strict_state(cm.clone()));
    let (status, _body) = get_json(app, "/cloudmap?auth_project=someone/else").await;
    assert_eq!(
        status,
        StatusCode::BAD_GATEWAY,
        "a read for another project must go to python, not the local repo"
    );

    let app = router(make_strict_state(cm));
    let (status, _body) = post_json_as(
        app,
        serde_json::json!({ "repositories": {} }),
        Some("someone/else"),
    )
    .await;
    assert_eq!(
        status,
        StatusCode::BAD_GATEWAY,
        "a write for another project must go to python"
    );
}

#[tokio::test]
async fn dev_mode_serves_a_remote_backed_repo_without_auth_project() {
    // The case the switch exists for: a local checkout that still has a
    // remote, so its origin looks like a real project id and the strict check
    // would demand a matching `auth_project`.
    let (cm, _tmp) = open_state_with_remote().await;
    let app = router(make_state(cm.clone())); // default_config() => dev_mode
    let key = "git://unfurl.cloud/onecommons/std.git";
    let (status, body) = post_json_as(
        app,
        serde_json::json!({ "repositories": { key: { "name": "dev-mode-write" } } }),
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");

    // ... and it doesn't proxy a request for another project either: in dev
    // mode there is only the one repository to serve.
    let app = router(make_state(cm));
    let (status, body) =
        get_json(app, "/cloudmap?kind=repositories&auth_project=someone/else").await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
}

// ---------------------------------------------------------------------------
// branch scoping
// ---------------------------------------------------------------------------

/// The branch the fixture repo landed on. `gix::init` follows the machine's
/// `init.defaultBranch`, so the tests derive the name rather than assuming
/// `main` — otherwise they'd pass or fail with the runner's git config.
async fn worktree_branch(cm: &CloudMapState) -> String {
    cm.synced()
        .get_worktree()
        .await
        .expect("worktree row")
        .branch
}

#[tokio::test]
async fn branch_naming_the_checked_out_ref_is_served_locally() {
    let (cm, _tmp) = open_state_with_remote().await;
    let branch = worktree_branch(&cm).await;

    let app = router(make_strict_state(cm.clone()));
    let (status, body) = get_json(
        app,
        &format!("/cloudmap?kind=repositories&auth_project={REMOTE_PROJECT}&branch={branch}"),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert!(body["result"].get("repositories").is_some(), "{body:?}");

    // The full ref names the same branch.
    let app = router(make_strict_state(cm));
    let (status, body) = get_json(
        app,
        &format!(
            "/cloudmap?kind=repositories&auth_project={REMOTE_PROJECT}&branch={}",
            urlencoding::encode(&format!("refs/heads/{branch}"))
        ),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
}

#[tokio::test]
async fn another_branch_of_a_known_origin_has_no_records() {
    // The origin is in the database, so the read is answered from it rather
    // than proxied -- as a worktree with no records, since none is on that
    // branch.
    let (cm, _tmp) = open_state_with_remote().await;
    let app = router(make_strict_state(cm.clone()));
    let (status, body) = get_json(
        app,
        &format!("/cloudmap?auth_project={REMOTE_PROJECT}&branch=some-other-branch"),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(body["result"], serde_json::json!({}), "{body:?}");

    let app = router(make_strict_state(cm.clone()));
    let (status, body) = get_json(
        app,
        &format!(
            "/cloudmap/facets?group_by=type&auth_project={REMOTE_PROJECT}&branch=some-other-branch"
        ),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(body["total"], 0, "{body:?}");

    // Naming a record that's on the checked-out branch finds nothing here.
    let app = router(make_strict_state(cm.clone()));
    let (status, _body) = get_json(
        app,
        &format!(
            "/cloudmap?kind=repositories&key={}&branch=some-other-branch",
            urlencoding::encode("git://unfurl.cloud/onecommons/std.git")
        ),
    )
    .await;
    assert_eq!(status, StatusCode::NOT_FOUND);
}

/// A checkout of `project` on `branch`, indexed in the database at `db`.
async fn checkout(project: &str, branch: &str, db: &TestDb) -> (SyncedRepo, TempDir) {
    let fixture =
        std::fs::read(Path::new(env!("CARGO_MANIFEST_DIR")).join(FIXTURE)).expect("fixture exists");
    let tmp = tempfile::tempdir().expect("tempdir");
    unfurl_git_sync::git::init_with_files(
        tmp.path(),
        &[("cloudmap.yaml".to_string(), fixture)],
        "initial",
    )
    .expect("init repo");
    for args in [
        vec![
            "remote".to_string(),
            "add".into(),
            "origin".into(),
            format!("https://unfurl.cloud/{project}.git"),
        ],
        vec!["checkout".into(), "-B".into(), branch.into()],
    ] {
        let out = std::process::Command::new("git")
            .args(&args)
            .current_dir(tmp.path())
            .output()
            .expect("git");
        assert!(out.status.success(), "{out:?}");
    }
    let synced = SyncedRepo::open(tmp.path(), db.config(), FormatRegistry::with_builtins())
        .await
        .expect("open SyncedRepo");
    synced
        .update_from_working_dir(unfurl_git_sync::ScanOptions::default())
        .await
        .expect("update");
    (synced, tmp)
}

/// Checkouts of `REMOTE_PROJECT` and of `onecommons/other`, both on `main`
/// and indexed in one database, and a state serving the first.
async fn two_worktrees() -> (CloudMapState, Vec<(SyncedRepo, TempDir)>, TestDb) {
    let db = TestDb::new(true).await;
    let mut checkouts = Vec::new();
    for project in [REMOTE_PROJECT, "onecommons/other"] {
        checkouts.push(checkout(project, "main", &db).await);
    }
    let cm = CloudMapState::from_synced(checkouts[0].0.clone());
    (cm, checkouts, db)
}

async fn upsert(synced: &SyncedRepo, path: &str, key: &str, json: Value) {
    synced
        .upsert_record(Some("cloudmap.yaml"), path, key, json, None, false)
        .await
        .expect("write");
}

/// Several cloudmaps in one database: `auth_project` picks the worktree whose
/// origin is that project on the cloud server, checked out here or not.
#[tokio::test]
async fn auth_project_reads_its_own_worktree() {
    let (cm, checkouts, db) = two_worktrees().await;
    let key = "git://unfurl.cloud/onecommons/only-in-other.git";
    upsert(
        &checkouts[1].0,
        "/repositories",
        key,
        serde_json::json!({"name": "only-in-other"}),
    )
    .await;
    // another branch of the same project, which a request naming no branch
    // doesn't read
    let (feature, _feature_tmp) = checkout("onecommons/other", "feature", &db).await;
    let on_feature = "git://unfurl.cloud/onecommons/only-on-feature.git";
    upsert(
        &feature,
        "/repositories",
        on_feature,
        serde_json::json!({"name": "only-on-feature"}),
    )
    .await;

    let other = "&auth_project=onecommons/other";
    let this = format!("&auth_project={REMOTE_PROJECT}");
    for (key, query, expected) in [
        (key, other.to_string(), StatusCode::OK),
        (key, format!("{other}&branch=main"), StatusCode::OK),
        (key, this, StatusCode::NOT_FOUND),
        (key, String::new(), StatusCode::NOT_FOUND),
        (on_feature, other.to_string(), StatusCode::NOT_FOUND),
        (
            on_feature,
            format!("{other}&branch=feature"),
            StatusCode::OK,
        ),
    ] {
        let app = router(make_strict_state(cm.clone()));
        let uri = format!(
            "/cloudmap?kind=repositories&key={}{query}",
            urlencoding::encode(key)
        );
        let (status, body) = get_json(app, &uri).await;
        assert_eq!(status, expected, "{uri}: {body:?}");
    }
}

/// A `type` filter expands subtypes from the `/types` of the worktree read,
/// even when another worktree's types were cached first and their
/// `(count, version sum)` matches.
#[tokio::test]
async fn type_filter_uses_the_worktree_reads_own_types() {
    let (cm, checkouts, _db) = two_worktrees().await;
    // the same writes in both, so the two `/types` stats agree
    for (synced, child_extends) in [
        (&checkouts[0].0, vec![]),
        (&checkouts[1].0, vec!["test.Parent"]),
    ] {
        upsert(
            synced,
            "/types",
            "test.Parent",
            serde_json::json!({"name": "test.Parent", "extends": []}),
        )
        .await;
        upsert(
            synced,
            "/types",
            "test.Child",
            serde_json::json!({"name": "test.Child", "extends": child_extends}),
        )
        .await;
        upsert(
            synced,
            "/artifacts",
            "git://example.com/child.git",
            serde_json::json!({"url": "git://example.com/child.git", "type": {"test.Child": null}}),
        )
        .await;
    }
    let of_parent = "/cloudmap?kind=artifacts&type=test.Parent";
    let app = router(make_strict_state(cm.clone()));
    let (status, body) = get_json(app, of_parent).await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert!(body["result"].get("artifacts").is_none(), "{body:?}");

    let app = router(make_strict_state(cm));
    let (status, body) = get_json(app, &format!("{of_parent}&auth_project=onecommons/other")).await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert!(
        body["result"]["artifacts"]
            .get("git://example.com/child.git")
            .is_some(),
        "{body:?}"
    );
}

#[tokio::test]
async fn no_branch_serves_the_checked_out_ref() {
    // Naming no branch keeps reading the configured working tree whatever it
    // is on — deliberately unlike python's `branch or "main"` default, which
    // would proxy every request for a repo checked out elsewhere.
    let (cm, _tmp) = open_state_with_remote().await;
    let app = router(make_strict_state(cm.clone()));
    let (status, body) = get_json(
        app,
        &format!("/cloudmap?kind=repositories&auth_project={REMOTE_PROJECT}"),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert!(body["result"].get("repositories").is_some(), "{body:?}");

    // `HEAD` names no particular branch either — the reading `routes.rs` gives
    // it when building cache keys — so it is served, not proxied.
    let app = router(make_strict_state(cm));
    let (status, body) = get_json(
        app,
        &format!("/cloudmap?kind=repositories&auth_project={REMOTE_PROJECT}&branch=HEAD"),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert!(body["result"].get("repositories").is_some(), "{body:?}");
}

#[tokio::test]
async fn post_naming_the_checked_out_branch_is_served_locally() {
    // `branch` is an envelope key of the write body, so it reaches the routing
    // gate rather than being rejected as an unknown section.
    let (cm, _tmp) = open_state_with_remote().await;
    let branch = worktree_branch(&cm).await;
    let app = router(make_strict_state(cm));
    let key = "git://unfurl.cloud/onecommons/std.git";
    let (status, body) = post_json_as(
        app,
        serde_json::json!({
            "branch": branch,
            "repositories": { key: { "name": "branch-scoped-write" } },
        }),
        Some(REMOTE_PROJECT),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
}

#[tokio::test]
async fn post_for_another_branch_is_proxied() {
    let (cm, _tmp) = open_state_with_remote().await;
    let key = "git://unfurl.cloud/onecommons/std.git";
    let app = router(make_strict_state(cm.clone()));
    let (status, _body) = post_json_as(
        app,
        serde_json::json!({
            "branch": "some-other-branch",
            "repositories": { key: { "name": "must-not-land" } },
        }),
        Some(REMOTE_PROJECT),
    )
    .await;
    assert_eq!(
        status,
        StatusCode::BAD_GATEWAY,
        "a write for another branch must go to python, not this worktree"
    );

    // The gate runs before anything is applied, so the record is untouched --
    // this worktree can only write to the branch it is checked out on.
    let app = router(make_strict_state(cm));
    let (status, body) = get_json(
        app,
        &format!(
            "/cloudmap?kind=repositories&key={}&auth_project={REMOTE_PROJECT}",
            urlencoding::encode(key)
        ),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_ne!(
        body["result"]["repositories"][key]["name"], "must-not-land",
        "the proxied write must not have landed locally"
    );
}

#[tokio::test]
async fn dev_mode_ignores_a_branch_mismatch() {
    // Same rationale as the auth_project case: in dev mode there is only the
    // one checkout to serve, and its clients aren't expected to name it.
    let (cm, _tmp) = open_state_with_remote().await;
    let app = router(make_state(cm)); // default_config() => dev_mode
    let (status, body) =
        get_json(app, "/cloudmap?kind=repositories&branch=some-other-branch").await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert!(body["result"].get("repositories").is_some(), "{body:?}");
}

#[tokio::test]
async fn post_with_stale_latest_commit_returns_409() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let head = head_oid(tmp.path());
    let key = "git://unfurl.cloud/onecommons/std.git";

    // Matching the current HEAD is accepted.
    let app = router(make_state(cm.clone()));
    let (status, body) = post_json(
        app,
        serde_json::json!({
            "latest_commit": head,
            "repositories": { key: { "name": "occ-ok" } },
        }),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");

    // A commit the repository has moved past is refused, before any record is
    // applied.
    let app = router(make_state(cm.clone()));
    let (status, body) = post_json(
        app,
        serde_json::json!({
            "latest_commit": "0000000000000000000000000000000000000000",
            "repositories": { key: { "name": "occ-stale" } },
        }),
    )
    .await;
    assert_eq!(status, StatusCode::CONFLICT, "{body:?}");
    let msg = body["message"].as_str().unwrap_or_default();
    assert_eq!(body["code"], "CONFLICT", "{body:?}");
    assert!(msg.contains("latest_commit"), "{body:?}");
    assert!(
        msg.contains(&head),
        "should report the current revision: {body:?}"
    );

    // The refused batch left nothing behind.
    let app = router(make_state(cm));
    let (status, body) = get_json(
        app,
        &format!(
            "/cloudmap?kind=repositories&key={}",
            urlencoding::encode(key)
        ),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["result"]["repositories"][key]["name"], "occ-ok");
}

#[tokio::test]
async fn post_without_latest_commit_skips_the_check() {
    let (cm, _synced, _tmp) = open_two_file_state().await;
    let app = router(make_state(cm));
    let key = "git://unfurl.cloud/onecommons/std.git";
    let (status, body) = post_json(
        app,
        serde_json::json!({ "repositories": { key: { "name": "no-occ" } } }),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
}

// ---------------------------------------------------------------------------
// GET /cloudmap paging
// ---------------------------------------------------------------------------

/// Page through `uri` at `page_size`, returning every `(section, key)` seen
/// in the order the server produced it, plus the number of requests made.
async fn walk_pages(
    cm: CloudMapState,
    uri: &str,
    page_size: usize,
) -> (Vec<(String, String)>, usize) {
    let mut seen = Vec::new();
    let mut token: Option<String> = None;
    let mut requests = 0;
    loop {
        let mut paged = format!("{uri}&limit={page_size}");
        if let Some(t) = &token {
            paged.push_str(&format!("&page_token={}", urlencoding::encode(t)));
        }
        let app = router(make_state(cm.clone()));
        let (status, body) = get_json(app, &paged).await;
        requests += 1;
        assert_eq!(status, StatusCode::OK, "{body:?}");
        let env = body.as_object().expect("response object");
        assert!(
            !env.contains_key("followed"),
            "a paged request is keyless, so it never asks to follow"
        );
        for (section, entries) in env["result"].as_object().expect("result") {
            for k in entries.as_object().expect("section").keys() {
                seen.push((section.clone(), k.clone()));
            }
        }
        token = env
            .get("next_page_token")
            .and_then(Value::as_str)
            .map(str::to_string);
        if token.is_none() {
            return (seen, requests);
        }
        assert!(requests < 100, "paging failed to terminate");
    }
}

#[tokio::test]
async fn paged_walk_matches_unpaged() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm.clone()));
    let (_status, body) = get_json(app, "/cloudmap?kind=artifacts").await;
    let mut expected: Vec<String> = body["result"]["artifacts"]
        .as_object()
        .expect("artifacts")
        .keys()
        .cloned()
        .collect();
    expected.sort();

    let (seen, requests) = walk_pages(cm, "/cloudmap?kind=artifacts", 2).await;
    assert!(requests > 1, "fixture should need several pages at limit=2");
    assert!(seen.iter().all(|(s, _)| s == "artifacts"));
    let keys: Vec<String> = seen.into_iter().map(|(_, k)| k).collect();
    let mut sorted = keys.clone();
    sorted.sort();
    assert_eq!(keys, sorted, "records come back in key order");
    assert_eq!(keys, expected, "pages concatenate to the unpaged section");
}

#[tokio::test]
async fn paged_last_page_carries_no_token() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm.clone()));
    let (_status, body) = get_json(app, "/cloudmap?kind=artifacts").await;
    let size = body["result"]["artifacts"]
        .as_object()
        .expect("artifacts")
        .len();

    for limit in [size, size + 5] {
        let app = router(make_state(cm.clone()));
        let (status, body) =
            get_json(app, &format!("/cloudmap?kind=artifacts&limit={limit}")).await;
        assert_eq!(status, StatusCode::OK);
        assert!(
            body.get("next_page_token").is_none(),
            "limit={limit} should answer in one page: {body:?}"
        );
        assert_eq!(
            body["result"]["artifacts"]
                .as_object()
                .expect("artifacts")
                .len(),
            size
        );
    }
}

#[tokio::test]
async fn paged_empty_result_is_an_empty_document() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let (status, body) = get_json(app, "/cloudmap?kind=artifacts&type=no.such.Type&limit=5").await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["result"], serde_json::json!({}));
    assert!(body.get("followed").is_none());
    assert!(body.get("next_page_token").is_none());
}

#[tokio::test]
async fn paged_with_type_filter() {
    // The type filter narrows before the page is cut.
    let (cm, _tmp) = open_cloudmap_state().await;
    let uri = "/cloudmap?kind=artifacts&type=cloudmap.artifacts.ci.GitLabPipeline";
    let (seen, _requests) = walk_pages(cm, uri, 1).await;
    assert_eq!(
        seen.len(),
        4,
        "fixture has four pipeline artifacts: {seen:?}"
    );
    assert!(seen.iter().all(|(_, k)| k.ends_with(".gitlab-ci.yml")));
}

#[tokio::test]
async fn paged_survives_a_deleted_anchor() {
    // The cursor is a value, not a row reference: a key that isn't in the
    // document still resumes at the right place.
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm.clone()));
    let (_status, body) = get_json(app, "/cloudmap?kind=artifacts").await;
    let mut keys: Vec<String> = body["result"]["artifacts"]
        .as_object()
        .expect("artifacts")
        .keys()
        .cloned()
        .collect();
    keys.sort();

    let token = encode_page_token("/artifacts", &format!("{}\u{1}gone", keys[0]));
    let app = router(make_state(cm));
    let (status, body) = get_json(
        app,
        &format!(
            "/cloudmap?kind=artifacts&limit=50&page_token={}",
            urlencoding::encode(&token)
        ),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let mut got: Vec<String> = body["result"]["artifacts"]
        .as_object()
        .expect("artifacts")
        .keys()
        .cloned()
        .collect();
    got.sort();
    assert_eq!(got, keys[1..].to_vec());
}

#[tokio::test]
async fn paged_rejects_key_and_bad_parameters() {
    let (cm, _tmp) = open_cloudmap_state().await;

    let app = router(make_state(cm.clone()));
    let (status, _body) = get_json(
        app,
        "/cloudmap?kind=artifacts&limit=2&key=pkg:oci/example/image",
    )
    .await;
    assert_eq!(
        status,
        StatusCode::BAD_REQUEST,
        "a key selects one record, so there is nothing to page"
    );

    for bad in ["0", "-1"] {
        let app = router(make_state(cm.clone()));
        let (status, _body) = get_json(app, &format!("/cloudmap?kind=artifacts&limit={bad}")).await;
        assert_eq!(
            status,
            StatusCode::UNPROCESSABLE_ENTITY,
            "limit={bad} violates its schema bound, as it does on the python side"
        );
    }

    // no delimiter, empty key, and a section that isn't one -- the last
    // would otherwise resume from the wrong place in the ordering
    for bad in ["artifacts", "artifacts/", "nosuchsection/key"] {
        let app = router(make_state(cm.clone()));
        let (status, _body) = get_json(
            app,
            &format!(
                "/cloudmap?kind=artifacts&limit=2&page_token={}",
                urlencoding::encode(bad)
            ),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "page_token={bad}");
    }
}

#[tokio::test]
async fn paged_follows_from_the_page() {
    // A paged walk starts from that page's records -- never from the probe
    // record, which belongs to the next page -- and the cap is per page.
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(app, "/cloudmap?kind=repositories&limit=2&follow=10").await;
    assert_eq!(status, StatusCode::OK);
    let page = body["result"]["repositories"]
        .as_object()
        .expect("repositories");
    assert_eq!(page.len(), 2);
    let followed = body["followed"].as_object().expect("followed");
    assert!(!followed.is_empty(), "the page references other records");
    let total: usize = followed
        .values()
        .map(|sec| sec.as_object().map(|m| m.len()).unwrap_or(0))
        .sum();
    assert!(total <= 10, "the cap applies per page");

    // Walking the same page again is deterministic.
    let app = router(make_state(cm));
    let (_status, again) = get_json(app, "/cloudmap?kind=repositories&limit=2&follow=10").await;
    assert_eq!(again["followed"], body["followed"]);
    assert_eq!(again["result"], body["result"]);
}

#[tokio::test]
async fn paged_follow_excludes_the_probe_records_neighbours() {
    // The page is cut before the walk. Fetching one record with follow must
    // not report anything reachable only from the *second* record, which the
    // limit+1 probe fetched but the page does not contain.
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm.clone()));
    let (_s, one) = get_json(app, "/cloudmap?kind=repositories&limit=1&follow=100").await;
    let first_key = one["result"]["repositories"]
        .as_object()
        .expect("repositories")
        .keys()
        .next()
        .expect("one record")
        .clone();

    // The same single record addressed by key walks to the same neighbourhood.
    let app = router(make_state(cm));
    let (_s, by_key) = get_json(
        app,
        &format!(
            "/cloudmap?kind=repositories&key={}&follow=100",
            urlencoding::encode(&first_key)
        ),
    )
    .await;
    assert_eq!(
        one["followed"], by_key["followed"],
        "a one-record page must walk exactly what that record reaches"
    );
}

#[test]
fn page_token_wire_format_is_pinned() {
    // The python handler's `_encode_page_token` produces this same string;
    // its twin test asserts the identical literal. A client may page across
    // the two implementations, so the encoding cannot drift.
    assert_eq!(encode_page_token("/artifacts", "pkg:x"), "artifacts/pkg:x");
}

#[tokio::test]
async fn since_version_reports_deleted_records() {
    // A delete is invisible to a live read -- the row just stops being
    // returned -- so an incremental read has to carry a tombstone or a
    // client can never learn about it.
    let (cm, _tmp) = open_cloudmap_state().await;
    let key = "git://unfurl.cloud/onecommons/blueprints/odoo.git";

    let synced = cm.synced();
    let watermark = synced
        .find_records(&unfurl_git_sync::RecordQuery::default())
        .await
        .expect("find")
        .iter()
        .map(|r| r.version)
        .max()
        .expect("records");
    synced
        .delete_record(Some("cloudmap.yaml"), "/repositories", key, None, false)
        .await
        .expect("delete");

    // A live read no longer has it...
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(app, "/cloudmap?kind=repositories").await;
    assert_eq!(status, StatusCode::OK);
    assert!(body["result"]["repositories"].get(key).is_none());

    // ...but catching up from the watermark reports it as gone.
    let app = router(make_state(cm));
    let (status, body) = get_json(app, &format!("/cloudmap?since_version={watermark}")).await;
    assert_eq!(status, StatusCode::OK);
    let tomb = &body["result"]["repositories"][key];
    assert_eq!(
        tomb["unfurl.server.deleted"],
        serde_json::json!(true),
        "the tombstone must be flagged: {body:?}"
    );
}

#[tokio::test]
async fn a_rewritten_head_resets_a_stale_since_version() {
    // A reset drops a commit's record from the view without a tombstone,
    // so a cursor from before it can't catch up; a re-read hands back one
    // that can.
    let (cm, tmp) = open_cloudmap_state().await;
    let git = |args: &[&str]| {
        let out = std::process::Command::new("git")
            .args(args)
            .current_dir(tmp.path())
            .output()
            .expect("git");
        assert!(out.status.success(), "git {args:?}: {out:?}");
        String::from_utf8(out.stdout)
            .expect("utf8")
            .trim()
            .to_string()
    };
    let base = git(&["rev-parse", "HEAD"]);
    let synced = cm.synced();
    synced
        .upsert_record(
            Some("cloudmap.yaml"),
            "/repositories",
            "git://example.com/dropped.git",
            serde_json::json!({"name": "dropped"}),
            None,
            false,
        )
        .await
        .expect("write");
    synced
        .commit_repository("dropped", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("a commit");

    let (status, body) = get_json(router(make_state(cm.clone())), "/cloudmap").await;
    assert_eq!(status, StatusCode::OK);
    let stale = body["version"].as_i64().expect("version: {body:?}");

    git(&["reset", "-q", "--hard", &base]);
    synced
        .update_from_working_dir(unfurl_git_sync::ScanOptions::default())
        .await
        .expect("scan after the reset");

    let uri = format!("/cloudmap?since_version={stale}");
    let (status, body) = get_json(router(make_state(cm.clone())), &uri).await;
    assert_eq!(status, StatusCode::CONFLICT, "{body:?}");
    assert_eq!(body["code"], "RESET");

    let (status, body) = get_json(router(make_state(cm.clone())), "/cloudmap").await;
    assert_eq!(status, StatusCode::OK);
    assert!(body["result"]["repositories"]
        .get("git://example.com/dropped.git")
        .is_none());
    let resume = body["version"].as_i64().expect("version");

    let uri = format!("/cloudmap?since_version={resume}");
    let (status, body) = get_json(router(make_state(cm)), &uri).await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(
        body["result"],
        serde_json::json!({}),
        "nothing changed since"
    );
}

// ---------------------------------------------------------------------------
// GET /cloudmap/facets
// ---------------------------------------------------------------------------

/// Seed a small, controlled dataset for the facet tests on top of the
/// fixture: a two-level type hierarchy in `/types` and artifacts
/// carrying topics arrays (with a duplicate element), platform objects
/// in *both* key orders, and one record with none of it.
async fn seed_facet_records(cm: CloudMapState) {
    let body = serde_json::json!({
        "types": {
            "FacetBase": {"name": "FacetBase", "kind": "artifact",
                          "extends": ["FacetBase"]},
            "FacetDerived": {"name": "FacetDerived", "kind": "artifact",
                             "extends": ["FacetDerived", "FacetBase"]},
        },
        "artifacts": {
            "facet:a1": {"type": {"FacetDerived": {}},
                "metadata": {"topics": ["db", "web"],
                "platforms": [{"os": "linux", "architecture": "amd64"},
                              {"os": "windows", "architecture": "arm64"}]}},
            "facet:a2": {"type": {"FacetBase": {}},
                "metadata": {"topics": ["db", "db"]}},
            "facet:a3": {"type": {"FacetDerived": {}},
                "metadata": {"topics": ["web"],
                "platforms": [{"architecture": "amd64", "os": "linux"}]}},
            "facet:a4": {"metadata": {"title": "quiet"}},
        }
    });
    let app = router(make_state(cm));
    let (status, _) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK, "seeding must succeed");
}

/// How many records a `/cloudmap` response holds across its sections.
fn count_records(result: &Value) -> usize {
    result
        .as_object()
        .map(|sections| {
            sections
                .values()
                .filter_map(Value::as_object)
                .map(|records| records.len())
                .sum()
        })
        .unwrap_or(0)
}

#[tokio::test]
async fn facets_group_by_topics() {
    let (cm, _tmp) = open_cloudmap_state().await;
    seed_facet_records(cm.clone()).await;

    let app = router(make_state(cm));
    let (status, body) = get_json(
        app,
        "/cloudmap/facets?kind=artifacts&group_by=metadata/topics",
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(body["meta"]["group_by"], "/metadata/topics");
    assert_eq!(body["meta"]["facets"], serde_json::json!([]));
    assert_eq!(
        body["meta"]["subtypes"], false,
        "no type column, so no rollup was applied"
    );
    // 11 fixture artifacts + 4 seeded.
    assert_eq!(body["total"], 15);
    assert_eq!(
        body["groups"],
        serde_json::json!({
            "db":  {"count": 2},
            "web": {"count": 2},
        }),
        "a2's duplicate 'db' counts once; no `facets` key without facet columns"
    );
}

#[tokio::test]
async fn facets_subtypes_invariant_matches_type_filter() {
    // The whole point of the rollup: for every type name, the
    // `group_by=type` bucket equals what `?type=T` selects.
    let (cm, _tmp) = open_cloudmap_state().await;
    seed_facet_records(cm.clone()).await;

    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(app, "/cloudmap/facets?kind=artifacts&group_by=type").await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(body["meta"]["subtypes"], true);
    let groups = body["groups"].as_object().expect("groups object");
    assert!(
        groups.contains_key("FacetBase"),
        "rollup must surface the base type: {groups:?}"
    );
    for (type_name, entry) in groups {
        let app = router(make_state(cm.clone()));
        let uri = format!(
            "/cloudmap?kind=artifacts&type={}",
            urlencoding::encode(type_name)
        );
        let (status, selected) = get_json(app, &uri).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            entry["count"].as_u64().expect("count") as usize,
            count_records(&selected["result"]),
            "bucket for {type_name:?} must count exactly what ?type= selects"
        );
    }

    // subtypes=false counts exact declared names only: the base type's
    // bucket shrinks to its own record.
    let app = router(make_state(cm));
    let (status, body) = get_json(
        app,
        "/cloudmap/facets?kind=artifacts&group_by=type&subtypes=false",
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(body["meta"]["subtypes"], false);
    assert_eq!(body["groups"]["FacetBase"]["count"], 1);
    assert_eq!(body["groups"]["FacetDerived"]["count"], 2);
}

#[tokio::test]
async fn facets_repeated_and_composite_columns() {
    let (cm, _tmp) = open_cloudmap_state().await;
    seed_facet_records(cm.clone()).await;

    // Two columns: a composite (type × platforms) and a simple one --
    // the repeated `facet=` spelling the extractor must support.
    let app = router(make_state(cm));
    let (status, body) = get_json(
        app,
        "/cloudmap/facets?kind=artifacts&group_by=metadata/topics\
         &facet=type,metadata/platforms&facet=type&subtypes=false",
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(
        body["meta"]["facets"],
        serde_json::json!([["/type", "/metadata/platforms"], ["/type"]])
    );
    let linux = r#"["FacetDerived",{"architecture":"amd64","os":"linux"}]"#;
    let windows = r#"["FacetDerived",{"architecture":"arm64","os":"windows"}]"#;
    assert_eq!(
        body["groups"]["web"],
        serde_json::json!({
            "count": 2,
            "facets": [
                // composite cells: canonical JSON arrays; a1's and a3's
                // differently-spelled platforms merge into one bucket
                {linux: 2, windows: 1},
                {"FacetDerived": 2},
            ],
        }),
        "{body:?}"
    );
    assert_eq!(
        body["groups"]["db"],
        serde_json::json!({
            "count": 2,
            "facets": [
                // a2 has no platforms, so only a1 reaches the composite
                {linux: 1, windows: 1},
                {"FacetBase": 1, "FacetDerived": 1},
            ],
        }),
        "{body:?}"
    );
}

#[tokio::test]
async fn facets_error_statuses() {
    let (cm, _tmp) = open_cloudmap_state().await;

    // Missing required group_by: schema-level, 422 like APIFlask.
    let app = router(make_state(cm.clone()));
    let (status, _) = get_json(app, "/cloudmap/facets?kind=artifacts").await;
    assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY);

    // Empty path segment: semantic, 400.
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(app, "/cloudmap/facets?group_by=metadata//topics").await;
    assert_eq!(status, StatusCode::BAD_REQUEST, "{body:?}");

    // Bad facet member path: 400 too.
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(app, "/cloudmap/facets?group_by=type&facet=a//b").await;
    assert_eq!(status, StatusCode::BAD_REQUEST, "{body:?}");

    // Unknown kind: 404, same as GET /cloudmap.
    let app = router(make_state(cm));
    let (status, body) = get_json(app, "/cloudmap/facets?kind=nope&group_by=type").await;
    assert_eq!(status, StatusCode::NOT_FOUND, "{body:?}");
}

#[tokio::test]
async fn facets_missing_group_path_yields_empty_groups() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let app = router(make_state(cm));
    let (status, body) = get_json(app, "/cloudmap/facets?group_by=no/such/path").await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(body["groups"], serde_json::json!({}));
    assert!(
        body["total"].as_i64().expect("total") > 0,
        "records without the path still count toward total"
    );
}

#[tokio::test]
async fn reads_without_kind_leave_out_the_metadata_singleton() {
    let dir = tempfile::tempdir().expect("tempdir");
    let fixture = dir.path().join("cloudmap.yaml");
    let mut yaml = std::fs::read_to_string(Path::new(env!("CARGO_MANIFEST_DIR")).join(FIXTURE))
        .expect("fixture exists");
    yaml.push_str("metadata:\n  title: The map\n  topics: [db]\n");
    std::fs::write(&fixture, yaml).expect("write fixture");
    let (cm, _tmp) = open_cloudmap_state_from(fixture.to_str().expect("utf-8 path")).await;

    // Facets count what `/cloudmap` returns, in sections `kind` can name.
    let app = router(make_state(cm.clone()));
    let (status, all) = get_json(app, "/cloudmap").await;
    assert_eq!(status, StatusCode::OK, "{all:?}");
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(app, "/cloudmap/facets?group_by=$kind").await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(body["total"], count_records(&all["result"]));
    let groups = body["groups"].as_object().expect("groups object");
    assert!(
        groups
            .keys()
            .all(|kind| KIND_TO_PATH_KINDS.contains(&kind.as_str())),
        "{groups:?}"
    );
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(app, "/cloudmap/facets?group_by=topics").await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(
        body["groups"],
        serde_json::json!({}),
        "the map's own topics"
    );

    // Paging one record at a time never stops at the singleton.
    let mut token: Option<String> = None;
    let mut seen = 0;
    loop {
        let uri = match &token {
            Some(t) => format!("/cloudmap?limit=1&page_token={}", urlencoding::encode(t)),
            None => "/cloudmap?limit=1".to_string(),
        };
        let app = router(make_state(cm.clone()));
        let (status, page) = get_json(app, &uri).await;
        assert_eq!(status, StatusCode::OK, "{uri}: {page:?}");
        seen += count_records(&page["result"]);
        match page.get("next_page_token").and_then(Value::as_str) {
            Some(t) => token = Some(t.to_string()),
            None => break,
        }
    }
    assert_eq!(seen, count_records(&all["result"]));
}

/// The sections the `kind` parameter accepts.
const KIND_TO_PATH_KINDS: &[&str] = &[
    "repositories",
    "artifacts",
    "components",
    "services",
    "instantiations",
    "types",
];

#[tokio::test]
async fn post_keeps_every_form_of_a_typed_url_entry() {
    // A client posting back a record it read sends all three: no type,
    // a type reference, and under a label a nested map of the same.
    let (cm, _tmp) = open_cloudmap_state().await;
    let key = "pkg:generic/typed-urls";
    let references = serde_json::json!({
        "pkg:generic/plain": null,
        "pkg:generic/typed": {"tosca.artifacts.File": null},
        "a-label": {"pkg:generic/nested": null},
    });
    let record = serde_json::json!({
        "type": {"cloudmap.artifacts.Text": null},
        "references": references,
    });
    let (status, body) = post_json(
        router(make_state(cm.clone())),
        serde_json::json!({"artifacts": {key: record}}),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body}");
    let uri = format!("/cloudmap?kind=artifacts&key={}", urlencoding::encode(key));
    let (status, body) = get_json(router(make_state(cm)), &uri).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["result"]["artifacts"][key]["references"], references);
}

/// `GET {path}?{query}`'s JSON body, which has to answer 200.
async fn get_ok(cm: &CloudMapState, path: &str, query: &[(&str, &str)]) -> Value {
    let encoded: Vec<String> = query
        .iter()
        .map(|(name, value)| format!("{name}={}", urlencoding::encode(value)))
        .collect();
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(app, &format!("{path}?{}", encoded.join("&"))).await;
    assert_eq!(status, StatusCode::OK, "{path} {query:?}: {body}");
    body
}

/// A facet's samples are the first records `GET /cloudmap` pages for the
/// same selection, and `missing` counts those `!` selects under `$missing`.
#[tokio::test]
async fn facets_sample_the_first_records_and_count_the_missing() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let select = ("select", "$key,/metadata/title");
    let page = |filter: &'static str| {
        let cm = cm.clone();
        async move {
            let mut query = vec![("kind", "repositories"), select];
            if !filter.is_empty() {
                query.push(("filter", filter));
            }
            get_ok(&cm, "/cloudmap", &query).await["result"].clone()
        }
    };
    let facets = |extra: &'static [(&'static str, &'static str)]| {
        let cm = cm.clone();
        async move {
            let mut query = vec![("group_by", "$kind"), ("facet", "/metadata/topics"), select];
            query.extend_from_slice(extra);
            get_ok(&cm, "/cloudmap/facets", &query).await
        }
    };
    let first = |doc: &Value, n: usize| {
        let records = doc["repositories"].as_object().expect("repositories");
        let first: serde_json::Map<String, Value> = records
            .iter()
            .take(n)
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect();
        serde_json::json!({ "repositories": first })
    };

    let body = facets(&[("sample", "2"), ("missing", "true")]).await;
    assert_eq!(body["meta"]["missing"], Value::Bool(true));
    let repos = &body["groups"]["repositories"];
    assert_eq!(repos["sample"], first(&page("").await, 2));
    let without = page("!/metadata/topics").await;
    let count = without["repositories"].as_object().expect("records").len();
    assert_eq!(
        repos["facets"][0],
        serde_json::json!({"$missing": count, "documentation": 1, "library": 1})
    );
    assert_eq!(repos["samples"][0]["$missing"], first(&without, 2));
    assert_eq!(
        repos["samples"][0]["library"],
        page("/metadata/topics=library").await
    );

    let body = facets(&[]).await;
    assert_eq!(body["meta"]["missing"], Value::Bool(false));
    assert!(body["groups"]["repositories"]["facets"][0]
        .get("$missing")
        .is_none());
    assert!(body["groups"]["repositories"].get("sample").is_none());

    let body = facets(&[("facet", "/metadata/topics,/private"), ("missing", "true")]).await;
    assert_eq!(
        body["groups"]["repositories"]["facets"][1]["[\"$missing\",true]"],
        serde_json::json!(1)
    );

    for bad in ["0", "-1"] {
        let app = router(make_state(cm.clone()));
        let (status, _) = get_json(
            app,
            &format!("/cloudmap/facets?group_by=$kind&sample={bad}"),
        )
        .await;
        assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY, "sample={bad}");
    }
}

#[tokio::test]
async fn facets_group_by_kind() {
    let (cm, _tmp) = open_cloudmap_state().await;
    seed_facet_records(cm.clone()).await;

    // Each section's group counts what `kind=` selects, and its rolled-up
    // `type` column is that section's own `group_by=type`.
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(app, "/cloudmap/facets?group_by=$kind&facet=type").await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(
        body["meta"],
        serde_json::json!({
            "group_by": "$kind",
            "facets": [["/type"]],
            "subtypes": true,
            "missing": false,
        })
    );
    let groups = body["groups"].as_object().expect("groups object");
    assert!(groups.contains_key("artifacts"), "{groups:?}");
    assert!(groups.contains_key("types"), "{groups:?}");
    for (kind, entry) in groups {
        let app = router(make_state(cm.clone()));
        let (status, selected) = get_json(app, &format!("/cloudmap?kind={kind}")).await;
        assert_eq!(status, StatusCode::OK, "{selected:?}");
        assert_eq!(
            entry["count"].as_u64().expect("count") as usize,
            count_records(&selected["result"]),
            "{kind}"
        );
        let app = router(make_state(cm.clone()));
        let uri = format!("/cloudmap/facets?kind={kind}&group_by=type");
        let (status, by_type) = get_json(app, &uri).await;
        assert_eq!(status, StatusCode::OK, "{by_type:?}");
        let type_counts: serde_json::Map<String, Value> = by_type["groups"]
            .as_object()
            .expect("groups object")
            .iter()
            .map(|(name, group)| (name.clone(), group["count"].clone()))
            .collect();
        assert_eq!(entry["facets"][0], Value::Object(type_counts), "{kind}");
    }

    // In a composite column, and with `kind=` selecting one section.
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(
        app,
        "/cloudmap/facets?kind=artifacts&group_by=$kind&facet=$kind,type&subtypes=false",
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(
        body["meta"]["facets"],
        serde_json::json!([["$kind", "/type"]])
    );
    let groups = body["groups"].as_object().expect("groups object");
    assert_eq!(groups.keys().collect::<Vec<_>>(), ["artifacts"]);
    let cells = &groups["artifacts"]["facets"][0];
    assert_eq!(cells[r#"["artifacts","FacetDerived"]"#], 2, "{cells:?}");
    assert_eq!(cells[r#"["artifacts","FacetBase"]"#], 1, "{cells:?}");

    // With a leading slash it's an ordinary pointer, which no record has.
    let app = router(make_state(cm));
    let (status, body) = get_json(app, "/cloudmap/facets?group_by=/$kind").await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(body["meta"]["group_by"], "/$kind");
    assert_eq!(body["groups"], serde_json::json!({}));
}

#[tokio::test]
async fn facets_non_ascii_canonical_keys() {
    // Canonical keys carry non-ASCII characters raw. The python test
    // test_cloudmap_facets_non_ascii_canonical_keys asserts this same
    // literal, which is what pins the two implementations to one
    // spelling (python's json.dumps would otherwise escape it to
    // "café").
    let (cm, _tmp) = open_cloudmap_state().await;
    let body = serde_json::json!({
        "artifacts": {
            "facet:unicode": {
                "type": {"FacetBase": {}},
                "metadata": {"platforms": [{"os": "linux", "variant": "café"}]},
            }
        }
    });
    let app = router(make_state(cm.clone()));
    let (status, _) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK);

    let app = router(make_state(cm));
    let (status, body) = get_json(
        app,
        "/cloudmap/facets?kind=artifacts&group_by=metadata/platforms",
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(
        body["groups"],
        serde_json::json!({r#"{"os":"linux","variant":"café"}"#: {"count": 1}}),
        "{body:?}"
    );
}

/// The `(section, key)` of every record `GET /cloudmap` returns for the
/// query string `query`, or its status when that isn't 200.
async fn selected(
    cm: &CloudMapState,
    query: &[(&str, &str)],
) -> Result<BTreeSet<(String, String)>, StatusCode> {
    let encoded: Vec<String> = query
        .iter()
        .map(|(name, value)| format!("{name}={}", urlencoding::encode(value)))
        .collect();
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(app, &format!("/cloudmap?{}", encoded.join("&"))).await;
    if status != StatusCode::OK {
        return Err(status);
    }
    let result = body["result"].as_object().expect("a result object");
    Ok(result
        .iter()
        .flat_map(|(section, records)| {
            let keys = records.as_object().expect("a section").keys();
            keys.map(move |key| (section.clone(), key.clone()))
        })
        .collect())
}

/// [`selected`], which has to answer 200.
async fn pick(cm: &CloudMapState, query: &[(&str, &str)]) -> BTreeSet<(String, String)> {
    selected(cm, query).await.expect("200")
}

#[tokio::test]
async fn negations_quoting_and_any_select_records() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let set = |keys: &[(&str, &str)]| -> BTreeSet<(String, String)> {
        keys.iter()
            .map(|(s, k)| (s.to_string(), k.to_string()))
            .collect()
    };
    let everything = pick(&cm, &[]).await;
    let std = set(&[("repositories", "git://unfurl.cloud/onecommons/std.git")]);
    let dash = set(&[("repositories", "git://unfurl.cloud/feb20a/dashboard.git")]);
    let without = |out: &BTreeSet<(String, String)>| &everything - out;

    // `!=` and `!` select exactly what `=` and the bare path don't, records
    // without the path included
    assert_eq!(
        pick(&cm, &[("filter", "/metadata/topics!=documentation")]).await,
        without(&std)
    );
    assert_eq!(
        pick(
            &cm,
            &[(
                "filter",
                "/metadata/topics!=[\"documentation\",\"library\"]"
            )]
        )
        .await,
        without(&std)
    );
    assert_eq!(
        pick(&cm, &[("filter", "/private!=true")]).await,
        without(&dash)
    );
    assert_eq!(
        pick(&cm, &[("filter", "!/metadata/topics")]).await,
        without(&std)
    );
    // a leading `!` negates any term
    assert_eq!(
        pick(&cm, &[("filter", "!/private=true")]).await,
        without(&dash)
    );
    assert_eq!(
        pick(
            &cm,
            &[(
                "filter",
                "!/metadata/homepage_url^=https://unfurl.cloud/feb20a"
            )]
        )
        .await,
        without(&dash)
    );

    // a quoted path or value is a JSON string
    assert_eq!(
        pick(&cm, &[("filter", "\"/metadata/topics\"=library")]).await,
        std
    );
    assert_eq!(
        pick(
            &cm,
            &[(
                "filter",
                "/metadata/homepage_url^=\"https://unfurl.cloud/feb20a\""
            )]
        )
        .await,
        dash
    );
    assert_eq!(
        pick(&cm, &[("filter", "\"/metadata/odd!\"!=x")]).await,
        everything,
        "a quoted key may end in `!`"
    );

    // `any` ORs its terms, and the `any`s AND with each other and the rest
    let either = ("any", "/private=true,/metadata/topics=library");
    assert_eq!(pick(&cm, &[either]).await, &std | &dash);
    assert_eq!(pick(&cm, &[either, ("any", "/metadata/topics")]).await, std);
    assert_eq!(
        pick(&cm, &[either, ("filter", "/private!=true")]).await,
        std
    );
    assert_eq!(
        pick(
            &cm,
            &[(
                "any",
                "/metadata/topics=[\"documentation\",\"library\"], /private=true"
            )]
        )
        .await,
        &std | &dash,
        "a comma inside an array doesn't end a term"
    );
    assert_eq!(
        pick(&cm, &[("any", "!/metadata/topics,/metadata/topics=[]")]).await,
        without(&std)
    );
    assert_eq!(
        pick(&cm, &[("any", " , ")]).await,
        everything,
        "blank terms drop"
    );

    for bad in [
        ("filter", "!/private!=true"),
        ("filter", "/private=\"x\"y"),
        ("filter", "/metadata/title=\"C:\\dir\""),
        ("filter", "\"/private\"x"),
        ("filter", "/metadata/\"title"),
        ("any", "/private=[1,2]x,/metadata"),
        ("any", "/private=true,/metadata/\"title"),
    ] {
        assert_eq!(
            selected(&cm, &[bad]).await,
            Err(StatusCode::BAD_REQUEST),
            "{bad:?}"
        );
    }
}

/// `<:` and `:>` match a value that is one of their type names, or a
/// subtype or a supertype of one, by the `/types` records' `extends`.
#[tokio::test]
async fn type_operators_select_by_the_type_tree() {
    let (cm, _tmp) = open_cloudmap_state().await;
    let types = |names: &[&str]| -> BTreeSet<(String, String)> {
        names
            .iter()
            .map(|name| ("types".to_string(), name.to_string()))
            .collect()
    };
    let aws = "unfurl.relationships.ConnectsTo.AWSAccount";
    let gcp = "unfurl.relationships.ConnectsTo.GoogleCloudProject";
    let odoo = "Odoo@unfurl.cloud/onecommons/blueprints/odoo";
    let in_types = |filter: &'static str| [("kind", "types"), ("filter", filter)];

    assert_eq!(
        pick(
            &cm,
            &in_types("/name<:unfurl.relationships.ConnectsTo.CloudAccount")
        )
        .await,
        types(&[aws, gcp]),
        "subtypes"
    );
    assert_eq!(
        pick(
            &cm,
            &in_types("/name:>unfurl.relationships.ConnectsTo.AWSAccount")
        )
        .await,
        types(&[aws]),
        "supertypes"
    );
    assert_eq!(
        pick(
            &cm,
            &in_types("/extends:>unfurl.relationships.ConnectsTo.AWSAccount")
        )
        .await,
        types(&[aws, gcp]),
        "an array's elements, CloudAccount among AWSAccount's supertypes"
    );
    assert_eq!(
        pick(
            &cm,
            &in_types("!/name<:unfurl.relationships.ConnectsTo.CloudAccount")
        )
        .await,
        types(&[odoo]),
        "negated"
    );
    assert_eq!(
        pick(
            &cm,
            &in_types(
                "\"/name\"<:[\"tosca.nodes.Root\",\"unfurl.relationships.ConnectsTo.AWSAccount\"]"
            )
        )
        .await,
        types(&[aws, odoo]),
        "a quoted path, and a list of names"
    );
    assert_eq!(
        pick(&cm, &in_types("/name<:Nowhere")).await,
        types(&[]),
        "a name without a record is itself"
    );
    let typed = pick(&cm, &[("filter", "/type<:tosca.nodes.Root")]).await;
    assert_eq!(
        typed,
        pick(&cm, &[("type", "tosca.nodes.Root")]).await,
        "an object's keys: `type<:` is `type=`"
    );
    assert!(!typed.is_empty());
    assert_eq!(
        pick(
            &cm,
            &[
                ("kind", "types"),
                (
                    "any",
                    "/name<:Nowhere,/name:>Odoo@unfurl.cloud/onecommons/blueprints/odoo"
                )
            ]
        )
        .await,
        types(&[odoo]),
        "in `any`"
    );

    for bad in ["/name<:[]", "/name<:[1]", "/name:>[\"a\"]x"] {
        assert_eq!(
            selected(&cm, &[("filter", bad)]).await,
            Err(StatusCode::BAD_REQUEST),
            "{bad:?}"
        );
    }
}

#[tokio::test]
async fn repeated_filters_and_together() {
    // `filter=` repeats: every occurrence must match (the clauses AND in
    // SQL). Extraction goes through the repeated-key extractor, so this
    // also guards the serde_html_form swap on GET /cloudmap.
    let (cm, _tmp) = open_cloudmap_state().await;

    // Both filters hold for the dashboard repo.
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(
        app,
        &format!(
            "/cloudmap?filter={}&filter={}",
            urlencoding::encode("/private=true"),
            urlencoding::encode("/branches/main=4551885dfab39991cfdb958cb79fcb6aa282481d"),
        ),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    let repos = body["result"]["repositories"]
        .as_object()
        .expect("repositories matched");
    assert_eq!(
        repos.keys().collect::<Vec<_>>(),
        vec!["git://unfurl.cloud/feb20a/dashboard.git"],
        "{body:?}"
    );

    // The discriminating case: each filter matches a record on its own,
    // but no record matches both — an OR (or applying only the first
    // occurrence) would return records.
    let app = router(make_state(cm.clone()));
    let (status, body) = get_json(
        app,
        &format!(
            "/cloudmap?filter={}&filter={}",
            urlencoding::encode("/private=true"),
            urlencoding::encode(
                "/metadata/homepage_url=https://unfurl.cloud/onecommons/blueprints/odoo"
            ),
        ),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(body["result"], serde_json::json!({}), "{body:?}");

    // The same repetition narrows a facet aggregation.
    let app = router(make_state(cm));
    let (status, body) = get_json(
        app,
        &format!(
            "/cloudmap/facets?kind=repositories&group_by=private&filter={}&filter={}",
            urlencoding::encode("/private=true"),
            urlencoding::encode("/branches/main=4551885dfab39991cfdb958cb79fcb6aa282481d"),
        ),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(body["total"], 1, "{body:?}");
    assert_eq!(body["groups"], serde_json::json!({"true": {"count": 1}}));
}

/// Paging with `limit=1` over a key held by two files must still reach
/// every later record: the page that carries the pair exceeds the limit,
/// and the walk has to continue past it.
#[tokio::test]
async fn paging_over_a_duplicated_key_reaches_the_tail() {
    let (cm, synced, _tmp) = open_two_file_state().await;
    let dup = "git://example.com/two-files.git";
    for file in ["cloudmap.yaml", ALT_FILE] {
        synced
            .upsert_record(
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
    let expected: Vec<String> = synced
        .find_records(&unfurl_git_sync::RecordQuery::default().path("/repositories"))
        .await
        .expect("all")
        .into_iter()
        .map(|r| r.key)
        .collect::<std::collections::BTreeSet<_>>()
        .into_iter()
        .collect();

    let mut seen: Vec<String> = Vec::new();
    let mut token: Option<String> = None;
    for _ in 0..50 {
        let uri = match &token {
            Some(t) => format!(
                "/cloudmap?kind=repositories&limit=1&page_token={}",
                urlencoding::encode(t)
            ),
            None => "/cloudmap?kind=repositories&limit=1".to_string(),
        };
        let app = router(make_state(cm.clone()));
        let (status, body) = get_json(app, &uri).await;
        assert_eq!(status, StatusCode::OK, "{body:?}");
        if let Some(repos) = body["result"]
            .get("repositories")
            .and_then(Value::as_object)
        {
            seen.extend(repos.keys().cloned());
        }
        match body.get("next_page_token").and_then(Value::as_str) {
            Some(t) => token = Some(t.to_string()),
            None => break,
        }
    }
    seen.sort();
    seen.dedup();
    assert_eq!(
        seen, expected,
        "the walk must reach every key, not stop at the duplicated one"
    );
}

/// Stand up a divergence on `key`: the database holds an in-flight edit
/// and the file on disk holds something else.
async fn stand_up_conflict(cm: &CloudMapState, tmp: &TestDir, key: &str) {
    cm.synced()
        .update_record(
            Some("cloudmap.yaml"),
            "/repositories",
            key,
            serde_json::json!({"name": "ours"}),
            None,
            false,
        )
        .await
        .expect("update");
    let path = tmp.path().join("cloudmap.yaml");
    let before = std::fs::read_to_string(&path).expect("read");
    let edited = before.replace("name: std", "name: theirs");
    assert_ne!(edited, before);
    std::fs::write(&path, edited).expect("write");
    let scan = cm
        .synced()
        .update_from_working_dir(unfurl_git_sync::ScanOptions::default())
        .await
        .expect("rescan");
    assert_eq!(scan.conflicts.len(), 1, "{scan:?}");
}

#[tokio::test]
async fn post_resolve_marker_settles_a_conflict() {
    let key = "git://unfurl.cloud/onecommons/std.git";

    // Without the marker the write lands and the conflict stands, so a
    // client that never read the file's side cannot discard it.
    let (cm, tmp) = open_cloudmap_state().await;
    stand_up_conflict(&cm, &tmp, key).await;
    let body = serde_json::json!({
        "repositories": { key: {"name": "decided"} }
    });
    let (status, _) = post_json(router(make_state(cm.clone())), body).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        cm.synced().list_conflicts(None).await.expect("list").len(),
        1,
        "the conflict survives a plain write"
    );

    // With it, the same write settles the record.
    let (cm, tmp) = open_cloudmap_state().await;
    stand_up_conflict(&cm, &tmp, key).await;
    let body = serde_json::json!({
        "repositories": {
            key: {"name": "decided", "unfurl.server.resolve": true}
        }
    });
    let (status, _) = post_json(router(make_state(cm.clone())), body).await;
    assert_eq!(status, StatusCode::OK);
    assert!(cm
        .synced()
        .list_conflicts(None)
        .await
        .expect("list")
        .is_empty());
    let rec = cm
        .synced()
        .get_record("cloudmap.yaml", "/repositories", key)
        .await
        .expect("get")
        .expect("present");
    assert_eq!(rec.json["name"], "decided");
    assert!(
        rec.json.get("unfurl.server.resolve").is_none(),
        "the marker is popped, not stored: {rec:?}"
    );
}

#[tokio::test]
async fn get_conflicts_reports_the_working_trees_side() {
    let key = "git://unfurl.cloud/onecommons/std.git";
    let (cm, tmp) = open_cloudmap_state().await;
    stand_up_conflict(&cm, &tmp, key).await;

    // Without the parameter the response has no `conflicts` key at
    // all, so a client can tell "didn't ask" from "none".
    let (status, body) = get_json(router(make_state(cm.clone())), "/cloudmap").await;
    assert_eq!(status, StatusCode::OK);
    assert!(body.get("conflicts").is_none(), "{body:?}");
    assert_eq!(
        body["result"]["repositories"][key]["name"], "ours",
        "an ordinary read still sees the database's version"
    );

    let (status, body) = get_json(
        router(make_state(cm.clone())),
        "/cloudmap?kind=repositories&conflicts=true",
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        body["result"]["repositories"][key]["name"], "ours",
        "`result` is unchanged by asking"
    );
    let groups = body["conflicts"].as_array().expect("array");
    assert_eq!(groups.len(), 1, "{groups:?}");
    assert_eq!(
        groups[0]["records"]["repositories"][key]["name"], "theirs",
        "and the working tree's version is what `conflicts` carries"
    );
    assert!(
        groups[0]["commit"].is_null(),
        "the file's version is an uncommitted edit, so no commit carries \
         it yet: {:?}",
        groups[0]["commit"]
    );

    // Commit it, and the group names the commit that now holds it --
    // the record itself stays in flight, so `result` is unchanged.
    let oid = cm
        .synced()
        .commit_repository("carry the hand edit", Default::default())
        .await
        .expect("commit")
        .commit
        .expect("the working tree differs from HEAD");
    let (_, body) = get_json(
        router(make_state(cm.clone())),
        "/cloudmap?kind=repositories&conflicts=true",
    )
    .await;
    let groups = body["conflicts"].as_array().expect("array");
    assert_eq!(groups.len(), 1, "{groups:?}");
    assert_eq!(groups[0]["commit"], serde_json::json!(oid));
    assert_eq!(groups[0]["records"]["repositories"][key]["name"], "theirs");
    assert_eq!(body["result"]["repositories"][key]["name"], "ours");

    // Settling it empties the array -- present, because the request
    // asked, but with nothing in it.
    cm.synced()
        .resolve_conflict(
            "cloudmap.yaml",
            "/repositories",
            key,
            unfurl_git_sync::Resolution::Ours,
            None,
        )
        .await
        .expect("resolve");
    let (_, body) = get_json(
        router(make_state(cm)),
        "/cloudmap?kind=repositories&conflicts=true",
    )
    .await;
    assert_eq!(
        body["conflicts"].as_array().expect("array").len(),
        0,
        "{body:?}"
    );
}

#[tokio::test]
async fn post_reports_conflicts_it_could_not_land() {
    let key = "git://unfurl.cloud/onecommons/std.git";
    let (cm, tmp) = open_cloudmap_state().await;
    stand_up_conflict(&cm, &tmp, key).await;

    // Writing the contested record: staged, but it will not reach the
    // file, and the response has to say so.
    let body = serde_json::json!({
        "repositories": { key: {"name": "second thoughts"} }
    });
    let (status, echo) = post_json(router(make_state(cm.clone())), body).await;
    assert_eq!(status, StatusCode::OK);
    let groups = echo["conflicts"].as_array().expect("conflicts reported");
    assert_eq!(groups.len(), 1, "{groups:?}");
    assert_eq!(groups[0]["records"]["repositories"][key]["name"], "theirs");

    // A write to an uncontested record says nothing, so the key's
    // presence is the signal.
    let other = "git://unfurl.cloud/onecommons/unfurl-types.git";
    let body = serde_json::json!({
        "repositories": { other: {"name": "quiet"} }
    });
    let (status, echo) = post_json(router(make_state(cm.clone())), body).await;
    assert_eq!(status, StatusCode::OK);
    assert!(
        echo.get("conflicts").is_none(),
        "scoped to what this request wrote: {echo:?}"
    );

    // And settling it clears the report.
    let body = serde_json::json!({
        "repositories": {
            key: {"name": "decided", "unfurl.server.resolve": true}
        }
    });
    let (_, echo) = post_json(router(make_state(cm)), body).await;
    assert!(echo.get("conflicts").is_none(), "{echo:?}");
}

/// `CloudMapState::open` with no `ScanOptions` serves the index as it
/// stands, and the next scan catches up.
///
/// A file-backed database, because the point is that the index outlives
/// the process that built it — with `sqlite::memory:` there would be
/// nothing for a skipped scan to serve.
#[tokio::test]
async fn skipping_the_scan_serves_the_index_as_it_stands() {
    const KEY: &str = "git://unfurl.cloud/feb20a/dashboard.git";

    let tmp = tempfile::tempdir().expect("tempdir");
    let fixture =
        std::fs::read(Path::new(env!("CARGO_MANIFEST_DIR")).join(FIXTURE)).expect("fixture exists");
    unfurl_git_sync::git::init_with_files(
        tmp.path(),
        &[("cloudmap.yaml".to_string(), fixture.clone())],
        "initial",
    )
    .expect("init repo");

    let db = TestDb::new(true).await;
    let db_url = db.url.clone();
    let repo = tmp.path().to_str().expect("utf-8 path");
    let name_of = |cm: &CloudMapState| {
        let cm = cm.synced().clone();
        async move {
            cm.get_record("cloudmap.yaml", "/repositories", KEY)
                .await
                .expect("get")
                .map(|r| r.json["name"].as_str().unwrap_or_default().to_string())
        }
    };

    // A scan populates it.
    let (cm, outcome) = CloudMapState::open(repo, &db_url, Some(Default::default()))
        .await
        .expect("open and scan");
    assert!(outcome.is_some(), "a scan must report what it found");
    assert_eq!(name_of(&cm).await.as_deref(), Some("dashboard"));
    drop(cm);

    // The file now says something else.
    let edited = String::from_utf8(fixture)
        .expect("utf-8 fixture")
        .replace("\n    name: dashboard\n", "\n    name: renamed-on-disk\n");
    std::fs::write(tmp.path().join("cloudmap.yaml"), &edited).expect("write");

    // Skipped: the index still holds what the first scan put there, and
    // there is no outcome to report or threshold on.
    let (cm, outcome) = CloudMapState::open(repo, &db_url, None)
        .await
        .expect("open without scanning");
    assert!(outcome.is_none(), "no scan, nothing to report");
    assert_eq!(
        name_of(&cm).await.as_deref(),
        Some("dashboard"),
        "a skipped scan must not take in the file's change"
    );
    drop(cm);

    // Scanned: it catches up, which is what makes the case above a skip
    // rather than the edit simply not being visible.
    let (cm, _) = CloudMapState::open(repo, &db_url, Some(Default::default()))
        .await
        .expect("open and scan");
    assert_eq!(name_of(&cm).await.as_deref(), Some("renamed-on-disk"));
}

/// Serving checkouts with none configured, as clone mode does: a write goes
/// to the checkout of its project, on `main` when it names no branch. One
/// for a project or branch with no checkout is proxied, one naming no
/// project is refused, and a read naming neither project nor branch, with
/// no checkout to default to, is proxied.
#[tokio::test]
async fn writes_go_to_the_checkout_of_their_project() {
    let (_, checkouts, _db) = two_worktrees().await;
    let each = checkouts
        .iter()
        .map(|(s, _)| CloudMapState::from_synced(s.clone()))
        .collect();
    let cm = CloudMapState::serving(each, None)
        .await
        .expect("serving")
        .expect("checkouts");
    let key = "git://unfurl.cloud/onecommons/written.git";
    let write = |name: &str, branch: Option<&str>| {
        let mut body = serde_json::json!({"repositories": {key: {"name": name}}});
        if let Some(b) = branch {
            body["branch"] = b.into();
        }
        body
    };
    let app = || router(make_strict_state(cm.clone()));
    let name_in = |i: usize| {
        let synced = checkouts[i].0.clone();
        async move {
            synced
                .get_record("cloudmap.yaml", "/repositories", key)
                .await
                .expect("get")
                .map(|r| r.json["name"].clone())
        }
    };

    let (status, body) = post_json_as(app(), write("other", None), Some("onecommons/other")).await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(name_in(1).await, Some("other".into()));
    assert_eq!(name_in(0).await, None, "not the other checkout's");

    let (status, body) =
        post_json_as(app(), write("this", Some("main")), Some(REMOTE_PROJECT)).await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
    assert_eq!(name_in(0).await, Some("this".into()));

    for (body, project) in [
        (write("x", None), Some("onecommons/nowhere")),
        (write("x", Some("feature")), Some("onecommons/other")),
    ] {
        let (status, _) = post_json_as(app(), body, project).await;
        assert_eq!(status, StatusCode::BAD_GATEWAY, "{project:?}");
    }
    let (status, _) = post_json_as(app(), write("x", None), None).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let (status, _) = get_json(app(), "/cloudmap?kind=repositories").await;
    assert_eq!(status, StatusCode::BAD_GATEWAY);
}

/// Serving checkouts with none configured, a project in the database with
/// no checkout served, as a private one, isn't read or written here: it's
/// python's to authorize.
#[tokio::test]
async fn a_project_not_served_is_left_to_python() {
    let (_, checkouts, _db) = two_worktrees().await;
    let only = vec![CloudMapState::from_synced(checkouts[0].0.clone())];
    let cm = CloudMapState::serving(only, None)
        .await
        .expect("serving")
        .expect("checkouts");
    let app = || router(make_strict_state(cm.clone()));
    let (status, _) = get_json(
        app(),
        "/cloudmap?kind=repositories&auth_project=onecommons/other",
    )
    .await;
    assert_eq!(status, StatusCode::BAD_GATEWAY);
    let body = serde_json::json!({"repositories": {"git://unfurl.cloud/x.git": {"name": "x"}}});
    let (status, _) = post_json_as(app(), body, Some("onecommons/other")).await;
    assert_eq!(status, StatusCode::BAD_GATEWAY);
    let (status, _) = get_json(
        app(),
        &format!("/cloudmap?kind=repositories&auth_project={REMOTE_PROJECT}"),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "the project served still reads");
}

/// A project whose path ends a served checkout's is another project:
/// `sub/proj` isn't `org/sub/proj`, so its writes are python's, not that
/// checkout's.
#[tokio::test]
async fn a_write_never_goes_to_a_checkout_whose_path_ends_with_its_project() {
    let db = TestDb::new(true).await;
    let (nested, _tmp) = checkout("org/sub/proj", "main", &db).await;
    let cm = CloudMapState::serving(vec![CloudMapState::from_synced(nested.clone())], None)
        .await
        .expect("serving")
        .expect("checkouts");
    let app = || router(make_strict_state(cm.clone()));
    let key = "git://unfurl.cloud/onecommons/written.git";
    let write = || serde_json::json!({"repositories": {key: {"name": "written"}}});
    for project in ["sub/proj", "proj"] {
        let (status, _) = post_json_as(app(), write(), Some(project)).await;
        assert_eq!(status, StatusCode::BAD_GATEWAY, "{project}");
        let written = nested
            .get_record("cloudmap.yaml", "/repositories", key)
            .await
            .expect("get");
        assert!(written.is_none(), "{project} wrote to org/sub/proj");
    }
    let (status, body) = post_json_as(app(), write(), Some("org/sub/proj")).await;
    assert_eq!(status, StatusCode::OK, "{body:?}");
}

/// A write that commits waits for its checkout's git lock, held as python
/// holds it while it pulls or writes in the clone, and commits once it's
/// released; it lets the lock go after. Needs `UNFURL_TEST_REDIS_URL`.
#[tokio::test]
async fn a_commit_waits_for_its_checkouts_git_lock() {
    use std::sync::atomic::{AtomicBool, Ordering};
    use unfurl_server::gitlock::GitLocks;
    let Some(url) = std::env::var("UNFURL_TEST_REDIS_URL")
        .ok()
        .filter(|u| !u.is_empty())
    else {
        eprintln!("skip: UNFURL_TEST_REDIS_URL not set");
        return;
    };
    let mut conn = redis::Client::open(url.as_str())
        .expect("redis url")
        .get_multiplexed_async_connection()
        .await
        .expect("connect");
    let prefix = format!("test-commit-lock-{}:", std::process::id());
    let (cm, _synced, tmp) = open_two_file_state().await;
    let cm = cm.with_locks(Some(GitLocks::new(conn.clone(), &prefix)));
    let before = head_oid(tmp.path());
    let key = format!(
        "{prefix}_git_lock::{}",
        tmp.path().canonicalize().expect("real").display()
    );
    let _: () = redis::cmd("SET")
        .arg(&key)
        .arg(1)
        .arg("PX")
        .arg(10_000)
        .query_async(&mut conn)
        .await
        .expect("set");
    let released = Arc::new(AtomicBool::new(false));
    let (flag, mut holder, held) = (released.clone(), conn.clone(), key.clone());
    tokio::spawn(async move {
        tokio::time::sleep(std::time::Duration::from_millis(500)).await;
        flag.store(true, Ordering::SeqCst);
        let _: () = redis::AsyncCommands::del(&mut holder, &held)
            .await
            .expect("del");
    });

    let (status, response) = post_json(
        router(make_state(cm)),
        serde_json::json!({
            "commit": true,
            "repositories": { "git://unfurl.cloud/onecommons/std.git": { "name": "after the lock" } },
        }),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{response:?}");
    assert!(
        released.load(Ordering::SeqCst),
        "committed while the lock was held"
    );
    assert_ne!(head_oid(tmp.path()), before);
    let left: bool = redis::AsyncCommands::exists(&mut conn, &key)
        .await
        .expect("exists");
    assert!(!left, "the lock is let go");
}

/// A write that commits, refused for a git lock held past its wait, gets
/// 503 and applies nothing. Needs `UNFURL_TEST_REDIS_URL`.
#[tokio::test]
async fn a_commit_refused_for_its_git_lock_applies_nothing() {
    use unfurl_server::gitlock::GitLocks;
    let Some(url) = std::env::var("UNFURL_TEST_REDIS_URL")
        .ok()
        .filter(|u| !u.is_empty())
    else {
        eprintln!("skip: UNFURL_TEST_REDIS_URL not set");
        return;
    };
    let mut conn = redis::Client::open(url.as_str())
        .expect("redis url")
        .get_multiplexed_async_connection()
        .await
        .expect("connect");
    let prefix = format!("test-busy-lock-{}:", std::process::id());
    let (cm, synced, tmp) = open_two_file_state().await;
    let cm = cm
        .with_locks(Some(GitLocks::new(conn.clone(), &prefix)))
        .with_commit_wait(std::time::Duration::from_millis(300));
    let before = head_oid(tmp.path());
    let key = format!(
        "{prefix}_git_lock::{}",
        tmp.path().canonicalize().expect("real").display()
    );
    let _: () = redis::cmd("SET")
        .arg(&key)
        .arg(1)
        .arg("PX")
        .arg(10_000)
        .query_async(&mut conn)
        .await
        .expect("set");

    let record = "git://unfurl.cloud/onecommons/refused.git";
    let (status, response) = post_json(
        router(make_state(cm)),
        serde_json::json!({
            "commit": true,
            "repositories": { record: { "name": "refused" } },
        }),
    )
    .await;
    let _: () = redis::AsyncCommands::del(&mut conn, &key)
        .await
        .expect("del");
    assert_eq!(status, StatusCode::SERVICE_UNAVAILABLE, "{response:?}");
    assert_eq!(head_oid(tmp.path()), before);
    let got = synced
        .get_record("cloudmap.yaml", "/repositories", record)
        .await
        .expect("get");
    assert!(got.is_none(), "applied: {got:?}");
}

/// Serving checkouts with none configured, a write and a read naming no
/// branch go to their project's recorded default branch, not `main`.
#[tokio::test]
async fn a_request_naming_no_branch_goes_to_the_default_branch() {
    let db = TestDb::new(true).await;
    let main = checkout(REMOTE_PROJECT, "main", &db).await;
    let dev = checkout(REMOTE_PROJECT, "dev", &db).await;
    let origin = main.0.get_worktree().await.expect("worktree").origin;
    unfurl_git_sync::Db::connect(&unfurl_server::cloudmap::db_config(&db.url, None).expect("db"))
        .await
        .expect("connect")
        .set_default_branch(&origin, Some("dev"))
        .await
        .expect("set");
    let each = [&main, &dev]
        .iter()
        .map(|(c, _)| CloudMapState::from_synced(c.clone()))
        .collect();
    let cm = CloudMapState::serving(each, None)
        .await
        .expect("serving")
        .expect("checkouts");
    let app = || router(make_strict_state(cm.clone()));

    let key = "git://unfurl.cloud/onecommons/to-the-default.git";
    let body = serde_json::json!({"repositories": {key: {"name": "on dev"}}});
    let (status, response) = post_json_as(app(), body, Some(REMOTE_PROJECT)).await;
    assert_eq!(status, StatusCode::OK, "{response:?}");
    for (handle, expected) in [(&dev.0, true), (&main.0, false)] {
        let got = handle
            .get_record("cloudmap.yaml", "/repositories", key)
            .await
            .expect("get");
        assert_eq!(got.is_some(), expected, "{:?}", handle.get_worktree().await);
    }

    let (status, read) = get_json(
        app(),
        &format!("/cloudmap?kind=repositories&auth_project={REMOTE_PROJECT}"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert!(read.to_string().contains("on dev"), "read main: {read}");
}

/// Serving checkouts with none configured, a read naming no project reads
/// the default cloudmaps' worktrees, alone, with no `commit` or `version`, and answers
/// a `since_version`, which names one worktree's, with `RESET`, so the
/// client reads again whole; with none it's python's.
#[tokio::test]
async fn a_read_naming_no_project_reads_the_default_cloudmaps() {
    let (_, checkouts, _db) = two_worktrees().await;
    for (handle, key) in [
        (&checkouts[0].0, "a-default-one"),
        (&checkouts[1].0, "not-a-default-one"),
    ] {
        handle
            .upsert_record(
                Some("cloudmap.yaml"),
                "/repositories",
                key,
                serde_json::json!({ "name": key }),
                None,
                false,
            )
            .await
            .expect("write");
    }
    let each = || {
        checkouts
            .iter()
            .map(|(c, _)| CloudMapState::from_synced(c.clone()))
            .collect()
    };
    let without = CloudMapState::serving(each(), None)
        .await
        .expect("serving")
        .expect("checkouts");
    let (status, _) = get_json(
        router(make_strict_state(without)),
        "/cloudmap?kind=repositories",
    )
    .await;
    assert_eq!(
        status,
        StatusCode::BAD_GATEWAY,
        "no default cloudmaps: python's"
    );

    let cm = CloudMapState::serving(each(), None)
        .await
        .expect("serving")
        .expect("checkouts")
        .with_default_cloudmaps(vec![checkouts[0].0.worktree_id()]);
    let app = || router(make_strict_state(cm.clone()));
    let (status, body) = get_json(app(), "/cloudmap?kind=repositories").await;
    assert_eq!(status, StatusCode::OK, "{body}");
    let text = body.to_string();
    assert!(text.contains("a-default-one"), "{text}");
    assert!(!text.contains("not-a-default-one"), "{text}");
    assert!(
        body.get("version").is_none() && body.get("commit").is_none(),
        "{body}"
    );

    let (status, body) = get_json(app(), "/cloudmap?kind=repositories&since_version=1").await;
    assert_eq!(status, StatusCode::CONFLICT, "read again whole: {body}");
    assert_eq!(body["code"], "RESET", "{body}");
    let (status, body) = get_json(app(), "/cloudmap/facets?kind=repositories&group_by=name").await;
    assert_eq!(status, StatusCode::OK, "{body}");
}

/// Both of `two_worktrees`' checkouts as the default cloudmaps, read
/// together: each holds the fixture's records.
async fn two_default_cloudmaps() -> (CloudMapState, Vec<(SyncedRepo, TempDir)>, TestDb) {
    let (_, checkouts, db) = two_worktrees().await;
    let each = checkouts
        .iter()
        .map(|(c, _)| CloudMapState::from_synced(c.clone()))
        .collect();
    let ids = checkouts.iter().map(|(c, _)| c.worktree_id()).collect();
    let cm = CloudMapState::serving(each, None)
        .await
        .expect("serving")
        .expect("checkouts")
        .with_default_cloudmaps(ids);
    (cm, checkouts, db)
}

/// Two repositories holding the same keys: each once in `result`, marked
/// with whose copy it is, and a copies group per repository.
#[tokio::test]
async fn default_cloudmaps_holding_one_key_report_both() {
    let (cm, _checkouts, _db) = two_default_cloudmaps().await;
    let (status, body) =
        get_json(router(make_strict_state(cm)), "/cloudmap?kind=repositories").await;
    assert_eq!(status, StatusCode::OK, "{body}");
    let result = body["result"]["repositories"].as_object().expect("result");
    assert!(!result.is_empty(), "{body}");
    for (key, record) in result {
        assert!(
            record["unfurl.server.origin"].is_string(),
            "{key}: {record}"
        );
        assert_eq!(record["unfurl.server.file"], "cloudmap.yaml", "{key}");
    }
    let groups = body["conflicts"].as_array().expect("conflicts");
    let origins: std::collections::BTreeSet<&str> =
        groups.iter().filter_map(|g| g["origin"].as_str()).collect();
    assert_eq!(origins.len(), 2, "{body}");
    for g in groups {
        assert_eq!(g["kind"], "copies", "{g}");
        let keys: std::collections::BTreeSet<&String> = g["records"]["repositories"]
            .as_object()
            .expect("records")
            .keys()
            .collect();
        assert_eq!(keys, result.keys().collect(), "every key's copy, from each");
    }
}

/// Paging across them reaches each key once, a page holding all of a
/// key's copies.
#[tokio::test]
async fn paging_default_cloudmaps_shows_each_key_once() {
    let (cm, _checkouts, _db) = two_default_cloudmaps().await;
    let app = || router(make_strict_state(cm.clone()));
    let (_, whole) = get_json(app(), "/cloudmap?kind=repositories").await;
    let all: std::collections::BTreeSet<String> = whole["result"]["repositories"]
        .as_object()
        .expect("result")
        .keys()
        .cloned()
        .collect();
    let mut seen: Vec<String> = Vec::new();
    let mut token: Option<String> = None;
    for _ in 0..50 {
        let uri = match &token {
            Some(t) => format!("/cloudmap?kind=repositories&limit=1&page_token={t}"),
            None => "/cloudmap?kind=repositories&limit=1".to_string(),
        };
        let (status, page) = get_json(app(), &uri).await;
        assert_eq!(status, StatusCode::OK, "{page}");
        let keys: Vec<String> = page["result"]["repositories"]
            .as_object()
            .map(|m| m.keys().cloned().collect())
            .unwrap_or_default();
        for g in page["conflicts"].as_array().into_iter().flatten() {
            for k in g["records"]["repositories"]
                .as_object()
                .expect("records")
                .keys()
            {
                assert!(keys.contains(k), "a copy of another page's key: {page}");
            }
        }
        seen.extend(keys);
        match page["next_page_token"].as_str() {
            Some(t) => token = Some(urlencoding::encode(t).into_owned()),
            None => break,
        }
    }
    let unique: std::collections::BTreeSet<String> = seen.iter().cloned().collect();
    assert_eq!(unique.len(), seen.len(), "a key on two pages: {seen:?}");
    assert_eq!(unique, all);
}

/// Facets across them count a key once, as `result` shows it.
#[tokio::test]
async fn facets_across_default_cloudmaps_count_each_key_once() {
    let (cm, _checkouts, _db) = two_default_cloudmaps().await;
    let app = || router(make_strict_state(cm.clone()));
    let (_, whole) = get_json(app(), "/cloudmap?kind=repositories").await;
    let keys = whole["result"]["repositories"]
        .as_object()
        .expect("result")
        .len();
    let (status, body) = get_json(app(), "/cloudmap/facets?kind=repositories&group_by=name").await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["total"].as_u64(), Some(keys as u64), "{body}");
    // a record has one name, which a key's copies share
    let grouped: u64 = body["groups"]
        .as_object()
        .expect("groups")
        .values()
        .map(|g| g["count"].as_u64().expect("count"))
        .sum();
    assert_eq!(grouped, keys as u64, "{body}");
}

/// A record written back with the source a read marked it with isn't
/// saved with it.
#[tokio::test]
async fn a_records_source_isnt_saved() {
    let (cm, _synced, tmp) = open_two_file_state().await;
    let app = router(make_state(cm));
    let body = serde_json::json!({
        "commit": true,
        "cloudmap_path": "cloudmap.yaml",
        "repositories": { "git://example.com/echoed.git": {
            "name": "echoed",
            "unfurl.server.origin": "o",
            "unfurl.server.branch": "b",
            "unfurl.server.file": "f",
        } },
    });
    let (status, response) = post_json(app, body).await;
    assert_eq!(status, StatusCode::OK, "{response}");
    let on_disk = std::fs::read_to_string(tmp.path().join("cloudmap.yaml")).expect("read");
    assert!(on_disk.contains("echoed"), "{on_disk}");
    assert!(!on_disk.contains("unfurl.server."), "{on_disk}");
}

/// Main and a branch of it, one family in one database, served together
/// as the default cloudmaps.
async fn main_and_a_branch() -> (CloudMapState, Vec<(SyncedRepo, TempDir)>, TestDb) {
    let db = TestDb::new(true).await;
    let (main, tmp) = checkout(REMOTE_PROJECT, "main", &db).await;
    let dir = tempfile::tempdir().expect("tempdir");
    let path = dir.path().join("feature");
    let out = std::process::Command::new("git")
        .args(["worktree", "add", "-q", "-b", "feature"])
        .arg(&path)
        .current_dir(tmp.path())
        .output()
        .expect("git");
    assert!(out.status.success(), "{out:?}");
    let branch = SyncedRepo::open(&path, db.config(), FormatRegistry::with_builtins())
        .await
        .expect("open the branch");
    branch
        .update_from_working_dir(unfurl_git_sync::ScanOptions::default())
        .await
        .expect("update");
    let checkouts = vec![(main, tmp), (branch, dir)];
    let each = checkouts
        .iter()
        .map(|(c, _)| CloudMapState::from_synced(c.clone()))
        .collect();
    let ids = checkouts.iter().map(|(c, _)| c.worktree_id()).collect();
    let cm = CloudMapState::serving(each, None)
        .await
        .expect("serving")
        .expect("checkouts")
        .with_default_cloudmaps(ids);
    (cm, checkouts, db)
}

/// A record main deleted and the branch left alone is absent from a read
/// of both, as it is from a read of main: not the branch's stale copy,
/// and not a deletion marker.
#[tokio::test]
async fn a_deletion_on_main_is_absent_across_a_branch() {
    let (cm, checkouts, _db) = main_and_a_branch().await;
    let key = "git://unfurl.cloud/feb20a/dashboard.git";
    checkouts[0]
        .0
        .delete_record(Some("cloudmap.yaml"), "/repositories", key, None, false)
        .await
        .expect("delete");
    let app = || router(make_strict_state(cm.clone()));
    let (status, body) = get_json(app(), "/cloudmap?kind=repositories").await;
    assert_eq!(status, StatusCode::OK, "{body}");
    let result = body["result"]["repositories"].as_object().expect("result");
    assert!(!result.is_empty(), "{body}");
    assert!(!result.contains_key(key), "{body}");
    assert!(body.get("conflicts").is_none(), "{body}");
    let (status, body) = get_json(
        app(),
        &format!(
            "/cloudmap?kind=repositories&key={}",
            urlencoding::encode(key)
        ),
    )
    .await;
    assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
}

// ---------------------------------------------------------------------------
// GET /cloudmap/graph
// ---------------------------------------------------------------------------

/// The python tests' cloudmap of how the graph resolves references.
const GRAPH_CASES: &str = "../../tests/fixtures/graph_cases_cloudmap.yaml";
const DASHBOARD_ENSEMBLE: &str = "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml";
const CASES_TEMPLATE: &str = "git://example.com/org/app.git#:ensemble-template.yaml";

/// `GET /cloudmap/graph{query}` on the cloudmap at `fixture`, through the
/// production router: without the route, the request falls through to a
/// python server these tests don't run.
async fn get_graph(fixture: &str, query: &str) -> (StatusCode, Value) {
    let (cm, _tmp) = open_cloudmap_state_from(fixture).await;
    let app = unfurl_server::build_router(make_state(cm), None);
    get_json(app, &format!("/cloudmap/graph{query}")).await
}

fn graph_query(url: &str, rest: &str) -> String {
    format!("?url={}{rest}", urlencoding::encode(url))
}

/// The graph python's tests write to `tests/fixtures/{name}`.
fn python_graph(name: &str) -> Value {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/fixtures")
        .join(name);
    serde_json::from_slice(&std::fs::read(path).expect("fixture")).expect("json")
}

/// `value` with its object keys and every list sorted, as `_canonical` in
/// `tests/server_utils.py` compares graphs: a list follows the order the
/// database stores a record's fields in.
fn canonical(value: Value) -> Value {
    match value {
        Value::Object(map) => {
            let sorted: BTreeMap<String, Value> =
                map.into_iter().map(|(k, v)| (k, canonical(v))).collect();
            Value::Object(sorted.into_iter().collect())
        }
        Value::Array(items) => {
            let mut items: Vec<Value> = items.into_iter().map(canonical).collect();
            items.sort_by_key(|item| item.to_string());
            Value::Array(items)
        }
        other => other,
    }
}

/// A graph's nodes, as `(section, key)`, sorted.
fn graph_nodes(body: &Value) -> Vec<(String, String)> {
    let mut nodes: Vec<(String, String)> = body["sections"]
        .as_object()
        .into_iter()
        .flatten()
        .flat_map(|(section, nodes)| {
            nodes
                .as_object()
                .into_iter()
                .flatten()
                .map(move |(key, _)| (section.clone(), key.clone()))
        })
        .collect();
    nodes.sort();
    nodes
}

/// The references in a node's `rels`: entries with a `url`.
fn node_references<'a>(body: &'a Value, section: &str, key: &str) -> Vec<&'a Value> {
    body["sections"][section][key]["rels"]
        .as_object()
        .into_iter()
        .flatten()
        .flat_map(|(_, entries)| entries.as_array().into_iter().flatten())
        .filter(|entry| entry.get("url").is_some())
        .collect()
}

#[tokio::test]
async fn the_graph_is_pythons() {
    for (fixture, url, expected) in [
        (PYTHON_FIXTURE, None, "cloudmap_graph.json"),
        (
            PYTHON_FIXTURE,
            Some(ODOO_TEMPLATE),
            "cloudmap_graph_artifact.json",
        ),
        (
            PYTHON_FIXTURE,
            Some(DASHBOARD_ENSEMBLE),
            "cloudmap_graph_dual.json",
        ),
        (GRAPH_CASES, None, "cloudmap_graph_cases.json"),
        (
            GRAPH_CASES,
            Some(CASES_TEMPLATE),
            "cloudmap_graph_cases_template.json",
        ),
    ] {
        let query = url.map(|url| graph_query(url, "")).unwrap_or_default();
        let (status, body) = get_graph(fixture, &query).await;
        assert_eq!(status, StatusCode::OK, "{expected}: {body}");
        assert_eq!(
            canonical(body),
            canonical(python_graph(expected)),
            "{expected}"
        );
    }
}

#[tokio::test]
async fn depth_bounds_a_walk() {
    // the roots alone, none of their references looked up
    let (status, body) = get_graph(GRAPH_CASES, &graph_query(CASES_TEMPLATE, "&depth=0")).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(
        graph_nodes(&body),
        [("Artifacts".to_string(), CASES_TEMPLATE.to_string())]
    );
    let references = node_references(&body, "Artifacts", CASES_TEMPLATE);
    assert!(!references.is_empty());
    for reference in references {
        assert!(
            reference.get("kind").is_none() && reference.get("missing").is_none(),
            "{reference}"
        );
    }
    assert!(body.get("truncated").is_none(), "{body}");

    // one hop reaches every node of this walk; the root's references are
    // resolved, but not those of the records one hop out
    let whole = python_graph("cloudmap_graph_cases_template.json");
    let (_, body) = get_graph(GRAPH_CASES, &graph_query(CASES_TEMPLATE, "&depth=1")).await;
    assert_eq!(graph_nodes(&body), graph_nodes(&whole));
    assert_eq!(
        canonical(body["sections"]["Artifacts"][CASES_TEMPLATE].clone()),
        canonical(whole["sections"]["Artifacts"][CASES_TEMPLATE].clone())
    );
    let app = "App@example.com/org/app";
    let source = node_references(&body, "Types", app);
    assert_eq!(source.len(), 1, "{body}");
    assert!(source[0].get("kind").is_none(), "{body}");
    assert!(body.get("truncated").is_none(), "{body}");
}

#[tokio::test]
async fn limit_cuts_a_level_at_a_url() {
    // the root's references in byte order: JSON pointers to lib's package
    // and to the app repository, then App's name, which would pass the
    // limit of 2
    let (status, body) = get_graph(GRAPH_CASES, &graph_query(CASES_TEMPLATE, "&limit=2")).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["truncated"], Value::Bool(true), "{body}");
    assert_kinds_have_nodes(&body);
    let node = |section: &str, key: &str| (section.to_string(), key.to_string());
    assert_eq!(
        graph_nodes(&body),
        [
            node("Artifacts", CASES_TEMPLATE),
            node("Artifacts", "git://example.com/org/lib.git#:pkg.yaml"),
            node("Repositories", "git://example.com/org/app.git"),
        ]
    );
    let mut kinds: Vec<(String, String)> = node_references(&body, "Artifacts", CASES_TEMPLATE)
        .into_iter()
        .filter_map(|r| {
            Some((
                r["url"].as_str()?.to_string(),
                r["kind"].as_str()?.to_string(),
            ))
        })
        .collect();
    kinds.sort();
    assert_eq!(
        kinds,
        [
            node("git://example.com/org/app.git", "Repository"),
            node("git://example.com/org/lib.git#:pkg.yaml", "Artifact"),
        ]
    );
}

#[tokio::test]
async fn a_graph_refuses_a_bad_bound_or_url() {
    for bound in ["&depth=-1", "&limit=0", "&limit=10001"] {
        let (status, body) = get_graph(GRAPH_CASES, &graph_query(CASES_TEMPLATE, bound)).await;
        assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY, "{bound}: {body}");
    }
    let (status, body) = get_graph(GRAPH_CASES, &graph_query("nonexistent://url", "")).await;
    assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
    assert_eq!(body["code"], "NOT_FOUND", "{body}");
    assert_eq!(
        body["message"], "Record not found: nonexistent://url",
        "{body}"
    );
}

#[tokio::test]
async fn a_key_in_two_files_is_the_copy_cloudmap_shows() {
    let repository = "git://example.com/org/lib.git";
    let file = |fork: &str| {
        format!(
            "apiVersion: unfurl/v1.0.0\nkind: CloudMap\nrepositories:\n  {repository}:\n    name: lib\n    fork_of: {fork}\n"
        )
        .into_bytes()
    };
    let (cm, _tmp) = open_cloudmap_state_with(&[
        ("a.yaml".to_string(), file("git://example.com/a/lib.git")),
        ("b.yaml".to_string(), file("git://example.com/b/lib.git")),
    ])
    .await;
    let app = unfurl_server::build_router(make_state(cm), None);
    let (_, shown) = get_json(
        app.clone(),
        &format!(
            "/cloudmap?kind=repositories&key={}",
            urlencoding::encode(repository)
        ),
    )
    .await;
    let fork = shown["result"]["repositories"][repository]["fork_of"].clone();
    let (status, graph) = get_json(app, "/cloudmap/graph").await;
    assert_eq!(status, StatusCode::OK, "{graph}");
    let forks = &graph["sections"]["Repositories"][repository]["rels"]["fork_of"];
    assert_eq!(
        forks,
        &serde_json::json!([{"url": fork, "missing": true}]),
        "{graph}"
    );
}

/// Every reference in `body` with a `kind` names a node of that kind (D7:
/// one the walk didn't look up has neither).
fn assert_kinds_have_nodes(body: &Value) {
    let sections = |kind: &str| match kind {
        "Repository" => "Repositories",
        "Artifact" => "Artifacts",
        "Component" => "Components",
        "Instantiation" => "Instantiations",
        "Service" => "Services",
        "Type" => "Types",
        _ => "",
    };
    for (section, nodes) in body["sections"].as_object().into_iter().flatten() {
        for key in nodes.as_object().into_iter().flatten().map(|(key, _)| key) {
            for reference in node_references(body, section, key) {
                if let Some(kind) = reference["kind"].as_str() {
                    let url = reference["url"].as_str().unwrap_or_default();
                    assert!(
                        body["sections"][sections(kind)].get(url).is_some(),
                        "{section} {key}: {reference} has no node"
                    );
                }
            }
        }
    }
}

#[tokio::test]
async fn a_reference_cut_off_has_no_kind() {
    // two references to one missing url from one record: the first resolves
    // to nothing; the second, an artifact type's, would invent an artifact
    // past the limit, which the service before them used up
    let root = "git://example.com/org/app.git#:a.yaml";
    let missing = "https://x.example/missing";
    let cloudmap = format!(
        "apiVersion: unfurl/v1.0.0\nkind: CloudMap\nartifacts:\n  {root}:\n    references:\n      https://a.example/:\n      {missing}:\n    dependencies:\n      {missing}:\n        cloudmap.artifacts.File:\nservices:\n  https://a.example/: {{}}\n"
    );
    let (cm, _tmp) =
        open_cloudmap_state_with(&[("cloudmap.yaml".to_string(), cloudmap.into_bytes())]).await;
    let app = unfurl_server::build_router(make_state(cm), None);
    let (status, body) = get_json(
        app,
        &format!("/cloudmap/graph{}", graph_query(root, "&limit=1")),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["truncated"], Value::Bool(true), "{body}");
    assert_kinds_have_nodes(&body);
    let cut = &body["sections"]["Artifacts"][root]["rels"]["dependencies"][0];
    assert_eq!(
        cut,
        &serde_json::json!({"url": missing, "type_refs": [{"type": "cloudmap.artifacts.File"}]}),
        "{body}"
    );
}
