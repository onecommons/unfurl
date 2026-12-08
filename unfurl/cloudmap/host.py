# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""Repository hosts: the interface a cloud map syncs against.

:py:class:`RepositoryHost` is the base every host implementation subclasses --
:py:class:`LocalRepositoryHost` here, and :py:class:`~unfurl.cloudmap.gitlab.GitlabManager`
/ :py:class:`~unfurl.cloudmap.github.GithubManager` in their own modules.
"""

from __future__ import annotations

import copy
import os
import os.path
import re
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Iterable,
    Iterator,
    List,
    Literal,
    Optional,
    Tuple,
    TypedDict,
    cast,
)
from urllib.parse import urljoin, urlparse

import git

from tosca.loader import get_safe_mode

from ..logs import getLogger, UnfurlLogger
from ..repo import (
    GitRepo,
    credentials_env,
    is_git_worktree,
    normalize_git_url,
    normalize_git_url_hard,
    sanitize_url,
    split_url_credentials,
)
from ..tosca_plugins.cloudmap_defs import (
    HostConfig,
    Instantiation,
    Repository,
    RepositoryMetadata,
    RepositoryStatus,
    TypeRefStatus,
    get_repository_url,
)

if TYPE_CHECKING:
    from . import Directory
    from .provenance import AnalyzerRef

logger = getLogger("unfurl")


class _ReportedFields(TypedDict):
    url: str
    path: str
    name: str
    protocols: List[str]
    internal_id: Optional[str]
    project_url: str
    fork_of: Optional[str]
    private: Optional[bool]
    status: Optional[RepositoryStatus]
    moved_to: Optional[str]
    default_branch: str
    branches: Dict[str, str]
    tags: Dict[str, str]


class ReportedRepository(_ReportedFields, total=False):
    """The fields of a repository record that its host reports."""

    # only when the host reports one, so a mirror_of set by hand isn't cleared
    mirror_of: str


class ReportedMetadata(TypedDict, total=False):
    """The fields of a repository's metadata that its host reports."""

    description: str
    topics: List[str]
    spdx_licenses: str
    homepage_url: str
    thumbnail_url: str
    issues_url: str
    ci_variables: Optional[dict]


def find_git_repos(rootDir: str, gitDir=".git") -> Iterator[str]:
    for root, dirs, files in os.walk(rootDir):
        if gitDir in dirs and is_git_worktree(root, gitDir):
            del dirs[:]  # don't visit sub directories
            yield os.path.abspath(root)


def match_namespace(path: str, namespace: str) -> bool:
    if not namespace or path == namespace:
        return True
    if not path:
        return False
    # don't match on partial segments
    return path.startswith(os.path.join(namespace, ""))


PushRelation = Literal["new", "same", "ahead", "behind", "diverged"]


def compare_with_remote_branch(
    repo: GitRepo, commit: git.Commit, dest_branch: str
) -> PushRelation:
    """How ``commit`` relates to the remote-tracking branch ``dest_branch``."""
    if dest_branch not in repo.repo.references:
        return "new"
    dest_commit = repo.repo.references[dest_branch].commit
    if commit == dest_commit:
        return "same"
    if repo.repo.is_ancestor(dest_commit, commit):
        return "ahead"
    if repo.repo.is_ancestor(commit, dest_commit):
        return "behind"
    return "diverged"


def canonize_url(canonical_url: str, url: str) -> str:
    """``url``'s path on ``canonical_url``, or ``url`` if that's empty."""
    if canonical_url:
        return urljoin(canonical_url, urlparse(url).path)
    return url


def _is_remote_for(remote: git.Remote, url: str, dest: Repository) -> bool:
    """Whether ``remote`` is ``dest``, reached at ``url``."""
    same = {normalize_git_url_hard(u) for u in (url, dest.git_url()) if u}
    return normalize_git_url_hard(remote.url) in same


