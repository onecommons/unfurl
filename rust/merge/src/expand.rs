// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Document expansion: resolve `+`-prefixed include directives and
//! fold their templates into the surrounding map.
//!
//! Rust port of `unfurl/merge.py::expand_doc` / `expand_dict` /
//! `expand_list`. See [`expand`] / [`expand_with`] for the entry
//! points. Recursion detection and the post-expand
//! whiteout/nullout cleanup pass live here.

use crate::dict_merge::{merge, strip_append_directives, MERGE_STRATEGY_KEY};
use crate::include::{
    find_template, parse_merge_key, IncludeResolver, IncludeTarget, MergeKey, NullResolver,
};
use crate::node::{Node, Source};
use crate::{MergeError, Result};
use indexmap::IndexMap;
use std::collections::HashMap;

/// In-doc anchor cache populated by `+&: name` declarations and
/// consulted by `+*name` references. Mirrors the
/// `doc._anchorCache` mechanism in `merge.py:516-517` but without
/// the YAML-native anchor walk (we only support manual
/// declarations via the `+&` key).
type Anchors = HashMap<String, Node>;

/// One include directive encountered during expansion.
#[derive(Clone, Debug)]
pub enum IncludeEntry {
    /// Directive whose target was found and merged in.
    Resolved {
        /// The parsed directive key.
        key: MergeKey,
        /// The value of the directive (usually `Null` or a string).
        value: Node,
    },
    /// Directive whose target wasn't found yet. `expand_doc` retries
    /// until missing counts stabilize; required-and-missing then
    /// errors, optional-and-missing are silently removed.
    Missing {
        /// The parsed directive key.
        key: MergeKey,
        /// The value of the directive.
        value: Node,
    },
}

impl IncludeEntry {
    fn is_missing(&self) -> bool {
        matches!(self, IncludeEntry::Missing { .. })
    }

    fn merge_key(&self) -> &MergeKey {
        match self {
            IncludeEntry::Resolved { key, .. } | IncludeEntry::Missing { key, .. } => key,
        }
    }
}

/// Per-path record of include directives encountered. Keys are
/// stringified paths (sequence indices included as base-10 strings,
/// matching `lookup_path`'s convention).
pub type Includes = IndexMap<Vec<String>, Vec<IncludeEntry>>;

/// Expand `doc` using only pointer/relative includes. Equivalent to
/// [`expand_with`] with [`NullResolver`].
pub fn expand(doc: &Node) -> Result<(Includes, Node)> {
    expand_with(doc, &NullResolver)
}

/// Read `path`, expand it, and emit the result as YAML text.
///
/// Resolves `+include` directives against the filesystem, relative to
/// each document's own directory, so an included file may itself
/// include. One-way: the [`Includes`] map that would reconstruct the
/// directives is dropped.
pub fn expand_file(path: &std::path::Path) -> Result<String> {
    expand_bytes(&std::fs::read(path)?, path)
}

/// Expand YAML bytes as though they had been read from `path`, and emit
/// the result.
///
/// `path` is not read; it is what includes resolve relative to.
pub fn expand_bytes(src: &[u8], path: &std::path::Path) -> Result<String> {
    let text = std::str::from_utf8(src).map_err(|e| MergeError::Yaml {
        path: path.display().to_string(),
        message: format!("not valid utf-8: {e}"),
    })?;
    expand_text(text, path)
}

/// Expand YAML `text` as though it had been read from `path`, and emit
/// the result.
///
/// `path` is not read; it is what includes resolve relative to.
pub fn expand_text(text: &str, path: &std::path::Path) -> Result<String> {
    let doc = crate::node::load_text(text, path)?;
    let (_, expanded) = expand_with(&doc, &crate::include::FileResolver)?;
    crate::template::to_yaml(&expanded.to_json_value(), &path.display().to_string())
}

