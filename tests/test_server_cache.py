import json
import os
import pickle
import pytest
import requests
import time
import unittest.mock
from click.testing import CliRunner
from git import GitCommandError, Repo
from multiprocessing import Process
from typing import Dict, Iterable, Iterator, List, Mapping, Optional, Set, Tuple
from unfurl.localenv import LocalEnv
from unfurl.repo import GitRepo
from unfurl.server import serve as server
from unfurl.server.cache import ServerCacheResolver
from unfurl.yamlloader import ImportResolver
from tests.server_utils import (
    RERUN_ON_SERVER_ERROR,
    HOST,
    UNFURL_TEST_REDIS_URL,
    _dump_server_logs,
    _fixture_is_current,
    _static_server_port,
    _terminate_process,
    _variant_prefix,
    deployment,
    runner,
    set_up_deployment,
)

pytestmark = RERUN_ON_SERVER_ERROR


def test_remote_refs_cached_as_plain_tuple(monkeypatch):
    """``get_remote_refs_cached`` stores ``(tags, default_branch)`` as a plain
    tuple and rebuilds a RemoteRefs from it, without a second ls-remote.

    Storing the NamedTuple itself would record ``unfurl.repo.RemoteRefs`` as
    the class to reconstruct, so moving or renaming it would make warm entries
    unreadable -- the same reason ``CacheValue`` is stored as a tuple. The
    cache here is a stand-in, so what's checked is the type handed to it, not
    the bytes the real serializer would produce.
    """
    from unfurl.repo import RemoteRefs
    from unfurl.server import cache as server_cache

    stored = {}

    class _Cache:
        def get(self, key):
            return stored.get(key)

        def set(self, key, value, timeout=None):
            stored[key] = value

    monkeypatch.setattr(server_cache, "get_cache", lambda: _Cache())
    monkeypatch.setattr(server_cache, "get_tags_from_proxy", lambda *a, **kw: None)
    monkeypatch.setattr(
        server_cache,
        "get_remote_refs",
        lambda url, pattern, env=None: RemoteRefs(["v1.0"], "main"),
    )
    monkeypatch.setitem(server.app.config, "UNFURL_CLOUD_SERVER", "")
    monkeypatch.setitem(server.app.config, "CACHE_DEFAULT_REMOTE_TAGS_TIMEOUT", 300)

    url = "https://unfurl.cloud/onecommons/std.git"
    with server.app.app_context():
        refs = server_cache.get_remote_refs_cached(url, "*", None)
        assert refs == RemoteRefs(["v1.0"], "main")

        (cached,) = stored.values()
        assert type(cached) is tuple, cached  # not a RemoteRefs subclass
        assert cached == (["v1.0"], "main")

        # served from the cache next time, reconstructed as RemoteRefs
        monkeypatch.setattr(
            server_cache,
            "get_remote_refs",
            lambda url, pattern: pytest.fail("should have hit the cache"),
        )
        again = server_cache.get_remote_refs_cached(url, "*", None)
        assert isinstance(again, RemoteRefs)
        assert again.default_branch == "main"


@pytest.mark.parametrize(
    "url, gets_credentials",
    [
        ("https://unfurl.cloud/onecommons/std.git", True),
        ("https://unfurl.cloud.example.com/onecommons/std.git", False),
        ("https://unfurl.cloudy.example.com/onecommons/std.git", False),
        ("https://unfurl.cloud@example.com/onecommons/std.git", False),
        ("https://unfurl.cloud:8443/onecommons/std.git", False),
    ],
)
def test_remote_refs_credentials_only_for_the_server(monkeypatch, url, gets_credentials):
    """The request's credentials go only to the server's own host."""
    from unfurl.repo import RemoteRefs
    from unfurl.server import cache as server_cache

    asked: List[Tuple[str, Optional[Mapping[str, str]]]] = []

    def get_remote_refs(url, pattern, env=None):
        asked.append((url, env))
        return RemoteRefs(["v1.0"], "main")

    monkeypatch.setattr(server_cache, "get_cache", lambda: None)
    monkeypatch.setattr(server_cache, "get_tags_from_proxy", lambda *a, **kw: None)
    monkeypatch.setattr(server_cache, "get_remote_refs", get_remote_refs)
    monkeypatch.setitem(server.app.config, "UNFURL_CLOUD_SERVER", "https://unfurl.cloud")
    monkeypatch.setitem(server.app.config, "CACHE_DEFAULT_REMOTE_TAGS_TIMEOUT", 300)

    args = dict(username="user", private_token="the-token")
    with server.app.app_context():
        server_cache.get_remote_refs_cached(url, "*", args)
    ((asked_url, env),) = asked
    assert "the-token" not in asked_url
    given = (env or {}).get("UNFURL_GIT_PASSWORD") == "the-token"
    assert given == gets_credentials, env


@pytest.mark.parametrize(
    "url, on_server",
    [
        ("https://unfurl.cloud/org/proj", True),
        ("https://unfurl.cloud.example.com/org/proj", False),
        ("https://unfurl.cloudy.example.com/org/proj", False),
    ],
)
def test_load_yaml_uses_the_server_cache_only_for_the_server(monkeypatch, url, on_server):
    """Only the server's own repositories load through its shared cache."""
    from types import SimpleNamespace
    from unfurl.server import cache as server_cache

    class ServerCacheUsed(Exception):
        pass

    def server_cache_entry(*args, **kw):
        raise ServerCacheUsed()

    monkeypatch.setattr(server_cache, "CacheEntry", server_cache_entry)
    monkeypatch.setattr(server_cache, "_get_local_project_dir", lambda project_id: None)
    monkeypatch.setattr(
        server_cache.SimpleCacheResolver,
        "load_yaml",
        lambda self, url, fragment, ctx: ("loaded privately", False),
    )
    monkeypatch.setitem(server.app.config, "UNFURL_CLOUD_SERVER", "https://unfurl.cloud")
    monkeypatch.setitem(server.app.config, "UNFURL_GUI_MODE", None)
    monkeypatch.setitem(server.app.config, "CACHE_DEFAULT_PULL_TIMEOUT", 120)

    resolver = object.__new__(server_cache.ServerCacheResolver)
    resolver.root_cache_request = None
    repo_view = SimpleNamespace(url=url, repo=None, path="", package=None, revision=None)
    ctx = (False, repo_view, "", "ensemble.yaml")
    with server.app.app_context():
        if on_server:
            with pytest.raises(ServerCacheUsed):
                resolver.load_yaml(url + "/ensemble.yaml", None, ctx)
        else:
            assert resolver.load_yaml(url + "/ensemble.yaml", None, ctx) == (
                "loaded privately",
                False,
            )


def test_default_branch(tmp_path):
    """GitRepo.default_branch reads origin/HEAD, and says "" when there is none.

    /branches only claims ``default: True`` when this matches the branch it
    reports, so the distinction between "not recorded" and "not the default"
    matters.
    """

    def _repo(name) -> GitRepo:
        path = tmp_path / name
        path.mkdir()
        repo = Repo.init(path)
        (path / "f.txt").write_text("x\n")
        repo.git.add(A=True)
        repo.git.commit("-m", "init")
        return GitRepo(repo)

    # no remote: nothing advertised a default, so it stays unknown rather than
    # assuming the one branch that exists locally is it
    solo = _repo("solo")
    assert solo.active_branch  # not the reason the next line is ""
    assert solo.default_branch == ""

    # "" from a repository with no remote isn't cached, so adding one later
    # (e.g. `unfurl init` then pushing the project somewhere) is picked up
    solo.repo.git.remote("add", "origin", "https://unfurl.cloud/onecommons/std.git")
    solo.repo.git.symbolic_ref(
        "refs/remotes/origin/HEAD", f"refs/remotes/origin/{solo.active_branch}"
    )
    assert solo.default_branch == solo.active_branch

    # a remote whose advertised HEAD the clone recorded. A dangling symref is
    # legal and is what `git clone` leaves behind; `git remote set-head -a`
    # would need the network.
    cloned = _repo("cloned")
    cloned.repo.git.remote("add", "origin", "https://unfurl.cloud/onecommons/std.git")
    on_a_branch = cloned.active_branch
    cloned.repo.git.symbolic_ref(
        "refs/remotes/origin/HEAD", f"refs/remotes/origin/{on_a_branch}"
    )
    assert cloned.default_branch == on_a_branch

    # a remote that never recorded one, e.g. an `init` + `fetch` checkout
    no_head = _repo("no-origin-head")
    no_head.repo.git.remote("add", "origin", "https://unfurl.cloud/onecommons/std.git")
    assert no_head.default_branch == ""

    # cached: the answer survives the symref being rewritten underneath it
    cloned.repo.git.symbolic_ref(
        "refs/remotes/origin/HEAD", "refs/remotes/origin/something-else"
    )
    assert cloned.default_branch == on_a_branch
    assert GitRepo(cloned.repo).default_branch == "something-else"


