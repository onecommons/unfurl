# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""
Pydantic models used as APIFlask input/output schemas for the unfurl server API.

These are used with @app.input() and @app.output() decorators to provide
request validation and OpenAPI spec generation.
"""

from typing import Any, Dict, List, Optional, Union
from typing_extensions import Literal, TypedDict

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_serializer,
    model_validator,
)

from ..graphql import (
    ApplicationBlueprint as ApplicationBlueprintType,
    Deployment as DeploymentType,
    DeploymentEnvironment as DeploymentEnvironmentType,
    DeploymentPath as DeploymentPathType,
    DeploymentTemplate as DeploymentTemplateType,
    ResourceTemplate as ResourceTemplateType,
    ResourceType as ResourceTypeType,
)
from ..util import JsonValue, find_schema_errors, load_cloudmap_schema
from ..tosca_plugins.cloudmap_defs import UpstreamRefsDict


# ---------------------------------------------------------------------------
# CloudMap graph TypedDicts (also used by unfurl.reporting)
# ---------------------------------------------------------------------------


class TypeRefJson(TypedDict, total=False):
    """A type reference in the graph, used in relationship lists."""

    type: str
    constraints: Dict[str, Any]
    label: str


class RecordRef(TypedDict, total=False):
    """A reference to a record in the graph, used in relationship lists.
    Under ``upstream_refs``, ``label`` summarizes how the repository's refs
    compare with the upstream's, and ``refs`` is its ``upstream_refs`` entry."""

    url: str
    kind: str
    missing: bool
    type_refs: List[TypeRefJson]
    label: str
    refs: UpstreamRefsDict


RelEntry = Union[RecordRef, TypeRefJson, str]


class GraphNodeJson(TypedDict, total=False):
    """A node in the JSON graph representation."""

    kind: str
    url: str
    rels: Dict[str, List[RelEntry]]


class GraphJson(TypedDict, total=False):
    """Top-level JSON graph structure.

    In section mode (full graph), ``sections`` maps section names to dicts of
    url → GraphNodeJson.  In single-record mode, ``roots`` lists the queried
    record refs and all encountered records are stored in ``sections``.
    """

    sections: Dict[str, Dict[str, GraphNodeJson]]
    roots: List[RecordRef]
    error: str


class CloudMapResponse(BaseModel):
    """Pydantic wrapper for :class:`GraphJson`, used by ``@app.output``."""

    model_config = ConfigDict(extra="allow")

    sections: Optional[Dict[str, Dict[str, GraphNodeJson]]] = Field(
        default=None, description="Map of section name → {url → GraphNodeJson}"
    )
    roots: Optional[List[RecordRef]] = Field(
        default=None, description="List of root record references (single-record mode)"
    )
    error: Optional[str] = Field(
        default=None, description="Error message when the record is not found"
    )
    truncated: Optional[bool] = Field(
        default=None,
        description=(
            "True when ``limit`` cut the walk short: a reference past the cut "
            "has no ``kind`` and no ``missing``, and no node. Only the Rust "
            "server sets it."
        ),
    )

    @model_serializer(mode="wrap")
    def _exclude_none(self, handler):
        return {k: v for k, v in handler(self).items() if v is not None}


# ---------------------------------------------------------------------------
# Query parameter schemas
# ---------------------------------------------------------------------------


class ProjectAuthQuery(BaseModel):
    """Common auth query parameter shared by all endpoints."""

    model_config = ConfigDict(
        extra="allow"
    )  # pass unknown query params through to request.args

    auth_project: Optional[str] = Field(
        default=None, description="Project ID for authorization and cache key scoping"
    )


class ProjectQuery(ProjectAuthQuery):
    latest_commit: Optional[str] = Field(
        default=None, description="Commit hash used to validate the cache entry"
    )
    branch: Optional[str] = Field(default=None, description="Git branch name")


class PostCloudmapQuery(ProjectAuthQuery):
    """Query parameters for ``POST /cloudmap``."""

    submit: bool = Field(
        default=False,
        description=(
            "Write the records where a read of the project naming no branch "
            "reads them. Where that read combines the default cloudmaps and "
            "the project's overlay branch, records whose keys, and the keys "
            "their ``versions`` alias, are locations in the project's "
            "namespace on the cloud server go to the submissions cloudmap's "
            "main, in place or in ``accepted_from/<project>/``, and the rest "
            "to the project's overlay branch, under "
            "``submitted_by/<project>/``. A body naming a ``branch`` is "
            "refused. Elsewhere it's an ordinary write to the project's cloudmap, "
            "logged, to ``cloudmap.yaml`` where it names no file and the "
            "project has no cloudmap file."
        ),
    )


class CloudMapAnalyzeQuery(ProjectAuthQuery):
    """Query parameters for ``POST /cloudmap/analyze``."""

    submit: bool = Field(
        default=False,
        description=(
            "Analyze against what a read of the project naming no branch reads, "
            "and save the records it makes as ``POST /cloudmap?submit=true`` "
            "does; a body naming a ``branch`` is refused. Without it, the "
            "project's own cloudmap is read and written, on the body's "
            "``branch``, else its default one."
        ),
    )


class ExportBaseQuery(ProjectQuery):
    """Shared query parameters for /export and /types."""

    project_branch: Optional[str] = Field(
        default=None,
        description=(
            "The project's branch, when the ensemble is on its own branch. "
            "``branch`` and ``latest_commit`` are then the ensemble's."
        ),
    )
    queueid: Optional[int] = Field(
        default=None,
        description="Setting this enables asynchronous writes",
    )
    pretty: bool = Field(default=False, description="Pretty-print the JSON response")
    username: Optional[str] = Field(
        default=None,
        description="Git username (alternative to X-Git-Credentials header)",
    )
    visibility: Optional[Literal["public", "private"]] = Field(
        default=None, description="Repository visibility"
    )


class ExportQuery(ExportBaseQuery):
    """Query parameters for /export."""

    format: Literal["deployment", "blueprint", "environments"] = Field(
        default="deployment", description="Export format"
    )
    deployment_path: Optional[str] = Field(
        default=None, description="Path to the deployment within the project"
    )
    environment: Optional[str] = Field(
        default=None, description="Environment name (used with 'environments' format)"
    )
    include_all_deployments: Optional[Literal["true", "1", ""]] = Field(
        default="",
        description="Include all deployment exports embedded in the response",
    )
    stale: Optional[Literal["ok", "never"]] = Field(
        default=None,
        description="Return any cache hit without checking if it's out of date.",
    )


class TypesQuery(ExportBaseQuery):
    """Query parameters for /types."""

    file: Optional[str] = Field(
        default="", description="Filename used as template context"
    )
    cloudmap: Optional[str] = Field(
        default=None,
        description="CloudMap project ID to merge types from, e.g. 'onecommons/cloudmap'",
    )


CloudMapKind = Literal[
    "repositories", "artifacts", "services", "instantiations", "components", "types"
]


class CloudMapBaseQuery(ProjectQuery):
    """Query parameters shared by the cloudmap read endpoints.

    ``cloudmap_path`` mirrors the POST ``/cloudmap`` body field of the same name, so a
    cloudmap kept somewhere other than ``cloudmap.yaml`` can be read back through the
    same path it was written to.
    """

    cloudmap_path: Optional[str] = Field(
        default=None,
        description=(
            "Path of the cloudmap file inside the repo. Without it, the Python "
            "server reads the project's cloudmap file, ``cloudmap.yaml`` by "
            "default, and the Rust server every cloudmap file in the worktree."
        ),
    )


class CloudMapQuery(CloudMapBaseQuery):
    """Query parameters for the ``/cloudmap/graph`` endpoint."""

    url: Optional[str] = Field(
        default=None,
        description="Optional artifact or instantiation URL to filter the graph to",
    )
    depth: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "With ``url``, keep only the records within this many hops of the "
            "roots; without it the walk has no depth bound. The Python server "
            "ignores it and returns the whole walk."
        ),
    )
    limit: Optional[int] = Field(
        default=None,
        ge=1,
        le=10000,
        description=(
            "With ``url``, the most records past the roots, 1000 by default. A "
            "walk it cuts short sets ``truncated``. The Python server ignores "
            "it and returns the whole walk."
        ),
    )


