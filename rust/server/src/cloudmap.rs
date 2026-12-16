// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Local handler for `GET /cloudmap` backed by the `unfurl-git-sync`
//! crate.
//!
//! Wires up a [`unfurl_git_sync::SyncedRepo`] at startup when both
//! `cloudmap_repo` and `cloudmap_db_url` are configured. The handler
//! reads the cloudmap from the working tree, applies optional `kind` /
//! `key` filters, and (when `follow > 0`) walks
//! [`unfurl_git_sync::SyncedRepo::find_records_follow`] to populate the
//! second element of the response pair.
//!
//! When the repo is not configured, the handler proxies the request to
//! the Python backend.

use axum::{
    extract::State,
    http::{Request, StatusCode},
    response::{IntoResponse, Json, Response},
};
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::sync::Arc;
use unfurl_git_sync::{
    canonical_facet_key, canonical_json_text, BatchOp, CommitRef, ConflictState, DbConfig,
    FacetColumnRow, FacetPath, FacetRows, FacetSpec, FollowSpec, Followed, FormatRegistry,
    JsonQuery, Layers, Record, RecordQuery, ScanOptions, SyncedRepo, TxnMeta, TypeClosure,
    WorktreeFilter, PREFIX_WILDCARD, WILDCARD,
};

use crate::clone::{relative, Cloner, RequestAccess};
use crate::gitlock::{self, GitLock, GitLocks};
use crate::proxy;
use axum::extract::FromRequest;
use std::time::Duration;
use unfurl_git_sync::formats::cloudmap::EDGE_LABELS;
use unfurl_git_sync::git::Trust;
use unfurl_git_sync::Db;

use crate::routes::{ValidatedJson, ValidatedQuery, ValidatedRepeatedQuery};
use crate::unfurl_types;
use crate::AppState;

mod graph;
pub use graph::handle_graph;

/// Maps cloudmap section name (the URL query value) to its
/// JSON-pointer path stored in the `record.path` column.
const KIND_TO_PATH: &[(&str, &str)] = &[
    ("repositories", "/repositories"),
    ("artifacts", "/artifacts"),
    ("components", "/components"),
    ("services", "/services"),
    ("instantiations", "/instantiations"),
    ("types", "/types"),
];

/// Whether `project_id` (an `auth_project` query value) names the repository
/// `origin` belongs to.
///
/// `worktree.origin` is the remote URL as the database normalizes it, e.g.
/// `unfurl.cloud/onecommons/cloudmap`, so it's the project id
/// `onecommons/cloudmap` on `cloud_server` exactly, with `.git` optional on
/// either side.
///
/// A worktree with no configured remote records its filesystem path as the
/// origin instead, which matches no project id. Serving such a checkout is what
/// `--dev-mode` is for; it bypasses this check entirely.
fn origin_matches(origin: &str, cloud_server: &str, project_id: &str) -> bool {
    fn strip(s: &str) -> &str {
        let s = s.trim_matches('/');
        s.strip_suffix(".git").unwrap_or(s)
    }
    let project = strip(project_id);
    !project.is_empty()
        && crate::clone::project_of(origin, cloud_server).is_some_and(|p| strip(&p) == project)
}

/// Whether a request's `branch` names the branch the configured worktree is
/// checked out on.
///
/// `worktree.branch` holds the short name (`main`, from
/// `gix::Head::referent_name().shorten()`), but a client may spell the
/// request either way, so a `refs/heads/` prefix is stripped from both
/// before comparing. A detached HEAD records the literal `"HEAD"`, which
/// matches no branch name — such a checkout answers only requests that name
/// no particular branch, which [`CloudMapState::project_check`] filters out
/// before calling this.
fn branch_matches(worktree_branch: &str, requested: &str) -> bool {
    fn short(s: &str) -> &str {
        let s = s.trim();
        s.strip_prefix("refs/heads/").unwrap_or(s)
    }
    short(worktree_branch) == short(requested)
}

/// Mint the paging cursor naming `(path, key)` as the last record of a page.
///
/// Just `<section>/<key>`. Section names are a fixed set and contain no
/// "/", so the first one separates the two halves however many the key
/// itself has; nothing needs escaping because the whole token is
/// URL-encoded as a query parameter anyway. The python handler's
/// `_encode_page_token` produces the identical string, so a client may
/// page across the two implementations — which it does whenever this
/// handler proxies a request to python.
pub fn encode_page_token(path: &str, key: &str) -> String {
    format!("{}/{}", path.trim_start_matches('/'), key)
}

/// Inverse of [`encode_page_token`], returning `(path, key)`.
///
/// Checking the section matters: an unrecognised one would otherwise
/// silently resume from the wrong place in the ordering rather than
/// report the bad cursor. Rejects only malformed tokens, never merely
/// stale ones — the cursor is a value rather than a row reference, so the
/// record it names may have been deleted since it was issued.
fn decode_page_token(token: &str) -> Result<unfurl_git_sync::Cursor, LocalError> {
    let bad = || {
        LocalError::BadRequest(format!(
            "page_token {token:?} is not a valid cursor: expected <section>/<key>"
        ))
    };
    let (section, key) = token.split_once('/').ok_or_else(bad)?;
    if key.is_empty() {
        return Err(bad());
    }
    let path = path_for_kind(section).ok_or_else(bad)?;
    // `(path, key)` only, deliberately. A response is
    // `{section: {key: value}}`, so two records sharing a key cannot both
    // appear in it -- a cursor naming a file or a worktree would resume
    // inside such a group and repeat whichever half the client already
    // has. It is also the granularity python's token can express, and the
    // two implementations mint interchangeable tokens.
    Ok(unfurl_git_sync::Cursor::new(path, key))
}

/// Reverse lookup: `record.path` → cloudmap section name.
fn section_for_path(path: &str) -> Option<&'static str> {
    for (section, p) in KIND_TO_PATH {
        if *p == path {
            return Some(section);
        }
    }
    None
}

fn path_for_kind(kind: &str) -> Option<&'static str> {
    for (section, p) in KIND_TO_PATH {
        if *section == kind {
            return Some(p);
        }
    }
    None
}

/// Long-lived cloudmap handle stored in [`crate::AppState`].
#[derive(Clone)]
pub struct CloudMapState {
    /// The checkout reads go through, for any worktree in the database:
    /// the configured one, or with none, any.
    inner: Arc<SyncedRepo>,
    /// With none configured, every checkout: a write naming its project
    /// and branch goes to it, and only their projects are read. One a
    /// request brings up joins them.
    checkouts: Arc<std::sync::RwLock<Vec<ServedCheckout>>>,
    /// With none configured, what brings up a checkout a request names
    /// that isn't among them.
    cloner: Option<Arc<Cloner>>,
    /// Whether `inner` is a configured checkout, which serves a request
    /// naming no project or branch.
    configured: bool,
    /// The server a request's `auth_project` names a project on.
    cloud_server: Arc<str>,
    /// The locks git work in a checkout holds, shared with python; `None`
    /// without Redis, where no other process works in it.
    locks: Option<GitLocks>,
    /// How long a write waits for its checkout's git lock before it's
    /// refused.
    commit_wait: Duration,
    /// With none configured, the worktrees a read naming no project reads:
    /// the default cloudmaps'.
    default_cloudmaps: Arc<Vec<i64>>,
    /// Of them, the one taking submissions: each project's overlay branch
    /// is a branch of its repository.
    submissions: Option<i64>,
    /// What pulls the checkouts served, as python pulls its clones.
    fresh: Option<Arc<crate::fresh::Freshener>>,
}

/// How long a write waits for its checkout's git lock before it's refused.
const COMMIT_WAIT: Duration = Duration::from_secs(30);

/// The message of a `POST /cloudmap` commit that names none.
pub(crate) const DEFAULT_COMMIT_MESSAGE: &str = "Update cloudmap";

/// A checkout served with none configured, by its worktree.
#[derive(Clone)]
struct ServedCheckout {
    origin: String,
    branch: String,
    /// Its repository's default branch, which a write naming none goes to.
    default_branch: String,
    handle: Arc<SyncedRepo>,
}

/// Where a request's project and branch stand among the checkouts served.
enum Found {
    /// Served by this checkout.
    Checkout(Arc<SyncedRepo>),
    /// The project is served, on other branches.
    OtherBranch,
    /// The project isn't served.
    Nothing,
}

/// How a request may reach its project's repository: [`RequestAccess`]
/// from its headers, query and `body`.
pub fn request_access(
    headers: &axum::http::HeaderMap,
    query: Option<&str>,
    body: Option<&Value>,
) -> RequestAccess {
    let field = |name: &str| request_field(query, body, name);
    let private = headers.contains_key("x-git-credentials")
        || ["username", "private_token", "password"]
            .iter()
            .any(|name| field(name).is_some())
        || field("visibility").is_some_and(|v| v != "public");
    RequestAccess {
        private,
        credentials: request_credentials(headers, query, body),
        username: headers
            .get("x-unfurl-username")
            .and_then(|v| v.to_str().ok())
            .unwrap_or_default()
            .to_string(),
    }
}

/// `name` from `query`, or else `body`, as python's args read it.
fn request_field(query: Option<&str>, body: Option<&Value>, name: &str) -> Option<String> {
    let in_query = query.and_then(|q| {
        url::form_urlencoded::parse(q.as_bytes())
            .find(|(key, _)| key == name)
            .map(|(_, value)| value.into_owned())
    });
    in_query.or_else(|| body?.get(name)?.as_str().map(str::to_string))
}

/// The credentials a request carries for its project: its
/// `X-Git-Credentials`, or a `username` with a `private_token` or
/// `password` in its query or `body`, as python reads them.
fn request_credentials(
    headers: &axum::http::HeaderMap,
    query: Option<&str>,
    body: Option<&Value>,
) -> Option<crate::grants::Credentials> {
    let header = headers
        .get("x-git-credentials")
        .and_then(|v| v.to_str().ok())
        .and_then(crate::grants::decode_credentials);
    let field = |name: &str| request_field(query, body, name);
    let (user, secret) = header.or_else(|| {
        let secret = field("private_token").or_else(|| field("password"))?;
        Some((field("username")?, secret))
    })?;
    Some(crate::grants::Credentials {
        grant: String::new(),
        user,
        secret,
    })
}

/// The database `db_url` names, connected, indexing record text in the
/// background: every checkout opened on it shares its pool.
pub async fn connect(
    db_url: &str,
    pool_size: Option<u32>,
) -> Result<Db, Box<dyn std::error::Error + Send + Sync>> {
    let db = Db::connect(&db_config(db_url, pool_size)?).await?;
    db.index_text_in_background(true);
    Ok(db)
}

/// The database `db_url` names: anything starting with `postgres://` or
/// `postgresql://` is Postgres (only when the `unfurl-git-sync/postgres`
/// feature is enabled at build time), its pool at most `pool_size`
/// connections; everything else is SQLite.
pub fn db_config(db_url: &str, pool_size: Option<u32>) -> Result<DbConfig, String> {
    if db_url.starts_with("postgres://") || db_url.starts_with("postgresql://") {
        #[cfg(feature = "postgres")]
        {
            Ok(DbConfig::Postgres {
                url: db_url.into(),
                max_connections: pool_size,
            })
        }
        #[cfg(not(feature = "postgres"))]
        {
            let _ = pool_size;
            Err(format!(
                "cloudmap_db_url is Postgres ({db_url}) but unfurl-server was built \
                 without the `postgres` feature"
            ))
        }
    } else {
        Ok(DbConfig::Sqlite { url: db_url.into() })
    }
}

impl CloudMapState {
    /// Open the working dir, scan it unless `scan` is `None`, and return a
    /// handle suitable for stashing in [`crate::AppState`] plus what the
    /// scan found.
    ///
    /// `None` serves the index as it stands. The outcome is `None` too --
    /// there is nothing to report, and nothing for a caller to threshold
    /// on.
    ///
    /// Both `repo_path` and `db_url` must be set. The DB URL is parsed
    /// to pick the right backend: anything starting with `postgres://`
    /// or `postgresql://` is Postgres (only when the
    /// `unfurl-git-sync/postgres` feature is enabled at build time), its
    /// pool git-sync's default size; everything else is treated as SQLite.
    pub async fn open(
        repo_path: &str,
        db_url: &str,
        scan: Option<ScanOptions>,
    ) -> Result<
        (Self, Option<unfurl_git_sync::SyncOutcome>),
        Box<dyn std::error::Error + Send + Sync>,
    > {
        Self::open_trusting(repo_path, &connect(db_url, None).await?, scan, Trust::Full).await
    }

    /// [`Self::open`], trusting the checkout's own git config to `trust`
    /// (see [`unfurl_git_sync::git::Opener`]).
    pub async fn open_trusting(
        repo_path: &str,
        db: &Db,
        scan: Option<ScanOptions>,
        trust: Trust,
    ) -> Result<
        (Self, Option<unfurl_git_sync::SyncOutcome>),
        Box<dyn std::error::Error + Send + Sync>,
    > {
        let registry = FormatRegistry::with_builtins();
        let synced = SyncedRepo::open_on(
            repo_path,
            db.clone(),
            registry,
            trust,
            unfurl_git_sync::OpenOptions::default(),
        )
        .await?;
        // Returned rather than dropped: the caller decides what a schema
        // violation means for startup, and nothing else ever sees this
        // scan's report.
        let outcome = match scan {
            Some(scan) => Some(synced.update_from_working_dir(scan).await?),
            None => None,
        };
        Ok((Self::from_synced(synced), outcome))
    }

    /// [`Self::open_trusting`] the checkout at `repo_path`, holding its git
    /// lock from `locks` while it's scanned and, if `accept` takes the
    /// scan, its unfinished exports are finished: `None` if it doesn't.
    pub async fn open_locked(
        repo_path: &str,
        db: &Db,
        scan: Option<ScanOptions>,
        accept: impl Fn(&unfurl_git_sync::SyncOutcome) -> bool,
        locks: Option<&GitLocks>,
        trust: Trust,
    ) -> Result<Option<Self>, Box<dyn std::error::Error + Send + Sync>> {
        let lock = gitlock::hold(locks, std::path::Path::new(repo_path), gitlock::TTL).await?;
        let opened = match Self::open_trusting(repo_path, db, scan, trust).await {
            Ok((cm, outcome)) if outcome.as_ref().is_none_or(&accept) => {
                cm.finish_exports().await;
                Ok(Some(cm.with_locks(locks.cloned())))
            }
            Ok(_) => Ok(None),
            Err(e) => Err(e),
        };
        gitlock::release(lock).await;
        opened
    }

    /// Finish the exports a failure in an earlier run left unfinished,
    /// before anything else writes. One that can't be is left, and
    /// logged: its records stay in its branch's draft.
    pub async fn finish_exports(&self) {
        match self.inner.finish_exports().await {
            Ok(done) => {
                for e in done {
                    tracing::info!(
                        branch = e.branch.as_str(),
                        commit = %e.commit,
                        records = e.records.len(),
                        "finished an export an earlier run left unfinished"
                    );
                }
            }
            Err(e) => tracing::warn!(
                error = e.to_string().as_str(),
                "an export an earlier run left unfinished couldn't be finished"
            ),
        }
    }

    /// Serve `checkouts`, one per worktree, with none configured: each
    /// takes the writes naming its project and branch, and reads are of
    /// their projects alone. `None` with none.
    pub async fn serving(
        checkouts: Vec<CloudMapState>,
        locks: Option<GitLocks>,
    ) -> Result<Option<Self>, unfurl_git_sync::Error> {
        let mut routes = Vec::new();
        for c in checkouts {
            let worktree = c.inner.get_worktree().await?;
            routes.push(ServedCheckout {
                default_branch: worktree.default_branch().to_string(),
                origin: worktree.origin,
                branch: worktree.branch,
                handle: c.inner,
            });
        }
        let Some(first) = routes.first() else {
            return Ok(None);
        };
        Ok(Some(Self {
            inner: first.handle.clone(),
            checkouts: Arc::new(std::sync::RwLock::new(routes)),
            cloner: None,
            configured: false,
            cloud_server: crate::config::DEFAULT_CLOUD_SERVER.into(),
            locks,
            commit_wait: COMMIT_WAIT,
            default_cloudmaps: Arc::new(Vec::new()),
            submissions: None,
            fresh: None,
        }))
    }

    /// The repository this state reads from.
    ///
    /// Exposed so callers that already hold a [`CloudMapState`] can drive
    /// the store directly rather than opening a second handle to the same
    /// database.
    pub fn synced(&self) -> &SyncedRepo {
        &self.inner
    }

    /// Wrap an already-opened [`SyncedRepo`] in a [`CloudMapState`].
    ///
    /// Useful in tests that want to control the working dir, database
    /// URL, and format registry directly rather than going through
    /// [`CloudMapState::open`].
    pub fn from_synced(synced: SyncedRepo) -> Self {
        Self {
            inner: Arc::new(synced),
            checkouts: Arc::new(std::sync::RwLock::new(Vec::new())),
            cloner: None,
            configured: true,
            cloud_server: crate::config::DEFAULT_CLOUD_SERVER.into(),
            locks: None,
            commit_wait: COMMIT_WAIT,
            default_cloudmaps: Arc::new(Vec::new()),
            submissions: None,
            fresh: None,
        }
    }

    /// This state, taking `locks` around its git work.
    pub fn with_locks(mut self, locks: Option<GitLocks>) -> Self {
        self.locks = locks;
        self
    }

    /// This state, with a request's `auth_project` naming a project on
    /// `cloud_server`.
    pub fn with_cloud_server(mut self, cloud_server: &str) -> Self {
        self.cloud_server = cloud_server.into();
        self
    }

    /// This state, with a read naming no project reading the worktrees
    /// `default_cloudmaps`, by id.
    pub fn with_default_cloudmaps(mut self, default_cloudmaps: Vec<i64>) -> Self {
        self.default_cloudmaps = Arc::new(default_cloudmaps);
        self
    }

    /// This state, with the default cloudmap `entry` names taking
    /// submissions, if it's among those served.
    pub fn with_submissions(mut self, entry: Option<&crate::clone::DefaultCloudmap>) -> Self {
        self.submissions = entry.and_then(|entry| {
            self.default_checkouts()
                .into_iter()
                .find(|c| {
                    origin_matches(&c.origin, &self.cloud_server, &entry.project)
                        && entry
                            .branch
                            .as_deref()
                            .is_none_or(|b| branch_matches(&c.branch, b))
                })
                .map(|c| c.handle.worktree_id())
        });
        self
    }

    /// The default cloudmaps' checkouts.
    fn default_checkouts(&self) -> Vec<ServedCheckout> {
        let checkouts = self.checkouts.read().expect("checkouts");
        checkouts
            .iter()
            .filter(|c| self.default_cloudmaps.contains(&c.handle.worktree_id()))
            .cloned()
            .collect()
    }

    /// This state, with a write waiting `wait` for its checkout's git lock.
    pub fn with_commit_wait(mut self, wait: Duration) -> Self {
        self.commit_wait = wait;
        self
    }

    /// Take the git lock on this state's checkout, waiting up to `wait`:
    /// `Ok(None)` without locks, `Err` if it's still held then. A lock that
    /// can't be read is logged, and not taken.
    pub async fn lock_git(&self, wait: Duration) -> Result<Option<GitLock>, String> {
        if self.locks.is_none() {
            return Ok(None);
        }
        let dir = self
            .inner
            .get_working_dir()
            .await
            .map_err(|e| e.to_string())?
            .repo_path;
        gitlock::hold(self.locks.as_ref(), &dir, wait).await
    }

    /// Flush every in-flight record to its file and commit the result,
    /// returning the new commit oid — or `None` when nothing was staged —
    /// and the drafts of its overlay branches, pushed with it.
    ///
    /// Driven by `commit: true` on `POST /cloudmap`; without it the handler
    /// leaves records staged, committed in the background unless the
    /// request said `commit: false`.
    pub async fn commit(&self, message: &str) -> Result<Option<String>, unfurl_git_sync::Error> {
        let committed =
            retry_if_head_moved(|| self.inner.commit_repository(message, Default::default()))
                .await?;
        if let (Some(fresh), Some(commit), Some(parent)) =
            (&self.fresh, committed.commit, committed.parent)
        {
            let (commit, parent) = (commit.to_string(), parent.to_string());
            fresh.record_commit(&self.inner, &parent, &commit).await;
        }
        let overlays = commit_overlays(&self.inner, message).await?;
        if let (true, None, Some(fresh)) = (overlays, committed.commit, &self.fresh) {
            // pushed in the background, as a commit of main is
            fresh.resume(&self.inner).await;
        }
        Ok(committed.commit.map(|c| c.to_string()))
    }

    /// The head a request based on `since` is made at, `head` having moved
    /// on from it, where every commit since is one this process made here,
    /// each on the one before: `head`, or the head after a commit in
    /// progress. `None` otherwise, and in dev mode.
    async fn moved_here(&self, since: &str, head: &str) -> Option<String> {
        let fresh = self.fresh.as_ref()?;
        if fresh.made_here(&self.inner, since, head).await {
            return Some(head.to_string());
        }
        // a commit holds the checkout until it's recorded
        let _held = self.hold_checkout(self.commit_wait).await.ok()?;
        let head = self.head_commit().await.ok()??;
        fresh
            .made_here(&self.inner, since, &head)
            .await
            .then_some(head)
    }

    /// Decide whether a request's `auth_project` and `branch` may be served
    /// from the one working tree this handler is configured with.
    ///
    /// The fast-path serves a single `cloudmap_repo` checked out on a single
    /// branch, so a request for a different project — or for a ref other than
    /// the one checked out — must not be answered from it, and a request
    /// naming no project has nothing to attribute the write to. Both
    /// mismatches route to python, which resolves any `(project, branch)` pair
    /// through its clone cache.
    ///
    /// A request naming **no** branch — or naming `HEAD`, which the cache keys
    /// in [`crate::routes`] read the same way — keeps being served from the
    /// working tree whatever it is checked out on. That deliberately differs
    /// from python's `branch or CLOUDMAP_BRANCH` default: reading an absent
    /// `branch` as `main` here would proxy every request whenever the
    /// configured `cloudmap_repo` sits on some other branch, which is the case
    /// the fast-path exists for.
    ///
    /// `dev_mode` (see [`crate::config::Config::dev_mode`]) skips every check:
    /// the server was started on one checkout and its clients aren't expected
    /// to name it. That's a deliberate switch rather than something inferred
    /// from the origin, because a local checkout can have a remote too.
    ///
    /// Both gates read the same `worktree` row, so this costs one query.
    ///
    /// Serving checkouts with none configured ([`Self::serving`]), a write
    /// goes to the one for its project and branch, its repository's default
    /// branch when it names none (`main` until one is recorded); one naming
    /// no project is `Missing`.
    pub async fn project_check(
        &self,
        project_id: Option<&str>,
        branch: Option<&str>,
        dev_mode: bool,
        access: &RequestAccess,
        latest_commit: Option<&str>,
    ) -> Result<ProjectCheck, unfurl_git_sync::Error> {
        if dev_mode {
            return Ok(ProjectCheck::Serve(self.clone()));
        }
        if !self.configured {
            return self
                .checkout_for(project_id, branch, access, latest_commit)
                .await;
        }
        let worktree = self.inner.get_worktree().await?;
        // Checked before the project so that a request naming a branch but no
        // project (which would otherwise be `Missing`, i.e. served) is routed
        // on the branch it asked for rather than answered from the wrong ref.
        // `HEAD` names the default branch, so it is served like an absent one.
        if let Some(b) = ref_of(named_branch(branch)) {
            if !branch_matches(&worktree.branch, b) {
                return Ok(ProjectCheck::OtherBranch);
            }
        }
        Ok(match project_id.filter(|p| !p.is_empty()) {
            Some(p) if origin_matches(&worktree.origin, &self.cloud_server, p) => {
                self.freshen(&self.inner, access, latest_commit).await;
                ProjectCheck::Serve(self.clone())
            }
            Some(_) => ProjectCheck::OtherProject,
            None => ProjectCheck::Missing,
        })
    }

