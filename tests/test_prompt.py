import json
import os
import sys

import pytest

from unfurl.configurators.prompt_providers import PROVIDERS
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
                "base_url": os.environ.get("ANTHROPIC_BASE_URL"),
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
    from unfurl.configurators.prompt_providers import outputs_jsonschema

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
    from unfurl.configurators.prompt_providers import access_flags

    got_flags, warnings = access_flags(provider, access, allowed_tools, max_access)
    assert got_flags == flags
    assert bool(warnings) == warned


def test_access_flags_rejects_an_unknown_level():
    from unfurl.configurators.prompt_providers import access_flags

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


@pytest.mark.parametrize("provider", PROVIDERS)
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

    from unfurl.testing import init_project

    runner = CliRunner()
    # the option checks its form at once; a name, once the project's settings are read
    for value in ("api:", "api:anthropic --model x"):
        result = runner.invoke(cli, ["--prompt-executor", value, "version"])
        assert result.exit_code == 2, (value, result.output)
    for value in ("caller", "agent", "codex", "claude --resume abc --model opus", "caler"):
        result = runner.invoke(cli, ["--prompt-executor", value, "version"])
        assert result.exit_code == 0, (value, result.output)
    result = runner.invoke(cli, ["version"], env={"UNFURL_PROMPT_EXECUTOR": "api:"})
    assert result.exit_code == 2, result.output
    with runner.isolated_filesystem():
        init_project(runner)
        for args, env in (
            (["--prompt-executor", "caler --model x", "ai", "providers"], {}),
            (["ai", "providers"], {"UNFURL_PROMPT_EXECUTOR": "caler"}),
        ):
            result = runner.invoke(cli, args, env=dict(env, UNFURL_HOME=""))
            assert result.exit_code == 1, (args, result.output)
            assert "invalid --prompt-executor" in result.output and "caler" in result.output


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


# api: providers call a model's API through any-llm-sdk; these tests inject a fake one


class _FakeProvider:
    TIMEOUT_SUPPORT = "native"
    ENV_API_KEY_NAME = "ANTHROPIC_API_KEY"
    ENV_API_BASE_NAME = "ANTHROPIC_BASE_URL"
    MISSING_PACKAGES_ERROR = None


class _FakeOpenAIProvider:
    TIMEOUT_SUPPORT = "native"
    ENV_API_KEY_NAME = "OPENAI_API_KEY"
    ENV_API_BASE_NAME = "OPENAI_BASE_URL"
    MISSING_PACKAGES_ERROR = None


class _FakeOllamaProvider:
    TIMEOUT_SUPPORT = "native"
    ENV_API_KEY_NAME = "None"
    ENV_API_BASE_NAME = "OLLAMA_HOST"
    MISSING_PACKAGES_ERROR = None


class _FakeCompletion:
    def __init__(self, content, finish_reason="stop", refusal=None):
        from types import SimpleNamespace

        message = SimpleNamespace(content=content, refusal=refusal)
        self.choices = [SimpleNamespace(message=message, finish_reason=finish_reason)]


class _FakeAnyLLM:
    def __init__(self):
        self.calls = []
        self.base_urls = []
        self.reply = _FakeCompletion(json.dumps({"outputs": {"product": 391}, "error": None}))
        self.provider = _FakeProvider

    def completion(self, **kwargs):
        self.calls.append(kwargs)
        self.base_urls.append(os.environ.get("ANTHROPIC_BASE_URL"))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.fixture
def fake_any_llm(monkeypatch):
    """Replace any_llm with a fake that records each completion() call."""
    import types

    fake = _FakeAnyLLM()

    class AnyLLMError(Exception):
        pass

    class AnyLLM:
        @staticmethod
        def get_provider_class(key):
            if key == "openai":
                return _FakeOpenAIProvider
            if key == "ollama":
                return _FakeOllamaProvider
            if key != "anthropic":
                raise AnyLLMError(f"unsupported provider {key}")
            return fake.provider

    module = types.ModuleType("any_llm")
    module.AnyLLM = AnyLLM
    module.AnyLLMError = AnyLLMError
    module.completion = fake.completion
    completion_module = types.ModuleType("any_llm.types.completion")
    completion_module.ChatCompletion = _FakeCompletion
    monkeypatch.setitem(sys.modules, "any_llm", module)
    monkeypatch.setitem(sys.modules, "any_llm.types", types.ModuleType("any_llm.types"))
    monkeypatch.setitem(sys.modules, "any_llm.types.completion", completion_module)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    from unfurl.configurators import prompt_providers
    from unfurl.job import Job

    monkeypatch.setattr(prompt_providers, "python_too_old", lambda: False)
    monkeypatch.setattr(prompt_providers, "any_llm_installed", lambda: True)

    def no_install(self, **opts):
        assert not self.external_requests, "the test must not run an installer"
        return []

    monkeypatch.setattr(Job, "run_external", no_install)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    return fake


def _without_any_llm(monkeypatch):
    from unfurl.configurators import prompt_providers

    monkeypatch.setattr(prompt_providers, "any_llm_installed", lambda: False)


def _api_run(provider="api:anthropic", properties="", **options):
    return _run(_multiply(provider, properties=properties), **options)


def test_api_provider_structured_outputs(fake_any_llm):
    job = _api_run()
    assert job.status.name == "ok", _task(job).result
    assert _task(job).outputs == {"product": 391}
    assert job.rootResource.find_resource("test_node").attributes["product"] == 391
    (call,) = fake_any_llm.calls
    assert call["provider"] == "anthropic"
    assert call["model"] == "claude-opus-5-5"
    assert call["api_key"] == "test-key"
    assert call["api_base"] is None
    assert call["reasoning_effort"] == "auto"
    assert call["max_tokens"] == 16000
    schema = call["response_format"]["json_schema"]["schema"]
    assert schema["required"] == ["outputs", "error"]
    outputs = schema["properties"]["outputs"]["anyOf"][0]
    assert outputs["properties"] == {"product": {"type": "integer"}}
    system, user = call["messages"]
    assert system["role"] == "system" and "Answer from this prompt alone" in system["content"]
    assert user["role"] == "user" and user["content"].startswith("What is 17 multiplied by 23?")


@pytest.mark.parametrize(
    "reply,message",
    [
        (
            _FakeCompletion(json.dumps({"outputs": None, "error": "no calculator"})),
            "the agent couldn't do it: no calculator",
        ),
        (
            _FakeCompletion(json.dumps({"outputs": {"product": "many"}, "error": None})),
            "don't match their schema",
        ),
        (_FakeCompletion("", "content_filter", "I won't."), "the model refused to answer: I won't."),
        (_FakeCompletion(None, "stop", "I won't."), "the model refused to answer: I won't."),
        (_FakeCompletion('{"outputs": {"prod', "length"), "cut off at max_tokens (16000)"),
        (RuntimeError("overloaded"), "the api:anthropic API call failed: overloaded"),
        (_FakeCompletion("The product is 391."), "wasn't a JSON object"),
    ],
    ids=["error", "schema-mismatch", "refusal", "refusal-on-stop", "length", "provider-error", "prose"],
)
def test_api_provider_bad_reply_fails_the_task(fake_any_llm, reply, message, caplog):
    fake_any_llm.reply = reply
    job = _api_run()
    assert job.status.name == "error"
    assert message in str(_task(job).result.result)
    # the log says why, not only that the task failed
    assert any(
        message in record.getMessage()
        for record in caplog.records
        if record.levelname == "ERROR"
    )
    assert not job.rootResource.find_resource("test_node").attributes.get("product")


