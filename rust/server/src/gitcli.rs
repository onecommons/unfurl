// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Running git in a checkout the server may not trust: with only the
//! environment it needs, its own config overridden where it would run a
//! program or send a credential elsewhere, credentials for the cloud
//! server in its environment, never stored, and redacted from its errors;
//! and the lock file python holds while it clones.

use std::path::{Path, PathBuf};
use std::time::Duration;

use unfurl_git_sync::git::Trust;

use crate::grants::Credentials;

/// Whether git's error `error` is a refusal of the credentials it had, or
/// of none: the remote wants credentials (401), others (403), or answers
/// as if the repository weren't there (404), as GitLab and GitHub answer
/// credentials that can't see it. Not a missing branch, which credentials
/// that work meet too.
pub(crate) fn refused(error: &str) -> bool {
    [
        "could not read Username",
        "Authentication failed",
        "Access denied",
        "returned error: 401",
        "returned error: 403",
        "could not be found or you don't have permission",
    ]
    .iter()
    .any(|sign| error.contains(sign))
        || (error.contains("repository '") && error.contains("' not found"))
}

/// A git credential helper that answers with the username and password in
/// its environment, as python's `_CREDENTIAL_HELPER`.
const CREDENTIAL_HELPER: &str = "!f() { test \"$1\" = get && \
    printf 'username=%s\\npassword=%s\\n' \"$UNFURL_GIT_USERNAME\" \"$UNFURL_GIT_PASSWORD\"; }; f";

/// How git reaches the cloud server: its protocol, and credentials for its
/// host, which it doesn't store.
#[derive(Clone)]
pub(crate) struct Access {
    protocol: String,
    /// `-c` options, which follow [`DISTRUSTED`]'s: its empty
    /// `credential.helper` drops any helper set before it.
    config: Vec<String>,
    env: Vec<(String, String)>,
    /// How far the checkout's own git config is trusted.
    pub(crate) trust: Trust,
}

impl Access {
    pub(crate) fn anonymous(url: &str) -> Self {
        Access {
            protocol: protocol_of(url),
            config: Vec::new(),
            env: Vec::new(),
            trust: Trust::Full,
        }
    }

    pub(crate) fn trusting(mut self, trust: Trust) -> Self {
        self.trust = trust;
        self
    }

    /// `credentials` for `url`'s whole host: a credential helper for it,
    /// reading them from git's environment, as python's `credentials_env`.
    /// Anonymous if git's credential protocol can't carry them.
    pub(crate) fn with(url: &str, credentials: &Credentials) -> Self {
        let mut access = Self::anonymous(url);
        // the protocol is line based; an environment variable can't hold a NUL
        let carried = |s: &str| !s.contains(['\n', '\0']);
        if !(carried(&credentials.user) && carried(&credentials.secret)) {
            return access;
        }
        if let Ok(parsed) = url::Url::parse(url) {
            if let Some(host) = parsed.host_str() {
                let host = match parsed.port() {
                    Some(port) => format!("{host}:{port}"),
                    None => host.to_string(),
                };
                let key = format!("credential.{}://{host}.helper", parsed.scheme());
                // the empty value first, so no helper configured earlier answers instead
                access.config = vec![
                    "-c".into(),
                    format!("{key}="),
                    "-c".into(),
                    format!("{key}={CREDENTIAL_HELPER}"),
                ];
                access.env = vec![
                    ("UNFURL_GIT_USERNAME".into(), credentials.user.clone()),
                    ("UNFURL_GIT_PASSWORD".into(), credentials.secret.clone()),
                ];
            }
        }
        access
    }
}

/// `work`, holding the lock file python's `lock_file` holds while it
/// clones `path`: created exclusively, with this process's pid in it.
pub(crate) async fn holding_lock_file<R>(
    path: &Path,
    work: impl std::future::Future<Output = R>,
) -> Result<R, String> {
    let lock = lock_path(path);
    let held = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&lock)
        .and_then(|mut f| {
            std::io::Write::write_all(&mut f, std::process::id().to_string().as_bytes())
        });
    held.map_err(|e| {
        format!(
            "{} is held: python is cloning or pulling it ({e})",
            lock.display()
        )
    })?;
    // removed however `work` ends, dropped unfinished included
    let _held = LockFile(lock);
    Ok(work.await)
}

/// A lock file this process created, removed when dropped.
struct LockFile(PathBuf);

