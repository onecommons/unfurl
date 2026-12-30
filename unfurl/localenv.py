# Copyright (c) 2020 Adam Souzis
# SPDX-License-Identifier: MIT
"""
Classes for managing the local environment.

Repositories can optionally be organized into projects that have a local configuration.

By convention, the "home" project defines a localhost instance and adds it to its context.
"""

import contextlib
import os
import os.path
from pathlib import Path
import re
import traceback
from typing import (
    Any,
    Callable,
    Collection,
    ContextManager,
    Iterable,
    Iterator,
    Dict,
    List,
    NamedTuple,
    Optional,
    OrderedDict,
    Set,
    Tuple,
    Union,
    TYPE_CHECKING,
    cast,
)
from ansible.parsing.vault import VaultLib
from .packages import (
    Package,
    PackageSpec,
    ProxiedRepo,
    is_package_rule_key,
    is_semver,
    package_specs_from_rules,
)
from .repo import (
    GitRepo,
    Repo,
    add_user_to_url,
    normalize_git_url,
    split_git_url,
    request_credentials_for,
    split_url_credentials,
    RepoView,
    normalize_git_url_hard,
)
from .util import (
    API_VERSION,
    JsonValue,
    UnfurlError,
    filter_env,
    get_base_dir,
    is_relative_to,
    should_include_path,
    substitute_env,
    wrap_sensitive_value,
    save_to_tempfile,
)
from .merge import Path as MergePath, merge_dicts, mergeStrategyKey
from .yamlloader import (
    FileStamps,
    FileValue,
    LoadIncludeAction,
    UnfurlVaultLib,
    YamlConfig,
    files_changed,
    is_inside,
    make_vault_lib_ex,
    make_yaml,
    stamp_files,
)
from . import DefaultNames, get_home_config_path
from urllib.parse import quote, unquote, urlparse, urlunsplit, urlsplit
from ruamel.yaml.comments import CommentedMap
from toscaparser.repositories import Repository

if TYPE_CHECKING:
    from .yamlmanifest import YamlManifest
    from .runtime import NodeInstance
    from tosca import JsonObject


_basepath = os.path.abspath(os.path.dirname(__file__))


from .logs import getLogger

logger = getLogger("unfurl")


class RepoViewPath(NamedTuple):
    """Result of :meth:`find_path_in_repos` lookups."""

    repo_view: Optional[RepoView]
    file_path: Optional[str]
    revision: Optional[str]
    bare: Optional[bool]


def is_ensemble_branch(folder: str, branch: str = "") -> bool:
    """Whether ``folder``'s own ``unfurl.yaml`` says it's the branch of an ensemble, named ``branch`` if given."""
    path = os.path.join(folder, DefaultNames.LocalConfig)
    if not os.path.isfile(path):
        return False
    try:
        config = LocalConfig(path, validate=False, readonly=True, safe_mode=True)
    except UnfurlError:
        logger.debug("Could not read %s", path, exc_info=True)
        return False
    return any(
        tpl.get("branch")
        and (not branch or tpl["branch"] == branch)
        and not os.path.dirname(os.path.normpath(tpl.get("file") or ""))
        for tpl in config.ensembles
    )


