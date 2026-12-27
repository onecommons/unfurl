"""`unfurl ai providers` and `unfurl ai check`, against stub CLIs and a fake any-llm."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
from click.testing import CliRunner

from unfurl.ai import providers, setup
from unfurl.ai.setup import run_installer  # conftest.py replaces the module's
from tests.utils import plain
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


@pytest.fixture(autouse=True)
def python_new_enough(monkeypatch):
    """api: providers need a newer Python than the oldest the tests run on."""
    monkeypatch.setattr(providers, "python_too_old", lambda: False)
    monkeypatch.setattr(setup, "python_too_old", lambda: False)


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


def test_check_runs_a_stub_cli(tmp_path, no_asdf):
    claude = _stub(tmp_path, "claude", READY)
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, {"providers": {"claude": {"command": claude}}})
        before = _snapshot()
        result = _invoke(runner, ["ai", "check", "claude", "--output", "json"])
        text = _invoke(runner, ["ai", "check", "claude"])
        assert _snapshot() == before  # nothing saved
    assert result.exit_code == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["ok"] and report["provider"] == "claude"
    assert report["outputs"] == {"ready": True}
    assert text.exit_code == 0
    assert "Outputs: {\"ready\": true}" in text.stdout


def test_check_calls_an_api(fake_any_llm, no_asdf):
    fake_any_llm.reply = _FakeCompletion(json.dumps({"outputs": {"ready": True}, "error": None}))
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, {"executor": ["api:anthropic"]})
        result = _invoke(runner, ["ai", "check", "--output", "json"])
    assert result.exit_code == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert (report["provider"], report["model"]) == ("api:anthropic", "claude-opus-5-5")
    assert report["outputs"] == {"ready": True}
    (call,) = fake_any_llm.calls
    assert call["provider"] == "anthropic"


def test_check_reports_the_providers_error(fake_any_llm, no_asdf):
    fake_any_llm.reply = RuntimeError("overloaded")
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, {})
        result = _invoke(runner, ["ai", "check", "api:anthropic"])
    assert result.exit_code == 1
    assert "Failed: the api:anthropic API call failed: overloaded" in result.stdout


def test_check_reports_an_unavailable_provider(fake_any_llm, no_asdf, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, {})
        result = _invoke(runner, ["ai", "check", "api:anthropic", "--output", "json"])
    assert result.exit_code == 1
    report = json.loads(result.stdout)
    assert report["error"] == "api:anthropic needs ANTHROPIC_API_KEY set in the environment"
    assert not fake_any_llm.calls


def test_check_in_caller_mode(tmp_path, no_asdf):
    claude = _stub(tmp_path, "claude", READY)
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, {"executor": "caller", "providers": {"claude": {"command": claude}}})
        result = _invoke(runner, ["ai", "check"])
        # a provider named on the command line runs, despite caller mode
        named = _invoke(runner, ["ai", "check", "claude"])
    assert result.exit_code != 0
    assert "there's no provider to check: name one" in plain(result.stderr)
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
    assert "invalid --prompt-executor" in plain(unknown.stderr)
    assert syntax.exit_code == 2


def test_check_keeps_the_executors_arguments_for_the_named_provider(fake_any_llm, no_asdf):
    fake_any_llm.reply = _FakeCompletion(json.dumps({"outputs": {"ready": True}, "error": None}))
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, {"executor": "api:anthropic model=exec-model"})
        result = _invoke(runner, ["ai", "check", "api:anthropic", "--output", "json"])
        refused = _invoke(runner, ["ai", "check", "caller"])
    assert result.exit_code == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["model"] == "exec-model"
    (call,) = fake_any_llm.calls
    assert call["model"] == "exec-model"
    assert refused.exit_code == 2
    assert "name a provider to check" in plain(refused.stderr)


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
# unfurl ai providers set


def _init(runner) -> None:
    from unfurl.testing import init_project

    init_project(runner)


def _read(path: str) -> str:
    with open(path) as f:
        return f.read()


def _yaml(path: str):
    from unfurl.yamlloader import yaml

    with open(path) as f:
        return yaml.load(f)


def _ai(path: str, environment: str = "defaults"):
    return ((_yaml(path).get("environments") or {}).get(environment) or {}).get("ai")


@pytest.fixture
def installs(monkeypatch):
    """The installer calls, recorded instead of run."""

    calls = []
    monkeypatch.setattr(
        setup, "run_installer", lambda installer, packages: calls.append((installer, packages))
    )
    return calls


def test_set_writes_the_local_file_and_providers_reads_it(fake_any_llm, no_asdf, installs):
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _init(runner)
        shared = _read("unfurl.yaml")
        result = _invoke(runner, ["ai", "providers", "set", "api:anthropic", "model=test-model"])
        assert result.exit_code == 0, result.stdout + result.stderr
        assert "Wrote api:anthropic's settings to local/unfurl.yaml, in the defaults environment" in result.stdout
        assert "Run `unfurl ai providers` to check the setup." in result.stdout
        assert _read("unfurl.yaml") == shared
        assert _ai("local/unfurl.yaml") == {"providers": {"api:anthropic": {"model": "test-model"}}}
        listing = _invoke(runner, ["ai", "providers", "--output", "json"])
    rows = {row["name"]: row for row in json.loads(listing.stdout)["providers"]}
    assert rows["api:anthropic"]["model"] == "test-model"
    assert not installs  # the fake any-llm is installed


def test_set_shared_writes_unfurl_yaml(fake_any_llm, no_asdf, installs):
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _init(runner)
        local = _read("local/unfurl.yaml")
        result = _invoke(runner, ["ai", "providers", "set", "api:anthropic", "model=m", "--shared"])
        assert result.exit_code == 0, result.stdout + result.stderr
        assert _read("local/unfurl.yaml") == local
        assert _ai("unfurl.yaml") == {"providers": {"api:anthropic": {"model": "m"}}}


def test_set_merges_and_keeps_the_rest_of_the_file(fake_any_llm, no_asdf, installs):
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _init(runner)
        assert _invoke(runner, ["ai", "providers", "set", "api:ollama", "model=llama3.3"]).exit_code == 0
        text = _read("local/unfurl.yaml").replace(
            "    ai:\n", "    # my ollama box\n    ai:\n", 1
        ) + "  staging:\n    variables: {A: b}\n"
        with open("local/unfurl.yaml", "w") as f:
            f.write(text)
        result = _invoke(
            runner, ["ai", "providers", "set", "api:ollama", "api_base=http://gpu-box:11434"]
        )
        assert result.exit_code == 0, result.stdout + result.stderr
        after = _read("local/unfurl.yaml")
    assert "# my ollama box" in after
    assert "vault_secrets" in after
    assert _ai_entry(after) == {"model": "llama3.3", "api_base": "http://gpu-box:11434"}
    assert "staging:\n    variables: {A: b}" in after


def _ai_entry(text: str):
    from unfurl.yamlloader import yaml

    return yaml.load(text)["environments"]["defaults"]["ai"]["providers"]["api:ollama"]


@pytest.mark.parametrize(
    "place,written,expected",
    [
        ("first", None, ["mycli", "claude", "codex", "agy"]),
        ("last", None, ["claude", "codex", "agy", "mycli"]),
        ("only", None, ["mycli"]),
        ("first", ["codex", "mycli"], ["mycli", "codex"]),
        ("last", ["mycli", "codex"], ["codex", "mycli"]),
    ],
)
def test_set_executor(no_asdf, tmp_path, place, written, expected):
    mycli = _stub(tmp_path, "mycli", READY)
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _init(runner)
        if written:
            assert _invoke(runner, ["ai", "providers", "set", "mycli", f"command={mycli}"]).exit_code == 0
            text = _read("local/unfurl.yaml").replace(
                "      providers:", f"      executor: {json.dumps(written)}\n      providers:", 1
            )
            with open("local/unfurl.yaml", "w") as f:
                f.write(text)
        result = _invoke(
            runner, ["ai", "providers", "set", "mycli", f"command={mycli}", "--executor", place]
        )
        assert result.exit_code == 0, result.stdout + result.stderr
        assert _ai("local/unfurl.yaml")["executor"] == expected


def test_set_use_environment(no_asdf, tmp_path):
    mycli = _stub(tmp_path, "mycli", READY)
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _init(runner)
        result = _invoke(
            runner,
            ["ai", "providers", "set", "mycli", f"command={mycli}", "--use-environment", "staging"],
        )
        assert result.exit_code == 0, result.stdout + result.stderr
        assert "in the staging environment" in result.stdout
        assert _ai("local/unfurl.yaml", "staging") == {"providers": {"mycli": {"command": mycli}}}
        assert _ai("local/unfurl.yaml") is None


@pytest.mark.parametrize(
    "settings,message",
    [
        (["claude", "response_format=xml"], "xml"),
        (["claude", "model=opus"], "unknown setting 'model' for claude"),
        (["api:anthropic", "packages=not-a-list"], "packages"),
        (["claude", "command"], "expected KEY=VALUE"),
        (["no-such-cli", "--executor", "first"], "no-such-cli"),
    ],
)
def test_set_writes_nothing_when_a_setting_is_invalid(fake_any_llm, no_asdf, installs, settings, message):
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _init(runner)
        before = _snapshot()
        result = _invoke(runner, ["ai", "providers", "set", *settings])
        assert _snapshot() == before
    assert result.exit_code != 0
    assert message in plain(result.stderr)
    assert not installs


@pytest.mark.parametrize(
    "setting",
    [
        f"api_key={SECRET}",
        f"ANTHROPIC_API_KEY={SECRET}",
        f"api_base=https://user:{SECRET}@proxy.example",
        f"client_args={{api_key: {SECRET}}}",
    ],
)
def test_set_refuses_a_secret(fake_any_llm, no_asdf, installs, setting):
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _init(runner)
        before = _snapshot()
        result = _invoke(runner, ["ai", "providers", "set", "api:anthropic", setting])
        assert _snapshot() == before
    assert result.exit_code != 0
    # the error panel wraps long lines
    message = plain(result.stderr)
    assert "in the environment or the project's secrets, not in its settings" in message
    assert SECRET not in result.stdout + result.stderr


def test_python_installer_matches_the_python_package_artifact(tmp_path, monkeypatch):
    # the three cases tests/test_artifacts.py checks for artifact.PythonPackage
    from unfurl.ai.setup import python_installer

    project = tmp_path / "a project"
    (project / ".venv").mkdir(parents=True)
    (project / "Pipfile").touch()
    (tmp_path / "Pipfile").touch()  # not a project's: a parent directory's
    (tmp_path / "other" / "venv").mkdir(parents=True)
    python = sys.executable

    venv = str(project / ".venv")
    pip = python_installer({}, python, venv)
    assert (pip.name, pip.argv, pip.env) == ("pip", [python, "-m", "pip", "install"], {})
    pipenv = python_installer({"VIRTUAL_ENV": venv}, python, venv)
    assert pipenv.name == "pipenv"
    assert pipenv.argv == ["pipenv", "--bare", "install"]
    assert pipenv.env == {"PIPENV_PIPFILE": str(project / "Pipfile")}
    other = str(tmp_path / "other" / "venv")
    assert python_installer({"VIRTUAL_ENV": other}, python, other).name == "pip"
    # a virtual environment that isn't the one running Unfurl
    assert python_installer({"VIRTUAL_ENV": venv}, python, other).name == "pip"


def _missing_packages(monkeypatch):

    monkeypatch.setattr(providers, "any_llm_installed", lambda: False)


@pytest.mark.parametrize(
    "version,new_enough", [("1.54.9", False), ("0.99.0", False), ("1.55.0", True), ("2.0.0", True)]
)
def test_an_old_any_llm_is_installed_again(monkeypatch, version, new_enough):
    monkeypatch.setitem(sys.modules, "any_llm", ModuleType("any_llm"))
    monkeypatch.setattr(providers, "python_too_old", lambda: False)
    monkeypatch.setattr("importlib.metadata.version", lambda name: version)
    assert providers.any_llm_installed() == new_enough
    if not new_enough:
        missing = providers.api_status("api:anthropic", [], {})["missing_packages"]
        assert missing == ["any-llm-sdk>=1.55"]


def test_the_ai_extra_installs_what_api_providers_need():
    requirements = Path(__file__).parent.parent / "ai-requirements.txt"
    assert f"\n{providers.ANY_LLM_REQUIREMENT};" in requirements.read_text()


def test_installing_without_pip_suggests_the_ai_extra():
    no_pip = [sys.executable, "-c", "raise SystemExit('python: No module named pip')"]
    with pytest.raises(setup.SetupError, match=r"has no pip.*unfurl\[ai\]"):
        run_installer(setup.Installer("pip", no_pip, {}), ["any-llm-sdk"])


def test_set_installs_the_missing_packages(fake_any_llm, no_asdf, installs, monkeypatch, tmp_path):
    _missing_packages(monkeypatch)
    project = tmp_path / "venvproject"
    (project / ".venv").mkdir(parents=True)
    (project / "Pipfile").touch()
    monkeypatch.setenv("VIRTUAL_ENV", str(project / ".venv"))
    monkeypatch.setattr(sys, "prefix", str(project / ".venv"))
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _init(runner)
        result = _invoke(
            runner,
            ["ai", "providers", "set", "api:ollama", "model=llama3.3", "packages=[ollama-client]", "--output", "json"],
        )
    assert result.exit_code == 0, result.stdout + result.stderr
    ((installer, packages),) = installs
    assert installer.name == "pipenv"
    assert installer.env == {"PIPENV_PIPFILE": str(project / "Pipfile")}
    assert packages == ["any-llm-sdk>=1.55", "ollama-client"]
    report = json.loads(result.stdout)
    assert report["install"]["status"] == "installed"


@pytest.mark.parametrize("option", ["--no-install", "--dryrun"])
def test_set_can_skip_installing(fake_any_llm, no_asdf, installs, monkeypatch, option):
    _missing_packages(monkeypatch)
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _init(runner)
        before = _snapshot()
        result = _invoke(runner, ["ai", "providers", "set", "api:anthropic", "model=m", option])
        changed = _snapshot() != before
    assert result.exit_code == 0, result.stdout + result.stderr
    assert not installs
    if option == "--dryrun":
        assert not changed
        assert "Would write" in result.stdout and "Would install any-llm-sdk>=1.55" in result.stdout
    else:
        assert changed
        assert "Didn't install any-llm-sdk>=1.55 (--no-install)." in result.stdout


def test_a_failed_install_says_the_settings_were_saved(fake_any_llm, no_asdf, monkeypatch):

    def fail(installer, packages):
        raise setup.SetupError("pip install failed with exit code 1: no network")

    monkeypatch.setattr(setup, "run_installer", fail)
    _missing_packages(monkeypatch)
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _init(runner)
        result = _invoke(runner, ["ai", "providers", "set", "api:anthropic", "model=m"])
        assert _ai("local/unfurl.yaml") == {"providers": {"api:anthropic": {"model": "m"}}}
    assert result.exit_code == 1
    assert "The settings were saved, but installing any-llm-sdk>=1.55 failed: pip install failed" in result.stdout


def test_set_refuses_an_api_provider_on_old_python(no_asdf, installs, monkeypatch):

    monkeypatch.setattr(providers, "python_too_old", lambda: True)
    monkeypatch.setattr(setup, "python_too_old", lambda: True)
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _init(runner)
        before = _snapshot()
        result = _invoke(runner, ["ai", "providers", "set", "api:anthropic", "model=m"])
        assert _snapshot() == before
    assert result.exit_code != 0
    assert "api:anthropic needs Python 3.11 or later" in plain(result.stderr)
    assert not installs


def test_set_a_cli_installs_nothing_and_warns_when_it_isnt_found(no_asdf, installs, tmp_path):
    runner = CliRunner(mix_stderr=False)
    missing = str(tmp_path / "missing" / "mycli")
    with runner.isolated_filesystem():
        _init(runner)
        result = _invoke(runner, ["ai", "providers", "set", "mycli", f"command={missing} --x"])
        assert _ai("local/unfurl.yaml") == {"providers": {"mycli": {"command": f"{missing} --x"}}}
    assert result.exit_code == 0, result.stdout + result.stderr
    assert f"Warning: {missing} isn't on PATH" in result.stdout
    assert not installs


def test_set_without_a_local_file_fails_and_suggests_shared(no_asdf, tmp_path):
    mycli = _stub(tmp_path, "mycli", READY)
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _init(runner)
        os.remove("local/unfurl.yaml")
        before = _snapshot()
        result = _invoke(runner, ["ai", "providers", "set", "mycli", f"command={mycli}"])
        assert _snapshot() == before
    assert result.exit_code != 0
    assert "use --shared" in plain(result.stderr)


def test_set_keeps_string_settings_as_text_and_reports_bad_yaml(fake_any_llm, no_asdf, installs):
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _init(runner)
        result = _invoke(runner, ["ai", "providers", "set", "api:ollama", "model=5.5"])
        assert result.exit_code == 0, result.stdout + result.stderr
        assert _ai("local/unfurl.yaml")["providers"]["api:ollama"]["model"] == "5.5"
        jinja = "{{ ['mycli'] + (implementation.extra_args['mycli'] | list) }}"
        result = _invoke(runner, ["ai", "providers", "set", "mycli", f"command={jinja}"])
        assert result.exit_code == 0, result.stdout + result.stderr
        assert _ai("local/unfurl.yaml")["providers"]["mycli"]["command"] == jinja
        before = _snapshot()
        result = _invoke(runner, ["ai", "providers", "set", "claude", "extra_flags=[--model, opus"])
        assert _snapshot() == before
    assert result.exit_code == 1
    assert "extra_flags's value isn't valid YAML" in plain(result.stderr)
    assert "Traceback" not in result.stderr


def test_set_refuses_a_nested_secret_in_client_args(fake_any_llm, no_asdf, installs):
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _init(runner)
        before = _snapshot()
        result = _invoke(
            runner,
            ["ai", "providers", "set", "api:anthropic", f"client_args={{default_headers: {{Authorization: {SECRET}}}}}"],
        )
        assert _snapshot() == before
    assert result.exit_code != 0
    message = plain(result.stderr)
    assert "client_args.default_headers.Authorization looks like a credential" in message
    assert SECRET not in result.stdout + result.stderr


def test_the_ai_commands_find_the_project_from_a_subfolder(tmp_path, no_asdf, installs, monkeypatch):
    claude = _stub(tmp_path, "claude", READY)
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        _project(runner, {"executor": ["claude"], "providers": {"claude": {"command": claude}}})
        project = os.getcwd()
        os.makedirs("sub/deep")
        os.chdir("sub/deep")
        check = _invoke(runner, ["ai", "check"])
        listed = _invoke(runner, ["ai", "providers", "--output", "json"])
        saved = _invoke(runner, ["ai", "providers", "set", "mycli", f"command={claude}"])
        os.chdir(project)
        assert _ai("local/unfurl.yaml") == {"providers": {"mycli": {"command": claude}}}
    assert check.exit_code == 0, check.stdout + check.stderr
    assert json.loads(listed.stdout)["executor"] == ["claude"]
    assert saved.exit_code == 0, saved.stdout + saved.stderr


def test_outside_a_project_the_home_project_is_read_but_not_changed(tmp_path, no_asdf, installs):
    claude = _stub(tmp_path, "claude", READY)
    home = tmp_path / "home"
    home.mkdir()
    ai = {"executor": ["claude"], "providers": {"claude": {"command": claude}}}
    (home / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\n"
        f"environments:\n  defaults:\n    ai: {json.dumps(ai)}\n"
    )
    in_home = ["--home", str(home), "ai"]
    set_args = ["providers", "set", "mycli", f"command={claude}", "--shared"]
    runner = CliRunner(mix_stderr=False)
    with runner.isolated_filesystem():
        check = _invoke(runner, [*in_home, "check"])
        listed = _invoke(runner, [*in_home, "providers", "--output", "json"])
        before = _snapshot(home)
        refused = _invoke(runner, [*in_home, *set_args])
        assert _snapshot(home) == before
        named = _invoke(runner, [*in_home, *set_args, "--ensemble", str(home)])
        homeless = _invoke(runner, ["ai", "check"])
    assert check.exit_code == 0, check.stdout + check.stderr
    assert json.loads(listed.stdout)["executor"] == ["claude"]
    assert refused.exit_code == 1
    assert "name one with --ensemble" in plain(refused.stderr)
    assert named.exit_code == 0, named.stdout + named.stderr
    assert "mycli" in _ai(str(home / "unfurl.yaml"))["providers"]
    assert homeless.exit_code == 1
    assert "Can't find an Unfurl ensemble or project" in plain(homeless.stderr)


def test_the_ai_commands_import_after_an_ensemble_is_loaded() -> None:
    """Loading an ensemble leaves tosca in runtime mode, where a DSL class's Eval default is a plain dict."""
    code = "import unfurl, tosca; tosca.global_state.mode = 'runtime'; import unfurl.ai.check"
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