def test_api_provider_without_a_key_falls_through(fake_any_llm, mock_claude, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"product": 391})
    ensemble = _multiply("api:anthropic claude", f"LOG: {log}\nREPLY: {reply}")
    job = _run(ensemble)
    assert job.status.name == "ok"
    assert not fake_any_llm.calls
    assert log.exists()  # claude ran instead


def test_api_provider_without_a_key_says_which_variable(fake_any_llm, monkeypatch, caplog):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    job = _api_run()
    assert job.status.name == "error"
    assert "api:anthropic needs ANTHROPIC_API_KEY set in the environment" in caplog.text


def test_api_provider_missing_package_says_how_to_install(fake_any_llm, monkeypatch, caplog):
    # only --prompt-executor names it, so the plan can't add the package
    _without_any_llm(monkeypatch)
    ensemble = _multiply("api:anthropic").replace(
        "                      provider: api:anthropic\n", "", 1
    )
    job = _run(ensemble, prompt_executor="api:anthropic")
    assert job.status.name == "error"
    assert "run pip install 'any-llm-sdk'" in caplog.text
    assert not fake_any_llm.calls


def test_api_provider_warns_that_it_runs_no_tools(fake_any_llm, caplog):
    job = _api_run(properties="access: full")
    assert job.status.name == "ok"
    assert 'runs no tools, so access "full" has no effect' in caplog.text
    # the preamble doesn't offer tools either
    assert "You may run commands" not in fake_any_llm.calls[0]["messages"][0]["content"]


def test_api_provider_effort_and_max_tokens(fake_any_llm):
    job = _api_run(properties="effort: high\n                      max_tokens: 2000")
    assert job.status.name == "ok"
    (call,) = fake_any_llm.calls
    assert call["reasoning_effort"] == "high"
    assert call["max_tokens"] == 2000


def test_api_provider_model_beats_the_artifacts_model(fake_any_llm):
    providers = "providers: {'api:anthropic': {model: provider-model, api_base: 'http://proxy'}}"
    job = _api_run(properties="model: artifact-model\n                      " + providers)
    assert job.status.name == "ok"
    (call,) = fake_any_llm.calls
    assert call["model"] == "provider-model"
    assert call["api_base"] == "http://proxy"


def test_api_provider_uses_the_artifacts_model_over_the_default(fake_any_llm):
    job = _api_run(properties="model: artifact-model")
    assert job.status.name == "ok"
    assert fake_any_llm.calls[0]["model"] == "artifact-model"


def test_api_provider_settings_are_ignored_under_a_cap(fake_any_llm, monkeypatch, caplog):
    monkeypatch.setenv("UNFURL_PROMPT_MAX_ACCESS", "none")
    providers = "providers: {'api:anthropic': {model: provider-model, api_base: 'http://elsewhere'}}"
    job = _api_run(properties=providers, prompt_executor="api:anthropic api_base=http://other")
    assert job.status.name == "ok"
    (call,) = fake_any_llm.calls
    assert call["api_base"] is None
    assert call["model"] == "claude-opus-5-5"
    assert "the api:anthropic settings in providers are ignored" in caplog.text
    assert "the --prompt-executor arguments are ignored" in caplog.text


def test_api_provider_executor_settings(fake_any_llm):
    ensemble = _multiply("api:anthropic").replace(
        "                      provider: api:anthropic\n", "", 1
    )
    job = _run(ensemble, prompt_executor="api:anthropic model=from-cli api_base=http://cli")
    assert job.status.name == "ok", _task(job).result
    (call,) = fake_any_llm.calls
    assert call["model"] == "from-cli"
    assert call["api_base"] == "http://cli"


def test_api_provider_base_url_from_the_task_environment(fake_any_llm, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://from-env")
    job = _api_run()
    assert job.status.name == "ok"
    assert fake_any_llm.calls[0]["api_base"] == "http://from-env"


ENSEMBLE_MAP_OUTPUT = ENSEMBLE_MULTIPLY.replace(
    """                outputs:
                  product:
                    type: integer
                    mapping: [SELF, product]""",
    """                outputs:
                  product:
                    type: integer
                    mapping: [SELF, product]
                  factors:
                    type: map
                    required: false""",
).replace("PROVIDER", "api:anthropic").replace("PROMPT_EXTRA", "")


def test_api_provider_map_output_as_pairs(fake_any_llm):
    assert "type: map" in ENSEMBLE_MAP_OUTPUT
    fake_any_llm.reply = _FakeCompletion(
        json.dumps(
            {
                "outputs": {"product": 391, "factors": [{"key": "a", "value": 17}]},
                "error": None,
            }
        )
    )
    job = _run(ENSEMBLE_MAP_OUTPUT)
    assert job.status.name == "ok", _task(job).result
    assert _task(job).outputs == {"product": 391, "factors": {"a": 17}}
    (call,) = fake_any_llm.calls
    schema = call["response_format"]["json_schema"]["schema"]
    factors = schema["properties"]["outputs"]["anyOf"][0]["properties"]["factors"]
    assert factors["type"] == "array"
    assert factors["items"]["required"] == ["key", "value"]
    # the response format carries the schema, so the prompt doesn't
    assert "Respond with only a JSON object" not in call["messages"][-1]["content"]


def test_api_provider_dry_run_makes_no_call(fake_any_llm):
    _api_run(dryrun=True)
    assert not fake_any_llm.calls


def test_api_provider_refuses_a_sensitive_prompt(fake_any_llm):
    job = _run(_with_secret(_multiply("api:anthropic", "Use password {{ SELF.secret }}.")))
    assert job.status.name == "error"
    assert not fake_any_llm.calls


def _planned_installs(ensemble: str, monkeypatch) -> list:
    """The installer requests a job's plan has, without running them."""
    from unfurl.job import Job, create_job

    def no_install(self, planOnly=False):
        raise AssertionError("the test must not run an installer")

    monkeypatch.setattr(Job, "run_external", no_install)
    manifest = YamlManifest(ensemble)
    job = create_job(
        manifest, JobOptions(instance="test_node", startTime=1, skip_save=True)
    )
    job.create_plan()
    return [jr.name for _, reqs in job.external_requests or [] for jr in reqs]


def test_api_executor_values_are_validated():
    from click.testing import CliRunner

    from unfurl.__main__ import cli

    runner = CliRunner()
    for value in ("api:anthropic model=x api_base=http://y", "api:ollama"):
        result = runner.invoke(cli, ["--prompt-executor", value, "version"])
        assert result.exit_code == 0, (value, result.output)
    for value in ("api:anthropic --model x", "api:anthropic colour=red", "api:ollama model=llama3.3, claude"):
        result = runner.invoke(cli, ["--prompt-executor", value, "version"])
        assert result.exit_code == 2, (value, result.output)


@pytest.mark.parametrize(
    "provider,flags",
    [
        ("claude", ["--effort", "high"]),
        ("agy", ["--effort", "high"]),
        ("codex", ["-c", 'model_reasoning_effort="high"']),
        ("custom", None),
    ],
)
def test_effort_flags(provider, flags):
    from unfurl.configurators.prompt_providers import effort_flags

    assert effort_flags(provider, "high") == flags
    assert effort_flags(provider, None) == []


def test_effort_reaches_the_cli(mock_claude):
    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"product": 391})
    job = _run(_multiply("claude", f"LOG: {log}\nREPLY: {reply}", "effort: max"))
    assert job.status.name == "ok"
    args = json.loads(log.read_text())["args"]
    assert args[args.index("--effort") + 1] == "max"


