// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! `GitSyncDB`: a cloudmap file kept in a git-sync database, for
//! `unfurl/cloudmap/gitsync_db.py`. Records cross as JSON strings, so the
//! cloudmap schema stays on the Python side.

use std::future::Future;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, PoisonError};

use pyo3::create_exception;
use pyo3::exceptions::{PyException, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyDict;
use unfurl_git_sync::{
    git, BatchOp, CommitOptions, CommitRef, ConflictState, DbConfig, Error, FormatRegistry,
    OpenOptions, RecordQuery, Resolution, ScanOptions, SyncOutcome, SyncedDir,
};

create_exception!(
    _rust,
    GitSyncError,
    PyException,
    "A git-sync operation failed."
);
create_exception!(
    _rust,
    GitSyncConflict,
    GitSyncError,
    "A write conflicts with a change to the file."
);
create_exception!(
    _rust,
    CommitMissing,
    GitSyncError,
    "The commit the database last saw isn't in the repository: scan with rebuild_missing."
);

/// One runtime per process, shared by every handle in it: a forked child
/// makes its own, and leaves the one it inherited alone.
fn runtime() -> &'static tokio::runtime::Runtime {
    type Owned = Option<(u32, &'static tokio::runtime::Runtime)>;
    static RUNTIME: Mutex<Owned> = Mutex::new(None);
    let pid = std::process::id();
    let mut current = RUNTIME.lock().unwrap_or_else(PoisonError::into_inner);
    match *current {
        Some((owner, runtime)) if owner == pid => runtime,
        _ => {
            let runtime = tokio::runtime::Builder::new_multi_thread()
                .enable_all()
                .build()
                .expect("a tokio runtime");
            let runtime: &'static _ = Box::leak(Box::new(runtime));
            *current = Some((pid, runtime));
            runtime
        }
    }
}

/// Run `future` to completion without holding the GIL.
fn run<T: Send>(
    py: Python<'_>,
    future: impl Future<Output = unfurl_git_sync::Result<T>> + Send,
) -> PyResult<T> {
    py.detach(|| runtime().block_on(future)).map_err(to_py)
}

fn to_py(error: Error) -> PyErr {
    let message = error.to_string();
    match error {
        Error::Conflict { .. } => GitSyncConflict::new_err(message),
        Error::CommitMissing { .. } => CommitMissing::new_err(message),
        _ => GitSyncError::new_err(message),
    }
}

/// An outcome as a dict: the counts, the files written, the branches caught
/// up, and what didn't go through, as `(file, section, key)` conflicts and
/// `(file, message)` failures.
fn outcome_dict<'py>(py: Python<'py>, outcome: &SyncOutcome) -> PyResult<Bound<'py, PyDict>> {
    let dict = PyDict::new(py);
    dict.set_item("files_seen", outcome.files_seen)?;
    dict.set_item("files_parsed", outcome.files_parsed)?;
    dict.set_item("records_upserted", outcome.records_upserted)?;
    dict.set_item("records_deleted", outcome.records_deleted)?;
    let written: Vec<String> = outcome
        .written
        .iter()
        .map(|p| p.to_string_lossy().into_owned())
        .collect();
    dict.set_item("written", written)?;
    dict.set_item("caught_up", &outcome.caught_up)?;
    let conflicts: Vec<(&str, &str, &str)> = outcome
        .conflicts
        .iter()
        .map(|c| (c.file_path.as_str(), c.path.as_str(), c.key.as_str()))
        .collect();
    dict.set_item("conflicts", conflicts)?;
    let failures = |failed: &[unfurl_git_sync::FileFailure]| -> Vec<(String, String)> {
        failed
            .iter()
            .map(|f| (f.file_path.clone(), f.error.to_string()))
            .collect()
    };
    dict.set_item("failed", failures(&outcome.failed))?;
    dict.set_item("unparsed", failures(&outcome.unparsed))?;
    let invalid: Vec<&str> = outcome
        .invalid
        .iter()
        .map(|v| v.file_path.as_str())
        .collect();
    dict.set_item("invalid", invalid)?;
    Ok(dict)
}

/// A record as [`GitSyncDB::find`] returns it: `(section, key, record, version)`.
type Found<'py> = (String, String, Bound<'py, PyAny>, i64);

