"""Compare Unfurl's writable (ruamel) YAML load with ``unfurl-yaml --yaml-version 1.2``.

For each file: load it with ``make_yaml()`` from unfurl/yamlloader.py, with the
vault tags returning a marker that carries the ciphertext (nothing is
decrypted), and with ``unfurl-yaml --parse --json --yaml-version 1.2`` (no
expansion). Rust's declines are counted by reason. For the rest, Rust's JSON
is rebuilt into Python values (timestamps through ruamel's own constructor)
and checked three ways:

- every value equals ruamel's, recursively, with the same key order;
- each value has the kind ruamel's has (bool, int, float, str, date, None,
  list, mapping, vault), so ruamel's subclasses compare equal to plain values;
- ``unfurl.merge.patch_dict(second_ruamel_parse, rust_tree)`` changes
  nothing: no value is replaced, so a save would rewrite nothing.

With ``--binding``, Rust's tree comes from ``unfurl._rust.load_yaml`` (the
Python binding Unfurl loads with) instead of the binary, and each value must
have exactly ruamel's type (``DoubleQuotedScalarString``, ``ScalarFloat``,
...) and its formatting attributes, not just its kind.

Prints counts, timings and the key paths of mismatches, never values, so it
can run on files holding secrets.

Usage (from the repository root)::

    .tox/py314/bin/python rust/merge/dev/compare_ruamel.py [--bin PATH | --binding] PATH ...

Build the binary first: ``cargo build -p unfurl-merge --bin unfurl-yaml``.
"""

import argparse
import datetime
import io
import json
import os
import subprocess
import sys
import time
import warnings
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
DEFAULT_BIN = os.path.join(REPO, "rust", "target", "debug", "unfurl-yaml")
VAULT_TAGS = ("!vault", "!vault-json", "!vault-binary")
TIMESTAMP_TAG = "!!timestamp"
UNSUPPORTED_STATUS = 3
# What ruamel keeps on its ScalarString, ScalarInt and ScalarFloat values
FORMAT_ATTRIBUTES = (
    "_width",
    "_underscore",
    "_prec",
    "_m_sign",
    "_m_lead0",
    "_exp",
    "_e_width",
    "_e_sign",
    "fold_pos",
    "comment",
)


def format_attributes(value: object) -> dict[str, object]:
    return {a: getattr(value, a) for a in FORMAT_ATTRIBUTES if hasattr(value, a)}


@dataclass(frozen=True)
class Vault:
    """A vault value as text: its tag and ciphertext, never decrypted."""

    tag: str
    text: str


@dataclass
class Result:
    path: str
    ruamel_error: str = ""
    declined: str = ""
    mismatches: list[tuple[str, str]] = field(default_factory=list)
    patched: list[str] = field(default_factory=list)
    ruamel_seconds: float = 0.0


def make_loader():
    """Unfurl's ruamel loader, with the vault tags kept as `Vault` markers."""
    from unfurl.yamlloader import make_yaml

    yaml = make_yaml()
    for tag in VAULT_TAGS:
        yaml.constructor.add_constructor(
            tag, lambda constructor, node, tag=tag: Vault(tag, node.value)
        )
    return yaml


def timestamp(yaml, text: str) -> object:
    """What ruamel builds for a plain timestamp scalar `text`."""
    from ruamel.yaml.nodes import ScalarNode

    node = ScalarNode("tag:yaml.org,2002:timestamp", text)
    return yaml.constructor.construct_yaml_timestamp(node)


def rebuild(yaml, value: object) -> object:
    """Python values from Rust's JSON: `{tag: text}` objects become vault
    markers and ruamel timestamps."""
    if isinstance(value, dict):
        if len(value) == 1:
            ((key, text),) = value.items()
            if key == TIMESTAMP_TAG:
                return timestamp(yaml, text)
            if key in VAULT_TAGS:
                return Vault(key, text)
        return {k: rebuild(yaml, v) for k, v in value.items()}
    if isinstance(value, list):
        return [rebuild(yaml, v) for v in value]
    return value


def kind(value: object) -> str:
    """A value's kind, ignoring ruamel's subclasses (ScalarInt is an int)."""
    for name, types in (
        ("bool", bool),
        ("int", int),
        ("float", float),
        ("str", str),
        ("datetime", datetime.datetime),
        ("date", datetime.date),
        ("vault", Vault),
        ("mapping", Mapping),
    ):
        if isinstance(value, types):
            return name
    if value is None:
        return "null"
    if isinstance(value, Sequence):
        return "list"
    return type(value).__name__


def compare(
    ours: object,
    theirs: object,
    path: str,
    out: list[tuple[str, str]],
    exact: bool = False,
) -> None:
    """Record where `theirs` (Rust) differs from `ours` (ruamel); with
    `exact`, also where its type or formatting attributes do."""
    ours_kind, theirs_kind = kind(ours), kind(theirs)
    if ours_kind != theirs_kind:
        out.append((path, f"{ours_kind} vs {theirs_kind}"))
    elif exact and type(ours) is not type(theirs):
        out.append((path, f"{type(ours).__name__} vs {type(theirs).__name__}"))
    elif exact and format_attributes(ours) != format_attributes(theirs):
        out.append((path, f"{type(ours).__name__} attributes"))
    elif ours_kind == "mapping":
        if list(ours) != list(theirs):
            out.append((path, "keys or key order"))
        for key in ours:
            if key in theirs:
                compare(ours[key], theirs[key], f"{path}/{key}", out, exact)
        if exact:
            for key, other in zip(ours, theirs):
                if type(key) is not type(other):
                    out.append((f"{path}/{key}", "key type"))
    elif ours_kind == "list":
        if len(ours) != len(theirs):
            out.append((path, "list length"))
        for i, (a, b) in enumerate(zip(ours, theirs)):
            compare(a, b, f"{path}/{i}", out, exact)
    elif ours != theirs:
        out.append((path, f"{ours_kind} value"))


