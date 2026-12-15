// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Taking one file's contents into the database.
//!
//! The per-file transaction behind
//! [`crate::SyncedRepo::update_from_working_dir`]: upsert the file row,
//! upsert every record the document holds, delete the ones that
//! vanished, and leave in-flight client edits alone -- the scan's job
//! is taking in disk changes, not undoing writes that haven't reached
//! the file yet. Where the two disagree, [`crate::conflict`] decides
//! what that means and records it.

use std::collections::{BTreeMap, BTreeSet};

use crate::branches::CatchUp;
use crate::commit::CommitId;
use crate::conflict::{classify_conflict, drop_conflict_row, refresh_conflict_row, TheirSide};
use crate::db::store::{Filter, Scope, Store};
use crate::db::tables::{At, FileRow, NewRecordRow, Place, RecordRow};
use crate::dir::SyncedDir;
use crate::error::Result;
use crate::format::SectionKind;
use crate::ids::History;
use crate::model::{ConflictState, Record, RecordConflict, SyncOutcome};
use crate::segments::{self, FileWins, Origin, Value};

/// One file the scan parsed, as the record upsert needs it.
///
/// Grouped because these travel together through the whole sync path,
/// and `rel_path` and `source_oid` are adjacent `&str`s that a positional
/// call site could silently transpose.
pub(crate) struct ScannedFile<'a> {
    /// Working-tree-relative path of the file.
    pub(crate) rel_path: &'a str,
    /// Commit that last touched the path — what scanned records are
    /// stamped with, clean or dirty: [`CommitId::UNCOMMITTED`] for a path
    /// no commit has carried. `None` takes the records in as edits.
    pub(crate) record_commit_id: Option<CommitId>,
    /// The same commit when the on-disk blob matches the index entry,
    /// `None` when the file is dirty — what the file row gets, so a
    /// NULL there means "this content is not in git".
    pub(crate) file_commit_id: Option<CommitId>,
    /// Blob OID of the exact bytes `value` was parsed from.
    pub(crate) source_oid: &'a str,
    /// The parsed document.
    pub(crate) value: &'a serde_json::Value,
    /// The format that claimed it.
    pub(crate) format: &'a dyn crate::format::DataFormat,
    /// The file wins over every in-flight edit — see
    /// [`crate::ScanOptions::force`].
    pub(crate) force: bool,
    /// `Git-Sync-Resolves-Version: N` from the commit that last touched
    /// the path: in-flight rows at `version <= N` are the file author's
    /// to overwrite. `None` when the commit carries no such trailer.
    pub(crate) resolves_version: Option<i64>,
    /// What the format made of the document — see
    /// [`crate::DataFormat::validate_document`].
    ///
    /// Sections and records it rejected are left out of the index and out
    /// of the prune: a rejected record keeps whatever row it already had
    /// rather than being overwritten by a value known to be wrong, and a
    /// rejected *section* keeps all of its rows, because a section that
    /// isn't a mapping enumerates as empty and would otherwise read as
    /// "every record here was removed".
    pub(crate) validation: &'a crate::Validation,
}

/// A parsed document plus the format that claimed it, as
/// [`SyncedRepo::parse_and_detect`] returns it. The format borrows
/// from the registry, which lives as long as the [`SyncedRepo`].
pub(crate) struct ParsedDoc<'a> {
    pub(crate) format: &'a dyn crate::format::DataFormat,
    pub(crate) value: serde_json::Value,
    /// What [`crate::DataFormat::validate_document`] made of it. A
    /// `fatal` document never gets this far — the scan skips the file.
    pub(crate) validation: std::sync::Arc<crate::Validation>,
}

/// The `(path, key, value)` of every record a parsed document holds,
/// under each path prefix its format claims.
///
/// A [`SectionKind::Singleton`] prefix yields one record for the whole
/// section, keyed by the section's own name; a `Map` prefix yields one
/// per child.
fn document_records(
    value: &serde_json::Value,
    format: &dyn crate::format::DataFormat,
    validation: &crate::Validation,
) -> Vec<(String, String, serde_json::Value)> {
    let mut records: Vec<(String, String, serde_json::Value)> = Vec::new();
    for prefix in format.path_prefixes() {
        if format.section_kind(prefix) == SectionKind::Singleton {
            // Absent is the only way a singleton has no record: unlike a
            // map section there is nothing to enumerate, so whatever is
            // there is the record, object or not. A singleton's key is the
            // section's own name, and so is the only way validation can
            // have addressed it.
            if let Some(child) = value.get(*prefix) {
                if validation.rejects(prefix, prefix) {
                    continue;
                }
                records.push((format!("/{prefix}"), (*prefix).to_string(), child.clone()));
            }
            continue;
        }
        let Some(section) = value.get(*prefix).and_then(|v| v.as_object()) else {
            continue;
        };
        for (key, child) in section {
            // A rejected record is not extracted, so it cannot overwrite
            // the row already there; `upsert_file_and_records_inner` also
            // keeps that row out of the prune, or skipping would delete
            // it instead of preserving it.
            if validation.rejects(prefix, key) {
                continue;
            }
            records.push((format!("/{prefix}"), key.clone(), child.clone()));
        }
    }
    records
}