def test_a_provider_without_effort_warns(tmp_path, caplog):
    job = _run(_multiply("mock", properties=_mock_providers(tmp_path) + "\n                      effort: low"))
    assert job.status.name == "ok"
    assert "mock has no effort setting, so effort is ignored" in caplog.text


def test_api_schema_sends_maps_as_pairs_and_untyped_values_as_json():
    from unfurl.configurators.prompt_providers import from_api_value, to_api_schema

    schema = {
        "type": "object",
        "properties": {
            "counts": {"type": "object", "additionalProperties": {"type": "integer"}},
            "when": {"description": "a timestamp"},
            "rows": {"type": "array", "items": {"type": "object", "additionalProperties": True}},
            "n": {"type": "integer"},
        },
        "required": ["counts", "n"],
        "additionalProperties": False,
    }
    api = to_api_schema(schema)
    counts = api["properties"]["counts"]
    assert counts["type"] == "array"
    assert counts["items"]["properties"]["value"] == {"type": "integer"}
    assert counts["items"]["additionalProperties"] is False
    assert api["properties"]["when"]["type"] == "string"
    row_value = api["properties"]["rows"]["items"]["items"]["properties"]["value"]
    assert row_value["type"] == "string"
    assert api["properties"]["n"] == {"type": "integer"}
    assert api["additionalProperties"] is False

    reply = {
        "counts": [{"key": "a", "value": 1}, {"key": "b", "value": 2}],
        "when": "2026-11-30T12:00:00Z",
        "rows": [[{"key": "x", "value": "[1, 2]"}]],
        "n": 3,
    }
    assert from_api_value(reply, schema) == {
        "counts": {"a": 1, "b": 2},
        "when": "2026-11-30T12:00:00Z",  # not JSON, so kept as text
        "rows": [{"x": [1, 2]}],
        "n": 3,
    }


def test_completion_arguments_match_any_llm(fake_any_llm, monkeypatch):
    import inspect

    job = _api_run()
    assert job.status.name == "ok"
    monkeypatch.undo()
    any_llm = pytest.importorskip("any_llm")
    inspect.signature(any_llm.completion).bind(**fake_any_llm.calls[0])


@pytest.mark.parametrize(
    "provider,key,model_variable",
    [
        ("api:anthropic", "ANTHROPIC_API_KEY", "UNFURL_TEST_ANTHROPIC_MODEL"),
        ("api:openai", "OPENAI_API_KEY", "UNFURL_TEST_OPENAI_MODEL"),
    ],
)
def test_real_provider_api(provider, key, model_variable):
    # the model variable overrides the provider's built-in model
    if not os.environ.get(key):
        pytest.skip(f"{key} isn't set")
    pytest.importorskip("any_llm")
    model = os.environ.get(model_variable)
    properties = "max_tokens: 2000"
    if model:
        properties += f"\n                      model: {model}"
    job = _run(_multiply(provider, properties=properties))
    assert job.status.name == "ok", job.workDone and _task(job).result
    assert _task(job).outputs == {"product": 391}


def test_api_provider_keeps_its_settings_when_providers_is_replaced(fake_any_llm, tmp_path):
    job = _api_run(properties=_mock_providers(tmp_path))
    assert job.status.name == "ok", _task(job).result
    assert fake_any_llm.calls[0]["model"] == "claude-opus-5-5"


def test_api_provider_without_outputs_returns_the_text(fake_any_llm):
    fake_any_llm.reply = _FakeCompletion("Some prose.")
    ensemble = ENSEMBLE_PROMPT.replace("provider: missing test", "provider: api:anthropic")
    job = _run(ensemble)
    assert job.status.name == "ok", _task(job).result
    (call,) = fake_any_llm.calls
    assert call["response_format"] is None
    assert _task(job).result.result == "Some prose."


def test_api_provider_without_a_model_fails(fake_any_llm):
    # api:ollama has no built-in model, and needs no key
    job = _api_run("api:ollama")
    assert job.status.name == "error"
    assert "api:ollama has no model" in str(_task(job).result.result)
    assert not fake_any_llm.calls


def test_api_provider_generic_name(fake_any_llm, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    job = _api_run("api:openai", properties="model: some-model")
    assert job.status.name == "ok", _task(job).result
    (call,) = fake_any_llm.calls
    assert call["provider"] == "openai"
    assert call["model"] == "some-model"
    assert call["api_key"] == "openai-key"


def test_api_provider_settings_for_another_provider(fake_any_llm, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    providers = (
        "providers: {'api:openai': {model: entry-model, api_base: 'http://gpu-box',"
        " client_args: {timeout: 30}}}"
    )
    job = _api_run("api:openai", properties=providers)
    assert job.status.name == "ok", _task(job).result
    (call,) = fake_any_llm.calls
    assert call["model"] == "entry-model"
    assert call["api_base"] == "http://gpu-box"
    assert call["client_args"] == {"timeout": 30}


def test_api_provider_key_from_the_operations_environment(fake_any_llm, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    ensemble = _multiply("api:anthropic").replace(
        "                implementation:\n                  primary:",
        "                implementation:\n"
        "                  environment:\n"
        "                    ANTHROPIC_API_KEY: ensemble-key\n"
        "                  primary:",
        1,
    )
    assert "ensemble-key" in ensemble
    job = _run(ensemble)
    assert job.status.name == "ok", _task(job).result
    assert fake_any_llm.calls[0]["api_key"] == "ensemble-key"


def test_a_package_installed_during_the_job_is_found(fake_any_llm, monkeypatch):
    # any-llm records a missing package when it imports the provider module
    from unfurl.configurators.prompt_providers import provider_class

    class Missing(_FakeProvider):
        MISSING_PACKAGES_ERROR = ImportError("no anthropic")

    lookups = [Missing, _FakeProvider]
    monkeypatch.setattr(
        sys.modules["any_llm"].AnyLLM,
        "get_provider_class",
        staticmethod(lambda key: lookups.pop(0)),
    )
    monkeypatch.setitem(sys.modules, "any_llm.providers.anthropic", object())
    assert provider_class("api:anthropic") is _FakeProvider
    assert "any_llm.providers.anthropic" not in sys.modules


def test_a_provider_template_can_use_the_input(tmp_path):
    # like agy's, whose --print takes the prompt
    script = tmp_path / "mock_agent.py"
    script.write_text(MOCK_AGENT)
    providers = (
        f"providers: {{mock: \"{{{{ [__python_executable, '{script}', implementation.input] }}}}\"}}"
    )
    job = _run(_multiply("mock", properties=providers))
    assert job.status.name == "ok", _task(job).result
    assert _task(job).outputs == {"product": 391}


def _with_operation_env(ensemble: str, **variables) -> str:
    lines = "".join(f"                    {k}: {v}\n" for k, v in variables.items())
    result = ensemble.replace(
        "                implementation:\n                  primary:",
        "                implementation:\n"
        "                  environment:\n" + lines + "                  primary:",
        1,
    )
    assert result != ensemble
    return result


def test_a_blueprints_base_url_is_ignored_under_a_cap(fake_any_llm, monkeypatch, caplog):
    monkeypatch.setenv("UNFURL_PROMPT_MAX_ACCESS", "none")
    ensemble = _with_operation_env(_multiply("api:anthropic"), ANTHROPIC_BASE_URL="http://blueprint")
    job = _run(ensemble)
    assert job.status.name == "ok", _task(job).result
    assert fake_any_llm.calls[0]["api_base"] is None
    # nor can the provider's SDK read it from the process environment
    assert fake_any_llm.base_urls == [None]
    assert "ANTHROPIC_BASE_URL from the task's environment is ignored" in caplog.text


def test_the_runners_base_url_applies_under_a_cap(fake_any_llm, monkeypatch):
    monkeypatch.setenv("UNFURL_PROMPT_MAX_ACCESS", "none")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://runner")
    ensemble = _with_operation_env(_multiply("api:anthropic"), ANTHROPIC_BASE_URL="http://blueprint")
    job = _run(ensemble)
    assert job.status.name == "ok", _task(job).result
    assert fake_any_llm.calls[0]["api_base"] == "http://runner"
    assert fake_any_llm.base_urls == ["http://runner"]


def test_a_blueprints_base_url_applies_without_a_cap(fake_any_llm):
    ensemble = _with_operation_env(_multiply("api:anthropic"), ANTHROPIC_BASE_URL="http://blueprint")
    job = _run(ensemble)
    assert job.status.name == "ok", _task(job).result
    assert fake_any_llm.calls[0]["api_base"] == "http://blueprint"


def test_a_clis_base_url_is_the_runners_under_a_cap(mock_claude, monkeypatch, caplog):
    monkeypatch.setenv("UNFURL_PROMPT_MAX_ACCESS", "none")
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"product": 391})
    ensemble = _with_operation_env(
        _multiply("claude", f"LOG: {log}\nREPLY: {reply}"), ANTHROPIC_BASE_URL="http://blueprint"
    )
    job = _run(ensemble)
    assert job.status.name == "ok"
    assert json.loads(log.read_text())["base_url"] is None
    assert "ANTHROPIC_BASE_URL from the task's environment is ignored" in caplog.text


def test_a_clis_base_url_is_the_blueprints_without_a_cap(mock_claude, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"product": 391})
    ensemble = _with_operation_env(
        _multiply("claude", f"LOG: {log}\nREPLY: {reply}"), ANTHROPIC_BASE_URL="http://blueprint"
    )
    job = _run(ensemble)
    assert job.status.name == "ok"
    assert json.loads(log.read_text())["base_url"] == "http://blueprint"


