# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""The ``unfurl job`` commands."""

import json
from typing import Any, Dict, List, Optional

import rich_click as click
from click import Context

from .jobruns import INTERRUPTED, UNKNOWN, JobRun, find_runs, task_names
from .localenv import LocalEnv
from .util import UnfurlError


@click.group(
    short_help="Follow the jobs that run on an ensemble.",
    epilog='Run "unfurl help job COMMAND" for help on one of these commands.',
)
def job() -> None:
    """Follow the jobs that run on an ensemble, also ones that another shell started.

    They only see the jobs that ran in this copy of the ensemble."""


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


def _find_runs(ctx: Context, ensemble: str) -> List[JobRun]:
    local_env = LocalEnv(ensemble, ctx.obj.get("home"), readonly=True)
    if not local_env.manifestPath:
        raise UnfurlError("Can't find an ensemble here: name one with --ensemble")
    return find_runs(local_env.manifestPath)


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
    if found["phase"] == INTERRUPTED:
        click.echo(f"Its process, {found['pid']}, isn't running any more.")
    _print_tasks("Interrupted", found.get("interrupted", []))
    _print_tasks("Running", found.get("running", []))
    _print_tasks("Waiting", found["waiting"])
    _print_tasks("Failed", [task for task in found["finished"] if task["status"] == "error"])
    _print_tasks("Finished", [task for task in found["finished"] if task["status"] != "error"])
    click.echo(f"Log: {found['log']}")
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
    paused), completed, failed, cancelled, interrupted (its process died) or unknown
    (it ran on another machine)."""
    found = _get_run(ctx, ensemble, job_id).as_json()
    if output == "json":
        click.echo(json.dumps(found, indent=2))
    else:
        _print_run(found)
