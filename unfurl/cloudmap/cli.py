# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""The ``unfurl cloudmap`` commands."""

import json
import os
import re
import tempfile
from typing import Callable, Optional, Tuple, TypeVar

import rich_click as click
from click import Context
from typing_extensions import Literal

from ..localenv import LocalEnv
from ..tosca_plugins.cloudmap_defs import RECORD_SECTIONS, section_of
from ..util import UnfurlValidationError
from . import CloudMap, _backend

_SECTIONS = [section for _, section in RECORD_SECTIONS]


def _cloudmap_gc(
    local_env: LocalEnv,
    cloudmap: str,
    clone_root: Optional[str],
    commit: bool,
    dryrun: bool,
) -> None:
    """``unfurl cloudmap gc``."""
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


F = TypeVar("F", bound=Callable[..., object])


def _local_env(ctx: Context, project: Optional[str]) -> LocalEnv:
    return LocalEnv(
        project,
        ctx.obj.get("home"),
        can_be_empty=True,
        readonly=True,
        create_if_missing=True,
    )


def _cloudmap_options(f: F) -> F:
    """The options that say which cloud map and project a command uses."""
    f = click.option(
        "--project",
        type=click.Path(exists=True),
        help='Unfurl project to use. (Default: ".")',
    )(f)
    return click.option(
        "--cloudmap",
        "cloudmap_name",
        default="cloudmap",
        metavar="NAME",
        help='A named cloud map, a git url, or a local path. (Default: "cloudmap")',
    )(f)


# the options that select records: `search` prints them, `analyze` analyzes their keys
_SELECTION_OPTIONS = [
    click.option(
        "--kind",
        type=click.Choice(_SECTIONS),
        metavar="SECTION",
        help="Only records in this section: " + ", ".join(_SECTIONS) + ".",
    ),
    click.option(
        "--type",
        "types",
        multiple=True,
        metavar="NAME",
        help="Only records of this type, or of a type that extends it. Repeatable: "
        "a record of any one of the types will match.",
    ),
    click.option(
        "--filter",
        "filters",
        multiple=True,
        metavar="EXPR",
        help="Only records whose value at a JSON Pointer PATH matches EXPR, one of:\n\n"
        "\b\n"
        "PATH=VALUE    is or contains VALUE\n"
        "PATH!=VALUE   doesn't\n"
        "PATH^=PREFIX  starts with PREFIX\n"
        "PATH<:TYPE    is TYPE or a subtype\n"
        "PATH:>TYPE    is TYPE or a supertype\n"
        "PATH          exists\n"
        "!EXPR         negates EXPR\n\n"
        "A value contains VALUE if it's an array holding it. <: and :> test a "
        "string, an array's elements or an object's keys.\n\n"
        "The PATH $key is the record's key or a version's key, compared as text "
        "with =, != or ^=.\n\n"
        "A path segment ``*`` matches every member of an object and element of an "
        "array, and ``PREFIX*`` every member whose key starts with PREFIX; the "
        "expression matches if it matches at any of them.\n\n"
        "Quote a path or value as a JSON string to include =, , or a literal ``*``, "
        "and quote the expression for the shell: --filter '/type<:tosca.nodes.Compute'. "
        "Repeatable.",
    ),
    click.option(
        "--any",
        "any_terms",
        multiple=True,
        metavar="TERMS",
        help="Only records matching at least one of these comma-separated --filter "
        "expressions. Repeatable: every --any has to match.",
    ),
    click.option(
        "--exists",
        multiple=True,
        metavar="PATH",
        help="Only records where this JSON Pointer path exists, read whole. A "
        "segment ``*`` or ``PREFIX*`` is a wildcard, as in --filter. Repeatable.",
    ),
    click.option(
        "--text",
        default="",
        metavar="TEXT",
        help="Only records with TEXT in their key, a string value or a key that's"
        " a URL or type name, ignoring case.",
    ),
    click.option(
        "--key",
        default="",
        metavar="KEY",
        help="Only the records at this key or with a version at it, in every section"
        " or the --kind one.",
    ),
]


