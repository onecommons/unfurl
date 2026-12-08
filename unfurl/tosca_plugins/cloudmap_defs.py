# Copyright (c) 2025 Adam Souzis
# SPDX-License-Identifier: MIT
"""
Safe-importable cloudmap data type definitions.

Contains the dataclasses, TypedDicts, protocols, and helper functions used by
the cloudmap subsystem. This module is safe to import from sandboxed Analyzer
subclasses.
"""

from __future__ import annotations
from dataclasses import dataclass, asdict, field, fields, is_dataclass, InitVar
from functools import total_ordering
import os
import os.path
import re
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from operator import attrgetter
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Tuple,
    Iterable,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Type,
    TypeVar,
    Union,
    cast,
)
from typing_extensions import (
    Concatenate,
    dataclass_transform,
    Literal,
    ParamSpec,
    Protocol,
    Required,
    Self,
    TypedDict,
    Unpack,
    get_args,
)
from urllib.parse import (
    ParseResult,
    quote,
    unquote,
    urlparse,
    urlunparse,
    parse_qsl,
    urlencode,
)

from unfurl.repo import normalize_git_url, split_git_url, git_url_join
from unfurl.util import (
    JsonValue,
    UnfurlError,
    URI_TEMPLATE_EXPRESSION,
    has_uri_template,
    split_url_fragment,
)
from unfurl.tosca_plugins.functions import ContainerImageParts

if TYPE_CHECKING:
    from unfurl.cloudmap import CloudMap
    from unfurl.localenv import LocalEnv
    from unfurl.support import ContainerImage
    from unfurl.logs import UnfurlLogger


def validate_url(url: str, field_name: str = "URL") -> str:
    """
    Validate that the given field is a valid URL.

    Args:
        url: The URL string to validate
        field_name: Name of the field (for error messages)

    Returns:
        The validated URL

    Raises:
        ValueError: If the URL is not valid
    """
    # we want to support relative URLs too (like path or #fragment) so just check for spaces
    if any(c.isspace() for c in url):
        raise ValueError(f"{field_name} is not a valid URL: {url!r}")
    return url


# the "?" that starts a url's query string (see _URL_FRAGMENT in unfurl/util.py)
_URL_QUERY = re.compile(r"(?<!\{)\?")
# an expression at the end of a url part, e.g. the query of "https://x/app{?tag}"
_TRAILING_URI_TEMPLATE = re.compile(r"\{([+#./;?&])?[^{}]*\}$")
# a url scheme; matched without urlparse so an expression can't be mistaken for one
_URL_SCHEME = re.compile(r"[a-zA-Z][a-zA-Z0-9+.\-]*(?=:)")
# expression operators that set the same part of a url as the key of this dict
_SAME_URL_PART = {"?": ("?", "&"), "&": ("?", "&"), "#": ("#",)}
# characters urlencode() shouldn't escape when merging query strings
_QUERY_SAFE = ":/@{},*"


def url_scheme(url: str) -> str:
    """Return the scheme of ``url``, or "" if it doesn't have one.

    Unlike :func:`urllib.parse.urlparse` this never raises and a leading URI
    template expression can't be mistaken for a scheme.
    """
    match = _URL_SCHEME.match(url)
    return match.group(0).lower() if match else ""


def _split_url_parts(url: str) -> Tuple[str, str, str]:
    """Split ``url`` into the part before its query, its query and its fragment.

    A "?" or "#" that follows a "{" is the operator of a URI template expression
    (``{?var}``, ``{#var}``), not a delimiter, so :func:`urllib.parse.urlparse`
    can't be used here.
    """
    head, fragment = split_url_fragment(url)
    parts = _URL_QUERY.split(head, 1)
    if len(parts) > 1:
        return parts[0], parts[1], fragment
    return head, "", fragment


def _strip_trailing_template(part: str, operator: str) -> str:
    """Remove a trailing expression from ``part`` if it sets the same url part."""
    trailing = _TRAILING_URI_TEMPLATE.search(part)
    if trailing and (trailing.group(1) or "") in _SAME_URL_PART[operator]:
        return part[: trailing.start()]
    return part


def _join_template_url(base_url: str, join_url: str, expression: "re.Match") -> str:
    """Merge a version key that starts with a URI template expression into ``base_url``.

    The expression's operator says which part of the base url the key sets:
    "?" and "&" the query, "#" the fragment, and "/", ";" and "." the path.

    Args:
        base_url: The url of the record the version is a variant of.
        join_url: The version key, e.g. ``{?tag}``.
        expression: The leading expression of ``join_url``, already matched.

    Returns:
        The version's url, or ``join_url`` unchanged if the expression's
        operator doesn't name a part of the url.
    """
    operator = expression.group(1) or ""
    if operator in ("", "+"):
        # "+" expands to reserved characters too, so the key can be a whole url,
        # and the default operator expands to a single percent-encoded value:
        # neither says what part of the url the key is, so use it as-is
        return join_url
    prefix, query, fragment = _split_url_parts(base_url)
    if operator == "#":
        fragment = ""
    elif operator in ("?", "&") and query and not has_uri_template(query):
        # drop the parameters the expression sets, the way literal keys merge
        varnames = {
            name.partition(":")[0].rstrip("*")
            for name in expression.group(2).split(",")
        }
        params = [
            param
            for param in parse_qsl(query, keep_blank_values=True)
            if param[0] not in varnames
        ]
        query = urlencode(params, safe=_QUERY_SAFE)
    if operator in _SAME_URL_PART:
        # a url has one query and one fragment, so an expression already setting
        # that part is replaced instead of appended to
        if query and operator != "#":
            query = _strip_trailing_template(query, operator)
        else:
            prefix = _strip_trailing_template(prefix, operator)
    if operator in ("?", "&"):
        # a query string starts with "?" and continues with "&"
        wanted = "&" if query else "?"
        if operator != wanted:
            join_url = "{" + wanted + join_url[2:]
    parts = [prefix]
    if operator in ("/", ";", "."):
        parts.append(join_url)  # a path segment, parameter or label
    if query:
        parts.append("?" + query)
    if operator in ("?", "&"):
        parts.append(join_url)
    if fragment:
        parts.append("#" + fragment)
    if operator == "#":
        parts.append(join_url)
    return "".join(parts)


def join_resource_url(base_url: str, join_url: str) -> str:
    assert join_url
    if not url_scheme(base_url):
        return join_url  # if base_url is not an absolute URL, just return the join_url
    expression = URI_TEMPLATE_EXPRESSION.match(
        join_url
    )  # starts with a {var} expression
    if expression and expression.group(1):
        # the key is a URI template, its operator says what part of the url it is.
        # (the default operator is percent-encoded so it expands to a single
        # value, like a bare version key: fall through and treat it as one.)
        return _join_template_url(base_url, join_url, expression)
    base = urlparse(base_url)
    join = urlparse(join_url)
    if base.scheme == "git" and not join.scheme:
        base_url, file_path, revision = split_git_url(base_url)
        if join.fragment:
            return base_url + "#" + join.fragment
        # assume URL is a git ref
        if not base_url.endswith(".git"):
            base_url += ".git"
        return git_url_join(base_url, file_path, join_url)
    if join.scheme or (not join.fragment and not join.query and "@" not in join.path):
        # just return join url if it is an absolute URL or a bare name without a purl version
        return join_url
    replace = {}
    if join.fragment:
        replace["fragment"] = join.fragment
    if join.query:
        if base.query and "=" in join.query:
            base_params = parse_qsl(base.query, keep_blank_values=True)
            join_params = parse_qsl(join.query, keep_blank_values=True)
            join_keys = {key for key, _value in join_params}
            merged_params = [item for item in base_params if item[0] not in join_keys]
            merged_params.extend(join_params)
            replace["query"] = urlencode(merged_params, safe=_QUERY_SAFE)
        else:
            replace["query"] = join.query
    if join.path:
        if join.path.startswith("@"):
            # if join path starts with @, treat it as a purl version and append to base path with @
            replace["path"] = base.path.partition("@")[0] + join.path
        else:
            replace["path"] = join.path
    return urlunparse(base._replace(**replace))


class EntitySchema:
    """built-in artifact entity types"""

    # https://github.com/package-url/purl-spec
    # mime type https://www.iana.org/assignments/media-types/media-types.xhtml
    Schema = "unfurl.cloud/onecommons/std"
    GenericFile = "tosca.artifacts.File"
    GenericPackage = "cloudmap.artifacts.GenericPackage"
    """Catch-all artifact type for generic ``pkg:`` PURLs (npm, pypi, maven, etc.)."""
    ContainerFile = "cloudmap.artifacts.Containerfile"
    CloudBlueprint = "cloudmap.artifacts.tosca.ServiceTemplate"
    CloudMap = "cloudmap.artifacts.CloudMap"
    TOSCASchema = "cloudmap.artifacts.tosca.TypeLibrary"
    Ensemble = "cloudmap.artifacts.unfurl.Ensemble"
    UnfurlProject = "cloudmap.artifacts.unfurl.Project"
    Package = "cloudmap.artifacts.unfurl.Package"
    "Repository with semver, roughly like a language-agnostic go module"
    OCIImage = "cloudmap.artifacts.oci.Image"
    PullRequest = "cloudmap.artifacts.PullRequest"
    CommitMessage = "cloudmap.artifacts.CommitMessage"
    InTotoAttestation = "cloudmap.artifacts.InTotoAttestation"
    "application/vnd.in-toto+json"
    SpDxDoc = "cloudmap.artifacts.SpdxDocument"
    CycloneDxBom = "cloudmap.artifacts.CycloneDxBom"
    SlsaProvenance02 = "cloudmap.artifacts.SlsaProvenance02"
    SlsaProvenance1 = "cloudmap.artifacts.SlsaProvenance1"
    BuildkitProvenance = "cloudmap.artifacts.BuildkitProvenance"
    "see https://github.com/moby/buildkit/blob/master/docs/attestations/slsa-definitions.md"
    CloudMapAnalyzer = "cloudmap.artifacts.CloudMapAnalyzer"
    "The analyzers behind a record's source URL, in its ``instantiated_by``."
    Empty = "cloudmap.artifacts.Empty"
    "Null artifact used to represent empty documents or placeholders"
    Group = "cloudmap.artifacts.Group"
    "Generic grouping of artifacts (use notable to declare members)"
    AbstractBlueprint = "cloudmap.artifacts.AbstractBlueprint"
    "Artifact definition that does not correspond to a concrete artifact"
    GitHubWorkflow = "cloudmap.artifacts.GitHubWorkflow"
    GitLabPipeline = "cloudmap.artifacts.GitLabPipeline"
    CIRun = "cloudmap.artifacts.CIRun"
    GitLabPipelineRun = "cloudmap.artifacts.GitLabPipelineRun"
    "A record of an individual GitLab CI pipeline execution (subtype of CIRun)."
    GitHubRun = "cloudmap.artifacts.GitHubRun"
    "A record of an individual GitHub Actions workflow run (subtype of CIRun)."


ArtifactMappings = {
    "https://in-toto.io/Statement/v0.1": EntitySchema.InTotoAttestation,
    "https://in-toto.io/Statement/v1": EntitySchema.InTotoAttestation,
    "https://spdx.dev/Document": EntitySchema.SpDxDoc,
    "https://slsa.dev/provenance/v0.2": EntitySchema.SlsaProvenance02,
    "https://slsa.dev/provenance/v1": EntitySchema.SlsaProvenance1,
    "https://mobyproject.org/buildkit@v1": EntitySchema.BuildkitProvenance,
    "https://github.com/moby/buildkit/blob/master/docs/attestations/slsa-definitions.md": EntitySchema.BuildkitProvenance,
    "https://cyclonedx.org/bom/v1.4": EntitySchema.CycloneDxBom,
}


# The cloudmap schema's `patternProperties` on each record definition and on
# `sharedMetadata`.
EXTENSION_PROPERTY_PATTERN = re.compile(
    r"^[A-Za-z][A-Za-z0-9_-]*(\.[A-Za-z][A-Za-z0-9_-]*){2,}$"
)


class Extensible:
    extensions: Dict[str, Any]
    """Properties the schema doesn't declare, whose names start with an authority
    (e.g. ``org.example.notes``)."""


_E = TypeVar("_E", bound=Extensible)
_P = ParamSpec("_P")


