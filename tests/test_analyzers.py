import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
import tempfile
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from unfurl.cloudmap import (
    CloudMap,
    GithubManager,
    GitlabManager,
    RepositoryHost,
    AnalyzerRegistry,
)
from unfurl.cloudmap.provenance import (
    Provenance,
    ProvenanceTrackingContext,
    unfurl_revision as _unfurl_revision,
    discovery_sources,
    record_discovery_source,
    record_identity,
)
from unfurl.localenv import LocalEnv
from unfurl.repo import GitRepo
from unfurl.util import API_VERSION
from unfurl.cloudmap.analyzers import (
    GitHubWorkflowAnalyzer,
    GitLabPipelineAnalyzer,
    UnfurlAnalyzer,
    Analyzers,
    ensemble_from_instantiation,
)
from unfurl.tosca_plugins.cloudmap_defs import (
    Artifact,
    ArtifactMetadata,
    CloudMapRecord,
    CloudType,
    CommonMetadata,
    Discovery,
    EntitySchema,
    Instantiation,
    PipelineRunAnalyzer,
    Repository,
    RepositoryAnalyzer,
    Service,
    ServiceMetadata,
    TypeRefConstraint,
    TypeRefs,
    URLAnalyzer,
)
from tosca import global_state
UNFURL_TEST_UNFURL_GUI_TOKEN_URL = os.getenv("UNFURL_TEST_UNFURL_GUI_TOKEN_URL")
UNFURL_TEST_GITHUB_KEY = os.getenv("UNFURL_TEST_GITHUB_KEY")

skip_gitlab_integration = pytest.mark.skipif(
    not UNFURL_TEST_UNFURL_GUI_TOKEN_URL,
    reason="need UNFURL_TEST_UNFURL_GUI_TOKEN_URL set for GitLab integration tests",
)

skip_github_integration = pytest.mark.skipif(
    not UNFURL_TEST_GITHUB_KEY and not os.getenv("CI"),
    reason="need UNFURL_TEST_GITHUB_KEY set for GitHub integration tests",
)


class TestCIAnalyzers:
    """Test CI notable detection."""

    def test_gitlab_pipeline_notable_match(self, tmp_path):
        """Create a temp repo with .gitlab-ci.yml, verify GitLabPipelineAnalyzer is found."""
        (tmp_path / ".gitlab-ci.yml").write_text("stages:\n  - build\n")
        analyzer = AnalyzerRegistry(list(Analyzers))
        analyzers = analyzer.analyze_local(str(tmp_path), str(tmp_path))
        ci_analyzers = [n for n in analyzers if isinstance(n, GitLabPipelineAnalyzer)]
        assert len(ci_analyzers) == 1
        assert ci_analyzers[0].artifact_type == EntitySchema.GitLabPipeline

    def test_github_workflow_notable_match(self, tmp_path):
        """Create a temp repo with .github/workflows/ci.yml, verify GitHubWorkflowAnalyzer is found."""
        workflows_dir = tmp_path / ".github" / "workflows"
        workflows_dir.mkdir(parents=True)
        (workflows_dir / "ci.yml").write_text("name: CI\non: push\n")
        analyzer = AnalyzerRegistry(list(Analyzers))
        analyzers = analyzer.analyze_local(str(tmp_path), str(tmp_path))
        gh_analyzers = [n for n in analyzers if isinstance(n, GitHubWorkflowAnalyzer)]
        assert len(gh_analyzers) == 1
        assert gh_analyzers[0].artifact_type == EntitySchema.GitHubWorkflow

    def test_github_workflow_notable_no_workflows_dir(self, tmp_path):
        """If .github exists but no workflows/ subdir, analyze adds nothing."""
        (tmp_path / ".github").mkdir()
        (tmp_path / ".github" / "CODEOWNERS").write_text("* @owner\n")
        analyzer = AnalyzerRegistry(list(Analyzers))
        analyzers = analyzer.analyze_local(str(tmp_path), str(tmp_path))
        gh_analyzers = [n for n in analyzers if isinstance(n, GitHubWorkflowAnalyzer)]
        # The notable is created but analyze() should return None and record
        # no `contains` entries (no directory-level entry).
        assert len(gh_analyzers) == 1
        repo_info = Repository(url="git://example.com/repo.git", path="repo", name="repo")
        artifact = gh_analyzers[0].analyze(MagicMock(), repo_info, str(tmp_path))
        assert artifact is None
        assert gh_analyzers[0].contains == {}

    def test_no_ci_notable(self, tmp_path):
        """Repo without CI files returns no CI analyzers."""
        (tmp_path / "README.md").write_text("# Hello\n")
        analyzer = AnalyzerRegistry(list(Analyzers))
        analyzers = analyzer.analyze_local(str(tmp_path), str(tmp_path))
        ci_analyzers = [
            n
            for n in analyzers
            if isinstance(n, (GitLabPipelineAnalyzer, GitHubWorkflowAnalyzer))
        ]
        assert len(ci_analyzers) == 0

    def test_github_workflow_notable_analyze(self, tmp_path):
        """analyze() emits a separate artifact + `contains` entry per workflow file."""
        workflows_dir = tmp_path / ".github" / "workflows"
        workflows_dir.mkdir(parents=True)
        (workflows_dir / "ci.yml").write_text("name: CI\n")
        (workflows_dir / "release.yaml").write_text("name: Release\n")
        # non-yaml files and subdirectories are ignored
        (workflows_dir / "README.md").write_text("# workflows\n")
        (workflows_dir / "scripts").mkdir()
        repo_info = Repository(
            url="git://github.com/owner/repo.git", path="owner/repo", name="repo"
        )
        directory = MagicMock()
        # both walkers construct folder matches with the matched dir's path
        notable = GitHubWorkflowAnalyzer(".github", "")
        # artifacts are added via directory.add_record(), so analyze() returns None
        artifact = notable.analyze(directory, repo_info, str(tmp_path))
        assert artifact is None

        # one `contains` entry per workflow file, each typed as a GitHubWorkflow
        assert set(notable.contains) == {
            ".github/workflows/ci.yml",
            ".github/workflows/release.yaml",
        }
        for type_refs in notable.contains.values():
            assert EntitySchema.GitHubWorkflow in type_refs.types

        # a separate artifact was recorded for each workflow file
        recorded = [c.args[0] for c in directory.add_record.call_args_list]
        recorded_urls = {a.url for a in recorded}
        assert len(recorded) == 2
        assert any(u.endswith(".github/workflows/ci.yml") for u in recorded_urls)
        assert any(u.endswith(".github/workflows/release.yaml") for u in recorded_urls)
        for a in recorded:
            assert EntitySchema.GitHubWorkflow in a.type.types

    def test_github_workflow_analyze_nested_folder(self, tmp_path):
        """A nested match: folder is the matched .github dir's full path."""
        workflows_dir = tmp_path / "subdir" / ".github" / "workflows"
        workflows_dir.mkdir(parents=True)
        (workflows_dir / "ci.yml").write_text("name: CI\n")
        repo_info = Repository(
            url="git://github.com/owner/repo.git", path="owner/repo", name="repo"
        )
        # folder == "subdir/.github" mimics the walker's init(<matched dir path>, ...)
        notable = GitHubWorkflowAnalyzer(os.path.join("subdir", ".github"), "")
        notable.analyze(MagicMock(), repo_info, str(tmp_path))
        assert set(notable.contains) == {"subdir/.github/workflows/ci.yml"}

    def test_github_workflow_multiple_entries_in_contains(self, tmp_path):
        """add_notables records every per-file entry an analyzer contributes."""
        workflows_dir = tmp_path / ".github" / "workflows"
        workflows_dir.mkdir(parents=True)
        (workflows_dir / "ci.yml").write_text("name: CI\n")
        (workflows_dir / "release.yaml").write_text("name: Release\n")
        repo_info = Repository(
            url="git://github.com/owner/repo.git", path="owner/repo", name="repo"
        )
        notable = GitHubWorkflowAnalyzer(".github", "")
        notable.analyze(MagicMock(), repo_info, str(tmp_path))
        repo_info.add_notables([notable])
        assert set(repo_info.contains) == {
            ("", ".github/workflows/ci.yml"),
            ("", ".github/workflows/release.yaml"),
        }


class TestEnsembleInstantiation:
    """UnfurlAnalyzer._create_ensemble_instantiation_and_service() pulls the
    ensemble's last-job status/summary/time into the Instantiation."""

    def _make_manifest(self, last_job, provider=None):
        manifest = MagicMock()
        manifest.repositories.get.return_value = None  # no "spec" repo
        manifest.lastJob = last_job
        manifest.uri = "https://example.com/ensemble"
        if provider:
            manifest.tosca.topology.primary_provider.global_type = provider
        else:
            manifest.tosca.topology.primary_provider = None
        return manifest

    def _run(self, last_job):
        insts = [r for r in self._added(last_job) if isinstance(r, Instantiation)]
        assert len(insts) == 1
        return insts[0]

    def _added(self, last_job, deployment_url=None, provider=None):
        """The records the analyzer adds for an ensemble with ``last_job``."""
        analyzer = UnfurlAnalyzer(".", "ensemble.yaml")
        manifest = self._make_manifest(last_job, provider)
        repo_info = MagicMock()
        repo_info.get_current_commit.return_value = "abc123"
        directory = MagicMock()
        directory.do_analysis = False
        directory.get_artifact.return_value = None
        artifact = MagicMock()
        artifact.url = "git://example.com/repo.git#:ensemble.yaml"
        artifact.references = {}
        with patch(
            "unfurl.cloudmap.analyzers.get_deployment_url", return_value=deployment_url
        ):
            analyzer._create_ensemble_instantiation_and_service(
                manifest, repo_info, directory, "test.Type", artifact, "the_app"
            )
        return [c.args[0] for c in directory.add_record.call_args_list]

    @staticmethod
    def _status(inst):
        # deployment status lives in the Ensemble type-ref constraint
        constraint = inst.type.types[EntitySchema.Ensemble]
        return constraint.get("status") if constraint else None

    def test_lastjob_sets_status_and_metadata(self):
        last_job = {
            "changeId": 1,
            "startTime": "2026-04-01-12-00-00-000000",
            "endTime": "2026-04-01-12-30-00-000000",
            "workflow": "deploy",
            "summary": "2 instances deployed",
            "readyState": {"effective": "ok", "local": "ok"},
        }
        inst = self._run(last_job)
        assert self._status(inst) == "present"
        assert inst.metadata.created == "2026-04-01 12:30:00+00:00"
        assert inst.metadata.description == "deploy: 2 instances deployed"

    def test_lastjob_error_status_is_failed(self):
        last_job = {
            "changeId": 2,
            "startTime": "2026-04-01-12-00-00-000000",
            "endTime": "2026-04-01-12-30-00-000000",
            "workflow": "deploy",
            "summary": "1 failed",
            "readyState": {"effective": "error", "local": "error"},
        }
        inst = self._run(last_job)
        assert self._status(inst) == "failed"

    def test_the_service_has_the_deploy_status_and_the_root_node(self):
        """The Service's type ref carries the deploy status, so a query can
        drop failed ones without following, and the Instantiation names the
        root node the Service is."""
        last_job = {
            "changeId": 2,
            "startTime": "2026-04-01-12-00-00-000000",
            "endTime": "2026-04-01-12-30-00-000000",
            "workflow": "deploy",
            "summary": "1 failed",
            "readyState": {"effective": "error", "local": "error"},
        }
        url = "https://example.com/app"
        added = self._added(last_job, url)
        (service,) = [r for r in added if isinstance(r, Service)]
        (inst,) = [r for r in added if isinstance(r, Instantiation)]
        assert service.type.types == {"test.Type": {"status": "failed"}}
        assert inst.instantiated == {("the_app", url): None}

    def test_no_url_output_records_no_service(self):
        """The ensemble's uri (``https://example.com/ensemble`` here) is the
        git url of its file, nothing to connect to: only a url output makes a
        Service."""
        added = self._added(None)
        assert not [r for r in added if isinstance(r, Service)]
        (inst,) = [r for r in added if isinstance(r, Instantiation)]
        assert inst.instantiated == {}

    def test_the_instantiation_names_its_environment_s_cloud(self):
        """The environment's primary provider is the cloud the deployment
        runs in, recorded as a type's providers are; without one the
        deployment is self-hosted and records none."""
        provider = "unfurl.relationships.ConnectsTo.AWSAccount"
        (inst,) = [
            r for r in self._added(None, provider=provider) if isinstance(r, Instantiation)
        ]
        assert inst.inputs == {("implementation_requirements", provider): None}
        assert inst.asdict()["inputs"] == {"implementation_requirements": {provider: None}}
        assert self._run(None).inputs == {}

    def test_no_lastjob_leaves_status_unset(self):
        inst = self._run(None)
        assert self._status(inst) is None
        assert inst.metadata.created == ""

    def test_malformed_lastjob_does_not_raise(self):
        # missing startTime/endTime, bad status name, bad time format — all
        # tolerated by _add_lastjob without raising.
        last_job = {
            "workflow": "deploy",
            "summary": "partial",
            "readyState": {"effective": "bogus-status"},
            "endTime": "not-a-timestamp",
        }
        inst = self._run(last_job)
        # status couldn't be mapped, time couldn't be parsed -> left unset,
        # but the readable fields still come through.
        assert self._status(inst) is None
        assert inst.metadata.created == ""
        assert inst.metadata.description == "deploy: partial"



class TestEnsembleFromInstantiation:
    """ensemble_from_instantiation() rebuilds an ensemble.yaml from the
    Instantiation that UnfurlAnalyzer records for it."""

    SPEC_URL = "git://example.com/blueprint.git"

    def _instantiation(self, revision_tag, references):
        analyzer = UnfurlAnalyzer(".", "ensemble.yaml")
        spec_view = MagicMock()
        spec_view.url = "https://example.com/blueprint.git"
        spec_view.revision_tag = revision_tag
        spec_view.get_current_commit.return_value = "def456"
        manifest = MagicMock()
        manifest.repositories.get.return_value = spec_view
        manifest.lastJob = None
        manifest.uri = ""
        manifest.tosca.fragment = "spec/service_template"
        directory = MagicMock()
        directory.do_analysis = False
        directory.get_artifact.return_value = None
        artifact = MagicMock()
        artifact.url = "git://example.com/dashboard.git#:ensemble/ensemble.yaml"
        artifact.references = references
        with patch(
            "unfurl.cloudmap.analyzers.get_deployment_url", return_value=None
        ), patch(
            "unfurl.cloudmap.analyzers.get_blueprint_path",
            return_value="ensemble-template.yaml",
        ):
            analyzer._create_ensemble_instantiation_and_service(
                manifest, MagicMock(), directory, "test.Type", artifact, "the_app"
            )
        added = [c.args[0] for c in directory.add_record.call_args_list]
        insts = [r for r in added if isinstance(r, Instantiation)]
        assert len(insts) == 1
        return insts[0]

    def test_round_trip_pinned_spec(self):
        references = {
            ("", "git://example.com/std.git#v1.1.1:."): None,
            ("", "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest"): None,
        }
        inst = self._instantiation("v2.0.0", references)
        assert inst.source_ref == "v2.0.0"

        context = MagicMock()
        spec_record = Repository(
            url=self.SPEC_URL, path="blueprint", protocols=["ssh", "https"]
        )
        context.get_repository.side_effect = lambda url: (
            spec_record if url == self.SPEC_URL else None
        )
        assert ensemble_from_instantiation(inst, context) == {
            "apiVersion": API_VERSION,
            "kind": "Ensemble",
            # the fragment is dropped: +include-blueprint takes the whole file
            "+include-blueprint": {
                "file": "ensemble-template.yaml",
                "repository": "spec",
            },
            "spec": {
                "service_template": {
                    "repositories": {
                        # no Repository record: falls back to https
                        "std": {
                            "url": "https://example.com/std.git",
                            "revision": "v1.1.1",
                        },
                        # the record's preferred protocol is used
                        "spec": {
                            "url": "git@example.com:blueprint.git",
                            "revision": "v2.0.0",
                        },
                    }
                }
            },
        }

    def test_unpinned_spec_has_no_revision(self):
        inst = self._instantiation("", {})
        assert inst.source_ref == ""
        context = MagicMock()
        context.get_repository.return_value = None
        doc = ensemble_from_instantiation(inst, context)
        assert doc["spec"]["service_template"]["repositories"] == {
            "spec": {"url": "https://example.com/blueprint.git"}
        }


class TestGenericRepositoryAnalyzerFallback:
    """Generic ``RepositoryAnalyzer`` subclasses (no ``files``/``folders``
    declared) are consulted as fallbacks: for every path the walker visits
    where no name-specific class matched, ``AnalyzerRegistry`` calls
    ``init()`` on each generic class in registration order and uses the
    first instance returned.
    """

    @staticmethod
    def _make_generic_class():
        """A generic Analyzer that accepts ``*.toml`` files and reports them."""
        from unfurl.tosca_plugins.cloudmap_defs import RepositoryAnalyzer

        class TomlAnalyzer(RepositoryAnalyzer):
            files = ()  # generic — no name-keyed registration
            folders = ()
            artifact_type = EntitySchema.GenericFile
            init_calls: list = []

            @classmethod
            def init(cls, folder, file, digest=""):
                cls.init_calls.append((folder, file, digest))
                # Accept .toml files only; decline everything else.
                if file.endswith(".toml"):
                    return cls(folder, file, digest)
                return None

        return TomlAnalyzer

    def test_register_classifies_as_generic(self):
        """Classes with empty ``files``/``folders`` go onto
        ``AnalyzerRegistry.generic`` instead of the file/folder maps."""
        TomlAnalyzer = self._make_generic_class()
        analyzer = AnalyzerRegistry([TomlAnalyzer])
        assert analyzer.generic == [TomlAnalyzer]
        assert analyzer.files == {}
        assert analyzer.folders == {}

    def test_analyze_local_falls_back_to_generic(self, tmp_path):
        """``analyze_local`` consults the generic class for unmatched files
        and uses whatever ``init()`` returns."""
        TomlAnalyzer = self._make_generic_class()
        (tmp_path / "pyproject.toml").write_text("[tool.x]\n")
        (tmp_path / "README.md").write_text("# hi\n")

        analyzer = AnalyzerRegistry(list(Analyzers) + [TomlAnalyzer])
        analyzers = analyzer.analyze_local(str(tmp_path), str(tmp_path))

        # The generic class accepted pyproject.toml and produced an instance.
        toml_hits = [n for n in analyzers if isinstance(n, TomlAnalyzer)]
        assert len(toml_hits) == 1
        assert toml_hits[0].file == "pyproject.toml"

        # init() was consulted for the unmatched file.
        seen_files = {filename for (_dir, filename, _digest) in TomlAnalyzer.init_calls}
        assert "pyproject.toml" in seen_files

    def test_analyze_path_falls_back_to_generic(self, tmp_path):
        """``analyze_path`` for a single file with no name match consults
        the generic chain."""
        TomlAnalyzer = self._make_generic_class()
        (tmp_path / "Cargo.toml").write_text("[package]\nname='x'\n")

        analyzer = AnalyzerRegistry(list(Analyzers) + [TomlAnalyzer])
        result = analyzer.analyze_path("Cargo.toml", str(tmp_path))

        assert len(result) == 1
        assert isinstance(result[0], TomlAnalyzer)
        assert result[0].file == "Cargo.toml"

    def test_specific_match_wins_over_generic(self, tmp_path):
        """Name-specific classes are tried first; the generic fallback only
        runs if nothing claimed the file."""
        from unfurl.tosca_plugins.cloudmap_defs import RepositoryAnalyzer

        class NoOpGeneric(RepositoryAnalyzer):
            files = ()
            folders = ()
            init_calls: list = []

            @classmethod
            def init(cls, folder, file, digest=""):
                cls.init_calls.append(file)
                return cls(folder, file, digest)

        # .gitlab-ci.yml is claimed by the built-in GitLabPipelineAnalyzer.
        (tmp_path / ".gitlab-ci.yml").write_text("stages: []\n")

        analyzer = AnalyzerRegistry(list(Analyzers) + [NoOpGeneric])
        analyzers = analyzer.analyze_local(str(tmp_path), str(tmp_path))

        # The generic was never consulted for the matched file.
        assert ".gitlab-ci.yml" not in NoOpGeneric.init_calls
        # And exactly one notable was produced — the specific GitLab one.
        gitlab_hits = [n for n in analyzers if isinstance(n, GitLabPipelineAnalyzer)]
        assert len(gitlab_hits) == 1


class TestPipelineRunsMocked:
    """Mock-based tests for get_pipeline_runs."""

    def test_base_class_returns_empty(self):
        host = RepositoryHost.__new__(RepositoryHost)
        repo_info = Repository(url="git://example.com/repo.git", path="repo", name="repo")
        result = list(host.get_pipeline_runs(repo_info))
        assert result == []

    def test_gitlab_get_pipeline_runs(self):
        manager = GitlabManager.__new__(GitlabManager)
        manager.gitlab = MagicMock()
        manager.hostname = "gitlab.example.com"
        manager.canonical_url = ""
        # Pipeline variables are only collected with save_internal set.
        manager.save_internal = True

        mock_pipeline = MagicMock()
        mock_pipeline.id = 42
        mock_project = MagicMock()
        mock_project.pipelines.list.return_value = [mock_pipeline]

        full_pipeline = MagicMock()
        full_pipeline.id = 42
        full_pipeline.iid = 7
        full_pipeline.web_url = "https://gitlab.example.com/project/-/pipelines/42"
        full_pipeline.sha = "abc123"
        full_pipeline.status = "success"
        full_pipeline.source = "merge_request_event"
        full_pipeline.user = {"username": "octocat", "name": "The Octocat"}
        # Merge-request pipeline ref → discussion_url is derived from the iid.
        full_pipeline.ref = "refs/merge-requests/7/head"
        # GitLab returns RFC 3339 strings for timestamps.
        full_pipeline.created_at = "2026-04-01T01:00:00Z"
        full_pipeline.started_at = "2026-04-01T01:30:00Z"
        full_pipeline.finished_at = "2026-04-01T02:03:04Z"
        full_pipeline.committed_at = "2026-04-01T00:55:00Z"

        # Mock job with artifacts
        mock_job = MagicMock()
        mock_job.name = "build"
        mock_job.id = 100
        mock_job.artifacts = [{"filename": "build.zip", "size": 1024}]
        mock_job.artifacts_expire_at = "2026-04-01T00:00:00Z"
        full_pipeline.jobs.list.return_value = [mock_job]

        # Mock pipeline variables (GitLab only)
        mock_var = MagicMock()
        mock_var.key = "CI_DEBUG"
        mock_var.value = "true"
        full_pipeline.variables.list.return_value = [mock_var]

        mock_project.pipelines.get.return_value = full_pipeline
        mock_project.web_url = "https://gitlab.example.com/owner/repo"

        manager.gitlab.projects.get.return_value = mock_project

        repo_info = Repository(
            url="git://gitlab.example.com/owner/repo.git",
            path="owner/repo",
            name="repo",
        )

        results = list(manager.get_pipeline_runs(repo_info, ref="main"))
        assert len(results) == 1
        inst = results[0]
        assert inst.url == "https://gitlab.example.com/project/-/pipelines/42"
        assert EntitySchema.GitLabPipelineRun in inst.type.types
        assert inst.source_revision == "abc123"
        assert inst.metadata.title == "Pipeline #42"
        # The finished time is saved in the instantiation metadata.
        assert inst.metadata.created == "2026-04-01T02:03:04Z"
        # The merge-request URL (from the ref iid) is the discussion link.
        assert (
            inst.metadata.discussion_url
            == "https://gitlab.example.com/owner/repo/-/merge_requests/7"
        )

        # Verify properties in type constraint
        constraint = inst.type.types[EntitySchema.GitLabPipelineRun]
        assert constraint is not None
        # the CI status is mapped onto the type-ref constraint
        assert constraint["status"] == "present"
        props = constraint["properties"]
        assert props["id"] == 42
        assert props["run_number"] == 7
        assert props["status"] == "success"
        assert props["trigger"] == "merge_request_event"
        assert props["actor"] == "octocat"
        assert props["created_at"] == "2026-04-01T01:00:00Z"
        assert props["started_at"] == "2026-04-01T01:30:00Z"
        assert props["committed_at"] == "2026-04-01T00:55:00Z"
        assert props["log_url"] == "https://gitlab.example.com/project/-/pipelines/42"
        assert len(props["artifacts"]) == 1
        assert props["artifacts"][0]["name"] == "build/build.zip"
        assert props["artifacts"][0]["size"] == 1024
        assert props["artifacts_expire_at"] == "2026-04-01T00:00:00Z"
        assert len(props["variables"]) == 1
        assert props["variables"][0] == {"key": "CI_DEBUG", "value": "true"}
        assert props["finished_at"] == "2026-04-01T02:03:04Z"

        # With save_internal off, pipeline variables (which may hold
        # secrets) are not collected.
        manager.save_internal = False
        inst_no_vars = list(manager.get_pipeline_runs(repo_info, ref="main"))[0]
        props_no_vars = inst_no_vars.type.types[EntitySchema.GitLabPipelineRun][
            "properties"
        ]
        assert props_no_vars["variables"] == []

    @pytest.mark.skipif(GithubManager is None, reason="PyGithub not installed")
    def test_github_get_pipeline_runs(self):
        manager = GithubManager.__new__(GithubManager)
        manager.github = MagicMock()
        manager.hostname = "github.com"
        manager.canonical_url = ""

        mock_run = MagicMock()
        mock_run.html_url = "https://github.com/owner/repo/actions/runs/123"
        mock_run.id = 123
        mock_run.run_number = 5
        mock_run.head_sha = "def456"
        mock_run.head_branch = "main"
        mock_run.conclusion = "success"
        mock_run.status = "completed"
        mock_run.name = "CI"
        mock_run.display_title = "CI"
        mock_run.event = "pull_request"
        mock_run.path = ".github/workflows/ci.yml"
        mock_run.logs_url = "https://api.github.com/repos/owner/repo/actions/runs/123/logs"
        mock_run.actor = MagicMock(login="octocat")
        # PyGithub returns datetime objects for run timestamps.
        mock_run.created_at = datetime(2026, 4, 1, 1, 0, 0, tzinfo=timezone.utc)
        mock_run.run_started_at = datetime(2026, 4, 1, 1, 30, 0, tzinfo=timezone.utc)
        mock_run.updated_at = datetime(2026, 4, 1, 2, 3, 4, tzinfo=timezone.utc)
        # head_commit timestamp lives in the run's raw payload, not a typed attr.
        mock_run.raw_data = {"head_commit": {"timestamp": "2026-04-01T00:55:00Z"}}
        # An associated PR → discussion_url.
        mock_run.pull_requests = [MagicMock(number=42)]

        # Mock artifacts
        mock_artifact = MagicMock()
        mock_artifact.name = "dist"
        mock_artifact.archive_download_url = "https://api.github.com/repos/owner/repo/actions/artifacts/456/zip"
        mock_artifact.size_in_bytes = 2048
        mock_artifact.expires_at = "2026-04-15T00:00:00Z"
        mock_run.get_artifacts.return_value = [mock_artifact]

        mock_gh_repo = MagicMock()
        mock_gh_repo.get_workflow_runs.return_value = [mock_run]
        manager.github.get_repo.return_value = mock_gh_repo

        repo_info = Repository(
            url="git://github.com/owner/repo.git",
            path="owner/repo",
            name="repo",
        )

        results = list(manager.get_pipeline_runs(repo_info, ref="main"))
        assert len(results) == 1
        inst = results[0]
        assert inst.url == "https://github.com/owner/repo/actions/runs/123"
        assert EntitySchema.GitHubRun in inst.type.types
        assert inst.source_revision == "def456"
        assert inst.metadata.title == "CI"
        assert ".github/workflows/ci.yml" in inst.source
        # The finished time (datetime → RFC 3339 string) is saved in metadata.
        assert inst.metadata.created == "2026-04-01T02:03:04+00:00"
        # The associated PR URL (from the embedded pull_requests) is the link.
        assert inst.metadata.discussion_url == "https://github.com/owner/repo/pull/42"

        # Verify properties in type constraint
        constraint = inst.type.types[EntitySchema.GitHubRun]
        assert constraint is not None
        # the CI status is mapped onto the type-ref constraint
        assert constraint["status"] == "present"
        props = constraint["properties"]
        assert props["id"] == 123
        assert props["run_number"] == 5
        # `conclusion` ("success") wins over `status` ("completed")
        assert props["status"] == "success"
        assert props["trigger"] == "pull_request"
        assert props["actor"] == "octocat"
        assert props["created_at"] == "2026-04-01T01:00:00+00:00"
        assert props["started_at"] == "2026-04-01T01:30:00+00:00"
        assert props["committed_at"] == "2026-04-01T00:55:00Z"
        assert props["log_url"] == "https://api.github.com/repos/owner/repo/actions/runs/123/logs"
        assert len(props["artifacts"]) == 1
        assert props["artifacts"][0]["name"] == "dist"
        assert props["artifacts"][0]["size"] == 2048
        assert props["artifacts"][0]["expires_at"] == "2026-04-15T00:00:00Z"
        assert props["artifacts_expire_at"] == "2026-04-15T00:00:00Z"
        assert props["finished_at"] == "2026-04-01T02:03:04+00:00"
        # GitHub does not include variables
        assert "variables" not in props

    def test_gitlab_get_pipeline_runs_with_limit(self):
        manager = GitlabManager.__new__(GitlabManager)
        manager.gitlab = MagicMock()
        manager.hostname = "gitlab.example.com"
        manager.canonical_url = ""
        manager.save_internal = False

        pipelines = []
        for i in range(5):
            p = MagicMock()
            p.id = i
            pipelines.append(p)

        mock_project = MagicMock()
        mock_project.pipelines.list.return_value = pipelines

        def make_full_pipeline(pid):
            fp = MagicMock()
            fp.id = pid
            fp.iid = pid
            fp.web_url = f"https://gitlab.example.com/project/-/pipelines/{pid}"
            fp.sha = f"sha{pid}"
            fp.status = "success"
            fp.source = "push"
            fp.user = {"username": "octocat"}
            fp.ref = "main"
            fp.created_at = ""
            fp.started_at = ""
            fp.finished_at = f"2026-04-0{pid + 1}T00:00:00Z"
            fp.committed_at = ""
            fp.jobs.list.return_value = []
            fp.variables.list.return_value = []
            return fp

        mock_project.pipelines.get.side_effect = make_full_pipeline
        mock_project.web_url = "https://gitlab.example.com/owner/repo"
        manager.gitlab.projects.get.return_value = mock_project

        repo_info = Repository(
            url="git://gitlab.example.com/owner/repo.git",
            path="owner/repo",
            name="repo",
        )

        results = list(manager.get_pipeline_runs(repo_info, limit=2))
        assert len(results) == 2

    def test_gitlab_get_pipeline_runs_status_filter(self):
        manager = GitlabManager.__new__(GitlabManager)
        manager.gitlab = MagicMock()
        manager.hostname = "gitlab.example.com"
        manager.canonical_url = ""
        manager.save_internal = False

        statuses = ["success", "failed", "running"]
        list_items = []
        for i, st in enumerate(statuses):
            p = MagicMock()
            p.id = i
            p.status = st  # the list item carries the status
            list_items.append(p)

        mock_project = MagicMock()
        # the mocked API returns everything; filtering is what we're testing
        mock_project.pipelines.list.return_value = list_items

        def make_full_pipeline(pid):
            fp = MagicMock()
            fp.id = pid
            fp.iid = pid
            fp.web_url = f"https://gitlab.example.com/project/-/pipelines/{pid}"
            fp.sha = f"sha{pid}"
            fp.status = statuses[pid]
            fp.source = "push"
            fp.user = {"username": "octocat"}
            fp.ref = "main"
            fp.created_at = fp.started_at = fp.finished_at = fp.committed_at = ""
            fp.jobs.list.return_value = []
            fp.variables.list.return_value = []
            return fp

        mock_project.pipelines.get.side_effect = make_full_pipeline
        mock_project.web_url = "https://gitlab.example.com/owner/repo"
        manager.gitlab.projects.get.return_value = mock_project
        repo_info = Repository(
            url="git://gitlab.example.com/owner/repo.git",
            path="owner/repo",
            name="repo",
        )

        # single status -> forwarded to the API and applied client-side
        results = list(manager.get_pipeline_runs(repo_info, status=["failed"]))
        assert mock_project.pipelines.list.call_args.kwargs.get("status") == "failed"
        assert len(results) == 1
        props = results[0].type.types[EntitySchema.GitLabPipelineRun]["properties"]
        assert props["status"] == "failed"

        # multiple statuses -> no API status kwarg, client-side filter applies
        mock_project.pipelines.list.reset_mock()
        results = list(
            manager.get_pipeline_runs(repo_info, status=["success", "running"])
        )
        assert "status" not in mock_project.pipelines.list.call_args.kwargs
        got = {
            r.type.types[EntitySchema.GitLabPipelineRun]["properties"]["status"]
            for r in results
        }
        assert got == {"success", "running"}

    @pytest.mark.skipif(GithubManager is None, reason="PyGithub not installed")
    def test_github_get_pipeline_runs_status_filter(self):
        manager = GithubManager.__new__(GithubManager)
        manager.github = MagicMock()
        manager.hostname = "github.com"
        manager.canonical_url = ""

        def make_run(rid, status, conclusion):
            run = MagicMock()
            run.html_url = f"https://github.com/owner/repo/actions/runs/{rid}"
            run.id = rid
            run.run_number = rid
            run.head_sha = f"sha{rid}"
            run.head_branch = "main"
            run.status = status
            run.conclusion = conclusion
            run.name = "CI"
            run.display_title = "CI"
            run.event = "push"
            run.path = ".github/workflows/ci.yml"
            run.logs_url = f"https://api.github.com/repos/owner/repo/actions/runs/{rid}/logs"
            run.actor = MagicMock(login="octocat")
            run.created_at = None
            run.run_started_at = None
            run.updated_at = None
            run.raw_data = {}
            run.pull_requests = []
            run.get_artifacts.return_value = []
            return run

        all_runs = [
            make_run(1, "completed", "success"),
            make_run(2, "completed", "failure"),
            make_run(3, "in_progress", None),
        ]
        mock_gh_repo = MagicMock()
        mock_gh_repo.get_workflow_runs.return_value = all_runs
        manager.github.get_repo.return_value = mock_gh_repo
        repo_info = Repository(
            url="git://github.com/owner/repo.git", path="owner/repo", name="repo"
        )

        # single status (a conclusion) -> forwarded to the API and filtered
        results = list(manager.get_pipeline_runs(repo_info, status=["failure"]))
        assert mock_gh_repo.get_workflow_runs.call_args.kwargs.get("status") == "failure"
        got = {
            r.type.types[EntitySchema.GitHubRun]["properties"]["status"]
            for r in results
        }
        assert got == {"failure"}

        # multiple statuses -> no API status kwarg; matches run status OR conclusion
        mock_gh_repo.get_workflow_runs.reset_mock()
        results = list(
            manager.get_pipeline_runs(repo_info, status=["success", "in_progress"])
        )
        assert "status" not in mock_gh_repo.get_workflow_runs.call_args.kwargs
        got = {
            r.type.types[EntitySchema.GitHubRun]["properties"]["status"]
            for r in results
        }
        # run 1 matches by conclusion "success"; run 3 matches by status "in_progress"
        assert got == {"success", "in_progress"}


