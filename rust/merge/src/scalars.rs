// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! Plain-scalar resolution and construction, as Unfurl's two Python loaders
//! do it.
//!
//! - [`Schema::PyYaml11`]: PyYAML's `Resolver` and `SafeConstructor` (the
//!   readonly AnsibleLoader path). Timestamps stay strings holding their
//!   source text.
//! - [`Schema::Ruamel12`] and [`Schema::Ruamel11`]: ruamel.yaml's round-trip
//!   loader (the writable path), YAML 1.2 unless the document starts with
//!   `%YAML 1.1`. Timestamps are [`Scalar::Timestamp`].
//!
//! The regexes are the libraries' implicit resolvers, tried in the order they
//! register them, and only those registered for the scalar's first character,
//! as both libraries look them up.

use regex::Regex;
use std::sync::LazyLock;

/// Which Python loader's rules to follow.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Schema {
    PyYaml11,
    Ruamel12,
    Ruamel11,
}

/// The type an implicit resolver gives a plain scalar.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Implicit {
    Bool,
    Float,
    Int,
    Null,
    Timestamp,
    /// `=` (`tag:yaml.org,2002:value`) or `<<` as a value: ruamel builds
    /// objects for these that this loader doesn't.
    Special,
    Str,
}

struct Row {
    kind: Implicit,
    /// The first characters the library registers the resolver under.
    first: &'static str,
    /// Whether the resolver is also registered for the empty string.
    empty: bool,
    re: Regex,
}

impl Row {
    fn matches(&self, text: &str) -> bool {
        let registered = match text.chars().next() {
            Some(c) => self.first.contains(c),
            None => self.empty,
        };
        registered && self.re.is_match(text)
    }
}

fn row(kind: Implicit, first: &'static str, pattern: &str) -> Row {
    Row {
        kind,
        first,
        empty: kind == Implicit::Null,
        re: Regex::new(pattern).expect("valid resolver regex"),
    }
}

const BOOL_FIRST: &str = "yYnNtTfFoO";
const FLOAT_FIRST: &str = "-+0123456789.";
const INT_FIRST: &str = "-+0123456789";
const NULL_FIRST: &str = "~nN";
const DIGITS: &str = "0123456789";
const BOOL_11: &str =
    "^(?:yes|Yes|YES|no|No|NO|true|True|TRUE|false|False|FALSE|on|On|ON|off|Off|OFF)$";
const NULL: &str = "^(?:~|null|Null|NULL|)$";
const TIMESTAMP: &str = concat!(
    r"^(?:[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]",
    r"|[0-9][0-9][0-9][0-9]-[0-9][0-9]?-[0-9][0-9]?",
    r"(?:[Tt]|[\x20\t]+)[0-9][0-9]?",
    r":[0-9][0-9]:[0-9][0-9](?:\.[0-9]*)?",
    r"(?:[\x20\t]*(?:Z|[-+][0-9][0-9]?(?::[0-9][0-9])?))?)$",
);

/// PyYAML's `resolver.py`.
static PYYAML_11: LazyLock<Vec<Row>> = LazyLock::new(|| {
    vec![
        row(Implicit::Bool, BOOL_FIRST, BOOL_11),
        row(
            Implicit::Float,
            FLOAT_FIRST,
            concat!(
                r"^(?:[-+]?(?:[0-9][0-9_]*)\.[0-9_]*(?:[eE][-+][0-9]+)?",
                r"|\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?",
                r"|[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+\.[0-9_]*",
                r"|[-+]?\.(?:inf|Inf|INF)",
                r"|\.(?:nan|NaN|NAN))$",
            ),
        ),
        row(
            Implicit::Int,
            INT_FIRST,
            concat!(
                r"^(?:[-+]?0b[0-1_]+",
                r"|[-+]?0[0-7_]+",
                r"|[-+]?(?:0|[1-9][0-9_]*)",
                r"|[-+]?0x[0-9a-fA-F_]+",
                r"|[-+]?[1-9][0-9_]*(?::[0-5]?[0-9])+)$",
            ),
        ),
        row(Implicit::Null, NULL_FIRST, NULL),
    ]
});

