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
use unfurl_merge::formats::{Exponent, Format, IntBase};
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
/// if it's None). Quoted and block strings and formatted numbers are the
/// `ScalarString`, `ScalarInt` and `ScalarFloat` types ruamel builds with
/// `preserve_quotes`. A timestamp or vault value calls the function `tags` holds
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
        keep_formats: true,
    };
    let node = py
        .detach(|| load_text_with(text, path, &opts))
        .map_err(declined)?;
    Builder {
        py,
        mapping,
        sequence,
        tags,
        types: ScalarTypes::import(py)?,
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
    types: ScalarTypes<'py>,
}

/// ruamel's scalar types.
struct ScalarTypes<'py> {
    double_quoted: Bound<'py, PyAny>,
    single_quoted: Bound<'py, PyAny>,
    literal: Bound<'py, PyAny>,
    folded: Bound<'py, PyAny>,
    int: Bound<'py, PyAny>,
    binary: Bound<'py, PyAny>,
    octal: Bound<'py, PyAny>,
    hex: Bound<'py, PyAny>,
    hex_caps: Bound<'py, PyAny>,
    float: Bound<'py, PyAny>,
}

impl<'py> ScalarTypes<'py> {
    fn import(py: Python<'py>) -> PyResult<Self> {
        let strings = py.import("ruamel.yaml.scalarstring")?;
        let ints = py.import("ruamel.yaml.scalarint")?;
        Ok(Self {
            double_quoted: strings.getattr("DoubleQuotedScalarString")?,
            single_quoted: strings.getattr("SingleQuotedScalarString")?,
            literal: strings.getattr("LiteralScalarString")?,
            folded: strings.getattr("FoldedScalarString")?,
            int: ints.getattr("ScalarInt")?,
            binary: ints.getattr("BinaryInt")?,
            octal: ints.getattr("OctalInt")?,
            hex: ints.getattr("HexInt")?,
            hex_caps: ints.getattr("HexCapsInt")?,
            float: py
                .import("ruamel.yaml.scalarfloat")?
                .getattr("ScalarFloat")?,
        })
    }

    fn int_type(&self, base: IntBase) -> &Bound<'py, PyAny> {
        match base {
            IntBase::Decimal => &self.int,
            IntBase::Binary => &self.binary,
            IntBase::Octal => &self.octal,
            IntBase::Hex => &self.hex,
            IntBase::HexCaps => &self.hex_caps,
        }
    }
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
            Node::Formatted {
                value,
                format: Format::Keys(keys),
            } => self.mapping_with_keys(value, keys),
            Node::Formatted { value, format } => self.formatted(self.build(value)?, format),
        }
    }

    /// `value` as the ruamel type ``format`` names, with its attributes.
    fn formatted(&self, value: Bound<'py, PyAny>, format: &Format) -> PyResult<Bound<'py, PyAny>> {
        let types = &self.types;
        match format {
            Format::DoubleQuoted => types.double_quoted.call1((value,)),
            Format::SingleQuoted => types.single_quoted.call1((value,)),
            Format::Literal => types.literal.call1((value,)),
            Format::Folded { fold_pos } => {
                let folded = types.folded.call1((value,))?;
                if !fold_pos.is_empty() {
                    folded.setattr("fold_pos", PyList::new(self.py, fold_pos)?)?;
                }
                Ok(folded)
            }
            Format::Int {
                base,
                width,
                underscore,
            } => types
                .int_type(*base)
                .call((value,), Some(&self.int_kwargs(*width, *underscore)?)),
            Format::Float {
                width,
                prec,
                m_sign,
                m_lead0,
                exponent,
            } => types.float.call(
                (value,),
                Some(&self.float_kwargs(*width, *prec, *m_sign, *m_lead0, *exponent)?),
            ),
            Format::Keys(_) => Ok(value),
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

    /// `ScalarInt`'s keyword arguments; `underscore` is a list, as ruamel's is.
    fn int_kwargs(
        &self,
        width: Option<usize>,
        underscore: Option<(usize, bool, bool)>,
    ) -> PyResult<Bound<'py, PyDict>> {
        let kwargs = PyDict::new(self.py);
        kwargs.set_item("width", width)?;
        if let Some((digits, leading, trailing)) = underscore {
            let items = [
                digits.into_bound_py_any(self.py)?,
                leading.into_bound_py_any(self.py)?,
                trailing.into_bound_py_any(self.py)?,
            ];
            kwargs.set_item("underscore", PyList::new(self.py, items)?)?;
        }
        Ok(kwargs)
    }

    /// `ScalarFloat`'s keyword arguments.
    fn float_kwargs(
        &self,
        width: usize,
        prec: isize,
        m_sign: Option<char>,
        m_lead0: usize,
        exponent: Option<Exponent>,
    ) -> PyResult<Bound<'py, PyDict>> {
        let kwargs = PyDict::new(self.py);
        kwargs.set_item("width", width)?;
        kwargs.set_item("prec", prec)?;
        match m_sign {
            Some(sign) => kwargs.set_item("m_sign", sign.to_string())?,
            None => kwargs.set_item("m_sign", false)?,
        }
        kwargs.set_item("m_lead0", m_lead0)?;
        if let Some(exponent) = exponent {
            kwargs.set_item("exp", exponent.exp.to_string())?;
            kwargs.set_item("e_width", exponent.e_width)?;
            kwargs.set_item("e_sign", exponent.e_sign)?;
        }
        Ok(kwargs)
    }

    /// `mapping` (a [`Node::Mapping`]) with `keys` as ruamel's quoted strings.
    fn mapping_with_keys(
        &self,
        mapping: &Node,
        keys: &[(String, Format)],
    ) -> PyResult<Bound<'py, PyAny>> {
        let Node::Mapping { entries, .. } = mapping else {
            return self.build(mapping);
        };
        let map = self.mapping.call0()?;
        // `keys` are in the order of the mapping's own keys, which come first
        let mut keys = keys.iter().peekable();
        for (key, value) in entries {
            let value = self.build(value)?;
            match keys.next_if(|(quoted, _)| quoted == key) {
                Some((_, format)) => map.set_item(
                    self.formatted(PyString::new(self.py, key).into_any(), format)?,
                    value,
                )?,
                None => map.set_item(key, value)?,
            }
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