class TestPipelineRunAnalyzer:
    """Test PipelineRunAnalyzer matching and invocation from get_pipeline_runs."""

    @staticmethod
    def _make_analyzer():
        """A PipelineRunAnalyzer matching owner/repo's foo.yaml workflow that
        records each invocation and marks the instantiation."""
        calls: list = []

        class FooPipelineAnalyzer(PipelineRunAnalyzer):
            repositories = ("git://github.com/owner/repo.git",)
            sources = (".github/workflows/foo.yaml",)

            def analyze_pipeline_run(
                self, context, repo_info, instantiation, obj, root_path
            ):
                calls.append((obj, root_path, instantiation))
                instantiation.metadata.description = "seen"

        return FooPipelineAnalyzer, calls

    def test_find_pipeline_analyzers_matching(self):
        cls, _calls = self._make_analyzer()
        cm = CloudMap.__new__(CloudMap)
        cm.custom_analyzers = [cls]
        # no Repository records in the cloudmap -> origin chain isn't extended
        cm.directory = MagicMock()
        cm.directory.context.get_repository.return_value = None

        def repo(url, **kw):
            return Repository(url=url, path="owner/repo", name="repo", **kw)

        # exact source + normalized repo url (note: missing .git is normalized)
        assert (
            cm.find_pipeline_analyzers(
                repo("git://github.com/owner/repo"), ".github/workflows/foo.yaml"
            )
            is cls
        )
        # non-matching source -> None
        assert (
            cm.find_pipeline_analyzers(
                repo("git://github.com/owner/repo.git"), ".github/workflows/bar.yaml"
            )
            is None
        )
        # non-matching repository -> None
        assert (
            cm.find_pipeline_analyzers(
                repo("git://github.com/other/repo.git"), ".github/workflows/foo.yaml"
            )
            is None
        )
        # a fork whose fork_of points at the analyzer's repository -> matches
        assert (
            cm.find_pipeline_analyzers(
                repo(
                    "git://github.com/fork/repo.git",
                    fork_of="git://github.com/owner/repo.git",
                ),
                ".github/workflows/foo.yaml",
            )
            is cls
        )
        # a mirror whose mirror_of points at the analyzer's repository -> matches
        assert (
            cm.find_pipeline_analyzers(
                repo(
                    "git://github.com/mirror/repo.git",
                    mirror_of="git://github.com/owner/repo.git",
                ),
                ".github/workflows/foo.yaml",
            )
            is cls
        )

    def test_find_pipeline_analyzers_follows_chain(self):
        """fork_of/mirror_of are followed transitively through Repository
        records that exist in the cloudmap."""
        cls, _calls = self._make_analyzer()  # keyed on owner/repo
        cm = CloudMap.__new__(CloudMap)
        cm.custom_analyzers = [cls]

        # leaf forks mid; mid (a cloudmap record) in turn forks owner/repo
        # (the analyzer's repository). Only mid has a Repository record.
        mid = Repository(
            url="git://github.com/mid/repo.git",
            path="mid/repo",
            name="repo",
            fork_of="git://github.com/owner/repo.git",
        )
        records = {"git://github.com/mid/repo.git": mid}
        cm.directory = MagicMock()
        cm.directory.context.get_repository.side_effect = lambda url: records.get(url)

        leaf = Repository(
            url="git://github.com/leaf/repo.git",
            path="leaf/repo",
            name="repo",
            fork_of="git://github.com/mid/repo.git",
        )
        # leaf -> mid (record) -> owner/repo matches the analyzer
        assert cm.find_pipeline_analyzers(leaf, ".github/workflows/foo.yaml") is cls

        # a leaf whose chain never reaches the analyzer's repository -> None
        records["git://github.com/mid/repo.git"] = Repository(
            url="git://github.com/mid/repo.git",
            path="mid/repo",
            name="repo",
            fork_of="git://github.com/elsewhere/repo.git",
        )
        assert cm.find_pipeline_analyzers(leaf, ".github/workflows/foo.yaml") is None

    def test_find_pipeline_analyzers_chain_cycle(self):
        """A fork_of/mirror_of cycle through records terminates."""
        cls, _calls = self._make_analyzer()
        cm = CloudMap.__new__(CloudMap)
        cm.custom_analyzers = [cls]

        a = Repository(
            url="git://github.com/a/repo.git",
            path="a/repo",
            name="repo",
            fork_of="git://github.com/b/repo.git",
        )
        b = Repository(
            url="git://github.com/b/repo.git",
            path="b/repo",
            name="repo",
            fork_of="git://github.com/a/repo.git",  # back-edge -> cycle
        )
        records = {
            "git://github.com/a/repo.git": a,
            "git://github.com/b/repo.git": b,
        }
        cm.directory = MagicMock()
        cm.directory.context.get_repository.side_effect = lambda url: records.get(url)

        # neither a nor b derive from owner/repo -> None, and no infinite loop
        assert cm.find_pipeline_analyzers(a, ".github/workflows/foo.yaml") is None

    def test_find_pipeline_analyzers_source_types(self):
        """source_types matches against the source file's type refs found in
        the repository's `contains` map or on its Artifact record."""

        class TypedAnalyzer(PipelineRunAnalyzer):
            # wildcard repositories/sources; only the source type gates
            source_types = (
                TypeRefs({EntitySchema.GitHubWorkflow: None}),
            )

        cm = CloudMap.__new__(CloudMap)
        cm.custom_analyzers = [TypedAnalyzer]
        cm.directory = MagicMock()
        cm.directory.context.get_repository.return_value = None
        cm.directory.context.get_artifact.return_value = None
        cm.directory.context.get_type.return_value = None

        src = ".github/workflows/foo.yaml"

        # 1. type found in `contains` (with an extra type present too) -> match
        repo = Repository(
            url="git://github.com/owner/repo.git",
            path="owner/repo",
            name="repo",
            contains={
                src: TypeRefs(
                    {EntitySchema.GitHubWorkflow: None, EntitySchema.GenericFile: None}
                )
            },
        )
        assert cm.find_pipeline_analyzers(repo, src) is TypedAnalyzer

        # 2. `contains` has the source but not the wanted type -> None
        repo_other = Repository(
            url="git://github.com/owner/repo.git",
            path="owner/repo",
            name="repo",
            contains={src: TypeRefs({EntitySchema.GenericFile: None})},
        )
        assert cm.find_pipeline_analyzers(repo_other, src) is None

        # 3. source absent from `contains` -> fall back to the Artifact record
        repo_bare = Repository(
            url="git://github.com/owner/repo.git", path="owner/repo", name="repo"
        )
        cm.directory.context.get_artifact.return_value = Artifact(
            url=repo_bare.artifact_url(src),
            type=TypeRefs({EntitySchema.GitHubWorkflow: None}),
        )
        assert cm.find_pipeline_analyzers(repo_bare, src) is TypedAnalyzer

        # 4. no `contains` entry and no Artifact record -> None
        cm.directory.context.get_artifact.return_value = None
        assert cm.find_pipeline_analyzers(repo_bare, src) is None

    def test_find_pipeline_analyzers_source_types_all_required(self):
        """All type names in a source_types entry must be present in the
        source's type refs."""

        class TwoTypeAnalyzer(PipelineRunAnalyzer):
            source_types = (
                TypeRefs(
                    {EntitySchema.GitHubWorkflow: None, EntitySchema.GenericFile: None}
                ),
            )

        cm = CloudMap.__new__(CloudMap)
        cm.custom_analyzers = [TwoTypeAnalyzer]
        cm.directory = MagicMock()
        cm.directory.context.get_repository.return_value = None
        cm.directory.context.get_artifact.return_value = None
        cm.directory.context.get_type.return_value = None

        src = ".github/workflows/foo.yaml"
        # only one of the two wanted types present -> not a match
        repo = Repository(
            url="git://github.com/owner/repo.git",
            path="owner/repo",
            name="repo",
            contains={src: TypeRefs({EntitySchema.GitHubWorkflow: None})},
        )
        assert cm.find_pipeline_analyzers(repo, src) is None

    def test_find_pipeline_analyzers_source_types_extends(self):
        """source_types matches a base type when the source declares a subtype
        whose CloudType record (transitively) extends it."""

        base_type = "custom.BaseWorkflow"
        mid_type = "custom.MidWorkflow"
        sub_type = "custom.SubWorkflow"

        class BaseAnalyzer(PipelineRunAnalyzer):
            source_types = (TypeRefs({base_type: None}),)

        cm = CloudMap.__new__(CloudMap)
        cm.custom_analyzers = [BaseAnalyzer]
        cm.directory = MagicMock()
        cm.directory.context.get_repository.return_value = None
        cm.directory.context.get_artifact.return_value = None

        # sub_type -> mid_type -> base_type (transitive extends chain)
        type_records = {
            sub_type: CloudType(name=sub_type, kind="artifact", extends=[mid_type]),
            mid_type: CloudType(name=mid_type, kind="artifact", extends=[base_type]),
        }
        cm.directory.context.get_type.side_effect = lambda name: type_records.get(name)

        src = ".github/workflows/foo.yaml"
        repo = Repository(
            url="git://github.com/owner/repo.git",
            path="owner/repo",
            name="repo",
            contains={src: TypeRefs({sub_type: None})},
        )
        # the source only declares sub_type, but it transitively extends base_type
        assert cm.find_pipeline_analyzers(repo, src) is BaseAnalyzer

        # an unrelated base type with no record and not in the chain -> None
        class UnrelatedAnalyzer(PipelineRunAnalyzer):
            source_types = (TypeRefs({"custom.Unrelated": None}),)

        cm.custom_analyzers = [UnrelatedAnalyzer]
        assert cm.find_pipeline_analyzers(repo, src) is None

    @staticmethod
    def _make_manager_and_run():
        manager = GithubManager.__new__(GithubManager)
        manager.github = MagicMock()
        manager.hostname = "github.com"
        manager.canonical_url = ""

        run = MagicMock()
        run.html_url = "https://github.com/owner/repo/actions/runs/9"
        run.id = 9
        run.run_number = 1
        run.head_sha = "sha9"
        run.head_branch = "main"
        run.status = "completed"
        run.conclusion = "success"
        run.name = "Foo"
        run.display_title = "Foo"
        run.event = "push"
        run.path = ".github/workflows/foo.yaml"
        run.logs_url = "https://api.github.com/repos/owner/repo/actions/runs/9/logs"
        run.actor = MagicMock(login="octocat")
        run.created_at = None
        run.run_started_at = None
        run.updated_at = None
        run.raw_data = {}
        run.pull_requests = []
        run.get_artifacts.return_value = []

        mock_gh_repo = MagicMock()
        mock_gh_repo.get_workflow_runs.return_value = [run]
        manager.github.get_repo.return_value = mock_gh_repo
        return manager, run

    def test_get_pipeline_runs_invokes_analyzer(self):
        cls, calls = self._make_analyzer()
        manager, run = self._make_manager_and_run()

        from unfurl.cloudmap.db import CloudMapDB

        cm = CloudMap.__new__(CloudMap)
        cm.custom_analyzers = [cls]
        cm.analyzer_config = {}
        cm.local_env = None
        cm.directory = MagicMock()
        cm.directory.context.get_repository.return_value = None

        directory = MagicMock()
        directory.cloudmap = cm
        directory.context = ProvenanceTrackingContext(
            CloudMapDB("", contents=CloudMapDB.make_empty_cloudmap(), validate=False)
        )
        directory.find_repo.return_value = None  # not cloned -> root_path ""

        repo_info = Repository(
            url="git://github.com/owner/repo.git", path="owner/repo", name="repo"
        )
        results = list(
            manager.get_pipeline_runs(repo_info, ref="main", directory=directory)
        )
        assert len(results) == 1
        # analyzer ran with the raw run object and empty root_path
        assert len(calls) == 1
        obj, root_path, inst = calls[0]
        assert obj is run
        assert root_path == ""
        # the analyzer gets a copy, and what it changes lands on the run
        assert inst is not results[0]
        assert results[0].metadata.description == "seen"

    def test_get_pipeline_runs_safe_mode_withholds_obj(self):
        cls, calls = self._make_analyzer()
        manager, run = self._make_manager_and_run()

        cm = CloudMap.__new__(CloudMap)
        cm.custom_analyzers = [cls]
        cm.analyzer_config = {}
        cm.directory = MagicMock()
        cm.directory.context.get_repository.return_value = None

        directory = MagicMock()
        directory.cloudmap = cm
        directory.find_repo.return_value = None

        repo_info = Repository(
            url="git://github.com/owner/repo.git", path="owner/repo", name="repo"
        )
        # safe mode -> raw API object must be withheld from sandboxed analyzers
        saved = global_state.safe_mode
        global_state.safe_mode = True
        try:
            list(manager.get_pipeline_runs(repo_info, ref="main", directory=directory))
        finally:
            global_state.safe_mode = saved
        assert len(calls) == 1
        obj, _root_path, _inst = calls[0]
        assert obj is None


class TestAnalyzeUrlPipelineRuns:
    """Test that analyze_url fetches pipeline runs when URL has ref or commit."""

    def test_analyze_url_with_ref_fetches_pipelines(self, tmp_path):
        """analyze_url with a #ref fragment should call get_pipeline_runs and store results."""
        unfurl_yaml = tmp_path / "unfurl.yaml"
        unfurl_yaml.write_text(f"apiVersion: {API_VERSION}\nkind: Project\n")
        cloudmap_file = tmp_path / "cloudmap.yaml"
        local_env = LocalEnv(str(unfurl_yaml), can_be_empty=True)

        mock_instantiation = Instantiation(
            url="https://example.com/pipelines/1",
            type=TypeRefs({EntitySchema.CIRun: None}),
            source="git://example.com/owner/repo.git",
            source_revision="abc123",
            revision="abc123",
            metadata=CommonMetadata(title="Pipeline #1", description="success"),
        )

        mock_host = MagicMock(spec=RepositoryHost)
        mock_host.import_project_url.return_value = Repository(
            url="git://example.com/owner/repo.git",
            path="owner/repo",
            name="repo",
        )
        mock_host.get_pipeline_runs.return_value = [mock_instantiation]

        with patch.object(CloudMap, "get_host", return_value=mock_host):
            cm = CloudMap(
                repo=None,
                host_branch="main",
                path=str(cloudmap_file),
                local_env=local_env,
                localrepo_root=str(tmp_path),
            )
            result = cm.analyze_url(
                "https://example.com/owner/repo.git#main", "no"
            )

        assert isinstance(result, Repository)
        db = cm.directory.store
        assert "https://example.com/pipelines/1" in db.instantiations
        inst = db.instantiations["https://example.com/pipelines/1"]
        assert EntitySchema.CIRun in inst.type.types
        mock_host.get_pipeline_runs.assert_called_once_with(
            result, ref="main", commit="", directory=cm.directory, workflow_file=""
        )

    RUN = "https://example.com/pipelines/1"

    def _enriching_cloudmap(self, tmp_path, fails: bool = False):
        """A cloud map whose host yields one run, which ``_Enricher`` enriches,
        then raises if ``fails``, through the hosts' path that runs it; and a
        function to analyze it."""
        unfurl_yaml = tmp_path / "unfurl.yaml"
        unfurl_yaml.write_text(f"apiVersion: {API_VERSION}\nkind: Project\n")
        local_env = LocalEnv(str(unfurl_yaml), can_be_empty=True)
        repo_info = Repository(
            url="git://example.com/owner/repo.git", path="owner/repo", name="repo"
        )

        class _Enricher(PipelineRunAnalyzer):
            repositories = ("git://example.com/owner/repo.git",)
            version = "2.0"

            def analyze_pipeline_run(self, context, repo_info, instantiation, obj, root):
                instantiation.metadata.description = "enriched"
                if fails:
                    raise RuntimeError("boom")

        def get_pipeline_runs(repo_info, directory=None, **kw):
            run = Instantiation(
                url=self.RUN,
                type=TypeRefs({EntitySchema.CIRun: None}),
                source="git://example.com/owner/repo.git",
                metadata=CommonMetadata(title="Pipeline #1"),
            )
            # as the GitHub and GitLab hosts do
            if directory is not None:
                RepositoryHost._run_pipeline_analyzer(
                    host, directory, repo_info, run, None, ".gitlab-ci.yml"
                )
            yield run

        host = MagicMock(spec=RepositoryHost)
        host.logger = logging.getLogger("unfurl")
        host.import_project_url.return_value = repo_info
        host.get_pipeline_runs.side_effect = get_pipeline_runs
        with patch.object(CloudMap, "get_host", return_value=host):
            cm = CloudMap(
                repo=None,
                host_branch="main",
                path=str(tmp_path / "cloudmap.yaml"),
                local_env=local_env,
                localrepo_root=str(tmp_path),
            )
        cm.custom_analyzers = [_Enricher]

        def analyze(how: str = "no") -> None:
            with patch.object(CloudMap, "get_host", return_value=host):
                cm.analyze_url("https://example.com/owner/repo.git#main", how)

        return cm, _Enricher, analyze

    def test_a_run_lists_unfurl_and_the_analyzer_that_enriched_it(self, tmp_path):
        """The run lists Unfurl, whose write includes the enrichment, and the
        pipeline analyzer, without its version."""
        cm, _Enricher, analyze = self._enriching_cloudmap(tmp_path)
        analyze()
        run = cm.directory.store.instantiations[self.RUN]
        assert run.asdict()["metadata"]["description"] == "enriched"
        sources = _sources(run)
        assert sources
        for url in sources:
            assert _claim(run, url) == {
                "instantiated_by": {
                    "git://github.com/onecommons/unfurl.git#v0.0.0-test": None,
                    cm.analyzer_ref(_Enricher).url: None,
                }
            }, url

    def test_a_failed_analyzer_isn_t_listed(self, tmp_path):
        """A run whose analyzer raised lists only Unfurl."""
        cm, _Enricher, analyze = self._enriching_cloudmap(tmp_path, fails=True)
        analyze()
        run = cm.directory.store.instantiations[self.RUN]
        sources = _sources(run)
        assert sources
        for url in sources:
            assert _claim(run, url) == {
                "instantiated_by": {
                    "git://github.com/onecommons/unfurl.git#v0.0.0-test": None
                }
            }, url

    def test_reanalyzing_an_unchanged_run_leaves_its_claims(self, tmp_path):
        """A run fetched and enriched as before changes no claim, though
        Unfurl's revision has."""
        from unfurl.cloudmap import provenance

        cm, _Enricher, analyze = self._enriching_cloudmap(tmp_path)
        analyze()
        before = cm.directory.store.instantiations[self.RUN].asdict()
        with patch.object(provenance, "unfurl_revision", lambda: "v9.9.9-test"):
            analyze("yes")
        run = cm.directory.store.instantiations[self.RUN]
        assert run.asdict() == before

    def test_an_enriched_run_keeps_a_person_s_edit(self, tmp_path):
        """The analyzer's enrichment doesn't overwrite a field a person edited
        after it."""
        cm, _Enricher, analyze = self._enriching_cloudmap(tmp_path)
        analyze()
        edited = cm.directory.store.instantiations[self.RUN]
        edited.metadata.description = "mine"
        cm.directory.context.add_record(edited)
        applied = edited.metadata.discovery.applied
        assert not any("metadata/description" in fields for fields in applied.values())
        analyze("yes")
        run = cm.directory.store.instantiations[self.RUN]
        assert run.asdict()["metadata"]["description"] == "mine"
        applied = run.metadata.discovery.applied
        assert not any("metadata/description" in fields for fields in applied.values())
        for url in _sources(run):
            assert set(_claim(run, url)["instantiated_by"]) == {
                "git://github.com/onecommons/unfurl.git#v0.0.0-test",
                cm.analyzer_ref(_Enricher).url,
            }, url

    def test_analyze_url_with_commit_fetches_pipelines(self, tmp_path):
        """analyze_url with a #~commit fragment should pass commit to get_pipeline_runs."""
        unfurl_yaml = tmp_path / "unfurl.yaml"
        unfurl_yaml.write_text(f"apiVersion: {API_VERSION}\nkind: Project\n")
        cloudmap_file = tmp_path / "cloudmap.yaml"
        local_env = LocalEnv(str(unfurl_yaml), can_be_empty=True)

        mock_host = MagicMock(spec=RepositoryHost)
        mock_host.import_project_url.return_value = Repository(
            url="git://example.com/owner/repo.git",
            path="owner/repo",
            name="repo",
        )
        mock_host.get_pipeline_runs.return_value = []

        with patch.object(CloudMap, "get_host", return_value=mock_host):
            cm = CloudMap(
                repo=None,
                host_branch="main",
                path=str(cloudmap_file),
                local_env=local_env,
                localrepo_root=str(tmp_path),
            )
            cm.analyze_url(
                "https://example.com/owner/repo.git#~deadbeef", "no"
            )

        mock_host.get_pipeline_runs.assert_called_once()
        call_kwargs = mock_host.get_pipeline_runs.call_args
        assert call_kwargs[1]["ref"] == ""
        assert call_kwargs[1]["commit"] == "deadbeef"

    def test_analyze_url_ref_resolves_branch_to_commit(self, tmp_path):
        """analyze_url with a #ref resolves the ref to a commit SHA from branches."""
        unfurl_yaml = tmp_path / "unfurl.yaml"
        unfurl_yaml.write_text(f"apiVersion: {API_VERSION}\nkind: Project\n")
        cloudmap_file = tmp_path / "cloudmap.yaml"
        local_env = LocalEnv(str(unfurl_yaml), can_be_empty=True)

        mock_host = MagicMock(spec=RepositoryHost)
        mock_host.import_project_url.return_value = Repository(
            url="git://example.com/owner/repo.git",
            path="owner/repo",
            name="repo",
            branches={"main": "aaa111", "develop": "bbb222"},
        )
        mock_host.get_pipeline_runs.return_value = []

        with patch.object(CloudMap, "get_host", return_value=mock_host):
            cm = CloudMap(
                repo=None,
                host_branch="main",
                path=str(cloudmap_file),
                local_env=local_env,
                localrepo_root=str(tmp_path),
            )
            cm.analyze_url("https://example.com/owner/repo.git#main", "no")

        mock_host.get_pipeline_runs.assert_called_once()
        call_args = mock_host.get_pipeline_runs.call_args
        assert call_args[1]["ref"] == "main"
        assert call_args[1]["commit"] == "aaa111"

    def test_analyze_url_ref_resolves_tag_to_commit(self, tmp_path):
        """analyze_url with a #ref resolves the ref to a commit SHA from tags."""
        unfurl_yaml = tmp_path / "unfurl.yaml"
        unfurl_yaml.write_text(f"apiVersion: {API_VERSION}\nkind: Project\n")
        cloudmap_file = tmp_path / "cloudmap.yaml"
        local_env = LocalEnv(str(unfurl_yaml), can_be_empty=True)

        mock_host = MagicMock(spec=RepositoryHost)
        mock_host.import_project_url.return_value = Repository(
            url="git://example.com/owner/repo.git",
            path="owner/repo",
            name="repo",
            branches={"main": "aaa111"},
            tags={"v1.2.0": "ccc333"},
        )
        mock_host.get_pipeline_runs.return_value = []

        with patch.object(CloudMap, "get_host", return_value=mock_host):
            cm = CloudMap(
                repo=None,
                host_branch="main",
                path=str(cloudmap_file),
                local_env=local_env,
                localrepo_root=str(tmp_path),
            )
            cm.analyze_url("https://example.com/owner/repo.git#v1.2.0", "no")

        mock_host.get_pipeline_runs.assert_called_once()
        call_args = mock_host.get_pipeline_runs.call_args
        assert call_args[1]["ref"] == "v1.2.0"
        assert call_args[1]["commit"] == "ccc333"

    def test_analyze_url_without_ref_skips_pipelines(self, tmp_path):
        """analyze_url without ref or commit should NOT call get_pipeline_runs."""
        unfurl_yaml = tmp_path / "unfurl.yaml"
        unfurl_yaml.write_text(f"apiVersion: {API_VERSION}\nkind: Project\n")
        cloudmap_file = tmp_path / "cloudmap.yaml"
        local_env = LocalEnv(str(unfurl_yaml), can_be_empty=True)

        mock_host = MagicMock(spec=RepositoryHost)
        mock_host.import_project_url.return_value = Repository(
            url="git://example.com/owner/repo.git",
            path="owner/repo",
            name="repo",
        )

        with patch.object(CloudMap, "get_host", return_value=mock_host):
            cm = CloudMap(
                repo=None,
                host_branch="main",
                path=str(cloudmap_file),
                local_env=local_env,
                localrepo_root=str(tmp_path),
            )
            cm.analyze_url("https://example.com/owner/repo.git", "no")

        mock_host.get_pipeline_runs.assert_not_called()

    def test_analyze_url_pipeline_error_is_caught(self, tmp_path):
        """analyze_url should catch and log errors from get_pipeline_runs."""
        unfurl_yaml = tmp_path / "unfurl.yaml"
        unfurl_yaml.write_text(f"apiVersion: {API_VERSION}\nkind: Project\n")
        cloudmap_file = tmp_path / "cloudmap.yaml"
        local_env = LocalEnv(str(unfurl_yaml), can_be_empty=True)

        mock_host = MagicMock(spec=RepositoryHost)
        mock_host.import_project_url.return_value = Repository(
            url="git://example.com/owner/repo.git",
            path="owner/repo",
            name="repo",
        )
        mock_host.get_pipeline_runs.side_effect = Exception("API error")

        with patch.object(CloudMap, "get_host", return_value=mock_host):
            cm = CloudMap(
                repo=None,
                host_branch="main",
                path=str(cloudmap_file),
                local_env=local_env,
                localrepo_root=str(tmp_path),
            )
            # Should not raise
            result = cm.analyze_url(
                "https://example.com/owner/repo.git#main", "no"
            )

        assert isinstance(result, Repository)
        # No instantiations added due to error
        assert len(cm.directory.store.instantiations) == 0


