"""Kill processes the tests leaked, e.g. tofu and its provider plugins, when the session ends."""

import os
import sys
import uuid
from typing import Iterator, List

import pytest

try:
    import psutil
except ImportError:
    psutil = None

SESSION_ENV_VAR = "UNFURL_TEST_SESSION_ID"
LEAKABLE_PREFIXES = ("terraform", "tofu", "kompose")  # includes terraform-provider-*


@pytest.fixture(autouse=True)
def _pinned_unfurl_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    """Built-in analyzers' claims name a fixed revision of Unfurl's repository,
    so what a test records doesn't change with each commit."""
    from unfurl.cloudmap import provenance

    monkeypatch.setattr(provenance, "unfurl_revision", lambda: "v0.0.0-test")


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
def _no_real_installer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail a test that would install Python packages; a test replaces the installer to check what it's given."""
    from unfurl.configurators import prompt_setup

    def refuse(installer: prompt_setup.Installer, packages: List[str]) -> None:
        pytest.fail(
            f"the test tried to run {installer.name} install {' '.join(packages)}: replace run_installer",
            pytrace=False,
        )

    monkeypatch.setattr(prompt_setup, "run_installer", refuse)


def pytest_configure(config: pytest.Config) -> None:
    # inherited by xdist workers and everything the tests spawn
    os.environ.setdefault(SESSION_ENV_VAR, uuid.uuid4().hex)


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
