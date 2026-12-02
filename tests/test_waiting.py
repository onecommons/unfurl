import io
from typing import Set

import pytest

from click.testing import CliRunner

from unfurl.configurator import Configurator
from unfurl.job import Job, JobOptions, Runner
from unfurl.support import NodeState, Status
from unfurl.testing import init_project, run_cmd, run_job_cmd
from unfurl.yamlmanifest import YamlManifest
from tests.utils import plain

# "<target>:<operation>" for each operation that waits instead of running
WAITING: Set[str] = set()
# "<target>:<operation>" for each operation that fails
FAILING: Set[str] = set()
# "<target>:<operation>" for each operation whose configurator decides not to run
CANCELLED: Set[str] = set()
# "<target>:<operation>" for each operation that also starts its target
STARTS: Set[str] = set()


class WaitingConfigurator(Configurator):
    def should_run(self, task):
        if f"{task.target.name}:{task.configSpec.operation}" in CANCELLED:
            return False
        return super().should_run(task)

    def run(self, task):
        task.inputs.get("version")  # read it, so changing it reconfigures
        if f"{task.target.name}:{task.configSpec.operation}" in WAITING:
            yield task.awaiting()
        elif f"{task.target.name}:{task.configSpec.operation}" in FAILING:
            yield task.done(False, modified=False)
        elif f"{task.target.name}:{task.configSpec.operation}" in STARTS:
            task.target.state = NodeState.started
            yield task.done(True, modified=True)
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


def _plan_task_id(runner, instance: str, operation: str, args=()) -> str:
    import json

    result = run_cmd(runner, ["plan", "--output", "json", *args])
    plan = json.loads(result.output[result.output.index("[") : result.output.rindex("]") + 1])
    for node in plan:
        if node.get("instance") == instance:
            stack = list(node.get("plan", []))
            while stack:
                item = stack.pop()
                if item.get("operation") == operation:
                    return item["task_id"]
                stack.extend(item.get("sequence", []))
    raise AssertionError(f"{operation} on {instance} isn't in the plan")


def _paused(job: Job):
    """The (instance, operation) of each paused operation; an entry's key is "Interface.operation"."""
    return {
        (name, key.rpartition(".")[2])
        for name, key, step in (
            (i.name, k, s)
            for i in job.rootResource.get_self_and_descendants()
            for k, s in (i.pending_steps or {}).items()
        )
        if step.get("kind") == "pause"
    }


def test_run_until_pauses_the_rest_and_a_rerun_continues():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        task_id = _plan_task_id(runner, "a", "create")
        args = ["deploy", "--approve", "--run-until", task_id]
        result, job, summary = run_job_cmd(runner, args, 1)
        assert _outcomes(job)[("a", "create")] == "ok"
        assert _outcomes(job)[("a", "configure")] == "waiting"
        assert job.status == Status.pending
        assert ("a", "configure") in _paused(job)
        assert "Rerun the same command to continue" in job.print_summary_table()
        # the manifest stores the pause under its key, with the paused task's change ID
        from unfurl.yamlloader import load_yaml, yaml

        with open("ensemble/ensemble.yaml") as f:
            stored = load_yaml(yaml, f.read())["status"]["instances"]["a"]["pending_steps"]
        pause = stored["Standard.configure"]
        assert list(pause) == ["step_id", "changeId", "kind", "workflow"]
        assert pause["step_id"] == _plan_task_id(runner, "a", "configure")
        (paused_task,) = [
            t for t in job.workDone.values()
            if (t.target.name, t.configSpec.operation) == ("a", "configure")
        ]
        assert pause["changeId"] == paused_task.changeId
        with open("ensemble/jobs.tsv") as f:
            assert any(line.startswith(paused_task.changeId + "\t") for line in f)

        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 2)
        assert ("a", "create") not in _tasks(job)
        assert set(_outcomes(job).values()) == {"ok"}, _outcomes(job)
        assert not _paused(job)


def test_step_runs_one_task_at_a_time():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        ran = []
        for i in range(1, 10):
            result, job, summary = run_job_cmd(runner, ["deploy", "--approve", "--step"], i)
            done = [t for t, outcome in _outcomes(job).items() if outcome == "ok"]
            assert len(done) <= 1, _outcomes(job)
            ran += done
            if job.status == Status.ok:
                break
        assert set(ran) == {("a", "create"), ("a", "configure"), ("b1", "configure"), ("b2", "configure")}
        assert not _paused(job)


