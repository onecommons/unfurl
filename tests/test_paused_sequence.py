"""However a deploy is interrupted, deploying again runs each operation once, in order."""

import io
from typing import List, Set

import pytest

from unfurl.configurator import Configurator, TaskView
from unfurl.job import Job, JobOptions, Runner
from unfurl.planrequests import task_id
from unfurl.support import Status
from unfurl.yamlmanifest import YamlManifest

WAITING: Set[str] = set()
FAILING: Set[str] = set()


class SequenceConfigurator(Configurator):
    """Uses one API call. The operations in WAITING wait, the ones in FAILING fail."""

    meters = {"api_calls": "API calls"}

    def run(self, task: TaskView):
        if name(task) in WAITING:
            yield task.awaiting()
        elif name(task) in FAILING:
            yield task.done(False, False)
        else:
            yield task.done(True, True, usage={"api_calls": 1})


def name(task: TaskView) -> str:
    return f"{task.target.name}.{task.configSpec.operation}"


def operations(indent: int, *names: str) -> str:
    return "".join(
        f"{' ' * indent}{name}: {{implementation: "
        "{className: tests.test_paused_sequence.SequenceConfigurator}}\n"
        for name in names
    )


MANIFEST = f"""\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        db:
          type: tosca:Root
          interfaces:
            Standard:
              operations:
{operations(16, "create", "configure", "start")}\
        app:
          type: tosca:Root
          requirements:
            - dependency:
                node: db
                relationship:
                  type: tosca:DependsOn
                  interfaces:
                    Configure:
                      operations:
{operations(24, "pre_configure_source", "post_configure_source")}\
          interfaces:
            Standard:
              operations:
{operations(16, "create", "configure", "start")}"""

SEQUENCE = [
    "db.create",
    "db.configure",
    "db.start",
    "app.create",
    "dependency.pre_configure_source",
    "app.configure",
    "dependency.post_configure_source",
    "app.start",
]


@pytest.fixture(autouse=True)
def reset() -> None:
    WAITING.clear()
    FAILING.clear()


def deploy(manifest: str, **options) -> Job:
    job = Runner(YamlManifest(manifest)).run(JobOptions(out=io.StringIO(), **options))
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    return job


def ran(job: Job) -> List[str]:
    return [
        name(t) for t in job.workDone.values() if t.result and t.result.success
    ]


def finish(job: Job, before: List[str]) -> None:
    """Deploy again and check that only the rest of the sequence runs."""
    again = deploy(job.out.getvalue())
    assert before + ran(again) == SEQUENCE
    assert again.status == Status.ok
    assert not ran(deploy(again.out.getvalue()))


def test_a_deploy_runs_the_sequence() -> None:
    assert ran(deploy(MANIFEST)) == SEQUENCE


def test_step_runs_the_sequence() -> None:
    manifest = MANIFEST
    steps = []
    for _ in SEQUENCE:
        job = deploy(manifest, step=True)
        steps.append(ran(job))
        manifest = job.out.getvalue()
    assert steps == [[operation] for operation in SEQUENCE]
    assert job.status == Status.ok
    assert not ran(deploy(manifest, step=True))


@pytest.mark.parametrize("count", range(1, len(SEQUENCE)))
def test_a_deploy_after_steps_finishes_the_sequence(count: int) -> None:
    manifest = MANIFEST
    for _ in range(count):
        job = deploy(manifest, step=True)
        manifest = job.out.getvalue()
    finish(job, SEQUENCE[:count])


@pytest.mark.parametrize("last", SEQUENCE[:-1])
def test_a_deploy_after_run_until_finishes_the_sequence(last: str) -> None:
    ids = {name(t): task_id(t.target, t.configSpec) for t in deploy(MANIFEST).workDone.values()}
    job = deploy(MANIFEST, run_until=ids[last])
    before = SEQUENCE[: SEQUENCE.index(last) + 1]
    assert ran(job) == before
    finish(job, before)


@pytest.mark.parametrize("budget", range(1, len(SEQUENCE)))
def test_a_deploy_after_a_budget_is_reached_finishes_the_sequence(budget: int) -> None:
    job = deploy(MANIFEST, budgets={"api_calls": budget})
    assert ran(job) == SEQUENCE[:budget]
    finish(job, SEQUENCE[:budget])


@pytest.mark.parametrize("waiting", SEQUENCE)
def test_a_deploy_after_a_wait_finishes_the_sequence(waiting: str) -> None:
    WAITING.add(waiting)
    job = deploy(MANIFEST)
    before = SEQUENCE[: SEQUENCE.index(waiting)]
    assert ran(job) == before
    assert ran(deploy(job.out.getvalue())) == [], "it still waits"
    WAITING.clear()
    finish(job, before)


@pytest.mark.parametrize("failing", SEQUENCE)
@pytest.mark.parametrize("paused", [False, True])
def test_an_operation_that_failed_runs_again(failing: str, paused: bool) -> None:
    before = SEQUENCE[: SEQUENCE.index(failing)]
    manifest = MANIFEST
    if paused:
        for _ in before:
            manifest = deploy(manifest, step=True).out.getvalue()
    FAILING.add(failing)
    job = deploy(manifest)
    assert job.status == Status.error
    assert ran(job) == ([] if paused else before)
    FAILING.clear()
    again = deploy(job.out.getvalue())
    assert failing in ran(again)
    assert ran(again)[-1] == SEQUENCE[-1]
    assert again.status == Status.ok
