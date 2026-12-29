// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Database connection and per-dialect SQL helpers.
//!
//! [`Db`] holds a [`Pool`], a dialect-tagged enum that wraps either a
//! SQLite or a Postgres connection pool. The SQL is in three layers:
//!
//! - `tables`: the tables' row types, and how a row is read back.
//! - `store::Store`: row-level statements over those types, run inside
//!   a caller's transaction. The segment code (scans, forks, writes)
//!   builds on it.
//! - [`worktree`], [`mod@file`], [`record`], [`commit`]: queries that
//!   each run in their own transaction and return [`crate::model`]
//!   types.
//!
//! SQL is written once, in SQLite's syntax, and [`sql!`] gives Postgres
//! its spelling ([`pg_write`]) at compile time. A body is written once
//! too: [`on_pool!`] runs it on either pool, and `store::Store` is
//! implemented for both backends from one body. `sqlx::Any` is avoided:
//! it would erase the dialect at runtime but couldn't express the SQL
//! differences.

use crate::error::{Error, Result};

/// Run `$body` with `$pool` bound to whichever pool `$db` holds: one
/// generic body, over [`store::Store`], for both backends.
macro_rules! on_pool {
    ($db:expr, $pool:ident => $body:expr) => {
        match ($db).pool() {
            $crate::db::Pool::Sqlite($pool) => $body,
            #[cfg(feature = "postgres")]
            $crate::db::Pool::Postgres($pool) => $body,
        }
    };
}
pub(crate) use on_pool;

/// A backend's pool or transaction, for [`sql!`] to spell a statement for.
pub(crate) trait Backend {
    const POSTGRES: bool;
}

impl<DB: store::Store> Backend for sqlx::Pool<DB> {
    const POSTGRES: bool = DB::POSTGRES;
}

impl<DB: store::Store> Backend for sqlx::Transaction<'_, DB> {
    const POSTGRES: bool = DB::POSTGRES;
}

/// Whether `_backend` is Postgres's.
pub(crate) const fn postgres<B: Backend + ?Sized>(_backend: &B) -> bool {
    B::POSTGRES
}

/// `$sql`, a constant statement written for SQLite, spelled for the
/// backend of `$on` (a pool or a transaction).
macro_rules! sql {
    ($on:expr, $sql:expr $(,)?) => {
        if $crate::db::postgres(&*$on) {
            $crate::db::const_pg!($sql)
        } else {
            $sql
        }
    };
}

/// The Postgres spelling of `$sql`, a constant statement written for
/// SQLite, as a `&'static str` made at compile time.
macro_rules! const_pg {
    ($sql:expr) => {{
        const CONST_PG_SQL: &str = $sql;
        const CONST_PG_LEN: usize = $crate::db::pg_len(CONST_PG_SQL);
        const CONST_PG_BYTES: [u8; CONST_PG_LEN] = {
            let mut out = [0u8; CONST_PG_LEN];
            $crate::db::pg_write(CONST_PG_SQL, &mut out);
            out
        };
        const CONST_PG: &str = match ::core::str::from_utf8(&CONST_PG_BYTES) {
            Ok(s) => s,
            Err(_) => panic!("pg_write splits no character"),
        };
        CONST_PG
    }};
}
pub(crate) use const_pg;

/// The Postgres spelling of `sql`, written for SQLite, built at runtime.
pub(crate) fn pg(sql: &str) -> String {
    let mut out = vec![0u8; pg_len(sql)];
    pg_write(sql, &mut out);
    String::from_utf8(out).expect("pg_write splits no character")
}

/// `sql`, a statement written for SQLite and built at runtime, spelled
/// for `on`'s backend.
pub(crate) fn spell<B: Backend + ?Sized>(on: &B, sql: String) -> String {
    if postgres(on) {
        pg(&sql)
    } else {
        sql
    }
}

/// A transaction that writes. On SQLite it takes the write lock at `BEGIN`:
/// a deferred transaction that has read can't wait for the lock, and fails
/// at once if another writer holds it.
pub(crate) async fn begin_write<DB: store::Store>(
    pool: &sqlx::Pool<DB>,
) -> Result<sqlx::Transaction<'static, DB>> {
    Ok(match DB::POSTGRES {
        true => pool.begin().await?,
        false => pool.begin_with("BEGIN IMMEDIATE").await?,
    })
}

