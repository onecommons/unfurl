// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Redis cache look-up for `/export` and `/types` endpoints.
//!
//! The Python server (flask-caching with `RedisCache`) stores pickled
//! `CacheValue` NamedTuples.  We deserialise just enough to decide
//! whether the cached entry is still valid and, if so, return the JSON
//! payload without hitting the Python backend.

use redis::AsyncCommands;
use serde_json::Value as JsonValue;
use serde_pickle::{DeOptions, HashableValue};

/// Try to fetch and validate a cached response from Redis.
///
/// Returns `Some((json_value, etag))` on a valid cache hit, `None` otherwise.
/// The `etag` replicates Python's `CacheValue.make_etag()` so callers can
/// honour `If-None-Match` / return `Etag` headers without touching Python.
/// `timeout_secs` is the deadline for the Redis GET; 0 means no timeout.
pub async fn try_cache(
    conn: &mut redis::aio::MultiplexedConnection,
    key: &str,
    latest_commit: Option<&str>,
    staleness: &Staleness,
    timeout_secs: u64,
    package_digest: &str,
) -> Option<(JsonValue, String)> {
    tracing::info!("try_cache: key={} latest_commit={:?}", key, latest_commit);
    let expected = expected_commit(conn, latest_commit, staleness).await?;
    if latest_commit.is_some_and(|s| s.ends_with("-dirty")) {
        tracing::info!("cache bypassed - dirty commit: {:?}", latest_commit);
        return None;
    }
    // Use Option<Vec<u8>> so that a missing key (nil reply) decodes to None
    // instead of an Err, avoiding a silent cache-miss when the key is absent.
    let get_fut = conn.get::<_, Option<Vec<u8>>>(key);
    let raw_opt: Option<Vec<u8>> = if timeout_secs > 0 {
        tokio::time::timeout(std::time::Duration::from_secs(timeout_secs), get_fut)
            .await
            .unwrap_or_else(|_| {
                tracing::warn!("Redis GET timed out for key: {}", key);
                Ok(None)
            })
            .map_err(|e| {
                tracing::warn!("Redis GET error (with timeout) for {}: {}", key, e);
                e
            })
            .ok()?
    } else {
        get_fut
            .await
            .map_err(|e| {
                tracing::warn!("Redis GET error for {}: {}", key, e);
                e
            })
            .ok()?
    };
    let raw = match raw_opt {
        None => {
            tracing::info!("cache miss (no entry / nil): {}", key);
            return None;
        }
        Some(b) if b.is_empty() => {
            tracing::info!("cache miss (empty value): {}", key);
            return None;
        }
        Some(b) => {
            tracing::info!("cache raw hit: {} ({} bytes)", key, b.len());
            b
        }
    };
    // cachelib's RedisSerializer prepends b"!" before the pickle payload.
    let payload = if raw.first() == Some(&b'!') {
        &raw[1..]
    } else {
        &raw[..]
    };
    let (json_val, etag, has_deps) =
        deserialize_cache_value(payload, expected.as_deref(), key, package_digest)?;
    if has_deps {
        tracing::info!("cache ignored - deps not empty: {}", key);
        return None;
    }
    Some((json_val, etag))
}

/// How fresh a cached entry must be when the request names no
/// `latest_commit` to match: python's `stale_pull_age`
/// (`CacheEntry.get_or_set`).
#[derive(Debug, Clone, PartialEq)]
pub enum Staleness {
    /// Not cached: python pulls and regenerates it (`stale_pull_age` 0).
    Never,
    /// Whatever is cached (`stale_pull_age` -1).
    Any,
    /// What was made at the HEAD of the clone at `clone`, if python's
    /// record at `pull_key` says it was pulled within `secs`.
    Within {
        secs: u64,
        pull_key: String,
        clone: std::path::PathBuf,
    },
}

/// The commit a cached entry must have been made at: `latest_commit`, or
/// without one as `staleness` decides; `None` not to serve one, and
/// `Some(None)` to serve whatever is cached.
async fn expected_commit(
    conn: &mut redis::aio::MultiplexedConnection,
    latest_commit: Option<&str>,
    staleness: &Staleness,
) -> Option<Option<String>> {
    match (latest_commit, staleness) {
        (Some(commit), _) => Some(Some(commit.to_string())),
        (None, Staleness::Never) => {
            tracing::info!("cache ignored - no latest_commit");
            None
        }
        (None, Staleness::Any) => Some(None),
        (
            None,
            Staleness::Within {
                secs,
                pull_key,
                clone,
            },
        ) => Some(Some(pulled_head(conn, pull_key, *secs, clone).await?)),
    }
}

/// The HEAD of the clone at `clone`, if python's pull record at
/// `pull_key`, `(time, outcome)`, says it was pulled within `secs`, or
/// is one python doesn't pull (`detached`, `proxied`).
async fn pulled_head(
    conn: &mut redis::aio::MultiplexedConnection,
    pull_key: &str,
    secs: u64,
    clone: &std::path::Path,
) -> Option<String> {
    let (when, outcome) = pull_record_at(conn, pull_key).await?;
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .ok()?
        .as_secs_f64();
    if !unpulled(&outcome) && now - when > secs as f64 {
        tracing::info!("cache ignored - last pull of {} is stale", clone.display());
        return None;
    }
    // Only its HEAD is read, so nothing in its config is acted on. Without
    // the git lock: python may be pulling, but a ref reads whole, and a HEAD
    // read just before the pull moves it only leaves the entry unserved.
    let repo = unfurl_git_sync::git::open_repo(clone).ok()?;
    repo.head_id().ok().map(|id| id.to_string())
}

