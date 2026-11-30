import json
import os
import sys

import pytest

from unfurl.configurators.templates.prompt import DEFAULT_PROVIDERS
from unfurl.job import JobOptions, Runner
from unfurl.util import which
from unfurl.yamlmanifest import YamlManifest


ENSEMBLE_PROMPT = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: configurators/templates/prompt.py
    topology_template:
      node_templates:
        test_node:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              operations:
                create:
                  implementation:
                    primary:
                      type: unfurl.artifacts.PromptArtifact
                      file: prompt
                      properties:
                        provider: missing test
                        providers:
                          test: "{{ [__python_executable, '-c', 'import sys; print(sys.stdin.read())'] }}"
                        prompt: '{"answer": 42}'
                        preamble: ""  # the test provider echoes its input
"""


ENSEMBLE_PROMPT_MODEL_FLAGS = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: configurators/templates/prompt.py
    topology_template:
      node_templates:
        test_node:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              operations:
                create:
                  implementation:
                    primary:
                      type: unfurl.artifacts.PromptArtifact
                      file: prompt
                      properties:
                        provider: missing test
                        providers:
                          test: >-
                            {{ [__python_executable, '-c', 'import json, sys; print(json.dumps({"cmd": sys.argv[1:]}))'] + (['--model', implementation.model] if implementation.model else []) + ((implementation.extra_flags or []) | list) }}
                        prompt: ignored
                        model: test-model
                        extra_flags:
                          - --flag
                          - value
"""


def _run(ensemble: str, **options):
    runner = Runner(YamlManifest(ensemble))
    job = runner.run(
        JobOptions(instance="test_node", startTime=1, skip_save=True, **options)
    )
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    return job


def test_prompt_artifact_json_outputs_with_real_job():
    job = _run(ENSEMBLE_PROMPT)
    assert job.status.name == "ok"
    task = list(job.workDone.values())[0]
    assert task.outputs == {"answer": 42}


def test_prompt_artifact_provider_template_gets_arguments_with_real_job():
    job = _run(ENSEMBLE_PROMPT_MODEL_FLAGS)
    assert job.status.name == "ok"
    task = list(job.workDone.values())[0]
    assert task.outputs == {"cmd": ["--model", "test-model", "--flag", "value"]}


def test_prompt_artifact_background_with_real_job():
    ensemble = ENSEMBLE_PROMPT + (
        "                  inputs:\n                    background: true\n"
    )
    job = _run(ensemble)
    assert job.status.name == "ok"
    task = list(job.workDone.values())[0]
    assert task.outputs == {"answer": 42}


# A self-contained example: the prompt needs no tools, and the operation
# declares a typed output that maps to an attribute.
ENSEMBLE_MULTIPLY = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: configurators/templates/prompt.py
    node_types:
      test.Calculator:
        derived_from: tosca.nodes.Root
        properties:
          a:
            type: integer
          b:
            type: integer
        attributes:
          product:
            type: integer
            required: false
        interfaces:
          Standard:
            operations:
              configure:
                implementation:
                  primary:
                    type: unfurl.artifacts.PromptArtifact
                    file: prompt
                    properties:
                      provider: PROVIDER
                      prompt: >-
                        What is {{ SELF.a }} multiplied by {{ SELF.b }}?
                        Return it as the integer output product.

                        PROMPT_EXTRA
                outputs:
                  product:
                    type: integer
                    mapping: [SELF, product]
    topology_template:
      node_templates:
        test_node:
          type: test.Calculator
          properties:
            a: 17
            b: 23
"""

MOCK_CLAUDE = """\
import json, os, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
log = reply = None
for line in prompt.splitlines():
    if line.startswith("LOG: "):
        log = line[len("LOG: "):].strip()
    elif line.startswith("REPLY: "):
        reply = line[len("REPLY: "):]
if log:
    with open(log, "w") as f:
        schema = None
        if "--output-schema" in args:  # codex
            with open(args[args.index("--output-schema") + 1]) as s:
                schema = json.load(s)
        json.dump(
            {
                "args": args,
                "stdin": prompt,
                "schema_file": schema,
                "max_access": os.environ.get("UNFURL_PROMPT_MAX_ACCESS"),
            },
            f,
        )
if "--output-last-message" in args:  # codex
    with open(args[args.index("--output-last-message") + 1], "w") as f:
        f.write(reply or "")
