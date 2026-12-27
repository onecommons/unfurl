# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""Records what blueprint code reads from outside the blueprint while it's converted."""

import ast
import os.path
from contextlib import contextmanager
from types import FrameType, ModuleType
from typing import Collection, Dict, Iterable, Iterator, List, NamedTuple, Optional, Set, Tuple

# Modules that only compute or log. The clock and random values are here too, so that
# what a blueprint generates with them stays the same until it changes.
_COMPUTES = frozenset(
    "__future__ abc base64 bisect collections contextlib copy csv dataclasses datetime decimal"
    " enum fractions functools hashlib heapq html inspect ipaddress itertools json logging math"
    " numbers operator pprint random re secrets semantic_version shlex statistics string textwrap"
    " time types typing typing_extensions unicodedata urllib.parse uuid warnings yaml zlib".split()
)
_COMPUTES_IN_OS = frozenset(("PathLike", "extsep", "fspath", "linesep", "pathsep", "sep"))
# a conversion is already made again when one of these changes
_TRACKED = frozenset(("service_template", "tosca_repositories", "tosca", "toscaparser", "unfurl"))


class OutsideRead(NamedTuple):
    path: str
    line: int
    name: str


_recording = 0
_reads: Dict[str, Set[OutsideRead]] = {}


@contextmanager
def record_reads() -> Iterator[None]:
    global _recording
    _recording += 1
    try:
        yield
    finally:
        _recording -= 1


def forget_reads(path: str) -> None:
    """Forget what the file at ``path`` read, before its code runs again."""
    _reads.pop(os.path.realpath(path), None)


@contextmanager
def keep_reads(path: str) -> Iterator[None]:
    """Add to what the file at ``path`` read, instead of forgetting it, if its code runs again."""
    path = os.path.realpath(path)
    kept = _reads.get(path, set())
    try:
        yield
    finally:
        if kept:
            _reads.setdefault(path, set()).update(kept)


def reads_of(paths: Iterable[str]) -> List[OutsideRead]:
    """What the code in these files read the last time it ran."""
    files = {os.path.realpath(path) for path in paths}
    return sorted(read for path in files for read in _reads.get(path, ()))


def reads_outside(module: str, name: str, safe_path_names: Collection[str]) -> bool:
    if module == "os.path":
        return name not in safe_path_names
    if module == "os":
        return name not in _COMPUTES_IN_OS
    return not {module, module.partition(".")[0]} & (_COMPUTES | _TRACKED)


def record_read(
    module: str, name: str, safe_path_names: Collection[str], frame: Optional[FrameType]
) -> None:
    """Record that the blueprint code in ``frame`` uses ``module.name``, if that's outside the blueprint."""
    if _recording and frame and reads_outside(module, name, safe_path_names):
        path = os.path.realpath(frame.f_globals.get("__file__") or "")
        _reads.setdefault(path, set()).add(OutsideRead(path, frame.f_lineno, f"{module}.{name}"))


def record_attribute(
    module: ModuleType, name: str, safe_path_names: Collection[str], frame: Optional[FrameType]
) -> None:
    # os.path's own name is posixpath or ntpath
    module_name = "os.path" if module is os.path else module.__name__
    record_read(module_name, name, safe_path_names, frame)


def outside_names(
    tree: ast.AST, safe_path_names: Collection[str]
) -> Dict[ast.AST, Tuple[str, str]]:
    """Each use of a name that ``from module import name`` got from outside the blueprint.

    It doesn't follow scopes: a parameter or variable with the same name is included. Annotations aren't."""
    imported: Dict[str, Tuple[str, str]] = {}
    skipped: Set[ast.AST] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module and not node.level:
                for alias in node.names:
                    if reads_outside(node.module, alias.name, safe_path_names):
                        imported[alias.asname or alias.name] = (node.module, alias.name)
        elif isinstance(node, (ast.AnnAssign, ast.arg)):
            if node.annotation:
                skipped.update(ast.walk(node.annotation))
        elif isinstance(node, ast.FunctionDef):
            if node.returns:
                skipped.update(ast.walk(node.returns))
    return {
        node: imported[node.id]
        for node in ast.walk(tree)
        if isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Load)
        and node.id in imported
        and node not in skipped
    }