@dataclass_transform()
def extensible_dataclass(cls: Type[_E]) -> Type[_E]:
    """``@dataclass``, plus extension properties (named per
    :py:data:`EXTENSION_PROPERTY_PATTERN`) taken as keyword arguments, kept in
    :py:attr:`Extensible.extensions` and compared by ``==``."""
    cls = dataclass(cls)
    assert is_dataclass(cls), cls
    # `_parent` is an InitVar, which `fields()` leaves out
    declared = {f.name for f in fields(cls)} | {"_parent"}
    setattr(cls, "__init__", _with_extensions(cls.__init__, cls.__name__, declared))
    setattr(cls, "__eq__", _with_extension_equality(cls.__eq__))
    return cls


def _with_extensions(
    init: Callable[Concatenate[_E, _P], None],
    class_name: str,
    declared: Set[str],
) -> Callable[Concatenate[_E, _P], None]:
    def __init__(self: _E, *args: _P.args, **kwargs: _P.kwargs) -> None:
        extensions: Dict[str, Any] = {}
        for name in [name for name in kwargs if name not in declared]:
            if not EXTENSION_PROPERTY_PATTERN.fullmatch(name):
                raise TypeError(
                    f"{class_name} has no property {name!r}; an undeclared property "
                    f'needs an authority prefix, e.g. "org.example.{name}"'
                )
            extensions[name] = kwargs.pop(name)
        # set first: `__post_init__` builds the versions, which inherit them
        self.extensions = extensions
        init(self, *args, **kwargs)

    return __init__


def _with_extension_equality(
    eq: Callable[[_E, object], bool],
) -> Callable[[_E, object], bool]:
    def __eq__(self: _E, other: object) -> bool:
        # the dataclass's `__eq__` returns NotImplemented for another class
        result = eq(self, other)
        if result is True and isinstance(other, Extensible):
            return self.extensions == other.extensions
        return result

    return __eq__


def metadata_asdict(metadata: "CommonMetadata") -> Dict[str, Any]:
    """``metadata``'s non-empty fields, then its extensions."""
    fields = asdict(metadata)
    if metadata.discovery is not None:
        fields["discovery"] = metadata.discovery.asdict()
    return {**{k: v for k, v in fields.items() if v}, **metadata.extensions}


@extensible_dataclass
class CommonMetadata(Extensible):
    """Common metadata fields shared across artifacts, services, and repositories."""

    title: str = ""
    """Human-readable title."""
    description: str = ""
    """Human-readable description."""
    topics: List[str] = field(default_factory=list)
    """List of topic or categories associated with the resource."""
    vendor: str = ""
    """Name of the distributing entity, organization, or individual."""
    version: str = ""
    """Version. The version may match a label or tag in the source code repository or may be Semantic Versioning-compatible."""
    fork_of: str = ""
    """URL to the entity this is a fork of."""
    documentation_url: str = ""
    """URL to get documentation."""
    homepage_url: str = ""
    """URL to find more information."""
    thumbnail_url: str = ""
    """Icon or thumbnail URL."""
    discussion_url: str = ""
    """Link to issue, PR/MR, or discussion about this definition."""
    spdx_licenses: str = ""
    """License(s) as an SPDX License Expression."""
    created: str = ""
    """Date and time on which the resource was created, conforming to RFC 3339."""
    source_url: str = ""
    """Informal pointer to source code"""
    source_ref: str = ""
    """Informal pointer to source ref (branch or tag name)"""
    source_revision: str = ""
    """Informal pointer to source code revision"""
    discovery: Optional["Discovery"] = None
    """How this metadata was discovered (last_checked, sources)"""

    def asdict(self) -> Dict[str, Any]:
        return metadata_asdict(self)

    def __post_init__(self):
        if self.discovery is not None and not isinstance(self.discovery, Discovery):
            self.discovery = Discovery(**(self.discovery or {}))
        if self.fork_of:
            self.fork_of = validate_url(
                self.fork_of, f"{self.__class__.__name__}.fork_of"
            )
        if self.homepage_url:
            self.homepage_url = validate_url(
                self.homepage_url, f"{self.__class__.__name__}.homepage_url"
            )
        if self.documentation_url:
            self.documentation_url = validate_url(
                self.documentation_url, f"{self.__class__.__name__}.documentation_url"
            )
        if self.discussion_url:
            self.discussion_url = validate_url(
                self.discussion_url, f"{self.__class__.__name__}.discussion_url"
            )
        if self.thumbnail_url:
            self.thumbnail_url = validate_url(
                self.thumbnail_url, f"{self.__class__.__name__}.thumbnail_url"
            )
        if self.source_url:
            self.source_url = validate_url(
                self.source_url, f"{self.__class__.__name__}.source_url"
            )


@extensible_dataclass
class ArtifactMetadata(CommonMetadata):
    """
    Metadata about the repository that isn't stored in the git repository itself but might be provided by the host
    e.g. metadata that found on the repository's GitHub or GitLab project page.
    """

    platforms: Optional[List[Dict[str, str]]] = None

    def extract_urls_from_labels(self, labels: Dict[str, Any]) -> None:
        """
        Extract URLs and metadata from OCI labels/annotations and set fields on this instance.
        https://specs.opencontainers.org/image-spec/annotations/
        """

        def _set_if_present(field_name: str, label_key: str) -> None:
            value = labels.get(label_key)
            if isinstance(value, str) and value.strip():
                cleaned = value.strip()
                if field_name in ("source_url", "homepage_url", "documentation_url"):
                    try:
                        cleaned = validate_url(
                            cleaned, f"ArtifactMetadata.{field_name}"
                        )
                        setattr(self, field_name, cleaned)
                    except ValueError:
                        pass  # skip invalid URL
                else:
                    setattr(self, field_name, cleaned)

        # OCI standard annotations
        _set_if_present("source_url", "org.label-schema.vcs-url")
        _set_if_present("source_url", "org.opencontainers.image.source")
        _set_if_present("documentation_url", "org.opencontainers.image.documentation")
        _set_if_present("spdx_licenses", "org.opencontainers.image.licenses")
        _set_if_present("version", "org.label-schema.version")
        _set_if_present("version", "org.opencontainers.image.version")
        _set_if_present("source_revision", "org.opencontainers.image.revision")
        _set_if_present("title", "org.label-schema.name")
        _set_if_present("title", "org.opencontainers.image.title")
        _set_if_present("description", "org.label-schema.description")
        _set_if_present("vendor", "org.label-schema.vendor")
        _set_if_present("description", "org.opencontainers.image.description")
        _set_if_present("vendor", "org.opencontainers.image.vendor")
        _set_if_present("homepage_url", "org.label-schema.url")
        _set_if_present("homepage_url", "org.opencontainers.image.url")
        _set_if_present("created", "org.opencontainers.image.created")

    def __post_init__(self):
        super().__post_init__()


TypeRefStatus = Literal["unknown", "absent", "present", "failed", "validated"]

Dependent = Literal["owners", "namespace"]
"""How ``unfurl cloudmap gc`` decides to keep a dependent record: through
the records that own it, or through the repository its key derives from."""


def as_dependent(value: object) -> Optional[Dependent]:
    """``value`` as a ``metadata.discovery.dependent`` mark: ``True``, the
    form before there were two, is ``"owners"``."""
    if value is True or value == "owners":
        return "owners"
    if value == "namespace":
        return "namespace"
    return None


class PipelineArtifact(TypedDict):
    """An artifact produced by a CI pipeline job or workflow run."""

    name: str
    url: str
    size: int
    expires_at: str


class PipelineVariable(TypedDict):
    """A CI pipeline variable (GitLab only)."""

    key: str
    value: str


class PipelineRunProperties(TypedDict, total=False):
    """Properties for a CIRun type constraint."""

    id: Required[int]
    run_number: int
    """Human-friendly sequential run number (GitLab pipeline ``iid`` / GitHub ``run_number``)."""
    status: Required[str]
    """Raw outcome of the run (GitLab pipeline ``status`` e.g. ``success``/``failed``;
    GitHub run ``conclusion`` if completed, else its ``status``)."""
    log_url: str
    trigger: Required[str]
    """What triggered the run (GitLab pipeline ``source`` / GitHub run ``event``)."""
    actor: str
    """Username of whoever triggered the run (GitLab pipeline ``user`` / GitHub run ``actor``)."""
    artifacts: List[PipelineArtifact]
    artifacts_expire_at: str
    variables: List[PipelineVariable]
    created_at: str
    """Date and time the run was created/queued, conforming to RFC 3339."""
    started_at: str
    """Date and time the run started executing, conforming to RFC 3339."""
    finished_at: str
    """Date and time the pipeline run finished, conforming to RFC 3339."""
    committed_at: str
    """Date and time of the run's head commit (GitLab ``committed_at`` / GitHub ``head_commit.timestamp``), conforming to RFC 3339."""


class TypeRefConstraint(TypedDict, total=False):
    status: Optional[TypeRefStatus]
    version: Union[int, float, str]
    properties: Dict[str, Any]
    metadata: Dict[str, Any]
    model: str
    instantiated_by: Dict[str, Optional["TypeRefJson"]]


TypeRefJson = Dict[
    str,
    Optional[TypeRefConstraint],
]

_LABEL_RE = re.compile(r"^[\w.-]+$")


def is_label(key: str) -> bool:
    """Return True if ``key`` looks like a label rather than a URL.

    Labels are restricted to word characters, ``-`` and ``.`` (the ``[\\w.-]``
    character class); anything containing other characters (e.g. ``:`` or ``/``
    as found in URLs and file paths) is not a label."""
    return bool(_LABEL_RE.match(key))


