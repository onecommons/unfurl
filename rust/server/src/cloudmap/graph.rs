// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! `GET /cloudmap/graph`: the cloudmap's records and how they reference each
//! other, as `cloudmap_graph_json` in `unfurl/reporting.py` builds it, with
//! a bound on a walk from a url (rust/server/docs/graph-endpoint.md).

use std::collections::{BTreeMap, HashMap, HashSet};

use axum::{
    extract::State,
    http::Request,
    response::{IntoResponse, Json, Response},
};
use serde_json::{json, Map, Value};
use unfurl_git_sync::formats::cloudmap::{
    names_document, record_reference, GraphEntry, GraphItem, NamedType, Upstream,
};
use unfurl_git_sync::git::repository_url;
use unfurl_git_sync::{CloudMapFormat, Record, RecordQuery};

use super::{
    local_error_response, mark_stale, partition_copies, read_error, serve_or_proxy, sorted,
    Combined, LocalError, Plan, Reading, Selection, SelectionParams,
};
use crate::routes::ValidatedQuery;
use crate::{proxy, unfurl_types, AppState};

/// Each section's path, and its records' kind and section in the graph, in
/// the order `_find_all_records` tries them.
const SECTIONS: [(&str, &str, &str); 6] = [
    ("/instantiations", "Instantiation", "Instantiations"),
    ("/artifacts", "Artifact", "Artifacts"),
    ("/components", "Component", "Components"),
    ("/services", "Service", "Services"),
    ("/repositories", "Repository", "Repositories"),
    ("/types", "Type", "Types"),
];
const DEFAULT_LIMIT: i64 = 1000;
const MAX_LIMIT: i64 = 10000;
/// The most references one lookup reads the keys of.
const BATCH: usize = 500;

/// Axum handler for `GET /cloudmap/graph`.
///
/// Local fast-path when [`AppState::cloudmap`] is set; otherwise proxies
/// to the Python backend.
pub async fn handle_graph(
    State(state): State<AppState>,
    ValidatedQuery(params): ValidatedQuery<unfurl_types::GetCloudmapGraphRequestQuery>,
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
        Reading::Plain(worktrees) => build_graph(&Plan::plain(&cm, worktrees), &params).await,
        Reading::Combined(combined) => combined_graph(&cm, &combined, &params).await,
    };
    match body {
        Ok(body) => Json(body).into_response(),
        Err(err) => local_error_response(err),
    }
}

/// [`build_graph`] over `combined`'s overlay, or while that's stale,
/// without it, marked so.
async fn combined_graph(
    cm: &super::CloudMapState,
    combined: &Combined,
    params: &unfurl_types::GetCloudmapGraphRequestQuery,
) -> Result<Value, LocalError> {
    match build_graph(&Plan::combined(cm, combined, true)?, params).await {
        Err(LocalError::Stale(_)) => {
            let mut body = build_graph(&Plan::combined(cm, combined, false)?, params).await?;
            mark_stale(&mut body, combined);
            Ok(body)
        }
        read => read,
    }
}

/// The graph `params` ask for: every record without `url`, or the walk
/// from the records at `url`.
async fn build_graph(
    plan: &Plan<'_>,
    params: &unfurl_types::GetCloudmapGraphRequestQuery,
) -> Result<Value, LocalError> {
    let bound = Bound::of(params)?;
    let selection = Selection::resolve(
        plan.worktrees.clone(),
        SelectionParams {
            kind: None,
            types: &[],
            filters: &[],
            any: &[],
            exists: &[],
            text: None,
            cloudmap_path: params.cloudmap_path.as_deref(),
        },
    )?;
    let mut scope = selection.into_query();
    scope.file_worktree = plan.file_worktree;
    let graph = Graph {
        plan,
        scope,
        index: Index {
            rank: plan.rank.clone(),
            ..Default::default()
        },
        out: Output::default(),
    };
    match params.url.as_deref().filter(|url| !url.is_empty()) {
        Some(url) => graph.walk_from(url, bound).await,
        None => graph.whole().await,
    }
}

/// How far a walk from a url goes.
#[derive(Clone, Copy)]
struct Bound {
    depth: Option<usize>,
    /// The most nodes past the roots.
    limit: usize,
}

