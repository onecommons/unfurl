// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! [`unfurl_git_sync::db::provision`], against the Postgres server
//! `UNFURL_TEST_PG_URL` names as a superuser; skipped without it.
#![cfg(feature = "postgres")]

use sqlx::postgres::{PgConnectOptions, PgConnection};
use sqlx::{Connection, Executor};
use std::str::FromStr;
use std::sync::atomic::{AtomicU64, Ordering};
use unfurl_git_sync::db::{provision, Admin, DatabaseState, Outcome, RoleChange};
use unfurl_git_sync::{Db, DbConfig, Pool};

struct Pg {
    base: url::Url,
    admin_user: String,
    admin_password: String,
}

fn pg() -> Option<Pg> {
    let Some(base) = std::env::var("UNFURL_TEST_PG_URL")
        .ok()
        .filter(|url| !url.is_empty())
    else {
        eprintln!("skip: UNFURL_TEST_PG_URL not set");
        return None;
    };
    let base = url::Url::parse(&base).expect("UNFURL_TEST_PG_URL");
    // a URL without a host, such as a Unix socket's with its directory in
    // `?host=`, can't take another role's name
    if base.clone().set_username("probe").is_err() {
        eprintln!(
            "skip: UNFURL_TEST_PG_URL has no host to log in to as another role \
             (a socket URL?); use one with a host, such as postgres://user:pw@127.0.0.1/db"
        );
        return None;
    }
    Some(Pg {
        admin_user: base.username().to_string(),
        admin_password: base.password().unwrap_or_default().to_string(),
        base,
    })
}

fn unique(prefix: &str) -> String {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let n = NEXT.fetch_add(1, Ordering::Relaxed);
    format!("{prefix}_{}_{n}", std::process::id())
}

impl Pg {
    /// The URL of `database` as `role`, with `password` if given.
    fn url(&self, role: &str, database: &str, password: Option<&str>) -> String {
        let mut url = self.base.clone();
        url.set_username(role).unwrap();
        url.set_password(password).unwrap();
        url.set_path(database);
        url.into()
    }

    async fn run(&self, role: &str, database: &str, password: &str) -> Outcome {
        self.run_with(role, database, Some(password)).await
    }

    async fn run_with(&self, role: &str, database: &str, password: Option<&str>) -> Outcome {
        self.try_run(role, database, password)
            .await
            .expect("provision")
    }

    async fn try_run(
        &self,
        role: &str,
        database: &str,
        password: Option<&str>,
    ) -> unfurl_git_sync::Result<Outcome> {
        let admin = Admin {
            user: Some(&self.admin_user),
            password: Some(&self.admin_password),
            database: "postgres",
        };
        provision(&self.url(role, database, None), password, &admin).await
    }

    /// The role's stored password, `None` if it has none.
    async fn stored_password(&self, role: &str) -> Option<String> {
        let mut conn = self.admin("postgres").await;
        let password = sqlx::query_scalar("SELECT rolpassword FROM pg_authid WHERE rolname = $1")
            .bind(role)
            .fetch_one(&mut conn)
            .await
            .unwrap();
        conn.close().await.unwrap();
        password
    }

    async fn admin(&self, database: &str) -> PgConnection {
        let mut url = self.base.clone();
        url.set_path(database);
        PgConnection::connect(url.as_str()).await.expect("admin")
    }

    async fn can_log_in(&self, role: &str, database: &str, password: &str) -> bool {
        let opts = PgConnectOptions::from_str(&self.url(role, database, None))
            .unwrap()
            .password(password);
        PgConnection::connect_with(&opts).await.is_ok()
    }

    /// A guard that drops `databases`, then `roles`, when the test ends,
    /// passed or failed.
    fn cleanup(&self, roles: &[&str], databases: &[&str]) -> Cleanup {
        let names = |names: &[&str]| names.iter().map(|n| n.to_string()).collect();
        Cleanup {
            admin: self.base.clone(),
            roles: names(roles),
            databases: names(databases),
        }
    }
}

/// The roles and databases a test makes, dropped with the guard.
struct Cleanup {
    admin: url::Url,
    roles: Vec<String>,
    databases: Vec<String>,
}

