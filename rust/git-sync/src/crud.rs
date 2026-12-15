// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! The record CRUD primitives behind [`crate::SyncedRepo`]'s public
//! writes, and the batch driver over them.
//!
//! A write goes into the worktree's draft as a new version (§4.2, C.9).
//! Each draws its version first, which takes the family's counter lock,
//! so nothing can move the rows it looks up before it writes: the
//! optimistic-concurrency check on that lookup is the whole guard. On any
//! error -- an [`crate::Error::Conflict`] included -- the transaction is
//! dropped without commit, so it rolls back.

use crate::commit::CommitId;
use crate::db::store::{Filter, Scope, Store};
use crate::db::tables::{At, Place, RecordRow};
use crate::error::{Error, Result};
use crate::format::FormatRegistry;
use crate::model::{Applied, BatchOp, BatchOutcome, Failed, Record, TxnMeta, WriteOutcome};
use crate::owned::{Owners, Route};
use crate::segments::{Draft, Origin, Value};
use crate::sync::CommitRef;

/// What the write path needs of the worktree it writes in.
#[derive(Clone, Copy)]
pub(crate) struct Writer<'a> {
    pub(crate) worktree_id: i64,
    pub(crate) family_id: i64,
    pub(crate) formats: &'a FormatRegistry,
    /// The only files it may write, when the handle was opened scoped.
    pub(crate) scope: Option<&'a crate::scope::Scope>,
}

impl Writer<'_> {
    /// Refuse a write to `file_path` when it's outside the scope.
    fn check_scope(&self, file_path: &str) -> Result<()> {
        match self.scope {
            Some(scope) if !scope.requests(file_path) => Err(Error::OutOfScope {
                file_path: file_path.to_string(),
                within: "the pathspecs this handle was opened with".into(),
            }),
            _ => Ok(()),
        }
    }

    /// This writer, writing in worktree `owner`'s draft, under the prefix
    /// `owner` owns, which no pathspecs of its own narrow.
    fn for_owner(&self, owner: i64) -> Self {
        Writer {
            worktree_id: owner,
            scope: None,
            ..*self
        }
    }
}

/// Where a CRUD write lands, before the file path is resolved.
///
/// Grouped for the reason [`crate::db::RecordId`] is -- `path` and `key`
/// are adjacent `&str`s a positional call site could transpose -- but
/// `file_path` is optional here because the caller may leave it to the
/// existing record's file or the worktree default, and the resolution is
/// what these functions do first.
#[derive(Clone, Copy)]
pub(crate) struct WriteTarget<'a> {
    pub(crate) file_path: Option<&'a str>,
    pub(crate) path: &'a str,
    pub(crate) key: &'a str,
}

pub(crate) fn enforce_conflict(
    file_path: &str,
    path: &str,
    expected: &CommitRef,
    existing_record_commit: Option<&CommitId>,
    existing_record_version: Option<i64>,
    record_present: bool,
) -> Result<()> {
    match expected {
        CommitRef::Pending(expected_version) => {
            // The record must exist and its `version` must be <=
            // `expected_version`. Versions are monotonic per record
            // (writes always bump), so `record.version > expected`
            // means someone rewrote the row after the client's last
            // observation — that's the conflict signal. `<=` covers
            // both the unchanged case (`==`) and the case where the
            // client is holding a queueid from a *later* batch in
            // which this particular row wasn't touched.
            //
            // The `commit_id` doesn't matter — a `Pending(v)` token
            // remains valid after `commit_repository` folds the draft
            // (a fold keeps versions).
            if record_present && existing_record_version.is_some_and(|v| v <= *expected_version) {
                Ok(())
            } else {
                Err(Error::Conflict {
                    file_path: file_path.to_string(),
                    path: path.to_string(),
                    expected: expected.clone(),
                    actual: existing_record_commit
                        .filter(|c| c.is_commit())
                        .map(CommitId::to_string),
                })
            }
        }
        CommitRef::Absent if !record_present => Ok(()),
        CommitRef::Absent => Err(Error::Conflict {
            file_path: file_path.to_string(),
            path: path.to_string(),
            expected: expected.clone(),
            actual: existing_record_commit
                .filter(|c| c.is_commit())
                .map(CommitId::to_string),
        }),
        CommitRef::Commit(expected_oid) => {
            // Oid token requires an existing record at the given key,
            // and its commit_id must match.
            match existing_record_commit {
                // the client's token is its text, compared as such
                Some(actual) if actual.to_string() == *expected_oid => Ok(()),
                actual => Err(Error::Conflict {
                    file_path: file_path.to_string(),
                    path: path.to_string(),
                    expected: expected.clone(),
                    actual: actual.filter(|c| c.is_commit()).map(CommitId::to_string),
                }),
            }
        }
    }
}