class Project:
    """
    A Unfurl project is a folder that contains at least a local configuration file (unfurl.yaml),
    one or more ensemble.yaml files which maybe optionally organized into one or more git repositories.
    """

    project_repoview: RepoView
    _config_files: FileStamps = {}

    def __init__(
        self,
        path: str,
        homeProject: Optional["Project"] = None,
        overrides: Optional[dict] = None,
        readonly: Optional[bool] = False,
        register: bool = False,
        safe_mode: Optional[bool] = None,
    ):
        assert isinstance(path, str), path
        if os.path.isdir(path):
            path = os.path.join(path, DefaultNames.LocalConfig)
        self.projectRoot = os.path.dirname(os.path.abspath(path))
        self._config_path = os.path.abspath(path)
        before = stamp_files([self._config_path])
        self.overrides = overrides or {}
        # set by the server (see _make_readonly_localenv): the project being
        # loaded is untrusted, so its includes must not reach out of it
        safe_mode = self.safe_mode = (
            safe_mode
            if safe_mode is not None
            else bool(self.overrides.get("safe_mode"))
        )
        if os.path.exists(path):
            self.localConfig = LocalConfig(
                path,
                yaml_include_hook=self.load_yaml_include,
                readonly=bool(readonly),
                safe_mode=safe_mode,
            )
        else:
            self.localConfig = LocalConfig(readonly=bool(readonly), safe_mode=safe_mode)
        self._stamp_config(before)
        self._set_repos()
        # XXX this might save the local config to disk -- constructing a Project object shouldn't do that
        # especially since the localenv call this might not have found the ensemble yet
        if homeProject is not self:
            self._set_parent_project(homeProject, register)
        else:
            self.parentProject: Optional[Project] = None
            self._set_contexts()

    def _set_parent_project(
        self,
        parentProject: Optional["Project"],
        save: bool,
    ) -> None:
        assert parentProject is not self, self.projectRoot
        assert not parentProject or parentProject.projectRoot != self.projectRoot, (
            parentProject and parentProject.projectRoot,
            self.projectRoot,
        )
        self.parentProject = parentProject
        if parentProject:
            parentProject.register_project(self, save)
        self._set_contexts()
        # depends on _set_contexts():
        self.project_repoview.yaml = make_yaml(self.make_vault_lib())

    def reload(self):
        config = self.localConfig.config
        before = stamp_files([self._config_path, *self._config_files])
        self.localConfig = LocalConfig(
            self._config_path,
            yaml_include_hook=self.load_yaml_include,
            readonly=config.readonly,
            safe_mode=self.safe_mode,
        )
        self._stamp_config(before)
        self._refresh_contexts()

    def _refresh_contexts(self) -> None:
        self._set_contexts()
        # depends on _set_contexts():
        self.project_repoview.yaml = make_yaml(self.make_vault_lib())

    def _stamp_config(self, before: FileStamps) -> None:
        files = stamp_files([self._config_path, *self.localConfig.config.get_files()])
        # an edit made during the load has to count as a change
        self._config_files = {path: before.get(path, files[path]) for path in files}

    def config_changed(self) -> bool:
        """Whether unfurl.yaml or a file it includes changed since it was loaded."""
        return files_changed(self._config_files)

    def get_ancestors(self) -> List["Project"]:
        """The projects this one inherits environments from, nearest first."""
        ancestors: List[Project] = []
        parent = self.parentProject
        while parent and parent not in ancestors:
            ancestors.append(parent)
            parent = parent.parentProject
        return ancestors

    def _set_project_repoview(self) -> None:
        path = self.projectRoot
        if path in self.workingDirs:
            self.project_repoview = self.workingDirs[path]
            return

        # project maybe part of a containing repo (if created with --existing option)
        # find_containing_repo, not the git-only walker: a proxied package has no
        # .git, so the git-only walk skips it and attributes the project to the
        # repo it was materialized into -- which may have no remote to name it by.
        repo = Repo.find_containing_repo(path)
        # make sure projectroot isn't excluded from the containing repo
        if not repo or repo.is_path_excluded(path):
            repo = None
            url = "file:" + path
        else:
            url = repo.get_url_with_path(path)
            path = ""

        self.project_repoview = RepoView(
            Repository("project", dict(url=url)),
            repo,
            path,
        )
        if repo:
            self.workingDirs[repo.working_dir] = self.project_repoview

    def _set_repos(self) -> None:
        # abspath => RepoView:
        # includes ProxiedRepos
        self.workingDirs = Repo.find_working_dirs(
            self.projectRoot, True, "tosca_repositories"
        )
        self._set_project_repoview()
        Repo.find_repos_in_directory(
            self.workingDirs, os.path.join(self.projectRoot, "tosca_repositories")
        )

        if self.project_repoview.gitrepo:
            # Repo.find_git_working_dirs() doesn't look inside git working dirs
            # so look for repos in dirs that might be excluded from git
            for dir in self.project_repoview.gitrepo.find_excluded_dirs(
                self.projectRoot
            ):
                if (
                    self.projectRoot in dir
                    and "/tosca_repositories" not in dir
                    and os.path.isdir(dir)
                ):
                    Repo.update_working_dirs(self.workingDirs, dir, os.listdir(dir))

        # add referenced local repositories outside of the project
        for path, tpl in self.localConfig.localRepositories.items():
            if self.safe_mode and not is_inside(path, self.projectRoot):
                # the config naming them is untrusted here, and registering
                # one would make a repository outside the project resolvable
                logger.warning(
                    'Ignoring localRepositories entry outside of project "%s": "%s"',
                    self.projectRoot,
                    path,
                )
                continue
            if os.path.isdir(path):
                repo = Repo.find_containing_repo(path)
                if repo:  # make sure it's a git repo
                    url = normalize_git_url_hard(tpl["url"])
                    repo_url = normalize_git_url_hard(repo.url)
                    if repo_url != url:
                        logger.warning(
                            'Git origin in "%s" is "%s", which does not match the url "%s" found in its "localRepositories" config setting.',
                            path,
                            repo_url,
                            url,
                        )
                    self.workingDirs[path] = RepoView(
                        dict(url=repo.url, name=tpl.get("name", "")),
                        repo,
                        split_git_url(tpl["url"])[1],
                    )

    @staticmethod
    def normalize_path(path: str) -> str:
        path = os.path.abspath(path)
        if not os.path.exists(path):
            isdir = not path.endswith(".yml") and not path.endswith(".yaml")
        else:
            isdir = os.path.isdir(path)

        if isdir:
            return os.path.join(path, DefaultNames.LocalConfig)
        else:
            return path

    @staticmethod
    def find_path(testPath: str, stopPath: Optional[str] = None) -> Optional[str]:
        """
        Walk parents looking for unfurl.yaml
        """
        current = os.path.abspath(testPath)
        if not stopPath:
            stopPath = os.sep
        else:
            stopPath = os.path.abspath(stopPath)
        while current and len(current) >= len(stopPath):
            test = os.path.join(current, DefaultNames.LocalConfig)
            if os.path.exists(test):
                return test
            test = os.path.join(
                current, DefaultNames.ProjectDirectory, DefaultNames.LocalConfig
            )
            if os.path.exists(test):
                return test
            test = os.path.join(
                current, DefaultNames.HiddenProjectDirectory, DefaultNames.LocalConfig
            )
            if os.path.exists(test):
                return test
            if current == os.sep:
                break
            current = os.path.dirname(current)
        return None

    @property
    def venv(self) -> Optional[str]:
        venv = os.path.join(self.projectRoot, ".venv")
        if os.path.isdir(venv):
            return venv
        return None

    @staticmethod
    def get_asdf_paths(
        projectRoot, asdfDataDir, toolVersions: Optional[dict] = None
    ) -> List[str]:
        if toolVersions is None:
            toolVersions = {}
        paths = []
        toolVersionsFilename = (
            os.getenv("ASDF_DEFAULT_TOOL_VERSIONS_FILENAME") or ".tool-versions"
        )
        versionConf = os.path.join(projectRoot, toolVersionsFilename)
        if os.path.exists(versionConf):
            with open(versionConf) as conf:
                for line in conf.readlines():
                    line = line.strip()
                    if line and line[0] != "#":
                        tokens = line.split()
                        plugin = tokens.pop(0)
                        versions = toolVersions.setdefault(plugin, set())
                        for version in tokens:
                            if version != "system":
                                path = os.path.join(
                                    asdfDataDir, "installs", plugin, version, "bin"
                                )
                                versions.add(version)
                                if os.path.isdir(path):
                                    paths.append(path)
        return paths

    def _get_repos(self) -> List[Repo]:
        repos = [r.repo for r in self.workingDirs.values() if r.repo]
        if self.project_repoview.repo and self.project_repoview.repo not in repos:
            repos.append(self.project_repoview.repo)
        return repos

    def has_ensembles(self) -> bool:
        if self.localConfig.ensembles or self.search_for_default_manifest():
            return True
        # looks for ensembles in separate repositories
        for path in self.workingDirs:
            if is_relative_to(path, self.projectRoot) and os.path.isfile(
                os.path.join(path, DefaultNames.Ensemble)
            ):
                return True
        return False

    def get_default_manifest_paths(self) -> List[str]:
        """Where ``search_for_default_manifest()`` looks."""
        in_folder = os.path.join(DefaultNames.EnsembleDirectory, DefaultNames.Ensemble)
        return [
            os.path.join(self.projectRoot, name)
            for name in (in_folder, DefaultNames.Ensemble)
        ]

    def search_for_default_manifest(self) -> Optional[str]:
        return next(filter(os.path.exists, self.get_default_manifest_paths()), None)

    def get_relative_path(self, path: str) -> str:
        # TODO: consider asserting that `path` is an absolute path so this method is not ambiguous
        # assert os.path.isabs(path)
        # return os.path.relpath(path, self.projectRoot)

        # NOTE: `os.path.abspath` constructs the absolute path from the current working directory
        # This may not be the desired behavior (unfurl-server being a counterexample)
        return os.path.relpath(os.path.abspath(path), self.projectRoot)

    def is_path_in_project(self, path: str) -> bool:
        return not self.get_relative_path(path).startswith("..")

    def _create_path_for_git_repo(self, gitUrl: str, parent_dir: Optional[str] = None) -> str:
        name = Repo.get_path_for_git_repo(gitUrl)
        return self.get_unique_path(name, parent_dir)

    def get_unique_path(self, name: str, parent_dir: Optional[str] = None) -> str:
        """A path for ``name`` in ``parent_dir`` (the project root by default) that doesn't exist yet
        and isn't the folder of an ensemble whose branch isn't checked out."""
        parent = parent_dir or self.projectRoot
        basename = name
        counter = 1
        while os.path.exists(os.path.join(parent, name)) or self.has_ensemble_branch(
            os.path.join(parent, name)
        ):
            name = basename + str(counter)
            counter += 1
        return os.path.join(parent, name)

    def _in_other_ensemble(self, working_dir: str, ensemble_dir: Optional[str]) -> bool:
        """Whether ``working_dir`` is a copy in the folder of an ensemble other than the one in ``ensemble_dir``."""
        parent = os.path.realpath(os.path.dirname(os.path.normpath(working_dir)))
        if parent == os.path.realpath(self.projectRoot) or parent == ensemble_dir:
            return False
        return os.path.isfile(os.path.join(parent, DefaultNames.Ensemble))

    def _ensembles_at_top(self, working_dir: str) -> List[dict]:
        """The registered ensembles at the top of ``working_dir``."""
        top = os.path.normpath(working_dir)
        return [
            tpl
            for tpl in self.localConfig.ensembles
            if tpl.get("file")
            and os.path.dirname(
                os.path.normpath(os.path.join(self.projectRoot, tpl["file"]))
            )
            == top
        ]

    def has_ensemble_branch(self, folder: str) -> bool:
        """Whether ``folder`` is where an ensemble with its own branch is checked out."""
        return any(
            tpl.get("branch") for tpl in self._ensembles_at_top(folder)
        ) or is_ensemble_branch(folder)

    def get_ensemble_worktrees(self) -> List[GitRepo]:
        """The ensembles on their own branches that are checked out in this project."""
        folders = {
            os.path.dirname(self.localConfig.adjust_path(tpl["file"])): None
            for tpl in self.localConfig.ensembles
            if tpl.get("branch") and tpl.get("file") and "project" not in tpl
        }
        repos = [
            Repo.find_containing_git_repo(folder)
            for folder in folders
            if os.path.exists(os.path.join(folder, ".git"))
        ]
        return [repo for repo in repos if repo]

    def move_working_dir(self, repo: Repo, folder: str) -> Repo:
        """Move a repository that was just cloned into this project to ``folder``."""
        del self.workingDirs[os.path.abspath(repo.working_dir)]
        os.makedirs(os.path.dirname(folder), exist_ok=True)
        os.rename(repo.working_dir, folder)
        Repo.ignore_dir(folder)
        moved = Repo.find_containing_git_repo(folder)
        assert moved
        self.workingDirs[folder] = moved.as_repo_view()
        return moved

    def _find_repo(
        self,
        repoURL: str,
        revision: Optional[str] = None,
        ensemble_dir: Optional[str] = None,
    ) -> Tuple[Optional[RepoView], str, bool]:
        """
        if repo isn't found, return the repo url, possibly rewritten to include server credentials
        """
        candidate = None
        normalized = normalize_git_url_hard(repoURL)
        for dir, repository in self.workingDirs.items():
            repo = repository.repo
            if not repo or self._in_other_ensemble(dir, ensemble_dir):
                continue
            if repoURL.startswith("git-local://"):
                initialCommit = urlparse(repoURL).netloc.partition(":")[0]
                if not repository.gitrepo:
                    continue
                match = initialCommit == repository.gitrepo.get_initial_revision()
            else:
                match = normalized == normalize_git_url_hard(repo.url)
            if match:
                if revision:
                    if repo.revision == repo.resolve_rev_spec(revision):
                        return repository, repoURL, True
                    if self._ensembles_at_top(dir) or os.path.isfile(
                        os.path.join(dir, DefaultNames.Ensemble)
                    ):
                        # callers may check out the revision, replacing the ensemble
                        continue
                    # revisions don't match but we'll return it if we don't find a better candidate
                    candidate = repository
                elif not self.has_ensemble_branch(dir):
                    # an ensemble's own branch only matches if it's asked for
                    return repository, repoURL, True
        credentials = candidate is None and self._credentials_for(repoURL)
        if credentials:
            username, password = credentials
            repoURL = add_user_to_url(
                repoURL, quote(username, safe=""), quote(password, safe="")
            )
        return candidate, repoURL, False

    def _credentials_for(self, url: str) -> Optional[Tuple[str, str]]:
        """Credentials for ``url``'s host: on the server
        (``transient_url_credentials``), the request's; with
        ``apply_url_credentials``, those in the url of an existing repository
        on that host; otherwise none."""
        if self.overrides.get("transient_url_credentials"):
            return request_credentials_for(url)
        if not self.overrides.get("apply_url_credentials"):
            return None
        parts = urlsplit(url)
        for repository in self.workingDirs.values():
            if not repository.repo:
                continue
            other = urlsplit(repository.repo.url)
            if (
                other.username
                and other.password
                and other.hostname == parts.hostname
                and other.port == parts.port
            ):
                return unquote(other.username), unquote(other.password)
        return None

    def find_repo(self, repoURL: str, revision: Optional[str] = None) -> Optional[Repo]:
        repo, _, _ = self._find_repo(repoURL, revision)
        if not repo:
            return None
        return repo.repo

    def find_path_in_repos(
        self, path: str, importLoader: Optional[Any] = None
    ) -> Tuple[Optional[RepoView], Optional[str], Optional[bool]]:
        """If the given path is part of the working directory of a git repository
        return that repository and a path relative to it"""
        # importloader is unused until pinned revisions are supported
        candidate = None
        # Descending, so a nested repo wins over the one containing it
        for dir in sorted(self.workingDirs.keys(), reverse=True):
            repo_view = self.workingDirs[dir]
            if not repo_view.repo:
                continue
            filePath = repo_view.repo.find_repo_path(path)
            if filePath is not None:
                return repo_view, filePath, False
            #  XXX support bare repo and particular revisions
            #  need to make sure path isn't ignored in repo or compare candidates
            # filePath, revision, bare = repo.findPath(path, importLoader)
            # if filePath is not None:
            #     if not bare:
            #         return repo, filePath, revision, bare
            #     else:  # if it's bare see if we can find a better candidate
            #         candidate = (repo, filePath, revision, bare)
        return candidate, None, None

    def create_working_dir(
        self,
        gitUrl: str,
        ref: Optional[str] = None,
        package: Optional[Package] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        symlinks: bool = True,
        parent_dir: Optional[str] = None,
    ) -> Repo:
        localRepoPath = self._create_path_for_git_repo(gitUrl, parent_dir)
        if package and ref and is_semver(ref, True):
            repo = ProxiedRepo.create_repo(gitUrl, localRepoPath, ref)
        else:
            repo = None
        if not repo:
            repo = Repo.create_working_dir(
                gitUrl,
                localRepoPath,
                ref,
                username=username,
                password=password,
                symlinks=symlinks,
            )
        # add to workingDirs
        self.workingDirs[os.path.abspath(localRepoPath)] = repo.as_repo_view()
        return repo

    def find_repo_from_repository(self, repoSpec: Repository) -> Optional[Repo]:
        repoUrl = repoSpec.url
        return self.find_repo(split_git_url(repoUrl)[0])

    def find_or_clone(self, repo: Repo) -> Repo:
        for dir, repository in self.workingDirs.items():
            gitrepo = repository.repo
            if (
                isinstance(gitrepo, GitRepo)
                and isinstance(repo, GitRepo)
                and gitrepo.get_initial_revision() == repo.get_initial_revision()
            ):
                return gitrepo
            elif gitrepo and gitrepo.working_dir == repo.working_dir:
                return gitrepo

        gitUrl = repo.url
        localRepoPath = os.path.abspath(
            self._create_path_for_git_repo(repo.working_dir or gitUrl)
        )
        logger.trace('Cloning "%s" to: %s', repo.working_dir or gitUrl, localRepoPath)
        newRepo = repo.clone(localRepoPath)
        # use gitUrl to preserve original origin
        self.workingDirs[localRepoPath] = RepoView(dict(name="", url=gitUrl), newRepo)
        return newRepo

    def find_or_create_working_dir(
        self,
        repoURL: str,
        revision: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        symlinks: bool = True,
    ) -> Repo:
        repo = self.find_repo(repoURL, revision)
        if not repo:
            repo = self.create_working_dir(
                repoURL,
                revision,
                username=username,
                password=password,
                symlinks=symlinks,
            )
        return repo

    def adjust_manifest_path(self, location: dict, local_env: "LocalEnv") -> str:
        if "project" in location and location["project"] != self.name:
            external_local_env = local_env._get_external_localenv(location, self)
            if external_local_env:
                # if the manifest lives in an external projects repo,
                # _get_external_localenv() above will have set that project
                # as the parent project and register our project with it
                return external_local_env.manifestPath or ""
            else:
                raise UnfurlError(
                    'Could not find external project "%s" referenced by ensemble "%s"'
                    % (location["project"], location["file"])
                )
        else:
            full_path = self.localConfig.adjust_path(location["file"])
            if not (
                os.path.exists(full_path)
                or local_env.safe_mode
                or local_env.overrides.get("skip_ensemble_checkout")
            ):
                self.check_out_ensemble(location)
            if not os.path.exists(full_path):
                raise UnfurlError(
                    "The default ensemble found in %s does not exist: %s"
                    % (self.localConfig.config.path, os.path.abspath(full_path))
                )
            return full_path

    def check_out_ensemble(self, location: dict) -> None:
        """Add the worktree of an ensemble recorded with a ``branch``, if it's missing."""
        branch = location.get("branch")
        gitrepo = self.project_repoview.gitrepo
        if not branch or not gitrepo or "project" in location:
            return
        root = os.path.realpath(self.projectRoot)
        folder = os.path.dirname(
            os.path.realpath(self.localConfig.adjust_path(location["file"]))
        )
        if os.path.exists(os.path.join(folder, ".git")) or folder == root:
            return
        # a cloned project's record mustn't add files, such as hooks, to .git
        in_git_dir = ".git" in Path(folder.lower()).parts
        if in_git_dir or not is_relative_to(folder, root):
            raise UnfurlError(
                f'Can not check out ensemble "{location["file"]}": it is outside of its project'
            )
        logger.info('Checking out ensemble branch "%s" in %s', branch, folder)
        gitrepo.add_worktree(folder, branch)

    def _set_contexts(self) -> None:
        # merge project contexts with parent contexts
        expanded = cast(dict, self.localConfig.config.expanded)
        contexts = expanded.get("environments") or {}
        dict_cls = getattr(expanded, "mapCtor", expanded.__class__)

        def _normalize(v: dict) -> dict:
            if v is None:  # handle null environments:
                return dict_cls()
            # handle python dsl imports:
            if "topology_template" in v:
                if "node_templates" in v["topology_template"]:
                    v["instances"] = merge_dicts(
                        v["topology_template"]["node_templates"], v.get("instances", {})
                    )
                if "relationship_templates" in v["topology_template"]:
                    v["connections"] = merge_dicts(
                        v["topology_template"]["relationship_templates"],
                        v.get("connections", {}),
                    )
            return v

        contexts = dict_cls((n, _normalize(v)) for n, v in contexts.items())
        self._own_contexts: Dict[str, dict] = contexts
        self.contexts: Dict[str, dict] = self._merge_contexts(self.parentProject)

    def _merge_contexts(self, parent: Optional["Project"]) -> Dict[str, dict]:
        """This project's environments merged over ``parent``'s."""
        if not parent:
            return self._own_contexts
        return merge_dicts(
            parent.contexts, self._own_contexts, replaceKeys=LocalConfig.replaceKeys
        )

    def get_context(
        self,
        contextName: Optional[str],
        context: Optional[dict] = None,
        parent: Optional["Project"] = None,
    ) -> dict:
        """Merge the named environment with defaults and ``context``.

        ``parent`` is the project to inherit environments from instead of ``parentProject``."""
        contexts = (
            self._merge_contexts(parent)
            if parent and parent is not self.parentProject
            else self.contexts
        )
        return merge_dicts(
            context or {},
            self._merge_defaults(contexts, contextName),
            replaceKeys=LocalConfig.replaceKeys,
        )

    @staticmethod
    def _merge_defaults(contexts: Dict[str, dict], contextName: Optional[str]) -> dict:
        localContext = contexts.get("defaults") or {}
        if contextName and contextName != "defaults" and contexts.get(contextName):
            localContext = merge_dicts(
                localContext,
                contexts[contextName],
                replaceKeys=LocalConfig.replaceKeys,
            )
        return localContext

    def get_own_context(self, contextName: Optional[str]) -> dict:
        """The named environment merged with defaults, without what this project inherits."""
        return self._merge_defaults(self._own_contexts, contextName)

    def find_own_values(self, contextName: Optional[str], *keys: str) -> List[FileValue]:
        """What each of this project's files sets in the named environment, or else in defaults."""
        found: Dict[Tuple[str, MergePath], FileValue] = {}
        for name in (contextName or "defaults", "defaults"):
            for setting in self.localConfig.config.find_values("environments", name, *keys):
                # the position without the environment's name
                position = setting.position[:1] + setting.position[2:]
                found.setdefault((setting.file, position), setting)
        return list(found.values())

    def is_untracked_local_config(self, included: FileValue) -> bool:
        """Whether this is the whole of the project's local/unfurl.yaml, and git doesn't track it."""
        path = os.path.join(os.path.realpath(self.projectRoot), "local", DefaultNames.LocalConfig)
        if included.position or os.path.realpath(included.file) != path:
            return False
        # local can be a repository or a submodule
        repo = Repo.find_containing_repo(os.path.dirname(path))
        return not repo or (isinstance(repo, GitRepo) and not repo.may_track(path))

    def add_context(self, name: str, value: dict):
        yaml_config = self.localConfig.config
        expanded = cast(dict, yaml_config.expanded)
        assert yaml_config.config
        dict_cls = getattr(expanded, "mapCtor", expanded.__class__)
        for config in (yaml_config.config, expanded):
            # an `environments:` with nothing under it is None
            if config.get("environments") is None:
                config["environments"] = dict_cls()
            config["environments"][name] = value
        self._set_contexts()

    @staticmethod
    def _check_vault_env_var(context, vaultId, default=None):
        env_var = f"UNFURL_VAULT_{vaultId.upper()}_PASSWORD"
        secret = os.getenv(env_var, default)
        if secret:
            return secret
        return context.get("variables", {}).get(env_var, default)

    def is_vault_encrypted(self, contextName: Optional[str] = None):
        expanded = cast(dict, self.localConfig.config.expanded)
        contexts = expanded.get("environments") or {}
        context = contexts.get("defaults") or {}
        secrets = context.get("secrets", {}).get("vault_secrets")
        if secrets:
            return True
        if contextName:
            context = contexts.get("defaults")
            if context:
                return bool(context.get("secrets", {}).get("vault_secrets"))
        return False

    def get_vault_password(
        self, contextName: Optional[str] = None, vaultId: str = "default"
    ) -> Optional[str]:
        context = self.get_context(contextName)
        secret = self._check_vault_env_var(context, vaultId)
        if secret:
            return secret
        secrets = context.get("secrets", {}).get("vault_secrets")
        if secrets:
            return secrets.get(vaultId)
        return None

    def get_vault_passwords(
        self, contextName: Optional[str] = None
    ) -> Iterable[Tuple[str, Union[str, bytes]]]:
        # we want to support multiple vault ids
        context = self.get_context(contextName)
        secrets = context.get("secrets", {}).get("vault_secrets")
        if not secrets:
            return
        found = False
        for vaultId, password in secrets.items():
            if vaultId == mergeStrategyKey:
                continue
            password = self._check_vault_env_var(context, vaultId, password)
            if password:
                found = True
                yield vaultId, password
        if found:
            # older versions encrypted with the merge directive as if it was a password:
            # last, so that it's only used to decrypt
            yield mergeStrategyKey, "merge"

    def make_vault_lib(
        self, contextName: Optional[str] = None, first: Collection[str] = ()
    ) -> Optional[VaultLib]:
        """The environment's vault. It encrypts with the first of its passwords:
        those whose vault ids are in ``first`` come before the others."""
        if self.overrides.get("UNFURL_SKIP_VAULT_DECRYPT"):
            vault = UnfurlVaultLib(secrets=None)
            vault.skip_decode = True
            return vault
        secrets = list(self.get_vault_passwords(contextName))
        secrets.sort(key=lambda secret: secret[0] not in first)
        if secrets:
            return make_vault_lib_ex(secrets)
        return None

    @staticmethod
    def _find_ensemble_by_path(ensembles, projectRoot, path: str) -> Optional[dict]:
        path = os.path.abspath(path)
        match: Optional[dict] = None
        for tpl in ensembles:
            file = tpl.get("file")
            if file and os.path.normpath(os.path.join(projectRoot, file)) == path:
                if not match:
                    match = tpl
                else:  # merge duplicate ensembles
                    match.update(tpl)
        return match

    def find_ensemble_by_path(self, path: str) -> Optional[dict]:
        return self._find_ensemble_by_path(
            self.localConfig.ensembles, self.projectRoot, path
        )

    @staticmethod
    def _find_ensemble_by_name(ensembles, name: str) -> Optional[dict]:
        for tpl in ensembles:
            alias = tpl.get("alias")
            if alias and alias == name:
                return tpl
        return None

    def find_ensemble_by_name(self, name: str) -> Optional[dict]:
        return self._find_ensemble_by_name(self.localConfig.ensembles, name)

    @staticmethod
    def _find_missing_ensemble(
        ensembles: List[dict], projectRoot: str, name: str
    ) -> Optional[dict]:
        found = Project._find_ensemble_by_name(ensembles, name)
        for path in (name, os.path.join(name, DefaultNames.Ensemble)):
            found = found or Project._find_ensemble_by_path(
                ensembles, projectRoot, path
            )
        return found

    def find_missing_ensemble(self, name: str) -> Optional[dict]:
        """The ensemble with this alias or, though nothing is there, this path."""
        return self._find_missing_ensemble(
            self.localConfig.ensembles, self.projectRoot, name
        )

    @property
    def name(self) -> str:
        return self.get_name_from_dir(self.projectRoot)

    @staticmethod
    def get_name_from_dir(projectRoot: str) -> str:
        dirname, name = os.path.split(projectRoot)
        if not name or name in (DefaultNames.ProjectDirectory, DefaultNames.HiddenProjectDirectory):
            name = os.path.basename(dirname)
        # make sure this conforms to project name syntax in json-schema:
        #       ^[A-Za-z._][A-Za-z0-9._:\\-]*$
        name = re.sub(r"[^A-Za-z0-9._:\\-]", "_", name)
        if not name[0].isalpha() and name[0] not in "._":
            name = "_" + name
        return name

    def get_default_environment(self) -> Optional[str]:
        return self.localConfig.config.expanded.get("default_environment")

    def get_default_project_path(self, context_name: str) -> Optional[str]:
        "If there is a default project set for the given environment, return its path."
        # when creating a new ensemble, use this shared project for the given environment
        default_project = self.get_context(context_name).get("defaultProject")
        if not default_project:
            return None
        if default_project == "SELF":
            return self.projectRoot

        # search for the default_project
        project: Optional[Project] = self
        while project:
            project_info = project.localConfig.projects.get(default_project)
            if project_info:
                return project.localConfig.find_repository_path(project_info)
            project = project.parentProject

        raise UnfurlError(
            'Could not find path to default project "%s" in context "%s"'
            % (default_project, context_name)
        )

    def get_managed_project(
        self, location: dict, localEnv: "LocalEnv"
    ) -> Optional["Project"]:
        project_tpl = self.localConfig.projects[location["managedBy"]]
        path = self.localConfig.find_repository_path(project_tpl)
        externalProject = None
        if path is not None:
            externalProject = localEnv.find_project(path)
            if externalProject:
                externalProject._set_parent_project(self, True)  # inherit from self
                return externalProject
            localEnv.logger.warning(
                'Could not find the project "%s" which manages "%s"',
                location["managedBy"],
                path,
            )
        return None

    def register_ensemble(
        self,
        manifestPath: str,
        *,
        project: Optional["Project"] = None,
        managedBy: Optional["Project"] = None,
        context: Optional[str] = None,
        local: bool = False,
        default: bool = False,
        branch: str = "",
    ) -> bool:
        relPath = (project if project else self).get_relative_path(manifestPath)
        props = dict(file=relPath)
        props["alias"] = os.path.basename(os.path.dirname(manifestPath))
        if managedBy:
            props["managedBy"] = managedBy.name
        if project:
            props["project"] = project.name
        if context:
            props["environment"] = context
        if default:
            props["default"] = True  # type: ignore
        if branch:
            props["branch"] = branch

        # update in-memory list
        location = self.find_ensemble_by_path(manifestPath)
        if location:
            location.update(props)
        else:
            self.localConfig.ensembles.append(props)
            location = props
        # update the config files
        key, config = self.localConfig.find_config(local)
        ensembles: List[dict] = config.setdefault("ensembles", [])
        try:
            index = ensembles.index(location)
            ensembles[index].update(props)
        except ValueError:
            ensembles.append(props)
        saved = self.localConfig.save_config(key, False)

        dest_project = managedBy or project
        if dest_project and dest_project.projectRoot != self.projectRoot:
            assert not (managedBy and project)
            saved = self.register_project(dest_project, save=True)
        if saved:
            logger.verbose(
                "Registered %sensemble: %s",
                ("default " if default else ""),
                manifestPath,
            )
        return saved

    def register_project(
        self,
        project: "Project",
        save: bool = False,
    ) -> bool:
        """
        Register a project with this project.
        Return True if this project's config file was updated and saved to disk.
        """
        saved = self.localConfig.register_project(project, save)
        self.workingDirs[project.project_repoview.working_dir] = (
            project.project_repoview
        )
        return saved

    def _load_cloud_vars(
        self, url: str, warnWhenNotFound: bool
    ) -> Tuple[str, Optional[list]]:
        """Fetch the environment's CI variables, bypassing safe mode.

        `YamlConfig.load_yaml` refuses every remote document in safe mode,
        which is right for a url the project itself names. This one isn't:
        the server sets `UNFURL_CLOUD_VARS_URL` as an override (see
        `_patch_ensemble` in server/endpoints.py), so it is trusted even
        though the project being loaded is not. The caller has already
        checked the url is exactly that override.

        The url is gitlab's list-project-variables endpoint, so the reply is
        a json array of variable objects -- the shape `_maplist` expects.
        """
        import json
        import urllib.error
        from urllib.request import urlopen

        shown = url.partition("?")[0]  # the query has a token
        logger.trace("retrieving cloud vars: %s", shown)
        try:
            with urlopen(url) as f:
                return url, json.load(f)
        except urllib.error.URLError:
            if warnWhenNotFound:
                logger.warning("cloud vars %s could not be retrieved", shown)
                return url, None
            raise

    def _environment_for_include(self, url_vars: dict, expanded) -> Optional[str]:
        """The environment whose variables a `maplist` include should select.

        Falls back to the one the current ensemble uses when ENVIRONMENT
        isn't set -- we're still loading, so `manifest_environment_name`
        isn't available yet.
        """
        environment = url_vars.get("ENVIRONMENT")
        if environment:
            return environment
        environment = expanded and expanded.get("default_environment")
        ensembles = expanded and expanded.get("ensembles") or []
        if "manifest_path" in url_vars:
            ensemble_tpl = self._find_ensemble_by_path(
                ensembles, self.projectRoot, url_vars["manifest_path"]
            )
        elif "manifest_alias" in url_vars:
            ensemble_tpl = self._find_missing_ensemble(
                ensembles, self.projectRoot, url_vars["manifest_alias"]
            )
        else:
            ensemble_tpl = LocalConfig._get_default_manifest_tpl(ensembles)
        if ensemble_tpl:
            environment = ensemble_tpl.get("environment", environment)
        return environment

    def load_yaml_include(
        self,
        yamlConfig: YamlConfig,
        templatePath: Union[str, dict],
        baseDir,
        warnWhenNotFound=False,
        expanded=None,
        action: Optional[LoadIncludeAction] = None,
    ):
        """
        This is called while the YAML config is being loaded.
        Returns (url or fullpath, parsed yaml)
        """
        if isinstance(templatePath, dict):
            key = templatePath["file"]
            merge = templatePath.get("merge")
        else:
            key = templatePath
            merge = None

        url_vars = {}
        url_vars.update(self.overrides)
        if action:
            if action.get_key:
                return substitute_env(action.get_key, url_vars)
            if action.check_include:
                return True
            return None  # unsupported action

        if merge == "maplist" and "ENVIRONMENT" not in self.overrides:
            # don't load remote includes for LocalEnv that don't specify an environment
            # XXX (hackish way to avoid loads for transitory LocalEnv objects)
            logger.trace("skipping retrieving url with ENVIRONMENT: %s", key)
            return key, None

        if not key:
            return key, None
        assert isinstance(key, str)
        key = substitute_env(key, url_vars)
        # a yaml include is a mapping; the cloud-vars endpoint returns a
        # json array of variable objects
        template: Union[dict, list, None]
        if key and key == self.overrides.get("UNFURL_CLOUD_VARS_URL"):
            includekey, template = self._load_cloud_vars(key, warnWhenNotFound)
        else:
            includekey, template = yamlConfig.load_yaml(key, baseDir, warnWhenNotFound)
        if merge == "maplist" and template is not None:
            environment = self._environment_for_include(url_vars, expanded)
            template = CommentedMap(_maplist(template, environment))
            logger.debug(
                "retrieved remote environment vars for %s: %s",
                (environment or "defaults"),
                template,
            )
        return includekey, template

    def should_include_path(self, path: str) -> bool:
        return should_include_path(
            self.localConfig.config.expanded.get("include_paths") or [],
            self.localConfig.config.expanded.get("exclude_paths") or [],
            path,
        )


