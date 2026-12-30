# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""Ensembles on their own branches, checked out as worktrees in the server's clone of their project."""

import os
from pathlib import PurePosixPath
from typing import ContextManager, Dict, Optional

import git

from .. import DefaultNames
from ..localenv import LocalConfig, Project
from ..logs import getLogger
from ..repo import GitRepo
from ..util import UnfurlError, is_relative_to

logger = getLogger("unfurl.server")


def _is_safe(root: str, folder: str, branch: str) -> bool:
    """Whether a record's ``folder`` is beneath ``root``, outside of ``.git``, and
    ``branch`` can't be taken for an option."""
    parts = PurePosixPath(folder.lower()).parts
    if os.path.isabs(folder) or not parts or ".." in parts or ".git" in parts:
        return False
    real_root = os.path.realpath(root)
    real_path = os.path.realpath(os.path.join(root, folder))
    return (
        real_path != real_root
        and is_relative_to(real_path, real_root)
        and not branch.startswith("-")
    )


def read_branches(root: str) -> Optional[Dict[str, str]]:
    """The branch of each ensemble the project in ``root`` records with one, by the
    ensemble's folder, or None if the project's file can't be read."""
    path = os.path.join(root, DefaultNames.LocalConfig)
    if not os.path.isfile(path):
        return {}
    try:
        config = LocalConfig(path, validate=False, readonly=True, safe_mode=True)
    except UnfurlError:
        logger.warning("could not read the ensembles of %s", path, exc_info=True)
        return None
    branches: Dict[str, str] = {}
    for record in config.ensembles:
        branch, file = record.get("branch"), record.get("file")
        if not branch or not file or "project" in record:
            continue
        folder = os.path.normpath(os.path.dirname(file))
        if _is_safe(root, folder, branch):
            branches[folder] = branch
        else:
            logger.warning('ignoring the branch of ensemble "%s" in %s', file, path)
    return branches


def find_worktree(repo: GitRepo, folder: str, branch: str) -> Optional[GitRepo]:
    """The worktree of ``repo`` in ``folder``, if ``branch`` is checked out there."""
    path = os.path.join(repo.working_dir, folder)
    if not _is_safe(repo.working_dir, folder, branch) or not os.path.isfile(
        os.path.join(path, ".git")
    ):
        return None
    worktree = GitRepo(git.Repo(path))
    if worktree.active_branch == branch and worktree.shares_branches(repo):
        return worktree
    worktree.repo.close()
    return None


def find_new_branch_error(
    project: Project, folder: str, credentials: Optional[ContextManager[None]]
) -> str:
    """Why the project can't have a new ensemble on a branch named ``folder``, or "".

    Look at the remote's branches with ``credentials`` unless it's None."""
    repo = project.project_repoview.gitrepo
    assert repo
    try:
        repo.repo.git.check_ref_format("--branch", folder)
    except git.GitCommandError:
        return f'"{folder}" can\'t be the name of a branch'
    if folder.endswith((".yaml", ".yml")):
        return f'"{folder}" has to be a folder'
    if credentials:
        with credentials:
            if repo.drop_stale_branch(folder):
                return f'"{folder}" already exists'
    path = os.path.join(project.projectRoot, folder)
    if repo.has_branch(folder) or project.get_unique_path(folder) != path:
        return f'"{folder}" already exists'
    return ""


def remove_new_ensemble(repo: GitRepo, folder: str) -> None:
    """Remove an ensemble that wasn't pushed: its worktree in ``folder`` and its branch."""
    if not repo.has_branch(folder):
        return
    if os.path.exists(os.path.join(repo.working_dir, folder, ".git")):
        _remove_worktree(repo, folder, folder, 0)
    else:
        repo.repo.git.branch("-D", "--", folder)


def find_branch(repo: GitRepo, branch: str) -> Optional[GitRepo]:
    """The checkout of the ensemble recorded on ``branch``, which is added if it's missing."""
    add_missing_worktrees(repo)
    for folder, recorded in (read_branches(repo.working_dir) or {}).items():
        if recorded == branch:
            return find_worktree(repo, folder, branch)
    return None


def contains_commit(repo: GitRepo, commit: str) -> bool:
    """Whether ``commit`` is in the history of what ``repo`` has checked out."""
    try:
        return repo.repo.is_ancestor(repo.repo.commit(commit), repo.repo.head.commit)
    except (ValueError, git.BadName, git.GitCommandError):
        return False


