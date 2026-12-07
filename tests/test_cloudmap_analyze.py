"""Analyzing repositories and their checkouts for a cloudmap."""

import logging
import base64
import os
from pathlib import Path
from typing import Dict, List, Tuple
import pytest
import git
from unfurl.tosca_plugins.cloudmap_defs import (
    Artifact,
    ArtifactMetadata,
    Discovery,
    Repository,
    RepositoryMetadata,
    applied_pointer,
)
from unfurl.logs import getLogger
from unittest.mock import Mock, patch
from unfurl.cloudmap.analyzers import ContainerBuilderAnalyzer, GitLabPipelineAnalyzer
from unfurl.cloudmap.provenance import (
    UNFURL_REPOSITORY,
    ProvenanceTrackingContext,
    _applied,
    analyzer_ref,
)
from unfurl.cloudmap import (
    CloudMap,
    CloudMapDB,
)

from tests.cloudmap_utils import (
    MemoryStore,
)


def test_what_counts_as_analyzed() -> None:
    """The urls an analysis analyzed, and its own url when it names the same
    revision and file; a sweep runs for a url that is, or is within, one of
    them."""
    context = ProvenanceTrackingContext(
        CloudMapDB("", contents=CloudMapDB.make_empty_cloudmap())
    )
    repo, sent = "git://e.com/r.git", "git://sent.example.com/r.git"
    with context._tracking_provenance(repo + "#feature", new_analysis=True) as provenance:
        context._analyzed(repo)  # the default branch
    assert provenance.analyzed == {repo}
    with context._tracking_provenance(sent, new_analysis=True) as provenance:
        context._analyzed(repo)  # a host's canonical url for it
    assert provenance.analyzed == {repo, sent}
    with context._tracking_provenance(repo, new_analysis=True) as provenance:
        context._analyzed(repo + "#:a.txt")  # one file of it
    assert provenance.analyzed == {repo + "#:a.txt"}
    with context._tracking_provenance("pkg:generic/x", new_analysis=True) as provenance:
        context._analyzed()
    assert provenance.analyzed == {"pkg:generic/x"}


def test_nested_analyses_fail_together():
    """An analyzer running when a nested analysis's analyzer raises fails
    with it."""
    from unfurl.cloudmap.provenance import AnalyzerRef

    context = ProvenanceTrackingContext(
        CloudMapDB("", contents=CloudMapDB.make_empty_cloudmap())
    )
    outer = AnalyzerRef("git://e.com/a.git#v1:a.py#A")
    nested = AnalyzerRef("git://e.com/n.git#v1:n.py#N")
    with context._tracking_provenance("stub:outer", new_analysis=True) as provenance:
        with context._tracking_analyzer(outer):
            with context._tracking_provenance("stub:nested", new_analysis=True):
                with context._tracking_analyzer(nested):
                    pass
                context._mark_failed(nested)
    assert provenance.failed == {outer.identity, nested.identity}
    assert provenance.errors == 0

    # a nested step with no analyzer of its own fails the outer analyzer only
    with context._tracking_provenance("stub:outer", new_analysis=True) as provenance:
        with context._tracking_analyzer(outer):
            with context._tracking_provenance("stub:nested", new_analysis=True):
                context._mark_failed()
    assert (provenance.failed, provenance.errors) == ({outer.identity}, 0)
    # with no analyzer running, the whole analysis
    with context._tracking_provenance("stub:outer", new_analysis=True) as provenance:
        context._mark_failed()
    assert (provenance.failed, provenance.errors) == (set(), 1)


def test_analyze_endpoint_url_guard():
    from unfurl.server.cloudmap import _analyzable_url

    assert _analyzable_url("https://example.com/app") == "https://example.com/app"
    assert _analyzable_url("git://example.com/repo.git") == "git://example.com/repo.git"
    # a bare name is a container image, never a local path
    assert _analyzable_url("/etc").startswith("pkg:oci/")
    assert _analyzable_url("library/nginx").startswith("pkg:oci/nginx")
    for url in ("file:///etc", "git-local://abc:/x", "git+file:///srv/repo"):
        assert _analyzable_url(url) is None, url


