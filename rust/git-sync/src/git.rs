// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Thin gix helpers used by the rest of the crate.
//!
//! Wraps the parts of [`gix`] we need: open a working tree, list its
//! tracked files, derive `(origin, branch, head_oid)`, walk
//! `git log -- <path>` lazily ([`last_commits_for_paths`]), and create
//! a commit by overlaying blobs on top of the current HEAD tree.
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::path::{Path, PathBuf};

use gix::bstr::ByteSlice;

use crate::commit::CommitId;
use crate::error::{Error, Result};

fn git_err(e: impl std::fmt::Display) -> Error {
    Error::Git(e.to_string())
}

/// Open a git repository on disk.
pub fn open_repo(path: &Path) -> Result<gix::Repository> {
    gix::open(path).map_err(git_err)
}

pub use gix::sec::Trust;

/// How a repository is opened. With [`Trust::Reduced`], gix ignores its
/// config except for its user's name and email, and git-sync reads its
/// remotes' urls from it, once, as data.
#[derive(Clone, Debug, Default)]
pub struct Opener {
    /// With reduced trust, the values read from the repository's config.
    reduced: Option<Vec<gix::bstr::BString>>,
}

impl Opener {
    /// The opener of the repository at `path` with `trust`.
    pub fn new(path: &Path, trust: Trust) -> Result<Self> {
        Ok(match trust {
            Trust::Full => Opener::default(),
            Trust::Reduced => Opener {
                reduced: Some(local_data(&open_reduced(path, Vec::new())?)),
            },
        })
    }

    pub fn open(&self, path: &Path) -> Result<gix::Repository> {
        match &self.reduced {
            None => open_repo(path),
            Some(values) => open_reduced(path, values.clone()),
        }
    }
}

fn open_reduced(path: &Path, overrides: Vec<gix::bstr::BString>) -> Result<gix::Repository> {
    // filtered by source, not by trust: a `safe.directory` matching the
    // checkout would raise its trust back to full
    let options = gix::open::Options::default()
        .with(Trust::Reduced)
        .filter_config_section(|meta| meta.source.kind() != gix::config::source::Kind::Repository)
        .config_overrides(overrides);
    gix::open_opts(path, options).map_err(git_err)
}

/// `remote.<name>.url` from `repo`'s own config, as `key=value` overrides:
/// only for a plain name and a url without control characters, since an
/// override is config at full trust.
fn local_data(repo: &gix::Repository) -> Vec<gix::bstr::BString> {
    use gix::config::Source;
    let snapshot = repo.config_snapshot();
    let config = snapshot.plumbing();
    let local = |section: &gix::config::file::SectionRef<'_>| {
        matches!(section.meta().source, Source::Local | Source::Worktree)
    };
    let mut values = Vec::new();
    for section in config.sections_by_name("remote").into_iter().flatten() {
        if let (true, Some(name), Some(url)) = (
            local(&section),
            section.header().subsection_name(),
            section.value("url"),
        ) {
            let plain = !name.is_empty()
                && name
                    .iter()
                    .all(|b| b.is_ascii_alphanumeric() || *b == b'-' || *b == b'_');
            if plain && !url.iter().any(u8::is_ascii_control) {
                values.push(format!("remote.{name}.url={url}").into());
            }
        }
    }
    values
}

/// Reduce a git URL to a stable identity for the repository it names.
///
/// Port of `normalize_git_url_hard` in `unfurl/repo.py` — that is,
/// `normalize_git_url(url, hard=3)` with the scheme and any fragment
/// stripped. The two implementations must agree: python keys its server
/// cache and repository identity on this, and a repository that reads as
/// two identities gets two of everything downstream.
///
/// Every spelling of one repository collapses to `host[:port]/path`:
///
/// ```
/// use unfurl_git_sync::git::normalize_git_url_hard as n;
/// let id = "unfurl.cloud/onecommons/cloudmap";
/// assert_eq!(n("https://unfurl.cloud/onecommons/cloudmap.git"), id);
/// assert_eq!(n("ssh://git@unfurl.cloud/onecommons/cloudmap.git"), id);
/// assert_eq!(n("git@unfurl.cloud:onecommons/cloudmap.git"), id);
/// assert_eq!(n("https://user:tok@unfurl.cloud/onecommons/cloudmap/"), id);
/// ```
///
/// So the scheme, any credentials, a trailing `/`, a `.git` suffix and a
/// `#revision:path` fragment are all dropped, scp-style syntax is
/// understood, and a non-default port is kept because it distinguishes
/// hosts. The host folds to lower case (DNS is case-insensitive) but the
/// **path does not**: forges preserve path case, and a case-sensitive
/// backend can serve `/Foo/bar` and `/foo/bar` as different
/// repositories — merging two repositories under one identity is a worse
/// failure than not merging one.
///
/// The result is idempotent, so a value normalized twice still matches
/// one normalized once.
pub fn normalize_git_url_hard(url: &str) -> String {
    // `git-local://<digest>[:<rest>]` identifies a repo by commit digest;
    // python truncates the netloc there and moves everything else into a
    // fragment, which the fragment strip then discards.
    if let Some(rest) = url.strip_prefix("git-local://") {
        let netloc = rest.split(['/', '?', '#']).next().unwrap_or("");
        return netloc.split(':').next().unwrap_or("").to_string();
    }

    // Absolute and home-relative paths become `file://` URLs, and python
    // returns them before the `hard` processing runs — so only the scheme
    // strip below applies to them.
    if !url.contains("://") {
        if let Some(path) = url
            .strip_prefix('~')
            .map(|rest| format!("{}{rest}", home_dir()))
            .or_else(|| url.starts_with('/').then(|| url.to_string()))
            .or_else(|| {
                url.strip_prefix("file:")
                    .map(|rest| rest.replacen('~', &home_dir(), 1))
            })
        {
            return lexical_abspath(&path);
        }
        // scp-style `user@host:path` is git syntax no URL parser accepts.
        if url.contains('@') {
            return normalize_parsed(&format!("ssh://{}", url.replacen(':', "/", 1)));
        }
    }
    normalize_parsed(url)
}

/// The `git://` URL of the repository `url` names: a port of
/// `get_repository_url` in `unfurl/tosca_plugins/cloudmap_defs.py`, over
/// `normalize_git_url(url)` in `unfurl/repo.py`. Unlike
/// [`normalize_git_url_hard`], it keeps the host's case, a trailing `/` and
/// `.git`, as cloudmap repository keys do. `None` for a local path, which
/// python makes absolute against its own filesystem.
///
/// ```
/// use unfurl_git_sync::git::repository_url;
/// let key = "git://unfurl.cloud/onecommons/std.git";
/// assert_eq!(repository_url("https://user@unfurl.cloud/onecommons/std.git").as_deref(), Some(key));
/// assert_eq!(repository_url("git@unfurl.cloud:onecommons/std.git").as_deref(), Some(key));
/// ```
pub fn repository_url(url: &str) -> Option<String> {
    if let Some(rest) = url.strip_prefix("git-local://") {
        let netloc = rest.split(['/', '?', '#']).next().unwrap_or("");
        let netloc = netloc.split(':').next().unwrap_or("");
        return Some(format!("git://{}", without_userinfo(netloc)));
    }
    let scp;
    let url = match url.contains("://") {
        true => url,
        false if url.starts_with(['/', '~']) || url.starts_with("file:") => return None,
        // scp-style `user@host:path`
        false if url.contains('@') => {
            scp = format!("ssh://{}", url.replacen(':', "/", 1));
            &scp
        }
        false => url,
    };
    let parts = url_parts(url);
    let scheme = parts.scheme.unwrap_or_default().to_ascii_lowercase();
    let mut path = parts.path;
    if USES_PARAMS.contains(&scheme.as_str()) {
        path = without_params(path);
    }
    if scheme.contains('+') {
        // a VCS location url's `@revision`
        path = path.split('@').next().unwrap_or(path);
    }
    Some(format!(
        "git://{}{path}",
        without_userinfo(parts.netloc.unwrap_or_default())
    ))
}

/// The schemes whose urls `urlparse` takes `;params` from, as python's
/// `urllib.parse.uses_params` lists them.
const USES_PARAMS: &[&str] = &[
    "", "ftp", "hdl", "prospero", "http", "imap", "https", "shttp", "rtsp", "rtsps", "rtspu",
    "sip", "sips", "mms", "sftp", "tel",
];

/// `netloc` without its `user[:password]@`.
fn without_userinfo(netloc: &str) -> &str {
    netloc.rsplit_once('@').map_or(netloc, |(_, host)| host)
}

/// `path` without the `;params` of its last segment.
fn without_params(path: &str) -> &str {
    let last = path.rfind('/').unwrap_or(0);
    path[last..].find(';').map_or(path, |i| &path[..last + i])
}