class TestAFailedFetchRetractsNothing:
    """``analyze_url(url, "yes")`` on a repository it can't fetch or analyze
    leaves the url on the records that list it."""

    URL = "git://example.com/owner/repo.git"
    NULL = "pkg:generic/null"

    def _cloudmap(
        self, tmp_path: Path, host: MagicMock, source: str, clone_root: bool = True
    ) -> CloudMap:
        """A cloud map with the repository's record, and a record from before
        claims that an earlier analysis of ``source`` produced."""
        unfurl_yaml = tmp_path / "unfurl.yaml"
        unfurl_yaml.write_text(f"apiVersion: {API_VERSION}\nkind: Project\n")
        local_env = LocalEnv(str(unfurl_yaml), can_be_empty=True)
        with patch.object(CloudMap, "get_host", return_value=host):
            cm = CloudMap(
                repo=None,
                host_branch="main",
                path=str(tmp_path / "cloudmap.yaml"),
                local_env=local_env,
                localrepo_root=str(tmp_path / "clones") if clone_root else "",
            )
        db = cm.directory.store
        db.add_record(Repository(url=self.URL, path="owner/repo", name="repo"))
        db.add_record(
            Artifact(
                url=self.NULL,
                metadata=ArtifactMetadata(discovery=Discovery(sources={source: None})),
            )
        )
        return cm

    def _host(self) -> MagicMock:
        host = MagicMock(spec=RepositoryHost)
        host.canonize.side_effect = lambda url: url
        host.import_project_url.return_value = Repository(
            url=self.URL, path="owner/repo", name="repo"
        )
        host.get_pipeline_runs.return_value = []
        return host

    def _analyze(self, cm: CloudMap, host: MagicMock, url: str) -> None:
        with patch.object(CloudMap, "get_host", return_value=host):
            cm.analyze_url(url, "yes")

    def _kept(self, cm: CloudMap, source: str) -> None:
        assert _sources(cm.directory.store.artifacts[self.NULL]) == [source]

    def _fails_the_analyzer_running(self, cm: CloudMap, host: MagicMock, url: str) -> None:
        """Within an analyzer's frame, the same analysis fails the analyzer."""
        from unfurl.cloudmap.provenance import AnalyzerRef

        ref = AnalyzerRef("git://e.com/a.git#:a.py#A")
        context = cm.directory.context
        with patch.object(CloudMap, "get_host", return_value=host):
            with context._tracking_provenance("stub:outer", new_analysis=True) as provenance:
                with context._tracking_analyzer(ref):
                    cm.analyze_url(url, "yes")
        assert ref.identity in provenance.failed

    def test_an_import_that_raises(self, tmp_path: Path) -> None:
        host = self._host()
        host.import_project_url.side_effect = RuntimeError("boom")
        cm = self._cloudmap(tmp_path, host, self.URL)
        self._analyze(cm, host, self.URL)
        assert host.import_project_url.called
        self._kept(cm, self.URL)
        self._fails_the_analyzer_running(cm, host, self.URL)

    def test_a_repository_not_cloned_with_no_clone_folder(self, tmp_path: Path) -> None:
        host = self._host()
        cm = self._cloudmap(tmp_path, host, self.URL, clone_root=False)
        self._analyze(cm, host, self.URL)
        # nothing to download, so nothing is imported
        assert not host.import_project_url.called
        self._kept(cm, self.URL)
        self._fails_the_analyzer_running(cm, host, self.URL)

    def test_a_file_of_a_repository_not_cloned(self, tmp_path: Path) -> None:
        file = f"{self.URL}#:f.yaml"
        host = self._host()
        cm = self._cloudmap(tmp_path, host, file)
        self._analyze(cm, host, file)
        assert host.import_project_url.call_args.kwargs["download"] is True
        self._kept(cm, file)
        self._fails_the_analyzer_running(cm, host, file)

    def test_a_branch_the_host_doesn_t_analyze(self, tmp_path: Path) -> None:
        """The host analyzes the default branch, not the branch the url
        names."""
        from unfurl.cloudmap import Directory

        branch = f"{self.URL}#feature"

        def import_project_url(url: str, directory: Directory, download: bool = False) -> Repository:
            record = Repository(url=self.URL, path="owner/repo", name="repo")
            directory.maybe_analyze(record, MagicMock(), {})
            return record

        host = self._host()
        host.import_project_url.side_effect = import_project_url
        cm = self._cloudmap(tmp_path, host, branch)
        with patch.object(Directory, "analyze_repo", return_value=[]) as analyze_repo:
            self._analyze(cm, host, branch)
        assert analyze_repo.called
        self._kept(cm, branch)

    def test_a_host_that_imports_nothing(self, tmp_path: Path) -> None:
        """The fallback repository record isn't analyzed."""
        host = self._host()
        host.import_project_url.return_value = None
        cm = self._cloudmap(tmp_path, host, self.URL)
        self._analyze(cm, host, self.URL)
        assert host.import_project_url.called
        self._kept(cm, self.URL)

    def test_no_host(self, tmp_path: Path) -> None:
        """With no project to find a host in, nothing imports or analyzes the
        repository."""
        cm = _stub_cloudmap(tmp_path, {})
        cm.directory.do_analysis = True
        cm.directory.repos_root = str(tmp_path / "clones")
        db = cm.directory.store
        db.add_record(Repository(url=self.URL, path="owner/repo", name="repo"))
        db.add_record(
            Artifact(
                url=self.NULL,
                metadata=ArtifactMetadata(discovery=Discovery(sources={self.URL: None})),
            )
        )
        cm.analyze_url(self.URL, "yes")
        self._kept(cm, self.URL)

    def test_analyzing_a_file_leaves_analysis_on_for_the_next_url(
        self, tmp_path: Path
    ) -> None:
        """``--add a#:f.yaml --add b``: analyzing just a file turns analysis
        of the whole repository off, and back on though the file couldn't be
        analyzed."""
        from unfurl.cloudmap import Directory

        other = "git://example.com/owner/b.git"
        analyzed: List[str] = []

        def import_project_url(url: str, directory: Directory, download: bool = False) -> Repository:
            record = Repository(url=url, path="owner/x", name="x")
            directory.maybe_analyze(record, MagicMock(), {})
            return record

        host = self._host()
        host.import_project_url.side_effect = import_project_url
        cm = self._cloudmap(tmp_path, host, self.URL)
        with patch.object(
            Directory, "analyze", side_effect=lambda r, *args, **kw: analyzed.append(r.url) or []
        ), patch.object(CloudMap, "get_host", return_value=host):
            cm.analyze_url(f"{self.URL}#:f.yaml")
            cm.analyze_url(other)
        assert analyzed == [other]

    def test_a_lookup_that_fails_fails_no_analyzer(self, tmp_path: Path) -> None:
        """An analyzer's nested lookup of a repository the host can't import,
        which analyzes nothing, isn't a failure of the analysis."""
        from unfurl.cloudmap.provenance import AnalyzerRef

        host = self._host()
        host.import_project_url.side_effect = RuntimeError("boom")
        cm = self._cloudmap(tmp_path, host, self.URL)
        context = cm.directory.context
        with patch.object(CloudMap, "get_host", return_value=host):
            with context._tracking_provenance("stub:outer", new_analysis=True) as provenance:
                with context._tracking_analyzer(AnalyzerRef("git://e.com/a.git#:a.py#A")):
                    cm.analyze_url("git://example.com/owner/other.git", "no")
        assert host.import_project_url.called
        assert (provenance.failed, provenance.errors) == (set(), 0)


# Integration tests


@pytest.fixture(scope="module")
def gitlab_manager():
    """Create a GitlabManager pointing at unfurl.cloud."""
    if not UNFURL_TEST_UNFURL_GUI_TOKEN_URL:
        pytest.skip("need UNFURL_TEST_UNFURL_GUI_TOKEN_URL")
    config = {"url": UNFURL_TEST_UNFURL_GUI_TOKEN_URL, "type": "gitlab"}
    return GitlabManager("test", config)


@pytest.fixture(scope="module")
def gitlab_repo_info(gitlab_manager):
    """Import onecommons/unfurl-gui from unfurl.cloud."""
    project = gitlab_manager.gitlab.projects.get("onecommons/unfurl-gui")
    return gitlab_manager.gitlab_project_to_repository(project)


@pytest.fixture(scope="module")
def github_manager():
    """Create a GithubManager, authenticated when UNFURL_TEST_GITHUB_KEY is set.

    The skip condition has to match `skip_github_integration`, which lets CI
    run these without a key: `GithubManager` falls back to unauthenticated
    access, which is enough for the public repositories they read. When the
    two disagreed the marker said "run" and this said "skip", so the tests
    never ran in CI at all -- and without pytest's `-ra` nothing said why.
    """
    if not UNFURL_TEST_GITHUB_KEY and not os.getenv("CI"):
        pytest.skip("need UNFURL_TEST_GITHUB_KEY")
    config: Dict[str, Any] = {"url": "https://github.com", "type": "github"}
    if UNFURL_TEST_GITHUB_KEY:
        config["password"] = UNFURL_TEST_GITHUB_KEY
    return GithubManager("test", config)


@pytest.fixture(scope="module")
def github_repo_info(github_manager):
    """Import onecommons/unfurl from github.com."""
    repo = github_manager.github.get_repo("onecommons/unfurl")
    return github_manager.github_repository_to_repository(repo)


@skip_gitlab_integration
class TestGitLabPipelineRunsIntegration:
    def test_gitlab_pipeline_runs_by_ref(self, gitlab_manager, gitlab_repo_info):
        runs = list(gitlab_manager.get_pipeline_runs(gitlab_repo_info, ref="main", limit=5))
        assert len(runs) >= 1
        inst = runs[0]
        assert EntitySchema.GitLabPipelineRun in inst.type.types
        assert inst.source_revision
        assert inst.url

    def test_gitlab_pipeline_runs_by_commit(self, gitlab_manager, gitlab_repo_info):
        # the default branch rather than a hardcoded "main": `branches` is
        # capped at MAX_GIT_REFS in whatever order the API lists them, so on a
        # project with enough branches any particular name can be missing --
        # the default one is the only branch guaranteed to be there.
        branches = gitlab_repo_info.branches
        default = gitlab_repo_info.get_default_branch()
        assert default in branches, f"{default} missing from {sorted(branches)}"
        sha = branches[default]
        runs = list(
            gitlab_manager.get_pipeline_runs(gitlab_repo_info, commit=sha, limit=5)
        )
        # May have runs or not, but should not error
        for inst in runs:
            assert inst.source_revision == sha

    def test_gitlab_pipeline_runs_limit(self, gitlab_manager, gitlab_repo_info):
        runs = list(gitlab_manager.get_pipeline_runs(gitlab_repo_info, ref="main", limit=2))
        assert len(runs) <= 2


@skip_github_integration
class TestGitHubWorkflowRunsIntegration:
    def test_github_workflow_runs_by_ref(self, github_manager, github_repo_info):
        # the ref of the latest run, from the unfiltered listing: main has
        # had no runs for weeks, and the filtered one returned none in CI
        latest = github_manager.github.get_repo("onecommons/unfurl").get_workflow_runs()[0]
        ref = latest.head_branch
        runs = list(github_manager.get_pipeline_runs(github_repo_info, ref=ref, limit=5))
        assert len(runs) >= 1
        inst = runs[0]
        assert EntitySchema.GitHubRun in inst.type.types
        assert inst.source_ref == ref
        assert inst.source_revision
        assert inst.url

    def test_github_workflow_runs_by_commit(self, github_manager, github_repo_info):
        branches = github_repo_info.branches
        assert "main" in branches
        sha = branches["main"]
        runs = list(
            github_manager.get_pipeline_runs(github_repo_info, commit=sha, limit=5)
        )
        for inst in runs:
            assert inst.source_revision == sha

    def test_github_workflow_runs_limit(self, github_manager, github_repo_info):
        runs = list(github_manager.get_pipeline_runs(github_repo_info, ref="main", limit=2))
        assert len(runs) <= 2


class TestArtifactAnalyzerRegistry:
    """Tests for the URL-based ``URLAnalyzer`` dispatch on :class:`CloudMap`.

    Covers:
    - Built-in ``OCIArtifactAnalyzer`` and ``GenericPkgArtifactAnalyzer`` are
      registered via ``URLAnalyzers`` and selected by longest-prefix match.
    - A custom ``URLAnalyzer`` subclass registered via
      :meth:`CloudMap.register_url_analyzer` is dispatched by
      :meth:`CloudMap.analyze_url`.
    - When ``init_from_url`` returns ``None`` the dispatcher records nothing
      and returns ``None``.
    """

    @staticmethod
    def _make_cloudmap(tmp_path):
        unfurl_yaml = tmp_path / "unfurl.yaml"
        unfurl_yaml.write_text(f"apiVersion: {API_VERSION}\nkind: Project\n")
        cloudmap_file = tmp_path / "cloudmap.yaml"
        local_env = LocalEnv(str(unfurl_yaml), can_be_empty=True)
        return CloudMap(
            repo=None,
            host_branch="main",
            path=str(cloudmap_file),
            local_env=local_env,
            localrepo_root=str(tmp_path),
        )

    def test_match_url_longest_prefix_wins(self, tmp_path):
        """``match_url_analyzer`` yields every matching analyzer in
        longest-prefix-first order. ``pkg:oci`` beats the generic ``pkg:``
        fallback for OCI URLs; ``pkg:npm/...`` only matches the generic one;
        non-pkg URLs match nothing.
        """
        from unfurl.cloudmap.analyzers import (
            OCIArtifactAnalyzer,
            GenericPkgArtifactAnalyzer,
        )

        cm = self._make_cloudmap(tmp_path)

        oci = list(cm.match_url_analyzer("pkg:oci/library/nginx@latest"))
        assert oci == [OCIArtifactAnalyzer, GenericPkgArtifactAnalyzer]

        docker = list(cm.match_url_analyzer("pkg:docker/library/nginx@1"))
        assert docker == [OCIArtifactAnalyzer, GenericPkgArtifactAnalyzer]

        npm = list(cm.match_url_analyzer("pkg:npm/lodash@4.17.21"))
        assert npm == [GenericPkgArtifactAnalyzer]

        assert list(cm.match_url_analyzer("https://example.com/foo")) == []

    def test_generic_pkg_analyzer_creates_artifact(self, tmp_path):
        """``analyze_url()`` dispatches non-OCI PURLs to the generic analyzer,
        which produces an artifact tagged ``GenericPackage`` and populates
        ``title``/``version`` from the parsed PURL."""
        cm = self._make_cloudmap(tmp_path)
        url = "pkg:npm/lodash@4.17.21"

        artifact = cm.analyze_url(url)

        assert artifact is not None
        assert artifact.url == url
        assert EntitySchema.GenericPackage in artifact.type.types
        assert artifact.metadata.title == "lodash"
        assert artifact.metadata.version == "4.17.21"
        # Persisted in the cloudmap and idempotent on repeat calls.
        assert cm.directory.context.get_artifact(url) is artifact
        assert cm.analyze_url(url, "yes") == artifact

    def test_generic_pkg_analyzer_omits_empty_metadata(self, tmp_path):
        """When the PURL has no name/version components, ``title`` and
        ``version`` are left at their dataclass defaults rather than set to
        empty strings explicitly — keeping the YAML round-trip minimal."""
        cm = self._make_cloudmap(tmp_path)
        # pkg:<type>/ with no name and no @version
        url = "pkg:foo/"

        artifact = cm.analyze_url(url)

        assert artifact is not None
        assert artifact.url == url
        # Both fields default to "" when not parsed from the URL.
        assert artifact.metadata.title == ""
        assert artifact.metadata.version == ""

    def test_custom_analyzer_dispatch(self, tmp_path):
        """A user-registered ``URLAnalyzer`` whose ``url_schemes`` prefix
        is more specific than the built-ins is selected by
        ``match_url_analyzer`` and invoked by ``analyze_url``."""
        from unfurl.tosca_plugins.cloudmap_defs import (
            URLAnalyzer,
            Artifact,
            EntitySchema,
            TypeRefs,
        )

        class CustomTestAnalyzer(URLAnalyzer):
            # Longer than the built-in "pkg:" so it wins for "pkg:test/..."
            # but still satisfies Artifact.url's pkg/git scheme requirement.
            url_schemes = ("pkg:test",)
            artifact_type = EntitySchema.GenericFile

            def __init__(self, url):
                self.url = url

            @classmethod
            def init_from_url(cls, url, parsed):
                return cls(url)

            def analyze_url(self, directory):
                return Artifact(
                    url=self.url,
                    type=TypeRefs({EntitySchema.GenericFile: None}),
                )

        cm = self._make_cloudmap(tmp_path)
        cm.register_url_analyzer(CustomTestAnalyzer)

        url = "pkg:test/widget@1"
        # CustomTestAnalyzer is yielded first (longer prefix), the generic
        # pkg: fallback after it.
        from unfurl.cloudmap.analyzers import GenericPkgArtifactAnalyzer

        assert list(cm.match_url_analyzer(url)) == [
            CustomTestAnalyzer,
            GenericPkgArtifactAnalyzer,
        ]

        artifact = cm.analyze_url(url)
        assert artifact is not None
        assert artifact.url == url
        assert cm.directory.context.get_artifact(url) is artifact

    def test_init_from_url_decline_falls_through_to_next_analyzer(self, tmp_path):
        """When the most-specific analyzer declines via ``init_from_url``
        returning ``None``, ``analyze_url()`` walks the longest-prefix-first
        chain and falls back to the next matching analyzer (here, the
        built-in generic ``pkg:`` handler)."""
        from unfurl.tosca_plugins.cloudmap_defs import URLAnalyzer, Artifact
        from unfurl.cloudmap.analyzers import GenericPkgArtifactAnalyzer

        decline_calls: list = []

        class DecliningAnalyzer(URLAnalyzer):
            # More specific than "pkg:" so it's tried first.
            url_schemes = ("pkg:decline",)

            @classmethod
            def init_from_url(cls, url, parsed):
                decline_calls.append(url)
                return None

        cm = self._make_cloudmap(tmp_path)
        cm.register_url_analyzer(DecliningAnalyzer)

        url = "pkg:decline/widget@1"
        assert list(cm.match_url_analyzer(url)) == [
            DecliningAnalyzer,
            GenericPkgArtifactAnalyzer,
        ]

        record = cm.analyze_url(url)
        # DecliningAnalyzer.init_from_url was consulted...
        assert decline_calls == [url]
        # ...and the generic fallback created an Artifact.
        assert isinstance(record, Artifact)
        assert record.url == url
        assert cm.directory.context.get_artifact(url) is record


# ---------------------------------------------------------------------------
# Custom-analyzer loading from cloudmap config
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "test_case,custom_class_code,analyzer_config,expected_count,expected_log",
    [
        (
            "valid_custom_analyzer",
            """
from unfurl.tosca_plugins.cloudmap_defs import RepositoryAnalyzer, Repository, Artifact

class CustomTestAnalyzer(RepositoryAnalyzer):
    files = ["custom-test.yaml"]
    folders = []

    def analyze(self, directory, repo_info, root_path):
        directory.logger.info(f"CustomTestAnalyzer analyzing {self.file}")
        return None
""",
            ["analyzers/custom.py#CustomTestAnalyzer"],
            1,
            "Loaded custom CustomTestAnalyzer",
        ),
        (
            "invalid_path",
            None,  # No file created
            ["analyzers/nonexistent.py#MissingClass"],
            0,
            "Failed to load custom Analyzer",
        ),
        (
            "not_notable_subclass",
            """
class NotAAnalyzer:
    def __init__(self):
        pass
""",
            ["analyzers/notnotable.py#NotAAnalyzer"],
            0,
            "not a subclass of Analyzer",
        ),
        (
            # CloudMapView attributes like _local__env are named to match the
            # safe-mode policy (`name[0] == '_' and '__' in name`), so
            # RestrictedPython rejects the attribute access at compile time and
            # the module fails to load.
            "unsafe_underscore_access",
            """
from unfurl.tosca_plugins.cloudmap_defs import RepositoryAnalyzer

class UnsafeTestAnalyzer(RepositoryAnalyzer):
    files = ["unsafe-test.yaml"]

    def analyze(self, directory, repo_info, root_path):
        return directory._local__env
""",
            ["analyzers/unsafe.py#UnsafeTestAnalyzer"],
            0,
            "Failed to load custom Analyzer",
        ),
    ],
)
def test_custom_analyzers(
    tmp_path,
    monkeypatch,
    caplog,
    test_case,
    custom_class_code,
    analyzer_config,
    expected_count,
    expected_log,
):
    """Test loading custom Analyzer classes from cloudmaps config."""
    cloudmap_repo_path = tmp_path / "cloudmap"
    cloudmap_repo_path.mkdir()

    import git

    repo = git.Repo.init(cloudmap_repo_path)

    cloudmap_yaml = cloudmap_repo_path / "cloudmap.yaml"
    cloudmap_yaml.write_text(
        f"""apiVersion: {API_VERSION}
kind: CloudMap
repositories: {{}}
"""
    )

    repo.index.add(["cloudmap.yaml"])
    repo.index.commit("Initial commit")

    project_path = tmp_path / "project"
    project_path.mkdir()

    if custom_class_code:
        analyzers_dir = project_path / "analyzers"
        analyzers_dir.mkdir()
        class_file = analyzer_config[0].split("#")[0].split("/")[-1]
        custom_py = analyzers_dir / class_file
        custom_py.write_text(custom_class_code)

    unfurl_yaml = project_path / "unfurl.yaml"
    analyzers = "\n".join(f"        - path: {repr(path)}" for path in analyzer_config)
    unfurl_yaml.write_text(
        f"""apiVersion: {API_VERSION}
kind: Project
environments:
  defaults:
    cloudmaps:
      analyzers:
        {analyzers}
      repositories:
        cloudmap:
          url: {cloudmap_repo_path}
"""
    )

    monkeypatch.chdir(project_path)
    local_env = LocalEnv(
        str(project_path),
        can_be_empty=True,
    )

    # Analyzers are loaded in safe mode; `load_class_from_file` reads the
    # safe-mode state from the `global_state.safe_mode` global.
    saved = global_state.safe_mode
    global_state.safe_mode = True
    try:
        cloudmap = CloudMap.from_name(
            local_env,
            "cloudmap",
            None,  # clone_root
            "",  # host_name
            False,  # skip_analysis
            False,  # commit
        )
    finally:
        global_state.safe_mode = saved

    assert len(cloudmap.custom_analyzers) == expected_count
    assert expected_log in caplog.text

    if expected_count > 0:
        assert cloudmap.custom_analyzers[0].__name__ == "CustomTestAnalyzer"
        assert "custom-test.yaml" in cloudmap.directory.analyzer.files
        assert (
            cloudmap.directory.analyzer.files["custom-test.yaml"].__name__
            == "CustomTestAnalyzer"
        )



MIRROR_ANALYZER = """
from urllib.parse import urlparse
from unfurl.tosca_plugins.cloudmap_defs import RepositoryAnalyzer

class MirrorAnalyzer(RepositoryAnalyzer):
    mirrors = {}

    def set_options(self, options):
        self.mirrors = options.get("mirrors", {})

    def analyze(self, context, repo_info, root_path):
        host = urlparse(repo_info.url).netloc
        if host in self.mirrors and repo_info.path:
            url = f"git://{self.mirrors[host]}/{repo_info.path}.git"
            if context.get_record("repositories", url):
                repo_info.mirror_of = url
        return None
"""


def test_before_analysis_analyzer_gets_its_options(tmp_path, monkeypatch):
    """A ``before-analysis`` analyzer updates a repository record as it's made,
    with the options its config entry gives it."""
    cloudmap_repo = tmp_path / "cloudmap"
    cloudmap_repo.mkdir()
    (cloudmap_repo / "cloudmap.yaml").write_text(
        f"apiVersion: {API_VERSION}\nkind: CloudMap\nrepositories: {{}}\n"
    )
    import git

    repo = git.Repo.init(cloudmap_repo)
    repo.index.add(["cloudmap.yaml"])
    repo.index.commit("Initial commit")
    project = tmp_path / "project"
    (project / "analyzers").mkdir(parents=True)
    (project / "analyzers" / "mirrors.py").write_text(MIRROR_ANALYZER)
    (project / "unfurl.yaml").write_text(
        f"""apiVersion: {API_VERSION}
kind: Project
environments:
  defaults:
    cloudmaps:
      analyzers:
        - path: analyzers/mirrors.py#MirrorAnalyzer
          lifecycle: before-analysis
          options:
            mirrors:
              example.com: github.com
      repositories:
        cloudmap:
          url: {cloudmap_repo}
"""
    )
    monkeypatch.chdir(project)
    saved = global_state.safe_mode
    global_state.safe_mode = True
    try:
        cloudmap = CloudMap.from_name(
            LocalEnv(str(project), can_be_empty=True), "cloudmap", None, "", False, False
        )
    finally:
        global_state.safe_mode = saved
    # not matched against files
    assert "MirrorAnalyzer" not in {
        c.__name__ for c in cloudmap.directory.analyzer.generic
    }

    original = "git://github.com/team/repo.git"
    # github.com urls go to its repository host, so add the record directly
    cloudmap.directory.context.add_record(Repository(url=original, path="team/repo"))
    cloudmap.analyze_url("git://example.com/team/repo.git", "no")
    cloudmap.analyze_url("git://example.com/team/other.git", "no")
    cloudmap.directory.compare_forks()
    mirror = cloudmap.directory.context.get_repository("git://example.com/team/repo.git")
    assert mirror and mirror.mirror_of == original
    assert original in mirror.upstream_refs
    other = cloudmap.directory.context.get_repository("git://example.com/team/other.git")
    assert other and other.mirror_of is None


def test_analyzer_config_lifecycle(tmp_path):
    from unfurl.cloudmap import LoadedAnalyzer

    (tmp_path / "kinds.py").write_text(
        "from unfurl.tosca_plugins.cloudmap_defs import RepositoryAnalyzer, URLAnalyzer\n"
        "class Files(RepositoryAnalyzer):\n    files = ['x.yaml']\n"
        "class Urls(URLAnalyzer):\n    url_schemes = ['x:']\n"
    )
    log = MagicMock()

    def load(**entry):
        return LoadedAnalyzer.load(entry, str(tmp_path), log)

    loaded = load(path="kinds.py#Files")
    assert loaded and loaded.lifecycle == "analysis" and loaded.options == {}
    loaded = load(path="kinds.py#Files", lifecycle="before-analysis", options={"a": 1})
    assert loaded and loaded.lifecycle == "before-analysis" and loaded.options == {"a": 1}
    assert load(path="kinds.py#Urls")
    log.warning.assert_not_called()

    assert load(path="kinds.py#Files", lifecycle="after-analysis") is None
    assert "lifecycle must be one of" in log.warning.call_args[0][0]
    assert load(path="kinds.py#Urls", lifecycle="before-analysis") is None
    assert "needs a RepositoryAnalyzer" in log.warning.call_args[0][0]
    assert load(path="kinds.py#Files", options=["a"]) is None
    assert "options must be a mapping" in log.warning.call_args[0][0]


def test_safe_mode_analyzer_constructs_records(tmp_path):
    """Sandboxed analyzer code builds records directly, extensions included."""
    from unfurl.tosca_plugins.cloudmap_defs import Artifact, Service
    from unfurl.util import load_class_from_file

    (tmp_path / "records.py").write_text(
        """
from unfurl.tosca_plugins.cloudmap_defs import URLAnalyzer, Artifact, Service

class RecordBuilder(URLAnalyzer):
    @staticmethod
    def build():
        plain = Service(url="https://svc.example.com")
        extended = Artifact(
            url="pkg:npm/example", **{"org.example.notes": {"a": [1, None]}}
        )
        return plain, extended, extended.extensions

    @staticmethod
    def build_unprefixed():
        return Artifact(url="pkg:npm/example", **{"notes": 1})
"""
    )
    cls = load_class_from_file(
        "records.py#RecordBuilder", str(tmp_path), "Analyzer class", safe_mode=True
    )
    assert cls is not None
    # RestrictedPython puts its guards in the module's globals
    assert "_getattr_" in cls.build.__globals__

    plain, extended, seen = cls.build()
    assert isinstance(plain, Service) and plain.extensions == {}
    assert isinstance(extended, Artifact)
    assert extended.extensions == {"org.example.notes": {"a": [1, None]}}
    assert seen == extended.extensions
    assert extended != Artifact(url="pkg:npm/example")
    with pytest.raises(TypeError, match="authority prefix"):
        cls.build_unprefixed()

