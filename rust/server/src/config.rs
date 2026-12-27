// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! CLI arguments and configuration from environment variables.

use clap::Parser;
use http::HeaderValue;
use tower_http::cors::{AllowOrigin, Any, CorsLayer};

/// `--cloud-server`'s default.
pub const DEFAULT_CLOUD_SERVER: &str = "https://unfurl.cloud";

/// Rust HTTP proxy server for unfurl.
///
/// Sits in front of the Python (waitress) backend, adding Redis cache
/// look-ups for GET /export and GET /types, and enqueuing POST write
/// operations to a Redis list.
/// The smallest thing whose refusal aborts the startup scan. See
/// [`Config::scan_abort_level`].
///
/// Named for the unit that trips it, not for a severity: `record` is
/// stricter than `file` because one refused record is a smaller thing to
/// trip on. An `error`/`fatal` pair would have read the other way round.
///
/// Only aborting is affected -- every record is validated at every level.
#[derive(Debug, Clone, Copy, PartialEq, Eq, clap::ValueEnum)]
pub enum ScanAbortLevel {
    /// Nothing stops startup: report what was found and serve.
    Report,
    /// A whole file being skipped stops startup -- sections of the index
    /// would be silently missing.
    File,
    /// One refused record is enough to stop startup, for a deployment that
    /// would rather not serve an index it knows is incomplete.
    Record,
}

impl ScanAbortLevel {
    /// Whether a scan that found this much should stop the server coming
    /// up.
    pub fn aborts(&self, fatal: usize, refused: usize) -> bool {
        match self {
            Self::Report => false,
            Self::File => fatal > 0,
            Self::Record => fatal > 0 || refused > 0,
        }
    }
}

impl std::fmt::Display for ScanAbortLevel {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            Self::Report => "report",
            Self::File => "file",
            Self::Record => "record",
        })
    }
}

/// How log events are rendered. See [`Config::log_style`].
#[derive(Debug, Clone, Copy, PartialEq, Eq, clap::ValueEnum)]
pub enum LogStyle {
    /// Human-readable, one line per event.
    Text,
    /// One JSON object per event.
    Json,
}

impl LogStyle {
    /// The style to use, given what was asked for and where the log is
    /// going.
    ///
    /// Unasked, a log file or a redirected stderr is being read by
    /// something and a terminal by someone.
    pub fn resolve(asked: Option<Self>, has_log_file: bool, stderr_is_terminal: bool) -> Self {
        match asked {
            Some(format) => format,
            None if has_log_file || !stderr_is_terminal => Self::Json,
            None => Self::Text,
        }
    }
}

#[derive(Parser, Debug, Clone)]
#[command(version, about)]
pub struct Config {
    /// Host address to bind to.
    #[arg(long, env = "UNFURL_HOST", default_value = "127.0.0.1")]
    pub host: String,

    /// Port to listen on.
    #[arg(long, env = "UNFURL_PORT", default_value_t = 8080)]
    pub port: u16,

    /// URL of the Python backend (waitress).
    #[arg(long, env = "UNFURL_BACKEND_URL")]
    pub backend_url: Option<String>,

    /// Redis connection URL. When absent, falls back to CACHE_REDIS_HOST/PORT/PASSWORD/DB.
    #[arg(long, env = "CACHE_REDIS_URL")]
    pub redis_url: Option<String>,

    /// Redis host (used when CACHE_REDIS_URL is not set).
    #[arg(long, env = "CACHE_REDIS_HOST")]
    pub redis_host: Option<String>,

    /// Redis port (used when CACHE_REDIS_URL is not set).
    #[arg(long, env = "CACHE_REDIS_PORT", default_value_t = 6379)]
    pub redis_port: u16,

    /// Redis password (used when CACHE_REDIS_URL is not set).
    #[arg(long, env = "CACHE_REDIS_PASSWORD")]
    pub redis_password: Option<String>,

    /// Redis database number (used when CACHE_REDIS_URL is not set).
    #[arg(long, env = "CACHE_REDIS_DB", default_value_t = 0)]
    pub redis_db: u16,

    /// Key prefix used by flask-caching's RedisCache backend.
    #[arg(long, env = "CACHE_KEY_PREFIX", default_value = "ufsv::")]
    pub cache_key_prefix: String,

    /// The API secret clients authenticate with, as the Python server's
    /// `--secret`; empty for none.
    #[arg(long, env = "UNFURL_SERVE_SECRET", default_value = "")]
    pub secret: String,

