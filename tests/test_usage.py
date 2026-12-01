import json
import logging
import os

import click
import pytest
from click.testing import CliRunner

from unfurl.__main__ import cli
from unfurl.configurator import Configurator
from unfurl.job import JobOptions, Runner
from unfurl.support import Status
from unfurl.testing import _latestJobs, init_project, run_job_cmd
from unfurl.util import find_schema_errors
from unfurl.yamlmanifest import YamlManifest, save_task


class ApiCallsConfigurator(Configurator):
    meters = ("api_calls", "api_errors")

    def can_dry_run(self, task):
        return True

    def run(self, task):
        usage = task.inputs.get_copy("usage")
        yield task.done(True, modified=True, usage=usage)


class BuildConfigurator(Configurator):
    meters = ("compute_seconds",)

    def run(self, task):
        yield task.done(True, modified=True, usage={"compute_seconds": 95})


class ResumingConfigurator(Configurator):
    meters = ("api_calls",)

    def run(self, task):
        yield task.suspend(usage={"api_calls": 2})
        yield task.done(True, modified=True, usage={"api_calls": 5})


class PlainConfigurator(Configurator):
    def run(self, task):
        yield task.done(True, modified=True)


def _node(name: str, configurator: str, usage: str = "") -> str:
    inputs = f"\n                  inputs:\n                    usage: {usage}" if usage else ""
    return f"""
        {name}:
          type: tosca:Root
          interfaces:
            Standard:
              operations:
                configure:
                  implementation:
                    className: tests.test_usage.{configurator}{inputs}"""


def _ensemble(*nodes: str) -> str:
    return f"""
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:{"".join(nodes)}
"""


DNS = _node("dns", "ApiCallsConfigurator", '{"api_calls": 14}')
DNS2 = _node("dns2", "ApiCallsConfigurator", '{"api_calls": 3}')
BUILD = _node("build", "BuildConfigurator")
PLAIN = _node("plain", "PlainConfigurator")


def _run(ensemble: str, **options):
    job = Runner(YamlManifest(ensemble)).run(
        JobOptions(startTime=1, skip_save=True, **options)
    )
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    return job


def _tasks(job):
    return {task.target.name: task for task in job.workDone.values()}


def test_usage_is_totalled_by_meter_and_configurator():
    job = _run(_ensemble(DNS, DNS2, BUILD, PLAIN))
    assert job.status == Status.ok
    tasks = _tasks(job)
    assert tasks["dns"].usage == {"api_calls": 14}
    assert tasks["plain"].usage == {}

    summary = job.json_summary()
    by_target = {task["target"]: task for task in summary["tasks"]}
    assert by_target["build"]["usage"] == {"compute_seconds": 95}
    assert "usage" not in by_target["plain"]
    assert summary["usage"] == {
        "totals": {"api_calls": 17, "compute_seconds": 95},
        "by_configurator": {
            "ApiCallsConfigurator": {"api_calls": 17},
            "BuildConfigurator": {"compute_seconds": 95},
        },
    }
    assert "Usage: 17 api_calls, 95 compute_seconds" in job.print_summary_table()


class ParentConfigurator(Configurator):
    meters = ("api_calls",)

    def run(self, task):
        request, errors = task.update_instances(
            [{"name": "extra", "template": "dns2", "dependent": True}]
        )
        assert request and not errors, errors
        child_job = yield request
        assert child_job
        subtask = yield task.create_sub_task("Custom.call", task.target)
        assert subtask and subtask.result.success
        yield task.done(True, modified=True, usage={"api_calls": 2})


PARENT = """
        parent:
          type: WithCall
          interfaces:
            Standard:
              operations:
                configure:
                  implementation:
                    className: tests.test_usage.ParentConfigurator"""

WITH_CALL = """
    node_types:
      WithCall:
        derived_from: tosca:Root
        interfaces:
          Custom:
            type: tosca.interfaces.Root
            operations:
              call:
                implementation:
                  className: tests.test_usage.ApiCallsConfigurator
                inputs:
                  usage: {"api_calls": 5}
    topology_template:"""


def test_a_subtasks_and_a_child_jobs_usage_count_once_in_the_jobs_totals():
    ensemble = _ensemble(PARENT, DNS2).replace("\n    topology_template:", WITH_CALL)
    job = _run(ensemble)
    assert job.status == Status.ok, job.summary()
    # the subtask's 5, the task's own 2, and dns2's 3 twice: in this job and for the instance the child job adds
    assert job.json_summary()["usage"] == {
        "totals": {"api_calls": 13},
        "by_configurator": {
            "ParentConfigurator": {"api_calls": 2},
            "ApiCallsConfigurator": {"api_calls": 11},
        },
    }


def test_a_resumed_task_adds_up_its_results_usage():
    job = _run(_ensemble(_node("dns", "ResumingConfigurator"), DNS2))
    assert job.status == Status.ok
    assert _tasks(job)["dns"].usage == {"api_calls": 7}
    assert job.json_summary()["usage"]["totals"] == {"api_calls": 10}


