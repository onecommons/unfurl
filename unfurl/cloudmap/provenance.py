# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""Provenance: which URL a cloud map record came from.

Analyzers produce records from a URL or from a file in a repository. Recording
that URL on each record is what lets a later run tell what a given source
contributed, and so notice when it stops contributing something -- see
:py:meth:`~unfurl.cloudmap.CloudMap.analyze_url`.

:py:class:`ProvenanceTrackingContext` wraps the :py:class:`AnalyzerContext`
analyzers are given and does that bookkeeping for them, so no analyzer has to
opt in.

Provenance is stored in the schema's existing ``metadata.discovery.sources``
field, alongside the URLs consulted for a record's metadata. Hence the split in
naming here: the tracking machinery is named for the concept, while anything
reading or writing the document keeps the document's own vocabulary
(:py:func:`~unfurl.tosca_plugins.cloudmap_defs.discovery_sources` and friends).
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
    Callable,
    Dict,
    Generator,
    Iterable,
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
    Artifact,
    ArtifactMappings,
    CloudMapRecord,
    CommonMetadata,
    CloudType,
    Component,
    Discovery,
    EntitySchema,
    TypeRefConstraint,
    TypeRefs,
    Instantiation,
    RECORD_SECTIONS,
    Repository,
    RepositoryAnalyzer,
    Service,
    get_repository_url,
    section_of,
    url_scheme,
)
import git

from .. import __version__
from ..localenv import LocalEnv
from .db import CloudMapStore, extends_children, subtype_closure
from ..repo import GitRepo, normalize_git_url, split_git_url_with_commit, sanitize_url
from ..util import UnfurlError, get_package_digest, is_relative_to, split_url_fragment

if TYPE_CHECKING:
    from ..support import ContainerImage


# Unfurl's repository: with a revision, it names a built-in analyzer, and alone
# it claims the writes no analyzer makes
UNFURL_REPOSITORY = "git://github.com/onecommons/unfurl.git"


def unfurl_revision() -> str:
    """The revision of Unfurl's repository that's running: a release's tag,
    otherwise its commit."""
    version = __version__(True)
    if ".dev" in version or "+" in version or version == "0.0.0":
        return get_package_digest()
    return "v" + version


def _at(revision: str) -> str:
    """Unfurl's repository at ``revision``, or with none if it's unknown."""
    return f"{UNFURL_REPOSITORY}#{revision}" if revision else UNFURL_REPOSITORY


@dataclasses.dataclass(frozen=True)
class AnalyzerRef:
    """An analyzer as a claim names it: the git url of its class, with a
    revision, or "" if its file is in no git repository; and, for an analyzer
    that isn't built in, its version and Unfurl's."""

    url: str
    version: str = ""
    unfurl_version: str = ""

    @property
    def identity(self) -> str:
        """``url`` without its revision."""
        return _identity(self.url)


@functools.lru_cache(maxsize=None)
def _identity(url: str) -> str:
    """The analyzer url ``url`` without its revision."""
    if not url:
        return ""
    repository, path, _revision, _commit = split_git_url_with_commit(url)
    return f"{repository}#:{path}" if path else repository


def unfurl_ref() -> AnalyzerRef:
    """What claims the writes no analyzer makes: Unfurl itself."""
    return AnalyzerRef(_at(unfurl_revision()))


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
    """How a claim names the analyzer ``cls``, whose source is ``file``, by
    default where Python loaded it from."""
    file = os.path.realpath(file) if file else _source_file(cls)
    # the unfurl package: this file is unfurl/cloudmap/provenance.py
    package = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    if file and is_relative_to(file, package):
        path = os.path.relpath(file, os.path.dirname(package))
        repository, revision = UNFURL_REPOSITORY, unfurl_revision()
        return AnalyzerRef(f"{repository}#{revision}:{path}#{cls.__name__}")
    version = str(getattr(cls, "version", "") or "")
    repository, path = _located(file) if file else ("", "")
    url = f"{repository}#:{path}#{cls.__name__}" if repository else ""
    return AnalyzerRef(url, version, __version__(True))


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
    return [url for _, url in metadata.discovery.sources if url]


def _retracted(
    sources: Dict[Tuple[str, str], TypeRefs],
    matches: Callable[[str], bool],
    took_part: Set[str],
    touched_by: Set[str],
    complete: bool,
    claim_types: "_ClaimTypes",
) -> Optional[Dict[Tuple[str, str], TypeRefs]]:
    """``sources`` without the claims, under the urls ``matches``, of the
    analyzers in ``took_part`` that aren't in ``touched_by``. A url those
    claims leave with none goes unless ``touched_by`` names any analyzer; a url
    no analyzer is named under goes only if, too, the run was ``complete``.
    None if that changes nothing.

    The ``applied`` entries of the urls it removes are left dormant: only their
    own source reads them.
    """
    kept: Dict[Tuple[str, str], TypeRefs] = {}
    changed = False
    for key, refs in sources.items():
        if not matches(key[1]):
            kept[key] = refs
            continue
        types = dict(refs.types)
        was_named = still_named = edited = False
        for name in claim_types.keys(refs):
            claim: TypeRefConstraint = types[name] or {}
            named = claim.get("instantiated_by") or {}
            if not named:
                continue
            was_named = True
            left = {
                url: value
                for url, value in named.items()
                if _identity(url) not in took_part or _identity(url) in touched_by
            }
            still_named = still_named or bool(left)
            if len(left) == len(named):
                continue
            edited = True
            if left:
                retained = claim.copy()
                retained["instantiated_by"] = left
                types[name] = retained
            else:
                del types[name]
        if not touched_by and not still_named and (was_named or complete):
            changed = True
        elif edited:
            # a url left with no claim stays while the record is in use
            changed = True
            kept[key] = TypeRefs(types)
            kept[key].metadata = refs.metadata
        else:
            kept[key] = refs
    return kept if changed else None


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
    "/", as ``metadata.discovery.applied`` names them: every value that isn't a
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