    /// The checkout of `project_id` on `branch`, its default branch when it
    /// names none: one served, or one brought up with the request's
    /// `credentials`.
    async fn checkout_for(
        &self,
        project_id: Option<&str>,
        branch: Option<&str>,
        access: &RequestAccess,
        latest_commit: Option<&str>,
    ) -> Result<ProjectCheck, unfurl_git_sync::Error> {
        let Some(project) = project_id.map(str::trim).filter(|p| !p.is_empty()) else {
            return Ok(ProjectCheck::Missing);
        };
        let branch = ref_of(named_branch(branch));
        let found = match self.find(project, branch) {
            Found::Checkout(handle) => {
                self.freshen(&handle, access, latest_commit).await;
                return Ok(ProjectCheck::Serve(self.on(handle)));
            }
            found => found,
        };
        if let Some(handle) = self.bring_up(project, branch, access).await {
            return Ok(ProjectCheck::Serve(self.on(handle)));
        }
        Ok(match found {
            Found::OtherBranch => ProjectCheck::OtherBranch,
            _ => ProjectCheck::OtherProject,
        })
    }

    /// Where `project` on `branch` (each one's default branch without
    /// one) stands among the checkouts served.
    fn find(&self, project: &str, branch: Option<&str>) -> Found {
        let checkouts = self.checkouts.read().expect("checkouts");
        let mut found = Found::Nothing;
        for c in checkouts
            .iter()
            .filter(|c| origin_matches(&c.origin, &self.cloud_server, project))
        {
            if branch_matches(&c.branch, branch.unwrap_or(&c.default_branch)) {
                return Found::Checkout(c.handle.clone());
            }
            found = Found::OtherBranch;
        }
        found
    }

    /// A checkout of `project` on `branch` brought up for a request with
    /// `credentials`, and served from now on; `None` without a cloner or
    /// where it can't be. One request at a time brings each up.
    async fn bring_up(
        &self,
        project: &str,
        branch: Option<&str>,
        access: &RequestAccess,
    ) -> Option<Arc<SyncedRepo>> {
        // before anything is kept for it: a path out of the clone root is
        // never brought up
        if !relative(project) || branch.is_some_and(|b| !relative(b)) {
            return None;
        }
        let cloner = self.cloner.as_ref()?;
        let wanted = cloner.wanted(project, branch, access).await?;
        let branch = wanted.branch.clone();
        let gate = cloner.gate(project, &branch);
        let brought = {
            let _held = gate.lock().await;
            // another request may have brought it up meanwhile
            match self.find(project, Some(&branch)) {
                Found::Checkout(handle) => Some(handle),
                _ => self.bring_up_now(cloner, wanted, project, access).await,
            }
        };
        drop(gate);
        cloner.release_gate(project, &branch);
        brought
    }

    /// [`Self::bring_up`], holding its gate.
    async fn bring_up_now(
        &self,
        cloner: &Cloner,
        wanted: crate::clone::Wanted,
        project: &str,
        access: &RequestAccess,
    ) -> Option<Arc<SyncedRepo>> {
        let (opened, pulled) = cloner.bring_up(wanted, project, access).await?;
        // brought up again on demand, not at startup
        if let Err(e) = opened.inner.set_clone_on_start(false).await {
            tracing::warn!(project, error = %e, "can't mark a checkout brought up on demand");
        }
        let worktree = opened.inner.get_worktree().await.ok()?;
        let served = ServedCheckout {
            default_branch: worktree.default_branch().to_string(),
            origin: worktree.origin,
            branch: worktree.branch,
            handle: opened.inner.clone(),
        };
        self.checkouts.write().expect("checkouts").push(served);
        if let (Some(fresh), Some(outcome)) = (&self.fresh, pulled) {
            fresh.record(&opened.inner, outcome).await;
        }
        Some(opened.inner)
    }

    /// Whether `project` on `branch` is read here: served, on that branch
    /// or another, or brought up now for a request with `credentials`.
    async fn readable(&self, project: &str, branch: Option<&str>, access: &RequestAccess) -> bool {
        match self.find(project, branch) {
            Found::Checkout(_) => true,
            found => {
                self.bring_up(project, branch, access).await.is_some()
                    || matches!(found, Found::OtherBranch)
            }
        }
    }

    /// This state, serving the checkout `handle`.
    fn on(&self, handle: Arc<SyncedRepo>) -> Self {
        Self {
            inner: handle,
            configured: true,
            ..self.clone()
        }
    }

    /// The checkouts served with none configured, as `(origin, branch)`.
    pub fn served(&self) -> Vec<(String, String)> {
        let checkouts = self.checkouts.read().expect("checkouts");
        checkouts
            .iter()
            .map(|c| (c.origin.clone(), c.branch.clone()))
            .collect()
    }

    /// How many bring-ups are in progress, by the gates kept for them.
    pub fn gates_kept(&self) -> usize {
        self.cloner.as_ref().map_or(0, |cloner| cloner.gates_kept())
    }

    /// This state, bringing up with `cloner` a checkout a request names
    /// that isn't served.
    pub fn with_cloner(mut self, cloner: Cloner) -> Self {
        self.cloner = Some(Arc::new(cloner));
        self
    }

    /// This state, pulling the checkouts it serves with `fresh`.
    pub fn with_freshener(mut self, fresh: crate::fresh::Freshener) -> Self {
        self.fresh = Some(Arc::new(fresh));
        self
    }

    /// How many pulls have started.
    pub fn pulls_started(&self) -> usize {
        self.fresh.as_ref().map_or(0, |fresh| fresh.pulls_started())
    }

    /// Commit and push, in the background, each checkout served whose
    /// commit or push a process before this one hadn't made; the configured
    /// checkout, which isn't pushed, if it holds staged writes.
    pub async fn resume_pushes(&self) {
        let Some(fresh) = &self.fresh else {
            return;
        };
        let handles: Vec<Arc<SyncedRepo>> = {
            let checkouts = self.checkouts.read().expect("checkouts");
            checkouts.iter().map(|c| c.handle.clone()).collect()
        };
        for handle in handles {
            if handle.get_worktree().await.is_ok_and(|w| w.push_pending) {
                fresh.resume(&handle).await;
            }
        }
        if self.configured && self.inner.has_uncommitted().await.unwrap_or(false) {
            fresh.resume(&self.inner).await;
        }
    }

    /// Commit, in the background, the writes staged in this checkout.
    pub async fn commit_later(&self) {
        if let Some(fresh) = &self.fresh {
            fresh.commit_later(&self.inner).await;
        }
    }

    /// How many pushes have started.
    pub fn pushes_started(&self) -> usize {
        self.fresh
            .as_ref()
            .map_or(0, |fresh| fresh.pushes_started())
    }

    /// What became of pushing `commit`, a commit of the checkout this
    /// serves, as `/events` reports it.
    pub async fn push_outcome(&self, commit: &str) -> Option<String> {
        self.fresh.as_ref()?.push_outcome(&self.inner, commit).await
    }

    /// The lock of the checkout this serves that its pulls and pushes
    /// hold, waited for up to `wait`: a commit holds it, so neither runs
    /// git in the checkout meanwhile. `Ok(None)` where nothing pulls or
    /// pushes it.
    pub async fn hold_checkout(
        &self,
        wait: Duration,
    ) -> Result<Option<tokio::sync::OwnedMutexGuard<()>>, String> {
        let Some(lock) = (match &self.fresh {
            Some(fresh) => fresh.checkout_lock(&self.inner).await,
            None => None,
        }) else {
            return Ok(None);
        };
        tokio::time::timeout(wait, lock.lock_owned())
            .await
            .map(Some)
            .map_err(|_| format!("a pull or push of the checkout held it for {wait:?}"))
    }

    /// Before a write to the checkout this serves, for a request with
    /// `access`: its credentials kept to push with later.
    pub async fn keep_grant(&self, access: &RequestAccess) {
        if let Some(fresh) = &self.fresh {
            fresh.keep_grant(&self.inner, access).await;
        }
    }

    /// After a commit of the checkout this serves, for a request with
    /// `access`: pushed in the background.
    pub async fn committed(&self, commit: &str, access: &RequestAccess) {
        if let Some(fresh) = &self.fresh {
            fresh.committed(&self.inner, commit, access).await;
        }
    }

    /// `handle`, freshened before it serves a request with `access` and
    /// `latest_commit`.
    async fn freshen(
        &self,
        handle: &Arc<SyncedRepo>,
        access: &RequestAccess,
        latest_commit: Option<&str>,
    ) {
        if let Some(fresh) = &self.fresh {
            fresh.freshen(handle, access, latest_commit).await;
        }
    }

    /// The checkouts a read of `project` on `branch` is answered from,
    /// freshened: the configured one, the one served for them, or with
    /// no project the default cloudmaps.
    async fn freshen_read(
        &self,
        project: Option<&str>,
        branch: Option<&str>,
        access: &RequestAccess,
        latest_commit: Option<&str>,
    ) {
        if self.configured {
            // only for its own project: another's credentials and commits
            // aren't its
            let own = match project {
                Some(p) => self
                    .inner
                    .get_worktree()
                    .await
                    .is_ok_and(|w| origin_matches(&w.origin, &self.cloud_server, p)),
                None => true,
            };
            if own {
                self.freshen(&self.inner, access, latest_commit).await;
            }
            return;
        }
        let handles = match project {
            Some(p) => match self.find(p, branch) {
                Found::Checkout(handle) => vec![handle],
                _ => Vec::new(),
            },
            None => {
                let checkouts = self.checkouts.read().expect("checkouts");
                checkouts
                    .iter()
                    .filter(|c| self.default_cloudmaps.contains(&c.handle.worktree_id()))
                    .map(|c| c.handle.clone())
                    .collect()
            }
        };
        for handle in handles {
            // a commit names one project's
            let latest_commit = latest_commit.filter(|_| project.is_some());
            self.freshen(&handle, access, latest_commit).await;
        }
    }

    /// Which worktrees in the database a read request is answered from:
    /// `Read(None)` for the checked-out one, which a request naming neither
    /// `auth_project` nor `branch` reads.
    ///
    /// Otherwise the worktree whose origin is `auth_project` on
    /// `cloud_server` (or the checked-out worktree's origin, without
    /// `auth_project`), on `branch`, or without one its repository's default
    /// branch (`main` until one is recorded). `HEAD` names no
    /// branch, as in [`crate::routes`]'s cache keys. A known origin without
    /// that branch reads as having no records; an origin the database has no
    /// worktree for is proxied to python. `dev_mode` always reads the
    /// checked-out worktree, as [`Self::project_check`] does.
    ///
    /// A project's read naming no branch, with default cloudmaps served,
    /// is [`ReadTarget::Combined`] unless the project is a default
    /// cloudmap's (docs/overlay-branches.md §2.1).
    pub async fn resolve_read(
        &self,
        read: &ReadRequest<'_>,
        cloud_server: &str,
        access: &RequestAccess,
    ) -> Result<ReadTarget, unfurl_git_sync::Error> {
        let project = read.project.map(str::trim).filter(|p| !p.is_empty());
        let named = named_branch(read.branch);
        if read.dev_mode {
            return Ok(ReadTarget::Read(None));
        }
        if let (Some(p), None) = (project, named) {
            if !self.default_cloudmaps.is_empty() && !self.is_default_project(p) {
                return self.combined(p, read, cloud_server, access).await;
            }
        }
        let branch = ref_of(named);
        let latest_commit = read.latest_commit;
        self.freshen_read(project, branch, access, latest_commit)
            .await;
        let origin = match (project, self.configured) {
            // only the projects of the checkouts served, or brought up now
            (Some(p), false) if !self.readable(p, branch, access).await => {
                return Ok(ReadTarget::Proxy)
            }
            (Some(p), _) => format!(
                "{}/{}",
                cloud_server.trim_end_matches('/'),
                p.trim_matches('/')
            ),
            (None, true) if branch.is_none() => return Ok(ReadTarget::Read(None)),
            (None, true) => self.inner.get_worktree().await?.origin,
            // the default cloudmaps' worktrees, if any, on `branch` if it names one
            (None, false) if !self.default_cloudmaps.is_empty() => {
                return Ok(ReadTarget::Read(Some(WorktreeFilter {
                    origin: None,
                    branch: branch.map(str::to_string),
                    ids: Some(self.default_cloudmaps.to_vec()),
                })))
            }
            // no checkout is the default to read
            (None, false) => return Ok(ReadTarget::Proxy),
        };
        let of_origin = WorktreeFilter {
            origin: Some(origin),
            branch: None,
            ids: None,
        };
        let found = self.inner.worktrees(&of_origin).await?;
        let Some(any) = found.first() else {
            return Ok(ReadTarget::Proxy);
        };
        Ok(ReadTarget::Read(Some(WorktreeFilter {
            branch: Some(branch.unwrap_or(any.default_branch()).to_string()),
            ..of_origin
        })))
    }

    /// Whether `project` is a default cloudmap's.
    fn is_default_project(&self, project: &str) -> bool {
        self.default_checkouts()
            .iter()
            .any(|c| origin_matches(&c.origin, &self.cloud_server, project))
    }

    /// `project`'s read naming no branch: the default cloudmaps', its
    /// overlay, and with `cloudmap_path`, its main, brought up if it must
    /// be; [`ReadTarget::Proxy`] where it can't be.
    async fn combined(
        &self,
        project: &str,
        read: &ReadRequest<'_>,
        cloud_server: &str,
        access: &RequestAccess,
    ) -> Result<ReadTarget, unfurl_git_sync::Error> {
        self.freshen_read(None, None, access, None).await;
        let mut ids = self.default_cloudmaps.to_vec();
        let mut main = None;
        if read.cloudmap_path.is_some_and(|p| !p.trim().is_empty()) {
            self.freshen_read(Some(project), None, access, read.latest_commit)
                .await;
            if !self.readable(project, None, access).await {
                return Ok(ReadTarget::Proxy);
            }
            let Some(id) = self.main_of(project, cloud_server).await? else {
                return Ok(ReadTarget::Proxy);
            };
            ids.push(id);
            main = Some(id);
        }
        Ok(ReadTarget::Combined(Combined {
            ids,
            overlay: self.overlay_of(project).await?,
            project: main,
        }))
    }

    /// The worktree of `project`'s default branch, if the database has it.
    async fn main_of(
        &self,
        project: &str,
        cloud_server: &str,
    ) -> Result<Option<i64>, unfurl_git_sync::Error> {
        let of_origin = WorktreeFilter {
            origin: Some(format!(
                "{}/{}",
                cloud_server.trim_end_matches('/'),
                project.trim_matches('/')
            )),
            ..Default::default()
        };
        let found = self.inner.worktrees(&of_origin).await?;
        let Some(any) = found.first() else {
            return Ok(None);
        };
        let main = WorktreeFilter {
            branch: Some(any.default_branch().to_string()),
            ..of_origin
        };
        Ok(self.inner.worktrees(&main).await?.first().map(|w| w.id))
    }

    /// `project`'s overlay branch, if the submissions cloudmap has one.
    async fn overlay_of(&self, project: &str) -> Result<Option<Overlay>, unfurl_git_sync::Error> {
        let Some(base) = self.submissions else {
            return Ok(None);
        };
        let Some(origin) = self
            .default_checkouts()
            .into_iter()
            .find(|c| c.handle.worktree_id() == base)
            .map(|c| c.origin)
        else {
            return Ok(None);
        };
        let branch = overlay_branch(project);
        let of_branch = WorktreeFilter {
            origin: Some(origin),
            branch: Some(branch.clone()),
            ids: None,
        };
        let prefix = format!("{branch}/");
        let found = self.inner.worktrees(&of_branch).await?;
        // one without its prefix, such as a creation that stopped half
        // way leaves, is none
        let owning = found
            .into_iter()
            .find(|w| w.owned_prefix.as_deref() == Some(prefix.as_str()));
        Ok(owning.map(|w| Overlay {
            base,
            upper: w.id,
            branch,
        }))
    }

    /// The submissions cloudmap's checkout, where `project`'s `submit=true`
    /// write is a submission: where its reads naming no branch combine
    /// (docs/overlay-branches.md §3.1). `Ok(None)` where they don't, and the
    /// write is an ordinary one; `Err` where they do but the submissions
    /// cloudmap isn't served.
    pub fn submission_target(
        &self,
        project: Option<&str>,
        dev_mode: bool,
    ) -> Result<Option<CloudMapState>, String> {
        let project = project.map(str::trim).filter(|p| !p.is_empty());
        let Some(project) = project.filter(|_| !dev_mode) else {
            return Ok(None);
        };
        if self.default_cloudmaps.is_empty() || self.is_default_project(project) {
            return Ok(None);
        }
        let handle = self
            .submissions
            .and_then(|id| self.default_handle(id))
            .ok_or("the default cloudmaps here take no submissions: the first isn't served")?;
        Ok(Some(self.on(handle)))
    }

    /// The handle of the default cloudmap checkout `worktree_id`.
    fn default_handle(&self, worktree_id: i64) -> Option<Arc<SyncedRepo>> {
        self.default_checkouts()
            .into_iter()
            .find(|c| c.handle.worktree_id() == worktree_id)
            .map(|c| c.handle)
    }

    /// The repository's HEAD commit as the recorded in the database.
    ///
    /// Read from the `worktree` row rather than from git. It can be stale if
    /// something outside this process commits, which the next scan corrects.
    pub async fn head_commit(&self) -> Result<Option<String>, unfurl_git_sync::Error> {
        Ok(self
            .inner
            .get_worktree()
            .await?
            .commit_id
            .map(|c| c.to_string()))
    }
}

/// Axum handler for `GET /cloudmap`.
///
/// Local fast-path when [`AppState::cloudmap`] is set; otherwise
/// proxies to the Python backend.
pub async fn handle_cloudmap(
    State(state): State<AppState>,
    ValidatedRepeatedQuery(params): ValidatedRepeatedQuery<unfurl_types::GetCloudmapRequestQuery>,
    req: Request<axum::body::Body>,
) -> Response {
    let Some(cm) = state.cloudmap.clone() else {
        return proxy::forward(
            &state.client,
            &state.config.backend_url(),
            req,
            state.config.max_body_bytes,
        )
        .await;
    };
    let reading = match serve_or_proxy(
        &state,
        &cm,
        params.auth_project.as_deref(),
        params.branch.as_deref(),
        params.cloudmap_path.as_deref(),
        req,
    )
    .await
    {
        Ok(reading) => reading,
        Err(answered) => return answered,
    };

    let body = match reading {
        Reading::Plain(worktrees) => with_head(&cm, worktrees, &params).await,
        Reading::Combined(combined) => combined_read(&cm, &combined, &params).await,
    };
    match body {
        Ok(body) => Json(body).into_response(),
        Err(err) => local_error_response(err),
    }
}

/// What a cloudmap read handler reads, once it isn't proxied.
enum Reading {
    /// These worktrees: `None` is the checked-out one.
    Plain(Option<WorktreeFilter>),
    Combined(Combined),
}

/// The routing gate shared by the cloudmap read handlers: the worktrees to
/// read (see [`CloudMapState::resolve_read`]), or `Err` with the
/// already-built response when the request is proxied to python or the
/// lookup failed.
// axum's `Response` is ~128 bytes, so `Result<_, Response>` trips
// `result_large_err`. Boxing it would obscure the signature without
// changing wire behaviour — the same call `routes.rs` makes at module
// scope for its handlers.
#[allow(clippy::result_large_err)]
async fn serve_or_proxy(
    state: &AppState,
    cm: &CloudMapState,
    auth_project: Option<&str>,
    branch: Option<&str>,
    cloudmap_path: Option<&str>,
    req: Request<axum::body::Body>,
) -> Result<Reading, Response> {
    let latest_commit = request_field(req.uri().query(), None, "latest_commit");
    let read = ReadRequest {
        project: auth_project,
        branch,
        cloudmap_path,
        latest_commit: latest_commit.as_deref(),
        dev_mode: state.config.dev_mode(),
    };
    match cm
        .resolve_read(
            &read,
            &state.config.cloud_server,
            &request_access(req.headers(), req.uri().query(), None),
        )
        .await
    {
        Ok(ReadTarget::Read(worktrees)) => Ok(Reading::Plain(worktrees)),
        Ok(ReadTarget::Combined(combined)) => Ok(Reading::Combined(combined)),
        Ok(ReadTarget::Proxy) => {
            tracing::debug!(
                "no cloudmap worktree for auth_project {:?}; proxying",
                auth_project
            );
            Err(proxy::forward(
                &state.client,
                &state.config.backend_url(),
                req,
                state.config.max_body_bytes,
            )
            .await)
        }
        Err(e) => {
            tracing::error!("cloudmap worktree lookup failed: {}", e);
            Err((
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({"code": "INTERNAL_ERROR", "message": format!("worktree: {e}")})),
            )
                .into_response())
        }
    }
}

