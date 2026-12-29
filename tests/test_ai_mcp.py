"""``unfurl ai mcp``, with the MCP SDK's client and a real server process."""

import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

import pytest
from click.testing import CliRunner

from tests.test_cloudmap_search import SEARCH_PROJECT
from tests.test_events import ENSEMBLE
from tests.test_steps import MANIFEST
from unfurl.testing import init_project, run_cmd

if sys.version_info < (3, 11):
    pytest.skip("the mcp package needs Python 3.11", allow_module_level=True)

from mcp import Client, StdioServerParameters
from mcp.server.mcpserver.exceptions import ToolError

from unfurl.ai.mcp_server import (
    ProjectCommands,
    _error_message,
    _reviewed_digest,
)
from unfurl.approval import _request_path
from unfurl.reporting import MAX_WILL_RUN, will_run_summary
from unfurl.util import UnfurlError

FAILING = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        web:
          type: tosca:Root
          interfaces:
            Standard:
              configure:
                implementation: Cmd
                inputs:
                  cmd: "echo MARKER-OUTPUT; echo MARKER-ERROR >&2; exit 3"
"""

DELETABLE = (
    FAILING.replace("exit 3", "exit 0")
    + """\
              delete:
                implementation: Template
                inputs: {done: {status: absent}}
"""
)

CLOUDMAP = """
apiVersion: unfurl/v1.0.0
kind: CloudMap
repositories:
  example.com/one.git:
    git: example.com/one.git
    protocols: [https]
  example.com/two.git:
    git: example.com/two.git
    protocols: [https]
"""

Call = Tuple[str, Dict[str, Any]]


def _with_client(use: Callable[[Client], Any], *options: str) -> Any:
    async def run() -> Any:
        server = StdioServerParameters(
            command=sys.executable,
            args=["-m", "unfurl", "ai", "mcp", "--project", os.path.abspath("."), *options],
            env=dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, sys.path))),
        )
        async with Client(server) as client:
            return await use(client)

    return asyncio.run(asyncio.wait_for(run(), 90))


def _call(*calls: Call) -> List[Any]:
    """Each tool call's result, or its error's text."""

    async def use(client: Client) -> List[Any]:
        found: List[Any] = []
        for name, args in calls:
            result = await client.call_tool(name, args)
            if result.is_error:
                found.append("".join(c.text for c in result.content))
            else:
                content = result.structured_content
                found.append(content["result"] if list(content) == ["result"] else content)
        return found

    return _with_client(use)


@pytest.fixture
def project(tmp_path, monkeypatch):
    """The user approves jobs in the chat, unless a test changes that."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        init_project(runner)
        _approve_in("chat", str(tmp_path / "home"))
        monkeypatch.setenv("UNFURL_HOME", str(tmp_path / "home"))
        yield runner


def _write(path: str, contents: str) -> None:
    with open(path, "w") as f:
        f.write(contents)


def _deploy(runner: CliRunner, manifest: str, *args: str) -> None:
    _write("ensemble/ensemble.yaml", manifest)
    run_cmd(runner, ["deploy", "--approve", "--jobexitcode", "never", *args])


def test_the_tools_and_their_hints(project):
    async def use(client: Client) -> Any:
        return (await client.list_tools()).tools, client.instructions

    found, instructions = _with_client(use, "--read-only")
    read_only = {tool.name: tool for tool in found}
    assert set(read_only) == {
        "list_ensembles",
        "ensemble_status",
        "pending_steps",
        "list_jobs",
        "job_status",
        "wait_job",
        "search_cloudmap",
    }
    assert "run_job" not in instructions
    found, instructions = _with_client(use)
    tools = {tool.name: tool for tool in found}
    assert set(tools) == {*read_only, "plan", "run_job", "cancel_job"}
    assert "run_job" in instructions
    for tool in tools.values():
        assert tool.input_schema["additionalProperties"] is False
        assert tool.description
        changes = tool.name in ("run_job", "cancel_job")
        # a search can clone the cloud map
        assert tool.annotations.read_only_hint is (
            tool.name in read_only and tool.name != "search_cloudmap"
        )
        assert bool(tool.annotations.destructive_hint) is changes
    assert "always allow" in tools["run_job"].description
    assert "auto mode" in tools["run_job"].description
    assert "until the user has approved that plan" in instructions
    assert "approve_command" in instructions and "approve_command" in tools["plan"].description
    assert "Never change the approve_jobs setting" in instructions


