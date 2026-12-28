# Copyright (c) 2023 Adam Souzis
# SPDX-License-Identifier: MIT
from typing import (
    Dict,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
    Any,
    Union,
    TYPE_CHECKING,
    cast,
    Callable,
)
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
import copy
import hashlib
import os

from ..cloudmap import CloudMapDB, EntitySchema, CloudMap
from ..tosca_plugins.cloudmap_defs import CloudMapView, TOSCA_METADATA_EXTENSION
from ..logs import getLogger
from ..graphql import ImportDef, ResourceType, ResourceTypesByName, TypeName

from toscaparser.elements.entity_type import Namespace
import toscaparser.imports

from flask import current_app, has_app_context, request
import git
import requests
from .serve import (
    CacheEntry,
    CacheError,
    Cache,
    _get_local_project_dir,
    _get_project_repo,
    _outside_error,
    get_cache,
    get_project_url,
    DEFAULT_BRANCH,
    project_id_from_urlresult,
)

from ..repo import (
    RemoteRefs,
    RepoView,
    credentials_env,
    credentials_refused,
    normalize_git_url_hard,
    sanitize_url,
    split_git_url,
    split_url_credentials,
    get_remote_refs,
)
from ..yamlloader import (
    ImportResolver_Context,
    SimpleCacheResolver,
    get_tags_from_proxy,
    is_inside,
)
from ..packages import is_semver

if TYPE_CHECKING:
    from ..cloudmap.proxy import CloudMapProxy

logger = getLogger("unfurl.server")
CLOUDMAP_BRANCH = "main"
# Default location of the cloudmap document inside a project repository.
CLOUDMAP_PATH = "cloudmap.yaml"


def clone_args(
    project_id: str, branch: str, credentials: Optional[Tuple[str, str]]
) -> Optional[Dict[str, str]]:
    """The :class:`CacheEntry` args to read ``project_id`` with: ``credentials``
    if it can't be read without them, otherwise None."""
    # cloudmap writes are committed in the clone but not pushed, so everyone
    # who can read a project has to share its clone
    if (
        not credentials
        or _get_project_repo(project_id, branch, None)
        or not _refuses_anonymous_reads(project_id)
    ):
        return None
    return dict(username=credentials[0], password=credentials[1])


def _refuses_anonymous_reads(project_id: str) -> bool:
    """Whether the unfurl cloud server wants credentials for ``project_id``."""
    cache = get_cache()
    key = f"refuses-anonymous-reads:{project_id}"
    refused = cast(Optional[bool], cache.get(key)) if cache else None
    if refused is None:
        try:
            git.cmd.Git().ls_remote(get_project_url(project_id), "HEAD")
            refused = False
        except git.GitCommandError as err:
            refused = credentials_refused(err)
        if cache:
            timeout = current_app.config["CACHE_DEFAULT_REMOTE_TAGS_TIMEOUT"]
            cache.set(key, refused, timeout)
    return refused


def load_yaml_from_cache(
    project_id: str,
    branch: str,
    file_name: str,
    root_entry: Optional["CacheEntry"] = None,
    latest_commit: Optional[str] = None,
    credentials: Optional[Tuple[str, str]] = None,
) -> Tuple[CacheError, Any]:
    from toscaparser.utils.yamlparser import load_yaml

    def _work(
        cache_entry: CacheEntry, latest_commit: Optional[str]
    ) -> Tuple[CacheError, Any, bool]:
        working_dir = cache_entry.checked_repo.working_dir
        outside = _outside_error(cache_entry.file_path, working_dir, "path")
        if outside:
            return outside, None, False
        path = os.path.join(working_dir, cache_entry.file_path)
        doc = load_yaml(path)
        return None, doc, True

    cache_entry = CacheEntry(
        project_id,
        branch,
        file_name,
        "load_yaml",
        stale_pull_age=current_app.config["CACHE_DEFAULT_PULL_TIMEOUT"],
        do_clone=True,
        root_entry=root_entry,
        args=clone_args(project_id, branch, credentials),
    )
    # this will add this cache_dep to the root_cache_request's value
    # XXX create package from url, branch and latest_commit to decide if a cache_dep is need
    dep = cache_entry.make_cache_dep(cache_entry.stale_pull_age, None)
    cache = get_cache()
    if cache:
        return cache_entry.get_or_set(cache, _work, latest_commit, cache_dependency=dep)
    else:
        try:
            return _work(cache_entry, latest_commit)[:2]
        except Exception as exc:
            return exc, None


