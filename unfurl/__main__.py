#!/usr/bin/env python
# Copyright (c) 2020 Adam Souzis
# SPDX-License-Identifier: MIT
"""
Applies a Unfurl ensemble

For each configuration, run it if required, then record the result
"""

import errno
import functools
import getpass
import io
import json
import logging
import os
import os.path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import contextlib
import sys
import traceback
from pathlib import Path
from types import FrameType
from typing import (
    Any,
    Callable,
    ContextManager,
    Dict,
    Optional,
    List,
    Tuple,
    Union,
    TYPE_CHECKING,
)
from click import Context
from click.core import ParameterSource
from rich_click.utils import OptionGroupDict, CommandGroupDict
from typing_extensions import Protocol


_debugger_started = False


def _try_debugger():
    global _debugger_started
    debug = os.getenv("DEBUGPY") or os.getenv("UNFURL_DEBUGPY")
    if debug and not _debugger_started:
        import debugpy

        port = int(debug)
        _debugger_started = True
        debugpy.listen(port if port > 1 else 5678)
        debugpy.wait_for_client()


from . import (
    DefaultNames,
    __version__,
    semver_prerelease,
    get_home_config_path,
    is_version_unreleased,
)
from . import init as initmod
from . import approval, job_cli
from . import logs, version_tuple
from .detach import DetachedCaller, run_detached
from .job import start_job, Job
from .jobruns import RunFile, interrupted_job
from .projectpaths import Folders
from .localenv import LocalEnv, Project
from .ai import cli as ai_cli
from .cloudmap import cli as cloudmap_cli
from .logs import Levels, is_sensitive
from .result import serialize_value, to_plain
from .runtime import TopologyInstance, get_nested_root
from .support import Status
from .util import (
    UnfurlBadDocumentError,
    UnfurlError,
    filter_env,
    get_package_digest,
    is_relative_to,
)

import rich_click as click

# see https://github.com/ewels/rich-click/blob/main/docs/documentation/configuration.md
click.rich_click.STYLE_METAVAR = "dark_orange"
click.rich_click.STYLE_OPTION_ENVVAR = "dim dark_orange"
click.rich_click.STYLE_OPTION = "green"
click.rich_click.STYLE_COMMAND = "bold green"
if os.environ.get("PY_COLORS") == "0":
    click.rich_click.COLOR_SYSTEM = None  # disable colors
click.rich_click.OPTION_ENVVAR_FIRST = False
click.rich_click.ENVVAR_STRING = "(${})"
# rich-click's default metavar pattern, `<[^>]+>`, colours everything from a
# filter's `<:` to the next `:>`
click.rich_click.HIGHLIGHTER_PATTERNS = [
    r"(^|[^\w\-])(?P<switch>-([^\W0-9][\w\-]*\w|[^\W0-9]))",
    r"(^|[^\w\-])(?P<option>--([^\W0-9][\w\-]*\w|[^\W0-9]))",
    r"(?P<metavar><[A-Za-z][\w\-]*>)",
]
click.rich_click.HIGHLIGHTER = None  # else its default overrides the patterns
click.rich_click.OPTION_GROUPS = {
    "unfurl": [
        {
            "name": "Global Options",
            "options": [
                "--home",
                "--runtime",
                "--no-runtime",
                "--check-upstream",
                "--version-check",
                "--no-version-check",
                "--tmp",
                "--help",
            ],
        },
        {
            "name": "Logging",
            "options": ["--verbose", "--quiet", "--loglevel", "--logfile"],
        },
    ],
}


if TYPE_CHECKING:
    from _typeshed import ReadableBuffer
    from .repo import RepoView
    from .yamlmanifest import YamlManifest

_latestJobs: List[Optional[Job]] = []  # for testing
_args: List[str] = []  # for testing


def _closure_vars(func) -> Dict[str, Any]:
    # like inspect.getclosurevars(func).nonlocals, without disassembling func, which slowed every command
    return {
        name: cell.cell_contents
        for name, cell in zip(func.__code__.co_freevars, func.__closure__ or ())
    }


def _get_option_names(options):
    option_names = []
    for o in options:
        nonlocals = _closure_vars(o)
        names = nonlocals.get("param_decls")
        if names:
            option_names.append(names[0])
        elif "options" in nonlocals:  # nested option_group
            option_names.extend(_get_option_names(nonlocals["options"]))
    return option_names


def _group_options(func, options, rich_group=None):
    # options are a list of click decorator closures
    if func and rich_group:
        option_names = _get_option_names(options)
        groups = click.rich_click.OPTION_GROUPS.setdefault(
            "unfurl " + func.__name__, []
        )
        for group in groups:
            if group["name"] == rich_group:
                group["options"] = sorted(set(group["options"] + option_names))
                break
        else:
            groups.append(OptionGroupDict(name=rich_group, options=option_names))


def option_group(*options, rich_group=None):
    # helper to reuse option decorators and set rich_click groups
    return lambda func: _group_options(func, options, rich_group) or functools.reduce(
        lambda a, b: b(a), options, func
    )


def _validate_prompt_executor(ctx, param, value: str) -> str:
    from .ai.providers import check_executor

    try:
        check_executor(value)
    except ValueError as err:
        raise click.BadParameter(str(err))
    return value


globalOptions = option_group(
    click.option(
        "--prompt-executor",
        callback=_validate_prompt_executor,
        envvar="UNFURL_PROMPT_EXECUTOR",
        show_envvar=True,
        default="agent",
        metavar="agent|caller|PROVIDER [ARGS]",
        help='How to run prompt operations. "agent" runs each with the first available provider in the environment\'s ai.executor list, or else an agent CLI; "caller" hands each prompt to whoever ran the command as a pending step (see "unfurl steps"); a provider with optional arguments, like "codex" or "claude --model opus", runs that agent CLI for every prompt, with the arguments added to its command. An api: provider, like "api:anthropic model=claude-opus-5-5", calls the model\'s API, and takes model= and api_base= settings. (Default: agent)',
    ),
    click.option(
        "--home",
        envvar="UNFURL_HOME",
        show_envvar=True,
        type=click.Path(exists=False),
        help="Path to .unfurl_home (Use '' to ignore default home)",
    ),
    click.option(
        "--runtime",
        envvar="UNFURL_RUNTIME",
        show_envvar=True,
        help="Use the given runtime",
    ),
    click.option(
        "--no-runtime",
        envvar="UNFURL_NORUNTIME",
        show_envvar=True,
        default=False,
        is_flag=True,
        help="Ignore runtime settings",
    ),
    click.option(
        "-v",
        "--verbose",
        count=True,
        metavar="",
        help="Verbose mode (-vv or -vvv for more)",
    ),
    click.option(
        "-q",
        "--quiet",
        default=False,
        is_flag=True,
        help="Only output critical errors to the stdout",
    ),
    click.option(
        "--logfile",
        default=None,
        envvar="UNFURL_LOGFILE",
        show_envvar=True,
        help="Log messages to file (at DEBUG level)",
    ),
    click.option(
        "--tmp",
        envvar="UNFURL_TMPDIR",
        show_envvar=True,
        type=click.Path(exists=True),
        help="Directory for saving temporary files",
    ),
    click.option(
        "--loglevel",
        envvar="UNFURL_LOGGING",
        show_envvar=True,
        help="One of trace debug verbose warning info error critical (overrides -v)",
    ),
    click.option(
        "--version-check",
        envvar="UNFURL_VERSION_CHECK",
        help="Abort if the runtime's Unfurl is older than the given version",
    ),
    click.option(
        "--no-version-check",
        is_flag=True,
        help="Skip the Unfurl version check when invoking the runtime.",
    ),
    click.option(
        "--skip-upstream-check",
        default=True,
        is_flag=True,
        show_envvar=True,
        help="Skip pulling latest upstream changes from existing repositories.",
        hidden=True,
    ),
    click.option(
        "--check-upstream",
        default=False,
        is_flag=True,
        envvar="UNFURL_CHECK_UPSTREAM",
        show_envvar=True,
        help="Pull latest upstream changes from existing repositories.",
    ),
)


# the help message is only visible in docs
@click.group("Deploy Commands", help="See `Jobs and Workflows`.")
@globalOptions
@click.pass_context
def deploy_cli(
    ctx,
    **kw,
):
    return _cli(ctx, **kw)


@click.group("Project Commands")
@click.pass_context
def project_cli(
    ctx,
    **kw,
):
    return _cli(ctx, **kw)


@click.group("Utility Commands")
@click.pass_context
def utility_cli(
    ctx,
    **kw,
):
    return _cli(ctx, **kw)


@click.group("Info Commands")
@click.pass_context
def info_cli(
    ctx,
    **kw,
):
    return _cli(ctx, **kw)


def _cli(
    ctx,
    verbose=0,
    quiet=False,
    loglevel=None,
    tmp=None,
    version_check=None,
    skip_upstream_check=True,
    check_upstream=False,
    home=None,
    **kw,
):
    """A command line tool for deploying services and applications."""
    _try_debugger()
    # ensure that ctx.obj exists and is a dict (in case `_cli()` is called
    # by means other than the `if` block below
    ctx.ensure_object(dict)
    kw["_user_logfile"] = kw.get("logfile") or ""
    if ctx.get_parameter_source("prompt_executor") == ParameterSource.DEFAULT:
        # so the environment's ai.executor setting applies
        del kw["prompt_executor"]
    if not kw.get("logfile"):
        kw["logfile"] = logs.get_tmplog_path()
    ctx.obj.update(kw)
    if tmp is not None:
        os.environ["UNFURL_TMPDIR"] = tmp
    if home is not None:
        os.environ["UNFURL_HOME"] = home
    if check_upstream:
        os.environ["UNFURL_SKIP_UPSTREAM_CHECK"] = ""
    elif skip_upstream_check:
        os.environ["UNFURL_SKIP_UPSTREAM_CHECK"] = "1"
    effective_log_level = detect_log_level(loglevel, quiet, verbose)
    ctx.obj["verbose"] = detect_verbose_level(effective_log_level)
    logs.add_log_file(kw["logfile"], effective_log_level)
    logs.set_console_log_level(effective_log_level)
    logging.debug("initialized logging")

    if version_check and version_tuple() < version_tuple(version_check):
        logging.error(
            "Current unfurl version %s older than expected version %s",
            __version__(True),
            version_check,
        )
        if is_version_unreleased(version_check):
            msg = f"{sys.executable} -m pip install -U 'git+https://github.com/onecommons/unfurl.git#egg=unfurl'"
        else:
            msg = f"{sys.executable} -m pip install -U unfurl=={version_check}"
        logging.error(
            "Use --no-version-check to ignore or run this command to upgrade: \n %s",
            msg,
        )
        raise click.Abort()


def detect_log_level(loglevel: Optional[str], quiet: bool, verbose: int) -> Levels:
    if quiet:
        effective_log_level = Levels.CRITICAL
    else:
        loglevel_env = os.getenv("UNFURL_LOGGING")
        if loglevel_env:
            effective_log_level = Levels[loglevel_env.upper()]
        else:
            levels = [Levels.INFO, Levels.VERBOSE, Levels.DEBUG, Levels.TRACE]
            effective_log_level = levels[min(verbose, 3)]
    if loglevel:
        effective_log_level = Levels[loglevel.upper()]
    return effective_log_level


def detect_verbose_level(effective_log_level: Levels) -> int:
    if effective_log_level is Levels.VERBOSE:
        verbose = 1
    elif effective_log_level is Levels.DEBUG:
        verbose = 2
    elif effective_log_level is Levels.TRACE:
        verbose = 3
    elif effective_log_level is Levels.CRITICAL:
        verbose = -1
    else:
        verbose = 0
    return verbose


job_control_group_label = "Job Control Options"
job_filter_group_label = None  # "Filter options"

