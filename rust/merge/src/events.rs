// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Parser-event checks for the YAML 1.2 (ruamel) mode.
//!
//! saphyr's tree has already resolved aliases and collapsed duplicate keys,
//! so what ruamel would load differently is detected from the parser's
//! events, before they reach the tree builder: anchors, aliases, `<<`,
//! duplicate and non-string keys, complex keys, tags other than the core
//! scalars and the vault tags, and more than one document.

use crate::node::vault_tag;
use crate::scalars::{Implicit, Schema};
use crate::Unsupported;
use saphyr_parser::{Event, ScalarStyle, Span, SpannedEventReceiver, Tag};
use std::collections::HashSet;

type Loader<'input> = saphyr::YamlLoader<'input, saphyr::MarkedYaml<'input>>;

/// The core-schema scalar tags the ruamel mode builds.
const CORE_SCALARS: [&str; 4] = ["str", "bool", "null", "timestamp"];

enum Frame {
    Sequence,
    Mapping {
        /// Whether the next node is a key.
        at_key: bool,
        keys: HashSet<String>,
    },
}

/// Forwards events to saphyr's loader until one shows something the ruamel
/// mode doesn't reproduce; then records why and stops building.
pub(crate) struct Checker<'input> {
    loader: Loader<'input>,
    schema: Schema,
    /// Accept anchors, aliases and `<<` ([`crate::LoadOptions::expand_aliases`]).
    expand_aliases: bool,
    frames: Vec<Frame>,
    documents: usize,
    declined: Option<(Unsupported, String)>,
}

impl<'input> Checker<'input> {
    pub(crate) fn new(loader: Loader<'input>, schema: Schema, expand_aliases: bool) -> Self {
        Self {
            loader,
            schema,
            expand_aliases,
            frames: Vec::new(),
            documents: 0,
            declined: None,
        }
    }

    /// The loaded documents, or why the mode declines them.
    pub(crate) fn into_documents(
        self,
    ) -> Result<Vec<saphyr::MarkedYaml<'input>>, (Unsupported, String)> {
        match self.declined {
            Some(why) => Err(why),
            None => Ok(self.loader.into_documents()),
        }
    }

    fn check(&mut self, ev: &Event<'_>, span: Span) -> Result<(), (Unsupported, String)> {
        let at = || format!("line {}", span.start.line());
        match ev {
            Event::DocumentStart(_) => {
                self.documents += 1;
                if self.documents > 1 {
                    return Err((Unsupported::MultipleDocuments, at()));
                }
            }
            Event::Alias(_) if !self.expand_aliases => return Err((Unsupported::Alias, at())),
            Event::Alias(_) => {
                if self.take_key_slot() {
                    return Err((
                        Unsupported::ComplexKey,
                        format!("an alias as a key at {}", at()),
                    ));
                }
            }
            Event::Scalar(text, style, anchor, tag) => {
                self.no_anchor(*anchor, &at)?;
                check_scalar_tag(tag.as_deref(), &at)?;
                if self.take_key_slot() {
                    self.check_key(text, *style, tag.as_deref(), &at)?;
                }
            }
            Event::SequenceStart(anchor, tag) | Event::MappingStart(anchor, tag) => {
                self.no_anchor(*anchor, &at)?;
                if let Some(tag) = tag.as_deref().filter(|t| !t.is_yaml_core_schema()) {
                    return Err((Unsupported::Tag, format!("{tag} at {}", at())));
                }
                if self.take_key_slot() {
                    return Err((Unsupported::ComplexKey, at()));
                }
                self.frames.push(if matches!(ev, Event::MappingStart(..)) {
                    Frame::Mapping {
                        at_key: true,
                        keys: HashSet::new(),
                    }
                } else {
                    Frame::Sequence
                });
            }
            Event::SequenceEnd | Event::MappingEnd => {
                self.frames.pop();
            }
            _ => {}
        }
        Ok(())
    }

    /// Whether the node starting now is a mapping key; advances the slot.
    fn take_key_slot(&mut self) -> bool {
        match self.frames.last_mut() {
            Some(Frame::Mapping { at_key, .. }) => {
                let key = *at_key;
                *at_key = !key;
                key
            }
            _ => false,
        }
    }

    fn check_key(
        &mut self,
        text: &str,
        style: ScalarStyle,
        tag: Option<&Tag>,
        at: &impl Fn() -> String,
    ) -> Result<(), (Unsupported, String)> {
        let is_string = match tag {
            Some(tag) => tag.is_yaml_core_schema() && tag.suffix == "str",
            None if style == ScalarStyle::Plain => {
                if text == "<<" && !self.expand_aliases {
                    return Err((Unsupported::MergeKey, at()));
                }
                // a merge key isn't a string, but has to be unique like one
                text == "<<" || self.schema.resolve(text) == Implicit::Str
            }
            None => true,
        };
        if !is_string {
            return Err((Unsupported::NonStringKey, at()));
        }
        let Some(Frame::Mapping { keys, .. }) = self.frames.last_mut() else {
            unreachable!("a key slot is taken only in a mapping");
        };
        if !keys.insert(text.to_string()) {
            return Err((Unsupported::DuplicateKey, at()));
        }
        Ok(())
    }
}

impl Checker<'_> {
    fn no_anchor(
        &self,
        anchor: usize,
        at: &impl Fn() -> String,
    ) -> Result<(), (Unsupported, String)> {
        if anchor == 0 || self.expand_aliases {
            Ok(())
        } else {
            Err((Unsupported::Anchor, at()))
        }
    }
}

/// The vault tags and the core scalar tags the mode builds pass.
fn check_scalar_tag(
    tag: Option<&Tag>,
    at: &impl Fn() -> String,
) -> Result<(), (Unsupported, String)> {
    let Some(tag) = tag else {
        return Ok(());
    };
    let core = tag.is_yaml_core_schema() && CORE_SCALARS.contains(&tag.suffix.as_str());
    if core || vault_tag(tag).is_some() {
        Ok(())
    } else {
        Err((Unsupported::Tag, format!("{tag} at {}", at())))
    }
}

impl<'input> SpannedEventReceiver<'input> for Checker<'input> {
    fn on_event(&mut self, ev: Event<'input>, span: Span) {
        if self.declined.is_some() {
            return;
        }
        match self.check(&ev, span) {
            Ok(()) => self.loader.on_event(ev, span),
            Err(why) => self.declined = Some(why),
        }
    }
}