def _related(pointer: str, pointers: Iterable[str]) -> bool:
    """Is one of ``pointers`` ``pointer`` itself, or inside or around it?"""
    return any(
        p == pointer or p.startswith(pointer + "/") or pointer.startswith(p + "/")
        for p in pointers
    )


def _applied(record: Dict[str, Any]) -> Dict[str, List[str]]:
    discovery = (record.get("metadata") or {}).get("discovery") or {}
    return discovery.get("applied") or {}


def _changed(before: Dict[str, Any], after: Dict[str, Any]) -> Set[str]:
    """The pointers added, removed or changed between ``before`` and ``after``."""
    return {
        p
        for p in before.keys() | after.keys()
        if p not in before or p not in after or before[p] != after[p]
    }


def strip_applied(previous: Dict[str, Any], record: Dict[str, Any]) -> Dict[str, Any]:
    """``record`` without the fields it changes from ``previous`` in its
    ``metadata.discovery.applied``, so analysis leaves them alone. The objects
    on the path are copied rather than modified."""
    applied = _applied(record)
    if not applied:
        return record
    changed = _changed(field_pointers(previous), field_pointers(record))
    # a source left with no fields keeps its entry: a record without
    # `applied` is one analysis has never tracked (see `_merge_owned`)
    remaining = {
        source: [p for p in fields if p not in changed]
        for source, fields in applied.items()
    }
    if remaining == applied:
        return record
    record = dict(record)
    metadata = dict(record["metadata"])
    discovery = dict(metadata["discovery"])
    discovery["applied"] = remaining
    metadata["discovery"] = discovery
    record["metadata"] = metadata
    return record


def _produced(previous: Dict[str, Any], source: str, key: str) -> bool:
    """Whether ``source`` is one of ``previous``'s sources or names the record
    (``key``)."""
    discovery = (previous.get("metadata") or {}).get("discovery") or {}
    return _source_matches_key(source, key) or any(
        url == source
        for _, url in TypeRefs.urls_fromdict(discovery.get("sources") or {})
    )


def _live_applied(previous: Dict[str, Any], key: str) -> Dict[str, List[str]]:
    """The live entries of ``previous``'s ``applied``: those of a source
    :py:func:`_produced` it. The others are dormant, whether a sweep retracted
    their source or a person removed it from ``sources``."""
    return {
        source: fields
        for source, fields in _applied(previous).items()
        if _produced(previous, source, key)
    }


def _dormant_only(previous: Dict[str, Any], key: str) -> Set[str]:
    """The keys of ``previous`` that only dormant ``applied`` entries hold."""
    live = _live_applied(previous, key)
    held = {p for keys in live.values() for p in keys}
    return {
        p
        for source, keys in _applied(previous).items()
        if source not in live
        for p in keys
        if p not in held
    }


def _seen_by(previous: Dict[str, Any], source: str, key: str) -> Dict[str, List[str]]:
    """``previous``'s live ``applied`` entries, and ``source``'s own even if
    it's dormant."""
    seen = _live_applied(previous, key)
    own = _applied(previous).get(source)
    if own is not None:
        seen[source] = own
    return seen


def _ownership(
    previous: Dict[str, Any],
    pointers: Dict[str, Any],
    source: str,
    produced_before: bool,
    key: str,
) -> Tuple[Set[str], Set[str]]:
    """The keys of ``previous`` (whose leaves are ``pointers``) that ``source``
    applied, and those any source applied, a dormant entry counting only for
    its own source. A record with no such entry counts as applied entirely by
    ``source`` if it ``produced_before``."""
    applied = _seen_by(previous, source, key)
    if applied:
        owned = set(applied.get(source, []))
        return owned, {p for keys in applied.values() for p in keys}
    return (set(pointers) if produced_before else set()), set()


def _claims(
    previous: Dict[str, Any], source: str, written: List[str], key: str
) -> bool:
    """Whether ``source`` gets an ``applied`` entry for writing ``written``:
    an empty one only if it had one, or keeps ``previous`` from reading as
    never tracked, which a record with only dormant entries does."""
    applied = _seen_by(previous, source, key)
    return bool(written) or source in applied or not applied


def _take_over(
    previous: Dict[str, Any],
    record: Dict[str, Any],
    source: str,
    produced_before: bool,
    key: str,
) -> Dict[str, List[str]]:
    """The ``applied`` lists after ``source`` writes ``record`` over
    ``previous`` unmerged: it applied the keys it changed along with the ones
    it had, and the other live sources lose the keys it changed. Dormant
    entries stay as they are."""
    old, new = field_pointers(previous), field_pointers(record)
    changed = _changed(old, new)
    owned, _ = _ownership(previous, old, source, produced_before, key)
    live = _live_applied(previous, key)
    applied = {
        s: [p for p in keys if p not in changed] if s in live else keys
        for s, keys in _applied(previous).items()
        if s != source
    }
    written = sorted((owned & new.keys()) | (changed & new.keys()))
    if _claims(previous, source, written, key):
        applied[source] = written
    return applied