def force_merge_local_and_push_to_remote(
    repo: GitRepo,
    remote_name: str,
    dest_branch: str,
    branch: str,
    merge=False,
    force=False,
    logger=logger,
    env: Optional[Dict[str, str]] = None,
) -> bool:
    """Push ``branch`` to the branch of the same name on ``remote_name``, after
    merging ``dest_branch`` into it with the "ours" strategy if ``merge`` (it
    must be checked out), or force pushing if ``force``. ``env`` is added to
    the push's environment.

    Returns whether the push succeeded.
    """
    if merge:
        assert not force  # why do you want to do both?
        assert repo.active_branch == branch
        # The merge commit keeps the current branch's tree and has dest_branch
        # as a parent, so the push replaces its content without rewriting
        # history. The "ours" strategy never fast-forwards.
        repo.repo.git.merge(dest_branch, s="ours", m=f"set {dest_branch} to {branch}")

    # skip the pipeline because that might cause additional commits
    remote = repo.repo.remotes[remote_name]
    with repo.repo.git.custom_environment(**(env or {})):
        pushinfolist = remote.push(
            f"refs/heads/{branch}:refs/heads/{branch}",
            o="ci.skip",
            follow_tags=True,
            force=force,
        )
    pushinfo = pushinfolist[0]
    if pushinfolist.error:
        logger.error(
            f"pushed to {sanitize_url(remote.url, True)} failed: {pushinfo.summary}"
        )
        return False
    logger.info(f"pushed to {sanitize_url(remote.url, True)}: {pushinfo.summary}")
    return True


class _LocalGitRepos:
    def __init__(
        self, local_repo_root: str = "", _logger: Optional[UnfurlLogger] = None
    ) -> None:
        self.logger = _logger or logger
        # Repository url => remotes (populated lazily; access via the ``remotes`` property).
        self._remotes: Dict[str, List[git.Remote]] = {}
        # working_dir => repo (populated lazily; access via the ``repos`` property).
        self._repos: Dict[str, GitRepo] = {}
        self.repos_root: str = os.path.expanduser(local_repo_root)
        self._repos_loaded = False

    def _ensure_loaded(self) -> None:
        if self._repos_loaded:
            return
        # set first so re-entrant ``self.repos`` accesses inside ``_set_repos``
        # (e.g. via subclass overrides) don't recurse back into the loader.
        self._repos_loaded = True
        self._set_repos(self.repos_root)

    @property
    def repos(self) -> Dict[str, GitRepo]:
        self._ensure_loaded()
        return self._repos

    @property
    def remotes(self) -> Dict[str, List[git.Remote]]:
        self._ensure_loaded()
        return self._remotes

    def _add_repo(self, repo: GitRepo) -> Optional[GitRepo]:
        working_dir = repo.working_dir
        if not repo.remote:
            self.logger.debug(f"skipping git repo in {working_dir}: no remote set")
        elif working_dir not in self._repos:
            gitrepo: git.Repo = repo.repo
            for remote in gitrepo.remotes:
                if not remote.url:
                    continue
                url = get_repository_url(remote.url)
                remotes = self._remotes.setdefault(url, [])
                if remote not in remotes:
                    remotes.append(remote)
                self.logger.trace(f"found git repo {url} in {working_dir}")
            self._repos[working_dir.rstrip("/")] = repo
        return None

    def _add_remote(self, remote: git.Remote) -> None:
        """Index ``remote``, just added to a repository already found."""
        if remote.url:
            remotes = self.remotes.setdefault(get_repository_url(remote.url), [])
            if remote not in remotes:
                remotes.append(remote)

    def _set_repos(self, root: str) -> None:
        # note: there can be a many to many relationship between upstream and local repos
        if root:
            self.logger.debug(f"looking for repos in {root}")
            for working_dir in find_git_repos(root):
                gitrepo = git.Repo(working_dir)
                repo = GitRepo(gitrepo)
                self._add_repo(repo)
        self.repos_root = root

    @staticmethod
    def _choose_remote(remotes: List[git.Remote], hint: str) -> git.Remote:
        host = origin = canonical = None
        for remote in remotes:
            if remote.name == hint:
                host = remote
            elif remote.name == "origin":
                origin = remote
            elif remote.name == "canonical":
                canonical = remote
        # find best candidate
        return host or origin or canonical or remotes[0]

    def find_repo(self, url: str, hint: str) -> Optional[GitRepo]:
        remotes = self.remotes.get(get_repository_url(url))
        if remotes:
            # find best candidate
            remote = self._choose_remote(remotes, hint)
            return self.repos[cast(str, remote.repo.working_tree_dir).rstrip("/")]
        return None