class CloudMapSelectionQuery(CloudMapBaseQuery):
    """Record-selection parameters shared by the ``/cloudmap`` and
    ``/cloudmap/facets`` endpoints.
    """

    kind: Optional[CloudMapKind] = Field(
        default=None,
        description=(
            "Top-level CloudMap section to select records from; if "
            "omitted every section is considered."
        ),
    )
    type: Optional[List[str]] = Field(
        default=None,
        description=(
            "Fully-qualified type name; select only records whose "
            "``type`` declares this type or a type that (transitively) "
            "``extends`` it, per the ``types`` section of the CloudMap. "
            "Repeatable: unlike ``filter``, a record declaring any one of "
            "the types, or a subtype of one, is selected."
        ),
    )
    filter: Optional[List[str]] = Field(
        default=None,
        description=(
            "Filter on the contents of each record: a JSON Pointer path "
            "(RFC 6901) with an optional operator and value. Repeatable: "
            "(they AND together),\n"
            "\n"
            # fenced as `text` so that rustdoc doesn't take the block for a
            # Rust doctest when this lands in the generated unfurl_types
            "```text\n"
            "/metadata/topics=library                       equals, or array-contains\n"
            '/metadata/topics=["documentation","library"]   exact array match\n'
            "/metadata/topics!=library                      the opposite of =\n"
            "/metadata/homepage_url^=https://unfurl.cloud/  prefix (strings only)\n"
            "/metadata/discovery                            the path exists\n"
            "!/metadata/discovery                           the path doesn't exist\n"
            "/type<:tosca.nodes.Compute                     the type or a subtype\n"
            "/dependencies/implementation_requirements:>X   the type or a supertype\n"
            "$key^=git://example.com/                       the record's key\n"
            "/upstream_refs/*/branches/*/status=ahead       any member or element\n"
            "/upstream_refs/git:~1~1unfurl.cloud~1*         members whose key starts so\n"
            "```\n"
            "\n"
            "``=`` matches when the value at the path equals the value or "
            "is an array containing it; an array literal is an exact match "
            "instead -- same elements, same order -- and an object literal "
            "is rejected. ``!=`` matches exactly the records ``=`` doesn't, "
            "those without the path included. ``^=`` needs a string at the "
            "path, or a string element of an array there, that starts with "
            "the value; a number never matches a prefix. A path with no "
            "operator at all matches when the path resolves, counting a "
            "``null`` or an empty array or object as present. A ``!`` "
            "before a term negates it: ``!/private=true`` is "
            "``/private!=true``, and ``!/metadata/discovery`` matches when the "
            "path doesn't resolve.\n"
            "\n"
            "``<:`` and ``:>`` test values that are type names, against the "
            "``extends`` lists of the ``types`` section: ``<:`` matches when a "
            "value at the path is the type or one of its subtypes, ``:>`` "
            "when it's the type or one of its supertypes. The value is a type "
            'name, or a JSON array of them meaning any (``:>["A","B"]``). The '
            "values at the path are a string itself, an array's elements and "
            "an object's keys; anything else never matches. A type without "
            "a record is only itself.\n"
            "\n"
            "The path ``$key`` is the record's key, not a value in it: "
            "``=``, ``!=`` and ``^=`` compare its value, always read as text, "
            "with the record's key and the keys of its versions. A record "
            "matches when any of them does, and ``!=`` or a ``!`` matches when "
            "none does. ``$key`` takes no other operator; ``/$key`` is a member "
            "named ``$key``.\n"
            "\n"
            "A path segment ``*`` steps into every member of an object and "
            "every element of an array, and a segment ``<prefix>*`` into every "
            "member of an object whose key starts with the prefix, after "
            "``~1`` and ``~0`` are unescaped. The term matches when it matches "
            "at any value the path reaches; a ``!`` or ``!=`` matches when it "
            "matches at none. A ``*`` anywhere else in a segment is an error, "
            "as is a path with a ``*`` and an array value, ``<:`` or ``:>``. "
            'In a quoted path, ``*`` is part of a key: ``"/tags/*"=x``.\n'
            "\n"
            "A bare path runs to the first ``=``, ``<:`` or ``:>``. A path or a value in double "
            "quotes is a JSON string, with JSON's escapes, so it can hold "
            '``=``, ``,``, ``!``, ``^`` and ``:``: ``"/metadata/a=b"=x``. No path '
            'segment but a ``<prefix>*`` can hold a ``"`` or a ``\\``. Values are '
            "read as JSON: "
            "``true``, ``false``, "
            "``null`` and numbers keep their type, a value starting with "
            '``[`` is an array (``["a","b"]``, not ``[a,b]``), a quoted '
            'value is always a string (``="42"``), and anything else is a '
            "string. Combines "
            "with the other selection parameters: a record has to match all "
            "of them."
        ),
    )
    any: Optional[List[str]] = Field(
        default=None,
        description=(
            "Comma-separated ``filter`` terms, of which a record has to "
            "match at least one: ``/metadata/topics=db,!/metadata/topics``. "
            "Repeatable: every ``any`` has to match, and they combine with "
            "the other selection parameters. A comma ends a term except "
            "inside a quoted path or value or an array literal, so quote a "
            'value that holds one: ``/metadata/title="a, b"``.'
        ),
    )
    text: Optional[str] = Field(
        default=None,
        description=(
            "Select only records that contain this text, ignoring the case "
            "of ASCII letters, in their key, a string value, or an object "
            "key with a character outside ``[A-Za-z0-9_]`` (a URL or a "
            "qualified type name, not a field name) other than their own "
            "``type``'s. Numbers and booleans aren't searched, and a match "
            "lies within one key or value. The text needs 3 letters or "
            "digits in a row, no line break, and at most 256 characters; "
            "otherwise the request is a 400. Combines with the other "
            "selection parameters."
        ),
    )
    exists: Optional[List[str]] = Field(
        default=None,
        description=(
            "A JSON Pointer path (RFC 6901) that has to exist in the record, "
            "like a ``filter`` with no operator but read whole, so a key may "
            "contain ``=``: ``/metadata/discovery/sources/pkg:oci~1x?a=b``. "
            "A ``*`` segment and a ``<prefix>*`` segment are wildcards, as in "
            "a ``filter``; use a ``filter`` with a quoted path for a key with "
            "a ``*``. Repeatable; combines with the other selection parameters."
        ),
    )

    @field_validator("type", "filter", "any", "exists", mode="before")
    @classmethod
    def _coerce_single_filter(cls, value: object) -> object:
        # APIFlask's pydantic adapter binds query params via
        # ``request.args.to_dict()``, which yields a single *string* for
        # a repeated key -- rejected by ``List[str]`` before the handler
        # runs. Accept it here so validation passes; the handlers read
        # the real, repeatable values via ``request.args.getlist``.
        if isinstance(value, str):
            return [value]
        return value


class CloudMapDocQuery(CloudMapSelectionQuery):
    """Query parameters for /cloudmap (raw document) endpoint."""

    key: Optional[str] = Field(
        default=None,
        description=(
            "Record key (URL). The records at it or with a version at it: "
            "with ``kind``, in that section, or a 404; without, in every "
            "section."
        ),
    )
    follow: int = Field(
        default=0,
        description=(
            "If > 0, walk the CloudMap graph outward from every record "
            "the query selected and return what it reaches under "
            "``followed``. Records already in the result are never repeated under "
            "``followed``, and the value caps how many are returned. "
            "Follow doesn't know about paging; a record reachable from two pages appears on "
            "both unless ``exclude`` rules it out."
        ),
    )
    rels: Optional[str] = Field(
        default=None,
        description=(
            "With ``follow``, the paths the walk takes from the records the "
            "query selected, comma-separated like ``select``. A path names "
            "a relationship per hop, separated by ``/`` (e.g. "
            "``source/repository``), and ends at its last hop; a bare "
            "relationship is one hop. A relationship is a record field that "
            "names other records in the CloudMap schema, such as ``source`` "
            "or ``dependencies``, or the synthesized key ``repository`` to "
            "follow an artifact's own repository. A type named under one "
            "without a url is looked up in ``types``. The walk returns "
            "every record a path reaches except those the query selected, "
            "those in ``exclude`` and those ``since_version`` leaves out, "
            "which it still walks through. Any other name, more than 4 hops "
            "in a path or more than 8 paths is a 400. Without it, "
            "``follow`` takes every relationship as far as its limit allows."
        ),
    )
    conflicts: bool = Field(
        default=False,
        description=(
            "Also return the working tree's side of any record the "
            "query selected that the database and the file disagree "
            "about, under ``conflicts``. Off by default, so an "
            "ordinary read sees one version of each record -- the "
            "database's, which is what a write acts on. Turn it on to "
            "see what a write carrying "
            "``unfurl.server.resolve: true`` would discard. Copies of a "
            "record held in two files or branches are under "
            "``conflicts`` whatever this says. Requires "
            "the rust git-sync backend."
        ),
    )
    since_version: Optional[int] = Field(
        default=None,
        description=(
            "When set, return only records whose "
            "``unfurl.server.version`` is greater than this value, "
            "including records deleted since then -- those come back "
            "carrying ``unfurl.server.deleted: true`` so a client "
            "catching up can drop them, which it could not otherwise "
            "learn (a deleted record simply stops being returned). "
            "Pass the ``version`` of the previous response. A value from "
            "before the branch's history was rewritten (a reset, rebase "
            "or force-push) answers 409 with the code ``RESET``: records "
            "may have left without tombstones, so drop what you hold, "
            "read again without ``since_version`` and resume from that "
            "response's ``version``. "
            "Requires the rust git-sync backend; ignored by the "
            "Python YAML fallback, which reports neither versions nor "
            "deletions."
        ),
    )
    exclude: Optional[str] = Field(
        default=None,
        description=(
            "Comma-separated list of record primary-key ids "
            "(``unfurl.server.id`` values) to exclude from the "
            "response. Used by clients with a warm cache to avoid "
            "re-receiving records they already hold during a "
            "``follow`` walk. Requires the rust git-sync backend; "
            "ignored by the Python YAML fallback."
        ),
    )
    select: Optional[str] = Field(
        default=None,
        description=(
            "Comma-separated list of JSON Pointer paths (RFC 6901, "
            "e.g. ``/type,/metadata/title``); when set, each record in "
            "the response (both elements of the pair) is reduced to "
            "only the selected properties, keeping their nested "
            "structure. Paths without a leading ``/`` get one "
            "prepended. The special entry ``$key`` adds the record's "
            "key to the reduced record under ``\"$key\"``. Paths that "
            "don't resolve are omitted."
        ),
    )
    limit: Optional[int] = Field(
        default=None,
        ge=1,
        description=(
            "Return about this many records, delivered under ``result`` "
            "with a ``next_page_token`` key alongside when more remain. "
            "Pass it back as "
            "``page_token`` to get the next one. ``next_page_token`` is absent on the last page, "
            "its presence says whether a walk is finished. "
            "Records are ordered by section then key, so a walk is stable "
            "across writes. A page never splits one ``(section, key)``: "
            "where several records share one, the page can exceed ``limit`` "
            "to take them all. "
            "Cannot be combined with ``key`` (which selects one key's records); "
            "``follow`` and ``exclude`` have no effect on a paged request, "
            "whose ``follow`` half is always empty. Combines with ``kind``, "
            "``type``, ``filter`` and ``select``, which all apply before the "
            "page is cut."
        ),
    )
    page_token: Optional[str] = Field(
        default=None,
        description=(
            "Opaque cursor from a previous paged response's "
            "``next_page_token``: resume after the record it names. Only "
            "meaningful together with ``limit``. A token stays valid when "
            "the record it names is deleted."
        ),
    )


