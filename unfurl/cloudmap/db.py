# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""The cloud map document itself: reading, querying and writing ``cloudmap.yaml``.

:py:class:`CloudMapDB` is a standalone view over one document. It knows nothing
about repository hosts or the git repository the document lives in — see
:py:mod:`unfurl.cloudmap` for those.

:py:class:`CloudMapStore` is the interface it shares with
:py:class:`~unfurl.cloudmap.proxy.CloudMapProxy` — what the cloud map's *owner*
uses. Deliberately not in ``cloudmap_defs``, which custom analyzers can import:
this is the interface they must not reach. What they get is a
:py:class:`~unfurl.cloudmap.provenance.ProvenanceTrackingContext` wrapping a
store, implementing
:py:class:`~unfurl.tosca_plugins.cloudmap_defs.AnalyzerContext` and nothing more.
"""

import json
import os
import os.path
import re
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Type,
    Union,
    cast,
)
from abc import abstractmethod
from itertools import islice
from typing_extensions import Literal
from urllib.parse import urljoin, urlparse, unquote

from ..logs import getLogger
from ..merge import _json_pointer_unescape, copy_dict
from ..tosca_plugins.cloudmap_defs import (
    Dependent,
    is_old_claim,
    CloudMapWriter,
    Artifact,
    ArtifactDict,
    CloudMapRecord,
    CloudMapView,
    CloudType,
    CloudTypeDict,
    Component,
    ComponentDict,
    Instantiation,
    Repository,
    RepositoryDict,
    Service,
    ServiceDict,
    CLOUDMAP_RECORD_TYPES,
    RECORD_SECTIONS,
    get_repository_url,
    join_resource_url,
    TYPE_URL_PREFIX,
    split_cloudmap_ref,
)
from ..util import API_VERSION, UnfurlError, UnfurlSchemaError
from ..yamlloader import YamlConfig

if TYPE_CHECKING:
    from . import CloudMap
    from ..localenv import LocalEnv
    from ..repo import GitRepo

logger = getLogger("unfurl")

_Resource = Union[Type[Artifact], Type[Service], Type[Component], Type[Instantiation]]
_RESOURCES: Dict[str, _Resource] = {
    "artifacts": Artifact,
    "services": Service,
    "components": Component,
    "instantiations": Instantiation,
}


def record_of(
    section: str, key: str, payload: Dict[str, Any]
) -> Optional[CloudMapRecord]:
    """The record of ``section`` at ``key``, from ``payload``, identified by
    ``key`` whatever its own ``name`` or ``url`` says, or a repository's
    deprecated ``git``, which only a legacy key without a scheme takes; none,
    logged, where its class refuses its values, and for a section it doesn't
    know."""
    field = {"repositories": "git", "types": "name"}.get(section, "url")
    named = payload.pop(field, key)
    if field == "git" and "://" not in key:
        key = named
    elif named != key:
        logger.warning(
            "cloudmap: %s %s names itself %r, which is ignored", section, key, named
        )
    try:
        if section == "types":
            return CloudType(name=key, **payload)
        if section == "repositories":
            return Repository(url=key, **payload)
        if section in _RESOURCES:
            return _RESOURCES[section](url=key, **payload)
    except (TypeError, ValueError) as e:
        logger.warning("cloudmap: skipping %s %s: %s", section, key, e)
    return None


_basepath = os.path.abspath(os.path.dirname(__file__))

def extends_children(
    types: Mapping[str, Union[CloudType, Mapping[str, object]]],
) -> Dict[str, List[str]]:
    """Reverse the ``extends`` edges of a ``types`` section: parent -> subtypes.

    Accepts either the :class:`CloudType` instances a :class:`CloudMapDB`
    holds or the raw dicts of a parsed cloudmap document, so one adjacency
    serves the local database, the server's in-memory document and the
    proxy's cache alike.

    ``extends`` lists are often pre-flattened to the full ancestor closure
    and name the type itself; that self-edge is dropped so the walk
    terminates.
    """
    children: Dict[str, List[str]] = {}
    for name, parent in _extends_edges(types):
        children.setdefault(parent, []).append(name)
    return children


def extends_parents(
    types: Mapping[str, Union[CloudType, Mapping[str, object]]],
) -> Dict[str, List[str]]:
    """The ``extends`` edges of a ``types`` section: type -> its parents, as
    :func:`extends_children` reads them."""
    parents: Dict[str, List[str]] = {}
    for name, parent in _extends_edges(types):
        parents.setdefault(name, []).append(parent)
    return parents


def _extends_edges(
    types: Mapping[str, Union[CloudType, Mapping[str, object]]],
) -> Iterator[Tuple[str, str]]:
    """Each ``(type, parent)`` in a ``types`` section's ``extends`` lists, but
    a type naming itself."""
    for name, record in types.items():
        if isinstance(record, CloudType):
            parents: Sequence[str] = record.extends
        else:
            raw = record.get("extends")
            if not isinstance(raw, list):
                continue
            parents = [p for p in raw if isinstance(p, str)]
        for parent in parents:
            if parent != name:
                yield name, parent


def subtype_closure(children: Mapping[str, Sequence[str]], type_name: str) -> Set[str]:
    """``type_name`` plus every type that (transitively) extends it.

    ``children`` is the adjacency from :func:`extends_children`.
    ``type_name`` need not have a type record of its own: an unknown name
    matches only itself, which is what keeps a type filter working against
    a document with no ``types`` section.
    """
    return _reachable(children, type_name)


def supertype_closure(parents: Mapping[str, Sequence[str]], type_name: str) -> Set[str]:
    """``type_name`` plus every type it (transitively) extends, ``parents``
    being the adjacency from :func:`extends_parents`. An unknown name is
    itself only."""
    return _reachable(parents, type_name)


def _reachable(adjacency: Mapping[str, Sequence[str]], start: str) -> Set[str]:
    """``start`` and every name ``adjacency`` leads to from it."""
    names = {start}
    queue = [start]
    while queue:
        for name in adjacency.get(queue.pop(), ()):
            if name not in names:
                names.add(name)
                queue.append(name)
    return names


def _declares_type(record: Any, type_names: Set[str]) -> bool:
    """True when the record's ``type`` typeRef object declares one of
    ``type_names`` as a key."""
    if not isinstance(record, dict):
        return False
    type_ref = record.get("type")
    return isinstance(type_ref, dict) and any(k in type_names for k in type_ref)


def _pointer_tokens(path: str) -> List[str]:
    """Parse a JSON Pointer (RFC 6901) into unescaped reference tokens.

    A leading ``/`` is optional.

    Raises:
        ValueError: If the path is empty or has an empty segment.
    """
    if not path.startswith("/"):
        path = "/" + path
    tokens = [t.replace("~1", "/").replace("~0", "~") for t in path.split("/")[1:]]
    if not tokens or not all(tokens):
        raise ValueError(f"path {path!r} needs non-empty segments")
    return tokens


FilterTerm = Tuple[List[str], Any, str]
"""A parsed ``filter`` term: the path's reference tokens, the value, and the
operator, one of ``"eq"``, ``"ne"``, ``"prefix"``, ``"not-prefix"``,
``"exists"``, ``"missing"``, ``"in"`` and ``"not-in"``. As parsed, a ``<:`` or
``:>`` term is ``"subtypes"`` or ``"supertypes"``, or with ``not-`` before
it, with a list of type names; :func:`_record_matcher` expands it to ``"in"``
or ``"not-in"`` and a set of names. A ``$key`` term has no reference tokens:
it tests the record's key with ``"eq"``, ``"ne"``, ``"prefix"`` or
``"not-prefix"`` and a string."""

_KEY_PATH = "$key"
"""The ``filter`` path that names the record's key."""