/// A url split as `urlparse` splits it, its fragment dropped.
struct UrlParts<'a> {
    scheme: Option<&'a str>,
    netloc: Option<&'a str>,
    path: &'a str,
    query: Option<&'a str>,
}

/// `url` split as `urlparse` splits it: a scheme is
/// `alpha *( alnum / "+" / "-" / "." )` followed by ":", and a netloc
/// exists only when "//" follows it.
fn url_parts(url: &str) -> UrlParts<'_> {
    let (scheme, rest) = match url.find(':') {
        Some(i)
            if i > 0
                && url[..i].starts_with(|c: char| c.is_ascii_alphabetic())
                && url[..i]
                    .chars()
                    .all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.')) =>
        {
            (Some(&url[..i]), &url[i + 1..])
        }
        _ => (None, url),
    };
    let (netloc, remainder) = match rest.strip_prefix("//") {
        Some(after) => {
            let end = after.find(['/', '?', '#']).unwrap_or(after.len());
            (Some(&after[..end]), &after[end..])
        }
        None => (None, rest),
    };
    let (before_frag, _) = split_once_at(remainder, '#');
    let (path, query) = split_once_at(before_frag, '?');
    UrlParts {
        scheme,
        netloc,
        path,
        query,
    }
}

/// The `hard = 3` body of python's `normalize_git_url`, followed by its
/// scheme and fragment strip. Split out because the scp branch above
/// re-enters it after rewriting the URL.
fn normalize_parsed(url: &str) -> String {
    let UrlParts {
        scheme,
        netloc,
        path,
        query,
    } = url_parts(url);

    // Drop a trailing "/" then a ".git", in that order — `a/b.git/`
    // normalizes the same as `a/b.git`.
    let path = path.trim_end_matches('/');
    let path = path.strip_suffix(".git").unwrap_or(path);

    let mut out = match netloc {
        // Credentials are identity-irrelevant and often secret.
        Some(netloc) => match netloc.rsplit_once('@') {
            Some((_, host)) => host.to_ascii_lowercase(),
            None => netloc.to_ascii_lowercase(),
        },
        // No netloc: python's `geturl()` keeps `scheme:path`, and the
        // scheme strip below finds no "://" to cut.
        None => match scheme {
            Some(scheme) => format!("{scheme}:"),
            None => String::new(),
        },
    };
    out.push_str(path);
    if let Some(query) = query {
        out.push('?');
        out.push_str(query);
    }
    out
}

/// `(before, after)` around the first `sep`; `after` is `None` when absent.
fn split_once_at(s: &str, sep: char) -> (&str, Option<&str>) {
    match s.split_once(sep) {
        Some((a, b)) => (a, Some(b)),
        None => (s, None),
    }
}

fn home_dir() -> String {
    std::env::var("HOME").unwrap_or_default()
}

/// Python's `os.path.abspath`: make absolute against the current
/// directory, then resolve `.` and `..` textually. Deliberately does not
/// touch the filesystem, so it does not follow symlinks either.
fn lexical_abspath(path: &str) -> String {
    let joined = if path.starts_with('/') {
        path.to_string()
    } else {
        let cwd = std::env::current_dir().unwrap_or_default();
        format!("{}/{path}", cwd.to_string_lossy())
    };
    let mut parts: Vec<&str> = Vec::new();
    for segment in joined.split('/') {
        match segment {
            "" | "." => {}
            ".." => {
                parts.pop();
            }
            other => parts.push(other),
        }
    }
    format!("/{}", parts.join("/"))
}

/// [`WorktreeMeta::branch`] of a detached HEAD.
pub const DETACHED: &str = "HEAD";

/// Resolve `(origin, branch, head_oid)` for a freshly-opened repo, its
/// origin from the remote [`remote_origins`] lists first.
pub fn worktree_meta(repo: &gix::Repository) -> Result<WorktreeMeta> {
    worktree_meta_preferring(repo, None)
}

/// The fetch url of each of `repo`'s remotes, run through
/// [`normalize_git_url_hard`] — so the same repository cloned over https
/// by one user and ssh by another resolves to one identity — in the order
/// a worktree's origin is chosen from them: the remote named `preferred`,
/// then `origin`, then the rest by name. A remote without a fetch url is
/// left out.
pub fn remote_origins(repo: &gix::Repository, preferred: Option<&str>) -> Vec<String> {
    let mut names: Vec<String> = repo
        .remote_names()
        .iter()
        .map(|name| name.to_string())
        .collect();
    let rank = |name: &str| match name {
        _ if Some(name) == preferred => 0,
        "origin" => 1,
        _ => 2,
    };
    names.sort_by(|a, b| rank(a).cmp(&rank(b)).then_with(|| a.cmp(b)));
    names
        .iter()
        .filter_map(|name| {
            let remote = repo.find_remote(name.as_str()).ok()?;
            let url = remote.url(gix::remote::Direction::Fetch)?;
            Some(normalize_git_url_hard(&url.to_bstring().to_string()))
        })
        .collect()
}

/// [`worktree_meta`], with the remote named `preferred`, if `repo` has it,
/// as the origin (see [`remote_origins`]). Falls back to the working-dir
/// path when no remote is configured.
pub fn worktree_meta_preferring(
    repo: &gix::Repository,
    preferred: Option<&str>,
) -> Result<WorktreeMeta> {
    let origin = remote_origins(repo, preferred)
        .into_iter()
        .next()
        .or_else(|| {
            repo.workdir()
                .map(|p| normalize_git_url_hard(&p.to_string_lossy()))
        })
        .unwrap_or_default();

    let branch = match repo.head().map_err(git_err)?.referent_name() {
        Some(r) => r.shorten().to_string(),
        None => DETACHED.to_string(),
    };

    let head_oid = repo.head_id().ok().map(|id| CommitId::from(id.detach()));

    Ok(WorktreeMeta {
        origin,
        branch,
        head_oid,
    })
}

#[derive(Debug, Clone)]
#[non_exhaustive]
pub struct WorktreeMeta {
    pub origin: String,
    pub branch: String,
    pub head_oid: Option<CommitId>,
}

/// Iterate every tracked path in the gix index, paired with the
/// absolute on-disk location and the OID recorded in the index.
pub fn tracked_files(repo: &gix::Repository) -> Result<Vec<TrackedFile>> {
    let work_dir = repo
        .workdir()
        .ok_or_else(|| Error::Git("repository has no working tree".to_string()))?
        .to_path_buf();
    let index = repo.index_or_load_from_head_or_empty().map_err(git_err)?;

    let mut out = Vec::new();
    for entry in index.entries() {
        let path = entry.path(&index);
        let rel: String = match path.to_str() {
            Ok(s) => s.to_string(),
            Err(_) => continue,
        };
        let abs = work_dir.join(&rel);
        out.push(TrackedFile {
            rel_path: rel,
            abs_path: abs,
            head_blob_oid: entry.id,
            indexed: true,
        });
    }
    Ok(out)
}

#[derive(Debug, Clone)]
#[non_exhaustive]
pub struct TrackedFile {
    pub rel_path: String,
    pub abs_path: PathBuf,
    /// OID recorded in the git index for this path; the null id when
    /// it isn't [`Self::indexed`].
    pub head_blob_oid: gix::ObjectId,
    /// The index has the path.
    pub indexed: bool,
}

impl TrackedFile {
    /// `rel_path` under `work_dir`, which the index doesn't have.
    pub(crate) fn untracked(work_dir: &Path, rel_path: String) -> Self {
        TrackedFile {
            abs_path: work_dir.join(&rel_path),
            rel_path,
            head_blob_oid: gix::ObjectId::null(gix::hash::Kind::Sha1),
            indexed: false,
        }
    }
}

/// The blob OID git would record for `bytes`.
///
/// Takes the bytes rather than a path so the caller hashes exactly what
/// it read: hashing a second read of the same file would let the content
/// change in between, yielding an OID that describes bytes nobody
/// parsed — precisely wrong for an OID recording *which* content a
/// database's rows came from.
///
/// A pure hash, unlike `Repository::write_blob`, which stores a loose
/// object as a side effect. Answering "has this file changed?" should
/// not leave unreferenced objects behind.
///
/// Fails on bytes crafted to collide under SHA-1.
pub fn blob_oid_for_bytes(repo: &gix::Repository, bytes: &[u8]) -> Result<gix::ObjectId> {
    blob_oid(repo.object_hash(), bytes)
}

/// The blob OID of `bytes` hashed with `kind`, with or without a
/// repository.
pub(crate) fn blob_oid(kind: gix::hash::Kind, bytes: &[u8]) -> Result<gix::ObjectId> {
    gix::objs::compute_hash(kind, gix::object::Kind::Blob, bytes).map_err(git_err)
}