/// An op as [`GitSyncDB::write`] takes it: `(section, key, record, version)`.
type Op<'py> = (String, String, Option<Bound<'py, PyAny>>, Option<i64>);

/// What [`GitSyncDB::write`] did: each op's new version, `None` for one
/// refused, and the refused as `(section, key, reason)`.
type Written = (Vec<Option<i64>>, Vec<(String, String, String)>);

/// One cloudmap file in a git working tree, read and written through a
/// git-sync database. A forked child can't use one its parent opened.
#[pyclass(frozen)]
pub struct GitSyncDB {
    sync: Arc<SyncedDir>,
    /// The process that opened it.
    pid: u32,
    file_path: String,
    /// The open handles on this one's database, which the last to close
    /// closes.
    handles: Arc<AtomicUsize>,
    closed: AtomicBool,
}

impl GitSyncDB {
    fn new(sync: SyncedDir, file_path: String, handles: Arc<AtomicUsize>) -> Self {
        handles.fetch_add(1, Ordering::SeqCst);
        Self {
            sync: Arc::new(sync),
            pid: std::process::id(),
            file_path,
            handles,
            closed: AtomicBool::new(false),
        }
    }

    /// Whether a process other than the one that opened it has it: a forked
    /// child.
    fn inherited(&self) -> bool {
        self.pid != std::process::id()
    }

    /// The handle's directory, refused in a forked child.
    fn sync(&self) -> PyResult<Arc<SyncedDir>> {
        if self.inherited() {
            return Err(GitSyncError::new_err(format!(
                "this git-sync handle was opened by process {} before it forked: open another",
                self.pid
            )));
        }
        Ok(self.sync.clone())
    }

    /// Whether this was the last open handle on the database; marks it
    /// closed.
    fn release(&self) -> bool {
        !self.closed.swap(true, Ordering::SeqCst)
            && self.handles.fetch_sub(1, Ordering::SeqCst) == 1
    }
}

impl Drop for GitSyncDB {
    fn drop(&mut self) {
        if self.inherited() {
            // dropping its pool would wake worker threads that stayed in the
            // parent, which aborts a child on macOS: leak it instead
            std::mem::forget(Arc::clone(&self.sync));
            return;
        }
        self.release();
    }
}

/// A handle's options: only `file_path`, committed or not.
fn file_options(file_path: &str) -> OpenOptions {
    let pathspec = format!(":(literal){file_path}");
    OpenOptions::default()
        .pathspecs([pathspec.as_str()])
        .untracked(true)
}

/// `record` as JSON: converted directly, or where a key isn't a `str` --
/// YAML reads `80:` and `on:` as an int and a bool -- through `json.dumps`,
/// which turns such keys into strings. A `ValueError` if it isn't JSON data;
/// a float that isn't finite is converted to null.
fn to_json(py: Python<'_>, record: &Bound<'_, PyAny>) -> PyResult<serde_json::Value> {
    if let Ok(json) = pythonize::depythonize(record) {
        return Ok(json);
    }
    let text: String = py
        .import("json")?
        .call_method1("dumps", (record,))
        .map_err(|e| PyValueError::new_err(e.to_string()))?
        .extract()?;
    serde_json::from_str(&text).map_err(|e| PyValueError::new_err(e.to_string()))
}

#[pymethods]
impl GitSyncDB {
    /// Open the cloudmap at `file_path`, relative to `repo_path`, a git
    /// working tree's root or a directory in no repository, with the SQLite
    /// database `db_url` names (an sqlx URL, its path percent-encoded, such
    /// as `sqlite:///abs/path.sqlite?mode=rwc` to create it if it doesn't
    /// exist). The handle reads and writes only that file, committed or not.
    #[staticmethod]
    fn open(
        py: Python<'_>,
        repo_path: String,
        db_url: String,
        file_path: String,
    ) -> PyResult<Self> {
        if !db_url.starts_with("sqlite:") {
            return Err(PyValueError::new_err(format!(
                "not a SQLite database URL: {db_url}"
            )));
        }
        let db = DbConfig::Sqlite { url: db_url };
        let options = file_options(&file_path);
        let sync = run(py, async move {
            SyncedDir::open(
                repo_path,
                db,
                FormatRegistry::with_builtins(),
                git::Trust::Full,
                options,
            )
            .await
        })?;
        sync.db().index_text_in_background(true);
        Ok(Self::new(sync, file_path, Arc::default()))
    }