/// `json`'s content hash, as `record.content_hash` holds it: FNV-1a of its
/// canonical text ([`crate::model::canonical_json_text`]).
pub(crate) fn content_hash(json: &serde_json::Value) -> i64 {
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for byte in crate::model::canonical_json_text(json).bytes() {
        hash ^= u64::from(byte);
        hash = hash.wrapping_mul(0x0100_0000_01b3);
    }
    i64::from_ne_bytes(hash.to_ne_bytes())
}

/// `ids` as a comma-separated list for an `IN (..)`: integers, so written
/// into the statement as they are.
pub(crate) fn id_list(ids: &[i64]) -> String {
    ids.iter()
        .map(i64::to_string)
        .collect::<Vec<_>>()
        .join(", ")
}

/// The length of [`pg_write`]'s spelling of `sql`.
pub(crate) const fn pg_len(sql: &str) -> usize {
    pg_write(sql, &mut [])
}

/// Write the Postgres spelling of `sql`, written for SQLite, into `out`,
/// as far as it fits; returns its full length. `?N` becomes `$N`,
/// `jsonb(?N)` becomes `$N::jsonb`, and `json(col)` becomes
/// `(col)::text`.
pub(crate) const fn pg_write(sql: &str, out: &mut [u8]) -> usize {
    let b = sql.as_bytes();
    let (mut i, mut n) = (0, 0);
    while i < b.len() {
        if starts_at(b, i, b"jsonb(?") {
            let e = digits_end(b, i + 7);
            if e > i + 7 && e < b.len() && b[e] == b')' {
                n = put(out, n, b"$");
                n = put_range(out, n, b, i + 7, e);
                n = put(out, n, b"::jsonb");
                i = e + 1;
                continue;
            }
        }
        if starts_at(b, i, b"json(") && (i == 0 || !b[i - 1].is_ascii_alphanumeric()) {
            let mut e = i + 5;
            while e < b.len() && (b[e].is_ascii_alphanumeric() || b[e] == b'_' || b[e] == b'.') {
                e += 1;
            }
            if e > i + 5 && e < b.len() && b[e] == b')' {
                n = put(out, n, b"(");
                n = put_range(out, n, b, i + 5, e);
                n = put(out, n, b")::text");
                i = e + 1;
                continue;
            }
        }
        if b[i] == b'?' {
            let e = digits_end(b, i + 1);
            if e > i + 1 {
                n = put(out, n, b"$");
                n = put_range(out, n, b, i + 1, e);
                i = e;
                continue;
            }
        }
        n = put_range(out, n, b, i, i + 1);
        i += 1;
    }
    n
}

const fn starts_at(b: &[u8], i: usize, pattern: &[u8]) -> bool {
    if b.len() - i < pattern.len() {
        return false;
    }
    let mut k = 0;
    while k < pattern.len() {
        if b[i + k] != pattern[k] {
            return false;
        }
        k += 1;
    }
    true
}

const fn digits_end(b: &[u8], from: usize) -> usize {
    let mut e = from;
    while e < b.len() && b[e].is_ascii_digit() {
        e += 1;
    }
    e
}

/// Write `bytes` into `out` at `n`, as far as it fits; returns the end.
const fn put(out: &mut [u8], n: usize, bytes: &[u8]) -> usize {
    let mut k = 0;
    while k < bytes.len() {
        if n + k < out.len() {
            out[n + k] = bytes[k];
        }
        k += 1;
    }
    n + bytes.len()
}

/// Write `b[from..to]` into `out` at `n`, as far as it fits.
const fn put_range(out: &mut [u8], n: usize, b: &[u8], from: usize, to: usize) -> usize {
    let mut k = from;
    while k < to {
        if n + k - from < out.len() {
            out[n + k - from] = b[k];
        }
        k += 1;
    }
    n + to - from
}

pub(crate) mod across;
#[cfg(test)]
mod bench;
pub mod commit;
pub mod file;
pub mod grant;
#[cfg(feature = "postgres")]
mod provision;
pub mod record;
#[cfg(feature = "postgres")]
mod scram;

#[cfg(feature = "postgres")]
pub use provision::{provision, Admin, DatabaseState, Outcome, RoleChange};
pub(crate) mod store;
pub(crate) mod tables;
mod text;
pub mod worktree;

/// User-facing database connection configuration.
///
/// Pass to [`Db::connect`] (or, more commonly, [`crate::SyncedRepo::open`])
/// to choose a backend. `Postgres` is gated behind the `postgres`
/// cargo feature.
#[derive(Debug, Clone)]
#[non_exhaustive]
pub enum DbConfig {
    /// Connect to SQLite. URL must be in sqlx format, e.g.
    /// `sqlite::memory:` or `sqlite:///absolute/path.db`.
    Sqlite {
        /// Sqlx-style sqlite connection URL.
        url: String,
    },
    /// Connect to Postgres. URL is passed to sqlx unchanged.
    #[cfg(feature = "postgres")]
    Postgres {
        /// Postgres connection URL (libpq syntax).
        url: String,
        /// The most connections the pool opens; 20 when `None`.
        max_connections: Option<u32>,
    },
}