_NEGATIONS = {
    "ne": "eq",
    "missing": "exists",
    "not-prefix": "prefix",
    "not-in": "in",
    "not-subtypes": "subtypes",
    "not-supertypes": "supertypes",
}
"""Each operator that is the opposite of another, and that other."""

_OPPOSITES = {**_NEGATIONS, **{op: neg for neg, op in _NEGATIONS.items()}}

_TYPE_OPS = ("subtypes", "supertypes", "not-subtypes", "not-supertypes")
"""The operators of a ``<:`` or ``:>`` term before it's expanded."""

_OPERATORS = (
    ("=", "eq"),
    ("^=", "prefix"),
    ("!=", "ne"),
    ("<:", "subtypes"),
    (":>", "supertypes"),
)
"""Each operator's spelling and name."""

_JSON_DECODER = json.JSONDecoder()

_SPACE = " \t\r\n"


_WILDCARD = ""
"""The reference token a ``*`` segment becomes: every member of an object
and every element of an array. A segment can't be empty, so the empty
string is free to stand for it, as it does in git-sync's ``WILDCARD``."""

_PREFIX_WILDCARD = "\\"
"""The first character of the reference token a ``<prefix>*`` segment
becomes: every member of an object whose key starts with the prefix. A
segment can't hold a backslash, so the character is free to mark one, as it
does in git-sync's ``PREFIX_WILDCARD``."""

_WILDCARD_REFUSED = "a path with `*` can't take an array value, `<:` or `:>`"


def _is_wildcard(token: str) -> bool:
    return token == _WILDCARD or token.startswith(_PREFIX_WILDCARD)


def _wildcard_token(segment: str) -> str:
    """The token of an unquoted path segment: ``*`` is :data:`_WILDCARD`,
    and ``<prefix>*`` a :data:`_PREFIX_WILDCARD` token.

    Raises:
        ValueError: If a ``*`` is anywhere but at the segment's end.
    """
    at = segment.find("*")
    if at == -1:
        return segment
    if segment == "*":
        return _WILDCARD
    if at == len(segment) - 1:
        return _PREFIX_WILDCARD + segment[:at]
    raise ValueError(
        f"path segment {segment!r} can only end with `*`; quote the path for a "
        "key with `*`"
    )


def _query_tokens(path: str, quoted: bool = False) -> List[str]:
    """:func:`_pointer_tokens` for a ``filter`` or ``exists`` path, stripped
    of surrounding whitespace, each segment holding ``*`` a wildcard
    (:func:`_wildcard_token`) unless the path was ``quoted``.

    Raises:
        ValueError: If a segment is empty, holds a ``*`` it can't, or other
            than a wildcard's prefix, holds a ``"`` or ``\\``, which
            git-sync's SQL path syntax can't escape.
    """
    tokens: List[str] = []
    for token in _pointer_tokens(path.strip()):
        if not quoted and "*" in token:
            tokens.append(_wildcard_token(token))
        elif '"' in token or "\\" in token:
            raise ValueError(
                f"path segment {token!r} can't contain a quote or backslash"
            )
        else:
            tokens.append(token)
    return tokens


def _json_literal(raw: str) -> Any:
    """Parse a bare ``filter`` value: ``true``, ``false``, ``null`` and numbers
    keep their type, anything else is a string.

    Raises:
        ValueError: If the value starts with ``{``: address an object's member
            by putting its key in the path instead.
    """
    if raw.startswith("{"):
        raise ValueError(
            "filter value can't be an object: address a member by putting its "
            "key in the path"
        )
    if raw in ("true", "false"):
        return raw == "true"
    if raw == "null":
        return None
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        return raw


