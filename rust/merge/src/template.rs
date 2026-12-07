// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Rewriting a document by replacing whole sections, leaving the rest of
//! the bytes alone.
//!
//! The record round-trip goes through a `serde_json::Value`, which holds
//! no comments — so re-serializing a whole document drops every comment
//! in it, including ones nowhere near the records that changed. A
//! document's *layout* is generated (sections are key-sorted, fields have
//! a canonical order), so there is nothing to preserve there; what people
//! lose is what they wrote.
//!
//! Sections are the unit replaced; inside one, [`splice_entries`] adds and
//! removes whole entries and [`splice_value`] edits them, so the records a
//! change doesn't touch keep their bytes. Everything outside the holes,
//! envelope included, is copied through byte for byte.

use granit_parser::{Event, Parser};
use std::collections::HashMap;
use std::ops::Range;

/// One parser event and the bytes of `src` it covers.
type Located<'a> = (Event<'a>, Range<usize>);

/// Where one top-level section's body sits in the source.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Section {
    /// Byte range of the body — not including the `key:` line, which
    /// stays in the template.
    pub body: Range<usize>,
    /// Column the body is indented to, so a replacement can be written
    /// to match.
    pub indent: usize,
}

/// A document split into the parts that stay and the parts that can be
/// replaced.
///
/// Two shapes, because a mapping has two: a value on its own lines,
/// which is replaced as a block and re-indented, and a value sharing
/// its key's line, which is replaced as the bytes it occupies. The
/// second matters more than it looks — a scalar's span stops before any
/// comment following it, so swapping one leaves the rest of the
/// enclosing body, comments and all, untouched.
#[derive(Debug)]
pub struct Template {
    source: String,
    sections: HashMap<String, Section>,
    inline: HashMap<String, Range<usize>>,
}

impl Template {
    /// Split `src`, or `None` when it is not a YAML document whose root
    /// is a mapping — the only shape this can rewrite. A caller that
    /// gets `None` should fall back to re-serializing the whole
    /// document.
    pub fn parse(src: &str) -> Option<Self> {
        let events = scan(src)?;

        // The stream and document preamble, then the root, which has to
        // be a mapping for sections to mean anything.
        let mut i = 0;
        while matches!(
            events.get(i)?.0,
            Event::StreamStart | Event::DocumentStart(..)
        ) {
            i += 1;
        }
        if !matches!(events.get(i)?.0, Event::MappingStart(..)) {
            return None;
        }
        i += 1;

        let mut sections = HashMap::new();
        let mut inline = HashMap::new();
        while let Some((event, _)) = events.get(i) {
            if matches!(event, Event::MappingEnd) {
                break;
            }
            let name = match event {
                Event::Scalar(text, ..) => Some(text.to_string()),
                // A complex key (`? [a, b]`) names no section, but its
                // pair still has to be stepped over.
                _ => None,
            };
            let value = end_of_node(&events, i);
            i = end_of_node(&events, value);
            let (Some(name), Some((node, first))) = (name, events.get(value)) else {
                continue;
            };

            let value_start = first.start;
            // Take whole lines: the body's first character sits after the
            // indentation, which is already in the source, so a hole that
            // began there would have a replacement indented twice. Widen
            // to the line start and the hole becomes line-aligned.
            let line_start = src[..value_start].rfind('\n').map_or(0, |n| n + 1);
            if !src[line_start..value_start].trim().is_empty() {
                // Something other than indentation precedes the value on
                // its line. A lone scalar is still replaceable in place:
                // its span covers the value and nothing else, so a
                // comment after it stays put. A flow collection is not
                // offered -- its span is right, but nothing needs it yet
                // and admitting it would widen what `render` has to be
                // correct about. An empty span is no value at all.
                if i - value == 1 && matches!(node, Event::Scalar(..)) && !first.is_empty() {
                    inline.insert(name, first.clone());
                }
                continue;
            }
            let last = last_content_end(&events[value..i]).unwrap_or(value_start);
            sections.insert(
                name,
                Section {
                    indent: value_start - line_start,
                    body: line_start..line_end(src, last),
                },
            );
        }
        Some(Template {
            source: src.to_string(),
            sections,
            inline,
        })
    }