def test_cache_value_shape_tolerance():
    """A cache entry is stored as a plain tuple and read back through CacheValue.

    Entries written by a different revision of the code therefore have to be
    tolerated: an extra trailing field is dropped, and anything that can't be
    turned into a CacheValue is a miss rather than an exception. ``cachelib``
    only converts ``PickleError``, so a class it can't import raises
    ``AttributeError`` and a wrong shape ``TypeError`` -- neither reaches the
    caller as ``None`` on its own.
    """

    class _Cache:
        """Stands in for flask-caching; ``get_cache`` only calls ``get``."""

        def __init__(self, value):
            self._value = value

        def get(self, key):
            if isinstance(self._value, Exception):
                raise self._value
            return self._value

    entry = server.CacheEntry("proj", "main", "f.yaml", "deployment")
    stored = ("payload", "abc123", "def456", {}, 1700000000, 1786000000.0, 0)

    value, _stale = entry.get_cache(_Cache(stored), "def456")
    assert entry.hit and value is not None
    assert value.value == "payload"
    assert value.created == 1786000000.0

    # an entry from a newer revision carrying a field this one doesn't know
    value, _stale = entry.get_cache(_Cache(stored + ("from the future",)), "def456")
    assert entry.hit and value is not None
    assert value.queueid == 0

    # too few fields, and an entry naming a class this revision can't import
    for bad in (
        ("payload", "abc123", "def456", {}),
        AttributeError("module has no attribute 'CacheItemDependency'"),
    ):
        value, stale = entry.get_cache(_Cache(bad), "def456")
        assert value is None, bad
        assert stale is None, bad
        assert not entry.hit, bad


def test_failed_export_is_not_cached():
    """An export that reports a failure in its payload must not be cached.

    ``to_environments`` records a per-environment exception as an ``error``
    entry instead of raising, so the export itself succeeds. The cache key is
    invalidated only by a new commit, so storing that result replays the
    failure until one arrives -- long after whatever caused it was fixed.
    """
    broken = {"DeploymentEnvironment": {"prod": {"error": "Internal Error"}}}
    clean = {"DeploymentEnvironment": {"prod": {"name": "prod"}}}

    assert server._has_embedded_errors(broken)
    assert not server._has_embedded_errors(clean)
    assert not server._has_embedded_errors({"DeploymentPath": []})
    assert not server._has_embedded_errors("not a dict")

    class _Cache:
        """Stands in for flask-caching; ``set_cache`` only calls these two."""

        def __init__(self):
            self.stored: List[str] = []
            self.deleted: List[str] = []

        def set(self, key, value, timeout=None):
            self.stored.append(key)

        def delete(self, key):
            self.deleted.append(key)
            return True

    entry = server.CacheEntry("proj", "main", "unfurl.yaml", "environments")
    entry.last_commit = "abc123"  # skip the git lookup in _set_commit_info
    cache = _Cache()

    entry.set_cache(
        cache,
        server.CacheDirective(latest_commit="def456", store=False),
        broken,
    )

    # deleted, not marked: whatever was already under the key would otherwise
    # outlive the condition that made this result uncacheable, and the rust
    # front end reads these entries without knowing any python-side marker.
    assert cache.deleted == [entry.cache_key()]
    assert not cache.stored


def test_fixture_is_current(tmp_path):
    """The rust fixtures are rewritten only when the cached document changed.

    `CacheValue.created` is set from the clock, so every redis-enabled run of
    `test_server_export_remote` stores different bytes for the same document.
    Comparing bytes would rewrite the fixtures each run and leave them showing
    as modified in git forever.
    """
    import pickle

    def entry(doc, created) -> bytes:
        # what `_save_rust_fixtures` copies out of redis: a CacheValue's fields
        # behind the "!" the redis serializer prefixes
        fields = (doc, "abc123", "abc123", {}, created, 0)
        return b"!" + pickle.dumps(fields, protocol=5)

    now = 1786969954.348405
    dest = tmp_path / "blueprint.pkl"
    # nothing saved yet
    assert not _fixture_is_current(str(dest), entry({"a": 1}, now))

    dest.write_bytes(entry({"a": 1}, now))
    # same document, later run
    assert _fixture_is_current(str(dest), entry({"a": 1}, now + 46.2))
    # the document itself changed
    assert not _fixture_is_current(str(dest), entry({"a": 2}, now))
    # a last float that isn't a timestamp means the field order this relies on
    # changed, so don't claim the fixture is current
    assert not _fixture_is_current(str(dest), entry({"a": 1}, 0.5))
    # unreadable bytes are new, not a match
    assert not _fixture_is_current(str(dest), b"!not an entry")


def test_populate_cache(runner: Process):
    project_ids = [
        "onecommons/project-templates/dashboard",
        "onecommons/project-templates/dashboard",
        "onecommons/project-templates/application-blueprint",
    ]
    files = ["unfurl.yaml", "ensemble/ensemble.yaml", "ensemble-template.yaml"]
    port = _static_server_port
    for file_path, project_id in zip(files, project_ids):
        res = requests.post(
            f"http://{HOST}:{port}/populate_cache",
            params={
                "secret": "secret",
                "auth_project": project_id,
                "latest_commit": "HEAD",
                "path": file_path,
                "visibility": "public",
            },
        )
        assert res.status_code == 200, res.text
        assert res.content == b"OK"


def test_populate_cache_accepts_a_files_batch(runner: Process):
    """A push is one request carrying every file it touched.

    The per-file query form above still works, so a caller that predates the
    batch keeps functioning; this is the form the GitLab worker sends.
    """
    port = _static_server_port
    res = requests.post(
        f"http://{HOST}:{port}/populate_cache",
        params={
            "secret": "secret",
            "auth_project": "onecommons/project-templates/dashboard",
            "latest_commit": "HEAD",
            "visibility": "public",
        },
        json={
            "files": [
                {"path": "unfurl.yaml"},
                {"path": "ensemble/ensemble.yaml"},
            ]
        },
    )
    assert res.status_code == 200, res.text
    assert res.content == b"OK"


def test_populate_cache_deletes_the_entries_a_batch_marks_removed(runner: Process):
    """A push that deletes a file and changes another carries both outcomes.

    Only one flag existed per request before, so a push doing both needed two
    requests and the deletion could not travel with the change.
    """
    port = _static_server_port
    res = requests.post(
        f"http://{HOST}:{port}/populate_cache",
        params={
            "secret": "secret",
            "auth_project": "onecommons/project-templates/dashboard",
            "latest_commit": "HEAD",
            "visibility": "public",
        },
        json={
            "files": [
                {"path": "unfurl.yaml", "removed": True},
                {"path": "ensemble/ensemble.yaml", "removed": False},
            ]
        },
    )
    assert res.status_code == 200, res.text
    assert res.content == b"OK"


def test_populate_cache_refuses_an_empty_files_batch(runner: Process):
    """The body path gives the same answer as the query path.

    The test below sends no body at all; this one sends a well-formed body that
    names nothing, which reaches the same check by a different route.
    """
    port = _static_server_port
    res = requests.post(
        f"http://{HOST}:{port}/populate_cache",
        params={
            "secret": "secret",
            "auth_project": "onecommons/project-templates/dashboard",
            "latest_commit": "HEAD",
            "visibility": "public",
        },
        json={"files": []},
    )
    assert res.status_code == 400


def test_populate_cache_refuses_a_request_naming_no_files(runner: Process):
    port = _static_server_port
    res = requests.post(
        f"http://{HOST}:{port}/populate_cache",
        params={
            "secret": "secret",
            "auth_project": "onecommons/project-templates/dashboard",
            "latest_commit": "HEAD",
            "visibility": "public",
        },
    )
    assert res.status_code == 400