/// Expand `doc`, resolving `+include` directives via `resolver`.
///
/// Walks the document, replacing `+...` keys with their resolved
/// templates (deep-merged with the surrounding map). Iterates until
/// the missing-include count stabilizes; if any required includes
/// remain missing, returns `Err`. Optional missing includes are
/// silently dropped. Finally runs a cleanup pass that removes
/// mappings whose `+%` value is `whiteout` or `nullout` and drops
/// `+%: append` from list items.
///
/// The returned [`Includes`] map records every directive seen and
/// is consumed by `restore_includes` (later commit) to reconstruct
/// the original directive form for round-tripping.
pub fn expand_with<R: IncludeResolver>(doc: &Node, resolver: &R) -> Result<(Includes, Node)> {
    if !matches!(doc, Node::Mapping { .. }) {
        return Err(MergeError::MergeRejected(format!(
            "top level element is not a mapping: {doc:?}"
        )));
    }

    let mut includes = Includes::new();
    let mut anchors: Anchors = HashMap::new();
    let mut expanded = expand_dict(doc, &[], &mut includes, doc, resolver, &mut anchors)?;

    let mut last_missing = 0usize;
    loop {
        let missing_count = count_missing(&includes);
        if missing_count == 0 {
            delete_deleted_keys(&mut expanded);
            strip_append_directives(&mut expanded);
            return Ok((includes, expanded));
        }
        if missing_count == last_missing {
            // No progress on this pass.
            let required: Vec<String> = includes
                .values()
                .flatten()
                .filter(|e| e.is_missing() && !e.merge_key().maybe)
                .map(|e| e.merge_key().key.clone())
                .collect();
            if !required.is_empty() {
                return Err(MergeError::MergeRejected(format!(
                    "missing includes: {required:?}"
                )));
            }
            // Drop the directive keys of optional misses from the
            // expanded result so they don't survive as data.
            let to_drop: Vec<(Vec<String>, String)> = includes
                .iter()
                .flat_map(|(path, entries)| {
                    entries
                        .iter()
                        .filter(|e| e.is_missing())
                        .map(move |e| (path.clone(), e.merge_key().key.clone()))
                })
                .collect();
            for (path, key) in to_drop {
                drop_directive_key(&mut expanded, &path, &key);
            }
            delete_deleted_keys(&mut expanded);
            strip_append_directives(&mut expanded);
            return Ok((includes, expanded));
        }
        last_missing = missing_count;
        includes = Includes::new();
        // Don't clear `anchors` — pass 1's `+&: name` registrations
        // are exactly what lets pass 2 resolve forward `+*name`
        // references that came before their declaration in document
        // order. Pass 2 may re-register the same names with newer
        // content; that overwrite is correct.
        expanded = expand_dict(&expanded, &[], &mut includes, doc, resolver, &mut anchors)?;
    }
}

/// Result of expanding a single mapping. Most expansions produce a
/// mapping; pointer-includes that resolve to a non-mapping (and are
/// the only directive present) replace the whole mapping with the
/// resolved value (matches `merge.py:543`'s `return template`).
enum DictExpansion {
    Mapping(Node),
    Value(Node),
}

fn expand_dict<R: IncludeResolver>(
    doc: &Node,
    path: &[String],
    includes: &mut Includes,
    current: &Node,
    resolver: &R,
    anchors: &mut Anchors,
) -> Result<Node> {
    match expand_dict_inner(doc, path, includes, current, resolver, anchors)? {
        DictExpansion::Mapping(n) | DictExpansion::Value(n) => Ok(n),
    }
}

