"""A job writes its events to a file, one JSON object per line."""

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from unfurl.__main__ import cli

ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      Shell:
        derived_from: tosca:Root
        properties: {command: {type: string}}
        requirements:
          - host: {node: tosca:Root, relationship: tosca.relationships.HostedOn, occurrences: [0, 1]}
        interfaces:
          Standard:
            operations:
              configure:
                implementation: {className: unfurl.configurators.shell.ShellConfigurator}
                inputs:
                  command: {eval: .::command}
                  shell: true
    topology_template:
      node_templates:
        first: {type: Shell, properties: {command: "%s"}}
        second: {type: Shell, properties: {command: {eval: {sensitive: "true # hush"}}}, requirements: [{host: first}]}
"""


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("UNFURL_HOME", "")
    for name in ("UNFURL_EVENTS", "UNFURL_APPROVE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    (tmp_path / "ensemble.yaml").write_text(ENSEMBLE % "true")
    return tmp_path


def run(*args: str) -> Any:
    options = ["--skip-local-install", "ensemble.yaml"]
    if args[0] == "deploy" and "--no-approve" not in args:
        options = ["--approve", "--dirty=ok", *options]
    return CliRunner().invoke(cli, [a for a in args if a != "--no-approve"] + options)


def read(path: Path) -> List[Dict[str, Any]]:
    assert path.stat().st_mode & 0o777 == 0o600
    events = [json.loads(line) for line in path.read_text().splitlines()]
    assert all(e["time"] and e["job_id"] for e in events)
    return events


def names(events: List[Dict[str, Any]]) -> List[Any]:
    return [(e["event"], e["instance"]) if "instance" in e else e["event"] for e in events]


def test_events_are_next_to_the_log(project: Path) -> None:
    result = run("deploy")
    assert result.exit_code == 0, result.output
    (path,) = (project / "jobs").glob("*.events.jsonl")
    assert path.with_name(path.name.replace(".events.jsonl", ".log")).exists()
    assert f"Events written to {path}" in result.output
    # printed before the job runs, at the path the job writes to while it runs
    assert result.output.startswith("Events: ")
    assert result.output.split("\n", 1)[0].endswith("-unfurl.log.events.jsonl")
    events = read(path)
    assert names(events) == [
        "status",
        "planned",
        ("started", "first"),
        ("finished", "first"),
        ("started", "second"),
        ("finished", "second"),
        "job_finished",
    ]
    root = events[0]["status"]
    assert root["name"] == "root"
    # instances that the initial plan created are included
    (first,) = [child for child in root["children"] if child["name"] == "first"]
    # only the nodes, in short
    assert first["children"] == [dict(name="second", type="Shell", status="pending")]
    planned = [node["instance"] for node in events[1]["plan"]]
    assert sorted(planned) == ["first", "second"]
    assert events[3]["task"]["status"] == "ok" and events[3]["task_id"]
    assert events[-1]["outcome"] == "finished" and events[-1]["job"]["ok"] == 2


def test_the_events_option(project: Path) -> None:
    path = project / "here" / "events.jsonl"
    for _ in range(2):  # it starts over
        result = run("deploy", "--events", str(path))
        assert result.exit_code == 0, result.output
        assert f"Events written to {path}" in result.output
        assert result.output.startswith(f"Events: {path}\n")
        events = read(path)
        assert names(events)[-1] == "job_finished"
        assert names(events).count("planned") == 1
    assert not list((project / "jobs").glob("*.events.jsonl"))
    # the second job skipped them
    skipped = [e for e in events if e["event"] == "skipped"]
    assert [e["instance"] for e in skipped] == ["first", "second"]
    assert {e["reason"] for e in skipped} == {"no change detected"}
    assert ["not_compared" in e for e in skipped] == [False, True]


def test_failed_and_blocked_tasks(project: Path) -> None:
    command = "echo start-of-output >&2; head -c 2000 /dev/zero | tr '\\\\0' x >&2; echo; echo ' the last line' >&2; exit 3"
    (project / "ensemble.yaml").write_text(ENSEMBLE % command)
    path = project / "events.jsonl"
    run("deploy", "--events", str(path))
    finished = {e["instance"]: e for e in read(path) if e["event"] == "finished"}
    assert finished["first"]["task"]["status"] == "error"
    stderr = finished["first"]["stderr"]
    assert stderr.endswith("the last line") and stderr.startswith("... ")
    assert len(stderr) <= 504 and "start-of-output" not in stderr
    assert finished["second"]["task"]["status"] == "error"
    assert "first" in finished["second"]["task"]["error"]
    assert ("started", "second") not in names(read(path))


def test_stderr_is_redacted(project: Path) -> None:
    (project / "ensemble.yaml").write_text(
        ENSEMBLE % "echo https://user:hunter2@example.com/ >&2; exit 1"
    )
    path = project / "events.jsonl"
    run("deploy", "--events", str(path))
    assert "example.com" in path.read_text() and "hunter2" not in path.read_text()


@pytest.mark.parametrize(
    "args,outcome", [(["plan"], "finished"), (["deploy", "--no-approve"], "declined")]
)
def test_jobs_that_dont_run(project: Path, args: List[str], outcome: str) -> None:
    path = project / "events.jsonl"
    run(*args, "--events", str(path))
    events = read(path)
    assert names(events) == ["status", "planned", "job_finished"]
    assert events[-1]["outcome"] == outcome


def test_a_job_goes_on_if_the_file_cant_be_written(project: Path) -> None:
    (project / "file").write_text("")
    result = run("deploy", "--events", str(project / "file" / "events.jsonl"))
    assert result.exit_code == 0, result.output
    assert (project / "jobs").exists()


def test_no_secret_is_written(project: Path) -> None:
    run("deploy")
    (path,) = (project / "jobs").glob("*.events.jsonl")
    assert "hush" not in path.read_text()


READS = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      Shell:
        derived_from: tosca:Root
        properties: {command: {type: string}}
        attributes: {value: {type: string}}
        interfaces:
          Standard:
            operations:
              configure:
                implementation: {className: unfurl.configurators.shell.ShellConfigurator}
                inputs:
                  command: {eval: .::command}
                  shell: true
                  resultTemplate:
                    attributes: {value: "{{ stdout | trim }}"}
    topology_template:
      node_templates:
        last: {type: Shell, properties: {command: "echo {{ '::reader::value' | eval }}"}}
        reader: {type: Shell, properties: {command: "echo got {{ '::source::value' | eval }}"}}
        source: {type: Shell, properties: {command: {eval: {concat: ["echo ", {get_env: TEST_SOURCE}]}}}}
"""


