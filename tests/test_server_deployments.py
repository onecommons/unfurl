import json
import os
import time
import pytest
import requests
import unittest.mock
from typing import List
from click.testing import CliRunner
from git import Repo
from unfurl.localenv import LocalEnv
from unfurl.repo import GitRepo
from unfurl.server import endpoints as server_endpoints
from unfurl.server import serve as server
from unfurl.yamlloader import yaml
from tests.server_utils import (
    RERUN_ON_SERVER_ERROR,
    HOST,
    UNFURL_TEST_REDIS_URL,
    _assert_commit,
    _dump_server_logs,
    _get_latest_commit,
    _post_write,
    _terminate_process,
    _variant_prefix,
    _wait_for_new_commit,
    _wait_for_queue,
    ENSEMBLE_STUB,
    commit_foo,
    delete_ensemble_in_process,
    delete_patch,
    deployment,
    git_status,
    init_ensembles_project,
    patch,
    runner,
    server_env,
    set_up_deployment,
    tracked_files,
)

pytestmark = RERUN_ON_SERVER_ERROR


@unittest.skipIf("slow" in os.getenv("UNFURL_TEST_SKIP", ""), "UNFURL_TEST_SKIP set")
@pytest.mark.parametrize("server_env", server_env)
def test_server_update_deployment(server_env):
    runner = CliRunner()
    with runner.isolated_filesystem():
        p = None
        try:
            initial_deployment = deployment.format("initial")
            p, port, last_commit = set_up_deployment(
                runner,
                initial_deployment,
                server_env=server_env,
                name="update-deployment",
            )

            target_patch = patch.format("target")
            queueid = 0
            res = _post_write(
                f"http://{HOST}:{port}/update_ensemble?auth_project=remote",
                {"patch": json.loads(target_patch), "latest_commit": last_commit},
                server_env,
                queueid=queueid,
            )
            new_commit, queueid = _assert_commit(res, last_commit, server_env)
            # For queue-rust, new_commit may be None (only queueid returned).
            if new_commit:
                last_commit = new_commit

            if server_env == "queue-rust":
                # Don't pre-wait for the worker — let the rust proxy resolve
                # the queue itself by passing the queueid + the pre-commit
                # latest_commit.  This exercises resolve_queued_request's
                # check → kick_worker → poll-loop → UseNewCommit path, which
                # is otherwise dead code in the test suite (every other test
                # either drops the queueid or waits the queue out first).
                res = requests.get(
                    f"http://{HOST}:{port}/export",
                    params={
                        "auth_project": "remote",
                        # The queue key is per branch, so a queueid
                        # without one cannot be resolved and is refused.
                        "branch": "main",
                        "latest_commit": last_commit,  # old commit
                        "queueid": queueid,
                        "format": "deployment",
                    },
                    timeout=15,
                )
            else:
                _wait_for_queue(server_env)
                res = requests.get(
                    f"http://{HOST}:{port}/export",
                    params={
                        "auth_project": "remote",
                        "latest_commit": last_commit,  # enable caching but just get the latest in the cache
                        "format": "deployment",
                    },
                )
            assert res.status_code == 200
            assert (
                res.json()["ResourceTemplate"]["container_service"]["properties"][0][
                    "name"
                ]
                == "container"
            )

            # An update_ensemble with a stale/wrong latest_commit must be rejected
            # synchronously with 409 CONFLICT:
            #   * no-redis / redis / redis-rust → Python's localenv check fails
            #     (repo.revision != latest_commit).
            #   * queue-rust → inc_queueid sees a missing queue key for the bogus
            #     commit with queueid > 0 and returns "error" from the Rust proxy.
            stale_commit = "0" * 40
            stale_res = _post_write(
                f"http://{HOST}:{port}/update_ensemble?auth_project=remote",
                {
                    "patch": json.loads(target_patch),
                    "latest_commit": stale_commit,
                },
                server_env,
                queueid=queueid,
            )
            assert stale_res.status_code == 409, (
                f"expected 409 CONFLICT for stale latest_commit "
                f"(server_env={server_env}, queueid={queueid}); "
                f"got {stale_res.status_code}: {stale_res.text}"
            )

            os.chdir("remote")
            # server pushes to remote.git which needs to be a bare repository
            # so pull from there to verify the push
            assert not os.waitstatus_to_exitcode(os.system("git pull ../remote.git"))

            with open("ensemble/ensemble.yaml", "r") as f:
                data = yaml.load(f.read())
                assert (
                    (
                        data["spec"]["service_template"]["topology_template"][
                            "node_templates"
                        ]["container_service"]["properties"]["container"][
                            "environment"
                        ]["VAR"]
                    )
                    == "target"
                )

            # test that the server recovers from a bad repo before trying to patch
            # by creating a conflict between the server's local repo and the remote repo
            commit_foo("bar")
            # push to remote.git
            assert not os.waitstatus_to_exitcode(os.system("git push ../remote.git"))
            client_repo = GitRepo(Repo.init("."))
            last_commit = client_repo.revision

            os.chdir("../server/public/remote")
            commit_foo("foo")
            os.chdir("../../../remote")

            # test deleting
            # For queue-rust, reset queueid since last_commit changed (new key).
            queueid = 0
            res = _post_write(
                f"http://{HOST}:{port}/update_ensemble?auth_project=remote",
                {
                    "patch": json.loads(delete_patch),
                    "latest_commit": last_commit,
                },
                server_env,
                queueid=queueid,
            )
            new_commit, queueid = _assert_commit(res, last_commit, server_env)
            if new_commit:
                last_commit = new_commit

            if server_env == "queue-rust":
                last_commit = _wait_for_new_commit("../remote.git", last_commit)
            else:
                _wait_for_queue(server_env)

            # server pushes to remote.git which needs to be a bare repository
            # so pull from there to verify the push
            assert not os.waitstatus_to_exitcode(os.system("git pull  ../remote.git"))
            with open("ensemble/ensemble.yaml", "r") as f:
                data = yaml.load(f.read())
                assert not data["spec"]["service_template"]["topology_template"][
                    "node_templates"
                ]

            provider_patch = [
                {
                    "name": "gcp",
                    "primary_provider": {
                        "name": "primary_provider",
                        "type": "unfurl.relationships.ConnectsTo.GoogleCloudProject",
                        "__typename": "ResourceTemplate",
                    },
                    "connections": {
                        "primary_provider": {
                            "name": "primary_provider",
                            "type": "unfurl.relationships.ConnectsTo.GoogleCloudProject",
                            "__typename": "ResourceTemplate",
                        }
                    },
                    "__typename": "DeploymentEnvironment",
                }
            ]
            # For queue-rust, reset queueid since last_commit changed again.
            queueid = 0
            res = _post_write(
                f"http://{HOST}:{port}/create_provider?auth_project=remote",
                {
                    "environment": "gcp",
                    "deployment_blueprint": None,
                    "deployment_path": "environments/gcp/primary_provider",
                    "patch": provider_patch,
                    "commit_msg": "Create environment gcp",
                    "latest_commit": last_commit,
                },
                server_env,
                queueid=queueid,
            )
            new_commit, queueid = _assert_commit(res, last_commit, server_env)
            if new_commit:
                last_commit = new_commit

            # We're in the local "remote" clone here; the bare repo we want
            # to poll is at "../remote.git" relative to cwd.
            if server_env == "queue-rust":
                last_commit = _wait_for_new_commit("../remote.git", last_commit)
            else:
                _wait_for_queue(server_env)

            assert not os.waitstatus_to_exitcode(
                os.system("git pull --commit --no-edit origin main")
            )
            with open("unfurl.yaml", "r") as f:
                contents = f.read()
                data = yaml.load(contents)
                # check that the environment was added and an ensemble was created
                assert data.get("environments") is not None, (
                    f"missing 'environments' in unfurl.yaml ({server_env}); "
                    f"file contents:\n{contents}"
                )
                assert (
                    data["environments"]["gcp"]["connections"]["primary_provider"][
                        "type"
                    ]
                    == "unfurl.relationships.ConnectsTo.GoogleCloudProject"
                )
                assert data["ensembles"][-1]["alias"] == "primary_provider", data

            res = requests.post(
                f"http://{HOST}:{port}/clear_project_file_cache?auth_project=remote",
            )
            # Two keys are cleared: 'remote:pull:server/public/remote/main'
            # and 'remote:main:ensemble/ensemble.yaml:localenv'.
            assert res.status_code == 200, res.content
            assert res.json()["cleared"] == 2, res.content

        finally:
            if p:
                _terminate_process(p)