/// Which of the CRUD writes this is: what it requires of the record
/// already there.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Kind {
    Create,
    Update,
    Upsert,
    Delete,
}

/// One CRUD write, as the caller asked for it.
struct Request<'a> {
    kind: Kind,
    at: WriteTarget<'a>,
    /// The value to write; `None` for a delete.
    json: Option<serde_json::Value>,
    expected: Option<&'a CommitRef>,
    /// Drop the key's conflict row too.
    resolve: bool,
    /// Check the value with [`crate::DataFormat::validate_record`].
    validate: bool,
}

/// The live one of `rows`, at `(path, key)` in `file_path` or, with none
/// named, in any file: [`Error::Ambiguous`] where that's more than one.
fn only_live(
    rows: Vec<RecordRow>,
    file_path: Option<&str>,
    path: &str,
    key: &str,
) -> Result<Option<RecordRow>> {
    let mut live: Vec<RecordRow> = rows.into_iter().filter(|r| !r.deleted).collect();
    if file_path.is_none() && live.len() > 1 {
        return Err(Error::Ambiguous {
            path: path.to_string(),
            key: key.to_string(),
            files: live.into_iter().map(|r| r.file_path).collect(),
        });
    }
    Ok(live.pop())
}

/// What a write is checked against before anything is written.
struct Checked {
    /// Where it writes: the caller's file, else the live record's, else
    /// (creating) the worktree's default.
    place: Place,
    /// The live record the view shows at the key.
    live: Option<RecordRow>,
    /// The record it replaces: the draft's own row at the key, tombstone or
    /// not, else the live one; `None` for a new record.
    record: Option<i64>,
}

/// One write in the caller's transaction, at an already drawn `version`,
/// through `draft`, or alone, through the part of its draft it can touch.
/// A write under a prefix another worktree owns goes to that worktree's
/// draft ([`for_owner`]).
async fn write_in_tx<DB: Store>(
    writer: Writer<'_>,
    tx: &mut sqlx::Transaction<'_, DB>,
    draft: Option<&mut Draft>,
    owners: &Owners,
    request: Request<'_>,
    version: i64,
) -> Result<WriteOutcome> {
    if let Some(file_path) = request.at.file_path {
        writer.check_scope(file_path)?;
    }
    let named_owner =
        request
            .at
            .file_path
            .and_then(|f| match owners.route(writer.worktree_id, f) {
                Route::Owner { owner, .. } => Some(owner),
                _ => None,
            });
    let (place, live) = check_under(tx, writer.worktree_id, named_owner, &request).await?;
    let route = owners.route(writer.worktree_id, &place.file_path);
    if let Route::Owner { owner, .. } = route {
        return for_owner(writer.for_owner(owner), tx, request, place, live, version).await;
    }
    if let Some(refused) = route.refusal(&place.file_path) {
        return Err(refused);
    }
    check_token(&place, request.expected, live.as_ref())?;
    if let Some(out) =
        unchanged_copy(writer, tx, owners, &request, &place, live.as_ref(), version).await?
    {
        return Ok(out);
    }
    let live_record = live.as_ref().map(|r| r.key_id);
    let mut around = None;
    let draft = match draft {
        Some(draft) => draft,
        None => {
            let loaded = Draft::around(tx, writer.worktree_id, place.as_at(), live_record).await?;
            around.insert(loaded)
        }
    };
    let record = draft
        .row_at(place.as_at())
        .map(|r| r.key_id)
        .or(live_record);
    let checked = Checked {
        place,
        live,
        record,
    };
    let out = apply(writer, tx, draft, request, checked, version).await?;
    #[cfg(debug_assertions)]
    if let Some(draft) = &around {
        draft.assert_current(tx).await?;
    }
    Ok(out)
}