stepResultOption = click.option(
    "--step-result",
    "step_result",
    multiple=True,
    metavar="STEP=JSON|STEP=@FILE",
    help='Report the result of a pending step as JSON (see "unfurl steps"). Repeatable.',
)

def _validate_budget(ctx, param, value: Tuple[str, ...]) -> Tuple[str, ...]:
    from .job import parse_budgets

    try:
        parse_budgets(value)
    except ValueError as err:
        raise click.BadParameter(str(err))
    return value


budgetOption = click.option(
    "--budget",
    "budget",
    multiple=True,
    callback=_validate_budget,
    envvar="UNFURL_BUDGET",
    show_envvar=True,
    metavar="METER=AMOUNT",
    help='Pause tasks that consume METER once the job reaches AMOUNT of it, e.g. "input_tokens=40000" or "cost_usd=2". Repeatable.',
)

jobexitcodeOption = click.option(
    "--jobexitcode",
    type=click.Choice(["abort", "error", "degraded", "never"]),
    default="never",
    help="Set exit code to 64 if job ends at given status, or 65 if it ends with tasks waiting for a result. With abort, only if the job or plan couldn't go ahead. An unexpected error, or a job stopped by --dirty or --expect-plan, always exits with 64. (Default: never)",
)

eventsOption = click.option(
    "--events",
    metavar="FILE",
    envvar="UNFURL_EVENTS",
    show_envvar=True,
    type=click.Path(dir_okay=False),
    help="Write the job's events to this file, one JSON object per line, as they happen. (Default: a file next to the job's log, when the job ends)",
)

expectPlanOption = click.option(
    "--expect-plan",
    metavar="DIGEST",
    help='Only run the job if its plan is the one that "unfurl plan" printed this digest for. Otherwise, exit with 64.',
)

def _parse_expected_tasks(ctx, param, value: Optional[str]) -> Optional[List[str]]:
    if value is None:
        return None
    try:
        tasks = json.loads(value)
    except ValueError as err:
        raise click.BadParameter(str(err))
    if not isinstance(tasks, list):
        raise click.BadParameter("it isn't a JSON list")
    return tasks


# for "unfurl ai mcp": like --expect-plan, with the list of tasks that the user approved
expectTasksOption = click.option(
    "--expect-tasks", metavar="JSON", callback=_parse_expected_tasks, hidden=True
)

# for "unfurl job approve": always ask, and show the chat's request that has this hash
approvalRequestOption = click.option("--approval-request", metavar="HASH", hidden=True)

readonlyJobControlOptions = option_group(
    eventsOption,
    click.option(
        "--dryrun",
        default=False,
        is_flag=True,
        help="Do not modify anything, just do a dry run.",
    ),
    click.option(
        "--commit",
        default=False,
        is_flag=True,
        help="Commit modified files to the ensemble repository. (Default: false)",
    ),
    click.option(
        "--push",
        default=False,
        is_flag=True,
        help="Push after committing. (Default: false)",
    ),
    click.option(
        "--dirty",
        type=click.Choice(["abort", "ok", "auto"]),
        default="auto",
        help="Whether to run the job if the project's repositories have uncommitted files. Files that jobs write, such as the ensemble, don't count. auto aborts only with --commit. (Default: auto)",
    ),
    click.option("-m", "--message", help="commit message to use"),
    jobexitcodeOption,
    click.option(
        "--timeout",
        type=float,
        default=0,
        help="Abort the job after this many seconds. 0 means no timeout. (Default: 0)",
    ),
    stepResultOption,
    budgetOption,
    click.option(
        "--run-until",
        "run_until",
        metavar="TASK_ID",
        help='Stop after the task with this ID (see "unfurl plan"); the tasks after it are paused, and rerunning the same command continues.',
    ),
    click.option(
        "--step",
        default=False,
        is_flag=True,
        help="Run the next uncompleted task, then pause the job.",
    ),
    click.option(
        "--interactive",
        default=False,
        is_flag=True,
        help="Ask before each task whether to run it, pause the rest, skip it or run all the rest.",
    ),
    click.option(
        "--detach",
        default=False,
        is_flag=True,
        help='Run the job in the background, so it goes on if this shell ends. Prints the job\'s ID and exits once it runs. Follow it with "unfurl job".',
    ),
    expectPlanOption,
    expectTasksOption,
    approvalRequestOption,
    rich_group=job_control_group_label,
)
jobControlOptions = option_group(
    readonlyJobControlOptions,
    click.option(
        "-a",
        "--approve",
        envvar="UNFURL_APPROVE",
        show_envvar=True,
        default=False,
        is_flag=True,
        help="Don't prompt for approval to apply changes.",
    ),
    rich_group=job_control_group_label,
)
allButRunJobOptions = option_group(
    click.option("--template", help="TOSCA template to target."),
    click.option(
        "--force",
        default=False,
        is_flag=True,
        help="(Re)run operation regardless of instance's status or state. "
        "After an --instance, applies only to that instance.",
    ),
    click.option(
        "--ignore-dependency",
        multiple=True,
        metavar="NAME",
        help="Run operations even if the instance NAME they depend on isn't ready (multiple times ok). "
        "After an --instance, applies only to that instance.",
    ),
    rich_group=job_filter_group_label,
)
dangerouslyShowSecretsOption = click.option(
    "--dangerously-show-secrets",
    default=False,
    is_flag=True,
    help="Don't redact sensitive values in the query's result.",
)
commonOutputOptions = option_group(
    click.option(
        "--query",
        help="Run the given expression upon job completion; sensitive values in the result are redacted",
    ),
    click.option("--trace", default=0, help="Set the query's trace level"),
    dangerouslyShowSecretsOption,
    click.option(
        "--output",
        type=click.Choice(["text", "json", "none"]),
        default="text",
        help="How to print summary of job run",
    ),
)
allJobOptions = option_group(
    commonOutputOptions,
    click.option(
        "-i",
        "--instance",
        multiple=True,
        help="Instance name to target (multiple times ok).",
    ),
    click.option("--starttime", help="Set the start time of the job."),
    click.option(
        "--use-environment",
        default=None,
        help="Run this job in the given environment.",
        metavar="NAME",
    ),
    click.option(
        "--var",
        nargs=2,
        type=click.Tuple([str, str]),
        multiple=True,
        metavar="NAME VALUE",
        help="Name/value pair to pass to job (multiple times ok).",
    ),
    click.option(
        "--skip-local-install",
        default=False,
        is_flag=True,
        help="Don't install local artifacts.",
    ),
    rich_group="Generic Job Options",
)
commonJobOptions = option_group(
    allJobOptions,
    allButRunJobOptions,
    rich_group="Generic Job Options",
)



class JobCommand(click.RichCommand):
    """A job command whose ``--force`` and ``--ignore-dependency`` options apply
    to the ``--instance`` they follow, or to every instance if they precede them all.
    """

    def parse_args(self, ctx: Context, args: List[str]) -> List[str]:
        original = list(args)
        rest = super().parse_args(ctx, args)
        # click's result doesn't say how repeated options were interleaved
        values, _, order = self.make_parser(ctx).parse_args(original)
        instances = iter(values.get("instance") or [])
        dependencies = iter(values.get("ignore_dependency") or [])
        current = ""
        force: Union[bool, List[str]] = False
        ignore: Dict[str, List[str]] = {}
        for param in order:
            if param.name == "instance":
                current = next(instances)
            elif param.name == "force":
                if not current:
                    force = True
                elif force is False:
                    force = [current]
                elif isinstance(force, list) and current not in force:
                    force.append(current)
            elif param.name == "ignore_dependency":
                ignore.setdefault(current or "*", []).append(next(dependencies))
        ctx.params["force"] = force
        ctx.params["ignore_dependency"] = ignore
        return rest


destroyUnmanagedOption = click.option(
    "--destroyunmanaged",
    default=False,
    is_flag=True,
    help="Include unmanaged instances for consideration when destroying",
)


@deploy_cli.command(short_help="Run and record an ad-hoc command")
@click.pass_context
# @click.argument("action", default="*:upgrade")
@click.option(
    "--ensemble",
    default="",
    type=click.Path(exists=False),
    help="The ensemble to use. (Default: The current project's default ensemble.)",
)
# XXX:
# @click.option(
#     "--append", default=False, is_flag=True, help="add this command to the previous"
# )
# @click.option(
#     "--replace", default=False, is_flag=True, help="replace the previous command"
# )
@click.option("--save", default=False, is_flag=True, help="Save in job history.")
@jobControlOptions
@allJobOptions
@click.option("--host", help="Name of instance to run the command on.")
@click.option("--operation", help="TOSCA operation to run.")
@click.option("--module", help="Ansible module to run. (Default: command)")
@click.argument("cmdline", nargs=-1, type=click.UNPROCESSED)
def run(ctx, instance="root", save=False, cmdline=None, **options):
    """
    Run a TOSCA operation or an ad-hoc shell command in the context of the given ensemble.
    Use "--" to separate the given command line, for example:

    > unfurl run -- echo 'hello!'

    If --host or --module is set, the ansible configurator will be used. e.g.:

    > unfurl run --host=example.com -- echo 'hello!'
    """
    options.update(ctx.obj)
    options["instance"] = instance
    options["cmdline"] = cmdline
    options["skip_save"] = not save
    return _run(options.pop("ensemble"), options, ctx.info_name)


def _get_runtime(options: dict, ensemble_path: Optional[str]) -> Optional[str]:
    runtime = options.get("runtime")
    if runtime:
        return runtime
    else:
        return LocalEnv.get_runtime(ensemble_path, options.get("home"))


def _run(ensemble: Optional[str], options, workflow=None):
    if workflow:
        options["workflow"] = workflow
    _validate_var_option(options.get("var"))

    if not options.get("no_runtime"):
        runtime = _get_runtime(options, ensemble)
        if runtime and runtime != ".":
            if options.get("detach") and not runtime.startswith("venv:"):
                raise click.UsageError(f"--detach can't be used with the runtime {runtime}")
            return _run_remote(runtime, options, ensemble)
    return _run_local(ensemble, options)


def _remote_docker_cmd(
    runtime: str, cmd_line: List[str], local_env: LocalEnv, version_check: List[str]
):
    context = local_env.get_context()
    envvar_filter = context.get("variables") or {}
    for name in ["UNFURL_APPROVE", "UNFURL_LOGGING", "UNFURL_MOCK_DEPLOY"]:
        if name in os.environ:
            envvar_filter[name] = os.environ[name]
    if envvar_filter:
        container_env = filter_env(
            local_env.map_value(envvar_filter, None), addOnly=True
        )
    else:
        container_env = {}
    cmd = DockerCmd(runtime, container_env).build()
    # `container_env` is the filtered set of vars to inject into the container
    # (already encoded into `cmd` as `-e VAR=val` args). The subprocess that
    # *invokes* `docker` needs its own env — at minimum PATH, so non-/usr/bin
    # docker installs (Rancher Desktop, OrbStack, asdf shims, etc.) are
    # findable; without PATH execvp falls back to its compiled-in default
    # (`/usr/bin:/bin:/usr/sbin:/sbin` on macOS) and silently misses them.
    # Inherit a curated handful of host vars rather than the whole os.environ
    # so we don't undo the filter_env intent for the *container* side.
    subprocess_env = {
        k: os.environ[k]
        for k in ("PATH", "HOME", "TERM", "LANG", "LC_ALL", "DOCKER_HOST")
        if k in os.environ
    }
    subprocess_env.update(container_env)
    return subprocess_env, cmd + version_check + cmd_line, False


def _venv(runtime, env):
    if env is None:
        env = os.environ.copy()
    # see virtualenv activate
    env.pop("PYTHONHOME", None)  # unset if set
    runtime = os.path.expanduser(runtime)
    env["VIRTUAL_ENV"] = runtime
    env["PATH"] = os.path.join(runtime, "bin") + os.pathsep + env.get("PATH", "")
    return env


