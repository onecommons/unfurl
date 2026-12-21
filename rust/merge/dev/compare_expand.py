"""Compare Unfurl's Python YAML expansion with the Rust ``unfurl-yaml`` binary.

Python side: ``YamlConfig(readonly=True)``, which loads with AnsibleLoader and
expands with ``expand_doc``. Rust side: ``unfurl-yaml --expand --json``.
Prints the differences per file, then counts grouped by cause.

Usage (from the repository root)::

    .tox/py314/bin/python rust/merge/dev/compare_expand.py [--verbose] [PATH ...]

PATH defaults to ``tests/examples`` and ``tests/fixtures``. Build the binary
first: ``cargo build -p unfurl-merge --bin unfurl-yaml`` in ``rust/``.
"""

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Iterator

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
DEFAULT_BIN = os.path.join(REPO, "rust", "target", "debug", "unfurl-yaml")
DEFAULT_ROOTS = [
    os.path.join(REPO, "tests", "examples"),
    os.path.join(REPO, "tests", "fixtures"),
]

Json = None | bool | int | float | str | list["Json"] | dict[str, "Json"]
PathT = tuple[str, ...]

YAML11_BOOLS = {"yes", "no", "on", "off", "y", "n"}
SEXAGESIMAL = re.compile(r"^[-+]?[0-9][0-9_]*(:[0-5]?[0-9])+(\.[0-9_]*)?$")
OCTAL11 = re.compile(r"^[-+]?0[0-7_]+$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")


@dataclass
class Difference:
    cause: str
    path: PathT
    python: str
    rust: str


@dataclass
class FileResult:
    path: str
    skipped: str | None = None
    differences: list[Difference] = field(default_factory=list)


def classify_scalar(py: object, rs: Json) -> str:
    """The likely cause of a scalar that differs between the two loaders."""
    type_name = type(py).__name__
    if "Vault" in type_name or "Unsafe" in type_name:
        return f"tag dropped ({type_name})"
    if isinstance(py, (datetime.date, datetime.datetime)):
        return "timestamp text reads back as a different value"
    if isinstance(rs, str) and isinstance(py, (bool, int, float)):
        text = rs.strip().lower()
        if isinstance(py, bool) and text in YAML11_BOOLS:
            return "YAML 1.1 bool (yes/no/on/off)"
        if OCTAL11.match(text):
            return "YAML 1.1 octal (010)"
        if SEXAGESIMAL.match(text):
            return "YAML 1.1 sexagesimal (1:30)"
        if "_" in text:
            return "YAML 1.1 underscore in number (1_000)"
        return "YAML 1.1 scalar typed in Python, string in Rust"
    if (
        type(py) is int
        and type(rs) is int
        and set(str(rs)) <= set("01234567")
        and py == int(str(rs), 8)
    ):
        return "YAML 1.1 octal (010)"
    if isinstance(py, str) and not isinstance(rs, str):
        if isinstance(rs, (int, float)) and not isinstance(rs, bool):
            return "YAML 1.2 number that Python keeps as a string (1e3, 0o10)"
        if isinstance(rs, bool):
            return "YAML 1.2 bool that Python keeps as a string"
        if rs is None:
            return "null in Rust, string in Python"
    return f"other scalar ({type(py).__name__} vs {type(rs).__name__})"


def same_scalar(py: object, rs: Json) -> bool:
    if isinstance(py, bool) or isinstance(rs, bool):
        return type(py) is bool and type(rs) is bool and py == rs
    if isinstance(py, (int, float)) and isinstance(rs, (int, float)):
        return type(py) is type(rs) and py == rs
    if isinstance(py, (datetime.date, datetime.datetime)) and isinstance(rs, str):
        return same_timestamp(py, rs)
    if isinstance(py, str) and isinstance(rs, str):
        return str(py) == rs
    return py is None and rs is None


def same_timestamp(py: datetime.date, rs: str) -> bool:
    """Rust keeps a timestamp's source text; read it as PyYAML would."""
    import yaml

    try:
        return yaml.safe_load(rs) == py
    except yaml.YAMLError:
        return False


def short(value: object) -> str:
    text = repr(value)
    return text if len(text) <= 100 else text[:97] + "..."