class FacetsQuery(CloudMapSelectionQuery):
    """Query parameters for the ``/cloudmap/facets`` endpoint."""

    group_by: str = Field(
        description=(
            "JSON Pointer path (RFC 6901) to group the selected records "
            "by; a path without a leading ``/`` gets one prepended. The "
            "value found at the path becomes the group: each element of "
            "an array, each key of an object, or the scalar itself. A "
            "record without the path lands in no group (but still counts "
            "toward ``total``). The special path ``$kind`` groups by the "
            "section each record is in, spelled as ``kind`` spells it "
            "(``artifacts``, ``types``, ...)."
        ),
    )
    facet: Optional[List[str]] = Field(
        default=None,
        description=(
            "Repeatable: each occurrence adds one facet column, a "
            "value-to-count breakdown within every group. A "
            "comma-separated list of paths in a single occurrence "
            "composes one column keyed by the tuple of values, counting "
            "their per-record combinations -- pairing is per record, not "
            "per array element, so to correlate fields of the same "
            "array element, facet on their parent (the whole element "
            "becomes the value) rather than on the fields separately. A "
            "record missing any of a column's paths is absent from that "
            "column. A path can be ``$kind``, as in ``group_by``."
        ),
    )
    subtypes: bool = Field(
        default=True,
        description=(
            "When true (the default), a column whose path is exactly "
            "``type`` also counts each record under every ancestor of "
            "its declared types, per the ``types`` section's "
            "``extends`` graph -- so a base type's bucket includes its "
            "subtypes' records, mirroring what the ``type`` selection "
            "parameter would match. Buckets then overlap and do not sum "
            "to the record count. Pass false to count exact declared "
            "names only. Has no effect on other paths."
        ),
    )
    sample: Optional[int] = Field(
        default=None,
        ge=1,
        description=(
            "Also return, beside each count, the first this many records "
            "behind it, in ``/cloudmap``'s paging order: a group's under "
            "its ``sample``, a facet value's under ``samples``. Each is "
            "shaped as ``/cloudmap``'s ``result`` is and reduced by "
            "``select``. A record under several values is in each one's "
            "sample."
        ),
    )
    select: Optional[str] = Field(
        default=None,
        description=(
            "As ``/cloudmap``'s ``select``: comma-separated JSON Pointer "
            "paths, or ``$key``, that each sampled record is reduced to. "
            "Ignored without ``sample``."
        ),
    )
    missing: bool = Field(
        default=False,
        description=(
            "Count a record with no value at ``group_by`` or at a facet "
            "path -- the path doesn't resolve, or holds an empty array "
            "or object -- under the key ``$missing`` instead of leaving it "
            "out. A ``null`` is a value. In a composite column, a member "
            'without a value is ``"$missing"`` at its position.'
        ),
    )

    @field_validator("facet", mode="before")
    @classmethod
    def _coerce_single_facet(cls, value: object) -> object:
        # APIFlask's pydantic adapter binds query params via
        # ``request.args.to_dict()``, which yields a single *string* for
        # a repeated key -- rejected by ``List[str]`` before the handler
        # runs. Accept it here so validation passes; the handler reads
        # the real, repeatable values via ``request.args.getlist``.
        if isinstance(value, str):
            return [value]
        return value


class FacetsMeta(BaseModel):
    """Names the dimensions of a ``/cloudmap/facets`` result, echoing
    the request parameters that produced it in normalized form."""

    group_by: str = Field(
        description=(
            "Normalized JSON Pointer of the grouping path, or ``$kind`` "
            "-- what the keys of ``groups`` are values of."
        ),
    )
    facets: List[List[str]] = Field(
        default_factory=list,
        description=(
            "One entry per facet column, in request order: the "
            "normalized member paths (or ``$kind``) of that column. A "
            "simple facet is a one-element entry; a comma-composed facet "
            "lists each member. Empty when the request did not facet."
        ),
    )
    subtypes: bool = Field(
        default=False,
        description=(
            "True when subtype-closure rollup was actually applied: a "
            "``type`` column was present and ``subtypes`` was not "
            "disabled. Group and facet buckets then overlap up the type "
            "hierarchy instead of partitioning the records."
        ),
    )
    missing: bool = Field(
        default=False,
        description="The request's ``missing``.",
    )


class FacetGroup(BaseModel):
    """One group in a ``/cloudmap/facets`` response."""

    count: int = Field(
        ge=0,
        description=(
            "Number of distinct selected records whose ``group_by`` "
            "path yielded this group's key. Independent of any facet "
            "columns."
        ),
    )
    facets: Optional[List[Dict[str, int]]] = Field(
        default=None,
        description=(
            "Omitted when the request had no ``facet`` parameters. "
            "Aligned by index with ``meta.facets``: the i-th map is the "
            "i-th column's breakdown for this group, mapping facet "
            "value to distinct-record count -- present for every "
            "requested column, even when empty. Composite-column keys "
            "are the canonical JSON array of the member values in path "
            "order. Counts need not sum to ``count``: a record carrying "
            "several values is counted under each, and a record with "
            "none contributes to ``count`` only."
        ),
    )
    sample: Optional["CloudMapDocument"] = Field(
        default=None,
        description=(
            "Present with ``sample``: the group's first records, shaped "
            "as ``/cloudmap``'s ``result``."
        ),
    )
    samples: Optional[List[Dict[str, "CloudMapDocument"]]] = Field(
        default=None,
        description=(
            "Present with ``sample`` and ``facet``. Aligned by index with "
            "``facets``: the i-th map takes each of the i-th column's "
            "values to its first records, shaped as ``/cloudmap``'s "
            "``result``."
        ),
    )


class EventsQuery(ProjectAuthQuery):
    """Query parameters for ``GET /events``."""

    watch: List[str] = Field(
        default_factory=list,
        description=(
            "One ``{branch}:{latest_commit}:{queueid}`` per queued write "
            "to report on, repeated rather than comma-joined because a "
            "branch name may contain a comma. Up to 32, each naming a "
            "distinct ``(branch, commit)``."
        ),
    )

    @field_validator("watch", mode="before")
    @classmethod
    def _coerce_single_watch(cls, value: object) -> object:
        # APIFlask's pydantic adapter binds query params via
        # ``request.args.to_dict()``, which yields a single *string* for
        # a repeated key -- rejected by ``List[str]`` before the handler
        # runs. Accept it here so validation passes; the handlers read
        # the real, repeatable values via ``request.args.getlist``.
        if isinstance(value, str):
            return [value]
        return value