    /// The file holding the key grants are encrypted with: 32 bytes, or
    /// their base64. Without it, queued writes store their credentials.
    #[arg(long, env = "UNFURL_GRANT_KEY_FILE")]
    pub grant_key_file: Option<String>,

    /// An inherited descriptor to read the grant key from, as from
    /// `--grant-key-file`, closed once read.
    #[arg(long, env = "UNFURL_GRANT_KEY_FD", conflicts_with = "grant_key_file")]
    pub grant_key_fd: Option<i32>,

    /// Days a grant lasts after the last request that brought its token.
    #[arg(long, env = "UNFURL_GRANT_TTL_DAYS", default_value_t = 30)]
    pub grant_ttl_days: u64,

    /// Timeout in seconds for proxied HTTP requests to the Python backend.
    /// 0 means no timeout. Default: 120 seconds.
    #[arg(long, env = "UNFURL_PROXY_TIMEOUT_SECS", default_value_t = 120)]
    pub proxy_timeout_secs: u64,

    /// Timeout in seconds for Redis operations (GET, SET, RPUSH, etc.).
    /// 0 means no timeout. Default: 5 seconds.
    #[arg(long, env = "UNFURL_REDIS_TIMEOUT_SECS", default_value_t = 5)]
    pub redis_timeout_secs: u64,

    /// Short git hash of the unfurl package (matches Python's get_package_digest()).
    /// Used together with the cached `last_commit` to compute ETags.
    #[arg(long, env = "UNFURL_PACKAGE_DIGEST", default_value = "")]
    pub package_digest: String,

    /// Maximum request body size in bytes for proxied and write requests.
    /// Default: 10 MiB (10485760 bytes).
    #[arg(long, env = "UNFURL_MAX_BODY_BYTES", default_value_t = 10 * 1024 * 1024)]
    pub max_body_bytes: usize,

    /// Batch window in seconds for consolidating PATCH requests to the same
    /// project.  Items enqueued within this window are merged before being
    /// forwarded to the backend.  0 disables batching (each item is forwarded
    /// individually).  Default: 3 seconds.
    #[arg(long, env = "UNFURL_BATCH_WINDOW_SECS", default_value_t = 3.0)]
    pub batch_window_secs: f64,

    /// Interval in seconds at which the batch worker polls the Redis
    /// ready set for projects whose batch window has expired.  Sets
    /// the floor on how soon a kicked drain runs and how often
    /// `/export` and `/types` wait-and-proxy paths re-check the queue.
    /// Default: 0.1 (100 ms).  Lower values reduce queued-write
    /// latency at the cost of Redis chatter.
    #[arg(long, env = "UNFURL_WORKER_POLL_INTERVAL_SECS", default_value_t = 0.1)]
    pub worker_poll_interval_secs: f64,

    /// How long a write-queue key lives, in seconds -- the counter, the
    /// `{new_commit},{queueid}` a batch records, and the
    /// `failed:{status}:{queueid}` sentinel alike.  Each only has to
    /// outlast clients still holding the commit it was written against.
    ///
    /// Without it these never expire: one key accumulates per commit
    /// ever written against, for the life of the project.  It must still
    /// outlast a slow batch by a wide margin -- a key that expires while
    /// its writes are in flight leaves `inc_queueid` reporting `error`
    /// for the next write, since a non-zero queueid with no key reads as
    /// a lost predecessor.  0 disables expiry.  Default: 1 day.
    #[arg(long, env = "UNFURL_QUEUE_KEY_TTL_SECS", default_value_t = 86400)]
    pub queue_key_ttl_secs: u64,

    /// How long a `GET /events` subscription is held open, in seconds.
    /// The cap is what stops a client whose queued write never settles --
    /// a dead worker, a sentinel never written -- from holding a
    /// connection indefinitely; it reconnects if it still cares.
    ///
    /// Defaults to `proxy_timeout_secs`' value rather than something
    /// longer: that is already how long the `/export` wait path will
    /// block on a queued write before giving up, so a write this
    /// outlived is one nothing else waits on either.  Its own knob
    /// because the two bound different things -- a subscription is idle
    /// by design, where a blocked proxy request is holding up work.
    ///
    /// A test harness must lower this.  A watch the batch has not
    /// reached holds its connection for the whole budget, so at the
    /// default a suite reports green and then hangs on the open socket.
    #[arg(long, env = "UNFURL_EVENTS_BUDGET_SECS", default_value_t = 120)]
    pub events_budget_secs: u64,