def _selection_options(f: F) -> F:
    for option in reversed(_SELECTION_OPTIONS):
        f = option(f)
    return f


def _clone_root_option(f: F) -> F:
    return click.option(
        "--clone-root",
        type=click.Path(exists=False),
        help='Directory to clone repositories to (use "" to override config and disable cloning).',
    )(f)


def _commit_option(f: F) -> F:
    return click.option(
        "--commit",
        default=False,
        is_flag=True,
        help="Commit changes to the cloud map repository.",
    )(f)


def _local_cloudmap_option(f: F) -> F:
    return click.option(
        "--local-cloudmap",
        default=None,
        metavar="PATH",
        is_flag=False,
        flag_value="",
        help="Record cloned local repositories with modifications in the cloud map file at PATH.",
    )(f)


def _analyze_options(f: F, local: bool = False) -> F:
    """--analyze, with the "local" choice only where ``local``."""
    f = click.option(
        "--skip-analysis",
        default=False,
        is_flag=True,
        help="Don't analyze files in repositories",
        hidden=True,
    )(f)
    choices = ["default", "yes", "no", "save-only", "metadata"]
    local_help = ""
    if local:
        choices.append("local")
        local_help = "local      analyze the local clone as it is\n"
    return click.option(
        "--analyze",
        default="default",
        type=click.Choice(choices),
        metavar="MODE",
        help="\b\n"
        "yes        import from the host and analyze files\n"
        "save-only  import and clone without analyzing\n"
        "metadata   refresh what the host reports, without analyzing\n"
        "no         only add what isn't there\n"
        + local_help
        + 'default    "yes" for import and sync, "no" for analyze',
    )(f)


def _analyze_options_with_local(f: F) -> F:
    return _analyze_options(f, local=True)


def _host_options(f: F) -> F:
    """The options that choose which repositories on a host a command applies to."""
    f = click.option(
        "--visibility",
        type=click.Choice(["public", "any"]),
        help="Only filter projects by visibility (overrides config).",
    )(f)
    f = click.option(
        "--repository",
        default="",
        help="Apply command only to this one repository (matches key).",
    )(f)
    return click.option(
        "--namespace",
        default=None,
        help="Apply command only to repositories in this folder or group.",
    )(f)


@click.group(
    short_help="Query, update, or sync a cloud map.",
    epilog='Run "unfurl help cloudmap COMMAND" for help on one of these commands.',
)
def cloudmap() -> None:
    """Manage a cloud map: sync it with a repository host, analyze urls, search and clean it up."""


def _sync_with_host(
    ctx: Context,
    mode: Literal["import", "export", "sync"],
    host_name: str,
    cloudmap_name: str,
    project: Optional[str],
    namespace: Optional[str],
    repository: str,
    clone_root: Optional[str],
    visibility: Optional[str],
    analyze: str,
    skip_analysis: bool,
    force: bool,
    dryrun: bool,
    commit: bool,
    local_cloudmap: Optional[str],
) -> None:
    if dryrun and commit:
        raise click.UsageError("--dryrun and --commit can't be used together")
    local_env = _local_env(ctx, project)
    if local_cloudmap:
        # relative to where it's run, not the project
        local_cloudmap = os.path.abspath(os.path.expanduser(local_cloudmap))
    # get the host first so we know branch to use in the cloud map repository
    host = CloudMap.get_host(
        local_env, host_name, namespace or "", clone_root or "", visibility, repository
    )
    cloud_map = CloudMap.from_name(
        local_env,
        cloudmap_name,
        clone_root,
        host.host_branch,
        skip_analysis or analyze in ("no", "metadata"),
        commit,
        dryrun=dryrun,
    )
    ctx.call_on_close(cloud_map.close)
    if local_cloudmap:
        # saved where the import compares forks
        cloud_map.directory.local_cloudmap = local_cloudmap
    host.dryrun = dryrun
    if mode == "export" and local_cloudmap is not None:
        # an export has no import to compare forks after
        path = local_cloudmap or cloud_map.directory.local_cloudmap
        if not path:
            raise click.UsageError(
                "--local-cloudmap needs a PATH: no local_cloudmap is configured"
            )
        if dryrun:
            click.echo(f"dry run: would have saved local clones to {path}")
        else:
            cloud_map.directory.save_local_repositories(path)
            click.echo(f"saved local clones to {path}")
    if mode == "sync":
        cloud_map.check_sync()
    changed = cloud_map.from_host(host) if mode != "export" else False
    if mode != "import":
        cloud_map.to_host(host, changed, force, mode == "sync")


