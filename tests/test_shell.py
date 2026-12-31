import io
import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from unfurl.configurator import Status, Cancel, TaskView
from unfurl.configurators.shell import (
    ShellConfigurator,
    _log_output,
    _terminate_process,
    subprocess,
)
from unfurl.job import JobOptions, Runner
from unfurl.yamlloader import yaml
from unfurl.yamlmanifest import YamlManifest, save_task
from tosca.python2yaml import python_src_to_yaml_obj

from .utils import isolated_lifecycle, DEFAULT_STEPS


# like terraform, stops its child (a provider plugin) on SIGTERM
STUB_TERRAFORM = """#!/bin/sh
trap 'touch "$1.term"; kill $child; wait $child; exit 143' TERM
sleep 300 &
child=$!
echo $child > "$1"
wait
"""

STUB_IGNORES_SIGTERM = """#!/bin/sh
trap '' TERM
echo $$ > "$1"
exec sleep 300
"""


def write_stub(directory: Path, contents: str = STUB_TERRAFORM) -> Path:
    """Write an executable "terraform" that writes a pid to the file named by its first argument."""
    stub = directory / "terraform"
    stub.write_text(contents)
    stub.chmod(0o755)
    return stub


# runs unfurl's CLI entry point with a command that runs the stub terraform
SIGTERM_SCRIPT = """
import sys
import unfurl.__main__
from unfurl.configurators.shell import ShellConfigurator

def cli(**kwargs):
    ShellConfigurator().run_process(cmd=sys.argv[1:])

unfurl.__main__.cli = cli
unfurl.__main__.main()
"""


def read_pid(pid_file: Path, wait: float = 10) -> int:
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if pid_file.exists() and pid_file.read_text().strip():
            return int(pid_file.read_text())
        time.sleep(0.05)
    pytest.fail(f"{pid_file} wasn't written")


def assert_process_exits(pid: int, wait: float = 5, context: str = "") -> None:
    """Assert that ``pid`` is gone within ``wait`` seconds, killing it if not."""
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    os.kill(pid, signal.SIGKILL)
    pytest.fail(f"process {pid} outlived the command that started it {context}")


class TestShellConfigurator:
    def setup_method(self):
        path = Path(__file__).parent / "examples" / "shell-ensemble.yaml"
        with open(path) as f:
            self.ensemble = f.read()

    def test_shell(self):
        """
        test that runner figures out the proper tasks to run
        """
        runner = Runner(YamlManifest(self.ensemble))

        job = runner.run(JobOptions(instance="test1"))

        assert len(job.workDone) == 1, job.workDone
        node = runner.manifest.get_root_resource().find_resource("test1")
        assert node.attributes["stdout"] == "helloworld"
        assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()

    def test_timeout(self):
        configurator = ShellConfigurator()

        err = configurator.run_process(cmd="sleep 5", timeout=1)

        assert isinstance(err, subprocess.TimeoutExpired)

    @pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
    @pytest.mark.parametrize("echo", [True, False])
    def test_timeout_lets_command_stop_its_children(self, tmp_path, echo):
        pid_file = tmp_path / "child.pid"
        configurator = ShellConfigurator()

        err = configurator.run_process(
            cmd=[str(write_stub(tmp_path)), str(pid_file)], timeout=2, echo=echo
        )

        assert isinstance(err, subprocess.TimeoutExpired)
        assert_process_exits(read_pid(pid_file))
        assert (tmp_path / "child.pid.term").exists()

    @pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
    def test_timeout_kills_command_ignoring_sigterm(self, tmp_path):
        pid_file = tmp_path / "stub.pid"
        stub = write_stub(tmp_path, STUB_IGNORES_SIGTERM)
        start = time.monotonic()

        err = ShellConfigurator().run_process(
            cmd=[str(stub), str(pid_file)], timeout=1, stop_grace_period=0.5
        )

        assert isinstance(err, subprocess.TimeoutExpired)
        assert time.monotonic() - start < 4
        assert_process_exits(read_pid(pid_file), wait=1)

    @pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
    @pytest.mark.parametrize("grace_period", ["0.5", "2"])
    def test_stop_grace_period_input(self, tmp_path, grace_period):
        pid_file = tmp_path / "stub.pid"
        stub = write_stub(tmp_path, STUB_IGNORES_SIGTERM)
        ensemble = ENSEMBLE_TIMEOUT.replace(
            "command: sleep 15",
            f"command: [{stub}, {pid_file}]\n      stop_grace_period: {grace_period}",
        )
        start = time.monotonic()

        job = Runner(YamlManifest(ensemble)).run(JobOptions(instance="test_node"))

        elapsed = time.monotonic() - start
        assert job.status == Status.error
        # timeout: 1 plus the grace period, short of the default grace period
        assert 1 + float(grace_period) <= elapsed < 3.5 + float(grace_period), elapsed
        assert_process_exits(read_pid(pid_file), wait=1)

    @pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
    def test_stop_grace_period_zero_kills_immediately(self, tmp_path):
        pid_file = tmp_path / "child.pid"
        ensemble = ENSEMBLE_TIMEOUT.replace(
            "command: sleep 15",
            f"command: [{write_stub(tmp_path)}, {pid_file}]\n      stop_grace_period: 0",
        )

        job = Runner(YamlManifest(ensemble)).run(JobOptions(instance="test_node"))

        assert job.status == Status.error
        child = read_pid(pid_file)
        assert not (tmp_path / "child.pid.term").exists()
        # like the SIGKILL-only behaviour before stop_grace_period, the stub couldn't stop its child
        try:
            os.kill(child, 0)
        finally:
            os.kill(child, signal.SIGKILL)

    @pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
    def test_sigterm_lets_command_stop_its_children(self, tmp_path):
        pid_file = tmp_path / "child.pid"
        script = tmp_path / "run_unfurl.py"
        script.write_text(SIGTERM_SCRIPT)
        # coverage's subprocess startup (tox sets COVERAGE_PROCESS_START, and .coveragerc
        # has sigterm = True) installs its own SIGTERM handler, which unfurl leaves alone
        env = {k: v for k, v in os.environ.items() if k != "COVERAGE_PROCESS_START"}
        parent = subprocess.Popen(
            [sys.executable, str(script), str(write_stub(tmp_path)), str(pid_file)],
            env=env,
        )
        try:
            child = read_pid(pid_file, wait=60)
            parent.send_signal(signal.SIGTERM)
            returncode = parent.wait(timeout=30)
        finally:
            parent.kill()
        assert_process_exits(child, context=f"(unfurl exited with {returncode})")
        assert returncode == 128 + signal.SIGTERM

    @pytest.mark.skipif(sys.version_info < (3, 7, 5), reason="requires Python 3.7.5")
    def test_timeout_with_ensemble(self):
        runner = Runner(YamlManifest(ENSEMBLE_TIMEOUT))
        start_time = datetime.now()

        job = runner.run(JobOptions(instance="test_node"))

        delta = datetime.now() - start_time
        assert job.status == Status.error
        # timeout: 1 plus the job's own time, which is over a second on a busy CI runner
        assert delta < timedelta(seconds=3.5), delta