class _TermReader:
    """Reads ``filter`` terms from ``text``: one term filling it, or for an
    ``any`` parameter (``in_any``), terms separated by commas."""

    def __init__(self, text: str, in_any: bool) -> None:
        self.text = text
        self.pos = 0
        self.in_any = in_any

    def at_end(self) -> bool:
        """Whether the current term ends here."""
        return self.pos == len(self.text) or (
            self.in_any and self.text[self.pos] == ","
        )

    def skip_space(self) -> None:
        while self.pos < len(self.text) and self.text[self.pos] in _SPACE:
            self.pos += 1

    def take(self, stops: str) -> str:
        """The text up to the first of ``stops`` or the end of the term."""
        if self.in_any:
            stops += ","
        start = self.pos
        while self.pos < len(self.text) and self.text[self.pos] not in stops:
            self.pos += 1
        return self.text[start : self.pos]

    def json(self, what: str) -> Any:
        """The JSON string or array starting here."""
        try:
            value, self.pos = _JSON_DECODER.raw_decode(self.text, self.pos)
        except ValueError as err:
            raise ValueError(
                f"{what} {self.text[self.pos :]!r} is not valid JSON: {err}"
            ) from err
        return value

    def end_term(self, after: str) -> None:
        """Require the term to end here, but for whitespace."""
        self.skip_space()
        if not self.at_end():
            raise ValueError(f"unexpected {self.text[self.pos :]!r} after {after}")

    def operator(self) -> Optional[str]:
        """The operator following a quoted path, or ``None`` at the term's end."""
        for spelling, op in _OPERATORS:
            if self.text.startswith(spelling, self.pos):
                self.pos += len(spelling)
                return op
        self.end_term("a quoted path")
        return None

    def path(self) -> Tuple[str, Optional[str]]:
        """The path, as JSON Pointer text, and the operator after it."""
        if self.text.startswith('"', self.pos):
            pointer = self.json("path")
            return pointer, self.operator()
        return self.bare_path()

    def bare_path(self) -> Tuple[str, Optional[str]]:
        """A bare path, which ends at the term's first ``=``, ``<:`` or
        ``:>``, and the operator there."""
        end = len(self.text)
        if self.in_any and "," in self.text[self.pos :]:
            end = self.text.index(",", self.pos)
        term = self.text[self.pos : end]
        found = [
            (term.find(spelling), spelling, op)
            for spelling, op in (("=", "eq"), ("<:", "subtypes"), (":>", "supertypes"))
            if spelling in term
        ]
        if not found:
            self.pos = end
            return term, None
        at, spelling, op = min(found)
        self.pos += at + len(spelling)
        path = term[:at]
        # "^=" and "!=": the operator's first character ends the bare path
        if op == "eq":
            for suffix, suffixed in (("^", "prefix"), ("!", "ne")):
                if path.endswith(suffix):
                    return path[: -len(suffix)], suffixed
        return path, op

    def value(self, op: str) -> Any:
        """The value after the operator ``op``."""
        if self.text.startswith('"', self.pos) or (
            op != "prefix" and self.text.startswith("[", self.pos)
        ):
            value = self.json("value")
            self.end_term("the value")
            return value
        raw = self.take("")
        # a prefix or a type name is textual, so a bare one is never read as JSON
        return raw if op in ("prefix", "subtypes", "supertypes") else _json_literal(raw)

    def term(self) -> FilterTerm:
        """The term starting here; the reader stops at its end."""
        self.skip_space()
        negated = self.text.startswith("!", self.pos)
        if negated:
            self.pos += 1
        quoted = self.text.startswith('"', self.pos)
        path, op = self.path()
        if path.strip() == _KEY_PATH:
            return self.key_term(op, negated)
        tokens = _query_tokens(path, quoted)
        if op is None:
            return tokens, None, "missing" if negated else "exists"
        if negated and op == "ne":
            raise ValueError("a leading `!` can't negate `!=`; compare with `=`")
        value = self.value(op)
        if op in ("subtypes", "supertypes"):
            value = _type_names(value)
        # a list is an exact array or, from here, type names
        if isinstance(value, list) and any(map(_is_wildcard, tokens)):
            raise ValueError(_WILDCARD_REFUSED)
        return tokens, value, _OPPOSITES[op] if negated else op

    def key_term(self, op: Optional[str], negated: bool) -> FilterTerm:
        """The rest of a ``$key`` term, whose value is text, as a prefix's is."""
        if op is None:
            raise ValueError("`$key` needs an operator: every record has a key")
        if negated and op == "ne":
            raise ValueError("a leading `!` can't negate `!=`; compare with `=`")
        if op not in ("eq", "ne", "prefix"):
            raise ValueError("`$key` takes `=`, `!=` or `^=`")
        value = self.value("prefix")
        return [], value, _OPPOSITES[op] if negated else op


def _type_names(value: Any) -> List[str]:
    """The names a ``<:`` or ``:>`` term's value holds: a string, or a
    non-empty list of strings.

    Raises:
        ValueError: For anything else.
    """
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and not value:
        raise ValueError("a list of type names needs at least one")
    names = value if isinstance(value, list) else [value]
    for name in names:
        if not isinstance(name, str):
            raise ValueError(f"type name {json.dumps(name)} isn't a string")
    return names


def _parse_json_filter(expr: str) -> FilterTerm:
    """Parse a ``filter`` parameter: one term, ``[!]<path>`` or
    ``[!]<path><op><value>``, where the path is a JSON Pointer, bare or in
    double quotes, and ``<op>`` is ``=``, ``!=``, ``^=``, ``<:`` or ``:>``. A
    leading ``!`` negates the term.

    A quoted path or value is a JSON string; a value starting with ``[`` is a
    JSON array, matched exactly, or for ``<:`` and ``:>``, a list of type
    names. A bare path runs to the first ``=``, ``<:`` or ``:>``, and a bare
    value to the end. The path ``$key`` is the record's key, compared as text
    with ``=``, ``!=`` or ``^=``; ``/$key`` is a member named ``$key``. A
    ``*`` segment of an unquoted path steps into every member of an object
    and every element of an array, and a ``<prefix>*`` segment into every
    member of an object whose key starts with the prefix; a ``*`` anywhere
    else in a segment is an error. A path with either can't take an array
    value, ``<:`` or ``:>``. In a quoted path, ``*`` is part of a key.

    Raises:
        ValueError: If the term doesn't parse; the endpoints answer 400.
    """
    try:
        return _TermReader(expr, False).term()
    except ValueError as err:
        raise ValueError(f"filter {expr!r}: {err}") from None


def _parse_any(expr: str) -> List[FilterTerm]:
    """Parse an ``any`` parameter: comma-separated ``filter`` terms, of which
    one has to match. A comma inside a quoted path or value, or an array,
    doesn't end a term; blank terms are dropped.

    Raises:
        ValueError: If a term doesn't parse; the endpoints answer 400.
    """
    reader = _TermReader(expr, True)
    terms: List[FilterTerm] = []
    try:
        while True:
            reader.skip_space()
            if reader.pos >= len(expr):
                return terms
            if not reader.at_end():
                terms.append(reader.term())
            # the term stopped at a comma or the end
            reader.pos += 1
    except ValueError as err:
        raise ValueError(f"any {expr!r}: {err}") from None


def _json_filter_matches(
    record: Any, tokens: List[str], value: Any, op: str = "eq"
) -> bool:
    """Whether ``record`` passes the :data:`FilterTerm` ``(tokens, value, op)``.

    Mirrors what the rust path pushes into SQL: a scalar ``value`` matches if
    the value at the path equals it or is an array containing it, while an
    array ``value`` is an exact match (same elements, same order). With
    ``op="prefix"``, a string value at the path -- or any string element of an
    array there -- has to start with ``value``; with ``op="exists"`` the path
    just has to resolve. ``"ne"`` and ``"missing"`` are the opposites of
    ``"eq"`` and ``"exists"``. A member of an object is addressed by putting
    its key in the path, not by searching the object's values -- postgres
    can't serve that from a GIN index. With ``op="in"``, ``value`` is a set of
    names, and one of the strings a facet on the path counts (the string, an
    array's elements, an object's keys) has to be in it. A path that doesn't
    resolve never matches ``"eq"``, ``"prefix"``, ``"exists"`` or ``"in"``.
    With a :data:`_WILDCARD` in the path, the term matches if it matches at
    any of the values the path reaches (:func:`_values_at`).

    Raises:
        ValueError: For a ``<:`` or ``:>`` term :func:`_record_matcher` hasn't
            expanded.
    """
    if op in _TYPE_OPS:
        raise ValueError(f"the type names of {op} {value!r} aren't expanded")
    if op in _NEGATIONS:
        return not _json_filter_matches(record, tokens, value, _NEGATIONS[op])
    return any(
        _value_matches(current, value, op) for current in _values_at(record, tokens)
    )


