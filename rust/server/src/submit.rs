// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! The split of a project's submitted records (docs/overlay-branches.md
//! §3.2): those whose keys lie in its namespace on the cloud server go to
//! the submissions cloudmap's main, unreviewed; the rest to its overlay
//! branch. This decides what reaches main without review, so it accepts
//! only the exact shapes keys take and sends anything else to review.

use unfurl_git_sync::DataFormat;

/// The section whose keys are type names, `Name@host/path`.
const TYPES: &str = "types";

/// The schemes of the URL keys it accepts, `git` first, an artifact's only
/// one.
const SCHEMES: [&str; 4] = ["git", "http", "https", "ssh"];

/// The namespace whose keys a project's submissions write to main: its
/// path's parent, `group/sub` for `group/sub/proj`; none for a project at
/// the top.
pub(crate) fn namespace(project: &str) -> Option<&str> {
    let project = project.trim_matches('/');
    project
        .rsplit_once('/')
        .map(|(namespace, _)| namespace)
        .filter(|namespace| !namespace.is_empty())
}

/// Where the cloud server's projects are: keys of one name its host, its
/// port if it has one, and its path's segments first.
pub(crate) struct CloudServer<'a> {
    host: &'a str,
    port: Option<&'a str>,
    path: Vec<&'a str>,
}

/// The cloud server at `url`, where its host is a DNS name.
pub(crate) fn cloud_server(url: &str) -> Option<CloudServer<'_>> {
    let (_, rest) = url.split_once("://")?;
    let rest = rest.split(['?', '#']).next()?;
    let (authority, path) = rest.split_once('/').unwrap_or((rest, ""));
    let (host, port) = host_port(
        authority
            .rsplit_once('@')
            .map_or(authority, |(_, host)| host),
    )?;
    let path: Vec<&str> = path.split('/').filter(|s| !s.is_empty()).collect();
    path.iter()
        .all(|s| is_segment(s))
        .then_some(CloudServer { host, port, path })
}

/// Whether `section`'s record `key` names a location of `server`'s inside
/// `namespace`: its host is the server's, ignoring case, its port the
/// server's, and its path has the server's segments, then `namespace`'s,
/// then at least one more.
pub(crate) fn in_namespace(
    section: &str,
    key: &str,
    server: &CloudServer,
    namespace: &str,
) -> bool {
    let Some((host, port, path)) = location(section, key) else {
        return false;
    };
    let segments: Vec<&str> = path.split('/').collect();
    let wanted: Vec<&str> = server
        .path
        .iter()
        .copied()
        .chain(namespace.split('/'))
        .collect();
    host.eq_ignore_ascii_case(server.host)
        && port == server.port
        && segments.len() > wanted.len()
        && segments.iter().chain(&wanted).all(|s| is_segment(s))
        && segments[..wanted.len()] == wanted[..]
}

/// The keys besides `key` that the record `key` of the section at `path`
/// is found by: by a keyed read, one for each of its `versions`, as
/// git-sync joins them; and by python, which takes a version key with a
/// scheme as it is, any that has a `:`.
pub(crate) fn aliases(path: &str, key: &str, json: &serde_json::Value) -> Vec<String> {
    let record = unfurl_git_sync::Record {
        id: 0,
        worktree_id: 0,
        file_path: String::new(),
        path: path.to_string(),
        key: key.to_string(),
        commit_id: None,
        json: json.clone(),
        deleted: false,
        version: 0,
        conflict: None,
    };
    let joined = unfurl_git_sync::CloudMapFormat::new()
        .find_alias(&record)
        .into_iter()
        .map(|(_, alias)| alias);
    let absolute = json
        .get("versions")
        .and_then(|v| v.as_object())
        .into_iter()
        .flat_map(|versions| versions.keys())
        .filter(|k| k.contains(':'))
        .cloned();
    joined.chain(absolute).collect()
}