@unittest.skipIf(not UNFURL_TEST_REDIS_URL, "UNFURL_TEST_REDIS_URL not set")
@unittest.skipIf("slow" in os.getenv("UNFURL_TEST_SKIP", ""), "UNFURL_TEST_SKIP set")
def test_populate_cache_sets_the_branch_head_only_when_asked():
    """`sethead` is what writes the head key, and the rust proxy reads it back.

    Two halves of one claim, so one server serves both. The gate: nothing
    is written unless asked, because any caller can reach /populate_cache
    and an untrue head tells every watcher of that branch to refetch. And
    the round trip: python and the proxy build that key from a comment
    telling each to match the other, so only running them against one
    Redis proves they agree -- the `moved` frame arrives if and only if
    the shapes are identical.

    The variant is picked rather than skipped. `/events` needs the proxy,
    but the gate does not, so a run with the proxy turned off still
    checks it against python alone.
    """
    import redis as _redis

    proxied = os.getenv("UNFURL_TEST_RUST_SERVER") != "0"
    variant = "queue-rust" if proxied else "redis"

    runner = CliRunner()
    with runner.isolated_filesystem():
        p = None
        try:
            p, port, first_commit = set_up_deployment(
                runner,
                deployment.format("initial"),
                server_env=variant,
                name="head-q",
            )
            base = f"http://{HOST}:{port}"
            prefix = _variant_prefix(f"head-q-{variant}")
            client = _redis.Redis.from_url(UNFURL_TEST_REDIS_URL)
            # Must match `Config::head_key` in the rust proxy.
            head_key = f"{prefix}head:remote:main"
            client.delete(head_key)

            def populate(**extra):
                params = {
                    "auth_project": "remote",
                    "branch": "refs/heads/main",
                    "latest_commit": first_commit,
                    "path": "ensemble/ensemble.yaml",
                    "visibility": "public",
                    # `removed` returns early, which is where the head write
                    # has to already have happened: a push that only deleted
                    # files still moved the branch.
                    "removed": "1",
                }
                params.update(extra)
                params = {k: v for k, v in params.items() if v is not None}
                return requests.post(f"{base}/populate_cache", params=params)

            res = populate()
            assert res.status_code == 200, res.text
            assert client.get(head_key) is None, (
                "populate_cache wrote the branch head without being asked to"
            )

            # The literal values GitLab's ProjectUnfurlCacheWorker puts on
            # the wire: its gate is a boolean, so a push it declines to
            # report arrives as "false", not as an absent parameter.
            for declined in ["false", "0", ""]:
                res = populate(sethead=declined)
                assert res.status_code == 200, res.text
                assert client.get(head_key) is None, (
                    f"sethead={declined!r} must not write the branch head"
                )

            # A request that named no branch falls back to DEFAULT_BRANCH,
            # which is a guess -- not something to publish as a head.
            res = populate(sethead="true", branch=None)
            assert res.status_code == 200, res.text
            assert client.get(head_key) is None, (
                "an implicit branch must not be published as a head"
            )

            res = populate(sethead="true")
            assert res.status_code == 200, res.text
            raw = client.get(head_key)
            assert raw and raw.decode() == first_commit, (
                f"expected {first_commit} at {head_key}, got {raw!r}"
            )
            assert client.ttl(head_key) > 0, "the head key must expire"

            # A branch watch is a trailing empty queueid: nothing in flight.
            stale = "0" * 40
            frames = []
            # A watch with nothing to report is held open for the whole
            # events budget, so bound the read rather than sit out a
            # failure for two minutes. Keep-alive comments arrive every
            # 15s, which is what lets the deadline be checked at all.
            deadline = time.monotonic() + 20
            with requests.get(
                f"{base}/events",
                params={"auth_project": "remote", "watch": f"main:{stale}:"},
                stream=True,
                timeout=30,
            ) as res:
                assert res.status_code == 200, res.text
                for line in res.iter_lines(decode_unicode=True):
                    if line and line.startswith("data:"):
                        frames.append(json.loads(line[len("data:") :]))
                        if frames[-1].get("status") == "done":
                            break
                    if time.monotonic() > deadline:
                        break

            if not proxied:
                # No proxy, so nothing serves a watch: python's /events is a
                # no-op that reports the stream finished and closes.
                assert [f.get("status") for f in frames] == ["done"], frames
                return
            moved = [f for f in frames if f.get("status") == "moved"]
            assert moved, (
                "no 'moved' frame: the rust proxy did not read the head key "
                f"python wrote, so the two key shapes disagree. Frames: {frames}"
            )
            assert moved[0]["new_commit"] == first_commit, moved[0]
            assert moved[0]["branch"] == "main", moved[0]
        finally:
            _dump_server_logs(p, "head-q")
            if p:
                _terminate_process(p)


def test_clone_repo_leaves_another_clones_lock(monkeypatch, tmp_path):
    """A clone that finds the repository locked by another fails, and leaves
    that lock in place."""
    monkeypatch.setitem(server.app.config, "UNFURL_CLONE_ROOT", str(tmp_path))
    monkeypatch.setitem(server.app.config, "UNFURL_CLOUD_SERVER", "https://unfurl.cloud")
    with server.app.app_context():
        repo_path = server._get_project_repo_dir("org/proj", "main", {})
        lock = f"{repo_path}.lock"
        os.makedirs(os.path.dirname(lock))
        with open(lock, "w") as f:
            f.write("12345")
        with pytest.raises(FileExistsError):
            server._clone_repo("org/proj", "main", None, {})
    with open(lock) as f:
        assert f.read() == "12345"


def _git(cwd, *args):
    import subprocess

    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _remote(tmp_path, branch="main", name="remote"):
    """A repository standing in for the project's remote, on ``branch``."""
    remote = tmp_path / name
    remote.mkdir()
    _git(remote, "init", "-q", "-b", branch)
    (remote / "cloudmap.yaml").write_text("repositories: {}\n")
    _git(remote, "add", ".")
    _git(remote, "commit", "-q", "-m", "first")
    return remote


@pytest.fixture
def clone_root(monkeypatch, tmp_path):
    monkeypatch.setitem(server.app.config, "UNFURL_CLONE_ROOT", str(tmp_path / "clones"))
    monkeypatch.setitem(server.app.config, "UNFURL_CLOUD_SERVER", "https://unfurl.cloud")
    from cachelib import SimpleCache

    cache = SimpleCache()
    monkeypatch.setattr(server, "get_cache", lambda: cache)
    monkeypatch.setattr(server, "clear_cache", lambda cache, prefix: [])
    return tmp_path


@pytest.fixture
def ls_remotes(clone_root, monkeypatch):
    """Projects' remotes are ``clone_root/<project>.git``; the urls each
    ``ls-remote`` asked are returned."""
    from unfurl.server import cache as server_cache

    monkeypatch.setitem(server.app.config, "UNFURL_CLOUD_SERVER", str(clone_root) + "/")
    monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_CLOUDMAP_URL", None)
    monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_PROJECTS", {})
    monkeypatch.setitem(server.app.config, "UNFURL_GUI_MODE", None)
    monkeypatch.setitem(server.app.config, "CACHE_DEFAULT_PULL_TIMEOUT", 120)
    monkeypatch.setitem(server.app.config, "CACHE_DEFAULT_REMOTE_TAGS_TIMEOUT", 300)
    monkeypatch.delenv("UNFURL_SERVE_PATH", raising=False)
    # what cache.py's get_cache returns
    monkeypatch.setattr(server, "_cache", server.get_cache())
    asked: List[str] = []
    get_remote_refs = server_cache.get_remote_refs

    def counted(url, pattern="*", env=None):
        asked.append(url)
        return get_remote_refs(url, pattern, env)

    monkeypatch.setattr(server_cache, "get_remote_refs", counted)
    return asked


def _refuse_ls_remote(monkeypatch, asked: List[str]) -> None:
    from git.exc import GitCommandError
    from unfurl.server import cache as server_cache

    def refused(url, pattern="*", env=None):
        asked.append(url)
        raise GitCommandError(["git", "ls-remote", url], 128)

    monkeypatch.setattr(server_cache, "get_remote_refs", refused)


def test_a_cloudmap_read_naming_no_branch_reads_the_default_branch(clone_root, ls_remotes):
    """A cloudmap read that names no branch reads the one the project's
    remote's HEAD points at, as the rust server does, not "main"."""
    _remote(clone_root, "master", "proj.git")
    client = server.app.test_client()
    for path, params in [("/cloudmap", {}), ("/cloudmap/facets", {"group_by": "/name"})]:
        res = client.get(path, query_string={"auth_project": "proj", **params})
        assert res.status_code == 200, res.get_data(as_text=True)
    root = server.app.config["UNFURL_CLONE_ROOT"]
    assert os.path.isdir(os.path.join(root, "public", "proj", "master"))
    assert not os.path.exists(os.path.join(root, "public", "proj", "main"))
    assert len(ls_remotes) == 1, "the clone answers after"


def test_a_clones_default_branch_is_used_before_asking_the_remote(
    clone_root, ls_remotes, monkeypatch
):
    """The default branch an existing clone of the project recorded is used,
    whichever branch it is a clone of, without asking the remote."""
    remote = _remote(clone_root, "trunk")
    _git(remote, "branch", "feature")
    with server.app.app_context():
        clone = server._get_project_repo_dir("proj", "feature", {})
        _git(clone_root, "clone", "-q", "-b", "feature", str(remote), clone)
        _refuse_ls_remote(monkeypatch, ls_remotes)
        assert server.guess_branch("proj", None) == "trunk"
    assert ls_remotes == []