def _read_sse(url, params, timeout=25):
    """Read `data:` frames from an SSE response until its terminal one.

    Returns the decoded payloads in order. Stops at `status: done` rather
    than at EOF so a server that forgot to close cannot hang the test.
    """
    frames = []
    with requests.get(url, params=params, stream=True, timeout=timeout) as res:
        assert res.status_code == 200, res.text
        for line in res.iter_lines(decode_unicode=True):
            if not line or not line.startswith("data:"):
                continue
            frames.append(json.loads(line[len("data:") :].strip()))
            if frames[-1].get("status") == "done":
                break
    return frames


@unittest.skipIf("slow" in os.getenv("UNFURL_TEST_SKIP", ""), "UNFURL_TEST_SKIP set")
def test_events_reports_a_real_queued_write():
    """`/events` reports a queued write settling, end to end.

    The whole chain rather than a planted Redis key: a real write is
    queued by the rust proxy, drained by its batch worker, applied and
    committed by Python, and the commit recorded by ``_update_queue_key``
    -- and the event's ``new_commit`` is checked against what the bare
    repo actually ends up at.

    Deliberately never calls ``/export``. The old path already notifies a
    client by blocking its read, so a test that exported first would pass
    whether or not the subscription did anything.

    Also the cross-language check on the queue key's shape: the watch
    names a branch, so an event only arrives if the key rust builds is
    the key ``_update_queue_key`` wrote. The two are constructed in
    different languages from the same parts, and nothing else would
    notice them drifting.
    """
    if os.getenv("UNFURL_TEST_RUST_SERVER") == "0":
        pytest.skip("/events is served by the rust proxy, which is disabled")
    server_env = "queue-rust"
    runner = CliRunner()
    with runner.isolated_filesystem():
        p = None
        try:
            p, port, last_commit = set_up_deployment(
                runner,
                deployment.format("initial"),
                server_env=server_env,
                name="events",
            )

            res = _post_write(
                f"http://{HOST}:{port}/update_ensemble?auth_project=remote",
                {
                    "patch": json.loads(patch.format("target")),
                    "latest_commit": last_commit,
                },
                server_env,
                queueid=0,
            )
            _, queueid = _assert_commit(res, last_commit, server_env)
            assert queueid, f"expected a queueid from the queued write: {res.json()}"

            frames = _read_sse(
                f"http://{HOST}:{port}/events",
                params={
                    "auth_project": "remote",
                    # Repeated param, `{branch}:{latest_commit}:{queueid}`.
                    "watch": [f"main:{last_commit}:{queueid}"],
                },
            )

            settled = [f for f in frames if f.get("status") == "ok"]
            assert len(settled) == 1, frames
            event = settled[0]
            assert event["branch"] == "main", event
            assert event["latest_commit"] == last_commit, event
            assert event["queueid"] == queueid, event
            assert event["new_commit"] != last_commit, event
            # The commit the client is sent to is the one the write
            # actually produced, not merely a plausible-looking value.
            assert event["new_commit"] == _get_latest_commit(), (
                event,
                _get_latest_commit(),
            )
            assert frames[-1] == {"status": "done"}, frames

        finally:
            if p:
                _terminate_process(p)