STEPS = MANIFEST.replace("CHANGE", "the DNS change").replace("INSTRUCTIONS", "Approve it")
DEPLOY = {"workflow": "deploy"}


def _reviewed(planned: Dict[str, Any]) -> Dict[str, Any]:
    """What run_job needs from a plan."""
    return {key: planned[key] for key in ("ensemble", "digest", "will_run")}


def _run_plan(**args: Any) -> Any:
    """Plan a job, run it and wait for it."""
    (planned,) = _call(("plan", args))
    assert isinstance(planned, dict) and planned["digest"], planned
    (job,) = _call(("run_job", {**args, **_reviewed(planned)}))
    assert isinstance(job, dict), job
    assert job["phase"] != "running" and [job] == _call(("wait_job", {"job_id": job["job"]}))
    return planned, job


def test_a_job_with_a_step(project):
    _write("ensemble/ensemble.yaml", STEPS)
    planned, job = _run_plan(**DEPLOY)
    assert [(t["instance"], t["operation"], t["reason"]) for t in planned["tasks"]] == [
        ("manual", "configure", "add"),
        ("after", "configure", "add"),
    ]
    assert job["phase"] == "waiting_for_caller"
    (step,) = job["pending_steps"]
    results = {step["step_id"]: {"outputs": {"ticket": "MARKER-TICKET"}}}
    planned, job = _run_plan(**DEPLOY, step_results=results)
    assert planned["tasks"][0]["pending_step"]["step_id"] == step["step_id"]
    assert planned["tasks"][0]["result_reported"]
    assert job["phase"] == "completed" and not job["pending_steps"]
    assert [t["status"] for t in job["finished"]] == ["ok", "ok"]
    with open(job["log"]) as log:
        assert "MARKER-TICKET" not in log.read()


def test_check(project):
    check = 'Install: {check: {implementation: Cmd, inputs: {cmd: "true"}}}'
    manifest = FAILING.replace(
        "            Standard:", f"            {check}\n            Standard:"
    )
    _write("ensemble/ensemble.yaml", manifest)
    planned, job = _run_plan(workflow="check")
    assert [(t["instance"], t["operation"]) for t in planned["tasks"]] == [("web", "check")]
    assert job["workflow"] == "check" and job["phase"] == "completed"


def test_teardown(project):
    configure = (
        "              configure:\n                implementation: Cmd\n                inputs:"
    )
    delete = configure.replace("configure:", "delete:") + '\n                  cmd: "true"\n'
    assert configure in FAILING
    manifest = FAILING.replace("exit 3", "exit 0").replace(configure, delete + configure)
    _deploy(project, manifest)
    planned, job = _run_plan(workflow="teardown")
    assert ("web", "delete") in [(t["instance"], t.get("operation")) for t in planned["tasks"]]
    assert job["workflow"] == "undeploy" and job["phase"] == "completed"
    (empty,) = _call(("plan", {"workflow": "teardown"}))
    assert empty["tasks"] == [] and empty["digest"]
    (error,) = _call(("run_job", {"workflow": "teardown", **_reviewed(empty)}))
    assert "nothing to do" in error


def test_teardown_reports_an_instance_whose_template_is_missing(project):
    delete = "              delete: {implementation: Cmd, inputs: {cmd: 'true'}}\n"
    _deploy(project, FAILING.replace("exit 3", "exit 0") + delete)
    ensemble = Path("ensemble/ensemble.yaml")
    text = ensemble.read_text()
    assert text.count("        web:\n") == 1
    _write("ensemble/ensemble.yaml", text.replace("        web:\n", "        renamed:\n"))
    (status,) = _call(("ensemble_status", {}))
    assert [(i["name"], i["status"]) for i in status["instances"]] == [("web", "ok")]
    _, job = _run_plan(**DEPLOY)
    assert "summary" not in job
    planned, job = _run_plan(workflow="teardown")
    assert planned["not_deleted"] == ["web"]
    assert job["exit_code"] == 64 and job["summary"] == {"not_deleted": ["web"]}