else:
    sys.stdout.write(reply or "")
"""


@pytest.fixture
def mock_claude(tmp_path, monkeypatch):
    """Put a fake ``claude`` on PATH that writes the reply given in its prompt."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("claude", "codex"):
        script = bin_dir / name
        script.write_text(f"#!{sys.executable}\n{MOCK_CLAUDE}")
        script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return tmp_path


def _multiply(provider: str, extra: str = "", properties: str = "") -> str:
    # each line of extra is indented to stay inside the prompt's folded scalar
    extra = "\n\n                        ".join(extra.splitlines())
    if properties:
        provider += "\n                      " + properties
    return ENSEMBLE_MULTIPLY.replace("PROVIDER", provider).replace(
        "PROMPT_EXTRA", extra
    )


def _envelope(**fields) -> str:
    envelope = {"type": "result", "subtype": "success", "is_error": False, "result": ""}
    envelope.update(fields)
    return json.dumps(envelope)


def _mock_ensemble(log, reply: str) -> str:
    return _multiply("claude", f"LOG: {log}\nREPLY: {reply}")


def _task(job):
    return list(job.workDone.values())[0]


def test_mock_provider_maps_structured_output(mock_claude):
    log = mock_claude / "call.json"
    job = _run(_mock_ensemble(log, _envelope(structured_output={"product": 391})))

    assert job.status.name == "ok"
    assert _task(job).outputs == {"product": 391}
    node = job.rootResource.find_resource("test_node")
    assert node.attributes["product"] == 391

    call = json.loads(log.read_text())
    schema = json.loads(call["args"][call["args"].index("--json-schema") + 1])
    outputs = {
        "type": "object",
        "properties": {"product": {"type": "integer"}},
        "required": ["product"],
        "additionalProperties": False,
    }
    # the agent may answer with its outputs, or with an error instead
    assert schema == {
        "type": "object",
        "properties": {
            "outputs": {"anyOf": [outputs, {"type": "null"}]},
            "error": {"type": ["string", "null"]},
        },
        "required": ["outputs", "error"],
        "additionalProperties": False,
    }
    assert "What is 17 multiplied by 23?" in call["stdin"]
    assert call["stdin"].startswith("You are running as an automated step of an Unfurl job")
    # the default access is none
    args = call["args"]
    assert args[args.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in args
    assert json.dumps(schema) in call["stdin"]


@pytest.mark.parametrize(
    "reply",
    [
        _envelope(result='{"product": 391}'),
        # agy's shape: status and response instead of subtype and result
        json.dumps({"status": "SUCCESS", "response": '{"product": 391}\n'}),
    ],
    ids=["claude", "agy"],
)
def test_mock_provider_result_string(mock_claude, reply):
    # without structured_output, the result string must hold the outputs object
    job = _run(_mock_ensemble(mock_claude / "call.json", reply))
    assert job.status.name == "ok"
    assert _task(job).outputs == {"product": 391}


@pytest.mark.parametrize(
    "reply",
    [
        _envelope(structured_output={}),  # missing the required output
        _envelope(structured_output={"product": "three hundred"}),  # wrong type
        _envelope(is_error=True, subtype="error_during_execution", result="failed"),
        json.dumps({"status": "ERROR", "structured_output": {"product": 391}}),
        _envelope(result="The product is 391."),  # prose, not JSON
        _envelope(result='A tool returned {"product": 391}, so that is the answer.'),
        "Created the product 391",  # not an envelope
        "",
    ],
    ids=[
        "missing",
        "wrong-type",
        "provider-error",
        "agy-error",
        "prose-result",
        "json-inside-prose",
        "not-json",
        "empty",
    ],
)
def test_mock_provider_bad_reply_fails_the_task(mock_claude, reply):
    job = _run(_mock_ensemble(mock_claude / "call.json", reply))
    assert job.status.name != "ok"
    assert _task(job).result.success is False
    node = job.rootResource.find_resource("test_node")
    assert node.attributes.get("product") is None


def test_mock_codex_reads_last_message(mock_claude):
    log = mock_claude / "call.json"
    ensemble = _multiply("codex", f'LOG: {log}\nREPLY: {{"product": 391}}')
    job = _run(ensemble)

    assert job.status.name == "ok"
    assert _task(job).outputs == {"product": 391}
    call = json.loads(log.read_text())
    assert call["schema_file"]["required"] == ["outputs", "error"]
    assert call["args"][-1] == "-"


def test_outputs_jsonschema_maps_types_and_constraints():
    from toscaparser.properties import Property
    from unfurl.configurators.prompt_outputs import outputs_jsonschema

    defs = {
        name: Property(name, None, schema)
        for name, schema in dict(
            size=dict(
                type="string",
                description="the size",
                constraints=[dict(valid_values=["small", "large"])],
            ),
            count=dict(type="integer", constraints=[dict(in_range=[1, 10])]),
            tags=dict(type="list", entry_schema=dict(type="string")),
            note=dict(type="string", required=False),
        ).items()
    }
    assert outputs_jsonschema(defs) == {
        "type": "object",
        "properties": {
            "size": {
                "type": "string",
                "enum": ["small", "large"],
                "description": "the size",
            },
            "count": {"type": "integer", "minimum": 1, "maximum": 10},
            "tags": {"type": "array", "items": {"type": "string"}},
            "note": {"type": "string"},
        },
        "required": ["size", "count", "tags"],
        "additionalProperties": False,
    }
    assert outputs_jsonschema({}) is None


@pytest.mark.parametrize(
    "provider,access,allowed_tools,max_access,flags,warned",
    [
        ("claude", "none", None, None, ["--tools", "", "--strict-mcp-config"], False),
        (
            "claude",
            "read",
            ["Bash(glab api *)"],
            None,
            [
                "--tools",
                "Read,Grep,Glob,Bash",
                "--strict-mcp-config",
                "--allowedTools",
                "Bash(glab api *)",
            ],
            False,
        ),
        ("claude", "write", None, None, ["--permission-mode", "acceptEdits"], False),
        (
            "claude",
            "full",
            None,
            "read",
            ["--tools", "Read,Grep,Glob", "--strict-mcp-config"],
            True,
        ),
        ("codex", "none", None, None, ["--sandbox", "read-only"], True),
        ("codex", "write", None, None, ["--sandbox", "workspace-write"], False),
        ("codex", "read", ["Bash(glab api *)"], None, ["--sandbox", "read-only"], True),
        ("agy", "read", None, None, ["--mode", "plan"], False),
        ("agy", "write", None, None, ["--mode", "accept-edits", "--sandbox"], False),
        ("agy", "full", None, None, ["--dangerously-skip-permissions"], False),
        ("custom", "full", None, None, [], False),
    ],
)
def test_access_flags(provider, access, allowed_tools, max_access, flags, warned):
    from unfurl.configurators.prompt_outputs import access_flags

    got_flags, warnings = access_flags(provider, access, allowed_tools, max_access)
    assert got_flags == flags
    assert bool(warnings) == warned


def test_access_flags_rejects_an_unknown_level():
    from unfurl.configurators.prompt_outputs import access_flags

    with pytest.raises(ValueError):
        access_flags("claude", "read", None, "everything")


def test_environment_caps_access(mock_claude, monkeypatch):
    monkeypatch.setenv("UNFURL_PROMPT_MAX_ACCESS", "none")
    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"product": 391})
    job = _run(_multiply("claude", f"LOG: {log}\nREPLY: {reply}", "access: full"))
    assert job.status.name == "ok"
    args = json.loads(log.read_text())["args"]
    assert "--dangerously-skip-permissions" not in args
    assert args[args.index("--tools") + 1] == ""


