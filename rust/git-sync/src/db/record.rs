// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! `record` table queries that each run in their own transaction and
//! return [`crate::model`] types.

use crate::commit::CommitId;
use std::collections::{BTreeSet, HashMap};
use std::future::Future;

use crate::db::store::{Filter, Scope, Store};
use crate::db::tables::{At, RecordRow};
use crate::db::{across, Db, Pool};
use crate::error::{Error, Result};
use crate::model::{
    ConflictState, FacetColumnRow, FacetPath, FacetRows, FacetSpec, JsonQuery, Layered, PathStep,
    QueryOp, Record, RecordQuery, TypeClosure, WorktreeFilter, MAX_SEARCH_CHARS, MIN_SEARCH_CHARS,
};

impl RecordRow {
    /// The row as the API reports it: the record's `key_id` is its id.
    pub(crate) fn into_record(self, worktree_id: i64) -> Record {
        Record {
            id: self.key_id,
            worktree_id,
            file_path: self.file_path,
            path: self.path,
            key: self.key,
            commit_id: self.commit_id.filter(CommitId::is_commit),
            json: self.json,
            deleted: self.deleted,
            version: self.version,
            conflict: self.conflict,
        }
    }
}

/// A record as the find queries select it: `key_id AS id`, the worktree
/// it was read through, and its JSON as text. The follow queries select
/// neither `deleted` nor `conflict`: they return live, settled records.
#[derive(sqlx::FromRow)]
struct FoundColumns {
    id: i64,
    worktree_id: i64,
    file_path: String,
    path: String,
    key: String,
    commit_id: Option<CommitId>,
    json: String,
    version: i64,
    #[sqlx(default)]
    deleted: bool,
    #[sqlx(default)]
    conflict: Option<String>,
}

impl TryFrom<FoundColumns> for Record {
    type Error = Error;

    fn try_from(c: FoundColumns) -> Result<Self> {
        Ok(Record {
            json: serde_json::from_str(&c.json).map_err(|source| Error::Json {
                path: c.path.clone(),
                source,
            })?,
            conflict: ConflictState::from_column(c.conflict.as_deref()),
            id: c.id,
            worktree_id: c.worktree_id,
            file_path: c.file_path,
            path: c.path,
            key: c.key,
            commit_id: c.commit_id.filter(CommitId::is_commit),
            deleted: c.deleted,
            version: c.version,
        })
    }
}

/// Run `f` over the worktree's segments in a read transaction.
async fn read<DB: Store, T>(
    pool: &sqlx::Pool<DB>,
    f: impl AsyncFnOnce(&mut sqlx::Transaction<'_, DB>) -> Result<T>,
) -> Result<T> {
    let mut tx = pool.begin().await?;
    let out = f(&mut tx).await?;
    tx.commit().await?;
    Ok(out)
}

/// What a [`snapshot`] is for.
#[derive(Debug, Clone, Copy)]
enum Snapshot {
    /// Reads alone.
    Read,
    /// A facet, which makes temporary tables.
    Facet,
}

/// A transaction reading one snapshot. Postgres reads each statement
/// afresh otherwise; SQLite in WAL mode reads one anyway. On Postgres its
/// statements are planned with their values, cached or not, as
/// [`find_pg`] needs.
async fn snapshot<DB: Store>(
    pool: &sqlx::Pool<DB>,
    kind: Snapshot,
) -> Result<sqlx::Transaction<'static, DB>> {
    // one round trip: a simple query takes them all
    let begin = match (DB::POSTGRES, kind) {
        (false, _) => return Ok(pool.begin().await?),
        (true, Snapshot::Read) => {
            "BEGIN ISOLATION LEVEL REPEATABLE READ, READ ONLY; \
             SET LOCAL plan_cache_mode = force_custom_plan"
        }
        // enough to hash the cells' DISTINCT, which otherwise sorts on
        // disk; JIT compiling costs more than it saves at the sizes the
        // planner overestimates the extraction and the rollup join to
        (true, Snapshot::Facet) => {
            "BEGIN ISOLATION LEVEL REPEATABLE READ; \
             SET LOCAL plan_cache_mode = force_custom_plan; \
             SET LOCAL work_mem = '32MB'; SET LOCAL jit = off"
        }
    };
    Ok(pool.begin_with(begin).await?)
}

/// The records a commit of `files` changes, in version order, with their
/// ids: what its rollup names. `watermark` is the family's next version
/// before the save; rows from there on stay in the draft.
pub(crate) async fn committed_records(
    db: &Db,
    worktree_id: i64,
    files: &std::collections::BTreeSet<String>,
    watermark: i64,
) -> Result<Vec<crate::model::TxnRecord>> {
    on_pool!(db, pool => read(pool, async |tx| {
        let mut rows = crate::segments::changed(tx, worktree_id, files, watermark).await?;
        rows.sort_by_key(|r| r.version);
        Ok(rows
            .into_iter()
            .map(|r| crate::model::TxnRecord {
                path: r.path,
                key: r.key,
                version: r.version,
                deleted: r.deleted,
                key_id: Some(r.key_id),
                file_path: Some(r.file_path),
            })
            .collect())
    }).await)
}

/// Files a commit has something to carry for: a pending edit -- an
/// update, create or delete, which `save_changes` still has to write --
/// or a file row whose own commit_id is NULL (a hand-edited file the
/// scan took in, whose bytes are right but not yet committed) or which
/// the database owes a removal.
pub(crate) async fn list_dirty_files(db: &Db, worktree_id: i64) -> Result<Vec<String>> {
    on_pool!(db, pool => read(pool, async |tx| {
        let d = Store::segs(tx, worktree_id).await?.draft;
        let mut files: BTreeSet<String> = Store::rows_in(tx, d, None, false)
            .await?
            .into_iter()
            .filter(RecordRow::is_edit)
            .map(|r| r.file_path)
            .collect();
        files.extend(
            Store::files(tx, worktree_id, None)
                .await?
                .into_iter()
                .filter(|f| f.commit_id.is_none() || f.deleted)
                .map(|f| f.path),
        );
        Ok(files.into_iter().collect())
    }).await)
}

/// What a render of a file reads from the database: all of it from one
/// snapshot, so its parts describe the same moment.
pub(crate) struct RenderInputs {
    /// The file row, if there is one.
    pub(crate) file: Option<crate::model::File>,
    /// Its `write_seq`: what the write checks hasn't moved since.
    pub(crate) write_seq: Option<i64>,
    /// A deleted file still has a live record in it. Always `false` for a
    /// file that isn't deleted, where nothing asks.
    pub(crate) live: bool,
    /// The file's side of each record in conflict, by `(path, key)`.
    pub(crate) conflicts: std::collections::HashMap<(String, String), Record>,
    /// The pending edits -- the draft's rows a client wrote, tombstones
    /// included -- in the order they were written.
    pub(crate) pending: Vec<Record>,
    /// Each pending edit made over a value, by `(path, key)`: the base's
    /// commit, `None` for one taken in from the file.
    pub(crate) bases: std::collections::HashMap<(String, String), Option<CommitId>>,
    /// Each pending edit's base content, by `(path, key)`: what a stale
    /// file is checked against.
    pub(crate) base_values: std::collections::HashMap<(String, String), Option<serde_json::Value>>,
}

/// Everything a render of `file_path` reads from the database, in one
/// read-only snapshot.
pub(crate) async fn render_inputs(
    db: &Db,
    worktree_id: i64,
    file_path: &str,
) -> Result<RenderInputs> {
    render_inputs_with(db, worktree_id, file_path, async || Ok(())).await
}

/// [`render_inputs`], running `mid` once the snapshot has begun and before
/// the rest is read: where another writer would commit.
#[cfg(test)]
pub(crate) async fn render_inputs_racing(
    db: &Db,
    worktree_id: i64,
    file_path: &str,
    mid: impl AsyncFnMut() -> Result<()>,
) -> Result<RenderInputs> {
    render_inputs_with(db, worktree_id, file_path, mid).await
}

async fn render_inputs_with(
    db: &Db,
    worktree_id: i64,
    file_path: &str,
    mut mid: impl AsyncFnMut() -> Result<()>,
) -> Result<RenderInputs> {
    on_pool!(db, pool => read(pool, async |tx| {
        Store::begin_snapshot(tx).await?;
        let file = Store::files(tx, worktree_id, Some(file_path)).await?.pop();
        mid().await?;
        let write_seq = Store::write_seq(tx, worktree_id, file_path).await?;
        let d = Store::segs(tx, worktree_id).await?.draft;
        let conflicts = Store::rows_in(tx, d, Some(file_path), true)
            .await?
            .into_iter()
            .map(|r| ((r.path.clone(), r.key.clone()), r.into_record(worktree_id)))
            .collect();
        let live = match &file {
            Some(f) if f.deleted => Store::visible(tx, worktree_id, Scope::Own, Filter::File(file_path))
                .await?
                .iter()
                .any(|r| !r.deleted),
            _ => false,
        };
        let mut edits: Vec<RecordRow> = Store::rows_in(tx, d, Some(file_path), false)
            .await?
            .into_iter()
            .filter(RecordRow::is_edit)
            .collect();
        edits.sort_by_key(|r| r.id);
        let at = |r: &RecordRow| (r.path.clone(), r.key.clone());
        let bases = edits
            .iter()
            .filter(|r| r.has_base())
            .map(|r| (at(r), r.base_commit_id))
            .collect();
        let base_values = edits.iter().map(|r| (at(r), r.base_json.clone())).collect();
        let pending = edits.into_iter().map(|r| r.into_record(worktree_id)).collect();
        Ok(RenderInputs {
            file,
            write_seq,
            live,
            conflicts,
            pending,
            bases,
            base_values,
        })
    }).await)
}

/// Search records by optional `file_path` / `path` / `key` filters.
/// All `Some(...)` filters AND together. With `alias = true` and
/// `key = Some(...)`, a record also matches when one of its alias rows
/// has that key (joined on `record_id`).
///
/// `since_version`, when set, restricts results to rows with
/// `version > since_version`. Pushed down into SQL so the database
/// drives the filter rather than the caller.
///
/// `type_names`, when set and non-empty, restricts results to records
/// whose JSON payload has a `type` object declaring at least one of
/// the given names as a key (the cloudmap `typeRef` shape). On
/// Postgres this uses the `?|` key-existence operator so the GIN
/// expression index over `(json -> 'type')` applies; on SQLite it
/// scans with `json_each`. With `subtypes`, the names are first expanded
/// by [`type_closure`] and bound as a constant list: computed inside the
/// statement, the planner can't estimate the list's size.
/// [`find`], with the rest of the last `(path, key)` group of a full page
/// when `query` asks for whole groups: a page that stopped exactly on
/// `limit` may have cut one in half. The follow-up returns nothing when the
/// boundary was already clean, so this costs one bounded query on a full
/// page and nothing on a short one.
pub(crate) async fn find_whole(
    db: &Db,
    worktree_id: i64,
    query: &RecordQuery,
) -> Result<Vec<Record>> {
    let mut rows = find(db, worktree_id, query).await?;
    if !query.whole_groups || query.limit != Some(rows.len() as i64) {
        return Ok(rows);
    }
    let Some(last) = rows.last().cloned() else {
        return Ok(rows);
    };
    let rest = RecordQuery {
        path: Some(last.path.clone()),
        key: Some(last.key.clone()),
        // Exact key: an alias OR-clause would widen this past the group
        // being completed, and `keys` may hold only the alias it matched.
        keys: None,
        alias: false,
        after: Some(crate::model::Cursor {
            path: last.path,
            key: last.key,
            file_path: Some(last.file_path),
            worktree_id: Some(last.worktree_id),
        }),
        limit: None,
        whole_groups: false,
        ..query.clone()
    };
    rows.extend(find(db, worktree_id, &rest).await?);
    Ok(rows)
}

pub(crate) async fn find(db: &Db, worktree_id: i64, query: &RecordQuery) -> Result<Vec<Record>> {
    check_text(query)?;
    check_reset(db, worktree_id, query).await?;
    let expanded = with_type_closures(db, worktree_id, query).await?;
    let query = expanded.as_ref().unwrap_or(query);
    match query.worktrees {
        Some(_) => find_across(db, worktree_id, query).await,
        None => find_page(db, worktree_id, query).await,
    }
}

/// One page of [`find`], each covered worktree's own view.
async fn find_page(db: &Db, worktree_id: i64, query: &RecordQuery) -> Result<Vec<Record>> {
    match db.pool() {
        Pool::Sqlite(pool) => find_sqlite(pool, worktree_id, query).await,
        #[cfg(feature = "postgres")]
        Pool::Postgres(pool) => find_pg(pool, worktree_id, query, false).await,
    }
}

/// The reads across worktrees each backend spells its own way, for the
/// code around them to stay generic.
trait AcrossReads: Store {
    /// The first page of [`find`], and the worktrees it covers where the
    /// same statement reads them.
    fn first_page(
        tx: &mut sqlx::Transaction<'_, Self>,
        worktree_id: i64,
        query: &RecordQuery,
    ) -> impl Future<Output = Result<FirstPage>> + Send;

    /// One page of [`find`], each covered worktree's own view.
    fn page(
        tx: &mut sqlx::Transaction<'_, Self>,
        worktree_id: i64,
        query: &RecordQuery,
    ) -> impl Future<Output = Result<Vec<Record>>> + Send;

    /// [`find_many`]'s rows, each covered worktree's own view.
    fn many(
        tx: &mut sqlx::Transaction<'_, Self>,
        scope: WorktreeScope,
        keys: &[&str],
        alias: bool,
        exclude_ids: &[i64],
        since_version: Option<i64>,
    ) -> impl Future<Output = Result<Vec<Record>>> + Send;

    /// Make `facet_rows` from those of the rows `kept` that `query`'s
    /// filters match.
    fn filtered_rows(
        tx: &mut sqlx::Transaction<'_, Self>,
        query: &RecordQuery,
        kept: Vec<i64>,
    ) -> impl Future<Output = Result<()>> + Send;
}

impl AcrossReads for sqlx::Sqlite {
    async fn first_page(
        tx: &mut sqlx::Transaction<'_, Self>,
        worktree_id: i64,
        query: &RecordQuery,
    ) -> Result<FirstPage> {
        Ok(FirstPage {
            records: find_sqlite(&mut **tx, worktree_id, query).await?,
            coverage: None,
        })
    }

    async fn page(
        tx: &mut sqlx::Transaction<'_, Self>,
        worktree_id: i64,
        query: &RecordQuery,
    ) -> Result<Vec<Record>> {
        find_sqlite(&mut **tx, worktree_id, query).await
    }

    async fn many(
        tx: &mut sqlx::Transaction<'_, Self>,
        scope: WorktreeScope,
        keys: &[&str],
        alias: bool,
        exclude_ids: &[i64],
        since_version: Option<i64>,
    ) -> Result<Vec<Record>> {
        find_many_sqlite(&mut **tx, scope, keys, alias, exclude_ids, since_version).await
    }

    async fn filtered_rows(
        tx: &mut sqlx::Transaction<'_, Self>,
        query: &RecordQuery,
        kept: Vec<i64>,
    ) -> Result<()> {
        filtered_rows_sqlite(tx, query, kept).await
    }
}

#[cfg(feature = "postgres")]
impl AcrossReads for sqlx::Postgres {
    async fn first_page(
        tx: &mut sqlx::Transaction<'_, Self>,
        worktree_id: i64,
        query: &RecordQuery,
    ) -> Result<FirstPage> {
        first_page_pg(&mut **tx, worktree_id, query).await
    }

    async fn page(
        tx: &mut sqlx::Transaction<'_, Self>,
        worktree_id: i64,
        query: &RecordQuery,
    ) -> Result<Vec<Record>> {
        find_pg(&mut **tx, worktree_id, query, true).await
    }

    async fn many(
        tx: &mut sqlx::Transaction<'_, Self>,
        scope: WorktreeScope,
        keys: &[&str],
        alias: bool,
        exclude_ids: &[i64],
        since_version: Option<i64>,
    ) -> Result<Vec<Record>> {
        find_many_pg(&mut **tx, scope, keys, alias, exclude_ids, since_version).await
    }

    async fn filtered_rows(
        tx: &mut sqlx::Transaction<'_, Self>,
        query: &RecordQuery,
        kept: Vec<i64>,
    ) -> Result<()> {
        filtered_rows_pg(tx, query, kept).await
    }
}

/// The first page of a read across worktrees, and what it covers where
/// the statement that read it read that too.
struct FirstPage {
    records: Vec<Record>,
    coverage: Option<crate::db::tables::Coverage>,
}