def _values_at(current: Any, tokens: List[str]) -> Iterator[Any]:
    """The values ``tokens`` reach from ``current``: a token steps to an
    object's member, a :data:`_WILDCARD` to each member of an object and
    each element of an array, and a :data:`_PREFIX_WILDCARD` token to each
    member of an object whose key starts with its prefix."""
    if not tokens:
        yield current
        return
    token, rest = tokens[0], tokens[1:]
    if token == _WILDCARD:
        children = current.values() if isinstance(current, dict) else current
        if isinstance(current, (dict, list)):
            for child in children:
                yield from _values_at(child, rest)
    elif token.startswith(_PREFIX_WILDCARD):
        if isinstance(current, dict):
            prefix = token[len(_PREFIX_WILDCARD) :]
            for key, child in current.items():
                if isinstance(key, str) and key.startswith(prefix):
                    yield from _values_at(child, rest)
    elif isinstance(current, dict) and token in current:
        yield from _values_at(current[token], rest)


def _value_matches(current: Any, value: Any, op: str) -> bool:
    """Whether ``current``, the value at a term's path, passes the
    unnegated operator ``op`` with ``value``."""
    if op == "in":
        values = current if isinstance(current, (list, dict)) else [current]
        return any(isinstance(v, str) and v in value for v in values)
    if op == "exists":
        # the path resolved -- a null or an empty container counts, only a
        # missing path doesn't
        return True
    if op == "prefix":
        # strings only: a number never matches a prefix, matching postgres'
        # `starts with` and the sqlite clause's `jq.type = 'text'` guard
        candidates = current if isinstance(current, list) else [current]
        return any(isinstance(c, str) and c.startswith(value) for c in candidates)
    if isinstance(value, list):
        return current == value
    if isinstance(current, list):
        return value in current
    return current == value


_ASCII_LOWER = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"
)


def _search_text(text: str) -> str:
    """``text``, a ``text`` parameter, with its ASCII letters lowered, under
    the rules git-sync's ``RecordQuery::text`` has.

    Raises:
        ValueError: For a text over 256 characters, with a line break or a
            NUL, or without 3 letters or digits in a row.
    """
    if len(text) > 256:
        raise ValueError(
            f"can't search for {text[:256]!r}...: it's longer than 256 characters"
        )
    if "\n" in text or "\0" in text:
        raise ValueError(f"can't search for {text!r}: it has a line break or a NUL")
    runs = "".join(c if c.isalnum() else " " for c in text).split()
    if max((len(run) for run in runs), default=0) < 3:
        raise ValueError(
            f"can't search for {text!r}: it needs 3 letters or digits in a row"
        )
    return text.translate(_ASCII_LOWER)


_DATA_KEY = re.compile(r"[^A-Za-z0-9_]")


def _has_text(value: Any, text: str, keys: bool) -> bool:
    """Whether ``text`` is in a string in ``value``, its ASCII letters
    lowered, or with ``keys``, in an object key that is data rather than a
    field name: one with a character outside ``[A-Za-z0-9_]``."""
    if isinstance(value, str):
        return text in value.translate(_ASCII_LOWER)
    if isinstance(value, list):
        return any(_has_text(item, text, keys) for item in value)
    if isinstance(value, dict):
        return any(
            (
                keys
                and isinstance(name, str)
                and _DATA_KEY.search(name) is not None
                and text in name.translate(_ASCII_LOWER)
            )
            or _has_text(item, text, keys)
            for name, item in value.items()
        )
    return False


def _record_has_text(key: str, record: Any, text: str) -> bool:
    """Whether ``text`` is in the record's ``key``, its data keys outside its
    own ``type``, or its string values, as git-sync's ``record_text`` holds
    them."""
    if text in key.translate(_ASCII_LOWER):
        return True
    if isinstance(record, dict) and "type" in record:
        rest = {name: value for name, value in record.items() if name != "type"}
        return _has_text(rest, text, True) or _has_text(record["type"], text, False)
    return _has_text(record, text, True)


def _version_key(section: str, record_key: str, version: str) -> str:
    """The key of the version at ``version`` of the record at ``record_key``."""
    if section == "types":
        # a type's key is its name, and its url is the name with a "type:" scheme
        url = join_resource_url(TYPE_URL_PREFIX + record_key, version)
        return url[len(TYPE_URL_PREFIX) :]
    return join_resource_url(record_key, version)


def _record_keys(section: str, record_key: str, record: Any) -> Iterator[str]:
    """The record's key, then its versions' keys."""
    yield record_key
    versions = record.get("versions") if isinstance(record, dict) else None
    if isinstance(versions, dict):
        for version in versions:
            if isinstance(version, str) and version:
                yield _version_key(section, record_key, version)


def _record_has_key(section: str, record_key: str, record: Any, key: str) -> bool:
    """Whether ``key`` is the record's key or one of its versions' keys."""
    return key in _record_keys(section, record_key, record)


def _term_matches(section: str, record_key: str, record: Any, term: FilterTerm) -> bool:
    """Whether the record at ``record_key`` passes ``term``. A ``$key`` term
    matches if the record's key or one of its versions' keys does, and its
    negation if none does."""
    tokens, value, op = term
    if tokens:
        return _json_filter_matches(record, tokens, value, op)
    if op in _NEGATIONS:
        return not _term_matches(
            section, record_key, record, ([], value, _NEGATIONS[op])
        )
    keys = _record_keys(section, record_key, record)
    if op == "prefix":
        return any(key.startswith(value) for key in keys)
    return value in keys