/// Axum handler for `GET /cloudmap/facets`.
///
/// Local fast-path when [`AppState::cloudmap`] is set; otherwise
/// proxies to the Python backend. Extracted through
/// [`ValidatedRepeatedQuery`] because `facet=` repeats.
pub async fn handle_cloudmap_facets(
    State(state): State<AppState>,
    ValidatedRepeatedQuery(params): ValidatedRepeatedQuery<
        unfurl_types::GetCloudmapFacetsRequestQuery,
    >,
    req: Request<axum::body::Body>,
) -> Response {
    let Some(cm) = state.cloudmap.clone() else {
        return proxy::forward(
            &state.client,
            &state.config.backend_url(),
            req,
            state.config.max_body_bytes,
        )
        .await;
    };
    let reading = match serve_or_proxy(
        &state,
        &cm,
        params.auth_project.as_deref(),
        params.branch.as_deref(),
        params.cloudmap_path.as_deref(),
        req,
    )
    .await
    {
        Ok(reading) => reading,
        Err(answered) => return answered,
    };

    let body = match reading {
        Reading::Plain(worktrees) => {
            build_facets_response(&Plan::plain(&cm, worktrees), &params).await
        }
        Reading::Combined(combined) => combined_facets(&cm, &combined, &params).await,
    };
    match body {
        Ok(body) => Json(body).into_response(),
        Err(err) => local_error_response(err),
    }
}

/// Map a [`LocalError`] to the HTTP response both cloudmap handlers
/// answer with — one mapping so the two endpoints can't drift.
fn local_error_response(err: LocalError) -> Response {
    match err {
        LocalError::NotFound(msg) => (
            StatusCode::NOT_FOUND,
            Json(json!({"code": "NOT_FOUND", "message": msg})),
        )
            .into_response(),
        LocalError::BadRequest(msg) => (
            StatusCode::BAD_REQUEST,
            Json(json!({"code": "BAD_REQUEST", "message": msg})),
        )
            .into_response(),
        LocalError::Unprocessable(msg) => (
            StatusCode::UNPROCESSABLE_ENTITY,
            Json(json!({"code": "VALIDATION_ERROR", "message": msg})),
        )
            .into_response(),
        LocalError::Reset(msg) => (
            StatusCode::CONFLICT,
            Json(json!({"code": "RESET", "message": msg})),
        )
            .into_response(),
        LocalError::Stale(msg) => (
            StatusCode::CONFLICT,
            Json(json!({"code": "STALE", "message": msg})),
        )
            .into_response(),
        LocalError::Internal(msg) => {
            tracing::error!("cloudmap handler error: {}", msg);
            (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({"code": "INTERNAL_ERROR", "message": msg})),
            )
                .into_response()
        }
    }
}

enum LocalError {
    NotFound(String),
    /// A malformed request parameter — 400, the same status the python
    /// handler answers for an unparseable `query`.
    BadRequest(String),
    /// A parameter that violates its declared schema constraint — 422,
    /// matching what APIFlask returns on the python side. The generated
    /// query struct carries no range validators, so bounds like
    /// `limit >= 1` are checked here instead.
    Unprocessable(String),
    /// A `since_version` from before the view was rebuilt — 409 `RESET`:
    /// the client drops what it holds and reads again from scratch.
    Reset(String),
    /// An overlay main changed under, which a project's read takes
    /// without it; 409 `STALE` where nothing does.
    Stale(String),
    Internal(String),
}

/// A git-sync read error: [`unfurl_git_sync::Error::Reset`], a cursor across
/// families and a text that can't be searched for are the client's to
/// handle, anything else is ours.
fn read_error(what: &str, e: unfurl_git_sync::Error) -> LocalError {
    match e {
        unfurl_git_sync::Error::Reset { .. } => LocalError::Reset(e.to_string()),
        unfurl_git_sync::Error::Stale { .. } => LocalError::Stale(e.to_string()),
        unfurl_git_sync::Error::CursorAcrossFamilies { .. }
        | unfurl_git_sync::Error::InvalidSearch { .. } => LocalError::BadRequest(e.to_string()),
        e => LocalError::Internal(format!("{what}: {e}")),
    }
}

/// Outcome of [`CloudMapState::resolve_read`].
#[derive(Debug, PartialEq, Eq)]
pub enum ReadTarget {
    /// Read these worktrees: `None` is the checked-out one.
    Read(Option<WorktreeFilter>),
    /// A project's read naming no branch (docs/overlay-branches.md §2.1).
    Combined(Combined),
    /// The database has no worktree for the origin; python resolves it.
    Proxy,
}

/// What a read request names, for [`CloudMapState::resolve_read`].
#[derive(Debug, Clone, Copy, Default)]
pub struct ReadRequest<'a> {
    /// Its `auth_project`.
    pub project: Option<&'a str>,
    pub branch: Option<&'a str>,
    pub cloudmap_path: Option<&'a str>,
    pub latest_commit: Option<&'a str>,
    /// Whether the server reads its checked-out worktree whatever's named.
    pub dev_mode: bool,
}

/// A project's read naming no branch: the default cloudmaps', whole, its
/// overlay, if it has one, and with `cloudmap_path`, its main.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Combined {
    /// The worktrees read whole, by id: the default cloudmaps', and with
    /// `cloudmap_path`, the project's main.
    pub ids: Vec<i64>,
    pub overlay: Option<Overlay>,
    /// The project's main, the only worktree `cloudmap_path` filters.
    pub project: Option<i64>,
}

/// A project's overlay branch, read over the submissions cloudmap's main.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Overlay {
    /// The submissions cloudmap's main.
    pub base: i64,
    /// The overlay branch's worktree.
    pub upper: i64,
    pub branch: String,
}

/// The overlay branch of `project`: a branch of the submissions cloudmap.
pub fn overlay_branch(project: &str) -> String {
    format!("submitted_by/{}", project.trim_matches('/'))
}

/// Outcome of [`CloudMapState::project_check`].
pub enum ProjectCheck {
    /// The request may be served from this checkout.
    Serve(CloudMapState),
    /// The request named a different project — python routes per project, so
    /// it should be proxied there.
    OtherProject,
    /// The request named a branch other than the one the configured working
    /// tree is checked out on — python resolves any branch through its clone
    /// cache, so it should be proxied there.
    OtherBranch,
    /// The request named no project and the configured repository has a
    /// remote, so there is nothing to attribute the request to.
    Missing,
}

/// Build the `[primary, followed]` pair returned by `GET /cloudmap`.
///
/// Each element is a CloudMap-shaped object — declared as
/// [`unfurl_types::CloudMapDocumentPair`] in the OpenAPI spec. We don't
/// strict-deserialize through [`unfurl_types::CloudMapDocument`] on emit
/// because the typed struct has required fields (`apiVersion`,
/// `kind`) that get filled with defaults; Python's `get_cloudmap`
/// returns a bare `{}` for an empty `followed` and we keep wire
/// parity. So we emit each element as a [`Value::Object`] containing
/// only the section maps that actually have records.
///
/// The response is an object: the document under `result`, plus
/// `followed` and `next_page_token` only when the request asked for what
/// they carry.
/// The record selection shared by `GET /cloudmap` and `GET
/// /cloudmap/facets`, resolved once from the request's query
/// parameters: `cloudmap_path` scoping, `kind` mapped to its record
/// path (404 on an unknown one), `type` matching its subtypes too, and
/// `filter` parsed into a [`JsonQuery`]. One resolver for
/// both endpoints, so a change to the selection parameters — say, a
/// repeatable `filter` — lands in both at once.
struct Selection {
    /// See [`RecordQuery::worktrees`].
    worktrees: Option<WorktreeFilter>,
    file_path: Option<String>,
    path: Option<&'static str>,
    /// Every `type`: a record declaring any one of them, or a subtype of
    /// one, is selected.
    type_names: Vec<String>,
    json_filters: Vec<JsonQuery>,
    /// Every non-blank `any`, its terms parsed; see [`RecordQuery::json_any`].
    json_any: Vec<Vec<JsonQuery>>,
    /// See [`RecordQuery::text`].
    text: Option<String>,
}

/// The selection parameters `GET /cloudmap` and `GET /cloudmap/facets`
/// share, as the request spelled them.
struct SelectionParams<'a> {
    kind: Option<&'a str>,
    types: &'a [String],
    filters: &'a [String],
    any: &'a [String],
    exists: &'a [String],
    text: Option<&'a str>,
    cloudmap_path: Option<&'a str>,
}

impl<'a> From<&'a unfurl_types::GetCloudmapRequestQuery> for SelectionParams<'a> {
    fn from(params: &'a unfurl_types::GetCloudmapRequestQuery) -> Self {
        Self {
            kind: params.kind.as_deref(),
            types: params.r#type.as_deref().unwrap_or_default(),
            filters: params.filter.as_deref().unwrap_or_default(),
            any: params.any.as_deref().unwrap_or_default(),
            exists: params.exists.as_deref().unwrap_or_default(),
            text: params.text.as_deref(),
            cloudmap_path: params.cloudmap_path.as_deref(),
        }
    }
}

impl<'a> From<&'a unfurl_types::GetCloudmapFacetsRequestQuery> for SelectionParams<'a> {
    fn from(params: &'a unfurl_types::GetCloudmapFacetsRequestQuery) -> Self {
        Self {
            kind: params.kind.as_deref(),
            types: params.r#type.as_deref().unwrap_or_default(),
            filters: params.filter.as_deref().unwrap_or_default(),
            any: params.any.as_deref().unwrap_or_default(),
            exists: params.exists.as_deref().unwrap_or_default(),
            text: params.text.as_deref(),
            cloudmap_path: params.cloudmap_path.as_deref(),
        }
    }
}

impl Selection {
    fn resolve(
        worktrees: Option<WorktreeFilter>,
        params: SelectionParams<'_>,
    ) -> Result<Self, LocalError> {
        let SelectionParams {
            kind,
            types,
            filters,
            any,
            exists,
            text,
            cloudmap_path,
        } = params;
        // Scope the read to one cloudmap file when the request names one;
        // `None` matches records from every file in the worktree, which is
        // what a request without `cloudmap_path` has always done.
        let file_path = cloudmap_path.map(str::trim).filter(|p| !p.is_empty());

        // Resolve `kind` to its JSON-pointer path up-front so an unknown
        // kind 404s before we issue any DB query.
        let path: Option<&'static str> = match kind {
            Some(k) => Some(
                path_for_kind(k)
                    .ok_or_else(|| LocalError::NotFound(format!("section {k:?} not found")))?,
            ),
            None => None,
        };

        // `filter` narrows on record contents: `<json pointer>=<value>`,
        // pushed into the SQL WHERE clause so the database does the
        // filtering. Repeatable — every occurrence must match (the
        // clauses AND together); blank occurrences are dropped.
        let mut json_filters: Vec<JsonQuery> = filters
            .iter()
            .filter(|f| !f.trim().is_empty())
            .map(|f| parse_json_filter(f))
            .collect::<Result<_, _>>()?;
        // `exists` is a path that has to exist in the record, read whole:
        // unlike a `filter`, its keys may contain "="
        for path in exists.iter().filter(|p| !p.trim().is_empty()) {
            let tokens = query_segments(path, false).map_err(LocalError::BadRequest)?;
            let query = JsonQuery::exists(tokens)
                .map_err(|e| LocalError::BadRequest(format!("exists {path:?}: {e}")))?;
            json_filters.push(query);
        }
        // each `any` ORs its terms; the groups AND with the rest
        let mut json_any = Vec::new();
        for expr in any {
            let terms = parse_any(expr)?;
            if !terms.is_empty() {
                json_any.push(terms);
            }
        }

        Ok(Self {
            worktrees,
            file_path: file_path.map(str::to_string),
            path,
            type_names: types.iter().filter(|t| !t.is_empty()).cloned().collect(),
            json_filters,
            json_any,
            text: text.filter(|t| !t.is_empty()).map(str::to_string),
        })
    }

    /// The base [`RecordQuery`] for this selection; callers add their
    /// own key / paging / versioning fields.
    fn into_query(self) -> RecordQuery {
        let mut query = RecordQuery::default()
            .subtypes(true)
            .json_queries(self.json_filters)
            .json_any(self.json_any);
        query.worktrees = self.worktrees;
        query.file_path = self.file_path;
        match self.path {
            Some(path) => query.path = Some(path.to_string()),
            // every section `kind` can name, which leaves out a singleton
            // such as `/metadata`
            None => query.paths = Some(KIND_TO_PATH.iter().map(|(_, p)| p.to_string()).collect()),
        }
        query.type_names = (!self.type_names.is_empty()).then_some(self.type_names);
        query.text = self.text;
        query
    }
}

/// The working tree's side of every contested record the selection
/// reaches, grouped by the commit carrying it.
///
/// Grouped rather than folded into `result` for two reasons: the two
/// versions of a record share a key and would collide in a
/// CloudMap-shaped object, and a record can be contested from more than
/// one commit once several files are in play.
///
/// Only records still contested. Once
/// [`unfurl_git_sync::SyncedRepo::resolve_conflict`] has settled one,
/// the decision is made and the next write applies it, so it drops out
/// of the report.
///
/// `only` narrows the report to specific `(path, key)` pairs -- what a
/// write touched -- leaving `None` to mean the whole selection.
///
/// Not paged. A `limit` request pages `result`, but conflicts are
/// exceptional and few, and a client asking about them wants the set,
/// not a window onto it.
async fn conflict_groups(
    synced: &SyncedRepo,
    query: &RecordQuery,
    select: Option<&[SelectPath]>,
    only: Option<&std::collections::HashSet<(String, String)>>,
) -> Result<Vec<Value>, LocalError> {
    let contested = synced
        .find_records(&{
            // A conflict row is a tombstone when the file dropped the
            // record, which is half of what there is to report.
            let mut all = query
                .clone()
                .include_conflicts(true)
                .include_deleted(true)
                .whole_groups(false);
            all.after = None;
            all.limit = None;
            all
        })
        .await
        .map_err(|e| read_error("find_records", e))?;

    let mut by_commit: std::collections::BTreeMap<Option<String>, Vec<Record>> =
        std::collections::BTreeMap::new();
    for record in contested {
        // The query returns both sides; only the file's is new here,
        // and only while it is still contested. A resolved one is a
        // decision already made -- the next write applies it -- so
        // reporting it would be asking the client to decide twice.
        if only.is_some_and(|keys| !keys.contains(&(record.path.clone(), record.key.clone()))) {
            continue;
        }
        if record.conflict == Some(ConflictState::Conflict) {
            by_commit
                .entry(record.commit_id.map(|c| c.to_string()))
                .or_default()
                .push(record);
        }
    }
    Ok(by_commit
        .into_iter()
        .map(|(commit, records)| {
            let mut entry = Map::new();
            entry.insert("kind".to_string(), Value::from("conflict"));
            entry.insert(
                "commit".to_string(),
                commit.map_or(Value::Null, Value::String),
            );
            entry.insert("records".to_string(), records_to_document(records, select));
            Value::Object(entry)
        })
        .collect())
}

/// Add the conflicts to a response body's `conflicts` when the request
/// asked for them: an empty array where there are none and no copies.
async fn attach_conflicts(
    synced: &SyncedRepo,
    query: &RecordQuery,
    select: Option<&[SelectPath]>,
    wanted: bool,
    mut body: Value,
) -> Result<Value, LocalError> {
    if wanted {
        let groups = conflict_groups(synced, query, select, None).await?;
        add_groups(&mut body, groups, true);
    }
    Ok(body)
}

/// Append `groups` to `body`'s `conflicts`, made where missing: always
/// when `wanted`, so a request asking for conflicts sees an empty list.
fn add_groups(body: &mut Value, groups: Vec<Value>, wanted: bool) {
    let Some(object) = body.as_object_mut() else {
        return;
    };
    if groups.is_empty() && !wanted {
        return;
    }
    if let Value::Array(all) = object
        .entry("conflicts")
        .or_insert_with(|| Value::Array(Vec::new()))
    {
        all.extend(groups);
    }
}

/// `records`, sorted by `(path, key)`, as the record `result` shows for
/// each key, and the copies of each key held live more than once. The
/// same row seen in several worktrees is one record. A tombstone, in an
/// incremental read, is a deletion: shown where nothing live is, and not
/// a copy.
fn partition_copies(mut records: Vec<Record>, rank: &[i64]) -> (Vec<Record>, Vec<Record>) {
    let mut seen = std::collections::HashSet::new();
    records.retain(|r| seen.insert((r.id, r.version, r.file_path.clone())));
    let mut kept: Vec<Record> = Vec::new();
    let mut copies: Vec<Record> = Vec::new();
    for run in records.chunk_by(|a, b| a.path == b.path && a.key == b.key) {
        let live: Vec<&Record> = run.iter().filter(|r| !r.deleted).collect();
        // the first live copy of the best-ranked worktree
        let shown = live
            .iter()
            .min_by_key(|r| {
                rank.iter()
                    .position(|w| *w == r.worktree_id)
                    .unwrap_or(rank.len())
            })
            .copied();
        kept.extend(shown.or(run.first()).cloned());
        if live.len() > 1 {
            copies.extend(live.into_iter().cloned());
        }
    }
    (kept, copies)
}

/// `records` in a read's order: by `(path, key)`, then file and worktree.
fn sorted(mut records: Vec<Record>) -> Vec<Record> {
    records.sort_by(|a, b| {
        (&a.path, &a.key, &a.file_path, a.worktree_id).cmp(&(
            &b.path,
            &b.key,
            &b.file_path,
            b.worktree_id,
        ))
    });
    records
}

/// [`partition_copies`], with the copies grouped by the worktree and file
/// they're in.
/// `followed` under `body`'s `followed`, with `followed_truncated` when the
/// walk's limit cut it short, and its copies added to `copies`.
async fn insert_followed(
    synced: &SyncedRepo,
    body: &mut Map<String, Value>,
    followed: Followed,
    select: Option<&[SelectPath]>,
    rank: &[i64],
    copies: &mut Vec<Value>,
) -> Result<(), LocalError> {
    let (records, more) = split_copies(synced, sorted(followed.records), select, rank).await?;
    copies.extend(more);
    body.insert("followed".to_string(), records_to_document(records, select));
    if followed.truncated {
        body.insert("followed_truncated".to_string(), Value::Bool(true));
    }
    Ok(())
}

/// The most paths a `rels` parameter may name.
const MAX_REL_PATHS: usize = 8;
/// The most hops a `rels` path may take.
const MAX_REL_HOPS: usize = 4;

/// The paths a `rels` parameter names, comma-separated like `select`, each
/// a `/`-separated relationship per hop; `None` for none, which walks them
/// all.
fn parse_rels(rels: Option<&str>) -> Result<Option<Vec<Vec<String>>>, LocalError> {
    let mut paths: Vec<Vec<String>> = Vec::new();
    for path in rels.unwrap_or_default().split(',').map(str::trim) {
        if path.is_empty() {
            continue;
        }
        let hops: Vec<String> = path.split('/').map(|hop| hop.trim().to_string()).collect();
        if let Some(unknown) = hops.iter().find(|hop| !EDGE_LABELS.contains(&hop.as_str())) {
            return Err(LocalError::BadRequest(format!(
                "rels: no relationship {unknown:?}; one of {}",
                EDGE_LABELS.join(", ")
            )));
        }
        if hops.len() > MAX_REL_HOPS {
            return Err(LocalError::BadRequest(format!(
                "rels: {path:?} takes more than {MAX_REL_HOPS} hops"
            )));
        }
        if !paths.contains(&hops) {
            paths.push(hops);
        }
    }
    if paths.len() > MAX_REL_PATHS {
        return Err(LocalError::BadRequest(format!(
            "rels: more than {MAX_REL_PATHS} paths"
        )));
    }
    Ok((!paths.is_empty()).then_some(paths))
}

async fn split_copies(
    synced: &SyncedRepo,
    records: Vec<Record>,
    select: Option<&[SelectPath]>,
    rank: &[i64],
) -> Result<(Vec<Record>, Vec<Value>), LocalError> {
    let (mut kept, copies) = partition_copies(records, rank);
    if copies.is_empty() {
        return Ok((kept, Vec::new()));
    }
    let ids: Vec<i64> = copies.iter().map(|r| r.worktree_id).collect();
    let filter = WorktreeFilter {
        ids: Some(ids),
        ..Default::default()
    };
    let worktrees: HashMap<i64, (String, String)> = synced
        .worktrees(&filter)
        .await
        .map_err(|e| read_error("worktrees", e))?
        .into_iter()
        .map(|w| (w.id, (w.origin, w.branch)))
        .collect();
    let source = |worktree: i64| worktrees.get(&worktree).cloned().unwrap_or_default();
    // whose copy `result` shows, for a client editing it
    let copied: std::collections::HashSet<(String, String)> = copies
        .iter()
        .map(|r| (r.path.clone(), r.key.clone()))
        .collect();
    for r in kept
        .iter_mut()
        .filter(|r| copied.contains(&(r.path.clone(), r.key.clone())))
    {
        if let Value::Object(map) = &mut r.json {
            let (origin, branch) = source(r.worktree_id);
            map.insert(SOURCE_KEYS[0].into(), origin.into());
            map.insert(SOURCE_KEYS[1].into(), branch.into());
            map.insert(SOURCE_KEYS[2].into(), r.file_path.clone().into());
        }
    }
    let mut by_source: BTreeMap<(i64, String), Vec<Record>> = BTreeMap::new();
    for r in copies {
        by_source
            .entry((r.worktree_id, r.file_path.clone()))
            .or_default()
            .push(r);
    }
    let groups = by_source
        .into_iter()
        .map(|((worktree, file), rows)| {
            let (origin, branch) = source(worktree);
            json!({
                "kind": "copies",
                "origin": origin,
                "branch": branch,
                "file": file,
                "records": records_to_document(rows, select),
            })
        })
        .collect();
    Ok((kept, groups))
}

/// [`build_response`] with the read worktree's head commit as `commit`
/// and its watermark as `version`.
///
/// Both are read first, so a write landing during the read makes them
/// older than what the records show, never newer: a write sending the
/// commit back as `latest_commit` then conflicts rather than passes, and
/// the next `since_version` read returns that write again rather than
/// missing it.
async fn with_head(
    cm: &CloudMapState,
    worktrees: Option<WorktreeFilter>,
    params: &unfurl_types::GetCloudmapRequestQuery,
) -> Result<Value, LocalError> {
    if worktrees.as_ref().is_some_and(|w| w.ids.is_some()) {
        return across_worktrees(cm, worktrees, params).await;
    }
    let head = match &worktrees {
        None => cm.head_commit().await,
        Some(filter) => cm.inner.worktrees(filter).await.map(|found| {
            let found = found.into_iter().next();
            found.and_then(|w| w.commit_id.map(|c| c.to_string()))
        }),
    }
    .map_err(|e| LocalError::Internal(format!("head_commit: {e}")))?;
    let version = cm
        .inner
        .watermark(worktrees.as_ref())
        .await
        .map_err(|e| read_error("watermark", e))?;
    let mut body = build_response(&Plan::plain(cm, worktrees), params).await?;
    if let Some(object) = body.as_object_mut() {
        object.insert(
            "commit".to_string(),
            head.map_or(Value::Null, Value::String),
        );
        object.insert("version".to_string(), Value::from(version));
    }
    Ok(body)
}