/// [`find`] across worktrees, in one snapshot ([`across_pages`]).
async fn find_across(db: &Db, worktree_id: i64, query: &RecordQuery) -> Result<Vec<Record>> {
    on_pool!(db, pool => across_pages(pool, worktree_id, query).await)
}

/// Pages of `query`, each covered worktree's own view read at twice the
/// limit, less their copies ([`across::Covered`]), read on from where a
/// full page stopped until the limit is kept or the read ends, all in
/// one snapshot.
async fn across_pages<DB: AcrossReads>(
    pool: &sqlx::Pool<DB>,
    worktree_id: i64,
    query: &RecordQuery,
) -> Result<Vec<Record>> {
    // twice a page, so the copies left out seldom need another; a read
    // over a branch's prefix leaves none out
    let layered = query.layered;
    let wide = RecordQuery {
        limit: query
            .limit
            .map(|n| n.saturating_mul(if layered.is_some() { 1 } else { 2 })),
        ..query.clone()
    };
    let scope = WorktreeScope::new(worktree_id, query.worktrees.as_ref());
    let mut tx = snapshot(pool, Snapshot::Read).await?;
    let first = match layered {
        Some(pair) => {
            crate::layers::check(&mut tx, pair, query.worktrees.as_ref()).await?;
            FirstPage {
                records: DB::page(&mut tx, worktree_id, &wide).await?,
                coverage: None,
            }
        }
        None => DB::first_page(&mut tx, worktree_id, &wide).await?,
    };
    let mut found = first.records;
    let mut covered = first.coverage.map(across::Covered::new);
    let mut out = Vec::new();
    loop {
        let full = wide.limit.is_some_and(|n| found.len() as i64 == n);
        let next = found.last().map(|r| crate::model::Cursor {
            path: r.path.clone(),
            key: r.key.clone(),
            file_path: Some(r.file_path.clone()),
            worktree_id: Some(r.worktree_id),
        });
        match layered {
            Some(_) => out.extend(found),
            None => out.extend(without_copies(&mut tx, &scope, found, &mut covered).await?),
        }
        let short = query.limit.is_some_and(|n| (out.len() as i64) < n);
        match next.filter(|_| full && short) {
            Some(after) => {
                let rest = RecordQuery {
                    after: Some(after),
                    ..wide.clone()
                };
                found = DB::page(&mut tx, worktree_id, &rest).await?;
            }
            None => break,
        }
    }
    // read only: dropped, it rolls back as the connection goes back to the pool
    drop(tx);
    if let Some(n) = query.limit {
        out.truncate(usize::try_from(n).unwrap_or(usize::MAX));
    }
    Ok(out)
}

/// `records`, read across the worktrees `scope` covers, less the copies
/// git's rule leaves out ([`across::Covered`]), `covered` loaded if it's
/// `None`.
async fn without_copies<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    scope: &WorktreeScope,
    records: Vec<Record>,
    covered: &mut Option<across::Covered>,
) -> Result<Vec<Record>> {
    if records.is_empty() {
        return Ok(records);
    }
    let loaded = match covered.take() {
        Some(c) => c,
        None => load_covered(tx, scope).await?,
    };
    let covered = &*covered.insert(loaded);
    if !covered.may_drop() {
        return Ok(records);
    }
    covered.drop_copies(tx, records).await
}

/// The worktrees `scope` covers ([`across::Covered::load`]).
async fn load_covered<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    scope: &WorktreeScope,
) -> Result<across::Covered> {
    across::Covered::load(
        tx,
        scope.id,
        scope.origin.as_deref(),
        scope.branch.as_deref(),
        &scope.ids,
    )
    .await
}

/// The `/types` rows `file` passes that a read across the worktrees
/// `covered` holds keeps.
async fn across_types<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    covered: &across::Covered,
    file: &across::FileFilter<'_>,
) -> Result<Vec<i64>> {
    let segments = covered.view_segments();
    let candidates = match file.parts() {
        (Some(file_path), Some(only)) => {
            let (scoped, whole): (Vec<i64>, Vec<i64>) =
                segments.into_iter().partition(|s| only.contains(s));
            let mut rows = DB::types_rows(tx, &whole, None).await?;
            rows.extend(DB::types_rows(tx, &scoped, Some(file_path)).await?);
            rows
        }
        (file_path, _) => DB::types_rows(tx, &segments, file_path).await?,
    };
    covered.kept(tx, candidates, file).await
}

/// `{column} IN (ids)`, or false where `ids` is empty.
fn id_in(column: &str, ids: &[i64]) -> String {
    match ids.is_empty() {
        true => "1 = 0".to_string(),
        false => format!("{column} IN ({})", crate::db::id_list(ids)),
    }
}

/// Surface an [`sqlx::Arguments::add`] failure. `add` fails only when
/// a value's `Encode` impl can't represent it on the wire (a `u64`
/// above `i64::MAX` into sqlite, a decimal that doesn't fit postgres
/// `NUMERIC`, ...), and every argument type this module binds --
/// `i64`, strings, `f64`, `text[]` arrays, JSON values -- encodes
/// infallibly. Mapped to an error anyway, rather than unwrapped, so
/// that a future fallible bind surfaces as a query error instead of a
/// panic.
fn arg_err(err: sqlx::error::BoxDynError) -> Error {
    Error::Other(format!("failed to encode query argument: {err}"))
}

/// The worktrees a read covers, bound as parameters 1-3 of
/// [`views`]: the handle's own
/// worktree, or every one `filter` matches.
#[derive(Clone)]
struct WorktreeScope {
    id: Option<i64>,
    origin: Option<String>,
    branch: Option<String>,
    /// [`WorktreeFilter::ids_sql`].
    ids: String,
}

impl WorktreeScope {
    fn new(worktree_id: i64, filter: Option<&WorktreeFilter>) -> Self {
        match filter {
            None => Self {
                id: Some(worktree_id),
                origin: None,
                branch: None,
                ids: String::new(),
            },
            Some(f) => {
                let (origin, branch) = f.normalized();
                Self {
                    id: None,
                    origin,
                    branch,
                    ids: WorktreeFilter::ids_sql(Some(f)),
                }
            }
        }
    }
}

/// The highest `reset_version` of the worktrees in `scope`: a layered
/// view resets when any of its worktrees does (§4.10).
async fn reset_version(db: &Db, scope: &WorktreeScope) -> Result<i64> {
    const SQL: &str = "SELECT COALESCE(MAX(reset_version), 0), \
         COUNT(DISTINCT COALESCE(w.family_id, w.id)) FROM worktree w \
         WHERE (CAST(?1 AS BIGINT) IS NULL OR w.id = ?1) \
           AND (CAST(?2 AS TEXT) IS NULL OR w.origin = ?2) \
           AND (CAST(?3 AS TEXT) IS NULL OR w.branch = ?3)";
    let (reset_version, families): (i64, i64) = on_pool!(db, pool => {
        sqlx::query_as(&crate::db::spell(pool, format!("{SQL}{}", scope.ids)))
            .bind(scope.id)
            .bind(scope.origin.as_deref())
            .bind(scope.branch.as_deref())
            .fetch_one(pool)
            .await?
    });
    one_family(families)?;
    Ok(reset_version)
}

/// Versions are drawn per family, so a cursor means nothing across two.
fn one_family(families: i64) -> Result<()> {
    if families > 1 {
        return Err(Error::CursorAcrossFamilies { families });
    }
    Ok(())
}

/// The highest version drawn so far by the families of the worktrees in
/// the scope: a cursor that sees every row written after it.
pub(crate) async fn watermark(
    db: &Db,
    worktree_id: i64,
    filter: Option<&WorktreeFilter>,
) -> Result<i64> {
    const SQL: &str = "SELECT COALESCE(MAX(q.next_version), 1) - 1, \
         COUNT(DISTINCT q.worktree_id) FROM worktree w \
         JOIN version_seq q ON q.worktree_id = COALESCE(w.family_id, w.id) \
         WHERE (CAST(?1 AS BIGINT) IS NULL OR w.id = ?1) \
           AND (CAST(?2 AS TEXT) IS NULL OR w.origin = ?2) \
           AND (CAST(?3 AS TEXT) IS NULL OR w.branch = ?3)";
    let scope = WorktreeScope::new(worktree_id, filter);
    let (watermark, families): (i64, i64) = on_pool!(db, pool => {
        sqlx::query_as(&crate::db::spell(pool, format!("{SQL}{}", scope.ids)))
            .bind(scope.id)
            .bind(scope.origin.as_deref())
            .bind(scope.branch.as_deref())
            .fetch_one(pool)
            .await?
    });
    one_family(families)?;
    Ok(watermark)
}

/// [`Error::Reset`] when `query.since_version` is below its view's
/// `reset_version`.
async fn check_reset(db: &Db, worktree_id: i64, query: &RecordQuery) -> Result<()> {
    match query.since_version {
        Some(since) => {
            let scope = WorktreeScope::new(worktree_id, query.worktrees.as_ref());
            check_since(db, &scope, since).await
        }
        None => Ok(()),
    }
}

async fn check_since(db: &Db, scope: &WorktreeScope, since: i64) -> Result<()> {
    let reset_version = reset_version(db, scope).await?;
    if since < reset_version {
        return Err(Error::Reset {
            since,
            reset_version,
        });
    }
    Ok(())
}

/// The views of the worktrees in the [`WorktreeScope`] bound as
/// parameters 1-3, as `(worktree_id, segment_id)`: each one's committed
/// chain and its draft. Worktrees are few, so the `IS NULL OR` tests only
/// ever scan that table. Postgres can't infer a parameter's type from
/// `IS NULL`, hence the casts.
fn views(pg: bool, ids: &str) -> String {
    let (id, origin, branch) = if pg {
        ("$1::bigint", "$2::text", "$3::text")
    } else {
        ("?1", "?2", "?3")
    };
    let scope = format!(
        "({id} IS NULL OR w.id = {id}) AND ({origin} IS NULL OR w.origin = {origin}) \
         AND ({branch} IS NULL OR w.branch = {branch}){ids}"
    );
    format!(
        "(SELECT ws.worktree_id, ws.segment_id FROM worktree_segment ws \
         JOIN worktree w ON w.id = ws.worktree_id WHERE {scope} \
         UNION ALL SELECT w.id, w.draft_segment_id FROM worktree w WHERE {scope})"
    )
}

/// Joined after `FROM record r`: a row for each worktree in scope whose
/// view holds `r`'s segment, as `v`.
fn view_join(pg: bool, ids: &str) -> String {
    format!(" JOIN {} v ON v.segment_id = r.segment_id", views(pg, ids))
}

/// A Postgres statement's `WITH` of `hidden(record_id, worktree_id)`: the
/// rows each view's entries supersede, once, for [`VISIBLE_ACROSS`].
#[cfg(feature = "postgres")]
fn hidden_cte(ids: &str) -> String {
    format!(
        "WITH hidden AS MATERIALIZED (SELECT x.record_id, vx.worktree_id FROM superseded x \
         JOIN {} vx ON vx.segment_id = x.segment_id) ",
        views(true, ids)
    )
}

/// [`visible`] in a statement starting with [`hidden_cte`].
#[cfg(feature = "postgres")]
const VISIBLE_ACROSS: &str =
    "NOT EXISTS (SELECT 1 FROM hidden h WHERE h.record_id = r.id AND h.worktree_id = v.worktree_id)";

/// `r` is visible in `v`'s view: nothing in that view supersedes it
/// (§3.3).
fn visible(pg: bool, ids: &str) -> String {
    format!(
        "NOT EXISTS (SELECT 1 FROM superseded x JOIN {} vx ON vx.segment_id = x.segment_id \
         WHERE x.record_id = r.id AND vx.worktree_id = v.worktree_id)",
        views(pg, ids)
    )
}

/// [`RecordQuery::layered`]'s filter, after a statement's visibility test
/// of `r` in view `v`: the branch's rows under the prefix it owns, the
/// base's elsewhere (C.23), and every row of a worktree beside the two.
/// Empty without one.
fn layer_sql(query: &RecordQuery) -> String {
    let Some(Layered { base, upper: u }) = query.layered else {
        return String::new();
    };
    let prefix = format!(
        "(v.worktree_id = {u}) = (substr(r.file_path, 1, \
         (SELECT length(owned_prefix) FROM worktree WHERE id = {u})) \
         = (SELECT owned_prefix FROM worktree WHERE id = {u}))"
    );
    let beside = query
        .worktrees
        .as_ref()
        .and_then(|w| w.ids.as_deref())
        .is_some_and(|ids| ids.iter().any(|id| *id != base && *id != u));
    match beside {
        true => format!(" AND (v.worktree_id NOT IN ({base}, {u}) OR ({prefix}))"),
        false => format!(" AND {prefix}"),
    }
}

/// `query` with its `type_names` expanded by [`type_closure`] when it asks
/// for subtypes, and each JSON query's [`JsonQuery::types`] expanded into its
/// names; `None` when there's nothing to expand.
async fn with_type_closures(
    db: &Db,
    worktree_id: i64,
    query: &RecordQuery,
) -> Result<Option<RecordQuery>> {
    let names = query.effective_type_names().filter(|_| query.subtypes);
    let terms = || {
        query
            .json_queries
            .iter()
            .chain(query.json_any.iter().flatten())
    };
    if names.is_none() && !terms().any(|jq| jq.types.is_some()) {
        return Ok(None);
    }
    let mut expanded = query.clone();
    if let Some(names) = names {
        let closure = type_closure(db, worktree_id, query, names, TypeClosure::Subtypes);
        expanded.type_names = Some(closure.await?);
        expanded.subtypes = false;
    }
    let terms = expanded
        .json_queries
        .iter_mut()
        .chain(expanded.json_any.iter_mut().flatten());
    for jq in terms {
        if let Some(direction) = jq.types.take() {
            let names = type_closure(db, worktree_id, query, &jq.names(), direction).await?;
            jq.value = names.into();
        }
    }
    Ok(Some(expanded))
}

/// `names` plus every type whose `/types` record's `extends` list reaches
/// one of them, transitively, or with [`TypeClosure::Supertypes`], every
/// type theirs reach, among the `/types` records in `query`'s worktrees and
/// file.
async fn type_closure(
    db: &Db,
    worktree_id: i64,
    query: &RecordQuery,
    names: &[String],
    direction: TypeClosure,
) -> Result<Vec<String>> {
    let step = match direction {
        TypeClosure::Subtypes => "SELECT e.child FROM edges e JOIN sub s ON e.parent = s.name",
        TypeClosure::Supertypes => "SELECT e.parent FROM edges e JOIN sub s ON e.child = s.name",
    };
    let scope = WorktreeScope::new(worktree_id, query.worktrees.as_ref());
    // a read across reads the types git's rule keeps, already in the file;
    // one over a branch's prefix, its two views'
    let kept = match (&query.worktrees, query.layered) {
        (Some(_), None) => Some(id_in("r.id", &kept_types(db, &scope, query).await?)),
        _ => None,
    };
    let layer = layer_sql(query);
    let (rows, at) = match &kept {
        Some(within) => (TypeRows::Kept(within), 1),
        None => (
            TypeRows::View {
                ids: &scope.ids,
                file: 4,
                file_worktree: query.file_worktree,
                layer: &layer,
            },
            5,
        ),
    };
    match db.pool() {
        Pool::Sqlite(pool) => {
            let sql = format!(
                "WITH RECURSIVE {}, sub(name) AS (SELECT value FROM json_each(?{at}) \
                 UNION {step}) SELECT name FROM sub ORDER BY name",
                type_edges_cte_sqlite(rows, false)
            );
            let names = serde_json::to_string(names).map_err(|e| Error::Other(e.to_string()))?;
            let mut q = sqlx::query_scalar(&sql).persistent(kept.is_none());
            if kept.is_none() {
                q = q
                    .bind(scope.id)
                    .bind(scope.origin)
                    .bind(scope.branch)
                    .bind(query.file_path.as_deref());
            }
            Ok(q.bind(names).fetch_all(pool).await?)
        }
        #[cfg(feature = "postgres")]
        Pool::Postgres(pool) => {
            let sql = format!(
                "WITH RECURSIVE {}, sub(name) AS (SELECT unnest(${at}::text[]) \
                 UNION {step}) SELECT name FROM sub ORDER BY name",
                type_edges_cte_pg(rows)
            );
            // unnamed, so planned with its values, as `find_pg` explains
            let mut q = sqlx::query_scalar(&sql).persistent(false);
            if kept.is_none() {
                q = q
                    .bind(scope.id)
                    .bind(scope.origin)
                    .bind(scope.branch)
                    .bind(query.file_path.as_deref());
            }
            Ok(q.bind(names).fetch_all(pool).await?)
        }
    }
}

