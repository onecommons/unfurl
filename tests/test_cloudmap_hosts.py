"""Cloudmap repository hosts: the GitHub and GitLab managers, syncing and analysis through a host."""

import os
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple
from click.testing import CliRunner
import pytest
from unfurl.__main__ import cli
import git
from unfurl.tosca_plugins.cloudmap_defs import (
    Discovery,
    Repository,
    RepositoryMetadata,
    TypeRefs,
    UpstreamRef,
)
from unfurl.util import UnfurlError
from unfurl.logs import Levels
from unfurl.repo import GitRepo
from functools import partial
from unittest.mock import Mock, patch
from unfurl.cloudmap.host import ReportedMetadata, ReportedRepository
from unfurl.cloudmap.provenance import ProvenanceTrackingContext
from unfurl.cloudmap import (
    CloudMap,
    Directory,
    GitlabManager,
    GithubManager,
    CloudMapDB,
)

from tests.cloudmap_utils import (
    MemoryStore,
)


@pytest.mark.parametrize(
    "attrs, status",
    [
        ({"archived": False}, None),
        ({"archived": True}, "archived"),
        ({"archived": True, "marked_for_deletion_at": "2026-10-01"}, "deleted"),
        ({"archived": False, "marked_for_deletion_on": "2026-10-01"}, "deleted"),
        ({}, None),
    ],
)
def test_gitlab_project_status(attrs, status):
    import gitlab
    from gitlab.v4.objects import Project
    from unfurl.cloudmap.gitlab import _project_status

    manager = gitlab.Gitlab("https://gitlab.example.com").projects
    assert _project_status(Project(manager, {"id": 1, **attrs})) == status


def _cloudmap_on(host_branch: str, commit: bool) -> CloudMap:
    """A cloudmap whose host branch is ``host_branch``, the source branch if
    empty."""
    db = CloudMapDB("", contents=CloudMapDB.make_empty_cloudmap())
    return CloudMap(None, host_branch, commit=commit, db=db)


@pytest.mark.parametrize(
    "host_branch, commit, refused",
    [("hosts/h", False, True), ("hosts/h", True, False), ("", False, False)],
)
def test_a_sync_through_a_host_branch_needs_commit(
    host_branch: str, commit: bool, refused: bool
):
    cloud_map = _cloudmap_on(host_branch, commit)
    with patch.object(CloudMap, "from_host", return_value=False) as from_host, patch.object(
        CloudMap, "to_host", return_value=False
    ) as to_host:
        if refused:
            with pytest.raises(UnfurlError, match="needs --commit"):
                cloud_map.sync(Mock())
            from_host.assert_not_called()
        else:
            cloud_map.sync(Mock())
            to_host.assert_called_once()


@pytest.mark.parametrize(
    "args, refused",
    [
        (["sync", "h"], True),
        (["sync", "h", "--commit"], False),
        (["import", "h"], False),
        (["export", "h"], False),
    ],
)
def test_the_cli_syncs_through_a_host_branch_only_with_commit(
    tmp_path: Path, monkeypatch, args: List[str], refused: bool
):
    monkeypatch.chdir(tmp_path)
    cloud_map = _cloudmap_on("hosts/h", "--commit" in args)
    with patch.object(
        CloudMap, "get_host", return_value=Mock(host_branch="hosts/h")
    ), patch.object(CloudMap, "from_name", return_value=cloud_map), patch.object(
        CloudMap, "from_host", return_value=False
    ) as from_host, patch.object(CloudMap, "to_host", return_value=False):
        result = CliRunner().invoke(cli, ["--home", "", "cloudmap", *args])
    if refused:
        assert result.exit_code != 0
        assert "needs --commit" in str(result.exception)
        from_host.assert_not_called()
    else:
        assert result.exit_code == 0, result.output