@total_ordering
class TypeRefs:
    """
    Type references with optional constraints.

    Represents a mapping of type names to optional version constraints.
    Example: {"software.Nginx": {"version": "1.25"}, "software.Linux": None}
    """

    def __init__(self, types: Optional[TypeRefJson] = None):
        """Initialize TypeRefs from a dict, a single type-name string, or empty.

        Accepts the YAML shorthand ``type: <type-name>`` (parsed as a plain
        string) and normalises it into the canonical ``{<type-name>: None}``
        dict so callers can rely on ``self.types`` always being a dict.
        """
        self.metadata: Dict[str, Any] = {}
        if types is None:
            self.types: TypeRefJson = {}
        elif isinstance(types, str):
            self.types = {types: None}
        else:
            assert isinstance(types, Mapping), (
                "TypeRefs must be initialized with a dict or a string"
            )
            self.types = dict(types)  # copy
            if "metadata" in self.types:
                self.metadata = cast(dict, self.types.pop("metadata") or {})

    def asdict(self) -> TypeRefJson:
        """Return JSON representation of typeRef."""
        types = {k: filter_dict(self.types[k]) or None for k in sorted(self.types)}
        if self.metadata:
            types["metadata"] = cast(TypeRefConstraint, self.metadata)
        return types

    def aslist(self) -> List[Tuple[str, Optional[Any]]]:
        """Return list of (type name, constraints) pairs."""
        return [(n, dict(c) if c else None) for n, c in self.types.items()]

    def names(self) -> List[str]:
        """Return list of type names."""
        return list(self.types)

    def add(
        self, type_name: Optional[str], **kw: Unpack[TypeRefConstraint]
    ) -> "TypeRefs":
        """Add a type reference with optional constraints."""
        if not type_name:
            return self
        self.types[type_name] = filter_dict(kw) or None
        return self

    def __bool__(self) -> bool:
        """Return True if there are any type references."""
        return bool(self.types)

    def __len__(self) -> int:
        """Return number of type references."""
        return len(self.types)

    def __repr__(self) -> str:
        return f"TypeRefs({self.types!r})"

    def __eq__(self, other: object) -> bool:
        """Return True if there are any type references."""
        if not isinstance(other, TypeRefs):
            return NotImplemented
        return self.types == other.types

    def __ne__(self, other: object) -> bool:
        """Return True if there are any type references."""
        if not isinstance(other, TypeRefs):
            return NotImplemented
        return self.types != other.types

    def __lt__(self, other):
        """Compare based on the sorted items of the types dict."""
        if not isinstance(other, TypeRefs):
            return NotImplemented
        return sorted(self.types.items()) < sorted(other.types.items())

    def __hash__(self) -> int:
        """Hash based on the sorted items of the types dict."""
        return hash(tuple(sorted(self.types.items())))

    def __cmp__(self, other: object) -> int:
        """Compare based on the sorted items of the types dict."""
        if not isinstance(other, TypeRefs):
            return NotImplemented
        return (sorted(self.types.items()) > sorted(other.types.items())) - (
            sorted(self.types.items()) < sorted(other.types.items())
        )

    @staticmethod
    def urls_asdict(typed_urls: "TypedUrls") -> Dict[str, Any]:
        """Serialize a :data:`TypedUrls` map back to its JSON representation.

        Keys are ``(label, url)`` tuples. Entries are grouped by label:

        - ``("", url)`` becomes ``{url: typeRefs}`` (the plain form).
        - ``(label, "")`` becomes ``{label: typeRefs}``.
        - ``(label, url)`` entries sharing a label are nested under it:
          ``{label: {url: typeRefs, ...}}``.
        """
        result: Dict[str, Any] = {}
        for label, url in sorted(typed_urls):
            type_refs = typed_urls[(label, url)]
            if isinstance(type_refs, TypeRefs):
                value: Optional[TypeRefJson] = type_refs.asdict() or None
            else:
                value = type_refs
            if not label:
                result[url] = value
            elif not url:
                result[label] = value
            else:
                nested = result.setdefault(label, {})
                nested[url] = value
        return result

    @staticmethod
    def urls_fromdict(
        type_urls_dict: Union["TypedUrls", Dict[str, Any]],
        keys_are_urls: bool = False,
    ) -> "TypedUrls":
        """Normalize a JSON typedURLs map (or an already-parsed :data:`TypedUrls`)
        into ``{(label, url): Optional[TypeRefs]}``.

        Supports two JSON forms:

        - ``url: typeRefs | null`` -> ``("", url)`` (the key is not a label).
        - ``label: {url: typeRefs | null}`` -> ``(label, url)`` for each nested
          url. If the value of a label is instead a plain typeRefs map (its keys
          are type names, not urls) the entry is stored as ``(label, "")``.

        When ``keys_are_urls`` is True assume the key is a url and always use the first form.
        """
        type_urls: TypedUrls = {}
        for k, v in type_urls_dict.items():
            if isinstance(k, tuple):
                # already a (label, url) key
                type_urls[k] = v if isinstance(v, TypeRefs) else TypeRefs(types=v)
            elif keys_are_urls or not is_label(k):
                # the key is a url or file path, no label
                type_urls[("", k)] = v if isinstance(v, TypeRefs) else TypeRefs(types=v)
            else:
                if isinstance(v, Mapping) and _keys_are_urls(v):
                    # label: {url: typeRefs} nested form
                    for url, tr in v.items():
                        type_urls[(k, url)] = (
                            tr if isinstance(tr, TypeRefs) else TypeRefs(types=tr)
                        )
                else:
                    # label whose value is a plain typeRefs map (or null)
                    type_urls[(k, "")] = (
                        v if isinstance(v, TypeRefs) else TypeRefs(types=v)
                    )
        return type_urls


# A URL is a string that starts with a valid URI scheme followed by ``:``
# (RFC 3986 § 3.1: ALPHA *( ALPHA / DIGIT / "+" / "-" / "." )). This mirrors
# the ``propertyNames`` patterns used to discriminate url keys from type-name
# keys in ``unfurl/cloudmap/cloudmap-schema.json`` and ``is_url`` in
# ``rust/git-sync/src/formats/cloudmap.rs``.
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def _is_url(key: str) -> bool:
    """Return True if ``key`` is a URL (starts with a URI scheme).
    Simple test to distinguish global type names from URLs."""
    return bool(_URL_SCHEME_RE.match(key))


def _keys_are_urls(value: "Mapping[str, Any]") -> bool:
    """True if ``value`` is a non-empty map whose keys are all urls."""
    return bool(value) and all(_is_url(key) for key in value)


TypedUrls = Dict[Tuple[str, str], Optional[TypeRefs]]


class CloudMapRecord(Extensible):
    @property
    def key(self) -> str:
        """The unique key for this record."""
        raise NotImplementedError("Subclasses must implement the key property")

    def asdict(self) -> Dict[str, Any]:
        return {}

    def own_extensions(self) -> Dict[str, Any]:
        """:py:attr:`extensions` without those a version inherited unchanged."""
        parent: Optional[CloudMapRecord] = getattr(self, "_parent", None)
        if parent is None:
            return dict(self.extensions)
        return {
            name: value
            for name, value in self.extensions.items()
            if name not in parent.extensions or parent.extensions[name] != value
        }


class VersionedRecord(CloudMapRecord):
    url: str
    versions: Dict[str, Self]

    @property
    def key(self) -> str:
        return self.url

    def _version_identity(self, version_key: str) -> Dict[str, str]:
        """The keyword argument that names the version at ``version_key``."""
        return dict(url=join_resource_url(self.url, version_key))

    def _inherited(self) -> Dict[str, Any]:
        """The fields a version takes from this record unless it sets them."""
        return {}

    def _load_versions(self) -> Dict[str, Self]:
        new_versions: Dict[str, Self] = {}
        cls = type(self)
        for version_key, version_val in self.versions.items():
            if isinstance(version_val, cls):
                new_versions[version_key] = version_val
            elif isinstance(version_val, dict):
                version_dict = cast(Dict[str, Any], version_val)
                version_dict = {**self._inherited(), **self.extensions, **version_dict}
                new_versions[version_key] = cls(
                    **self._version_identity(version_key),
                    _parent=self,
                    **version_dict,
                )

        return new_versions


class TypedVersionedRecord(VersionedRecord):
    type: TypeRefs

    def _inherited(self) -> Dict[str, Any]:
        return dict(type=self.type)


@extensible_dataclass
class Instantiation(TypedVersionedRecord):
    """
    Build and deployment information for artifacts and services.

    Stored in CloudMapDB.instantiations with URL keys and referenced by the
    ``instantiated_by`` of an artifact, a component or a service.
    """

    url: str = ""
    """URL of the instantiation (auto-generated as timestamp fragment if not provided)"""
    type: TypeRefs = field(default_factory=TypeRefs)
    """Type of the instantiation."""
    digest: str = ""
    """Cryptographic digest of document reference by the instantiation URL."""
    revision: str = ""
    """If instantiation URL references a repository, source control revision of that repository."""
    source: str = ""
    """Repository or artifact URL."""
    source_ref: str = ""
    """If source URL references a repository, the branch or tag name."""
    source_revision: str = ""
    """If source URL references a repository, the source control revision of that repository."""
    instantiated: TypedUrls = field(default_factory=dict)
    """The artifacts or services created or updated by this instantiation with optional capability."""
    inputs: TypedUrls = field(default_factory=dict)
    """The artifact, service, or repository URLs that were consumed or referenced as part of the instantiation process."""
    metadata: CommonMetadata = field(default_factory=CommonMetadata)
    """Additional metadata about the instantiation."""
    status: Optional[LifecycleStatus] = None
    """Lifecycle status of the instantiation"""
    versions: Dict[str, "Instantiation"] = field(default_factory=dict)
    """Instantiations that are variants of this instantiation (for example, different deployments or environments)"""
    _parent: InitVar[Optional["Instantiation"]] = None

    def __post_init__(self, _parent: Optional["Instantiation"] = None):
        if not self.url:  # Auto-generate id as url fragment if not set
            self.url = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        if self.source:
            self.source = validate_url(self.source, "Instantiation.source")
        if not isinstance(self.type, TypeRefs):
            self.type = TypeRefs(types=self.type)
        if not isinstance(self.metadata, CommonMetadata):
            self.metadata = CommonMetadata(**(self.metadata or {}))
        self.instantiated = TypeRefs.urls_fromdict(self.instantiated)
        self.inputs = TypeRefs.urls_fromdict(self.inputs)
        # Convert versions dict entries to Instantiation instances if they're still dicts
        if self.versions:
            self.versions = self._load_versions()
        self._parent = _parent  # type: ignore  # (don't mark as field to exclude from asdict)

    def asdict(self) -> Dict[str, Any]:
        # exclude url and empty values
        result = {}
        for k, v in asdict(self).items():
            if k == "url":
                continue  # url is the key, not saved in value
            if k == "type" and v:
                v = v.asdict() if isinstance(v, TypeRefs) else v
            elif k == "metadata":
                v = metadata_asdict(self.metadata)
            elif k == "inputs":
                v = TypeRefs.urls_asdict(v)
            elif k == "instantiated":
                v = TypeRefs.urls_asdict(v)
            elif k == "versions" and self.versions:
                # Convert nested Instantiation instances to dicts by calling asdict on actual instances
                v = {url: inst.asdict() for url, inst in self.versions.items()}
            # exclude empty values and values inherited from parent
            if v and (
                not self._parent or v != getattr(self._parent, k)  # type: ignore
            ):
                result[k] = v
        result.update(self.own_extensions())
        return result


AppliedKey = Union[str, Dict[str, JsonValue]]
"""A key an analysis applied, as a JSON pointer to the record's leaf without
the leading "/": bare if the record didn't have it, or a one-key map to the
value it had, which may be null."""


def applied_pointer(item: AppliedKey) -> str:
    """The pointer an ``applied`` item names."""
    return item if isinstance(item, str) else next(iter(item))


def is_old_claim(value: object) -> bool:
    """Whether the ``sources`` entry ``value`` is an analyzer's claim from a
    cloud map written before ``sources`` was keyed by analyzer.

    Must match ``is_old_claim`` in ``rust/git-sync/src/formats/cloudmap.rs``.
    """
    return isinstance(value, Mapping) and EntitySchema.CloudMapAnalyzer in value


@extensible_dataclass
class Source(Extensible):
    """An entry of ``discovery.sources``: a source of a record's metadata,
    with what its analysis applied if an analyzer's."""

    applied: Optional[List[AppliedKey]] = None
    """The keys the analysis applied, each bare if the record didn't have it
    or with the value it had. Empty only after a write outside analysis took
    over every one."""
    last_changed: str = ""
    """Date and time the analysis last changed the record, conforming to
    RFC 3339"""
    description: str = ""
    """Explains the source, e.g. what a linked PR changed."""
    type: Optional[TypeRefJson] = None
    """The analyzer's type, with its version as the constraint, as of the
    analysis's last change to the record."""
    scopes: Dict[str, None] = field(default_factory=dict)
    """The scopes the analyzer analyses in: another analyzer's analysis in
    one of them replaces this one."""

    def asdict(self) -> Dict[str, Any]:
        return {**_source_asdict(asdict(self)), **self.extensions}


def _source_asdict(entry: Mapping[str, Any]) -> Dict[str, Any]:
    """``entry`` without its empty values, except an ``applied`` list."""
    return {
        k: v for k, v in entry.items() if v or (k == "applied" and v is not None)
    }


def _sources_asdict(
    sources: Mapping[str, Optional[Source]],
) -> Dict[str, Optional[Dict[str, Any]]]:
    return {k: v.asdict() if v is not None else None for k, v in sources.items()}


@dataclass
class Discovery:
    """Metadata discovery information."""

    last_checked: str = ""
    """Date and time of the last metadata check"""
    last_changed: str = ""
    """Date and time analysis or a repository host sync last changed the
    record, conforming to RFC 3339"""
    sources: Dict[str, Optional[Source]] = field(default_factory=dict)
    """The sources of this record's metadata, by URL, such as a PR for a
    manual edit, or an analyzer, whose entry records what its analysis
    applied."""
    dependent: Optional[Dependent] = None
    """Whether ``unfurl cloudmap gc`` may remove the record, and what keeps
    it: ``"owners"`` while a chain of owners leads to it from a record
    without a mark, ``"namespace"`` while the repository its key derives
    from is kept. Set by analysis; a write through Unfurl that isn't from
    analysis clears it."""
    applied: InitVar[object] = None
    """The ``applied`` map of a cloud map written before ``sources`` was keyed
    by analyzer: ignored."""

    def __post_init__(self, applied: object = None):
        self.dependent = as_dependent(self.dependent)
        if isinstance(self.sources, list):
            raise ValueError(
                "discovery.sources is a list, its form before it became a map of "
                "URLs to type references: make each URL a key with no value"
            )
        self.sources = {
            validate_url(url, "Discovery.sources"): (
                entry
                if entry is None or isinstance(entry, Source)
                # without an older form's analyzer version
                else Source(**{k: v for k, v in entry.items() if k != "version"})
            )
            for url, entry in (self.sources or {}).items()
            if not is_old_claim(entry)
        }

    def asdict(self) -> Dict[str, Any]:
        fields = asdict(self)
        fields["sources"] = _sources_asdict(self.sources)
        # exclude empty values
        return {k: v for k, v in fields.items() if v}


