# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""The ``unfurl ai`` commands."""

import json
import os
import shutil
import sys
from typing import Optional, Tuple

import rich_click as click
from click import Context

from ..localenv import LocalEnv
from ..util import UnfurlError


def _subcommands_hint(path: str) -> str:
    return f'Run "unfurl help {path} COMMAND" for help on one of these commands.'


@click.group(
    short_help="Set up AI agents and providers.", epilog=_subcommands_hint("ai")
)
def ai():
    """Set up the AI agents that run Unfurl, and the AI providers its prompts use."""


def _ai_local_env(ctx: Context, ensemble: str, use_environment: Optional[str]) -> LocalEnv:
    return LocalEnv(
        ensemble,
        ctx.obj.get("home"),
        override_environment=use_environment or "",
        readonly=True,
        can_be_empty=True,
    )


_ENSEMBLE_OPTION = click.option(
    "--ensemble",
    default="",
    type=click.Path(exists=False),
    help="The ensemble or project whose settings to use (default: search the current directory and its parents, then the home project)",
)


@ai.group(
    "providers",
    epilog=_subcommands_hint("ai providers"),
    invoke_without_command=True,
    short_help="List the AI providers prompts can use here, or set one up.",
)
@click.pass_context
@_ENSEMBLE_OPTION
@click.option("--use-environment", default=None, help="Use this environment.", metavar="NAME")
@click.option(
    "--output",
    type=click.Choice(["text", "json"]),
    default="text",
    help="Format of the output (default: text)",
)
def ai_providers(
    ctx: Context, ensemble: str, use_environment: Optional[str], output: str
) -> None:
    """List the AI providers a prompt operation can use in this project, and why each is or isn't available.

    It shows the executor and access cap that apply, and for each provider whether its
    command is installed, or its Python packages are installed and its key is set. It
    names the provider a prompt with access none runs with, and the agent CLI a prompt that needs tools runs with.

    It reads keys as a job does, from your environment with the project environment's
    variables rules and connections applied. It doesn't see a key that only an operation's
    environment sets. It never shows a key's value."""
    if ctx.invoked_subcommand:
        return
    from .check import format_providers, providers_report

    try:
        report = providers_report(
            _ai_local_env(ctx, ensemble, use_environment), ctx.obj.get("prompt_executor")
        )
    except UnfurlError as err:
        raise click.ClickException(str(err))
    if output == "json":
        click.echo(json.dumps(report, indent=2))
    else:
        click.echo(format_providers(report))


@ai_providers.command("set", short_help="Set up a provider for this project.")
@click.pass_context
@click.argument("provider")
@click.argument("settings", nargs=-1, metavar="[KEY=VALUE]...")
@_ENSEMBLE_OPTION
@click.option(
    "--use-environment",
    default=None,
    metavar="NAME",
    help="Write to this environment's ai section. (Default: defaults)",
)
@click.option(
    "--shared",
    is_flag=True,
    help="Write to the project's unfurl.yaml, which is committed, instead of local/unfurl.yaml.",
)
@click.option(
    "--executor",
    "executor_place",
    type=click.Choice(["first", "only", "last"]),
    default=None,
    help="Also put PROVIDER in ai.executor: first, as the only provider, or last.",
)
@click.option("--no-install", is_flag=True, help="Don't install an api: provider's Python packages.")
@click.option("--dryrun", is_flag=True, help="Show what would be written and installed, and change nothing.")
@click.option(
    "--output",
    type=click.Choice(["text", "json"]),
    default="text",
    help="Format of the output (default: text)",
)
def ai_providers_set(
    ctx: Context,
    provider: str,
    settings: Tuple[str, ...],
    ensemble: str,
    use_environment: Optional[str],
    shared: bool,
    executor_place: Optional[str],
    no_install: bool,
    dryrun: bool,
    output: str,
) -> None:
    """Write PROVIDER's settings, like model=claude-opus-5-5, into this project's ai section, and install the Python packages an api: provider needs.

    It writes to local/unfurl.yaml, which isn't committed, unless you give --shared. It
    merges the settings into the provider's entry. A value can be YAML, like
    extra_flags='[--model, opus]'. It refuses a setting that looks like a key or password:
    keep those in the environment or the project's secrets.

    An api: provider gets any-llm-sdk and its packages, installed with pipenv if the active
    virtual environment has a Pipfile beside it, or else with pip. An agent CLI installs
    nothing. It exits with 1 if a setting is invalid, or if writing or installing fails.

    Outside a project, name the project to change with --ensemble."""
    from .check import provider_row
    from .setup import (
        SetupError,
        executor_place as to_place,
        format_set,
        set_provider,
    )

    local_env = LocalEnv(ensemble, ctx.obj.get("home"), can_be_empty=True)
    if not ensemble and not local_env.find_project("."):
        raise click.ClickException(
            "there's no Unfurl project in the current directory or its parents: name one with --ensemble"
            " (naming your home project changes the defaults for all your projects)"
        )
    try:
        report = set_provider(
            local_env,
            provider,
            list(settings),
            shared=shared,
            environment=use_environment,
            executor=to_place(executor_place),
            install=not no_install,
            dryrun=dryrun,
        )
    except SetupError as err:
        raise click.ClickException(str(err))
    if report["saved"] and not provider.startswith("api:"):
        row = provider_row(
            LocalEnv(
                ensemble,
                ctx.obj.get("home"),
                override_environment=use_environment or "",
                readonly=True,
                can_be_empty=True,
            ),
            provider,
        )
        if row["reason"]:
            report["warnings"].append(row["reason"])
    if output == "json":
        click.echo(json.dumps(report, indent=2))
    else:
        click.echo(format_set(report))
    if report["install"]["status"] == "failed":
        ctx.exit(1)