@pytest.mark.skipif(GithubManager is None, reason="PyGithub not installed")
class TestGithubManager:
    """Unit tests for GithubManager using mock GitHub API objects."""

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_init_github_com(self, mock_auth, mock_github_class):
        """Test GithubManager initialization with github.com."""
        config = {
            "type": "github",
            "url": "https://github.com",
            "password": "test_token_123",
        }

        manager = GithubManager("test_github", config)

        assert manager.name == "test_github"
        assert manager.hostname == "github.com"
        assert manager.token == "test_token_123"
        assert manager.base_url == "https://github.com"
        mock_auth.Token.assert_called_once_with("test_token_123")
        mock_github_class.assert_called_once()

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_init_github_enterprise(self, mock_auth, mock_github_class):
        """Test GithubManager initialization with GitHub Enterprise."""
        config = {
            "type": "github",
            "url": "https://github.company.com",
            "password": "enterprise_token",
        }

        manager = GithubManager("test_enterprise", config)

        assert manager.hostname == "github.company.com"
        assert manager.base_url == "https://github.company.com"
        # Verify Enterprise API endpoint was used
        call_kwargs = mock_github_class.call_args[1]
        assert call_kwargs["base_url"] == "https://github.company.com/api/v3"

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_has_repository_github_url(self, mock_auth, mock_github_class):
        """Test has_repository identifies GitHub repos correctly."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}
        manager = GithubManager("test", config)

        repo = Repository(
            name="test-repo",
            url="git://github.com/user/test-repo.git",
            path="user/test-repo",
            initial_revision="",
            protocols=["https"],
            default_branch="main",
        )

        assert manager.has_repository(repo)

        repo2 = Repository(
            name="test-repo",
            url="git://gitlab.com/user/test-repo.git",
            path="user/test-repo",
            initial_revision="",
            protocols=["https"],
            default_branch="main",
        )

        assert not manager.has_repository(repo2)

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_github_repository_to_repository(self, mock_auth, mock_github_class):
        """Test conversion from PyGithub Repository to cloudmap Repository."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}
        manager = GithubManager("test", config)

        # Mock PyGithub Repository object
        mock_repo = Mock()
        mock_repo.name = "test-repo"
        mock_repo.full_name = "testuser/test-repo"
        mock_repo.description = "Test repository"
        mock_repo.private = False
        mock_repo.archived = False
        mock_repo.clone_url = "https://github.com/testuser/test-repo.git"
        mock_repo.ssh_url = "git@github.com:testuser/test-repo.git"
        mock_repo.html_url = "https://github.com/testuser/test-repo"
        mock_repo.default_branch = "main"
        mock_repo.homepage = "https://example.com"
        mock_repo.get_topics.return_value = ["python", "testing"]
        mock_repo.id = 12345

        # Mock license
        mock_license = Mock()
        mock_license.spdx_id = "MIT"
        mock_repo.license = mock_license

        # Mock owner
        mock_owner = Mock()
        mock_owner.login = "testuser"
        mock_repo.owner = mock_owner
        mock_repo.has_issues = True

        # Mock branches
        mock_branch_main = Mock()
        mock_branch_main.name = "main"
        mock_branch_main.commit = Mock()
        mock_branch_main.commit.sha = "abc123"

        mock_branch_dev = Mock()
        mock_branch_dev.name = "develop"
        mock_branch_dev.commit = Mock()
        mock_branch_dev.commit.sha = "def456"

        mock_repo.get_branches.return_value = [mock_branch_main, mock_branch_dev]

        # Mock tags
        mock_tag_v1 = Mock()
        mock_tag_v1.name = "v1.0.0"
        mock_tag_v1.commit = Mock()
        mock_tag_v1.commit.sha = "tag123"

        mock_tag_v2 = Mock()
        mock_tag_v2.name = "v2.0.0"
        mock_tag_v2.commit = Mock()
        mock_tag_v2.commit.sha = "tag456"

        mock_repo.get_tags.return_value = [mock_tag_v1, mock_tag_v2]

        # an import overwrites only the metadata reported, so every key must
        # be, even when empty; GitHub has no thumbnails or CI variables
        _, metadata = manager.github_repository_fields(mock_repo)
        assert set(metadata) == ReportedMetadata.__optional_keys__ - {
            "thumbnail_url",
            "ci_variables",
        }

        # Convert to cloudmap Repository
        result = manager.github_repository_to_repository(mock_repo)

        assert result.name == "test-repo"
        assert result.url == "git://github.com/testuser/test-repo.git"
        assert result.path == "testuser/test-repo"
        assert result.private is False
        assert result.status is None
        assert result.default_branch == "main"
        assert result.metadata.description == "Test repository"
        assert result.metadata.topics == ["python", "testing"]
        assert result.metadata.spdx_licenses == "MIT"
        assert result.metadata.homepage_url == "https://example.com"
        assert (
            result.metadata.issues_url == "https://github.com/testuser/test-repo/issues"
        )
        # Verify branches and tags
        assert result.branches == {"main": "abc123", "develop": "def456"}
        assert result.tags == {"v1.0.0": "tag123", "v2.0.0": "tag456"}

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_get_owner_user(self, mock_auth, mock_github_class):
        """Test get_owner returns authenticated user."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}

        # Mock authenticated user
        mock_user = Mock()
        mock_user.login = "testuser"
        mock_github_instance = mock_github_class.return_value
        mock_github_instance.get_user.return_value = mock_user

        manager = GithubManager("test", config, namespace="")

        result = manager.get_owner("")

        assert result == mock_user
        mock_github_instance.get_user.assert_called_once()

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_get_owner_organization(self, mock_auth, mock_github_class):
        """Test get_owner returns organization."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}

        # Mock organization
        mock_org = Mock()
        mock_org.login = "testorg"
        mock_github_instance = mock_github_class.return_value
        mock_github_instance.get_organization.return_value = mock_org

        manager = GithubManager("test", config, namespace="testorg")

        result = manager.get_owner("testorg")

        assert result == mock_org
        mock_github_instance.get_organization.assert_called_once_with("testorg")

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_get_owner_org_not_found(self, mock_auth, mock_github_class):
        """Test get_owner raises error when organization not found."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}

        # Mock GithubException for 404
        from github import GithubException

        mock_exception = GithubException(404, {"message": "Not found"}, None)
        mock_github_instance = mock_github_class.return_value
        mock_github_instance.get_organization.side_effect = mock_exception
        mock_github_instance.get_user.side_effect = mock_exception

        manager = GithubManager("test", config)
        assert manager.get_owner("nonexistent") is None

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_github_repository_to_repository_conversion(
        self, mock_auth, mock_github_class
    ):
        """Test converting PyGithub Repository to cloudmap Repository with all features."""
        config = {
            "type": "github",
            "url": "https://github.com",
            "password": "token",
            "save_internal": True,
        }
        manager = GithubManager("test", config)

        # Mock PyGithub Repository with all features
        mock_owner = Mock()
        mock_owner.login = "testuser"

        mock_license = Mock()
        mock_license.spdx_id = "MIT"

        mock_repo = Mock()
        mock_repo.name = "test-repo"
        mock_repo.full_name = "testuser/test-repo"
        mock_repo.description = "Test repository with all features"
        mock_repo.private = True
        mock_repo.archived = True
        mock_repo.clone_url = "https://github.com/testuser/test-repo.git"
        mock_repo.ssh_url = "git@github.com:testuser/test-repo.git"
        mock_repo.html_url = "https://github.com/testuser/test-repo"
        mock_repo.default_branch = "develop"
        mock_repo.homepage = "https://example.com"
        mock_repo.get_topics.return_value = ["python", "testing"]
        mock_repo.license = mock_license
        mock_owner.avatar_url = "https://avatars.githubusercontent.com/u/12345"
        mock_repo.owner = mock_owner
        mock_repo.has_issues = True
        mock_repo.id = 12345

        # Mock multiple branches
        mock_branch_main = Mock()
        mock_branch_main.name = "main"
        mock_branch_main.commit = Mock()
        mock_branch_main.commit.sha = "abc123def456"

        mock_branch_dev = Mock()
        mock_branch_dev.name = "develop"
        mock_branch_dev.commit = Mock()
        mock_branch_dev.commit.sha = "789ghi012jkl"

        mock_repo.get_branches.return_value = [mock_branch_main, mock_branch_dev]

        # Mock multiple tags
        mock_tag_v1 = Mock()
        mock_tag_v1.name = "v1.0.0"
        mock_tag_v1.commit = Mock()
        mock_tag_v1.commit.sha = "tag111aaa222"

        mock_tag_v2 = Mock()
        mock_tag_v2.name = "v2.0.0"
        mock_tag_v2.commit = Mock()
        mock_tag_v2.commit.sha = "tag333bbb444"

        mock_repo.get_tags.return_value = [mock_tag_v1, mock_tag_v2]

        # an import overwrites only the metadata reported, so every key must
        # be, even when empty; GitHub has no thumbnails or CI variables
        _, metadata = manager.github_repository_fields(mock_repo)
        assert set(metadata) == ReportedMetadata.__optional_keys__ - {
            "thumbnail_url",
            "ci_variables",
        }

        # Convert to cloudmap Repository
        result = manager.github_repository_to_repository(mock_repo)

        # Verify basic properties
        assert result.name == "test-repo"
        assert result.url == "git://github.com/testuser/test-repo.git"
        assert result.path == "testuser/test-repo"
        assert result.private is True
        assert result.status == "archived"
        assert result.default_branch == "develop"
        assert result.metadata.description == "Test repository with all features"
        assert result.metadata.topics == ["python", "testing"]
        assert result.metadata.homepage_url == "https://example.com"
        assert result.metadata.spdx_licenses == "MIT"
        # a license file GitHub couldn't identify
        mock_license.spdx_id = "NOASSERTION"
        _, metadata = manager.github_repository_fields(mock_repo)
        assert metadata["spdx_licenses"] == ""

        # Verify internal_id is saved when save_internal=True
        assert result.internal_id == "12345"

        # Verify branches were correctly extracted
        assert result.branches == {"main": "abc123def456", "develop": "789ghi012jkl"}

        # Verify tags were correctly extracted
        assert result.tags == {"v1.0.0": "tag111aaa222", "v2.0.0": "tag333bbb444"}

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_create_project_organization(self, mock_auth, mock_github_class):
        """Test creating a repository in an organization."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}
        manager = GithubManager("test", config)
        manager.dryrun = False

        # Mock organization
        mock_org = Mock()
        mock_org.login = "testorg"

        # Mock created repo with all required attributes
        mock_created_repo = Mock()
        mock_created_repo.full_name = "testorg/new-repo"
        mock_created_repo.description = "New repository"
        mock_created_repo.private = True
        mock_created_repo.get_topics.return_value = []  # Return list for get_topics
        mock_org.create_repo.return_value = mock_created_repo

        # Mock repo to create
        repo_info = Repository(
            name="new-repo",
            url="git://github.com/testorg/new-repo.git",
            path="testorg/new-repo",
            initial_revision="",
            protocols=["https"],
            default_branch="main",
            metadata=RepositoryMetadata(
                description="New repository",
                topics=["new"],
            ),
            private=True,
        )

        result = manager.create_project(repo_info, mock_org)

        assert result == mock_created_repo
        mock_org.create_repo.assert_called_once_with(
            name="new-repo",
            description="New repository",
            private=True,
            auto_init=False,
        )

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_create_project_user(self, mock_auth, mock_github_class):
        """Test creating a repository for authenticated user."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}

        # Mock authenticated user
        mock_user = Mock()
        mock_user.login = "testuser"

        # Mock created repo with all required attributes
        mock_created_repo = Mock()
        mock_created_repo.full_name = "testuser/user-repo"
        mock_created_repo.description = "User repository"
        mock_created_repo.private = False
        mock_created_repo.get_topics.return_value = []  # Return list for get_topics
        mock_user.create_repo.return_value = mock_created_repo

        manager = GithubManager("test", config)
        manager.dryrun = False

        # Mock repo to create
        repo_info = Repository(
            name="user-repo",
            url="git://github.com/testuser/user-repo.git",
            path="testuser/user-repo",
            initial_revision="",
            protocols=["https"],
            default_branch="main",
            metadata=RepositoryMetadata(
                description="User repository",
                topics=[],
            ),
            private=False,
        )

        result = manager.create_project(repo_info, mock_user)

        assert result == mock_created_repo
        mock_user.create_repo.assert_called_once_with(
            name="user-repo",
            description="User repository",
            private=False,
            auto_init=False,
        )

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_create_project_private_unset_is_public(self, mock_auth, mock_github_class):
        """A record only records ``private`` when it's true, so unset is public."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}
        mock_user = Mock()
        mock_user.login = "testuser"
        mock_user.create_repo.return_value = Mock(get_topics=Mock(return_value=[]))
        manager = GithubManager("test", config)
        manager.dryrun = False
        repo_info = Repository(
            name="user-repo",
            url="git://github.com/testuser/user-repo.git",
            path="testuser/user-repo",
        )
        manager.create_project(repo_info, mock_user)
        assert mock_user.create_repo.call_args.kwargs["private"] is False

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_update_project_metadata(self, mock_auth, mock_github_class):
        """Test updating repository metadata."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}
        manager = GithubManager("test", config)
        manager.dryrun = False

        # Mock existing repo
        mock_repo = Mock()
        mock_repo.full_name = "testuser/test-repo"
        mock_repo.description = "Old description"
        mock_repo.private = True
        mock_repo.get_topics.return_value = ["old"]

        # New metadata
        repo_info = Repository(
            name="test-repo",
            url="git://github.com/testuser/test-repo.git",
            path="testuser/test-repo",
            initial_revision="",
            protocols=["https"],
            default_branch="main",
            metadata=RepositoryMetadata(
                description="New description",
                topics=["new", "updated"],
            ),
            private=False,
        )

        result = manager.update_project_metadata(repo_info, mock_repo)

        assert result is True
        mock_repo.edit.assert_called()  # Called for description and visibility
        mock_repo.replace_topics.assert_called_once_with(["new", "updated"])

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_git_url_with_auth(self, mock_auth, mock_github_class):
        """Test generating authenticated git URL."""
        config = {
            "type": "github",
            "url": "https://github.com",
            "password": "secret_token",
        }
        manager = GithubManager("test", config)

        mock_repo = Mock()
        mock_repo.clone_url = "https://github.com/user/repo.git"

        result = manager.git_url_with_auth(mock_repo)

        assert result == "https://x-access-token:secret_token@github.com/user/repo.git"

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_canonize_with_canonical_url(self, mock_auth, mock_github_class):
        """Test URL canonization with canonical URL set."""
        config = {
            "type": "github",
            "url": "https://github.com",
            "password": "token",
            "canonical_url": "https://canonical.example.com",
        }
        manager = GithubManager("test", config)

        url = "https://github.com/user/repo.git"
        result = manager.canonize(url)

        assert result == "https://canonical.example.com/user/repo.git"

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_canonize_without_canonical_url(self, mock_auth, mock_github_class):
        """Test URL canonization without canonical URL."""
        config = {"type": "github", "url": "https://github.com", "password": "token"}
        manager = GithubManager("test", config)

        url = "https://github.com/user/repo.git"
        result = manager.canonize(url)

        assert result == url

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_url_credentials_priority(self, mock_auth, mock_github_class):
        """Test that URL credentials take priority over config credentials."""
        config = {
            "type": "github",
            "url": "https://urluser:urltoken@github.com",
            "user": "configuser",
            "password": "configtoken",
        }
        manager = GithubManager("test", config)

        assert manager.user == "urluser"
        assert manager.token == "urltoken"

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_config_credentials_fallback(self, mock_auth, mock_github_class):
        """Test that config credentials are used when URL has none."""
        config = {
            "type": "github",
            "url": "https://github.com",
            "user": "configuser",
            "password": "configtoken",
        }
        manager = GithubManager("test", config)

        assert manager.user == "configuser"
        assert manager.token == "configtoken"

    @patch("unfurl.cloudmap.github.Github")
    @patch("unfurl.cloudmap.github.Auth")
    def test_url_user_only_priority(self, mock_auth, mock_github_class):
        """Test that URL username takes priority even without URL password."""
        config = {
            "type": "github",
            "url": "https://urluser@github.com",
            "user": "configuser",
            "password": "configtoken",
        }
        manager = GithubManager("test", config)

        assert manager.user == "urluser"
        assert manager.token == "configtoken"  # Falls back to config password


class TestGitlabManager:
    """Unit tests for GitlabManager using mock GitLab API objects."""

    @patch("unfurl.cloudmap.gitlab.gitlab.Gitlab")
    def test_url_credentials_priority(self, mock_gitlab_class):
        """Test that URL credentials take priority over config credentials."""
        config = {
            "type": "gitlab",
            "url": "https://urluser:urltoken@gitlab.example.com/namespace",
            "user": "configuser",
            "password": "configtoken",
        }

        # Mock the Gitlab instance to avoid auth attempt
        mock_gitlab_instance = Mock()
        mock_gitlab_class.return_value = mock_gitlab_instance

        manager = GitlabManager("test", config)

        assert manager.user == "urluser"
        assert manager.token == "urltoken"

    @patch("unfurl.cloudmap.gitlab.gitlab.Gitlab")
    def test_config_credentials_fallback(self, mock_gitlab_class):
        """Test that config credentials are used when URL has none."""
        config = {
            "type": "gitlab",
            "url": "https://gitlab.example.com/namespace",
            "user": "configuser",
            "password": "configtoken",
        }

        # Mock the Gitlab instance to avoid auth attempt
        mock_gitlab_instance = Mock()
        mock_gitlab_class.return_value = mock_gitlab_instance

        manager = GitlabManager("test", config)

        assert manager.user == "configuser"
        assert manager.token == "configtoken"

    @patch("unfurl.cloudmap.gitlab.gitlab.Gitlab")
    def test_url_user_only_priority(self, mock_gitlab_class):
        """Test that URL username takes priority even without URL password."""
        config = {
            "type": "gitlab",
            "url": "https://urluser@gitlab.example.com/namespace",
            "user": "configuser",
            "password": "configtoken",
        }

        # Mock the Gitlab instance to avoid auth attempt
        mock_gitlab_instance = Mock()
        mock_gitlab_class.return_value = mock_gitlab_instance

        manager = GitlabManager("test", config)

        assert manager.user == "urluser"
        assert manager.token == "configtoken"  # Falls back to config password

    @patch("unfurl.cloudmap.gitlab.gitlab.Gitlab")
    def test_no_credentials(self, mock_gitlab_class):
        """Test manager initialization with no credentials at all."""
        config = {
            "type": "gitlab",
            "url": "https://gitlab.example.com/namespace",
        }

        # Mock the Gitlab instance to avoid auth attempt
        mock_gitlab_instance = Mock()
        mock_gitlab_class.return_value = mock_gitlab_instance

        manager = GitlabManager("test", config)

        assert manager.user is None
        assert manager.token is None


def _host_repo(url: str, internal_id: str = "7", **kw) -> Repository:
    return Repository(url=url, path=url.split("/", 3)[-1], internal_id=internal_id, **kw)


REPORTED_FIELDS = ReportedRepository.__required_keys__


def _reported(record: Repository):
    """What a host reporting ``record`` returns."""
    fields = {name: getattr(record, name) for name in REPORTED_FIELDS}
    metadata = {
        name: getattr(record.metadata, name)
        for name in ReportedMetadata.__optional_keys__
    }
    return fields, metadata


class _SyncSession:
    """Imports repositories the way one host sync does: through the host's own
    import method, reusing one host and directory, with only the host API
    conversion stubbed out."""

    def __init__(self, manager_cls, db: CloudMapDB) -> None:
        self.manager_cls = manager_cls
        self.manager = manager_cls.__new__(manager_cls)
        self.manager.logger = Mock()
        self.directory = Mock()
        self.directory.context = db

    def import_repo(self, repo_info: Repository, download: bool = False) -> None:
        if self.manager_cls is GitlabManager:
            with patch.object(
                GitlabManager, "gitlab_project_fields", return_value=_reported(repo_info)
            ):
                self.manager._import_project(Mock(), self.directory, download)
        else:
            with patch.object(
                GithubManager, "github_repository_fields", return_value=_reported(repo_info)
            ):
                self.manager._import_repository(
                    Mock(full_name="x"), self.directory, download
                )


@pytest.mark.parametrize("manager_cls", [GitlabManager, GithubManager])
def test_sync_records_moved_repository(manager_cls, memory_store: MemoryStore):
    old_url = "git://example.com/team/old.git"
    new_url = "git://example.com/team/new.git"
    db = memory_store({})
    db.add_record(_host_repo(old_url))
    # same id on another host is a different repository
    db.add_record(_host_repo("git://other.com/team/old.git"))
    sync = _SyncSession(manager_cls, db)

    sync.import_repo(_host_repo(new_url))
    old = db.get_repository(old_url)
    assert old and (old.status, old.moved_to) == ("moved", new_url)
    other = db.get_repository("git://other.com/team/old.git")
    assert other and other.status is None
    new = db.get_repository(new_url)
    assert new and new.status is None

    # moved back: the record it left behind is marked instead
    sync.import_repo(_host_repo(old_url))
    new = db.get_repository(new_url)
    assert new and (new.status, new.moved_to) == ("moved", old_url)
    old = db.get_repository(old_url)
    assert old and (old.status, old.moved_to) == (None, None)


@pytest.mark.parametrize("manager_cls", [GitlabManager, GithubManager])
def test_sync_runs_before_analysis_analyzers(manager_cls, memory_store: MemoryStore):
    url = "git://example.com/team/repo.git"
    db = memory_store({})
    sync = _SyncSession(manager_cls, db)
    sync.directory.before_analysis = Mock(
        side_effect=lambda r: setattr(r, "mirror_of", "git://github.com/team/repo.git")
    )
    sync.import_repo(_host_repo(url))
    repo = db.get_repository(url)
    assert repo and repo.mirror_of == "git://github.com/team/repo.git"


@pytest.mark.parametrize("local_commit", [False, True])
def test_downloading_a_repository_only_fast_forwards_its_branch(
    tmp_path: Path, local_commit: bool
):
    """A host's newer default branch fast-forwards the local one; a local
    branch with commits the host lacks is kept, and the host's is checked
    out detached."""

    def commit(repo: git.Repo, message: str) -> str:
        path = Path(repo.working_dir) / message
        path.write_text(message)
        repo.index.add([str(path)])
        return repo.index.commit(message).hexsha

    upstream = git.Repo.init(tmp_path / "upstream", initial_branch="main")
    commit(upstream, "first")
    clone = git.Repo.clone_from(upstream.working_dir, tmp_path / "clone")
    local = commit(clone, "local") if local_commit else ""
    host_head = commit(upstream, "second")

    manager = GitlabManager.__new__(GitlabManager)
    manager.logger = Mock()
    directory = Mock()
    directory.find_repo.return_value = GitRepo(clone)
    directory.may_update.return_value = True
    directory.git_env.return_value = {}
    record = _host_repo("git://example.com/team/repo.git", default_branch="main")
    manager._fetch_and_analyze_repo(record, directory, None, upstream.working_dir)

    manager.logger.error.assert_not_called()
    directory.maybe_analyze.assert_called_once()
    assert clone.head.commit.hexsha == host_head
    if local_commit:
        assert clone.head.is_detached
        assert clone.heads.main.commit.hexsha == local
    else:
        assert clone.active_branch.name == "main"
        assert clone.heads.main.commit.hexsha == host_head


@pytest.mark.parametrize("manager_cls", [GitlabManager, GithubManager])
def test_resync_keeps_fields_the_host_doesnt_supply(manager_cls, memory_store: MemoryStore):
    url = "git://example.com/team/repo.git"
    analyzed = url + "#main:ensemble.yaml"
    db = memory_store({})
    stored = _host_repo(
        url,
        status="archived",
        initial_revision="a" * 40,
        mirror_of="git://example.com/original/repo.git",
        metadata=RepositoryMetadata(
            description="old",
            title="Repo",
            documentation_url="https://example.com/docs",
            discovery=Discovery(sources={analyzed: {"applied": ["metadata/title"]}}),
        ),
    )
    stored.contains = TypeRefs.urls_fromdict({"ensemble.yaml": None}, keys_are_urls=True)
    db.add_record(stored)
    sync = _SyncSession(manager_cls, db)
    sync.directory.context = ProvenanceTrackingContext(db)

    sync.import_repo(
        _host_repo(url, metadata=RepositoryMetadata(description="new"))
    )
    repo = db.get_repository(url)
    # what the host reports replaces what was stored, even when it's empty
    assert repo and repo.metadata.description == "new"
    assert repo.status is None
    kept = {
        "initial_revision": repo.initial_revision,
        "mirror_of": repo.mirror_of,
        "title": repo.metadata.title,
        "documentation_url": repo.metadata.documentation_url,
        "sources": repo.metadata.discovery and list(repo.metadata.discovery.sources),
        "contains": list(repo.contains),
    }
    assert kept == {
        "initial_revision": "a" * 40,
        "mirror_of": "git://example.com/original/repo.git",
        "title": "Repo",
        "documentation_url": "https://example.com/docs",
        "sources": [analyzed],
        "contains": [("", "ensemble.yaml")],
    }


@pytest.mark.parametrize("manager_cls", [GitlabManager, GithubManager])
def test_failed_analysis_on_resync_restores_contains(manager_cls, memory_store: MemoryStore):
    url = "git://example.com/team/repo.git"
    db = memory_store({})
    stored = _host_repo(url)
    stored.contains = TypeRefs.urls_fromdict({"ensemble.yaml": None}, keys_are_urls=True)
    db.add_record(stored)
    sync = _SyncSession(manager_cls, db)
    directory = sync.directory
    directory.context = ProvenanceTrackingContext(db)
    directory.do_analysis = True

    def analyze(repo_info, repo, paths=None):
        repo_info.contains[("", "half-done.yaml")] = None
        raise RuntimeError("analyzer failed")

    directory.analyze = analyze
    directory.maybe_analyze = partial(Directory.maybe_analyze, directory)
    checkout = Mock()
    checkout.repo.references = []
    with patch.object(
        manager_cls, "fetch_repo", return_value=(checkout, False)
    ), patch.object(manager_cls, "git_url_with_auth", return_value=url):
        sync.import_repo(_host_repo(url), download=True)
    repo = db.get_repository(url)
    assert repo and list(repo.contains) == [("", "ensemble.yaml")]


def test_gitlab_reports_all_metadata():
    """An import overwrites only the metadata reported, so every key must be,
    even when empty."""
    manager = GitlabManager.__new__(GitlabManager)
    manager.logger = Mock()
    manager.canonical_url = ""
    manager.token = ""
    manager.save_internal = False
    manager.visibility = "public"
    project = Mock(
        attributes={"license": {"key": "apache-2.0", "name": "Apache License 2.0"}},
        default_branch="main",
        http_url_to_repo="https://gitlab.example.com/g/p.git",
        web_url="https://gitlab.example.com/g/p",
        path_with_namespace="g/p",
        forked_from_project=None,
        avatar_url="",
        issues_enabled=False,
    )
    project.branches.list.return_value = []
    project.branches.get.return_value.commit = {"id": "c"}
    project.tags.list.return_value = []
    _, metadata = manager.gitlab_project_fields(project)
    assert set(metadata) == ReportedMetadata.__optional_keys__
    # GitLab's key for a license is its SPDX id, lower-cased
    assert metadata["spdx_licenses"] == "Apache-2.0"
    project.attributes = {"license": {"key": "gpl-3.0"}}
    _, metadata = manager.gitlab_project_fields(project)
    assert metadata["spdx_licenses"] == "GPL-3.0"

    project.attributes = {"license": {"key": "other", "name": "Other"}}
    _, metadata = manager.gitlab_project_fields(project)
    assert metadata["spdx_licenses"] == ""
    project.attributes = {"license": None}
    _, metadata = manager.gitlab_project_fields(project)
    assert metadata["spdx_licenses"] == ""


@pytest.mark.parametrize(
    "attributes, mirror_of",
    [
        (
            {"mirror": True, "import_url": "https://user:secret@github.com/org/p.git"},
            "git://github.com/org/p.git",
        ),
        # mirroring turned off: import_url only names where it was imported from
        ({"mirror": False, "import_url": "https://github.com/org/p.git"}, None),
        # not reported: not a maintainer, or no pull mirroring on the instance
        ({}, None),
    ],
)
def test_gitlab_reports_a_pull_mirror_s_upstream(
    attributes: Dict[str, object], mirror_of: str, memory_store: MemoryStore
):
    manager = GitlabManager.__new__(GitlabManager)
    manager.logger = Mock()
    manager.canonical_url = "https://unfurl.cloud"
    manager.token = ""
    manager.save_internal = False
    manager.visibility = "public"
    project = Mock(
        attributes=attributes,
        description="",
        topics=[],
        ssh_url_to_repo="",
        default_branch="main",
        http_url_to_repo="https://gitlab.example.com/g/p.git",
        web_url="https://gitlab.example.com/g/p",
        path_with_namespace="g/p",
        forked_from_project=None,
        avatar_url="",
        issues_enabled=False,
    )
    project.name = "p"
    project.branches.list.return_value = []
    project.branches.get.return_value.commit = {"id": "c"}
    project.tags.list.return_value = []
    fields, _ = manager.gitlab_project_fields(project)
    assert fields.get("mirror_of") == mirror_of

    # a mirror_of set by hand survives a sync that reports none
    url = "git://unfurl.cloud/g/p.git"
    db = memory_store({})
    db.add_record(Repository(url=url, path="g/p", mirror_of="git://example.org/g/p.git"))
    sync = _SyncSession(GitlabManager, db)
    with patch.object(GitlabManager, "gitlab_project_fields", return_value=(fields, {})):
        sync.manager._import_project(Mock(), sync.directory, False)
    record = db.get_repository(url)
    assert record and record.mirror_of == (mirror_of or "git://example.org/g/p.git")


def test_gitlab_fetches_a_projects_license():
    manager = GitlabManager.__new__(GitlabManager)
    manager.gitlab = Mock()
    manager.extract_project_path = Mock(return_value="g/p")
    manager._import_project = Mock()
    manager.import_project_url("https://gitlab.example.com/g/p.git", Mock(), False)
    manager.gitlab.projects.get.assert_called_once_with("g/p", license=True)

    manager.gitlab.projects.get.reset_mock()
    manager.repo_filter = ""
    manager.visibility = "public"
    manager.token = ""
    manager._import_projects_from_host([Mock(id=5)], Mock())
    manager.gitlab.projects.get.assert_called_once_with(5, license=True)


@pytest.mark.parametrize("manager_cls", [GitlabManager, GithubManager])
def test_resync_keeps_the_record_keyed_by_its_git_url(manager_cls, memory_store: MemoryStore):
    url = "git://example.com/team/repo.git"
    db = memory_store({})
    db.add_record(_host_repo(url, initial_revision="a" * 40))
    sync = _SyncSession(manager_cls, db)
    sync.directory.context = ProvenanceTrackingContext(db)
    fields, metadata = _reported(_host_repo(url))
    # hosts report the url they serve the repository at
    fields["url"] = "https://example.com/team/repo.git"
    fields["project_url"] = "https://example.com/team/repo"
    with patch.object(
        manager_cls,
        "gitlab_project_fields"
        if manager_cls is GitlabManager
        else "github_repository_fields",
        return_value=(fields, metadata),
    ):
        if manager_cls is GitlabManager:
            sync.manager._import_project(Mock(), sync.directory, False)
        else:
            sync.manager._import_repository(Mock(full_name="x"), sync.directory, False)
    assert list(db.repositories) == [url]
    repo = db.get_repository(url)
    assert repo and repo.url == url and repo.initial_revision == "a" * 40


@pytest.mark.parametrize("manager_cls", [GitlabManager, GithubManager])
def test_forks_are_compared_after_the_import(manager_cls, memory_store: MemoryStore):
    upstream_url = "git://example.com/team/upstream.git"
    fork_url = "git://example.com/team/fork.git"
    db = memory_store({})
    sync = _SyncSession(manager_cls, db)
    directory = sync.directory
    directory.context = ProvenanceTrackingContext(db)
    directory._forks = set()
    for method in ("note_fork", "compare_forks", "compare_upstreams"):
        setattr(directory, method, partial(getattr(Directory, method), directory))
    directory.find_repo = Mock(return_value=None)

    # the fork comes first, before its upstream is in the cloudmap
    sync.import_repo(
        _host_repo(fork_url, internal_id="1", fork_of=upstream_url, branches={"main": "a"})
    )
    sync.import_repo(_host_repo(upstream_url, internal_id="2", branches={"main": "b"}))
    directory.compare_forks()
    fork = db.get_repository(fork_url)
    assert fork and fork.upstream_refs[upstream_url].branches == {
        "main": UpstreamRef("differs", commit="b", local_commit="a")
    }
    upstream = db.get_repository(upstream_url)
    assert upstream and not upstream.upstream_refs


def test_sync_without_internal_id_records_no_move(memory_store: MemoryStore):
    old_url = "git://example.com/team/old.git"
    db = memory_store({})
    db.add_record(_host_repo(old_url))
    _SyncSession(GitlabManager, db).import_repo(
        _host_repo("git://example.com/team/new.git", internal_id="")
    )
    old = db.get_repository(old_url)
    assert old and old.status is None


def test_resync_records_no_move(memory_store: MemoryStore):
    url = "git://example.com/team/repo.git"
    db = memory_store({})
    db.add_record(_host_repo(url))
    _SyncSession(GitlabManager, db).import_repo(_host_repo(url))
    repo = db.get_repository(url)
    assert repo and (repo.status, repo.moved_to) == (None, None)


@pytest.mark.parametrize(
    "config, branch",
    [
        ({}, ""),
        ({"canonical_url": "https://unfurl.cloud"}, "hosts/h"),
        ({"canonical_url": "https://unfurl.cloud", "host_branch": ""}, ""),
        ({"host_branch": "mine"}, "mine"),
    ],
)
def test_only_a_host_with_a_canonical_url_has_its_own_branch(config, branch):
    from unfurl.cloudmap.host import LocalRepositoryHost

    host = CloudMap.make_host(dict(type="local", url="", **config), "h")
    assert isinstance(host, LocalRepositoryHost)
    assert host.host_branch == branch


def _cloudmap_clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A project with a clone of a cloudmap repository whose branches "main"
    and "hosts/other" are at the same commit, the clone on "hosts/other"."""
    import uuid
    from unfurl.localenv import LocalEnv
    from tests.test_ensemble_repository_versions import PROJECT, _git

    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "main")
    (upstream / "cloudmap.yaml").write_text("apiVersion: unfurl/v1.0.0\nkind: CloudMap\n")
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-q", "-m", "cloudmap")
    _git(upstream, "branch", "hosts/other")
    url = f"https://example.com/{uuid.uuid4().hex}/cloudmap.git"
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{upstream}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", url)

    project = tmp_path / "project"
    project.mkdir()
    (project / "unfurl.yaml").write_text(PROJECT)
    _git(project, "init", "-q", "-b", "main")
    clone = project / "cloudmap"
    _git(project, "clone", "-q", url, "cloudmap")
    _git(clone, "checkout", "-q", "hosts/other")
    local_env = LocalEnv(str(project / "unfurl.yaml"), homePath="", can_be_empty=True)
    return url, clone, local_env