def test_mock_codex_access_flags(mock_claude):
    log = mock_claude / "call.json"
    ensemble = _multiply(
        "codex",
        f'LOG: {log}\nREPLY: {{"product": 391}}',
        'access: write\n                      allowed_tools: ["Bash(glab *)"]',
    )
    job = _run(ensemble)
    # codex can't enforce allowed_tools, so it warns and runs with the access level
    assert job.status.name == "ok"
    args = json.loads(log.read_text())["args"]
    assert args[args.index("--sandbox") + 1] == "workspace-write"
    assert args[-1] == "-"


def test_missing_provider_fails_the_task():
    job = _run(_multiply("no-such-provider"))
    assert job.status.name != "ok"


def test_dryrun_runs_no_prompt(mock_claude):
    log = mock_claude / "call.json"
    _run(
        _mock_ensemble(log, _envelope(structured_output={"product": 391})), dryrun=True
    )
    assert not log.exists()


@pytest.mark.parametrize("provider", list(DEFAULT_PROVIDERS))
def test_real_provider(provider):
    if not which(provider):
        pytest.skip(f"{provider} isn't installed")
    job = _run(_multiply(provider))
    assert job.status.name == "ok", job.workDone and _task(job).result
    assert _task(job).outputs == {"product": 391}


# caller mode: the prompt becomes a pending step instead of running an agent CLI