def test_a_job_without_usage_has_no_totals():
    job = _run(_ensemble(PLAIN))
    assert job.status == Status.ok
    assert "usage" not in job.json_summary()
    assert "Usage:" not in job.print_summary_table()


def test_usage_is_saved_in_the_change_record():
    import unfurl

    job = _run(_ensemble(DNS))
    record = save_task(_tasks(job)["dns"])
    assert record["usage"] == {"api_calls": 14}
    schema_path = os.path.join(os.path.dirname(unfurl.__file__), "manifest-schema.json")
    with open(schema_path) as f:
        schema = json.load(f)
    usage_schema = dict(schema, **{"$ref": "#/definitions/task/allOf/0/properties/usage"})
    assert not find_schema_errors(record["usage"], usage_schema)
    assert find_schema_errors({"api_calls": -1}, usage_schema)
    assert find_schema_errors({"API calls": 1}, usage_schema)


class FailingConfigurator(Configurator):
    meters = ("api_calls",)

    def run(self, task):
        yield task.done(False, modified=False, usage={"api_calls": 4})


def test_the_job_record_has_the_totals_including_a_failed_tasks_usage():
    import unfurl
    from unfurl.yamlmanifest import commit_change_record

    job = _run(_ensemble(DNS, _node("failed", "FailingConfigurator")))
    failed = _tasks(job)["failed"]
    # the task's own record isn't committed, so only the job's record keeps what it used
    assert not commit_change_record(save_task(failed))
    record = job.manifest.save_job_record(job)
    assert record["usage"] == {"api_calls": 18}
    schema_path = os.path.join(os.path.dirname(unfurl.__file__), "manifest-schema.json")
    with open(schema_path) as f:
        schema = json.load(f)
    assert not find_schema_errors(record, dict(schema, **{"$ref": "#/definitions/job"}))
    plain = _run(_ensemble(PLAIN))
    assert "usage" not in plain.manifest.save_job_record(plain)


@pytest.mark.parametrize(
    "usage,message",
    [
        ('{"API calls": 1}', "meter name 'API calls'"),
        ('{"api_calls": "many"}', "isn't a number"),
        ('{"api_calls": -1}', "must be zero or more"),
    ],
)
def test_invalid_usage_fails_the_task(usage, message, caplog):
    job = _run(_ensemble(_node("dns", "ApiCallsConfigurator", usage)))
    assert job.status == Status.error
    assert message in caplog.text
    assert "usage" not in job.json_summary()


def test_undeclared_usage_is_recorded_and_warned_about(caplog):
    job = _run(_ensemble(_node("dns", "ApiCallsConfigurator", '{"dns_queries": 2}')))
    assert job.json_summary()["usage"]["totals"] == {"dns_queries": 2}
    assert "reported usage on meter dns_queries, which its meters don't declare" in caplog.text


def test_a_budget_on_a_meter_nothing_declares_warns(caplog):
    caplog.set_level(logging.WARNING)
    job = _run(_ensemble(DNS, PLAIN), budgets={"input_tokens": 10, "api_calls": 100})
    assert job.status == Status.ok
    assert "The budget on input_tokens has no effect" in caplog.text
    assert "The budget on api_calls" not in caplog.text


def test_a_budget_pauses_only_the_tasks_that_declare_its_meter():
    job = _run(_ensemble(DNS, DNS2, BUILD), budgets={"api_calls": 10})
    tasks = _tasks(job)
    assert not tasks["dns"].waiting
    assert tasks["dns2"].waiting and tasks["dns2"].result.result == "paused"
    assert not tasks["build"].waiting  # declares another meter
    summary = job.json_summary()
    assert summary["usage"]["totals"]["api_calls"] == 14
    assert summary["budgets_reached"] == [
        {"meter": "api_calls", "budget": 10, "used": 14, "paused": 1}
    ]
    node = job.rootResource.find_resource("dns2")
    assert node.pending_steps["Standard.configure"]["kind"] == "pause"
    assert (
        "Budget reached: api_calls 14 of 10. 1 task paused; a rerun continues with a fresh budget."
        in job.print_summary_table()
    )


def test_a_dry_run_ignores_budgets():
    job = _run(_ensemble(DNS, DNS2), budgets={"api_calls": 10}, dryrun=True)
    tasks = _tasks(job)
    assert tasks["dns"].usage == {"api_calls": 14}
    assert not tasks["dns2"].waiting