impl Bound {
    fn of(params: &unfurl_types::GetCloudmapGraphRequestQuery) -> Result<Self, LocalError> {
        let depth = match params.depth {
            Some(depth) if depth < 0 => {
                return Err(LocalError::Unprocessable(format!(
                    "depth must be at least 0, got {depth}"
                )))
            }
            depth => depth.map(|d| d as usize),
        };
        let limit = params.limit.unwrap_or(DEFAULT_LIMIT);
        if !(1..=MAX_LIMIT).contains(&limit) {
            return Err(LocalError::Unprocessable(format!(
                "limit must be from 1 to {MAX_LIMIT}, got {limit}"
            )));
        }
        Ok(Bound {
            depth,
            limit: limit as usize,
        })
    }
}

/// A record's kind and the graph section it's shown in, by its path.
fn kind_of(path: &str) -> Option<(&'static str, &'static str)> {
    SECTIONS
        .iter()
        .find(|(p, _, _)| *p == path)
        .map(|(_, kind, section)| (*kind, *section))
}

/// The records a graph has read, each by its path and key.
#[derive(Default)]
struct Index {
    records: HashMap<(String, String), Record>,
    /// The records `versions` hold, at their own URLs.
    versions: HashMap<(String, String), Record>,
    /// The worktrees whose copy of a record is kept first, in order.
    rank: Vec<i64>,
    /// The references whose keys have been read.
    read: HashSet<String>,
    /// Whether it holds every record, so nothing is left to read.
    complete: bool,
}

impl Index {
    /// Adds `records`, keeping for each key the copy `/cloudmap` shows, of
    /// these and those read before.
    fn add(&mut self, records: Vec<Record>) {
        let (kept, _) = partition_copies(sorted(records), &self.rank);
        for record in kept {
            let at = (record.path.clone(), record.key.clone());
            let better = match self.records.get(&at) {
                Some(held) => self.order(&record) < self.order(held),
                None => true,
            };
            if !better {
                continue;
            }
            if let Some(held) = self.records.remove(&at) {
                for version in CloudMapFormat::version_records(&held) {
                    self.versions.remove(&(version.path, version.key));
                }
            }
            for version in CloudMapFormat::version_records(&record) {
                self.versions
                    .insert((version.path.clone(), version.key.clone()), version);
            }
            self.records.insert(at, record);
        }
    }

    /// Where `record` sorts among the copies of its key: `partition_copies`
    /// keeps the first by worktree rank, then by file and worktree.
    fn order<'r>(&self, record: &'r Record) -> (usize, &'r str, i64) {
        let rank = self.rank.iter().position(|w| *w == record.worktree_id);
        (
            rank.unwrap_or(self.rank.len()),
            record.file_path.as_str(),
            record.worktree_id,
        )
    }

    /// The record at `key` in `path`; a version is indexed after the
    /// records, as python's sections add them, and so wins.
    fn get(&self, path: &str, key: &str) -> Option<&Record> {
        let at = (path.to_string(), key.to_string());
        self.versions.get(&at).or_else(|| self.records.get(&at))
    }

    /// The record of `path` that `url` names, a pseudo-URL or JSON pointer
    /// resolved, in the document `from` (the referencing record's file) or,
    /// without one, the record's own.
    fn named(&self, path: &str, key: &str, url: &str, from: Option<&str>) -> Option<&Record> {
        let reference = record_reference(url, &path[1..]);
        let record = self.get(path, key)?;
        let document = from.unwrap_or(&record.file_path);
        names_document(&reference.cloudmap_url, document).then_some(record)
    }

    /// The records at `url`, one per section, as `_find_all_records` in
    /// `unfurl/reporting.py` finds them.
    fn resolve(&self, url: &str, from: Option<&str>) -> Vec<&Record> {
        let mut found = Vec::new();
        for (path, _, _) in SECTIONS {
            // a url with a fragment is a file's, and a type's name parses as
            // a git url; neither names a repository. A JSON pointer's own "#"
            // isn't a fragment.
            let file = record_reference(url, "repositories").key.contains('#');
            if path == "/repositories" && (file || self.type_at(url, from).is_some()) {
                continue;
            }
            let keys = candidate_keys(url, path);
            found.extend(keys.iter().find_map(|key| self.named(path, key, url, from)));
        }
        found
    }

    /// The type a type reference names.
    fn type_at(&self, name: &str, from: Option<&str>) -> Option<&Record> {
        let key = record_reference(name, "types").key;
        self.named("/types", &key, name, from)
    }
}