/// `request`, which its writer made at `place` over `seen`, the live row
/// of its own view there, in the draft of the worktree owning the prefix
/// `place` is under, as `writer`, checked again in that worktree's view.
/// Where that draft holds an edit at `place`, the token must be that
/// edit's version, as the outcome of the writer's earlier write there
/// gives: an edit the writer never saw isn't its to replace, and versions
/// of two views don't order what each saw. Where it holds none, the token
/// is checked against `seen`, as for any write.
async fn for_owner<DB: Store>(
    writer: Writer<'_>,
    tx: &mut sqlx::Transaction<'_, DB>,
    request: Request<'_>,
    place: Place,
    seen: Option<RecordRow>,
    version: i64,
) -> Result<WriteOutcome> {
    let file_path = place.file_path.clone();
    let mut at = request.at;
    at.file_path = Some(&file_path);
    let named = Request { at, ..request };
    let (_, live) = check(tx, writer.worktree_id, &named).await?;
    let record = live.as_ref().map(|r| r.key_id);
    let mut draft = Draft::around(tx, writer.worktree_id, place.as_at(), record).await?;
    match draft.row_at(place.as_at()).filter(|r| r.is_edit()) {
        Some(pending) => {
            let seen_version = seen.as_ref().map_or(0, |r| r.version);
            let token = named
                .expected
                .cloned()
                .unwrap_or(CommitRef::Pending(seen_version));
            if !matches!(token, CommitRef::Pending(v) if v == pending.version) {
                return Err(Error::Conflict {
                    file_path: place.file_path.clone(),
                    path: place.path.clone(),
                    expected: token,
                    actual: None,
                });
            }
        }
        None => check_token(&place, named.expected, seen.as_ref())?,
    }
    let record = draft.row_at(place.as_at()).map(|r| r.key_id).or(record);
    let checked = Checked {
        place,
        live,
        record,
    };
    let out = apply(writer, tx, &mut draft, named, checked, version).await?;
    #[cfg(debug_assertions)]
    draft.assert_current(tx).await?;
    Ok(out)
}

/// An owner's write that would make, at `place` under its prefix, where its
/// view holds nothing (`live`), a copy of a record the family's root holds
/// with the same content: none is made, and the outcome names the root's
/// record, at the version drawn for the write.
async fn unchanged_copy<DB: Store>(
    writer: Writer<'_>,
    tx: &mut sqlx::Transaction<'_, DB>,
    owners: &Owners,
    request: &Request<'_>,
    place: &Place,
    live: Option<&RecordRow>,
    version: i64,
) -> Result<Option<WriteOutcome>> {
    let (Some(json), None) = (&request.json, live) else {
        return Ok(None);
    };
    if !owners.owns(writer.worktree_id) {
        return Ok(None);
    }
    let mut prepared = json.clone();
    prepare_record(writer.formats, place.as_at(), None, &mut prepared, false)?;
    let hash = crate::db::content_hash(&prepared);
    let root = writer.family_id;
    let held = DB::visible(
        tx,
        root,
        Scope::Own,
        Filter::PathKey(&place.path, &place.key),
    )
    .await?;
    Ok(held
        .into_iter()
        .find(|r| !r.deleted && crate::db::content_hash(&r.json) == hash)
        .map(|r| WriteOutcome {
            id: r.key_id,
            version,
            worktree_id: root,
        }))
}

/// [`check`] of a write naming a file under the prefix `owner` owns, if
/// any: where the writer's view lacks the record there, a token names the
/// owner's, and only as `Pending` its own version: a newer one is a
/// watermark of a view that never held it, and a commit one only says
/// what a conflict reported. Without a token the writer never saw it.
async fn check_under<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    worktree_id: i64,
    owner: Option<i64>,
    request: &Request<'_>,
) -> Result<(Place, Option<RecordRow>)> {
    let Some(owner) = owner.filter(|_| request.expected.is_some()) else {
        return check(tx, worktree_id, request).await;
    };
    match check(tx, worktree_id, request).await {
        Err(Error::NotFound { .. }) | Ok((_, None)) => {
            let (place, live) = check(tx, owner, request).await?;
            if let (Some(expected), Some(row)) = (request.expected, &live) {
                if !matches!(expected, CommitRef::Pending(v) if *v == row.version) {
                    return Err(Error::Conflict {
                        file_path: place.file_path.clone(),
                        path: place.path.clone(),
                        expected: expected.clone(),
                        actual: None,
                    });
                }
            }
            Ok((place, live))
        }
        checked => checked,
    }
}