def test_analyze_endpoint_changed_sections():
    from unfurl.server.cloudmap import _changed_sections

    before = {"services": {"a": {"x": 1}, "b": {"x": 2}}, "types": {"T": {}}}
    after = {"services": {"a": {"x": 1}, "b": {"x": 3}, "c": {}}, "types": {}}
    assert _changed_sections(before, after) == {
        "services": {"b": {"x": 3}, "c": {}},
        "types": {"T": {"unfurl.server.deleted": True}},
    }


def test_post_cloudmap_merge_directive():
    from unfurl.server.cloudmap import _merge_deletes, _merge_record, _without_field

    assert _merge_deletes(True) == []
    assert _merge_deletes({"delete": ["moved_to", "/metadata/description"]}) == [
        ["moved_to"],
        ["metadata", "description"],
    ]
    for bad in ("yes", {"strategy": "replace"}, {"delete": "x"}, {"delete": ["a//b"]}):
        with pytest.raises(ValueError):
            _merge_deletes(bad)

    existing = {"path": "p", "moved_to": "git://x", "metadata": {"description": "d", "title": "t"}}
    merged = _merge_record(existing, {"status": "active"})
    for tokens in _merge_deletes({"delete": ["moved_to", "/metadata/description"]}):
        merged = _without_field(merged, tokens)
    assert merged == {"path": "p", "status": "active", "metadata": {"title": "t"}}
    # the existing record is left as it was
    assert existing["metadata"] == {"description": "d", "title": "t"}


def test_analyze_endpoint_clone_root():
    from unfurl.server.cloudmap import _analysis_clone_root
    from unfurl.server.serve import app

    configured = Mock()
    configured.project.projectRoot = "/projects/p"
    configured.get_context.return_value = {
        "cloudmaps": {
            "repositories": {
                "cloudmap": {"url": "https://example.com/cloudmap.git", "clone_root": "repos"}
            }
        }
    }
    unconfigured = Mock()
    unconfigured.get_context.return_value = {
        "cloudmaps": {"repositories": {"cloudmap": {"url": "https://example.com/cloudmap.git"}}}
    }
    with app.app_context(), patch.dict(app.config, UNFURL_CLONE_ROOT="/srv/clones"):
        # relative to the project's root, as from_name resolves it
        assert _analysis_clone_root(configured) == "/projects/p/repos"
        assert _analysis_clone_root(unconfigured) == "/srv/clones"
        assert _analysis_clone_root(None) == "/srv/clones"


class _Writes:
    """A repository analyzer that adds the artifacts ``produces`` names for its
    file, titled with the file, looks up those ``reads`` names, then raises if
    ``fails``."""

    produces: Dict[str, List[str]] = {}
    reads: List[str] = []
    fails = False

    @classmethod
    def set(cls, produces: Dict[str, List[str]], reads: List[str] = [], fails: bool = False) -> None:
        cls.produces, cls.reads, cls.fails = produces, reads, fails


def _writing_analyzer(name: str, file: str) -> type:
    from unfurl.tosca_plugins.cloudmap_defs import RepositoryAnalyzer

    def analyze(self, context, repo_info, root_path):
        for url in type(self).produces.get(self.path, ()):
            context.add_record(
                Artifact(url=url, metadata=ArtifactMetadata(title=self.path))
            )
        for url in type(self).reads:
            context.get_artifact(url)
        if type(self).fails:
            raise RuntimeError("boom")
        return None

    return type(name, (_Writes, RepositoryAnalyzer), {"files": (file,), "analyze": analyze})


_A = _writing_analyzer("_A", "a.txt")


_B = _writing_analyzer("_B", "b.txt")