/// The keys `_find_all_records` tries for the record of `path` that `url`
/// names: its key there, or for a repository, the `git://` url
/// `get_repository` makes of it, then that with `.git`.
fn candidate_keys(url: &str, path: &str) -> Vec<String> {
    let key = record_reference(url, &path[1..]).key;
    if path != "/repositories" {
        return vec![key];
    }
    let Some(url) = repository_url(&key) else {
        return Vec::new();
    };
    let dotted = (!url.ends_with(".git")).then(|| format!("{url}.git"));
    std::iter::once(url).chain(dotted).collect()
}

/// The keys to read to resolve `reference`, in every section it can name.
fn lookup_keys(reference: &Reference) -> Vec<String> {
    match reference.type_only {
        true => candidate_keys(&reference.url, "/types"),
        false => SECTIONS
            .iter()
            .flat_map(|(path, _, _)| candidate_keys(&reference.url, path))
            .collect(),
    }
}

/// One reference a level's records make: a url, or a type a type-only
/// entry names, from a record's file, with the entry's types.
#[derive(Clone, PartialEq, Eq, PartialOrd, Ord)]
struct Reference {
    url: String,
    from: String,
    type_only: bool,
    types: Vec<(String, String)>,
}

impl Reference {
    /// What the walk resolves it by: all of it, since the entry's types
    /// decide whether an artifact is invented for it.
    fn id(&self) -> String {
        format!(
            "{}\u{0}{}\u{0}{}\u{0}{:?}",
            self.url, self.from, self.type_only, self.types
        )
    }

    /// What reading its keys is recorded by: its url, and whether it names
    /// a type alone, whose keys are its section's alone.
    fn read_id(&self) -> String {
        format!("{}\u{0}{}", self.url, self.type_only)
    }
}

/// The references `record` makes in `entries`: their urls, and the types
/// its type-only entries name.
fn references(record: &Record, entries: &[GraphEntry]) -> Vec<Reference> {
    let mut found = Vec::new();
    for entry in entries {
        let (urls, type_only, types) = match &entry.item {
            GraphItem::Url { url, types, .. } => (vec![url.clone()], false, types.as_slice()),
            GraphItem::Types { types, .. } => (
                types.iter().map(|t| t.name.clone()).collect(),
                true,
                &[][..],
            ),
            GraphItem::Label(_) => continue,
        };
        for url in urls {
            found.push(Reference {
                url,
                from: record.file_path.clone(),
                type_only,
                types: type_names(types),
            });
        }
    }
    found
}

/// `types` as `(name, constraints)` text pairs, comparable for sorting.
fn type_names(types: &[NamedType]) -> Vec<(String, String)> {
    types
        .iter()
        .map(|t| {
            let constraints = t.constraints.as_ref().map(|c| Value::Object(c.clone()));
            (
                t.name.clone(),
                constraints.map(|c| c.to_string()).unwrap_or_default(),
            )
        })
        .collect()
}

/// An artifact python's graph walk invents for a url the cloudmap holds no
/// record at, when the entry's first type is an artifact type.
fn invented(url: &str, from: &str, first_type: Option<&str>) -> Option<Record> {
    first_type?
        .starts_with("cloudmap.artifacts.")
        .then(|| Record {
            id: 0,
            worktree_id: 0,
            file_path: from.to_string(),
            path: "/artifacts".to_string(),
            key: url.to_string(),
            commit_id: None,
            json: json!({}),
            deleted: false,
            version: 0,
            conflict: None,
        })
}

/// What a reference resolves to: a record the index holds, or an artifact
/// invented for it.
enum Target<'i> {
    Held(&'i Record),
    Invented(Record),
}

impl Target<'_> {
    fn record(&self) -> &Record {
        match self {
            Target::Held(record) => record,
            Target::Invented(record) => record,
        }
    }
}

