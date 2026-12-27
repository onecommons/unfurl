# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""The ``unfurl job`` commands."""

import json
import os
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional

import rich_click as click
from click import Context
from click.core import ParameterSource

from .approval import job_options, load_request, run_and_wait
from .jobruns import RUNNING, UNKNOWN, JobRun, find_runs, task_names
from .localenv import LocalEnv
from .runtime import ListedStep
from .util import UnfurlError


POLL_INTERVAL = 0.5  # seconds between looking whether a job has ended
STILL_RUNNING = 75  # the exit code of "job wait" when it stops waiting


@click.group(
    short_help="Follow the jobs that run on an ensemble.",
    epilog='Run "unfurl help job COMMAND" for help on one of these commands.',
)
def job() -> None:
    """Follow the jobs that run on an ensemble, also ones that another shell started.

    They only see the jobs that ran in this copy of the ensemble. "approve" runs a job that a chat
    planned."""


_ensemble_option = click.option(
    "--ensemble",
    default="",
    type=click.Path(exists=False),
    help="The job's ensemble (default: search the current directory and its parents)",
)
_output_option = click.option(
    "--output",
    type=click.Choice(["text", "json"]),
    default="text",
    help="Format of the output (default: text)",
)


def _find_ensemble(ctx: Context, ensemble: str) -> LocalEnv:
    local_env = LocalEnv(ensemble, ctx.obj.get("home"), readonly=True)
    if not local_env.manifestPath:
        raise UnfurlError("Can't find an ensemble here: name one with --ensemble")
    return local_env


def _find_runs(ctx: Context, ensemble: str) -> List[JobRun]:
    return find_runs(_find_ensemble(ctx, ensemble).manifestPath or "")


def _pending_steps(ctx: Context, ensemble: str, found: Dict[str, Any]) -> List[ListedStep]:
    """The steps a job that ended handed out and that still need a result."""
    step_ids = {task["step_id"] for task in found["waiting"] if "step_id" in task}
    if not step_ids or found["phase"] == RUNNING:
        return []
    from .job import pending_steps

    manifest = _find_ensemble(ctx, ensemble).get_manifest(skip_validation=True)
    assert manifest.rootResource
    return [step for step in pending_steps(manifest.rootResource) if step["step_id"] in step_ids]


def _get_run(ctx: Context, ensemble: str, job_id: Optional[str]) -> JobRun:
    runs = _find_runs(ctx, ensemble)
    for run in runs:
        if not job_id or run.id == job_id:
            return run
    if job_id:
        raise UnfurlError(f"No job {job_id} ran in this copy of the ensemble")
    raise UnfurlError("No job ran in this copy of the ensemble")


@job.command("list")
@click.pass_context
@click.argument("ensemble", default="", type=click.Path(exists=False))
@click.option(
    "--limit", default=10, type=click.IntRange(min=1), help="Show at most this many (default: 10)"
)
@_output_option
def list_jobs(ctx: Context, ensemble: str, limit: int, output: str) -> None:
    """List the jobs that are running on the ensemble and the ones that ran last, newest first."""
    runs = _find_runs(ctx, ensemble)[:limit]
    if output == "json":
        found = [
            # the phase comes first, as it can update the record
            {"phase": run.phase(), **run.record, "run_file": run.path}
            for run in runs
        ]
        click.echo(json.dumps(found, indent=2))
        return
    if not runs:
        click.echo("No jobs ran in this copy of the ensemble.")
    for run in runs:
        phase = run.phase()
        dryrun = " (dry run)" if run.record.get("dryrun") else ""
        click.echo(
            f"{run.id}  {run.record['started']}  {run.record['workflow']}{dryrun}  {phase}"
        )


def _print_tasks(title: str, tasks: List[Dict[str, Any]]) -> None:
    if tasks:
        click.echo(f"{title}: {task_names(tasks)}")


def _print_run(found: Dict[str, Any]) -> None:
    click.echo(f"Job {found['job']}: {found['phase']}")
    dryrun = " (dry run)" if found.get("dryrun") else ""
    click.echo(f"Workflow: {found['workflow']}{dryrun}")
    ended = f", ended: {found['ended']}" if "ended" in found else ""
    click.echo(f"Started: {found['started']}{ended}")
    if found["phase"] == UNKNOWN:
        click.echo(
            f"It started as process {found['pid']} on {found['host']},"
            " so this machine can't tell whether it's still running."
        )
    _print_tasks("Interrupted", found["interrupted"])
    _print_tasks("Running", found["running"])
    _print_tasks("Waiting", found["waiting"])
    _print_tasks("Failed", [task for task in found["finished"] if task["status"] == "error"])
    _print_tasks("Finished", [task for task in found["finished"] if task["status"] != "error"])
    click.echo(f"Log: {found['log']}")
    if "output" in found:
        click.echo(f"Output: {found['output']}")
    if found.get("events"):
        click.echo(f"Events: {found['events']}")


@job.command()
@click.pass_context
@click.argument("job_id", required=False)
@_ensemble_option
@_output_option
def status(ctx: Context, job_id: Optional[str], ensemble: str, output: str) -> None:
    """Show how a job is going: its phase and the tasks that run, wait and have finished.

    Without JOB_ID, show the ensemble's latest job.

    The phase is running, waiting_for_caller (it ended with tasks that wait for a result or are
    paused), completed, failed, cancelled, interrupted (a signal stopped it) or unknown
    (it ran on another machine)."""
    _show(ctx, ensemble, _get_run(ctx, ensemble, job_id), output)