def canonical_source(url: str) -> Tuple[str, str]:
    """``url``'s repository, in the form a repository record is keyed by, and
    its path in the repository."""
    repo_url, file_path, _revision = split_git_url(url)
    repo = get_repository_url(repo_url)
    if repo.startswith("git://") and not repo.endswith(".git"):
        # repository keys carry the suffix but references often omit it
        repo += ".git"
    return repo, file_path


def source_names_record(source: str, key: str) -> bool:
    """Whether the source url ``source`` names the record keyed ``key``: is
    its url, or a file in the repository it is."""
    if source == key:
        return True
    # a type's name isn't a url: read as one, ``App@host/org/repo`` would
    # name the repository its package is in
    if not url_scheme(key):
        return False
    # Comparing the strings isn't enough: a record is keyed by the canonical
    # form of its URL, so analyzing ``https://host/repo.git#:f`` yields an
    # artifact keyed ``git://host/repo.git#:f``.
    source_parts = canonical_source(source)
    record_parts = canonical_source(key)
    if source_parts == record_parts:
        return True
    # the record key is the repository that the source is in
    return (
        source_parts[0] == record_parts[0]
        and not record_parts[1]
        and bool(source_parts[1])
    )


_M = TypeVar("_M", bound=Mapping[str, Any])


# use TypeVar to handle TypedDicts
def filter_dict(d: Optional[_M]) -> Optional[_M]:
    """Exclude empty values from a dictionary."""
    if d is None:
        return None
    return cast(_M, {k: v for k, v in d.items() if v})


LifecycleStatus = Literal[
    "wishlist",
    "model",
    "planned",
    "development",
    "alpha",
    "beta",
    "production",
    "maintenance",
    "unmaintained",
    "deprecated",
    "removed",
]


@dataclass
class ScheduledRelease:
    """Scheduled Release for an artifact or service."""

    url: str = ""
    """The URL for this upcoming release"""
    version: Union[str, int, float] = ""
    """Version of the upcoming release"""
    status: Optional[LifecycleStatus] = None
    """The upcoming lifecycle status"""
    effective_date: str = ""
    """The date and time the release will happen (RFC 3339 format)."""

    def __post_init__(self):
        if self.url:
            self.url = validate_url(self.url, "ScheduledRelease.url")


def build_oci_purl(ref: ContainerImageParts) -> str:
    """
    Build a Package URL for an OCI artifact.

    pkg:oci/<name>@<version>?<qualifiers>#<subpath>

    e.g. pkg:oci/static@sha256%3A244fd47e07d10?repository_url=gcr.io/distroless/static&arch=amd64&tag=latest

    Version is the digest and can be omitted.
    The image repository (or namespace) is included in repository_url, not the name.
    """
    purl = f"pkg:oci/{quote(ref.name)}"
    if ref.digest:
        purl += f"@{quote(ref.digest)}"
    purl += "?repository_url=" + quote(ref.registry or "docker.io")
    repository = ref.repository
    if repository:
        purl += f"/{quote(repository)}"
    if ref.tag:
        purl += f"&tag={quote(ref.tag)}"
    return purl


@extensible_dataclass
class Artifact(TypedVersionedRecord):
    url: str
    type: TypeRefs = field(default_factory=TypeRefs)
    """Type identifier from types/artifacts with optional version constraints"""
    contains: TypedUrls = field(default_factory=dict)
    """"Map of URLs of interesting artifacts that this artifact embeds or incorporates."""
    references: TypedUrls = field(default_factory=dict)
    """Map of URLs of interesting artifacts, repositories or services that this artifact may reference when executed or instantiated."""
    instantiates: TypedUrls = field(default_factory=dict)
    """Map of URLs (or labels) of entities this artifact instantiates with optional type constraints."""
    dependencies: TypedUrls = field(default_factory=dict)
    """Software, services, or environment context that the instantiation may depend on. Keys are labels or artifact URLs, values are type constraints of components or capabilities. Non-exhaustive: for example, the type may imply additional requirements or some dependencies might be optional."""
    instantiated_by: TypedUrls = field(default_factory=dict)
    """URLs referencing entries in instantiations with optional type constraints."""
    digest: str = ""
    """Cryptographic digest of the artifact"""
    immutable: bool = False
    """Whether the artifact identifier refers to an artifact that will not change over time"""
    status: Optional[LifecycleStatus] = None
    """Lifecycle status of the artifact"""
    release_schedule: List[ScheduledRelease] = field(default_factory=list)
    """Release schedule information for this artifact"""
    metadata: ArtifactMetadata = field(default_factory=ArtifactMetadata)
    """Human-readable metadata"""
    tags: Optional[List[str]] = None
    """List of available tags for this artifact (e.g., container image tags)"""
    versions: Dict[str, "Artifact"] = field(default_factory=dict)
    """Artifacts that are variants of this artifact (for example, releases or snapshots)"""
    _parent: InitVar[Optional["Artifact"]] = None

    def __post_init__(self, _parent: Optional["Artifact"] = None):
        # Validate pkg URL
        if self.url:
            scheme = url_scheme(self.url)
            if not scheme:
                # a URI template can expand into the scheme (e.g. "{+urlvar}"),
                # so leave it alone -- converting it would escape the expression
                if not has_uri_template(self.url):
                    # migrate old cloudmap format
                    self.url = build_oci_purl(ContainerImageParts.split(self.url))
            elif scheme not in ["pkg", "git"]:
                raise ValueError(f"Artifact.url must be a pkg URL: {self.url!r}")

        if not isinstance(self.metadata, ArtifactMetadata):
            self.metadata = ArtifactMetadata(**(self.metadata or {}))
        if not isinstance(self.type, TypeRefs):
            self.type = TypeRefs(types=self.type)
        self.instantiates = TypeRefs.urls_fromdict(self.instantiates)
        self.dependencies = TypeRefs.urls_fromdict(self.dependencies)
        self.contains = TypeRefs.urls_fromdict(self.contains)
        self.references = TypeRefs.urls_fromdict(self.references)
        if isinstance(self.instantiated_by, list):
            self.instantiated_by = {url: None for url in self.instantiated_by}
        self.instantiated_by = TypeRefs.urls_fromdict(self.instantiated_by)
        self.release_schedule = [
            ScheduledRelease(**item) if isinstance(item, dict) else item
            for item in self.release_schedule
        ]
        # Convert versions dict entries to Artifact instances if they're still dicts
        if self.versions:
            self.versions = self._load_versions()
        self._parent = _parent  # type: ignore  # (don't mark as field to exclude from asdict)

    def get_repository_url(self) -> Optional[str]:
        """If the artifact references a repository, return the git:// URL for that repository."""
        if self.url.startswith("git://"):
            # a "#" inside a URI template expression isn't the fragment
            url = split_url_fragment(self.url)[0]
            if not url.endswith(".git") and not _TRAILING_URI_TEMPLATE.search(url):
                # (an expression can expand into the ".git" suffix)
                url += ".git"
            return url
        return None

    def asdict(self) -> Dict[str, Any]:
        # exclude empty values
        result = {}
        for k, v in asdict(self).items():
            if k == "url":
                continue  # skip url, save as the key instead
            if k == "metadata":
                v = metadata_asdict(self.metadata)
            elif k == "contains":
                v = TypeRefs.urls_asdict(v)
            elif k == "references":
                v = TypeRefs.urls_asdict(v)
            elif k == "type" and v:
                v = v.asdict() if isinstance(v, TypeRefs) else v
            elif k == "instantiates":
                v = TypeRefs.urls_asdict(v)
            elif k == "dependencies":
                v = TypeRefs.urls_asdict(v)
            elif k == "instantiated_by":
                v = TypeRefs.urls_asdict(v)
            elif k == "release_schedule" and v:
                v = [filter_dict(item) for item in v]
            elif k == "versions" and v:
                # `v` is dataclasses.asdict's conversion; serialize the records
                v = {url: rel.asdict() for url, rel in self.versions.items()}
            # exclude empty values and values inherited from parent
            if v and (
                not self._parent or v != getattr(self._parent, k)  # type: ignore
            ):
                result[k] = v
        result.update(self.own_extensions())
        return result


@extensible_dataclass
class Component(TypedVersionedRecord):
    """
    A component that describes relationships (references, instantiates,
    dependencies, instantiated_by) and is identified by URL or label.
    """

    url: str
    type: TypeRefs = field(default_factory=TypeRefs)
    """Type identifier from types/components with optional version constraints"""
    contains: TypedUrls = field(default_factory=dict)
    """Map of URLs of interesting artifacts that this component embeds or incorporates."""
    references: TypedUrls = field(default_factory=dict)
    """Map of URLs of interesting artifacts, repositories or services that this component may reference when executed or instantiated."""
    instantiates: TypedUrls = field(default_factory=dict)
    """Map of URLs (or labels) of entities this component instantiates with optional type constraints."""
    dependencies: TypedUrls = field(default_factory=dict)
    """Software, services, or environment context that this component may depend on. Keys are labels or URLs, values are type constraints of components or capabilities."""
    instantiated_by: TypedUrls = field(default_factory=dict)
    """URLs referencing entries in instantiations with optional type constraints."""
    metadata: CommonMetadata = field(default_factory=CommonMetadata)
    """Human-readable metadata"""
    status: Optional[LifecycleStatus] = None
    """Lifecycle status of the component."""
    versions: Dict[str, "Component"] = field(default_factory=dict)
    """Components that are variants of this component"""
    _parent: InitVar[Optional["Component"]] = None

    def __post_init__(self, _parent: Optional["Component"] = None):
        if self.url:
            self.url = validate_url(self.url, "Component.url")
        if not isinstance(self.metadata, CommonMetadata):
            self.metadata = CommonMetadata(**(self.metadata or {}))
        if not isinstance(self.type, TypeRefs):
            self.type = TypeRefs(types=self.type)
        self.contains = TypeRefs.urls_fromdict(self.contains)
        self.references = TypeRefs.urls_fromdict(self.references)
        self.instantiates = TypeRefs.urls_fromdict(self.instantiates)
        self.dependencies = TypeRefs.urls_fromdict(self.dependencies)
        if isinstance(self.instantiated_by, list):
            self.instantiated_by = {url: None for url in self.instantiated_by}
        self.instantiated_by = TypeRefs.urls_fromdict(self.instantiated_by)
        if self.versions:
            self.versions = self._load_versions()
        self._parent = _parent  # type: ignore  # (don't mark as field to exclude from asdict)

    def asdict(self) -> Dict[str, Any]:
        result = {}
        for k, v in asdict(self).items():
            if k == "url":
                continue  # skip url, save as the key instead
            if k == "metadata":
                v = metadata_asdict(self.metadata)
            elif k == "type" and v:
                v = v.asdict() if isinstance(v, TypeRefs) else v
            elif k == "contains":
                v = TypeRefs.urls_asdict(v)
            elif k == "references":
                v = TypeRefs.urls_asdict(v)
            elif k == "instantiates":
                v = TypeRefs.urls_asdict(v)
            elif k == "dependencies":
                v = TypeRefs.urls_asdict(v)
            elif k == "instantiated_by":
                v = TypeRefs.urls_asdict(v)
            elif k == "versions" and v:
                # `v` is dataclasses.asdict's conversion; serialize the records
                v = {url: c.asdict() for url, c in self.versions.items()}
            # exclude empty values and values inherited from parent
            if v and (
                not self._parent or v != getattr(self._parent, k)  # type: ignore
            ):
                result[k] = v
        result.update(self.own_extensions())
        return result


def get_repository_url(url: str) -> str:
    """Return the git:// URL for the repository without user or fragment"""
    parts = urlparse(normalize_git_url(url))
    user, sep, host = parts.netloc.rpartition("@")
    netloc = host
    if "+" in parts.scheme:
        # remove @revision from VCS location URLs like "git+https" (see https://github.com/spdx/spdx-spec/blob/cfa1b9d08903/chapters/3-package-information.md#3.7)
        return "git://" + netloc + parts.path.partition("@")[0]
    return "git://" + netloc + parts.path


