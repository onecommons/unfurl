// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Creating a Postgres database and the role it's used as, the step
//! before [`super::Db::connect`] runs the migrations as that role.
//!
//! Every statement is built by Postgres, with `format()`'s `%I` and `%L`
//! over bind parameters, and run as a statement of its own. The role's
//! password is sent as a SCRAM-SHA-256 verifier, never as text.

use crate::error::{Error, Result};
use sqlx::postgres::{PgConnectOptions, PgConnection};
use sqlx::{Connection, Executor};
use std::str::FromStr;

/// What [`provision`] did to the role.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RoleChange {
    /// The role didn't exist and was created.
    Created,
    /// The role didn't exist and was created with no password.
    CreatedWithoutPassword,
    /// The role existed and its password was set.
    PasswordSet,
    /// The role existed, and with no password given, kept its own.
    PasswordUnchanged,
}

/// What [`provision`] found or did to the database.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DatabaseState {
    /// The database didn't exist and was created, owned by the role.
    Created,
    /// The database exists, owned by the role.
    Existed,
    /// The database exists, owned by this other role, and was left alone.
    OwnedBy(String),
}

/// The result of a successful [`provision`].
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct Outcome {
    /// The role connected as.
    pub admin: String,
    /// The role the app URL names.
    pub role: String,
    /// The database the app URL names.
    pub database: String,
    /// What was done to the role.
    pub role_change: RoleChange,
    /// What was found or done to the database.
    pub database_state: DatabaseState,
}

/// The role [`provision`] connects as, and the database it connects to.
#[derive(Debug, Clone, Copy)]
pub struct Admin<'a> {
    /// The admin role's name; libpq's default, `PGUSER` or the OS user, if
    /// `None`.
    pub user: Option<&'a str>,
    /// The admin role's password, if the server asks for one.
    pub password: Option<&'a str>,
    /// The database to connect to, usually `postgres`.
    pub database: &'a str,
}

/// The role and database an app URL names, and the options to connect as
/// the admin to the same server.
struct Target {
    admin_user: String,
    role: String,
    database: String,
    admin: PgConnectOptions,
}

fn refuse(msg: &str) -> Error {
    Error::Other(msg.to_string())
}

fn refuse_nul(value: &str, what: &str) -> Result<()> {
    match value.contains('\0') {
        true => Err(Error::Other(format!("{what} contains a NUL character"))),
        false => Ok(()),
    }
}

fn target(app_url: &str, admin: &Admin<'_>) -> Result<Target> {
    let url = url::Url::parse(app_url)
        .map_err(|e| Error::Other(format!("the database URL is not a URL: {e}")))?;
    if url.password().is_some() || url.query_pairs().any(|(key, _)| key == "password") {
        return Err(refuse("the database URL must not contain a password"));
    }
    if url.username().is_empty() {
        return Err(refuse("the database URL names no user"));
    }
    let app = PgConnectOptions::from_str(app_url)?;
    let role = app.get_username().to_string();
    let database = app
        .get_database()
        .ok_or_else(|| refuse("the database URL names no database"))?
        .to_string();
    let given_user = admin.user.filter(|user| !user.is_empty());
    let admin_user = match given_user {
        Some(user) => user.to_string(),
        None => PgConnectOptions::new_without_pgpass()
            .get_username()
            .to_string(),
    };
    if role == admin_user {
        return Err(refuse(match given_user {
            Some(_) => "the database URL's user must not be the admin role",
            None => {
                "the database URL's user must not be the admin role, \
                 by default PGUSER or the OS user"
            }
        }));
    }
    refuse_nul(&role, "the role name")?;
    refuse_nul(&database, "the database name")?;
    let admin_password = admin.password.unwrap_or_default();
    refuse_nul(admin_password, "the admin password")?;
    // all three, the password even when there is none: `from_str` fills it
    // in from PGPASSWORD or the role's .pgpass entry, and sqlx sends a
    // missing one as empty
    let admin = app
        .username(&admin_user)
        .password(admin_password)
        .database(admin.database);
    Ok(Target {
        admin_user,
        role,
        database,
        admin,
    })
}

/// Postgres's text of the statement that creates `role`, or, if it
/// `exists`, gives it `LOGIN`, with `password`, if any, as a SCRAM verifier.
async fn role_statement(
    conn: &mut PgConnection,
    role: &str,
    password: Option<&str>,
    exists: bool,
) -> Result<String> {
    let template = match (exists, password.is_some()) {
        (true, true) => "ALTER ROLE %I WITH LOGIN PASSWORD %L",
        (false, true) => "CREATE ROLE %I LOGIN PASSWORD %L",
        (true, false) => "ALTER ROLE %I WITH LOGIN",
        (false, false) => "CREATE ROLE %I LOGIN",
    };
    let verifier = password.map(super::scram::verifier).transpose()?;
    Ok(sqlx::query_scalar("SELECT format($1, $2, $3)")
        .bind(template)
        .bind(role)
        .bind(verifier)
        .fetch_one(conn)
        .await?)
}

