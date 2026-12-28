"""Machines that fetch their files from Unfurl Cloud, with a stand-in for its API."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from itertools import count
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, Union
from urllib.parse import parse_qs

import pytest
import yaml
from unfurl.configurators import machine_environment
from unfurl.configurators.machine_environment import MachineEnvironment
from unfurl.job import JobOptions, Runner
from unfurl.support import Status
from unfurl.util import UnfurlError
from unfurl.yamlloader import make_vault_lib_ex
from unfurl.yamlmanifest import YamlManifest

SECRET = "pa$$ word\n'\"é"
PATH = "/api/v4/projects/group%2Fdashboard/oc/machine_environments/production.app"

MAIN = """
variable "user_data" {}
variable "size" {}
variable "enrollment_token" {
  default = ""
  sensitive = true
}
resource "terraform_data" "user_data" {
  input = sha256(var.user_data)
}
resource "terraform_data" "machine" {
  input            = replace(var.user_data, "@@TOKEN@@", nonsensitive(var.enrollment_token))
  triggers_replace = var.size
  lifecycle {
    ignore_changes       = [input]
    replace_triggered_by = [terraform_data.user_data]
  }
}
output "user_data" {
  value = terraform_data.machine.output
}
"""


class Server(HTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.requests: List[Tuple[str, str]] = []
        self.content: Optional[str] = None
        self.answer: Optional[str] = None
        self.tokens = 0
        self.enrolled_at: Optional[str] = None
        # what to answer the next GETs with: a status, or a time that a machine enrolled
        self.polls: List[Union[int, str, None]] = []
        self.enrolls_after: Optional[Path] = None  # a machine enrolls when this exists
        self.status = 200


class Handler(BaseHTTPRequestHandler):
    server: Server

    def _handle(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        self.server.requests.append((self.command, self.path))
        answer: Dict[str, Any] = {}
        status = self.server.status
        if self.headers["PRIVATE-TOKEN"] != "access-token":
            status = 401
        elif self.command == "PUT":
            self.server.content = parse_qs(body)["content"][0]
        elif self.command == "POST":
            self.server.tokens += 1
            answer = {"token": f"token-{self.server.tokens}"}
        elif self.command == "GET":
            poll = self.server.polls.pop(0) if self.server.polls else self.server.enrolled_at
            if isinstance(poll, int):
                status = poll
            else:
                self.server.enrolled_at = poll
            path = self.server.enrolls_after
            if path and path.exists():
                self.server.enrolled_at = "t1"
            answer = {"enrolled_at": self.server.enrolled_at}
        if not status:
            return  # drop the connection
        self.send_response(status)
        if status == 302:
            self.send_header("Location", "/elsewhere")
        self.end_headers()
        text = json.dumps(answer) if self.server.answer is None else self.server.answer
        self.wfile.write(text.encode())

    do_PUT = do_POST = do_DELETE = do_GET = _handle

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def server() -> Iterator[Server]:
    server = Server()
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    yield server
    server.shutdown()
    thread.join()
    server.server_close()


def _ensemble(server: Server, class_name: str) -> str:
    environment = {
        "api_url": f"http://127.0.0.1:{server.server_port}/api/v4",
        "project": "group/dashboard",
        "access_token": {"eval": {"sensitive": {"get_env": "TEST_TOKEN"}}},
        "name": "production.app",
        "content": {"eval": {"sensitive": {"get_env": "TEST_CONTENT"}}},
    }
    tfvars = {"user_data": {"get_env": "TEST_USER_DATA"}, "size": {"get_env": "TEST_SIZE"}}
    result = {"attributes": {"user_data": "{{ outputs.user_data }}"}}

    def operation(**inputs: Any) -> Dict[str, Any]:
        implementation = {"className": f"unfurl.configurators.machine_environment.{class_name}"}
        inputs["machine_environment"] = environment
        return {"implementation": implementation, "inputs": inputs}

    if class_name == "PublishMachineEnvironment":
        interfaces = {"Standard": {"operations": {"configure": operation()}}}
    else:
        terraform = {"main": MAIN, "tfvars": tfvars}
        standard = {
            "configure": operation(resultTemplate=result, **terraform),
            "delete": operation(**terraform),
        }
        interfaces = {
            "Install": {"operations": {"check": operation(**terraform)}},
            "Standard": {"operations": standard},
        }
    machine = {"type": "tosca:Root", "interfaces": interfaces}
    topology = {"node_templates": {"machine": machine}}
    return yaml.safe_dump({
        "apiVersion": "unfurl/v1.0.0",
        "kind": "Ensemble",
        "spec": {"service_template": {"topology_template": topology}},
    })


@pytest.fixture
def class_name() -> str:
    return "MachineTerraformConfigurator"


@pytest.fixture
def run(
    server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, class_name: str
) -> Callable[..., Any]:
    """Run a job, and return it with the machine's user data afterwards."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TEST_TOKEN", "access-token")
    monkeypatch.setenv("TEST_CONTENT", SECRET)
    (tmp_path / "ensemble.yaml").write_text(_ensemble(server, class_name))

    start_times = count(1)

    def _run(size: str = "s", body: str = "A", **options: Any) -> Tuple[Any, Any]:
        monkeypatch.setenv("TEST_SIZE", size)
        monkeypatch.setenv("TEST_USER_DATA", f"{body} @@TOKEN@@")
        server.requests.clear()
        vault = make_vault_lib_ex([("default", "password")])
        manifest = YamlManifest(path=str(tmp_path / "ensemble.yaml"), vault=vault)
        job = Runner(manifest).run(JobOptions(startTime=next(start_times), out=None, **options))
        machine = job.rootResource.find_resource("machine")
        return job, machine and machine.attributes.get("user_data")

    return _run