/// The `(1, 2)` rows of ruamel.yaml's `resolver.py`.
static RUAMEL_12: LazyLock<Vec<Row>> = LazyLock::new(|| {
    vec![
        row(
            Implicit::Bool,
            "tTfF",
            "^(?:true|True|TRUE|false|False|FALSE)$",
        ),
        row(
            Implicit::Float,
            FLOAT_FIRST,
            concat!(
                r"^(?:[-+]?(?:[0-9][0-9_]*)\.[0-9_]*(?:[eE][-+]?[0-9]+)?",
                r"|[-+]?(?:[0-9][0-9_]*)(?:[eE][-+]?[0-9]+)",
                r"|[-+]?\.[0-9_]+(?:[eE][-+][0-9]+)?",
                r"|[-+]?\.(?:inf|Inf|INF)",
                r"|\.(?:nan|NaN|NAN))$",
            ),
        ),
        row(
            Implicit::Int,
            INT_FIRST,
            concat!(
                r"^(?:[-+]?0b[0-1_]+",
                r"|[-+]?0o?[0-7_]+",
                r"|[-+]?[0-9_]+",
                r"|[-+]?0x[0-9a-fA-F_]+)$",
            ),
        ),
        row(Implicit::Special, "<", "^(?:<<)$"),
        row(Implicit::Null, NULL_FIRST, NULL),
        row(Implicit::Timestamp, DIGITS, TIMESTAMP),
        row(Implicit::Special, "=", "^(?:=)$"),
    ]
});

/// The `(1, 1)` rows of ruamel.yaml's `resolver.py`, for `%YAML 1.1`.
static RUAMEL_11: LazyLock<Vec<Row>> = LazyLock::new(|| {
    vec![
        row(
            Implicit::Bool,
            BOOL_FIRST,
            concat!(
                "^(?:y|Y|yes|Yes|YES|n|N|no|No|NO",
                "|true|True|TRUE|false|False|FALSE",
                "|on|On|ON|off|Off|OFF)$",
            ),
        ),
        row(
            Implicit::Float,
            FLOAT_FIRST,
            concat!(
                r"^(?:[-+]?(?:[0-9][0-9_]*)\.[0-9_]*(?:[eE][-+]?[0-9]+)?",
                r"|[-+]?(?:[0-9][0-9_]*)(?:[eE][-+]?[0-9]+)",
                r"|\.[0-9_]+(?:[eE][-+][0-9]+)?",
                r"|[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+\.[0-9_]*",
                r"|[-+]?\.(?:inf|Inf|INF)",
                r"|\.(?:nan|NaN|NAN))$",
            ),
        ),
        row(
            Implicit::Int,
            INT_FIRST,
            concat!(
                r"^(?:[-+]?0b[0-1_]+",
                r"|[-+]?0?[0-7_]+",
                r"|[-+]?(?:0|[1-9][0-9_]*)",
                r"|[-+]?0x[0-9a-fA-F_]+",
                r"|[-+]?[1-9][0-9_]*(?::[0-5]?[0-9])+)$",
            ),
        ),
        row(Implicit::Special, "<", "^(?:<<)$"),
        row(Implicit::Null, NULL_FIRST, NULL),
        row(Implicit::Timestamp, DIGITS, TIMESTAMP),
        row(Implicit::Special, "=", "^(?:=)$"),
    ]
});