/// Every `(section, key)` validation rejected as a single record.
///
/// Section-level rejections are excluded: they have no key, and the prune
/// skips their whole path rather than listing keys it cannot enumerate.
fn validation_rejected_records(
    validation: &crate::Validation,
) -> impl Iterator<Item = (&str, String)> {
    validation
        .errors
        .keys()
        .filter_map(|(section, key)| key.as_ref().map(|k| (section.as_str(), k.clone())))
}

/// One file whose blob at HEAD differs from what the committed segments
/// hold: its records at HEAD, or `None` when HEAD no longer has it.
pub(crate) struct HeadFile {
    pub(crate) rel_path: String,
    pub(crate) blob: Option<String>,
    pub(crate) format: String,
    /// `(path, key, value)` of every record, as [`document_records`]
    /// extracts them.
    pub(crate) records: Vec<(String, String, serde_json::Value)>,
    /// Records and sections validation rejected: their rows are left as
    /// they are.
    pub(crate) rejected: BTreeSet<(String, String)>,
    pub(crate) skip_paths: BTreeSet<String>,
}

impl HeadFile {
    pub(crate) fn new(
        rel_path: String,
        blob: Option<String>,
        doc: Option<&ParsedDoc<'_>>,
        format: &str,
    ) -> Self {
        let (records, rejected, skip_paths) = match doc {
            Some(doc) => (
                document_records(&doc.value, doc.format, &doc.validation),
                validation_rejected_records(&doc.validation)
                    .map(|(section, key)| (format!("/{section}"), key))
                    .collect(),
                doc.validation
                    .rejected_sections()
                    .map(|section| format!("/{section}"))
                    .collect(),
            ),
            None => Default::default(),
        };
        HeadFile {
            rel_path,
            blob,
            format: format.to_string(),
            records,
            rejected,
            skip_paths,
        }
    }

    pub(crate) fn skips(&self, path: &str, key: &str) -> bool {
        self.skip_paths.contains(path)
            || self.rejected.contains(&(path.to_string(), key.to_string()))
    }
}

/// The ids rollups name, which a record a scan writes takes first (§3.5).
pub(crate) enum Named<'a, 's> {
    /// The commit's own rollup, which every row it names must take.
    Rollup(&'a BTreeMap<Place, i64>),
    /// Each value's, walked back through parents to the commit that set
    /// it (§4.9); an id another place holds is passed over.
    Walk(&'a mut History<'s>),
}

impl Named<'_, '_> {
    /// The ids for the places `changes` gives a value.
    fn ids(
        &mut self,
        commit: CommitId,
        changes: &BTreeMap<Place, Option<serde_json::Value>>,
    ) -> Result<BTreeMap<Place, i64>> {
        let history = match self {
            Named::Rollup(named) => return Ok((*named).clone()),
            Named::Walk(history) => history,
        };
        let mut ids = BTreeMap::new();
        for p in changes.iter().filter(|(_, c)| c.is_some()).map(|(p, _)| p) {
            if let Some(id) = history.id(commit, &p.file_path, &p.path, &p.key)? {
                ids.insert(p.clone(), id);
            }
        }
        Ok(ids)
    }
}

/// The committed side of a scan (§4.3): bring the head up to `commit`,
/// whose blobs of `files` differ from what the committed segments hold.
/// Returns the files whose draft side has to be reconciled again: those
/// that changed, and those pending edits followed their records out of.
async fn advance_head<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    sync: &SyncedDir,
    commit: CommitId,
    files: &[HeadFile],
    mut named: Named<'_, '_>,
    stats: &mut SyncOutcome,
) -> Result<BTreeSet<String>> {
    let w = sync.worktree_id();
    let chain = DB::visible(tx, w, Scope::Chain, Filter::All).await?;
    let live_at = |p: &Place| chain.iter().find(|r| !r.deleted && r.at() == p.as_at());
    let mut changes: BTreeMap<Place, Option<serde_json::Value>> = BTreeMap::new();
    for f in files {
        let head: BTreeMap<Place, &serde_json::Value> = f
            .records
            .iter()
            .map(|(path, key, v)| (Place::new(&f.rel_path, path, key), v))
            .collect();
        let shown: BTreeSet<Place> = chain
            .iter()
            .filter(|r| r.file_path == f.rel_path && !r.deleted)
            .map(Place::from)
            .collect();
        for p in head.keys().chain(&shown).collect::<BTreeSet<_>>() {
            if f.skips(&p.path, &p.key) {
                continue;
            }
            let now = head.get(p).copied();
            if now != live_at(p).map(|r| &r.json) {
                changes.insert(p.clone(), now.cloned());
            }
        }
    }
    if changes.is_empty() {
        return Ok(BTreeSet::new());
    }
    let must_take = matches!(named, Named::Rollup(_));
    let named = match &mut named {
        // a new family's first scan: had a commit this database made been
        // in reach, opening the worktree would have forked its family
        Named::Walk(_) if chain.is_empty() => BTreeMap::new(),
        named => named.ids(commit, &changes)?,
    };
    // A record that left one file and arrived at the same section and key
    // of another in this scan moved: it keeps its `key_id`, and other
    // drafts' entries an edit of it made (§3.5).
    let mut moved: BTreeMap<Place, (i64, Vec<segments::OtherEntry>)> = BTreeMap::new();
    for (p, change) in &changes {
        if change.is_none() || live_at(p).is_some() {
            continue;
        }
        let from = changes.iter().find(|(q, c)| {
            c.is_none()
                && q.file_path != p.file_path
                && (&q.path, &q.key) == (&p.path, &p.key)
                && live_at(q).is_some()
        });
        if let Some((q, _)) = from {
            let left = live_at(q).expect("checked");
            let entries = segments::other_entries(tx, &[left], w)
                .await?
                .into_iter()
                .filter(|e| e.tag() == left.key_id)
                .collect();
            moved.insert(p.clone(), (left.key_id, entries));
        }
    }
    // no two places share an id: those unchanged keep theirs, and each
    // place scanned takes one no earlier place took
    let kept: BTreeSet<i64> = chain
        .iter()
        .filter(|r| !r.deleted)
        .filter(|r| !changes.contains_key(&Place::from(*r)))
        .map(|r| r.key_id)
        .collect();
    let mut taken = kept.clone();
    let mut rollup: BTreeMap<&Place, i64> = BTreeMap::new();
    for (p, change) in &changes {
        if let Some(&id) = named
            .get(p)
            .filter(|id| change.is_some() && !taken.contains(id))
        {
            taken.insert(id);
            rollup.insert(p, id);
        }
        // the commit message already names it: a row that doesn't get it
        // makes the rollup wrong
        debug_assert!(
            !must_take
                || change.is_none()
                || named.get(p).is_none_or(|id| rollup.get(p) == Some(id)),
            "{p:?}: the rollup names id {:?}, which another place took",
            named.get(p)
        );
    }
    let mut given: BTreeSet<i64> = BTreeSet::new();
    let first = DB::next_version(tx, sync.family_id(), changes.len() as i64).await?;
    for (i, (p, change)) in changes.iter().enumerate() {
        let ids = segments::KeyIds {
            named: rollup.get(p).copied(),
            moved: moved.remove(p),
            elsewhere: rollup
                .iter()
                .filter(|&(q, _)| *q != p)
                .map(|(_, &id)| id)
                .chain(kept.union(&given).copied())
                .collect(),
        };
        let written = segments::scan_key(
            tx,
            w,
            p.as_at(),
            change.as_ref(),
            commit,
            first + i as i64,
            ids,
        )
        .await?;
        if let (Some(written), Some(value)) = (written, change) {
            given.insert(written.key_id);
            stats.records_upserted += 1;
            if let Some(format) = sync.formats().for_path(&p.path) {
                let record = Record {
                    id: written.key_id,
                    worktree_id: w,
                    file_path: p.file_path.clone(),
                    path: p.path.clone(),
                    key: p.key.clone(),
                    commit_id: Some(commit),
                    json: value.clone(),
                    deleted: false,
                    version: first + i as i64,
                    conflict: None,
                };
                DB::replace_aliases(tx, written.id, &format.find_alias(&record)).await?;
            }
        } else if change.is_none() {
            stats.records_deleted += 1;
        }
    }
    let mut touched: BTreeSet<String> = changes.keys().map(|p| p.file_path.clone()).collect();
    touched.extend(segments::follow_records(tx, w).await?);
    Ok(touched)
}