def test_a_remote_that_cant_tell_and_no_clone_is_main(
    clone_root, ls_remotes, monkeypatch
):
    """With neither a clone nor the remote to say, it's "main"."""
    _refuse_ls_remote(monkeypatch, ls_remotes)
    with server.app.app_context():
        assert server.guess_branch("proj", None) == "main"
    assert len(ls_remotes) == 1


def test_populate_cache_reads_a_private_project_only_with_credentials(
    clone_root, monkeypatch
):
    """A private project the server has no clone of can be cloned only with
    the request's credentials, which GitLab sends for a project that isn't
    public; without them the files are skipped rather than failing a clone."""
    from base64 import b64encode

    read: List[Tuple[str, Optional[str], Optional[str]]] = []

    def get_or_set(self, cache, work, latest_commit, *args, **kwargs):
        # a first clone reads its credentials from the entry's args
        entry_args = self.args or {}
        read.append((self.file_path, entry_args.get("username"), entry_args.get("password")))
        return None, None

    monkeypatch.setattr(server.CacheEntry, "get_or_set", get_or_set)
    client = server.app.test_client()
    params = {
        "auth_project": "proj",
        "branch": "main",
        "latest_commit": "HEAD",
        "visibility": "private",
    }
    files = {"files": [{"path": "unfurl.yaml"}]}

    res = client.post("/populate_cache", query_string=params, json=files)
    assert res.status_code == 200, res.get_data(as_text=True)
    assert read == []

    credentials = b64encode(b"reader-bot:secret").decode()
    res = client.post(
        "/populate_cache",
        query_string=params,
        json=files,
        headers={"X-Git-Credentials": credentials},
    )
    assert res.status_code == 200, res.get_data(as_text=True)
    assert read == [("unfurl.yaml", "reader-bot", "secret")]


def test_a_local_projects_branch_is_its_own(clone_root, ls_remotes):
    """A local project's branch is the one its checkout is on, and its
    remote isn't asked."""
    local = _remote(clone_root, "dev", "local")
    server.app.config["UNFURL_LOCAL_PROJECTS"]["proj"] = str(local)
    with server.app.app_context():
        assert server.guess_branch("proj", None) == "dev"
    res = server.app.test_client().get("/cloudmap", query_string={"auth_project": "proj"})
    assert res.status_code == 200, res.get_data(as_text=True)
    assert ls_remotes == []


def test_the_public_cloudmaps_branch_is_main(clone_root, ls_remotes, monkeypatch):
    """The public cloudmap, the default project, is read on "main" without
    asking its remote."""
    from unfurl.server import cloudmap

    _refuse_ls_remote(monkeypatch, ls_remotes)
    with server.app.test_request_context("/cloudmap"):
        assert cloudmap._cloudmap_branch(cloudmap.CLOUDMAP_PROJECT, None) == "main"
        assert cloudmap._cloudmap_branch(cloudmap.CLOUDMAP_PROJECT, "dev") == "dev"
    assert ls_remotes == []


def test_clear_project_keeps_clones_with_unpushed_work(clone_root):
    """Clearing a project removes its clones, but for one holding work its
    remote lacks -- an uncommitted change, or a commit, as a cloudmap write
    leaves -- which a clone made again wouldn't have; the response says
    which, and why. ``force`` removes them too."""
    remote = _remote(clone_root)
    with server.app.app_context():
        clones = {}
        for name in ["clean", "dirty", "ahead"]:
            clones[name] = server._get_project_repo_dir("org/proj", name, {})
            _git(clone_root, "clone", "-q", str(remote), clones[name])
        with open(os.path.join(clones["dirty"], "cloudmap.yaml"), "a") as f:
            f.write("# an edit not committed yet\n")
        with open(os.path.join(clones["ahead"], "cloudmap.yaml"), "a") as f:
            f.write("# an edit not pushed\n")
        _git(clones["ahead"], "commit", "-q", "-am", "not pushed")

        got = server._clear_project("org/proj")
        assert got["found"] is True
        assert got["removed"] == ["public/org/proj/clean"]
        assert sorted((k["path"], k["reason"]) for k in got["kept"]) == [
            ("public/org/proj/ahead", "1 commit not pushed"),
            ("public/org/proj/dirty", "uncommitted changes"),
        ]
        assert not os.path.exists(clones["clean"])
        assert os.path.isdir(clones["dirty"])
        assert os.path.isdir(clones["ahead"])

        got = server._clear_project("org/proj", force=True)
        assert got["kept"] == []
        assert not os.path.exists(clones["dirty"])
        assert not os.path.exists(clones["ahead"])

        got = server._clear_project("org/proj")
        assert got["found"] is False, "nothing left to clear"


def test_a_failed_pull_serves_a_clone_with_unpushed_work(clone_root):
    """A pull that can't fast-forward a clone holding a commit its remote
    lacks keeps it and serves it as it is; another branch's clone is left
    alone."""
    from cachelib import SimpleCache

    remote = _remote(clone_root)
    with server.app.app_context():
        main = server._get_project_repo_dir("org/proj", "main", {})
        other = server._get_project_repo_dir("org/proj", "other", {})
        for path in [main, other]:
            _git(clone_root, "clone", "-q", str(remote), path)
        with open(os.path.join(main, "cloudmap.yaml"), "a") as f:
            f.write("# ours\n")
        _git(main, "commit", "-q", "-am", "ours")
        (remote / "theirs").write_text("theirs")
        _git(remote, "add", ".")
        _git(remote, "commit", "-q", "-m", "theirs")

        entry = server.CacheEntry("org/proj", "main", "cloudmap.yaml", "load_yaml")
        repo = entry.pull(SimpleCache())
        assert entry.pull_state == "diverged"
        assert repo.working_dir.rstrip("/") == main
        assert os.path.isdir(other), "another branch's clone isn't touched"


def test_a_failed_pull_removes_only_its_own_clean_clone(clone_root):
    """A clean clone whose pull fails is removed to be cloned again, and
    only it: another branch's clone stays."""
    from cachelib import SimpleCache

    remote = _remote(clone_root)
    with server.app.app_context():
        main = server._get_project_repo_dir("org/proj", "main", {})
        other = server._get_project_repo_dir("org/proj", "other", {})
        for path in [main, other]:
            _git(clone_root, "clone", "-q", str(remote), path)
        _git(main, "remote", "set-url", "origin", str(clone_root / "gone"))

        entry = server.CacheEntry(
            "org/proj", "main", "cloudmap.yaml", "load_yaml", do_clone=False
        )
        with pytest.raises(Exception):
            entry.pull(SimpleCache())
        assert not os.path.exists(main)
        assert os.path.isdir(other)


def test_clear_project_keeps_a_clone_with_a_branch_its_remote_lacks(clone_root):
    """A clone whose HEAD its remote has, but with a branch holding commits
    it lacks -- as the rust server keeps those a push was refused for --
    isn't removed."""
    remote = _remote(clone_root)
    with server.app.app_context():
        kept = server._get_project_repo_dir("org/proj", "main", {})
        _git(clone_root, "clone", "-q", str(remote), kept)
        _git(kept, "checkout", "-q", "-b", "git-sync/refused-abc")
        with open(os.path.join(kept, "cloudmap.yaml"), "a") as f:
            f.write("# refused\n")
        _git(kept, "commit", "-q", "-am", "refused")
        _git(kept, "checkout", "-q", "main")

        got = server._clear_project("org/proj")
        assert [(k["path"], k["reason"]) for k in got["kept"]] == [
            ("public/org/proj/main", "1 commit not pushed")
        ]
        assert os.path.isdir(kept)


def test_a_clone_of_a_rewritten_remote_isnt_kept_as_diverged(clone_root):
    """A clean clone whose remote's history was rewritten holds no work
    the remote lacks, though its old commits are on no remote-tracking
    branch after the fetch: it's removed to be cloned again."""
    from cachelib import SimpleCache

    remote = _remote(clone_root)
    with server.app.app_context():
        main = server._get_project_repo_dir("org/proj", "main", {})
        _git(clone_root, "clone", "-q", str(remote), main)
        (remote / "cloudmap.yaml").write_text("repositories: {}\n# rewritten\n")
        _git(remote, "commit", "-q", "--amend", "-am", "rewritten")

        entry = server.CacheEntry(
            "org/proj", "main", "cloudmap.yaml", "load_yaml", do_clone=False
        )
        with pytest.raises(Exception):
            entry.pull(SimpleCache())
        assert not os.path.exists(main)


@pytest.fixture(params=["no credentials", "no connection"])
def unreachable_remote(request, monkeypatch):
    """The url of a remote that asks for credentials, or that refuses
    connections."""
    import socket
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    for name in ["GIT_ASKPASS", "SSH_ASKPASS", "GIT_CONFIG_COUNT"]:
        monkeypatch.delenv(name, raising=False)
    if request.param == "no connection":
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            port = closed.getsockname()[1]
        yield f"http://127.0.0.1:{port}/org/proj.git"
        return

    class Challenge(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="git"')
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Challenge)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}/org/proj.git"
    finally:
        httpd.shutdown()