def load_cloudmap_local(
    project_id: str,
    branch: str = CLOUDMAP_BRANCH,
    file_name: str = CLOUDMAP_PATH,
    root_entry: Optional["CacheEntry"] = None,
    latest_commit: Optional[str] = None,
    validate: bool = False,
    create_db: bool = True,
    credentials: Optional[Tuple[str, str]] = None,
) -> Tuple[CacheError, Optional[Dict[str, Any]], Optional[CloudMapDB]]:
    """Load ``file_name`` from cache and (optionally) wrap it in a
    :class:`CloudMapDB`.

    Returns ``(err, doc, db)``. When the YAML couldn't be loaded, ``doc``
    and ``db`` are both ``None``. When ``create_db`` is ``False`` the
    document is loaded but ``db`` is left as ``None``; callers that only
    need the raw doc can pass ``create_db=False`` to skip the
    ``CloudMapDB`` construction.
    """
    err, doc = load_yaml_from_cache(
        project_id, branch, file_name, root_entry, latest_commit, credentials
    )
    if doc is None or not create_db:
        return err, doc, None
    return err, doc, CloudMapDB(file_name, doc, validate)


def get_cloudmap_proxy(
    project_id: str,
    file_name: Optional[str] = None,
    latest_commit: Optional[str] = None,
    branch: Optional[str] = None,
    submit: bool = False,
) -> Optional["CloudMapProxy"]:
    """A :class:`CloudMapProxy` for ``file_name``, on ``branch`` if given,
    posting with ``submit=true`` if ``submit``, if the app is configured with
    ``UNFURL_LOCAL_CLOUDMAP_URL`` (the local Rust proxy server has a
    cloudmap-sync DB attached), otherwise None -- except
    for the server's own cloudmap (``project_id`` ``""``) when its local
    environment configures an upstream server for it.

    The Rust process then owns the authoritative cloudmap. The proxy sends the
    inbound request's auth headers with every request it makes; one to an
    upstream server sends the credentials configured for it instead.
    """
    assert has_app_context(), "This function must be called within a Flask app context"
    from ..cloudmap.proxy import CloudMapProxy

    # CloudMapProxy preserves query params from base_url on every request.
    extra: List[Tuple[str, str]] = []
    if project_id:
        extra.append(("auth_project", project_id))
    if latest_commit:
        extra.append(("latest_commit", latest_commit))
    if file_name:
        extra.append(("cloudmap_path", file_name))
    if branch:
        extra.append(("branch", branch))
    syncing_url = cast(str, current_app.config.get("UNFURL_LOCAL_CLOUDMAP_URL"))
    if not syncing_url:
        if project_id:
            return None
        return get_upstream_cloudmap_proxy(extra)
    if extra:
        parsed = urlparse(syncing_url)
        existing = parse_qsl(parsed.query, keep_blank_values=True)
        new_query = urlencode(existing + extra)
        syncing_url = urlunparse(parsed._replace(query=new_query))
    session = requests.Session()
    for header in (
        "X-Git-Credentials",
        "Authorization",
        "WWW-Authenticate",
        "Private-Token",
    ):
        value = request.headers.get(header)
        if value:
            session.headers[header] = value
    logger.verbose(
        "routing CloudMapView through CloudMapProxy at %s (forwarded headers: %s)",
        syncing_url,
        sorted(session.headers.keys()),
    )
    return CloudMapProxy(syncing_url, session=session, logger=logger, submit=submit)