/// The `/types` rows `query`'s file filter passes that a read across
/// `scope` keeps.
async fn kept_types(db: &Db, scope: &WorktreeScope, query: &RecordQuery) -> Result<Vec<i64>> {
    on_pool!(db, pool => {
        let mut tx = snapshot(pool, Snapshot::Read).await?;
        let covered = load_covered(&mut tx, scope).await?;
        across_types(&mut tx, &covered, &covered.file_filter(query)).await
    })
}

/// The `/types` records a type closure reads.
enum TypeRows<'a> {
    /// Those visible in the [`WorktreeScope`] bound as parameters 1-3,
    /// `ids` its [`WorktreeFilter::ids_sql`], in the file bound as
    /// parameter `file` (NULL for every file), for `file_worktree`'s rows
    /// alone where set, `layer` its [`layer_sql`].
    View {
        ids: &'a str,
        file: usize,
        file_worktree: Option<i64>,
        layer: &'a str,
    },
    /// Those a condition on `r` selects.
    Kept(&'a str),
}

impl<'a> TypeRows<'a> {
    /// A facet call's: [`TypeRows::View`] in the file bound as parameter
    /// `file`, or with none, the rows in `facet_types`.
    fn facet(
        ids: &'a str,
        file: Option<usize>,
        file_worktree: Option<i64>,
        layer: &'a str,
    ) -> Self {
        match file {
            Some(file) => TypeRows::View {
                ids,
                file,
                file_worktree,
                layer,
            },
            None => TypeRows::Kept("r.id IN (SELECT id FROM facet_types)"),
        }
    }
}

/// `v.worktree_id <> {w} OR ` where the file filter restricts worktree `w`
/// alone: every other view's rows pass it.
fn file_elsewhere(file_worktree: Option<i64>) -> String {
    file_worktree
        .map(|w| format!("v.worktree_id <> {w} OR "))
        .unwrap_or_default()
}

/// The row filter's [`RecordQuery::file_path`] clause, its file bound as
/// `param`. Restricting one worktree, it reads the view `v`, which the
/// statements reading through views join; [`filtered_rows_sqlite`]'s rows
/// have the filter applied already.
fn file_clause(query: &RecordQuery, param: &str) -> String {
    match query.file_worktree {
        Some(w) => format!(" AND (v.worktree_id <> {w} OR r.file_path = {param})"),
        None => format!(" AND r.file_path = {param}"),
    }
}

/// The CTE `edges(child, parent)`: one row per name in a `/types`
/// record's `extends` list, over `rows`. `materialized` computes every
/// edge once, for a query reading the whole closure.
fn type_edges_cte_sqlite(rows: TypeRows<'_>, materialized: bool) -> String {
    // `typeof(e.key) = 'integer'` keeps array elements only: an object's
    // members have text keys and a scalar's key is NULL.
    let materialized = if materialized { "MATERIALIZED " } else { "" };
    let (join, within) = match rows {
        TypeRows::View {
            ids,
            file,
            file_worktree,
            layer,
        } => (
            view_join(false, ids),
            format!(
                "{}{layer} AND r.path = '/types' AND r.deleted = 0 AND r.conflict IS NULL \
                 AND (?{file} IS NULL OR {}r.file_path = ?{file})",
                visible(false, ids),
                file_elsewhere(file_worktree)
            ),
        ),
        TypeRows::Kept(within) => (String::new(), within.to_string()),
    };
    format!(
        "edges(child, parent) AS {materialized}(SELECT r.key, e.value \
         FROM record r{join}, json_each(r.json, '$.extends') e \
         WHERE {within} AND typeof(e.key) = 'integer' AND e.type = 'text')"
    )
}

/// Postgres twin of [`type_edges_cte_sqlite`].
#[cfg(feature = "postgres")]
fn type_edges_cte_pg(rows: TypeRows<'_>) -> String {
    let (join, within) = match rows {
        TypeRows::View {
            ids,
            file,
            file_worktree,
            layer,
        } => (
            view_join(true, ids),
            format!(
                "{}{layer} AND r.path = '/types' AND r.deleted = FALSE AND r.conflict IS NULL \
                 AND (${file}::text IS NULL OR {}r.file_path = ${file})",
                visible(true, ids),
                file_elsewhere(file_worktree)
            ),
        ),
        TypeRows::Kept(within) => (String::new(), within.to_string()),
    };
    // `jsonb_array_elements` raises on a non-array, hence the CASE.
    format!(
        "edges(child, parent) AS (SELECT r.key, e.value #>> '{{}}' \
         FROM record r{join} CROSS JOIN LATERAL jsonb_array_elements(\
         CASE WHEN jsonb_typeof(r.json -> 'extends') = 'array' \
         THEN r.json -> 'extends' ELSE '[]'::jsonb END) e(value) \
         WHERE {within} AND jsonb_typeof(e.value) = 'string')"
    )
}

/// The CTE `closure(decl, anc)`: every type with each ancestor its
/// `extends` lists reach, over `edges`. `UNION` makes a cycle terminate.
const TYPE_CLOSURE_CTE: &str = "closure(decl, anc) AS (SELECT child, parent FROM edges \
     UNION SELECT e.child, c.anc FROM edges e JOIN closure c ON e.parent = c.decl)";

/// Append the record-filter clauses shared by [`find`] and [`facet`] to
/// `sql`, numbering placeholders from `*idx` in exactly the order
/// [`add_filter_args_sqlite`] encodes their values. `after` and `limit`
/// stay with [`find_sqlite`]: paging has no meaning in an aggregation.
fn push_filter_sql_sqlite(sql: &mut String, query: &RecordQuery, idx: &mut usize) {
    let alias_active = query.alias_active();
    let type_names = query.effective_type_names();
    if !query.include_deleted {
        sql.push_str(" AND r.deleted = 0");
    }
    if !query.include_conflicts {
        sql.push_str(" AND r.conflict IS NULL");
    }
    if query.file_path.is_some() {
        sql.push_str(&file_clause(query, &format!("?{idx}")));
        *idx += 1;
    }
    if query.path.is_some() {
        sql.push_str(&format!(" AND r.path = ?{idx}"));
        *idx += 1;
    }
    if let Some(paths) = &query.paths {
        let phs: Vec<String> = (0..paths.len()).map(|i| format!("?{}", *idx + i)).collect();
        *idx += paths.len();
        sql.push_str(&format!(" AND r.path IN ({})", phs.join(", ")));
    }
    if query.key.is_some() {
        if alias_active {
            sql.push_str(&format!(
                " AND (r.key = ?{idx} OR EXISTS (SELECT 1 FROM alias a WHERE a.record_id = r.id AND a.key = ?{idx}))"
            ));
        } else {
            sql.push_str(&format!(" AND r.key = ?{idx}"));
        }
        *idx += 1;
    }
    if query.keys.is_some() {
        // the keys bound as one JSON array, which no parameter limit caps
        let keys = format!("SELECT value FROM json_each(?{idx})");
        if query.alias {
            // the keys of the records an alias names, added to the list: an
            // `OR` with the alias test would keep the (path, key) index out
            sql.push_str(&format!(
                " AND r.key IN ({keys} UNION SELECT ar.key FROM alias a \
                 JOIN record ar ON ar.id = a.record_id WHERE a.key IN ({keys}))"
            ));
        } else {
            sql.push_str(&format!(" AND r.key IN ({keys})"));
        }
        *idx += 1;
    }
    if query.path_keys.is_some() {
        // the pairs bound as one JSON array, which no parameter limit caps
        sql.push_str(&format!(
            " AND (r.path, r.key) IN (SELECT value ->> 0, value ->> 1 FROM json_each(?{idx}))"
        ));
        *idx += 1;
    }
    if let Some(ts) = type_names {
        // `json_each` over the record's `type` typeRef map yields one
        // row per declared type name (`key` column). Missing or
        // non-object `type` yields no matching rows.
        let start = *idx;
        let phs: Vec<String> = (0..ts.len()).map(|i| format!("?{}", start + i)).collect();
        *idx += ts.len();
        sql.push_str(&format!(
            " AND EXISTS (SELECT 1 FROM json_each(r.json, '$.type') jt \
             WHERE jt.key IN ({}))",
            phs.join(", ")
        ));
    }
    if query.text.is_some() {
        // the index, but for a queued record, whose current text is matched;
        // CROSS JOIN keeps the queue outermost, or stale statistics can have
        // the text built for every record
        sql.push_str(&format!(
            " AND r.id IN (SELECT rowid FROM record_text WHERE record_text MATCH ?{idx} \
             AND rowid NOT IN (SELECT id FROM record_text_pending) \
             UNION ALL SELECT b.id FROM record_text_pending p \
             CROSS JOIN record_body b ON b.id = p.id WHERE b.body LIKE ?{} ESCAPE '\\')",
            *idx + 1
        ));
        *idx += 2;
    }
    for jq in &query.json_queries {
        let clause = json_clause_sqlite(jq, idx);
        sql.push_str(&format!(" AND {clause}"));
    }
    for group in &query.json_any {
        let clauses: Vec<String> = group.iter().map(|jq| json_clause_sqlite(jq, idx)).collect();
        sql.push_str(&format!(" AND {}", any_of(&clauses)));
    }
    if query.since_version.is_some() {
        sql.push_str(&format!(" AND r.version > ?{idx}"));
        *idx += 1;
    }
}

/// `clauses` ORed together, for a [`RecordQuery::json_any`] group:
/// `FALSE` when there are none.
fn any_of(clauses: &[String]) -> String {
    if clauses.is_empty() {
        "FALSE".to_string()
    } else {
        format!("({})", clauses.join(" OR "))
    }
}

/// `clause`, or its opposite for a query whose operator
/// [negates](QueryOp::negates) another. A test that is NULL where the path
/// doesn't resolve counts as not matching first.
fn negated(jq: &JsonQuery, clause: String) -> String {
    if jq.op.negates() {
        format!("NOT COALESCE({clause}, FALSE)")
    } else {
        clause
    }
}

/// A [`JsonQuery::record_key`] test, unnegated: `r.key` or the key of one
/// of its alias rows equals, or starts with, the string bound as `param`.
/// The prefix is compared exactly, as the JSON prefix test is: LIKE would
/// read `%` and `_` as wildcards, and on SQLite ignore ASCII case.
fn key_clause(jq: &JsonQuery, param: &str, postgres: bool) -> String {
    let test = |column: &str| match (jq.op, postgres) {
        (QueryOp::StartsWith | QueryOp::NotStartsWith, true) => {
            format!("starts_with({column}, {param})")
        }
        (QueryOp::StartsWith | QueryOp::NotStartsWith, false) => {
            format!("substr({column}, 1, length({param})) = {param}")
        }
        _ => format!("{column} = {param}"),
    };
    format!(
        "({} OR EXISTS (SELECT 1 FROM alias a WHERE a.record_id = r.id AND {}))",
        test("r.key"),
        test("a.key")
    )
}

/// One JSON predicate, numbering its placeholders from `*idx` as
/// [`add_json_query_args_sqlite`] binds them.
///
/// `json_each` unwraps whatever is at the path: one row per element for an
/// array and a single row for a scalar, so "contains" and "equals" are the
/// same predicate and the record's shape doesn't have to be known. Object
/// members are *excluded* (`typeof(jq.key) != 'text'`, an array's keys being
/// its integer indexes and a scalar's key NULL) to match postgres, where the
/// equivalent `.*` jsonpath can't use a GIN index; address a member by
/// putting its key in the query path.
///
/// A wildcard path's clause sits inside one `EXISTS` per wildcard
/// ([`wildcard_scopes_sqlite`]), and reads the member the last one steps to.
fn json_clause_sqlite(jq: &JsonQuery, idx: &mut usize) -> String {
    if jq.record_key {
        let at = *idx;
        *idx += 1;
        return negated(jq, key_clause(jq, &format!("?{at}"), false));
    }
    let (scopes, json, depth) = wildcard_scopes_sqlite(jq, idx);
    let clause = value_clause_sqlite(jq, &json, idx);
    negated(jq, format!("{scopes}{clause}{}", ")".repeat(depth)))
}

/// The `EXISTS (… WHERE` scopes that step into the members at each wildcard
/// [`PathStep`] in `jq`'s path, numbering the placeholders of their paths,
/// and a prefix's, from `*idx`; with the JSON the rest of the path reads,
/// and how many scopes to close. [`PathStep::Any`] takes every member of an
/// object and element of an array (a scalar's row has a NULL key);
/// [`PathStep::Prefix`], the members of an object whose key starts with
/// the prefix, compared exactly, as [`key_clause`] does. The JSON is
/// `r.json` without a wildcard; otherwise the member, as JSON text, which
/// `json_each`'s `value` is only for an object or an array.
fn wildcard_scopes_sqlite(jq: &JsonQuery, idx: &mut usize) -> (String, String, usize) {
    let mut scopes = String::new();
    let mut json = "r.json".to_string();
    let wildcards = jq.steps().filter(|step| step.is_wildcard());
    let mut depth = 0;
    for (level, step) in (1..).zip(wildcards) {
        depth = level;
        let w = format!("w{level}");
        let path = *idx;
        let members = match step {
            PathStep::Prefix(_) => {
                let p = path + 1;
                *idx += 2;
                format!("typeof({w}.key) = 'text' AND substr({w}.key, 1, length(?{p})) = ?{p}")
            }
            _ => {
                *idx += 1;
                format!("{w}.key IS NOT NULL")
            }
        };
        scopes.push_str(&format!(
            "EXISTS (SELECT 1 FROM json_each({json}, ?{path}) {w} WHERE {members} AND "
        ));
        json = format!(
            "(CASE {w}.type WHEN 'true' THEN 'true' WHEN 'false' THEN 'false' \
             WHEN 'object' THEN {w}.value WHEN 'array' THEN {w}.value \
             ELSE json_quote({w}.value) END)"
        );
    }
    (scopes, json, depth)
}

/// [`json_clause_sqlite`]'s test of the value at the rest of `jq`'s path in
/// `json`, unnegated.
fn value_clause_sqlite(jq: &JsonQuery, json: &str, idx: &mut usize) -> String {
    let at = *idx;
    match jq.op {
        QueryOp::Exists | QueryOp::Missing => {
            // `json_type` returns NULL only when the path doesn't resolve; a
            // JSON null yields the string 'null', so it counts as existing --
            // same as postgres' bare-path `@?`.
            *idx += 1;
            format!("json_type({json}, ?{at}) IS NOT NULL")
        }
        QueryOp::StartsWith | QueryOp::NotStartsWith => {
            // compared exactly, as postgres' `starts with` does: LIKE would
            // ignore ASCII case. `jq.type = 'text'` keeps a number from
            // matching as its text (4200 for the prefix "42").
            *idx += 2;
            format!(
                "EXISTS (SELECT 1 FROM json_each({json}, ?{at}) jq \
                 WHERE jq.type = 'text' AND substr(jq.value, 1, length(?{p})) = ?{p} \
                 AND typeof(jq.key) != 'text')",
                p = at + 1
            )
        }
        QueryOp::In | QueryOp::NotIn => {
            // an object's members give their keys, which are text; an array's
            // elements and a scalar give themselves, strings only
            *idx += 2;
            format!(
                "EXISTS (SELECT 1 FROM json_each({json}, ?{at}) jq \
                 WHERE CASE WHEN typeof(jq.key) = 'text' THEN jq.key \
                 WHEN jq.type = 'text' THEN jq.value END \
                 IN (SELECT value FROM json_each(?{})))",
                at + 1
            )
        }
        QueryOp::Equals | QueryOp::NotEquals => json_equals_clause_sqlite(&jq.value, json, idx),
    }
}