def test_a_failed_pull_keeps_a_clone_it_cant_reach_the_remote_for(
    clone_root, unreachable_remote
):
    """A clean clone whose pull can't reach its remote, or authenticate
    with it, is kept, as a clone made again would fail the same way; and
    the next pull doesn't wait out the interval between pulls."""
    from cachelib import SimpleCache

    remote = _remote(clone_root)
    with server.app.app_context():
        main = server._get_project_repo_dir("org/proj", "main", {})
        _git(clone_root, "clone", "-q", str(remote), main)
        _git(main, "remote", "set-url", "origin", unreachable_remote)
        cache = SimpleCache()

        entry = server.CacheEntry(
            "org/proj", "main", "cloudmap.yaml", "load_yaml", do_clone=False
        )
        with pytest.raises(GitCommandError):
            entry.pull(cache)
        assert os.path.isdir(main)

        _git(main, "remote", "set-url", "origin", str(remote))
        (remote / "later").write_text("later")
        _git(remote, "add", ".")
        _git(remote, "commit", "-q", "-m", "later")
        entry = server.CacheEntry(
            "org/proj", "main", "cloudmap.yaml", "load_yaml", do_clone=False
        )
        entry.pull(cache, stale_ok_age=120)
        assert entry.pull_state == "pulled"
        assert os.path.exists(os.path.join(main, "later"))


def test_a_pull_waiting_on_a_write_pulls_after_it(clone_root):
    """A pull that waits for git work other than a pull, a write for
    instance, pulls once it's done instead of taking the clone as it was."""
    import threading
    from cachelib import SimpleCache

    remote = _remote(clone_root)
    with server.app.app_context():
        main = server._get_project_repo_dir("org/proj", "main", {})
        _git(clone_root, "clone", "-q", str(remote), main)
        (remote / "later").write_text("later")
        _git(remote, "add", ".")
        _git(remote, "commit", "-q", "-m", "later")
        cache = SimpleCache()
        lock_key = server._git_lock_key(main)
        cache.add(lock_key, 1)  # the write's
        threading.Timer(0.5, cache.delete, [lock_key]).start()

        entry = server.CacheEntry(
            "org/proj", "main", "cloudmap.yaml", "load_yaml", do_clone=False
        )
        entry.pull(cache)
        assert entry.pull_state == "pulled"
        assert os.path.exists(os.path.join(main, "later"))


def test_clear_project_keeps_a_clone_in_use(clone_root):
    """A clone whose git lock another holds -- a pull, a write, or the rust
    server's commit in progress -- isn't removed from under it."""
    remote = _remote(clone_root)
    with server.app.app_context():
        busy = server._get_project_repo_dir("org/proj", "busy", {})
        _git(clone_root, "clone", "-q", str(remote), busy)
        cache = server.get_cache()
        cache.add(server._git_lock_key(busy), 1)

        got = server._clear_project("org/proj")
        assert [(k["path"], k["reason"]) for k in got["kept"]] == [
            ("public/org/proj/busy", "in use: git work is in progress in it")
        ]
        assert os.path.isdir(busy)
        assert cache.get(server._git_lock_key(busy)) == 1, "not released"


def test_a_cloudmap_write_holds_its_clones_git_lock(clone_root, monkeypatch):
    """A cloudmap write writes and commits in a clone the rust server may
    serve, so holds the clone's git lock while it does."""
    from unfurl.server import cloudmap

    remote = _remote(clone_root)
    with server.app.app_context():
        main = server._get_project_repo_dir("org/proj", "main", {})
        _git(clone_root, "clone", "-q", str(remote), main)
    cache = server.get_cache()
    monkeypatch.setattr(cloudmap, "get_cache", lambda: cache)
    held = []

    def write(repo, *args):
        held.append(cache.get(server._git_lock_key(repo.working_dir)))
        return {"commit": None, "applied": []}

    monkeypatch.setattr(cloudmap, "_write_cloudmap_sections", write)
    with server.app.app_context():
        cloudmap._apply_cloudmap_sections(
            "org/proj", "main", "cloudmap.yaml", {}, None, None, "", "", "msg"
        )
    assert len(held) == 1 and held[0] is not None
    assert cache.get(server._git_lock_key(main)) is None, "released"


def test_a_pull_under_its_own_git_lock_goes_ahead(clone_root, monkeypatch):
    """A pull made while the same request holds the clone's git lock, as a
    cloudmap write's reading the cloudmap may, pulls instead of waiting on
    itself; the lock stays held for the write."""
    remote = _remote(clone_root)
    with server.app.app_context():
        main = server._get_project_repo_dir("org/proj", "main", {})
        _git(clone_root, "clone", "-q", str(remote), main)
    # also the lock's ttl: a pull waiting on itself fails in this long, and
    # a slow runner's pull mustn't outlast it
    monkeypatch.setattr(server, "_cache_inflight_timeout", 10)
    pulls = []
    monkeypatch.setattr(
        server, "pull", lambda repo, branch, shallow_since=None: pulls.append(branch) or "pulled"
    )
    cache = server.get_cache()
    with server.app.app_context():
        with server.git_lock(cache, main):
            entry = server.CacheEntry("org/proj", "main", "cloudmap.yaml", "load_yaml")
            entry.pull(cache)
            assert cache.get(server._git_lock_key(main)) is not None
    assert pulls == ["main"]
    assert cache.get(server._git_lock_key(main)) is None


def test_a_request_with_a_credential_gets_a_private_clone(clone_root):
    """Any credential, a token alone included, puts a request's clone under
    private/: a write's commit and push there would otherwise land in the
    clone anonymous readers -- and the rust server -- use."""
    root = server.app.config["UNFURL_CLONE_ROOT"]
    with server.app.app_context():
        for args in [{"username": "u"}, {"private_token": "t"}, {"password": "p"}]:
            path = server._get_managed_project_repo_dir("org/proj", "main", args)
            assert os.path.relpath(path, root) == "private/org/proj/main", args
        path = server._get_managed_project_repo_dir("org/proj", "main", {})
        assert os.path.relpath(path, root) == "public/org/proj/main"


@pytest.mark.skipif(
    not os.getenv("UNFURL_TEST_REDIS_URL"), reason="needs UNFURL_TEST_REDIS_URL"
)
def test_a_git_lock_taken_over_isnt_released(monkeypatch, tmp_path):
    """A git lock that lapsed while its holder worked, and another took,
    isn't released by the first: only its own."""
    from flask_caching import Cache

    cache = Cache(
        config={
            "CACHE_TYPE": "RedisCache",
            "CACHE_REDIS_URL": os.environ["UNFURL_TEST_REDIS_URL"],
            "CACHE_KEY_PREFIX": f"test-gitlock-{os.getpid()}-{time.time_ns()}::",
        }
    )
    cache.init_app(server.app)
    key = server._git_lock_key(str(tmp_path))
    assert server._take_git_lock(cache, key)
    cache.set(key, 1)  # it lapsed, and another took it
    server._release_git_lock(cache, key)
    assert cache.get(key) == 1, "another's lock released"
    cache.delete(key)

    assert server._take_git_lock(cache, key)
    server._release_git_lock(cache, key)
    assert cache.get(key) is None, "its own lock not released"