/// One file's working tree, as the draft side of a scan takes it in.
pub(crate) struct DiskFile<'a> {
    pub(crate) file: ScannedFile<'a>,
    /// The file is gone from the working tree: its records are taken in
    /// as deleted and the file row marked for removal.
    pub(crate) gone: bool,
}

/// Whether the file's value `theirs` diverges from pending edit `x`: the
/// three-way decision, against the committed version the edit was made
/// over.
fn diverges(
    x: &RecordRow,
    theirs: Option<&serde_json::Value>,
) -> Option<crate::model::RecordConflictKind> {
    classify_conflict(
        &x.json,
        x.deleted,
        x.has_base(),
        x.base_json.as_ref(),
        theirs,
    )
}

/// One file's records as the working tree has them, and what validation
/// rejected, which keeps whatever row it had.
struct DiskRecords {
    values: BTreeMap<(String, String), serde_json::Value>,
    rejected: BTreeSet<(String, String)>,
    rejected_paths: BTreeSet<String>,
}

impl DiskRecords {
    fn of(disk: &DiskFile<'_>) -> Self {
        let file = &disk.file;
        let values = if disk.gone {
            BTreeMap::new()
        } else {
            document_records(file.value, file.format, file.validation)
                .into_iter()
                .map(|(path, key, v)| ((path, key), v))
                .collect()
        };
        DiskRecords {
            values,
            rejected: validation_rejected_records(file.validation)
                .map(|(section, key)| (format!("/{section}"), key))
                .collect(),
            rejected_paths: file
                .validation
                .rejected_sections()
                .map(|section| format!("/{section}"))
                .collect(),
        }
    }

    fn rejected(&self, path: &str, key: &str) -> bool {
        self.rejected_paths.contains(path)
            || self.rejected.contains(&(path.to_string(), key.to_string()))
    }
}