    /// The text of a section's body, at the indentation it sits at.
    pub fn body(&self, section: &Section) -> &str {
        &self.source[section.body.clone()]
    }

    /// The named section, if the document has one whose body sits on
    /// its own lines.
    pub fn section(&self, name: &str) -> Option<&Section> {
        self.sections.get(name)
    }

    /// The span of the named key's value when it shares the key's line,
    /// covering the value and nothing after it.
    ///
    /// Separate from [`Self::section`] so a caller that only knows how
    /// to replace block bodies is unaffected by the existence of these.
    pub fn inline(&self, name: &str) -> Option<&Range<usize>> {
        self.inline.get(name)
    }

    /// The document with each named section's body replaced. Sections
    /// not named are copied through unchanged, as is everything between
    /// them.
    ///
    /// A replacement is the body's text at column 0; it is indented here
    /// to match where it is going, so a document indented differently
    /// from whatever produced the replacement still comes out
    /// consistent.
    pub fn render(&self, replacements: &HashMap<&str, String>) -> String {
        // `None` indent marks an inline hole, which is spliced as the
        // one line it is rather than re-indented.
        let mut holes: Vec<(&Range<usize>, Option<usize>, &String)> = replacements
            .iter()
            .filter_map(|(name, text)| match self.sections.get(*name) {
                Some(section) => Some((&section.body, Some(section.indent), text)),
                None => Some((self.inline.get(*name)?, None, text)),
            })
            .collect();
        holes.sort_by_key(|(range, _, _)| range.start);

        let mut out = String::with_capacity(self.source.len());
        let mut cursor = 0;
        for (range, indent, text) in holes {
            out.push_str(&self.source[cursor..range.start]);
            match indent {
                Some(indent) => out.push_str(&indent_block(text, indent)),
                None => out.push_str(text.trim_end_matches('\n')),
            }
            cursor = range.end;
        }
        out.push_str(&self.source[cursor..]);
        out
    }
}

/// Whether `after` puts a key `before` lacks ahead of one `before` has.
fn adds_among(
    before: &serde_json::Map<String, serde_json::Value>,
    after: &serde_json::Map<String, serde_json::Value>,
) -> bool {
    let last_kept = after.keys().rposition(|k| before.contains_key(k));
    let first_added = after.keys().position(|k| !before.contains_key(k));
    matches!((first_added, last_kept), (Some(added), Some(kept)) if added < kept)
}

/// `body` rewritten to hold `after` instead of `before`, replacing only
/// the sub-bodies that differ, or `None` when its shape does not allow
/// it.
///
/// The generalisation of `splice_touched_sections` in `unfurl-git-sync` to
/// arbitrary depth. Sound here and not for plain YAML for the reason
/// [the module docs](self) gives: record-level spans are invalidated by the
/// key-sort a cloudmap section gets on write, and a literate block is
/// never sorted — it is updated in place.
///
/// A key added or removed at a level makes that level un-spliceable, so
/// the failure widens the diff by one enclosing body rather than
/// escaping to the whole document.
pub fn splice_value(
    body: &str,
    before: &serde_json::Value,
    after: &serde_json::Value,
) -> Option<String> {
    splice_value_at(body, before, after, 0)
}