def get_upstream_cloudmap_proxy(
    params: Sequence[Tuple[str, str]] = (),
) -> Optional["CloudMapProxy"]:
    """A :class:`CloudMapProxy` for the upstream server the app's local
    environment configures for the server's own cloudmap, sending ``params``
    with every request, or None if it configures none."""
    local_env = current_app.config.get("UNFURL_LOCAL_ENV")
    if local_env is None:
        return None
    return CloudMap.server_proxy(local_env, "cloudmap", params, logger)


def load_cloudmap_db(
    project_id: str,
    branch: str = CLOUDMAP_BRANCH,
    file_name: Optional[str] = None,
    root_entry: Optional["CacheEntry"] = None,
    latest_commit: Optional[str] = None,
    validate: bool = False,
    copy_doc: bool = False,
    credentials: Optional[Tuple[str, str]] = None,
) -> Tuple[CacheError, Optional[CloudMapDB]]:
    """Load ``file_name`` from cache and wrap it in a :class:`CloudMapDB`.

    Set ``copy_doc`` if the db will be modified: the cached document is
    otherwise shared, down to the records' nested values.

    Returns ``(err, db)``. When the YAML couldn't be loaded, ``db`` is ``None``.
    """
    cloudmap_path = file_name or CLOUDMAP_PATH
    err, doc = load_yaml_from_cache(
        project_id, branch, cloudmap_path, root_entry, latest_commit, credentials
    )
    if doc is None:
        return err, None
    if copy_doc:
        doc = copy.deepcopy(doc)
    return err, CloudMapDB(cloudmap_path, doc, validate)


def branch_ref(branch: Optional[str]) -> Optional[str]:
    """The branch a request naming ``branch`` reads or writes: none, the
    default one, for a blank one or ``HEAD``."""
    branch = (branch or "").strip()
    return branch if branch and branch != "HEAD" else None


def get_cloudmap_view(
    project_id: str,
    branch: Optional[str] = None,
    file_name: Optional[str] = None,
    root_entry: Optional["CacheEntry"] = None,
    latest_commit: Optional[str] = None,
    validate: bool = False,
    submit: bool = False,
    copy_doc: bool = False,
    credentials: Optional[Tuple[str, str]] = None,
) -> Tuple[CacheError, Optional[Union["CloudMapProxy", CloudMapDB]]]:
    """The cloudmap at ``file_name``, on ``branch``: through
    :func:`get_cloudmap_proxy` if there is one, which names the branch only
    if given, otherwise from :func:`load_cloudmap_db`, on the branch
    ``_cloudmap_branch`` picks, at ``file_name`` or else the current
    cloudmap's file, if ``project_id`` is its checkout."""
    from .cloudmap import _cloudmap_branch, _current_cloudmap_local_path

    proxy = get_cloudmap_proxy(project_id, file_name, latest_commit, branch, submit)
    if proxy is not None:
        return None, proxy
    return load_cloudmap_db(
        project_id,
        _cloudmap_branch(project_id, branch),
        file_name or _current_cloudmap_local_path(project_id),
        root_entry,
        latest_commit,
        validate,
        copy_doc,
        credentials,
    )


def get_cloudmap_types(
    project_id: str, root_cache_entry: CacheEntry, validate: bool = False
) -> Tuple[CacheError, Dict[str, ResourceType]]:
    from ..cloudmap.proxy import CloudMapProxy

    err, db = get_cloudmap_view(
        project_id, root_entry=root_cache_entry, validate=validate
    )
    if db is None:
        return err, {}
    if isinstance(db, CloudMapProxy):
        # only each blueprint's repository record is read, for its clone url
        db.follow_depth = 0
    return err, _get_cloudmap_types(db)


