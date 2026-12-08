"""The AGENTS.md `unfurl init` writes for a project, and `unfurl ai agents.md`."""

import json
import os
import re

import pytest
from click.testing import CliRunner

# names in AGENTS.md that only exist once a job has run
WRITTEN_BY_JOBS = {"status", "jobs", "changes", "planned/", "active/", "failed/"}
# folders that can hold secrets, which a project may not have
SECRET_FOLDERS = {"local/", "secrets/", "~/.unfurl_home"}
# settings in unfurl.yaml, not files
SETTINGS = {"cloudmaps"}


def _invoke(runner, args, env=None):
    from unfurl.__main__ import cli

    return runner.invoke(cli, args, env=dict(env or {}, UNFURL_HOME=""), catch_exceptions=False)


def _init(runner, *args, env=None):
    result = _invoke(runner, ["init", *args], env)
    assert result.exit_code == 0, result.output
    return result


def _read(path):
    with open(path) as f:
        return f.read()


def test_init_writes_agents_md_and_no_agents_md_skips_it():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _init(runner, "p1")
        _init(runner, "p2", "--no-agents-md")
        assert os.path.isfile("p1/AGENTS.md")
        assert not os.path.exists("p2/AGENTS.md")
        # init commits it with the rest of the new project
        from unfurl.repo import Repo

        repo = Repo.find_containing_git_repo("p1")
        assert "AGENTS.md" in repo.repo.git.ls_files().splitlines()


def test_the_home_project_and_a_clone_get_none(tmp_path):
    runner = CliRunner()
    with runner.isolated_filesystem():
        from unfurl.__main__ import cli

        home = str(tmp_path / "home")
        result = runner.invoke(
            cli, ["init", "--mono", "p1", "--no-agents-md"], env=dict(UNFURL_HOME=home)
        )
        assert result.exit_code == 0, result.output
        assert os.path.isfile(os.path.join(home, "unfurl.yaml"))
        assert not os.path.exists(os.path.join(home, "AGENTS.md"))
        result = _invoke(runner, ["clone", "p1", "p3"])
        assert result.exit_code == 0, result.output
        assert os.path.isfile("p3/unfurl.yaml")
        assert not os.path.exists("p3/AGENTS.md")


def test_a_skeletons_own_template_wins(tmp_path):
    skeleton = tmp_path / "myskeleton"
    skeleton.mkdir()
    (skeleton / "AGENTS.md.j2").write_text("Custom notes{% if has_local %} with local{% endif %}\n")
    runner = CliRunner()
    with runner.isolated_filesystem():
        _init(runner, "p1", "--skeleton", str(skeleton))
        assert _read("p1/AGENTS.md") == "Custom notes with local\n"


def _cli_commands():
    from unfurl.__main__ import cli

    import click

    with click.Context(cli) as ctx:
        return set(cli.list_commands(ctx))


@pytest.mark.parametrize("args", [[], ["--mono"]])
def test_every_name_in_agents_md_exists(args):
    runner = CliRunner()
    with runner.isolated_filesystem():
        _init(runner, "p1", *args)
        text = _read("p1/AGENTS.md")
        names = re.findall(r"`([^`]+)`", text)
        assert names
        commands = _cli_commands()
        files = [
            os.path.relpath(os.path.join(root, name), "p1")
            for root, dirs, filenames in os.walk("p1")
            for name in dirs + filenames
        ]
        for name in names:
            if name.startswith("unfurl "):
                words = name.split()
                assert words[1] in commands, name
                if words[1] == "ai":
                    assert _invoke(runner, [*words[1:3], "--help"]).exit_code == 0, name
            elif name in WRITTEN_BY_JOBS | SECRET_FOLDERS | SETTINGS:
                continue
            elif name == "unfurl":
                import unfurl

                skill = os.path.join(os.path.dirname(unfurl.__file__), "ai", "skills", name)
                assert os.path.isdir(skill)
            elif name == "ensemble.yaml":
                # the ensembles are wherever unfurl.yaml lists them
                assert any(found.endswith(os.sep + name) for found in files), sorted(files)
            else:
                # the rest are the project's own, in its folder
                assert os.path.exists(os.path.join("p1", name)), (name, sorted(files))


def test_agents_md_writes_a_missing_file_and_leaves_one_alone():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _init(runner, "p1", "--no-agents-md")
        os.chdir("p1")
        result = _invoke(runner, ["ai", "agents.md"])
        assert result.exit_code == 0, result.output
        assert "Wrote" in result.output
        written = _read("AGENTS.md")
        assert written.startswith("# Notes for AI agents")
        with open("AGENTS.md", "w") as f:
            f.write("Our own notes\n")
        result = _invoke(runner, ["ai", "agents.md"])
        assert result.exit_code == 0, result.output
        assert _read("AGENTS.md") == "Our own notes\n"
        assert "already exists, so it wasn't changed" in result.output
        assert written in result.output
        result = _invoke(runner, ["ai", "agents.md", "--force", "--output", "json"])
        assert json.loads(result.output)["status"] == "overwritten"
        assert _read("AGENTS.md") == written


