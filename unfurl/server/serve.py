# Copyright (c) 2023 Adam Souzis
# SPDX-License-Identifier: MIT
"""
API server for the unfurl front-end app that provides JSON representations of ensembles and TOSCA service templates
and a patch api for updating them.

The server manage local clones of remote git repositories and uses a in-memory or redis cache for efficient access.
"""

# Security assumptions:
# The server can read and write to private git repositories using credentials passed in HTTP requests from different users.
# So it is important that a http request can't be manipulated into accessing a cloned local git repository the initiator doesn't have access to.
# To wit, the following rules apply:
# * Export requests evaluate expressions in safe mode and limit file system access to the current project or a referenced repository (enforced by ``ImportResolver._has_path_escaped()``)
# * Patch requests evaluate expressions in safe mode and commits are pushed upstream only using transient credentials supplied with the request.
# * Request results maybe be cached whether private or public and retrieved without authorization because the cache key is always derived from the ``auth_project`` url parameter
# and assumption is that an upstream api proxy has already authorized the requestor access to that project.
# * But processing a request (loading the project) it may access content in other repositories and it is not assumed that the requestor has access to those repositories.
# (Just because a user can read a file with a reference to a repository doesn't imply they have access to the referenced repository.)
# When accessing referenced repositories or packages only files in public repositories are cached and the repositories are cloned into the shared "public" directory.
# But if access fails when attempting to clone the repository, the repository is accessed the using the standard project loader, which makes clone local to the project using the project repository's credentials (if on the same host) (see ``apply_url_credentials``), and the loaded files are not cached.

import dataclasses
from dataclasses import dataclass, field
import gc
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import contextlib
import shutil
import subprocess
import time
import traceback
import secrets
import signal
import threading
import uuid
from contextlib import contextmanager
from typing import (
    ContextManager,
    Dict,
    Generator,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    NoReturn,
    Optional,
    Set,
    Tuple,
    Any,
    Union,
    TYPE_CHECKING,
    cast,
    Callable,
)
from typing_extensions import Literal
from urllib.parse import quote, urljoin, urlparse, urlsplit, urlunsplit
from base64 import b64decode

from apiflask import APIFlask, HTTPError
from apiflask.helpers import get_reason_phrase
from flask import (
    Request,
    Response,
    abort,
    current_app,
    g,
    has_request_context,
    jsonify,
    make_response,
    request,
)
import flask.json
from flask.typing import ResponseReturnValue
from flask_caching import Cache
from flask_cors import CORS

import git
from git.objects import Commit

from ..graphql import (
    GraphqlObject,
    GraphqlObjectsByName,
    ImportDef,
    get_local_type,
    project_id_from_urlresult,
)
from .schemas import (
    ClearProjectQuery,
    ClearProjectResponse,
    KeptClone,
    EmptyCacheQuery,
    ErrorResponse,
    ExportQuery,
    ExportResponse,
    PopulateCacheQuery,
    TypesQuery,
    EXPORT_RESPONSES,
    describe_populate_cache_body,
    declare_conflict_body,
    hoist_cloudmap_definitions,
)
from . import ensemble_branches
from ..packages import (
    Package,
    PackageSpec,
    ProxiedRepo,
    get_package_from_url,
    is_semver,
    package_specs_from_rules,
)

from ..projectpaths import rmtree, Folders
from ..delete_ensemble import DELETED_TAG_PREFIX
from ..localenv import LocalEnv, Project, is_ensemble_branch
from ..yamlloader import FileStamps, files_changed, stamp_files
from ..repo import (
    GitRepo,
    Repo,
    RepoView,
    credentials_refused,
    git_protocol,
    isolate_git,
    normalize_git_url,
    request_credentials,
    request_credentials_for,
)
from ..util import (
    UnfurlError,
    get_package_digest,
    is_relative_to,
    lock_file,
    unique_name,
    assert_not_none,
)
from ..logs import (
    Levels,
    SensitiveFilter,
    get_console_log_level,
    getLogger,
    add_log_file,
)
from ..yamlmanifest import YamlManifest
from .. import __version__, semver_prerelease, DefaultNames, DEFAULT_CLOUD_SERVER
from .. import to_json
from .. import init
from toscaparser.common.exception import FatalToscaImportError
from toscaparser.elements.entity_type import Namespace
import tosca
import tosca.loader

if TYPE_CHECKING:
    from redis import Redis

__logfile = os.getenv("UNFURL_LOGFILE")
if __logfile:
    add_log_file(__logfile)
logger = getLogger("unfurl.server")


app = APIFlask(__name__, title="Unfurl Server API", version=__version__())
app.config["OPENAPI_VERSION"] = "3.1.0"


# One processor, not one per concern: APIFlask keeps a single
# `spec_callback`, so a second `@app.spec_processor` silently replaces the
# first rather than chaining.
@app.spec_processor
def _process_spec(spec):
    """Lift CloudMap schema definitions into components.schemas so that the
    canonical cloudmap-schema.json definitions appear as named OpenAPI
    components and ``$ref`` arrows resolve, add ``POST /cloudmap``'s 409 body,
    and document /populate_cache's optional JSON body, which cannot be
    declared as an input without rejecting callers that send no Content-Type.
    """
    return describe_populate_cache_body(
        declare_conflict_body(hoist_cloudmap_definitions(spec))
    )


def configure_app(app: APIFlask = app) -> Cache:
    """
    Configure the Flask app and cache based on environment variables.
     - CACHE_TYPE: the type of cache to use (e.g. "simple", "redis")
     - CACHE_KEY_PREFIX: a prefix to add to all cache keys (default: "ufsv::")
     - CACHE_DEFAULT_TIMEOUT: default cache timeout in seconds (default: 0, which means never expire)
     - CACHE_REDIS_URL or CACHE_REDIS_HOST, CACHE_REDIS_PORT, etc. for RedisCache configuration
     - UNFURL_CLONE_ROOT: root directory for cloning git repositories (default: current directory)
     - UNFURL_CLOUD_SERVER: URL of the unfurl cloud server (default: https://unfurl.cloud)
     - UNFURL_SERVE_SECRET: optional secret for authenticating requests
     - UNFURL_SERVE_CORS: optional whitespace-separated list of allowed CORS origins, or "*" (default: origin of UNFURL_CLOUD_SERVER)
     - CACHE_DEFAULT_PULL_TIMEOUT: default timeout in seconds for pulling git repositories when validating cache entries, -1: never pull, 0: always pull (default: 120)
     - CACHE_DEFAULT_REMOTE_TAGS_TIMEOUT: default timeout in seconds for fetching remote tags when validating package dependencies in cache entries (default: 300)
     - CACHE_CONTROL_SERVE_STALE: if set to a positive integer, allows serving stale cache entries while asynchronously refreshing them in the background if they are older than this many seconds (default: 0, which means don't serve stale entries)
    """
    # note: export FLASK_ENV=development to see error stacks
    # see https://flask-caching.readthedocs.io/en/latest/#built-in-cache-backends for more options
    if "CACHE_TYPE" in os.environ:
        cache_type = os.environ["CACHE_TYPE"]
    elif "CACHE_REDIS_URL" in os.environ or os.environ.get("CACHE_REDIS_HOST"):
        cache_type = "RedisCache"
    else:
        cache_type = "simple"
    flask_config: Dict[str, Any] = {
        "CACHE_TYPE": cache_type,
        "CACHE_KEY_PREFIX": os.environ.get("CACHE_KEY_PREFIX", "ufsv::"),
    }
    # default: never cache entries never expire
    flask_config["CACHE_DEFAULT_TIMEOUT"] = int(
        os.environ.get("CACHE_DEFAULT_TIMEOUT") or 0
    )
    if flask_config["CACHE_TYPE"] == "RedisCache":
        if "CACHE_REDIS_PASSWORD" in os.environ:
            flask_config["CACHE_REDIS_PASSWORD"] = os.environ["CACHE_REDIS_PASSWORD"]
        if "CACHE_REDIS_URL" in os.environ:
            flask_config["CACHE_REDIS_URL"] = os.environ["CACHE_REDIS_URL"]
        elif "CACHE_REDIS_HOST" in os.environ:
            flask_config["CACHE_REDIS_HOST"] = os.environ["CACHE_REDIS_HOST"]
            flask_config["CACHE_REDIS_PORT"] = int(
                os.environ.get("CACHE_REDIS_PORT") or 6379
            )
            flask_config["CACHE_REDIS_DB"] = int(os.environ.get("CACHE_REDIS_DB") or 0)
        else:
            raise UnfurlError(
                "CACHE_REDIS_URL or CACHE_REDIS_HOST environment variable must be set for RedisCache"
            )
    app.config.from_mapping(flask_config)
    cache = Cache(app)
    logger.verbose("created cache %s", flask_config["CACHE_TYPE"])
    app.config["UNFURL_OPTIONS"] = {}
    app.config["UNFURL_CLONE_ROOT"] = os.getenv("UNFURL_CLONE_ROOT") or "."
    app.config["UNFURL_CLOUD_SERVER"] = (
        os.getenv("UNFURL_CLOUD_SERVER") or DEFAULT_CLOUD_SERVER
    )
    app.config["UNFURL_SECRET"] = os.getenv("UNFURL_SERVE_SECRET")
    app.config["UNFURL_LOCAL_CLOUDMAP_URL"] = os.getenv("UNFURL_LOCAL_CLOUDMAP_URL")
    # the LocalEnv of the project the server was started on, if any
    app.config["UNFURL_LOCAL_ENV"] = None
    # the cloudmap that LocalEnv configures, resolved on first use (cloudmap.py)
    app.config["UNFURL_CURRENT_CLOUDMAP"] = None
    app.config["CACHE_DEFAULT_PULL_TIMEOUT"] = int(
        os.environ.get("CACHE_DEFAULT_PULL_TIMEOUT") or 120
    )
    app.config["CACHE_DEFAULT_REMOTE_TAGS_TIMEOUT"] = int(
        os.environ.get("CACHE_DEFAULT_REMOTE_TAGS_TIMEOUT") or 300
    )
    app.config["CACHE_CONTROL_SERVE_STALE"] = int(
        os.environ.get("CACHE_CONTROL_SERVE_STALE") or 0  # 2592000 (1 month)
    )
    global _cache_inflight_timeout
    _cache_inflight_timeout = int(os.getenv("UNFURL_SERVE_CACHE_TIMEOUT") or 120)
    cors = os.getenv("UNFURL_SERVE_CORS")
    if not cors:
        ucs_parts = urlparse(app.config["UNFURL_CLOUD_SERVER"])
        cors = f"{ucs_parts.scheme}://{ucs_parts.netloc}"
    # Store the resolved value, not the raw environment variable: the rust
    # server is handed this so both answer preflights for the same origins.
    app.config["UNFURL_SERVE_CORS"] = cors
    if cors:
        CORS(app, origins=cors.split())
    os.environ["GIT_TERMINAL_PROMPT"] = "0"

    git_user_name = os.environ.get("UNFURL_SET_GIT_USER")
    if git_user_name:
        _set_git_user(git_user_name)

    if os.environ.get("CACHE_CLEAR_ON_START"):
        prefix = os.environ.get("CACHE_CLEAR_ON_START")
        # if set, use the given prefix, otherwise the current prefix
        if prefix in ["1", "true"]:
            prefix = app.config["CACHE_KEY_PREFIX"]
        clear_all(cache, prefix)

    return cache


UNFURL_SERVER_DEBUG_PATCH = os.environ.get("UNFURL_TEST_SERVER_DEBUG_PATCH")
DEFAULT_BRANCH = "main"


def _find_redis_keys(redis: "Redis", prefix: str) -> List[bytes]:
    """The keys that start with ``prefix``. Reads every key in the database, in batches."""
    # not KEYS, which blocks every other client until it has read them all
    return list(set(redis.scan_iter(match=prefix + "*", count=1000)))


def clear_cache(cache: Cache, starts_with: str) -> Optional[List[Any]]:
    backend = cache.cache
    backend.ignore_errors = True
    redis = getattr(backend, "_read_client", None)
    if redis:
        prefix = backend.key_prefix  # type: ignore
        keys = [
            k.decode()[len(prefix) :]
            for k in _find_redis_keys(redis, prefix + starts_with)
        ]
    else:
        simple = getattr(backend, "_cache", None)
        if simple is not None:
            keys = [key for key in simple if key.startswith(starts_with)]
        else:
            logger.error(
                f"clearing cache prefix '{starts_with}': couldn't find cache {type(backend)}"
            )
            return None
    logger.info(f"clearing cache {starts_with}, found keys: {repr(keys)}, {len(keys)}")
    return cache.delete_many(*keys)  # type: ignore


def clear_all(cache, prefix) -> None:
    backend = cache.cache
    redis: Optional["Redis"] = getattr(backend, "_write_client", None)
    if redis:
        keys = _find_redis_keys(redis, prefix)
        logger.info(f"clearing cache with prefix {prefix}, found {len(keys)} keys")
        if keys:
            redis.delete(*keys)
    else:
        clear_cache(cache, "")


def queue_key_ttl() -> int:
    """Seconds the write-queue keys live for."""
    # The rust proxy's `queue_key_ttl_secs` must match: the two take turns
    # writing the same keys and a mismatch outlives the other's write.
    return int(os.environ.get("UNFURL_QUEUE_KEY_TTL_SECS") or 86400)


def set_branch_head(project_id: str, branch: str, commit: str) -> None:
    """Record `commit` as the head of `branch` for clients watching it."""
    cache = get_cache()
    backend = cache and getattr(cache, "cache", None)
    redis_client = backend and getattr(backend, "_write_client", None)
    if redis_client is None:
        # Only the rust proxy reads this key and it needs redis to run, so
        # with any other backend there is no reader to write for.
        return
    prefix = app.config.get("CACHE_KEY_PREFIX", "")
    # Must match `Config::head_key` in the rust proxy.
    key = f"{prefix}head:{project_id}:{branch}"
    ttl = queue_key_ttl()
    try:
        if ttl > 0:
            redis_client.set(key, commit, ex=ttl)
        else:
            redis_client.set(key, commit)
        logger.debug("set branch head %s = %s (ttl=%s)", key, commit, ttl)
    except Exception as exc:
        logger.error("failed to set branch head %s: %s", key, exc)


def delete_branch_head(project_id: str, branch: str) -> None:
    """Forget the commit `set_branch_head` recorded for a branch that was deleted."""
    cache = get_cache()
    backend = cache and getattr(cache, "cache", None)
    redis_client = backend and getattr(backend, "_write_client", None)
    if redis_client is None:
        return
    prefix = app.config.get("CACHE_KEY_PREFIX", "")
    try:
        redis_client.delete(f"{prefix}head:{project_id}:{branch}")
    except Exception as exc:
        logger.error("failed to delete branch head of %s: %s", branch, exc)


def get_branch_head(project_id: str, branch: str) -> str:
    """The commit `set_branch_head` recorded for ``branch``, if any."""
    cache = get_cache()
    backend = cache and getattr(cache, "cache", None)
    redis_client = backend and getattr(backend, "_write_client", None)
    if redis_client is None:
        return ""
    prefix = app.config.get("CACHE_KEY_PREFIX", "")
    try:
        head = redis_client.get(f"{prefix}head:{project_id}:{branch}")
    except Exception as exc:
        logger.error("failed to get branch head of %s %s: %s", project_id, branch, exc)
        return ""
    return head.decode() if isinstance(head, bytes) else head or ""


def _set_local_projects(
    repo_views: Iterable[RepoView], local_projects: Dict[str, str], clone_root, gui
):
    server_url = app.config["UNFURL_CLOUD_SERVER"]
    server_host = urlparse(server_url).hostname
    for repo_view in repo_views:
        if not repo_view.repo:
            continue
        remote_url = repo_view.repo.find_remote_url(host=server_host)
        if remote_url:
            parts = urlparse(normalize_git_url(remote_url))
            project_id = project_id_from_urlresult(parts)
            if project_id in local_projects:
                # unless the existing one is inside the clone_root
                if not is_relative_to(local_projects[project_id], clone_root):
                    continue  #  don't replace an existing local project
            logger.debug(
                "found local project at %s for %s",
                repo_view.repo.working_dir,
                project_id,
            )
            local_projects[project_id] = repo_view.repo.working_dir
        elif gui:
            # only include non unfurl cloud repos when in gui mode
            local_projects[to_json.get_local_project_path(repo_view.repo)] = (
                repo_view.repo.working_dir
            )


def set_local_projects(local_env: LocalEnv, clone_root: str, gui: bool):
    clone_root = os.path.abspath(clone_root)
    local_projects: Dict[str, str] = {}
    project = local_env.project or local_env.homeProject
    while project:
        _set_local_projects(
            project.workingDirs.values(), local_projects, clone_root, gui
        )
        project = project.parentProject
    app.config["UNFURL_LOCAL_PROJECTS"] = local_projects