def _get_cloudmap_types(
    db: CloudMapView,
) -> Dict[str, ResourceType]:
    types: Dict[str, ResourceType] = {}
    for artifact in db.find_artifacts(EntitySchema.CloudBlueprint):
        repo = db.get_repository(artifact.url)
        if repo:
            git_url = repo.git_url()
        else:
            git_url = artifact.url.replace("git://", "https://", 1)
        # Iterate through each type that this artifact instantiates
        for type_refs in artifact.instantiates.values():
            if not type_refs:
                continue
            for type_name in type_refs.types:
                cloud_type = db.get_type(type_name)
                if cloud_type:
                    name = cloud_type.name
                    local_types = ResourceTypesByName(git_url, Namespace({}, ""))
                    if "@" not in name:
                        name = local_types.expand_typename(name)
                    # a ResourceType's extends starts with the type itself,
                    # which a cloudmap record's leaves out (an older one has it)
                    extends = [TypeName(name)] + [
                        expanded
                        for expanded in (
                            local_types.expand_typename(extend)
                            for extend in cloud_type.extends
                        )
                        if expanded != name
                    ]
                    file = split_git_url(artifact.url)[1]
                    resource_type = ResourceType(
                        __typename="ResourceType",
                        name=name,
                        requirements=[],
                        extends=extends,
                        title=cloud_type.metadata.title
                        or name.split(".")[-1],  # short, readable name
                        _sourceinfo=ImportDef(file=file, url=git_url, incomplete=True),
                        inputsSchema={},
                    )
                    if artifact.metadata.description:
                        resource_type["description"] = artifact.metadata.description
                    # a cloudmap analyzed before the analyzer recorded them doesn't say
                    implementations = (
                        cloud_type.extensions.get(TOSCA_METADATA_EXTENSION) or {}
                    ).get("implementations")
                    resource_type["implementations"] = (
                        list(implementations)
                        if implementations is not None
                        else ["connect", "create"]
                    )
                    # marks a placeholder: picking it fetches the real type from its repository
                    resource_type["directives"] = ["substitute"]
                    thumbnail = (
                        cloud_type.metadata.thumbnail_url
                        or artifact.metadata.thumbnail_url
                    )
                    if thumbnail:
                        resource_type["icon"] = thumbnail
                    dependencies = artifact.dependencies
                    if dependencies:
                        components = []
                        for typeref in dependencies.values():
                            if typeref:
                                components.extend(typeref.names())
                        resource_type.setdefault("metadata", {})["components"] = (
                            components
                        )
                    types[name] = resource_type
    return types


def get_working_dir(project_id, branch, file_name, root_entry=None, latest_commit=None):
    def _work(
        cache_entry: CacheEntry, latest_commit: Optional[str]
    ) -> Tuple[CacheError, Any, bool]:
        path = os.path.join(cache_entry.checked_repo.working_dir, cache_entry.file_path)
        return None, path, True

    def _validate(
        working_dir, entry: CacheEntry, cache: Cache, latest_commit: Optional[str]
    ) -> bool:
        return os.path.isdir(working_dir)

    cache = get_cache()
    assert cache
    cache_entry = CacheEntry(
        project_id,
        branch,
        file_name,
        "working_dir",
        stale_pull_age=current_app.config["CACHE_DEFAULT_PULL_TIMEOUT"],
        do_clone=True,
        root_entry=root_entry,
    )
    return cache_entry.get_or_set(cache, _work, latest_commit, _validate)


def _under(url: str, base: str) -> bool:
    """Whether ``url`` is ``base`` or a path below it."""
    base = base.rstrip("/")
    return url == base or url.startswith(base + "/")


def _credentials_digest(credentials: List[Tuple[str, str]]) -> str:
    digest = hashlib.sha256(b"unfurl-git-credentials")
    for username, password in credentials:
        digest.update(f"\0{username}\0{password}".encode())
    return digest.hexdigest()