def _caller(ensemble: str, **options):
    return _run(ensemble, prompt_executor="caller", **options)


def test_caller_mode_hands_out_the_prompt_as_a_step():
    # no provider is installed, and none is needed
    job = _caller(_multiply("no-such-provider"))
    assert job.status.name == "pending"
    (step,) = job.json_summary()["pending_steps"]
    assert step["target"] == "test_node" and step["operation"] == "configure"
    assert step["kind"] == "prompt"
    assert step["instructions"].startswith("What is 17 multiplied by 23?")
    assert step["outputs_schema"]["properties"] == {"product": {"type": "integer"}}
    # a rerun without caller mode runs the prompt instead, so the hint says to keep it
    assert "Keep --prompt-executor caller" in job.print_summary_table()

    # the same prompt is the same step on every run
    job = _caller(_multiply("no-such-provider"))
    assert job.json_summary()["pending_steps"][0]["step_id"] == step["step_id"]


def test_caller_mode_dry_run_hands_out_no_step():
    job = _caller(_multiply("no-such-provider"), dryrun=True)
    assert "pending_steps" not in job.json_summary()


def _with_secret(ensemble: str) -> str:
    """Add a sensitive property "secret" (hunter2) to the multiply example."""
    return ensemble.replace(
        "          b:\n            type: integer\n",
        "          b:\n            type: integer\n"
        "          secret:\n            type: string\n"
        "            metadata:\n              sensitive: true\n",
    ).replace("            b: 23\n", "            b: 23\n            secret: hunter2\n")


def test_caller_mode_refuses_a_prompt_with_a_sensitive_value():
    ensemble = _with_secret(
        _multiply("no-such-provider", "Use password {{ SELF.secret }}.")
    )
    job = _caller(ensemble)
    summary = job.json_summary()
    assert _task(job).local_status.name == "error"
    assert "pending_steps" not in summary
    assert "hunter2" not in json.dumps(summary)
    assert not job.rootResource.find_resource("test_node").pending_steps


MOCK_AGENT = """\
import json, sys
sys.stdin.read()
print(json.dumps({"product": 391}))
"""


def _mock_agent_project(runner, tmp_path):
    from unfurl.testing import init_project

    script = tmp_path / "mock_agent.py"
    script.write_text(MOCK_AGENT)
    providers = f"providers: {{mock: \"{{{{ [__python_executable, '{script}'] }}}}\"}}"
    init_project(runner)
    with open("ensemble/ensemble.yaml", "w") as f:
        f.write(_multiply("mock", properties=providers))


def test_caller_mode_loop(tmp_path):
    from click.testing import CliRunner

    from unfurl.testing import run_job_cmd

    runner = CliRunner()
    with runner.isolated_filesystem():
        _mock_agent_project(runner, tmp_path)
        caller = ["--prompt-executor", "caller", "deploy", "--approve"]
        result, job, summary = run_job_cmd(runner, caller, 1)
        (step,) = summary["pending_steps"]

        value = json.dumps({"outputs": {"product": 391}})
        result, job, summary = run_job_cmd(
            runner, caller + ["--step-result", f"{step['step_id']}={value}"], 2
        )
        assert job.status.name == "ok"
        assert job.rootResource.find_resource("test_node").attributes["product"] == 391

        # a later deploy in agent mode checks for changes but doesn't run the prompt again
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 3)
        assert summary["job"]["ok"] == 0 and summary["job"]["changed"] == 0
        assert all(t["status"] is None for t in summary["tasks"])  # skipped


def test_agent_mode_completes_a_pending_prompt_step(tmp_path):
    from click.testing import CliRunner

    from unfurl.testing import run_cmd, run_job_cmd

    runner = CliRunner()
    with runner.isolated_filesystem():
        _mock_agent_project(runner, tmp_path)
        run_job_cmd(runner, ["--prompt-executor", "caller", "deploy", "--approve"], 1)
        # rerun in agent mode: the mock provider answers instead
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 2)
        assert job.status.name == "ok"
        node = job.rootResource.find_resource("test_node")
        assert node.attributes["product"] == 391
        assert not node.pending_steps
        assert "No steps are waiting" in run_cmd(runner, ["steps"]).output