class QueuedWriteEvent(BaseModel):
    """One ``data:`` frame of ``GET /events``.

    Not the response body: the body is a stream of these, which OpenAPI
    3.0 has no way to express. The fields present depend on ``status``.
    """

    model_config = ConfigDict(extra="allow")

    status: str = Field(
        description=(
            "``ok`` -- the batch holding this write committed; "
            "``discarded`` -- it was rejected and the write is gone; "
            "``superseded`` -- more writes were queued against the same "
            "base commit after this one and nothing has committed, so "
            "re-read before writing again; "
            "``moved`` -- the branch has moved off the commit watched, "
            "for a client with nothing queued. Reports movement, not "
            "truth: the head is recorded by any write the server commits "
            "and by a ``/populate_cache?sethead=1`` call, so a push that "
            "reached neither leaves it stale and a client that treats this "
            "as the definition of the branch head will be wrong in the case "
            "it most wants to be right; "
            "``pushed`` -- for a branch watch on a cloudmap commit the rust "
            "server made, its push, in the background after the write, "
            "reached the remote, merged if the remote had moved on, with "
            "``new_commit`` the branch's head; "
            "``conflicted`` -- as ``pushed``, but the remote had changed a "
            "record this commit wrote, too: the merge has the remote's "
            "value, and this commit's went to the new branch ``to_branch`` "
            "there, to merge, so re-read. Without ``to_branch``, the branch "
            "isn't there (yet), or the value is held on the server as a "
            "pending edit in conflict: re-read the conflicts; "
            "``diverted`` -- the remote's branch had moved on and conflicts, "
            "or rejected it: it was pushed to the new branch ``to_branch`` "
            "there, to merge, and the branch reset to the remote, so its "
            "records are gone from the view until then; "
            "``refused`` -- the remote rejected that new branch too: it was "
            "kept on the server's local branch ``to_branch``, with the "
            "remote's reason in ``message``. Until its push "
            "is tried, such a watch reports nothing; "
            "``done`` -- terminal, the client should close the stream.\n\n"
            "No frame should advance a stored commit unless the client "
            "also refetched the content. ``superseded`` and ``moved`` "
            "both say the view is stale and neither settles a write: "
            "taking the commit without re-reading leaves a current "
            "pointer over stale content, which is the one state that "
            "lets a later write pass the ``latest_commit`` check while "
            "carrying values composed before the writes it missed."
        )
    )
    branch: Optional[str] = None
    latest_commit: Optional[str] = Field(
        default=None, description="Base commit the watch named."
    )
    new_commit: Optional[str] = Field(
        default=None, description="Commit the batch produced (``ok``)."
    )
    queueid: Optional[int] = Field(
        default=None, description="The caller's own queueid, as watched."
    )
    observed: Optional[int] = Field(
        default=None,
        description=(
            "Counter's value (``superseded``). Counters are per base "
            "commit, so this is comparable only with a queueid issued "
            "against the same one -- against any other it is an "
            "unrelated number. Not greater than the queueid held means "
            "the caller's own write moved it."
        ),
    )
    batch_queueid: Optional[int] = Field(
        default=None, description="The failed batch's last queueid."
    )
    conflicts_branch: Optional[str] = Field(
        default=None,
        description=(
            "For a ``diverted`` or ``refused`` commit whose push had merged "
            "the remote, which had changed a record it wrote too: the "
            "branch there holding the commit's value of each such record."
        ),
    )
    to_branch: Optional[str] = Field(
        default=None,
        description=(
            "Where a commit went instead (``refused``, ``diverted``), or "
            "its records the remote also changed (``conflicted``)."
        ),
    )
    code: Optional[str] = None
    message: Optional[str] = None
    error: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "The backend's own error for a ``discarded`` write, including "
            "``details`` (a traceback), ``rolled_back``, and which "
            "request of the batch failed. Absent when it is not recorded."
        ),
    )


class QueueStateQuery(ProjectAuthQuery):
    """Query parameters for ``GET /queue_state``."""

    branch: str = Field(description="Branch whose write queue is reported.")


class QueueStateEntry(BaseModel):
    """One base commit's position in the write queue."""

    model_config = ConfigDict(extra="allow")

    queueid: int = Field(
        description="Highest queueid issued against this base commit."
    )
    new_commit: Optional[str] = Field(
        default=None,
        description=(
            "Commit a batch produced against this one, when it has "
            "committed. Absent while writes are still queued."
        ),
    )
    status: Optional[str] = Field(
        default=None,
        description='``"discarded"`` when the batch here was rejected.',
    )
    backend_status: Optional[int] = Field(
        default=None,
        description="Backend HTTP status that discarded the batch.",
    )


class QueueStateResult(BaseModel):
    """Response body for ``GET /queue_state``."""

    branch: str
    commits: Dict[str, QueueStateEntry] = Field(
        description=(
            "Every base commit with a live queue entry on this branch, "
            "keyed by commit hash. Empty when nothing is queued -- which "
            "is always so when no write queue is configured."
        )
    )


class FacetsResult(BaseModel):
    """Response body for ``GET /cloudmap/facets``."""

    meta: FacetsMeta
    total: int = Field(
        ge=0,
        description=(
            "Distinct records matched by the selection parameters, "
            "whether or not they produced a group value. The "
            "denominator for the counts in ``groups``, which may "
            "overlap and need not sum to it."
        ),
    )
    groups: Dict[str, FacetGroup] = Field(
        description=(
            "One entry per distinct group value: array elements, object "
            "keys, or the scalar itself at the ``group_by`` path. Keys "
            "are strings; a non-string value appears as its canonical "
            "JSON text (minified, object keys sorted), so structured "
            "keys parse back to JSON. Empty when no selected record has "
            "the path."
        ),
    )


# ---------------------------------------------------------------------------
# CloudMap document response — references docs/cloudmap-schema.json
# ---------------------------------------------------------------------------


_CLOUDMAP_REQUEST_ENVELOPE_KEYS = frozenset([
    "branch",
    "latest_commit",
    "cloudmap_path",
    "commit",
    "username",
    "private_token",
    "password",
    "commit_msg",
    "atomic",
])


class CloudMapDocument(BaseModel):
    """Pydantic stub for a CloudMap document, used as the **response
    element** for GET ``/cloudmap`` and as the **request body** for
    POST ``/cloudmap``.

    The model has no declared fields — they are replaced wholesale by
    :func:`hoist_cloudmap_definitions` (registered as a
    ``@app.spec_processor``) with the contents of
    ``unfurl/cloudmap/cloudmap-schema.json``.
    """
    # The model has no declared fields — APIFlask emits an empty stub
    # in the OpenAPI spec, which is then replaced wholesale by
    # :func:`hoist_cloudmap_definitions` (registered as a
    # ``@app.spec_processor``) with the contents of
    # ``unfurl/cloudmap/cloudmap-schema.json``. Doing the substitution at spec-build
    # time avoids Pydantic v2's internal ``$defs`` ref-counting
    # machinery.

    # Runtime validation is wired through ``__validate_cloudmap_schema``
    # below: every request body that arrives via ``@app.input()`` is
    # checked against the canonical ``unfurl/cloudmap/cloudmap-schema.json`` (after
    # stripping known envelope keys like ``latest_commit`` /
    # ``cloudmap_path``). Violations surface as a Pydantic
    # ``ValidationError``, which APIFlask returns as a 422.

    model_config = ConfigDict(extra="allow")

    @model_validator(mode="after")
    def __validate_cloudmap_schema(self):
        # Build the dict to validate by stripping envelope keys (they
        # belong to the request, not the cloudmap document).
        payload: Dict[str, Any] = {}
        # `model_dump` includes extras when extra="allow".
        for k, v in self.model_dump().items():
            if k in _CLOUDMAP_REQUEST_ENVELOPE_KEYS:
                continue
            payload[k] = v
        # An empty payload (envelope only) is trivially valid.
        if not payload:
            return self
        # apiVersion + kind are required by the schema. POST callers
        # commonly omit them — supply defaults so they don't have to.
        payload.setdefault("apiVersion", "unfurl/v1.0.0")
        payload.setdefault("kind", "CloudMap")
        schema = load_cloudmap_schema()
        err = find_schema_errors(payload, schema)
        if err is not None:
            message, _details = err
            raise ValueError(f"cloudmap schema violation: {message}")
        return self