/// The [`QueryOp::Equals`] test for `value`, numbering placeholders from
/// `*idx`. Booleans and null are matched on `type` because sqlite renders
/// them as 1/0/NULL, which would also equal the numbers 1 and 0.
fn json_equals_clause_sqlite(value: &serde_json::Value, json: &str, idx: &mut usize) -> String {
    let at = *idx;
    let of_type = |ty: &str| {
        format!(
            "EXISTS (SELECT 1 FROM json_each({json}, ?{at}) jq \
             WHERE jq.type = '{ty}' AND typeof(jq.key) != 'text')"
        )
    };
    match value {
        // An array literal is an exact match, not a containment test: compare
        // the whole value at the path. `->` renders it as minified JSON, as
        // `json()` does the bound literal; unlike `json_extract`, it keeps a
        // string's quotes, so the string "[]" isn't the empty array.
        serde_json::Value::Array(_) => {
            *idx += 2;
            format!("{json} -> ?{at} = json(?{})", at + 1)
        }
        serde_json::Value::Bool(b) => {
            *idx += 1;
            of_type(if *b { "true" } else { "false" })
        }
        serde_json::Value::Null => {
            *idx += 1;
            of_type("null")
        }
        _ => {
            *idx += 2;
            format!(
                "EXISTS (SELECT 1 FROM json_each({json}, ?{at}) jq \
                 WHERE jq.value = ?{} AND typeof(jq.key) != 'text')",
                at + 1
            )
        }
    }
}

/// Encode the values for [`push_filter_sql_sqlite`]'s placeholders, in
/// the same order the clauses number them.
fn add_filter_args_sqlite<'q>(
    args: &mut sqlx::sqlite::SqliteArguments<'q>,
    query: &'q RecordQuery,
) -> Result<()> {
    use sqlx::Arguments;
    if let Some(fp) = &query.file_path {
        args.add(fp.as_str()).map_err(arg_err)?;
    }
    if let Some(p) = &query.path {
        args.add(p.as_str()).map_err(arg_err)?;
    }
    for p in query.paths.iter().flatten() {
        args.add(p.as_str()).map_err(arg_err)?;
    }
    if let Some(k) = &query.key {
        args.add(k.as_str()).map_err(arg_err)?;
    }
    if let Some(keys) = &query.keys {
        args.add(serde_json::to_string(keys).map_err(|e| Error::Other(e.to_string()))?)
            .map_err(arg_err)?;
    }
    if let Some(pairs) = &query.path_keys {
        args.add(serde_json::to_string(pairs).map_err(|e| Error::Other(e.to_string()))?)
            .map_err(arg_err)?;
    }
    if let Some(ts) = query.effective_type_names() {
        for t in ts {
            args.add(t.as_str()).map_err(arg_err)?;
        }
    }
    if let Some(text) = &query.text {
        // an FTS5 string: in `"`, a `"` doubled, nothing else special
        let lowered = text.to_ascii_lowercase();
        let phrase = format!("\"{}\"", lowered.replace('"', "\"\""));
        args.add(phrase).map_err(arg_err)?;
        args.add(format!("%{}%", crate::model::escape_like(&lowered)))
            .map_err(arg_err)?;
    }
    for jq in query
        .json_queries
        .iter()
        .chain(query.json_any.iter().flatten())
    {
        add_json_query_args_sqlite(args, jq)?;
    }
    if let Some(v) = query.since_version {
        args.add(v).map_err(arg_err)?;
    }
    Ok(())
}

/// The names an [`QueryOp::In`] query compares against, once
/// [`with_type_closures`] has expanded them.
fn expanded_names(jq: &JsonQuery) -> Result<Vec<String>> {
    match jq.types {
        None => Ok(jq.names()),
        Some(_) => Err(Error::Other(format!(
            "json query at {:?} has type names not expanded",
            jq.tokens
        ))),
    }
}

/// The paths of [`wildcard_scopes_sqlite`]'s scopes, each followed by its
/// prefix if it has one, then the path [`value_clause_sqlite`] reads.
fn add_json_paths_sqlite(
    args: &mut sqlx::sqlite::SqliteArguments<'_>,
    jq: &JsonQuery,
) -> Result<()> {
    use sqlx::Arguments;
    let mut wildcards = jq.steps().filter(|step| step.is_wildcard());
    for path in jq.sql_paths() {
        args.add(path).map_err(arg_err)?;
        if let Some(PathStep::Prefix(prefix)) = wildcards.next() {
            args.add(prefix.to_string()).map_err(arg_err)?;
        }
    }
    Ok(())
}

/// [`add_filter_args_sqlite`]'s values for one of the query's JSON
/// predicates, in the order its clause numbers them.
fn add_json_query_args_sqlite<'q>(
    args: &mut sqlx::sqlite::SqliteArguments<'q>,
    jq: &'q JsonQuery,
) -> Result<()> {
    use sqlx::Arguments;
    if jq.record_key {
        return args
            .add(jq.value.as_str().unwrap_or_default())
            .map_err(arg_err);
    }
    add_json_paths_sqlite(args, jq)?;
    match jq.op {
        // the path is the whole clause; nothing else to bind
        QueryOp::Exists | QueryOp::Missing => {}
        QueryOp::StartsWith | QueryOp::NotStartsWith => args
            .add(jq.value.as_str().unwrap_or_default())
            .map_err(arg_err)?,
        QueryOp::In | QueryOp::NotIn => args
            .add(serde_json::Value::from(expanded_names(jq)?).to_string())
            .map_err(arg_err)?,
        QueryOp::Equals | QueryOp::NotEquals => match &jq.value {
            // the `type` clause carries these; no value to bind
            serde_json::Value::Bool(_) | serde_json::Value::Null => {}
            // the whole array, rendered as JSON text for `json()`
            serde_json::Value::Array(_) => args.add(jq.value.to_string()).map_err(arg_err)?,
            serde_json::Value::String(s) => args.add(s.as_str()).map_err(arg_err)?,
            serde_json::Value::Number(n) => {
                if let Some(i) = n.as_i64() {
                    args.add(i).map_err(arg_err)?;
                } else {
                    args.add(n.as_f64().unwrap_or_default()).map_err(arg_err)?;
                }
            }
            // arrays/objects can't be compared element-wise; match their text
            other => args.add(other.to_string()).map_err(arg_err)?,
        },
    }
    Ok(())
}

async fn find_sqlite(
    exec: impl sqlx::SqliteExecutor<'_>,
    worktree_id: i64,
    query: &RecordQuery,
) -> Result<Vec<Record>> {
    let ids = WorktreeFilter::ids_sql(query.worktrees.as_ref());
    use sqlx::Arguments;
    let RecordQuery { after, limit, .. } = query;
    let mut sql = String::from(
        "SELECT r.key_id AS id, v.worktree_id, r.file_path, r.path, r.key, r.commit_id, \
         json(r.json) AS json, r.version, r.deleted, r.conflict FROM record r",
    );
    sql.push_str(&view_join(false, &ids));
    sql.push_str(" WHERE ");
    sql.push_str(&visible(false, &ids));
    sql.push_str(&layer_sql(query));
    let mut idx: usize = 4;
    push_filter_sql_sqlite(&mut sql, query, &mut idx);
    if after.is_some() {
        // Keyset cursor over the `ORDER BY` below. Row-value comparison
        // (sqlite >= 3.15) is the whole predicate, so the anchor row
        // itself need not still exist -- a record deleted between pages
        // doesn't strand the walk. `file_path` is in the tuple because
        // the unique index is per (worktree, file, path, key): two files
        // may hold the same (path, key), and without the tiebreak a page
        // ending on the first would resume past the second, dropping it
        // silently. sqlite's default BINARY collation
        // compares UTF-8 bytes, which is the ordering the page token
        // promises and the other two implementations reproduce.
        let cols = after.as_ref().expect("checked").columns();
        let binds: Vec<String> = (0..cols.len()).map(|i| format!("?{}", idx + i)).collect();
        sql.push_str(&format!(
            " AND ({}) > ({})",
            cols.join(", "),
            binds.join(", ")
        ));
        idx += cols.len();
    }
    // Total order, whatever the cursor constrains: this is the unique
    // index rearranged, so no two rows tie and a page boundary always
    // falls in a well-defined place. `r.id` is the final tiebreak
    // because that index is *partial* -- with `include_conflicts` the
    // two sides of a contested record share all four columns, and
    // without it nothing ties, so it costs nothing when off.
    sql.push_str(" ORDER BY r.path, r.key, r.file_path, v.worktree_id, r.id");
    if limit.is_some() {
        sql.push_str(&format!(" LIMIT ?{idx}"));
        idx += 1;
    }
    let _ = idx; // silence unused-assignment lint when the last bind isn't used

    let mut args = sqlx::sqlite::SqliteArguments::default();
    let scope = WorktreeScope::new(worktree_id, query.worktrees.as_ref());
    args.add(scope.id).map_err(arg_err)?;
    args.add(scope.origin).map_err(arg_err)?;
    args.add(scope.branch).map_err(arg_err)?;
    add_filter_args_sqlite(&mut args, query)?;
    if let Some(c) = after {
        args.add(c.path.as_str()).map_err(arg_err)?;
        args.add(c.key.as_str()).map_err(arg_err)?;
        if c.columns().len() > 2 {
            args.add(c.file_path.as_deref().unwrap_or_default())
                .map_err(arg_err)?;
        }
        if c.columns().len() > 3 {
            args.add(c.worktree_id.unwrap_or_default())
                .map_err(arg_err)?;
        }
    }
    if let Some(n) = limit {
        args.add(*n).map_err(arg_err)?;
    }
    let rows = sqlx::query_as_with::<_, FoundColumns, _>(&sql, args)
        .fetch_all(exec)
        .await?;

    rows.into_iter().map(Record::try_from).collect()
}

/// Why `text`, a [`RecordQuery::text`], can't be searched for, if it
/// can't: longer than [`MAX_SEARCH_CHARS`]; with a line break, which
/// separates a record's values in the index, or a NUL, which Postgres text
/// can't hold; or without [`MIN_SEARCH_CHARS`] letters or digits in a row,
/// which a trigram index needs.
fn check_search(text: &str) -> Result<()> {
    let refuse = |shown: String, reason: String| {
        Err(Error::InvalidSearch {
            text: shown,
            reason,
        })
    };
    if text.chars().count() > MAX_SEARCH_CHARS {
        let shown = text.chars().take(MAX_SEARCH_CHARS).chain(['…']).collect();
        return refuse(
            shown,
            format!("it's longer than {MAX_SEARCH_CHARS} characters"),
        );
    }
    if text.contains(['\n', '\0']) {
        return refuse(text.to_string(), "it has a line break or a NUL".to_string());
    }
    let run = text
        .split(|c: char| !c.is_alphanumeric())
        .map(|word| word.chars().count())
        .max()
        .unwrap_or(0);
    if run < MIN_SEARCH_CHARS {
        let reason = format!("it needs {MIN_SEARCH_CHARS} letters or digits in a row");
        return refuse(text.to_string(), reason);
    }
    Ok(())
}

/// [`check_search`] of `query`'s text, if it has one.
fn check_text(query: &RecordQuery) -> Result<()> {
    query
        .text
        .as_deref()
        .map(check_search)
        .transpose()
        .map(drop)
}

/// The URLs of a record's discovery sources, as `idx_record_sources_gin`
/// (migration 13) indexes them. The planner uses the index only for this
/// exact expression.
#[cfg(feature = "postgres")]
const SOURCE_URLS: &str =
    "jsonb_path_query_array(r.json, 'strict $.metadata.discovery.sources.keyvalue().key', '{}', true)";

/// Postgres twin of [`push_filter_sql_sqlite`]: append the shared
/// record-filter clauses to `sql`, numbering placeholders from `*idx`
/// in exactly the order [`add_filter_args_pg`] encodes their values.
#[cfg(feature = "postgres")]
fn push_filter_sql_pg(sql: &mut String, query: &RecordQuery, idx: &mut usize) {
    let alias_active = query.alias_active();
    if !query.include_deleted {
        sql.push_str(" AND r.deleted = FALSE");
    }
    if !query.include_conflicts {
        sql.push_str(" AND r.conflict IS NULL");
    }
    if query.file_path.is_some() {
        sql.push_str(&file_clause(query, &format!("${idx}")));
        *idx += 1;
    }
    if query.path.is_some() {
        sql.push_str(&format!(" AND r.path = ${idx}"));
        *idx += 1;
    }
    if query.paths.is_some() {
        sql.push_str(&format!(" AND r.path = ANY(${idx}::text[])"));
        *idx += 1;
    }
    if query.key.is_some() {
        if alias_active {
            sql.push_str(&format!(
                " AND (r.key = ${idx} OR EXISTS (SELECT 1 FROM alias a WHERE a.record_id = r.id AND a.key = ${idx}))"
            ));
        } else {
            sql.push_str(&format!(" AND r.key = ${idx}"));
        }
        *idx += 1;
    }
    if query.keys.is_some() {
        if query.alias {
            // as on SQLite
            sql.push_str(&format!(
                " AND r.key IN (SELECT unnest(${idx}::text[]) UNION SELECT ar.key FROM alias a \
                 JOIN record ar ON ar.id = a.record_id WHERE a.key = ANY(${idx}::text[]))"
            ));
        } else {
            sql.push_str(&format!(" AND r.key = ANY(${idx}::text[])"));
        }
        *idx += 1;
    }
    if query.path_keys.is_some() {
        sql.push_str(&format!(
            " AND (r.path, r.key) IN (SELECT * FROM unnest(${idx}::text[], ${}::text[]))",
            *idx + 1
        ));
        *idx += 2;
    }
    if query.effective_type_names().is_some() {
        // `?|` (jsonb key-exists-any) is served by the GIN expression
        // index over `(json -> 'type')`; see the migrations. (`?` here
        // is a jsonb operator, not a bind placeholder — Postgres binds
        // are `$N`.)
        sql.push_str(&format!(" AND r.json -> 'type' ?| ${idx}::text[]"));
        *idx += 1;
    }
    if query.text.is_some() {
        // the text has its ASCII letters lowered, as the pattern does; `\`
        // is LIKE's escape by default, which `escape_like` uses
        // and for a queued record, its current text, not the index's
        sql.push_str(&format!(
            " AND r.id IN (SELECT t.id FROM record_text t WHERE t.body LIKE ${idx} \
             AND NOT EXISTS (SELECT 1 FROM record_text_pending p WHERE p.id = t.id) \
             UNION ALL SELECT p.id FROM record_text_pending p \
             JOIN record q ON q.id = p.id WHERE record_body(q.key, q.json) LIKE ${idx})"
        ));
        *idx += 1;
    }
    for jq in &query.json_queries {
        let clause = json_clause_pg(jq, idx);
        sql.push_str(&format!(" AND {clause}"));
    }
    for group in &query.json_any {
        let clauses: Vec<String> = group.iter().map(|jq| json_clause_pg(jq, idx)).collect();
        sql.push_str(&format!(" AND {}", any_of(&clauses)));
    }
    if query.since_version.is_some() {
        sql.push_str(&format!(" AND r.version > ${idx}"));
        *idx += 1;
    }
}

/// One JSON predicate, numbering its placeholders from `*idx` as
/// [`add_json_query_args_pg`] binds them.
///
/// `@?` is the *operator* form of `jsonb_path_exists`, and unlike the function
/// call it can be served by a GIN index over `json` (measured: Bitmap Index
/// Scan vs Seq Scan, and identical plans when no index exists). It takes no
/// `vars`, so the value is written into the jsonpath itself — still one bound
/// parameter. SQL/JSON path in `lax` mode (the default) unwraps arrays and
/// wraps scalars, so `[*]` covers both. A negated test can't use an index.
#[cfg(feature = "postgres")]
fn json_clause_pg(jq: &JsonQuery, idx: &mut usize) -> String {
    let at = *idx;
    let clause = if jq.record_key {
        *idx += 1;
        key_clause(jq, &format!("${at}::text"), true)
    } else if jq.indexed_key().is_some() {
        // the key-existence `?` the sources index serves
        *idx += 1;
        format!("{SOURCE_URLS} ? ${at}")
    } else if matches!(jq.op, QueryOp::In | QueryOp::NotIn) {
        *idx += 2;
        let value = format!("r.json #> ${at}::text[]");
        format!(
            "EXISTS (SELECT 1 FROM (\
             SELECT e #>> '{{}}' AS v FROM jsonb_array_elements(\
             CASE WHEN jsonb_typeof({value}) = 'array' THEN {value} END) e \
             WHERE jsonb_typeof(e) = 'string' \
             UNION ALL SELECT jsonb_object_keys(\
             CASE WHEN jsonb_typeof({value}) = 'object' THEN {value} END) \
             UNION ALL SELECT {value} #>> '{{}}' WHERE jsonb_typeof({value}) = 'string'\
             ) i WHERE i.v = ANY(${}::text[]))",
            at + 1
        )
    } else if jq.is_exact() {
        // Exact array match. `#>` equality is structural but can't use an
        // index, so it rides behind a containment pre-filter, which can:
        // every element of an equal array is contained, so the pre-filter
        // never drops a match.
        *idx += 3;
        format!(
            "(r.json @> ${at}::jsonb AND r.json #> ${}::text[] = ${}::jsonb)",
            at + 1,
            at + 2
        )
    } else {
        *idx += 1;
        format!("r.json @? ${at}::jsonpath")
    };
    negated(jq, clause)
}