def test_input():
    configurator = ShellConfigurator()

    result = configurator.run_process(cmd="read in; echo $in", shell=True, input="hello world")
    assert result.stdout.strip() == "hello world"

    # this interpreter: "python" may not be on the PATH, or may be a shim without a version
    echo_stdin = [sys.executable, "-c", "import sys; print(sys.stdin.read())"]
    result2 = configurator.run_process(cmd=echo_stdin, input="hello world")
    assert result2.stdout.strip() == "hello world"

    result3 = configurator.run_process(cmd=echo_stdin, input="hello world", echo=False)
    assert result3.stdout.strip() == "hello world"


class TestDryRun:
    @pytest.mark.parametrize(
        "command,dryrun",
        [
            ["command: 'echo hello world'", ""],
            [
                "command: 'echo hello world'",
                "dryrun: '--use-dry-run'",
            ],
            [
                "command: 'echo hello world %dryrun%'",
                "dryrun: '--use-dry-run'",
            ],
            [
                "command:\n" "        - echo\n" "        - hello world",
                "dryrun: '--use-dry-run'",
            ],
            [
                "command:\n"
                "        - echo\n"
                "        - hello world\n"
                "        - '%dryrun%'",
                "dryrun: '--use-dry-run'",
            ],
        ],
    )
    def test_run_without_dry_run(self, command, dryrun):
        ensemble = ENSEMBLE_DRY_RUN.format(command=command, dryrun=dryrun)
        runner = Runner(YamlManifest(ensemble))

        job = runner.run(JobOptions(instance="test_node", dryrun=False, skip_save=True))

        assert job.status == Status.ok
        task = list(job.workDone.values())[0]
        cmd = task.result.result["cmd"].strip()
        assert cmd == "echo hello world"

    @pytest.mark.parametrize(
        "command,dryrun",
        [
            [
                "command: 'echo hello world'",
                "dryrun: '--use-dry-run'",
            ],
            [
                "command: 'echo hello world %dryrun%'",
                "dryrun: '--use-dry-run'",
            ],
            [
                "command:\n" "        - echo\n" "        - hello world",
                "dryrun: '--use-dry-run'",
            ],
            [
                "command:\n"
                "        - echo\n"
                "        - hello world\n"
                "        - '%dryrun%'",
                "dryrun: '--use-dry-run'",
            ],
        ],
    )
    def test_run_with_dry_run(self, command, dryrun):
        ensemble = ENSEMBLE_DRY_RUN.format(command=command, dryrun=dryrun)
        runner = Runner(YamlManifest(ensemble))

        job = runner.run(JobOptions(instance="test_node", dryrun=True, skip_save=True))

        assert job.status == Status.ok
        task = list(job.workDone.values())[0]
        cmd = task.result.result["cmd"].strip()
        assert cmd == "echo hello world --use-dry-run"

    def test_error_if_dry_run_not_defined_for_task(self, caplog):
        ensemble = ENSEMBLE_DRY_RUN.format(
            command="command: echo hello world", dryrun=""
        )
        runner = Runner(YamlManifest(ensemble))

        job = runner.run(JobOptions(instance="test_node", dryrun=True, skip_save=True))
        assert not job.workDone
        assert "Skipping task: it doesn't support dry run" in caplog.text

def test_lifecycle():
    path = Path(__file__).parent / "examples" / "shell-ensemble.yaml"
    # undeploy isn't implemented, skip those
    jobs = isolated_lifecycle(str(path), DEFAULT_STEPS[:4])
    for job in jobs:
        assert job.status == Status.ok, job.workflow

