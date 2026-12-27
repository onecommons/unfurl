// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Redis-backed write queue with atomic batch consolidation.
//!
//! POST write operations (create_*, update_*, delete_*) are enqueued
//! to per-project Redis lists.  A background worker drains items whose
//! batch window has expired, partitions them by `(project_id, branch)`,
//! and forwards each partition to the Python backend's `/batch_patch`
//! endpoint.  The batch's top-level `latest_commit` and `queueid` come
//! from the last queued request in the partition.

use once_cell::sync::Lazy;
use redis::AsyncCommands;
use reqwest::Client;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value as JsonValue};
use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};

use crate::config::Config;
use crate::grants::GrantStore;
use crate::stash::{self, Stashed};
use std::sync::Arc;

static ENQUEUE: Lazy<redis::Script> = Lazy::new(|| redis::Script::new(ENQUEUE_SCRIPT));
static INC_QUEUEID: Lazy<redis::Script> = Lazy::new(|| redis::Script::new(INC_QUEUEID_SCRIPT));

/// Payload stored in the Redis per-project batch list.
#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct QueueItem {
    /// The request's path, e.g. `/create_provider`. Items queued by earlier
    /// versions also have its query string.
    pub endpoint: String,
    pub body: JsonValue,
    pub headers: HashMap<String, String>,
    /// The grant holding the write's `X-Git-Credentials`, which the worker
    /// restores when it replays it. Items queued without a grant store, or
    /// by earlier versions, have none, and their headers as they came.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub grant: Option<String>,
    /// The credentials taken out of `body` into grants, which the worker
    /// puts back when it replays it.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub stashed: Vec<Stashed>,
}

// ---------------------------------------------------------------------------
// Lua Scripts
// ---------------------------------------------------------------------------

/// Lua script for atomic enqueue.
///
/// KEYS[1] = per-project batch list key
/// KEYS[2] = batch ready sorted set key
/// ARGV[1] = serialised QueueItem JSON
/// ARGV[2] = batch window in seconds
///
/// Logic:
/// 1. RPUSH the item onto the per-project list.
/// 2. If this is the first item (list length == 1), record the deadline in the
///    ready set as `now + batch_window` so the worker knows when to drain.
const ENQUEUE_SCRIPT: &str = r#"
local list_key = KEYS[1]
local ready_key = KEYS[2]
local payload  = ARGV[1]
local window   = tonumber(ARGV[2])

redis.call('RPUSH', list_key, payload)
local len = redis.call('LLEN', list_key)
if len == 1 then
    local t = redis.call('TIME')
    local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
    local deadline = now + window
    redis.call('ZADD', ready_key, 'NX', deadline, list_key)
end
return len
"#;

/// Lua script for atomic queueid validation and increment.
///
/// KEYS[1] = queue key: "queue:{project_id}:{latest_commit}"
/// KEYS[2] = the branch's index of the commits that have a queue key
/// ARGV[1] = client's queueid (integer as string)
/// ARGV[2] = "queue:{project_id}:" prefix for checking newer commits
///
/// The queue key value is either:
///   - A plain integer queueid (e.g. "1")
///   - "{new_commit},{last_queueid}" after batch_patch commits, where
///     new_commit is this key's own commit if the batch committed nothing
///
/// Returns one of:
///   - "error" on conflict (stale queueid or newer patch in flight)
///   - "{new_queueid}" when incrementing on current commit
///   - "{new_commit},{new_queueid}" when a new commit was produced
///   - "failed:{status}:{queueid}" when the batch against this commit failed
///     and the client's queueid is one that batch covered (1 to its queueid)
const INC_QUEUEID_SCRIPT: &str = r#"
local queue_key = KEYS[1]
local index_key = KEYS[2]
local queueid = tonumber(ARGV[1])
local prefix = ARGV[2]
local ttl = tonumber(ARGV[3])