/// A connection pool, dialect-tagged so each helper picks the right SQL.
#[derive(Clone, Debug)]
pub enum Pool {
    /// SQLite-backed pool.
    Sqlite(sqlx::Pool<sqlx::Sqlite>),
    /// Postgres-backed pool.
    #[cfg(feature = "postgres")]
    Postgres(sqlx::Pool<sqlx::Postgres>),
}

/// Concrete database handle: a [`Pool`], and the state its clones share.
///
/// Cheaply cloneable: every clone shares the pool and that state. Build one
/// via [`Db::connect`], or from a pool with `From`.
#[derive(Clone, Debug)]
pub struct Db {
    pool: Pool,
    text_index: std::sync::Arc<text::TextIndexState>,
}

impl From<Pool> for Db {
    fn from(pool: Pool) -> Self {
        Db {
            pool,
            text_index: Default::default(),
        }
    }
}

impl From<sqlx::Pool<sqlx::Sqlite>> for Db {
    fn from(pool: sqlx::Pool<sqlx::Sqlite>) -> Self {
        Pool::Sqlite(pool).into()
    }
}

#[cfg(feature = "postgres")]
impl From<sqlx::Pool<sqlx::Postgres>> for Db {
    fn from(pool: sqlx::Pool<sqlx::Postgres>) -> Self {
        Pool::Postgres(pool).into()
    }
}

impl Db {
    /// The connection pool.
    pub fn pool(&self) -> &Pool {
        &self.pool
    }

    /// Connect to the configured backend, run schema migrations, and
    /// (for SQLite) check that the runtime is recent enough to support
    /// JSONB (≥ 3.45).
    ///
    /// # Errors
    ///
    /// Returns [`crate::Error::Db`] for connection failures,
    /// [`crate::Error::Migrate`] if migrations fail, or
    /// [`crate::Error::Other`] when the SQLite runtime is too old.
    pub async fn connect(cfg: &DbConfig) -> Result<Self> {
        match cfg {
            DbConfig::Sqlite { url } => {
                use sqlx::sqlite::{SqliteConnectOptions, SqliteJournalMode, SqliteSynchronous};
                use std::str::FromStr;
                use std::time::Duration;

                // Concurrency-friendly defaults:
                //
                // - WAL: concurrent readers + serialized writers via the
                //   write-ahead log instead of the rollback journal.
                //   Without WAL, every read blocks every write and vice
                //   versa.
                // - synchronous=NORMAL: safe with WAL and noticeably
                //   faster than FULL. Crash-recoverable; only
                //   power-cycle scenarios may lose the most recent
                //   commit (which we'd lose anyway since git would
                //   reflect the last `commit_repository`).
                // - busy_timeout=5s: the second writer waits up to 5s
                //   for the first to commit instead of erroring
                //   immediately with SQLITE_BUSY. Eliminates the
                //   "deferred-transaction upgrade collision" failure
                //   mode for typical workloads.
                let base = SqliteConnectOptions::from_str(url)?;
                let opts = base
                    .clone()
                    .journal_mode(SqliteJournalMode::Wal)
                    .synchronous(SqliteSynchronous::Normal)
                    .busy_timeout(Duration::from_secs(5));
                match open_sqlite(opts).await {
                    // WAL needs to create its -shm and -wal files next to
                    // the database; in a read-only directory nothing can
                    // write, so read the file as it is
                    Err(e) if is_sqlite_read_only(&e) => {
                        tracing::warn!(
                            url = url.as_str(),
                            error = e.to_string().as_str(),
                            "can't write the database; opening it read-only"
                        );
                        open_sqlite(base.read_only(true).immutable(true)).await
                    }
                    opened => opened,
                }
            }
            #[cfg(feature = "postgres")]
            DbConfig::Postgres {
                url,
                max_connections,
            } => {
                use sqlx::postgres::{PgConnectOptions, PgPoolOptions};
                use std::str::FromStr;

                // Defensive timeouts:
                //
                // - statement_timeout=30s: aborts a single statement
                //   that runs longer than 30s. Catches runaway queries
                //   before they pile up locks.
                // - lock_timeout=10s: aborts if waiting for a row /
                //   table lock takes more than 10s. Bounds the time
                //   one stuck writer can block a queue of others.
                // - idle_in_transaction_session_timeout=60s: aborts
                //   sessions that opened a transaction and went idle.
                //   Protects against a client that crashed mid-tx
                //   leaving locks held (postgres' rough equivalent of
                //   SQLite's busy_timeout for stuck-tx scenarios).
                //
                // None of these change correctness — they bound the
                // blast radius of pathological clients.
                let opts = PgConnectOptions::from_str(url)?.options([
                    ("statement_timeout", "30s"),
                    ("lock_timeout", "10s"),
                    ("idle_in_transaction_session_timeout", "60s"),
                ]);

                // Postgres scales with concurrent connections better
                // than SQLite (no global write lock), so default to a
                // bigger pool.
                let pool = PgPoolOptions::new()
                    .max_connections(max_connections.unwrap_or(20))
                    .connect_with(opts)
                    .await?;
                sqlx::migrate!("./migrations/postgres").run(&pool).await?;
                warn_unless_utf8(&mut *pool.acquire().await?).await?;
                Ok(pool.into())
            }
        }
    }