    /// How often a branch watch re-reads the head key, in milliseconds.
    ///
    /// Slower than the write-watch poll, which is fixed at 100ms because
    /// a client watching its own write is blocking a save. A branch watch
    /// reports someone else committing -- a human-scale event -- and an
    /// idle tab holds one continuously, so this is the interval that
    /// scales with tabs open rather than with writes made.
    #[arg(long, env = "UNFURL_BRANCH_POLL_INTERVAL_MS", default_value_t = 1000)]
    pub branch_poll_interval_ms: u64,

    /// How log events are rendered.
    ///
    /// `json` puts every field through a serializer, so a value holding a
    /// space or a newline -- a file name, a record key, a parser
    /// diagnostic -- cannot run into the next field or split one event
    /// across lines. `text` is the readable form for a terminal.
    ///
    /// Defaults to `text` when stderr is a terminal and `json` when it is
    /// not, which makes an interactive run readable and a redirected one
    /// machine-readable without being told.
    // Not `UNFURL_LOG_FORMAT`: python's means a `logging.Formatter`
    // format string (`unfurl/logs.py`), and `unfurl serve` hands this
    // process its environment -- clap would fail to parse it and the
    // server would not start.
    #[arg(long, env = "UNFURL_LOG_STYLE", value_enum)]
    pub log_style: Option<LogStyle>,

    /// Path to a working directory of a cloudmap git repo.
    /// When set together with `cloudmap_db_url`, GET /cloudmap is served
    /// using the `unfurl-git-sync` crate; otherwise it is proxied to the Python
    /// backend.
    #[arg(long, env = "UNFURL_CLOUDMAP_REPO")]
    pub cloudmap_repo: Option<String>,

    /// SQL database URL backing the cloudmap index. Accepts
    /// `sqlite::memory:`, `sqlite:///path/to.db`, or a Postgres URL
    /// (`postgres://...`). Required for the local cloudmap handler.
    #[arg(long, env = "UNFURL_CLOUDMAP_DB_URL")]
    pub cloudmap_db_url: Option<String>,

    /// The most connections the cloudmap database's pool opens, on
    /// Postgres; 20 when unset.
    #[arg(long, env = "UNFURL_CLOUDMAP_DB_POOL_SIZE")]
    pub cloudmap_db_pool_size: Option<u32>,

    /// With `cloudmap_db_url` and no `cloudmap_repo`: clone a checkout of
    /// every worktree the database tracks under this directory, or update
    /// the one there, at startup, and serve them all. The layout is python's
    /// server's for a request with no credentials, `public/<project>/<branch>`,
    /// so the two share checkouts; a private project, which can't be cloned
    /// there, is left to python. `unfurl serve` passes its `--clone-root`.
    #[arg(long, env = "UNFURL_CLONE_ROOT")]
    pub clone_root: Option<String>,