-- Every key this writes expires, or a project accumulates one per commit
-- ever written against it, forever. 0 disables.
--
-- The key's batch sets it again when it ends, so a key can live for almost
-- two ttls after this. The index keeps its commit for that long.
local function setk(key, value)
    local now = tonumber(redis.call('TIME')[1])
    redis.call('ZADD', index_key, now, string.sub(key, #prefix + 1))
    if ttl and ttl > 0 then
        redis.call('SET', key, value, 'EX', ttl)
        redis.call('ZREMRANGEBYSCORE', index_key, '-inf', now - 2 * ttl - 1)
        redis.call('EXPIRE', index_key, 2 * ttl + 1)
    else
        redis.call('SET', key, value)
        redis.call('PERSIST', index_key)
    end
end

local current = redis.call('GET', queue_key)
if not current then
    if queueid > 0 then
        -- previous patch in flight should have created the key
        return "error"
    end
    -- first patch: create and set to 1
    setk(queue_key, '1')
    return "1"
end

-- A failed batch left a sentinel "failed:{status}:{queueid}". Report it to
-- the writers whose queueids that batch covered. A failed batch leaves HEAD
-- where it was, so admit any other writer (0 after a reload or a reported
-- failure) by restarting the counter above the batch's queueid; otherwise
-- every write against HEAD is refused until the key expires. Must come
-- before the parse below, where tonumber() would return nil.
if string.sub(current, 1, 7) == 'failed:' then
    local failed_queueid = tonumber(string.match(current, '^failed:%d+:(%d+)$')) or 0
    if queueid > 0 and queueid <= failed_queueid then
        return current
    end
    local restarted = failed_queueid + 1
    setk(queue_key, tostring(restarted))
    return tostring(restarted)
end

-- parse current value: either "queueid" or "new_commit,last_queueid"
local new_commit = nil
local last_queueid = nil
local comma = string.find(current, ',')
if comma then
    new_commit = string.sub(current, 1, comma - 1)
    last_queueid = tonumber(string.sub(current, comma + 1))
else
    last_queueid = tonumber(current)
end

-- A batch that committed nothing records this key's own commit as the new
-- one. HEAD never moved, so no queueid is behind anything: the counter only
-- orders writes against a commit, and this batch produced none. Admit every
-- writer and collapse the value back to a counter -- there is nothing to
-- redirect to, and the newer_key lookup below resolves to this very key, so
-- otherwise every queueid conflicts against a commit nothing will move off.
-- Precedes the staleness test, which would reject the lower ones first.
if new_commit and new_commit == string.sub(queue_key, #prefix + 1) then
    -- resume above last_queueid, not at 1: readers still waiting on a
    -- queueid issued before the no-op batch would never be covered by
    -- a lower one and would poll until their deadline.
    local restarted = last_queueid + 1
    setk(queue_key, tostring(restarted))
    return tostring(restarted)
end

if last_queueid > queueid then
    -- there was a newer patch
    return "error"
end

if new_commit then
    -- batch_patch produced a new commit; check if there's already a newer queue
    local newer_key = prefix .. new_commit
    local newer = redis.call('GET', newer_key)
    if newer then
        -- there's already a newer patch in flight
        return "error"
    end
    -- start a new queue on the new commit
    setk(newer_key, '1')
    return new_commit .. ',1'
end

-- increment queueid on current commit
local new_queueid = redis.call('INCR', queue_key)
return tostring(new_queueid)
"#;

/// Maximum number of items to drain in a single LPOP call.
/// This is a safety cap; in practice batch lists are much shorter.
const DRAIN_BATCH_SIZE: usize = 1000;

/// Cap on the backend error body carried to the client, in bytes.
///
/// The body is a Python error response whose `details` is a full
/// traceback; generous enough to keep one whole, small enough that a
/// runaway stack cannot fill Redis or an SSE frame.
const MAX_ERROR_BODY: usize = 8 * 1024;

/// Cap on commits one `/queue_state` reports, so a project with a long
/// tail of base commits cannot make the endpoint unbounded.
const MAX_REPORTED_COMMITS: isize = 256;

/// Batches discarded since this process started; reported on the
/// warning [`mark_batch_failed`] emits.
static DISCARDED_BATCHES: AtomicU64 = AtomicU64::new(0);

// ---------------------------------------------------------------------------
// Enqueue
// ---------------------------------------------------------------------------

/// Marks a queue key whose batch the backend rejected.
///
/// The value is `failed:{status}:{queueid}`. It deliberately contains no
/// comma: [`check_export_queue`] splits on one to find a commit hash, so a
/// comma here would make a discarded write look like a new revision and
/// send `/export` after a commit that was never created.
const FAILED_SENTINEL_PREFIX: &str = "failed:";

fn failed_sentinel(status: u16, queueid: i64) -> String {
    format!("{FAILED_SENTINEL_PREFIX}{status}:{queueid}")
}

/// Parse `failed:{status}:{queueid}`, or `None` if this isn't a sentinel.
fn parse_failed_sentinel(value: &str) -> Option<(u16, i64)> {
    let rest = value.strip_prefix(FAILED_SENTINEL_PREFIX)?;
    let (status, queueid) = rest.split_once(':')?;
    // Do not extend this value with a third field: the queueid would
    // then parse as `"{queueid}:{extra}"`, fail, and become 0 here with
    // nothing reported anywhere. Carry anything further in its own key.
    Some((status.parse().ok()?, queueid.parse().unwrap_or(0)))
}

/// Result of `inc_queueid`: either a new queueid (with an optional new
/// commit hash), a conflict error, or a batch that failed.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum QueueIdResult {
    /// The queueid was incremented on the current commit.
    Ok { new_queueid: i64 },
    /// A new commit was produced by batch_patch; the client should use the
    /// new commit hash going forward.
    NewCommit {
        new_commit: String,
        new_queueid: i64,
    },
    /// Conflict: stale queueid or newer patch already in flight.
    Conflict,
    /// The batch queued against this commit was rejected by the backend and
    /// its writes were discarded. A later write against the same commit gets
    /// this if its queueid is one that batch covered; any other restarts
    /// the counter above it.
    Failed { status: u16, queueid: i64 },
}

/// Atomically validate and increment the queueid for a project+commit.
///
/// The queue key `queue:{project_id}:{latest_commit}` tracks the sequence
/// of patches against a given commit.  When `batch_patch` commits, the
/// Python server replaces the value with `"{new_commit},{queueid}"`.
/// (see _update_queue_key() in unfurl/server/endpoints.py)
pub async fn inc_queueid(
    conn: &mut redis::aio::MultiplexedConnection,
    config: &Config,
    project_id: &str,
    branch: &str,
    latest_commit: &str,
    queueid: i64,
) -> Result<QueueIdResult, redis::RedisError> {
    let queue_key = config.queue_entry_key(project_id, branch, latest_commit);
    let prefix = config.queue_entry_prefix(project_id, branch);

    let result: String = INC_QUEUEID
        .key(&queue_key)
        .key(config.queue_index_key(project_id, branch))
        .arg(queueid)
        .arg(&prefix)
        .arg(config.queue_key_ttl_secs)
        .invoke_async(conn)
        .await?;

    if result == "error" {
        return Ok(QueueIdResult::Conflict);
    }

    if let Some((status, failed_queueid)) = parse_failed_sentinel(&result) {
        return Ok(QueueIdResult::Failed {
            status,
            queueid: failed_queueid,
        });
    }

    if let Some((commit, qid_str)) = result.split_once(',') {
        let new_queueid = qid_str.parse::<i64>().unwrap_or(0);
        Ok(QueueIdResult::NewCommit {
            new_commit: commit.to_string(),
            new_queueid,
        })
    } else {
        let new_queueid = result.parse::<i64>().unwrap_or(0);
        Ok(QueueIdResult::Ok { new_queueid })
    }
}

/// Result of [`check_export_queue`]: either redirect the client to a
/// committed new commit, or tell them to retry because their queued
/// write hasn't been committed yet.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ExportQueueCheck {
    /// The queue key records a new commit produced by `batch_patch`,
    /// and the recorded `last_queueid` is at least as high as the
    /// client's `queueid`. The caller should treat this commit as the
    /// effective `latest_commit`. A batch that committed nothing records
    /// `latest_commit` itself, which resolves here to "proceed at it".
    UseNewCommit(String),
    /// The client's queued write hasn't been committed yet (either no
    /// commit recorded against `latest_commit`, or the recorded
    /// `last_queueid` is below the client's `queueid`). Caller should
    /// reply 503 with a Retry-After hint.
    Retry,
    /// The batch queued against this commit was rejected by the backend
    /// and its writes were discarded. Terminal: waiting cannot help.
    Failed { status: u16, queueid: i64 },
    /// Writes were queued against this commit after the caller's, and
    /// none of them has committed yet. The caller's view of the commit
    /// predates them: its own write is still pending, but it was composed
    /// without theirs and will be applied after them.
    ///
    /// `observed` is the counter's current value, which the caller needs
    /// to tell this from its own write advancing the counter.
    Superseded { observed: i64 },
}

/// Resolve whether an `/export` (or similar) request with a `queueid`
/// can proceed.
///
/// Reads the queue key `queue:{project_id}:{latest_commit}` and
/// interprets its value the same way `INC_QUEUEID_SCRIPT` does:
///   * Missing key → [`ExportQueueCheck::Retry`]
///   * `"N"` (no commit produced yet) → [`ExportQueueCheck::Retry`]
///   * `"{new_commit},{N}"` where `N >= request_queueid` →
///     [`ExportQueueCheck::UseNewCommit`] (`new_commit` is `latest_commit`
///     itself when the batch committed nothing)
///   * `"{new_commit},{N}"` where `N < request_queueid` →
///     [`ExportQueueCheck::Retry`] (more queued writes still pending)
///   * `failed:{status}:{queueid}` → [`ExportQueueCheck::Failed`]
///
/// The sentinel is checked before the comma split, which is what
/// distinguishes it from a commit hash. Reporting it here matters for
/// create-then-read: a client that writes once and then polls `/export`
/// never issues the second write that `inc_queueid` would fail, so
/// without this arm a discarded creation polls 503 to a timeout and the
/// UI reports success.
pub async fn check_export_queue(
    conn: &mut redis::aio::MultiplexedConnection,
    config: &Config,
    project_id: &str,
    branch: &str,
    latest_commit: &str,
    request_queueid: i64,
) -> Result<ExportQueueCheck, redis::RedisError> {
    let queue_key = config.queue_entry_key(project_id, branch, latest_commit);
    let val: Option<String> = conn.get(&queue_key).await?;
    Ok(classify_queue_value(val.as_deref(), request_queueid))
}

/// Interpret one queue key's value against a client's queueid, per the
/// table on [`check_export_queue`].
///
/// Split out so a batch of keys read in one `MGET` is classified the
/// same way a single `GET` is -- [`check_export_queues`] and
/// [`check_export_queue`] must not drift on what a sentinel means.
pub fn classify_queue_value(val: Option<&str>, request_queueid: i64) -> ExportQueueCheck {
    let Some(val) = val else {
        return ExportQueueCheck::Retry;
    };
    if let Some((status, queueid)) = parse_failed_sentinel(val) {
        return ExportQueueCheck::Failed { status, queueid };
    }
    let Some((new_commit, qid_str)) = val.split_once(',') else {
        // A bare counter: queued, nothing committed against it yet. A
        // value above the caller's says someone else queued after it.
        let counter: i64 = val.parse().unwrap_or(0);
        return if counter > request_queueid {
            ExportQueueCheck::Superseded { observed: counter }
        } else {
            ExportQueueCheck::Retry
        };
    };
    let last_queueid: i64 = qid_str.parse().unwrap_or(0);
    if last_queueid < request_queueid {
        return ExportQueueCheck::Retry;
    }
    ExportQueueCheck::UseNewCommit(new_commit.to_string())
}

/// [`check_export_queue`] for several `(latest_commit, queueid)` pairs
/// at once, in the order given.
///
/// One `MGET` rather than a `GET` per key: the subscription endpoint
/// re-reads its whole watch set on every poll, so the round trips --
/// not the key count -- are what its cost scales with.
pub async fn check_export_queues(
    conn: &mut redis::aio::MultiplexedConnection,
    config: &Config,
    project_id: &str,
    watches: &[Watch],
) -> Result<Vec<ExportQueueCheck>, redis::RedisError> {
    // `MGET` with no keys is an error, and an empty watch set is the
    // ordinary way a subscription ends.
    if watches.is_empty() {
        return Ok(Vec::new());
    }
    let keys: Vec<String> = watches
        .iter()
        .map(|w| config.queue_entry_key(project_id, &w.branch, &w.commit))
        .collect();
    let vals: Vec<Option<String>> = conn.mget(&keys).await?;
    Ok(watches
        .iter()
        .enumerate()
        .map(|(i, w)| classify_queue_value(vals.get(i).and_then(|v| v.as_deref()), w.queueid))
        .collect())
}

/// One write a subscription is waiting on.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Watch {
    /// Names the queue key along with the commit, and is echoed back in
    /// the event: a client stores a commit per branch, and the event
    /// arrives detached from the request that caused it.
    pub branch: String,
    pub commit: String,
    pub queueid: i64,
    /// Whether a supersession has already been reported for this watch.
    ///
    /// A superseded watch is kept rather than closed, because the batch
    /// holding its write can still fail and that failure reaches no other
    /// watch: every queueid below the counter is superseded, so a client
    /// that wrote first would otherwise be told only "recompose" and
    /// never that its write was lost. The flag is what stops the same
    /// supersession being re-sent on every poll.
    pub superseded_reported: bool,
}