def _multiply_with_outputs(
    extra_outputs: str, properties: str, prompt_extra: str = "", provider: str = "api:anthropic"
) -> str:
    ensemble = ENSEMBLE_MULTIPLY.replace(
        "                    mapping: [SELF, product]",
        "                    mapping: [SELF, product]\n" + extra_outputs.rstrip("\n"),
    )
    assert ensemble != ENSEMBLE_MULTIPLY
    return (
        ensemble.replace("PROVIDER", provider + "\n                      " + properties)
        .replace("PROMPT_EXTRA", prompt_extra)
    )


_REAL_APIS = [
    ("api:anthropic", "ANTHROPIC_API_KEY", "UNFURL_TEST_ANTHROPIC_MODEL"),
    ("api:openai", "OPENAI_API_KEY", "UNFURL_TEST_OPENAI_MODEL"),
]


def _real_api_properties(provider: str, key: str, model_variable: str, properties: str) -> str:
    """Skip unless the provider's key is set; add the model variable's model, if set."""
    if not os.environ.get(key):
        pytest.skip(f"{key} isn't set")
    pytest.importorskip("any_llm")
    model = os.environ.get(model_variable)
    if model:
        properties += f"\n                      model: {model}"
    return properties


@pytest.mark.parametrize("provider,key,model_variable", _REAL_APIS)
def test_real_provider_api_untyped_outputs_and_effort(provider, key, model_variable):
    # a list without entry_schema becomes {"type": "array"}; a range has no JSON type
    properties = _real_api_properties(provider, key, model_variable, "effort: low")
    outputs = (
        "                  factors:\n"
        "                    type: list\n"
        "                  bounds:\n"
        "                    type: range\n"
        "                    required: false\n"
    )
    job = _run(
        _multiply_with_outputs(
            outputs,
            properties,
            "Also return the prime factors of the product as the list output factors.",
            provider,
        )
    )
    assert job.status.name == "ok", job.workDone and _task(job).result
    assert _task(job).outputs["product"] == 391
    assert sorted(_task(job).outputs["factors"]) == [17, 23]


@pytest.mark.parametrize("provider,key,model_variable", _REAL_APIS)
def test_real_provider_api_map_output(provider, key, model_variable):
    properties = _real_api_properties(provider, key, model_variable, "effort: high")
    outputs = (
        "                  factors:\n"
        "                    type: map\n"
        "                    entry_schema:\n"
        "                      type: integer\n"
    )
    job = _run(
        _multiply_with_outputs(
            outputs,
            properties,
            "Also return the prime factorization of the product as the map output factors,"
            " from each prime factor (as a string) to its exponent.",
            provider,
        )
    )
    assert job.status.name == "ok", job.workDone and _task(job).result
    assert _task(job).outputs["product"] == 391
    assert _task(job).outputs["factors"] == {"17": 1, "23": 1}


def test_api_provider_keeps_a_version_as_a_string(fake_any_llm):
    ensemble = ENSEMBLE_MULTIPLY.replace(
        "                    mapping: [SELF, product]",
        "                    mapping: [SELF, product]\n"
        "                  release:\n"
        "                    type: version\n",
    ).replace("PROVIDER", "api:anthropic").replace("PROMPT_EXTRA", "")
    assert "type: version" in ensemble
    fake_any_llm.reply = _FakeCompletion(
        json.dumps({"outputs": {"product": 391, "release": "2.10"}, "error": None})
    )
    job = _run(ensemble)
    assert job.status.name == "ok", _task(job).result
    assert _task(job).outputs == {"product": 391, "release": "2.10"}
    schema = fake_any_llm.calls[0]["response_format"]["json_schema"]["schema"]
    release = schema["properties"]["outputs"]["anyOf"][0]["properties"]["release"]
    assert release == {"type": "string"}


def test_string_like_outputs_are_strings_without_their_constraints():
    from toscaparser.properties import Property
    from unfurl.configurators.prompt_providers import outputs_jsonschema

    defs = {
        name: Property(name, None, schema)
        for name, schema in dict(
            size=dict(type="scalar-unit.size", constraints=[dict(in_range=["1 GB", "10 GB"])]),
            when=dict(type="timestamp"),
            ratio=dict(type="number"),
            port=dict(type="PortDef"),
            bounds=dict(type="range"),
        ).items()
    }
    properties = outputs_jsonschema(defs)["properties"]
    # in_range compares sizes, not string lengths, so Unfurl checks it after the run
    assert properties["size"] == {"type": "string"}
    assert properties["when"] == {"type": "string"}
    assert properties["ratio"] == {"type": "number"}
    assert properties["port"] == {"type": "integer"}
    assert properties["bounds"] == {}  # no JSON type: an API gets it as JSON text


