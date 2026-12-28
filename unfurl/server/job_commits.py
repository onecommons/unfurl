# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""Apply writes on top of the commits that jobs push to a project."""

import os
import re
from typing import Collection, Dict, List, Optional, Set, Tuple

import git
import yaml

from .. import DefaultNames
from ..localenv import Project
from ..logs import getLogger
from ..repo import GitRepo
from ..yamlmanifest import job_output_paths

logger = getLogger("unfurl.server")

_JOB_KEYS = ("status", "lastJob", "lock", "changes", "jobsLog")


class BranchMoved(Exception):
    """Commits can't be moved on top of ``head``, their branch's commit on the remote."""

    def __init__(self, head: str) -> None:
        super().__init__(f"the branch moved to {head}")
        self.head = head


def _items(node: yaml.MappingNode) -> Optional[Dict[str, yaml.Node]]:
    """``node``'s values by key, or None if a key repeats or isn't a scalar."""
    items: Dict[str, yaml.Node] = {}
    for key, value in node.value:
        if not isinstance(key, yaml.ScalarNode) or key.value in items:
            return None
        items[key.value] = value
    return items


def _same(old: yaml.Node, new: yaml.Node, seen: Set[Tuple[int, int]]) -> bool:
    """Whether two YAML trees hold the same data. ``seen`` has the pairs already
    compared, as aliases can repeat a node any number of times."""
    pair = (id(old), id(new))
    if pair in seen:
        return True
    seen.add(pair)
    if old.tag != new.tag:
        return False
    if isinstance(old, yaml.MappingNode) and isinstance(new, yaml.MappingNode):
        old_items, new_items = _items(old), _items(new)
        return (
            old_items is not None
            and new_items is not None
            and old_items.keys() == new_items.keys()
            and all(_same(old_items[key], new_items[key], seen) for key in old_items)
        )
    if isinstance(old, yaml.SequenceNode) and isinstance(new, yaml.SequenceNode):
        return len(old.value) == len(new.value) and all(
            _same(a, b, seen) for a, b in zip(old.value, new.value)
        )
    return type(old) is type(new) and bool(old.value == new.value)


def _without_job_output(text: str) -> Optional[yaml.MappingNode]:
    """An ensemble's YAML without the sections that jobs write."""
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    if not isinstance(root, yaml.MappingNode):
        return None
    root.value = [item for item in root.value if item[0].value not in _JOB_KEYS]
    for key, value in root.value:
        if key.value == "spec" and isinstance(value, yaml.MappingNode):
            value.value = [i for i in value.value if i[0].value != "discovered"]
    return root


def _only_job_output_differs(old: str, new: str) -> bool:
    try:
        old_root, new_root = _without_job_output(old), _without_job_output(new)
    except yaml.YAMLError:
        return False
    return bool(old_root and new_root and _same(old_root, new_root, set()))


def _ensemble_files(text: str) -> List[str]:
    """The ``file`` of each of the ``ensembles`` listed in an ``unfurl.yaml``."""
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    items = _items(root) if isinstance(root, yaml.MappingNode) else None
    ensembles = (items or {}).get("ensembles")
    if not isinstance(ensembles, yaml.SequenceNode):
        return []
    entries = [_items(e) for e in ensembles.value if isinstance(e, yaml.MappingNode)]
    files = [(entry or {}).get("file") for entry in entries]
    return [file.value for file in files if isinstance(file, yaml.ScalarNode)]


def _is_in(path: str, folders: Collection[str]) -> bool:
    return any(
        folder == os.curdir or path == folder or path.startswith(folder + "/")
        for folder in folders
    )


def only_jobs_changed(
    repo: GitRepo, project: Project, base: str, head: str, deleting: Collection[str]
) -> bool:
    """Whether jobs' results are all that changed in ``repo`` from ``base`` to ``head``.

    Args:
        project: the project in ``repo``.
        deleting: deployment folders, relative to the project, that mustn't have changed at all.
    """
    if not re.fullmatch(r"[0-9a-f]{40,64}", base):
        return False
    if repo.run_cmd(["merge-base", "--is-ancestor", base, head])[0]:
        return False
    status, out, _err = repo.run_cmd(
        ["diff", "--name-status", "--no-renames", "-z", base, head]
    )
    if status:
        return False

    top = os.path.realpath(repo.working_dir)
    root = os.path.realpath(project.projectRoot)

    def in_repo(path: str) -> str:
        return os.path.relpath(os.path.normpath(os.path.join(root, path)), top)

    # not the project's own list: a cached project can lack a new deployment
    try:
        files = _ensemble_files(repo.show(in_repo(DefaultNames.LocalConfig), base))
    except (yaml.YAMLError, git.exc.GitCommandError):
        return False
    ensembles = {in_repo(file) for file in files}
    outputs = [in_repo(path) for file in files for path in job_output_paths(file)]
    deleted = [in_repo(folder) for folder in deleting]

    fields = out.split("\0")
    for change, path in zip(fields[::2], fields[1::2]):
        if _is_in(path, deleted):
            return False
        if path in ensembles:
            if change != "M" or not _only_job_output_differs(
                repo.show(path, base), repo.show(path, head)
            ):
                return False
        elif not _is_in(path, outputs):
            return False
    return True


def rebase_on_jobs(
    repo: GitRepo, project: Project, branch: str, base: str, deleting: Collection[str]
) -> None:
    """Fetch ``branch`` and move the commits made since ``base`` on top of it.

    Raise ``BranchMoved``, leaving the commits as they were, if more than jobs'
    results changed on the remote or git can't merge them.
    """
    assert repo.remote
    repo.run_cmd(
        ["fetch", repo.remote.name, f"refs/heads/{branch}", "--update-shallow"],
        with_exceptions=True,
    )
    head = repo.repo.git.rev_parse("FETCH_HEAD")
    if not only_jobs_changed(repo, project, base, head, deleting):
        raise BranchMoved(head)
    committer = repo.repo.head.commit.committer
    with repo.repo.git.custom_environment(
        GIT_COMMITTER_NAME=committer.name or "",
        GIT_COMMITTER_EMAIL=committer.email or "",
    ):
        status, _out, err = repo.run_cmd(
            ["rebase", "--no-gpg-sign", "--onto", head, base]
        )
    if status:
        logger.warning("could not rebase onto %s: %s", head, err)
        repo.run_cmd(["rebase", "--abort"])
        raise BranchMoved(head)
    logger.info("rebased onto %s", head)
