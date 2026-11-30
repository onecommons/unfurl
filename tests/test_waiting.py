import io
from typing import Set

from click.testing import CliRunner

from unfurl.configurator import Configurator
from unfurl.job import Job, JobOptions, Runner
from unfurl.support import NodeState, Status
from unfurl.testing import init_project, run_cmd, run_job_cmd
from unfurl.yamlmanifest import YamlManifest

# "<target>:<operation>" for each operation that waits instead of running
WAITING: Set[str] = set()


class WaitingConfigurator(Configurator):
    def run(self, task):
        task.inputs.get("version")  # read it, so changing it reconfigures
        if f"{task.target.name}:{task.configSpec.operation}" in WAITING:
            yield task.awaiting()
        else:
            yield task.done(True, modified=True)


def _op(name: str) -> str:
    return f"""
                {name}:
                  implementation:
                    className: tests.test_waiting.WaitingConfigurator"""


# b1 requires a, and b2 reads an attribute of a
MANIFEST = f"""
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      Waiter:
        derived_from: tosca:Root
        attributes:
          registration_id:
            type: string
            required: false
    topology_template:
      node_templates:
        a:
          type: Waiter
          interfaces:
            Standard:
              operations:{_op("create")}{_op("configure")}
                  inputs:
                    version: 1{_op("delete")}
            Install:
              operations:{_op("check")}
        b1:
          type: tosca:Root
          requirements:
            - dependency: a
          interfaces:
            Standard:
              operations:{_op("configure")}
        b2:
          type: tosca:Root
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Template
                  inputs:
                    run:
                      eval: ::a::registration_id
                    done:
                      status: ok
"""


def _tasks(job: Job):
    return [(t.target.name, t.configSpec.operation) for t in job.workDone.values()]


def _outcomes(job: Job):
    return {
        (t.target.name, t.configSpec.operation): (
            "waiting" if t.waiting else t.local_status and t.local_status.name
        )
        for t in job.workDone.values()
    }


def test_a_waiting_task_holds_back_its_workflow_and_dependents():
    WAITING.clear()
    WAITING.add("a:create")
    job = Runner(YamlManifest(MANIFEST)).run(
        JobOptions(startTime=1, out=io.StringIO())
    )
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    assert _outcomes(job) == {
        ("a", "create"): "waiting",
        ("a", "configure"): "waiting",  # the rest of a's workflow
        ("b1", "configure"): "waiting",  # requires a
        ("b2", "configure"): "waiting",  # reads a's attribute
    }
    a = job.rootResource.find_resource("a")
    assert a.status == Status.pending and a.state == NodeState.creating
    assert job.rootResource.find_resource("b1").status == Status.pending
    stats = job.stats()
    assert stats["waiting"] == 4 and stats["error"] == 0, stats
    assert job.status == Status.pending


def _project(runner: CliRunner) -> None:
    init_project(runner)
    with open("ensemble/ensemble.yaml", "w") as f:
        f.write(MANIFEST)


def test_a_rerun_completes_a_waiting_create():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        WAITING.add("a:create")
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 1)
        assert summary["job"]["waiting"] == 4, summary["job"]

        WAITING.clear()
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 2)
        assert _outcomes(job) == {
            ("a", "create"): "ok",
            ("a", "configure"): "ok",
            ("b1", "configure"): "ok",
            ("b2", "configure"): "ok",
        }
        assert job.rootResource.find_resource("a").status == Status.ok


def test_a_rerun_completes_a_waiting_configure():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        WAITING.add("a:configure")
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 1)
        assert _outcomes(job)[("a", "create")] == "ok"
        assert _outcomes(job)[("a", "configure")] == "waiting"

        WAITING.clear()
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 2)
        # create already ran, so only configure runs again
        assert ("a", "create") not in _tasks(job)
        assert _outcomes(job)[("a", "configure")] == "ok"
        assert job.rootResource.find_resource("a").status == Status.ok


def test_a_rerun_completes_a_waiting_delete():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        run_job_cmd(runner, ["deploy", "--approve"], 1)
        WAITING.add("a:delete")
        result, job, summary = run_job_cmd(runner, ["teardown", "--approve"], 2)
        assert _outcomes(job)[("a", "delete")] == "waiting"
        assert job.rootResource.find_resource("a").status == Status.ok

        WAITING.clear()
        result, job, summary = run_job_cmd(runner, ["teardown", "--approve"], 3)
        assert _outcomes(job)[("a", "delete")] == "ok"