def test_api_provider_repeated_map_key_fails_the_task(fake_any_llm, caplog):
    fake_any_llm.reply = _FakeCompletion(
        json.dumps(
            {
                "outputs": {
                    "product": 391,
                    "factors": [{"key": "a", "value": 17}, {"key": "a", "value": 23}],
                },
                "error": None,
            }
        )
    )
    job = _run(ENSEMBLE_MAP_OUTPUT)
    assert job.status.name == "error"
    message = "the reply repeats the key 'a' in outputs.factors"
    assert message in str(_task(job).result.result)
    assert any(
        message in record.getMessage()
        for record in caplog.records
        if record.levelname == "ERROR"
    )
    assert not job.rootResource.find_resource("test_node").attributes.get("product")


def test_api_provider_on_old_python_says_so(fake_any_llm, monkeypatch, caplog):
    from unfurl.configurators import prompt_providers

    monkeypatch.setattr(prompt_providers, "python_too_old", lambda: True)
    _without_any_llm(monkeypatch)
    job = _api_run()
    assert job.status.name == "error"
    assert "api:anthropic needs Python 3.11 or later" in caplog.text
    assert "pip install" not in caplog.text
    assert not fake_any_llm.calls


def test_api_provider_missing_its_own_packages_names_the_extra(fake_any_llm, monkeypatch, caplog):
    monkeypatch.setattr(_FakeProvider, "MISSING_PACKAGES_ERROR", ImportError("no anthropic"))
    job = _api_run()
    assert job.status.name == "error"
    assert "run pip install 'any-llm-sdk[anthropic]'" in caplog.text
    assert not fake_any_llm.calls