/// Report whether the queue for `(project_id, branch)` is busy: either
/// the per-project batch list contains an item targeting this branch,
/// or `run_worker` currently holds the project's batch lock (which it
/// keeps from before its `LPOP` drain through the last `/batch_patch`
/// forward to Python — so this catches the window where items have
/// been popped from the list but Python hasn't yet committed them).
///
/// Caveat: the lock has a TTL of `proxy_timeout_secs`; a Python commit
/// that exceeds that window can let this check fall through to
/// "not busy" while a batch is still being applied. That's a
/// pre-existing assumption of the batch lock, not introduced here.
pub async fn has_pending_writes(
    conn: &mut redis::aio::MultiplexedConnection,
    config: &Config,
    project_id: &str,
    branch: &str,
) -> Result<bool, redis::RedisError> {
    let list_key = config.batch_list_key(project_id);
    let lock_key = format!("{}{}", config.batch_lock_prefix(), list_key);

    let locked: Option<String> = conn.get(&lock_key).await?;
    if locked.is_some() {
        return Ok(true);
    }

    let items: Vec<String> = redis::cmd("LRANGE")
        .arg(&list_key)
        .arg(0)
        .arg(-1)
        .query_async(conn)
        .await?;
    for raw in items {
        if let Ok(item) = serde_json::from_str::<QueueItem>(&raw) {
            // `handle_write` rejects a body with no branch, so only an item
            // queued before that check can lack one. Treat it as its own
            // (empty) branch rather than claiming it belongs to `main`.
            let item_branch = item
                .body
                .get("branch")
                .and_then(|v| v.as_str())
                .unwrap_or_default();
            if item_branch == branch {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

/// Force the batch worker to drain a project's pending queue on its
/// next poll, by lowering its `batch_ready` deadline to "now".
///
/// Uses `ZADD <ready_key> XX <now> <list_key>`: the `XX` flag means
/// "only update if the member already exists", so this is a no-op
/// when no work is queued (avoids creating a phantom entry that the
/// worker would otherwise pick up and try to drain).
///
/// Used by the `/export` and `/types` wait-and-proxy path: when a
/// client's request can only be satisfied after the in-flight batch
/// commits, we'd rather collapse the remainder of the batch window
/// than make the client poll on a 503.  The worker still owns the
/// commit itself; this just expedites when it runs.
pub async fn kick_worker(
    conn: &mut redis::aio::MultiplexedConnection,
    config: &Config,
    project_id: &str,
) -> Result<(), redis::RedisError> {
    let list_key = config.batch_list_key(project_id);
    let ready_key = config.batch_ready_set_key();
    let now = get_redis_time(conn).await.ok_or_else(|| {
        redis::RedisError::from((redis::ErrorKind::ResponseError, "Redis TIME failed"))
    })?;
    let _: redis::Value = redis::cmd("ZADD")
        .arg(&ready_key)
        .arg("XX")
        .arg(now)
        .arg(&list_key)
        .query_async(conn)
        .await?;
    Ok(())
}

/// Push a write request onto the per-project batch list and register the
/// batch deadline in the ready set (atomically via Lua).
pub async fn enqueue(
    conn: &mut redis::aio::MultiplexedConnection,
    config: &Config,
    project_id: &str,
    item: &QueueItem,
) -> Result<(), redis::RedisError> {
    let list_key = config.batch_list_key(project_id);
    let ready_key = config.batch_ready_set_key();
    let payload = serde_json::to_string(item).unwrap_or_default();

    ENQUEUE
        .key(list_key)
        .key(ready_key)
        .arg(payload)
        .arg(config.batch_window_secs)
        .invoke_async::<i64>(conn)
        .await?;
    Ok(())
}

// ---------------------------------------------------------------------------
// Partitioning
// ---------------------------------------------------------------------------

/// Grouping key: requests sharing the same `(project_id, branch)` are
/// sent together in one `/batch_patch` call so the Python backend can
/// apply them in order and push once.  Requests against different
/// `latest_commit` values for the same branch are merged into a single
/// batch; the last queued request's `latest_commit` and `queueid` are
/// used as the batch's top-level values.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
struct PartitionKey {
    project_id: String,
    branch: String,
}

/// A single request entry inside a batch, preserving the original endpoint
/// and body so the Python backend can dispatch each one in order.
#[derive(Debug, Serialize)]
struct BatchRequest {
    /// Endpoint path without leading `/` (e.g. `"create_provider"`).
    endpoint: String,
    /// The request's `X-Unfurl-User`, the author of its commit: a batch's
    /// own headers are its first request's.
    author: Option<String>,
    /// The original request body, less any `author` of the client's own.
    #[serde(flatten)]
    body: JsonValue,
    /// The credentials taken out of `body`, to put back before it's sent.
    #[serde(skip)]
    stashed: Vec<Stashed>,
}

/// A partitioned batch ready to be posted to `/batch_patch`.
#[derive(Debug, Serialize)]
struct PartitionedBatch {
    /// The last queued request's `latest_commit` — Python applies the
    /// batch against this revision and updates the queue key from it.
    latest_commit: String,
    branch: String,
    /// The individual requests in submission order.
    requests: Vec<BatchRequest>,
    /// The last queued request's `queueid` — Python uses this to
    /// update the queue key after committing.
    #[serde(skip_serializing_if = "Option::is_none")]
    queueid: Option<i64>,
}

/// Record a failed batch against every commit its requests were queued
/// against, so the next `inc_queueid` for any of them reports it.
///
/// Python's success path updates the key for *each* distinct
/// `latest_commit` in the batch (see `_update_queue_key` callers in
/// `unfurl/server/endpoints.py`); mirror that, or a client sitting on one
/// of the other commits never learns its write was dropped.
///
/// Best-effort: a Redis error here is logged, not propagated. The batch is
/// already lost and the lock still needs releasing.
///
/// The warning carries `discarded_total`, a process-lifetime count, so
/// dropped batches can be alerted on from the logs. There is no metrics
/// exporter in this server to publish a real counter to.
async fn mark_batch_failed(
    conn: &mut redis::aio::MultiplexedConnection,
    config: &Config,
    project_id: &str,
    batch: &PartitionedBatch,
    status: u16,
    body: &str,
) {
    let value = failed_sentinel(status, batch.queueid.unwrap_or(0));
    let error_body = batch_error_payload(status, body).to_string();
    let mut commits: Vec<&str> = vec![batch.latest_commit.as_str()];
    for req in &batch.requests {
        if let Some(lc) = req.body.get("latest_commit").and_then(|v| v.as_str()) {
            if !lc.is_empty() && !commits.contains(&lc) {
                commits.push(lc);
            }
        }
    }
    let discarded_total = DISCARDED_BATCHES.fetch_add(1, Ordering::Relaxed) + 1;
    for commit in commits {
        if commit.is_empty() {
            continue;
        }
        let key = config.queue_entry_key(project_id, &batch.branch, commit);
        let ttl = config.queue_key_ttl_secs;
        // Written before the sentinel, because a reader that sees the
        // sentinel goes looking for this and the other order would race.
        let error_key = config.queue_error_key(project_id, &batch.branch, commit);
        let _: Result<(), _> = if ttl > 0 {
            conn.set_ex(&error_key, &error_body, ttl).await
        } else {
            conn.set(&error_key, &error_body).await
        };
        let res: Result<(), _> = if ttl > 0 {
            conn.set_ex(&key, &value, ttl).await
        } else {
            conn.set(&key, &value).await
        };
        match res {
            Ok(()) => tracing::warn!(
                project_id,
                status,
                queue_key = %key,
                requests = batch.requests.len(),
                discarded_total,
                "discarded a queued batch: the backend rejected it"
            ),
            Err(e) => tracing::error!(
                project_id,
                queue_key = %key,
                "failed to mark queue key failed: {}",
                e
            ),
        }
    }
}

/// The backend's error body, as the event will carry it.
///
/// Parsed as the `{code, message, details}` `create_error_response`
/// produces; anything else -- an HTML 502 from something in front of
/// Python, an empty body -- becomes a `message`, so the client always
/// has one field to show.
///
/// `details` is a Python traceback and is forwarded whole: it is what
/// makes a discarded batch diagnosable from the browser rather than only
/// from the server log. Truncated at [`MAX_ERROR_BODY`].
fn batch_error_payload(status: u16, body: &str) -> JsonValue {
    let body = if body.len() > MAX_ERROR_BODY {
        let mut end = MAX_ERROR_BODY;
        while !body.is_char_boundary(end) {
            end -= 1;
        }
        format!("{}... [truncated]", &body[..end])
    } else {
        body.to_string()
    };
    match serde_json::from_str::<JsonValue>(&body) {
        Ok(JsonValue::Object(mut map)) => {
            map.insert("status".to_string(), JsonValue::from(status));
            JsonValue::Object(map)
        }
        _ => json!({ "status": status, "message": body }),
    }
}

/// The stored error body for a discarded batch, or `None` when there
/// isn't one -- a sentinel written before this key existed, or one whose
/// error expired first.
pub async fn read_batch_error(
    conn: &mut redis::aio::MultiplexedConnection,
    config: &Config,
    project_id: &str,
    branch: &str,
    commit: &str,
) -> Option<JsonValue> {
    let key = config.queue_error_key(project_id, branch, commit);
    let raw: Option<String> = conn.get(&key).await.ok()?;
    serde_json::from_str(&raw?).ok()
}

/// A branch's head as last reported to the backend, for each watch, in
/// the order given.
///
/// `None` where the key is absent: nothing has been reported on that
/// branch inside the key's lifetime, so there is nothing to report
/// movement against.
pub async fn read_branch_heads(
    conn: &mut redis::aio::MultiplexedConnection,
    config: &Config,
    project_id: &str,
    branches: &[String],
) -> Result<Vec<Option<String>>, redis::RedisError> {
    if branches.is_empty() {
        return Ok(Vec::new());
    }
    let keys: Vec<String> = branches
        .iter()
        .map(|b| config.head_key(project_id, b))
        .collect();
    conn.mget(&keys).await
}

/// What became of pushing each watch's `(branch, commit)`, a cloudmap
/// commit, as the background push records it (`Config::push_key`), in the
/// order given; `None` where nothing is recorded, which is so for any
/// commit not committed by this server's cloudmap writes.
pub async fn read_push_outcomes(
    conn: &mut redis::aio::MultiplexedConnection,
    config: &Config,
    project_id: &str,
    watches: &[(String, String)],
) -> Result<Vec<Option<JsonValue>>, redis::RedisError> {
    if watches.is_empty() {
        return Ok(Vec::new());
    }
    let keys: Vec<String> = watches
        .iter()
        .map(|(branch, commit)| config.push_key(project_id, branch, commit))
        .collect();
    let raw: Vec<Option<String>> = conn.mget(&keys).await?;
    Ok(raw
        .into_iter()
        .map(|r| r.and_then(|r| serde_json::from_str(&r).ok()))
        .collect())
}

/// The queueid a raw queue value records, whatever its shape.
pub fn recorded_queueid(raw: &str) -> i64 {
    match raw.split_once(',') {
        Some((_, qid)) => qid.parse().unwrap_or(0),
        None => raw.parse().unwrap_or(0),
    }
}

/// Every base commit with a live queue key on `(project_id, branch)`,
/// paired with the key's raw value: the [`MAX_REPORTED_COMMITS`] last
/// queued against, from the branch's [`Config::queue_index_key`].
pub async fn read_branch_queue(
    conn: &mut redis::aio::MultiplexedConnection,
    config: &Config,
    project_id: &str,
    branch: &str,
) -> Result<Vec<(String, String)>, redis::RedisError> {
    let index = config.queue_index_key(project_id, branch);
    let commits: Vec<String> = conn.zrevrange(&index, 0, MAX_REPORTED_COMMITS - 1).await?;
    if commits.is_empty() {
        return Ok(Vec::new());
    }
    let keys: Vec<String> = commits
        .iter()
        .map(|commit| config.queue_entry_key(project_id, branch, commit))
        .collect();
    let vals: Vec<Option<String>> = conn.mget(&keys).await?;
    // a commit outlives its key in the index
    Ok(commits
        .into_iter()
        .zip(vals)
        .filter_map(|(commit, val)| Some((commit, val?)))
        .collect())
}

/// Extract the endpoint name from a full path+query string.
/// `/create_provider?auth_project=foo` → `create_provider`.
fn endpoint_name(endpoint: &str) -> &str {
    let path = endpoint.split('?').next().unwrap_or(endpoint);
    path.strip_prefix('/').unwrap_or(path)
}

/// Parse a `queueid` field from a request body.
fn extract_queueid(body: &JsonValue) -> Option<i64> {
    body.get("queueid").and_then(|v| v.as_i64())
}

/// Partition a list of queue items by `(project_id, branch)`. Items
/// within each partition preserve their original order. The batch's
/// `latest_commit` and `queueid` are taken from the last queued request
/// in the partition.
fn consolidate(project_id: &str, items: Vec<QueueItem>) -> Vec<(PartitionedBatch, Replayed)> {
    // Preserve insertion order with a Vec of (key, batch, headers and grant).
    let mut groups: Vec<(PartitionKey, PartitionedBatch, Replayed)> = Vec::new();

    for item in items {
        let body = &item.body;
        let key = PartitionKey {
            project_id: project_id.to_string(),
            // as in `has_pending_for_branch`: a body without a branch predates
            // the check in `handle_write`, and python rejects it rather than
            // applying it to `main`, so don't relabel it as `main` here either
            branch: body
                .get("branch")
                .and_then(|v| v.as_str())
                .unwrap_or_default()
                .to_string(),
        };

        let latest_commit = body
            .get("latest_commit")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let queueid = extract_queueid(body);

        let mut body = body.clone();
        if let Some(fields) = body.as_object_mut() {
            fields.remove("author");
        }
        let req = BatchRequest {
            endpoint: endpoint_name(&item.endpoint).to_string(),
            author: item.headers.get("x-unfurl-user").cloned(),
            body,
            stashed: item.stashed,
        };

        if let Some(idx) = groups.iter().position(|(k, _, _)| k == &key) {
            let batch = &mut groups[idx].1;
            batch.requests.push(req);
            batch.latest_commit = latest_commit;
            batch.queueid = queueid;
        } else {
            let batch = PartitionedBatch {
                latest_commit,
                branch: key.branch.clone(),
                requests: vec![req],
                queueid,
            };
            groups.push((
                key,
                batch,
                Replayed {
                    headers: item.headers,
                    grant: item.grant,
                },
            ));
        }
    }

    groups.into_iter().map(|(_, b, h)| (b, h)).collect()
}

// ---------------------------------------------------------------------------
// Worker
// ---------------------------------------------------------------------------

/// Background worker: polls the ready set for projects whose batch window
/// has expired, drains their items atomically, consolidates, and forwards
/// merged batches to the Python backend.
pub async fn run_worker(
    mut conn: redis::aio::MultiplexedConnection,
    config: Config,
    backend_url: String,
    client: Client,
    grants: Option<Arc<GrantStore>>,
) {
    let replay = Replay {
        config: &config,
        backend_url: &backend_url,
        client: &client,
        grants: grants.as_deref(),
    };
    let ready_key = config.batch_ready_set_key();
    let lock_prefix = config.batch_lock_prefix();
    let poll_interval = std::time::Duration::from_secs_f64(config.worker_poll_interval_secs);

    tracing::debug!(
        "batch worker started (window={}s, poll={}ms, ready_set={})",
        config.batch_window_secs,
        poll_interval.as_millis(),
        ready_key,
    );

    loop {
        // Poll for projects whose deadline has passed.
        // ZRANGEBYSCORE ready_key -inf <now>
        let now: f64 = match get_redis_time(&mut conn).await {
            Some(t) => t,
            None => {
                tokio::time::sleep(poll_interval).await;
                continue;
            }
        };

        let ready_keys: Vec<String> = match redis::cmd("ZRANGE")
            .arg(&ready_key)
            .arg("-inf")
            .arg(now)
            .arg("BYSCORE")
            .query_async(&mut conn)
            .await
        {
            Ok(keys) => keys,
            Err(e) => {
                tracing::error!(
                    "ZRANGE BYSCORE error: {}, retrying in {}ms",
                    e,
                    poll_interval.as_millis()
                );
                tokio::time::sleep(poll_interval).await;
                continue;
            }
        };

        if ready_keys.is_empty() {
            // Nothing ready yet; sleep briefly and poll again.
            tokio::time::sleep(poll_interval).await;
            continue;
        }

        for list_key in &ready_keys {
            // Try to acquire a distributed lock so only one worker processes
            // this project's batch.
            let lock_key = format!("{}{}", lock_prefix, list_key);
            let acquired: bool = matches!(
                redis::cmd("SET")
                    .arg(&lock_key)
                    .arg("1")
                    .arg("NX")
                    .arg("EX")
                    .arg(config.proxy_timeout_secs)
                    .query_async(&mut conn)
                    .await,
                Ok(Some(redis::Value::Okay)) | Ok(Some(_))
            );
            if !acquired {
                continue; // another worker is handling this batch
            }

            // Remove from ready set first to prevent duplicate processing.
            let _: Result<i64, _> = conn.zrem(&ready_key, list_key).await;

            // Drain all items from the list using LPOP with a count argument
            // (available since Redis 6.2).  This pops up to DRAIN_BATCH_SIZE
            // items atomically in a single round-trip.
            let raw_items: Vec<String> = match redis::cmd("LPOP")
                .arg(list_key)
                .arg(DRAIN_BATCH_SIZE)
                .query_async(&mut conn)
                .await
            {
                Ok(items) => items,
                Err(e) => {
                    tracing::error!("LPOP drain error for {}: {}", list_key, e);
                    let _: Result<(), _> = conn.del(&lock_key).await;
                    continue;
                }
            };

            if raw_items.is_empty() {
                let _: Result<(), _> = conn.del(&lock_key).await;
                continue;
            }

            tracing::debug!("draining {} items from batch {}", raw_items.len(), list_key);

            let items: Vec<QueueItem> = raw_items
                .iter()
                .filter_map(|s| match serde_json::from_str(s) {
                    Ok(item) => Some(item),
                    Err(e) => {
                        tracing::error!("failed to parse queue item: {} -- {}", e, s);
                        None
                    }
                })
                .collect();

            // Extract project_id from the list_key (format: prefix + "batch:" + project_id).
            let project_id = list_key
                .rsplit_once("batch:")
                .map(|(_, pid)| pid)
                .unwrap_or("");

            let batches = consolidate(project_id, items);

            for (batch, replayed) in batches {
                replay.forward(&mut conn, project_id, batch, replayed).await;
            }

            // Release the lock.
            let _: Result<(), _> = conn.del(&lock_key).await;
        }
    }
}

/// The headers and grant a batch is replayed with: its first item's.
#[derive(Debug, Clone, Default, PartialEq)]
struct Replayed {
    headers: HashMap<String, String>,
    grant: Option<String>,
}

/// What the worker needs to send a batch on to Python.
struct Replay<'a> {
    config: &'a Config,
    backend_url: &'a str,
    client: &'a Client,
    grants: Option<&'a GrantStore>,
}

impl Replay<'_> {
    /// Send `batch` to Python's `batch_patch`, with the credentials of its
    /// grant restored; record its failure if it isn't applied.
    async fn forward(
        &self,
        conn: &mut redis::aio::MultiplexedConnection,
        project_id: &str,
        mut batch: PartitionedBatch,
        replayed: Replayed,
    ) {
        let restored = match self.restore(replayed).await {
            Ok(headers) => self.restore_bodies(&mut batch).await.map(|()| headers),
            Err(reason) => Err(reason),
        };
        let headers = match restored {
            Ok(headers) => headers,
            Err(reason) => {
                tracing::error!(project = project_id, "{}", reason);
                mark_batch_failed(conn, self.config, project_id, &batch, 401, &reason).await;
                return;
            }
        };
        let batch = &batch;
        let url = format!(
            "{}/batch_patch?auth_project={}",
            self.backend_url,
            urlencoding::encode(project_id)
        );
        tracing::debug!(
            "forwarding batch to {} (requests={})",
            url,
            batch.requests.len()
        );
        let mut builder = self.client.post(&url);
        for (k, v) in &headers {
            builder = builder.header(k.as_str(), v.as_str());
        }
        if !self.config.secret.is_empty() {
            builder = builder.bearer_auth(&self.config.secret);
        }
        builder = builder.json(batch);

        // The items were LPOP'd before this call, so a failure here
        // has already destroyed the patches. Record it against the
        // queue key -- python only writes that key on success, so
        // without this the key keeps the pre-batch queueid forever
        // and the client's next write is told everything is fine.
        let (status, body) = match builder.send().await {
            Ok(resp) if resp.status().is_success() => return,
            Ok(resp) => {
                let status = resp.status().as_u16();
                (status, resp.text().await.unwrap_or_default())
            }
            // No response to report, so use the status that says
            // exactly that: the proxy could not reach upstream.
            Err(e) => (502, format!("could not reach the backend: {e}")),
        };
        tracing::error!(
            "batch_patch failed with {} (project={}): {}",
            status,
            project_id,
            body
        );
        mark_batch_failed(conn, self.config, project_id, batch, status, &body).await;
    }

    /// Put back the credentials taken out of `batch`'s requests' bodies.
    async fn restore_bodies(&self, batch: &mut PartitionedBatch) -> Result<(), String> {
        for request in &mut batch.requests {
            if request.stashed.is_empty() {
                continue;
            }
            let store = self
                .grants
                .ok_or("no grant store to read a write's credentials with")?;
            stash::restore(store, &mut request.body, &request.stashed).await?;
        }
        Ok(())
    }

    /// `replayed`'s headers, with `X-Git-Credentials` back from its grant.
    async fn restore(&self, replayed: Replayed) -> Result<HashMap<String, String>, String> {
        let mut headers = replayed.headers;
        let Some(id) = replayed.grant else {
            return Ok(headers);
        };
        let store = self
            .grants
            .ok_or(format!("no grant store to read grant {id} with"))?;
        match store.token(&id).await {
            Ok(Some(credentials)) => {
                headers.insert("x-git-credentials".into(), credentials);
                Ok(headers)
            }
            Ok(None) => Err(format!(
                "the credentials for this write (grant {id}) have expired; send it again"
            )),
            Err(e) => Err(format!("couldn't read grant {id}: {e}")),
        }
    }
}

/// Get the current time from Redis (consistent across instances).
pub(crate) async fn get_redis_time(conn: &mut redis::aio::MultiplexedConnection) -> Option<f64> {
    let result: Result<(i64, i64), _> = redis::cmd("TIME").query_async(conn).await;
    match result {
        Ok((secs, micros)) => Some(secs as f64 + micros as f64 / 1_000_000.0),
        Err(e) => {
            tracing::error!("Redis TIME error: {}", e);
            None
        }
    }
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// Each request in a batch carries its own author, and a client can't
    /// name one in its body.
    #[test]
    fn each_batched_request_carries_its_own_author() {
        let item = |user: Option<&str>, body: JsonValue| QueueItem {
            endpoint: "/update_ensemble".into(),
            body,
            headers: user
                .map(|u| HashMap::from([("x-unfurl-user".to_string(), u.to_string())]))
                .unwrap_or_default(),
            grant: None,
            stashed: Vec::new(),
        };
        let body = json!({"branch": "main", "latest_commit": "c1", "patch": []});
        let mut spoofed = body.clone();
        spoofed["author"] = json!("Mallory <m@example.com>");
        let items = vec![
            item(Some("Alice <a@example.com>"), body.clone()),
            item(Some("Bob <b@example.com>"), spoofed.clone()),
            item(None, spoofed),
        ];
        let batches = consolidate("p", items);
        assert_eq!(batches.len(), 1);
        let sent = serde_json::to_value(&batches[0].0).unwrap();
        let authors: Vec<&JsonValue> = sent["requests"]
            .as_array()
            .unwrap()
            .iter()
            .map(|r| &r["author"])
            .collect();
        assert_eq!(
            authors,
            [
                &json!("Alice <a@example.com>"),
                &json!("Bob <b@example.com>"),
                &JsonValue::Null
            ]
        );
    }

    #[test]
    fn test_consolidate_single_item() {
        let items = vec![QueueItem {
            endpoint: "/create_provider?auth_project=proj1".into(),
            body: json!({
                "patch": [{"__typename": "ResourceTemplate", "name": "t1"}],
                "commit_msg": "add provider",
                "branch": "main",
                "latest_commit": "abc123",
                "queueid": 1,
                "deployment_path": "deploy1",
                "environment": "prod",
            }),
            headers: HashMap::new(),
            grant: None,
            stashed: Vec::new(),
        }];

        let batches = consolidate("proj1", items);
        assert_eq!(batches.len(), 1);
        let (batch, _) = &batches[0];
        assert_eq!(batch.requests.len(), 1);
        assert_eq!(batch.requests[0].endpoint, "create_provider");
        assert_eq!(batch.branch, "main");
        assert_eq!(batch.latest_commit, "abc123");
        assert_eq!(batch.queueid, Some(1));
    }

    #[test]
    fn test_consolidate_groups_same_branch_commit() {
        let items = vec![
            QueueItem {
                endpoint: "/create_provider?auth_project=proj1".into(),
                body: json!({
                    "patch": [{"__typename": "A"}],
                    "commit_msg": "msg1",
                    "branch": "main",
                    "latest_commit": "abc",
                    "queueid": 1,
                    "deployment_path": "d1",
                }),
                headers: HashMap::new(),
                grant: None,
                stashed: Vec::new(),
            },
            QueueItem {
                endpoint: "/delete_deployment?auth_project=proj1".into(),
                body: json!({
                    "patch": [{"__typename": "B"}],
                    "commit_msg": "msg2",
                    "branch": "main",
                    "latest_commit": "abc",
                    "queueid": 2,
                }),
                headers: HashMap::new(),
                grant: None,
                stashed: Vec::new(),
            },
        ];

        let batches = consolidate("proj1", items);
        assert_eq!(batches.len(), 1);
        let (batch, _) = &batches[0];
        assert_eq!(batch.requests.len(), 2);
        // Order preserved.
        assert_eq!(batch.requests[0].endpoint, "create_provider");
        assert_eq!(batch.requests[1].endpoint, "delete_deployment");
        // Last request's latest_commit and queueid surface at the top level.
        assert_eq!(batch.latest_commit, "abc");
        assert_eq!(batch.queueid, Some(2));
    }

    #[test]
    fn test_consolidate_groups_different_commits_same_branch() {
        // Same branch, different latest_commit values now end up in the
        // same partition; the last queued request's commit/queueid wins.
        let items = vec![
            QueueItem {
                endpoint: "/update_ensemble?auth_project=proj1".into(),
                body: json!({
                    "patch": [{"a": 1}],
                    "branch": "main",
                    "latest_commit": "abc",
                    "queueid": 1,
                }),
                headers: HashMap::new(),
                grant: None,
                stashed: Vec::new(),
            },
            QueueItem {
                endpoint: "/update_ensemble?auth_project=proj1".into(),
                body: json!({
                    "patch": [{"b": 2}],
                    "branch": "main",
                    "latest_commit": "def",
                    "queueid": 1,
                }),
                headers: HashMap::new(),
                grant: None,
                stashed: Vec::new(),
            },
        ];

        let batches = consolidate("proj1", items);
        assert_eq!(batches.len(), 1);
        let (batch, _) = &batches[0];
        assert_eq!(batch.requests.len(), 2);
        assert_eq!(batch.latest_commit, "def");
        assert_eq!(batch.queueid, Some(1));
    }

    #[test]
    fn test_consolidate_different_branches() {
        let items = vec![
            QueueItem {
                endpoint: "/update_ensemble?auth_project=proj1".into(),
                body: json!({
                    "patch": [{"a": 1}],
                    "branch": "main",
                    "latest_commit": "abc",
                    "queueid": 1,
                }),
                headers: HashMap::new(),
                grant: None,
                stashed: Vec::new(),
            },
            QueueItem {
                endpoint: "/update_ensemble?auth_project=proj1".into(),
                body: json!({
                    "patch": [{"b": 2}],
                    "branch": "dev",
                    "latest_commit": "abc",
                    "queueid": 1,
                }),
                headers: HashMap::new(),
                grant: None,
                stashed: Vec::new(),
            },
        ];

        let batches = consolidate("proj1", items);
        assert_eq!(batches.len(), 2);
    }

    #[test]
    fn test_consolidate_preserves_order() {
        let items = vec![
            QueueItem {
                endpoint: "/create_provider?auth_project=proj1".into(),
                body: json!({
                    "patch": [{"__typename": "A"}],
                    "branch": "main",
                    "latest_commit": "abc",
                    "queueid": 1,
                    "deployment_path": "environments/gcp/primary_provider",
                }),
                headers: HashMap::new(),
                grant: None,
                stashed: Vec::new(),
            },
            QueueItem {
                endpoint: "/update_environment?auth_project=proj1".into(),
                body: json!({
                    "patch": [{"__typename": "B"}],
                    "branch": "main",
                    "latest_commit": "abc",
                    "queueid": 2,
                }),
                headers: HashMap::new(),
                grant: None,
                stashed: Vec::new(),
            },
            QueueItem {
                endpoint: "/delete_deployment?auth_project=proj1".into(),
                body: json!({
                    "patch": [{"__typename": "C"}],
                    "branch": "main",
                    "latest_commit": "abc",
                    "queueid": 3,
                }),
                headers: HashMap::new(),
                grant: None,
                stashed: Vec::new(),
            },
        ];

        let batches = consolidate("proj1", items);
        assert_eq!(batches.len(), 1);
        let (batch, _) = &batches[0];
        assert_eq!(batch.requests.len(), 3);
        assert_eq!(batch.requests[0].endpoint, "create_provider");
        assert_eq!(batch.requests[1].endpoint, "update_environment");
        assert_eq!(batch.requests[2].endpoint, "delete_deployment");
        assert_eq!(batch.queueid, Some(3));
    }

    #[test]
    fn test_endpoint_name() {
        assert_eq!(endpoint_name("/create_ensemble"), "create_ensemble");
        assert_eq!(
            endpoint_name("/create_provider?auth_project=x"),
            "create_provider"
        );
        assert_eq!(endpoint_name("/delete_deployment?a=b"), "delete_deployment");
        assert_eq!(endpoint_name("/update_ensemble"), "update_ensemble");
    }
}
