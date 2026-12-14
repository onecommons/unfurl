# Copyright (c) 2020 Adam Souzis
# SPDX-License-Identifier: MIT
from collections.abc import Mapping, MutableSequence
from typing_extensions import MutableMapping, Self
from abc import ABC, abstractmethod, ABCMeta
import copy
from enum import Enum
import datetime
import io
import logging
from typing import (
    TYPE_CHECKING,
    NamedTuple,
    Any,
    ClassVar,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Match,
    Optional,
    Tuple,
    Union,
    cast,
    overload,
    TypeVar,
)
import hashlib
import inspect
import re
from ansible.utils import unsafe_proxy
from ansible.utils.unsafe_proxy import wrap_var, AnsibleUnsafeText, AnsibleUnsafeBytes
from ruamel.yaml.scalarstring import ScalarString, DoubleQuotedScalarString
from tosca import has_function, scalar
from toscaparser.common.exception import ValidationError
from toscaparser.elements.portspectype import PortSpec
from toscaparser.properties import Property

if TYPE_CHECKING:
    from .spec import EntitySpec
    from .support import Templar
    from .runtime import EntityInstance
    from .eval import RefContext

from .merge import _became_sensitive, diff_dicts
from .util import (
    ChainMap,
    UnfurlError,
    UnfurlTaskError,
    is_sensitive,
    sensitive_dict,
    sensitive_list,
    dump,
    wrap_sensitive_value,
)
from .logs import sensitive, getLogger

logger = getLogger("unfurl")

T = TypeVar("T")


def _get_digest(value, kw, parents=()):
    getter = getattr(value, "__digestable__", None)
    if getter:
        value = getter(kw)
    inc = kw.get("inc")
    if inc and not inc(value, parents):
        return  # skip this value
    if isinstance(value, sensitive) and not kw.get("reveal"):
        yield sensitive.redacted_bytes
    else:
        if isinstance(value, Mapping):
            for k in sorted(value.keys()):
                v = value[k]
                yield k
                for d in _get_digest(v, kw, parents + (k,)):
                    yield d
        elif isinstance(value, (MutableSequence, tuple)):
            for v in value:
                for d in _get_digest(v, kw, parents):
                    yield d
        elif value is None:
            yield b"null"  # dump skips None
        else:
            out = io.BytesIO()
            dump(
                serialize_value(
                    value, redact=kw.get("redact", True), inert=kw.get("inert", True)
                ),
                out,
            )
            yield out.getvalue()


def get_digest(value: Any, **kw) -> str:
    m = hashlib.sha1()  # use same digest function as git
    for contents in _get_digest(value, kw):
        if not isinstance(contents, bytes):
            contents = str(contents).encode("utf-8")
        m.update(contents)
    return m.hexdigest()


yaml11_hell = re.compile(
    """^(?:y|Y|yes|Yes|YES|n|N|no|No|NO
        |on|On|ON|off|Off|OFF)$""",
    re.X,
)


def serialize_value(value, parents=(), **kw):
    getter = getattr(value, "as_ref", None)
    if getter:
        return getter(kw)
    isSensitive = isinstance(value, sensitive)
    if isSensitive and kw.get("redact"):
        return sensitive.redacted_str
    if isinstance(value, Mapping):
        d_ctor = sensitive_dict if isSensitive else dict
        return d_ctor(
            (key, serialize_value(v, parents=parents + (key,), **kw))
            for key, v in value.items()
        )
    if isinstance(value, (MutableSequence, tuple)):
        l_ctor = sensitive_list if isSensitive else list
        return l_ctor(serialize_value(item, **kw) for item in value)
    if not isSensitive and isinstance(value, str):
        if yaml11_hell.match(value):
            # rumuael yaml assumes yaml 1.2 but ansible assumes 1.1 when it reads playbooks
            # so quote string in case this is intended as yaml that is going to be read by ansible
            return DoubleQuotedScalarString(value)
        if not isinstance(value, (ScalarString, AnsibleUnsafeText)):
            # handle unknown string subtypes so they serialize to yaml
            return str(value)
    return value


class ResourceRef(ABC):
    parent: Optional["EntityInstance"] = None  # must be defined by subclass
    template: Optional["EntitySpec"] = None
    name = ""

    # the properties a query path's ".name" segment reads: the special keys in
    # docs/expressions.rst. Subclasses add theirs; any other is refused.
    _query_properties: ClassVar[FrozenSet[str]] = frozenset(
        ("name", "parent", "all", "ancestors", "parents", "root", "readonly", "key")
    )

    @abstractmethod
    def _resolve(self, key): ...

    _templar: Optional["Templar"] = None

    @property
    def base_dir(self) -> str:
        return ""

    def _get_prop(self, name: str):
        if name == ".":
            return self
        elif name == "..":
            return self.parent
        name = name[1:]
        if name.startswith("_"):  # disallow access to private attributes
            raise AttributeError(name)
        if name not in self._query_properties:
            # a misspelt name still raises; getattr_static doesn't run a property
            try:
                inspect.getattr_static(self, name)
            except AttributeError:
                raise AttributeError(
                    f"'{type(self).__name__}' object has no attribute '{name}'"
                ) from None
            logger.warning(
                "Refused reading .%s, which isn't a query property of %s",
                name,
                type(self).__name__,
            )
            raise KeyError("." + name)
        return getattr(self, name)

    def __reflookup__(self, key) -> Union[Any, "Result"]:
        if not key:
            raise KeyError(key)
        if key[0] == ".":
            return self._get_prop(key)

        return self._resolve(key)

    def yield_parents(self):
        "yield self and ancestors starting from self"
        resource: Optional[ResourceRef] = self
        while resource:
            yield resource
            resource = resource.parent

    @property
    def ancestors(self):
        "list of self and ancestors starting from self"
        return list(self.yield_parents())

    @property
    def parents(self):
        """list of parents starting from root"""
        return list(reversed(self.ancestors))[:-1]

    @property
    def root(self):
        return self.ancestors[-1]

    @property
    def all(self):
        return self.root._all

    @property
    def templar(self):
        return self.root._templar

    @property
    def readonly(self) -> bool:
        return False

    @property
    def environ(self):
        return self.root._environ

    @property
    def key(self):
        return self.name