/// `request` against the view: its place, the live record there, and the
/// check of its kind.
async fn check<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    worktree_id: i64,
    request: &Request<'_>,
) -> Result<(Place, Option<RecordRow>)> {
    let WriteTarget {
        file_path,
        path,
        key,
    } = request.at;
    // a tombstone reads as absent
    let filter = match file_path {
        Some(file_path) => Filter::At(At {
            file_path,
            path,
            key,
        }),
        None => Filter::PathKey(path, key),
    };
    let rows = DB::visible(tx, worktree_id, Scope::Own, filter).await?;
    let live = only_live(rows, file_path, path, key)?;
    let file_path = match file_path.or(live.as_ref().map(|r| r.file_path.as_str())) {
        Some(f) => f.to_string(),
        None if matches!(request.kind, Kind::Create | Kind::Upsert) => {
            DB::default_file_path(tx, worktree_id)
                .await?
                .ok_or_else(|| Error::NotFound {
                    file_path: String::new(),
                    path: path.to_string(),
                })?
        }
        None => String::new(),
    };
    match (request.kind, &live) {
        (Kind::Create, Some(_)) => {
            return Err(Error::AlreadyExists {
                file_path,
                path: path.to_string(),
            })
        }
        (Kind::Update | Kind::Delete, None) => {
            return Err(Error::NotFound {
                file_path,
                path: path.to_string(),
            })
        }
        _ => {}
    }
    Ok((Place::new(&file_path, path, key), live))
}

/// The token `expected`, if any, against `live`, the live row at `place`
/// the write was made over.
fn check_token(
    place: &Place,
    expected: Option<&CommitRef>,
    live: Option<&RecordRow>,
) -> Result<()> {
    match expected {
        Some(expected) => enforce_conflict(
            &place.file_path,
            &place.path,
            expected,
            live.and_then(|r| r.commit_id.as_ref()),
            live.map(|r| r.version),
            live.is_some(),
        ),
        None => Ok(()),
    }
}

/// The write `request`, `checked` already: its row, its aliases, and with
/// `resolve`, its key's conflict row dropped.
async fn apply<DB: Store>(
    writer: Writer<'_>,
    tx: &mut sqlx::Transaction<'_, DB>,
    draft: &mut Draft,
    request: Request<'_>,
    checked: Checked,
    version: i64,
) -> Result<WriteOutcome> {
    let (w, target) = (writer.worktree_id, checked.place.as_at());
    // a path the request didn't name, resolved from the record or the
    // default file
    writer.check_scope(target.file_path)?;
    let format_owner = match request.kind {
        Kind::Upsert => ensure_file_registered(writer, tx, target.file_path, target.path).await?,
        _ => DB::file_format(tx, w, target.file_path).await?,
    };
    let (edit, record) = (Origin::Edit, checked.record);
    let written = match request.json {
        Some(mut json) => {
            let previous = checked.live.as_ref().map(|r| &r.json);
            prepare_record(
                writer.formats,
                target,
                previous,
                &mut json,
                request.validate,
            )?;
            let value = Value::Live(&json);
            let written = draft
                .write(tx, target, value, edit, record, version)
                .await?;
            let owner = format_owner.as_deref();
            let aliases = compute_aliases(writer, owner, written.key_id, target, &json);
            DB::replace_aliases(tx, written.id, &aliases).await?;
            written
        }
        None => {
            draft
                .write(tx, target, Value::Deleted, edit, record, version)
                .await?
        }
    };
    if request.resolve {
        draft.drop_conflict(tx, target).await?;
    }
    Ok(WriteOutcome {
        id: written.key_id,
        version,
        worktree_id: w,
    })
}

