# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""
HTTP endpoints for unfurl server.
"""

import contextlib
import gc
import json
import os
import re
from urllib.parse import urlparse
from base64 import b64decode
import functools
from typing import (
    Any,
    Callable,
    Collection,
    ContextManager,
    Dict,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
    Union,
    cast,
)

import git
from ansible.parsing.vault import VaultLib
from flask import Response, current_app, g, jsonify, make_response, request
from flask.typing import ResponseReturnValue

from toscaparser.elements.entity_type import Namespace
from toscaparser.relationship_template import RelationshipTemplate
from .. import DefaultNames, init
from ..graphql import (
    GraphqlObject,
    GraphqlObjectsByName,
    ImportDef,
    get_local_type,
)
from ..localenv import LocalEnv, Project
from ..logs import getLogger, sensitive
from ..manifest import relabel_dict
from ..merge import lookup_path, merges_as_tosca
from ..packages import PackageSpec, get_package_from_url
from ..delete_ensemble import (
    DeleteRefused,
    EnsembleDeletion,
    check_worktree,
    remove_checkout,
    remove_untracked,
    tag_branch,
)
from ..projectpaths import Folders
from ..repo import (
    GitRepo,
    Repo,
    normalize_git_url_hard,
    sanitize_url,
    split_git_url,
)
from ..to_json import get_typedef
from ..util import UnfurlError, assert_not_none, unique_name
from ..yamlmanifest import YamlManifest

from . import ensemble_branches
from .job_commits import BranchMoved, only_jobs_changed, rebase_on_jobs
from .redacted import Encrypter, RedactedValueError, has_redacted, restore_redacted
from .schemas import (
    BatchPatchBody,
    EventsQuery,
    PATCH_RESPONSES,
    PatchEnsembleBody,
    PatchEnvironmentBody,
    PatchResponse,
    ProjectAuthQuery,
    QueueStateQuery,
    QueueStateResult,
    QueuedWriteEvent,
)

# Imported from .serve at the bottom of this file; serve.py imports
# this module last so all of these names are bound by the time we
# resolve them.
from .serve import (
    CacheEntry,
    PROJECT_CHANGED,
    UNFURL_SERVER_DEBUG_PATCH,
    _get_filepath,
    _get_project_repo,
    _get_project_repo_dir,
    _hosted,
    _ensemble_outside_error,
    _outside_error,
    set_request_credentials,
    localenv_from_cache_checked,
    app,
    create_error_response,
    create_exception_response,
    ensure_local_config,
    find_ensemble_branch_error,
    get_cache,
    get_project_id_or_abort,
    git_lock,
    queue_key_ttl,
    set_branch_head,
    delete_branch_head,
    refresh_current_localenv,
)

logger = getLogger("unfurl.server")


_EVENT_STREAM_RESPONSE: Dict[
    Union[int, str], Dict[str, Union[str, Dict[str, Dict[str, Any]]]]
] = {
    200: {
        # Plain prose, no backticks or braces: this becomes a doc comment
        # in the generated unfurl_types.rs, and rustdoc compiles anything
        # it reads as a code block.
        "description": (
            "Stream of data frames, one per watched write as it settles, "
            "ending with a terminal frame whose status is done. "
            "Declared without a schema deliberately: OpenAPI 3.1 has no "
            "way to say a stream of these, since a response schema "
            "describes the whole body, and oas3-gen generates an "
            "EventStream wrapper for a typed text/event-stream that does "
            "not compile. The frame shape is QueuedWriteEvent in "
            "schemas.py. OpenAPI 3.2 added event streaming and would let "
            "this be declared properly."
        ),
        "content": {"text/event-stream": {}},
    }
}


@app.get("/events")
@app.doc(
    summary="Stream a queued write's outcome",
    description=(
        "One ``data:`` frame per watched write as it settles, ending with "
        "``{\"status\": \"done\"}``. The client must close the stream on "
        "that frame: `EventSource` reopens one that merely ends.\n\n"
        "The body is a stream of ``QueuedWriteEvent``, which OpenAPI 3.1 "
        "cannot express -- the schema below describes one frame, not the "
        "body.\n\n"
        "Served by the rust proxy when a write queue is configured. This "
        "backend has no queue, so nothing is ever pending and it sends "
        "``done`` at once."
    ),
    tags=["Project"],
    responses=_EVENT_STREAM_RESPONSE,
)
@app.input(EventsQuery, location="query", arg_name="query")
def get_events(query: EventsQuery) -> ResponseReturnValue:
    # Terminal frame only: with no queue there is nothing to wait on, and
    # a client that stayed open would wait out its own timeout instead.
    return Response(
        f"data: {json.dumps({'status': 'done'})}\n\n",
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/queue_state")
@app.doc(
    summary="Write queue state for a branch",
    description=(
        "Report each base commit with writes queued against it, so a "
        "client can tell whether the queueid it holds is still current "
        "without paying for an export.\n\n"
        "Served by the rust proxy when a write queue is configured. This "
        "backend has no queue, so it answers with no commits -- which is "
        "the truthful answer here, not a stub: without a queue no write "
        "is ever pending."
    ),
    tags=["Project"],
)
@app.input(QueueStateQuery, location="query", arg_name="query")
@app.output(QueueStateResult, description="Queued writes by base commit")
def get_queue_state(query: QueueStateQuery) -> ResponseReturnValue:
    return {"branch": query.branch, "commits": {}}


# ---------------------------------------------------------------------------
# Patch endpoints
# ---------------------------------------------------------------------------


def _get_author(request) -> Optional[str]:
    """The git author for commits made while handling ``request``.

    Clients that authenticate the end user themselves can identify them with the
    ``X-Unfurl-User`` header (``"Name <email>"``, a bare name, or a bare email address)
    so the commit is attributed to them instead of to the server's git identity.
    In a batch, it's the author of the request being applied, which the Rust
    server recorded from that request's header when it queued it.
    """
    if "batch_author" in g:
        return g.batch_author
    return request.headers.get("X-Unfurl-User")


def _get_body(request) -> dict:
    body = request.json
    if request.headers.get("X-Git-Credentials"):
        body["username"], body["private_token"] = (
            b64decode(request.headers["X-Git-Credentials"]).decode().split(":", 1)
        )
    return body


def _branch_from_body(body: dict) -> Tuple[Optional[Response], str]:
    """The branch a write applies to, or an error response if it named none.

    A write has to say where it goes. Defaulting to `main` meant a request that
    left `branch` out -- or sent it empty -- committed to whatever `main` is,
    which needn't be the branch the client read: `GET /export` resolves an
    unnamed branch from the remote's advertised default and reports it back, so
    the two can legitimately differ. Rejecting is safe for real clients: the GUI
    already refuses to build a write without a branch, and the Rust proxy
    rejects one before queueing it.
    """
    branch = (body.get("branch") or "").strip()
    if not branch:
        return create_error_response(
            "BAD_REQUEST", "'branch' is required and cannot be empty"
        ), ""
    return None, branch


def _project_branch_from_body(body: dict) -> str:
    """The project's branch, if the write is to an ensemble on its own ``branch``."""
    branch = (body.get("project_branch") or "").strip()
    return "" if branch == (body.get("branch") or "").strip() else branch


def _batch_project_branch(
    body: dict, batch_requests: List[dict]
) -> Tuple[Optional[Response], str]:
    """The project's branch, if the batch is for an ensemble on its own branch, or an
    error response if its requests aren't all for that ensemble."""
    # the Rust server's envelope has only what it partitions by
    named = {
        (_project_branch_from_body(req), req.get("deployment_path") or "")
        for req in batch_requests
        if _project_branch_from_body(req)
    }
    if not named:
        return None, ""
    if len(named) > 1 or not all(map(_project_branch_from_body, batch_requests)):
        return create_error_response(
            "BAD_REQUEST",
            f'The branch "{body["branch"]}" can only have writes to its ensemble',
        ), ""
    return None, named.pop()[0]


def _refuse_project_branch(body: dict) -> Optional[Response]:
    if _project_branch_from_body(body):
        return create_error_response(
            "BAD_REQUEST", "only /update_ensemble writes to an ensemble's own branch"
        )
    return None


def _get_ensemble_for_write(
    project_id: str, body: dict, deployment_path: str
) -> Tuple[Optional[Response], Optional[GitRepo]]:
    """The checkout of the ensemble ``body`` writes to on its own branch, pulled if it
    lacks the write's commit, or an error response."""
    entry = CacheEntry(
        project_id,
        body["branch"],
        _get_filepath("deployment", deployment_path),
        "deployment",
        args=body,
        project_branch=_project_branch_from_body(body),
    )
    commit = (body.get("latest_commit") or "").removesuffix("-dirty")
    try:
        if commit:
            _, repo = entry._pull_if_missing_commit(commit, 0)
        else:
            repo = entry.pull(
                assert_not_none(get_cache()), app.config["CACHE_DEFAULT_PULL_TIMEOUT"]
            )
    except Exception as err:
        logger.warning("can't get the ensemble in %s", deployment_path, exc_info=True)
        return create_exception_response(entry._pull_error(err)), None
    assert isinstance(repo, GitRepo)
    return None, repo


def _has_moved(repo: GitRepo, latest_commit: str) -> bool:
    commit = latest_commit.removesuffix("-dirty")
    return bool(commit) and repo.revision != commit


def _holds_checkout_lock(
    view: Callable[..., ResponseReturnValue],
) -> Callable[..., ResponseReturnValue]:
    """Run the write ``view`` holding the git lock on the checkout it writes to."""

    @functools.wraps(view)
    def locked(*args, **kwargs) -> ResponseReturnValue:
        body = _get_body(request)
        branch_err, branch = _branch_from_body(body)
        if branch_err:
            return view(*args, **kwargs)  # which refuses it
        project_branch = _project_branch_from_body(body)
        if not project_branch and body.get("requests"):
            project_branch = _project_branch_from_body(body["requests"][0])
        # an ensemble on its own branch is checked out in the project's clone
        checkout = _get_project_repo_dir(
            get_project_id_or_abort(request), project_branch or branch, body
        )
        # a pull would otherwise move HEAD between the base commit check
        # and the push
        with git_lock(get_cache(), checkout):
            return view(*args, **kwargs)

    return locked


def _is_error_response(result: ResponseReturnValue) -> bool:
    """Whether a `_patch_*` helper reported failure rather than a patch result.

    Both outcomes are Flask responses, so the type alone doesn't say: a tuple is
    always an error, and a `Response` is one when its status says so. Testing
    only for a tuple let `create_provider` and `batch_patch` continue after a
    failed patch and report success to the client.
    """
    if isinstance(result, tuple):
        return True
    return isinstance(result, Response) and result.status_code >= 400


@app.post("/delete_deployment")
@app.doc(
    summary="Delete a deployment",
    tags=["Project"],
    responses=PATCH_RESPONSES,
)
@app.input(ProjectAuthQuery, location="query", arg_name="query")
@app.input(PatchEnvironmentBody, location="json", arg_name="body_schema")
@app.output(PatchResponse)
@_holds_checkout_lock
def delete_deployment(
    query: ProjectAuthQuery, body_schema: PatchEnvironmentBody
) -> ResponseReturnValue:
    body = _get_body(request)
    return _patch_environment(body, get_project_id_or_abort(request))