@unittest.skipIf("slow" in os.getenv("UNFURL_TEST_SKIP", ""), "UNFURL_TEST_SKIP set")
@pytest.mark.parametrize("server_env", server_env)
def test_update_environment(server_env):
    """POST /update_environment adds an environment to unfurl.yaml."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        p = None
        try:
            p, port, last_commit = set_up_deployment(
                runner,
                deployment.format("initial"),
                server_env=server_env,
                name="update-env",
            )

            env_patch = [{"name": "staging", "__typename": "DeploymentEnvironment"}]
            res = _post_write(
                f"http://{HOST}:{port}/update_environment?auth_project=remote",
                {"patch": env_patch, "latest_commit": last_commit},
                server_env,
            )
            new_commit, _ = _assert_commit(res, last_commit, server_env)
            # cwd is still the test sandbox root → bare repo is "remote.git".
            if server_env == "queue-rust":
                last_commit = _wait_for_new_commit("remote.git", last_commit)
            else:
                _wait_for_queue(server_env)

            os.chdir("remote")
            os.system("git pull ../remote.git")
            # For queue-rust the synchronous response carries only a
            # queueid, not the eventual commit hash, so look it up from
            # the local checkout after the queue has drained.  Other
            # variants already get a real commit from the response.
            if not new_commit:
                new_commit = GitRepo(Repo(".")).revision
            with open("unfurl.yaml") as f:
                data = yaml.load(f.read())
            envs = data.get("environments", {})
            if envs is None:
                _dump_server_logs(p, "update-env")
            assert envs and "staging" in envs, data

            # Error: reserved environment name
            bad_patch = [{"name": "tasks", "__typename": "DeploymentEnvironment"}]
            res = requests.post(
                f"http://{HOST}:{port}/update_environment?auth_project=remote",
                json={
                    "patch": bad_patch,
                    "latest_commit": new_commit,
                    "branch": "main",
                },
            )
            assert res.status_code == 400
            assert res.json()["code"] == "BAD_REQUEST"
            assert "reserved" in res.json()["message"]

            # Error: a write that names no branch, rejected rather than applied
            # to `main`. Sent through `_post_write` so the queue-rust variant
            # carries a queueid and takes the rust proxy's queue path: that is
            # the case the proxy has to reject itself, because a queued write is
            # answered before python ever sees it, so a later rejection would
            # reach nobody. (Without a queueid the write is proxied and python
            # answers.) Both servers report errors as `ErrorResponse`, so the
            # same assertions hold whichever one answered.
            res = _post_write(
                f"http://{HOST}:{port}/update_environment?auth_project=remote",
                {"patch": [], "latest_commit": new_commit, "branch": ""},
                server_env,
            )
            assert res.status_code == 400, res.text
            assert res.json()["code"] == "BAD_REQUEST", res.text
            assert "branch" in res.json()["message"], res.text
        finally:
            _dump_server_logs(p, "update-env")
            if p:
                _terminate_process(p)


@unittest.skipIf("slow" in os.getenv("UNFURL_TEST_SKIP", ""), "UNFURL_TEST_SKIP set")
@pytest.mark.parametrize("server_env", server_env)
def test_delete_environment(server_env):
    """POST /delete_environment removes a previously created environment from unfurl.yaml."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        p = None
        try:
            p, port, last_commit = set_up_deployment(
                runner,
                deployment.format("initial"),
                server_env=server_env,
                name="delete-env",
            )

            # First create the environment
            queueid = 0
            env_patch = [{"name": "staging", "__typename": "DeploymentEnvironment"}]
            res = _post_write(
                f"http://{HOST}:{port}/update_environment?auth_project=remote",
                {"patch": env_patch, "latest_commit": last_commit},
                server_env,
                queueid=queueid,
            )
            new_commit, new_queueid = _assert_commit(res, last_commit, server_env)
            if new_commit:
                last_commit = new_commit
            if new_queueid is not None:
                queueid = new_queueid

            # Now delete it
            del_patch = [
                {"name": "staging", "__typename": "DeploymentEnvironment", "__deleted": True}
            ]
            res = _post_write(
                f"http://{HOST}:{port}/delete_environment?auth_project=remote",
                {"patch": del_patch, "latest_commit": last_commit},
                server_env,
                queueid=queueid,
            )
            _assert_commit(res, last_commit, server_env)
            # The rust-log assertion below needs the batch to have been
            # forwarded to Python.  Active-poll on the bare repo so this
            # finishes as soon as `_push_changes` commits.
            if server_env == "queue-rust":
                last_commit = _wait_for_new_commit("remote.git", last_commit)
            else:
                _wait_for_queue(server_env)

            # Verify both patches were batched together in a single batch_patch call.
            if server_env == "queue-rust":
                assert p._rust_log_file
                with open(p._rust_log_file) as f:
                    rust_log = f.read()
                assert "requests=2" in rust_log, (
                    f"expected requests=2 in Rust log:\n{rust_log[-2000:]}"
                )

            os.chdir("remote")
            os.system("git pull ../remote.git")
            with open("unfurl.yaml") as f:
                data = yaml.load(f.read())
            assert "staging" not in data.get("environments", {}), data
        finally:
            _dump_server_logs(p, "delete-env")
            if p:
                _terminate_process(p)