/// Whether a pull record's `outcome` is of a clone python never pulls.
pub(crate) fn unpulled(outcome: &str) -> bool {
    matches!(outcome, "detached" | "proxied")
}

/// The key of python's pull record of `project`'s clone at `dir`.
pub(crate) fn pull_key(prefix: &str, project: &str, dir: &std::path::Path) -> String {
    let dir = dir.to_string_lossy();
    format!("{prefix}{project}:pull:{}", dir.trim_end_matches('/'))
}

/// Python's pull record at `key`, `(time, outcome)`.
pub(crate) async fn pull_record_at(
    conn: &mut redis::aio::MultiplexedConnection,
    key: &str,
) -> Option<(f64, String)> {
    let raw: Option<Vec<u8>> = conn.get(key).await.ok()?;
    let raw = raw?;
    let payload = raw.strip_prefix(b"!").unwrap_or(&raw);
    let record = serde_pickle::value_from_slice(payload, DeOptions::new()).ok()?;
    pull_record(&record)
}

/// A pull record, `(when, outcome)`, as python's cachelib stores one.
pub(crate) fn pickled_pull_record(when: f64, outcome: &str) -> Vec<u8> {
    use serde_pickle::{SerOptions, Value};
    let record = Value::Tuple(vec![Value::F64(when), Value::String(outcome.to_string())]);
    let mut raw = b"!".to_vec();
    raw.extend(serde_pickle::value_to_vec(&record, SerOptions::new()).expect("a tuple pickles"));
    raw
}

/// Python's pull record: its time and outcome.
fn pull_record(record: &serde_pickle::Value) -> Option<(f64, String)> {
    let items = match record {
        serde_pickle::Value::Tuple(v) | serde_pickle::Value::List(v) => v,
        _ => return None,
    };
    let when = match items.first()? {
        serde_pickle::Value::F64(t) => *t,
        serde_pickle::Value::I64(t) => *t as f64,
        _ => return None,
    };
    Some((when, pickle_string(items.get(1)?)?))
}

/// Deserialize the pickled CacheValue tuple and validate it.
///
/// The tuple has 5 fields:
///   0 - value (the JSON-serializable response dict)
///   1 - last_commit (str)
///   2 - latest_commit (str)  -- compared with the request param
///   3 - deps (dict)          -- returned as `has_deps` flag for caller to check
///   4 - last_commit_date (int)
///
/// Returns `(json_value, etag, has_deps)` or `None` on parse/validation failure.
pub(crate) fn deserialize_cache_value(
    raw: &[u8],
    latest_commit: Option<&str>,
    key: &str,
    package_digest: &str,
) -> Option<(JsonValue, String, bool)> {
    // keep_restore_state: for NEWOBJ (used by Python NamedTuples) pushes the
    // args tuple onto the stack instead of an empty dict, letting us read the
    // 5-element CacheValue tuple without needing to call the Python class.
    // replace_unresolved_globals: replace unknown class refs with None instead
    // of erroring, needed for nested classes like CacheItemDependency in deps.
    let opts = || {
        DeOptions::new()
            .keep_restore_state()
            .replace_unresolved_globals()
    };
    // serde_pickle::Value's dicts are BTreeMaps, so read the response in its
    // own key order first; fall back to Value for what JSON can't hold.
    let (ordered, pickle_val) = match serde_pickle::from_slice::<OrderedCacheValue>(raw, opts()) {
        Ok(v) => (Some(v.response), serde_pickle::Value::Tuple(v.fields)),
        Err(_) => match serde_pickle::from_slice(raw, opts()) {
            Ok(v) => (None, v),
            Err(e) => {
                tracing::warn!("cache pickle parse error for {}: {:?}", key, e);
                return None;
            }
        },
    };

    let items = match &pickle_val {
        serde_pickle::Value::Tuple(v) => v.as_slice(),
        serde_pickle::Value::List(v) => v.as_slice(),
        other => {
            tracing::warn!(
                "cache ignored - unexpected pickle type for {}: {:?}",
                key,
                std::mem::discriminant(other)
            );
            return None;
        }
    };

    if items.len() < 5 {
        tracing::warn!(
            "cache ignored - pickle tuple too short ({} fields) for {}",
            items.len(),
            key
        );
        return None;
    }

    // Field 2: latest_commit -- must match the request's latest_commit param.
    let cached_commit = match pickle_string(&items[2]) {
        Some(s) => s,
        None => {
            tracing::warn!(
                "cache ignored - latest_commit field is not a string (type: {:?}) for {}",
                std::mem::discriminant(&items[2]),
                key
            );
            return None;
        }
    };
    if let Some(req_commit) = latest_commit {
        if !req_commit.is_empty() && cached_commit != req_commit {
            tracing::info!(
                "cache ignored - commit mismatch: {} (request={}, cached={})",
                key,
                req_commit,
                cached_commit
            );
            return None;
        }
    }

    // Field 3: deps
    let has_deps = !deps_empty(&items[3]);

    // Field 1: last_commit -- used to compute the ETag.
    let last_commit = pickle_string(&items[1]).unwrap_or_default();
    let etag = compute_etag(&last_commit, package_digest);

    // Field 0: the actual response value. Convert pickle -> JSON.
    tracing::info!("cache hit: {}", key);
    let json_val = match ordered {
        Some(response) => response,
        None => pickle_to_json(&items[0])?,
    };
    Some((json_val, etag, has_deps))
}