@pytest.mark.parametrize(
    "input, output,status",
    [
        ["'\"S\"'", "S", Status.error],
        [1, 1, Status.ok],
    ],
)
def test_outputs(input, output, status):
    runner = Runner(YamlManifest(ENSEMBLE_OUTPUTS % input))

    job = runner.run(JobOptions(skip_save=True))
    # print(job.summary())

    assert job.status == status
    task = list(job.workDone.values())[0]
    assert task.outputs == {"a_output": output}


ENSEMBLE_TIMEOUT = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
configurations:
  create:
    implementation:
      className: unfurl.configurators.shell.ShellConfigurator
      timeout: 1
    inputs:
      command: sleep 15
spec:
  service_template:
    topology_template:
      node_templates:
        test_node:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              +/configurations:
"""

ENSEMBLE_DRY_RUN = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
configurations:
  create:
    implementation:
      className: unfurl.configurators.shell.ShellConfigurator
    inputs:
      {command}
      {dryrun}
spec:
  service_template:
    topology_template:
      node_templates:
        test_node:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              +/configurations:
"""

ENSEMBLE_OUTPUTS = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        test_node:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              operations:
                create:
                  implementation:
                    primary:
                      type: unfurl.artifacts.ShellExecutable
                      file: dummy.sh
                      contents: |
                        echo '{"a_output": {{inputs.for_output }} }'
                      properties:
                        outputsTemplate: "{{ stdout | from_json }}"
                  inputs:
                      for_output: %s
                  outputs:
                    a_output:
                      type: integer
                      description: Test output parameter
"""

ENSEMBLE_BACKGROUND = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
configurations:
  create:
    implementation:
      className: unfurl.configurators.shell.ShellConfigurator
    inputs:
      command: echo hello
      background: true
      initial_sleep: 0.5
spec:
  service_template:
    topology_template:
      node_templates:
        test_node:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              +/configurations:
"""

ENSEMBLE_BACKGROUND_SLOW = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
configurations:
  create:
    implementation:
      className: unfurl.configurators.shell.ShellConfigurator
    inputs:
      command: sleep 2 && echo done
      background: true
      initial_sleep: 0.1
spec:
  service_template:
    topology_template:
      node_templates:
        test_node:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              +/configurations:
"""

ENSEMBLE_BACKGROUND_TIMEOUT = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
configurations:
  create:
    implementation:
      className: unfurl.configurators.shell.ShellConfigurator
      timeout: 1
    inputs:
      command: sleep 30
      background: true
      initial_sleep: 0.1
spec:
  service_template:
    topology_template:
      node_templates:
        test_node:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              +/configurations:
"""


_BG_OK_TASK = {
    "status": "ok",
    "target": "test_node",
    "operation": "create",
    "template": "test_node",
    "type": "tosca.nodes.Root",
    "targetStatus": "ok",
    "targetState": "created",
    "changed": True,
    "configurator": "unfurl.configurators.shell.ShellConfigurator",
    "priority": "required",
    "reason": "add",
}

_BG_ERROR_TASK = {
    **_BG_OK_TASK,
    "status": "error",
    "targetStatus": "unknown",
    "targetState": "creating",
}


def test_background_quick_command():
    """Quick command completes during initial_sleep, no resume needed."""
    runner = Runner(YamlManifest(ENSEMBLE_BACKGROUND))
    job = runner.run(JobOptions(instance="test_node", startTime=1, skip_save=True))
    summary = {
        "job": {
            "id": "A01110000000",
            "status": "ok",
            "total": 1,
            "ok": 1,
            "error": 0,
            "unknown": 0,
            "skipped": 0,
            "changed": 1,
        },
        "outputs": {},
        "tasks": [_BG_OK_TASK],
    }
    assert job.json_summary() == summary

    # run in foreground to verify same result
    ensemble = ENSEMBLE_BACKGROUND.replace("      background: true\n", "")
    runner = Runner(YamlManifest(ensemble))
    job = runner.run(JobOptions(instance="test_node", startTime=1, skip_save=True))
    assert job.json_summary() == summary


