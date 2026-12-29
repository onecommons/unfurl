"""Tasks that pause, such as background commands, resume and finish, whatever else runs."""

import io
from pathlib import Path
from typing import Dict, List

import pytest

from unfurl.configurator import Cancel, Configurator, TaskView
from unfurl.job import Job, JobOptions, Runner
from unfurl.support import Status
from unfurl.yamlmanifest import YamlManifest

CANCELLED: List[str] = []
EVENTS: List[str] = []


class PausingConfigurator(Configurator):
    """Pauses once for each number of seconds in "pauses"."""

    def run(self, task: TaskView):
        EVENTS.append("start")
        for pause in task.inputs["pauses"]:
            signal = yield task.suspend(pause=pause)
            if isinstance(signal, Cancel):
                CANCELLED.append(task.target.name)
                yield task.done(False, False)
                return
        EVENTS.append("finish")
        yield task.done(True, True)


def node(name: str, pauses: List[float], requires: str = "") -> str:
    requirements = f"          requirements: [{{dependency: {requires}}}]\n"
    return f"""\
        {name}:
          type: tosca:Root
{requirements if requires else ""}\
          interfaces:
            Standard:
              operations:
                configure:
                  implementation:
                    className: tests.test_paused_tasks.PausingConfigurator
                  inputs: {{pauses: {pauses}}}
"""


def run(*nodes: str, **options) -> Job:
    manifest = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
""" + "".join(nodes)
    job = Runner(YamlManifest(manifest)).run(
        JobOptions(startTime=1, out=io.StringIO(), **options)
    )
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    return job


def statuses(job: Job) -> Dict[str, str]:
    return {
        instance.name: instance.local_status.name
        for instance in job.rootResource.instances
    }


@pytest.fixture(autouse=True)
def reset(monkeypatch: pytest.MonkeyPatch) -> None:
    CANCELLED.clear()
    EVENTS.clear()
    monkeypatch.setattr("unfurl.job.RESUME_POLL_INTERVAL", 0.02)


@pytest.mark.parametrize(
    "a, b",
    [([0.1], [0.3]), ([0.3], [0.1]), ([0, 0, 0], [0.3]), ([0.1, 0.1, 0.1], [0.15, 0.1]), ([], [0.2])],
)
def test_every_paused_task_finishes(a: List[float], b: List[float]) -> None:
    job = run(node("a", a), node("b", b))
    assert statuses(job) == {"a": "ok", "b": "ok"}
    assert job.status == Status.ok


@pytest.mark.parametrize("other", [[], [0, 0, 0], [0.1]])
def test_a_dependent_waits_for_a_paused_task(other: List[float]) -> None:
    job = run(node("db", [0.3]), node("other", other), node("web", [], "db"))
    assert statuses(job) == {"db": "ok", "other": "ok", "web": "ok"}
    assert job.status == Status.ok


def test_paused_tasks_run_at_the_same_time() -> None:
    job = run(node("a", [0.1]), node("b", [0.2]), node("c", [0.1]))
    assert statuses(job) == {"a": "ok", "b": "ok", "c": "ok"}
    assert EVENTS == ["start"] * 3 + ["finish"] * 3


def test_a_timeout_cancels_every_paused_task() -> None:
    job = run(node("a", [0.1] * 50), node("b", [30]), timeout=1)
    assert sorted(CANCELLED) == ["a", "b"]
    assert job.status == Status.error


def test_background_shell_commands_finish(tmp_path: Path) -> None:
    def command(name: str, seconds: float, poll: float, requires: str = "") -> str:
        return node(name, [], requires).replace(
            "className: tests.test_paused_tasks.PausingConfigurator",
            "className: unfurl.configurators.shell.ShellConfigurator",
        ).replace(
            "{pauses: []}",
            f"{{command: 'sleep {seconds}; echo {name} >> {tmp_path}/log', shell: true, "
            f"background: true, poll: {poll}}}",
        )

    job = run(
        command("db", 0.5, 0.2),
        command("other", 0.2, 0.05),
        command("web", 0, 0.1, "db"),
    )
    assert statuses(job) == {"db": "ok", "other": "ok", "web": "ok"}
    log = (tmp_path / "log").read_text().split()
    assert sorted(log) == ["db", "other", "web"]
    assert log.index("db") < log.index("web")