fn is_sqlstate(e: &Error, code: &str) -> bool {
    match e {
        Error::Db(sqlx::Error::Database(db)) => db.code().as_deref() == Some(code),
        _ => false,
    }
}

async fn role_exists(conn: &mut PgConnection, role: &str) -> Result<bool> {
    Ok(
        sqlx::query_scalar("SELECT EXISTS (SELECT FROM pg_roles WHERE rolname = $1)")
            .bind(role)
            .fetch_one(conn)
            .await?,
    )
}

/// Creates `role`, returning false if it already exists.
async fn create_role(conn: &mut PgConnection, role: &str, password: Option<&str>) -> Result<bool> {
    let statement = role_statement(conn, role, password, false).await?;
    match conn.execute(statement.as_str()).await.map_err(Error::from) {
        Ok(_) => Ok(true),
        Err(e) if is_sqlstate(&e, "42710") => Ok(false), // duplicate_object
        Err(e) => Err(e),
    }
}

/// Refuses a `role` that is a superuser, or can create roles or
/// databases, replicate, or bypass row-level security.
async fn refuse_privileged(conn: &mut PgConnection, role: &str) -> Result<()> {
    let privileges: Vec<String> = sqlx::query_scalar(
        "SELECT unnest(array_remove(ARRAY[
            CASE WHEN rolsuper THEN 'SUPERUSER' END,
            CASE WHEN rolcreaterole THEN 'CREATEROLE' END,
            CASE WHEN rolreplication THEN 'REPLICATION' END,
            CASE WHEN rolcreatedb THEN 'CREATEDB' END,
            CASE WHEN rolbypassrls THEN 'BYPASSRLS' END
        ], NULL)) FROM pg_roles WHERE rolname = $1",
    )
    .bind(role)
    .fetch_all(conn)
    .await?;
    match privileges.is_empty() {
        true => Ok(()),
        false => Err(Error::Other(format!(
            "the role {role} exists with {}; refusing to use it",
            privileges.join(", ")
        ))),
    }
}

async fn update_role(conn: &mut PgConnection, role: &str, password: Option<&str>) -> Result<()> {
    refuse_privileged(conn, role).await?;
    let statement = role_statement(conn, role, password, true).await?;
    conn.execute(statement.as_str()).await?;
    Ok(())
}

async fn ensure_role(
    conn: &mut PgConnection,
    role: &str,
    password: Option<&str>,
) -> Result<RoleChange> {
    if !role_exists(conn, role).await? && create_role(conn, role, password).await? {
        return Ok(match password {
            Some(_) => RoleChange::Created,
            None => RoleChange::CreatedWithoutPassword,
        });
    }
    update_role(conn, role, password).await?;
    Ok(match password {
        Some(_) => RoleChange::PasswordSet,
        None => RoleChange::PasswordUnchanged,
    })
}

async fn database_owner(conn: &mut PgConnection, database: &str) -> Result<Option<String>> {
    Ok(sqlx::query_scalar(
        "SELECT pg_get_userbyid(datdba)::text FROM pg_database WHERE datname = $1",
    )
    .bind(database)
    .fetch_optional(conn)
    .await?)
}

/// The UTF-8 locales a new database's `LC_CTYPE` is taken from, the first
/// the server has.
const UTF8_LOCALES: [&str; 4] = ["C.UTF-8", "C.utf8", "en_US.UTF-8", "en_US.utf8"];

/// The first of `candidates` the server has as a libc locale for UTF-8.
///
/// # Errors
///
/// [`Error::Other`] when it has none of them.
pub(crate) async fn utf8_locale(conn: &mut PgConnection, candidates: &[&str]) -> Result<String> {
    let found: Option<String> = sqlx::query_scalar(
        "SELECT c.locale FROM unnest($1::text[]) WITH ORDINALITY AS c(locale, n) \
         WHERE EXISTS (SELECT 1 FROM pg_collation WHERE collprovider = 'c' \
                       AND collctype = c.locale \
                       AND collencoding IN (-1, pg_char_to_encoding('UTF8'))) \
         ORDER BY c.n LIMIT 1",
    )
    .bind(candidates)
    .fetch_optional(conn)
    .await?;
    found.ok_or_else(|| {
        Error::Other(format!(
            "the server has none of the UTF-8 locales {}: create the database with \
             ENCODING 'UTF8', LC_COLLATE 'C' and a UTF-8 LC_CTYPE, then provision again",
            candidates.join(", ")
        ))
    })
}