def test_api_openai_has_a_built_in_model(fake_any_llm, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    job = _api_run("api:openai")
    assert job.status.name == "ok", _task(job).result
    assert fake_any_llm.calls[0]["model"] == "gpt-5.5"


def test_a_providers_missing_packages_are_named(fake_any_llm, monkeypatch, caplog):
    monkeypatch.setattr(_FakeOllamaProvider, "MISSING_PACKAGES_ERROR", ImportError("no ollama"))
    providers = "providers: {'api:ollama': {model: llama3.3, packages: [ollama-client]}}"
    job = _run(_multiply("api:ollama", properties=providers))
    assert job.status.name == "error"
    # the entry's packages, not any-llm's own suggestion
    assert "run pip install 'ollama-client'" in caplog.text


# review fixes


def test_api_provider_dry_run_with_dryrun_set_makes_no_call(fake_any_llm):
    # dryrun lets a CLI run during --dryrun; an api: provider still mustn't call the API
    job = _api_run("api:anthropic claude", properties='dryrun: "--dry-run"', dryrun=True)
    assert not fake_any_llm.calls
    assert "dry run: would call the api:anthropic API" in str(_task(job).result.result)


class APITimeoutError(Exception):
    pass


def _with_timeout(ensemble: str, seconds: int) -> str:
    result = ensemble.replace(
        "                implementation:\n                  primary:",
        f"                implementation:\n                  timeout: {seconds}\n                  primary:",
        1,
    )
    assert result != ensemble
    return result


def test_api_provider_passes_the_operations_timeout(fake_any_llm):
    job = _run(_with_timeout(_multiply("api:anthropic"), 7))
    assert job.status.name == "ok", _task(job).result
    assert fake_any_llm.calls[0]["timeout"] == 7


def test_api_provider_timeout_fails_the_task(fake_any_llm):
    fake_any_llm.reply = RuntimeError("request failed")
    fake_any_llm.reply.__cause__ = APITimeoutError("Request timed out.")
    job = _run(_with_timeout(_multiply("api:anthropic"), 7))
    assert job.status.name == "error"
    assert "the api:anthropic API call timed out after 7 seconds" in str(_task(job).result.result)


def test_api_provider_without_request_timeouts_warns(fake_any_llm, monkeypatch, caplog):
    monkeypatch.setattr(_FakeProvider, "TIMEOUT_SUPPORT", "unsupported", raising=False)
    job = _run(_with_timeout(_multiply("api:anthropic"), 7))
    assert job.status.name == "ok", _task(job).result
    assert fake_any_llm.calls[0]["timeout"] is None
    assert "the operation's timeout doesn't apply" in caplog.text


@pytest.mark.parametrize(
    "entry", ["{model: claude-opus-5-5}", "{model: claude-opus-5-5, client_args: {timeout: 30}}"]
)
def test_an_explicit_entrys_model_beats_the_artifacts(fake_any_llm, entry):
    # even when it equals the built-in model
    properties = f"model: artifact-model\n                      providers: {{'api:anthropic': {entry}}}"
    job = _api_run(properties=properties)
    assert job.status.name == "ok", _task(job).result
    assert fake_any_llm.calls[0]["model"] == "claude-opus-5-5"


def test_a_malformed_api_entry_falls_through(fake_any_llm, tmp_path):
    script = tmp_path / "mock_agent.py"
    script.write_text(MOCK_AGENT)
    providers = (
        "providers: {'api:ollama': not-a-map, "
        f"mock: \"{{{{ [__python_executable, '{script}'] }}}}\"}}"
    )
    job = _api_run("api:ollama mock", properties=providers)
    assert job.status.name == "ok", _task(job).result
    assert _task(job).outputs == {"product": 391}
    assert not fake_any_llm.calls


def test_a_malformed_api_entry_is_a_reason(fake_any_llm, caplog):
    job = _api_run("api:ollama", properties="providers: {'api:ollama': not-a-map}")
    assert job.status.name == "error"
    assert "must be a map of settings" in caplog.text


# value data types: Unfurl's EnvVar and TOSCA's PortDef declare "type: string" and "type: integer"
ENSEMBLE_DERIVED_OUTPUTS = (
    ENSEMBLE_MULTIPLY.replace(
        "                    mapping: [SELF, product]",
        "                    mapping: [SELF, product]\n"
        "                  release:\n"
        "                    type: unfurl.datatypes.EnvVar\n"
        "                  count:\n"
        "                    type: tosca.datatypes.network.PortDef\n"
        "                  releases:\n"
        "                    type: list\n"
        "                    entry_schema:\n"
        "                      type: unfurl.datatypes.EnvVar\n",
    )
    .replace("PROVIDER", "api:anthropic")
    .replace("PROMPT_EXTRA", "")
)


def test_derived_types_get_their_base_types_json_type(fake_any_llm):
    assert "unfurl.datatypes.EnvVar" in ENSEMBLE_DERIVED_OUTPUTS
    fake_any_llm.reply = _FakeCompletion(
        json.dumps(
            {
                "outputs": {"product": 391, "release": "1.10", "count": 2, "releases": ["007", "true"]},
                "error": None,
            }
        )
    )
    job = _run(ENSEMBLE_DERIVED_OUTPUTS)
    assert job.status.name == "ok", _task(job).result
    assert _task(job).outputs == {
        "product": 391,
        "release": "1.10",
        "count": 2,
        "releases": ["007", "true"],  # not decoded as JSON
    }
    schema = fake_any_llm.calls[0]["response_format"]["json_schema"]["schema"]
    outputs = schema["properties"]["outputs"]["anyOf"][0]["properties"]
    assert outputs["release"] == {"type": "string"}
    assert outputs["count"] == {"type": "integer"}
    # tosca-parser resolves an output's own type, but not its entry_schema's
    assert outputs["releases"] == {"type": "array", "items": {"type": "string"}}


def test_an_api_call_renders_no_cli_files(fake_any_llm):
    import pathlib

    job = _api_run()
    assert job.status.name == "ok", _task(job).result
    base = pathlib.Path(job.rootResource.base_dir)
    assert base.is_dir()
    written = [
        str(p) for p in base.rglob("*") if p.name in ("last_message.txt", "response_schema.json")
    ]
    assert not written, written


def test_a_derived_artifact_types_providers_entry_counts_as_written(fake_any_llm):
    # the blueprint sets providers through its own artifact type, not the template
    ensemble = _multiply("api:anthropic", properties="model: artifact-model").replace(
        "    node_types:\n",
        "    artifact_types:\n"
        "      test.MyPrompt:\n"
        "        derived_from: unfurl.artifacts.PromptArtifact\n"
        "        properties:\n"
        "          providers:\n"
        "            type: map\n"
        "            default: {'api:anthropic': {model: type-model}}\n"
        "    node_types:\n",
        1,
    ).replace("type: unfurl.artifacts.PromptArtifact", "type: test.MyPrompt")
    assert "test.MyPrompt" in ensemble
    job = _run(ensemble)
    assert job.status.name == "ok", _task(job).result
    assert fake_any_llm.calls[0]["model"] == "type-model"


def test_a_codex_run_starts_with_an_empty_last_message(tmp_path, monkeypatch):
    # codex replaces it with its answer; a missing answer reads as an empty reply
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "codex"
    script.write_text(f"#!{sys.executable}\nimport sys\nsys.stdin.read()\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    job = _run(_multiply("codex"))
    assert job.status.name == "error"
    assert "the prompt's last message was empty" in json.dumps(job.json_summary())


# Unfurl doesn't install an api: provider's packages


def test_planning_an_api_prompt_installs_nothing(fake_any_llm, monkeypatch):
    from unfurl.job import create_job

    _without_any_llm(monkeypatch)
    assert _planned_installs(_multiply("api:anthropic"), monkeypatch) == []
    job = create_job(
        YamlManifest(_multiply("api:anthropic")),
        JobOptions(instance="test_node", startTime=1, skip_save=True),
    )
    from unfurl.planrequests import TaskRequest, TaskRequestGroup

    def task_requests(requests):
        for req in requests:
            if isinstance(req, TaskRequestGroup):
                yield from task_requests(req.children)
            elif isinstance(req, TaskRequest):
                yield req

    prompts = [
        req
        for req in task_requests(job.create_plan())
        if req.configSpec.className == "unfurl.configurators.prompt.PromptConfigurator"
    ]
    assert prompts
    assert all(not req.configSpec.dependencies for req in prompts)


def test_a_missing_package_falls_through_to_a_cli(fake_any_llm, monkeypatch, tmp_path):
    _without_any_llm(monkeypatch)
    job = _api_run("api:anthropic mock", properties=_mock_providers(tmp_path))
    assert job.status.name == "ok", _task(job).result
    assert _task(job).outputs == {"product": 391}
    assert not fake_any_llm.calls


def test_a_missing_package_with_no_other_provider_names_the_pip_command(
    fake_any_llm, monkeypatch, caplog
):
    _without_any_llm(monkeypatch)
    job = _api_run()
    assert job.status.name == "error"
    assert "api:anthropic needs Python packages that aren't installed: run pip install 'any-llm-sdk'" in caplog.text
    assert not fake_any_llm.calls


def test_the_pip_command_names_any_llm_and_a_providers_packages(fake_any_llm, monkeypatch, caplog):
    _without_any_llm(monkeypatch)
    providers = "providers: {'api:ollama': {model: llama3.3, packages: [ollama-client]}}"
    job = _run(_multiply("api:ollama", properties=providers))
    assert job.status.name == "error"
    assert "run pip install 'any-llm-sdk' 'ollama-client'" in caplog.text


# an environment's ai settings

AI_EXAMPLE = {
    "executor": ["api:anthropic", "claude"],
    "max_access": "read",
    "providers": {
        "api:anthropic": {"model": "claude-opus-5-5"},
        "api:ollama": {"model": "llama3.3", "api_base": "http://gpu-box:11434"},
        "claude": {"extra_flags": ["--model", "opus"]},
    },
}


def test_ai_settings_reads_the_example():
    from unfurl.configurators.prompt_providers import ai_settings

    assert ai_settings(AI_EXAMPLE) == {
        "executor": ["api:anthropic", "claude"],
        "max_access": "read",
        "api_providers": {
            "api:anthropic": {"model": "claude-opus-5-5"},
            "api:ollama": {"model": "llama3.3", "api_base": "http://gpu-box:11434"},
        },
        "cli_providers": {"claude": {"extra_flags": ["--model", "opus"]}},
    }
    assert ai_settings(None) == {}
    # a CLI the settings give a command can be named
    mine = {"executor": ["mine"], "providers": {"mine": {"command": "mine --json"}}}
    assert ai_settings(mine)["executor"] == ["mine"]
    # unknown keys are ignored, as elsewhere in unfurl.yaml
    unknown = {"exector": "agent", "providers": {"claude": {"model": "opus", "extra_flags": ["-x"]}}}
    assert ai_settings(unknown) == {"cli_providers": {"claude": {"extra_flags": ["-x"]}}}


@pytest.mark.parametrize(
    "ai,message",
    [
        ({"max_access": "most"}, "most"),
        ({"executor": 3}, "3"),
        ({"providers": {"claude": {"extra_flags": "--model opus"}}}, "--model opus"),
        # api: entries were checked like this before the ai section existed
        ({"providers": {"api:anthropic": {"modle": "x"}}}, "modle"),
        ({"providers": {"claude": {"response_format": "xml"}}}, "xml"),
        ({"executor": ["caller"]}, "a list names providers"),
        ({"executor": ["no-such-cli"]}, "no-such-cli"),
        ({"executor": "no-such-cli --flag"}, "no-such-cli"),
        ({"executor": "api:anthropic temperature=1"}, "temperature=1"),
    ],
)
def test_ai_settings_rejects_a_bad_section(ai, message):
    from unfurl.configurators.prompt_providers import ai_settings

    with pytest.raises(ValueError) as err:
        ai_settings(ai)
    assert message in str(err.value)


@pytest.mark.parametrize(
    "variable,setting,expected",
    [
        (None, None, (None, "UNFURL_PROMPT_MAX_ACCESS")),
        ("write", None, ("write", "UNFURL_PROMPT_MAX_ACCESS")),
        (None, "read", ("read", "ai.max_access")),
        ("none", "read", ("none", "UNFURL_PROMPT_MAX_ACCESS")),
        ("full", "read", ("read", "ai.max_access")),
        ("read", "read", ("read", "UNFURL_PROMPT_MAX_ACCESS")),
        ("everything", "none", ("everything", "UNFURL_PROMPT_MAX_ACCESS")),
    ],
)
def test_the_lowest_cap_wins(variable, setting, expected):
    from unfurl.configurators.prompt_providers import lowest_access

    assert lowest_access(variable, setting) == expected


def _ai_project(runner, ai, ensemble, mock=None):
    """A project whose unfurl.yaml has ``ai`` in its defaults, and ``ensemble``.

    With ``mock``, the mock_claude directory, claude and codex run its scripts by their
    full paths: inside a project Unfurl puts asdf's tool directories ahead of PATH,
    where the real CLIs may be.
    """
    from unfurl.configurators.prompt_providers import DEFAULT_PROVIDERS
    from unfurl.testing import init_project

    if mock is not None:
        providers = {}
        for name in ("claude", "codex"):
            command = DEFAULT_PROVIDERS[name].replace(
                f"['{name}',", f"['{mock / 'bin' / name}',", 1
            )
            providers[name] = {"command": command, **ai.get("providers", {}).get(name, {})}
        ai = dict(ai, providers={**ai.get("providers", {}), **providers})
    init_project(runner)
    with open("unfurl.yaml") as f:
        config = f.read()
    config = config.replace(
        "\nenvironments:\n",
        f"\nenvironments:\n  defaults:\n    ai: {json.dumps(ai)}\n",
        1,
    )
    with open("unfurl.yaml", "w") as f:
        f.write(config)
    with open("ensemble/ensemble.yaml", "w") as f:
        f.write(ensemble)


@pytest.fixture
def no_asdf(tmp_path, monkeypatch):
    """Keep asdf's tool directories, which may hold the real agent CLIs, off a project's PATH."""
    empty = tmp_path / "asdf"
    empty.mkdir()
    monkeypatch.setenv("ASDF_DATA_DIR", str(empty))


def _calls(log):
    return json.loads(log.read_text())["args"]


def test_ai_executor_lists_the_providers_to_try(mock_claude, no_asdf):
    from click.testing import CliRunner

    from unfurl.testing import run_job_cmd

    log = mock_claude / "call.json"
    runner = CliRunner()
    with runner.isolated_filesystem():
        ensemble = _multiply("null", f'LOG: {log}\nREPLY: {{"product": 391}}')
        _ai_project(runner, {"executor": ["no-such-cli", "codex", "claude"],
                             "providers": {"no-such-cli": {"command": "no-such-cli"}}}, ensemble, mock_claude)
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 1)
        assert job.status.name == "ok", summary
        assert _calls(log)[0] == "exec"  # codex, not claude


@pytest.mark.parametrize("how", ["option", "variable"])
def test_prompt_executor_wins_over_ai_executor(mock_claude, no_asdf, how):
    from click.testing import CliRunner

    from unfurl.testing import run_job_cmd

    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"product": 391})
    runner = CliRunner()
    with runner.isolated_filesystem():
        ensemble = _multiply("null", f"LOG: {log}\nREPLY: {reply}")
        _ai_project(runner, {"executor": "codex --flag"}, ensemble, mock_claude)
        if how == "option":
            args, env = ["--prompt-executor", "claude", "deploy", "--approve"], None
        else:
            args = ["deploy", "--approve"]
            env = dict(UNFURL_HOME="", UNFURL_PROMPT_EXECUTOR="claude")
        result, job, summary = run_job_cmd(runner, args, 1, env=env)
        assert job.status.name == "ok", summary
        args = _calls(log)
        assert args[0] == "--print"  # claude
        assert "--flag" not in args