class TestAnalyzeCheckout:
    """``CloudMap.analyze_checkout`` analyzes a checkout as it is."""

    @pytest.fixture(autouse=True)
    def _memory_store(self, memory_store: MemoryStore) -> None:
        self.memory_store = memory_store

    URL = "git://unfurl.cloud/group/project.git"

    def _checkout(self, tmp_path):
        repo = git.Repo.init(tmp_path / "project", initial_branch="main")
        repo.create_remote("origin", "https://unfurl.cloud/group/project.git")
        (tmp_path / "project" / "Dockerfile").write_text("FROM scratch\n")
        (tmp_path / "project" / ".gitlab-ci.yml").write_text("{}\n")
        repo.index.add(["Dockerfile", ".gitlab-ci.yml"])
        repo.index.commit("initial")
        return repo

    def _analyze(self, db, repo, branch, paths, analyzers=(), skip_analysis=False):
        from unfurl.repo import GitRepo

        cloud_map = CloudMap(None, "", db=db, skip_analysis=skip_analysis)
        for cls in analyzers:
            cloud_map.directory.analyzer.add_notable_class(cls)
        return cloud_map.analyze_checkout(self.URL, GitRepo(repo), branch, paths)

    def _checkout_ab(self, tmp_path):
        repo = git.Repo.init(tmp_path / "ab", initial_branch="main")
        repo.create_remote("origin", "https://unfurl.cloud/group/project.git")
        for name in ("a.txt", "b.txt"):
            (tmp_path / "ab" / name).write_text(name)
        repo.index.add(["a.txt", "b.txt"])
        repo.index.commit("initial")
        return repo

    def _title(self, db, url: str) -> str:
        record = db.get_artifact(url)
        assert record
        return record.metadata.title

    def _applied(self, db, url: str) -> Dict[str, List[str]]:
        """What each analysis of the artifact ``url`` applied, by analyzer."""
        record = db.get_artifact(url)
        assert record
        return {
            analyzer: [applied_pointer(i) for i in items]
            for analyzer, items in _applied(record.asdict()).items()
        }

    def _dump(self, db) -> Dict[Tuple[str, str], dict]:
        from unfurl.cloudmap.provenance import record_identity

        return {record_identity(r): r.asdict() for r in db.records()}

    def test_reanalyzing_unchanged_files_changes_nothing(self, tmp_path):
        db = self._db()
        repo = self._checkout(tmp_path)
        self._analyze(db, repo, "main", [])
        first = self._dump(db)
        self._analyze(db, repo, "main", [])
        assert self._dump(db) == first
        self._analyze(db, repo, "main", ["Dockerfile"])
        assert self._dump(db) == first

    def test_each_analyzer_s_writes_are_its_analysis(self, tmp_path):
        """A record a repository's file analyzer writes is that analyzer's
        analysis; one it no longer writes, or that a failed analyzer didn't
        write, keeps what it applied."""
        db = self._db()
        repo = self._checkout_ab(tmp_path)
        _A.set({"a.txt": ["pkg:generic/ra"]})
        _B.set({"b.txt": ["pkg:generic/rb"]})
        self._analyze(db, repo, "main", [], (_A, _B))
        cloud_map = CloudMap(None, "", db=db)
        b = cloud_map.analyzer_ref(_B).key
        assert self._applied(db, "pkg:generic/rb") == {b: ["metadata/title"]}
        assert set(self._applied(db, "pkg:generic/ra")) == {cloud_map.analyzer_ref(_A).key}
        _A.set({})
        _B.set({}, fails=True)
        self._analyze(db, repo, "main", [], (_A, _B))
        assert self._title(db, "pkg:generic/ra") == "a.txt"
        assert self._applied(db, "pkg:generic/rb") == {b: ["metadata/title"]}

    def _db(self):
        db = self.memory_store({})
        db.add_record(Repository(url=self.URL, path="group/project", default_branch="main"))
        return db

    def test_new_file_analyzes_the_whole_repository(self, tmp_path):
        db = self._db()
        record = self._analyze(db, self._checkout(tmp_path), "main", ["Dockerfile"])
        assert record is not None
        assert db.get_artifact(f"{self.URL}#:Dockerfile")
        assert db.get_artifact(f"{self.URL}#:.gitlab-ci.yml")
        assert {key for _, key in record.contains} == {"Dockerfile", ".gitlab-ci.yml"}

    def test_known_files_are_reanalyzed_alone(self, tmp_path):
        db = self._db()
        repo = self._checkout(tmp_path)
        self._analyze(db, repo, "main", [])
        ci = db.get_artifact(f"{self.URL}#:.gitlab-ci.yml")
        assert ci
        db.delete_record(ci)
        record = self._analyze(db, repo, "main", ["Dockerfile"])
        assert db.get_artifact(f"{self.URL}#:Dockerfile")
        # the whole repository wasn't re-analyzed
        assert db.get_artifact(f"{self.URL}#:.gitlab-ci.yml") is None
        # and the other files' entries are left in contains
        assert record and ("", ".gitlab-ci.yml") in record.contains
        # a path that isn't an artifact yet: the whole repository is
        (tmp_path / "project" / "notes.txt").write_text("x")
        self._analyze(db, repo, "main", ["Dockerfile", "notes.txt"])
        assert db.get_artifact(f"{self.URL}#:.gitlab-ci.yml")

    def test_what_an_analysis_produced_is_its_analyzer_s(self, tmp_path):
        db = self._db()
        repo = self._checkout(tmp_path)
        self._analyze(db, repo, "main", [])
        builder = analyzer_ref(ContainerBuilderAnalyzer).key
        pipeline = analyzer_ref(GitLabPipelineAnalyzer).key
        assert set(self._applied(db, f"{self.URL}#:Dockerfile")) == {builder}
        assert set(self._applied(db, f"{self.URL}#:.gitlab-ci.yml")) == {pipeline}
        # Unfurl writes the repository's `contains`
        record = db.get_repository(self.URL)
        assert record
        assert {
            applied_pointer(i).split("/")[1]
            for i in _applied(record.asdict())[UNFURL_REPOSITORY]
            if applied_pointer(i).startswith("contains/")
        } == {"Dockerfile", ".gitlab-ci.yml"}

    def test_the_analyzed_repository_is_unmarked(self, tmp_path):
        # created by another analysis, which marked it
        db = self.memory_store({})
        db.add_record(
            Repository(
                url=self.URL,
                path="group/project",
                default_branch="main",
                metadata=RepositoryMetadata(discovery=Discovery(dependent=True)),
            )
        )
        record = self._analyze(db, self._checkout(tmp_path), "main", [])
        assert record and record.metadata.discovery
        assert not record.metadata.discovery.dependent

    def test_an_analysis_stamps_only_what_it_changes(self, tmp_path, monkeypatch):
        from unfurl.cloudmap import provenance
        from unfurl.tosca_plugins.cloudmap_defs import RepositoryAnalyzer

        class Describes(RepositoryAnalyzer):
            files = ("a.txt",)

            def analyze(self, context, repo_info, root_path):
                text = (Path(root_path) / self.path).read_text()
                context.add_record(
                    Artifact(
                        url="pkg:generic/ra",
                        metadata=ArtifactMetadata(description=text),
                    )
                )
                return None

        db = self._db()
        repo = self._checkout_ab(tmp_path)

        def stamps(url: str) -> Tuple[str, Dict[str, str]]:
            record = db.get_artifact(url)
            assert record and record.metadata.discovery
            discovery = record.metadata.discovery
            return discovery.last_changed, {
                analyzer: entry.last_changed
                for analyzer, entry in discovery.sources.items()
            }

        def both(time: str) -> Tuple[str, Dict[str, str]]:
            return time, {analyzer_ref(Describes).key: time}

        monkeypatch.setattr(provenance, "_now", lambda: "2026-01-01T00:00:00Z")
        self._analyze(db, repo, "main", [], (Describes,))
        assert stamps("pkg:generic/ra") == both("2026-01-01T00:00:00Z")

        monkeypatch.setattr(provenance, "_now", lambda: "2026-02-01T00:00:00Z")
        self._analyze(db, repo, "main", [], (Describes,))
        assert stamps("pkg:generic/ra") == both("2026-01-01T00:00:00Z")

        (tmp_path / "ab" / "a.txt").write_text("changed")
        repo.index.add(["a.txt"])
        repo.index.commit("change")
        self._analyze(db, repo, "main", [], (Describes,))
        assert stamps("pkg:generic/ra") == both("2026-02-01T00:00:00Z")

    def test_a_change_an_analysis_undoes_isn_t_stamped(self, tmp_path, monkeypatch):
        from unfurl.cloudmap import provenance
        from unfurl.tosca_plugins.cloudmap_defs import RepositoryAnalyzer

        class Flaps(RepositoryAnalyzer):
            files = ("a.txt",)

            def analyze(self, context, repo_info, root_path):
                for text in ("interim", "a.txt"):
                    context.add_record(
                        Artifact(
                            url="pkg:generic/ra",
                            metadata=ArtifactMetadata(description=text),
                        )
                    )
                return None

        db = self._db()
        repo = self._checkout_ab(tmp_path)
        monkeypatch.setattr(provenance, "_now", lambda: "2026-01-01T00:00:00Z")
        self._analyze(db, repo, "main", [], (Flaps,))
        first = db.get_artifact("pkg:generic/ra")
        assert first and first.metadata.discovery
        assert first.metadata.discovery.last_changed == "2026-01-01T00:00:00Z"
        stamped = first.asdict()

        monkeypatch.setattr(provenance, "_now", lambda: "2026-02-01T00:00:00Z")
        self._analyze(db, repo, "main", [], (Flaps,))
        again = db.get_artifact("pkg:generic/ra")
        assert again and again.asdict() == stamped

    def test_a_mirror_s_artifacts_are_keyed_by_what_it_mirrors(self, tmp_path):
        upstream = "git://github.com/group/project.git"
        db = self.memory_store({})
        db.add_record(
            Repository(
                url=self.URL,
                path="group/project",
                default_branch="main",
                mirror_of="https://github.com/group/project.git",
            )
        )
        record = self._analyze(db, self._checkout(tmp_path), "main", [])
        assert db.get_artifact(f"{upstream}#:Dockerfile")
        assert db.get_artifact(f"{self.URL}#:Dockerfile") is None
        assert record and record.contains_artifact_url("Dockerfile") == (
            f"{upstream}#:Dockerfile"
        )
        # its analyzer's analysis
        assert set(self._applied(db, f"{upstream}#:Dockerfile")) == {
            analyzer_ref(ContainerBuilderAnalyzer).key
        }

    def test_a_mirror_leaves_what_it_mirrors_to_its_own_analysis(self, tmp_path):
        upstream = "git://github.com/group/project.git"
        artifact = Artifact(
            url=f"{upstream}#:Dockerfile",
            metadata=ArtifactMetadata(description="from the upstream"),
        )
        db = self.memory_store({})
        db.add_record(
            Repository(
                url=upstream,
                path="group/project",
                default_branch="main",
                contains={"Dockerfile": None},
            )
        )
        db.add_record(artifact)
        db.add_record(
            Repository(
                url=self.URL,
                path="group/project",
                default_branch="main",
                mirror_of=upstream,
            )
        )
        before = self._dump(db)
        record = self._analyze(db, self._checkout(tmp_path), "main", [])
        assert record and {key for _, key in record.contains} == {"Dockerfile"}
        after = self._dump(db)
        # only the mirror's record changes
        after.pop(("Repository", self.URL))
        before.pop(("Repository", self.URL))
        assert after == before

    def test_a_mirror_stands_in_for_what_it_mirrors_until_that_is_analyzed(
        self, tmp_path
    ):
        upstream = "git://github.com/group/project.git"
        db = self.memory_store({})
        db.add_record(Repository(url=upstream, path="group/project"))
        db.add_record(
            Repository(
                url=self.URL,
                path="group/project",
                default_branch="main",
                mirror_of=upstream,
            )
        )
        self._analyze(db, self._checkout(tmp_path), "main", [])
        assert db.get_artifact(f"{upstream}#:Dockerfile")

    def test_other_branches_are_qualified(self, tmp_path):
        db = self._db()
        repo = self._checkout(tmp_path)
        self._analyze(db, repo, "main", [])
        repo.git.checkout("-b", "feature")
        record = self._analyze(db, repo, "feature", ["Dockerfile"])
        assert record is not None
        assert db.get_artifact(f"{self.URL}#feature:Dockerfile")
        assert {key for _, key in record.contains} == {
            "Dockerfile",
            ".gitlab-ci.yml",
            "#feature:Dockerfile",
            "#feature:.gitlab-ci.yml",
        }
        assert record.revision == ""
        assert record.contains_artifact_url("#feature:Dockerfile") == (
            f"{self.URL}#feature:Dockerfile"
        )


