"""An operation's preconditions expression can skip its task."""

from typing import Any, Dict, List, Optional, Tuple

from unfurl.job import Job, JobOptions, Runner
from unfurl.support import Status
from unfurl.yamlmanifest import YamlManifest

ENSEMBLE = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      Guarded:
        derived_from: tosca:Root
        attributes:
          ready: {type: boolean, default: %s}
        interfaces:
          Standard:
            operations:
              configure:
                implementation:
                  className: unfurl.configurators.TemplateConfigurator
                  preconditions: %s
    topology_template:
      node_templates:
        node: {type: Guarded}
"""

NOT_READY = "{eval: {if: .::ready, then: true, else: {q: not ready yet}}}"


def plan(ensemble: str) -> Tuple[Job, Any]:
    job = Runner(YamlManifest(ensemble)).static_plan(JobOptions(skip_save=True))
    ready, not_ready, errors = job.render()
    assert not errors
    return job, job._json_plan_summary()


def deploy(ensemble: str) -> Tuple[Job, List[Tuple[str, str]]]:
    job = Runner(YamlManifest(ensemble)).run(JobOptions())
    assert job and not job.unexpectedAbort, job and job.unexpectedAbort
    assert job.status == Status.ok, job.summary()
    return job, [
        (t.configSpec.operation, str(t.reason))
        for t in job.workDone.values()
        if t.result
    ]


def tasks(plan: Any) -> List[Dict[str, Any]]:
    """The tasks in a JSON plan, however its groups nest them."""
    if isinstance(plan, dict):
        if "task_id" in plan:
            return [plan]
        plan = list(plan.values())
    if isinstance(plan, list):
        return [task for item in plan for task in tasks(item)]
    return []


def skipped(json_plan: Any) -> List[Optional[str]]:
    return [task.get("skipped") for task in tasks(json_plan)]


def test_false_skips_the_task() -> None:
    job, json_plan = plan(ENSEMBLE % ("true", "false"))
    assert skipped(json_plan) == ["the operation's preconditions are false"]


def test_a_message_skips_the_task_and_says_why() -> None:
    job, json_plan = plan(ENSEMBLE % ("false", NOT_READY))
    assert skipped(json_plan) == ["not ready yet"]
    job, ran = deploy(ENSEMBLE % ("false", NOT_READY))
    assert ran == []


def test_true_runs_it() -> None:
    job, json_plan = plan(ENSEMBLE % ("true", NOT_READY))
    assert skipped(json_plan) == [None]
    job, ran = deploy(ENSEMBLE % ("true", NOT_READY))
    assert ran == [("configure", "add")]


VERSIONED = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      Versioned:
        derived_from: tosca:Root
        attributes:
          version: {type: version, default: %s}
        interfaces:
          Standard:
            operations:
              configure:
                implementation:
                  className: unfurl.configurators.TemplateConfigurator
                  preconditions:
                    eval:
                      if:
                        semver_match: ["<2.0", {eval: .::version}]
                      then: true
                      else:
                        q: needs a version below 2.0
    topology_template:
      node_templates:
        node: {type: Versioned}
"""


def test_semver_match_compares_an_attributes_version() -> None:
    job, json_plan = plan(VERSIONED % "1.10.0")
    assert skipped(json_plan) == [None]
    job, json_plan = plan(VERSIONED % "2.1.0")
    assert skipped(json_plan) == ["needs a version below 2.0"]