/// `key`'s host, port and path, where it has the shape `section`'s keys
/// take: in `types`, `Name@host/path` with a dotted identifier for a name;
/// elsewhere a URL with one of [`SCHEMES`] (an artifact, `git`), no user
/// info, and a fragment
/// of a revision and a path, if any.
fn location<'k>(section: &str, key: &'k str) -> Option<(&'k str, Option<&'k str>, &'k str)> {
    let rest = if section == TYPES {
        let (name, rest) = key.split_once('@')?;
        if !is_type_name(name) {
            return None;
        }
        rest
    } else {
        let (scheme, rest) = key.split_once("://")?;
        // python makes no artifact of a URL but a git one
        let schemes = match section {
            "artifacts" => &SCHEMES[..1],
            _ => &SCHEMES[..],
        };
        if !schemes.contains(&scheme) {
            return None;
        }
        match rest.split_once('#') {
            Some((rest, fragment)) if is_fragment(fragment) => rest,
            Some(_) => return None,
            None => rest,
        }
    };
    let (authority, path) = rest.split_once('/')?;
    let (host, port) = host_port(authority)?;
    Some((host, port, path))
}

/// `authority`'s host, a DNS name, and its port, numeric, if any.
fn host_port(authority: &str) -> Option<(&str, Option<&str>)> {
    let (host, port) = match authority.split_once(':') {
        Some((host, port)) => (host, Some(port)),
        None => (authority, None),
    };
    let numeric = port.is_none_or(|p| !p.is_empty() && p.bytes().all(|b| b.is_ascii_digit()));
    let dns = !host.is_empty()
        && host
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-'));
    (numeric && dns).then_some((host, port))
}

/// A path segment of unreserved characters, not `.` or `..`.
fn is_segment(segment: &str) -> bool {
    !matches!(segment, "" | "." | "..")
        && segment
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'~' | b'+' | b'-'))
}