def _record_matcher(
    types: Mapping[str, Union[CloudType, Mapping[str, object]]],
    type_names: Sequence[str],
    filter_exprs: Sequence[str],
    exists_paths: Sequence[str] = (),
    text: Optional[str] = None,
    any_exprs: Sequence[str] = (),
    key: str = "",
) -> Optional[Callable[[str, str, Any], bool]]:
    """Build the record predicate, taking a record's section, key and value,
    for the shared selection parameters.

    One construction serves ``/cloudmap``, ``/cloudmap/facets`` and
    :py:meth:`CloudMapStore.search` so the ``type`` and ``filter`` semantics
    (and any future extension of them) can't drift between them. ``types``
    is the ``types`` section the ``type`` parameter's subtypes come from.
    ``type_names`` repeats too, but a record declaring any one of them, or
    a subtype of one, matches, as the rust fast-path's ``type_names`` does.
    ``filter`` repeats: every expression must match, each independently
    (two filters may be satisfied by different elements of the same array)
    -- mirroring the ANDed SQL clauses the rust fast-path emits. Each of
    ``exists_paths`` is a path that has to exist in the record, and ``text``,
    if given, has to be in its text (:func:`_record_has_text`). Each of ``any_exprs``
    is an ``any`` parameter, whose terms OR together; the parameters AND
    with each other and the rest. A ``<:`` or ``:>`` term's names expand
    through ``types`` once, here. With ``key``, only the records at that
    key or with a version at it match (:func:`_record_has_key`). Returns
    ``None`` when nothing filters, which callers can use to keep their
    unfiltered fast paths.

    Raises:
        ValueError: If a filter or ``any`` expression doesn't parse, or
            ``text`` can't be searched for (the endpoints return either as a
            400).
    """
    search = _search_text(text) if text else None
    declared: Optional[Set[str]] = None
    names = [name for name in type_names if name]
    if names:
        children = extends_children(types)
        declared = set().union(*(subtype_closure(children, name) for name in names))
    json_filters: List[FilterTerm] = [
        _parse_json_filter(expr) for expr in filter_exprs if expr.strip()
    ]
    for path in exists_paths:
        if path.strip():
            try:
                json_filters.append((_query_tokens(path), None, "exists"))
            except ValueError as err:
                raise ValueError(f"exists {path!r}: {err}") from None
    groups = [terms for terms in map(_parse_any, any_exprs) if terms]
    if declared is None and not json_filters and not groups and search is None:
        if not key:
            return None
    expand = _TypeExpander(types)
    json_filters = [expand(term) for term in json_filters]
    groups = [[expand(term) for term in terms] for terms in groups]

    def _matches(section: str, record_key: str, record: Any) -> bool:
        if key and not _record_has_key(section, record_key, record, key):
            return False
        if declared is not None and not _declares_type(record, declared):
            return False
        if search is not None and not _record_has_text(record_key, record, search):
            return False
        return all(
            _term_matches(section, record_key, record, term) for term in json_filters
        ) and all(
            any(_term_matches(section, record_key, record, term) for term in group)
            for group in groups
        )

    return _matches


class _TypeExpander:
    """Expands a ``<:`` or ``:>`` term's names through ``types``' ``extends``
    edges, which it reads the first time a term needs them."""

    def __init__(
        self, types: Mapping[str, Union[CloudType, Mapping[str, object]]]
    ) -> None:
        self.types = types
        self.adjacency: Dict[str, Dict[str, List[str]]] = {}

    def __call__(self, term: FilterTerm) -> FilterTerm:
        tokens, names, op = term
        if op not in _TYPE_OPS:
            return term
        direction = _NEGATIONS.get(op, op)
        if direction not in self.adjacency:
            edges = extends_children if direction == "subtypes" else extends_parents
            self.adjacency[direction] = edges(self.types)
        adjacency = self.adjacency[direction]
        expanded = set().union(*(_reachable(adjacency, name) for name in names))
        return tokens, frozenset(expanded), "in" if op == direction else "not-in"


def _uses_types(filter_exprs: Sequence[str], any_exprs: Sequence[str]) -> bool:
    """Whether a ``filter`` or ``any`` expression has a ``<:`` or ``:>`` term,
    which needs the ``types`` section to expand."""
    terms = [_parse_json_filter(expr) for expr in filter_exprs if expr.strip()]
    terms += [term for expr in any_exprs for term in _parse_any(expr)]
    return any(op in _TYPE_OPS for _, _, op in terms)


class CloudMapStore(CloudMapWriter):
    """A store of cloud map records, belonging to a :py:class:`CloudMap`."""

    __cloudmap: Optional["CloudMap"] = None

    def set_cloudmap(self, cloudmap: "CloudMap") -> None:
        """Attach this store to the cloud map that owns it.

        Assigned here rather than by the caller because ``__cloudmap`` is
        name-mangled to this class, so nothing outside it can reach the
        cloud map through a store.
        """
        self.__cloudmap = cloudmap

    def analyze_url(
        self,
        url: str,
        analyze: Literal["yes", "no", "save-only", "default"] = "default",
    ) -> Optional[CloudMapRecord]:
        """Analysis needs to clone and inspect repositories, so it is the
        owning cloud map's job; a store that isn't attached to one can only
        keep records."""
        if self.__cloudmap is None:
            raise UnfurlError(
                f"{type(self).__name__} is not attached to a cloudmap, so it "
                "cannot analyze urls"
            )
        return self.__cloudmap.analyze_url(url, analyze)

    def records(self) -> Iterator[CloudMapRecord]:
        """Every record in every section. Version variants are left out:
        they're stored under their parent, which is what gets added and
        removed."""
        for records in (
            self.find_repositories(),
            self.find_artifacts(),
            self.find_components(),
            self.find_services(),
            self.find_instantiations(),
            self.find_types(),
        ):
            for record in records:
                if not getattr(record, "_parent", None):
                    yield record

    def find_by_source(self, url: str) -> Dict[Tuple[str, str], CloudMapRecord]:
        """Every record the analyzer ``url`` analysed (one of its
        ``metadata.discovery.sources``), by ``(record type, key)``."""
        found: Dict[Tuple[str, str], CloudMapRecord] = {}
        for record in self.records():
            discovery = getattr(getattr(record, "metadata", None), "discovery", None)
            if discovery and url in discovery.sources:
                found[(type(record).__name__, record.key)] = record
        return found

    @abstractmethod
    def save(self, msg: str = "", commit: bool = True) -> Any:
        """Persist the records added so far, describing them with ``msg``.

        ``commit`` asks a store whose repository is owned elsewhere -- a
        server-backed one -- to commit them rather than leave them staged. A
        local document is committed by its owner (see
        :py:meth:`unfurl.cloudmap.CloudMap.save`), so it ignores this.
        """


def drop_old_discovery(document: object) -> None:
    """Drop from each record of the cloud map ``document``, and its versions,
    the ``metadata.discovery`` an older form wrote: a top-level ``applied``,
    the analyzer claims of the typed URLs ``sources`` were before it was
    keyed by analyzer, and the ``version`` of a ``sources`` entry. A
    ``dependent: true`` becomes ``"owners"``, and ``false`` is dropped.

    Must match ``drop_old_discovery`` in ``rust/git-sync/src/formats/cloudmap.rs``.
    """
    if not isinstance(document, dict):
        return
    for _, section in RECORD_SECTIONS:
        records = document.get(section)
        if isinstance(records, dict):
            for record in records.values():
                _drop_old_record_discovery(record)


def _drop_old_record_discovery(record: object) -> None:
    if not isinstance(record, dict):
        return
    metadata = record.get("metadata")
    discovery = metadata.get("discovery") if isinstance(metadata, dict) else None
    if isinstance(discovery, dict):
        discovery.pop("applied", None)
        if discovery.get("dependent") is True:
            discovery["dependent"] = "owners"
        elif discovery.get("dependent") is False:
            del discovery["dependent"]
        sources = discovery.get("sources")
        if isinstance(sources, dict):
            for key in [k for k, v in sources.items() if is_old_claim(v)]:
                del sources[key]
            for entry in sources.values():
                if isinstance(entry, dict):
                    entry.pop("version", None)
    versions = record.get("versions")
    if isinstance(versions, dict):
        for version in versions.values():
            _drop_old_record_discovery(version)