    /// URL of the Unfurl Cloud server a request's `auth_project` names a
    /// project on: a cloudmap read for it is answered from the worktree
    /// whose origin is `{cloud_server}/{auth_project}`. `unfurl serve`
    /// passes its own `--cloud-server`.
    #[arg(
        long,
        env = "UNFURL_CLOUD_SERVER",
        default_value = DEFAULT_CLOUD_SERVER
    )]
    pub cloud_server: String,

    /// Let the working tree win over every in-flight cloudmap edit on
    /// the startup scan: pending records are overwritten from disk and
    /// their conflicts dropped. And when the repository doesn't have the
    /// commit the database last saw (a new clone of a remote that never
    /// got it), rebuild from HEAD though that loses committed records,
    /// where the server would otherwise refuse to start.
    ///
    /// For an operator who has decided the checkout is authoritative,
    /// after resolving a divergence by hand. Startup-only on purpose —
    /// discarding in-flight edits is the sort of thing whoever starts
    /// the process decides, not a request.
    #[arg(long, env = "UNFURL_CLOUDMAP_FORCE")]
    pub cloudmap_force: bool,

    /// When the repository doesn't have the commit the database last saw,
    /// the records the commits since made are saved to a branch forked
    /// where they were made, `git-sync/recovered-<commit>`, to merge,
    /// instead of refusing to start. Startup-only, like `cloudmap_force`.
    #[arg(long, env = "UNFURL_CLOUDMAP_RECOVER")]
    pub cloudmap_recover: bool,

    /// Trust the own git config of the checkouts under `clone_root`, which
    /// python writes too: without it, git-sync ignores it, and the server's
    /// git commands override what could run a program or reach a credential
    /// and refuse a checkout that redirects git (`docs/credentials.md`
    /// §2.6). A configured `cloudmap_repo`, and a server serving a local
    /// path, are trusted anyway.
    #[arg(long, env = "UNFURL_TRUST_CHECKOUTS")]
    pub trust_checkouts: bool,

    /// How many seconds since a clone was last pulled a cached response
    /// made at its HEAD may be served for a request naming no
    /// `latest_commit`: python's setting, read the same way. 0 serves none,
    /// -1 any.
    #[arg(
        long,
        env = "CACHE_DEFAULT_PULL_TIMEOUT",
        default_value_t = 120,
        allow_negative_numbers = true
    )]
    pub pull_timeout: i64,

    /// The fewest seconds between two pushes of a cloudmap checkout's
    /// commits: a commit sooner after the last push waits for this, and
    /// is pushed with those made meanwhile.
    #[arg(
        long = "push-interval",
        env = "UNFURL_PUSH_INTERVAL",
        default_value_t = 60
    )]
    pub push_interval: u64,

    /// How many seconds a cloudmap write without ``commit`` waits to be
    /// committed, with those made meanwhile, then pushed; defaults to
    /// ``--push-interval``. Not in dev mode, which leaves them staged.
    #[arg(long = "commit-interval", env = "UNFURL_COMMIT_INTERVAL")]
    pub commit_interval: Option<u64>,

    /// With a clone root, a cloudmap repository a request naming no
    /// project reads, as `<project>[#branch]` (its default branch without
    /// one): cloned at startup like those the database tracks. Repeatable,
    /// or comma-separated in the environment. Without any, python's
    /// default, the public cloudmap on `main`.
    #[arg(
        long = "default-cloudmap",
        env = "UNFURL_DEFAULT_CLOUDMAPS",
        value_delimiter = ',',
        default_value = "onecommons/cloudmap#main"
    )]
    pub default_cloudmaps: Vec<String>,

    /// Serve whatever the index already holds instead of scanning the
    /// working tree at startup.
    ///
    /// For a persistent index kept current some other way, where the scan
    /// is a startup cost rather than the thing that populates it. Nothing
    /// else triggers a scan, so the index is then only as fresh as
    /// whoever last wrote it -- and with an in-memory database it stays
    /// empty, since the scan was the only thing that would have filled
    /// it.
    #[arg(long, env = "UNFURL_CLOUDMAP_SKIP_SCAN")]
    pub cloudmap_skip_scan: bool,

    /// How small a schema violation has to be before the startup scan of
    /// the cloudmap repo aborts instead of serving.
    ///
    /// Validation itself always runs -- this chooses what aborts, not
    /// whether records are checked. A refusal is data protection (an
    /// invalid record does not overwrite the row already indexed, and a
    /// malformed section is not read as a mass deletion), so there is no
    /// setting that turns it off.
    ///
    /// Startup-only, like `cloudmap_force`: turning a bad record pushed
    /// later into an outage is worse than serving an index that reports
    /// itself incomplete.
    #[arg(
        long,
        env = "UNFURL_SCAN_ABORT_LEVEL",
        default_value_t = ScanAbortLevel::Report,
        value_enum
    )]
    pub scan_abort_level: ScanAbortLevel,

    /// The local checkout this server was started on, if any.
    ///
    /// Reads python's `UNFURL_SERVE_PATH`, which `unfurl serve <path>` exports
    /// for its own use and passes down in this process's environment, so both
    /// servers decide "am I serving one checkout?" from the same value. Only
    /// its presence is used here — see [`Config::dev_mode`]; the path itself
    /// is python's business.
    #[arg(long = "local", env = "UNFURL_SERVE_PATH")]
    pub local: Option<String>,

    /// Origins allowed to make cross-origin requests, separated by
    /// whitespace or commas, or `*` for any origin.
    ///
    /// Reads python's `UNFURL_SERVE_CORS`. Unset or empty, it is
    /// `cloud_server`'s origin, the python server's fallback, so the two
    /// answer preflights identically however this one was started.
    #[arg(long = "cors-origins", env = "UNFURL_SERVE_CORS")]
    pub cors_origins: Option<String>,

    /// Run a one-off command instead of the server.
    #[command(subcommand)]
    pub command: Option<Command>,
}

/// One-off commands that run and exit instead of serving.
#[derive(clap::Subcommand, Debug, Clone)]
pub enum Command {
    /// Create the role and database `UNFURL_CLOUDMAP_DB_URL` names, or set
    /// the role's password if it exists, connected as an admin role.
    CreateDatabase(CreateDatabase),
}

/// Arguments of [`Command::CreateDatabase`], besides `cloudmap_db_url`.
#[derive(clap::Args, Clone)]
pub struct CreateDatabase {
    /// The password to give the role `UNFURL_CLOUDMAP_DB_URL` names.
    /// Without one, a new role gets none and an existing one keeps its own.
    #[arg(long, env = "PGPASSWORD", hide_env_values = true)]
    pub app_password: Option<String>,