@app.post("/update_environment")
@app.doc(
    summary="Update a deployment environment",
    tags=["Project"],
    responses=PATCH_RESPONSES,
)
@app.input(ProjectAuthQuery, location="query", arg_name="query")
@app.input(PatchEnvironmentBody, location="json", arg_name="body_schema")
@app.output(PatchResponse)
@_holds_checkout_lock
def update_environment(
    query: ProjectAuthQuery, body_schema: PatchEnvironmentBody
) -> ResponseReturnValue:
    body = _get_body(request)
    return _patch_environment(body, get_project_id_or_abort(request))


@app.post("/delete_environment")
@app.doc(
    summary="Delete a deployment environment",
    tags=["Project"],
    responses=PATCH_RESPONSES,
)
@app.input(ProjectAuthQuery, location="query", arg_name="query")
@app.input(PatchEnvironmentBody, location="json", arg_name="body_schema")
@app.output(PatchResponse)
@_holds_checkout_lock
def delete_environment(
    query: ProjectAuthQuery, body_schema: PatchEnvironmentBody
) -> ResponseReturnValue:
    body = _get_body(request)
    return _patch_environment(body, get_project_id_or_abort(request))


@app.post("/create_provider")
@app.doc(
    summary="Create a cloud provider and its associated ensemble",
    tags=["Project"],
    responses=PATCH_RESPONSES,
)
@app.input(ProjectAuthQuery, location="query", arg_name="query")
@app.input(PatchEnsembleBody, location="json", arg_name="body_schema")
@app.output(PatchResponse)
@_holds_checkout_lock
def create_provider(
    query: ProjectAuthQuery, body_schema: PatchEnsembleBody
) -> ResponseReturnValue:
    body = _get_body(request)
    project_id = get_project_id_or_abort(request)
    latest_commit = body.get("latest_commit") or ""
    branch_err, branch = _branch_from_body(body)
    if branch_err:
        return branch_err
    err, readonly_localEnv = localenv_from_cache_checked(
        assert_not_none(get_cache()),
        project_id,
        branch,
        "",
        latest_commit,
        body,
    )
    if err:
        return err
    # Reuse the readonly localenv across both helpers by passing it as
    # `batched=`.  That also suppresses each helper's per-commit push;
    # we issue a single push at the end so the client's resulting
    # commit is visible upstream.
    env_result = _patch_environment(body, project_id, readonly_localEnv)
    if _is_error_response(env_result):
        return env_result
    ensemble_result = _patch_ensemble(body, True, project_id, readonly_localEnv)
    if _is_error_response(ensemble_result):
        return ensemble_result
    assert readonly_localEnv and readonly_localEnv.project
    repo = readonly_localEnv.project.project_repoview.gitrepo
    assert repo
    if not app.config.get("UNFURL_GUI_MODE"):
        username = cast(str, body.get("username"))
        password = cast(str, body.get("private_token", body.get("password")))
        push_err = _push_changes(
            repo, username, password, latest_commit, project_id, branch
        )
        if push_err:
            return push_err
    return ensemble_result


def _update_imports(current: List[ImportDef], new: List[ImportDef]) -> List[ImportDef]:
    current.extend(new)
    return current


def _package_url(url: str, package_specs: List[PackageSpec]) -> str:
    """``url`` as the package rules resolve it, normalized for comparing."""
    package = get_package_from_url(url)
    if package:
        PackageSpec.update_package(package_specs, package)
        if not package.url:
            package.set_url_from_package_id()
        url = package.url
    return normalize_git_url_hard(url)


def _apply_imports(
    template: dict,
    patch: List[ImportDef],
    repo_url: str,
    root_file_path: str,
    skip_prefixes: List[str],
    package_specs: List[PackageSpec],
    repositories: Optional[Dict[str, Any]] = None,
) -> Optional[Response]:
    # use _sourceinfo to patch imports and repositories
    # imports:
    #   - file, repository, prefix
    # repositories:
    #     repo_name: url
    for source_info in patch:
        file = source_info["file"]
        if os.path.isabs(file) or os.path.normpath(file).startswith(".."):
            # the loader refuses it, so every load of the template would fail
            return create_error_response(
                "BAD_REQUEST", f'import "{file}" must be a path inside its repository'
            )
    imports: List[dict] = []
    if not repositories:
        repositories = template.get("repositories") or {}
    for source_info in patch:
        patch_repositories = template.setdefault("repositories", {})
        repository = source_info.get("repository")
        root = source_info.get("url")
        prefix = source_info.get("prefix")
        file = source_info["file"]
        _import = dict(file=file)
        if prefix:
            _import["namespace_prefix"] = prefix
        # an export reports urls as the package rules rewrote them
        norm_root = _package_url(root, package_specs) if root else ""
        if repository:
            if repository != "unfurl" and root:
                for name, tpl in repositories.items():
                    # sometime the client sends reposities with the package id as its name and no "url" key
                    url = tpl.get("url") or name
                    if url and _package_url(url, package_specs) == norm_root:
                        repository = name
                        break
                else:
                    # don't use an existing name because the urls won't match
                    repository = unique_name(repository, repositories)
                    logger.debug("adding repository '%s': %s", repository, root)
                    patch_repositories[repository] = repositories[repository] = dict(
                        url=root
                    )
            if repository:
                _import["repository"] = repository
        else:
            if root and norm_root != _package_url(repo_url, package_specs):
                # sometime the client sends reposities with the package id as its name and no "url" key
                for name, tpl in repositories.items():
                    url = tpl.get("url") or name
                    if url and _package_url(url, package_specs) == norm_root:
                        repository = name
                        break
                else:
                    # no repository declared
                    repository = Repo.get_path_for_git_repo(root, name_only=True)
                    repository = unique_name(repository, repositories)
                    logger.debug(
                        "adding generated repository '%s': %s", repository, root
                    )
                    patch_repositories[repository] = repositories[repository] = dict(
                        url=root
                    )
                if repository:
                    _import["repository"] = repository
            else:
                if file == root_file_path:
                    # type defined in the root template, no need to import
                    continue
        imports.append(_import)
    _add_imports(imports, template, repositories, skip_prefixes)
    return None


def _add_imports(
    imports: List[dict], template: dict, repositories: dict, skip_prefixes: List[str]
):
    for i in imports:
        logger.trace("checking for import %s", i)
        for existing in template.setdefault("imports", []):
            # add imports if missing
            if i["file"] == existing["file"]:
                if i.get("namespace_prefix") in skip_prefixes:
                    continue  # don't match environment imports
                if i.get("namespace_prefix") == existing.get("namespace_prefix"):
                    existing_repository = existing.get("repository")
                    if "repository" in i:
                        if "repository" in existing:
                            if i["repository"] == "unfurl":
                                break
                            if (
                                repositories[i["repository"]]["url"]
                                == repositories[existing["repository"]]["url"]
                            ):
                                break
                    elif not existing_repository:
                        break  # match
        else:
            logger.debug("added import %s", i)
            template["imports"].append(i)


def _patch_deployment_blueprint(
    patch: dict, manifest: "YamlManifest", deleted: bool, encrypter: Encrypter
) -> List[ImportDef]:
    deployment_blueprint = patch["name"]
    doc = manifest.manifest.config
    assert doc
    deployment_blueprints = doc.setdefault("spec", {}).setdefault(
        "deployment_blueprints", {}
    )
    imports: List[ImportDef] = []
    current = deployment_blueprints.setdefault(deployment_blueprint, {})
    if deleted:
        del deployment_blueprints[deployment_blueprint]
    else:
        keys = [
            "title",
            "cloud",
            "description",
            "primary",
            "source",
            "branch",
        ]
        for key, prop in patch.items():
            if key in keys:
                current[key] = prop
            elif key == "ResourceTemplate":
                # assume the patch has the complete set and replace the current set
                old_node_templates = current.get("resource_templates", {})
                new_node_templates = {}
                assert manifest.tosca and manifest.tosca.topology
                namespace = manifest.tosca.topology.topology_template.custom_defs
                for name, val in prop.items():
                    tpl = old_node_templates.get(name, {})
                    _update_imports(
                        imports,
                        _patch_node_template(
                            val,
                            tpl,
                            namespace,
                            encrypter=encrypter,
                            removable_requirements=_get_removable_requirements(
                                manifest,
                                tpl,
                                "spec",
                                "deployment_blueprints",
                                deployment_blueprint,
                                "resource_templates",
                                name,
                            ),
                        ),
                    )
                    new_node_templates[name] = tpl
                current["resource_templates"] = new_node_templates
    return imports


REMOVED = {"+%": "whiteout"}


def _make_requirement(dependency) -> dict:
    req = dict(node=dependency.get("match"))
    if "constraint" in dependency and "visibility" in dependency["constraint"]:
        req["metadata"] = dict(visibility=dependency["constraint"]["visibility"])
    return req


def _get_removable_requirements(
    manifest: YamlManifest, tpl: dict, *path: str
) -> List[str]:
    """
    The names of the blueprint's requirements for ``tpl``, the template at ``path``,
    that are removed if a client saves the template without them.
    """
    config = manifest.manifest
    service_template = ("spec", "service_template")
    if not any(
        key.startswith("+") and merges_as_tosca(value)
        for doc in (config.config, lookup_path(config.config, service_template))
        for key, value in (doc or {}).items()
    ):
        return []

    def get_requirements(template: Optional[dict]) -> Dict[str, object]:
        requirements = (template or {}).get("requirements") or []
        return {name: value for req in requirements for name, value in req.items()}

    blueprint = lookup_path(config.expand_includes((), service_template), path)
    loaded = get_requirements(lookup_path(config.expanded, path))
    saved = get_requirements(tpl)
    assert manifest.tosca and manifest.tosca.topology
    namespace = manifest.tosca.topology.topology_template.custom_defs
    return [
        name
        for name in get_requirements(blueprint)
        if saved.get(name) == REMOVED or _has_target(loaded.get(name), namespace)
    ]


def _has_target(requirement: object, namespace: Optional[Namespace]) -> bool:
    """False if ``requirement`` is exported without a match."""
    if isinstance(requirement, dict):
        if RelationshipTemplate._is_default_connection(requirement):
            return False
        requirement = requirement.get("node")
    return isinstance(requirement, str) and not get_typedef(
        requirement, namespace or {}
    )


def _get_properties(environment: dict, section: str, name: str) -> dict:
    tpl = (environment.get(section) or {}).get(name)
    properties = tpl.get("properties") if isinstance(tpl, dict) else None
    return properties if isinstance(properties, dict) else {}


def _find_redacted_property(patch: list) -> str:
    """A description of the first property in an ensemble's patch whose value is redacted."""
    for patch_inner in patch:
        templates = [patch_inner]
        if patch_inner.get("__typename") == "DeploymentTemplate":
            templates = list((patch_inner.get("ResourceTemplate") or {}).values())
        for tpl in templates:
            for prop in tpl.get("properties") or []:
                if has_redacted(prop["value"]):
                    return f'property "{prop["name"]}" of "{tpl.get("name")}"'
    return ""


