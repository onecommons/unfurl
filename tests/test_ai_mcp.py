"""``unfurl ai mcp``, with the MCP SDK's client and a real server process."""

import asyncio
import json
import os
import sys
from typing import Any, Callable, Dict, List, Tuple

import click
import pytest
from click.testing import CliRunner

from tests.test_cloudmap_search import SEARCH_PROJECT
from tests.test_steps import MANIFEST
from unfurl.testing import init_project, run_cmd

if sys.version_info < (3, 11):
    pytest.skip("the mcp package needs Python 3.11", allow_module_level=True)
pytest.importorskip("mcp")

from mcp import Client, StdioServerParameters

from unfurl.ai import cli as ai_cli
from unfurl.ai.mcp_server import ProjectCommands, _error_message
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


def _with_client(use: Callable[[Client], Any]) -> Any:
    async def run() -> Any:
        server = StdioServerParameters(
            command=sys.executable,
            args=["-m", "unfurl", "ai", "mcp", "--project", os.path.abspath(".")],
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
def project():
    runner = CliRunner()
    with runner.isolated_filesystem():
        init_project(runner)
        yield runner


def _write(path: str, contents: str) -> None:
    with open(path, "w") as f:
        f.write(contents)


def _deploy(runner: CliRunner, manifest: str, *args: str) -> None:
    _write("ensemble/ensemble.yaml", manifest)
    run_cmd(runner, ["deploy", "--approve", "--jobexitcode", "never", *args])


def test_the_tools_and_their_hints(project):
    async def use(client: Client) -> Any:
        return (await client.list_tools()).tools

    tools = {tool.name: tool for tool in _with_client(use)}
    assert set(tools) == {
        "list_ensembles",
        "ensemble_status",
        "pending_steps",
        "list_jobs",
        "job_status",
        "search_cloudmap",
    }
    for tool in tools.values():
        assert tool.description
        # a search can clone the cloud map
        assert tool.annotations.read_only_hint is (tool.name != "search_cloudmap")
    assert tools["search_cloudmap"].annotations.destructive_hint is False


def test_a_job_that_waits_for_a_step(project):
    manifest = MANIFEST.replace("CHANGE", "the DNS change").replace("INSTRUCTIONS", "Approve it")
    _deploy(project, manifest)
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
        "INFO Loaded MARKER\n\x1b[31mExiting with error: Can't clone"
        " https://user:MARKER@example.com/x\nor https://MARKER@example.com/y\x1b[0m\n"
    )
    message = _error_message(stderr, 1)
    assert message.startswith("Can't clone") and message.count("@example.com") == 2
    assert "MARKER" not in message and "\x1b" not in message
    assert _error_message("MARKER", 3) == "unfurl exited with 3"


def test_it_needs_a_project(tmp_path):
    with pytest.raises(UnfurlError, match="Can't find an Unfurl ensemble or project"):
        ProjectCommands(str(tmp_path))


def test_it_says_what_to_install(monkeypatch):
    monkeypatch.setattr(ai_cli.importlib.util, "find_spec", lambda name: None)
    with pytest.raises(click.ClickException, match=r'pip install "unfurl\[mcp\]"'):
        ai_cli.ai_mcp.callback(project=".")