/// A read of several worktrees, the default cloudmaps': as [`with_head`], but with
/// no `commit` or `version`, which each name one worktree's. A
/// `since_version` is answered as one from before a rebuild, so the
/// client reads again from scratch.
async fn across_worktrees(
    cm: &CloudMapState,
    worktrees: Option<WorktreeFilter>,
    params: &unfurl_types::GetCloudmapRequestQuery,
) -> Result<Value, LocalError> {
    if params.since_version.is_some() {
        return Err(LocalError::Reset(
            "a read naming no project spans several worktrees, with no version to resume from"
                .into(),
        ));
    }
    build_response(&Plan::plain(cm, worktrees), params).await
}

/// [`Combined`]'s read: as [`across_worktrees`]'s, over the project's
/// overlay, or while that's stale, without it, marked so (D8).
async fn combined_read(
    cm: &CloudMapState,
    combined: &Combined,
    params: &unfurl_types::GetCloudmapRequestQuery,
) -> Result<Value, LocalError> {
    if params.since_version.is_some() {
        return Err(LocalError::Reset(
            "a project's read naming no branch spans several worktrees, with no version \
             to resume from"
                .into(),
        ));
    }
    match build_response(&Plan::combined(cm, combined, true)?, params).await {
        Err(LocalError::Stale(_)) => {
            let mut body = build_response(&Plan::combined(cm, combined, false)?, params).await?;
            mark_stale(&mut body, combined);
            Ok(body)
        }
        read => read,
    }
}

/// [`combined_read`] for `GET /cloudmap/facets`.
async fn combined_facets(
    cm: &CloudMapState,
    combined: &Combined,
    params: &unfurl_types::GetCloudmapFacetsRequestQuery,
) -> Result<Value, LocalError> {
    match build_facets_response(&Plan::combined(cm, combined, true)?, params).await {
        Err(LocalError::Stale(_)) => {
            let plan = Plan::combined(cm, combined, false)?;
            let mut body = build_facets_response(&plan, params).await?;
            mark_stale(&mut body, combined);
            Ok(body)
        }
        read => read,
    }
}

/// `body` with `combined`'s overlay marked stale: read without it.
fn mark_stale(body: &mut Value, combined: &Combined) {
    if let (Some(object), Some(overlay)) = (body.as_object_mut(), &combined.overlay) {
        object.insert(
            "overlay".to_string(),
            json!({"branch": overlay.branch, "stale": true}),
        );
    }
}

/// Where a read's records come from: a handle reading across the
/// worktrees its query names, through a project's overlay where it has
/// one (docs/overlay-branches.md §2).
struct Plan<'a> {
    synced: &'a SyncedRepo,
    /// The overlay over the submissions cloudmap's main.
    layers: Option<Layers>,
    worktrees: Option<WorktreeFilter>,
    /// The worktree `cloudmap_path` filters alone, where not every one.
    file_worktree: Option<i64>,
    /// The worktrees whose copy of a record `result` shows first, in order.
    rank: Vec<i64>,
}

impl<'a> Plan<'a> {
    fn plain(cm: &'a CloudMapState, worktrees: Option<WorktreeFilter>) -> Self {
        Plan {
            synced: cm.inner.as_ref(),
            layers: None,
            worktrees,
            file_worktree: None,
            rank: Vec::new(),
        }
    }

    /// `combined`'s read, over its overlay where `layered` and it has one.
    fn combined(
        cm: &'a CloudMapState,
        combined: &Combined,
        layered: bool,
    ) -> Result<Self, LocalError> {
        let overlay = combined.overlay.as_ref().filter(|_| layered);
        let layers = match overlay {
            Some(o) => {
                let base = cm.default_handle(o.base).ok_or_else(|| {
                    LocalError::Internal(format!(
                        "no checkout of the submissions cloudmap's worktree {}",
                        o.base
                    ))
                })?;
                Some(base.layers(&[o.upper]))
            }
            None => None,
        };
        Ok(Plan {
            synced: cm.inner.as_ref(),
            layers,
            worktrees: Some(WorktreeFilter {
                ids: Some(combined.ids.clone()),
                ..Default::default()
            }),
            file_worktree: combined.project,
            rank: combined
                .project
                .into_iter()
                .chain(overlay.map(|o| o.upper))
                .collect(),
        })
    }

    async fn find(&self, q: &RecordQuery) -> unfurl_git_sync::Result<Vec<Record>> {
        match &self.layers {
            Some(layers) => layers.find_records(q).await,
            None => self.synced.find_records(q).await,
        }
    }

    /// `q`'s records and their neighbours as `follow` bounds the walk,
    /// which a read over an overlay follows without it (D9).
    async fn find_follow(
        &self,
        q: &RecordQuery,
        follow: &FollowSpec,
    ) -> unfurl_git_sync::Result<(Vec<Record>, Followed)> {
        let initial = self.find(q).await?;
        let followed = match follow.limit {
            0 => Followed::default(),
            _ => {
                self.synced
                    .follow_records_with(&initial, follow, q.since_version, q.worktrees.as_ref())
                    .await?
            }
        };
        Ok((initial, followed))
    }

    async fn facets(
        &self,
        q: &RecordQuery,
        spec: &FacetSpec,
    ) -> unfurl_git_sync::Result<FacetRows> {
        match &self.layers {
            Some(layers) => layers.facet_records(q, spec).await,
            None => self.synced.facet_records(q, spec).await,
        }
    }
}

async fn build_response(
    plan: &Plan<'_>,
    params: &unfurl_types::GetCloudmapRequestQuery,
) -> Result<Value, LocalError> {
    let synced = plan.synced;
    let kind = params.kind.as_deref();
    let key = params.key.as_deref();
    let selection = Selection::resolve(plan.worktrees.clone(), params.into())?;

    // A walk starts from every record the query selected, so it needs no
    // key: `find_records_follow` seeds its queue from the whole initial
    // set. With a key that set is one record; with `kind` / `type` /
    // `filter` it is their matches, and the walk returns the
    // neighbourhood of all of them.
    let follow = params.follow.unwrap_or(0).max(0) as u32;
    let want_conflicts = params.conflicts.unwrap_or(false);
    // alias=true when filtering by key (so versioned URLs hit their
    // canonical record); alias=false for the full document.
    let alias = key.is_some();

    // Single DB query for both halves of the response. With follow=0
    // `find_records_follow` returns the initial set and an empty
    // followed Vec — same shape as a plain `find_records` call.
    // `since_version` is pushed into the SQL `WHERE` clause by
    // `db::record::find`, so both the initial set and any follow-walk
    // edge lookups are filtered at the database.
    // `exclude` arrives as a comma-separated list of record `key_id`s;
    // non-numeric tokens are silently dropped. Empty / `None` string
    // means "no exclusion" — matches the schema description.
    let exclude_ids: Vec<i64> = params
        .exclude
        .as_deref()
        .map(|s| {
            s.split(',')
                .filter_map(|tok| tok.trim().parse::<i64>().ok())
                .collect()
        })
        .unwrap_or_default();
    let follow_spec = FollowSpec {
        limit: follow,
        exclude: exclude_ids,
        // without a walk, there's nothing for `rels` to restrict
        paths: match follow {
            0 => None,
            _ => parse_rels(params.rels.as_deref())?,
        },
    };

    let type_filtered = !selection.type_names.is_empty();
    let content_filtered = !selection.json_filters.is_empty() || !selection.json_any.is_empty();

    // `select` reduces every returned record to the requested properties.
    // Parsed once here; empty / all-blank values mean "no projection".
    let select_paths: Option<Vec<SelectPath>> = params
        .select
        .as_deref()
        .map(parse_select)
        .filter(|p| !p.is_empty());

    // A client catching up from a watermark needs to learn what was
    // deleted; one reading a section live does not.
    let mut query = selection.into_query();
    query.file_worktree = plan.file_worktree;
    query.since_version = params.since_version;
    query.include_deleted = params.since_version.is_some();

    if let Some(limit) = params.limit {
        if limit < 1 {
            return Err(LocalError::Unprocessable(format!(
                "limit must be at least 1, got {limit}"
            )));
        }
        if key.is_some() {
            return Err(LocalError::BadRequest(
                "limit cannot be combined with key".to_string(),
            ));
        }
        query.after = params
            .page_token
            .as_deref()
            .filter(|t| !t.is_empty())
            .map(decode_page_token)
            .transpose()?;
        // Fetch one extra record: its presence is what says another
        // page exists. Testing `len == limit` instead would end a
        // section whose size is a multiple of `limit` on a token
        // pointing at an empty page.
        query.limit = Some(limit.saturating_add(1));
        // The token names a `(path, key)`, so a page must end on one:
        // otherwise resuming past it drops whatever else shared it. This
        // can make a page longer than `limit`; `next_page_token` rather
        // than page length is what says whether more remain.
        query.whole_groups = true;
        let body =
            paged_response(plan, &query, &follow_spec, select_paths.as_deref(), limit).await?;
        return attach_conflicts(
            synced,
            &query,
            select_paths.as_deref(),
            want_conflicts,
            body,
        )
        .await;
    }

    query.key = key.map(str::to_string);
    query.alias = alias;
    let (initial, followed_records) = plan
        .find_follow(&query, &follow_spec)
        .await
        .map_err(|e| read_error("find_records_follow", e))?;

    if let (Some(kind_str), Some(key_str)) = (kind, key) {
        if initial.is_empty() {
            let hint = match (type_filtered, content_filtered) {
                (true, true) => " with matching type matching the filter",
                (true, false) => " with matching type",
                (false, true) => " matching the filter",
                (false, false) => "",
            };
            return Err(LocalError::NotFound(format!(
                "key {key_str:?} not found in {kind_str:?}{hint}"
            )));
        }
    }

    let select = select_paths.as_deref();
    let (initial, mut copies) = split_copies(synced, initial, select, &plan.rank).await?;
    let mut body = Map::new();
    body.insert("result".to_string(), records_to_document(initial, select));
    // Omitted unless the request asked to walk, so a client can tell
    // "you didn't ask" from "there is none".
    if follow > 0 {
        insert_followed(
            synced,
            &mut body,
            followed_records,
            select,
            &plan.rank,
            &mut copies,
        )
        .await?;
    }
    let mut body = Value::Object(body);
    add_groups(&mut body, copies, false);
    attach_conflicts(
        synced,
        &query,
        select_paths.as_deref(),
        want_conflicts,
        body,
    )
    .await
}

/// One page of a `limit` request: the ordered scan cut at `limit`.
/// How many of `rows` to keep so the page ends between `(path, key)`
/// groups rather than inside one.
///
/// Starts at `limit` and walks back to the start of the group that
/// straddles it. When that consumes the whole page — one group longer
/// than `limit` — the group is returned entire instead, exceeding
/// `limit`: the alternative is an empty page and a cursor that never
/// advances.
fn page_boundary(rows: &[Record], limit: usize) -> usize {
    let same = |a: &Record, b: &Record| a.path == b.path && a.key == b.key;
    let mut cut = rows.len().min(limit);
    if cut == rows.len() {
        return cut;
    }
    while cut > 0 && same(&rows[cut], &rows[cut - 1]) {
        cut -= 1;
    }
    if cut == 0 {
        cut = rows
            .iter()
            .take_while(|r| same(r, &rows[0]))
            .count()
            .min(rows.len());
    }
    cut
}

async fn paged_response(
    plan: &Plan<'_>,
    query: &RecordQuery,
    follow: &FollowSpec,
    select: Option<&[SelectPath]>,
    limit: i64,
) -> Result<Value, LocalError> {
    let synced = plan.synced;
    let mut rows = plan
        .find(query)
        .await
        .map_err(|e| read_error("find_records", e))?;

    // Cut on a `(path, key)` boundary. The token names one, so resuming
    // past it drops anything else that shared it -- and a group split
    // across two pages would be collapsed into `result` twice, from half
    // the records each time.
    let cut = page_boundary(&rows, limit as usize);
    let mut more = rows.len() > cut;
    // Cut the page *before* walking, or the probe record -- which belongs to
    // the next page -- would contribute its neighbours to this one.
    rows.truncate(cut);
    if !more {
        // A group wider than `limit` swallows the spare record fetched to
        // detect a next page, so "nothing left over" stops meaning "nothing
        // left". Ask directly rather than end the walk on a guess -- this
        // runs on the last page of a walk and on an oversized group, not on
        // every page.
        if let Some(last) = rows.last() {
            let probe = plan
                .find(
                    &query
                        .clone()
                        .after(unfurl_git_sync::Cursor::new(
                            last.path.clone(),
                            last.key.clone(),
                        ))
                        .limit(1)
                        .whole_groups(false),
                )
                .await
                .map_err(|e| read_error("find_records", e))?;
            more = !probe.is_empty();
        }
    }
    let next = if more {
        rows.last().map(|r| encode_page_token(&r.path, &r.key))
    } else {
        None
    };

    let followed = match follow.limit {
        0 => Followed::default(),
        _ => synced
            .follow_records_with(&rows, follow, query.since_version, query.worktrees.as_ref())
            .await
            .map_err(|e| read_error("follow_records", e))?,
    };

    let (rows, mut copies) = split_copies(synced, rows, select, &plan.rank).await?;
    let mut body = Map::new();
    body.insert("result".to_string(), records_to_document(rows, select));
    // Each page carries its own neighbourhood, capped at `follow` -- the same
    // per-response bound `limit` puts on the page itself. A record reachable
    // from two pages is reported on both unless the caller excludes it.
    if follow.limit > 0 {
        insert_followed(synced, &mut body, followed, select, &plan.rank, &mut copies).await?;
    }
    // Absent on the last page — that is what ends a client's walk.
    if let Some(token) = next {
        body.insert("next_page_token".to_string(), Value::String(token));
    }
    let mut body = Value::Object(body);
    add_groups(&mut body, copies, false);
    Ok(body)
}

/// Parse a JSON Pointer (RFC 6901, leading "/" optional) into
/// unescaped reference tokens — the same rule as `_pointer_tokens` in
/// `unfurl/server/cloudmap.py`, so `group_by` and `facet` paths mean
/// the same thing on both servers.
fn pointer_tokens(path: &str) -> Result<Vec<String>, LocalError> {
    pointer_segments(path).map_err(LocalError::BadRequest)
}

/// [`pointer_tokens`], with its error as a message.
fn pointer_segments(path: &str) -> Result<Vec<String>, String> {
    let trimmed = path.trim();
    let body = trimmed.strip_prefix('/').unwrap_or(trimmed);
    let tokens: Vec<String> = body
        .split('/')
        .map(|t| t.replace("~1", "/").replace("~0", "~"))
        .collect();
    if tokens.iter().any(|t| t.is_empty()) {
        return Err(format!("path {path:?} needs non-empty segments"));
    }
    Ok(tokens)
}

/// [`pointer_segments`] for a `filter` or `exists` path, each segment
/// holding `*` a wildcard ([`wildcard_token`]) unless the path was
/// `quoted`. Ports `_query_tokens`.
fn query_segments(path: &str, quoted: bool) -> Result<Vec<String>, String> {
    let token = |segment: String| match segment {
        s if !quoted && s.contains('*') => wildcard_token(s),
        // checked here: a token starting with a backslash reads as a wildcard
        s if s.contains('"') || s.contains('\\') => Err(format!(
            "path segment {s:?} can't contain a quote or backslash"
        )),
        s => Ok(s),
    };
    pointer_segments(path)?.into_iter().map(token).collect()
}

/// The token of an unquoted path segment: `*` is a [`WILDCARD`], and
/// `<prefix>*` a [`PREFIX_WILDCARD`] token. Ports `_wildcard_token`.
fn wildcard_token(segment: String) -> Result<String, String> {
    match segment.find('*') {
        None => Ok(segment),
        Some(_) if segment == "*" => Ok(WILDCARD.to_string()),
        Some(at) if at + 1 == segment.len() => Ok(format!("{PREFIX_WILDCARD}{}", &segment[..at])),
        Some(_) => Err(format!(
            "path segment {segment:?} can only end with `*`; quote the path for a key with `*`"
        )),
    }
}

/// Render reference tokens back to normalized JSON Pointer text,
/// re-escaping per RFC 6901 — the inverse of [`pointer_tokens`].
fn pointer_text(tokens: &[String]) -> String {
    let escaped: Vec<String> = tokens
        .iter()
        .map(|t| t.replace('~', "~0").replace('/', "~1"))
        .collect();
    format!("/{}", escaped.join("/"))
}

/// A `group_by` path or `facet` member: `$kind`, the section a record is
/// in, or a JSON Pointer into the record.
enum FacetParam {
    Kind,
    Pointer(Vec<String>),
}

impl FacetParam {
    fn parse(raw: &str) -> Result<Self, LocalError> {
        if raw.trim() == "$kind" {
            return Ok(Self::Kind);
        }
        pointer_tokens(raw).map(Self::Pointer)
    }

    /// The spelling `meta` echoes: `$kind`, or the normalized pointer.
    fn text(&self) -> String {
        match self {
            Self::Kind => "$kind".to_string(),
            Self::Pointer(tokens) => pointer_text(tokens),
        }
    }

    /// Whether this is exactly `type`, the path the subtypes rollup applies to.
    fn is_type(&self) -> bool {
        matches!(self, Self::Pointer(tokens) if tokens.len() == 1 && tokens[0] == "type")
    }

    fn facet_path(&self, rollup: bool) -> Result<FacetPath, unfurl_git_sync::Error> {
        match self {
            Self::Kind => Ok(FacetPath::record_path()),
            Self::Pointer(tokens) => FacetPath::new(tokens.clone(), rollup),
        }
    }
}

/// Respell the record paths `rows` holds for `$kind` as their sections.
fn respell_kinds(rows: &mut FacetRows, group: &FacetParam, columns: &[Vec<FacetParam>]) {
    let group_is_kind = matches!(group, FacetParam::Kind);
    if group_is_kind {
        for row in &mut rows.groups {
            respell_kind(&mut row.group);
        }
    }
    for (column, members) in rows.columns.iter_mut().zip(columns) {
        for row in column {
            if group_is_kind {
                respell_kind(&mut row.group);
            }
            for (value, member) in row.members.iter_mut().zip(members) {
                if matches!(member, FacetParam::Kind) {
                    respell_kind(value);
                }
            }
        }
    }
}

/// `value`, a record path such as `"/artifacts"`, as its section: `"artifacts"`.
fn respell_kind(value: &mut Option<Value>) {
    if let Some(section) = value
        .as_ref()
        .and_then(Value::as_str)
        .and_then(section_for_path)
    {
        *value = Some(Value::from(section));
    }
}

/// The key a facets response gives a record without a value at a path.
const MISSING_KEY: &str = "$missing";

/// The key a facets response gives `value`: [`canonical_facet_key`], or
/// [`MISSING_KEY`] for none.
fn facet_key(value: &Option<Value>) -> String {
    value
        .as_ref()
        .map(canonical_facet_key)
        .unwrap_or_else(|| MISSING_KEY.to_string())
}

/// The key a facets response gives a cell's member values: the one value's
/// [`facet_key`], or the canonical JSON array of them, a member without a
/// value standing as [`MISSING_KEY`].
fn cell_key(members: &[Option<Value>]) -> String {
    if let [member] = members {
        return facet_key(member);
    }
    let values = members
        .iter()
        .map(|member| member.clone().unwrap_or_else(|| Value::from(MISSING_KEY)))
        .collect();
    canonical_json_text(&Value::Array(values))
}

/// `GET /cloudmap/facets`'s own parameters, parsed.
struct FacetRequest {
    group: FacetParam,
    columns: Vec<Vec<FacetParam>>,
    /// Whether a `type` path rolls up to its ancestors.
    rollup_applied: bool,
    /// What a sampled record is reduced to; `None` keeps it whole.
    select: Option<Vec<SelectPath>>,
    spec: FacetSpec,
}

impl FacetRequest {
    fn parse(params: &unfurl_types::GetCloudmapFacetsRequestQuery) -> Result<Self, LocalError> {
        let group = FacetParam::parse(&params.group_by)?;
        // Each `facet=` occurrence is one column; a comma within one
        // composes a tuple column from several member paths. Blank
        // members and blank occurrences are dropped, like `select` does.
        let mut columns: Vec<Vec<FacetParam>> = Vec::new();
        for raw in params.facet.as_deref().unwrap_or_default() {
            let members: Vec<FacetParam> = raw
                .split(',')
                .map(str::trim)
                .filter(|p| !p.is_empty())
                .map(FacetParam::parse)
                .collect::<Result<_, _>>()?;
            if !members.is_empty() {
                columns.push(members);
            }
        }
        let sample = match params.sample {
            Some(n) if n < 1 => {
                return Err(LocalError::Unprocessable(format!(
                    "sample must be at least 1, got {n}"
                )))
            }
            Some(n) => Some(usize::try_from(n).unwrap_or(usize::MAX)),
            None => None,
        };

        // The subtypes rollup applies to every column whose path is
        // exactly `type` — the group or any facet member — and is inert
        // elsewhere (it defaults on, so a request without a type column
        // must not error).
        let subtypes = params.subtypes.unwrap_or(true);
        let group_rollup = subtypes && group.is_type();
        let member_rollup: Vec<Vec<bool>> = columns
            .iter()
            .map(|members| members.iter().map(|m| subtypes && m.is_type()).collect())
            .collect();
        let rollup_applied =
            group_rollup || member_rollup.iter().any(|flags| flags.contains(&true));

        let bad_path = |e: unfurl_git_sync::Error| LocalError::BadRequest(e.to_string());
        let spec = FacetSpec {
            group: group.facet_path(group_rollup).map_err(bad_path)?,
            columns: columns
                .iter()
                .zip(&member_rollup)
                .map(|(members, flags)| {
                    members
                        .iter()
                        .zip(flags)
                        .map(|(member, rollup)| member.facet_path(*rollup))
                        .collect::<Result<Vec<_>, _>>()
                })
                .collect::<Result<Vec<_>, _>>()
                .map_err(bad_path)?,
            sample,
            missing: params.missing.unwrap_or(false),
        };
        Ok(Self {
            group,
            columns,
            rollup_applied,
            select: params
                .select
                .as_deref()
                .map(parse_select)
                .filter(|p| !p.is_empty()),
            spec,
        })
    }

    /// The response's `meta`: the request's dimensions, normalized.
    fn meta(&self) -> Value {
        let facets: Vec<Value> = self
            .columns
            .iter()
            .map(|members| members.iter().map(|m| Value::String(m.text())).collect())
            .collect();
        json!({
            "group_by": self.group.text(),
            "facets": facets,
            "subtypes": self.rollup_applied,
            "missing": self.spec.missing,
        })
    }
}