@unittest.skipIf("slow" in os.getenv("UNFURL_TEST_SKIP", ""), "UNFURL_TEST_SKIP set")
@pytest.mark.parametrize("server_env", server_env)
def test_delete_deployment(server_env):
    """POST /delete_deployment removes an ensemble registration from unfurl.yaml."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        p = None
        try:
            p, port, last_commit = set_up_deployment(
                runner,
                deployment.format("initial"),
                server_env=server_env,
                name="delete-deployment",
            )

            # Create a provider so there is a registered deployment path to delete
            queueid = 0
            provider_patch = [{"name": "gcp", "__typename": "DeploymentEnvironment"}]
            res = _post_write(
                f"http://{HOST}:{port}/create_provider?auth_project=remote",
                {
                    "environment": "gcp",
                    "deployment_path": "environments/gcp/primary_provider",
                    "patch": provider_patch,
                    "latest_commit": last_commit,
                },
                server_env,
                queueid=queueid,
            )
            new_commit, new_queueid = _assert_commit(res, last_commit, server_env)
            if new_commit:
                last_commit = new_commit
            if new_queueid is not None:
                queueid = new_queueid

            # Remove the ensemble registration via /delete_deployment
            del_patch = [
                {
                    "name": "environments/gcp/primary_provider",
                    "__typename": "DeploymentPath",
                    "__deleted": True,
                }
            ]
            res = _post_write(
                f"http://{HOST}:{port}/delete_deployment?auth_project=remote",
                {"patch": del_patch, "latest_commit": last_commit},
                server_env,
                queueid=queueid,
            )
            _assert_commit(res, last_commit, server_env)
            # Active-poll for the new commit instead of a flat sleep.
            if server_env == "queue-rust":
                last_commit = _wait_for_new_commit("remote.git", last_commit)
            else:
                _wait_for_queue(server_env)

            # Verify both patches were batched together in a single batch_patch call.
            if server_env == "queue-rust":
                assert p._rust_log_file
                with open(p._rust_log_file) as f:
                    rust_log = f.read()
                assert "requests=2" in rust_log, (
                    f"expected requests=2 in Rust log:\n{rust_log[-2000:]}"
                )

            os.chdir("remote")
            os.system("git pull ../remote.git")
            with open("unfurl.yaml") as f:
                data = yaml.load(f.read())
            ensemble_files = [e.get("file", "") for e in data.get("ensembles", [])]
            assert not any("primary_provider" in f for f in ensemble_files), (
                ensemble_files,
                data,
            )
        finally:
            _dump_server_logs(p, "delete-deployment")
            if p:
                _terminate_process(p)


@unittest.skipIf("slow" in os.getenv("UNFURL_TEST_SKIP", ""), "UNFURL_TEST_SKIP set")
@pytest.mark.parametrize("server_env", server_env)
def test_delete_ensemble(server_env):
    """POST /delete_ensemble removes the registration and the ensemble's files in one commit."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        p = None
        try:
            p, port, last_commit = set_up_deployment(
                runner,
                deployment.format("initial"),
                server_env=server_env,
                name="delete-ensemble",
            )
            res = _post_write(
                f"http://{HOST}:{port}/create_ensemble?auth_project=remote",
                {
                    "patch": [],
                    "deployment_path": "deployments/new-app",
                    "latest_commit": last_commit,
                },
                server_env,
                queueid=0,
            )
            _assert_commit(res, last_commit, server_env)
            if server_env == "queue-rust":
                last_commit = _wait_for_new_commit("remote.git", last_commit)
            else:
                last_commit = res.json()["commit"]

            res = _post_write(
                f"http://{HOST}:{port}/delete_ensemble?auth_project=remote",
                {
                    "latest_commit": last_commit,
                    "patch": [
                        {
                            "__typename": "DeploymentPath",
                            "name": "deployments/new-app",
                            "__deleted": True,
                        }
                    ],
                },
                server_env,
            )
            _assert_commit(res, last_commit, server_env)
            if server_env == "queue-rust":
                _wait_for_new_commit("remote.git", last_commit)
            else:
                deleted = res.json()["deleted_ensembles"]
                assert len(deleted) == 1 and deleted[0]["kept_reason"] == "", deleted
                assert deleted[0]["files_deleted"] >= 1, deleted
                assert res.json()["commit"] == _get_latest_commit("remote.git")

            remote = Repo("remote")
            remote.git.pull("-q", "../remote.git", "main")
            changed = remote.git.show("--name-only", "--format=", "HEAD").split("\n")
            assert "unfurl.yaml" in changed, changed
            assert "deployments/new-app/ensemble.yaml" in changed, changed
            assert not os.path.exists("remote/deployments/new-app")
            with open("remote/unfurl.yaml") as f:
                data = yaml.load(f.read())
            files = [e.get("file", "") for e in data.get("ensembles") or []]
            assert not any("new-app" in f for f in files), files
        finally:
            _dump_server_logs(p, "delete-ensemble")
            if p:
                _terminate_process(p)


@unittest.skipIf("slow" in os.getenv("UNFURL_TEST_SKIP", ""), "UNFURL_TEST_SKIP set")
@pytest.mark.parametrize("server_env", server_env)
def test_create_ensemble(server_env):
    """POST /create_ensemble creates a new ensemble at the given deployment path."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        p = None
        try:
            p, port, last_commit = set_up_deployment(
                runner,
                deployment.format("initial"),
                server_env=server_env,
                name="create-ensemble",
            )

            res = _post_write(
                f"http://{HOST}:{port}/create_ensemble?auth_project=remote",
                {
                    "patch": [],
                    "deployment_path": "deployments/new-app",
                    "latest_commit": last_commit,
                },
                server_env,
                queueid=0,
            )
            _assert_commit(res, last_commit, server_env)
            # cwd is the sandbox root → bare repo is "remote.git".
            if server_env == "queue-rust":
                last_commit = _wait_for_new_commit("remote.git", last_commit)
            else:
                _wait_for_queue(server_env)

            os.chdir("remote")
            os.system("git pull ../remote.git")
            assert os.path.exists("deployments/new-app/ensemble.yaml"), os.listdir(".")
        finally:
            _dump_server_logs(p, "create-ensemble")
            if p:
                _terminate_process(p)


@unittest.skipIf("slow" in os.getenv("UNFURL_TEST_SKIP", ""), "UNFURL_TEST_SKIP set")
@pytest.mark.parametrize("server_env", server_env)
@pytest.mark.parametrize("environment", ["defaults", "staging"])
def test_a_deployment_is_created_in_an_environment_the_clone_lacks(
    server_env, environment
):
    """The server's clone lacks the gitignored local/unfurl.yaml, where a new
    project keeps ``defaults``, and its unfurl.yaml's ``environments:`` is
    empty: a deployment is created in ``defaults``, which the local config
    the server creates supplies, or in an environment it adds."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        p = None
        try:
            p, port, last_commit = set_up_deployment(
                runner,
                deployment.format("initial"),
                server_env=server_env,
                name="create-in-" + environment,
            )
            res = _post_write(
                f"http://{HOST}:{port}/create_ensemble?auth_project=remote",
                {
                    "patch": [],
                    "deployment_path": "deployments/new-app",
                    "environment": environment,
                    "latest_commit": last_commit,
                },
                server_env,
            )
            _assert_commit(res, last_commit, server_env)
            if server_env == "queue-rust":
                _wait_for_new_commit("remote.git", last_commit)
            os.chdir("remote")
            os.system("git pull ../remote.git")
            with open("unfurl.yaml") as f:
                project = yaml.load(f.read())
            (created,) = [
                e for e in project["ensembles"] if e["file"].startswith("deployments/")
            ]
            assert created["environment"] == environment
            if environment != "defaults":
                assert environment in project["environments"]
        finally:
            _dump_server_logs(p, "create-in-" + environment)
            if p:
                _terminate_process(p)