/// Whether `path` is in a git repository, searching its parents too; an
/// error where it or a parent has a `.git` that isn't a usable one.
pub(crate) fn in_repository(path: &Path) -> Result<bool> {
    use gix::discover::upwards::Error as Upwards;
    let error = match gix::discover::upwards(path) {
        Ok(_) => return Ok(true),
        Err(e) => e,
    };
    let none_found = matches!(
        error.downcast_any_ref::<Upwards>(),
        Some(
            Upwards::NoGitRepository { .. }
                | Upwards::NoGitRepositoryWithinCeiling { .. }
                | Upwards::NoGitRepositoryWithinFs { .. }
        )
    );
    if !none_found {
        return Err(git_err(error));
    }
    // discovery passes over a `.git` it can't use
    let absolute = std::path::absolute(path)?;
    match absolute
        .ancestors()
        .map(|a| a.join(".git"))
        .find(|g| g.exists())
    {
        Some(dot_git) => Err(Error::Git(format!(
            "{} isn't a usable git repository",
            dot_git.display()
        ))),
        None => Ok(false),
    }
}

/// Stage `paths` (relative to the work dir) and create a commit on HEAD
/// with the given message. Returns the new commit OID.
pub fn commit_paths(repo: &gix::Repository, paths: &[String], message: &str) -> Result<CommitId> {
    let head = repo.head_id().ok().map(|id| CommitId::from(id.detach()));
    commit_paths_onto(repo, paths, message, head)
}

/// [`commit_paths`] onto `parent` (`None` for an unborn branch), failing
/// with [`Error::HeadMoved`] unless `HEAD` is still there when the commit
/// is made.
pub fn commit_paths_onto(
    repo: &gix::Repository,
    paths: &[String],
    message: &str,
    parent: Option<CommitId>,
) -> Result<CommitId> {
    head_is_at(repo, parent)?;
    let work_dir = repo
        .workdir()
        .ok_or_else(|| Error::Git("repository has no working tree".to_string()))?
        .to_path_buf();
    index_updatable(repo)?;

    // For each path: read disk bytes, write a blob, capture (segments,
    // oid) -- or `None` for a path that is gone, which the commit
    // removes.
    let mut updates: Vec<TreeUpdate> = Vec::new();
    for rel in paths {
        let abs = work_dir.join(rel);
        let blob_oid = match std::fs::read(&abs) {
            Ok(bytes) => Some(repo.write_blob(&bytes).map_err(git_err)?.detach()),
            // Only an absent file means "remove this". Any other read
            // failure is a real problem, and letting it read as a
            // deletion would quietly drop the path from history.
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => None,
            Err(e) => return Err(Error::Io(e)),
        };
        updates.push((path_segments(rel)?, blob_oid));
    }

    let parents: Vec<gix::ObjectId> = parent.map(|p| p.oid()).into_iter().collect();
    let head_tree_oid = parent.map(|c| tree_of(repo, c)).transpose()?;
    let new_tree_oid = build_tree_with_updates(repo, head_tree_oid, &updates)?;
    let new_tree = repo.find_tree(new_tree_oid).map_err(git_err)?;
    let committed = paths
        .iter()
        .zip(updates.iter().map(|(_, blob)| *blob))
        .map(|(path, blob)| {
            let entry = blob
                .map(|blob| Ok::<_, Error>((blob, index_mode(&new_tree, path)?)))
                .transpose()?;
            Ok((path, entry))
        })
        .collect::<Result<Vec<_>>>()?;
    let index = repo
        .index_or_load_from_head_or_empty()
        .map_err(git_err)?
        .into_owned();

    // gix updates HEAD only if it still names `parent`
    let id = match repo.commit("HEAD", message, new_tree_oid, parents) {
        Ok(id) => id,
        Err(err) => {
            head_is_at(repo, parent)?;
            return Err(git_err(err));
        }
    };

    // Building the tree directly (above) never touches the index, so without
    // this it still holds the pre-commit blobs: `git status` would report the
    // just-committed files as both staged-modified and worktree-modified, and
    // a later `git commit -a` by another tool could revert them.
    index_committed(index, &work_dir, &committed)?;

    Ok(id.detach().into())
}

/// An error for an index [`index_committed`] can't update: a sparse one,
/// whose directory entries may hold the paths. A split index is read whole,
/// and written so.
fn index_updatable(repo: &gix::Repository) -> Result<()> {
    let Some(index) = repo.try_index().map_err(git_err)? else {
        return Ok(());
    };
    match index.is_sparse() {
        true => Err(Error::Git(format!(
            "{}: a sparse index can't be updated by a commit made here",
            index.path().display()
        ))),
        false => Ok(()),
    }
}

/// The index mode of the blob at `path` in `tree`: executable where the
/// tree has it so.
fn index_mode(tree: &gix::Tree<'_>, path: &str) -> Result<gix::index::entry::Mode> {
    use gix::index::entry::Mode;
    let entry = tree.lookup_entry_by_path(path).map_err(git_err)?;
    Ok(match entry.map(|e| e.mode().kind()) {
        Some(gix::objs::tree::EntryKind::BlobExecutable) => Mode::FILE_EXECUTABLE,
        _ => Mode::FILE,
    })
}

/// Set `index`'s entries of `committed`, paths under `work_dir` with the
/// blob and mode a commit just gave each (`None`: it removed the path), as
/// `git commit <path>` does, and write it; every other entry stays as it
/// was. A file that can't be stat'ed gets an empty stat, which git
/// refreshes from the working tree.
fn index_committed(
    mut index: gix::index::File,
    work_dir: &Path,
    committed: &[(&String, Option<(gix::ObjectId, gix::index::entry::Mode)>)],
) -> Result<()> {
    // the cached trees would still name the commit's parent; git rebuilds
    // them, and gix doesn't write the other, optional, extensions
    index.remove_tree();
    let paths: HashSet<&str> = committed.iter().map(|(p, _)| p.as_str()).collect();
    index.remove_entries(|_, path, _| path.to_str().is_ok_and(|p| paths.contains(p)));
    for (path, entry) in committed {
        let Some((blob, mode)) = entry else { continue };
        let stat = gix::index::fs::Metadata::from_path_no_follow(&work_dir.join(path))
            .ok()
            .and_then(|metadata| gix::index::entry::Stat::from_fs(&metadata).ok())
            .unwrap_or_default();
        index.dangerously_push_entry(
            stat,
            *blob,
            gix::index::entry::Flags::empty(),
            *mode,
            path.as_str().into(),
        );
    }
    index.sort_entries();
    index
        .write(gix::index::write::Options::default())
        .map_err(git_err)
}

/// A commit of `parent`'s tree with `files` overlaid -- each path's new
/// bytes, or `None` to remove it -- that moves no ref and touches neither
/// the working tree nor the index.
pub fn commit_files_onto(
    repo: &gix::Repository,
    parent: CommitId,
    files: &[(String, Option<Vec<u8>>)],
    message: &str,
) -> Result<CommitId> {
    commit_tree_with(repo, tree_of(repo, parent)?, files, &[parent], message)
}

/// A commit of tree `tree` with `files` overlaid, onto `parents`, first
/// parent first, that moves no ref and touches neither the working tree
/// nor the index.
pub(crate) fn commit_tree_with(
    repo: &gix::Repository,
    tree: gix::ObjectId,
    files: &[(String, Option<Vec<u8>>)],
    parents: &[CommitId],
    message: &str,
) -> Result<CommitId> {
    let mut updates: Vec<TreeUpdate> = Vec::with_capacity(files.len());
    for (rel, bytes) in files {
        let blob = bytes
            .as_ref()
            .map(|b| repo.write_blob(b).map(|id| id.detach()))
            .transpose()
            .map_err(git_err)?;
        updates.push((path_segments(rel)?, blob));
    }
    let tree = build_tree_with_updates(repo, Some(tree), &updates)?;
    let author = repo
        .author()
        .ok_or_else(|| Error::Git("no author configured".to_string()))?
        .map_err(git_err)?;
    let committer = repo
        .committer()
        .ok_or_else(|| Error::Git("no committer configured".to_string()))?
        .map_err(git_err)?;
    let commit = gix::objs::Commit {
        message: message.into(),
        tree,
        author: author.into(),
        committer: committer.into(),
        encoding: None,
        parents: parents.iter().map(CommitId::oid).collect(),
        extra_headers: Vec::new(),
    };
    Ok(repo.write_object(&commit).map_err(git_err)?.detach().into())
}

/// Create branch `name` at `commit`; [`Error::BranchExists`] if it exists.
pub fn create_branch(repo: &gix::Repository, name: &str, commit: CommitId) -> Result<()> {
    let full = format!("refs/heads/{name}");
    let exists = || Error::BranchExists {
        branch: name.to_string(),
    };
    if repo
        .try_find_reference(full.as_str())
        .map_err(git_err)?
        .is_some()
    {
        return Err(exists());
    }
    match repo.reference(
        full.as_str(),
        commit.oid(),
        gix::refs::transaction::PreviousValue::MustNotExist,
        "git-sync: branch",
    ) {
        Ok(_) => Ok(()),
        // created since the check
        Err(_)
            if repo
                .try_find_reference(full.as_str())
                .map_err(git_err)?
                .is_some() =>
        {
            Err(exists())
        }
        Err(e) => Err(git_err(e)),
    }
}