def _remote_cmd(runtime: str, cmd_line: List[str], version_check: List[str]):
    kind, sep, rest = runtime.partition(":")
    if kind == "venv":
        pipfileLocation, sep, unfurlLocation = rest.partition(":")
        return (
            _venv(pipfileLocation, None),
            [
                "python",
                "-m",
                "unfurl",
                "--no-runtime",
            ]
            + version_check
            + cmd_line,
            False,
        )
    else:
        # treat as shell command
        cmd = shlex.split(runtime)
        return (
            None,
            cmd + ["--no-runtime"] + version_check + cmd_line,
            True,
        )


class DockerCmd:
    """Builds command for docker runtime.

    The ``--ci`` flag in the specifier string (e.g.
    ``docker:my/image --ci``) switches to a layout that survives runners
    where ``--user`` maps to a uid with no ``/etc/passwd`` entry and no
    readable ``~/.gitconfig``:

    * cwd is bind-mounted at the same absolute path inside the container
      (rather than at ``/data``), so paths the caller has already resolved
      on the host (``UNFURL_HOME``, project args, etc.) remain valid inside.
    * ``HOME=/tmp`` + ``USER=unfurl`` are injected so ansible's tmp dir,
      ``getpass.getuser()``, and friends don't crash with an unknown uid.
    * Git identity + ``init.defaultBranch=main`` are passed via env vars,
      so ``git commit`` / ``git init`` work without a host gitconfig mount.
    * The user home dir is **not** mounted (it would mask container state
      and re-introduce the uid mismatch).

    Default mode keeps the legacy ``/data`` mount + home dir mount for
    developers running ``unfurl deploy`` with their real credentials.
    """

    CI_FLAG = "--ci"
    NO_CI_FLAG = "--no-ci"
    # Vendor-specific env vars used as a fallback when `CI` itself isn't set.
    # Most modern CI systems also set `CI=true` (which we check first), but
    # a handful of self-hosted runner configs forget to.
    _CI_VENDOR_ENV = (
        "GITHUB_ACTIONS",
        "GITLAB_CI",
        "BUILDKITE",
        "JENKINS_HOME",
        "CIRCLECI",
        "TRAVIS",
        "BITBUCKET_BUILD_NUMBER",
        "DRONE",
    )

    def __init__(self, specifier_string: str, env_vars: dict) -> None:
        self.env_vars = env_vars
        # if running from a development branch use "latest" otherwise the image for this release
        tag = "latest" if len(version_tuple()) > 3 else __version__()
        self.image = self.parse_image(specifier_string, tag)
        docker_args = self.parse_docker_args(specifier_string)
        # Resolution: explicit `--ci` always wins, `--no-ci` always disables,
        # otherwise sniff the environment for CI markers.
        explicit_on = self.CI_FLAG in docker_args
        explicit_off = self.NO_CI_FLAG in docker_args
        if explicit_on:
            self.ci_mode = True
        elif explicit_off:
            self.ci_mode = False
        else:
            self.ci_mode = self._auto_detect_ci()
            if self.ci_mode:
                logging.getLogger("unfurl").info(
                    "docker runtime: CI mode auto-detected from environment "
                    "(pass --no-ci to disable)"
                )
        # Consume the flags so they aren't forwarded to `docker run` (which
        # would reject them as unknown).
        self.docker_args = [
            a for a in docker_args if a not in (self.CI_FLAG, self.NO_CI_FLAG)
        ]

    @classmethod
    def _auto_detect_ci(cls) -> bool:
        """True if the environment looks like CI (no `--ci`/`--no-ci` set).

        Heuristic: ``CI=true`` (set by basically every major CI runner) or
        any of the vendor-specific markers in `_CI_VENDOR_ENV`. We don't
        infer CI from missing tty alone — piped invocations in dev shells
        would false-positive and lose access to ``~/.aws``/``~/.gitconfig``.
        """
        if os.environ.get("CI", "").lower() in ("1", "true", "yes"):
            return True
        return any(os.environ.get(v) for v in cls._CI_VENDOR_ENV)

    @staticmethod
    def parse_image(specifier_string, version):
        strings = specifier_string.split(maxsplit=1)
        image = strings[0]
        image = re.sub(r"^docker:*", "", image)  # remove prefix
        if image:
            if ":" in image:
                return image
            else:
                return f"{image}:{version}"
        # Default to the multi-arch ghcr.io image (built for amd64 + arm64 by
        # .github/workflows/dev_images.yml); the docker.io/onecommons/unfurl
        # tags are amd64-only and would require `--platform=linux/amd64` to
        # run on Apple Silicon and other arm64 hosts.
        return f"ghcr.io/onecommons/unfurl:{version}"

    @staticmethod
    def parse_docker_args(specifier_string):
        strings = specifier_string.split(maxsplit=1)
        if len(strings) == 2:
            return strings[1].split()
        return []

    def build(self) -> list:
        """Prepare command which will be run as subprocess"""

        cmd = ["docker", "run", "--rm"]
        if self.ci_mode:
            cwd = str(Path.cwd())
            cmd += ["-v", f"{cwd}:{cwd}", "-w", cwd]
        else:
            cmd += ["-w", "/data"]
        cmd += ["-u", f"{os.getuid()}:{os.getgid()}"]
        # Need both halves of the tty: -i keeps stdin open (so the
        # container can read prompts), -t allocates a pty (so click's
        # /dev/tty open inside the container resolves). Asymmetric host
        # ttys (e.g., stdout-only) would attach a pty to nothing.
        if sys.stdin.isatty() and sys.stdout.isatty():
            cmd.append("-it")
        cmd.extend(self.env_vars_to_args())
        cmd.extend(self.default_volumes())
        cmd.extend(self.docker_args)
        if self.ci_mode:
            cmd += ["--entrypoint", "unfurl", self.image, "--no-runtime"]
        else:
            cmd += [self.image, "unfurl", "--no-runtime"]
        return cmd

    def env_vars_to_args(self) -> list:
        if self.ci_mode:
            args = [
                "-e",
                "HOME=/tmp",
                "-e",
                "USER=unfurl",
                "-e",
                "GIT_AUTHOR_NAME=unfurl",
                "-e",
                "GIT_AUTHOR_EMAIL=unfurl@example.com",
                "-e",
                "GIT_COMMITTER_NAME=unfurl",
                "-e",
                "GIT_COMMITTER_EMAIL=unfurl@example.com",
                "-e",
                "GIT_CONFIG_COUNT=1",
                "-e",
                "GIT_CONFIG_KEY_0=init.defaultBranch",
                "-e",
                "GIT_CONFIG_VALUE_0=main",
            ]
        else:
            user = getpass.getuser()
            args = [
                "-e",
                f"HOME=/home/{user}",
                "-e",
                f"USER={user}",
            ]
        for k, v in self.env_vars.items():
            args.extend(["-e", f"{k}={v}"])
        return args

    def default_volumes(self) -> list:
        """Volumes for docker command"""
        if self.ci_mode:
            # cwd is mounted in build() (at the same path inside); home is
            # intentionally omitted (would mask container state + reintroduce
            # the uid-mismatch problem ci mode is meant to avoid).
            return ["-v", "/var/run/docker.sock:/var/run/docker.sock"]
        user = getpass.getuser()
        return [
            "-v",
            f"{Path.cwd()}:/data",
            "-v",
            f"{Path.home()}:/home/{user}",
            "-v",
            "/var/run/docker.sock:/var/run/docker.sock",
        ]


def _run_remote(runtime, options, ensemble):
    logger = logging.getLogger("unfurl")
    logger.info('running command remotely on "%s"', runtime)
    cmdLine = _args or sys.argv[1:]
    if _args:  # set by test driver to override command line
        print(f"TESTING: running remote with _args {_args}")

    if options.get("no_version_check"):
        cmdLine.remove("--no-version-check")
        version_check = []
    else:
        version_check = ["--version-check", __version__(True)]

    kind, sep, rest = runtime.partition(":")
    if kind == "docker":
        localEnv = LocalEnv(ensemble, options.get("home"))
        env, remote, shell = _remote_docker_cmd(
            runtime, cmdLine, localEnv, version_check
        )
    else:
        env, remote, shell = _remote_cmd(runtime, cmdLine, version_check)
    logger.debug("executing remote command: %s", remote)
    if options.get("approval_request") is not None:
        rv = approval.run_and_wait(remote, env, shell)
    else:
        rv = subprocess.call(remote, env=env, shell=shell)
    if options.get("standalone_mode") is False:
        return rv
    else:
        sys.exit(rv)


def _redact_query_result(result: object) -> object:
    """Copy a plain ``result`` with its sensitive values replaced by the redacted marker."""
    if not is_sensitive(result):
        return result
    return serialize_value(result, redact=True)


def _print_query(query: str, result: object, show_secrets: bool) -> None:
    click.echo("Query: " + query)
    if result is None:
        click.echo("No results found")
    else:
        click.echo("Result:")
        # resolving the result marks the values its schema declares sensitive
        result = to_plain(result)
        click.echo(result if show_secrets else _redact_query_result(result))


def _print_summary(job: "Job", options) -> str:
    jsonSummary: Any = {}
    text = ""
    summary = options.get("output")
    if summary == "text" and not job.jobOptions.planOnly:
        text = job.print_summary_table()
    elif summary == "json":
        if job.jobOptions.planOnly:
            jsonSummary = job._json_plan_summary()
        else:
            jsonSummary = job.json_summary()

    query = options.get("query")
    show_secrets = bool(options.get("dangerously_show_secrets"))
    result: object = None
    if query:
        result = job.run_query(query, options.get("trace"))
        if summary == "json":
            result = to_plain(result)
            jsonSummary["query"] = query
            jsonSummary["result"] = _redact_query_result(result)
        else:
            _print_query(query, result, show_secrets)
    if jsonSummary:
        # the returned text is saved in the job's log, so it stays redacted
        text = json.dumps(jsonSummary, indent=2)
        if query and show_secrets:
            click.echo(json.dumps(dict(jsonSummary, result=result), indent=2))
        else:
            click.echo(text)
    return text


def _print_ignore_dependency_hint(job: "Job", options) -> str:
    """Print what blocked the job's tasks and the options that ignore it."""
    lines, ignore_options = job.get_ignore_dependency_options()
    if not lines:
        return ""
    text = (
        "Blocked by dependencies that aren't ready:\n  "
        + "\n  ".join(lines)
        + "\nTo run them anyway, add:\n  "
        + " ".join(ignore_options)
    )
    click.echo(text, err=_json_output(options))
    return text


def _print_unchecked_instances(job: "Job", options) -> str:
    """Print the instances that the check workflow skipped and why."""
    if not job.unchecked_instances:
        return ""
    text = (
        "Not checked:\n  "
        + "\n  ".join(f"{name}: {why}" for name, why in job.unchecked_instances.items())
        + "\nTo check them anyway, use --ignore-dependency."
    )
    click.echo(text, err=_json_output(options))
    return text


def _print_not_deleted(job: "Job", options) -> str:
    """Print the instances that the job can't delete because templates are missing."""
    not_deleted = job.get_not_deleted()
    if not not_deleted:
        return ""
    leftovers = {left: None for needed_by in not_deleted.values() for left in needed_by}
    leftovers.update((name, None) for name, needed_by in not_deleted.items() if not needed_by)
    command = ["unfurl", "teardown"]
    for name in leftovers:
        command += ["--instance", name]
    text = (
        "Not deleted:\n  "
        + "\n  ".join(
            f"{name}: {', '.join(needed_by)} may still need it"
            if needed_by
            else f"{name}: its template is missing from the blueprint"
            for name, needed_by in not_deleted.items()
        )
        + "\nTo delete what has no template, put the template back and run:\n  "
        + " ".join(map(shlex.quote, [*command, job.manifest.path or "."]))
        + "\nIf it's already gone, remove it from the status in the ensemble by hand."
    )
    click.echo(text, err=_json_output(options))
    return text


