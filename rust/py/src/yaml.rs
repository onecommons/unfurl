// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! `load_yaml`: YAML loaded by `unfurl-merge` in its YAML 1.2 mode, whose
//! values equal those of Unfurl's ruamel loader (`make_yaml()` in
//! `unfurl/yamlloader.py`). A document it doesn't reproduce exactly raises
//! `YamlUnsupported`, and the caller loads it with ruamel.

use std::path::Path;

use pyo3::create_exception;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString, PyType};
use pyo3::IntoPyObjectExt;
use unfurl_merge::{load_text_with, LoadOptions, MergeError, Node, YamlVersion};

create_exception!(
    _rust,
    YamlUnsupported,
    PyValueError,
    "The Rust loader declines the document; load it with ruamel. `args` is `(reason, detail)`."
);

/// Load `text`, the contents of `path`, as Unfurl's ruamel loader would.
///
/// Mappings are instances of `mapping`, sequences of `sequence` (plain lists
/// if it's None). A timestamp or vault value calls the function `tags` holds
/// for its tag (`"!!timestamp"`, `"!vault"`, ...) with the scalar's text.
/// `expand_aliases` copies each alias's value in place and applies `<<` in
/// ruamel's key order instead of declining the document; only for documents
/// that won't be written back.
/// Raises `YamlUnsupported` with the reason when the document uses
/// something the loader doesn't reproduce, has a YAML error, or has a tag
/// without a function in `tags` or whose function raises.
#[pyfunction]
#[pyo3(signature = (text, path, mapping, sequence, tags, expand_aliases = false))]
fn load_yaml<'py>(
    py: Python<'py>,
    text: &str,
    path: Option<&str>,
    mapping: &Bound<'py, PyType>,
    sequence: Option<&Bound<'py, PyType>>,
    tags: &Bound<'py, PyDict>,
    expand_aliases: bool,
) -> PyResult<Bound<'py, PyAny>> {
    let path = Path::new(path.unwrap_or("<string>"));
    let opts = LoadOptions {
        version: YamlVersion::V1_2,
        expand_aliases,
    };
    let node = py
        .detach(|| load_text_with(text, path, &opts))
        .map_err(declined)?;
    Builder {
        py,
        mapping,
        sequence,
        tags,
    }
    .build(&node)
}

fn declined(error: MergeError) -> PyErr {
    match error {
        MergeError::Unsupported { reason, detail, .. } => {
            YamlUnsupported::new_err((reason.code(), detail))
        }
        other => YamlUnsupported::new_err(("parse", other.to_string())),
    }
}

/// Python objects for a loaded tree.
struct Builder<'a, 'py> {
    py: Python<'py>,
    mapping: &'a Bound<'py, PyType>,
    sequence: Option<&'a Bound<'py, PyType>>,
    tags: &'a Bound<'py, PyDict>,
}

impl<'py> Builder<'_, 'py> {
    fn build(&self, node: &Node) -> PyResult<Bound<'py, PyAny>> {
        let py = self.py;
        match node {
            Node::Null => Ok(py.None().into_bound(py)),
            Node::Bool(b) => b.into_bound_py_any(py),
            Node::Number(n) => number(py, n),
            Node::String(s) => Ok(PyString::new(py, s).into_any()),
            Node::Sequence(items) => self.sequence(items),
            Node::Mapping { entries, .. } => self.mapping(entries),
            Node::Tagged { tag, text } => self.tagged(tag, text),
        }
    }

    fn sequence(&self, items: &[Node]) -> PyResult<Bound<'py, PyAny>> {
        let items = items
            .iter()
            .map(|item| self.build(item))
            .collect::<PyResult<Vec<_>>>()?;
        let list = PyList::new(self.py, items)?;
        match self.sequence {
            Some(sequence) => sequence.call1((list,)),
            None => Ok(list.into_any()),
        }
    }

    fn mapping<'n>(
        &self,
        entries: impl IntoIterator<Item = (&'n String, &'n Node)>,
    ) -> PyResult<Bound<'py, PyAny>> {
        // Through `__setitem__`, not PyDict_SetItem: a dict subclass like
        // ruamel's CommentedMap keeps its own key order.
        let map = self.mapping.call0()?;
        for (key, value) in entries {
            map.set_item(key, self.build(value)?)?;
        }
        Ok(map)
    }

    /// Call the function for `tag`; its absence or its exception declines
    /// the document, chained to the exception.
    fn tagged(&self, tag: &str, text: &str) -> PyResult<Bound<'py, PyAny>> {
        let Some(construct) = self.tags.get_item(tag)? else {
            return Err(YamlUnsupported::new_err((
                "tag",
                format!("no constructor for {tag}"),
            )));
        };
        construct.call1((text,)).map_err(|cause| {
            let error =
                YamlUnsupported::new_err(("construct", format!("constructing {tag}: {cause}")));
            error.set_cause(self.py, Some(cause));
            error
        })
    }
}

fn number<'py>(py: Python<'py>, n: &serde_json::Number) -> PyResult<Bound<'py, PyAny>> {
    if let Some(u) = n.as_u64() {
        return u.into_bound_py_any(py);
    }
    if let Some(i) = n.as_i64() {
        return i.into_bound_py_any(py);
    }
    let f = n.as_f64().expect("a JSON number is an int or a float");
    f.into_bound_py_any(py)
}

/// Adds `load_yaml` and `YamlUnsupported` to the module.
pub fn add(m: &Bound<'_, PyModule>) -> PyResult<()> {
    let py = m.py();
    m.add_function(wrap_pyfunction!(load_yaml, m)?)?;
    m.add("YamlUnsupported", py.get_type::<YamlUnsupported>())?;
    Ok(())
}