/// Point ref `full`, a full name, at `commit`, whatever it named before.
pub(crate) fn set_ref(repo: &gix::Repository, full: &str, commit: CommitId) -> Result<()> {
    repo.reference(
        full,
        commit.oid(),
        gix::refs::transaction::PreviousValue::Any,
        "git-sync: ref",
    )
    .map_err(git_err)?;
    Ok(())
}

/// The branch `remote`'s HEAD named when the repository was last cloned or
/// fetched from it, `refs/remotes/<remote>/HEAD`, if that's recorded.
pub fn remote_default_branch(repo: &gix::Repository, remote: &str) -> Result<Option<String>> {
    let prefix = format!("refs/remotes/{remote}/");
    Ok(repo
        .try_find_reference(format!("{prefix}HEAD").as_str())
        .map_err(git_err)?
        .and_then(|r| {
            let target = r.target();
            let name = target.try_name()?.as_bstr().to_str().ok()?;
            name.strip_prefix(&prefix).map(str::to_string)
        }))
}

/// Whether a worktree of the repository has branch `name` checked out: the
/// `HEAD` of its main worktree, unless it's bare, or of a linked one names
/// it.
pub(crate) fn checked_out(repo: &gix::Repository, name: &str) -> Result<bool> {
    let wanted = format!("ref: refs/heads/{name}");
    let common = repo.common_dir();
    let mut heads = Vec::new();
    if !repo.is_bare() {
        heads.push(common.join("HEAD"));
    }
    if let Ok(linked) = std::fs::read_dir(common.join("worktrees")) {
        heads.extend(linked.flatten().map(|entry| entry.path().join("HEAD")));
    }
    Ok(heads
        .iter()
        .any(|head| std::fs::read_to_string(head).is_ok_and(|text| text.trim() == wanted)))
}

/// The commit branch `name` names, if it exists.
pub fn branch_tip(repo: &gix::Repository, name: &str) -> Result<Option<CommitId>> {
    Ok(repo
        .try_find_reference(format!("refs/heads/{name}").as_str())
        .map_err(git_err)?
        .and_then(|r| r.target().try_id().map(|id| id.to_owned().into())))
}

/// Move branch `name` from `from` to `to`; an error if it isn't at `from`.
pub fn move_branch(repo: &gix::Repository, name: &str, from: CommitId, to: CommitId) -> Result<()> {
    use gix::refs::transaction::PreviousValue;
    repo.reference(
        format!("refs/heads/{name}").as_str(),
        to.oid(),
        PreviousValue::MustExistAndMatch(gix::refs::Target::Object(from.oid())),
        "git-sync: commit",
    )
    .map_err(git_err)?;
    Ok(())
}

/// Delete branch `name` if it still names `commit`; otherwise leave it.
pub fn delete_branch_if_at(repo: &gix::Repository, name: &str, commit: CommitId) -> Result<()> {
    let oid = commit.oid();
    use gix::refs::transaction::{Change, PreviousValue, RefEdit, RefLog};
    let full = format!("refs/heads/{name}");
    let Some(r) = repo.try_find_reference(full.as_str()).map_err(git_err)? else {
        return Ok(());
    };
    if r.target().try_id() != Some(oid.as_ref()) {
        return Ok(());
    }
    repo.edit_reference(RefEdit {
        change: Change::Delete {
            expected: PreviousValue::MustExistAndMatch(gix::refs::Target::Object(oid)),
            log: RefLog::AndReference,
        },
        name: r.name().to_owned(),
        deref: false,
    })
    .map_err(git_err)?;
    Ok(())
}

/// Where conflicts based on `bases` are exported from (C.20): the latest
/// commit on `head`'s first-parent line that each of `bases` is or
/// descends from, else that line's first commit. A base this repository
/// doesn't have descends from nothing.
pub fn export_base(repo: &gix::Repository, head: CommitId, bases: &[CommitId]) -> Result<CommitId> {
    let mut below: Vec<HashSet<gix::ObjectId>> = Vec::with_capacity(bases.len());
    for &b in bases {
        below.push(match present(repo, b)? {
            Some(oid) => reachable(repo, oid)?,
            None => HashSet::new(),
        });
    }
    let mut at = head.oid();
    loop {
        if below.iter().all(|a| a.contains(&at)) {
            return Ok(at.into());
        }
        match parents(repo, at)?.first() {
            Some(&p) => at = p,
            None => return Ok(at.into()),
        }
    }
}

/// Whether the index has `path`.
pub(crate) fn indexed(repo: &gix::Repository, path: &str) -> Result<bool> {
    let index = repo.index_or_empty().map_err(git_err)?;
    Ok(index.entry_by_path(path.into()).is_some())
}

/// The id of what `commit`'s tree holds at `path`, a file or a directory.
pub(crate) fn entry_at(
    repo: &gix::Repository,
    commit: CommitId,
    path: &str,
) -> Result<Option<gix::ObjectId>> {
    let tree = repo.find_tree(tree_of(repo, commit)?).map_err(git_err)?;
    Ok(tree
        .lookup_entry_by_path(path)
        .map_err(git_err)?
        .map(|e| e.object_id()))
}

/// Whether `commit` and the index both have `path`.
pub(crate) fn holds(repo: &gix::Repository, commit: CommitId, path: &str) -> Result<bool> {
    if !indexed(repo, path)? {
        return Ok(false);
    }
    let tree = repo.find_tree(tree_of(repo, commit)?).map_err(git_err)?;
    Ok(tree.lookup_entry_by_path(path).map_err(git_err)?.is_some())
}

/// `commit`'s tree.
pub(crate) fn tree_of(repo: &gix::Repository, commit: CommitId) -> Result<gix::ObjectId> {
    Ok(repo
        .find_commit(commit.oid())
        .map_err(git_err)?
        .tree_id()
        .map_err(git_err)?
        .detach())
}

/// `rel` as tree path segments; an empty segment is an invalid path.
fn path_segments(rel: &str) -> Result<Vec<String>> {
    let segments: Vec<String> = rel.split('/').map(str::to_string).collect();
    if segments.iter().any(String::is_empty) {
        return Err(Error::Other(format!("invalid path for commit: {rel}")));
    }
    Ok(segments)
}

/// [`Error::HeadMoved`] unless `HEAD` names `expected`.
fn head_is_at(repo: &gix::Repository, expected: Option<CommitId>) -> Result<()> {
    let found = repo.head_id().ok().map(|id| CommitId::from(id.detach()));
    if found == expected {
        return Ok(());
    }
    Err(Error::HeadMoved {
        expected: expected.map(|id| id.to_string()),
        found: found.map(|id| id.to_string()),
    })
}

/// One overlay onto a tree: the path split into segments, and the blob
/// to put there -- or `None` to remove it.
type TreeUpdate = (Vec<String>, Option<gix::ObjectId>);

/// Build a new tree from `base_tree_oid` (or empty) with each entry in
/// `updates` overlaid: `Some(oid)` inserts or replaces the blob,
/// `None` removes the path.
///
/// A directory that loses its last entry is dropped rather than written
/// as an empty tree, which is what git does -- it tracks files, so a
/// directory exists only while something is in it.
fn build_tree_with_updates(
    repo: &gix::Repository,
    base_tree_oid: Option<gix::ObjectId>,
    updates: &[TreeUpdate],
) -> Result<gix::ObjectId> {
    use gix::objs::tree::{Entry, EntryKind, EntryMode};

    // Group updates by the first path component.
    let mut here_updates: BTreeMap<String, Option<gix::ObjectId>> = BTreeMap::new();
    let mut sub_updates: BTreeMap<String, Vec<TreeUpdate>> = BTreeMap::new();
    for (segments, oid) in updates {
        let mut iter = segments.iter().cloned();
        let head: String = iter.next().expect("non-empty segments");
        let rest: Vec<String> = iter.collect();
        if rest.is_empty() {
            here_updates.insert(head, *oid);
        } else {
            sub_updates.entry(head).or_default().push((rest, *oid));
        }
    }

    // Read existing tree entries (if any).
    let mut entries: BTreeMap<String, Entry> = BTreeMap::new();
    if let Some(tree_oid) = base_tree_oid {
        let tree = repo.find_tree(tree_oid).map_err(git_err)?;
        let decoded = tree.decode().map_err(git_err)?;
        for e in decoded.entries.iter() {
            let name: String = match e.filename.to_str() {
                Ok(s) => s.to_string(),
                Err(_) => continue,
            };
            entries.insert(
                name.clone(),
                Entry {
                    mode: e.mode,
                    filename: e.filename.into(),
                    oid: e.oid.into(),
                },
            );
        }
    }

    // Apply blob replacements and removals at this level.
    for (name, oid) in here_updates {
        match oid {
            Some(oid) => {
                let executable = entries
                    .get(&name)
                    .is_some_and(|e| e.mode.kind() == EntryKind::BlobExecutable);
                let kind = if executable {
                    EntryKind::BlobExecutable
                } else {
                    EntryKind::Blob
                };
                entries.insert(
                    name.clone(),
                    Entry {
                        mode: EntryMode::from(kind),
                        filename: name.into(),
                        oid,
                    },
                );
            }
            None => {
                entries.remove(&name);
            }
        }
    }

    // Recurse into subdirectories.
    for (subdir, sub_ups) in sub_updates {
        let existing_subtree = entries
            .get(&subdir)
            .filter(|e| e.mode.is_tree())
            .map(|e| e.oid);
        let new_subtree_oid = build_tree_with_updates(repo, existing_subtree, &sub_ups)?;
        if repo
            .find_tree(new_subtree_oid)
            .map_err(git_err)?
            .decode()
            .map_err(git_err)?
            .entries
            .is_empty()
        {
            entries.remove(&subdir);
            continue;
        }
        entries.insert(
            subdir.clone(),
            Entry {
                mode: EntryMode::from(EntryKind::Tree),
                filename: subdir.into(),
                oid: new_subtree_oid,
            },
        );
    }

    let mut sorted: Vec<Entry> = entries.into_values().collect();
    sorted.sort();

    let tree = gix::objs::Tree { entries: sorted };
    let id = repo.write_object(&tree).map_err(git_err)?.detach();
    Ok(id)
}