def _patch_node_template(
    patch: dict,
    tpl: dict,
    namespace: Optional[Namespace],
    prefix="",
    inherited: Optional[dict] = None,
    encrypter: Optional[Encrypter] = None,
    removable_requirements: Sequence[str] = (),
) -> List[ImportDef]:
    """
    Update ``tpl``. ``inherited`` has the properties that other files set on it.
    ``removable_requirements`` has the names of the requirements to remove if ``patch`` leaves them out.
    """
    imports: List[ImportDef] = []
    title = None
    for key, value in patch.items():
        if key == "type":
            # type's value will be a global name
            src_import_def = cast(Optional[ImportDef], patch.get("_sourceinfo"))
            if src_import_def and prefix:
                src_import_def["prefix"] = prefix
            local, import_def = get_local_type(namespace, value, src_import_def)
            if import_def:
                imports.append(import_def)
            tpl[key] = local
        elif key in ["directives", "imported"]:
            tpl[key] = value
        elif key == "title":
            if value != patch["name"]:
                title = value
        elif key == "metadata":
            tpl.setdefault("metadata", {}).update(value)
        elif key == "properties":
            props = tpl.setdefault("properties", {})
            assert isinstance(props, dict), f"bad props {props} in {tpl}"
            assert isinstance(value, list), (
                f"bad patch value {value} for {key} in {patch}"
            )
            for prop in value:
                assert isinstance(prop, dict), (
                    f"bad {prop} in {value} for {key} in {patch}"
                )
                if prop["value"] == {"__deleted": True}:
                    props.pop(prop["name"], None)
                else:
                    name = prop["name"]
                    is_redacted = prop["value"] == sensitive.redacted_str
                    if is_redacted and name not in props and name in (inherited or {}):
                        continue
                    saved = {"saved": props[name]} if name in props else {}
                    try:
                        props[name] = restore_redacted(prop["value"], **saved)
                    except RedactedValueError as e:
                        raise RedactedValueError(
                            f'Can\'t save property "{name}" of "{patch.get("name")}": its secret value '
                            f"was hidden, and {e}. Enter the value again."
                        ) from e
                    if encrypter and saved:
                        try:
                            props[name] = encrypter.encrypt_changed(
                                props[name], saved["saved"]
                            )
                        except RedactedValueError as e:
                            raise RedactedValueError(
                                f'Can\'t save property "{name}" of "{patch.get("name")}": '
                                f"its saved value is encrypted, and {e}."
                            ) from e
        elif key == "dependencies":
            requirements = [
                {dependency["name"]: _make_requirement(dependency)}
                for dependency in value
                if "match" in dependency
            ]
            saved_names = {name for req in requirements for name in req}
            requirements.extend(
                {name: dict(REMOVED)}
                for name in removable_requirements
                if name not in saved_names
            )
            if requirements or "requirements" in tpl:
                tpl["requirements"] = requirements
    if title:  # give "title" priority over "metadata/title"
        tpl.setdefault("metadata", {})["title"] = title
    return imports


@app.post("/delete_ensemble")
@app.doc(
    summary="Delete a deployment and its ensemble's files",
    tags=["Project"],
    responses=PATCH_RESPONSES,
)
@app.input(ProjectAuthQuery, location="query", arg_name="query")
@app.input(PatchEnvironmentBody, location="json", arg_name="body_schema")
@app.output(PatchResponse)
@_holds_checkout_lock
def delete_ensemble(
    query: ProjectAuthQuery, body_schema: PatchEnvironmentBody
) -> ResponseReturnValue:
    body = _get_body(request)
    return _patch_environment(body, get_project_id_or_abort(request), delete_files=True)


@app.post("/update_ensemble")
@app.doc(
    summary="Update an existing ensemble",
    tags=["Project"],
    responses=PATCH_RESPONSES,
)
@app.input(ProjectAuthQuery, location="query", arg_name="query")
@app.input(PatchEnsembleBody, location="json", arg_name="body_schema")
@app.output(PatchResponse)
@_holds_checkout_lock
def update_ensemble(
    query: ProjectAuthQuery, body_schema: PatchEnsembleBody
) -> ResponseReturnValue:
    body = _get_body(request)
    return _patch_ensemble(body, False, get_project_id_or_abort(request))


@app.post("/create_ensemble")
@app.doc(
    summary="Create a new ensemble",
    tags=["Project"],
    responses=PATCH_RESPONSES,
)
@app.input(ProjectAuthQuery, location="query", arg_name="query")
@app.input(PatchEnsembleBody, location="json", arg_name="body_schema")
@app.output(PatchResponse)
@_holds_checkout_lock
def create_ensemble(
    query: ProjectAuthQuery, body_schema: PatchEnsembleBody
) -> ResponseReturnValue:
    body = _get_body(request)
    project_id = get_project_id_or_abort(request)
    if body.get("ensemble_branch"):
        # a batch undoes what it created if it fails
        create = {**body, "endpoint": "create_ensemble"}
        return _batch_patch(body, [create], project_id)
    return _patch_ensemble(body, True, project_id)


def _update_queue_key(
    project_id: str, branch: str, latest_commit: str, new_commit: str, queueid: int
) -> None:
    """Update the Redis queue key after batch_patch commits.

    Sets ``{CACHE_KEY_PREFIX}queue:{project_id}:{branch}:{latest_commit}`` to
    ``"{new_commit},{queueid}"`` so subsequent ``inc_queueid`` calls
    (in the rust proxy) redirect clients to the new commit.

    A batch that commits nothing writes ``latest_commit`` as the new
    commit, as the client named it: ``<sha>-dirty`` too. Don't skip that
    write: the proxy reads the self-reference as "batch finished, HEAD
    unchanged" (INC_QUEUEID_SCRIPT restarts the queue, readers proceed at
    ``latest_commit``), whereas leaving the plain integer behind strands
    both at a queueid no one can advance.

    Writes via the raw redis client rather than ``cache.set`` so the
    value lands as a plain UTF-8 string. Flask-Caching would pickle it,
    which the rust proxy's ``check_export_queue`` / ``inc_queueid`` Lua
    can't decode as a string.
    """
    cache = get_cache()
    assert cache
    prefix = app.config.get("CACHE_KEY_PREFIX", "")
    # The branch is in the key because a batch is partitioned by
    # (latest_commit, branch): two branches off one commit each commit
    # their own, and sharing a key would have the second overwrite the
    # first. Must match `Config::queue_entry_key` in the rust proxy.
    queue_key = f"{prefix}queue:{project_id}:{branch}:{latest_commit}"
    # the proxy compares the recorded commit to the key's own string
    unchanged = new_commit == latest_commit.removesuffix("-dirty")
    value = f"{latest_commit if unchanged else new_commit},{queueid}"
    backend = getattr(cache, "cache", None)
    redis_client = backend and getattr(backend, "_write_client", None)
    if redis_client is None:
        cache.set(queue_key, value)
        return
    # Expire it, or a project accumulates one key per commit ever written
    # against it.
    ttl = queue_key_ttl()
    try:
        if ttl > 0:
            redis_client.set(queue_key, value, ex=ttl)
        else:
            redis_client.set(queue_key, value)
        logger.debug("updated queue key %s = %s (ttl=%s)", queue_key, value, ttl)
    except Exception as exc:
        logger.error("failed to update queue key %s: %s", queue_key, exc)
    # The branch's head is the only key a client with nothing queued can
    # watch: the per-commit key above is addressable only by someone who
    # already knows the base commit a write was made against.
    set_branch_head(project_id, branch, new_commit)


@app.post("/batch_patch")
@app.doc(
    summary="Apply a batch of write requests",
    description=(
        "Used by the Rust proxy to forward a batch of write requests that "
        "share the same branch and latest_commit.  Each request in the "
        "``requests`` list is applied in order; a single push is performed "
        "at the end."
    ),
    tags=["Project"],
    responses=PATCH_RESPONSES,
)
@app.input(ProjectAuthQuery, location="query", arg_name="query")
@app.input(BatchPatchBody, location="json", arg_name="body_schema")
@app.output(PatchResponse)
@_holds_checkout_lock
def batch_patch(
    query: ProjectAuthQuery, body_schema: "BatchPatchBody"
) -> ResponseReturnValue:
    body = _get_body(request)
    return _batch_patch(
        body, body.get("requests", []), get_project_id_or_abort(request)
    )


def _batch_patch(
    body: dict, batch_requests: List[dict], project_id: str
) -> ResponseReturnValue:
    latest_commit = body.get("latest_commit") or ""
    branch_err, branch = _branch_from_body(body)
    if branch_err:
        return _mark_rolled_back(branch_err)
    # Check every request before applying any: each carries the body it was
    # queued with, and a batch that failed part way through would leave the
    # earlier requests committed with no way for the client to learn which.
    for req in batch_requests:
        branch_err, _ = _branch_from_body(req)
        if branch_err:
            return _mark_rolled_back(branch_err)
    logger.info(
        "batch_patch: project=%s branch=%s requests=%d",
        project_id,
        branch,
        len(batch_requests),
    )
    err, project_branch = _batch_project_branch(body, batch_requests)
    if err:
        return _mark_rolled_back(err)
    if project_branch:
        return _batch_patch_ensemble(
            body, batch_requests, project_id, project_branch, latest_commit
        )
    err, readonly_localEnv = localenv_from_cache_checked(
        assert_not_none(get_cache()),
        project_id,
        branch,
        "",
        latest_commit,
        body,
    )
    if (
        isinstance(err, Response)
        and err.status_code == 409
        and readonly_localEnv
        and readonly_localEnv.project
        and not app.config.get("UNFURL_GUI_MODE")
    ):
        project = readonly_localEnv.project
        moved_repo = project.project_repoview.gitrepo
        assert moved_repo
        head = moved_repo.revision
        deleting = _deleted_deployments(batch_requests)
        root = project.projectRoot
        if only_jobs_changed(moved_repo, root, latest_commit, head, deleting):
            logger.info("applying batch for %s on %s", latest_commit, head)
            err, readonly_localEnv = localenv_from_cache_checked(
                assert_not_none(get_cache()), project_id, branch, "", head, body
            )
        else:
            err = _moved_error(moved_repo, root, latest_commit, head, deleting)
    if err:
        return _mark_rolled_back(err)
    assert readonly_localEnv and readonly_localEnv.project
    # Get the repo via the same parent-aware fresh LocalEnv that
    # `_patch_environment` uses internally, so projects with a separate
    # ensemble subrepo report the *parent* project's HEAD here (which is
    # where individual patches actually committed) rather than the
    # cached LocalEnv's ensemble-subrepo HEAD.
    #
    # Acquired before anything is applied because the rollback below
    # needs it, and `repo.revision` needs to be read before the first
    # patch commits over it.
    home_dir = app.config.get("UNFURL_CURRENT_WORKING_DIR") or current_app.config[
        "UNFURL_OPTIONS"
    ].get("home")
    parent_localEnv = LocalEnv(
        readonly_localEnv.project.projectRoot,
        home_dir,
        parent=readonly_localEnv,
        can_be_empty=True,
        overrides=dict(safe_mode=True),
    )
    assert parent_localEnv.project
    repo = parent_localEnv.project.project_repoview.gitrepo
    assert repo
    return _run_batch(
        body,
        batch_requests,
        project_id,
        readonly_localEnv,
        repo,
        readonly_localEnv.project.projectRoot,
    )


def _batch_patch_ensemble(
    body: dict,
    batch_requests: List[dict],
    project_id: str,
    project_branch: str,
    latest_commit: str,
) -> ResponseReturnValue:
    """Apply a batch of saves of an ensemble that is on its own branch."""
    path = batch_requests[0].get("deployment_path") or ""
    err, repo = _get_ensemble_for_write(
        project_id, {**body, "project_branch": project_branch}, path
    )
    if err:
        return _mark_rolled_back(err)
    assert repo
    # before the check, as it can pull the ensemble too
    err, project_localenv = _get_project_localenv(project_id, project_branch, body)
    if err:
        return _mark_rolled_back(err)
    assert project_localenv
    if _has_moved(repo, latest_commit):
        head = repo.revision
        if app.config.get("UNFURL_GUI_MODE") or not only_jobs_changed(
            repo, repo.working_dir, latest_commit, head, []
        ):
            return _mark_rolled_back(
                create_error_response("CONFLICT", PROJECT_CHANGED)
            )
        logger.info("applying batch for %s on %s", latest_commit, head)
    return _run_batch(
        body, batch_requests, project_id, project_localenv, repo, repo.working_dir
    )