_CREDENTIALS = {"X-Git-Credentials": base64.b64encode(b"user:s3cret").decode()}


def _server_config(clones: Path) -> Dict[str, str]:
    return dict(UNFURL_CLONE_ROOT=str(clones), UNFURL_CLOUD_SERVER="https://unfurl.cloud")


def test_analyze_endpoint_repo_locator(tmp_path):
    from werkzeug.exceptions import HTTPException

    from unfurl.server.cloudmap import _analysis_repo_locator
    from unfurl.server.serve import app

    clones, other = tmp_path / "clones", tmp_path / "other"
    (other / "example.com").mkdir(parents=True)
    (other / "example.com" / "link").symlink_to(tmp_path)
    # a host's directory that leads into the server's checkouts
    (clones / "private/group").mkdir(parents=True)
    (clones / "evil.example").symlink_to(clones / "private/group")
    with app.test_request_context(), patch.dict(app.config, _server_config(clones)):
        locate = _analysis_repo_locator(str(other))
        # the server's own checkout of a project on the unfurl cloud server
        assert locate("git://unfurl.cloud/group/project.git", "main", False) == str(
            clones / "public/group/project/main"
        )
        # anything else by host and path
        assert locate("git://github.com/owner/repo.git", "main", True) == str(
            other / "github.com/owner/repo"
        )
        for url in (
            "git://github.com/../private/group/project/main.git",
            "git://github.com/owner//repo.git",
            "git://../private/group/project/main.git",
            "git:///group/project.git",
            "git://example.com/link/elsewhere/repo.git",
            "git://github.com/owner/re\0po.git",
            "git://unfurl.cloud/.git",
            # nor a clone into the server's checkouts
            "git://unfurl.cloud/group/project.git#clone",
        ):
            with pytest.raises(HTTPException):
                locate(url.removesuffix("#clone"), "main", url.endswith("#clone"))
        # never in the server's checkouts, from any root
        for root, url in (
            (clones, "git://private/group/project/main.git"),
            (clones, "git://public/group/project/main.git"),
            (tmp_path, "git://clones/private/group/project/main.git"),
            (clones, "git://evil.example/project/main.git"),
        ):
            with pytest.raises(HTTPException):
                _analysis_repo_locator(str(root))(url, "main", False)