@ai.command("check", short_help="Send a provider a small test prompt.")
@click.pass_context
@click.argument("provider", required=False)
@_ENSEMBLE_OPTION
@click.option("--use-environment", default=None, help="Use this environment.", metavar="NAME")
@click.option(
    "--output",
    type=click.Choice(["text", "json"]),
    default="text",
    help="Format of the output (default: text)",
)
def ai_check(
    ctx: Context,
    provider: Optional[str],
    ensemble: str,
    use_environment: Optional[str],
    output: str,
) -> None:
    """Send a small prompt through PROVIDER, or the provider a prompt with access none runs with, and show the reply.

    The prompt runs as a job's prompt operation does, with this project's settings,
    access cap and keys. Nothing is saved. It makes a real call, which an API provider
    may bill. It exits with 1 if the prompt fails."""
    from .check import (
        CallerModeError,
        format_check,
        run_check,
    )

    try:
        report = run_check(
            _ai_local_env(ctx, ensemble, use_environment),
            provider,
            ctx.obj.get("prompt_executor"),
        )
    except (CallerModeError, UnfurlError) as err:
        raise click.ClickException(str(err))
    except ValueError as err:
        raise click.BadParameter(str(err), param_hint="PROVIDER")
    if output == "json":
        click.echo(json.dumps(report, indent=2))
    else:
        click.echo(format_check(report))
    if not report["ok"]:
        ctx.exit(1)


@ai.command("agents.md", short_help="Write this project's AGENTS.md for AI agents.")
@click.pass_context
@_ENSEMBLE_OPTION
@click.option("--force", is_flag=True, help="Replace the project's AGENTS.md if it has one.")
@click.option(
    "--permissions",
    "permissions_client",
    type=click.Choice(["claude", "agy", "codex"]),
    default=None,
    help="Also add the rules for running Unfurl to this agent's settings.",
)
@click.option(
    "--output",
    type=click.Choice(["text", "json"]),
    default="text",
    help="Format of the output (default: text)",
)
def ai_agents_md(
    ctx: Context, ensemble: str, force: bool, permissions_client: Optional[str], output: str
) -> None:
    """Write an AGENTS.md that tells AI agents how to work in this project.

    If the project already has one, it leaves the file alone and prints the text to merge
    by hand; --force replaces it. It warns if the project has a CLAUDE.md that doesn't
    import @AGENTS.md, since Claude Code then reads only CLAUDE.md.

    --permissions claude adds the permission rules for running Unfurl to the project's
    .claude/settings.json, keeping the rules already there. codex gets them in the
    project's .codex folder. agy's settings are in your home directory, so the command
    prints the rules for you to add."""
    from .agents_md import add_permissions, agents_md, check_permissions, client, format_report

    local_env = LocalEnv(ensemble, ctx.obj.get("home"), readonly=True, can_be_empty=True)
    project = local_env.project
    if not project:
        raise click.ClickException("there's no Unfurl project here")
    try:
        target = client(permissions_client) if permissions_client else None
        if target:
            check_permissions(project.projectRoot, target)
        report = agents_md(project.projectRoot, force)
        if target:
            report["permissions"] = add_permissions(project.projectRoot, target)
    except UnfurlError as err:
        raise click.ClickException(str(err))
    if output == "json":
        click.echo(json.dumps(report, indent=2))
    else:
        click.echo(format_report(report))


@ai.group(
    short_help="Manage the agent skill for running Unfurl.",
    epilog=_subcommands_hint("ai skill"),
)
def skill():
    """Manage the unfurl skill, which teaches an AI agent to run Unfurl."""