    /// Stop background indexing, waiting for a running drain to finish its
    /// transaction, then close every connection, waiting for those in use
    /// to be returned; the pool, and every handle sharing it, refuses
    /// further queries. On SQLite, the database's `-wal` and `-shm` files
    /// are gone after.
    pub async fn close(&self) {
        self.stop_text_index().await;
        on_pool!(self, pool => {
            pool.close().await;
            // sqlx's close can return while a connection is in use or being returned
            while pool.size() > 0 {
                tokio::time::sleep(std::time::Duration::from_millis(1)).await;
                pool.close().await;
            }
        });
        match self.pool() {
            Pool::Sqlite(pool) => remove_wal(pool).await,
            #[cfg(feature = "postgres")]
            Pool::Postgres(_) => {}
        }
    }

    /// Every worktree in the database `filter` matches, by id.
    pub async fn worktrees(
        &self,
        filter: &crate::model::WorktreeFilter,
    ) -> Result<Vec<crate::model::Worktree>> {
        worktree::matching(self, filter).await
    }

    /// Whether this database holds work worktree `worktree_id`'s commits
    /// don't: an edit still to be written, or a file taken in but not
    /// committed.
    pub async fn has_uncommitted(&self, worktree_id: i64) -> Result<bool> {
        Ok(!record::list_dirty_files(self, worktree_id)
            .await?
            .is_empty())
    }
}

/// Whether the connection's database is UTF-8 with a UTF-8 `LC_CTYPE`, with
/// a warning when it isn't: `pg_trgm` then finds no letters in non-ASCII
/// text, so a text search for it reads every row. The ctype can't change in
/// place.
#[cfg(feature = "postgres")]
pub(crate) async fn warn_unless_utf8(conn: &mut sqlx::PgConnection) -> Result<bool> {
    let (database, encoding, ctype): (String, String, String) = sqlx::query_as(
        "SELECT datname::text, pg_encoding_to_char(encoding)::text, datctype::text \
         FROM pg_database WHERE datname = current_database()",
    )
    .fetch_one(conn)
    .await?;
    let utf8 = |name: &str| name.to_ascii_lowercase().replace('-', "").ends_with("utf8");
    let fit = utf8(&encoding) && utf8(&ctype);
    if !fit {
        tracing::warn!(
            database,
            encoding,
            ctype,
            "the database isn't UTF-8 with a UTF-8 LC_CTYPE: a text search with \
             letters outside ASCII reads every record; recreate it as db::provision \
             does (README.md)"
        );
    }
    Ok(fit)
}

/// Open a SQLite pool with `opts`, check the runtime and migrate it.
async fn open_sqlite(opts: sqlx::sqlite::SqliteConnectOptions) -> Result<Db> {
    let pool = sqlx::sqlite::SqlitePoolOptions::new()
        .max_connections(5)
        .connect_with(opts)
        .await?;
    // Need JSONB (`jsonb()` / `json()` builtins), introduced in SQLite 3.45
    // (Jan 2024).
    check_sqlite_version(&pool).await?;
    sqlx::migrate!("./migrations/sqlite").run(&pool).await?;
    Ok(pool.into())
}