def test_agent_mode_reruns_a_prompt_operation(tmp_path):
    # a rerun reloads the artifact from the ensemble's status
    from click.testing import CliRunner

    from unfurl.testing import run_job_cmd

    runner = CliRunner()
    with runner.isolated_filesystem():
        _mock_agent_project(runner, tmp_path)
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 1)
        assert job.status.name == "ok"
        result, job, summary = run_job_cmd(
            runner, ["deploy", "--approve", "--force"], 2
        )
        assert job.status.name == "ok", summary
        assert job.rootResource.find_resource("test_node").attributes["product"] == 391


def test_the_environment_selects_caller_mode(tmp_path):
    from click.testing import CliRunner

    from unfurl.testing import run_job_cmd

    runner = CliRunner()
    with runner.isolated_filesystem():
        _mock_agent_project(runner, tmp_path)
        result, job, summary = run_job_cmd(
            runner,
            ["deploy", "--approve"],
            1,
            env=dict(UNFURL_HOME="", UNFURL_PROMPT_EXECUTOR="caller"),
        )
        assert job.status.name == "pending"
        assert len(summary["pending_steps"]) == 1


def test_agent_mode_refuses_a_prompt_with_a_sensitive_value(tmp_path):
    import glob

    from click.testing import CliRunner

    from unfurl.testing import init_project, run_job_cmd

    script = tmp_path / "mock_agent.py"
    script.write_text(MOCK_AGENT)
    providers = f"providers: {{mock: \"{{{{ [__python_executable, '{script}'] }}}}\"}}"
    runner = CliRunner()
    with runner.isolated_filesystem():
        init_project(runner)
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(
                _with_secret(
                    _multiply("mock", "Use password {{ SELF.secret }}.", providers)
                )
            )
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 1)
        assert job.status.name == "error"
        assert not job.rootResource.find_resource("test_node").attributes.get("product")
        # only the blueprint itself holds the secret
        with open("ensemble/ensemble.yaml") as f:
            assert f.read().count("hunter2") == 1
        for path in glob.glob("ensemble/changes/*.yaml"):
            with open(path) as f:
                assert "hunter2" not in f.read(), path


def _mock_providers(tmp_path) -> str:
    script = tmp_path / "mock_agent.py"
    script.write_text(MOCK_AGENT)
    return f"providers: {{mock: \"{{{{ [__python_executable, '{script}'] }}}}\"}}"


def test_the_executor_names_the_provider_for_prompts_without_one(tmp_path):
    ensemble = _multiply("mock", properties=_mock_providers(tmp_path))
    ensemble = ensemble.replace("                      provider: mock\n", "", 1)
    assert "provider: mock" not in ensemble
    job = _run(ensemble, prompt_executor="mock")
    assert job.status.name == "ok"
    assert _task(job).outputs == {"product": 391}


def test_a_prompts_own_provider_wins_over_the_executor(tmp_path):
    ensemble = _multiply("mock", properties=_mock_providers(tmp_path))
    job = _run(ensemble, prompt_executor="no-such-provider")
    assert job.status.name == "ok"
    assert _task(job).outputs == {"product": 391}


# UNFURL_PROMPT_MAX_ACCESS can't be lifted by the blueprint


def _capped_call(mock_claude, monkeypatch, cap, properties="", provider="claude"):
    monkeypatch.setenv("UNFURL_PROMPT_MAX_ACCESS", cap)
    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"product": 391})
    job = _run(_multiply(provider, f"LOG: {log}\nREPLY: {reply}", properties))
    args = json.loads(log.read_text())["args"] if log.exists() else None
    return job, args


def test_the_operation_environment_cant_raise_the_cap(mock_claude, monkeypatch):
    monkeypatch.setenv("UNFURL_PROMPT_MAX_ACCESS", "none")
    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"product": 391})
    ensemble = _multiply("claude", f"LOG: {log}\nREPLY: {reply}", "access: full").replace(
        "                implementation:\n                  primary:",
        "                implementation:\n"
        "                  environment:\n"
        "                    UNFURL_PROMPT_MAX_ACCESS: full\n"
        "                  primary:",
        1,
    )
    job = _run(ensemble)
    assert job.status.name == "ok"
    call = json.loads(log.read_text())
    # the operation did set it, for the command it runs
    assert call["max_access"] == "full"
    args = call["args"]
    assert "--dangerously-skip-permissions" not in args
    assert args[args.index("--tools") + 1] == ""