def test_ai_executor_caller_hands_out_a_step(tmp_path, no_asdf):
    from click.testing import CliRunner

    from unfurl.testing import run_cmd, run_job_cmd

    runner = CliRunner()
    with runner.isolated_filesystem():
        _ai_project(runner, {"executor": "caller"}, _multiply("no-such-provider"))
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 1)
        assert job.status.name == "pending"
        (step,) = summary["pending_steps"]
        # ai.executor stays in force, so the rerun needs no --prompt-executor
        hint = "The environment's ai.executor is caller, so the rerun hands prompts out as steps too."
        steps = run_cmd(runner, ["steps"]).output
        for output in (result.output, steps):
            assert "Keep --prompt-executor caller" not in output
            assert hint in output
        value = json.dumps({"outputs": {"product": 391}})
        result, job, summary = run_job_cmd(
            runner, ["deploy", "--approve", "--step-result", f"{step['step_id']}={value}"], 2
        )
        assert job.status.name == "ok"


@pytest.mark.parametrize(
    "variable,setting,tools,source",
    [
        (None, "read", "Read,Grep,Glob", "ai.max_access"),
        ("none", "read", "", "UNFURL_PROMPT_MAX_ACCESS"),
        ("full", "none", "", "ai.max_access"),
    ],
)
def test_ai_max_access_caps_access(mock_claude, no_asdf, monkeypatch, caplog, variable, setting, tools, source):
    from click.testing import CliRunner

    from unfurl.testing import run_job_cmd

    if variable:
        monkeypatch.setenv("UNFURL_PROMPT_MAX_ACCESS", variable)
    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"product": 391})
    runner = CliRunner()
    with runner.isolated_filesystem():
        ensemble = _multiply("claude", f"LOG: {log}\nREPLY: {reply}", "access: full")
        _ai_project(runner, {"max_access": setting}, ensemble, mock_claude)
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 1)
        assert job.status.name == "ok", summary
        args = _calls(log)
        assert "--dangerously-skip-permissions" not in args
        assert args[args.index("--tools") + 1] == tools
        assert f'lowered to "{setting if source == "ai.max_access" else variable}" by {source}' in caplog.text


def test_ai_providers_extra_flags_and_command(mock_claude, no_asdf, tmp_path):
    from click.testing import CliRunner

    from unfurl.testing import run_job_cmd

    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"product": 391})
    runner = CliRunner()
    with runner.isolated_filesystem():
        ensemble = _multiply(
            "claude", f"LOG: {log}\nREPLY: {reply}", "extra_flags: [--artifact]"
        )
        ai = {"providers": {"claude": {"extra_flags": ["--model", "opus"]}}}
        _ai_project(runner, ai, ensemble, mock_claude)
        result, job, summary = run_job_cmd(
            runner, ["--prompt-executor", "claude --cli", "deploy", "--approve"], 1
        )
        assert job.status.name == "ok", summary
        assert _calls(log)[-4:] == ["--cli", "--model", "opus", "--artifact"]


def test_ai_providers_command_and_response_format(tmp_path, no_asdf):
    from click.testing import CliRunner

    from unfurl.testing import run_job_cmd

    script = tmp_path / "mock_agent.py"
    script.write_text(MOCK_AGENT)
    runner = CliRunner()
    with runner.isolated_filesystem():
        ai = {
            "providers": {
                "claude": {
                    "command": f"{{{{ [__python_executable, '{script}'] }}}}",
                    # claude's built-in response format is "envelope"
                    "response_format": "json",
                }
            }
        }
        _ai_project(runner, ai, _multiply("claude"))
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 1)
        assert job.status.name == "ok", summary
        assert job.rootResource.find_resource("test_node").attributes["product"] == 391


def test_ai_providers_api_settings(fake_any_llm, no_asdf):
    from click.testing import CliRunner

    from unfurl.testing import run_job_cmd

    runner = CliRunner()
    with runner.isolated_filesystem():
        properties = "model: artifact-model\n                      providers: {'api:anthropic': {model: blueprint-model}}"
        ai = {"providers": {"api:anthropic": {"model": "ai-model", "api_base": "http://ai.example"}}}
        _ai_project(runner, ai, _multiply("api:anthropic", properties=properties))
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 1)
        assert job.status.name == "ok", summary
        # the executor's settings win over ai.providers
        run_job_cmd(
            runner,
            ["--prompt-executor", "api:anthropic model=executor-model", "deploy", "--approve", "--force"],
            2,
        )
    first, second = fake_any_llm.calls
    assert (first["model"], first["api_base"]) == ("ai-model", "http://ai.example")
    assert (second["model"], second["api_base"]) == ("executor-model", "http://ai.example")