/// What one file's keys are reconciled against.
struct FileScan<'a> {
    sync: &'a SyncedDir,
    file: &'a ScannedFile<'a>,
    /// The worktree's draft segment.
    d: i64,
    wins: FileWins,
    /// The committed chain's rows in the file.
    chain: Vec<RecordRow>,
    /// The committed chain's live rows in every file. A scan writes only
    /// to the draft, so this holds for the whole file.
    live: Vec<RecordRow>,
    /// The highest version of an edit a save wrote into the file since a
    /// commit last took its rows.
    written: Option<i64>,
}

/// How the file replaced an edit a save wrote into it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum SavedChange {
    /// The file no longer has the record.
    Removed,
    /// It holds another value.
    Changed,
    /// It has the record back that the edit deleted.
    Restored,
}

impl SavedChange {
    fn name(self) -> &'static str {
        match self {
            SavedChange::Removed => "removed",
            SavedChange::Changed => "changed",
            SavedChange::Restored => "restored",
        }
    }

    /// How the file's value `theirs` replaces edit `p`, where a save that
    /// wrote the file up to version `written` wrote it; `None` where the
    /// file still holds it or no save wrote it.
    fn of(written: Option<i64>, p: &RecordRow, theirs: Option<&serde_json::Value>) -> Option<Self> {
        if written.is_none_or(|v| p.version > v) {
            return None;
        }
        match theirs {
            None if !p.deleted => Some(SavedChange::Removed),
            Some(_) if p.deleted => Some(SavedChange::Restored),
            Some(t) if *t != p.json => Some(SavedChange::Changed),
            _ => None,
        }
    }
}

/// How many edits a scan reports one by one for each file whose values
/// replace those a save wrote, before it sums up the rest.
const SAVED_CHANGES_LOGGED: usize = 10;

/// The edits a save wrote that one file's values replaced.
#[derive(Default)]
struct SavedChanges {
    removed: usize,
    changed: usize,
    restored: usize,
}

impl SavedChanges {
    /// Count `change`, at `path` and `record` of `file`, logging it while
    /// the file has had no more than [`SAVED_CHANGES_LOGGED`].
    fn add(&mut self, file: &str, path: &str, record: &str, change: SavedChange) {
        if self.total() < SAVED_CHANGES_LOGGED {
            tracing::warn!(
                file,
                path,
                record,
                change = change.name(),
                "the file's value replaces a saved, uncommitted edit"
            );
        }
        match change {
            SavedChange::Removed => self.removed += 1,
            SavedChange::Changed => self.changed += 1,
            SavedChange::Restored => self.restored += 1,
        }
    }

    fn total(&self) -> usize {
        self.removed + self.changed + self.restored
    }

    /// Sum up `file`'s count, if more than were logged one by one.
    fn summarize(&self, file: &str) {
        if self.total() > SAVED_CHANGES_LOGGED {
            tracing::warn!(
                file,
                removed = self.removed,
                changed = self.changed,
                restored = self.restored,
                "the file's values replace saved, uncommitted edits"
            );
        }
    }
}

/// The draft side of a scan (§4.3): take one file's working tree into
/// the draft, key by key, against the committed chain. A pending edit the
/// file disagrees with keeps both sides, as a conflict row, unless the
/// file has the last word ([`FileWins`]).
async fn reconcile_file<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    sync: &SyncedDir,
    disk: &DiskFile<'_>,
    stats: &mut SyncOutcome,
) -> Result<()> {
    let w = sync.worktree_id();
    let file = &disk.file;
    let records = DiskRecords::of(disk);
    let scan = FileScan {
        sync,
        file,
        d: DB::segs(tx, w).await?.draft,
        wins: if file.force {
            FileWins::Always
        } else {
            file.resolves_version
                .map_or(FileWins::Never, FileWins::Diverged)
        },
        chain: DB::visible(tx, w, Scope::Chain, Filter::File(file.rel_path)).await?,
        live: DB::visible(tx, w, Scope::Chain, Filter::All)
            .await?
            .into_iter()
            .filter(|r| !r.deleted)
            .collect(),
        // a file the scan didn't read says nothing about what a save wrote
        written: match disk.gone {
            true => None,
            false => DB::written_version(tx, w, file.rel_path).await?,
        },
    };
    let draft = DB::rows_in(tx, scan.d, Some(file.rel_path), false).await?;
    let conflicts = DB::rows_in(tx, scan.d, Some(file.rel_path), true).await?;
    let places: BTreeSet<(String, String)> = records
        .values
        .keys()
        .cloned()
        .chain(scan.chain.iter().map(|r| (r.path.clone(), r.key.clone())))
        .chain(draft.iter().map(|r| (r.path.clone(), r.key.clone())))
        .chain(conflicts.iter().map(|r| (r.path.clone(), r.key.clone())))
        .collect();
    let mut saved = SavedChanges::default();
    for (path, key) in places {
        if records.rejected(&path, &key) {
            continue;
        }
        let at = At {
            file_path: file.rel_path,
            path: &path,
            key: &key,
        };
        let theirs = records.values.get(&(path.clone(), key.clone()));
        if let Some(change) = reconcile_key(tx, &scan, at, theirs, stats).await? {
            saved.add(file.rel_path, &path, &key, change);
        }
    }
    saved.summarize(file.rel_path);
    DB::upsert_file(
        tx,
        w,
        &FileRow {
            path: file.rel_path,
            format: file.format.name(),
            commit_id: Some(file.file_commit_id),
            source_oid: Some((!file.source_oid.is_empty()).then_some(file.source_oid)),
            committed_oid: None,
        },
    )
    .await?;
    if disk.gone {
        DB::set_file_deleted(tx, w, file.rel_path, true).await?;
    }
    Ok(())
}