def _merge_owned(
    previous: Dict[str, Any],
    incoming: Dict[str, Any],
    source: str,
    defaults: Dict[str, Any],
    produced_before: bool,
    key: str,
) -> Tuple[Dict[str, Any], List[str]]:
    """Merge what analyzing ``source`` produced into the record as it was.

    ``source`` can add keys the record doesn't have, but can only update or
    delete keys it applied last time, or keys no live source has applied that
    still have their default value (``defaults``); any other key keeps its
    value. If ``source`` produced the record (``produced_before``), it can
    also update the keys only dormant entries hold, and owns those it writes,
    even unchanged. A record with no live ``applied`` entry -- one written
    before it was kept, or whose sources were all retracted -- counts as
    applied entirely by ``source`` if ``source`` produced it.

    Returns:
        The merged record (without ``metadata.discovery``) and the keys
        ``source`` wrote.
    """
    old, new = field_pointers(previous), field_pointers(incoming)
    owned, claimed = _ownership(previous, old, source, produced_before, key)
    # what only dormant entries hold: ``source`` overwrites it, in any shape,
    # and otherwise it stays
    taken = _dormant_only(previous, key) & old.keys() if produced_before else set()

    def changeable(pointer: str) -> bool:
        return (
            pointer in owned
            or pointer in taken
            or (
                pointer not in claimed
                and pointer in defaults
                and old[pointer] == defaults[pointer]
            )
        )

    merged = {p: value for p, value in old.items() if not changeable(p)}
    written: List[str] = []
    for pointer, value in new.items():
        if pointer in old:
            if not changeable(pointer):
                continue
        elif _related(pointer, merged):
            continue  # it would replace or go inside a key that's kept
        merged[pointer] = value
        written.append(pointer)
    for pointer in old:
        if pointer in taken and not _related(pointer, written):
            merged[pointer] = old[pointer]
    return _assemble(merged), sorted(written)


def _dependent(record: Optional[Dict[str, Any]]) -> bool:
    """The ``metadata.discovery.dependent`` of the serialized ``record``."""
    discovery = ((record or {}).get("metadata") or {}).get("discovery") or {}
    return bool(discovery.get("dependent"))


def _set_dependent(record: "CloudMapRecord", dependent: bool) -> None:
    metadata = getattr(record, "metadata", None)
    if not isinstance(metadata, CommonMetadata):
        return
    if metadata.discovery is None:
        if not dependent:
            return
        metadata.discovery = Discovery()
    metadata.discovery.dependent = dependent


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


def _set_applied(record: "CloudMapRecord", applied: Dict[str, List[str]]) -> None:
    metadata = getattr(record, "metadata", None)
    if not isinstance(metadata, CommonMetadata):
        return
    if metadata.discovery is None:
        if not applied:
            return
        metadata.discovery = Discovery()
    metadata.discovery.applied = applied


def _now() -> str:
    """The current time in UTC, as RFC 3339."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _set_last_changed(record: "CloudMapRecord", sources: Sequence[str]) -> None:
    """Set ``metadata.discovery.last_changed`` to now, and the ``last_changed``
    of each of ``sources`` the record has."""
    metadata = getattr(record, "metadata", None)
    if not isinstance(metadata, CommonMetadata):
        return
    if metadata.discovery is None:
        metadata.discovery = Discovery()
    now = _now()
    metadata.discovery.last_changed = now
    for url in sources:
        if ("", url) not in metadata.discovery.sources:
            continue
        refs = metadata.discovery.sources[("", url)]
        if refs is None:
            refs = metadata.discovery.sources[("", url)] = TypeRefs()
        refs.metadata["last_changed"] = now


def _restore_last_changed(record: "CloudMapRecord", original: Dict[str, Any]) -> None:
    """Give ``record`` the ``last_changed`` stamps of the serialized
    ``original``, the record and each of its sources."""
    discovery = getattr(getattr(record, "metadata", None), "discovery", None)
    if discovery is None:
        return
    found = (original.get("metadata") or {}).get("discovery") or {}
    discovery.last_changed = found.get("last_changed", "")
    stamped = found.get("sources") or {}
    for (label, url), refs in discovery.sources.items():
        if label or refs is None:
            continue
        before = ((stamped.get(url) or {}).get("metadata") or {}).get("last_changed")
        if before:
            refs.metadata["last_changed"] = before
        else:
            refs.metadata.pop("last_changed", None)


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


def _canonical(url: str) -> Tuple[str, str]:
    """``url``'s repository, in the form a repository record is keyed by, and
    its path in the repository."""
    repo_url, file_path, revision, commit = split_git_url_with_commit(url)
    repo = get_repository_url(repo_url)
    if repo.startswith("git://") and not repo.endswith(".git"):
        # repository keys carry the suffix but references often omit it
        repo += ".git"
    return repo, file_path


def _source_matches_key(source: str, key: str) -> bool:
    if source == key:
        return True
    # a type's name isn't a url: read as one, ``App@host/org/repo`` would
    # name the repository its package is in
    if not url_scheme(key):
        return False
    # Comparing the strings isn't enough: a record is keyed by the canonical
    # form of its URL, so analyzing ``https://host/repo.git#:f`` yields an
    # artifact keyed ``git://host/repo.git#:f``.
    source_parts = _canonical(source)
    record_parts = _canonical(key)
    if source_parts == record_parts:
        return True
    # the record key is the repository that the source is in
    return (
        source_parts[0] == record_parts[0]
        and not record_parts[1]
        and bool(source_parts[1])
    )


def _repository_of(source: str) -> List[str]:
    """The repository ``source`` names a file in, as the URL an analysis of the
    repository records -- ``repo`` for ``repo#:path``, ``repo#branch`` for
    ``repo#branch:path`` -- or none."""
    base, sep, fragment = source.partition("#")
    revision, colon, path = fragment.partition(":")
    if not source.startswith("git:") or not sep or not colon or not path:
        return []
    return [f"{base}#{revision}" if revision else base]