def _match_namespace(path: str, namespace: str) -> bool:
    if not namespace or path == namespace:
        return True
    if not path:
        return False
    # don't match on partial segments
    return path.startswith(os.path.join(namespace, ""))


# Data classes
@dataclass
class Namespace:
    name: str
    path: str
    url: str
    internal_id: Optional[str] = None
    description: str = ""
    thumbnail_url: str = ""
    public: Optional[bool] = None
    shared: List[str] = field(default_factory=list)

    def __post_init__(self):
        if self.url:
            self.url = validate_url(self.url, "Namespace.url")
        if self.thumbnail_url:
            self.thumbnail_url = validate_url(
                self.thumbnail_url, "Namespace.thumbnail_url"
            )


RepositoryStatus = Literal["active", "archived", "moved", "deleted"]

UpstreamRefStatus = Literal[
    "identical",
    "ahead",
    "behind",
    "diverged",
    "unrelated",
    "missing",
    "differs",
    "unknown",
]


class UpstreamRefDict(TypedDict, total=False):
    """How a branch or tag compares with the corresponding ref in an upstream repository."""

    status: Required[UpstreamRefStatus]
    ref: str
    commit: str
    local_commit: str
    merge_base: str
    ahead: int
    behind: int


class UpstreamRefsDict(TypedDict, total=False):
    """How a repository's branches and tags compare with an upstream repository's."""

    branches: Dict[str, UpstreamRefDict]
    tags: Dict[str, UpstreamRefDict]


@dataclass
class UpstreamRef:
    """How a branch or tag compares with the corresponding ref in an upstream repository."""

    status: UpstreamRefStatus
    ref: str = ""
    "Name of the upstream ref, if it differs from this ref's name."
    commit: str = ""
    "Commit of the upstream ref when compared."
    local_commit: str = ""
    "Commit of this repository's ref when compared."
    merge_base: str = ""
    ahead: Optional[int] = None
    "Number of commits on this ref that aren't on the upstream ref."
    behind: Optional[int] = None
    "Number of commits on the upstream ref that aren't on this ref."

    def asdict(self) -> UpstreamRefDict:
        result = UpstreamRefDict(status=self.status)
        if self.ref:
            result["ref"] = self.ref
        if self.commit:
            result["commit"] = self.commit
        if self.local_commit:
            result["local_commit"] = self.local_commit
        if self.merge_base:
            result["merge_base"] = self.merge_base
        if self.ahead is not None:
            result["ahead"] = self.ahead
        if self.behind is not None:
            result["behind"] = self.behind
        return result

    def describe(self) -> str:
        """The status with its commit counts, e.g. ``diverged (ahead 1, behind 3)``."""
        if self.status == "ahead" and self.ahead is not None:
            return f"ahead {self.ahead}"
        if self.status == "behind" and self.behind is not None:
            return f"behind {self.behind}"
        if (
            self.status == "diverged"
            and self.ahead is not None
            and self.behind is not None
        ):
            return f"diverged (ahead {self.ahead}, behind {self.behind})"
        return self.status


def _count_refs(one: str, many: str, refs: Iterable[UpstreamRef]) -> List[str]:
    """``N branches ahead`` for each status of ``refs``, in the statuses' order."""
    counts: Dict[str, int] = {}
    for ref in refs:
        counts[ref.status] = counts.get(ref.status, 0) + 1
    return [
        f"{counts[status]} {one if counts[status] == 1 else many} {status}"
        for status in get_args(UpstreamRefStatus)
        if status in counts and status != "identical"
    ]


@dataclass
class UpstreamRefs:
    """How a repository's branches and tags compare with an upstream repository's."""

    branches: Dict[str, UpstreamRef] = field(default_factory=dict)
    tags: Dict[str, UpstreamRef] = field(default_factory=dict)

    @staticmethod
    def fromdict(refs: Union["UpstreamRefs", UpstreamRefsDict]) -> "UpstreamRefs":
        if isinstance(refs, UpstreamRefs):
            return refs
        return UpstreamRefs(
            branches={k: UpstreamRef(**v) for k, v in refs.get("branches", {}).items()},
            tags={k: UpstreamRef(**v) for k, v in refs.get("tags", {}).items()},
        )

    def asdict(self) -> UpstreamRefsDict:
        result = UpstreamRefsDict()
        if self.branches:
            result["branches"] = {k: v.asdict() for k, v in self.branches.items()}
        if self.tags:
            result["tags"] = {k: v.asdict() for k, v in self.tags.items()}
        return result

    def summary(self, default_branch: str) -> str:
        """One line: ``default_branch``'s status in full, the other refs
        counted by status, e.g. ``main: ahead 1; 2 branches behind; 5 tags missing``."""
        parts: List[str] = []
        default = self.branches.get(default_branch)
        if default and default.status != "identical":
            parts.append(f"{default_branch}: {default.describe()}")
        others = (ref for name, ref in self.branches.items() if name != default_branch)
        parts += _count_refs("branch", "branches", others)
        parts += _count_refs("tag", "tags", self.tags.values())
        return "; ".join(parts) or "up to date"


ProjectStatus = Literal[
    "concept",
    "WIP",
    "suspended",
    "abandoned",
    "active",
    "inactive",
    "unsupported",
    "moved",
]


@extensible_dataclass
class RepositoryMetadata(CommonMetadata):
    """
    Metadata about the repository that isn't stored in the git repository itself but might be provided by the host
    e.g. metadata that found on the repository's GitHub or GitLab project page.
    """

    license_url: str = ""
    issues_url: str = ""
    ci_variables: Optional[dict] = None
    project_status: Optional[ProjectStatus] = None

    def __post_init__(self):
        super().__post_init__()
        if self.license_url:
            self.license_url = validate_url(
                self.license_url, "RepositoryMetadata.license_url"
            )
        if self.issues_url:
            self.issues_url = validate_url(
                self.issues_url, "RepositoryMetadata.issues_url"
            )

    def asdict(self):
        # exclude empty values
        return {**{k: v for k, v in asdict(self).items() if v}, **self.extensions}


@extensible_dataclass
class Repository(CloudMapRecord):
    url: str
    """URL of the repository using the git:// URL scheme"""
    path: str = ""
    """Project path relative to base location of git repositories on the host"""
    initial_revision: str = ""
    "Initial commit of the default branch."
    name: str = ""
    service: Optional[str] = None
    "URL of the service hosting this repository."
    protocols: List[str] = field(default_factory=list)
    internal_id: Optional[str] = None
    "Internal identifier from the repository host (e.g., GitHub repository ID)."
    project_url: str = ""
    metadata: RepositoryMetadata = field(default_factory=RepositoryMetadata)
    mirror_of: Optional[str] = None
    "URL of the original repository if this is a mirror"
    fork_of: Optional[str] = None
    "URL of the original repository if this is a fork"
    private: Optional[bool] = None
    "True if the repository not publicly accessible."
    status: Optional[RepositoryStatus] = None
    "Status of the repository (e.g., active, deleted, archived)."
    moved_to: Optional[str] = None
    "URL of the repository this repository was moved to, if its status is moved."
    default_branch: str = ""
    'The default branch of the repository (e.g. "main").'
    branches: Dict[str, str] = field(default_factory=dict)
    tags: Dict[str, str] = field(default_factory=dict)
    upstream_refs: Dict[str, UpstreamRefs] = field(default_factory=dict)
    "Map of upstream repository URLs to how this repository's refs compare with its."
    contains: TypedUrls = field(default_factory=dict)
    """Map of artifact URLs (for files or directories in the repository) that are useful for characterizing the repository and integrating it with the other resources in the cloud map, with optional type constraints."""

    @property
    def key(self) -> str:
        return self.url

    def __post_init__(self):
        if self.url:
            # url is stored as git:// URL
            self.url = get_repository_url(self.url)
        if self.project_url:
            self.project_url = validate_url(self.project_url, "Repository.project_url")
        if self.mirror_of:
            self.mirror_of = validate_url(self.mirror_of, "Repository.mirror_of")
        if self.fork_of:
            self.fork_of = validate_url(self.fork_of, "Repository.fork_of")
        if self.moved_to:
            self.moved_to = validate_url(self.moved_to, "Repository.moved_to")
        if not isinstance(self.metadata, RepositoryMetadata):
            md = self.metadata
            if isinstance(md, dict) and "avatar_url" in md:
                # migrate deprecated key
                md["thumbnail_url"] = md.pop("avatar_url")
            self.metadata = RepositoryMetadata(**(md or {}))
        self.upstream_refs = {
            validate_url(url, "Repository.upstream_refs"): UpstreamRefs.fromdict(refs)
            for url, refs in self.upstream_refs.items()
        }
        # contains keys are repo-relative file paths (url-parts), not labels
        self.contains = TypeRefs.urls_fromdict(self.contains, keys_are_urls=True)
        # The branch being analyzed, if not the default branch. Not saved: it
        # qualifies the artifact urls and ``contains`` keys an analysis makes.
        self.revision = ""

    def get_current_commit(self) -> str:
        """Return the current commit for the default branch."""
        branch_name = self.default_branch or "main"
        return self.branches.get(branch_name, "")

    def get_metadata(self, directory: "RepositoryDict") -> dict:
        if self.mirror_of and self.mirror_of in directory:
            # merge mirror_of metadata
            return dict(
                directory[self.mirror_of].get_metadata(directory),
                **self.metadata.asdict(),
            )
        return self.metadata.asdict()

    def asdict(self) -> Dict[str, Any]:
        # exclude empty values and skip url, (save as the key instead)
        result: Dict[str, Any] = {}
        for k, v in asdict(self).items():
            if k == "url":
                continue
            if k == "metadata":
                v = metadata_asdict(self.metadata)
            elif k == "contains":
                v = TypeRefs.urls_asdict(v)
            elif k == "upstream_refs":
                # an empty entry is an upstream every ref matched
                v = {url: refs.asdict() for url, refs in self.upstream_refs.items()}
            if v:
                result[k] = v
        result.update(self.own_extensions())
        return result

    def git_url(self, preference=()) -> str:
        "URL to clone the repository using preferred protocol or the first available protocol"
        preference = preference or self.protocols  # match first protocol if not set
        url = self.url[len("git://") :]
        for scheme in preference:
            if scheme in self.protocols:
                if scheme == "ssh":
                    return "git@" + url.replace("/", ":", 1)
                else:
                    return scheme + "://" + url
        return ""

    def artifact_url(self, file_path: str, revision: Optional[str] = None) -> str:
        """URL to reference a file in the repository as an artifact, on
        ``revision`` (by default :attr:`revision`). A mirror's files are
        referenced in the repository it mirrors."""
        if revision is None:
            revision = self.revision
        base = get_repository_url(self.mirror_of) if self.mirror_of else self.url
        return f"{base}#{revision}:{quote(file_path)}"

    def source_url(self) -> str:
        """The url records found by analyzing this repository are discovered
        from: its url, qualified by the branch being analyzed if there is one."""
        return f"{self.url}#{self.revision}" if self.revision else self.url

    def contains_key(self, file_path: str) -> str:
        """The ``contains`` key for ``file_path``: the path itself on the
        default branch, ``#<branch>:<path>`` on the branch being analyzed."""
        return f"#{self.revision}:{file_path}" if self.revision else file_path

    def contains_artifact_url(self, key: str) -> str:
        """The artifact url a ``contains`` key refers to."""
        if key.startswith("#"):
            revision, _, file_path = key[1:].partition(":")
            return self.artifact_url(file_path, revision)
        return self.artifact_url(key, "")

    def _in_revision(self, key: str) -> bool:
        if self.revision:
            return key.startswith(f"#{self.revision}:")
        return not key.startswith("#")

    def match_path(self, path: str) -> bool:
        return _match_namespace(self.path, path)

    @property
    def package_id(self):
        "URL as a package id"
        url = self.url[len("git://") :]
        if url.endswith(".git"):
            return url[:-4]
        return url

    # match url and path?
    # def get_namespace(self, directory) -> Optional[Namespace]:
    #     path.split("/")

    def update_branch(self, repo: "Any", branch: str = ""):
        if not branch:
            branch = self.get_default_branch()
        self.branches[branch] = repo.revision

    def add_notables(
        self,
        notables: List["RepositoryAnalyzer"],
        failed: Sequence[str] = (),
    ) -> None:
        """Replace the ``contains`` entries for the branch being analyzed with
        those of ``notables``, keeping those at or under the ``failed`` paths,
        where analyzers raised. Fragments are ignored."""
        contains = self._notable_entries(notables)
        failed_paths = [path.partition("#")[0] for path in failed]
        for (_, key), type_refs in self.contains.items():
            if not self._in_revision(key):
                contains[key] = type_refs
            elif any(
                _match_namespace(self._contains_path(key), path)
                for path in failed_paths
            ):
                contains.setdefault(key, type_refs)
        self._set_contains(contains)

    @staticmethod
    def _contains_path(key: str) -> str:
        """The file path of the ``contains`` key ``key``, without a fragment."""
        path = key.partition(":")[2] if key.startswith("#") else key
        return path.partition("#")[0]

    def update_notables(self, notables: List["RepositoryAnalyzer"]) -> None:
        """Add or update the ``contains`` entries of ``notables``."""
        contains = {key: type_refs for (_, key), type_refs in self.contains.items()}
        contains.update(self._notable_entries(notables))
        self._set_contains(contains)

    def _notable_entries(
        self, notables: List["RepositoryAnalyzer"]
    ) -> Dict[str, Optional[TypeRefs]]:
        # analyzers contribute entries keyed by repo-relative file path
        contains: Dict[str, Optional[TypeRefs]] = {}
        for n in notables:
            if n.contains is not None:
                # analyzer mapped to multiple entries (e.g. one per workflow file)
                contains.update(n.contains)
            else:
                type_refs = (
                    TypeRefs({n.artifact_type: None}) if n.artifact_type else None
                )
                contains[self.contains_key(n.path)] = type_refs
        return contains

    def _set_contains(self, contains: Dict[str, Optional[TypeRefs]]) -> None:
        # keep entries ordered by path even when an analyzer contributed several,
        # normalizing the file-path keys into ("", url) form
        self.contains = TypeRefs.urls_fromdict(
            {k: contains[k] for k in sorted(contains)}, keys_are_urls=True
        )

    def get_default_branch(self):
        return self.default_branch or "main"


