// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! YAML 1.1 scalar resolution, as PyYAML's `Resolver` and
//! `SafeConstructor` do it (the readonly AnsibleLoader path).
//!
//! The regexes are PyYAML's `resolver.py` implicit resolvers, tried in
//! the order PyYAML registers them. Timestamps are not resolved: they
//! stay strings holding their source text.

use crate::MergeError;
use regex::Regex;
use std::sync::LazyLock;

/// The type PyYAML's implicit resolvers give a plain scalar.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Implicit {
    Bool,
    Float,
    Int,
    Null,
    Str,
}

static RESOLVERS: LazyLock<[(Implicit, Regex); 4]> = LazyLock::new(|| {
    let re = |pattern: &str| Regex::new(pattern).expect("valid resolver regex");
    [
        (
            Implicit::Bool,
            re("^(?:yes|Yes|YES|no|No|NO|true|True|TRUE|false|False|FALSE|on|On|ON|off|Off|OFF)$"),
        ),
        (
            Implicit::Float,
            re(concat!(
                r"^(?:[-+]?(?:[0-9][0-9_]*)\.[0-9_]*(?:[eE][-+][0-9]+)?",
                r"|\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?",
                r"|[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+\.[0-9_]*",
                r"|[-+]?\.(?:inf|Inf|INF)",
                r"|\.(?:nan|NaN|NAN))$",
            )),
        ),
        (
            Implicit::Int,
            re(concat!(
                r"^(?:[-+]?0b[0-1_]+",
                r"|[-+]?0[0-7_]+",
                r"|[-+]?(?:0|[1-9][0-9_]*)",
                r"|[-+]?0x[0-9a-fA-F_]+",
                r"|[-+]?[1-9][0-9_]*(?::[0-5]?[0-9])+)$",
            )),
        ),
        (Implicit::Null, re("^(?:~|null|Null|NULL|)$")),
    ]
});

/// The type of a plain, untagged scalar.
pub(crate) fn resolve(text: &str) -> Implicit {
    RESOLVERS
        .iter()
        .find(|(_, re)| re.is_match(text))
        .map_or(Implicit::Str, |(kind, _)| *kind)
}

/// A scalar constructed as PyYAML would, from its text and resolved type.
#[derive(Clone, Debug, PartialEq)]
pub(crate) enum Scalar {
    Null,
    Bool(bool),
    Number(serde_json::Number),
    Str,
}

/// Construct the value of `text` as type `kind` (`construct_yaml_*`).
pub(crate) fn construct(kind: Implicit, text: &str) -> Result<Scalar, String> {
    match kind {
        Implicit::Null => Ok(Scalar::Null),
        Implicit::Bool => construct_bool(text).map(Scalar::Bool),
        Implicit::Int => construct_int(text).map(Scalar::Number),
        Implicit::Float => construct_float(text).map(Scalar::Number),
        Implicit::Str => Ok(Scalar::Str),
    }
}

fn construct_bool(text: &str) -> Result<bool, String> {
    match text.to_lowercase().as_str() {
        "yes" | "true" | "on" => Ok(true),
        "no" | "false" | "off" => Ok(false),
        _ => Err(format!("not a bool: {text:?}")),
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

fn construct_int(text: &str) -> Result<serde_json::Number, String> {
    let (negative, value) = signed(text);
    let bad = || format!("not an int: {text:?}");
    let magnitude: u128 = if let Some(bits) = value.strip_prefix("0b") {
        u128::from_str_radix(bits, 2).map_err(|_| bad())?
    } else if let Some(hex) = value.strip_prefix("0x") {
        u128::from_str_radix(hex, 16).map_err(|_| bad())?
    } else if value.len() > 1 && value.starts_with('0') {
        u128::from_str_radix(&value, 8).map_err(|_| bad())?
    } else if value.contains(':') {
        sexagesimal_int(&value).ok_or_else(bad)?
    } else {
        value.parse().map_err(|_| bad())?
    };
    int_number(negative, magnitude)
        .ok_or_else(|| format!("{text:?} is an int past 64 bits, which this loader can't hold"))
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

fn construct_float(text: &str) -> Result<serde_json::Number, String> {
    let (negative, value) = signed(text);
    let value = value.to_lowercase();
    let bad = || format!("not a float: {text:?}");
    let magnitude: f64 = if value == ".inf" {
        f64::INFINITY
    } else if value == ".nan" {
        f64::NAN
    } else if value.contains(':') {
        // Summed from the last part up, in PyYAML's order, so the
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
    serde_json::Number::from_f64(number)
        .ok_or_else(|| format!("{text:?} is a non-finite float, which this loader can't hold"))
}

/// Construct a scalar whose tag is in the core schema (`!!str`, `!!int`,
/// ...), as `SafeConstructor` does. Other core tags keep the text.
pub(crate) fn construct_tagged(suffix: &str, text: &str) -> Result<Scalar, String> {
    let kind = match suffix {
        "bool" => Implicit::Bool,
        "int" => Implicit::Int,
        "float" => Implicit::Float,
        "null" => Implicit::Null,
        _ => Implicit::Str,
    };
    construct(kind, text)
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
        Scalar::Str => text.to_string(),
    }
}

/// A loader error for `path`.
pub(crate) fn yaml_error(path: &std::path::Path, message: String) -> MergeError {
    MergeError::Yaml {
        path: path.display().to_string(),
        message,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn value(text: &str) -> serde_json::Value {
        match construct(resolve(text), text).expect("constructs") {
            Scalar::Null => json!(null),
            Scalar::Bool(b) => json!(b),
            Scalar::Number(n) => serde_json::Value::Number(n),
            Scalar::Str => json!(text),
        }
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

    /// An int is a JSON int and a float a JSON float, as in Python.
    #[test]
    fn ints_and_floats_keep_their_kind() {
        assert!(value("010").is_i64());
        assert!(value("1.").is_f64());
        assert!(value("1:30").is_u64());
    }

    #[test]
    fn values_a_json_number_cannot_hold_are_errors() {
        for text in [".inf", "-.Inf", ".NaN", "12345678901234567890123"] {
            assert!(construct(resolve(text), text).is_err(), "{text:?}");
        }
        assert_eq!(
            value("12345678901234567890"),
            json!(12_345_678_901_234_567_890u64)
        );
    }

    /// `!!int "12"` and `!!float 1` are what SafeConstructor gives.
    #[test]
    fn core_tags_force_the_type() {
        assert_eq!(construct_tagged("int", "12"), Ok(Scalar::Number(12.into())));
        assert_eq!(
            construct_tagged("float", "1"),
            Ok(Scalar::Number(
                serde_json::Number::from_f64(1.0).expect("finite")
            ))
        );
        assert_eq!(construct_tagged("str", "123"), Ok(Scalar::Str));
        assert_eq!(construct_tagged("bool", "On"), Ok(Scalar::Bool(true)));
        assert_eq!(construct_tagged("null", "x"), Ok(Scalar::Null));
        assert!(construct_tagged("int", "x").is_err());
    }

    /// Keys stringify as `json.dumps` writes Python's non-string keys.
    #[test]
    fn keys_stringify_like_json_dumps() {
        let key = |text: &str| key_text(&construct(resolve(text), text).expect("constructs"), text);
        assert_eq!(key("010"), "8");
        assert_eq!(key("yes"), "true");
        assert_eq!(key("~"), "null");
        assert_eq!(key("2.5"), "2.5");
        assert_eq!(key("1."), "1.0");
        assert_eq!(key("name"), "name");
    }
}