/// Resolve the most recent commit oid that touched each path in
/// `paths`, walking ancestors of `head` in reverse-chronological order.
///
/// Implements the lazy-batch algorithm: a single backwards walk maintains
/// a `path → commit_oid` map. Each commit is diffed against its first
/// parent (or the empty tree at the root); any path in the diff that is
/// still pending and that the caller asked about is recorded with this
/// commit's oid. The walk stops as soon as every requested path has
/// been resolved. Paths that are never seen (e.g. a file that exists
/// only in the working tree, never committed) are absent from the
/// returned map.
///
/// Cost: O(commits walked × tree-diff). Walks once for any number of
/// requested paths — far cheaper than resolving each path independently.
pub fn last_commits_for_paths(
    repo: &gix::Repository,
    head: Option<CommitId>,
    paths: &[String],
) -> Result<HashMap<String, CommitId>> {
    use gix::object::tree::diff::{Action, Change};
    use gix::prelude::ObjectIdExt;
    use std::ops::ControlFlow;

    // Unborn / empty repo: nothing to attribute.
    let Some(head) = head.filter(|_| !paths.is_empty()) else {
        return Ok(HashMap::new());
    };
    let head = head.oid().attach(repo);

    let mut pending: HashSet<String> = paths.iter().cloned().collect();
    let mut result: HashMap<String, CommitId> = HashMap::new();

    let walker = head.ancestors().all().map_err(git_err)?;
    for info in walker {
        let info = info.map_err(git_err)?;
        let commit_id = info.id;
        let commit = repo.find_commit(commit_id).map_err(git_err)?;
        let tree = commit.tree().map_err(git_err)?;

        // Diff against first parent. Root commit has no parent → diff
        // against the empty tree (everything in `tree` is an addition).
        let first_parent_tree = match parents(repo, commit_id)?.first().copied() {
            Some(p) => Some(
                repo.find_commit(p)
                    .map_err(git_err)?
                    .tree()
                    .map_err(git_err)?,
            ),
            None => None,
        };

        let commit = CommitId::from(commit_id);

        // The visitor records every changed path that the caller asked
        // about and removes it from the pending set. We never abort
        // mid-commit; a single commit may resolve multiple paths.
        let mut visit = |change: Change<'_, '_, '_>| -> gix::Result<Action> {
            if let Ok(path_str) = change.location().to_str() {
                if pending.remove(path_str as &str) {
                    result.insert(path_str.to_string(), commit);
                }
            }
            Ok(ControlFlow::Continue(()))
        };

        let empty;
        let source: &gix::Tree<'_> = match first_parent_tree {
            Some(ref pt) => pt,
            None => {
                empty = repo.empty_tree();
                &empty
            }
        };
        let mut platform = source.changes().map_err(git_err)?;
        platform.options(|o| {
            // Without `track_path`, `change.location()` is always empty.
            o.track_path();
            // Rename detection isn't useful for "last commit that touched
            // this path" attribution and just costs blob reads.
            o.track_rewrites(None);
        });
        platform
            .for_each_to_obtain_tree(&tree, &mut visit)
            .map_err(git_err)?;

        if pending.is_empty() {
            break;
        }
    }

    Ok(result)
}

/// Every blob in `commit`'s tree: path → OID. Empty for a commit this
/// repository doesn't have.
pub fn tree_blobs(
    repo: &gix::Repository,
    commit: CommitId,
) -> Result<HashMap<String, gix::ObjectId>> {
    Ok(tree_entries(repo, commit)?
        .into_iter()
        .filter(|(_, (mode, _))| mode.is_blob())
        .map(|(path, (_, id))| (path, id))
        .collect())
}

/// Every entry but a tree's in `commit`'s tree, by path: its mode and id.
/// Empty for a commit this repository doesn't have.
pub(crate) fn tree_entries(
    repo: &gix::Repository,
    commit: CommitId,
) -> Result<HashMap<String, (gix::object::tree::EntryMode, gix::ObjectId)>> {
    let Ok(commit) = repo.find_commit(commit.oid()) else {
        return Ok(HashMap::new());
    };
    tree_entries_of(repo, commit.tree_id().map_err(git_err)?.detach())
}

/// Every entry but a tree's in tree `tree`, by path: its mode and id.
pub(crate) fn tree_entries_of(
    repo: &gix::Repository,
    tree: gix::ObjectId,
) -> Result<HashMap<String, (gix::object::tree::EntryMode, gix::ObjectId)>> {
    use gix::object::tree::diff::{Action, Change};
    use std::ops::ControlFlow;

    let tree = repo.find_tree(tree).map_err(git_err)?;
    let mut out = HashMap::new();
    let mut visit = |change: Change<'_, '_, '_>| -> gix::Result<Action> {
        if let Change::Addition {
            location,
            entry_mode,
            id,
            ..
        } = change
        {
            if let (false, Ok(path)) = (entry_mode.is_tree(), location.to_str()) {
                out.insert(path.to_string(), (entry_mode, id.detach()));
            }
        }
        Ok(ControlFlow::Continue(()))
    };
    let empty = repo.empty_tree();
    let mut platform = empty.changes().map_err(git_err)?;
    platform.options(|o| {
        o.track_path();
        o.track_rewrites(None);
    });
    platform
        .for_each_to_obtain_tree(&tree, &mut visit)
        .map_err(git_err)?;
    Ok(out)
}

/// The bytes of blob `oid`.
pub fn read_blob(repo: &gix::Repository, oid: &str) -> Result<Vec<u8>> {
    let oid = gix::ObjectId::from_hex(oid.as_bytes()).map_err(git_err)?;
    Ok(repo.find_object(oid).map_err(git_err)?.data.clone())
}

/// Bytes of `rel_path`'s blob in `commit`.
///
/// `Ok(None)` when this repository doesn't have `commit` or its tree
/// doesn't carry the path — the sync path reads a pending edit's base
/// content through this, and an unreadable base is handled there (as
/// "assume diverged"), not here.
pub fn read_blob_at_commit(
    repo: &gix::Repository,
    commit: CommitId,
    rel_path: &str,
) -> Result<Option<Vec<u8>>> {
    let Ok(commit) = repo.find_commit(commit.oid()) else {
        return Ok(None);
    };
    let mut tree = commit.tree().map_err(git_err)?;
    let Some(entry) = tree.peel_to_entry_by_path(rel_path).map_err(git_err)? else {
        return Ok(None);
    };
    let object = entry.object().map_err(git_err)?;
    Ok(Some(object.data.clone()))
}

/// The raw message of `commit`, or `None` when this repository doesn't
/// have it. Read by the scan to look for the trailer a file-side
/// author uses to resolve conflicts (see
/// [`crate::SyncedRepo::update_from_working_dir_with`]).
pub fn commit_message(repo: &gix::Repository, commit: CommitId) -> Option<String> {
    let commit = repo.find_commit(commit.oid()).ok()?;
    Some(commit.message_raw().ok()?.to_string())
}

/// Whether this repository has `commit` as a commit.
pub(crate) fn has_commit(repo: &gix::Repository, commit: CommitId) -> Result<bool> {
    Ok(present(repo, commit)?.is_some())
}

