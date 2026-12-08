# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""GitHub repository host support for cloud maps.

Implements :py:class:`GithubManager`, the :py:class:`~unfurl.cloudmap.RepositoryHost`
that syncs a cloud map with GitHub (or GitHub Enterprise) via ``PyGithub``.
``PyGithub`` is an optional dependency: when it isn't installed
``GithubManager`` is ``None`` and callers are expected to check for it.
"""

from __future__ import annotations

from itertools import islice
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Tuple, Union, cast
from urllib.parse import urlparse

from ..logs import getLogger
from ..tosca_plugins.cloudmap_defs import (
    CommonMetadata,
    EntitySchema,
    HostConfig,
    Instantiation,
    PipelineArtifact,
    PipelineRunProperties,
    Repository,
    TypeRefConstraint,
    TypeRefs,
    get_repository_url,
)
from .host import (
    ReportedMetadata,
    ReportedRepository,
    RepositoryHost,
    map_ci_status,
)

if TYPE_CHECKING:
    from . import Directory

logger = getLogger("unfurl")


def _github_run_properties(run: "WorkflowRun") -> PipelineRunProperties:
    """Extract properties from a GitHub workflow run for the CIRun type constraint."""
    artifacts: List[PipelineArtifact] = []
    artifacts_expire_at = ""

    # Fetch artifacts
    try:
        for art in run.get_artifacts():
            expire_str = str(art.expires_at) if art.expires_at else ""
            artifacts.append(
                PipelineArtifact(
                    name=art.name,
                    url=art.archive_download_url,
                    size=art.size_in_bytes,
                    expires_at=expire_str,
                )
            )
            if not artifacts_expire_at and expire_str:
                artifacts_expire_at = expire_str
    except Exception:
        pass

    actor = run.actor.login if getattr(run, "actor", None) else ""
    # The workflow-run payload embeds head_commit with a top-level
    # `timestamp`; PyGithub doesn't surface it as a typed attribute, so
    # read it from the already-loaded raw data (no extra request).
    committed_at = ""
    try:
        head_commit = run.raw_data.get("head_commit") or {}
        committed_at = head_commit.get("timestamp", "") or ""
    except Exception:
        pass

    pp = PipelineRunProperties(
        id=run.id,
        run_number=getattr(run, "run_number", 0) or 0,
        # `conclusion` is the outcome once completed (success/failure/...);
        # fall back to `status` (queued/in_progress) while still running.
        status=getattr(run, "conclusion", "") or getattr(run, "status", "") or "",
        log_url=run.logs_url,
        trigger=getattr(run, "event", "") or "",
        actor=actor,
        artifacts=artifacts,
        artifacts_expire_at=artifacts_expire_at,
    )
    # PyGithub returns datetimes; emit RFC 3339 strings, skipping None.
    if committed_at:
        pp["committed_at"] = committed_at
    if run.created_at:
        pp["created_at"] = run.created_at.isoformat()
    if run.run_started_at:
        pp["started_at"] = run.run_started_at.isoformat()
    if run.updated_at:
        pp["finished_at"] = run.updated_at.isoformat()
    return pp


# PyGithub is optional - only needed for GitHub integration
try:
    import github
    from github import Github, GithubException, Auth
    from github.Repository import Repository as GithubRepository
    from github.Organization import Organization as GithubOrganization
    from github.NamedUser import NamedUser
    from github.AuthenticatedUser import AuthenticatedUser
    from github.WorkflowRun import WorkflowRun
except ImportError:
    github = None  # type:ignore[assignment]
    GithubManager = None  # type:ignore[no-redef]
else:

    class GithubManager(RepositoryHost):  # type:ignore[no-redef]
        """GitHub repository host manager using PyGithub API."""

        def __init__(
            self,
            name: str,
            config: HostConfig,
            namespace: str = "",
            repo_filter: str = "",
            logger=logger,
        ) -> None:
            super().__init__(name, namespace, repo_filter, logger, config)
            self.visibility = config.get("visibility", "any")
            self.save_internal = config.get("save_internal", False)

            # Parse URL to extract hostname and base_url for GitHub Enterprise support
            url = config.get("url", "https://github.com")

            # Parse URL - supports both github.com and GitHub Enterprise
            # Prioritize URL credentials over config credentials
            if url:
                parsed_url = urlparse(url)
                # Extract token from URL if embedded (https://user:token@github.com)
                self.user = parsed_url.username or config.get("user", "")
                self.token = parsed_url.password or config.get("password", "")

                # Extract hostname
                self.hostname = parsed_url.hostname or "github.com"

                # Construct base URL for API
                if self.hostname == "github.com":
                    self.base_url = "https://github.com"
                else:
                    # GitHub Enterprise requires /api/v3 path
                    self.base_url = f"{parsed_url.scheme}://{self.hostname}"
            else:
                self.user = config.get("user", "")
                self.token = config.get("password", "")
                self.hostname = "github.com"
                self.base_url = "https://github.com"

            # Initialize PyGithub client
            if self.token:
                auth = Auth.Token(self.token)
                if self.hostname == "github.com":
                    self.github: Github = Github(auth=auth)
                else:
                    # GitHub Enterprise requires base_url with /api/v3
                    self.github = Github(base_url=f"{self.base_url}/api/v3", auth=auth)
            else:
                # No auth - can only access public repos
                if self.hostname == "github.com":
                    self.github = Github()
                else:
                    self.github = Github(base_url=f"{self.base_url}/api/v3")

        def _get_organization(self, path: str) -> Optional[GithubOrganization]:
            """Get organization without creating it (helper for checking existence)."""
            try:
                return self.github.get_organization(path)
            except GithubException:
                return None

        def import_project_url(
            self,
            url: str,
            directory: Directory,
            download: bool,
        ) -> Repository:
            repo = self.github.get_repo(self.extract_project_path(url))
            return self._import_repository(repo, directory, download)

        def github_repository_to_repository(
            self, repo: "GithubRepository"
        ) -> Repository:
            """Convert PyGithub Repository object to cloudmap Repository dataclass."""
            return self.reported_record(*self.github_repository_fields(repo))

        def github_repository_fields(
            self, repo: "GithubRepository"
        ) -> Tuple[ReportedRepository, ReportedMetadata]:
            """What GitHub reports about ``repo``: a repository record's fields
            and its metadata's."""
            protocols = ["https"]
            if repo.ssh_url:
                protocols.append("ssh")
            # note: skipping thumbnail_url for GitHub, projects don't have thumbnails (only owners)
            metadata = ReportedMetadata(
                description=repo.description or "",
                topics=repo.get_topics(),
                # NOASSERTION: a license GitHub couldn't identify
                spdx_licenses=repo.license.spdx_id
                if repo.license and repo.license.spdx_id != "NOASSERTION"
                else "",
                homepage_url=repo.homepage or "",
                issues_url=self.canonize(repo.html_url + "/issues")
                if repo.has_issues
                else "",
            )
            fields = ReportedRepository(
                url=self.canonize(repo.clone_url),
                path=f"{repo.owner.login}/{repo.name}",
                name=repo.name,
                protocols=protocols,
                internal_id=str(repo.id) if self.save_internal else None,
                project_url=self.canonize(repo.html_url),
                fork_of=get_repository_url(self.canonize(repo.parent.clone_url))
                if repo.fork and repo.parent
                else None,
                private=repo.private,
                status="archived" if repo.archived else None,
                moved_to=None,
                default_branch=repo.default_branch or "main",
                branches=self._branches(repo),
                tags={
                    t.name: t.commit.sha
                    for t in islice(repo.get_tags(), self.MAX_GIT_REFS)
                },
            )
            return fields, metadata

        def git_url_with_auth(self, repo: GithubRepository) -> str:
            """Generate authenticated git URL for PyGithub Repository."""
            clone_url = repo.clone_url
            if self.token:
                # GitHub documents x-access-token as the user with the token as
                # the password for app installation tokens; for a personal
                # access token the user is ignored
                parsed = urlparse(clone_url)
                return f"{parsed.scheme}://x-access-token:{self.token}@{parsed.hostname}{parsed.path}"
            return clone_url

        def get_owner(
            self, path: str
        ) -> Optional[Union[GithubOrganization, AuthenticatedUser, NamedUser]]:
            """Get organization or user. Cannot create organizations via GitHub API."""
            if not path:
                # Return authenticated user
                return self.github.get_user()
            # Try to get organization or named user
            try:
                return self.github.get_organization(path)
            except GithubException as e:
                if e.status == 404:
                    try:
                        return self.github.get_user(path)
                    except GithubException as e:
                        if e.status == 404:
                            self.logger.error(f"GitHub org or user '{path}' not found")
                        else:
                            self.logger.error(
                                f"Error fetching Github user '{path}'", exc_info=True
                            )
                        return None
                self.logger.error(f"Error fetching GitHub org '{path}'", exc_info=True)
                return None

        def _import_repositories_from_host(
            self, repos: Iterable[GithubRepository], directory: Directory
        ) -> int:
            """Import multiple repositories from GitHub into directory."""
            count = 0
            for repo in repos:
                # Filter by repo_filter if set
                if self.repo_filter:
                    git_url = self.canonize(repo.clone_url)
                    if not self.match_repo_filter(git_url):
                        self.logger.trace(
                            "skipping %s, doesn't match %s", git_url, self.repo_filter
                        )
                        continue

                # Filter by visibility if needed
                if self.visibility == "public" and repo.private:
                    continue
                self._import_repository(repo, directory, True)
                count += 1
            return count

        def _import_repository(
            self,
            repo: GithubRepository,
            directory: Directory,
            download: bool,
        ) -> Repository:
            fields, metadata = self.github_repository_fields(repo)
            previous = directory.context.get_repository(fields["url"])
            repo_info = self.reported_record(fields, metadata, previous)
            self._record_move(repo_info, directory)
            directory.before_analysis(repo_info)
            directory.context.add_record(repo_info)
            directory.note_fork(repo_info)
            if download:
                # add remote branches to local repository
                # XXX pull mirror = True and merge all branches not just main?
                remote_url = self.git_url_with_auth(repo)
                self._fetch_and_analyze_repo(
                    repo_info, directory, previous, remote_url
                )
            self.logger.debug(f"Imported GitHub repo: {repo.full_name}")
            return repo_info

        def _branches(self, repo: GithubRepository) -> Dict[str, str]:
            """The repository's branches, capped at ``MAX_GIT_REFS``.

            The cap takes whatever the API lists first, so on a repository
            with enough branches it can drop the default one -- the branch
            consumers actually need. Fetch that one explicitly when the cap
            misses it.
            """
            branches = {
                b.name: b.commit.sha
                for b in islice(repo.get_branches(), self.MAX_GIT_REFS)
            }
            default = repo.default_branch
            if default and default not in branches:
                branches[default] = repo.get_branch(default).commit.sha
            return branches

        def from_host(self, directory: Directory) -> int:
            """Fetch repositories from GitHub and sync to cloudmap."""
            if self.repo_filter and self.repo_filter[0] != "!":
                self.import_project_url(self.repo_filter, directory, download=True)
                return 1
            group = self.get_owner(self.path)
            if group:
                repos = group.get_repos()
                return self._import_repositories_from_host(repos, directory)
            return 0

        def create_project(
            self,
            repo_info: Repository,
            dest_group: Union[GithubOrganization, AuthenticatedUser],
        ) -> GithubRepository:
            """Create new GitHub repository."""
            name = repo_info.name
            description = repo_info.metadata.description or ""
            # a record not recorded as private is public
            private = bool(repo_info.private)

            # Create repo in organization or user
            repo = dest_group.create_repo(
                name=name,
                description=description,
                private=private,
                auto_init=False,
            )
            self.logger.info(f"Created GitHub repo: {dest_group.login}/{name}")

            # Update metadata (topics, etc.)
            self.update_project_metadata(repo_info, repo)

            return repo

        def update_project_metadata(
            self, repo_info: Repository, dest: GithubRepository
        ) -> bool:
            """Update the repository's description, topics and visibility from
            ``repo_info``. A dry run only logs what would change."""
            changes: List[str] = []
            description = repo_info.metadata.description
            set_description = bool(description) and description != dest.description
            if set_description:
                changes.append("description")
            topics = repo_info.metadata.topics
            set_topics = False
            if topics:
                current_topics = dest.get_topics()
                set_topics = set(topics) != set(current_topics)
                if set_topics:
                    changes.append(f"topics {sorted(current_topics)} → {sorted(topics)}")
            # the visibility to set, if it changes
            private = (
                repo_info.private
                if repo_info.private is not None and repo_info.private != dest.private
                else None
            )
            if private is not None:
                changes.append(
                    "visibility "
                    + ("private → public" if dest.private else "public → private")
                )
            self._report_project_update(repo_info.name, changes)
            if self.dryrun:
                return False
            if set_description:
                dest.edit(description=description)
            if set_topics:
                dest.replace_topics(topics)
            if private is not None:
                dest.edit(private=private)
            return bool(changes)

        def to_host(self, directory: Directory, merge: bool, force: bool) -> bool:
            """
            Create or update projects on GitHub.
            If the target project has changed, update the records.

            Push the local clones that are ahead of the host; with ``force``, also
            those behind or diverged from it, after merging its branch with the
            "ours" strategy.

            Returns True has a change was made to the repository host.
            """

            # Filter repos that belong to this host
            matching_repos = [
                r for r in directory.context.find_repositories() if self.has_repository(r)
            ]
            if not matching_repos:
                self.logger.info("No matching repositories to sync to GitHub")
                return False

            # check if organization/user exists
            dest_group = self.get_owner(self.path)
            if not dest_group:
                self.logger.error(f"Failed to get GitHub destination: {self.path}")
                return False

            changed = False
            for repo_info in matching_repos:
                # Check if repo already exists on GitHub
                try:
                    repo = dest_group.get_repo(repo_info.name)
                except GithubException as e:
                    if e.status == 404:
                        # Repo doesn't exist, create it
                        if isinstance(dest_group, NamedUser):
                            auth_user = cast(AuthenticatedUser, self.github.get_user())
                            if auth_user.login == dest_group.login:
                                owner: Union[AuthenticatedUser, GithubOrganization] = (
                                    auth_user
                                )
                            else:
                                self.logger.error(
                                    f"Cannot create repository under user {dest_group.login} - authenticated as {auth_user.login}"
                                )
                                continue
                        else:
                            owner = dest_group
                        if self.dryrun:
                            self.logger.info(
                                "dry run: would have created project %s", repo_info.name
                            )
                            continue
                        repo = self.create_project(repo_info, owner)
                        changed = True
                    else:
                        self.logger.error(
                            f"Error checking GitHub repo {repo_info.name}: {e}"
                        )
                        raise
                else:
                    # Update existing repo
                    if self.update_project_metadata(repo_info, repo):
                        changed = True
                if directory.repos_root:
                    remote_url = self.git_url_with_auth(repo)
                    git_repo = directory.find_repo(repo.clone_url, self.name)
                    self._push_to_host(
                        git_repo, repo_info, directory, remote_url, force
                    )

            return changed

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
            gh_repo = self.github.get_repo(project_path)

            kwargs: Dict[str, Any] = {}
            if ref:
                kwargs["branch"] = ref  # tags too
            if commit:
                kwargs["head_sha"] = commit
            # GitHub's `status` filter takes a single value matched against the
            # run's status OR conclusion; let the API filter when one is given.
            if status and len(status) == 1:
                kwargs["status"] = status[0]
            # GitHub's `event` filter (pipeline trigger) takes a single value.
            if trigger and len(trigger) == 1:
                kwargs["event"] = trigger[0]

            runs = gh_repo.get_workflow_runs(**kwargs)

            status_set = set(status) if status else None
            trigger_set = set(trigger) if trigger else None
            count = 0
            for run in runs:
                if limit and count >= limit:
                    break

                # Client-side filter: skip runs from a different workflow file.
                if workflow_file and run.path != workflow_file:
                    continue

                # Client-side trigger filter for the multi-value case (a no-op
                # when the API already filtered with a single event).
                if trigger_set is not None and run.event not in trigger_set:
                    continue

                # Client-side filter for the multi-status case. GitHub matches a
                # status against either the run status or its conclusion, so do
                # the same here (a no-op when the API already filtered).
                if status_set is not None and not (
                    status_set & {run.status, run.conclusion}
                ):
                    continue

                properties = _github_run_properties(run)

                # The run payload embeds associated pull requests (only
                # for same-repo PRs); use the first as the discussion link.
                discussion_url = ""
                prs = getattr(run, "pull_requests", None) or []
                if prs:
                    base = run.html_url.split("/actions/")[0]
                    discussion_url = f"{base}/pull/{prs[0].number}"

                instantiation = Instantiation(
                    url=run.html_url,
                    type=TypeRefs({
                        EntitySchema.GitHubRun: TypeRefConstraint(
                            properties=cast(Dict[str, Any], properties),
                            status=map_ci_status(run.conclusion or run.status),
                        )
                    }),
                    source=repo_info.artifact_url(
                        run.path
                    ),  # e.g. ".github/workflows/ci.yml"
                    source_ref=run.head_branch,
                    source_revision=run.head_sha,
                    revision=run.head_sha,
                    metadata=CommonMetadata(
                        title=run.name or run.display_title,
                        description=f"{run.event}: {run.conclusion or run.status}",
                        # `created` records when the run finished (RFC 3339).
                        created=properties.get("finished_at", ""),
                        discussion_url=discussion_url,
                    ),
                )
                if directory is not None:
                    self._run_pipeline_analyzer(
                        directory, repo_info, instantiation, run, run.path
                    )
                count += 1
                yield instantiation
