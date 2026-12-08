# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""GitLab repository host support for cloud maps.

Implements :py:class:`GitlabManager`, the :py:class:`~unfurl.cloudmap.RepositoryHost`
that syncs a cloud map with a GitLab instance via the ``python-gitlab`` API.
"""

from __future__ import annotations

import collections
from itertools import islice
import os
import re
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Tuple, cast
from urllib.parse import urlparse

import gitlab
from gitlab.base import RESTObject
from gitlab.v4.objects import Group, Project

from ..logs import getLogger
from ..server.gui_variables.ufcloud_secrets import yield_ci_variables, set_ci_variables
from ..tosca_plugins.cloudmap_defs import (
    CommonMetadata,
    EntitySchema,
    HostConfig,
    Instantiation,
    PipelineArtifact,
    PipelineRunProperties,
    PipelineVariable,
    Repository,
    RepositoryStatus,
    TypeRefConstraint,
    TypeRefs,
    get_repository_url,
)
from ..yamlloader import urlopen
from .host import (
    ReportedMetadata,
    ReportedRepository,
    RepositoryHost,
    map_ci_status,
)

if TYPE_CHECKING:
    from . import Directory

logger = getLogger("unfurl")

# SPDX ids that aren't all upper case, by GitLab's key for them: the id
# lower-cased
_MIXED_CASE_SPDX_IDS = {
    spdx_id.lower(): spdx_id
    for spdx_id in (
        "Apache-2.0",
        "Artistic-2.0",
        "BlueOak-1.0.0",
        "BSD-2-Clause",
        "BSD-2-Clause-Patent",
        "BSD-3-Clause",
        "BSD-3-Clause-Clear",
        "BSD-4-Clause",
        "LPPL-1.3c",
        "MulanPSL-2.0",
        "ODbL-1.0",
        "PostgreSQL",
        "Unlicense",
        "Vim",
        "Zlib",
    )
}


def _spdx_license(project: Project) -> str:
    """The SPDX id of the license GitLab detected in ``project`` (fetched with
    ``license=True``), or "" if it found none it could name."""
    detected = project.attributes.get("license") or {}
    key = detected.get("key", "")
    if not key or key == "other":
        return ""
    return _MIXED_CASE_SPDX_IDS.get(key, key.upper())


def _project_status(project: Project) -> Optional[RepositoryStatus]:
    # marked_for_deletion_at (marked_for_deletion_on before GitLab 16) is only
    # set while a delayed deletion is pending
    attributes = project.attributes
    if attributes.get("marked_for_deletion_at") or attributes.get(
        "marked_for_deletion_on"
    ):
        return "deleted"
    if attributes.get("archived"):
        return "archived"
    return None


def _pull_mirror_of(project: Project) -> str:
    """The repository ``project`` pull-mirrors, without credentials, or "".

    GitLab reports ``mirror`` and ``import_url`` only to a project's
    maintainers, on instances with pull mirroring.
    """
    import_url = project.attributes.get("import_url")
    if not project.attributes.get("mirror") or not import_url:
        return ""
    parts = urlparse(import_url)
    host = parts.netloc.rpartition("@")[2]
    return get_repository_url(parts._replace(netloc=host).geturl())


def _clean_ci_var(envvar):
    envvar = envvar.copy()
    envvar.pop("project_id")
    envvar.pop("id")
    envvar.pop("secret_value")
    return envvar


class GitlabManager(RepositoryHost):
    def __init__(
        self,
        name: str,
        config: HostConfig,
        namespace: str = "",
        repo_filter: str = "",
        logger=logger,
    ) -> None:
        url = config["url"]
        parts = urlparse(url)
        user, sep, host = parts.netloc.rpartition("@")
        if sep and ":" in user:
            user, colon, token = user.partition(":")
        else:
            token = None
        # Prioritize URL credentials over config credentials
        self.user = user or config.get("user")
        self.token = token or config.get("password")
        # namespace can be provided in the URL path or as a parameter
        namespace = namespace or parts.path.strip("/")
        super().__init__(name, namespace, repo_filter, logger, config)
        self.visibility = config.get("visibility", "any")
        self.save_internal = bool(config.get("save_internal"))
        if self.canonical_url:
            self.hostname = urlparse(self.canonical_url).netloc
        else:
            self.hostname = host
        url = parts._replace(netloc=host, path="").geturl()
        self.gitlab = gitlab.Gitlab(url, private_token=self.token)
        self.logger.info(f"connecting to {self.gitlab.url} namespace {self.path}")
        if self.token:
            self.logger.debug("authenticating with user %s and a token", self.user)
            self.gitlab.auth()

    def _get_project_visibility(self, project: Project):
        if self.token:
            return project.visibility
        else:
            # public api calls will not have this attribute but we can assume it is public in that case
            return "public"

    def from_host(self, directory: Directory) -> int:
        """
        Update the directory with projects on this gitlab instance.
        If the directory has local repositories associated with it, update those repositories too.
        """
        if self.repo_filter and self.repo_filter[0] != "!":
            self.import_project_url(self.repo_filter, directory, download=True)
            return 1
        if self.path:
            group = self._get_group(self.path)
            if not group:
                raise Exception(f"Group {self.path} not found")
            return self._import_group_from_host(group, directory)
        else:
            projects = self.gitlab.projects.list(iterator=True)
            return self._import_projects_from_host(projects, directory)

    def _import_group_from_host(self, group: Group, directory: Directory) -> int:
        # XXX add/update namespace in cloudmap
        projects = group.projects.list(iterator=True)
        self.logger.info(f"importing group {group.full_path}")
        count = self._import_projects_from_host(projects, directory)
        for subgroup in group.subgroups.list(iterator=True):
            count += self._import_group_from_host(
                self.gitlab.groups.get(subgroup.id), directory
            )
        return count

    def import_project_url(
        self,
        url: str,
        directory: Directory,
        download: bool,
    ) -> Repository:
        project = self.gitlab.projects.get(self.extract_project_path(url), license=True)
        return self._import_project(project, directory, download)

    def _import_projects_from_host(
        self, projects: Iterable[RESTObject], directory: Directory
    ) -> int:
        # XXX delete removed projects
        count = 0
        for p in projects:
            if self.repo_filter:
                git_url = self.canonize(cast(Project, p).http_url_to_repo)
                if not self.match_repo_filter(git_url):
                    self.logger.trace(
                        "skipping %s, doesn't match %s", git_url, self.repo_filter
                    )
                    continue
            dest_proj: Project = self.gitlab.projects.get(p.id, license=True)
            if (
                self.visibility == "public"
                and self._get_project_visibility(dest_proj) != "public"
            ):
                continue
            try:
                dest_proj.default_branch
            except AttributeError:
                # project without repositories will throw error, skip those
                self.logger.warning(
                    f"skipping project {dest_proj.web_url}, it doesn't have a git repository"
                )
                continue
            self._import_project(dest_proj, directory, True)
            count += 1
        return count

    def _import_project(
        self,
        dest_proj: Project,
        directory: Directory,
        download: bool,
    ) -> Repository:
        fields, metadata = self.gitlab_project_fields(dest_proj)
        previous = directory.context.get_repository(fields["url"])
        r = self.reported_record(fields, metadata, previous)
        self._record_move(r, directory)
        directory.before_analysis(r)
        directory.context.add_record(r)
        directory.note_fork(r)
        if download:
            # add remote branches to local repository
            # XXX pull mirror = True and merge all branches not just main?
            remote_url = self.git_url_with_auth(dest_proj)
            self._fetch_and_analyze_repo(r, directory, previous, remote_url)
        return r

    def _get_projects_from_group(self, group, projects):
        for p in group.projects.list(iterator=True):
            projects[p.path_with_namespace][0] = p  # type: ignore
        for subgroup in group.subgroups.list(iterator=True):
            self._get_projects_from_group(self.gitlab.groups.get(subgroup.id), projects)

    def _sync_project_to_host(
        self,
        dest: Optional[Project],
        repo_info: Repository,
        dest_group: Group,
        directory: Directory,
        force: bool,
    ) -> None:
        try:
            name = repo_info.name
            if dest:
                # if both exist, update any changed metadata
                self.update_project_metadata(repo_info, dest)
            else:
                if self.dryrun:
                    self.logger.info("dry run: would have created project %s", name)
                    return
                # create the project
                dest = self.create_project(repo_info, dest_group)
        except Exception:
            self.logger.error(
                "Unexpected error updating project metadata for %s",
                name,
                exc_info=True,
            )
            return
        assert dest
        if directory.repos_root:
            remote_url = self.git_url_with_auth(dest)
            repo = directory.find_repo(dest.http_url_to_repo, self.name)
            self._push_to_host(repo, repo_info, directory, remote_url, force)

    def to_host(self, directory: Directory, merge: bool, force: bool) -> bool:
        """
        Create or update projects in a gitlab instance.
        If the target project has changed, update the records.

        Push the local clones that are ahead of the host; with ``force``, also
        those behind or diverged from it, after merging its branch with the
        "ours" strategy.

        Returns True has a change was made to the repository host.
        """
        # filter repositories to only ones that match the path
        repositories = [
            r for r in directory.context.find_repositories() if self.has_repository(r)
        ]

        dest_path = self.path
        op_name = "sync" if merge else "export"
        self.logger.info(f"{op_name}ing to {dest_path or self.hostname}")
        if not repositories:
            self.logger.info("no matching repositories to " + op_name)
            return False

        dest_group = self.ensure_group(dest_path)
        if not dest_group:
            self.logger.info("%s doesn't exist", dest_path)
            return False
        # XXX look up Namespace and sync it?

        projects = cast(
            Dict[str, Tuple[Optional[Project], Optional[Repository]]],
            collections.defaultdict(lambda: [None, None]),
        )
        self._get_projects_from_group(dest_group, projects)
        for r in repositories:
            projects[r.path][1] = r  # type: ignore

        for name in projects:
            dest, repo_info = projects[name]
            if repo_info:
                self._sync_project_to_host(
                    dest, repo_info, dest_group, directory, force
                )

            # XXX: delete extra projects when ready:
            # self.gitlab.projects.get(dest.id).delete()
            if not repo_info and dest:
                self.logger.info(
                    "%s is on %s but not in the cloud map; skipping",
                    dest.path_with_namespace,
                    self.name,
                )
        return True

    def git_url_with_auth(self, project: Project) -> str:
        if not self.token:
            return project.http_url_to_repo
        scheme, sep, url = project.http_url_to_repo.rpartition("://")
        return f"{scheme}://{self.user}:{self.token}@{url}"

    # only fetch group, don't create it
    def _get_group(self, path: str) -> Optional[Group]:
        try:
            return cast(Group, self.gitlab.groups.get(path))
        except Exception:
            return None

    def ensure_group(self, path: str) -> Optional[Group]:
        """Get or create the given group in the Gitlab instance"""
        gitlab = self.gitlab
        assert path
        self.logger.info(f"ensuring group {path} on {gitlab.url}")

        # see if group exists first
        group = self._get_group(path)
        if self.dryrun:
            return group

        # create if missing
        if group is None:
            parent: Optional[Group] = None
            path_so_far = []

            for name in path.split("/"):
                path_so_far.append(name)
                group = self._get_group("/".join(path_so_far))

                # create group if missing
                if group is None:
                    full_path = "/".join(path_so_far)
                    self.logger.info(f"creating group {full_path}")
                    params = {"name": name, "path": name, "visibility": "public"}
                    if parent:
                        params["parent_id"] = parent.id

                    self.gitlab.groups.create(params)
                    # make sure group is populated
                    group = self.gitlab.groups.get(full_path)

                parent = group
        assert group
        return group

    def create_project(self, repo_info: Repository, dest_group: Group) -> Project:
        self.logger.info(f"creating project {repo_info.path}")

        namespace, project_path = os.path.split(repo_info.path)
        if namespace != self.path:
            dest_group = self.ensure_group(namespace)  # type: ignore
            assert dest_group
        proj_data = {
            "name": repo_info.name,
            "path": project_path,
            "namespace_id": dest_group.id,
            "description": repo_info.metadata.description,
            "topics": repo_info.metadata.topics,
            "default_branch": repo_info.default_branch,
            "visibility": "private" if repo_info.private else "public",
        }

        new_project = cast(Project, self.gitlab.projects.create(proj_data))

        if repo_info.metadata.thumbnail_url:
            try:
                # XXX if we have credentials for this host, add them so we can we try to access non-public avatars
                # if self.visibility != "public":
                #   gl = get_gl_for_host(repo_info.metadata.thumbnail_url)
                #   if gl:
                #     response = gl.session.get(thumbnail_url)
                #     avatar = response.content
                avatar = urlopen(repo_info.metadata.thumbnail_url).read()
            except Exception:
                self.logger.error(
                    "Error retrieving avatar at %s",
                    repo_info.metadata.thumbnail_url,
                    exc_info=True,
                )
            else:
                new_project.avatar = avatar
                new_project.save()

        if repo_info.metadata.ci_variables and self.save_internal:
            set_ci_variables(new_project, repo_info.metadata.ci_variables.values())
        return new_project

    def update_project_metadata(
        self, repo_info: Repository, dest: gitlab.base.RESTObject
    ) -> bool:
        """Update the project's description, topics and visibility, and with
        ``save_internal`` its CI variables, from ``repo_info``, leaving alone
        each one the record doesn't have. A dry run only logs what would
        change."""
        dest_proj: Project = self.gitlab.projects.get(dest.id)
        changes: List[str] = []
        description = repo_info.metadata.description
        topics = repo_info.metadata.topics
        visibility = (
            None
            if repo_info.private is None
            else "private" if repo_info.private else "public"
        )
        set_description = bool(description) and dest_proj.description != description
        if set_description:
            changes.append("description")
        set_topics = bool(topics) and dest_proj.topics != topics
        if set_topics:
            changes.append(f"topics {dest_proj.topics} → {topics}")
        set_visibility = visibility is not None and dest_proj.visibility != visibility
        if set_visibility:
            changes.append(f"visibility {dest_proj.visibility} → {visibility}")
        attributes_changed = bool(changes)
        local_vars = {}
        if repo_info.metadata.ci_variables and self.save_internal:
            # update or add ci vars recorded in the cloudmap
            local_vars = repo_info.metadata.ci_variables.copy()
            for envvar in yield_ci_variables(dest_proj):
                local_var = local_vars.pop(envvar["key"], None)
                # XXX if not local_var:  project.variables.delete(envvar)
                if local_var and _clean_ci_var(envvar) != local_var:
                    envvar.update(local_var)
                    local_vars[envvar["key"]] = envvar  # add it back
            if local_vars:
                # names only: the values can be secrets
                changes.append("CI variables " + ", ".join(sorted(local_vars)))
        self._report_project_update(repo_info.name, changes)
        if self.dryrun:
            return False
        changed = False
        if attributes_changed:
            if set_description:
                dest_proj.description = description
            if set_topics:
                dest_proj.topics = topics
            if set_visibility:
                dest_proj.visibility = visibility
            try:
                dest_proj.save()
                changed = True
            except Exception:
                self.logger.error("failed to save %s", dest_proj.path, exc_info=True)
        if local_vars:
            changed = True
            set_ci_variables(dest_proj, local_vars.values())
        return changed

    def gitlab_project_to_repository(self, project: Project) -> Repository:
        return self.reported_record(*self.gitlab_project_fields(project))

    def gitlab_project_fields(
        self, project: Project
    ) -> Tuple[ReportedRepository, ReportedMetadata]:
        """What GitLab reports about ``project``: a repository record's fields
        and its metadata's."""
        self.logger.verbose("getting %s", project.http_url_to_repo)
        forked_from = getattr(project, "forked_from_project", None)
        # https://docs.gitlab.com/ee/api/projects.html#get-single-project
        metadata = ReportedMetadata(
            description=project.description,
            topics=project.topics,
            spdx_licenses=_spdx_license(project),
            homepage_url=self.canonize(project.web_url),
            # these urls point to the instance's uploaded files and aren't portable
            thumbnail_url=project.avatar_url
            if self.save_internal and project.avatar_url
            else "",
            issues_url=self.canonize(project.web_url + "/-/issues")
            if getattr(project, "issues_enabled", False)
            else "",
            ci_variables={
                envvar["key"]: _clean_ci_var(envvar)
                for envvar in yield_ci_variables(project)
            }
            if self.visibility != "public" and self.save_internal
            else None,
        )
        git_url = project.http_url_to_repo
        protocols = [urlparse(git_url).scheme]
        if project.ssh_url_to_repo:
            protocols.append("ssh")
        fields = ReportedRepository(
            url=self.canonize(git_url),
            path=project.path_with_namespace,
            name=project.name,
            protocols=protocols,
            internal_id=str(project.get_id()) if self.save_internal else None,
            project_url=self.canonize(project.web_url),
            fork_of=get_repository_url(self.canonize(forked_from["http_url_to_repo"]))
            if forked_from
            else None,
            private=self._get_project_visibility(project) != "public",
            status=_project_status(project),
            moved_to=None,
            default_branch=project.default_branch,
            branches=self._branches(project),
            tags={
                t.name: t.commit["id"]
                for t in islice(
                    project.tags.list(per_page=100, iterator=True), self.MAX_GIT_REFS
                )
            },
        )
        mirror_of = _pull_mirror_of(project)
        if mirror_of:
            fields["mirror_of"] = mirror_of
        return fields, metadata

    def _branches(self, project: Project) -> Dict[str, str]:
        """The project's branches, capped at ``MAX_GIT_REFS``.

        The cap takes whatever the API lists first -- alphabetical order for
        GitLab -- so on a project with enough branches it can drop the default
        one, which is the branch consumers actually need (`get_default_branch`,
        and the sync's `find_mismatched_repo` comparison). Fetch that one
        explicitly when the cap misses it.
        """
        branches = {
            b.name: b.commit["id"]
            for b in islice(
                project.branches.list(per_page=100, iterator=True),
                self.MAX_GIT_REFS,
            )
        }
        default = project.default_branch
        if default and default not in branches:
            branches[default] = project.branches.get(default).commit["id"]
        return branches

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
        limit = limit or self.DEFAULT_PIPELINE_LIMIT
        project_path = self.extract_project_path(repo_info.url)
        project = self.gitlab.projects.get(project_path)

        # GitLab projects have a single CI config file (defaults to
        # `.gitlab-ci.yml`); used both for the workflow_file filter and as the
        # `source` matched against PipelineRunAnalyzer subclasses.
        ci_path = getattr(project, "ci_config_path", "") or ".gitlab-ci.yml"
        if workflow_file and ci_path != workflow_file:
            # The requested workflow_file doesn't match; no matching runs.
            return

        kwargs: Dict[str, Any] = {}
        if ref:
            kwargs["ref"] = ref
        if commit:
            kwargs["sha"] = commit
        # GitLab's pipelines `status` filter takes a single value; let the API
        # filter when exactly one status is requested.
        if status and len(status) == 1:
            kwargs["status"] = status[0]
        # GitLab's `source` filter (pipeline trigger) takes a single value.
        if trigger and len(trigger) == 1:
            kwargs["source"] = trigger[0]

        pipelines = project.pipelines.list(
            order_by="id", sort="desc", iterator=True, **kwargs
        )

        count = 0
        for pipeline in pipelines:
            if limit and count >= limit:
                break
            # Client-side filter for the multi-status case (a no-op when the
            # API already filtered). The list item carries `.status`, so we
            # skip the extra full fetch for non-matching pipelines.
            if status and getattr(pipeline, "status", None) not in status:
                continue
            # Client-side trigger filter for the multi-value case. List items
            # carry `.source`, so we can avoid the full fetch here too.
            if (
                trigger
                and len(trigger) > 1
                and getattr(pipeline, "source", None) not in trigger
            ):
                continue
            full_pipeline = project.pipelines.get(pipeline.id)

            properties = _gitlab_pipeline_properties(
                project, full_pipeline, self.save_internal
            )

            # For merge-request pipelines the ref is
            # `refs/merge-requests/<iid>/head`; construct the MR URL from
            # the extracted iid and use it as the discussion link.
            discussion_url = ""
            mr_match = re.match(
                r"refs/merge-requests/(\d+)/head", full_pipeline.ref or ""
            )
            if mr_match:
                discussion_url = (
                    f"{project.web_url}/-/merge_requests/{mr_match.group(1)}"
                )
            instantiation = Instantiation(
                url=full_pipeline.web_url,
                type=TypeRefs({
                    EntitySchema.GitLabPipelineRun: TypeRefConstraint(
                        properties=cast(Dict[str, Any], properties),
                        status=map_ci_status(full_pipeline.status),
                    )
                }),
                source=repo_info.artifact_url(".gitlab-ci.yml"),
                source_ref=full_pipeline.ref,
                source_revision=full_pipeline.sha,
                revision=full_pipeline.sha,
                metadata=CommonMetadata(
                    title=f"Pipeline #{full_pipeline.id}",
                    description=f"{properties['trigger']}: {properties['status']}",
                    # `created` records when the run finished (RFC 3339).
                    created=properties.get("finished_at", ""),
                    discussion_url=discussion_url,
                ),
            )
            if directory is not None:
                self._run_pipeline_analyzer(
                    directory, repo_info, instantiation, full_pipeline, ci_path
                )
            count += 1
            yield instantiation