class CloudMapDB(CloudMapStore):
    """
    Loads the cloudmap yaml file
    """

    DEFAULT_NAME = "cloudmap.yml"

    def __init__(self, path=".", contents=None, validate: bool = True) -> None:
        self._load(path, contents, validate)

    @staticmethod
    def _normalize_url(url: str, section: str) -> Tuple[str, str, List[str]]:
        """Normalize a reference to a record to a key in the cloudmap database.

        Records can be referenced by a JSON-pointer-style url fragment
        (e.g. ``#/artifacts/<key>``) or by a CloudMap pseudo-URL that names the
        record's type (e.g. ``service:https://example.com/``). Both forms can be
        followed by a path of keys into the record and a pseudo-URL can name the
        cloudmap document that contains the record:

        .. code-block::

          #/instantiations/https:~1~1pipeline.com~1myrepo~134/instantiated
          instantiation:[https://pipeline.com/myrepo/34]/instantiated
          cloudmap:[git://github.com/cloudmap.git#:cloudmap.yaml]:service:[https://unfurl.cloud#1.2]

        Keys delimited with "[" and "]" are used verbatim; undelimited keys are
        percent-decoded (they have to escape "/" and "#").

        As a shorthand, psuedo-urls with only the initial record key do not need to be "[]" delimited:
        if the key is undelimited and contains a ":" or an "@", the
        entire remainder is returned as the key verbatim.

        Args:
            url: The reference to normalize. A reference that is neither form
                above is a key already, as is a malformed pseudo-URL (one with
                unbalanced brackets or empty keys); it is returned unchanged.
            section: The top-level section of the cloudmap document that the
                record lives in (e.g. "services").

        Returns:
            A ``(cloudmap_url, key, path)`` tuple, where ``cloudmap_url`` is the
            url of the cloudmap document given by the ``cloudmap:`` prefix (as in
            ``cloudmap:[<cloudmap_url>]:service:<key>``) or "" when the reference
            doesn't name one and so refers to this cloudmap; ``key`` is the
            record's key within ``section``; and ``path`` are the keys of the
            element referenced inside the record, empty when the reference names
            the whole record.
        """
        prefix = f"#/{section}/"
        if url.startswith(prefix):
            keys = [_json_pointer_unescape(k) for k in url[len(prefix) :].split("/")]
            return "", keys[0], keys[1:]
        parsed = split_cloudmap_ref(url)
        if not parsed or CLOUDMAP_RECORD_TYPES[parsed.record_type] != section:
            return "", url, []
        return parsed.cloudmap_url, parsed.key, parsed.path

    def _matches_cloudmap_url(self, cloudmap_url: str) -> bool:
        """Return True if ``cloudmap_url`` refers to this cloudmap document.

        An empty url means the reference didn't name a document, so it refers
        to this one. Otherwise the url has to resolve to where this cloudmap
        came from (``self.path``):

        * a cloudmap loaded from a file matches a "file:" url or a plain path
          -- relative ones resolve against the cloudmap's directory -- naming
          that file or the directory containing it. Other schemes (e.g. a
          "git:" url) can't be matched against a local path, so they are
          treated as another cloudmap.
        * a cloudmap identified by a url (e.g. one a :class:`CloudMapProxy`
          mirrors) matches that url, or a relative url resolving to it.
        """
        if not cloudmap_url:
            return True
        if not self.path:
            return False  # this cloudmap isn't identified by a path or a url
        if cloudmap_url == self.path:
            return True
        if urlparse(self.path).scheme not in ("", "file"):
            # this cloudmap is identified by a url, not a local file
            return urljoin(self.path, cloudmap_url) == self.path
        parsed = urlparse(cloudmap_url)
        if parsed.scheme not in ("", "file") or parsed.netloc not in ("", "localhost"):
            return False
        if not parsed.path:
            return False  # a bare fragment or query isn't a document url
        # a "file:" url percent-encodes characters a bare path spells out
        path = unquote(parsed.path) if parsed.scheme == "file" else parsed.path
        referenced = os.path.join(os.path.dirname(self.path), path)
        if os.path.isdir(referenced):
            referenced = os.path.join(referenced, os.path.basename(self.path))
        # this cloudmap's path can be relative too (e.g. a path in a repository)
        return os.path.abspath(referenced) == os.path.abspath(self.path)

    def _get_key(self, url: str, section: str) -> Optional[str]:
        """Return the key of the record in ``section`` that ``url`` refers to.

        Returns None if the reference is to a record in another cloudmap
        document. A path of keys into the record is discarded -- the getters
        return whole records.
        """
        cloudmap_url, key, _path = self._normalize_url(url, section)
        if not self._matches_cloudmap_url(cloudmap_url):
            return None
        return key

    def get_repository(self, r: Union[str, Repository]) -> Optional[Repository]:
        """Get a repository by its key (URL)."""
        if isinstance(r, Repository):
            url = r.url
        else:
            key = self._get_key(r, "repositories")
            if key is None:
                return None
            url = get_repository_url(key)
        found = self.repositories.get(url)
        if not found and not url.endswith(".git"):
            # package ids don't have .git suffix, try adding it
            return self.repositories.get(url + ".git")
        return found

    def get_artifact(self, url: str) -> Optional[Artifact]:
        key = self._get_key(url, "artifacts")
        return self.artifacts.get(key) if key is not None else None

    def get_service(self, url: str) -> Optional[Service]:
        key = self._get_key(url, "services")
        return self.services.get(key) if key is not None else None

    def get_component(self, url: str) -> Optional[Component]:
        key = self._get_key(url, "components")
        return self.components.get(key) if key is not None else None

    def get_instantiation(self, url: str) -> Optional[Instantiation]:
        key = self._get_key(url, "instantiations")
        return self.instantiations.get(key) if key is not None else None

    def get_type(self, name: str) -> Optional[CloudType]:
        key = self._get_key(name, "types")
        return self.types.get(key) if key is not None else None

    def get_record(self, section: str, key: str) -> Optional[Any]:
        """Look up a record by ``(section, key)``.

        Use :py:func:`~unfurl.tosca_plugins.cloudmap_defs.section_of` for the
        section when you have a record rather than a section name.
        """
        return getattr(self, section, {}).get(key)

    def add_record(
        self,
        record: CloudMapRecord,
        *,
        dependent: Optional[Dependent] = None,
        merge: bool = True,
    ) -> None:
        if isinstance(record, Repository):
            self.repositories[record.url] = record
        elif isinstance(record, Artifact):
            self.artifacts[record.url] = record
            for art in record.versions.values():
                self.artifacts[art.url] = art
        elif isinstance(record, Service):
            self.services[record.url] = record
            for svc in record.versions.values():
                self.services[svc.url] = svc
        elif isinstance(record, Component):
            self.components[record.url] = record
            for comp in record.versions.values():
                self.components[comp.url] = comp
        elif isinstance(record, Instantiation):
            # Instantiation.__post_init__ auto-generates `url` when not
            # set, so reading record.url is safe here.
            self.instantiations[record.url] = record
            for inst in record.versions.values():
                self.instantiations[inst.url] = inst
        elif isinstance(record, CloudType):
            self.types[record.name] = record
            for version in record.versions.values():
                self.types[version.name] = version
        else:
            raise TypeError(
                f"unsupported cloudmap record type: {type(record).__name__}"
            )

    def delete_record(self, record: CloudMapRecord, *, merge: bool = True) -> None:
        """Remove ``record`` (and any version variants) from the
        appropriate section. Missing keys are silently ignored.
        Inverse of :meth:`add_record`.
        """
        if isinstance(record, Repository):
            self.repositories.pop(record.url, None)
        elif isinstance(record, Artifact):
            self.artifacts.pop(record.url, None)
            for art in record.versions.values():
                self.artifacts.pop(art.url, None)
        elif isinstance(record, Service):
            self.services.pop(record.url, None)
            for svc in record.versions.values():
                self.services.pop(svc.url, None)
        elif isinstance(record, Component):
            self.components.pop(record.url, None)
            for comp in record.versions.values():
                self.components.pop(comp.url, None)
        elif isinstance(record, Instantiation):
            self.instantiations.pop(record.url, None)
            for inst in record.versions.values():
                self.instantiations.pop(inst.url, None)
        elif isinstance(record, CloudType):
            self.types.pop(record.name, None)
            for version in record.versions.values():
                self.types.pop(version.name, None)
        else:
            raise TypeError(
                f"unsupported cloudmap record type: {type(record).__name__}"
            )

    @staticmethod
    def make_empty_cloudmap() -> Dict[str, Any]:
        """Return a new cloudmap document with the default structure."""
        return {
            "apiVersion": API_VERSION,
            "kind": "CloudMap",
            "metadata": {},
            "repositories": {},
            "artifacts": {},
            "services": {},
            "components": {},
            "instantiations": {},
            "types": {},
        }

    @classmethod
    def resolve_file(cls, path: str, project_root: Optional[str] = None) -> str:
        """The absolute path of the cloudmap file ``path`` names, relative to
        ``project_root`` if given, else to the current directory: ``path``,
        or for a directory, :py:attr:`DEFAULT_NAME` in it."""
        if project_root and not os.path.isabs(path):
            path = os.path.join(project_root, path)
        path = os.path.abspath(path)
        if os.path.isdir(path):
            return os.path.join(path, cls.DEFAULT_NAME)
        return path

    def _load(self, path: str, contents=None, validate: bool = True) -> None:
        if contents is None:
            path = self.resolve_file(path)
            contents = self.make_empty_cloudmap()  # if path doesn't exist
            config_path = path
        else:
            # the cloudmap was already loaded, ``path`` only says where from
            # (it might not even be a local file, e.g. a CloudMapCache's url)
            config_path = None
        # validated below, once what an older form wrote is dropped
        self.config = YamlConfig(
            contents,
            config_path,
            False,
            schema=os.path.join(_basepath, "cloudmap-schema.json"),
        )
        for document in (self.config.config, self.config.expanded):
            drop_old_discovery(document)
        if validate and "no_jsonschema_check" not in (
            os.getenv("UNFURL_VALIDATION_MODE") or ""
        ):
            errors = self.config.validate(self.config.expanded)
            if errors:
                where = f" at {config_path}" if config_path else ""
                raise UnfurlSchemaError(
                    f"Unable to load yaml config{where}: JSON Schema validation "
                    f"failed: {errors[0]}",
                    errors,
                    self.config.config,
                )
        # Cloudmap URLs can be very long; prevent ruamel.yaml from using
        # explicit key syntax ("? key\n:") by raising the simple key limit.
        self.config.yaml.emitter.MAX_SIMPLE_KEY_LENGTH = 1024
        # where this cloudmap lives, so references to another one can be
        # distinguished from references to this one (see _matches_cloudmap_url)
        self.path: str = self.config.path or path
        db = self.config.config
        assert isinstance(db, dict)
        self._load_document(cast(Dict[str, Any], db))

    def _load_document(self, db: Dict[str, Any]) -> None:
        """Build the records of each section from the cloudmap document ``db``,
        which is kept unchanged as :py:attr:`db`."""
        # records mustn't share containers with `db`: `save` compares against it
        source = copy_dict(db)
        self._skipped: Dict[str, Set[str]] = {}
        self.metadata = cast(Dict[str, Any], source.get("metadata") or {})

        # Load types first (may be augmented during notable migration)
        types = cast(Dict, source.get("types") or {})
        self.types: CloudTypeDict = {}
        for name, t in types.items():
            cloud_type = (
                t if isinstance(t, CloudType) else self._record_of("types", name, t)
            )
            if isinstance(cloud_type, CloudType):
                self.types[name] = cloud_type
                # add versions to top level for easy lookup by name#version
                for version in cloud_type.versions.values():
                    self.types[version.name] = version

        # Load artifacts (may be augmented during notable migration)
        artifacts = cast(Dict, source.get("artifacts") or {})
        self.artifacts: ArtifactDict = self._load_resource(artifacts, Artifact)

        # Load repositories and migrate old notable format
        repositories = cast(Dict, source.get("repositories") or {})
        self.repositories: RepositoryDict = {}
        for url, r in repositories.items():
            # Backwards compatibility: migrate the deprecated `notable` key to `contains`
            old_notable = r.pop("notable", None)
            repo = self._record_of("repositories", url, r)
            if not isinstance(repo, Repository):
                continue
            if isinstance(old_notable, dict):
                from .analyzers import migrate_old_notable_format

                migrate_old_notable_format(self, repo, old_notable)
            self.add_record(repo)

        # Load services
        services = cast(Dict, source.get("services") or {})
        self.services: ServiceDict = self._load_resource(services, Service)

        # Load components
        components = cast(Dict, source.get("components") or {})
        self.components: ComponentDict = self._load_resource(components, Component)

        # Load instantiations
        instantiations = cast(Dict, source.get("instantiations") or {})
        self.instantiations: Dict[str, Instantiation] = self._load_resource(
            instantiations, Instantiation
        )

        self.db = db

    def _load_resource(
        self,
        resources: Dict[str, Any],
        cls: Union[Type[Artifact], Type[Service], Type[Component], Type[Instantiation]],
    ) -> Dict[str, Any]:
        section = CLOUDMAP_RECORD_TYPES[cls.__name__.lower()]
        resource_dict = {}
        for url, a in resources.items():
            resource = a if isinstance(a, cls) else self._record_of(section, url, a)
            if isinstance(resource, cls):
                resource_dict[url] = resource
        # add versions to top level for easy lookup by url#version
        versions = {}
        for url, resource in resource_dict.items():
            for version_key, obj in resource.versions.items():
                versions[obj.url] = obj  # obj.url has been merged with its parent url
        resource_dict.update(versions)
        return resource_dict

    @property
    def file(self) -> Optional[str]:
        """The file the records are loaded from and saved to, if any."""
        return self.config.path

    def commit(self, repo: "GitRepo", msg: str) -> bool:
        """Commit the saved file to ``repo`` with ``msg``, if it has changes;
        whether it made a commit."""
        assert self.file
        repo.repo.index.add([self.file])
        if repo.is_dirty(False, self.file):
            repo.commit_files([self.file], msg)
            return True
        return False

    def close(self) -> None:
        """Release what the store holds open: nothing here."""

    def reload(self):
        assert self.config.path
        self._load(self.config.path)

    def save(self, msg: str = "", commit: bool = True) -> bool:
        """Write the document back to its file. ``msg`` and ``commit`` are
        unused -- committing is the caller's job (see
        :py:meth:`unfurl.cloudmap.CloudMap.save`)."""
        # maintain order of repositories so git merge is effective
        # we want to support mirrors
        changed = False
        # records loading skipped, written back as they were read
        kept = {
            section: {
                key: (self.db.get(section) or {})[key]
                for key in keys
                if key in (self.db.get(section) or {})
            }
            for section, keys in self._skipped.items()
        }
        before = copy_dict(self.db) if kept else None
        old_metadata = self.db.pop("metadata", None)
        if self.metadata:
            new_metadata = copy_dict(dict(sorted(self.metadata.items())))
            if new_metadata != old_metadata:
                changed = True
            self.db["metadata"] = new_metadata
        elif old_metadata:
            changed = True

        old_repositories = self.db.pop("repositories", None)
        new_repositories = {
            k: self.repositories[k].asdict() for k in sorted(self.repositories)
        }
        if new_repositories != old_repositories:
            changed = True
        self.db["repositories"] = new_repositories

        old_artifacts = self.db.pop("artifacts", None)
        if self.artifacts:
            new_artifacts = {
                url: val.asdict()
                for url, val in sorted(self.artifacts.items())
                if not val._parent  # type: ignore[attr-defined]
            }
            if new_artifacts != old_artifacts:
                changed = True
            self.db["artifacts"] = new_artifacts
        elif old_artifacts:
            changed = True

        old_services = self.db.pop("services", None)
        if self.services:
            new_services = {
                url: val.asdict()
                for url, val in sorted(self.services.items())
                if not val._parent  # type: ignore[attr-defined]
            }
            if new_services != old_services:
                changed = True
            self.db["services"] = new_services
        elif old_services:
            changed = True

        old_components = self.db.pop("components", None)
        if self.components:
            new_components = {
                url: val.asdict()
                for url, val in sorted(self.components.items())
                if not val._parent  # type: ignore[attr-defined]
            }
            if new_components != old_components:
                changed = True
            self.db["components"] = new_components
        elif old_components:
            changed = True

        old_instantiations = self.db.pop("instantiations", None)
        if self.instantiations:
            new_instantiations = {
                key: val.asdict()
                for key, val in sorted(self.instantiations.items())
                if not val._parent  # type: ignore[attr-defined]
            }
            if new_instantiations != old_instantiations:
                changed = True
            self.db["instantiations"] = new_instantiations
        elif old_instantiations:
            changed = True

        old_types = self.db.pop("types", None)
        if self.types:
            new_types = {
                name: (
                    self.types[name].asdict()
                    if isinstance(self.types[name], CloudType)
                    else self.types[name]
                )
                for name in sorted(self.types)
                if not getattr(self.types[name], "_parent", None)
            }
            if new_types != old_types:
                changed = True
            self.db["types"] = new_types
        elif old_types:
            changed = True

        if before is not None:
            for section, payloads in kept.items():
                held = self.db.get(section) or {}
                self.db[section] = dict(sorted({**payloads, **held}.items()))
            changed = self.db != before
        self.config.save()
        return changed

    def _record_of(
        self, section: str, key: str, payload: Dict[str, Any]
    ) -> Optional[CloudMapRecord]:
        """:py:func:`record_of`, noting a record it skips, which
        :py:meth:`save` writes back as it was read."""
        record = record_of(section, key, payload)
        if record is None:
            self._skipped.setdefault(section, set()).add(key)
        return record

    def _subtype_names(self, type: str) -> Set[str]:
        """``type`` plus every type in this document that extends it.

        Matches what the server's ``type=`` query parameter does, so a
        record found locally is a record the server would have returned.
        """
        return subtype_closure(extends_children(self.types), type)

    def find_artifacts(self, type: str = "") -> Iterable[Artifact]:
        """An empty filter returns all artifacts; otherwise ``type`` and its subtypes."""
        if not type:
            return self.artifacts.values()
        names = self._subtype_names(type)
        return (a for a in self.artifacts.values() if not names.isdisjoint(a.type.types))

    def find_services(self, type: str = "") -> Iterable[Service]:
        """An empty filter returns all services; otherwise ``type`` and its subtypes."""
        if not type:
            return self.services.values()
        names = self._subtype_names(type)
        return (s for s in self.services.values() if not names.isdisjoint(s.type.types))

    def find_components(self, type: str = "") -> Iterable[Component]:
        """An empty filter returns all components; otherwise ``type`` and its subtypes."""
        if not type:
            return self.components.values()
        names = self._subtype_names(type)
        return (
            c for c in self.components.values() if not names.isdisjoint(c.type.types)
        )

    def find_instantiations(self, type: str = "") -> Iterable[Instantiation]:
        """An empty filter returns all instantiations; otherwise ``type`` and its subtypes."""
        if not type:
            return self.instantiations.values()
        names = self._subtype_names(type)
        return (
            i for i in self.instantiations.values() if not names.isdisjoint(i.type.types)
        )

    def find_types(self) -> Iterable[CloudType]:
        return self.types.values()

    def find_repositories(self) -> Iterable[Repository]:
        return self.repositories.values()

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
        sections = [section for _, section in RECORD_SECTIONS]
        if kind:
            if kind not in sections:
                raise ValueError(f"{kind!r} isn't a cloudmap section")
            sections = [kind]
        matcher = _record_matcher(self.types, types, filter, exists, text, any, key)
        found = (
            record
            for section in sections
            for key, record in list(getattr(self, section).items())
            # a version is matched as part of its parent
            if not getattr(record, "_parent", None)
            and (matcher is None or matcher(section, key, record.asdict()))
        )
        return found if limit is None else islice(found, limit)