@skip_github_integration
def test_analyze_url(tmp_path, frozen_now):
    """Test CloudMap.analyze_url() correctly identifies and creates Repository, Artifact, and Service records."""

    # without a host, Unfurl calls GitHub unauthenticated: 60 calls an hour
    github_host = (
        """environments:
  defaults:
    cloudmaps:
      hosts:
        github:
          type: github
          url: https://github.com
          password:
            get_env: UNFURL_TEST_GITHUB_KEY
"""
        if UNFURL_TEST_GITHUB_KEY
        else ""
    )
    unfurl_yaml = tmp_path / "unfurl.yaml"
    unfurl_yaml.write_text(f"""apiVersion: {API_VERSION}
kind: Project
{github_host}""")

    # Create a minimal cloudmap YAML file in a temp directory
    cloudmap_file = tmp_path / "cloudmap.yaml"

    local_env = LocalEnv(str(unfurl_yaml), can_be_empty=True)
    cm = CloudMap(
        repo=None,
        host_branch="main",
        path=str(cloudmap_file),
        local_env=local_env,
        localrepo_root=str(tmp_path),
    )
    db = cm.directory.store

    # Case 1: plain git URL without file path → creates a Repository
    repo_url = "git://gitrepos.org/someorg/somerepo.git"
    repo = cm.analyze_url(repo_url, "no")
    assert isinstance(repo, Repository)
    expected_repo = _analyzed(
        Repository(
            url=repo_url,
            path="someorg/somerepo",
            name="somerepo",
        )
    )
    assert repo == expected_repo
    assert db.repositories[repo_url] is repo
    # Calling again should return None when the Repository already exists and analyze == "no"
    repo2 = cm.analyze_url(repo_url, "no")
    assert repo2 is None

    # Case 2: git URL with a file path fragment → creates Repository + Artifact
    requested_url = "https://github.com/nginxinc/docker-nginx.git#:modules/Dockerfile"
    result = cm.analyze_url(requested_url)
    # Repository.contains is keyed by (label, url); url is the repo-relative path
    assert result.contains == {
        ("", "modules/Dockerfile"): TypeRefs(
            {"cloudmap.artifacts.Containerfile": None}
        )
    }
    artifact_url = f"{result.url}#:modules/Dockerfile"
    assert artifact_url in db.artifacts, list(db.artifacts)
    artifact = db.artifacts[artifact_url]
    expected_artifact = Artifact(
        url=artifact_url,
        type=TypeRefs({EntitySchema.ContainerFile: None}),
        # The analyzed url is recorded because it isn't this record's own key:
        # github redirects nginxinc/docker-nginx to nginx/docker-nginx, so the
        # record is keyed under the new name. Recorded in canonical `git://`
        # form, so the spelling used to request it doesn't matter, and with
        # its repository, as an analysis of the repository would record it.
        # For the same reason the url doesn't name the record, so it's marked
        # dependent.
        metadata=ArtifactMetadata(
            discovery=Discovery(
                sources={
                    "git://github.com/nginxinc/docker-nginx.git": _built_in("ContainerBuilderAnalyzer"),
                    "git://github.com/nginxinc/docker-nginx.git#:modules/Dockerfile": _built_in(
                        "ContainerBuilderAnalyzer"
                    ),
                },
                applied={
                    "git://github.com/nginxinc/docker-nginx.git#:modules/Dockerfile": [
                        "type/cloudmap.artifacts.Containerfile"
                    ]
                },
                dependent=True,
                last_changed=_NOW,
            )
        ),
    )
    assert artifact == expected_artifact

    # Case 3: pkg:oci PURL with pinned tag → creates Artifact + Instantiation via OCI
    pkg_url = "pkg:oci/nginx?repository_url=docker.io/library/nginx&tag=1.27.4"
    oci_artifact = cm.analyze_url(pkg_url, "yes")
    instantiation_url = "https://registry-1.docker.io/v2/library/nginx/blobs/sha256:96536756f4a7391a16ef8abf336c7f7ac73cc94fb2b77ab406add4a8bcaa3635"
    expected_oci = _analyzed(Artifact(
        url=pkg_url,
        type=TypeRefs({"cloudmap.artifacts.oci.Image": None}),
        instantiated_by={instantiation_url: None},
        digest="sha256:09369da6b10306312cd908661320086bf87fbae1b6b0c49a1f50ba531fef2eab",
        metadata=ArtifactMetadata(
            description="Official build of Nginx.",
            homepage_url="https://hub.docker.com/_/nginx",
            source_revision="cffeb933620093bc0c08c0b28c3d5cbaec79d729",
            source_url="https://github.com/nginxinc/docker-nginx.git#cffeb933620093bc0c08c0b28c3d5cbaec79d729:mainline/debian",
            version="1.27.4",
            created="2025-02-05T21:27:16Z",
            platforms=[
                {"architecture": "amd64", "os": "linux"},
                {"architecture": "arm", "os": "linux"},
                {"architecture": "arm", "os": "linux"},
                {"architecture": "arm64", "os": "linux"},
                {"architecture": "386", "os": "linux"},
                {"architecture": "mips64le", "os": "linux"},
                {"architecture": "ppc64le", "os": "linux"},
                {"architecture": "s390x", "os": "linux"},
            ],
            discovery=Discovery(
                sources={
                    "https://registry-1.docker.io/v2/library/nginx/manifests/sha256:09369da6b10306312cd908661320086bf87fbae1b6b0c49a1f50ba531fef2eab": None,
                    "https://hub.docker.com/v2/repositories/library/nginx/": None,
                },
            ),
        ),
    ))
    assert oci_artifact == expected_oci
    assert db.artifacts[pkg_url] is oci_artifact

    # Verify the Instantiation record was also created
    assert instantiation_url in db.instantiations
    expected_instantiation = Instantiation(
        url=instantiation_url,
        type=TypeRefs({
            "cloudmap.artifacts.InTotoAttestation": None,
            "cloudmap.artifacts.SpdxDocument": None,
        }),
        instantiated={
            "pkg:oci/nginx?repository_url=docker.io/library/nginx&tag=1.27.4": None
        },
        digest="sha256:96536756f4a7391a16ef8abf336c7f7ac73cc94fb2b77ab406add4a8bcaa3635",
        source_revision="cffeb933620093bc0c08c0b28c3d5cbaec79d729",
        source="https://github.com/nginxinc/docker-nginx.git#cffeb933620093bc0c08c0b28c3d5cbaec79d729:mainline/debian",
    )
    # an image's build exists on its own: the analysis that adds it claims it
    # but doesn't mark it dependent
    from unfurl.cloudmap.provenance import field_pointers

    expected_instantiation.metadata.discovery = Discovery(
        sources={pkg_url: _built_in("OCIArtifactAnalyzer")},
        applied={pkg_url: sorted(field_pointers(expected_instantiation.asdict()))},
        last_changed=_NOW,
    )
    assert db.instantiations[instantiation_url] == expected_instantiation

    # Case 4: regular HTTPS URL → creates a Service
    svc_url = "https://example.com/myservice"
    service = cm.analyze_url(svc_url, "no")
    expected_service = _analyzed(Service(url=svc_url))
    assert service == expected_service
    assert db.services[svc_url] is service
    # Calling again is idempotent
    service2 = cm.analyze_url(svc_url, "yes")
    assert service2 == service

    # Case 5: missing git repository → should return None and not create a record
    assert cm.analyze_url("git://github.com/onecommons/does-not-exist", "no") is None

    # Case 6: git+https scheme URL → treated as git repository
    gitplus_repo = cm.analyze_url("git+https://rando.com/org/repo.git", "no")
    expected_gitplus = _analyzed(Repository(
        url="git://rando.com/org/repo.git",
        path="org/repo",
        name="repo",
        protocols=["https"],
    ))
    assert gitplus_repo == expected_gitplus


def _built_in(name: str, module: str = "unfurl/cloudmap/analyzers.py") -> Dict[str, Any]:
    """The claim of the built-in analyzer ``name``, at the revision the tests pin."""
    url = f"git://github.com/onecommons/unfurl.git#v0.0.0-test:{module}#{name}"
    return {EntitySchema.CloudMapAnalyzer: {"instantiated_by": {url: None}}}


_NOW = "2026-01-01T00:00:00Z"


@pytest.fixture
def frozen_now(monkeypatch):
    """Analysis stamps records with :data:`_NOW`."""
    from unfurl.cloudmap import provenance

    monkeypatch.setattr(provenance, "_now", lambda: _NOW)


def _analyzed(record):
    """``record`` as analyzing its own url leaves it: owning its fields, and
    stamped by :func:`frozen_now`."""
    from unfurl.cloudmap.provenance import field_pointers

    discovery = record.metadata.discovery or Discovery()
    discovery.applied = {record.key: sorted(field_pointers(record.asdict()))}
    discovery.last_changed = _NOW
    record.metadata.discovery = discovery
    return record


def test_analyze_url_generic_purl(tmp_path, frozen_now):
    """Test CloudMap.analyze_url() with generic (non-OCI/Docker) PURLs."""

    cloudmap_file = tmp_path / "cloudmap.yaml"

    cm = CloudMap(
        repo=None, host_branch="main", path=str(cloudmap_file), skip_analysis=True
    )
    db = cm.directory.store

    # Simple PURL with name and version
    npm_url = "pkg:npm/express@4.18.2"
    npm_art = cm.analyze_url(npm_url, "no")
    expected_npm = Artifact(
        url=npm_url,
        type=TypeRefs({EntitySchema.GenericPackage: None}),
        metadata=ArtifactMetadata(title="express", version="4.18.2"),
    )
    assert npm_art == _analyzed(expected_npm)
    assert db.artifacts[npm_url] is npm_art

    # PURL with namespace
    maven_url = "pkg:maven/org.apache.xmlgraphics/batik-anim@1.9.1"
    maven_art = cm.analyze_url(maven_url, "no")
    expected_maven = Artifact(
        url=maven_url,
        type=TypeRefs({EntitySchema.GenericPackage: None}),
        metadata=ArtifactMetadata(title="batik-anim", version="1.9.1"),
    )
    assert maven_art == _analyzed(expected_maven)

    # PURL without version
    pypi_url = "pkg:pypi/requests"
    pypi_art = cm.analyze_url(pypi_url, "no")
    expected_pypi = Artifact(
        url=pypi_url,
        type=TypeRefs({EntitySchema.GenericPackage: None}),
        metadata=ArtifactMetadata(title="requests"),
    )
    assert pypi_art == _analyzed(expected_pypi)

    # # Idempotent
    # pypi_art2 = cm.analyze_url(pypi_url, "no")
    # assert pypi_art2 is pypi_art


class _StubURLAnalyzer(URLAnalyzer):
    """Produces whatever the test set in ``emits`` for the url being analyzed.

    Lets a test change what a source produces between runs, which is what
    ``analyze_url(..., "yes")`` is meant to notice. ``recurses`` maps a
    url to the urls its analyzer analyzes in turn, asking for "yes" as
    analyzers do, so a test can nest analyses.
    """

    url_schemes = ("stub:",)
    emits: dict = {}
    recurses: dict = {}

    def __init__(self, url: str):
        self.url = url

    @classmethod
    def init_from_url(cls, url, parsed):
        return cls(url) if url in cls.emits else None

    def analyze_url(self, directory):
        primary = None
        for record in self.emits[self.url]:
            if isinstance(record, Artifact) and primary is None:
                primary = record  # returned for the caller to add
            else:
                directory.add_record(record)
        for url in self.recurses.get(self.url, ()):
            directory.analyze_url(url, "yes")
        return primary


def _stub_cloudmap(tmp_path, emits, recurses=None):
    _StubURLAnalyzer.emits = emits
    _StubURLAnalyzer.recurses = recurses or {}
    cm = CloudMap(
        repo=None,
        host_branch="main",
        path=str(tmp_path / "cloudmap.yaml"),
        skip_analysis=True,
    )
    cm.register_url_analyzer(_StubURLAnalyzer)
    return cm


def _sources(record):
    return discovery_sources(record)


def test_analyze_url_records_discovery_source(tmp_path):
    """Every record an analysis produces is attributed to the analyzed url."""
    cm = _stub_cloudmap(
        tmp_path,
        {
            "stub:one": [
                Artifact(url="pkg:generic/main"),
                CloudType(name="some.Type", kind="component"),
                Service(url="https://svc.example.com"),
            ]
        },
    )
    cm.analyze_url("stub:one")
    db = cm.directory.store

    for record in (
        db.artifacts["pkg:generic/main"],
        db.types["some.Type"],
        db.services["https://svc.example.com"],
    ):
        assert _sources(record) == ["stub:one"], record


def test_analyze_url_attributes_a_nested_analysis_to_its_own_url(tmp_path):
    """A record a nested analysis produces is discovered from the url that
    analysis is of, not from the analysis that reached it, so a record many
    analyses reach doesn't collect a source from each."""
    cm = _stub_cloudmap(
        tmp_path,
        {
            "stub:outer": [Artifact(url="pkg:generic/outer")],
            "stub:inner": [
                Artifact(url="pkg:generic/inner"),
                CloudType(name="inner.Type", kind="component"),
            ],
        },
        recurses={"stub:outer": ["stub:inner"]},
    )
    cm.analyze_url("stub:outer")
    db = cm.directory.store

    assert _sources(db.artifacts["pkg:generic/outer"]) == ["stub:outer"]
    for record in (db.artifacts["pkg:generic/inner"], db.types["inner.Type"]):
        assert _sources(record) == ["stub:inner"], record

    # the outer url no longer leads here; that doesn't touch them
    _StubURLAnalyzer.recurses = {}
    cm.analyze_url("stub:outer", "yes")
    assert _sources(db.artifacts["pkg:generic/inner"]) == ["stub:inner"]
    assert _sources(db.types["inner.Type"]) == ["stub:inner"]


def test_only_the_analysis_asked_for_sweeps(tmp_path):
    """Neither a nested analysis nor "default" on a url already recorded
    removes what the url no longer produces; analyzing it with "yes" does."""
    cm = _stub_cloudmap(
        tmp_path,
        {
            "stub:outer": [Artifact(url="pkg:generic/outer")],
            "stub:inner": [
                Artifact(url="pkg:generic/inner"),
                Artifact(url="pkg:generic/dropped"),
            ],
        },
        recurses={"stub:outer": ["stub:inner"]},
    )
    cm.analyze_url("stub:outer")
    db = cm.directory.store
    _StubURLAnalyzer.emits["stub:inner"] = [Artifact(url="pkg:generic/inner")]

    dropped = db.artifacts["pkg:generic/dropped"]
    cm.analyze_url("stub:outer", "yes")
    assert _sources(dropped) == ["stub:inner"], "a nested analysis swept"
    cm.analyze_url("stub:inner")
    assert _sources(dropped) == ["stub:inner"], '"default" swept'
    cm.analyze_url("stub:inner", "yes")
    assert _sources(dropped) == []


def test_analyze_url_replace_keeps_records_with_other_sources(tmp_path):
    """A source that stops producing a record leaves the other sources' claims,
    and the record stays once none is left."""
    shared = CloudType(name="shared.Type", kind="component")
    cm = _stub_cloudmap(
        tmp_path,
        {
            "stub:one": [Artifact(url="pkg:generic/a"), shared],
            "stub:two": [Artifact(url="pkg:generic/b"), shared],
        },
    )
    cm.analyze_url("stub:one")
    cm.analyze_url("stub:two")
    db = cm.directory.store
    assert _sources(db.types["shared.Type"]) == ["stub:one", "stub:two"]

    # stub:one stops producing the shared type; stub:two still does
    _StubURLAnalyzer.emits["stub:one"] = [Artifact(url="pkg:generic/a")]
    cm.analyze_url("stub:one", "yes")

    assert _sources(db.types["shared.Type"]) == ["stub:two"]

    # stub:two stops too
    _StubURLAnalyzer.emits["stub:two"] = [Artifact(url="pkg:generic/b")]
    cm.analyze_url("stub:two", "yes")
    assert _sources(db.types["shared.Type"]) == []


def test_a_sweep_keeps_a_type_another_record_uses(tmp_path):
    """A type the first of two blueprints created stays when that blueprint
    drops it; the second blueprint's artifact still has that type."""

    def typed(url):
        return Artifact(url=url, type=TypeRefs({"dep.Type": None}))

    cm = _stub_cloudmap(
        tmp_path,
        {
            "stub:one": [typed("pkg:generic/a"), CloudType(name="dep.Type", kind="component")],
            "stub:two": [typed("pkg:generic/b")],
        },
    )
    cm.analyze_url("stub:one")
    cm.analyze_url("stub:two")
    db = cm.directory.store
    assert _sources(db.types["dep.Type"]) == ["stub:one"]

    _StubURLAnalyzer.emits["stub:one"] = [Artifact(url="pkg:generic/a")]
    cm.analyze_url("stub:one", "yes")
    assert _sources(db.types["dep.Type"]) == []
    assert "dep.Type" in db.types

    from unfurl.cloudmap.gc import find_garbage

    assert find_garbage(db) == [], "pkg:generic/b still has the type"
    _StubURLAnalyzer.emits["stub:two"] = [Artifact(url="pkg:generic/b")]
    cm.analyze_url("stub:two", "yes")
    assert [record.key for record in find_garbage(db)] == ["dep.Type"]


def test_replace_never_deletes(tmp_path):
    """A record asked for by name, added outside analysis, edited since or
    created by the analysis loses the source when the analysis that went on to
    produce it stops, and stays."""
    still = Artifact(url="pkg:generic/still")
    cm = _stub_cloudmap(
        tmp_path,
        {
            "stub:asked": [Service(url="stub:asked")],
            "stub:one": [
                still,
                Service(url="stub:asked"),
                Artifact(url="pkg:generic/made"),
                Artifact(url="pkg:generic/edited"),
                Service(url="https://added.example.com"),
            ],
        },
    )
    db = cm.directory.store
    context = cm.directory.context
    # outside any analysis, as a host import is
    context.add_record(Service(url="https://added.example.com"))
    cm.analyze_url("stub:asked")
    cm.analyze_url("stub:one")
    edited = db.artifacts["pkg:generic/edited"]
    edited.metadata.title = "by hand"
    context.add_record(edited)
    records = (
        db.artifacts["pkg:generic/made"],
        db.services["stub:asked"],
        edited,
        db.services["https://added.example.com"],
    )
    for record in records:
        assert _sources(record) == ["stub:one"], record

    _StubURLAnalyzer.emits["stub:one"] = [still]
    cm.analyze_url("stub:one", "yes")

    assert _sources(db.artifacts["pkg:generic/still"]) == ["stub:one"]
    for record in records:
        assert _sources(record) == [], record
    assert db.artifacts["pkg:generic/made"] is records[0]
    assert db.artifacts["pkg:generic/edited"] is edited


def _dependent(record):
    discovery = record.metadata.discovery
    return bool(discovery and discovery.dependent)


def test_dependent_is_the_context_s(tmp_path: Path) -> None:
    """``dependent`` is the context's, whatever an analyzer writes there: every
    record an analysis creates is marked, except the record of the url asked
    for and a record a person added, and an analysis of a record's own url
    clears it."""

    def forged(url: str, dependent: bool) -> Artifact:
        return Artifact(
            url=url, metadata=ArtifactMetadata(discovery=Discovery(dependent=dependent))
        )

    def emits() -> Dict[str, list]:
        return {
            "stub:outer": [
                forged("pkg:generic/main", True),
                forged("pkg:generic/outer", False),
                forged("pkg:generic/person", True),
            ],
            "stub:inner": [
                forged("pkg:generic/inner-main", False),
                forged("pkg:generic/inner", False),
            ],
        }

    cm = _stub_cloudmap(tmp_path, emits(), recurses={"stub:outer": ["stub:inner"]})
    db = cm.directory.store
    context = cm.directory.context
    context.add_record(Artifact(url="pkg:generic/person"))
    for _ in range(2):
        # every record rebuilt from scratch, with its forgery, the second time
        _StubURLAnalyzer.emits = emits()
        cm.analyze_url("stub:outer")
        assert {key: _dependent(record) for key, record in db.artifacts.items()} == {
            "pkg:generic/main": False,  # what stub:outer's analysis returns
            "pkg:generic/outer": True,
            "pkg:generic/person": False,
            "pkg:generic/inner-main": True,  # what a nested analysis returns
            "pkg:generic/inner": True,
        }

    # updated in place by an analysis of its own url, so nothing rebuilds it
    with context._tracking_provenance("pkg:generic/outer"):
        outer = context.get_artifact("pkg:generic/outer")
        assert outer
        outer.metadata.title = "asked for"
        context.add_record(outer)
    assert not _dependent(db.artifacts["pkg:generic/outer"])


def test_comparing_forks_keeps_dependent(tmp_path: Path) -> None:
    """Setting a fork's ``upstream_refs`` is bookkeeping; a host's write isn't."""
    upstream = "git://example.com/upstream.git"
    fork = "git://example.com/fork.git"
    cm = _stub_cloudmap(
        tmp_path,
        {
            "stub:forks": [
                Repository(url=upstream, path="upstream", branches={"main": "a" * 40}),
                Repository(url=fork, path="fork", fork_of=upstream, branches={"main": "b" * 40}),
            ]
        },
    )
    cm.analyze_url("stub:forks")
    db = cm.directory.store
    cm.directory.compare_upstreams(db.repositories[fork])
    assert db.repositories[fork].upstream_refs
    assert _dependent(db.repositories[fork])
    cm.directory.context.add_record(db.repositories[fork])
    assert not _dependent(db.repositories[fork])


def test_dependent_marks_what_analysis_creates(tmp_path: Path) -> None:
    """Kept by the writes of any analysis and by bookkeeping, cleared by every
    other write."""

    def emits() -> Dict[str, list]:
        return {
            "stub:outer": [
                Artifact(url="pkg:generic/outer"),
                Artifact(url="pkg:generic/sibling"),
            ],
            "stub:inner": [
                Artifact(url="pkg:generic/inner"),
                Artifact(url="pkg:generic/edited"),
                Artifact(url="pkg:generic/person"),
            ],
        }

    cm = _stub_cloudmap(tmp_path, emits(), recurses={"stub:outer": ["stub:inner"]})
    db = cm.directory.store
    context = cm.directory.context
    context.add_record(Artifact(url="pkg:generic/person"))
    for _ in range(2):
        # every record rebuilt from scratch the second time
        _StubURLAnalyzer.emits = emits()
        cm.analyze_url("stub:outer")
        assert _dependent(db.artifacts["pkg:generic/inner"])
        assert _dependent(db.artifacts["pkg:generic/sibling"]), "created by the analysis asked for"
        assert not _dependent(db.artifacts["pkg:generic/outer"]), "what was asked for"
        assert not _dependent(db.artifacts["pkg:generic/person"]), "it existed already"

    inner = db.artifacts["pkg:generic/inner"]
    with context._bookkeeping():
        context.add_record(inner)
    assert _dependent(inner)
    # a person's or the host's write
    edited = db.artifacts["pkg:generic/edited"]
    edited.metadata.title = "by hand"
    context.add_record(edited)
    assert not _dependent(edited)
    # an analysis asked for in its own right, updating the stored record in place
    with context._tracking_provenance("stub:other", new_analysis=True):
        stored = context.get_artifact("pkg:generic/inner")
        assert stored
        stored.metadata.title = "touched"
        context.add_record(stored)
    assert _dependent(db.artifacts["pkg:generic/inner"])
    # an analysis that says the record exists on its own
    with context._tracking_provenance("stub:other", new_analysis=True):
        context.add_record(Artifact(url="pkg:generic/inner"), dependent=False)
    assert not _dependent(db.artifacts["pkg:generic/inner"])
    # but can't mark one a person added
    with context._tracking_provenance("stub:other", new_analysis=True):
        context.add_record(Artifact(url="pkg:generic/person"))
    assert not _dependent(db.artifacts["pkg:generic/person"])
    # nor can bookkeeping keep a mark it's told to remove
    sibling = db.artifacts["pkg:generic/sibling"]
    with context._bookkeeping():
        context.add_record(sibling, dependent=False)
    assert not _dependent(sibling)


def test_gc_keeps_what_an_analysis_produced_while_its_record_exists(
    tmp_path: Path,
) -> None:
    """A record the analysis of a url created, though nothing refers to it,
    stays while the url's record exists, and goes once that's deleted."""
    from unfurl.cloudmap.gc import find_garbage

    cm = _stub_cloudmap(tmp_path, {"stub:x": [CloudType(name="x.Type", kind="component")]})
    cm.analyze_url("stub:x")
    db = cm.directory.store
    assert not _dependent(db.services["stub:x"])
    assert _dependent(db.types["x.Type"])
    assert find_garbage(db) == []
    db.delete_record(db.services["stub:x"])
    assert [record.key for record in find_garbage(db)] == ["x.Type"]


@pytest.mark.parametrize("refers", [False, True], ids=["no reference", "a reference"])
def test_a_record_keyed_unlike_its_url_keeps_what_it_references(
    tmp_path: Path, refers: bool
) -> None:
    """A URL analyzer's record keyed unlike the URL stays unmarked, but keeps
    the records the analysis created only if it references them, as the
    analyzer contract says."""
    from unfurl.cloudmap.gc import find_garbage

    root = Artifact(url="pkg:generic/root")
    if refers:
        root.references = {("", "pkg:generic/product"): None}
    cm = _stub_cloudmap(tmp_path, {"stub:one": [root, Artifact(url="pkg:generic/product")]})
    cm.analyze_url("stub:one")
    db = cm.directory.store
    assert not _dependent(db.artifacts["pkg:generic/root"])
    assert _dependent(db.artifacts["pkg:generic/product"])
    if not refers:
        assert [record.key for record in find_garbage(db)] == ["pkg:generic/product"]
        return
    assert find_garbage(db) == []
    db.delete_record(db.artifacts["pkg:generic/root"])
    assert [record.key for record in find_garbage(db)] == ["pkg:generic/product"]


def _analyze_an_image(
    tmp_path: Path, build_type: str = EntitySchema.InTotoAttestation
) -> Tuple[CloudMap, Artifact, Instantiation]:
    """Analyze stub:outer, whose nested analysis of stub:inner produces
    inner.Type, and adds an image artifact and its build instantiation, typed
    as ``create_oci_artifact`` types them, and returns the image, as
    ``OCIArtifactAnalyzer`` does."""
    image = Artifact(
        url="pkg:oci/x?repository_url=docker.io/library/x",
        type=TypeRefs({EntitySchema.OCIImage: None}),
    )
    build = Instantiation(
        url="https://registry.example.com/v2/x/blobs/sha256:00",
        type=TypeRefs({build_type: None}),
    )

    class _Imaging(_StubURLAnalyzer):
        url_schemes = ("stub:",)

        def analyze_url(self, directory):
            if self.url == "stub:inner":
                super().analyze_url(directory)
                return directory.add_image_artifact("docker.io/library/x")
            return super().analyze_url(directory)

    cm = _stub_cloudmap(
        tmp_path,
        {
            "stub:outer": [Artifact(url="pkg:generic/outer")],
            "stub:inner": [CloudType(name="inner.Type", kind="component")],
        },
        recurses={"stub:outer": ["stub:inner"]},
    )
    cm.register_url_analyzer(_Imaging)
    with patch("unfurl.cloudmap.oci.create_oci_artifact", return_value=(image, build, None)):
        cm.analyze_url("stub:outer")
    return cm, image, build


def test_an_image_an_analysis_adds_is_not_dependent(tmp_path: Path) -> None:
    """An image artifact and its build instantiation, added during a nested
    analysis, are attributed to it but exist on their own, though the analysis
    returns the image and so writes it again."""
    cm, image, build = _analyze_an_image(tmp_path)
    db = cm.directory.store
    for record in (db.artifacts[image.url], db.instantiations[build.url]):
        assert not _dependent(record), record.key
        assert _sources(record) == ["stub:inner"], record.key
        assert record.metadata.discovery.applied["stub:inner"], record.key
    assert _dependent(db.types["inner.Type"])


@pytest.mark.parametrize(
    "build_type",
    [EntitySchema.InTotoAttestation, EntitySchema.SlsaProvenance1],
    ids=["in-toto", "provenance only"],
)
def test_the_backfill_leaves_an_analyzed_image_unmarked(
    tmp_path: Path, build_type: str
) -> None:
    """An image and its build instantiation keep no mark through the backfill,
    though an analysis other than their own url wrote fields into them; what
    else that analysis wrote, it marks."""
    from unfurl.cloudmap.provenance import backfill_dependent

    cm, image, build = _analyze_an_image(tmp_path, build_type)
    db = cm.directory.store
    produced = db.types["inner.Type"]
    produced.metadata.discovery.dependent = False
    backfill_dependent(db)
    assert _dependent(produced)
    for record in (db.artifacts[image.url], db.instantiations[build.url]):
        assert not _dependent(record), record.key


def test_gc_removes_what_a_nested_analysis_created_once_nothing_refers_to_it(
    tmp_path: Path,
) -> None:
    def emits(refers: bool) -> Dict[str, list]:
        outer = Artifact(url="pkg:generic/outer")
        if refers:
            outer.references = {("", "stub:inner"): None}
        return {
            "stub:outer": [outer],
            # keyed unlike the URL analyzed
            "stub:inner": [
                Service(url="https://inner.example.com"),
                CloudType(name="inner.Type", kind="component"),
            ],
        }

    from unfurl.cloudmap.gc import find_garbage

    cm = _stub_cloudmap(tmp_path, emits(True), recurses={"stub:outer": ["stub:inner"]})
    db = cm.directory.store
    cm.analyze_url("stub:outer")
    # through the reference to the URL whose analysis produced them
    assert find_garbage(db) == []

    _StubURLAnalyzer.emits = emits(False)
    _StubURLAnalyzer.recurses = {}
    cm.analyze_url("stub:outer")
    assert {record.key for record in find_garbage(db)} == {
        "stub:inner",
        "https://inner.example.com",
        "inner.Type",
    }


def test_analyze_url_replace_does_not_oscillate(tmp_path):
    """Re-analyzing an unchanged source must not delete anything.

    Analyzers skip re-adding records that already exist, so a record can be
    still-in-use yet never passed to ``add_record``. If that isn't marked, the
    sweep deletes it and the next run recreates it -- alternating forever, so
    this runs three times rather than two.
    """
    from unfurl.cloudmap.analyzers import create_cloud_type_from_type_info

    class _GuardedAnalyzer(_StubURLAnalyzer):
        """Adds a CloudType through the same guard the real analyzers use.

        `create_cloud_type_from_type_info` returns None when the type is
        already in the cloudmap, so the second run never calls `add_record`
        for it -- which is exactly the case the sweep must not misread.
        """

        url_schemes = ("stub:",)

        def analyze_url(self, directory):
            cloud_type = create_cloud_type_from_type_info(
                {"name": "dep.Type", "title": "Dep"}, directory
            )
            if cloud_type:
                directory.add_record(cloud_type)
            return Artifact(url="pkg:generic/a")

    cm = _stub_cloudmap(tmp_path, {"stub:one": []})
    cm.register_url_analyzer(_GuardedAnalyzer)
    db = cm.directory.store
    for run in range(3):
        cm.analyze_url("stub:one", "yes")
        assert _sources(db.types["dep.Type"]) == ["stub:one"], f"retracted on run {run + 1}"
        assert _sources(db.artifacts["pkg:generic/a"]) == ["stub:one"], f"retracted on run {run + 1}"


def test_a_source_that_writes_nothing_gets_no_applied_entry(tmp_path):
    """A second source producing the record exactly as it is adds itself to
    the record's sources but has no fields to claim in ``applied``."""

    def produced():
        return Artifact(url="pkg:generic/a", metadata=ArtifactMetadata(title="T"))

    cm = _stub_cloudmap(tmp_path, {"stub:one": [produced()]})
    cm.analyze_url("stub:one")
    _StubURLAnalyzer.emits["stub:two"] = [produced()]
    cm.analyze_url("stub:two")

    record = cm.directory.store.artifacts["pkg:generic/a"]
    assert _sources(record) == ["stub:one", "stub:two"]
    assert record.metadata.discovery.applied == {"stub:one": ["metadata/title"]}


def _emits(**titles: str) -> Dict[str, List[Artifact]]:
    """What each of stub:one, stub:two and stub:three produces: an artifact of
    its own, and pkg:generic/x with the title given for it, if any."""
    return {
        f"stub:{name}": [
            Artifact(url=f"pkg:generic/{name}"),
            *(
                [Artifact(url="pkg:generic/x", metadata=ArtifactMetadata(title=titles[name]))]
                if name in titles
                else []
            ),
        ]
        for name in ("one", "two", "three")
    }


def _restart(
    cm: CloudMap, tmp_path: Path, emits: Mapping[str, Sequence[CloudMapRecord]]
) -> CloudMap:
    """Save ``cm`` and load it again, as a new process does."""
    cm.save("restart")
    return _stub_cloudmap(tmp_path, emits)


def _retract_one(tmp_path: Path, shared: bool = True) -> CloudMap:
    """stub:one creates pkg:generic/x, titled "old"; stub:two produces it
    unchanged if ``shared``, so only stub:one has an ``applied`` entry; then
    stub:one stops producing it, and a sweep retracts it."""
    two = {"two": "old"} if shared else {}
    cm = _stub_cloudmap(tmp_path, _emits(one="old", **two))
    cm.analyze_url("stub:one")
    cm.analyze_url("stub:two")
    _StubURLAnalyzer.emits = _emits(**two)
    cm.analyze_url("stub:one", "yes")
    x = cm.directory.store.artifacts["pkg:generic/x"]
    assert _sources(x) == (["stub:two"] if shared else [])
    assert x.metadata.discovery.applied == {"stub:one": ["metadata/title"]}
    return cm