def _saved(folder: Path) -> str:
    # the manifest cache has decrypted secrets, and only its owner can read it
    return "".join(
        path.read_text(errors="ignore")
        for path in folder.rglob("*")
        if path.is_file() and path.name != "ensemble.yaml.pkl"
    )


def _machine(job: Any) -> Any:
    return job.rootResource.find_resource("machine")


def _errors(job: Any) -> List[Any]:
    return [error for task in job.workDone.values() for error in task._errors]


PUBLISHED = [("PUT", PATH), ("POST", PATH + "/enrollment_token")]


def test_only_a_new_machine_gets_a_new_token(
    server: Server, run: Callable[..., Any], tmp_path: Path
) -> None:
    job, user_data = run()
    assert job.status == Status.ok, job.json_summary()
    assert user_data == "A token-1"
    assert server.requests == PUBLISHED
    assert server.content == SECRET

    assert run(force=True)[1] == "A token-1"
    assert server.tokens == 2

    assert run(force=True, body="B")[1] == "B token-3"
    assert run(force=True, body="B", size="m")[1] == "B token-4"

    saved = _saved(tmp_path)
    assert "token-4" in saved  # so this does search the machine's user data
    assert "access-token" not in saved
    assert "$$ word" not in saved

    job, _ = run(workflow="undeploy")
    assert _machine(job).status == Status.absent, job.json_summary()
    assert not _errors(job)
    assert server.requests == [("DELETE", PATH)]


def test_dry_run_changes_nothing(server: Server, run: Callable[..., Any]) -> None:
    assert run(dryrun=True)[0].status == Status.ok
    assert server.requests == []

    run()
    assert run(workflow="undeploy", dryrun=True)[0].status == Status.ok
    assert server.requests == []


def test_check_changes_nothing(server: Server, run: Callable[..., Any]) -> None:
    # the check finds no machine, and its plan has no token
    assert run(check=True)[1] == "A token-1"
    assert server.requests == PUBLISHED

    assert run(workflow="check")[0].status == Status.ok
    assert server.requests == []


@pytest.mark.parametrize("status", [403, 302])
def test_creates_no_machine_without_a_token(
    server: Server, run: Callable[..., Any], status: int
) -> None:
    server.status = status
    job, user_data = run()

    assert job.status == Status.error
    assert not user_data
    assert f"failed: {status}" in str(_errors(job)[0])
    assert server.requests == [("PUT", PATH)]