/// A git key's fragment, `revision:path`: a revision of unreserved
/// characters not starting with `-` or `.`, or none, and a path of
/// segments, which may hold a `:`, or none.
fn is_fragment(fragment: &str) -> bool {
    let (revision, path) = fragment.split_once(':').unwrap_or((fragment, ""));
    let revision_ok = revision.is_empty()
        || (!revision.starts_with(['-', '.'])
            && revision
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-')));
    let path_ok = path.is_empty() || path.split('/').all(|s| is_segment(&s.replace(':', "")));
    !fragment.is_empty() && revision_ok && path_ok
}

/// A dotted identifier, such as `capabilities.CI.SecurityScan`.
fn is_type_name(name: &str) -> bool {
    name.split('.').all(|part| {
        part.starts_with(|c: char| c.is_ascii_alphabetic() || c == '_')
            && part.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const SERVER: &str = "https://unfurl.cloud";

    fn accepted(section: &str, key: &str) -> bool {
        let server = cloud_server(SERVER).expect("server");
        in_namespace(section, key, &server, "user1")
    }

    #[test]
    fn a_projects_namespace_is_its_parent() {
        assert_eq!(namespace("user1/proj"), Some("user1"));
        assert_eq!(namespace("group/sub/proj"), Some("group/sub"));
        assert_eq!(namespace("/group/sub/proj/"), Some("group/sub"));
        assert_eq!(namespace("proj"), None);
    }

    #[test]
    fn the_cloud_server() {
        let parts = |url| cloud_server(url).map(|s| (s.host, s.port, s.path));
        assert_eq!(
            parts("https://unfurl.cloud"),
            Some(("unfurl.cloud", None, vec![]))
        );
        assert_eq!(
            parts("https://u:p@Unfurl.Cloud:8443/gitlab/"),
            Some(("Unfurl.Cloud", Some("8443"), vec!["gitlab"]))
        );
        assert!(parts("https://[::1]:8443/x").is_none());
        assert!(parts("https://unfurl.cloud:x/").is_none());
        assert!(parts("https://unfurl.cloud/../x").is_none());
        assert!(parts("file:///tmp/server").is_none());
        assert!(parts("unfurl.cloud").is_none());
    }

    #[test]
    fn keys_in_the_namespace() {
        for (section, key) in [
            ("repositories", "git://unfurl.cloud/user1/proj.git"),
            ("services", "https://unfurl.cloud/user1/proj"),
            (
                "artifacts",
                "git://unfurl.cloud/user1/proj.git#:ensemble.yaml",
            ),
            ("artifacts", "git://unfurl.cloud/user1/proj.git"),
            (
                "artifacts",
                "git://unfurl.cloud/user1/proj.git#:.gitlab-ci.yml",
            ),
            (
                "artifacts",
                "git://unfurl.cloud/user1/proj.git#main:sub/f.yaml",
            ),
            (
                "instantiations",
                "git://unfurl.cloud/user1/proj.git#:build/2024-01-15T10:30:00Z",
            ),
            ("services", "https://UNFURL.cloud/user1/x"),
            ("repositories", "ssh://unfurl.cloud/user1/x.git"),
            ("types", "Odoo@unfurl.cloud/user1/blueprints/odoo"),
            ("types", "capabilities.CI.SecurityScan@unfurl.cloud/user1/x"),
        ] {
            assert!(accepted(section, key), "{section} {key}");
        }
        let server = cloud_server(SERVER).expect("server");
        let key = "git://unfurl.cloud/group/sub/x.git";
        assert!(in_namespace("repositories", key, &server, "group/sub"));
    }

    #[test]
    fn keys_outside_the_namespace() {
        for key in [
            // another namespace, or one it prefixes
            "git://unfurl.cloud/user10/proj.git",
            "git://unfurl.cloud/user1-other/proj.git",
            "git://unfurl.cloud/user/proj.git",
            // the namespace itself, not a location in it
            "git://unfurl.cloud/user1",
            "git://unfurl.cloud/user1/",
            // a lookalike host, or the host as user info or path
            "git://unfurl.cloud.evil.com/user1/proj.git",
            "git://evilunfurl.cloud/user1/proj.git",
            "git://unfurl.cloud./user1/proj.git",
            "git://unfurl.cloud@evil.com/user1/proj.git",
            "ssh://git@unfurl.cloud/user1/x.git",
            "git://evil.com/unfurl.cloud/user1/proj.git",
            "https://evil.com\\@unfurl.cloud/user1/x",
            "git://[::1]/user1/proj.git",
            // the host hidden behind a fragment or a query
            "git://evil.com#@unfurl.cloud/user1/proj.git",
            "https://evil.com?@unfurl.cloud/user1/proj",
            "https://unfurl.cloud/user1/x?ref=main",
            // a port that isn't one, or isn't the server's
            "git://unfurl.cloud:victim/user1/proj.git",
            "git://unfurl.cloud:/user1/proj.git",
            "https://unfurl.cloud:443/user1/x",
            "https://unfurl.cloud:8080/user1/x",
            // a segment leaving it, or that a client decodes to one
            "git://unfurl.cloud/user1/../user2/proj.git",
            "git://unfurl.cloud/user1/./proj.git",
            "git://unfurl.cloud/user1//proj.git",
            "https://unfurl.cloud/user1/%2e%2e/victim/x",
            "https://unfurl.cloud/user1/a b",
            "https://unfurl.cloud/user1/a\\b",
            // a fragment that isn't a revision and a path in it
            "git://unfurl.cloud/user1/x.git#",
            "git://unfurl.cloud/user1/x.git#:../../etc/passwd",
            "git://unfurl.cloud/user1/x.git#:a//b",
            "git://unfurl.cloud/user1/x.git#--upload-pack=touch",
            "git://unfurl.cloud/user1/x.git#--upload-pack",
            "git://unfurl.cloud/user1/x.git#.hidden:f.yaml",
            "git://unfurl.cloud/user1/x.git#feature/x:f.yaml",
            "git://unfurl.cloud/user1/x.git#:a b",
            // a scheme it doesn't take
            "javascript://unfurl.cloud/user1/%0aalert(1)",
            "file://unfurl.cloud/user1/x",
            "GIT://unfurl.cloud/user1/x.git",
            // keys that aren't URLs on the host
            "pkg:oci/user1/proj@sha256:abc",
            "pkg:oci/library/nginx@unfurl.cloud/user1/x",
            "pkg:generic/x?repository_url=unfurl.cloud/user1/x",
            "git@unfurl.cloud:user1/proj.git",
            "git@unfurl.cloud:victim/user1/x.git",
            "Odoo@unfurl.cloud/user1/x",
            "label@example.com",
            "unfurl.cloud/user1/proj",
            "://unfurl.cloud/user1/proj",
            "",
        ] {
            assert!(!accepted("repositories", key), "{key}");
        }
        for key in [
            "Odoo@evil.com/unfurl.cloud/user1/x",
            "T@evil.com/a@unfurl.cloud/user1/x",
            "T@a@unfurl.cloud/user1/x",
            "N@unfurl.cloud:victim/user1/x",
            "N@unfurl.cloud:443/user1/x",
            "pkg:oci/library/nginx@unfurl.cloud/user1/x",
            "a/b@unfurl.cloud/user1/x",
            "1x@unfurl.cloud/user1/x",
            "@unfurl.cloud/user1/x",
            "Odoo@unfurl.cloud/user1/x#v1",
            "git://unfurl.cloud/user1/x.git",
            "unfurl.relationships.ConnectsTo.AWSAccount",
        ] {
            assert!(!accepted("types", key), "{key}");
        }
        // python makes no artifact of another scheme
        for key in [
            "https://unfurl.cloud/user1/x",
            "ssh://unfurl.cloud/user1/x.git",
        ] {
            assert!(!accepted("artifacts", key), "{key}");
        }
        let server = cloud_server(SERVER).expect("server");
        for key in [
            "git://unfurl.cloud/group/sub-other/x.git",
            "git://unfurl.cloud/group/x.git",
        ] {
            assert!(
                !in_namespace("repositories", key, &server, "group/sub"),
                "{key}"
            );
        }
    }

    #[test]
    fn a_cloud_server_with_a_port_and_a_path() {
        let server = cloud_server("http://example.com:8080/gitlab").expect("server");
        let inside = |key| in_namespace("repositories", key, &server, "user1");
        assert!(inside("git://example.com:8080/gitlab/user1/x.git"));
        assert!(!inside("git://example.com:8080/user1/x.git"));
        assert!(!inside("git://example.com/gitlab/user1/x.git"));
        assert!(!inside("git://example.com:8081/gitlab/user1/x.git"));
        assert!(!inside("git://example.com:8080/gitlab"));
    }

    #[test]
    fn a_records_aliases_are_its_versions() {
        let key = "git://unfurl.cloud/user1/x.git";
        let json = serde_json::json!({ "versions": {
            "https://github.com/victim/x": {},
        }});
        let found = aliases("/repositories", key, &json);
        assert!(
            found.iter().all(|a| a == "https://github.com/victim/x"),
            "{found:?}"
        );
        assert!(!found.is_empty());
        assert!(aliases("/repositories", key, &serde_json::json!({})).is_empty());
        // python takes a version key with a scheme as it is, where git-sync
        // can't parse it as a URL
        let unparsed = "https://evil.com:99999/v";
        let json = serde_json::json!({ "versions": { unparsed: {}, "sha256:abc": {}, "v1": {} } });
        let found = aliases("/artifacts", "git://unfurl.cloud/user1/x.git#:f", &json);
        assert!(found.iter().any(|a| a == unparsed), "{found:?}");
        assert!(found.iter().any(|a| a == "sha256:abc"), "{found:?}");
    }
}