def test_analysis_takes_no_local_path(tmp_path, memory_store: MemoryStore):
    """With located repositories, as the server's are, a url without a scheme
    isn't a path on its filesystem."""
    checkout = tmp_path / "checkout"
    git.Repo.init(checkout, initial_branch="main").create_remote(
        "origin", "https://example.com/group/project.git"
    )
    (checkout / "Dockerfile").write_text("FROM scratch\n")
    cloud_map = CloudMap(
        None,
        "",
        localrepo_root=str(tmp_path / "root"),
        db=memory_store({}),
        repo_locator=lambda url, branch, clone: str(tmp_path / "located"),
    )
    url, from_path = cloud_map._normalize_analyzed_url(str(checkout / "Dockerfile"))
    assert not from_path and url.startswith("pkg:oci"), url
    assert not cloud_map.directory.repos


def test_analysis_reads_a_private_checkout_only_with_access(tmp_path):
    """The server's private checkout of a project, only for a request whose
    credentials can read the project, checked once per request."""
    from unfurl.server import cloudmap as server_cloudmap
    from unfurl.server.serve import app

    clones = tmp_path / "clones"
    private = clones / "private/group/project/main"
    (private / ".git").mkdir(parents=True)
    public = clones / "public/group/project/main"
    url = "git://unfurl.cloud/group/project.git"
    checks: List[Tuple[str, Tuple[str, str]]] = []
    access = False

    def readable(project_id: str, credentials: Tuple[str, str]) -> bool:
        checks.append((project_id, credentials))
        return access

    for access, headers, expected in (
        (True, {}, public),
        (False, _CREDENTIALS, public),
        (True, _CREDENTIALS, private),
    ):
        checks.clear()
        with app.test_request_context(headers=headers), patch.dict(
            app.config, _server_config(clones)
        ), patch.object(server_cloudmap, "_readable", readable):
            locate = server_cloudmap._analysis_repo_locator(str(tmp_path / "other"))
            assert locate(url, "main", False) == str(expected), headers
            assert locate(url, "main", False) == str(expected), headers
        assert checks == ([("group/project", ("user", "s3cret"))] if headers else [])