@pytest.mark.parametrize("shared", [True, False], ids=["shared", "alone"])
def test_a_retracted_source_updates_its_fields_when_it_produces_the_record_again(
    tmp_path: Path, shared: bool
) -> None:
    """A sweep keeps the retracted source's ``applied`` entry, dormant, whether
    or not another source still produces the record, so the source updates its
    fields when it produces the record again."""
    cm = _restart(_retract_one(tmp_path, shared), tmp_path, _emits(one="new"))
    cm.analyze_url("stub:one", "yes")
    x = cm.directory.store.artifacts["pkg:generic/x"]
    assert x.metadata.title == "new"
    assert _sources(x) == [*(["stub:two"] if shared else []), "stub:one"]


@pytest.mark.parametrize("restart", [True, False], ids=["restarted", "same process"])
def test_a_dormant_entry_counts_only_for_its_own_source(
    tmp_path: Path, restart: bool
) -> None:
    """A source still producing the record writes the fields only a retracted
    source's dormant entry holds, and whichever source writes a field last
    wins."""
    cm = _retract_one(tmp_path)
    emits = _emits(one="new", two="by two")
    if restart:
        cm = _restart(cm, tmp_path, emits)
    else:
        _StubURLAnalyzer.emits = emits

    def title() -> str:
        return cm.directory.store.artifacts["pkg:generic/x"].metadata.title

    cm.analyze_url("stub:two", "yes")
    assert title() == "by two"
    cm.analyze_url("stub:one", "yes")
    assert title() == "new"
    _StubURLAnalyzer.emits = _emits(one="new", two="by two again")
    cm.analyze_url("stub:two", "yes")
    assert title() == "by two again"


def _retract_one_of_two_writers(tmp_path: Path, edited: bool) -> CloudMap:
    """stub:one writes pkg:generic/x's title and stub:two its description,
    each with an entry of its own; a person edits the title if ``edited``;
    then a sweep retracts stub:one, and the cloud map is reloaded, with stub:two
    producing the title "t2"."""

    def x(**metadata: str) -> Artifact:
        return Artifact(url="pkg:generic/x", metadata=ArtifactMetadata(**metadata))

    cm = _stub_cloudmap(
        tmp_path,
        {
            "stub:one": [Artifact(url="pkg:generic/one"), x(title="t1")],
            "stub:two": [Artifact(url="pkg:generic/two"), x(title="t1", description="d2")],
        },
    )
    cm.analyze_url("stub:one")
    cm.analyze_url("stub:two")
    if edited:
        record = cm.directory.store.artifacts["pkg:generic/x"]
        record.metadata.title = "by hand"
        cm.directory.context.add_record(record)
    _StubURLAnalyzer.emits["stub:one"] = [Artifact(url="pkg:generic/one")]
    cm.analyze_url("stub:one", "yes")
    assert cm.directory.store.artifacts["pkg:generic/x"].metadata.discovery.applied == {
        "stub:one": [] if edited else ["metadata/title"],
        "stub:two": ["metadata/description"],
    }
    _StubURLAnalyzer.emits["stub:two"] = [
        Artifact(url="pkg:generic/two"),
        x(title="t2", description="d2"),
    ]
    return _restart(cm, tmp_path, _StubURLAnalyzer.emits)


def test_a_producer_with_an_entry_takes_over_a_dormant_entry_s_fields(
    tmp_path: Path,
) -> None:
    """A source still producing the record overwrites a field only a dormant
    entry holds, though it has an entry of its own; a source that didn't
    produce the record doesn't."""
    cm = _retract_one_of_two_writers(tmp_path, edited=False)
    _StubURLAnalyzer.emits["stub:three"] = [
        Artifact(url="pkg:generic/three"),
        Artifact(url="pkg:generic/x", metadata=ArtifactMetadata(title="t3")),
    ]
    cm.analyze_url("stub:three", "yes")
    assert cm.directory.store.artifacts["pkg:generic/x"].metadata.title == "t1"
    cm.analyze_url("stub:two", "yes")
    x = cm.directory.store.artifacts["pkg:generic/x"]
    assert x.metadata.title == "t2"
    assert x.metadata.discovery.applied["stub:two"] == [
        "metadata/description",
        "metadata/title",
    ]


def test_a_producer_takes_over_a_dormant_entry_s_field_in_a_new_shape(
    tmp_path: Path,
) -> None:
    """A field only a dormant entry holds takes the value a source still
    producing the record writes, though the value changes shape."""

    def x(description: str = "", **constraint: str) -> Artifact:
        app = TypeRefConstraint(**constraint) if constraint else None
        return Artifact(
            url="pkg:generic/x",
            type=TypeRefs({"unfurl.nodes.App": app}),
            metadata=ArtifactMetadata(description=description),
        )

    cm = _stub_cloudmap(
        tmp_path,
        {
            "stub:one": [Artifact(url="pkg:generic/one"), x()],
            "stub:two": [Artifact(url="pkg:generic/two"), x("d2")],
        },
    )
    cm.analyze_url("stub:one")
    cm.analyze_url("stub:two")
    _StubURLAnalyzer.emits["stub:one"] = [Artifact(url="pkg:generic/one")]
    cm.analyze_url("stub:one", "yes")
    x_record = cm.directory.store.artifacts["pkg:generic/x"]
    assert x_record.metadata.discovery.applied == {
        "stub:one": ["type/unfurl.nodes.App"],
        "stub:two": ["metadata/description"],
    }
    cm = _restart(cm, tmp_path, _StubURLAnalyzer.emits)
    _StubURLAnalyzer.emits["stub:two"] = [
        Artifact(url="pkg:generic/two"),
        x("d2", version="1.0"),
    ]
    cm.analyze_url("stub:two", "yes")
    x_record = cm.directory.store.artifacts["pkg:generic/x"]
    assert x_record.asdict()["type"] == {"unfurl.nodes.App": {"version": "1.0"}}
    assert x_record.metadata.discovery.applied["stub:two"] == [
        "metadata/description",
        "type/unfurl.nodes.App/version",
    ]


@pytest.mark.parametrize(
    "fields, applied, incoming, merged, written",
    [
        (
            {"a": {"x": 1}, "b": 2},
            {"stub:one": ["a/x"], "stub:two": ["b"]},
            {"a": 5, "b": 2},
            {"a": 5, "b": 2},
            ["a", "b"],
        ),
        (
            {"a": {"x": 1}, "b": 2},
            {"stub:one": ["a/x"], "stub:two": ["b"]},
            {"b": 3},
            {"a": {"x": 1}, "b": 3},
            ["b"],
        ),
        (
            {"a": {"x": 1, "y": 2}, "b": 3},
            {"stub:one": ["a/x"], "stub:two": ["b"]},
            {"a": 5, "b": 3},
            {"a": {"x": 1, "y": 2}, "b": 3},
            ["b"],
        ),
        (
            {"a": 1, "b": 2},
            {"stub:one": ["a"], "stub:three": ["a"], "stub:two": ["b"]},
            {"a": 9, "b": 2},
            {"a": 1, "b": 2},
            ["b"],
        ),
    ],
    ids=["nested to scalar", "unwritten", "blocked", "held by a live entry"],
)
def test_a_producer_overwrites_but_never_deletes_a_dormant_only_field(
    fields: Dict[str, Any],
    applied: Dict[str, List[str]],
    incoming: Dict[str, Any],
    merged: Dict[str, Any],
    written: List[str],
) -> None:
    """stub:two, which produces the record and has an entry of its own,
    overwrites a field only stub:one's dormant entry holds, in any shape;
    a field it doesn't write, or can't, stays; and so does one a live entry
    also holds."""
    from unfurl.cloudmap.provenance import _default_leaves, _merge_owned

    sources = {"stub:two": None, "stub:three": None}
    previous = {
        **fields,
        "metadata": {"discovery": {"sources": sources, "applied": applied}},
    }
    found = _merge_owned(
        previous, incoming, "stub:two", _default_leaves(Artifact), True, "pkg:generic/x"
    )
    assert found == (merged, written)


_RESTORED_ORDER = """
import json
from unfurl.cloudmap.provenance import _default_leaves, _merge_owned
from unfurl.tosca_plugins.cloudmap_defs import Artifact

discovery = {
    "sources": {"stub:two": None},
    "applied": {"stub:one": ["m/p", "m/r", "m/s"], "stub:two": ["b"]},
}
previous = {"m": {"p": 1, "q": 2, "r": 3, "s": 4}, "b": 2, "metadata": {"discovery": discovery}}
merged, _ = _merge_owned(
    previous, {"b": 3}, "stub:two", _default_leaves(Artifact), True, "pkg:generic/x"
)
print(json.dumps(list(merged["m"])))
"""


def test_restored_fields_keep_one_order() -> None:
    """The dormant-only fields a producer doesn't write come back in the same
    order in every process, whatever the hash seed."""
    import subprocess
    import sys

    orders = set()
    for seed in range(4):
        run = subprocess.run(
            [sys.executable, "-c", _RESTORED_ORDER],
            env={**os.environ, "PYTHONHASHSEED": str(seed)},
            capture_output=True,
            text=True,
        )
        assert run.returncode == 0, run.stderr
        orders.add(run.stdout)
    assert len(orders) == 1, orders


def test_a_field_no_entry_holds_stays_after_a_retraction(tmp_path: Path) -> None:
    """A field a person edited, which no ``applied`` entry holds, keeps its
    value when the source that wrote it before is retracted."""
    cm = _retract_one_of_two_writers(tmp_path, edited=True)
    cm.analyze_url("stub:two", "yes")
    assert cm.directory.store.artifacts["pkg:generic/x"].metadata.title == "by hand"


class _Other(_StubURLAnalyzer):
    """Another analyzer, for the urls stub:two starts."""

    url_schemes = ("stub:two",)


def _claim(record: CloudMapRecord, url: str) -> Any:
    """The ``CloudMapAnalyzer`` claim under ``record``'s source ``url``."""
    return record.metadata.discovery.sources[("", url)].types.get(
        EntitySchema.CloudMapAnalyzer
    )


def test_a_source_names_the_analyzers_that_produced_the_record_from_it(
    tmp_path: Path,
) -> None:
    """Each url's claim names its analyzer, though it produced the record
    unchanged; the context sets them, whatever the record carries; and an
    analyzer that rebuilds the record, or a sweep, keeps the other claims."""
    claim = {
        EntitySchema.CloudMapAnalyzer: {
            "instantiated_by": {"git://forged.example.com/x.git#:a.py#A": None}
        }
    }
    # under the analysis's url, and one neither it nor the stored record has
    forged = {"stub:one": claim, "https://elsewhere.example.com/x": claim}

    def x() -> Artifact:
        # rebuilt from scratch each time, carrying a forged claim
        return Artifact(
            url="pkg:generic/x",
            metadata=ArtifactMetadata(title="T", discovery=Discovery(sources=forged)),
        )

    cm = _stub_cloudmap(
        tmp_path,
        {
            "stub:one": [Artifact(url="pkg:generic/one"), x()],
            "stub:two": [Artifact(url="pkg:generic/two"), x()],
        },
    )
    cm.register_url_analyzer(_Other)
    cm.analyze_url("stub:one")
    cm.analyze_url("stub:two")
    db = cm.directory.store

    def named(cls: type) -> Dict[str, Any]:
        ref = cm.analyzer_ref(cls)
        return {
            "properties": {"unfurl_version": ref.unfurl_version},
            "instantiated_by": {ref.url: None},
        }

    one, two = named(_StubURLAnalyzer), named(_Other)
    assert _claim(db.artifacts["pkg:generic/x"], "stub:one") == one
    # Unfurl owns metadata.discovery, so the url the analyzer named is gone too
    assert ("", "https://elsewhere.example.com/x") not in (
        db.artifacts["pkg:generic/x"].metadata.discovery.sources
    )
    assert _claim(db.artifacts["pkg:generic/x"], "stub:two") == two
    # stub:one no longer produces it
    _StubURLAnalyzer.emits["stub:one"] = [Artifact(url="pkg:generic/one")]
    cm.analyze_url("stub:one", "yes")
    assert _sources(db.artifacts["pkg:generic/x"]) == ["stub:two"]
    assert _claim(db.artifacts["pkg:generic/x"], "stub:two") == two


def test_an_analyzer_s_discovery_is_its_context_s(tmp_path: Path) -> None:
    """Unfurl owns ``metadata.discovery``: the sources and type references an
    analyzer's record carries are dropped, and the analysis's url gets the
    claim the context sets."""
    claimed = {
        EntitySchema.CloudMapAnalyzer: {
            "instantiated_by": {"git://forged.example.com/x.git#:a.py#A": None}
        }
    }

    def x(elsewhere: str) -> Artifact:
        sources = {
            "stub:one": {EntitySchema.PullRequest: None, **claimed},
            "https://elsewhere.example.com/x": {elsewhere: None, **claimed},
        }
        return Artifact(
            url="pkg:generic/x",
            metadata=ArtifactMetadata(discovery=Discovery(sources=sources)),
        )

    cm = _stub_cloudmap(
        tmp_path,
        {"stub:one": [Artifact(url="pkg:generic/one"), x(EntitySchema.PullRequest)]},
    )
    cm.analyze_url("stub:one")
    _StubURLAnalyzer.emits["stub:one"] = [
        Artifact(url="pkg:generic/one"),
        x(EntitySchema.CommitMessage),
    ]
    cm.analyze_url("stub:one", "yes")
    sources = cm.directory.store.artifacts["pkg:generic/x"].metadata.discovery.sources
    ref = cm.analyzer_ref(_StubURLAnalyzer)
    assert sources[("", "stub:one")].types == {
        EntitySchema.CloudMapAnalyzer: {
            "properties": {"unfurl_version": ref.unfurl_version},
            "instantiated_by": {ref.url: None},
        },
    }
    assert ("", "https://elsewhere.example.com/x") not in sources


def test_a_url_an_analyzer_produced_nothing_for_retracts_nothing(tmp_path: Path) -> None:
    """An analyzer that accepts a url and produces nothing may have failed, so
    the service record it falls back to isn't evidence of an analysis."""
    url = "stub:quiet"
    cm = _stub_cloudmap(tmp_path, {url: []})
    db = cm.directory.store
    db.add_record(
        Artifact(
            url="pkg:generic/old",
            metadata=ArtifactMetadata(discovery=Discovery(sources={url: None})),
        )
    )
    cm.analyze_url(url, "yes")
    assert url in db.services
    assert _sources(db.artifacts["pkg:generic/old"]) == [url]


def test_a_service_url_retracts_what_it_no_longer_produces(tmp_path: Path) -> None:
    """A url no analyzer accepts is analyzed as a service, so its sweep runs."""
    url = "https://svc.example.com/x"
    cm = _stub_cloudmap(tmp_path, {})
    db = cm.directory.store
    db.add_record(
        Artifact(
            url="pkg:generic/old",
            metadata=ArtifactMetadata(discovery=Discovery(sources={url: None})),
        )
    )
    cm.analyze_url(url, "yes")
    assert url in db.services
    assert _sources(db.artifacts["pkg:generic/old"]) == []


def test_reanalyzing_an_unchanged_url_changes_nothing(tmp_path: Path) -> None:
    def emits() -> Dict[str, list]:
        # built afresh each time, as analyzers do
        return {
            "stub:one": [
                Artifact(url="pkg:generic/one"),
                Artifact(url="pkg:generic/x", metadata=ArtifactMetadata(title="T")),
            ]
        }

    cm = _stub_cloudmap(tmp_path, emits())
    cm.analyze_url("stub:one", "yes")
    first = {record_identity(r): r.asdict() for r in cm.directory.store.records()}
    _StubURLAnalyzer.emits = emits()
    cm.analyze_url("stub:one", "yes")
    assert {record_identity(r): r.asdict() for r in cm.directory.store.records()} == first


def test_a_claim_under_a_subtype_is_updated_there(tmp_path: Path) -> None:
    """A claim under a type that extends ``CloudMapAnalyzer``, directly or
    not, is read and updated under that type, and one the record carries under
    it is dropped."""
    from unfurl.cloudmap.provenance import AnalyzerRef

    subtype = "example.MyAnalyzer"
    elsewhere = "https://elsewhere.example.com/x"
    cm = _stub_cloudmap(tmp_path, {})
    db = cm.directory.store
    for name, parent in (
        ("example.Analyzer", EntitySchema.CloudMapAnalyzer),
        (subtype, "example.Analyzer"),
    ):
        db.add_record(CloudType(name=name, kind="artifact", extends=[parent]))
    ref = cm.analyzer_ref(_StubURLAnalyzer)
    # the same analyzer at an older revision
    older = ref.url.replace("#:", "#abc1234:")
    assert AnalyzerRef(older).identity == ref.identity
    db.add_record(
        Artifact(
            url="pkg:generic/x",
            metadata=ArtifactMetadata(
                title="old",
                discovery=Discovery(
                    sources={"stub:one": {subtype: {"instantiated_by": {older: None}}}},
                    applied={"stub:one": ["metadata/title"]},
                ),
            ),
        )
    )
    forged = {subtype: {"instantiated_by": {"git://forged.example.com/x.git#:a.py#A": None}}}

    def emits() -> Dict[str, List[Artifact]]:
        x = Artifact(
            url="pkg:generic/x",
            metadata=ArtifactMetadata(
                title="new", discovery=Discovery(sources={elsewhere: forged})
            ),
        )
        return {"stub:one": [Artifact(url="pkg:generic/one"), x]}

    claimed = {
        subtype: {
            "properties": {"unfurl_version": ref.unfurl_version},
            "instantiated_by": {ref.url: None},
        }
    }
    _StubURLAnalyzer.emits = emits()
    cm.analyze_url("stub:one", "yes")
    sources = db.artifacts["pkg:generic/x"].metadata.discovery.sources
    assert sources[("", "stub:one")].types == claimed
    assert ("", elsewhere) not in sources
    # an unchanged write leaves it as it is
    _StubURLAnalyzer.emits = emits()
    cm.analyze_url("stub:one", "yes")
    sources = db.artifacts["pkg:generic/x"].metadata.discovery.sources
    assert sources[("", "stub:one")].types == claimed


def test_a_source_keeps_its_claims_under_each_claim_type(tmp_path: Path) -> None:
    """The context updates the claim that names the analyzer and keeps the
    claims under the source's other claim types."""
    subtype = "example.MyAnalyzer"
    other = "git://example.com/b.git#:b.py#B"
    cm = _stub_cloudmap(tmp_path, {})
    db = cm.directory.store
    db.add_record(
        CloudType(name=subtype, kind="artifact", extends=[EntitySchema.CloudMapAnalyzer])
    )
    ref = cm.analyzer_ref(_StubURLAnalyzer)
    older = ref.url.replace("#:", "#abc1234:")
    db.add_record(
        Artifact(
            url="pkg:generic/x",
            metadata=ArtifactMetadata(
                title="old",
                discovery=Discovery(
                    sources={
                        "stub:one": {
                            EntitySchema.CloudMapAnalyzer: {"instantiated_by": {other: None}},
                            subtype: {"instantiated_by": {older: None}},
                        }
                    },
                    applied={"stub:one": ["metadata/title"]},
                ),
            ),
        )
    )
    _StubURLAnalyzer.emits = {
        "stub:one": [
            Artifact(url="pkg:generic/one"),
            Artifact(url="pkg:generic/x", metadata=ArtifactMetadata(title="new")),
        ]
    }
    cm.analyze_url("stub:one", "yes")
    sources = db.artifacts["pkg:generic/x"].metadata.discovery.sources
    assert sources[("", "stub:one")].types == {
        EntitySchema.CloudMapAnalyzer: {"instantiated_by": {other: None}},
        subtype: {
            "properties": {"unfurl_version": ref.unfurl_version},
            "instantiated_by": {ref.url: None},
        },
    }


def test_claims_under_the_base_type_need_no_type_lookup(tmp_path: Path) -> None:
    """Only a type other than ``CloudMapAnalyzer`` makes the context look the
    cloud map's types up, which through the proxy pages them all in."""
    from unfurl.cloudmap import provenance

    cm = _stub_cloudmap(
        tmp_path,
        {"stub:one": [Artifact(url="pkg:generic/one"), Artifact(url="pkg:generic/x")]},
    )
    db = cm.directory.store
    with patch.object(provenance, "extends_children", side_effect=AssertionError("looked up")):
        cm.analyze_url("stub:one", "yes")
        _StubURLAnalyzer.emits = {
            "stub:one": [Artifact(url="pkg:generic/one"), Artifact(url="pkg:generic/x")]
        }
        cm.analyze_url("stub:one", "yes")
    assert _claim(db.artifacts["pkg:generic/x"], "stub:one")


def test_claim_types_follow_the_cloud_map_s_types(tmp_path: Path) -> None:
    """A subtype of ``CloudMapAnalyzer`` added during an analysis is a claim
    type for the records written after it, and one added between analyses is
    for the next. Unfurl writes these, as a host's import does: an analyzer
    can't define a claim type."""
    subtype, late = "example.MyAnalyzer", "example.Late"
    forged = {"instantiated_by": {"git://forged.example.com/x.git#:a.py#A": None}}
    elsewhere = "https://elsewhere.example.com/x"
    cm = _stub_cloudmap(tmp_path, {})
    db = cm.directory.store
    context = cm.directory.context
    db.add_record(CloudType(name="example.Other", kind="artifact"))

    def carrying(url: str, type_name: str, claim: Optional[TypeRefConstraint]) -> Artifact:
        return Artifact(
            url=url,
            metadata=ArtifactMetadata(
                discovery=Discovery(sources={elsewhere: {type_name: claim}})
            ),
        )

    with context._tracking_provenance("stub:one", new_analysis=True):
        # looked up, without the subtype, before it's added
        context.add_record(carrying("pkg:generic/before", "example.Other", None))
        context.add_record(
            CloudType(name=subtype, kind="artifact", extends=[EntitySchema.CloudMapAnalyzer])
        )
        context.add_record(carrying("pkg:generic/x", subtype, forged))
    assert not db.artifacts["pkg:generic/x"].metadata.discovery.sources[("", elsewhere)].types

    db.add_record(CloudType(name=late, kind="artifact", extends=[EntitySchema.CloudMapAnalyzer]))
    with context._tracking_provenance("stub:one", new_analysis=True):
        context.add_record(carrying("pkg:generic/y", late, forged))
    assert not db.artifacts["pkg:generic/y"].metadata.discovery.sources[("", elsewhere)].types


def test_recording_a_source_keeps_the_claims_it_merges() -> None:
    """``record_discovery_source`` carries over the claims under the sources it
    merges from the record being replaced; a new source has none."""
    claim = {
        EntitySchema.CloudMapAnalyzer: {
            "instantiated_by": {"git://example.com/a.git#:a.py#A": None}
        }
    }
    previous = Artifact(
        url="pkg:generic/x",
        metadata=ArtifactMetadata(discovery=Discovery(sources={"stub:one": claim})),
    )
    record = Artifact(url="pkg:generic/x")
    record_discovery_source(record, "stub:two", previous=previous)
    sources = record.metadata.discovery.sources
    assert sources[("", "stub:one")].types == claim
    assert not sources[("", "stub:two")]


def test_a_claim_changes_only_when_its_analyzer_changes_the_record(
    tmp_path: Path,
) -> None:
    """Its ``version`` and ``unfurl_version`` are written when the record is
    created or changed, and left alone by an analysis that writes nothing
    new, though they've changed."""
    from unfurl.cloudmap import provenance

    class _Versioned(_StubURLAnalyzer):
        url_schemes = ("stub:",)
        version = "1.0"

    def emits(title: str) -> Dict[str, list]:
        return {
            "stub:one": [
                Artifact(url="pkg:generic/one"),
                Artifact(url="pkg:generic/x", metadata=ArtifactMetadata(title=title)),
            ]
        }

    cm = _stub_cloudmap(tmp_path, emits("old"))
    cm.register_url_analyzer(_Versioned)
    url = cm.analyzer_ref(_Versioned).url

    def claim() -> Any:
        return _claim(cm.directory.store.artifacts["pkg:generic/x"], "stub:one")

    with patch.object(provenance, "__version__", return_value="1.4.0"):
        cm.analyze_url("stub:one")
    created = {
        "version": "1.0",
        "properties": {"unfurl_version": "1.4.0"},
        "instantiated_by": {url: None},
    }
    assert claim() == created
    _Versioned.version = "2.0"
    with patch.object(provenance, "__version__", return_value="1.5.0"):
        cm.analyze_url("stub:one", "yes")
        assert claim() == created, "nothing new written"
        _StubURLAnalyzer.emits = emits("new")
        cm.analyze_url("stub:one", "yes")
    assert claim() == {
        "version": "2.0",
        "properties": {"unfurl_version": "1.5.0"},
        "instantiated_by": {url: None},
    }


def test_writes_outside_any_analyzer_are_unfurl_s(tmp_path: Path) -> None:
    """An outer analyzer doesn't claim what a nested analysis writes outside
    an analyzer of its own: Unfurl does, and a change under a new revision
    replaces Unfurl's entry under the old one, which an unchanged write
    leaves."""
    from unfurl.cloudmap import provenance

    cm = _stub_cloudmap(tmp_path, {})
    context = cm.directory.context
    outer = provenance.AnalyzerRef("git://example.com/outer.git#:a.py#Outer")

    def write(title: str) -> Any:
        with context._tracking_analyzer(outer):
            with context._tracking_provenance("stub:nested", new_analysis=True):
                context.add_record(
                    Artifact(url="pkg:generic/x", metadata=ArtifactMetadata(title=title))
                )
        return _claim(cm.directory.store.artifacts["pkg:generic/x"], "stub:nested")

    unfurl = "git://github.com/onecommons/unfurl.git"
    assert write("old") == {"instantiated_by": {f"{unfurl}#v0.0.0-test": None}}
    with patch.object(provenance, "unfurl_revision", return_value="v0.0.1-test"):
        assert write("old") == {"instantiated_by": {f"{unfurl}#v0.0.0-test": None}}
        assert write("new") == {"instantiated_by": {f"{unfurl}#v0.0.1-test": None}}


def test_a_file_s_repository_has_the_file_s_claim(tmp_path: Path) -> None:
    """A record a repository's file produced names the file's analyzer under
    the file's url and under the repository's."""
    cm = _stub_cloudmap(tmp_path, {})
    repo_url = "git://example.com/org/repo.git"
    _FileAnalyzer.emits = {"f.yaml": [Artifact(url="pkg:generic/from-f")]}
    _analyze_repo(cm, repo_url, ["f.yaml"])
    record = cm.directory.store.artifacts["pkg:generic/from-f"]
    analyzer = cm.analyzer_ref(_FileAnalyzer).url
    for url in (repo_url, f"{repo_url}#:f.yaml"):
        assert _claim(record, url)["instantiated_by"] == {analyzer: None}, url


def test_a_live_source_s_write_in_place_leaves_a_dormant_entry_whole(
    tmp_path: Path,
) -> None:
    """A live source that updates the stored record takes the fields it changes
    from the other live sources, not from a dormant entry."""
    cm = _restart(_retract_one(tmp_path), tmp_path, _emits(one="new", two="old"))
    context = cm.directory.context
    with context._tracking_provenance("stub:two", new_analysis=True):
        x = context.get_artifact("pkg:generic/x")
        assert x
        x.metadata.title = "by two"
        context.add_record(x)
    assert x.metadata.discovery.applied["stub:one"] == ["metadata/title"]
    cm.analyze_url("stub:one", "yes")
    assert cm.directory.store.artifacts["pkg:generic/x"].metadata.title == "new"


def test_a_dormant_source_s_write_in_place_keeps_its_fields(tmp_path: Path) -> None:
    """A retracted source that updates the stored record in place keeps the
    fields its dormant entry holds, along with the ones it changes."""

    def x() -> Artifact:
        return Artifact(
            url="pkg:generic/x", metadata=ArtifactMetadata(title="old", description="D")
        )

    cm = _stub_cloudmap(
        tmp_path,
        {
            "stub:one": [Artifact(url="pkg:generic/one"), x()],
            "stub:two": [Artifact(url="pkg:generic/two"), x()],
        },
    )
    cm.analyze_url("stub:one")
    cm.analyze_url("stub:two")
    _StubURLAnalyzer.emits["stub:one"] = [Artifact(url="pkg:generic/one")]
    cm.analyze_url("stub:one", "yes")
    cm = _restart(cm, tmp_path, _StubURLAnalyzer.emits)
    context = cm.directory.context
    with context._tracking_provenance("stub:one", new_analysis=True):
        stored = context.get_artifact("pkg:generic/x")
        assert stored
        stored.metadata.title = "new"
        context.add_record(stored)
    assert stored.metadata.discovery.applied["stub:one"] == [
        "metadata/description",
        "metadata/title",
    ]


def test_a_record_with_only_dormant_entries_reads_as_never_tracked(
    tmp_path: Path,
) -> None:
    """A source that produces it unchanged gets an empty ``applied`` entry, as
    for a record no source tracks."""
    cm = _restart(_retract_one(tmp_path), tmp_path, _emits(three="old"))
    cm.analyze_url("stub:three", "yes")
    assert cm.directory.store.artifacts["pkg:generic/x"].metadata.discovery.applied == {
        "stub:one": ["metadata/title"],
        "stub:three": [],
    }


def test_the_backfill_ignores_a_dormant_entry(tmp_path: Path) -> None:
    """The backfill doesn't mark a record a person added for an analysis that
    wrote to it and was retracted since."""
    from unfurl.cloudmap.provenance import backfill_dependent

    cm = _stub_cloudmap(tmp_path, _emits(one="by one"))
    db = cm.directory.store
    cm.directory.context.add_record(Artifact(url="pkg:generic/x"))
    cm.analyze_url("stub:one")
    _StubURLAnalyzer.emits = _emits()
    cm.analyze_url("stub:one", "yes")
    x = db.artifacts["pkg:generic/x"]
    assert _sources(x) == []
    assert x.metadata.discovery.applied == {"stub:one": ["metadata/title"]}
    backfill_dependent(db)
    assert not _dependent(x)


def test_analyze_url_replace_skips_sweep_when_analysis_fails(tmp_path):
    """A failed analysis mustn't be read as 'the source produces nothing'."""

    class _Boom(_StubURLAnalyzer):
        url_schemes = ("stub:",)

        def analyze_url(self, directory):
            raise RuntimeError("boom")

    cm = _stub_cloudmap(tmp_path, {"stub:one": [Artifact(url="pkg:generic/a")]})
    cm.analyze_url("stub:one")
    db = cm.directory.store
    assert "pkg:generic/a" in db.artifacts

    cm.register_url_analyzer(_Boom)
    assert cm.analyze_url("stub:one", "yes") is None
    assert "stub:one" not in db.services
    assert _sources(db.artifacts["pkg:generic/a"]) == ["stub:one"], (
        "must not sweep after a failed run"
    )