def _get_project_localenv(
    project_id: str, project_branch: str, body: dict
) -> Tuple[Optional[Response], Optional[LocalEnv]]:
    """The project of an ensemble on its own branch."""
    return localenv_from_cache_checked(
        assert_not_none(get_cache()),
        project_id,
        project_branch,
        DefaultNames.LocalConfig,
        "",  # the write's commit isn't on this branch
        body,
    )


def _run_batch(
    body: dict,
    batch_requests: List[dict],
    project_id: str,
    readonly_localEnv: LocalEnv,
    repo: GitRepo,
    root: str,
) -> ResponseReturnValue:
    """Apply and push a batch, or roll it all back.

    ``root`` is the folder in ``repo`` with the ``unfurl.yaml`` that lists its ensembles.
    """
    start_revision = repo.revision
    # Read before anything is applied: uncommitted work already here isn't
    # this batch's to discard. A patch that finds the repo dirty writes to
    # disk without committing (the `was_dirty` branch in
    # `_patch_environment`) and `/export` serves that state, so a rollback
    # would destroy what the user can already see.
    started_dirty = repo.is_dirty()
    new_branches: List[str] = []
    g.new_branches = new_branches  # the requests add to it
    g.deleted_branches = []  # and to this

    try:
        result = _apply_batch_requests(
            body,
            batch_requests,
            project_id,
            readonly_localEnv,
            repo,
            start_revision,
            root,
        )
    except BranchMoved as moved:
        # not start_revision: a read that finds the fetched commit in the
        # clone doesn't pull, so it has to be checked out
        _rollback_batch(repo, moved.head, started_dirty, new_branches)
        return _mark_rolled_back(
            _moved_error(
                repo,
                root,
                start_revision,
                moved.head,
                _deleted_deployments(batch_requests),
            ),
            started_dirty,
        )
    except Exception as exc:
        _rollback_batch(repo, start_revision, started_dirty, new_branches)
        logger.error("batch_patch failed", exc_info=True)
        return _mark_rolled_back(
            create_error_response("INTERNAL_ERROR", "Could not apply batch", exc),
            started_dirty,
        )
    if _is_error_response(result):
        _rollback_batch(repo, start_revision, started_dirty, new_branches)
        return _mark_rolled_back(result, started_dirty)
    return result


def _moved_error(
    repo: GitRepo, root: str, base: str, head: str, deleting: List[str]
) -> Response:
    """The response to a batch refused because its branch moved from ``base`` to ``head``."""
    message = PROJECT_CHANGED
    if deleting and only_jobs_changed(repo, root, base, head, []):
        names = [
            name
            for name in deleting
            if not only_jobs_changed(repo, root, base, head, [name])
        ]
        if names:
            message = f"A job has run on {', '.join(names)} since it was loaded"
    return create_error_response("CONFLICT", message)


def _deleted_deployments(batch_requests: List[dict]) -> List[str]:
    """The folders of the deployments a batch deletes."""
    return [
        patch["name"]
        for req in batch_requests
        for patch in req.get("patch") or []
        if isinstance(patch, dict)
        and patch.get("__typename") == "DeploymentPath"
        and patch.get("__deleted")
        and isinstance(patch.get("name"), str)
    ]


def _rollback_batch(
    repo: GitRepo,
    start_revision: str,
    started_dirty: bool = False,
    new_branches: Sequence[str] = (),
) -> None:
    """Discard everything a failed batch committed locally, and the ensembles it
    created on `new_branches`.

    The requests in a batch commit as they are applied, so an error part
    way through leaves the earlier ones committed but unpushed. They sit
    in the persistent working copy under `repos/private/...` and the next
    batch that pushes successfully carries them along -- landing writes
    the client was told were discarded.

    `start_revision` is the observed HEAD rather than the request's
    `latest_commit`: the two differ for a project whose ensemble lives in
    a subrepo, and HEAD is the one the patches committed against.

    Nothing is rolled back in gui mode, nor when the working
    copy was already dirty on entry, where a reset would take uncommitted
    work this batch never made.
    """
    if not _rolls_back_a_failed_batch(started_dirty):
        # one that's recorded is as usable as what else the batch leaves
        recorded = ensemble_branches.read_branches(repo.working_dir)
        for branch in new_branches:
            if recorded is not None and branch not in recorded.values():
                ensemble_branches.remove_new_ensemble(repo, branch)
        logger.warning(
            "not rolling back batch, left at %s: %s",
            repo.revision,
            "gui mode"
            if app.config.get("UNFURL_GUI_MODE")
            else f"the working copy at {repo.working_dir} was already dirty",
        )
        return
    for branch in new_branches:
        ensemble_branches.remove_new_ensemble(repo, branch)
    _discard_local_commits(repo, start_revision, "batch")


def _discard_local_commits(repo: GitRepo, start_revision: str, what: str) -> bool:
    """Reset `repo` working directory back to `start_revision`, both dirty tracked and untracked files."""
    if not start_revision:
        # Nothing to reset to, and `HEAD~1` would be a guess at how many
        # commits were made; unborn HEAD has no parent at all.
        logger.error("cannot roll back %s: no starting revision", what)
        return False
    if not repo.reset(f"--hard {start_revision}"):
        logger.error("failed to roll back %s to %s", what, start_revision)
        return False
    # `reset --hard` restores tracked files but leaves new ones behind, and
    # `_patch_ensemble` commits with add_all, so a later write would sweep in
    # whatever a half-applied `create_ensemble` wrote. `-x` because the
    # ignore rules cover state a patch writes (`local`, `jobs`, `tmp`) that
    # should go back with everything else. `-d` and not `-ff`: git refuses to
    # descend into an untracked directory that is its own repository, so
    # cloned dependencies under `tosca_repositories` and an ensemble subrepo
    # survive either way.
    status, _out, err = repo.run_cmd(["clean", "-fdx"])
    if status:
        logger.error(
            "rolled back %s to %s but could not remove new files: %s",
            what,
            start_revision,
            err,
        )
        return False
    logger.info("rolled back %s to %s", what, start_revision)
    return True


def _rolls_back_a_failed_batch(started_dirty: bool = False) -> bool:
    """Whether a failed batch is undone. False in gui mode or on a dirty repo.

    The one predicate behind both the rollback and the `rolled_back` flag
    that reports it, so the two can't disagree.
    """
    return not app.config.get("UNFURL_GUI_MODE") and not started_dirty


def _mark_rolled_back(
    result: ResponseReturnValue, started_dirty: bool = False
) -> ResponseReturnValue:
    """Record on an error response whether the batch left anything applied.

    `/batch_patch` applies every request or none, so the queue worker can
    retry a transient failure without compounding it. It reads this rather
    than inferring retry-safety from the status code.

    Gui mode keeps what a failed batch committed, and so does a repo that
    was already dirty, so this is false in both -- including for an error
    raised before anything was applied, where nothing needed undoing. That direction is the safe one to be wrong in:
    a worker that believes a batch was left half-applied declines to retry
    it, where the reverse would replay writes that already landed. Gui mode
    has no queue worker to read it at all.
    """
    if isinstance(result, Response) and result.is_json:
        body = result.get_json(silent=True)
        if isinstance(body, dict):
            body["rolled_back"] = _rolls_back_a_failed_batch(started_dirty)
            result.set_data(json.dumps(body))
    return result


def _annotate_failed_request(
    result: ResponseReturnValue,
    endpoint: str,
    index: int,
    total: int,
    applied: List[Dict[str, object]],
) -> ResponseReturnValue:
    """Name the request a batch failed on, which ran before it, and how
    many never ran.

    The error `_apply_batch_requests` returns is the failing request's own
    and says nothing about its position, so a client saw one message with
    no sign the batch held other writes.

    `applied` is what makes the un-rolled-back case reportable. Where
    `_rolls_back_a_failed_batch` is false -- gui mode, or a repo already
    dirty on entry -- the requests before the failure stay committed, so
    the batch was not "discarded" and `rolled_back` alone says only that
    something may have survived, not which.
    """
    if isinstance(result, Response) and result.is_json:
        body = result.get_json(silent=True)
        if isinstance(body, dict):
            body["failed_request"] = {
                "endpoint": endpoint,
                "index": index,
                "count": total,
                "skipped": total - index - 1,
            }
            body["applied"] = applied
            result.set_data(json.dumps(body))
    return result


_BATCHED_ENDPOINTS = frozenset(
    (
        "create_provider",
        "update_environment",
        "delete_environment",
        "delete_deployment",
        "delete_ensemble",
        "create_ensemble",
        "update_ensemble",
    )
)


def _apply_one_batch_request(
    req_body: dict,
    project_id: str,
    readonly_localEnv: LocalEnv,
    endpoint: str,
    create: bool,
) -> ResponseReturnValue:
    """Apply one request of a batch, or return its error response.

    `create_provider` patches an environment and an ensemble, so both
    branches can run for one request.
    """
    if endpoint not in _BATCHED_ENDPOINTS:
        # counting it as applied would report a write committed that never ran
        return create_error_response(
            "BAD_REQUEST", f"This server can't apply a batched {endpoint!r} request"
        )
    result: ResponseReturnValue = {}
    if endpoint in (
        "create_provider",
        "update_environment",
        "delete_environment",
        "delete_deployment",
        "delete_ensemble",
    ):
        result = _patch_environment(
            req_body,
            project_id,
            batched=readonly_localEnv,
            delete_files=endpoint == "delete_ensemble",
        )
        if _is_error_response(result):
            return result
    if create or endpoint == "update_ensemble":
        result = _patch_ensemble(
            req_body,
            create,
            project_id,
            batched=readonly_localEnv,
            on_branch=endpoint == "create_ensemble"
            and bool(req_body.get("ensemble_branch")),
        )
    return result