    /// [`Self::open`] the cloudmap at `file_path`, relative to `repo_path`,
    /// on this handle's database, sharing its connections.
    fn open_on(&self, py: Python<'_>, repo_path: String, file_path: String) -> PyResult<Self> {
        if self.closed.load(Ordering::SeqCst) {
            return Err(PyValueError::new_err("the database is closed"));
        }
        let db = self.sync()?.db().clone();
        let options = file_options(&file_path);
        let sync = run(py, async move {
            SyncedDir::open_on(
                repo_path,
                db,
                FormatRegistry::with_builtins(),
                git::Trust::Full,
                options,
            )
            .await
        })?;
        Ok(Self::new(sync, file_path, self.handles.clone()))
    }

    /// Whether the database holds the file: a scan has taken it in.
    fn has_file(&self, py: Python<'_>) -> PyResult<bool> {
        let (sync, file_path) = (self.sync()?, self.file_path.clone());
        let file = run(py, async move { sync.get_file(&file_path).await })?;
        Ok(file.is_some_and(|f| !f.deleted))
    }

    /// Take in the file and the repository's history since the last scan.
    #[pyo3(signature = (rebuild_missing=false))]
    fn scan<'py>(&self, py: Python<'py>, rebuild_missing: bool) -> PyResult<Bound<'py, PyDict>> {
        let sync = self.sync()?;
        let options = ScanOptions::default().rebuild_missing(rebuild_missing);
        let outcome = run(
            py,
            async move { sync.update_from_working_dir(options).await },
        )?;
        outcome_dict(py, &outcome)
    }

    /// The records under `section` (a JSON pointer such as
    /// `/repositories`), as `(section, key, record, version)`: all of them, the one at
    /// `key` (or one of its aliases, with `alias`), or those of one of
    /// `type_names` (or their subtypes, with `subtypes`).
    #[pyo3(signature = (section, key=None, type_names=None, subtypes=true, alias=true))]
    fn find<'py>(
        &self,
        py: Python<'py>,
        section: &str,
        key: Option<&str>,
        type_names: Option<Vec<String>>,
        subtypes: bool,
        alias: bool,
    ) -> PyResult<Vec<Found<'py>>> {
        let mut query = RecordQuery::default()
            .file_path(self.file_path.as_str())
            .path(section)
            .subtypes(subtypes)
            .alias(alias);
        if let Some(key) = key {
            query = query.key(key);
        }
        if let Some(names) = type_names {
            query = query.type_names(names);
        }
        let sync = self.sync()?;
        let records = run(py, async move { sync.find_records(&query).await })?;
        records
            .into_iter()
            .map(|r| {
                let record = pythonize::pythonize(py, &r.json)?;
                Ok((r.path, r.key, record, r.version))
            })
            .collect()
    }

    /// Write `record` at `key` under `section`, pending until
    /// [`Self::save`]; a `ValueError` if it isn't JSON data.
    fn upsert(
        &self,
        py: Python<'_>,
        section: String,
        key: String,
        record: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        let json = to_json(py, record)?;
        let (sync, file_path) = (self.sync()?, self.file_path.clone());
        run(py, async move {
            sync.upsert_record(Some(&file_path), &section, &key, json, None, false)
                .await
        })?;
        Ok(())
    }

    /// Apply `ops`, each `(section, key, record, version)`, in one
    /// transaction, pending until [`Self::save`]: `record` written at `key`
    /// under `section`, or with `None` the record deleted. An op is refused
    /// if the record was written after `version`, a version [`Self::find`]
    /// or a write gave, or with `0` if a live record is there; `None`
    /// doesn't check. The rest are written. Each op's new version, `None`
    /// for one refused, and the refused as `(section, key, reason)`. A
    /// `ValueError` if a record isn't JSON data.
    fn write(&self, py: Python<'_>, ops: Vec<Op<'_>>) -> PyResult<Written> {
        let n = ops.len();
        let file_path = Some(self.file_path.clone());
        let batch = ops
            .into_iter()
            .map(|(path, key, record, version)| {
                let expected = version.map(|v| match v {
                    0 => CommitRef::Absent,
                    v => CommitRef::Pending(v),
                });
                Ok(match record {
                    Some(record) => BatchOp::Upsert {
                        file_path: file_path.clone(),
                        path,
                        key,
                        json: to_json(py, &record)?,
                        expected,
                        resolve: false,
                    },
                    None => BatchOp::Delete {
                        file_path: file_path.clone(),
                        path,
                        key,
                        expected,
                        resolve: false,
                    },
                })
            })
            .collect::<PyResult<Vec<_>>>()?;
        let sync = self.sync()?;
        let outcome = run(
            py,
            async move { sync.apply_batch(batch, false, None).await },
        )?;
        let mut versions = vec![None; n];
        for applied in outcome.applied {
            versions[applied.index] = Some(applied.outcome.version);
        }
        let refused = outcome
            .failed
            .into_iter()
            .map(|f| (f.path, f.key, f.error.to_string()))
            .collect();
        Ok((versions, refused))
    }

    /// Delete the record at `key` under `section`, pending until
    /// [`Self::save`].
    fn delete(&self, py: Python<'_>, section: String, key: String) -> PyResult<()> {
        let (sync, file_path) = (self.sync()?, self.file_path.clone());
        run(py, async move {
            sync.delete_record(Some(&file_path), &section, &key, None, false)
                .await
        })?;
        Ok(())
    }

    /// The `(section, key)` of each record in this cloudmap that's in
    /// conflict, whichever handle's scan found it.
    fn conflicts(&self, py: Python<'_>) -> PyResult<Vec<(String, String)>> {
        let (sync, file_path) = (self.sync()?, self.file_path.clone());
        let records = run(
            py,
            async move { sync.list_conflicts(Some(&file_path)).await },
        )?;
        Ok(records
            .into_iter()
            .filter(|r| r.conflict == Some(ConflictState::Conflict))
            .map(|r| (r.path, r.key))
            .collect())
    }

    /// Settle the conflict at `key` under `section` with the file's value,
    /// withdrawing the pending change.
    fn resolve(&self, py: Python<'_>, section: String, key: String) -> PyResult<()> {
        let (sync, file_path) = (self.sync()?, self.file_path.clone());
        run(py, async move {
            sync.resolve_conflict(&file_path, &section, &key, Resolution::Theirs, None)
                .await
        })?;
        Ok(())
    }

    /// Write the pending changes into the file.
    fn save<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let sync = self.sync()?;
        let outcome = run(py, async move { sync.save_changes().await })?;
        outcome_dict(py, &outcome)
    }

    /// Commit the saved changes with `message`; the new commit, or `None`
    /// when HEAD already holds them (they're attributed to it) or there is
    /// no repository.
    fn commit(&self, py: Python<'_>, message: String) -> PyResult<Option<String>> {
        let Some(repo) = self.sync()?.repository() else {
            return Ok(None);
        };
        let committed = run(py, async move {
            repo.commit_repository(&message, CommitOptions::default())
                .await
        })?;
        Ok(committed.commit.map(|c| c.to_string()))
    }

    /// Wait for the background indexing of record text to finish; returns
    /// how many records' text is still queued.
    fn wait_for_text_index(&self, py: Python<'_>) -> PyResult<i64> {
        let sync = self.sync()?;
        run(py, async move {
            sync.db().wait_for_text_index().await;
            sync.db().pending_text().await
        })
    }

    /// Close the handle, and the database's connections if it's the last
    /// open handle on them; the handle can't be used after. In a forked
    /// child, only the handle.
    fn close(&self, py: Python<'_>) -> PyResult<()> {
        if self.inherited() {
            self.closed.store(true, Ordering::SeqCst);
            return Ok(());
        }
        if !self.release() {
            return Ok(());
        }
        let sync = self.sync.clone();
        run(py, async move {
            sync.db().close().await;
            Ok(())
        })
    }
}

/// Adds `GitSyncDB` and its exceptions to the module.
pub(crate) fn add(m: &Bound<'_, PyModule>) -> PyResult<()> {
    let py = m.py();
    m.add_class::<GitSyncDB>()?;
    m.add("GitSyncError", py.get_type::<GitSyncError>())?;
    m.add("GitSyncConflict", py.get_type::<GitSyncConflict>())?;
    m.add("CommitMissing", py.get_type::<CommitMissing>())?;
    Ok(())
}