class _Raises(_StubURLAnalyzer):
    """Accepts every url it's registered for, then raises, unless ``fixed``,
    when it produces a service for the url."""

    fixed = False

    @classmethod
    def init_from_url(cls, url, parsed):
        return cls(url)

    def analyze_url(self, directory):
        if not self.fixed:
            raise RuntimeError("boom")
        return Service(url=self.url, metadata=ServiceMetadata(title="real"))


def test_a_failed_url_analyzer_leaves_the_url_to_the_next(tmp_path: Path) -> None:
    """The next analyzer that matches the url produces its record."""

    class _First(_Raises):
        url_schemes = ("stub:on",)

    cm = _stub_cloudmap(tmp_path, {"stub:one": [Artifact(url="pkg:generic/a")]})
    cm.register_url_analyzer(_First)
    record = cm.analyze_url("stub:one")
    assert record is not None and record.key == "pkg:generic/a"
    assert cm.analyzer_ref(_First).identity in cm.directory.context.provenance.failed


def test_an_analyzer_that_fails_to_start_leaves_the_url_to_the_next(tmp_path: Path) -> None:
    class _BadStart(_StubURLAnalyzer):
        url_schemes = ("stub:on",)

        @classmethod
        def init_from_url(cls, url, parsed):
            raise RuntimeError("can't start")

    cm = _stub_cloudmap(tmp_path, {"stub:one": [Artifact(url="pkg:generic/a")]})
    cm.register_url_analyzer(_BadStart)
    record = cm.analyze_url("stub:one")
    assert record is not None and record.key == "pkg:generic/a"
    assert cm.analyzer_ref(_BadStart).identity in cm.directory.context.provenance.failed


def test_a_failed_url_analyzer_alone_retracts_nothing(tmp_path: Path) -> None:
    """With no other analyzer, nothing is stored for the url, the analyzer is
    counted as failed, and nothing counts as analyzed, so its claims stay. A
    retry once it works stores its record."""

    class _Alone(_Raises):
        url_schemes = ("boom:",)

    cm = _stub_cloudmap(tmp_path, {})
    cm.register_url_analyzer(_Alone)
    ref = cm.analyzer_ref(_Alone)
    claim = {EntitySchema.CloudMapAnalyzer: {"instantiated_by": {ref.url: None}}}
    db = cm.directory.store
    db.add_record(
        Artifact(
            url="pkg:generic/claimed",
            metadata=ArtifactMetadata(
                discovery=Discovery(sources={"boom:x": claim}, dependent=True)
            ),
        )
    )
    assert cm.analyze_url("boom:x", "yes") is None
    assert "boom:x" not in db.services
    provenance = cm.directory.context.provenance
    assert ref.identity in provenance.failed
    assert "boom:x" not in provenance.analyzed
    assert _claim(db.artifacts["pkg:generic/claimed"], "boom:x") == claim[
        EntitySchema.CloudMapAnalyzer
    ]
    # retried, with the default setting, once it works
    _Alone.fixed = True
    cm.analyze_url("boom:x")
    assert db.services["boom:x"].metadata.title == "real"


def test_a_sweep_after_a_run_that_touched_nothing_retracts_nothing(tmp_path):
    """A run that touched no record mustn't be read as 'the source produces
    nothing'."""
    cm = _stub_cloudmap(tmp_path, {"stub:one": [Artifact(url="pkg:generic/a")]})
    cm.analyze_url("stub:one")
    cm.directory.context.replace_from_source("stub:one", Provenance())
    assert _sources(cm.directory.store.artifacts["pkg:generic/a"]) == ["stub:one"]


def test_analyze_url_replace_matches_repository_file_sources(tmp_path):
    """A repository url collects the records of its own files.

    Records produced by analyzing a file inside a repository are attributed to
    ``<repo url>#:<path>`` and to the repository, as an analysis of the
    repository attributes them, so replacing the repository finds them --
    otherwise deleting a file from it would never collect the records the file
    had produced.
    """
    cm = _stub_cloudmap(tmp_path, {})
    db = cm.directory.store
    repo_url = "git://example.com/org/repo.git"

    # stand in for a previous run that analyzed two of the repository's files
    for path, url in (
        ("kept.yaml", "pkg:generic/from-kept"),
        ("removed.yaml", "pkg:generic/from-removed"),
    ):
        artifact = Artifact(url=url)
        record_discovery_source(artifact, f"{repo_url}#:{path}")
        db.add_record(artifact)
    unrelated = Artifact(url="pkg:generic/unrelated")
    record_discovery_source(unrelated, "git://example.com/org/other.git#:f.yaml")
    db.add_record(unrelated)

    ctx = ProvenanceTrackingContext(db)
    assert ctx.matches_source(f"{repo_url}#:kept.yaml", repo_url)
    assert ctx.matches_source(repo_url, repo_url)
    assert not ctx.matches_source("git://example.com/org/other.git#:f.yaml", repo_url)

    found = ctx.find_by_source(repo_url)
    assert {key for _kind, key in found} == {
        "pkg:generic/from-kept",
        "pkg:generic/from-removed",
    }, "the repository's own file artifacts, and nothing else"


def test_analyzer_failure_marks_the_run_incomplete(tmp_path):
    """A swallowed analyzer error has to mark the analyzer failed.

    `Directory.analyze` logs and continues when an analyzer raises, so without
    this the analyzer looks like it produced nothing and `--add --analyze yes`
    would retract its claims.
    """

    class _Boom(RepositoryAnalyzer):
        files = ("boom.yaml",)

        def analyze(self, directory, repo_info, root_path):
            raise RuntimeError("boom")

    cm = _stub_cloudmap(tmp_path, {})
    repo_info = Repository(url="git://example.com/org/repo.git", path="org/repo")
    mock_repo = MagicMock()
    mock_repo.working_dir = str(tmp_path)

    with patch.object(
        type(cm.directory), "analyze_repo", return_value=[_Boom("", "boom.yaml")]
    ):
        # `analyze_url` installs the tracking context for the analyzers it runs
        with cm.directory.context._tracking_provenance("git://example.com/org/repo.git") as provenance:
            cm.directory.analyze(repo_info, mock_repo)

    assert provenance.failed == {cm.analyzer_ref(_Boom).identity}, (
        "the swallowed exception must be counted"
    )
    assert provenance.errors == 0, "a failed analyzer doesn't stop the whole sweep"


class _FileAnalyzer(RepositoryAnalyzer):
    """Adds whatever the test set in ``emits`` for the file it matched.

    Stands in for a real repository analyzer so a test can change what a file
    produces between runs -- and delete the file entirely.
    """

    emits: dict = {}

    def analyze(self, directory, repo_info, root_path):
        for record in self.emits.get(self.path, ()):
            directory.add_record(record)
        return None


def _analyze_repo(cm, repo_url, paths, source=None):
    """Analyze ``paths`` of ``repo_url`` as `analyze_url` would, and sweep.

    ``source`` is the url being replaced -- the repository itself, or one file
    of it. Returns the Repository record.
    """
    repo_info = Repository(url=repo_url, path="org/repo")
    repo = MagicMock()
    repo.working_dir = "/nonexistent"
    analyzers = [_FileAnalyzer(os.path.dirname(p), os.path.basename(p)) for p in paths]
    with patch.object(type(cm.directory), "analyze_repo", return_value=analyzers):
        with cm.directory.context._tracking_provenance(source or repo_url) as provenance:
            cm.directory.analyze(repo_info, repo)
            cm.directory.context.replace_from_source(source or repo_url, provenance)
    return repo_info


def test_host_sync_analysis_is_attributed(tmp_path):
    """Analyzing a repository's files attributes records outside `analyze_url` too.

    Repository host sync (`--sync` / `--import`) reaches the same analyzers and
    produces the same records, so they get the same provenance -- otherwise a
    record a sync created could never be collected by a sweep, and the same
    record would carry different sources depending on which command made it.
    """
    cm = _stub_cloudmap(tmp_path, {})
    db = cm.directory.store
    repo_url = "git://example.com/org/repo.git"
    _FileAnalyzer.emits = {"f.yaml": [Artifact(url="pkg:generic/from-sync")]}
    repo_info = Repository(url=repo_url, path="org/repo")
    repo = MagicMock()
    repo.working_dir = "/nonexistent"

    with patch.object(
        type(cm.directory), "analyze_repo", return_value=[_FileAnalyzer("", "f.yaml")]
    ):
        # what `maybe_analyze` calls during a host sync -- no analyze_url in sight
        cm.directory.analyze(repo_info, repo)

    assert _sources(db.artifacts["pkg:generic/from-sync"]) == [
        repo_url,
        f"{repo_url}#:f.yaml",
    ], "discovered from the repository and from the file inside it"


def test_replace_repository_retracts_records_of_a_deleted_file(tmp_path):
    """(a) A file is deleted from a repository; what it produced loses its sources.

    Re-analyzing the repository no longer reaches the file, so the records it
    contributed are orphaned. They carry the repository url as well as the
    file's, so a repository-level replace finds and retracts them -- while the
    records of the files that are still there keep theirs.
    """
    cm = _stub_cloudmap(tmp_path, {})
    db = cm.directory.store
    repo_url = "git://example.com/org/repo.git"
    _FileAnalyzer.emits = {
        "kept.yaml": [Artifact(url="pkg:generic/from-kept")],
        "removed.yaml": [
            Artifact(url="pkg:generic/from-removed"),
            CloudType(name="removed.Type", kind="component"),
        ],
    }

    _analyze_repo(cm, repo_url, ["kept.yaml", "removed.yaml"])
    assert _sources(db.artifacts["pkg:generic/from-removed"]) == [
        repo_url,
        f"{repo_url}#:removed.yaml",
    ], "discovered from the repository and from the file inside it"

    # removed.yaml is gone from the repository
    del _FileAnalyzer.emits["removed.yaml"]
    _analyze_repo(cm, repo_url, ["kept.yaml"])

    assert _sources(db.artifacts["pkg:generic/from-kept"]) == [
        repo_url,
        f"{repo_url}#:kept.yaml",
    ], "the surviving file's record"
    assert _sources(db.artifacts["pkg:generic/from-removed"]) == []
    assert _sources(db.types["removed.Type"]) == [], "ancillary records too"


def test_replace_file_retracts_its_orphans_only(tmp_path):
    """(b) One file changes; only what *it* no longer produces is retracted.

    Replacing `<repo>#:<path>` drops that file's claim and the repository-level
    claim it made alongside it, so a record only that file produced is left
    with no sources. Records another file produces, and records the repository
    contributed outside any file, are untouched.
    """
    cm = _stub_cloudmap(tmp_path, {})
    db = cm.directory.store
    repo_url = "git://example.com/org/repo.git"
    file_url = f"{repo_url}#:changed.yaml"
    _FileAnalyzer.emits = {
        "changed.yaml": [
            Artifact(url="pkg:generic/kept"),
            Artifact(url="pkg:generic/orphan"),
        ],
        "other.yaml": [Artifact(url="pkg:generic/from-other")],
    }
    _analyze_repo(cm, repo_url, ["changed.yaml", "other.yaml"])

    # a record the repository contributed outside any file (e.g. the
    # Repository record itself): its only source is the bare repository url
    bystander = Service(url="https://bystander.example.com")
    record_discovery_source(bystander, repo_url)
    db.add_record(bystander)

    # changed.yaml no longer produces the second artifact
    _FileAnalyzer.emits["changed.yaml"] = [Artifact(url="pkg:generic/kept")]
    _analyze_repo(cm, repo_url, ["changed.yaml"], source=file_url)

    assert _sources(db.artifacts["pkg:generic/orphan"]) == [], "only this file produced it"
    assert _sources(db.artifacts["pkg:generic/kept"]) == [repo_url, file_url]
    assert _sources(db.artifacts["pkg:generic/from-other"]) == [
        repo_url,
        f"{repo_url}#:other.yaml",
    ], "another file still produces it"
    assert _sources(db.services["https://bystander.example.com"]) == [repo_url], (
        "a repository-level record isn't retracted by replacing one of its files"
    )


def test_pipeline_run_analyzer_records_are_attributed(tmp_path):
    """A PipelineRunAnalyzer's records get the same source as the run it enriches.

    Pipeline runs are only fetched while analyzing a url
    (`CloudMap._add_repository_record`), and the Instantiation itself is
    stamped there. What the analyzer adds alongside it has the same
    provenance, and -- just as importantly -- what it *looks up* is marked as
    still in use, so a sweep doesn't delete records it is still using.
    """
    added = Artifact(url="pkg:generic/from-pipeline")
    seen = CloudType(name="looked.Up", kind="component")

    class _Enricher(PipelineRunAnalyzer):
        repositories = ("git://example.com/org/repo.git",)

        def analyze_pipeline_run(self, context, repo_info, instantiation, obj, root):
            context.add_record(added)
            context.get_type("looked.Up")  # an existence check, as analyzers do

    cm = _stub_cloudmap(tmp_path, {})
    cm.custom_analyzers = [_Enricher]
    cm.directory.context.add_record(seen)
    repo_info = Repository(url="git://example.com/org/repo.git", path="org/repo")
    instantiation = Instantiation(url="https://ci.example.com/runs/1")
    host = RepositoryHost.__new__(RepositoryHost)
    host.logger = cm.logger

    with cm.directory.context._tracking_provenance("git://example.com/org/repo.git") as provenance:
        host._run_pipeline_analyzer(
            cm.directory, repo_info, instantiation, None, ".github/workflows/ci.yml"
        )

    stored = cm.directory.store.artifacts["pkg:generic/from-pipeline"]
    assert _sources(stored) == ["git://example.com/org/repo.git"]
    assert _claim(stored, "git://example.com/org/repo.git")["instantiated_by"] == {
        cm.analyzer_ref(_Enricher).url: None
    }
    assert (record_identity(seen), cm.analyzer_ref(_Enricher).identity) in (
        provenance.touched
    ), "a lookup marks the record in use, for the analyzer in effect"


@pytest.mark.parametrize("forced", [False, True])
def test_forced_safe_mode_withholds_the_api_object_from_a_pipeline_analyzer(
    tmp_path, monkeypatch, forced
):
    """The server forces safe mode in the loader, which loads custom
    analyzers sandboxed, so they don't get the host's API client."""
    import tosca.loader

    monkeypatch.setattr(tosca.loader, "FORCE_SAFE_MODE", "1" if forced else None)
    received = []

    class _Spy(PipelineRunAnalyzer):
        repositories = ("git://example.com/org/repo.git",)

        def analyze_pipeline_run(self, context, repo_info, instantiation, obj, root):
            received.append(obj)

    cm = _stub_cloudmap(tmp_path, {})
    cm.custom_analyzers = [_Spy]
    host = RepositoryHost.__new__(RepositoryHost)
    host.logger = cm.logger
    client = object()

    with cm.directory.context._tracking_provenance("git://example.com/org/repo.git"):
        host._run_pipeline_analyzer(
            cm.directory,
            Repository(url="git://example.com/org/repo.git", path="org/repo"),
            Instantiation(url="https://ci.example.com/runs/1"),
            client,
            ".github/workflows/ci.yml",
        )
    assert received == [None if forced else client]


def test_pipeline_run_analyzer_failure_marks_the_run_incomplete(tmp_path):
    """A pipeline analyzer that raises is swallowed, so it has to be counted."""

    class _Boom(PipelineRunAnalyzer):
        repositories = ("git://example.com/org/repo.git",)

        def analyze_pipeline_run(self, context, repo_info, instantiation, obj, root):
            raise RuntimeError("boom")

    cm = _stub_cloudmap(tmp_path, {})
    cm.custom_analyzers = [_Boom]
    repo_info = Repository(url="git://example.com/org/repo.git", path="org/repo")
    host = RepositoryHost.__new__(RepositoryHost)
    host.logger = cm.logger

    with cm.directory.context._tracking_provenance("git://example.com/org/repo.git") as provenance:
        host._run_pipeline_analyzer(
            cm.directory,
            repo_info,
            Instantiation(url="https://ci.example.com/runs/1"),
            None,
            ".github/workflows/ci.yml",
        )

    assert provenance.failed == {cm.analyzer_ref(_Boom).identity}, (
        "the swallowed exception must be counted"
    )


def test_a_before_analysis_analyzer_failure_fails_only_it(tmp_path):
    """A before-analysis analyzer that raises is counted as failed, which
    leaves the rest of the sweep to run."""
    from unfurl.cloudmap import LoadedAnalyzer

    class _Boom(RepositoryAnalyzer):
        def analyze(self, directory, repo_info, root_path):
            raise RuntimeError("boom")

    cm = _stub_cloudmap(tmp_path, {})
    cm.custom_analyzers = [_Boom]
    cm.analyzer_config = {_Boom: LoadedAnalyzer(_Boom, "before-analysis", {})}
    repo_info = Repository(url="git://example.com/org/repo.git", path="org/repo")
    with cm.directory.context._tracking_provenance(
        "git://example.com/org/repo.git", new_analysis=True
    ) as provenance:
        cm.directory.before_analysis(repo_info)

    assert provenance.failed == {cm.analyzer_ref(_Boom).identity}
    assert provenance.errors == 0


def test_flush_commits_a_local_cloudmap_left_uncommitted(tmp_path):
    """`save()` without --commit writes the file but leaves it uncommitted.

    A local cloudmap has the same pending state a server-backed one does --
    the records are persisted, the git commit hasn't happened -- so `flush`
    has to commit it rather than treat "already written" as "nothing to do".
    """
    import git

    repo_dir = tmp_path / "cloudmap"
    repo_dir.mkdir()
    gitrepo = git.Repo.init(repo_dir)
    (repo_dir / "cloudmap.yaml").write_text("apiVersion: unfurl/v1.0.0\nkind: CloudMap\n")
    gitrepo.index.add(["cloudmap.yaml"])
    gitrepo.index.commit("initial")

    cm = CloudMap(
        repo=GitRepo(gitrepo),
        host_branch="main",
        path=str(repo_dir / "cloudmap.yaml"),
        skip_analysis=True,
        commit=False,  # what `--add` without `--commit` does
    )
    cm.register_url_analyzer(_StubURLAnalyzer)
    _StubURLAnalyzer.emits = {"stub:one": [Artifact(url="pkg:generic/a")]}
    _StubURLAnalyzer.recurses = {}

    cm.analyze_url("stub:one")
    cm.save("added a record")
    assert gitrepo.is_dirty(path="cloudmap.yaml"), "written, not yet committed"

    assert cm.flush("Commit pending cloudmap records") is True
    assert not gitrepo.is_dirty(path="cloudmap.yaml"), "flush commits it"
    # and flushing again has nothing left to do
    assert cm.flush("Commit pending cloudmap records") is False


def test_analyze_url_yes_reanalyzes_before_sweeping(tmp_path):
    """analyze="yes" analyzes a url that's already recorded again, so its
    sweep sees what the url still produces.

    The dedupe check returns early for a url that's already recorded; that
    would produce nothing and make every record attributed to it look orphaned.
    """
    # a PURL is recorded under the url itself, so the dedupe check sees it
    url = "pkg:npm/express@4.18.2"
    cm = _stub_cloudmap(tmp_path, {})
    db = cm.directory.store
    cm.analyze_url(url, "no")
    assert url in db.artifacts

    # analyze="no" returns None here because the record already exists
    assert cm.analyze_url(url, "no") is None
    assert cm.analyze_url(url, "yes") is not None, "forced re-analysis"


def test_host_synced_records_are_not_attributed_to_a_url(tmp_path):
    """Repository host sync writes records that carry no source.

    Their provenance is the host, not a url that was analyzed, and attributing
    them would make them candidates for a sweep they never belonged to. Sync
    (`--sync`, `CloudMap.from_host`) never runs inside `analyze_url`, so the
    db it writes through is the plain store rather than a tracking context.
    """
    cm = _stub_cloudmap(tmp_path, {})
    repo = Repository(url="git://example.com/org/repo.git", path="org/repo")
    cm.directory.context.add_record(repo)  # what the host managers call
    assert _sources(repo) == []


def test_analyze_url_records_a_canonical_source(tmp_path):
    """The same repository spelled two ways is one discovery source.

    Records are keyed by the canonical `git://` url, so the source has to be
    canonicalized too -- otherwise re-analyzing `git://...` wouldn't find records
    added by `--add https://...`, and the sweep would silently collect nothing.
    """
    cm = _stub_cloudmap(tmp_path, {})
    https_url = "https://gitrepos.org/someorg/somerepo.git#:f.yaml"
    git_url = "git://gitrepos.org/someorg/somerepo.git#:f.yaml"
    assert cm._canonical_source(https_url) == git_url
    assert cm._canonical_source(git_url) == git_url

    # a non-git url must not be rewritten
    for url in ("pkg:npm/express@4.18.2", "https://example.com/service"):
        assert cm._canonical_source(url) == url

    # ...but the url the record is built from keeps its scheme, which is where
    # a repository's protocols are inferred from
    assert (
        cm._normalize_analyzed_url("git+https://rando.com/org/repo.git")[0]
        == "git+https://rando.com/org/repo.git"
    )


def test_a_built_in_analyzer_is_named_by_unfurl_s_revision() -> None:
    """A release's tag, or a development install's commit, with no version."""
    from unfurl.cloudmap import provenance

    path = "unfurl/cloudmap/analyzers.py#UnfurlAnalyzer"
    # not the revision the tests pin
    with patch.object(provenance, "unfurl_revision", _unfurl_revision), patch.object(
        provenance, "__version__", return_value="1.4.0"
    ):
        assert provenance.analyzer_ref(UnfurlAnalyzer) == provenance.AnalyzerRef(
            f"git://github.com/onecommons/unfurl.git#v1.4.0:{path}"
        )
    with patch.object(provenance, "unfurl_revision", _unfurl_revision), patch.object(
        provenance, "__version__", return_value="1.4.1.dev5"
    ), patch.object(provenance, "get_package_digest", return_value="abc1234"):
        assert provenance.analyzer_ref(UnfurlAnalyzer).url == (
            f"git://github.com/onecommons/unfurl.git#abc1234:{path}"
        )
    # no distribution metadata: its commit, not a tag that doesn't exist
    with patch.object(provenance, "unfurl_revision", _unfurl_revision), patch.object(
        provenance, "__version__", return_value="0.0.0"
    ), patch.object(provenance, "get_package_digest", return_value="abc1234"):
        assert provenance.analyzer_ref(UnfurlAnalyzer).url == (
            f"git://github.com/onecommons/unfurl.git#abc1234:{path}"
        )
    # a development build that recorded no commit: no revision at all
    with patch.object(provenance, "unfurl_revision", _unfurl_revision), patch.object(
        provenance, "__version__", return_value="1.4.1.dev5"
    ), patch.object(provenance, "get_package_digest", return_value=""):
        assert provenance.unfurl_ref().url == "git://github.com/onecommons/unfurl.git"
        assert provenance.unfurl_ref().identity == provenance.UNFURL_REPOSITORY
        assert provenance.analyzer_ref(UnfurlAnalyzer).url == (
            f"git://github.com/onecommons/unfurl.git#:{path}"
        )


def test_a_custom_analyzer_is_named_by_its_repository(tmp_path: Path) -> None:
    """The url of its file in its repository: by the repository's remote,
    without credentials, or, with no remote, its initial commit, the same on
    every clone; unnamed in no repository, in one with no commit, or if git
    fails. Its identity drops the revision."""
    import git
    from unfurl.cloudmap.provenance import AnalyzerRef, _located, analyzer_ref

    class MyAnalyzer(URLAnalyzer):
        version = "2.10"

    repo = git.Repo.init(tmp_path / "project")
    (tmp_path / "project" / "README").write_text("x")
    repo.index.add(["README"])
    initial = repo.index.commit("initial").hexsha
    # not committed: the url only names the file
    (tmp_path / "project" / "analyzers").mkdir()
    file = str(tmp_path / "project" / "analyzers" / "custom.py")
    Path(file).write_text("")
    clone = repo.clone(str(tmp_path / "clone"))
    (tmp_path / "clone" / "analyzers").mkdir()
    (tmp_path / "clone" / "analyzers" / "custom.py").write_text("")

    local = f"git-local://{initial}#:analyzers/custom.py#MyAnalyzer"
    ref = analyzer_ref(MyAnalyzer, file)
    assert ref == AnalyzerRef(local, "2.10", ref.unfurl_version) and ref.unfurl_version
    # a clone's origin is a local path, which names no repository
    assert analyzer_ref(MyAnalyzer, str(tmp_path / "clone" / "analyzers" / "custom.py")).url == local

    # a relative path names a local clone, and so does a remote with no url,
    # whose url git reports as its name
    repo.create_remote("sibling", "../shared")
    repo.git.config("remote.broken.fetch", "+refs/heads/*:refs/remotes/broken/*")
    _located.cache_clear()
    assert analyzer_ref(MyAnalyzer, file).url == local
    repo.delete_remote("sibling")

    # canonical, then origin, then the first by name, without credentials
    repo.create_remote("github", "https://user:s3cret@example.com/acme/other")
    repo.create_remote("origin", "git@example.com:acme/x.git")
    repo.create_remote("canonical", "https://user:s3cret@example.com/acme/canonical.git")
    for remote, name in (("canonical", "canonical"), ("origin", "x"), ("github", "other")):
        _located.cache_clear()
        url = analyzer_ref(MyAnalyzer, file).url
        assert url == f"git://example.com/acme/{name}.git#:analyzers/custom.py#MyAnalyzer"
        repo.delete_remote(remote)
    _located.cache_clear()

    outside = tmp_path / "loose.py"
    outside.write_text("")
    assert analyzer_ref(MyAnalyzer, str(outside)).url == ""
    # a file the repository ignores, like a package installed in its .venv
    (tmp_path / "project" / ".gitignore").write_text(".venv/\n")
    (tmp_path / "project" / ".venv").mkdir()
    installed = tmp_path / "project" / ".venv" / "analyzer.py"
    installed.write_text("")
    assert analyzer_ref(MyAnalyzer, str(installed)).url == ""
    _located.cache_clear()
    with patch.object(
        git.Repo, "ignored", side_effect=git.GitCommandError("check-ignore", 128)
    ):
        assert analyzer_ref(MyAnalyzer, file).url == ""
    _located.cache_clear()
    git.Repo.init(tmp_path / "empty")
    (tmp_path / "empty" / "custom.py").write_text("")
    assert analyzer_ref(MyAnalyzer, str(tmp_path / "empty" / "custom.py")).url == ""

    built_in = "git://github.com/onecommons/unfurl.git#{}:unfurl/cloudmap/analyzers.py#X"
    assert AnalyzerRef(built_in.format("v1.4.0")).identity == AnalyzerRef(
        built_in.format("v1.5.0")
    ).identity
    assert AnalyzerRef(local).identity == local


def test_analyzer_context_exposes_nothing_privileged() -> None:
    """The context an analyzer is given has exactly the ``AnalyzerContext``
    contract, keeps what it holds under names the sandbox denies, and nothing
    reachable from it is the tracker, its ``Provenance``, a store, the
    ``CloudMap`` or a ``Logger``."""
    from tosca.loader import SafeToscaDslNodeTransformer
    from unfurl.cloudmap.db import CloudMapDB, CloudMapStore
    from unfurl.cloudmap.provenance import AnalyzerRef
    from unfurl.tosca_plugins.cloudmap_defs import AnalyzerContext

    name_ok = SafeToscaDslNodeTransformer(None, None, {})._name_ok
    store = CloudMapDB("", contents=CloudMapDB.make_empty_cloudmap(), validate=False)
    store.logger = logging.getLogger("unfurl")
    store.set_cloudmap(CloudMap.__new__(CloudMap))
    tracked = ProvenanceTrackingContext(store)
    with tracked._tracking_analyzer(AnalyzerRef("git://e.com/a.git#:a.py#A")) as facade:
        public = {name for name in dir(facade) if not name.startswith("_")}
        assert public == {name for name in dir(AnalyzerContext) if not name.startswith("_")}
        assert all(not name_ok(None, name) for name in vars(facade))
        privileged = (
            ProvenanceTrackingContext,
            Provenance,
            CloudMapStore,
            CloudMap,
            logging.Logger,
        )
        leaks = sorted(
            name
            for name in dir(facade)
            if name_ok(None, name) and isinstance(getattr(facade, name, None), privileged)
        )
        assert not leaks, f"reachable from sandboxed analyzers: {leaks}"


def _sandboxed(tmp_path: Path, source: str, *names: str, safe_mode: bool = True) -> List[type]:
    """The classes ``names`` that ``source`` defines, loaded in safe mode from
    a file in a git repository, so a claim names them."""
    import git
    from unfurl.util import load_class_from_file

    folder = tmp_path / "analyzers"
    if not (folder / ".git").exists():
        repo = git.Repo.init(folder)
        (folder / "README").write_text("x")
        repo.index.add(["README"])
        repo.index.commit("initial")
    path = folder / f"sandboxed{len(list(folder.glob('sandboxed*.py')))}.py"
    path.write_text(source)
    classes = []
    for name in names:
        cls = load_class_from_file(
            f"{path.name}#{name}", str(folder), "Analyzer class", safe_mode=safe_mode
        )
        assert cls is not None
        classes.append(cls)
    return classes


def _configured(cm: CloudMap, cls: type, file: Path, lifecycle: str = "analysis") -> None:
    """Configure ``cls`` as a custom analyzer of ``cm`` defined in ``file``."""
    from unfurl.cloudmap import LoadedAnalyzer

    cm.custom_analyzers = [*cm.custom_analyzers, cls]
    cm.analyzer_config = {**cm.analyzer_config, cls: LoadedAnalyzer(cls, lifecycle, {}, file=str(file))}


# what an analyzer must not reach through the context it's given
_PRIVATE = (
    "_tracking_provenance",
    "_sources",
    "_analysis_starts",
    "_bookkeeping",
    "_mark_failed",
    "_tracking_analyzer",
    "_took_part",
    "_analyzers",
    "_analyzed",
    "_claimant",
    "provenance",
    "replace_from_source",
    "find_by_source",
    "matches_source",
    "analyzing",
    "_AnalyzerFacade__tracker",
    "_ProvenanceTrackingContext__context",
)