impl Drop for Cleanup {
    /// Drops them on a thread of its own with its own runtime: `drop` can't
    /// await, and the test's runtime may be unwinding a panic.
    fn drop(&mut self) {
        let (mut admin, roles, databases) = (
            self.admin.clone(),
            std::mem::take(&mut self.roles),
            std::mem::take(&mut self.databases),
        );
        admin.set_path("postgres");
        let dropped = std::thread::spawn(move || {
            let runtime = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .map_err(|e| e.to_string())?;
            runtime.block_on(drop_all(admin, roles, databases))
        })
        .join()
        .unwrap_or_else(|_| Err("the cleanup thread panicked".into()));
        if let Err(e) = dropped {
            // a second panic while one unwinds would abort the test binary
            if std::thread::panicking() {
                eprintln!("cleanup failed: {e}");
            } else {
                panic!("cleanup failed: {e}");
            }
        }
    }
}

/// Drops `databases`, then `roles`, as the admin `admin` names.
async fn drop_all(
    admin: url::Url,
    roles: Vec<String>,
    databases: Vec<String>,
) -> Result<(), String> {
    let mut conn = PgConnection::connect(admin.as_str())
        .await
        .map_err(|e| e.to_string())?;
    let drops = databases
        .iter()
        .map(|d| ("DROP DATABASE IF EXISTS %I WITH (FORCE)", d))
        .chain(roles.iter().map(|r| ("DROP ROLE IF EXISTS %I", r)));
    for (template, name) in drops {
        let sql: String = sqlx::query_scalar("SELECT format($1, $2)")
            .bind(template)
            .bind(name)
            .fetch_one(&mut conn)
            .await
            .map_err(|e| e.to_string())?;
        conn.execute(sql.as_str())
            .await
            .map_err(|e| format!("{sql}: {e}"))?;
    }
    conn.close().await.map_err(|e| e.to_string())
}

#[tokio::test]
async fn a_first_run_creates_a_role_git_sync_can_migrate_as() {
    let Some(pg) = pg() else { return };
    let (role, database) = (unique("cdb_role"), unique("cdb_db"));
    let _cleanup = pg.cleanup(&[&role], &[&database]);
    let outcome = pg.run(&role, &database, "first-pw").await;
    assert_eq!(outcome.role_change, RoleChange::Created);
    assert_eq!(outcome.database_state, DatabaseState::Created);

    let url = pg.url(&role, &database, Some("first-pw"));
    match Db::connect(&DbConfig::Postgres {
        url,
        max_connections: None,
    })
    .await
    .expect("migrate")
    .pool()
    {
        Pool::Postgres(pool) => pool.close().await,
        Pool::Sqlite(_) => unreachable!(),
    }
    let mut conn = pg.admin(&database).await;
    let owners: Vec<String> =
        sqlx::query_scalar("SELECT tableowner::text FROM pg_tables WHERE schemaname = 'public'")
            .fetch_all(&mut conn)
            .await
            .unwrap();
    conn.close().await.unwrap();
    assert!(!owners.is_empty());
    assert!(owners.iter().all(|o| *o == role), "{owners:?}");
}