def test_a_rerun_resumes_dependents_that_waited_after_force():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        run_job_cmd(runner, ["deploy", "--approve"], 1)
        WAITING.add("a:configure")
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve", "--force"], 2)
        assert _outcomes(job)[("b1", "configure")] == "waiting"

        WAITING.clear()
        # without --force, only the pause markers select these again
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 3)
        assert _outcomes(job).get(("a", "configure")) == "ok", _tasks(job)
        assert _outcomes(job).get(("b1", "configure")) == "ok", _tasks(job)
        assert not _paused(job)


def test_a_result_for_a_paused_task_is_rejected(caplog):
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        task_id = _plan_task_id(runner, "a", "create")
        run_job_cmd(runner, ["deploy", "--approve", "--run-until", task_id], 1)
        paused_id = _plan_task_id(runner, "a", "configure")
        result = runner.invoke(
            __import__("unfurl.__main__", fromlist=["cli"]).cli,
            ["deploy", "--approve", "--step-result", paused_id + '={"outputs": {}}'],
            env=dict(UNFURL_HOME=""),
        )
        assert result.exit_code != 0
        assert f"task {paused_id} is paused, not waiting for a result" in caplog.text


def test_run_until_an_unknown_task_runs_nothing(caplog):
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        result = runner.invoke(
            __import__("unfurl.__main__", fromlist=["cli"]).cli,
            ["deploy", "--approve", "--run-until", "zzzzzzzz"],
            env=dict(UNFURL_HOME=""),
        )
        assert result.exit_code != 0
        assert "--run-until zzzzzzzz: no task in the plan has that ID" in caplog.text
        assert "started task" not in caplog.text


# b_target can't render until source has set a live attribute
def _out_of_order_manifest(source: str) -> str:
    source_template = f"\n        {source}:\n          type: Source"
    first, last = (source_template, "") if source < "b" else ("", source_template)
    return f"""
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      Source:
        derived_from: tosca:Root
        attributes:
          live: {{type: string}}
        interfaces:
          Standard:
            operations:
              configure:
                implementation: Template
                inputs:
                  done: {{status: ok}}
                  resultTemplate: |
                    - name: SELF
                      attributes: {{live: value}}
      Plain:
        derived_from: tosca:Root
        interfaces:
          Standard:
            operations:
              configure:
                implementation: Template
                inputs:
                  done: {{status: ok}}
                  run: {{get_property: [SELF, value]}}
        properties:
          value: {{type: string, default: ""}}
    topology_template:
      node_templates:{first}
        b_target:
          type: Plain
          properties:
            value: {{eval: "::{source}::live"}}
        c_later:
          type: Plain{last}
"""


@pytest.mark.parametrize(
    "source, expected",
    [
        # the target runs after its source, and c_later stays paused although it was ready first
        ("a_source", dict(a_source="ok", b_target="ok", c_later="waiting")),
        # the target needs a task listed after it, so nothing runs
        ("d_source", dict(b_target="waiting", c_later="waiting", d_source="waiting")),
    ],
)
def test_run_until_never_runs_a_task_the_plan_lists_later(source, expected, caplog):
    from unfurl.planrequests import TaskRequest, get_render_requests

    runner = Runner(YamlManifest(_out_of_order_manifest(source)))
    planned = runner.static_plan(JobOptions(skip_save=True))
    ids = {
        req.target.name: req.task_id
        for req in get_render_requests(planned.plan_requests)
        if isinstance(req, TaskRequest)
    }
    assert list(ids) == list(expected)

    def outcomes(**options):
        job = Runner(YamlManifest(_out_of_order_manifest(source))).run(
            JobOptions(skip_save=True, **options)
        )
        assert not job.unexpectedAbort, job.unexpectedAbort
        return list(job.workDone.values()), {
            t.target.name: "waiting" if t.waiting else t.status.name
            for t in job.workDone.values()
        }

    tasks, _ = outcomes()
    ran = [t.target.name for t in tasks]
    assert ran.index("c_later") < ran.index("b_target"), "the target isn't the first one ready"
    # the text plan lists them in the JSON plan's order, not the order they run in
    (text,) = [
        m for r in caplog.records if (m := r.getMessage()).startswith("Plan for deploy")
    ]
    assert [line.split('"')[1] for line in text.splitlines() if "Node " in line] == list(expected)
    assert outcomes(run_until=ids["b_target"])[1] == expected


def test_a_teardown_paused_part_way_continues():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        run_job_cmd(runner, ["deploy", "--approve"], 1)
        result, job, summary = run_job_cmd(runner, ["teardown", "--approve", "--step"], 2)
        deleted = [t for t, outcome in _outcomes(job).items() if outcome == "ok"]
        assert len(deleted) == 1, _outcomes(job)
        result, job, summary = run_job_cmd(runner, ["teardown", "--approve"], 3)
        assert job.rootResource.find_resource("a").status == Status.absent
        assert not _paused(job)