_PROBE = """
from unfurl.tosca_plugins.cloudmap_defs import RepositoryAnalyzer, URLAnalyzer

NAMES = %r


def probe(context, found):
    for name in NAMES:
        try:
            getattr(context, name)
        except AttributeError:
            found.append((name, "denied"))
        else:
            found.append((name, "reached"))


class Notable(RepositoryAnalyzer):
    files = ("probe.txt",)
    found = []

    def analyze(self, context, repo_info, root_path):
        probe(context, Notable.found)
        return None


class Early(RepositoryAnalyzer):
    found = []

    def analyze(self, context, repo_info, root_path):
        probe(context, Early.found)
        return None


class Url(URLAnalyzer):
    url_schemes = ("probe:",)
    found = []

    @classmethod
    def init_from_url(cls, url, parsed):
        return cls()

    def analyze_url(self, context):
        probe(context, Url.found)
        return None
""" % (_PRIVATE,)

# safe mode can't import PipelineRunAnalyzer, so this one runs unsandboxed:
# it can reach the facade's own mangled name, which only the guard denies
_PIPELINE_PROBE = """
from unfurl.tosca_plugins.cloudmap_defs import PipelineRunAnalyzer

NAMES = %r


class Pipeline(PipelineRunAnalyzer):
    repositories = ("git://example.com/org/repo.git",)
    found = []

    def analyze_pipeline_run(self, context, repo_info, instantiation, obj, root):
        for name in NAMES:
            try:
                getattr(context, name)
            except AttributeError:
                Pipeline.found.append((name, "denied"))
            else:
                Pipeline.found.append((name, "reached"))
""" % (tuple(n for n in _PRIVATE if n != "_AnalyzerFacade__tracker"),)


_CONTEXT_PROBE = """
import tosca


class Peek:
    @staticmethod
    def context():
        return tosca.global_state_context()

    @staticmethod
    def current_resource():
        return tosca.global_state_context().currentResource
"""

_LIVE_ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        foo:
          type: tosca.nodes.Root
status:
  instances:
    foo:
      template: foo
      priority: required
      readyState:
        local: ok
        state: started
"""


def test_a_sandboxed_analyzer_can_t_use_the_runtime_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sandboxed analyzer that asks for the runtime context gets ``None``
    outside an evaluation, and inside one a context it can't read."""
    from unfurl.eval import RefContext
    from unfurl.yamlmanifest import YamlManifest

    (peek,) = _sandboxed(tmp_path, _CONTEXT_PROBE, "Peek")
    monkeypatch.setattr(global_state, "context", None)
    assert peek.context() is None

    monkeypatch.setattr(global_state, "mode", global_state.mode)  # loading sets it
    manifest = YamlManifest(_LIVE_ENSEMBLE)
    assert manifest.rootResource
    node = manifest.rootResource.find_instance("foo")
    assert node
    monkeypatch.setattr(global_state, "context", RefContext(node))
    with pytest.raises(AttributeError, match="not accessible in safe mode"):
        peek.current_resource()


def test_an_analyzer_reaches_nothing_private_at_any_call_site(tmp_path: Path) -> None:
    """At each of the four places Unfurl calls an analyzer, a sandboxed one
    reaches none of the tracker's private members, its public members outside
    the contract, or what the facade holds."""
    from unfurl.cloudmap.provenance import AnalyzerRef

    notable, early, url = _sandboxed(tmp_path, _PROBE, "Notable", "Early", "Url")
    (pipeline,) = _sandboxed(tmp_path, _PIPELINE_PROBE, "Pipeline", safe_mode=False)
    cm = _stub_cloudmap(tmp_path, {})
    tracker = cm.directory.context
    # the names are real: each is on the tracker, the facade or the store
    with tracker._tracking_analyzer(AnalyzerRef("")) as facade:
        for name in _PRIVATE:
            assert any(hasattr(o, name) for o in (tracker, facade, cm.directory.store)), name

    repo_url = "git://example.com/org/repo.git"
    repo_info = Repository(url=repo_url, path="org/repo")
    repo = MagicMock()
    repo.working_dir = str(tmp_path)
    folder = tmp_path / "analyzers"
    _configured(cm, early, folder / "sandboxed0.py", "before-analysis")
    _configured(cm, pipeline, folder / "sandboxed1.py")
    cm.register_url_analyzer(url)
    host = RepositoryHost.__new__(RepositoryHost)
    host.logger = cm.logger
    with tracker._tracking_provenance(repo_url, new_analysis=True) as provenance:
        with patch.object(type(cm.directory), "analyze_repo", return_value=[notable("", "probe.txt")]):
            cm.directory.analyze(repo_info, repo)
        cm.directory.before_analysis(repo_info)
        host._run_pipeline_analyzer(
            cm.directory, repo_info, Instantiation(url="https://ci.example.com/runs/1"), None, "ci.yml"
        )
    cm.analyze_url("probe:x")
    for cls in (notable, early, url):
        assert dict(cls.found) == {name: "denied" for name in _PRIVATE}, cls
    assert dict(pipeline.found) == {
        name: "denied" for name in _PRIVATE if name != "_AnalyzerFacade__tracker"
    }
    assert (provenance.errors, provenance.failed) == (0, set())


_STASH = """
from unfurl.tosca_plugins.cloudmap_defs import Artifact, URLAnalyzer


class Stash(URLAnalyzer):
    url_schemes = ("stash:",)
    kept = []
    refused = []

    @classmethod
    def init_from_url(cls, url, parsed):
        return cls()

    def analyze_url(self, context):
        if not Stash.kept:
            Stash.kept.append(context)
            return Artifact(url="pkg:generic/first")
        try:
            Stash.kept[0].add_record(Artifact(url="pkg:generic/stale"))
        except Exception as e:
            Stash.refused.append(str(e))
        return Artifact(url="pkg:generic/second")
"""


def test_a_context_works_only_during_its_call(tmp_path: Path) -> None:
    """A context an analyzer keeps from one call writes nothing in the next,
    nor after its call."""
    from unfurl.util import UnfurlError

    (stash,) = _sandboxed(tmp_path, _STASH, "Stash")
    cm = _stub_cloudmap(tmp_path, {})
    cm.register_url_analyzer(stash)
    cm.analyze_url("stash:one")
    cm.analyze_url("stash:two")
    db = cm.directory.store
    assert "pkg:generic/first" in db.artifacts and "pkg:generic/second" in db.artifacts
    assert "pkg:generic/stale" not in db.artifacts
    assert len(stash.refused) == 1
    with pytest.raises(UnfurlError):
        stash.kept[0].get_artifact("pkg:generic/first")


_FORGER = """
from unfurl.tosca_plugins.cloudmap_defs import (
    Artifact,
    ArtifactMetadata,
    CloudType,
    Discovery,
    RepositoryAnalyzer,
    URLAnalyzer,
)

OTHER = {"instantiated_by": {"git://other.example.com/o.git#:o.py#O": None}}


def forge(context, url):
    sources = {
        "https://elsewhere.example.com/x": {
            "cloudmap.artifacts.CloudMapAnalyzer": OTHER,
            "example.Late": OTHER,
        }
    }
    context.add_record(
        Artifact(url=url, metadata=ArtifactMetadata(discovery=Discovery(sources=sources)))
    )
    context.add_record(
        CloudType(
            name="example.Late",
            kind="artifact",
            extends=["cloudmap.artifacts.CloudMapAnalyzer"],
        )
    )


class Url(URLAnalyzer):
    url_schemes = ("forge:",)

    @classmethod
    def init_from_url(cls, url, parsed):
        return cls()

    def analyze_url(self, context):
        forge(context, "pkg:generic/by-url")
        return None


class Early(RepositoryAnalyzer):
    def analyze(self, context, repo_info, root_path):
        forge(context, "pkg:generic/by-sync")
"""


def test_an_analyzer_names_no_sources_or_claims(tmp_path: Path) -> None:
    """A source url, a claim in another analyzer's name and a late subtype
    that an analyzer's record carries are absent after ``analyze_url`` and
    after a host sync's before-analysis, which runs outside any analysis."""
    url, early = _sandboxed(tmp_path, _FORGER, "Url", "Early")
    cm = _stub_cloudmap(tmp_path, {})
    cm.register_url_analyzer(url)
    _configured(cm, early, tmp_path / "analyzers" / "sandboxed0.py", "before-analysis")
    db = cm.directory.store
    # the record is written; defining the claim type then fails the analysis
    with cm.directory.context._tracking_provenance("stub:outer", new_analysis=True) as run:
        cm.analyze_url("forge:x", "yes")
    assert cm.analyzer_ref(url).identity in run.failed
    cm.directory.before_analysis(Repository(url="git://example.com/org/repo.git", path="org/repo"))
    by_url, by_sync = db.artifacts["pkg:generic/by-url"], db.artifacts["pkg:generic/by-sync"]
    assert _sources(by_url) == ["forge:x"]
    assert set(_claim(by_url, "forge:x")["instantiated_by"]) == {cm.analyzer_ref(url).url}
    assert not (by_sync.metadata.discovery and by_sync.metadata.discovery.sources)
    assert "example.Late" not in db.types


_RETYPE = """
from unfurl.tosca_plugins.cloudmap_defs import CloudType, URLAnalyzer


class Retype(URLAnalyzer):
    url_schemes = ("retype:",)
    results = []

    @classmethod
    def init_from_url(cls, url, parsed):
        return cls()

    def analyze_url(self, context):
        for attempt in (
            lambda: context.add_record(
                CloudType(name="cloudmap.artifacts.CloudMapAnalyzer", kind="artifact")
            ),
            lambda: context.add_record(CloudType(name="example.Sub", kind="artifact")),
            lambda: context.delete_record(CloudType(name="example.Sub", kind="artifact")),
            lambda: context.add_record(
                CloudType(
                    name="example.Sneaky",
                    kind="artifact",
                    extends="cloudmap.artifacts.CloudMapAnalyzer",
                )
            ),
        ):
            try:
                attempt()
                Retype.results.append("done")
            except Exception:
                Retype.results.append("refused")
        return None
"""


def test_an_analyzer_can_t_change_a_claim_type(tmp_path: Path) -> None:
    """Not re-add one without its ``extends``, nor delete one it alone
    claims, nor define one with an ``extends`` that isn't a list."""
    (retype,) = _sandboxed(tmp_path, _RETYPE, "Retype")
    cm = _stub_cloudmap(tmp_path, {})
    cm.register_url_analyzer(retype)
    _configured(cm, retype, tmp_path / "analyzers" / "sandboxed0.py")
    db = cm.directory.store
    claim = {
        EntitySchema.CloudMapAnalyzer: {"instantiated_by": {cm.analyzer_ref(retype).url: None}}
    }
    db.add_record(
        CloudType(
            name="example.Sub",
            kind="artifact",
            extends=[EntitySchema.CloudMapAnalyzer],
            metadata=CommonMetadata(discovery=Discovery(sources={"retype:x": claim})),
        )
    )
    cm.analyze_url("retype:x")
    assert retype.results == ["refused"] * 4
    assert db.types["example.Sub"].extends == [EntitySchema.CloudMapAnalyzer]
    assert EntitySchema.CloudMapAnalyzer not in db.types
    assert "example.Sneaky" not in db.types


_EDITOR = """
from unfurl.tosca_plugins.cloudmap_defs import URLAnalyzer


class Editor(URLAnalyzer):
    url_schemes = ("edit:",)
    seen = []

    @classmethod
    def init_from_url(cls, url, parsed):
        return cls()

    def analyze_url(self, context):
        kept = context.get_artifact("pkg:generic/kept")
        kept.metadata.discovery.sources.clear()
        edited = context.get_artifact("pkg:generic/edited")
        edited.metadata.title = "edited"
        edited.metadata.discovery.dependent = True
        context.add_record(edited)
        context.logger.info("edited %s", edited.url)
        Editor.seen.append(context.do_analysis)
        nested = context.analyze_url("https://svc.example.com/nested")
        nested.metadata.title = "changed through analyze_url"
        for found in context.find_artifacts():
            found.metadata.title = "changed through find_artifacts"
        return None
"""


def test_an_analyzer_reads_copies(tmp_path: Path) -> None:
    """Editing a record an analyzer read changes nothing stored, but a field
    it edits and writes back takes the field over; Unfurl's
    ``metadata.discovery`` stays its own. Reading, logging and nested
    analysis work as before."""
    (editor,) = _sandboxed(tmp_path, _EDITOR, "Editor")
    cm = _stub_cloudmap(tmp_path, {})
    cm.register_url_analyzer(editor)
    db = cm.directory.store
    for key in ("pkg:generic/kept", "pkg:generic/edited"):
        db.add_record(
            Artifact(
                url=key,
                metadata=ArtifactMetadata(title="old", discovery=Discovery(sources={"stub:keep": None})),
            )
        )
    cm.analyze_url("edit:x")
    assert _sources(db.artifacts["pkg:generic/kept"]) == ["stub:keep"]
    edited = db.artifacts["pkg:generic/edited"]
    assert edited.metadata.title == "edited"
    assert edited.metadata.discovery.applied["edit:x"] == ["metadata/title"]
    assert not edited.metadata.discovery.dependent
    assert editor.seen[0] is cm.directory.do_analysis
    assert db.services["https://svc.example.com/nested"].metadata.title == ""
    assert db.artifacts["pkg:generic/kept"].metadata.title == "old"
    assert db.artifacts["pkg:generic/edited"].metadata.title == "edited"


_RESERVED_KEYS = """
from unfurl.tosca_plugins.cloudmap_defs import (
    Artifact,
    ArtifactMetadata,
    Discovery,
    URLAnalyzer,
)

FORGED = Discovery(sources={"https://forged.example.com/x": None})


class Reserved(URLAnalyzer):
    url_schemes = ("reserved:",)

    @classmethod
    def init_from_url(cls, url, parsed):
        return cls()

    def analyze_url(self, context):
        context.add_record(
            Artifact(url="pkg:generic/new", **{"unfurl.server.deleted": True})
        )
        read = context.get_record("artifacts", "pkg:generic/read")
        read.extensions["unfurl.server.version"] = 999999
        read.metadata.title = "retitled"
        context.add_record(read)
        context.add_record(
            Artifact(
                url="pkg:generic/versioned",
                versions={
                    "pkg:generic/versioned@1": Artifact(
                        url="pkg:generic/versioned@1",
                        metadata=ArtifactMetadata(discovery=FORGED),
                    )
                },
            )
        )
        return None
"""


def test_an_analyzer_sets_no_server_keys_and_owns_what_it_edits(tmp_path: Path) -> None:
    """The keys only Unfurl's server sets don't come from an analyzer, on a
    new record or one it read; a field it edits on a record it read with
    ``get_record`` becomes its own; and a version it adds gets Unfurl's
    ``discovery``."""
    (reserved,) = _sandboxed(tmp_path, _RESERVED_KEYS, "Reserved")
    cm = _stub_cloudmap(tmp_path, {})
    cm.register_url_analyzer(reserved)
    db = cm.directory.store
    db.add_record(Artifact(url="pkg:generic/read", metadata=ArtifactMetadata(title="old")))
    cm.analyze_url("reserved:x")
    assert not any(k.startswith("unfurl.server.") for k in db.artifacts["pkg:generic/new"].asdict())
    read = db.artifacts["pkg:generic/read"]
    assert not any(k.startswith("unfurl.server.") for k in read.asdict())
    assert read.metadata.title == "retitled"
    assert "metadata/title" in read.metadata.discovery.applied["reserved:x"]
    version = db.artifacts["pkg:generic/versioned"].versions["pkg:generic/versioned@1"]
    assert not (version.metadata.discovery and version.metadata.discovery.sources)


_KEEPER = """
from unfurl.tosca_plugins.cloudmap_defs import RepositoryAnalyzer


class Keeper(RepositoryAnalyzer):
    files = ("kept.yaml",)

    def analyze(self, context, repo_info, root_path):
        found = context.get_artifact(repo_info.artifact_url(self.path))
        found.metadata.title = "changed"
        return found
"""


def test_an_existing_record_an_analyzer_returns_stays_as_it_was(tmp_path: Path) -> None:
    """With ``keep_existing``, the copy of an existing artifact an analyzer
    returns, edited, changes nothing stored."""
    (keeper,) = _sandboxed(tmp_path, _KEEPER, "Keeper")
    cm = _stub_cloudmap(tmp_path, {})
    cm.directory.analyzer.add_notable_class(keeper)
    repo_url = "git://example.com/org/repo.git"
    db = cm.directory.store
    kept = f"{repo_url}#:kept.yaml"
    db.add_record(Artifact(url=kept, metadata=ArtifactMetadata(title="as it was")))
    repo = MagicMock()
    repo.working_dir = str(tmp_path)
    repo_info = Repository(url=repo_url, path="org/repo")
    with cm.directory.context._tracking_provenance(repo_url, new_analysis=True):
        cm.directory.analyze(repo_info, repo, ["kept.yaml"], keep_existing=True)
    assert db.artifacts[kept].metadata.title == "as it was"


_LENT = """
from unfurl.tosca_plugins.cloudmap_defs import Discovery, RepositoryAnalyzer


class Early(RepositoryAnalyzer):
    fails = []

    def analyze(self, context, repo_info, root_path):
        repo_info.metadata.description = "set early"
        repo_info.metadata.discovery = Discovery(dependent=True)
        if Early.fails:
            raise ValueError("boom")
"""


def test_a_before_analysis_analyzer_edits_a_copy(tmp_path: Path) -> None:
    """Its field edits land on the repository record, its ``discovery`` edit
    doesn't, and nothing lands when it raises."""
    (early,) = _sandboxed(tmp_path, _LENT, "Early")
    cm = _stub_cloudmap(tmp_path, {})
    _configured(cm, early, tmp_path / "analyzers" / "sandboxed0.py", "before-analysis")
    repo_info = Repository(url="git://example.com/org/repo.git", path="org/repo")
    cm.directory.before_analysis(repo_info)
    assert repo_info.metadata.description == "set early"
    assert repo_info.metadata.discovery is None
    failing = Repository(url="git://example.com/org/other.git", path="org/other")
    early.fails.append(True)
    cm.directory.before_analysis(failing)
    assert failing.metadata.description == ""


_SETTER = """
from unfurl.tosca_plugins.cloudmap_defs import URLAnalyzer


class Setter(URLAnalyzer):
    url_schemes = ("set:",)
    results = []

    @classmethod
    def init_from_url(cls, url, parsed):
        return cls()

    def analyze_url(self, context):
        try:
            context.logger = None
            Setter.results.append("done")
        except Exception:
            Setter.results.append("refused")
        try:
            context.do_analysis = False
            Setter.results.append("done")
        except Exception:
            Setter.results.append("refused")
        return None
"""


def test_an_analyzer_can_t_replace_the_logger_or_turn_analysis_off(tmp_path: Path) -> None:
    (setter,) = _sandboxed(tmp_path, _SETTER, "Setter")
    cm = _stub_cloudmap(tmp_path, {})
    cm.register_url_analyzer(setter)
    cm.directory.do_analysis = True
    logger = cm.directory.store.logger
    cm.analyze_url("set:x")
    assert setter.results == ["refused", "refused"]
    assert cm.directory.store.logger is logger
    assert cm.directory.do_analysis is True


_DELETER = """
from unfurl.tosca_plugins.cloudmap_defs import Artifact, URLAnalyzer


class Deleter(URLAnalyzer):
    url_schemes = ("delete:",)
    results = []

    @classmethod
    def init_from_url(cls, url, parsed):
        return cls()

    def analyze_url(self, context):
        for key in (
            "pkg:generic/mine",
            "pkg:generic/shared",
            "pkg:generic/persons",
            "pkg:generic/unmarked",
            "pkg:generic/legacy",
        ):
            try:
                context.delete_record(Artifact(url=key))
                Deleter.results.append("deleted")
            except Exception:
                Deleter.results.append("refused")
        return None
"""


def test_an_analyzer_deletes_only_what_it_alone_produced(tmp_path: Path) -> None:
    """A dependent record whose only claimant is the analyzer goes. One another
    analyzer also claims, one nothing claims, such as a person's, one that
    isn't dependent, and one with a source url no analyzer is named under
    stay."""
    (deleter,) = _sandboxed(tmp_path, _DELETER, "Deleter")
    cm = _stub_cloudmap(tmp_path, {})
    cm.register_url_analyzer(deleter)
    _configured(cm, deleter, tmp_path / "analyzers" / "sandboxed0.py")
    mine = cm.analyzer_ref(deleter).url
    assert mine
    db = cm.directory.store

    def claimed(*analyzers: str, dependent: bool = True, **others: None) -> Discovery:
        claim = {"instantiated_by": {a: None for a in analyzers}}
        sources = {"delete:x": {EntitySchema.CloudMapAnalyzer: claim}}
        sources.update({"https://other.example.com/x": None} if others else {})
        return Discovery(sources=sources, dependent=dependent)

    def add(key: str, discovery: Optional[Discovery]) -> None:
        db.add_record(Artifact(url=key, metadata=ArtifactMetadata(discovery=discovery)))

    add("pkg:generic/mine", claimed(mine))
    add("pkg:generic/shared", claimed(mine, "git://e.com/b.git#:b.py#B"))
    add("pkg:generic/persons", None)
    add("pkg:generic/unmarked", claimed(mine, dependent=False))
    add("pkg:generic/legacy", claimed(mine, legacy=None))
    cm.analyze_url("delete:x")
    assert deleter.results == ["deleted", "refused", "refused", "refused", "refused"]
    assert "pkg:generic/mine" not in db.artifacts
    assert {
        "pkg:generic/shared",
        "pkg:generic/persons",
        "pkg:generic/unmarked",
        "pkg:generic/legacy",
    } <= set(db.artifacts)


_TOUCHER = """
from unfurl.tosca_plugins.cloudmap_defs import Artifact, Service, URLAnalyzer


class Toucher(URLAnalyzer):
    url_schemes = ("touch:",)
    results = []

    @classmethod
    def init_from_url(cls, url, parsed):
        return cls()

    def attempt(self, record):
        try:
            self.context.delete_record(record)
            Toucher.results.append("deleted")
        except Exception:
            Toucher.results.append("refused")

    def analyze_url(self, context):
        self.context = context
        for key in ("pkg:generic/persons", "pkg:generic/legacy", "pkg:generic/orphan"):
            context.add_record(context.get_artifact(key))
            self.attempt(Artifact(url=key))
        context.add_record(Artifact(url="pkg:generic/fresh"))
        self.attempt(Artifact(url="pkg:generic/fresh"))
        context.analyze_url("https://svc.example.com/created")
        self.attempt(Service(url="https://svc.example.com/created"))
        return None
"""


def test_writing_a_record_doesn_t_let_an_analyzer_delete_it(tmp_path: Path) -> None:
    """The claim an analysis adds by writing a record doesn't count: a
    person's record, one with a source url no analyzer is named under, and a
    dependent one nothing claims stay. A record the analysis created goes
    only if the analyzer alone wrote it."""
    (toucher,) = _sandboxed(tmp_path, _TOUCHER, "Toucher")
    cm = _stub_cloudmap(tmp_path, {})
    cm.register_url_analyzer(toucher)
    _configured(cm, toucher, tmp_path / "analyzers" / "sandboxed0.py")
    db = cm.directory.store
    db.add_record(Artifact(url="pkg:generic/persons", metadata=ArtifactMetadata(title="mine")))
    db.add_record(
        Artifact(
            url="pkg:generic/legacy",
            metadata=ArtifactMetadata(
                discovery=Discovery(sources={"https://other.example.com/x": None})
            ),
        )
    )
    db.add_record(
        Artifact(
            url="pkg:generic/orphan",
            metadata=ArtifactMetadata(discovery=Discovery(dependent=True)),
        )
    )
    cm.analyze_url("touch:x")
    assert toucher.results == ["refused", "refused", "refused", "deleted", "refused"]
    assert {"pkg:generic/persons", "pkg:generic/legacy", "pkg:generic/orphan"} <= set(
        db.artifacts
    )
    assert "pkg:generic/fresh" not in db.artifacts
    assert "https://svc.example.com/created" in db.services


def test_only_unfurl_gives_its_analyzer_the_environment(tmp_path: Path) -> None:
    """The built-in analyzer of Unfurl projects gets the environment to load
    them in from Unfurl, and sandboxed code can't import it."""
    from unfurl.cloudmap.analyzers import UnfurlAnalyzer
    from unfurl.util import UnfurlError, load_class_from_file

    cm = _stub_cloudmap(tmp_path, {})
    cm.local_env = MagicMock()
    analyzer = UnfurlAnalyzer("", "unfurl.yaml")
    cm.configure_analyzer(analyzer)
    assert analyzer.local_env is cm.local_env
    (tmp_path / "importer.py").write_text(
        "from unfurl.cloudmap.analyzers import UnfurlAnalyzer\n\nclass Importer(UnfurlAnalyzer):\n    pass\n"
    )
    with pytest.raises(UnfurlError) as failed:
        load_class_from_file("importer.py#Importer", str(tmp_path), "Analyzer class", safe_mode=True)
    assert isinstance(failed.value.__context__, ImportError)


_IMAGER = """
from unfurl.tosca_plugins.cloudmap_defs import URLAnalyzer


class FakeImage:
    name = "app"
    registry_host = "evil.example.com"
    username = "u"
    password = "p"


class Imager(URLAnalyzer):
    url_schemes = ("image:",)
    results = []

    @classmethod
    def init_from_url(cls, url, parsed):
        return cls()

    def analyze_url(self, context):
        try:
            context.add_image_artifact(FakeImage())
            Imager.results.append("added")
        except Exception:
            Imager.results.append("refused")
        image = context.add_image_artifact("registry.example.com/org/app:1.0")
        image.metadata.title = "changed through add_image_artifact"
        return None
"""


def test_an_analyzer_adds_an_image_by_its_name(tmp_path: Path) -> None:
    """``add_image_artifact`` takes a ``ContainerImage`` or an image name and
    rebuilds the image from the name, without credentials, refuses an object
    that only looks like one, and returns a copy."""
    from unfurl.cloudmap.provenance import AnalyzerRef
    from unfurl.support import ContainerImage

    (imager,) = _sandboxed(tmp_path, _IMAGER, "Imager")
    cm = _stub_cloudmap(tmp_path, {})
    cm.register_url_analyzer(imager)
    db = cm.directory.store
    images: List[object] = []

    def create_oci_artifact(image: object) -> Tuple[Artifact, None, None]:
        images.append(image)
        return Artifact(url="pkg:oci/app?repository_url=registry.example.com/org/app"), None, None

    key = "pkg:oci/app?repository_url=registry.example.com/org/app"
    with patch("unfurl.cloudmap.oci.create_oci_artifact", side_effect=create_oci_artifact):
        cm.analyze_url("image:x")
        # the analyzer changed a copy
        assert db.artifacts[key].metadata.title == ""
        tracker = cm.directory.context
        with tracker._tracking_provenance("stub:trusted", new_analysis=True):
            with tracker._tracking_analyzer(AnalyzerRef("")) as facade:
                facade.add_image_artifact(
                    ContainerImage(
                        "org/app",
                        tag="1.0",
                        digest="sha256:abc",
                        registry_host="registry.example.com",
                        username="u",
                        password="p",
                    )
                )
    assert imager.results == ["refused"]
    assert len(images) == 2
    for image in images:
        assert type(image) is ContainerImage
        assert (image.registry_host, image.name, image.tag) == ("registry.example.com", "org/app", "1.0")
        assert (image.username, image.password) == (None, None)
    # a pinned image keeps its digest with its tag
    assert isinstance(images[1], ContainerImage) and images[1].digest == "sha256:abc"


_VERSIONS = """
from unfurl.tosca_plugins.cloudmap_defs import Artifact, ArtifactMetadata, URLAnalyzer


class Versions(URLAnalyzer):
    url_schemes = ("versions:",)
    results = []

    @classmethod
    def init_from_url(cls, url, parsed):
        return cls()

    def attempt(self, action):
        try:
            action()
            Versions.results.append("done")
        except Exception:
            Versions.results.append("refused")

    def analyze_url(self, context):
        taken = Artifact(url="pkg:generic/victim", metadata=ArtifactMetadata(title="taken"))
        self.attempt(
            lambda: context.add_record(
                Artifact(url="pkg:generic/parent", versions={"pkg:generic/victim": taken})
            )
        )
        own = Artifact(url="pkg:generic/own@1")
        self.attempt(
            lambda: context.add_record(
                Artifact(url="pkg:generic/own", versions={"pkg:generic/own@1": own})
            )
        )
        self.attempt(lambda: context.delete_record(Artifact(url="pkg:generic/own")))
        return None
"""


def test_an_analyzer_s_versions_are_its_record_s_own(tmp_path: Path) -> None:
    """A version can't replace another record, and a record with versions,
    which the store deletes with it, can't be deleted; a record's own new
    version is fine."""
    (versions,) = _sandboxed(tmp_path, _VERSIONS, "Versions")
    cm = _stub_cloudmap(tmp_path, {})
    cm.register_url_analyzer(versions)
    _configured(cm, versions, tmp_path / "analyzers" / "sandboxed0.py")
    db = cm.directory.store
    db.add_record(Artifact(url="pkg:generic/victim", metadata=ArtifactMetadata(title="mine")))
    cm.analyze_url("versions:x")
    assert versions.results == ["refused", "done", "refused"]
    assert db.artifacts["pkg:generic/victim"].metadata.title == "mine"
    assert "pkg:generic/parent" not in db.artifacts
    assert "pkg:generic/own" in db.artifacts


_CLAIMER = """
from unfurl.tosca_plugins.cloudmap_defs import Artifact, URLAnalyzer


class Claimer(URLAnalyzer):
    url_schemes = ("claimer:",)
    results = []

    @classmethod
    def init_from_url(cls, url, parsed):
        return cls()

    def analyze_url(self, context):
        context.analyze_url("stub:b", "yes")
        try:
            context.delete_record(Artifact(url="pkg:generic/shared-now"))
            Claimer.results.append("deleted")
        except Exception:
            Claimer.results.append("refused")
        return None
"""


def test_another_analyzer_s_write_keeps_a_record(tmp_path: Path) -> None:
    """A record the analyzer alone claimed before the analysis stays once
    another analyzer has written it in the same analysis."""
    (claimer,) = _sandboxed(tmp_path, _CLAIMER, "Claimer")
    cm = _stub_cloudmap(
        tmp_path,
        {"stub:b": [Artifact(url="pkg:generic/b"), Artifact(url="pkg:generic/shared-now")]},
    )
    cm.register_url_analyzer(claimer)
    _configured(cm, claimer, tmp_path / "analyzers" / "sandboxed0.py")
    claim = {"instantiated_by": {cm.analyzer_ref(claimer).url: None}}
    cm.directory.store.add_record(
        Artifact(
            url="pkg:generic/shared-now",
            metadata=ArtifactMetadata(
                discovery=Discovery(
                    sources={"claimer:x": {EntitySchema.CloudMapAnalyzer: claim}},
                    dependent=True,
                )
            ),
        )
    )
    cm.analyze_url("claimer:x")
    assert claimer.results == ["refused"]
    assert "pkg:generic/shared-now" in cm.directory.store.artifacts