class ExitedPopen(subprocess.Popen):
    """Returns once the child has exited, as when the parent is descheduled
    after forking."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.wait()


@pytest.mark.parametrize(
    "initial_sleep, suspends", [(False, 1), (True, 0)], ids=["no-initial-sleep", "initial-sleep"]
)
def test_background_exited_command_suspends(monkeypatch, initial_sleep, suspends):
    """Without initial_sleep a background task yields control before completing,
    even if its command has already exited."""
    suspended = []
    suspend = TaskView.suspend

    def spy(self, *args, **kwargs):
        suspended.append(self)
        return suspend(self, *args, **kwargs)

    monkeypatch.setattr(TaskView, "suspend", spy)
    monkeypatch.setattr(subprocess, "Popen", ExitedPopen)
    ensemble = ENSEMBLE_BACKGROUND
    if not initial_sleep:
        ensemble = ensemble.replace("      initial_sleep: 0.5\n", "")
    runner = Runner(YamlManifest(ensemble))
    job = runner.run(JobOptions(instance="test_node", startTime=1, skip_save=True))
    assert job.json_summary()["tasks"] == [_BG_OK_TASK]
    assert len(suspended) == suspends


def test_background_slow_command(caplog):
    """Slow command triggers resume cycles, eventually completes without re-rendering."""
    runner = Runner(YamlManifest(ENSEMBLE_BACKGROUND_SLOW))
    with caplog.at_level("DEBUG"):
        job = runner.run(JobOptions(instance="test_node", startTime=1, skip_save=True))
    assert job.json_summary() == {
        "job": {
            "id": "A01110000000",
            "status": "ok",
            "total": 1,
            "ok": 1,
            "error": 0,
            "unknown": 0,
            "skipped": 0,
            "changed": 1,
        },
        "outputs": {},
        "tasks": [_BG_OK_TASK],
    }
    # Verify the task was only rendered once (not re-rendered on each resume cycle)
    render_count = sum(
        1
        for r in caplog.records
        if "rendering" in r.message and "test_node" in r.message
    )
    assert render_count == 1, f"Expected 1 render, got {render_count}"


def test_background_cancel_on_job_timeout(caplog):
    """Job timeout stops a background shell, result is collected."""
    runner = Runner(YamlManifest(ENSEMBLE_BACKGROUND_SLOW))
    with caplog.at_level("DEBUG"):
        job = runner.run(JobOptions(instance="test_node", startTime=1, skip_save=True, timeout=1))
    assert job.json_summary() == {
        "job": {
            "id": "A01110000000",
            "status": "error",
            "total": 1,
            "ok": 0,
            "error": 1,
            "unknown": 0,
            "skipped": 0,
            "changed": 1,
        },
        "outputs": {},
        "tasks": [_BG_ERROR_TASK],
    }
    messages = [f"{r.name} {r.levelname}: {r.getMessage()[:200]}" for r in caplog.records]
    assert any("shell task run failure" in m for m in messages), messages
    # the task's timeout is capped at the job's remaining time, so either can stop it first
    stopped = ("Background shell cancelled", "Background shell timed out")
    assert any(s in m for m in messages for s in stopped), messages
    result = list(job.workDone.values())[0].result.result
    assert result["returncode"] is not None
    assert "stderr" in result
    assert "stdout" in result


def test_background_cancel_on_task_timeout():
    """Task timeout terminates background shell, result variables are captured."""
    runner = Runner(YamlManifest(ENSEMBLE_BACKGROUND_TIMEOUT))
    job = runner.run(JobOptions(instance="test_node", startTime=1, skip_save=True))
    assert job.json_summary() == {
        "job": {
            "id": "A01110000000",
            "status": "error",
            "total": 1,
            "ok": 0,
            "error": 1,
            "unknown": 0,
            "skipped": 0,
            "changed": 1,
        },
        "outputs": {},
        "tasks": [_BG_ERROR_TASK],
    }
    result = list(job.workDone.values())[0].result.result
    assert result["returncode"] is not None
    assert "stderr" in result
    assert "stdout" in result
    assert result["timeout"] == 1


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_background_timeout_lets_command_stop_its_children(tmp_path):
    pid_file = tmp_path / "child.pid"
    ensemble = ENSEMBLE_BACKGROUND_TIMEOUT.replace(
        "command: sleep 30", f"command: [{write_stub(tmp_path)}, {pid_file}]"
    )
    runner = Runner(YamlManifest(ensemble))
    job = runner.run(JobOptions(instance="test_node", startTime=1, skip_save=True))
    assert job.status == Status.error
    assert_process_exits(read_pid(pid_file))


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_background_abandoned_lets_command_stop_its_children(tmp_path):
    pid_file = tmp_path / "child.pid"
    task = SimpleNamespace(
        inputs={},
        configSpec=SimpleNamespace(timeout=None),
        job=None,
        logger=logging.getLogger("test_shell"),
        suspend=lambda pause: None,
    )
    run = ShellConfigurator()._run_subprocess_background(
        task, [str(write_stub(tmp_path)), str(pid_file)], echo=False
    )
    next(run)
    child = read_pid(pid_file)

    run.close()

    assert_process_exits(child)



ENSEMBLE_BACKGROUND_RESULT_VARS = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        test_node:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              operations:
                create:
                  implementation:
                    primary:
                      type: unfurl.artifacts.ShellExecutable
                      file: dummy.sh
                      contents: |
                        echo '{{"a_output": 42}}'
                      properties:
                        outputsTemplate: "{{{{ stdout | from_json }}}}"
                        resultTemplate: |
                          {{% if returncode == 0 and stdout | from_json %}}
                          readyState:
                            local: ok
                          {{% endif %}}
                  inputs:
                    background: true
                    {extra_inputs}
                  outputs:
                    a_output:
                      type: integer
                      description: Test output parameter
"""


