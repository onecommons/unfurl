"""However a deploy or teardown is interrupted, running it again runs each operation once, in order."""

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
GONE: Set[str] = set()
BREAKING: Set[str] = set()


class SequenceConfigurator(Configurator):
    """Uses one API call. The operations in WAITING wait, the ones in FAILING fail,
    the ones in BREAKING fail after changing something."""

    meters = {"api_calls": "API calls"}

    def run(self, task: TaskView):
        if name(task) in WAITING:
            yield task.awaiting()
        elif name(task) in GONE:
            yield task.done(True, False, Status.absent)
        elif name(task) in BREAKING:
            yield task.done(False, True)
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
{operations(16, "create", "configure", "start", "stop", "delete")}\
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
{operations(24, "pre_configure_source", "post_configure_source", "remove_source", "remove_target")}\
          interfaces:
            Standard:
              operations:
{operations(16, "create", "configure", "start", "stop", "delete")}"""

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
    GONE.clear()
    BREAKING.clear()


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


TEARDOWN = [
    "app.stop",
    "dependency.remove_target",
    "app.delete",
    "db.stop",
    "dependency.remove_source",
    "db.delete",
]


def local_statuses(job: Job) -> List[Status]:
    return [job.rootResource.find_resource(n).local_status for n in ("db", "app")]


def teardown(manifest: str, **options) -> Job:
    return deploy(manifest, workflow="undeploy", **options)


def finish_teardown(job: Job, before: List[str]) -> None:
    again = teardown(job.out.getvalue())
    assert before + ran(again) == TEARDOWN
    assert local_statuses(again) == [Status.absent, Status.absent]
    assert not ran(teardown(again.out.getvalue()))


def test_step_runs_the_teardown() -> None:
    manifest = deploy(MANIFEST).out.getvalue()
    steps = []
    for _ in TEARDOWN:
        job = teardown(manifest, step=True)
        steps.append(ran(job))
        manifest = job.out.getvalue()
    assert steps == [[operation] for operation in TEARDOWN]
    assert local_statuses(job) == [Status.absent, Status.absent]


@pytest.mark.parametrize("count", range(1, len(TEARDOWN)))
def test_a_teardown_after_steps_finishes(count: int) -> None:
    manifest = deploy(MANIFEST).out.getvalue()
    for _ in range(count):
        job = teardown(manifest, step=True)
        manifest = job.out.getvalue()
    finish_teardown(job, TEARDOWN[:count])


@pytest.mark.parametrize("waiting", TEARDOWN)
def test_a_teardown_after_a_wait_finishes(waiting: str) -> None:
    manifest = deploy(MANIFEST).out.getvalue()
    WAITING.add(waiting)
    job = teardown(manifest)
    before = ran(job)
    assert before == TEARDOWN[: TEARDOWN.index(waiting)]
    assert ran(teardown(job.out.getvalue())) == [], "it still waits"
    WAITING.clear()
    finish_teardown(job, before)


@pytest.mark.parametrize("redeploy", [False, True])
@pytest.mark.parametrize("count", range(1, len(SEQUENCE)))
def test_a_paused_deploy_can_be_torn_down(count: int, redeploy: bool) -> None:
    manifest = MANIFEST
    if redeploy:
        manifest = teardown(deploy(manifest).out.getvalue()).out.getvalue()
    for _ in range(count):
        manifest = deploy(manifest, step=True).out.getvalue()
    job = teardown(manifest)
    for name in ("db", "app"):
        created = f"{name}.create" in SEQUENCE[:count]
        assert (f"{name}.delete" in ran(job)) == created
        status = job.rootResource.find_resource(name).local_status
        never_created = Status.absent if redeploy else Status.pending
        assert status == (Status.absent if created else never_created)
        if created:
            assert not job.rootResource.find_resource(name).pending_steps
    assert ran(deploy(job.out.getvalue())) == SEQUENCE


def test_a_stopped_instance_can_be_torn_down() -> None:
    stopped = deploy(deploy(MANIFEST).out.getvalue(), workflow="stop")
    assert ran(stopped) == ["app.stop", "db.stop"]
    assert not ran(deploy(stopped.out.getvalue(), workflow="stop"))
    job = teardown(stopped.out.getvalue())
    assert ran(job) == [name for name in TEARDOWN if "stop" not in name]
    assert local_statuses(job) == [Status.absent, Status.absent]


def test_an_instance_whose_create_waits_isnt_deleted() -> None:
    WAITING.add("app.create")
    job = deploy(MANIFEST)
    assert "app.delete" not in ran(teardown(job.out.getvalue()))


def test_an_instance_that_is_gone_after_a_pause_is_created_again() -> None:
    manifest = MANIFEST
    for _ in range(4):
        job = deploy(manifest, step=True)
        manifest = job.out.getvalue()
    app = "        app:\n"
    check = f"""\
            Install:
              operations:
{operations(16, "check")}"""
    assert manifest.count("            Standard:\n") == 2
    GONE.add("app.check")
    head, tail = manifest.split(app, 1)
    manifest = head + app + tail.replace("            Standard:\n", check + "            Standard:\n", 1)
    assert ran(deploy(manifest, check=True)) == ["app.check", *SEQUENCE[3:]]


@pytest.mark.parametrize("step", [False, True])
def test_a_target_without_a_delete_is_told_once(step: bool) -> None:
    all_operations = operations(16, "create", "configure", "start", "stop", "delete")
    manifest = MANIFEST.replace(all_operations, operations(16, "configure"), 1)
    expected = ["app.stop", "dependency.remove_target", "app.delete", "dependency.remove_source"]
    for _ in range(2):  # again after deploying it again
        job = deploy(manifest)
        runs = []
        for _ in range(len(expected) + 2):
            job = teardown(job.out.getvalue(), step=step)
            runs.append(ran(job))
        assert [name for names in runs for name in names] == expected
        assert runs[-2:] == [[], []]
        manifest = job.out.getvalue()


def test_a_target_is_told_after_its_source_fails_to_delete() -> None:
    all_operations = operations(16, "create", "configure", "start", "stop", "delete")
    manifest = MANIFEST.replace(all_operations, operations(16, "configure"), 1)
    deployed = deploy(manifest).out.getvalue()
    FAILING.add("app.delete")
    failed = teardown(deployed)
    FAILING.clear()
    assert ran(teardown(failed.out.getvalue()))[-2:] == ["app.delete", "dependency.remove_source"]


def test_a_target_is_told_when_its_source_has_no_delete() -> None:
    all_operations = operations(16, "create", "configure", "start", "stop", "delete")
    manifest = deploy(MANIFEST.replace(all_operations, operations(16, "configure"))).out.getvalue()
    FAILING.add("dependency.remove_source")
    failed = teardown(manifest)
    FAILING.clear()
    assert ran(failed)[0] == "dependency.remove_target"
    assert "dependency.remove_source" in ran(teardown(failed.out.getvalue()))
    step = teardown(manifest, step=True)
    assert ran(step) == ["dependency.remove_target"]
    assert ran(teardown(step.out.getvalue(), step=True)) == ["dependency.remove_source"]


@pytest.mark.parametrize("step", [False, True])
def test_a_teardown_without_deletes_finishes(step: bool) -> None:
    all_operations = operations(16, "create", "configure", "start", "stop", "delete")
    manifest = MANIFEST.replace(all_operations, operations(16, "configure"))
    expected = ["dependency.remove_target", "dependency.remove_source"]
    job = deploy(manifest)
    for configured in (False, True):  # again after deploying it again
        job = deploy(job.out.getvalue())
        assert ("app.configure" in ran(job)) == configured
        runs = []
        for _ in range(len(expected) + 2):
            job = teardown(job.out.getvalue(), step=step)
            runs.append(ran(job))
        assert [name for names in runs for name in names] == expected
        assert runs[-2:] == [[], []]
        assert local_statuses(job) == [Status.ok, Status.ok]


ALL_OPERATIONS = operations(16, "create", "configure", "start", "stop", "delete")
NO_DELETE = operations(16, "create", "configure", "start")
RECONNECT = SEQUENCE[4:]


def torn_down(manifest: str = MANIFEST, keep_db: bool = True) -> str:
    """The ensemble after a deploy and a teardown that leaves "app" and maybe "db" running."""
    before, after = manifest.rsplit(ALL_OPERATIONS, 1)
    if keep_db:
        before = before.replace(ALL_OPERATIONS, NO_DELETE)
    job = teardown(deploy(before + NO_DELETE + after).out.getvalue())
    assert local_statuses(job) == [Status.ok if keep_db else Status.absent, Status.ok]
    return job.out.getvalue()


@pytest.mark.parametrize("keep_db", [True, False])
def test_a_deploy_connects_nodes_a_teardown_disconnected(keep_db: bool) -> None:
    job = deploy(torn_down(keep_db=keep_db))
    assert ran(job) == ([] if keep_db else SEQUENCE[:3]) + RECONNECT
    assert local_statuses(job) == [Status.ok, Status.ok]
    assert not ran(deploy(job.out.getvalue()))


@pytest.mark.parametrize("failing", RECONNECT)
def test_connecting_again_recovers_from_a_failure(failing: str) -> None:
    manifest = torn_down()
    FAILING.add(failing)
    failed = deploy(manifest)
    FAILING.clear()
    assert ran(failed) == RECONNECT[: RECONNECT.index(failing)]
    job = deploy(failed.out.getvalue())
    assert ran(job)[-1] == "app.start"
    assert failing in ran(job)
    assert local_statuses(job) == [Status.ok, Status.ok]
    assert not ran(deploy(job.out.getvalue()))


def test_step_connects_again() -> None:
    manifest = torn_down()
    steps = []
    for _ in range(len(RECONNECT) + 1):
        job = deploy(manifest, step=True)
        steps.append(ran(job))
        manifest = job.out.getvalue()
    assert steps == [[operation] for operation in RECONNECT] + [[]]


def test_a_deploy_connects_again_after_a_teardown_fails_to_disconnect() -> None:
    manifest = MANIFEST.replace(ALL_OPERATIONS, NO_DELETE).replace(
        operations(24, "remove_source", "remove_target"), operations(24, "remove_target")
    )
    deployed = deploy(manifest).out.getvalue()
    BREAKING.add("dependency.remove_target")
    failed = teardown(deployed)
    relationship = failed.rootResource.find_resource("app").requirements[0]
    assert relationship.local_status == Status.error
    assert local_statuses(failed) == [Status.ok, Status.ok]
    job = deploy(failed.out.getvalue())
    assert ran(job) == RECONNECT
    assert not ran(deploy(job.out.getvalue()))


def test_only_the_end_with_operations_is_configured_again() -> None:
    source = operations(24, "pre_configure_source", "post_configure_source")
    target = MANIFEST.replace(source, operations(24, "pre_configure_target"))
    assert ran(deploy(torn_down(target))) == [
        "dependency.pre_configure_target",
        "db.configure",
        "db.start",
    ]
    assert ran(deploy(torn_down(MANIFEST.replace(source, "")))) == []


def test_connecting_again_is_a_repair() -> None:
    manifest = torn_down()
    assert ran(deploy(manifest, repair="none")) == []
    job = deploy(manifest)
    assert {task.reason for task in job.workDone.values()} == {"repair"}
