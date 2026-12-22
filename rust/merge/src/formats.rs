// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! The formatting ruamel.yaml's round-trip loader keeps on a scalar
//! (`RoundTripConstructor` with `preserve_quotes`): quote and block styles,
//! and the width, underscores and exponent of numbers, so a caller can build
//! the same `ScalarString`, `ScalarInt` and `ScalarFloat` objects.

/// How ruamel would build a scalar it doesn't load as a plain `str`, `int`
/// or `float`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Format {
    /// `DoubleQuotedScalarString`
    DoubleQuoted,
    /// `SingleQuotedScalarString`
    SingleQuoted,
    /// `LiteralScalarString`
    Literal,
    /// `FoldedScalarString`, with `fold_pos` set when it isn't empty: the
    /// positions in the value where a line break was folded or kept.
    Folded { fold_pos: Vec<usize> },
    /// `ScalarInt`, or its `BinaryInt`, `OctalInt`, `HexInt` or `HexCapsInt`.
    Int {
        base: IntBase,
        width: Option<usize>,
        /// `[digits after the last underscore, leading underscore, trailing underscore]`
        underscore: Option<(usize, bool, bool)>,
    },
    /// `ScalarFloat`
    Float {
        width: usize,
        /// Where the mantissa's `.` is, -1 if it has none.
        prec: isize,
        m_sign: Option<char>,
        m_lead0: usize,
        exponent: Option<Exponent>,
    },
    /// A mapping with quoted keys: each one, in order, and its
    /// [`Format::DoubleQuoted`] or [`Format::SingleQuoted`].
    Keys(Vec<(String, Format)>),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum IntBase {
    Decimal,
    Binary,
    Octal,
    Hex,
    HexCaps,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Exponent {
    /// `e` or `E`
    pub exp: char,
    pub e_width: usize,
    pub e_sign: bool,
}

/// What ruamel's `construct_yaml_int` builds for `text`, or None for a plain
/// int. `yaml_12` is false for a document under `%YAML 1.1`.
pub(crate) fn int_format(text: &str, yaml_12: bool) -> Option<Format> {
    let trimmed = text.trim_end_matches('_');
    let mut underscore = trimmed
        .rfind('_')
        .map(|i| (trimmed.len() - i - 1, false, false));
    let digits: String = text.chars().filter(|c| *c != '_').collect();
    let value = digits.strip_prefix(['-', '+']).unwrap_or(&digits);
    if value == "0" {
        return None;
    }
    let base = match value.get(..2) {
        Some("0b") => Some(IntBase::Binary),
        Some("0x") => Some(hex_base(&value[2..])),
        Some("0o") => Some(IntBase::Octal),
        _ => None,
    };
    if let Some(base) = base {
        let width = (yaml_12 && value[2..].starts_with('0')).then(|| value.len() - 2);
        if let Some(u) = underscore.as_mut() {
            // ruamel indexes the text with its sign here
            u.1 = text.as_bytes().get(2) == Some(&b'_');
            u.2 = text.len() > 3 && text.ends_with('_');
        }
        return Some(Format::Int {
            base,
            width,
            underscore,
        });
    }
    if !yaml_12 && (value.starts_with('0') || value.contains(':')) {
        return None;
    }
    if let Some(u) = underscore.as_mut() {
        u.2 = text.len() > 1 && text.ends_with('_');
    }
    if yaml_12 && value.starts_with('0') {
        return Some(Format::Int {
            base: IntBase::Decimal,
            width: Some(value.len()),
            underscore,
        });
    }
    underscore.map(|u| Format::Int {
        base: IntBase::Decimal,
        width: None,
        underscore: Some(u),
    })
}

/// HexCapsInt when the first letter digit is upper case.
fn hex_base(digits: &str) -> IntBase {
    match digits.chars().find(|c| c.is_ascii_alphabetic()) {
        Some(c) if c.is_ascii_uppercase() => IntBase::HexCaps,
        _ => IntBase::Hex,
    }
}

/// What ruamel's `construct_yaml_float` builds for `text`, or None for a
/// plain float (base 60 under YAML 1.1).
pub(crate) fn float_format(text: &str, yaml_12: bool) -> Option<Format> {
    let lower: String = text
        .chars()
        .filter(|c| *c != '_')
        .collect::<String>()
        .to_lowercase();
    let m_sign = lower.chars().next().filter(|c| *c == '-' || *c == '+');
    if !yaml_12 && lower.contains(':') {
        return None;
    }
    if lower.contains('e') {
        let (mantissa, exponent, exp) = match text.split_once('e') {
            Some((m, e)) => (m, e, 'e'),
            None => {
                let (m, e) = text.split_once('E')?;
                (m, e, 'E')
            }
        };
        return Some(Format::Float {
            width: mantissa.chars().count() - usize::from(m_sign.is_some()),
            prec: mantissa.find('.').map_or(-1, |i| i as isize),
            m_sign,
            m_lead0: leading_zeros(mantissa),
            exponent: Some(Exponent {
                exp,
                e_width: exponent.chars().count(),
                e_sign: exponent.starts_with(['+', '-']),
            }),
        });
    }
    Some(Format::Float {
        width: text.chars().count(),
        prec: text.find('.')? as isize,
        m_sign,
        m_lead0: leading_zeros(text),
        exponent: None,
    })
}

/// The zeros in the run of `0` and `.` that starts `text`.
fn leading_zeros(text: &str) -> usize {
    text.chars()
        .take_while(|c| *c == '0' || *c == '.')
        .filter(|c| *c == '0')
        .count()
}

/// ruamel's `fold_pos` for a folded block scalar whose content, from its
/// first character, is `raw`, indented by `indent` columns, and whose value is
/// `value`: for each content line but the last, the position in `value`
/// where it ends.
pub(crate) fn fold_positions(raw: &str, indent: usize, value: &str) -> Vec<usize> {
    let mut lines = raw.split('\n');
    let first = lines.next().unwrap_or("");
    let content: Vec<&str> = std::iter::once(first)
        .chain(
            lines
                .filter(|line| line.len() > indent)
                .map(|line| &line[indent..]),
        )
        .collect();
    let chars: Vec<char> = value.chars().collect();
    let mut at = chars.iter().take_while(|c| **c == '\n').count();
    let mut positions = Vec::new();
    for line in &content[..content.len() - 1] {
        at += line.chars().count();
        positions.push(at);
        if chars.get(at) == Some(&' ') {
            at += 1;
        } else {
            at += chars[at.min(chars.len())..]
                .iter()
                .take_while(|c| **c == '\n')
                .count();
        }
    }
    positions
}

/// What a block scalar's header (the line with its `|` or `>`) has that
/// ruamel keeps and this loader doesn't: a comment, or an indentation
/// indicator, which `fold_positions` doesn't read.
pub(crate) fn header_problem(header: &str) -> Option<&'static str> {
    let at = header.rfind(['|', '>'])?;
    let after = &header[at + 1..];
    let indicators = after.trim_start_matches(['+', '-']);
    if indicators.starts_with(|c: char| c.is_ascii_digit()) {
        return Some("an indentation indicator");
    }
    if after.contains('#') {
        return Some("a comment after the indicator");
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    fn int(text: &str) -> Option<Format> {
        int_format(text, true)
    }

    /// Each expectation is what Unfurl's ruamel loader builds for `v: <text>`.
    #[test]
    fn ints_get_ruamels_types_and_attributes() {
        assert_eq!(int("10"), None);
        assert_eq!(int("0"), None);
        assert_eq!(int("0_"), None);
        assert_eq!(
            int("007"),
            Some(Format::Int {
                base: IntBase::Decimal,
                width: Some(3),
                underscore: None
            })
        );
        assert_eq!(
            int("1_000"),
            Some(Format::Int {
                base: IntBase::Decimal,
                width: None,
                underscore: Some((3, false, false))
            })
        );
        assert_eq!(
            int("0x1f_"),
            Some(Format::Int {
                base: IntBase::Hex,
                width: None,
                underscore: None
            })
        );
        assert_eq!(
            int("0x1F"),
            Some(Format::Int {
                base: IntBase::HexCaps,
                width: None,
                underscore: None
            })
        );
        assert_eq!(
            int("0o17"),
            Some(Format::Int {
                base: IntBase::Octal,
                width: None,
                underscore: None
            })
        );
        assert_eq!(
            int("0b0101"),
            Some(Format::Int {
                base: IntBase::Binary,
                width: Some(4),
                underscore: None
            })
        );
        // YAML 1.1: a leading zero is a plain octal int
        assert_eq!(int_format("007", false), None);
    }

    #[test]
    fn floats_get_ruamels_attributes() {
        assert_eq!(
            float_format("-1.50e+3", true),
            Some(Format::Float {
                width: 4,
                prec: 2,
                m_sign: Some('-'),
                m_lead0: 0,
                exponent: Some(Exponent {
                    exp: 'e',
                    e_width: 2,
                    e_sign: true
                }),
            })
        );
        assert_eq!(
            float_format("01.5", true),
            Some(Format::Float {
                width: 4,
                prec: 2,
                m_sign: None,
                m_lead0: 1,
                exponent: None
            })
        );
        assert_eq!(
            float_format("1E3", true),
            Some(Format::Float {
                width: 1,
                prec: -1,
                m_sign: None,
                m_lead0: 0,
                exponent: Some(Exponent {
                    exp: 'E',
                    e_width: 1,
                    e_sign: false
                }),
            })
        );
        assert_eq!(float_format("1:30.5", false), None);
    }

    /// ruamel gives 'a b\nc\n d\ne\n' fold_pos [1, 3, 5, 8]. `raw` starts
    /// at the first content character, as saphyr's span does.
    #[test]
    fn folds_are_where_ruamel_puts_them() {
        let raw = "a\n  b\n\n  c\n   d\n  e\n";
        assert_eq!(fold_positions(raw, 2, "a b\nc\n d\ne\n"), vec![1, 3, 5, 8]);
        assert_eq!(
            fold_positions("one line\n", 2, "one line\n"),
            Vec::<usize>::new()
        );
        assert_eq!(header_problem("x: >2"), Some("an indentation indicator"));
        assert_eq!(
            header_problem("x: |-  # why"),
            Some("a comment after the indicator")
        );
        assert_eq!(header_problem("x: >-"), None);
    }
}