def test_a_rerun_completes_a_waiting_check():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        run_job_cmd(runner, ["deploy", "--approve"], 1)
        WAITING.add("a:check")
        result, job, summary = run_job_cmd(runner, ["check"], 2)
        assert _outcomes(job)[("a", "check")] == "waiting"
        assert job.rootResource.find_resource("a").status == Status.ok

        WAITING.clear()
        result, job, summary = run_job_cmd(runner, ["check"], 3)
        assert _outcomes(job)[("a", "check")] == "ok"


def test_a_waiting_job_exits_65():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        WAITING.add("a:create")
        result = runner.invoke(
            __import__("unfurl.__main__", fromlist=["cli"]).cli,
            ["deploy", "--approve", "--jobexitcode", "error", "--starttime", "1"],
            env=dict(UNFURL_HOME=""),
        )
        assert result.exit_code == 65, result.output


def test_a_rerun_completes_a_waiting_update():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        run_job_cmd(runner, ["deploy", "--approve"], 1)

        # change an input a's configure reads, so the next deploy reconfigures it
        with open("ensemble/ensemble.yaml") as f:
            manifest = f.read()
        assert manifest.count("version: 1\n") == 1, manifest
        with open("ensemble/ensemble.yaml", "w") as f:
            # a new size: the manifest cache only notices a change in the file's size
            f.write(manifest.replace("version: 1\n", "version: 22\n"))

        WAITING.add("a:configure")
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 2)
        assert _outcomes(job)[("a", "configure")] == "waiting"
        assert job.rootResource.find_resource("a").status == Status.ok

        WAITING.clear()
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 3)
        assert _outcomes(job).get(("a", "configure")) == "ok", _tasks(job)


def test_a_job_log_with_tasks_that_couldnt_run_matches_the_schema():
    import glob
    import json
    import os

    import unfurl
    from unfurl.util import find_schema_errors
    from unfurl.yamlloader import load_yaml, yaml

    schema_path = os.path.join(os.path.dirname(unfurl.__file__), "changelog-schema.json")
    with open(schema_path) as f:
        schema = json.load(f)
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        WAITING.add("a:create")
        run_job_cmd(runner, ["deploy", "--approve"], 1)
        (log,) = glob.glob("ensemble/jobs/*.yaml")
        with open(log) as f:
            changelog = json.loads(json.dumps(load_yaml(yaml, f.read())))
    # b1 didn't run, so its result is a message
    results = [change.get("result") for change in changelog["changes"]]
    assert "it requires an instance that is waiting for a result" in results
    assert not find_schema_errors(changelog, schema, schema_path)


def test_a_dependent_of_a_waiting_ok_instance_waits():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        run_job_cmd(runner, ["deploy", "--approve"], 1)
        # a is ok, and its configure waits: b1, which requires it, waits too
        WAITING.add("a:configure")
        args = ["deploy", "--approve", "--force"]
        result, job, summary = run_job_cmd(runner, args, 2)
        assert job.rootResource.find_resource("a").status == Status.ok
        assert _outcomes(job)[("a", "configure")] == "waiting"
        assert _outcomes(job)[("b1", "configure")] == "waiting"


def test_a_check_doesnt_wait_for_a_waiting_check():
    runner = CliRunner()
    with runner.isolated_filesystem():
        init_project(runner)
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(
                MANIFEST.replace(
                    "            - dependency: a\n"
                    "          interfaces:\n"
                    "            Standard:\n"
                    f"              operations:{_op('configure')}\n",
                    "            - dependency: a\n"
                    "          interfaces:\n"
                    "            Standard:\n"
                    f"              operations:{_op('configure')}\n"
                    "            Install:\n"
                    f"              operations:{_op('check')}\n",
                )
            )
        WAITING.clear()
        run_job_cmd(runner, ["deploy", "--approve"], 1)
        WAITING.add("a:check")
        result, job, summary = run_job_cmd(runner, ["check"], 2)
        assert _outcomes(job)[("a", "check")] == "waiting"
        assert _outcomes(job)[("b1", "check")] == "ok"