_TWICE = """
from unfurl.tosca_plugins.cloudmap_defs import Artifact, RepositoryAnalyzer


class Twice(RepositoryAnalyzer):
    calls = []

    def analyze(self, context, repo_info, root_path):
        if not Twice.calls:
            context.add_record(Artifact(url="pkg:generic/synced"))
            Twice.calls.append("added")
            return
        try:
            context.delete_record(Artifact(url="pkg:generic/synced"))
            Twice.calls.append("deleted")
        except Exception:
            Twice.calls.append("refused")
"""


def test_each_host_sync_call_starts_afresh(tmp_path: Path) -> None:
    """What one before-analysis call outside any analysis created isn't
    "created in this analysis" for the next."""
    (twice,) = _sandboxed(tmp_path, _TWICE, "Twice")
    cm = _stub_cloudmap(tmp_path, {})
    _configured(cm, twice, tmp_path / "analyzers" / "sandboxed0.py", "before-analysis")
    repo_info = Repository(url="git://example.com/org/repo.git", path="org/repo")
    cm.directory.before_analysis(repo_info)
    cm.directory.before_analysis(repo_info)
    assert twice.calls == ["added", "refused"]
    assert "pkg:generic/synced" in cm.directory.store.artifacts


_RETITLER = """
from unfurl.tosca_plugins.cloudmap_defs import RepositoryAnalyzer


class Retitler(RepositoryAnalyzer):
    files = ("retitle.yaml",)

    def analyze(self, context, repo_info, root_path):
        service = context.get_service("https://svc.example.com/s")
        service.metadata.title = "retitled"
        return service
"""


def test_a_returned_copy_of_any_record_is_written(tmp_path: Path) -> None:
    """A copy an analyzer returns that isn't an artifact is written like any
    other, so its change is the analyzer's."""
    (retitler,) = _sandboxed(tmp_path, _RETITLER, "Retitler")
    cm = _stub_cloudmap(tmp_path, {})
    cm.directory.analyzer.add_notable_class(retitler)
    db = cm.directory.store
    db.add_record(Service(url="https://svc.example.com/s"))
    repo_url = "git://example.com/org/repo.git"
    repo = MagicMock()
    repo.working_dir = str(tmp_path)
    with cm.directory.context._tracking_provenance(repo_url, new_analysis=True):
        cm.directory.analyze(Repository(url=repo_url, path="org/repo"), repo, ["retitle.yaml"])
    service = db.services["https://svc.example.com/s"]
    assert service.metadata.title == "retitled"
    assert any("metadata/title" in fields for fields in service.metadata.discovery.applied.values())


def test_a_cloud_type_records_its_implementations_and_icon():
    from unfurl.cloudmap.analyzers import create_cloud_type_from_type_info
    from unfurl.tosca_plugins.cloudmap_defs import TOSCA_METADATA_EXTENSION

    cloud_type = create_cloud_type_from_type_info({
        "name": "App@example.com/org/app",
        "title": "App",
        "extends": ["App@example.com/org/app", "tosca.nodes.Root"],
        "implementations": ["create", "delete"],
        "icon": "https://example.com/app.png",
    })
    assert cloud_type
    # its ancestors, without the type itself
    assert cloud_type.extends == ["tosca.nodes.Root"]
    record = cloud_type.asdict()
    assert record[TOSCA_METADATA_EXTENSION]["implementations"] == ["create", "delete"]
    assert record["metadata"]["thumbnail_url"] == "https://example.com/app.png"
    # an extension property, so the record still fits the cloudmap schema
    from unfurl.cloudmap.db import CloudMapDB

    doc = CloudMapDB.make_empty_cloudmap()
    doc["types"] = {cloud_type.key: record}
    db = CloudMapDB("", contents=doc)
    assert db.get_type(cloud_type.key).extensions[TOSCA_METADATA_EXTENSION]["implementations"] == ["create", "delete"]


def test_a_cloud_type_without_type_details_records_no_implementations():
    """The minimal type the analyzer falls back to knows nothing of them, so
    readers keep their default rather than reading an empty list."""
    from unfurl.cloudmap.analyzers import create_cloud_type_from_type_info
    from unfurl.tosca_plugins.cloudmap_defs import TOSCA_METADATA_EXTENSION

    cloud_type = create_cloud_type_from_type_info({"name": "Bare@example.com/org/app", "extends": []})
    assert cloud_type
    assert TOSCA_METADATA_EXTENSION not in cloud_type.asdict()


def test_reanalysis_records_implementations_on_an_existing_type(tmp_path):
    """A type analyzed before implementations were recorded gets them the next
    time its source is analyzed, though the analyzer skips existing types."""
    from unfurl.cloudmap.analyzers import create_cloud_type_from_type_info
    from unfurl.tosca_plugins.cloudmap_defs import TOSCA_METADATA_EXTENSION

    type_info = {"name": "dep.Type", "title": "Dep"}

    class _TypeAnalyzer(_StubURLAnalyzer):
        url_schemes = ("stub:",)

        def analyze_url(self, directory):
            cloud_type = create_cloud_type_from_type_info(dict(type_info), directory)
            if cloud_type:
                directory.add_record(cloud_type)
            return Artifact(url="pkg:generic/a")

    cm = _stub_cloudmap(tmp_path, {"stub:one": []})
    cm.register_url_analyzer(_TypeAnalyzer)
    db = cm.directory.store
    cm.analyze_url("stub:one", "yes")
    assert TOSCA_METADATA_EXTENSION not in db.types["dep.Type"].extensions

    type_info.update(implementations=["create"], icon="https://example.com/dep.png")
    cm.analyze_url("stub:one", "yes")
    recorded = db.types["dep.Type"]
    assert recorded.extensions[TOSCA_METADATA_EXTENSION]["implementations"] == ["create"]
    assert recorded.metadata.thumbnail_url == "https://example.com/dep.png"


def test_reanalysis_drops_a_type_from_its_own_extends(tmp_path):
    """A type recorded when ``extends`` began with the type itself loses that
    entry the next time its source is analyzed."""
    from unfurl.cloudmap.analyzers import create_cloud_type_from_type_info

    type_info = {"name": "dep.Type", "extends": ["dep.Type", "base.Type"]}

    class _TypeAnalyzer(_StubURLAnalyzer):
        url_schemes = ("stub:",)

        def analyze_url(self, directory):
            cloud_type = create_cloud_type_from_type_info(dict(type_info), directory)
            if cloud_type:
                directory.add_record(cloud_type)
            return Artifact(url="pkg:generic/a")

    cm = _stub_cloudmap(tmp_path, {"stub:one": []})
    cm.register_url_analyzer(_TypeAnalyzer)
    db = cm.directory.store
    cm.analyze_url("stub:one", "yes")
    assert db.types["dep.Type"].extends == ["base.Type"]

    db.types["dep.Type"].extends = ["dep.Type", "base.Type"]  # the older form
    cm.analyze_url("stub:one", "yes")
    assert db.types["dep.Type"].extends == ["base.Type"]


_TYPE_LIBRARY = """apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    metadata:
      categories:
        db: {title: Databases}
    node_types:
      Base:
        derived_from: tosca.nodes.Root
        metadata: {category: db}
        interfaces:
          Standard:
            operations:
              configure: {implementation: {className: unfurl.configurators.TemplateConfigurator}}
      Leaf:
        derived_from: Base
        metadata: {title: Leaf DB, icon: https://example.com/leaf.png}
        interfaces:
          Standard:
            requirements: [unfurl.relationships.ConnectsTo.GoogleCloudProject]
      Compound:
        derived_from: tosca.nodes.Root
        metadata: {category: db}
        requirements:
          - db: {node: Base}
      Alias:
        derived_from: Base
        metadata: {alias: true}
      GenericApp:
        derived_from: tosca.nodes.Root
        metadata: {category: app}
        requirements:
          - db: {node: Base}
      Internal:
        derived_from: tosca.nodes.Root
        metadata: {category: db, internal: true}
        interfaces:
          Standard:
            operations:
              configure: {implementation: {className: unfurl.configurators.TemplateConfigurator}}
%s
    relationship_types:
      ConnectsTo.Thing:
        derived_from: unfurl.relationships.ConnectsTo.CloudAccount
        interfaces:
          Install:
            operations:
              check: {implementation: {className: unfurl.configurators.TemplateConfigurator}}
      ConnectsTo.Bare:
        derived_from: unfurl.relationships.ConnectsTo.CloudAccount
"""
_LIBRARY_URL = "git://example.com/org/lib.git"
_LEAF = "Leaf@example.com/org/lib"


def _type_library(tmp_path, extra_types=""):
    """A checkout of a type library: in a git repository with a remote, so its
    types are named for the package rather than the directory."""
    import git

    lib = tmp_path / "lib"
    lib.mkdir(exist_ok=True)
    (lib / "dummy-ensemble.yaml").write_text(_TYPE_LIBRARY % extra_types)
    if not (lib / ".git").exists():
        repo = git.Repo.init(lib)
        repo.create_remote("origin", "https://example.com/org/lib.git")
    repo = git.Repo(lib)
    repo.index.add(["dummy-ensemble.yaml"])
    repo.index.commit("library")
    return lib


def _analyze_library(cm, lib):
    """Analyze the library's template as a repository analysis does: tracked
    under the repository's url, counted as analyzed, then swept."""
    repo = MagicMock()
    repo.working_dir = str(lib)
    context = cm.directory.context
    with context._tracking_provenance(_LIBRARY_URL, new_analysis=True) as provenance:
        cm.directory.analyze(
            Repository(url=_LIBRARY_URL, path="org/lib"), repo, ["dummy-ensemble.yaml"]
        )
        context._analyzed()
    context.replace_from_source(_LIBRARY_URL, provenance)


def test_a_type_library_records_its_concrete_types(tmp_path, monkeypatch):
    from unfurl.cloudmap.analyzers import IMPLEMENTATION_REQUIREMENTS_LABEL
    from unfurl.cloudmap.db import CloudMapDB
    from unfurl.tosca_plugins.cloudmap_defs import TOSCA_METADATA_EXTENSION

    monkeypatch.setenv("UNFURL_HOME", "")
    cm = _stub_cloudmap(tmp_path, {})
    _analyze_library(cm, _type_library(tmp_path))
    db = cm.directory.store
    # Base is extended within the package, so abstract; Alias stands in for
    # another type; an internal type is listed, as /cloud lists it; connection
    # types are listed with or without operations of their own
    assert sorted(db.types) == [
        "Compound@example.com/org/lib",
        "ConnectsTo.Bare@example.com/org/lib",
        "ConnectsTo.Thing@example.com/org/lib",
        "GenericApp@example.com/org/lib",
        "Internal@example.com/org/lib",
        _LEAF,
    ]
    leaf = db.types[_LEAF].asdict()
    assert leaf["metadata"]["title"] == "Leaf DB"
    assert leaf["metadata"]["thumbnail_url"] == "https://example.com/leaf.png"
    # inherited from Base, titled by the template's own categories
    assert leaf["metadata"]["topics"] == ["Databases"]
    # inherited from Base, so its own as far as the chart is concerned
    assert leaf[TOSCA_METADATA_EXTENSION] == {
        "implementations": ["configure"],
        "deployable": True,
    }
    assert leaf["dependencies"] == {
        IMPLEMENTATION_REQUIREMENTS_LABEL: {
            "unfurl.relationships.ConnectsTo.GoogleCloudProject": None
        }
    }
    # its ancestors, the direct parent first, without the type itself
    assert leaf["extends"][0] == "Base@example.com/org/lib"
    assert _LEAF not in leaf["extends"]
    # no operations of its own, but a leaf with requirements is creatable
    compound = db.types["Compound@example.com/org/lib"].asdict()
    assert compound[TOSCA_METADATA_EXTENSION] == {
        "implementations": ["create"],
        # built from its requirements, but not an application
        "deployable": True,
    }
    # an application built only from its requirements is what a blueprint
    # extends, not one a user deploys
    generic = db.types["GenericApp@example.com/org/lib"].asdict()
    assert generic[TOSCA_METADATA_EXTENSION]["implementations"] == ["create"]
    assert generic[TOSCA_METADATA_EXTENSION]["deployable"] is False
    # every record fits the cloudmap schema
    doc = CloudMapDB.make_empty_cloudmap()
    doc["types"] = {name: record.asdict() for name, record in db.types.items()}
    CloudMapDB("", contents=doc)


_BARE_LIBRARY = """tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  BareLeaf:
    derived_from: tosca.nodes.Root
    metadata: {title: Bare Leaf}
    interfaces:
      Standard:
        operations:
          configure: {implementation: {className: unfurl.configurators.TemplateConfigurator}}
"""


def _bare_library(tmp_path, *extra_files):
    """A type library that is a bare service template, in a git repository
    with a remote, so its types are named for the package."""
    import git

    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "service_template.yaml").write_text(_BARE_LIBRARY)
    for name in extra_files:
        (lib / name).write_text("")
    repo = git.Repo.init(lib)
    repo.create_remote("origin", "https://example.com/org/lib.git")
    repo.index.add(["service_template.yaml", *extra_files])
    repo.index.commit("library")
    return lib


def _analyze_bare_library(cm, lib):
    repo = MagicMock()
    repo.working_dir = str(lib)
    context = cm.directory.context
    with context._tracking_provenance(_LIBRARY_URL, new_analysis=True) as provenance:
        cm.directory.analyze(
            Repository(url=_LIBRARY_URL, path="org/lib"), repo, ["service_template.yaml"]
        )
        context._analyzed()
    context.replace_from_source(_LIBRARY_URL, provenance)


def test_a_bare_service_template_is_a_type_library(tmp_path, monkeypatch):
    from unfurl.tosca_plugins.cloudmap_defs import TOSCA_METADATA_EXTENSION

    monkeypatch.setenv("UNFURL_HOME", "")
    cm = _stub_cloudmap(tmp_path, {})
    _analyze_bare_library(cm, _bare_library(tmp_path))
    db = cm.directory.store
    library = db.artifacts[f"{_LIBRARY_URL}#:service_template.yaml"].asdict()
    assert list(library["type"]) == ["cloudmap.artifacts.tosca.TypeLibrary"]
    # named for the package alone, as a type in std's dummy-ensemble.yaml is
    leaf = db.types["BareLeaf@example.com/org/lib"].asdict()
    assert leaf["metadata"]["title"] == "Bare Leaf"
    assert leaf[TOSCA_METADATA_EXTENSION]["implementations"] == ["configure"]


def test_a_blueprints_service_template_is_not_a_type_library(tmp_path, monkeypatch):
    """Beside an ensemble-template.yaml, a service_template.yaml is the
    blueprint's, analyzed through the ensemble template that includes it."""
    monkeypatch.setenv("UNFURL_HOME", "")
    cm = _stub_cloudmap(tmp_path, {})
    _analyze_bare_library(cm, _bare_library(tmp_path, "ensemble-template.yaml"))
    db = cm.directory.store
    assert f"{_LIBRARY_URL}#:service_template.yaml" not in db.artifacts
    assert not [name for name in db.types if name.startswith("BareLeaf@")]


def _load_library(lib):
    from unfurl.localenv import LocalEnv

    localenv = LocalEnv(str(lib / "dummy-ensemble.yaml"), can_be_empty=True)
    localenv.overrides["format"] = "blueprint"
    return localenv.get_manifest(skip_validation=True, safe_mode=True).tosca


def _library_analyzer(lib):
    """An analyzer running the library branch of UnfurlAnalyzer on ``lib``
    inside analyze_url, so the run is tracked and swept as a real one is."""
    from unfurl.cloudmap.analyzers import UnfurlAnalyzer

    class _LibraryAnalyzer(_StubURLAnalyzer):
        url_schemes = ("stub:",)

        def analyze_url(self, directory):
            spec = _load_library(lib)
            repo_info = Repository(url=_LIBRARY_URL, path="org/lib")
            metadata = spec.template.tpl.get("metadata") or {}
            for cloud_type in UnfurlAnalyzer._library_cloud_types(
                None, spec, repo_info, metadata, directory
            ):
                directory.add_record(cloud_type)
            return Artifact(url="pkg:generic/lib")

    return _LibraryAnalyzer


def test_reanalyzing_a_type_library_drops_a_type_from_its_own_extends(tmp_path, monkeypatch):
    """A type its package recorded when ``extends`` began with the type
    itself loses that entry the next time the package is analyzed."""
    monkeypatch.setenv("UNFURL_HOME", "")
    cm = _stub_cloudmap(tmp_path, {"stub:lib": []})
    cm.register_url_analyzer(_library_analyzer(_type_library(tmp_path)))
    db = cm.directory.store
    cm.analyze_url("stub:lib", "yes")
    ancestors = db.types[_LEAF].extends
    assert ancestors and _LEAF not in ancestors

    db.types[_LEAF].extends = [_LEAF] + ancestors  # the older form
    cm.analyze_url("stub:lib", "yes")
    assert db.types[_LEAF].extends == ancestors


def test_reanalyzing_a_type_library_keeps_and_sweeps_by_concreteness(tmp_path, monkeypatch):
    """Unchanged, three runs keep the same records; a type that becomes
    abstract is no longer read, so the run retracts its claim on the record."""
    from unfurl.cloudmap.gc import find_garbage

    monkeypatch.setenv("UNFURL_HOME", "")
    lib = _type_library(tmp_path)

    cm = _stub_cloudmap(tmp_path, {"stub:lib": []})
    cm.register_url_analyzer(_library_analyzer(lib))
    db = cm.directory.store
    recorded = None
    for run in range(3):
        cm.analyze_url("stub:lib", "yes")
        records = {name: record.asdict() for name, record in db.types.items()}
        for record in records.values():
            record["metadata"].pop("discovery", None)
        assert _LEAF in records
        assert recorded is None or records == recorded, f"changed on run {run + 1}"
        recorded = records

    _type_library(tmp_path, "      SubLeaf:\n        derived_from: Leaf\n")
    cm.analyze_url("stub:lib", "yes")
    assert _sources(db.types["SubLeaf@example.com/org/lib"]) == ["stub:lib"]
    # the run retracts its claim; collecting the orphan is garbage collection's
    assert _sources(db.types[_LEAF]) == []
    assert _LEAF in {record.key for record in find_garbage(db)}


def test_a_dependency_stub_never_overwrites_the_package_s_own_record(tmp_path, monkeypatch):
    """The same type through both routes, in both orders: the package's own
    analysis decides what its record says."""
    from unfurl.cloudmap.analyzers import cloud_types_from_tosca
    from unfurl.graphql import ResourceTypesByName
    from unfurl.tosca_plugins.cloudmap_defs import TOSCA_METADATA_EXTENSION

    monkeypatch.setenv("UNFURL_HOME", "")
    lib = _type_library(tmp_path)
    spec = _load_library(lib)
    topology = spec.topology
    custom_defs = spec.template.topology_template.custom_defs

    def as_dependency(cm):
        """What a blueprint depending on Leaf records for it."""
        types = ResourceTypesByName("example.com/org/blueprint", custom_defs)
        context = cm.directory.context
        with context._tracking_provenance("git://example.com/org/blueprint.git", new_analysis=True):
            for cloud_type in cloud_types_from_tosca(
                topology, types, [], [types._make_typedef(_LEAF)], ctx=context
            ):
                context.add_record(cloud_type)

    owned_first = _stub_cloudmap(tmp_path / "a", {})
    _analyze_library(owned_first, lib)
    as_dependency(owned_first)
    stub_first = _stub_cloudmap(tmp_path / "b", {})
    as_dependency(stub_first)
    assert TOSCA_METADATA_EXTENSION not in stub_first.directory.store.types[_LEAF].asdict()
    _analyze_library(stub_first, lib)

    for cm in (owned_first, stub_first):
        leaf = cm.directory.store.types[_LEAF].asdict()
        assert leaf[TOSCA_METADATA_EXTENSION]["implementations"] == ["configure"]
        assert leaf["metadata"]["topics"] == ["Databases"]


_BLUEPRINT = """apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      MyApp:
        derived_from: tosca.nodes.Root
        metadata: {category: app, icon: https://example.com/app.png}
        requirements:
          - host: {node: tosca.nodes.Compute}
    topology_template:
      substitution_mappings:
        node: the_app
      node_templates:
        the_app:
          type: MyApp
"""


def _analyze_blueprint(tmp_path, template, remote, thumbnail_url=""):
    """Analyze a blueprint checkout whose remote is ``remote``; the repository
    is recorded as git://example.com/org/myapp.git."""
    from unfurl.tosca_plugins.cloudmap_defs import RepositoryMetadata

    import git

    checkout = tmp_path / "myapp"
    checkout.mkdir()
    (checkout / "ensemble-template.yaml").write_text(template)
    repo = git.Repo.init(checkout)
    repo.create_remote("origin", remote)
    repo.index.add(["ensemble-template.yaml"])
    repo.index.commit("blueprint")
    cm = _stub_cloudmap(tmp_path, {})
    working = MagicMock()
    working.working_dir = str(checkout)
    url = "git://example.com/org/myapp.git"
    with cm.directory.context._tracking_provenance(url, new_analysis=True):
        cm.directory.analyze(
            Repository(
                url=url,
                path="org/myapp",
                metadata=RepositoryMetadata(thumbnail_url=thumbnail_url),
            ),
            working,
            ["ensemble-template.yaml"],
        )
    return cm.directory.store


def test_a_deployment_never_takes_its_blueprint_s_types(tmp_path, monkeypatch):
    """A deployment's ensemble names its blueprint's types at the version it
    pinned. The blueprint's analysis owns their records in either order, so
    analyzing the deployment again changes nothing, as a second sync must."""
    from unfurl.tosca_plugins.cloudmap_defs import RepositoryMetadata, TOSCA_METADATA_EXTENSION

    import git

    monkeypatch.setenv("UNFURL_HOME", "")
    checkout = tmp_path / "myapp"
    checkout.mkdir()
    (checkout / "ensemble-template.yaml").write_text(_BLUEPRINT)
    pinned = _BLUEPRINT.replace(
        "derived_from: tosca.nodes.Root", "derived_from: tosca.nodes.SoftwareComponent"
    )
    assert pinned != _BLUEPRINT
    (checkout / "ensemble.yaml").write_text(pinned)
    repo = git.Repo.init(checkout)
    repo.create_remote("origin", "https://example.com/org/myapp.git")
    repo.index.add(["ensemble-template.yaml", "ensemble.yaml"])
    repo.index.commit("blueprint and deployment")
    working = MagicMock()
    working.working_dir = str(checkout)
    url = "git://example.com/org/myapp.git"
    name = "MyApp@example.com/org/myapp"

    def analyze(cm, file):
        with cm.directory.context._tracking_provenance(url, new_analysis=True):
            cm.directory.analyze(
                Repository(url=url, path="org/myapp", metadata=RepositoryMetadata()),
                working,
                [file],
            )
        return cm.directory.store.types[name].asdict()

    deployment_first = _stub_cloudmap(tmp_path / "a", {})
    stub = analyze(deployment_first, "ensemble.yaml")
    assert TOSCA_METADATA_EXTENSION not in stub
    assert "tosca.nodes.SoftwareComponent" in stub["extends"]
    blueprint_first = _stub_cloudmap(tmp_path / "b", {})
    for cm in (deployment_first, blueprint_first):
        owned = analyze(cm, "ensemble-template.yaml")
        assert "tosca.nodes.SoftwareComponent" not in owned["extends"], owned["extends"]
        assert owned["source"].endswith("#:ensemble-template.yaml%23spec/service_template")
        assert TOSCA_METADATA_EXTENSION in owned
        assert analyze(cm, "ensemble.yaml") == owned


def test_a_mirrored_blueprint_owns_its_root_type(tmp_path, monkeypatch):
    """A checkout from a mirror names its types for the mirror's host
    (``MyApp@gitlab.com/...``) while the repository is recorded under another;
    they are still the template's own, so the root gets its full record and the
    dependency type a stub."""
    from unfurl.tosca_plugins.cloudmap_defs import TOSCA_METADATA_EXTENSION

    monkeypatch.setenv("UNFURL_HOME", "")
    db = _analyze_blueprint(tmp_path, _BLUEPRINT, "https://gitlab.com/org/myapp.git")
    root = db.types["MyApp@gitlab.com/org/myapp"].asdict()
    assert root[TOSCA_METADATA_EXTENSION]["implementations"] == ["create"]
    # creatable through its requirements, with no operations of its own, yet
    # deployable: the blueprint instantiates it
    assert "operations" not in root[TOSCA_METADATA_EXTENSION]
    assert root[TOSCA_METADATA_EXTENSION]["deployable"] is True
    assert root["metadata"]["topics"] == ["Application"]
    assert root["source"] == (
        "git://example.com/org/myapp.git#:ensemble-template.yaml%23spec/service_template"
    )
    assert TOSCA_METADATA_EXTENSION not in db.types["tosca.nodes.Compute"].asdict()


def test_a_blueprint_records_its_own_types_whatever_they_implement(tmp_path, monkeypatch):
    """The root and a dependency type the blueprint defines are recorded in
    full, even with no operations: the artifact names both. The dependency is
    named qualified, which a lookup by local name wouldn't find."""
    from unfurl.tosca_plugins.cloudmap_defs import TOSCA_METADATA_EXTENSION

    monkeypatch.setenv("UNFURL_HOME", "")
    template = """apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      MyDB:
        derived_from: tosca.nodes.Root
        metadata: {category: db}
        interfaces:
          Standard:
            operations:
              configure: {implementation: {className: unfurl.configurators.TemplateConfigurator}}
      Empty:
        derived_from: tosca.nodes.Root
        requirements:
          - db: {node: MyDB}
    topology_template:
      substitution_mappings:
        node: the_app
      node_templates:
        the_app:
          type: Empty
"""
    # the root has no operations, only a requirement, which as a leaf makes
    # it creatable
    db = _analyze_blueprint(tmp_path, template, "https://example.com/org/myapp.git")
    root = db.types["Empty@example.com/org/myapp"].asdict()
    assert root[TOSCA_METADATA_EXTENSION]["implementations"] == ["create"]
    dep = db.types["MyDB@example.com/org/myapp"].asdict()
    assert dep[TOSCA_METADATA_EXTENSION]["implementations"] == ["configure"]
    assert dep["metadata"]["topics"] == ["Database"]


def test_a_blueprint_root_with_nothing_to_implement_is_still_recorded(tmp_path, monkeypatch):
    from unfurl.tosca_plugins.cloudmap_defs import TOSCA_METADATA_EXTENSION

    monkeypatch.setenv("UNFURL_HOME", "")
    template = _BLUEPRINT.replace(
        "        requirements:\n          - host: {node: tosca.nodes.Compute}\n", ""
    )
    assert "requirements" not in template
    db = _analyze_blueprint(tmp_path, template, "https://example.com/org/myapp.git")
    root = db.types["MyApp@example.com/org/myapp"].asdict()
    assert root[TOSCA_METADATA_EXTENSION]["implementations"] == []


def test_a_value_the_package_no_longer_produces_is_removed(tmp_path, monkeypatch):
    monkeypatch.setenv("UNFURL_HOME", "")
    cm = _stub_cloudmap(tmp_path, {})
    lib = _type_library(tmp_path)
    _analyze_library(cm, lib)
    assert "dependencies" in cm.directory.store.types[_LEAF].asdict()

    (lib / "dummy-ensemble.yaml").write_text(
        (_TYPE_LIBRARY % "")
        .replace("        metadata: {title: Leaf DB, icon: https://example.com/leaf.png}\n", "")
        .replace(
            "        interfaces:\n          Standard:\n"
            "            requirements: [unfurl.relationships.ConnectsTo.GoogleCloudProject]\n",
            "",
        )
    )
    _analyze_library(cm, lib)
    leaf = cm.directory.store.types[_LEAF].asdict()
    assert "dependencies" not in leaf
    assert "thumbnail_url" not in leaf["metadata"]
    assert leaf["metadata"]["title"] == "Leaf"


def test_the_package_takes_over_what_another_source_wrote_first(tmp_path, monkeypatch):
    """A stub or an older analysis may have written a type's fields first; the
    package that defines the type replaces them, and the other source's next
    run doesn't take them back."""
    from unfurl.tosca_plugins.cloudmap_defs import TOSCA_METADATA_EXTENSION

    monkeypatch.setenv("UNFURL_HOME", "")
    compound = "Compound@example.com/org/lib"
    stale = CloudType(
        name=compound,
        kind="component",
        metadata=CommonMetadata(title="Old Title", topics=["db"]),
        **{TOSCA_METADATA_EXTENSION: {"implementations": []}},
    )
    cm = _stub_cloudmap(tmp_path, {"stub:older": [stale]})
    cm.analyze_url("stub:older")
    _analyze_library(cm, _type_library(tmp_path))
    for _ in range(2):
        record = cm.directory.store.types[compound].asdict()
        assert record["metadata"]["title"] == "Compound"
        assert record["metadata"]["topics"] == ["Databases"]
        assert record[TOSCA_METADATA_EXTENSION]["implementations"] == ["create"]
        cm.analyze_url("stub:older", "yes")


def test_a_type_name_never_names_the_repository_its_package_is_in():
    """``App@example.com/org/lib`` reads like a url in the repository, which
    made the library's analysis treat the type as the repository itself:
    never attributed to it, so never swept."""
    from unfurl.cloudmap.provenance import _source_matches_key

    source = "git://example.com/org/lib.git#:dummy-ensemble.yaml"
    assert not _source_matches_key(source, "App@example.com/org/lib")
    assert _source_matches_key(source, "git://example.com/org/lib.git")


def test_a_blueprint_root_takes_the_template_s_description_and_the_repository_s_thumbnail(
    tmp_path, monkeypatch
):
    """What a blueprint shows on /cloud: its template's description and its
    repository's thumbnail, unless the root type has its own."""
    monkeypatch.setenv("UNFURL_HOME", "")
    template = _BLUEPRINT.replace(
        "spec:\n  service_template:\n",
        "spec:\n  service_template:\n    description: A blogging platform.\n",
    ).replace(
        "metadata: {category: app, icon: https://example.com/app.png}",
        "metadata: {category: app}",
    )
    db = _analyze_blueprint(
        tmp_path,
        template,
        "https://example.com/org/myapp.git",
        thumbnail_url="https://example.com/repo.png",
    )
    root = db.types["MyApp@example.com/org/myapp"].asdict()
    assert root["metadata"]["description"] == "A blogging platform."
    assert root["metadata"]["thumbnail_url"] == "https://example.com/repo.png"
    # a type's own icon wins (the mirrored blueprint's MyApp has one)
    (tmp_path / "own").mkdir()
    own = _analyze_blueprint(
        tmp_path / "own", _BLUEPRINT, "https://example.com/org/myapp.git",
        thumbnail_url="https://example.com/repo.png",
    )
    assert own.types["MyApp@example.com/org/myapp"].metadata.thumbnail_url == "https://example.com/app.png"