def get_remote_refs_cached(
    url, pattern, args, need_default_branch: bool = False
) -> RemoteRefs:
    """The repository's tags and default branch, from one ``ls-remote``.

    Cached as a plain ``(tags, default_branch)`` tuple rather than as a
    :class:`RemoteRefs`, so the entry doesn't name that class -- see
    :meth:`CacheEntry.get_cache` for why that matters. The key is
    ``refs:`` rather than the ``tags:`` the previous format used: entries
    written by that format were a bare tag list, and giving the new shape its
    own key lets them expire on their own instead of needing to be told apart.

    ``default_branch`` is ``""`` when it wasn't determined -- the tags came
    from the package proxy (which reports no symbolic HEAD), or the remote
    advertised none. Pass ``need_default_branch`` when the caller wants that
    answer and not just the tags: the proxy is then skipped (it can't give one)
    and a cached entry that has no default branch is re-queried, so the answer
    costs an ``ls-remote`` rather than being unknowable. The proxy answers for
    any public repository, so without this the default branch is almost never
    determined.
    """
    key = normalize_git_url_hard(url)
    env: Dict[str, str] = {}
    credentials: List[Tuple[str, str]] = []
    _, url_username, url_password = split_url_credentials(url)
    if url_username and urlparse(url).scheme in ("http", "https"):
        credentials.append((url_username, url_password or ""))
    base_url = current_app.config["UNFURL_CLOUD_SERVER"] and normalize_git_url_hard(
        current_app.config["UNFURL_CLOUD_SERVER"]
    )
    if args and base_url and _under(key, base_url):
        # repository on this server, apply credentials if present
        username, password = (
            args.get("username"),
            args.get("private_token", args.get("password")),
        )
        if username and password:
            credentials.append((username, password))
            env = credentials_env(url, username, password, os.environ)
    cache_key = f"refs:{key}:{pattern}"
    if credentials:
        # tags read with someone's credentials stay theirs
        cache_key += ":" + _credentials_digest(credentials)
    cache = get_cache()
    if cache is not None:
        cached = cast(Optional[Tuple[List[str], str]], cache.get(cache_key))
        if cached is not None:
            cached_refs = RemoteRefs(*cached)
            if cached_refs.default_branch or not need_default_branch:
                return cached_refs
            # a proxy-served entry can't answer this, so fall through to git
            # and replace it with what ls-remote reports
    refs = None
    if not credentials and not need_default_branch:
        # the proxy serves a tag list only, so the default branch stays unknown
        proxy_tags = get_tags_from_proxy(url, pattern)
        if proxy_tags is not None:
            refs = RemoteRefs(proxy_tags, "")
    if refs is None:
        refs = get_remote_refs(url, pattern, env)
    timeout = current_app.config["CACHE_DEFAULT_REMOTE_TAGS_TIMEOUT"]
    if cache:
        cache.set(cache_key, tuple(refs), timeout)
    return refs