/// A cell of a facets response, merged from the rows that spell its key:
/// its count, and the `(path, key)` of the records sampled for it.
#[derive(Clone, Default)]
struct FacetCell {
    count: i64,
    sample: Vec<(String, String)>,
}

impl FacetCell {
    fn add(&mut self, row: &FacetColumnRow) {
        self.count += row.count;
        self.sample.extend(row.sample.iter().cloned());
    }
}

/// A group of a facets response: its own cell, and per column its cells by
/// key.
#[derive(Clone)]
struct FacetGroupCells {
    own: FacetCell,
    columns: Vec<BTreeMap<String, FacetCell>>,
}

impl FacetGroupCells {
    fn cells(&self) -> impl Iterator<Item = &FacetCell> {
        std::iter::once(&self.own).chain(self.columns.iter().flat_map(BTreeMap::values))
    }
}

/// `rows` by response key: rows whose keys collapse to one canonical
/// spelling merge, summing their counts and joining their samples.
fn merge_facet_rows(rows: &FacetRows, column_count: usize) -> BTreeMap<String, FacetGroupCells> {
    let empty = || FacetGroupCells {
        own: FacetCell::default(),
        columns: vec![BTreeMap::new(); column_count],
    };
    let mut groups: BTreeMap<String, FacetGroupCells> = BTreeMap::new();
    for row in &rows.groups {
        groups
            .entry(facet_key(&row.group))
            .or_insert_with(empty)
            .own
            .add(row);
    }
    for (index, column) in rows.columns.iter().enumerate() {
        for row in column {
            groups
                .entry(facet_key(&row.group))
                .or_insert_with(empty)
                .columns[index]
                .entry(cell_key(&row.members))
                .or_default()
                .add(row);
        }
    }
    groups
}

/// The records `groups`' cells sample, by `(path, key)`, rendered as `GET
/// /cloudmap` renders them: one read of `query` for them all. A record
/// held more than once is its first copy, as `result` shows.
async fn sampled_records(
    plan: &Plan<'_>,
    mut query: RecordQuery,
    groups: &BTreeMap<String, FacetGroupCells>,
    select: Option<&[SelectPath]>,
) -> Result<HashMap<(String, String), Value>, LocalError> {
    let pairs: BTreeSet<(String, String)> = groups
        .values()
        .flat_map(FacetGroupCells::cells)
        .flat_map(|cell| cell.sample.iter().cloned())
        .collect();
    let mut out = HashMap::new();
    if pairs.is_empty() {
        return Ok(out);
    }
    query.path_keys = Some(pairs.into_iter().collect());
    let records = plan
        .find(&query)
        .await
        .map_err(|e| read_error("find_records", e))?;
    for record in records {
        out.entry((record.path.clone(), record.key.clone()))
            .or_insert_with(|| rendered(record, select));
    }
    Ok(out)
}

/// The first `n` of `keys`, a cell's sampled `(path, key)`s, byte-wise, as
/// a CloudMap document of their records in `records`.
fn sample_document(
    keys: &[(String, String)],
    n: usize,
    records: &HashMap<(String, String), Value>,
) -> Value {
    let mut keys: Vec<&(String, String)> = keys.iter().collect();
    keys.sort();
    keys.dedup();
    let mut sections: BTreeMap<&'static str, Map<String, Value>> = BTreeMap::new();
    for at in keys.into_iter().take(n) {
        let (Some(section), Some(record)) = (section_for_path(&at.0), records.get(at)) else {
            continue;
        };
        sections
            .entry(section)
            .or_default()
            .insert(at.1.clone(), record.clone());
    }
    Value::Object(
        sections
            .into_iter()
            .map(|(section, records)| (section.to_string(), Value::Object(records)))
            .collect(),
    )
}

/// `groups` as a facets response's `groups`: each group's `count`, its
/// columns' cell counts under `facets`, and with `sample`, the first
/// records of the group under `sample` and of each cell under `samples`.
fn render_groups(
    groups: BTreeMap<String, FacetGroupCells>,
    sample: Option<usize>,
    records: &HashMap<(String, String), Value>,
) -> Value {
    let per_column = |group: &FacetGroupCells, cell: &dyn Fn(&FacetCell) -> Value| {
        let columns = group
            .columns
            .iter()
            .map(|cells| Value::Object(cells.iter().map(|(k, c)| (k.clone(), cell(c))).collect()));
        Value::Array(columns.collect())
    };
    let mut out = Map::new();
    for (key, group) in groups {
        let mut entry = Map::new();
        entry.insert("count".to_string(), json!(group.own.count));
        let faceted = !group.columns.is_empty();
        if faceted {
            entry.insert(
                "facets".to_string(),
                per_column(&group, &|c| json!(c.count)),
            );
        }
        if let Some(n) = sample {
            let document = |c: &FacetCell| sample_document(&c.sample, n, records);
            entry.insert("sample".to_string(), document(&group.own));
            if faceted {
                entry.insert("samples".to_string(), per_column(&group, &document));
            }
        }
        out.insert(key, Value::Object(entry));
    }
    Value::Object(out)
}

/// Build the `{meta, total, groups}` body for `GET /cloudmap/facets`.
///
/// Record selection is [`Selection::resolve`], shared with `GET
/// /cloudmap`. The aggregation itself runs in the database
/// ([`SyncedRepo::facet_records`]); this function renders the raw rows
/// into response keys — [`canonical_facet_key`] for simple values, the
/// canonical JSON array of member values for composite cells — and
/// **merges** buckets whose keys collapse to the same canonical
/// spelling, summing their counts. The merge is what absorbs sqlite
/// grouping object values by their stored key order; the sum
/// over-counts only when one record spells the same object two ways
/// within one array, which we accept. With `sample`, the sampled records
/// are read in one [`Plan::find`] after the aggregation.
async fn build_facets_response(
    plan: &Plan<'_>,
    params: &unfurl_types::GetCloudmapFacetsRequestQuery,
) -> Result<Value, LocalError> {
    let selection = Selection::resolve(plan.worktrees.clone(), params.into())?;
    let request = FacetRequest::parse(params)?;
    let mut query = selection.into_query();
    query.file_worktree = plan.file_worktree;
    let mut rows = plan
        .facets(&query, &request.spec)
        .await
        .map_err(|e| read_error("facet_records", e))?;
    respell_kinds(&mut rows, &request.group, &request.columns);
    let groups = merge_facet_rows(&rows, request.columns.len());
    let records = match request.spec.sample {
        Some(_) => sampled_records(plan, query, &groups, request.select.as_deref()).await?,
        None => HashMap::new(),
    };
    Ok(json!({
        "meta": request.meta(),
        "total": rows.total,
        "groups": render_groups(groups, request.spec.sample, &records),
    }))
}

/// Reads `filter` terms from `text`: one term filling it, or for an `any`
/// parameter (`in_any`), terms separated by commas. Ports `_TermReader` in
/// `unfurl/cloudmap/db.py`; errors are messages for a 400.
struct TermReader<'a> {
    text: &'a str,
    pos: usize,
    in_any: bool,
}

impl<'a> TermReader<'a> {
    fn new(text: &'a str, in_any: bool) -> Self {
        Self {
            text,
            pos: 0,
            in_any,
        }
    }

    fn rest(&self) -> &'a str {
        self.text.get(self.pos..).unwrap_or_default()
    }

    /// Whether the current term ends here.
    fn at_end(&self) -> bool {
        let rest = self.rest();
        rest.is_empty() || (self.in_any && rest.starts_with(','))
    }

    fn skip_space(&mut self) {
        let rest = self.rest();
        self.pos += rest.len() - rest.trim_start_matches([' ', '\t', '\r', '\n']).len();
    }

    /// The text up to the first of `stops` or the end of the term.
    fn take(&mut self, stops: &[char]) -> &'a str {
        let rest = self.rest();
        let in_any = self.in_any;
        let end = rest
            .find(|c: char| stops.contains(&c) || (in_any && c == ','))
            .unwrap_or(rest.len());
        self.pos += end;
        &rest[..end]
    }

    /// The JSON string or array starting here.
    fn json(&mut self, what: &str) -> Result<Value, String> {
        let rest = self.rest();
        let mut values = serde_json::Deserializer::from_str(rest).into_iter::<Value>();
        match values.next() {
            Some(Ok(value)) => {
                self.pos += values.byte_offset();
                Ok(value)
            }
            Some(Err(e)) => Err(format!("{what} {rest:?} is not valid JSON: {e}")),
            None => Err(format!("{what} is missing")),
        }
    }

    /// Require the term to end here, but for whitespace.
    fn end_term(&mut self, after: &str) -> Result<(), String> {
        self.skip_space();
        if self.at_end() {
            Ok(())
        } else {
            Err(format!("unexpected {:?} after {after}", self.rest()))
        }
    }

    /// The operator following a quoted path, or `None` at the term's end.
    fn operator(&mut self) -> Result<Option<TermOp>, String> {
        for (spelling, op) in OPERATORS {
            if self.rest().starts_with(spelling) {
                self.pos += spelling.len();
                return Ok(Some(op));
            }
        }
        self.end_term("a quoted path")?;
        Ok(None)
    }

    /// A bare path, which ends at the term's first `=`, `<:` or `:>`, and
    /// the operator there.
    fn bare_path(&mut self) -> (&'a str, Option<TermOp>) {
        let rest = self.rest();
        let end = match self.in_any {
            true => rest.find(',').unwrap_or(rest.len()),
            false => rest.len(),
        };
        let term = &rest[..end];
        let first = [("=", TermOp::Equals), OPERATORS[3], OPERATORS[4]]
            .into_iter()
            .filter_map(|(spelling, op)| term.find(spelling).map(|at| (at, spelling, op)))
            .min_by_key(|(at, _, _)| *at);
        let Some((at, spelling, op)) = first else {
            self.pos += end;
            return (term, None);
        };
        self.pos += at + spelling.len();
        let path = &term[..at];
        // "^=" and "!=": the operator's first character ends the bare path
        match (op, path.strip_suffix('^'), path.strip_suffix('!')) {
            (TermOp::Equals, Some(head), _) => (head, Some(TermOp::StartsWith)),
            (TermOp::Equals, _, Some(head)) => (head, Some(TermOp::NotEquals)),
            _ => (path, Some(op)),
        }
    }

    /// The path, as JSON Pointer text, and the operator after it.
    fn path(&mut self) -> Result<(String, Option<TermOp>), String> {
        if self.rest().starts_with('"') {
            let Value::String(pointer) = self.json("path")? else {
                return Err("a quoted path has to be a string".to_string());
            };
            return Ok((pointer, self.operator()?));
        }
        let (path, op) = self.bare_path();
        Ok((path.to_string(), op))
    }

    /// The value after the operator `op`.
    fn value(&mut self, op: TermOp) -> Result<Value, String> {
        let rest = self.rest();
        if rest.starts_with('"') || (op != TermOp::StartsWith && rest.starts_with('[')) {
            let value = self.json("value")?;
            self.end_term("the value")?;
            return Ok(value);
        }
        let raw = self.take(&[]);
        // a prefix or a type name is textual, so a bare one is never read as JSON
        match op {
            TermOp::StartsWith | TermOp::Types(_) => Ok(Value::String(raw.to_string())),
            _ => parse_json_literal(raw),
        }
    }

    /// The term starting here; the reader stops at its end. A leading `!`
    /// negates it.
    fn term(&mut self) -> Result<JsonQuery, String> {
        self.skip_space();
        let negated = self.rest().starts_with('!');
        if negated {
            self.pos += 1;
        }
        let quoted = self.rest().starts_with('"');
        let (path, op) = self.path()?;
        if path.trim() == KEY_PATH {
            return self.key_term(op, negated);
        }
        let tokens = query_segments(&path, quoted)?;
        let query = match op {
            None => JsonQuery::exists(tokens).map_err(|e| e.to_string())?,
            Some(TermOp::NotEquals) if negated => {
                return Err("a leading `!` can't negate `!=`; compare with `=`".to_string())
            }
            Some(op) => term_query(tokens, op, self.value(op)?)?,
        };
        Ok(if negated { query.negate() } else { query })
    }

    /// The rest of a `$key` term, whose value is text, as a prefix's is.
    /// Ports `_TermReader.key_term`.
    fn key_term(&mut self, op: Option<TermOp>, negated: bool) -> Result<JsonQuery, String> {
        let op = match op {
            None => return Err("`$key` needs an operator: every record has a key".to_string()),
            Some(TermOp::NotEquals) if negated => {
                return Err("a leading `!` can't negate `!=`; compare with `=`".to_string())
            }
            Some(TermOp::Types(_)) => return Err("`$key` takes `=`, `!=` or `^=`".to_string()),
            Some(op) => op,
        };
        let Value::String(value) = self.value(TermOp::StartsWith)? else {
            return Err("a `$key` value has to be a string".to_string());
        };
        let query = match op {
            TermOp::StartsWith => JsonQuery::key_starts_with(value),
            TermOp::NotEquals => JsonQuery::key_equals(value).negate(),
            _ => JsonQuery::key_equals(value),
        };
        Ok(if negated { query.negate() } else { query })
    }
}

/// The `filter` path that names the record's key.
const KEY_PATH: &str = "$key";

/// A `filter` term's operator, as written.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum TermOp {
    Equals,
    StartsWith,
    NotEquals,
    /// `<:` or `:>`: a value is one of the names, or a subtype or a
    /// supertype of one.
    Types(TypeClosure),
}

/// Each operator's spelling.
const OPERATORS: [(&str, TermOp); 5] = [
    ("=", TermOp::Equals),
    ("^=", TermOp::StartsWith),
    ("!=", TermOp::NotEquals),
    ("<:", TermOp::Types(TypeClosure::Subtypes)),
    (":>", TermOp::Types(TypeClosure::Supertypes)),
];

/// The query a term's path, operator and value make.
fn term_query(tokens: Vec<String>, op: TermOp, value: Value) -> Result<JsonQuery, String> {
    let query = match (op, value) {
        (TermOp::StartsWith, Value::String(prefix)) => JsonQuery::starts_with(tokens, prefix),
        (TermOp::NotEquals, value) => JsonQuery::not_equals(tokens, value),
        (TermOp::Types(direction), value) => {
            JsonQuery::one_of(tokens, type_names(value)?, Some(direction))
        }
        (_, value) => JsonQuery::new(tokens, value),
    };
    query.map_err(|e| e.to_string())
}

/// The names a `<:` or `:>` term's value holds: a string, or a non-empty
/// array of strings.
fn type_names(value: Value) -> Result<Vec<String>, String> {
    match value {
        Value::String(name) => Ok(vec![name]),
        Value::Array(names) if names.is_empty() => {
            Err("a list of type names needs at least one".to_string())
        }
        Value::Array(names) => names
            .into_iter()
            .map(|name| match name {
                Value::String(name) => Ok(name),
                other => Err(format!("type name {other} isn't a string")),
            })
            .collect(),
        other => Err(format!("type name {other} isn't a string")),
    }
}

/// Parse a `filter` param: one term, `[!]<path>` or `[!]<path><op><value>`,
/// where the path is a JSON Pointer, bare or in double quotes, and `<op>` is
/// `=`, `!=`, `^=`, `<:` or `:>`. A leading `!` negates the term.
///
/// Ports `_parse_json_filter` in `unfurl/cloudmap/db.py`. A quoted path or
/// value is a JSON string; a value starting with `[` is a JSON array,
/// matched exactly, or for `<:` and `:>`, a list of type names. A bare path
/// runs to the first `=`, `<:` or `:>`, and a bare value to the end. The
/// path `$key` is the record's key, compared as text with `=`, `!=` or `^=`;
/// `/$key` is a member named `$key`. A `*` segment of an unquoted path steps
/// into every member of an object and every element of an array, and a
/// `<prefix>*` segment into every member of an object whose key starts with
/// the prefix; a `*` anywhere else in a segment is an error. A path with
/// either can't take an array value, `<:` or `:>`. In a quoted path, `*` is
/// part of a key.
fn parse_json_filter(expr: &str) -> Result<JsonQuery, LocalError> {
    TermReader::new(expr, false)
        .term()
        .map_err(|e| LocalError::BadRequest(format!("filter {expr:?}: {e}")))
}

/// Parse an `any` param: comma-separated `filter` terms, of which one has to
/// match. A comma inside a quoted path or value, or an array, doesn't end a
/// term; blank terms are dropped. Ports `_parse_any`.
fn parse_any(expr: &str) -> Result<Vec<JsonQuery>, LocalError> {
    let mut reader = TermReader::new(expr, true);
    let mut terms = Vec::new();
    loop {
        reader.skip_space();
        if reader.rest().is_empty() {
            return Ok(terms);
        }
        if !reader.at_end() {
            let term = reader
                .term()
                .map_err(|e| LocalError::BadRequest(format!("any {expr:?}: {e}")))?;
            terms.push(term);
        }
        // the term stopped at a comma or the end
        reader.pos += 1;
    }
}

/// Read a bare `filter` value as JSON, defaulting to a string: `true`,
/// `false`, `null` and numbers keep their type. An object literal is
/// rejected -- [`JsonQuery::new`] says why.
fn parse_json_literal(raw: &str) -> Result<Value, String> {
    if raw.starts_with('{') {
        return Err(
            "filter value can't be an object: address a member by putting its key \
             in the path"
                .to_string(),
        );
    }
    Ok(match raw {
        "true" => Value::Bool(true),
        "false" => Value::Bool(false),
        "null" => Value::Null,
        _ => raw
            .parse::<i64>()
            .map(Value::from)
            .or_else(|_| raw.parse::<f64>().map(Value::from))
            .unwrap_or_else(|_| Value::String(raw.to_string())),
    })
}

/// A parsed `select` entry: the special `$key` item or a JSON
/// Pointer's unescaped reference tokens (paired with the raw pointer
/// string for [`Value::pointer`] resolution).
enum SelectPath {
    /// The literal `$key` item — adds the record's key under `"$key"`.
    Key,
    /// A JSON Pointer: `(raw, unescaped reference tokens)`.
    Pointer(String, Vec<String>),
}

/// Parse the `select` query param: comma-separated JSON Pointers
/// (RFC 6901). Items are trimmed and empties dropped; a missing
/// leading `/` is prepended; `$key` maps to [`SelectPath::Key`].
/// Pointers that have a strict prefix also in the list are dropped —
/// the ancestor pointer already selects the whole subtree.
fn parse_select(raw: &str) -> Vec<SelectPath> {
    let mut pointers: Vec<(String, Vec<String>)> = Vec::new();
    let mut keys = 0usize;
    for part in raw.split(',') {
        let part = part.trim();
        if part.is_empty() {
            continue;
        }
        if part == "$key" {
            keys += 1;
            continue;
        }
        let ptr = if part.starts_with('/') {
            part.to_string()
        } else {
            format!("/{part}")
        };
        let tokens: Vec<String> = ptr
            .split('/')
            .skip(1)
            .map(|t| t.replace("~1", "/").replace("~0", "~"))
            .collect();
        pointers.push((ptr, tokens));
    }
    let mut out: Vec<SelectPath> = Vec::new();
    if keys > 0 {
        out.push(SelectPath::Key);
    }
    for (i, (ptr, tokens)) in pointers.iter().enumerate() {
        let covered = pointers.iter().enumerate().any(|(j, (_, other))| {
            i != j && other.len() < tokens.len() && &tokens[..other.len()] == other.as_slice()
        });
        if !covered {
            out.push(SelectPath::Pointer(ptr.clone(), tokens.clone()));
        }
    }
    out
}

/// Reduce `record` to the properties named by `select`, keeping their
/// nested structure (array indices become object keys). Unresolvable
/// paths are omitted; [`SelectPath::Key`] adds the record's key.
fn project_record(record: &Value, key: &str, select: &[SelectPath]) -> Value {
    let mut out = Map::new();
    for path in select {
        match path {
            SelectPath::Key => {
                out.insert("$key".to_string(), Value::from(key));
            }
            SelectPath::Pointer(raw, tokens) => {
                let Some(value) = record.pointer(raw) else {
                    continue;
                };
                set_nested(&mut out, tokens, value.clone());
            }
        }
    }
    Value::Object(out)
}

/// Insert `value` at the nested location named by `tokens`, creating
/// intermediate objects as needed. Prefix-dedup in [`parse_select`]
/// guarantees no intermediate node is a non-object leaf.
fn set_nested(out: &mut Map<String, Value>, tokens: &[String], value: Value) {
    match tokens {
        [] => {}
        [leaf] => {
            out.insert(leaf.clone(), value);
        }
        [first, rest @ ..] => {
            let entry = out
                .entry(first.clone())
                .or_insert_with(|| Value::Object(Map::new()));
            if let Value::Object(map) = entry {
                set_nested(map, rest, value);
            }
        }
    }
}

/// Group records by section (`record.path`) and emit a CloudMap-shaped
/// object: `{ section: { key: json } }`. An empty input produces `{}`.
///
/// Each record's JSON object is enriched with three extra keys so
/// clients can identify the row and echo back a
/// [`unfurl_git_sync::CommitRef`] for optimistic-concurrency on
/// subsequent writes:
///
/// - `"unfurl.server.id"` — the row's primary-key id (always
///   present); useful as a stable identifier across renames and as
///   an entry in the `exclude` list passed to a follow-up
///   `find_records_follow`.
/// - `"unfurl.server.version"` — the row's [`Record::version`]
///   (always present); use as `CommitRef::Pending(v)`.
/// - `"unfurl.server.commit"` — the row's `commit_id`, or `null`
///   when the record is in-flight; use as `CommitRef::Commit(o)` when
///   non-null.
///
/// Records whose JSON payload isn't an object are left as-is — the
/// cloudmap format only emits map-valued records, so this is a
/// defensive fallthrough.
///
/// When `select` is set, each record is then reduced via
/// [`project_record`]. Projection runs **after** annotation, so the
/// `unfurl.server.*` keys are selectable (and dropped otherwise).
fn records_to_document(records: Vec<Record>, select: Option<&[SelectPath]>) -> Value {
    let mut sections: BTreeMap<&'static str, Map<String, Value>> = BTreeMap::new();
    for r in records {
        let Some(section) = section_for_path(&r.path) else {
            continue;
        };
        let key = r.key.clone();
        sections
            .entry(section)
            .or_default()
            .insert(key, rendered(r, select));
    }
    let mut out = Map::new();
    for (section, entries) in sections {
        out.insert(section.to_string(), Value::Object(entries));
    }
    Value::Object(out)
}