/// [`crate::DataFormat::prepare_write`] on `json`, then, if `validate`,
/// [`crate::DataFormat::validate_record`].
fn prepare_record(
    formats: &FormatRegistry,
    target: At<'_>,
    previous: Option<&serde_json::Value>,
    json: &mut serde_json::Value,
    validate: bool,
) -> Result<()> {
    let Some(format) = formats.for_path(target.path) else {
        return Ok(());
    };
    format.prepare_write(target.path, previous, json);
    match validate.then(|| format.validate_record(target.path, json)) {
        Some(Some(err)) => Err(Error::Invalid {
            file_path: target.file_path.to_string(),
            path: target.path.to_string(),
            key: target.key.to_string(),
            message: err.to_string(),
        }),
        _ => Ok(()),
    }
}

/// One write in its own transaction.
async fn write_one<DB: Store>(
    writer: Writer<'_>,
    pool: &sqlx::Pool<DB>,
    request: Request<'_>,
) -> Result<WriteOutcome> {
    let mut tx = crate::db::begin_write(pool).await?;
    let version = DB::next_version(&mut tx, writer.family_id, 1).await?;
    let owners = Owners::load(&mut tx, writer.family_id).await?;
    let out = write_in_tx(writer, &mut tx, None, &owners, request, version).await?;
    tx.commit().await?;
    Ok(out)
}

pub(crate) async fn crud_create_in_pool<DB: Store>(
    writer: Writer<'_>,
    pool: &sqlx::Pool<DB>,
    at: WriteTarget<'_>,
    json: serde_json::Value,
    expected_commit: Option<CommitRef>,
    resolve: bool,
) -> Result<WriteOutcome> {
    let request = Request {
        kind: Kind::Create,
        at,
        json: Some(json),
        expected: expected_commit.as_ref(),
        resolve,
        validate: false,
    };
    write_one(writer, pool, request).await
}

pub(crate) async fn crud_update_in_pool<DB: Store>(
    writer: Writer<'_>,
    pool: &sqlx::Pool<DB>,
    at: WriteTarget<'_>,
    json: serde_json::Value,
    expected_commit: Option<CommitRef>,
    resolve: bool,
) -> Result<WriteOutcome> {
    let request = Request {
        kind: Kind::Update,
        at,
        json: Some(json),
        expected: expected_commit.as_ref(),
        resolve,
        validate: false,
    };
    write_one(writer, pool, request).await
}

pub(crate) async fn crud_upsert_in_pool<DB: Store>(
    writer: Writer<'_>,
    pool: &sqlx::Pool<DB>,
    at: WriteTarget<'_>,
    json: serde_json::Value,
    expected_commit: Option<CommitRef>,
    resolve: bool,
) -> Result<WriteOutcome> {
    let request = Request {
        kind: Kind::Upsert,
        at,
        json: Some(json),
        expected: expected_commit.as_ref(),
        resolve,
        validate: false,
    };
    write_one(writer, pool, request).await
}

pub(crate) async fn crud_delete_in_pool<DB: Store>(
    writer: Writer<'_>,
    pool: &sqlx::Pool<DB>,
    at: WriteTarget<'_>,
    expected_commit: Option<CommitRef>,
    resolve: bool,
) -> Result<WriteOutcome> {
    let request = Request {
        kind: Kind::Delete,
        at,
        json: None,
        expected: expected_commit.as_ref(),
        resolve,
        validate: false,
    };
    write_one(writer, pool, request).await
}