def test_concurrent_pulls_pull_once(clone_root, monkeypatch):
    """Two requests that find a checkout's pull stale at once: one pulls,
    the other waits for it and takes what it left, rather than both
    pulling into one working tree."""
    import threading
    from cachelib import SimpleCache

    remote = _remote(clone_root)
    with server.app.app_context():
        main = server._get_project_repo_dir("org/proj", "main", {})
        _git(clone_root, "clone", "-q", str(remote), main)

    pulls = []

    def slow_pull(repo, branch, shallow_since=None):
        pulls.append(branch)
        time.sleep(0.5)
        return "pulled"

    monkeypatch.setattr(server, "pull", slow_pull)
    # both read the pull's state before either claims it: the race
    both_read = threading.Barrier(2)
    seen = threading.local()

    class RacingCache(SimpleCache):
        def get(self, key):
            value = super().get(key)
            if ":pull:" in key and not getattr(seen, "once", False):
                seen.once = True
                both_read.wait(timeout=5)
            return value

    cache = RacingCache()
    got = []

    def request():
        with server.app.app_context():
            entry = server.CacheEntry("org/proj", "main", "cloudmap.yaml", "load_yaml")
            got.append(entry.pull(cache).working_dir)

    threads = [threading.Thread(target=request) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert pulls == ["main"]
    assert len(got) == 2 and got[0] == got[1]


@pytest.mark.parametrize(
    "tag,pulled_again",
    [
        ("v1.0.0", False),
        ("2.0.0-rc.1", False),
        ("v1", True),
        ("1.2", True),
        ("stable", True),
    ],
)
@pytest.mark.parametrize("cloned", [False, True])
def test_a_version_tag_is_pulled_once(clone_root, monkeypatch, tag, pulled_again, cloned):
    """A clone of a version tag isn't pulled again when its pull is due, but one of a
    tag that isn't a full version is."""
    from cachelib import SimpleCache

    remote = _remote(clone_root)
    _git(remote, "tag", tag)
    monkeypatch.setattr(server, "get_project_url", lambda *a, **kw: str(remote))
    pulls = []
    pull = server.pull
    monkeypatch.setattr(server, "pull", lambda *a: pulls.append(a) or pull(*a))
    with server.app.app_context():
        if not cloned:
            path = server._get_project_repo_dir("org/proj", tag, {})
            _git(clone_root, "clone", "-q", "-b", tag, str(remote), path)
        cache = SimpleCache()

        def pull_when_due():
            entry = server.CacheEntry("org/proj", tag, "cloudmap.yaml", "load_yaml")
            entry.pull(cache, stale_ok_age=0)
            return entry.pull_state

        first = pull_when_due()
        assert len(pulls) == (0 if cloned else 1)
        pulls.clear()
        again = pull_when_due()
        assert bool(pulls) == pulled_again
        assert (first == again == "detached") != pulled_again


def test_a_missing_clone_of_a_version_tag_is_cloned_again(clone_root, monkeypatch):
    """The pull record can outlive the clone, for instance when the server's disk is new."""
    import shutil
    from cachelib import SimpleCache

    remote = _remote(clone_root)
    _git(remote, "tag", "v1.0.0")
    monkeypatch.setattr(server, "get_project_url", lambda *a, **kw: str(remote))
    cache = SimpleCache()
    with server.app.app_context():
        for _ in range(2):
            entry = server.CacheEntry("org/proj", "v1.0.0", "cloudmap.yaml", "load_yaml")
            path = entry.pull(cache, stale_ok_age=120).working_dir
            assert os.path.exists(os.path.join(path, "cloudmap.yaml"))
            assert entry.pull_state == "detached"
            shutil.rmtree(path)


def test_a_moved_version_tag_is_pulled_for_its_commit(clone_root, monkeypatch):
    """A clone of a version tag gets the tag's new commit when a request names it."""
    from cachelib import SimpleCache

    remote = _remote(clone_root)
    _git(remote, "tag", "v1.0.0")
    monkeypatch.setattr(server, "get_project_url", lambda *a, **kw: str(remote))
    cache = SimpleCache()
    monkeypatch.setattr(server, "get_cache", lambda: cache)
    with server.app.app_context():

        def entry():
            return server.CacheEntry("org/proj", "v1.0.0", "cloudmap.yaml", "load_yaml")

        before = entry().pull(cache).revision
        (remote / "later").write_text("later")
        _git(remote, "add", ".")
        _git(remote, "commit", "-q", "-m", "later")
        _git(remote, "tag", "-f", "v1.0.0")
        moved_to = str(Repo(remote).head.commit)
        assert entry().pull(cache, stale_ok_age=0).revision == before

        pulled, repo = entry()._pull_if_missing_commit(moved_to, 0)
        assert pulled and repo.revision == moved_to
        assert entry()._pull_if_missing_commit(moved_to, 0)[0] is False


def test_clone_repo_without_project_id(monkeypatch, tmp_path):
    """A server serving a local path that isn't a repo must fail cleanly.

    `get_project_id_or_abort` lets a request through when UNFURL_SERVE_PATH is set, so it can
    still reach `_stage` -> `_clone_repo` with an empty project_id. There is nothing to
    clone at that point; it must raise UnfurlError (which `_stage` turns into "no repo")
    rather than the FileNotFoundError that `os.makedirs("")` used to raise.
    """
    from unfurl.util import UnfurlError

    monkeypatch.setenv("UNFURL_SERVE_PATH", str(tmp_path))
    monkeypatch.setitem(server.app.config, "UNFURL_CLOUD_SERVER", "https://unfurl.cloud")
    monkeypatch.chdir(tmp_path)  # not a git worktree
    with server.app.app_context():
        with pytest.raises(UnfurlError, match="auth_project"):
            server._clone_repo("", "main", None, {})
        # ... and _stage reports "no repo" instead of propagating
        assert server._stage("", "main", {}, False) is None


def test_get_default_branch_local_project(tmp_path, monkeypatch):
    """A local project's branch comes from its checkout, not the remote's tags.

    A local project is exported from its working directory as-is, so the latest
    remote tag isn't what's being served -- and a developer's clone can be
    shallow, in which case that tag isn't a revision the repo can resolve at
    all. `git rev-list <tag>` then fails and `CacheEntry.set_cache` gives up,
    which silently disables caching for the whole project.
    """
    repo_dir = tmp_path / "std"
    repo_dir.mkdir()
    repo = Repo.init(repo_dir)
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "test@example.com")
        cw.set_value("user", "name", "test")
    (repo_dir / "dummy-ensemble.yaml").write_text("{}\n")
    repo.git.add(A=True)
    repo.git.commit("-m", "init")
    repo.git.tag("v1.0.3")

    def _no_remote_tags(*args, **kw):
        raise AssertionError("must not check remote tags for a local project")

    monkeypatch.setattr(server, "set_version_from_remote_tags", _no_remote_tags)
    monkeypatch.setitem(
        server.app.config, "UNFURL_LOCAL_PROJECTS", {"onecommons/std": str(repo_dir)}
    )

    on_a_branch = repo.active_branch.name
    assert server.get_local_branch("onecommons/std") == on_a_branch
    # a local project reports no default branch: no remote is consulted
    assert server.get_latest_tag_or_default_branch("onecommons/std") == (
        on_a_branch,
        "",
    )

    # A shallow clone of a tag lands on a detached HEAD. Report "HEAD" rather
    # than the tag: every repo can resolve HEAD, but a clone that was made
    # without a tag (or before it existed) can't resolve the tag name.
    repo.git.checkout("v1.0.3")
    assert server.get_local_branch("onecommons/std") == "HEAD"
    assert server.get_latest_tag_or_default_branch("onecommons/std") == ("HEAD", "")
    assert repo.git.rev_list("--max-count=1", "HEAD", "--", "dummy-ensemble.yaml")

    # projects that aren't local still go through remote tag resolution
    assert server.get_local_branch("onecommons/unfurl-types") == ""


def test_export_revision_follows_package_rules(monkeypatch):
    """A project export naming no branch is at the revision a package rule
    pins the package to, as an import of it is; otherwise at its latest tag."""

    def _remote_tags(package, args):
        package.revision = "1.1.1"
        return "main"

    monkeypatch.setattr(server, "set_version_from_remote_tags", _remote_tags)
    monkeypatch.setattr(
        server, "get_project_url", lambda project_id: f"https://unfurl.cloud/{project_id}.git"
    )
    monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_PROJECTS", {})
    # no served project: the environment variable's rules alone
    monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_ENV", None)

    monkeypatch.delenv("UNFURL_PACKAGE_RULES", raising=False)
    assert server.get_latest_tag_or_default_branch("onecommons/std") == ("v1.1.1", "main")

    monkeypatch.setenv("UNFURL_PACKAGE_RULES", "unfurl.cloud/onecommons/std #testing")
    assert server.get_latest_tag_or_default_branch("onecommons/std") == ("testing", "")
    # the rule names another package
    assert server.get_latest_tag_or_default_branch("onecommons/unfurl-types") == ("v1.1.1", "main")

    # a rule mapping the package to another url, or to a local checkout, names no
    # revision of this project
    for rules in [
        "unfurl.cloud/onecommons/* http://gdk.test:3000/onecommons/*#main",
        "unfurl.cloud/onecommons/std /path/to/std#HEAD",
    ]:
        monkeypatch.setenv("UNFURL_PACKAGE_RULES", rules)
        assert server.get_latest_tag_or_default_branch("onecommons/std") == ("v1.1.1", "main")