fn expand_dict_inner<R: IncludeResolver>(
    doc: &Node,
    path: &[String],
    includes: &mut Includes,
    current: &Node,
    resolver: &R,
    anchors: &mut Anchors,
) -> Result<DictExpansion> {
    let Node::Mapping {
        entries: cur_entries,
        source: cur_source,
    } = current
    else {
        // Defensive: callers should pass mappings.
        return Ok(DictExpansion::Value(current.clone()));
    };

    let mut cp_entries: IndexMap<String, Node> = IndexMap::with_capacity(cur_entries.len());
    let mut templates: Vec<Node> = Vec::new();
    let mut overlays: Vec<Node> = Vec::new();
    // Anchor names declared via `+&: name` in this mapping. The
    // registration happens after the mapping is fully expanded so
    // the cache entry holds the final (merged) form rather than a
    // partial snapshot. Diverges slightly from `merge.py:516-517`,
    // which captures cp mid-iteration via Python's mutable reference
    // semantics; the retry loop in `expand_with` papers over any
    // ordering-dependent lookups.
    let mut declared_anchors: Vec<String> = Vec::new();

    for (key, value) in cur_entries {
        // Bare `+%` strategy key is data, copied as-is.
        if key == MERGE_STRATEGY_KEY {
            cp_entries.insert(key.clone(), value.clone());
            continue;
        }

        if key.starts_with('+') {
            // `+&: name` — declare this mapping as an anchor under
            // `name`. Mirrors `merge.py:515-518`. We collect names
            // now and register the final result after the loop.
            if key.len() == 2 && key.as_bytes()[1] == b'&' {
                if let Node::String(name) = value {
                    declared_anchors.push(name.clone());
                }
                continue;
            }

            let parsed = parse_merge_key(key)?;
            let Some(mk) = parsed else {
                // Not a recognized merge key; copy as-is.
                cp_entries.insert(key.clone(), value.clone());
                continue;
            };

            // Resolve template: anchor, file include, or pointer/relative.
            //
            // `effective_value` is the value used for raw/overlay
            // decisions. For most directives this is just `value`,
            // but for the map-form `+include: {file, merge}` the
            // inner `merge:` value takes over — the outer map is
            // configuration for the resolver, not a merge marker.
            let (resolution, effective_value) = if mk.anchor.is_some() {
                (resolve_anchor(&mk, anchors), value.clone())
            } else if mk.include.is_some() {
                resolve_include(&mk, value, cur_source, resolver)?
            } else {
                (resolve_pointer(doc, &mk, path)?, value.clone())
            };

            match resolution {
                TemplateResolution::Missing => {
                    includes
                        .entry(path.to_vec())
                        .or_default()
                        .push(IncludeEntry::Missing {
                            key: mk,
                            value: value.clone(),
                        });
                    // Keep the directive in cp so the retry loop can
                    // find it on the next pass.
                    cp_entries.insert(key.clone(), value.clone());
                    continue;
                }
                TemplateResolution::Found {
                    template,
                    template_path,
                } => {
                    // A directive value containing "raw" opts out of
                    // recursive expansion — the template is used
                    // as-is, with its own `+...` directives left
                    // verbatim in the result. Mirrors merge.py:340's
                    // `_is_raw(value)` gate. `effective_value` is
                    // used here so map-form includes can opt in via
                    // their inner `merge:` key.
                    let value_is_raw =
                        matches!(&effective_value, Node::String(s) if s.contains("raw"));
                    let template_is_mapping = matches!(template, Node::Mapping { .. });

                    // Recursion check and recursive expansion both
                    // gated on `!value_is_raw && template_is_mapping`
                    // (matches merge.py's combined `if not _is_raw…
                    // and isinstance(template, Mapping)` block).
                    if !value_is_raw
                        && template_is_mapping
                        && mk.include.is_none()
                        && mk.anchor.is_none()
                        && template_path.len() <= path.len()
                        && path[..template_path.len()] == template_path[..]
                    {
                        return Err(MergeError::MergeRejected(format!(
                            "recursive include {:?} in {:?} when including {}",
                            template_path, path, mk.key
                        )));
                    }

                    includes
                        .entry(path.to_vec())
                        .or_default()
                        .push(IncludeEntry::Resolved {
                            key: mk.clone(),
                            value: value.clone(),
                        });

                    let expanded_template = if !value_is_raw && template_is_mapping {
                        // Use the template's discovered path so its
                        // own relative includes resolve correctly.
                        expand_dict(doc, &template_path, includes, &template, resolver, anchors)?
                    } else {
                        template
                    };

                    if let Node::Mapping { .. } = &expanded_template {
                        let value_says_overlay = matches!(
                            &effective_value,
                            Node::String(s) if s.contains("overlay")
                        );
                        if value_says_overlay {
                            overlays.push(expanded_template);
                        } else {
                            templates.push(expanded_template);
                        }
                    } else {
                        // Template is a non-mapping value. If the
                        // current mapping has nothing else to
                        // contribute, replace it wholesale; else error.
                        if cur_entries.len() > 1 {
                            return Err(MergeError::MergeRejected(format!(
                                "cannot merge {} with non-map value",
                                mk.key
                            )));
                        }
                        return Ok(DictExpansion::Value(expanded_template));
                    }
                }
            }
            continue;
        }

        // Regular key: recurse into mappings and sequences.
        let mut child_path = path.to_vec();
        child_path.push(key.clone());
        let expanded_value = match value {
            Node::Mapping { .. } => {
                expand_dict(doc, &child_path, includes, value, resolver, anchors)?
            }
            Node::Sequence(items) => Node::Sequence(expand_list(
                doc,
                &child_path,
                includes,
                items,
                resolver,
                anchors,
            )?),
            other => other.clone(),
        };
        cp_entries.insert(key.clone(), expanded_value);
    }

    // Compose templates -> cp -> overlays via successive merges.
    let cp_node = Node::Mapping {
        entries: cp_entries,
        source: cur_source.clone(),
    };

    let result = if templates.is_empty() && overlays.is_empty() {
        cp_node
    } else {
        // Merge order: templates..., cp, overlays... (Python pops front
        // from `[t1..., cp, o1...]`, so each subsequent merge has the
        // next item as overlay over the running accumulator).
        let mut chain: Vec<Node> = Vec::with_capacity(templates.len() + overlays.len() + 1);
        chain.append(&mut templates);
        chain.push(cp_node);
        chain.append(&mut overlays);
        let mut accum = chain.remove(0);
        for next in chain {
            accum = merge(&accum, &next)?;
        }
        accum
    };

    // Register any `+&: name` declarations under the final result.
    // A re-declaration with the same name overwrites; matches a
    // later sibling winning if it uses the same anchor name.
    for name in declared_anchors {
        anchors.insert(name, result.clone());
    }

    Ok(DictExpansion::Mapping(result))
}

