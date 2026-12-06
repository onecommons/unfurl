# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""A cloudmap kept in a git-sync database: see
``rust/git-sync/docs/cloudmapdb-on-git-sync.md``."""

import atexit
import gc
import os
import re
import weakref
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from typing_extensions import Literal
from urllib.parse import quote

from ..logs import getLogger
from ..merge import copy_dict
from ..repo import GitRepo, Repo
from ..util import UnfurlError, is_relative_to
from .db import CloudMapDB

if TYPE_CHECKING:
    from .._rust import GitSyncDB
    from ..logs import UnfurlLogger

Backend = Literal["git-sync", "python"]
"What stores a cloudmap: git-sync, or :py:class:`CloudMapDB` alone."

logger = getLogger("unfurl")

SECTIONS = (
    "types",
    "artifacts",
    "repositories",
    "services",
    "components",
    "instantiations",
)
# the document's top-level `metadata`, a singleton record in git-sync
METADATA = ("/metadata", "metadata")
# tells git-sync's write not to strip `applied`: ProvenanceTrackingContext keeps it
KEEP_APPLIED = "unfurl.server.keep_applied"

_open: "weakref.WeakSet[GitSyncCloudMapDB]" = weakref.WeakSet()


@atexit.register
def _close_open() -> None:
    """Close every git-sync database still open."""
    for db in list(_open):
        db.close()


def sqlite_url(path: str) -> str:
    """An sqlx URL for the SQLite database at ``path``, created if missing."""
    return "sqlite://" + quote(os.path.abspath(path)) + "?mode=rwc"


class NewToGitSync(Exception):
    """git-sync failed to load a cloudmap, leaving its database without it."""


class GitSyncCloudMapDB(CloudMapDB):
    """The records of the cloudmap at ``file_path`` under ``repo_root``, a git
    working tree's root or a directory in no repository, loaded from the
    git-sync database at ``db_path`` and saved back through it, opened on
    ``on``'s connections if given, a handle on the same database.

    Every record is loaded into the same section dicts :py:class:`CloudMapDB`
    keeps, so its methods work unchanged; :py:meth:`save` writes back the
    records that changed since. A record changed in the file after a change
    saved here and not yet committed loads as the file has it, with a
    warning from git-sync's scan. A conflict the scan reports loads as the
    file has it too, with a warning here.
    """

    def __init__(
        self,
        repo_root: str,
        file_path: str,
        db_path: str,
        on: Optional["GitSyncCloudMapDB"] = None,
    ) -> None:
        from .._rust import GitSyncDB

        self._file = os.path.join(repo_root, file_path)
        self.db_path = db_path
        self._opened = (repo_root, file_path)
        self._git_sync: "GitSyncDB"
        if on is not None:
            self._git_sync = on._git_sync.open_on(*self._opened)
        else:
            self._git_sync = GitSyncDB.open(repo_root, sqlite_url(db_path), file_path)
        _open.add(self)
        held = self._git_sync.has_file()
        try:
            self._scan()
            self._load_records()
        except Exception as e:
            # once recorded it can't be forgotten, so every later load fails alike
            recorded = held or self._git_sync.has_file()
            self.close()
            if recorded:
                raise
            raise NewToGitSync(str(e)) from e

    def close(self) -> None:
        """Close the handle, and the git-sync database's connections if no
        other handle has them open."""
        _open.discard(self)
        self._git_sync.close()

    @property
    def file(self) -> Optional[str]:
        return self._file

    def _scan(self) -> None:
        from .._rust import CommitMissing

        try:
            outcome = self._git_sync.scan()
        except CommitMissing:
            # the database is a cache of the file: rebuild it from HEAD
            outcome = self._git_sync.scan(rebuild_missing=True)
        # the scan also takes in the other cloudmaps the worktree holds
        mine = self._opened[1]
        # the files git-sync's format rejected records of
        self.invalid: List[str] = [f for f in outcome["invalid"] if f == mine]
        unread = [
            (f, message)
            for f, message in outcome["unparsed"] + outcome["failed"]
            if f == mine
        ]
        if unread:
            raise UnfurlError(f"git-sync couldn't read {self._file}: {unread}")
        # not just what this scan found: another cloudmap's handle on the
        # worktree may have taken in this file's change first
        for section, key in self._git_sync.conflicts():
            self._git_sync.resolve(section, key)
            logger.warning(
                "%s: %s %s was changed in the file after Unfurl saved it; the "
                "file's version replaces Unfurl's saved, uncommitted change",
                self._file,
                section.lstrip("/"),
                key,
            )

    def _load_records(self) -> None:
        self._versions: Dict[Tuple[str, str], int] = {}
        document: Dict[str, Any] = {}
        found = self._git_sync.find(METADATA[0], key=METADATA[1], alias=False)
        if found:
            _, _, document["metadata"], version = found[0]
            self._versions[METADATA] = version
        for section in SECTIONS:
            records = self._git_sync.find("/" + section, subtypes=False, alias=False)
            document[section] = {}
            for path, key, value, version in records:
                document[section][key] = value
                self._versions[(path, key)] = version
        self._load_document(document)
        self.path = self._file

    def _records_to_save(self, section: str) -> Dict[str, Any]:
        """``section``'s records as :py:meth:`CloudMapDB.save` writes them:
        versions are written inside their parent record."""
        records: Dict[str, Any] = getattr(self, section)
        return {
            key: record.asdict() if hasattr(record, "asdict") else record
            for key, record in records.items()
            if not getattr(record, "_parent", None)
        }

    def save(self, msg: str = "", commit: bool = True) -> bool:
        """Write the records changed since they were loaded or last saved into
        the file; whether anything changed. One another writer changed since
        isn't written, and once the rest are, :py:class:`UnfurlError` names
        it; the next save tries it again. ``msg`` and ``commit`` are unused,
        as for :py:meth:`CloudMapDB.save`."""
        saved: Dict[str, Any] = {}
        ops: List[Tuple[str, str, Any, Optional[int]]] = []

        def write(path: str, key: str, value: Any) -> None:
            # 0: a record that wasn't there, which another writer mustn't add
            ops.append((path, key, value, self._versions.get((path, key), 0)))

        for section in SECTIONS:
            old = self.db.get(section) or {}
            # records loading skipped, kept as they were read
            kept = {k: old[k] for k in self._skipped.get(section, ()) if k in old}
            saved[section] = new = {**kept, **self._records_to_save(section)}
            for key, value in new.items():
                if old.get(key) != value:
                    # a copy: `value` becomes the baseline the next save compares
                    write("/" + section, key, {**value, KEEP_APPLIED: True})
            for key in old.keys() - new.keys():
                write("/" + section, key, None)
        if self.metadata != (self.db.get("metadata") or {}):
            write(*METADATA, self.metadata or None)
        refused: List[Tuple[str, str, str]] = []
        if ops:
            versions, refused = self._git_sync.write(ops)
            for (path, key, value, _), version in zip(ops, versions):
                if version is None:
                    continue
                if value is None:
                    self._versions.pop((path, key), None)
                else:
                    self._versions[(path, key)] = version
        outcome = self._git_sync.save()
        if outcome["conflicts"] or outcome["failed"]:
            raise UnfurlError(
                f"couldn't save {self._file}: conflicts {outcome['conflicts']}, "
                f"failures {outcome['failed']}"
            )
        saved["metadata"] = copy_dict(self.metadata)
        for path, key, reason in refused:
            # left as it was loaded, so the next save tries it again
            logger.debug("%s/%s not saved: %s", path, key, reason)
            section = path[1:]
            if section == "metadata":
                saved["metadata"] = self.db.get("metadata") or {}
            elif key in (self.db.get(section) or {}):
                saved[section][key] = self.db[section][key]
            else:
                saved[section].pop(key, None)
        self.db.update(saved)
        if refused:
            names = ", ".join(f"{path}/{key}" for path, key, _ in refused)
            raise UnfurlError(
                f"saved {self._file} without {names}: another writer changed "
                "them since they were loaded"
            )
        return bool(ops)

    def commit(self, repo: GitRepo, msg: str) -> bool:
        return self._git_sync.commit(msg) is not None

    def reload(self) -> None:
        # a handle is for the branch it was opened on, and a sync checks out another
        previous = self._git_sync
        self._git_sync = previous.open_on(*self._opened)
        previous.close()
        self._scan()
        self._load_records()


def _db_path(filepath: str, project_root: Optional[str], db_dir: Optional[str]) -> str:
    """The git-sync database the cloudmap at ``filepath`` shares with every
    other in its directory: ``db_dir`` if given, else the project's
    ``local/``, else ``local/`` beside the cloudmap."""
    directory = os.path.dirname(os.path.abspath(filepath))
    location = db_dir or os.path.join(project_root or directory, "local")
    return os.path.join(location, DB_NAME)


DB_NAME = ".cloudmap.sqlite"


def _python_reason(filepath: str, backend: Backend) -> str:
    """Why the cloudmap at ``filepath`` can't use git-sync, or ""."""
    if backend == "python":
        return "its repository configuration sets backend: python"
    try:
        from .._rust import GitSyncDB  # noqa: F401
    except ImportError:
        return "the unfurl._rust extension has no cloudmap-sync"
    if os.path.exists(filepath):
        with open(filepath) as f:
            if re.search(r"^\s+notable:", f.read(), re.MULTILINE):
                return "it has the deprecated notable key, which only CloudMapDB migrates"
    return ""


