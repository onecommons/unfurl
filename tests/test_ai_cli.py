"""`unfurl ai providers` and `unfurl ai test`, against stub CLIs and a fake any-llm."""

import json
import os
import sys

import pytest
from click.testing import CliRunner

from tests.test_prompt import (  # noqa: F401 (fixtures)
    _FakeCompletion,
    _FakeOllamaProvider,
    fake_any_llm,
    no_asdf,
)

SECRET = "sk-test-SECRET-4f7a"

READY = json.dumps(
    {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "structured_output": {"outputs": {"ready": True}, "error": None},
    }
)


def _stub(tmp_path, name: str, stdout: str) -> str:
    """An agent CLI under tmp_path that reads its prompt and prints ``stdout``."""
    path = tmp_path / "stubs" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdin.read()\nprint({stdout!r})\n"
    )
    path.chmod(0o755)
    return str(path)


def _project(runner, ai) -> None:
    from unfurl.testing import init_project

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


def _invoke(runner, args):
    from unfurl.__main__ import cli

    return runner.invoke(cli, args, env=dict(UNFURL_HOME=""))


def _snapshot(path="."):
    """Each file's path and contents; loading a project rewrites its decrypted secrets unchanged."""
    snapshot = []
    for root, _, files in os.walk(path):
        for name in files:
            with open(os.path.join(root, name), "rb") as f:
                snapshot.append((os.path.join(root, name), f.read()))
    return sorted(snapshot)