ArtifactDict = Dict[str, Artifact]


@extensible_dataclass
class ServiceMetadata(CommonMetadata):
    """Human-readable metadata about a service."""


@dataclass
class ServicePolicies:
    """Service policies and legal information."""

    terms_of_service: str = ""
    privacy_policy: str = ""

    def __post_init__(self):
        if self.terms_of_service:
            self.terms_of_service = validate_url(
                self.terms_of_service, "ServicePolicies.terms_of_service"
            )
        if self.privacy_policy:
            self.privacy_policy = validate_url(
                self.privacy_policy, "ServicePolicies.privacy_policy"
            )

    def asdict(self) -> Dict[str, Any]:
        # exclude empty values
        return {k: v for k, v in asdict(self).items() if v}


@extensible_dataclass
class Service(TypedVersionedRecord):
    """A service instance."""

    url: str
    """URL of the service"""
    type: TypeRefs = field(default_factory=TypeRefs)
    """Type identifiers from types with optional version constraints"""
    access: Optional[Literal["public", "private", "none", ""]] = ""
    "Access to the service (who can resolve the URL)."
    endpoints: TypedUrls = field(default_factory=dict)
    """Service endpoints"""
    connections: TypedUrls = field(default_factory=dict)
    "Services this service connects to during operation."
    status: Optional[LifecycleStatus] = None
    """Lifecycle status of the service"""
    metadata: ServiceMetadata = field(default_factory=ServiceMetadata)
    policies: ServicePolicies = field(default_factory=ServicePolicies)
    instantiated_by: TypedUrls = field(default_factory=dict)
    """URLs referencing entries in instantiations with optional type constraints."""
    release_schedule: List[ScheduledRelease] = field(default_factory=list)
    """Release schedule information for this service"""
    versions: Dict[str, "Service"] = field(default_factory=dict)
    """Services that are variants of this service (for example, different versions or environments)"""
    _parent: InitVar[Optional["Service"]] = None

    def __post_init__(self, _parent: Optional["Service"] = None):
        if self.url:
            self.url = validate_url(self.url, "Service.url")

        if not isinstance(self.metadata, ServiceMetadata):
            self.metadata = ServiceMetadata(**(self.metadata or {}))
        if not isinstance(self.policies, ServicePolicies):
            self.policies = ServicePolicies(**(self.policies or {}))
        if not isinstance(self.type, TypeRefs):
            self.type = TypeRefs(types=self.type)
        self.release_schedule = [
            ScheduledRelease(**item) if isinstance(item, dict) else item
            for item in self.release_schedule
        ]
        self.endpoints = TypeRefs.urls_fromdict(self.endpoints)
        self.connections = TypeRefs.urls_fromdict(self.connections)
        if isinstance(self.instantiated_by, list):
            self.instantiated_by = {url: None for url in self.instantiated_by}
        self.instantiated_by = TypeRefs.urls_fromdict(self.instantiated_by)
        # Convert versions dict entries to Service instances if they're still dicts
        if self.versions:
            self.versions = self._load_versions()
        self._parent = _parent  # type: ignore # (don't mark as field to exclude from asdict)

    def asdict(self) -> Dict[str, Any]:
        # exclude empty values
        result = {}
        for k, v in asdict(self).items():
            if k == "url":
                continue  # skip url, save as the key instead
            if k == "metadata":
                v = metadata_asdict(self.metadata)
            elif k == "policies":
                v = filter_dict(v)
            elif k == "type" and v:
                v = v.asdict() if isinstance(v, TypeRefs) else v
            elif k == "endpoints":
                v = TypeRefs.urls_asdict(v)
            elif k == "connections":
                v = TypeRefs.urls_asdict(v)
            elif k == "instantiated_by":
                v = TypeRefs.urls_asdict(v)
            elif k == "release_schedule" and v:
                v = [filter_dict(item) for item in v]
            elif k == "versions" and v:
                # `v` is dataclasses.asdict's conversion; serialize the records
                v = {url: svc.asdict() for url, svc in self.versions.items()}

            # exclude empty values and values inherited from parent
            if v and (
                not self._parent or v != getattr(self._parent, k)  # type: ignore
            ):
                result[k] = v
        result.update(self.own_extensions())
        return result


TOSCA_METADATA_EXTENSION = "unfurl.tosca.metadata"
"""Extension property on a `CloudType` holding what an export says about the
TOSCA type that no other cloudmap field carries, e.g. ``implementations``."""


@extensible_dataclass
class CloudType(VersionedRecord):
    """A type definition for artifacts, services, software, or capabilities."""

    name: str
    """Fully-qualified type name with namespace"""
    kind: Literal["component", "artifact", "capability", "facet"]
    source: str = ""
    """Artifact containing type definition"""
    extends: List[str] = field(default_factory=list)
    """List of fully-qualified type names that this type extends"""
    status: Optional[
        Literal["draft", "experimental", "stable", "deprecated", "removed"]
    ] = None
    """Maturity level of the type definition"""
    model: str = ""
    """URL of artifact or service to use as a model for instances of this type"""
    metadata: CommonMetadata = field(default_factory=CommonMetadata)
    """Additional metadata about the type"""
    properties: Optional[Dict[str, Any]] = None
    """JSON Schema describing the properties of instances of this type."""
    contains: TypedUrls = field(default_factory=dict)
    """Map of URLs of interesting artifacts that instances of this type embed or incorporate."""
    references: TypedUrls = field(default_factory=dict)
    """Map of URLs of interesting artifacts, repositories or services that instances of this type may reference."""
    instantiates: TypedUrls = field(default_factory=dict)
    """Map of URLs (or labels) of entities instances of this type instantiate with optional type constraints."""
    dependencies: TypedUrls = field(default_factory=dict)
    """Software, services, or environment context that instances of this type may depend on. Keys are labels or URLs, values are type constraints of components or capabilities."""
    instantiated_by: TypedUrls = field(default_factory=dict)
    """URLs referencing entries in instantiations with optional type constraints."""
    versions: Dict[str, "CloudType"] = field(default_factory=dict)
    """Versions of this type, keyed by a fragment (e.g. ``#v1``) appended to its name."""
    _parent: InitVar[Optional["CloudType"]] = None

    @property
    def key(self) -> str:
        return self.name

    def _version_identity(self, version_key: str) -> Dict[str, str]:
        if not version_key.startswith("#"):
            raise ValueError(
                f"CloudType {self.name} version {version_key!r} must start with '#'"
            )
        url = join_resource_url(self.url, version_key)
        return dict(name=url[len(TYPE_URL_PREFIX) :])

    def _inherited(self) -> Dict[str, Any]:
        return dict(kind=self.kind)

    def __post_init__(self, _parent: Optional["CloudType"] = None):
        self.url = TYPE_URL_PREFIX + self.name
        if self.source:
            self.source = validate_url(self.source, "CloudType.source")
        if self.model:
            self.model = validate_url(self.model, "CloudType.model")
        self.contains = TypeRefs.urls_fromdict(self.contains)
        self.references = TypeRefs.urls_fromdict(self.references)
        self.instantiates = TypeRefs.urls_fromdict(self.instantiates)
        self.dependencies = TypeRefs.urls_fromdict(self.dependencies)
        self.instantiated_by = TypeRefs.urls_fromdict(self.instantiated_by)
        if not isinstance(self.metadata, CommonMetadata):
            self.metadata = CommonMetadata(**(self.metadata or {}))
        if self.versions:
            self.versions = self._load_versions()
        self._parent = _parent  # type: ignore  # (don't mark as field to exclude from asdict)

    def asdict(self) -> Dict[str, Any]:
        result = {}
        parent: Optional[CloudType] = getattr(self, "_parent", None)
        for k, v in asdict(self).items():
            if k == "name" and parent:
                continue  # a version's name is its key in the parent's versions
            if k == "metadata":
                v = metadata_asdict(self.metadata)
            elif k in (
                "contains",
                "references",
                "instantiates",
                "dependencies",
                "instantiated_by",
            ):
                v = TypeRefs.urls_asdict(v)
            elif k == "versions":
                v = {key: version.asdict() for key, version in self.versions.items()}
            # exclude empty values and values inherited from the parent
            if v and (not parent or v != getattr(parent, k)):
                result[k] = v
        result.update(self.own_extensions())
        tosca_metadata = result.get(TOSCA_METADATA_EXTENSION)
        if isinstance(tosca_metadata, dict):
            # a merge can leave its keys in either order
            result[TOSCA_METADATA_EXTENSION] = dict(sorted(tosca_metadata.items()))
        return result


ServiceDict = Dict[str, Service]
ComponentDict = Dict[str, Component]
CloudTypeDict = Dict[str, CloudType]
RepositoryDict = Dict[str, Repository]


T = TypeVar("T", bound="RepositoryAnalyzer")


# maps the "record-type" of a CloudMap pseudo-URL (e.g. "service:https://example.com/")
# to the top-level section of the cloudmap document that the record lives in.
CLOUDMAP_RECORD_TYPES: Dict[str, str] = {
    "repository": "repositories",
    "artifact": "artifacts",
    "component": "components",
    "service": "services",
    "instantiation": "instantiations",
    "type": "types",
}

CLOUDMAP_REF_PREFIX = "cloudmap:"
TYPE_URL_PREFIX = "type:"


def _find_matching_bracket(s: str) -> int:
    """Return the index of the "]" matching the "[" that starts ``s``, or -1.

    Brackets can be nested as long as they are balanced -- the closing "]" is
    the one that matches the opening "[".
    """
    depth = 0
    for i, c in enumerate(s):
        if c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if not depth:
                return i
    return -1


def _split_cloudmap_keys(path: str) -> Optional[List[str]]:
    """Split the ``path`` of a CloudMap pseudo-URL into its keys.

    Keys are separated by "/" but a key delimited by "[" and "]" (an
    ``embedded-ref``) is taken verbatim, so that the "/" and "#" characters of
    a URL or a nested pseudo-URL aren't misread. Undelimited keys are
    percent-decoded.

    Returns None if ``path`` is malformed (unbalanced or misplaced brackets,
    or an empty key).
    """
    keys: List[str] = []
    while path:
        if path.startswith("["):
            end = _find_matching_bracket(path)
            if end < 0:
                return None
            key = path[1:end]
            if not key:
                return None  # an empty key
            rest = path[end + 1 :]
            if rest and not rest.startswith("/"):
                return None  # trailing characters after a delimited key
        else:
            key, sep, remainder = path.partition("/")
            if not key or "[" in key or "]" in key:
                return None  # an empty key or an undelimited bracket
            key = unquote(key)
            rest = sep + remainder
        keys.append(key)
        if not rest:
            return keys
        path = rest[1:]  # skip the "/"
    return None  # empty or trailing "/"