FALLBACK_HINT = (
    "set backend: python in the cloudmap's repository configuration to load "
    "it without git-sync"
)
DB_DIR_HINT = (
    "set db_dir in the cloudmap's repository configuration to put its "
    "git-sync database elsewhere"
)


def _root(filepath: str, project_root: Optional[str]) -> str:
    """The directory git-sync opens for the cloudmap at ``filepath``: the
    innermost git working tree's root, else the project's root when it's
    under it, else its own directory."""
    path = os.path.realpath(filepath)
    repo = Repo.find_containing_git_repo(os.path.dirname(path))
    if repo is not None:
        return os.path.realpath(repo.working_dir)
    if project_root and is_relative_to(path, os.path.realpath(project_root)):
        return os.path.realpath(project_root)
    return os.path.dirname(path)


def _makedirs(path: str) -> List[str]:
    """Create directory ``path`` and its missing parents; those it created,
    outermost first."""
    missing: List[str] = []
    while path and not os.path.exists(path):
        missing.insert(0, path)
        path = os.path.dirname(path)
    for directory in missing:
        os.mkdir(directory)
    return missing


def _remove_created(db_path: Optional[str], directories: List[str]) -> None:
    """Remove the database at ``db_path``, if given, with its SQLite side
    files, then ``directories`` where they're empty, innermost first."""
    gc.collect()  # drop the failed handle's connections
    files = [db_path + s for s in ("", "-wal", "-shm", "-journal")] if db_path else []
    for file in files:
        try:
            os.remove(file)
        except FileNotFoundError:
            pass
    for directory in reversed(directories):
        try:
            os.rmdir(directory)
        except OSError:
            pass