def _host_command(
    mode: Literal["import", "export", "sync"], short_help: str
) -> Callable[[Callable[..., None]], click.Command]:
    """Declare ``cloudmap import``, ``export`` or ``sync``, which share their options."""

    def declare(f: Callable[..., None]) -> click.Command:
        f = _local_cloudmap_option(f)
        f = _commit_option(f)
        if mode != "import":
            f = click.option(
                "--dryrun",
                default=False,
                is_flag=True,
                help="Log the changes instead of making them. A dry run creates, "
                "updates and pushes nothing on the repository host. It doesn't save, "
                "commit, merge or check out the cloud map or the local clones. It "
                "still clones missing repositories and fetches from the host into "
                "local clones, adding a remote for the host. Can't be used with --commit.",
            )(f)
            f = click.option(
                "--force",
                default=False,
                is_flag=True,
                help="Push a local clone that is behind or has diverged from the "
                "host's default branch. Unfurl first merges the host's branch into "
                "the clone with the 'ours' strategy, so the host gets the clone's "
                "files and keeps its own history. Without --force, Unfurl pushes a "
                "clone only when the push fast-forwards the host's branch. This "
                "applies to GitLab and GitHub hosts, not the local host.",
            )(f)
        f = _analyze_options(f)
        f = _clone_root_option(f)
        f = _host_options(f)
        f = _cloudmap_options(f)
        f = click.argument("host_name", metavar="HOST")(f)
        return cloudmap.command(mode, short_help=short_help)(click.pass_context(f))

    return declare


@_host_command("import", "Update the cloud map from a repository host.")
def cloudmap_import(ctx: Context, host_name: str, **options) -> None:
    """Update the cloud map with the repositories on HOST ("local", name, or url)."""
    _sync_with_host(ctx, "import", host_name, force=False, dryrun=False, **options)


@_host_command("export", "Update a repository host from the cloud map.")
def cloudmap_export(ctx: Context, host_name: str, **options) -> None:
    """Update HOST ("local", name, or url) with the local repositories recorded in the cloud map."""
    _sync_with_host(ctx, "export", host_name, **options)


@_host_command("sync", "Sync repositories with a host.")
def cloudmap_sync(ctx: Context, host_name: str, **options) -> None:
    """Sync (import then export) repositories in a cloud map with HOST ("local", name, or url)."""
    _sync_with_host(ctx, "sync", host_name, **options)


