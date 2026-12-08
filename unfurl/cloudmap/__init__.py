# Copyright (c) 2023 Adam Souzis
# SPDX-License-Identifier: MIT
"""
A cloud map is document containing metadata on collections of repositories including the artifacts and blueprints they contain.

You can use a cloud map to manage servers that host git repositories and synchronize mirrors of git repositories.
Three types of repository hosts are currently supported: local, gitlab, and unfurl.cloud.

You can synchronize multiple instances of the same repository host by setting the "canonical_url" key in the repository host configuration.

For example, given this configuration snippet:

```yaml
environments:
  defaults:
    cloudmaps:
      # enabled: false  # the local ui reads no cloud map
      repositories:
        cloudmap:
          url: file:../cloudmap
          clone_root: ../repos
          db_dir: ~/.cache/unfurl-cloudmap  # optional, where git-sync keeps its databases
          backend: git-sync  # optional, "python" keeps the cloudmap without git-sync
      hosts:
        staging:
            type: unfurl.cloud
            url: https://staging.unfurl.cloud/onecommons/
            canonical_url: https://unfurl.cloud
        production:
            type: unfurl.cloud
            url: https://unfurl.cloud/onecommons/
            visibility: public
```

A relative path in a cloudmap's repository configuration (a ``url`` that is a
file path or a ``file:`` url, also from the environment's ``repositories``,
``clone_root``, ``local_cloudmap``, ``db_dir``), or in a ``local`` host's
``clone_root``, is relative to the project's root, and ``~`` is expanded.

then projects found on staging.unfurl.cloud will be saved in the cloudmap as belonging to unfurl.cloud.
So following commands will push all the projects in "onecommons/blueprints" namespace from the staging instance to the production instance at unfurl.cloud:

```bash
# first sync latest on staging with the cloudmap
unfurl cloudmap sync staging --namespace onecommons/blueprints

# now sync the cloudmap with production
unfurl cloudmap sync production --namespace onecommons/blueprints
```

These commands commit any changes to cloudmap.yaml to its local clone of the cloudmap git repository.
It will also create branches for each repository to host record their last known state and the
"main" branch serves as the "source of truth" for the cloud map.

Currently you need manually push updates to cloudmap to the upstream cloudmap repository, for example:

`cd cloudmap; git --push origin main`
"""

from dataclasses import dataclass, field, asdict, InitVar
from operator import attrgetter
from pathlib import Path
from types import TracebackType
import copy
import tempfile
import os
import os.path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Iterator,
    Mapping,
    NamedTuple,
    Optional,
    List,
    Dict,
    Sequence,
    Set,
    Tuple,
    Type,
    cast,
)
from typing_extensions import Required, Literal, Protocol, TypedDict, get_args

if TYPE_CHECKING:
    from .gitsync_db import Backend
    from .proxy import CloudMapProxy
    from .github import GithubManager
    from .gitlab import GitlabManager
else:

    def __getattr__(name: str):
        # PyGithub and python-gitlab take about half a second to import
        if name == "GithubManager":
            from .github import GithubManager

            return GithubManager
        if name == "GitlabManager":
            from .gitlab import GitlabManager

            return GitlabManager
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

from urllib.parse import ParseResult, urlparse, quote
import git
import git.cmd
from git.objects import IndexObject

from ..projectpaths import _getdir
from ..tosca_plugins.cloudmap_defs import (
    HostConfig,
    CloudMapInputs,
    CloudMapRecord,
    LocalHostConfig,
    Analyzer,
    URLAnalyzer,
    PipelineRunAnalyzer,
    Artifact,
    EntitySchema,
    RepositoryAnalyzer,
    Repository,
    RepositoryStatus,
    Service,
    TypedUrls,
    TypeRefs,
    get_repository_url,
    build_oci_purl,
    AnalyzerContext,
)
from ..support import ContainerImageParts
from ..configurator import Configurator, TaskView
from ..util import JsonValue, load_class_from_file, split_url_fragment

from ..repo import (
    GitRepo,
    Repo,
    credentials_env,
    git_config_env,
    normalize_git_url,
    normalize_git_url_hard,
    request_credentials_for,
    sanitize_url,
    split_git_url,
    split_git_url_with_commit,
)
from ..util import UnfurlError
from ..localenv import LocalEnv
from ..logs import getLogger
from .db import CloudMapDB
from .db import CloudMapStore
from .provenance import AnalyzerRef, ProvenanceTrackingContext, analyzer_ref
from .upstream import compare_with_upstream, save_local_clones
from .host import LocalRepositoryHost, RepositoryHost, _LocalGitRepos, canonize_url

logger = getLogger("unfurl")

DEFAULT_CLOUDMAP_REPO = "https://github.com/onecommons/cloudmap.git"


AnalyzerLifecycle = Literal["analysis", "before-analysis"]
"""When a ``RepositoryAnalyzer`` runs: ``analysis``, on the files it matches
in a cloned repository, or ``before-analysis``, on each repository record as
it's made, before its files are analyzed."""
ANALYZER_LIFECYCLES = get_args(AnalyzerLifecycle)


@dataclass
class LoadedAnalyzer:
    """An analyzer class loaded from an entry in ``cloudmaps.analyzers``."""

    cls: Type[Analyzer]
    lifecycle: AnalyzerLifecycle
    options: Mapping[str, JsonValue]
    file: str = ""
    """The file that defines ``cls``."""

    @staticmethod
    def load(entry: object, base_dir: str, logger) -> Optional["LoadedAnalyzer"]:
        """The analyzer config ``entry`` names, or None (with a warning or
        error logged) if it's invalid or the class fails to load."""
        if not isinstance(entry, dict) or not entry.get("path"):
            logger.warning(
                f"Analyzer config entry must be a mapping with a 'path' key, got: {entry!r}"
            )
            return None
        lifecycle = entry.get("lifecycle", "analysis")
        options = entry.get("options") or {}
        if lifecycle not in ANALYZER_LIFECYCLES:
            logger.warning(
                f"Skipping analyzer config entry {entry!r}: lifecycle must be one of {ANALYZER_LIFECYCLES}"
            )
            return None
        if not isinstance(options, dict):
            logger.warning(
                f"Skipping analyzer config entry {entry!r}: options must be a mapping"
            )
            return None
        path = entry["path"]
        try:
            cls = load_class_from_file(path, base_dir, "Analyzer class")
        except Exception as e:
            logger.error(f"Failed to load custom Analyzer from {path}: {e}")
            return None
        if not (cls and issubclass(cls, Analyzer)):
            logger.warning(f"Class loaded from {path} is not a subclass of Analyzer")
            return None
        if lifecycle != "analysis" and not issubclass(cls, RepositoryAnalyzer):
            logger.warning(
                f"Skipping analyzer config entry {entry!r}: lifecycle {lifecycle} needs a RepositoryAnalyzer"
            )
            return None
        logger.debug(f"Loaded custom {cls.__name__} from {path}")
        file = os.path.join(base_dir, path.partition("#")[0])
        return LoadedAnalyzer(cls, lifecycle, options, file)


class AnalyzerRegistry:
    max_analyze_depth = 4

    def __init__(self, notables: List[Type[RepositoryAnalyzer]], logger=logger):
        self.logger = logger
        self.files: Dict[str, Type[RepositoryAnalyzer]] = {}
        self.folders: Dict[str, Type[RepositoryAnalyzer]] = {}
        # Generic catch-all RepositoryAnalyzer subclasses (those that declare
        # neither files nor folders). Each entry is consulted via its
        # ``init()`` factory whenever no name-specific class matched a path,
        # in registration order; the first ``init()`` returning a non-None
        # instance wins.
        self.generic: List[Type[RepositoryAnalyzer]] = []
        # every class registered, including those another's files override
        self.classes: List[Type[RepositoryAnalyzer]] = []
        for n in notables:
            self.add_notable_class(n)

    def add_notable_class(self, cls: Type[RepositoryAnalyzer]):
        self.classes.append(cls)
        for file in cls.files:
            self.files[file] = cls
        for folder in cls.folders:
            self.folders[folder] = cls
        if not cls.files and not cls.folders:
            # No specific match keys → register as a generic fallback.
            self.generic.append(cls)

    def _match_generic(
        self, dirname: str, filename: str, digest: str = ""
    ) -> Tuple[Optional[RepositoryAnalyzer], Optional[Type[RepositoryAnalyzer]]]:
        """Try every generic RepositoryAnalyzer; return the first instance
        that ``init()`` produces, along with its class."""
        for cls in self.generic:
            instance = cls.init(dirname, filename, digest)
            if instance is not None:
                return instance, cls
        return None, None

    def analyze_local(self, root_dir: str, start_path: str) -> List[RepositoryAnalyzer]:
        notables: List[RepositoryAnalyzer] = []
        for root, dirs, files in os.walk(start_path):
            notable = None
            notable_cls = None
            notables_found: List[Type[RepositoryAnalyzer]] = []
            rel_root = str(Path(root).relative_to(Path(root_dir)))
            for folder in dirs:
                # Pass the matched directory's own path as `folder` (file="") so
                # that `notable.path` is the directory path, consistent with
                # analyze_repo_tree() which inits folder matches with item.path.
                folder_path = (
                    folder if rel_root == "." else os.path.join(rel_root, folder)
                )
                notable_cls = self.folders.get(folder)
                if notable_cls:
                    if notable_cls not in notables_found:
                        notable = notable_cls.init(folder_path, "")
                if not notable:
                    # Fall back to generic RepositoryAnalyzers (no files/folders
                    # declared). The first init() to accept the folder wins.
                    notable, notable_cls = self._match_generic(folder_path, "")
                if notable:
                    dirs.remove(folder)  # don't visit folder
            for filename in files:
                file_cls = self.files.get(filename)
                if file_cls and file_cls not in notables_found:
                    notable_cls = file_cls
                    notable = notable_cls.init(rel_root, filename)
                if not notable:
                    notable, notable_cls = self._match_generic(rel_root, filename)
            if notable:
                notables.append(notable)
                assert notable_cls
                notables_found.append(notable_cls)
        return notables

    def analyze_path(
        self, file_path: str, root_dir: str = ""
    ) -> List[RepositoryAnalyzer]:
        """Analyze a single file or directory path for notables.

        If the path points to a directory under root_dir, delegates to analyze_local().
        Otherwise, matches the filename against registered Notable classes.

        Args:
            file_path: Relative path to analyze (e.g. "path/to/Dockerfile").
            root_dir: Root directory of the repository on disk (for directory analysis).

        Returns:
            List of RepositoryAnalyzer instances found (empty if no match).
        """
        # If root_dir is available and the path is a directory, walk it
        if root_dir:
            full_path = os.path.join(root_dir, file_path)
            if os.path.isdir(full_path):
                return self.analyze_local(root_dir, full_path)

        # Try to match a single file or folder name
        dirname, filename = os.path.split(file_path)
        notable_cls = self.files.get(filename) or self.folders.get(filename)
        if notable_cls:
            notable_inst = notable_cls.init(dirname, filename)
            if notable_inst:
                return [notable_inst]
        # Fall back to generic RepositoryAnalyzers.
        generic_inst, _ = self._match_generic(dirname, filename)
        if generic_inst is not None:
            return [generic_inst]
        return []

    def analyze_repo_tree(
        self,
        root_path: str,
        children: List[IndexObject],
        notables: List[RepositoryAnalyzer],
        depth=-1,
    ):
        descend: List[IndexObject] = []
        if depth > self.max_analyze_depth:
            return descend
        notables_found: List[Type[RepositoryAnalyzer]] = []
        for item in children:
            notable = None
            notable_cls = None
            dirname, filename = os.path.split(item.path)
            if item.type == "tree":
                notable_cls = self.folders.get(filename)
                digest = f"git:tree:{item.hexsha}"
                if notable_cls:
                    # XXX if notable_cls not in notables_found:
                    notable = notable_cls.init(cast(str, item.path), "", digest)
                if not notable:
                    notable, notable_cls = self._match_generic(
                        cast(str, item.path), "", digest
                    )
                if not notable:
                    descend.append(item)
            elif item.type == "blob":
                notable_cls = self.files.get(filename)
                digest = f"git:blob:{item.hexsha}"
                if notable_cls:  # XXX and notable_cls not in notables_found:
                    notable = notable_cls.init(dirname, filename, digest)
                if not notable:
                    notable, notable_cls = self._match_generic(
                        dirname, filename, digest
                    )
            if notable:
                notables.append(notable)
                assert notable_cls
                notables_found.append(notable_cls)
        return descend