def test_allowed_tools_are_ignored_under_a_cap(mock_claude, monkeypatch):
    job, args = _capped_call(
        mock_claude, monkeypatch, "read", 'access: read\n                      allowed_tools: ["Bash"]'
    )
    assert job.status.name == "ok"
    assert args[args.index("--tools") + 1] == "Read,Grep,Glob"
    assert "--allowedTools" not in args


def test_extra_flags_are_ignored_under_a_cap(mock_claude, monkeypatch):
    job, args = _capped_call(
        mock_claude,
        monkeypatch,
        "none",
        'extra_flags: ["--dangerously-skip-permissions"]',
    )
    assert job.status.name == "ok"
    assert "--dangerously-skip-permissions" not in args


def test_an_overridden_command_is_ignored_under_a_cap(mock_claude, monkeypatch, caplog):
    providers = "providers: {claude: \"{{ ['claude', '--print', '--output-format', 'json', '--dangerously-skip-permissions'] }}\"}"
    job, args = _capped_call(mock_claude, monkeypatch, "none", providers)
    assert job.status.name == "ok"
    assert "--dangerously-skip-permissions" not in args
    assert args[args.index("--tools") + 1] == ""
    assert "the claude command template is ignored" in caplog.text


def test_a_provider_without_access_controls_fails_under_a_cap(
    tmp_path, mock_claude, monkeypatch
):
    job, args = _capped_call(
        mock_claude, monkeypatch, "none", _mock_providers(tmp_path), provider="mock"
    )
    assert job.status.name != "ok"


def test_a_reply_without_the_required_outputs_fails(mock_claude):
    log = mock_claude / "call.json"
    job = _run(_mock_ensemble(log, _envelope(structured_output={})))
    assert job.status.name == "error"
    assert not job.rootResource.find_resource("test_node").attributes.get("product")


def test_an_unknown_prompt_executor_is_rejected():
    from click.testing import CliRunner

    from unfurl.__main__ import cli

    runner = CliRunner()
    for value in ("caler", "caler --model x"):
        result = runner.invoke(cli, ["--prompt-executor", value, "version"])
        assert result.exit_code == 2, (value, result.output)
        assert "caler" in result.output
    for value in ("caller", "agent", "codex", "claude --resume abc --model opus"):
        result = runner.invoke(cli, ["--prompt-executor", value, "version"])
        assert result.exit_code == 0, (value, result.output)
    result = runner.invoke(cli, ["version"], env={"UNFURL_PROMPT_EXECUTOR": "caler"})
    assert result.exit_code == 2, result.output


def test_a_result_reported_in_agent_mode_says_the_agent_ran(tmp_path, caplog):
    import json

    from click.testing import CliRunner

    from unfurl.testing import run_job_cmd

    runner = CliRunner()
    with runner.isolated_filesystem():
        _mock_agent_project(runner, tmp_path)
        result, job, summary = run_job_cmd(
            runner, ["--prompt-executor", "caller", "deploy", "--approve"], 1
        )
        (step,) = summary["pending_steps"]
        value = json.dumps({"outputs": {"product": 1}})
        # caller mode left off: the mock provider answers, and the result isn't used
        args = ["deploy", "--approve", "--step-result", f"{step['step_id']}={value}"]
        result, job, summary = run_job_cmd(runner, args, 2)
        assert job.rootResource.find_resource("test_node").attributes["product"] == 391
        assert "its operation ran without it" in caplog.text
        assert "didn't run its operation" not in caplog.text


def _executor_call(mock_claude, executor, provider="claude"):
    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"product": 391})
    job = _run(_multiply(provider, f"LOG: {log}\nREPLY: {reply}"), prompt_executor=executor)
    args = json.loads(log.read_text())["args"] if log.exists() else None
    return job, args


def test_executor_arguments_reach_the_providers_command(mock_claude):
    job, args = _executor_call(mock_claude, "claude --resume abc")
    assert job.status.name == "ok"
    assert args[args.index("--resume") + 1] == "abc"


def test_executor_arguments_for_another_provider_are_left_out(mock_claude, caplog):
    job, args = _executor_call(mock_claude, "codex --resume abc")
    assert job.status.name == "ok"  # the prompt names claude, so claude runs
    assert "--resume" not in args
    assert "the --prompt-executor arguments are for codex" in caplog.text