def test_a_task_that_reports_no_budgeted_meter_is_named(caplog):
    budgets = {"api_calls": 100, "api_errors": 100, "compute_seconds": 100}
    job = _run(_ensemble(DNS, DNS2, BUILD), budgets=budgets)
    assert job.json_summary()["budgets_unreported"] == ["api_errors"]
    assert caplog.text.count("reported no api_errors, so the budget doesn't limit it") == 1
    assert "budget api_errors: " in caplog.text
    assert (
        "Budget not enforced: some tasks reported no api_errors, so the budget doesn't limit them."
        in job.print_summary_table()
    )

    # a task that reported no usage at all, such as one that failed early, isn't named
    caplog.clear()
    job = _run(_ensemble(_node("quiet", "ApiCallsConfigurator")), budgets=budgets)
    assert "budgets_unreported" not in job.json_summary()
    assert "so the budget doesn't limit it" not in caplog.text


def test_zero_amounts_are_kept_but_not_shown():
    job = _run(_ensemble(_node("dns", "ApiCallsConfigurator", '{"api_calls": 3, "api_errors": 0}')))
    task = _tasks(job)["dns"]
    assert task.usage == {"api_calls": 3, "api_errors": 0}
    summary = job.json_summary()
    assert summary["tasks"][0]["usage"] == {"api_calls": 3}
    assert summary["usage"]["totals"] == {"api_calls": 3}
    assert save_task(task)["usage"] == {"api_calls": 3}


def _project(runner, ensemble: str, budgets=None, staging=None) -> None:
    """A project whose ``defaults`` environment has ``budgets``, and a ``staging`` environment with ``staging`` budgets."""
    init_project(runner)
    if budgets is not None:
        with open("unfurl.yaml") as f:
            config = f.read()
        named = f"  staging:\n    budgets: {json.dumps(staging)}\n" if staging else ""
        config = config.replace(
            "\nenvironments:\n",
            f"\nenvironments:\n  defaults:\n    budgets: {json.dumps(budgets)}\n{named}",
            1,
        )
        with open("unfurl.yaml", "w") as f:
            f.write(config)
    with open("ensemble/ensemble.yaml", "w") as f:
        f.write(ensemble)


def test_a_rerun_after_a_budget_pause_starts_a_fresh_budget():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner, _ensemble(DNS, DNS2))
        args = ["deploy", "--approve", "--budget", "api_calls=10"]
        result = runner.invoke(
            cli, args + ["--jobexitcode", "error", "--starttime", "1"], env=dict(UNFURL_HOME="")
        )
        assert result.exit_code == 65, result.output
        job = _latestJobs[-1]
        summary = job.json_summary()
        assert job.status == Status.pending
        assert summary["budgets_reached"][0]["meter"] == "api_calls"
        # the command prints the text summary
        assert "Budget reached: api_calls 14 of 10" in click.unstyle(result.output)

        # the same budget again: the paused task runs, as it's the first to use it
        result, job, summary = run_job_cmd(runner, args, 2)
        assert [task.target.name for task in job.workDone.values()] == ["dns2"]
        assert summary["usage"]["totals"] == {"api_calls": 3}
        assert "budgets_reached" not in summary


def test_the_environments_budgets_apply_and_budget_overrides_them_per_meter():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(
            runner, _ensemble(DNS, DNS2, BUILD), {"api_calls": 10, "compute_seconds": 1}
        )
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 1)
        assert {task.target.name for task in job.workDone.values() if task.waiting} == {
            "dns2"
        }

        # UNFURL_BUDGET replaces api_calls' amount; compute_seconds keeps the environment's
        result, job, summary = run_job_cmd(
            runner,
            ["deploy", "--approve"],
            2,
            env=dict(UNFURL_BUDGET="api_calls=100"),
        )
        assert {
            task.target.name for task in job.workDone.values() if not task.waiting
        } == {"dns2"}
        assert job.meter_budgets == {"api_calls": 100, "compute_seconds": 1}


def test_a_named_environments_budgets_merge_with_the_defaults():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner, _ensemble(DNS, DNS2), {"api_calls": 10}, {"compute_seconds": 1})
        staging = ["deploy", "--approve", "--use-environment", "staging"]
        result, job, summary = run_job_cmd(runner, staging + ["--dryrun"], 1)
        assert job.meter_budgets == {"api_calls": 10, "compute_seconds": 1}

        result, job, summary = run_job_cmd(runner, staging + ["--budget", "compute_seconds=50"], 2)
        assert job.meter_budgets == {"api_calls": 10, "compute_seconds": 50}
        assert summary["budgets_reached"][0]["meter"] == "api_calls"


def test_invalid_budgets_fail_before_the_job():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner, _ensemble(DNS), {"api_calls": "lots"})
        result = runner.invoke(cli, ["deploy", "--approve"], env=dict(UNFURL_HOME=""))
        assert result.exit_code != 0
        assert "'lots' is not of type 'number' in environments/defaults/budgets/api_calls" in str(
            result.exception
        )

        result = runner.invoke(
            cli, ["deploy", "--approve", "--budget", "api_calls"], env=dict(UNFURL_HOME="")
        )
        assert result.exit_code == 2
        assert "expected METER=AMOUNT" in result.output