@pytest.mark.parametrize("initial_sleep", [0, 0.5], ids=["resume-loop", "initial-sleep"])
def test_background_result_variables(initial_sleep):
    """Background shell sets the same result variables (returncode, stdout, etc.) as blocking shell."""
    extra = f"initial_sleep: {initial_sleep}" if initial_sleep else ""
    ensemble = ENSEMBLE_BACKGROUND_RESULT_VARS.format(extra_inputs=extra)
    runner = Runner(YamlManifest(ensemble))
    job = runner.run(JobOptions(startTime=1, skip_save=True))
    summary = job.json_summary()
    assert summary == {
        "job": {
            "id": "A01110000000",
            "status": "ok",
            "total": 1,
            "ok": 1,
            "error": 0,
            "unknown": 0,
            "skipped": 0,
            "changed": 1,
        },
        "outputs": {},
        "tasks": [
            {
                **_BG_OK_TASK,
            }
        ],
    }
    task = list(job.workDone.values())[0]
    assert task.outputs == {"a_output": 42}
    result = task.result.result
    assert result["returncode"] == 0
    assert "a_output" in result["stdout"]
    assert result["error"] is None
    assert result["timeout"] is None


BACKGROUND_ARTIFACT_PYTHON = """
import unfurl
import tosca

class Waiter(tosca.nodes.Root):
    def create(self, **kw):
        return unfurl.artifacts.ShellExecutable(command=%r, background=True)

class Marker(tosca.nodes.Root):
    def create(self, **kw):
        return unfurl.artifacts.ShellExecutable(command=%r)

a_waiter = Waiter()
b_marker = Marker()
"""


def test_background_artifact_lets_other_tasks_run(tmp_path):
    """A ShellExecutable declared with background=True suspends its task so the job runs the next one."""
    started = tmp_path / "started"
    marker = tmp_path / "marker"
    # each waits for the other, so both succeed only if they run at the same time
    wait = "for i in $(seq 50); do [ -f %s ] && %s; sleep 0.1; done; exit 1"
    waiter = f"touch {started}; " + wait % (marker, "exit 0")
    marker_cmd = wait % (started, f"touch {marker} && exit 0")
    python_src = BACKGROUND_ARTIFACT_PYTHON % (waiter, marker_cmd)
    service_template = python_src_to_yaml_obj(python_src, {})
    ensemble = dict(
        apiVersion="unfurl/v1.0.0",
        kind="Ensemble",
        spec=dict(service_template=service_template),
    )
    stream = io.StringIO()
    yaml.dump(ensemble, stream)
    job = Runner(YamlManifest(stream.getvalue())).run(
        JobOptions(startTime=1, skip_save=True)
    )
    summary = job.json_summary()
    assert summary["job"]["ok"] == 2, summary


ENSEMBLE_BACKGROUND_ARTIFACT = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        test_node:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              operations:
                create:
                  implementation:
                    primary:
                      type: unfurl.artifacts.ShellExecutable
                      file: dummy.sh
                      contents: echo hi
                      properties: {properties}
                  inputs: {inputs}
"""


@pytest.mark.parametrize(
    "properties, inputs, suspends",
    [
        ("{}", "{}", False),
        ("{background: false}", "{}", False),
        ("{background: true, poll: 0.1}", "{}", True),
        ("{}", "{background: true, initial_sleep: 0}", True),
    ],
    ids=["unset", "false", "property", "input"],
)
def test_background_not_digested(monkeypatch, properties, inputs, suspends):
    """Running in the background doesn't change a ShellExecutable task's digest."""
    suspended = []
    suspend = TaskView.suspend

    def spy(self, *args, **kwargs):
        suspended.append(self)
        return suspend(self, *args, **kwargs)

    monkeypatch.setattr(TaskView, "suspend", spy)
    ensemble = ENSEMBLE_BACKGROUND_ARTIFACT.format(properties=properties, inputs=inputs)
    job = Runner(YamlManifest(ensemble)).run(JobOptions(startTime=1, skip_save=True))
    assert job.json_summary()["job"]["ok"] == 1
    assert bool(suspended) == suspends
    digest = save_task(list(job.workDone.values())[0])
    assert digest["digestKeys"] == "command,keeplines"
    # the digest recorded before background was declared
    assert digest["digestValue"] == "4dcf4dd25b658cfb97aef5449ecb391a707ec57b"


ENSEMBLE_BACKGROUND_ECHO = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
configurations:
  create:
    implementation:
      className: unfurl.configurators.shell.ShellConfigurator
    inputs:
      command: 'echo background-stdout-mark; echo background-stderr-mark 1>&2'
      background: true
      initial_sleep: 0.2
      {extra_inputs}
spec:
  service_template:
    topology_template:
      node_templates:
        test_node:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              +/configurations:
"""


def test_background_echo_streams_to_stdout(capsys):
    """With echo=true (the default for verbose>=0), background stdout/stderr
    is streamed live to sys.stdout/sys.stderr."""
    ensemble = ENSEMBLE_BACKGROUND_ECHO.format(extra_inputs="")
    runner = Runner(YamlManifest(ensemble))
    job = runner.run(JobOptions(instance="test_node", startTime=1, skip_save=True))
    assert job.json_summary()["job"]["ok"] == 1
    captured = capsys.readouterr()
    assert "background-stdout-mark" in captured.out
    assert "background-stderr-mark" in captured.err
    # And the result should still contain the full output
    result = list(job.workDone.values())[0].result.result
    assert "background-stdout-mark" in result["stdout"]
    assert "background-stderr-mark" in result["stderr"]