/// Generic batch driver: opens one transaction on `pool`, walks
/// `ops`, accumulates [`Applied`] / [`Failed`] entries, and either
/// commits (success / non-atomic with failures) or rolls back (atomic
/// + first failure).
pub(crate) async fn apply_batch_inner<DB: Store>(
    writer: Writer<'_>,
    pool: &sqlx::Pool<DB>,
    ops: Vec<BatchOp>,
    atomic: bool,
    validate: bool,
    meta: Option<TxnMeta>,
) -> Result<BatchOutcome> {
    let mut outcome = BatchOutcome::default();
    let mut tx = crate::db::begin_write(pool).await?;
    // One draw for the batch rather than one per op. The cost is that an
    // op which fails still consumes its slot, leaving a gap -- reported by
    // `RollupTxn::unaccounted` rather than hidden.
    let base = if ops.is_empty() {
        0
    } else {
        DB::next_version(&mut tx, writer.family_id, ops.len() as i64).await?
    };
    // after the draw, whose lock keeps other writers out of it
    let mut draft = Draft::load(&mut tx, writer.worktree_id).await?;
    let owners = Owners::load(&mut tx, writer.family_id).await?;
    for (index, op) in ops.into_iter().enumerate() {
        let path = op.path().to_string();
        let key = op.key().to_string();
        let deleted = matches!(op, BatchOp::Delete { .. });
        let version = base + index as i64;
        let result = match &op {
            BatchOp::Upsert {
                file_path,
                path,
                key,
                json,
                expected,
                resolve,
            } => {
                write_in_tx(
                    writer,
                    &mut tx,
                    Some(&mut draft),
                    &owners,
                    Request {
                        kind: Kind::Upsert,
                        at: WriteTarget {
                            file_path: file_path.as_deref(),
                            path,
                            key,
                        },
                        json: Some(json.clone()),
                        expected: expected.as_ref(),
                        resolve: *resolve,
                        validate,
                    },
                    version,
                )
                .await
            }
            BatchOp::Delete {
                file_path,
                path,
                key,
                expected,
                resolve,
            } => {
                write_in_tx(
                    writer,
                    &mut tx,
                    Some(&mut draft),
                    &owners,
                    Request {
                        kind: Kind::Delete,
                        at: WriteTarget {
                            file_path: file_path.as_deref(),
                            path,
                            key,
                        },
                        json: None,
                        expected: expected.as_ref(),
                        resolve: *resolve,
                        validate,
                    },
                    version,
                )
                .await
            }
        };
        match result {
            Ok(write) => {
                let v = write.version;
                if outcome.last_version.is_none_or(|cur| v > cur) {
                    outcome.last_version = Some(v);
                }
                outcome.applied.push(Applied {
                    index,
                    path,
                    key,
                    outcome: write,
                    deleted,
                });
            }
            Err(
                err @ (Error::Conflict { .. } | Error::NotFound { .. } | Error::Ambiguous { .. }),
            ) => {
                outcome.failed.push(Failed {
                    index,
                    path,
                    key,
                    error: err,
                });
                if atomic {
                    drop(tx);
                    outcome.applied.clear();
                    outcome.last_version = None;
                    return Ok(outcome);
                }
            }
            Err(other) => return Err(other),
        }
    }
    #[cfg(debug_assertions)]
    draft.assert_current(&mut tx).await?;
    // Audit rows last, inside the same transaction: they land only if the
    // writes they describe do. A batch that applied nothing has no
    // version range to record, so it gets no row.
    if let Some(meta) = meta {
        insert_txns(&mut tx, &outcome.applied, &meta).await?;
    }
    tx.commit().await?;
    Ok(outcome)
}

/// An audit row for each worktree whose draft `applied` wrote in, over
/// its writes' versions: the writer's, and each owner of a prefix a write
/// went to, whose commit then names the batch's author.
async fn insert_txns<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    applied: &[Applied],
    meta: &TxnMeta,
) -> Result<()> {
    let mut ranges: std::collections::BTreeMap<i64, (i64, i64)> = Default::default();
    for a in applied {
        let (w, v) = (a.outcome.worktree_id, a.outcome.version);
        let range = ranges.entry(w).or_insert((v, v));
        *range = (range.0.min(v), range.1.max(v));
    }
    let created_at = chrono::Local::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, false);
    for (w, range) in ranges {
        DB::insert_txn(
            tx,
            w,
            range,
            meta.author.as_deref(),
            meta.message.as_deref(),
            &created_at,
        )
        .await?;
    }
    Ok(())
}