@skill.command("install")
@click.option(
    "--target",
    type=click.Path(file_okay=False),
    help="Directory to install the skill in. (Default: ~/.claude/skills/unfurl)",
)
@click.option(
    "--project",
    is_flag=True,
    help="Install it in the current project's .claude/skills/unfurl instead.",
)
@click.option(
    "--copy",
    is_flag=True,
    help="Copy the skill instead of linking to it.",
)
def skill_install(target: Optional[str], project: bool, copy: bool) -> None:
    """Install the unfurl skill in an agent's skills directory, replacing an older install.

    It installs a symlink to the skill in this Unfurl's package, so the skill changes when
    you upgrade Unfurl. --copy copies the skill instead. If it can't create the symlink, as
    on Windows without the privilege to, it copies the skill and says so."""
    if target and project:
        raise click.UsageError("use --target or --project, not both")
    source = os.path.abspath(os.path.join(os.path.dirname(__file__), "skills", "unfurl"))
    if project:
        target = os.path.join(".claude", "skills", "unfurl")
    elif not target:
        target = os.path.join(os.path.expanduser("~"), ".claude", "skills", "unfurl")
    target = os.path.abspath(target)
    if os.path.realpath(target) == os.path.realpath(source) and not os.path.islink(target):
        raise click.ClickException(f"{target} is the skill's source, so it won't be replaced")
    _remove_skill_install(target)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    if not copy:
        try:
            os.symlink(source, target, target_is_directory=True)
        except (OSError, NotImplementedError) as err:
            click.echo(f"Couldn't create a symlink ({err}), so copying the skill instead.")
        else:
            click.echo(f"Linked {target} to the unfurl skill in {source}")
            return
    shutil.copytree(source, target)
    click.echo(f"Copied the unfurl skill to {target}")


def _remove_skill_install(target: str) -> None:
    if os.path.islink(target):
        os.unlink(target)
    elif os.path.isdir(target):
        if os.listdir(target) and not os.path.isfile(os.path.join(target, "SKILL.md")):
            raise click.ClickException(
                f"{target} isn't empty and doesn't hold a skill, so it won't be replaced"
            )
        shutil.rmtree(target)


@ai.command("mcp", short_help="Run an MCP server, so a chat client can use this project.")
@click.option(
    "--project",
    default=".",
    type=click.Path(exists=True),
    help="The project whose ensembles the client can use (default: search the current directory and its parents)",
)
@click.option(
    "--read-only",
    default=False,
    is_flag=True,
    help="Leave out the tools that plan, run and cancel jobs.",
)
def ai_mcp(project: str, read_only: bool) -> None:
    """Run an MCP server for one project, on standard input and output.

    A chat client without a shell starts it. Its tools show the project's ensembles, their
    status, jobs and pending steps, search its cloud map, and plan, run and cancel jobs. An
    agent with a shell needs the skill instead: see "unfurl ai skill install".

    You approve each job that the chat plans in a terminal, with "unfurl job approve". To approve
    jobs in the chat instead, set approve_jobs to chat in the ai section of your home project's
    environment. Then set your client to ask before each run_job call, and turn off any mode that
    runs tools without asking, such as auto mode: Unfurl can't tell whether you approved a plan.

    It needs Python 3.11 or later."""
    if sys.version_info < (3, 11):
        raise click.ClickException("unfurl ai mcp needs Python 3.11 or later")
    from .mcp_server import create_server

    create_server(project, read_only).run()


@ai.command("docs", short_help="Print the path of the user docs for this Unfurl.")
@click.pass_context
@click.argument("page", required=False)
def ai_docs(ctx: Context, page: Optional[str]) -> None:
    """Print the path of the folder that holds the user docs for this version of Unfurl, or of PAGE in it.

    The docs are the documentation site's reStructuredText and Markdown pages, with the
    examples they include in examples/. PAGE can leave out its extension, as in
    "unfurl ai docs jobs". It prints paths, not the pages. It exits with 1 if this
    install of Unfurl has no docs, or if there's no page named PAGE."""
    from .user_docs import find_docs_dir, find_page, list_pages

    package_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    docs_dir = find_docs_dir(package_dir)
    if not docs_dir:
        missing = os.path.join(package_dir, "docs")
        click.echo(
            f"This install of Unfurl has no docs: {missing} doesn't exist."
            " Read them at https://docs.unfurl.run",
            err=True,
        )
        ctx.exit(1)
    if not page:
        click.echo(docs_dir)
        return
    path = find_page(docs_dir, page)
    if not path:
        click.echo(f'There\'s no page named "{page}". The pages are:', err=True)
        for name in list_pages(docs_dir):
            click.echo(f"  {name}", err=True)
        ctx.exit(1)
    click.echo(path)