def classify_key(key: object, rs: dict[str, Json]) -> str:
    if "<<" in rs and key != "<<":
        return "<< merge key"
    if not isinstance(key, str):
        return f"non-string key ({type(key).__name__}) becomes a string"
    if key == "<<":
        return "<< merge key"
    if key.startswith("+"):
        return f"directive key {key.split(':')[0]!r} handled differently"
    return "key only on one side"


def compare(py: object, rs: Json, path: PathT, out: list[Difference]) -> None:
    if isinstance(py, Mapping) and isinstance(rs, dict):
        compare_mappings(py, rs, path, out)
    elif isinstance(py, Sequence) and not isinstance(py, str) and isinstance(rs, list):
        if len(py) != len(rs):
            out.append(
                Difference(
                    "list length differs", path, f"len {len(py)}", f"len {len(rs)}"
                )
            )
        for i, (p_item, r_item) in enumerate(zip(py, rs)):
            compare(p_item, r_item, path + (str(i),), out)
    elif isinstance(py, (Mapping, list)) or isinstance(rs, (dict, list)):
        if "<<" in (rs if isinstance(rs, dict) else {}):
            cause = "<< merge key"
        else:
            cause = f"shape differs ({type(py).__name__} vs {type(rs).__name__})"
        out.append(Difference(cause, path, short(py), short(rs)))
    elif not same_scalar(py, rs):
        out.append(Difference(classify_scalar(py, rs), path, short(py), short(rs)))
    elif "Vault" in type(py).__name__ or "Unsafe" in type(py).__name__:
        out.append(
            Difference(f"tag dropped ({type(py).__name__})", path, short(py), short(rs))
        )


def key_as_text(key: object, rs: dict[str, Json]) -> str | None:
    """The string key Rust gives a non-string Python key, if it is in ``rs``."""
    candidates = [
        str(key),
        json.dumps(key, default=str),
        "" if key is None else str(key).lower(),
    ]
    return next((c for c in candidates if c in rs), None)


def compare_mappings(
    py: Mapping, rs: dict[str, Json], path: PathT, out: list[Difference]
) -> None:
    rs_keys = list(rs)
    matched = set()
    for key, p_value in py.items():
        if isinstance(key, str) and key in rs:
            matched.add(key)
            compare(p_value, rs[key], path + (key,), out)
            continue
        as_text = None if isinstance(key, str) else key_as_text(key, rs)
        if as_text is not None:
            matched.add(as_text)
            out.append(
                Difference(
                    classify_key(key, rs), path + (as_text,), short(key), short(as_text)
                )
            )
            compare(p_value, rs[as_text], path + (as_text,), out)
            continue
        out.append(
            Difference(
                classify_key(key, rs), path + (str(key),), short(p_value), "<missing>"
            )
        )
    for key in rs_keys:
        if key not in matched:
            cause = "<< merge key" if key == "<<" else classify_key(key, rs)
            out.append(Difference(cause, path + (key,), "<missing>", short(rs[key])))
    py_order = [k for k in py if isinstance(k, str) and k in rs]
    rs_order = [k for k in rs_keys if k in py_order]
    if py_order != rs_order:
        out.append(
            Difference("key order differs", path, short(py_order), short(rs_order))
        )


def load_python(path: str) -> object:
    """Raises UnfurlBadDocumentError, which wraps every load failure."""
    from unfurl.yamlloader import YamlConfig

    return YamlConfig(path=path, validate=False, readonly=True).expanded