/// Return the format owning `file_path`, registering the file first if the
/// worktree hasn't scanned it.
///
/// A write may name a `file_path` that doesn't exist yet — creating a second
/// cloudmap, say. The file itself is synthesised on the next
/// [`SyncedRepo::write_file`], which already handles a missing file on disk.
/// The format is taken from whichever registered [`crate::DataFormat`] claims
/// the record's section.
pub(crate) async fn ensure_file_registered<DB: Store>(
    writer: Writer<'_>,
    tx: &mut sqlx::Transaction<'_, DB>,
    file_path: &str,
    record_path: &str,
) -> Result<Option<String>> {
    if let Some(existing) = DB::file_format(tx, writer.worktree_id, file_path).await? {
        return Ok(Some(existing));
    }
    // No format claims this section, so there's nothing to record the file as
    // — `file.format` is NOT NULL. Callers writing a section no registered
    // format knows about get a clear error.
    let format = writer
        .formats
        .for_path(record_path)
        .ok_or_else(|| Error::UnknownFormat(record_path.to_string()))?
        .name()
        .to_string();
    DB::ensure_file(tx, writer.worktree_id, file_path, &format).await?;
    Ok(Some(format))
}

pub(crate) fn compute_aliases(
    writer: Writer<'_>,
    format_owner: Option<&str>,
    record_id: i64,
    at: At<'_>,
    json: &serde_json::Value,
) -> Vec<(String, String)> {
    let Some(name) = format_owner else {
        return Vec::new();
    };
    let Some(fmt) = writer.formats.by_name(name) else {
        return Vec::new();
    };
    let record = Record {
        id: record_id,
        worktree_id: writer.worktree_id,
        file_path: at.file_path.to_string(),
        path: at.path.to_string(),
        key: at.key.to_string(),
        commit_id: None,
        json: json.clone(),
        deleted: false,
        // version isn't read by `DataFormat::find_alias` impls, so a
        // placeholder is fine — this struct is only consulted for
        // alias derivation.
        version: 0,
        conflict: None,
    };
    fmt.find_alias(&record)
}

/// Body of [`SyncedRepo::delete_file`], generic over the pool.
///
/// The file row and every live record in it move together: a tombstoned
/// file whose records were left alone would render as a header-only
/// stub on the next save, which is the shape this whole path exists to
/// avoid.
pub(crate) async fn delete_file_in_pool<DB: Store>(
    writer: Writer<'_>,
    pool: &sqlx::Pool<DB>,
    file_path: &str,
    expected_commit: Option<CommitRef>,
) -> Result<Vec<WriteOutcome>> {
    writer.check_scope(file_path)?;
    let w = writer.worktree_id;
    let mut tx = crate::db::begin_write(pool).await?;
    // a whole file under another's prefix is refused, not sent on
    let owners = Owners::load(&mut tx, writer.family_id).await?;
    if let Some(refused) = owners.route(w, file_path).refusal(file_path) {
        return Err(refused);
    }
    let (commit_id, _) = DB::file_state(&mut tx, w, file_path)
        .await?
        .ok_or_else(|| Error::NotFound {
            file_path: file_path.to_string(),
            path: String::new(),
        })?;
    let live: Vec<RecordRow> = DB::visible(&mut tx, w, Scope::Own, Filter::File(file_path))
        .await?
        .into_iter()
        .filter(|r| !r.deleted)
        .collect();
    if let Some(expected) = expected_commit.as_ref() {
        // The file stands in for a record here: `record_present` is true
        // because the *file* is what the token is about, and the version
        // is the highest any record in it carries.
        let last_version = live.iter().map(|r| r.version).max().unwrap_or(0);
        enforce_conflict(
            file_path,
            "",
            expected,
            commit_id.as_ref(),
            Some(last_version),
            true,
        )?;
    }
    let base = if live.is_empty() {
        0
    } else {
        DB::next_version(&mut tx, writer.family_id, live.len() as i64).await?
    };
    let mut draft = Draft::load(&mut tx, w).await?;
    let mut out = Vec::with_capacity(live.len());
    for (index, row) in live.iter().enumerate() {
        let version = base + index as i64;
        let (at, record) = (row.at(), Some(row.key_id));
        let written = draft
            .write(&mut tx, at, Value::Deleted, Origin::Edit, record, version)
            .await?;
        out.push(WriteOutcome {
            id: written.key_id,
            version,
            worktree_id: w,
        });
    }
    #[cfg(debug_assertions)]
    draft.assert_current(&mut tx).await?;
    DB::set_file_deleted(&mut tx, w, file_path, true).await?;
    tx.commit().await?;
    Ok(out)
}