def set_current_ensemble_git_url(gui: bool = False) -> Optional[LocalEnv]:
    project_or_ensemble_path = os.getenv("UNFURL_SERVE_PATH")
    if not project_or_ensemble_path:
        return None
    try:
        # the ENVIRONMENT=* in overrides is a hackish way to load all env vars for all environments
        if gui:
            overrides = dict(
                ENVIRONMENT="*",
                UNFURL_SKIP_UPSTREAM_CHECK=True,
                UNFURL_SKIP_VAULT_DECRYPT=True,
                apply_url_credentials=True,
            )
        else:
            overrides = {}
        local_env = LocalEnv(
            project_or_ensemble_path,
            overrides=overrides,
            can_be_empty=True,
            readonly=not gui,
        )
        if not local_env.manifestPath and local_env.project:
            # found project without an ensemble, try to validate the ensemble-template.yaml
            template = os.path.join(
                local_env.project.projectRoot, DefaultNames.EnsembleTemplate
            )
            if os.path.isfile(template):
                overrides["format"] = "blueprint"
                local_env = LocalEnv(template, overrides=overrides, readonly=not gui)
                logger.info('Using ensemble template found at "%s"', template)
            else:
                logger.info(
                    'Can not find an ensemble or ensemble template in project at "%s"',
                    template,
                )
    except Exception:
        logger.info(
            'No project found at "%s", no local project set', project_or_ensemble_path
        )
        return None
    if (
        local_env.project
        and local_env.project.project_repoview
        and local_env.project.project_repoview.repo
    ):
        app.config["UNFURL_CURRENT_WORKING_DIR"] = (
            local_env.project.project_repoview.repo.working_dir
        )
        server_url = app.config["UNFURL_CLOUD_SERVER"]
        server_host = urlparse(server_url).hostname
        if not gui and not server_host:
            return None  # no remote is ok in local mode
        if server_host:
            remote_url = local_env.project.project_repoview.repo.find_remote_url(
                host=server_host
            )
            if not remote_url:
                remote_url = local_env.project.project_repoview.url
            app.config["UNFURL_CURRENT_GIT_URL"] = normalize_git_url(remote_url)
        else:
            app.config["UNFURL_CURRENT_GIT_URL"] = normalize_git_url(
                local_env.project.project_repoview.repo.url
            )
        return local_env
    return None


def refresh_current_localenv():
    refreshed = set_current_ensemble_git_url(gui=True)
    if refreshed:
        app.config["UNFURL_GUI_MODE"] = refreshed
        app.config["UNFURL_LOCAL_ENV"] = refreshed
        current_cloudmap = app.config.get("UNFURL_CURRENT_CLOUDMAP")
        if current_cloudmap:
            current_cloudmap.local_env = refreshed


_cache: Optional[Cache] = None


def get_cache() -> Optional[Cache]:
    return _cache


def _set_git_user(git_user_name: str) -> None:
    """Commit as ``git_user_name``, marked as this server's version."""
    git_user_full_name = f"{git_user_name} unfurl-server-{semver_prerelease()}+{get_package_digest()}"
    os.environ["GIT_AUTHOR_NAME"] = git_user_full_name
    os.environ["GIT_COMMITTER_NAME"] = git_user_full_name
    os.environ["EMAIL"] = f"{git_user_name}-unfurl-server+noreply@unfurl.cloud"


def _isolate_git() -> None:
    """The server's git, which works on repositories other users name, takes
    nothing from the host's git configuration, and uses https, ssh and the
    cloud server's own protocol only."""
    cloud_server = app.config.get("UNFURL_CLOUD_SERVER") or "https://"
    isolate_git(["https", "ssh", git_protocol(cloud_server)])
    # the host's git config no longer names who commits, so unless
    # UNFURL_SET_GIT_USER did (see configure_app), the server does
    if "GIT_AUTHOR_NAME" not in os.environ:
        _set_git_user("unfurl")


# SERVER_SOFTWARE will be set if this process is invoked by a front-end http server like apache or gunicorn
if os.getenv("SERVER_SOFTWARE"):
    _cache = configure_app()
    app.config["UNFURL_LOCAL_ENV"] = set_current_ensemble_git_url()


def serving_local_path() -> bool:
    """True when the server was started on a local path (``unfurl serve <path>``).

    Such a server has a project to fall back on, so requests may omit ``auth_project``:
    `_get_project_repo_dir` resolves them to ``UNFURL_CURRENT_WORKING_DIR`` (or the
    process's current directory). A server without one has nothing to fall back to.
    """
    return bool(os.getenv("UNFURL_SERVE_PATH"))


def get_project_id(request) -> str:
    """The project a request names in its ``auth_project`` query parameter, if any."""
    project_id = request.args.get("auth_project")
    if project_id:
        return project_id
    return ""


def get_project_id_or_abort(request) -> str:
    """`get_project_id`, but aborts the request when it doesn't name a project.

    Request handlers that need a project should use this. Without it the request
    silently resolves to the server's current directory (see `_get_project_repo_dir`)
    and its cached results share the empty project's cache namespace with every other
    such request, breaking the assumption stated in the security note at the top of
    this module. A server started on a local path is exempt -- that project is what
    such requests are meant to operate on.
    """
    project_id = get_project_id(request)
    if not project_id and not serving_local_path():
        abort(
            create_error_response(
                "BAD_REQUEST", "Missing required query parameter 'auth_project'"
            )
        )
    return project_id


def get_current_project_id() -> str:
    current_git_url = app.config.get("UNFURL_CURRENT_GIT_URL")
    if not current_git_url:
        return ""
    server_url = app.config["UNFURL_CLOUD_SERVER"]
    server_host = urlparse(server_url).hostname
    parts = urlparse(current_git_url)
    if parts.hostname != server_host:
        return ""
    return project_id_from_urlresult(parts)


def local_mode() -> bool:
    return bool(app.config.get("UNFURL_CURRENT_GIT_URL"))


def _get_local_project_dir(project_id) -> str:
    local_projects = app.config.get("UNFURL_LOCAL_PROJECTS")
    if not local_projects:
        return ""
    local_dir = local_projects.get(project_id, "")
    if not local_dir and project_id.startswith("local:"):
        # either spelling can be through a symlink, e.g. macOS's /tmp
        resolved = os.path.realpath(project_id[len("local:") :])
        for key, path in local_projects.items():
            if (
                key.startswith("local:")
                and os.path.realpath(key[len("local:") :]) == resolved
            ):
                return path
    return local_dir


def _get_project_repo_dir(project_id: str, branch: str, args: Optional[dict]) -> str:
    # NB: in gui mode, reserves a working_dir in UNFURL_LOCAL_PROJECTS if the project_id is missing
    if not project_id:
        return app.config.get("UNFURL_CURRENT_WORKING_DIR", ".")
    local_dir = _get_local_project_dir(project_id)
    if local_dir:
        return local_dir
    local_env = cast(Optional[LocalEnv], app.config.get("UNFURL_GUI_MODE"))
    if local_env and project_id.startswith("local:"):
        served = sorted(app.config.get("UNFURL_LOCAL_PROJECTS") or {})
        message = (
            f"local project {project_id!r} isn't one this server serves"
            f" (it serves: {', '.join(served) or 'none'})"
        )
        if has_request_context():
            abort(create_error_response("NOT_FOUND", message))
        raise UnfurlError(message)
    if local_env:
        assert local_env.project
        local_dir = local_env.project._create_path_for_git_repo(
            get_project_url(project_id)
        ).rstrip("/")
        cast(dict, app.config.get("UNFURL_LOCAL_PROJECTS"))[project_id] = local_dir
        return local_dir
    return _get_managed_project_repo_dir(project_id, branch, args)


def _beneath(path: str) -> bool:
    """Whether ``path``, from a request, names somewhere beneath where it's
    joined: no empty, ``.`` or ``..`` component, not absolute, no NUL."""
    return "\0" not in path and all(
        part not in ("", ".", "..") for part in path.split("/")
    )


def _refuse_repo_dir(message: str) -> NoReturn:
    if has_request_context():
        abort(create_error_response("BAD_REQUEST", message))
    raise UnfurlError(message)


def _resolves_inside(path: str, root: str) -> bool:
    """Whether ``path``, joined to ``root`` and symlinks resolved, is inside ``root``."""
    if "\0" in path:
        return False
    real_root = os.path.realpath(root)
    real_path = os.path.realpath(os.path.join(root, path))
    return os.path.commonpath([real_root, real_path]) == real_root


def _is_relative_inside(path: str, root: str) -> bool:
    """Whether ``path`` is relative and, symlinks resolved, names a place inside ``root``."""
    return not os.path.isabs(path) and _resolves_inside(path, root)


def _ensemble_outside_error(local_env: "LocalEnv", root: str) -> Optional[Response]:
    """Except in GUI mode, a BAD_REQUEST response if the ensemble ``local_env``
    loads isn't inside ``root``."""
    if (
        app.config.get("UNFURL_GUI_MODE")
        or not local_env.manifestPath
        or _resolves_inside(local_env.manifestPath, root)
    ):
        return None
    return create_error_response(
        "BAD_REQUEST", "the deployment's ensemble must be inside the project"
    )


def _outside_error(path: str, root: str, name: str) -> Optional[Response]:
    """Except in GUI mode, a BAD_REQUEST response for a request's ``path``,
    its field ``name``, unless it's relative and inside ``root``."""
    if app.config.get("UNFURL_GUI_MODE") or _is_relative_inside(path, root):
        return None
    return create_error_response(
        "BAD_REQUEST", f'{name} "{path}" must be a path inside the project'
    )


def _get_managed_project_repo_dir(
    project_id: str, branch: str, args: Optional[dict]
) -> str:
    """The clone of ``project_id`` on ``branch`` (none for the project's
    directory) under the clone root, for a request with ``args``: never
    outside it, whatever the request names."""
    if not _beneath(project_id) or (branch and not _beneath(branch)):
        _refuse_repo_dir(f"not a project and branch: {project_id!r} {branch!r}")
    base = "public"
    if args:
        # any credential: a write with a token alone would otherwise commit
        # and push in the clone of anonymous readers, the rust server's
        if (
            "username" in args
            or "private_token" in args
            or "password" in args
            or "visibility" in args
            and args["visibility"] != "public"
        ):
            base = "private"
    clone_root = current_app.config.get("UNFURL_CLONE_ROOT", ".")
    path = os.path.join(clone_root, base, project_id, branch).rstrip("/")
    # nor through a symlink in it
    if not is_relative_to(os.path.realpath(path), os.path.realpath(clone_root)):
        _refuse_repo_dir(f"{project_id!r} {branch!r} leads out of the clone root")
    return path


def _get_project_repo(
    project_id: str, branch: str, args: Optional[dict]
) -> Optional[Repo]:
    path = _get_project_repo_dir(project_id, branch, args)
    if os.path.isdir(path):
        if os.path.isfile(path + ".lock"):
            logger.warning("can't get repo: %s found", path + ".lock")
            return None  # in the middle of cloning this repo
        repo = Repo.make_repo(path)
        if not repo:
            return None
        if _hosted():
            # a clone from before they were transient: its fetches now use
            # each request's
            if isinstance(repo, GitRepo):
                repo.forget_url_credentials()
        elif args:
            # make sure we are using the latest credentials:
            username, password = (
                args.get("username"),
                args.get("private_token", args.get("password")),
            )
            if username and password:
                repo.set_url_credentials(username, password, True)  # type: ignore
        return repo
    else:
        logger.warning("repo not found: %s", path)
    return None


def _get_ensemble_repo(
    project_id: str,
    project_branch: str,
    folder: str,
    branch: str,
    args: Optional[dict],
) -> Optional[GitRepo]:
    """The checkout of the ensemble's ``branch`` in ``folder`` of the project's clone."""
    repo = _get_project_repo(project_id, project_branch, args)
    if not isinstance(repo, GitRepo):
        return None
    try:
        found = ensemble_branches.find_worktree(repo, folder, branch)
        if not found and _get_local_project_dir(project_id):
            ensemble_branches.add_missing_worktrees(repo)
            found = ensemble_branches.find_worktree(repo, folder, branch)
        return found
    finally:
        repo.repo.close()


def _clone_repo(
    project_id: str, branch: str, shallow_since: Optional[int], args: dict
) -> GitRepo:
    if not project_id:
        # `_get_project_repo_dir` would hand back the local path we're serving (or the
        # process's current directory) and `get_project_url` would build a nonsense url
        # like "https://unfurl.cloud/.git" -- there is nothing to clone.
        raise UnfurlError(
            "can not clone a project without an 'auth_project': "
            "no repository was found at the local path being served"
        )
    repo_path = _get_project_repo_dir(project_id, branch, args)
    # dirname() of a bare relative path is "", which makedirs rejects
    os.makedirs(os.path.dirname(os.path.abspath(repo_path)), exist_ok=True)
    username, password = (
        args.get("username"),
        args.get("private_token", args.get("password")),
    )
    if _hosted():
        # used for the clone only: later fetches use each request's
        git_url = get_project_url(project_id)
    else:
        # the local gui's: in the url, so the user's own pulls work later
        git_url = get_project_url(project_id, username, password)
        username = password = None
    with lock_file(repo_path + ".lock"):  # see _get_project_repo
        return Repo.create_working_dir(
            git_url,
            repo_path,
            branch,
            username=username,
            password=password,
            shallow_since=shallow_since,
            # a committed symlink pointing outside the clone would otherwise
            # expose an arbitrary file through the checked-out tree
            symlinks=not _safe_mode(),
        )


_cache_inflight_sleep_duration = 0.2
# should match request timeout
_cache_inflight_timeout = 120


def _git_lock_key(working_dir: str) -> str:
    """The cache key that serializes git work in the clone at
    ``working_dir``, which the rust server takes too."""
    return "_git_lock::" + os.path.realpath(working_dir)


_git_locks_held = threading.local()

# Delete a git lock only if its holder is still the one releasing it.
_RELEASE_GIT_LOCK = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


def _held_git_locks() -> Dict[str, int]:
    """The git lock keys this thread holds, with the token each holds it by."""
    if not hasattr(_git_locks_held, "keys"):
        _git_locks_held.keys = {}
    return _git_locks_held.keys


def _take_git_lock(cache: Cache, key: str) -> bool:
    """Take the git lock ``key`` if no one holds it: whether this thread
    holds it now. One it holds already is taken again."""
    held = _held_git_locks()
    if key in held:
        return True
    # unique to this holder
    token = secrets.randbits(63)
    if not cache.add(key, token, timeout=_cache_inflight_timeout):
        return False
    held[key] = token
    return True


def _release_git_lock(cache: Cache, key: str) -> None:
    """Give up the git lock ``key``, unless it lapsed and another took it."""
    token = _held_git_locks().pop(key, None)
    backend = getattr(cache, "cache", cache)
    redis = getattr(backend, "_write_client", None)
    if redis is None or token is None:
        cache.delete(key)  # in this process alone
        return
    # as the cache stored it: older cachelibs pickle ints too
    serializer = getattr(backend, "serializer", None)
    stored = serializer.dumps(token) if serializer else str(token).encode()
    redis.eval(_RELEASE_GIT_LOCK, 1, getattr(backend, "key_prefix", "") + key, stored)


@contextmanager
def git_lock(cache: Optional[Cache], working_dir: str) -> Generator[None, None, None]:
    """Hold the git lock on the clone at ``working_dir``, waiting up to
    ``_cache_inflight_timeout`` for it, or not at all if this thread holds
    it already, or there's no ``cache`` to share it in."""
    key = _git_lock_key(working_dir)
    if cache is None or key in _held_git_locks():
        yield
        return
    start = time.time()
    while not _take_git_lock(cache, key):
        if time.time() - start > _cache_inflight_timeout:
            raise UnfurlError(f"timed out waiting for git work in {working_dir}")
        time.sleep(_cache_inflight_sleep_duration)
    try:
        yield
    finally:
        _release_git_lock(cache, key)


@dataclass
class CacheDirective:
    cache: bool = True  # save cache entry
    store: bool = True  # store value in cache
    check_file: bool = True  # check if the file in the key has changed
    # cache timeout or default (default default: never expires)
    timeout: Optional[int] = None
    latest_commit: Optional[str] = None


@dataclass
class CacheItemDependency:
    """CacheItemDependencies are used to track the dependencies referenced when generating a cached value.
    They are saved alongside the cached value and used to validate a retrieved cached value
    by checking if any of the dependencies are out of date (see ``CacheEntry._validate()``).

    A CacheItemDependency can represent a package pinned to a major version, in which case it checks there's a newer compatible version.
    Or it can represent a file or directory in a branch on a repository, in which case it checks if it has a new revision.
    """

    # XXX if the request could pass latest_commit arguments for dependent repositories we could skip having to pull from them, just like we do with the root cache check.

    project_id: str
    branch: Optional[str]
    file_paths: List[str]  # relative to project root
    key: str
    stale_pull_age: int = 0
    do_clone: bool = False
    latest_commit: str = ""  # HEAD of this branch
    last_commits: Set[str] = field(default_factory=set)  # last commit for file_path
    latest_package_url: str = ""  # set when dependency uses the latest package revision

    def to_entry(self) -> "CacheEntry":
        return CacheEntry(
            self.project_id,
            self.branch,
            "",
            self.key,
            stale_pull_age=self.stale_pull_age,
            do_clone=self.do_clone,
        )

    def dep_key(self) -> str:
        return f"{self.project_id}:{self.branch or ''}"

    def out_of_date(self, args: Optional[dict]) -> bool:
        if self.latest_package_url:
            package = get_package_from_url(self.latest_package_url)
            assert package
            set_version_from_remote_tags(package, args)
            if package.revision_tag and self.branch != package.revision_tag:
                logger.debug(
                    f"newer tag {package.revision_tag} found for {package} (was {self.branch})"
                )
                return True
            else:
                return False

        cache_entry = self.to_entry()
        # get dep's repo, pulls if last pull greater than stale_pull_age
        repo = cache_entry.pull(assert_not_none(get_cache()), self.stale_pull_age)
        if repo.revision != self.latest_commit:
            # the repository has changed, check to see if files this cache entry uses has changed
            # note: we don't need the cache value to be present in the cache since we have the commit info already
            cache_entry._set_commit_info(self.file_paths)
            if cache_entry.last_commit not in self.last_commits:
                # there's a newer version of files used by the cache entry
                logger.debug(f"dependency {self.dep_key()} changed")
                return True
        return False  # we're up-to-date!


