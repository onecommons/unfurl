"""An operation that can't be rendered once the job is running fails right away, so
the operations after it, and the instances that depend on its instance, are blocked."""

import io
import json
from pathlib import Path
from typing import Dict

from unfurl.configurator import Configurator, TaskView
from unfurl.job import Job, JobOptions, Runner
from unfurl.support import Status
from unfurl.yamlmanifest import YamlManifest


class PasswordConfigurator(Configurator):
    """"db" sets a password, which the "configure" of "app" can't render."""

    def render(self, task: TaskView) -> None:
        if task.target.name == "app" and task.configSpec.operation == "configure":
            if task.target.attributes["password"] == "bad":
                raise ValueError("can't use this password")

    def run(self, task: TaskView):
        if task.target.name == "db":
            task.target.attributes["password"] = "bad"
        yield task.done(True, True)


def operations(*names: str) -> str:
    return "".join(
        f"                {name}: {{implementation: "
        "{className: tests.test_render_during_job.PasswordConfigurator}}\n"
        for name in names
    )


MANIFEST = f"""\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      App:
        derived_from: tosca:Root
        properties:
          password: {{type: string}}
    topology_template:
      node_templates:
        app:
          type: App
          properties: {{password: {{eval: "::db::password"}}}}
          interfaces:
            Standard:
              operations:
{operations("create", "configure", "start")}\
        db:
          type: tosca:Root
          interfaces:
            Standard:
              operations:
{operations("configure")}\
        web:
          type: tosca:Root
          requirements: [{{dependency: app}}]
          interfaces:
            Standard:
              operations:
{operations("configure")}"""


def outcomes(job: Job) -> Dict[str, str]:
    return {
        f"{task.target.name}.{task.configSpec.operation}": (
            "blocked" if task.blocked else task.status.name
        )
        for task in job.workDone.values()
    }


def test_the_rest_of_the_sequence_is_blocked(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    job = Runner(YamlManifest(MANIFEST)).run(
        JobOptions(startTime=1, out=io.StringIO(), _events_path=str(events))
    )
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    assert outcomes(job) == {
        "app.create": "ok",
        "db.configure": "ok",
        "app.configure": "error",
        "app.start": "blocked",
        "web.configure": "blocked",
    }
    assert job.status == Status.error
    app = job.rootResource.find_resource("app")
    assert app.local_status == Status.error
    failed = [
        event
        for event in map(json.loads, events.read_text().splitlines())
        if event["event"] == "render_failed"
    ]
    assert [(e["instance"], e["operation"]) for e in failed] == [("app", "configure")]
    assert "can't use this password" in failed[0]["errors"][0]