def test_export_revision_follows_the_projects_package_rules(tmp_path, monkeypatch):
    """Served from a project, an export follows the project's package rules,
    as the imports its LocalEnv makes do, and the environment variable's too."""
    (tmp_path / "unfurl.yaml").write_text(
        """apiVersion: unfurl/v1.0.0
kind: Project
environments:
  defaults:
    repositories:
      unfurl.cloud/onecommons/std:
        url: https://unfurl.cloud/onecommons/std#testing
"""
    )
    monkeypatch.delenv("UNFURL_PACKAGE_RULES", raising=False)
    monkeypatch.setattr(
        server, "set_version_from_remote_tags", lambda package, args: "main"
    )
    monkeypatch.setattr(
        server, "get_project_url", lambda project_id: f"https://unfurl.cloud/{project_id}.git"
    )
    monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_PROJECTS", {})
    monkeypatch.setitem(
        server.app.config,
        "UNFURL_LOCAL_ENV",
        LocalEnv(str(tmp_path), homePath="", can_be_empty=True),
    )
    # the rule names the same repository, without .git
    assert server.get_latest_tag_or_default_branch("onecommons/std") == ("testing", "")

    monkeypatch.setenv("UNFURL_PACKAGE_RULES", "unfurl.cloud/onecommons/unfurl-types #dev")
    monkeypatch.setitem(
        server.app.config,
        "UNFURL_LOCAL_ENV",
        LocalEnv(str(tmp_path), homePath="", can_be_empty=True),
    )
    assert server.get_latest_tag_or_default_branch("onecommons/unfurl-types") == ("dev", "")
    assert server.get_latest_tag_or_default_branch("onecommons/std") == ("testing", "")


@pytest.mark.parametrize(
    "visibility, branch, configured, analyzed",
    [
        ("public", "main", True, True),
        ("public", "feature", True, True),
        ("private", "main", True, False),
        ("public", "main", False, False),
    ],
)
def test_populate_cache_analyzes_exported_files(
    monkeypatch, tmp_path, visibility, branch, configured, analyzed
):
    """A cache miss in populate_cache analyzes the exported files, in the
    checkout it already has, into the server's default cloudmap -- here the
    rust server's worktree; a server without one analyzes nothing."""
    import uuid
    from unittest.mock import MagicMock
    from flask_caching import Cache

    project_id = f"test/populate-{uuid.uuid4().hex}"
    monkeypatch.delenv("UNFURL_SERVE_PATH", raising=False)
    monkeypatch.setitem(server.app.config, "UNFURL_CLOUD_SERVER", "https://unfurl.cloud")
    monkeypatch.setitem(server.app.config, "UNFURL_CLONE_ROOT", str(tmp_path))
    monkeypatch.setitem(
        server.app.config,
        "UNFURL_LOCAL_CLOUDMAP_URL",
        "http://127.0.0.1:8081" if configured else None,
    )

    # the project's checkout, where populate_cache expects it
    project_dir = tmp_path / visibility / project_id / branch
    git_repo = Repo.init(project_dir, initial_branch=branch)
    names = ["ensemble/ensemble.yaml", "a b.yaml", "c.yaml"]
    for name in names:
        (project_dir / name).parent.mkdir(parents=True, exist_ok=True)
        (project_dir / name).write_text("{}")
    git_repo.index.add(names)
    latest_commit = git_repo.index.commit("push").hexsha

    def set_repo(self):
        self.repo = GitRepo(git_repo)
        return self.repo

    monkeypatch.setattr(server.CacheEntry, "_set_project_repo", set_repo)
    monkeypatch.setattr(
        server, "_export_cache_work", lambda entry, commit: (None, {"ok": 1}, True)
    )
    update_cloudmap = MagicMock(return_value={"commit": None, "added": [], "skipped": []})
    import unfurl.server.cloudmap as server_cloudmap_module

    monkeypatch.setattr(server_cloudmap_module, "update_cloudmap", update_cloudmap)
    cache = Cache(config={"CACHE_TYPE": "SimpleCache"})
    cache.init_app(server.app)
    monkeypatch.setattr(server, "_cache", cache)
    client = server.app.test_client()

    def push(files=("ensemble/ensemble.yaml", "a b.yaml")):
        res = client.post(
            "/populate_cache",
            query_string=dict(
                auth_project=project_id,
                latest_commit=latest_commit,
                branch=branch,
                visibility=visibility,
            ),
            json={"files": [{"path": path} for path in files]},
        )
        assert res.status_code == 200, res.get_data(as_text=True)

    push()
    if not analyzed:
        update_cloudmap.assert_not_called()
        return
    update_cloudmap.assert_called_once()
    cloudmap_project, body, update = update_cloudmap.call_args.args
    assert cloudmap_project == ""  # the rust server's worktree
    assert body.analyze == "yes"
    # the update analyzes the checkout populate_cache has
    cloud_map = MagicMock()
    cloud_map.analyze_checkout.return_value.key = "git://unfurl.cloud/x.git"
    update(cloud_map)
    repo_url, repo, pushed_branch, paths = cloud_map.analyze_checkout.call_args.args
    assert repo_url == f"git://unfurl.cloud/{project_id}.git"
    assert os.path.samefile(repo.working_dir, project_dir)
    assert pushed_branch == branch
    assert paths == ["ensemble/ensemble.yaml", "a b.yaml"]

    # the same push again is a cache hit: nothing exported, nothing analyzed
    update_cloudmap.reset_mock()
    push()
    update_cloudmap.assert_not_called()

    # a failed analysis doesn't fail the push
    update_cloudmap.side_effect = RuntimeError("cloudmap unavailable")
    push(["c.yaml"])
    update_cloudmap.assert_called_once()


def test_a_clone_path_never_leaves_the_clone_root(clone_root):
    """The clone a request's project and branch name is always beneath the
    clone root: a branch climbing out of it, absolute, or with an empty
    component, or a symlink leading out, is refused (400 in a request)."""
    from werkzeug.exceptions import HTTPException
    from unfurl.util import UnfurlError

    root = server.app.config["UNFURL_CLONE_ROOT"]
    hostile = [
        ("org/proj", "../../../private/org/other/main"),
        ("org/proj", "/etc"),
        ("org/proj", "a//b"),
        ("org/proj", "."),
        ("../org", "main"),
        ("org/proj", "main\0"),
    ]
    with server.app.test_request_context("/export"):
        for project, branch in hostile:
            with pytest.raises(HTTPException) as refused:
                server._get_managed_project_repo_dir(project, branch, {})
            assert refused.value.response.status_code == 400, (project, branch)
        path = server._get_managed_project_repo_dir("org/proj", "feature/x", {})
        assert os.path.relpath(path, root) == "public/org/proj/feature/x"
        path = server._get_managed_project_repo_dir("org/proj", "", {})
        assert os.path.relpath(path, root) == "public/org/proj"

        outside = clone_root / "outside"
        outside.mkdir()
        os.makedirs(os.path.join(root, "public", "org"))
        os.symlink(outside, os.path.join(root, "public", "org", "linked"))
        with pytest.raises(HTTPException):
            server._get_managed_project_repo_dir("org/linked", "main", {})
    with server.app.app_context():
        with pytest.raises(UnfurlError):
            server._get_managed_project_repo_dir("org/proj", "../../x", {})


def test_an_export_cant_read_another_projects_clone(clone_root):
    """A request for a project its caller may read can't reach another
    project's private clone through its branch."""
    remote = _remote(clone_root)
    with server.app.app_context():
        other = server._get_managed_project_repo_dir(
            "org/other", "main", {"username": "u"}
        )
    _git(clone_root, "clone", "-q", str(remote), other)
    client = server.app.test_client()
    res = client.get(
        "/export",
        query_string={
            "auth_project": "org/proj",
            "branch": "../../../private/org/other/main",
            "format": "blueprint",
        },
    )
    assert res.status_code == 400, res.get_data(as_text=True)


def _request_env(path: str, token: str) -> Tuple[LocalEnv, server.CacheEntry]:
    """A LocalEnv for ``path`` as a request bringing ``token`` loads it."""
    entry = server.CacheEntry(
        "group/project",
        "main",
        "ensemble.yaml",
        "localenv",
        args={"username": "user", "private_token": token},
    )
    local_env = LocalEnv(path, homePath="", can_be_empty=True)
    local_env.make_resolver = ServerCacheResolver.make_factory(entry)
    return local_env, entry


def _import_resolvers(obj: object, seen: Set[int]) -> Iterator[ImportResolver]:
    """The import resolvers reachable from ``obj``."""
    if id(obj) in seen or isinstance(obj, (str, bytes, int, float, type)):
        return
    seen.add(id(obj))
    if isinstance(obj, ImportResolver):
        yield obj
    if isinstance(obj, dict):
        children: Iterable[object] = [*obj.keys(), *obj.values()]
    elif isinstance(obj, (list, tuple, set, frozenset)):
        children = obj
    else:
        children = getattr(obj, "__dict__", {}).values()
    for child in children:
        yield from _import_resolvers(child, seen)


def test_a_cached_manifest_holds_no_request_credentials(tmp_path):
    path = tmp_path / "ensemble.yaml"
    path.write_text(deployment.format("cached"))
    with server.app.test_request_context():
        local_env, _ = _request_env(str(path), "TOKEN-A")
        manifest = local_env.get_manifest(skip_validation=True)
        assert manifest.tosca
        assert manifest.tosca.template.import_resolver.args["private_token"] == "TOKEN-A"
        assert b"TOKEN-A" not in pickle.dumps(manifest, pickle.HIGHEST_PROTOCOL)