def plan_tasks(events: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    (planned,) = [e for e in events if e["event"] == "planned"]
    tasks: Dict[str, Dict[str, Any]] = {}

    def add(instance: str, items: List[Dict[str, Any]]) -> None:
        for item in items:
            if "task_id" in item:
                tasks[instance] = item
            add(item.get("instance", instance), item.get("plan") or item.get("sequence") or [])

    add("", planned["plan"])
    return tasks


def test_waiting_and_may_run(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (project / "ensemble.yaml").write_text(READS)
    path = project / "events.jsonl"
    monkeypatch.setenv("TEST_SOURCE", "one")
    assert run("deploy", "--events", str(path)).exit_code == 0
    events = read(path)
    waiting = [e for e in events if e["event"] == "waiting"]
    # "last" waits for two rounds, but for the same attribute
    assert {e["instance"]: e["waits_for"] for e in waiting} == {
        "last": ["::reader::value"],
        "reader": ["::source::value"],
    }
    assert len(waiting) == 2 and all(e["task_id"] and e["operation"] for e in waiting)
    order = names(events)
    assert order.index(("waiting", "reader")) < order.index(("started", "source"))
    assert order.index(("finished", "source")) < order.index(("started", "reader"))
    assert all("rendered" in t and "may_run" not in t for t in plan_tasks(events).values())

    monkeypatch.setenv("TEST_SOURCE", "two")
    assert run("deploy", "--events", str(path)).exit_code == 0
    events = read(path)
    tasks = plan_tasks(events)
    assert tasks["reader"]["may_run"] is True and "may_run" not in tasks["source"]
    assert ("waiting", "reader") not in names(events)
    deferred = [e for e in events if e["event"] == "deferred"]
    assert {e["instance"]: e["waits_for"] for e in deferred} == {
        "last": ["reader"],
        "reader": ["source"],
    }
    assert len(deferred) == 2 and all(e["task_id"] and e["operation"] for e in deferred)
    order = names(events)
    assert order.index(("deferred", "reader")) < order.index(("started", "source"))
    assert order.index(("finished", "source")) < order.index(("started", "reader"))


def test_a_deferred_task_that_is_still_unchanged_is_skipped(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "ensemble.yaml").write_text(READS)
    path = project / "events.jsonl"
    monkeypatch.setenv("TEST_SOURCE", "one")
    assert run("deploy").exit_code == 0
    # source runs again, but its value doesn't change
    monkeypatch.setenv("TEST_SOURCE", " one")
    assert run("deploy", "--events", str(path)).exit_code == 0
    events = read(path)
    order = names(events)
    assert ("started", "source") in order and ("started", "reader") not in order
    skipped = {e["instance"]: e["reason"] for e in events if e["event"] == "skipped"}
    assert skipped["reader"] == "no change detected when checked again after source ran"
    assert order.index(("finished", "source")) < order.index(("skipped", "reader"))


CONNECTED = (
    (ENSEMBLE % "true")
    .replace(
        "    topology_template:",
        """      Connects:
        derived_from: Shell
        requirements:
          - db: {node: tosca:Root, relationship: tosca.relationships.DependsOn}
    topology_template:""",
    )
    .rstrip()
    + """
        third: {type: Connects, properties: {command: "true"}, requirements: [{host: first}, {db: second}]}
"""
)


def test_the_status_tree(project: Path) -> None:
    (project / "ensemble.yaml").write_text(CONNECTED)
    path = project / "events.jsonl"
    result = run("plan", "--events", str(path))
    assert result.exit_code == 0, result.output
    (root,) = [e["status"] for e in read(path) if e["event"] == "status"]
    # an environment's connection
    assert "_default_provider" in [c["name"] for c in root["connections"]]
    (first,) = [child for child in root["children"] if child["name"] == "first"]
    third = [child for child in first["children"] if child["name"] == "third"]
    connection = dict(
        name="db", type="tosca.relationships.DependsOn", status="pending", target="second"
    )
    # not its relationship with "first", which the tree shows
    expected = dict(name="third", type="Connects", status="pending", connections=[connection])
    assert third == [expected]