def _gitlab_pipeline_properties(
    project: Any, full_pipeline: Any, save_variables: bool = False
) -> PipelineRunProperties:
    """Extract properties from a GitLab pipeline for the CIRun type constraint.

    Pipeline variables are the externally-supplied inputs to a pipeline
    (manual-run form, trigger tokens, scheduled-pipeline variables, API
    ``variables``). Their values come back in cleartext and may contain
    secrets, and the cloudmap is committed to git, so they're only
    collected when ``save_variables`` is set (driven by the host's
    ``save_internal`` option).
    """
    artifacts: List[PipelineArtifact] = []
    artifacts_expire_at = ""
    variables: List[PipelineVariable] = []

    # Fetch job-level artifacts
    try:
        jobs = full_pipeline.jobs.list(get_all=True)
        for job in jobs:
            job_artifacts = getattr(job, "artifacts", None)
            if job_artifacts:
                expire_at = str(getattr(job, "artifacts_expire_at", "") or "")
                for art in job_artifacts:
                    artifacts.append(
                        PipelineArtifact(
                            name=f"{job.name}/{art.get('filename', '')}",
                            url=f"{project.web_url}/-/jobs/{job.id}/artifacts/download",
                            size=art.get("size", 0),
                            expires_at=expire_at,
                        )
                    )
                if not artifacts_expire_at and expire_at:
                    artifacts_expire_at = expire_at
    except Exception:
        pass

    # Fetch pipeline variables (GitLab only). These can hold secrets, so
    # only collect them when the host opts in via `save_internal`.
    if save_variables:
        try:
            raw_variables = full_pipeline.variables.list(get_all=True)
            variables = [
                PipelineVariable(key=v.key, value=v.value) for v in raw_variables
            ]
        except Exception:
            pass

    # GitLab pipeline `user` is a raw dict (name/username/...).
    user = getattr(full_pipeline, "user", None)
    actor = user.get("username", "") if isinstance(user, dict) else ""

    # pipeline variables — the variables passed when that specific pipeline was created (manual "Run pipeline"
    # form inputs, trigger-token variables, scheduled-pipeline variables, API variables).
    return PipelineRunProperties(
        id=full_pipeline.id,
        run_number=getattr(full_pipeline, "iid", 0) or 0,
        status=getattr(full_pipeline, "status", "") or "",
        log_url=full_pipeline.web_url,
        trigger=getattr(full_pipeline, "source", "") or "",
        actor=actor,
        artifacts=artifacts,
        artifacts_expire_at=artifacts_expire_at,
        variables=variables,
        # GitLab returns RFC 3339 strings for timestamps already.
        created_at=getattr(full_pipeline, "created_at", "") or "",
        started_at=getattr(full_pipeline, "started_at", "") or "",
        finished_at=getattr(full_pipeline, "finished_at", "") or "",
        committed_at=getattr(full_pipeline, "committed_at", "") or "",
    )