def test_a_paused_operation_that_then_fails_isnt_paused_any_more():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        FAILING.clear()
        task_id = _plan_task_id(runner, "a", "create")
        run_job_cmd(runner, ["deploy", "--approve", "--run-until", task_id], 1)
        FAILING.add("a:configure")
        try:
            result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 2)
        finally:
            FAILING.clear()
        assert _outcomes(job)[("a", "configure")] == "error"
        assert ("a", "configure") not in _paused(job)


def test_a_rerun_runs_a_paused_operation_planning_would_skip():
    from unfurl.yamlloader import yaml

    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        run_job_cmd(runner, ["deploy", "--approve"], 1)
        # a is configured, so planning alone never selects its create again
        create_id = _plan_task_id(runner, "a", "create", ["--force"])
        with open("ensemble/ensemble.yaml") as f:
            ensemble = yaml.load(f)
        status = ensemble["status"]["instances"]["a"]["readyState"]
        assert status["state"] == "configured", status
        ensemble["status"]["instances"]["a"]["pending_steps"] = {
            "Standard.create": dict(
                step_id=create_id,
                changeId="A01110000000",
                kind="pause",
                workflow="deploy",
            )
        }
        with open("ensemble/ensemble.yaml", "w") as f:
            yaml.dump(ensemble, f)

        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 2)
        assert _outcomes(job).get(("a", "create")) == "ok", _tasks(job)
        assert not _paused(job)


class _TerminalInput(io.BytesIO):
    def isatty(self) -> bool:
        return True


def _interactive(runner, answers: str, starttime: int, *args):
    import unfurl.__main__

    result = runner.invoke(
        unfurl.__main__.cli,
        ["deploy", "--interactive", "--starttime", str(starttime), *args],
        input=_TerminalInput(answers.encode()),
        env=dict(UNFURL_HOME=""),
    )
    assert result.exit_code == 0, result.output
    return result, unfurl.__main__._latestJobs[-1]


def test_interactive_yes_to_each_task_runs_them_all():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        result, job = _interactive(runner, "y\ny\ny\ny\n", 1)
        assert set(_outcomes(job).values()) == {"ok"}, _outcomes(job)
        assert result.output.count("continue? [y]es / [n]o / [s]kip / [a]ll") == 4


def test_interactive_no_pauses_the_rest():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        result, job = _interactive(runner, "y\nn\n", 1)
        assert _outcomes(job)[("a", "create")] == "ok"
        assert _outcomes(job)[("a", "configure")] == "waiting"
        assert job.status == Status.pending
        assert ("a", "configure") in _paused(job)
        # a plain rerun continues
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 2)
        assert set(_outcomes(job).values()) == {"ok"}, _outcomes(job)


def test_interactive_skip_leaves_no_pause_and_all_stops_asking():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        result, job = _interactive(runner, "y\ns\na\n", 1)
        assert result.output.count("continue?") == 3
        assert ("a", "configure") not in _tasks(job)
        assert ("a", "configure") not in _paused(job)


def test_interactive_needs_a_terminal_and_text_output():
    import unfurl.__main__

    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        result = runner.invoke(unfurl.__main__.cli, ["deploy", "--interactive"], env=dict(UNFURL_HOME=""))
        assert result.exit_code == 2
        assert "--interactive needs a terminal" in plain(result.output)
        result = runner.invoke(
            unfurl.__main__.cli,
            ["deploy", "--interactive", "--output", "json"],
            env=dict(UNFURL_HOME=""),
        )
        assert result.exit_code == 2
        assert "can't be used with --output json" in plain(result.output)


def test_interactive_end_of_input_pauses_the_rest(monkeypatch):
    import click

    import unfurl.job

    def abort(*args, **kw):
        raise click.Abort()

    monkeypatch.setattr(unfurl.job.click, "prompt", abort)
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        result, job = _interactive(runner, "", 1)
        assert _outcomes(job)[("a", "create")] == "waiting"
        assert ("a", "create") in _paused(job)