/// [`splice_value`] for a body whose column 0 sits `indent` columns in,
/// so what it writes wraps where it would there.
pub fn splice_value_at(
    body: &str,
    before: &serde_json::Value,
    after: &serde_json::Value,
    indent: usize,
) -> Option<String> {
    let (before, after) = (before.as_object()?, after.as_object()?);
    // A key *removed* at this level leaves a hole `Template` cannot
    // close, so the caller re-serializes the enclosing body. A key
    // added is fine where `after` puts it after the ones already here;
    // one it puts among them takes re-serializing this body too.
    if before.keys().any(|k| !after.contains_key(k)) || adds_among(before, after) {
        return None;
    }
    let template = Template::parse(body)?;
    let mut replacements: HashMap<&str, String> = HashMap::new();
    for (key, was) in before {
        let now = &after[key];
        if was == now {
            continue;
        }
        let text = match template.section(key) {
            Some(section) => {
                let nested = dedent_block(template.body(section), section.indent);
                let at = indent + section.indent;
                splice_value_at(&nested, was, now, at)
                    .unwrap_or_else(|| crate::emit::to_yaml_at(now, at))
            }
            // A value sharing its key's line is swapped where it sits,
            // so the comment after it and every comment elsewhere in
            // this body survive -- which is the whole difference for a
            // scalar field, the most common thing an edit touches. A
            // long one wraps onto the lines below, and a comment after
            // it still follows it. A block scalar cannot go on a key's
            // line, and widening the hole to fit one would swallow the
            // comment this exists to keep.
            None => {
                let hole = template.inline(key)?;
                let line = &body[body[..hole.start].rfind('\n').map_or(0, |n| n + 1)..hole.start];
                let key_column = line.len() - line.trim_start_matches(' ').len();
                let column = line.chars().count();
                crate::emit::inline_scalar(now, column, key_column + 2, indent)?
            }
        };
        replacements.insert(key.as_str(), text);
    }
    let mut out = template.render(&replacements);

    let added: serde_json::Map<String, serde_json::Value> = after
        .iter()
        .filter(|(key, _)| !before.contains_key(*key))
        .map(|(key, value)| (key.clone(), value.clone()))
        .collect();
    if !added.is_empty() {
        if !out.is_empty() && !out.ends_with('\n') {
            out.push('\n');
        }
        out.push_str(&crate::emit::to_yaml_at(
            &serde_json::Value::Object(added),
            indent,
        ));
    }
    Some(out)
}

/// Serialize a YAML fragment at column 0 with [`crate::emit::to_yaml`];
/// it never fails.
pub fn to_yaml(value: &serde_json::Value, _file_path: &str) -> crate::error::Result<String> {
    Ok(crate::emit::to_yaml(value))
}

/// Each key of `src`, a block mapping whose keys sit at column 0, with
/// the bytes of its entry: from the start of the key's line to the end of
/// the value's last line. `None` when `src` isn't such a mapping or a key
/// isn't a scalar starting its line.
pub fn entries(src: &str) -> Option<Vec<(String, Range<usize>)>> {
    let events = scan(src)?;
    let mut i = 0;
    while matches!(
        events.get(i)?.0,
        Event::StreamStart | Event::DocumentStart(..)
    ) {
        i += 1;
    }
    if !matches!(events.get(i)?.0, Event::MappingStart(..)) {
        return None;
    }
    i += 1;
    let mut out = Vec::new();
    while let Some((event, key_range)) = events.get(i) {
        let name = match event {
            Event::MappingEnd => break,
            Event::Scalar(text, ..) => text.to_string(),
            _ => return None,
        };
        let start = src[..key_range.start].rfind('\n').map_or(0, |n| n + 1);
        if start != key_range.start && !matches!(src.as_bytes()[start], b'"' | b'\'') {
            return None;
        }
        let value = end_of_node(&events, i);
        i = end_of_node(&events, value);
        let last = last_content_end(&events[value..i]).unwrap_or(key_range.end);
        out.push((name, start..line_end(src, last)));
    }
    Some(out)
}