@pytest.mark.parametrize("problem", ["error", "dropped", "no access token", "bad access token"])
def test_teardown_works_without_unfurl_cloud(
    server: Server,
    run: Callable[..., Any],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    run()
    if problem == "error":
        server.status = 500
    elif problem == "dropped":
        server.status = 0
    elif problem == "no access token":
        monkeypatch.setenv("TEST_TOKEN", "")
    else:
        monkeypatch.setenv("TEST_TOKEN", "access\n-token")

    job, _ = run(workflow="undeploy")
    assert _machine(job).status == Status.absent, job.json_summary()
    assert not _errors(job)
    warning = "Delete this machine environment yourself"
    warnings = [m for m in caplog.messages if warning in m]
    assert len(warnings) == 1 and "-token" not in warnings[0]


@pytest.mark.parametrize(
    "variable, requests", [("TEST_CONTENT", [("DELETE", PATH)]), ("TEST_TOKEN", [])]
)
def test_teardown_if_a_setting_cant_be_evaluated(
    server: Server,
    run: Callable[..., Any],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    variable: str,
    requests: List[Tuple[str, str]],
) -> None:
    run()
    ensemble = tmp_path / "ensemble.yaml"
    text = ensemble.read_text()
    assert f"get_env: {variable}" in text
    ensemble.write_text(
        text.replace(f"get_env: {variable}", "abspath: {eval: {no_such_function: 1}}")
    )

    job, _ = run(workflow="undeploy")
    assert _machine(job).status == Status.absent, job.json_summary()
    assert not _errors(job)
    assert server.requests == requests
    assert ("Delete this machine environment yourself" in caplog.text) == (not requests)


@pytest.mark.parametrize("class_name", ["PublishMachineEnvironment"])
def test_publish_only(
    server: Server, run: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert run(dryrun=True)[0].status == Status.ok
    assert server.requests == []

    assert run()[0].status == Status.ok
    assert server.requests == [("PUT", PATH)]
    assert server.content == SECRET

    run()
    assert server.requests == []

    # only the content changed
    monkeypatch.setenv("TEST_CONTENT", "changed")
    assert run()[0].status == Status.ok
    assert server.requests == [("PUT", PATH)]
    assert server.content == "changed"

    run()
    assert server.requests == []
    assert "$$ word" not in _saved(tmp_path)


@pytest.mark.parametrize("class_name", ["PublishMachineEnvironment"])
def test_warns_if_it_cant_compare_the_content(
    run: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    run()
    run()
    assert "vault password" not in caplog.text

    monkeypatch.setattr(YamlManifest, "digest_secrets", lambda *args: None)
    run()
    assert len([m for m in caplog.messages if "vault password" in m]) == 1


@pytest.fixture
def environment(server: Server) -> MachineEnvironment:
    api_url = f"http://127.0.0.1:{server.server_port}/api/v4"
    return MachineEnvironment({
        "api_url": api_url, "project": 1, "access_token": "access-token", "name": "a"
    })


def test_a_redirect_gets_no_access_token(server: Server, environment: MachineEnvironment) -> None:
    server.status = 302
    with pytest.raises(UnfurlError, match="failed: 302"):
        environment.create_enrollment_token()
    assert [method for method, _ in server.requests] == ["POST"]


def test_an_access_token_isnt_in_an_error(server: Server) -> None:
    api_url = f"http://127.0.0.1:{server.server_port}/api/v4"
    spec = {"api_url": api_url, "project": 1, "name": "a", "content": "a"}
    # from a file that ends in a newline
    MachineEnvironment({**spec, "access_token": "access-token\n"}).publish()

    with pytest.raises(UnfurlError) as error:
        MachineEnvironment({**spec, "access_token": "access\n-token"}).publish()
    assert "-token" not in str(error.value)


@pytest.mark.parametrize("answer", ["", "<html>", "[]", "{}"])
def test_an_answer_without_a_token(
    server: Server, environment: MachineEnvironment, answer: str
) -> None:
    server.answer = answer
    with pytest.raises(UnfurlError, match="didn't return a token"):
        environment.create_enrollment_token()
    with pytest.raises(UnfurlError, match="missing content"):
        environment.publish()


@pytest.mark.parametrize(
    "api_url, allowed",
    [
        ("https://example.com/api/v4", True),
        ("http://gdk.test:3000/api/v4", True),
        ("http://[::1]:3000/api/v4", True),
        ("http://example.com/api/v4", False),
        ("http://localhost@example.com/api/v4", False),
        ("http://localhost.example.com/api/v4", False),
        ("example.com/api/v4", False),
    ],
)
def test_sends_secrets_only_with_https(api_url: str, allowed: bool) -> None:
    spec = {"api_url": api_url, "project": 1, "access_token": "access-token", "name": "a"}
    if allowed:
        MachineEnvironment(spec)
    else:
        with pytest.raises(UnfurlError, match="must start with https"):
            MachineEnvironment(spec)


def test_missing_settings() -> None:
    with pytest.raises(UnfurlError, match="missing project, name"):
        MachineEnvironment({"api_url": "http://127.0.0.1", "access_token": "a"})


WAITED = [("GET", PATH)]


@pytest.fixture
def deploy(
    server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Any]:
    """Run a job with a host that waits for a machine, and an instance that doesn't need it."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TEST_TOKEN", "access-token")
    monkeypatch.setattr(machine_environment, "POLL_INTERVAL", 0.05)
    environment = {
        "api_url": f"http://127.0.0.1:{server.server_port}/api/v4",
        "project": "group/dashboard",
        "access_token": {"eval": {"sensitive": {"get_env": "TEST_TOKEN"}}},
        "name": "production.app",
        # the wait doesn't need it
        "content": {"eval": {"abspath": {"eval": {"no_such_function": 1}}}},
    }
    inputs = {
        "machine_environment": environment,
        "machine_id": {"get_env": "TEST_ID"},
        "enroll_timeout": {"get_env": "TEST_TIMEOUT"},
    }
    waiting = {
        "implementation": {
            "className": "unfurl.configurators.machine_environment.WaitForMachine"
        },
        "inputs": inputs,
    }
    touch = {
        "implementation": {"className": "unfurl.configurators.shell.ShellConfigurator"},
        "inputs": {"command": f"touch {tmp_path / 'other-ran'}"},
    }
    operations = {"configure": waiting, "delete": waiting}
    templates = {
        "host": {"type": "tosca:Root", "interfaces": {
            "Install": {"operations": {"check": waiting}},
            "Standard": {"operations": operations},
        }},
        "other": {
            "type": "tosca:Root",
            "interfaces": {"Standard": {"operations": {"configure": touch}}},
        },
    }
    (tmp_path / "ensemble.yaml").write_text(yaml.safe_dump({
        "apiVersion": "unfurl/v1.0.0",
        "kind": "Ensemble",
        "spec": {"service_template": {"topology_template": {"node_templates": templates}}},
    }))
    start_times = count(1)

    def _deploy(machine_id: str = "a", wait: str = "5", **options: Any) -> Any:
        monkeypatch.setenv("TEST_ID", machine_id)
        monkeypatch.setenv("TEST_TIMEOUT", wait)
        server.requests.clear()
        vault = make_vault_lib_ex([("default", "password")])
        manifest = YamlManifest(path=str(tmp_path / "ensemble.yaml"), vault=vault)
        options = {"startTime": next(start_times), "out": None, **options}
        return Runner(manifest).run(JobOptions(**options))

    return _deploy


def _host(job: Any) -> Any:
    return job.rootResource.find_resource("host")


def test_waits_until_a_machine_enrolls(server: Server, deploy: Callable[..., Any]) -> None:
    server.polls = [None, 503, 429, 0, "t1"]
    job = deploy()
    assert job.status == Status.ok, job.json_summary()
    assert server.requests == WAITED * 5
    # nothing changed
    deploy()
    assert not server.requests

    # a new machine: "t1" is when the old one enrolled
    server.polls = ["t1", "t1", "t2"]
    assert deploy("b").status == Status.ok
    assert server.requests == WAITED * 3

    # the same machine doesn't enroll again
    assert deploy("b", force=True).status == Status.ok
    assert server.requests == WAITED


def test_other_tasks_run_during_the_wait(
    server: Server, deploy: Callable[..., Any], tmp_path: Path
) -> None:
    server.enrolls_after = tmp_path / "other-ran"
    job = deploy()
    assert job.status == Status.ok, job.json_summary()
    assert server.requests == WAITED * 2


def test_fails_if_no_machine_enrolls(server: Server, deploy: Callable[..., Any]) -> None:
    job = deploy(wait="0.2")
    assert _host(job).status == Status.error
    assert job.rootResource.find_resource("other").status == Status.ok
    assert len(server.requests) > 1
    assert "no machine enrolled within 0.2 seconds" in str(_errors(job)[0])

    # the next job waits again
    server.polls = [None, "t1"]
    job = deploy()
    assert _host(job).status == Status.ok, job.json_summary()
    assert server.requests == WAITED * 2


def test_a_timeout_says_why_the_last_request_failed(
    server: Server, deploy: Callable[..., Any]
) -> None:
    server.polls = [500] * 1000
    assert "failed: 500" in str(_errors(deploy(wait="0.2"))[0])


@pytest.mark.parametrize("status", [302, 401, 403, 404])
def test_stops_waiting_if_it_cant_succeed(
    server: Server, deploy: Callable[..., Any], status: int
) -> None:
    server.polls = [status]
    assert _host(deploy()).status == Status.error
    assert server.requests == WAITED


def test_the_jobs_time_limit_stops_the_wait(
    server: Server, deploy: Callable[..., Any]
) -> None:
    job = deploy(wait="60", timeout=0.5)
    assert _host(job).status == Status.error
    assert "job timeout" in str(_errors(job)[0])


def test_when_not_to_wait(server: Server, deploy: Callable[..., Any]) -> None:
    assert deploy(dryrun=True).status == Status.ok
    for off in ("", "0"):
        job = deploy(wait=off, force=True)
        assert job.status == Status.ok, job.json_summary()
        assert {task.target.name for task in job.workDone.values()} == {"other"}
    assert not server.requests

    # turned on later
    server.polls = ["t1"]
    assert deploy().status == Status.ok
    assert server.requests == WAITED

    deploy(workflow="check")
    assert not server.requests
    assert deploy(workflow="undeploy").status != Status.error
    assert not server.requests
