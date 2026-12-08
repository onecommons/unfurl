# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""Provenance: which analyzer applied what to a cloud map record.

Each analysis of a record is an entry of its ``metadata.discovery.sources``,
keyed by the analyzer that made it, listing the keys it applied and the values
they had before. That is what lets a later analysis by the same analyzer, or
one that shares a scope with it, undo what the earlier one applied and it
doesn't.

:py:class:`ProvenanceTrackingContext` wraps the :py:class:`AnalyzerContext`
analyzers are given and does that bookkeeping for them, so no analyzer has to
opt in.
"""

from contextlib import contextmanager
import copy
import dataclasses
import datetime
import functools
import inspect
import json
import os
from typing import (
    Any,
    Dict,
    Generator,
    Iterable,
    Iterator,
    List,
    Optional,
    Sequence,
    TYPE_CHECKING,
    Set,
    Tuple,
    TypeVar,
    Union,
    cast,
)
from typing_extensions import Literal

from ..logs import UnfurlLogger
from ..tosca_plugins.cloudmap_defs import (
    AnalyzerContext,
    AnalyzerLogger,
    EntitySchema,
    TypeRefJson,
    AppliedKey,
    Artifact,
    CloudMapRecord,
    CommonMetadata,
    CloudType,
    Dependent,
    Component,
    Discovery,
    Instantiation,
    RECORD_SECTIONS,
    Repository,
    RepositoryAnalyzer,
    Service,
    Source,
    applied_pointer,
    as_dependent,
    canonical_source,
    get_repository_url,
    section_of,
    source_names_record,
)
import git

from .. import __version__
from ..localenv import LocalEnv
from .db import CloudMapStore
from ..repo import GitRepo, normalize_git_url, split_git_url_with_commit
from ..util import UnfurlError, is_relative_to, split_url_fragment

if TYPE_CHECKING:
    from ..support import ContainerImage


# Unfurl's repository: with a path, it names a built-in analyzer, and alone
# it names the writes no analyzer makes
UNFURL_REPOSITORY = "git://github.com/onecommons/unfurl.git"


@dataclasses.dataclass(frozen=True)
class AnalyzerRef:
    """An analyzer: the git url of its class, without a revision, or "" if
    its file is in no git repository, and then its Python name; its type and
    that type's version, "" if none; and its scopes."""

    url: str
    type: Tuple[str, str] = (EntitySchema.CloudMapAnalyzer, "")
    scopes: Tuple[str, ...] = ()
    name: str = ""

    @property
    def type_ref(self) -> TypeRefJson:
        """``type`` as a source entry's ``type``."""
        name, version = self.type
        return {name: {"version": version} if version else None}

    @property
    def identity(self) -> str:
        """``url`` without its revision."""
        return _identity(self.url)

    @property
    def key(self) -> str:
        """What its analyses are keyed by in ``discovery.sources``."""
        return self.identity or (f"python:{self.name}" if self.name else "")


@functools.lru_cache(maxsize=None)
def _identity(url: str) -> str:
    """The analyzer url ``url`` without its revision."""
    if not url:
        return ""
    repository, path, _revision, _commit = split_git_url_with_commit(url)
    return f"{repository}#:{path}" if path else repository


def unfurl_ref() -> AnalyzerRef:
    """What makes the writes no analyzer makes: Unfurl itself."""
    return AnalyzerRef(UNFURL_REPOSITORY, _builtin_type(None))


def _builtin_type(cls: Optional[type]) -> Tuple[str, str]:
    """The type of the built-in analyzer ``cls``, or of Unfurl, at Unfurl's
    release version."""
    return (getattr(cls, "type", "") or EntitySchema.CloudMapAnalyzer, _release())


@functools.lru_cache(maxsize=None)
def _release() -> str:
    """Unfurl's release version, without a development or local part."""
    return __version__()


def _repository_url(repo: git.Repo) -> str:
    """The url naming ``repo``: its ``canonical`` remote's, else its ``origin``
    remote's, else its first remote's by name, as a ``git://`` url without
    credentials, or, with no remote elsewhere, its ``git-local://`` url, or ""
    if it has no commit either."""
    remotes = sorted(
        repo.remotes, key=lambda r: (r.name != "canonical", r.name != "origin", r.name)
    )
    for remote in remotes:
        for url in remote.urls:
            normalized = normalize_git_url(url)
            # a path names a local clone, not a repository
            if "://" in normalized and not normalized.startswith("file:"):
                found = get_repository_url(normalized)
                return found if found.endswith(".git") else found + ".git"
    initial = GitRepo(repo).get_initial_revision()
    return normalize_git_url(f"git-local://{initial}") if initial else ""


@functools.lru_cache(maxsize=None)
def _located(file: str) -> Tuple[str, str]:
    """The url of the git repository ``file`` is in, and ``file``'s path in it,
    or ``("", "")`` if it's in none."""
    try:
        repo = git.Repo(os.path.dirname(file), search_parent_directories=True)
        if not repo.working_tree_dir:
            return "", ""
        path = os.path.relpath(file, repo.working_tree_dir)
        if repo.ignored(path):  # not the repository's, like a package in .venv
            return "", ""
        url = _repository_url(repo)
        return (url, path) if url else ("", "")
    except (git.InvalidGitRepositoryError, git.NoSuchPathError, git.GitCommandError):
        return "", ""


@functools.lru_cache(maxsize=None)
def _source_file(cls: type) -> str:
    """Where Python loaded ``cls`` from, or "" if it can't tell."""
    try:
        file = inspect.getsourcefile(cls) or ""
    except TypeError:
        return ""
    return os.path.realpath(file) if file else ""


def analyzer_ref(cls: type, file: str = "") -> AnalyzerRef:
    """How a record's sources name the analyzer ``cls``, whose source is
    ``file``, by default where Python loaded it from."""
    file = os.path.realpath(file) if file else _source_file(cls)
    scopes = tuple(getattr(cls, "scopes", ()) or ())
    name = f"{cls.__module__}.{cls.__qualname__}"
    # the unfurl package: this file is unfurl/cloudmap/provenance.py
    package = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    if file and is_relative_to(file, package):
        path = os.path.relpath(file, os.path.dirname(package))
        return AnalyzerRef(
            f"{UNFURL_REPOSITORY}#:{path}#{cls.__name__}",
            _builtin_type(cls),
            scopes,
            name,
        )
    type_name = str(getattr(cls, "type", "") or EntitySchema.CloudMapAnalyzer)
    version = str(getattr(cls, "version", "") or "")
    repository, path = _located(file) if file else ("", "")
    url = f"{repository}#:{path}#{cls.__name__}" if repository else ""
    return AnalyzerRef(url, (type_name, version), scopes, name)


def record_identity(record: "CloudMapRecord") -> Tuple[str, str]:
    """Identify a record across the cloudmap as ``(record type, key)``.

    Keys are only unique within a section (and ``CloudType`` is keyed by name
    rather than url), so the type name disambiguates -- a Service and an
    Instantiation can legitimately share a URL.
    """
    return (type(record).__name__, record.key)