@cloudmap.command("analyze", short_help="Add records for URLs to the cloud map.")
@click.pass_context
@click.argument("urls", nargs=-1, metavar="[URL...]")
@_cloudmap_options
@_clone_root_option
@_analyze_options_with_local
@_commit_option
@_local_cloudmap_option
@_selection_options
def cloudmap_analyze(
    ctx: Context,
    urls: Tuple[str, ...],
    cloudmap_name: str,
    project: Optional[str],
    clone_root: Optional[str],
    analyze: Literal["yes", "no", "save-only", "default", "metadata", "local"],
    skip_analysis: bool,
    commit: bool,
    local_cloudmap: Optional[str],
    kind: Optional[str],
    types: Tuple[str, ...],
    filters: Tuple[str, ...],
    exists: Tuple[str, ...],
    any_terms: Tuple[str, ...],
    text: str,
    key: str,
) -> None:
    """Add a record for each URL to the cloud map.

    With --analyze yes, a URL already there is analyzed again. To select
    existing records to analyze use the "cloudmap search" options.
    """
    selecting = bool(kind or types or filters or exists or any_terms or text or key)
    if not urls and not selecting:
        raise click.UsageError("give URLs, or options that select records")
    local_env = _local_env(ctx, project)
    if local_cloudmap:
        local_cloudmap = os.path.abspath(os.path.expanduser(local_cloudmap))
    cloud_map = CloudMap.from_name(
        local_env,
        cloudmap_name,
        clone_root,
        "",
        skip_analysis or analyze in ("no", "metadata"),
        commit,
        # adding records can go straight to a cloudmap server
        use_server=True,
    )
    ctx.call_on_close(cloud_map.close)
    if local_cloudmap:
        cloud_map.directory.local_cloudmap = local_cloudmap
    # what a selection selects is already there: analyze it again unless told otherwise
    selected_mode = "yes" if analyze == "default" else analyze
    targets = [(url, analyze) for url in urls]
    if selecting:
        selected = _selected_urls(
            cloud_map, kind, types, filters, exists, any_terms, text, key
        )
        targets += [(url, selected_mode) for url in selected]
        if not targets:
            click.echo("No records match.")
            return
    added = []
    failed = []
    for url, mode in targets:
        r = cloud_map.analyze_url(url, mode)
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


def _selected_urls(
    cloud_map: CloudMap,
    kind: Optional[str],
    types: Tuple[str, ...],
    filters: Tuple[str, ...],
    exists: Tuple[str, ...],
    any_terms: Tuple[str, ...],
    text: str,
    key: str,
) -> Tuple[str, ...]:
    """The keys of the records the selection options select, except types,
    whose keys are names, not URLs."""
    from .proxy import CloudMapProxyError

    try:
        found = cloud_map.directory.store.search(
            kind or "", types, filters, exists, any=any_terms, text=text, key=key
        )
        return tuple(
            record.key for record in found if section_of(record) != "types"
        )
    except ValueError as e:
        raise click.UsageError(str(e))
    except CloudMapProxyError as e:
        raise click.ClickException(str(e))


@cloudmap.command("commit", short_help="Commit records an earlier run left pending.")
@click.pass_context
@_cloudmap_options
@_clone_root_option
def cloudmap_commit(
    ctx: Context, cloudmap_name: str, project: Optional[str], clone_root: Optional[str]
) -> None:
    """Commit the records an earlier run left staged on a cloud map server."""
    cloud_map = CloudMap.from_name(
        _local_env(ctx, project),
        cloudmap_name,
        clone_root,
        "",
        True,
        True,
        use_server=True,
    )
    ctx.call_on_close(cloud_map.close)
    if cloud_map.flush("Commit pending cloudmap records"):
        click.echo("committed pending records")
    else:
        click.echo("nothing to commit")


@cloudmap.command("graph", short_help="Print a graph of the cloud map's records.")
@click.pass_context
@click.argument("url", required=False, default="", metavar="[URL]")
@_cloudmap_options
@_clone_root_option
@click.option(
    "--output",
    type=click.Choice(["text", "json"]),
    default="text",
    help="Format of the output (default: text)",
)
def cloudmap_graph(
    ctx: Context,
    url: str,
    cloudmap_name: str,
    project: Optional[str],
    clone_root: Optional[str],
    output: str,
) -> None:
    """Print a graph of the cloud map's records starting from URL (or all if omitted)."""
    cloud_map = CloudMap.from_name(
        _local_env(ctx, project),
        cloudmap_name,
        clone_root,
        "",
        True,
        False,
        use_server=True,
    )
    ctx.call_on_close(cloud_map.close)
    from ..reporting import cloudmap_graph_console, cloudmap_graph_json

    if output == "json":
        click.echo(
            json.dumps(cloudmap_graph_json(cloud_map.directory.store, url), indent=2)
        )
    else:
        cloudmap_graph_console(cloud_map.directory.store, url)