/// A new database is UTF-8, with collation `C` and the server's C-family
/// UTF-8 ctype, so `pg_trgm` takes trigrams from letters outside ASCII: a
/// search for CJK text narrows by the index and rechecks no row it rules
/// out.
#[tokio::test]
async fn a_new_database_is_utf8_with_c_collation() {
    let Some(pg) = pg() else { return };
    let (role, database) = (unique("utf_role"), unique("utf_db"));
    let _cleanup = pg.cleanup(&[&role], &[&database]);
    pg.run(&role, &database, "pw").await;
    let mut conn = pg.admin(&database).await;
    let (encoding, collate, ctype): (String, String, String) = sqlx::query_as(
        "SELECT pg_encoding_to_char(encoding)::text, datcollate::text, datctype::text \
         FROM pg_database WHERE datname = current_database()",
    )
    .fetch_one(&mut conn)
    .await
    .unwrap();
    assert_eq!((encoding.as_str(), collate.as_str()), ("UTF8", "C"));
    // the templates here may be en_US.utf8: the ctype is provision's choice
    let c_utf8: Option<String> = sqlx::query_scalar(
        "SELECT collctype::text FROM pg_collation WHERE collprovider = 'c' \
         AND collctype IN ('C.UTF-8', 'C.utf8') ORDER BY collctype = 'C.UTF-8' DESC LIMIT 1",
    )
    .fetch_optional(&mut conn)
    .await
    .unwrap();
    let c_utf8 = c_utf8.expect("a C.UTF-8 locale on the test server");
    assert_eq!(ctype, c_utf8);
    for sql in [
        "CREATE TABLE probe (x text)",
        "INSERT INTO probe SELECT md5(i::text) FROM generate_series(1, 200) i",
        "INSERT INTO probe VALUES ('日本語のテキスト')",
        "CREATE INDEX ON probe USING gin (x public.gin_trgm_ops)",
        "ANALYZE probe",
        "SET enable_seqscan = off",
    ] {
        conn.execute(sql).await.expect(sql);
    }
    let plan: Vec<String> = sqlx::query_scalar(
        "EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF, SUMMARY OFF) \
         SELECT x FROM probe WHERE x LIKE '%日本語%'",
    )
    .fetch_all(&mut conn)
    .await
    .unwrap();
    conn.close().await.unwrap();
    let plan = plan.join("\n");
    assert!(plan.contains("Bitmap Index Scan"), "{plan}");
    assert!(!plan.contains("Rows Removed by Index Recheck"), "{plan}");
}

#[tokio::test]
async fn a_second_run_keeps_the_database_and_rotates_the_password() {
    let Some(pg) = pg() else { return };
    let (role, database) = (unique("cdb_role"), unique("cdb_db"));
    let _cleanup = pg.cleanup(&[&role], &[&database]);
    pg.run(&role, &database, "old-pw").await;
    let outcome = pg.run(&role, &database, "new-pw").await;
    assert_eq!(outcome.role_change, RoleChange::PasswordSet);
    assert_eq!(outcome.database_state, DatabaseState::Existed);
    assert!(pg.can_log_in(&role, &database, "new-pw").await);
    assert!(!pg.can_log_in(&role, &database, "old-pw").await);
}

#[tokio::test]
async fn names_that_need_quoting_work() {
    let Some(pg) = pg() else { return };
    let role = unique("it's a \"role\"");
    let database = unique("the 'db' \"x\"");
    let _cleanup = pg.cleanup(&[&role], &[&database]);
    let outcome = pg.run(&role, &database, "pw 'quoted'").await;
    assert_eq!(outcome.role, role);
    assert_eq!(outcome.database, database);
    assert_eq!(outcome.database_state, DatabaseState::Created);
    pg.run(&role, &database, "pw2 'quoted'").await;
    assert!(pg.can_log_in(&role, &database, "pw2 'quoted'").await);
}

impl Pg {
    /// Creates `role`, with `password` as text for Postgres to make the
    /// verifier of.
    async fn create_role_as_postgres_does(&self, role: &str, password: &str) {
        let mut conn = self.admin("postgres").await;
        conn.execute("SET password_encryption = 'scram-sha-256'")
            .await
            .unwrap();
        let sql: String =
            sqlx::query_scalar("SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', $1, $2)")
                .bind(role)
                .bind(password)
                .fetch_one(&mut conn)
                .await
                .unwrap();
        conn.execute(sql.as_str()).await.unwrap();
        conn.close().await.unwrap();
    }
}

#[tokio::test]
async fn a_password_logs_in_as_with_a_verifier_postgres_made() {
    let Some(pg) = pg() else { return };
    let (theirs, ours, database) = (unique("cdb_pg"), unique("cdb_role"), unique("cdb_db"));
    let _cleanup = pg.cleanup(&[&theirs, &ours], &[&database]);
    let password = "pencil 'and' paper";
    pg.create_role_as_postgres_does(&theirs, password).await;
    pg.run(&ours, &database, password).await;
    assert!(pg.can_log_in(&theirs, &database, password).await);
    assert!(pg.can_log_in(&ours, &database, password).await);

    // sqlx sends a password without saslprep, which Postgres applies to one
    // it's given as text: only our verifier lets this one in
    let (theirs2, ours2, database2) = (unique("cdb_pg"), unique("cdb_role"), unique("cdb_db"));
    let _cleanup2 = pg.cleanup(&[&theirs2, &ours2], &[&database2]);
    let password = "\u{2168}\u{2168}";
    pg.create_role_as_postgres_does(&theirs2, password).await;
    pg.run(&ours2, &database2, password).await;
    assert!(!pg.can_log_in(&theirs2, &database2, password).await);
    assert!(pg.can_log_in(&ours2, &database2, password).await);
}