class PostCloudmapRequest(BaseModel):
    """Request body for ``POST /cloudmap``.

    A CloudMap document portion plus request-only envelope/control fields
    (``atomic`` / ``latest_commit`` / ``cloudmap_path`` / ``username``
    / ``private_token`` / ``commit_msg``).

    Declared as a flat object — the cloudmap section maps and the
    envelope keys live side-by-side at the top level. The endpoint
    splits them apart by name; the JSON-Schema validation only runs on
    the cloudmap-document subset.
    """

    # --- cloudmap document portion ---
    # Declared as `Dict[str, Any]` so the OpenAPI schema is permissive;
    # the canonical per-record validation runs in the model_validator
    # below against `cloudmap-schema.json`.
    apiVersion: Optional[str] = Field(default=None)
    kind: Optional[str] = Field(default=None)
    metadata: Optional[Dict[str, Any]] = Field(default=None)
    repositories: Optional[Dict[str, Any]] = Field(default=None)
    artifacts: Optional[Dict[str, Any]] = Field(default=None)
    components: Optional[Dict[str, Any]] = Field(default=None)
    services: Optional[Dict[str, Any]] = Field(default=None)
    instantiations: Optional[Dict[str, Any]] = Field(default=None)
    types: Optional[Dict[str, Any]] = Field(default=None)

    # --- envelope / control ---
    atomic: Optional[bool] = Field(
        default=None,
        description=(
            "When ``true`` (default), the batch is all-or-nothing: any "
            "per-record OCC failure rolls everything back. When "
            "``false``, per-record failures are skipped and the rest "
            "of the batch is written; the 409 body lists ``applied`` and "
            "``failed`` arrays, and, with ``commit: true``, the commit "
            "of what was applied as ``commit`` (null when nothing was). "
            "Honoured by the rust local handler "
            "only — the Python YAML fallback is implicitly atomic."
        ),
    )
    latest_commit: Optional[str] = Field(
        default=None,
        description="Last commit oid the client observed. Forwarded to git-level OCC checks.",
    )
    branch: Optional[str] = Field(
        default=None,
        description="Branch to write to; defaults to ``main``.",
    )
    cloudmap_path: Optional[str] = Field(
        default=None,
        description="Path of the cloudmap file inside the repo.",
    )
    commit: Optional[bool] = Field(
        default=None,
        description=(
            "Whether to commit the write to git. ``true``: committed in the "
            "request; sent with a body that carries no records at all, the "
            "handler commits whatever is already pending. ``false``: staged, "
            "for a later commit to take. Absent or null: the python handler "
            "commits at once; the rust handler stages it and commits it in "
            "the background, with the writes staged by then (none in dev "
            "mode, where it stays staged)."
        ),
    )
    username: Optional[str] = Field(
        default=None,
        description="Git credential username; can also be sent via the ``X-Git-Credentials`` header.",
    )
    private_token: Optional[str] = Field(
        default=None,
        description="Git credential token; can also be sent via the ``X-Git-Credentials`` header.",
    )
    commit_msg: Optional[str] = Field(
        default=None,
        description="Commit message for the local commit; falls back to a generated default.",
    )

    # `extra="allow"` is required because per-record payloads inside
    # the section maps may carry the OCC marker keys
    # (``unfurl.server.{commit,version,id,deleted}``); those land in
    # the section dicts (typed as `Dict[str, Any]`) so the
    # `extra="allow"` here is for forward-compat with new envelope
    # keys, not for the per-record markers.
    model_config = ConfigDict(extra="allow")

    @model_validator(mode="after")
    def __validate_cloudmap_schema(self):
        # Build the cloudmap-document subset (excluding envelope keys)
        # and run it through the canonical JSON-Schema validator.
        # Skip when no document fields are present (envelope-only POSTs
        # are accepted as no-ops).
        payload: Dict[str, Any] = {}
        for k, v in self.model_dump(exclude_none=True).items():
            if k in _CLOUDMAP_REQUEST_ENVELOPE_KEYS:
                continue
            if k == "atomic":
                continue
            payload[k] = v
        if not payload:
            return self
        payload.setdefault("apiVersion", "unfurl/v1.0.0")
        payload.setdefault("kind", "CloudMap")
        schema = load_cloudmap_schema()
        err = find_schema_errors(payload, schema)
        if err is not None:
            message, _details = err
            raise ValueError(f"cloudmap schema violation: {message}")
        return self



class RepositoryMove(BaseModel):
    """A repository that was renamed or transferred."""

    model_config = ConfigDict(populate_by_name=True)

    from_: str = Field(alias="from", description="The repository's previous URL.")
    to: str = Field(description="The repository's new URL.")


class CloudMapAnalyzeRequest(BaseModel):
    """Request body for ``POST /cloudmap/analyze``; mirrors ``unfurl cloudmap analyze``."""

    add: List[str] = Field(
        default_factory=list,
        description="URLs to add a record for: a git URL, a ``pkg:`` PURL, a container image name or a service URL.",
    )
    deleted: List[str] = Field(
        default_factory=list,
        description=(
            "URLs of repositories that no longer exist: their records are kept "
            "with ``status: deleted``."
        ),
    )
    private: List[str] = Field(
        default_factory=list,
        description=(
            "URLs of repositories that are no longer publicly accessible: their "
            "records are kept with ``private: true``."
        ),
    )
    moved: List[RepositoryMove] = Field(
        default_factory=list,
        description=(
            "Renamed or transferred repositories: the record at the previous URL "
            "is kept with ``status: moved`` and ``moved_to`` set. Add the new URL "
            "to ``add`` to record the repository there."
        ),
    )
    analyze: Literal["default", "yes", "no", "save-only", "metadata"] = Field(
        default="default",
        description=(
            'Whether to analyze repository contents. "save-only" clones the '
            "repository without analyzing it; the default analyzes a file named "
            'in the URL but not a whole repository. "yes" analyzes a URL '
            "already in the cloudmap again; the records it no longer produces "
            'stay but no longer list it as a source. "metadata" refreshes an '
            "existing repository record from its host without cloning, keeping "
            'what earlier analysis found, and otherwise acts like "no"; a URL '
            "whose record didn't change is reported as skipped."
        ),
    )
    latest_commit: Optional[str] = Field(
        default=None,
        description="Last commit oid the client observed. Forwarded to git-level OCC checks.",
    )
    branch: Optional[str] = Field(
        default=None,
        description="Branch to write to; defaults to ``main``.",
    )
    cloudmap_path: Optional[str] = Field(
        default=None,
        description="Path of the cloudmap file inside the repo.",
    )
    commit: Optional[bool] = Field(
        default=None,
        description=(
            "Whether to commit the new records to git, as ``commit`` on "
            "``POST /cloudmap``: absent, at once with the python server, in the "
            "background with the rust one, and not at all in its dev mode."
        ),
    )
    username: Optional[str] = Field(
        default=None,
        description="Git credential username; can also be sent via the ``X-Git-Credentials`` header.",
    )
    private_token: Optional[str] = Field(
        default=None,
        description="Git credential token; can also be sent via the ``X-Git-Credentials`` header.",
    )
    commit_msg: Optional[str] = Field(
        default=None,
        description="Commit message; falls back to one listing the records added.",
    )


class AnalyzedRecord(BaseModel):
    """The record a URL passed to ``POST /cloudmap/analyze`` resolved to."""

    url: str = Field(description="The URL as given in the request.")
    section: str = Field(description="CloudMap section, e.g. ``repositories``.")
    key: str = Field(description="Record key within the section.")


class CloudMapAnalyzeResponse(BaseModel):
    """Response from ``POST /cloudmap/analyze``."""

    commit: Optional[str] = Field(
        default=None,
        description=(
            "The repository's commit hash after the request was handled: the new "
            "commit when one was made, otherwise the unchanged HEAD."
        ),
    )
    added: List[AnalyzedRecord] = Field(
        default_factory=list,
        description=(
            "The record each URL that was added or updated resolved to; for a "
            "``moved`` repository, its previous URL."
        ),
    )
    skipped: List[str] = Field(
        default_factory=list,
        description=(
            "URLs that were already in the cloudmap, that failed to produce a "
            "record, or (for ``deleted``, ``private`` and ``moved``) whose record "
            "isn't in the cloudmap or already said so."
        ),
    )

class CloudMapResult(BaseModel):
    """Placeholder for the ``GET /cloudmap`` response object.

    APIFlask emits an empty stub which :func:`hoist_cloudmap_definitions`
    replaces with an object schema referencing :class:`CloudMapDocument`.
    """

    model_config = ConfigDict(extra="allow")


_EXTRA_PROPERTY_LIMITS = ("patternProperties", "unevaluatedProperties")


def _open_for_openapi(definition: Dict[str, JsonValue]) -> Dict[str, JsonValue]:
    """Return ``definition`` with ``patternProperties`` and
    ``unevaluatedProperties`` replaced by ``additionalProperties: true``, here
    and in its subschemas, as oas3-gen ignores both. Request bodies are still
    validated against the canonical schema."""
    opened: Dict[str, JsonValue] = {
        k: _opened_value(v)
        for k, v in definition.items()
        if k not in _EXTRA_PROPERTY_LIMITS
    }
    if len(opened) != len(definition):
        opened["additionalProperties"] = True
    return opened


