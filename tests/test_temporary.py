"""A node template with the "temporary" directive is deleted at the end of the deploy job
that needed it."""

from typing import Iterator, List, Tuple, Type

import pytest

from unfurl.configurator import Configurator, TaskView
from unfurl.job import Job, JobOptions, Runner
from unfurl.planrequests import TaskRequest, get_render_requests
from unfurl.support import Status
from unfurl.yamlmanifest import YamlManifest


class TemporaryReadsConfigurator(Configurator):
    """Reads its inputs, so changing one changes the task."""

    def render(self, task: TaskView):
        return {name: task.inputs[name] for name in task.inputs}

    def run(self, task: TaskView):
        yield task.done(True, True)


HEADER = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      test.nodes.simple:
        derived_from: tosca:Root
        interfaces:
          defaults:
            implementation: TemporaryReads
          Standard:
            operations:
              configure:
              delete:
    topology_template:
"""


def template(name: str, extra: str = "") -> str:
    """A node template whose configure operation changes when VERSION_<name> does."""
    return f"""\
        {name}:
          type: test.nodes.simple
          interfaces:
            Standard:
              operations:
                configure:
                  inputs:
                    version:
                      eval:
                        get_env: [VERSION_{name}, "1"]
{extra}"""


# no root: every template is planned
ENSEMBLE = (
    HEADER
    + "      node_templates:\n"
    + template("keeper")
    + template("temp", "          directives: %s\n")
)

# a root: only the templates it reaches are planned
ROOTED = (
    HEADER
    + "      substitution_mappings:\n        node: app\n"
    + "      node_templates:\n"
    + template(
        "app",
        "          requirements:\n"
        "            - dependency: temp\n"
        "            - dependency: side\n",
    )
    + template("side")
    + template("temp", "          directives: [temporary]\n")
)


def run(
    ensemble: str, workflow: str = "deploy"
) -> Tuple[Job, List[Tuple[str, str, str]]]:
    job = Runner(YamlManifest(ensemble)).run(JobOptions(workflow=workflow))
    assert job and not job.unexpectedAbort, job and job.unexpectedAbort
    assert job.status == Status.ok, job.summary()
    tasks = [
        (task.target.name, task.configSpec.operation, task.reason)
        for task in job.workDone.values()
        if task.result
    ]
    return job, tasks


def status(job: Job, name: str) -> Status:
    instance = job.rootResource.find_instance(name)
    assert instance
    return instance.local_status


def temp_tasks(tasks: List[Tuple[str, str, str]]) -> List[Tuple[str, str, str]]:
    return [t for t in tasks if t[0] == "temp"]


CREATED_AND_DELETED = [
    ("temp", "configure", "missing"),
    ("temp", "delete", "temporary"),
]


def test_without_a_root_it_runs_when_another_task_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job, tasks = run(ENSEMBLE % "[temporary]")
    assert tasks[-1] == ("temp", "delete", "temporary")
    assert ("temp", "configure", "add") in tasks
    assert status(job, "temp") == Status.absent
    assert status(job, "keeper") == Status.ok

    # nothing else runs, so it isn't created just to be deleted
    job, tasks = run(job.out.getvalue())
    assert tasks == []
    assert status(job, "temp") == Status.absent

    monkeypatch.setenv("VERSION_keeper", "2")
    job, tasks = run(job.out.getvalue())
    assert ("keeper", "configure", "reconfigure") in tasks
    assert temp_tasks(tasks) == CREATED_AND_DELETED
    assert status(job, "temp") == Status.absent


def test_with_a_root_it_runs_when_a_task_that_depends_on_it_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job, tasks = run(ROOTED)
    assert ("temp", "delete", "temporary") in tasks
    assert status(job, "temp") == Status.absent

    # side runs, but nothing that depends on temp does
    monkeypatch.setenv("VERSION_side", "2")
    job, tasks = run(job.out.getvalue())
    assert ("side", "configure", "reconfigure") in tasks
    assert temp_tasks(tasks) == []

    monkeypatch.setenv("VERSION_app", "2")
    job, tasks = run(job.out.getvalue())
    assert ("app", "configure", "reconfigure") in tasks
    assert temp_tasks(tasks) == CREATED_AND_DELETED


def test_an_instance_created_before_the_directive_is_deleted() -> None:
    job, tasks = run(ENSEMBLE % "[]")
    assert status(job, "temp") == Status.ok
    saved = job.out.getvalue().replace("directives: []", "directives: [temporary]")
    # nothing else runs, but it exists
    job, tasks = run(saved)
    assert tasks == [("temp", "delete", "temporary")]
    assert status(job, "temp") == Status.absent


def test_a_protected_temporary_instance_is_kept() -> None:
    job, tasks = run(ENSEMBLE % "[temporary, protected]")
    assert [t for t in tasks if t[1] == "delete"] == []
    assert status(job, "temp") == Status.ok


def test_a_check_job_doesnt_delete_it() -> None:
    job, tasks = run(ENSEMBLE % "[]")
    saved = job.out.getvalue().replace("directives: []", "directives: [temporary]")
    job, tasks = run(saved, workflow="check")
    assert [t for t in tasks if t[1] == "delete"] == []


# temp is reached through user, which the root requires
SHARED = (
    HEADER
    + "      substitution_mappings:\n        node: app\n"
    + "      node_templates:\n"
    + template(
        "app",
        "          requirements:\n            - dependency: user\n",
    )
    + template("user", "          requirements:\n            - dependency: temp\n")
    + template("temp", "          directives: [temporary]\n")
)


def test_with_a_root_any_dependent_that_runs_needs_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job, tasks = run(SHARED)
    assert status(job, "temp") == Status.absent
    monkeypatch.setenv("VERSION_user", "2")
    job, tasks = run(job.out.getvalue())
    assert ("user", "configure", "reconfigure") in tasks
    assert temp_tasks(tasks) == CREATED_AND_DELETED


class FailingOrWaitingConfigurator(Configurator):
    """Fails or waits when its target's name is in FAIL or WAIT."""

    FAIL: List[str] = []
    WAIT: List[str] = []

    def run(self, task: TaskView):
        if task.target.name in self.WAIT:
            yield task.awaiting()
        else:
            yield task.done(task.target.name not in self.FAIL, True)