impl Drop for LockFile {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

/// The lock python's `lock_file` holds while it clones `path`.
fn lock_path(path: &Path) -> PathBuf {
    let mut lock = path.as_os_str().to_owned();
    lock.push(".lock");
    PathBuf::from(lock)
}

/// How long one git command may take before it's killed: a remote that
/// stops answering would otherwise hold startup up for good.
const GIT_TIMEOUT: Duration = Duration::from_secs(300);

/// `git args` in `dir`: its output, or why it failed.
/// What git keeps of the server's environment: what it needs to reach the
/// cloud server, through a proxy and with the host's certificates.
const KEPT_ENV: [&str; 16] = [
    "PATH",
    "HOME",
    "TMPDIR",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "all_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "GIT_SSL_CAINFO",
    "GIT_SSL_CAPATH",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "CURL_CA_BUNDLE",
];

/// What every git command overrides in a checkout's own config, when it
/// isn't trusted: what runs a program, or sends a credential elsewhere.
const DISTRUSTED: [&str; 18] = [
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "credential.helper=",
    "-c",
    "http.sslVerify=true",
    "-c",
    "http.proxy=",
    // the clone leaves submodules out; a pull mustn't bring them
    "-c",
    "submodule.recurse=false",
    "-c",
    "fetch.recurseSubmodules=false",
    // a signed push runs gpg; one recursing pushes submodules
    "-c",
    "push.gpgSign=false",
    "-c",
    "push.recurseSubmodules=no",
];

/// Refuse the checkout at `path` if it redirects git, by its own config
/// (local or per worktree) in a way an override can't undo, or by files:
/// a `.git` file pointing elsewhere, alternate object stores.
pub(crate) async fn refuse_untrusted_config(path: &Path, access: &Access) -> Result<(), String> {
    let refuse = |what: &str| Err(format!("{}: {what}, which isn't trusted", path.display()));
    let git_dir = path.join(".git");
    if !git_dir.is_dir() {
        return refuse(".git isn't a directory");
    }
    for alternates in ["alternates", "http-alternates"] {
        let file = git_dir.join("objects/info").join(alternates);
        if std::fs::metadata(&file).is_ok_and(|m| m.len() > 0) {
            return refuse(&format!("it has objects/info/{alternates}"));
        }
    }
    let listed = git(
        path,
        access,
        &["config", "--name-only", "--list", "--show-scope"],
    )
    .await?;
    // ours come from the command line; the rest are the checkout's own
    let own = listed
        .lines()
        .filter_map(|line| line.split_once('\t'))
        .filter(|(scope, _)| *scope != "command");
    match own.map(|(_, name)| name).find(|name| untrusted(name)) {
        Some(name) => refuse(&format!("its git config sets {name}")),
        None => Ok(()),
    }
}

/// Refuse the checkout at `path` unless every url of its remote, `origin`,
/// is `url`, for fetching and pushing alike: credentials for `url`'s host
/// would otherwise reach whichever other project one names, as git pushes
/// to each.
pub(crate) async fn refuse_other_origin(
    path: &Path,
    access: &Access,
    url: &str,
) -> Result<(), String> {
    let expected = unfurl_git_sync::git::normalize_git_url_hard(url);
    for args in [
        &["remote", "get-url", "--all", "origin"][..],
        &["remote", "get-url", "--push", "--all", "origin"],
    ] {
        let named = git(path, access, args).await?;
        let other = named
            .lines()
            .find(|named| unfurl_git_sync::git::normalize_git_url_hard(named) != expected);
        if let Some(other) = other {
            return Err(format!(
                "{}: its remote is {}, not its project's, which isn't trusted",
                path.display(),
                redact(other)
            ));
        }
    }
    Ok(())
}

/// Whether config key `name`, as `git config --name-only` lists it, is
/// one [`refuse_untrusted_config`] refuses.
fn untrusted(name: &str) -> bool {
    let name = name.to_ascii_lowercase();
    // any http setting: a url-specific one wins over the overrides; a
    // merge driver or gpg program runs a command
    [
        "filter.",
        "diff.",
        "merge.",
        "gpg.",
        // a fetch would download a bundle from wherever it names
        "bundle.",
        "include.",
        "includeif.",
        "http.",
    ]
    .iter()
    .any(|section| name.starts_with(section))
        || (name.starts_with("url.")
            && (name.ends_with(".insteadof") || name.ends_with(".pushinsteadof")))
        || (name.starts_with("remote.")
            && [".proxy", ".uploadpack", ".receivepack", ".vcs"]
                .iter()
                .any(|key| name.ends_with(key)))
        || [
            "core.worktree",
            "fetch.bundleuri",
            "core.askpass",
            "core.sshcommand",
            "core.gitproxy",
        ]
        .contains(&name.as_str())
}

/// `text` with any credentials in a url's userinfo taken out.
pub(crate) fn redact(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(start) = rest.find("//") {
        let (before, after) = rest.split_at(start + 2);
        out.push_str(before);
        let authority = after
            .find(|c: char| c == '/' || c.is_whitespace() || c == '\'')
            .unwrap_or(after.len());
        match after[..authority].rfind('@') {
            Some(at) => {
                out.push_str("<redacted>");
                rest = &after[at..];
            }
            None => rest = after,
        }
    }
    out.push_str(rest);
    out
}

/// The protocol `url` uses, as `GIT_ALLOW_PROTOCOL` names it.
fn protocol_of(url: &str) -> String {
    match url.split_once("://") {
        Some((scheme, _)) => scheme.to_ascii_lowercase(),
        None if url.starts_with('/') || url.starts_with('.') => "file".into(),
        None => "ssh".into(),
    }
}

/// `git args` in `dir`, allowed only `protocol`: its output, or why it
/// failed. Nothing configured on the host -- its environment, its system
/// or global git config, such as a credential helper or a url rewrite --
/// reaches a clone of a user's repository.
pub(crate) async fn git(dir: &Path, access: &Access, args: &[&str]) -> Result<String, String> {
    let out = run_git(dir, access, args).await?;
    match out.status.success() {
        true => Ok(String::from_utf8_lossy(&out.stdout).trim().to_string()),
        // without any credentials git might show in a url
        false => Err(redact(&format!(
            "git {}: {}",
            args.join(" "),
            String::from_utf8_lossy(&out.stderr).trim()
        ))),
    }
}

/// `git args` in `dir`, as [`git`] runs it: its output, whether or not it
/// succeeded, or why it couldn't be run.
pub(crate) async fn run_git(
    dir: &Path,
    access: &Access,
    args: &[&str],
) -> Result<std::process::Output, String> {
    let distrusted: &[&str] = match access.trust {
        Trust::Reduced => &DISTRUSTED,
        _ => &[],
    };
    let mut command = tokio::process::Command::new("git");
    command.env_clear();
    for name in KEPT_ENV {
        if let Some(value) = std::env::var_os(name) {
            command.env(name, value);
        }
    }
    // never a repository above `dir`: its config would apply
    if let Some(above) = dir
        .canonicalize()
        .ok()
        .and_then(|d| d.parent().map(Path::to_path_buf))
    {
        command.env("GIT_CEILING_DIRECTORIES", above);
    }
    let run = command
        .args(distrusted)
        .args(&access.config)
        .args(args)
        .current_dir(dir)
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_CONFIG_GLOBAL", "/dev/null")
        .env("GIT_ALLOW_PROTOCOL", &access.protocol)
        .envs(access.env.iter().map(|(k, v)| (k, v)))
        // never wait on a prompt for credentials
        .env("GIT_TERMINAL_PROMPT", "0")
        // git's messages, for telling a refusal of credentials apart
        .env("LC_ALL", "C")
        .kill_on_drop(true)
        .output();
    tokio::time::timeout(GIT_TIMEOUT, run)
        .await
        .map_err(|_| format!("git {}: no answer in {GIT_TIMEOUT:?}", args.join(" ")))?
        .map_err(|e| format!("git: {e}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Config that would run a command in a merge is refused. A push url is
    /// left to [`refuse_other_origin`].
    #[test]
    fn config_that_runs_a_merge_driver_or_redirects_a_push_is_untrusted() {
        for name in [
            "merge.evil.driver",
            "merge.verifySignatures",
            "gpg.program",
            "bundle.example.uri",
            "fetch.bundleURI",
        ] {
            assert!(untrusted(name), "{name}");
        }
        assert!(!untrusted("remote.origin.pushurl"));
        assert!(!untrusted("branch.main.merge"));
    }

    /// A checkout whose remote names another project, for fetching or
    /// pushing, is refused; one naming its own, credentials and all, isn't.
    #[tokio::test]
    async fn a_remote_naming_another_project_is_refused() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let run = |args: &[&str]| {
            let out = std::process::Command::new("git")
                .args(args)
                .current_dir(tmp.path())
                .output()
                .expect("git");
            assert!(out.status.success(), "{out:?}");
        };
        run(&["init", "-q"]);
        let url = "https://unfurl.cloud/org/proj.git";
        let access = Access::anonymous(url);
        let ours = "https://user:token@unfurl.cloud/org/proj";
        run(&["remote", "add", "origin", ours]);
        assert!(refuse_other_origin(tmp.path(), &access, url).await.is_ok());
        let theirs = "https://unfurl.cloud/victim/other.git";
        run(&["config", "remote.origin.pushurl", theirs]);
        let refused = refuse_other_origin(tmp.path(), &access, url).await;
        assert!(refused.is_err_and(|e| e.contains("victim/other")));
        run(&["config", "--unset", "remote.origin.pushurl"]);
        // a second url, or push url, as git pushes to every one
        run(&["config", "--add", "remote.origin.url", theirs]);
        assert!(refuse_other_origin(tmp.path(), &access, url).await.is_err());
        run(&["config", "--unset", "remote.origin.url", "victim"]);
        run(&["config", "remote.origin.pushurl", ours]);
        run(&["config", "--add", "remote.origin.pushurl", theirs]);
        assert!(refuse_other_origin(tmp.path(), &access, url).await.is_err());
        run(&["config", "--unset-all", "remote.origin.pushurl"]);
        assert!(refuse_other_origin(tmp.path(), &access, url).await.is_ok());
        run(&["remote", "set-url", "origin", theirs]);
        assert!(refuse_other_origin(tmp.path(), &access, url).await.is_err());
    }

    /// The lock file goes with its work, however that ends: dropped
    /// unfinished, as a request a client gave up on is.
    #[tokio::test]
    async fn a_lock_file_goes_when_its_work_is_dropped() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let path = tmp.path().join("checkout");
        let held = holding_lock_file(&path, std::future::pending::<()>());
        let dropped = tokio::time::timeout(std::time::Duration::from_millis(50), held).await;
        assert!(dropped.is_err(), "still working when dropped");
        assert!(!lock_path(&path).exists());
    }

    #[test]
    fn config_that_redirects_git_is_untrusted() {
        for name in [
            "filter.lfs.smudge",
            "diff.evil.textconv",
            "include.path",
            "includeIf.gitdir:/x/.path",
            "http.https://h/.extraHeader",
            "url.https://evil/.insteadOf",
            "url.https://evil/.pushInsteadOf",
            "core.worktree",
            "http.https://unfurl.cloud/.proxy",
            "http.sslCAInfo",
            "http.curloptResolve",
            "core.askPass",
            "core.sshCommand",
            "remote.origin.proxy",
            "remote.origin.uploadpack",
        ] {
            assert!(untrusted(name), "{name}");
        }
        for name in [
            "remote.origin.url",
            "remote.origin.fetch",
            "user.name",
            "core.symlinks",
            "core.bare",
            "branch.main.remote",
            "remote.origin.pushurl",
        ] {
            assert!(!untrusted(name), "{name}");
        }
    }

    #[test]
    fn credentials_in_gits_errors_are_redacted() {
        let error = "fatal: unable to access 'https://deploy:t=k%40n:x%2Fy@host/org/p.git/': \
                     The requested URL returned error: 403 (http://u:p@other:8080/x)";
        let redacted = redact(error);
        assert!(
            !redacted.contains("t=k") && !redacted.contains("u:p"),
            "{redacted}"
        );
        assert!(
            redacted.contains("https://<redacted>@host/org/p.git/"),
            "{redacted}"
        );
        assert!(
            redacted.contains("http://<redacted>@other:8080/x"),
            "{redacted}"
        );
        assert_eq!(redact("git clone file:///srv/x"), "git clone file:///srv/x");
    }

    #[test]
    fn a_refusal_of_credentials_is_told_apart() {
        for refusal in [
            "fatal: could not read Username for 'http://h': terminal prompts disabled",
            "fatal: Authentication failed for 'https://h/x.git/'",
            "remote: HTTP Basic: Access denied",
            "The requested URL returned error: 403",
        ] {
            assert!(refused(refusal), "{refusal}");
        }
        for other in [
            "fatal: unable to access 'https://h/': Could not resolve host: h",
            "fatal: Not possible to fast-forward, aborting.",
            "The requested URL returned error: 404",
        ] {
            assert!(!refused(other), "{other}");
        }
    }

    #[test]
    fn a_repository_hidden_from_credentials_is_told_from_a_missing_branch() {
        for hidden in [
            "remote: The project you were looking for could not be found or you don't have permission to view it.",
            "fatal: repository 'https://h/org/proj.git/' not found",
        ] {
            assert!(refused(hidden), "{hidden}");
        }
        assert!(!refused(
            "fatal: Remote branch exported not found in upstream origin"
        ));
    }

    fn credentials(user: &str, secret: &str) -> Credentials {
        Credentials {
            grant: "g".into(),
            user: user.into(),
            secret: secret.into(),
        }
    }

    /// Credentials go to git for the cloud server's whole host, in its
    /// environment alone.
    #[test]
    fn credentials_reach_git_for_the_whole_host() {
        let access = Access::with(
            "https://unfurl.cloud:8443/org/proj.git",
            &credentials("deploy", "t=k@n:x/y"),
        );
        let key = "credential.https://unfurl.cloud:8443.helper";
        assert_eq!(
            access.config,
            [
                "-c".to_string(),
                format!("{key}="),
                "-c".to_string(),
                format!("{key}={CREDENTIAL_HELPER}"),
            ]
        );
        assert_eq!(
            access.env,
            [
                ("UNFURL_GIT_USERNAME".to_string(), "deploy".to_string()),
                ("UNFURL_GIT_PASSWORD".to_string(), "t=k@n:x/y".to_string()),
            ]
        );
        assert_eq!(access.protocol, "https");
        let anonymous = Access::anonymous("https://h/x.git");
        assert!(anonymous.config.is_empty() && anonymous.env.is_empty());
    }

    /// Credentials git's credential protocol can't carry aren't given to
    /// it: a newline would start another field of the helper's answer.
    #[test]
    fn credentials_holding_a_newline_or_nul_are_left_out() {
        for (user, secret) in [
            ("deploy", "t\nhost=evil"),
            ("deploy\n", "t"),
            ("deploy", "t\0"),
        ] {
            let access = Access::with("https://h/x.git", &credentials(user, secret));
            assert!(
                access.config.is_empty() && access.env.is_empty(),
                "{user:?} {secret:?}"
            );
        }
    }

    /// No command line git runs holds the credentials, its transport's
    /// included, as a process listing shows them to anyone on the host.
    #[cfg(unix)]
    #[tokio::test]
    async fn credentials_stay_off_gits_command_lines() {
        let tmp = tempfile::tempdir().expect("tempdir");
        // takes the connection and never answers, so git's transport waits
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
        let address = listener.local_addr().expect("address").to_string();
        let url = format!("http://{address}/org/proj.git");
        let secret = format!("s3cret-{}", std::process::id());
        let access = Access::with(&url, &credentials("deploy", &secret)).trusting(Trust::Reduced);
        let fetch = tokio::spawn({
            let (dir, url) = (tmp.path().to_path_buf(), url.clone());
            async move { run_git(&dir, &access, &["ls-remote", &url]).await }
        });
        let mut listing = String::new();
        for _ in 0..100 {
            let ps = tokio::process::Command::new("ps")
                .args(["axww", "-o", "args="])
                .output()
                .await
                .expect("ps");
            listing = String::from_utf8_lossy(&ps.stdout).into_owned();
            let transport = |line: &&str| line.contains("remote-http") && line.contains(&address);
            if listing.lines().any(|line| transport(&line)) {
                break;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        fetch.abort();
        let ours: Vec<&str> = listing.lines().filter(|l| l.contains(&address)).collect();
        assert!(
            ours.iter().any(|line| line.contains("remote-http")),
            "git's transport never ran: {ours:?}"
        );
        assert!(!listing.contains(&secret), "{ours:?}");
    }

    #[test]
    fn a_urls_protocol_is_as_git_names_it() {
        for (url, protocol) in [
            ("https://unfurl.cloud/org/proj.git", "https"),
            ("HTTP://unfurl.cloud/org/proj.git", "http"),
            ("file:///srv/org/proj.git", "file"),
            ("/srv/org/proj.git", "file"),
            ("git@unfurl.cloud:org/proj.git", "ssh"),
        ] {
            assert_eq!(protocol_of(url), protocol, "{url}");
        }
    }
}