@unittest.skipIf("slow" in os.getenv("UNFURL_TEST_SKIP", ""), "UNFURL_TEST_SKIP set")
def test_a_write_after_a_batch_on_a_dirty_tree_isnt_a_conflict():
    """A batch against ``<head>-dirty`` commits nothing, because the tree is
    dirty, and records the queue key's own commit string, so the rust
    proxy admits the next write against it, queueid 0 included."""
    if "queue-rust" not in server_env:
        pytest.skip("needs the rust write queue: UNFURL_TEST_REDIS_URL, rust server")
    import redis as _redis

    runner = CliRunner()
    with runner.isolated_filesystem():
        p = None
        try:
            p, port, last_commit = set_up_deployment(
                runner,
                deployment.format("initial"),
                server_env="queue-rust",
                name="dirty-queue",
            )
            base = f"http://{HOST}:{port}"
            # clones the project for the server
            res = requests.get(
                f"{base}/export?format=deployment&auth_project=remote"
                f"&branch=main&latest_commit={last_commit}"
            )
            assert res.status_code == 200, res.text
            # as a dry-run deploy leaves the dashboard's ensemble
            clone = os.path.join("server", "public", "remote", "main")
            with open(os.path.join(clone, "ensemble", "ensemble.yaml"), "a") as f:
                f.write("\n# left uncommitted\n")
            dirty = f"{last_commit}-dirty"
            url = f"{base}/update_ensemble?auth_project=remote"

            def write(title):
                return _post_write(
                    url,
                    {
                        "patch": [
                            {
                                "name": "container_service",
                                "__typename": "ResourceTemplate",
                                "title": title,
                            }
                        ],
                        "latest_commit": dirty,
                    },
                    "queue-rust",
                    queueid=0,
                )

            res = write("first")
            assert res.status_code == 200, res.text
            client = _redis.Redis.from_url(UNFURL_TEST_REDIS_URL)
            key = f"{_variant_prefix('dirty-queue-queue-rust')}queue:remote:main:{dirty}"
            deadline = time.time() + 15
            while time.time() < deadline:
                recorded = (client.get(key) or b"").decode()
                if "," in recorded:  # the batch's outcome, not a bare counter
                    break
                time.sleep(0.25)
            assert recorded == f"{dirty},1", recorded
            res = write("second")
            assert res.status_code == 200, res.text
        finally:
            _dump_server_logs(p, "dirty-queue")
            if p:
                _terminate_process(p)