impl Schema {
    fn rows(self) -> &'static [Row] {
        match self {
            Schema::PyYaml11 => &PYYAML_11,
            Schema::Ruamel12 => &RUAMEL_12,
            Schema::Ruamel11 => &RUAMEL_11,
        }
    }

    /// YAML 1.1 octal (`010`) and base-60 (`1:30`) numbers.
    fn is_yaml_11(self) -> bool {
        self != Schema::Ruamel12
    }

    /// The type of a plain, untagged scalar.
    pub(crate) fn resolve(self, text: &str) -> Implicit {
        self.rows()
            .iter()
            .find(|row| row.matches(text))
            .map_or(Implicit::Str, |row| row.kind)
    }

    /// Construct the value of `text` as type `kind` (`construct_yaml_*`).
    pub(crate) fn construct(self, kind: Implicit, text: &str) -> Result<Scalar, ScalarError> {
        match kind {
            Implicit::Null => Ok(Scalar::Null),
            Implicit::Bool => construct_bool(text).map(Scalar::Bool),
            Implicit::Int => self.construct_int(text).map(Scalar::Number),
            Implicit::Float => self.construct_float(text).map(Scalar::Number),
            Implicit::Timestamp => Ok(Scalar::Timestamp),
            Implicit::Special => Err(ScalarError::Unsupported(format!(
                "{text:?} resolves to a type this loader doesn't build"
            ))),
            Implicit::Str => Ok(Scalar::Str),
        }
    }

    /// Construct a scalar whose tag is in the core schema (`!!str`, `!!int`,
    /// ...). PyYAML mode keeps the text of other core tags. The ruamel
    /// modes build only `str`, `bool`, `null` and `timestamp`: ruamel reads
    /// an explicit `!!int` or `!!float` by whichever YAML version it last
    /// resolved (`!!int 010` is 8 in a 1.2 document), and fails on
    /// `!!float 1`.
    pub(crate) fn construct_tagged(self, suffix: &str, text: &str) -> Result<Scalar, ScalarError> {
        let kind = match (suffix, self) {
            ("str", _) => Implicit::Str,
            ("bool", _) => Implicit::Bool,
            ("null", _) => Implicit::Null,
            ("int", Schema::PyYaml11) => Implicit::Int,
            ("float", Schema::PyYaml11) => Implicit::Float,
            ("timestamp", Schema::Ruamel12 | Schema::Ruamel11) => Implicit::Timestamp,
            (_, Schema::PyYaml11) => Implicit::Str,
            _ => return Err(ScalarError::Unsupported(format!("the core tag !!{suffix}"))),
        };
        self.construct(kind, text)
    }

    fn construct_int(self, text: &str) -> Result<serde_json::Number, ScalarError> {
        let (negative, value) = signed(text);
        let bad = || ScalarError::Invalid(format!("not an int: {text:?}"));
        let radix =
            |digits: &str, radix: u32| u128::from_str_radix(digits, radix).map_err(|_| bad());
        let magnitude: u128 = if value == "0" {
            0
        } else if let Some(bits) = value.strip_prefix("0b") {
            radix(bits, 2)?
        } else if let Some(hex) = value.strip_prefix("0x") {
            radix(hex, 16)?
        } else if let (Some(octal), false) = (value.strip_prefix("0o"), self.is_yaml_11()) {
            radix(octal, 8)?
        } else if self.is_yaml_11() && value.starts_with('0') {
            radix(&value, 8)?
        } else if self.is_yaml_11() && value.contains(':') {
            sexagesimal_int(&value).ok_or_else(bad)?
        } else {
            radix(&value, 10)?
        };
        int_number(negative, magnitude).ok_or_else(|| {
            ScalarError::Unrepresentable(format!(
                "{text:?} is an int past 64 bits, which this loader can't hold"
            ))
        })
    }

    fn construct_float(self, text: &str) -> Result<serde_json::Number, ScalarError> {
        let (negative, value) = signed(text);
        let value = value.to_lowercase();
        let bad = || ScalarError::Invalid(format!("not a float: {text:?}"));
        let magnitude: f64 = if value == ".inf" {
            f64::INFINITY
        } else if value == ".nan" {
            f64::NAN
        } else if self.is_yaml_11() && value.contains(':') {
            // Summed from the last part up, in the libraries' order, so the
            // rounding matches.
            let mut total = 0.0;
            let mut base = 1.0;
            for part in value.rsplit(':') {
                total += part.parse::<f64>().map_err(|_| bad())? * base;
                base *= 60.0;
            }
            total
        } else {
            value.parse().map_err(|_| bad())?
        };
        let number = if negative { -magnitude } else { magnitude };
        // JSON numbers cannot hold `.inf` or `.nan`.
        serde_json::Number::from_f64(number).ok_or_else(|| {
            ScalarError::Unrepresentable(format!(
                "{text:?} is a non-finite float, which this loader can't hold"
            ))
        })
    }
}