def _apply_batch_requests(
    body: dict,
    batch_requests: list,
    project_id: str,
    readonly_localEnv: LocalEnv,
    repo: GitRepo,
    start_revision: str,
    root: str,
) -> ResponseReturnValue:
    """Apply every request in the batch, then push once.

    Any error return (or exception) leaves the caller to roll back, so
    this doesn't have to unwind what it already committed.
    """
    last_body = body  # track last body for credentials
    # each base commit's highest queueid: the proxy partitions a batch by
    # branch only, and each commit's queue key counts its own writes
    latest_commits: Dict[str, Optional[int]] = {}
    # Requests that committed before any failure. Appended after both
    # patch calls below, because `create_provider` runs an environment
    # patch *and* an ensemble one and is one request either way.
    applied: List[Dict[str, object]] = []
    for index, req in enumerate(batch_requests):
        endpoint = req.get("endpoint", "")
        req_commit = req.get("latest_commit", "")
        req_queueid = req.get("queueid")
        prior = latest_commits.get(req_commit)
        if isinstance(req_queueid, int) and (prior is None or req_queueid > prior):
            latest_commits[req_commit] = req_queueid
        else:
            latest_commits.setdefault(req_commit, prior)
        # The request body is the req dict itself (endpoint + original body fields).
        # Credentials reach us once, on the outer request's X-Git-Credentials
        # header; the queued sub-requests were serialized before that header
        # existed and never pass through _get_body, so carry them in or every
        # batched patch fails its own credential check (and the push after it).
        req_body = req
        for cred in ("username", "private_token", "password"):
            if cred in body and cred not in req_body:
                req_body[cred] = body[cred]
        last_body = req_body
        # A batch holds several users' writes, and its own header names only
        # the first; requests queued before the Rust server recorded each
        # one's author have none, and keep that header.
        if "author" in req_body:
            g.batch_author = req_body.pop("author")
        else:
            g.pop("batch_author", None)
        # this request's own credentials for its clones and fetches; the
        # request's teardown resets them
        req_password = req_body.get("private_token", req_body.get("password"))
        if _hosted() and req_body.get("username") and req_password:
            set_request_credentials(req_body["username"], req_password)
        create = endpoint in ("create_ensemble", "create_provider")
        # Caught per request so an exception says which one, like a returned
        # error does. Without this the two carried disjoint halves of the
        # story: an annotated error and no traceback, or a traceback and no
        # idea which request raised or what had already committed.
        # Re-raised as an error response, which the caller rolls back
        # exactly as it does the returned kind.
        try:
            result = _apply_one_batch_request(
                req_body, project_id, readonly_localEnv, endpoint, create
            )
        except Exception as exc:
            logger.error("batch request %s raised", endpoint, exc_info=True)
            return _annotate_failed_request(
                create_error_response("INTERNAL_ERROR", "Could not apply batch", exc),
                endpoint,
                index,
                len(batch_requests),
                applied,
            )
        if _is_error_response(result):
            return _annotate_failed_request(
                result, endpoint, index, len(batch_requests), applied
            )
        applied.append({"endpoint": endpoint, "index": index})
    username = last_body.get("username")
    password = last_body.get("private_token", last_body.get("password"))
    if not app.config.get("UNFURL_GUI_MODE"):
        deleted_branches = g.get("deleted_branches", [])
        deleted_names = {deleted.branch for deleted in deleted_branches}
        # the caller's rollback covers a failed push too
        err = _push_changes(
            repo,
            username,
            password,
            start_revision,
            project_id,
            body["branch"],
            rollback=False,
            rebase=functools.partial(
                rebase_on_jobs,
                repo,
                root,
                body["branch"],
                start_revision,
                _deleted_deployments(batch_requests),
            ),
            new_branches=[
                name for name in g.get("new_branches", []) if name not in deleted_names
            ],
            deleted_branches=deleted_branches,
        )
        if err:
            return err
    for pushed_repo, paths in g.pop("untracked_to_remove", []):
        remove_untracked(pushed_repo, paths)
    # Update the Redis queue key so subsequent inc_queueid calls
    # redirect clients to the new commit.
    batch_queueid = body.get("queueid")
    if batch_queueid is not None and repo:
        new_commit = repo.revision
        for lc, lc_queueid in latest_commits.items():
            if lc:  # skip empty latest_commit values
                _update_queue_key(
                    project_id,
                    body["branch"],
                    lc,
                    new_commit,
                    batch_queueid if lc_queueid is None else lc_queueid,
                )
    return _patch_response(repo)


def update_deployment(project, key, patch_inner, save, deleted=False):
    localConfig = project.localConfig
    deployment_path = os.path.join(
        project.projectRoot, _get_filepath("deployment", key)
    )
    tpl = project.find_ensemble_by_path(deployment_path)
    if deleted:
        if tpl:
            localConfig.remove_ensemble(tpl)
    else:
        values = {
            key: value
            for key, value in patch_inner.items()
            if key not in ["name", "__deleted", "__typename"]
        }
        localConfig.set_ensemble(tpl or dict(file=deployment_path), values)
    if save:
        localConfig.save_changes()


DeletedEnsemble = Dict[str, Union[str, int]]


def _patch_response(
    repo: Optional[GitRepo], deleted_ensembles: Optional[List[DeletedEnsemble]] = None
) -> Response:
    response: Dict[str, Union[Optional[str], List[DeletedEnsemble]]] = dict(
        commit=repo and repo.revision or None
    )
    if deleted_ensembles is not None:
        response["deleted_ensembles"] = deleted_ensembles
    return jsonify(response)


def _apply_environment_patch(patch: list, local_env: LocalEnv) -> Optional[Response]:
    project = local_env.project
    assert project
    localConfig = project.localConfig
    # before applying any of the patch
    for patch_inner in patch:
        if (
            isinstance(patch_inner, dict)
            and patch_inner.get("__typename") == "DeploymentPath"
        ):
            outside = _outside_error(
                patch_inner["name"], project.projectRoot, "DeploymentPath name"
            )
            if outside:
                return outside
    for patch_inner in patch:
        assert isinstance(patch_inner, dict)
        typename = patch_inner.get("__typename")
        deleted = patch_inner.get("__deleted") or False
        assert isinstance(deleted, bool)
        if typename == "DeploymentEnvironment":
            environments = localConfig.config.config.setdefault("environments", {})
            if environments is None:
                environments = localConfig.config.config["environments"] = {}
            name = patch_inner["name"]
            if deleted:
                if name in environments:
                    del environments[name]
            else:
                imports: List[ImportDef] = []
                if name not in environments:
                    # can't commit to reserved folder names
                    invalid = Folders.has_excluded_path(name)
                    if invalid:
                        return create_error_response(
                            "BAD_REQUEST",
                            f'Cannot create environment with reserved name: "{invalid}"',
                        )
                environment = environments.setdefault(name, {})
                merged = project.get_context(name)
                prefix = re.sub(r"\W", "_", name)
                for key in patch_inner:
                    if key == "instances" or key == "connections":
                        target = environment.get(key) or {}
                        new_target = {}
                        for node_name, node_patch in patch_inner[key].items():
                            tpl = target.setdefault(node_name, {})
                            if not isinstance(tpl, dict):
                                # connections keys can be a string or null
                                tpl = {}
                            _update_imports(
                                imports,
                                _patch_node_template(
                                    node_patch,
                                    tpl,
                                    None,
                                    prefix,
                                    _get_properties(merged, key, node_name),
                                ),
                            )
                            new_target[node_name] = tpl
                        environment[key] = new_target  # replace
                assert project.project_repoview.repo
                # imports defined here can be included by multiple deployments so we can't specify its root file path
                context = project.get_context(name)
                repositories = relabel_dict(context, local_env, "repositories").copy()
                refused = _apply_imports(
                    environment,
                    imports,
                    project.project_repoview.repo.url,
                    "",
                    [],
                    local_env.get_repositories_and_package_specs()[1],
                    repositories,
                )
                if refused:
                    return refused
        elif typename == "DeploymentPath":
            update_deployment(
                project,
                patch_inner["name"],
                patch_inner,
                False,
                deleted,
            )
    return None


def _deleted_keys(patch: list) -> Union[List[str], Response]:
    """The names of the ``DeploymentPath`` entries ``patch`` deletes."""
    keys: List[str] = []
    for patch_inner in patch:
        if (
            isinstance(patch_inner, dict)
            and patch_inner.get("__typename") == "DeploymentPath"
            and patch_inner.get("__deleted")
        ):
            key = patch_inner.get("name")
            if not isinstance(key, str):
                return create_error_response(
                    "BAD_REQUEST", "a DeploymentPath needs a name"
                )
            keys.append(key)
    for patch_inner in patch:
        if (
            isinstance(patch_inner, dict)
            and patch_inner.get("__typename") == "DeploymentPath"
            and not patch_inner.get("__deleted")
        ):
            name = os.path.normpath(str(patch_inner.get("name")))
            for key in keys:
                folder = os.path.normpath(key)
                if name == folder or name.startswith(folder + os.sep):
                    return create_error_response(
                        "BAD_REQUEST",
                        f'the request deletes "{key}" and also writes the deployment "{name}" in it',
                    )
    return keys


def _refresh_gui_localenv() -> None:
    if app.config.get("UNFURL_GUI_MODE"):
        refresh_current_localenv()


def _patch_environment(
    body: dict,
    project_id: str,
    batched: Optional[LocalEnv] = None,
    delete_files: bool = False,
) -> ResponseReturnValue:
    patch = body.get("patch")
    assert isinstance(patch, list)
    latest_commit = body.get("latest_commit") or ""
    branch_err, branch = _branch_from_body(body)
    if not branch_err:
        branch_err = _refuse_project_branch(body)
    if branch_err:
        return branch_err
    if batched:
        readonly_localEnv: Optional[LocalEnv] = batched
    else:
        err, readonly_localEnv = localenv_from_cache_checked(
            assert_not_none(get_cache()),
            project_id,
            branch,
            "",
            latest_commit,
            body,
        )
        if err:
            return err
    assert readonly_localEnv and readonly_localEnv.project
    # if UNFURL_CURRENT_WORKING_DIR is set, use it as the home project so we don't clone remote projects that are local
    home_dir = app.config.get("UNFURL_CURRENT_WORKING_DIR") or current_app.config[
        "UNFURL_OPTIONS"
    ].get("home")
    # we need to set the parent here or else projects with separate ensemble repos select the ensemble project
    localEnv = LocalEnv(
        readonly_localEnv.project.projectRoot,
        home_dir,
        parent=readonly_localEnv,
        can_be_empty=True,
        overrides=dict(safe_mode=True),
    )
    assert localEnv.project
    repo = localEnv.project.project_repoview.gitrepo
    assert repo
    username = cast(str, body.get("username"))
    password = cast(str, body.get("private_token", body.get("password")))
    if (
        not password
        and repo.url.startswith("http")
        and not app.config.get("UNFURL_GUI_MODE")
    ):
        return create_error_response("UNAUTHORIZED", "Missing credentials")
    was_dirty = repo.is_dirty()
    starting_revision = repo.revision
    localConfig = localEnv.project.localConfig
    localConfig.reload_if_changed(readonly=False)
    deletion: Optional[EnsembleDeletion] = None
    if delete_files:
        keys = _deleted_keys(patch)
        if isinstance(keys, Response):
            return keys
        try:
            deletion = EnsembleDeletion(localEnv.project, repo, keys)
            ensemble_branches.check_deleted_branches(repo, deletion.folders)
            if app.config.get("UNFURL_GUI_MODE"):
                for folder in deletion.folders:
                    if folder.branch:
                        path = os.path.join(repo.working_dir, folder.rel_path)
                        check_worktree(repo, path, folder.branch)
        except DeleteRefused as refused:
            return create_error_response(refused.code, str(refused))
    try:
        err = _apply_environment_patch(patch, localEnv)
    except RedactedValueError as e:
        err = create_error_response("BAD_REQUEST", str(e))
    # XXX if batched is None: else batch invalidations
    invalidate_cache(body, "environments", project_id)
    # localenv will have state unfurl.yaml
    invalidate_cache(
        {"branch": body.get("branch"), "deployment_path": "unfurl.yaml"},
        "localenv",
        project_id,
    )
    if err:
        # later requests share it, and would save what was applied of this one
        localConfig.reload_if_changed(readonly=False, force=True)
        return err
    config_path = cast(str, localConfig.config.path)
    committed = False
    gui_mode = bool(app.config.get("UNFURL_GUI_MODE"))
    on_branches = [f for f in deletion.folders if f.branch] if deletion else []
    deleted_branches = [
        ensemble_branches.DeletedBranch(f.rel_path, f.branch, not body.get("no_tag"))
        for f in on_branches
    ]

    def commit() -> bool:
        nonlocal err, committed
        if was_dirty:
            logger.warning(
                "local repository at %s was dirty, not committing or pushing",
                localEnv.project and localEnv.project.projectRoot,
            )
            return True
        if repo.is_dirty():
            for folder in on_branches:
                folder.files_deleted = repo.count_files(folder.branch)
            if gui_mode:
                for deleted in deleted_branches:
                    if deleted.tag and repo.has_branch(deleted.branch):
                        tag_branch(repo, deleted.branch)
            err = _commit_and_push(
                repo,
                config_path,
                _get_commit_msg(body, "Update environment"),
                username,
                password,
                starting_revision,
                project_id,
                branch,
                batched=bool(batched or (deleted_branches and not gui_mode)),
                author=_get_author(request),
            )
            if deleted_branches and not gui_mode:
                if batched:
                    g.deleted_branches.extend(deleted_branches)
                else:
                    err = _push_changes(
                        repo,
                        username,
                        password,
                        starting_revision,
                        project_id,
                        branch,
                        deleted_branches=deleted_branches,
                    )
            committed = not err
        return not err

    if deletion:
        for folder in deletion.folders:
            invalidate_cache(
                {"branch": branch, "deployment_path": folder.key},
                "deployment",
                project_id,
            )
        try:
            deletion.run(commit)
        except Exception:
            _refresh_gui_localenv()
            raise
    else:
        localConfig.save_changes()
        commit()
    if err:
        if deletion:
            _refresh_gui_localenv()
        return err  # err will be an error response
    for folder in on_branches:
        if committed:
            folder.kept_reason = ""
            if gui_mode:
                root = localEnv.project.projectRoot
                remove_checkout(repo, root, folder.rel_path, folder.branch)
        else:
            folder.kept_reason = "the project has uncommitted changes"
    if deletion and committed and _hosted():
        paths = [
            f.rel_path for f in deletion.folders if not f.kept_reason and not f.branch
        ]
        if batched:
            # a batch can still roll back until it pushes, and `git clean` can't be undone
            g.setdefault("untracked_to_remove", []).append((repo, paths))
        else:
            remove_untracked(repo, paths)

    # Standalone gui mode answers /export from the LocalEnv in
    # app.config["UNFURL_GUI_MODE"], built when the server started -- the
    # environment we just wrote stays invisible to it until it is rebuilt, so
    # the page that saved it renders none of what it saved. Same refresh
    # _patch_ensemble does when it registers a new ensemble.
    _refresh_gui_localenv()
    if deletion:
        for folder in deletion.folders:
            if folder.kept_reason:
                logger.info(
                    "deleted deployment %s but kept its files: %s",
                    folder.key,
                    folder.kept_reason,
                )
        return _patch_response(
            repo,
            [
                {
                    "deployment_path": folder.key,
                    "files_deleted": folder.files_deleted,
                    "kept_reason": folder.kept_reason,
                }
                for folder in deletion.folders
            ],
        )
    return _patch_response(repo)