/// Take the file's value at `at`, `theirs`, into the draft: `None` where
/// the file has no record there. Returns how it replaced an edit a save
/// wrote, if it did.
async fn reconcile_key<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    scan: &FileScan<'_>,
    at: At<'_>,
    theirs: Option<&serde_json::Value>,
    stats: &mut SyncOutcome,
) -> Result<Option<SavedChange>> {
    let d = scan.d;
    let existing = segments::conflict_row(tx, d, at).await?;
    // the edit the file's value replaces: its record continues
    let mut withdrawn = None;
    let mut saved = None;
    let mut x = DB::row_at(tx, d, at).await?;
    if let Some(p) = x.as_ref().filter(|x| x.is_edit()) {
        match pending_edit(tx, scan, at, p, theirs, existing.as_ref(), stats).await? {
            None => return Ok(None),
            Some(w) => {
                withdrawn = Some(w.key_id);
                saved = w.saved;
                x = None;
            }
        }
    }
    take_file_value(
        tx,
        scan,
        at,
        theirs,
        Taking {
            x,
            withdrawn,
            existing,
        },
        stats,
    )
    .await?;
    Ok(saved)
}

/// What [`take_file_value`] takes the file's value in over.
struct Taking {
    /// The draft's row at the key, unless an edit there was withdrawn.
    x: Option<RecordRow>,
    /// The `key_id` of the edit withdrawn.
    withdrawn: Option<i64>,
    /// The conflict row at the key.
    existing: Option<RecordRow>,
}

/// [`reconcile_key`] once no pending edit stands at `at`.
async fn take_file_value<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    scan: &FileScan<'_>,
    at: At<'_>,
    theirs: Option<&serde_json::Value>,
    taking: Taking,
    stats: &mut SyncOutcome,
) -> Result<()> {
    let d = scan.d;
    let Taking {
        mut x,
        withdrawn,
        existing,
    } = taking;
    drop_conflict_row(tx, scan.sync, at, existing.as_ref()).await?;
    let committed = scan.chain.iter().find(|r| r.at() == at && !r.deleted);
    // a value taken in from the file is the record git has at its
    // place, else the draft's there unless git has it at another
    // place, else a new one
    let elsewhere: BTreeSet<i64> = scan
        .live
        .iter()
        .filter(|r| r.at() != at)
        .map(|r| r.key_id)
        .collect();
    if let Some(r) = x {
        x = align_id(tx, scan.sync.worktree_id(), d, r, committed, &elsewhere).await?;
    }
    let withdrawn = withdrawn.filter(|id| !elsewhere.contains(id));
    if theirs == committed.map(|c| &c.json) {
        if x.is_some() {
            segments::remove_draft_row(tx, d, at).await?;
        }
        return Ok(());
    }
    if x.as_ref().map(|r| (!r.deleted).then_some(&r.json)) == Some(theirs) {
        return Ok(());
    }
    let key_id = committed.map(|c| c.key_id).or(withdrawn);
    take_in(tx, scan, at, theirs, key_id, stats).await
}

/// A pending edit the file's value replaced.
struct Withdrawn {
    key_id: i64,
    /// How, where a save wrote the edit.
    saved: Option<SavedChange>,
}

/// Decide pending edit `p` against the file's value `theirs`: it stands,
/// keeping any divergence as a conflict row, unless it's withdrawn: the
/// file has the last word ([`FileWins`]), or a save wrote the edit and the
/// file no longer holds it, where no conflict row is at its key.
async fn pending_edit<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    scan: &FileScan<'_>,
    at: At<'_>,
    p: &RecordRow,
    theirs: Option<&serde_json::Value>,
    existing: Option<&RecordRow>,
    stats: &mut SyncOutcome,
) -> Result<Option<Withdrawn>> {
    let file = scan.file;
    // A resolution the file hasn't moved under stands: the client
    // already chose, and the next write applies it.
    let stands = existing.is_some_and(|c| {
        c.conflict == Some(ConflictState::Resolved) && (!c.deleted).then_some(&c.json) == theirs
    });
    let kind = diverges(p, theirs);
    // a save that found a conflict at the key didn't write the edit
    let saved = SavedChange::of(scan.written, p, theirs).filter(|_| existing.is_none());
    let file_wins = match scan.wins {
        FileWins::Never => false,
        FileWins::Always => true,
        FileWins::Diverged(n) => p.version <= n && !stands && kind.is_some(),
    };
    if file_wins || saved.is_some() {
        if saved.is_none() {
            tracing::info!(
                file = file.rel_path,
                path = at.path,
                record = at.key,
                "the file's value replaces a pending edit"
            );
        }
        segments::remove_draft_row(tx, scan.d, at).await?;
        return Ok(Some(Withdrawn {
            key_id: p.key_id,
            saved,
        }));
    }
    stats.records_preserved += 1;
    if stands {
        return Ok(None);
    }
    match kind {
        Some(kind) => {
            tracing::warn!(
                file = file.rel_path, path = at.path, record = at.key, kind = ?kind,
                "file diverges from a pending edit; keeping both sides"
            );
            // With the record gone from the file, the conflict
            // row holds the value it dropped.
            let dropped = p.base_json.as_ref().unwrap_or(&p.json);
            refresh_conflict_row(
                tx,
                scan.sync,
                at,
                TheirSide {
                    json: theirs.unwrap_or(dropped),
                    deleted: theirs.is_none(),
                    commit_id: file.file_commit_id,
                },
                existing,
            )
            .await?;
            stats.conflicts.push(RecordConflict {
                file_path: file.rel_path.to_string(),
                path: at.path.to_string(),
                key: at.key.to_string(),
                kind,
                base_commit_id: p.base_commit_id,
                theirs: theirs.cloned(),
            });
        }
        None => drop_conflict_row(tx, scan.sync, at, existing).await?,
    }
    Ok(None)
}