def _print_kept(job: "Job", options) -> str:
    """Print the instances that the job keeps, and why."""
    kept = job.get_kept()
    if not kept:
        return ""
    text = "Kept:\n  " + "\n  ".join(f"{name}: {why}" for name, why in kept.items())
    click.echo(text, err=_json_output(options))
    return text


def yesno(prompt, err: bool = False):
    if not sys.stdin.isatty():
        # `click.getchar()` blindly opens /dev/tty and raises
        # `OSError: [Errno 6] No such device or address` when there
        # isn't one — CliRunner.invoke, CI logs, piped invocations,
        # `docker run` without `-it`, etc. Treat as "no" (the
        # documented default for any non-y answer) and surface why
        # so the caller knows to pass --approve / set UNFURL_APPROVE.
        click.echo(
            f"{prompt} [yN] (no tty: assuming no; pass --approve to skip the prompt)",
            err=err,
        )
        return False
    click.echo(prompt + " [yN] ", nl=False, err=err)
    c = click.getchar()
    click.echo(c, err=err)
    return c in ("y", "Y")


def _json_output(options: dict) -> bool:
    """Whether stdout carries only the JSON summary, so status lines go to stderr."""
    return options.get("output") == "json"


def _outcome(job: Job, declined: bool) -> str:
    if declined:
        return "declined"
    if job.interrupted:
        return "cancelled" if job.is_cancelled() else "interrupted"
    if job.aborted or job.unexpectedAbort:
        return "aborted"
    return "cancelled" if job.cancelled else "finished"


def _finish_events(
    job: Optional[Job], options, declined: bool, folder: str
) -> Optional[str]:
    """Write the last event and, unless --events was given, move the file next to the job's log.

    Return where the events file is."""
    if not job or not job.events:
        return None
    job.emit("job_finished", outcome=_outcome(job, declined), job=job.json_summary()["job"])
    if options.get("events") or not job.log_path():
        return job.events.path
    path = job.log_path(folder, ext=".events.jsonl")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        shutil.move(job.events.path, path)
    except OSError as err:
        logging.getLogger("unfurl").warning("Can't move the events file to %s: %s", path, err)
        return job.events.path
    return path


def _stop_logging(
    job: Optional[Job], options, verbose, summary, folder, events_path: Optional[str] = None
) -> str:
    """Move the log to the ensemble's ``folder``. Return where it is."""
    tmplogfile = options["logfile"]
    if summary:
        with open(tmplogfile, "a") as f:
            f.write(summary)
    if job and job.log_path():
        log_path = job.log_path(folder)
        dir = os.path.dirname(log_path)
        if not os.path.exists(dir):
            os.makedirs(dir)
        if options.get("_user_logfile"):
            # retain the user-specified logfile by copying it
            shutil.copy(tmplogfile, log_path)
        else:
            try:
                os.rename(tmplogfile, log_path)
            except OSError:
                # handle [Errno 18] Invalid cross-device link
                shutil.copy(tmplogfile, log_path)
        os.chmod(log_path, 0o600)  # a copy has the mode of the user's logfile
    else:
        log_path = tmplogfile
    if verbose > -1:
        click.echo("Done, full log written to " + log_path, err=_json_output(options))
        if events_path:
            click.echo("Events written to " + events_path, err=_json_output(options))
    return log_path


def _finish_run_file(
    run_file: RunFile, job: Job, code: int, log_path: str, events_path: Optional[str]
) -> None:
    run_file.finish(
        _outcome(job, False),
        code,
        job.json_summary()["job"],
        log_path,
        events_path,
    )


def _start_detached(options: dict) -> int:
    as_json = _json_output(options)
    started, code = run_detached(lambda prompt: yesno(prompt, err=as_json))
    if started and as_json:
        click.echo(json.dumps(started, indent=2))
    elif started:
        click.echo(f"Job {started['job']} is running in the background, process {started['pid']}.")
        for name in ("log", "events", "output"):
            click.echo(f"{name.capitalize()}: {started[name]}")
        click.echo(f'Follow it with "unfurl job status {started["job"]}".')
    return _exit_with(code, options)


REQUEST_REPLACED = (
    "the chat's request was replaced or removed, so no job started."
    ' To see the new one, run "unfurl job approve" again.'
)


def _abort_run_file(run_file: RunFile, job: Job, options: dict) -> None:
    """Record that the job ended with an exception."""
    job.aborted = True
    events_path = job.events.path if job.events else None
    _finish_run_file(run_file, job, 1, options["logfile"], events_path)


def _ask_for_approval(job: Job, request_hash: str) -> bool:
    """Show the chat's request and this job's plan, then ask."""
    ensemble = job.manifest.path or ""
    request, found = approval.load_request(ensemble)
    if not request or found != request_hash:
        raise UnfurlError(REQUEST_REPLACED)
    click.echo(approval.describe_request(job, request))
    if yesno("proceed with job?"):
        return True
    if sys.stdin.isatty():  # if the terminal closed, the user didn't answer
        approval.take_request(ensemble, request_hash)
    return False


def _start_approved(run_file: RunFile, ensemble: str, request_hash: str) -> None:
    if not approval.take_request(ensemble, request_hash):
        raise UnfurlError(REQUEST_REPLACED)
    run_file.start()


def _run_local(ensemble: Optional[str], options: dict):
    logger = logging.getLogger("unfurl")
    logger.verbose("Running command: %s", sys.argv[1:])  # type: ignore
    verbose = options.get("verbose", 0)
    if options.get("interactive"):
        if _json_output(options):
            raise click.UsageError("--interactive can't be used with --output json")
        if options.get("detach"):
            raise click.UsageError("--interactive can't be used with --detach")
        if not sys.stdin.isatty():
            raise click.UsageError(
                "--interactive needs a terminal; use --run-until or --step"
            )
    request_hash = options.get("approval_request")
    if request_hash is not None and not sys.stdin.isatty():
        raise click.UsageError("--approval-request needs a terminal")
    caller = None
    if options.get("detach"):
        caller = DetachedCaller.from_environ()
        if not caller:
            return _start_detached(options)
    # with --output json, stdout carries only the summary: send anything the job
    # prints, such as a command's output, to stderr
    def quiet_stdout() -> ContextManager[object]:
        if _json_output(options):
            return contextlib.redirect_stdout(sys.stderr)
        return contextlib.nullcontext()

    options["_events_path"] = options.get("events") or options["logfile"] + ".events.jsonl"
    if verbose > -1 and not caller:
        # so the job can be followed while it runs; it's moved when the job ends
        click.echo("Events: " + options["_events_path"], err=_json_output(options))
    with quiet_stdout():
        job, rendered, proceed = start_job(ensemble, options)
    _latestJobs.append(job)  # testing only
    summary = ""
    folder = ""
    declined = False
    run_file: Optional[RunFile] = None
    if job:
        interrupted = interrupted_job(job.manifest.path or "")
        if interrupted:
            logger.warning(
                "The last %s. What it was changing may be half done:"
                ' "unfurl check" can find out what exists.',
                interrupted,
            )
        if not job.unexpectedAbort and not job.jobOptions.planOnly and proceed:
            if request_hash is not None:
                approved = _ask_for_approval(job, request_hash)
            else:
                # --interactive asks before each task instead
                approved = (
                    options.get("approve")
                    or options.get("interactive")
                    or (
                        caller.ask("proceed with job?")
                        if caller
                        else yesno("proceed with job?", err=_json_output(options))
                    )
                )
            if approved:
                assert rendered
                _ignore_closed_pipes()
                run_file = RunFile(job, options["logfile"], options)
                if request_hash is not None:
                    job.on_start = functools.partial(
                        _start_approved, run_file, job.manifest.path or "", request_hash
                    )
                elif caller:
                    job.on_start = functools.partial(caller.start, job, run_file, options)
                else:
                    job.on_start = run_file.start
                job.is_cancelled = run_file.is_cancelled
                try:
                    with quiet_stdout():
                        job.run(rendered)
                except (KeyboardInterrupt, SystemExit):
                    if not job.interrupted:
                        raise
                except Exception:
                    _abort_run_file(run_file, job, options)
                    raise
            else:
                declined = True
        elif request_hash is not None and not job.aborted:
            click.echo("The plan has nothing to do, so no job started.")
        if job.unexpectedAbort:
            click.echo("Job unexpected aborted", err=_json_output(options))
            if verbose > 0:
                if run_file:
                    _abort_run_file(run_file, job, options)
                raise job.unexpectedAbort
        elif not declined:
            summary = _print_summary(job, options)
            summary += _print_not_deleted(job, options)
            summary += _print_kept(job, options)
            if not job.jobOptions.planOnly:
                summary += _print_ignore_dependency_hint(job, options)
                summary += _print_unchecked_instances(job, options)
        if job.jobOptions.planOnly and not job.aborted and job.plan_digest and verbose > -1:
            click.echo("Plan digest: " + job.plan_digest, err=_json_output(options))
        if job.jobOptions.planOnly and job.aborted and rendered:
            click.echo(
                f"Plan has errors: {len(rendered[2])} task(s) couldn't be created or rendered.",
                err=True,
            )
            for req in rendered[2]:
                for error in req.render_error_messages():
                    click.echo(f"  {req.target.nested_name}: {error}", err=True)
        if job.local_status == Status.error or job.unexpectedAbort:
            folder = Folders.failed
        elif declined or job.jobOptions.planOnly or job.jobOptions.dryrun:
            folder = Folders.planned
        else:
            folder = Folders.jobs
    else:
        click.echo("Unable to create job", err=_json_output(options))

    events_path = _finish_events(job, options, declined, folder)
    log_path = _stop_logging(job, options, verbose, summary, folder, events_path)
    if job and run_file:
        _finish_run_file(run_file, job, _exit_code(job, options), log_path, events_path)
    if job and job.interrupted:
        raise job.interrupted
    if request_hash is not None and declined:
        return _exit_with(1, options)
    if caller and job and not caller.started:
        if declined:
            return _exit_with(1, options)
        if proceed or job.aborted:  # there was something to do
            return _exit_with(64, options)
    return _exit(job, options)


def _exit(job: Optional[Job], options: dict) -> int:
    return _exit_with(_exit_code(job, options), options)


def _exit_with(code: int, options: dict) -> int:
    if code and options.get("standalone_mode") is not False:
        sys.exit(code)
    return code


def _exit_code(job: Optional[Job], options: dict) -> int:
    if job and job.interrupted:
        code = job.interrupted.code if isinstance(job.interrupted, SystemExit) else None
        return code if isinstance(code, int) else 1
    # https://tldp.org/LDP/abs/html/exitcodes.html
    exit_on = options.get("jobexitcode", "never")
    if not job or job.unexpectedAbort or job.refused:
        return 64
    if job.aborted and exit_on != "never":
        return 64
    if exit_on != "never":
        stats = job.stats()
        if stats.get("waiting") and not stats.get("error"):
            # tasks are waiting for a result from outside the job
            return 65
    if exit_on in ("error", "degraded") and (
        Status[exit_on] <= job.status or job.get_not_deleted()
    ):
        return 64
    return 0


checkFilterOptions = option_group(
    click.option(
        "--skip-new",
        default=False,
        is_flag=True,
        help="Don't create instance for new templates.",
    ),
    click.option(
        "--change-detection",
        default="evaluate",
        type=click.Choice(["skip", "always", "evaluate"]),
        metavar="MODE",
        help="How to check existing instances for configuration changes.\n\n"
        "\b\n"
        "evaluate  check instances that aren't customized\n"
        "always    also check customized ones\n"
        "skip      don't check\n"
        "(Default: evaluate)",
    ),
    rich_group=job_filter_group_label,
)