def _opened_value(value: JsonValue) -> JsonValue:
    if isinstance(value, dict):
        return _open_for_openapi(value)
    if isinstance(value, list):
        return [_opened_value(v) for v in value]
    return value


def _rewrite_refs_to_components(node: Any, prefix: str = "cloudmap_") -> Any:
    """Return a deep copy of ``node`` with ``#/definitions/<X>``
    rewritten to ``#/components/schemas/{prefix}<X>``."""
    if isinstance(node, dict):
        out: Dict[str, Any] = {}
        for k, v in node.items():
            if k == "$ref" and isinstance(v, str) and v.startswith("#/definitions/"):
                out[k] = "#/components/schemas/" + prefix + v.split("/", 2)[2]
            else:
                out[k] = _rewrite_refs_to_components(v, prefix)
        return out
    if isinstance(node, list):
        return [_rewrite_refs_to_components(v, prefix) for v in node]
    return node


def _conflicts_schema(description: str) -> Dict[str, Any]:
    """The ``conflicts`` array, shared by ``CloudMapResult`` and
    ``PatchResponse`` so the two cannot drift apart.

    Defined here rather than as a Pydantic model because each entry
    ``$ref``s ``CloudMapDocument``, which only exists once
    :func:`hoist_cloudmap_definitions` has substituted it.
    """
    return {
        "type": "array",
        "description": description,
        "items": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["copies", "conflict"],
                    "description": (
                        "``copies``: the records the group's ``origin``, "
                        "``branch`` and ``file`` hold, of keys the response "
                        "has more than one of. ``conflict``: the working "
                        "tree's side of records the database disagrees with."
                    ),
                },
                "commit": {
                    "type": ["string", "null"],
                    "description": (
                        "Commit carrying this version of the records, or "
                        "null when the file's content is not in git yet. "
                        "Set on the working tree's side of a conflict."
                    ),
                },
                "origin": {
                    "type": "string",
                    "description": (
                        "The repository holding this group's copies of "
                        "records the response has more than one of."
                    ),
                },
                "branch": {
                    "type": "string",
                    "description": "The branch holding this group's copies.",
                },
                "file": {
                    "type": "string",
                    "description": "The file holding this group's copies.",
                },
                "records": {"$ref": "#/components/schemas/CloudMapDocument"},
            },
            "required": ["kind", "records"],
        },
    }


def describe_populate_cache_body(spec: Dict[str, Any]) -> Dict[str, Any]:
    """APIFlask ``spec_processor``: document /populate_cache's optional body.

    :class:`PopulateCacheBody` cannot be declared with
    ``@app.input(..., location="json")``, even with every field optional: a
    caller that sends only query parameters carries no ``Content-Type:
    application/json``, ``request.get_json()`` raises 415, and APIFlask renders
    that as a 400. The single-file form is what a caller predating the batch
    sends, so the endpoint reads the body itself and the spec is told about it
    here.

    Without this the generated clients cannot express the batch at all: the
    spec would describe only the query while the endpoint's own description
    tells the caller to put files in the body.
    """
    operation = spec.get("paths", {}).get("/populate_cache", {}).get("post")
    if not operation:
        return spec

    schema = PopulateCacheBody.model_json_schema(
        ref_template="#/components/schemas/{model}"
    )
    schemas = spec.setdefault("components", {}).setdefault("schemas", {})
    schemas.update(schema.pop("$defs", {}))
    schemas["PopulateCacheBody"] = schema

    operation["requestBody"] = {
        "required": False,
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/PopulateCacheBody"}
            }
        },
    }
    return spec


def declare_conflict_body(spec: Dict[str, Any]) -> Dict[str, Any]:
    """APIFlask ``spec_processor``: add :class:`ConflictBody`, and the
    :class:`FailedRecord` it holds, to ``components.schemas``, with its
    :class:`AppliedRecord` the one :class:`PatchResponse` added there.
    """
    schemas = spec.setdefault("components", {}).setdefault("schemas", {})
    body = ConflictBody.model_json_schema(ref_template="#/components/schemas/{model}")
    applied = "PatchResponse.AppliedRecord"
    renamed = {"AppliedRecord": applied} if applied in schemas else {}
    for name, definition in body.pop("$defs", {}).items():
        if name not in renamed:
            if schemas.setdefault(name, definition) != definition:
                raise RuntimeError(f"a different {name} is in the spec")
    schemas["ConflictBody"] = _renamed_refs(body, renamed)
    return spec


def _renamed_refs(value: JsonValue, renamed: Dict[str, str]) -> JsonValue:
    """``value`` with each ``$ref`` to a component in ``renamed`` pointed at
    its new name."""
    if isinstance(value, dict):
        ref = value.get("$ref")
        name = ref.rsplit("/", 1)[-1] if isinstance(ref, str) else ""
        if name in renamed:
            return dict(value, **{"$ref": "#/components/schemas/" + renamed[name]})
        return {k: _renamed_refs(v, renamed) for k, v in value.items()}
    if isinstance(value, list):
        return [_renamed_refs(v, renamed) for v in value]
    return value


def hoist_cloudmap_definitions(spec: Dict[str, Any]) -> Dict[str, Any]:
    """APIFlask ``spec_processor``: replace the placeholder
    ``CloudMapDocument`` schema with the canonical CloudMap schema and
    hoist its ``definitions`` into ``components.schemas`` under a
    ``cloudmap_`` prefix.

    Internal ``$ref`` arrows of the form ``#/definitions/<name>`` are
    rewritten to ``#/components/schemas/cloudmap_<name>`` so they
    resolve in the OpenAPI spec.
    """
    components = spec.setdefault("components", {})
    schemas = components.setdefault("schemas", {})
    # APIFlask names the stub a nested model reaches
    # ``<Model>.CloudMapDocument``; each becomes the one built below
    nested = {
        name: "CloudMapDocument"
        for name in schemas
        if name.endswith(".CloudMapDocument")
    }
    for name in nested:
        del schemas[name]
    for name, schema in schemas.items():
        if nested:
            schemas[name] = _renamed_refs(schema, nested)
    has_doc = "CloudMapDocument" in schemas or bool(nested)
    has_result = "CloudMapResult" in schemas
    has_post = "PostCloudmapRequest" in schemas
    if not (has_doc or has_result or has_post):
        return spec
    canonical = load_cloudmap_schema()
    defs = canonical.get("definitions", {})
    for name, definition in defs.items():
        schemas["cloudmap_" + name] = _rewrite_refs_to_components(
            _open_for_openapi(definition)
        )
    canonical_props = _rewrite_refs_to_components(canonical.get("properties", {}))
    # ``CloudMapResult`` $refs ``CloudMapDocument`` so the latter has to
    # exist whenever the result does, even if no request body references
    # it directly (APIFlask only emits stubs for types listed on
    # @app.input / @app.output).
    if has_doc or has_result:
        schemas["CloudMapDocument"] = {
            "title": canonical.get("title", "CloudMap"),
            "type": canonical.get("type", "object"),
            "properties": canonical_props,
            "required": canonical.get("required", []),
        }
    if has_result:
        schemas["CloudMapResult"] = {
            "title": "CloudMap query result",
            "description": (
                "The queried (and optionally filtered) CloudMap document "
                "under ``result``. ``followed``, ``conflicts`` and "
                "``next_page_token`` appear only when the request asked "
                "for what they carry, so their absence is meaningful "
                "rather than empty."
            ),
            "type": "object",
            "properties": {
                "result": {"$ref": "#/components/schemas/CloudMapDocument"},
                "followed": {
                    "allOf": [{"$ref": "#/components/schemas/CloudMapDocument"}],
                    "description": (
                        "Records discovered by walking the graph from "
                        "the records under ``result``. Present only when "
                        "the request asked to ``follow``."
                    ),
                },
                "followed_truncated": {
                    "type": "boolean",
                    "description": (
                        "True when ``follow``'s limit left out records the "
                        "walk would otherwise have returned; absent "
                        "otherwise."
                    ),
                },
                "conflicts": _conflicts_schema(
                    "Records the response holds more than one version "
                    "of. Copies -- records sharing a key in two files, or "
                    "in two branches or repositories a read covers -- "
                    "come on every read, grouped by the ``origin``, "
                    "``branch`` and ``file`` they're in: every copy, the "
                    "one ``result`` shows included, which is just the "
                    "first in sort order and carries "
                    "``unfurl.server.origin``, ``unfurl.server.branch`` "
                    "and ``unfurl.server.file`` (a write drops them). The working tree's side of "
                    "records the database disagrees with, grouped by the "
                    "``commit`` that carries them, comes only when the "
                    "request asked for ``conflicts``; then an empty array "
                    "means there are none. "
                    "Grouped rather than merged into ``result`` because a "
                    "record can be contested from more than one commit, "
                    "and because the two versions of a record share a key "
                    "and would otherwise collide. Only records still "
                    "contested appear: once a write has settled one the "
                    "decision is made, and it drops out."
                ),
                "next_page_token": {
                    "type": "string",
                    "description": (
                        "Cursor to pass as ``page_token`` for the next "
                        "page. Present only on a ``limit`` request that "
                        "has one -- its absence ends the walk."
                    ),
                },
                "commit": {
                    "type": ["string", "null"],
                    "description": (
                        "The head commit the records were read at: the "
                        "``latest_commit`` for a write based on this read. "
                        "Null for a repository with no commits; absent from "
                        "a server that doesn't report it."
                    ),
                },
                "version": {
                    "type": "integer",
                    "format": "int64",
                    "description": (
                        "The ``since_version`` for the next read: it "
                        "misses nothing written after this one. Absent "
                        "from a server that doesn't track versions."
                    ),
                },
            },
            "required": ["result"],
        }
    # A write can only tell the client "this did not reach the file" if
    # the response says so; without it a POST to a contested record
    # succeeds silently. Scoped to the records the request touched --
    # the whole picture is what GET ``conflicts`` is for.
    if "PatchResponse" in schemas:
        schemas["PatchResponse"].setdefault("properties", {})["conflicts"] = (
            _conflicts_schema(
                "Records this request wrote that the working tree "
                "disagrees with, grouped by the commit carrying the "
                "working tree's version. The writes were staged but will "
                "not reach the file until the conflict is settled -- "
                "re-send the record with ``unfurl.server.resolve: true`` "
                "to settle it in favour of the write. Absent when the "
                "request contested nothing."
            )
        )
    if has_post:
        # Replace the loose `Dict[str, Any]` shape Pydantic emits for
        # the cloudmap section fields with the typed
        # ``additionalProperties: {$ref: cloudmap_<section>}`` shape
        # the canonical schema declares. This restores per-record
        # serde-level type checking on the rust path (without it,
        # malformed records like ``{"protocols": "not-an-array"}``
        # would slip through to the handler instead of being rejected
        # at the JSON-extractor layer with 422).
        post_props = schemas["PostCloudmapRequest"].setdefault("properties", {})
        for section in (
            "repositories",
            "artifacts",
            "components",
            "services",
            "instantiations",
            "types",
        ):
            if section in canonical_props and section in post_props:
                post_props[section] = canonical_props[section]
    return spec