/// Creates `database` owned by `role`, returning false if it already exists:
/// UTF-8, with collation `C` and a UTF-8 `LC_CTYPE` (README.md).
async fn create_database(conn: &mut PgConnection, database: &str, role: &str) -> Result<bool> {
    let ctype = utf8_locale(conn, &UTF8_LOCALES).await?;
    let statement: String = sqlx::query_scalar(
        "SELECT format('CREATE DATABASE %I OWNER %I TEMPLATE template0 ENCODING %L \
         LC_COLLATE %L LC_CTYPE %L', $1, $2, 'UTF8', 'C', $3)",
    )
    .bind(database)
    .bind(role)
    .bind(&ctype)
    .fetch_one(&mut *conn)
    .await?;
    // its own statement: CREATE DATABASE can't run in a transaction or DO block
    match conn.execute(statement.as_str()).await.map_err(Error::from) {
        Ok(_) => Ok(true),
        Err(e) if is_sqlstate(&e, "42P04") => Ok(false), // duplicate_database
        Err(e) => Err(e),
    }
}

fn owner_state(owner: String, role: &str) -> DatabaseState {
    match owner == role {
        true => DatabaseState::Existed,
        false => DatabaseState::OwnedBy(owner),
    }
}

async fn ensure_database(
    conn: &mut PgConnection,
    database: &str,
    role: &str,
) -> Result<DatabaseState> {
    if database_owner(conn, database).await?.is_none()
        && create_database(conn, database, role).await?
    {
        return Ok(DatabaseState::Created);
    }
    let owner = database_owner(conn, database)
        .await?
        .ok_or_else(|| refuse("the database was dropped while being created"))?;
    Ok(owner_state(owner, role))
}

fn log(outcome: &Outcome) {
    let (role, database) = (outcome.role.as_str(), outcome.database.as_str());
    tracing::info!(
        admin = outcome.admin.as_str(),
        "connected as the admin role"
    );
    match outcome.role_change {
        RoleChange::Created => tracing::info!(role, "created the role"),
        RoleChange::CreatedWithoutPassword => tracing::warn!(
            role,
            "created the role without a password; it can log in only where \
             the server asks for none"
        ),
        RoleChange::PasswordSet => tracing::info!(role, "the role exists; set its password"),
        RoleChange::PasswordUnchanged => tracing::warn!(
            role,
            "the role exists; no password was given, so its password is unchanged"
        ),
    }
    match &outcome.database_state {
        DatabaseState::Created => tracing::info!(database, role, "created the database"),
        DatabaseState::Existed => tracing::info!(database, role, "the database exists"),
        DatabaseState::OwnedBy(owner) => tracing::warn!(
            database,
            role,
            owner = owner.as_str(),
            "the database exists, owned by another role; leaving its owner alone, \
             but the role may need CREATE on its schema public to migrate it"
        ),
    }
}

/// The extensions git-sync's migrations use, installed in `target`'s
/// database as the admin, so the role needn't be able to.
async fn install_extensions(target: &Target) -> Result<()> {
    let options = target.admin.clone().database(&target.database);
    let mut conn = PgConnection::connect_with(&options).await?;
    conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public")
        .await?;
    conn.close().await?;
    Ok(())
}

