# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""The ``unfurl cloudmap`` and ``unfurl search`` commands."""

import json
import os
from typing import Optional, Tuple

import rich_click as click
from typing_extensions import Literal

from ..localenv import LocalEnv
from ..tosca_plugins.cloudmap_defs import RECORD_SECTIONS, section_of
from ..util import UnfurlValidationError
from . import CloudMap

_SECTIONS = [section for _, section in RECORD_SECTIONS]


def _cloudmap_gc(
    local_env: LocalEnv,
    cloudmap: str,
    clone_root: Optional[str],
    commit: bool,
    dryrun: bool,
) -> None:
    """``unfurl cloudmap --gc``."""
    from .db import CloudMapDB
    from .gc import collect, find_garbage
    from .gitsync_db import GitSyncCloudMapDB

    if not commit and not dryrun:
        raise click.UsageError(
            "--gc needs --commit, or --dryrun to list what it would remove"
        )
    if (
        cloudmap == "cloudmap"
        and not CloudMap.get_config(local_env, cloudmap).repository
    ):
        raise click.UsageError(
            "no cloudmap repository is configured (cloudmaps.repositories.cloudmap)"
        )
    cloud_map = CloudMap.from_name(local_env, cloudmap, clone_root, "", True, commit)
    click.get_current_context().call_on_close(cloud_map.close)
    store = cloud_map.directory.store
    assert isinstance(store, CloudMapDB), "--gc needs a local clone of the cloudmap"
    repo = cloud_map.repo
    if repo:
        # what refers to a record may have been committed upstream since
        if repo.is_dirty():
            raise click.ClickException(
                f"{repo.working_dir} has uncommitted changes: commit or discard them"
            )
        if repo.repo.remotes and not local_env.pull_repo(repo, cloud_map.source_branch):
            raise click.ClickException(
                f"couldn't fast-forward {repo.working_dir} from its remote (the log "
                "has git's output): it may have commits to push or merge first"
            )
        store.reload()
    if isinstance(store, GitSyncCloudMapDB) and store.invalid:
        raise UnfurlValidationError(
            f"git-sync rejected records in {store.file}, so what they refer to "
            "can't be seen: fix them first"
        )
    garbage = find_garbage(store) if dryrun else collect(store)
    for record in garbage:
        verb = "would remove" if dryrun else "removed"
        click.echo(f"{verb} {type(record).__name__} {record.key}")
    if not garbage:
        click.echo("nothing to collect")
    elif not dryrun:
        keys = ", ".join(record.key for record in garbage[:10])
        more = f" and {len(garbage) - 10} more" if len(garbage) > 10 else ""
        cloud_map.save(f"Collect {len(garbage)} orphaned dependencies: {keys}{more}")