class CloudMapRef(NamedTuple):
    """A CloudMap pseudo-URL split into its parts."""

    cloudmap_url: str
    """The cloudmap document named by ``cloudmap:[<url>]:``, or "" if none."""
    record_type: str
    """A key of :data:`CLOUDMAP_RECORD_TYPES`, e.g. "instantiation"."""
    key: str
    """The record's key within its section."""
    path: List[str]
    """Keys of the element referenced inside the record."""


def split_cloudmap_ref(ref: str) -> Optional[CloudMapRef]:
    """Split a CloudMap pseudo-URL (e.g. ``cloudmap:instantiation:<url>``).

    Returns None if ``ref`` doesn't name a record type or is malformed (see
    :func:`_split_cloudmap_keys`).
    """
    cloudmap_url = ""
    if ref.startswith(CLOUDMAP_REF_PREFIX):
        ref = ref[len(CLOUDMAP_REF_PREFIX) :]
        if ref.startswith("["):
            # the cloudmap document containing the record is named explicitly
            end = _find_matching_bracket(ref)
            # end < 2 is a missing "]" or an empty url
            if end < 2 or not ref[end + 1 :].startswith(":"):
                return None
            cloudmap_url = ref[1:end]
            ref = ref[end + 2 :]
    record_type, sep, rest = ref.partition(":")
    if not sep or not rest or record_type not in CLOUDMAP_RECORD_TYPES:
        return None
    if not rest.startswith("["):
        first = rest.partition("/")[0]
        if ":" in first or "@" in first:
            # opaque-key shorthand: the rest of the reference is the key
            return CloudMapRef(cloudmap_url, record_type, rest, [])
    keys = _split_cloudmap_keys(rest)
    if not keys:
        return None
    return CloudMapRef(cloudmap_url, record_type, keys[0], keys[1:])


class CloudMapView(ABC):
    """Abstract base class for cloudmap views."""

    # --- Look up existing records ---

    @abstractmethod
    def get_artifact(self, url: str) -> Optional["Artifact"]: ...

    @abstractmethod
    def get_service(self, url: str) -> Optional["Service"]: ...

    @abstractmethod
    def get_component(self, url: str) -> Optional["Component"]: ...

    @abstractmethod
    def get_instantiation(self, url: str) -> Optional["Instantiation"]: ...

    @abstractmethod
    def get_type(self, name: str) -> Optional["CloudType"]: ...

    @abstractmethod
    def get_repository(self, r: Union[str, Repository]) -> Optional[Repository]: ...

    # --- Iterate / search records ---

    # A ``type`` filter matches a record declaring that type *or any type
    # that (transitively) extends it*, per the ``types`` section. An empty
    # filter returns every record.

    @abstractmethod
    def find_artifacts(self, type: str = "") -> Iterable["Artifact"]:
        """An empty filter returns all artifacts; otherwise ``type`` and its subtypes."""

    @abstractmethod
    def find_services(self, type: str = "") -> Iterable["Service"]:
        """An empty filter returns all services; otherwise ``type`` and its subtypes."""

    @abstractmethod
    def find_components(self, type: str = "") -> Iterable["Component"]:
        """An empty filter returns all components; otherwise ``type`` and its subtypes."""

    @abstractmethod
    def find_instantiations(self, type: str = "") -> Iterable["Instantiation"]:
        """An empty filter returns all instantiations; otherwise ``type`` and its subtypes."""

    @abstractmethod
    def find_types(self) -> Iterable["CloudType"]: ...

    @abstractmethod
    def find_repositories(self) -> Iterable["Repository"]: ...

    @abstractmethod
    def search(
        self,
        kind: str = "",
        types: Sequence[str] = (),
        filter: Sequence[str] = (),
        exists: Sequence[str] = (),
        any: Sequence[str] = (),
        text: str = "",
        limit: Optional[int] = None,
        key: str = "",
    ) -> Iterator[CloudMapRecord]:
        """The records of section ``kind``, or of every section, that ``GET
        /cloudmap``'s parameters of the same names select, ``types`` being
        its repeated ``type`` and ``any`` its repeated ``any``, including
        changes not saved yet; no more than ``limit`` of them, if given.
        ``key`` selects the records at that key or with a version at it.

        Raises:
            ValueError: For an argument the endpoint answers with a 400 or 422.
        """

    def resolve_cloudmap_url(self, cloudmap_url: str) -> Optional[str]:
        """Convert a CloudMap pseudo-URL to a resolvable (e.g. https://) git URL.

        Handles ``cloudmap:<package_id>`` and ``repository:``, ``artifact:`` and
        ``instantiation:`` references. An instantiation resolves to the
        artifact it is keyed by, but only if that artifact's repository is in
        the cloudmap and not recorded as private; otherwise returns None.
        """
        ref = split_cloudmap_ref(cloudmap_url)
        if ref is None:
            package_id = cloudmap_url
            if package_id.startswith(CLOUDMAP_REF_PREFIX):
                package_id = package_id[len(CLOUDMAP_REF_PREFIX) :]
            return self._resolve_git_url(package_id, False)
        if ref.record_type == "instantiation":
            instantiation = self.get_instantiation(cloudmap_url)
            if instantiation is None:
                return None
            return self._resolve_git_url(instantiation.url, True)
        if ref.record_type in ("repository", "artifact"):
            return self._resolve_git_url(ref.key, False)
        return None

    def _resolve_git_url(self, url: str, public_only: bool) -> Optional[str]:
        # call split_git_url to parse the #fragment
        repo_url, file_path, revision = split_git_url(url)
        repo_record = self.get_repository(repo_url)
        if public_only and (repo_record is None or repo_record.private):
            return None
        clone_url = repo_record.git_url() if repo_record else ""
        if not clone_url:
            clone_url = repo_url.replace("git://", "https://", 1)
        return git_url_join(clone_url, file_path, revision)


RECORD_SECTIONS: Tuple[Tuple[Type[CloudMapRecord], str], ...] = (
    (Repository, "repositories"),
    (Artifact, "artifacts"),
    (Service, "services"),
    (Component, "components"),
    (Instantiation, "instantiations"),
    (CloudType, "types"),
)
"""Each record type, with the top-level cloudmap section it belongs in."""


def section_of(record: "CloudMapRecord") -> str:
    """The top-level cloudmap section ``record`` belongs in.

    Raises:
        TypeError: if ``record`` isn't one of the six record types.
    """
    for record_type, section in RECORD_SECTIONS:
        if isinstance(record, record_type):
            return section
    raise TypeError(f"unsupported cloudmap record type: {type(record).__name__}")


class AnalyzerLogger(Protocol):
    """The logging surface a cloudmap context exposes.

    A real :class:`~unfurl.logs.UnfurlLogger` satisfies this structurally, but
    it is not what analyzers are handed: a `logging.Logger` also reaches
    ``handlers`` (and through them live file objects), ``root``, ``manager``
    and ``removeHandler`` -- none of which trip the sandbox's name policy, so a
    sandboxed analyzer could forge or silence the log that records what it did.
    :class:`~unfurl.cloudmap.provenance.AnalyzerLogFacade` implements this and
    nothing else.
    """

    def trace(self, msg: str, *args: Any, exc_info: Any = None) -> None: ...
    def debug(self, msg: str, *args: Any, exc_info: Any = None) -> None: ...
    def verbose(self, msg: str, *args: Any, exc_info: Any = None) -> None: ...
    def info(self, msg: str, *args: Any, exc_info: Any = None) -> None: ...
    def warning(self, msg: str, *args: Any, exc_info: Any = None) -> None: ...
    def error(self, msg: str, *args: Any, exc_info: Any = None) -> None: ...


class CloudMapWriter(CloudMapView):
    """Read and write cloud map records.

    Shared by the context analyzers are given (:class:`AnalyzerContext`) and
    the store the cloud map's owner uses
    (:class:`unfurl.cloudmap.store.CloudMapStore`). The two differ in what they
    add on top, not in how records are reached.
    """

    _logger: "UnfurlLogger"
    _do_analysis: bool = False

    @property
    def logger(self) -> "AnalyzerLogger":
        """Logger for emitting diagnostic messages during analysis."""
        return self._logger

    @logger.setter
    def logger(self, value: "UnfurlLogger") -> None:
        self._logger = value

    @property
    def do_analysis(self) -> bool:
        """True if cross-referenced URLs should be recursively analyzed (vs.
        recorded as stubs)."""
        return self._do_analysis

    @do_analysis.setter
    def do_analysis(self, value: bool) -> None:
        self._do_analysis = value

    @abstractmethod
    def get_record(self, section: str, key: str) -> Optional["CloudMapRecord"]:
        """Return the record stored under ``section`` and ``key``, if any.

        Use :py:func:`section_of` to get the section for a record in hand --
        that's how a caller holding a freshly built record finds the one it
        would replace, to merge metadata into it for example.
        """

    # --- Add records ---

    @abstractmethod
    def add_record(
        self,
        record: "CloudMapRecord",
        *,
        dependent: Optional[Dependent] = None,
        merge: bool = True,
    ) -> None:
        """Add or replace a record in the cloudmap.
        For :class:`VersionedRecord` (``Artifact`` / ``Service``
        / ``Instantiation``), each entry of ``record.versions`` are
        also added under its own ``obj.url``

        During analysis, a newly built ``record`` is merged into the stored
        record with the same key:

        - It adds the keys the stored record doesn't have, unless a key would
          replace, or go inside, a key it can't change. A list, and a field
          stored whole such as a repository's ``branches``, is one key.
        - It changes or deletes only the keys that this analyzer's earlier
          analysis applied, or that an analyzer sharing one of its ``scopes``
          applied, and the keys no analysis applied that still have their
          default value.
        - Every other key keeps its value: one another analyzer's analysis
          applied, or a person or repository host sync set.
        - Writing the value another analysis applied to a key shares that
          key with it.
        - A record no analysis applied any key to is entirely this
          analyzer's if the URL being analyzed names it.

        A record retrieved from this context (``get_artifact(url)`` etc.),
        changed and added back as the same object has every change applied.
        The analyzer takes over the keys it changed, with the values they
        had before any analysis. ``merge=False`` writes a newly built record
        the same way: the stored record becomes ``record``, whoever set its
        keys. Outside analysis ``merge`` has no effect.

        ``dependent`` marks a record the analysis creates
        (``metadata.discovery.dependent``) for ``unfurl cloudmap gc``:

        - ``"owners"`` keeps it while a chain of owners leads to it from an
          unmarked record. Its owners name it in ``contains`` (a file),
          ``instantiates`` or an instantiation's ``instantiated``, or it
          names them in ``instantiated_by`` or ``source``.
        - ``"namespace"`` keeps it while the repository its key derives from
          is kept: a file in the repository (``<repository>#<rev>:<path>``),
          or a type or component named in its package (``Name@<package>``).
          A record whose key derives from no repository isn't marked, and a
          warning is logged.

        On a record that exists, a mark replaces the one it has, but doesn't
        mark one that has none. Without ``dependent``, a record whose key
        derives from a repository in the store is marked ``"namespace"``, and
        any other is left unmarked or loses its mark.
        """

    @abstractmethod
    def delete_record(self, record: "CloudMapRecord", *, merge: bool = True) -> None:
        """Remove a record from the cloudmap.

        Inverse of :meth:`add_record`: dispatches by concrete type
        and removes the entry from the matching per-section storage.
        For :class:`VersionedRecord` subclasses each entry of
        ``record.versions`` is also removed under its own
        ``obj.url`` so a parent delete cleans up its variants too.
        Implementations should treat missing keys as a no-op rather
        than raising.

        During analysis, deleting a record the analyzer may not delete
        raises :py:class:`~unfurl.util.UnfurlError`. An analyzer may delete:

        - a record its analysis created;
        - a record whose only analysis (an entry in
          ``metadata.discovery.sources`` with ``applied``) is its own, if
          that analysis applied every field the record has, whatever its
          ``dependent`` mark.

        It may not delete a record with versions, a record another analyzer
        wrote during the analysis, a record another analysis applied keys
        to, or a record no analysis applied any key to, such as one a person
        added. ``merge=False`` deletes any record without versions, whoever
        wrote it, as ``add_record(record, merge=False)`` replaces it.
        Outside analysis ``merge`` has no effect.
        """

    def add_image_artifact(self, image: "ContainerImage") -> "Artifact":
        """Add the OCI artifact for ``image``, and its build instantiation, as
        records that exist on their own."""
        from unfurl.cloudmap.oci import create_oci_artifact

        artifact, instantiation, _fetch = create_oci_artifact(image)
        if instantiation:
            self.add_record(instantiation)
        self.add_record(artifact)
        return artifact