fn expand_list<R: IncludeResolver>(
    doc: &Node,
    path: &[String],
    includes: &mut Includes,
    items: &[Node],
    resolver: &R,
    anchors: &mut Anchors,
) -> Result<Vec<Node>> {
    let mut out: Vec<Node> = Vec::with_capacity(items.len());
    for (i, item) in items.iter().enumerate() {
        if let Node::Mapping { entries, .. } = item {
            // Items with `+%: whiteout` are dropped from the
            // expanded list (matches merge.py:636-637).
            if entries.get(MERGE_STRATEGY_KEY).and_then(node_str) == Some("whiteout") {
                continue;
            }

            let mut child_path = path.to_vec();
            child_path.push(i.to_string());
            let new_item = expand_dict(doc, &child_path, includes, item, resolver, anchors)?;
            // If the expanded value is a sequence, flatten its items
            // into the outer list (matches merge.py:639-642).
            if let Node::Sequence(inner) = new_item {
                out.extend(inner);
            } else {
                out.push(new_item);
            }
        } else {
            out.push(item.clone());
        }
    }
    Ok(out)
}

enum TemplateResolution {
    Missing,
    Found {
        template: Node,
        template_path: Vec<String>,
    },
}

fn resolve_pointer(
    doc: &Node,
    mk: &MergeKey,
    current_path: &[String],
) -> Result<TemplateResolution> {
    match find_template(doc, mk, current_path)? {
        Some((node, path)) => Ok(TemplateResolution::Found {
            template: node.clone(),
            template_path: path,
        }),
        None => Ok(TemplateResolution::Missing),
    }
}

/// Resolve a `+*name[.../pointer]` directive against the in-doc
/// anchor cache populated by `+&: name` declarations.
///
/// Pointer segments (`mk.pointer`) are walked into the anchor's
/// value after the name lookup (matches `merge.py::_find_template`
/// at line 393, post-anchor branch). `mk.relative` is ignored for
/// anchors — see the comment at `merge.py:376`.
fn resolve_anchor(mk: &MergeKey, anchors: &Anchors) -> TemplateResolution {
    let name = mk.anchor.as_ref().expect("anchor set");
    let Some(mut node) = anchors.get(name) else {
        return TemplateResolution::Missing;
    };
    for segment in &mk.pointer {
        node = match node {
            Node::Mapping { entries, .. } => match entries.get(segment) {
                Some(v) => v,
                None => return TemplateResolution::Missing,
            },
            Node::Sequence(items) => {
                match segment.parse::<usize>().ok().and_then(|i| items.get(i)) {
                    Some(v) => v,
                    None => return TemplateResolution::Missing,
                }
            }
            _ => return TemplateResolution::Missing,
        };
    }
    TemplateResolution::Found {
        template: node.clone(),
        template_path: Vec::new(),
    }
}

/// Resolve a `+include` directive's value into a load target and
/// an effective merge-value, then load it via `resolver`.
///
/// Supports both string and map forms from `docs/processing.rst:52-53`:
/// - `+include: foo.yaml` — target = `{file: "foo.yaml"}`, effective value = `"foo.yaml"`
/// - `+include: null` — target = `{file: ""}`, effective value = `Null`
/// - `+include: {file: foo.yaml, repository?, merge?}` — target = the file/repository,
///   effective value = inner `merge:` (or `Null` if absent)
///
/// The returned effective value is what the caller uses for
/// raw/overlay decisions — the outer map's keys are
/// resolver-config, not merge markers.
fn resolve_include<R: IncludeResolver>(
    mk: &MergeKey,
    value: &Node,
    current_source: &Source,
    resolver: &R,
) -> Result<(TemplateResolution, Node)> {
    let (file, repository, effective_value) = parse_include_value(mk, value)?;
    let target = IncludeTarget {
        file: &file,
        repository: repository.as_deref(),
    };
    let resolution = match resolver.load(current_source, &target)? {
        Some(node) => TemplateResolution::Found {
            template: node,
            // File includes have no in-doc path; use an empty path so
            // the recursion-detection check (which only fires when
            // !mk.include) doesn't kick in anyway.
            template_path: Vec::new(),
        },
        None => TemplateResolution::Missing,
    };
    Ok((resolution, effective_value))
}