def load_rust(binary: str, path: str) -> tuple[Json | None, str]:
    proc = subprocess.run(
        [binary, "--expand", "--json", path],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        return None, proc.stderr.strip().splitlines()[
            -1
        ] if proc.stderr.strip() else "failed"
    return json.loads(proc.stdout), ""


def skip_reason(path: str) -> str | None:
    """Why a file is not compared, decided before loading it."""
    import yaml

    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    try:
        docs = list(yaml.compose_all(text, Loader=yaml.SafeLoader))
    except yaml.YAMLError:
        docs = None
    if docs is not None and len(docs) > 1:
        return "multi-document"
    if docs is not None and (not docs or not isinstance(docs[0], yaml.MappingNode)):
        return "top level not a mapping"
    for match in re.finditer(r"\+\??include[^:]*:\s*(\S+)?", text):
        target = (match.group(1) or "").strip("'\"")
        if "://" in target or "@" in target or target.startswith(".."):
            return "include from outside the tree"
    return None


def first_error_line(exc: BaseException) -> str:
    root: BaseException = exc
    while True:
        nxt = root.__cause__ or root.__context__
        if nxt is None:
            break
        root = nxt
    lines = str(root).strip().splitlines()
    return f"{type(root).__name__}: {lines[0][:120] if lines else ''}"


def compare_file(binary: str, path: str) -> FileResult:
    from unfurl.util import UnfurlError

    result = FileResult(path)
    reason = skip_reason(path)
    if reason:
        result.skipped = reason
        return result
    try:
        py = load_python(path)
    except UnfurlError as exc:
        result.skipped = "Python fails to load"
        rs, error = load_rust(binary, path)
        rust = "Rust loads it" if rs is not None else f"Rust fails too: {error[:120]}"
        result.differences.append(
            Difference("python error", (), first_error_line(exc), rust)
        )
        return result
    rs, error = load_rust(binary, path)
    if rs is None:
        result.differences.append(
            Difference(f"Rust error: {rust_error_kind(error)}", (), "<loaded>", error)
        )
        return result
    compare(py, rs, (), result.differences)
    return result


def rust_error_kind(message: str) -> str:
    for needle, kind in [
        ("missing includes", "missing include"),
        ("not a mapping", "top level not a mapping"),
        ("anchor", "anchor"),
        ("yaml", "YAML parse"),
    ]:
        if needle in message.lower():
            return kind
    return "other"


def yaml_files(roots: list[str]) -> Iterator[str]:
    for root in roots:
        if os.path.isfile(root):
            yield root
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            for name in sorted(filenames):
                if name.endswith((".yaml", ".yml")):
                    yield os.path.join(dirpath, name)


def report(results: list[FileResult], verbose: bool) -> None:
    by_cause: dict[str, list[tuple[str, Difference]]] = defaultdict(list)
    skipped = Counter(r.skipped for r in results if r.skipped)
    for r in results:
        rel = os.path.relpath(r.path, REPO)
        if r.skipped:
            if verbose:
                print(f"SKIP {rel}: {r.skipped}")
            continue
        if not r.differences:
            continue
        print(f"\n{rel}: {len(r.differences)} difference(s)")
        for d in r.differences[: None if verbose else 5]:
            print(
                f"  {'/'.join(d.path) or '<root>'}: [{d.cause}] python={d.python} rust={d.rust}"
            )
        if not verbose and len(r.differences) > 5:
            print(f"  ... {len(r.differences) - 5} more")
        for d in r.differences:
            by_cause[d.cause].append((rel, d))

    compared = [r for r in results if not r.skipped]
    identical = sum(1 for r in compared if not r.differences)
    print("\n== Summary")
    print(f"files: {len(results)}  compared: {len(compared)}  identical: {identical}")
    for reason, count in skipped.most_common():
        print(f"skipped ({reason}): {count}")
    print("\n== Differences by cause (differences / files, one example)")
    for cause, items in sorted(by_cause.items(), key=lambda kv: -len(kv[1])):
        files = len({f for f, _ in items})
        rel, d = items[0]
        print(f"{len(items):5d} / {files:3d}  {cause}")
        print(
            f"             e.g. {rel} {'/'.join(d.path) or '<root>'}: python={d.python} rust={d.rust}"
        )
    python_errors = [r for r in results if r.skipped == "Python fails to load"]
    if python_errors:
        print("\n== Python load failures (skipped)")
        for r in python_errors:
            d = r.differences[0]
            print(f"  {os.path.relpath(r.path, REPO)}: {d.python}; {d.rust}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("paths", nargs="*", default=DEFAULT_ROOTS)
    parser.add_argument("--bin", default=DEFAULT_BIN, help="the unfurl-yaml binary")
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="list every difference and skip"
    )
    args = parser.parse_args()
    if not os.path.exists(args.bin):
        print(
            f"{args.bin} not found; build it with cargo build -p unfurl-merge --bin unfurl-yaml",
            file=sys.stderr,
        )
        return 2
    import logging

    logging.disable(logging.CRITICAL)
    results = [compare_file(args.bin, p) for p in yaml_files(args.paths)]
    report(results, args.verbose)
    return 0


if __name__ == "__main__":
    sys.exit(main())