def test_a_localenv_pickles_without_the_requests_resolver_factory(tmp_path):
    """The cache pickles a LocalEnv given a request's resolver factory, a
    closure holding the request's credentials, without the factory: with
    Redis, a closure can't be pickled, and the credentials mustn't be."""
    path = tmp_path / "ensemble.yaml"
    path.write_text(deployment.format("cached"))
    with server.app.test_request_context():
        local_env, _ = _request_env(str(path), "TOKEN-A")
        pickled = pickle.dumps(local_env, pickle.HIGHEST_PROTOCOL)
        assert b"TOKEN-A" not in pickled
        assert pickle.loads(pickled).make_resolver is None


def test_a_restored_manifest_resolves_for_the_restoring_request(tmp_path):
    path = tmp_path / "ensemble.yaml"
    path.write_text(deployment.format("cached"))
    with server.app.test_request_context():
        local_env, _ = _request_env(str(path), "TOKEN-A")
        manifest = local_env.get_manifest(skip_validation=True)
        assert manifest.tosca
        original = manifest.tosca.template.import_resolver
        restored = pickle.loads(pickle.dumps(manifest, pickle.HIGHEST_PROTOCOL))
        local_env, entry = _request_env(str(path), "TOKEN-B")
        assert restored._restore(local_env)
        resolvers = list(_import_resolvers(restored, set()))
        assert resolvers
        for resolver in resolvers:
            assert resolver.root_cache_request is entry
            assert resolver.args is entry.args
            assert (resolver.ignoreFileNotFound, resolver.expand, resolver.config) == (
                original.ignoreFileNotFound,
                original.expand,
                original.config,
            )


def test_a_nested_relative_import_is_named_from_its_repositorys_root(
    clone_root, monkeypatch, tmp_path
):
    """A type a repository's file imports through a path relative to that file
    (``aws/compute.yaml`` importing ``../generic_types.yaml`` or ``storage.yaml``)
    is named from the repository's root, so a patch of an environment that
    uses it writes an import of that file the loader accepts."""
    from unfurl.server import cache as server_cache
    from unfurl.server.endpoints import _apply_environment_patch
    from unfurl import to_json

    lib = clone_root / "lib"
    (lib / "aws").mkdir(parents=True)
    (lib / "generic_types.yaml").write_text(
        """tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  Volume:
    derived_from: tosca.nodes.Root
  SMTPServer:
    derived_from: tosca.nodes.Root
"""
    )
    (lib / "aws" / "storage.yaml").write_text(
        """tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  Bucket:
    derived_from: tosca.nodes.Root
"""
    )
    (lib / "aws" / "compute.yaml").write_text(
        """tosca_definitions_version: tosca_simple_unfurl_1_0_0
imports:
  - file: ../generic_types.yaml
  - file: storage.yaml
  - file: mail.py
node_types:
  EBSVolume:
    derived_from: Volume
"""
    )
    # a chain of modules in a subdirectory: mail.py imports smtp.py, which imports base.py
    (lib / "aws" / "base.py").write_text(
        "import tosca\n\n\nclass RelayBase(tosca.nodes.Root):\n    pass\n"
    )
    (lib / "aws" / "smtp.py").write_text(
        "from .base import RelayBase\n\n\nclass SMTPRelay(RelayBase):\n    pass\n"
    )
    (lib / "aws" / "mail.py").write_text(
        "from .smtp import SMTPRelay\n\n\nclass MailRelay(SMTPRelay):\n    pass\n"
    )
    _git(lib, "init", "-q", "-b", "main")
    _git(lib, "add", ".")
    _git(lib, "commit", "-q", "-m", "first")
    monkeypatch.setitem(server.app.config, "CACHE_TYPE", "simple")
    monkeypatch.setitem(server.app.config, "CACHE_DEFAULT_PULL_TIMEOUT", 120)
    monkeypatch.setitem(server.app.config, "UNFURL_GUI_MODE", None)
    monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_PROJECTS", {})
    monkeypatch.setattr(server_cache, "get_cache", server.get_cache)
    monkeypatch.setenv("UNFURL_SKIP_UPSTREAM_CHECK", "1")
    with server.app.app_context():
        # the server's clone, which no repository of the project's holds
        clone = server._get_project_repo_dir("org/lib", "main", {})
    _git(clone_root, "clone", "-q", str(lib), clone)

    project = tmp_path / "dashboard"
    project.mkdir()
    (project / "unfurl.yaml").write_text(
        """apiVersion: unfurl/v1.0.0
kind: Project
environments:
  defaults:
    repositories:
      lib:
        url: https://unfurl.cloud/org/lib.git#main
  both:
    imports:
      - file: generic_types.yaml
        repository: lib
        namespace_prefix: both
      - file: aws/compute.yaml
        repository: lib
        namespace_prefix: both
    instances:
      mail:
        type: both.SMTPServer
      volume:
        type: both.EBSVolume
  nested:
    imports:
      - file: aws/compute.yaml
        repository: lib
        namespace_prefix: nested
    instances:
      mail:
        type: nested.SMTPServer
      bucket:
        type: nested.Bucket
      relay:
        type: nested.MailRelay
"""
    )
    _git(project, "init", "-q", "-b", "main")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "first")

    def request_env() -> LocalEnv:
        entry = server.CacheEntry(
            "org/dashboard", "main", "unfurl.yaml", "environments"
        )
        local_env = LocalEnv(str(project), homePath="", can_be_empty=True)
        local_env.make_resolver = ServerCacheResolver.make_factory(entry)
        return local_env

    namespaces: Dict[str, List[str]] = {}
    to_environment = to_json._to_environment

    def record_namespaces(manifest, *args):
        assert manifest.tosca and manifest.tosca.topology
        custom_defs = manifest.tosca.topology.topology_template.custom_defs
        namespaces[manifest.localEnv.manifest_environment_name] = list(
            custom_defs.all_namespaces
        )
        return to_environment(manifest, *args)

    monkeypatch.setattr(to_json, "_to_environment", record_namespaces)

    def export() -> dict:
        return to_json.to_environments(request_env())

    with server.app.test_request_context():
        exported = export()
        types = exported["ResourceType"]
        environments = exported["DeploymentEnvironment"]
        assert (
            "Volume@unfurl.cloud/org/lib:generic_types"
            in types["EBSVolume@unfurl.cloud/org/lib:aws/compute"]["extends"]
        )
        for name in ["both", "nested"]:
            mail = environments[name]["instances"]["mail"]
            assert mail["type"] == "SMTPServer@unfurl.cloud/org/lib:generic_types"
        bucket = environments["nested"]["instances"]["bucket"]
        assert bucket["type"] == "Bucket@unfurl.cloud/org/lib:aws/storage"
        relay = environments["nested"]["instances"]["relay"]
        assert relay["type"] == "MailRelay@unfurl.cloud/org/lib:aws/mail"
        assert types[relay["type"]]["_sourceinfo"]["file"] == "aws/mail.py"
        # mail.py's import, and the converted smtp.yaml's, are named from the root too
        assert types[relay["type"]]["extends"][1:3] == [
            "SMTPRelay@unfurl.cloud/org/lib:aws/__pycache__/smtp",
            "RelayBase@unfurl.cloud/org/lib:aws/__pycache__/base",
        ]
        # one namespace for generic_types.yaml, however it was imported
        assert [n for n in namespaces["both"] if "generic_types" in n] == [
            "unfurl.cloud/org/lib:generic_types"
        ]

        # as the client sends environments back: each template with its type's _sourceinfo
        patch = []
        for name in ["both", "nested"]:
            env = dict(environments[name], __typename="DeploymentEnvironment")
            for template in env["instances"].values():
                template["_sourceinfo"] = types[template["type"]]["_sourceinfo"]
            patch.append(env)
        local_env = LocalEnv(str(project), homePath="", can_be_empty=True)
        assert local_env.project
        _apply_environment_patch(patch, local_env)
        local_env.project.localConfig.config.save()
        patched = local_env.project.localConfig.config.config["environments"]
        assert [i["file"] for i in patched["both"]["imports"]] == [
            "generic_types.yaml",
            "aws/compute.yaml",
        ]
        assert patched["nested"]["imports"][1:] == [
            dict(
                file="generic_types.yaml", namespace_prefix="nested", repository="lib"
            ),
            dict(file="aws/storage.yaml", namespace_prefix="nested", repository="lib"),
            dict(file="aws/mail.py", namespace_prefix="nested", repository="lib"),
        ]
        environments = export()["DeploymentEnvironment"]
        assert "error" not in environments["both"]
        assert "error" not in environments["nested"]