/// `r`'s JSON as `GET /cloudmap` returns it: annotated by
/// [`annotate_record`], then reduced by `select`.
fn rendered(r: Record, select: Option<&[SelectPath]>) -> Value {
    let commit_id = r.commit_id.map(|c| c.to_string());
    let enriched = annotate_record(r.json, r.id, r.version, commit_id, r.deleted);
    match select {
        Some(paths) => project_record(&enriched, &r.key, paths),
        None => enriched,
    }
}

/// Splice the row's identity + OCC tokens onto its JSON payload.
/// No-op when the payload isn't a JSON object.
fn annotate_record(
    json: Value,
    id: i64,
    version: i64,
    commit_id: Option<String>,
    deleted: bool,
) -> Value {
    let Value::Object(mut map) = json else {
        return json;
    };
    map.insert("unfurl.server.id".to_string(), Value::from(id));
    map.insert("unfurl.server.version".to_string(), Value::from(version));
    map.insert(
        "unfurl.server.commit".to_string(),
        commit_id.map(Value::from).unwrap_or(Value::Null),
    );
    // Same key a client sends to *request* a delete, so the flag means
    // "this record is gone" in both directions. Only ever set on an
    // incremental read, which is the one that asked for tombstones.
    if deleted {
        map.insert("unfurl.server.deleted".to_string(), Value::Bool(true));
    }
    Value::Object(map)
}

// ---------------------------------------------------------------------------
// POST /cloudmap — write handler.
// ---------------------------------------------------------------------------

/// The branch a request names, `HEAD`, the default one, included; none
/// where it's blank.
pub(crate) fn named_branch(branch: Option<&str>) -> Option<&str> {
    branch.map(str::trim).filter(|b| !b.is_empty())
}

/// The branch a request naming `named` is answered on: none, the
/// checkout's default one, for `HEAD`.
fn ref_of(named: Option<&str>) -> Option<&str> {
    named.filter(|b| *b != "HEAD")
}

/// Where `result`'s record of a key held more than once came from:
/// `origin`, `branch` and `file`. Dropped from a write.
const SOURCE_KEYS: [&str; 3] = [
    "unfurl.server.origin",
    "unfurl.server.branch",
    "unfurl.server.file",
];

/// Pop the OCC tokens out of a record's JSON object and convert them
/// into a [`CommitRef`].
///
/// - `unfurl.server.commit` (string) → [`CommitRef::Commit`].
/// - `unfurl.server.version` (i64) → [`CommitRef::Pending`], or with `0`,
///   for a record the client is adding, [`CommitRef::Absent`].
/// - When both are present, `Commit` wins (it's the stricter token).
/// - All three identity keys (including `unfurl.server.id`) are
///   popped regardless so none leak into the payload that gets
///   persisted to disk.
fn pop_commit_ref(map: &mut Map<String, Value>) -> Option<CommitRef> {
    let oid = map
        .remove("unfurl.server.commit")
        .and_then(|v| v.as_str().map(str::to_string));
    let version = map.remove("unfurl.server.version").and_then(|v| v.as_i64());
    // `unfurl.server.id` is server-assigned identity; the row already
    // owns its id, so the client's echo is dropped without affecting
    // the OCC decision.
    map.remove("unfurl.server.id");
    for source in SOURCE_KEYS {
        map.remove(source);
    }
    if let Some(o) = oid {
        return Some(CommitRef::Commit(o));
    }
    version.map(|v| match v {
        0 => CommitRef::Absent,
        v => CommitRef::Pending(v),
    })
}

/// Local axum handler for `POST /cloudmap`.
///
/// Body is the typed [`unfurl_types::CloudMapDocument`]; the
/// [`ValidatedJson`] extractor turns a shape mismatch into a **422
/// Unprocessable Entity** (matching APIFlask on the Python backend)
/// instead of axum's default 400. Each
/// section maps record keys (URLs) to objects that schema-validate
/// as the corresponding cloudmap entity. Two extension keys on the
/// record drive special behaviour:
///
/// - `unfurl.server.{version,commit}` — optional OCC token gating
///   the write.
/// - `unfurl.server.deleted: true` — delete the record (OCC tokens
///   still honoured).
/// - `unfurl.server.resolve: true` — settle any conflict on the
///   record: the file's side, as returned by a GET, is discarded in
///   favour of this write. Absent leaves the conflict standing, so a
///   client that never looked at it cannot drop the file's value by
///   accident.
/// - `unfurl.server.if_exists: true` — skip the record if it doesn't
///   exist (it is left out of `applied`).
/// - `unfurl.server.merge: true` — merge into the existing record
///   instead of replacing it (see [`merge_json`]). Instead of `true`, an
///   object of merge directives: `delete`, a list of field names or JSON
///   pointers, removes those fields after merging.
///
/// Unknown top-level sections produce a **400 Bad Request** with an
/// `error: "unknown section <name>"` body, matching the Python
/// handler's behaviour. Serde alone would silently drop them (the
/// generated type uses `#[serde(flatten)] additional_properties` for
/// forward-compat with new envelope keys); the handler explicitly
/// inspects that bag and rejects truly unknown keys before applying.
/// A record property the schema doesn't declare must have an authority
/// prefix (e.g. `org.example.notes`), as git-sync's
/// `validate_record` checks: otherwise the request fails with **422**
/// and nothing in it is written.
///
/// Errors fail fast: the first record whose OCC token mismatches
/// returns 409 and the remainder are skipped. Previously-applied
/// edits stay in-flight (queryable via
/// [`unfurl_git_sync::SyncedRepo::list_changes`]); no `save_changes`
/// / `commit_repository` is invoked — the caller drives commit
/// separately.
///
/// This handler is registered only when `state.cloudmap` is `Some`;
/// see [`post_cloudmap_proxy`] for the unconfigured fall-through.
pub async fn post_cloudmap_local(
    State(state): State<AppState>,
    ValidatedQuery(params): ValidatedQuery<unfurl_types::PostCloudmapRequestParamsQuery>,
    req: Request<axum::body::Body>,
) -> Response {
    let cm = state
        .cloudmap
        .as_ref()
        .expect("post_cloudmap_local registered without CloudMapState");

    // The gate reads the `branch` the body names, and a request it decides to
    // proxy has to be forwarded with that same body — so read the body to
    // bytes once here and rebuild the request from them on whichever path
    // runs. `ValidatedJson` buffers the whole body anyway, so this reads
    // nothing extra.
    let (parts, body) = req.into_parts();
    let bytes = match axum::body::to_bytes(body, state.config.max_body_bytes).await {
        Ok(b) => b,
        Err(e) => {
            // Same status `proxy::forward` answers when it can't read a body.
            tracing::error!("failed to read request body: {}", e);
            return (StatusCode::BAD_REQUEST, "bad request").into_response();
        }
    };
    // Only the branch is taken, and from the raw JSON rather than the typed
    // body: a request bound elsewhere must be proxied whatever shape its body
    // is in, so validating it here would answer 422 for a body that is
    // python's to judge. A body that isn't JSON at all names no branch and is
    // left to `ValidatedJson` below to reject.
    let raw = serde_json::from_slice::<Value>(&bytes).ok();
    let branch = raw
        .as_ref()
        .and_then(|v| v.get("branch")?.as_str().map(str::to_string));
    // what a checkout brought up for it is cloned with
    let access = request_access(&parts.headers, parts.uri.query(), raw.as_ref());

    let mut ordinary_submission = false;
    if params.submit.unwrap_or(false) {
        if named_branch(branch.as_deref()).is_some() {
            let message = SUBMIT_WITH_A_BRANCH;
            return (
                StatusCode::BAD_REQUEST,
                Json(json!({"code": "BAD_REQUEST", "message": message})),
            )
                .into_response();
        }
        let project = params.auth_project.as_deref();
        match cm.submission_target(project, state.config.dev_mode()) {
            Ok(Some(target)) => {
                let req = Request::from_parts(parts, axum::body::Body::from(bytes));
                return submit(&state, &target, project.unwrap_or_default(), req, &access).await;
            }
            Ok(None) => {
                tracing::info!(
                    project = ?project,
                    "submit=true: written to the project's cloudmap, as its reads aren't combined"
                );
                ordinary_submission = true;
            }
            Err(message) => {
                return (
                    StatusCode::BAD_REQUEST,
                    Json(json!({"code": "BAD_REQUEST", "message": message})),
                )
                    .into_response()
            }
        }
    }

    // Writes must name the project they target, the same as the python handler
    // (`get_project_id_or_abort`) -- this handler serves one repository and
    // would otherwise apply an unattributed write to it. A write naming
    // another branch is routed like a read for one: this worktree can only
    // write to the branch it is checked out on.
    let cm = match cm
        .project_check(
            params.auth_project.as_deref(),
            branch.as_deref(),
            state.config.dev_mode(),
            &access,
            raw.as_ref().and_then(|v| v.get("latest_commit")?.as_str()),
        )
        .await
    {
        Ok(ProjectCheck::Serve(target)) => target,
        Ok(ProjectCheck::Missing) => {
            return (
                StatusCode::BAD_REQUEST,
                Json(json!({
                    "code": "BAD_REQUEST",
                    "message": "Missing required query parameter 'auth_project'",
                })),
            )
                .into_response();
        }
        Ok(ProjectCheck::OtherProject) => {
            tracing::debug!(
                "auth_project {:?} is not the configured cloudmap repo; proxying",
                params.auth_project
            );
            return proxy::forward(
                &state.client,
                &state.config.backend_url(),
                Request::from_parts(parts, axum::body::Body::from(bytes)),
                state.config.max_body_bytes,
            )
            .await;
        }
        Ok(ProjectCheck::OtherBranch) => {
            tracing::debug!(
                "branch {:?} is not the branch the cloudmap worktree is on; proxying",
                branch
            );
            return proxy::forward(
                &state.client,
                &state.config.backend_url(),
                Request::from_parts(parts, axum::body::Body::from(bytes)),
                state.config.max_body_bytes,
            )
            .await;
        }
        Err(e) => {
            tracing::error!("cloudmap worktree lookup failed: {}", e);
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({"code": "INTERNAL_ERROR", "message": format!("worktree: {e}")})),
            )
                .into_response();
        }
    };

    cm.keep_grant(&access).await;

    // Who to attribute the write to, from the header python's
    // `_get_author` documents. Read before `parts` is consumed by the
    // rebuild below; the value is stored verbatim ("Name <email>", a
    // bare name, or a bare email — python doesn't constrain it either).
    let author = parts
        .headers
        .get("x-unfurl-user")
        .and_then(|v| v.to_str().ok())
        .map(str::to_string);

    // Validate only what this handler is going to apply itself.
    let req = Request::from_parts(parts, axum::body::Body::from(bytes));
    let body =
        match ValidatedJson::<unfurl_types::PostCloudmapRequest>::from_request(req, &state).await {
            Ok(ValidatedJson(body)) => body,
            Err(rejection) => return rejection,
        };
    if ordinary_submission {
        if let Err(err) = default_submitted_file(&cm, &body).await {
            return err.into_response();
        }
    }
    match post_cloudmap_apply(&cm, body, author, &access).await {
        Ok(response) => response.into_response(),
        Err(err) => err.into_response(),
    }
}

/// `cm`'s checkout given `cloudmap.yaml` as its default file, for a
/// `submit=true` write its project's reads don't combine for, naming no
/// file: where it has none to put a new record in, as one with no cloudmap
/// file yet, or a submission's, which a fresh scan picks as the first by
/// name. A record a file holds is still written there.
async fn default_submitted_file(
    cm: &CloudMapState,
    body: &unfurl_types::PostCloudmapRequest,
) -> Result<(), ApiError> {
    if body
        .cloudmap_path
        .as_deref()
        .is_some_and(|p| !p.trim().is_empty())
    {
        return Ok(());
    }
    let failed = |e: unfurl_git_sync::Error| WriteError::Internal(format!("default file: {e}"));
    let worktree = cm.synced().get_worktree().await.map_err(failed)?;
    let submitted = |f: &str| f.starts_with(ACCEPTED_ROOT) || f.starts_with(OVERLAY_ROOT);
    if worktree.default_file_path.as_deref().is_none_or(submitted) {
        cm.synced()
            .set_default_file_path(Some(SUBMITTED_FILE))
            .await
            .map_err(failed)?;
    }
    Ok(())
}

/// The local write itself, split out so [`post_cloudmap_local`] can own the
/// auth_project checks and the raw request needed to proxy past them.
async fn post_cloudmap_apply(
    cm: &CloudMapState,
    body: unfurl_types::PostCloudmapRequest,
    author: Option<String>,
    access: &RequestAccess,
) -> Result<Json<Value>, ApiError> {
    // Reject unknown top-level keys (sections or envelope) the same
    // way the Python handler does — they end up in the typed
    // request's `additional_properties` bag because oas3-gen reflects
    // the Pydantic `extra="allow"` config as a flatten'd HashMap, and
    // serde otherwise drops them silently.
    if let Some(unknown) = body.additional_properties.keys().next() {
        return Err(WriteError::BadRequest(format!("unknown section {unknown:?}")).into());
    }
    // Without `commit: true` the Rust handler only stages records to the
    // SyncedRepo's database (in-flight, `commit_id IS NULL`), so the reported
    // `commit` is just the unchanged HEAD; they're committed in the
    // background unless `commit: false`. `commit: true` has this handler
    // flush them to disk and commit before responding. Either way we return
    // the largest `version` the CRUD
    // calls stamped during this batch as `queueid`: the client can echo it back
    // as `unfurl.server.version` on the next request to gate the
    // optimistic-concurrency check. Versions are monotonic per worktree, so the
    // last write's version is also the largest.
    let atomic = body.atomic.unwrap_or(true);
    // Not scoped to `cloudmap_path`: `commit_repository` commits every file with
    // staged records, which may be more than the one this request named.
    let commit_msg = body
        .commit_msg
        .clone()
        .unwrap_or_else(|| DEFAULT_COMMIT_MESSAGE.to_string());

    // Repository-level optimistic concurrency, mirroring the python handler:
    // refuse the write if the repository has moved since the commit the client
    // last saw, unless only by commits this process made, whose writes the
    // per-record `unfurl.server.{version,commit}` check already covered.
    // Skipped when either side has nothing to compare, same as there.
    let head = cm
        .head_commit()
        .await
        .map_err(|e| WriteError::Internal(format!("head_commit: {e}")))?;
    let head = match (body.latest_commit.as_deref(), head) {
        // moved only by this process's own commits, whose writes passed
        // their records' checks
        (Some(expected), Some(actual)) if expected != actual => {
            match cm.moved_here(expected, &actual).await {
                Some(head) => Some(head),
                None => {
                    let body = unfurl_types::ConflictBody {
                        code: "CONFLICT".into(),
                        message: format!(
                            "cloudmap has changed since latest_commit {expected}, \
                             current revision is {actual}"
                        ),
                        ..Default::default()
                    };
                    return Err(ApiError {
                        status: StatusCode::CONFLICT,
                        body: conflict_json(&body),
                    });
                }
            }
        }
        (_, head) => head,
    };

    let options = WriteOptions {
        atomic,
        commit: body.commit,
        commit_msg,
        author,
    };
    write_and_respond(cm, Writes::Body(Box::new(body)), options, access, head).await
}

/// `req`, a `POST /cloudmap?submit=true` of `project` that's a submission
/// (docs/overlay-branches.md §3), written to the submissions cloudmap
/// `target`.
async fn submit(
    state: &AppState,
    target: &CloudMapState,
    project: &str,
    req: Request<axum::body::Body>,
    access: &RequestAccess,
) -> Response {
    let author = request_author(&req);
    let body =
        match ValidatedJson::<unfurl_types::PostCloudmapRequest>::from_request(req, state).await {
            Ok(ValidatedJson(body)) => body,
            Err(rejection) => return rejection,
        };
    let cloud_server = state.config.cloud_server.as_str();
    // the submitter's credentials are its own project's, not the shared
    // cloudmap's to push with (docs/overlay-branches.md D7)
    let access = RequestAccess {
        credentials: None,
        ..access.clone()
    };
    match post_submission(target, project, body, author, &access, cloud_server).await {
        Ok(response) => response.into_response(),
        Err(err) => err.into_response(),
    }
}

/// Who a write is attributed to, from the header python's `_get_author`
/// documents, stored verbatim.
fn request_author<B>(req: &Request<B>) -> Option<String> {
    req.headers()
        .get("x-unfurl-user")
        .and_then(|v| v.to_str().ok())
        .map(str::to_string)
}

/// `project`'s records in `body` written to the submissions cloudmap
/// `target`: those in its namespace to main, the rest to its overlay
/// branch, in one batch.
async fn post_submission(
    target: &CloudMapState,
    project: &str,
    body: unfurl_types::PostCloudmapRequest,
    author: Option<String>,
    access: &RequestAccess,
    cloud_server: &str,
) -> Result<Json<Value>, ApiError> {
    if let Some(unknown) = body.additional_properties.keys().next() {
        return Err(WriteError::BadRequest(format!("unknown section {unknown:?}")).into());
    }
    let project = project.trim_matches('/');
    let file = body
        .cloudmap_path
        .as_deref()
        .map(str::trim)
        .filter(|p| !p.is_empty())
        .unwrap_or(SUBMITTED_FILE)
        .to_string();
    if !relative(project) || !relative(&file) {
        let message = "a submission's project and cloudmap_path are relative paths \
                       with no empty, . or .. segment";
        return Err(WriteError::BadRequest(message.into()).into());
    }
    // its overlay's prefix would hold every other project's under it
    if crate::submit::namespace(project).is_none() {
        let message = format!("a submission's project needs a namespace: {project:?}");
        return Err(WriteError::BadRequest(message).into());
    }
    let options = WriteOptions {
        atomic: body.atomic.unwrap_or(true),
        commit: body.commit,
        commit_msg: body
            .commit_msg
            .clone()
            .unwrap_or_else(|| DEFAULT_COMMIT_MESSAGE.to_string()),
        author,
    };
    let head = target
        .head_commit()
        .await
        .map_err(|e| WriteError::Internal(format!("head_commit: {e}")))?;
    let split = Split {
        main: target.synced(),
        project,
        file: &file,
        server: crate::submit::cloud_server(cloud_server),
    };
    let ops = split.ops(body_records(body)?).await?;
    write_and_respond(target, Writes::Ops(ops), options, access, head).await
}

/// The file a submission writes, under its project's directories, where
/// the request names none.
const SUBMITTED_FILE: &str = "cloudmap.yaml";

/// Why `submit=true` with a body naming a branch is refused.
const SUBMIT_WITH_A_BRANCH: &str = "submit=true can't name a branch: a submission is \
    written where a read naming no branch reads";

/// The directory every overlay's prefix is under.
pub(crate) const OVERLAY_ROOT: &str = "submitted_by/";

/// Where a submission's accepted records go that main doesn't hold.
const ACCEPTED_ROOT: &str = "accepted_from/";

/// Commit the drafts of `handle`'s overlay branches, which its writes under
/// their prefixes land in, onto each branch's commit: whether any made a
/// commit, which a push of its checkout then pushes.
pub(crate) async fn commit_overlays(
    handle: &SyncedRepo,
    message: &str,
) -> Result<bool, unfurl_git_sync::Error> {
    let filter = WorktreeFilter {
        origin: Some(handle.get_worktree().await?.origin),
        branch: None,
        ids: None,
    };
    let mut committed = false;
    for worktree in handle.worktrees(&filter).await? {
        let prefix = worktree.owned_prefix.as_deref().unwrap_or_default();
        if prefix.starts_with(OVERLAY_ROOT) {
            committed |= handle
                .commit_branch(&worktree.branch, message)
                .await?
                .is_some();
        }
    }
    Ok(committed)
}

/// A submitted record, its value's object, and whether it's accepted.
struct Submitted {
    record: BodyRecord,
    map: Map<String, Value>,
    accepted: bool,
}

/// A submission's split of its records (docs/overlay-branches.md §3.2,
/// §3.3).
struct Split<'a> {
    /// The submissions cloudmap's main.
    main: &'a SyncedRepo,
    project: &'a str,
    /// The file it writes under `accepted_from/<project>/` and its overlay's
    /// prefix.
    file: &'a str,
    /// Where the cloud server's projects are; with none, no key is in a
    /// namespace.
    server: Option<crate::submit::CloudServer<'a>>,
}