# the interface classes Unfurl itself names in ``.interfaces``
SAFE_INTERFACE_CLASSES = frozenset(("unfurl.support.DelegateAttributes",))


def _safe_interfaces(local_name: str, interfaces: JsonValue) -> Dict[str, JsonValue]:
    """The entries of ``interfaces`` that name a class in
    :data:`SAFE_INTERFACE_CLASSES`."""
    if not isinstance(interfaces, dict):
        logger.warning("Ignoring %s's .interfaces in safe mode", local_name)
        return {}
    allowed: Dict[str, JsonValue] = {}
    for name, class_name in interfaces.items():
        if isinstance(class_name, str) and class_name in SAFE_INTERFACE_CLASSES:
            allowed[name] = class_name
        else:
            logger.warning(
                "Ignoring %s's interface %s in safe mode: %s isn't allowed",
                local_name,
                name,
                class_name,
            )
    return allowed


class LocalConfig:
    """
    Represents the local configuration file, which provides the environment that ensembles run in, including:
      instances imported from other ensembles, inputs, environment variables, secrets and local configuration.
    """

    # how environments merge a key with one of these names, at any depth:
    # a map's keys merge, but a map under one of them replaces the base's map;
    # a list replaces the base's list instead of adding to it
    replaceKeys = [
        "inputs",
        "secrets",
        "locals",
        "external",
        "connections",
        "variables",
        "repositories",
        "instances",
        # lists in an ai section
        "executor",
        "extra_flags",
        "packages",
        "command",
    ]

    def __init__(
        self,
        path=None,
        validate=True,
        yaml_include_hook=None,
        readonly=False,
        safe_mode=False,
    ):
        self._load(path, yaml_include_hook, validate, readonly, safe_mode)

    def _load(
        self,
        path,
        yaml_include_hook,
        validate: bool,
        readonly: bool,
        safe_mode: bool = False,
    ) -> None:
        defaultConfig = {"apiVersion": API_VERSION, "kind": "Project"}
        self.config = YamlConfig(
            defaultConfig,
            path,
            validate,
            os.path.join(_basepath, "unfurl-schema.json"),
            yaml_include_hook,
            readonly=readonly,
            safe_mode=safe_mode,
        )
        self.ensembles = self.config.expanded.get("ensembles") or []
        self.projects = self.config.expanded.get("projects") or {}
        self.localRepositories = self.config.expanded.get("localRepositories") or {}
        self._changed_files: Set[Optional[str]] = set()  # None is the main file

    def _get_own_files(self) -> List[Tuple[Optional[str], Dict[str, Any]]]:
        """The contents of the main file and of the private one that it includes, if any."""
        key, private = self.find_config(True)
        main: Tuple[Optional[str], Dict[str, Any]] = (None, self.config.config)
        return [main, (key, private)] if key else [main]

    @staticmethod
    def _is_same_ensemble(record: dict, tpl: dict) -> bool:
        # not the other keys: duplicate records are merged when they're loaded
        return bool(record.get("file")) and [
            os.path.normpath(record["file"]),
            record.get("project"),
        ] == [os.path.normpath(tpl["file"]), tpl.get("project")]

    def remove_ensemble(self, tpl: dict, duplicates: bool = False) -> None:
        """Remove an ensemble's record, and any ``duplicates``, from the files that have it,
        without saving them."""
        for key, contents in self._get_own_files():
            records = list(contents.get("ensembles") or [])
            found = [record for record in records if self._is_same_ensemble(record, tpl)]
            if not found:
                continue
            for record in found if duplicates else found[:1]:
                records.remove(record)
            contents["ensembles"] = records
            self._changed_files.add(key)
            if not duplicates:
                break
        found = [record for record in self.ensembles if self._is_same_ensemble(record, tpl)]
        for record in found if duplicates else found[:1]:
            self.ensembles.remove(record)

    def set_ensemble(self, tpl: dict, values: dict) -> None:
        """Update an ensemble's record in the file that has it, or add it to the main file,
        without saving it."""
        for key, contents in self._get_own_files():
            for record in contents.get("ensembles") or []:
                if self._is_same_ensemble(record, tpl):
                    record.update(values)
                    self._changed_files.add(key)
                    break
            else:
                continue
            break
        else:
            main = self.config.config
            main["ensembles"] = [*(main.get("ensembles") or []), {**tpl, **values}]
            self._changed_files.add(None)
        if not any(record is tpl for record in self.ensembles):
            self.ensembles.append(tpl)
        tpl.update(values)

    def remove_local_repository(self, folder: str = "", project: str = "") -> None:
        """Remove the record of the repository in ``folder`` or of the ``project``, without saving
        the files, unless an ensemble or an environment still uses its project."""
        folder = folder and os.path.realpath(folder)
        for path, lock in list(self.localRepositories.items()):
            name = lock.get("project")
            if os.path.realpath(path) != folder and (not project or name != project):
                continue
            environments = self.config.expanded.get("environments") or {}
            users = [tpl.get(key) for tpl in self.ensembles for key in ("project", "managedBy")]
            users.extend(env.get("defaultProject") for env in environments.values() if env)
            if name and name in users:
                continue
            del self.localRepositories[path]
            for key, contents in self._get_own_files():
                if contents.get("localRepositories") and path in contents["localRepositories"]:
                    del contents["localRepositories"][path]
                    self._changed_files.add(key)

    def find_ensemble_file(self, tpl: dict) -> Optional[str]:
        """The path of an ensemble's file, or None if it's in a project that isn't on this machine."""
        name = tpl.get("project")
        if not name:
            return os.path.normpath(self.adjust_path(tpl["file"]))
        for path, lock in self.localRepositories.items():
            if lock.get("project") == name:
                root = (self.projects.get(name) or {}).get("file") or ""
                return os.path.normpath(os.path.join(path, root, tpl["file"]))
        return None

    def get_private_path(self) -> Optional[str]:
        """The path of the private file that the main one includes."""
        key, _ = self.find_config(True)
        return self.config._cachedDocIncludes[key][0] if key else None

    def save_changes(self, always_main: bool = True) -> None:
        """Save the files that were changed and, unless ``always_main`` is false, the main one."""
        if always_main or None in self._changed_files:
            self.config.save()
        for key in self._changed_files:
            if key:
                self.config.save_include(key)
        self._changed_files.clear()

    def reload_if_changed(self, validate=False, readonly=None, force=False) -> bool:
        """Re-read the config file from disk if its size differs from when
        we loaded it (likely an earlier request in this process committed
        a newer version), or if ``force``. Returns True if a reload happened.

        Any uncommitted in-memory edits to ``self.config.config`` are
        discarded — callers should reload *before* applying their patch,
        so the patch lands on top of the latest disk content.
        """
        # XXX save m_size in self.config._cachedDocIncludes and check if those files changed too
        # reload if we're changing readonly-ness
        if (
            not force
            and not self.config.config_file_changed()
            and (readonly is None or self.config.readonly == readonly)
        ):
            return False
        if readonly is None:
            readonly = self.config.readonly
        self._load(
            self.config.path,
            self.config.loadHook,
            validate,
            readonly,
        )
        return True

    def adjust_path(self, path):
        """
        Makes sure relative paths are relative to the location of this local config
        """
        return os.path.join(self.config.get_base_dir(), path)

    @staticmethod
    def _get_default_manifest_tpl(ensembles: List[Dict[str, Any]]):
        if len(ensembles) == 1:
            return ensembles[0]
        else:
            for tpl in ensembles:
                if tpl.get("default"):
                    return tpl
        return None

    def get_default_manifest_tpl(self):
        return self._get_default_manifest_tpl(self.ensembles)

    def create_local_instance(self, localName, attributes, safe_mode: bool = False):
        # local or secret
        from .runtime import NodeInstance
        from .support import AttributeManager

        if safe_mode and ".interfaces" in attributes:
            attributes[".interfaces"] = _safe_interfaces(
                localName, attributes[".interfaces"]
            )
        if "default" in attributes:
            attributes.setdefault(".interfaces", {})["default"] = (
                "unfurl.support.DelegateAttributes"
            )
        if "inheritFrom" in attributes:
            attributes.setdefault(".interfaces", {})["inherit"] = (
                "unfurl.support.DelegateAttributes"
            )
        instance = NodeInstance(localName, attributes)
        if safe_mode:
            # evaluates inheritFrom and default in the safe context
            instance.attributeManager = AttributeManager()
            instance.attributeManager.safe_mode = True
        # preload
        instance._get_interface("inherit")
        instance._get_interface("default")
        instance._baseDir = self.config.get_base_dir()
        return instance

    def find_repository_path(self, project_info: dict) -> Optional[str]:
        # prioritize matching by url
        path = self.find_repository_path_by_url(project_info["url"])
        if path:
            return path
        if project_info.get("initial"):
            return self.find_repository_path_by_revision(project_info["initial"])
        return None

    def find_repository_path_by_url(self, repourl: str) -> Optional[str]:
        url = normalize_git_url_hard(repourl)
        for path, tpl in self.localRepositories.items():
            if normalize_git_url_hard(tpl["url"]) == url:
                return path
        return None

    def find_repository_path_by_revision(self, initial_revision) -> Optional[str]:
        for path, tpl in self.localRepositories.items():
            if tpl.get("initial") == initial_revision:
                return path
        return None

    def _get_project_name(self, project):
        repo = project.project_repoview
        for name, val in self.projects.items():
            if normalize_git_url_hard(val["url"]) == normalize_git_url_hard(repo.url):
                return name

        # if project isn't already in projects, use generated name
        # XXX need to replace characters that don't match our namedObjects pattern manifest-schema.json
        name = project.name
        counter = 0
        while name in self.projects:
            counter += 1
            name += "-%s" % counter

        return name

    def find_secret_include(self) -> Tuple[Optional[str], Optional["JsonObject"]]:
        base = self.config.get_base_dir()
        key, include = self.config.search_includes(
            pathPrefix=os.path.join(base, "secrets")
        )
        if key is None:
            key, include = self.config.search_includes(
                pathPrefix=os.path.join(base, "local")
            )
        return key, include

    def register_project(
        self,
        external_project: Project,
        save: bool,
    ) -> bool:
        """
        Register an external project with current project by updating the current project's configuration files.
        If the external project's git repository is local (ie. missing a git remote with an remote url) then save it in the local config ("local/unfurl.yaml") if it exists .
        Otherwise, add it to the main config ("unfurl.yaml"). If the external project has shared environments they will be added here with the "defaultProject" key set.

        Args:
            project (Project): The project to register.
            save (bool): Whether to save the config file.

        Return True if this project's config file was updated and saved to disk.

        """
        # update, if necessary, localRepositories and projects
        key, local = self.find_config(True)

        repo = external_project.project_repoview
        localRepositories = local.setdefault("localRepositories", {})
        lock = repo.lock()
        external_name = self._get_project_name(external_project)
        lock["project"] = external_name
        changed = False
        if localRepositories.get(repo.working_dir) != lock:
            localRepositories[repo.working_dir] = lock
            changed = True

        if repo.is_local_only():
            current_project_config = local
        else:
            current_project_config = self.config.config

        projects_changed = False
        externalProject = dict(
            url=normalize_git_url(repo.url, 1),
            initial=repo.get_initial_revision(),
        )
        file = os.path.relpath(external_project.projectRoot, repo.working_dir)
        if file and file != ".":
            externalProject["file"] = file

        self.projects[external_name] = externalProject
        project_tpl = current_project_config.setdefault("projects", {})
        if project_tpl.get(external_name) != externalProject:
            if external_name in project_tpl:
                save = True  # force save if existing project needs updating
            project_tpl[external_name] = externalProject
            projects_changed = True

        # set defaultProject to the external project in any environment
        # that the external project claims as default
        environments_default_for = (
            external_project.localConfig.environments_with_self_as_default()
        )
        if environments_default_for:
            for env_name in environments_default_for:
                environment = current_project_config.setdefault(
                    "environments", {}
                ).setdefault(env_name, {})
                if environment.get("defaultProject") != external_name:
                    environment["defaultProject"] = external_name
                    projects_changed = True
                    save = True  # force save

        if not save:
            return False
        if current_project_config is self.config.config:
            local_changed = changed
            main_changed = projects_changed
        else:
            local_changed = changed or projects_changed
            main_changed = False
        if main_changed or local_changed:
            local_path = key if local_changed else None
            saved = self.save_config(local_path, main_changed)
            if saved and self.config.path:
                if local_path:
                    config_path = os.path.join(
                        os.path.dirname(self.config.path), local_path
                    )
                else:
                    config_path = self.config.path
                logger.verbose(
                    "Registered project with parent project at %s",
                    config_path,
                )
            return saved
        return False

    def save_config(self, key: Optional[str], main: bool) -> bool:
        if self.config.readonly:
            return False
        if key:
            self.config.save_include(key)
        if not key or main:
            self.config.save()
        return True

    def find_config(self, find_local: bool) -> Tuple[Optional[str], Dict[str, Any]]:
        if not find_local:
            local: Optional[Dict[str, Any]] = self.config.config
            assert isinstance(local, dict)
            return None, self.config.config
        key, local = self.config.search_includes(key="localRepositories")
        if not key and "localRepositories" not in self.config.config:
            # localRepositories doesn't exist, see if we are including a file inside "local"
            pathPrefix = os.path.join(self.config.get_base_dir(), "local")
            key, local = self.config.search_includes(pathPrefix=pathPrefix)
        if not key:
            local = self.config.config
        assert isinstance(local, dict)
        return key, local

    def environments_with_self_as_default(self) -> List[str]:
        """
        Returns a list with the names of environments with "defaultProject" set to "SELF".
        """
        contexts = self.config.expanded.get("environments") or {}
        return [
            name
            for name, context in contexts.items()
            if context and context.get("defaultProject") == "SELF"
        ]


