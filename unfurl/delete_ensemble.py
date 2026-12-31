"""Delete deployments: their ``ensembles:`` entries and their folders' tracked files, in one commit."""

import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Container, Dict, List, Literal, Optional, Tuple

import git

from . import DefaultNames
from .localenv import LocalConfig, Project
from .logs import getLogger
from .projectpaths import Folders
from .repo import GitRepo
from .util import UnfurlError

logger = getLogger("unfurl")

DELETED_TAG_PREFIX = "deleted/"  # followed by the branch of a deleted ensemble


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
    branch: str = ""  # the ensemble's own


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


def _check_no_other_ensembles(project: Project, manifest_path: str) -> None:
    folder = os.path.dirname(manifest_path)
    for tpl in project.localConfig.ensembles:
        if tpl.get("project") or not tpl.get("file"):
            continue
        other = os.path.normpath(os.path.join(project.projectRoot, tpl["file"]))
        if other != manifest_path and os.path.commonpath([folder, other]) == folder:
            raise DeleteRefused(
                "BAD_REQUEST",
                f"the ensemble's folder holds another deployment's \"{tpl['file']}\"",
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
    branch = next((tpl["branch"] for tpl in entries if tpl.get("branch")), "")
    if branch:
        _check_no_other_ensembles(project, manifest_path)
        reason = "the ensemble is on its own branch"
        return EnsembleFolder(rel_path, key, reason, branch=branch)
    if os.path.lexists(os.path.join(folder, ".git")):
        return EnsembleFolder(rel_path, key, "the ensemble is in its own repository")
    _check_contents(manifest_path, project_root)
    _check_no_other_ensembles(project, manifest_path)
    return _tracked_state(repo, rel_path, key) or EnsembleFolder(rel_path, key, "")


def remove_untracked(repo: GitRepo, rel_paths: List[str]) -> None:
    """Remove the untracked and ignored files in each of ``rel_paths``."""
    for rel_path in rel_paths:
        status, _out, err = repo.run_cmd(
            ["--literal-pathspecs", "clean", "-fdx", "-q", "--", rel_path]
        )
        if status:
            logger.error("could not remove untracked files in %s: %s", rel_path, err)


def _run_git(repo: GitRepo, *args: str) -> str:
    return repo.run_cmd(["--literal-pathspecs", *args], with_exceptions=True)[1].strip()


def check_worktree(repo: GitRepo, folder: str, branch: str) -> None:
    """Refuse if ``folder`` has another branch checked out, or uncommitted changes."""
    if not os.path.exists(os.path.join(folder, ".git")):
        return
    worktree = GitRepo(git.Repo(folder))
    if not worktree.shares_branches(repo) or worktree.active_branch != branch:
        raise DeleteRefused(
            "CONFLICT", f'"{folder}" isn\'t a checkout of the branch "{branch}"'
        )
    if worktree.repo.git.status("--porcelain"):
        raise DeleteRefused("CONFLICT", f'"{folder}" has uncommitted changes')


def find_free_tag(branch: str, used: Container[str]) -> str:
    """The name for the tag that keeps a deleted branch's history."""
    prefix = name = DELETED_TAG_PREFIX + branch
    counter = 1
    while name in used:
        counter += 1
        name = f"{prefix}-{counter}"
    return name


def tag_branch(repo: GitRepo, branch: str) -> None:
    """Tag the last commit of a branch that's about to be deleted."""
    used = _run_git(repo, "tag", "--list").splitlines()
    _run_git(repo, "tag", find_free_tag(branch, used), repo._find_branch(branch))


def remove_checkout(repo: GitRepo, root: str, rel_path: str, branch: str = "") -> None:
    """Remove the local ``branch`` and its worktree, if any, and the folders that leaves
    empty beneath ``root``. Files that git doesn't track stay, and stay ignored."""
    folder = os.path.join(repo.working_dir, rel_path)
    if branch:
        if os.path.exists(os.path.join(folder, ".git")):
            repo.detach_worktree(folder)
        if repo._find_branch(branch).startswith("refs/heads/"):
            _run_git(repo, "branch", "-D", branch)
    # what's left can be a vault password that the deleted files made git ignore
    repo.remove_from_local_git_ignore("/" + rel_path)
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        path = f"{rel_path}/{name}"
        if _run_git(repo, "ls-files", "--others", "--exclude-standard", "--", path):
            repo.add_to_local_git_ignore("/" + path)
    while os.path.realpath(folder) != os.path.realpath(root):
        if os.path.isdir(folder):
            if os.listdir(folder):
                break
            os.rmdir(folder)
        folder = os.path.dirname(folder)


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
            entries = self._find_entries(key)
            if not entries and key == "ensemble.yaml" and os.path.isfile(manifest_path):
                entries = [dict(file=key)]  # exports list it without an entry
            if not entries:
                self.folders.append(
                    EnsembleFolder("", key, "no deployment is registered there")
                )
            else:
                self.folders.append(_resolve_folder(key, entries, project, repo))

    # the caller can have edited its environments too
    _always_save_main = True

    def _find_entries(self, key: str) -> List[dict]:
        return entries_for_manifest(
            self.project.localConfig.ensembles,
            self.project.projectRoot,
            _manifest_path(self.project, key),
        )

    def run(self, commit: Callable[[], bool]) -> bool:
        """Remove every entry and stage the removal of the folders' tracked files, save
        ``unfurl.yaml`` and the private file it includes and, unless the repository was
        already dirty, stage ``unfurl.yaml``, then ``commit``. If it raises or returns False,
        restore the folders and both files as they were."""
        localConfig = self.project.localConfig
        config_path = localConfig.config.path
        assert config_path
        was_dirty = self.repo.is_dirty()
        config_rel_path = os.path.relpath(
            os.path.realpath(config_path), os.path.realpath(self.repo.working_dir)
        )
        saved: Dict[str, bytes] = {}
        for path in (config_path, localConfig.get_private_path()):
            if path and os.path.isfile(path):
                saved[path] = Path(path).read_bytes()
        try:
            for folder in self.folders:
                for tpl in self._find_entries(folder.key):
                    localConfig.remove_ensemble(tpl, duplicates=True)
                    owner = tpl.get("project") or tpl.get("managedBy")
                    if owner:
                        localConfig.remove_local_repository(project=owner)
            for folder in self.folders:
                if folder.rel_path:
                    localConfig.remove_local_repository(
                        os.path.join(self.repo.working_dir, folder.rel_path)
                    )
            removed: Dict[str, int] = {}
            for folder in self.folders:
                if not folder.kept_reason:
                    count = len(self.repo.remove_tracked_dir(folder.rel_path))
                    removed[folder.key] = removed.get(folder.key, 0) + count
            for folder in self.folders:
                folder.files_deleted = removed.get(folder.key, 0)
            localConfig.save_changes(self._always_save_main)
            if not was_dirty:
                self.repo.run_cmd(
                    ["--literal-pathspecs", "add", "--", config_rel_path],
                    with_exceptions=True,
                )
            if commit():
                return True
        except Exception:
            self._restore(config_path, config_rel_path, saved, was_dirty)
            raise
        self._restore(config_path, config_rel_path, saved, was_dirty)
        return False

    def _restore(
        self,
        config_path: str,
        config_rel_path: str,
        saved: Dict[str, bytes],
        was_dirty: bool,
    ) -> None:
        """Unstage and restore the deleted folders, write back ``unfurl.yaml`` and the
        private file as they were, and reload them."""
        folders = [f.rel_path for f in self.folders if not f.kept_reason]
        # one path per command: git refuses the whole command if a path matches nothing
        for path in folders + ([] if was_dirty else [config_rel_path]):
            self._git_restore(["reset", "-q"], path)
        for path in folders:
            self._git_restore(["checkout"], path)
        for path, contents in saved.items():
            Path(path).write_bytes(contents)
        self.project.localConfig.reload_if_changed(readonly=False, force=True)

    def _git_restore(self, cmd: List[str], path: str) -> None:
        status, _out, err = self.repo.run_cmd(["--literal-pathspecs", *cmd, "--", path])
        if status:
            logger.error("could not restore %s with git %s: %s", path, cmd[0], err)


def _find_record(project: Project, path: str) -> Optional[dict]:
    is_file = path.endswith((".yaml", ".yml"))
    found: Dict[str, dict] = {}
    for tpl in project.localConfig.ensembles:
        file = tpl.get("file") and project.localConfig.find_ensemble_file(tpl)
        file = file and os.path.realpath(file)
        if file and path == (file if is_file else os.path.dirname(file)):
            found.setdefault(file, tpl)
    if len(found) > 1:
        names = ", ".join(os.path.basename(file) for file in found)
        raise DeleteRefused(
            "BAD_REQUEST", f'"{path}" has more than one ensemble, name one of: {names}'
        )
    return next(iter(found.values()), None)


def find_ensemble(path: str) -> Tuple[Project, dict]:
    """The project that lists the ensemble at ``path``, a file or its folder, and its record.
    Search the current folder and its parents, then the ones that contain the ensemble."""
    path = os.path.realpath(path)
    folder = os.path.dirname(path) if path.endswith((".yaml", ".yml")) else path
    current = os.path.realpath(os.getcwd())
    # not the ensemble's own folder: a project there can list it too
    parents = [Path(current), *Path(current).parents, *Path(folder).parents]
    for parent in dict.fromkeys(str(parent) for parent in parents):
        config_path = os.path.join(parent, DefaultNames.LocalConfig)
        if parent != folder and os.path.isfile(config_path):
            project = Project(config_path)
            record = _find_record(project, path)
            if record:
                return project, record
    raise DeleteRefused("BAD_REQUEST", f'no project lists "{path}" in its "ensembles"')


class LocalDeletion(EnsembleDeletion):
    """Delete one ensemble from a project's checkout, with its branch if it has one."""

    _always_save_main = False

    def __init__(
        self, project: Project, repo: GitRepo, record: dict, tag: bool = True, push: bool = False
    ):
        """Raise `DeleteRefused` if it can't be deleted. If ``push``, fetch its branch to check."""
        self.record = record
        super().__init__(project, repo, [record["file"]])
        self.folder = self.folders[0]
        self.path = project.localConfig.find_ensemble_file(record) or ""
        self.push = push
        self.committed = ""  # the revision
        self.branch: str = "" if record.get("project") else record.get("branch") or ""
        self.ref = self.branch and repo._find_branch(self.branch)
        self.tag = ""
        self._remote_revision = ""
        config_path = project.localConfig.config.path
        assert config_path
        self._config_rel_path = os.path.relpath(
            os.path.realpath(config_path), os.path.realpath(repo.working_dir)
        )
        if push and not repo.remote:
            raise DeleteRefused("BAD_REQUEST", "can't push: the project's repository has no remote")
        if self._git("diff", "--cached", "--name-only"):
            raise DeleteRefused("CONFLICT", "the project's repository has staged changes")
        if self._git("status", "--porcelain", "--", self._config_rel_path):
            raise DeleteRefused("CONFLICT", f'"{config_path}" has uncommitted changes')
        if self.ref:
            check_worktree(repo, self._folder_path, self.branch)
            if push:
                self._check_remote_branch()
            if tag:
                self.tag = self._new_tag_name()

    def _find_entries(self, key: str) -> List[dict]:
        is_same = self.project.localConfig._is_same_ensemble
        return [
            tpl for tpl in self.project.localConfig.ensembles if is_same(tpl, self.record)
        ]

    def _git(self, *args: str) -> str:
        return _run_git(self.repo, *args)

    @property
    def _folder_path(self) -> str:
        return os.path.dirname(self.path)

    def _check_remote_branch(self) -> None:
        assert self.repo.remote
        remote = self.repo.remote.name
        head = f"refs/heads/{self.branch}"
        found = self._git("ls-remote", remote, head).split()
        if not found:
            return
        self._git("fetch", "-q", remote, head)
        if self.repo.run_cmd(["merge-base", "--is-ancestor", found[0], self.ref])[0]:
            raise DeleteRefused(
                "CONFLICT",
                f'the remote\'s branch "{self.branch}" has commits that yours doesn\'t, pull them first',
            )
        self._remote_revision = found[0]

    def _new_tag_name(self) -> str:
        used = self._git("tag", "--list").splitlines()
        if self.push:
            assert self.repo.remote
            refs = self._git("ls-remote", "--tags", self.repo.remote.name).splitlines()
            used.extend(ref.partition("refs/tags/")[2] for ref in refs)
        return find_free_tag(self.branch, used)

    def _commit(self, message: str) -> bool:
        try:
            self._git("add", "--", self._config_rel_path)
            if self._git("diff", "--cached", "--name-only"):
                self.repo.commit(message)
                self.committed = self.repo.revision
        except Exception:
            self._git("reset", "-q", "--", self._config_rel_path)
            raise
        return True

    def delete(self, message: str) -> None:
        """Tag the branch, commit the removal of the record and the files, remove the branch
        and its worktree, and then push all that if it was asked for."""
        if self.tag:
            self._git("tag", self.tag, self.ref)
        try:
            self.run(lambda: self._commit(message))
        except Exception:
            if self.tag:
                self._git("tag", "-d", self.tag)
            raise
        if self.ref or not self.folder.kept_reason:
            root, folder = self.project.projectRoot, self.folder.rel_path
            remove_checkout(self.repo, root, folder, self.branch)
        if self.push:
            self._push()

    def _push(self) -> None:
        assert self.repo.remote
        remote = self.repo.remote.name
        # the branch last, so that the remote never lists an ensemble whose branch is gone
        steps: List[Tuple[List[str], Callable[[], object]]] = []
        if self.tag:
            tag_args = ["push", remote, f"refs/tags/{self.tag}"]
            steps.append((tag_args, lambda: self._git(*tag_args)))
        if self.committed:
            steps.append((["push", remote, "HEAD"], self.repo.push))
        if self._remote_revision:
            # only if nobody pushed to it since it was checked
            head = f"refs/heads/{self.branch}"
            lease = f"--force-with-lease={head}:{self._remote_revision}"
            branch_args = ["push", lease, remote, f":{head}"]
            steps.append((branch_args, lambda: self._git(*branch_args)))
        for i, (_, push) in enumerate(steps):
            try:
                push()
            except (git.GitCommandError, UnfurlError) as e:
                error = e.stderr if isinstance(e, git.GitCommandError) else str(e)
                rest = "\n".join("  git " + shlex.join(args) for args, _ in steps[i:])
                raise UnfurlError(
                    "The ensemble was deleted here, but not everything was pushed: "
                    f"{error.strip()}\nTo finish, fix that and run:\n{rest}"
                ) from e

    def get_leftovers(self) -> List[str]:
        """The names of the files left in the ensemble's folder, which git doesn't track."""
        folder = self._folder_path
        return sorted(os.listdir(folder)) if os.path.isdir(folder) else []