Analyze_Options = Literal["yes", "no", "save-only", "default", "metadata", "local"]

# (repository url, branch, whether it's for a new clone) -> the path of its checkout
RepoLocator = Callable[[str, str, bool], str]


def _refreshed_unchanged(before: Dict[str, Any], refreshed: Repository) -> bool:
    """True if a metadata refresh left the record as it was (``before``, as a
    dict), ignoring what only analysis sets (``contains``) and the record's
    provenance."""

    after = refreshed.asdict()
    for record in (before, after):
        record.pop("contains", None)
        metadata = record.get("metadata")
        if isinstance(metadata, dict):
            metadata.pop("discovery", None)
    return before == after


def _remotes_of(
    repo: GitRepo, repo_info: Repository, canonical_urls: Dict[str, str]
) -> List[str]:
    """The names of ``repo``'s remotes for ``repo_info``'s repository or the
    one it mirrors, including a remote named after a repository host in
    ``canonical_urls`` (its ``canonical_url`` by name) that maps its url to
    one of them."""

    def key(url: str) -> str:
        return get_repository_url(url).removesuffix(".git")

    def canonical(remote: git.Remote) -> str:
        if remote.name not in canonical_urls:
            return ""
        url = normalize_git_url(remote.url)
        return key(canonize_url(canonical_urls[remote.name], url))

    wanted = {key(url) for url in (repo_info.url, repo_info.mirror_of) if url}
    return [
        remote.name
        for remote in repo.repo.remotes
        if remote.url and (key(remote.url) in wanted or canonical(remote) in wanted)
    ]


class Directory(_LocalGitRepos):
    """Drives analysis: clones repositories, runs the analyzers matching their
    files, and hands the records they produce to :py:attr:`db`.

    The records themselves live in the ``db``, which is what analyzers are
    given -- this class is the local git working area around it.
    """

    DEFAULT_NAME = "cloudmap.yml"

    def __init__(
        self,
        cloudmap: "CloudMap",
        db: CloudMapStore,
        local_repo_root: str = "",
        skip_analysis=False,
        repo_locator: Optional[RepoLocator] = None,
        shared: bool = False,
    ) -> None:
        # Where a repository's checkout goes, instead of under local_repo_root.
        self.repo_locator = repo_locator
        # see CloudMap's `shared`
        self.shared = shared
        # the working dirs of the checkouts this directory cloned
        self._cloned: Set[str] = set()
        # `store` is where records live: a local document, or a
        # `CloudMapProxy` standing in for one when the cloudmap is served by an
        # upstream server, so nothing here has to know the difference.
        self.store = db
        # `context` is what analyzers -- and the repository host code that runs
        # them -- read and write through. Always the tracking context, never
        # the store: it attributes records to the url being analyzed, and it
        # exposes only `AnalyzerContext`, so an analyzer can neither persist
        # the cloudmap nor reach the `CloudMap` that owns it.
        self.context = ProvenanceTrackingContext(db)
        self.context.logger = cloudmap.logger
        self.context.do_analysis = not skip_analysis
        self.tmp_dir: Optional[tempfile.TemporaryDirectory] = None
        self.cloudmap = cloudmap
        # urls of forks and mirrors imported since `compare_forks` last ran
        self._forks: Set[str] = set()
        # see `CloudMapRepositoryConfig.local_cloudmap`
        self.local_cloudmap = ""
        _LocalGitRepos.__init__(self, local_repo_root, cloudmap.logger)

        # Start with default Notable classes and add custom analyzers from cloudmap.
        # Only RepositoryAnalyzer subclasses go through RepositoryAnalyzer;
        # URLAnalyzer subclasses live on cloudmap.url_analyzers instead.
        from .analyzers import Analyzers

        notable_classes: List[Type[RepositoryAnalyzer]] = list(Analyzers)
        # note: these will override built-in analyzers if they register the same files and folders types
        notable_classes.extend(
            cls
            for cls in cloudmap.custom_analyzers
            if issubclass(cls, RepositoryAnalyzer)
            and cloudmap.lifecycle_of(cls) == "analysis"
        )

        self.analyzer = AnalyzerRegistry(notable_classes, self.logger)

    def _set_repos(self, root: str) -> None:
        # with a locator there's no need to search the whole root for repositories
        super()._set_repos("" if self.repo_locator else root)
        self.repos_root = root
        if self.cloudmap.local_env:
            for repo in self.cloudmap.local_env._get_repos(True):
                if isinstance(repo, GitRepo):
                    self._add_repo(repo)

    @property
    def do_analysis(self) -> bool:
        """Whether cross-referenced urls are analyzed rather than recorded as
        stubs. Lives on the ``db`` because that's what analyzers read it from."""
        return self.context.do_analysis

    @do_analysis.setter
    def do_analysis(self, value: bool) -> None:
        self.context.do_analysis = value

    def find_local_repos_for_host(
        self, host: "RepositoryHost"
    ) -> Iterator[Tuple[git.Remote, GitRepo, Repository]]:
        """for each repo that matches host.host and host.namespace, yield matching remote and Repository"""
        for url, remotes in self.remotes.items():
            repo_info = self.context.get_repository(url)
            if repo_info and host.has_repository(repo_info):
                remote = self._choose_remote(remotes, host.name)
                working_dir = cast(str, remote.repo.working_tree_dir).rstrip("/")
                yield remote, self.repos[working_dir], repo_info

    def find_mismatched_repo(self, host: "RepositoryHost") -> Optional[GitRepo]:
        for remote, repo, repo_info in self.find_local_repos_for_host(host):
            if repo.revision != repo_info.branches["main"]:
                return repo
        return None

    def merge_from_host(self, host: "RepositoryHost") -> None:
        """For each local repo that has a remote that matches the repository host, pull the default branch."""
        for remote, repo, repo_info in self.find_local_repos_for_host(host):
            default_branch = repo_info.get_default_branch()
            host_branch = f"{remote.name}/{default_branch}"
            if host_branch not in remote.repo.git.branch(r=True).split():
                continue
            # untracked files don't count, as in the import
            if repo.is_dirty():
                self.logger.warning(
                    "%s has uncommitted changes, so it isn't fast-forwarded",
                    repo.working_dir,
                )
                continue
            gitrepo = remote.repo
            if default_branch in gitrepo.heads and not gitrepo.is_ancestor(
                gitrepo.heads[default_branch].commit, gitrepo.commit(host_branch)
            ):
                # the push rule decides what to do with it
                self.logger.warning(
                    "%s in %s has diverged from %s, so it isn't fast-forwarded",
                    default_branch,
                    repo.working_dir,
                    host_branch,
                )
                continue
            if self.cloudmap.dryrun:
                up_to_date = (
                    default_branch in gitrepo.heads
                    and gitrepo.heads[default_branch].commit
                    == gitrepo.commit(host_branch)
                )
                # a merge that changes nothing only shows at verbose level
                log = self.logger.verbose if up_to_date else self.logger.info
                log(
                    "dry run: would have merged %s into %s in %s",
                    host_branch,
                    default_branch,
                    repo.working_dir,
                )
            else:
                remote.repo.git.checkout(default_branch, with_exceptions=True)
                # should be a ff merge
                remote.repo.git.merge(host_branch, ff_only=True, with_exceptions=True)

    def ensure_local(self):
        if not self.repos_root:
            self.tmp_dir = tempfile.TemporaryDirectory(prefix="oc-repo-update-")
            self.repos_root = self.tmp_dir.name
            self.logger.debug(f"setting {self.tmp_dir.name} as repo_root")

    def cleanup_local(self):
        if self.tmp_dir:
            self.tmp_dir.cleanup()

    def _locate(self, url: str, clone: bool) -> str:
        assert self.repo_locator
        record = self.context.get_repository(url)
        branch = record.get_default_branch() if record else "main"
        return self.repo_locator(url, branch, clone)

    def find_repo(self, url: str, hint: str) -> Optional[GitRepo]:
        repo = super().find_repo(url, hint)
        if repo or not self.repo_locator:
            return repo
        path = self._locate(url, False)
        if not os.path.isdir(os.path.join(path, ".git")):
            return None
        located = GitRepo(git.Repo(path))
        wanted = get_repository_url(url)
        remotes = [remote.url for remote in located.repo.remotes if remote.url]
        if not any(get_repository_url(remote) == wanted for remote in remotes):
            # a checkout of another repository
            return None
        if self.shared and any(urlparse(remote).username for remote in remotes):
            # on a shared server, one cloned with someone's credentials
            return None
        self._add_repo(located)
        return super().find_repo(url, hint)

    def clone_repo(
        self, repo_info: Repository, url: str, env: Optional[Dict[str, str]] = None
    ) -> GitRepo:
        """Clone ``repo_info`` from ``url``, or its own url, with ``env``, or
        :py:meth:`git_env`, added to git's environment."""
        if self.repo_locator:
            download_path = self._locate(repo_info.url, True)
        else:
            assert self.repos_root
            download_path = str(Path(self.repos_root) / repo_info.path)
            if os.path.exists(download_path) and os.listdir(download_path):
                # the same path on another host
                host = urlparse(repo_info.url).netloc
                download_path = str(Path(self.repos_root) / host / repo_info.path)
        clone_url = url or repo_info.git_url()
        self.logger.verbose(f"cloning {sanitize_url(clone_url)} to {download_path}")
        repo = git.Repo.clone_from(
            clone_url,
            download_path,
            env=self.git_env(clone_url) if env is None else env,
        )
        gitrepo = GitRepo(repo)
        self._cloned.add(gitrepo.working_dir)
        self._add_repo(gitrepo)
        return gitrepo

    def git_env(self, url: str) -> Dict[str, str]:
        """The environment for a git command on ``url``: the request's
        credentials for its host, if any, and on a shared server, symlinks
        checked out as plain files."""
        env: Dict[str, str] = {}
        if self.shared:
            env.update(git_config_env([("core.symlinks", "false")], os.environ))
        credentials = request_credentials_for(url)
        if credentials:
            env.update(credentials_env(url, *credentials, {**os.environ, **env}))
        return env

    def may_update(self, repo: GitRepo) -> bool:
        """Whether analysis may fetch into, or check out in, ``repo``: on a
        shared server, only a checkout this directory cloned."""
        return not self.shared or repo.working_dir in self._cloned

    def analyze_repo(
        self, repo_info: Repository, repo: GitRepo
    ) -> List[RepositoryAnalyzer]:
        notables: List[RepositoryAnalyzer] = []

        root = repo.repo.head.commit.tree
        items = [root]
        seen = set()
        while items:
            item = items.pop(0)
            # sort so blobs are before trees
            children = sorted(
                root._get_intermediate_items(item), key=attrgetter("type")
            )
            # analyze return trees to descend into
            # XXX track and pass depth argument
            for tree in self.analyzer.analyze_repo_tree(
                repo.working_dir, children, notables
            ):
                if tree.type == "tree" and tree not in seen:
                    items.append(tree)
                    seen.add(tree)
        return notables

    def maybe_analyze(
        self,
        repo_info: Repository,
        repo: GitRepo,
        previous_contains: TypedUrls,
        paths: Optional[List[str]] = None,
    ) -> Optional[List[RepositoryAnalyzer]]:
        if self.do_analysis:
            try:
                return self.analyze(repo_info, repo, paths)
            except Exception:
                # restore previous
                repo_info.contains = previous_contains
                self.logger.error(
                    "Unexpected error analyzing %s.", repo_info.url, exc_info=True
                )
        # no analysis happened, preserve previous analysis
        repo_info.contains = previous_contains
        return None

    def before_analysis(self, repo_info: Repository) -> None:
        """Run the ``before-analysis`` analyzers, which update ``repo_info``
        in place."""
        for cls in self.cloudmap.custom_analyzers:
            if not issubclass(cls, RepositoryAnalyzer) or (
                self.cloudmap.lifecycle_of(cls) != "before-analysis"
            ):
                continue
            analyzer = cls.init("", "")
            if analyzer is None:
                continue
            self.cloudmap.configure_analyzer(analyzer)
            try:
                ref = self.cloudmap.analyzer_ref(cls)
                with self.context._tracking_analyzer(
                    ref
                ) as facade, self.context._lending(repo_info) as lent:
                    analyzer.analyze(facade, lent, "")
            except Exception:
                self.logger.error(
                    "%s failed for %s", cls.__name__, repo_info.url, exc_info=True
                )

    def note_fork(self, repo_info: Repository) -> None:
        """Have :py:meth:`compare_forks` compare ``repo_info`` with its upstreams,
        if it has any: after the import, which may import or update them too."""
        if repo_info.fork_of or repo_info.mirror_of:
            self._forks.add(repo_info.url)

    def compare_forks(self) -> None:
        """Update ``upstream_refs`` of the repositories given to
        :py:meth:`note_fork` since this last ran."""
        forks, self._forks = self._forks, set()
        for url in sorted(forks):
            repo_info = self.context.get_repository(url)
            if repo_info is not None:
                self.compare_upstreams(repo_info)
        if self.local_cloudmap and self.cloudmap.dryrun:
            self.logger.info(
                "dry run: would have saved local clones to %s", self.local_cloudmap
            )
        elif self.local_cloudmap:
            try:
                self.save_local_repositories(self.local_cloudmap)
            except Exception:
                # a record of local clones, not worth losing the import over
                self.logger.warning(
                    "Could not save local clones to %s",
                    self.local_cloudmap,
                    exc_info=True,
                )

    def save_local_repositories(self, path: str) -> None:
        """Record in the cloudmap file at ``path`` each local clone out of step
        with its remotes (see :func:`.upstream.save_local_clones`)."""
        project_root: Optional[str] = None
        local_env = self.cloudmap.local_env
        if local_env and local_env.project:
            project_root = local_env.project.projectRoot
        save_local_clones(
            os.path.expanduser(path),
            self.repos.values(),
            self.repos_root,
            self.store.get_repository,
            RepositoryHost.MAX_GIT_REFS,
            self.logger,
            project_root=project_root,
            db_dir=self.cloudmap.db_dir,
            backend=self.cloudmap.backend,
            on=self.store if isinstance(self.store, CloudMapDB) else None,
        )

    def compare_upstreams(self, repo_info: Repository) -> None:
        """Set ``repo_info.upstream_refs`` for each of its ``fork_of`` and
        ``mirror_of`` repositories that's in the cloudmap, using local clones of
        them where there are."""
        upstreams = {u for u in (repo_info.fork_of, repo_info.mirror_of) if u}
        clone = self.find_repo(repo_info.url, "")
        for url in sorted(upstreams):
            upstream = self.context.get_repository(url)
            if upstream is None:
                continue
            try:
                repo_info.upstream_refs[url] = compare_with_upstream(
                    repo_info,
                    upstream,
                    clone,
                    self.find_repo(upstream.url, ""),
                    RepositoryHost.MAX_GIT_REFS,
                    repo_info.upstream_refs.get(url),
                )
            except git.GitCommandError:
                self.logger.warning(
                    "Could not compare %s with upstream %s",
                    repo_info.url,
                    url,
                    exc_info=True,
                )
        with self.context._bookkeeping():
            self.context.add_record(repo_info)

    def analyze(
        self,
        repo_info: Repository,
        repo: GitRepo,
        paths: Optional[List[str]] = None,
        keep_existing: bool = False,
    ) -> List[RepositoryAnalyzer]:
        """Run the analyzers matching this repository's files, or just the
        files at ``paths``.

        What each analyzer writes is recorded as its analysis, whether this
        runs as part of analyzing a url or as part of a repository host sync.
        A file no analyzer matches is a generic file artifact. A file whose
        analyzer raises keeps its ``contains`` entries.

        ``keep_existing`` keeps an artifact already in the cloudmap (it has the
        git digest) instead of replacing it.

        A mirror of a repository that analysis has recorded the files of
        (``contains``) isn't analyzed: its artifacts are that repository's, so
        it takes that repository's ``contains``. Otherwise the mirror stands in
        for it.
        """
        mirrored = (
            self.context.get_repository(get_repository_url(repo_info.mirror_of))
            if repo_info.mirror_of
            else None
        )
        if mirrored is not None and mirrored.contains:
            self.logger.verbose(
                "not analyzing %s: it mirrors %s", repo_info.url, mirrored.url
            )
            repo_info.contains = dict(mirrored.contains)
            return []
        if paths is None:
            source = repo_info.source_url()
            done = self.context._repository_analyses.get(source)
            if done is not None:
                self.logger.verbose("already analyzed %s", source)
                notables, failed = done
            else:
                self.logger.verbose("analyzing %s", repo_info.url)
                analyze_queue = self.analyze_repo(repo_info, repo)
                with self.context._tracking_provenance(source):
                    notables, failed = self._analyze_notables(
                        repo_info, repo, analyze_queue, keep_existing
                    )
                self.context._repository_analyses[source] = (notables, failed)
            # a file whose analyzer raised keeps what an earlier analysis found
            repo_info.add_notables(notables, failed)
            return notables
        analyze_queue = [
            notable
            for path in paths
            for notable in self.analyzer.analyze_path(path, repo.working_dir)
            or [RepositoryAnalyzer(*os.path.split(path))]
        ]
        notables, _ = self._analyze_notables(
            repo_info, repo, analyze_queue, keep_existing
        )
        repo_info.update_notables(notables)
        return notables

    def _analyze_notables(
        self,
        repo_info: Repository,
        repo: GitRepo,
        analyze_queue: List[RepositoryAnalyzer],
        keep_existing: bool,
    ) -> Tuple[List[RepositoryAnalyzer], List[str]]:
        """Run the analyzer of each notable in ``analyze_queue``, returning
        those that succeeded and the paths of those that raised."""
        notables: List[RepositoryAnalyzer] = []
        failed: List[str] = []
        context = self.context
        for n in analyze_queue:
            try:
                ref = self.cloudmap.analyzer_ref(type(n))
                self.cloudmap.configure_analyzer(n)
                with context._tracking_analyzer(ref) as facade:
                    with context._tracking_provenance(
                        repo_info.artifact_url(n.path)
                    ), context._lending(repo_info) as lent:
                        found = n.analyze(facade, lent, repo.working_dir)
                    # with keep_existing, a copy it returns of what exists stays
                    # as it is
                    artifact = (
                        context._accept(found, write_back=not keep_existing)
                        if found
                        else None
                    )
                    # looking an existing record up marks it as still in use
                    if artifact is not None and not (
                        keep_existing
                        and isinstance(artifact, Artifact)
                        and context.get_artifact(artifact.url)
                    ):
                        context.add_record(artifact, dependent="owners")
                        url = (
                            artifact.metadata.source_url
                            if isinstance(artifact, Artifact)
                            else ""
                        )
                        if (
                            url
                            and CloudMap._is_git_url(url)
                            and not self.context.get_repository(url)
                        ):
                            self.cloudmap.analyze_url(url, "no")
            except Exception:
                failed.append(n.path)
                self.logger.error(
                    "Unexpected error analyzing notable %s in %s.",
                    n.path,
                    repo_info.url,
                    exc_info=True,
                )
            else:
                notables.append(n)
        return notables, failed