    /// The role to connect as to create the role and database [default:
    /// PGUSER, or the OS user].
    #[arg(long, env = "UNFURL_DB_ADMIN_USER")]
    pub admin_user: Option<String>,

    /// The admin role's password, if the server asks for one.
    #[arg(long, env = "UNFURL_DB_ADMIN_PASSWORD", hide_env_values = true)]
    pub admin_password: Option<String>,

    /// The database to connect to as the admin role.
    #[arg(long, env = "UNFURL_DB_ADMIN_DATABASE", default_value = "postgres")]
    pub admin_database: String,
}

impl std::fmt::Debug for CreateDatabase {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("CreateDatabase")
            .field("admin_user", &self.admin_user)
            .field("admin_database", &self.admin_database)
            .finish_non_exhaustive()
    }
}

impl Config {
    /// Whether to serve the configured repositories directly, without checking
    /// a request's `auth_project` against them.
    ///
    /// True when the server was started on a local checkout, where there is
    /// one project and clients aren't expected to name it. This is the same
    /// predicate the python server applies (`serving_local_path`), read from
    /// the same variable so the two can't disagree — a local checkout usually
    /// has a remote configured, so the repository itself can't be used to
    /// infer this.
    ///
    /// A multi-tenant deployment must leave `UNFURL_SERVE_PATH` unset: it
    /// disables the check that keeps one project's requests from being
    /// answered out of another project's repository.
    pub fn dev_mode(&self) -> bool {
        self.local.as_deref().is_some_and(|p| !p.is_empty())
    }

    /// How far the checkouts' own git config is trusted: see
    /// [`Self::trust_checkouts`].
    pub fn checkout_trust(&self) -> unfurl_git_sync::git::Trust {
        match self.trust_checkouts || self.dev_mode() {
            true => unfurl_git_sync::git::Trust::Full,
            false => unfurl_git_sync::git::Trust::Reduced,
        }
    }

    /// Resolved backend URL (falls back to `http://{host}:{port+1}`).
    pub fn backend_url(&self) -> String {
        self.backend_url
            .clone()
            .unwrap_or_else(|| format!("http://{}:{}", self.host, self.port + 1))
    }

    /// `cors_origins`, or `cloud_server`'s origin when that's unset or empty;
    /// empty when neither gives one.
    pub fn effective_cors_origins(&self) -> String {
        match self.cors_origins.as_deref().map(str::trim) {
            Some(origins) if !origins.is_empty() => origins.to_string(),
            _ => url::Url::parse(&self.cloud_server)
                .ok()
                .map(|u| u.origin())
                // an opaque origin serializes as "null", which would allow it
                .filter(|o| o.is_tuple())
                .map(|o| o.ascii_serialization())
                .unwrap_or_default(),
        }
    }

    /// CORS layer for [`Self::effective_cors_origins`], or `None` when there
    /// are none.
    ///
    /// Credentials are deliberately not allowed: flask-cors defaults to
    /// `supports_credentials=False`, and tower-http panics at runtime if
    /// credentials are combined with the `*` wildcard.
    pub fn cors_layer(&self) -> Result<Option<CorsLayer>, String> {
        let effective = self.effective_cors_origins();
        let raw = effective.trim();
        if raw.is_empty() {
            return Ok(None);
        }
        let layer = CorsLayer::new().allow_methods(Any).allow_headers(Any);
        if raw == "*" {
            return Ok(Some(layer.allow_origin(Any)));
        }
        // Python splits on whitespace; its docstring promises commas.
        let origins = raw
            .split([',', ' ', '\t', '\n', '\r'])
            .filter(|o| !o.is_empty())
            .map(|o| HeaderValue::from_str(o).map_err(|_| format!("invalid CORS origin: {o:?}")))
            .collect::<Result<Vec<_>, _>>()?;
        Ok(Some(layer.allow_origin(AllowOrigin::list(origins))))
    }

    /// Resolved Redis URL: prefers `CACHE_REDIS_URL`, otherwise builds from
    /// `CACHE_REDIS_HOST`/`PORT`/`PASSWORD`/`DB`.  Returns `None` when neither
    /// `redis_url` nor `redis_host` is set.
    pub fn effective_redis_url(&self) -> Option<String> {
        if let Some(url) = &self.redis_url {
            return Some(url.clone());
        }
        let host = self.redis_host.as_deref()?;
        let userinfo = match &self.redis_password {
            Some(pw) => format!(":{}@", pw),
            None => String::new(),
        };
        Some(format!(
            "redis://{}{}:{}/{}",
            userinfo, host, self.redis_port, self.redis_db
        ))
    }

