"""A deploy checks an instance whose status is unknown before it runs its other
operations. If the check finds it, configure runs only if it has changes to apply."""

import io
import itertools
import os
from typing import List, Tuple

import pytest

from unfurl.configurator import Configurator, TaskView
from unfurl.job import ConfigTask, Job, JobOptions, Runner
from unfurl.runtime import RelationshipInstance
from unfurl.support import Status
from unfurl.yamlmanifest import YamlManifest


start_hours = itertools.count(1)


class FlakyConfigurator(Configurator):
    """Records the version it configures. FAIL names an operation that ends with
    the status unknown, CHECK_STATUS is the status that check finds, and DB_STATUS
    is the status of the instance "app" requires."""

    def run(self, task: TaskView):
        operation = task.configSpec.operation
        if isinstance(task.target, RelationshipInstance):
            yield task.done(True, True)
            return
        if task.target.name == "db":
            yield task.done(True, True, Status[os.environ.get("DB_STATUS", "ok")])
            return
        fails = task.inputs["fail"] == operation
        if operation == "check":
            found = Status[os.environ.get("CHECK_STATUS", "ok")]
            yield task.done(True, False, Status.unknown if fails else found)
        elif fails:
            yield task.done(False, None)
        else:
            if operation == "configure":
                task.target.attributes["applied"] = task.inputs["version"]
            yield task.done(True, True)


OPERATION = """\
                {name}:
                  implementation:
                    className: tests.test_check_then_configure.FlakyConfigurator
                  inputs:
                    fail:
                      eval: {{get_env: [FAIL, ""]}}
"""
VERSION = """\
                    version:
                      eval: {get_env: [VERSION, "1"]}
"""


def ensemble(*operations: str) -> str:
    standard = "".join(
        OPERATION.format(name=name) + (VERSION if name == "configure" else "")
        for name in operations
    )
    return f"""\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        db:
          type: tosca:Root
          interfaces:
            Install:
              operations:
                check:
                  implementation:
                    className: tests.test_check_then_configure.FlakyConfigurator
            Standard:
              operations:
                configure:
                  implementation:
                    className: tests.test_check_then_configure.FlakyConfigurator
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
                        pre_configure_source:
                          implementation:
                            className: tests.test_check_then_configure.FlakyConfigurator
                        post_configure_source:
                          implementation:
                            className: tests.test_check_then_configure.FlakyConfigurator
          interfaces:
            Install:
              operations:
{OPERATION.format(name="check")}\
            Standard:
              operations:
{standard}"""