/// Draft row `r` takes the id of the record git has at its place, or a new
/// one where git has its record at another place. Returns the row as it
/// now stands.
async fn align_id<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    w: i64,
    d: i64,
    r: RecordRow,
    committed: Option<&RecordRow>,
    elsewhere: &BTreeSet<i64>,
) -> Result<Option<RecordRow>> {
    match committed {
        Some(c) if c.key_id != r.key_id => {
            DB::set_key_id(tx, r.id, c.key_id).await?;
            segments::retag(tx, w, r.key_id, c.key_id).await?;
            Ok(Some(r))
        }
        None if elsewhere.contains(&r.key_id) => {
            let fresh = segments::renew(tx, d, &r).await?;
            Ok(DB::rows_in(tx, d, Some(&r.file_path), false)
                .await?
                .into_iter()
                .find(|y| y.key_id == fresh))
        }
        _ => Ok(Some(r)),
    }
}

/// Write the file's value at `at` into the draft as record `key_id`, a new
/// one where that's `None`.
async fn take_in<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    scan: &FileScan<'_>,
    at: At<'_>,
    theirs: Option<&serde_json::Value>,
    key_id: Option<i64>,
    stats: &mut SyncOutcome,
) -> Result<()> {
    let sync = scan.sync;
    let file = scan.file;
    let version = DB::next_version(tx, sync.family_id(), 1).await?;
    let value = match theirs {
        Some(v) => Value::Live(v),
        None => Value::Deleted,
    };
    let written = segments::write(
        tx,
        sync.worktree_id(),
        at,
        value,
        Origin::File(file.record_commit_id),
        key_id,
        version,
    )
    .await?;
    match theirs {
        Some(v) => {
            stats.records_upserted += 1;
            let record = Record {
                id: written.key_id,
                worktree_id: sync.worktree_id(),
                file_path: file.rel_path.to_string(),
                path: at.path.to_string(),
                key: at.key.to_string(),
                commit_id: file.record_commit_id,
                json: v.clone(),
                deleted: false,
                version,
                conflict: None,
            };
            DB::replace_aliases(tx, written.id, &file.format.find_alias(&record)).await?;
        }
        None => stats.records_deleted += 1,
    }
    Ok(())
}

/// A file moved in the working tree, uncommitted: its records keep their
/// `key_id`s and versions at `to`. The draft's own rows move there; a
/// committed row gets a draft row at `to` and a draft tombstone at
/// `from`, which the next commit folds into the head.
async fn rename_file<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    sync: &SyncedDir,
    from: &str,
    to: &str,
) -> Result<()> {
    let w = sync.worktree_id();
    let d = DB::segs(tx, w).await?.draft;
    let moved_at = |r: &RecordRow| (r.path.clone(), r.key.clone());
    let mut held: BTreeSet<(String, String)> = BTreeSet::new();
    for x in DB::rows_in(tx, d, Some(from), false)
        .await?
        .into_iter()
        .chain(DB::rows_in(tx, d, Some(from), true).await?)
    {
        let at = At {
            file_path: to,
            path: &x.path,
            key: &x.key,
        };
        DB::relocate(tx, x.id, at).await?;
        if x.conflict.is_none() {
            held.insert(moved_at(&x));
        }
    }
    for c in DB::visible(tx, w, Scope::Chain, Filter::File(from)).await? {
        if c.deleted {
            continue;
        }
        let old = At {
            file_path: from,
            path: &c.path,
            key: &c.key,
        };
        let row = |at, deleted| {
            NewRecordRow::new(at, Some(c.key_id), c.commit_id, &c.json, deleted, c.version)
        };
        DB::insert(tx, d, row(old, true)).await?;
        DB::entry(tx, c.id, d, c.key_id).await?;
        if held.contains(&moved_at(&c)) {
            continue;
        }
        let new = At {
            file_path: to,
            path: &c.path,
            key: &c.key,
        };
        let (id, _) = DB::insert(tx, d, row(new, false)).await?;
        if let Some(format) = sync.formats().for_path(&c.path) {
            let record = Record {
                id: c.key_id,
                worktree_id: w,
                file_path: to.to_string(),
                path: c.path.clone(),
                key: c.key.clone(),
                commit_id: c.commit_id,
                json: c.json.clone(),
                deleted: false,
                version: c.version,
                conflict: None,
            };
            DB::replace_aliases(tx, id, &format.find_alias(&record)).await?;
        }
    }
    if let Some(f) = DB::files(tx, w, Some(from)).await?.pop() {
        DB::upsert_file(
            tx,
            w,
            &FileRow {
                path: to,
                format: &f.format,
                commit_id: Some(None),
                source_oid: Some(f.source_oid.as_deref()),
                committed_oid: None,
            },
        )
        .await?;
        DB::set_file_deleted(tx, w, from, true).await?;
    }
    Ok(())
}