def _maplist(template, environment_scope=None):
    for var in template:
        scope = var.get("environment_scope", "*")
        if scope != "*" and environment_scope != "*" and scope != environment_scope:
            # match or if environment_scope is None skip any != *
            continue
        value = var["value"]
        if var.get("variable_type") == "file":
            value = save_to_tempfile(value, var["key"]).name
        elif var.get("masked"):
            value = wrap_sensitive_value(value)
        yield var["key"], value


class LocalEnv:
    """
    This class represents the local environment that an ensemble runs in, including
    the local project it is part of and the home project.
    """

    project: Optional[Project] = None
    parent: Optional["LocalEnv"] = None
    # True if the ensemble is loaded as another ensemble's external import
    external: bool = False

    def __init__(
        self,
        manifestPath: Optional[str] = None,
        homePath: Optional[str] = None,
        parent: Optional["LocalEnv"] = None,
        project: Optional[Project] = None,
        can_be_empty: bool = False,
        override_environment: Optional[str] = None,
        overrides: Optional[Dict[str, Any]] = None,
        readonly: Optional[bool] = False,
        create_if_missing: bool = False,
    ) -> None:
        """
        If manifestPath is None find the first unfurl.yaml or ensemble.yaml
        starting from the current directory. If no ensemble is found then raise an error unless ``can_be_empty`` is True.
        In that case, if no project file is found, use the home project if it's present,
        otherwise, raise an error.

        If homepath is set it overrides $UNFURL_HOME
        (and an empty string disable the home path).
        Otherwise the home path will be set to $UNFURL_HOME or the default home location.
        """
        import logging

        logger = logging.getLogger("unfurl")
        self.logger = logger
        self.manifest_environment_name = None
        # the project in the ensemble's folder that self.project inherits from
        self._ensemble_project: Optional[Project] = None
        self.overrides: dict = overrides or (parent and parent.overrides.copy()) or {}
        self.readonly = readonly
        if override_environment is not None:
            # aka the --use-environment option
            # hackishly, "" is a valid option used by load_yaml_include
            self.overrides["ENVIRONMENT"] = override_environment
        if os.getenv("UNFURL_SKIP_VAULT_DECRYPT"):
            self.overrides["UNFURL_SKIP_VAULT_DECRYPT"] = True
        if os.getenv("UNFURL_SKIP_UPSTREAM_CHECK"):
            self.overrides["UNFURL_SKIP_UPSTREAM_CHECK"] = True
        # Don't stomp a per-call UNFURL_SEARCH_ROOT (e.g. the
        # `clone_root` the server passes into `_make_readonly_localenv`
        # for an export of a cloned repo) with the process-wide env var,
        # otherwise the wider env cap re-discovers the *parent* project
        # of the clone (e.g. tmp/ufsv) and adopts it as
        # `localenv.project`, even though `localenv.manifestPath` is set
        # correctly to the cloned repo's ensemble-template.yaml.
        if "UNFURL_SEARCH_ROOT" not in self.overrides and os.getenv("UNFURL_SEARCH_ROOT"):
            self.overrides["UNFURL_SEARCH_ROOT"] = os.getenv("UNFURL_SEARCH_ROOT")
        if self.overrides.get("UNFURL_SKIP_VAULT_DECRYPT"):
            self.overrides["skip_secret_files"] = True
        if os.getenv("UNFURL_PACKAGE_RULES"):
            self.overrides["UNFURL_PACKAGE_RULES"] = os.getenv("UNFURL_PACKAGE_RULES")
        if os.getenv("UNFURL_CLOUD_SERVER"):
            self.overrides["UNFURL_CLOUD_SERVER"] = os.getenv("UNFURL_CLOUD_SERVER")

        if parent:
            self.parent = parent
            self._projects: dict = parent._projects
            self._manifests: dict = parent._manifests
            self.homeConfigPath: Optional[str] = parent.homeConfigPath
            self.homeProject: Optional[Project] = parent.homeProject
            self.make_resolver: Optional[Callable] = parent.make_resolver
            self.loader_cache: dict = parent.loader_cache
            self.loader_cache_mtimes: Dict[str, float] = parent.loader_cache_mtimes
            self.files_read: FileStamps = parent.files_read
        else:
            self._projects = {}
            self._manifests = {}
            self.homeConfigPath = get_home_config_path(homePath)
            self.homeProject = self._get_home_project()
            self.make_resolver = None
            self.loader_cache = {}
            self.loader_cache_mtimes = {}
            self.files_read = {}

        self._resolve_path_and_project(
            manifestPath or "",
            can_be_empty,
            self.overrides.get("UNFURL_SEARCH_ROOT", os.sep),
        )
        if override_environment:
            # set after _resolve_path_and_project() is called
            self.manifest_environment_name = override_environment
        if project:
            # this arg is used in init.py when creating a project
            # overrides what was set by _resolve_path_and_project()
            self._projects[project.localConfig.config.path] = project
            self.project = project

        if self.project and not parent:  # only log once
            logger.info("Loaded project at %s", self.project.localConfig.config.path)
        self.toolVersions: dict = {}
        self.instance_repoview = self._get_instance_repoview()
        if not self.manifestPath and not self.project and not manifestPath:
            if self.homeProject:
                self.project = self.homeProject
            elif create_if_missing:
                self.project = Project(DefaultNames.LocalConfig, None, None)
            else:
                # this can happen when can_be_empty is True
                raise UnfurlError(
                    f"Can't find an Unfurl ensemble or project or home project in {os.getcwd()}."
                )
        self.config = (
            self.project
            and self.project.localConfig
            or self.homeProject
            and self.homeProject.localConfig
            or LocalConfig()
        )
        self._set_environment(override_environment)

    def _set_environment(self, override_environment: Optional[str]) -> None:
        if override_environment and override_environment != "defaults":
            assert override_environment == self.manifest_environment_name, (
                self.manifest_environment_name
            )
            project = self.project or self.homeProject
            if not project or self.manifest_environment_name not in project.contexts:
                raise UnfurlError(
                    f'No environment named "{self.manifest_environment_name}" found.'
                )

    def _resolve_path_and_project(
        self, manifest_path: str, can_be_empty: bool, stop_at: str = os.sep
    ) -> None:
        if manifest_path:
            # both manifest path and project are set if both are in the same directory
            foundManifestPath, project = self._find_given_manifest_or_project(
                os.path.abspath(manifest_path)
            )
            if not foundManifestPath and not project and os.path.isdir(manifest_path):
                # only private files can be left of an ensemble whose branch isn't checked out
                parent = self.find_project(
                    os.path.dirname(os.path.abspath(manifest_path)), stop_at
                )
                location = parent and parent.find_missing_ensemble(manifest_path)
                if not location or not location.get("branch"):
                    message = f"Can't find an Unfurl ensemble or project in folder {manifest_path}"
                    raise UnfurlError(message)
        else:
            # manifestPath not specified so search current directory and parents for either a manifest or a project
            # raises if not found and not can_be_empty
            foundManifestPath, project = self._search_for_manifest_or_project(
                ".", can_be_empty
            )

        self.manifestPath = foundManifestPath
        if foundManifestPath:
            if not project:
                # set overrides because the yaml loader needs access to this while the project is being instantiated
                self.overrides["manifest_path"] = foundManifestPath
                project = self.find_project(os.path.dirname(foundManifestPath), stop_at)
        elif project:
            # the manifestPath was pointing to a project, not a manifest
            manifest_path = ""
        elif manifest_path:
            # set this because the yaml loader needs access to this while the project is being instantiated
            self.overrides["manifest_alias"] = manifest_path
            # if manifestPath doesn't point to a project or ensemble,
            # look for a project in the current directory and then see if the project has a manifest with that name
            # or if the path is an ensemble whose branch isn't checked out
            project = self.find_project(
                os.path.dirname(os.path.abspath(manifest_path)), stop_at
            )
            if not project:
                raise UnfurlError(
                    "Ensemble manifest does not exist: '%s'" % manifest_path
                )

        if project:
            project = self._resolve_from_config(
                manifest_path, can_be_empty, stop_at, project
            )
            self.project = project
            if self.manifest_environment_name is None:
                # don't set this if the nested project already set it
                self.manifest_environment_name = project.get_default_environment()
        else:
            self.project = None

    def _resolve_from_config(
        self, manifest_path: str, can_be_empty: bool, stop_at: str, project: Project
    ) -> Project:
        self.manifest_environment_name = project.get_default_environment()
        if self.manifestPath:
            # We're pointing directly at a manifest path,
            # look up project info to get its context
            location = project.find_ensemble_by_path(self.manifestPath)
        else:
            if manifest_path:
                # manifest_path wasn't found, see if it's a named manifest
                location = project.find_missing_ensemble(manifest_path)
                if not location:
                    raise UnfurlError(f'Could not find ensemble "{manifest_path}"')
            elif self.overrides.get("skip_default_ensemble"):
                location = None
            else:
                location = project.localConfig.get_default_manifest_tpl()
                if not location:
                    self.manifestPath = project.search_for_default_manifest()
                    if not can_be_empty and self.manifestPath is None:
                        raise UnfurlError(
                            f'Can not find an ensemble at a default location in "{project.projectRoot}"'
                        )
        if location:
            self.manifest_environment_name = location.get(
                "environment", self.manifest_environment_name
            )
            self.manifestPath = project.adjust_manifest_path(location, self)
            if "managedBy" in location:
                # this ensemble is managed by another project
                managed_project = project.get_managed_project(location, self)
                if managed_project:
                    return managed_project

        if self.manifestPath:
            ensemble_project_path = os.path.join(
                os.path.dirname(self.manifestPath), DefaultNames.LocalConfig
            )
            # look for a project in the same directory as the manifest
            if ensemble_project_path != project.projectRoot and os.path.exists(
                ensemble_project_path
            ):
                project = self.get_project(ensemble_project_path, self.homeProject)

        # projects can be nested (handle stand-alone ensemble repositories)
        dirname, tail = os.path.split(project.projectRoot)
        if tail in (DefaultNames.ProjectDirectory, DefaultNames.HiddenProjectDirectory):
            dirname = os.path.dirname(dirname)
        parent_project = self.find_project(dirname, stop_at)
        if parent_project and parent_project is not self.homeProject:
            #  (outer) parent_project inherits (overrides) (nested) project
            parent_project._set_parent_project(project, False)
            self._ensemble_project = project
            return parent_project
        return project

    def _get_home_project(self) -> Optional[Project]:
        homeProject = None
        if self.homeConfigPath:
            if not os.path.exists(self.homeConfigPath):
                self.logger.warning(
                    'UNFURL_HOME environment variable is set but does not exist: "%s"',
                    self.homeConfigPath,
                )
            else:
                homeProject = self.get_project(
                    self.homeConfigPath, None, safe_mode=False
                )
                if not homeProject:
                    self.logger.warning(
                        'Could not load home project at: "%s"', self.homeConfigPath
                    )
                else:
                    self.logger.info('Using home project at: "%s"', self.homeConfigPath)
        return homeProject

    def get_vault_password(self, vaultId: str = "default") -> Optional[str]:
        # used by __main__.vaultclient
        project = self.project or self.homeProject
        if project:
            return project.get_vault_password(self.manifest_environment_name, vaultId)
        return None

    def _get_own_vault_ids(self) -> Collection[str]:
        """The vault ids that the ensemble's own project declares."""
        project = self.project and self.project.parentProject
        if not project or not self._is_ensemble_project(project):
            return ()
        # a clone of the project doesn't get the passwords of its ensembles' branches
        if any(tpl.get("branch") for tpl in project.localConfig.ensembles):
            return ()
        context = project.get_own_context(self.manifest_environment_name)
        vault_ids = (context.get("secrets") or {}).get("vault_secrets") or ()
        return [vault_id for vault_id in vault_ids if vault_id != mergeStrategyKey]

    def get_vault(self) -> Optional[VaultLib]:
        project = self.project or self.homeProject
        if project:
            vault = project.make_vault_lib(
                self.manifest_environment_name, self._get_own_vault_ids()
            )
            if vault:
                self.logger.info(
                    "Vault password found, configuring vault ids: %s",
                    [s[0] for s in vault.secrets if s[0] != mergeStrategyKey],
                )
        else:
            vault = None
        if not vault:
            msg = "No vault password found"
            if self.manifest_environment_name:
                msg += f" for environment {self.manifest_environment_name}"
            self.logger.debug(msg)
        return vault

    def add_files_read(self, files: FileStamps) -> None:
        for path, stamp in files.items():
            # what was loaded first can be in use already
            self.files_read.setdefault(path, stamp)

    def add_config_files_read(self) -> None:
        """Record the files that decide this environment's project and its settings."""
        project = self.project
        if project:
            for used in [project, *project.get_ancestors()]:
                self.add_files_read(used._config_files)
            root = Path(project.projectRoot)
            for folder in Path(self.manifestPath or root).parents:
                if root not in folder.parents:
                    break
                # one created here later would be the ensemble's project
                config = str(folder / DefaultNames.LocalConfig)
                self.add_files_read(stamp_files([config]))
        if self.homeProject:
            self.add_files_read(self.homeProject._config_files)

    def refresh(self) -> None:
        """Forget the parsed files that changed on disk and reload the projects that did."""
        for key, (_, _, files) in list(self.loader_cache.items()):
            if files_changed(files):
                del self.loader_cache[key]
        projects = list(self._projects.values())
        changed = [project for project in projects if project.config_changed()]
        for project in changed:
            project.reload()
        if changed:
            # a project merges its parent's environments, so parents go first
            for project in sorted(projects, key=lambda p: len(p.get_ancestors())):
                project._refresh_contexts()
            if self.project:
                self.config = self.project.localConfig

    @property
    def safe_mode(self) -> bool:
        """Whether this environment loads its content in safe mode."""
        return bool(self.overrides.get("safe_mode"))

    def get_manifest(
        self,
        path: Optional[str] = None,
        skip_validation: bool = False,
        safe_mode: Optional[bool] = None,
        save_invalidated_cache: bool = True,
    ) -> "YamlManifest":
        """Load the ensemble, from the manifest cache if it's still valid.

        With ``save_invalidated_cache``, a cache that couldn't be used is saved again after the load.
        """
        from .yamlmanifest import YamlManifest

        if path and path != self.manifestPath:
            # share projects and ensembles
            localEnv = LocalEnv(path, parent=self, readonly=self.readonly)
            return localEnv.get_manifest(
                skip_validation=skip_validation,
                safe_mode=safe_mode,
                save_invalidated_cache=save_invalidated_cache,
            )
        else:
            assert self.manifestPath, "check manifestPath before calling get_manifest"
            if safe_mode is None:
                safe_mode = self.safe_mode
            manifest: Optional[YamlManifest] = self._manifests.get(self.manifestPath)
            if manifest and manifest.safe_mode != bool(safe_mode):
                # loaded in the other mode: load it again in this one
                manifest = None
            if not manifest:
                # Try to load from pickle cache first (unless disabled via env var)
                use_cache = os.getenv("UNFURL_USE_CACHE") or ""
                pickle_path = YamlManifest.get_manifest_cache_path(self.manifestPath)
                invalidated = False
                if (
                    not self.parent  # only load top-level manifest from cache
                     # safe_mode disables cache unless overridden with use_local_cache
                    and (not safe_mode or self.overrides.get("use_local_cache"))
                    and "noload" not in use_cache
                    and os.path.exists(pickle_path)
                ):
                    invalidated = True
                    try:
                        manifest = YamlManifest.restore_from_pickle(pickle_path, self)
                        if manifest:
                            self._manifests[self.manifestPath] = manifest
                            return manifest
                    except Exception as e:
                        logger.warning(
                            f"Failed to load cache at {pickle_path}, falling back to YAML: {e}",
                            exc_info=True,
                        )

                # Normal YAML loading (either no pickle or pickle failed)
                # should load vault ids from context
                vault = self.get_vault()

                manifest = YamlManifest(
                    localEnv=self,
                    vault=vault,
                    skip_validation=skip_validation,
                    safe_mode=bool(safe_mode),
                )
                self._manifests[self.manifestPath] = manifest
                if invalidated and save_invalidated_cache:
                    # commands that don't save the ensemble would otherwise leave the cache invalid
                    manifest._save_cache()
            return manifest

    def get_project(
        self,
        path: str,
        homeProject: Optional[Project],
        safe_mode: Optional[bool] = None,
    ) -> Project:
        path = Project.normalize_path(path)
        project = self._projects.get(path)
        if not project:
            project = Project(
                path,
                homeProject,
                self.overrides,
                readonly=self.readonly,
                safe_mode=safe_mode,
            )
            self._projects[path] = project
        return project

    def get_external_manifest(
        self,
        location: dict,
        skip_validation: bool,
        safe_mode: bool,
    ) -> Optional["YamlManifest"]:
        localEnv = self._get_external_localenv(location)
        if localEnv:
            localEnv.external = True
            return localEnv.get_manifest(
                skip_validation=skip_validation, safe_mode=safe_mode
            )
        else:
            return None

    def _get_external_localenv(
        self, location: dict, currentProject: Optional[Project] = None
    ) -> Optional["LocalEnv"]:
        # currentProject because this method might be called before self.project was set
        assert "project" in location
        project = None
        repo = None
        projectName = location["project"]
        if not currentProject:
            currentProject = self.project
        if currentProject:
            project = currentProject.localConfig.projects.get(projectName)

        if not project and self.homeProject:
            project = self.homeProject.localConfig.projects.get(projectName)
            # allow "home" to refer to the home project
            if not project and projectName == "home":
                repoview = self.homeProject.project_repoview
                if not repoview:
                    return None
                repo = repoview.repo
                file = ""

        if project:
            url, file, revision = split_git_url(project["url"])
            if currentProject:
                repo = currentProject.find_repo(url)
            if not repo:
                repo = self.find_repo(url)
            if project.get("file"):
                file = os.path.join(file, project.get("file"))

        if not repo:
            return None

        projectRoot = os.path.join(repo.working_dir, file)
        return LocalEnv(
            os.path.join(projectRoot, location.get("file") or ""),
            parent=self,
            readonly=self.readonly,
        )

    def _find_given_manifest_or_project(
        self, path: str
    ) -> Tuple[Optional[str], Optional[Project]]:
        if not os.path.exists(path):
            return None, None
        if os.path.isdir(path):
            manifest_path = os.path.join(path, DefaultNames.Ensemble)
            if not os.path.exists(manifest_path):
                manifest_path = ""
            test = os.path.join(path, DefaultNames.LocalConfig)
            if os.path.exists(test):
                return manifest_path, self.get_project(test, self.homeProject)
            else:
                for project_dir_name in (DefaultNames.ProjectDirectory, DefaultNames.HiddenProjectDirectory):
                    test = os.path.join(path, project_dir_name)
                    if os.path.exists(test):
                        return manifest_path, self.get_project(test, self.homeProject)
                return manifest_path, None
        else:
            assert os.path.isfile(path)
            if os.path.basename(path) == DefaultNames.LocalConfig:
                # assume unfurl.yaml is a project file
                return None, self.get_project(path, self.homeProject)
            # assume its a pointing to an ensemble and check if there's also a project in the directory
            return path, self._find_given_manifest_or_project(os.path.dirname(path))[1]

    def _get_instance_repoview(self) -> Optional[RepoView]:
        if not self.manifestPath:
            return None
        instanceDir = os.path.dirname(self.manifestPath)
        if self.project:
            return self.project.find_path_in_repos(instanceDir)[0]
        # find_containing_repo, not the git-only walker: a proxied package has no
        # .git, so the git-only walk skips it and returns the repo it was
        # materialized into, which may have no remote to identify it by.
        repo = Repo.find_containing_repo(instanceDir)
        if repo:
            return repo.as_repo_view()
        else:
            return None

    # NOTE returns repos outside of this LocalEnv
    # (every repo found in localRepositories)
    def _get_repos(self, include_parents=False) -> List[Repo]:
        repos = []
        project = self.project
        while project:
            repos.extend(project._get_repos())
            if not include_parents:
                break
            project = project.parentProject
        if (
            self.instance_repoview
            and self.instance_repoview.repo
            and self.instance_repoview.repo not in repos
        ):
            return repos + [self.instance_repoview.repo]
        else:
            return repos

    def _search_for_manifest_or_project(
        self, dir: str, can_be_empty: bool, stop_at=os.sep
    ) -> Tuple[str, Optional[Project]]:
        current = os.path.abspath(dir)
        while current and current != stop_at:
            test = os.path.join(current, DefaultNames.Ensemble)
            if os.path.exists(test):
                manifest_path = test
            else:
                manifest_path = ""

            test = os.path.join(current, DefaultNames.LocalConfig)
            if os.path.exists(test):
                return manifest_path, self.get_project(test, self.homeProject)

            for project_dir_name in (DefaultNames.ProjectDirectory, DefaultNames.HiddenProjectDirectory):
                test = os.path.join(current, project_dir_name)
                if os.path.exists(test):
                    return manifest_path, self.get_project(test, self.homeProject)

            if manifest_path:
                return manifest_path, None

            current = os.path.dirname(current)

        if can_be_empty:
            return "", None

        message = "Can't find an Unfurl ensemble or project in the current directory (or any of the parent directories)"
        raise UnfurlError(message)

    def find_project(
        self, testPath: str, stopPath: Optional[str] = None
    ) -> Optional[Project]:
        """
        Walk parents looking for unfurl.yaml
        """
        path = Project.find_path(testPath, stopPath)
        if path is not None:
            return self.get_project(path, self.homeProject)
        return None

    def get_context(self, context: Optional[dict] = None) -> Dict[str, Any]:
        """
        Return a new context that merges the given context with the local context.
        """
        context = context or {}
        project = self.project or self.homeProject
        if project:
            # the project is shared, so its parent can be another ensemble's folder project
            parent = self._ensemble_project if project is self.project else None
            return project.get_context(self.manifest_environment_name, context, parent)
        return context

    def get_own_projects(self) -> Iterator[Project]:
        """The projects whose environments ``get_context`` merges."""
        project = self.project or self.homeProject
        parent = self._ensemble_project if project is self.project else None
        while project:
            yield project
            project, parent = parent or project.parentProject, None

    def only_user_sets(self, project: Project, setting: FileValue) -> bool:
        """Whether the setting is in the home project, or in the project's untracked local/unfurl.yaml."""
        if project is self.homeProject:
            return is_relative_to(setting.file, project.projectRoot)
        return project.is_untracked_local_config(setting)

    @staticmethod
    def get_runtime(
        ensemble_path: Optional[str], home_path: Optional[str]
    ) -> Optional[str]:
        home_config_path = get_home_config_path(home_path)
        if home_config_path:
            venv_path = os.path.join(os.path.dirname(home_config_path), ".venv")
            if os.path.isdir(venv_path):
                return "venv:" + venv_path
        project_path = Project.find_path(
            ensemble_path or ".", os.getenv("UNFURL_SEARCH_ROOT")
        )
        if project_path:
            venv_path = os.path.join(os.path.dirname(project_path), ".venv")
            if os.path.isdir(venv_path):
                return "venv:" + venv_path
        return None

    def get_local_instance(
        self, name: str, context: dict, safe_mode: Optional[bool] = None
    ) -> Tuple["NodeInstance", dict]:
        # returns NodeInstance, spec
        assert name in ["locals", "secrets", "local", "secret"]
        attributes = dict(context.get(name) or {})
        # schema is reserved property name
        spec = dict(schema=attributes.pop("schema", None))
        return (
            self.config.create_local_instance(
                name.rstrip("s"),
                attributes,
                self.safe_mode if safe_mode is None else safe_mode,
            ),
            spec,
        )

    def get_ensemble_project(self) -> Optional[Project]:
        if self.project:
            parent = self.project.parentProject
            if parent and parent is not self.homeProject:
                return parent
        return self.project

    def get_repositories_and_package_specs(
        self,
    ) -> Tuple[Dict[str, Any], List["PackageSpec"]]:
        """
        Extract repositories and package specs from the environment context.
        Returns a tuple of (repositories dict, package_specs list).
        """
        from .manifest import relabel_dict

        context = self.get_context()
        repositories = {}
        package_specs: List[PackageSpec] = []
        for key, value in relabel_dict(context, self, "repositories").items():
            if is_package_rule_key(key):
                assert isinstance(value, dict)
                package_specs.append(
                    PackageSpec(key, value.get("url"), value.get("revision"))
                )
            else:
                repositories[key] = value
        env_package_spec: Optional[str] = cast(dict, context.get("variables", {})).get(
            "UNFURL_PACKAGE_RULES", self.overrides.get("UNFURL_PACKAGE_RULES")
        )
        if not env_package_spec and self.overrides.get("UNFURL_CLOUD_SERVER"):
            env_package_spec = "unfurl.cloud " + self.overrides["UNFURL_CLOUD_SERVER"]
        if env_package_spec:
            package_specs.extend(package_specs_from_rules(env_package_spec))
        return repositories, package_specs

    def __getstate__(self):
        state = self.__dict__.copy()
        state["loader_cache"] = {}  # don't pickle cache
        state.pop("files_read", None)
        # a request's, holding its credentials: the restoring request sets its own
        state["make_resolver"] = None
        return state

    def __setstate__(self, state: dict) -> None:
        self.__dict__.update(state)
        self.files_read = {}

    def _find_repo(
        self, repoURL: str, revision: Optional[str] = None
    ) -> Tuple[Optional[RepoView], str, bool]:
        """
        Find a repository matching the URL and revision.

        Returns (repoview, url, match) where match is True if the revision matches.
        The URL may be rewritten to include credentials.
        RepoView is None if not found.
        """
        project = self.project or self.homeProject
        ensemble_dir = self._ensemble_dir()
        count = 0
        candidate = None
        while project:
            count += 1
            assert count < 6, (
                project.projectRoot,
                project.parentProject and project.parentProject.projectRoot,
            )
            found, repoURL, match = project._find_repo(repoURL, revision, ensemble_dir)
            if found and match:
                return found, repoURL, match
            # keep the first copy at another revision, unless this one is the ensemble's own
            if found and (candidate is None or self._is_ensemble_copy(found.repo)):
                candidate = found
            project = project.parentProject
        return candidate, repoURL, False

    def _ensemble_dir(self) -> Optional[str]:
        """The folder of this ensemble, if it's inside a project and isn't its root:
        where it keeps its own copies of repositories."""
        if not self.manifestPath or not self.project:
            return None
        ensemble_dir = os.path.realpath(os.path.dirname(self.manifestPath))
        if ensemble_dir == os.path.realpath(self.project.projectRoot):
            return None
        return ensemble_dir

    def _is_ensemble_copy(self, repo: Optional[Repo]) -> bool:
        """Whether ``repo`` is a copy in this ensemble's folder."""
        ensemble_dir = self._ensemble_dir()
        return bool(
            ensemble_dir
            and repo
            and repo.working_dir
            and os.path.realpath(os.path.dirname(os.path.normpath(repo.working_dir)))
            == ensemble_dir
        )

    def link_base_for(self, repo: Optional[Repo]) -> Optional[str]:
        """The folder whose ``tosca_repositories`` links to ``repo`` if it's this ensemble's own copy."""
        return self._ensemble_dir() if self._is_ensemble_copy(repo) else None

    def find_repo(self, repoURL: str, revision: Optional[str] = None) -> Optional[Repo]:
        repoview, _, _ = self._find_repo(repoURL, revision)
        if repoview is None:
            return None
        return repoview.repo

    def _create_working_dir(
        self,
        repoURL,
        revision,
        basepath,
        package: Optional[Package] = None,
        ensemble_dir: Optional[str] = None,
    ) -> Optional[Repo]:
        """Clone ``repoURL``, into ``ensemble_dir`` if given, otherwise into the project ``basepath`` is in."""
        start = project = self.project or self.homeProject
        if not start:
            logger.warning(
                "Can not create clone repository, ensemble is not in an Unfurl project."
            )
            return None
        username = password = None
        if self.overrides.get("transient_url_credentials"):
            # the hosted server's: clone with them, but don't store them in
            # the clone, which other users' requests share
            repoURL, username, password = split_url_credentials(repoURL)
        if ensemble_dir:
            # the ensemble's own project if it has one, so a later run finds the copy there
            project = start.parentProject if self._is_ensemble_project(start.parentProject) else start
        else:
            while project:
                if basepath is None or project.is_path_in_project(basepath):
                    break
                project = project.parentProject
            else:  # no break
                project = start
        assert project
        return project.create_working_dir(
            repoURL,
            revision,
            package,
            username=username,
            password=password,
            # an untrusted project's: a committed symlink could expose a file
            # outside the clone
            symlinks=not self.overrides.get("safe_mode"),
            parent_dir=ensemble_dir,
        )

    def use_ensemble_project(self, default_parent: Optional[Project]) -> None:
        """After ``manifestPath`` changes, make the project in the ensemble's folder the
        parent of ``self.project``, as loading the ensemble on its own does; or
        ``default_parent`` if the ensemble has no project of its own."""
        assert self.project and self.manifestPath
        parent = default_parent
        config = os.path.join(os.path.dirname(self.manifestPath), DefaultNames.LocalConfig)
        if os.path.exists(config) and os.path.realpath(
            os.path.dirname(config)
        ) != os.path.realpath(self.project.projectRoot):
            parent = self.get_project(config, self.homeProject)
        self._ensemble_project = parent
        if self.project.parentProject is not parent:
            self.project._set_parent_project(parent, False)

    def _is_ensemble_project(self, project: Optional[Project]) -> bool:
        """Whether ``project`` is the one in this ensemble's folder."""
        return bool(
            project
            and project is not self.homeProject
            and os.path.realpath(project.projectRoot.rstrip("/")) == self._ensemble_dir()
        )

    def _keep_out_symlinks(self, repo: GitRepo) -> None:
        """In safe mode, have checkouts in ``repo``, cloned before it set this,
        write committed symlinks as plain files."""
        if self.overrides.get("safe_mode"):
            repo.repo.git.config("core.symlinks", "false")

    def _credentials_for(self, url: str) -> Optional[Tuple[str, str]]:
        project = self.project or self.homeProject
        while project:
            credentials = project._credentials_for(url)
            if credentials:
                return credentials
            project = project.parentProject
        return None

    def _upstream_credentials(self, repo: GitRepo) -> ContextManager[None]:
        """Give ``repo``'s git commands the credentials for its remote's host
        (see :py:meth:`_credentials_for`) when its url has none of its own."""
        url = repo.url
        credentials = not urlsplit(url).username and self._credentials_for(url)
        if not credentials:
            return contextlib.nullcontext()
        return repo.with_credentials(url, *credentials)

    def pull_repo(self, repo: GitRepo, revision: Optional[str] = None) -> bool:
        """Fast-forward ``repo`` from its remote, as working dirs found here are."""
        self._keep_out_symlinks(repo)
        with self._upstream_credentials(repo):
            return repo.pull(revision=revision)

    def find_or_create_working_dir(
        self,
        repoURL: str,
        revision: Optional[str] = None,
        basepath: Optional[str] = None,
        checkout_args: dict = {},
        package: Optional["Package"] = None,
        pinned_by_ensemble: bool = False,
    ) -> Tuple[Optional[Repo], Optional[str], Optional[bool]]:
        """Find or clone a copy of ``repoURL`` at ``revision``. If the ensemble's own YAML
        declares the revision (``pinned_by_ensemble``) and the copy found is at another,
        clone it into the ensemble's folder instead of checking it out in that copy."""
        repoview, url, exact = self._find_repo(repoURL, revision)
        created = False
        locked = package and package.locked or False
        if repoview is not None:
            repo = repoview.repo
            assert repo
            ensemble_dir = self._ensemble_dir()
            if (
                pinned_by_ensemble
                and revision
                and not exact
                and ensemble_dir
                and not self._is_ensemble_copy(repo)
            ):
                # don't check out another revision in a copy other ensembles use
                logger.info(
                    "Cloning revision %s into %s: the copy at %s is at another revision",
                    revision,
                    ensemble_dir,
                    repo.working_dir,
                )
                own = self._create_working_dir(url, revision, basepath, package, ensemble_dir)
                if not own:
                    return None, None, None
                if checkout_args and isinstance(own, GitRepo):
                    own.checkout(revision, **checkout_args)
                return own, own.revision, True
            logger.verbose(
                "Using existing repository at %s for %s", repo.working_dir, repoURL
            )
            if not locked and not (repoview.package and repoview.package.locked):
                dirty = repo.is_dirty()
                if (revision and not exact) or checkout_args:
                    if dirty:
                        logger.warning(
                            f"{repo.working_dir} is dirty, skipping checking out revision {revision}"
                        )
                    else:
                        if isinstance(repo, ProxiedRepo):
                            gitrepo = repo._ensure_git()
                        else:
                            gitrepo = cast(GitRepo, repo)
                        missing = bool(revision) and not gitrepo.resolve_rev_spec(
                            revision
                        )
                        self._keep_out_symlinks(gitrepo)
                        with self._upstream_credentials(gitrepo):
                            gitrepo.checkout(
                                revision or "", fetch_first=missing, **checkout_args
                            )
                        repoview.repo = repo = gitrepo
                if (
                    not self.overrides.get("UNFURL_SKIP_UPSTREAM_CHECK")
                    and isinstance(repo, GitRepo)
                    and not dirty
                ):
                    self.pull_repo(repo, revision)
        else:
            # url is the repoUrl (possibly rewritten) at this point
            # git-local repos must already exist locally
            if url.startswith("git-local://"):
                return None, None, None

            # a copy pinned by the ensemble isn't the shared one: others would use it at its revision
            own_dir = self._ensemble_dir() if pinned_by_ensemble and revision else None
            repo = self._create_working_dir(url, revision, basepath, package, own_dir)
            created = True
            if not repo:
                return None, None, None
            if checkout_args and isinstance(repo, GitRepo):
                repo.checkout(revision or "", **checkout_args)

        return repo, repo.revision, created

    def find_path_in_repos(
        self, path: str, importLoader: Optional[Any] = None
    ) -> RepoViewPath:
        """If the given path is part of the working directory of a git repository
        return that repository and a path relative to it"""
        # importloader is unused until pinned revisions are supported
        if self.instance_repoview and self.instance_repoview.repo:
            repo = self.instance_repoview.repo
            filePath = repo.find_repo_path(path)
            if filePath is not None:
                return RepoViewPath(self.instance_repoview, filePath, repo.revision, False)

        candidate = RepoViewPath(None, None, None, None)
        bare: Optional[bool] = False
        project = self.project or self.homeProject
        while project:
            repoview, filePath, bare = project.find_path_in_repos(path, importLoader)
            if repoview:
                candidate = RepoViewPath(repoview, filePath, repoview.revision, bare)
                if not bare:
                    break
            project = project.parentProject
        return candidate

    # note: currently unused
    def link_repo(
        self, base_path: str, name: str, url: str, revision: Optional[str]
    ) -> Tuple[str, str]:
        # return link name, target path
        if base_path:
            base_path = get_base_dir(base_path)
        else:
            base_path = os.getcwd()

        repo_view, _, _ = self._find_repo(url, revision)
        if repo_view is None:
            return "", ""
        return repo_view.get_link(base_path, name)

    def map_value(self, val: Any, env_rules: Optional[dict]) -> Any:
        """
        Evaluate using project home as a base dir.
        """
        from .runtime import NodeInstance
        from .eval import map_value, context_for

        instance = NodeInstance()
        instance._baseDir = self.config.config.get_base_dir()
        if env_rules is not None:
            instance._environ = filter_env(env_rules, instance.environ)
        return map_value(val, context_for(instance, safe_mode=self.safe_mode))

    def get_paths(self) -> List[str]:
        """
        Return a list of directories for $PATH.
        Includes the directory the ``unfurl`` script is installed in and,
        if asdf is installed, appends a PATH list from the ``.toolversions``
        found in the current project and the home project.
        """
        install_path = os.path.dirname(traceback.extract_stack()[0].filename)
        paths: List[str] = [install_path]
        # check if asdf is installed
        asdfDataDir = os.getenv("ASDF_DATA_DIR")
        if not asdfDataDir:
            # check if an ensemble previously installed asdf via git
            repo = self.find_repo("https://github.com/asdf-vm/asdf.git/")
            if repo:
                asdfDataDir = repo.working_dir
            else:
                homeAsdf = os.path.expanduser("~/.asdf")
                if os.path.isdir(homeAsdf):
                    asdfDataDir = homeAsdf
        if asdfDataDir:  # asdf is installed
            os.environ["ASDF_DATA_DIR"] = asdfDataDir
            # current project has higher priority over home project
            project = self.project or self.homeProject
            count = 0
            while project:
                paths += Project.get_asdf_paths(
                    project.projectRoot, asdfDataDir, self.toolVersions
                )
                count += 1
                assert count < 4
                project = project.parentProject
            if os.getenv("HOME"):
                paths += Project.get_asdf_paths(
                    os.getenv("HOME"), asdfDataDir, self.toolVersions
                )
        return paths