def test_teardown_reports_a_protected_instance(project):
    delete = "              delete: {implementation: Cmd, inputs: {cmd: 'true'}}\n"
    _deploy(project, FAILING.replace("exit 3", "exit 0") + delete)
    ensemble = Path("ensemble/ensemble.yaml")
    text = ensemble.read_text()
    template = "        web:\n"
    assert text.count(template) == 1
    _write(
        "ensemble/ensemble.yaml",
        text.replace(template, template + "          directives: [protected]\n"),
    )
    (plan,) = _call(("plan", {"workflow": "teardown"}))
    assert plan["kept"] == {"web": "protected"}


def test_bad_step_results(project):
    _deploy(project, STEPS)
    (step,) = _call(("pending_steps", {}))[0]
    wrong, unsafe, unwrapped = _call(
        ("plan", {**DEPLOY, "step_results": {step["step_id"]: {"outputs": {"other": 1}}}}),
        ("plan", {**DEPLOY, "step_results": {"../x": {"error": "no"}}}),
        ("plan", {**DEPLOY, "step_results": {step["step_id"]: {"ticket": "1"}}}),
    )
    assert "ticket" in unwrapped and "Extra inputs are not permitted" in unwrapped
    assert f"invalid --step-result:\n  step {step['step_id']}:" in wrong
    assert "step_results" in unsafe and "pattern" in unsafe
    results = {step["step_id"]: {"error": "refused", "modified": False}}
    assert _run_plan(**DEPLOY, step_results=results)[1]["phase"] == "failed"


def test_only_the_reviewed_plan_runs(project):
    _write("ensemble/ensemble.yaml", FAILING)
    (planned,) = _call(("plan", DEPLOY))
    run_args = {**DEPLOY, **_reviewed(planned)}
    _write("ensemble/ensemble.yaml", FAILING.replace("exit 3", "exit 0"))
    results = _call(
        ("run_job", run_args),
        ("run_job", {**run_args, "workflow": "teardown"}),
        ("run_job", {**run_args, "dryrun": True}),
        ("run_job", {**run_args, "digest": ""}),
        ("run_job", {**run_args, "workflow": "run"}),
        ("run_job", {**run_args, "will_run": ["configure other"]}),
        ("run_job", {**run_args, "step_results": {"abc": {"error": "no"}}}),
        ("list_jobs", {}),
    )
    assert planned["will_run"] == ["configure web"]
    for error in results[:3]:
        assert "aborting run: the plan isn't the expected one" in error
        assert error.endswith("Review it again.")
    assert "digest" in results[3] and "workflow" in results[4]
    for error in results[5:7]:
        assert "will_run or step_results aren't the ones in the plan" in error
    assert results[7] == []


def test_a_made_up_will_run_is_refused(project):
    _deploy(project, DELETABLE)
    args = {"workflow": "teardown"}
    (planned,) = _call(("plan", args))
    assert planned["will_run"] == ["delete web"]
    plan_digest = planned["digest"].partition("-")[0]
    for will_run in ([], ["check web"]):
        digest = f"{plan_digest}-{_reviewed_digest(will_run, None)}"
        reviewed = {**_reviewed(planned), "digest": digest, "will_run": will_run}
        call = ("run_job", {**args, **reviewed})
        error, jobs = _call(call, ("list_jobs", {}))
        assert "the plan isn't the expected one: its tasks are different" in error
        assert [job["workflow"] for job in jobs] == ["deploy"]


def test_unknown_arguments_are_refused(project):
    _deploy(project, DELETABLE)
    args = {"workflow": "teardown"}
    (planned,) = _call(("plan", args))
    misspelled, planned_error, jobs = _call(
        ("run_job", {**args, **_reviewed(planned), "dry_run": True}),
        ("plan", {**args, "dry_run": True}),
        ("list_jobs", {}),
    )
    assert misspelled == "run_job has no argument named dry_run"
    assert planned_error == "plan has no argument named dry_run"
    assert [job["workflow"] for job in jobs] == ["deploy"]


def test_run_job_needs_the_ensemble(project):
    _write("ensemble/ensemble.yaml", FAILING)
    (planned,) = _call(("plan", DEPLOY))
    assert planned["ensemble"] == "ensemble"
    reviewed = {**DEPLOY, **_reviewed(planned)}
    empty = {**reviewed, "ensemble": ""}
    del reviewed["ensemble"]
    for error in _call(("run_job", reviewed), ("run_job", empty)):
        assert isinstance(error, str) and "ensemble" in error