@pytest.fixture(params=[("configure",), ("create", "configure", "start")], ids="+".join)
def deployed(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """A saved ensemble with version 1 deployed."""
    global start_hours
    start_hours = itertools.count(1)
    monkeypatch.delenv("FAIL", raising=False)
    monkeypatch.delenv("VERSION", raising=False)
    monkeypatch.delenv("DB_STATUS", raising=False)
    monkeypatch.delenv("CHECK_STATUS", raising=False)
    job = run(ensemble(*request.param))
    assert applied(job) == "1"
    return job.out.getvalue()


def run(manifest: str, **options) -> Job:
    job = Runner(YamlManifest(manifest)).run(
        JobOptions(startTime=next(start_hours), out=io.StringIO(), **options)
    )
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    return job


def applied(job: Job) -> str:
    return job.rootResource.find_resource("app").attributes["applied"]


def ran(job: Job) -> List[Tuple[str, bool]]:
    """The operations that ran on "app", and whether they succeeded."""
    return [
        (task.configSpec.operation, task.result.success)
        for task in job.workDone.values()
        if task.result and task.target.name == "app"
    ]


def operations(job: Job) -> List[str]:
    """Every operation that ran, relationship operations included."""
    return [task.configSpec.operation for task in job.workDone.values() if task.result]


def set_db_status(manifest: str, status: str, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("DB_STATUS", status)
    job = run(manifest, workflow="check", instances=["db"])
    assert job.rootResource.find_resource("db").local_status == Status[status]
    return job.out.getvalue()


def fail(manifest: str, operation: str, monkeypatch: pytest.MonkeyPatch, **options) -> str:
    """Run a job whose ``operation`` leaves the instance unknown."""
    monkeypatch.setenv("FAIL", operation)
    job = run(manifest, **options)
    monkeypatch.delenv("FAIL")
    app = job.rootResource.find_resource("app")
    assert app.local_status == Status.unknown
    assert applied(job) == "1"
    return job.out.getvalue()


def test_a_change_that_failed_is_applied_by_the_next_deploy(
    deployed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERSION", "2")
    failed = fail(deployed, "configure", monkeypatch)
    job = run(failed)
    assert ran(job) == [("check", True), ("configure", True)]
    assert applied(job) == "2"
    assert job.status == Status.ok
    assert not ran(run(job.out.getvalue())), "there's nothing left to apply"


def test_configure_is_skipped_without_changes(
    deployed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    unknown = fail(deployed, "check", monkeypatch, workflow="check")
    assert ran(run(unknown)) == [("check", True)]


def test_configure_is_skipped_without_change_detection(
    deployed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    unknown = fail(deployed, "check", monkeypatch, workflow="check")
    monkeypatch.setenv("VERSION", "2")
    job = run(unknown, change_detection="skip")
    assert ran(job) == [("check", True)]
    assert applied(job) == "1"


def test_configure_is_skipped_if_checking_for_changes_fails(
    deployed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERSION", "2")
    failed = fail(deployed, "configure", monkeypatch)

    def raise_error(self: ConfigTask) -> bool:
        raise RuntimeError("can't compare")

    monkeypatch.setattr(ConfigTask, "has_inputs_changed", raise_error)
    assert ran(run(failed)) == [("check", True)]


def test_a_change_is_applied_if_a_dependency_is_degraded(
    deployed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERSION", "2")
    failed = fail(deployed, "configure", monkeypatch)
    degraded = set_db_status(failed, "degraded", monkeypatch)
    job = run(degraded, instances=["app"])
    assert ran(job)[:2] == [("check", True), ("configure", True)]
    assert applied(job) == "2"


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> str:
    """A saved ensemble whose instance started, but a later check couldn't tell its status."""
    global start_hours
    start_hours = itertools.count(1)
    for name in ("FAIL", "VERSION", "DB_STATUS", "CHECK_STATUS"):
        monkeypatch.delenv(name, raising=False)
    job = run(ensemble("create", "configure", "start"))
    return fail(job.out.getvalue(), "check", monkeypatch, workflow="check")


def test_a_change_to_a_started_instance_is_applied(
    started: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERSION", "2")
    job = run(started)
    assert operations(job) == [
        "check",
        "pre_configure_source",
        "configure",
        "post_configure_source",
    ]
    assert applied(job) == "2"
    assert job.status == Status.ok
    assert not operations(run(job.out.getvalue()))


def test_a_started_instance_without_changes_is_only_checked(started: str) -> None:
    assert operations(run(started)) == ["check"]


def test_a_started_instance_is_left_alone_if_its_status_is_still_unknown(
    started: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERSION", "2")
    monkeypatch.setenv("FAIL", "check")
    job = run(started)
    assert operations(job) == ["check"]
    assert applied(job) == "1"


RECREATE = [
    "check",
    "create",
    "pre_configure_source",
    "configure",
    "post_configure_source",
    "start",
]


@pytest.mark.parametrize("version", ["1", "2"])
@pytest.mark.parametrize("status", ["absent", "pending"])
@pytest.mark.parametrize("start", [True, False], ids=["start", "no start"])
def test_an_instance_the_check_finds_gone_is_deployed_again(
    started: str,
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    status: str,
    start: bool,
) -> None:
    job = run(ensemble("create", "configure", *["start"] * start))
    unknown = fail(job.out.getvalue(), "check", monkeypatch, workflow="check")
    monkeypatch.setenv("VERSION", version)
    monkeypatch.setenv("CHECK_STATUS", status)
    job = run(unknown)
    assert operations(job) == RECREATE[: 6 if start else 5]
    assert applied(job) == version
    app = job.rootResource.find_resource("app")
    assert (app.local_status, job.status) == (Status.ok, Status.ok)
    assert not operations(run(job.out.getvalue()))


def test_an_instance_with_the_check_directive_is_deployed_again(
    started: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = ensemble("create", "configure", "start").replace(
        "        app:\n", "        app:\n          directives: [check]\n"
    )
    job = run(manifest)
    assert operations(run(job.out.getvalue())) == ["check"]
    monkeypatch.setenv("CHECK_STATUS", "absent")
    assert operations(run(job.out.getvalue())) == RECREATE


def test_a_dependent_waits_for_an_instance_that_is_deployed_again(
    started: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    web = ensemble("configure").split("        app:\n")[1].replace("node: db", "node: app")
    manifest = ensemble("create", "configure", "start") + "        web:\n" + web
    job = run(manifest, instances=["db", "app"])
    unknown = fail(
        job.out.getvalue(), "check", monkeypatch, workflow="check", instances=["app"]
    )
    monkeypatch.setenv("CHECK_STATUS", "absent")
    job = run(unknown)
    configure_web = [op for op in RECREATE if "configure" in op]
    assert [op for op in operations(job) if op != "check"] == RECREATE[1:] + configure_web
    assert job.status == Status.ok


@pytest.mark.parametrize("operation", ["create", "configure"])
def test_deploying_an_instance_again_stops_at_a_failure(
    started: str, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    monkeypatch.setenv("CHECK_STATUS", "absent")
    monkeypatch.setenv("FAIL", operation)
    job = run(started)
    failed = RECREATE.index(operation)
    ran_operations = [
        task.configSpec.operation for task in job.workDone.values() if not task.blocked
    ]
    assert ran_operations == RECREATE[: failed + 1]
    assert job.status == Status.error


def test_nothing_is_created_if_a_later_operation_cant_render(
    started: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def render(self: FlakyConfigurator, task: TaskView) -> None:
        if task.configSpec.operation == "configure":
            raise ValueError("can't render")

    monkeypatch.setenv("CHECK_STATUS", "absent")
    monkeypatch.setattr(FlakyConfigurator, "render", render)
    job = run(started)
    succeeded = [operation for operation, success in ran(job) if success]
    assert succeeded == ["check"]
    assert job.status == Status.error


@pytest.mark.parametrize("unknown", [False, True], ids=["ok", "unknown"])
def test_force_runs_every_operation_of_a_started_instance(
    started: str, monkeypatch: pytest.MonkeyPatch, unknown: bool
) -> None:
    manifest = started
    if not unknown:
        job = run(started)
        assert job.rootResource.find_resource("app").local_status == Status.ok
        manifest = job.out.getvalue()
    monkeypatch.setenv("VERSION", "2")
    job = run(manifest, instances=["app"], force=True)
    assert operations(job) == ["check"] * unknown + [
        "create",
        "pre_configure_source",
        "configure",
        "post_configure_source",
        "start",
    ]
    assert applied(job) == "2"
    assert not operations(run(job.out.getvalue()))


@pytest.mark.parametrize("workflow", ["check", "undeploy"])
def test_an_instance_that_was_deleted_is_configured_again(
    started: str, monkeypatch: pytest.MonkeyPatch, workflow: str
) -> None:
    job = run(ensemble("create", "configure", "start", "delete"))
    monkeypatch.setenv("CHECK_STATUS", "absent")
    job = run(job.out.getvalue(), workflow=workflow, instances=["app"])
    assert job.rootResource.find_resource("app").local_status == Status.absent
    job = run(job.out.getvalue())
    assert operations(job) == [
        "create",
        "pre_configure_source",
        "configure",
        "post_configure_source",
        "start",
    ]
    assert job.status == Status.ok
    assert not operations(run(job.out.getvalue()))