impl Pg {
    /// Creates `role` with `attributes` and, if given, `password` as text.
    async fn create_role_with(&self, role: &str, attributes: &str, password: Option<&str>) {
        let mut conn = self.admin("postgres").await;
        let template = format!("CREATE ROLE %I {attributes} PASSWORD %L");
        let sql: String = sqlx::query_scalar("SELECT format($1, $2, $3)")
            .bind(template)
            .bind(role)
            .bind(password)
            .fetch_one(&mut conn)
            .await
            .unwrap();
        conn.execute(sql.as_str()).await.unwrap();
        conn.close().await.unwrap();
    }
}

#[tokio::test]
async fn a_role_without_login_is_given_it() {
    let Some(pg) = pg() else { return };
    let (role, database) = (unique("cdb_role"), unique("cdb_db"));
    let _cleanup = pg.cleanup(&[&role], &[&database]);
    pg.create_role_with(&role, "NOLOGIN", None).await;
    let outcome = pg.run(&role, &database, "pw").await;
    assert_eq!(outcome.role_change, RoleChange::PasswordSet);
    assert!(pg.can_log_in(&role, &database, "pw").await);
}

#[tokio::test]
async fn a_privileged_role_keeps_its_password() {
    let Some(pg) = pg() else { return };
    for attribute in ["SUPERUSER", "CREATEROLE"] {
        let (role, database) = (unique("cdb_role"), unique("cdb_db"));
        let _cleanup = pg.cleanup(&[&role], &[&database]);
        pg.create_role_with(&role, &format!("LOGIN {attribute}"), Some("orig"))
            .await;
        let err = pg.try_run(&role, &database, Some("new")).await.unwrap_err();
        assert!(err.to_string().contains(attribute), "{err}");
        assert!(pg.can_log_in(&role, "postgres", "orig").await);
        assert!(!pg.can_log_in(&role, "postgres", "new").await);
    }
}

#[tokio::test]
async fn the_admin_can_connect_to_another_database() {
    let Some(pg) = pg() else { return };
    let (role, database) = (unique("cdb_role"), unique("cdb_db"));
    let _cleanup = pg.cleanup(&[&role], &[&database]);
    let admin = Admin {
        user: Some(&pg.admin_user),
        password: Some(&pg.admin_password),
        database: pg.base.path().trim_start_matches('/'),
    };
    let outcome = provision(&pg.url(&role, &database, None), Some("pw"), &admin)
        .await
        .expect("provision");
    assert_eq!(outcome.database_state, DatabaseState::Created);
}

#[tokio::test]
async fn a_database_owned_by_another_role_is_left_alone() {
    let Some(pg) = pg() else { return };
    let (role, database) = (unique("cdb_role"), unique("cdb_db"));
    let _cleanup = pg.cleanup(&[&role], &[&database]);
    let mut conn = pg.admin("postgres").await;
    conn.execute(format!("CREATE DATABASE \"{database}\"").as_str())
        .await
        .unwrap();
    let outcome = pg.run(&role, &database, "pw").await;
    assert_eq!(
        outcome.database_state,
        DatabaseState::OwnedBy(pg.admin_user.clone())
    );
    let owner: String = sqlx::query_scalar(
        "SELECT pg_get_userbyid(datdba)::text FROM pg_database WHERE datname = $1",
    )
    .bind(&database)
    .fetch_one(&mut conn)
    .await
    .unwrap();
    conn.close().await.unwrap();
    assert_eq!(owner, pg.admin_user);
    // installed by the admin: the role can't create an extension here
    let mut there = pg.admin(&database).await;
    let trgm: i64 =
        sqlx::query_scalar("SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm'")
            .fetch_one(&mut there)
            .await
            .unwrap();
    there.close().await.unwrap();
    assert_eq!(trgm, 1);
}