def invalidate_cache(body: dict, format: str, project_id: str) -> bool:
    if project_id and project_id != ".":
        branch = body.get("branch")
        file_path = _get_filepath(format, body.get("deployment_path") or "")
        entry = CacheEntry(project_id, branch, file_path, format)
        success = entry.delete_cache(assert_not_none(get_cache()))
        logger.debug(f"invalidate cache: delete {entry.cache_key()}: {success}")
        was_inflight = entry._cancel_inflight(assert_not_none(get_cache()))
        logger.debug(
            f"invalidate cache: cancel inflight {entry.cache_key()}: {was_inflight}"
        )
        return success
    return False


def _apply_ensemble_patch(
    patch: list, manifest: YamlManifest, encrypter: Encrypter
) -> Optional[Response]:
    imports: List[ImportDef] = []
    for patch_inner in patch:
        assert isinstance(patch_inner, dict)
        typename = patch_inner.get("__typename")
        deleted = patch_inner.get("__deleted") or False
        assert isinstance(deleted, bool)
        if typename == "DeploymentTemplate":
            _update_imports(
                imports,
                _patch_deployment_blueprint(patch_inner, manifest, deleted, encrypter),
            )
        elif typename == "ResourceTemplate":
            # notes: only update or delete node_templates declared directly in the manifest
            doc = manifest.manifest.config
            path = (
                "spec",
                "service_template",
                "topology_template",
                "node_templates",
                patch_inner["name"],
            )
            for key in path:
                if deleted:
                    if key not in doc:
                        break
                    elif key == patch_inner["name"]:
                        del doc[key]
                    else:
                        doc = doc[key]
                else:
                    if not doc.get(key):
                        doc[key] = doc = {}
                    else:
                        doc = doc[key]
            if not deleted:
                assert manifest.tosca and manifest.tosca.topology
                namespace = manifest.tosca.topology.topology_template.custom_defs
                _update_imports(
                    imports,
                    _patch_node_template(
                        patch_inner,
                        doc,
                        namespace,
                        encrypter=encrypter,
                        removable_requirements=_get_removable_requirements(
                            manifest, doc, *path
                        ),
                    ),
                )
    assert manifest.manifest and manifest.manifest.config and manifest.repo
    skip_prefixes = ["defaults"]
    if manifest.localEnv and manifest.localEnv.manifest_environment_name:
        skip_prefixes.append(manifest.localEnv.manifest_environment_name)
    return _apply_imports(
        manifest.manifest.config["spec"]["service_template"],
        imports,
        manifest.repo.url,
        # template path relative to the repository root
        manifest.get_tosca_file_path(),
        skip_prefixes,
        manifest.package_specs,
    )


def _get_commit_msg(body, default_msg):
    msg = body.get("commit_msg", default_msg)
    if UNFURL_SERVER_DEBUG_PATCH:
        body.pop("username", None)
        body.pop("private_token", None)
        body.pop("password", None)
        body.pop("cloud_vars_url", None)
        if body.get("blueprint_url"):
            body["blueprint_url"] = sanitize_url(body["blueprint_url"])
        msg += "\n" + json.dumps(body, indent=2)
    return msg


_CLOUD_VARS_PATH = re.compile(r"/api/v4/projects/[^/]+/variables/?\Z")
# scp-like git syntax: user@host:path
_SCP_LIKE_URL = re.compile(r"\A[\w.+-]+@[\w.-]+:(?!//)\S")


def _is_remote_git_url(url: str) -> bool:
    """Whether ``url`` names a git repository on a remote host: an http(s),
    ssh or git url, or scp-like ``user@host:path``."""
    if url.startswith("-"):
        return False
    parts = urlparse(url)
    scheme = parts.scheme.lower()
    if scheme.startswith("git+"):
        scheme = scheme[len("git+") :]
    if scheme in ("http", "https", "ssh", "git"):
        return bool(parts.hostname)
    return bool(_SCP_LIKE_URL.match(url))


def _rejected_cloud_vars_url(url: str) -> str:
    """Why this server may not fetch `url`, or "" if it may.

    The server fetches this itself (see `Project._load_cloud_vars`) and the
    client puts a private token in the query string -- see
    `unfurl_cloud_vars_url()` in unfurl-gui -- so an unchecked value would
    let a caller point the server at any host and hand that host the token.

    Accept only the project-variables endpoint on the configured
    UNFURL_CLOUD_SERVER.
    """
    base = current_app.config.get("UNFURL_CLOUD_SERVER") or ""
    base_parts = urlparse(base)
    parts = urlparse(url)
    if not base_parts.hostname:
        # a local path, as the unit tests configure: no origin to match
        reason = f"UNFURL_CLOUD_SERVER is not a url: {base!r}"
    elif (parts.hostname, parts.port) != (base_parts.hostname, base_parts.port):
        reason = f"not on {base_parts.hostname}"
    elif not _CLOUD_VARS_PATH.fullmatch(parts.path):
        reason = "not the project-variables endpoint"
    else:
        return ""
    shown = sanitize_url(url).partition("?")[0]  # the query has a token
    logger.warning("rejecting cloud_vars_url %s: %s", reason, shown)
    return reason


_IMPORT_NAME = re.compile(r"[\w.-]+\Z")


class ExternalEnsemble(NamedTuple):
    """The ensemble a template's ``_importinfo`` names."""

    url: str
    "The url of the repository to clone."
    file: str
    "The manifest's path in the repository."


def _external_ensemble(tpl_patch: dict) -> Union[ExternalEnsemble, str]:
    """The ensemble a template patch's ``_importinfo`` names, or why it's
    refused.

    ``_importinfo`` is ``{"url": <cloudmap key>}``, the key
    ``git://<host>/<path>.git#:<file>`` an Instantiation's, and the
    template's ``imported`` names the import it's for.
    """
    info = tpl_patch.get("_importinfo")
    imported = tpl_patch.get("imported")
    if not isinstance(info, dict):
        return "_importinfo must be an object"
    if not isinstance(imported, str) or not _IMPORT_NAME.match(
        imported.partition(":")[0]
    ):
        return "imported must name the import"
    url = info.get("url")
    if not isinstance(url, str) or "{" in url:
        return "url must be a cloudmap key"
    repo_url, file, revision = split_git_url(url)
    parts = urlparse(repo_url)
    if parts.scheme != "git" or not parts.hostname or "@" in parts.netloc:
        return "url must be a git:// url with a host"
    if revision:
        return "url can't name a branch"
    segments = parts.path.strip("/").split("/") + file.split("/")
    if not file or file.startswith("/") or "" in segments or os.pardir in segments:
        return "url's file must be a path inside the repository"
    return ExternalEnsemble(f"https://{parts.netloc}{parts.path}", file)


def _imported_templates(patch: list) -> List[dict]:
    """The patches of the templates an ensemble ``patch`` gives an
    ``_importinfo``."""
    found: List[dict] = []
    for patch_inner in patch:
        if not isinstance(patch_inner, dict) or patch_inner.get("__deleted"):
            continue
        typename = patch_inner.get("__typename")
        if typename == "ResourceTemplate" and "_importinfo" in patch_inner:
            found.append(patch_inner)
        elif typename == "DeploymentTemplate":
            for tpl_patch in (patch_inner.get("ResourceTemplate") or {}).values():
                if isinstance(tpl_patch, dict) and "_importinfo" in tpl_patch:
                    found.append(tpl_patch)
    return found


def _add_externals(patch: list, manifest: YamlManifest) -> None:
    """Add to ``manifest`` an ``external`` entry, and its repository, for
    each template ``patch`` imports with an ``_importinfo``.

    An entry goes under the template's import name, unless that names
    another ensemble or a deployment of the project: then under a new name,
    which the template's ``imported`` in ``patch`` is rewritten to.
    """
    imported_templates = _imported_templates(patch)
    if not imported_templates:
        return
    project = manifest.localEnv and manifest.localEnv.project
    externals = dict(manifest.context.get("external") or {})
    config = manifest.manifest.config
    assert config
    template = config["spec"]["service_template"]
    for tpl_patch in imported_templates:
        ensemble = _external_ensemble(tpl_patch)
        assert isinstance(ensemble, ExternalEnsemble), ensemble  # checked on receipt
        repository = _repository_named(ensemble.url, template, manifest.repositories)
        location = dict(file=ensemble.file, repository=repository)
        imported_name, sep, node = tpl_patch["imported"].partition(":")
        name, taken = imported_name, set()
        while True:
            existing = externals.get(name)
            if existing is None:
                if not project or not _names_a_deployment(project, name):
                    # no "instance", so it's loaded only for what imports it
                    entry = dict(manifest=location)
                    if not config.get("environment"):
                        config["environment"] = {}
                    if not config["environment"].get("external"):
                        config["environment"]["external"] = {}
                    config["environment"]["external"][name] = externals[name] = entry
                    break
            elif isinstance(existing, dict) and existing.get("manifest") == location:
                break
            taken.add(name)
            name = unique_name(imported_name, taken)
        if name != imported_name:
            tpl_patch["imported"] = f"{name}{sep}{node}"