def test_a_plan_shows_an_instance_that_isnt_required(project):
    optional = FAILING.replace("tosca:Root", "tosca:Root\n          directives: [default]")
    _write("ensemble/ensemble.yaml", optional)
    all_instances, only_web = _call(("plan", DEPLOY), ("plan", {**DEPLOY, "instances": ["web"]}))
    assert all_instances["will_run"] == []
    assert only_web["will_run"] == ["configure web"]


SENSITIVE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      T:
        derived_from: tosca:Root
        properties:
          pw: {type: TYPE, metadata: {sensitive: true}}
    topology_template:
      node_templates:
        web:
          type: T
          properties: {pw: "MARKER plain word"}
          interfaces:
            Standard:
              configure:
                implementation: Cmd
                inputs: {cmd: "{{ SELF.pw | to_datetime }}"}
"""


def test_errors_keep_sensitive_values_out(project):
    _write("ensemble/ensemble.yaml", SENSITIVE.replace("TYPE", "string"))
    (planned,) = _call(("plan", DEPLOY))
    assert planned["digest"] is None and "MARKER" not in str(planned)
    (task,) = planned["tasks"]
    assert task["errors"] and all(error.isidentifier() for error in task["errors"])
    with open(planned["log"]) as log:
        assert "does not match format" in log.read()
    _write("ensemble/ensemble.yaml", SENSITIVE.replace("TYPE", "integer"))
    (error,) = _call(("plan", DEPLOY))
    assert "it can hold sensitive values" in error and "MARKER" not in error
    (log,) = re.findall(r"can read it in (.+)$", error)
    with open(log) as f:
        assert "is not an integer" in f.read()


def test_a_plan_with_errors(project):
    manifest = ENSEMBLE.replace('command: "%s"', "command: {eval: {secret: missing}}")
    assert manifest != ENSEMBLE
    _write("ensemble/ensemble.yaml", manifest)
    (planned,) = _call(("plan", DEPLOY))
    assert planned["digest"] is None
    assert planned["tasks"][0]["errors"]


def test_some_instances_and_a_dry_run(project):
    dryrun = "shell: true\n                  dryrun: --dry"
    _write("ensemble/ensemble.yaml", (ENSEMBLE % "true").replace("shell: true", dryrun))
    planned, job = _run_plan(**DEPLOY, instances=["first"], dryrun=True)
    assert {t["instance"] for t in planned["tasks"]} == {"first"}
    assert job["dryrun"] and job["phase"] == "completed"
    assert {t["instance"] for t in job["finished"]} == {"first"}


def test_a_job_outlives_its_server_and_can_be_cancelled(project):
    wait = "for i in $(seq 300); do test -e go && exit 0; sleep 0.1; done; exit 1"
    command = wait.replace("-e go", f"-e {os.path.abspath('go')}")
    _write("ensemble/ensemble.yaml", ENSEMBLE % command)
    (planned,) = _call(("plan", DEPLOY))
    (started,) = _call(("run_job", {**DEPLOY, **_reviewed(planned)}))
    assert started["phase"] == "running"
    job = {"job_id": started["job"]}
    try:
        running, locked, cancelled = _call(
            ("wait_job", {**job, "seconds": 1}),
            ("run_job", {**DEPLOY, **_reviewed(planned)}),
            ("cancel_job", job),
        )
        assert running["phase"] == "running"
        assert "already created by another process" in locked and started["job"] in locked
        assert f"Job {started['job']} will stop after its current task" in cancelled
    finally:
        _write("go", "")
        (ended,) = _call(("wait_job", {**job, "seconds": 45}))
    assert ended["phase"] == "cancelled"
    assert [t["instance"] for t in ended["finished"]] == ["first"]
    (error,) = _call(("cancel_job", job))
    assert error.endswith("isn't running, it's cancelled")


def test_a_started_job_is_named_if_waiting_for_it_fails(project):
    commands = ProjectCommands(".")
    with pytest.raises(ToolError, match="Job A1 started. Follow it with wait_job: No job A1 ran"):
        commands.wait_for_short_job("ensemble/ensemble.yaml", "A1", -1)


def test_a_job_that_waits_for_a_step(project):
    _deploy(project, STEPS)
    ensembles, status, steps, jobs, job = _call(
        ("list_ensembles", {}),
        ("ensemble_status", {}),
        ("pending_steps", {"ensemble": "ensemble"}),
        ("list_jobs", {}),
        ("job_status", {}),
    )
    assert ensembles == [
        {"path": "ensemble", "name": "ensemble", "environment": "defaults", "default": True}
    ]
    assert status["ensemble"] == "ensemble"
    assert [(i["name"], i["status"]) for i in status["instances"]] == [
        ("manual", "pending"),
        ("after", "pending"),
    ]
    (step,) = steps
    assert step["instructions"] == "Approve it"
    assert step["carried_out_by"] == "the user"
    assert step["outputs_schema"]["required"] == ["ticket"]
    assert [found["phase"] for found in jobs] == ["waiting_for_caller"]
    assert job["job"] == jobs[0]["job"]
    assert [task["instance"] for task in job["waiting"]] == ["manual", "after"]
    assert job["pending_steps"] == steps
    assert _call(("job_status", {"job_id": job["job"]})) == [job]


def test_a_failed_job_doesnt_show_output_or_vars(project):
    _deploy(project, FAILING, "--var", "password", "MARKER-VAR")
    results = _call(("job_status", {}), ("list_jobs", {}), ("ensemble_status", {}))
    assert results[0]["phase"] == "failed"
    assert [(t["instance"], t["status"]) for t in results[0]["finished"]] == [("web", "error")]
    assert "MARKER" not in json.dumps(results)


def test_only_the_projects_ensembles_can_be_used(project):
    os.makedirs("other")
    _write("other/ensemble.yaml", FAILING)
    names = ["../x", os.path.abspath("other"), "other", "--query=::web", "https://example.com/x"]
    for error in _call(*(("ensemble_status", {"ensemble": name}) for name in names)):
        assert "isn't the name of one ensemble in this project. Its ensembles: ensemble" in error


def _config(*ensembles: Dict[str, Any]) -> None:
    config = {"apiVersion": "unfurl/v1.0.0", "kind": "Project", "ensembles": ensembles}
    _write("unfurl.yaml", json.dumps(config))


def test_choosing_an_ensemble(project):
    for folder, node in ((".", "in-root"), ("ensemble", "in-ensemble"), ("prod", "in-prod")):
        os.makedirs(folder, exist_ok=True)
        _write(f"{folder}/ensemble.yaml", FAILING.replace("web:", f"{node}:"))
        run_cmd(
            project, ["deploy", "--approve", "--jobexitcode", "never", f"{folder}/ensemble.yaml"]
        )
    entries: List[Dict[str, Any]] = [
        {"file": "ensemble.yaml"},
        {"file": "ensemble/ensemble.yaml"},
        {"file": "prod/ensemble.yaml", "alias": "live", "environment": "production"},
    ]

    def chosen(*names: str) -> List[str]:
        found = _call(*(("ensemble_status", {"ensemble": name}) for name in names))
        return [",".join(i["name"] for i in status["instances"]) for status in found]

    _config(*entries)
    assert chosen(".", "ensemble", "prod", "live") == [
        "in-root",
        "in-ensemble",
        "in-prod",
        "in-prod",
    ]

    def check_default(expected: str) -> None:
        """The server and the CLI choose the same ensemble."""
        assert chosen("") == [expected]
        status = json.loads(run_cmd(project, ["status", "--output", "json", "."]).stdout)
        assert expected in [child["name"] for child in status["children"]]

    entries[2]["default"] = True
    _config(*entries)
    check_default("in-root")
    os.unlink("ensemble.yaml")
    check_default("in-prod")
    del entries[2]["default"]
    _config(*entries)
    check_default("in-ensemble")


def test_a_job_id_isnt_an_option(project):
    (error,) = _call(("job_status", {"job_id": "--help"}))
    assert error.endswith("No job --help ran in this copy of the ensemble")


def test_search_the_cloudmap(project):
    _write("cloudmap.yaml", CLOUDMAP)
    _write("unfurl.yaml", SEARCH_PROJECT.format(url=os.path.abspath("cloudmap.yaml")))
    first, two, none, bad = _call(
        ("search_cloudmap", {"kind": "repositories", "limit": 1}),
        ("search_cloudmap", {"filters": ["$key^=git://example.com/two"]}),
        ("search_cloudmap", {"text": "--output=text"}),
        ("search_cloudmap", {"text": "a"}),
    )
    assert list(first["records"]["repositories"]) == ["git://example.com/one.git"] and first["more"]
    assert list(two["records"]["repositories"]) == ["git://example.com/two.git"] and not two["more"]
    assert none == {"records": {}, "more": False}
    assert "it needs 3 letters or digits in a row" in bad


def test_ensembles_outside_the_project_arent_listed(project, tmp_path):
    _write(str(tmp_path / "ensemble.yaml"), FAILING)
    os.symlink(tmp_path, "linked")
    commands = ProjectCommands(".")
    project_config = commands._load_project()
    project_config.localConfig.ensembles += [
        {"file": "linked/ensemble.yaml"},
        {"file": str(tmp_path / "ensemble.yaml")},
        {"file": "ensemble/ensemble.yaml", "project": "elsewhere"},
    ]
    commands._load_project = lambda: project_config  # type: ignore[method-assign]
    assert [e["path"] for e in commands.ensembles().values()] == ["ensemble"]


def test_an_error_keeps_credentials_out():
    stderr = (
        "INFO Loaded MARKER\n\x1b[31m  ERROR   UNFURL Could not create job: invalid --step-result:"
        " https://user:MARKER@example.com/x\nor https://MARKER@example.com/y\x1b[0m\n"
    )
    message = _error_message(stderr, 1)
    assert (
        message.startswith("Could not create job: invalid --step-result:")
        and message.count("@example.com") == 2
    )
    assert "MARKER" not in message and "\x1b" not in message
    assert _error_message("MARKER", 3) == "unfurl exited with 3"
    shown = "Could not create job: specified instance not found:"
    logged = f"  ERROR   UNFURL {shown} //a:MARKER@b\n  INFO   UNFURL MARKER\nDone\n"
    assert _error_message(logged, 64) == f"{shown} //a:XXXXX@b"
    printed = "Error: MARKER"  # by click or by another program
    for hidden in ("Exiting with error: MARKER", "  ERROR   UNFURL MARKER", printed):
        message = _error_message(hidden, 1, "a/b c.log")
        assert "MARKER" not in message and message.endswith("can read it in a/b c.log")
        assert _error_message(hidden, 1).endswith("by running unfurl in a terminal")


def test_it_needs_a_project(tmp_path):
    with pytest.raises(UnfurlError, match="Can't find an Unfurl ensemble or project"):
        ProjectCommands(str(tmp_path))


def test_will_run_names_the_tasks_that_arent_skipped():
    tasks = [
        {"instance": "a", "operation": "configure"},
        {"instance": "b", "operation": "delete", "skipped": "no change detected"},
        {"instance": "c", "job_request": "d"},
    ]
    assert will_run_summary(tasks) == ["configure a", "d c"]
    many = [{"instance": str(i), "operation": "check"} for i in range(MAX_WILL_RUN + 5)]
    more = "more tasks"
    assert will_run_summary(many)[-2:] == [f"check {MAX_WILL_RUN - 1}", f"and 5 {more}"]
    deletes = [
        {"instance": "x", "operation": "delete"},
        {"instance": "y", "operation": "remove", "reason": "prune"},
        {"instance": "z", "plan": [{"workflow": "undeploy", "sequence": [{"operation": "wipe"}]}]},
    ]
    found = will_run_summary([*many, *deletes])
    assert found[:4] == ["delete x", "remove y", "wipe z", "check 0"]
    assert found[-1] == f"and 8 {more}"
    teardown = [{**task, "operation": "delete"} for task in many]
    assert len(will_run_summary(teardown)) == len(teardown)


def _approve_in(where: str, folder: str = ".") -> None:
    """Set approve_jobs in the project in this folder."""
    os.makedirs(folder, exist_ok=True)
    config = {
        "apiVersion": "unfurl/v1.0.0",
        "kind": "Project",
        "ensembles": [{"file": "ensemble/ensemble.yaml"}] if folder == "." else [],
        "environments": {"defaults": {"ai": {"approve_jobs": where}}},
    }
    _write(f"{folder}/unfurl.yaml", json.dumps(config))


ENSEMBLE_FILE = "ensemble/ensemble.yaml"


def test_a_job_approved_in_a_terminal(project):
    from tests.test_closed_terminal import QUESTION, Terminal
    from tests.test_job_approve import WARNING

    _write(ENSEMBLE_FILE, STEPS)
    _approve_in("terminal")
    (planned,) = _call(("plan", DEPLOY))
    assert "which wins" in planned["why_terminal"]  # the home project says "chat"
    path = os.path.realpath(ENSEMBLE_FILE)
    assert planned["approve_command"] == f"unfurl job approve {path}"
    assert planned["latest_job"] is None

    def in_terminal() -> Any:
        command = planned["approve_command"].split()[1:]
        # from another folder
        return Terminal(sys.executable, "-m", "unfurl", *command, cwd=Path(path).parent)

    terminal = in_terminal()
    assert WARNING not in terminal.read_until(QUESTION)
    terminal.answer("y")
    assert terminal.wait() == 65
    (job,) = _call(("job_status", {}))
    assert job["phase"] == "waiting_for_caller"
    (step,) = job["pending_steps"]
    results = {step["step_id"]: {"outputs": {"ticket": "T1"}}}
    (planned,) = _call(("plan", {**DEPLOY, "step_results": results}))
    assert planned["latest_job"] == job["job"]
    terminal = in_terminal()
    assert WARNING not in terminal.read_until(QUESTION) and '"T1"' in terminal.output
    terminal.answer("n")
    assert terminal.wait() == 1
    assert _call(("job_status", {}))[0]["job"] == planned["latest_job"]
    (planned,) = _call(("plan", {**DEPLOY, "step_results": results}))
    terminal = in_terminal()
    terminal.answer("y")
    assert terminal.wait() == 0
    (job,) = _call(("job_status", {}))
    assert job["phase"] == "completed" and job["job"] != planned["latest_job"]


def test_a_prompt_step_approved_in_a_terminal(project):
    from tests.test_closed_terminal import QUESTION, Terminal
    from tests.test_job_approve import WARNING

    example = Path(__file__).parent.parent / "docs/examples/configurators-9.yaml"
    _write(ENSEMBLE_FILE, example.read_text())
    _approve_in("terminal")

    def approve(planned: Dict[str, Any]) -> Any:
        command = planned["approve_command"].split()[1:]
        terminal = Terminal(sys.executable, "-m", "unfurl", *command)
        assert WARNING not in terminal.read_until(QUESTION)
        terminal.answer("y")
        return terminal

    (planned,) = _call(("plan", DEPLOY))
    assert planned["will_run"] == ["configure calculator"]
    assert approve(planned).wait() == 65
    job, waited = _call(("job_status", {}), ("wait_job", {"seconds": 1}))
    assert job == waited and job["phase"] == "waiting_for_caller"
    (step,) = job["pending_steps"]
    assert step["kind"] == "prompt" and step["carried_out_by"] == "you"
    assert "17 multiplied by 23" in step["instructions"]
    results = {step["step_id"]: {"outputs": {"product": 391}}}
    (planned,) = _call(("plan", {**DEPLOY, "step_results": results}))
    assert planned["latest_job"] == job["job"]
    terminal = approve(planned)
    assert '(configure calculator): {"outputs": {"product": 391}}\n' in terminal.output
    assert terminal.wait() == 0
    done, status = _call(("job_status", {}), ("ensemble_status", {}))
    assert done["phase"] == "completed" and done["job"] != job["job"]
    assert not done["pending_steps"] and status["status"] == "ok"
    assert "product: 391" in Path(ENSEMBLE_FILE).read_text()


def test_run_job_starts_nothing_if_jobs_are_approved_in_a_terminal(project):
    _write(ENSEMBLE_FILE, FAILING)
    _approve_in("chat")
    (planned,) = _call(("plan", DEPLOY))
    assert planned["digest"] and not {"approve_command", "latest_job"} & set(planned)
    request = _request_path(ENSEMBLE_FILE)
    assert not os.path.exists(request)

    async def use(client: Client) -> List[str]:
        _approve_in("terminal")  # the server is running
        errors = []
        for workflow in ("deploy", "teardown", "stop", "check", "discover"):
            for dryrun in (False, True):
                args = {"workflow": workflow, "dryrun": dryrun, **_reviewed(planned)}
                result = await client.call_tool("run_job", args)
                assert result.is_error
                errors.append(result.content[0].text)
        return errors

    for error in _with_client(use):
        assert "No job started" in error and "unfurl job approve /" in error
    assert _call(("list_jobs", {})) == [[]]
    assert not os.path.exists(request)


def test_a_new_plan_replaces_the_request(project):
    def ask() -> None:
        _approve_in("terminal")
        _write(ENSEMBLE_FILE, FAILING)
        assert _call(("plan", DEPLOY))[0]["approve_command"]
        assert os.stat(request).st_mode & 0o777 == 0o600

    request = _request_path(ENSEMBLE_FILE)
    ask()
    first = Path(request).read_text()
    ask()
    assert Path(request).read_text() != first
    # a plan with errors has no digest
    _write(ENSEMBLE_FILE, ENSEMBLE.replace('command: "%s"', "command: {eval: {secret: missing}}"))
    (planned,) = _call(("plan", DEPLOY))
    assert planned["digest"] is None and "approve_command" not in planned
    assert not os.path.exists(request)
    ask()
    _write(ENSEMBLE_FILE, SENSITIVE.replace("TYPE", "integer"))
    assert isinstance(_call(("plan", DEPLOY))[0], str)
    assert not os.path.exists(request)
    ask()
    _approve_in("chat")
    assert "approve_command" not in _call(("plan", DEPLOY))[0]
    assert not os.path.exists(request)


def test_a_terminal_is_the_default(project, monkeypatch):
    _write(ENSEMBLE_FILE, FAILING)
    monkeypatch.setenv("UNFURL_HOME", "")
    (planned,) = _call(("plan", DEPLOY))
    assert planned["approve_command"] and "why_terminal" not in planned
    assert "No job started" in _call(("run_job", {**DEPLOY, **_reviewed(planned)}))[0]


def test_the_chat_says_why_its_approval_doesnt_count(project, monkeypatch):
    _write(ENSEMBLE_FILE, FAILING)
    _approve_in("chat")  # in a file that git tracks
    (planned,) = _call(("plan", DEPLOY))
    assert "approve_command" not in planned  # the home project says "chat" too
    monkeypatch.setenv("UNFURL_HOME", "")
    (planned,) = _call(("plan", DEPLOY))
    why = planned["why_terminal"]
    assert planned["approve_command"] and "unfurl.yaml. It only counts in the home project" in why
    assert why in _call(("run_job", {**DEPLOY, **_reviewed(planned)}))[0]


def test_the_home_projects_terminal_wins(project, monkeypatch):
    _write(ENSEMBLE_FILE, FAILING)
    _approve_in("chat")
    _approve_in("terminal", "home")
    monkeypatch.setenv("UNFURL_HOME", os.path.abspath("home"))
    (planned,) = _call(("plan", DEPLOY))
    assert planned["approve_command"] and "which wins" in planned["why_terminal"]
    assert "No job started" in _call(("run_job", {**DEPLOY, **_reviewed(planned)}))[0]


def test_invalid_settings_stop_run_job(project):
    _write(ENSEMBLE_FILE, FAILING)
    (planned,) = _call(("plan", DEPLOY))
    config = {
        "apiVersion": "unfurl/v1.0.0",
        "kind": "Project",
        "ensembles": [{"file": ENSEMBLE_FILE}],
        "environments": {"defaults": {"ai": {"executor": ["MARKER"]}}},
    }
    _write("unfurl.yaml", json.dumps(config))
    error, jobs = _call(("run_job", {**DEPLOY, **_reviewed(planned)}), ("list_jobs", {}))
    assert "ai settings" in error and "MARKER" not in error
    assert jobs == []
    _approve_in("chat")

    async def use(client: Client) -> Any:
        _approve_in("Terminal")  # the server can't start with it
        return await client.call_tool("run_job", {**DEPLOY, **_reviewed(planned)})

    assert _with_client(use).is_error
    _approve_in("chat")
    assert _call(("list_jobs", {})) == [[]]


def test_cancel_a_job_without_the_terminal(project):
    _approve_in("terminal")
    go = os.path.abspath("go")
    _write(ENSEMBLE_FILE, ENSEMBLE % f"until test -e {go}; do sleep 0.1; done")
    command = [sys.executable, "-m", "unfurl", "deploy", "--detach", "--approve", "--output=json"]
    done = subprocess.run([*command, ENSEMBLE_FILE], capture_output=True, text=True)
    job = {"job_id": json.loads(done.stdout)["job"]}
    try:
        (cancelled,) = _call(("cancel_job", job))
        assert "will stop after its current task" in cancelled
    finally:
        _write("go", "")
        (ended,) = _call(("wait_job", {**job, "seconds": 45}))
    assert ended["phase"] == "cancelled"
