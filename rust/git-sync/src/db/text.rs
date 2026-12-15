// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Record text indexed after a write: a write's triggers queue its records
//! in `record_text_pending` (migration 17), and [`Db::index_pending_text`]
//! indexes the queue. With [`Db::index_text_in_background`] on, the write
//! APIs start a drain of the queue on the Tokio runtime they run on.

use std::sync::atomic::{AtomicBool, Ordering::SeqCst};
use std::time::Duration;

use tokio::sync::Notify;

use super::{id_list, Db, Pool};
use crate::error::{Error, Result};

/// How many queued records one transaction of a background drain indexes.
const CHUNK: usize = 1000;

/// The waits before each retry of a drain transaction that found the
/// database locked.
const LOCKED_RETRY_WAITS: [Duration; 3] = [
    Duration::from_millis(100),
    Duration::from_millis(500),
    Duration::from_secs(2),
];

/// A [`Db`]'s background indexing, shared by its clones.
#[derive(Debug, Default)]
pub(crate) struct TextIndexState {
    /// Whether writes start a drain.
    background: AtomicBool,
    /// Whether a drain is running.
    running: AtomicBool,
    /// Whether a write committed since the running drain's last pass began.
    dirty: AtomicBool,
    /// Wakes [`Db::wait_for_text_index`] when a drain ends.
    idle: Notify,
    /// Whether [`Db::close`] has begun: a drain stops at its next
    /// transaction, and doesn't wait to retry one.
    closing: AtomicBool,
    /// Wakes a drain waiting to retry when [`Db::close`] begins.
    closed: Notify,
}

/// Starts a background drain when dropped, at the end of a write API.
pub(crate) struct AfterWrite<'a>(&'a Db);

impl Drop for AfterWrite<'_> {
    fn drop(&mut self) {
        self.0.text_written();
    }
}

impl Db {
    /// Index the text of up to `limit` queued records, in one write
    /// transaction; returns how many it indexed.
    pub async fn index_pending_text(&self, limit: usize) -> Result<usize> {
        let limit = i64::try_from(limit).unwrap_or(i64::MAX);
        match self.pool() {
            Pool::Sqlite(pool) => index_chunk_sqlite(pool, limit).await,
            #[cfg(feature = "postgres")]
            Pool::Postgres(pool) => index_chunk_pg(pool, limit).await,
        }
    }

    /// How many records' text is queued and not yet indexed.
    pub async fn pending_text(&self) -> Result<i64> {
        const SQL: &str = "SELECT count(*) FROM record_text_pending";
        Ok(on_pool!(self, pool => sqlx::query_scalar(SQL).fetch_one(pool).await?))
    }

    /// Whether the write APIs, on this handle and every clone of it, index
    /// queued text after they commit, in a task on the Tokio runtime they
    /// run on. Off by default.
    pub fn index_text_in_background(&self, on: bool) {
        self.text_index.background.store(on, SeqCst);
    }

    /// Whether [`Self::index_text_in_background`] is on.
    pub fn indexes_text_in_background(&self) -> bool {
        self.text_index.background.load(SeqCst)
    }

    /// Wait until no background drain is running or about to run.
    pub async fn wait_for_text_index(&self) {
        let state = &self.text_index;
        loop {
            let idle = state.idle.notified();
            tokio::pin!(idle);
            idle.as_mut().enable();
            let pending = state.dirty.load(SeqCst) && !state.closing.load(SeqCst);
            if !state.running.load(SeqCst) && !pending {
                return;
            }
            idle.await;
        }
    }

    /// Turn background indexing off for good and wait for a running drain
    /// to stop, at its next transaction; what it hasn't indexed stays
    /// queued.
    pub(crate) async fn stop_text_index(&self) {
        let state = &self.text_index;
        state.background.store(false, SeqCst);
        state.closing.store(true, SeqCst);
        state.closed.notify_waiters();
        loop {
            let idle = state.idle.notified();
            tokio::pin!(idle);
            idle.as_mut().enable();
            if !state.running.load(SeqCst) {
                return;
            }
            idle.await;
        }
    }