def test_agents_md_warns_about_a_claude_md_without_the_import():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _init(runner, "p1")
        os.chdir("p1")
        with open("CLAUDE.md", "w") as f:
            f.write("# Our notes\n")
        result = _invoke(runner, ["ai", "agents.md"])
        assert "Claude Code reads only CLAUDE.md" in result.output
        assert _read("CLAUDE.md") == "# Our notes\n"
        with open("CLAUDE.md", "w") as f:
            f.write("@AGENTS.md\n")
        result = _invoke(runner, ["ai", "agents.md"])
        assert "CLAUDE.md" not in result.output


def test_the_reference_has_claude_permissions():
    from unfurl.ai.agents_md import claude_rules

    rules = claude_rules()
    assert rules["permissions"]["ask"]
    assert rules["env"] == {"UNFURL_PROMPT_EXECUTOR": "caller"}


def test_permissions_claude_creates_and_merges_the_settings():
    from unfurl.ai.agents_md import claude_rules

    rules = claude_rules()
    runner = CliRunner()
    with runner.isolated_filesystem():
        _init(runner, "p1")
        os.chdir("p1")
        result = _invoke(runner, ["ai", "agents.md", "--permissions", "claude"])
        assert result.exit_code == 0, result.output
        created = json.loads(_read(".claude/settings.json"))
        assert created["permissions"] == rules["permissions"]
        assert created["env"] == {"UNFURL_PROMPT_EXECUTOR": "caller"}
        assert "Added UNFURL_PROMPT_EXECUTOR=caller" in result.output

        existing = {
            "model": "opus",
            "env": {"UNFURL_PROMPT_EXECUTOR": "agent"},
            "permissions": {
                "allow": ["Bash(ls *)", "Bash(unfurl status *)"],
                "deny": ["Bash(rm *)"],
            },
        }
        with open(".claude/settings.json", "w") as f:
            json.dump(existing, f)
        result = _invoke(runner, ["ai", "agents.md", "--permissions", "claude"])
        assert result.exit_code == 0, result.output
        merged = json.loads(_read(".claude/settings.json"))
    assert merged["model"] == "opus"
    assert merged["env"] == {"UNFURL_PROMPT_EXECUTOR": "agent"}
    assert merged["permissions"]["deny"] == ["Bash(rm *)"]
    allow = merged["permissions"]["allow"]
    assert allow[:2] == ["Bash(ls *)", "Bash(unfurl status *)"]
    assert sorted(allow) == sorted(set(allow))  # nothing twice
    assert set(rules["permissions"]["allow"]) <= set(allow)
    assert merged["permissions"]["ask"] == rules["permissions"]["ask"]
    assert "Added UNFURL_PROMPT_EXECUTOR" not in result.output


def test_permissions_agy_prints_and_writes_nothing(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    runner = CliRunner()
    with runner.isolated_filesystem():
        _init(runner, "p1")
        os.chdir("p1")
        before = set(os.listdir("."))
        result = _invoke(runner, ["ai", "agents.md", "--permissions", "agy"], env=dict(HOME=str(home)))
        assert set(os.listdir(".")) == before
    assert result.exit_code == 0, result.output
    assert os.listdir(home) == []
    assert "~/.gemini/antigravity-cli/settings.json" in result.output
    assert "command(unfurl status)" in result.output


def test_permissions_codex_writes_the_project_files():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _init(runner, "p1")
        os.chdir("p1")
        result = _invoke(runner, ["ai", "agents.md", "--permissions", "codex"])
        assert result.exit_code == 0, result.output
        config = _read(".codex/config.toml")
        rules = _read(".codex/rules/unfurl.rules")
        assert 'UNFURL_PROMPT_EXECUTOR = "caller"' in config
        assert "prefix_rule(" in rules
        result = _invoke(runner, ["ai", "agents.md", "--permissions", "codex"])
        assert _read(".codex/config.toml") == config
        assert _read(".codex/rules/unfurl.rules") == rules
        assert "already has the rules" in result.output


def test_init_leaves_an_existing_agents_md_alone(tmp_path):
    from unfurl.ai.agents_md import write_agents_md

    (tmp_path / "AGENTS.md").write_text("Our own notes\n")
    write_agents_md(str(tmp_path))
    assert (tmp_path / "AGENTS.md").read_text() == "Our own notes\n"


def test_permissions_claude_with_bad_settings_fails_before_writing():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _init(runner, "p1", "--no-agents-md")
        os.chdir("p1")
        os.mkdir(".claude")
        with open(".claude/settings.json", "w") as f:
            f.write("{not json")
        from unfurl.__main__ import cli

        result = runner.invoke(cli, ["ai", "agents.md", "--permissions", "claude"], env=dict(UNFURL_HOME=""))
        assert result.exit_code == 1
        assert "isn't valid JSON" in result.output
        assert "Traceback" not in result.output
        assert not os.path.exists("AGENTS.md")
        assert _read(".claude/settings.json") == "{not json"


def test_permissions_codex_leaves_a_config_that_sets_the_table_another_way():
    runner = CliRunner()
    with runner.isolated_filesystem():
        _init(runner, "p1")
        os.chdir("p1")
        os.mkdir(".codex")
        config = '[shell_environment_policy]\nset = { FOO = "bar" }\n'
        with open(".codex/config.toml", "w") as f:
            f.write(config)
        result = _invoke(runner, ["ai", "agents.md", "--permissions", "codex"])
        assert result.exit_code == 0, result.output
        assert _read(".codex/config.toml") == config
        assert "Add this to" in result.output