def test_background_echo_disabled(capsys):
    """echo=false suppresses live streaming; output reaches the final result only."""
    ensemble = ENSEMBLE_BACKGROUND_ECHO.format(extra_inputs="echo: false")
    runner = Runner(YamlManifest(ensemble))
    job = runner.run(JobOptions(instance="test_node", startTime=1, skip_save=True))
    assert job.json_summary()["job"]["ok"] == 1
    captured = capsys.readouterr()
    assert "background-stdout-mark" not in captured.out
    assert "background-stderr-mark" not in captured.err
    result = list(job.workDone.values())[0].result.result
    assert "background-stdout-mark" in result["stdout"]
    assert "background-stderr-mark" in result["stderr"]


def test_background_echo_progressive(capsys):
    """Output that arrives during the poll loop (not just at exit) is still
    streamed live — verifies echo() runs across multiple poll iterations."""
    # Three echos separated by sleeps so output trickles across poll cycles.
    ensemble = ENSEMBLE_BACKGROUND_ECHO.replace(
        "echo background-stdout-mark; echo background-stderr-mark 1>&2",
        "echo line1; sleep 0.3; echo line2; sleep 0.3; echo line3",
    ).format(extra_inputs="")
    runner = Runner(YamlManifest(ensemble))
    job = runner.run(JobOptions(instance="test_node", startTime=1, skip_save=True))
    assert job.json_summary()["job"]["ok"] == 1
    captured = capsys.readouterr()
    for marker in ("line1", "line2", "line3"):
        assert marker in captured.out, f"{marker!r} missing from streamed stdout"
    result = list(job.workDone.values())[0].result.result
    assert "line1" in result["stdout"]
    assert "line3" in result["stdout"]


def background_task(tmp_path, skip_save=False, dryrun=False):
    job = SimpleNamespace(
        log_path=lambda folder, ext: str(tmp_path / folder / f"job1{ext}"),
        jobOptions=SimpleNamespace(skip_save=skip_save, planOnly=False, dryrun=dryrun),
    )
    return SimpleNamespace(
        inputs=dict(stop_grace_period=0),
        configSpec=SimpleNamespace(timeout=20, operation="configure"),
        job=job,
        target=SimpleNamespace(name="test"),
        logger=logging.getLogger("test_shell"),
        suspend=lambda pause: None,
    )


def finish(run):
    while True:
        try:
            next(run)
            time.sleep(0.02)
        except StopIteration as stop:
            return stop.value


@pytest.mark.parametrize("initial_sleep", [0, 10])
@pytest.mark.parametrize("echo", [True, False])
def test_background_output_larger_than_a_pipe(tmp_path, capsys, echo, initial_sleep):
    task = background_task(tmp_path)
    task.inputs["initial_sleep"] = initial_sleep
    script = "import sys; sys.stdout.write('x' * 500000); sys.stderr.write('y' * 500000)"
    start = time.monotonic()
    result = finish(
        ShellConfigurator()._run_subprocess_background(
            task, [sys.executable, "-c", script], echo=echo
        )
    )
    assert time.monotonic() - start < 9  # didn't block until initial_sleep or the timeout
    assert (result.returncode, result.timeout) == (0, None)
    assert (result.stdout, result.stderr) == ("x" * 500000, "y" * 500000)
    assert "output_paths" not in result.__dict__  # it's saved
    assert sorted((tmp_path / "jobs").iterdir()) == sorted(
        Path(path) for path in result.output_paths.values()
    )
    logged = _log_output(task, result, "stdout")
    assert logged.endswith(f"full output logged to {result.output_paths['stdout']}")
    assert len(list((tmp_path / "jobs").iterdir())) == 2  # not written a second time
    captured = capsys.readouterr()
    assert captured.out.count("x") == (500000 if echo else 0)
    assert captured.err.count("y") == (500000 if echo else 0)


@pytest.mark.parametrize("skip_save", [True, False])
def test_background_output_can_be_read_while_it_runs(tmp_path, monkeypatch, skip_save):
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temp))
    go = tmp_path / "go"
    run = ShellConfigurator()._run_subprocess_background(
        background_task(tmp_path, skip_save),
        f"echo one; echo two >&2; for i in $(seq 200); do [ -e {go} ] && break; sleep 0.05; done; echo three",
        shell=True,
        echo=False,
    )
    next(run)
    folder = temp if skip_save else tmp_path / "jobs"
    (stdout,) = folder.glob("*stdout*.log")
    (stderr,) = folder.glob("*stderr*.log")
    if not skip_save:
        assert stdout.name.startswith("job1-test-configure-stdout-")
        assert not list(temp.iterdir())
    deadline = time.monotonic() + 10
    while not (stdout.read_text() and stderr.read_text()) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert (stdout.read_text(), stderr.read_text()) == ("one\n", "two\n")
    assert stdout.stat().st_mode & 0o777 == stderr.stat().st_mode & 0o777 == 0o600
    go.touch()
    assert finish(run).stdout == "one\nthree\n"
    assert not list(folder.iterdir())