    /// A guard that calls [`Self::text_written`] when dropped.
    pub(crate) fn after_write(&self) -> AfterWrite<'_> {
        AfterWrite(self)
    }

    /// Start a drain, if background indexing is on and none is running.
    pub(crate) fn text_written(&self) {
        let state = &self.text_index;
        if !state.background.load(SeqCst) {
            return;
        }
        state.dirty.store(true, SeqCst);
        if state.running.swap(true, SeqCst) {
            return;
        }
        match tokio::runtime::Handle::try_current() {
            Ok(runtime) => {
                runtime.spawn(self.clone().drain());
            }
            Err(_) => {
                state.dirty.store(false, SeqCst);
                state.running.store(false, SeqCst);
                state.idle.notify_waiters();
            }
        }
    }

    /// Index the queue until it's empty, again while writes arrive.
    async fn drain(self) {
        let state = &self.text_index;
        loop {
            state.dirty.store(false, SeqCst);
            self.drain_queue().await;
            state.running.store(false, SeqCst);
            if state.closing.load(SeqCst)
                || !state.dirty.load(SeqCst)
                || state.running.swap(true, SeqCst)
            {
                break;
            }
        }
        state.idle.notify_waiters();
    }

    /// Index the queue in transactions of [`CHUNK`] records, until one finds
    /// none or fails, or [`Self::close`] begins; one that finds the database
    /// locked is retried after each of [`LOCKED_RETRY_WAITS`].
    async fn drain_queue(&self) {
        let mut waits = LOCKED_RETRY_WAITS.iter();
        while !self.text_index.closing.load(SeqCst) {
            match self.index_pending_text(CHUNK).await {
                Ok(0) => return,
                Ok(_) => waits = LOCKED_RETRY_WAITS.iter(),
                Err(Error::Db(sqlx::Error::PoolClosed)) => return,
                Err(e) => match waits.next().filter(|_| is_sqlite_busy(&e)) {
                    Some(wait) => {
                        if !self.pause(*wait).await {
                            return;
                        }
                    }
                    None => {
                        tracing::warn!(error = %e, "couldn't index queued record text");
                        return;
                    }
                },
            }
        }
    }

    /// Sleep for `wait`, or until [`Self::close`] begins; returns whether it
    /// slept the whole wait.
    async fn pause(&self, wait: Duration) -> bool {
        let state = &self.text_index;
        let closed = state.closed.notified();
        tokio::pin!(closed);
        closed.as_mut().enable();
        if state.closing.load(SeqCst) {
            return false;
        }
        tokio::select! {
            () = tokio::time::sleep(wait) => true,
            () = closed => false,
        }
    }
}

/// Whether `e` is SQLite's `SQLITE_BUSY`: another connection holds the lock.
fn is_sqlite_busy(e: &Error) -> bool {
    const SQLITE_BUSY: i32 = 5;
    let Error::Db(sqlx::Error::Database(db)) = e else {
        return false;
    };
    db.try_downcast_ref::<sqlx::sqlite::SqliteError>().is_some()
        && db
            .code()
            .and_then(|code| code.parse::<i32>().ok())
            .is_some_and(|code| code & 0xff == SQLITE_BUSY)
}

/// [`Db::index_pending_text`] on SQLite: one delete of the claimed rows'
/// old entries and one insert, as FTS5 slows on deletes alternating with
/// inserts.
async fn index_chunk_sqlite(pool: &sqlx::SqlitePool, limit: i64) -> Result<usize> {
    let mut tx = super::begin_write(pool).await?;
    let ids: Vec<i64> = sqlx::query_scalar(
        "DELETE FROM record_text_pending WHERE id IN \
             (SELECT id FROM record_text_pending ORDER BY id LIMIT ?1) RETURNING id",
    )
    .bind(limit)
    .fetch_all(&mut *tx)
    .await?;
    if ids.is_empty() {
        return Ok(0);
    }
    let ids_in = id_list(&ids);
    sqlx::query(&format!(
        "DELETE FROM record_text WHERE rowid IN ({ids_in})"
    ))
    .execute(&mut *tx)
    .await?;
    sqlx::query(&format!(
        "INSERT INTO record_text(rowid, body) SELECT id, body FROM record_body \
             WHERE id IN ({ids_in})"
    ))
    .execute(&mut *tx)
    .await?;
    tx.commit().await?;
    Ok(ids.len())
}