/// Check a closed pool's database's write-ahead log into it through one
/// last connection, whose close removes the `-wal` and `-shm` files; a
/// failure is logged. Nothing to do where neither file exists: an
/// in-memory or read-only database.
async fn remove_wal(pool: &sqlx::Pool<sqlx::Sqlite>) {
    use sqlx::Connection;
    let options = pool.connect_options();
    let beside = |suffix: &str| {
        let mut name = options.get_filename().as_os_str().to_os_string();
        name.push(suffix);
        std::path::PathBuf::from(name)
    };
    if !beside("-wal").exists() && !beside("-shm").exists() {
        return;
    }
    let last = async {
        let mut conn = sqlx::SqliteConnection::connect_with(&options).await?;
        sqlx::query("PRAGMA wal_checkpoint(TRUNCATE)")
            .execute(&mut conn)
            .await?;
        conn.close().await
    };
    if let Err(e) = last.await {
        tracing::warn!(
            file = %options.get_filename().display(),
            error = %e,
            "couldn't remove the database's write-ahead log on close"
        );
    }
}

/// Whether `e` is one of SQLite's `SQLITE_READONLY` errors.
fn is_sqlite_read_only(e: &Error) -> bool {
    let db = match e {
        Error::Db(sqlx::Error::Database(db)) => db,
        Error::Migrate(sqlx::migrate::MigrateError::Execute(sqlx::Error::Database(db))) => db,
        _ => return false,
    };
    const SQLITE_READONLY: i32 = 8;
    db.code()
        .and_then(|code| code.parse::<i32>().ok())
        .is_some_and(|code| code & 0xff == SQLITE_READONLY)
}

async fn check_sqlite_version(pool: &sqlx::Pool<sqlx::Sqlite>) -> Result<()> {
    let row: (String,) = sqlx::query_as("SELECT sqlite_version()")
        .fetch_one(pool)
        .await?;
    let v = row.0;
    if !sqlite_version_at_least(&v, 3, 45, 0) {
        return Err(Error::Other(format!(
            "git-sync requires SQLite ≥ 3.45 for JSONB support; found {}",
            v
        )));
    }
    Ok(())
}

fn sqlite_version_at_least(version: &str, maj: u32, min: u32, patch: u32) -> bool {
    let mut parts = version.split('.').filter_map(|p| p.parse::<u32>().ok());
    let a = parts.next().unwrap_or(0);
    let b = parts.next().unwrap_or(0);
    let c = parts.next().unwrap_or(0);
    (a, b, c) >= (maj, min, patch)
}

#[cfg(test)]
mod tests {
    use super::pg;

    #[test]
    fn rewrites_for_postgres() {
        assert_eq!(
            pg("SELECT json(r.json), jsonb(?7), CAST(?10 AS TEXT) WHERE a = ?1 AND ?12"),
            "SELECT (r.json)::text, $7::jsonb, CAST($10 AS TEXT) WHERE a = $1 AND $12"
        );
        assert_eq!(
            pg("SELECT jsonb_array_length(x)"),
            "SELECT jsonb_array_length(x)"
        );
        assert_eq!(
            pg("SELECT 'ünïcode' WHERE a = ?1"),
            "SELECT 'ünïcode' WHERE a = $1"
        );
    }

    #[test]
    fn compile_time_matches_runtime() {
        const SQL: &str = "UPDATE record SET json = jsonb(?2) WHERE id = ?1 AND json(json) = ?3";
        assert_eq!(super::const_pg!(SQL), pg(SQL));
    }

    /// A connection still being returned to the pool when the close starts is
    /// closed too, so the write-ahead log is removed.
    #[tokio::test]
    async fn close_waits_for_a_connection_being_returned() {
        let dir = tempfile::tempdir().expect("tempdir");
        let file = dir.path().join("sync.db");
        let db = super::Db::connect(&super::DbConfig::Sqlite {
            url: format!("sqlite://{}?mode=rwc", file.display()),
        })
        .await
        .expect("open");
        let super::Pool::Sqlite(pool) = db.pool() else {
            unreachable!("opened as SQLite")
        };
        let mut busy = pool.acquire().await.expect("acquire");
        // returning the connection waits for the query given up on here
        let slow = sqlx::query(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 3000000) \
             SELECT count(*) FROM n",
        )
        .fetch_one(&mut *busy);
        let gave_up = tokio::time::timeout(std::time::Duration::from_millis(20), slow).await;
        assert!(gave_up.is_err(), "the query ended before the close");
        drop(busy);
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
        db.close().await;
        assert_eq!(pool.size(), 0, "a connection is still open");
        for suffix in ["-wal", "-shm"] {
            let left = dir.path().join(format!("sync.db{suffix}"));
            assert!(!left.exists(), "still there: {left:?}");
        }
    }
}