def test_the_read_check_keeps_credentials_out_of_sight(caplog):
    """The read check gives git the request's credentials in its environment,
    not its command line, and never logs them."""
    from unfurl.server.cloudmap import _readable
    from unfurl.server.serve import app

    calls: List[Tuple[List[str], Dict[str, str]]] = []

    def execute(self, command, **kw):
        calls.append((list(command), dict(self._environment)))
        raise git.GitCommandError(
            command, 128, stderr="can't read https://user:s3cret@unfurl.cloud/"
        )

    with app.app_context(), patch.dict(
        app.config, UNFURL_CLOUD_SERVER="https://unfurl.cloud"
    ), patch.object(git.cmd.Git, "execute", execute), caplog.at_level(logging.DEBUG):
        assert not _readable("group/project", ("user", "s3cret"))
    [(command, env)] = calls
    assert "ls-remote" in command and "https://unfurl.cloud/group/project.git" in command
    assert "s3cret" not in " ".join(command)
    assert any("s3cret" in value for value in env.values()), env
    assert "group/project" in caplog.text
    assert "s3cret" not in caplog.text


def test_directory_takes_only_the_url_s_checkout(tmp_path, memory_store: MemoryStore):
    """A located checkout of another repository isn't found, nor kept for
    another lookup to find."""
    located = tmp_path / "located"
    git.Repo.init(located, initial_branch="main").create_remote(
        "origin", "https://example.com/group/other.git"
    )
    directory = CloudMap(
        None,
        "",
        localrepo_root=str(tmp_path / "root"),
        db=memory_store({}),
        repo_locator=lambda url, branch, clone: str(located),
    ).directory
    assert directory.find_repo("git://example.com/group/project.git", "") is None
    assert not directory.repos
    found = directory.find_repo("git://example.com/group/other.git", "")
    assert found and os.path.samefile(found.working_dir, located)