def record_discovery_source(
    record: "CloudMapRecord",
    sources: Union[str, Sequence[str]],
    previous: Optional["CloudMapRecord"] = None,
) -> None:
    """Record ``sources`` as URLs this record was discovered from.

    Adds to ``record.metadata.discovery.sources``, creating the
    :class:`Discovery` when the record has none. Existing sources are preserved:
    a record can be discovered from several places, and
    :py:meth:`unfurl.cloudmap.CloudMap.analyze_url` retracts only the URL that
    stopped producing it.

    Idempotent -- re-analyzing the same URL doesn't duplicate the entry.

    Args:
        record: The record to stamp. Its ``metadata`` is always present (each
            record's ``__post_init__`` coerces it to the right subclass), but
            ``metadata.discovery`` may be ``None``.
        sources: The URLs of the analysis in progress, outermost first. A
            repository's files are analyzed as part of analyzing the
            repository, and both are recorded, so replacing either the file
            a record came from or the repository that file is in retracts
            it. Each must be a valid URL:
            :py:meth:`Discovery.__post_init__` validates them.
        previous: The record being replaced, if any. Its sources are merged in
            so provenance survives a rebuild -- analyzers that construct a
            record from scratch (e.g. :py:func:`unfurl.cloudmap.oci.create_oci_artifact`,
            which assigns a fresh ``Discovery``) would otherwise drop the URLs
            that other analyzers had contributed.

    A file in a repository is recorded with its repository, as an analysis
    of the repository records it, so replacing either URL finds the record.
    """
    if isinstance(sources, str):
        sources = [sources]
    incoming = _source_refs(previous) if previous is not None else {}
    # only add a source if its different from the record's key
    for url in _expanded(sources, record.key):
        incoming.setdefault(url, TypeRefs())
    existing = discovery_sources(record)
    new = {url: refs for url, refs in incoming.items() if url not in existing}
    if not new:
        return  # nothing to record; don't add an empty `discovery` block
    metadata = record.metadata  # type: ignore[attr-defined]
    if metadata.discovery is None:
        metadata.discovery = Discovery()
    for url, refs in new.items():
        metadata.discovery.sources[("", url)] = refs


def _expanded(sources: Union[str, Sequence[str]], key: str) -> List[str]:
    """``sources``, each a file's preceded by its repository's, but those that
    name the record keyed ``key``."""
    if isinstance(sources, str):
        sources = [sources]
    return [
        s
        for source in sources
        for s in (*_repository_of(source), source)
        if not _source_matches_key(s, key)
    ]


def _source_refs(record: Optional["CloudMapRecord"]) -> Dict[str, TypeRefs]:
    """The type references (claims) under each of ``record``'s source urls."""
    discovery = getattr(getattr(record, "metadata", None), "discovery", None)
    if discovery is None:
        return {}
    return {url: refs for (_, url), refs in discovery.sources.items() if url}


class _ClaimTypes:
    """The types a claim can be under: ``CloudMapAnalyzer`` and each type in
    ``store`` that extends it, looked up the first time another type needs
    checking, and again after :py:meth:`forget`."""

    def __init__(self, store: CloudMapStore) -> None:
        self._store = store
        self._names: Optional[Set[str]] = None

    def __contains__(self, name: str) -> bool:
        if name == EntitySchema.CloudMapAnalyzer:
            return True
        if self._names is None:
            types = {t.name: t for t in self._store.find_types()}
            self._names = subtype_closure(
                extends_children(types), EntitySchema.CloudMapAnalyzer
            )
        return name in self._names

    def forget(self) -> None:
        """Look the types up again when next needed."""
        self._names = None

    def keys(self, refs: Optional[TypeRefs]) -> List[str]:
        """The types ``refs`` holds claims under."""
        return [name for name in refs.types if name in self] if refs else []


def _claim_key(
    types: Dict[str, Optional[TypeRefConstraint]], keys: List[str], ref: AnalyzerRef
) -> str:
    """The type of the claim among ``types`` to update for ``ref``: the one
    that names it, else ``CloudMapAnalyzer``'s, else the first of ``keys``."""
    for key in keys:
        claim: TypeRefConstraint = types.get(key) or {}
        named = claim.get("instantiated_by") or {}
        if any(AnalyzerRef(url).identity == ref.identity for url in named):
            return key
    if keys and EntitySchema.CloudMapAnalyzer not in keys:
        return keys[0]
    return EntitySchema.CloudMapAnalyzer