deployFilterOptions = option_group(
    checkFilterOptions,
    click.option(
        "--repair",
        type=click.Choice(["error", "degraded", "none"]),
        default="error",
        help="Re-run operations on instances that are in an error or degraded state. (Default: error)",
    ),
    click.option(
        "--upgrade",
        default=False,
        is_flag=True,
        help="Apply major versions changes.",
    ),
    click.option(
        "--prune",
        default=False,
        is_flag=True,
        help="Destroy instances that are no longer used. It can't delete ones whose templates were removed from the blueprint: tear those down first. Can't be used with --template.",
    ),
    destroyUnmanagedOption,
    click.option(
        "--check",
        default=False,
        is_flag=True,
        help="Check if new instances exist before deploying",
    ),
    rich_group=job_filter_group_label,
)


@deploy_cli.command(cls=JobCommand)
@click.pass_context
@click.argument("ensemble", default="", type=click.Path(exists=False))
@commonJobOptions
@deployFilterOptions
@jobControlOptions
def deploy(ctx: Context, ensemble: Optional[str] = None, **options):
    """
    Deploy the given ensemble
    """
    options.update(ctx.obj)
    return _run(ensemble, options, ctx.info_name)


@deploy_cli.command(cls=JobCommand, short_help="Check the status of each instance")
@click.pass_context
@click.argument("ensemble", default="", type=click.Path(exists=False))
@commonJobOptions
@checkFilterOptions
@readonlyJobControlOptions
def check(ctx: Context, ensemble=None, **options):
    """
    Check and update the status of the ensemble's instances
    """
    options.update(ctx.obj)
    options["approve"] = True
    return _run(ensemble, options, ctx.info_name)


@deploy_cli.command(cls=JobCommand, short_help="Run the discover workflow.")
@click.pass_context
@click.argument("ensemble", default="", type=click.Path(exists=False))
@commonJobOptions
@jobControlOptions
def discover(ctx: Context, ensemble=None, **options):
    """
    Run the "discover" workflow which updates the ensemble's spec by probing its live instances.
    """
    options.update(ctx.obj)
    return _run(ensemble, options, ctx.info_name)


@deploy_cli.command(cls=JobCommand, hidden=True)
@click.pass_context
@click.argument("ensemble", default="", type=click.Path(exists=False))
@commonJobOptions
@jobControlOptions
@destroyUnmanagedOption
def undeploy(ctx: Context, ensemble=None, **options):
    """
    Destroy what was deployed (alias for teardown).
    """
    options.update(ctx.obj)
    return _run(ensemble, options, ctx.info_name)


@deploy_cli.command(cls=JobCommand)
@click.pass_context
@click.argument("ensemble", default="", type=click.Path(exists=False))
@commonJobOptions
@jobControlOptions
@destroyUnmanagedOption
def teardown(ctx: Context, ensemble=None, **options):
    """
    Destroy what was previously deployed by running the "undeploy" workflow.
    """
    options.update(ctx.obj)
    return _run(ensemble, options, "undeploy")


@deploy_cli.command(cls=JobCommand)
@click.pass_context
@click.argument("ensemble", default="", type=click.Path(exists=False))
@commonJobOptions
@jobControlOptions
def stop(ctx: Context, ensemble=None, **options):
    """
    Stop running instances.
    """
    options.update(ctx.obj)
    return _run(ensemble, options, ctx.info_name)


@deploy_cli.command(cls=JobCommand, short_help="Print the given deployment plan")
@click.pass_context
@click.argument("ensemble", default="", type=click.Path(exists=False))
@commonJobOptions
@deployFilterOptions
@click.option("--workflow", default="deploy", help="Plan workflow (default: deploy)")
@click.option(
    "--dryrun",
    default=False,
    is_flag=True,
    help="Plan as a dryrun job.",
)
@stepResultOption
@budgetOption
@jobexitcodeOption
@eventsOption
def plan(ctx: Context, ensemble=None, **options):
    """Print the given deployment plan"""
    options.update(ctx.obj)
    options["planOnly"] = True
    # XXX show status and task to run including preview of generated templates, cmds to run etc.
    return _run(ensemble, options)


@project_cli.command(short_help="Create a new unfurl project or ensemble")
@click.pass_context
@click.argument("projectdir", default="", type=click.Path(exists=False))
@click.argument("ensemble_name", default="")
@click.option(
    "--mono",
    default=False,
    is_flag=True,
    help="Don't create a separate ensemble repository.",
)
@click.option(
    "--existing",
    default=False,
    is_flag=True,
    help="Add project to nearest existing repository.",
)
@click.option(
    "--submodule",
    default=False,
    is_flag=True,
    help="Set the ensemble repository as a git submodule.",
)
@click.option(
    "--ensemble-branch",
    default=False,
    is_flag=True,
    help="Create the ensemble on its own branch of the project's repository.",
)
@click.option(
    "--empty", default=False, is_flag=True, help="Don't create a default ensemble."
)
@click.option(
    "--no-agents-md",
    default=False,
    is_flag=True,
    help="Don't write an AGENTS.md for AI agents in a new project.",
)
@click.option(
    "--skeleton",
    type=click.Path(exists=False),
    metavar="NAME or PATH",
    help="Name of built-in skeleton or path to a directory with a project skeleton.",
)
@click.option(
    "--var",
    nargs=2,
    type=click.Tuple([str, str]),
    multiple=True,
    metavar="NAME VALUE",
    help="Name/value pair to pass to skeleton (multiple times ok).",
)
@click.option(
    "--use-environment",
    default=None,
    metavar="NAME",
    help="Associate the given environment with this ensemble.",
)
@click.option(
    "--use-deployment-blueprint",
    metavar="NAME",
    help="Use this deployment blueprint.",
)
@click.option(
    "--as-shared-environment",
    is_flag=True,
    default=False,
    help="Create an environment with the same name and set this project as its shared repository.",
)
@click.option(
    "--create-environment",  # old name of --as-shared-environment for backward compatibility
    is_flag=True,
    default=False,
    hidden=True,
)
@click.option(
    "--shared-repository",
    default=None,
    type=click.Path(exists=True),
    help="Create the ensemble in an repository outside the project.",
)
@click.option(
    "--render",
    is_flag=True,
    default=False,
    help="Generate files only (don't commit them).",
)
@click.option(
    "--design",
    default=False,
    is_flag=True,
    help="Set up project for blueprint development.",
)
def init(ctx, projectdir, ensemble_name=None, **options):
    """
    Create a new project, or, if [project_dir] is an existing project, create a new ensemble.
    If [ensemble_name] is omitted, use a default name.
    """
    options.update(ctx.obj)
    _validate_var_option(options.get("var"))
    _check_ensemble_branch_option(options)
    options["want_init"] = True
    # Honor UNFURL_SEARCH_ROOT so the parent walk doesn't adopt an
    # unrelated `_unfurl/` (e.g. one in an ancestor workspace) as the
    # current project — which would cause clone(source=that_unfurl,
    # dest=projectdir) to bulk-clone the wrong repo.
    projectPath = Project.find_path(projectdir or ".", os.getenv("UNFURL_SEARCH_ROOT"))
    if projectPath:
        # dest is already in a project, so create a new ensemble in it instead of a new project
        if not projectdir:
            projectdir = "."
        projectPath = os.path.dirname(projectPath)  # strip out unfurl.yaml
        # if projectPath is deeper than projectDir (happens if it is .unfurl) set projectDir to that
        if len(os.path.abspath(projectPath)) > len(os.path.abspath(projectdir)):
            projectdir = projectPath
        # this will clone the default ensemble if it exists or use ensemble-template
        message = initmod.clone(projectPath, projectdir, ensemble_name or "", **options)
        click.echo(message)
        return

    if not projectdir:
        # if creating a new project in an existing repository use '_unfurl' as the default name
        if options.get("existing"):
            projectdir = DefaultNames.ProjectDirectory
        else:  # otherwise use the current directory
            projectdir = "."
    if os.path.exists(projectdir):
        if not os.path.isdir(projectdir):
            raise click.ClickException(
                'Can not create project in "'
                + projectdir
                + '": file already exists with that name'
            )
        elif os.listdir(projectdir):
            raise click.ClickException(
                'Can not create project in "' + projectdir + '": folder is not empty'
            )

    if options.get("use_deployment_blueprint"):
        raise click.ClickException(
            'Can not use "--use-deployment-blueprint" option when creating a new project.'
        )
    homePath, projectPath, repo = initmod.create_project(
        os.path.abspath(projectdir), ensemble_name, **options
    )
    if options.get("design"):
        builder = initmod.EnsembleBuilder(
            os.path.dirname(projectPath), ensemble_name or "", options
        )
        builder.set_projects()
        builder.configure(False)
        builder.load_ensemble_template()
    if homePath:
        click.echo(f"Unfurl home created at {homePath}")
    click.echo(f"Unfurl project created at {projectPath}")


# XXX add --upgrade option
@utility_cli.command(short_help="Print or manage the Unfurl home project.")
@click.pass_context
@click.option(
    "--render",
    default=False,
    is_flag=True,
    help="Generate files only (don't create repository)",
)
@click.option("--init", default=False, is_flag=True, help="Create a new home project")
@click.option(
    "--replace",
    default=False,
    is_flag=True,
    help="Replace (and backup) current home project",
)
@click.option(
    "--skeleton",
    type=click.Path(exists=False),
    metavar="NAME or PATH",
    default="home",
    help="Name of built-in skeleton or path to a directory with a project skeleton. (Default: home)",
)
@click.option(
    "--poly",
    default=False,
    is_flag=True,
    help="Create a separate repository for the localhost ensemble.",
)
@click.option(
    "--var",
    nargs=2,
    type=click.Tuple([str, str]),
    metavar="NAME VALUE",
    multiple=True,
    help="Name/value pair to pass to skeleton (multiple times ok).",
)
@click.option(
    "--register",
    type=click.Path(exists=True),
    metavar="PROJECT PATH",
    help="Register project with the home project.",
)
def home(ctx, init=False, render=False, replace=False, register=None, **options):
    """If no options are set, display the location of current unfurl home.
    To create a new home project use --init
    with the global --home option to set the location (and the global --no-runtime option to skip creating a runtime).
    """
    options.update(ctx.obj)
    if render or init:
        homePath = initmod.create_home(render=render, replace=replace, **options)
        action = "rendered" if render else "created"
        if homePath:
            click.echo(f"unfurl home {action} at {homePath}")
        else:
            currentHome = get_home_config_path(options.get("home"))
            if currentHome:
                click.echo(f"Can't {action} home, it already exists at {currentHome}")
            else:
                click.echo("Error: home path is empty")
            return
        home_dir: Optional[str] = os.path.dirname(homePath)
    else:
        # just display the current home location
        home_dir = get_home_config_path(options.get("home"))
        if home_dir is None:
            logging.info("Unfurl home directory is not set.")
            return
        elif home_dir and not os.path.exists(home_dir):
            logging.info("Unfurl home set to %s, but it does not exist.", home_dir)
            click.echo(home_dir)
            return
        else:
            logging.info("Found unfurl home at %s", home_dir)
        click.echo(home_dir)

    if register is not None:
        registered = initmod.find_project(register, home_dir, True)
        if registered:
            click.echo(
                f"Registered project {registered.projectRoot} with the home project."
            )
        else:
            click.echo(f'Unable to register project: could not find "{register}".')