/// `commit`, when this repository has it as a commit.
fn present(repo: &gix::Repository, commit: CommitId) -> Result<Option<gix::ObjectId>> {
    let oid = commit.oid();
    Ok(repo
        .try_find_object(oid)
        .map_err(git_err)?
        .filter(|o| o.kind == gix::object::Kind::Commit)
        .map(|_| oid))
}

/// `oid`'s parents, none when a shallow clone cut its history there.
pub(crate) fn parents(repo: &gix::Repository, oid: gix::ObjectId) -> Result<Vec<gix::ObjectId>> {
    let shallow = repo.shallow_commits().map_err(git_err)?;
    if shallow.is_some_and(|commits| commits.binary_search(&oid).is_ok()) {
        return Ok(Vec::new());
    }
    Ok(repo
        .find_commit(oid)
        .map_err(git_err)?
        .parent_ids()
        .map(|p| p.detach())
        .collect())
}

/// `commit`'s parents, first parent first.
pub fn commit_parents(repo: &gix::Repository, commit: CommitId) -> Result<Vec<CommitId>> {
    Ok(parents(repo, commit.oid())?
        .into_iter()
        .map(CommitId::from)
        .collect())
}

/// Every commit reachable from `oid`, itself included.
fn reachable(repo: &gix::Repository, oid: gix::ObjectId) -> Result<HashSet<gix::ObjectId>> {
    let mut seen = HashSet::from([oid]);
    let mut todo = vec![oid];
    while let Some(c) = todo.pop() {
        for p in parents(repo, c)? {
            if seen.insert(p) {
                todo.push(p);
            }
        }
    }
    Ok(seen)
}

/// The commits `to` has that `from` doesn't: `from..to`.
pub(crate) fn commits_between(
    repo: &gix::Repository,
    from: CommitId,
    to: CommitId,
) -> Result<Vec<CommitId>> {
    let (Some(from), Some(to)) = (present(repo, from)?, present(repo, to)?) else {
        return Err(Error::Git(format!("{from}..{to}: a commit isn't here")));
    };
    let below = reachable(repo, from)?;
    Ok(reachable(repo, to)?
        .into_iter()
        .filter(|c| !below.contains(c))
        .map(CommitId::from)
        .collect())
}

/// Whether `ancestor` is `commit` or one of its ancestors. A commit this
/// repository doesn't have is neither.
pub fn is_ancestor(repo: &gix::Repository, ancestor: CommitId, commit: CommitId) -> Result<bool> {
    let (Some(a), Some(c)) = (present(repo, ancestor)?, present(repo, commit)?) else {
        return Ok(false);
    };
    let mut seen = HashSet::from([c]);
    let mut todo = vec![c];
    while let Some(at) = todo.pop() {
        if at == a {
            return Ok(true);
        }
        for p in parents(repo, at)? {
            if seen.insert(p) {
                todo.push(p);
            }
        }
    }
    Ok(false)
}

/// Whether `commit` is on `head`'s first-parent history, `head` included.
pub fn first_parent_contains(
    repo: &gix::Repository,
    head: CommitId,
    commit: CommitId,
) -> Result<bool> {
    let (Some(mut at), Some(c)) = (present(repo, head)?, present(repo, commit)?) else {
        return Ok(false);
    };
    loop {
        if at == c {
            return Ok(true);
        }
        match parents(repo, at)?.first() {
            Some(&p) => at = p,
            None => return Ok(false),
        }
    }
}

/// The best common ancestor of `a` and `b`: one no other common ancestor
/// descends from, the newest where there are several (a criss-cross
/// merge). `None` when they share no history, or this repository lacks
/// either.
pub fn merge_base(repo: &gix::Repository, a: CommitId, b: CommitId) -> Result<Option<CommitId>> {
    let (Some(a), Some(b)) = (present(repo, a)?, present(repo, b)?) else {
        return Ok(None);
    };
    let of_a = reachable(repo, a)?;
    // the common ancestors nearest b: stop at each, since what's below
    // one isn't best
    let mut found = Vec::new();
    let mut seen = HashSet::from([b]);
    let mut todo = std::collections::VecDeque::from([b]);
    while let Some(c) = todo.pop_front() {
        if of_a.contains(&c) {
            found.push(c);
            continue;
        }
        for p in parents(repo, c)? {
            if seen.insert(p) {
                todo.push_back(p);
            }
        }
    }
    let mut best = Vec::new();
    for &c in &found {
        let mut below_another = false;
        for &other in found.iter().filter(|&&o| o != c) {
            if reachable(repo, other)?.contains(&c) {
                below_another = true;
                break;
            }
        }
        if !below_another {
            let time = repo
                .find_commit(c)
                .map_err(git_err)?
                .time()
                .map_err(git_err)?;
            best.push((time.seconds, c));
        }
    }
    Ok(best.into_iter().max().map(|(_, c)| c.into()))
}

/// The paths of files that differ between commits `from` and `to`.
pub fn changed_paths(repo: &gix::Repository, from: CommitId, to: CommitId) -> Result<Vec<String>> {
    use gix::object::tree::diff::{Action, Change};
    use std::ops::ControlFlow;
    let tree = |commit: CommitId| -> Result<gix::Tree<'_>> {
        repo.find_commit(commit.oid())
            .map_err(git_err)?
            .tree()
            .map_err(git_err)
    };
    let (old, new) = (tree(from)?, tree(to)?);
    let mut paths = BTreeSet::new();
    let mut visit = |change: Change<'_, '_, '_>| -> gix::Result<Action> {
        let file = match change {
            Change::Addition { entry_mode, .. } | Change::Deletion { entry_mode, .. } => {
                !entry_mode.is_tree()
            }
            Change::Modification {
                previous_entry_mode,
                entry_mode,
                ..
            } => !entry_mode.is_tree() || !previous_entry_mode.is_tree(),
            Change::Rewrite { .. } => true,
        };
        if file {
            paths.insert(change.location().to_string());
        }
        Ok(ControlFlow::Continue(()))
    };
    let mut platform = old.changes().map_err(git_err)?;
    platform.options(|o| {
        o.track_path();
        o.track_rewrites(None);
    });
    platform
        .for_each_to_obtain_tree(&new, &mut visit)
        .map_err(git_err)?;
    Ok(paths.into_iter().collect())
}

/// Initialise a repository at `path` with an initial commit containing
/// `files` (relative path → bytes). Returns the commit OID. Used by
/// integration tests.
pub fn init_with_files(
    path: &Path,
    files: &[(String, Vec<u8>)],
    message: &str,
) -> Result<CommitId> {
    use std::fs;

    fs::create_dir_all(path)?;
    let repo = gix::init(path).map_err(git_err)?;
    for (rel, bytes) in files {
        let abs = path.join(rel);
        if let Some(parent) = abs.parent() {
            fs::create_dir_all(parent)?;
        }
        fs::write(&abs, bytes)?;
    }
    let paths: Vec<String> = files.iter().map(|(p, _)| p.clone()).collect();
    commit_paths(&repo, &paths, message)
}

#[cfg(test)]
mod normalize_tests {
    use super::normalize_git_url_hard as n;

    /// Every expected value here was produced by running python's
    /// `unfurl.repo.normalize_git_url_hard` on the input. The two
    /// implementations key the same things, so they have to agree
    /// character for character -- regenerate with:
    ///
    /// ```text
    /// python -c "from unfurl.repo import normalize_git_url_hard as n; print(n(URL))"
    /// ```
    #[test]
    fn matches_python() {
        const ID: &str = "unfurl.cloud/onecommons/cloudmap";
        for (url, expected) in [
            ("https://unfurl.cloud/onecommons/cloudmap.git", ID),
            ("https://unfurl.cloud/onecommons/cloudmap", ID),
            ("https://unfurl.cloud/onecommons/cloudmap/", ID),
            ("ssh://git@unfurl.cloud/onecommons/cloudmap.git", ID),
            ("git@unfurl.cloud:onecommons/cloudmap.git", ID),
            ("git://unfurl.cloud/onecommons/cloudmap.git", ID),
            ("https://user:pass@unfurl.cloud/onecommons/cloudmap.git", ID),
            (
                "https://unfurl.cloud/onecommons/cloudmap.git#main:sub/dir",
                ID,
            ),
            // DNS is case-insensitive, so the host folds...
            ("https://UNFURL.cloud/onecommons/cloudmap.git", ID),
            ("HTTPS://UNFURL.CLOUD/onecommons/cloudmap.git", ID),
            // ...the path does not: two repositories merged under one
            // identity is worse than one that fails to merge.
            (
                "https://unfurl.cloud/OneCommons/CloudMap.git",
                "unfurl.cloud/OneCommons/CloudMap",
            ),
            // a non-default port distinguishes hosts, so it is kept
            (
                "https://unfurl.cloud:8443/onecommons/cloudmap.git",
                "unfurl.cloud:8443/onecommons/cloudmap",
            ),
            ("https://host/p.git?x=1", "host/p?x=1"),
            ("host:project.git", "host:project"),
            ("ssh://git@host:2222/p.git", "host:2222/p"),
            ("https://host/", "host"),
            ("https://host", "host"),
            ("git@host:~user/p.git", "host/~user/p"),
            ("git@Host:a/b/c.git", "host/a/b/c"),
            ("git-local://0123abcd:project/p", "0123abcd"),
            ("./relative/path", "./relative/path"),
            ("/tmp/local/repo", "/tmp/local/repo"),
            ("file:///tmp/local/repo", "/tmp/local/repo"),
            ("", ""),
        ] {
            assert_eq!(n(url), expected, "normalizing {url:?}");
        }
    }

