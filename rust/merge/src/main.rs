// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! `unfurl-yaml` — covert YAML/JSON in markdown and YAML with merge directives into plain YAML/JSON.
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use unfurl_merge::{LoadOptions, MergeError, Node, YamlVersion};

const USAGE: &str = "\
usage: unfurl-yaml [--extract | --expand | --parse] [--json]
                   [--yaml-version 1.1|1.2] <path>

Extract or expands the given file to stdout.

  --extract   take the yaml out of a literate markdown document's
              fenced code blocks
  --expand    resolve merge directives in a yaml document
  --parse     load a yaml document without resolving merge directives
  --json      print the loaded document as JSON instead of YAML
  --yaml-version
              1.1 (default) reads YAML as Unfurl's readonly (PyYAML)
              loader does; 1.2 as its writable (ruamel) loader does,
              failing with exit status 3 on a document that loader would
              read differently (with --json, a JSON object
              with keys `unsupported` (why) and `detail`, on stdout)
  --expand-aliases
              with --yaml-version 1.2: copy each alias's value in place and
              apply `<<` merge keys in ruamel's key order, instead of declining
              the document. Use it only for documents that won't be written
              back: saving one needs ruamel's own anchors and merge keys.

Both `--extract --expand` reads a literate
markdown document and resolves the includes in the yaml it holds.

Neither: files .md and .markdown extensions are extracted, anything else is expanded.
";

/// The exit status for a document the YAML 1.2 mode declines.
const EXIT_UNSUPPORTED: u8 = 3;

fn main() -> ExitCode {
    let result = parse_args(std::env::args().skip(1))
        .map_err(Failure::from)
        .and_then(run);
    match result {
        Ok(out) => {
            print!("{out}");
            ExitCode::SUCCESS
        }
        Err(failure) => {
            eprintln!("unfurl-yaml: {}", failure.message);
            if let Some(json) = failure.json {
                println!("{json}");
            }
            ExitCode::from(failure.status)
        }
    }
}

/// Why a run failed: the message for stderr, and for a declined document a
/// JSON object for stdout and its own exit status.
#[derive(Debug)]
struct Failure {
    message: String,
    json: Option<String>,
    status: u8,
}

impl From<String> for Failure {
    fn from(message: String) -> Self {
        Failure {
            message,
            json: None,
            status: 1,
        }
    }
}

/// What the command line asked for.
#[derive(Debug, PartialEq, Eq)]
enum Command {
    /// Print usage and stop, successfully — `--help` is not a failure.
    Help,
    Run {
        stages: Stages,
        path: PathBuf,
        json: bool,
        load: LoadOptions,
    },
}

/// Which stages to run, in the only order they compose in: taking the
/// yaml out of prose comes before resolving what it includes.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
struct Stages {
    extract: bool,
    expand: bool,
    /// Load the document but leave its merge directives alone.
    parse: bool,
}

impl Stages {
    /// The single stage a path implies when no flag says otherwise.
    ///
    /// Markdown is the only shape that has to be recognised: everything
    /// else is YAML as far as `expand` cares, and guessing wrong there
    /// costs an error rather than a wrong answer.
    fn of(path: &Path) -> Self {
        let ext = path
            .extension()
            .map(|e| e.to_string_lossy().to_ascii_lowercase());
        match ext.as_deref() {
            Some("md" | "markdown") => Stages {
                extract: true,
                ..Stages::default()
            },
            _ => Stages {
                expand: true,
                ..Stages::default()
            },
        }
    }
}

fn parse_args(mut args: impl Iterator<Item = String>) -> Result<Command, String> {
    let mut asked = Stages::default();
    let mut path: Option<PathBuf> = None;
    let mut json = false;
    let mut load = LoadOptions::default();
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "-h" | "--help" => return Ok(Command::Help),
            "--extract" => asked.extract = true,
            "--expand" => asked.expand = true,
            "--parse" => asked.parse = true,
            "--json" => json = true,
            "--yaml-version" => load.version = yaml_version(args.next())?,
            "--expand-aliases" => load.expand_aliases = true,
            other if other.starts_with('-') => {
                return Err(format!("unknown option `{other}`\n\n{USAGE}"))
            }
            other => {
                if path.replace(PathBuf::from(other)).is_some() {
                    return Err(format!("expected one path\n\n{USAGE}"));
                }
            }
        }
    }
    let path = path.ok_or_else(|| format!("no path given\n\n{USAGE}"))?;
    let stages = if asked == Stages::default() {
        Stages::of(&path)
    } else {
        asked
    };
    if stages.expand && stages.parse {
        return Err(format!("--expand and --parse are alternatives\n\n{USAGE}"));
    }
    if json && !(stages.expand || stages.parse) {
        return Err(format!("--json needs the expand or parse stage\n\n{USAGE}"));
    }
    Ok(Command::Run {
        stages,
        path,
        json,
        load,
    })
}

fn yaml_version(value: Option<String>) -> Result<YamlVersion, String> {
    match value.as_deref() {
        Some("1.1") => Ok(YamlVersion::V1_1),
        Some("1.2") => Ok(YamlVersion::V1_2),
        other => Err(format!(
            "--yaml-version takes 1.1 or 1.2, not {other:?}\n\n{USAGE}"
        )),
    }
}