/// A scalar constructed from its text and resolved type.
#[derive(Clone, Debug, PartialEq)]
pub(crate) enum Scalar {
    Null,
    Bool(bool),
    Number(serde_json::Number),
    /// A timestamp, kept as its text.
    Timestamp,
    Str,
}

/// Why a scalar couldn't be built.
#[derive(Clone, Debug, PartialEq)]
pub(crate) enum ScalarError {
    /// A valid value a JSON number can't hold (`.inf`, ints past 64 bits).
    Unrepresentable(String),
    /// Text the resolver accepted but the constructor rejects.
    Invalid(String),
    /// A type the ruamel modes don't build.
    Unsupported(String),
}

impl ScalarError {
    pub(crate) fn message(&self) -> &str {
        match self {
            ScalarError::Unrepresentable(m)
            | ScalarError::Invalid(m)
            | ScalarError::Unsupported(m) => m,
        }
    }
}

fn construct_bool(text: &str) -> Result<bool, ScalarError> {
    match text.to_lowercase().as_str() {
        "yes" | "y" | "true" | "on" => Ok(true),
        "no" | "n" | "false" | "off" => Ok(false),
        _ => Err(ScalarError::Invalid(format!("not a bool: {text:?}"))),
    }
}

/// Split off the sign the way `construct_yaml_int`/`_float` do, after
/// removing underscores.
fn signed(text: &str) -> (bool, String) {
    let value: String = text.chars().filter(|c| *c != '_').collect();
    match value.strip_prefix('-') {
        Some(rest) => (true, rest.to_string()),
        None => (false, value.strip_prefix('+').unwrap_or(&value).to_string()),
    }
}

fn sexagesimal_int(value: &str) -> Option<u128> {
    value.split(':').try_fold(0u128, |acc, part| {
        acc.checked_mul(60)?.checked_add(part.parse::<u128>().ok()?)
    })
}

fn int_number(negative: bool, magnitude: u128) -> Option<serde_json::Number> {
    if negative {
        let value = -i128::try_from(magnitude).ok()?;
        i64::try_from(value).ok().map(Into::into)
    } else {
        u64::try_from(magnitude).ok().map(Into::into)
    }
}

/// The string key Python's `json.dumps` gives a non-string key.
pub(crate) fn key_text(scalar: &Scalar, text: &str) -> String {
    match scalar {
        Scalar::Null => "null".into(),
        Scalar::Bool(b) => b.to_string(),
        Scalar::Number(n) => match n.as_f64() {
            Some(f) if n.is_f64() => format!("{f:?}"),
            _ => n.to_string(),
        },
        Scalar::Timestamp | Scalar::Str => text.to_string(),
    }
}