@click.command(short_help="Manage a cloud map.")
@click.pass_context
@click.argument("cloudmap", default="cloudmap")
@click.option(
    "--sync",
    default=None,
    help='Sync (import then export) the given repository host ("local", name, or url).',
    metavar="HOST",
)
@click.option(
    "--import",
    default=None,
    help='Update the cloudmap with the given repository host ("local", name, or url).',
    metavar="HOST",
)
@click.option(
    "--export",
    default=None,
    help='Update the given repository host ("local", name, or url) with the local repositories recorded in the cloudmap.',
    metavar="HOST",
)
@click.option(
    "--namespace",
    default=None,
    help="Apply command only to repositories in this folder or group.",
)
@click.option(
    "--repository",
    default="",
    help="Apply command only to this one repository (matches key).",
)
@click.option(
    "--clone-root",
    type=click.Path(exists=False),
    help='Directory to clone repositories to (use "" to override config and disable cloning).',
)
@click.option(
    "--visibility",
    type=click.Choice(["public", "any"]),
    help="Only filter projects by visibility (overrides config).",
)
@click.option(
    "--project",
    type=click.Path(exists=True),
    help='Unfurl project to use. (Default: ".")',
)
@click.option(
    "--skip-analysis",
    default=False,
    is_flag=True,
    help="Don't analyze files in repositories",
    hidden=True,
)
@click.option(
    "--analyze",
    default="default",
    type=click.Choice(["default", "yes", "no", "save-only", "metadata"]),
    help='Analyze files. "save-only": save locally but don\'t analyze; "metadata": analyze but don\'t save; default is "yes" with --import, "no" with --add',
)
@click.option(
    "--force",
    default=False,
    is_flag=True,
    help="Force push to repository host",
)
@click.option(
    "--dryrun",
    default=False,
    is_flag=True,
    help="Do not modify the repository host, just do a dry run.",
)
@click.option(
    "--commit",
    default=False,
    is_flag=True,
    help="Commit changes to the cloud map repository.",
)
@click.option(
    "--add",
    multiple=True,
    metavar="URL",
    help="Add a record for the given URL to the cloudmap. Repeatable. With "
    "--analyze yes, a URL already there is analyzed again, and the records it "
    "no longer produces stay but no longer list it as a source.",
)
@click.option(
    "--gc",
    default=False,
    is_flag=True,
    help="Remove records marked as dependent and no longer referenced by other records.",
)
@click.option(
    "--graph",
    default=None,
    metavar="URL",
    is_flag=False,
    flag_value="",
    help="Print a graph of cloudmap records starting from URL (or all if empty).",
)
@click.option(
    "--graph-format",
    default="text",
    type=click.Choice(["text", "json"]),
    help="Output format for --graph (default: text).",
)
@click.option(
    "--local-cloudmap",
    default=None,
    metavar="PATH",
    is_flag=False,
    flag_value="",
    help="Record local clones with uncommitted changes or branches that differ "
    "from their remotes' in the cloudmap file at PATH.",
)
def cloudmap(
    ctx,
    cloudmap: str,
    sync: str,
    project: Optional[str],
    namespace: Optional[str] = None,
    clone_root: Optional[str] = None,
    visibility: Optional[str] = None,
    skip_analysis: bool = False,
    force: bool = False,
    dryrun: bool = False,
    repository: str = "",
    commit: bool = False,
    add: Tuple[str, ...] = (),
    analyze: Literal["yes", "no", "save-only", "default", "metadata"] = "default",
    graph: Optional[str] = None,
    graph_format: str = "text",
    gc: bool = False,
    local_cloudmap: Optional[str] = None,
    **options,
):
    """Manage a cloud map.

    [CLOUDMAP] is either a named cloudmap, a git url, or a local path.
    (Default: "cloudmap")
    """
    options.update(ctx.obj)
    local_env = LocalEnv(
        project,
        options.get("home"),
        can_be_empty=True,
        readonly=True,
        create_if_missing=True,
    )
    if gc:
        others = dict(
            add=add,
            sync=sync,
            graph=graph is not None,
            local_cloudmap=local_cloudmap is not None,
            repository=repository,
            namespace=namespace,
            visibility=visibility,
            force=force,
            analyze=analyze != "default",
            skip_analysis=skip_analysis,
            **{name: options.get(name) for name in ("import", "export")},
        )
        combined = [f"--{n.replace('_', '-')}" for n, value in others.items() if value]
        if combined:
            raise click.UsageError(f"--gc can't be combined with {', '.join(combined)}")
        _cloudmap_gc(local_env, cloudmap, clone_root, commit, dryrun)
        return
    if graph is not None:
        cloud_map = CloudMap.from_name(
            local_env, cloudmap, clone_root, "", True, False, use_server=True
        )
        ctx.call_on_close(cloud_map.close)
        from ..reporting import cloudmap_graph_json, cloudmap_graph_console

        if graph_format == "json":
            result = cloudmap_graph_json(cloud_map.directory.store, graph)
            click.echo(json.dumps(result, indent=2))
        else:
            cloudmap_graph_console(cloud_map.directory.store, graph)
        return
    # --sync, --import, --export set the name of the repository host
    host_name = sync or options.get("import", "") or options.get("export", "")
    # `--commit` on its own commits records an earlier run left staged on a
    # cloudmap server (see CloudMap.flush)
    flushing = commit and not add and not host_name
    importing = add or sync or options.get("import")
    if local_cloudmap:
        # relative to where it's run, not the project
        local_cloudmap = os.path.abspath(os.path.expanduser(local_cloudmap))
    if local_cloudmap is not None and not importing:
        # nothing to compare forks after: save the local clones now
        cloud_map = CloudMap.from_name(local_env, cloudmap, clone_root, "", True, False)
        ctx.call_on_close(cloud_map.close)
        path = local_cloudmap or cloud_map.directory.local_cloudmap
        if not path:
            raise click.UsageError(
                "--local-cloudmap needs a PATH: no local_cloudmap is configured"
            )
        cloud_map.directory.save_local_repositories(path)
        click.echo(f"saved local clones to {path}")
        if not flushing and not host_name:  # --export carries on
            return
    if not add and not host_name and not flushing:
        click.echo(
            "nothing to do (use one of --export, --import, --add, --graph,"
            " --gc, --local-cloudmap, --commit, or --sync)"
        )
        return
    # get the host first so we know branch to use in the cloud map repository
    if add or flushing:
        host = None
    else:
        host = CloudMap.get_host(
            local_env,
            host_name,
            namespace or "",
            clone_root or "",
            visibility,
            repository,
        )
    cloud_map = CloudMap.from_name(
        local_env,
        cloudmap,
        clone_root,
        host.host_branch if host else "",
        skip_analysis or analyze in ("no", "metadata"),
        commit,
        # adding records can go straight to a cloudmap server; syncing with a
        # repository host can't, since that merges and commits a local clone
        use_server=bool(add or flushing),
    )
    ctx.call_on_close(cloud_map.close)
    if local_cloudmap:
        # saved where the import compares forks
        cloud_map.directory.local_cloudmap = local_cloudmap
    if flushing:
        if cloud_map.flush("Commit pending cloudmap records"):
            click.echo("committed pending records")
        else:
            click.echo("nothing to commit")
        return
    if add:
        added = []
        failed = []
        for url in add:
            r = cloud_map.analyze_url(url, analyze)
            if r:
                added.append(r)
            else:
                failed.append(url)
        cloud_map.directory.compare_forks()
        if added:
            names = ", ".join(f"{r.__class__.__name__}({r.key})" for r in added)
            cloud_map.save(f"Added {len(added)} record(s): {names}")
        for url in failed:
            click.echo(f"{url} skipped: already added or failed to add record")
        return
    assert host
    host.dryrun = dryrun
    if (options.get("import") or sync) and (options.get("export") or sync):
        cloud_map.check_sync()
    if options.get("import") or sync:
        changed = cloud_map.from_host(host)
    else:
        changed = False
    if options.get("export") or sync:
        cloud_map.to_host(host, changed, force, bool(sync))

    # elif clone_root:
    #     cloud_map = CloudMap.from_name(localEnv, cloudmap, "local")
    #     cloud_map.from_provider(namespace, download)