def test_a_paused_teardown_isnt_continued_by_a_deploy():
    runner = CliRunner()
    with runner.isolated_filesystem():
        init_project(runner)
        # give b1 a delete, so a teardown --step deletes b1 and pauses a's delete
        manifest = MANIFEST.replace(
            f"""          interfaces:
            Standard:
              operations:{_op("configure")}
        b2:""",
            f"""          interfaces:
            Standard:
              operations:{_op("configure")}{_op("delete")}
        b2:""",
        )
        assert manifest.count('delete:') == 2
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(manifest)
        WAITING.clear()
        run_job_cmd(runner, ["deploy", "--approve"], 1)
        result, job, summary = run_job_cmd(runner, ["teardown", "--approve", "--step"], 2)
        assert ("a", "delete") in _paused(job)

        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 3)
        assert ("a", "delete") not in _tasks(job), _tasks(job)

        # the next teardown continues it
        result, job, summary = run_job_cmd(runner, ["teardown", "--approve"], 4)
        assert _outcomes(job).get(("a", "delete")) == "ok", _tasks(job)


_BACKGROUND = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
"""


def test_step_stops_after_one_task_that_runs_in_the_background(monkeypatch):
    monkeypatch.setenv("UNFURL_TEST_SHELL_BACKGROUND", "1")
    nodes = "".join(
        f"""        s{i}:
          type: tosca:Root
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: sleep 1
"""
        for i in range(1, 4)
    )
    runner = CliRunner()
    with runner.isolated_filesystem():
        init_project(runner)
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(_BACKGROUND + nodes)
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve", "--step"], 1)
        outcomes = list(_outcomes(job).values())
        assert outcomes.count("ok") == 1, _outcomes(job)
        assert outcomes.count("waiting") == 2, _outcomes(job)


def test_a_teardown_doesnt_delete_what_a_waiting_delete_requires():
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
                    f"              operations:{_op('configure')}{_op('delete')}\n",
                )
            )
        WAITING.clear()
        run_job_cmd(runner, ["deploy", "--approve"], 1)
        WAITING.add("b1:delete")
        result, job, summary = run_job_cmd(runner, ["teardown", "--approve"], 2)
        assert _outcomes(job)[("b1", "delete")] == "waiting"
        assert _outcomes(job)[("a", "delete")] == "waiting"
        assert job.rootResource.find_resource("a").status == Status.ok

        WAITING.clear()
        result, job, summary = run_job_cmd(runner, ["teardown", "--approve"], 3)
        assert _outcomes(job)[("b1", "delete")] == "ok"
        assert _outcomes(job)[("a", "delete")] == "ok"


class SubtasksConfigurator(Configurator):
    def run(self, task):
        for operation in ("Custom.op1", "Custom.op2"):
            result = yield task.create_sub_task(operation, task.target)
            assert result and result.result.success, operation
        yield task.done(True, modified=True)


SUBTASKS_MANIFEST = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      WithSubtasks:
        derived_from: tosca:Root
        interfaces:
          Custom:
            type: tosca.interfaces.Root
            operations:
              op1:
                implementation:
                  className: tests.test_waiting.WaitingConfigurator
              op2:
                implementation:
                  className: tests.test_waiting.WaitingConfigurator
    topology_template:
      node_templates:
        s:
          type: WithSubtasks
          interfaces:
            Standard:
              operations:
                configure:
                  implementation:
                    className: tests.test_waiting.SubtasksConfigurator
        t:
          type: tosca:Root
          requirements:
            - dependency: s
          interfaces:
            Standard:
              operations:
                configure:
                  implementation:
                    className: tests.test_waiting.WaitingConfigurator
"""


def test_step_runs_a_tasks_subtasks():
    WAITING.clear()
    job = Runner(YamlManifest(SUBTASKS_MANIFEST)).run(
        JobOptions(startTime=1, out=io.StringIO(), step=True)
    )
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    assert _outcomes(job) == {
        ("s", "configure"): "ok",
        ("s", "op1"): "ok",
        ("s", "op2"): "ok",
        ("t", "configure"): "waiting",
    }


def test_interactive_doesnt_ask_before_subtasks():
    runner = CliRunner()
    with runner.isolated_filesystem():
        init_project(runner)
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(SUBTASKS_MANIFEST)
        WAITING.clear()
        result, job = _interactive(runner, "y\ny\ny\ny\n", 1)
        assert set(_outcomes(job).values()) == {"ok"}, _outcomes(job)
        assert result.output.count("continue? [y]es / [n]o / [s]kip / [a]ll") == 2


def test_step_runs_a_tasks_background_subtasks():
    from tests.test_dependencies import sequential_subtask_manifest

    job = Runner(YamlManifest(sequential_subtask_manifest)).run(
        JobOptions(startTime=1, out=io.StringIO(), step=True)
    )
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    assert _outcomes(job) == {
        ("parent_node", "configure"): "ok",
        ("parent_node", "op1"): "ok",
        ("parent_node", "op2"): "ok",
        ("parent_node", "start"): "waiting",
    }