impl Split<'_> {
    /// Whether `record`, whose value is `map`, is in the project's
    /// namespace on the cloud server: its key and every alias it's found
    /// by.
    fn accepted(&self, record: &BodyRecord, map: &Map<String, Value>) -> bool {
        let (Some(server), Some(namespace)) =
            (&self.server, crate::submit::namespace(self.project))
        else {
            return false;
        };
        let inside =
            |key: &str| crate::submit::in_namespace(record.section, key, server, namespace);
        let json = Value::Object(map.clone());
        inside(&record.key)
            && crate::submit::aliases(record.path, &record.key, &json)
                .iter()
                .all(|alias| inside(alias))
    }

    /// `records` as batch operations on main, the overlay made for those
    /// that go to it. Refused as a whole where one isn't an object, uses
    /// `unfurl.server.if_exists` or `merge`, or deletes a record that
    /// neither main holds in the project's namespace nor its overlay holds.
    async fn ops(&self, records: Vec<BodyRecord>) -> Result<Ops, WriteError> {
        let records = records
            .into_iter()
            .map(|r| self.submitted(r))
            .collect::<Result<Vec<_>, _>>()?;
        let overlay = match records.iter().any(|r| !r.accepted) {
            true => Some(self.overlay().await?),
            false => None,
        };
        let mut ops = Ops {
            ops: Vec::new(),
            sections: Vec::new(),
        };
        let mut refused = Vec::new();
        for Submitted {
            record,
            mut map,
            accepted,
        } in records
        {
            let deleting = matches!(map.get("unfurl.server.deleted"), Some(Value::Bool(true)));
            let BodyRecord {
                section, path, key, ..
            } = record;
            let (rows, file) = match (accepted, overlay) {
                (false, Some(overlay)) => {
                    let rows = self.rows(path, &key, Some(overlay)).await?;
                    let file = self.overlay_file(&rows, deleting);
                    (rows, file)
                }
                _ => {
                    let rows = self.rows(path, &key, None).await?;
                    let file = self.main_file(&rows, deleting);
                    (rows, file)
                }
            };
            let Some(file) = file else {
                refused.push(format!("{section}/{key}"));
                continue;
            };
            drop_foreign_tokens(&mut map, rows.iter().find(|r| r.file_path == file));
            ops.ops.push(build_batch_op(
                section,
                path,
                key,
                Value::Object(map),
                Some(&file),
            )?);
            ops.sections.push(section);
        }
        if !refused.is_empty() {
            return Err(WriteError::BadRequest(format!(
                "can't submit the deletion of {}: a submission deletes only a record of \
                 the project's namespace or one it submitted",
                refused.join(", ")
            )));
        }
        Ok(ops)
    }

    /// `record`, an object with no `unfurl.server.if_exists` or `merge`,
    /// and whether it's accepted.
    fn submitted(&self, mut record: BodyRecord) -> Result<Submitted, WriteError> {
        let Value::Object(map) = std::mem::take(&mut record.value) else {
            return Err(WriteError::BadRequest(format!(
                "section {:?} key {:?}: value must be a JSON object",
                record.section, record.key
            )));
        };
        if map.contains_key("unfurl.server.if_exists") || map.contains_key("unfurl.server.merge") {
            return Err(WriteError::BadRequest(format!(
                "{}: unfurl.server.if_exists and unfurl.server.merge can't be submitted",
                record.key
            )));
        }
        let accepted = self.accepted(&record, &map);
        Ok(Submitted {
            record,
            map,
            accepted,
        })
    }

    /// The file a record in the namespace goes to: where main holds it
    /// outside an overlay's files, else under `accepted_from/<project>/`;
    /// none to delete one main doesn't hold.
    fn main_file(&self, rows: &[Record], deleting: bool) -> Option<String> {
        let held = rows.iter().find(|r| !r.file_path.starts_with(OVERLAY_ROOT));
        match (held, deleting) {
            (Some(r), _) => Some(r.file_path.clone()),
            (None, true) => None,
            (None, false) => Some(format!("{ACCEPTED_ROOT}{}/{}", self.project, self.file)),
        }
    }

    /// The file any other record goes to, under the overlay's prefix: its
    /// copy's, `rows` being the overlay's own, where it has one; none to
    /// delete one it doesn't.
    fn overlay_file(&self, rows: &[Record], deleting: bool) -> Option<String> {
        match (rows.first(), deleting) {
            (Some(r), _) => Some(r.file_path.clone()),
            (None, true) => None,
            (None, false) => Some(format!("{}/{}", overlay_branch(self.project), self.file)),
        }
    }

    /// `key`'s live rows in main's view, or with `overlay`, in its view
    /// under its prefix.
    async fn rows(
        &self,
        path: &str,
        key: &str,
        overlay: Option<i64>,
    ) -> Result<Vec<Record>, WriteError> {
        let mut query = RecordQuery::default().path(path).key(key);
        if let Some(overlay) = overlay {
            query = query.worktrees(WorktreeFilter {
                ids: Some(vec![overlay]),
                ..Default::default()
            });
        }
        let rows = self
            .main
            .find_records(&query)
            .await
            .map_err(|e| WriteError::Internal(format!("find_records: {e}")))?;
        let prefix = format!("{}/", overlay_branch(self.project));
        Ok(rows
            .into_iter()
            .filter(|r| !r.deleted && (overlay.is_none() || r.file_path.starts_with(&prefix)))
            .collect())
    }

    /// The worktree of the project's overlay branch, owning its prefix:
    /// forked from main and given it where there's none, or the fork has
    /// no prefix yet, as a creation that stopped half way leaves; a second
    /// request making it too finds it made. Refused where the branch owns
    /// another prefix.
    async fn overlay(&self) -> Result<i64, WriteError> {
        let branch = overlay_branch(self.project);
        let prefix = format!("{branch}/");
        let failed =
            |e: unfurl_git_sync::Error| WriteError::Internal(format!("overlay {branch}: {e}"));
        let found = self.on_branch(&branch).await?;
        if let Some(w) = found
            .iter()
            .find(|w| w.owned_prefix.as_ref() == Some(&prefix))
        {
            return Ok(w.id);
        }
        if let Some(other) = found.iter().find_map(|w| w.owned_prefix.as_deref()) {
            return Err(WriteError::Internal(format!(
                "overlay {branch} owns {other}, not {prefix}"
            )));
        }
        if found.is_empty() {
            let commit = self
                .main
                .get_worktree()
                .await
                .map_err(failed)?
                .commit_id
                .ok_or_else(|| {
                    WriteError::Internal("the submissions cloudmap has no commit".into())
                })?;
            match self.main.fork_branch(&branch, commit).await {
                Ok(_) | Err(unfurl_git_sync::Error::BranchExists { .. }) => {}
                Err(e) => return Err(failed(e)),
            }
        }
        self.main
            .set_owned_prefix(&branch, Some(&prefix))
            .await
            .map_err(failed)?;
        self.on_branch(&branch)
            .await?
            .into_iter()
            .find(|w| w.owned_prefix.as_ref() == Some(&prefix))
            .map(|w| w.id)
            .ok_or_else(|| WriteError::Internal(format!("overlay {branch} wasn't made")))
    }

    /// The worktrees of main's origin on `branch`.
    async fn on_branch(&self, branch: &str) -> Result<Vec<unfurl_git_sync::Worktree>, WriteError> {
        let failed = |e: unfurl_git_sync::Error| WriteError::Internal(format!("worktrees: {e}"));
        let origin = self.main.get_worktree().await.map_err(failed)?.origin;
        let filter = WorktreeFilter {
            origin: Some(origin),
            branch: Some(branch.to_string()),
            ids: None,
        };
        self.main.worktrees(&filter).await.map_err(failed)
    }
}

/// Drop `map`'s version and commit tokens where its `unfurl.server.id`
/// doesn't name `target`, the row in the file it's written to: the client
/// read it elsewhere, from another file or repository, whose versions mean
/// nothing there (docs/overlay-branches.md §3.5).
fn drop_foreign_tokens(map: &mut Map<String, Value>, target: Option<&Record>) {
    let Some(id) = map.get("unfurl.server.id").and_then(Value::as_i64) else {
        return;
    };
    if target.is_some_and(|r| r.id == id) {
        return;
    }
    map.remove("unfurl.server.version");
    map.remove("unfurl.server.commit");
}

/// How a `POST /cloudmap`'s writes are applied, committed and attributed.
struct WriteOptions {
    atomic: bool,
    /// Its `commit`: `true` commits in the request, `false` stages only,
    /// and none commits in the background.
    commit: Option<bool>,
    commit_msg: String,
    author: Option<String>,
}

/// Apply `writes` to `cm`'s checkout and commit them as `options` asks;
/// the response: where the repository is now, `head` if this didn't
/// commit, the records applied, and their conflicting copies.
async fn write_and_respond(
    cm: &CloudMapState,
    writes: Writes,
    options: WriteOptions,
    access: &RequestAccess,
    head: Option<String>,
) -> Result<Json<Value>, ApiError> {
    let WriteOptions {
        atomic,
        commit,
        commit_msg,
        author,
    } = options;
    // Attribute the batch in git-sync's `txn` table. One git commit
    // carries every batch staged since the last one, so without this the
    // author and per-request message of all but the committing request
    // would be lost; `commit_repository` reports the rows back in the
    // commit-message body.
    let meta = TxnMeta {
        author,
        message: Some(commit_msg.clone()),
    };

    let commit = match commit {
        Some(true) => Commit::Now(&commit_msg),
        Some(false) => Commit::Never,
        None => Commit::Later,
    };
    let (result, committed) = apply_and_commit(cm, writes, atomic, meta, commit, access).await?;
    // `commit` reports where the repository is now, matching the python
    // handlers: the commit just made, or the unchanged HEAD when this request
    // only staged records (the client's OCC token for staged writes is
    // `queueid`, not this).
    // `commit_repository` hands back the oid it just wrote; without a commit
    // HEAD is unchanged, so the value read for the check above still stands.
    let commit = committed.or(head);

    // Gathered after any commit, so a stamped conflict row reports the
    // commit that now carries the working tree's version rather than a
    // stale one.
    let touched: std::collections::HashSet<(String, String)> = result
        .applied
        .iter()
        .map(|r| (format!("/{}", r.section), r.key.clone()))
        .collect();
    let contested = conflict_groups(
        cm.inner.as_ref(),
        &RecordQuery::default(),
        None,
        Some(&touched),
    )
    .await
    .map_err(|e| {
        WriteError::Internal(match e {
            LocalError::NotFound(m)
            | LocalError::BadRequest(m)
            | LocalError::Unprocessable(m)
            | LocalError::Reset(m)
            | LocalError::Stale(m)
            | LocalError::Internal(m) => format!("conflict_groups: {m}"),
        })
    })?;

    // Emitted as raw JSON for the same reason the GET path does it: the
    // generated `CloudMapDocument` has required fields that a typed
    // round-trip would fill with defaults, and the two responses have to
    // carry the same shape.
    let mut body = serde_json::to_value(unfurl_types::PatchResponse {
        commit,
        queueid: result.last_version,
        applied: Some(result.applied),
        conflicts: None,
        deleted_ensembles: None,
    })
    .map_err(|e| WriteError::Internal(format!("serialize response: {e}")))?;
    if !contested.is_empty() {
        if let Some(object) = body.as_object_mut() {
            object.insert("conflicts".to_string(), Value::Array(contested));
        }
    }
    Ok(Json(body))
}

/// Proxy fallthrough for `POST /cloudmap` when `state.cloudmap` is
/// `None`. Forwards the request verbatim to the Python backend.
///
/// Registered in place of [`post_cloudmap_local`] at server startup
/// when no cloudmap repo is configured; see `main.rs` for the
/// branching.
pub async fn post_cloudmap_proxy(
    State(state): State<AppState>,
    req: Request<axum::body::Body>,
) -> Response {
    proxy::forward(
        &state.client,
        &state.config.backend_url(),
        req,
        state.config.max_body_bytes,
    )
    .await
}

/// Errors returned by [`post_cloudmap_local`]. `IntoResponse` maps
/// each variant to the appropriate HTTP status with a JSON body.
pub struct ApiError {
    status: StatusCode,
    body: Value,
}

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        (self.status, Json(self.body)).into_response()
    }
}

/// `body` as JSON: what a 409 of `POST /cloudmap` answers.
fn conflict_json(body: &unfurl_types::ConflictBody) -> Value {
    serde_json::to_value(body).unwrap_or_else(
        |e| json!({"code": "CONFLICT", "message": format!("unserializable conflict: {e}")}),
    )
}

impl From<WriteError> for ApiError {
    fn from(err: WriteError) -> Self {
        match err {
            WriteError::BadRequest(msg) => Self {
                status: StatusCode::BAD_REQUEST,
                body: json!({"code": "BAD_REQUEST", "message": msg}),
            },
            WriteError::Conflict(conflict) => {
                let Conflicted {
                    message,
                    section,
                    key,
                    actual,
                    applied,
                    failed,
                    commit,
                } = *conflict;
                let body = unfurl_types::ConflictBody {
                    code: "CONFLICT".into(),
                    message,
                    error: Some("conflict".into()),
                    section: Some(section),
                    key: Some(key),
                    actual,
                    applied: Some(applied),
                    failed: Some(failed),
                    commit,
                    ..Default::default()
                };
                Self {
                    status: StatusCode::CONFLICT,
                    body: conflict_json(&body),
                }
            }
            WriteError::Unprocessable(msg) => Self {
                status: StatusCode::UNPROCESSABLE_ENTITY,
                body: json!({"code": "VALIDATION_ERROR", "message": msg}),
            },
            WriteError::Internal(msg) => {
                tracing::error!("post_cloudmap error: {}", msg);
                Self {
                    status: StatusCode::INTERNAL_SERVER_ERROR,
                    body: json!({"code": "INTERNAL_ERROR", "message": msg}),
                }
            }
            WriteError::Busy(msg) => Self {
                status: StatusCode::SERVICE_UNAVAILABLE,
                body: json!({"code": "SERVICE_UNAVAILABLE", "message": msg}),
            },
        }
    }
}

/// A [`WriteError::Conflict`]'s records.
struct Conflicted {
    /// What the response says went wrong.
    message: String,
    /// First conflicting record's section (back-compat with the
    /// pre-batch response shape).
    section: String,
    /// First conflicting record's key.
    key: String,
    /// First conflicting record's server-side ``commit_id``.
    actual: Option<String>,
    /// All records that committed before the failure (atomic mode
    /// always rolls back, so this is empty there). Non-atomic
    /// mode populates this with everything that landed.
    applied: Vec<unfurl_types::PatchResponseAppliedRecord>,
    /// All records that did not commit. In atomic mode this is the
    /// single record that triggered the rollback; in non-atomic
    /// mode this is every record skipped.
    failed: Vec<unfurl_types::FailedRecord>,
    /// The git commit of `applied`, for a request that asked for one.
    commit: Option<String>,
}

enum WriteError {
    BadRequest(String),
    /// A record fails git-sync's `validate_record` -- 422, as APIFlask
    /// answers on the python side.
    Unprocessable(String),
    Conflict(Box<Conflicted>),
    Internal(String),
    /// Another holds the checkout's git lock -- 503, to retry.
    Busy(String),
}

/// Result of applying a CloudMapDocument body via [`apply_writes`].
struct WriteOutcome {
    last_version: Option<i64>,
    applied: Vec<unfurl_types::PatchResponseAppliedRecord>,
}

/// [`apply_writes`], scheduling a commit of what it wrote when `later`.
async fn stage(
    cm: &CloudMapState,
    writes: Writes,
    atomic: bool,
    meta: TxnMeta,
    later: bool,
) -> Result<WriteOutcome, WriteError> {
    let applied = apply_writes(cm, writes, atomic, meta).await;
    // a non-atomic write some of whose records failed wrote the rest
    let landed = match &applied {
        Ok(outcome) => !outcome.applied.is_empty(),
        Err(WriteError::Conflict(conflict)) => !conflict.applied.is_empty(),
        Err(_) => false,
    };
    if landed && later {
        cm.commit_later().await;
    }
    applied
}

/// What a `POST /cloudmap` asks for its writes.
enum Commit<'a> {
    /// `commit: true`: committed in the request, with this message.
    Now(&'a str),
    /// No `commit`: committed in the background.
    Later,
    /// `commit: false`: staged, for another commit to take.
    Never,
}

/// [`apply_writes`], then the commit `commit` asks for: one in the request
/// holding the checkout's git lock across both, refused before anything is
/// applied if another holds it, or one scheduled for later.
async fn apply_and_commit(
    cm: &CloudMapState,
    writes: Writes,
    atomic: bool,
    meta: TxnMeta,
    commit: Commit<'_>,
    access: &RequestAccess,
) -> Result<(WriteOutcome, Option<String>), WriteError> {
    let message = match commit {
        Commit::Now(message) => message,
        Commit::Later => return Ok((stage(cm, writes, atomic, meta, true).await?, None)),
        Commit::Never => return Ok((stage(cm, writes, atomic, meta, false).await?, None)),
    };
    // before the git lock, in the order a pull or push takes them
    let held = cm
        .hold_checkout(cm.commit_wait)
        .await
        .map_err(WriteError::Busy)?;
    let lock = cm
        .lock_git(cm.commit_wait)
        .await
        .map_err(WriteError::Busy)?;
    let applied = apply_writes(cm, writes, atomic, meta).await;
    // A body carrying no records is legitimate here — it means "commit whatever
    // is already staged". `commit_repository` is itself a no-op returning None
    // when nothing is dirty, so there's no separate emptiness check to make.
    // a non-atomic write commits what it applied, though some records failed
    let landed = match &applied {
        Ok(_) => true,
        Err(WriteError::Conflict(conflict)) => !conflict.applied.is_empty(),
        Err(_) => false,
    };
    let committed = match landed {
        true => cm
            .commit(message)
            .await
            .map_err(|e| WriteError::Internal(format!("commit_repository: {e}"))),
        false => Ok(None),
    };
    if let Ok(Some(commit)) = &committed {
        // pushed in the background, after this has answered
        cm.committed(commit, access).await;
    }
    gitlock::release(lock).await;
    drop(held);
    let committed = committed?;
    match applied {
        Ok(applied) => Ok((applied, committed)),
        Err(WriteError::Conflict(mut conflict)) => {
            conflict.commit = committed;
            Err(WriteError::Conflict(conflict))
        }
        Err(e) => Err(e),
    }
}

/// Convert each section of the request body into [`BatchOp`]s, dispatch
/// to [`SyncedRepo::apply_batch`], then map the outcome → either a
/// success [`WriteOutcome`] or a [`WriteError::Conflict`] carrying the
/// per-record applied/failed lists.
async fn apply_writes(
    cm: &CloudMapState,
    writes: Writes,
    atomic: bool,
    meta: TxnMeta,
) -> Result<WriteOutcome, WriteError> {
    let synced = cm.inner.as_ref();
    let ops = match writes {
        Writes::Body(body) => body_ops(synced, *body).await?,
        Writes::Ops(ops) => ops,
    };
    apply_ops(synced, ops, atomic, meta).await
}

/// What a `POST /cloudmap` writes: its body's records, or the batch
/// operations a submission makes of them.
enum Writes {
    Body(Box<unfurl_types::PostCloudmapRequest>),
    Ops(Ops),
}

/// Batch operations, each with its record's section.
struct Ops {
    ops: Vec<BatchOp>,
    sections: Vec<&'static str>,
}

/// `body`'s records as batch operations, each to the file `cloudmap_path`
/// names, or git-sync resolves.
async fn body_ops(
    synced: &SyncedRepo,
    body: unfurl_types::PostCloudmapRequest,
) -> Result<Ops, WriteError> {
    // A request naming a `cloudmap_path` writes to that file; without one, git-sync
    // resolves the file per record (see `build_batch_op`).
    let file_path = body
        .cloudmap_path
        .as_deref()
        .map(str::trim)
        .filter(|p| !p.is_empty())
        .map(str::to_string);
    let file_path = file_path.as_deref();
    let mut ops = Ops {
        ops: Vec::new(),
        sections: Vec::new(),
    };
    for BodyRecord {
        section,
        path,
        key,
        value,
    } in body_records(body)?
    {
        let Some(value) = resolve_conditional_write(synced, path, &key, value, file_path).await?
        else {
            continue;
        };
        ops.ops
            .push(build_batch_op(section, path, key, value, file_path)?);
        ops.sections.push(section);
    }
    Ok(ops)
}

/// A record of a `POST /cloudmap` body.
struct BodyRecord {
    section: &'static str,
    /// Its section's JSON pointer, e.g. `/repositories`.
    path: &'static str,
    key: String,
    value: Value,
}

/// `body`'s records, section by section in a fixed order, so a batch is
/// the same across requests.
fn body_records(body: unfurl_types::PostCloudmapRequest) -> Result<Vec<BodyRecord>, WriteError> {
    let mut records = Vec::new();
    // a generic function over the sections' record types would need their
    // `Serialize` bound spelled per section; a macro is simpler
    macro_rules! collect {
        ($field:expr, $section:literal, $path:literal) => {
            for (key, record) in $field.into_iter().flatten() {
                let value = serde_json::to_value(&record).map_err(|e| {
                    WriteError::Internal(format!(
                        "section {:?} key {:?}: serialize record: {e}",
                        $section, key
                    ))
                })?;
                records.push(BodyRecord {
                    section: $section,
                    path: $path,
                    key,
                    value,
                });
            }
        };
    }
    collect!(body.repositories, "repositories", "/repositories");
    collect!(body.artifacts, "artifacts", "/artifacts");
    collect!(body.components, "components", "/components");
    collect!(body.services, "services", "/services");
    collect!(body.instantiations, "instantiations", "/instantiations");
    collect!(body.types, "types", "/types");
    Ok(records)
}

/// Apply `ops` to `synced` in one batch: the records applied, each with
/// the branch it landed in where not `synced`'s, or a conflict.
async fn apply_ops(
    synced: &SyncedRepo,
    Ops { ops, sections }: Ops,
    atomic: bool,
    meta: TxnMeta,
) -> Result<WriteOutcome, WriteError> {
    if ops.is_empty() {
        return Ok(WriteOutcome {
            last_version: None,
            applied: Vec::new(),
        });
    }

    let outcome = synced
        .apply_batch_checked(ops, atomic, Some(meta))
        .await
        .map_err(|e| match e {
            invalid @ unfurl_git_sync::Error::Invalid { .. } => {
                WriteError::Unprocessable(invalid.to_string())
            }
            other => WriteError::Internal(format!("apply_batch: {other}")),
        })?;

    let branches = landed_branches(synced, &outcome).await?;
    let applied: Vec<unfurl_types::PatchResponseAppliedRecord> = outcome
        .applied
        .iter()
        .map(|a| {
            let section = sections.get(a.index).copied().unwrap_or("");
            unfurl_types::PatchResponseAppliedRecord {
                section: section.to_string(),
                key: a.key.clone(),
                version: a.outcome.version,
                branch: branches.get(&a.outcome.worktree_id).cloned(),
            }
        })
        .collect();

    if !outcome.failed.is_empty() {
        // Take the first failure as the canonical conflict identity
        // (matches the existing CloudMapProxyConflict's section/key
        // contract) but include the full `failed` list for callers
        // that want to handle non-atomic mode.
        let primary = &outcome.failed[0];
        let primary_section = sections
            .get(primary.index)
            .copied()
            .unwrap_or("")
            .to_string();
        let mut failed_records: Vec<unfurl_types::FailedRecord> =
            Vec::with_capacity(outcome.failed.len());
        let mut primary_actual: Option<String> = None;
        for f in &outcome.failed {
            let section = sections.get(f.index).copied().unwrap_or("").to_string();
            let (kind, actual) = classify_failure(&f.error);
            if std::ptr::eq(f, primary) {
                primary_actual.clone_from(&actual);
            }
            failed_records.push(unfurl_types::FailedRecord {
                section,
                key: f.key.clone(),
                actual,
                error: kind,
            });
        }
        // a key in two files says which; the rest, that a record moved on
        let message = match &primary.error {
            ambiguous @ unfurl_git_sync::Error::Ambiguous { .. } => ambiguous.to_string(),
            _ => "a record changed since latest_commit".to_string(),
        };
        return Err(WriteError::Conflict(Box::new(Conflicted {
            message,
            section: primary_section,
            key: primary.key.clone(),
            actual: primary_actual,
            applied,
            failed: failed_records,
            commit: None,
        })));
    }

    Ok(WriteOutcome {
        last_version: outcome.last_version,
        applied,
    })
}

/// The branch of each worktree other than `synced`'s that a write of
/// `outcome` landed in: an overlay owning its file.
async fn landed_branches(
    synced: &SyncedRepo,
    outcome: &unfurl_git_sync::BatchOutcome,
) -> Result<HashMap<i64, String>, WriteError> {
    let mut ids: Vec<i64> = outcome
        .applied
        .iter()
        .map(|a| a.outcome.worktree_id)
        .filter(|id| *id != synced.worktree_id())
        .collect();
    ids.sort_unstable();
    ids.dedup();
    if ids.is_empty() {
        return Ok(HashMap::new());
    }
    let filter = WorktreeFilter {
        ids: Some(ids),
        ..Default::default()
    };
    let found = synced
        .worktrees(&filter)
        .await
        .map_err(|e| WriteError::Internal(format!("worktrees: {e}")))?;
    Ok(found.into_iter().map(|w| (w.id, w.branch)).collect())
}