/// [`add_filter_args_pg`]'s values for one of the query's JSON predicates, in
/// the order its clause numbers them.
#[cfg(feature = "postgres")]
fn add_json_query_args_pg(args: &mut sqlx::postgres::PgArguments, jq: &JsonQuery) -> Result<()> {
    use sqlx::Arguments;
    if jq.record_key {
        args.add(jq.value.as_str().unwrap_or_default())
            .map_err(arg_err)?;
    } else if let Some(key) = jq.indexed_key() {
        args.add(key).map_err(arg_err)?;
    } else if matches!(jq.op, QueryOp::In | QueryOp::NotIn) {
        args.add(jq.tokens.clone()).map_err(arg_err)?;
        args.add(expanded_names(jq)?).map_err(arg_err)?;
    } else if jq.is_exact() {
        args.add(jq.containment()).map_err(arg_err)?;
        args.add(jq.tokens.clone()).map_err(arg_err)?;
        args.add(jq.value.clone()).map_err(arg_err)?;
    } else {
        args.add(jq.jsonpath()).map_err(arg_err)?;
    }
    Ok(())
}

/// Encode the values for [`push_filter_sql_pg`]'s placeholders, in the
/// same order the clauses number them.
#[cfg(feature = "postgres")]
fn add_filter_args_pg(args: &mut sqlx::postgres::PgArguments, query: &RecordQuery) -> Result<()> {
    use sqlx::Arguments;
    if let Some(fp) = &query.file_path {
        args.add(fp.as_str()).map_err(arg_err)?;
    }
    if let Some(p) = &query.path {
        args.add(p.as_str()).map_err(arg_err)?;
    }
    if let Some(ps) = &query.paths {
        args.add(ps.as_slice()).map_err(arg_err)?;
    }
    if let Some(k) = &query.key {
        args.add(k.as_str()).map_err(arg_err)?;
    }
    if let Some(keys) = &query.keys {
        args.add(keys.as_slice()).map_err(arg_err)?;
    }
    if let Some(pairs) = &query.path_keys {
        let (paths, keys): (Vec<&str>, Vec<&str>) =
            pairs.iter().map(|(p, k)| (p.as_str(), k.as_str())).unzip();
        args.add(paths).map_err(arg_err)?;
        args.add(keys).map_err(arg_err)?;
    }
    if let Some(ts) = query.effective_type_names() {
        args.add(ts).map_err(arg_err)?;
    }
    if let Some(text) = &query.text {
        let pattern = format!(
            "%{}%",
            crate::model::escape_like(&text.to_ascii_lowercase())
        );
        args.add(pattern).map_err(arg_err)?;
    }
    for jq in query
        .json_queries
        .iter()
        .chain(query.json_any.iter().flatten())
    {
        add_json_query_args_pg(args, jq)?;
    }
    if let Some(v) = query.since_version {
        args.add(v).map_err(arg_err)?;
    }
    Ok(())
}

/// A Postgres page of [`find`]: its `WITH`, if any, the select of its
/// rows' ids and worktrees, sorted and limited, and their arguments.
#[cfg(feature = "postgres")]
struct PagePg {
    with: String,
    ids: String,
    args: sqlx::postgres::PgArguments,
}

/// What [`find_pg`] selects of a page's rows, as `p` joined to `r`.
#[cfg(feature = "postgres")]
const PAGE_COLUMNS: &str = "r.key_id AS id, p.worktree_id, r.file_path, r.path, r.key, \
     r.commit_id, r.json::text AS json, r.version, r.deleted, r.conflict";

/// The order of a page's rows: byte-wise, as [`page_pg`] explains.
#[cfg(feature = "postgres")]
const PAGE_ORDER: &str =
    "r.path COLLATE \"C\", r.key COLLATE \"C\", r.file_path COLLATE \"C\", p.worktree_id, r.id";

#[cfg(feature = "postgres")]
async fn find_pg(
    exec: impl sqlx::PgExecutor<'_>,
    worktree_id: i64,
    query: &RecordQuery,
    cached: bool,
) -> Result<Vec<Record>> {
    let PagePg { with, ids, args } = page_pg(worktree_id, query)?;
    let sql = format!(
        "{with}SELECT {PAGE_COLUMNS} FROM ({ids}) p JOIN record r ON r.id = p.id \
         ORDER BY {PAGE_ORDER}"
    );
    // Planned with the values bound: unnamed, or `cached` in a [`snapshot`].
    // A generic plan can't see the type list's length or how many worktrees
    // the scope matches, and probes the GIN index once per segment. sqlx runs
    // a cached statement whose text matches, unnamed or not, so the cached
    // one's text is its own.
    let sql = match cached {
        true => format!("/* snapshot */ {sql}"),
        false => sql,
    };
    let rows = sqlx::query_as_with::<_, FoundColumns, _>(&sql, args)
        .persistent(cached)
        .fetch_all(exec)
        .await?;
    rows.into_iter().map(Record::try_from).collect()
}

/// [`find_pg`]'s page, and the worktrees it covers as [`Store::covered`]
/// reads them, in one statement: a page across worktrees in one round
/// trip, not two.
#[cfg(feature = "postgres")]
async fn first_page_pg(
    exec: impl sqlx::PgExecutor<'_>,
    worktree_id: i64,
    query: &RecordQuery,
) -> Result<FirstPage> {
    let covered = crate::db::pg(&crate::db::store::covered_sql(&WorktreeFilter::ids_sql(
        query.worktrees.as_ref(),
    )));
    let PagePg { with, ids, args } = page_pg(worktree_id, query)?;
    // the hidden rows' CTE, with a cursor, then the page's
    let ctes = match with.is_empty() {
        true => "WITH ".to_string(),
        false => format!("{}, ", with.trim_end()),
    };
    // kinds 0-2 are the coverage's rows, 3 the page's, in its order
    let sql = format!(
        "{ctes}page AS MATERIALIZED (SELECT {PAGE_COLUMNS}, \
         row_number() OVER (ORDER BY {PAGE_ORDER}) AS pos \
         FROM ({ids}) p JOIN record r ON r.id = p.id) \
         SELECT CAST(3 AS BIGINT) AS kind, pos, id, worktree_id, file_path, path, key, \
         commit_id, json, version, deleted, conflict, CAST(NULL AS BIGINT) AS a, \
         CAST(NULL AS BIGINT) AS b, CAST(NULL AS BIGINT) AS c, CAST(NULL AS BIGINT) AS d, \
         CAST(NULL AS BIGINT) AS e FROM page \
         UNION ALL SELECT c.kind, 0, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, \
         NULL, NULL, c.a, c.b, c.c, c.d, c.e FROM ({covered}) c \
         ORDER BY 1, 2, 13"
    );
    let rows: Vec<FirstRow> = sqlx::query_as_with(&sql, args).fetch_all(exec).await?;
    let mut records = Vec::new();
    let mut coverage = Vec::new();
    for row in rows {
        match row.kind {
            3 => records.push(Record::try_from(row.found()?)?),
            _ => coverage.push(row.covered()?),
        }
    }
    Ok(FirstPage {
        records,
        coverage: Some(crate::db::store::coverage_of(coverage)),
    })
}

/// A row of [`first_page_pg`]'s statement: a page's record (`kind` 3) or a
/// [`crate::db::tables::CoveredRow`], the other's columns NULL.
#[cfg(feature = "postgres")]
#[derive(sqlx::FromRow)]
struct FirstRow {
    kind: i64,
    id: Option<i64>,
    worktree_id: Option<i64>,
    file_path: Option<String>,
    path: Option<String>,
    key: Option<String>,
    commit_id: Option<CommitId>,
    json: Option<String>,
    version: Option<i64>,
    deleted: Option<bool>,
    conflict: Option<String>,
    a: Option<i64>,
    b: Option<i64>,
    c: Option<i64>,
    d: Option<i64>,
    e: Option<i64>,
}

#[cfg(feature = "postgres")]
impl FirstRow {
    fn found(self) -> Result<FoundColumns> {
        Ok(FoundColumns {
            id: present(self.id)?,
            worktree_id: present(self.worktree_id)?,
            file_path: present(self.file_path)?,
            path: present(self.path)?,
            key: present(self.key)?,
            commit_id: self.commit_id,
            json: present(self.json)?,
            version: present(self.version)?,
            deleted: present(self.deleted)?,
            conflict: self.conflict,
        })
    }

    fn covered(self) -> Result<crate::db::tables::CoveredRow> {
        Ok((
            self.kind,
            present(self.a)?,
            present(self.b)?,
            present(self.c)?,
            present(self.d)?,
            self.e,
        ))
    }
}

/// `value`, which its row's kind always has.
#[cfg(feature = "postgres")]
fn present<T>(value: Option<T>) -> Result<T> {
    value
        .ok_or_else(|| sqlx::Error::Decode("a NULL where its row's kind has a value".into()).into())
}

/// [`find_pg`]'s page, built for it and [`first_page_pg`].
#[cfg(feature = "postgres")]
fn page_pg(worktree_id: i64, query: &RecordQuery) -> Result<PagePg> {
    let ids = WorktreeFilter::ids_sql(query.worktrees.as_ref());
    use sqlx::Arguments;
    let RecordQuery { after, limit, .. } = query;
    // The page is found from ids and sort keys, then joined to the rest of
    // its rows: Postgres computes the select list below the sort, so every
    // candidate's JSON would be rendered and carried through the anti-join.
    // SQLite computes it only for the rows the limit keeps, so its arm
    // doesn't need this.
    // with a cursor, the views would otherwise be planned once a row;
    // SQLite plans them well, and materializing costs it every page
    let across = query.worktrees.is_some() && after.is_some();
    let mut sql = String::from("SELECT r.id, v.worktree_id FROM record r");
    sql.push_str(&view_join(true, &ids));
    sql.push_str(" WHERE ");
    match across {
        true => sql.push_str(VISIBLE_ACROSS),
        false => sql.push_str(&visible(true, &ids)),
    }
    sql.push_str(&layer_sql(query));
    let mut idx: usize = 4;
    push_filter_sql_pg(&mut sql, query, &mut idx);
    if after.is_some() {
        // Keyset cursor; see the sqlite arm. `COLLATE "C"` here and on
        // the `ORDER BY` below pins byte-wise ordering: the database's
        // default collation is locale-dependent (`en_US.UTF-8` sorts
        // "é" before "z", byte order after), and a page token minted by
        // the sqlite or python implementation has to mean the same thing
        // here or a walk would skip or repeat records.
        let cols = after.as_ref().expect("checked").columns();
        // `COLLATE "C"` on the text columns only -- worktree_id is a
        // BIGINT and collating it is an error.
        let compared: Vec<String> = cols
            .iter()
            .map(|c| {
                if *c == "v.worktree_id" {
                    (*c).to_string()
                } else {
                    format!("{c} COLLATE \"C\"")
                }
            })
            .collect();
        let binds: Vec<String> = (0..cols.len()).map(|i| format!("${}", idx + i)).collect();
        sql.push_str(&format!(
            " AND ({}) > ({})",
            compared.join(", "),
            binds.join(", ")
        ));
        idx += cols.len();
    }
    // `r.id` last -- see the sqlite arm.
    if limit.is_some() {
        sql.push_str(&format!(
            " ORDER BY r.path COLLATE \"C\", r.key COLLATE \"C\", \
             r.file_path COLLATE \"C\", v.worktree_id, r.id LIMIT ${idx}"
        ));
        idx += 1;
    }
    let _ = idx;
    let with = match across {
        true => hidden_cte(&ids),
        false => String::new(),
    };

    let mut args = sqlx::postgres::PgArguments::default();
    let scope = WorktreeScope::new(worktree_id, query.worktrees.as_ref());
    args.add(scope.id).map_err(arg_err)?;
    args.add(scope.origin).map_err(arg_err)?;
    args.add(scope.branch).map_err(arg_err)?;
    add_filter_args_pg(&mut args, query)?;
    if let Some(c) = after {
        args.add(c.path.as_str()).map_err(arg_err)?;
        args.add(c.key.as_str()).map_err(arg_err)?;
        if c.columns().len() > 2 {
            args.add(c.file_path.as_deref().unwrap_or_default())
                .map_err(arg_err)?;
        }
        if c.columns().len() > 3 {
            args.add(c.worktree_id.unwrap_or_default())
                .map_err(arg_err)?;
        }
    }
    if let Some(n) = limit {
        args.add(*n).map_err(arg_err)?;
    }
    Ok(PagePg {
        with,
        ids: sql,
        args,
    })
}

/// Run a facet aggregation: group the records matching `query` by the
/// value at `spec.group`, count distinct records per group, and per
/// facet column per (group, member-values) combination.
///
/// Issues one `COUNT` for [`FacetRows::total`], one aggregation for the
/// per-group counts, and one per facet column, all sharing the same
/// filter clauses as [`find`] (minus `after` / `limit`, which have no
/// meaning in an aggregation). Values come back as extracted --
/// canonicalizing keys and merging spelling variants is the caller's
/// business.
pub(crate) async fn facet(
    db: &Db,
    worktree_id: i64,
    query: &RecordQuery,
    spec: &FacetSpec,
) -> Result<FacetRows> {
    check_text(query)?;
    check_reset(db, worktree_id, query).await?;
    let expanded = with_type_closures(db, worktree_id, query).await?;
    let query = expanded.as_ref().unwrap_or(query);
    match db.pool() {
        Pool::Sqlite(pool) => facet_sqlite(pool, worktree_id, query, spec).await,
        #[cfg(feature = "postgres")]
        Pool::Postgres(pool) => facet_pg(pool, worktree_id, query, spec).await,
    }
}

/// Parse a facet value rendered as JSON text back into a value.
fn parse_facet_value(text: &str) -> Result<serde_json::Value> {
    serde_json::from_str(text)
        .map_err(|e| Error::Other(format!("facet value {text:?} is not valid JSON: {e}")))
}

/// The value one `json_each` lateral row contributes under the facet
/// extraction rule, rendered as JSON text so every shape survives
/// `GROUP BY` and the trip back out: an object member's *key* (a JSON
/// string -- the `type` typeRef-map convention), a container element
/// verbatim, `true` / `false` / `null` by name (sqlite otherwise
/// renders them as 1 / 0 / NULL, colliding with the numbers 1 and 0),
/// and any other scalar through `json_quote`. A row [`FacetSpec::missing`]'s
/// `LEFT JOIN` made up for a record without a value is SQL NULL.
fn facet_value_sqlite(alias: &str) -> String {
    format!(
        "CASE WHEN {alias}.type IS NULL THEN NULL \
         WHEN typeof({alias}.key) = 'text' THEN json_quote({alias}.key) \
         WHEN {alias}.type IN ('object','array') THEN {alias}.value \
         WHEN {alias}.type IN ('true','false','null') THEN {alias}.type \
         ELSE json_quote({alias}.value) END"
    )
}

/// The `json_each` arguments expanding `path` on sqlite, taking placeholder
/// `*idx` and advancing it unless `path` is the record's own path, which
/// binds nothing.
fn facet_source_sqlite(path: &FacetPath, idx: &mut usize) -> String {
    if path.record_path {
        return "json_quote(r.path)".to_string();
    }
    let i = *idx;
    *idx += 1;
    format!("r.json, ?{i}")
}

/// The jsonb `path` reads on postgres, taking placeholder `*idx` and
/// advancing it unless `path` is the record's own path, which binds nothing.
#[cfg(feature = "postgres")]
fn facet_source_pg(path: &FacetPath, idx: &mut usize) -> String {
    if path.record_path {
        return "to_jsonb(r.path)".to_string();
    }
    let i = *idx;
    *idx += 1;
    format!("r.json #> ${i}::text[]")
}

async fn facet_sqlite(
    pool: &sqlx::Pool<sqlx::Sqlite>,
    worktree_id: i64,
    query: &RecordQuery,
    spec: &FacetSpec,
) -> Result<FacetRows> {
    let mut tx = snapshot(pool, Snapshot::Facet).await?;
    let rows = facet_sqlite_in(&mut tx, worktree_id, query, spec).await;
    // Rolling back the creation of a table aborts the statements every other
    // connection to a shared cache (`sqlite::memory:`) is stepping.
    let ended = drop_facet_tables(tx).await;
    let rows = rows?;
    ended?;
    Ok(rows)
}