@utility_cli.command(short_help="Print or manage the project's runtime")
@click.pass_context
@click.option("--init", default=False, is_flag=True, help="Create a new runtime")
@click.option(
    "--update",
    default=False,
    is_flag=True,
    help="Update Python requirements to match this instance of Unfurl.",
)
@click.argument(
    "project_folder",
    type=click.Path(exists=False),
    default=".",
)
def runtime(ctx, project_folder, init=False, update=False, **options):
    """If no options are set, display the runtime currently used by the project. To create
    a new runtime in the project root use --init and the global --runtime option.
    """
    options.update(ctx.obj)
    project_path = os.path.abspath(project_folder)
    runtime_ = options.get("runtime") or "venv:"
    if not init:
        # XXX if --runtime is set venv_location likely is wrong
        venv_location = _get_runtime(options, project_folder)
        if venv_location:
            # venv_location will be "venv:project/path/.venv" or None
            project_path = os.path.dirname(venv_location[len("venv:") :])
        if not update:
            # just display the current runtime
            click.echo(f"\nCurrent runtime: {venv_location}")
            return

    if init:
        error = initmod.init_engine(project_path, runtime_)
    else:  # update
        assert venv_location and venv_location.startswith("venv:")
        venv_path = Path(venv_location[len("venv:") :])
        env = _venv(venv_path, None)
        import importlib.metadata

        packages = [
            req
            for req in importlib.metadata.requires("unfurl")  # type: ignore
            if "extra ==" not in req
        ]
        error = subprocess.run(["pipenv", "install"] + packages, env=env).returncode

    if not error:
        action = "Updated" if update else "Created"
        click.echo(f'{action} runtime "{runtime_}" in "{project_path}"')
    else:
        action = "update" if update else "create"
        click.echo(f'Failed to {action} runtime "{runtime_}": {error}')


@project_cli.command(short_help="Clone a project, ensemble or service template")
@click.pass_context
@click.argument(
    "source",
)
@click.argument(
    "dest",
    type=click.Path(exists=False),
    default="",
)
@click.option(
    "--mono",
    default=False,
    is_flag=True,
    help="Don't create a separate ensemble repository.",
)
@click.option(
    "--existing",
    default=False,
    is_flag=True,
    help="Add project to nearest existing repository.",
)
@click.option(
    "--ensemble-branch",
    default=False,
    is_flag=True,
    help="Create the ensemble on its own branch of the project's repository.",
)
@click.option(
    "--empty", default=False, is_flag=True, help="Don't create a new ensemble."
)
@click.option(
    "--design",
    default=False,
    is_flag=True,
    help="Set up project for blueprint development.",
)
@click.option(
    "--use-environment",
    default=None,
    help="Associate the given environment with the ensemble.",
    metavar="NAME",
)
@click.option(
    "--skeleton",
    type=click.Path(exists=False),
    metavar="NAME or PATH",
    help="Name of built-in skeleton or path to a directory with a project skeleton.",
)
@click.option(
    "--overwrite",
    default=False,
    is_flag=True,
    help="Create ensemble in the given directory even if it exists.",
)
@click.option(
    "--use-deployment-blueprint",
    help="Use this deployment blueprint.",
    metavar="NAME",
)
@click.option(
    "--var",
    nargs=2,
    type=click.Tuple([str, str]),
    metavar="NAME VALUE",
    multiple=True,
    help="Name/value pair to pass to skeleton (multiple times ok).",
)
def clone(ctx, source, dest, **options):
    """Create a new ensemble or project from a service template or an existing ensemble or project.

    SOURCE Path or git url to a project, ensemble, or service template

    DEST   Path to the new project or ensemble
    """

    options.update(ctx.obj)
    _validate_var_option(options.get("var"))

    _check_ensemble_branch_option(options)
    message = initmod.clone(source, dest, **options)
    click.echo(message)


def _check_ensemble_branch_option(options: Dict[str, Any]) -> None:
    if options["ensemble_branch"]:
        for name in ("mono", "existing", "submodule", "empty", "shared_repository"):
            if options.get(name):
                raise click.UsageError(
                    f"--ensemble-branch can't be used with --{name.replace('_', '-')}"
                )


def _validate_var_option(vars):
    names = []
    if vars:
        for name, val in vars:
            if name in names:
                raise ValueError(
                    f'--var option used multiple times with the same name: "{name}"'
                )
            names.append(name)
    return names


@project_cli.command(
    short_help="Run a git command across all repositories",
    context_settings={"ignore_unknown_options": True},
)
@click.pass_context
@click.option(
    "--dir",
    default=".",
    type=click.Path(exists=True),
    help='Path to project or ensemble (default: ".")',
)
@click.argument("git_command", nargs=-1)
def git(ctx, git_command, dir="."):
    """
    Run the given git command line on each project repository. If DIR is the project's folder,
    this includes every ensemble on its own branch that is checked out.
    """
    localEnv = LocalEnv(dir, ctx.obj.get("home"), can_be_empty=True)
    if localEnv.manifestPath:
        repos = {
            os.path.relpath(repo.working_dir, os.path.abspath(dir)): repo.gitrepo
            for repo in localEnv.get_manifest(
                skip_validation=True
            ).repositories.values()
            if repo.gitrepo
        }
    elif localEnv.project and localEnv.project.project_repoview.gitrepo:
        repo = localEnv.project.project_repoview.gitrepo
        repos = {os.path.relpath(repo.working_dir, os.path.abspath(dir)): repo}
    else:
        repos = {}
    project = localEnv.project
    if project and os.path.realpath(dir) == os.path.realpath(project.projectRoot):
        for repo in project.get_ensemble_worktrees():
            repos[os.path.relpath(repo.working_dir, os.path.abspath(dir))] = repo

    status = 0
    if not repos:
        click.echo("Can't run git command, no repositories found")
    # sort by working_dir for determinism
    for working_dir in sorted(repos):
        repo = repos[working_dir]
        if working_dir != ".":
            working_dir = "./" + working_dir
        click.echo(f"*** Running 'git {' '.join(git_command)}' in '{working_dir}'")
        _status, stdout, stderr = repo.run_cmd(git_command)
        click.echo(stdout + "\n")
        if stderr.strip():
            click.secho(stderr + "\n", fg="red")
        if _status != 0:
            status = _status

    return status


class Committer(Protocol):
    def commit(
        self, msg: str, add_all: bool = False, save_secrets: bool = True
    ) -> int: ...

    def add_all(self) -> None: ...

    def get_repo_status(self, dirty=False) -> str: ...

    def save_secrets(self) -> List[Path]: ...


def get_commit_message(committer, default_message):
    statuses = committer.get_repo_status(True)
    if not statuses:
        click.echo("Nothing to commit!")
        return None
    MARKER = "# Everything below is ignored\n"
    statusMsg = "# " + "\n# ".join(statuses.rstrip().splitlines())
    message = click.edit(default_message + "\n\n" + MARKER + statusMsg)
    if message is not None:
        return message.split(MARKER, 1)[0].rstrip("\n")
    else:
        click.echo("Aborted commit")
        return None


def _find_live_instances(root: TopologyInstance) -> List[str]:
    """The instances that Unfurl created, or may have, and hasn't deleted, including nested ones."""
    found: List[str] = []
    for instance in root.get_self_and_descendants():
        failed = instance.created is None and instance.local_status in (
            Status.error,
            Status.unknown,  # its first task failed
        )
        if instance is not root and (
            failed or (instance.created and instance.local_status != Status.absent)
        ):
            found.append(instance.nested_name)
        nested_root = get_nested_root(instance)
        if nested_root:
            found.extend(_find_live_instances(nested_root))
    return found


def _check_live_instances(manifest_path: str, home: Optional[str]) -> None:
    try:
        manifest = LocalEnv(manifest_path, home).get_manifest(skip_validation=True)
        live = manifest.rootResource and _find_live_instances(manifest.rootResource)
    except Exception as e:
        raise UnfurlError(
            f"Can't tell if the ensemble has live resources, because it doesn't load: {e}\n"
            "Use --force to delete it anyway."
        ) from e
    if live:
        raise UnfurlError(
            f"The ensemble's status lists resources that weren't deleted: {', '.join(live)}\n"
            f"Run: unfurl teardown {shlex.quote(manifest_path)}\n"
            "Or use --force to delete the ensemble and leave them running."
        )


@project_cli.command(short_help="Delete an ensemble")
@click.pass_context
@click.argument("ensemble", type=click.Path())
@click.option(
    "-a", "--approve", default=False, is_flag=True, help="Don't ask before deleting."
)
@click.option(
    "--force",
    default=False,
    is_flag=True,
    help="Delete it even if its status lists live resources. They keep running.",
)
@click.option(
    "--push",
    default=False,
    is_flag=True,
    help="Push the change, and delete the ensemble's branch from the remote.",
)
@click.option(
    "--no-tag",
    default=False,
    is_flag=True,
    help='Don\'t keep the history of the ensemble\'s branch in a "deleted/<branch>" tag.',
)
@click.option("-m", "--message", help="Commit message to use")
def delete(ctx, ensemble, approve, force, push, no_tag, message):
    """
    Delete ENSEMBLE, a path to an ensemble or its folder, from its project. This doesn't delete the
    resources it deployed: run "unfurl teardown" first.

    It removes the ensemble from the project's settings and commits that, along with the removal of
    its files or its branch. An ensemble in its own repository is only removed from the settings.
    """
    from .delete_ensemble import LocalDeletion, find_ensemble

    project, record = find_ensemble(ensemble)
    repo = project.project_repoview.gitrepo
    if not repo:
        raise UnfurlError(f'"{project.projectRoot}" isn\'t in a git repository')
    if record.get("branch") and repo._find_branch(record["branch"]):
        project.check_out_ensemble(record)
    deletion = LocalDeletion(project, repo, record, not no_tag, push)
    path = deletion.path
    if not force and os.path.isfile(path):
        _check_live_instances(path, ctx.obj.get("home"))

    folder = os.path.dirname(path)
    name = os.path.relpath(folder, project.projectRoot)
    click.echo(f'Delete the ensemble "{name}" from the project in {project.projectRoot}:')
    click.echo("- remove it from the project's settings")
    if deletion.ref:
        kept = f'after tagging it "{deletion.tag}"' if deletion.tag else "and its history"
        click.echo(f'- delete the branch "{deletion.branch}" {kept}')
    elif not deletion.folder.kept_reason:
        click.echo(f"- delete the files that git tracks in {folder}")
    if push:
        click.echo("- push these changes")
    if not approve and not yesno("Delete it?"):
        click.echo("Nothing was deleted.")
        return 1

    deletion.delete(message or f'Delete ensemble "{name}"')
    click.echo(f'Deleted "{name}".')
    if deletion.folder.kept_reason and not deletion.ref:
        if os.path.exists(folder):
            click.echo(f"Its files are still in {folder}: {deletion.folder.kept_reason}.")
    elif deletion.get_leftovers():
        click.echo(
            f"These files, which git doesn't track, are still in {folder}: "
            f"{', '.join(deletion.get_leftovers())}\n"
            "They can include the only copy of the ensemble's vault password."
        )
    owner = record.get("project") or record.get("managedBy")
    if owner:
        click.echo(
            f'The project "{owner}" can list it too: run "unfurl delete" in that project\'s folder.'
        )
    if deletion.ref and repo.remote and not push:
        click.echo(f'If you pushed the branch "{deletion.branch}", it\'s still on the remote.')
    if deletion.tag and deletion.committed:
        click.echo(
            "To restore it, run:\n"
            f"  git branch {shlex.quote(deletion.branch)} {shlex.quote(deletion.tag)}\n"
            f"  git revert {deletion.committed[:10]}"
        )
    return 0