def _writable(db_path: str) -> bool:
    """Whether SQLite can write the database and create its WAL files."""
    return os.access(db_path, os.W_OK) and os.access(os.path.dirname(db_path), os.W_OK)


def open_cloudmap_db(
    filepath: str,
    project_root: Optional[str],
    logger: "UnfurlLogger",
    *,
    db_dir: Optional[str] = None,
    backend: Backend = "git-sync",
    on: Optional[CloudMapDB] = None,
) -> CloudMapDB:
    """The store for the cloudmap at ``filepath``, or in it for a directory,
    relative to ``project_root`` if it's set (see
    :py:meth:`CloudMapDB.resolve_file`): a
    :py:class:`GitSyncCloudMapDB`, or a :py:class:`CloudMapDB` where git-sync
    can't be used or ``backend`` is ``python``. git-sync opens the innermost
    working tree holding the file, creating the file's directory if it's
    missing. ``db_dir`` puts the
    git-sync database there instead of under ``local/``. Where ``on`` is a
    :py:class:`GitSyncCloudMapDB` on the same database, the store shares its
    connections.

    If git-sync fails to open or load the file and its database didn't exist
    before, or the failure left the database without the file, what this
    call created is removed (the database only if it created it) and a YAML
    cloudmap loads with :py:class:`CloudMapDB`, with a warning.
    Otherwise the failure raises :py:class:`UnfurlError`, as does a markdown
    cloudmap git-sync can't load. Either names ``db_dir`` when the database
    couldn't be created. A YAML cloudmap whose database exists but can't be
    written also loads with :py:class:`CloudMapDB`, with a warning."""
    filepath = CloudMapDB.resolve_file(filepath, project_root)
    reason = _python_reason(filepath, backend)
    if reason:
        if filepath.endswith(".md"):
            raise UnfurlError(f"can't load {filepath}: {reason}")
        logger.debug("loading %s with CloudMapDB: %s", filepath, reason)
        return CloudMapDB(filepath)
    root = _root(filepath, project_root)
    db_path = _db_path(filepath, project_root, db_dir)
    existed = os.path.exists(db_path)
    if existed and not _writable(db_path):
        # a scan writes, even when the file hasn't changed
        failure = f"git-sync can't write its database {db_path}"
        if filepath.endswith(".md"):
            raise UnfurlError(f"can't load {filepath}: {failure}")
        logger.warning("%s; loading %s with CloudMapDB instead", failure, filepath)
        return CloudMapDB(filepath)
    created: List[str] = []
    try:
        created += _makedirs(os.path.dirname(db_path))
        created += _makedirs(root)
        if not existed:
            logger.verbose("creating the git-sync database %s", db_path)
        shared = (
            on
            if on is not None
            and isinstance(on, GitSyncCloudMapDB)
            and os.path.realpath(on.db_path) == os.path.realpath(db_path)
            else None
        )
        relative = os.path.relpath(os.path.realpath(filepath), root)
        return GitSyncCloudMapDB(root, relative, db_path, shared)
    except Exception as e:
        failure = f"git-sync couldn't load {filepath} with its database {db_path}: {e}"
        if not os.path.exists(db_path):
            failure += f"; {DB_DIR_HINT}"
        markdown = filepath.endswith(".md")
        if (existed and not isinstance(e, NewToGitSync)) or markdown:
            # CloudMapDB can't read markdown, so the backend can't help it
            hint = "" if markdown else f"; {FALLBACK_HINT}"
            raise UnfurlError(failure + hint) from e
    _remove_created(None if existed else db_path, created)
    logger.warning("%s; loading it with CloudMapDB instead", failure)
    return CloudMapDB(filepath)