/// `src`, a mapping [`entries`] can read, with each entry of `blocks`
/// (key, text) replacing the key's entry or, for a key `src` lacks,
/// inserted after the entry of the key before it in `order`, and the
/// entries of `removed` taken out. Every other byte is kept, comments
/// between entries included. `None` when `src` can't be read so.
pub fn splice_entries(
    src: &str,
    blocks: &[(&str, &str)],
    removed: &[&str],
    order: &[&str],
) -> Option<String> {
    let found = entries(src)?;
    let span = |key: &str| found.iter().find(|(k, _)| k == key).map(|(_, r)| r.clone());
    let rank = |key: &str| order.iter().position(|k| *k == key).unwrap_or(order.len());
    // (start, end, rank in `order`, text): inserts at one position keep
    // the order of `order`
    let mut edits: Vec<(usize, usize, usize, String)> = Vec::new();
    for key in removed {
        let range = span(key)?;
        edits.push((range.start, range.end, 0, String::new()));
    }
    for (key, text) in blocks {
        let text = with_newline(text);
        match span(key) {
            Some(range) => edits.push((range.start, range.end, rank(key), text)),
            None => {
                let at = insertion_point(&found, removed, order, key);
                let text = match at == src.len() && !src.is_empty() && !src.ends_with('\n') {
                    true => format!("\n{text}"),
                    false => text,
                };
                edits.push((at, at, rank(key), text));
            }
        }
    }
    edits.sort_by_key(|(start, end, rank, _)| (*start, *end, *rank));
    let mut out = String::with_capacity(src.len());
    let mut cursor = 0;
    for (start, end, _, text) in edits {
        if start < cursor {
            return None;
        }
        out.push_str(&src[cursor..start]);
        out.push_str(&text);
        cursor = end;
    }
    out.push_str(&src[cursor..]);
    Some(out)
}

/// Where an entry for `key` goes in a mapping holding `found`: after the
/// entry of the nearest key before it in `order` that is kept, else before
/// the first kept entry, else at the end.
fn insertion_point(
    found: &[(String, Range<usize>)],
    removed: &[&str],
    order: &[&str],
    key: &str,
) -> usize {
    let kept = |k: &str| !removed.contains(&k);
    let before = &order[..order.iter().position(|k| *k == key).unwrap_or(order.len())];
    let after_previous = before
        .iter()
        .rev()
        .find_map(|k| found.iter().find(|(f, _)| f == k && kept(f)))
        .map(|(_, range)| range.end);
    after_previous
        .or_else(|| found.iter().find(|(f, _)| kept(f)).map(|(_, r)| r.start))
        .unwrap_or_else(|| found.last().map_or(0, |(_, r)| r.end))
}

fn with_newline(text: &str) -> String {
    match text.ends_with('\n') {
        true => text.to_string(),
        false => format!("{text}\n"),
    }
}

/// Every event in `src` with the bytes it covers, or `None` if the
/// document does not parse or the parser cannot place an event in the
/// source.
///
/// Comments are dropped here. They are the reason this module exists,
/// but they play no part in finding a section: what bounds a body is the
/// last *content* event inside it, and a comment is never that.
fn scan(src: &str) -> Option<Vec<Located<'_>>> {
    let mut events = Vec::new();
    for next in Parser::new_from_str(src) {
        let (event, span) = next.ok()?;
        if matches!(event, Event::Comment(..)) {
            continue;
        }
        events.push((event, span.byte_range()?));
    }
    Some(events)
}