@project_cli.command()
@click.pass_context
@click.argument("path", default=".", type=click.Path(exists=True))
@click.option("-m", "--message", help="Commit message to use")
@click.option(
    "--no-edit",
    default=False,
    is_flag=True,
    help="Use default message instead of invoking the editor",
)
@click.option(
    "--skip-add",
    default=False,
    is_flag=True,
    help="Don't add files for committing (user must add using git)",
)
@click.option(
    "--all-repositories",
    default=False,
    is_flag=True,
    help="Commit all repositories the ensemble accesses",
)
@click.option(
    "--use-environment",
    default=None,
    help="Use this environment.",
    metavar="NAME",
)
@click.option(
    "--save-secrets-only",
    default=False,
    is_flag=True,
    help='Only encrypt secret files to ".secrets" directories (skip commit).',
)
@click.option(
    "--update-repositories-only",
    default=False,
    is_flag=True,
    help="Only check git remotes and update repository YAML (skip commit).",
)
def commit(
    ctx,
    path,
    message,
    skip_add,
    no_edit,
    all_repositories,
    save_secrets_only,
    update_repositories_only,
    **options,
):
    """Commit any changes to the given project, ensemble or repository."""
    options.update(ctx.obj)
    localEnv = LocalEnv(
        path,
        options.get("home"),
        can_be_empty=True,
        override_environment=options.get("use_environment") or "",
    )
    logger = logging.getLogger("unfurl")
    if localEnv.manifestPath and (
        all_repositories
        or not localEnv.project
        or is_relative_to(
            os.path.abspath(path),
            os.path.dirname(localEnv.manifestPath),
        )
    ):
        ensemble = localEnv.get_manifest(skip_validation=True)
        default_commit_message = ensemble.get_default_commit_message()
        if all_repositories:
            committer: Committer = ensemble
        else:
            committer = ensemble.repositories["self"]
    else:
        ensemble = None
        default_commit_message = "Commit by Unfurl"
        if all_repositories:
            click.echo("aborting: --all-repositories requires an ensemble path")
            return
        else:
            repo_view, _, _, _ = localEnv.find_path_in_repos(path)
            if repo_view:
                committer = repo_view
            else:
                # otherwise commit the project repository
                assert localEnv.project
                committer = localEnv.project.project_repoview
            if (
                localEnv.manifestPath
                and committer.repo
                and committer.repo.find_repo_path(localEnv.manifestPath)
            ):
                # ensemble is in the repository
                ensemble = localEnv.get_manifest(skip_validation=True)

    # stage changes before invoking the commit editor
    saved = committer.save_secrets()  # saves but doesn't stage
    if save_secrets_only and not update_repositories_only:
        click.echo(f"Updated {len(saved)} secret files.")
        return

    if ensemble:
        # update local repositories if a git remote url was added
        changed = ensemble.update_repositories()
        # should update lock too
        if changed:
            if "lock" in ensemble.manifest.config:
                ensemble.save_lock()  # update the lock too
            logger.info("Updated repositories with new git remote url")
            ensemble.manifest.save()
    if update_repositories_only:
        return

    if not skip_add:
        committer.add_all()

    if not message:
        if no_edit:
            message = default_commit_message
        else:
            message = get_commit_message(committer, default_commit_message)
            if not message:
                return  # aborted

    committed = committer.commit(message, False, False)
    click.echo(f"Committed to {committed} repositories.")


def _stub_resolver(doc, local_env=None):
    from .manifest import Manifest
    from .yamlloader import ImportResolver

    dummy_manifest = Manifest(None, local_env)
    # create package rules for importing built-in unfurl packages:
    dummy_manifest._set_builtin_repositories()
    repositories = dummy_manifest.repositories_as_tpl()
    doc.setdefault("repositories", {}).update(repositories)
    import_resolver = ImportResolver(dummy_manifest)
    import_resolver.confine_user_paths = False
    return import_resolver


def _yaml_to_python(
    project_or_ensemble_path: str,
    file: Optional[str],
    local_env: Optional[LocalEnv],
    python_target_version,
    overwrite: str,
):
    from tosca import yaml2python, WritePolicy

    if python_target_version:
        python_target_version = int(python_target_version.split(".")[-1])

    write_policy = WritePolicy[overwrite]
    if local_env:
        try:
            manifest = local_env.get_manifest(
                skip_validation=True,
            )  # XXX safe_mode=True
        except UnfurlBadDocumentError as e:
            if not e.doc or "apiVersion" in e.doc:
                raise
            # otherwise assume the user didn't specify a manifest file
            manifest = None
        except Exception:
            raise  # unexpected error

    if local_env and manifest and local_env.manifestPath:
        assert manifest.tosca and manifest.tosca.template
        if not file:
            file = str(
                Path(manifest.get_base_dir())
                / (re.sub(r"\W", "_", Path(local_env.manifestPath).stem) + ".py")
            )
        yaml2python.convert_service_template(
            manifest.tosca.template,
            python_compatible=python_target_version,
            path=file,
            write_policy=write_policy,
        )
    else:
        from .yamlloader import yaml

        if not file:
            yaml_path = Path(project_or_ensemble_path)
            file = str(yaml_path.parent / (yaml_path.stem + ".py"))

        with open(project_or_ensemble_path) as f:
            tpl = yaml.load(f)

        yaml2python.yaml_to_python(
            project_or_ensemble_path,
            file,
            tpl,
            import_resolver=_stub_resolver(tpl),
            python_target_version=python_target_version,
            write_policy=write_policy,
        )
    return file


@utility_cli.command(short_help="Export as JSON, Python or YAML.")
@click.pass_context
@click.argument("path", default=".", type=click.Path(exists=False))
@click.option(
    "--format",
    default="deployment",
    type=click.Choice([
        "python",
        "blueprint",
        "environments",
        "deployment",
        "deployments",
        "service_template",
    ]),
    help="Default: deployment",
)
@click.option(
    "--use-environment",
    default=None,
    help="Export using this environment.",
    metavar="NAME",
)
@click.option(
    "--file",
    default=None,
    help="Write json export to this file instead of the console.",
)
@click.option(
    "--overwrite",
    default="auto",
    type=click.Choice(["older", "never", "always", "auto"]),
    help="Overwrite existing files (Default: auto)",
    envvar="UNFURL_OVERWRITE_POLICY",
    show_envvar=True,
)
@click.option(
    "--python-target",
    default=None,
    type=click.Choice(["3.7", "3.8", "3.9", "3.10"]),
    help="Python version to target when --format python (Default: current version)",
)
def export(ctx, path: str, format, file, overwrite, python_target, **options):
    """If path to an Unfurl project or ensemble, export ensemble in a simplified json format or as Python source.
    If a Python file, export to YAML."""
    from . import to_json

    options.update(ctx.obj)

    if path.endswith(".py"):
        from .dsl import get_allowed_modules
        from tosca import python2yaml, loader

        safe_mode = loader.get_safe_mode(False)
        if safe_mode:
            modules = get_allowed_modules()
        else:
            modules = None
        python2yaml.python_to_yaml(path, file, overwrite, safe_mode, modules)
        return

    try:
        overrides = dict(ENVIRONMENT=options.get("use_environment", ""),
                    skip_secret_files=True)
        if format == "service_template":
            # path is a bare service template, which isn't loaded as an ensemble
            local_env = LocalEnv(
                path, options.get("home"), overrides=overrides, can_be_empty=True
            )
        else:
            local_env = _get_local_env(path, options, overrides)
    except Exception:
        if format != "python":
            raise
        local_env = None

    if format == "python":
        file = _yaml_to_python(path, file, local_env, python_target, overwrite)
        return

    assert local_env
    # $UNFURL_EXPORT_ARG for internal testing
    root_url = os.getenv("UNFURL_EXPORT_ARG")
    if format == "blueprint":
        jsonSummary = to_json.to_blueprint(
            local_env, root_url, bool(root_url), file=file, nested=bool(root_url)
        )
    else:
        exporters: Dict[str, Callable[..., Any]] = {
            "environments": to_json.to_environments,
            "deployment": to_json.to_deployment,
            "deployments": to_json.to_deployments,
            "service_template": to_json.to_service_template,
        }
        jsonSummary = exporters[format](local_env, root_url, file=file)
    output = json.dumps(jsonSummary, indent=2)
    if file and (overwrite != "never" or not os.path.exists(file)):
        with open(file, "w") as f:
            f.write(output)
    else:
        click.echo(output)
    logger = logging.getLogger("unfurl")
    logger.info("Export complete.")


@info_cli.command()
@click.pass_context
@click.argument("ensemble", default=".", type=click.Path(exists=False))
@click.option(
    "--query",
    help="Run the given expression; sensitive values in the result are redacted",
)
@click.option("--trace", default=0, help="Set the query's trace level")
@dangerouslyShowSecretsOption
@click.option(
    "--use-environment",
    default=None,
    help="Use this environment.",
    metavar="NAME",
)
@click.option(
    "--output",
    type=click.Choice(["text", "json", "none"]),
    default="text",
    help="Format of status output (default: text)",
)
def status(ctx, ensemble, output="text", **options):
    """Show the status of deployed resources in the given ensemble.\n
    (Use global -v for verbose display.)"""
    options.update(ctx.obj)
    localEnv = LocalEnv(
        ensemble,
        options.get("home"),
        override_environment=options.get("use_environment") or "",
        readonly=True,
    )
    logger = logging.getLogger("unfurl")
    # report validation errors instead of aborting
    manifest = localEnv.get_manifest(skip_validation=True)
    verbose = ctx.obj["verbose"] > 0
    if output != "none":
        as_json = output == "json"
        summary, summary_json = manifest.status_summary(verbose or as_json)
        vstr = " (verbose) " if verbose else ""
        if output == "text":
            logger.info("Status summary:%s\n%s", vstr, summary, extra=dict(truncate=0))
        if as_json:
            text = json.dumps(summary_json, indent=2)
            click.echo(text)
    query = options.get("query")
    if query:
        trace = options.get("trace")
        assert manifest.rootResource
        result = manifest.rootResource.query(query, trace=trace)
        _print_query(query, result, bool(options.get("dangerously_show_secrets")))


@info_cli.command()
@click.pass_context
@click.argument("ensemble", default=".", type=click.Path(exists=False))
@click.option(
    "--use-environment",
    default=None,
    help="Use this environment.",
    metavar="NAME",
)
@click.option(
    "--output",
    type=click.Choice(["text", "json"]),
    default="text",
    help="Format of the output (default: text)",
)
def steps(ctx, ensemble, output="text", **options):
    """List the ensemble's pending steps.

    A waiting operation reports a step to manually carry out.
    Report its result with a job command's --step-result option."""
    from .ai.providers import choose_executor
    from .job import pending_steps, read_ai_settings
    from .reporting import format_pending_steps

    options.update(ctx.obj)
    localEnv = LocalEnv(
        ensemble,
        options.get("home"),
        override_environment=options.get("use_environment") or "",
        readonly=True,
    )
    manifest = localEnv.get_manifest(skip_validation=True)
    assert manifest.rootResource
    found = pending_steps(manifest.rootResource)
    if output == "json":
        click.echo(json.dumps(found, indent=2))
    elif found:
        executor, source = choose_executor(options.get("prompt_executor"), read_ai_settings(manifest))
        click.echo(format_pending_steps(found, source if executor == "caller" else None))
    else:
        click.echo("No steps are waiting for a result.")


@info_cli.command(short_help="Show the git status for paths relevant to this ensemble.")
@click.pass_context
@click.argument("project_or_ensemble_path", default=".", type=click.Path(exists=True))
@click.option(
    "--dirty",
    default=False,
    is_flag=True,
    help="Only show repositories with uncommitted changes",
)
@click.option(
    "--use-environment",
    default=None,
    help="Use this environment.",
    metavar="NAME",
)
def git_status(ctx, project_or_ensemble_path, dirty, **options):
    "Show the git status for paths relevant to the given project or ensemble."
    options.update(ctx.obj)
    localEnv = LocalEnv(
        project_or_ensemble_path,
        options.get("home"),
        can_be_empty=True,
        override_environment=options.get("use_environment") or "",
    )
    if localEnv.manifestPath:
        committer: Union["YamlManifest", "RepoView"] = localEnv.get_manifest(
            skip_validation=True
        )
    else:
        assert localEnv.project
        committer = localEnv.project.project_repoview
    statuses = committer.get_repo_status(dirty)
    if not statuses:
        click.echo("No status to display.")
    else:
        click.echo(statuses)