    /// Redis key prefix for the write queue (legacy, still used as fallback).
    pub fn queue_key(&self) -> String {
        format!("{}patch_queue", self.cache_key_prefix)
    }

    /// Redis key for the per-project batch list.
    pub fn batch_list_key(&self, project_id: &str) -> String {
        format!("{}batch:{}", self.cache_key_prefix, project_id)
    }

    /// Redis sorted set tracking projects whose batch window has expired.
    pub fn batch_ready_set_key(&self) -> String {
        format!("{}batch_ready", self.cache_key_prefix)
    }

    /// Redis key prefix for distributed batch processing locks.
    pub fn batch_lock_prefix(&self) -> String {
        format!("{}batch_lock:", self.cache_key_prefix)
    }

    /// Redis key for the inc_queueid / check_export_queue queue entry
    /// (per `(project_id, branch, latest_commit)`). Must match the prefix
    /// Flask-Caching applies on the Python side so both ends read/write
    /// the same key (see `_update_queue_key` in
    /// `unfurl/server/endpoints.py`).
    ///
    /// The branch is part of the key because the batch worker partitions
    /// by `(latest_commit, branch)`: two branches off one commit produce
    /// two batches, each recording its own new commit. Sharing a key
    /// would have the second overwrite the first, and a client waiting on
    /// one branch would be sent to the other branch's commit.
    ///
    /// A git ref cannot contain `:`, so the extra segment leaves the key
    /// unambiguous.
    pub fn queue_entry_key(&self, project_id: &str, branch: &str, latest_commit: &str) -> String {
        format!(
            "{}queue:{}:{}:{}",
            self.cache_key_prefix, project_id, branch, latest_commit
        )
    }

    /// Redis key prefix for newer-queue lookups in the inc_queueid Lua
    /// script, which both strips it to recover the commit and appends to
    /// it to address a sibling -- so it must be everything the key has
    /// before the commit.
    pub fn queue_entry_prefix(&self, project_id: &str, branch: &str) -> String {
        format!("{}queue:{}:{}:", self.cache_key_prefix, project_id, branch)
    }

    /// Redis key of a sorted set of the commits on a branch that have a
    /// [`Self::queue_entry_key`], by when the key was last started. Only
    /// the inc_queueid Lua script writes it. It can name a commit whose
    /// key is gone.
    pub fn queue_index_key(&self, project_id: &str, branch: &str) -> String {
        format!("{}queued:{}:{}", self.cache_key_prefix, project_id, branch)
    }

    /// Redis key holding a branch's head commit, as last reported to the
    /// backend: by any write it commits, or by a push the host announced
    /// to `/populate_cache?sethead=1`.
    ///
    /// The only queue key addressable without already knowing a base
    /// commit, which is what lets a client with nothing queued watch a
    /// branch at all. Not authoritative for the branch -- a push that
    /// reached neither path leaves it stale -- so it reports movement,
    /// not truth.
    pub fn head_key(&self, project_id: &str, branch: &str) -> String {
        head_key(&self.cache_key_prefix, project_id, branch)
    }

    /// Redis key of what became of pushing `commit`, a cloudmap commit on
    /// `branch`, which `/events` reports to a branch watch on it.
    pub fn push_key(&self, project_id: &str, branch: &str, commit: &str) -> String {
        push_key(&self.cache_key_prefix, project_id, branch, commit)
    }

    /// Redis key holding the backend's error body for a discarded batch,
    /// sibling to its [`Self::queue_entry_key`].
    ///
    /// Separate from the `failed:{status}:{queueid}` sentinel rather than
    /// folded into it: the sentinel is parsed by two `split_once` calls
    /// here and by a prefix test in the `inc_queueid` Lua, and a third
    /// field would make the queueid parse as `"{queueid}:{extra}"` and
    /// silently read as 0.
    pub fn queue_error_key(&self, project_id: &str, branch: &str, commit: &str) -> String {
        format!(
            "{}queue_error:{}:{}:{}",
            self.cache_key_prefix, project_id, branch, commit
        )
    }

    /// Return the effective Redis URL with any password redacted for logging.
    pub fn redacted_redis_url(&self) -> Option<String> {
        self.effective_redis_url().map(|url| redact_url(&url))
    }
}