/// The records `reference` resolves to: a type for a type-only entry's
/// name, otherwise the records at its url or an artifact invented for it.
fn targets<'i>(index: &'i Index, reference: &Reference) -> Vec<Target<'i>> {
    let from = Some(reference.from.as_str());
    if reference.type_only {
        return index
            .type_at(&reference.url, from)
            .map(Target::Held)
            .into_iter()
            .collect();
    }
    let found = index.resolve(&reference.url, from);
    if !found.is_empty() {
        return found.into_iter().map(Target::Held).collect();
    }
    let first_type = reference.types.first().map(|(name, _)| name.as_str());
    invented(&reference.url, &reference.from, first_type)
        .map(Target::Invented)
        .into_iter()
        .collect()
}

/// A graph being built: what it has read, and what it shows.
struct Graph<'a> {
    plan: &'a Plan<'a>,
    /// The query every read narrows: the request's worktrees and files.
    scope: RecordQuery,
    index: Index,
    out: Output,
}

impl Graph<'_> {
    /// Every record, and every artifact invented for a reference.
    async fn whole(mut self) -> Result<Value, LocalError> {
        let records = self
            .plan
            .find(&self.scope)
            .await
            .map_err(|e| read_error("graph", e))?;
        self.index.add(records);
        self.index.complete = true;
        let mut invented = Vec::new();
        let held = self
            .index
            .records
            .values()
            .chain(self.index.versions.values());
        for record in held {
            if self.out.visit(record) {
                invented.extend(self.out.add_node(&self.index, record));
            }
        }
        while let Some(record) = invented.pop() {
            if self.out.visit(&record) {
                invented.extend(self.out.add_node(&self.index, &record));
            }
        }
        Ok(self.out.into_json(None))
    }

    /// The records at `url` and what a walk from them reaches, within
    /// `bound`.
    async fn walk_from(mut self, url: &str, bound: Bound) -> Result<Value, LocalError> {
        let root = Reference {
            url: url.to_string(),
            from: String::new(),
            type_only: false,
            types: Vec::new(),
        };
        self.read(std::slice::from_ref(&root)).await?;
        let roots: Vec<Record> = self.index.resolve(url, None).into_iter().cloned().collect();
        if roots.is_empty() {
            return Err(LocalError::NotFound(format!("Record not found: {url}")));
        }
        let roots_json = roots.iter().map(|r| reference_json(r, &[])).collect();
        let mut level: Vec<Record> = roots.into_iter().filter(|r| self.out.visit(r)).collect();
        let mut depth = 0;
        let mut counted = 0;
        while !level.is_empty() {
            let reach = !self.out.truncated && bound.depth.is_none_or(|max| depth < max);
            let next = match reach {
                true => self.next_level(&level, bound.limit, &mut counted).await?,
                false => Vec::new(),
            };
            for record in &level {
                self.out.add_node(&self.index, record);
            }
            level = next;
            depth += 1;
        }
        Ok(self.out.into_json(Some(roots_json)))
    }

    /// The records `level` reaches that no earlier level holds, taking
    /// references in byte order until one would pass `limit`.
    async fn next_level(
        &mut self,
        level: &[Record],
        limit: usize,
        counted: &mut usize,
    ) -> Result<Vec<Record>, LocalError> {
        let mut pending = Vec::new();
        for record in level {
            let entries = CloudMapFormat::graph_entries(record);
            pending.extend(references(record, &entries));
            self.out.entries.insert(key_of(record), entries);
        }
        pending.sort();
        pending.dedup();
        let mut next = Vec::new();
        for (i, reference) in pending.iter().enumerate() {
            if !self.index.read.contains(&reference.read_id()) {
                self.read(&pending[i..pending.len().min(i + BATCH)]).await?;
            }
            let new: Vec<Record> = targets(&self.index, reference)
                .iter()
                .map(Target::record)
                .filter(|r| !self.out.visited.contains(&key_of(r)))
                .cloned()
                .collect();
            if *counted + new.len() > limit {
                self.out.truncated = true;
                break;
            }
            self.out.resolved.insert(reference.id());
            for record in new {
                if self.out.visit(&record) {
                    *counted += 1;
                    next.push(record);
                }
            }
        }
        Ok(next)
    }

    /// Reads the keys of `references` not read yet into the index.
    async fn read(&mut self, references: &[Reference]) -> Result<(), LocalError> {
        let unread: Vec<&Reference> = references
            .iter()
            .filter(|r| !self.index.read.contains(&r.read_id()))
            .collect();
        if unread.is_empty() {
            return Ok(());
        }
        let mut keys: Vec<String> = unread.iter().flat_map(|r| lookup_keys(r)).collect();
        keys.sort();
        keys.dedup();
        let mut query = self.scope.clone().keys(keys).alias(true);
        query.subtypes = false;
        let records = self
            .plan
            .find(&query)
            .await
            .map_err(|e| read_error("graph", e))?;
        self.index.add(records);
        self.index
            .read
            .extend(unread.into_iter().map(Reference::read_id));
        Ok(())
    }
}