class CloudMapRepositoryConfig(TypedDict, total=False):
    """A cloudmap's repository configuration: a TOSCA repository definition,
    from ``cloudmaps.repositories`` or the environment's ``repositories``."""

    url: str
    revision: str
    clone_root: str
    "Where to clone the repositories the cloudmap syncs."
    local_cloudmap: str
    """A cloudmap file to keep a record in of each local clone with uncommitted
    changes or refs that differ from its remotes'."""
    db_dir: str
    """A directory for the git-sync databases of the cloudmap and its
    ``local_cloudmap``, instead of the project's ``local/``."""
    backend: str
    """``git-sync`` (the default) or ``python``, to keep the cloudmap and its
    ``local_cloudmap`` in :py:class:`CloudMapDB` alone."""


def _backend(name: str, repository: CloudMapRepositoryConfig) -> "Backend":
    """The ``backend`` the repository configuration of cloudmap ``name`` sets."""
    value = repository.get("backend", "git-sync")
    if value == "git-sync":
        return "git-sync"
    if value == "python":
        return "python"
    raise UnfurlError(
        f'cloudmaps.repositories.{name}.backend is "{value}": it must be "git-sync" or "python"'
    )


class CloudMapConfig(NamedTuple):
    """Where a cloudmap is, as :py:meth:`CloudMap.get_config` finds it."""

    url: str
    "The normalized url of the cloudmap's git repository; empty for a local file."
    path: str
    "The cloudmap file's path within the repository, or the local file's path."
    revision: str
    "The branch to use."
    repository: CloudMapRepositoryConfig
    "The cloudmap's repository configuration, or {} if it has none."


def records_subject(verb: str, keys: List[str]) -> str:
    """A commit subject saying ``verb`` was done to the records at ``keys``,
    within the 72 characters git hosts show; the commit's rollup names each
    record."""
    if len(keys) != 1:
        return f"{verb} {len(keys)} records"
    subject = f"{verb} {keys[0]}"
    return subject if len(subject) <= 72 else subject[:71] + "…"