# release requires both: page shows while it upgrades, stop is a step it waits on
GUARDED = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      test.nodes.guarded:
        derived_from: tosca:Root
        interfaces:
          defaults:
            implementation: tests.test_temporary.FailingOrWaitingConfigurator
          Standard:
            operations:
              configure:
              delete:
    topology_template:
      node_templates:
        page:
          type: test.nodes.guarded
          directives: [temporary]
        stop:
          type: test.nodes.guarded
        release:
          type: test.nodes.guarded
          requirements:
            - dependency: page
            - dependency: stop
"""


def run_any(ensemble: str, workflow: str = "deploy", **options) -> Job:
    job = Runner(YamlManifest(ensemble)).run(JobOptions(workflow=workflow, **options))
    assert job and not job.unexpectedAbort, job and job.unexpectedAbort
    return job


def page_delete(job: Job) -> Tuple[object, str]:
    """The status of the job's delete of page, and why it was skipped."""
    [req] = [
        r
        for r in get_render_requests(job.plan_requests or [])
        if isinstance(r, TaskRequest)
        and r.target.name == "page"
        and r.configSpec.operation == "delete"
    ]
    assert req.task
    return req.task.local_status, req.skipped


@pytest.fixture
def guarded() -> Iterator[Type[FailingOrWaitingConfigurator]]:
    yield FailingOrWaitingConfigurator
    FailingOrWaitingConfigurator.FAIL.clear()
    FailingOrWaitingConfigurator.WAIT.clear()


def test_a_failed_job_keeps_it(guarded: Type[FailingOrWaitingConfigurator]) -> None:
    guarded.FAIL.append("release")
    job = run_any(GUARDED)
    assert job.status == Status.error
    status, reason = page_delete(job)
    assert status is None  # skipped
    assert "a task failed, so the temporary instance is kept" in reason
    assert "unfurl teardown --instance page" in reason
    assert status_of(job, "page") == Status.ok

    # the next deploy that succeeds deletes it
    guarded.FAIL.clear()
    job = run_any(job.out.getvalue())
    assert job.status == Status.ok, job.summary()
    assert status_of(job, "page") == Status.absent


def test_a_job_waiting_on_a_step_keeps_it(
    guarded: Type[FailingOrWaitingConfigurator],
) -> None:
    guarded.WAIT.append("stop")
    job = run_any(GUARDED)
    status, reason = page_delete(job)
    assert status is None
    assert "a task is waiting for a result" in reason
    assert status_of(job, "page") == Status.ok

    # teardown deletes it
    job = run_any(job.out.getvalue(), "undeploy", instance="page")
    assert status_of(job, "page") == Status.absent


def status_of(job: Job, name: str) -> Status:
    instance = job.rootResource.find_instance(name)
    assert instance
    return instance.local_status