/// [`Db::index_pending_text`] on Postgres. It locks the records it
/// indexes, skipping those a write holds, so a write either commits first
/// and is read here, or waits and queues its record again; and it skips
/// queued rows another drain holds.
#[cfg(feature = "postgres")]
async fn index_chunk_pg(pool: &sqlx::PgPool, limit: i64) -> Result<usize> {
    const SQL: &str = "WITH locked AS (\
              SELECT id, key, json FROM record WHERE id IN \
              (SELECT id FROM record_text_pending ORDER BY id LIMIT $1 FOR UPDATE SKIP LOCKED) \
              FOR SHARE SKIP LOCKED), \
            claimed AS (DELETE FROM record_text_pending p USING locked l \
              WHERE p.id = l.id RETURNING p.id) \
            INSERT INTO record_text (id, body) \
            SELECT l.id, record_body(l.key, l.json) FROM locked l JOIN claimed c ON c.id = l.id \
            ON CONFLICT (id) DO UPDATE SET body = EXCLUDED.body";
    let done = sqlx::query(SQL).bind(limit).execute(pool).await?;
    Ok(usize::try_from(done.rows_affected()).unwrap_or(usize::MAX))
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Arc;

    use sqlx::Connection;
    use tracing_subscriber::layer::SubscriberExt;

    use crate::db::{Db, DbConfig};

    /// Counts the warnings `git-sync`'s text indexing logs.
    struct Warnings(Arc<AtomicUsize>);

    impl<S: tracing::Subscriber> tracing_subscriber::Layer<S> for Warnings {
        fn on_event(&self, e: &tracing::Event<'_>, _: tracing_subscriber::layer::Context<'_, S>) {
            let meta = e.metadata();
            if *meta.level() == tracing::Level::WARN && meta.target() == "unfurl_git_sync::db::text"
            {
                self.0.fetch_add(1, Ordering::SeqCst);
            }
        }
    }

    /// A drain whose transaction finds the database locked past the busy
    /// timeout retries it, and empties the queue once the lock is let go.
    #[tokio::test]
    async fn a_drain_retries_a_transaction_that_found_the_database_locked() {
        let warnings = Arc::new(AtomicUsize::new(0));
        let subscriber = tracing_subscriber::registry().with(Warnings(warnings.clone()));
        let _logging = tracing::subscriber::set_default(subscriber);
        let dir = tempfile::tempdir().expect("tempdir");
        let url = format!("sqlite://{}?mode=rwc", dir.path().join("sync.db").display());
        let db = Db::connect(&DbConfig::Sqlite { url: url.clone() })
            .await
            .expect("open");
        let mut holder = sqlx::SqliteConnection::connect(&url)
            .await
            .expect("connect");
        sqlx::query(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 10) \
             INSERT INTO record_text_pending(id) SELECT i FROM n",
        )
        .execute(&mut holder)
        .await
        .expect("queue");
        sqlx::query("BEGIN IMMEDIATE")
            .execute(&mut holder)
            .await
            .expect("take the write lock");
        db.index_text_in_background(true);
        db.text_written();
        // past the first attempt's busy timeout (5 s), within the retries'
        let release = tokio::spawn(async move {
            tokio::time::sleep(std::time::Duration::from_secs(6)).await;
            sqlx::query("COMMIT")
                .execute(&mut holder)
                .await
                .expect("let go of the lock");
            holder.close().await.expect("close");
        });
        tokio::time::timeout(std::time::Duration::from_secs(30), db.wait_for_text_index())
            .await
            .expect("the drain ends");
        release.await.expect("release");
        assert_eq!(db.pending_text().await.expect("count"), 0);
        assert_eq!(warnings.load(Ordering::SeqCst), 0, "a warning was logged");
    }

    /// A close while the drain waits to retry a transaction that found the
    /// database locked returns without waiting out the retries, and the
    /// drain gives up quietly.
    #[tokio::test]
    async fn a_close_ends_a_drain_waiting_to_retry() {
        let warnings = Arc::new(AtomicUsize::new(0));
        let subscriber = tracing_subscriber::registry().with(Warnings(warnings.clone()));
        let _logging = tracing::subscriber::set_default(subscriber);
        let dir = tempfile::tempdir().expect("tempdir");
        let url = format!("sqlite://{}?mode=rwc", dir.path().join("sync.db").display());
        // a short busy timeout, so the drain spends its time waiting to retry
        let options = <sqlx::sqlite::SqliteConnectOptions as std::str::FromStr>::from_str(&url)
            .expect("url")
            .journal_mode(sqlx::sqlite::SqliteJournalMode::Wal)
            .busy_timeout(std::time::Duration::from_millis(200));
        let pool = sqlx::sqlite::SqlitePoolOptions::new()
            .connect_with(options)
            .await
            .expect("open");
        sqlx::migrate!("./migrations/sqlite")
            .run(&pool)
            .await
            .expect("migrate");
        let db = Db::from(pool);
        let mut holder = sqlx::SqliteConnection::connect(&url)
            .await
            .expect("connect");
        sqlx::query("INSERT INTO record_text_pending(id) VALUES (1)")
            .execute(&mut holder)
            .await
            .expect("queue");
        sqlx::query("BEGIN IMMEDIATE")
            .execute(&mut holder)
            .await
            .expect("take the write lock");
        db.index_text_in_background(true);
        db.text_written();
        // attempts end at 0.2, 0.5 and 1.2 s, then a 2 s wait to retry
        tokio::time::sleep(std::time::Duration::from_millis(1500)).await;
        let closing = std::time::Instant::now();
        db.close().await;
        let took = closing.elapsed();
        assert!(
            took < std::time::Duration::from_millis(500),
            "close took {took:?}"
        );
        sqlx::query("COMMIT")
            .execute(&mut holder)
            .await
            .expect("let go of the lock");
        holder.close().await.expect("close");
        assert_eq!(warnings.load(Ordering::SeqCst), 0, "a warning was logged");
    }
}