@click.command(short_help="Search a cloud map's records.")
@click.pass_context
@click.argument("cloudmap", default="cloudmap")
@click.option(
    "--project",
    type=click.Path(exists=True),
    help='Unfurl project to use. (Default: ".")',
)
@click.option(
    "--path",
    default="",
    metavar="FILE",
    help="The cloud map's file, in its repository or on its server, instead of "
    "the configured one.",
)
@click.option(
    "--kind",
    type=click.Choice(_SECTIONS),
    help="Only records in this section.",
)
@click.option(
    "--type",
    "types",
    multiple=True,
    metavar="NAME",
    help="Only records of this type, or of a type that extends it. Repeatable: "
    "a record of any one of the types will match.",
)
@click.option(
    "--filter",
    "filters",
    multiple=True,
    metavar="EXPR",
    help="Only records whose value at a JSON Pointer path matches: PATH=VALUE "
    "(equals the value, or is an array containing it), PATH!=VALUE (doesn't), "
    "PATH^=PREFIX (a string starting with it), PATH<:TYPE (a string, array "
    "element or object key that is the type or a subtype), PATH:>TYPE (the "
    "type or a supertype), or PATH (the path exists). A leading ! negates the "
    "expression. Quote a path or value as a JSON string to include = or ,, "
    "and quote the expression for the shell: --filter '/type<:tosca.nodes.Compute'. "
    "Repeatable.",
)
@click.option(
    "--any",
    "any_terms",
    multiple=True,
    metavar="TERMS",
    help="Only records matching at least one of these comma-separated --filter "
    "expressions. Repeatable: every --any has to match.",
)
@click.option(
    "--exists",
    multiple=True,
    metavar="PATH",
    help="Only records where this JSON Pointer path exists, read whole. Repeatable.",
)
@click.option(
    "--text",
    default="",
    metavar="TEXT",
    help="Only records with TEXT in their key, a string value or a key that's"
    " a URL or type name, ignoring case.",
)
@click.option(
    "--key",
    default="",
    metavar="KEY",
    help="Only the records at this key or with a version at it, in every section"
    " or the --kind one.",
)
@click.option(
    "--limit",
    type=click.IntRange(min=1),
    help="Print at most this many records.",
)
@click.option(
    "--output",
    type=click.Choice(["text", "json", "yaml"]),
    default="text",
    help="text: each record found and what it references, as `unfurl cloudmap "
    "--graph` prints it; json or yaml: the records found, as a cloud map "
    "document. (Default: text)",
)
def search(
    ctx,
    cloudmap: str,
    project: Optional[str],
    path: str,
    kind: Optional[str],
    types: Tuple[str, ...],
    filters: Tuple[str, ...],
    exists: Tuple[str, ...],
    any_terms: Tuple[str, ...],
    text: str,
    key: str,
    limit: Optional[int],
    output: str,
    **options,
):
    """Print the records in a cloud map that match every option given.

    [CLOUDMAP] is either a named cloudmap, a git url, or a local path; one
    configured with a server is searched there. (Default: "cloudmap")
    """
    from .db import CloudMapDB
    from .proxy import CloudMapProxyError

    options.update(ctx.obj)
    local_env = LocalEnv(
        project,
        options.get("home"),
        can_be_empty=True,
        readonly=True,
        create_if_missing=True,
    )
    cloud_map = CloudMap.from_name(
        local_env, cloudmap, None, "", True, False, use_server=True, path=path
    )
    ctx.call_on_close(cloud_map.close)
    store = cloud_map.directory.store
    try:
        found = store.search(
            kind or "",
            types,
            filters,
            exists,
            any=any_terms,
            text=text,
            limit=limit,
            key=key,
        )
        records = list(found)
    except ValueError as e:
        raise click.UsageError(str(e))
    except CloudMapProxyError as e:
        raise click.ClickException(str(e))
    order = {section: i for i, section in enumerate(_SECTIONS)}
    records.sort(key=lambda record: (order[section_of(record)], record.key))
    if output == "text":
        if not records:
            click.echo("No records match.")
            return
        from ..reporting import cloudmap_graph_console_from

        roots = [(section_of(record), record.key) for record in records]
        cloudmap_graph_console_from(store, roots)
        return
    doc = {
        key: value
        for key, value in CloudMapDB.make_empty_cloudmap().items()
        if key in ("apiVersion", "kind")
    }
    for record in records:
        doc.setdefault(section_of(record), {})[record.key] = record.asdict()
    if output == "json":
        click.echo(json.dumps(doc, indent=2))
    else:
        from io import StringIO
        from ..yamlloader import yaml

        stream = StringIO()
        yaml.dump(doc, stream)
        click.echo(stream.getvalue(), nl=False)