/// Drop the temporary tables a facet on sqlite makes, and commit `tx`.
async fn drop_facet_tables(mut tx: sqlx::Transaction<'_, sqlx::Sqlite>) -> Result<()> {
    for drop in [
        "DROP TABLE IF EXISTS temp.facet_rows",
        "DROP TABLE IF EXISTS temp.facet_types",
    ] {
        sqlx::query(drop).execute(&mut *tx).await?;
    }
    tx.commit().await?;
    Ok(())
}

/// [`facet_sqlite`]'s aggregation in `tx`, which keeps its temporary tables.
async fn facet_sqlite_in(
    tx: &mut sqlx::Transaction<'_, sqlx::Sqlite>,
    worktree_id: i64,
    query: &RecordQuery,
    spec: &FacetSpec,
) -> Result<FacetRows> {
    let ids = WorktreeFilter::ids_sql(query.worktrees.as_ref());
    use sqlx::Arguments;
    let scope = WorktreeScope::new(worktree_id, query.worktrees.as_ref());
    let covered = facet_coverage(tx, query, &scope).await?;
    // across separate repositories the rule leaves nothing out: each view's rows
    let resolve = covered.as_ref().is_some_and(across::Covered::may_drop);
    let mut sql = match resolve {
        true => facet_candidates_sql(false, &ids),
        false => facet_rows_sql(false, &ids),
    };
    sql.push_str(&layer_sql(query));
    let rows_query = candidates_query(resolve, query);
    let mut idx: usize = 4;
    push_filter_sql_sqlite(&mut sql, &rows_query, &mut idx);
    let _ = idx;
    let mut args = sqlx::sqlite::SqliteArguments::default();
    args.add(scope.id).map_err(arg_err)?;
    args.add(scope.origin.clone()).map_err(arg_err)?;
    args.add(scope.branch.clone()).map_err(arg_err)?;
    add_filter_args_sqlite(&mut args, &rows_query)?;
    if let Some(covered) = covered.as_ref().filter(|_| resolve) {
        // enough to choose how the rule reads them
        let probe = format!("{sql} LIMIT {}", across::every_row_past() + 1);
        let candidates = sqlx::query_scalar_with(&probe, args)
            .fetch_all(&mut **tx)
            .await?;
        across_tables(tx, covered, candidates, spec, query).await?;
    } else {
        sqlx::query_with(&facet_rows_table(false, &sql), args)
            .execute(&mut **tx)
            .await?;
        if let Some(covered) = covered.as_ref().filter(|_| rolls_up(spec)) {
            across_types_table(tx, covered, query).await?;
        }
    }
    let (total,): (i64,) = sqlx::query_as(FACET_TOTAL).fetch_one(&mut **tx).await?;

    let groups = facet_aggregate_sqlite(tx, worktree_id, query, spec, &[]).await?;
    let mut columns = Vec::with_capacity(spec.columns.len());
    for members in &spec.columns {
        columns.push(facet_aggregate_sqlite(tx, worktree_id, query, spec, members).await?);
    }
    Ok(FacetRows {
        total,
        groups,
        columns,
    })
}

/// The worktrees a facet's rows are resolved over by git's rule: those a
/// read across covers; none for one worktree's view, or for a read over a
/// branch's prefix, which takes each side's rows once the branch is found
/// fresh.
async fn facet_coverage<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    query: &RecordQuery,
    scope: &WorktreeScope,
) -> Result<Option<across::Covered>> {
    match (&query.worktrees, query.layered) {
        (Some(_), None) => Ok(Some(load_covered(tx, scope).await?)),
        (_, Some(pair)) => {
            crate::layers::check(tx, pair, query.worktrees.as_ref()).await?;
            Ok(None)
        }
        (None, None) => Ok(None),
    }
}

/// The records visible in some worktree of the scope, each once, to which
/// the caller appends the filters' `WHERE` clauses, for [`facet_rows_table`].
fn facet_rows_sql(pg: bool, ids: &str) -> String {
    format!(
        "SELECT DISTINCT r.id, r.path, r.key FROM record r{} WHERE {}",
        view_join(pg, ids),
        visible(pg, ids)
    )
}

/// The ids of the covered segments' rows, to which the caller appends the
/// filters' `WHERE` clauses: a read across worktrees' facet candidates,
/// which [`across_tables`] resolves.
fn facet_candidates_sql(pg: bool, ids: &str) -> String {
    format!(
        "SELECT r.id FROM record r WHERE r.segment_id IN (SELECT v.segment_id FROM {} v)",
        views(pg, ids)
    )
}

/// `query` for a facet's rows statement: without a file filter restricting
/// one worktree where it's [`facet_candidates_sql`], which reads no view;
/// the rule's reading applies that one ([`across::FileFilter`]).
fn candidates_query(resolve: bool, query: &RecordQuery) -> std::borrow::Cow<'_, RecordQuery> {
    match (resolve, query.file_worktree) {
        (true, Some(_)) => std::borrow::Cow::Owned(RecordQuery {
            file_path: None,
            file_worktree: None,
            ..query.clone()
        }),
        _ => std::borrow::Cow::Borrowed(query),
    }
}

/// Whether `spec` rolls a path up by type.
fn rolls_up(spec: &FacetSpec) -> bool {
    spec.group.rollup || spec.columns.iter().flatten().any(|m| m.rollup)
}

/// Make the tables a facet across worktrees reads, git's rule resolving
/// them ([`across::Covered`]): `facet_rows`, as [`facet_rows_table`]
/// does, from those of the rows `candidates` some worktree `covered`
/// holds shows and the rule keeps, or past [`across::every_row_past`] of
/// them, from every row it keeps that `query`'s filters match; and when
/// `spec` rolls up, `facet_types`, the `/types` rows `query`'s file filter
/// passes that it keeps.
async fn across_tables<DB: AcrossReads>(
    tx: &mut sqlx::Transaction<'_, DB>,
    covered: &across::Covered,
    candidates: Vec<i64>,
    spec: &FacetSpec,
    query: &RecordQuery,
) -> Result<()> {
    let file = covered.file_filter(query);
    let types = if candidates.len() > across::every_row_past() {
        // the types are among the rows it reads; `kept_every` applies the
        // file filter, which a statement without views can't for one worktree
        let kept = covered.kept_every(tx, &file).await?;
        let rest = RecordQuery {
            file_path: None,
            file_worktree: None,
            ..query.clone()
        };
        DB::filtered_rows(tx, &rest, kept.rows).await?;
        Some(kept.types)
    } else {
        let kept = covered.kept(tx, candidates, &file).await?;
        let rows = facet_rows_table(DB::POSTGRES, "SELECT id, path, key FROM record WHERE {ids}");
        DB::exec_ids(tx, &rows, &kept).await?;
        None
    };
    if rolls_up(spec) {
        let types = match types {
            Some(types) => types,
            None => across_types(tx, covered, &file).await?,
        };
        DB::exec_ids(tx, FACET_TYPES_TABLE, &types).await?;
    }
    Ok(())
}

/// Make `facet_types` for a facet across worktrees: the `/types` rows
/// `query`'s file filter passes that a read across the worktrees `covered`
/// holds keeps.
async fn across_types_table<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    covered: &across::Covered,
    query: &RecordQuery,
) -> Result<()> {
    let types = across_types(tx, covered, &covered.file_filter(query)).await?;
    DB::exec_ids(tx, FACET_TYPES_TABLE, &types).await
}

/// `facet_types` from the ids `Store::exec_ids` binds.
const FACET_TYPES_TABLE: &str =
    "CREATE TEMP TABLE facet_types AS SELECT id FROM record WHERE {ids}";

/// Make the temporary table `facet_rows` from [`facet_rows_sql`]: each
/// row's id, and `k` numbering its `(path, key)`, which its copies in other
/// files, worktrees or repositories share. A row many worktrees' views
/// share is checked in each, but counted from once. `k` follows the
/// byte-wise order [`find`] pages in, which a sample takes its first
/// records by.
fn facet_rows_table(pg: bool, rows: &str) -> String {
    let order = if pg {
        "path COLLATE \"C\", key COLLATE \"C\""
    } else {
        "path, key"
    };
    format!(
        "CREATE TEMP TABLE facet_rows AS \
         SELECT id, DENSE_RANK() OVER (ORDER BY {order}) AS k FROM ({rows}) t"
    )
}

/// Make `facet_rows` from those of the rows `kept` that `query`'s
/// filters match.
async fn filtered_rows_sqlite(
    tx: &mut sqlx::Transaction<'_, sqlx::Sqlite>,
    query: &RecordQuery,
    kept: Vec<i64>,
) -> Result<()> {
    use sqlx::Arguments;
    let mut rows = String::from(
        "SELECT r.id, r.path, r.key FROM record r WHERE r.id IN (SELECT value FROM json_each(?1))",
    );
    let mut idx: usize = 2;
    push_filter_sql_sqlite(&mut rows, query, &mut idx);
    let _ = idx;
    let mut args = sqlx::sqlite::SqliteArguments::default();
    args.add(format!("[{}]", crate::db::id_list(&kept)))
        .map_err(arg_err)?;
    add_filter_args_sqlite(&mut args, query)?;
    sqlx::query_with(&facet_rows_table(false, &rows), args)
        .execute(&mut **tx)
        .await?;
    Ok(())
}

/// Postgres twin of [`filtered_rows_sqlite`].
#[cfg(feature = "postgres")]
async fn filtered_rows_pg(
    tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
    query: &RecordQuery,
    kept: Vec<i64>,
) -> Result<()> {
    use sqlx::Arguments;
    let mut rows = String::from("SELECT r.id, r.path, r.key FROM record r WHERE r.id = ANY($1)");
    let mut idx: usize = 2;
    push_filter_sql_pg(&mut rows, query, &mut idx);
    let _ = idx;
    let mut args = sqlx::postgres::PgArguments::default();
    args.add(kept).map_err(arg_err)?;
    add_filter_args_pg(&mut args, query)?;
    sqlx::query_with(&facet_rows_table(true, &rows), args)
        .persistent(false)
        .execute(&mut **tx)
        .await?;
    Ok(())
}

/// ` FROM` the records of `facet_rows`, as `r`.
const FACET_ROWS: &str = " FROM facet_rows vis JOIN record r ON r.id = vis.id";

/// How many keys `facet_rows` holds.
const FACET_TOTAL: &str = "SELECT COUNT(DISTINCT k) FROM facet_rows";

/// Count the cells of `extracted`, a query yielding a key's `k`, the group value
/// `g` and each member's value `u{i}`, one row per combination: rollup paths
/// LEFT JOIN `rollup_pairs` and group by `COALESCE(bucket, value)`, so a
/// value with pairs counts under each of its buckets and one without under
/// itself. A record reaching a cell through several values (duplicate array
/// elements, diamond rollup paths) counts once: `DISTINCT` then `COUNT(*)`,
/// which can hash where `COUNT(DISTINCT r.id)` sorts every row.
///
/// With `sample`, a row per cell's record among its first `sample` by `k`
/// instead, with the cell's count, the record's rank, path and key, ranks
/// in order: [`column_rows`] folds them back into cells.
fn facet_cells_sql(
    group_rollup: bool,
    members: &[FacetPath],
    extracted: &str,
    sample: Option<usize>,
) -> String {
    let group_out = if group_rollup {
        "COALESCE(mg.anc, f.g)"
    } else {
        "f.g"
    };
    let mut cells = format!("SELECT DISTINCT {group_out} AS g0");
    for (i, member) in members.iter().enumerate() {
        let out = if member.rollup {
            format!("COALESCE(m{i}.anc, f.u{i})")
        } else {
            format!("f.u{i}")
        };
        cells.push_str(&format!(", {out} AS v{i}"));
    }
    // a record's `(path, key)`: counted once however many files,
    // worktrees or repositories hold a copy of it
    cells.push_str(&format!(", f.k FROM ({extracted}) f"));
    if group_rollup {
        cells.push_str(" LEFT JOIN rollup_pairs mg ON mg.decl = f.g");
    }
    for (i, member) in members.iter().enumerate() {
        if member.rollup {
            cells.push_str(&format!(
                " LEFT JOIN rollup_pairs m{i} ON m{i}.decl = f.u{i}"
            ));
        }
    }
    let cols: String = (0..members.len()).map(|i| format!(", v{i}")).collect();
    let Some(sample) = sample else {
        return format!("SELECT g0{cols}, COUNT(*) AS n FROM ({cells}) d GROUP BY g0{cols}");
    };
    let sample = i64::try_from(sample).unwrap_or(i64::MAX);
    let picked: String = (0..members.len()).map(|i| format!(", s.v{i}")).collect();
    // DISTINCT: the copies of a record that share its `k` give one row
    format!(
        "SELECT DISTINCT s.g0{picked}, s.n, s.rn, r.path, r.key FROM (\
         SELECT g0{cols}, k, COUNT(*) OVER w AS n, ROW_NUMBER() OVER (w ORDER BY k) AS rn \
         FROM ({cells}) d WINDOW w AS (PARTITION BY g0{cols})) s \
         JOIN facet_rows fr ON fr.k = s.k JOIN record r ON r.id = fr.id \
         WHERE s.rn <= {sample} ORDER BY s.rn"
    )
}

/// One sqlite facet aggregation over the group path plus `members`
/// (empty for the group-only counts).
///
/// Shape: one `json_each` lateral per path contributing values per
/// [`facet_value_sqlite`], counted by [`facet_cells_sql`]. The
/// `rollup_pairs` it joins are a `MATERIALIZED` CTE of `(type, bucket)`
/// pairs -- each type with an ancestor paired with itself and each of its
/// ancestors, JSON-quoted so both sides compare as JSON text.
async fn facet_aggregate_sqlite(
    conn: &mut sqlx::SqliteConnection,
    worktree_id: i64,
    query: &RecordQuery,
    spec: &FacetSpec,
    members: &[FacetPath],
) -> Result<Vec<FacetColumnRow>> {
    let ids = WorktreeFilter::ids_sql(query.worktrees.as_ref());
    use sqlx::Arguments;
    let group = &spec.group;
    let with_pairs = group.rollup || members.iter().any(|m| m.rollup);
    // a read across reads its types from `facet_types`; one over a branch's
    // prefix, from its two views
    let scoped = with_pairs && (query.worktrees.is_none() || query.layered.is_some());
    let layer = layer_sql(query);

    // Placeholder allocation order is bind order: the worktree scope, which
    // only the types' CTE reads, group path, member paths, the types' file.
    // The filters were applied making `facet_rows`.
    let mut idx: usize = if scoped { 4 } else { 1 };
    let paths: Vec<&FacetPath> = std::iter::once(group).chain(members).collect();
    let sources: Vec<String> = paths
        .iter()
        .map(|path| facet_source_sqlite(path, &mut idx))
        .collect();
    let types_file_idx = scoped.then(|| {
        let i = idx;
        idx += 1;
        i
    });
    let _ = idx;

    let mut sql = String::new();
    if with_pairs {
        let rows = TypeRows::facet(&ids, types_file_idx, query.file_worktree, &layer);
        // MATERIALIZED so the pairs are computed once and the planner
        // can build an automatic index for the joins below; the edges
        // too, or sqlite reruns them, visibility check and all, in each
        // recursive step of the closure (postgres materializes them unasked)
        sql.push_str(&format!(
            "WITH RECURSIVE {}, {TYPE_CLOSURE_CTE}, \
             rollup_pairs(decl, anc) AS MATERIALIZED (\
             SELECT json_quote(decl), json_quote(anc) FROM closure \
             UNION SELECT json_quote(decl), json_quote(decl) FROM closure) ",
            type_edges_cte_sqlite(rows, true)
        ));
    }
    let mut extracted = format!("SELECT vis.k, {} AS g", facet_value_sqlite("jg"));
    for i in 0..members.len() {
        extracted.push_str(&format!(
            ", {} AS u{i}",
            facet_value_sqlite(&format!("j{i}"))
        ));
    }
    extracted.push_str(FACET_ROWS);
    // a LEFT JOIN keeps a record without a value, as one NULL row
    let join = if spec.missing { "LEFT JOIN" } else { "JOIN" };
    extracted.push_str(&format!(" {join} json_each({}) jg", sources[0]));
    for (i, source) in sources[1..].iter().enumerate() {
        extracted.push_str(&format!(" {join} json_each({source}) j{i}"));
    }
    sql.push_str(&facet_cells_sql(
        group.rollup,
        members,
        &extracted,
        spec.sample,
    ));

    let mut args = sqlx::sqlite::SqliteArguments::default();
    if scoped {
        let scope = WorktreeScope::new(worktree_id, query.worktrees.as_ref());
        args.add(scope.id).map_err(arg_err)?;
        args.add(scope.origin).map_err(arg_err)?;
        args.add(scope.branch).map_err(arg_err)?;
    }
    for path in paths.iter().filter(|path| !path.record_path) {
        args.add(path.sql_path()).map_err(arg_err)?;
    }
    if types_file_idx.is_some() {
        args.add(query.file_path.as_deref()).map_err(arg_err)?;
    }
    let rows = sqlx::query_with(&sql, args).fetch_all(&mut *conn).await?;
    column_rows(rows, members.len(), spec.sample.is_some())
}