@pytest.mark.parametrize("skip_save", [True, False])
@pytest.mark.parametrize("how", ["exit", "timeout", "cancel"])
def test_background_output_of_a_failed_command_is_kept(tmp_path, caplog, how, skip_save):
    caplog.set_level(logging.INFO)
    task = background_task(tmp_path, skip_save)
    task.inputs["stop_grace_period"] = 5
    if how == "timeout":
        task.configSpec.timeout = 1
    # exits with 0 when it's stopped
    wait = "exit 3" if how == "exit" else "trap 'exit 0' TERM; while :; do sleep 0.05; done"
    run = ShellConfigurator()._run_subprocess_background(
        task, f"printf '\\033[31mred\\033[0m\\n'; {wait}", shell=True, echo=False
    )
    if how == "cancel":
        next(run)
        time.sleep(0.5)
        with pytest.raises(StopIteration) as stop:
            run.send(Cancel("stopped"))
        result = stop.value.value
    else:
        result = finish(run)
    starting = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("stdout is in ") for m in starting)
    if skip_save:
        assert result.output_paths == {}
        return
    (kept,) = (tmp_path / "jobs").iterdir()  # stderr is empty
    assert result.output_paths == {"stdout": str(kept)}
    assert kept.read_text() == "red\n"
    assert kept.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("echo", [True, False])
def test_foreground_output_larger_than_a_pipe(tmp_path, capsys, echo):
    script = "import sys; sys.stdout.write('x' * 500000); sys.stderr.write('y' * 10)"
    result = ShellConfigurator().run_process(
        [sys.executable, "-c", script], echo=echo, task=background_task(tmp_path)
    )
    assert (result.returncode, result.timeout) == (0, None)
    assert (result.stdout, result.stderr) == ("x" * 500000, "y" * 10)
    # too long for the log: kept, and the short stderr isn't
    assert list(result.output_paths) == ["stdout"]
    assert [p.name for p in (tmp_path / "jobs").iterdir()] == [Path(result.output_paths["stdout"]).name]
    assert capsys.readouterr().out.count("x") == (500000 if echo else 0)


def test_foreground_output_can_be_read_while_it_runs(tmp_path, capsys):
    go = tmp_path / "go"
    seen = {}

    def watch():
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not seen.get("stdout"):
            for path in (tmp_path / "jobs").glob("*stdout*.log") if (tmp_path / "jobs").exists() else []:
                seen["stdout"] = path.read_text()
            time.sleep(0.02)
        echoed = ""
        while time.monotonic() < deadline and not echoed:  # echoed at the next poll
            echoed += capsys.readouterr().out
            time.sleep(0.02)
        seen["echoed"] = echoed
        go.touch()

    watcher = threading.Thread(target=watch)
    watcher.start()
    result = ShellConfigurator().run_process(
        f"echo one; for i in $(seq 200); do [ -e {go} ] && break; sleep 0.05; done; echo two",
        shell=True,
        task=background_task(tmp_path),
    )
    watcher.join()
    assert seen["stdout"] == "one\n"
    assert seen["echoed"] == "one\n"  # before the command ended
    assert result.stdout == "one\ntwo\n"
    assert not list((tmp_path / "jobs").iterdir())


def test_foreground_timeout_keeps_the_output(tmp_path):
    # exits with 0 when it's stopped
    result = ShellConfigurator().run_process(
        "trap 'exit 0' TERM; echo started; while :; do sleep 0.05; done",
        shell=True,
        timeout=1,
        task=background_task(tmp_path),
        stop_grace_period=5,
    )
    assert result.timeout == 1 and result.returncode == 0
    assert result.stdout == "started\n"
    assert Path(result.output_paths["stdout"]).read_text() == "started\n"


def test_dispatch_run_streams_a_foreground_command(tmp_path):
    run = ShellConfigurator()._dispatch_run(
        background_task(tmp_path), "echo hi; exit 3", shell=True, background=False
    )
    with pytest.raises(StopIteration) as stop:
        next(run)  # the foreground branch doesn't yield
    result = stop.value.value
    assert result.stdout == "hi\n"
    assert Path(result.output_paths["stdout"]).read_text() == "hi\n"


def test_a_dry_run_writes_its_output_files_with_its_log(tmp_path):
    result = ShellConfigurator().run_process(
        "echo hi; exit 1", shell=True, task=background_task(tmp_path, dryrun=True)
    )
    assert [p.parent.name for p in map(Path, result.output_paths.values())] == ["planned"]
    assert not (tmp_path / "jobs").exists()