fn run(command: Command) -> Result<String, Failure> {
    let (stages, path, json, load) = match command {
        Command::Help => return Ok(USAGE.to_string()),
        Command::Run {
            stages,
            path,
            json,
            load,
        } => (stages, path, json, load),
    };
    let named = |e: MergeError| failure(e, &path, json);
    let text = if stages.extract {
        // A path typed by hand is sometimes not the one meant. One line
        // settles whether this is a literate document, so an accident
        // costs a line read rather than however large the file is.
        if unfurl_merge::find_literate_directive(&path)
            .map_err(|e| format!("{}: {e}", path.display()))?
            .is_none()
        {
            return Err(format!(
                "{}: not a literate markdown document; it needs front matter \
                 naming a format under `literate-yaml`",
                path.display()
            )
            .into());
        }
        unfurl_merge::extract_file(&path).map_err(named)?
    } else {
        std::fs::read_to_string(&path).map_err(|e| format!("{}: {e}", path.display()))?
    };
    if !(stages.expand || stages.parse) {
        return Ok(text);
    }
    // Loaded as though it were `path`, so includes resolve relative
    // to the document they came out of rather than the process's cwd.
    let doc = unfurl_merge::load_text_with(&text, &path, &load).map_err(named)?;
    let doc = if stages.expand {
        unfurl_merge::expand_with(&doc, &unfurl_merge::FileResolver)
            .map_err(named)?
            .1
    } else {
        doc
    };
    print_node(&doc, &path, json).map_err(named)
}

/// A failure for `e`; a declined document gets its own status, and with
/// `--json` a JSON object naming why.
fn failure(e: MergeError, path: &Path, json: bool) -> Failure {
    match e {
        // Every other variant names the file it is about; the io one
        // cannot, and "which file?" is the first thing you want.
        MergeError::Io(io) => format!("{}: {io}", path.display()).into(),
        MergeError::Unsupported {
            reason, ref detail, ..
        } => Failure {
            json: json.then(|| {
                serde_json::json!({"unsupported": reason.code(), "detail": detail}).to_string()
            }),
            message: e.to_string(),
            status: EXIT_UNSUPPORTED,
        },
        other => other.to_string().into(),
    }
}

