"""A relationship's operations run with its node's configure when the node is reconfigured."""

import json
from typing import Any, Dict, List, Optional, Tuple

from click.testing import CliRunner

from unfurl.job import Job
from unfurl.testing import init_project, run_cmd, run_job_cmd

# the release's upgrade stop: a manual step on a relationship with no target,
# needed only for versions from 19.5
MANIFEST = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      Release:
        derived_from: tosca:Root
        properties:
          version:
            type: version
        requirements:
          - upgrade_stop:
              relationship: tosca:DependsOn
              occurrences: [0, 1]
    topology_template:
      node_templates:
        release:
          type: Release
          properties:
            version: VERSION
          requirements:
            - upgrade_stop:
                relationship: upgrade_stop
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Template
                  inputs:
                    run: "{{ SELF.version }}"
                    done:
                      status: ok
      relationship_templates:
        upgrade_stop:
          type: tosca:DependsOn
          interfaces:
            Configure:
              operations:
                pre_configure_source:
                  implementation:
                    className: tests.test_steps.ManualStepConfigurator
                    preconditions:
                      eval:
                        if:
                          semver_match: [">=19.5", {eval: .source::version}]
                        then: true
                        else:
                          q: no upgrade stop needed
                  inputs:
                    instructions: Stop before upgrading to {{ SOURCE.version }}.
"""


def _project(runner: CliRunner, version: str) -> None:
    init_project(runner)
    with open("ensemble/ensemble.yaml", "w") as f:
        f.write(MANIFEST.replace("VERSION", version))


def _set_version(old: str, new: str) -> None:
    """Change the release's version, keeping the ensemble's status."""
    with open("ensemble/ensemble.yaml") as f:
        manifest = f.read()
    # the first is the template's; the status records it too
    with open("ensemble/ensemble.yaml", "w") as f:
        f.write(manifest.replace(f"version: {old}", f"version: {new}", 1))


def _deploy(
    runner: CliRunner, starttime: int, *step_results: str
) -> Tuple[Job, Dict[str, Any]]:
    args = ["deploy", "--approve"]
    for value in step_results:
        args += ["--step-result", value]
    result, job, summary = run_job_cmd(runner, args, starttime)
    return job, summary


def _ran(job: Job) -> List[Tuple[str, Optional[str], str]]:
    return [
        (
            task.configSpec.operation,
            "waiting" if task.waiting else task.local_status and task.local_status.name,
            str(task.reason),
        )
        for task in job.workDone.values()
        if task.result or task.waiting
    ]


def test_an_upgrade_runs_its_stop_first_and_waits_for_it() -> None:
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner, "19.4.0")
        job, summary = _deploy(runner, 1)
        # below 19.5 the stop's preconditions skip it
        assert _ran(job) == [("configure", "ok", "add")]

        _set_version("19.4.0", "19.6.0")
        job, summary = _deploy(runner, 2)
        assert _ran(job) == [
            ("pre_configure_source", "waiting", "reconfigure"),
            ("configure", "waiting", "reconfigure"),
        ]
        (step,) = summary["pending_steps"]
        assert step["instructions"] == "Stop before upgrading to 19.6.0."
        result = run_cmd(runner, ["steps", "--output", "json"])
        assert json.loads(result.output[result.output.index("[") :]) == [step]
        # saved in the ensemble, not only in its cache
        with open("ensemble/ensemble.yaml") as f:
            assert f"step_id: {step['step_id']}" in f.read()

        value = json.dumps({"outputs": {"ticket": "T-1"}})
        job, summary = _deploy(runner, 3, f"{step['step_id']}={value}")
        assert _ran(job) == [
            ("pre_configure_source", "ok", "reconfigure"),
            ("configure", "ok", "reconfigure"),
        ]

        # nothing changed, so neither runs
        job, summary = _deploy(runner, 4)
        assert _ran(job) == []


def test_a_reconfigure_that_doesnt_need_the_stop_skips_it() -> None:
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner, "19.6.0")
        job, summary = _deploy(runner, 1)
        (step,) = summary["pending_steps"]
        value = json.dumps({"outputs": {"ticket": "T-1"}})
        job, summary = _deploy(runner, 2, f"{step['step_id']}={value}")
        assert job.status.name == "ok", job.summary()

        _set_version("19.6.0", "19.4.1")
        job, summary = _deploy(runner, 3)
        assert _ran(job) == [("configure", "ok", "reconfigure")]
        assert "pending_steps" not in summary


def test_deploying_just_the_release_runs_its_stop() -> None:
    runner = CliRunner()
    with runner.isolated_filesystem():
        _project(runner, "19.4.0")
        _deploy(runner, 1)
        _set_version("19.4.0", "19.6.0")
        for starttime, options in (
            (2, ["--instance", "release"]),
            (3, ["--force", "--instance", "release"]),
        ):
            result, job, summary = run_job_cmd(
                runner, ["deploy", "--approve", *options], starttime
            )
            assert _ran(job)[0][:2] == ("pre_configure_source", "waiting"), options