class ChangeRecord:
    """
    A ChangeRecord represents a job or task in the change log file.
    It consists of a change ID and named attributes.

    A change ID is an identifier with this sequence of 12 characters:
    - "A" serves as a format version identifier
    - 7 alphanumeric characters (0-9, A-Z, and a-z) encoding the date and time the job ran.
    - 4 hexadecimal digits encoding the task id
    """

    EpochStartTime = datetime.datetime(2020, 1, 1, tzinfo=None)
    LogAttributes = ("previousId",)
    DateTimeFormat = "%Y-%m-%d-%H-%M-%S-%f"

    def __init__(
        self,
        jobId: Optional[str] = None,
        startTime: Optional[datetime.datetime] = None,
        taskId: int = 0,
        previousId: Optional[str] = None,
        parse: Optional[str] = None,
    ):
        if parse:
            self.parse(parse)
            self.set_start_time(getattr(self, "startTime", startTime))
        else:
            self.set_start_time(startTime)
            self.taskId = taskId
            self.previousId = previousId
            if jobId:
                self.changeId = self.update_change_id(jobId, taskId)
            else:
                self.changeId = self.make_change_id(self.startTime, taskId, previousId)

    def set_start_time(self, startTime: Optional[datetime.datetime] = None) -> None:
        if not startTime:
            self.startTime: datetime.datetime = datetime.datetime.now(
                datetime.timezone.utc
            )
        elif isinstance(startTime, datetime.datetime):
            self.startTime = startTime
        else:
            try:  # type: ignore[unreachable]
                startTime = int(startTime)  # helper for deterministic testing
                self.startTime = self.EpochStartTime.replace(hour=startTime)
            except ValueError:
                try:
                    self.startTime = datetime.datetime.strptime(
                        startTime, self.DateTimeFormat
                    )
                except ValueError:
                    self.startTime = self.EpochStartTime

    def get_start_time(self) -> str:
        return self.startTime.strftime(self.DateTimeFormat)

    def set_task_id(self, taskId: int) -> None:
        self.taskId = taskId
        self.changeId = self.update_change_id(self.changeId, taskId)

    def log_name(self) -> str:
        return self.startTime.strftime("%Y-%m-%d-%H-%M-%S") + "-" + self.changeId[:-4]

    @staticmethod
    def get_job_id(changeId: str) -> str:
        return ChangeRecord.update_change_id(changeId, 0)

    @staticmethod
    def update_change_id(changeId: str, taskId: int) -> str:
        return changeId[:-4] + "{:04x}".format(taskId)

    @staticmethod
    def decode(changeId: str) -> str:
        def _decode_chr(i: int, c: str) -> str:
            offset = 48 if c < "A" else 55
            val = ord(c) - offset
            return str(val + (2020 if i == 0 else 0))

        return (
            "-".join([_decode_chr(*e) for e in enumerate(changeId[1:7])])
            + "."
            + _decode_chr(7, changeId[7])
        )

    @staticmethod
    def is_change_id(test: Any) -> Optional[Match]:
        if not isinstance(test, str):
            return None
        return re.match("^A[A-Za-z0-9]{11}$", test)

    @classmethod
    def make_change_id(
        cls,
        timestamp: Optional[datetime.datetime] = None,
        taskid: int = 0,
        previousId: Optional[str] = None,
    ) -> str:
        b62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
        if not timestamp:
            timestamp = datetime.datetime.now(datetime.timezone.utc)

        year = timestamp.year - cls.EpochStartTime.year  # 2020
        if year < 0:
            raise UnfurlError(f"changeId timestamp too far in the past: {timestamp}")
        if year > len(b62):
            raise UnfurlError(f"changeId timestamp too far in the future: {timestamp}")

        # year, month, day, hour, minute, second, wday, yday, dst
        jobIdFragment = "".join([b62[n] for n in timestamp.utctimetuple()[1:6]])
        fraction = b62[timestamp.microsecond // 16200]
        changeId = "A{}{}{}{:04x}".format(b62[year], jobIdFragment, fraction, taskid)

        if previousId:
            if previousId[:8] == changeId[:8]:
                # in case last job started less than 1/62nd of a second ago
                return cls.make_change_id(
                    timestamp + datetime.timedelta(milliseconds=16200),
                    taskid,
                    previousId,
                )
            if previousId > changeId:
                raise UnfurlError(
                    f"New changeId is earlier than the previous changeId: {changeId} ({cls.decode(changeId)}) < {previousId} ({cls.decode(previousId)}) Is time set correctly?"
                )
        return changeId

    def parse(self, log: str) -> None:
        terms = log.split("\t")
        if not terms:
            raise UnfurlError(f'can not parse ChangeRecord from "{log}"')
        attributes = dict(startTime=None)
        for i, term in enumerate(terms):
            if i == 0:
                self.changeId = term
                self.taskId = int(term[-4:], 16)
            # elif i == 1 and '=' not in term:
            #     self.parentId=ChangeId(term)
            else:
                left, sep, right = term.partition("=")
                attributes[left] = right  # type: ignore
        self.__dict__.update(attributes)

    @classmethod
    def format_log(cls, changeId: str, attributes: dict) -> str:
        r"format: changeid\tkey=value\tkey=value"
        terms = [changeId] + ["{}={}".format(k, v) for k, v in attributes.items()]
        return "\t".join(terms) + "\n"

    def log(self, attributes: Optional[dict] = None) -> str:
        r"changeid\tkey=value\tkey=value"
        default = {
            k: getattr(self, k)
            for k in self.LogAttributes
            if getattr(self, k, None) is not None
        }
        if attributes:
            default.update(attributes)
        return self.format_log(self.changeId, default)


class ChangeAware:
    def has_changed(self, changeRecord: ChangeRecord) -> bool:
        """
        Whether or not this object changed since the give ChangeRecord.
        """
        return False


class ExternalValue(ChangeAware):
    __slots__ = ("type", "key")

    def __init__(self, type: str, key: Any):
        self.type = type
        self.key = key

    def get(self) -> Any:
        return self.key

    def __digestable__(self, options):
        return self.get()

    def __eq__(self, other):
        if isinstance(other, ExternalValue):
            return self.type == other.type and self.get() == other.get()
        return self.get() == other

    def resolve_key(self, key=None, currentResource=None) -> Union[Any, "Result"]:
        if key:
            value = self.get()
            getter = getattr(value, "__reflookup__", None)
            if getter:
                return getter(key)
            else:
                return value[key]
        else:
            return self.get()

    def as_ref(self, options=None):
        if options and options.get("resolveExternal"):
            return serialize_value(self.get(), **options)
        serialized = {self.type: self.key}
        return {"eval": serialized}

class InertValue(ExternalValue):
    __slots__ = "substitute"

    default_str = "<<REPLACED>>"

    def __init__(self, value: Any, substitute):
        self.type = "inert"
        self.key = value
        if not isinstance(substitute, str):
            self.substitute = self.default_str
        else:
            self.substitute = substitute

    def __digestable__(self, options):
        return self.substitute

    def as_ref(self, options=None):
        if options:
            if options.get("redact") or options.get("inert"):
                return self.substitute
            elif options.get("resolveExternal"):
                return serialize_value(self.get(), **options)
        ref = dict(inert=self.key)
        if self.substitute != self.default_str:
            ref["substitute"] = serialize_value(self.substitute)
        return dict(eval=ref)


class ValueSourceKind(Enum):
    attribute = "attribute"
    "an instance's attribute"
    missing_attribute = "missing_attribute"
    "an attribute the instance doesn't have (yet)"
    function = "function"
    "an eval function that isn't fixed for the job"


class ValueSource(NamedTuple):
    """Something evaluating an expression read that may change during a job."""

    kind: ValueSourceKind
    # the attribute's or the eval function's name
    name: str
    # the instance it was read from; for a missing attribute, that instance's owner
    instance_key: str = ""


def attribute_ref(instance_key: str, name: str) -> str:
    """The name of a Dependency on an instance's attribute."""
    return f"{instance_key}::{name}"


class Result(ChangeAware):
    # Result optionally maintains a shadow "external" value
    __slots__ = ("resolved", "external", "select")

    def __init__(self, resolved: Any, select=()):
        self.select: Tuple = select
        if isinstance(resolved, ExternalValue):
            self.resolved = resolved.get()
            assert not isinstance(self.resolved, Result), self.resolved
            self.external: Optional[ExternalValue] = resolved
        else:
            assert not isinstance(resolved, Result), resolved
            self.resolved = resolved
            self.external = None

    def as_ref(self, options=None):
        options = options or {}
        if self.external and not options.get("resolveExternal"):
            ref = self.external.as_ref(options)
            if self.select:
                if len(self.select) > 1:
                    ref["select"] = ".::" + "::".join(self.select)
                else:
                    ref["select"] = self.select[0]
            return ref
        else:
            val = serialize_value(self.resolved, **options)
            return val

    def __digestable__(self, options):
        if self.external:
            return self.external.__digestable__(options)
        getter = getattr(self.resolved, "__digestable__", None)
        if getter:
            return getter(options)
        return self.resolved

    def __sensitive__(self):
        return is_sensitive(self.external or self.resolved)

    def _values(self):
        resolved = self.resolved
        if isinstance(resolved, ResultsList):
            # iterate on list to make sure __getitem__ was called
            return (resolved._attributes[i] for (i, v) in enumerate(resolved))
        elif isinstance(resolved, ResultsMap):
            # use items() to make sure __getitem__ was called
            return (resolved._attributes[k] for (k, v) in resolved.items())
        elif isinstance(resolved, Mapping):
            return (Result(i) for i in resolved.values())
        elif isinstance(resolved, MutableSequence):
            return (Result(i) for i in resolved)
        else:
            return resolved

    def _resolve_key(self, key, currentResource) -> Union[Any, "Result"]:
        # might return a Result
        if self.external:
            value = self.external.resolve_key(key, currentResource)
        else:
            getter = getattr(self.resolved, "__reflookup__", None)
            if getter:
                value = getter(key)
            else:
                value = self.resolved[key]
        return value

    def project(self, key: Any, ctx: "RefContext") -> "Result":
        from .eval import Ref

        if key == ".super":
            results = (
                cast("EntityInstance", ctx._lastResource)
                .get_attribute_manager()
                .get_super(ctx)
            )
            if results is None:
                raise KeyError(key)
            return Result(results)

        attribute_lookup = (
            not self.external
            and (
                not isinstance(key, str) or not key.startswith(".")
            )  # key can be an int
            and hasattr(self.resolved, "attributes")
            and isinstance(self.resolved.attributes, Results)
        )
        if attribute_lookup and ctx.deep:
            # pass deep vars through to the current resource's attribute context
            cpy = self.resolved.attributes.context.copy(deep=ctx.deep)
            value: Any = self.resolved.attributes._getresult(key, ctx=cpy)
        elif attribute_lookup and ctx.wantList == "instance":
            value = self.resolved  # short circuit evaluation
        else:
            value = self._resolve_key(key, ctx._lastResource)

        if isinstance(value, Result):
            result = value
        elif Ref.is_ref(value):
            _result = cast(Optional[Result], Ref(value).resolve(ctx, wantList="result"))
            if not _result:
                raise KeyError(key)
            result = _result
        else:
            if isinstance(self.resolved, sensitive):
                value = wrap_sensitive_value(value)
            result = Result(value)
        if self.external:
            # if value is an ExternalValue this will overwrite it
            result.external = self.external
            result.select = self.select + (key,)
        return result

    def has_changed(self, changeRecord) -> bool:
        if self.external:
            return self.external.has_changed(changeRecord)
        elif isinstance(self.resolved, ChangeAware):
            return self.resolved.has_changed(changeRecord)
        else:
            return False

    def __eq__(self, other):
        if self is other:
            return True
        if isinstance(other, Result):
            if self.external:
                return self.external == other.external
            return self.resolved == other.resolved
        else:
            return self == Result(other)

    def __repr__(self):
        return "Result(%r, %r, %r)" % (self.resolved, self.external, self.select)


def metadata_from_schema(defs: Dict[str, Property], name: str, key: str) -> Any:
    metadata = name in defs and defs[name].schema.metadata
    if metadata:
        return metadata.get(key)
    return None


def is_sensitive_schema(defs: Dict[str, Property], key: str) -> bool:
    return bool(metadata_from_schema(defs, key, "sensitive"))


def _validation_error(
    src, context, prop_def, msg, sources: Optional[List["ValueSource"]] = None
):
    from .eval import Ref
    from .configurator import Dependency

    if src and Ref.is_ref(src):
        dep = Dependency(src, target=context.currentResource, schema=prop_def)
        dep.sources = sources
    else:
        dep = None
    UnfurlTaskError(context.task, msg, dependency=dep)


def is_computed(val) -> bool:
    if isinstance(val, Results):
        val = val._attributes
    return has_function(val)


class _Sentinel:
    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return "<Sentinel: " + self.name + ">"


_Missing = _Sentinel("_Missing")
_RecursionGuard = _Sentinel("_RecursionGuard")
# concrete value read first
MAX_CHANGE_COUNT = 0xFFFFFFFFFFFE
# concrete value set before read
MAX_CHANGE_COUNT_SET = 0xFFFFFFFFFFFF
# anything < MAX_CHANGE_COUNT is computed


class ResultsItem(Result):
    "Internal representation of an item stored in Results"

    __slots__ = ("original", "last_computed")

    def __init__(
        self, resolved: Any, original: Any = _Missing, seen: int = MAX_CHANGE_COUNT
    ):
        if isinstance(resolved, Result):
            self.select = resolved.select
            self.external = resolved.external
            resolved = self.resolved = resolved.resolved
            assert not isinstance(resolved, Result)
        else:
            super().__init__(resolved)
        self.last_computed = seen
        assert not isinstance(original, Result)
        self.original = original

    def copy(self) -> "ResultsItem":
        return ResultsItem(self, self.original, self.last_computed)

    def set_resolved(self, result: Result, seen: int):
        # the value was computed again
        assert self.is_computed(), (
            "computed items are mutually exclusive with update_value()"
        )
        self.select = result.select
        self.external = result.external
        self.resolved = result.resolved
        assert not isinstance(result.resolved, Result)
        self.last_computed = seen

    def is_computed(self):
        return self.last_computed < MAX_CHANGE_COUNT

    def update_value(self, newvalue):
        # replace computed with a concrete value
        # (and don't change MAX_CHANGE_COUNT)
        if self.last_computed < MAX_CHANGE_COUNT:
            self.last_computed = MAX_CHANGE_COUNT_SET
        self.resolved = newvalue

    def get_before_set(self) -> bool:
        return self.last_computed != MAX_CHANGE_COUNT_SET

    def mark_unchanged(self) -> None:
        """Make this item and the items nested in it count as unmodified."""
        if isinstance(self.resolved, Results):
            self.resolved = self.resolved.unchanged_copy()
            if self.original is _Missing:
                self.original = self.resolved
        elif not self.is_computed():
            if isinstance(self.resolved, (Mapping, MutableSequence)):
                # so a task's edits to a plain map or list still count
                self.original = copy.deepcopy(self.resolved)
            else:
                self.original = self.resolved
        if not self.is_computed():
            self.last_computed = MAX_CHANGE_COUNT

    def has_diff(self):
        "Was the item modified?"
        if isinstance(self.resolved, Results):
            # we need to checks these even if they are computed because
            # unlike simple computed value which can not be changed
            # these object have interior mutability
            # (the items of a computed list have no original)
            return (
                self.original is _Missing and not self.is_computed()
            ) or self.resolved.has_diff()
        elif not self.is_computed():
            # value was set, see if original changed
            # setting an equal but sensitive value is a change; reading a value
            # that the schema marks sensitive isn't
            return self.original != self.resolved or (
                not self.get_before_set()
                and _became_sensitive(self.original, self.resolved)
            )
        return False

    def get_diff(self):
        if isinstance(self.resolved, (ResultsList, ResultsMap)):
            return self.resolved.get_diff()
        else:
            new = self.as_ref()
            if isinstance(self.resolved, Mapping) and isinstance(
                self.original, Mapping
            ):
                old = serialize_value(self.original)
                return diff_dicts(old, new, became_sensitive=True)
            return new


class CollectionProxy:
    _values: Any


class ProxyableType(ABCMeta):
    def __instancecheck__(cls, inst):
        """Implement isinstance(inst, cls)."""
        if isinstance(inst, CollectionProxy):
            return isinstance(inst._values, cls)
        return ABCMeta.__instancecheck__(cls, inst)


class Results(ABC, metaclass=ProxyableType):
    """
    Evaluating expressions are not guaranteed to be idempotent (consider quoting)
    and resolving the whole tree up front can lead to evaluations of circular references unless the
    order is carefully chosen. So evaluate lazily and memoize the results.
    This also allows us to track changes to the returned structure.
    """

    __slots__ = (
        "_attributes",
        "context",
        "_deleted",
        "validate",
        "defs",
        "applyTemplates",
    )

    @abstractmethod
    def _values(self) -> Iterable: ...

    @abstractmethod
    def resolve_all(self): ...

    @abstractmethod
    def is_compatible(self, other) -> bool: ...

    def __init__(
        self,
        serializedOriginal,
        resourceOrCxt,
        validate=False,
        defs: Optional[Dict[str, Property]] = None,
    ):
        from .eval import RefContext, context_for

        assert not isinstance(serializedOriginal, Results), serializedOriginal
        self._attributes = serializedOriginal.copy()
        self._deleted: dict = {}
        self.applyTemplates = True
        if not isinstance(resourceOrCxt, RefContext):
            ctx = context_for(resourceOrCxt)
        else:
            ctx = resourceOrCxt
        assert not any(
            isinstance(x, Result) and not isinstance(x, ResultsItem)
            for x in self._attributes
        )

        oldBaseDir = ctx.base_dir
        newBaseDir = getattr(serializedOriginal, "base_dir", oldBaseDir)
        if newBaseDir and newBaseDir != oldBaseDir:
            ctx = ctx.copy()
            ctx.base_dir = newBaseDir
            ctx.trace("found baseDir", newBaseDir, "old", oldBaseDir)
        self.context = ctx
        resource = ctx.currentResource
        self.validate = validate
        if defs is None:
            self.defs = resource.template and resource.template.propertyDefs or {}
        else:
            self.defs = defs

    def copy(self) -> Self:
        copy = self.__class__(self._attributes, self.context, self.validate, self.defs)
        # setting an item's value modifies it, so don't share them
        items = (
            copy._attributes.items()
            if isinstance(copy._attributes, Mapping)
            else enumerate(copy._attributes)
        )
        for key, item in list(items):
            if isinstance(item, ResultsItem):
                copy._attributes[key] = item.copy()
        copy._deleted = self._deleted.copy()
        copy.applyTemplates = self.applyTemplates
        return copy

    def unchanged_copy(self) -> Self:
        """Return a copy whose items, nested ones included, count as unmodified."""
        unchanged = self.copy()
        unchanged._deleted = {}
        for item in unchanged._values():
            if isinstance(item, ResultsItem):
                item.mark_unchanged()
        return unchanged

    @overload
    def get_copy(self, key: str, default: T) -> T: ...

    @overload
    def get_copy(self, key: str) -> Optional[Any]: ...

    def get_copy(self, key: str, default=None):
        """Return a fully evaluated copy of value or return ``default`` if not found."""
        from .eval import map_value

        try:
            val = self._get(key)
        except (KeyError, IndexError):
            return default
        if isinstance(val, Results):
            return map_value(val, self.context)
        return to_plain(val)

    def map_all(self):
        from .eval import map_value

        return map_value(self, self.context)

    def as_ref(self, options=None):
        self.resolve_all()
        return serialize_value(self._attributes, **(options or {}))

    def __digestable__(self, options):
        # since we don't have a way to record which keys were resolved or not
        # resolve them all now, otherwise we can't compare reliable compare digests
        self.resolve_all()
        return self._attributes

    @property
    def change_count(self) -> int:
        # change_count is at least shared across _map_values()
        return self.context.referenced.change_count

    def bump_change_count(self) -> int:
        self.context.referenced.change_count += 1
        return self.context.referenced.change_count

    @staticmethod
    def _map_value(
        val, context: "RefContext", applyTemplates=True, defs=None, as_list=False
    ) -> Union[Result, "Results", Any]:
        "Recursively and lazily resolve any expressions in a value"
        # lists and maps are returned as Results, expressions resolve to a Result, None or ResultsList[ResultsItem]
        # otherwise the value returned as is, including ExternalValues (which maybe returned by apply_template)
        # since ResultsMap and ResultsList resolve Result and ExternalValue objects,
        # those embedded objects will never be observed when accessing them like regular dicts and lists.
        # If as_list, a function's list stays a list and so does a path's single match.
        from .eval import ListValueResults, Ref

        if isinstance(val, Results):
            return val
        elif Ref.is_ref(val):
            results = Ref(val).resolve(context, wantList="result")
            if as_list:
                from .support import is_template

                path = val.get("eval", val.get("ref"))
                as_list = isinstance(results, ListValueResults) or (
                    isinstance(path, str)
                    and not is_template(path, context)
                    and len(results) == 1
                    and results[0].resolved is not None
                    and not isinstance(results[0].resolved, MutableSequence)
                )
            if "foreach" in val or len(results) > 1 or as_list:
                # the whole list was computed, so mark items as computed (by setting the change_count)
                items = [
                    ResultsItem(r, seen=context.referenced.change_count)
                    for r in results
                ]
                return ResultsList(items, context, False, defs or {})
            elif len(results) == 1:
                return results[0]
            else:
                return None
        elif isinstance(val, sensitive):
            return val
        elif isinstance(val, PortSpec):
            return val
        elif isinstance(val, Mapping):
            # already validated
            # always explicitly set defs
            return ResultsMap(val, context, False, defs or {})
        elif isinstance(val, list):
            # already validated
            # always explicitly set defs
            items = [ResultsItem(r) if isinstance(r, Result) else r for r in val]
            return ResultsList(items, context, False, defs or {})
        else:
            from .support import is_template, apply_template

            if applyTemplates and is_template(val, context):
                return apply_template(val, context.copy(wantList="result"))
            else:
                return val

    def __sensitive__(self) -> bool:
        if self.defs and isinstance(self._attributes, Mapping):
            # a key the schema marks sensitive holds a secret even before it's read
            if any(
                self._attributes.get(key) not in (None, "")  # else nothing to reveal
                for key in self.defs
                if is_sensitive_schema(self.defs, key)
            ):
                return True
        return self._has_sensitive_values()

    def _has_sensitive_values(self) -> bool:
        # only check resolved values
        return any(isinstance(x, Result) and is_sensitive(x) for x in self._values())

    def has_diff(self):
        # only check resolved values
        # XXX also check if items were added or removed
        return any(isinstance(x, ResultsItem) and x.has_diff() for x in self._values())

    def __getitem__(self, key):
        return self._get(key)

    def _get(self, key):
        return self._getresult(key).resolved

    def __reflookup__(self, key) -> Result:
        return self._getresult(key)

    def _getresult(self, key, validate: Optional[bool] = None, ctx=None) -> ResultsItem:
        resource = self.context.currentResource
        resource_key = getattr(resource, "key", None)
        try:
            val = self._attributes[key]
        except KeyError:
            if resource_key:
                # a task on its owner may create it
                owner = getattr(resource, "owner", None) or resource
                self.context.referenced.add_source(
                    ValueSource(ValueSourceKind.missing_attribute, key, owner.key)
                )
            raise
        if resource_key:
            self.context.referenced.add_source(
                ValueSource(ValueSourceKind.attribute, key, resource_key)
            )
        if val is _RecursionGuard:
            self.context.trace("Recursion guard set in Results, returning None", key)
            return ResultsItem(None, val, self.change_count)
        else:
            self._attributes[key] = _RecursionGuard
            try:
                if isinstance(val, ResultsItem):
                    # previously resolved
                    if (
                        val.last_computed < self.change_count
                        and val.original is not _Missing
                    ):
                        # need to re-evaluate
                        result = self.resolve(key, val.original, validate, ctx)
                        val.set_resolved(result, self.change_count)
                    else:
                        if val.last_computed == MAX_CHANGE_COUNT_SET:
                            val.last_computed = MAX_CHANGE_COUNT
                        # resolve() records fresh reads; a rendering template's sensitivity
                        # check needs cached ones too (recorded only while one renders).
                        # Not maps or lists: reading an item records the item, and the
                        # container would mark a template that reads only its other items
                        if not isinstance(val.resolved, Results):
                            (ctx or self.context).add_result_reference(key, val)
                else:
                    assert not isinstance(val, Result), val
                    result = self.resolve(key, val, validate, ctx)
                    if is_computed(val):
                        computed = self.change_count
                    else:  # marks as not computed:
                        computed = MAX_CHANGE_COUNT
                    val = ResultsItem(result, val, computed)
                return val
            finally:
                # set the new val or restore the old one
                self._attributes[key] = val

    def __setitem__(self, key, value) -> None:
        # value is treated as a concrete value, it is never evaluated again
        if self.validate:
            self._validate(key, value)
        if self.defs and is_sensitive_schema(self.defs, key):
            value = wrap_sensitive_value(value)

        assert not isinstance(value, Result), value
        if key not in self._attributes:
            self._attributes[key] = ResultsItem(value, _Missing, MAX_CHANGE_COUNT_SET)
        else:
            old_val = self._attributes[key]
            if isinstance(old_val, ResultsItem):
                # only set if values are different
                if old_val.resolved != value or _became_sensitive(
                    old_val.resolved, value
                ):
                    if self.validate:
                        self._validate(key, value)
                    self.bump_change_count()
                    old_val.update_value(value)
            else:
                # hasn't been evaluate yet
                if value != old_val:
                    # if old_val is computed we don't know if it's unequal without evaluating old_val
                    # but don't bother with that, the caller can compare the resolved item if they care
                    if self.validate:
                        self._validate(key, value)
                self._attributes[key] = ResultsItem(
                    value, old_val, MAX_CHANGE_COUNT_SET
                )

        # remove from deleted if it's there
        self._deleted.pop(key, None)

    @staticmethod
    def _resolve_from_defs(defs: Dict[str, Property], key: str, val: Any) -> Any:
        if is_sensitive_schema(defs, key):
            return wrap_sensitive_value(val)
        if isinstance(val, str):
            defSchema = (key in defs and defs[key].schema) or {}
            if defSchema and defSchema.get("type", "").startswith("scalar-unit."):
                return scalar(val)
        return val

    def resolve(self, key, val, validate: Optional[bool] = None, ctx=None) -> Result:
        # lazily evaluate lists and dicts
        ctx = ctx or self.context
        ctx.trace("Results._mapValue", key, val)
        defs = self.get_datatype_defs(key)
        property = self.defs.get(key)
        as_list = bool(property and property.schema.type == "list")
        sources = ctx.referenced.sources
        start = len(sources)
        resolved = self._map_value(val, ctx, self.applyTemplates, defs, as_list)
        # will return a Result if it was val was an expression that was evaluated
        if isinstance(resolved, Result):
            result = resolved
        else:
            result = Result(resolved)
        resolved = result.resolved = self._transform(key, result.resolved)
        if (
            isinstance(resolved, Results)
            and not isinstance(resolved, CollectionProxy)
            and is_computed(val)
            and resolved.has_diff()
        ):
            # edits made while evaluating an expression aren't changes to its result.
            # result may be the referenced item itself, so don't modify it
            copied = Result(resolved.unchanged_copy(), result.select)
            copied.external = result.external
            result = copied
            resolved = result.resolved
        if self.validate if validate is None else validate:
            self._validate(key, resolved, val, sources=sources[start:])
        if self.defs:
            resolved = self._resolve_from_defs(self.defs, key, resolved)
            transient = metadata_from_schema(self.defs, key, "inert")
            if transient is not None:
                result = Result(InertValue(resolved, transient))
            else:
                result.resolved = resolved

        assert not isinstance(result.resolved, Result)
        # as in _getresult: a map or list records the items read from it
        if not isinstance(result.resolved, Results):
            ctx.referenced.add_result_reference(key, result)
        return result

    def get_datatype_defs(self, key: str) -> Optional[Dict[str, Property]]:
        property = self.defs.get(key)
        if property:
            # if property is not a complex datatype this will return {}
            return property.entity.properties
        return None

    def _transform(self, key, value):
        from .eval import map_value

        property = self.defs.get(key)
        if property:
            transform = self._get_prop_metadata_key(property, "transform")
            if (
                not transform
                and value
                and property.entry_schema
                and property.entry_schema.get("type", "").startswith("scalar-unit.")
            ):
                # hacky way to handle maps and lists of scalar units
                transform = {
                    "eval": "$value",
                    "foreach": {"eval": {"scalar": {"eval": "$item"}}},
                }
            if transform:
                logger.trace(
                    "running transform on %s.%s", self.context.currentResource.name, key
                )
                try:
                    return map_value(
                        transform, self.context.copy(vars=dict(value=value))
                    )
                except Exception:
                    logger.error(
                        "transform on %s.%s failed.",
                        self.context.currentResource.name,
                        key,
                        exc_info=True,
                    )
        return value

    @staticmethod
    def _get_prop_metadata_key(property_def: Property, key):
        value = property_def.schema.metadata.get(key)
        if not value and property_def.entity.datatype.defs:
            metadata = property_def.entity.datatype.defs.get("metadata")
            if metadata:
                value = metadata.get(key)
        return value

    def _validate(
        self,
        key: str,
        value,
        src=None,
        propDef: Optional[Property] = None,
        sources: Optional[List["ValueSource"]] = None,
    ):
        from .eval import Ref

        propDef = propDef or self.defs.get(key)
        if not propDef:
            return True
        resource = self.context.currentResource
        try:
            if value is None:
                # required attributes might be null depending on the state of the resource
                if (
                    propDef.required
                    and (
                        "default" not in propDef.schema.schema
                        or propDef.schema.schema["default"] is not None
                    )
                    and resource.template
                    and key not in resource.template.attributeDefs
                ):
                    msg = f'Property "{key}" on "{resource.template.name}" cannot be null.'
                    raise ValidationError(message=msg)
            else:
                # what validation reads isn't what a rendering template reads
                with self.context.referenced.paused():
                    propDef._validate(value)
                    validate_expr = self._get_prop_metadata_key(propDef, "validation")
                    if validate_expr:
                        if not Ref(
                            validate_expr, vars=dict(property=key, value=value)
                        ).resolve_one(self.context):
                            raise UnfurlError(f"validation failed for {validate_expr}")
            self.context.trace(f'Validated "{key}" on "{resource.name}')
        except Exception as err:
            where = f'Validation failure while evaluating "{key}" on "{resource.name}"'
            msg = f"{where}: {err}"
            if self.context.task:
                # the task error appends the exception's message
                _validation_error(src, self.context, propDef, where, sources)
            elif self.context.strict:
                raise UnfurlError(msg, True)
            else:
                self.context.trace(msg)
            return False
        return True

    def _haskey(self, key):
        # can't use "in" operator for lists
        try:
            self._attributes[key]
            return True
        except:  # IndexError or KeyError
            return False

    def __delitem__(self, index):
        if self.context.currentResource.readonly:
            raise UnfurlError(
                "Attempting to delete item {item} on a readonly instance {self.context.currentResource}"
            )
        val = self._attributes[index]
        self._deleted[index] = val
        del self._attributes[index]
        if isinstance(val, ResultsItem):
            self.bump_change_count()

    def __len__(self):
        return len(self._attributes)

    def __eq__(self, other):
        if isinstance(other, Results):
            return self._attributes == other._attributes
        else:
            # try to avoid resolve_all()
            if not self.is_compatible(other):
                return False
            if self._attributes == other:
                return True
            self.resolve_all()
            return self._attributes == other

    def __str__(self):
        if self.context.referenced.rendering:
            # a template rendering this as text shows its values without reading them
            self.context.referenced.add_result_reference(None, Result(self))
        return str(self._attributes)

    def __repr__(self):
        return "Results(%r)" % self._attributes


def to_plain(value: Any) -> Any:
    """Copy ``value`` with any Results in it as plain maps and lists, without evaluating strings again."""
    if isinstance(value, CollectionProxy):
        value = value._values
    marked = isinstance(value, sensitive)
    # includes ruamel's maps and lists, which Ansible's yaml filters can't dump
    if isinstance(value, Mapping):
        items = {k: to_plain(v) for k, v in value.items()}
        if marked:
            return sensitive_dict(items)
        cls: type = type(value)
        if cls in (quoted_dict, PortSpec):
            return cls(items)
        return items
    if isinstance(value, (ResultsList, list)):
        values = [to_plain(v) for v in value]
        return sensitive_list(values) if marked else values
    if type(value) is tuple:
        return tuple(to_plain(v) for v in value)
    return value


class ResultsMap(Results, MutableMapping[str, Any]):
    _attributes: MutableMapping[str, Any]

    def __iter__(self):
        return iter(self._attributes)

    def resolve_all(self):
        list(self.values())

    def get_original(self, name):
        original = None
        if isinstance(self._attributes, ChainMap):
            for mapping in self._attributes._maps:
                if name in mapping:
                    if isinstance(mapping, ResultsMap):
                        return mapping.get_original(name)
                    original = mapping[name]
                    break
        else:
            original = self._attributes.get(name)
        if isinstance(original, ResultsItem):
            return original.original
        else:
            return original

    def get_resolved(self) -> Dict[str, ResultsItem]:
        if isinstance(self._attributes, ChainMap):
            _attributes = self._attributes._maps[0]
        else:
            _attributes = self._attributes
        return {key: v for key, v in _attributes.items() if isinstance(v, ResultsItem)}

    def _has_sensitive_values(self) -> bool:
        # only check resolved values
        return any(is_sensitive(x) for x in self.get_resolved().values())

    def has_diff(self):
        # only check resolved values
        # XXX also check if items were added or removed
        return any(x.has_diff() for x in self.get_resolved().values())

    def __contains__(self, key):
        return key in self._attributes

    def _values(self):
        return self._attributes.values()

    def get_diff(self, cls=dict):
        # returns a dict with the same semantics as diffDicts
        diffDict = cls()
        for key, val in self.get_resolved().items():
            if val.has_diff():
                diffDict[key] = val.get_diff()

        for key in self._deleted:
            diffDict[key] = {"+%": "delete"}
        return diffDict

    def is_compatible(self, other):
        return isinstance(other, MutableMapping)


class ResultsList(Results, MutableSequence):
    _attributes: MutableSequence

    def insert(self, index, value):
        assert not isinstance(value, Result), value
        self._attributes.insert(index, ResultsItem(value, _Missing))

    def _values(self):
        return self._attributes

    def get_diff(self, cls=list):
        # we don't have patchList yet so just returns the whole list
        return cls(
            val.get_diff() if isinstance(val, ResultsItem) else val
            for val in self._attributes
        )

    def resolve_all(self):
        list(self)

    def is_compatible(self, other):
        return isinstance(other, MutableSequence)


class quoted_dict(dict):
    """Transparent wrapper class so we don't try to evaluate this as an expression."""


def _wrap_dict(v):
    if isinstance(v, Results):
        # wrap_var() fails with Results types, this is equivalent:
        v.applyTemplates = False
        return v
    return quoted_dict((wrap_var(k), wrap_var(item)) for k, item in v.items())


unsafe_proxy._wrap_dict = _wrap_dict


def _wrap_sequence(v):
    if isinstance(v, Results):
        # wrap_var() fails with Results types, this is equivalent:
        v.applyTemplates = False
        return v
    v_type = type(v)
    return v_type(wrap_var(item) for item in v)


unsafe_proxy._wrap_sequence = _wrap_sequence