@unittest.skipIf("slow" in os.getenv("UNFURL_TEST_SKIP", ""), "UNFURL_TEST_SKIP set")
@pytest.mark.parametrize("server_env", server_env)
def test_connecting_to_a_service_commits_its_external_ensemble(server_env):
    """A template given an ``_importinfo`` adds the ensemble it imports
    from to the deployment, under a name no deployment of the project has,
    and the deployment still exports when that ensemble can't be fetched."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        p = None
        try:
            p, port, last_commit = set_up_deployment(
                runner,
                deployment.format("initial"),
                server_env=server_env,
                name="importinfo",
            )
            url = f"http://{HOST}:{port}/update_ensemble?auth_project=remote"
            connected = {
                "__typename": "ResourceTemplate",
                "name": "app",
                "type": "tosca.nodes.Root",
                "directives": ["select"],
                # the project's deployment is at ensemble/ensemble.yaml
                "imported": "ensemble:the_app",
                "_importinfo": {
                    # nothing listens there
                    "url": "git://127.0.0.1:9/feb20a/dashboard.git#:ensemble/ensemble.yaml"
                },
            }

            # proxied without a queueid, so python answers
            refused = {
                **connected,
                "_importinfo": {"url": "file:///etc#:passwd"},
            }
            res = requests.post(
                url,
                json={"patch": [refused], "latest_commit": last_commit, "branch": "main"},
            )
            assert res.status_code == 400, res.text
            assert "_importinfo" in res.json()["message"], res.text

            res = _post_write(
                url, {"patch": [connected], "latest_commit": last_commit}, server_env
            )
            new_commit, _ = _assert_commit(res, last_commit, server_env)
            if server_env == "queue-rust":
                new_commit = _wait_for_new_commit("remote.git", last_commit)

            res = requests.get(
                f"http://{HOST}:{port}/export?format=deployment&auth_project=remote"
                f"&branch=main&deployment_path=ensemble&latest_commit={new_commit}"
            )
            assert res.status_code == 200, res.text

            os.chdir("remote")
            os.system("git pull ../remote.git")
            with open("ensemble/ensemble.yaml") as f:
                ensemble = yaml.load(f.read())
            assert ensemble["environment"]["external"] == {
                "ensemble1": {
                    "manifest": {
                        "file": "ensemble/ensemble.yaml",
                        "repository": "dashboard",
                    }
                }
            }
            service_template = ensemble["spec"]["service_template"]
            assert service_template["repositories"]["dashboard"] == {
                "url": "https://127.0.0.1:9/feb20a/dashboard.git"
            }
            app = service_template["topology_template"]["node_templates"]["app"]
            assert app["imported"] == "ensemble1:the_app"
            assert "_importinfo" not in app
        finally:
            _dump_server_logs(p, "importinfo")
            if p:
                _terminate_process(p)


# --- /delete_ensemble, in process ---------------------------------------------


def _entry_files(project_dir: str) -> list:
    with open(os.path.join(project_dir, "unfurl.yaml")) as f:
        return [e.get("file") for e in yaml.load(f.read()).get("ensembles") or []]


def _head_changes(project_dir: str) -> list:
    """The paths the HEAD commit changed."""
    return Repo(project_dir).git.show("--name-only", "--format=", "HEAD").split("\n")


@pytest.mark.parametrize("batched", [True, False])
@pytest.mark.parametrize("hosted", [False, True])
def test_delete_ensemble_commits_entry_and_files_together(
    tmp_path, monkeypatch, hosted, batched
):
    """The entry and the folder's tracked files go in one commit; untracked
    files go only on the hosted server."""
    project = str(tmp_path / "project")
    init_ensembles_project(
        project,
        [{"file": "dep1/ensemble.yaml"}, {"file": "dep2/ensemble.yaml"}],
        {
            "dep1/ensemble.yaml": ENSEMBLE_STUB,
            "dep1/changes/job1.yaml": "changes\n",
            "dep2/ensemble.yaml": ENSEMBLE_STUB,
        },
    )
    start = Repo(project).head.commit.hexsha
    local_file = os.path.join(project, "dep1", "local", "state.yaml")
    os.makedirs(os.path.dirname(local_file))
    with open(local_file, "w") as f:
        f.write("local state\n")

    res, _ = delete_ensemble_in_process(
        monkeypatch, project, ["dep1"], hosted=hosted, batched=batched
    )

    assert res.status_code == 200, res.get_data(as_text=True)
    assert res.json["deleted_ensembles"] == [
        {"deployment_path": "dep1", "files_deleted": 2, "kept_reason": ""}
    ]
    assert Repo(project).head.commit.parents[0].hexsha == start, "one commit"
    assert sorted(_head_changes(project)) == [
        "dep1/changes/job1.yaml",
        "dep1/ensemble.yaml",
        "unfurl.yaml",
    ]
    assert _entry_files(project) == ["dep2/ensemble.yaml"]
    assert "dep2/ensemble.yaml" in tracked_files(project)
    if hosted:
        assert not os.path.exists(os.path.join(project, "dep1"))
        assert git_status(project) == ""
    else:
        assert os.path.exists(local_file), "gui and local servers keep untracked files"
        assert git_status(project) == "?? dep1/local/state.yaml"


@pytest.mark.parametrize("push_fails", [False, True])
def test_a_batched_delete_removes_untracked_files_after_the_push(
    tmp_path, monkeypatch, push_fails
):
    """A batch can still roll back until it pushes, and ``git clean`` can't be undone."""
    from cachelib import SimpleCache

    project = str(tmp_path / "project")
    repo = init_ensembles_project(
        project, [{"file": "dep1/ensemble.yaml"}], {"dep1/ensemble.yaml": ENSEMBLE_STUB}
    )
    local_file = os.path.join(project, "dep1", "local", "state.yaml")
    os.makedirs(os.path.dirname(local_file))
    with open(local_file, "w") as f:
        f.write("local state\n")
    cache = SimpleCache()
    monkeypatch.setattr(server_endpoints, "get_cache", lambda: cache)
    monkeypatch.setattr(server_endpoints, "_hosted", lambda: True)
    monkeypatch.setitem(server.app.config, "UNFURL_GUI_MODE", None)
    monkeypatch.setitem(server.app.config, "UNFURL_OPTIONS", {"home": ""})
    at_push: List[bool] = []

    def push(*args, **kw):
        at_push.append(os.path.exists(local_file))
        if push_fails:
            return server_endpoints.create_error_response("INTERNAL_ERROR", "push failed")
        return None

    monkeypatch.setattr(server_endpoints, "_push_changes", push)
    request = {
        "endpoint": "delete_ensemble",
        "branch": "main",
        "patch": [{"__typename": "DeploymentPath", "name": "dep1", "__deleted": True}],
    }
    body = {"branch": "main", "requests": [request]}
    with server.app.test_request_context():
        server_endpoints._apply_batch_requests(
            body,
            [request],
            "remote",
            LocalEnv(project, "", can_be_empty=True),
            repo,
            "",
            project,
        )

    assert at_push == [True]
    assert os.path.exists(local_file) == push_fails


@pytest.mark.parametrize("hosted", [False, True])
def test_a_nested_clone_deeper_in_the_folder_stays(tmp_path, monkeypatch, hosted):
    """Neither `git rm` nor the hosted `git clean -fdx` touches an untracked repository,
    such as a module Terraform cloned."""
    project = str(tmp_path / "project")
    init_ensembles_project(
        project,
        [{"file": "dep1/ensemble.yaml"}, {"file": "dep2/ensemble.yaml"}],
        {"dep1/ensemble.yaml": ENSEMBLE_STUB, "dep2/ensemble.yaml": ENSEMBLE_STUB},
    )
    module = os.path.join(project, "dep1", "tasks", ".terraform", "modules", "m")
    init_ensembles_project(module, [], {"main.tf": "\n"})

    res, _ = delete_ensemble_in_process(monkeypatch, project, ["dep1"], hosted=hosted)

    assert res.status_code == 200, res.get_data(as_text=True)
    assert res.json["deleted_ensembles"][0]["files_deleted"] == 1
    assert os.path.exists(os.path.join(module, "main.tf"))
    assert tracked_files(project) == ["dep2/ensemble.yaml", "unfurl.yaml"]


def test_a_delete_refuses_a_deployment_written_into_its_folder(tmp_path, monkeypatch):
    project = str(tmp_path / "project")
    init_ensembles_project(
        project,
        [{"file": "dep1/ensemble.yaml"}, {"file": "dep2/ensemble.yaml"}],
        {"dep1/ensemble.yaml": ENSEMBLE_STUB, "dep2/ensemble.yaml": ENSEMBLE_STUB},
    )
    head = Repo(project).head.commit.hexsha
    readd = {"__typename": "DeploymentPath", "name": "dep1/sub"}

    res, _ = delete_ensemble_in_process(
        monkeypatch, project, ["dep1"], extra_patch=[readd]
    )

    assert res.status_code == 400, res.get_data(as_text=True)
    assert "also writes the deployment" in res.json["message"]
    assert Repo(project).head.commit.hexsha == head


def test_remove_tracked_dir_takes_the_path_literally(tmp_path):
    """As a pathspec, "dep*" matches dep1/ensemble.yaml as well."""
    project = str(tmp_path / "project")
    repo = init_ensembles_project(
        project, [], {"dep1/ensemble.yaml": "1\n", "dep*/ensemble.yaml": "2\n"}
    )
    assert repo.remove_tracked_dir("dep*") == ["dep*/ensemble.yaml"]
    repo.commit("rm")
    assert tracked_files(project) == ["dep1/ensemble.yaml", "unfurl.yaml"]