@pytest.mark.parametrize("dirty", [False, True])
def test_a_cloudmap_with_no_branch_set_is_on_its_default_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dirty: bool
):
    """A clone a sync left on another host's branch goes back to the default
    branch, unless it has uncommitted changes."""
    url, clone, local_env = _cloudmap_clone(tmp_path, monkeypatch)
    if dirty:
        (clone / "cloudmap.yaml").write_text("changed\n")
    repo, branch = CloudMap._checkout_cloudmap(local_env, url, "", "")
    assert branch == ""
    assert Path(repo.working_dir).resolve() == clone.resolve()
    assert repo.active_branch == ("hosts/other" if dirty else "main")


def test_a_host_branch_at_the_default_s_commit_is_checked_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    url, clone, local_env = _cloudmap_clone(tmp_path, monkeypatch)
    from tests.test_ensemble_repository_versions import _git

    _git(clone, "checkout", "-q", "main")
    repo, branch = CloudMap._checkout_cloudmap(local_env, url, "", "hosts/other")
    assert branch == "hosts/other"
    assert repo.active_branch == "hosts/other"


@pytest.mark.parametrize("host_branch", ["", "hosts/h", "main"])
def test_a_dry_run_reads_the_cloudmap_on_the_branch_its_clone_is_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_branch: str
):
    url, clone, local_env = _cloudmap_clone(tmp_path, monkeypatch)
    repo, branch = CloudMap._checkout_cloudmap(
        local_env, url, "", host_branch, dryrun=True
    )
    assert Path(repo.working_dir).resolve() == clone.resolve()
    assert branch == host_branch
    assert repo.active_branch == "hosts/other"
    assert "hosts/h" not in repo.repo.heads


def _git_state(path: Path) -> Dict[str, str]:
    """What a dry run must leave as it was in the repository at ``path``:
    HEAD, its branches and tags, and, unless bare, its working tree."""
    from tests.test_ensemble_repository_versions import _git

    state = {
        "HEAD": _git(path, "rev-parse", "--symbolic-full-name", "HEAD")
        + _git(path, "rev-parse", "HEAD"),
        "refs": _git(
            path, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads", "refs/tags"
        ),
    }
    if _git(path, "rev-parse", "--is-bare-repository").strip() == "false":
        state["status"] = _git(path, "status", "--porcelain", "--untracked-files=all")
    return state


def _dry_run_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_ahead: bool
) -> Dict[str, Path]:
    """A project whose cloud map's clone is on "hosts/other", and a clone root
    holding a clone of the bare repository "host.git" that is a commit behind
    it if ``host_ahead``, otherwise a commit ahead of it."""
    from tests.test_ensemble_repository_versions import PROJECT, _git

    url, cloudmap, _ = _cloudmap_clone(tmp_path, monkeypatch)
    (tmp_path / "project" / "unfurl.yaml").write_text(
        PROJECT
        + f"""environments:
  defaults:
    cloudmaps:
      repositories:
        cloudmap:
          url: {url}
      hosts:
        h:
          type: local
          url: ""
          canonical_url: https://unfurl.cloud
"""
    )
    host = tmp_path / "host.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(host))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", str(host), str(seed))
    for name in ("base", "host") if host_ahead else ("base",):
        (seed / name).write_text(name)
        _git(seed, "add", name)
        _git(seed, "commit", "-q", "-m", name)
        if name == "base":
            repos = tmp_path / "repos"
            repos.mkdir()
            _git(seed, "push", "-q", "origin", "main")
            _git(repos, "clone", "-q", str(host), "app")
    if host_ahead:
        _git(seed, "push", "-q", "origin", "main")
    else:
        app = repos / "app"
        (app / "local").write_text("local")
        _git(app, "add", "local")
        _git(app, "commit", "-q", "-m", "local")
    return dict(cloudmap=cloudmap, app=repos / "app", host=host, repos=repos)