def test_analysis_never_clones_into_the_server_s_checkouts(
    tmp_path, memory_store: MemoryStore
):
    """A host's download for analysis goes in that host's directory, never in
    the server's own checkouts, though they share a root."""
    from werkzeug.exceptions import HTTPException

    from unfurl.cloudmap.host import RepositoryHost
    from unfurl.server.cloudmap import _analysis_repo_locator
    from unfurl.server.serve import app

    upstream = git.Repo.init(tmp_path / "upstream", initial_branch="main")
    (tmp_path / "upstream" / "f").write_text("x")
    upstream.index.add(["f"])
    upstream.index.commit("initial")
    clone_from = git.Repo.clone_from

    def fetch(url: str, to_path: str, **kw) -> git.Repo:
        return clone_from(str(tmp_path / "upstream"), to_path, **kw)

    clones = tmp_path / "clones"
    host = RepositoryHost("", "", "", getLogger("unfurl"))
    with app.test_request_context(), patch.dict(
        app.config, _server_config(clones)
    ), patch.object(git.Repo, "clone_from", fetch):
        directory = CloudMap(
            None,
            "",
            localrepo_root=str(clones),
            db=memory_store({}),
            repo_locator=_analysis_repo_locator(str(clones)),
        ).directory
        server_project = Repository(
            url="git://unfurl.cloud/group/project.git", path="group/project"
        )
        with pytest.raises(HTTPException) as refused:
            host.fetch_repo(
                "https://unfurl.cloud/group/project.git", server_project, directory
            )
        assert refused.value.response
        assert "can't clone" in refused.value.response.get_json()["message"]
        assert not (clones / "public").exists() and not (clones / "private").exists()
        elsewhere = Repository(url="git://example.com/group/project.git", path="group/project")
        cloned, _ = host.fetch_repo(
            "https://example.com/group/project.git", elsewhere, directory
        )
        assert cloned and os.path.samefile(
            cloned.working_dir, clones / "example.com/group/project"
        )