def test_a_cancelled_paused_task_isnt_paused_any_more():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        CANCELLED.clear()
        run_job_cmd(runner, ["deploy", "--approve", "--step"], 1)
        CANCELLED.add("a:configure")
        try:
            result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 2)
        finally:
            CANCELLED.clear()
        assert ("a", "configure") not in _outcomes(job)
        assert not _paused(job)


def test_run_until_stops_at_a_task_that_didnt_need_to_run():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        task_id = _plan_task_id(runner, "a", "configure")
        STARTS.add("a:create")
        try:
            args = ["deploy", "--approve", "--run-until", task_id]
            result, job, summary = run_job_cmd(runner, args, 1)
        finally:
            STARTS.clear()
        # a's create also started it, so its configure didn't run
        assert _outcomes(job)[("a", "create")] == "ok"
        assert ("a", "configure") not in _outcomes(job)
        assert _outcomes(job)[("b1", "configure")] == "waiting"


def test_a_dry_run_keeps_the_pauses():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        run_job_cmd(runner, ["deploy", "--approve", "--step"], 1)
        # WaitingConfigurator can't dry-run, so the dry run cancels its tasks
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve", "--dryrun"], 2)
        assert ("a", "configure") in _paused(job)


def test_interactive_skip_drops_a_pause():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        run_job_cmd(runner, ["deploy", "--approve", "--step"], 1)
        result, job = _interactive(runner, "s\ns\ns\n", 2)
        assert ("a", "configure") not in _paused(job)


def test_paused_tasks_that_never_ran_leave_no_trace(caplog):
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        WAITING.clear()
        task_id = _plan_task_id(runner, "a", "create")
        caplog.clear()
        args = ["deploy", "--approve", "--run-until", task_id]
        result, job, summary = run_job_cmd(runner, args, 1)
        assert job.stats()["changed"] == 1, job.stats()
        b1 = job.rootResource.find_resource("b1")
        assert b1.state is None and b1.last_config_change is None
        # a's create isn't rerun because configure was next
        assert job.rootResource.find_resource("a").state == NodeState.configuring
        b1_log = [r.getMessage() for r in caplog.records if "b1" in r.getMessage()]
        assert any("Task didn't run: paused" in m for m in b1_log), b1_log
        assert not any("started task" in m for m in b1_log), b1_log
        assert not any("waiting for a result" in m for m in b1_log), b1_log


class RendersLateConfigurator(WaitingConfigurator):
    """Can't render until ``a`` has set its registration_id."""

    def render(self, task):
        if not task.query("::a::registration_id"):
            raise ValueError("registration_id isn't set")


# c can't render before a's configure, d requires c
LATE_MANIFEST = MANIFEST + """
        c:
          type: Waiter
          interfaces:
            Standard:
              operations:
                configure:
                  implementation:
                    className: tests.test_waiting.RendersLateConfigurator
        d:
          type: tosca:Root
          requirements:
            - dependency: c
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Template
                  inputs:
                    run:
                      eval: ::c::registration_id
                    done:
                      status: ok
"""


def test_tasks_that_cant_render_until_a_paused_task_runs_are_paused():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(LATE_MANIFEST)
        WAITING.clear()
        task_id = _plan_task_id(runner, "a", "create")
        args = ["deploy", "--approve", "--run-until", task_id]
        result, job, summary = run_job_cmd(runner, args, 1)
        outcomes = _outcomes(job)
        assert outcomes[("c", "configure")] == "waiting", outcomes
        assert outcomes[("d", "configure")] == "waiting", outcomes
        assert job.stats()["error"] == 0 and not job.stats().get("blocked"), job.stats()
        assert job.status == Status.pending


class SetsAttributeConfigurator(WaitingConfigurator):
    def render(self, task):
        task.target.attributes["registration_id"] = "generated"


def test_a_paused_task_that_set_an_attribute_while_rendering_isnt_counted_as_changed():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner)
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(
                LATE_MANIFEST.replace("RendersLateConfigurator", "SetsAttributeConfigurator")
            )
        WAITING.clear()
        task_id = _plan_task_id(runner, "a", "create")
        args = ["deploy", "--approve", "--run-until", task_id]
        result, job, summary = run_job_cmd(runner, args, 1)
        c = job.rootResource.find_resource("c")
        assert _outcomes(job)[("c", "configure")] == "waiting"
        assert job.stats()["changed"] == 1, job.stats()
        assert c.attributes["registration_id"] == "generated"
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 2)
        assert set(_outcomes(job).values()) == {"ok"}, _outcomes(job)