def test_foreground_without_a_task_uses_pipes(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    result = ShellConfigurator().run_process("echo hi", shell=True)
    assert result.stdout == "hi\n"
    assert not hasattr(result, "output_paths")
    assert not list(tmp_path.iterdir())


def test_a_shell_task_streams_its_output(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    ensemble = ENSEMBLE_BACKGROUND_ECHO.replace("      background: true\n", "").format(extra_inputs="")
    runner = Runner(YamlManifest(ensemble))
    job = runner.run(JobOptions(instance="test_node", startTime=1, skip_save=True))
    assert job.json_summary()["job"]["ok"] == 1
    messages = [r.getMessage() for r in caplog.records]
    assert any("stdout is in " in m for m in messages)


def test_background_output_files_are_removed_if_the_command_cant_start(tmp_path):
    run = ShellConfigurator()._run_subprocess_background(
        background_task(tmp_path), [str(tmp_path / "missing")], echo=False
    )
    with pytest.raises(FileNotFoundError):
        next(run)
    assert not list((tmp_path / "jobs").iterdir())


def test_background_echo_keeps_split_characters(tmp_path, capsys):
    go = tmp_path / "go"
    run = ShellConfigurator()._run_subprocess_background(
        background_task(tmp_path),
        f"printf '\\303'; touch {go}.1; for i in $(seq 200); do [ -e {go} ] && break; sleep 0.05; done; printf '\\251'",
        shell=True,
        echo=True,
    )
    next(run)
    while not (tmp_path / "go.1").exists():
        time.sleep(0.02)
    next(run)
    go.touch()
    assert finish(run).stdout == "é"
    assert capsys.readouterr().out == "é"


@pytest.mark.parametrize(
    "job", [None, SimpleNamespace(jobOptions=SimpleNamespace(skip_save=True))]
)
def test_long_output_is_truncated_when_not_saved(job):
    """Output too long to log, from a task that saves no log file (no job, or
    a job that skips saving, as a dry run can), is logged truncated, not
    whole: a provider schema's stdout is many MB."""
    from unfurl.configurators.shell import FILELOG_TRUNCATE_LENGTH, _log_output

    task = SimpleNamespace(job=job)
    long = "x" * (FILELOG_TRUNCATE_LENGTH * 4)
    logged = _log_output(task, SimpleNamespace(stdout=long), "stdout")
    assert len(logged) < FILELOG_TRUNCATE_LENGTH, len(logged)
    assert "not logged" in logged
    short = "y" * 10
    assert _log_output(task, SimpleNamespace(stdout=short), "stdout") == short


RECORDED_SECRET_ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        test:
          type: tosca:Root
          properties:
            script: |
              echo kubectl --server https://h --token dummy-job-token get pods
              echo restarted
          interfaces:
            Standard:
              operations:
                configure:
                  implementation:
                    className: Cmd
                  inputs:
                    cmd: "{{ SELF.script }}"
                    arguments:
                      secretName: my-app
"""


def test_job_records_dont_hold_a_command_line_token(tmp_path, monkeypatch):
    from unfurl.localenv import LocalEnv

    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(RECORDED_SECRET_ENSEMBLE)

    def deploy(start):
        manifest = LocalEnv(str(ensemble), homePath="").get_manifest()
        job = Runner(manifest).run(JobOptions(startTime=start))
        assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
        assert job.status == Status.ok, job.summary()
        return job

    job = deploy(1)
    # the command itself ran with the token
    (task,) = job.workDone.values()
    assert "dummy-job-token" in task.result.result["stdout"]
    records = list((tmp_path / "jobs").glob("*.yaml"))
    assert records
    for record in records:
        text = record.read_text()
        assert "get pods" in text
        assert "dummy-job-token" not in text
        assert record.stat().st_mode & 0o777 == 0o600
    # redacting the record isn't seen as a change
    assert not deploy(2).workDone


def test_stdout_log_is_owner_only(tmp_path):
    from types import SimpleNamespace
    from unfurl.configurators.shell import FILELOG_TRUNCATE_LENGTH, _log_output

    log_path = tmp_path / "jobs" / "job-test-stdout.log"
    job = SimpleNamespace(
        log_path=lambda ext: str(log_path), jobOptions=SimpleNamespace(skip_save=False)
    )
    task = SimpleNamespace(job=job, target=SimpleNamespace(name="test"))
    output = "x" * (FILELOG_TRUNCATE_LENGTH + 1)
    _log_output(task, SimpleNamespace(stdout=output), "stdout")
    assert log_path.read_text() == output
    assert log_path.stat().st_mode & 0o777 == 0o600



@pytest.mark.parametrize("mode", ["pipes", "output files", "background"])
def test_a_command_can_exit_without_reading_its_input(tmp_path, mode):
    """Input larger than a pipe, to a command that exits at once: the write's broken pipe isn't an error."""
    cmd = [sys.executable, "-c", "pass"]
    big_input = "x" * 1_000_000
    configurator = ShellConfigurator()
    if mode == "background":
        result = finish(
            configurator._run_subprocess_background(
                background_task(tmp_path), cmd, echo=False, input=big_input
            )
        )
    else:
        task = background_task(tmp_path) if mode == "output files" else None
        result = configurator.run_process(cmd, input=big_input, task=task)
    assert (result.returncode, result.error) == (0, None)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such lock")
@pytest.mark.parametrize("state", ["running", "ignores SIGTERM", "exited", "collected"])
def test_stopping_a_command_whose_wait_was_interrupted(state: str) -> None:
    trap = "trap '' TERM; " if state == "ignores SIGTERM" else ""
    script = "exit 3" if state in ("exited", "collected") else f"{trap}echo up; while :; do sleep 0.1; done"
    proc = subprocess.Popen(["sh", "-c", script], stdout=subprocess.PIPE)
    assert proc.stdout
    proc.stdout.readline()  # it's up, or it exited
    if state == "collected":
        os.waitpid(proc.pid, 0)
    # a signal can leave the lock like this in the middle of Popen.wait(timeout)
    proc._waitpid_lock.acquire()
    assert proc.poll() is None
    stopping = threading.Thread(target=_terminate_process, args=(proc, 0.5), daemon=True)
    stopping.start()
    stopping.join(10)
    assert not stopping.is_alive()
    expected = {"running": -signal.SIGTERM, "ignores SIGTERM": -signal.SIGKILL, "collected": -signal.SIGTERM}
    if state == "exited":  # it may still be exiting when it gets the signal
        assert proc.returncode in (3, -signal.SIGTERM)
    else:
        assert proc.returncode == expected[state]