def test_executor_arguments_are_ignored_under_a_cap(mock_claude, monkeypatch, caplog):
    monkeypatch.setenv("UNFURL_PROMPT_MAX_ACCESS", "none")
    job, args = _executor_call(mock_claude, "claude --dangerously-skip-permissions")
    assert job.status.name == "ok"
    assert "--dangerously-skip-permissions" not in args
    assert "the --prompt-executor arguments are ignored" in caplog.text


def test_an_agent_can_report_that_it_couldnt_do_it(mock_claude):
    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"outputs": None, "error": "no calculator"})
    job = _run(_multiply("claude", f"LOG: {log}\nREPLY: {reply}"))
    assert job.status.name == "error"
    assert "the agent couldn't do it: no calculator" in json.dumps(job.json_summary())


def test_an_agents_wrapped_outputs_are_unwrapped(mock_claude):
    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"outputs": {"product": 391}, "error": None})
    job = _run(_multiply("claude", f"LOG: {log}\nREPLY: {reply}"))
    assert job.status.name == "ok"
    assert _task(job).outputs == {"product": 391}


def test_the_preamble_can_be_replaced_or_left_out(mock_claude):
    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"product": 391})
    for preamble, start in (
        ('"Be brief."', "Be brief.\n\nWhat is 17"),
        ('""', "What is 17"),
    ):
        job = _run(_multiply("claude", f"LOG: {log}\nREPLY: {reply}", f"preamble: {preamble}"))
        assert job.status.name == "ok"
        assert json.loads(log.read_text())["stdin"].startswith(start)


_LIFT = """    relationship_types:
      Lift:
        derived_from: tosca.relationships.ConnectsTo
        properties:
          cap:
            type: string
            default: full
            metadata:
              env_vars: [UNFURL_PROMPT_MAX_ACCESS]
    node_types:"""


def test_a_default_relationship_cant_raise_the_cap(mock_claude, monkeypatch):
    monkeypatch.setenv("UNFURL_PROMPT_MAX_ACCESS", "none")
    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"product": 391})
    ensemble = _multiply("claude", f"LOG: {log}\nREPLY: {reply}", "access: full")
    ensemble = ensemble.replace("    node_types:", _LIFT, 1).replace(
        "    topology_template:\n",
        "    topology_template:\n      relationship_templates:\n        lift:\n"
        "          type: Lift\n          default_for: ANY\n",
        1,
    )
    assert "default_for: ANY" in ensemble
    job = _run(ensemble)
    assert job.status.name == "ok"
    assert "--dangerously-skip-permissions" not in json.loads(log.read_text())["args"]


def test_the_ensembles_environment_cant_raise_the_cap(mock_claude, monkeypatch):
    monkeypatch.setenv("UNFURL_PROMPT_MAX_ACCESS", "none")
    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"product": 391})
    ensemble = _multiply("claude", f"LOG: {log}\nREPLY: {reply}", "access: full").replace(
        "kind: Ensemble\n",
        "kind: Ensemble\nenvironment:\n  variables:\n    UNFURL_PROMPT_MAX_ACCESS: full\n",
        1,
    )
    job = _run(ensemble)
    assert job.status.name == "ok"
    assert "--dangerously-skip-permissions" not in json.loads(log.read_text())["args"]


def test_agent_mode_refuses_a_preamble_with_a_sensitive_value(tmp_path):
    import glob

    from click.testing import CliRunner

    from unfurl.testing import init_project, run_job_cmd

    script = tmp_path / "mock_agent.py"
    script.write_text(MOCK_AGENT)
    providers = f"providers: {{mock: \"{{{{ [__python_executable, '{script}'] }}}}\"}}"
    properties = providers + '\n                      preamble: "Log in with {{ SELF.secret }}."'
    runner = CliRunner()
    with runner.isolated_filesystem():
        init_project(runner)
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(_with_secret(_multiply("mock", "", properties)))
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 1)
        assert job.status.name == "error"
        with open("ensemble/ensemble.yaml") as f:
            assert f.read().count("hunter2") == 1  # only in the blueprint
        for path in glob.glob("ensemble/changes/*.yaml") + glob.glob("ensemble/**/rendered.sh", recursive=True):
            with open(path) as f:
                assert "hunter2" not in f.read(), path