@pytest.fixture
def project_ai(tmp_path, fake_any_llm, no_asdf, monkeypatch):
    """A project whose ai section names a stub claude, a missing CLI and three api: providers."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    # any-llm's ollama support isn't installed
    monkeypatch.setattr(_FakeOllamaProvider, "MISSING_PACKAGES_ERROR", "missing")
    claude = _stub(tmp_path, "claude", READY)
    return {
        "executor": ["mycli", "api:anthropic", "claude"],
        "max_access": "full",
        "providers": {
            "claude": {"command": f"{claude} --token {SECRET}"},
            "mycli": {"command": str(tmp_path / "missing" / "mycli")},
            "api:anthropic": {"api_base": f"https://user:{SECRET}@proxy.example"},
            "api:ollama": {"model": "llama3.3", "packages": ["ollama-client"]},
        },
    }, claude


def test_providers_lists_each_provider_and_why(project_ai, tmp_path):
    ai, claude = project_ai
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, ai)
        result = _invoke(runner, ["ai", "providers", "--output", "json"])
        assert result.exit_code == 0, result.output + result.stderr
        report = json.loads(result.stdout)
        text = _invoke(runner, ["ai", "providers"])
        assert text.exit_code == 0, text.stderr
    assert report["executor"] == ["mycli", "api:anthropic", "claude"]
    assert report["executor_source"] == "ai.executor"
    assert (report["max_access"], report["max_access_source"]) == ("full", "ai.max_access")
    # an API runs no tools, so a prompt that needs them skips it
    assert report["selected"] == "api:anthropic"
    rows = {row["name"]: row for row in report["providers"]}
    assert rows["claude"]["available"] and rows["claude"]["program"] == claude
    assert not rows["mycli"]["available"]
    assert rows["mycli"]["reason"] == f"{tmp_path / 'missing' / 'mycli'} isn't on PATH"
    anthropic = rows["api:anthropic"]
    assert anthropic["available"] and anthropic["kind"] == "API"
    assert (anthropic["key_variable"], anthropic["key_set"]) == ("ANTHROPIC_API_KEY", True)
    assert anthropic["model"] == "claude-opus-5-5"
    openai = rows["api:openai"]
    assert not openai["available"]
    assert (openai["key_variable"], openai["key_set"]) == ("OPENAI_API_KEY", False)
    assert openai["reason"] == "api:openai needs OPENAI_API_KEY set in the environment"
    ollama = rows["api:ollama"]
    assert not ollama["available"]
    assert ollama["pip_command"] == "pip install 'ollama-client'"
    lines = text.stdout.splitlines()
    assert "A prompt with access none runs with: api:anthropic" in lines
    assert "A prompt that needs tools runs with: claude" in lines
    assert report["selected_with_tools"] == "claude"
    assert any(line.split()[:3] == ["claude", "agent", "CLI"] and claude in line for line in lines)
    assert any(line.startswith("mycli") and "unavailable" in line for line in lines)
    # neither output shows a key, nor anything a command or URL carries
    for output in (result.stdout, result.stderr, text.stdout, text.stderr):
        assert SECRET not in output


def test_providers_in_caller_mode(no_asdf):
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, {"executor": "caller"})
        result = _invoke(runner, ["ai", "providers", "--output", "json"])
        option = _invoke(
            runner, ["--prompt-executor", "codex", "ai", "providers", "--output", "json"]
        )
    report = json.loads(result.stdout)
    assert (report["executor"], report["executor_source"]) == ("caller", "ai.executor")
    assert report["selected"] is None
    assert "caller mode" in report["selected_reason"]
    report = json.loads(option.stdout)
    assert report["executor"] == "codex"
    assert report["executor_source"] == "--prompt-executor or UNFURL_PROMPT_EXECUTOR"


def test_test_runs_a_stub_cli(tmp_path, no_asdf):
    claude = _stub(tmp_path, "claude", READY)
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, {"providers": {"claude": {"command": claude}}})
        before = _snapshot()
        result = _invoke(runner, ["ai", "test", "claude", "--output", "json"])
        text = _invoke(runner, ["ai", "test", "claude"])
        assert _snapshot() == before  # nothing saved
    assert result.exit_code == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["ok"] and report["provider"] == "claude"
    assert report["outputs"] == {"ready": True}
    assert text.exit_code == 0
    assert "Outputs: {\"ready\": true}" in text.stdout


def test_test_calls_an_api(fake_any_llm, no_asdf):
    fake_any_llm.reply = _FakeCompletion(json.dumps({"outputs": {"ready": True}, "error": None}))
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, {"executor": ["api:anthropic"]})
        result = _invoke(runner, ["ai", "test", "--output", "json"])
    assert result.exit_code == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert (report["provider"], report["model"]) == ("api:anthropic", "claude-opus-5-5")
    assert report["outputs"] == {"ready": True}
    (call,) = fake_any_llm.calls
    assert call["provider"] == "anthropic"


def test_test_reports_the_providers_error(fake_any_llm, no_asdf):
    fake_any_llm.reply = RuntimeError("overloaded")
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, {})
        result = _invoke(runner, ["ai", "test", "api:anthropic"])
    assert result.exit_code == 1
    assert "Failed: the api:anthropic API call failed: overloaded" in result.stdout


def test_test_reports_an_unavailable_provider(fake_any_llm, no_asdf, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, {})
        result = _invoke(runner, ["ai", "test", "api:anthropic", "--output", "json"])
    assert result.exit_code == 1
    report = json.loads(result.stdout)
    assert report["error"] == "api:anthropic needs ANTHROPIC_API_KEY set in the environment"
    assert not fake_any_llm.calls


def test_test_in_caller_mode(tmp_path, no_asdf):
    claude = _stub(tmp_path, "claude", READY)
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, {"executor": "caller", "providers": {"claude": {"command": claude}}})
        result = _invoke(runner, ["ai", "test"])
        # a provider named on the command line runs, despite caller mode
        named = _invoke(runner, ["ai", "test", "claude"])
    assert result.exit_code != 0
    assert "there's no provider to test: name one" in result.stderr
    assert named.exit_code == 0, named.stdout + named.stderr


def test_providers_reports_a_command_the_cap_rejects(tmp_path, no_asdf):
    claude = _stub(tmp_path, "claude", READY)
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, {"max_access": "read", "providers": {"claude": {"command": claude}}})
        result = _invoke(runner, ["ai", "providers", "--output", "json"])
    rows = {row["name"]: row for row in json.loads(result.stdout)["providers"]}
    assert not rows["claude"]["available"]
    assert "the 'claude' command doesn't apply its access flags" in rows["claude"]["reason"]


def test_prompt_executor_can_name_a_cli_that_ai_providers_defines(tmp_path, no_asdf):
    mycli = _stub(tmp_path, "mycli", READY)
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, {"providers": {"mycli": {"command": mycli}}})
        result = _invoke(runner, ["--prompt-executor", "mycli", "ai", "providers", "--output", "json"])
        assert result.exit_code == 0, result.stdout + result.stderr
        assert json.loads(result.stdout)["executor"] == "mycli"
        unknown = _invoke(runner, ["--prompt-executor", "nosuch", "ai", "providers"])
        syntax = _invoke(runner, ["--prompt-executor", "api:", "version"])
    assert unknown.exit_code == 1
    assert "invalid --prompt-executor" in unknown.stderr
    assert syntax.exit_code == 2


def test_ai_test_keeps_the_executors_arguments_for_the_named_provider(fake_any_llm, no_asdf):
    fake_any_llm.reply = _FakeCompletion(json.dumps({"outputs": {"ready": True}, "error": None}))
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, {"executor": "api:anthropic model=exec-model"})
        result = _invoke(runner, ["ai", "test", "api:anthropic", "--output", "json"])
        refused = _invoke(runner, ["ai", "test", "caller"])
    assert result.exit_code == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["model"] == "exec-model"
    (call,) = fake_any_llm.calls
    assert call["model"] == "exec-model"
    assert refused.exit_code == 2
    assert "name a provider to test" in refused.stderr


def test_providers_says_a_cap_of_none_takes_tools_away(fake_any_llm, no_asdf):
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, {"executor": ["api:anthropic"], "max_access": "none"})
        result = _invoke(runner, ["ai", "providers"])
    assert result.exit_code == 0, result.stderr
    # a prompt that asked for tools gets none, so the API runs it
    assert (
        "A prompt that needs tools runs with: api:anthropic (the access cap takes its tools away)"
        in result.stdout.splitlines()
    )