def _names_a_deployment(project: Project, name: str) -> bool:
    """Whether ``name`` is the alias of one of ``project``'s ensembles or
    the last segment of its deployment path."""
    return bool(project.find_ensemble_by_name(name)) or any(
        os.path.basename(os.path.dirname(tpl.get("file") or "")) == name
        for tpl in project.localConfig.ensembles
    )


# the repositories every ensemble has
_BUILTIN_REPOSITORIES = ("self", "spec", "project", "unfurl")


def _repository_named(
    url: str, template: dict, ensemble_repositories: Collection[str]
) -> str:
    """The name of the repository at ``url`` in the service ``template``:
    one it declares with the same url, else a new one, named unlike any
    of ``ensemble_repositories``."""
    repositories = template.get("repositories") or {}
    norm_url = normalize_git_url_hard(url)
    for name, tpl in repositories.items():
        existing = (tpl or {}).get("url") or name
        if normalize_git_url_hard(existing) == norm_url:
            return name
    taken = set(repositories) | set(ensemble_repositories) | set(_BUILTIN_REPOSITORIES)
    name = unique_name(Repo.get_path_for_git_repo(url, name_only=True), taken)
    if not template.get("repositories"):
        template["repositories"] = {}
    template["repositories"][name] = dict(url=url)
    return name


def _patch_ensemble(
    body: dict,
    create: bool,
    project_id: str,
    batched: Optional[LocalEnv] = None,
    on_branch: bool = False,
) -> ResponseReturnValue:
    """Create or update an ensemble. With ``on_branch``, which has to be ``batched``,
    create it on its own branch."""
    from .cache import ServerCacheResolver

    patch = body.get("patch")
    assert isinstance(patch, list)
    environment = body.get("environment") or ""  # cloud_vars_url need the ""!
    deployment_path = body.get("deployment_path") or ""
    if not app.config.get("UNFURL_GUI_MODE") and (
        os.path.isabs(deployment_path) or os.pardir in deployment_path.split("/")
    ):
        return create_error_response(
            "BAD_REQUEST",
            f'deployment_path "{deployment_path}" must be a path inside the project',
        )
    blueprint_url = body.get("blueprint_url") or ""
    if (
        create
        and blueprint_url
        and not app.config.get("UNFURL_GUI_MODE")
        and not _is_remote_git_url(blueprint_url)
    ):
        return create_error_response(
            "BAD_REQUEST", "blueprint_url must be the url of a remote git repository"
        )
    if create:
        # can't commit to reserved folder names
        invalid = Folders.has_excluded_path(deployment_path)
        if invalid:
            return create_error_response(
                "BAD_REQUEST",
                f'Cannot create deployment with reserved name: "{invalid}"',
            )
        # before the ensemble is created and committed
        redacted = _find_redacted_property(patch)
        if redacted:
            return create_error_response(
                "BAD_REQUEST",
                f"Can't create deployment: the secret value of {redacted} was hidden. "
                "Enter the value again.",
            )
    for tpl_patch in _imported_templates(patch):
        ensemble = _external_ensemble(tpl_patch)
        if not isinstance(ensemble, ExternalEnsemble):
            return create_error_response(
                "BAD_REQUEST",
                f"invalid _importinfo for {tpl_patch.get('name')}: {ensemble}",
            )
    cloud_vars_url = body.get("cloud_vars_url") or ""
    if cloud_vars_url:
        # checked here rather than where it is used, so a request carrying
        # one we won't fetch is refused before any repository is cloned
        rejected = _rejected_cloud_vars_url(cloud_vars_url)
        if rejected:
            return create_error_response(
                "BAD_REQUEST", f"invalid cloud_vars_url: {rejected}"
            )
    branch_err, branch = _branch_from_body(body)
    if branch_err:
        return branch_err
    latest_commit = body.get("latest_commit") or ""
    project_branch = _project_branch_from_body(body)
    existing_repo: Optional[Repo]
    if project_branch:
        refused = _refuse_project_branch(body) if create else None
        if not refused:
            refused, existing_repo = _get_ensemble_for_write(
                project_id, body, deployment_path
            )
        if refused:
            return refused
    else:
        existing_repo = _get_project_repo(project_id, branch, body)

    username = body.get("username")
    password = body.get("private_token", body.get("password"))
    # XXX push_url isn't used... is this needed?? and doesn't make sense in local mode
    push_url = existing_repo.url if existing_repo else app.config["UNFURL_CLOUD_SERVER"]
    if (
        push_url
        and not password
        and push_url.startswith("http")
        and not app.config.get("UNFURL_GUI_MODE")
    ):
        return create_error_response("UNAUTHORIZED", "Missing credentials")

    if batched:
        parent_localenv: Optional[LocalEnv] = batched
    elif project_branch:
        err, parent_localenv = _get_project_localenv(project_id, project_branch, body)
        if err:
            return err
        # after loading the project, which can pull the ensemble too
        if isinstance(existing_repo, GitRepo) and _has_moved(
            existing_repo, latest_commit
        ):
            return create_error_response("CONFLICT", PROJECT_CHANGED)
    else:
        err, parent_localenv = localenv_from_cache_checked(
            assert_not_none(get_cache()),
            project_id,
            branch,
            "",
            latest_commit,
            body,
        )
        if err:
            if isinstance(existing_repo, GitRepo):
                existing_repo.repo.__del__()
                gc.collect()
            return err
    assert (
        parent_localenv
        and parent_localenv.project
        and parent_localenv.project.project_repoview.repo
    )
    project_root = parent_localenv.project.projectRoot
    clone_root = parent_localenv.project.project_repoview.repo.working_dir
    clone_location = os.path.join(clone_root, deployment_path)
    # a link in the project can still lead out of it
    outside = _outside_error(deployment_path, clone_root, "deployment_path")
    if outside:
        if isinstance(existing_repo, GitRepo):
            existing_repo.repo.__del__()
            gc.collect()
        return outside
    if not create and not os.path.exists(clone_location):
        if isinstance(existing_repo, GitRepo):
            existing_repo.repo.__del__()
            gc.collect()
        return create_error_response(
            "BAD_REQUEST",
            f'This project has no ensemble at "{deployment_path}". '
            "If the ensemble is in its own repository, save it in that repository's project.",
        )

    if not project_branch and not app.config.get("UNFURL_GUI_MODE"):
        misnamed = find_ensemble_branch_error(
            clone_root, _get_filepath("deployment", deployment_path)
        )
        if misnamed:
            return create_exception_response(misnamed)

    if on_branch:
        error = ensemble_branches.find_new_branch_error(
            parent_localenv.project,
            deployment_path,
            None
            if app.config.get("UNFURL_GUI_MODE")
            else _with_credentials(
                assert_not_none(parent_localenv.project.project_repoview.gitrepo),
                username,
                password,
            ),
        )
        if error:
            return create_error_response(
                "BAD_REQUEST", f"Can't create deployment: {error}"
            )

    # XXX if batched is None: else batch invalidations
    invalidate_cache(body, "deployment", project_id)
    if create:
        # Creating a deployment also changes the project's
        # DeploymentPath list (in unfurl.yaml's environments view), so the
        # cached `environments` export — which the dashboard relies on to
        # discover deployments — is also stale.
        invalidate_cache({"branch": body.get("branch")}, "environments", project_id)
        # The cached LocalEnv holds a Project whose localConfig.ensembles list is now stale too, so
        # invalidate the cached localenv too
        invalidate_cache(
            {"branch": body.get("branch"), "deployment_path": "unfurl.yaml"},
            "localenv",
            project_id,
        )
    starting_revision = parent_localenv.project.project_repoview.repo.revision
    if existing_repo:
        was_dirty = existing_repo.is_dirty()
        if project_branch:
            starting_revision = existing_repo.revision
        if isinstance(existing_repo, GitRepo):
            existing_repo.repo.__del__()
        existing_repo = None
        gc.collect()
    else:
        was_dirty = False

    current_working_dir: str = app.config.get(
        "UNFURL_CURRENT_WORKING_DIR",
        parent_localenv.project.project_repoview.repo.working_dir,
    )
    if current_working_dir == parent_localenv.project.project_repoview.repo.working_dir:
        # don't set as home if its current project
        current_working_dir = current_app.config["UNFURL_OPTIONS"].get("home")

    make_resolver = ServerCacheResolver.make_factory(
        None, dict(username=username, password=password)
    )
    parent_localenv.make_resolver = make_resolver
    gui_mode = bool(app.config.get("UNFURL_GUI_MODE"))
    if create:
        if on_branch:
            # before it exists, so that a failure part way through is undone too
            g.new_branches.append(deployment_path)
        _create_ensemble(
            environment,
            deployment_path,
            parent_localenv,
            clone_location,
            was_dirty,
            body.get("deployment_blueprint"),
            current_working_dir,
            gui_mode,
            body.get("blueprint_url"),
            _get_author(request),
            on_branch,
        )
        if on_branch:
            # it was loaded before the ensemble's checkout existed
            parent_localenv = LocalEnv(
                project_root,
                current_working_dir,
                can_be_empty=True,
                overrides=parent_localenv.overrides.copy(),
            )
            parent_localenv.make_resolver = make_resolver
    # set the UNFURL_CLOUD_VARS_URL because we may need to encrypt with vault secret when we commit changes.
    # set apply_url_credentials=True so that we reuse the credentials when cloning other repositories on this server
    overrides = dict(
        ENVIRONMENT=environment,
        apply_url_credentials=True,
        # we need to decrypt/encrypt yaml but we can skip secret files (expensive)
        skip_secret_files=True,
        safe_mode=True,
    )
    if cloud_vars_url:  # validated above
        overrides["UNFURL_CLOUD_VARS_URL"] = cloud_vars_url
    if gui_mode:
        overrides["UNFURL_SKIP_UPSTREAM_CHECK"] = True
        if not project_id:
            # this the current project
            overrides["use_local_cache"] = True
    if _hosted():
        # the hosted server's clones keep no credentials (see LocalEnv)
        overrides["transient_url_credentials"] = True
    ensure_local_config(project_root)

    def load_vault() -> Optional[VaultLib]:
        # without the parent, whose projects are loaded without passwords
        try:
            return LocalEnv(
                clone_location,
                current_working_dir,
                overrides={**vault_overrides, "UNFURL_SEARCH_ROOT": clone_root},
            ).get_vault()
        except (UnfurlError, OSError) as e:
            # its message can have cloud_vars_url, which has a token
            logger.warning(
                "can't load the vault passwords of %s: %s",
                deployment_path,
                type(e).__name__,
            )
            return None

    vault_overrides = dict(overrides)
    local_env = LocalEnv(
        clone_location,
        current_working_dir,
        parent=parent_localenv,
        overrides=overrides,
    )
    local_env.make_resolver = make_resolver
    outside = _ensemble_outside_error(local_env, clone_root)
    if outside:
        return outside
    # the parent's manifests may include an earlier save's, and the file can have
    # changed since
    local_env._manifests.pop(local_env.manifestPath, None)
    # don't validate in case we are still an incomplete draft
    manifest = local_env.get_manifest(skip_validation=True, safe_mode=True)
    # logger.info("vault secrets %s", manifest.manifest.vault.secrets)
    # first, so a renamed import reaches the template
    _add_externals(patch, manifest)
    try:
        refused = _apply_ensemble_patch(patch, manifest, Encrypter(load_vault))
    except RedactedValueError as e:
        refused = create_error_response("BAD_REQUEST", str(e))
    if refused:
        local_env._manifests.pop(local_env.manifestPath, None)
        return refused
    manifest.manifest.save()
    if was_dirty:
        logger.warning(
            "local repository at %s was dirty, not committing or pushing",
            clone_location,
        )
    else:
        commit_msg = _get_commit_msg(body, "Update deployment")
        # XXX catch exception from commit and run git restore to rollback working dir
        committed = manifest.commit(
            commit_msg, True, ensemble_only=True, author=_get_author(request)
        )
        if committed or create:
            logger.info(f"committed to {committed} repositories")
            # In standalone gui mode, app.config["UNFURL_GUI_MODE"] holds the
            # LocalEnv that /export reads to enumerate DeploymentPath. A new
            # ensemble just registered in unfurl.yaml isn't in that view
            # until we rebuild it, so the dashboard's include_all_deployments
            # wouldn't iterate the new deployment.
            if create and app.config.get("UNFURL_GUI_MODE"):
                refresh_current_localenv()
            if (
                isinstance(manifest.repo, GitRepo)
                and not app.config.get("UNFURL_GUI_MODE")
                and not batched
            ):
                err = _push_changes(
                    manifest.repo,
                    username,
                    password,
                    starting_revision,
                    project_id,
                    branch,
                )
                if err:
                    return err
        else:
            logger.info("no changes where made, nothing committed")
    if project_branch:
        assert isinstance(manifest.repo, GitRepo)
        return _patch_response(manifest.repo)
    # XXX we don't support separate ensemble repositories on the client so we cheat and return the project repo's latest commit
    # instead of this correct response: return _patch_response(manifest.repo)
    assert local_env.project
    repo = local_env.project.project_repoview.gitrepo
    assert repo
    return _patch_response(repo)