class RepositoryHost:
    name: str = ""
    path: str = ""
    canonical_url: str = ""
    dryrun: bool = False
    repo_filter: str = ""
    hostname: str = ""
    # the directory the index was built from and its repositories by internal_id
    _internal_ids: Optional[Tuple["Directory", Dict[str, List[Repository]]]] = None

    MAX_GIT_REFS = 100
    DEFAULT_PIPELINE_LIMIT = 50

    @staticmethod
    def reported_record(
        fields: ReportedRepository,
        metadata: ReportedMetadata,
        previous: Optional[Repository] = None,
    ) -> Repository:
        """``previous`` updated with what the host reports, or a new record of it."""
        # constructed even to update ``previous``: that normalizes its urls
        record = Repository(**fields, metadata=RepositoryMetadata(**metadata))
        if previous is None:
            return record
        for name in fields:
            setattr(previous, name, getattr(record, name))
        for name in metadata:
            setattr(previous.metadata, name, getattr(record.metadata, name))
        return previous

    def __init__(
        self,
        name: str,
        namespace: str,
        repo_filter: str,
        logger: UnfurlLogger,
        config: Optional[HostConfig] = None,
    ) -> None:
        self.name = name
        self.path = namespace
        self.repo_filter = get_repository_url(repo_filter) if repo_filter else ""
        self.logger = logger
        self.canonical_url = (config.get("canonical_url") if config else "") or ""
        host_branch = config.get("host_branch") if config else None
        if host_branch is None:
            # only a host standing in for another syncs through a branch of its own
            host_branch = f"hosts/{name}" if self.canonical_url else ""
        self.host_branch = host_branch

    def from_host(self, directory: Directory) -> int:
        """
        Update the directory with latest from this host.
        If the directory has local repositories associated with it, update those repositories too.
        """
        return 0

    def to_host(self, directory: Directory, merge: bool, force: bool) -> bool:
        """
        Update or create repositories on this repository host, and push the
        local clones that are ahead of it; with ``force``, also those behind or
        diverged from it, after merging its branch with the "ours" strategy.

        Returns True has a change was made to the repository host.
        """
        return False

    def import_project_url(
        self,
        url: str,
        directory: Directory,
        download: bool,
    ) -> Optional[Repository]:
        """Import a project from the given URL into the directory."""
        return None

    def _repositories_by_internal_id(
        self, directory: Directory
    ) -> Dict[str, List[Repository]]:
        if self._internal_ids is None or self._internal_ids[0] is not directory:
            index: Dict[str, List[Repository]] = {}
            for repository in directory.context.find_repositories():
                if repository.internal_id:
                    index.setdefault(repository.internal_id, []).append(repository)
            self._internal_ids = (directory, index)
        return self._internal_ids[1]

    def _record_move(self, repo_info: Repository, directory: Directory) -> None:
        """Mark the records of ``repo_info`` at its other URLs as moved to it.

        A repository keeps its ``internal_id`` when it is renamed or
        transferred, so records with the same id on the same host but at a
        different URL are where it used to be. Requires ``save_internal``.
        """
        if not repo_info.internal_id:
            return
        host = urlparse(repo_info.url).netloc
        records = self._repositories_by_internal_id(directory).setdefault(
            repo_info.internal_id, []
        )
        for old in records:
            if (
                old.url == repo_info.url
                or urlparse(old.url).netloc != host
                or (old.status == "moved" and old.moved_to == repo_info.url)
            ):
                continue
            # so the write compares with the record before the move
            directory.context.get_repository(old.url)
            old.status = "moved"
            old.moved_to = repo_info.url
            directory.context.add_record(old)
            self.logger.info("%s moved to %s", old.url, repo_info.url)
        records[:] = [r for r in records if r.url != repo_info.url]
        records.append(repo_info)

    def extract_project_path(self, url: str) -> str:
        if ":" in url:
            parts = urlparse(url)
            path = parts.path.lstrip("/")
        elif url.startswith(self.hostname):
            path = url[len(self.hostname) :].lstrip("/")
        else:
            path = url.lstrip("/")
        if path.endswith(".git"):
            path = path[:-4]
        return path

    def match_repo_filter(self, repo_key: str) -> bool:  # XXX
        """repo_key is the location of the git server without the scheme or user"""
        if self.repo_filter:
            repo_key = get_repository_url(repo_key)
            if self.repo_filter[0] == "!":
                return repo_key != self.repo_filter[1:]
            return repo_key == self.repo_filter
        return True

    def has_repository(self, repo_info: Repository) -> bool:
        """Check if repository belongs to this host."""
        if self.repo_filter:
            return self.match_repo_filter(repo_info.url)
        if repo_info.url.startswith("git://" + self.hostname) and repo_info.match_path(
            self.path
        ):
            return True
        return False

    def git_access(self, local: "Directory", url: str) -> Tuple[str, Dict[str, str]]:
        """``url`` without its credentials, and the environment that gives
        them to git, added to ``local``'s for that url."""
        plain, username, password = split_url_credentials(url)
        if not username or urlparse(url).scheme not in ("http", "https"):
            return url, local.git_env(url)
        env = local.git_env(plain)
        env.update(
            credentials_env(plain, username, password or "", {**os.environ, **env})
        )
        return plain, env

    def remote_name(self, repo: GitRepo, url: str, dest: Repository) -> str:
        """The name of the remote for ``dest`` at ``url`` in ``repo``: this
        host's name, unless a remote of that name has another repository."""
        name = self.name or "origin"
        try:
            remote = repo.repo.remote(name)
        except ValueError:
            return name
        if _is_remote_for(remote, url, dest):
            return name
        # e.g. a mirror on the host of the repository it mirrors
        return f"{name}-{re.sub(r'[^A-Za-z0-9._-]+', '-', dest.path)}"

    def fetch_repo(
        self, push_url: str, dest: Repository, local: "Directory"
    ) -> Tuple[Optional[GitRepo], bool]:
        # return the repo and if it need to be cloned
        # add remote for target repo
        url, env = self.git_access(local, push_url)
        repo = local.find_repo(url, self.name)
        if not repo:
            repo = local.find_repo(dest.url, self.name)
        if not repo and dest.mirror_of:
            # a mirror has the same history: it gets a remote in that clone
            repo = local.find_repo(dest.mirror_of, self.name)
        missing = not repo
        if repo and not local.may_update(repo):
            # a checkout this analysis didn't make: analyzed as it is
            return repo, False
        if not repo:
            if local.repos_root:
                repo = local.clone_repo(dest, url, env)
            else:
                return None, False
        remote_name = self.remote_name(repo, url, dest)
        try:
            dest_remote = repo.repo.remote(remote_name)
        except ValueError:
            dest_remote = git.Remote.create(repo.repo, remote_name, url)
            local._add_remote(dest_remote)
        else:
            if not _is_remote_for(dest_remote, url, dest):
                self.logger.warning(
                    f"{normalize_git_url(dest_remote.url, hard=3)} doesn't match {normalize_git_url(url, hard=3)} for remote '{remote_name}' in {repo.working_dir}"
                )
                # XXX should we set the url?
        if self.canonical_url and url != dest.git_url():
            # add a remote so we can match this repository with mirror hosts
            canonical_remote_name = "canonical"
            try:
                canonical_remote = repo.repo.remote(canonical_remote_name)
                if canonical_remote.url != dest.git_url():
                    self.logger.warning(
                        f"{canonical_remote.url} doesn't match {dest.git_url()} for remote {canonical_remote_name} in {repo.working_dir}"
                    )
            except ValueError:
                local._add_remote(
                    git.Remote.create(repo.repo, canonical_remote_name, dest.git_url())
                )
        if not missing:  # if it wasn't just cloned
            with repo.repo.git.custom_environment(**env):
                dest_remote.fetch()
        return repo, missing

    def _report_project_update(self, name: str, changes: List[str]) -> None:
        """Log the changes updating project ``name`` makes, or would make in a dry run."""
        if self.dryrun:
            if changes:
                self.logger.info(
                    "dry run: would have updated project %s: %s", name, "; ".join(changes)
                )
            else:
                self.logger.verbose("dry run: project %s is up to date", name)
        elif changes:
            self.logger.info("updated project %s: %s", name, "; ".join(changes))

    def canonize(self, url: str) -> str:
        """Convert URL to use canonical url if canonical_url is set."""
        return canonize_url(self.canonical_url, url)

    def _fetch_and_analyze_repo(
        self,
        r: Repository,
        directory: Directory,
        previous: Optional[Repository],
        remote_url: str,
    ) -> None:
        try:
            repo, cloned = self.fetch_repo(remote_url, r, directory)
            assert repo
            remote_name = self.remote_name(repo, remote_url, r)
            remote_branch = f"{remote_name}/{r.default_branch}"
            # untracked files don't count: analysis lists files from HEAD's
            # tree, and git refuses a checkout that would overwrite one
            if directory.may_update(repo) and repo.is_dirty():
                self.logger.warning(
                    "%s has uncommitted changes, so its analysis is skipped",
                    repo.working_dir,
                )
                return
            if directory.may_update(repo) and remote_branch in repo.repo.references:
                local = r.default_branch
                fast_forward = local not in repo.repo.heads or repo.repo.is_ancestor(
                    repo.repo.heads[local].commit, repo.repo.commit(remote_branch)
                )
                if self.dryrun:
                    up_to_date = (
                        local in repo.repo.heads
                        and not repo.repo.head.is_detached
                        and repo.repo.active_branch.name == local
                        and repo.repo.heads[local].commit
                        == repo.repo.commit(remote_branch)
                    )
                    # a checkout that changes nothing only shows at verbose level
                    log = self.logger.verbose if up_to_date else self.logger.info
                    log(
                        "dry run: would have checked out %s in %s",
                        f"{remote_branch} as {local}"
                        if fast_forward
                        else f"{remote_branch} detached",
                        repo.working_dir,
                    )
                elif fast_forward:
                    repo.repo.git.checkout(local, remote_branch, B=True)
                else:
                    # local has commits the remote doesn't: leave it, detach
                    repo.repo.git.checkout(remote_branch)
        except Exception:
            # the analysis this fetch was for can't run
            self.logger.error("Error retrieving content for %s", r.url, exc_info=True)
        else:
            directory.maybe_analyze(
                r, repo, dict(previous.contains) if previous else {}
            )

    def _push_to_host(
        self,
        repo: Optional[GitRepo],
        repo_info: Repository,
        directory: Directory,
        remote_url: str,
        force: bool,
    ) -> None:
        """Push the local clone of ``repo_info`` to this host if it's ahead of
        the host's default branch, or, if ``force``, behind or diverged from it,
        after merging the host's branch with the "ours" strategy.
        A mirror isn't pushed."""
        if repo_info.mirror_of:
            self.logger.info(
                "skipping push to %s: it is a mirror of %s",
                repo_info.url,
                repo_info.mirror_of,
            )
            return
        if not repo:
            repo = directory.find_repo(repo_info.url, self.name)
        if repo:
            # there's a local mirror that might have changed
            try:
                # get the latest from the remote
                repo, cloned = self.fetch_repo(remote_url, repo_info, directory)
                assert repo
                remote_name = self.remote_name(repo, remote_url, repo_info)
                default_branch = repo_info.get_default_branch()
                dest_branch = f"{remote_name}/{default_branch}"
                if repo.active_branch:
                    checked_out = repo.active_branch == default_branch
                elif self.dryrun:
                    if default_branch in repo.repo.heads:
                        self.logger.info(
                            "dry run: would have checked out %s in %s",
                            default_branch,
                            repo.working_dir,
                        )
                    checked_out = True
                else:
                    repo.checkout(default_branch)
                    checked_out = True
                if default_branch not in repo.repo.heads:
                    self.logger.debug(
                        "skipping push: %s has no branch %s",
                        repo.working_dir,
                        default_branch,
                    )
                    return
                commit = repo.repo.heads[default_branch].commit
                relation = compare_with_remote_branch(repo, commit, dest_branch)
                if relation == "same":
                    self.logger.debug(
                        f"skipping push: no change detected on branch {dest_branch} for {repo.safe_url}"
                    )
                    return
                if relation == "behind" and not force:
                    self.logger.info(
                        "skipping push to %s: %s is behind %s; pull first",
                        repo.safe_url,
                        repo.working_dir,
                        dest_branch,
                    )
                    return
                if relation == "diverged" and not force:
                    self.logger.warning(
                        "skipping push to %s: %s has diverged from %s; merge first",
                        repo.safe_url,
                        repo.working_dir,
                        dest_branch,
                    )
                    return
                merge = relation in ("behind", "diverged")
                if merge and not checked_out:
                    self.logger.warning(
                        "skipping push to %s: %s isn't checked out in %s, so %s can't be merged into it",
                        repo.safe_url,
                        default_branch,
                        repo.working_dir,
                        dest_branch,
                    )
                    return
                if self.dryrun:
                    self._log_dry_push(repo, commit, dest_branch, relation)
                    return
                self.logger.info(
                    "%s local repository to %s",
                    f"merging {dest_branch} (ours) and pushing" if merge else "pushing",
                    repo.safe_url,
                )
                if force_merge_local_and_push_to_remote(
                    repo,
                    remote_name,
                    dest_branch,
                    default_branch,
                    merge=merge,
                    logger=self.logger,
                    env=self.git_access(directory, remote_url)[1],
                ):
                    repo_info.branches[default_branch] = repo.repo.heads[
                        default_branch
                    ].commit.hexsha
            except Exception:
                self.logger.error(
                    f"Unexpected error updating upstream git for {repo_info.url}",
                    exc_info=True,
                )

    def _log_dry_push(
        self,
        repo: GitRepo,
        commit: git.Commit,
        dest_branch: str,
        relation: PushRelation,
    ) -> None:
        """Log what pushing ``commit`` to ``dest_branch`` would have done."""
        summary = cast(str, commit.summary)
        if relation == "new":
            how = f"(new branch {dest_branch})"
        elif relation == "ahead":
            how = f"(fast-forward of {dest_branch})"
        else:
            how = f"after merging {dest_branch} with the ours strategy ({repo.working_dir} is {'behind' if relation == 'behind' else 'diverged from'} {dest_branch})"
        self.logger.info(
            f"dry run: would have pushed commit {commit.hexsha[:6]} {commit.committed_datetime} {summary} {how}"
        )

    def get_pipeline_runs(
        self,
        repo_info: "Repository",
        ref: str = "",
        commit: str = "",
        limit: int = 0,
        status: Optional[List[str]] = None,
        workflow_file: str = "",
        trigger: Optional[List[str]] = None,
        directory: Optional["Directory"] = None,
    ) -> Iterable[Instantiation]:
        f"""Return pipeline/workflow run Instantiations for the given repository.

        Results are ordered newest-first (by creation time descending).

        Args:
            repo_info: The Repository record
            ref: Git ref (branch or tag name) to filter runs
            commit: Git commit SHA to filter runs
            limit: Max number of runs to return (default: {self.DEFAULT_PIPELINE_LIMIT})
            status: If given, only return runs whose status is in this list
                (GitLab pipeline ``status``; GitHub run ``status`` or
                ``conclusion``). The platform API is used to filter when a
                single status is requested, otherwise filtering is client-side.
            workflow_file: If given, only return runs for this workflow file
                path. For GitLab, matched against the project's CI config path
                (client-side; returns nothing if it doesn't match). For GitHub,
                matched against each run's ``path`` field (client-side filter).
            trigger: If given, only return runs whose trigger matches
                (GitLab pipeline ``source`` / GitHub run ``event``). The
                platform API is used to filter when a single value is given,
                otherwise filtering is client-side.
            directory: If given, each built Instantiation is passed to a
                matching :class:`PipelineRunAnalyzer` (looked up via
                ``directory.cloudmap.find_pipeline_analyzers``) for enrichment.
        """
        return []

    def _run_pipeline_analyzer(
        self,
        directory: "Directory",
        repo_info: "Repository",
        instantiation: Instantiation,
        obj: Any,
        source: str,
    ) -> None:
        """Invoke a matching :class:`PipelineRunAnalyzer` to enrich ``instantiation``,
        then write the run, the enrichment as the analyzer's analysis.

        Looks up a custom analyzer by ``repo_info.url`` and ``source``. The raw
        platform object ``obj`` is withheld (set to ``None``) when running in
        safe mode, since sandboxed analyzers must not access the API client.
        """
        analyzer_cls = directory.cloudmap.find_pipeline_analyzers(repo_info, source)
        if analyzer_cls is None:
            return
        if get_safe_mode():
            obj = None  # withhold raw API object from sandboxed analyzers
        repo = directory.find_repo(repo_info.url, "")
        root_path = repo.working_dir if repo else ""
        # Pipeline runs are only fetched while analyzing a url
        # (CloudMap._add_repository_record), so the context tracks provenance.
        ref: Optional["AnalyzerRef"] = None
        context = directory.context
        # Unfurl writes the run, and what the analyzer changes merges in as
        # its analysis
        context.add_record(instantiation)
        try:
            ref = directory.cloudmap.analyzer_ref(analyzer_cls)
            analyzer = analyzer_cls()
            directory.cloudmap.configure_analyzer(analyzer)
            with context._tracking_analyzer(ref) as facade, context._lending(
                repo_info
            ) as lent_repo, context._lending(instantiation) as lent_run:
                analyzer.analyze_pipeline_run(
                    facade, lent_repo, lent_run, obj, root_path
                )
        except Exception:
            self.logger.error(
                "Pipeline run analyzer failed for %s", repo_info.url, exc_info=True
            )
            return
        with context._tracking_analyzer(ref):
            # a copy, so merged rather than taken over as the record updated
            context.add_record(copy.deepcopy(instantiation))