def replaced(before: object, after: object, path: str, out: list[str]) -> None:
    """Record where `after` no longer holds `before`'s objects' types and values."""
    if type(before) is not type(after) or (
        not isinstance(before, (Mapping, list)) and before != after
    ):
        out.append(path or "<root>")
    elif isinstance(before, Mapping):
        if list(before) != list(after):
            out.append(f"{path}: keys")
        for key in before:
            if key in after:
                replaced(before[key], after[key], f"{path}/{key}", out)
    elif isinstance(before, list):
        if len(before) != len(after):
            out.append(f"{path}: length")
        for i, (a, b) in enumerate(zip(before, after)):
            replaced(a, b, f"{path}/{i}", out)


def run_rust(binary: str, path: str) -> tuple[object, str]:
    """Rust's parse of `path`, or "" and the decline reason."""
    proc = subprocess.run(
        [binary, "--parse", "--json", "--yaml-version", "1.2", path],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == UNSUPPORTED_STATUS:
        return None, json.loads(proc.stdout)["unsupported"]
    if proc.returncode:
        return None, "rust error"
    return json.loads(proc.stdout), ""


def run_binding(yaml, text: str, path: str) -> tuple[object, str]:
    """The binding's load of `text`, or None and the decline reason."""
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    from unfurl import _rust

    tags: dict[str, object] = {
        tag: (lambda value, tag=tag: Vault(tag, value)) for tag in VAULT_TAGS
    }
    tags[TIMESTAMP_TAG] = lambda value: timestamp(yaml, value)
    try:
        return _rust.load_yaml(text, path, CommentedMap, CommentedSeq, tags), ""
    except _rust.YamlUnsupported as exc:
        return None, exc.args[0]


def compare_file(yaml, binary: str, path: str) -> Result:
    from ruamel.yaml.error import YAMLError

    from unfurl.merge import patch_dict

    result = Result(path)
    with open(path, encoding="utf-8") as f:
        text = f.read()
    start = time.perf_counter()
    try:
        ours = yaml.load(io.StringIO(text))
    except (YAMLError, ValueError, LookupError, TypeError) as exc:
        result.ruamel_error = type(exc).__name__
        return result
    result.ruamel_seconds = time.perf_counter() - start
    if binary:
        rust, result.declined = run_rust(binary, path)
    else:
        rust, result.declined = run_binding(yaml, text, path)
    if result.declined:
        return result
    theirs = rebuild(yaml, rust) if binary else rust
    compare(ours, theirs, "", result.mismatches, exact=not binary)
    if isinstance(ours, Mapping) and isinstance(theirs, Mapping):
        # A second parse, not a deep copy: deepcopy changes some of ruamel's
        # types (TimeStamp), which would read as replacements.
        patched = yaml.load(io.StringIO(text))
        patch_dict(patched, theirs)
        replaced(ours, patched, "", result.patched)
    return result


def yaml_files(roots: list[str]) -> Iterator[str]:
    for root in roots:
        if os.path.isfile(root):
            yield root
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for name in sorted(filenames):
                if name.endswith((".yaml", ".yml")):
                    yield os.path.join(dirpath, name)


def report(results: list[Result]) -> None:
    ruamel_failed = [r for r in results if r.ruamel_error]
    declined = Counter(r.declined for r in results if r.declined)
    compared = [r for r in results if not r.ruamel_error and not r.declined]
    mismatched = [r for r in compared if r.mismatches]
    patched = [r for r in compared if r.patched]
    print(
        f"files: {len(results)}  ruamel fails: {len(ruamel_failed)}  "
        f"declined: {sum(declined.values())}  compared: {len(compared)}  "
        f"equal: {len(compared) - len(mismatched)}  "
        f"patch_dict changed something: {len(patched)}"
    )
    for reason, count in declined.most_common():
        example = next(r.path for r in results if r.declined == reason)
        print(f"  declined ({reason}): {count}, e.g. {os.path.relpath(example, REPO)}")
    for error, count in Counter(r.ruamel_error for r in ruamel_failed).most_common():
        print(f"  ruamel fails ({error}): {count}")
    causes: dict[str, list[str]] = defaultdict(list)
    for r in mismatched:
        for path, cause in r.mismatches:
            causes[cause].append(f"{os.path.relpath(r.path, REPO)}:{path}")
    for cause, where in sorted(causes.items(), key=lambda kv: -len(kv[1])):
        print(f"  mismatch ({cause}): {len(where)}, e.g. {where[0]}")
    for r in patched:
        print(
            f"  patch_dict replaced {len(r.patched)} in {os.path.relpath(r.path, REPO)}, "
            f"e.g. {r.patched[0]}"
        )
    seconds = sum(r.ruamel_seconds for r in results)
    print(f"ruamel load time (files ruamel loads): {seconds * 1000:.1f} ms")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("paths", nargs="+")
    parser.add_argument("--bin", default=DEFAULT_BIN, help="the unfurl-yaml binary")
    parser.add_argument(
        "--binding",
        action="store_true",
        help="load with unfurl._rust.load_yaml and compare exact types",
    )
    args = parser.parse_args()
    if args.binding:
        args.bin = ""
    elif not os.path.exists(args.bin):
        print(
            f"{args.bin} not found; build it with cargo build -p unfurl-merge --bin unfurl-yaml",
            file=sys.stderr,
        )
        return 2
    import logging

    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")
    yaml = make_loader()
    report([compare_file(yaml, args.bin, p) for p in yaml_files(args.paths)])
    return 0


if __name__ == "__main__":
    sys.exit(main())