/// A facet aggregate's `rows`: the group's value as text, each of
/// `members` values', and the count, NULL text for no value; with
/// `sampled`, one row per sampled record, which adds its rank, path and
/// key, folded into its cell's [`FacetColumnRow::sample`] in rank order.
fn column_rows<R: sqlx::Row>(
    rows: Vec<R>,
    members: usize,
    sampled: bool,
) -> Result<Vec<FacetColumnRow>>
where
    for<'r> String: sqlx::Decode<'r, R::Database> + sqlx::Type<R::Database>,
    for<'r> i64: sqlx::Decode<'r, R::Database> + sqlx::Type<R::Database>,
    usize: sqlx::ColumnIndex<R>,
{
    let mut out: Vec<FacetColumnRow> = Vec::new();
    let mut cells: HashMap<Vec<Option<String>>, usize> = HashMap::new();
    for row in rows {
        let texts = (0..=members)
            .map(|i| row.try_get::<Option<String>, _>(i))
            .collect::<std::result::Result<Vec<_>, _>>()?;
        let at = match cells.get(&texts) {
            Some(&at) => at,
            None => {
                let values = texts
                    .iter()
                    .map(|text| text.as_deref().map(parse_facet_value).transpose())
                    .collect::<Result<Vec<_>>>()?;
                let mut values = values.into_iter();
                out.push(FacetColumnRow {
                    group: values.next().flatten(),
                    members: values.collect(),
                    count: row.try_get(members + 1)?,
                    sample: Vec::new(),
                });
                cells.insert(texts, out.len() - 1);
                out.len() - 1
            }
        };
        if sampled {
            out[at]
                .sample
                .push((row.try_get(members + 3)?, row.try_get(members + 4)?));
        }
    }
    Ok(out)
}

/// The lateral expanding `value`, one path's jsonb, to its facet values as
/// `{alias}.v` on postgres: an array's elements, an object's keys, or a
/// scalar itself. A missing path (SQL NULL) yields no rows, dropping the
/// record -- the same as sqlite's `json_each` returning none -- unless
/// `missing` keeps it as one NULL row.
#[cfg(feature = "postgres")]
fn facet_lateral_pg(alias: &str, value: &str, missing: bool) -> String {
    let (join, on) = if missing {
        ("LEFT JOIN", " ON TRUE")
    } else {
        ("CROSS JOIN", "")
    };
    format!(
        " {join} LATERAL (\
         SELECT e.val::text COLLATE \"C\" AS v FROM jsonb_array_elements(\
         CASE WHEN jsonb_typeof({value}) = 'array' THEN {value} END) e(val) \
         UNION ALL SELECT to_jsonb(o.key)::text FROM jsonb_object_keys(\
         CASE WHEN jsonb_typeof({value}) = 'object' THEN {value} END) o(key) \
         UNION ALL SELECT {value}::text WHERE jsonb_typeof({value}) NOT IN ('array', 'object')\
         ) {alias}{on}"
    )
}

#[cfg(feature = "postgres")]
async fn facet_pg(
    pool: &sqlx::Pool<sqlx::Postgres>,
    worktree_id: i64,
    query: &RecordQuery,
    spec: &FacetSpec,
) -> Result<FacetRows> {
    let ids = WorktreeFilter::ids_sql(query.worktrees.as_ref());
    use sqlx::Arguments;
    // dropped with the transaction, which nothing here commits
    let mut tx = snapshot(pool, Snapshot::Facet).await?;
    let scope = WorktreeScope::new(worktree_id, query.worktrees.as_ref());
    let covered = facet_coverage(&mut tx, query, &scope).await?;
    // across separate repositories the rule leaves nothing out: each view's rows
    let resolve = covered.as_ref().is_some_and(across::Covered::may_drop);
    let mut sql = match resolve {
        true => facet_candidates_sql(true, &ids),
        false => facet_rows_sql(true, &ids),
    };
    sql.push_str(&layer_sql(query));
    let rows_query = candidates_query(resolve, query);
    let mut idx: usize = 4;
    push_filter_sql_pg(&mut sql, &rows_query, &mut idx);
    let _ = idx;
    let mut args = sqlx::postgres::PgArguments::default();
    args.add(scope.id).map_err(arg_err)?;
    args.add(scope.origin.clone()).map_err(arg_err)?;
    args.add(scope.branch.clone()).map_err(arg_err)?;
    add_filter_args_pg(&mut args, &rows_query)?;
    // unnamed, so planned with its values, as `find_pg` explains
    if let Some(covered) = covered.as_ref().filter(|_| resolve) {
        // enough to choose how the rule reads them
        let probe = format!("{sql} LIMIT {}", across::every_row_past() + 1);
        let candidates = sqlx::query_scalar_with(&probe, args)
            .persistent(false)
            .fetch_all(&mut *tx)
            .await?;
        across_tables(&mut tx, covered, candidates, spec, query).await?;
    } else {
        sqlx::query_with(&facet_rows_table(true, &sql), args)
            .persistent(false)
            .execute(&mut *tx)
            .await?;
        if let Some(covered) = covered.as_ref().filter(|_| rolls_up(spec)) {
            across_types_table(&mut tx, covered, query).await?;
        }
    }
    let (total,): (i64,) = sqlx::query_as(FACET_TOTAL)
        .persistent(false)
        .fetch_one(&mut *tx)
        .await?;

    let groups = facet_aggregate_pg(&mut tx, worktree_id, query, spec, &[]).await?;
    let mut columns = Vec::with_capacity(spec.columns.len());
    for members in &spec.columns {
        columns.push(facet_aggregate_pg(&mut tx, worktree_id, query, spec, members).await?);
    }
    Ok(FacetRows {
        total,
        groups,
        columns,
    })
}

/// Postgres twin of [`facet_aggregate_sqlite`]. Values group as jsonb's
/// text, which orders an object's keys, so key order can't split a bucket,
/// but keeps a number's digits: `1.0` and `1.00` are two values, as on sqlite.
#[cfg(feature = "postgres")]
async fn facet_aggregate_pg(
    conn: &mut sqlx::PgConnection,
    worktree_id: i64,
    query: &RecordQuery,
    spec: &FacetSpec,
    members: &[FacetPath],
) -> Result<Vec<FacetColumnRow>> {
    let ids = WorktreeFilter::ids_sql(query.worktrees.as_ref());
    use sqlx::Arguments;
    let group = &spec.group;
    let with_pairs = group.rollup || members.iter().any(|m| m.rollup);
    // a read across reads its types from `facet_types`; one over a branch's
    // prefix, from its two views
    let scoped = with_pairs && (query.worktrees.is_none() || query.layered.is_some());
    let layer = layer_sql(query);

    // Placeholder allocation order is bind order: the worktree scope, which
    // only the types' CTE reads, group path, member paths, the types' file.
    // The filters were applied making `facet_rows`.
    let mut idx: usize = if scoped { 4 } else { 1 };
    let paths: Vec<&FacetPath> = std::iter::once(group).chain(members).collect();
    let sources: Vec<String> = paths
        .iter()
        .map(|path| facet_source_pg(path, &mut idx))
        .collect();
    let types_file_idx = scoped.then(|| {
        let i = idx;
        idx += 1;
        i
    });
    let _ = idx;

    let mut sql = String::new();
    if with_pairs {
        let rows = TypeRows::facet(&ids, types_file_idx, query.file_worktree, &layer);
        sql.push_str(&format!(
            "WITH RECURSIVE {}, {TYPE_CLOSURE_CTE}, \
             rollup_pairs(decl, anc) AS MATERIALIZED (\
             SELECT to_jsonb(decl)::text COLLATE \"C\", to_jsonb(anc)::text COLLATE \"C\" FROM closure \
             UNION SELECT to_jsonb(decl)::text COLLATE \"C\", to_jsonb(decl)::text COLLATE \"C\" FROM closure) ",
            type_edges_cte_pg(rows)
        ));
    }
    // fenced, so each path is read once per record rather than once per
    // reference in its lateral
    let mut fenced = format!("SELECT vis.k, {} AS pg", sources[0]);
    for (i, source) in sources[1..].iter().enumerate() {
        fenced.push_str(&format!(", {source} AS p{i}"));
    }
    fenced.push_str(FACET_ROWS);
    let mut extracted = String::from("SELECT x.k, jg.v AS g");
    for i in 0..members.len() {
        extracted.push_str(&format!(", j{i}.v AS u{i}"));
    }
    extracted.push_str(&format!(" FROM ({fenced} OFFSET 0) x"));
    extracted.push_str(&facet_lateral_pg("jg", "x.pg", spec.missing));
    for i in 0..members.len() {
        extracted.push_str(&facet_lateral_pg(
            &format!("j{i}"),
            &format!("x.p{i}"),
            spec.missing,
        ));
    }
    // A fence: without it the planner joins the rollup pairs first and
    // extracts the members once per bucket instead of once per record.
    extracted.push_str(" OFFSET 0");
    sql.push_str(&facet_cells_sql(
        group.rollup,
        members,
        &extracted,
        spec.sample,
    ));

    let mut args = sqlx::postgres::PgArguments::default();
    if scoped {
        let scope = WorktreeScope::new(worktree_id, query.worktrees.as_ref());
        args.add(scope.id).map_err(arg_err)?;
        args.add(scope.origin).map_err(arg_err)?;
        args.add(scope.branch).map_err(arg_err)?;
    }
    for path in paths.iter().filter(|path| !path.record_path) {
        args.add(&path.tokens).map_err(arg_err)?;
    }
    if types_file_idx.is_some() {
        args.add(query.file_path.as_deref()).map_err(arg_err)?;
    }
    // unnamed, so planned with its values, as `find_pg` explains
    let rows = sqlx::query_with(&sql, args)
        .persistent(false)
        .fetch_all(&mut *conn)
        .await?;
    column_rows(rows, members.len(), spec.sample.is_some())
}

/// Search records whose `key` matches one of `keys`, optionally
/// resolving alias rows for the same set, and excluding rows whose
/// `id` appears in `exclude_ids`.
///
/// Wider variant of [`find`] for batch lookups: the
/// [`crate::SyncedRepo::find_records_follow`] walker uses it to issue
/// one query per BFS frontier rather than one query per follow edge.
/// Empty `keys` returns an empty `Vec` without touching the database.
pub(crate) async fn find_many(
    db: &Db,
    worktree_id: i64,
    worktrees: Option<&WorktreeFilter>,
    keys: &[&str],
    alias: bool,
    exclude_ids: &[i64],
    since_version: Option<i64>,
) -> Result<Vec<Record>> {
    if keys.is_empty() {
        return Ok(Vec::new());
    }
    let scope = WorktreeScope::new(worktree_id, worktrees);
    let across = worktrees.is_some();
    on_pool!(db, pool => {
        let mut tx = snapshot(pool, Snapshot::Read).await?;
        let found = AcrossReads::many(&mut tx, scope.clone(), keys, alias, exclude_ids, since_version)
            .await?;
        // read only: dropped, it rolls back as the connection goes back to the pool
        match across {
            true => without_copies(&mut tx, &scope, found, &mut None).await,
            false => Ok(found),
        }
    })
}

async fn find_many_sqlite(
    exec: impl sqlx::SqliteExecutor<'_>,
    scope: WorktreeScope,
    keys: &[&str],
    alias: bool,
    exclude_ids: &[i64],
    since_version: Option<i64>,
) -> Result<Vec<Record>> {
    let ids = scope.ids.clone();
    let mut sql = String::from(
        "SELECT r.key_id AS id, v.worktree_id, r.file_path, r.path, r.key, r.commit_id, \
         json(r.json) AS json, r.version FROM record r",
    );
    sql.push_str(&view_join(false, &ids));
    sql.push_str(" WHERE ");
    sql.push_str(&visible(false, &ids));
    sql.push_str(" AND r.deleted = 0 AND r.conflict IS NULL");
    let mut idx: usize = 4;

    let key_start = idx;
    let key_phs: Vec<String> = (0..keys.len())
        .map(|i| format!("?{}", key_start + i))
        .collect();
    idx += keys.len();
    if alias {
        let alias_start = idx;
        let alias_phs: Vec<String> = (0..keys.len())
            .map(|i| format!("?{}", alias_start + i))
            .collect();
        idx += keys.len();
        sql.push_str(&format!(
            " AND (r.key IN ({}) OR EXISTS (SELECT 1 FROM alias a WHERE a.record_id = r.id AND a.key IN ({})))",
            key_phs.join(", "),
            alias_phs.join(", ")
        ));
    } else {
        sql.push_str(&format!(" AND r.key IN ({})", key_phs.join(", ")));
    }

    if !exclude_ids.is_empty() {
        let exclude_start = idx;
        let exclude_phs: Vec<String> = (0..exclude_ids.len())
            .map(|i| format!("?{}", exclude_start + i))
            .collect();
        idx += exclude_ids.len();
        sql.push_str(&format!(
            " AND r.key_id NOT IN ({})",
            exclude_phs.join(", ")
        ));
    }

    if since_version.is_some() {
        sql.push_str(&format!(" AND r.version > ?{idx}"));
        idx += 1;
    }
    sql.push_str(" ORDER BY r.path, r.key, v.worktree_id");
    let _ = idx;

    let mut q = sqlx::query_as::<_, FoundColumns>(&sql)
        .bind(scope.id)
        .bind(scope.origin)
        .bind(scope.branch);
    for k in keys {
        q = q.bind(*k);
    }
    if alias {
        for k in keys {
            q = q.bind(*k);
        }
    }
    for id in exclude_ids {
        q = q.bind(*id);
    }
    if let Some(v) = since_version {
        q = q.bind(v);
    }
    let rows = q.fetch_all(exec).await?;

    rows.into_iter().map(Record::try_from).collect()
}

#[cfg(feature = "postgres")]
async fn find_many_pg(
    exec: impl sqlx::PgExecutor<'_>,
    scope: WorktreeScope,
    keys: &[&str],
    alias: bool,
    exclude_ids: &[i64],
    since_version: Option<i64>,
) -> Result<Vec<Record>> {
    let ids = scope.ids.clone();
    let mut sql = String::from(
        "SELECT r.key_id AS id, v.worktree_id, r.file_path, r.path, r.key, r.commit_id, \
         r.json::text AS json, r.version FROM record r",
    );
    sql.push_str(&view_join(true, &ids));
    sql.push_str(" WHERE ");
    sql.push_str(&visible(true, &ids));
    sql.push_str(" AND r.deleted = FALSE AND r.conflict IS NULL");
    let mut idx: usize = 4;

    let key_start = idx;
    let key_phs: Vec<String> = (0..keys.len())
        .map(|i| format!("${}", key_start + i))
        .collect();
    idx += keys.len();
    if alias {
        let alias_start = idx;
        let alias_phs: Vec<String> = (0..keys.len())
            .map(|i| format!("${}", alias_start + i))
            .collect();
        idx += keys.len();
        sql.push_str(&format!(
            " AND (r.key IN ({}) OR EXISTS (SELECT 1 FROM alias a WHERE a.record_id = r.id AND a.key IN ({})))",
            key_phs.join(", "),
            alias_phs.join(", ")
        ));
    } else {
        sql.push_str(&format!(" AND r.key IN ({})", key_phs.join(", ")));
    }

    if !exclude_ids.is_empty() {
        let exclude_start = idx;
        let exclude_phs: Vec<String> = (0..exclude_ids.len())
            .map(|i| format!("${}", exclude_start + i))
            .collect();
        idx += exclude_ids.len();
        sql.push_str(&format!(
            " AND r.key_id NOT IN ({})",
            exclude_phs.join(", ")
        ));
    }

    if since_version.is_some() {
        sql.push_str(&format!(" AND r.version > ${idx}"));
        idx += 1;
    }
    // byte-wise, as in `find_pg`, whatever the database's collation
    sql.push_str(" ORDER BY r.path COLLATE \"C\", r.key COLLATE \"C\", v.worktree_id");
    let _ = idx;

    // unnamed, so planned with its values, as `find_pg` explains
    let mut q = sqlx::query_as::<_, FoundColumns>(&sql)
        .persistent(false)
        .bind(scope.id)
        .bind(scope.origin)
        .bind(scope.branch);
    for k in keys {
        q = q.bind(*k);
    }
    if alias {
        for k in keys {
            q = q.bind(*k);
        }
    }
    for id in exclude_ids {
        q = q.bind(*id);
    }
    if let Some(v) = since_version {
        q = q.bind(v);
    }
    let rows = q.fetch_all(exec).await?;
    rows.into_iter().map(Record::try_from).collect()
}