/// The schema for a ruamel-mode load: 1.2, or 1.1 when the first document
/// starts with a `%YAML 1.1` directive. `Err` names another version.
pub(crate) fn ruamel_schema(text: &str) -> Result<Schema, String> {
    for line in text.trim_start_matches('\u{feff}').lines() {
        let line = line.trim_end();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let Some(rest) = line.strip_prefix("%YAML") else {
            if line.starts_with('%') {
                continue;
            }
            break;
        };
        return match rest.split_whitespace().next() {
            Some("1.1") => Ok(Schema::Ruamel11),
            Some("1.2") => Ok(Schema::Ruamel12),
            other => Err(format!("%YAML {}", other.unwrap_or(""))),
        };
    }
    Ok(Schema::Ruamel12)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn value_in(schema: Schema, text: &str) -> serde_json::Value {
        match schema
            .construct(schema.resolve(text), text)
            .expect("constructs")
        {
            Scalar::Null => json!(null),
            Scalar::Bool(b) => json!(b),
            Scalar::Number(n) => serde_json::Value::Number(n),
            Scalar::Timestamp => json!({ "!!timestamp": text }),
            Scalar::Str => json!(text),
        }
    }

    fn value(text: &str) -> serde_json::Value {
        value_in(Schema::PyYaml11, text)
    }

    /// Each pair is what PyYAML's AnsibleLoader returns for `v: <text>`.
    #[test]
    fn plain_scalars_resolve_as_pyyaml_does() {
        let cases = [
            ("yes", json!(true)),
            ("Yes", json!(true)),
            ("YES", json!(true)),
            ("yEs", json!("yEs")),
            ("no", json!(false)),
            ("on", json!(true)),
            ("Off", json!(false)),
            ("y", json!("y")),
            ("n", json!("n")),
            ("TRUE", json!(true)),
            ("tRue", json!("tRue")),
            ("010", json!(8)),
            ("-010", json!(-8)),
            ("00", json!(0)),
            ("09", json!("09")),
            ("0o10", json!("0o10")),
            ("0b101", json!(5)),
            ("0x1F", json!(31)),
            ("0x_1f", json!(31)),
            ("+12", json!(12)),
            ("1_000", json!(1000)),
            ("0", json!(0)),
            ("1:30", json!(90)),
            ("-1:30:05", json!(-5405)),
            ("190:20:30.15", json!(685_230.15)),
            ("1e3", json!("1e3")),
            ("1.0e3", json!("1.0e3")),
            ("1.0e+3", json!(1000.0)),
            ("1.5", json!(1.5)),
            ("-.5", json!("-.5")),
            (".5", json!(0.5)),
            ("1.", json!(1.0)),
            ("1_0.5", json!(10.5)),
            ("~", json!(null)),
            ("null", json!(null)),
            ("Null", json!(null)),
            ("NULL", json!(null)),
            ("nUll", json!("nUll")),
            ("", json!(null)),
            ("2024-01-02", json!("2024-01-02")),
            ("0x", json!("0x")),
        ];
        for (text, want) in cases {
            assert_eq!(value(text), want, "{text:?}");
        }
    }

    /// Each pair is what Unfurl's ruamel loader (`make_yaml()`) returns for
    /// `v: <text>`, without and with a `%YAML 1.1` directive.
    #[test]
    fn plain_scalars_resolve_as_ruamel_does() {
        let cases_12 = [
            ("yes", json!("yes")),
            ("on", json!("on")),
            ("No", json!("No")),
            ("True", json!(true)),
            ("010", json!(10)),
            ("09", json!(9)),
            ("07", json!(7)),
            ("0o10", json!(8)),
            ("0o_7", json!(7)),
            ("0x1F", json!(31)),
            ("0b101", json!(5)),
            ("1_000", json!(1000)),
            ("0_", json!(0)),
            ("_1", json!("_1")),
            ("0b", json!("0b")),
            ("1:30", json!("1:30")),
            ("1e3", json!(1000.0)),
            ("1E3", json!(1000.0)),
            ("1.e3", json!(1000.0)),
            ("+.5", json!(0.5)),
            ("-.5", json!(-0.5)),
            ("~", json!(null)),
            ("", json!(null)),
            ("2024-01-02", json!({ "!!timestamp": "2024-01-02" })),
        ];
        for (text, want) in cases_12 {
            assert_eq!(value_in(Schema::Ruamel12, text), want, "{text:?}");
        }
        let cases_11 = [
            ("y", json!(true)),
            ("1e3", json!(1000.0)),
            ("0o7", json!("0o7")),
            ("07", json!(7)),
            ("010", json!(8)),
            ("1:30", json!(90)),
            ("1:30.5", json!(90.5)),
        ];
        for (text, want) in cases_11 {
            assert_eq!(value_in(Schema::Ruamel11, text), want, "{text:?}");
        }
    }

    /// Text the resolver accepts but ruamel can't build is an error, so the
    /// caller can let ruamel report it.
    #[test]
    fn ruamel_mode_rejects_what_ruamel_cannot_build() {
        for text in ["-_", "0x_", "=", "<<", ".inf", ".nan"] {
            let schema = Schema::Ruamel12;
            assert!(
                schema.construct(schema.resolve(text), text).is_err(),
                "{text:?}"
            );
        }
        for suffix in ["binary", "int", "float", "set"] {
            assert!(
                Schema::Ruamel12.construct_tagged(suffix, "1").is_err(),
                "{suffix}"
            );
        }
        assert_eq!(
            Schema::Ruamel12.construct_tagged("timestamp", "2024-01-02"),
            Ok(Scalar::Timestamp)
        );
    }

    #[test]
    fn a_yaml_directive_selects_the_ruamel_schema() {
        assert_eq!(ruamel_schema("a: 1\n"), Ok(Schema::Ruamel12));
        assert_eq!(
            ruamel_schema("# c\n\n%YAML 1.1\n---\na: 1\n"),
            Ok(Schema::Ruamel11)
        );
        assert_eq!(ruamel_schema("%YAML 1.2\n---\n"), Ok(Schema::Ruamel12));
        assert_eq!(
            ruamel_schema("%TAG ! tag:x,2000:\n%YAML 1.1\n---\n"),
            Ok(Schema::Ruamel11)
        );
        assert!(ruamel_schema("%YAML 1.3\n---\n").is_err());
        // A directive only counts before the document.
        assert_eq!(ruamel_schema("a: 1\n%YAML 1.1\n"), Ok(Schema::Ruamel12));
    }

    /// An int is a JSON int and a float a JSON float, as in Python.
    #[test]
    fn ints_and_floats_keep_their_kind() {
        assert!(value("010").is_i64());
        assert!(value("1.").is_f64());
        assert!(value("1:30").is_u64());
        assert!(value_in(Schema::Ruamel12, "1e3").is_f64());
    }

    #[test]
    fn values_a_json_number_cannot_hold_are_errors() {
        for text in [".inf", "-.Inf", ".NaN", "12345678901234567890123"] {
            let schema = Schema::PyYaml11;
            assert!(
                matches!(
                    schema.construct(schema.resolve(text), text),
                    Err(ScalarError::Unrepresentable(_))
                ),
                "{text:?}"
            );
        }
        assert_eq!(
            value("12345678901234567890"),
            json!(12_345_678_901_234_567_890u64)
        );
    }

    /// `!!int "12"` and `!!float 1` are what SafeConstructor gives.
    #[test]
    fn core_tags_force_the_type() {
        let schema = Schema::PyYaml11;
        assert_eq!(
            schema.construct_tagged("int", "12"),
            Ok(Scalar::Number(12.into()))
        );
        assert_eq!(
            schema.construct_tagged("float", "1"),
            Ok(Scalar::Number(
                serde_json::Number::from_f64(1.0).expect("finite")
            ))
        );
        assert_eq!(schema.construct_tagged("str", "123"), Ok(Scalar::Str));
        assert_eq!(
            schema.construct_tagged("bool", "On"),
            Ok(Scalar::Bool(true))
        );
        assert_eq!(schema.construct_tagged("null", "x"), Ok(Scalar::Null));
        assert_eq!(schema.construct_tagged("binary", "aGk="), Ok(Scalar::Str));
        assert!(schema.construct_tagged("int", "x").is_err());
    }

    /// Keys stringify as `json.dumps` writes Python's non-string keys.
    #[test]
    fn keys_stringify_like_json_dumps() {
        let key = |text: &str| {
            let schema = Schema::PyYaml11;
            key_text(
                &schema
                    .construct(schema.resolve(text), text)
                    .expect("constructs"),
                text,
            )
        };
        assert_eq!(key("010"), "8");
        assert_eq!(key("yes"), "true");
        assert_eq!(key("~"), "null");
        assert_eq!(key("2.5"), "2.5");
        assert_eq!(key("1."), "1.0");
        assert_eq!(key("name"), "name");
    }
}