/// A record's path and key, its identity in a graph.
fn key_of(record: &Record) -> (String, String) {
    (record.path.clone(), record.key.clone())
}

/// What a graph shows, as it's built.
#[derive(Default)]
struct Output {
    /// The nodes by graph section, then key.
    nodes: BTreeMap<&'static str, Map<String, Value>>,
    visited: HashSet<(String, String)>,
    /// The references the walk resolved; any other has no kind.
    resolved: HashSet<String>,
    /// The entries of a level's records, from when the walk read their
    /// references.
    entries: HashMap<(String, String), Vec<GraphEntry>>,
    truncated: bool,
}

impl Output {
    /// Marks `record` visited; false if it was already.
    fn visit(&mut self, record: &Record) -> bool {
        self.visited.insert(key_of(record))
    }

    /// Adds `record`'s node, returning the artifacts it invents for its
    /// references, which a whole graph also shows.
    fn add_node(&mut self, index: &Index, record: &Record) -> Vec<Record> {
        let Some((kind, section)) = kind_of(&record.path) else {
            return Vec::new();
        };
        let entries = self
            .entries
            .remove(&key_of(record))
            .unwrap_or_else(|| CloudMapFormat::graph_entries(record));
        let mut rels: Map<String, Value> = Map::new();
        let mut invented_here = Vec::new();
        for entry in entries {
            let list = rels
                .entry(entry.relationship.to_string())
                .or_insert_with(|| Value::Array(Vec::new()));
            let Value::Array(list) = list else { continue };
            match entry.item {
                GraphItem::Url {
                    url,
                    types,
                    upstream,
                } => {
                    let reference = Reference {
                        url,
                        from: record.file_path.clone(),
                        type_only: false,
                        types: type_names(&types),
                    };
                    let upstream = upstream.as_ref();
                    if !index.complete && !self.resolved.contains(&reference.id()) {
                        list.push(with_upstream(
                            unresolved_json(&reference.url, &types),
                            upstream,
                        ));
                        continue;
                    }
                    let targets = targets(index, &reference);
                    if targets.is_empty() {
                        list.push(with_upstream(
                            missing_json(&reference.url, &types),
                            upstream,
                        ));
                    }
                    for target in targets {
                        list.push(with_upstream(
                            reference_json(target.record(), &types),
                            upstream,
                        ));
                        if let (true, Target::Invented(record)) = (index.complete, target) {
                            invented_here.push(record);
                        }
                    }
                }
                GraphItem::Types { label, types } => {
                    list.extend(types.iter().map(|t| type_ref_json(t, &label)));
                }
                GraphItem::Label(label) => list.push(Value::String(label)),
            }
        }
        rels.retain(|_, list| list.as_array().is_some_and(|l| !l.is_empty()));
        let mut node = json!({"kind": kind, "url": record.key});
        if !rels.is_empty() {
            node["rels"] = Value::Object(rels);
        }
        self.nodes
            .entry(section)
            .or_default()
            .insert(record.key.clone(), node);
        invented_here
    }