/// Withdraw `file_path`'s pending edits, as resolving a conflict to the
/// file's value does.
pub(crate) async fn withdraw_edits<DB: Store>(
    sync: &SyncedDir,
    pool: &sqlx::Pool<DB>,
    file_path: &str,
) -> Result<()> {
    let mut tx = crate::db::begin_write(pool).await?;
    let d = DB::segs(&mut tx, sync.worktree_id()).await?.draft;
    for x in DB::rows_in(&mut tx, d, Some(file_path), false).await? {
        if x.is_edit() {
            crate::segments::remove_draft_row(&mut tx, d, x.at()).await?;
        }
    }
    tx.commit().await?;
    Ok(())
}

/// The commit a scan brings the head up to.
pub(crate) struct Head<'a, 's> {
    pub(crate) commit: CommitId,
    /// Its files whose blob the committed segments don't hold.
    pub(crate) files: &'a [HeadFile],
    /// Where the ids rollups name are read; `None` where nothing can name one.
    pub(crate) history: Option<&'a mut History<'s>>,
}

/// When the scan of worktree `w`, `family`'s root, which they're read
/// over, brings its head up to `head` with the merges `merged`: the
/// worktrees of the family owning a path prefix to catch up, and how. One
/// whose commit it brings in, merged itself or under a later commit such as
/// a reviewer's, is rebased; one whose files under its prefix it makes those
/// of its commit, as a squash or rebase merge does, is reset; one whose files
/// there it changes otherwise, as a later fix on main does, is rebased, which
/// refuses it unless `head`'s history holds its commit.
async fn owners_to_catch_up<DB: Store>(
    tx: &mut sqlx::Transaction<'_, DB>,
    history: Option<&mut History<'_>>,
    family: i64,
    w: i64,
    head: CommitId,
    merged: &[crate::fork::Merged],
) -> Result<Vec<(i64, CatchUp)>> {
    let Some(history) = history.filter(|_| w == family) else {
        return Ok(Vec::new());
    };
    let owners = DB::owned_prefixes(tx, family).await?;
    let Some(recorded) = DB::head_commit(tx, w)
        .await?
        .filter(|&r| r != head && !owners.is_empty())
    else {
        return Ok(Vec::new());
    };
    let brought: BTreeSet<CommitId> = match merged.is_empty() {
        true => BTreeSet::new(),
        false => crate::git::commits_between(history.repo(), recorded, head)?
            .into_iter()
            .collect(),
    };
    let mut found = Vec::new();
    for (u, _, prefix) in owners {
        let Some(c) = DB::head_commit(tx, u).await? else {
            continue;
        };
        let how = match brought.contains(&c) {
            true => Some(CatchUp::Rebase),
            false if c == head => None,
            false => {
                prefix_change(history.repo(), &prefix, recorded, head, c)?.map(|copy| match copy {
                    true => CatchUp::Reset,
                    false => CatchUp::Rebase,
                })
            }
        };
        if let Some(how) = how {
            found.push((u, how));
        }
    }
    Ok(found)
}

/// When `head` changed what `recorded` held under `prefix`: whether it now
/// holds there what commit `c` does.
fn prefix_change(
    repo: &gix::Repository,
    prefix: &str,
    recorded: CommitId,
    head: CommitId,
    c: CommitId,
) -> Result<Option<bool>> {
    if !crate::git::has_commit(repo, c)? {
        return Ok(None);
    }
    let dir = prefix.trim_end_matches('/');
    let now = crate::git::entry_at(repo, head, dir)?;
    if now == crate::git::entry_at(repo, recorded, dir)? {
        return Ok(None);
    }
    Ok(Some(now == crate::git::entry_at(repo, c, dir)?))
}