@pytest.mark.parametrize(
    "command, host_ahead",
    [
        (["export", "local"], False),
        (["sync", "local"], True),
        (["sync", "h"], True),
    ],
)
@pytest.mark.parametrize("dryrun", [True, False])
def test_a_dry_run_changes_no_repository(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: List[str],
    host_ahead: bool,
    dryrun: bool,
):
    """A dry export or sync with a local host leaves every repository's
    branches, tags and working tree as they were, where a real one changes
    them; it still fetches from the host."""
    paths = _dry_run_project(tmp_path, monkeypatch, host_ahead)
    before = {name: _git_state(paths[name]) for name in ("cloudmap", "app", "host")}
    # restored at teardown: the CLI sets it
    monkeypatch.setenv("UNFURL_SKIP_UPSTREAM_CHECK", "")
    args = ["--home", "", "--check-upstream", "cloudmap", *command]
    args += ["--project", str(tmp_path / "project"), "--clone-root", str(paths["repos"])]
    args += ["--analyze", "no"]
    if dryrun:
        args.append("--dryrun")
    elif command == ["sync", "h"]:
        args.append("--commit")
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, (result.output, result.exception)
    after = {name: _git_state(paths[name]) for name in ("cloudmap", "app", "host")}
    if dryrun:
        assert after == before
        app = git.Repo(paths["app"])
        assert app.commit("origin/main") == git.Repo(paths["host"]).commit("main")
    else:
        changed = {name for name in before if after[name] != before[name]}
        assert changed == ({"cloudmap", "app"} if host_ahead else {"cloudmap", "host"})
    if command[0] == "sync":
        # nothing the import recorded outlives a dry run, in the file or the database
        assert bool(_reopened_repositories(tmp_path, paths)) is not dryrun


def _reopened_repositories(tmp_path: Path, paths: Dict[str, Path]) -> List[str]:
    from unfurl.localenv import LocalEnv

    local_env = LocalEnv(
        str(tmp_path / "project" / "unfurl.yaml"), homePath="", can_be_empty=True
    )
    cloud_map = CloudMap.from_name(
        local_env, "cloudmap", str(paths["repos"]), "", True, False, dryrun=True
    )
    try:
        store = cloud_map.directory.store
        assert isinstance(store, CloudMapDB)
        return list(store.repositories)
    finally:
        cloud_map.close()


def test_a_dry_run_clones_a_missing_cloudmap_without_a_host_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import shutil
    from unfurl.localenv import LocalEnv

    url, clone, _ = _cloudmap_clone(tmp_path, monkeypatch)
    shutil.rmtree(clone)
    local_env = LocalEnv(
        str(tmp_path / "project" / "unfurl.yaml"), homePath="", can_be_empty=True
    )
    repo, branch = CloudMap._checkout_cloudmap(
        local_env, url, "", "hosts/h", dryrun=True
    )
    assert branch == "hosts/h"
    assert repo.active_branch == "main"
    assert "hosts/h" not in repo.repo.heads


@pytest.mark.parametrize("dry_run", [True, False])
def test_the_configurator_exports_as_a_dry_run_in_a_dry_run_job(dry_run: bool):
    from unfurl.cloudmap import CloudMapConfigurator

    class Inputs(dict):
        context = None

    task = Mock(dry_run=dry_run, inputs=Inputs(host={"url": "https://example.com"}))
    with patch.object(CloudMap, "make_host", return_value=Mock()), patch.object(
        CloudMap, "from_name"
    ) as from_name, patch("unfurl.cloudmap._getdir"):
        CloudMapConfigurator().render(task)
    assert from_name.call_args.kwargs["dryrun"] is dry_run


@pytest.mark.parametrize("dryrun", [True, False])
def test_a_dry_export_that_commits_changes_no_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dryrun: bool
):
    """As the configurator exports, with ``commit`` and through a host branch."""
    from unfurl.localenv import LocalEnv

    paths = _dry_run_project(tmp_path, monkeypatch, host_ahead=False)
    before = {name: _git_state(paths[name]) for name in ("cloudmap", "app", "host")}
    local_env = LocalEnv(
        str(tmp_path / "project" / "unfurl.yaml"), homePath="", can_be_empty=True
    )
    repos = str(paths["repos"])
    host = CloudMap.get_host(local_env, "h", "", repos)
    host.dryrun = dryrun
    cloud_map = CloudMap.from_name(
        local_env, "cloudmap", repos, host.host_branch, True, True, dryrun=dryrun
    )
    try:
        cloud_map.to_host(host, False, False, False)
    finally:
        cloud_map.close()
    after = {name: _git_state(paths[name]) for name in ("cloudmap", "app", "host")}
    if dryrun:
        assert after == before
    else:
        assert {name for name in before if after[name] != before[name]} == {
            "cloudmap",
            "host",
        }


def _clone_of_host(tmp_path: Path, host_ahead: bool) -> Tuple[Path, Path, str]:
    """A bare repository "host.git" and a clone of it under "repos" with
    origin https://unfurl.example/g/p.git, the clone a commit behind the host
    if ``host_ahead``, otherwise a commit ahead; and the commit both have."""
    from tests.test_ensemble_repository_versions import _git

    host = tmp_path / "host.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(host))
    # a push to a host sends "-o ci.skip"
    _git(host, "config", "receive.advertisePushOptions", "true")
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", str(host), str(seed))
    (seed / "base").write_text("base")
    _git(seed, "add", "base")
    _git(seed, "commit", "-q", "-m", "base")
    _git(seed, "push", "-q", "origin", "main")
    base = _git(seed, "rev-parse", "HEAD").strip()
    clone = tmp_path / "repos" / "g" / "p"
    _git(tmp_path, "clone", "-q", str(host), str(clone))
    _git(clone, "remote", "set-url", "origin", "https://unfurl.example/g/p.git")
    ahead = seed if host_ahead else clone
    (ahead / "new").write_text("new")
    _git(ahead, "add", "new")
    _git(ahead, "commit", "-q", "-m", "new")
    if host_ahead:
        _git(seed, "push", "-q", "origin", "main")
    return host, clone, base


@pytest.mark.parametrize("detached", [False, True])
@pytest.mark.parametrize("dryrun", [True, False])
def test_a_dry_push_to_a_host_changes_no_repository(
    tmp_path: Path, memory_store: MemoryStore, detached: bool, dryrun: bool
):
    from unfurl.cloudmap.host import RepositoryHost
    from unfurl.logs import getLogger
    from tests.test_ensemble_repository_versions import _git

    host_path, clone, base = _clone_of_host(tmp_path, host_ahead=False)
    if detached:
        _git(clone, "checkout", "-q", "--detach")
    local_commit = _git(clone, "rev-parse", "HEAD").strip()
    cloud_map = CloudMap(None, "", localrepo_root=str(tmp_path / "repos"), db=memory_store({}))
    host = RepositoryHost("h", "", "", getLogger("unfurl"))
    host.dryrun = dryrun
    repo_info = Repository(
        url="git://unfurl.example/g/p.git",
        path="g/p",
        protocols=["https"],
        branches={"main": base},
    )
    before = (_git_state(clone), _git_state(host_path))
    host._push_to_host(None, repo_info, cloud_map.directory, str(host_path), False)
    if dryrun:
        assert (_git_state(clone), _git_state(host_path)) == before
        assert repo_info.branches == {"main": base}
    else:
        assert git.Repo(host_path).commit("main").hexsha == local_commit
        assert repo_info.branches == {"main": local_commit}
        assert git.Repo(clone).active_branch.name == "main"


@pytest.mark.parametrize("dryrun", [True, False])
def test_a_dry_fetch_from_a_host_checks_nothing_out(
    tmp_path: Path, memory_store: MemoryStore, dryrun: bool
):
    from unfurl.cloudmap.host import RepositoryHost
    from unfurl.logs import getLogger

    host_path, clone, base = _clone_of_host(tmp_path, host_ahead=True)
    cloud_map = CloudMap(
        None,
        "",
        localrepo_root=str(tmp_path / "repos"),
        skip_analysis=True,
        db=memory_store({}),
    )
    host = RepositoryHost("h", "", "", getLogger("unfurl"))
    host.dryrun = dryrun
    record = Repository(
        url="git://unfurl.example/g/p.git",
        path="g/p",
        protocols=["https"],
        default_branch="main",
    )
    before = _git_state(clone)
    host._fetch_and_analyze_repo(record, cloud_map.directory, None, str(host_path))
    host_main = git.Repo(host_path).commit("main")
    assert git.Repo(clone).commit("h/main") == host_main
    if dryrun:
        assert _git_state(clone) == before
    else:
        assert git.Repo(clone).head.commit == host_main


def _clone_and_host(tmp_path: Path, relation: str) -> Tuple[Path, Path]:
    """A bare repository "host.git" and the clone of it ``_clone_of_host``
    makes, whose "main" is the "same" as the host's, "ahead", "behind" or
    "diverged" from it; or, if "new", an empty host and a clone with a commit."""
    from tests.test_ensemble_repository_versions import _git

    if relation == "new":
        host = tmp_path / "host.git"
        _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(host))
        _git(host, "config", "receive.advertisePushOptions", "true")
        clone = tmp_path / "repos" / "g" / "p"
        clone.mkdir(parents=True)
        _git(clone, "init", "-q", "-b", "main")
        _git(clone, "remote", "add", "origin", "https://unfurl.example/g/p.git")
        (clone / "base").write_text("base")
        _git(clone, "add", "base")
        _git(clone, "commit", "-q", "-m", "base")
        return host, clone
    host, clone, _ = _clone_of_host(tmp_path, host_ahead=relation != "ahead")
    if relation == "same":
        _git(clone, "pull", "-q", "--ff-only", str(host), "main")
    elif relation == "diverged":
        (clone / "local").write_text("local")
        _git(clone, "add", "local")
        _git(clone, "commit", "-q", "-m", "local")
    return host, clone


def _push_with_rule(
    tmp_path: Path, memory_store: MemoryStore, relation: str, force: bool, dryrun: bool
) -> Tuple[Path, Path, Repository, Mock, git.Commit, git.Commit]:
    """Push the clone ``_clone_and_host`` makes to its host through the
    production push path; return what the test compares."""
    from unfurl.cloudmap.host import RepositoryHost

    host_path, clone = _clone_and_host(tmp_path, relation)
    clone_head = git.Repo(clone).head.commit
    # an empty host's "main" stands for the clone's: unused, as nothing is pushed
    host_head = clone_head if relation == "new" else git.Repo(host_path).commit("main")
    cloud_map = CloudMap(None, "", localrepo_root=str(tmp_path / "repos"), db=memory_store({}))
    logger = Mock()
    host = RepositoryHost("h", "", "", logger)
    host.dryrun = dryrun
    repo_info = Repository(
        url="git://unfurl.example/g/p.git",
        path="g/p",
        protocols=["https"],
        branches={"main": host_head.hexsha},
    )
    host._push_to_host(None, repo_info, cloud_map.directory, str(host_path), force)
    logger.error.assert_not_called()
    return host_path, clone, repo_info, logger, host_head, clone_head


def _logged(logger: Mock) -> str:
    return "\n".join(
        call.args[0] % call.args[1:] if len(call.args) > 1 else str(call.args[0])
        for method in (logger.info, logger.warning)
        for call in method.call_args_list
    )


@pytest.mark.parametrize("relation", ["same", "new", "ahead", "behind", "diverged"])
@pytest.mark.parametrize("force", [False, True])
def test_a_push_to_a_host_only_fast_forwards_without_force(
    tmp_path: Path, memory_store: MemoryStore, relation: str, force: bool
):
    """A clone ahead of the host fast-forwards it, and one the host has no
    branch for is pushed as it is. One behind or diverged is pushed only
    with ``force``, after an "ours" merge of the host's branch, so the host
    keeps its history and gets the clone's tree."""
    host_path, clone, repo_info, logger, host_head, clone_head = _push_with_rule(
        tmp_path, memory_store, relation, force, False
    )
    new_head = git.Repo(host_path).commit("main")
    if relation == "same" or (relation in ("behind", "diverged") and not force):
        assert new_head == host_head
        assert git.Repo(clone).head.commit == clone_head
        assert repo_info.branches == {"main": host_head.hexsha}
        if relation == "behind":
            assert "behind h/main; pull first" in _logged(logger)
        elif relation == "diverged":
            assert "diverged from h/main; merge first" in _logged(logger)
        return
    assert repo_info.branches == {"main": new_head.hexsha}
    assert git.Repo(clone).head.commit == new_head
    if relation in ("ahead", "new"):
        assert new_head == clone_head
    else:
        assert new_head.tree == clone_head.tree
        assert set(new_head.parents) == {clone_head, host_head}


@pytest.mark.parametrize(
    "relation, logged",
    [
        ("ahead", "(fast-forward of h/main)"),
        ("diverged", "is diverged from h/main"),
        ("behind", "is behind h/main"),
    ],
)
def test_a_dry_push_logs_how_it_would_push(
    tmp_path: Path, memory_store: MemoryStore, relation: str, logged: str
):
    host_path, clone, repo_info, logger, host_head, clone_head = _push_with_rule(
        tmp_path, memory_store, relation, True, True
    )
    assert logged in _logged(logger)
    assert git.Repo(host_path).commit("main") == host_head
    assert git.Repo(clone).head.commit == clone_head