class LocalRepositoryHost(RepositoryHost, _LocalGitRepos):
    """
    Locally manage git repositories from any origin using the git protocol.
    """

    def __init__(
        self,
        name: str,
        local_repo_root: str = "",
        namespace: str = "",
        repo_filter: str = "",
        logger=logger,
        config: Optional[HostConfig] = None,
    ) -> None:
        super().__init__(name, namespace, repo_filter, logger, config)
        _LocalGitRepos.__init__(self, local_repo_root, logger)

    def has_repository(self, repo_info: Repository) -> bool:
        if self.repo_filter:
            return self.match_repo_filter(repo_info.url)
        return repo_info.url in self.remotes

    def include_local_repo(self, repo: GitRepo) -> bool:
        return bool(repo.remote)

    def from_host(self, directory: Directory) -> int:
        """Pull latest and update the cloudmap to match the local repositories."""
        count = 0
        for repo in self.repos.values():
            if self.include_local_repo(repo):
                path = str(
                    Path(repo.working_dir).relative_to(
                        Path(os.path.abspath(self.repos_root))
                    )
                )
                if not match_namespace(path, self.path):
                    continue
                # prefer "canonical" remote
                remote = _LocalGitRepos._choose_remote(repo.repo.remotes, "canonical")
                if self.repo_filter and not self.match_repo_filter(remote.url):
                    continue
                assert repo.repo.working_dir
                skip_upstream = bool(os.getenv("UNFURL_SKIP_UPSTREAM_CHECK"))
                # untracked files don't count, as in _fetch_and_analyze_repo
                dirty = repo.is_dirty()
                if dirty:
                    self.logger.warning(
                        "%s has uncommitted changes, so it isn't pulled or analyzed",
                        repo.working_dir,
                    )
                elif self.dryrun and not skip_upstream:
                    self.logger.info(
                        "dry run: would have pulled %s into %s, fetching it instead",
                        remote.name,
                        repo.working_dir,
                    )
                    repo.repo.git.fetch(remote.name, no_tags=True)
                elif not skip_upstream:
                    repo.pull(remote.name)
                repository = self.git_to_repository(remote, path)
                repository.initial_revision = repo.get_initial_revision()
                previous = directory.context.get_repository(repository)
                if previous:
                    # don't replace metadata from remote host
                    if not previous.initial_revision:
                        previous.initial_revision = repository.initial_revision
                    repository = previous
                directory.before_analysis(repository)
                if not previous:
                    directory.context.add_record(repository)
                directory.note_fork(repository)
                if not dirty:
                    directory.maybe_analyze(
                        repository, repo, dict(previous.contains) if previous else {}
                    )
                count += 1
        return count

    def to_host(self, directory: Directory, merge: bool, force: bool) -> bool:
        """Push local changes to matching repositories to origin."""
        matched = False
        for repo in self.repos.values():
            if self.include_local_repo(repo):
                branch = ""
                # if we're looking at different local clones than the cloudmap's
                if self.repos_root != directory.repos_root:
                    cloudmap_local_repo = directory.find_repo(repo.url, self.name)
                    if cloudmap_local_repo:
                        record = directory.context.get_repository(
                            get_repository_url(repo.url)
                        )
                        branch = (
                            (record.default_branch if record else "")
                            or cloudmap_local_repo.default_branch
                            or repo.default_branch
                            or "main"
                        )
                    if cloudmap_local_repo and self.dryrun:
                        self.logger.info(
                            "dry run: would have pulled %s into %s",
                            cloudmap_local_repo.working_dir,
                            repo.working_dir,
                        )
                    elif cloudmap_local_repo and not self._pull_from_clone(
                        repo, cloudmap_local_repo, branch
                    ):
                        continue
                if self.dryrun:
                    self.logger.info(
                        "dry run: would have pushed %s to %s",
                        repo.working_dir,
                        sanitize_url(repo.url, True),
                    )
                else:
                    try:
                        if branch:
                            repo.push(
                                # a rejected push pulls into the checked out branch
                                pull_on_rejected=repo.active_branch == branch,
                                refspec=f"refs/heads/{branch}:refs/heads/{branch}",
                            )
                        else:
                            repo.push()
                    except Exception:
                        self.logger.error(
                            "pushing %s to %s failed",
                            repo.working_dir,
                            sanitize_url(repo.url, True),
                            exc_info=True,
                        )
                        continue
                matched = True
        return matched

    def _pull_from_clone(self, repo: GitRepo, source: GitRepo, branch: str) -> bool:
        """Fast-forward ``branch`` in ``repo`` to ``branch`` in the clone ``source``.

        Returns whether the pull succeeded.
        """
        if repo.active_branch == branch:
            cmd = ["pull", source.working_dir, branch, "--ff-only"]
        else:
            # without "+", only a fast-forward
            cmd = ["fetch", source.working_dir, f"{branch}:{branch}"]
        code, out, err = repo.run_cmd(cmd)
        if code:
            self.logger.warning(
                "skipping push of %s: pulling %s from %s failed: %s %s",
                sanitize_url(repo.url, True),
                branch,
                sanitize_url(source.working_dir, True),
                out,
                err,
            )
            return False
        self.logger.verbose(
            "pulled %s from %s into %s",
            branch,
            sanitize_url(source.working_dir, True),
            repo.working_dir,
        )
        return True

    @staticmethod
    def git_to_repository(remote: git.Remote, path: str) -> "Repository":
        url = remote.url
        record = Repository(
            url=url,
            path=path,
            protocols=[urlparse(url).scheme or "ssh"],
        )
        # to get default branch:
        # first line of git ls-remote --symref url
        # ref: refs/heads/main	HEAD

        # add origin's refs as branches
        # refs iterates over .git/refs/remotes/origin/*
        remote_refs = sorted(remote.refs, key=lambda r: r.name)
        # (git fetch --tags to get the latest tag refs)
        # XXX include branches for all remotes that point to the same url
        record.branches = {
            ref.remote_head: ref.commit.hexsha
            for ref in remote_refs
            if ref.remote_head != "HEAD"
        }
        # XXX add other remotes as mirrors?
        return record


_CI_STATUS_MAP: Dict[
    str,
    TypeRefStatus,
] = {
    "success": "present",
    "failed": "failed",
    "running": "unknown",
    "pending": "absent",
    "canceled": "failed",
    "cancelled": "failed",
    "skipped": "absent",
}


def map_ci_status(
    status: str,
) -> Optional[TypeRefStatus]:
    """Map GitHub/GitLab CI status to Instantiation status."""
    return _CI_STATUS_MAP.get(status)