@info_cli.command()
@click.pass_context
@click.argument("path", default=".", type=click.Path(exists=False))
@click.option(
    "--use-environment",
    default="",
    help="Use this environment.",
    metavar="NAME",
)
@click.option(
    "--as-template",
    default=False,
    is_flag=True,
    help="Treat as an ensemble template.",
)
def validate(ctx, path, **options):
    """Validate the syntax of the given Unfurl project, ensemble, cloud map, or TOSCA file."""
    options.update(ctx.obj)
    localEnv = None
    doc_type = None
    doc = None
    try:
        overrides = dict(ENVIRONMENT=options.get("use_environment", ""))
        if options.get("as_template") or "template" in path:  # hack!
            overrides["format"] = "blueprint"
        localEnv = _get_local_env(path, options, overrides)
    except UnfurlBadDocumentError as e:
        if path.endswith(".py"):
            doc_type = "Python"
        elif e.doc and ("tosca_definitions_version" in e.doc or "node_types" in e.doc):
            doc = e.doc
            doc_type = "TOSCA"
        elif e.doc and e.doc.get("kind") == "CloudMap":
            doc = e.doc
            doc_type = "CloudMap"
        elif cloudmap_cli.is_literate_cloudmap(path):
            doc_type = "CloudMap"
        else:
            raise

    if doc_type == "Python":
        from tosca.python2yaml import python_src_to_yaml_obj
        from tosca.loader import using_resolver

        with open(path) as f, using_resolver(
            _stub_resolver({}, localEnv), os.path.dirname(os.path.abspath(path))
        ):
            python_src_to_yaml_obj(f.read(), dict(__file__=os.path.abspath(path)))
    elif doc_type == "TOSCA":
        assert doc
        from .manifest import Manifest
        from .spec import ToscaSpec

        if localEnv and localEnv.project:
            m = Manifest(path, localEnv=localEnv)
            # report validation errors instead of aborting
            m._set_spec(dict(service_template=doc), skip_validation=True)
        else:
            ToscaSpec(
                doc,
                path=path,
                skip_validation=True,
                resolver=_stub_resolver(doc),
            )
    elif doc_type == "CloudMap":
        cloudmap_cli.validate_cloudmap(path, localEnv or _cloudmap_local_env(path, options, overrides))
        click.echo(f"Validated cloudmap at {path}")


def _cloudmap_local_env(path: str, options: dict, overrides: dict) -> Optional[LocalEnv]:
    """The environment of the project holding the cloudmap at ``path``, found
    as :func:`_get_local_env` finds it without loading the file, or None."""
    try:
        return LocalEnv(path, options.get("home"), overrides=overrides, can_be_empty=True)
    except UnfurlError:
        return None


def _get_local_env(path, options, overrides):
    localEnv = LocalEnv(
        path, options.get("home"), overrides=overrides, can_be_empty=True
    )
    if localEnv.manifestPath:
        # report validation errors instead of aborting
        localEnv.get_manifest(skip_validation=True)
    elif localEnv.project:
        # found project without an ensemble, try to validate the ensemble-template.yaml
        template = os.path.join(
            localEnv.project.projectRoot, DefaultNames.EnsembleTemplate
        )
        if not os.path.isfile(template):
            click.echo(
                f"No ensemble or ensemble template found in project at {localEnv.project.projectRoot}"
            )
        else:
            overrides["format"] = "blueprint"
            localEnv = LocalEnv(template, options.get("home"), overrides=overrides)
            # report validation errors instead of aborting
            localEnv.get_manifest(skip_validation=True)
    return localEnv


@info_cli.command()
@click.pass_context
@click.option(
    "--semver",
    default=False,
    is_flag=True,
    help="Print the released semantic version.",
)
@click.option(
    "--remote",
    default=False,
    is_flag=True,
    help="Also print the version installed in the current runtime.",
)
def version(ctx, semver=False, remote=False, **options):
    """Print the current version of Unfurl."""
    options.update(ctx.obj)
    if semver:
        click.echo(__version__())
    else:
        click.echo(f"unfurl version {semver_prerelease()}+{get_package_digest()}")

    if remote and not options.get("no_runtime"):
        home_path = get_home_config_path(options.get("home"))
        if home_path:
            click.echo("Remote:")
            _run(home_path, options)


@info_cli.command()
@click.pass_context
@click.argument("cmd", nargs=-1)
def help(ctx, cmd=()):
    """Get help on a command, or on a command's subcommand, like "unfurl help ai check"."""
    if not cmd:
        click.echo(cli.get_help(ctx.parent), color=ctx.color)
        return

    command_ctx = ctx.parent
    for name in cmd:
        group = command_ctx.command
        command = (
            group.get_command(command_ctx, name)
            if isinstance(group, click.Group)
            else None
        )
        if not command:
            raise click.UsageError(
                f"no help found for unknown command '{' '.join(cmd)}'", ctx=ctx
            )
        command_ctx = command.context_class(command, info_name=name, parent=command_ctx)
    click.echo(command_ctx.command.get_help(command_ctx), color=ctx.color)


@utility_cli.command()
@click.pass_context
@click.argument(
    "project_or_ensemble_path",
    default=".",
    envvar="UNFURL_SERVE_PATH",
    type=click.Path(exists=True),
)
@click.option("--port", default=8081, help="Port to listen on (default: 8081)")
@click.option(
    "--address",
    default="localhost",
    help="Host to listen on (0.0.0.0 for external connections) (default: localhost)",
)
@click.option(
    "--secret",
    envvar="UNFURL_SERVE_SECRET",
    show_envvar=True,
    help='Require secret as Authorization: Bearer <secret> header or "secret" URL parameter.',
)
@click.option(
    "--clone-root",
    default="./repos",
    help="Where to clone repositories (default: ./repos)",
    envvar="UNFURL_CLONE_ROOT",
    show_envvar=True,
    type=click.Path(exists=False),
)
@click.option(
    "--cloud-server",
    envvar="UNFURL_CLOUD_SERVER",
    show_envvar=True,
    help="Unfurl Cloud server URL to connect to.",
)
@click.option(
    "--cors",
    envvar="UNFURL_SERVE_CORS",
    show_envvar=True,
    help='enable CORS with origin (e.g. "*")',
)
@click.option(
    "--gui", envvar="UNFURL_SERVE_GUI", is_flag=True, help="Serve the Unfurl GUI app"
)
def serve(
    ctx,
    port,
    address,
    secret,
    clone_root,
    project_or_ensemble_path,
    cors,
    cloud_server,
    gui,
    **options,
):
    """Run Unfurl's built-in web server."""
    options.update(ctx.obj)
    # env vars need to set before importing serve
    if cors:
        os.environ["UNFURL_SERVE_CORS"] = cors
    os.environ["UNFURL_SERVE_PATH"] = project_or_ensemble_path
    os.environ["UNFURL_CLONE_ROOT"] = clone_root
    if cloud_server:
        os.environ["UNFURL_CLOUD_SERVER"] = cloud_server
    from .server import serve

    try:
        serve.serve(
            address,
            port,
            secret,
            clone_root,
            project_or_ensemble_path,
            options,
            cloud_server,
            gui,
        )
    except OSError as err:
        if err.errno != errno.EADDRINUSE:
            raise
        ports = str(port)
        if serve.app.config.get("CACHE_TYPE") == "RedisCache":
            # the proxy listens on port and Python on the backend port
            ports += f" or {serve._backend_port(port)}"
        raise click.ClickException(
            f"Can't listen on {address} port {ports}: address already in use. "
            "Stop the other server or use --port to choose another port."
        ) from err


info_cli.add_command(job_cli.job)
utility_cli.add_command(ai_cli.ai)
utility_cli.add_command(cloudmap_cli.cloudmap)


cli = click.RichCommandCollection(
    "unfurl",
    callback=click.pass_context(_cli),
    sources=[deploy_cli, project_cli, utility_cli, info_cli],
)
cli.params = deploy_cli.params  # needed to show global options in docs and rich-click

click.rich_click.COMMAND_GROUPS["unfurl"] = [
    CommandGroupDict(name=c.name.split()[0], commands=list(c.commands))  # type: ignore
    for c in cli.sources
]


def _discard_terminal_output() -> None:
    """Stop writing to a terminal that closed: the errors would keep a job from saving its state."""
    devnull = os.open(os.devnull, os.O_WRONLY)
    for fd in (1, 2):
        try:  # isatty() is false once it has closed
            is_file = not stat.S_ISCHR(os.fstat(fd).st_mode)
        except OSError:  # macOS revokes it when its shell has ended
            is_file = False
        if not is_file:
            os.dup2(devnull, fd)
    os.close(devnull)


class _PipeOutput(io.FileIO):
    """Discards what's written after the pipe's reader has ended."""

    def write(self, data: "ReadableBuffer", /) -> int:
        try:
            return super().write(data)
        except BrokenPipeError:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, self.fileno())
            os.close(devnull)
            return super().write(data)


def _ignore_closed_pipes() -> None:
    """Keep a job running and saving its state if it can't write to stdout or stderr anymore."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        try:
            fd = stream.fileno()
            is_pipe = stat.S_ISFIFO(os.fstat(fd).st_mode)
        except (OSError, ValueError):  # not a file
            continue
        if not is_pipe or not isinstance(stream, io.TextIOWrapper):
            continue
        with contextlib.suppress(BrokenPipeError):
            stream.flush()
        output = io.TextIOWrapper(
            io.BufferedWriter(_PipeOutput(fd, "w", closefd=False)),
            encoding=stream.encoding,
            errors=stream.errors,
            line_buffering=stream.line_buffering,
            write_through=stream.write_through,
        )
        setattr(sys, name, output)
        for handler in logging.getLogger().handlers:
            if isinstance(handler, logging.StreamHandler) and handler.stream is stream:
                handler.setStream(output)


def _exit_on_signal(signum: int, frame: Optional[FrameType]) -> None:
    if signum == getattr(signal, "SIGHUP", None):
        # both a terminal and its shell can send one
        signal.signal(signum, signal.SIG_IGN)
        _discard_terminal_output()
    else:
        # restore the default so a second signal terminates immediately
        signal.signal(signum, signal.SIG_DFL)
    raise SystemExit(128 + signum)


def _install_termination_handlers() -> None:
    """Turn SIGTERM and SIGHUP into SystemExit so cleanup handlers run."""
    # otherwise a signal sent to unfurl alone (kill, docker stop) orphans the commands it's running
    sigs = [signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):  # not on Windows
        sigs.append(signal.SIGHUP)
    for sig in sigs:
        if signal.getsignal(sig) == signal.SIG_DFL:
            signal.signal(sig, _exit_on_signal)


def main():
    _install_termination_handlers()
    obj = {"standalone_mode": False}
    try:
        rv = cli(standalone_mode=False, obj=obj)
        sys.exit(rv or 0)
    except click.Abort:
        click.secho("Aborted!", fg="red", err=True)
        sys.exit(1)
    except click.ClickException as e:
        if obj.get("verbose", 0) > 0:
            traceback.print_exc(file=sys.stderr)
        click.secho(f"Error: {e.format_message()}", fg="red", err=True)
        sys.exit(e.exit_code)
    except Exception as err:
        if obj.get("verbose", 0) > 0:
            traceback.print_exc(file=sys.stderr)
        else:
            click.secho("Exiting with error: " + str(err), fg="red", err=True)
        sys.exit(1)


def vaultclient():
    try:
        localEnv = LocalEnv(".", can_be_empty=True)
    except Exception as err:
        click.echo(str(err), err=True)
        return 1
    # XXX check for --vault-id and pass to get_vault_password
    print(localEnv.get_vault_password() or "")
    return 0


if __name__ == "__main__":
    main()