def _run_gitlab_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: List[str],
    auth_url: str = "",
) -> Tuple[Mock, Path, git.Commit, git.Commit]:
    """Run ``cloudmap`` ``command`` against a GitLab host "h" whose API calls
    are stubbed, with real git underneath: its one project g/p is the bare
    repository a clone in "repos" has diverged from. With ``sync``, the cloud
    map goes through the branch "hosts/h". The host gives git ``auth_url``,
    if set, as the project's url with credentials. Returns the host's logger,
    the host's path and its head and the clone's before the run."""
    from tests.test_ensemble_repository_versions import PROJECT, _git

    url, cloudmap_clone, _ = _cloudmap_clone(tmp_path, monkeypatch)
    host_path, clone = _clone_and_host(tmp_path, "diverged")
    host_head = git.Repo(host_path).commit("main")
    clone_head = git.Repo(clone).head.commit
    # as with a real host, the url of the remote "h" is the record's
    host_url = "https://unfurl.example/g/p.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3" if auth_url else "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", f"url.{host_path}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", host_url)
    if auth_url:
        monkeypatch.setenv("GIT_CONFIG_KEY_2", f"url.{host_path}.insteadOf")
        monkeypatch.setenv("GIT_CONFIG_VALUE_2", auth_url)
    record = Repository(
        url="git://unfurl.example/g/p.git",
        path="g/p",
        name="p",
        protocols=["https"],
        default_branch="main",
        branches={"main": host_head.hexsha},
    )
    _git(cloudmap_clone, "checkout", "-q", "main")
    (cloudmap_clone / "cloudmap.yaml").write_text(
        f"""apiVersion: unfurl/v1.0.0
kind: CloudMap
repositories:
  git://unfurl.example/g/p.git:
    path: g/p
    name: p
    protocols:
    - https
    default_branch: main
    branches:
      main: {host_head.hexsha}
"""
    )
    _git(cloudmap_clone, "commit", "-q", "-am", "add g/p")
    (tmp_path / "project" / "unfurl.yaml").write_text(
        PROJECT
        + f"""environments:
  defaults:
    cloudmaps:
      repositories:
        cloudmap:
          url: {url}
"""
    )

    manager = GitlabManager.__new__(GitlabManager)
    manager.name = "h"
    manager.path = ""
    manager.hostname = "unfurl.example"
    manager.canonical_url = ""
    manager.host_branch = "hosts/h" if command[0] == "sync" else ""
    manager.visibility = None
    manager.logger = Mock()
    project = Mock(http_url_to_repo="https://unfurl.example/g/p.git", default_branch="main")
    manager.gitlab = Mock()
    manager.gitlab.projects.list.return_value = [project]
    manager.gitlab.projects.get.return_value = project

    def projects_in_group(group, projects) -> None:
        projects["g/p"][0] = project

    args = ["--home", "", "cloudmap", *command, "h", "--project", str(tmp_path / "project")]
    args += ["--clone-root", str(tmp_path / "repos"), "--analyze", "no"]
    with patch.object(CloudMap, "get_host", return_value=manager), patch.object(
        GitlabManager, "ensure_group", return_value=Mock()
    ), patch.object(
        GitlabManager, "_get_projects_from_group", side_effect=projects_in_group
    ), patch.object(GitlabManager, "update_project_metadata"), patch.object(
        GitlabManager, "gitlab_project_fields", return_value=_reported(record)
    ), patch.object(
        GitlabManager, "git_url_with_auth", return_value=auth_url or host_url
    ):
        result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, (result.output, result.exception)
    manager.logger.error.assert_not_called()
    return manager.logger, host_path, host_head, clone_head


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("command", [["export"], ["sync", "--commit"]])
def test_the_cli_pushes_a_diverged_clone_only_with_force(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    command: List[str],
    force: bool,
):
    """``cloudmap export --force`` and ``sync --force`` reach the push rule
    of a GitLab host; a sync through a host branch doesn't stop at the clone
    it can't fast-forward."""
    caplog.set_level("WARNING", logger="unfurl")
    logger, host_path, host_head, clone_head = _run_gitlab_cli(
        tmp_path, monkeypatch, command + (["--force"] if force else [])
    )
    new_head = git.Repo(host_path).commit("main")
    if force:
        assert new_head.tree == clone_head.tree
        assert set(new_head.parents) == {clone_head, host_head}
    else:
        assert new_head == host_head
        assert "merge first" in _logged(logger)
    if command[0] == "sync":
        assert "has diverged from h/main, so it isn't fast-forwarded" in caplog.text


@pytest.mark.parametrize("dirty", [False, True])
def test_an_import_leaves_a_clone_with_uncommitted_changes_alone(
    tmp_path: Path, memory_store: MemoryStore, dirty: bool
):
    """A clone with uncommitted changes isn't checked out or analyzed, and
    its record keeps its ``contains``; a clean clone ahead of the host is
    detached at the host's commit and analyzed."""
    from unfurl.cloudmap.host import RepositoryHost
    from unfurl.tosca_plugins.cloudmap_defs import CloudType, RepositoryAnalyzer

    class _Produces(RepositoryAnalyzer):
        def analyze(self, directory, repo_info, root_path):
            directory.add_record(CloudType(name="product.Type", kind="component"))
            return None

    host_path, clone, _ = _clone_of_host(tmp_path, host_ahead=False)
    (clone / "untracked").write_text("untracked")
    if dirty:
        (clone / "base").write_text("changed")
    db = memory_store({})
    cloud_map = CloudMap(None, "", localrepo_root=str(tmp_path / "repos"), db=db)
    logger = Mock()
    host = RepositoryHost("h", "", "", logger)
    record = Repository(
        url="git://unfurl.example/g/p.git",
        path="g/p",
        protocols=["https"],
        default_branch="main",
        contains={"old.yaml": None},
    )
    db.add_record(record)
    before = _git_state(clone)
    context = cloud_map.directory.context
    with patch.object(
        Directory, "analyze_repo", return_value=[_Produces("", "f.yaml")]
    ), context._tracking_provenance("stub:outer", new_analysis=True):
        host._fetch_and_analyze_repo(record, cloud_map.directory, None, str(host_path))
    logger.error.assert_not_called()
    clone_repo = git.Repo(clone)
    assert clone_repo.commit("h/main") == git.Repo(host_path).commit("main")
    if dirty:
        assert _git_state(clone) == before
        assert db.get_type("product.Type") is None
        # what the last analysis found stays
        assert [path for _, path in record.contains] == ["old.yaml"]
        assert "has uncommitted changes" in _logged(logger)
    else:
        assert clone_repo.head.is_detached
        assert clone_repo.head.commit == clone_repo.commit("h/main")
        assert db.get_type("product.Type")
        assert [path for _, path in record.contains] == ["f.yaml"]


@pytest.mark.parametrize("dirty", [False, True])
def test_a_local_import_leaves_a_clone_with_uncommitted_changes_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    memory_store: MemoryStore,
    dirty: bool,
):
    """``import local`` doesn't pull or analyze a clone with uncommitted
    changes; a clean clone is pulled and analyzed."""
    from unfurl.cloudmap.host import LocalRepositoryHost
    from unfurl.tosca_plugins.cloudmap_defs import CloudType, RepositoryAnalyzer

    class _Produces(RepositoryAnalyzer):
        def analyze(self, directory, repo_info, root_path):
            directory.add_record(CloudType(name="product.Type", kind="component"))
            return None

    host_path, clone, _ = _clone_of_host(tmp_path, host_ahead=True)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{host_path}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://unfurl.example/g/p.git")
    monkeypatch.delenv("UNFURL_SKIP_UPSTREAM_CHECK", raising=False)
    (clone / "untracked").write_text("untracked")
    if dirty:
        (clone / "base").write_text("changed")
    db = memory_store({})
    cloud_map = CloudMap(None, "", localrepo_root=str(tmp_path / "repos"), db=db)
    logger = Mock()
    host = LocalRepositoryHost("local", str(tmp_path / "repos"), logger=logger)
    before = _git_state(clone)
    context = cloud_map.directory.context
    with patch.object(
        Directory, "analyze_repo", return_value=[_Produces("", "f.yaml")]
    ), context._tracking_provenance("stub:outer", new_analysis=True):
        assert host.from_host(cloud_map.directory) == 1
    logger.error.assert_not_called()
    if dirty:
        assert _git_state(clone) == before
        assert db.get_type("product.Type") is None
        assert "has uncommitted changes" in _logged(logger)
    else:
        assert git.Repo(clone).head.commit == git.Repo(host_path).commit("main")
        assert db.get_type("product.Type")


def _two_clone_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, diverged: bool, branch: str
) -> Dict[str, Path]:
    """A bare repository "host.git", reached through the url
    https://unfurl.example/g/p.git, with a clone of it in "cloudmap-repos"
    a commit ahead of it and one in "host-repos" that, if ``diverged``, has
    a different commit of its own."""
    from tests.test_ensemble_repository_versions import _git

    host = tmp_path / "host.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", branch, str(host))
    url = "https://unfurl.example/g/p.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{host}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", url)
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", url, str(seed))
    _git(seed, "checkout", "-q", "-B", branch)
    (seed / "base").write_text("base")
    _git(seed, "add", "base")
    _git(seed, "commit", "-q", "-m", "base")
    _git(seed, "push", "-q", "origin", branch)
    paths = dict(host=host)
    for name in ("cloudmap", "host"):
        clone = tmp_path / f"{name}-repos" / "g" / "p"
        _git(tmp_path, "clone", "-q", url, str(clone))
        paths[f"{name}_clone"] = clone
        if name == "cloudmap" or diverged:
            (clone / name).write_text(name)
            _git(clone, "add", name)
            _git(clone, "commit", "-q", "-m", name)
    return paths


@pytest.mark.parametrize(
    "diverged, branch", [(False, "main"), (True, "main"), (False, "trunk")]
)
def test_a_local_host_pulls_the_cloudmap_s_clone_before_pushing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    memory_store: MemoryStore,
    diverged: bool,
    branch: str,
):
    """With a clone root of its own, the local host fast-forwards its clone
    to the cloud map's clone and pushes it; if that pull fails, it doesn't
    push."""
    from unfurl.cloudmap.host import LocalRepositoryHost

    paths = _two_clone_roots(tmp_path, monkeypatch, diverged, branch)
    host_head = git.Repo(paths["host"]).commit(branch)
    cloudmap_head = git.Repo(paths["cloudmap_clone"]).head.commit
    host_clone_head = git.Repo(paths["host_clone"]).head.commit
    db = memory_store({})
    # the record of a local host's import: no default_branch
    db.add_record(
        Repository(url="git://unfurl.example/g/p.git", path="g/p", protocols=["https"])
    )
    cloud_map = CloudMap(
        None, "", localrepo_root=str(tmp_path / "cloudmap-repos"), db=db
    )
    logger = Mock()
    host = LocalRepositoryHost("local", str(tmp_path / "host-repos"), logger=logger)
    host.to_host(cloud_map.directory, True, False)
    host_clone = git.Repo(paths["host_clone"])
    if diverged:
        assert host_clone.head.commit == host_clone_head
        assert git.Repo(paths["host"]).commit(branch) == host_head
        assert "skipping push of" in _logged(logger)
    else:
        logger.warning.assert_not_called()
        assert host_clone.head.commit == cloudmap_head
        assert git.Repo(paths["host"]).commit(branch) == cloudmap_head


@pytest.mark.parametrize(
    "args",
    [["export", "local", "--dryrun", "--commit"], ["import", "local", "--dryrun"]],
)
def test_the_cli_refuses_a_dry_run_it_cant_do(tmp_path: Path, args: List[str]):
    with patch.object(CloudMap, "get_host") as get_host:
        result = CliRunner().invoke(
            cli, ["--home", "", "cloudmap", *args, "--project", str(tmp_path)]
        )
    assert result.exit_code == 2, result.output
    get_host.assert_not_called()


def test_a_host_sync_stamps_only_what_it_changes(
    memory_store: MemoryStore, monkeypatch
):
    from unfurl.cloudmap import provenance
    from unfurl.cloudmap.host import RepositoryHost
    from unfurl.logs import getLogger

    url = "git://example.com/team/repo.git"
    reports: List[Repository] = []

    class Reporting(RepositoryHost):
        def from_host(self, directory: Directory) -> int:
            for report in reports:
                previous = directory.context.get_repository(report.url)
                directory.context.add_record(
                    self.reported_record(*_reported(report), previous)
                )
            return len(reports)

    db = memory_store({})
    cloud_map = CloudMap(None, "", db=db)
    host = Reporting("test", "", "", getLogger("unfurl"))

    def last_changed() -> str:
        record = db.get_repository(url)
        assert record and record.metadata.discovery
        return record.metadata.discovery.last_changed

    monkeypatch.setattr(provenance, "_now", lambda: "2026-01-01T00:00:00Z")
    reports[:] = [_host_repo(url, metadata=RepositoryMetadata(description="a"))]
    cloud_map.from_host(host)
    assert last_changed() == "2026-01-01T00:00:00Z"

    monkeypatch.setattr(provenance, "_now", lambda: "2026-02-01T00:00:00Z")
    cloud_map.from_host(host)
    assert last_changed() == "2026-01-01T00:00:00Z"

    reports[:] = [_host_repo(url, metadata=RepositoryMetadata(description="b"))]
    cloud_map.from_host(host)
    assert last_changed() == "2026-02-01T00:00:00Z"

    # set without asking the host
    monkeypatch.setattr(provenance, "_now", lambda: "2026-03-01T00:00:00Z")
    assert cloud_map.update_repository(url, status="deleted")
    assert last_changed() == "2026-02-01T00:00:00Z"


def test_graph_walk_follows_moved_to(memory_store: MemoryStore):
    from unfurl.reporting import CollectVisitor, walk_cloudmap_graph_from

    old_url = "git://example.com/team/old.git"
    new_url = "git://example.com/team/new.git"
    db = memory_store({})
    db.add_record(_host_repo(old_url, status="moved", moved_to=new_url))
    db.add_record(_host_repo(new_url))
    root = ("repositories", old_url)
    visitor = CollectVisitor({root}, limit=10)
    walk_cloudmap_graph_from(db, visitor, [root])
    assert list(visitor.result.get("repositories", {})) == [new_url]


class _GitlabHostFixture:
    """A cloudmap whose GitLab host keys records under a canonical url that
    differs from the urls GitLab itself reports."""

    @pytest.fixture(autouse=True)
    def _memory_store(self, memory_store: MemoryStore) -> None:
        self.memory_store = memory_store

    CANONICAL = "git://unfurl.cloud/group/project.git"
    # what a GitLab instance with canonical_url https://unfurl.cloud sends
    SENT = "http://gdk.test:3000/group/project.git"

    def _cloudmap(self, db: CloudMapDB, with_host: bool = True):
        cloud_map = CloudMap(None, "", db=db)
        if with_host:
            cloud_map.local_env = Mock()
        manager = GitlabManager.__new__(GitlabManager)
        manager.gitlab = Mock()
        manager.hostname = "gdk.test"
        manager.canonical_url = "https://unfurl.cloud"
        manager.logger = Mock()
        return cloud_map, manager

    def _record(self, description: str, **kw) -> Repository:
        return Repository(
            url=self.CANONICAL,
            path="group/project",
            name="project",
            metadata=RepositoryMetadata(description=description),
            **kw,
        )

    def _db_with_existing(self) -> CloudMapDB:
        db = self.memory_store({})
        existing = self._record("old")
        existing.contains = TypeRefs.urls_fromdict(
            {"ensemble.yaml": None}, keys_are_urls=True
        )
        db.add_record(existing)
        return db