def discovery_sources(record: "CloudMapRecord") -> List[str]:
    """The URLs recorded in ``record.metadata.discovery.sources``.

    Returns an empty list when the record has no discovery metadata. This is the
    single accessor for the shape, so callers don't repeat the ``None`` handling
    for the optional ``discovery``.

    Args:
        record: The record to read.

    Returns:
        The record's discovery sources, empty when it has none.
    """
    metadata = cast(CommonMetadata, record.metadata)  # type: ignore[attr-defined]
    if not metadata.discovery:
        return []
    return list(metadata.discovery.sources)


def _escape_pointer(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _unescape_pointer(token: str) -> str:
    return token.replace("~1", "/").replace("~0", "~")


# fields that are one leaf however they're structured: a repository host's
# refs, which change wholesale and aren't edited one at a time
_WHOLE_FIELDS = ("branches", "tags")
# fields whose members are each one leaf: one comparison per upstream
_WHOLE_MEMBER_FIELDS = ("upstream_refs",)


def field_pointers(record: Dict[str, Any]) -> Dict[str, Any]:
    """The leaves of a serialized record, by JSON pointer without the leading
    "/", as a source entry's ``metadata.applied`` names them: every value that isn't a
    non-empty object -- so a list is one leaf, and so are the top-level
    ``branches`` and ``tags`` and each entry of ``upstream_refs`` -- except
    ``metadata.discovery``.

    Must match ``field_pointers`` in ``rust/git-sync/src/formats/cloudmap.rs``.
    """
    fields: Dict[str, Any] = {}

    def walk(value: Any, tokens: List[str]) -> None:
        whole = (len(tokens) == 1 and tokens[0] in _WHOLE_FIELDS) or (
            len(tokens) == 2 and tokens[0] in _WHOLE_MEMBER_FIELDS
        )
        if isinstance(value, dict) and value and not whole:
            for key, member in value.items():
                if tokens == ["metadata"] and key == "discovery":
                    continue
                walk(member, tokens + [key])
        else:
            fields["/".join(_escape_pointer(t) for t in tokens)] = value

    for key, value in record.items():
        walk(value, [key])
    return fields


def _tokens(pointer: str) -> List[str]:
    return [_unescape_pointer(t) for t in pointer.split("/")]


def _assemble(fields: Dict[str, Any]) -> Dict[str, Any]:
    """The inverse of :py:func:`field_pointers`."""
    record: Dict[str, Any] = {}
    for pointer, value in fields.items():
        *parents, last = _tokens(pointer)
        container = record
        for token in parents:
            container = container.setdefault(token, {})
        container[last] = value
    return record


def _default_leaves(record_type: type) -> Dict[str, Any]:
    """The serialized default value of each field of ``record_type`` that has
    one, by pointer, descending into fields whose default is a dataclass."""
    leaves: Dict[str, Any] = {}

    def walk(cls: type, prefix: str) -> None:
        for f in dataclasses.fields(cls):
            if f.default is not dataclasses.MISSING:
                value = f.default
            elif f.default_factory is not dataclasses.MISSING:
                value = f.default_factory()
            else:
                continue
            pointer = prefix + _escape_pointer(f.name)
            if pointer == "metadata/discovery":
                continue
            if dataclasses.is_dataclass(value) and not isinstance(value, type):
                walk(type(value), pointer + "/")
            else:
                asdict = getattr(value, "asdict", None)
                leaves[pointer] = asdict() if callable(asdict) else value

    walk(record_type, "")
    return leaves


def _required_fields(record_type: type) -> Set[str]:
    """The fields of ``record_type`` that have no default."""
    return {
        f.name
        for f in dataclasses.fields(record_type)
        if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING
    }


def _related(pointer: str, pointers: Iterable[str]) -> bool:
    """Is one of ``pointers`` ``pointer`` itself, or inside or around it?"""
    return any(
        p == pointer or p.startswith(pointer + "/") or pointer.startswith(p + "/")
        for p in pointers
    )


def _serialized_sources(record: Dict[str, Any]) -> Dict[str, Optional[Dict[str, Any]]]:
    """The ``discovery.sources`` of the serialized ``record``."""
    discovery = (record.get("metadata") or {}).get("discovery") or {}
    return dict(discovery.get("sources") or {})


def _entries(record: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """The ``discovery.sources`` entries of the serialized ``record`` that
    aren't null, by URL."""
    return {k: v for k, v in _serialized_sources(record).items() if v is not None}


def _applied(record: Dict[str, Any]) -> Dict[str, List[AppliedKey]]:
    """The ``applied`` of each entry of the serialized ``record`` that has one."""
    return {k: list(v["applied"]) for k, v in _entries(record).items() if "applied" in v}


# the fields of a `discovery.sources` entry that an analysis sets
ANALYSIS_FIELDS = ("applied", "last_changed", "type", "scopes")


def _without_analysis(entry: Dict[str, Any]) -> Dict[str, Any]:
    """``entry`` without :data:`ANALYSIS_FIELDS`."""
    return {k: v for k, v in entry.items() if k not in ANALYSIS_FIELDS}


# a key an analysis applied: whether the record had it, and the value it had
Prior = Tuple[bool, Any]


def _prior(item: AppliedKey) -> Prior:
    return (False, None) if isinstance(item, str) else (True, next(iter(item.values())))


def _item(pointer: str, prior: Prior) -> AppliedKey:
    """The ``applied`` item for ``pointer`` with what it had, ``prior``."""
    had, value = prior
    return {pointer: value} if had else pointer


def _changed(before: Dict[str, Any], after: Dict[str, Any]) -> Set[str]:
    """The pointers added, removed or changed between ``before`` and ``after``."""
    return {
        p
        for p in before.keys() | after.keys()
        if p not in before or p not in after or before[p] != after[p]
    }


def strip_applied(previous: Dict[str, Any], record: Dict[str, Any]) -> Dict[str, Any]:
    """``record`` without the fields it changes from ``previous`` in the
    ``applied`` of its entries, so analysis leaves them alone. An entry left
    with none keeps its empty ``applied``, so the record doesn't read as one
    no analysis has tracked (see :py:class:`_Ownership`). The objects on the
    path are copied rather than modified.

    Must match ``strip_applied`` in ``rust/git-sync/src/formats/cloudmap.rs``.
    """
    entries = {k: v for k, v in _entries(record).items() if "applied" in v}
    if not entries:
        return record
    changed = _changed(field_pointers(previous), field_pointers(record))
    remaining = {
        url: {
            **entry,
            "applied": [
                item
                for item in entry["applied"]
                if applied_pointer(item) not in changed
            ],
        }
        for url, entry in entries.items()
    }
    if remaining == entries:
        return record
    record = dict(record)
    metadata = dict(record["metadata"])
    discovery = dict(metadata["discovery"])
    discovery["sources"] = {**discovery["sources"], **remaining}
    metadata["discovery"] = discovery
    record["metadata"] = metadata
    return record


def _replaced(
    entries: Dict[str, Dict[str, Any]], ref: AnalyzerRef
) -> Set[str]:
    """The entries an analysis by ``ref`` replaces: its own, and those that
    share one of its scopes."""
    return {
        url
        for url, entry in entries.items()
        if url == ref.key or set(ref.scopes) & set(entry.get("scopes") or {})
    }


class _Ownership:
    """What an analysis by ``ref`` may change in ``previous``, the record as
    it was, whose leaves are ``old``.

    Attributes:
        entries: The entries of ``previous``'s ``discovery.sources``.
        replaced: The entries this analysis replaces.
        prior: The keys their ``applied`` lists, with what the record had
            before them. A record no entry has an ``applied`` for is entirely
            the analysis's if ``produced_before``, as it was.
        claimed: The keys the other entries' ``applied`` lists, with what the
            record had before them.
        kept_empty: Whether a replaced entry's ``applied`` is empty, after
            writes outside analysis took over every key it listed.
    """

    def __init__(
        self,
        previous: Dict[str, Any],
        old: Dict[str, Any],
        ref: AnalyzerRef,
        produced_before: bool,
    ) -> None:
        self.entries = _entries(previous)
        self.replaced = _replaced(self.entries, ref)
        self.prior: Dict[str, Prior] = {}
        self.claimed: Dict[str, Prior] = {}
        self.kept_empty = False
        applied = _applied(previous)
        if not applied:
            if produced_before:
                self.prior = {p: (True, value) for p, value in old.items()}
            return
        for url, items in applied.items():
            if url in self.replaced:
                self.kept_empty = self.kept_empty or not items
                for item in items:
                    self.prior.setdefault(applied_pointer(item), _prior(item))
            else:
                for item in items:
                    self.claimed.setdefault(applied_pointer(item), _prior(item))

    def remaining(self, taken: Set[str]) -> Dict[str, Dict[str, Any]]:
        """The entries once this analysis replaces its replaced ones: those
        without their analysis fields, the others without ``taken`` in their
        ``applied``, and without the analysis fields of one that leaves
        empty. An entry left with nothing is dropped."""
        remaining: Dict[str, Dict[str, Any]] = {}
        for url, entry in self.entries.items():
            items = entry.get("applied")
            if url in self.replaced:
                entry = _without_analysis(entry)
            elif items:
                kept = [i for i in items if applied_pointer(i) not in taken]
                entry = {**entry, "applied": kept} if kept else _without_analysis(entry)
            if entry:
                remaining[url] = entry
        return remaining

    def items(self, written: Iterable[str], old: Dict[str, Any]) -> List[AppliedKey]:
        """The ``applied`` of an analysis that wrote ``written``: what each
        had before any analysis, or, for a key none had applied, before this
        one."""
        return [_item(p, self._before(p, old)) for p in sorted(written)]

    def _before(self, pointer: str, old: Dict[str, Any]) -> Prior:
        if pointer in self.prior:
            return self.prior[pointer]
        if pointer in self.claimed:
            return self.claimed[pointer]
        return (pointer in old, old.get(pointer))


def _take_over(
    previous: Dict[str, Any],
    record: Dict[str, Any],
    ref: AnalyzerRef,
    produced_before: bool,
) -> Tuple[Dict[str, Dict[str, Any]], List[AppliedKey], bool]:
    """``ref`` writes ``record`` over ``previous`` unmerged: it applied the
    keys it changed along with the ones its replaced entries had, and takes
    the keys it changed from the other entries, with what they had before.

    Returns:
        The entries, as :py:meth:`_Ownership.remaining` leaves them; ``ref``'s
        ``applied``; and whether to keep it if empty.
    """
    old, new = field_pointers(previous), field_pointers(record)
    changed = _changed(old, new)
    ownership = _Ownership(previous, old, ref, produced_before)
    for url, items in _applied(previous).items():
        if url not in ownership.replaced:
            for item in items:
                if applied_pointer(item) in changed:
                    ownership.prior.setdefault(applied_pointer(item), _prior(item))
    written = (set(ownership.prior) & new.keys()) | changed
    return (
        ownership.remaining(changed),
        ownership.items(written, old),
        ownership.kept_empty,
    )


def _merge_owned(
    previous: Dict[str, Any],
    incoming: Dict[str, Any],
    ref: AnalyzerRef,
    defaults: Dict[str, Any],
    produced_before: bool,
) -> Tuple[Dict[str, Any], Dict[str, Dict[str, Any]], List[AppliedKey], bool]:
    """Merge what ``ref``'s analysis produced into the record as it was.

    ``ref`` can add keys the record doesn't have, but can only update or
    delete keys its replaced analyses applied, or keys no analysis applied
    that still have their default value (``defaults``); any other key keeps
    its value. Writing the value another analysis applied applies it too. A
    key a replaced analysis applied that ``ref`` doesn't write is undone,
    unless another analysis still applies it: removed if the record didn't
    have it, set back to the value it had otherwise.

    Returns:
        The merged record (without ``metadata.discovery``), the entries as
        :py:meth:`_Ownership.remaining` leaves them, ``ref``'s ``applied``,
        and whether to keep it if empty.
    """
    old, new = field_pointers(previous), field_pointers(incoming)
    ownership = _Ownership(previous, old, ref, produced_before)

    def changeable(pointer: str) -> bool:
        return pointer in ownership.prior or (
            pointer not in ownership.claimed
            and pointer in defaults
            and old[pointer] == defaults[pointer]
        )

    merged = {p: value for p, value in old.items() if not changeable(p)}
    written: List[str] = []
    for pointer, value in new.items():
        if pointer in old:
            if not changeable(pointer):
                if pointer in ownership.claimed and value == old[pointer]:
                    written.append(pointer)  # shares what another applied
                continue
        elif _related(pointer, merged):
            continue  # it would replace or go inside a key that's kept
        merged[pointer] = value
        written.append(pointer)
    for pointer, (had, value) in sorted(ownership.prior.items()):
        if pointer in written or _related(pointer, merged):
            continue
        if pointer in ownership.claimed:
            # another analysis still applies it
            if pointer in old:
                merged[pointer] = old[pointer]
        elif had:
            merged[pointer] = value
    # a shared key this analysis changes is its own now, as a person's write
    # takes a key from every analysis
    taken = {
        p
        for p in written
        if p in ownership.prior and p in ownership.claimed and new[p] != old.get(p)
    }
    return (
        _assemble(merged),
        ownership.remaining(taken),
        ownership.items(written, old),
        ownership.kept_empty,
    )


def _dependent(record: Optional[Dict[str, Any]]) -> Optional[Dependent]:
    """The ``metadata.discovery.dependent`` of the serialized ``record``."""
    discovery = ((record or {}).get("metadata") or {}).get("discovery") or {}
    return as_dependent(discovery.get("dependent"))


def _set_dependent(record: "CloudMapRecord", dependent: Optional[Dependent]) -> None:
    metadata = getattr(record, "metadata", None)
    if not isinstance(metadata, CommonMetadata):
        return
    if metadata.discovery is None:
        if not dependent:
            return
        metadata.discovery = Discovery()
    metadata.discovery.dependent = dependent


def namespace_repository(section: str, key: str) -> str:
    """The key of the repository the key ``key`` of a record in ``section``
    derives from, in its canonical form, or "" if it derives from none: the
    repository of a file (``git://host/repo.git#<rev>:<path>``), or the one a
    type or component is named in (``Name@<package>``)."""
    if section == "repositories":
        return ""
    try:
        if key.startswith("git://"):
            _revision, sep, path = split_url_fragment(key)[1].partition(":")
            if sep and path not in ("", "."):
                return canonical_source(key)[0]
        elif section in ("types", "components") and "@" in key:
            package = key.partition("@")[2].partition(":")[0].partition("#")[0]
            if package:
                return canonical_source("git://" + package)[0]
    except ValueError:
        pass
    return ""


def derived_key(section: str, key: str) -> bool:
    """Whether the record keyed ``key`` in ``section`` has a key derived from
    a repository's (see :py:func:`namespace_repository`)."""
    return bool(namespace_repository(section, key))


# what only analysis sets in `metadata.discovery`: must match ANALYSIS_MARKS in
# rust/git-sync/src/formats/cloudmap.rs
ANALYSIS_MARKS = ("dependent",)


def strip_analysis_marks(record: Dict[str, Any]) -> Dict[str, Any]:
    """``record`` without the marks only analysis sets (:data:`ANALYSIS_MARKS`),
    nor the objects that leaves empty. The objects on the path are copied
    rather than modified."""
    found = (record.get("metadata") or {}).get("discovery") or {}
    if not any(mark in found for mark in ANALYSIS_MARKS):
        return record
    record = dict(record)
    metadata = dict(record["metadata"])
    discovery = dict(metadata["discovery"])
    for mark in ANALYSIS_MARKS:
        discovery.pop(mark, None)
    if discovery:
        metadata["discovery"] = discovery
    else:
        del metadata["discovery"]
    if metadata:
        record["metadata"] = metadata
    else:
        del record["metadata"]
    return record


def _set_sources(
    record: "CloudMapRecord", sources: Dict[str, Optional[Dict[str, Any]]]
) -> None:
    """Set ``record``'s ``discovery.sources`` to the serialized ``sources``."""
    metadata = getattr(record, "metadata", None)
    if not isinstance(metadata, CommonMetadata):
        return
    if metadata.discovery is None:
        if not sources:
            return
        metadata.discovery = Discovery()
    metadata.discovery.sources = {
        url: None if entry is None else Source(**copy.deepcopy(entry))
        for url, entry in sources.items()
    }


def _now() -> str:
    """The current time in UTC, as RFC 3339."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _set_last_changed(record: "CloudMapRecord", ref: AnalyzerRef) -> None:
    """Set ``metadata.discovery.last_changed`` to now, and the
    ``last_changed`` and ``type`` of ``ref``'s entry, if it has an
    ``applied``."""
    metadata = getattr(record, "metadata", None)
    if not isinstance(metadata, CommonMetadata):
        return
    if metadata.discovery is None:
        metadata.discovery = Discovery()
    now = _now()
    metadata.discovery.last_changed = now
    entry = metadata.discovery.sources.get(ref.key)
    if entry is not None and entry.applied is not None:
        entry.last_changed = now
        entry.type = ref.type_ref


def _restore_last_changed(record: "CloudMapRecord", original: Dict[str, Any]) -> None:
    """Give ``record`` the ``last_changed`` stamps of the serialized
    ``original``, the record and each of its entries, and the entries'
    ``type``."""
    metadata = getattr(record, "metadata", None)
    if not isinstance(metadata, CommonMetadata):
        return
    found = (original.get("metadata") or {}).get("discovery") or {}
    if metadata.discovery is None:
        if not found.get("last_changed"):
            return
        # a record rebuilt from scratch, as `_analyze_url`'s bare Service is
        metadata.discovery = Discovery()
    discovery = metadata.discovery
    discovery.last_changed = found.get("last_changed", "")
    stamped = _entries(original)
    for url, entry in discovery.sources.items():
        if entry is not None:
            entry.last_changed = (stamped.get(url) or {}).get("last_changed", "")
            entry.type = (stamped.get(url) or {}).get("type")


def _own_discovery(
    record: "CloudMapRecord", stored: Optional["CloudMapRecord"]
) -> None:
    """Give ``record`` a copy of ``stored``'s ``metadata.discovery``, or none."""
    discovery = getattr(getattr(stored, "metadata", None), "discovery", None)
    metadata = getattr(record, "metadata", None)
    if metadata is not None:
        metadata.discovery = copy.deepcopy(discovery)


def _transplant(record: "CloudMapRecord", data: Dict[str, Any]) -> None:
    """Set ``record``'s fields to the serialized ``data``, keeping its own
    ``metadata.discovery``, without replacing the object callers may hold."""
    assert dataclasses.is_dataclass(record) and not isinstance(record, type)
    data = dict(data)
    metadata = data.setdefault("metadata", {})
    discovery = getattr(getattr(record, "metadata", None), "discovery", None)
    if discovery is not None:
        metadata["discovery"] = discovery.asdict()
    record_fields = dataclasses.fields(record)
    # the key field comes first: `url`, or `name` for a CloudType
    data[record_fields[0].name] = record.key
    rebuilt = type(record)(**data)
    for f in record_fields:
        setattr(record, f.name, getattr(rebuilt, f.name))
    record.extensions = rebuilt.extensions


_SECTION_TYPES = {section: record_type for record_type, section in RECORD_SECTIONS}

# keys only Unfurl's cloudmap server sets
_RESERVED = "unfurl.server."

R = TypeVar("R", bound="CloudMapRecord")


def _plain(data: Dict[str, Any]) -> Dict[str, Any]:
    """``data`` as plain JSON values, with nothing an analyzer defined in it."""
    plain = json.loads(json.dumps(data))
    if not isinstance(plain, dict):
        raise TypeError("a record must serialize to a mapping")
    return plain


def _plain_str(value: object) -> str:
    """``value``, which an analyzer passed, as a plain ``str``."""
    if not isinstance(value, str):
        raise TypeError(f"expected a string, not {type(value).__name__}")
    return str.__str__(value)


def _data(record: "CloudMapRecord") -> Dict[str, Any]:
    """``record`` serialized to plain JSON values, its key included, without
    the keys only Unfurl's server sets."""
    key_field = "name" if isinstance(record, CloudType) else "url"
    return _without_reserved(
        _plain({**record.asdict(), key_field: _plain_str(record.key)})
    )


def _without_reserved(data: Dict[str, Any]) -> Dict[str, Any]:
    """``data`` without the keys only Unfurl's server sets, in it or in its
    ``versions``."""
    kept = {k: v for k, v in data.items() if not k.startswith(_RESERVED)}
    versions = kept.get("versions")
    if isinstance(versions, dict):
        kept["versions"] = {
            url: _without_reserved(v) if isinstance(v, dict) else v
            for url, v in versions.items()
        }
    return kept


def _written_back(
    record: "CloudMapRecord", lent: Dict[str, Any], returned: Dict[str, Any]
) -> None:
    """Write onto ``record`` the fields that differ between ``lent`` and
    ``returned``, a copy of it as lent and as handed back, except its key and
    ``metadata.discovery``."""
    before, after = field_pointers(lent), field_pointers(returned)
    changed = _changed(before, after)
    if not changed:
        return
    fields = field_pointers(record.asdict())
    for stale in [
        q
        for q in fields
        for p in changed
        if q == p or q.startswith(p + "/") or p.startswith(q + "/")
    ]:
        fields.pop(stale, None)
    for pointer in changed:
        if pointer in after:
            fields[pointer] = after[pointer]
    _transplant(record, _assemble(fields))


class Provenance:
    """What one analysis run did.

    Attributes:
        failed: The identities of the analyzers that raised, or were running
            when another did.
        analyzed: The urls the run analyzed.
        errors: How many steps outside every analyzer raised.
    """

    def __init__(self) -> None:
        self.failed: Set[str] = set()
        self.analyzed: Set[str] = set()
        self.errors: int = 0

    def __repr__(self) -> str:
        return f"Provenance(failed={len(self.failed)}, errors={self.errors})"


class AnalyzerLogFacade(AnalyzerLogger):
    """The only logging surface analyzers get.

    Wraps the real logger so a sandboxed analyzer can emit messages without
    reaching what a `logging.Logger` otherwise exposes -- ``handlers`` (and the
    live file objects behind them), ``root``, ``manager``, ``removeHandler``,
    ``setLevel``. None of those names trip the sandbox's policy, which denies a
    name only when it starts with "_" *and* contains "__", so an analyzer given
    the logger itself could forge entries or silence the log that records what
    it did -- the audit trail for the records it adds and deletes.
    """

    def __init__(self, logger: UnfurlLogger) -> None:
        # mangled to _AnalyzerLogFacade__logger, so the sandbox denies it
        self.__logger = logger

    def trace(self, msg: str, *args: Any, exc_info: Any = None) -> None:
        self.__logger.trace(msg, *args, exc_info=exc_info)

    def debug(self, msg: str, *args: Any, exc_info: Any = None) -> None:
        self.__logger.debug(msg, *args, exc_info=exc_info)

    def verbose(self, msg: str, *args: Any, exc_info: Any = None) -> None:
        self.__logger.verbose(msg, *args, exc_info=exc_info)

    def info(self, msg: str, *args: Any, exc_info: Any = None) -> None:
        self.__logger.info(msg, *args, exc_info=exc_info)

    def warning(self, msg: str, *args: Any, exc_info: Any = None) -> None:
        self.__logger.warning(msg, *args, exc_info=exc_info)

    def error(self, msg: str, *args: Any, exc_info: Any = None) -> None:
        self.__logger.error(msg, *args, exc_info=exc_info)


_ANALYZE: Dict[str, Literal["yes", "no", "save-only", "default"]] = {
    "yes": "yes",
    "no": "no",
    "save-only": "save-only",
    "default": "default",
}


class AnalyzerFacade(AnalyzerContext):
    """The context one analyzer call is given.

    It has the :py:class:`AnalyzerContext` contract and nothing more, and works
    only while the call it was given to runs. Reads return copies of the
    stored records, and writes go through
    :py:meth:`ProvenanceTrackingContext._accept`.
    """

    def __init__(self, tracker: "ProvenanceTrackingContext", ref: AnalyzerRef) -> None:
        # mangled, so the sandbox denies them
        self.__tracker = tracker
        self.__ref = ref

    def __live(self) -> "ProvenanceTrackingContext":
        """The tracker, if the call this facade was given to is still running."""
        if not self.__tracker._running(self):
            raise UnfurlError(
                "an analyzer's context works only during the call it was given to"
            )
        return self.__tracker

    # --- CloudMapView ---

    def get_artifact(self, url: str) -> Optional[Artifact]:
        tracker = self.__live()
        found = tracker.get_artifact(_plain_str(url))
        return tracker._lend(found) if found else None

    def get_service(self, url: str) -> Optional[Service]:
        tracker = self.__live()
        found = tracker.get_service(_plain_str(url))
        return tracker._lend(found) if found else None

    def get_component(self, url: str) -> Optional[Component]:
        tracker = self.__live()
        found = tracker.get_component(_plain_str(url))
        return tracker._lend(found) if found else None

    def get_instantiation(self, url: str) -> Optional[Instantiation]:
        tracker = self.__live()
        found = tracker.get_instantiation(_plain_str(url))
        return tracker._lend(found) if found else None

    def get_type(self, name: str) -> Optional[CloudType]:
        tracker = self.__live()
        found = tracker.get_type(_plain_str(name))
        return tracker._lend(found) if found else None

    def get_repository(self, r: Union[str, Repository]) -> Optional[Repository]:
        tracker = self.__live()
        found = tracker.get_repository(
            _plain_str(r.url if isinstance(r, Repository) else r)
        )
        return tracker._lend(found) if found else None

    def find_artifacts(self, type: str = "") -> List[Artifact]:
        tracker = self.__live()
        return [tracker._lend(r) for r in tracker.find_artifacts(_plain_str(type))]

    def find_services(self, type: str = "") -> List[Service]:
        tracker = self.__live()
        return [tracker._lend(r) for r in tracker.find_services(_plain_str(type))]

    def find_components(self, type: str = "") -> List[Component]:
        tracker = self.__live()
        return [tracker._lend(r) for r in tracker.find_components(_plain_str(type))]

    def find_instantiations(self, type: str = "") -> List[Instantiation]:
        tracker = self.__live()
        return [tracker._lend(r) for r in tracker.find_instantiations(_plain_str(type))]

    def find_types(self) -> List[CloudType]:
        tracker = self.__live()
        return [tracker._lend(r) for r in tracker.find_types()]

    def find_repositories(self) -> List[Repository]:
        tracker = self.__live()
        return [tracker._lend(r) for r in tracker.find_repositories()]

    def search(
        self,
        kind: str = "",
        types: Sequence[str] = (),
        filter: Sequence[str] = (),
        exists: Sequence[str] = (),
        any: Sequence[str] = (),
        text: str = "",
        limit: Optional[int] = None,
        key: str = "",
    ) -> Iterator[CloudMapRecord]:
        tracker = self.__live()
        found = tracker.search(
            _plain_str(kind),
            [_plain_str(t) for t in types],
            [_plain_str(f) for f in filter],
            [_plain_str(e) for e in exists],
            [_plain_str(a) for a in any],
            _plain_str(text),
            limit,
            _plain_str(key),
        )
        return iter([tracker._lend(r) for r in found])

    # --- CloudMapWriter ---

    @property
    def logger(self) -> AnalyzerLogger:
        return self.__live().logger

    @logger.setter
    def logger(self, value: UnfurlLogger) -> None:
        raise UnfurlError("an analyzer can't replace its context's logger")

    @property
    def do_analysis(self) -> bool:
        return self.__live().do_analysis

    @do_analysis.setter
    def do_analysis(self, value: bool) -> None:
        raise UnfurlError("an analyzer can't turn analysis on or off")

    def get_record(self, section: str, key: str) -> Optional[CloudMapRecord]:
        tracker = self.__live()
        found = tracker.get_record(_plain_str(section), _plain_str(key))
        return tracker._lend(found) if found else None

    def add_record(
        self,
        record: CloudMapRecord,
        *,
        dependent: Optional[Dependent] = None,
        merge: bool = True,
    ) -> None:
        tracker = self.__live()
        mark: Optional[Dependent] = None
        if dependent is not None:
            mark = as_dependent(_plain_str(dependent))
            if mark is None:
                raise UnfurlError(f"not a dependent mark: {dependent!r}")
        tracker.add_record(
            tracker._accept(record), dependent=mark, merge=merge is not False
        )

    def delete_record(self, record: CloudMapRecord, *, merge: bool = True) -> None:
        """Delete the stored record ``record`` names, if this analyzer alone
        produced every field of it, or with ``merge=False``, whoever did,
        unless it has versions."""
        tracker = self.__live()
        stored = tracker.get_record(section_of(record), _plain_str(record.key))
        if stored is not None:
            tracker._check_deletable(stored, self.__ref, merge is not False)
            tracker.delete_record(stored)

    def add_image_artifact(self, image: Union["ContainerImage", str]) -> Artifact:
        """Add the artifact for ``image``, a ``ContainerImage`` or an image
        name, rebuilt from its name alone."""
        from ..support import ContainerImage

        tracker = self.__live()
        digest = ""
        if isinstance(image, ContainerImage):
            # its name leaves the digest out when there's a tag
            digest = _plain_str(image.digest or "")
            image = ContainerImage.get(image)
        rebuilt = ContainerImage.make(_plain_str(image))
        if rebuilt is None:
            raise UnfurlError(f"not an image name: {image}")
        if digest and not rebuilt.digest:
            rebuilt.digest = digest
        return tracker._lend(tracker.add_image_artifact(rebuilt))

    # --- AnalyzerContext ---

    def analyze_url(
        self,
        url: str,
        analyze: Literal["yes", "no", "save-only", "default"] = "default",
    ) -> Optional[CloudMapRecord]:
        tracker = self.__live()
        found = tracker.analyze_url(_plain_str(url), _ANALYZE[_plain_str(analyze)])
        return tracker._lend(found) if found else None


class ProvenanceTrackingContext(AnalyzerContext):
    """An :py:class:`AnalyzerContext` that records which analyzer applied
    what to each record written through it during an analysis, and undoes
    what that analyzer's earlier analysis of the record applied and this one
    doesn't (see :py:meth:`add_record`)."""

    def __init__(self, context: CloudMapStore) -> None:
        # no cloudmap of its own: `analyze_url` delegates to
        # the store this wraps, which is the one that has it
        super().__init__()
        self.__context = context
        self._sources: List[str] = []
        # one per tracker, shared by every nested block
        self.provenance = Provenance()
        # Each record as it was when first read through this context. Callers
        # modify the records they read before adding them back, so the store
        # can't tell what a write changes -- this can.
        self._snapshots: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._bookkeeping_writes = False
        self._host_sync = False
        # Each record as it was before the host sync or outermost analysis in
        # progress first wrote it, None for one it created: a record written
        # more than once can change and change back.
        self._originals: Dict[Tuple[str, str], Optional[Dict[str, Any]]] = {}
        # what a nested analysis of each url produced, so a repeat request in
        # the same host sync or outermost analysis returns it
        self._nested_analyses: Dict[str, Optional[CloudMapRecord]] = {}
        # likewise the notables of each repository analyzed whole, by the url
        # it's analyzed at: a host sync analyzes a project a blueprint asked for
        self._repository_analyses: Dict[str, List[RepositoryAnalyzer]] = {}
        # where in `_sources` each analysis in progress starts
        self._analysis_starts: List[int] = []
        # the analyzers running, innermost last; None where an analysis starts
        self._analyzers: List[Optional[AnalyzerRef]] = []
        # alongside them, the facade each was given, and the copies lent
        # during its call: by id, with the record each copies and its data
        self._facades: List[Optional[AnalyzerFacade]] = []
        self._lent: List[
            Dict[int, Tuple[CloudMapRecord, CloudMapRecord, Dict[str, Any]]]
        ] = []
        # the records the analysis writes, as they were before it first wrote
        # each (None for one it created), and who wrote each
        self._before: Dict[Tuple[str, str], Optional[Dict[str, Any]]] = {}
        self._writers: Dict[Tuple[str, str], Set[str]] = {}

    # --- Tracking ---

    @contextmanager
    def _bookkeeping(self) -> Generator[None, None, None]:
        """Records added within keep their ``dependent`` mark."""
        previous, self._bookkeeping_writes = self._bookkeeping_writes, True
        try:
            yield
        finally:
            self._bookkeeping_writes = previous

    @contextmanager
    def _syncing_host(self) -> Generator[None, None, None]:
        """Records added within were read from a repository host, so a write
        that changes one sets its ``metadata.discovery.last_changed``, as an
        analysis write does."""
        previous, self._host_sync = self._host_sync, True
        if not previous and not self._sources:
            self._originals = {}
            self._nested_analyses = {}
            self._repository_analyses = {}
        try:
            yield
        finally:
            self._host_sync = previous

    @contextmanager
    def _tracking_provenance(
        self, source: str, new_analysis: bool = False
    ) -> Generator[Provenance, None, None]:
        """Analyse ``source`` within this block: records added within are
        written as analysis writes.

        Analysis nests -- analyzing a repository analyzes its files, and an
        analyzer can analyze another URL -- so sources are kept on a stack.

        Args:
            source: The URL being analyzed.
            new_analysis: ``source`` starts an analysis of its own rather than
                one more step of the analysis in progress.

        Yields:
            The :py:class:`Provenance` for the analysis in progress, a fresh
            one at the outermost block.
        """
        if not self._sources:
            self.provenance = Provenance()
            self._before = {}
            self._writers = {}
            if not self._host_sync:
                self._originals = {}
                self._nested_analyses = {}
                self._repository_analyses = {}
        if new_analysis:
            self._analysis_starts.append(len(self._sources))
            self._analyzers.append(None)
            self._facades.append(None)
            self._lent.append({})
        self._sources.append(source)
        try:
            yield self.provenance
        finally:
            self._sources.pop()
            if new_analysis:
                self._analysis_starts.pop()
                self._analyzers.pop()
                self._facades.pop()
                self._lent.pop()

    @contextmanager
    def _tracking_analyzer(
        self, ref: AnalyzerRef
    ) -> Generator[AnalyzerFacade, None, None]:
        """Record what's written within this block as the analyzer ``ref``'s,
        and yield the context to give it, which works until the block ends."""
        facade = AnalyzerFacade(self, ref)
        if not self._sources and not self._facades:
            # a call outside any analysis, such as a host sync's
            self._before = {}
            self._writers = {}
        self._analyzers.append(ref)
        self._facades.append(facade)
        self._lent.append({})
        try:
            yield facade
        finally:
            self._analyzers.pop()
            self._facades.pop()
            self._lent.pop()

    def _running(self, facade: AnalyzerFacade) -> bool:
        """Whether ``facade`` is the one the innermost analyzer call was given."""
        return bool(self._facades) and self._facades[-1] is facade

    def _lend(self, record: R) -> R:
        """A copy of ``record`` for the analyzer in effect, which
        :py:meth:`_accept` writes back onto ``record``."""
        lent = copy.deepcopy(record)
        self._lent[-1][id(lent)] = (lent, record, _data(lent))
        identity = record_identity(record)
        # what the write that follows compares with
        self._snapshots.setdefault(identity, record.asdict())
        self._before.setdefault(identity, record.asdict())
        return lent

    @contextmanager
    def _lending(self, record: R) -> Generator[R, None, None]:
        """Lend the analyzer in effect a copy of ``record``, and write the
        fields it changes back onto ``record`` unless the block raises."""
        lent = self._lend(record)
        yield lent
        self._accept(lent)

    def _accept(
        self, record: CloudMapRecord, *, write_back: bool = True
    ) -> CloudMapRecord:
        """The record to store for ``record``, which an analyzer hands over.

        A copy it was lent is written back onto the record it copies, field by
        field, unless not ``write_back``. Anything else is rebuilt from its
        plain data, with the stored record's ``metadata.discovery``: Unfurl
        owns that, so an analyzer can't name its analyses.

        Raises:
            UnfurlError: if ``record`` has a version that would replace
                another record.
        """
        section = section_of(record)
        data = _data(record)
        entry = self._lent[-1].get(id(record)) if self._lent else None
        lent = entry if entry is not None and entry[0] is record else None
        self._check_versions(section, lent[1].key if lent else "", data)
        if lent is not None:
            accepted = lent[1]
            if write_back:
                _written_back(accepted, lent[2], data)
        else:
            metadata = data.get("metadata")
            if isinstance(metadata, dict):
                metadata.pop("discovery", None)
            accepted = _SECTION_TYPES[section](**data)
            _own_discovery(accepted, self.__context.get_record(section, accepted.key))
        for version in getattr(accepted, "versions", {}).values():
            _own_discovery(version, self.__context.get_record(section, version.key))
        return accepted

    def _check_versions(self, section: str, key: str, data: Dict[str, Any]) -> None:
        """Raise if a version in ``data``, the record an analyzer hands over,
        would replace a stored record that isn't already a version of it."""
        if "versions" not in data:
            return
        rebuilt = _SECTION_TYPES[section](**data)
        stored = self.__context.get_record(section, key or rebuilt.key)
        own = {v.key for v in getattr(stored, "versions", {}).values()}
        for version in getattr(rebuilt, "versions", {}).values():
            if version.key not in own and self.__context.get_record(
                section, version.key
            ):
                raise UnfurlError(
                    f"an analyzer's version can't replace the record {version.key}"
                )

    def _check_deletable(
        self, record: CloudMapRecord, ref: AnalyzerRef, merge: bool = True
    ) -> None:
        """Raise unless the analyzer ``ref`` may delete the stored ``record``,
        which mustn't have versions. Without ``merge``, that's all. Otherwise,
        if the analysis wrote it, ``ref`` alone must have. A record the
        analysis created must be no more; any other, as it was before the
        analysis, must have ``ref``'s analysis as its only one, and that
        analysis must have applied every one of its fields."""
        if getattr(record, "versions", None):
            # the store deletes each version by its own url
            raise UnfurlError(f"an analyzer can't delete {record.key}: it has versions")
        if not merge:
            return
        identity = record_identity(record)
        refused = UnfurlError(
            f"an analyzer can delete only a record it alone produced, not {record.key}"
        )
        if not ref.identity or self._writers.get(identity, set()) - {ref.identity}:
            raise refused
        if identity in self._before and self._before[identity] is None:
            if self._writers.get(identity) != {ref.identity}:
                raise refused
            return
        before = self._before.get(identity) or record.asdict()
        applied = _applied(before)
        if set(applied) != {ref.key}:
            raise refused
        own = {applied_pointer(item) for item in applied[ref.key]}
        if not own.issuperset(field_pointers(before)):
            raise refused

    def _analyzed(self, *urls: str) -> None:
        """Note that the analysis in progress analyzed ``urls``, and its own
        url if given none, or one with the same revision and file: a host may
        key the repository under another url."""
        self.provenance.analyzed.update(urls)
        if self._analysis_starts:
            source = self._sources[self._analysis_starts[-1]]
            fragment = split_url_fragment(source)[1]
            if not urls or any(split_url_fragment(u)[1] == fragment for u in urls):
                self.provenance.analyzed.add(source)

    @property
    def _claimant(self) -> AnalyzerRef:
        """The analyzer whose analysis the writes now are: Unfurl, outside an
        analyzer of the analysis in progress."""
        ref = self._analyzers[-1] if self._analyzers else None
        return ref or unfurl_ref()

    @property
    def analyzing(self) -> bool:
        """Whether an analysis is in progress."""
        return bool(self._sources)

    def _read(self, record: Optional[CloudMapRecord]) -> None:
        """Note that ``record`` was looked up: this is how it was before
        whoever looked it up changes it."""
        if record is not None:
            self._snapshots.setdefault(record_identity(record), record.asdict())

    def _mark_failed(self, ref: Optional[AnalyzerRef] = None) -> None:
        """Note that the analyzer ``ref``, or a step with no analyzer of its
        own, raised, failing the analyzers still running too, or, with none
        running, the whole analysis.
        """
        running = {a.identity for a in self._analyzers if a}
        if ref is None and not running:
            self.provenance.errors += 1
            return
        if ref is not None:
            running.add(ref.identity)
        self.provenance.failed.update(running)

    @staticmethod
    def _analysed(
        record: CloudMapRecord,
        stored: Optional[CloudMapRecord],
        previous: Optional[Dict[str, Any]],
        ref: AnalyzerRef,
        produced_before: bool,
        merge: bool = True,
    ) -> Dict[str, Optional[Dict[str, Any]]]:
        """The record's ``discovery.sources`` once ``ref``'s analysis writes
        ``record`` over ``previous``, merging it in unless it's the ``stored``
        record itself, updated, or not ``merge``: ``previous``'s, in its
        order, then those only ``record`` has, with ``ref``'s analysis merged
        into its entry."""
        kept = _serialized_sources(previous or {})
        own = {
            url: entry
            for url, entry in _serialized_sources(record.asdict()).items()
            if url not in kept
        }
        if previous is None:
            items: List[AppliedKey] = [
                p for p in sorted(field_pointers(record.asdict()))
            ]
            others: Dict[str, Dict[str, Any]] = {}
            keep_empty = False
        elif record is stored or not merge:
            # the analyzer updated the record it retrieved rather than
            # producing a new one, or said not to merge, so its changes are
            # deliberate
            others, items, keep_empty = _take_over(
                previous, record.asdict(), ref, produced_before
            )
        else:
            merged, others, items, keep_empty = _merge_owned(
                previous,
                record.asdict(),
                ref,
                _default_leaves(type(record)),
                produced_before,
            )
            if field_pointers(merged) != field_pointers(record.asdict()):
                _transplant(record, merged)
        others.update({url: e for url, e in own.items() if e is not None})
        if items or keep_empty:
            analysis: Dict[str, Any] = {"applied": items}
            # its last change and type then, until a change now
            for field in ("last_changed", "type"):
                before = (kept.get(ref.key) or {}).get(field)
                if before:
                    analysis[field] = before
            if ref.scopes:
                analysis["scopes"] = {scope: None for scope in ref.scopes}
            others[ref.key] = {**(others.get(ref.key) or {}), **analysis}
        sources: Dict[str, Optional[Dict[str, Any]]] = {}
        for url, entry in {**kept, **own, **others}.items():
            if url in others:
                sources[url] = others[url]
            elif entry is None:
                sources[url] = None
        return sources

    # --- AnalyzerContext methods: ---

    def add_record(
        self,
        record: CloudMapRecord,
        *,
        dependent: Optional[Dependent] = None,
        merge: bool = True,
    ) -> None:
        """Add ``record``, as the analysis of the analyzer in effect if an
        analysis is in progress.

        During analysis the record is merged with the one it replaces by field
        ownership (see ``metadata.discovery.sources``): the analyzer only
        changes the fields its earlier analysis, or a replaced one, applied,
        and undoes those it doesn't write now, unless ``record`` is the stored
        record itself, retrieved and updated, or ``merge`` is False: then
        every change applies. ``merge`` does nothing outside analysis. Any
        other write gives up the ownership of the fields it changes.

        ``metadata.discovery.dependent`` is set here, whatever ``record``
        carries (see :py:meth:`_mark`): during analysis to ``dependent`` if
        the analysis creates the record or it has a mark already, or without
        ``dependent`` to ``"namespace"`` if the repository its key derives
        from is stored. Any :py:meth:`_bookkeeping` write keeps the mark;
        every other write, and the analysis of the record's own URL that was
        asked for, clears it.
        """
        identity = record_identity(record)
        stored = self.__context.get_record(section_of(record), record.key)
        # a record lent before it was ever stored is new
        previous = self._snapshots.get(identity) if stored is not None else None
        if previous is None and stored is not None:
            previous = stored.asdict()
        self._before.setdefault(identity, stored.asdict() if stored else None)
        writer = self._analyzers[-1] if self._analyzers else None
        self._writers.setdefault(identity, set()).add(
            writer.identity if writer else UNFURL_REPOSITORY
        )
        ref = self._claimant
        if self._sources:
            # an untracked record the url being analyzed names is the analysis's
            produced_before = source_names_record(self._sources[-1], record.key)
            _set_sources(
                record,
                self._analysed(
                    record, stored, previous, ref, produced_before, merge
                ),
            )
        elif previous is not None:
            data = record.asdict()
            stripped = strip_applied(previous, data)
            if stripped is not data:
                _set_sources(record, _serialized_sources(stripped))
        if self._sources or self._host_sync:
            original = self._originals.setdefault(identity, previous)
            content = field_pointers(record.asdict())
            if original is None or field_pointers(original) != content:
                if previous is None or field_pointers(previous) != content:
                    _set_last_changed(record, ref)
            else:
                _restore_last_changed(record, original)
        _set_dependent(record, self._mark(record, previous, dependent))
        self._snapshots[identity] = record.asdict()
        self.__context.add_record(record)

    def _mark(
        self,
        record: CloudMapRecord,
        previous: Optional[Dict[str, Any]],
        dependent: Optional[Dependent],
    ) -> Optional[Dependent]:
        """The ``dependent`` mark :py:meth:`add_record` gives ``record``,
        which was ``previous``."""
        if self._sources and source_names_record(self._sources[0], record.key):
            # what a person or the host asked for by name
            return None
        if self._bookkeeping_writes:
            return _dependent(previous)
        if not self._sources:
            # a person or the host speaks for the record now
            return None
        if previous is not None and not _dependent(previous):
            # can't mark a record a person added
            return None
        if dependent is not None:
            return dependent
        if self._namespace_stored(section_of(record), record.key):
            return "namespace"
        return None

    def _namespace_stored(self, section: str, key: str) -> bool:
        """Whether the repository the record keyed ``key`` in ``section``
        derives from (:py:func:`namespace_repository`) is in the store, or
        a mirror of it is."""
        repository = namespace_repository(section, key)
        if not repository:
            return False
        if self.__context.get_repository(repository) is not None:
            return True
        return any(
            found.mirror_of and canonical_source(found.mirror_of)[0] == repository
            for found in self.__context.find_repositories()
        )

    def delete_record(self, record: CloudMapRecord, *, merge: bool = True) -> None:
        self._snapshots.pop(record_identity(record), None)
        self.__context.delete_record(record)

    def analyze_url(
        self,
        url: str,
        analyze: Literal["yes", "no", "save-only", "default"] = "default",
    ) -> Optional[CloudMapRecord]:
        return self.__context.analyze_url(url, analyze)

    # --- Look up records (snapshotting whatever is found) ---

    def get_record(self, section: str, key: str) -> Optional[CloudMapRecord]:
        return self.__context.get_record(section, key)

    def get_repository(self, r: Union[str, Repository]) -> Optional[Repository]:
        found = self.__context.get_repository(r)
        self._read(found)
        return found

    def get_artifact(self, url: str) -> Optional[Artifact]:
        found = self.__context.get_artifact(url)
        self._read(found)
        return found

    def get_service(self, url: str) -> Optional[Service]:
        found = self.__context.get_service(url)
        self._read(found)
        return found

    def get_component(self, url: str) -> Optional[Component]:
        found = self.__context.get_component(url)
        self._read(found)
        return found

    def get_instantiation(self, url: str) -> Optional[Instantiation]:
        found = self.__context.get_instantiation(url)
        self._read(found)
        return found

    def get_type(self, name: str) -> Optional[CloudType]:
        found = self.__context.get_type(name)
        self._read(found)
        return found

    # --- Iterate records ---

    def find_repositories(self) -> Iterable[Repository]:
        return self.__context.find_repositories()

    def find_artifacts(self, type: str = "") -> Iterable[Artifact]:
        return self.__context.find_artifacts(type)

    def find_services(self, type: str = "") -> Iterable[Service]:
        return self.__context.find_services(type)

    def find_components(self, type: str = "") -> Iterable[Component]:
        return self.__context.find_components(type)

    def find_instantiations(self, type: str = "") -> Iterable[Instantiation]:
        return self.__context.find_instantiations(type)

    def find_types(self) -> Iterable[CloudType]:
        return self.__context.find_types()

    def search(
        self,
        kind: str = "",
        types: Sequence[str] = (),
        filter: Sequence[str] = (),
        exists: Sequence[str] = (),
        any: Sequence[str] = (),
        text: str = "",
        limit: Optional[int] = None,
        key: str = "",
    ) -> Iterator[CloudMapRecord]:
        for record in self.__context.search(
            kind, types, filter, exists, any, text, limit, key
        ):
            self._read(record)
            yield record

    # --- Pass-throughs ---

    @property
    def logger(self) -> AnalyzerLogger:
        # a facade, not the store's logger: see `AnalyzerLogFacade`. Built per
        # access rather than cached, so it can't go stale if the store's logger
        # is replaced.
        return AnalyzerLogFacade(cast(UnfurlLogger, self.__context.logger))

    @logger.setter
    def logger(self, value: UnfurlLogger) -> None:
        self.__context.logger = value

    @property
    def do_analysis(self) -> bool:
        # read through rather than snapshot: analysis can turn it off partway
        # (a url naming one file shouldn't analyze the whole repository)
        return self.__context.do_analysis

    @do_analysis.setter
    def do_analysis(self, value: bool) -> None:
        self.__context.do_analysis = value