    #[test]
    fn is_idempotent() {
        // A value normalized twice has to match one normalized once, or
        // an origin read back out of the database would stop matching.
        for url in [
            "https://unfurl.cloud/onecommons/cloudmap.git",
            "git@unfurl.cloud:onecommons/cloudmap.git",
            "https://unfurl.cloud:8443/onecommons/cloudmap.git",
            "/tmp/local/repo",
            "",
        ] {
            let once = n(url);
            assert_eq!(n(&once), once, "not idempotent for {url:?}");
        }
    }

    #[test]
    fn absolute_paths_are_resolved_textually() {
        assert_eq!(n("/tmp/a/../b"), "/tmp/b");
        assert_eq!(n("/tmp//a/./b/"), "/tmp/a/b");
    }

    /// Cases of `get_repository_url` in
    /// `unfurl/tosca_plugins/cloudmap_defs.py`, which keeps a repository
    /// key's spelling apart from its scheme and credentials.
    #[test]
    fn a_repository_url_keeps_the_keys_spelling() {
        use super::repository_url;
        for (url, expected) in [
            (
                "https://user:pw@Example.COM/Org/Repo.git/",
                Some("git://Example.COM/Org/Repo.git/"),
            ),
            ("git@host:org/repo.git", Some("git://host/org/repo.git")),
            (
                "git+https://host/org/repo.git@v1.2",
                Some("git://host/org/repo.git"),
            ),
            (
                "https://host/org/repo;p?q#frag",
                Some("git://host/org/repo"),
            ),
            ("ssh://host/org/repo;p", Some("git://host/org/repo;p")),
            (
                "git://host/org/repo.git#v1:dir",
                Some("git://host/org/repo.git"),
            ),
            ("git-local://u@abc123:name/x#r:p", Some("git://abc123")),
            ("App@example.com/org/app", Some("git://example.com/org/app")),
            ("pkg:npm/lib", Some("git://npm/lib")),
            ("/srv/repo", None),
            ("~/repo", None),
            ("file:repo", None),
        ] {
            assert_eq!(repository_url(url).as_deref(), expected, "{url}");
        }
    }
}

#[cfg(test)]
mod commit_tests {
    use super::*;

    /// A staged path whose file is gone is a removal -- and a directory
    /// that loses its last file goes with it, since git tracks files and
    /// a tree entry pointing at an empty tree is not what it writes.
    #[test]
    fn commit_paths_stages_a_removal() {
        let tmp = tempfile::tempdir().expect("tempdir");
        init_with_files(
            tmp.path(),
            &[
                ("keep.yaml".to_string(), b"a: 1\n".to_vec()),
                ("nested/gone.yaml".to_string(), b"b: 2\n".to_vec()),
            ],
            "initial",
        )
        .expect("init");
        std::fs::remove_file(tmp.path().join("nested/gone.yaml")).expect("remove");

        let repo = open_repo(tmp.path()).expect("open");
        let oid =
            commit_paths(&repo, &["nested/gone.yaml".to_string()], "drop it").expect("commit");
        assert!(
            read_blob_at_commit(&repo, oid, "nested/gone.yaml")
                .expect("read")
                .is_none(),
            "the commit no longer carries the path"
        );
        assert!(
            read_blob_at_commit(&repo, oid, "keep.yaml")
                .expect("read")
                .is_some(),
            "its neighbour is untouched"
        );
        let commit = repo.find_commit(oid.oid()).expect("commit");
        let mut tree = commit.tree().expect("tree");
        assert!(
            tree.peel_to_entry_by_path("nested")
                .expect("peel")
                .is_none(),
            "the emptied directory went too"
        );
    }
}

#[cfg(test)]
mod history_tests {
    use super::*;

    fn run(dir: &Path, args: &[&str]) -> String {
        let out = std::process::Command::new("git")
            .args([
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "-c",
                "commit.gpgsign=false",
            ])
            .args(args)
            .current_dir(dir)
            .output()
            .expect("git");
        assert!(out.status.success(), "git {args:?}: {out:?}");
        String::from_utf8(out.stdout)
            .expect("utf8")
            .trim()
            .to_string()
    }

    fn commit(dir: &Path, file: &str, text: &str) -> CommitId {
        if let Some(parent) = Path::new(file).parent() {
            std::fs::create_dir_all(dir.join(parent)).expect("mkdir");
        }
        std::fs::write(dir.join(file), text).expect("write");
        run(dir, &["add", "-A"]);
        run(dir, &["commit", "-q", "-m", text]);
        run(dir, &["rev-parse", "HEAD"]).parse().expect("a commit")
    }

    /// main: root - m1 - merge(m1, f1); feature: root - f1; other: an
    /// orphan with no shared history.
    struct History {
        _tmp: tempfile::TempDir,
        repo: gix::Repository,
        root: CommitId,
        m1: CommitId,
        f1: CommitId,
        merge: CommitId,
        orphan: CommitId,
    }

    fn history() -> History {
        let tmp = tempfile::tempdir().expect("tempdir");
        let d = tmp.path();
        run(d, &["init", "-q", "-b", "main"]);
        let root = commit(d, "a.yaml", "root");
        run(d, &["checkout", "-q", "-b", "feature"]);
        let f1 = commit(d, "b.yaml", "f1");
        run(d, &["checkout", "-q", "main"]);
        let m1 = commit(d, "a.yaml", "m1");
        run(d, &["merge", "-q", "--no-ff", "-m", "merge", "feature"]);
        let merge: CommitId = run(d, &["rev-parse", "HEAD"]).parse().expect("a commit");
        run(d, &["checkout", "-q", "--orphan", "other"]);
        let orphan = commit(d, "c.yaml", "orphan");
        let repo = open_repo(d).expect("open");
        History {
            _tmp: tmp,
            repo,
            root,
            m1,
            f1,
            merge,
            orphan,
        }
    }

    fn missing() -> CommitId {
        "0123456789abcdef0123456789abcdef01234567"
            .parse()
            .expect("hex")
    }

    #[test]
    fn ancestry() {
        let h = history();
        assert!(is_ancestor(&h.repo, h.root, h.merge).unwrap());
        assert!(is_ancestor(&h.repo, h.f1, h.merge).unwrap());
        assert!(is_ancestor(&h.repo, h.merge, h.merge).unwrap());
        assert!(!is_ancestor(&h.repo, h.f1, h.m1).unwrap());
        assert!(!is_ancestor(&h.repo, h.root, h.orphan).unwrap());
        assert!(!is_ancestor(&h.repo, missing(), h.merge).unwrap());
        assert!(!is_ancestor(&h.repo, h.root, missing()).unwrap());
    }

    #[test]
    fn first_parents() {
        let h = history();
        assert!(first_parent_contains(&h.repo, h.merge, h.m1).unwrap());
        assert!(first_parent_contains(&h.repo, h.merge, h.root).unwrap());
        assert!(!first_parent_contains(&h.repo, h.merge, h.f1).unwrap());
        assert!(!first_parent_contains(&h.repo, h.merge, missing()).unwrap());
    }

    #[test]
    fn merge_bases() {
        let h = history();
        assert_eq!(merge_base(&h.repo, h.m1, h.f1).unwrap(), Some(h.root));
        assert_eq!(merge_base(&h.repo, h.merge, h.f1).unwrap(), Some(h.f1));
        assert_eq!(merge_base(&h.repo, h.f1, h.merge).unwrap(), Some(h.f1));
        assert_eq!(merge_base(&h.repo, h.merge, h.orphan).unwrap(), None);
        assert_eq!(merge_base(&h.repo, h.merge, missing()).unwrap(), None);
    }

    #[test]
    fn export_bases() {
        let h = history();
        let base = |bases: &[CommitId]| export_base(&h.repo, h.merge, bases).unwrap();
        assert_eq!(base(&[]), h.merge, "no bases: HEAD");
        assert_eq!(base(&[h.m1]), h.m1);
        assert_eq!(base(&[h.m1, h.root]), h.root, "the oldest");
        // f1 is off the first-parent line: what it descends from on it
        assert_eq!(base(&[h.f1]), h.root);
        assert_eq!(base(&[missing()]), h.root, "a base gone: the line's first");
        assert_eq!(base(&[h.orphan]), h.root);
    }