class PopulateCacheFile(BaseModel):
    """One file in a /populate_cache batch."""

    path: str = Field(description="File path relative to the project root")
    removed: bool = Field(
        default=False,
        description="Delete this path's cache entry instead of populating it",
    )


class PopulateCacheBody(BaseModel):
    """JSON body for /populate_cache.

    A push touches whatever files it touches, and all of them share the commit,
    branch and visibility that decide what their cache entries are -- so they
    travel together and a push is one request.

    Optional, because the per-file `path` and `removed` query parameters remain
    accepted: that is what a caller predating the batch sends.
    """

    files: List[PopulateCacheFile] = Field(
        default_factory=list,
        description="The files whose cache entries to populate or delete",
    )


class PopulateCacheQuery(ProjectQuery):
    """Query parameters for /populate_cache.

    The files themselves belong in a PopulateCacheBody, so that one push is one
    request; `path` and `removed` below are the single-file form.
    """

    path: Optional[str] = Field(
        default=None,
        description=(
            "File path relative to the project root. Omit when sending a "
            "`files` batch in the body, which is preferred."
        ),
    )
    removed: Optional[str] = Field(
        default=None,
        description=(
            "If truthy (not '0' or 'false'), delete the cache entry instead of "
            "populating it. Applies to `path`; a `files` batch carries its own."
        ),
    )
    visibility: Optional[Literal["public", "private"]] = Field(
        default=None,
        description="Repository visibility; private repositories are not cloned automatically",
    )
    sethead: Optional[str] = Field(
        default=None,
        description=(
            "If truthy (not '0' or 'false'), also record latest_commit as the "
            "head of branch for clients watching it for movement. The caller "
            "must report only a commit that is still the head of that ref: "
            "the key carries no ordering, so a late report moves it backwards "
            "and every watcher of the branch refetches until something "
            "corrects it. Opt-in because any caller can reach this endpoint."
        ),
    )


class EmptyCacheQuery(ProjectAuthQuery):
    """Query parameters for /empty_cache."""

    auth_project: str = Field(  # type: ignore[assignment]  # overrides Optional[str] in parent
        description="Must equal the UNFURL_SERVER_ADMIN_PROJECT environment variable"
    )
    cache_prefix: Optional[str] = Field(
        default=None,
        description="Cache key prefix to clear; defaults to the server-configured prefix",
    )


class ClearProjectQuery(ProjectAuthQuery):
    """Query parameters for /clear_project_file_cache."""

    force: bool = Field(
        default=False,
        description="Remove the project's clones even where they hold work their remote lacks",
    )


class KeptClone(BaseModel):
    """A clone /clear_project_file_cache kept, and why."""

    path: str = Field(description="The clone's directory, relative to the clone root")
    reason: str = Field(
        description="The work its remote lacks: uncommitted changes, or commits not pushed"
    )


class ClearProjectResponse(BaseModel):
    """What /clear_project_file_cache cleared."""

    cleared: int = Field(description="How many of the project's cache keys were cleared")
    found: bool = Field(description="Whether the project had any clones here")
    removed: List[str] = Field(
        description="The clones removed, relative to the clone root"
    )
    kept: List[KeptClone] = Field(
        description="The clones kept for holding work their remote lacks; `force` removes them too"
    )


# ---------------------------------------------------------------------------
# Request body schemas
# ---------------------------------------------------------------------------


class PatchEnvironmentBody(BaseModel):
    """JSON body for /delete_deployment, /delete_ensemble, /update_environment, and /delete_environment."""

    model_config = ConfigDict(extra="allow")  # allow extra fields added by _get_body

    patch: List[Dict[str, Any]] = Field(
        description="List of patch operations describing the changes to apply"
    )
    branch: str = Field(
        description="Branch to write to. Required: a write is rejected rather "
        "than applied to ``main``, which needn't be the branch the client read."
    )
    latest_commit: Optional[str] = Field(
        default=None,
        description="Latest known commit hash for optimistic concurrency checks",
    )
    username: Optional[str] = Field(
        default=None, description="Git username for pushing the commit"
    )
    private_token: Optional[str] = Field(
        default=None, description="Git personal access token or password"
    )
    commit_msg: Optional[str] = Field(default=None, description="Git commit message")
    queueid: Optional[int] = Field(
        default=None,
        description="Setting this enables asynchronous writes",
    )
    no_tag: Optional[bool] = Field(
        default=None,
        description=(
            "/delete_ensemble only: don't keep the history of an ensemble that is on its "
            "own branch in a ``deleted/<branch>`` tag."
        ),
    )


class PatchEnsembleBody(PatchEnvironmentBody):
    """JSON body for /create_ensemble, /update_ensemble, and /create_provider.

    Extends PatchEnvironmentBody with ensemble-specific fields.
    """

    project_branch: Optional[str] = Field(
        default=None,
        description=(
            "/update_ensemble only: the project's branch, when the ensemble is on "
            "its own branch. ``branch`` and ``latest_commit`` are then the ensemble's."
        ),
    )
    ensemble_branch: Optional[bool] = Field(
        default=None,
        description=(
            "/create_ensemble only: create the ensemble on its own branch, named after "
            "``deployment_path``. ``branch`` and ``latest_commit`` are the project's."
        ),
    )
    environment: Optional[str] = Field(
        default=None, description="Deployment environment name"
    )
    deployment_path: Optional[str] = Field(
        default=None, description="Path for the deployment within the project"
    )
    cloud_vars_url: Optional[str] = Field(
        default=None,
        description="URL for cloud variables used for vault secret encryption",
    )
    deployment_blueprint: Optional[str] = Field(
        default=None,
        description="Name of the deployment blueprint to use when creating an ensemble",
    )
    blueprint_url: Optional[str] = Field(
        default=None,
        description="Remote blueprint URL to clone when creating an ensemble",
    )