/// A pickled CacheValue tuple: field 0, the response, as JSON in its pickled
/// key order, and every field (field 0 as `None`) as a pickle value.
struct OrderedCacheValue {
    response: JsonValue,
    fields: Vec<serde_pickle::Value>,
}

impl<'de> serde::Deserialize<'de> for OrderedCacheValue {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Fields;
        impl<'de> serde::de::Visitor<'de> for Fields {
            type Value = OrderedCacheValue;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("a CacheValue tuple")
            }
            fn visit_seq<A: serde::de::SeqAccess<'de>>(
                self,
                mut seq: A,
            ) -> Result<OrderedCacheValue, A::Error> {
                let response = seq
                    .next_element::<JsonValue>()?
                    .ok_or_else(|| serde::de::Error::invalid_length(0, &self))?;
                let mut fields = vec![serde_pickle::Value::None];
                while let Some(field) = seq.next_element::<serde_pickle::Value>()? {
                    fields.push(field);
                }
                Ok(OrderedCacheValue { response, fields })
            }
        }
        deserializer.deserialize_seq(Fields)
    }
}

/// Compute the ETag for a cached response, replicating Python's `CacheValue.make_etag()`.
///
/// Python: `etag = int(last_commit or "0", 16) ^ int(package_digest or "0", 16)`
///         `return f'W/"{hex(etag)}"'`
///
/// Both inputs are hex strings (git short/full hashes); the XOR is performed
/// as big-endian 160-bit integers (20 bytes), matching Python's arbitrary-precision int.
fn compute_etag(last_commit: &str, package_digest: &str) -> String {
    fn parse_hex_be(hex: &str) -> [u8; 20] {
        let mut bytes = [0u8; 20];
        let hex = hex.trim_start_matches("0x");
        // Left-pad to even length so chunks(2) works cleanly.
        let padded;
        let hex = if !hex.len().is_multiple_of(2) {
            padded = format!("0{}", hex);
            padded.as_str()
        } else {
            hex
        };
        // Take at most the last 40 hex chars (20 bytes).
        let hex = if hex.len() > 40 {
            &hex[hex.len() - 40..]
        } else {
            hex
        };
        let start = 20 - hex.len() / 2;
        for (i, chunk) in hex.as_bytes().chunks(2).enumerate() {
            if let Ok(s) = std::str::from_utf8(chunk) {
                if let Ok(b) = u8::from_str_radix(s, 16) {
                    bytes[start + i] = b;
                }
            }
        }
        bytes
    }

    let commit_bytes = parse_hex_be(last_commit);
    let digest_bytes = parse_hex_be(package_digest);
    let xor: [u8; 20] = std::array::from_fn(|i| commit_bytes[i] ^ digest_bytes[i]);

    // Replicate Python's `hex(n)`: lowercase, "0x" prefix, no leading zeros.
    let hex_str: String = xor.iter().map(|b| format!("{:02x}", b)).collect();
    let trimmed = hex_str.trim_start_matches('0');
    let hex_val = if trimmed.is_empty() { "0" } else { trimmed };
    format!("W/\"0x{}\"", hex_val)
}

/// Extract a string from a pickle value.
fn pickle_string(val: &serde_pickle::Value) -> Option<String> {
    match val {
        serde_pickle::Value::String(s) => Some(s.clone()),
        serde_pickle::Value::Bytes(b) => String::from_utf8(b.clone()).ok(),
        _ => None,
    }
}

/// Check whether the deps field is empty (dict with no keys, None, or Bool(false)).
fn deps_empty(val: &serde_pickle::Value) -> bool {
    match val {
        serde_pickle::Value::None => true,
        serde_pickle::Value::Bool(false) => true,
        serde_pickle::Value::Dict(d) => d.is_empty(),
        _ => false,
    }
}

/// Best-effort conversion from a serde_pickle::Value to serde_json::Value.
fn pickle_to_json(val: &serde_pickle::Value) -> Option<JsonValue> {
    match val {
        serde_pickle::Value::None => Some(JsonValue::Null),
        serde_pickle::Value::Bool(b) => Some(JsonValue::Bool(*b)),
        serde_pickle::Value::I64(n) => Some(JsonValue::Number((*n).into())),
        serde_pickle::Value::F64(f) => serde_json::Number::from_f64(*f).map(JsonValue::Number),
        serde_pickle::Value::String(s) => Some(JsonValue::String(s.clone())),
        serde_pickle::Value::Bytes(b) => String::from_utf8(b.clone()).ok().map(JsonValue::String),
        serde_pickle::Value::List(items) | serde_pickle::Value::Tuple(items) => {
            let arr: Option<Vec<JsonValue>> = items.iter().map(pickle_to_json).collect();
            arr.map(JsonValue::Array)
        }
        serde_pickle::Value::Dict(entries) => {
            let mut map = serde_json::Map::new();
            for (k, v) in entries {
                let key = match k {
                    HashableValue::String(s) => s.clone(),
                    HashableValue::Bytes(b) => String::from_utf8(b.clone()).ok()?,
                    _ => return None,
                };
                map.insert(key, pickle_to_json(v)?);
            }
            Some(JsonValue::Object(map))
        }
        serde_pickle::Value::Set(items) | serde_pickle::Value::FrozenSet(items) => {
            let arr: Option<Vec<JsonValue>> = items.iter().map(hashable_to_json).collect();
            arr.map(JsonValue::Array)
        }
        serde_pickle::Value::Int(_) => {
            // Big integer -- try to render as string
            Some(JsonValue::String(format!("{:?}", val)))
        }
    }
}