def test_directory_repo_locator(tmp_path, memory_store: MemoryStore):
    """With a locator, a directory finds and clones repositories where the
    locator says rather than searching its root."""
    url = "git://example.com/group/project.git"
    located = tmp_path / "located"

    clones: List[bool] = []

    def locate(repo_url, branch, clone):
        assert (repo_url, branch) == (url, "main")
        clones.append(clone)
        return str(located)

    upstream = git.Repo.init(tmp_path / "upstream", initial_branch="main")
    (tmp_path / "upstream" / "f").write_text("x")
    upstream.index.add(["f"])
    upstream.index.commit("initial")
    # a checkout under the root that only a search would find
    stray = git.Repo.clone_from(str(tmp_path / "upstream"), tmp_path / "root" / "stray")
    stray.remotes.origin.set_url("https://example.com/group/project.git")

    db = memory_store({})
    cloud_map = CloudMap(
        None, "", localrepo_root=str(tmp_path / "root"), db=db, repo_locator=locate
    )
    directory = cloud_map.directory
    assert directory.find_repo(url, "") is None

    repo_info = Repository(url=url, path="group/project")
    cloned = directory.clone_repo(repo_info, str(tmp_path / "upstream"))
    assert os.path.samefile(cloned.working_dir, located)
    cloned.repo.remotes.origin.set_url("https://example.com/group/project.git")
    found = CloudMap(
        None, "", localrepo_root=str(tmp_path / "root"), db=db, repo_locator=locate
    ).directory.find_repo(url, "")
    assert found and os.path.samefile(found.working_dir, located)
    assert clones == [False, True, False]



def test_a_url_nested_analyses_ask_for_is_analyzed_once(
    memory_store: MemoryStore, monkeypatch: pytest.MonkeyPatch
):
    """Each blueprint asks for the repositories it imports: a host sync, or
    an outermost analysis, analyzes each once."""
    cloud_map = CloudMap(None, "", db=memory_store({}))
    calls: List[str] = []
    real = cloud_map._analyze_url

    def counted(context, url, analyze, is_local_path=False):
        calls.append(url)
        return real(context, url, analyze, is_local_path)

    monkeypatch.setattr(cloud_map, "_analyze_url", counted)
    shared = "https://example.com/shared-service"
    tracked = cloud_map.directory.context

    def blueprint(name: str) -> None:
        with tracked._tracking_provenance(f"https://example.com/{name}", new_analysis=True):
            cloud_map.analyze_url(shared, "yes")
            cloud_map.analyze_url(shared, "yes")

    blueprint("first")
    blueprint("second")
    # once in each outermost analysis
    assert calls == [shared, shared]
    calls.clear()
    with tracked._syncing_host():
        blueprint("first")
        blueprint("second")
    # once in the whole sync
    assert calls == [shared]


def test_a_repository_is_analyzed_whole_once_per_sync(
    tmp_path, memory_store: MemoryStore, monkeypatch: pytest.MonkeyPatch
):
    """A host sync analyzes a project a blueprint already asked for: the
    second analysis reuses the first's notables."""
    from unfurl.repo import GitRepo

    repo = git.Repo.init(tmp_path / "project", initial_branch="main")
    (tmp_path / "project" / "Dockerfile").write_text("FROM scratch\n")
    repo.index.add(["Dockerfile"])
    repo.index.commit("initial")
    url = "git://unfurl.cloud/group/project.git"
    db = memory_store({})
    db.add_record(Repository(url=url, path="group/project", default_branch="main"))
    cloud_map = CloudMap(None, "", db=db)
    directory = cloud_map.directory
    runs: List[str] = []
    real = directory.analyze_repo

    def counted(repo_info, gitrepo):
        runs.append(repo_info.url)
        return real(repo_info, gitrepo)

    monkeypatch.setattr(directory, "analyze_repo", counted)
    record = db.get_repository(url)
    assert record
    with directory.context._syncing_host():
        first = directory.analyze(record, GitRepo(repo))
        second = directory.analyze(record, GitRepo(repo))
    assert runs == [url]
    assert [n.path for n in second] == [n.path for n in first]
    assert {key for _, key in record.contains} == {"Dockerfile"}
    # the next sync analyzes it afresh
    with directory.context._syncing_host():
        directory.analyze(record, GitRepo(repo))
    assert runs == [url, url]