fn print_node(node: &Node, path: &Path, json: bool) -> unfurl_merge::Result<String> {
    let value = node.to_json_value();
    if !json {
        return unfurl_merge::template::to_yaml(&value, &path.display().to_string());
    }
    let mut out = serde_json::to_string_pretty(&value).expect("a JSON value always serializes");
    out.push('\n');
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(args: &[&str]) -> Result<Command, String> {
        parse_args(args.iter().map(|s| (*s).to_string()))
    }

    fn stages(args: &[&str]) -> Stages {
        match parse(args).expect("parses") {
            Command::Run { stages, .. } => stages,
            other => panic!("{other:?}"),
        }
    }

    const EXTRACT: Stages = Stages {
        extract: true,
        expand: false,
        parse: false,
    };
    const EXPAND: Stages = Stages {
        extract: false,
        expand: true,
        parse: false,
    };
    const BOTH: Stages = Stages {
        extract: true,
        expand: true,
        parse: false,
    };

    #[test]
    fn the_extension_chooses_one_stage_when_no_flag_does() {
        for (path, want) in [
            ("doc.md", EXTRACT),
            ("doc.MARKDOWN", EXTRACT),
            ("doc.yaml", EXPAND),
            ("doc.json", EXPAND),
            // No extension at all is still a document; only markdown
            // needs recognising.
            ("doc", EXPAND),
        ] {
            assert_eq!(stages(&[path]), want, "{path}");
        }
    }

    #[test]
    fn a_flag_overrides_the_extension() {
        assert_eq!(stages(&["--expand", "doc.md"]), EXPAND);
        assert_eq!(stages(&["--extract", "doc.yaml"]), EXTRACT);
    }

    /// The two compose rather than contradict: take the yaml out of the
    /// prose, then resolve what it includes. Order of the flags does not
    /// matter, because there is only one order the stages run in.
    #[test]
    fn both_flags_ask_for_both_stages() {
        assert_eq!(stages(&["--extract", "--expand", "doc.md"]), BOTH);
        assert_eq!(stages(&["--expand", "--extract", "doc.md"]), BOTH);
        // ...and on a file the extension would have expanded.
        assert_eq!(stages(&["--extract", "--expand", "doc.yaml"]), BOTH);
    }

    #[test]
    fn repeating_a_flag_is_the_same_as_giving_it_once() {
        assert_eq!(stages(&["--extract", "--extract", "doc.yaml"]), EXTRACT);
    }

    fn fixture(rel: &str) -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("tests/fixtures")
            .join(rel)
    }

    fn run_on(args: &[&str], rel: &str) -> Result<String, String> {
        let mut argv: Vec<String> = args.iter().map(|s| (*s).to_string()).collect();
        argv.push(fixture(rel).display().to_string());
        run(parse_args(argv.into_iter()).expect("parses")).map_err(|f| f.message)
    }

    #[test]
    fn extract_prints_the_embedded_yaml() {
        let out = run_on(&[], "literate/document.md").expect("extract");
        assert!(out.contains("org:"), "{out}");
        assert!(!out.contains("An organization"), "prose is not data: {out}");
    }

    #[test]
    fn expand_resolves_includes() {
        let out = run_on(&[], "expand_file_include/parent.yaml").expect("expand");
        assert!(out.contains("DATABASE_URL"), "{out}");
        assert!(!out.contains("+include"), "{out}");
    }

    /// The stages compose in order, so the include inside the markdown
    /// document's yaml is resolved too.
    #[test]
    fn extract_then_expand_runs_both() {
        let out = run_on(&["--extract", "--expand"], "literate/with_include.md").expect("both");
        assert!(out.contains("DATABASE_URL"), "{out}");
        assert!(!out.contains("+include"), "{out}");
        // ...and extract alone leaves the directive standing.
        let out = run_on(&["--extract"], "literate/with_include.md").expect("extract");
        assert!(out.contains("+include"), "{out}");
    }

    /// Settled from the front matter, without reading the file.
    #[test]
    fn extracting_a_file_that_is_not_literate_says_so() {
        let err = run_on(&["--extract"], "expand_file_include/parent.yaml").expect_err("not ours");
        assert!(err.contains("literate-yaml"), "{err}");
        assert!(err.contains("parent.yaml"), "the path is named: {err}");
    }

    /// The io variant carries no path of its own, so the command has to
    /// add it.
    #[test]
    fn a_missing_file_is_named_in_the_error() {
        for args in [vec!["--extract"], vec!["--expand"]] {
            let err = run_on(&args, "literate/nope.md").expect_err("missing");
            assert!(err.contains("nope.md"), "{err}");
        }
    }

    #[test]
    fn json_prints_the_expanded_document_as_json() {
        let out = run_on(&["--json"], "expand_file_include/parent.yaml").expect("expand");
        let value: serde_json::Value = serde_json::from_str(&out).expect("json");
        assert!(out.contains("DATABASE_URL"), "{out}");
        assert!(value.is_object(), "{out}");
        assert!(parse(&["--extract", "--json", "doc.md"])
            .unwrap_err()
            .contains("--json"));
    }

    /// `--parse` loads without expanding, so a directive stays.
    #[test]
    fn parse_loads_without_expanding() {
        let out = run_on(&["--parse", "--json"], "expand_file_include/parent.yaml").expect("parse");
        assert!(out.contains("+include"), "{out}");
        assert!(parse(&["--parse", "--expand", "doc.yaml"])
            .unwrap_err()
            .contains("alternatives"));
    }

    #[test]
    fn yaml_version_selects_the_loader() {
        let one_two = run_on(
            &["--parse", "--json", "--yaml-version", "1.2"],
            "yaml12/scalars.yaml",
        )
        .expect("1.2");
        let one_one = run_on(&["--parse", "--json"], "yaml12/scalars.yaml").expect("1.1");
        let first = |out: &str| {
            serde_json::from_str::<serde_json::Value>(out).expect("json")["bools"][0].clone()
        };
        assert_eq!(first(&one_two), serde_json::json!("yes"));
        assert_eq!(first(&one_one), serde_json::json!(true));
        assert!(parse(&["--yaml-version", "2", "a.yaml"])
            .unwrap_err()
            .contains("1.1 or 1.2"));
        assert!(parse(&["--yaml-version"])
            .unwrap_err()
            .contains("1.1 or 1.2"));
    }

    /// A document the 1.2 mode declines exits 3 and, with `--json`, says
    /// why as JSON on stdout.
    #[test]
    fn a_declined_document_has_its_own_status_and_json() {
        let argv = ["--parse", "--json", "--yaml-version", "1.2"]
            .iter()
            .map(|s| (*s).to_string())
            .chain([fixture("yaml12/declined_anchor.yaml").display().to_string()]);
        let failure = run(parse_args(argv).expect("parses")).expect_err("declined");
        assert_eq!(failure.status, 3, "the documented status");
        let json: serde_json::Value =
            serde_json::from_str(failure.json.as_deref().expect("json")).expect("valid");
        assert_eq!(json["unsupported"], "anchor");
        assert!(
            failure.message.starts_with("unsupported: anchor"),
            "{}",
            failure.message
        );
    }

    #[test]
    fn help_is_not_a_failure_and_needs_no_path() {
        assert_eq!(parse(&["--help"]), Ok(Command::Help));
        assert_eq!(parse(&["-h"]), Ok(Command::Help));
        assert!(run(Command::Help).expect("help").contains("usage:"));
    }

    #[test]
    fn a_missing_or_repeated_path_says_so() {
        assert!(parse(&[]).unwrap_err().contains("no path"));
        assert!(parse(&["--expand"]).unwrap_err().contains("no path"));
        assert!(parse(&["a.yaml", "b.yaml"])
            .unwrap_err()
            .contains("one path"));
        assert!(parse(&["--nope", "a.yaml"])
            .unwrap_err()
            .contains("unknown option"));
    }
}