class ServerCacheResolver(SimpleCacheResolver):
    _safe_mode: bool = True
    root_cache_request: Optional[CacheEntry] = None
    args: Optional[dict] = None

    def __getstate__(self):
        state = super().__getstate__()
        # the request's: a restored manifest gets the restoring request's
        state.pop("args", None)
        state.pop("root_cache_request", None)
        return state

    @classmethod
    def make_factory(
        cls,
        root_cache_request: Optional[CacheEntry],
        credentials: Optional[dict] = None,
    ):
        gui_mode = bool(current_app.config.get("UNFURL_GUI_MODE"))

        def ctor(*args, **kw):
            resolver = cls(*args, **kw)
            resolver.root_cache_request = root_cache_request
            resolver._safe_mode = not gui_mode
            if credentials:
                resolver.args = credentials
            else:
                assert root_cache_request
                resolver.args = root_cache_request.args
            return resolver

        return ctor

    def _is_local_repository_allowed(self, path: str) -> bool:
        # if the UNFURL_CLOUD_SERVER is a local path, allow repositories inside it
        # only happens in local development or testing scenarios
        base = current_app.config.get("UNFURL_CLOUD_SERVER")
        if (
            base
            and base.startswith("/")
            and is_inside(path, os.path.dirname(base.rstrip("/")))
        ):
            return True
        return super()._is_local_repository_allowed(path)

    def get_remote_tags(self, url, pattern="*") -> Optional[List[str]]:
        if self.local_env and self.local_env.overrides.get(
            "UNFURL_SKIP_UPSTREAM_CHECK"
        ):
            local_projects = current_app.config.get("UNFURL_LOCAL_PROJECTS")
            if local_projects:
                try:
                    project_id = project_id_from_urlresult(urlparse(url))
                except Exception:
                    project_id = None
                if project_id and local_projects.get(project_id):
                    return None
            if self.local_env.find_repo(url):
                return None
        # only the tags matter here, so let the package proxy answer if it can
        return get_remote_refs_cached(url, pattern, self.args).tags

    @property
    def use_local_cache(self) -> bool:
        return current_app.config["CACHE_TYPE"] != "simple"

    def find_repository_path(
        self,
        name: str,
        tpl: Optional[Dict[str, Any]] = None,
        base_path: Optional[str] = None,
    ) -> Optional[str]:
        """Return the tosca_repository path for the given repository name, or None if not found."""
        repo_view = self._match_repoview(name, tpl)
        if not repo_view:
            return self._check_existing_tosca_repository_path(name, base_path, tpl)
        base_url = current_app.config["UNFURL_CLOUD_SERVER"]
        private = not base_url or (
            repo_view and not _under(repo_view.url, base_url) or repo_view.repo
        )
        if private:
            logger.trace(
                f"find_repository_path on server falling back to private for {repo_view.safe_url} ({repo_view.repo})"
            )
            return self._get_link_to_repo(repo_view, base_path)
        else:
            project_id = project_id_from_urlresult(urlparse(repo_view.url))
            branch = self._branch_from_repo(repo_view)
            err, working_dir = get_working_dir(
                project_id, branch, "", root_entry=None, latest_commit=None
            )
            if err:
                return None
            # XXX should we create a tosca_repository link to this path?
            return working_dir

    def resolves_files_in(self, repository_name: str) -> bool:
        # not one that _really_resolve_to_local_path() answers with a url
        repo_view = self.manifest.repositories.get(repository_name)
        return not repo_view or not toscaparser.imports.is_url(
            toscaparser.imports.normalize_path(repo_view.url)
        )

    def _really_resolve_to_local_path(
        self,
        repo_view: RepoView,
        base: str,
        file_name: str,
    ) -> str:
        # this is called by ImportResolver.resolve_to_local_path()
        # we only want to expose a real local path during deploy time, not when generating cacheable representations
        # so in the context of the server just return a git url
        # (the only time the server will call this is when resolving expressions to a local file path (e.g. abspath, get_dir))
        path = repo_view.as_git_url(sanitize=True)
        if file_name:
            return os.path.join(path, file_name)
        else:
            return path

    def load_yaml(
        self,
        url: str,
        fragment: Optional[str],
        ctx: ImportResolver_Context,
    ) -> Tuple[Any, bool]:
        isFile, repo_view, base, file_name = ctx
        base_url = current_app.config["UNFURL_CLOUD_SERVER"]
        # if not base_url, than we're running locally, fall back to the base implementation
        if isFile or not base_url:
            # url is a file path relative to the current project, just use the ensemble's in-memory cache
            return super().load_yaml(url, fragment, ctx)
        assert repo_view  # urls must have a repo_view

        # private if the repo isn't on the server or the project has a local copy of the repository
        # XXX handle remote repositories
        if current_app.config.get("UNFURL_GUI_MODE"):
            private = True
        else:
            private = not _under(repo_view.url, base_url)
            project_id = project_id_from_urlresult(urlparse(repo_view.url))
            if private:
                logger.trace(
                    f"load yaml {file_name} for {sanitize_url(url)} isn't on {base_url}, skipping cache."
                )
            elif repo_view.repo or _get_local_project_dir(project_id):
                private = True
                logger.trace(
                    f"load yaml {file_name} for {sanitize_url(url)}: local repository found."
                )
        if private:
            return super().load_yaml(url, fragment, ctx)

        # if the repo is private, use the base implementation
        # otherwise use the server cache to resolve the url to a local repo clone and load the file from it
        # and track its cache entry as a dependency on the root cache entry

        def _work(
            cache_entry: CacheEntry, latest_commit: Optional[str]
        ) -> Tuple[CacheError, Any, bool]:
            path = os.path.join(cache_entry.checked_repo.working_dir, file_name)
            doc, cacheable = self._really_load_yaml(
                path, True, fragment, repo_view, cache_entry.checked_repo.working_dir
            )
            # we only care about deps when the revision is mutable (not a version tag)
            # # version specified or explicit -> not a dependency
            # # no revision specified -> use key for latest remote tags cache of repo
            # # branch or tag that isn't a semver -> dep, save commit hash as latest_commit
            assert repo_view
            # return the value and whether it is cacheable
            return None, doc, cacheable and not private

        err = None
        if not private:
            # assert repo_view.package # local repositories
            # if the revision doesn't look like a version_tag treat as branch
            branch = self._branch_from_repo(repo_view)
            cache_entry = CacheEntry(
                project_id,
                branch,
                os.path.join(repo_view.path, file_name),
                "load_yaml" + (fragment or ""),
                stale_pull_age=current_app.config["CACHE_DEFAULT_PULL_TIMEOUT"],
                do_clone=True,
                root_entry=self.root_cache_request,
            )
            is_cache_dep = not repo_view.package or repo_view.package.is_mutable_ref()
            if self.use_local_cache:
                doc = self.get_cache(cache_entry.cache_key())  # check local cache
                if doc is not None:
                    return doc, True
            # XXX lock_to_commit not implemented, currently used to indicate the lock have a tag
            # latest_commit = (
            #     repo_view.package.lock_to_commit if repo_view.package else None
            # )
            latest_commit = None
            dep = None
            if is_cache_dep:
                # this will add this cache_dep to the root_cache_request's value
                dep = cache_entry.make_cache_dep(
                    cache_entry.stale_pull_age,
                    repo_view.package if repo_view.package else None,
                )
            cache = get_cache()
            assert cache
            err, doc = cache_entry.get_or_set(
                cache, _work, latest_commit, cache_dependency=dep
            )
            if err:
                if not _get_project_repo(project_id, branch, None):
                    # couldn't clone the repo
                    private = True
                    # XXX not working (not set yet?):
                    # if credentials were added, to a private so we can check if clone locally with the credentials works
                    # private = repo_view.has_credentials()
            else:
                # cache_entry.directives isn't set on cache hit so the value must have been cacheable if None
                cacheable = not cache_entry.directives or cache_entry.directives.store
                if cacheable and self.use_local_cache:
                    self.set_cache(cache_entry.cache_key(), doc)

        if private:
            logger.trace(
                f"load yaml {file_name} for {sanitize_url(url)}: server falling back to private with {repo_view.repo} {err}"
            )
            doc, cacheable = super().load_yaml(url, fragment, ctx)
            # XXX support private cache deps (need to save last_commit, provide repo_view.working_dir)
        elif isinstance(err, Exception):
            raise err

        return doc, cacheable

    def _branch_from_repo(self, repo_view):
        if repo_view.package and not repo_view.package.has_semver(True):
            branch = repo_view.package.revision_tag or DEFAULT_BRANCH
        elif repo_view.revision:
            branch = repo_view.revision
        else:
            url, gitpath, revision = split_git_url(repo_view.url)
            if revision and not is_semver(revision, True):
                branch = revision
            else:
                branch = DEFAULT_BRANCH
        return branch