class AnalyzerContext(CloudMapWriter):
    """The cloudmap context analyzers see.

    Exposes what custom Analyzer subclasses (possibly loaded in safe mode) need
    to contribute records.
    """

    @abstractmethod
    def analyze_url(
        self,
        url: str,
        analyze: Literal["yes", "no", "save-only", "default"] = "default",
    ) -> Optional["CloudMapRecord"]:
        """Analyze a URL (git repo, pkg: PURL, or service URL) and add the
        resulting record to the cloudmap. Returns the record that was
        added or already existed.

        ``unfurl cloudmap gc`` removes the records the analysis marks
        ``dependent`` once what keeps them is gone (see :py:meth:`add_record`).
        """


class Analyzer:
    """Common base for cloudmap analyzers.

    Each record an analyzer adds or returns is recorded as its analysis, an
    entry in the record's ``metadata.discovery.sources`` keyed by the
    analyzer, listing the keys it applied. The analyzer's next analysis of
    the record undoes what that one applied and the new one doesn't.

    A newly built record is merged into the stored one: the analyzer adds
    keys and changes only the keys its own analyses, or those of an analyzer
    sharing one of its ``scopes``, applied. A stored record retrieved from
    the context, changed and added back, or a record added with
    ``merge=False``, has every change applied. See
    :py:meth:`CloudMapWriter.add_record`.

    An analyzer can delete a record its analysis created, or one whose only
    analysis is its own and applied every field the record has;
    ``delete_record(record, merge=False)`` deletes any
    record without versions. See :py:meth:`CloudMapWriter.delete_record`.
    """

    type: str = ""
    """The type of this analyzer, recorded in the ``type`` of each analysis
    that changes a record. ``cloudmap.artifacts.CloudMapAnalyzer`` if not
    set."""

    version: str = ""
    """This analyzer's version, recorded as the version constraint of its
    ``type`` if it isn't built into Unfurl. A built-in analyzer has Unfurl's
    release version."""

    scopes: Sequence[str] = ()
    """Type names of the scopes this analyzer analyses in: its analysis of a
    record replaces any other analyzer's that shares one of them, as well as
    its own earlier ones. None by default."""

    def set_options(self, options: Mapping[str, JsonValue]) -> None:
        """Receive the ``options`` of this analyzer's ``cloudmaps.analyzers``
        entry, before it analyzes anything. Does nothing by default."""


class RepositoryAnalyzer(Analyzer):
    """
    Base class for plugins that discover notable files or directories in a repository
    -- for example, a Dockerfile, Helm chart, or TOSCA service template.

    Subclasses declare which filenames or directory names they match via the
    ``files`` and ``folders`` class attributes. The ``RepositoryAnalyzer`` walks
    a repository tree, instantiates the appropriate Analyzer subclass for each
    match, and calls ``analyze()`` to produce an ``Artifact`` for the cloud map.

    Attributes:
        files: Filenames that this Analyzer class matches (e.g. ``["Dockerfile"]``).
        folders: Directory names that this Analyzer class matches (e.g. ``["charts"]``).
        artifact_type: The artifact type to assign to matched artifacts (inherited from :class:`Analyzer`).
    """

    artifact_type: str = EntitySchema.GenericFile
    files: Sequence[str] = ()
    folders: Sequence[str] = ()

    def __init__(
        self,
        folder: str,
        file: str,
        digest: str = "",
    ):
        self.folder = "" if folder == "." else folder
        self.file = file
        self.digest = digest
        self.fragment = ""
        # keyed by repo-relative file path; normalized to (label, url) form
        # when merged into a Repository by Repository.add_notables()
        self.contains: Optional[Dict[str, Optional[TypeRefs]]] = None

    def __repr__(self):
        return f"{self.__class__.__name__}(folder={self.folder!r}, file={self.file!r}, digest={self.digest!r})"

    def analyze(
        self, context: AnalyzerContext, repo_info: Repository, root_path: str
    ) -> Optional[Artifact]:
        """Analyze the matched file and return an Artifact for the cloud map.

        Subclasses can override this to extract additional metadata (e.g. parsing
        a Dockerfile to find base images or a Helm Chart.yaml for chart metadata).

        Args:
            directory: The :class:`CloudMapView` performing the analysis.
            repo_info: Repository metadata for constructing artifact URLs.
            root_path: Filesystem path to the repository root (for reading file contents).

        Returns:
            An Artifact instance, or None if analysis determines the file is not relevant.
        """
        context.logger.debug("analyzing %s with %s", self.file, self)
        # Create artifact url from repository URL + file path
        artifact_url = repo_info.artifact_url(self.path)
        return Artifact(url=artifact_url, type=TypeRefs({self.artifact_type: None}))

    @property
    def path(self) -> str:
        """The relative path within the repository, including any URL fragment."""
        if self.file:
            path = os.path.join(self.folder, self.file)
            if self.fragment:
                return path + "#" + self.fragment
            return path
        else:
            return self.folder

    @classmethod
    def _exist_in_folder(cls, folder: str, notables: List["RepositoryAnalyzer"]):
        """Check whether a Analyzer of this class already exists for the given folder."""
        for n in notables:
            if cls is n.__class__ and n.folder == folder:
                return True
        return False

    @classmethod
    def init(
        cls: Type[T],
        folder: str,
        file: str,
        digest: str = "",
    ) -> Optional[T]:
        """Factory method for creating a Analyzer instance.

        Subclasses can override this to conditionally reject a match
        (by returning None) or to customize initialization.
        """
        return cls(folder, file, digest)


class URLAnalyzer(Analyzer):
    """Base class for analyzers that produce records from a URL.

    Whereas :class:`RepositoryAnalyzer` analyzes files/directories inside a git
    repository, ``URLAnalyzer`` subclasses handle URLs directly — for
    example PURL-based references like ``pkg:oci/...``, ``pkg:npm/...``, or
    custom schemes contributed by plugins.

    Subclasses declare which URL-prefix(es) they handle via the
    ``url_schemes`` class attribute (longest-prefix wins, so ``"pkg:oci"``
    beats ``"pkg:"`` for an OCI image). They override two methods:

    - :py:meth:`init_from_url` — factory that parses the URL and returns a
      configured instance, or ``None`` to decline (e.g. malformed input).
    - :py:meth:`analyze_url` — produces an :class:`Artifact` (and any related
      :class:`Instantiation` records via the passed-in :class:`AnalyzerContext`).

    Custom subclasses can be loaded via the ``cloudmaps.analyzers`` config in
    the same way as :class:`RepositoryAnalyzer` subclasses.
    """

    url_schemes: Sequence[str] = ()

    @classmethod
    def init_from_url(cls, url: str, parsed: ParseResult) -> Optional[Self]:
        """Construct an analyzer instance for ``url`` or return ``None`` to decline.

        Override in subclasses. The default implementation returns ``None``,
        meaning the analyzer cannot handle any URL.
        """
        return None

    def analyze_url(self, context: "AnalyzerContext") -> Optional["VersionedRecord"]:
        """Produce an Artifact for the URL this analyzer was constructed with.

        Subclasses can also write related records (Instantiation, Service,
        etc.) directly via ``context.add_*`` methods. The returned
        :class:`Artifact` is added to the cloudmap by the caller; return
        ``None`` if no artifact should be recorded.

        Unfurl adds the returned record without ``dependent``. A record
        this analysis adds with ``dependent="owners"`` needs an owner, such
        as the returned record naming it in ``instantiates``, or in
        ``contains`` if it's a file.
        Otherwise ``unfurl cloudmap gc`` removes it, and the next analysis
        recreates it.
        """
        return None


class PipelineRunAnalyzer(Analyzer):
    """Analyzer for CI pipelines / workflow runs.

    Subclasses are matched by the ``repositories``, ``sources``, and
    ``source_types`` class attributes; an empty attribute acts as a wildcard
    (matches anything). They override :py:meth:`analyze_pipeline_run`.

    Class attributes:
        repositories: Repository urls to match. Matches if any url matches the
            pipeline's repository (or a repository it derives from via
            ``fork_of`` / ``mirror_of``). Empty matches any repository.
        sources: Relative workflow file paths to match, e.g.
            ``".github/workflows/foo.yaml"``. Matches if any path equals the
            pipeline's source. Empty matches any source.
        source_types: :class:`TypeRefs` to match against the source file's type
            references (found in the repository's ``contains`` map or, failing
            that, on the source's :class:`Artifact` record). Matches if any
            entry's type names are all present in the source's type references.
            Empty matches any source type.
    """

    repositories: Sequence[str] = ()
    sources: Sequence[str] = ()
    source_types: Sequence[TypeRefs] = ()

    def analyze_pipeline_run(
        self,
        context: "AnalyzerContext",
        repo_info: "Repository",
        instantiation: "Instantiation",
        obj: Any,
        root_path: str,
    ) -> None:
        """Enrich ``instantiation`` in place.

        Args:
            context: The cloudmap analyzer context (for adding related records).
            repo_info: The Repository the pipeline run belongs to.
            instantiation: The Instantiation record for the pipeline/run.
            obj: The platform pipeline / workflow-run object. Set to ``None``
                when running in safe mode (sandboxed analyzers don't get the
                raw API object).
            root_path: The repository's local working directory, or ``""`` if
                the repository is not cloned locally.
        """


class HostConfig(TypedDict, total=False):
    type: Literal["local", "gitlab", "unfurl.cloud", "github"]
    # not used by local:
    url: Required[str]
    user: str
    password: str
    visibility: str  # "public", "private", "any"
    save_internal: bool  # save repository host internals
    canonical_url: str
    # omitted or null means "hosts/{host.name}" if canonical_url is set, else no
    # branch of its own; set to "" to disable switching branches
    host_branch: Optional[str]


class LocalHostConfig(HostConfig):
    # use when type = local (LocalRepositoryHost)
    clone_root: str  # directory containing the repositories


class CloudMapInputs(TypedDict, total=False):
    host: Required[HostConfig]
    cloudmap: str  # name of cloudmap in the environment
    namespace: str  # filter by namespace
    repository: str  # if set just export this repository (identified by url)
    clone_root: str
    skip_analysis: bool
    force: bool
    host_branch: Optional[str]


__all__ = [
    "VersionedRecord",
    "TypedVersionedRecord",
    # Dataclasses
    "Namespace",
    "RepositoryMetadata",
    "Repository",
    "ServiceMetadata",
    "ServicePolicies",
    "Service",
    "CloudType",
    "CommonMetadata",
    "ArtifactMetadata",
    "Instantiation",
    "Discovery",
    "ScheduledRelease",
    "Artifact",
    "Component",
    # Supporting classes
    "TypeRefs",
    "EntitySchema",
    "ArtifactMappings",
    "CloudMapRecord",
    # TypedDicts
    "TypeRefConstraint",
    "PipelineArtifact",
    "PipelineVariable",
    "PipelineRunProperties",
    "HostConfig",
    "LocalHostConfig",
    "CloudMapInputs",
    # Type aliases
    "TypeRefStatus",
    "TypeRefJson",
    "TypedUrls",
    "LifecycleStatus",
    "RepositoryStatus",
    "ArtifactDict",
    "ServiceDict",
    "ComponentDict",
    "CloudTypeDict",
    "RepositoryDict",
    # Helpers
    "validate_url",
    "filter_dict",
    "join_resource_url",
    "build_oci_purl",
    "get_repository_url",
    # Analyzer base classes & context
    "CloudMapView",
    "Analyzer",
    "RepositoryAnalyzer",
    "URLAnalyzer",
    "AnalyzerContext",
]