/// One scan's changes to the database, in one transaction: the committed
/// side up to `head`, then uncommitted renames, then the draft side of
/// every file that changed on disk or in HEAD, then the re-link (§4.3).
pub(crate) async fn scan_in_pool<DB: Store>(
    sync: &SyncedDir,
    pool: &sqlx::Pool<DB>,
    head: Option<Head<'_, '_>>,
    renames: &[(String, String)],
    disk_files: &[DiskFile<'_>],
    stats: &mut SyncOutcome,
) -> Result<()> {
    let w = sync.worktree_id();
    let mut tx = crate::db::begin_write(pool).await?;
    if let Some(Head {
        commit: head,
        files: head_files,
        history,
    }) = head
    {
        // before reading the head: a fork or split may close or split it
        // (§4.14)
        DB::lock_family(&mut tx, sync.family_id()).await?;
        let mut history = history;
        let merged = crate::fork::end_merged_lines(
            &mut tx,
            history.as_deref_mut(),
            sync.family_id(),
            w,
            head,
        )
        .await?;
        stats.to_catch_up = owners_to_catch_up(
            &mut tx,
            history.as_deref_mut(),
            sync.family_id(),
            w,
            head,
            &merged,
        )
        .await?;
        let named = match history {
            Some(history) => Named::Walk(history),
            None => Named::Rollup(&BTreeMap::new()),
        };
        advance_head(&mut tx, sync, head, head_files, named, stats).await?;
        for f in head_files {
            DB::upsert_file(
                &mut tx,
                w,
                &FileRow {
                    path: &f.rel_path,
                    format: &f.format,
                    commit_id: None,
                    source_oid: None,
                    committed_oid: Some(f.blob.as_deref()),
                },
            )
            .await?;
        }
        DB::set_head_commit(&mut tx, w, head).await?;
        crate::fork::record_merges(&mut tx, sync.family_id(), w, &merged).await?;
    }
    for (from, to) in renames {
        rename_file(&mut tx, sync, from, to).await?;
    }
    for disk in disk_files {
        reconcile_file(&mut tx, sync, disk, stats).await?;
    }
    segments::relink(&mut tx, w).await?;
    tx.commit().await?;
    Ok(())
}

/// What a commit carried, for [`commit_in_pool`].
pub(crate) struct Carried<'a> {
    pub(crate) commit: CommitId,
    /// The files it was made for.
    pub(crate) files: &'a BTreeSet<String>,
    /// Those it deletes.
    pub(crate) removed: &'a [String],
    /// The family's next version before the save: rows from here on were
    /// written after it, and stay in the draft.
    pub(crate) watermark: i64,
    /// The files whose blob at `commit` the head doesn't hold yet.
    pub(crate) head_files: &'a [HeadFile],
    /// The ids its rollup names.
    pub(crate) named: &'a BTreeMap<Place, i64>,
}

/// After a commit carried files, in one transaction (§4.4,
/// C.12): fold the draft rows it carries into the head, then bring the
/// head up to what the commit holds, which takes the file's value where
/// a conflict held an edit back.
pub(crate) async fn commit_in_pool<DB: Store>(
    sync: &SyncedDir,
    pool: &sqlx::Pool<DB>,
    carried: &Carried<'_>,
) -> Result<()> {
    let &Carried {
        commit,
        files,
        removed,
        watermark,
        head_files,
        named,
    } = carried;
    let w = sync.worktree_id();
    let mut stats = SyncOutcome::default();
    let mut tx = crate::db::begin_write(pool).await?;
    // before the fold reads the head: a fork or split may close or split
    // it (§4.14)
    DB::lock_family(&mut tx, sync.family_id()).await?;
    segments::fold(&mut tx, w, files, commit, watermark).await?;
    for f in files {
        DB::clear_written_version(&mut tx, w, f).await?;
    }
    advance_head(
        &mut tx,
        sync,
        commit,
        head_files,
        Named::Rollup(named),
        &mut stats,
    )
    .await?;
    for f in head_files {
        DB::upsert_file(
            &mut tx,
            w,
            &FileRow {
                path: &f.rel_path,
                format: &f.format,
                commit_id: None,
                source_oid: None,
                committed_oid: Some(f.blob.as_deref()),
            },
        )
        .await?;
    }
    for path in files {
        if removed.contains(path) {
            DB::delete_file(&mut tx, w, path).await?;
            continue;
        }
        if let Some(f) = DB::files(&mut tx, w, Some(path)).await?.pop() {
            DB::upsert_file(
                &mut tx,
                w,
                &FileRow {
                    path,
                    format: &f.format,
                    commit_id: Some(Some(commit)),
                    source_oid: Some(f.source_oid.as_deref()),
                    committed_oid: None,
                },
            )
            .await?;
        }
    }
    DB::set_head_commit(&mut tx, w, commit).await?;
    DB::stamp_txns(&mut tx, w, commit).await?;
    segments::relink(&mut tx, w).await?;
    tx.commit().await?;
    Ok(())
}

/// Pair each orphaned file with the new path holding its exact bytes.
///
/// `arrivals` is `(path, blob oid)` for every tracked path the database
/// has no row for. Only an unambiguous pairing counts -- one orphan and
/// one arrival sharing a blob. Two identical files where one moved, or
/// a copy rather than a move, leave one side ambiguous, and a wrong
/// guess would silently re-point a file's whole record set, so those
/// fall back to delete-and-add: noisier, but never invented.
pub(crate) fn match_renames(
    orphans: &[String],
    known_files: &std::collections::HashMap<String, crate::model::File>,
    arrivals: &[(&str, &str)],
) -> Vec<(String, String)> {
    use std::collections::HashMap;
    let mut by_blob: HashMap<&str, Vec<&str>> = HashMap::new();
    for (path, blob) in arrivals {
        by_blob.entry(blob).or_default().push(path);
    }
    let mut departures: HashMap<&str, Vec<&str>> = HashMap::new();
    for path in orphans {
        if let Some(oid) = known_files[path].source_oid.as_deref() {
            departures.entry(oid).or_default().push(path.as_str());
        }
    }
    let mut out: Vec<(String, String)> = departures
        .iter()
        .filter_map(
            |(oid, from)| match (from.as_slice(), by_blob.get(oid).map(Vec::as_slice)) {
                ([from], Some([to])) => Some(((*from).to_string(), (*to).to_string())),
                _ => None,
            },
        )
        .collect();
    out.sort();
    out
}