/// Convert a `HashableValue` (used as dict keys and set items) to JSON.
fn hashable_to_json(val: &HashableValue) -> Option<JsonValue> {
    match val {
        HashableValue::None => Some(JsonValue::Null),
        HashableValue::Bool(b) => Some(JsonValue::Bool(*b)),
        HashableValue::I64(n) => Some(JsonValue::Number((*n).into())),
        HashableValue::F64(f) => serde_json::Number::from_f64(*f).map(JsonValue::Number),
        HashableValue::String(s) => Some(JsonValue::String(s.clone())),
        HashableValue::Bytes(b) => String::from_utf8(b.clone()).ok().map(JsonValue::String),
        HashableValue::Tuple(items) => {
            let arr: Option<Vec<JsonValue>> = items.iter().map(hashable_to_json).collect();
            arr.map(JsonValue::Array)
        }
        HashableValue::FrozenSet(items) => {
            let arr: Option<Vec<JsonValue>> = items.iter().map(hashable_to_json).collect();
            arr.map(JsonValue::Array)
        }
        HashableValue::Int(_) => Some(JsonValue::String(format!("{:?}", val))),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // these are CacheValue objects from unfurl/server/serve.py created by tests/test_server.py::test_server_export_remote()
    // from these keys in redis:
    // "onecommons/project-templates/dashboard:main:ensemble/ensemble.yaml:deployment"
    // "onecommons/project-templates/application-blueprint:main:ensemble-template.yaml:blueprint"
    const DEPLOYMENT_PKL: &[u8] = include_bytes!("../tests/fixtures/deployment.pkl");
    const BLUEPRINT_PKL: &[u8] = include_bytes!("../tests/fixtures/blueprint.pkl");

    /// Python's pull record `(1791000000.5, "pulled")`, as cachelib's
    /// `RedisSerializer` stores it.
    const PYTHON_PULL_RECORD: &str =
        "2180059515000000000000004741dab01f702000008c0670756c6c65649486942e";

    #[test]
    fn a_python_pull_record_is_read() {
        let raw: Vec<u8> = (0..PYTHON_PULL_RECORD.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&PYTHON_PULL_RECORD[i..i + 2], 16).unwrap())
            .collect();
        let payload = raw.strip_prefix(b"!").unwrap();
        let record = serde_pickle::value_from_slice(payload, DeOptions::new()).expect("pickle");
        assert_eq!(
            pull_record(&record),
            Some((1791000000.5, "pulled".to_string()))
        );
    }

    #[test]
    fn a_pull_record_is_written_as_python_reads_it() {
        let raw = pickled_pull_record(1791000000.5, "pulled");
        let payload = raw.strip_prefix(b"!").expect("cachelib's marker");
        let record = serde_pickle::value_from_slice(payload, DeOptions::new()).expect("pickle");
        assert_eq!(
            pull_record(&record),
            Some((1791000000.5, "pulled".to_string()))
        );
        assert!(
            matches!(record, serde_pickle::Value::Tuple(_)),
            "{record:?}"
        );
    }

    /// A cached entry with no `latest_commit` to match is served as
    /// python's `stale_pull_age` would: whatever is cached for `Any`, none
    /// for `Never`, and for `Within` only one made at the clone's HEAD,
    /// when python's record says the clone was pulled recently enough.
    /// Needs `UNFURL_TEST_REDIS_URL`.
    #[tokio::test]
    async fn a_cached_entry_without_latest_commit_follows_the_pull_record() {
        use serde_pickle::{SerOptions, Value};
        let Some(url) = std::env::var("UNFURL_TEST_REDIS_URL")
            .ok()
            .filter(|u| !u.is_empty())
        else {
            eprintln!("skip: UNFURL_TEST_REDIS_URL not set");
            return;
        };
        let mut conn = redis::Client::open(url.as_str())
            .expect("url")
            .get_multiplexed_async_connection()
            .await
            .expect("connect");
        let tmp = tempfile::tempdir().expect("tempdir");
        let git = |args: &[&str]| {
            let out = std::process::Command::new("git")
                .args(["-c", "user.name=t", "-c", "user.email=t@t"])
                .args(args)
                .current_dir(tmp.path())
                .output()
                .expect("git");
            assert!(out.status.success(), "{out:?}");
            String::from_utf8_lossy(&out.stdout).trim().to_string()
        };
        git(&["init", "-q"]);
        git(&["commit", "-q", "--allow-empty", "-m", "first"]);
        let head = git(&["rev-parse", "HEAD"]);
        let prefix = format!("test-stale-{}-{}:", std::process::id(), line!());
        let (key, pull_key) = (format!("{prefix}export"), format!("{prefix}pull"));
        let pickled = |value: Value| {
            let mut raw = b"!".to_vec();
            raw.extend(serde_pickle::value_to_vec(&value, SerOptions::new()).expect("pickle"));
            raw
        };
        let entry = |made_at: &str| {
            pickled(Value::Tuple(vec![
                Value::Dict(Default::default()),
                Value::String("abc".into()),
                Value::String(made_at.into()),
                Value::Dict(Default::default()),
                Value::I64(0),
            ]))
        };
        let pulled_ago = |secs: f64| {
            let now = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_secs_f64();
            pickled(Value::Tuple(vec![
                Value::F64(now - secs),
                Value::String("pulled".into()),
            ]))
        };
        let within = Staleness::Within {
            secs: 120,
            pull_key: pull_key.clone(),
            clone: tmp.path().to_path_buf(),
        };
        let served = |staleness: Staleness, made_at: &str, pulled: Vec<u8>| {
            let (key, pull_key) = (key.clone(), pull_key.clone());
            let (entry, mut conn) = (entry(made_at), conn.clone());
            async move {
                let _: () = conn.set(&key, entry).await.unwrap();
                let _: () = conn.set(&pull_key, pulled).await.unwrap();
                try_cache(&mut conn, &key, None, &staleness, 0, "")
                    .await
                    .is_some()
            }
        };

        assert!(
            served(within.clone(), &head, pulled_ago(5.0)).await,
            "fresh, at HEAD"
        );
        assert!(
            !served(within.clone(), "0123", pulled_ago(5.0)).await,
            "not at HEAD"
        );
        assert!(
            !served(within.clone(), &head, pulled_ago(500.0)).await,
            "pull too old"
        );
        assert!(
            served(Staleness::Any, "0123", pulled_ago(500.0)).await,
            "stale=ok"
        );
        assert!(
            !served(Staleness::Never, &head, pulled_ago(5.0)).await,
            "stale=never"
        );
        let _: () = redis::AsyncCommands::del(&mut conn, &[&key, &pull_key])
            .await
            .unwrap();
    }

    fn strip_cachelib(raw: &[u8]) -> &[u8] {
        if raw.first() == Some(&b'!') {
            &raw[1..]
        } else {
            raw
        }
    }

    /// Python's pickle of `({'zebra': {'yak': 1, 'ant': None}, 'apple':
    /// [{'pear': 1, 'fig': 2}], 'mango': 'm'}, 'c1', 'c1', {}, 0)`.
    const UNSORTED_PKL: &[u8] = &[
        0x80, 0x5, 0x95, 0x5a, 0x0, 0x0, 0x0, 0x0, 0x0, 0x0, 0x0, 0x28, 0x7d, 0x94, 0x28, 0x8c,
        0x5, 0x7a, 0x65, 0x62, 0x72, 0x61, 0x94, 0x7d, 0x94, 0x28, 0x8c, 0x3, 0x79, 0x61, 0x6b,
        0x94, 0x4b, 0x1, 0x8c, 0x3, 0x61, 0x6e, 0x74, 0x94, 0x4e, 0x75, 0x8c, 0x5, 0x61, 0x70,
        0x70, 0x6c, 0x65, 0x94, 0x5d, 0x94, 0x7d, 0x94, 0x28, 0x8c, 0x4, 0x70, 0x65, 0x61, 0x72,
        0x94, 0x4b, 0x1, 0x8c, 0x3, 0x66, 0x69, 0x67, 0x94, 0x4b, 0x2, 0x75, 0x61, 0x8c, 0x5, 0x6d,
        0x61, 0x6e, 0x67, 0x6f, 0x94, 0x8c, 0x1, 0x6d, 0x94, 0x75, 0x8c, 0x2, 0x63, 0x31, 0x94,
        0x68, 0xc, 0x7d, 0x94, 0x4b, 0x0, 0x74, 0x94, 0x2e,
    ];

    /// Python's pickle of `({'zebra': b'hi', 'apple': 1}, 'c1', 'c1', {}, 0)`:
    /// bytes, which a JSON value can't hold.
    const BYTES_PKL: &[u8] = &[
        0x80, 0x5, 0x95, 0x2a, 0x0, 0x0, 0x0, 0x0, 0x0, 0x0, 0x0, 0x28, 0x7d, 0x94, 0x28, 0x8c,
        0x5, 0x7a, 0x65, 0x62, 0x72, 0x61, 0x94, 0x43, 0x2, 0x68, 0x69, 0x94, 0x8c, 0x5, 0x61,
        0x70, 0x70, 0x6c, 0x65, 0x94, 0x4b, 0x1, 0x75, 0x8c, 0x2, 0x63, 0x31, 0x94, 0x68, 0x4,
        0x7d, 0x94, 0x4b, 0x0, 0x74, 0x94, 0x2e,
    ];

    fn keys(value: &JsonValue) -> Vec<&str> {
        value
            .as_object()
            .expect("an object")
            .keys()
            .map(String::as_str)
            .collect()
    }

    #[test]
    fn a_cached_response_keeps_its_key_order() {
        let (json, _, has_deps) =
            deserialize_cache_value(UNSORTED_PKL, Some("c1"), "unsorted", "").expect("a hit");
        assert!(!has_deps);
        assert_eq!(keys(&json), ["zebra", "apple", "mango"]);
        assert_eq!(keys(&json["zebra"]), ["yak", "ant"]);
        assert_eq!(keys(&json["apple"][0]), ["pear", "fig"]);
        assert_eq!(json["zebra"]["ant"], JsonValue::Null);
    }

    #[test]
    fn a_response_json_cant_hold_is_still_served() {
        let (json, _, _) =
            deserialize_cache_value(BYTES_PKL, Some("c1"), "bytes", "").expect("a hit");
        assert_eq!(json, serde_json::json!({"apple": 1, "zebra": "hi"}));
    }

    #[test]
    fn deserialize_deployment_pickle() {
        let payload = strip_cachelib(DEPLOYMENT_PKL);
        let (json_val, etag, has_deps) =
            deserialize_cache_value(payload, None, "deployment_test_key", "")
                .expect("deployment.pkl should deserialize");

        // last_commit = fabf43928c19ca898369630cfd64a0926bc5de97, package_digest = ""
        assert_eq!(etag, "W/\"0xfabf43928c19ca898369630cfd64a0926bc5de97\"");
        assert!(!has_deps, "deployment.pkl should have empty deps");

        let obj = json_val.as_object().expect("value should be a JSON object");
        assert!(obj.contains_key("ResourceType"), "missing ResourceType key");
        assert!(obj.contains_key("Deployment"), "missing Deployment key");
    }

    #[test]
    fn deserialize_blueprint_pickle_has_deps() {
        let payload = strip_cachelib(BLUEPRINT_PKL);
        let (json_val, etag, has_deps) =
            deserialize_cache_value(payload, None, "blueprint_test_key", "")
                .expect("blueprint.pkl should deserialize");

        assert_eq!(etag, "W/\"0xacd052bc27c682ff655338fe04f9de116d98b177\"");
        assert!(has_deps, "blueprint.pkl should have non-empty deps");

        let obj = json_val.as_object().expect("value should be a JSON object");
        assert!(obj.contains_key("ResourceType"), "missing ResourceType key");

        // Verify serde_pickle can fully read the deps Dict[str, CacheItemDependency].
        // CacheItemDependency dataclass instances deserialize as plain Dicts.
        let opts = DeOptions::new()
            .keep_restore_state()
            .replace_unresolved_globals();
        let pickle_val: serde_pickle::Value =
            serde_pickle::from_slice(payload, opts).expect("re-parse for deps inspection");
        let items = match &pickle_val {
            serde_pickle::Value::Tuple(v) => v.as_slice(),
            serde_pickle::Value::List(v) => v.as_slice(),
            _ => panic!("expected tuple/list at top level"),
        };
        let deps = match &items[3] {
            serde_pickle::Value::Dict(d) => d,
            other => panic!(
                "deps should be a Dict, got: {:?}",
                std::mem::discriminant(other)
            ),
        };
        assert_eq!(
            deps.len(),
            1,
            "blueprint.pkl should have exactly 1 dep entry"
        );

        // Verify the dep key and that CacheItemDependency fields are accessible.
        let dep_key = HashableValue::String("onecommons/std:v1.1.1".into());
        let dep_val = deps
            .get(&dep_key)
            .expect("missing dep key onecommons/std:v1.1.1");

        let dep_fields = match dep_val {
            serde_pickle::Value::Dict(d) => d,
            _ => panic!("dep value should be a Dict (deserialized CacheItemDependency)"),
        };
        // Helper to look up a field by name in the dep dict.
        let get_field = |name: &str| -> &serde_pickle::Value {
            dep_fields
                .get(&HashableValue::String(name.into()))
                .unwrap_or_else(|| panic!("missing CacheItemDependency field: {}", name))
        };

        // Verify all CacheItemDependency field values.
        assert_eq!(
            get_field("project_id"),
            &serde_pickle::Value::String("onecommons/std".into())
        );
        assert_eq!(
            get_field("branch"),
            &serde_pickle::Value::String("v1.1.1".into())
        );
        assert_eq!(
            get_field("key"),
            &serde_pickle::Value::String("load_yaml".into())
        );
        assert_eq!(get_field("stale_pull_age"), &serde_pickle::Value::I64(120));
        assert_eq!(get_field("do_clone"), &serde_pickle::Value::Bool(true));
        assert_eq!(
            get_field("latest_commit"),
            &serde_pickle::Value::String("05d48dc2257da2f5d94351671c14d32385bd19e4".into())
        );
        assert_eq!(
            get_field("file_paths"),
            &serde_pickle::Value::List(vec![
                serde_pickle::Value::String("deployment-blueprints.yaml".into()),
                serde_pickle::Value::String("generic_types.yaml".into()),
            ])
        );
        // last_commits is a Python set in the fixture but serde_pickle with
        // replace_unresolved_globals surfaces it as a List here (the dataclass
        // reconstruction path converts the set container).
        assert_eq!(
            get_field("last_commits"),
            &serde_pickle::Value::List(vec![serde_pickle::Value::String(
                "05d48dc2257da2f5d94351671c14d32385bd19e4".into()
            )])
        );
        assert_eq!(
            get_field("latest_package_url"),
            &serde_pickle::Value::String("https://unfurl.cloud/onecommons/std".into())
        );
    }

    /// Integration test: connect to Redis at UNFURL_TEST_REDIS_URL, write a key,
    /// read it back, and verify the value matches.  Skipped when the env var is absent.
    ///
    /// Run with:
    ///   UNFURL_TEST_REDIS_URL="unix:///path/to/redis.socket?db=2" \
    ///   cargo test -p unfurl-server -- --nocapture redis_roundtrip
    #[tokio::test]
    async fn redis_roundtrip() {
        let url = match std::env::var("UNFURL_TEST_REDIS_URL") {
            Ok(u) if !u.is_empty() => u,
            _ => {
                println!("UNFURL_TEST_REDIS_URL not set, skipping");
                return;
            }
        };

        let client = redis::Client::open(url.as_str()).expect("failed to open Redis client");
        let mut conn = client
            .get_multiplexed_async_connection()
            .await
            .expect("failed to connect to Redis");

        let test_key = "unfurl_server_rust_roundtrip_test";
        let test_val = "hello_from_rust_db_check";

        // Write via the configured URL (e.g. ?db=2)
        let _: () = redis::AsyncCommands::set(&mut conn, test_key, test_val)
            .await
            .expect("SET failed");

        // Read back on the same connection
        let got: String = redis::AsyncCommands::get(&mut conn, test_key)
            .await
            .expect("GET failed");

        assert_eq!(got, test_val, "roundtrip value mismatch");
        println!("Redis roundtrip OK: {} = {:?}", test_key, got);

        // When the URL selects a non-zero database, verify the key is NOT
        // visible in db=0 (guards against the redis crate silently ignoring
        // the db selector).
        //
        // Unix socket URLs use `?db=N`; TCP URLs use the path segment `/N`.
        // We only run this cross-check when we can tell a non-zero db is in use.
        let uses_nonzero_db = if url.contains("?db=") {
            // unix socket: ?db=N where N != 0
            url.split("?db=")
                .nth(1)
                .and_then(|s| s.split('&').next())
                .is_some_and(|n| n != "0")
        } else {
            // TCP: redis://host:port/N where N != 0
            url.trim_end_matches('/')
                .rsplit('/')
                .next()
                .is_some_and(|n| n.parse::<u16>().is_ok_and(|d| d != 0))
        };

        if uses_nonzero_db {
            // Build a db=0 URL to cross-check isolation.
            let db0_url = if url.contains("?db=") {
                // Unix socket: strip ?db=N, add ?db=0
                format!("{}?db=0", url.split('?').next().unwrap_or(&url))
            } else {
                // TCP: replace trailing /N with /0
                let base = url.rsplit_once('/').map_or(url.as_str(), |(b, _)| b);
                format!("{}/0", base)
            };
            let client0 =
                redis::Client::open(db0_url.as_str()).expect("failed to open db=0 client");
            let mut conn0 = client0
                .get_multiplexed_async_connection()
                .await
                .expect("failed to connect to db=0");
            let in_db0: Option<String> = redis::AsyncCommands::get(&mut conn0, test_key)
                .await
                .unwrap_or(None);
            println!(
                "Key in db=0: {:?} (should be None if db selector is honoured)",
                in_db0
            );
            assert!(
                in_db0.is_none(),
                "Key visible in db=0 — the redis crate is ignoring the db selector! \
                 url={:?}  db0_url={:?}",
                url,
                db0_url,
            );
        } else {
            println!("Skipping db isolation check (URL uses db=0)");
        }

        // Clean up (on the original connection / db)
        let _: () = redis::AsyncCommands::del(&mut conn, test_key)
            .await
            .expect("DEL failed");
    }

    /// Read any export-style key from Redis and attempt deserialization, printing
    /// diagnostics.  Useful for debugging cache miss issues.
    #[tokio::test]
    async fn redis_read_export_key() {
        let url = match std::env::var("UNFURL_TEST_REDIS_URL") {
            Ok(u) if !u.is_empty() => u,
            _ => {
                println!("UNFURL_TEST_REDIS_URL not set, skipping");
                return;
            }
        };

        let client = redis::Client::open(url.as_str()).expect("failed to open Redis client");
        let mut conn = client
            .get_multiplexed_async_connection()
            .await
            .expect("failed to connect to Redis");

        // Look for any key ending in ":deployment"
        let keys: Vec<String> = redis::cmd("KEYS")
            .arg("*:deployment")
            .query_async(&mut conn)
            .await
            .unwrap_or_default();

        if keys.is_empty() {
            println!("No *:deployment keys found in Redis — nothing to inspect");
            return;
        }

        for key in &keys {
            println!("\n--- Key: {} ---", key);
            let raw: Vec<u8> = redis::AsyncCommands::get(&mut conn, key)
                .await
                .unwrap_or_default();
            println!("  raw bytes len: {}", raw.len());
            if raw.is_empty() {
                println!("  (empty)");
                continue;
            }

            // cachelib prepends b"!" before the pickle payload — strip it.
            let payload = if raw.first() == Some(&b'!') {
                &raw[1..]
            } else {
                &raw[..]
            };
            println!(
                "  first byte: 0x{:02x} ({})",
                raw[0],
                if raw[0] == b'!' {
                    "cachelib prefix stripped"
                } else {
                    "no prefix"
                }
            );

            // Try to deserialize as pickle
            let opts = serde_pickle::DeOptions::default();
            match serde_pickle::from_slice::<serde_pickle::Value>(payload, opts) {
                Err(e) => println!("  pickle parse error: {:?}", e),
                Ok(val) => {
                    let items = match &val {
                        serde_pickle::Value::Tuple(v) => v.clone(),
                        serde_pickle::Value::List(v) => v.clone(),
                        other => {
                            println!("  unexpected top-level type: {:?}", other);
                            continue;
                        }
                    };
                    println!("  tuple length: {}", items.len());
                    for (i, item) in items.iter().enumerate() {
                        let short = format!("{:?}", item);
                        let short = if short.len() > 120 {
                            &short[..120]
                        } else {
                            &short
                        };
                        println!("  field[{}]: {}", i, short);
                    }

                    // Try a full deserialization with latest_commit=None
                    match super::deserialize_cache_value(payload, None, key, "") {
                        Some((json_val, etag, has_deps)) => {
                            let preview = serde_json::to_string(&json_val).unwrap_or_default();
                            let preview = if preview.len() > 200 {
                                &preview[..200]
                            } else {
                                &preview
                            };
                            println!(
                                "  => deserialized OK, etag={:?}, has_deps={}, json preview: {}",
                                etag, has_deps, preview
                            );
                        }
                        None => println!("  => deserialize_cache_value returned None"),
                    }
                }
            }
        }
    }

    /// Every variant of `HashableValue` should round-trip through
    /// `hashable_to_json` to its expected JSON form, plus the two
    /// "unrepresentable" paths (NaN, non-UTF-8 bytes) should return
    /// `None`.
    ///
    /// Skips the `HashableValue::Int(BigInt)` arm because constructing
    /// a `BigInt` would require pulling `num-bigint` in as a dev-dep;
    /// that arm is a one-liner (`format!("{:?}", val)`) and a future
    /// change can pick it up cheaply if 100% coverage matters.
    #[test]
    fn pickle_to_json_covers_each_variant() {
        use serde_pickle::Value;
        use std::collections::{BTreeMap, BTreeSet};

        assert_eq!(pickle_to_json(&Value::None), Some(JsonValue::Null));
        assert_eq!(
            pickle_to_json(&Value::Bool(true)),
            Some(JsonValue::Bool(true))
        );
        assert_eq!(pickle_to_json(&Value::I64(42)), Some(serde_json::json!(42)));
        assert_eq!(
            pickle_to_json(&Value::F64(1.5)),
            Some(serde_json::json!(1.5))
        );
        assert_eq!(pickle_to_json(&Value::F64(f64::NAN)), None);
        assert_eq!(
            pickle_to_json(&Value::String("hi".into())),
            Some(serde_json::json!("hi"))
        );
        assert_eq!(
            pickle_to_json(&Value::Bytes(b"hi".to_vec())),
            Some(serde_json::json!("hi"))
        );
        assert_eq!(pickle_to_json(&Value::Bytes(vec![0xff, 0xfe])), None);
        assert_eq!(
            pickle_to_json(&Value::List(vec![Value::I64(1), Value::None])),
            Some(serde_json::json!([1, null]))
        );
        assert_eq!(
            pickle_to_json(&Value::Tuple(vec![Value::Bool(false)])),
            Some(serde_json::json!([false]))
        );
        assert_eq!(
            pickle_to_json(&Value::List(vec![Value::F64(f64::NAN)])),
            None,
            "an item JSON can't hold fails the list"
        );
        let set: BTreeSet<HashableValue> = [HashableValue::I64(1)].into_iter().collect();
        assert_eq!(
            pickle_to_json(&Value::Set(set.clone())),
            Some(serde_json::json!([1]))
        );
        assert_eq!(
            pickle_to_json(&Value::FrozenSet(set)),
            Some(serde_json::json!([1]))
        );

        let mut dict = BTreeMap::new();
        dict.insert(HashableValue::String("a".into()), Value::I64(1));
        dict.insert(HashableValue::Bytes(b"b".to_vec()), Value::None);
        assert_eq!(
            pickle_to_json(&Value::Dict(dict)),
            Some(serde_json::json!({"a": 1, "b": null}))
        );
        for key in [HashableValue::I64(1), HashableValue::Bytes(vec![0xff])] {
            let dict = BTreeMap::from([(key, Value::None)]);
            assert_eq!(pickle_to_json(&Value::Dict(dict)), None);
        }
        let dict = BTreeMap::from([(HashableValue::String("a".into()), Value::F64(f64::NAN))]);
        assert_eq!(pickle_to_json(&Value::Dict(dict)), None);

        // Python's pickle of 2**70, too big for an i64
        let big = serde_pickle::value_from_slice(
            &[
                0x80, 0x2, 0x8a, 0x9, 0x0, 0x0, 0x0, 0x0, 0x0, 0x0, 0x0, 0x0, 0x40, 0x2e,
            ],
            DeOptions::new(),
        )
        .expect("pickle");
        assert!(matches!(big, Value::Int(_)));
        assert!(matches!(pickle_to_json(&big), Some(JsonValue::String(_))));
    }

    #[test]
    fn hashable_to_json_covers_each_variant() {
        // Trivial-conversion arms.
        assert_eq!(
            hashable_to_json(&HashableValue::None),
            Some(JsonValue::Null),
        );
        assert_eq!(
            hashable_to_json(&HashableValue::Bool(true)),
            Some(JsonValue::Bool(true)),
        );
        assert_eq!(
            hashable_to_json(&HashableValue::I64(42)),
            Some(JsonValue::Number(42.into())),
        );
        assert_eq!(
            hashable_to_json(&HashableValue::F64(1.5)),
            Some(JsonValue::Number(
                serde_json::Number::from_f64(1.5).unwrap()
            )),
        );
        assert_eq!(
            hashable_to_json(&HashableValue::String("hi".into())),
            Some(JsonValue::String("hi".into())),
        );

        // Bytes: utf-8 round-trips; non-utf-8 returns None.
        assert_eq!(
            hashable_to_json(&HashableValue::Bytes(b"hello".to_vec())),
            Some(JsonValue::String("hello".into())),
        );
        assert_eq!(
            hashable_to_json(&HashableValue::Bytes(vec![0xff, 0xfe])),
            None,
            "non-utf8 bytes should return None",
        );

        // F64 NaN can't be represented as a JSON number → None.
        assert_eq!(
            hashable_to_json(&HashableValue::F64(f64::NAN)),
            None,
            "NaN should return None",
        );

        // Recursive arms: Tuple and FrozenSet both serialize as JSON arrays.
        assert_eq!(
            hashable_to_json(&HashableValue::Tuple(vec![
                HashableValue::I64(1),
                HashableValue::String("x".into()),
            ])),
            Some(serde_json::json!([1, "x"])),
        );
        let mut frozen: std::collections::BTreeSet<HashableValue> =
            std::collections::BTreeSet::new();
        frozen.insert(HashableValue::I64(7));
        assert_eq!(
            hashable_to_json(&HashableValue::FrozenSet(frozen)),
            Some(serde_json::json!([7])),
        );

        // If any element of a recursive arm is itself unrepresentable,
        // the whole thing propagates `None`.
        assert_eq!(
            hashable_to_json(&HashableValue::Tuple(vec![HashableValue::F64(f64::NAN)])),
            None,
        );
    }
}