    fn into_json(self, roots: Option<Vec<Value>>) -> Value {
        let mut body = Map::new();
        if let Some(roots) = roots {
            body.insert("roots".to_string(), Value::Array(roots));
        }
        if !self.nodes.is_empty() {
            let sections: Map<String, Value> = self
                .nodes
                .into_iter()
                .map(|(section, nodes)| (section.to_string(), Value::Object(nodes)))
                .collect();
            body.insert("sections".to_string(), Value::Object(sections));
        }
        if self.truncated {
            body.insert("truncated".to_string(), Value::Bool(true));
        }
        Value::Object(body)
    }
}

/// `own` with the entry's `types` merged in, the entry's taking priority,
/// as `_merge_typerefs` merges them.
fn merged(own: Vec<NamedType>, types: &[NamedType]) -> Vec<NamedType> {
    let mut merged = own;
    for named in types {
        match merged.iter_mut().find(|t| t.name == named.name) {
            Some(t) => t.constraints = named.constraints.clone(),
            None => merged.push(named.clone()),
        }
    }
    merged
}

fn type_refs_json(types: &[NamedType]) -> Value {
    types
        .iter()
        .map(|t| {
            let mut type_ref = json!({"type": t.name});
            if let Some(constraints) = &t.constraints {
                type_ref["constraints"] = Value::Object(constraints.clone());
            }
            type_ref
        })
        .collect()
}

/// A reference to `record`, with its own types merged with the entry's.
fn reference_json(record: &Record, types: &[NamedType]) -> Value {
    let (kind, _) = kind_of(&record.path).unwrap_or_default();
    let mut reference = json!({"url": record.key, "kind": kind});
    let types = merged(CloudMapFormat::record_types(record), types);
    if !types.is_empty() {
        reference["type_refs"] = type_refs_json(&types);
    }
    reference
}

/// A reference that resolved to nothing.
fn missing_json(url: &str, types: &[NamedType]) -> Value {
    let mut reference = json!({"url": url, "missing": true});
    if !types.is_empty() {
        reference["type_refs"] = type_refs_json(types);
    }
    reference
}

/// A reference the walk didn't look up (D7).
fn unresolved_json(url: &str, types: &[NamedType]) -> Value {
    let mut reference = json!({"url": url});
    if !types.is_empty() {
        reference["type_refs"] = type_refs_json(types);
    }
    reference
}

/// `reference` with an upstream's `label` and `refs`, as
/// `_add_edge_detail` in `unfurl/reporting.py` adds them.
fn with_upstream(mut reference: Value, upstream: Option<&Upstream>) -> Value {
    if let Some(upstream) = upstream {
        reference["label"] = Value::String(upstream.label.clone());
        reference["refs"] = upstream.refs.clone();
    }
    reference
}

/// A type a type-only entry names, under the entry's label.
fn type_ref_json(named: &NamedType, label: &str) -> Value {
    let mut type_ref = json!({"type": named.name});
    if let Some(constraints) = &named.constraints {
        type_ref["constraints"] = Value::Object(constraints.clone());
    }
    if !label.is_empty() {
        type_ref["label"] = Value::String(label.to_string());
    }
    type_ref
}

#[cfg(test)]
mod tests {
    use super::*;

    fn copy(worktree_id: i64, file_path: &str, name: &str) -> Record {
        Record {
            id: worktree_id,
            worktree_id,
            file_path: file_path.to_string(),
            path: "/repositories".to_string(),
            key: "git://example.com/org/lib.git".to_string(),
            commit_id: None,
            json: json!({"name": name}),
            deleted: false,
            version: 1,
            conflict: None,
        }
    }

    /// A copy read later doesn't displace the better-ranked one read
    /// earlier, as `partition_copies` wouldn't have, nor the reverse.
    #[test]
    fn the_index_keeps_the_best_ranked_copy_across_reads() {
        for reads in [[2, 1], [1, 2]] {
            let mut index = Index {
                rank: vec![2, 1],
                ..Default::default()
            };
            for worktree in reads {
                let name = format!("worktree {worktree}");
                index.add(vec![copy(worktree, "cloudmap.yaml", &name)]);
            }
            let kept = index
                .get("/repositories", "git://example.com/org/lib.git")
                .expect("held");
            assert_eq!(kept.json["name"], "worktree 2", "{reads:?}");
        }
    }
}