/// Replace the password portion of a Redis URL with `***`.
/// Handles both `redis://:password@host` and `redis://user:password@host`.
fn redact_url(url: &str) -> String {
    // Unix socket URLs (redis+unix:// or unix://) and plain redis:// URLs
    // share the same `:password@` pattern in the authority section.
    if let Some(at) = url.find('@') {
        if let Some(colon) = url[..at].rfind(':') {
            return format!("{}:***{}", &url[..colon], &url[at..]);
        }
    }
    url.to_string()
}

/// [`Config::head_key`], with the cache key prefix `prefix`.
pub fn head_key(prefix: &str, project_id: &str, branch: &str) -> String {
    format!("{prefix}head:{project_id}:{branch}")
}

/// [`Config::push_key`], with the cache key prefix `prefix`.
pub fn push_key(prefix: &str, project_id: &str, branch: &str, commit: &str) -> String {
    format!("{prefix}push:{project_id}:{branch}:{commit}")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cors_origins_fall_back_to_the_cloud_servers_origin() {
        let origins = |argv: &[&str]| {
            let mut args = vec!["unfurl-server"];
            args.extend_from_slice(argv);
            Config::parse_from(args).effective_cors_origins()
        };
        assert_eq!(origins(&[]), "https://unfurl.cloud");
        assert_eq!(
            origins(&["--cloud-server", "https://git.example.com:8443/some/path"]),
            "https://git.example.com:8443"
        );
        assert_eq!(origins(&["--cors-origins", " "]), "https://unfurl.cloud");
        assert_eq!(
            origins(&["--cors-origins", "https://a.test https://b.test"]),
            "https://a.test https://b.test"
        );
        assert_eq!(origins(&["--cloud-server", "not a url"]), "");
        assert_eq!(origins(&["--cloud-server", "mailto:ops@example.com"]), "");
    }

    /// Helper: build a Config with only the redis fields set, everything else defaulted.
    fn config_with_redis(
        url: Option<&str>,
        host: Option<&str>,
        port: u16,
        password: Option<&str>,
        db: u16,
    ) -> Config {
        Config {
            host: "127.0.0.1".into(),
            port: 8080,
            backend_url: None,
            redis_url: url.map(Into::into),
            redis_host: host.map(Into::into),
            redis_port: port,
            redis_password: password.map(Into::into),
            redis_db: db,
            cache_key_prefix: "ufsv::".into(),
            secret: String::new(),
            grant_key_file: None,
            grant_key_fd: None,
            grant_ttl_days: 30,
            proxy_timeout_secs: 120,
            redis_timeout_secs: 5,
            package_digest: String::new(),
            max_body_bytes: 10 * 1024 * 1024,
            batch_window_secs: 3.0,
            worker_poll_interval_secs: 0.1,
            queue_key_ttl_secs: 86400,
            events_budget_secs: 120,
            branch_poll_interval_ms: 1000,
            cloudmap_repo: None,
            cloudmap_db_url: None,
            cloudmap_db_pool_size: None,
            clone_root: None,
            cloud_server: "https://unfurl.cloud".into(),
            cloudmap_force: false,
            cloudmap_recover: false,
            trust_checkouts: false,
            pull_timeout: 120,
            push_interval: 60,
            commit_interval: None,
            default_cloudmaps: Vec::new(),
            cloudmap_skip_scan: false,
            scan_abort_level: ScanAbortLevel::Report,
            log_style: None,
            local: None,
            cors_origins: None,
            command: None,
        }
    }

    #[test]
    fn effective_redis_url_prefers_url() {
        let cfg = config_with_redis(
            Some("redis://myhost:1234/5"),
            Some("ignored"),
            9999,
            Some("ignored"),
            9,
        );
        assert_eq!(cfg.effective_redis_url().unwrap(), "redis://myhost:1234/5");
    }

    #[test]
    fn effective_redis_url_from_host_port_db() {
        let cfg = config_with_redis(None, Some("redis.example.com"), 6380, None, 3);
        assert_eq!(
            cfg.effective_redis_url().unwrap(),
            "redis://redis.example.com:6380/3"
        );
    }

    #[test]
    fn effective_redis_url_with_password() {
        let cfg = config_with_redis(None, Some("localhost"), 6379, Some("s3cret"), 0);
        assert_eq!(
            cfg.effective_redis_url().unwrap(),
            "redis://:s3cret@localhost:6379/0"
        );
    }

    #[test]
    fn effective_redis_url_defaults() {
        let cfg = config_with_redis(None, Some("localhost"), 6379, None, 0);
        assert_eq!(
            cfg.effective_redis_url().unwrap(),
            "redis://localhost:6379/0"
        );
    }

    #[test]
    fn effective_redis_url_none_when_no_config() {
        let cfg = config_with_redis(None, None, 6379, None, 0);
        assert!(cfg.effective_redis_url().is_none());
    }

    #[test]
    fn redact_url_hides_password() {
        assert_eq!(
            super::redact_url("redis://:s3cret@localhost:6379/0"),
            "redis://:***@localhost:6379/0"
        );
        assert_eq!(
            super::redact_url("redis://user:pass@host:6379/0"),
            "redis://user:***@host:6379/0"
        );
    }

    #[test]
    fn redact_url_noop_without_password() {
        assert_eq!(
            super::redact_url("redis://localhost:6379/0"),
            "redis://localhost:6379/0"
        );
        assert_eq!(
            super::redact_url("unix:///var/run/redis.sock?db=2"),
            "unix:///var/run/redis.sock?db=2"
        );
    }
}