/// The index one past the last event of the node beginning at `i`.
fn end_of_node(events: &[Located<'_>], mut i: usize) -> usize {
    let mut depth = 0usize;
    while let Some((event, _)) = events.get(i) {
        i += 1;
        match event {
            Event::MappingStart(..) | Event::SequenceStart(..) => depth += 1,
            Event::MappingEnd | Event::SequenceEnd => {
                depth = depth.saturating_sub(1);
                if depth == 0 {
                    return i;
                }
            }
            _ if depth == 0 => return i,
            _ => {}
        }
    }
    i
}

/// The end of the last event in `node` that is part of a value.
///
/// A collection's closing event carries the position of whatever comes
/// *after* the collection rather than of the collection itself, so
/// counting it would run every section to the start of the next one --
/// over any comment sitting in between. Content events are what mark
/// where a value really stops, and a line of a block scalar is one of
/// them however much it looks like a comment.
fn last_content_end(node: &[Located<'_>]) -> Option<usize> {
    node.iter()
        .filter(|(event, _)| !matches!(event, Event::MappingEnd | Event::SequenceEnd))
        .map(|(_, range)| range.end)
        .max()
}

/// The start of the line after the one `at` ends on, so that a body is
/// always cut at a line boundary.
///
/// `at` is an exclusive end. When it already sits just past a newline --
/// a block scalar takes in the line break that ends it -- the body stops
/// there instead of swallowing the line that follows.
fn line_end(src: &str, at: usize) -> usize {
    if at > 0 && src.as_bytes()[at - 1] == b'\n' {
        return at;
    }
    src[at..].find('\n').map_or(src.len(), |i| at + i + 1)
}

/// Strip up to `indent` leading spaces from every line, the inverse of
/// [`indent_block`]. Used to take a section body out of one document at
/// its indentation before putting it into another at that one\'s.
pub fn dedent_block(text: &str, indent: usize) -> String {
    let mut out = String::with_capacity(text.len());
    for line in text.lines() {
        let strip = line.len() - line.trim_start_matches(' ').len();
        out.push_str(&line[strip.min(indent)..]);
        out.push('\n');
    }
    out
}

/// Prefix every non-empty line of `text` with `indent` spaces.
pub fn indent_block(text: &str, indent: usize) -> String {
    let pad = " ".repeat(indent);
    let mut out = String::with_capacity(text.len() + text.lines().count() * indent);
    for line in text.lines() {
        if !line.is_empty() {
            out.push_str(&pad);
            out.push_str(line);
        }
        out.push('\n');
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    const DOC: &str = "\
# what this file is
apiVersion: unfurl/v1alpha1
kind: CloudMap
repositories:
  b:
    name: b
  a:
    name: a

# about artifacts
artifacts:
  z:
    name: z
";

    fn body<'a>(t: &'a Template, name: &str) -> &'a str {
        &t.source[t.section(name).expect("section").body.clone()]
    }

    #[test]
    fn a_body_stops_before_a_comment_about_what_follows() {
        let t = Template::parse(DOC).expect("parses");
        // The blank line and the comment fall between the last record of
        // `repositories` and the event that closes it; leaving them out
        // of the body is what keeps a comment about `artifacts` from
        // being deleted when `repositories` is rewritten.
        assert_eq!(
            body(&t, "repositories"),
            "  b:\n    name: b\n  a:\n    name: a\n"
        );
        assert_eq!(body(&t, "artifacts"), "  z:\n    name: z\n");
        assert_eq!(t.section("repositories").expect("section").indent, 2);
    }

    /// Entries inserted at one place come out in `order`, whatever order
    /// they're given in; a removed entry takes only its own lines, and the
    /// comment above it stays.
    #[test]
    fn splice_entries_inserts_in_order_and_removes_only_the_entry() {
        const SRC: &str = "\
'a':
  x: 1
# about c
\"c\":
  x: 3
e:
  x: 5
";
        let out = splice_entries(
            SRC,
            &[("d2", "d2:\n  x: 42\n"), ("d1", "d1:\n  x: 41\n")],
            &["c"],
            &["a", "d1", "d2", "e"],
        )
        .expect("splices");
        assert_eq!(
            out,
            "'a':\n  x: 1\nd1:\n  x: 41\nd2:\n  x: 42\n# about c\ne:\n  x: 5\n"
        );
    }

    const SHORT: &str = "\
name: a  # the name
# about the description
description: short  # kept
path: p
";

    /// `SHORT` with a 99-character description, as ruamel wraps it four
    /// columns in: from column 17, broken at the first space past column
    /// 80, continued at column 6.
    fn wrapped() -> (serde_json::Value, String) {
        let long = format!("{}end", "word ".repeat(19));
        let first = format!("{}word", "word ".repeat(12));
        let text = SHORT.replace("short", &format!("{first}\n  {}end", "word ".repeat(6)));
        (
            serde_json::json!({"name": "a", "description": long, "path": "p"}),
            text,
        )
    }

    /// An edited value too long for its line wraps in its hole where it
    /// would at the body's real column; the comments after it and above
    /// it stay.
    #[test]
    fn a_long_value_wraps_in_its_hole() {
        let before = serde_json::json!({"name": "a", "description": "short", "path": "p"});
        let (after, want) = wrapped();
        assert_eq!(splice_value_at(SHORT, &before, &after, 4), Some(want));
        // the same body at column 0 wraps later
        let at_zero = splice_value(SHORT, &before, &after).expect("splices");
        assert!(
            at_zero.contains(&format!("{}word\n  word", "word ".repeat(13))),
            "{at_zero}"
        );
    }

    /// A wrapped value's hole covers every line of it.
    #[test]
    fn a_wrapped_value_is_replaced_whole() {
        let (before, src) = wrapped();
        let after = serde_json::json!({"name": "a", "description": "brief", "path": "p"});
        let want = SHORT.replace("short", "brief");
        assert_eq!(splice_value_at(&src, &before, &after, 4), Some(want));
    }

    /// A nested body's edits wrap at its real column.
    #[test]
    fn a_nested_value_wraps_at_its_real_column() {
        let body = "outer:\n  description: short  # kept\n";
        let before = serde_json::json!({"outer": {"description": "short"}});
        let long = format!("{}end", "word ".repeat(19));
        let after = serde_json::json!({"outer": {"description": long}});
        // two columns in, the value starts at column 17, as in `wrapped`
        let want = format!(
            "outer:\n  description: {}word\n    {}end  # kept\n",
            "word ".repeat(12),
            "word ".repeat(6)
        );
        assert_eq!(splice_value_at(body, &before, &after, 2), Some(want));
    }

    /// A key added to a body further in wraps at its real column.
    #[test]
    fn an_added_value_wraps_at_its_real_column() {
        let before = serde_json::json!({"name": "a", "description": "short", "path": "p"});
        let note = serde_json::json!({"note": format!("{}end", "word ".repeat(19))});
        let mut after = before.clone();
        after["note"] = note["note"].clone();
        let added = crate::emit::to_yaml_at(&note, 4);
        assert_ne!(added, crate::emit::to_yaml(&note), "the column matters");
        assert_eq!(
            splice_value_at(SHORT, &before, &after, 4),
            Some(format!("{SHORT}{added}"))
        );
    }

    /// A literal block can't go on a key's line: the level is re-rendered.
    #[test]
    fn a_literal_block_is_not_put_in_a_hole() {
        let before = serde_json::json!({"name": "a", "description": "short", "path": "p"});
        let after = serde_json::json!({"name": "a", "description": "a\nb", "path": "p"});
        assert_eq!(splice_value_at(SHORT, &before, &after, 4), None);
    }

    /// A block scalar can hold a line that starts with `#`. It is text,
    /// not a comment, and cutting it off the end of the section that
    /// holds it would take a line out of a value.
    #[test]
    fn a_hash_line_inside_a_block_scalar_is_not_a_comment() {
        const BLOCK: &str = "\
kind: CloudMap
repositories:
  a:
    notes: |
      first line
      # text, not a comment
artifacts:
  z:
    name: z
";
        let t = Template::parse(BLOCK).expect("parses");
        assert_eq!(
            body(&t, "repositories"),
            "  a:\n    notes: |\n      first line\n      # text, not a comment\n"
        );
    }

    /// The same, at the end of the document, where there is no next key
    /// to bound the section.
    #[test]
    fn a_trailing_block_scalar_keeps_its_hash_lines() {
        const BLOCK: &str = "\
kind: CloudMap
repositories:
  a:
    notes: |
      first line
      # text, not a comment
";
        let t = Template::parse(BLOCK).expect("parses");
        assert_eq!(
            body(&t, "repositories"),
            "  a:\n    notes: |\n      first line\n      # text, not a comment\n"
        );
        // And the value survives a round trip through a replacement of
        // some *other* part of the document.
        let out = t.render(&HashMap::from([("kind", "CloudMap\n".to_string())]));
        let parsed: serde_json::Value = serde_saphyr::from_str(&out).expect("still valid yaml");
        assert_eq!(
            parsed["repositories"]["a"]["notes"],
            "first line\n# text, not a comment\n"
        );
    }

    #[test]
    fn replacing_a_section_leaves_every_other_byte_alone() {
        let t = Template::parse(DOC).expect("parses");
        let out = t.render(&HashMap::from([(
            "repositories",
            "a:\n  name: a\nc:\n  name: c\n".to_string(),
        )]));
        assert_eq!(
            out,
            "\
# what this file is
apiVersion: unfurl/v1alpha1
kind: CloudMap
repositories:
  a:
    name: a
  c:
    name: c

# about artifacts
artifacts:
  z:
    name: z
"
        );
    }

    #[test]
    fn replacing_every_section_still_keeps_the_envelope_and_comments() {
        let t = Template::parse(DOC).expect("parses");
        let out = t.render(&HashMap::from([
            ("repositories", "x:\n  name: x\n".to_string()),
            ("artifacts", "y:\n  name: y\n".to_string()),
        ]));
        assert!(out.starts_with("# what this file is\napiVersion:"), "{out}");
        assert!(out.contains("# about artifacts\n"), "{out}");
        assert!(out.contains("  x:\n    name: x\n"), "{out}");
        assert!(out.contains("  y:\n    name: y\n"), "{out}");
        assert!(!out.contains("name: z"), "{out}");
    }

    #[test]
    fn a_replacement_round_trips_as_yaml() {
        let t = Template::parse(DOC).expect("parses");
        let out = t.render(&HashMap::from([(
            "repositories",
            "a:\n  name: a\n".to_string(),
        )]));
        let parsed: serde_json::Value = serde_saphyr::from_str(&out).expect("still valid yaml");
        assert_eq!(parsed["repositories"]["a"]["name"], "a");
        assert_eq!(parsed["artifacts"]["z"]["name"], "z");
        assert_eq!(parsed["kind"], "CloudMap");
    }

    /// The shapes a real document has -- URL keys containing `#`, block
    /// sequences, nested maps -- rather than a hand-made two-key toy.
    /// The fixture is a copy of a cloudmap, kept here so this crate
    /// stands alone; only its *shape* matters, so it never needs
    /// updating in step with anything.
    #[test]
    fn the_real_fixture_splits_into_sections() {
        let src = std::fs::read_to_string(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/tests/fixtures/sample_document.yaml"
        ))
        .expect("fixture");
        let t = Template::parse(&src).expect("parses");
        for name in [
            "repositories",
            "artifacts",
            "services",
            "instantiations",
            "types",
        ] {
            let section = t.section(name).unwrap_or_else(|| panic!("{name} missing"));
            assert_eq!(section.indent, 2, "{name}");
            assert!(!src[section.body.clone()].is_empty(), "{name} is empty");
        }
        // Replacing one section leaves the document parseable and every
        // other section untouched.
        let out = t.render(&HashMap::from([(
            "services",
            "only:\n  type: {}\n".to_string(),
        )]));
        let parsed: serde_json::Value = serde_saphyr::from_str(&out).expect("still valid yaml");
        assert!(parsed["services"].get("only").is_some(), "{out}");
        let before: serde_json::Value = serde_saphyr::from_str(&src).expect("fixture parses");
        assert_eq!(parsed["repositories"], before["repositories"]);
        assert_eq!(parsed["types"], before["types"]);
    }

    /// Byte and character offsets diverge as soon as a document holds
    /// multibyte text, and the parser can report either. A section that
    /// follows such text has to still be cut at the right place -- an
    /// off-by-a-few-bytes hole would splice into the middle of a line.
    #[test]
    fn a_section_after_multibyte_text_is_still_located_correctly() {
        let doc = "\
kind: CloudMap
repositories:
  a:
    name: caf\u{e9} \u{2615}
artifacts:
  z:
    name: z
";
        let t = Template::parse(doc).expect("parses");
        assert_eq!(body(&t, "artifacts"), "  z:\n    name: z\n");
        assert_eq!(
            body(&t, "repositories"),
            "  a:\n    name: caf\u{e9} \u{2615}\n"
        );
        let out = t.render(&HashMap::from([(
            "artifacts",
            "spliced:\n  name: spliced\n".to_string(),
        )]));
        let parsed: serde_json::Value = serde_saphyr::from_str(&out).expect("still valid yaml");
        assert_eq!(parsed["repositories"]["a"]["name"], "caf\u{e9} \u{2615}");
        assert_eq!(parsed["artifacts"]["spliced"]["name"], "spliced");
    }

    /// A scalar's span covers the value and nothing else, so swapping
    /// one leaves the comment after it -- and every other comment in the
    /// body -- exactly where it was. This is what a block replacement
    /// cannot do: it would take the whole body, comments and all.
    #[test]
    fn replacing_an_inline_scalar_leaves_its_comment_alone() {
        let doc = "\
# about the record
name: onecommons # the short name
count: 2
";
        let t = Template::parse(doc).expect("parses");
        assert!(t.section("name").is_none(), "a scalar has no block body");
        let out = t.render(&HashMap::from([("name", "onecommons.org\n".to_string())]));
        assert_eq!(
            out,
            "\
# about the record
name: onecommons.org # the short name
count: 2
"
        );
    }

    /// Only a lone scalar is offered inline. A flow collection's span is
    /// just as exact, but nothing needs it, and admitting it would widen
    /// what `render` has to be correct about.
    #[test]
    fn a_flow_collection_is_not_offered_inline() {
        let t = Template::parse("kind: CloudMap\nrepositories: {a: {name: a}}\n").expect("parses");
        assert!(t.inline("repositories").is_none());
        assert!(t.inline("kind").is_some(), "but a scalar is");
    }

    /// `repositories:` with nothing after it has no value to replace,
    /// and an empty span would splice text straight onto the key.
    #[test]
    fn an_empty_value_is_not_offered_inline() {
        let t = Template::parse("repositories:\nartifacts:\n  z:\n    name: z\n").expect("parses");
        assert!(t.inline("repositories").is_none());
        assert!(t.section("repositories").is_none());
    }

    /// A section written in flow style shares its key's line, so there
    /// is no line-aligned hole to cut. It must be left out rather than
    /// spliced -- widening to the line start would swallow the key.
    #[test]
    fn a_flow_style_section_is_not_offered() {
        let t = Template::parse("kind: CloudMap\nrepositories: {a: {name: a}}\n").expect("parses");
        assert!(t.section("repositories").is_none());
        assert!(t.section("kind").is_none(), "a scalar shares its line too");
    }

    /// An empty section has no body to replace -- the parser puts its
    /// null value on the key's own line -- so it is left out for the
    /// same reason a flow one is, and a write touching it re-serializes
    /// the document instead.
    #[test]
    fn an_empty_section_is_not_offered() {
        let t = Template::parse("kind: CloudMap\nrepositories:\nartifacts:\n  z:\n    name: z\n")
            .expect("parses");
        assert!(t.section("repositories").is_none());
        assert_eq!(body(&t, "artifacts"), "  z:\n    name: z\n");
    }

    #[test]
    fn a_document_that_is_not_a_mapping_has_no_template() {
        assert!(Template::parse("- a\n- b\n").is_none());
        assert!(Template::parse("just a scalar\n").is_none());
        assert!(Template::parse("key: [unclosed\n").is_none());
    }
}
