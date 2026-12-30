"""Delete deployments: their ``ensembles:`` entries and their folders' tracked files, in one commit."""

import os
import re
from dataclasses import dataclass
from typing import Callable, Dict, List, Literal, Optional

from . import DefaultNames
from .localenv import LocalConfig, Project
from .logs import getLogger
from .projectpaths import Folders
from .repo import GitRepo
from .util import UnfurlError

logger = getLogger("unfurl")


class DeleteRefused(UnfurlError):
    """A deployment can't be deleted; nothing was changed."""

    def __init__(self, code: Literal["BAD_REQUEST", "CONFLICT"], message: str):
        super().__init__(message)
        self.code = code


@dataclass
class EnsembleFolder:
    """The folder deleted with a deployment."""

    rel_path: str  # relative to the repository root, never symlink-resolved
    key: str
    kept_reason: str  # why the files stay; "" when they go
    files_deleted: int = 0


# git pathspec magic: glob characters, and a leading ":" for magic signatures
_PATHSPEC_CHARS = re.compile(r"[*?\[\]\\]|^:")


def _check_path(path: str, what: str) -> None:
    """Refuse ``path`` if it holds pathspec magic or a reserved folder name."""
    if _PATHSPEC_CHARS.search(path):
        raise DeleteRefused(
            "BAD_REQUEST",
            f'{what} "{path}" can\'t contain *, ?, [, ], \\ or a leading :',
        )
    reserved = Folders.has_excluded_path(path)
    if reserved:
        raise DeleteRefused(
            "BAD_REQUEST", f'{what} "{path}" names the reserved folder "{reserved}"'
        )


def entries_for_manifest(
    ensembles: List[dict], project_root: str, manifest_path: str
) -> List[dict]:
    """Every ``ensembles:`` entry whose ``file`` is ``manifest_path``, compared lexically."""
    manifest_path = os.path.normpath(manifest_path)
    return [
        tpl
        for tpl in ensembles
        if tpl.get("file")
        and os.path.normpath(os.path.join(project_root, tpl["file"])) == manifest_path
    ]


def _manifest_path(project: Project, key: str) -> str:
    if not key.endswith(".yaml"):
        key = os.path.join(key, "ensemble.yaml")
    return os.path.join(project.projectRoot, key)


def _tracked_state(repo: GitRepo, rel_path: str, key: str) -> Optional[EnsembleFolder]:
    """A kept folder if git sees a separate repository or nothing tracked in ``rel_path``;
    None if its tracked files can go."""
    staged = repo.run_cmd(
        ["--literal-pathspecs", "ls-files", "--stage", "-z", "--", rel_path],
        with_exceptions=True,
    )[1]
    tracked = False
    for line in staged.split("\0"):
        if not line:
            continue
        tracked = True
        mode, _, path = line.partition("\t")
        if mode.startswith("160000"):  # a submodule's gitlink
            if path == rel_path:
                return EnsembleFolder(
                    rel_path, key, "the ensemble is in its own repository"
                )
            raise DeleteRefused(
                "BAD_REQUEST",
                f'"{path}" in the ensemble\'s folder is a separate repository',
            )
    if not tracked:
        return EnsembleFolder(rel_path, key, "no tracked files")
    changed = repo.run_cmd(
        [
            "--literal-pathspecs",
            "status",
            "--porcelain",
            "--untracked-files=no",
            "-z",
            "--",
            rel_path,
        ],
        with_exceptions=True,
    )[1]
    if changed:
        raise DeleteRefused(
            "CONFLICT", f'the ensemble\'s folder "{rel_path}" has uncommitted changes'
        )
    return None


def _is_only_for(manifest_path: str) -> bool:
    """Whether the ``unfurl.yaml`` in the ensemble's folder lists no other ensembles."""
    folder = os.path.dirname(manifest_path)
    path = os.path.join(folder, DefaultNames.LocalConfig)
    try:
        config = LocalConfig(path, validate=False, readonly=True, safe_mode=True)
    except UnfurlError:
        logger.debug("Could not read %s", path, exc_info=True)
        return False
    return len(config.ensembles) == len(
        entries_for_manifest(config.ensembles, folder, manifest_path)
    )


def _check_contents(manifest_path: str, project_root: str) -> None:
    """Refuse a folder holding another project, tracked or not, outside nested repositories."""
    folder = os.path.dirname(manifest_path)
    # the ensemble can have its own settings, such as a vault password
    own_config = [folder, os.path.join(folder, "local")] if _is_only_for(manifest_path) else []
    # `git rm` leaves a nested repository alone unless it's a submodule, which
    # `_tracked_state` refuses, and `git clean -fdx` skips it.
    for dirpath, dirnames, filenames in os.walk(folder):
        if dirpath != folder and (".git" in dirnames or ".git" in filenames):
            dirnames[:] = []
            continue
        if "unfurl.yaml" in filenames and dirpath not in own_config:
            raise DeleteRefused(
                "BAD_REQUEST",
                f"the ensemble's folder holds another project's \"{os.path.relpath(os.path.join(dirpath, 'unfurl.yaml'), project_root)}\"",
            )