/// Applies the `unfurl.server.{if_exists,merge}` markers, which need the
/// record's current value. Returns `None` to skip the record, otherwise the
/// value to write.
///
/// Unless the client sent its own OCC token, the write is gated on the
/// version read here, so a record changed or deleted in between fails as a
/// conflict instead of being overwritten.
async fn resolve_conditional_write(
    synced: &SyncedRepo,
    path: &str,
    key: &str,
    value: Value,
    file_path: Option<&str>,
) -> Result<Option<Value>, WriteError> {
    let Value::Object(mut map) = value else {
        return Ok(Some(value));
    };
    let if_exists = matches!(
        map.remove("unfurl.server.if_exists"),
        Some(Value::Bool(true))
    );
    let deletes = merge_deletes(key, map.remove("unfurl.server.merge"))?;
    let merge = deletes.is_some();
    if !if_exists && !merge {
        return Ok(Some(Value::Object(map)));
    }
    let existing = synced
        .find_records(&{
            let mut query = RecordQuery::default().path(path).key(key);
            query.file_path = file_path.map(str::to_string);
            query
        })
        .await
        .map_err(|e| WriteError::Internal(format!("find_records: {e}")))?
        .into_iter()
        .next();
    let Some(existing) = existing else {
        if if_exists {
            return Ok(None);
        }
        let mut created = Value::Object(map);
        for pointer in deletes.iter().flatten() {
            delete_pointer(&mut created, pointer);
        }
        return Ok(Some(created));
    };
    if !map.contains_key("unfurl.server.commit") && !map.contains_key("unfurl.server.version") {
        map.insert(
            "unfurl.server.version".to_string(),
            Value::from(existing.version),
        );
    }
    let deleting = matches!(map.get("unfurl.server.deleted"), Some(Value::Bool(true)));
    if merge && !deleting {
        let mut merged = existing.json;
        merge_json(&mut merged, Value::Object(map));
        for pointer in deletes.iter().flatten() {
            delete_pointer(&mut merged, pointer);
        }
        return Ok(Some(merged));
    }
    Ok(Some(Value::Object(map)))
}

/// Parses an `unfurl.server.merge` value: `None` when the record isn't
/// merged, otherwise the JSON pointers of the fields its `delete` directive
/// removes (a field name is a pointer without the leading `/`).
fn merge_deletes(key: &str, directive: Option<Value>) -> Result<Option<Vec<String>>, WriteError> {
    let bad = |msg: &str| WriteError::BadRequest(format!("{key}: {msg}"));
    let mut directive = match directive {
        None | Some(Value::Bool(false)) => return Ok(None),
        Some(Value::Bool(true)) => return Ok(Some(Vec::new())),
        Some(Value::Object(directive)) => directive,
        Some(_) => return Err(bad("unfurl.server.merge must be true or an object")),
    };
    let fields = match directive.remove("delete") {
        None => Vec::new(),
        Some(Value::Array(fields)) => fields,
        Some(_) => return Err(bad("unfurl.server.merge delete must be a list of strings")),
    };
    if let Some(unknown) = directive.keys().next() {
        return Err(bad(&format!(
            "unknown unfurl.server.merge directive {unknown:?}"
        )));
    }
    let mut pointers = Vec::with_capacity(fields.len());
    for field in fields {
        let Value::String(field) = field else {
            return Err(bad("unfurl.server.merge delete must be a list of strings"));
        };
        let pointer = if field.starts_with('/') {
            field
        } else {
            format!("/{field}")
        };
        if pointer.split('/').skip(1).any(str::is_empty) {
            return Err(bad(&format!("path {pointer:?} needs non-empty segments")));
        }
        pointers.push(pointer);
    }
    Ok(Some(pointers))
}

/// Removes the field at the JSON `pointer`, if there is one.
fn delete_pointer(value: &mut Value, pointer: &str) {
    let Some((parent, field)) = pointer.rsplit_once('/') else {
        return;
    };
    let field = field.replace("~1", "/").replace("~0", "~");
    if let Some(Value::Object(parent)) = value.pointer_mut(parent) {
        parent.remove(&field);
    }
}

/// Merges `patch` into `base`: objects are merged recursively, any other
/// value replaces the one in `base`.
fn merge_json(base: &mut Value, patch: Value) {
    match (base, patch) {
        (Value::Object(base), Value::Object(patch)) => {
            for (key, value) in patch {
                match base.get_mut(&key) {
                    Some(current) if current.is_object() && value.is_object() => {
                        merge_json(current, value);
                    }
                    _ => {
                        base.insert(key, value);
                    }
                }
            }
        }
        (base, patch) => *base = patch,
    }
}

/// Convert a single ``(section, path, key, value)`` triple into a
/// [`BatchOp`]. The OCC marker keys (``unfurl.server.{commit,version,
/// id}``) and the ``unfurl.server.{deleted,resolve}`` flags are popped
/// here so the JSON that goes into git-sync is the bare record
/// payload.
fn build_batch_op(
    section: &str,
    path: &'static str,
    key: String,
    value: Value,
    file_path: Option<&str>,
) -> Result<BatchOp, WriteError> {
    // `None` leaves git-sync to resolve the file: the existing record's file, then
    // (for upserts) the worktree's `default_file_path`. That's what a request without
    // `cloudmap_path` should keep doing.
    let file_path = file_path.map(str::to_string);
    match value {
        Value::Object(mut map) => {
            let commit_ref = pop_commit_ref(&mut map);
            let is_delete = matches!(map.remove("unfurl.server.deleted"), Some(Value::Bool(true)));
            // Settles any conflict on the record: the client has seen
            // the file's side in a GET and is choosing against it.
            // Absent means leave it standing, so a client that never
            // looked cannot discard the file's value by accident.
            let resolve = matches!(map.remove("unfurl.server.resolve"), Some(Value::Bool(true)));
            if is_delete {
                Ok(BatchOp::Delete {
                    file_path,
                    path: path.to_string(),
                    key,
                    expected: commit_ref,
                    resolve,
                })
            } else {
                Ok(BatchOp::Upsert {
                    file_path,
                    path: path.to_string(),
                    key,
                    json: Value::Object(map),
                    expected: commit_ref,
                    resolve,
                })
            }
        }
        other => Err(WriteError::BadRequest(format!(
            "section {section:?} key {key:?}: value must be a JSON object, got {other:?}"
        ))),
    }
}

fn classify_failure(err: &unfurl_git_sync::Error) -> (Option<String>, Option<String>) {
    use unfurl_git_sync::Error as E;
    match err {
        E::Conflict { actual, .. } => (Some("conflict".to_string()), actual.clone()),
        E::NotFound { .. } => (Some("not_found".to_string()), None),
        E::Ambiguous { .. } => (Some("ambiguous".to_string()), None),
        _ => (Some("error".to_string()), None),
    }
}

/// Run `commit` once more if it lost a race with an outside commit:
/// [`unfurl_git_sync::Error::HeadMoved`] means nothing was committed, and
/// `commit_repository` scans first, so the retry takes that commit in.
pub(crate) async fn retry_if_head_moved<T, F, Fut>(
    mut commit: F,
) -> Result<T, unfurl_git_sync::Error>
where
    F: FnMut() -> Fut,
    Fut: std::future::Future<Output = Result<T, unfurl_git_sync::Error>>,
{
    match commit().await {
        Err(unfurl_git_sync::Error::HeadMoved { .. }) => commit().await,
        other => other,
    }
}

#[cfg(test)]
mod tests {
    /// `--cloudmap-db-pool-size` is the Postgres pool's size.
    #[cfg(feature = "postgres")]
    #[test]
    fn the_pool_size_setting_sizes_the_postgres_pool() {
        use clap::Parser;
        let config =
            crate::config::Config::parse_from(["unfurl-server", "--cloudmap-db-pool-size", "7"]);
        let db = super::db_config("postgres://h/db", config.cloudmap_db_pool_size).unwrap();
        assert!(
            matches!(
                db,
                unfurl_git_sync::DbConfig::Postgres {
                    max_connections: Some(7),
                    ..
                }
            ),
            "{db:?}"
        );
    }

    use super::{
        branch_matches, delete_pointer, merge_deletes, merge_json, origin_matches,
        partition_copies, retry_if_head_moved,
    };

    /// A record of a file no commit holds is served with a null commit.
    #[tokio::test]
    async fn a_staged_files_record_has_no_commit() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let git = |args: &[&str]| {
            let out = std::process::Command::new("git")
                .args(args)
                .current_dir(tmp.path())
                .output()
                .expect("git");
            assert!(out.status.success(), "{out:?}");
        };
        git(&["init", "-q", "-b", "main"]);
        std::fs::write(
            tmp.path().join("cloudmap.yaml"),
            "apiVersion: unfurl/v1.0.0\nkind: CloudMap\nrepositories:\n  git://e.com/a.git:\n    path: a\n",
        )
        .expect("write");
        git(&["add", "cloudmap.yaml"]);
        let sync = unfurl_git_sync::SyncedRepo::open(
            tmp.path(),
            unfurl_git_sync::DbConfig::Sqlite {
                url: "sqlite::memory:".into(),
            },
            unfurl_git_sync::FormatRegistry::with_builtins(),
        )
        .await
        .expect("open");
        sync.update_from_working_dir(Default::default())
            .await
            .expect("scan");
        let records = sync.find_records(&Default::default()).await.expect("find");
        let document = super::records_to_document(records, None);
        let record = &document["repositories"]["git://e.com/a.git"];
        assert_eq!(
            record["unfurl.server.commit"],
            serde_json::Value::Null,
            "{document}"
        );
        assert_eq!(record["path"], "a");
    }

    fn row(worktree_id: i64, file: &str, version: i64, deleted: bool) -> unfurl_git_sync::Record {
        unfurl_git_sync::Record {
            id: 7,
            worktree_id,
            file_path: file.into(),
            path: "/repositories".into(),
            key: "k".into(),
            commit_id: None,
            json: serde_json::json!({"name": file}),
            deleted,
            version,
            conflict: None,
        }
    }

    /// `(file, deleted)` of each record.
    fn shape(records: &[unfurl_git_sync::Record]) -> Vec<(String, bool)> {
        records
            .iter()
            .map(|r| (r.file_path.clone(), r.deleted))
            .collect()
    }

    /// The same row seen in two worktrees is one record; two versions of
    /// it are copies, and `result` shows the first.
    #[test]
    fn the_same_row_in_two_worktrees_is_one_record() {
        let (kept, copies) =
            partition_copies(vec![row(1, "a", 5, false), row(2, "a", 5, false)], &[]);
        assert_eq!((kept.len(), copies.len()), (1, 0));
        let (kept, copies) =
            partition_copies(vec![row(1, "a", 5, false), row(2, "b", 6, false)], &[]);
        assert_eq!(shape(&kept), [("a".to_string(), false)]);
        assert_eq!(copies.len(), 2);
    }

    /// An incremental read's moved record shows live, with its tombstone
    /// in the file it left no copy.
    #[test]
    fn a_moved_record_shows_live() {
        let rows = vec![row(1, "a", 5, true), row(1, "b", 6, false)];
        let (kept, copies) = partition_copies(rows, &[]);
        assert_eq!(shape(&kept), [("b".to_string(), false)]);
        assert!(copies.is_empty());
    }

    #[test]
    fn a_requests_credentials_are_read_as_python_reads_them() {
        use super::request_credentials;
        use axum::http::HeaderMap;
        use serde_json::Value;
        let read = |headers: &HeaderMap, query: Option<&str>, body: Option<&Value>| {
            request_credentials(headers, query, body).map(|c| (c.user, c.secret))
        };
        let pair = |u: &str, s: &str| Some((u.to_string(), s.to_string()));
        let mut header = HeaderMap::new();
        header.insert(
            "x-git-credentials",
            crate::grants::credentials("u", "s:t").parse().unwrap(),
        );
        assert_eq!(read(&header, None, None), pair("u", "s:t"));
        let none = HeaderMap::new();
        assert_eq!(
            read(&none, Some("username=u&private_token=t"), None),
            pair("u", "t")
        );
        assert_eq!(
            read(&none, Some("username=u&password=p"), None),
            pair("u", "p")
        );
        let body = serde_json::json!({"username": "u", "private_token": "t"});
        assert_eq!(read(&none, None, Some(&body)), pair("u", "t"));
        assert_eq!(read(&none, Some("private_token=t"), None), None, "no user");
        assert_eq!(read(&none, None, None), None);
    }

    /// `$key` and `*` parse as `_parse_json_filter` reads them.
    #[test]
    fn key_and_wildcard_terms_parse() {
        use super::{parse_any, parse_json_filter};
        use unfurl_git_sync::{QueryOp, WILDCARD};
        let parsed = |expr: &str| parse_json_filter(expr).unwrap_or_else(|_| panic!("{expr}"));
        let key_term = |expr: &str| {
            let q = parsed(expr);
            assert!(q.record_key && q.tokens.is_empty(), "{expr}: {q:?}");
            (q.op, q.value)
        };
        assert_eq!(key_term("$key=1"), (QueryOp::Equals, "1".into()));
        assert_eq!(key_term(" $key ^=a%_"), (QueryOp::StartsWith, "a%_".into()));
        assert_eq!(key_term("$key!=x"), (QueryOp::NotEquals, "x".into()));
        assert_eq!(key_term("!$key^=x"), (QueryOp::NotStartsWith, "x".into()));
        assert_eq!(key_term(r#""$key"="a,b""#), (QueryOp::Equals, "a,b".into()));
        assert_eq!(key_term("$key=[a]"), (QueryOp::Equals, "[a]".into()));
        let member = parsed("/$key=x");
        assert!(
            !member.record_key && member.tokens == ["$key"],
            "{member:?}"
        );
        for bad in [
            "$key", "!$key", "!$key!=x", "$key<:T", "$key:>T", "/a/*=[1]", "/a/*<:T",
        ] {
            assert!(parse_json_filter(bad).is_err(), "{bad}");
        }
        let tokens = |expr: &str| parsed(expr).tokens;
        assert_eq!(tokens("/a/*/b=1"), ["a", WILDCARD, "b"]);
        assert_eq!(tokens(r#""/a/*/b"=1"#), ["a", "*", "b"]);
        assert_eq!(tokens("!/a/*"), ["a", WILDCARD]);
        assert_eq!(
            tokens(r#"/u/git:~1~1x~1*/b/a"\.*"#),
            ["u", "\\git://x/", "b", r#"\a"\."#]
        );
        assert_eq!(tokens(r#""/a/b*c/*d"=1"#), ["a", "b*c", "*d"]);
        for bad in [
            "/a/b*c=1",
            "/a/*b=1",
            "/a/**=1",
            "/x*=[1]",
            "/x*<:T",
            r#""/\\x"=1"#,
        ] {
            assert!(parse_json_filter(bad).is_err(), "{bad}");
        }
        let any = parse_any("$key^=a,/s/*=ahead").unwrap_or_else(|_| panic!("any"));
        assert!(
            any[0].record_key && any[1].tokens == ["s", WILDCARD],
            "{any:?}"
        );
    }

    #[test]
    fn a_request_with_any_credential_is_private() {
        use super::request_access;
        use axum::http::HeaderMap;
        let private = |query: &str| request_access(&HeaderMap::new(), Some(query), None).private;
        for query in [
            "username=u",
            "private_token=t",
            "password=p",
            "visibility=private",
        ] {
            assert!(private(query), "{query}");
        }
        for query in ["", "visibility=public", "branch=main"] {
            assert!(!private(query), "{query}");
        }
        let body = serde_json::json!({"username": "u"});
        assert!(request_access(&HeaderMap::new(), None, Some(&body)).private);
    }
    use std::sync::atomic::{AtomicUsize, Ordering};
    use unfurl_git_sync::Error;

    fn head_moved() -> Error {
        Error::HeadMoved {
            expected: Some("a".into()),
            found: Some("b".into()),
        }
    }

    #[tokio::test]
    async fn a_commit_that_lost_a_race_is_retried_once() {
        let calls = AtomicUsize::new(0);
        let result = retry_if_head_moved(|| async {
            match calls.fetch_add(1, Ordering::SeqCst) {
                0 => Err(head_moved()),
                _ => Ok("oid"),
            }
        })
        .await;
        assert_eq!(result.expect("the retry commits"), "oid");
        assert_eq!(calls.load(Ordering::SeqCst), 2);

        let calls = AtomicUsize::new(0);
        let result: Result<(), Error> = retry_if_head_moved(|| async {
            calls.fetch_add(1, Ordering::SeqCst);
            Err(head_moved())
        })
        .await;
        assert!(matches!(result, Err(Error::HeadMoved { .. })));
        assert_eq!(calls.load(Ordering::SeqCst), 2, "only one retry");
    }

    #[tokio::test]
    async fn other_commit_errors_are_not_retried() {
        let calls = AtomicUsize::new(0);
        let result: Result<(), Error> = retry_if_head_moved(|| async {
            calls.fetch_add(1, Ordering::SeqCst);
            Err(Error::Git("boom".into()))
        })
        .await;
        assert!(matches!(result, Err(Error::Git(_))));
        assert_eq!(calls.load(Ordering::SeqCst), 1);
    }
    use serde_json::json;

    #[test]
    fn merge_directive_deletes_fields() {
        let Ok(Some(deletes)) = merge_deletes(
            "k",
            Some(json!({"delete": ["moved_to", "/metadata/description", "/a~1b"]})),
        ) else {
            panic!("a valid directive");
        };
        assert_eq!(deletes, ["/moved_to", "/metadata/description", "/a~1b"]);
        let mut record = json!({
            "path": "p",
            "moved_to": "git://x",
            "a/b": 1,
            "metadata": {"description": "d", "title": "t"},
        });
        for pointer in &deletes {
            delete_pointer(&mut record, pointer);
        }
        assert_eq!(record, json!({"path": "p", "metadata": {"title": "t"}}));

        assert!(matches!(merge_deletes("k", None), Ok(None)));
        assert!(matches!(merge_deletes("k", Some(json!(true))), Ok(Some(d)) if d.is_empty()));
        for bad in [
            json!("yes"),
            json!({"remove": ["x"]}),
            json!({"delete": "x"}),
            json!({"delete": [1]}),
            json!({"delete": ["a//b"]}),
        ] {
            assert!(merge_deletes("k", Some(bad.clone())).is_err(), "{bad}");
        }
    }

    #[test]
    fn merge_json_merges_objects_recursively() {
        let mut base = json!({
            "path": "a/b",
            "metadata": {"description": "old", "topics": ["x"]},
            "protocols": ["https", "ssh"],
        });
        merge_json(
            &mut base,
            json!({"status": "deleted", "metadata": {"description": "new"}, "protocols": ["https"]}),
        );
        assert_eq!(
            base,
            json!({
                "path": "a/b",
                "status": "deleted",
                "metadata": {"description": "new", "topics": ["x"]},
                // arrays are replaced, not merged
                "protocols": ["https"],
            })
        );
    }

    #[test]
    fn branch_matches_either_spelling() {
        assert!(branch_matches("main", "main"));
        // A client may send the full ref; the worktree row holds the short name.
        assert!(branch_matches("main", "refs/heads/main"));
        assert!(branch_matches("refs/heads/main", "main"));
        assert!(branch_matches("feature/x", "feature/x"));
        // Surrounding whitespace comes from the query string, not the ref.
        assert!(branch_matches("main", " main "));
    }

    #[test]
    fn branch_rejects_other_refs() {
        assert!(!branch_matches("main", "master"));
        assert!(!branch_matches("main", "refs/heads/other"));
        // Not a prefix match: a longer name that starts the same is a different
        // branch.
        assert!(!branch_matches("main", "maintenance"));
        // A detached HEAD records "HEAD" and so matches no branch name.
        assert!(!branch_matches("HEAD", "main"));
    }

    const CLOUD: &str = "https://unfurl.cloud";

    /// `url`'s origin as the database records it.
    fn origin_of(url: &str) -> String {
        unfurl_git_sync::git::normalize_git_url_hard(url)
    }

    #[test]
    fn origin_matches_the_project_on_the_cloud_server() {
        for url in [
            "https://unfurl.cloud/onecommons/cloudmap.git",
            "ssh://git@unfurl.cloud/onecommons/cloudmap.git",
            "git@unfurl.cloud:onecommons/cloudmap.git",
        ] {
            assert!(
                origin_matches(&origin_of(url), CLOUD, "onecommons/cloudmap"),
                "{url}"
            );
        }
        let origin = origin_of("https://unfurl.cloud/onecommons/cloudmap.git");
        // `.git` optional, leading/trailing slashes ignored
        assert!(origin_matches(&origin, CLOUD, "onecommons/cloudmap.git"));
        assert!(origin_matches(&origin, CLOUD, "/onecommons/cloudmap/"));
        assert!(origin_matches(
            &origin,
            "https://unfurl.cloud/",
            "onecommons/cloudmap"
        ));
    }

    #[test]
    fn origin_rejects_other_projects() {
        let origin = origin_of("https://unfurl.cloud/onecommons/cloudmap.git");
        assert!(!origin_matches(&origin, CLOUD, "someone/else"));
        assert!(!origin_matches(&origin, CLOUD, ""));
        assert!(!origin_matches(&origin, CLOUD, "commons/cloudmap"));
        assert!(!origin_matches(&origin, CLOUD, "onecommons"));
        // a project whose path ends another's is a different project
        let nested = origin_of("https://unfurl.cloud/org/sub/proj.git");
        assert!(!origin_matches(&nested, CLOUD, "sub/proj"));
        assert!(origin_matches(&nested, CLOUD, "org/sub/proj"));
        // and so is the same path on another server
        let elsewhere = origin_of("https://github.com/onecommons/cloudmap.git");
        assert!(!origin_matches(&elsewhere, CLOUD, "onecommons/cloudmap"));
        assert!(origin_matches(
            &elsewhere,
            "https://github.com",
            "onecommons/cloudmap"
        ));
    }

    #[test]
    fn origin_without_remote_matches_nothing() {
        // A worktree with no remote records its filesystem path, which is not
        // a project id. Serving such a checkout is what `--dev-mode` is for —
        // this function deliberately doesn't treat it as a wildcard, so a
        // strict deployment can't be talked into answering from it.
        assert!(!origin_matches(
            "/tmp/some/checkout",
            CLOUD,
            "onecommons/cloudmap"
        ));
        assert!(!origin_matches(
            "/tmp/some/checkout",
            CLOUD,
            "anything/at-all"
        ));
    }
}