def _claimed(
    before: Optional[TypeRefs],
    ref: AnalyzerRef,
    changed: bool,
    claim_types: _ClaimTypes,
) -> TypeRefs:
    """A source url's claims, from its type references ``before``, once ``ref``
    has produced the record from it, changing it or not: the claim
    :py:func:`_claim_key` picks updated, the others as they are. A change
    replaces ``ref``'s entry, under any revision, and sets ``version`` and
    ``properties`` to ``ref``'s."""
    keys = claim_types.keys(before)
    key = _claim_key(before.types if before else {}, keys, ref)
    prior: TypeRefConstraint = (before.types.get(key) if before else None) or {}
    named = dict(prior.get("instantiated_by") or {})
    listed = [url for url in named if AnalyzerRef(url).identity == ref.identity]
    if before is not None and not changed:
        # Unfurl's own rewrites, and an analyzer no url names, add nothing
        if listed or ref.identity in ("", UNFURL_REPOSITORY):
            return before
    if changed:
        for url in listed:
            del named[url]
    if ref.url and (changed or not listed):
        named[ref.url] = None
    claim: TypeRefConstraint = {}
    if changed or before is None:
        if ref.version:
            claim["version"] = ref.version
        properties = {
            k: v
            for k, v in (prior.get("properties") or {}).items()
            if k != "unfurl_version"
        }
        if ref.unfurl_version:
            properties["unfurl_version"] = ref.unfurl_version
        if properties:
            claim["properties"] = properties
    else:
        if "version" in prior:
            claim["version"] = prior["version"]
        if "properties" in prior:
            claim["properties"] = prior["properties"]
    if named:
        claim["instantiated_by"] = named
    claims = {k: before.types[k] for k in keys if k != key} if before else {}
    claims[key] = claim or None
    return TypeRefs(claims)


def _set_claims(
    record: "CloudMapRecord",
    stored: Optional["CloudMapRecord"],
    urls: List[str],
    ref: AnalyzerRef,
    changed: bool,
    claim_types: _ClaimTypes,
) -> None:
    """Set the claims under ``record``'s source urls: ``ref``'s under ``urls``,
    the stored record's under the rest, whatever claims ``record`` carries.
    Its other type references stay."""
    discovery = getattr(getattr(record, "metadata", None), "discovery", None)
    if discovery is None:
        return
    before = _source_refs(stored)
    for key, refs in list(discovery.sources.items()):
        url = key[1]
        if url in urls:
            claims: Optional[TypeRefs] = _claimed(
                before.get(url), ref, changed, claim_types
            )
        else:
            claims = before.get(url)
        types = {k: v for k, v in refs.types.items() if k not in claim_types}
        if claims is not None:
            for claim in claim_types.keys(claims):
                types[claim] = claims.types[claim]
        discovery.sources[key] = TypeRefs(types)
        discovery.sources[key].metadata = refs.metadata


def _an_image_or_its_build(record: "CloudMapRecord") -> bool:
    """Whether ``record`` is an OCI image artifact or its build instantiation,
    an attestation, which ``add_image_artifact`` adds as existing on their
    own."""
    if isinstance(record, Artifact):
        return EntitySchema.OCIImage in record.type.types
    if isinstance(record, Instantiation):
        return any(t in record.type.types for t in ArtifactMappings.values())
    return False


def backfill_dependent(store: CloudMapStore) -> int:
    """Mark ``dependent`` each record analysis tracks (one with a live
    ``applied`` entry) that has a live entry with fields from a source that
    doesn't name the record itself, unless the record is a file in a
    repository, or an OCI image or its build instantiation. And drop its
    ``git:`` sources from repositories none of its live entries are in.
    Dormant entries are ignored. Run it once, on a cloud map written before
    this version.

    Writes to ``store`` directly, not through a
    :py:class:`ProvenanceTrackingContext`.

    Returns:
        How many records changed.
    """
    records = list(store.records())
    changed = 0
    for record in records:
        discovery = getattr(getattr(record, "metadata", None), "discovery", None)
        if discovery is None or not discovery.applied:
            continue
        applied = _live_applied(record.asdict(), record.key)
        if not applied:
            continue
        before = discovery.asdict()
        if not discovery.dependent and not _an_image_or_its_build(record):
            # a record's own url names it, as add_record leaves a url asked for
            # by name unmarked, except a file's, which an analysis of its
            # repository usually wrote
            is_file = bool(_canonical(record.key)[1])
            discovery.dependent = any(
                fields and (is_file or not _source_matches_key(source, record.key))
                for source, fields in applied.items()
            )
        own = {_canonical(s)[0] for s in applied if s.startswith("git:")}
        discovery.sources = {
            key: refs
            for key, refs in discovery.sources.items()
            if not key[1].startswith("git:") or _canonical(key[1])[0] in own
        }
        if discovery.asdict() != before:
            store.add_record(record)
            changed += 1
    return changed