#[cfg(test)]
mod local_mode_tests {
    use super::Config;
    use clap::Parser;

    fn config_with_local(path: Option<&str>) -> Config {
        let mut argv = vec!["unfurl-server"];
        if let Some(p) = path {
            argv.push("--local");
            argv.push(p);
        }
        Config::parse_from(argv)
    }

    #[test]
    fn the_default_cloudmap_is_pythons_without_one() {
        let without = Config::parse_from(["unfurl-server"]);
        assert_eq!(without.default_cloudmaps, ["onecommons/cloudmap#main"]);
        let with = Config::parse_from(["unfurl-server", "--default-cloudmap", "org/map"]);
        assert_eq!(with.default_cloudmaps, ["org/map"]);
    }

    #[test]
    fn checkouts_are_trusted_with_the_flag_or_a_local_path() {
        use unfurl_git_sync::git::Trust;
        assert_eq!(config_with_local(None).checkout_trust(), Trust::Reduced);
        assert_eq!(
            config_with_local(Some("/some/checkout")).checkout_trust(),
            Trust::Full
        );
        let flagged = Config::parse_from(["unfurl-server", "--trust-checkouts"]);
        assert_eq!(flagged.checkout_trust(), Trust::Full);
    }

    #[test]
    fn dev_mode_follows_local() {
        assert!(!config_with_local(None).dev_mode());
        assert!(config_with_local(Some("/some/checkout")).dev_mode());
        // Matches python's `bool(os.getenv("UNFURL_SERVE_PATH"))`: an empty
        // value is not a serve path.
        assert!(!config_with_local(Some("")).dev_mode());
    }
}

#[cfg(test)]
mod option_tests {
    use super::{LogStyle, ScanAbortLevel};

    /// Every level against every shape of finding, because the whole
    /// point of the option is that the three differ.
    #[test]
    fn scan_abort_level_decides_what_aborts() {
        // Nothing found: nothing aborts, whatever was asked for.
        for level in [
            ScanAbortLevel::Report,
            ScanAbortLevel::File,
            ScanAbortLevel::Record,
        ] {
            assert!(!level.aborts(0, 0), "{level} aborted on a clean scan");
        }
        // `report` serves regardless.
        assert!(!ScanAbortLevel::Report.aborts(1, 0));
        assert!(!ScanAbortLevel::Report.aborts(0, 1));
        // `file` trips on skipped files only: a refused record still
        // leaves an index that reports itself, which is what `record` is
        // for.
        assert!(ScanAbortLevel::File.aborts(1, 0));
        assert!(!ScanAbortLevel::File.aborts(0, 1));
        // `record` covers both.
        assert!(ScanAbortLevel::Record.aborts(0, 1));
        assert!(ScanAbortLevel::Record.aborts(1, 0));
    }

    #[test]
    fn log_style_defaults_to_who_is_reading() {
        // Asked for explicitly, the destination does not matter -- this is
        // the case a CLI flag that never reached the subscriber got wrong.
        for (has_file, tty) in [(true, true), (true, false), (false, true), (false, false)] {
            assert_eq!(
                LogStyle::resolve(Some(LogStyle::Text), has_file, tty),
                LogStyle::Text
            );
            assert_eq!(
                LogStyle::resolve(Some(LogStyle::Json), has_file, tty),
                LogStyle::Json
            );
        }
        // Unasked: a terminal is read by someone, anything else by
        // something.
        assert_eq!(LogStyle::resolve(None, false, true), LogStyle::Text);
        assert_eq!(LogStyle::resolve(None, false, false), LogStyle::Json);
        assert_eq!(LogStyle::resolve(None, true, true), LogStyle::Json);
        assert_eq!(LogStyle::resolve(None, true, false), LogStyle::Json);
    }
}