/// Creates the role and database `app_url` names, connected as `admin` to
/// the same server, gives the role `app_password`, and installs the
/// `pg_trgm` extension in the database. A new database is UTF-8, with
/// collation `C` and a UTF-8 `LC_CTYPE`, the first of [`UTF8_LOCALES`] the
/// server has.
///
/// A role that exists has its password set, or kept without
/// `app_password`; an empty one counts as none. A database that exists is
/// left as it is, with a warning if another role owns it. Creates no
/// tables: [`super::Db::connect`] as the role does.
///
/// # Errors
///
/// [`Error::Other`] for a URL with a password, or without a user or a
/// database, a user that is the admin, or a name or password with a NUL
/// in it, all before connecting; for a new database on a server with none
/// of [`UTF8_LOCALES`]; and for an existing role with
/// `SUPERUSER`, `CREATEROLE`, `REPLICATION`, `CREATEDB` or `BYPASSRLS`;
/// [`Error::Db`] when Postgres fails.
pub async fn provision(
    app_url: &str,
    app_password: Option<&str>,
    admin: &Admin<'_>,
) -> Result<Outcome> {
    let app_password = app_password.filter(|password| !password.is_empty());
    refuse_nul(app_password.unwrap_or_default(), "the app password")?;
    let target = target(app_url, admin)?;
    let mut conn = PgConnection::connect_with(&target.admin).await?;
    let role_change = ensure_role(&mut conn, &target.role, app_password).await?;
    let database_state = ensure_database(&mut conn, &target.database, &target.role).await?;
    conn.close().await?;
    install_extensions(&target).await?;
    if database_state != DatabaseState::Created {
        let options = target.admin.clone().database(&target.database);
        let mut there = PgConnection::connect_with(&options).await?;
        super::warn_unless_utf8(&mut there).await?;
        there.close().await?;
    }
    let outcome = Outcome {
        admin: target.admin_user,
        role: target.role,
        database: target.database,
        role_change,
        database_state,
    };
    log(&outcome);
    Ok(outcome)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn the_password_is_sent_as_a_verifier() {
        let Some(url) = pg_url() else { return };
        let mut conn = PgConnection::connect(&url).await.expect("connect");
        let password = "plain-text-password";
        for exists in [false, true] {
            let sql = role_statement(&mut conn, "some role", Some(password), exists)
                .await
                .unwrap();
            assert!(sql.contains("'SCRAM-SHA-256$4096:"), "{sql}");
            assert!(!sql.contains(password), "{sql}");
        }
        conn.close().await.unwrap();
    }

    /// The first candidate the server has; none, refused, naming them.
    #[tokio::test]
    async fn a_server_without_the_utf8_locales_is_refused() {
        let Some(url) = pg_url() else { return };
        let mut conn = PgConnection::connect(&url).await.expect("connect");
        let found = utf8_locale(&mut conn, &UTF8_LOCALES).await;
        assert!(found.is_ok(), "{found:?}");
        let none = utf8_locale(&mut conn, &["no_such_locale.UTF-8"]).await;
        assert!(
            matches!(&none, Err(Error::Other(m)) if m.contains("no_such_locale")),
            "{none:?}"
        );
        conn.close().await.unwrap();
    }

    /// Whether the database counts as UTF-8 agrees with its encoding and
    /// ctype: false on a `C` one, as GDK's are, true on a UTF-8 one.
    #[tokio::test]
    async fn the_utf8_check_reads_the_database() {
        let Some(url) = pg_url() else { return };
        let mut conn = PgConnection::connect(&url).await.expect("connect");
        let expected: bool = sqlx::query_scalar(
            "SELECT pg_encoding_to_char(encoding) = 'UTF8' \
             AND lower(replace(datctype, '-', '')) LIKE '%utf8' \
             FROM pg_database WHERE datname = current_database()",
        )
        .fetch_one(&mut conn)
        .await
        .unwrap();
        let found = super::super::warn_unless_utf8(&mut conn).await.unwrap();
        conn.close().await.unwrap();
        assert_eq!(found, expected);
    }

    fn pg_url() -> Option<String> {
        let url = std::env::var("UNFURL_TEST_PG_URL")
            .ok()
            .filter(|url| !url.is_empty());
        if url.is_none() {
            eprintln!("skip: UNFURL_TEST_PG_URL not set");
        }
        url
    }

    async fn drop(conn: &mut PgConnection, template: &str, name: &str) {
        let sql: String = sqlx::query_scalar("SELECT format($1, $2)")
            .bind(template)
            .bind(name)
            .fetch_one(&mut *conn)
            .await
            .unwrap();
        conn.execute(sql.as_str()).await.unwrap();
    }

    /// A create that loses a race to another creating the same object.
    #[tokio::test]
    async fn creating_what_exists_reports_it_existed() {
        let Some(url) = pg_url() else { return };
        let mut conn = PgConnection::connect(&url).await.expect("connect");
        let role = format!("cdb_race_role_{}", std::process::id());
        let database = format!("cdb_race_db_{}", std::process::id());
        assert!(create_role(&mut conn, &role, Some("pw")).await.unwrap());
        assert!(!create_role(&mut conn, &role, Some("pw")).await.unwrap());
        assert!(create_database(&mut conn, &database, &role).await.unwrap());
        assert!(!create_database(&mut conn, &database, &role).await.unwrap());
        drop(&mut conn, "DROP DATABASE %I WITH (FORCE)", &database).await;
        drop(&mut conn, "DROP ROLE %I", &role).await;
        conn.close().await.unwrap();
    }
}