def _resolve_folder(
    key: str, entries: List[dict], project: Project, repo: GitRepo
) -> EnsembleFolder:
    """The folder of the deployment registered by ``entries``."""
    external = next((tpl["project"] for tpl in entries if tpl.get("project")), None)
    if external:
        return EnsembleFolder("", key, f"the ensemble belongs to project {external}")
    project_root = os.path.normpath(project.projectRoot)
    manifest_path = os.path.normpath(os.path.join(project_root, entries[0]["file"]))
    folder = os.path.dirname(manifest_path)
    if (
        folder == project_root
        or os.path.commonpath([project_root, folder]) != project_root
    ):
        raise DeleteRefused(
            "BAD_REQUEST",
            f'the ensemble of "{key}" must be in a folder inside the project',
        )
    rel_to_project = os.path.relpath(folder, project_root)
    _check_path(rel_to_project, "The ensemble's folder")
    component = project_root
    for part in rel_to_project.split(os.sep):
        component = os.path.join(component, part)
        if os.path.islink(component):
            raise DeleteRefused(
                "BAD_REQUEST",
                f'"{os.path.relpath(component, project_root)}" is a symbolic link',
            )
    # The roots are our own paths; realpath only reconciles them
    # (e.g. /var vs /private/var), the caller's part stays lexical.
    project_prefix = os.path.relpath(
        os.path.realpath(project_root), os.path.realpath(repo.working_dir)
    )
    if project_prefix.split(os.sep)[0] == os.pardir:
        raise DeleteRefused("BAD_REQUEST", "the project isn't inside its repository")
    rel_path = os.path.normpath(os.path.join(project_prefix, rel_to_project))
    if os.path.lexists(os.path.join(folder, ".git")):
        return EnsembleFolder(rel_path, key, "the ensemble is in its own repository")
    _check_contents(manifest_path, project_root)
    for tpl in project.localConfig.ensembles:
        if tpl.get("project") or not tpl.get("file"):
            continue
        other = os.path.normpath(os.path.join(project_root, tpl["file"]))
        if other != manifest_path and os.path.commonpath([folder, other]) == folder:
            raise DeleteRefused(
                "BAD_REQUEST",
                f"the ensemble's folder holds another deployment's \"{tpl['file']}\"",
            )
    return _tracked_state(repo, rel_path, key) or EnsembleFolder(rel_path, key, "")


def remove_untracked(repo: GitRepo, rel_paths: List[str]) -> None:
    """Remove the untracked and ignored files in each of ``rel_paths``."""
    for rel_path in rel_paths:
        status, _out, err = repo.run_cmd(
            ["--literal-pathspecs", "clean", "-fdx", "-q", "--", rel_path]
        )
        if status:
            logger.error("could not remove untracked files in %s: %s", rel_path, err)


class EnsembleDeletion:
    """Delete the deployments at ``keys``: checked on creation, carried out by `run`."""

    def __init__(self, project: Project, repo: GitRepo, keys: List[str]):
        """Resolve each deployment's folder; raise `DeleteRefused` if one can't be deleted."""
        self.project = project
        self.repo = repo
        self.folders: List[EnsembleFolder] = []
        for key in keys:
            _check_path(key, "DeploymentPath name")
            manifest_path = _manifest_path(project, key)
            entries = entries_for_manifest(
                project.localConfig.ensembles, project.projectRoot, manifest_path
            )
            if not entries and key == "ensemble.yaml" and os.path.isfile(manifest_path):
                entries = [dict(file=key)]  # exports list it without an entry
            if not entries:
                self.folders.append(
                    EnsembleFolder("", key, "no deployment is registered there")
                )
            else:
                self.folders.append(_resolve_folder(key, entries, project, repo))

    def run(self, commit: Callable[[], bool]) -> bool:
        """Remove every entry and stage the removal of the folders' tracked files, save
        ``unfurl.yaml`` and, unless the repository was already dirty, stage it, then
        ``commit``. If it raises or returns False, restore the folders and ``unfurl.yaml``
        as they were."""
        localConfig = self.project.localConfig
        config_path = localConfig.config.path
        assert config_path
        was_dirty = self.repo.is_dirty()
        config_rel_path = os.path.relpath(
            os.path.realpath(config_path), os.path.realpath(self.repo.working_dir)
        )
        with open(config_path, "rb") as f:
            saved_config = f.read()
        try:
            for folder in self.folders:
                for tpl in entries_for_manifest(
                    localConfig.ensembles,
                    self.project.projectRoot,
                    _manifest_path(self.project, folder.key),
                ):
                    localConfig.ensembles.remove(tpl)
            localConfig.config.config["ensembles"] = localConfig.ensembles
            removed: Dict[str, int] = {}
            for folder in self.folders:
                if not folder.kept_reason:
                    count = len(self.repo.remove_tracked_dir(folder.rel_path))
                    removed[folder.key] = removed.get(folder.key, 0) + count
            for folder in self.folders:
                folder.files_deleted = removed.get(folder.key, 0)
            localConfig.config.save()
            if not was_dirty:
                self.repo.run_cmd(
                    ["--literal-pathspecs", "add", "--", config_rel_path],
                    with_exceptions=True,
                )
            if commit():
                return True
        except Exception:
            self._restore(config_path, config_rel_path, saved_config, was_dirty)
            raise
        self._restore(config_path, config_rel_path, saved_config, was_dirty)
        return False

    def _restore(
        self,
        config_path: str,
        config_rel_path: str,
        saved_config: bytes,
        was_dirty: bool,
    ) -> None:
        """Unstage and restore the deleted folders, write back ``unfurl.yaml`` as
        it was before `run`, and reload it."""
        folders = [f.rel_path for f in self.folders if not f.kept_reason]
        # one path per command: git refuses the whole command if a path matches nothing
        for path in folders + ([] if was_dirty else [config_rel_path]):
            self._git_restore(["reset", "-q"], path)
        for path in folders:
            self._git_restore(["checkout"], path)
        with open(config_path, "wb") as f:
            f.write(saved_config)
        self.project.localConfig.reload_if_changed(readonly=False, force=True)

    def _git_restore(self, cmd: List[str], path: str) -> None:
        status, _out, err = self.repo.run_cmd(["--literal-pathspecs", *cmd, "--", path])
        if status:
            logger.error("could not restore %s with git %s: %s", path, cmd[0], err)
