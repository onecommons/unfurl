# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""Orphaned record removal: removing the records marked
``metadata.discovery.dependent`` that nothing keeps: a record marked
``"owners"`` while a chain of owners reaches it from a record without a
mark, one marked ``"namespace"`` while the repository its key derives from
is kept."""

from collections import deque
from typing import Deque, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from ..logs import getLogger
from ..tosca_plugins.cloudmap_defs import (
    Artifact,
    CloudMapRecord,
    CloudType,
    CommonMetadata,
    Component,
    Dependent,
    Instantiation,
    Repository,
    Service,
    TypedUrls,
    canonical_source,
    section_of,
)
from .db import CloudMapDB, CloudMapStore
from .provenance import derived_key, namespace_repository, record_identity

logger = getLogger("unfurl")

Identity = Tuple[str, str]
Sections = Tuple[str, ...]

_SECTIONS = (
    "repositories",
    "artifacts",
    "components",
    "services",
    "instantiations",
    "types",
)

# the sections each ownership field's urls name records in
_CONTAINED: Sections = ("artifacts",)
_INSTANTIATED: Sections = ("artifacts", "components", "services")
_INSTANTIATIONS: Sections = ("instantiations",)
_SOURCES: Sections = ("artifacts", "repositories")


def _forms(text: str) -> Set[str]:
    """The keys ``text`` could name a record by: as written, without a trailing
    "/", as a ``#/<section>/...`` pointer or pseudo-URL names it, and a git
    URL as :py:func:`~unfurl.tosca_plugins.cloudmap_defs.canonical_source` gives it."""
    forms = {text, text.rstrip("/")}
    forms.update(CloudMapDB._normalize_url(text, section)[1] for section in _SECTIONS)
    for form in list(forms):
        if "://" in form:
            try:
                repo, path = canonical_source(form)
            except ValueError:
                continue
            forms.add(f"{repo}#:{path}" if path and path != "." else repo)
    return forms


def _repository_of(url: str) -> str:
    """The key ``url``'s repository is indexed by, or "" if it names none."""
    try:
        return canonical_source(url)[0]
    except ValueError:
        return ""


def _urls(typed_urls: TypedUrls) -> Iterator[str]:
    """The urls of ``typed_urls``: an entry with only a label names no record."""
    return (url for _label, url in typed_urls if url)


def _versions(record: CloudMapRecord) -> List[CloudMapRecord]:
    """``record`` and its versions."""
    return [record, *getattr(record, "versions", {}).values()]


def _dependent(record: CloudMapRecord) -> Optional[Dependent]:
    metadata = getattr(record, "metadata", None)
    if not isinstance(metadata, CommonMetadata) or metadata.discovery is None:
        return None
    return metadata.discovery.dependent


class _Ownership:
    """The records each record is owned by, and the repositories each
    record's key derives from.

    Attributes:
        owners: By each record, those that own it.
        namespaces: By each record, the repositories its key derives from:
            the one keyed as :py:func:`namespace_repository` gives, or a
            mirror of it.
    """

    def __init__(self, records: Dict[Identity, CloudMapRecord]) -> None:
        self._named: Dict[str, Dict[str, Set[Identity]]] = {s: {} for s in _SECTIONS}
        self._repositories: Dict[str, Set[Identity]] = {}
        self.owners: Dict[Identity, Set[Identity]] = {}
        self.namespaces: Dict[Identity, Set[Identity]] = {}
        for identity, record in records.items():
            named = self._named[section_of(record)]
            for version in _versions(record):
                for form in _forms(version.key):
                    named.setdefault(form, set()).add(identity)
            if isinstance(record, Repository):
                self._index_repository(identity, record)
        for identity, record in records.items():
            self._add_edges(identity, record)

    def _index_repository(self, identity: Identity, record: Repository) -> None:
        # a mirror's files and types are named for the repository it mirrors
        for url in (record.url, record.mirror_of or ""):
            repository = _repository_of(url) if url else ""
            if repository:
                self._repositories.setdefault(repository, set()).add(identity)

    def _named_by(self, url: str, sections: Sections) -> Set[Identity]:
        found: Set[Identity] = set()
        for form in _forms(url):
            for section in sections:
                found |= self._named[section].get(form, set())
        return found

    def _own(self, owner: Identity, owned: Iterable[Identity]) -> None:
        for identity in owned:
            self.owners.setdefault(identity, set()).add(owner)

    def _contained(self, url: str) -> Set[Identity]:
        """The file artifacts ``url`` names: ``contains`` names only files."""
        return {
            identity
            for identity in self._named_by(url, _CONTAINED)
            if derived_key("artifacts", identity[1])
        }

    def _add_edges(self, identity: Identity, record: CloudMapRecord) -> None:
        if isinstance(record, Repository):
            for _label, path in record.contains:
                if path:
                    self._own(
                        identity, self._contained(record.contains_artifact_url(path))
                    )
        for version in _versions(record):
            self._add_relationship_edges(identity, version)
        repository = namespace_repository(section_of(record), record.key)
        if repository:
            self.namespaces[identity] = self._repositories.get(repository, set())

    def _add_relationship_edges(
        self, identity: Identity, record: CloudMapRecord
    ) -> None:
        if isinstance(record, (Artifact, Component, CloudType)):
            for url in _urls(record.contains):
                self._own(identity, self._contained(url))
            for url in _urls(record.instantiates):
                self._own(identity, self._named_by(url, _INSTANTIATED))
        if isinstance(record, (Artifact, Component, CloudType, Service)):
            for url in _urls(record.instantiated_by):
                for owner in self._named_by(url, _INSTANTIATIONS):
                    self._own(owner, [identity])
        if isinstance(record, Instantiation):
            for url in _urls(record.instantiated):
                self._own(identity, self._named_by(url, _INSTANTIATED))
        if isinstance(record, (Instantiation, CloudType)) and record.source:
            for owner in self._named_by(record.source, _SOURCES):
                self._own(owner, [identity])


def find_garbage(store: CloudMapStore) -> List[CloudMapRecord]:
    """The records marked ``dependent`` that nothing keeps, reached from the
    records without a mark: one marked ``"owners"`` through its owners, one
    marked ``"namespace"`` through the repository its key derives from."""
    records = {record_identity(record): record for record in store.records()}
    marks = {identity: _dependent(record) for identity, record in records.items()}
    ownership = _Ownership(records)
    owned: Dict[Identity, Set[Identity]] = {}
    for mark, keepers in (
        ("owners", ownership.owners),
        ("namespace", ownership.namespaces),
    ):
        for identity, owners in keepers.items():
            if marks[identity] == mark:
                for owner in owners:
                    owned.setdefault(owner, set()).add(identity)
    alive = {identity for identity, mark in marks.items() if mark is None}
    queue: Deque[Identity] = deque(alive)
    while queue:
        for identity in owned.get(queue.popleft(), set()) - alive:
            alive.add(identity)
            queue.append(identity)
    return [record for identity, record in records.items() if identity not in alive]


def collect(store: CloudMapStore) -> List[CloudMapRecord]:
    """Delete what :py:func:`find_garbage` finds from ``store``, returning
    what's gone: a record stored under a key other than its own isn't."""
    garbage = find_garbage(store)
    for record in garbage:
        store.delete_record(record)
    left = {record_identity(record) for record in store.records()}
    removed = []
    for record in garbage:
        if record_identity(record) in left:
            logger.warning(
                "couldn't remove %s %s: it's stored under another key",
                type(record).__name__,
                record.key,
            )
        else:
            removed.append(record)
    return removed