class Provenance:
    """What one analysis run produced.

    Attributes:
        touched: The :py:func:`~unfurl.tosca_plugins.cloudmap_defs.record_identity`
            of every record the run added or confirmed is still in use, with
            the :py:attr:`AnalyzerRef.identity` of the analyzer that did.
        analyzers: The identities of the analyzers that took part in the
            outermost analysis.
        failed: The identities of the analyzers that raised, or were running
            when another did: their claims can't be assumed retracted.
        analyzed: The urls the run analyzed: a sweep retracts only what an
            analysis of its url left out.
        errors: How many steps outside every analyzer raised. Non-zero means
            the run is incomplete, so nothing it didn't touch can be assumed
            no longer produced.
    """

    def __init__(self) -> None:
        self.touched: Set[Tuple[Tuple[str, str], str]] = set()
        self.analyzers: Set[str] = set()
        self.failed: Set[str] = set()
        self.analyzed: Set[str] = set()
        self.errors: int = 0

    def __repr__(self) -> str:
        return (
            f"Provenance(touched={len(self.touched)}, analyzers={len(self.analyzers)},"
            f" failed={len(self.failed)}, errors={self.errors})"
        )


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

    def add_record(self, record: CloudMapRecord, *, dependent: bool = True) -> None:
        tracker = self.__live()
        tracker.add_record(tracker._accept(record), dependent=dependent is not False)

    def delete_record(self, record: CloudMapRecord) -> None:
        """Delete the stored record ``record`` names, if this analyzer
        produced it and it isn't a claim type."""
        tracker = self.__live()
        stored = tracker.get_record(section_of(record), _plain_str(record.key))
        if stored is not None:
            tracker._check_deletable(stored, self.__ref)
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
    """An :py:class:`AnalyzerContext` that attributes records to a source URL.

    Wraps the context analyzers would otherwise use and adds two things:

    * records added through it are stamped with the URL being analyzed;
    * records merely *looked up* through it are marked as still in use.

    The second is what makes the bookkeeping invisible to analyzers. They
    routinely skip re-adding a record that already exists -- ``if
    ctx.get_type(name) is None: ...`` -- and a record that is never mentioned
    looks orphaned to :py:meth:`replace_from_source`, which drops the URL from
    its sources until the next run adds it back. Marking on lookup means "I
    checked, it's still needed" is recorded without the analyzer having to say
    so.
    """

    def __init__(self, context: CloudMapStore) -> None:
        # no cloudmap of its own: `analyze_url` delegates to
        # the store this wraps, which is the one that has it
        super().__init__()
        self.__context = context
        # mangled, so a sandboxed analyzer can't reach it
        self.__claim_types = _ClaimTypes(context)
        self._sources: List[str] = []
        # One per tracker, shared by every nested block, so the outermost
        # analysis's sweep sees what a nested one touched: as Unfurl's touch,
        # or the nested analyzer's.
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
        """Records added within keep their ``dependent`` mark, as analysis
        writes do."""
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
        """Also attribute records added within this block to ``source``.

        Analysis nests -- analyzing a repository analyzes its files, and an
        analyzer can analyze another URL -- so sources are kept on a stack and
        :py:meth:`add_record` stamps those of the analysis in progress. A record
        produced while analyzing a repository's file is discovered from that
        file and from the repository, so replacing either one retracts it.
        A record another analysis only reached isn't attributed to it.

        Args:
            source: The URL being analyzed.
            new_analysis: ``source`` starts an analysis of its own rather than
                one more step of the analysis in progress.

        Yields:
            The :py:class:`Provenance` for the analysis in progress. A fresh
            one is started at the outermost block: this tracker outlives any
            single analysis, and carrying `touched` across two of them would
            spare records the later one never confirmed.
        """
        if not self._sources:
            self.provenance = Provenance()
            self.__claim_types.forget()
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
        """Claim what's written within this block for the analyzer ``ref``,
        which takes part unless the block raises, and yield the context to
        give it, which works until the block ends."""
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
        self._took_part(ref)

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
        owns that, so an analyzer can't name sources or claims.

        Raises:
            UnfurlError: if ``record`` is a claim type, or a type that extends
                one, or has a version that would replace another record.
        """
        section = section_of(record)
        data = _data(record)
        if section == "types":
            self._check_not_claim_type(data)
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

    def _check_not_claim_type(self, data: Dict[str, Any]) -> None:
        """Raise if the type ``data`` describes is a claim type or extends
        one: an analyzer can't make a type reference a claim."""
        name, extends = data.get("name"), data.get("extends", [])
        if not (
            isinstance(name, str)
            and isinstance(extends, list)
            and all(isinstance(e, str) for e in extends)
        ):
            raise UnfurlError("a type's extends must be a list of type names")
        claim = [n for n in (name, *extends) if n in self.__claim_types]
        if claim:
            raise UnfurlError(
                f"an analyzer can't define a type that is or extends {claim[0]}"
            )

    def _check_deletable(self, record: CloudMapRecord, ref: AnalyzerRef) -> None:
        """Raise unless the analyzer ``ref`` may delete the stored ``record``,
        which mustn't be a claim type or have versions. If the analysis wrote
        it, ``ref`` alone must have. A record the analysis created must be no
        more; any other, as it was before the analysis, must be ``dependent``
        and claimed by ``ref`` alone."""
        if isinstance(record, CloudType) and record.name in self.__claim_types:
            raise UnfurlError(f"an analyzer can't delete the claim type {record.name}")
        if getattr(record, "versions", None):
            # the store deletes each version by its own url
            raise UnfurlError(f"an analyzer can't delete {record.key}: it has versions")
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
        if not _dependent(before) or self._claimants(before) != {ref.identity}:
            raise refused

    def _claimants(self, record: Dict[str, Any]) -> Set[str]:
        """The identities of the analyzers the claims in the serialized
        ``record`` name, with "" for a source url or claim that names none."""
        discovery = (record.get("metadata") or {}).get("discovery") or {}
        claimants: Set[str] = set()
        for types in (discovery.get("sources") or {}).values():
            refs = TypeRefs(types or {})
            names = self.__claim_types.keys(refs)
            if not names:
                claimants.add("")
            for name in names:
                claim: TypeRefConstraint = refs.types[name] or {}
                claimants.update(
                    _identity(url) for url in claim.get("instantiated_by") or {""}
                )
        return claimants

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

    def _took_part(self, ref: AnalyzerRef) -> None:
        """Count ``ref`` as taking part in the outermost analysis."""
        # only the outermost analysis sweeps
        if self._sources and len(self._analysis_starts) <= 1:
            self.provenance.analyzers.add(ref.identity)

    @property
    def _claimant(self) -> AnalyzerRef:
        """The analyzer whose claims the writes now make: Unfurl, outside an
        analyzer of the analysis in progress."""
        ref = self._analyzers[-1] if self._analyzers else None
        return ref or unfurl_ref()

    @property
    def analyzing(self) -> bool:
        """Whether an analysis is in progress."""
        return bool(self._sources)

    def _mark_seen(self, record: Optional[CloudMapRecord]) -> None:
        """Note that ``record`` is still in use by the analyzer in effect."""
        if record is not None:
            ref = self._analyzers[-1] if self._analyzers else None
            analyzer = ref.identity if ref else UNFURL_REPOSITORY
            self.provenance.touched.add((record_identity(record), analyzer))

    def _read(self, record: Optional[CloudMapRecord]) -> None:
        """Note that ``record`` was looked up: it's still in use, and this is
        how it was before whoever looked it up changes it."""
        if record is not None:
            self._mark_seen(record)
            self._snapshots.setdefault(record_identity(record), record.asdict())

    def _mark_failed(self, ref: Optional[AnalyzerRef] = None) -> None:
        """Note that the analyzer ``ref``, or a step with no analyzer of its
        own, raised, failing the analyzers still running too, or, with none
        running, the whole analysis.

        Analyzer errors are caught and logged rather than propagated, so
        without this a failed analyzer would look like it produced nothing and
        :py:meth:`replace_from_source` would retract its claims.
        """
        running = {a.identity for a in self._analyzers if a}
        if ref is None and not running:
            self.provenance.errors += 1
            return
        if ref is not None:
            running.add(ref.identity)
        self.provenance.failed.update(running)

    # --- AnalyzerContext methods: ---

    def add_record(self, record: CloudMapRecord, *, dependent: bool = True) -> None:
        """Add ``record``, attributing it to the URLs of the analysis in progress.

        During analysis the record is merged with the one it replaces by field
        ownership (see ``metadata.discovery.applied``): the innermost source
        being analyzed only overwrites the fields it wrote last time, unless
        ``record`` is the stored record itself, retrieved and updated. Any other
        write gives up the ownership of the fields it changes.

        ``metadata.discovery.dependent`` is set here, whatever ``record``
        carries: set when analysis creates the record, kept by any other
        analysis write or :py:meth:`_bookkeeping` write, and cleared by every
        other write, by a write with ``dependent=False`` and by the analysis of
        the record's own URL that was asked for.
        """
        identity = record_identity(record)
        stored = self.__context.get_record(section_of(record), record.key)
        previous = self._snapshots.get(identity)
        if previous is None and stored is not None:
            previous = stored.asdict()
        self._before.setdefault(identity, stored.asdict() if stored else None)
        writer = self._analyzers[-1] if self._analyzers else None
        self._writers.setdefault(identity, set()).add(
            writer.identity if writer else UNFURL_REPOSITORY
        )
        sources: List[str] = []
        if self._sources:
            # the url being analyzed, which can be the record's own
            source = self._sources[-1]
            if previous is None:
                applied = {source: sorted(field_pointers(record.asdict()))}
            else:
                incoming = record.asdict()
                produced_before = _produced(previous, source, record.key)
                if record is stored:
                    # the analyzer updated the record it retrieved rather than
                    # producing a new one, so its changes are deliberate
                    applied = _take_over(
                        previous, incoming, source, produced_before, record.key
                    )
                else:
                    merged, written = _merge_owned(
                        previous,
                        incoming,
                        source,
                        _default_leaves(type(record)),
                        produced_before,
                        record.key,
                    )
                    if field_pointers(merged) != field_pointers(incoming):
                        _transplant(record, merged)
                    applied = {
                        s: fields
                        for s, fields in _applied(previous).items()
                        if s != source
                    }
                    if _claims(previous, source, written, record.key):
                        applied[source] = written
            innermost = self._sources[
                self._analysis_starts[-1] if self._analysis_starts else 0 :
            ]
            record_discovery_source(
                record,
                innermost,
                # Analyzers may rebuild a record from scratch; merge the
                # sources of the one being replaced so other analyzers'
                # provenance isn't dropped.
                previous=stored,
            )
            changed = previous is None or field_pointers(previous) != field_pointers(
                record.asdict()
            )
            sources = _expanded(innermost, record.key)
            _set_claims(
                record,
                stored,
                sources,
                self._claimant,
                changed,
                self.__claim_types,
            )
            _set_applied(record, applied)
        elif previous is not None:
            data = record.asdict()
            stripped = strip_applied(previous, data)
            if stripped is not data:
                _set_applied(record, _applied(stripped))
        if self._sources or self._host_sync:
            original = self._originals.setdefault(identity, previous)
            content = field_pointers(record.asdict())
            if original is None or field_pointers(original) != content:
                if previous is None or field_pointers(previous) != content:
                    _set_last_changed(record, sources)
            else:
                _restore_last_changed(record, original)
        if not dependent or (
            self._sources and _source_matches_key(self._sources[0], record.key)
        ):
            # exists on its own, or what a person or the host asked for by name
            marked = False
        elif self._sources and previous is None:
            marked = True
        elif self._sources or self._bookkeeping_writes:
            marked = _dependent(previous)
        else:
            # a person or the host speaks for the record now
            marked = False
        _set_dependent(record, marked)
        self._mark_seen(record)
        self._snapshots[identity] = record.asdict()
        self.__context.add_record(record)
        if isinstance(record, CloudType):
            self.__claim_types.forget()

    def delete_record(self, record: CloudMapRecord) -> None:
        self._snapshots.pop(record_identity(record), None)
        self.__context.delete_record(record)

    def analyze_url(
        self,
        url: str,
        analyze: Literal["yes", "no", "save-only", "default"] = "default",
    ) -> Optional[CloudMapRecord]:
        return self.__context.analyze_url(url, analyze)

    # --- Look up records (marking whatever is found as still in use) ---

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

    # --- Retract a source from records it no longer produces ---

    @staticmethod
    def matches_source(source: str, url: str) -> bool:
        """Was ``source`` contributed by analyzing ``url``?

        Exact matches, plus the artifacts of a repository's own files:
        analyzing ``git://host/repo.git`` runs the file analyzers, and those
        records are attributed to ``git://host/repo.git#:<path>`` -- or, for a
        branch, analyzing ``git://host/repo.git#<branch>`` attributes them to
        ``git://host/repo.git#<branch>:<path>``. Without the prefix a
        repository-level replace would never retract the records for files
        that have since been deleted.
        """
        if source == url or source.startswith(url + "#:"):
            return True
        # likewise the files of a branch: ``repo#branch`` -> ``repo#branch:<path>``
        revision = url.partition("#")[2]
        return bool(revision) and ":" not in revision and source.startswith(url + ":")

    def find_by_source(self, url: str) -> Dict[Tuple[str, str], CloudMapRecord]:
        return self.__context.find_by_source(url)

    def replace_from_source(self, url: str, provenance: Provenance) -> None:
        """Retract what ``url`` no longer produces: from each record found
        under it, the claim of each analyzer that took part without raising but
        didn't touch the record, and the url once no claim is left and nothing
        touched the record. A url no analyzer is named under goes if nothing
        failed and nothing touched the record.

        Skipped when a step outside every analyzer failed, the run didn't
        analyze ``url``, or it touched no record.
        """
        if provenance.errors:
            self.logger.warning(
                "not replacing records discovered from %s: %s step(s) outside"
                " any analyzer failed",
                sanitize_url(url),
                provenance.errors,
            )
            return
        if not any(self.matches_source(url, done) for done in provenance.analyzed):
            self.logger.warning(
                "not replacing records discovered from %s: it wasn't analyzed",
                sanitize_url(url),
            )
            return
        if not provenance.touched:
            self.logger.warning(
                "not replacing records discovered from %s: it produced no records",
                sanitize_url(url),
            )
            return
        took_part = provenance.analyzers - provenance.failed
        touched_by: Dict[Tuple[str, str], Set[str]] = {}
        for touched, analyzer in provenance.touched:
            touched_by.setdefault(touched, set()).add(analyzer)

        def matches(source: str) -> bool:
            # Symmetric, unlike find_by_source's exact match: a record analyzing
            # `repo#:file.yaml` produced carries `repo` too, and that
            # claim was made by this same analysis, so replacing the file
            # retracts it as well. A record another file also produces keeps
            # its own `repo#:other.yaml`, so it still survives.
            return self.matches_source(source, url) or self.matches_source(url, source)

        for identity, record in self.find_by_source(url).items():
            discovery = getattr(getattr(record, "metadata", None), "discovery", None)
            if discovery is None:
                continue
            sources = _retracted(
                discovery.sources,
                matches,
                took_part,
                touched_by.get(identity, set()),
                not provenance.failed,
                self.__claim_types,
            )
            if sources is None:
                continue
            discovery.sources = sources
            # straight to the store: a store that sends only what's written
            # to it (CloudMapProxy) would miss the change made in place, and
            # this context's add_record would read it as a person's write
            self.__context.add_record(record)
            # what this context's next write compares with
            self._snapshots[identity] = record.asdict()
            self.logger.verbose(
                "%s %s: retracted what %s no longer produces",
                identity[0],
                identity[1],
                sanitize_url(url),
            )