async fn refusal(url: &str, app_password: &str) -> String {
    let admin = Admin {
        user: Some("postgres"),
        password: Some("admin"),
        database: "postgres",
    };
    refusal_as(url, app_password, &admin).await
}

async fn refusal_as(url: &str, app_password: &str, admin: &Admin<'_>) -> String {
    match provision(url, Some(app_password), admin).await {
        Err(unfurl_git_sync::Error::Other(msg)) => msg,
        other => panic!("not refused: {other:?}"),
    }
}

#[tokio::test]
async fn bad_arguments_are_refused_before_connecting() {
    // nothing listens on port 1, so reaching the connect would be a Db error
    let msg = refusal("postgres://app:pw@127.0.0.1:1/appdb", "pw").await;
    assert!(msg.contains("must not contain a password"), "{msg}");
    let msg = refusal("postgres://app@127.0.0.1:1/appdb?password=pw", "pw").await;
    assert!(msg.contains("must not contain a password"), "{msg}");
    let msg = refusal("postgres://app@127.0.0.1:1/appdb", "pw\0").await;
    assert!(msg.contains("NUL"), "{msg}");
    let msg = refusal("postgres://postgres@127.0.0.1:1/appdb", "pw").await;
    assert!(msg.contains("admin role"), "{msg}");
    let msg = refusal("postgres://app@127.0.0.1:1", "pw").await;
    assert!(msg.contains("no database"), "{msg}");
}

#[tokio::test]
async fn the_default_admin_is_refused_as_the_role() {
    let default = PgConnectOptions::new_without_pgpass()
        .get_username()
        .to_string();
    let mut url = url::Url::parse("postgres://127.0.0.1:1/appdb").unwrap();
    url.set_username(&default).unwrap();
    for user in [None, Some("")] {
        let admin = Admin {
            user,
            password: None,
            database: "postgres",
        };
        let msg = refusal_as(url.as_str(), "pw", &admin).await;
        assert!(msg.contains("admin role, by default PGUSER"), "{msg}");
    }
}

#[tokio::test]
async fn without_a_password_a_new_role_gets_none() {
    let Some(pg) = pg() else { return };
    for password in [None, Some("")] {
        let (role, database) = (unique("cdb_role"), unique("cdb_db"));
        let _cleanup = pg.cleanup(&[&role], &[&database]);
        let outcome = pg.run_with(&role, &database, password).await;
        assert_eq!(outcome.role_change, RoleChange::CreatedWithoutPassword);
        assert_eq!(outcome.admin, pg.admin_user);
        assert_eq!(pg.stored_password(&role).await, None);
    }
}

#[tokio::test]
async fn without_a_password_an_existing_role_keeps_its_own() {
    let Some(pg) = pg() else { return };
    let (role, database) = (unique("cdb_role"), unique("cdb_db"));
    let _cleanup = pg.cleanup(&[&role], &[&database]);
    pg.run(&role, &database, "kept").await;
    let stored = pg.stored_password(&role).await;
    let outcome = pg.run_with(&role, &database, None).await;
    assert_eq!(outcome.role_change, RoleChange::PasswordUnchanged);
    assert_eq!(pg.stored_password(&role).await, stored);
    assert!(pg.can_log_in(&role, &database, "kept").await);
}

#[tokio::test]
async fn without_a_password_a_role_is_still_given_login_and_checked() {
    let Some(pg) = pg() else { return };
    let (role, database) = (unique("cdb_role"), unique("cdb_db"));
    let _cleanup = pg.cleanup(&[&role], &[&database]);
    pg.create_role_with(&role, "NOLOGIN", Some("pw")).await;
    pg.run_with(&role, &database, None).await;
    assert!(pg.can_log_in(&role, &database, "pw").await);

    let (role, database) = (unique("cdb_role"), unique("cdb_db"));
    let _cleanup = pg.cleanup(&[&role], &[&database]);
    pg.create_role_with(&role, "LOGIN CREATEDB", Some("pw"))
        .await;
    let err = pg.try_run(&role, &database, None).await.unwrap_err();
    assert!(err.to_string().contains("CREATEDB"), "{err}");
}