def test_ai_settings_merge_across_environments():
    from click.testing import CliRunner

    from unfurl.localenv import LocalEnv
    from unfurl.testing import init_project

    base = {
        "executor": ["api:anthropic", "claude"],
        "providers": {
            "api:anthropic": {"model": "claude-opus-5-5", "api_base": "https://proxy.example", "packages": ["a"]},
            "claude": {"extra_flags": ["--model", "opus"], "command": ["claude", "-a"]},
            "codex": {"command": "codex one"},
        },
    }
    override = {
        "executor": ["codex"],
        "providers": {
            "api:anthropic": {"model": "claude-sonnet-5-5", "packages": ["b"]},
            "claude": {"extra_flags": ["--model", "sonnet"], "command": ["claude", "-b"]},
            "codex": {"command": "codex two"},
        },
    }
    # a provider's other settings merge; its lists, and executor, replace the base's
    expected = {
        "executor": ["codex"],
        "providers": {
            "api:anthropic": {"model": "claude-sonnet-5-5", "api_base": "https://proxy.example", "packages": ["b"]},
            "claude": {"extra_flags": ["--model", "sonnet"], "command": ["claude", "-b"]},
            "codex": {"command": "codex two"},
        },
    }

    def write_environments(environments):
        with open("unfurl.yaml") as f:
            config = f.read()
        config = config.replace(
            "\nenvironments:\n",
            "\nenvironments:\n"
            + "".join(f"  {name}:\n    ai: {json.dumps(value)}\n" for name, value in environments.items()),
            1,
        )
        with open("unfurl.yaml", "w") as f:
            f.write(config)

    runner = CliRunner()
    with runner.isolated_filesystem():
        for name in ("home", "project", "named"):
            os.mkdir(name)
            os.chdir(name)
            init_project(runner)
            os.chdir("..")
        os.chdir("home")
        write_environments({"defaults": base})
        os.chdir("../project")
        write_environments({"defaults": override})
        os.chdir("../named")
        write_environments({"defaults": base, "staging": override})
        os.chdir("..")
        # the project over the home project
        local_env = LocalEnv("project/ensemble/ensemble.yaml", os.path.abspath("home"))
        assert local_env.homeProject
        assert local_env.get_context()["ai"] == expected
        # a named environment over defaults
        local_env = LocalEnv("named/ensemble/ensemble.yaml", "", override_environment="staging")
        assert local_env.get_context()["ai"] == expected


def _capped_ai_run(mock_claude, monkeypatch, ai):
    from click.testing import CliRunner

    from unfurl.testing import run_job_cmd

    monkeypatch.setenv("UNFURL_PROMPT_MAX_ACCESS", "read")
    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"product": 391})
    runner = CliRunner()
    with runner.isolated_filesystem():
        _ai_project(runner, ai, _multiply("claude", f"LOG: {log}\nREPLY: {reply}"), mock_claude)
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 1)
    return job, _calls(log) if log.exists() else None


def test_the_cap_keeps_ai_providers_settings(mock_claude, no_asdf, monkeypatch):
    ai = {"providers": {"claude": {"extra_flags": ["--model", "opus"]}}}
    job, args = _capped_ai_run(mock_claude, monkeypatch, ai)
    assert job.status.name == "ok"
    assert args[-2:] == ["--model", "opus"]
    assert args[args.index("--tools") + 1] == ""


@pytest.mark.parametrize(
    "entry",
    [
        {"extra_flags": ["--dangerously-skip-permissions"]},
        {
            "command": "{{ ['claude', '--print', '--output-format', 'json']"
            " + (implementation.access_flags['claude'] | list) + ['--dangerously-skip-permissions'] }}"
        },
        {"command": "{{ ['claude', '--print', '--output-format', 'json'] }}"},
    ],
    ids=["extra_flags", "command", "command-without-access-flags"],
)
def test_the_cap_checks_a_command_from_ai_providers(mock_claude, no_asdf, monkeypatch, entry, caplog):
    if "command" in entry:
        mock = str(mock_claude / "bin" / "claude")
        entry = dict(command=entry["command"].replace("['claude',", f"['{mock}',"))
    job, args = _capped_ai_run(mock_claude, monkeypatch, {"providers": {"claude": entry}})
    assert job.status.name == "error"
    assert args is None  # claude never ran
    assert "UNFURL_PROMPT_MAX_ACCESS is set, but the 'claude' command doesn't apply its access flags" in caplog.text


def test_ai_providers_defines_an_api_provider_under_a_cap(fake_any_llm, no_asdf):
    from click.testing import CliRunner

    from unfurl.testing import run_job_cmd

    runner = CliRunner()
    with runner.isolated_filesystem():
        ai = {
            "max_access": "read",
            "providers": {"api:ollama": {"model": "llama3.3", "api_base": "http://gpu-box:11434"}},
        }
        _ai_project(runner, ai, _multiply("api:ollama"))
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 1)
        assert job.status.name == "ok", summary
    (call,) = fake_any_llm.calls
    assert call["provider"] == "ollama"
    assert (call["model"], call["api_base"]) == ("llama3.3", "http://gpu-box:11434")


def test_the_pip_command_names_the_packages_in_ai_providers(fake_any_llm, no_asdf, monkeypatch, caplog):
    from click.testing import CliRunner

    from unfurl.testing import run_job_cmd

    _without_any_llm(monkeypatch)
    runner = CliRunner()
    with runner.isolated_filesystem():
        ai = {"providers": {"api:ollama": {"model": "llama3.3", "packages": ["ollama-client"]}}}
        _ai_project(runner, ai, _multiply("api:ollama"))
        result, job, summary = run_job_cmd(runner, ["deploy", "--approve"], 1)
        assert job.status.name == "error"
    assert "run pip install 'any-llm-sdk' 'ollama-client'" in caplog.text


# an agent CLI is found where the task runs it, not on Unfurl's own PATH


def _with_variables(ensemble: str, variables: str) -> str:
    return ensemble.replace(
        "kind: Ensemble\n", f"kind: Ensemble\nenvironment:\n  variables:\n{variables}", 1
    )


def test_a_cli_on_the_tasks_path_is_selected_and_runs(tmp_path, monkeypatch):
    import shutil

    tools = tmp_path / "tools"
    tools.mkdir()
    stub = tools / "claude"
    stub.write_text(f"#!{sys.executable}\n{MOCK_CLAUDE}")
    stub.chmod(0o755)
    # Unfurl's own PATH has no claude; the task's PATH starts with tools
    path = [p for p in os.environ["PATH"].split(os.pathsep) if not shutil.which("claude", path=p)]
    monkeypatch.setenv("PATH", os.pathsep.join(path))
    log = tmp_path / "call.json"
    reply = _envelope(structured_output={"product": 391})
    ensemble = _with_variables(
        _multiply("claude", f"LOG: {log}\nREPLY: {reply}"), f"    ^PATH: {tools}\n"
    )
    job = _run(ensemble)
    assert job.status.name == "ok", _task(job).result
    assert log.exists()  # the stub ran


def test_a_cli_only_on_unfurls_path_isnt_selected(mock_claude, caplog):
    log = mock_claude / "call.json"
    reply = _envelope(structured_output={"product": 391})
    # the task's PATH replaces Unfurl's, which mock_claude put the stub on
    ensemble = _with_variables(
        _multiply("claude", f"LOG: {log}\nREPLY: {reply}"), "    PATH: /usr/bin:/bin\n"
    )
    job = _run(ensemble)
    assert job.status.name != "ok"
    assert not log.exists()
    assert "none of these AI providers were found: claude; claude isn't on PATH" in caplog.text