class TestAddThroughACanonicalHost(_GitlabHostFixture):
    """``--add`` of a url that a host with ``canonical_url`` keys elsewhere."""

    def test_the_repository_keeps_what_its_analysis_produced(self, tmp_path):
        from unfurl.cloudmap import Directory, LoadedAnalyzer
        from unfurl.cloudmap.provenance import _applied, discovery_sources
        from unfurl.tosca_plugins.cloudmap_defs import (
            CloudType,
            CommonMetadata,
            RepositoryAnalyzer,
        )

        class _Produces(RepositoryAnalyzer):
            def analyze(self, directory, repo_info, root_path):
                directory.add_record(
                    CloudType(
                        name="product.Type",
                        kind="component",
                        metadata=CommonMetadata(title="product"),
                    ),
                    dependent="owners",
                )
                return None

        # runs within the import, outside any file's analysis
        class _Early(RepositoryAnalyzer):
            def analyze(self, directory, repo_info, root_path):
                directory.add_record(CloudType(name="early.Type", kind="component"))
                return None

        db = self.memory_store({})
        cloud_map, manager = self._cloudmap(db)
        cloud_map.directory.repos_root = str(tmp_path / "repos")
        cloud_map.custom_analyzers = [_Early]
        cloud_map.analyzer_config = {_Early: LoadedAnalyzer(_Early, "before-analysis", {})}
        checkout = Mock()
        checkout.repo.references = []
        checkout.working_dir = str(tmp_path)
        checkout.is_dirty.return_value = False
        def analyze() -> Dict[Tuple[str, str], dict]:
            from unfurl.cloudmap.provenance import record_identity

            with patch.object(CloudMap, "get_host", return_value=manager), patch.object(
                GitlabManager, "gitlab_project_fields", return_value=_reported(self._record("new"))
            ), patch.object(GitlabManager, "fetch_repo", return_value=(checkout, False)), patch.object(
                GitlabManager, "git_url_with_auth", return_value=self.SENT
            ), patch.object(Directory, "analyze_repo", return_value=[_Produces("", "f.yaml")]):
                cloud_map.analyze_url(self.SENT, "yes")
            return {record_identity(r): r.asdict() for r in db.records()}

        first = analyze()
        # analyzing it again changes nothing
        assert analyze() == first

        repository = db.get_repository(self.CANONICAL)
        assert repository
        assert not (repository.metadata.discovery and repository.metadata.discovery.dependent)
        # each analyzer decides
        for name, dependent in (("product.Type", "owners"), ("early.Type", None)):
            product = db.get_type(name)
            assert product and product.metadata.discovery, name
            assert product.metadata.discovery.dependent == dependent, name
        # what each analyzer wrote is its analysis
        early = db.get_type("early.Type")
        assert early
        assert discovery_sources(early) == [cloud_map.analyzer_ref(_Early).key]
        assert _applied(db.get_type("product.Type").asdict()) == {
            cloud_map.analyzer_ref(_Produces).key: ["kind", "metadata/title", "name"]
        }


class TestAFailedFetchThroughAHost(_GitlabHostFixture):
    """A repository the host can't fetch isn't analyzed."""

    def test_within_an_analyzer_it_is_logged(self, tmp_path: Path) -> None:
        from unfurl.cloudmap.provenance import AnalyzerRef

        db = self.memory_store({})
        cloud_map, manager = self._cloudmap(db)
        cloud_map.directory.repos_root = str(tmp_path / "repos")
        context = cloud_map.directory.context
        ref = AnalyzerRef("git://e.com/a.git#:a.py#A")
        with patch.object(CloudMap, "get_host", return_value=manager), patch.object(
            GitlabManager, "gitlab_project_fields", return_value=_reported(self._record("new"))
        ), patch.object(
            GitlabManager, "fetch_repo", side_effect=git.GitCommandError("fetch", 128)
        ), patch.object(GitlabManager, "git_url_with_auth", return_value=self.SENT):
            with context._tracking_provenance("stub:outer", new_analysis=True):
                with context._tracking_analyzer(ref):
                    cloud_map.analyze_url(self.SENT, "yes")
        repository = db.get_repository(self.CANONICAL)
        assert repository and not repository.contains


class TestAnalyzeMetadata(_GitlabHostFixture):
    """``CloudMap.analyze_url(url, "metadata")`` refreshes a repository record
    from its host without cloning it."""

    def _analyze(self, db: CloudMapDB, fresh: Repository, with_host: bool = True):
        cloud_map, manager = self._cloudmap(db, with_host)
        with patch.object(CloudMap, "get_host", return_value=manager), patch.object(
            GitlabManager, "gitlab_project_fields", return_value=_reported(fresh)
        ):
            return cloud_map.analyze_url(self.SENT, "metadata")

    def test_refreshes_existing_record_and_keeps_contains(self):
        db = self._db_with_existing()
        record = self._analyze(db, self._record("new", status="archived"))
        assert record is not None and record.key == self.CANONICAL
        stored = db.get_repository(self.CANONICAL)
        assert stored and stored.metadata.description == "new"
        assert stored.status == "archived"
        assert ("", "ensemble.yaml") in stored.contains

    def test_unchanged_record_is_skipped(self):
        db = self._db_with_existing()
        before = db.get_repository(self.CANONICAL)
        assert self._analyze(db, self._record("old")) is None
        assert db.get_repository(self.CANONICAL) is before

    def test_new_url_is_added(self):
        db = self.memory_store({})
        record = self._analyze(db, self._record("new"))
        assert record is not None
        assert db.get_repository(self.CANONICAL)

    def test_without_a_host_the_record_is_left_alone(self):
        db = self._db_with_existing()
        before = db.get_repository(self.CANONICAL)
        assert self._analyze(db, self._record("new"), with_host=False) is None
        assert db.get_repository(self.CANONICAL) is before

    def test_host_without_the_project_leaves_the_record_alone(self):
        db = self._db_with_existing()
        before = db.get_repository(self.CANONICAL)
        cloud_map, manager = self._cloudmap(db)
        with patch.object(CloudMap, "get_host", return_value=manager), patch.object(
            GitlabManager, "import_project_url", return_value=None
        ):
            assert cloud_map.analyze_url(self.SENT, "metadata") is None
        assert db.get_repository(self.CANONICAL) is before


class TestUpdateRepository(_GitlabHostFixture):
    """``CloudMap.update_repository`` records what happened to a repository
    without contacting its host, under the key the host gives it."""

    def _update(self, db: CloudMapDB, url: str, **kw):
        cloud_map, manager = self._cloudmap(db)
        with patch.object(CloudMap, "get_host", return_value=manager):
            return cloud_map.update_repository(url, **kw)

    def test_deleted_keeps_the_record(self):
        db = self._db_with_existing()
        record = self._update(db, self.SENT, status="deleted")
        assert record is not None and record.key == self.CANONICAL
        stored = db.get_repository(self.CANONICAL)
        assert stored and stored.status == "deleted"
        assert ("", "ensemble.yaml") in stored.contains
        # already deleted: nothing to change
        assert self._update(db, self.SENT, status="deleted") is None

    def test_private(self):
        db = self._db_with_existing()
        assert self._update(db, self.SENT, private=True) is not None
        stored = db.get_repository(self.CANONICAL)
        assert stored and stored.private is True and stored.status is None

    def test_moved_to_is_the_canonical_key(self):
        db = self._db_with_existing()
        record = self._update(
            db,
            self.SENT,
            status="moved",
            moved_to="http://gdk.test:3000/other/project.git",
        )
        assert record is not None
        assert (record.status, record.moved_to) == (
            "moved",
            "git://unfurl.cloud/other/project.git",
        )

    def test_missing_record_is_skipped(self):
        db = self.memory_store({})
        assert self._update(db, self.SENT, status="deleted") is None
        assert db.get_repository(self.CANONICAL) is None


def test_a_mirror_shares_the_clone_of_what_it_mirrors(
    tmp_path: Path, memory_store: MemoryStore
):
    """A host sync of a mirror adds its remote to the clone of the repository
    it mirrors; a different repository at the same path is cloned under its
    host instead."""
    from unfurl.cloudmap.host import RepositoryHost
    from unfurl.logs import getLogger
    from tests.test_ensemble_repository_versions import _git

    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "main")
    (upstream / "README").write_text("x")
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-q", "-m", "first")
    root = tmp_path / "repos"
    clone = root / "g" / "p"
    _git(tmp_path, "clone", "-q", str(upstream), str(clone))
    _git(clone, "remote", "set-url", "origin", "https://unfurl.example/g/p.git")

    cloud_map = CloudMap(None, "", localrepo_root=str(root), db=memory_store({}))
    directory = cloud_map.directory
    host = RepositoryHost("gitlab", "", "", getLogger("unfurl"))
    mirror = Repository(
        url="git://gitlab.example/g/p.git",
        path="g/p",
        protocols=["https"],
        mirror_of="git://unfurl.example/g/p.git",
    )
    repo, cloned = host.fetch_repo(str(upstream), mirror, directory)
    assert repo and not cloned
    assert Path(repo.working_dir).resolve() == clone.resolve()
    assert repo.repo.remote("gitlab").url == str(upstream)
    # analyzing a file of the mirror then finds that clone by the mirror's url
    found = directory.find_repo(str(upstream), "")
    assert found and Path(found.working_dir).resolve() == clone.resolve()

    other = Repository(url="git://gitlab.example/g/p.git", path="g/p", protocols=["https"])
    repo = directory.clone_repo(other, str(upstream))
    assert Path(repo.working_dir).resolve() == (root / "gitlab.example" / "g" / "p").resolve()


def _bare_copy(tmp_path: Path, source: Path, name: str, commit: str = "") -> Path:
    """A bare clone of ``source`` named ``name``, with a commit adding the
    file ``commit`` on "main" if set."""
    from tests.test_ensemble_repository_versions import _git

    bare = tmp_path / name
    _git(tmp_path, "clone", "-q", "--bare", str(source), str(bare))
    _git(bare, "config", "receive.advertisePushOptions", "true")
    if commit:
        work = tmp_path / f"{name}-work"
        _git(tmp_path, "clone", "-q", str(bare), str(work))
        (work / commit).write_text(commit)
        _git(work, "add", commit)
        _git(work, "commit", "-q", "-m", commit)
        _git(work, "push", "-q", "origin", "main")
    return bare


def test_a_mirror_isn_t_pushed_to_its_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, memory_store: MemoryStore
):
    """A clone's commits on its upstream's branch aren't pushed to a mirror
    that shares the clone; the host updates a pull mirror itself."""
    from unfurl.cloudmap.host import RepositoryHost

    upstream, clone, base = _clone_of_host(tmp_path, host_ahead=False)
    mirror_path = _bare_copy(tmp_path, upstream, "mirror.git")
    mirror_url = "https://gitlab.example/g/p.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{mirror_path}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", mirror_url)
    cloud_map = CloudMap(None, "", localrepo_root=str(tmp_path / "repos"), db=memory_store({}))
    logger = Mock()
    host = RepositoryHost("h", "", "", logger)
    mirror = Repository(
        url="git://gitlab.example/g/p.git",
        path="g/p",
        protocols=["https"],
        mirror_of="git://unfurl.example/g/p.git",
        branches={"main": base},
    )
    # what the import did
    host.fetch_repo(mirror_url, mirror, cloud_map.directory)
    repo = cloud_map.directory.find_repo(mirror_url, "h")
    assert repo and Path(repo.working_dir).resolve() == clone.resolve()
    host._push_to_host(repo, mirror, cloud_map.directory, mirror_url, True)
    logger.error.assert_not_called()
    assert git.Repo(mirror_path).commit("main").hexsha == base
    assert mirror.branches == {"main": base}
    assert "is a mirror" in _logged(logger)


def test_a_mirror_on_the_same_host_is_fetched_from_its_own_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, memory_store: MemoryStore
):
    """A mirror on the host of the repository it mirrors gets a remote of
    its own in their shared clone, and is fetched and checked out from it."""
    from unfurl.cloudmap.host import RepositoryHost

    upstream, clone, base = _clone_of_host(tmp_path, host_ahead=False)
    mirror_path = _bare_copy(tmp_path, upstream, "mirror.git", commit="mirrored")
    upstream_url = "https://unfurl.example/g/p.git"
    mirror_url = "https://unfurl.example/g/m.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{upstream}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", upstream_url)
    monkeypatch.setenv("GIT_CONFIG_KEY_1", f"url.{mirror_path}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", mirror_url)
    cloud_map = CloudMap(
        None,
        "",
        localrepo_root=str(tmp_path / "repos"),
        skip_analysis=True,
        db=memory_store({}),
    )
    logger = Mock()
    host = RepositoryHost("h", "", "", logger)
    record = Repository(
        url="git://unfurl.example/g/p.git", path="g/p", protocols=["https"]
    )
    host.fetch_repo(upstream_url, record, cloud_map.directory)
    mirror = Repository(
        url="git://unfurl.example/g/m.git",
        path="g/m",
        protocols=["https"],
        mirror_of="git://unfurl.example/g/p.git",
        default_branch="main",
    )
    host._fetch_and_analyze_repo(mirror, cloud_map.directory, None, mirror_url)
    logger.error.assert_not_called()
    clone_repo = git.Repo(clone)
    mirror_head = git.Repo(mirror_path).commit("main")
    assert clone_repo.remote("h").url == upstream_url
    assert clone_repo.head.commit == mirror_head
    remote = [r for r in clone_repo.remotes if r.url == mirror_url]
    assert len(remote) == 1 and remote[0].name != "h"
    assert clone_repo.commit(f"{remote[0].name}/main") == mirror_head


@pytest.mark.parametrize("relation", ["same", "ahead", "diverged"])
def test_a_push_to_a_host_pushes_the_default_branch(
    tmp_path: Path, memory_store: MemoryStore, relation: str
):
    """The push rule compares and pushes the clone's default branch, not
    the branch it has checked out, and doesn't merge into another branch.
    The branch checked out is a commit ahead of the default branch, or, if
    that is ahead of the host, at the host's commit."""
    from unfurl.cloudmap.host import RepositoryHost
    from tests.test_ensemble_repository_versions import _git

    host_path, clone = _clone_and_host(tmp_path, relation)
    host_head = git.Repo(host_path).commit("main")
    local_main = git.Repo(clone).commit("main")
    if relation == "ahead":
        _git(clone, "checkout", "-q", "-b", "feature", host_head.hexsha)
    else:
        _git(clone, "checkout", "-q", "-b", "feature")
        (clone / "feature").write_text("feature")
        _git(clone, "add", "feature")
        _git(clone, "commit", "-q", "-m", "feature")
    feature = git.Repo(clone).head.commit
    cloud_map = CloudMap(None, "", localrepo_root=str(tmp_path / "repos"), db=memory_store({}))
    logger = Mock()
    host = RepositoryHost("h", "", "", logger)
    repo_info = Repository(
        url="git://unfurl.example/g/p.git",
        path="g/p",
        protocols=["https"],
        branches={"main": host_head.hexsha},
    )
    host._push_to_host(None, repo_info, cloud_map.directory, str(host_path), True)
    logger.error.assert_not_called()
    host_repo = git.Repo(host_path)
    assert "feature" not in host_repo.heads
    clone_repo = git.Repo(clone)
    assert clone_repo.active_branch.name == "feature"
    assert clone_repo.head.commit == feature
    if relation == "ahead":
        assert host_repo.commit("main") == local_main
        assert repo_info.branches == {"main": local_main.hexsha}
    else:
        assert host_repo.commit("main") == host_head
        assert repo_info.branches == {"main": host_head.hexsha}
        assert clone_repo.commit("main") == local_main
    if relation == "diverged":
        assert "isn't checked out" in _logged(logger)