class CloudMap:
    """
    Manages a cloudmap repository with a cloudmap.yaml file.
    Sync operations with a host that has a ``canonical_url`` go through a
    separate branch for that host, which reflects its remote state.
    """

    def __init__(
        self,
        repo: Optional[GitRepo],
        host_branch: str,
        source_branch: str = "main",
        localrepo_root: str = "",
        path: str = "",
        skip_analysis: bool = False,
        commit: bool = False,
        logger=logger,
        local_env: Optional["LocalEnv"] = None,
        db: Optional[CloudMapStore] = None,
        repo_locator: Optional[RepoLocator] = None,
        *,
        db_dir: Optional[str] = None,
        backend: "Backend" = "git-sync",
        shared: bool = False,
        dryrun: bool = False,
    ):
        """Initialize a CloudMap bound to a local cloudmap git checkout.

        Args:
            repo: Local git repository that contains the cloudmap file.
            host_branch:  Working cloudmap branch, ``source_branch`` if empty. A host's
                is ``hosts/{host_name}`` if it has a ``canonical_url``, otherwise
                empty, unless its config sets ``host_branch``.
            source_branch: Source-of-truth cloudmap branch used for exporting to a host.
            localrepo_root: Root directory for local repository clones used by sync.
            path: Path to the cloudmap file, if relative, relative to the ``repo`` root or project root if ``repo`` is None.
            skip_analysis: Skip repository content analysis when True.
            commit: Whether to commit changes to the cloudmap repository after syncing.
            logger: Logger used for cloudmap operations.
            local_env: Optional local environment used for context and config.
            db: The record store this cloudmap reads and writes. Defaults to
                the local document at ``path``; :py:meth:`_get_server` passes a
                :py:class:`~unfurl.cloudmap.proxy.CloudMapProxy`.
            repo_locator: Where to find and clone repositories, instead of
                under ``localrepo_root``.
            db_dir: The directory for git-sync databases, instead of
                ``local/`` (see :py:class:`CloudMapRepositoryConfig`).
            backend: ``python`` to keep the cloudmap in
                :py:class:`CloudMapDB` alone, instead of git-sync.
            shared: Analyze for a request to a server other users share: with
                no credentials from repository host configuration or analyzed
                urls, only the request's, checking symlinks out as plain files,
                and changing no checkout this cloud map didn't clone.
            dryrun: Save, commit, merge and check out nothing, in the cloud
                map's repository or in local clones; log what a sync or
                export would have done instead.
        """
        self.logger = logger
        self.dryrun = dryrun
        self.shared = shared
        # set while an "analyze local" runs: nested analyses don't contact hosts either
        self._local_only = False
        self.host_branch = host_branch or source_branch
        self.source_branch = source_branch
        self.local_env = local_env
        project_path = (
            local_env and local_env.project and local_env.project.projectRoot
        ) or "."
        if os.path.isabs(path):
            filepath = path
        elif repo:
            filepath = str(Path(repo.working_dir) / (path or "cloudmap.yaml"))
        else:
            filepath = str(Path(project_path) / (path or "cloudmap.yaml"))
        # Load custom analyzers after repo is available
        loaded = self._load_custom_analyzers(local_env, project_path, logger)
        self.custom_analyzers: List[Type[Analyzer]] = [a.cls for a in loaded]
        self.analyzer_config: Dict[Type[Analyzer], LoadedAnalyzer] = {
            a.cls: a for a in loaded
        }
        self.repo = repo
        self.commit = commit
        self.db_dir = db_dir
        self.backend: "Backend" = backend

        # URL-based analyzer registry, keyed by URL prefix. Seeded with the
        # built-in OCI/PURL handlers from .analyzers; any custom
        # URLAnalyzer subclasses loaded from cloudmaps.analyzers config
        # are registered as well. Overlapping prefixes are resolved by
        # longest-prefix-wins in match_url_analyzer().
        self.url_analyzers: Dict[str, Type[URLAnalyzer]] = {}
        from .analyzers import URLAnalyzers

        for url_cls in cast("Sequence[Type[URLAnalyzer]]", URLAnalyzers):
            self.register_url_analyzer(url_cls)
        for cls in self.custom_analyzers:
            if issubclass(cls, URLAnalyzer):
                self.register_url_analyzer(cls)

        # built here rather than by the caller: the store keeps a reference to
        # the cloudmap that owns it, which doesn't exist until now
        self._opened_store: Optional[CloudMapDB] = None
        if db is None:
            from .gitsync_db import open_cloudmap_db

            db = open_cloudmap_db(
                filepath,
                local_env.project.projectRoot
                if local_env and local_env.project
                else None,
                logger,
                db_dir=db_dir,
                backend=backend,
            )
            self._opened_store = db
        db.set_cloudmap(self)
        self.directory = Directory(
            self, db, localrepo_root, skip_analysis, repo_locator, shared
        )

    def close(self) -> None:
        """Close the store this cloud map opened. A store passed to it stays open."""
        if self._opened_store is not None:
            self._opened_store.close()
            self._opened_store = None

    def __enter__(self) -> "CloudMap":
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        self.close()

    def register_url_analyzer(self, cls: Type[URLAnalyzer]) -> None:
        """Register a :class:`URLAnalyzer` subclass for each of its ``url_schemes``."""
        for scheme in cls.url_schemes:
            self.url_analyzers[scheme] = cls

    def _collect_origin_urls(self, repository: "Repository") -> Set[str]:
        """Return the normalized set of URLs ``repository`` derives from.

        Starts with the repository's own ``url`` and transitively follows its
        ``fork_of`` and ``mirror_of`` links: for each followed url that has a
        :class:`Repository` record in the cloudmap, its own origins are
        followed too. A ``visited`` set guards against cycles."""
        urls: Set[str] = set()

        def walk(repo: "Repository") -> None:
            for url in (repo.url, repo.fork_of, repo.mirror_of):
                if not url:
                    continue
                norm = normalize_git_url_hard(url)
                if norm in urls:
                    continue
                urls.add(norm)
                # follow the chain when a record exists for the origin url
                origin = self.directory.context.get_repository(url)
                if origin is not None and origin is not repo:
                    walk(origin)

        walk(repository)
        return urls

    def _source_typerefs(
        self, repository: "Repository", source: str
    ) -> Optional[TypeRefs]:
        """Resolve the type references for the pipeline's ``source`` file.

        Looks it up in the repository's ``contains`` map first (keyed by
        relative path), falling back to the type of the source's
        :class:`Artifact` record. Returns ``None`` when neither is found."""
        if ("", source) in repository.contains:
            return repository.contains[("", source)]
        artifact = self.directory.context.get_artifact(repository.artifact_url(source))
        if artifact is not None:
            return artifact.type
        return None

    def _typerefs_match(
        self, wanted: Sequence[TypeRefs], source_types: Optional[TypeRefs]
    ) -> bool:
        """True if any :class:`TypeRefs` in ``wanted`` has all of its type
        names present in ``source_types``.

        The set of available names includes not just the source's own type
        names but also every type they (transitively) extend, resolved via the
        cloudmap's :class:`CloudType` records, so an analyzer keyed on a base
        type also matches a source declaring one of its subtypes."""
        if source_types is None:
            return False
        available: Set[str] = set()
        pending = list(source_types.names())
        while pending:
            name = pending.pop()
            if name in available:
                continue
            available.add(name)
            record = self.directory.context.get_type(name)
            if record is not None:
                pending.extend(record.extends)
        return any(set(tr.names()) <= available for tr in wanted)

    def find_pipeline_analyzers(
        self, repository: "Repository", source: str
    ) -> Optional[Type[PipelineRunAnalyzer]]:
        """Return the first custom :class:`PipelineRunAnalyzer` matching the
        pipeline's ``repository`` and ``source``.

        An analyzer matches when each of its non-empty ``repositories``,
        ``sources``, and ``source_types`` class attributes matches (an empty
        attribute is a wildcard):

        - ``repositories``: any url matches the repository's own ``url`` or a
          repository it transitively derives from (``fork_of`` / ``mirror_of``,
          see :meth:`_collect_origin_urls`), so an analyzer keyed on an upstream
          repository also matches its forks and mirrors.
        - ``sources``: any path equals ``source``.
        - ``source_types``: any entry's type names are all present in the
          source file's type references (see :meth:`_source_typerefs`)."""
        candidates = self._collect_origin_urls(repository)
        source_types: Optional[TypeRefs] = None
        source_types_resolved = False
        for cls in self.custom_analyzers:
            if not (isinstance(cls, type) and issubclass(cls, PipelineRunAnalyzer)):
                continue
            if cls.repositories and not any(
                normalize_git_url_hard(r) in candidates for r in cls.repositories
            ):
                continue
            if cls.sources and source not in cls.sources:
                continue
            if cls.source_types:
                if not source_types_resolved:
                    source_types = self._source_typerefs(repository, source)
                    source_types_resolved = True
                if not self._typerefs_match(cls.source_types, source_types):
                    continue
            return cls
        return None

    def match_url_analyzer(self, url: str) -> Iterator[Type[URLAnalyzer]]:
        """Yield every registered analyzer whose URL prefix matches ``url``,
        ordered longest-prefix-first.

        Multiple analyzers can match (e.g. both ``"pkg:oci"`` and ``"pkg:"``
        match ``"pkg:oci/..."``); :meth:`analyze_url` walks them in order and
        falls back to the next when one declines via ``init_from_url``
        returning ``None``.
        """
        matches = [
            (prefix, cls)
            for prefix, cls in self.url_analyzers.items()
            if url.startswith(prefix)
        ]
        matches.sort(key=lambda item: len(item[0]), reverse=True)
        for _prefix, cls in matches:
            yield cls

    @staticmethod
    def _checkout_cloudmap(
        local_env: "LocalEnv",
        url: str,
        revision: str,
        host_branch: str,
        logger=logger,
        dryrun: bool = False,
    ) -> Tuple[GitRepo, str]:
        """Clone or checkout the cloudmap repository locally.

        If host_branch is provided, checkout that branch. If the host branch does
        not exist yet on the remote, it is created from ``revision``.
        With ``dryrun``, an existing clone is used on the branch it is on, and
        a new clone gets no branch created.

        Returns:
            Tuple[GitRepo, str]: The checked out local repository and the host branch name, if set.
        """
        if dryrun:
            existing = local_env.find_repo(url)
            if isinstance(existing, GitRepo):
                branch = (
                    "" if not host_branch or host_branch == revision else host_branch
                )
                wanted = branch or revision or existing.default_branch
                if wanted and existing.active_branch != wanted:
                    logger.info(
                        "dry run: would have checked out %s in %s, reading the cloud map on %s instead",
                        wanted,
                        existing.working_dir,
                        existing.active_branch or "a detached head",
                    )
                return existing, branch
        # XXX what if branch only exists locally?
        if not host_branch or host_branch == revision:
            branch = ""
            branch_exists = True
            if not revision:
                # a clone a sync left on another host's branch goes back to the default
                local_repo = local_env.find_repo(url)
                if isinstance(local_repo, GitRepo):
                    revision = local_repo.default_branch
        else:
            branch = host_branch
            local_repo = local_env.find_repo(url, branch)
            if (
                local_repo
                and isinstance(local_repo, GitRepo)
                and branch in local_repo.repo.branches
            ):
                branch_exists = True
            else:
                try:
                    branch_exists = bool(
                        git.cmd.Git().ls_remote(url, branch, heads=True)
                    )
                except Exception:
                    raise UnfurlError(
                        f'Error trying to access cloudmap git repository at "{url}"',
                        saveStack=True,
                    )
            logger.verbose(
                f"Using {'existing' if branch_exists else 'new'} branch {branch} for cloudmap."
            )

        if branch_exists:  # branch exists
            # clone or checkout branch
            repo, _, _ = local_env.find_or_create_working_dir(url, branch or revision)
        elif dryrun:
            logger.info(
                "dry run: would have created branch %s for the cloud map", branch
            )
            repo, _, _ = local_env.find_or_create_working_dir(url, revision)
        else:
            # clone or checkout main and create branch
            repo, _, _ = local_env.find_or_create_working_dir(
                url, revision, checkout_args=dict(b=branch)
            )

        if not isinstance(repo, GitRepo):
            # XXX add find_or_create_working_dir variant that always returns GitRepo
            raise UnfurlError(f"couldn't clone {url}")

        # the clone counts as at the revision when it's at the same commit, but
        # a sync commits to whichever branch it's on
        wanted = branch or revision
        if (
            branch_exists
            and wanted
            and repo.active_branch != wanted
            and (
                wanted in repo.repo.heads
                or any(
                    ref.remote_head == wanted
                    for remote in repo.repo.remotes
                    for ref in remote.refs
                )
            )
        ):
            if repo.is_dirty():
                logger.warning(
                    "%s has uncommitted changes, so it stays on %s instead of %s",
                    repo.working_dir,
                    repo.active_branch or "a detached head",
                    wanted,
                )
            else:
                repo.checkout(wanted)

        return repo, branch

    @staticmethod
    def server_proxy(
        local_env: "LocalEnv",
        name: str,
        params: Sequence[Tuple[str, str]] = (),
        logger=logger,
    ) -> Optional["CloudMapProxy"]:
        """A new proxy to the upstream server configured for ``name``, whose
        requests also carry the query parameters ``params``, or None when no
        server is configured for it."""
        env_context = local_env.get_context()
        environment = env_context.get("cloudmaps", {})
        server = environment.get("servers", {}).get(name)
        url = ""
        if server:
            server = local_env.map_value(server, env_context.get("variables"))
            url = server.get("url")
        else:
            server = {}
            if name != "cloudmap":
                parts = urlparse(name)
                if (
                    parts.scheme
                    and not CloudMap._is_git_url(name)
                    and parts.hostname not in ("github.com", "gitlab.com")
                ):
                    url = name
        if not url:
            return None
        from .proxy import CloudMapProxy

        return CloudMapProxy(
            url,
            username=server.get("username"),
            private_token=server.get("password"),
            timeout=server.get("timeout"),
            params=params,
            logger=logger,
        )

    @classmethod
    def _get_server(
        cls,
        local_env: "LocalEnv",
        name: str,
        clone_root: Optional[str] = None,
        host_branch: str = "",
        skip_analysis: bool = False,
        commit: bool = False,
        logger=logger,
        path: str = "",
    ) -> Optional["CloudMap"]:
        """The cloudmap served by the upstream server configured for ``name``,
        its file at ``path`` if given.

        Its records are accessed through a :py:class:`~unfurl.cloudmap.proxy.CloudMapProxy`
        standing in for a local :py:class:`~unfurl.cloudmap.db.CloudMapDB`:
        nothing is cloned and records are POSTed rather than committed.

        Returns None when no server is configured for ``name``.
        """
        params = [("cloudmap_path", path)] if path else []
        proxy = cls.server_proxy(local_env, name, params, logger=logger)
        if proxy is None:
            return None
        return CloudMap(
            None,  # nothing to clone: the cloudmap is on the server
            host_branch,
            localrepo_root=clone_root or "",
            skip_analysis=skip_analysis,
            commit=commit,
            logger=logger,
            local_env=local_env,
            db=proxy,
        )

    @classmethod
    def from_name(
        cls,
        local_env: "LocalEnv",
        name: str,
        clone_root: Optional[str],
        host_branch: str,
        skip_analysis: bool,
        commit: bool,
        logger=logger,
        use_server: bool = False,
        path: str = "",
        dryrun: bool = False,
    ) -> "CloudMap":
        """Open the cloudmap named ``name``, its file at ``path`` instead of
        the configured one if given.

        ``use_server`` opts in to an upstream cloudmap server when one is
        configured for ``name``: records are POSTed there and nothing is
        cloned. It is off by default because syncing with a repository host
        needs a local clone -- :py:meth:`to_host` merges the host branch into
        the source branch and commits, which only a checkout can do.
        ``dryrun`` opens it for a dry run: see :py:class:`CloudMap`.
        """
        if use_server:
            cloudmap = cls._get_server(
                local_env,
                name,
                clone_root,
                host_branch,
                skip_analysis,
                commit,
                logger,
                path,
            )
            if cloudmap is not None:
                return cloudmap
        url, configured_path, revision, repository = cls.get_config(local_env, name)
        path = path or configured_path
        if not url:
            # create or use cloudmap file in the project repo
            repo, path = cls._local_cloudmap_path(local_env, path)
            if repo:
                revision = host_branch = repo.active_branch
            else:
                host_branch = ""
        else:
            repo, host_branch = cls._checkout_cloudmap(
                local_env, url, revision, host_branch, logger, dryrun=dryrun
            )
        if clone_root is None:
            local_repo_root = cls._configured_path(local_env, repository.get("clone_root"))
        else:
            local_repo_root = clone_root
        db_dir = cls._configured_path(local_env, repository.get("db_dir"))
        backend = _backend(name, repository)

        cloud_map = CloudMap(
            cast(Optional[GitRepo], repo),
            host_branch,
            revision,
            local_repo_root,
            path,
            skip_analysis,
            commit,
            logger,
            local_env,
            db_dir=db_dir or None,
            backend=backend,
            dryrun=dryrun,
        )
        cloud_map.directory.local_cloudmap = cls._configured_path(
            local_env, repository.get("local_cloudmap")
        )
        return cloud_map

    @staticmethod
    def _load_custom_analyzers(
        local_env: Optional["LocalEnv"],
        base_dir: str,
        logger,
    ) -> List["LoadedAnalyzer"]:
        """The analyzers the ``cloudmaps.analyzers`` config lists, skipping
        (with a warning) entries that are invalid or repeat a class."""
        loaded: List[LoadedAnalyzer] = []
        if not local_env:
            return loaded
        cloudmaps_config = local_env.get_context().get("cloudmaps", {})
        for entry in cloudmaps_config.get("analyzers", []):
            analyzer = LoadedAnalyzer.load(entry, base_dir, logger)
            if analyzer is None:
                continue
            if any(a.cls is analyzer.cls for a in loaded):
                logger.warning(
                    f"Skipping analyzer config entry {entry!r}: "
                    f"{analyzer.cls.__name__} is already configured"
                )
                continue
            loaded.append(analyzer)
        return loaded

    def lifecycle_of(self, cls: Type[Analyzer]) -> AnalyzerLifecycle:
        """The ``lifecycle`` of ``cls``'s config entry, ``analysis`` if it has
        none."""
        entry = self.analyzer_config.get(cls)
        return entry.lifecycle if entry else "analysis"

    def analyzer_ref(self, cls: Type[Analyzer]) -> AnalyzerRef:
        """How a record's sources name the analyzer ``cls``."""
        entry = self.analyzer_config.get(cls)
        return analyzer_ref(cls, entry.file if entry else "")

    def configure_analyzer(self, analyzer: Analyzer) -> None:
        """Give ``analyzer`` the options its config entry has, and the
        analyzer of Unfurl projects the environment to load them in."""
        from .analyzers import UnfurlAnalyzer

        entry = self.analyzer_config.get(type(analyzer))
        analyzer.set_options(copy.deepcopy(entry.options) if entry else {})
        if isinstance(analyzer, UnfurlAnalyzer):
            analyzer.local_env = self.local_env

    @staticmethod
    def _configured_path(local_env: "LocalEnv", value: Optional[str]) -> str:
        """``value``, a path in a cloudmap's repository configuration, with
        ``~`` expanded and, when relative, joined to the root of the project
        the configuration is read from (the home project's without one), or
        "" for none."""
        if not value:
            return ""
        path = os.path.expanduser(value)
        project = local_env.project or local_env.homeProject
        if os.path.isabs(path) or not project:
            return path
        return os.path.normpath(os.path.join(project.projectRoot, path))

    @classmethod
    def _local_cloudmap_path(
        cls, local_env: "LocalEnv", path: str
    ) -> Tuple[Optional[GitRepo], str]:
        """The project's repository, if it has one, and the path relative to its
        root of the cloudmap file at ``path``, a local cloudmap url."""
        assert local_env.project
        repo = local_env.project.project_repoview.repo
        assert repo is None or isinstance(repo, GitRepo)
        return repo, os.path.relpath(
            cls._configured_path(local_env, path), local_env.project.projectRoot
        )

    @classmethod
    def _configured_for(
        cls, local_env: "LocalEnv", filepath: str
    ) -> Optional[Tuple[str, CloudMapRepositoryConfig]]:
        """The name and repository configuration of the cloudmap in
        ``cloudmaps.repositories`` whose file, or ``local_cloudmap``, is
        ``filepath``: a local one as :py:meth:`from_name` opens it, a remote one
        only in a checkout already there."""
        target = os.path.realpath(filepath)
        names: Dict[str, object] = local_env.get_context().get("cloudmaps", {}).get(
            "repositories", {}
        )
        for name in names:
            url, path, _, repository = cls.get_config(local_env, name)
            candidates = []
            if repository.get("local_cloudmap"):
                candidates.append(cls._configured_path(local_env, repository["local_cloudmap"]))
            local_file = cls._get_local_file(local_env, url, path)
            if local_file:
                candidates.append(local_file)
            if any(os.path.realpath(CloudMapDB.resolve_file(c)) == target for c in candidates):
                return name, repository
        return None

    @classmethod
    def _get_local_file(cls, local_env: "LocalEnv", url: str, path: str) -> Optional[str]:
        """The file of the cloudmap :py:meth:`get_config` gives as ``url`` and
        ``path``: in the project for a local one, else in a checkout already
        there, if there is one."""
        if not url:
            if not local_env.project:
                return None
            repo, relative = cls._local_cloudmap_path(local_env, path)
            root = repo.working_dir if repo else local_env.project.projectRoot
            return os.path.join(root, relative)
        checkout = local_env.find_repo(url)
        return os.path.join(checkout.working_dir, path) if checkout else None

    @classmethod
    def get_db_location(
        cls, local_env: "LocalEnv", name: str
    ) -> Optional[Tuple[str, str]]:
        """The working tree git-sync opens for the cloudmap named ``name`` and
        the path of its database, as :py:meth:`from_name` opens them, without
        cloning: ``None`` for a cloudmap kept without git-sync or not checked
        out here.

        Raises:
            UnfurlError: For an unknown ``backend`` in its configuration.
        """
        from .gitsync_db import _db_path, _root

        url, path, _, repository = cls.get_config(local_env, name)
        if _backend(name, repository) == "python":
            return None
        filepath = cls._get_local_file(local_env, url, path)
        if not filepath:
            return None
        project_root = local_env.project.projectRoot if local_env.project else None
        filepath = CloudMapDB.resolve_file(filepath, project_root)
        db_dir = cls._configured_path(local_env, repository.get("db_dir")) or None
        return _root(filepath, project_root), _db_path(filepath, project_root, db_dir)

    @classmethod
    def get_config(cls, local_env: "LocalEnv", name: str) -> CloudMapConfig:
        """name is a cloudmap url or a named cloudmap repository."""
        environment = local_env.get_context().get("cloudmaps", {})
        # for now name is just the name of repository
        repository: Optional[CloudMapRepositoryConfig] = environment.get(
            "repositories", {}
        ).get(name)
        if not repository or "url" not in repository:
            repositories, _ = local_env.get_repositories_and_package_specs()
            env_repository = repositories.get(name)
            if repository and env_repository:
                repository.update(env_repository)
            else:
                repository = env_repository
        if repository:
            cloudmap_url = repository["url"]
        else:
            if name == "cloudmap":
                cloudmap_url = DEFAULT_CLOUDMAP_REPO
            else:
                # assume name is an url or local path
                cloudmap_url = name
            repository = {}
        if not urlparse(cloudmap_url).scheme:
            # url is a local path return as path
            # so we create a new cloudmap file
            return CloudMapConfig(
                "", cloudmap_url, repository.get("revision", "main"), repository
            )
        else:
            url, path, revision = split_git_url(cloudmap_url)
            if url.startswith("file:") and not url.startswith("file://"):
                # a relative file: url is relative to the project, as a path is
                url = "file:" + cls._configured_path(local_env, url[len("file:") :])
            return CloudMapConfig(
                normalize_git_url(url),
                path,
                revision or repository.get("revision", "main"),
                repository,
            )

    @staticmethod
    def _find_host_config(
        hosts: Dict[str, HostConfig],
        host_name: str,
        path: str = "",
    ) -> Tuple[str, Optional[HostConfig]]:
        """Find the best matching host config for a given hostname.

        When multiple host configs share the same hostname, the one whose URL
        path is the longest prefix of *path* wins.  This lets narrower configs
        (e.g. ``https://gitlab.com/myorg``) take priority over broader ones
        (e.g. ``https://gitlab.com``).
        """
        best_name = ""
        best_config: Optional[HostConfig] = None
        best_match_len = -1
        for name, host_config in hosts.items():
            if "url" not in host_config:
                continue
            host_parsed = urlparse(host_config["url"])
            if host_parsed.hostname != host_name:
                continue
            host_path = host_parsed.path.strip("/")
            if not host_path:
                # Host with no path matches anything but with lowest priority
                if best_match_len < 0:
                    best_name, best_config, best_match_len = name, host_config, 0
            elif path.startswith(host_path) or path.startswith(host_path + "/"):
                if len(host_path) > best_match_len:
                    best_name, best_config, best_match_len = (
                        name,
                        host_config,
                        len(host_path),
                    )
            elif best_match_len < 0:
                # No path match yet; keep as fallback over nothing
                best_name, best_config, best_match_len = name, host_config, 0
        return best_name, best_config

    @classmethod
    def get_host(
        cls,
        local_env: "LocalEnv",
        name: str,
        namespace: str,
        repos_root: str,
        visibility: Optional[str] = None,
        repo_filter: str = "",
        credentials: bool = True,
    ) -> RepositoryHost:
        """
        Find a repository host in the cloudmap config with a hostname matching the given URL
        and return a RepositoryHost instance with repo_filter set to the URL.

        Args:
            local_env: The local environment containing cloudmap configuration
            name: Name of the host config or url with optional credentials
            namespace: Optional namespace to filter repositories
            repos_root: Optional root directory for local repositories
            visibility: Optional visibility filter for repositories
            repo_filter: Optional repository identifier to match and use as repo_filter
            credentials: False to drop the credentials in the host's config and url
        Returns:
            RepositoryHost instance
        """
        environment = local_env.get_context().get("cloudmaps", {})
        hosts = environment.get("hosts", {})
        host_config: Optional[HostConfig] = hosts.get(name)
        configured = host_config is not None
        if host_config is None:
            if name == "local":
                host_config = LocalHostConfig(
                    type="local", clone_root=repos_root, url=""
                )
            elif ":" in name:
                # name is an url
                # try to find a matching host config for the url, otherwise create new host config on the fly
                url = name
                parts = urlparse(url)
                path = parts.path.strip("/")
                hostname = parts.hostname
                if parts.scheme == "file":
                    host_config = LocalHostConfig(
                        type="local", clone_root=repos_root or parts.path, url=""
                    )
                    name = ""
                else:
                    if not hostname:
                        raise UnfurlError(f"invalid url for host: {url}")
                    hosts = local_env.map_value(
                        hosts, local_env.get_context().get("variables")
                    )
                    name, host_config = cls._find_host_config(hosts, hostname, path)
                    configured = host_config is not None
                if host_config is None:
                    assert hostname
                    if hostname.endswith("github.com"):
                        host_type = "github"
                    elif hostname.endswith("gitlab.com"):
                        host_type = "gitlab"
                    elif hostname.endswith("unfurl.cloud"):
                        host_type = "unfurl.cloud"
                    else:
                        host_type = "local"
                    if parts.scheme in ("git", "ssh"):
                        url = url.replace(parts.scheme, "https", 1)
                    host_config = HostConfig(type=host_type, url=url)  # type: ignore
                    # set name to empty so we don't create a branch like "hosts/github.com"
                    name = ""
                if not repo_filter and "/" in path:
                    # find host config that matches this hostname and set this url as its repo_filter
                    repo_filter = url
                elif not namespace and path:
                    namespace = path
            else:
                raise UnfurlError(f"no repository host named {name} found")
        else:
            host_config = local_env.map_value(
                host_config, local_env.get_context().get("variables")
            )
        assert host_config
        if not credentials:
            host_config = host_config.copy()
            host_config.pop("user", None)
            host_config.pop("password", None)
            host_config["url"] = sanitize_url(host_config["url"], False)
        if visibility:
            host_config["visibility"] = visibility
        clone_root = repos_root
        if configured and not clone_root and host_config["type"] == "local":
            clone_root = cls._configured_path(
                local_env, cast(LocalHostConfig, host_config).get("clone_root")
            )
        return cls.make_host(host_config, name, namespace, repo_filter, clone_root)

    @classmethod
    def make_host(
        cls,
        host_config: HostConfig,
        name: str = "",
        namespace: str = "",
        repo_filter: str = "",
        clone_root: str = "",
        logger=logger,
    ) -> RepositoryHost:
        logger.info(f'Using repository host: "{name}"')
        if host_config["type"] == "local":
            clone_root = (
                clone_root or cast(LocalHostConfig, host_config).get("clone_root") or ""
            )
            return LocalRepositoryHost(
                name,
                clone_root,
                namespace,
                repo_filter,
                logger,
                host_config,
            )
        elif host_config["type"] == "github":
            if not name:
                name = urlparse(host_config["url"]).hostname or ""
                assert name
            # imported here: PyGithub and python-gitlab take about half a second to import
            from .github import GithubManager

            if GithubManager is None:
                raise ImportError(
                    "PyGithub is required for GitHub integration. "
                    "Install it with: pip install PyGithub"
                )
            return GithubManager(name, host_config, namespace, repo_filter, logger)

        assert host_config["type"] in ["gitlab", "unfurl.cloud"]
        if not name:
            name = urlparse(host_config["url"]).hostname or ""
            assert name
        from .gitlab import GitlabManager

        return GitlabManager(name, host_config, namespace, repo_filter, logger)

    @staticmethod
    def _is_git_url(url: str) -> bool:
        """Return True if the URL looks like a git repository URL."""
        parts = urlparse(url)
        scheme = parts.scheme
        if scheme == "git" or scheme.startswith("git+"):
            return True
        if parts.path.endswith(".git"):
            return True
        if parts.hostname == "github.com" and parts.path.strip("/").count("/") == 1:
            return True
        if parts.hostname in ("github.com", "unfurl.cloud") and "/-/" not in parts.path:
            return True
        return False

    def analyze_url(
        self,
        url: str,
        analyze: Analyze_Options = "default",
    ) -> Optional[CloudMapRecord]:
        """Analyze a URL and add the resulting record to the cloudmap.

        Determines the record type based on the URL scheme and structure:

        - Git URLs (git:, git+https:, .git suffix, local paths) → Repository
        - Package URLs (pkg:) → Artifact
        - Everything else → try URL analyzers, default to Service if no takers.

        Each analyzer's writes are recorded as its analysis in the records'
        ``metadata.discovery.sources``, and undo what its earlier analysis of
        the record applied and this one doesn't -- see
        :py:meth:`~unfurl.cloudmap.provenance.ProvenanceTrackingContext.add_record`.

        Args:
            url: The URL to add. Can be a git URL, pkg: PURL, or a service URL.
            analyze: Whether to analyze the repository ("yes", "no", "save-only", "default") (default: "default").
                "metadata" refreshes an existing repository record from its host without
                cloning it, and otherwise acts like "no". "local" analyzes the local
                clone of a repository already in the cloudmap, or a file in it, as the
                clone has it, without contacting its host or fetching.

        Returns:
            If analyze != "yes" return None if the URL is already in the database,
            otherwise, return the Repository, Artifact, or Service that was added (or None if there was an error).
        """
        url, is_local_path = self._normalize_analyzed_url(url)
        source = self._canonical_source(url)
        tracked = self.directory.context
        top_level = not tracked.analyzing
        # each blueprint asks for the repositories it imports, which many share
        repeat = analyze == "yes" and not top_level
        if repeat and source in tracked._nested_analyses:
            return tracked._nested_analyses[source]
        local_run = top_level and analyze == "local"
        if local_run:
            self._local_only = True
        try:
            with tracked._tracking_provenance(source, new_analysis=True):
                record = self._analyze_url(tracked, url, analyze, is_local_path)
                if record is not None and top_level:
                    # what was asked for, whatever its key
                    tracked.add_record(record)
        finally:
            if local_run:
                self._local_only = False
        if repeat:
            tracked._nested_analyses[source] = record
        return record

    def analyze_checkout(
        self, repo_url: str, repo: GitRepo, branch: str, paths: List[str]
    ) -> Optional[Repository]:
        """Analyze a checkout of ``repo_url`` on ``branch`` as it is, without
        fetching or checking out anything.

        Re-analyzes just the files at ``paths`` if each is already an artifact
        in the cloudmap, otherwise the whole repository.
        Off the repository's default branch, artifact urls, ``contains`` keys
        and provenance name ``branch``.

        Returns:
            The repository record, or None if one couldn't be made.
        """
        context = self.directory.context
        self.directory._add_repo(repo)
        repo_info = context.get_repository(self._repository_key(repo_url))
        if repo_info is None:
            record = self.analyze_url(repo_url, "no")
            if not isinstance(record, Repository):
                return None
            repo_info = record
        return self._analyze_checkout_of(repo_info, repo, branch, paths)

    def _analyze_checkout_of(
        self, repo_info: Repository, repo: GitRepo, branch: str, paths: List[str]
    ) -> Repository:
        """:py:meth:`analyze_checkout` once it has ``repo_info``."""
        context = self.directory.context
        default_branch = repo_info.default_branch or repo.default_branch or "main"
        repo_info.revision = "" if branch == default_branch else branch
        try:
            source = repo_info.source_url()
            with context._tracking_provenance(source, new_analysis=True):
                analyzed: Optional[List[str]] = (
                    paths
                    if paths
                    and all(
                        context.get_record("artifacts", repo_info.artifact_url(path))
                        for path in paths
                    )
                    else None
                )
                self.directory.maybe_analyze(
                    repo_info, repo, dict(repo_info.contains), analyzed
                )
                # what the record has besides ``contains`` came from its host
                # or its import, not from analyzing the checkout
                context._produced_elsewhere(repo_info)
                context.add_record(repo_info)
        finally:
            repo_info.revision = ""
        return repo_info

    def update_repository(
        self,
        url: str,
        status: Optional[RepositoryStatus] = None,
        private: Optional[bool] = None,
        moved_to: str = "",
    ) -> Optional[Repository]:
        """Set the given fields on the repository record for ``url`` without
        contacting its host; ``moved_to`` is a URL, recorded under its key.

        Returns:
            The record, or None if it isn't in the cloudmap or already had
            those values.
        """
        context = self.directory.context
        repo_url = split_git_url_with_commit(url)[0]
        record = context.get_repository(self._repository_key(url)) or context.get_repository(
            get_repository_url(repo_url)
        )
        if record is None:
            return None
        before = record.asdict()
        if status is not None:
            record.status = status
        if private is not None:
            record.private = private
        if moved_to:
            record.moved_to = self._repository_key(moved_to)
        if record.asdict() == before:
            return None
        context.add_record(record)
        return record

    def _repository_key(self, url: str) -> str:
        """The key of the repository record for ``url``: a repository host
        keys it under its canonical url."""
        repo_url = split_git_url_with_commit(url)[0]
        canonical_url = get_repository_url(repo_url)
        if not self.local_env:
            return canonical_url
        host = CloudMap.get_host(
            self.local_env,
            repo_url,
            namespace="",
            repos_root=self.directory.repos_root,
            repo_filter=canonical_url,
            credentials=not self.shared,
        )
        return get_repository_url(host.canonize(repo_url))

    @classmethod
    def _canonical_source(cls, url: str) -> str:
        """The form of ``url`` recorded as a discovery source.

        Records are keyed by a repository's canonical ``git://`` URL, so the
        URL they were discovered from is canonicalized to match.
        """
        if not cls._is_git_url(url):
            return url
        base, fragment = split_url_fragment(url)
        return get_repository_url(base) + (f"#{fragment}" if fragment else "")

    def _normalize_analyzed_url(self, url: str) -> Tuple[str, bool]:
        """Resolve ``url`` to the canonical form recorded as a discovery source.

        A path inside a git repository becomes that repository's ``git://`` URL
        and a bare name with no scheme is treated as a container image and
        becomes a ``pkg:oci`` PURL. Anything with a scheme is returned
        unchanged -- records are built from the URL as written, which is where
        a repository's protocols are inferred from (``git+https`` implies
        https). See :py:meth:`_canonical_source` for the form recorded as
        provenance.

        Returns:
            ``(url, from_local_path)``, where ``from_local_path`` marks a path
            that resolved to a git repository -- known to be a repository, so
            the caller can skip the URL-analyzer dispatch as before.
        """
        if urlparse(url).scheme:
            return url, False
        # No scheme - see if it's a local path inside a git repository, unless
        # repositories are located: the server's own files are never analyzed
        repo = (
            not self.directory.repo_locator
            and os.path.exists(url)
            and Repo.find_containing_git_repo(url)
        )
        if repo:
            self.directory._add_repo(repo)
            # don't include "." as a path to examine
            return repo.get_url_with_path(os.path.abspath(url)).rstrip("#:."), True
        self.logger.info(
            "URL %s has no scheme and is not a local path; treating as container image name",
            url,
        )
        return build_oci_purl(ContainerImageParts.split(url)), False

    def _analyze_url(
        self,
        context: ProvenanceTrackingContext,
        url: str,
        analyze: Analyze_Options,
        is_local_path: bool = False,
    ) -> Optional[CloudMapRecord]:
        """Dispatch an already-normalized URL to the record type it names.

        Split out of :py:meth:`analyze_url` so provenance tracking can wrap the
        whole dispatch, including the records analyzers add as side effects.
        """
        parts = urlparse(url)

        if analyze == "local":
            if is_local_path or self._is_git_url(url):
                return self._analyze_local_clone(context, url)
            self.logger.warning(
                "%s isn't a repository or a file in one, so it can't be analyzed locally",
                url,
            )
            return None
        if self._local_only:
            # URL analyzers reach registries and services: a repository goes
            # straight to its clone, anything else keeps what's there
            if is_local_path or self._is_git_url(url):
                return self._add_repository_record(context, url, analyze)
            self.logger.verbose("not analyzing %s in a local analysis", url)
            return (
                context.get_artifact(url)
                or context.get_service(url)
                or context.get_instantiation(url)
            )

        if is_local_path:
            # url is a a local path, assume its repository and skip the URL analyzers
            self.logger.verbose("Analysis is adding a local git repository: %s", url)
            return self._add_repository_record(context, url, analyze)

        if analyze != "yes":
            # unless analyze is "yes", don't add a new record if the URL already exists in the database
            existing = (
                context.get_artifact(url)
                or context.get_service(url)
                or context.get_instantiation(url)
            )
            if existing is not None:
                return None

        # Dispatch URL-based records to a registered URLAnalyzer (covers
        # pkg:oci, pkg:docker, any other pkg:* and custom URL schemes).
        # match_url_analyzer yields every matching analyzer in
        # longest-prefix-first order; we try each until one accepts
        # (init_from_url returning a non-None instance).
        raised = False
        for analyzer_cls in self.match_url_analyzer(url):
            ref = self.analyzer_ref(analyzer_cls)
            record: Optional[CloudMapRecord] = None
            try:
                analyzer = analyzer_cls.init_from_url(url, parts)
                if analyzer is None:
                    continue
                self.configure_analyzer(analyzer)
                self.logger.trace(
                    "Analyzing %s with %s", sanitize_url(url), analyzer_cls.__name__
                )
                with context._tracking_analyzer(ref) as facade:
                    found = analyzer.analyze_url(facade)
                    record = context._accept(found) if found is not None else None
                    if record is not None:
                        context.add_record(record)
            except Exception:
                # the next analyzer tries
                raised = True
                self.logger.error(
                    "%s failed for %s",
                    analyzer_cls.__name__,
                    sanitize_url(url),
                    exc_info=True,
                )
                continue
            if record is not None:
                return record

        if self._is_git_url(url):
            self.logger.verbose(
                "Analysis is adding a git repository: %s", sanitize_url(url)
            )
            return self._add_repository_record(context, url, analyze)

        if raised:
            # a placeholder would make a retry skip the url as already added
            return None

        # Everything else → Service record
        service = Service(url=url)
        context.add_record(service)
        return service

    def _canonical_urls(self) -> Dict[str, str]:
        """The ``canonical_url`` of each repository host configured with one,
        by host name, read from the configuration alone."""
        if not self.local_env:
            return {}
        context = self.local_env.get_context()
        hosts: Dict[str, HostConfig] = context.get("cloudmaps", {}).get("hosts", {})
        canonical_urls: Dict[str, str] = {}
        for name, host_config in hosts.items():
            if host_config.get("canonical_url"):
                canonical_urls[name] = self.local_env.map_value(
                    host_config["canonical_url"], context.get("variables")
                )
        return canonical_urls

    def _analyze_local_clone(
        self, context: ProvenanceTrackingContext, url: str
    ) -> Optional[Repository]:
        """Analyze the local clone of the repository ``url`` names, or just the
        file it names in it, as the clone has it, without contacting the
        repository's host or fetching. A clone with uncommitted changes, or
        commits no remote branch of the repository (or the one it mirrors)
        has, is skipped."""
        repo_url, file_path, _, _ = split_git_url_with_commit(url)
        repo_info = context.get_repository(get_repository_url(repo_url))
        if repo_info is None:
            self.logger.warning(
                "%s isn't in the cloud map, so it can't be analyzed locally",
                sanitize_url(repo_url),
            )
            return None
        repo = self.directory.find_repo(repo_info.url, "")
        if repo is None:
            self.logger.warning(
                "%s has no local clone to analyze", sanitize_url(repo_info.url)
            )
            return None
        if repo.is_dirty():
            self.logger.warning(
                "%s has uncommitted changes, so it isn't analyzed", repo.working_dir
            )
            return None
        remotes = _remotes_of(repo, repo_info, self._canonical_urls())
        if not remotes:
            self.logger.warning(
                "%s has no remote for %s, so it isn't analyzed",
                repo.working_dir,
                sanitize_url(repo_info.url),
            )
            return None
        if not repo.repo.git.for_each_ref(
            "--contains", "HEAD", *(f"refs/remotes/{name}/" for name in remotes)
        ).strip():
            # only what was last fetched from the repository: unpushed work,
            # or work only another remote has, isn't recorded
            self.logger.warning(
                "%s has commits no remote branch has, so it isn't analyzed; push them first",
                repo.working_dir,
            )
            return None
        self.directory._add_repo(repo)
        branch = repo.active_branch or repo_info.get_default_branch()
        return self._analyze_checkout_of(
            repo_info, repo, branch, [file_path] if file_path else []
        )

    def _add_repository_record(
        self,
        context: ProvenanceTrackingContext,
        url: str,
        analyze: Analyze_Options,
    ) -> Optional[Repository]:
        """:py:meth:`_import_repository`, then restore ``do_analysis``, which
        it turns off to analyze just a file."""
        do_analysis = self.directory.do_analysis
        try:
            return self._import_repository(context, url, analyze)
        finally:
            self.directory.do_analysis = do_analysis

    def _import_repository(
        self,
        context: ProvenanceTrackingContext,
        url: str,
        analyze: Analyze_Options,
    ) -> Optional[Repository]:
        host: Optional[RepositoryHost] = None
        repo_url, file_path, revision, commit = split_git_url_with_commit(url)
        canonical_url = get_repository_url(repo_url)
        if file_path and analyze == "default":
            # default to analyzing the file if a file path is specified
            analyze = "yes"
            # don't analyze the whole repo if a file path is specified, just analyze the file
            self.directory.do_analysis = False
        repo_info = context.get_repository(canonical_url)
        if self._local_only and repo_info is not None:
            # a repository a local analysis reaches: its clone, without its host
            if analyze in ("yes", "save-only"):
                return self._analyze_local_clone(context, url)
            return None
        if analyze not in ("yes", "metadata") and repo_info is not None:
            # if not analyzing, return None if the repository already exists
            return None

        download = False
        if analyze == "yes" or analyze == "save-only":
            if not self.directory.repos_root:
                # no download location, so only analyze if the repository is already cloned locally
                if self.directory.find_repo(repo_url, ""):
                    download = True
                else:
                    download = False
                    self.logger.warning(
                        "Cannot analyze %s because the repository is not cloned locally.",
                        repo_url,
                    )

            else:
                download = True
        previous: Optional[Repository] = None
        before: Dict[str, Any] = {}
        if analyze == "metadata" and not self.local_env:
            self.logger.warning(
                "Can't refresh %s: no repository host to read its metadata from",
                sanitize_url(repo_url),
            )
            return None
        if self._local_only:
            # a new repository a local analysis reaches: a record from its URL alone
            download = False
        # re-import the repository if need to analyze it
        if repo_info is None or download or analyze == "metadata":
            # Try to import via a matching repository host
            if self.local_env and not self._local_only:
                host = CloudMap.get_host(
                    self.local_env,
                    repo_url,
                    namespace="",
                    repos_root=self.directory.repos_root,
                    repo_filter=canonical_url,
                    credentials=not self.shared,
                )
                if analyze == "metadata":
                    # the import replaces the record, so keep the one it replaces;
                    # the host may key it under its canonical url
                    previous = context.get_repository(
                        get_repository_url(host.canonize(repo_url))
                    ) or context.get_repository(canonical_url)
                    if previous:
                        # the import updates it in place
                        before = previous.asdict()
                try:
                    # what the host reports is the repository's own record, under
                    # the key the host gives it, whatever url was analyzed
                    with context._tracking_provenance(
                        get_repository_url(host.canonize(repo_url))
                    ):
                        repo_info = host.import_project_url(
                            repo_url,
                            self.directory,
                            download=download,
                        )
                except Exception as e:
                    self.logger.error(
                        "Failed to import project URL %s",
                        sanitize_url(repo_url),
                        exc_info=True,
                    )
                    return None

            if repo_info is None and analyze == "metadata" and previous is not None:
                # the fallback below would replace the record with a bare one
                self.logger.warning(
                    "Can't refresh %s: no repository host to read its metadata from",
                    sanitize_url(repo_url),
                )
                return None

            if previous is not None and repo_info is not None:
                if _refreshed_unchanged(before, repo_info):
                    context.add_record(previous)
                    return None

            if repo_info is None:
                # Fallback: build a minimal Repository from URL components
                parsed = urlparse(canonical_url)
                url_parts = urlparse(url)
                path = parsed.path.lstrip("/")
                if path.endswith(".git"):
                    path = path[:-4]
                name = path.rpartition("/")[2]
                # Infer protocol from the original URL scheme
                protocols: List[str] = []
                scheme = url_parts.scheme
                if "+" in scheme:
                    # e.g. git+https → https, git+ssh → ssh
                    protocols.append(scheme.split("+", 1)[1])
                elif scheme and scheme != "git":
                    protocols.append(scheme)
                repo_info = Repository(
                    url=canonical_url,
                    path=path,
                    name=name,
                    protocols=protocols,
                )
                self.directory.before_analysis(repo_info)
                self.directory.note_fork(repo_info)

            # A repository host adds the record itself while importing, so
            # re-add it here to attribute it to the url being analyzed the same
            # way the fallback above is. Re-adding is a no-op apart from the
            # provenance: `add_record` replaces by key and the stamp is
            # idempotent.
            context.add_record(repo_info)

        if file_path and analyze == "yes":
            local_repo = self.directory.find_repo(repo_info.url, "")
            if not local_repo:
                self.logger.warning(
                    "Cannot analyze %s because the repository is not cloned locally.",
                    url,
                )
                return repo_info
            self.directory.analyze(repo_info, local_repo, [file_path], True)

        # Fetch pipeline runs if a ref or commit was specified in the URL
        if repo_info and (revision or commit):
            # Resolve ref to commit SHA from the repository's branches/tags
            if revision and not commit:
                commit = repo_info.branches.get(
                    revision, repo_info.tags.get(revision, "")
                )
            if not host and self.local_env and not self._local_only:
                host = CloudMap.get_host(
                    self.local_env,
                    repo_url,
                    namespace="",
                    repos_root=self.directory.repos_root,
                    repo_filter=canonical_url,
                    credentials=not self.shared,
                )
            if host:
                try:
                    for instantiation in host.get_pipeline_runs(
                        repo_info,
                        ref=revision,
                        commit=commit,
                        directory=self.directory,
                        workflow_file=file_path,
                    ):
                        context.add_record(instantiation)
                except Exception:
                    self.logger.error(
                        "Failed to fetch pipeline runs for %s",
                        sanitize_url(repo_url),
                        exc_info=True,
                    )
        return repo_info

    def from_host(self, host: RepositoryHost) -> bool:
        with self.directory.context._syncing_host():
            count = host.from_host(self.directory)
        self.directory.compare_forks()
        if not count and host.repo_filter:
            self.logger.info(
                f"No repositories matched filter '{host.repo_filter}' on host {host.name}"
            )
        changed = self.save(
            f"Update {self.host_branch} with latest from {'/'.join([host.name, host.path]).rstrip('/')}"
        )
        return changed

    def sync(self, host: RepositoryHost, force=False) -> bool:
        """
        Synchronize the cloudmap with the given the repository host.

        First, update the host branch with the latest from the repository host:
        "hosts/{host.name}" for a host with a ``canonical_url``, otherwise the
        default branch itself, unless the host config sets ``host_branch``.
        Then merge the host branch into the default branch (e.g., "main").
        If a conflict is detected, abort with a merge error in the cloudmap repository.
        For example, if a repository branch or tags was changed in both branches there will be a merge conflict.
        If so, manually merge the changes in the local repo (they will be on the remote branch), sync them with the cloudmap, then re-run this command.

        Finally, update the repository host with any changes it needs to match the cloudmap.
        New project will be create or with existing project metadata updated and changes in local repository clones will be pushed to the host.

        The user is responsible for pushing changes to cloudmap repository back upstream.
        """
        self.check_sync()
        changed = self.from_host(host)
        return self.to_host(host, changed, force, True)

    def check_sync(self) -> None:
        """Raise :py:class:`UnfurlError` if importing then exporting would
        need to commit and this cloudmap doesn't."""
        if self.dryrun:
            # nothing is committed or checked out
            return
        if self.host_branch != self.source_branch and not self.commit:
            # to_host checks out the source branch over what from_host saved
            raise UnfurlError(
                f"importing from and exporting to a host through the {self.host_branch} "
                f"branch needs --commit, to commit the import there before "
                f"{self.source_branch} is checked out"
            )

    def to_host(
        self, host: RepositoryHost, merge_host: bool, force: bool, sync: bool
    ) -> bool:
        op_name = "sync" if sync else "export"
        db = self.directory.store
        # syncing merges branches and commits, so it needs a local clone --
        # a cloudmap served by an upstream server has no file on disk
        assert isinstance(db, CloudMapDB), (
            f"cannot {op_name} a cloudmap served by an upstream server"
        )
        if self.host_branch != self.source_branch and self.dryrun:
            self.logger.info(
                "dry run: would have checked out %s in the cloud map repository",
                self.source_branch,
            )
            if sync:
                self.logger.info(
                    "dry run: would have merged %s into %s",
                    self.host_branch,
                    self.source_branch,
                )
            self.directory.merge_from_host(host)
        elif self.host_branch != self.source_branch:
            if self.repo:
                # CloudMap.from_name() switches to host_branch but we want to sync the source branch (e.g. main)
                self.repo.checkout(self.source_branch)
            db.reload()  # map may have changed, reload the directory
            # make sure local repos matches the cloudmap
            mismatched = self.directory.find_mismatched_repo(host)
            if mismatched:
                raise UnfurlError(
                    f"Aborting {op_name}, cloudmap is out of sync with {mismatched.working_dir}"
                )
            # merge the host branch into main
            # there will be a merge conflict if a repository branch or tags was changed in both branches
            # if so, manually merge the changes in the local repo (they will be on the remote branch), sync them with the cloudmap, then re-run
            if merge_host and self.repo and self.commit:
                self.repo.repo.git.merge(
                    self.host_branch, m=f"merge changes from syncing {self.host_branch}"
                )
                db.reload()  # map changed, reload the directory

            # for each repository merge the host's default branch (it was already fetched during from_host())
            # into the local repo's default branch
            # since the cloudmap merge was successful this will just be a fast-forward merge
            self.directory.merge_from_host(host)

        # deploy source_branch (e.g. main) to the host
        host.to_host(self.directory, True, force=force)

        # cloudmap might have changed
        changed = self.save(f"{op_name}ed to {host.name}")
        # a dry sync has no --commit, which a real one through a host branch needs
        moves_host_branch = (
            self.repo is not None
            and self.host_branch != self.source_branch
            and (self.commit or (self.dryrun and sync))
        )
        if moves_host_branch and self.dryrun:
            assert self.repo
            # a move that changes nothing only shows at verbose level
            log = (
                self.logger.verbose
                if self._same_commit(self.host_branch, self.source_branch)
                else self.logger.info
            )
            log(
                "dry run: would have moved %s to %s",
                self.host_branch,
                self.source_branch,
            )
        elif moves_host_branch:
            assert self.repo
            # set host branch head to match to the source_branch (e.g. main) because we just synced main to the host
            self.repo.repo.git.branch(self.host_branch, f=True)
        return changed

    def flush(self, msg: str) -> bool:
        """Commit records an earlier ``--commit``-less run left uncommitted.

        :py:meth:`save` persists records without committing them unless asked:
        a local document is written to its file and left in the working tree,
        and a server-backed one is POSTed and left staged. Either way this is
        how a later run commits what is already there.
        """
        db = self.directory.store
        if not isinstance(db, CloudMapDB):
            return db.save(msg, commit=True) is not None
        return self._commit_cloudmap(db, msg)

    def _commit_cloudmap(self, db: CloudMapDB, msg: str) -> bool:
        """Commit the cloudmap file, if the working tree has changes to commit."""
        if not db.file or not self.repo:
            return False
        if db.commit(self.repo, msg):
            self.logger.verbose(f"committed: {msg}")
            return True
        self.logger.verbose(f'nothing to commit for "{msg}"')
        return False

    def _same_commit(self, branch: str, other: str) -> bool:
        """Whether ``branch`` and ``other`` are at the same commit in the cloud
        map's repository; not if either is missing."""
        assert self.repo
        try:
            return self.repo.repo.commit(branch) == self.repo.repo.commit(other)
        except (git.BadName, ValueError):
            return False

    def save(self, msg: str) -> bool:
        if self.dryrun:
            self.logger.info('dry run: would have saved the cloud map: "%s"', msg)
            return False
        db = self.directory.store
        if not isinstance(db, CloudMapDB):
            # a server-backed cloudmap: POST the buffered records; the server
            # owns the repository and makes the commit. `commit` mirrors the
            # local path below -- the records are persisted either way, and
            # committing them is what `--commit` asks for.
            return db.save(msg, commit=self.commit) is not None
        changed = db.save()
        if not db.file:
            return changed
        if not self.repo or not self.commit:
            # written, but left in the working tree -- `flush` commits it later
            self.logger.info("saved cloudmap to %s: %s", db.file, msg)
            return changed
        return self._commit_cloudmap(db, msg)