def _refusal_project(tmp_path, case: str):
    """A project set up for ``case`` of test_delete_ensemble_refuses, and the key to delete."""
    project = str(tmp_path / "project")
    files = {
        "dep/ensemble.yaml": ENSEMBLE_STUB,
        "dep/changes/job.yaml": "job\n",
        "other/ensemble.yaml": ENSEMBLE_STUB,
    }
    entries = [{"file": "dep/ensemble.yaml"}, {"file": "other/ensemble.yaml"}]
    key = "dep"
    if case == "root":
        entries.append({"file": "ensemble.yaml"})
        files["ensemble.yaml"] = ENSEMBLE_STUB
        key = "."
    elif case == "reserved":
        entries.append({"file": "dep/jobs/ensemble.yaml"})
        files["dep/jobs/ensemble.yaml"] = ENSEMBLE_STUB
        key = "dep/jobs"
    elif case == "glob":
        entries.append({"file": "de?/ensemble.yaml"})
        key = "de?"
    elif case == "other_ensemble":
        entries.append({"file": "dep/sub/ensemble.yaml"})
        files["dep/sub/ensemble.yaml"] = ENSEMBLE_STUB
    elif case == "other_project":
        files["dep/vendored/unfurl.yaml"] = "kind: Project\n"
    elif case == "outside":
        entries.append({"file": "../x/ensemble.yaml"})
        key = "../x"
    elif case == "symlink":
        files["real/ensemble.yaml"] = ENSEMBLE_STUB
        entries.append({"file": "link/ensemble.yaml"})
        key = "link"
    init_ensembles_project(project, entries, files)
    if case == "symlink":
        # safe mode checks symlinks out as plain files
        git_repo = Repo(project)
        git_repo.git.config("core.symlinks", "true")
        os.symlink("real", os.path.join(project, "link"))
        git_repo.git.add("link")
        git_repo.git.commit("-m", "link")
    elif case == "nested_submodule":
        upstream = str(tmp_path / "upstream")
        init_ensembles_project(upstream, [], {"ensemble.yaml": ENSEMBLE_STUB})
        git_repo = Repo(project)
        git_repo.git.execute(
            ["git", "-c", "protocol.file.allow=always", "submodule", "add", "-q"]
            + [upstream, "dep/sub"]
        )
        git_repo.git.commit("-m", "submodule")
    elif case == "dirty":
        with open(os.path.join(project, "dep", "changes", "job.yaml"), "w") as f:
            f.write("edited\n")
    return project, key


@pytest.mark.parametrize(
    "case,status,message",
    [
        ("root", 400, "inside the project"),
        ("reserved", 400, "reserved"),
        ("glob", 400, "can't contain"),
        ("other_ensemble", 400, "dep/sub/ensemble.yaml"),
        ("other_project", 400, "dep/vendored/unfurl.yaml"),
        ("nested_submodule", 400, "separate repository"),
        ("outside", 400, "inside the project"),
        ("symlink", 400, "symbolic link"),
        ("dirty", 409, "uncommitted"),
    ],
)
def test_delete_ensemble_refuses(tmp_path, monkeypatch, case, status, message):
    """A refused delete changes nothing, in the repository or the shared project."""
    project, key = _refusal_project(tmp_path, case)
    head = Repo(project).head.commit.hexsha
    status_before = git_status(project)
    entries_before = _entry_files(project)
    tracked_before = tracked_files(project)

    res, readonly = delete_ensemble_in_process(monkeypatch, project, [key])

    assert res.status_code == status, res.get_data(as_text=True)
    assert message in res.json["message"], res.json
    assert Repo(project).head.commit.hexsha == head
    assert git_status(project) == status_before
    assert tracked_files(project) == tracked_before
    assert _entry_files(project) == entries_before
    assert [e["file"] for e in readonly.project.localConfig.ensembles] == entries_before
    if case == "symlink":
        assert os.path.islink(os.path.join(project, "link"))
        assert os.path.exists(os.path.join(project, "real", "ensemble.yaml"))


OTHER_ENTRY = {"file": "other/ensemble.yaml"}


def _submodule_project(tmp_path) -> str:
    upstream = str(tmp_path / "upstream")
    init_ensembles_project(upstream, [], {"ensemble.yaml": ENSEMBLE_STUB})
    project = str(tmp_path / "project")
    init_ensembles_project(project, [{"file": "dep/ensemble.yaml"}, OTHER_ENTRY], {})
    git_repo = Repo(project)
    git_repo.git.execute(
        ["git", "-c", "protocol.file.allow=always", "submodule", "add", "-q"]
        + [upstream, "dep"]
    )
    git_repo.git.commit("-m", "submodule")
    return project


@pytest.mark.parametrize(
    "case,reason",
    [
        ("external", "the ensemble belongs to project shared"),
        ("nested_clone", "the ensemble is in its own repository"),
        ("submodule", "the ensemble is in its own repository"),
        # a clone that never initialised the submodule: only the gitlink
        ("uninitialized_submodule", "the ensemble is in its own repository"),
        ("untracked", "no tracked files"),
    ],
)
def test_delete_ensemble_keeps_files_it_doesnt_own(
    tmp_path, monkeypatch, case, reason
):
    """The entry goes, the files stay, and the response says why."""
    if case in ("submodule", "uninitialized_submodule"):
        project = _submodule_project(tmp_path)
        if case == "uninitialized_submodule":
            Repo(project).git.submodule("deinit", "-q", "-f", "dep")
            assert not os.path.lexists(os.path.join(project, "dep", ".git"))
    else:
        project = str(tmp_path / "project")
        entry = {"file": "dep/ensemble.yaml"}
        files = {}
        if case == "external":
            entry["project"] = "shared"
            files["dep/ensemble.yaml"] = ENSEMBLE_STUB
        # a second entry, so neither is the default ensemble LocalEnv loads
        init_ensembles_project(project, [entry, OTHER_ENTRY], files)
        if case == "nested_clone":
            init_ensembles_project(
                os.path.join(project, "dep"), [], {"ensemble.yaml": ENSEMBLE_STUB}
            )
        elif case == "untracked":
            os.makedirs(os.path.join(project, "dep"))
            with open(os.path.join(project, "dep", "ensemble.yaml"), "w") as f:
                f.write(ENSEMBLE_STUB)
    tracked_before = [f for f in tracked_files(project) if f != "unfurl.yaml"]
    listing_before = sorted(os.listdir(os.path.join(project, "dep")))

    # hosted, so the untracked files would go too if the folder were deleted
    res, _ = delete_ensemble_in_process(monkeypatch, project, ["dep"], hosted=True)

    assert res.status_code == 200, res.get_data(as_text=True)
    assert res.json["deleted_ensembles"] == [
        {"deployment_path": "dep", "files_deleted": 0, "kept_reason": reason}
    ]
    assert _entry_files(project) == [OTHER_ENTRY["file"]]
    assert _head_changes(project) == ["unfurl.yaml"]
    assert [f for f in tracked_files(project) if f != "unfurl.yaml"] == tracked_before
    assert sorted(os.listdir(os.path.join(project, "dep"))) == listing_before