@pytest.mark.parametrize("broken", [False, True])
def test_a_local_host_pushes_its_clone_s_default_branch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    memory_store: MemoryStore,
    broken: bool,
):
    """A local host updates the default branch of a clone with a detached
    HEAD from the cloud map's clone and pushes it. If ``broken``, a push to
    another repository fails, which is logged, and the export goes on."""
    from unfurl.cloudmap.host import LocalRepositoryHost
    from tests.test_ensemble_repository_versions import _git

    paths = _two_clone_roots(tmp_path, monkeypatch, False, "main")
    _git(paths["host_clone"], "checkout", "-q", "--detach")
    detached = git.Repo(paths["host_clone"]).head.commit
    cloudmap_head = git.Repo(paths["cloudmap_clone"]).head.commit
    if broken:
        # a clone in the host's root whose remote is missing
        clone = tmp_path / "host-repos" / "g" / "q"
        _git(tmp_path, "clone", "-q", str(paths["host_clone"]), str(clone))
        _git(clone, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    db = memory_store({})
    db.add_record(
        Repository(url="git://unfurl.example/g/p.git", path="g/p", protocols=["https"])
    )
    cloud_map = CloudMap(None, "", localrepo_root=str(tmp_path / "cloudmap-repos"), db=db)
    logger = Mock()
    host = LocalRepositoryHost("local", str(tmp_path / "host-repos"), logger=logger)
    host.to_host(cloud_map.directory, True, False)
    host_clone = git.Repo(paths["host_clone"])
    assert host_clone.head.is_detached and host_clone.head.commit == detached
    assert host_clone.commit("main") == cloudmap_head
    assert git.Repo(paths["host"]).commit("main") == cloudmap_head
    if broken:
        logger.error.assert_called_once()
        assert "missing.git" in str(logger.error.call_args)
    else:
        logger.error.assert_not_called()


@pytest.mark.parametrize("conflicting", [False, True])
def test_a_sync_doesn_t_fast_forward_a_clone_with_uncommitted_changes(
    tmp_path: Path, memory_store: MemoryStore, conflicting: bool
):
    """After the import, a sync leaves a clone with uncommitted changes on
    its branch, as the import did."""
    from unfurl.cloudmap.host import RepositoryHost
    from tests.test_ensemble_repository_versions import _git

    host_path, clone, base = _clone_of_host(tmp_path, host_ahead=True)
    _git(clone, "fetch", "-q", str(host_path), "main:refs/remotes/origin/main")
    # the host's commit added "new"
    (clone / ("new" if conflicting else "base")).write_text("changed")
    if conflicting:
        _git(clone, "add", "new")
    before = _git_state(clone)
    db = memory_store({})
    db.add_record(
        Repository(
            url="git://unfurl.example/g/p.git",
            path="g/p",
            protocols=["https"],
            default_branch="main",
        )
    )
    cloud_map = CloudMap(None, "", localrepo_root=str(tmp_path / "repos"), db=db)
    logger = Mock()
    cloud_map.directory.logger = logger
    host = RepositoryHost("h", "", "", Mock())
    host.hostname = "unfurl.example"
    cloud_map.directory.merge_from_host(host)
    assert _git_state(clone) == before
    assert git.Repo(clone).commit("main").hexsha == base
    assert "has uncommitted changes" in _logged(logger)


def test_a_host_s_credentials_aren_t_stored_in_a_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The remote added for a host with credentials has its url without
    them; git gets them from the environment when it fetches and pushes."""
    secret = "s3cret-token"
    seen: List[Tuple[str, Dict[str, str]]] = []
    fetch, push = git.Remote.fetch, git.Remote.push

    def record(name, method):
        def call(self, *args, **kw):
            seen.append((name, dict(self.repo.git.environment())))
            return method(self, *args, **kw)

        return call

    with patch.object(git.Remote, "fetch", record("fetch", fetch)), patch.object(
        git.Remote, "push", record("push", push)
    ):
        logger, host_path, host_head, clone_head = _run_gitlab_cli(
            tmp_path,
            monkeypatch,
            ["export", "--force"],
            auth_url=f"https://user:{secret}@unfurl.example/g/p.git",
        )
    new_head = git.Repo(host_path).commit("main")
    assert set(new_head.parents) == {clone_head, host_head}
    config = (tmp_path / "repos" / "g" / "p" / ".git" / "config").read_text()
    leaked = secret in config or "user@" in config
    assert not leaked
    assert {name for name, _ in seen} == {"fetch", "push"}
    for name, env in seen:
        given = (env.get("UNFURL_GIT_USERNAME"), env.get("UNFURL_GIT_PASSWORD"))
        assert given == ("user", secret), name


def test_a_clone_made_for_a_host_has_no_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, memory_store: MemoryStore
):
    """A clone made to fetch from a host with credentials gets them from the
    environment, and its origin is the url without them."""
    from unfurl.cloudmap.host import RepositoryHost
    from unfurl.logs import getLogger

    secret = "s3cret-token"
    host_path, _, _ = _clone_of_host(tmp_path, host_ahead=True)
    url = "https://unfurl.example/g/p.git"
    auth_url = f"https://user:{secret}@unfurl.example/g/p.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    for i, mapped in enumerate((url, auth_url)):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", f"url.{host_path}.insteadOf")
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", mapped)
    cloud_map = CloudMap(
        None, "", localrepo_root=str(tmp_path / "new-repos"), db=memory_store({})
    )
    host = RepositoryHost("h", "", "", getLogger("unfurl"))
    record = Repository(url="git://unfurl.example/g/p.git", path="g/p", protocols=["https"])
    seen: List[Dict[str, str]] = []
    clone_from = git.Repo.clone_from

    def record_clone(*args, **kw):
        seen.append(dict(kw.get("env") or {}))
        return clone_from(*args, **kw)

    with patch.object(git.Repo, "clone_from", side_effect=record_clone):
        repo, cloned = host.fetch_repo(auth_url, record, cloud_map.directory)
    assert repo and cloned
    assert repo.repo.head.commit == git.Repo(host_path).commit("main")
    config = (Path(repo.working_dir) / ".git" / "config").read_text()
    leaked = secret in config or "user@" in config
    assert not leaked
    assert [(env.get("UNFURL_GIT_USERNAME"), env.get("UNFURL_GIT_PASSWORD")) for env in seen] == [
        ("user", secret)
    ]


def _gitlab_manager(dryrun: bool) -> "GitlabManager":
    with patch("unfurl.cloudmap.gitlab.gitlab.Gitlab"):
        manager = GitlabManager(
            "prod", {"type": "gitlab", "url": "https://gitlab.example.com/onecommons"}
        )
    manager.dryrun = dryrun
    return manager


def _metadata_repo(**metadata) -> Repository:
    return Repository(
        name="minecraft",
        url="git://gitlab.example.com/onecommons/minecraft.git",
        path="onecommons/minecraft",
        metadata=RepositoryMetadata(**metadata),
        private=False,
    )


@pytest.mark.parametrize("dryrun", [True, False])
def test_a_gitlab_update_reports_what_changes(dryrun, caplog):
    """Updating a project logs each field that differs (CI variables by name
    only); a dry run logs the same and changes nothing."""
    manager = _gitlab_manager(dryrun)
    manager.save_internal = True
    dest_proj = Mock(description="old", topics=["games"], visibility="private")
    manager.gitlab = Mock()
    manager.gitlab.projects.get.return_value = dest_proj
    repo_info = _metadata_repo(
        description="new",
        topics=["games", "docker"],
        ci_variables={"API_TOKEN": {"key": "API_TOKEN", "value": "s3cret"}},
    )
    caplog.set_level("INFO", logger="unfurl")
    with patch("unfurl.cloudmap.gitlab.yield_ci_variables", return_value=[]), patch(
        "unfurl.cloudmap.gitlab.set_ci_variables"
    ) as set_vars:
        changed = manager.update_project_metadata(repo_info, Mock(id=1))
    expected = (
        "project minecraft: description; topics ['games'] → ['games', 'docker']; "
        "visibility private → public; CI variables API_TOKEN"
    )
    assert expected in caplog.text
    assert "s3cret" not in caplog.text
    if dryrun:
        assert "dry run: would have updated " + expected in caplog.text
        assert not changed
        dest_proj.save.assert_not_called()
        set_vars.assert_not_called()
        assert dest_proj.description == "old"
    else:
        assert "updated " + expected in caplog.text
        assert changed
        dest_proj.save.assert_called_once()
        set_vars.assert_called_once()
        assert (dest_proj.description, dest_proj.visibility) == ("new", "public")


def test_a_dry_run_says_an_unchanged_gitlab_project_is_up_to_date(caplog):
    """At verbose level only, so the default log shows only changes."""
    manager = _gitlab_manager(True)
    dest_proj = Mock(description="same", topics=["games"], visibility="public")
    manager.gitlab = Mock()
    manager.gitlab.projects.get.return_value = dest_proj
    caplog.set_level("INFO", logger="unfurl")
    manager.update_project_metadata(
        _metadata_repo(description="same", topics=["games"]), Mock(id=1)
    )
    assert "up to date" not in caplog.text
    caplog.set_level(Levels.VERBOSE.value, logger="unfurl")
    manager.update_project_metadata(
        _metadata_repo(description="same", topics=["games"]), Mock(id=1)
    )
    assert "dry run: project minecraft is up to date" in caplog.text
    assert "would have updated" not in caplog.text


@pytest.mark.parametrize("dryrun", [True, False])
def test_a_github_update_reports_what_changes(dryrun, caplog):
    with patch("unfurl.cloudmap.github.Github"), patch("unfurl.cloudmap.github.Auth"):
        manager = GithubManager(
            "gh", {"type": "github", "url": "https://github.com", "password": "token"}
        )
    manager.dryrun = dryrun
    dest = Mock(description="old", private=True)
    dest.get_topics.return_value = ["games"]
    caplog.set_level("INFO", logger="unfurl")
    changed = manager.update_project_metadata(
        _metadata_repo(description="new", topics=["games", "docker"]), dest
    )
    expected = (
        "project minecraft: description; topics ['games'] → ['docker', 'games']; "
        "visibility private → public"
    )
    assert expected in caplog.text
    if dryrun:
        assert not changed
        dest.edit.assert_not_called()
        dest.replace_topics.assert_not_called()
    else:
        assert changed
        dest.replace_topics.assert_called_once_with(["games", "docker"])
        assert dest.edit.call_count == 2


def test_an_extra_gitlab_project_is_named_and_skipped(caplog):
    """A project on the host that the cloud map doesn't list is logged by its
    own path, and left alone."""
    manager = _gitlab_manager(False)
    listed = _metadata_repo()
    extra = Mock(path_with_namespace="onecommons/blueprints/old-thing")

    def projects_of(group, projects):
        projects["onecommons/blueprints/old-thing"][0] = extra

    directory = Mock()
    directory.context.find_repositories.return_value = [listed]
    caplog.set_level("INFO", logger="unfurl")
    with patch.object(manager, "has_repository", return_value=True), patch.object(
        manager, "ensure_group", return_value=Mock()
    ), patch.object(manager, "_get_projects_from_group", side_effect=projects_of), patch.object(
        manager, "_sync_project_to_host"
    ) as sync:
        manager.to_host(directory, False, False)
    assert (
        "onecommons/blueprints/old-thing is on prod but not in the cloud map; skipping"
        in caplog.text
    )
    assert "would delete" not in caplog.text
    sync.assert_called_once()
    extra.delete.assert_not_called()


@pytest.mark.parametrize("dryrun", [True, False])
def test_a_gitlab_update_leaves_alone_what_the_record_lacks(dryrun, caplog):
    """A record with no description, topics or visibility doesn't clear the
    project's or make a private project public."""
    manager = _gitlab_manager(dryrun)
    dest_proj = Mock(description="On the host", topics=["games"], visibility="private")
    manager.gitlab = Mock()
    manager.gitlab.projects.get.return_value = dest_proj
    repo_info = _metadata_repo()
    repo_info.private = None
    caplog.set_level("INFO", logger="unfurl")
    assert not manager.update_project_metadata(repo_info, Mock(id=1))
    assert "updated project" not in caplog.text
    dest_proj.save.assert_not_called()
    assert (dest_proj.description, dest_proj.topics, dest_proj.visibility) == (
        "On the host",
        ["games"],
        "private",
    )


def _verbose(logger: Mock) -> str:
    return "\n".join(
        call.args[0] % call.args[1:] if len(call.args) > 1 else str(call.args[0])
        for call in logger.verbose.call_args_list
    )


@pytest.mark.parametrize("relation", ["same", "behind"])
def test_a_dry_fetch_logs_a_checkout_that_changes_nothing_at_verbose(
    tmp_path: Path, memory_store: MemoryStore, relation: str
):
    """At the default level, a dry import names only the clones a real one
    would move."""
    from unfurl.cloudmap.host import RepositoryHost

    host_path, clone = _clone_and_host(tmp_path, relation)
    cloud_map = CloudMap(
        None, "", localrepo_root=str(tmp_path / "repos"), skip_analysis=True,
        db=memory_store({}),
    )
    logger = Mock()
    host = RepositoryHost("h", "", "", logger)
    host.dryrun = True
    record = Repository(
        url="git://unfurl.example/g/p.git", path="g/p", protocols=["https"],
        default_branch="main",
    )
    host._fetch_and_analyze_repo(record, cloud_map.directory, None, str(host_path))
    message = "dry run: would have checked out h/main as main"
    if relation == "same":
        assert message not in _logged(logger)
        assert message in _verbose(logger)
    else:
        assert message in _logged(logger)


@pytest.mark.parametrize("relation", ["same", "behind"])
def test_a_dry_sync_logs_a_merge_that_changes_nothing_at_verbose(
    tmp_path: Path, memory_store: MemoryStore, relation: str
):
    from tests.test_ensemble_repository_versions import _git
    from unfurl.cloudmap.host import RepositoryHost

    host_path, clone = _clone_and_host(tmp_path, relation)
    _git(clone, "fetch", "-q", str(host_path), "main:refs/remotes/origin/main")
    db = memory_store({})
    db.add_record(
        Repository(
            url="git://unfurl.example/g/p.git", path="g/p", protocols=["https"],
            default_branch="main",
        )
    )
    cloud_map = CloudMap(None, "", localrepo_root=str(tmp_path / "repos"), db=db)
    cloud_map.dryrun = True
    logger = Mock()
    cloud_map.directory.logger = logger
    host = RepositoryHost("h", "", "", Mock())
    host.hostname = "unfurl.example"
    cloud_map.directory.merge_from_host(host)
    message = "dry run: would have merged origin/main into main"
    if relation == "same":
        assert message not in _logged(logger)
        assert message in _verbose(logger)
    else:
        assert message in _logged(logger)


def test_same_commit_compares_branches_and_misses_a_missing_one(tmp_path: Path):
    from tests.test_ensemble_repository_versions import _git

    _, clone = _clone_and_host(tmp_path, "same")
    _git(clone, "branch", "hosts/h")
    cloud_map = CloudMap.__new__(CloudMap)
    cloud_map.repo = GitRepo(git.Repo(clone))
    assert cloud_map._same_commit("hosts/h", "main")
    _git(clone, "commit", "-q", "--allow-empty", "-m", "more")
    assert not cloud_map._same_commit("hosts/h", "main")
    assert not cloud_map._same_commit("hosts/missing", "main")


def _local_analysis(tmp_path: Path, memory_store: MemoryStore, monkeypatch, record=True):
    """A cloud map with a clone of g/p under "repos" (and its record, if
    ``record``) in which reaching for a repository host fails, and the calls
    to ``maybe_analyze`` it records."""
    from tests.test_ensemble_repository_versions import _git

    host, clone = _clone_and_host(tmp_path, "same")
    # what the clone last fetched from its host
    _git(clone, "fetch", "-q", str(host), "main:refs/remotes/origin/main")
    db = memory_store({})
    if record:
        db.add_record(
            Repository(
                url="git://unfurl.example/g/p.git", path="g/p", protocols=["https"],
                default_branch="main",
            )
        )
    cloud_map = CloudMap(None, "", localrepo_root=str(tmp_path / "repos"), db=db)
    monkeypatch.setattr(
        CloudMap, "get_host", Mock(side_effect=AssertionError("contacted the host"))
    )
    analyzed: List[str] = []
    monkeypatch.setattr(
        Directory,
        "maybe_analyze",
        lambda self, repo_info, repo, contains, analyzed_paths=None: analyzed.append(
            repo.working_dir
        ),
    )
    logger = Mock()
    cloud_map.logger = logger
    return cloud_map, clone, analyzed, logger


def test_a_local_analysis_reads_the_clone_without_the_host(
    tmp_path: Path, memory_store: MemoryStore, monkeypatch
):
    cloud_map, clone, analyzed, _ = _local_analysis(tmp_path, memory_store, monkeypatch)
    record = cloud_map.analyze_url("git://unfurl.example/g/p.git", "local")
    assert isinstance(record, Repository)
    assert [os.path.realpath(p) for p in analyzed] == [os.path.realpath(clone)]


def test_a_local_analysis_skips_a_clone_with_uncommitted_changes(
    tmp_path: Path, memory_store: MemoryStore, monkeypatch
):
    cloud_map, clone, analyzed, logger = _local_analysis(
        tmp_path, memory_store, monkeypatch
    )
    (clone / "base").write_text("changed")
    assert cloud_map.analyze_url("git://unfurl.example/g/p.git", "local") is None
    assert not analyzed
    assert "has uncommitted changes" in _warned(logger)


@pytest.mark.parametrize(
    "url, warning",
    [
        ("git://unfurl.example/g/p.git", "isn't in the cloud map"),
        ("https://example.com/service", "can't be analyzed locally"),
    ],
)
def test_a_local_analysis_needs_a_repository_in_the_cloud_map(
    tmp_path: Path, memory_store: MemoryStore, monkeypatch, url: str, warning: str
):
    cloud_map, _, analyzed, logger = _local_analysis(
        tmp_path, memory_store, monkeypatch, record=False
    )
    assert cloud_map.analyze_url(url, "local") is None
    assert not analyzed
    assert warning in _warned(logger)


def _warned(logger: Mock) -> str:
    return "\n".join(
        call.args[0] % call.args[1:] if len(call.args) > 1 else str(call.args[0])
        for call in logger.warning.call_args_list
    )


def test_a_local_analysis_keeps_nested_analyses_local(
    tmp_path: Path, memory_store: MemoryStore, monkeypatch
):
    """The repositories and images an analyzed blueprint refers to are added
    or analyzed without their hosts or registries."""
    from unfurl.cloudmap import Directory

    cloud_map, clone, analyzed, _ = _local_analysis(tmp_path, memory_store, monkeypatch)
    nested: List[Optional[object]] = []
    url_analyzers = Mock(side_effect=AssertionError("ran a URL analyzer"))
    monkeypatch.setattr(CloudMap, "match_url_analyzer", url_analyzers)

    def analyze(self, repo_info, repo, contains, analyzed_paths=None):
        analyzed.append(repo.working_dir)
        if len(analyzed) == 1:
            # what the blueprint in g/p imports
            nested.append(cloud_map.analyze_url("git://unfurl.example/other/lib.git", "yes"))
            nested.append(cloud_map.analyze_url("pkg:oci/app?repository_url=r.example/app", "yes"))

    monkeypatch.setattr(Directory, "maybe_analyze", analyze)
    cloud_map.analyze_url("git://unfurl.example/g/p.git", "local")
    library, image = nested
    assert isinstance(library, Repository) and library.url == "git://unfurl.example/other/lib.git"
    assert image is None
    assert cloud_map._local_only is False


@pytest.mark.parametrize("relation", ["behind", "ahead", "diverged"])
def test_a_local_analysis_skips_a_clone_with_unpushed_commits(
    tmp_path: Path, memory_store: MemoryStore, monkeypatch, relation: str
):
    """Only what a remote branch has is analyzed: a clone ahead of or diverged
    from what it last fetched is skipped, one behind it is analyzed."""
    from tests.test_ensemble_repository_versions import _git

    cloud_map, clone, analyzed, logger = _local_analysis(
        tmp_path, memory_store, monkeypatch
    )
    if relation == "behind":
        _git(clone, "reset", "-q", "--hard", "HEAD~1")
    else:
        if relation == "diverged":
            _git(clone, "reset", "-q", "--hard", "HEAD~1")
        _git(clone, "commit", "-q", "--allow-empty", "-m", "local")
    record = cloud_map.analyze_url("git://unfurl.example/g/p.git", "local")
    if relation == "behind":
        assert isinstance(record, Repository) and analyzed
    else:
        assert record is None and not analyzed
        assert "has commits no remote branch has" in _warned(logger)


@pytest.mark.parametrize(
    "where, mirror", [("other", False), ("origin", False), ("upstream", True)]
)
def test_a_local_analysis_needs_the_commit_on_the_repositorys_own_remote(
    tmp_path: Path, memory_store: MemoryStore, monkeypatch, where: str, mirror: bool
):
    """A commit only another remote has is unpushed: the clone is analyzed
    only if a branch of the record's remote, or of the remote of the
    repository it mirrors, has it."""
    from tests.test_ensemble_repository_versions import _git

    cloud_map, clone, analyzed, logger = _local_analysis(
        tmp_path, memory_store, monkeypatch
    )
    record = cloud_map.directory.store.get_repository("git://unfurl.example/g/p.git")
    assert record is not None
    if mirror:
        record.mirror_of = "https://mirror.example/up/p"
    _git(clone, "remote", "add", "other", "https://gitlab.example/x/p.git")
    _git(clone, "remote", "add", "upstream", "git@mirror.example:up/p.git")
    _git(clone, "commit", "-q", "--allow-empty", "-m", "local")
    _git(clone, "update-ref", f"refs/remotes/{where}/main", "HEAD")
    result = cloud_map.analyze_url("git://unfurl.example/g/p.git", "local")
    if where == "other":
        assert result is None and not analyzed
        assert "has commits no remote branch has" in _warned(logger)
    else:
        assert isinstance(result, Repository) and analyzed


def test_the_remotes_of_a_repository_ignore_credentials_scheme_and_suffix(
    tmp_path: Path, memory_store: MemoryStore, monkeypatch
):
    from unfurl.cloudmap import _remotes_of

    _, clone, _, _ = _local_analysis(tmp_path, memory_store, monkeypatch)
    repo = GitRepo(git.Repo(clone))
    repo.repo.remote("origin").set_url("https://user:pw@unfurl.example/g/p.git")
    repo.repo.create_remote("ssh", "git@unfurl.example:g/p")
    repo.repo.create_remote("other", "https://gitlab.example/g/p.git")
    record = Repository(url="git://unfurl.example/g/p.git", path="g/p")
    assert _remotes_of(repo, record, {}) == ["origin", "ssh"]
    elsewhere = Repository(url="git://elsewhere.example/g/p.git", path="g/p")
    assert _remotes_of(repo, elsewhere, {}) == []


@pytest.mark.parametrize(
    "hosts, analyzed_it",
    [
        # the layout fetch_repo makes for a host standing in for another
        ({"staging": {"canonical_url": "https://unfurl.example"}}, True),
        ({"staging": {"canonical_url": "https://other.example"}}, False),
        ({"staging": {}}, False),
        ({"production": {"canonical_url": "https://unfurl.example"}}, False),
    ],
)
def test_a_local_analysis_reads_the_remote_of_a_host_with_a_canonical_url(
    tmp_path: Path,
    memory_store: MemoryStore,
    monkeypatch,
    hosts: Dict[str, Dict[str, str]],
    analyzed_it: bool,
):
    """A remote named after a configured host whose ``canonical_url`` maps
    its url to the repository's is the repository's remote, read from the
    configuration without connecting to the host."""
    from tests.test_ensemble_repository_versions import _git

    cloud_map, clone, analyzed, logger = _local_analysis(
        tmp_path, memory_store, monkeypatch
    )
    for manager in (GitlabManager, GithubManager):
        monkeypatch.setattr(
            manager, "__init__", Mock(side_effect=AssertionError("connected"))
        )
    for config in hosts.values():
        config.update(type="unfurl.cloud", url="https://staging.example/")
    local_env = Mock()
    local_env.get_context.return_value = {"cloudmaps": {"hosts": hosts}}
    local_env.map_value.side_effect = lambda value, rules: value
    local_env._get_repos.return_value = []
    cloud_map.local_env = local_env
    _git(clone, "remote", "rename", "origin", "staging")
    _git(clone, "remote", "set-url", "staging", "https://staging.example/g/p.git")
    # never fetched
    _git(clone, "remote", "add", "canonical", "https://unfurl.example/g/p.git")
    result = cloud_map.analyze_url("git://unfurl.example/g/p.git", "local")
    assert (result is not None) == analyzed_it
    assert bool(analyzed) == analyzed_it
    if not analyzed_it:
        assert "has commits no remote branch has" in _warned(logger)


def _applied_pointers(record: Repository) -> Set[str]:
    """The fields every ``applied`` of ``record`` lists."""
    from unfurl.cloudmap.provenance import _applied
    from unfurl.tosca_plugins.cloudmap_defs import applied_pointer

    return {
        applied_pointer(item)
        for items in _applied(record.asdict()).values()
        for item in items
    }


@pytest.mark.parametrize("through", ["local", "checkout"])
@pytest.mark.parametrize("changes", [False, True])
def test_an_analysis_of_a_checkout_applies_only_contains_to_a_host_record(
    tmp_path: Path, memory_store: MemoryStore, monkeypatch, through: str, changes: bool
):
    """A record a host sync wrote, analyzed in a checkout, is applied only
    the ``contains`` the analysis changes: the host's fields are in no
    ``applied``, however often it's analyzed."""
    cloud_map, clone, analyzed, _ = _local_analysis(tmp_path, memory_store, monkeypatch)
    record = cloud_map.directory.store.get_repository("git://unfurl.example/g/p.git")
    assert record is not None
    record.name = "p"
    record.branches = {"main": "0" * 40}
    record.metadata.description = "from the host"
    record.contains = TypeRefs.urls_fromdict(
        {"old.yaml": None, "kept.yaml": None}, keys_are_urls=True
    )
    found = ["kept.yaml", "ensemble.yaml"] if changes else ["old.yaml", "kept.yaml"]

    def analyze(self, repo_info, repo, contains, analyzed_paths=None):
        analyzed.append(repo.working_dir)
        repo_info.contains = TypeRefs.urls_fromdict(
            dict.fromkeys(found), keys_are_urls=True
        )

    monkeypatch.setattr(Directory, "maybe_analyze", analyze)
    for run in range(2):
        if through == "local":
            result = cloud_map.analyze_url("git://unfurl.example/g/p.git", "local")
        else:
            result = cloud_map.analyze_checkout(
                "git://unfurl.example/g/p.git", GitRepo(git.Repo(clone)), "main", []
            )
        assert result is record
        assert sorted(path for _, path in record.contains) == sorted(found)
        applied = _applied_pointers(record)
        assert all(p.startswith("contains/") for p in applied), applied
        if not changes:
            assert not applied
        elif run == 0:
            # a write the same analysis repeats keeps only what the record has
            assert {"contains/ensemble.yaml"} <= applied <= {
                "contains/old.yaml",
                "contains/ensemble.yaml",
            }
    assert len(analyzed) == 2


def test_an_analysis_after_a_checkout_analysis_takes_the_record_over(
    tmp_path: Path, memory_store: MemoryStore, monkeypatch
):
    """Leaving a record's fields alone lasts only for the analysis of the
    checkout: a later analysis of its url that writes it, as an import
    does, applies every field."""
    cloud_map, _, _, _ = _local_analysis(tmp_path, memory_store, monkeypatch)
    record = cloud_map.analyze_url("git://unfurl.example/g/p.git", "local")
    assert record is not None and not _applied_pointers(record)
    context = cloud_map.directory.context
    with context._tracking_provenance(record.url, new_analysis=True):
        context.add_record(record)
    assert {"path", "default_branch"} <= _applied_pointers(record)


def test_a_local_analysis_needs_a_remote_of_the_repository(
    tmp_path: Path, memory_store: MemoryStore, monkeypatch
):
    from tests.test_ensemble_repository_versions import _git

    cloud_map, clone, analyzed, logger = _local_analysis(
        tmp_path, memory_store, monkeypatch
    )
    found = cloud_map.directory.find_repo("git://unfurl.example/g/p.git", "")
    assert found is not None
    _git(clone, "remote", "set-url", "origin", "https://gitlab.example/x/p.git")
    monkeypatch.setattr(Directory, "find_repo", lambda self, url, hint: found)
    assert cloud_map.analyze_url("git://unfurl.example/g/p.git", "local") is None
    assert not analyzed
    assert "has no remote for git://unfurl.example/g/p.git" in _warned(logger)