class CloudMapConfigurator(Configurator):
    """
    Exports matching repositories in a cloudmap to the given host.
    You need to configure a cloudmap in your environment
    """

    def can_dry_run(self, task: TaskView) -> bool:
        return True

    def check_digest(self, task: "TaskView", changeset) -> bool:
        # set this now we see can compare with previous version
        task.inputs["cloudmap_path"] = _getdir(
            task.inputs.context, task.inputs.get("cloudmap", "cloudmap")
        )
        return super().check_digest(task, changeset)

    def render(self, task: TaskView) -> Tuple[CloudMap, RepositoryHost]:
        # set this so we can track changes to it
        localEnv = task._manifest.localEnv
        assert localEnv
        inputs = cast(CloudMapInputs, task.inputs)
        namespace = inputs.get("namespace") or ""
        host = CloudMap.make_host(
            HostConfig(type="unfurl.cloud", **inputs["host"]),
            "",  # if empty, get the name from hostname
            namespace,
            inputs.get("repository") or "",
            logger=task.logger,
        )
        host.dryrun = bool(task.dry_run)
        cloudmap_name = task.inputs.get("cloudmap", "cloudmap")
        cloud_map = CloudMap.from_name(
            localEnv,
            cloudmap_name,
            inputs.get("clone_root") or "",
            # set to switch branches, e.g. to f"hosts/{host.name}"
            str(inputs.get("host_branch", "")),
            bool(inputs.get("skip_analysis")),
            bool(inputs.get("commit")),
            task.logger,
            dryrun=host.dryrun,
        )
        # set this so we can track changes to the repo
        task.inputs["cloudmap_path"] = _getdir(task.inputs.context, cloudmap_name)
        return cloud_map, host

    def run(
        self,
        task: TaskView,
    ):
        cloud_map, host = cast(Tuple[CloudMap, RepositoryHost], task.rendered)
        with cloud_map:
            changed = cloud_map.to_host(
                host, False, bool(task.inputs.get("force")), False
            )
        return task.done(True, changed)