def set_version_from_remote_tags(package: Package, args: Optional[dict]) -> str:
    """Set ``package``'s version from its remote tags.

    Returns the repository's default branch when the lookup learned it,
    otherwise "". The same ``ls-remote`` reports both, so this costs nothing
    beyond the tag query the package already needs.
    """
    from .cache import get_remote_refs_cached

    default_branch = ""

    def get_remote_tags(url, pattern):
        nonlocal default_branch
        refs = get_remote_refs_cached(url, pattern, args)
        if not default_branch:
            default_branch = refs.default_branch
        return refs.tags

    package.set_version_from_repo(get_remote_tags)
    return default_branch


CacheItemDependencies = Dict[str, CacheItemDependency]
# cache value, last_commit (on the file_path), latest_commit (seen in branch), map of deps this value depends on


def _to_plain_types(obj: Any) -> Any:
    """Recursively convert dict/str/list subclasses (e.g. AnsibleMapping,
    AnsibleUnicode, GraphqlDB) to plain Python types so the pickled
    representation uses only standard opcodes that Rust's serde_pickle can handle."""
    if isinstance(obj, dict):
        # dict subclass (AnsibleMapping, GraphqlDB, etc.)
        return {_to_plain_types(k): _to_plain_types(v) for k, v in obj.items()}
    if isinstance(obj, str):
        # str subclass (AnsibleUnicode)
        return str(obj)
    if isinstance(obj, list):
        return [_to_plain_types(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(_to_plain_types(v) for v in obj)
    # pass through
    return obj


class CacheValue(NamedTuple):
    value: Any
    last_commit: str
    latest_commit: str
    deps: CacheItemDependencies
    last_commit_date: int
    created: float  # time.time() when the value was cached
    # set if front end patches a cached value in-place:
    queueid: int = 0  # > 1 when the value hasn't been committed yet

    def make_etag(self) -> str:
        etag = int(self.last_commit or "0", 16) ^ int(get_package_digest() or "0", 16)
        for dep in self.deps.values():
            for last_commit in dep.last_commits:
                if last_commit:
                    etag ^= int(last_commit, 16)
        return _make_etag(hex(etag))


# Error returned by CacheEntry.get_or_set
# None on success, an Exception, or a Response with an error status code.
CacheError = Union[None, Exception, Response]

CacheWorkCallable = Callable[
    ["CacheEntry", Optional[str]], Tuple[CacheError, Any, bool]
]


PullCacheEntry = Tuple[float, str]


class InflightCacheValue(NamedTuple):
    inflight_commit: Optional[str]
    time: float


def _get_committed_date(commit: Commit) -> int:
    try:
        return commit.committed_date
    except ValueError:
        commit.repo.git.clear_cache()
        return commit.committed_date


def _with_request_credentials(repo: GitRepo) -> ContextManager[None]:
    credentials = request_credentials_for(repo.url)
    if credentials:
        return repo.with_credentials(repo.url, *credentials)
    return contextlib.nullcontext()


def pull(repo: GitRepo, branch: str, shallow_since=None) -> str:
    action = "pulled"
    if _safe_mode():
        # persist it: this guards the checkout the pull performs and every
        # later one in this working directory, which a clone-time option
        # wouldn't reach for a repository cloned before safe mode was on.
        repo.repo.git.config("core.symlinks", "false")
    firstCommit = next(repo.repo.iter_commits("HEAD", max_parents=0))
    # set shallow_since so we don't remove commits we already fetched
    committed_date = _get_committed_date(firstCommit)
    if shallow_since:
        shallow_since = str(min(shallow_since, committed_date))
    else:
        shallow_since = str(committed_date)
    try:
        with _with_request_credentials(repo):
            repo.pull(
                revision=branch,
                with_exceptions=True,
                shallow_since=shallow_since,
            )
    except git.exc.GitCommandError as e:  # type: ignore
        if (
            "You are not currently on a branch." in e.stderr
            or "bad revision" in e.stderr
        ):
            # its a local development repo or we cloned a tag, not a branch, set action so we remember this
            action = "detached"
            logger.verbose("Found detached repository at %s", repo.working_dir)
        else:
            raise
    return action


#: git's errors for a remote it can't reach or that refuses the credentials
_UNREACHABLE_REMOTE = re.compile(
    "could not read (username|password)|authentication failed"
    "|returned error: (401|403|5[0-9][0-9])|could not resolve host"
    "|failed to connect|timed out",
    re.IGNORECASE,
)


def _cant_reach_remote(err: Exception) -> bool:
    """Whether ``err`` is git failing to reach its remote or authenticate with it."""
    return isinstance(err, git.GitCommandError) and bool(
        _UNREACHABLE_REMOTE.search(str(err.stderr))
    )


class EnsembleBranchError(UnfurlError):
    """The request's branch isn't the one its ensemble is on."""


class ProjectCredentialsError(UnfurlError):
    """The requested project's repository needs git credentials or refused the request's."""


# identifies this process
_process_id = uuid.uuid4().hex


class ValueFromFiles(NamedTuple):
    # the value can depend on its process's environment variables and version
    process: str
    files: FileStamps
    # an export has the time of the last commit that changed its file
    last_commit: str
    head_files: FileStamps
    value: Any


def _find_last_commit(path: str) -> Tuple[str, FileStamps]:
    """The last commit that changed ``path`` in its repository, and the files that
    change when the repository's current commit does."""
    repo = Repo.find_containing_repo(os.path.dirname(path))
    if not isinstance(repo, GitRepo):
        return "", {}
    try:
        head_files = stamp_files(repo.get_head_files())
        if not repo.revision:
            return "", head_files
        commits = list(repo.repo.iter_commits(repo.revision, path, max_count=1))
        return commits[0].hexsha if commits else "", head_files
    finally:
        repo.repo.close()


def _modified_since(files: FileStamps, started: int) -> bool:
    """Whether a file was modified at about ``started`` or later, in nanoseconds."""
    # a file's time can come from a coarser clock
    margin = 20_000_000
    return any(stamp and stamp[0] >= started - margin for stamp in files.values())


@dataclass
class CacheEntry:
    """
    get_cache() and get_or_set() depends on latest_commit:

    latest_commit ends in "-dirty": always recompute
    latest_commit is None: value may be stale, pull and recompute or return depending stale_pull_age
    latest_commit is git sha: value guarenteed fresh as of latest_commit or recompute, pulls if latest_commit is missing from repo
    """

    project_id: str
    branch: Optional[str]
    file_path: str  # relative to project root
    key: str
    repo: Optional[Repo] = None
    strict: bool = False
    args: Optional[dict] = None
    stale_pull_age: int = 0
    do_clone: bool = True
    _deps: CacheItemDependencies = field(default_factory=dict)
    root_entry: Optional["CacheEntry"] = None
    # following are set by get_cache() or set_cache():
    # commitinfo: Union[Literal[False], "Commit", None] = None
    last_commit: Optional[str] = None
    last_commit_date: int = 0
    hit: Optional[bool] = None
    directives: Optional[CacheDirective] = None
    value: Optional[CacheValue] = None
    pull_state: Optional[str] = None
    owns_repo: bool = False
    cache: Optional[Cache] = None
    dirty: bool = False
    # what the value was made from, set by _do_export()
    files_read: Optional[FileStamps] = None
    # the project's branch, if the file is an ensemble's on its own ``branch``:
    # ``repo`` is then the ensemble's checkout in the project's clone
    project_branch: str = ""

    def __getstate__(self) -> dict:
        state = self.__dict__.copy()
        state.pop("cache", None)
        return state

    def _set_project_repo(self) -> Optional[Repo]:
        if self.project_branch:
            self.repo = _get_ensemble_repo(
                self.project_id,
                self.project_branch,
                self._ensemble_folder,
                self.branch or "",
                self.args,
            )
        else:
            self.repo = _get_project_repo(
                self.project_id,
                self.branch or DEFAULT_BRANCH,
                self.args,
            )
        self.owns_repo = True
        return self.repo

    @property
    def _ensemble_folder(self) -> str:
        return os.path.normpath(os.path.dirname(self.file_path))

    def _path_in_repo(self, path: str) -> str:
        """``path``, relative to the project, relative to ``repo``."""
        if self.project_branch:
            return os.path.relpath(path, self._ensemble_folder)
        return path

    def cache_key(self) -> str:
        return f"{self.project_id}:{self.branch or ''}:{self.file_path}:{self.key}"

    def _inflight_key(self) -> str:
        return "_inflight::" + self.cache_key()

    def delete_cache(self, cache) -> bool:
        full_key = self.cache_key()
        logger.info("deleting from cache: %s", full_key)
        return cache.delete(full_key)

    @property
    def checked_repo(self) -> Repo:
        if not self.repo:
            self._set_project_repo()
        assert self.repo, self.project_id
        return self.repo

    def _pull_ensemble(
        self, cache: Cache, stale_ok_age: int, shallow_since: Optional[int]
    ) -> Repo:
        """Pull the project, which updates the checkouts of all of its ensembles."""
        project = CacheEntry(
            self.project_id,
            self.project_branch,
            "",
            self.key,
            args=self.args,
            do_clone=self.do_clone,
        )
        # not the date itself: the project's branch can lack a commit that recent
        named_commit = None if shallow_since is None else 0
        try:
            project.pull(cache, stale_ok_age, named_commit)
            repo = self._set_project_repo()
            if not repo and stale_ok_age:
                # it can have been created since the last pull
                project.pull(cache, 0, 0)
                repo = self._set_project_repo()
            self.pull_state = project.pull_state
        finally:
            project._cleanup()
        if not repo:
            raise EnsembleBranchError(
                f'This project has no ensemble in "{self._ensemble_folder}"'
                f' on the branch "{self.branch}".'
            )
        return repo

    def pull(self, cache: Cache, stale_ok_age: int = 0, shallow_since=None) -> Repo:
        if self.project_branch:
            return self._pull_ensemble(cache, stale_ok_age, shallow_since)
        if local_mode():
            if not self.repo:
                self._set_project_repo()
            if self.repo:
                if shallow_since is None:
                    # in local mode, don't try to pull in existing repos unless we explictly need a new commit
                    return self.repo
                try:
                    if self.repo.is_dirty():
                        # don't pull if working dir is dirty
                        self.dirty = True
                        return self.repo
                except Exception:
                    logger.error(
                        "dirty check failed for repository %s",
                        self.repo.working_dir,
                        exc_info=True,
                    )
                    self._cleanup()

        branch = self.branch or DEFAULT_BRANCH
        repo_dir = _get_project_repo_dir(self.project_id, branch, self.args)
        repo_key = self.project_id + ":pull:" + repo_dir
        # the last pull's time and outcome
        val = cache.get(repo_key)
        if val:
            logger.debug(f"pull cache hit found for {repo_key}: {val}")
            last_check, action = cast(PullCacheEntry, val)
            self.pull_state = action
            if action == "detached" or action == "proxied":
                # using a local development repo that's on a different branch or
                # we checked out a tag not a branch, no pull is needed
                repo = self.repo or self._set_project_repo()
                # unless the clone is gone, or a request named a commit it doesn't
                # have, because the tag moved
                if repo and (shallow_since is None or not self._has_version_tag(repo)):
                    return repo

            if stale_ok_age and (
                stale_ok_age == -1
                # a failed pull left the clone as it was
                or (action != "failed" and time.time() - last_check <= stale_ok_age)
            ):
                # last_check was recent enough, no need to pull if the local clone still exists
                if not self.repo:
                    self._set_project_repo()
                if self.repo:
                    logger.trace(f"recent pull for {action} {repo_key}")
                    return self.repo

        # Claim the pull atomically: two requests that both found the pull
        # stale would otherwise both pull into one working tree. Not under
        # the project's key prefix, which a failed pull clears.
        lock_key = _git_lock_key(repo_dir)
        # one this thread holds already is released by whoever took it
        nested = lock_key in _held_git_locks()
        if not _take_git_lock(cache, lock_key):
            return self._wait_for_pull(
                cache, repo_key, lock_key, stale_ok_age, shallow_since
            )
        try:
            if not self.repo:
                self._set_project_repo()
            repo = self.repo
            if repo:
                if not isinstance(repo, GitRepo):
                    action = "proxied"
                elif repo.remote:
                    logger.info(f"pulling repo for {repo_key}")
                    # before the fetch: after it, a remote's rewritten
                    # history leaves commits on no remote-tracking branch
                    # that were never this clone's
                    ahead = _commits_ahead(repo.working_dir)
                    try:
                        action = pull(repo, branch, shallow_since)
                    except Exception as e:
                        logger.info(f"pull failed for {repo_key}", exc_info=True)
                        if local_mode():
                            # we don't delete the repo in local developer mode
                            _clear_project(self.project_id)
                            action = "detached"
                        elif _unpushed_work(repo.working_dir, ahead):
                            # a clone made again wouldn't have it: serve
                            # this one as it is, and pull again later
                            logger.warning(
                                "pull failed for %s, which has work its remote lacks: "
                                "serving it as it is",
                                repo_key,
                            )
                            action = "diverged"
                        elif _cant_reach_remote(e):
                            # a clone made again would fail the same way
                            raise
                        else:
                            # it holds nothing unpushed, by the count made
                            # before the fetch, which clearing can't repeat
                            _clear_project(
                                self.project_id, repo.working_dir, force=True
                            )
                            repo = None
                else:
                    action = "detached"
            if not repo:
                if self.do_clone:
                    logger.info(f"cloning repo for {repo_key}")
                    repo = _clone_repo(
                        self.project_id, branch, shallow_since, self.args or {}
                    )
                    action = "cloned"
                else:
                    raise UnfurlError(f"missing repo at {repo_key}")
            if action in ("pulled", "cloned") and self._has_version_tag(repo):
                action = "detached"  # pulling a tag by name succeeds
            if (
                action in ("pulled", "cloned", "diverged")
                and isinstance(repo, GitRepo)
                and not local_mode()
            ):
                if _safe_mode():
                    # as in pull(), which a new clone hasn't been through
                    repo.repo.git.config("core.symlinks", "false")
                ensemble_branches.update_worktrees(
                    repo,
                    _with_request_credentials(repo),
                    fetch=action != "cloned",
                )
            self.pull_state = action
            cache.set(repo_key, (time.time(), action))
            return repo
        except Exception:
            logger.info(f"pull failed for {repo_key}")
            cache.set(repo_key, (time.time(), "failed"))
            raise
        finally:
            if not nested:
                _release_git_lock(cache, lock_key)

    def find_ensemble_head(self) -> Optional[str]:
        """The latest commit known for this entry's ensemble: the one checked out, or
        one pushed since, or None if it isn't checked out."""
        repo = self._set_project_repo()
        if not isinstance(repo, GitRepo):
            return None
        pushed = get_branch_head(self.project_id, self.branch or "")
        if pushed and not ensemble_branches.contains_commit(repo, pushed):
            return pushed
        return repo.revision

    def _pull_error(self, err: Exception) -> Exception:
        """What to report for ``err``, raised by a clone or a pull."""
        if not credentials_refused(err):
            return err
        args = self.args or {}
        if args.get("username") or args.get("private_token") or args.get("password"):
            return ProjectCredentialsError(
                "This project doesn't exist or its git credentials were refused."
            )
        return ProjectCredentialsError(
            "This project doesn't exist or needs git credentials."
        )

    def _has_version_tag(self, repo: Repo) -> bool:
        """Whether ``repo``, this entry's clone, has a full version's tag checked out."""
        return (
            is_semver(self.branch, True)
            # tags like v1 and v1.2 can follow the latest release
            and bool(re.match(r"v?\d+\.\d+\.\d+", self.branch or ""))
            and isinstance(repo, GitRepo)
            and not repo.active_branch
        )

    def _wait_for_pull(
        self,
        cache: Cache,
        repo_key: str,
        lock_key: str,
        stale_ok_age: int,
        shallow_since: Optional[int],
    ) -> Repo:
        """Wait for the git work another request holds ``lock_key`` for, then
        take the repository its pull left, or pull if it made none."""
        logger.debug(f"pull inflight for {repo_key}")
        start_time = time.time()
        while cache.get(lock_key) is not None:
            if time.time() - start_time > _cache_inflight_timeout:
                raise UnfurlError(f"timed out waiting for the pull of {repo_key}")
            time.sleep(_cache_inflight_sleep_duration)
        val = cache.get(repo_key)
        if not val or cast(PullCacheEntry, val)[0] < start_time:
            # the lock's holder was a write, for instance
            return self.pull(cache, stale_ok_age, shallow_since)
        self.pull_state = cast(PullCacheEntry, val)[1]
        return self.checked_repo

    def _set_commit_info(self, paths: Optional[List[str]] = None) -> None:
        if paths is None:
            paths = []
            if self.file_path:  # if no file_path, just get the latest commit
                paths.append(self.file_path)
        paths = [self._path_in_repo(path) for path in paths]
        repo = self.checked_repo
        if isinstance(repo, GitRepo):
            # note: self.file_path can be a directory
            revision = "HEAD" if self.project_branch else self.branch or "HEAD"
            commits = list(repo.repo.iter_commits(revision, paths, max_count=1))
            if commits:
                commitinfo = commits[0]
                self.last_commit = commitinfo.hexsha
                self.last_commit_date = _get_committed_date(commitinfo)
        else:
            assert isinstance(repo, ProxiedRepo)
            files = repo.files
            if files and set(files).intersection(paths):
                self.last_commit_date = int(repo.revision_time)
                self.last_commit = repo.revision
                commits = paths  # type: ignore
            else:
                commits = []
        if not commits:
            # file doesn't exist
            # treat as cache miss
            self.last_commit = ""  # not found
            self.last_commit_date = 0

    def set_cache(self, cache: Cache, directives: CacheDirective, value: Any) -> str:
        self.directives = directives
        latest_commit = directives.latest_commit
        if not directives.cache:
            return latest_commit or ""
        full_key = self.cache_key()
        try:
            if self.last_commit is None:
                self._set_commit_info()
        except git.exc.GitCommandError as e:  # type: ignore
            # this can happen if the repository is detached or on a different branch (in developer mode)
            # e.g.   cmdline: git rev-list --max-count=1 main -- ensemble.yaml
            #        stderr: 'fatal: bad revision 'main''
            logger.debug(
                "set_cache for %s couldn't get commit info",
                full_key,
                exc_info=True,
            )
            return latest_commit or ""
        if not directives.store:
            # Drop any value already under this key rather than leaving it to
            # be served: the entry is only invalidated by a new commit, so a
            # stale one would outlive whatever made this result uncacheable.
            # Deleted rather than marked, because the Rust front end reads
            # these entries too and knows nothing of a Python-side marker.
            self.delete_cache(cache)
            return latest_commit or ""
        self.value = CacheValue(
            value,
            self.last_commit or "",
            latest_commit or self.last_commit or "",
            self._deps,
            self.last_commit_date,
            time.time(),
        )
        logger.info(
            "setting cache with %s with %s deps %s",
            full_key,
            self.last_commit,
            [dep.project_id for dep in self.value.deps.values()],
        )
        cache.set(
            full_key,
            tuple(self.value),
            timeout=directives.timeout,
        )
        return self.last_commit or ""

    def _pull_if_missing_commit(
        self, commit: str, commit_date: int
    ) -> Tuple[bool, Repo]:
        try:
            repo = self.checked_repo
            if not isinstance(repo, GitRepo):
                return False, repo
            repo.repo.commit(commit)
            # a fetch for the project or another ensemble can have brought it in
            if not self.project_branch or ensemble_branches.contains_commit(
                repo, commit
            ):
                return False, repo
        except Exception:
            pass
        # commit not in repo, repo probably is out of date
        return True, self.pull(
            assert_not_none(get_cache()), shallow_since=commit_date
        )  # raises if pull fails

    def is_commit_older_than(self, older: str, newer: str, commit_date: int) -> bool:
        if older == newer:
            return False
        if self.stale_pull_age != -1:  # -1: never pull
            # our shallow clones might not have the commit, fetch now if needed
            pulled, self.repo = self._pull_if_missing_commit(older, commit_date)
            if not pulled:
                pulled, self.repo = self._pull_if_missing_commit(newer, commit_date)
        if (
            self.project_branch
            and isinstance(self.repo, GitRepo)
            and not ensemble_branches.contains_commit(self.repo, older)
            and ensemble_branches.contains_commit(self.repo, newer)
        ):
            # a shallow clone made since: pulling the project doesn't deepen it
            return True
        # if "older..newer" is true iter_commits (git rev-list) will list
        # newer commits up to and including "newer", newest first
        # otherwise the list will be empty
        repo = self.repo
        if isinstance(repo, GitRepo) and list(
            repo.repo.iter_commits(f"{older}..{newer}", max_count=1)
        ):
            return True
        return False

    def _serves_stale(self, latest_commit: Optional[str]) -> bool:
        """Whether a cached value is served whatever commit it was made at:
        when this entry never pulls, unless the clone is local and
        ``latest_commit`` can be checked against it."""
        return self.stale_pull_age == -1 and not (latest_commit and local_mode())

    def at_latest(self, older: str, newer: Optional[str], commit_date: int) -> bool:
        if newer:
            # return true if the client supplied an older commit than the one the cache last saw
            return not self.is_commit_older_than(older, newer, commit_date)
        else:
            repo = self.pull(assert_not_none(get_cache()), self.stale_pull_age)
            return older == repo.revision

    def get_cache(
        self, cache: Cache, latest_commit: Optional[str]
    ) -> Tuple[Optional[CacheValue], Optional[bool]]:
        """Look up a cached value and then check if it out of date by checking if the file path in the key was modified after the given commit
        (also store the last_commit so we don't have to do that check everytime)
        we assume latest_commit is the last commit the client has seen but it might be older than the local copy
        """
        full_key = self.cache_key()
        if hasattr(cache, "cache") and hasattr(cache.cache, "key_prefix"):
            prefixed_key = cache.cache.key_prefix + full_key
        else:
            prefixed_key = full_key

        # entry should be a plain tuple
        try:
            items = cache.get(full_key)
        except Exception:
            # cachelib only catches PickleError, but an unresolvable class raises AttributeError
            logger.debug(
                "discarding unreadable cache entry %s", prefixed_key, exc_info=True
            )
            items = None
        value: Optional[CacheValue] = None
        if items is not None:
            # Extra trailing fields (an entry written by a *newer* revision)
            # are dropped; missing ones come from the defaults declared above.
            try:
                value = CacheValue(*items[: len(CacheValue._fields)])
            except TypeError:
                logger.debug(
                    "discarding cache entry %s with unexpected shape",
                    prefixed_key,
                    exc_info=True,
                )
        self.value = value
        if value is None:
            logger.info("cache miss for %s", prefixed_key)
            self.hit = False
            return None, None  # cache miss

        (
            response,
            last_commit,
            cached_latest_commit,
            self._deps,
            cached_last_commit_date,
            created,
            queueid,
        ) = value
        if latest_commit == cached_latest_commit:
            # this is the latest
            logger.info("cache hit for %s with %s", prefixed_key, latest_commit)
            self.hit = True
            return value, None
        else:
            if self._serves_stale(latest_commit):
                # if stale_pull_age is -1, we never want to pull, so just treat as stale cache hit
                logger.info(
                    "cache hit for %s (stale_pull_age is -1)",
                    prefixed_key,
                )
                return value, True
            # cache might be out of date, let's check by getting the commit info for the file path
            try:
                at_latest = self.at_latest(
                    cached_latest_commit, latest_commit, cached_last_commit_date
                )
            except Exception:
                # if the cached commit was wrong we would have already cleared the project in the at_latest() call
                # so if we get an exception here is because the client sent an invalid commit
                if self.strict:
                    logger.warning(
                        "pull failed for %s, reverting local repo",
                        self.project_id,
                        exc_info=True,
                    )
                    # delete the local repository
                    _clear_project(self.project_id)
                    return None, None  # treat as cache miss
                else:
                    logger.info(
                        "cache hit for %s, but error with client's commit %s",
                        prefixed_key,
                        latest_commit,
                        exc_info=True,
                    )
                    # got an error resolving latest_commit, just return the cached value
                    self.hit = True
                    return value, None
            if at_latest:
                # repo was up-to-date, so treat as a cache hit
                logger.info(
                    "cache hit for %s with %s",
                    prefixed_key,
                    latest_commit or cached_latest_commit,
                )
                self.hit = True
                return value, None
            if self.directives and not self.directives.check_file:
                logger.info(
                    "cache miss for %s (stale but check_file disabled) with %s",
                    prefixed_key,
                    latest_commit or cached_latest_commit,
                )
                return None, None  # treat as cache miss
            # the latest_commit is newer than the cached_latest_commit, check if the file has changed
            self._set_commit_info()
            if self.last_commit == last_commit:
                # the file hasn't changed, let's update the cache with latest_commit so we don't have to do this check again
                value = CacheValue(
                    response,
                    self.last_commit or "",
                    latest_commit or cached_latest_commit,
                    self._deps,
                    self.last_commit_date,
                    created,
                )
                cache.set(
                    full_key,
                    tuple(value),
                )
                self.value = value
                logger.info("cache hit for %s, updated %s", prefixed_key, latest_commit)
                self.hit = True
                return value, None
            else:
                # stale -- up to the caller to do something about it, e.g. update or delete the key
                logger.info(
                    "stale cache hit for %s with %s", prefixed_key, latest_commit
                )
                return value, bool(self.last_commit)

    def _set_inflight(
        self, cache: Cache, latest_commit: Optional[str]
    ) -> Tuple[Any, Union[bool, "Commit"]]:
        inflight = cast(InflightCacheValue, cache.get(self._inflight_key()))
        if inflight:
            inflight_commit, start_time = inflight
            # XXX if inflight_commit is older than latest_commit, do the work anyway (but don't pull if commit is missing)
            # wait for the inflight value
            # keep checking inflight key until it is deleted
            # or if been inflight longer than timeout, assume its work aborted and stop waiting
            while time.time() - start_time < _cache_inflight_timeout:
                time.sleep(_cache_inflight_sleep_duration)
                if not cache.get(self._inflight_key()):
                    # no longer in flight
                    cache_value, stale = self.get_cache(cache, inflight_commit)
                    if cache_value:  # hit, use this instead of doing our work
                        return cache_value.value, True
                    break  # missing, so inflight work must have failed, continue with our work
        cache.set(
            self._inflight_key(),
            InflightCacheValue(latest_commit, time.time()),
            _cache_inflight_timeout,
        )
        return None, False

    def _cancel_inflight(self, cache: Cache):
        return cache.delete(self._inflight_key())

    def _do_work(
        self,
        work: CacheWorkCallable,
        latest_commit: Optional[str],
        cache_dependency: Optional[CacheItemDependency] = None,
    ) -> Tuple[CacheError, Any, CacheDirective]:
        try:
            self._deps = {}
            # NB: work shouldn't modify the working directory
            err, value, cacheable = work(self, latest_commit)
        except Exception as exc:
            loc = f" ({self.repo.working_dir})" if self.repo else ""
            logger.error(
                "unexpected error doing work for cache: %s%s",
                self.cache_key(),
                loc,
                exc_info=True,
            )
            err = exc
            value = None
        if err:
            self.directives = CacheDirective(latest_commit=latest_commit, store=False)
            return err, value, self.directives
        if not self.repo or self.strict:
            # if self.strict then this might re-clone the repo
            self._set_project_repo()
        assert self.repo
        latest = self.repo.revision
        if latest:  # if revision is valid
            latest_commit = latest
        self.directives = CacheDirective(store=cacheable, latest_commit=latest_commit)
        if not err and self.root_entry and cache_dependency:
            if self.last_commit is None:
                self._set_commit_info()
            self.root_entry.add_cache_dep(
                cache_dependency, latest_commit or "", self.last_commit or ""
            )
        return err, value, self.directives

    def _validate(
        self,
        cache_value: CacheValue,
        cache: Cache,
        validate: Optional[Callable],
    ) -> bool:
        value = cache_value.value
        if value == "not_stored":
            return False

        if local_mode():
            if not self.repo:
                self._set_project_repo()
            if self.repo:
                path = self._path_in_repo(self.file_path)
                if self.dirty or self.repo.is_dirty(
                    False, os.path.join(self.repo.working_dir, path)
                ):
                    self.dirty = True
                    return False
            else:
                return False

        logger.debug("checking deps %s on %s", list(self._deps), self.cache_key())

        for dep in self._deps.values():
            if dep.out_of_date(self.args):
                # need to regenerate the value
                return False

        return not validate or validate(value, self, cache, cache_value.latest_commit)

    def get_or_set(
        self,
        cache: Cache,
        work: CacheWorkCallable,
        latest_commit: Optional[str],
        validate: Optional[Callable] = None,
        cache_dependency: Optional[CacheItemDependency] = None,
    ) -> Tuple[CacheError, Any]:
        try:
            if latest_commit is None and not self.stale_pull_age:
                # pull and redo work
                cache_value: Optional[CacheValue] = None
                stale: Optional[bool] = True
            elif latest_commit and latest_commit.endswith("-dirty"):
                # always redo work if latest_commit ends in "-dirty"
                logger.debug(f"regenerating {self.cache_key()} for {latest_commit}")
                return self._do_work(work, None)[0:2]
            else:
                cache_value, stale = self.get_cache(cache, latest_commit)
            if cache_value:  # cache hit
                if not stale or self._serves_stale(latest_commit):
                    # if stale_pull_age is -1, we never want to pull, so just return the stale value
                    if self._validate(
                        cache_value,
                        cache,
                        validate,
                    ):
                        if self.root_entry and cache_dependency:
                            self.root_entry.add_cache_dep(
                                cache_dependency,
                                cache_value.latest_commit,
                                cache_value.last_commit,
                            )
                        return None, cache_value.value
                    logger.debug(
                        f"regenerating {self.cache_key()}: " + "repo dirty"
                        if self.dirty  # detected dirty repo in local mode
                        else "cache failed validation"
                    )
                # otherwise in cache but stale or invalid, fall thru to redo work
                # XXX? check date to see if its recent enough to serve anyway
                # if _get_committed_date(stale) - time.time() < stale_ok_age:
                #      return value
                self.hit = False
            commit_date = cache_value.last_commit_date if cache_value else 0
            if not cache_value or not self.hit:  # cache miss
                try:
                    if not self.repo:
                        self._set_project_repo()
                    if self.repo:
                        # if we have a local copy of the repo
                        # make sure we pulled latest_commit before doing the work
                        if not latest_commit:
                            self.repo = self.pull(cache, self.stale_pull_age)
                        else:
                            pulled, self.repo = self._pull_if_missing_commit(
                                latest_commit, commit_date
                            )
                    elif self.do_clone:  # this will clone the repo
                        self.repo = self.pull(cache, shallow_since=commit_date)
                except Exception as pull_err:
                    logger.warning(
                        f"exception while pulling {self.project_id}", exc_info=True
                    )
                    return self._pull_error(pull_err), None
            assert self.repo or not self.do_clone, self

            value, found_inflight = self._set_inflight(cache, latest_commit)
            if found_inflight:
                # there was already work inflight and use that instead
                return None, value

            err, value, directives = self._do_work(
                work, latest_commit, cache_dependency
            )
            cancel_succeeded = self._cancel_inflight(cache)
            # skip caching work if cancel inflight failed -- that means invalidate_cache deleted it
            if cancel_succeeded and not err:
                self.set_cache(cache, directives, value)
            return err, value
        finally:
            if self.owns_repo and self.repo:
                self._cleanup()

    def get_or_set_by_files(
        self,
        cache: Cache,
        work: CacheWorkCallable,
        latest_commit: Optional[str],
    ) -> Tuple[CacheError, Any]:
        """Like ``get_or_set()``, but a saved value is current as long as the files it
        was made from are unchanged, whatever ``latest_commit`` is."""
        args = self.args or {}
        # what else _do_export() uses
        used = [args.get("environment"), args.get("implementation_requirements")]
        # another key than get_or_set()'s, which the Rust server reads too
        key = f"{self.cache_key()}+files+{json.dumps(used)}"
        # git refuses a path with too many ".."
        path = os.path.abspath(
            os.path.join(
                self.checked_repo.working_dir, self._path_in_repo(self.file_path)
            )
        )
        saved = cast(Optional[ValueFromFiles], cache.get(key))
        if saved and saved.process == _process_id and not files_changed(saved.files):
            current = True
            if files_changed(saved.head_files):
                last_commit, head_files = _find_last_commit(path)
                current = last_commit == saved.last_commit
                if current:
                    cache.set(key, saved._replace(head_files=head_files))
            if current:
                logger.info("cache hit for %s, its files are unchanged", key)
                self.hit = True
                return None, saved.value
        self.hit = False
        try:
            if latest_commit and not latest_commit.endswith("-dirty"):
                try:
                    self._pull_if_missing_commit(latest_commit, 0)
                except Exception as pull_err:
                    logger.warning(
                        "exception while pulling %s", self.project_id, exc_info=True
                    )
                    return self._pull_error(pull_err), None
            started = time.time_ns()
            last_commit, head_files = _find_last_commit(path)
            err, value, directives = self._do_work(work, None)
            files = self.files_read or {}
            if (
                err
                or not directives.store
                or self._deps  # not files in this project
                or not files
                or _modified_since(files, started)
            ):
                cache.delete(key)
            else:
                saved = ValueFromFiles(
                    _process_id, files, last_commit, head_files, value
                )
                cache.set(key, saved)
            return err, value
        finally:
            if self.owns_repo and self.repo:
                self._cleanup()

    def _cleanup(self) -> None:
        if isinstance(self.repo, GitRepo):
            self.repo.repo.__del__()
        self.repo = None
        gc.collect()

    def add_cache_dep(
        self, dep: CacheItemDependency, latest_commit: str, last_commit: str
    ) -> None:
        existing = self._deps.get(dep.dep_key())
        if existing:
            existing.file_paths.extend(dep.file_paths)
            existing.last_commits.add(last_commit)
            existing.latest_commit = latest_commit
        else:
            dep.latest_commit = latest_commit
            dep.last_commits.add(last_commit)
            self._deps[dep.dep_key()] = dep
        logger.debug("added dep %s on %s", self._deps, self.cache_key())

    def make_cache_dep(
        self: "CacheEntry", stale_pull_age: int, package: Optional[Package]
    ) -> CacheItemDependency:
        dep = CacheItemDependency(
            self.project_id,
            self.branch,
            [self.file_path],
            self.key,
            stale_pull_age,
            self.do_clone,
        )
        if package and package.discovered:
            # if set then we want to see if the dependency changed by looking for newer tags
            # (instead of pulling from the branch)
            dep.latest_package_url = str(package.url)
        return dep


@app.before_request
def hook():
    """
    Run before every request. If the secret is specified, check all requests for the secret.
    Secret can be in the secret query parameter (localhost:8080/health?secret=<secret>) or as an
    Authorization bearer token (Authorization=Bearer <secret>).

    CORS preflights are exempt -- see below.
    """
    if request.method == "OPTIONS" and "Access-Control-Request-Method" in request.headers:
        # A CORS preflight carries no credentials: it is the browser asking
        # permission before it sends the real, authenticated request. A 401
        # here makes the browser abort that request, so let flask-cors answer
        # and leave the secret check to the request the preflight precedes.
        # The rust server does the same -- its CorsLayer sits outside the
        # router and never reaches an auth check.
        return

    secret = current_app.config.get("UNFURL_SECRET")
    if secret is None:  # No secret specified, no authentication required
        return

    qs_secret = request.args.get("secret")  # Get secret from query string
    header_secret = request.headers.get(
        "Authorization"
    )  # Get secret from Authorization header
    if header_secret is not None:
        try:
            # Remove "Bearer " from header
            header_secret = header_secret.split(" ")[1]
        except (
            IndexError
        ):  # Quick sanity check to make sure the header is formatted correctly
            return create_error_response(
                "BAD_REQUEST",
                "The Authorization header must be in the format 'Bearer <secret>'",
            )

    if secret not in [
        qs_secret,
        header_secret,
    ]:  # No valid secret found in headers or qs
        return create_error_response(
            "UNAUTHORIZED",
            "Please pass the secret as a query parameter or as an Authorization bearer token",
        )


def _hosted() -> bool:
    """Whether this is the hosted server, whose clones and git work on
    repositories other users name: not the local gui, nor ``unfurl serve
    <path>`` serving a developer's own project, whose clones and git
    configuration are the user's own."""
    return not app.config.get("UNFURL_GUI_MODE") and not serving_local_path()


def set_request_credentials(username: str, password: str) -> None:
    """Make ``username`` and ``password`` the credentials the request's
    clones and fetches on the cloud server use (see ``request_credentials``),
    until the request's teardown."""
    token = request_credentials.set(
        (app.config.get("UNFURL_CLOUD_SERVER") or "", username, password)
    )
    # the first: resetting to it undoes every later one too
    if "request_credentials" not in g:
        g.request_credentials = token


def _git_credentials(request: Request) -> Optional[Tuple[str, str]]:
    """The git username and password ``request`` brings, if any."""
    header = request.headers.get("X-Git-Credentials")
    if header:
        username, _, password = b64decode(header).decode().partition(":")
        return username, password
    sources: List[Mapping[str, Any]] = [request.args, request.get_json(silent=True) or {}]
    for fields in sources:
        if not isinstance(fields, Mapping):
            continue
        user = fields.get("username")
        secret = fields.get("private_token", fields.get("password"))
        if isinstance(user, str) and isinstance(secret, str) and user and secret:
            return user, secret
    return None


@app.before_request
def bind_request_credentials() -> None:
    """On a server other users share, its clones and fetches use the request's
    credentials."""
    if app.config.get("UNFURL_GUI_MODE"):
        return
    credentials = _git_credentials(request)
    if credentials:
        set_request_credentials(*credentials)


@app.teardown_request
def unbind_request_credentials(_exc: Optional[BaseException]) -> None:
    # without this, the next request on this worker would use them
    token = g.pop("request_credentials", None)
    if token is not None:
        request_credentials.reset(token)


@app.get("/health")
@app.doc(summary="Health check", tags=["Status"])
def health() -> str:
    return "OK"


@app.get("/version")
@app.doc(summary="Server version", tags=["Status"])
def version() -> str:
    return f"{semver_prerelease()}+{get_package_digest() or '00000000'}"


def get_canonical_url(project_id: str) -> str:
    return urljoin(DEFAULT_CLOUD_SERVER, project_id.rstrip("/") + ".git")


def get_project_url(project_id: str, username=None, password=None, branch=None) -> str:
    assert not project_id.startswith("local:"), project_id
    base_url = cast(str, current_app.config["UNFURL_CLOUD_SERVER"])
    assert base_url
    if username:
        url_parts = urlsplit(base_url)
        userinfo = quote(username, safe="")
        if password:
            userinfo += ":" + quote(password, safe="")
        netloc = f"{userinfo}@{url_parts.netloc}"
        base_url = urlunsplit(url_parts._replace(netloc=netloc))
    url = urljoin(base_url, project_id.rstrip("/") + ".git")
    if branch and branch != "(MISSING)":
        url += "#" + branch
    return url


def _stage(project_id: str, branch: str, args: dict, pull: bool) -> Optional[Repo]:
    """
    Clones or pulls the latest from the given project repository and returns the repository's working directory
    or None if clone failed.
    """
    repo = None
    repo = _get_project_repo(project_id, branch, args)
    if repo:
        logger.info(f"found repo at {repo.working_dir}")
        if pull and isinstance(repo, GitRepo) and not repo.is_dirty():
            repo.pull(with_exceptions=True)
    else:
        # repo doesn't exists, clone it
        try:
            repo = _clone_repo(project_id, branch, None, args)
        except UnfurlError:
            return None
        working_dir = repo.working_dir
        ensure_local_config(working_dir)
        logger.info("clone success: %s to %s", repo.safe_url, repo.working_dir)
    return repo


def ensure_local_config(working_dir: str) -> None:
    path = Path(working_dir)
    if (path / DefaultNames.LocalConfigTemplate).is_file() and not (
        path / "local" / DefaultNames.LocalConfig
    ).is_file():
        # create local/unfurl.yaml in the new project
        new_project = Project(str(path / DefaultNames.LocalConfig))
        created_local = init._create_local_config(new_project, logger, {})
        if not created_local:
            logger.error(
                f"creating local/unfurl.yaml in {new_project.projectRoot} failed"
            )


def _get_filepath(format: str, deployment_path: str) -> str:
    if deployment_path:
        if not deployment_path.endswith(".yaml"):
            return os.path.join(deployment_path, "ensemble.yaml")
        return deployment_path
    elif format == "blueprint":
        return "ensemble-template.yaml"
    elif format == "environments":
        return "unfurl.yaml"
    else:
        return "ensemble/ensemble.yaml"


def format_from_path(path: str) -> str:
    # A service template is an input to the blueprint export rather than a
    # deployment of its own, so a change to one stales the entry that
    # ensemble-template.yaml stales.
    if path.endswith(
        ("ensemble-template.yaml", "service_template.yaml", "service_template.py")
    ):
        return "blueprint"
    elif path.endswith("unfurl.yaml"):
        return "environments"
    else:
        return "deployment"


def _has_embedded_errors(val: Any) -> bool:
    """Whether an export payload reports a failure it did not raise.

    ``to_environments`` turns a per-environment exception into an ``error``
    entry so one broken environment does not lose the others. The export then
    succeeds, which would otherwise cache the failure until a new commit
    arrives -- long after whatever caused it was fixed.
    """
    if not isinstance(val, dict):
        return False
    environments = val.get("DeploymentEnvironment")
    if not isinstance(environments, dict):
        return False
    return any(
        isinstance(env, dict) and "error" in env for env in environments.values()
    )


def _export_cache_work(
    cache_entry: CacheEntry, latest_commit: Optional[str]
) -> Tuple[CacheError, Any, bool]:
    format, sep, extra = cache_entry.key.partition("+")
    err, val = _do_export(
        cache_entry.project_id,
        format,
        cache_entry.file_path,
        cache_entry,
        latest_commit,
        cache_entry.args or {},
    )
    plain = _to_plain_types(val)
    return err, plain, not _has_embedded_errors(plain)


def _make_etag(latest_commit: str) -> str:
    return f'W/"{latest_commit}"'


def json_response(obj: Any, pretty: Optional[str], **dump_args: Any) -> Response:
    if pretty:
        dump_args.setdefault("indent", 2)
    else:
        dump_args.setdefault("separators", (",", ":"))

    dumps = current_app.json.dumps
    return current_app.response_class(
        f"{dumps(obj, **dump_args)}\n", mimetype="application/json"
    )


# /export?format=environments&include_all_deployments=true&latest_commit=foo&project_id=bar&branch=main
@app.get("/export")
@app.doc(
    summary="Export ensemble as JSON",
    description="Export an ensemble or service template in a JSON format suitable for the frontend. "
    "Supports 'deployment', 'blueprint', and 'environments' formats.",
    tags=["Export"],
    responses=EXPORT_RESPONSES,
)
@app.input(ExportQuery, location="query", arg_name="query")
@app.output(ExportResponse, description="GraphQL-style JSON database of TOSCA objects")
def export(query: ExportQuery) -> ResponseReturnValue:
    requested_format = request.args.get("format", "deployment")
    if requested_format not in ["blueprint", "environments", "deployment"]:
        return create_error_response(
            "BAD_REQUEST",
            "Query parameter 'format' must be one of 'blueprint', 'environments' or 'deployment'",
        )
    deployment_path = request.args.get("deployment_path") or ""
    return _export(request, requested_format, deployment_path, False)


def get_local_branch(project_id: str) -> str:
    """The branch a local project is actually exported at, or "" if it isn't one."""
    local_dir = _get_local_project_dir(project_id)
    if not local_dir:
        return ""
    repo = Repo.find_containing_repo(local_dir)
    branch = repo.active_branch if isinstance(repo, GitRepo) else ""
    # a detached HEAD (e.g. a tag checkout) has no branch name of its own
    # and treat ProxiedRepo as detached too
    return branch or "HEAD"


def _package_rules() -> List[PackageSpec]:
    """The package rules an export's imports follow: the served project's
    (its ``repositories`` rules and ``UNFURL_PACKAGE_RULES``, the environment
    variable included), or the environment variable's without a project."""
    local_env: Optional[LocalEnv] = app.config.get("UNFURL_LOCAL_ENV")
    if local_env:
        return local_env.get_repositories_and_package_specs()[1]
    rules = os.getenv("UNFURL_PACKAGE_RULES")
    return package_specs_from_rules(rules) if rules else []


def _revision_from_package_rules(package: Package) -> str:
    """The revision a package rule pins ``package`` to, or "".

    An import of the package follows these rules; an export of its project has
    to as well, or a deployment would see one version of the package's types
    when it imports it and another when the GUI asks for them. A rule that maps
    the package elsewhere (another url or package id, or a local ``#HEAD``
    checkout) doesn't name a revision of this project.
    """
    package_specs = _package_rules()
    if not package_specs:
        return ""
    ruled = Package(package.package_id, package.url, package.revision)
    PackageSpec.update_package(package_specs, ruled)
    if ruled.package_id != package.package_id or ruled.locked:
        return ""
    if _repository_of(ruled.url) != _repository_of(package.url):
        return ""
    return ruled.revision_tag


def _repository_of(url: Optional[str]) -> str:
    return (url or "").split("#")[0].rstrip("/").removesuffix(".git")


def get_latest_tag_or_default_branch(
    project_id: str,
    missing: bool = False,
    args: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """Returns ``(branch, default_branch)``.

    ``branch`` is what to export at: the revision a package rule pins the
    package to, else a package's latest version tag if it has one, otherwise
    the repository's default branch, falling back to "main".
    Local projects always use the local branch instead of checking the remote.

    ``default_branch`` is the branch the remote's HEAD points at, or "" when
    this didn't determine it: a local project (no remote is consulted), or a
    remote advertising no symbolic HEAD.
    """
    from .cache import get_remote_refs_cached

    local_branch = get_local_branch(project_id)
    if local_branch:
        logger.debug(
            "using %s for local project %s instead of checking remote tags",
            local_branch,
            project_id,
        )
        return local_branch, ""
    project_url = get_project_url(project_id)
    package = get_package_from_url(project_url)
    default_branch = ""
    branch = ""
    if package:
        branch = _revision_from_package_rules(package)
        if branch:
            return branch, ""
        package.missing = missing  # find_latest_semver_from_repo needs this info
        default_branch = set_version_from_remote_tags(package, args)
        branch = package.revision_tag
    if not branch:
        # no version tag pins what to export, so the default branch decides it.
        # The package proxy serves tags only, so a tag lookup that went through
        # it didn't learn one -- ask git rather than guess DEFAULT_BRANCH.
        if not default_branch:
            # one ls-remote, cached for CACHE_DEFAULT_REMOTE_TAGS_TIMEOUT
            default_branch = get_remote_refs_cached(
                project_url, "*", args, need_default_branch=True
            ).default_branch
        branch = default_branch or DEFAULT_BRANCH

    return branch, default_branch


def guess_branch(project_id: str, args: Optional[dict]) -> str:
    """The branch a request naming none reads: a local project's checked-out
    branch, its only one; or the default branch an existing clone of the
    project recorded, or else its remote's HEAD names; falling back to
    "main"."""
    from .cache import get_remote_refs_cached

    local_branch = get_local_branch(project_id)
    if local_branch:
        return local_branch
    if not project_id or project_id.startswith("local:"):
        return DEFAULT_BRANCH
    branch = _default_branch_of_a_clone(project_id)
    if not branch:
        try:
            branch = get_remote_refs_cached(
                get_project_url(project_id), "*", args, need_default_branch=True
            ).default_branch
        except Exception as e:
            # not the exception's message: it can hold the url with credentials
            logger.warning(
                "can't ask the remote of %s for its default branch: %s",
                project_id,
                type(e).__name__,
            )
    return branch or DEFAULT_BRANCH


def _default_branch_of_a_clone(project_id: str) -> str:
    """The default branch recorded by the first clone of ``project_id``
    found under the clone root that records one, or ""."""
    for visibility in ["public", "private"]:
        project_dir = _get_managed_project_repo_dir(
            project_id, "", dict(visibility=visibility)
        )
        for clone in _clones_under(project_dir):
            if os.path.isfile(clone + ".lock"):
                continue  # still being cloned
            repo = Repo.make_repo(clone)
            if isinstance(repo, GitRepo) and repo.default_branch:
                return repo.default_branch
    return ""


def _pull_ensembles(project_entry: CacheEntry) -> None:
    """Pull the project, if it's time to, for its ensembles on their own branches."""
    entry = dataclasses.replace(
        project_entry, repo=None, owns_repo=False, _deps={}, value=None
    )
    try:
        entry.pull(assert_not_none(get_cache()), entry.stale_pull_age)
    except Exception:
        logger.warning(
            "could not update the ensembles of %s", entry.project_id, exc_info=True
        )
    finally:
        entry._cleanup()


def _combine_etags(etag: str, others: List[str]) -> str:
    if not others:
        return etag
    return _make_etag(hashlib.sha256("\n".join([etag, *others]).encode()).hexdigest())


def _export(
    request: Request,
    requested_format: str,
    deployment_path: str,
    include_all: bool,
    post_work: Optional[Callable[[CacheEntry, Any], None]] = None,
) -> ResponseReturnValue:
    latest_commit = request.args.get("latest_commit")
    if latest_commit == "undefined":
        latest_commit = None
    requested_commit = latest_commit
    project_id = get_project_id_or_abort(request)
    if (
        not deployment_path
        and include_all
        and project_id in ("onecommons/std", "onecommons/unfurl-types")
    ):
        file_path = "dummy-ensemble.yaml"
    else:
        file_path = _get_filepath(requested_format, deployment_path)
    branch = request.args.get("branch") or ""
    args: Dict[str, Any] = dict(request.args)
    if request.headers.get("X-Git-Credentials"):
        args["username"], args["password"] = (
            b64decode(request.headers["X-Git-Credentials"]).decode().split(":", 1)
        )
    # the repository's default branch, when resolving the branch determined it
    default_branch = ""
    if project_id and not project_id.startswith("local:"):
        args["root_url"] = get_canonical_url(project_id)
        if not branch or branch == "(MISSING)":
            branch, default_branch = get_latest_tag_or_default_branch(
                project_id, branch == "(MISSING)", args
            )
    args["include_all"] = include_all
    project_branch = request.args.get("project_branch") or ""
    if project_branch == branch or not deployment_path:
        project_branch = ""
    if include_all:
        extra = "+types"
    else:
        if args.get("environment") and requested_format == "environments":
            extra = "+" + args["environment"]
        else:
            extra = ""
    repo: Optional[Repo]
    if project_branch:
        folder = os.path.normpath(os.path.dirname(file_path))
        repo = _get_ensemble_repo(project_id, project_branch, folder, branch, args)
    else:
        repo = _get_project_repo(project_id, branch, args)
    stale = request.args.get("stale")
    if stale == "ok":
        stale_pull_age = -1
    elif stale == "never":
        stale_pull_age = 0
    else:
        stale_pull_age = app.config["CACHE_DEFAULT_PULL_TIMEOUT"]
    # a project's own folder, whose files change without a commit
    by_files = bool(
        repo
        and app.config.get("UNFURL_GUI_MODE")
        and _get_local_project_dir(project_id)
    )

    def get_export(
        entry: CacheEntry, latest_commit: Optional[str]
    ) -> Tuple[CacheError, Any]:
        cache = assert_not_none(get_cache())
        if by_files:
            return entry.get_or_set_by_files(cache, _export_cache_work, latest_commit)
        return entry.get_or_set(cache, _export_cache_work, latest_commit)

    cache_entry = CacheEntry(
        project_id,
        branch,
        file_path,
        requested_format + extra,
        repo,
        args=args,
        stale_pull_age=stale_pull_age,
        project_branch=project_branch,
    )
    reused = False
    # of the deployments on their own branches, which the project's commit doesn't cover
    ensemble_etags: List[str] = []
    try:
        if requested_format == "blueprint":
            # blueprint exports can depend on more than just the file in the key
            cache_entry.directives = CacheDirective(check_file=False)
        err, json_summary = get_export(cache_entry, latest_commit)
        if not err:
            hit = cache_entry.hit and not post_work
            derrors = False
            if request.args.get("include_all_deployments"):
                deployments = []
                if not args.get("parent_localenv"):
                    # Otherwise _do_export shares the first deployment's LocalEnv with the
                    # rest, and its cached project can predate their ensembles.
                    lerr, project_localenv, _ = _localenv_from_cache(
                        assert_not_none(get_cache()),
                        project_id,
                        branch,
                        DefaultNames.LocalConfig,
                        latest_commit,
                        args,
                    )
                    if not lerr:
                        args["parent_localenv"] = project_localenv
                paths = json_summary["DeploymentPath"]
                if any(path.get("branch") for path in paths.values()) and not by_files:
                    _pull_ensembles(cache_entry)
                for manifest_path, path in paths.items():
                    # XXX if manifest_path in in separate repo, change project_id and branch to match, omit latest_commit
                    dcache_entry = CacheEntry(
                        project_id,
                        branch,
                        _get_filepath("deployment", manifest_path)
                        if by_files
                        else manifest_path,
                        "deployment",
                        repo,
                        args=args,
                        stale_pull_age=stale_pull_age,
                        # don't need to set root_entry since deployments depend on the same commit
                    )
                    commit = latest_commit
                    if path.get("branch"):
                        dcache_entry = CacheEntry(
                            project_id,
                            path["branch"],
                            _get_filepath("deployment", manifest_path),
                            "deployment",
                            args=args,
                            stale_pull_age=stale_pull_age,
                            project_branch=branch,
                        )
                        commit = dcache_entry.find_ensemble_head()
                    derr, djson = get_export(dcache_entry, commit)
                    if path.get("branch"):
                        value = dcache_entry.value
                        ensemble_etags.append(
                            f"{manifest_path} {value.make_etag() if value else ''}"
                        )
                    if derr:
                        derrors = True
                        error_dict = dict(
                            deployment=manifest_path, error="Internal Error"
                        )
                        if isinstance(derr, Exception):
                            details = _internal_error_details(
                                f"export of {manifest_path} failed", derr
                            )
                            if details:
                                error_dict["details"] = details
                        deployments.append(error_dict)
                    else:
                        deployments.append(djson)
                    hit = hit and dcache_entry.hit
                json_summary["deployments"] = deployments
            reused = by_files and bool(hit)
            if not derrors and (hit or (cache_entry.value and not post_work)):
                etag = request.headers.get("If-None-Match")
                if (
                    etag
                    and cache_entry.value
                    and _combine_etags(cache_entry.value.make_etag(), ensemble_etags)
                    == etag
                ):
                    return Response("Not Modified", status=304)
            elif post_work:
                post_work(cache_entry, json_summary)

            if by_files and repo:
                # the request's commit can be from before the changes were committed
                latest_commit = repo.revision + ("-dirty" if repo.is_dirty() else "")
            elif cache_entry.value and cache_entry.value.latest_commit:
                latest_commit = cache_entry.value.latest_commit
            if latest_commit:
                if cache_entry.dirty and not latest_commit.endswith("-dirty"):
                    latest_commit += "-dirty"
                json_summary["latest_commit"] = latest_commit
                logger.debug(
                    "%s export response latest_commit=%s",
                    cache_entry.cache_key(),
                    latest_commit,
                )
            if branch:
                json_summary["branch"] = branch
            if default_branch:
                json_summary["default_branch"] = default_branch
            response = json_response(
                json_summary, request.args.get("pretty"), sort_keys=False
            )
            if by_files:
                # the url doesn't change when the project's files do
                response.headers["Cache-Control"] = "no-store"
            elif not derrors:
                # don't set caching if there were errors
                if cache_entry.value:
                    response.headers["Etag"] = _combine_etags(
                        cache_entry.value.make_etag(), ensemble_etags
                    )
                serve_stale = app.config["CACHE_CONTROL_SERVE_STALE"]
                if ensemble_etags:
                    # the url doesn't change when an ensemble's branch does
                    response.headers["Cache-Control"] = "no-cache"
                elif project_branch and latest_commit != requested_commit:
                    # updating the ensemble's checkout can have failed
                    response.headers["Cache-Control"] = "no-cache"
                elif serve_stale:
                    # only a URL naming a commit can't change
                    if requested_commit or stale_pull_age == -1:
                        response.headers["Cache-Control"] = (
                            f"max-age=86400, stale-while-revalidate={serve_stale}"
                        )
                    else:
                        response.headers["Cache-Control"] = f"max-age={stale_pull_age}"
            return response
        else:
            if isinstance(err, FatalToscaImportError):
                return create_error_response(
                    "BAD_REPOSITORY",
                    "Aborting loading the {requested_format} because an import failed.",
                    err,
                )
            elif isinstance(err, Exception):
                return create_exception_response(err)
            else:
                return err
    finally:
        if isinstance(repo, GitRepo):
            repo.repo.__del__()
            if not reused:
                # slow in a large project, and only needed after loading one
                gc.collect()


@app.get("/types")
@app.doc(
    summary="Export TOSCA types",
    description="Export all available TOSCA resource types, optionally augmented from a CloudMap project.",
    tags=["Export"],
    responses=EXPORT_RESPONSES,
)
@app.input(TypesQuery, location="query", arg_name="query")
@app.output(ExportResponse, description="GraphQL-style JSON database of TOSCA types")
def get_types(query: TypesQuery) -> ResponseReturnValue:
    # request.args.getlist("implementation_requirements")
    # request.args.getlist("extends")
    # request.args.getlist("implements")
    _add_types = None
    filename = request.args.get("file")
    cloudmap_project_id = request.args.get("cloudmap")
    if cloudmap_project_id:  # e.g. "onecommons/cloudmap"
        from .cache import get_cloudmap_types

        def _add_types(cache_entry: CacheEntry, db: Any):
            err, types = get_cloudmap_types(cloudmap_project_id, cache_entry)
            if err:
                return err
            db["ResourceType"].update(types)

    return _export(request, "blueprint", filename or "", True, _add_types)


@app.post("/populate_cache")
@app.doc(
    summary="Populate export cache for a project's changed files",
    description=(
        "Send the files a push touched as a `files` batch in the body, so one "
        "push is one request. The `path` and `removed` query parameters remain "
        "accepted for a single file, which is what a caller predating the "
        "batch sends."
    ),
    tags=["Cache"],
)
@app.input(PopulateCacheQuery, location="query", arg_name="query")
def populate_cache(query: PopulateCacheQuery) -> ResponseReturnValue:
    project_id = get_project_id_or_abort(request)
    req_branch = request.args.get("branch")
    branch = req_branch or DEFAULT_BRANCH
    if branch.startswith("refs/tags/" + DELETED_TAG_PREFIX):
        return "OK"  # nothing reads a deleted ensemble
    for prefix in ["refs/heads/", "refs/tags/"]:
        if branch.startswith(prefix):
            branch = branch[len(prefix) :]
            break
    latest_commit = request.args["latest_commit"]
    sethead = request.args.get("sethead")
    # sethead only if branch was explicitly specified
    if req_branch and sethead and sethead not in ["0", "false"]:
        # Ahead of the early returns below: the push happened whether or not
        # there is a cache entry to populate here.
        set_branch_head(project_id, branch, latest_commit)

    files = _populate_cache_files(request)
    if not files:
        return create_error_response(
            "BAD_REQUEST", "populate_cache needs either a files batch or a path"
        )
    if req_branch and _is_ensemble_branch(project_id, branch):
        # its exports are made from the project's clone when they're requested
        return "OK"

    visibility = request.args.get("visibility")
    cache = assert_not_none(get_cache())
    # a first clone takes its credentials from the args, as /export's does
    args = dict(request.args)
    credentials = _git_credentials(request)
    if credentials:
        args["username"], args["password"] = credentials

    def entry_for(path: str) -> CacheEntry:
        cache_entry = CacheEntry(
            project_id, branch, path, format_from_path(path), args=args
        )
        logger.debug(
            "populate cache with %s at %s, (visibility: %s)",
            cache_entry.cache_key(),
            latest_commit,
            visibility,
        )
        return cache_entry

    # Deletions first, and unconditionally: they need no clone, so a batch that
    # also populates must not lose them to the private-repository return below.
    # One request per file used to give each its own chance at this.
    for path in [path for path, removed in files if removed]:
        cache_entry = entry_for(path)
        cache_entry.delete_cache(cache)
        cache_entry._cancel_inflight(cache)

    to_populate = [path for path, removed in files if not removed]
    if not to_populate:
        return "OK"

    # A property of the request rather than of each file, so asked once.
    project_dir = _get_project_repo_dir(project_id, branch, dict(visibility=visibility))
    if (
        not os.path.isdir(project_dir)
        and visibility != "public"
        and not _git_credentials(request)
    ):
        # a private repository can't be cloned without credentials; GitLab
        # sends a read-only bot's with the push's files
        logger.info("skipping populate cache for private repository %s", project_id)
        return "OK"

    # get_or_set only calls the work on a cache miss
    exported: Set[str] = set()

    def export_work(
        cache_entry: CacheEntry, latest_commit: Optional[str]
    ) -> Tuple[CacheError, Any, bool]:
        exported.add(cache_entry.file_path)
        return _export_cache_work(cache_entry, latest_commit)

    first_error = None
    analyzable: List[str] = []
    for path in to_populate:
        err, json_summary = entry_for(path).get_or_set(
            cache, export_work, latest_commit
        )
        if path in exported and not err:
            analyzable.append(path)
        # One unexportable file must not leave the rest of the push stale, so
        # the loop finishes and the first failure is what gets reported.
        if err and first_error is None:
            if isinstance(err, Exception):
                first_error = create_exception_response(err)
            else:
                first_error = err

    if visibility == "public" and not is_ensemble_branch(project_dir, branch):
        from .cloudmap import analyze_pushed_files

        analyze_pushed_files(project_id, branch, project_dir, analyzable)
    return first_error or "OK"


def _is_ensemble_branch(project_id: str, branch: str) -> bool:
    """Whether a clone of the project has an ensemble recorded on ``branch``."""
    if local_mode():
        return False
    for visibility in ["public", "private"]:
        project_dir = _get_managed_project_repo_dir(
            project_id, "", dict(visibility=visibility)
        )
        for clone in _clones_under(project_dir):
            if is_ensemble_branch(clone, branch) or branch in (
                ensemble_branches.read_branches(clone) or {}
            ).values():
                return True
    return False


def _populate_cache_files(request) -> List[Tuple[str, bool]]:
    """The (path, removed) pairs a /populate_cache request names.

    Prefers a ``files`` batch in the body; falls back to the ``path`` and
    ``removed`` query parameters a single-file caller sends.
    """
    body = request.get_json(silent=True) or {}
    batch = body.get("files")
    if batch:
        return [
            (entry["path"], bool(entry.get("removed")))
            for entry in batch
            if entry.get("path")
        ]

    path = request.args.get("path")
    if not path:
        return []

    removed = request.args.get("removed")
    return [(path, bool(removed) and removed not in ["0", "false"])]


@app.post("/empty_cache")
@app.doc(summary="Clear all cache entries (admin only)", tags=["Cache"])
@app.input(EmptyCacheQuery, location="query", arg_name="query")
def empty_cache(query: EmptyCacheQuery) -> ResponseReturnValue:
    project_id = get_project_id_or_abort(request)
    # only members of this project (with write permission) has permission for this
    admin_project = os.environ.get("UNFURL_SERVER_ADMIN_PROJECT")
    if not project_id or project_id != admin_project:
        return create_error_response("UNAUTHORIZED", "Unauthorized project")
    prefix = request.args.get("cache_prefix", app.config["CACHE_KEY_PREFIX"])
    cache = assert_not_none(get_cache())
    clear_all(cache, prefix)
    return "OK"


@app.post("/clear_project_file_cache")
@app.doc(summary="Clear cache and cloned files for a project", tags=["Cache"])
@app.input(ClearProjectQuery, location="query", arg_name="query")
@app.output(ClearProjectResponse)
def clear_project(query: ClearProjectQuery) -> ResponseReturnValue:
    project_id = get_project_id_or_abort(request)
    return _clear_project(project_id, force=query.force)


def _commits_ahead(path: str) -> Union[int, str]:
    """How many commits the clone at ``path`` has, on HEAD or any of its
    branches, that no remote-tracking branch does, or why that can't be
    told. A branch counts: the rust server keeps commits a push was refused
    for on one, and a clone made again wouldn't have them."""
    try:
        return int(
            git.Repo(path).git.rev_list(
                "HEAD", "--branches", "--not", "--remotes", "--count"
            )
        )
    except Exception as e:
        logger.warning("can't count the unpushed commits of %s", path, exc_info=True)
        return f"can't tell: {e}"


def _unpushed_work(path: str, ahead: Union[int, str, None] = None) -> Optional[str]:
    """The work the clone at ``path`` holds that its remote lacks, as a
    cloudmap write leaves: uncommitted changes, or commits no
    remote-tracking branch has -- ``ahead``, counted before a fetch, if
    given. None if there's none."""
    try:
        if git.Repo(path).is_dirty(untracked_files=True):
            return "uncommitted changes"
    except Exception as e:
        logger.warning("can't tell whether %s has unpushed work", path, exc_info=True)
        return f"can't tell: {e}"
    if ahead is None:
        ahead = _commits_ahead(path)
    if isinstance(ahead, str):
        return ahead
    if ahead:
        return f"{ahead} commit{'s' if ahead > 1 else ''} not pushed"
    return None


def _clones_under(project_dir: str) -> List[str]:
    """The working directories of the clones under ``project_dir``."""
    clones: List[str] = []
    for root, dirs, files in os.walk(project_dir):
        if ".git" in dirs or ".git" in files:
            dirs[:] = []  # a clone's own subdirectories aren't clones
            clones.append(root)
    return clones


def _remove_clones(
    project_dir: str, force: bool = False
) -> Tuple[List[str], List[Tuple[str, str]]]:
    """Remove the clones under ``project_dir``, but for any with unpushed
    work, which a clone made again wouldn't have, unless ``force``, and any
    whose git lock another holds: the clones removed, and those kept with
    why."""
    clones = _clones_under(project_dir)
    cache = assert_not_none(get_cache())
    # those this thread held already stay held, by whoever took them
    nested = set(_held_git_locks())
    locked: List[str] = []
    kept = []
    try:
        for clone in clones:
            if _take_git_lock(cache, _git_lock_key(clone)):
                locked.append(clone)
                reason = None if force else _unpushed_work(clone)
            else:
                reason = "in use: git work is in progress in it"
            if reason:
                logger.warning("clear_project: keeping %s: %s", clone, reason)
                kept.append((clone, reason))
        if not kept:
            logger.info("clear_project: removing %s", project_dir)
            rmtree(project_dir, logger)
            return clones, []
        removed = [c for c in clones if c not in dict(kept)]
        for clone in removed:
            logger.info("clear_project: removing %s", clone)
            rmtree(clone, logger)
        return removed, kept
    finally:
        for clone in locked:
            if _git_lock_key(clone) not in nested:
                _release_git_lock(cache, _git_lock_key(clone))


def _clear_project(
    project_id: str, clone: Optional[str] = None, force: bool = False
) -> ResponseReturnValue:
    """Clear ``project_id``'s cache keys and remove its clones: all of them,
    or just ``clone``, the directory of one. ``force`` removes a clone with
    work its remote lacks too."""
    found = False
    removed: List[str] = []
    kept: List[Tuple[str, str]] = []
    if not local_mode() and project_id:
        # only delete repos we cloned
        dirs = (
            [clone]
            if clone
            else [
                _get_managed_project_repo_dir(
                    project_id, "", dict(visibility=visibility)
                )
                for visibility in ["public", "private"]
            ]
        )
        for project_dir in dirs:
            if os.path.isdir(project_dir):
                found = True
                gone, stay = _remove_clones(project_dir, force)
                removed.extend(gone)
                kept.extend(stay)
        if not found:
            logger.info("clear_project: %s not found", project_id)
    cache = assert_not_none(get_cache())
    cleared = clear_cache(cache, project_id + ":")
    if cleared is None:
        return create_error_response("INTERNAL_ERROR", "An internal error occurred")
    clear_cache(cache, "_inflight::" + project_id + ":")
    clear_cache(cache, "queue:" + project_id + ":")
    if app.config.get("UNFURL_GUI_MODE"):
        # In standalone gui mode /export uses the LocalEnv held in
        # app.config["UNFURL_GUI_MODE"] directly; reload it from disk so the
        # next request picks up newly-added environments or other on-disk
        # changes that the project_id-scoped invalidation above wouldn't
        # notice.
        refreshed = set_current_ensemble_git_url(gui=True)
        if refreshed:
            app.config["UNFURL_GUI_MODE"] = refreshed
    root = current_app.config.get("UNFURL_CLONE_ROOT", ".")
    return ClearProjectResponse(
        cleared=len(cleared),
        found=found,
        removed=[os.path.relpath(c, root) for c in removed],
        kept=[KeptClone(path=os.path.relpath(c, root), reason=r) for c, r in kept],
    ).model_dump()


def _make_readonly_localenv(
    clone_root: str,
    deployment_path: str,
    parent_localenv=None,
    requested_format: Optional[str] = None,
):
    outside = _outside_error(deployment_path, clone_root, "deployment_path")
    if outside:
        return outside, None
    gui_local_env = app.config.get("UNFURL_GUI_MODE")
    try:
        # we don't want to decrypt secrets because the export is cached and shared
        overrides: Dict[str, Any] = dict(
            UNFURL_SKIP_VAULT_DECRYPT=True,
            # XXX enable skipping when deps support private repositories
            UNFURL_SKIP_UPSTREAM_CHECK=bool(gui_local_env),
            apply_url_credentials=True,
            # the project is untrusted here: confine its yaml includes to
            # its own directory (see YamlConfig.load_yaml)
            safe_mode=True,
        )
        overrides["UNFURL_SEARCH_ROOT"] = clone_root
        if _hosted():
            # the hosted server's clones keep no credentials (see LocalEnv)
            overrides["transient_url_credentials"] = True
        if requested_format:
            overrides["format"] = requested_format
        requested = [deployment_path, DefaultNames.ServiceTemplate]
        if deployment_path == DefaultNames.EnsembleTemplate and not os.path.exists(
            os.path.join(clone_root, deployment_path)
        ):
            # the blueprint default, in a repository that has no blueprint: a
            # type library, a bare service template
            service_template = os.path.join(clone_root, DefaultNames.ServiceTemplate)
            if os.path.exists(service_template):
                deployment_path = DefaultNames.ServiceTemplate
        if os.path.basename(deployment_path) == DefaultNames.ServiceTemplate:
            # not an ensemble: exported by to_json.to_service_template
            overrides["format"] = "service_template"
        clone_location = os.path.join(clone_root, deployment_path)
        if gui_local_env:
            # these outlive the request, and files change while the server runs
            (parent_localenv or gui_local_env).refresh()
        # if UNFURL_CURRENT_WORKING_DIR is set, use it as the home project so we don't clone remote projects that are local
        if app.config.get("UNFURL_CURRENT_WORKING_DIR", clone_root) != clone_root:
            home_dir = app.config.get("UNFURL_CURRENT_WORKING_DIR")
        else:  # when invoked from the command line UNFURL_OPTIONS are set to the cli options
            home_dir = current_app.config["UNFURL_OPTIONS"].get("home")
        local_env = LocalEnv(
            clone_location,
            home_dir,
            can_be_empty=True,
            parent=parent_localenv or gui_local_env,
            readonly=True,
            overrides=overrides,
        )
        outside = _ensemble_outside_error(local_env, clone_root)
        if outside:
            return outside, None
        if gui_local_env:
            # don't share the parent's manifests: a deploy from the CLI can have
            # changed this ensemble, or one it imports
            local_env._manifests = {}
            # what this export reads, for CacheEntry.get_or_set_by_files()
            local_env.files_read = {}
            local_env.add_config_files_read()
            searched = [os.path.join(clone_root, name) for name in requested]
            if local_env.project:
                searched.extend(local_env.project.get_default_manifest_paths())
            local_env.add_files_read(stamp_files(searched))
    except UnfurlError as e:
        logger.error("error loading project at %s", clone_location, exc_info=True)
        return e, None
    return None, local_env


def _validate_localenv(
    localEnv, entry: CacheEntry, cache: Cache, latest_commit: Optional[str]
) -> bool:
    return bool(
        localEnv and localEnv.project and os.path.isdir(localEnv.project.projectRoot)
    )


def _localenv_from_cache(
    cache,
    project_id: str,
    branch: str,
    deployment_path: str,
    latest_commit: Optional[str],
    args: dict,
) -> Tuple[CacheError, Optional[LocalEnv], Optional[CacheEntry]]:
    if gui_local_env := app.config.get("UNFURL_GUI_MODE"):
        if not project_id:
            return None, gui_local_env, None
        # Also reuse the closure's LocalEnv when project_id names the project
        # the gui server was launched against, so in-process mutations (e.g.
        # update_deployment appending to localConfig.ensembles) are visible to
        # readers that consult the closure directly (gui.py:/branches).
        project = gui_local_env.project
        if project and project_id.rstrip("/") == "local:" + project.projectRoot.rstrip(
            "/"
        ):
            return None, gui_local_env, None

    # we want to make cloning a repo cache work to prevent concurrent cloning
    def _cache_localenv_work(
        cache_entry: CacheEntry, latest_commit: Optional[str]
    ) -> Tuple[CacheError, Any, bool]:
        # don't try to pull -- cache will have already pulled if latest_commit wasn't in the repo
        clone_location = _fetch_working_dir(cache_entry.project_id, branch, args, False)
        if clone_location is None:
            return (
                create_error_response("BAD_REPOSITORY", "Could not find repository"),
                None,
                False,
            )
        err, local_env = _make_readonly_localenv(clone_location, deployment_path)
        return err, local_env, True

    tosca.reset_safe_mode()
    cache_entry = CacheEntry(
        project_id,
        branch,
        # localenv will use the default location if no deployment_path
        deployment_path
        or os.path.join(DefaultNames.EnsembleDirectory, DefaultNames.Ensemble),
        "localenv",
        args=args,
        stale_pull_age=app.config["CACHE_DEFAULT_PULL_TIMEOUT"],
    )
    err, value = cache_entry.get_or_set(
        cache, _cache_localenv_work, latest_commit, _validate_localenv
    )
    return err, value, cache_entry


PROJECT_CHANGED = "The project has changed since it was loaded"


def localenv_from_cache_checked(
    cache,
    project_id: str,
    branch: str,
    deployment_path: str,
    latest_commit: str,
    args: dict,
    check_lastcommit: bool = True,
) -> Tuple[Optional[Response], Optional[LocalEnv]]:
    """Like `_localenv_from_cache` but coerces any cache-layer exception
    into an error `Response` so the caller can `return err`
    directly into Flask without further type wrangling."""
    err, readonly_localEnv, _ = _localenv_from_cache(
        cache, project_id, branch, deployment_path, latest_commit, args
    )
    if err:
        if isinstance(err, Exception):
            err = create_exception_response(err)
        return err, readonly_localEnv
    assert readonly_localEnv
    assert readonly_localEnv.project
    cached_repo = readonly_localEnv.project.project_repoview.repo
    assert cached_repo
    # Read HEAD from a fresh gitpython Repo so the optimistic-lock check
    # always reflects the on-disk state. The cached `project_repoview.repo`
    # (shared via `parent=gui_local_env` in gui mode — see line 1780
    # below) holds an in-memory view of HEAD that doesn't catch up after
    # another request's worker advanced the ref on disk. Precedent at
    # ~line 1790 evicts cached YamlManifest for the same staleness reason.
    fresh_repo = Repo.make_repo(cached_repo.working_dir) or cached_repo
    fresh_revision = fresh_repo.revision
    # Clients echo whatever latest_commit the server last reported, including
    # the `-dirty` suffix added when the working tree had uncommitted changes
    # (see gui.py:/branches and serve.py:_do_work). The optimistic-lock check
    # compares against the on-disk SHA which never carries the suffix, so
    # strip it here to keep `<sha>-dirty` POSTs from spuriously 409ing.
    client_commit = (
        latest_commit.removesuffix("-dirty") if latest_commit else latest_commit
    )
    if check_lastcommit and client_commit and fresh_revision != client_commit:
        logger.warning(
            f"Conflict in {project_id}: {latest_commit} != {fresh_revision} ({cached_repo.url})"
        )
        err = create_error_response("CONFLICT", PROJECT_CHANGED)
        return err, readonly_localEnv
    return None, readonly_localEnv


def find_ensemble_branch_error(
    root: str, file_path: str
) -> Optional[EnsembleBranchError]:
    """The error for a request on the project's branch if the ensemble in ``file_path``
    is on its own."""
    folder = os.path.normpath(os.path.dirname(file_path))
    if not os.path.isfile(os.path.join(root, folder, ".git")):
        return None
    branch = (ensemble_branches.read_branches(root) or {}).get(folder)
    if not branch:
        return None
    return EnsembleBranchError(f'"{folder}" is on its own branch, "{branch}".')


def _do_export(
    project_id: str,
    requested_format: str,
    deployment_path: str,
    cache_entry: CacheEntry,
    latest_commit: Optional[str],
    args: dict,
) -> Tuple[CacheError, Optional[Any]]:
    # assert cache_entry.branch
    if (
        deployment_path
        and not cache_entry.project_branch
        and not app.config.get("UNFURL_GUI_MODE")
    ):
        misnamed = find_ensemble_branch_error(
            cache_entry.checked_repo.working_dir, deployment_path
        )
        if misnamed:
            return misnamed, None
    parent_localenv = args.get("parent_localenv")
    if not parent_localenv:
        ensemble = bool(cache_entry.project_branch)
        err, parent_localenv, _ = _localenv_from_cache(
            assert_not_none(get_cache()),
            project_id,
            cache_entry.project_branch or cache_entry.branch or "",
            DefaultNames.LocalConfig if ensemble else deployment_path,
            None if ensemble else latest_commit,  # not a commit on the project's branch
            args,
        )
        if err:
            return err, None
    assert parent_localenv
    args["parent_localenv"] = parent_localenv  # share localenv in the request
    if parent_localenv.project:
        repo: Optional[RepoView] = parent_localenv.project.project_repoview
    else:
        repo = parent_localenv.instance_repoview
    assert repo and repo.repo, (
        parent_localenv.project,
        parent_localenv.project and parent_localenv.project.project_repoview,
        parent_localenv.instance_repoview,
    )
    # A local project whose directory isn't itself an unfurl project (no
    # ensemble.yaml or unfurl.yaml, e.g. the std clone) resolves parent_localenv.project to the
    # project we are serving from, so its working_dir is the wrong root here.
    # UNFURL_LOCAL_PROJECTS is what _fetch_working_dir already resolved for
    # this project_id; fall back to the repo for staged/cloned projects.
    err, local_env = _make_readonly_localenv(
        _get_local_project_dir(project_id) or repo.repo.working_dir,
        deployment_path,
        parent_localenv,
        requested_format,
    )
    if err:
        return (
            create_error_response("INTERNAL_ERROR", "An internal error occurred", err),
            None,
        )
    assert local_env
    cache_entry.files_read = local_env.files_read
    if args.get("environment"):
        local_env.manifest_environment_name = args["environment"]
    elif primary_provider := args.get("implementation_requirements"):
        if primary_provider not in ("null", "undefined") and local_env.project:
            local_env.project.contexts["_export_types_placeholder"] = dict(
                connections=dict(primary_provider=dict(type=primary_provider))
            )
            local_env.manifest_environment_name = "_export_types_placeholder"
    if cache_entry:
        from .cache import ServerCacheResolver

        local_env.make_resolver = ServerCacheResolver.make_factory(cache_entry)
    gui = bool(app.config.get("UNFURL_GUI_MODE"))
    if local_env.overrides.get("format") == "service_template":
        # a bare service template: its types are all there is to export
        if cache_entry and deployment_path != DefaultNames.ServiceTemplate:
            # keyed by the blueprint default it stood in for (see
            # _make_readonly_localenv): record the service template's last commit
            cache_entry._set_commit_info(
                [os.path.join(os.path.dirname(deployment_path), DefaultNames.ServiceTemplate)]
            )
        json_summary = to_json.to_service_template(local_env, args.get("root_url"))
    elif requested_format == "environments":
        json_summary = to_json.to_environments(
            local_env,
            args.get("root_url"),
            args.get("environment"),
            include_default=gui,
        )
    elif requested_format == "blueprint":
        json_summary = to_json.to_blueprint(
            local_env,
            args.get("root_url"),
            args.get("include_all", False),
            nested=args.get("include_all", False),
        )
    elif requested_format == "deployment":
        server_host = (
            urlparse(app.config["UNFURL_CLOUD_SERVER"]).hostname if gui else None
        )
        json_summary = to_json.to_deployment(
            local_env, args.get("root_url"), server_host=server_host
        )
    else:
        assert False, requested_format
    return None, json_summary


def _fetch_working_dir(
    project_path: str, branch: str, args: dict, pull: bool
) -> Optional[str]:
    # if successful, returns the repository's working directory or None if clone failed
    if not project_path or project_path == ".":
        clone_location = current_app.config.get("UNFURL_CURRENT_WORKING_DIR") or "."
    else:
        local_dir = _get_local_project_dir(project_path)
        if local_dir:
            # developer mode: use the project we are serving from if the project_path matches
            logger.debug("exporting from local repo %s in %s", project_path, local_dir)
            clone_location = local_dir
        else:
            # otherwise clone the project if necessary
            # root of repo not necessarily unfurl project
            repo = _stage(project_path, branch, args, pull)
            if repo:
                clone_location = repo.working_dir
                if isinstance(repo, GitRepo):
                    repo.repo.__del__()
                    gc.collect()
            else:
                clone_location = None
        if not clone_location:
            return clone_location
    # XXX local: deployment_path must be in the project repo, split repos are not supported
    # we want the caching and staging infrastructure to only know about git, not unfurl projects
    # so we can't reference a file path outside of the git repository
    return clone_location


# The error codes this server reports, and the status each is sent with.
# `ERROR_STATUS_CODES` inverts it for errors raised by Flask or APIFlask rather
# than by a handler, which arrive with a status and no code of their own; where
# several codes share a status the first one listed is the one reported.
ERROR_CODES: Dict[str, int] = {
    "BAD_REQUEST": 400,
    "UNAUTHORIZED": 401,
    "FORBIDDEN": 403,
    "NOT_FOUND": 404,
    "CONFLICT": 409,
    "VALIDATION_ERROR": 422,
    "INTERNAL_ERROR": 500,
    "BAD_REPOSITORY": 500,
}
ERROR_STATUS_CODES: Dict[int, str] = {}
for _code, _status in ERROR_CODES.items():
    ERROR_STATUS_CODES.setdefault(_status, _code)


def _internal_error_details(message: str, err: Exception) -> Optional[str]:
    """``err``'s traceback, for a response. The hosted server logs it with
    ``message`` instead."""
    details = _format_exception(err)
    if _hosted():
        logger.error("%s\n%s", SensitiveFilter.sanitize_str(message), details)
        return None
    return details


def _format_exception(err: Exception) -> str:
    """``err``'s traceback without sensitive values."""
    return SensitiveFilter.sanitize_str(
        "".join(traceback.TracebackException.from_exception(err).format())
    )


def create_error_response(
    code: str, message: str, err: Optional[Exception] = None
) -> Response:
    http_code = ERROR_CODES.get(code, 400)  # default to BAD_REQUEST
    response = {"code": code, "message": SensitiveFilter.sanitize_str(message)}
    if err:
        if code == "INTERNAL_ERROR":
            details = _internal_error_details(message, err)
        else:
            details = _format_exception(err)
        if details:
            response["details"] = details
    return make_response(jsonify(response), http_code)


def create_exception_response(
    err: Optional[Exception], message: str = "An internal error occurred"
) -> Response:
    """The response for a request that failed with ``err``: ``message``, unless
    ``err`` has a response of its own."""
    if isinstance(err, ProjectCredentialsError):
        return create_error_response("UNAUTHORIZED", str(err))
    if isinstance(err, EnsembleBranchError):
        return create_error_response("BAD_REQUEST", str(err))
    return create_error_response("INTERNAL_ERROR", message, err)


def _validation_fields(detail: object) -> Optional[Dict[str, Dict[str, List[str]]]]:
    """``detail`` as per-field validation errors, or None if it isn't that shape.

    APIFlask reports a validation failure as ``{location: {field: [messages]}}``.
    An ``abort(detail=...)`` can carry anything, so the shape is checked rather
    than assumed -- raising out of an error handler would replace the error the
    client should be seeing.
    """
    if not isinstance(detail, dict):
        return None
    fields: Dict[str, Dict[str, List[str]]] = {}
    for location, errors in detail.items():
        if not isinstance(location, str) or not isinstance(errors, dict):
            return None
        by_field: Dict[str, List[str]] = {}
        for name, messages in errors.items():
            if not isinstance(name, str) or not isinstance(messages, list):
                return None
            by_field[name] = [str(message) for message in messages]
        fields[location] = by_field
    return fields


# Report the errors Flask and APIFlask raise themselves -- a validation failure,
# an `abort`, a bare HTTP exception -- in the same shape the handlers use, and
# declare that shape in the spec. Without this the server answered in APIFlask's
# own `detail`/`message` default, a second spelling alongside
# `create_error_response`'s `code`/`message` that the spec then documented for
# every error status.
_ERROR_RESPONSE_SCHEMA = ErrorResponse.model_json_schema()
app.config["HTTP_ERROR_SCHEMA"] = _ERROR_RESPONSE_SCHEMA
app.config["VALIDATION_ERROR_SCHEMA"] = _ERROR_RESPONSE_SCHEMA


@app.error_processor
def error_response(error: HTTPError) -> Response:
    # `or None` so an error carrying an empty detail (a plain 404) doesn't
    # report an empty `fields` object
    fields = _validation_fields(error.detail) or None
    details = None
    if fields is None and error.detail:
        # no declared shape for this one, so report it as text
        details = str(error.detail)
    payload = ErrorResponse(
        # `message` is only None before HTTPError.__init__ fills it in from the
        # status code, so this falls back the same way it does
        code=ERROR_STATUS_CODES.get(error.status_code, f"HTTP_{error.status_code}"),
        message=error.message or get_reason_phrase(error.status_code, "Unknown error"),
        details=details,
        fields=fields,
    )
    response = make_response(
        jsonify(payload.model_dump(exclude_none=True)), error.status_code
    )
    if error.headers:
        response.headers.extend(error.headers)
    return response


def enter_safe_mode():
    tosca.loader.FORCE_SAFE_MODE = os.getenv("UNFURL_TEST_SAFE_LOADER") or "1"


def _safe_mode() -> bool:
    return tosca.loader.get_safe_mode()


# SERVER_SOFTWARE will be set if this process is invoked by a front-end http server like apache or gunicorn
if os.getenv("SERVER_SOFTWARE"):
    enter_safe_mode()
    if _hosted():
        _isolate_git()


# Register the patch and /cloudmap endpoints (decorators on `app` run
# at import time). Must come after every name `endpoints` and `cloudmap`
# import from this module is defined — `app`, `CacheEntry`,
# `create_error_response`, `localenv_from_cache_checked`, etc.
from . import endpoints, cloudmap  # noqa: E402, F401


def _backend_port(main_port: int) -> int:
    """Python backend port: UNFURL_BACKEND_PORT env var, or main_port + 1."""
    return int(os.environ.get("UNFURL_BACKEND_PORT") or (main_port + 1))


def _find_rust_server_bin() -> Optional[str]:
    """Search for the unfurl-server binary.

    Search order:

    1. ``UNFURL_RUST_SERVER_BIN`` env var (explicit override).
    2. Cargo build output (development: ``rust/target/{debug,release}/unfurl-server``).
       Only resolves in editable installs whose `parent_dir` is the
       repo root; intentionally checked before PATH so a freshly-built
       binary always wins over a stale copy that `setuptools-rust`
       previously dropped into the venv's ``bin/``.
    3. ``PATH`` via ``shutil.which``.
    4. Alongside the installed unfurl package (distribution installs).
    """
    # 1. Explicit override (used by tests and bespoke deployments).
    override = os.environ.get("UNFURL_RUST_SERVER_BIN")
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return override

    # serve.py lives at {root}/unfurl/server/serve.py
    # two dirnames up → repo root (editable install) or site-packages parent
    server_dir = os.path.dirname(os.path.abspath(__file__))  # .../unfurl/server
    pkg_dir = os.path.dirname(server_dir)  # .../unfurl (the package)
    parent_dir = os.path.dirname(pkg_dir)  # repo root or site-packages

    # 2. Cargo build output (development: rust/target/{debug,release}/unfurl-server).
    # Prefer debug over release so that `cargo build` (without --release) is picked
    # up during development.  This is checked *before* PATH so a recent `cargo build`
    # supersedes whatever `setuptools-rust` last copied into the venv's `bin/`, which
    # is otherwise a frequent source of stale-binary surprises in dev.
    for build_type in ("debug", "release"):
        candidate = os.path.join(
            parent_dir, "rust", "target", build_type, "unfurl-server"
        )
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate

    # 3. PATH
    found = shutil.which("unfurl-server")
    if found:
        return found

    # 4. Alongside the package (wheel installs place the binary next to the package dir)
    candidate = os.path.join(parent_dir, "unfurl-server")
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate

    return None


def _use_project_cloudmap_db(local_env: Optional[LocalEnv]) -> None:
    """Without ``UNFURL_CLOUDMAP_DB_URL``, set it to the git-sync database the
    CLI keeps for ``local_env``'s cloudmap, if there is one, and
    ``UNFURL_CLOUDMAP_REPO``, if unset, to the working tree it tracks."""
    if os.environ.get("UNFURL_CLOUDMAP_DB_URL") or not local_env:
        return
    from ..cloudmap import CloudMap
    from ..cloudmap.gitsync_db import sqlite_url

    try:
        location = CloudMap.get_db_location(local_env, "cloudmap")
    except UnfurlError as e:
        logger.warning("not serving the project's cloudmap database: %s", e)
        return
    if not location or not os.path.exists(location[1]):
        return
    worktree, db_path = location
    os.environ["UNFURL_CLOUDMAP_DB_URL"] = sqlite_url(db_path)
    os.environ.setdefault("UNFURL_CLOUDMAP_REPO", worktree)
    logger.info(
        "serving the cloudmap at %s from the project's database %s",
        os.environ["UNFURL_CLOUDMAP_REPO"],
        db_path,
    )


def _start_proxy_server(host: str, port: int) -> Optional[subprocess.Popen[bytes]]:
    """Start the unfurl-server binary if available and UNFURL_RUST_SERVER != '0'."""
    if os.environ.get("UNFURL_RUST_SERVER") == "0":
        return None

    bin_path = _find_rust_server_bin()
    if not bin_path:
        if os.environ.get("UNFURL_RUST_SERVER"):
            logger.warning("UNFURL_RUST_SERVER set but unfurl-server binary not found")
        return None

    _use_project_cloudmap_db(app.config.get("UNFURL_LOCAL_ENV"))
    backend_port = _backend_port(port)
    env = os.environ.copy()
    env["UNFURL_HOST"] = host
    env["UNFURL_PORT"] = str(port)
    env["UNFURL_BACKEND_URL"] = f"http://{host}:{backend_port}"
    env.setdefault("UNFURL_PACKAGE_DIGEST", get_package_digest())
    # Hand over the origins flask-cors was actually configured with,
    # including the UNFURL_CLOUD_SERVER fallback that isn't in the
    # environment we inherited.
    serve_cors = app.config.get("UNFURL_SERVE_CORS")
    if serve_cors:
        env["UNFURL_SERVE_CORS"] = serve_cors
    # `--cloud-server` sets only the app config; the cloudmap reads resolve
    # `auth_project` against it
    cloud_server = app.config.get("UNFURL_CLOUD_SERVER")
    if cloud_server:
        env["UNFURL_CLOUD_SERVER"] = cloud_server
    # `--secret` sets only the app config; the rust server checks it on the
    # writes it queues and sends it with the batches it replays
    secret = app.config.get("UNFURL_SECRET")
    if secret:
        env["UNFURL_SERVE_SECRET"] = secret
    # Map UNFURL_LOGGING to RUST_LOG so Rust tracing picks up the same level.
    # At debug/trace, scope the verbose level to our crate and keep the
    # chatty dependencies (reqwest, hyper, tower_http, h2, want, mio) at
    # info/warn so the log isn't dominated by per-request connection +
    # framing chatter.
    if "RUST_LOG" not in env:
        level = get_console_log_level()
        noisy_quiet = (
            "reqwest=info,tower_http=info,hyper=warn,h2=warn,want=warn,mio=warn"
        )
        if level == Levels.TRACE:
            env["RUST_LOG"] = f"trace"
        elif level < Levels.INFO:
            env["RUST_LOG"] = f"info,unfurl_server=debug,{noisy_quiet}"
        elif level >= Levels.ERROR:
            env["RUST_LOG"] = "error"
        elif level == Levels.WARNING:
            env["RUST_LOG"] = "warn"
        else:
            env["RUST_LOG"] = "info"
    logger.info(
        "Starting unfurl-server on http://%s:%d (backend port: %d) with %s RUST_LOG=%s",
        host,
        port,
        backend_port,
        get_console_log_level(),
        env["RUST_LOG"],
    )
    log_file_path = env.get("UNFURL_LOGFILE")
    stderr_target = None
    log_fh = None
    if log_file_path:
        logger.debug("Redirecting unfurl-server stderr to %s", log_file_path)
        log_fh = open(log_file_path, "ab")
        stderr_target = log_fh
    else:
        logger.debug("UNFURL_LOGFILE not set, unfurl-server logs go to stderr")
    logger.debug(
        "stderr_target=%r, log_fh=%r, log_file_path=%r",
        stderr_target,
        log_fh,
        log_file_path,
    )
    logger.debug("unfurl-server binary: %s", bin_path)
    proc = subprocess.Popen([bin_path], env=env, stderr=stderr_target)
    if log_fh:
        time.sleep(0.5)
        log_fh.flush()
        if log_file_path:
            logger.debug(
                "Log file size after Popen: %d (pid=%d)",
                os.path.getsize(log_file_path),
                proc.pid,
            )
    # Attach the file handle so the caller can close it if needed.
    proc._log_fh = log_fh  # type: ignore[attr-defined]

    # Ensure the Rust subprocess is reaped when this process receives SIGTERM
    # (e.g. when the test runner calls p.terminate()).  Without this handler
    # Python exits immediately on SIGTERM without running the finally block,
    # leaving the Rust process as an orphan that holds onto the port.
    #
    # SIGINT deliberately keeps its default.  Python's raises KeyboardInterrupt,
    # which unwinds and so *does* run `serve`'s finally -- and a Ctrl-C reaches
    # the whole foreground process group, so the child gets it directly anyway.
    # Handling it here would only replace KeyboardInterrupt with SystemExit.
    #
    # That holds while SIGINT is at its default when this process starts --
    # true of anything Node spawns, of a foreground command, and of `cmd &`
    # under job control; false inside `( cmd & )`, where the subshell has no
    # job control and sets SIG_IGN on its background children.  Such a process
    # never receives SIGINT at all, and only SIGTERM stops it.
    _prev_sigterm = signal.getsignal(signal.SIGTERM)

    def _sigterm_handler(signum: int, frame: object) -> None:
        proc.terminate()  # type: ignore[union-attr]
        try:
            proc.wait(timeout=5)  # type: ignore[union-attr]
        except subprocess.TimeoutExpired:
            proc.kill()  # type: ignore[union-attr]
        signal.signal(signal.SIGTERM, _prev_sigterm)
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _sigterm_handler)
    return proc


# UNFURL_HOME="" gunicorn --log-level debug -w 4 unfurl.server:app
def serve(
    host: str,
    port: int,
    secret: str,
    clone_root: str,
    project_path,
    options: dict,
    cloud_server=None,
    gui: bool = False,
):
    """Start a simple HTTP server which will expose part of the CLI's API.

    Args:
        host (str): Which host to bind to (0.0.0.0 will allow external connections)
        port (int): Port to listen to (defaults to 8080)
        secret (str): The secret to use to authenticate requests
        clone_root (str): The root directory to clone all repositories into
        project_or_ensemble_path (str): The path of the ensemble or project to base requests on
        options (dict): Additional options to pass to the server (as passed to the unfurl CLI)
    """
    global _cache
    _cache = configure_app()
    app.config["UNFURL_SECRET"] = secret
    app.config["UNFURL_OPTIONS"] = options
    app.config["UNFURL_CLONE_ROOT"] = clone_root
    if os.getenv("UNFURL_SERVE_PATH") != project_path:
        # this happens in the unit tests
        os.environ["UNFURL_SERVE_PATH"] = project_path
    if cloud_server:
        if cloud_server[0] != "/":  # unit tests use local file paths
            server_host = urlparse(cloud_server).hostname
            if not server_host:
                logger.info(
                    'Exiting, cloud server URL "%s" is not a valid absolute URL',
                    cloud_server,
                )
                return
        app.config["UNFURL_CLOUD_SERVER"] = cloud_server
    local_env = set_current_ensemble_git_url(gui)
    app.config["UNFURL_LOCAL_ENV"] = local_env
    if local_env:
        set_local_projects(local_env, clone_root, gui)

    if gui:
        if not local_env:
            logger.error("Unable to run local ui, could not find a valid project.")
            return
        from . import gui as unfurl_gui

        unfurl_gui.create_routes(local_env)
        logger.info(
            "Serving ui for project at %s", app.config.get("UNFURL_CURRENT_GIT_URL")
        )
    else:
        current_project_id = get_current_project_id()
        if current_project_id:
            set_local_server_url = f"{urljoin(app.config['UNFURL_CLOUD_SERVER'], current_project_id)}?unfurl-server=http://{host}:{port}"
            logger.info(
                f"***Visit [bold]{set_local_server_url}[/bold] to view this local project. ***",
                extra=dict(rich=dict(markup=True)),
            )
        elif app.config.get("UNFURL_CURRENT_GIT_URL"):
            logger.warning(
                f"Serving from a local project that isn't hosted on {app.config['UNFURL_CLOUD_SERVER']}, no connection URL available."
            )
    if _hosted():
        _isolate_git()
    enter_safe_mode()

    import waitress
    from .translogger import make_filter  # type: ignore

    wlogger = logging.getLogger("waitress.queue")
    wlogger.setLevel(Levels.ERROR)  # suppress queue warning spam

    # Enable per-request profiling by setting UNFURL_PROFILE_REQUEST=<dir>.
    # Each request produces a .prof file named after the path + timestamp.
    if profile_dir := os.environ.get("UNFURL_PROFILE_REQUEST"):
        from werkzeug.middleware.profiler import ProfilerMiddleware

        os.makedirs(profile_dir, exist_ok=True)
        app.wsgi_app = ProfilerMiddleware(  # type: ignore[method-assign]
            app.wsgi_app,
            profile_dir=profile_dir,
            filename_format="{method}.{path}.{time:.0f}.{elapsed:.0f}ms.prof",
        )
        logger.info("Per-request profiling enabled; output to %s", profile_dir)
    # Optionally start the Rust proxy server in front of waitress.
    rust_proc = None
    try:
        if app.config["CACHE_TYPE"] == "RedisCache":
            rust_proc = _start_proxy_server(host, port)

        # When the Rust proxy is running with a cloudmap-sync DB, that
        # process owns the authoritative cloudmap and Python read paths
        # (``get_cloudmap_view`` in cache.py) should hit it over HTTP
        # instead of loading ``cloudmap.yaml`` from a local clone.
        if (
            rust_proc
            and os.environ.get("UNFURL_CLOUDMAP_REPO")
            and os.environ.get("UNFURL_CLOUDMAP_DB_URL")
            and not app.config.get("UNFURL_LOCAL_CLOUDMAP_URL")
        ):
            proxy_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
            app.config["UNFURL_LOCAL_CLOUDMAP_URL"] = f"http://{proxy_host}:{port}"

        # Start single-threaded WSGI server
        waitress.serve(
            make_filter(
                app,
                logger_name="http",
                logging_level=Levels.VERBOSE,
            ),
            host=host,
            port=_backend_port(port) if rust_proc else port,
            threads=1,
            ident="unfurl",
        )
    finally:
        if rust_proc:
            rust_proc.terminate()
            rust_proc.wait()

    # gunicorn  , "-b", "0.0.0.0:5000", "unfurl.server:app"
    # from gunicorn.app.wsgiapp import WSGIApplication
    # WSGIApplication().run()