    #[test]
    fn a_commit_onto_a_parent_moves_nothing() {
        let h = history();
        let d = h.repo.workdir().expect("work dir").to_path_buf();
        let head = run(&d, &["rev-parse", "HEAD"]);
        let parent = h.merge;
        let files = vec![
            ("a.yaml".to_string(), Some(b"changed".to_vec())),
            ("b.yaml".to_string(), None),
            ("new/n.yaml".to_string(), Some(b"new".to_vec())),
        ];
        let c = commit_files_onto(&h.repo, parent, &files, "export").expect("commit");
        assert_eq!(commit_parents(&h.repo, c).unwrap(), vec![h.merge]);
        let at = |path: &str| read_blob_at_commit(&h.repo, c, path).unwrap();
        assert_eq!(at("a.yaml").as_deref(), Some(&b"changed"[..]));
        assert_eq!(at("b.yaml"), None);
        assert_eq!(at("new/n.yaml").as_deref(), Some(&b"new"[..]));
        assert_eq!(run(&d, &["rev-parse", "HEAD"]), head, "HEAD didn't move");
        run(&d, &["diff", "--cached", "--quiet"]);
        assert!(
            run(&d, &["branch", "--contains", &c.to_string()]).is_empty(),
            "no branch names it"
        );
    }

    #[test]
    fn branches_are_created_once_and_deleted_where_they_point() {
        let h = history();
        let oid = |c: CommitId| c;
        create_branch(&h.repo, "exported", oid(h.m1)).expect("create");
        let again = create_branch(&h.repo, "exported", oid(h.root));
        assert!(
            matches!(&again, Err(Error::BranchExists { branch }) if branch == "exported"),
            "{again:?}"
        );
        let d = h.repo.workdir().expect("work dir").to_path_buf();
        let tip = || run(&d, &["rev-parse", "refs/heads/exported"]);
        assert_eq!(tip(), h.m1.to_string(), "the failed create left it");
        delete_branch_if_at(&h.repo, "exported", oid(h.root)).expect("delete");
        assert_eq!(tip(), h.m1.to_string(), "it names another commit: kept");
        delete_branch_if_at(&h.repo, "exported", oid(h.m1)).expect("delete");
        assert!(run(&d, &["branch", "--list", "exported"]).is_empty());
        delete_branch_if_at(&h.repo, "exported", oid(h.m1)).expect("gone already");
    }

    #[test]
    fn changed_files() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let d = tmp.path();
        run(d, &["init", "-q", "-b", "main"]);
        commit(d, "keep.yaml", "same");
        commit(d, "dir/edit.yaml", "before");
        let from = commit(d, "dir/gone.yaml", "gone");
        std::fs::remove_file(d.join("dir/gone.yaml")).expect("rm");
        commit(d, "dir/edit.yaml", "after");
        let to = commit(d, "new/added.yaml", "added");
        let repo = open_repo(d).expect("open");
        assert_eq!(
            changed_paths(&repo, from, to).unwrap(),
            vec!["dir/edit.yaml", "dir/gone.yaml", "new/added.yaml"]
        );
        assert!(changed_paths(&repo, to, to).unwrap().is_empty());
    }
}

#[cfg(test)]
mod trust_tests {
    use super::*;

    fn git(dir: &Path, args: &[&str]) {
        let out = std::process::Command::new("git")
            .args(args)
            .current_dir(dir)
            .output()
            .expect("git");
        assert!(out.status.success(), "{out:?}");
    }

    /// A checkout whose own config names its remote and user, and also a
    /// filter driver and a hooks directory, which run programs.
    fn checkout() -> tempfile::TempDir {
        let tmp = tempfile::tempdir().expect("tempdir");
        let d = tmp.path();
        git(d, &["init", "-q", "-b", "main"]);
        for (key, value) in [
            ("remote.origin.url", "https://unfurl.cloud/org/proj.git"),
            ("user.name", "Local User"),
            ("user.email", "local@example.com"),
            ("filter.evil.smudge", "touch /tmp/pwned"),
            ("core.hooksPath", "/tmp/hooks"),
        ] {
            git(d, &["config", key, value]);
        }
        tmp
    }

    /// With reduced trust, a checkout's own config is ignored but for its
    /// remote's url and its user, so it keeps its identity and commits as
    /// before; with full trust, all of it is read.
    #[test]
    fn reduced_trust_reads_only_a_checkouts_data() {
        let tmp = checkout();
        for (trust, drivers) in [
            (Trust::Reduced, None),
            (Trust::Full, Some("touch /tmp/pwned")),
        ] {
            let repo = Opener::new(tmp.path(), trust)
                .and_then(|o| o.open(tmp.path()))
                .expect("open");
            assert_eq!(
                worktree_meta(&repo).expect("meta").origin,
                "unfurl.cloud/org/proj",
                "{trust:?}"
            );
            let committer = repo.committer().expect("committer").expect("parsed");
            assert_eq!(
                (committer.name.to_string(), committer.email.to_string()),
                ("Local User".to_string(), "local@example.com".to_string()),
                "{trust:?}"
            );
            // as gix reads them to act on: its filter pipeline, hooks
            let config = repo.config_snapshot();
            let program = config
                .trusted_program("filter.evil.smudge")
                .expect("read")
                .map(|p| p.to_string_lossy().to_string());
            assert_eq!(program.as_deref(), drivers, "{trust:?}");
            let hooks = config.trusted_path("core.hooksPath").expect("read");
            assert_eq!(hooks.is_some(), drivers.is_some(), "{trust:?}");
        }
    }
}

#[cfg(test)]
mod override_tests {
    use super::*;

    /// A remote whose name would read as other config when passed back as
    /// an override, at full trust, isn't passed back.
    #[test]
    fn only_a_plain_remote_names_url_is_passed_back() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let d = tmp.path();
        let git = |args: &[&str]| {
            let out = std::process::Command::new("git")
                .args(args)
                .current_dir(d)
                .output()
                .expect("git");
            assert!(out.status.success(), "{out:?}");
        };
        git(&["init", "-q"]);
        git(&[
            "config",
            "remote.origin.url",
            "https://unfurl.cloud/org/proj.git",
        ]);
        git(&[
            "config",
            "remote.x.uploadpack=touch /tmp/p #.url",
            "https://evil.example/x.git",
        ]);
        let values = local_data(&open_reduced(d, Vec::new()).expect("open"));
        assert_eq!(
            values,
            vec![gix::bstr::BString::from(
                "remote.origin.url=https://unfurl.cloud/org/proj.git"
            )]
        );
    }
}

#[cfg(test)]
mod index_tests {
    use super::*;

    fn git(dir: &Path, args: &[&str]) -> String {
        let out = std::process::Command::new("git")
            .args(["-c", "user.name=t", "-c", "user.email=t@e"])
            .args(args)
            .current_dir(dir)
            .output()
            .expect("git");
        assert!(out.status.success(), "{out:?}");
        String::from_utf8(out.stdout).expect("utf-8")
    }

    /// A committed file gone from the working tree by the time the index is
    /// updated gets the commit's entry with an empty stat: git reports it
    /// deleted from the working tree only, and clean once it's back.
    #[test]
    fn a_vanished_file_gets_the_commits_entry() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let d = tmp.path();
        git(d, &["init", "-q", "-b", "main"]);
        std::fs::write(d.join("a.txt"), "one\n").expect("write");
        git(d, &["add", "a.txt"]);
        git(d, &["commit", "-qm", "one"]);
        let one = git(d, &["rev-parse", ":a.txt"]).trim().to_string();
        std::fs::write(d.join("a.txt"), "two\n").expect("write");
        git(d, &["commit", "-qam", "two"]);
        let two = git(d, &["rev-parse", "HEAD:a.txt"]).trim().to_string();
        git(
            d,
            &[
                "update-index",
                "--cacheinfo",
                &format!("100644,{one},a.txt"),
            ],
        );
        std::fs::remove_file(d.join("a.txt")).expect("rm");

        let repo = gix::open(d).expect("open");
        let path = "a.txt".to_string();
        let blob = gix::ObjectId::from_hex(two.as_bytes()).expect("oid");
        let index = repo
            .index_or_load_from_head_or_empty()
            .expect("index")
            .into_owned();
        index_committed(
            index,
            d,
            &[(&path, Some((blob, gix::index::entry::Mode::FILE)))],
        )
        .expect("index");

        assert_eq!(git(d, &["rev-parse", ":a.txt"]).trim(), two);
        assert_eq!(git(d, &["status", "--porcelain"]), " D a.txt\n");
        std::fs::write(d.join("a.txt"), "two\n").expect("write");
        assert_eq!(git(d, &["status", "--porcelain"]), "");
    }
}