pub(crate) async fn get(
    db: &Db,
    worktree_id: i64,
    file_path: &str,
    path: &str,
    key: &str,
) -> Result<Option<Record>> {
    let at = At {
        file_path,
        path,
        key,
    };
    on_pool!(db, pool => read(pool, async |tx| {
        Ok(Store::visible(tx, worktree_id, Scope::Own, Filter::At(at))
            .await?
            .into_iter()
            .find(|r| !r.deleted)
            .map(|r| r.into_record(worktree_id)))
    }).await)
}

/// The record with `key_id` `id` as the worktree's view shows it: its live
/// row, else a tombstone.
pub(crate) async fn get_by_id(db: &Db, worktree_id: i64, id: i64) -> Result<Option<Record>> {
    on_pool!(db, pool => read(pool, async |tx| {
        Ok(Store::visible(tx, worktree_id, Scope::Own, Filter::KeyId(id))
            .await?
            .into_iter()
            .min_by_key(|r| r.deleted)
            .map(|r| r.into_record(worktree_id)))
    }).await)
}

/// Listing API: when `since` is `Some(v)`, every row the worktree's view
/// shows at a `version > v`, committed or pending, tombstones included;
/// when `since` is `None`, only the pending edits — what
/// `commit_repository` would write next.
///
/// `include_conflicts` adds the file's side of conflicted records. They
/// draw versions like any other row, so a poller catching up from a
/// watermark can discover a conflict the moment it is materialized —
/// but only if it asks, since a caller merely tracking record state
/// would otherwise see each conflicted record twice.
pub(crate) async fn list_changes(
    db: &Db,
    worktree_id: i64,
    since: Option<i64>,
    include_conflicts: bool,
) -> Result<Vec<Record>> {
    if let Some(since) = since {
        check_since(db, &WorktreeScope::new(worktree_id, None), since).await?;
    }
    on_pool!(db, pool => read(pool, async |tx| {
        let mut rows = changes_in(tx, worktree_id, since, include_conflicts, None).await?;
        rows.sort_by_key(|r| (r.version, r.id));
        Ok(rows.into_iter().map(|r| r.into_record(worktree_id)).collect())
    }).await)
}

/// [`list_changes`] of a read over branch `upper`, which owns a path
/// prefix, from `base`: `upper`'s changes under the prefix and `base`'s
/// elsewhere, in one snapshot.
pub(crate) async fn list_changes_layered(
    db: &Db,
    base: i64,
    upper: i64,
    since: Option<i64>,
    include_conflicts: bool,
) -> Result<Vec<Record>> {
    if let Some(since) = since {
        let both = WorktreeFilter {
            ids: Some(vec![base, upper]),
            ..Default::default()
        };
        check_since(db, &WorktreeScope::new(base, Some(&both)), since).await?;
    }
    on_pool!(db, pool => read(pool, async |tx| {
        let prefix = crate::layers::check(tx, Layered { base, upper }, None).await?;
        let mut rows = Vec::new();
        let mains = changes_in(tx, base, since, include_conflicts, None).await?;
        rows.extend(
            mains
                .into_iter()
                .filter(|r| !r.file_path.starts_with(&prefix))
                .map(|r| (base, r)),
        );
        let theirs = changes_in(tx, upper, since, include_conflicts, Some(&prefix)).await?;
        rows.extend(theirs.into_iter().map(|r| (upper, r)));
        rows.sort_by_key(|(_, r)| (r.version, r.id));
        Ok(rows.into_iter().map(|(w, r)| r.into_record(w)).collect())
    }).await)
}

/// Worktree `w`'s rows [`list_changes`] returns, unsorted: with `under`,
/// only those in files under that prefix, which a cursor's read filters in
/// its statement.
async fn changes_in<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    w: i64,
    since: Option<i64>,
    include_conflicts: bool,
    under: Option<&str>,
) -> Result<Vec<RecordRow>> {
    let in_prefix = |r: &RecordRow| under.is_none_or(|p| r.file_path.starts_with(p));
    let d = Store::segs(tx, w).await?.draft;
    let mut rows: Vec<RecordRow> = match (since, under) {
        (Some(v), Some(prefix)) => {
            Store::visible(tx, w, Scope::Own, Filter::SinceUnder(v, prefix)).await?
        }
        (Some(v), None) => Store::visible(tx, w, Scope::Own, Filter::Since(v)).await?,
        (None, _) => Store::rows_in(tx, d, None, false)
            .await?
            .into_iter()
            .filter(|r| r.is_edit() && in_prefix(r))
            .collect(),
    };
    if include_conflicts {
        rows.extend(
            Store::rows_in(tx, d, None, true)
                .await?
                .into_iter()
                .filter(|r| since.is_none_or(|v| r.version > v) && in_prefix(r)),
        );
    }
    Ok(rows)
}

/// Every conflict row of the worktree, optionally narrowed to one file,
/// ordered like [`find`] so a caller can zip them against the records
/// they shadow.
pub(crate) async fn list_conflicts(
    db: &Db,
    worktree_id: i64,
    file_path: Option<&str>,
) -> Result<Vec<Record>> {
    find(
        db,
        worktree_id,
        &RecordQuery {
            file_path: file_path.map(str::to_string),
            include_conflicts: true,
            // A conflict row is a tombstone whenever the file dropped the
            // record, which is half of what there is to report.
            include_deleted: true,
            ..Default::default()
        },
    )
    .await
    .map(|rows| {
        rows.into_iter()
            .filter(|r| r.conflict.is_some())
            .collect::<Vec<_>>()
    })
}

#[cfg(all(test, feature = "postgres"))]
mod pg_indexes {
    use super::{add_filter_args_pg, push_filter_sql_pg, SOURCE_URLS};
    use crate::db::{Db, DbConfig, Pool};
    use crate::error::Result;
    use crate::model::{JsonQuery, RecordQuery};
    use serde_json::{json, Value};
    use sqlx::{Arguments, Executor};

    const CLAIMED: &str = "git://example.com/acme/x.git";
    const ANALYZER: &str =
        "git://github.com/onecommons/unfurl.git#v1.4.0:unfurl/cloudmap/analyzers.py#UnfurlAnalyzer";

    fn having_source(url: &str) -> RecordQuery {
        let tokens = ["metadata", "discovery", "sources", url].map(str::to_string);
        RecordQuery::default().json_queries([JsonQuery::exists(tokens.to_vec()).expect("query")])
    }

    /// [`SOURCE_URLS`] of a record whose json is `json`.
    async fn source_urls(pool: &sqlx::PgPool, json: Value) -> Value {
        let sql = format!("SELECT {SOURCE_URLS} FROM (SELECT $1::jsonb AS json) r");
        sqlx::query_scalar(&sql)
            .bind(json)
            .fetch_one(pool)
            .await
            .expect("source urls")
    }

    /// Whether `json` passes [`push_filter_sql_pg`]'s filter for a record
    /// with the source `url`.
    async fn has_source(pool: &sqlx::PgPool, json: Value, url: &str) -> bool {
        let query = having_source(url);
        let mut sql = String::from(
            "SELECT count(*) FROM (SELECT $1::jsonb AS json, FALSE AS deleted, \
             NULL AS conflict) r WHERE TRUE",
        );
        let mut idx = 2;
        push_filter_sql_pg(&mut sql, &query, &mut idx);
        let mut args = sqlx::postgres::PgArguments::default();
        args.add(json).expect("bind the record");
        add_filter_args_pg(&mut args, &query).expect("bind the filter");
        let (found,): (i64,) = sqlx::query_as_with(&sql, args)
            .fetch_one(pool)
            .await
            .expect("filter");
        found == 1
    }

    /// Only a source's URL is a source, not what its type reference names;
    /// a record whose discovery or sources is `null`, missing or not an
    /// object has none, as on SQLite.
    #[tokio::test]
    async fn a_source_is_a_key_of_the_sources_map() {
        let Ok(url) = std::env::var("UNFURL_TEST_PG_URL") else {
            eprintln!("skip: UNFURL_TEST_PG_URL not set");
            return;
        };
        let pool = sqlx::PgPool::connect(&url).await.expect("connect");
        let claimed = json!({"metadata": {"discovery": {"sources": {CLAIMED: {
            "cloudmap.artifacts.CloudMapAnalyzer": {"instantiated_by": {ANALYZER: null}}
        }}}}});
        assert_eq!(source_urls(&pool, claimed.clone()).await, json!([CLAIMED]));
        assert!(has_source(&pool, claimed.clone(), CLAIMED).await);
        assert!(!has_source(&pool, claimed.clone(), ANALYZER).await);
        assert!(!has_source(&pool, claimed, "cloudmap.artifacts.CloudMapAnalyzer").await);
        for json in [
            json!({"metadata": {"discovery": null}}),
            json!({"metadata": {"discovery": {"sources": null}}}),
            json!({"metadata": {"discovery": {}}}),
            json!({"metadata": {}}),
            json!({}),
            json!({"metadata": {"discovery": {"sources": [{CLAIMED: null}]}}}),
            json!({"metadata": [{"discovery": {"sources": {CLAIMED: null}}}]}),
        ] {
            assert!(!has_source(&pool, json.clone(), CLAIMED).await, "{json}");
        }
    }

    /// The plan of [`push_filter_sql_pg`]'s clauses for `query` alone, with
    /// deleted and conflict rows included so no other index can serve it,
    /// on a database migrated as `config` says.
    async fn plan(config: &DbConfig, query: RecordQuery) -> Result<Vec<String>> {
        let Pool::Postgres(pool) = Db::connect(config).await?.pool().clone() else {
            unreachable!("a postgres config")
        };
        let mut query = query.include_deleted(true);
        query.include_conflicts = true;
        let mut sql = String::from("EXPLAIN SELECT r.id FROM record r WHERE TRUE");
        push_filter_sql_pg(&mut sql, &query, &mut 1);
        let mut args = sqlx::postgres::PgArguments::default();
        add_filter_args_pg(&mut args, &query)?;
        let mut conn = pool.acquire().await?;
        // an empty table is cheaper to read whole than through an index
        conn.execute("SET enable_seqscan = off").await?;
        let plan = sqlx::query_scalar_with(&sql, args)
            .fetch_all(&mut *conn)
            .await?;
        drop(conn);
        pool.close().await;
        Ok(plan)
    }

    /// The plan of `query` alone, in a schema of its own on the test
    /// database: `None` without one.
    async fn plan_in_a_schema(query: RecordQuery) -> Option<Vec<String>> {
        let Ok(base) = std::env::var("UNFURL_TEST_PG_URL") else {
            eprintln!("skip: UNFURL_TEST_PG_URL not set");
            return None;
        };
        let schema = format!("unfurl_test_{}", uuid::Uuid::new_v4().simple());
        let admin = sqlx::PgPool::connect(&base).await.expect("connect");
        admin
            .execute(format!("CREATE SCHEMA \"{schema}\"").as_str())
            .await
            .expect("create schema");
        let sep = if base.contains('?') { '&' } else { '?' };
        let config = DbConfig::Postgres {
            url: format!("{base}{sep}options=-c%20search_path%3D{schema}"),
            max_connections: Some(1),
        };
        let plan = plan(&config, query).await;
        admin
            .execute(format!("DROP SCHEMA \"{schema}\" CASCADE").as_str())
            .await
            .expect("drop schema");
        Some(plan.expect("plan"))
    }

    /// The sources filter is the expression the sources index is built over.
    #[tokio::test]
    async fn the_sources_filter_plans_as_an_index_scan() {
        let Some(plan) = plan_in_a_schema(having_source(CLAIMED)).await else {
            return;
        };
        assert!(
            plan.iter()
                .any(|line| line.contains("idx_record_sources_gin")),
            "{}",
            plan.join("\n")
        );
    }

    /// The text filter is the expression the text index is built over.
    #[tokio::test]
    async fn the_text_filter_plans_as_an_index_scan() {
        let Some(plan) = plan_in_a_schema(RecordQuery::default().text("wombat")).await else {
            return;
        };
        assert!(
            plan.iter()
                .any(|line| line.contains("idx_record_text_trgm")),
            "{}",
            plan.join("\n")
        );
    }
}

#[cfg(test)]
mod sqlite_text_plan {
    use super::{add_filter_args_sqlite, push_filter_sql_sqlite};
    use crate::model::RecordQuery;

    /// The text filter reads the queue first, then each queued record's
    /// text, even where statistics say the queue is as long as the
    /// record table.
    #[tokio::test]
    async fn the_text_filter_builds_text_for_queued_records_alone() {
        let pool = sqlx::sqlite::SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .expect("open");
        sqlx::migrate!("./migrations/sqlite")
            .run(&pool)
            .await
            .expect("migrate");
        let mut conn = pool.acquire().await.expect("connection");
        for sql in [
            "ANALYZE",
            "DELETE FROM sqlite_stat1",
            "INSERT INTO sqlite_stat1 VALUES ('record', NULL, '40000'), \
             ('record_text_pending', NULL, '40000')",
            "ANALYZE sqlite_schema",
        ] {
            sqlx::query(sql).execute(&mut *conn).await.expect(sql);
        }
        let query = RecordQuery::default().text("wombat");
        let mut sql = String::from("EXPLAIN QUERY PLAN SELECT r.id FROM record r WHERE TRUE");
        push_filter_sql_sqlite(&mut sql, &query, &mut 1);
        let mut args = sqlx::sqlite::SqliteArguments::default();
        add_filter_args_sqlite(&mut args, &query).expect("args");
        let plan: Vec<String> = sqlx::query_with(&sql, args)
            .fetch_all(&mut *conn)
            .await
            .expect("plan")
            .iter()
            .map(|row| sqlx::Row::get::<String, _>(row, "detail"))
            .collect();
        let text = plan.join("\n");
        assert!(plan.iter().any(|d| d == "SCAN p"), "{text}");
        assert!(!plan.iter().any(|d| d == "SCAN record"), "{text}");
    }
}

#[cfg(test)]
mod sqlite_rollback {
    use crate::db::Db;
    use crate::model::{FacetPath, FacetSpec, RecordQuery};
    use futures_util::TryStreamExt;

    /// Rows enough to outrun sqlx's 50-row channel, so the statement is
    /// still stepping while the test holds its first row; its cursors are
    /// on the main database's `sqlite_schema`.
    const MANY_ROWS: &str = "SELECT a.name FROM sqlite_schema a, sqlite_schema b, sqlite_schema c";

    /// A facet ends without a rollback that aborts a read another
    /// connection to the same shared cache is stepping.
    #[tokio::test]
    async fn a_facet_leaves_another_connections_read_running() {
        // `sqlite::memory:` shares one cache between the pool's connections
        let pool = sqlx::sqlite::SqlitePoolOptions::new()
            .max_connections(5)
            .connect("sqlite::memory:")
            .await
            .expect("connect");
        sqlx::migrate!("./migrations/sqlite")
            .run(&pool)
            .await
            .expect("migrate");
        let db = Db::from(pool.clone());
        let mut reader = pool.acquire().await.expect("acquire");
        let mut rows = sqlx::query_scalar::<_, String>(MANY_ROWS).fetch(&mut *reader);
        rows.try_next().await.expect("first row").expect("a row");

        let spec = FacetSpec {
            group: FacetPath::record_path(),
            columns: vec![],
            sample: None,
            missing: false,
        };
        super::facet(&db, 1, &RecordQuery::default(), &spec)
            .await
            .expect("facet");
        // every other connection, the facet's among them, has run what it
        // had queued
        let mut others = Vec::new();
        for _ in 1..pool.options().get_max_connections() {
            let mut conn = pool.acquire().await.expect("acquire");
            sqlx::query("SELECT 1")
                .execute(&mut *conn)
                .await
                .expect("ping");
            others.push(conn);
        }

        let mut n = 1usize;
        while rows.try_next().await.expect("the read continues").is_some() {
            n += 1;
        }
        assert!(n > 50, "{n}");
    }
}