def _create_ensemble(
    environment: str,
    deployment_path: str,
    parent_localenv: LocalEnv,
    clone_location: str,
    was_dirty: bool,
    deployment_blueprint: Optional[str],
    current_working_dir: str,
    gui_mode: bool,
    blueprint_url: Optional[str],
    author: Optional[str] = None,
    on_branch: bool = False,
):
    assert parent_localenv.project
    # if current_working_dir is set, use it as the home project so clone uses the local repository if available
    mono = (
        not on_branch
        and parent_localenv.instance_repoview
        and parent_localenv.instance_repoview.repo
        and parent_localenv.instance_repoview.repo.working_dir
        == (
            parent_localenv.project.project_repoview.repo
            and parent_localenv.project.project_repoview.repo.working_dir
        )
    )
    skeleton = None if gui_mode or on_branch else "dashboard"
    # don't generate a vault password: a hosted server's checkout is temporary
    skeleton_vars = [] if gui_mode else [("vaultid", "")]
    if blueprint_url:
        logger.info(
            "creating deployment at %s for %s",
            clone_location,
            sanitize_url(blueprint_url, True),
        )
        msg = init.clone(
            blueprint_url,
            clone_location,
            existing=not on_branch,
            mono=mono,
            ensemble_branch=on_branch,
            render=was_dirty,  # don't commit if dirty
            skeleton=skeleton,
            var=skeleton_vars,
            use_environment=environment,
            use_deployment_blueprint=deployment_blueprint,
            home=current_working_dir,
            parent_localenv=parent_localenv,
            author=author,
        )
    else:
        logger.info("creating new deployment at %s", clone_location)
        # this will clone the default ensemble if it exists or use ensemble-template
        parent_localenv.project.projectRoot
        msg = init.clone(
            parent_localenv.project.projectRoot,
            parent_localenv.project.projectRoot,
            deployment_path,
            want_init=True,
            no_agents_md=True,  # a deployment's project isn't a user's new project
            existing=not on_branch,
            mono=mono,
            ensemble_branch=on_branch,
            render=was_dirty,  # don't commit if dirty
            skeleton=skeleton,
            var=skeleton_vars,
            use_environment=environment,
            use_deployment_blueprint=deployment_blueprint,
            home=current_working_dir,
            parent_localenv=parent_localenv,
            author=author,
        )
    logger.info(msg)


def _with_credentials(
    repo: GitRepo, username: Optional[str], password: Optional[str]
) -> ContextManager[None]:
    """Run ``repo``'s git commands with a request's credentials, if it has any."""
    if not password:
        return contextlib.nullcontext()
    assert username is not None
    # off the command line
    return repo.with_credentials(repo.url, username, password)


def _push_changes(
    repo: GitRepo,
    username: Optional[str],
    password: Optional[str],
    starting_revision: str,
    project_id: str,
    branch: str,
    rollback: bool = True,
    rebase: Optional[Callable[[], None]] = None,
    new_branches: Sequence[str] = (),
    deleted_branches: Sequence[ensemble_branches.DeletedBranch] = (),
):
    """Push, discarding the unpushed commit on failure.

    `rollback=False` is for callers that roll back themselves, so a batch
    doesn't get reset twice against two different revisions.

    If the branch moved, `rebase` is called and the push is tried once more.

    `new_branches` are pushed too, and `deleted_branches` tagged and deleted: the
    remote takes all of that or none.
    """

    def find_deletion() -> Tuple[List[str], List[str]]:
        if not deleted_branches:
            return [], []
        return ensemble_branches.prepare_deletion(repo, deleted_branches)

    def push(refspecs: List[str], leases: List[str]) -> None:
        # a push rejected because the branch moved isn't merged with
        # what moved it, which the client hasn't seen
        if new_branches or deleted_branches:
            repo.push(
                pull_on_rejected=False,
                refspec=[branch, *new_branches, *refspecs],
                atomic=True,
                set_upstream=True,
                force_with_lease=leases,
            )
        else:
            repo.push(pull_on_rejected=False)

    try:
        with _with_credentials(repo, username, password):
            deletion = find_deletion()
            try:
                push(*deletion)
            except git.exc.GitCommandError as rejected:
                latest = find_deletion()
                if rebase and "[rejected]" in rejected.stderr:
                    rebase()
                elif latest == deletion:
                    raise
                push(*latest)
        logger.info("pushed")
    except BranchMoved:
        raise
    except Exception as err:
        if rollback:
            # Discard the commit we could not push -- mainly for security,
            # since a push rejected for authorization would otherwise leave
            # the caller's commit in the server's working copy for a later
            # write to carry along.
            _discard_local_commits(repo, starting_revision, "push")
        logger.error("push failed", exc_info=True)
        message = "Could not push repository"
        if isinstance(err, git.exc.GitCommandError):
            # GitPython quotes it
            stderr = err.stderr.strip().removeprefix("stderr: '").removesuffix("'")
            reasons = re.findall(r"^remote: *(\S.*)", stderr, re.MULTILINE)
            if reasons:
                message += ": " + " ".join(reason.strip() for reason in reasons)
        return create_error_response("INTERNAL_ERROR", message, err)
    # Reached only on a successful push, which is the point the commit
    # becomes what a reader would fetch.
    set_branch_head(project_id, branch, repo.revision)
    for name in new_branches:
        commit = repo.repo.commit(f"refs/heads/{name}")
        set_branch_head(project_id, name, commit.hexsha)
    for deleted in deleted_branches:
        ensemble_branches.remove_deleted_ensemble(repo, deleted)
        delete_branch_head(project_id, deleted.branch)
        entry = {"branch": deleted.branch, "deployment_path": deleted.folder}
        invalidate_cache(entry, "deployment", project_id)
    return None


# no longer used
def _do_patch(patch: List[GraphqlObject], target: Dict[str, GraphqlObjectsByName]):
    """Apply a list of GraphQL-style patch entries to ``target`` in place.
    ``target`` is a dict of dicts of GraphQL objects keyed by name, keyed by __typename.

    If the patch entry has a ``__deleted`` field, the entry is removed from the target,
    otherwise the entry replaces the entry in the target.
    If ``__deleted`` == "*", delete all the records with the given __typename.
    """
    for patch_inner in patch:
        typename = patch_inner.get("__typename")
        deleted = patch_inner.get("__deleted")
        name = patch_inner.get("name", deleted)
        if not name or not typename:
            logger.warning(f"skipping malformed patch {patch_inner}")
            continue
        target_inner = target.setdefault(typename, {})
        if deleted:
            if name == "*":
                del target[typename]
            else:
                if name in target_inner:
                    del target_inner[name]
                else:
                    logger.warning(
                        f"skipping delete: {name} is missing from {typename}"
                    )
            continue
        if name == "*":
            logger.warning(
                f"error: name = '*' not allowed without '__deleted' present, skipping {patch_inner}"
            )
        else:
            target_inner[name] = patch_inner


# no longer used
# def _patch_json(body: dict) -> str:
#     patch = body["patch"]
#     assert isinstance(patch, list)
#     path = body["path"]  # File path
#     clone_location, repo = _patch_request(body, body.get("project_id") or "")
#     if repo is None:
#         return create_error_response("INTERNAL_ERROR", "Could not find repository")
#     assert clone_location is not None
#     full_path = os.path.join(clone_location, path)
#     if os.path.exists(full_path):
#         with open(full_path) as read_file:
#             target = json.load(read_file)
#     else:
#         target = {}

#     _do_patch(patch, target)

#     with open(full_path, "w") as write_file:
#         json.dump(target, write_file, indent=2)

#     commit_msg = body.get("commit_msg", "Update deployment")
#     _commit_and_push(repo, full_path, commit_msg)
#     return "OK"


def _commit_and_push(
    repo: GitRepo,
    full_path: str,
    commit_msg: str,
    username: str,
    password: str,
    starting_revision: str,
    project_id: str,
    branch: str,
    batched: bool = False,
    author: Optional[str] = None,
):
    repo.add_all(full_path)
    # XXX catch exception and run git restore to rollback working dir
    repo.commit_files([full_path], commit_msg, author)
    logger.info("committed %s: %s (author: %s)", full_path, commit_msg, author or "-")
    if batched:
        return None  # the batch pushes once at the end, and records the head there
    if app.config.get("UNFURL_GUI_MODE"):
        # Nothing is pushed, so the local repository is what readers read.
        set_branch_head(project_id, branch, repo.revision)
        return None
    credentials: ContextManager[None] = contextlib.nullcontext()
    if password:
        credentials = repo.with_credentials(repo.url, username, password)
    try:
        with credentials:
            # as in _push_changes: don't merge what the client hasn't seen
            repo.push(pull_on_rejected=False)
        logger.info("pushed")
    except Exception as err:
        # Discard the commit we could not push -- mainly for security,
        # since a push rejected for authorization would otherwise leave
        # the caller's commit in the server's working copy for a later
        # write to carry along.
        _discard_local_commits(repo, starting_revision, "push")
        logger.error("push failed", exc_info=True)
        return create_error_response("INTERNAL_ERROR", "Could not push repository", err)
    set_branch_head(project_id, branch, repo.revision)
    return None