def _show(ctx: Context, ensemble: str, run: JobRun, output: str) -> None:
    found = run.as_json()
    if output == "json":
        found["pending_steps"] = _pending_steps(ctx, ensemble, found)
        click.echo(json.dumps(found, indent=2))
    else:
        _print_run(found)


@job.command()
@click.pass_context
@click.argument("job_id", required=False)
@click.option(
    "--timeout",
    type=click.FloatRange(min=0),
    default=None,
    help="Stop waiting after this many seconds (default: no limit)",
)
@_ensemble_option
@_output_option
def wait(
    ctx: Context, job_id: Optional[str], timeout: Optional[float], ensemble: str, output: str
) -> None:
    """Wait until a job ends, then show how it ended.

    Without JOB_ID, wait for the ensemble's latest job.

    The exit code is the job's own, which depends on its --jobexitcode option. It isn't 0 if the
    job was interrupted, and it's 75 if it's still running after --timeout seconds."""
    run = _get_run(ctx, ensemble, job_id)
    deadline = None if timeout is None else time.monotonic() + timeout
    while (phase := run.phase()) == RUNNING:
        left = POLL_INTERVAL if deadline is None else deadline - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(left, POLL_INTERVAL))
    if phase == UNKNOWN:
        raise UnfurlError(
            f"Job {run.id} started on {run.record.get('host')},"
            " so this machine can't tell when it ends"
        )
    _show(ctx, ensemble, run, output)
    ctx.exit(STILL_RUNNING if phase == RUNNING else run.record.get("exit_code", 64))


def _global_options(ctx: Context) -> List[str]:
    """The global options on this command's command line, except --prompt-executor."""
    root = ctx.find_root()
    options: List[str] = []
    for param in root.command.params:
        name = param.name or ""
        if (
            not isinstance(param, click.Option)
            or name == "prompt_executor"
            or root.get_parameter_source(name) != ParameterSource.COMMANDLINE
        ):
            continue
        value = root.params[name]
        option = max(param.opts, key=len)
        if param.count:
            options += [option] * value
        else:
            options.append(option if param.is_flag else f"{option}={value}")
    return options


@job.command()
@click.pass_context
@click.argument("ensemble", default="", type=click.Path(exists=False))
def approve(ctx: Context, ensemble: str) -> None:
    """Review the job that a chat planned last on the ensemble, and run it if you say yes.

    The chat asks you to run this, unless you set approve_jobs to chat in the environment's ai
    section. It plans the job again, shows its tasks and the step results it applies, and says what
    changed since the chat's plan. Then it always asks: --approve and UNFURL_APPROVE have no effect.

    The job runs in this terminal. The exit code is the job's own, or 1 if you say no. It's 64 if the
    job failed, and 65 if it ended with tasks waiting for a result."""
    if not sys.stdin.isatty():
        raise click.UsageError("unfurl job approve needs a terminal, so that you can answer it")
    path = os.path.realpath(_find_ensemble(ctx, ensemble).manifestPath or "")
    request, request_hash = load_request(path)
    if not request:
        raise UnfurlError(
            f"No job is waiting for your approval on {path}. Ask the chat to plan the job again."
        )
    from .detach import unfurl_command

    with tempfile.TemporaryDirectory() as folder:
        command = unfurl_command(
            [
                *_global_options(ctx),
                "--prompt-executor=caller",
                request["workflow"],
                "--jobexitcode=error",
                f"--approval-request={request_hash}",
                *job_options(
                    folder, request["instances"], request["dryrun"], request["step_results"]
                ),
                path,
            ]
        )
        code = run_and_wait(command)
    ctx.exit(code)


@job.command()
@click.pass_context
@click.argument("job_id")
@click.option(
    "--now", is_flag=True, default=False, help="Interrupt the running task instead of waiting for it."
)
@_ensemble_option
def cancel(ctx: Context, job_id: str, now: bool, ensemble: str) -> None:
    """Ask a job to stop. It finishes its current task and pauses the rest: the next job continues.

    With --now, the job interrupts its current task and records it as failed. The command that task
    was running gets time to clean up (see "stop_grace_period" in the shell configurator).

    This returns at once: "unfurl job wait" waits until the job has stopped."""
    run = _get_run(ctx, ensemble, job_id)
    phase = run.phase()
    if phase == UNKNOWN:
        raise UnfurlError(f"Job {job_id} started on {run.record.get('host')}: cancel it there")
    if phase != RUNNING:
        raise UnfurlError(f"Job {job_id} isn't running, it's {phase}")
    if now and not run.on_this_host:
        raise UnfurlError(f"Job {job_id} started on {run.record.get('host')}: interrupt it there")
    if not run.cancel(now):
        click.echo(f"Job {job_id} is already being interrupted.")
    elif now:
        click.echo(f"Interrupting job {job_id}.")
    else:
        running = task_names(run.progress().running)
        after = f": {running}" if running else ""
        click.echo(f"Job {job_id} will stop after its current task{after}.")