def test_delete_ensemble_ignores_external_entries_in_its_folder(tmp_path, monkeypatch):
    """Another project's ensemble registered under the folder doesn't live there."""
    project = str(tmp_path / "project")
    init_ensembles_project(
        project,
        [
            {"file": "dep/ensemble.yaml"},
            {"file": "dep/sub/ensemble.yaml", "project": "shared"},
        ],
        {"dep/ensemble.yaml": ENSEMBLE_STUB},
    )
    res, _ = delete_ensemble_in_process(monkeypatch, project, ["dep"])
    assert res.status_code == 200, res.get_data(as_text=True)
    assert res.json["deleted_ensembles"][0]["files_deleted"] == 1
    assert _entry_files(project) == ["dep/sub/ensemble.yaml"]
    assert "dep/ensemble.yaml" not in tracked_files(project)


def test_delete_ensemble_removes_every_duplicate_entry(tmp_path, monkeypatch):
    """`/delete_deployment` still removes only the first of two entries naming one file."""
    entries = [
        {"file": "dep/ensemble.yaml"},
        {"file": "other/ensemble.yaml"},
        {"file": "./dep/ensemble.yaml", "alias": "dup"},
    ]
    files = {"dep/ensemble.yaml": ENSEMBLE_STUB, "other/ensemble.yaml": ENSEMBLE_STUB}
    for name, delete_files in (("delete_deployment", False), ("delete_ensemble", True)):
        project = str(tmp_path / name)
        init_ensembles_project(project, entries, files)
        res, _ = delete_ensemble_in_process(
            monkeypatch, project, ["dep"], delete_files=delete_files
        )
        assert res.status_code == 200, res.get_data(as_text=True)
        if delete_files:
            assert _entry_files(project) == ["other/ensemble.yaml"]
        else:
            assert _entry_files(project) == [
                "other/ensemble.yaml",
                "./dep/ensemble.yaml",
            ]


def test_delete_ensemble_deletes_nothing_when_the_patch_fails(tmp_path, monkeypatch):
    """An invalid entry later in the patch fails it before any file goes."""
    project, key = _refusal_project(tmp_path, "")
    head = Repo(project).head.commit.hexsha
    res, _ = delete_ensemble_in_process(
        monkeypatch,
        project,
        [key],
        extra_patch=[{"__typename": "DeploymentEnvironment", "name": "tasks"}],
    )
    assert res.status_code == 400, res.get_data(as_text=True)
    assert "reserved" in res.json["message"]
    assert Repo(project).head.commit.hexsha == head
    assert git_status(project) == ""
    assert "dep/ensemble.yaml" in tracked_files(project)


@pytest.mark.parametrize("fails", ["commit", "second_remove"])
def test_a_failed_delete_restores_folder_and_entry(tmp_path, monkeypatch, fails):
    """A delete that fails before it commits leaves no staged removal, no
    saved ``unfurl.yaml`` and no missing entry for the next write to find.

    "second_remove" fails before ``unfurl.yaml`` is saved, so only a forced
    reload puts the shared project's entries back."""
    project = str(tmp_path / "project")
    init_ensembles_project(
        project,
        [
            {"file": "dep1/ensemble.yaml"},
            {"file": "dep2/ensemble.yaml"},
            {"file": "dep3/ensemble.yaml"},
        ],
        {
            "dep1/ensemble.yaml": ENSEMBLE_STUB,
            "dep2/ensemble.yaml": ENSEMBLE_STUB,
            "dep3/ensemble.yaml": ENSEMBLE_STUB,
        },
    )
    head = Repo(project).head.commit.hexsha
    entries = _entry_files(project)

    real_remove = GitRepo.remove_tracked_dir
    if fails == "commit":

        def commit_files(self, files, msg, author=None):
            raise RuntimeError("commit failed")

        monkeypatch.setattr(GitRepo, "commit_files", commit_files)
    else:

        def remove_tracked_dir(self, rel_path):
            if rel_path == "dep2":
                raise RuntimeError("rm failed")
            return real_remove(self, rel_path)

        monkeypatch.setattr(GitRepo, "remove_tracked_dir", remove_tracked_dir)

    readonly = LocalEnv(project, "", can_be_empty=True)
    with pytest.raises(RuntimeError):
        delete_ensemble_in_process(
            monkeypatch, project, ["dep1", "dep2"], readonly_localenv=readonly
        )

    assert Repo(project).head.commit.hexsha == head
    assert git_status(project) == ""
    assert _entry_files(project) == entries
    assert [e["file"] for e in readonly.project.localConfig.ensembles] == entries

    monkeypatch.undo()
    res, _ = delete_ensemble_in_process(
        monkeypatch, project, ["dep3"], readonly_localenv=readonly
    )
    assert res.status_code == 200, res.get_data(as_text=True)
    assert sorted(_head_changes(project)) == ["dep3/ensemble.yaml", "unfurl.yaml"]
    assert _entry_files(project) == ["dep1/ensemble.yaml", "dep2/ensemble.yaml"]