def add_missing_worktrees(repo: GitRepo) -> None:
    """Check out the recorded ensembles that aren't, and leave the others as they are."""
    for folder, branch in (read_branches(repo.working_dir) or {}).items():
        _add_worktree(repo, folder, branch)


def update_worktrees(
    repo: GitRepo, credentials: ContextManager[None], fetch: bool
) -> None:
    """Check out each recorded ensemble at its branch's latest commit, after getting
    the remote's branches if ``fetch``, and remove those no longer recorded.

    One with commits the remote lacks is only moved forward and never removed.
    """
    branches = read_branches(repo.working_dir)
    if branches is None:
        return
    existing = _list_worktrees(repo)
    # before the fetch: replaced history looks like commits the remote lacks
    unpushed = {
        folder: _count_unpushed(repo, branch) for folder, branch in existing.items()
    }
    for folder, branch in existing.items():
        if branches.get(folder) != branch:
            _remove_worktree(repo, folder, branch, unpushed[folder])
    if not branches:
        return
    if fetch:
        try:
            with credentials:
                repo.repo.git.fetch("origin", "+refs/heads/*:refs/remotes/origin/*")
        except git.GitCommandError:
            logger.warning(
                "could not fetch the ensembles of %s", repo.working_dir, exc_info=True
            )
    for folder, branch in branches.items():
        if existing.get(folder) != branch:
            if not _add_worktree(repo, folder, branch):
                continue
            # a local branch from an earlier worktree can be behind
            unpushed[folder] = _count_unpushed(repo, branch)
        _update_worktree(repo, folder, branch, unpushed[folder])


def _list_worktrees(repo: GitRepo) -> Dict[str, str]:
    """The branch checked out in each worktree of ``repo``, by its folder."""
    root = os.path.realpath(repo.working_dir)
    worktrees: Dict[str, str] = {}
    repo.repo.git.worktree("prune")
    # the first is the clone itself
    for block in repo.repo.git.worktree("list", "--porcelain").split("\n\n")[1:]:
        fields = dict(line.partition(" ")[::2] for line in block.splitlines())
        folder = os.path.relpath(os.path.realpath(fields["worktree"]), root)
        worktrees[folder] = fields.get("branch", "")[len("refs/heads/") :]
    return worktrees


def _count_unpushed(repo: GitRepo, branch: str) -> int:
    ref = f"refs/heads/{branch}" if branch else "HEAD"
    return int(repo.repo.git.rev_list("--count", ref, "--not", "--remotes"))


def _add_worktree(repo: GitRepo, folder: str, branch: str) -> bool:
    path = os.path.join(repo.working_dir, folder)
    if os.path.exists(os.path.join(path, ".git")):
        return False  # another branch's
    try:
        repo.add_worktree(path, branch).repo.close()
        return True
    except UnfurlError as e:
        logger.warning("%s", e)
        return False


def _remove_worktree(repo: GitRepo, folder: str, branch: str, unpushed: int) -> None:
    if unpushed:
        logger.warning(
            'keeping "%s" in %s: it has commits its remote lacks',
            folder,
            repo.working_dir,
        )
        return
    path = os.path.join(repo.working_dir, folder)
    try:
        repo.repo.git.worktree("remove", "--force", path)
        if branch:
            repo.repo.git.branch("-D", "--", branch)
    except git.GitCommandError:
        logger.warning("could not remove %s", path, exc_info=True)


def _update_worktree(repo: GitRepo, folder: str, branch: str, unpushed: int) -> None:
    remote_ref = f"refs/remotes/origin/{branch}"
    if not repo.repo.git.for_each_ref("--format=%(refname)", remote_ref):
        return  # not pushed yet
    worktree = git.Repo(os.path.join(repo.working_dir, folder))
    try:
        if unpushed:
            worktree.git.merge("--ff-only", remote_ref)
        elif worktree.head.commit.hexsha != repo.repo.commit(remote_ref).hexsha:
            # the branch can have been made again, with another history
            worktree.git.reset("--hard", remote_ref)
    except git.GitCommandError:
        logger.warning(
            'could not update "%s" in %s: serving it as it is',
            folder,
            repo.working_dir,
            exc_info=True,
        )
    finally:
        worktree.close()