class BatchPatchBody(BaseModel):
    """JSON body for /batch_patch -- used by the Rust proxy to forward
    a batch of write requests that share the same branch and latest_commit.

    The ``requests`` list preserves the original submission order so the
    Python backend can apply each operation sequentially before pushing once.
    """

    model_config = ConfigDict(extra="allow")

    latest_commit: Optional[str] = Field(
        default=None,
        description="Latest known commit hash for optimistic concurrency checks",
    )
    branch: str = Field(
        description="Branch the batch writes to. Required, as on the requests "
        "it batches -- each of those must name it too."
    )
    requests: List[Dict[str, Any]] = Field(
        description="Ordered list of original requests, each with 'endpoint' key and the original body fields"
    )
    queueid: Optional[int] = Field(
        default=None,
        description="Internal version counter, external clients should omit this field",
    )


# ---------------------------------------------------------------------------
# Response schemas
# ---------------------------------------------------------------------------


class ErrorResponse(BaseModel):
    """Error response returned by all endpoints on failure."""

    # Both servers report failures in this shape, and it is what the spec
    # declares for every error status: it is wired in as APIFlask's
    # ``HTTP_ERROR_SCHEMA`` and ``VALIDATION_ERROR_SCHEMA``, so APIFlask's own
    # errors (a validation failure, an `abort`) use this rather than
    # APIFlask's ``detail``/``message`` shape -- see ``error_response`` in
    # ``serve.py``.

    code: str = Field(
        description="Error code (e.g. BAD_REQUEST, UNAUTHORIZED, INTERNAL_ERROR)"
    )
    message: str = Field(description="Human-readable error message")
    details: Optional[str] = Field(
        default=None,
        description="Full exception traceback, included when an unexpected error occurs",
    )
    fields: Optional[Dict[str, Dict[str, List[str]]]] = Field(
        default=None,
        description="Per-field validation errors, keyed by request location "
        "(``json``, ``query``, ...) then by field name. Only set when the "
        "request failed validation.",
    )


class AppliedRecord(BaseModel):
    """One record successfully applied during a CloudMap batch write.

    Returned in :attr:`PatchResponse.applied`.
    """

    section: str = Field(description="CloudMap section, e.g. ``artifacts``.")
    key: str = Field(description="Record key within the section.")
    version: int = Field(
        description="``unfurl.server.version`` stamped on the row by this write."
    )
    branch: Optional[str] = Field(
        default=None,
        description=(
            "The branch whose draft the write landed in, where not the one "
            "written to: an overlay branch owning the record's file."
        ),
    )


class FailedRecord(BaseModel):
    """One record that did not apply during a CloudMap batch write.

    Returned in :attr:`ConflictBody.failed`.
    """

    section: str = Field(description="CloudMap section, e.g. ``artifacts``.")
    key: str = Field(description="Record key within the section.")
    actual: Optional[str] = Field(
        default=None,
        description="The row's current ``commit_id`` at the time of the conflict.",
    )
    error: Optional[str] = Field(
        default=None,
        description="Short error label, e.g. ``conflict`` or ``not_found``.",
    )


class ConflictBody(ErrorResponse):
    """The 409 body of ``POST /cloudmap``.

    A repository that moved past ``latest_commit`` answers with ``code`` and
    ``message`` only. A record that failed its optimistic-concurrency check
    (rust handler only) adds the rest.
    """

    error: Optional[str] = Field(
        default=None, description="``conflict`` for a record that failed its check."
    )
    section: Optional[str] = Field(
        default=None, description="The first failing record's section."
    )
    key: Optional[str] = Field(
        default=None, description="The first failing record's key."
    )
    actual: Optional[str] = Field(
        default=None,
        description="The first failing record's current ``commit_id``.",
    )
    applied: List[AppliedRecord] = Field(
        default_factory=list,
        description=(
            "The records written: none in atomic mode, which rolls the batch "
            "back; in non-atomic mode, every record that passed."
        ),
    )
    failed: List[FailedRecord] = Field(
        default_factory=list,
        description=(
            "The records not written: in atomic mode the one that rolled the "
            "batch back; in non-atomic mode every record skipped."
        ),
    )
    commit: Optional[str] = Field(
        default=None,
        description=(
            "The commit of ``applied``, for a request with ``commit: true`` "
            "that applied any; else null."
        ),
    )


class DeletedEnsembleRecord(BaseModel):
    """What /delete_ensemble did with one deleted deployment's folder.

    Returned in :attr:`PatchResponse.deleted_ensembles`.
    """

    deployment_path: str = Field(description="The deleted ``DeploymentPath``'s name.")
    files_deleted: int = Field(
        description="How many tracked files it removed from its folder; staged but not committed when the repository had uncommitted changes."
    )
    kept_reason: str = Field(
        description="Why its files were kept, or empty when they were deleted."
    )


class PatchResponse(BaseModel):
    """Response from write endpoints.

    Either ``commit`` (a git commit hash) or ``queueid`` (a monotonic
    version counter) used as a optimistic-concurrency
    token the client should echo back on its next write.
    """

    commit: Optional[str] = Field(
        default=None,
        description=(
            "The repository's commit hash after the request was handled: the "
            "new commit when one was made, otherwise the unchanged HEAD (which "
            "the client can echo back as ``latest_commit``). Null only when the "
            "repository has no commits at all."
        ),
    )
    queueid: Optional[int] = Field(
        default=None,
        description=("Monotonic version assigned to this uncommitted write operation."),
    )
    applied: List[AppliedRecord] = Field(
        default_factory=list,
        description=(
            "Per-record results for batch CloudMap writes. Empty for "
            "single-record endpoints. In non-atomic mode, contains the "
            "records that committed even though the batch reported a "
            "conflict."
        ),
    )
    deleted_ensembles: Optional[List[DeletedEnsembleRecord]] = Field(
        default=None,
        description="/delete_ensemble only: each deleted deployment's folder.",
    )


class ExportResponse(BaseModel):
    """GraphQL-style JSON database returned by /export and /types.

    Each top-level key maps to a dict of named GraphQL objects of that type,
    reflecting the GraphQL schema defined in unfurl/graphql.py.
    """

    model_config = ConfigDict(
        extra="allow"
    )  # allow format-specific keys not listed here

    ResourceType: Optional[Dict[str, ResourceTypeType]] = Field(
        default=None,
        description="Map of type name → ResourceType object (TOSCA node type)",
    )
    ResourceTemplate: Optional[Dict[str, ResourceTemplateType]] = Field(
        default=None,
        description="Map of template name → ResourceTemplate object (TOSCA node template)",
    )
    DeploymentTemplate: Optional[Dict[str, DeploymentTemplateType]] = Field(
        default=None, description="Map of blueprint name → DeploymentTemplate object"
    )
    ApplicationBlueprint: Optional[Dict[str, ApplicationBlueprintType]] = Field(
        default=None, description="Map of blueprint name → ApplicationBlueprint object"
    )
    DeploymentEnvironment: Optional[DeploymentEnvironmentType] = Field(
        default=None,
        description="DeploymentEnvironment object (deployment and environments formats)",
    )
    DeploymentPath: Optional[Dict[str, DeploymentPathType]] = Field(
        default=None,
        description="Map of path → DeploymentPath object (registered ensemble paths)",
    )
    Deployment: Optional[Dict[str, DeploymentType]] = Field(
        default=None,
        description="Map of deployment name → Deployment object (deployment format only)",
    )
    deployments: Optional[List[Union[DeploymentType, Dict[str, Any]]]] = Field(
        default=None,
        description="Embedded deployment exports (present when include_all_deployments=true)",
    )
    latest_commit: Optional[str] = Field(
        default=None,
        description="Latest commit hash observed by the export; clients can use this for cache validation",
    )
    branch: Optional[str] = Field(
        default=None,
        description="Branch, or version tag, the export was made from",
    )
    default_branch: Optional[str] = Field(
        default=None,
        description=(
            "The repository's default branch, present only when the request "
            "determined it: absent for a local project, for a tag list served "
            "by the package proxy, and for a remote that advertises no "
            "symbolic HEAD."
        ),
    )
    queueid: Optional[int] = Field(
        default=None,
        description=("Monotonic version assigned to this uncommitted write operation."),
    )


# ---------------------------------------------------------------------------
# Reusable response-code sets for @app.doc(responses=...)
# ---------------------------------------------------------------------------

EXPORT_RESPONSES: Dict[int, str] = {
    304: "Not Modified (ETag matched)",
    401: "Unauthorized",
    500: "Internal error",
}

# APIFlask can't declare a model for a status but 200's, so the 409's schema is
# a $ref to the component `declare_conflict_body` adds.
POST_CLOUDMAP_RESPONSES: Dict[
    Union[int, str], Dict[str, Union[str, Dict[str, Dict[str, Dict[str, str]]]]]
] = {
    409: {
        "description": (
            "The repository moved past latest_commit, or a record failed "
            "its optimistic-concurrency check"
        ),
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/ConflictBody"}
            }
        },
    },
}

PATCH_RESPONSES: Dict[int, str] = {
    401: "Unauthorized",
    409: "Conflict (repository at wrong revision)",
    500: "Internal error",
}