/// Pull `file` / `repository` / effective-merge-value out of an
/// include directive's value. Errors on malformed map forms.
fn parse_include_value(mk: &MergeKey, value: &Node) -> Result<(String, Option<String>, Node)> {
    match value {
        Node::String(s) => Ok((s.clone(), None, value.clone())),
        Node::Null => Ok((String::new(), None, value.clone())),
        Node::Mapping { entries, .. } => {
            let file = match entries.get("file") {
                Some(Node::String(s)) => s.clone(),
                Some(other) => {
                    return Err(MergeError::MergeRejected(format!(
                        "{}: include map's `file` key must be a string, got {other:?}",
                        mk.key
                    )));
                }
                None => {
                    return Err(MergeError::MergeRejected(format!(
                        "{}: include map must have a `file` key",
                        mk.key
                    )));
                }
            };
            let repository = match entries.get("repository") {
                Some(Node::String(r)) => Some(r.clone()),
                Some(other) => {
                    return Err(MergeError::MergeRejected(format!(
                        "{}: include map's `repository` key must be a string, got {other:?}",
                        mk.key
                    )));
                }
                None => None,
            };
            let effective = entries.get("merge").cloned().unwrap_or(Node::Null);
            Ok((file, repository, effective))
        }
        other => Err(MergeError::MergeRejected(format!(
            "{}: include value must be a string, null, or map; got {other:?}",
            mk.key
        ))),
    }
}

fn count_missing(includes: &Includes) -> usize {
    includes
        .values()
        .flatten()
        .filter(|e| e.is_missing())
        .count()
}

/// Clean up after the retry loop has accepted that some optional
/// includes will never resolve.
///
/// Mirrors `merge.py:610-616`'s asymmetric behavior:
/// - If `path` is empty (directive at the top level), remove just
///   the `directive_key` from `expanded`.
/// - If `path` is non-empty (directive inside a sub-mapping),
///   remove the *entire sub-mapping* at `path` from its parent. The
///   reasoning is that the parent mapping's purpose was to host the
///   missing include; with the include gone, the mapping is treated
///   as having no useful content.
fn drop_directive_key(expanded: &mut Node, path: &[String], directive_key: &str) {
    if path.is_empty() {
        if let Node::Mapping { entries, .. } = expanded {
            entries.shift_remove(directive_key);
        }
        return;
    }
    let (parent_path, last) = path.split_at(path.len() - 1);
    let last_segment = &last[0];
    let parent = match walk_mut(expanded, parent_path) {
        Some(p) => p,
        None => return,
    };
    if let Node::Mapping { entries, .. } = parent {
        entries.shift_remove(last_segment);
    }
}

fn walk_mut<'a>(node: &'a mut Node, path: &[String]) -> Option<&'a mut Node> {
    let mut elem = node;
    for segment in path {
        elem = match elem {
            Node::Mapping { entries, .. } => entries.get_mut(segment)?,
            Node::Sequence(items) => {
                let idx: usize = segment.parse().ok()?;
                items.get_mut(idx)?
            }
            _ => return None,
        };
    }
    Some(elem)
}

/// Post-expansion cleanup: remove keys whose value is a mapping
/// carrying `+%: whiteout` or `+%: nullout`. Mirrors
/// `merge.py::_delete_deleted_keys`.
fn delete_deleted_keys(expanded: &mut Node) {
    if let Node::Mapping { entries, .. } = expanded {
        let to_delete: Vec<String> = entries
            .iter()
            .filter_map(|(k, v)| {
                if let Node::Mapping { entries: ve, .. } = v {
                    if let Some(s) = ve.get(MERGE_STRATEGY_KEY).and_then(node_str) {
                        if s == "whiteout" || s == "nullout" {
                            return Some(k.clone());
                        }
                    }
                }
                None
            })
            .collect();
        for k in &to_delete {
            entries.shift_remove(k);
        }
        for (_, v) in entries.iter_mut() {
            delete_deleted_keys(v);
        }
    } else if let Node::Sequence(items) = expanded {
        for item in items.iter_mut() {
            delete_deleted_keys(item);
        }
    }
}

fn node_str(n: &Node) -> Option<&str> {
    if let Node::String(s) = n {
        Some(s.as_str())
    } else {
        None
    }
}
