"""Kill processes the tests leaked, e.g. tofu and its provider plugins, when the session ends.
Skip the tests that fail because Ansible Galaxy is down. Also the cloudmap store fixtures."""

import io
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Dict, Generator, Iterator, List, Tuple

import pytest

from unfurl.cloudmap import CloudMapDB
from unfurl.cloudmap.gitsync_db import GitSyncCloudMapDB
from tests.cloudmap_utils import (
    OpenStore,
    MemoryStore,
    has_git_sync,
    open_git_sync_db,
    round_trip_failure,
)

try:
    import psutil
except ImportError:
    psutil = None

SESSION_ENV_VAR = "UNFURL_TEST_SESSION_ID"
LEAKABLE_PREFIXES = ("terraform", "tofu", "kompose")  # includes terraform-provider-*


AGENT_CLIS = ("claude", "codex", "agy")


@pytest.fixture(autouse=True)
def _no_real_agent_cli(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Fail a test that starts an agent CLI from outside pytest's temporary directories.

    Tests named ``real_provider`` may run the real ones.
    """
    if "real_provider" in request.node.name:
        yield
        return
    import shlex
    import shutil

    from unfurl.configurators.shell import ShellConfigurator

    allowed = os.path.realpath(tmp_path_factory.getbasetemp())
    popen_args = ShellConfigurator._popen_args
    blocked: List[str] = []

    def guarded(cmd, shell, env, cwd, input, keeplines):
        result = popen_args(cmd, shell, env, cwd, input, keeplines)
        popen_arg = result[1]
        if isinstance(popen_arg, str):
            try:
                argv = shlex.split(popen_arg)
            except ValueError:  # e.g. an unbalanced quote in an inline script
                argv = popen_arg.split()
        else:
            argv = popen_arg
        if argv:
            program = str(argv[0])
            path = (env or os.environ).get("PATH")
            if os.sep in program:
                found = os.path.join(cwd or os.getcwd(), program)
            else:
                found = shutil.which(program, path=path) or program
            if os.path.basename(program) in AGENT_CLIS and not os.path.realpath(
                found
            ).startswith(allowed + os.sep):
                blocked.append(found)
                # Failed is a BaseException, so the job can't carry on and start it
                pytest.fail(_blocked_message(found), pytrace=False)
        return result

    monkeypatch.setattr(ShellConfigurator, "_popen_args", staticmethod(guarded))
    yield
    if blocked:
        pytest.fail(_blocked_message(blocked[0]), pytrace=False)


def _blocked_message(found: str) -> str:
    return (
        f"the test tried to run the agent CLI {found}: use a mock under tmp_path,"
        " or name the test real_provider"
    )


@pytest.fixture(autouse=True)
def _no_leaked_resolver_scope() -> Iterator[None]:
    """Fail a test that leaves an import resolver scope set, then clear it for the next test."""
    import tosca.loader

    yield
    leaked = tosca.loader.current_scope()
    if leaked != tosca.loader.ResolverScope(None, "", ""):
        tosca.loader._resolver_scope.set(tosca.loader.ResolverScope(None, "", ""))
        pytest.fail(f"the test left an import resolver scope set: {leaked}", pytrace=False)


@pytest.fixture(autouse=True)
def _no_real_installer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail a test that would install Python packages; a test replaces the installer to check what it's given."""
    from unfurl.ai import setup

    def refuse(installer: setup.Installer, packages: List[str]) -> None:
        pytest.fail(
            f"the test tried to run {installer.name} install {' '.join(packages)}: replace run_installer",
            pytrace=False,
        )

    monkeypatch.setattr(setup, "run_installer", refuse)


# what ansible-galaxy prints if Galaxy answers with a server error or can't be reached
GALAXY_IS_DOWN = re.compile(
    r"\(https://galaxy\.ansible\.com\S*\) \(HTTP Code: 5\d\d"
    r"|Unknown error when attempting to call Galaxy at 'https://galaxy\.ansible\.com"
)


def skip_if_galaxy_is_down(report: pytest.TestReport) -> None:
    """Turn a failure into a skip if the test's output says that Ansible Galaxy is down."""
    output = [report.longreprtext, *(text for _, text in report.sections)]
    if report.failed and any(GALAXY_IS_DOWN.search(text) for text in output):
        path, line, _ = report.location
        report.outcome = "skipped"
        report.longrepr = (path, line or 0, "Skipped: Ansible Galaxy is down")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport() -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    skip_if_galaxy_is_down(report)
    return report


def pytest_configure(config: pytest.Config) -> None:
    # inherited by xdist workers and everything the tests spawn
    os.environ.setdefault(SESSION_ENV_VAR, uuid.uuid4().hex)


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_setupnodes() -> None:
    """Give workers longer to exit when they record Rust coverage."""
    if "LLVM_PROFILE_FILE" in os.environ:
        from xdist.workermanage import NodeManager

        # a worker writes its coverage as it exits, and xdist kills it after 10 seconds
        NodeManager.EXIT_TIMEOUT = 300


def sweep_leaked_processes(session_id: str, grace_period: float = 3) -> List[str]:
    """Kill the leakable processes started with ``session_id`` and return their descriptions."""
    assert psutil
    leaked = []
    for proc in psutil.process_iter(["name"]):
        if not (proc.info["name"] or "").startswith(LEAKABLE_PREFIXES):
            continue
        try:
            if proc.environ().get(SESSION_ENV_VAR) == session_id:
                leaked.append((proc, f"{proc.pid} {' '.join(proc.cmdline())}"))
        except psutil.Error:  # exited, or not ours to inspect
            pass
    procs = [proc for proc, _ in leaked]
    for proc in procs:
        try:
            proc.terminate()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(procs, timeout=grace_period)
    for proc in alive:
        try:
            proc.kill()
        except psutil.NoSuchProcess:
            pass
    return [description for _, description in leaked]


def _report(session: pytest.Session, message: str) -> None:
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter:
        reporter.ensure_newline()
        reporter.write_line(message, yellow=True)
    else:
        print(message, file=sys.stderr)


def pytest_sessionfinish(session: pytest.Session) -> None:
    # xdist workers skip this so the controller sweeps once, even after a worker crashed
    if hasattr(session.config, "workerinput"):
        return
    if psutil is None:
        _report(session, "WARNING: psutil isn't installed, skipped the leaked process sweep")
        return
    killed = sweep_leaked_processes(os.environ[SESSION_ENV_VAR])
    if killed:
        _report(
            session,
            "WARNING: killed processes leaked by the tests:\n  " + "\n  ".join(killed),
        )


@pytest.fixture(params=["python", "gitsync"])
def store_kind(request: pytest.FixtureRequest) -> str:
    """The store a test runs on."""
    if request.param == "gitsync" and not has_git_sync():
        pytest.skip("built without the cloudmap-sync feature")
    return request.param


@pytest.fixture
def open_store(store_kind: str, tmp_path_factory: pytest.TempPathFactory) -> OpenStore:
    """Opens the cloudmap at a path with the store ``store_kind`` names: git-sync
    through ``open_cloudmap_db``, with a database for each file."""
    if store_kind == "python":
        return CloudMapDB
    db_dirs: Dict[str, Path] = {}

    def open_git_sync(path: str) -> CloudMapDB:
        if path not in db_dirs:
            db_dirs[path] = tmp_path_factory.mktemp("gitsync")
        return open_git_sync_db(path, db_dirs[path])

    return open_git_sync


@pytest.fixture
def memory_store(
    store_kind: str,
    tmp_path_factory: pytest.TempPathFactory,
    request: pytest.FixtureRequest,
) -> Iterator[MemoryStore]:
    """Builds a store from an in-memory document: CloudMapDB from the
    document, as ``CloudMapDB("", contents=…)``, or git-sync from a file
    CloudMapDB's writer makes of it (``{}`` as ``make_empty_cloudmap()``). On
    teardown each git-sync store is saved, reopened and checked against
    itself and against what CloudMapDB writes for its records, value and
    text."""
    built: List[Tuple[GitSyncCloudMapDB, str, Path]] = []

    def build(
        contents: Dict[str, object], validate: bool = False, *, unsaveable: str = ""
    ) -> CloudMapDB:
        if store_kind == "python":
            return CloudMapDB("", contents=contents, validate=validate)
        directory = tmp_path_factory.mktemp("memory")
        path = directory / "cloudmap.yaml"
        python = CloudMapDB(
            "", contents=contents or CloudMapDB.make_empty_cloudmap(), validate=validate
        )
        written = io.StringIO()
        python.config.dump(written)
        path.write_text(written.getvalue())
        db = open_git_sync_db(str(path), directory / "db")
        if not unsaveable:
            built.append((db, str(path), directory / "db"))
        return db

    yield build
    for db, path, db_dir in built:
        failure = round_trip_failure(db, path, db_dir)
        if failure:
            pytest.fail(f"{request.node.nodeid}: {failure}", pytrace=False)