@cloudmap.command("gc", short_help="Remove dependent records nothing keeps any more.")
@click.pass_context
@_cloudmap_options
@_clone_root_option
@_commit_option
@click.option(
    "--dryrun",
    default=False,
    is_flag=True,
    help="List the records it would remove and change nothing.",
)
def cloudmap_gc(
    ctx: Context,
    cloudmap_name: str,
    project: Optional[str],
    clone_root: Optional[str],
    commit: bool,
    dryrun: bool,
) -> None:
    """Remove the records marked dependent that nothing keeps any more."""
    _cloudmap_gc(_local_env(ctx, project), cloudmap_name, clone_root, commit, dryrun)


@cloudmap.command(short_help="Search a cloud map's records.")
@click.pass_context
@_cloudmap_options
@click.option(
    "--path",
    default="",
    metavar="FILE",
    help="The cloud map's file, in its repository or on its server, instead of "
    "the configured one.",
)
@_selection_options
@click.option(
    "--limit",
    type=click.IntRange(min=1),
    help="Print at most this many records.",
)
@click.option(
    "--output",
    type=click.Choice(["text", "json", "yaml"]),
    default="text",
    help="text: each record found and what it references, as ``unfurl cloudmap "
    "graph`` prints it; json or yaml: the records found, as a cloud map "
    "document. (Default: text)",
)
def search(
    ctx: Context,
    cloudmap_name: str,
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
):
    """Print the records in a cloud map that match every option given.

    A cloud map configured with a server is searched there.
    """
    from .db import CloudMapDB
    from .proxy import CloudMapProxyError

    local_env = _local_env(ctx, project)
    cloud_map = CloudMap.from_name(
        local_env, cloudmap_name, None, "", True, False, use_server=True, path=path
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


def validate_cloudmap(path: str, local_env: Optional[LocalEnv]) -> None:
    """Load the cloudmap at ``path`` as Unfurl would, with the ``backend`` of
    the cloudmap configured for it in ``local_env``'s project, if there is one,
    and its git-sync database in a temporary directory (ignoring ``db_dir``),
    so nothing is left beside it."""
    from ..logs import getLogger
    from .db import CloudMapDB
    from .gitsync_db import Backend, GitSyncCloudMapDB, open_cloudmap_db

    if not path.endswith(".md"):
        CloudMapDB(path)  # validates the document against the schema
    project_root = (
        local_env.project.projectRoot if local_env and local_env.project else None
    )
    backend: Backend = "git-sync"
    configured = CloudMap._configured_for(local_env, path) if local_env else None
    if configured:
        backend = _backend(*configured)
    with tempfile.TemporaryDirectory() as db_dir:
        db = open_cloudmap_db(
            os.path.abspath(path),
            project_root,
            getLogger("unfurl"),
            db_dir=db_dir,
            backend=backend,
        )
        if isinstance(db, GitSyncCloudMapDB) and db.invalid:
            raise UnfurlValidationError(f"git-sync rejected records in {path}")


def is_literate_cloudmap(path: str) -> bool:
    """Whether ``path`` is a markdown cloudmap: front matter, opening the
    file, naming it one."""
    if not path.endswith(".md") or not os.path.isfile(path):
        return False
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        lines = f.read(4096).splitlines()
    if not lines or lines[0] != "---":
        return False
    for line in lines[1:]:
        if line in ("---", "..."):
            return False
        if re.match(r"literate-yaml:\s*cloudmap@", line):
            return True
    return False
