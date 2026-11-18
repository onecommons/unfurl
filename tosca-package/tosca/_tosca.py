# Copyright (c) 2023 Adam Souzis
# SPDX-License-Identifier: MIT
import ast
import collections.abc
from contextlib import contextmanager
import copy
import dataclasses
from enum import Enum
import functools
import inspect
import threading
import typing
import os.path
import datetime
import re
from typing import (
    Any,
    ClassVar,
    Dict,
    ForwardRef,
    Generic,
    Iterable,
    Iterator,
    Mapping,
    MutableMapping,
    NamedTuple,
    NoReturn,
    Sequence,
    Set,
    Union,
    List,
    Optional,
    Type,
    TypeVar,
    Tuple,
    cast,
    overload,
)
import types
from typing_extensions import (
    Protocol,
    Callable,
    Concatenate,
    dataclass_transform,
    get_args,
    get_origin,
    Annotated,
    Self,
    TypeAlias,
    Literal,
)

import sys
import logging


logger = logging.getLogger("tosca")

from toscaparser.elements.datatype import DataType as ToscaParserDataType
from toscaparser import functions
from .scalars import *

if typing.TYPE_CHECKING:
    from .python2yaml import PythonToYaml
    from ._fields import (
        Property,
        Options,
        Attribute,
        Capability,
        Requirement,
        Artifact,
        Computed,
        Output,
    )
else:
    Property = Attribute = Capability = Requirement = Artifact = Computed = Output = (
        None
    )


class _LocalState(threading.local):
    def __init__(self, **kw):
        self.mode = "parse"  # "yaml", "runtime"
        self._in_process_class = False
        self.safe_mode = False
        self.context: Any = None  # orchestrator specific runtime state
        self.modules = {}
        self._operation_proxy: Any = None
        # by default, defer field validation to TOSCA parser:
        self._enforce_required_fields = False
        # subtypes can registry themselves, so we can map TOSCA template names to instances
        # section_name => Map((module_name, template_name) => instance)
        self._all_templates: Dict[str, Dict[Tuple[str, str], "_ToscaType"]] = {}
        self.__dict__.update(kw)


global_state = _LocalState()


def safe_mode() -> bool:
    """This function returns True if running within the Python safe mode sandbox."""
    return global_state.safe_mode


def global_state_mode() -> str:
    """
    This function returns the execution state (either "parse" or "runtime") that the current thread is in.

    Returns "parse" or "runtime"
    """
    return global_state.mode


def reset_safe_mode():
    """
    If currently in safe mode, or safe mode is forced for every load, reset any
    global state as needed to maintain isolation.
    """
    from .loader import get_safe_mode

    if global_state.safe_mode or get_safe_mode():
        global_state._all_templates = {}
        global_state.context = None
        global_state.modules = {}


def global_state_context() -> Any:
    """
    This function returns orchestrator-specific runtime state for the current thread (or None).
    """
    if global_state.safe_mode:
        return None
    else:
        return global_state.context


yaml_cls = dict

JsonObject: TypeAlias = Dict[str, "JsonType"]
JsonType: TypeAlias = Union[
    None, int, float, str, bool, Sequence["JsonType"], Dict[str, "JsonType"]
]


@contextmanager
def set_evaluation_mode(mode: str):
    """
    A context manager that sets the global (per-thread) tosca evaluation mode and restores the previous mode upon exit.
    This is only needed for testing or other special contexts.

    Args:
        mode (str):  "parse" or  "runtime"

    Yields:
        the previous mode

    .. code-block:: python

      with set_evaluation_mode("parse"):
          assert tosca.global_state_mode() == "parse"
    """
    saved = global_state.mode
    try:
        global_state.mode = mode
        yield saved
    finally:
        global_state.mode = saved


class ToscaObject:
    _tosca_name: str = ""
    _interface_requirements: ClassVar[Optional[List[str]]] = None
    _globals: Optional[Dict[str, Any]] = None
    _namespace: Optional[Dict[str, Any]] = None
    _type_section: ClassVar[str] = ""
    _docstrings: ClassVar[Optional[Dict[str, str]]] = None

    @classmethod
    def tosca_type_name(cls) -> str:
        # "_type_name" if set on the class or the Python class name
        _tosca_type_name = cls.__dict__.get("_type_name")
        return _tosca_type_name if _tosca_type_name else cls.__name__

    def to_yaml(self, dict_cls=dict) -> Optional[Dict]:
        return None

    @classmethod
    def tosca_bases(cls, section=None) -> Iterator[Type["ToscaObject"]]:
        for c in cls.__bases__:
            # only include classes of the same tosca type as this class
            # and exclude the base class defined in this module
            if issubclass(c, ToscaObject):
                if (
                    c._type_section == (section or cls._type_section)
                    and c.__module__ != __name__
                ):
                    yield c

    @classmethod
    def _resolve_class(cls, _type, is_item=False) -> type:
        """Resolve a type annotation object to a Python type"""
        origin = get_origin(_type)
        if origin:
            if origin is Union:  # also true if origin is Optional
                non_none = [a for a in get_args(_type) if a is not type(None)]
                # `Union[None]` and `Optional[None]` should fall back to
                # NoneType rather than crashing with IndexError.
                _type = non_none[0] if non_none else type(None)
            elif not is_item and origin in [Annotated, list, collections.abc.Sequence]:
                args = get_args(_type)
                # Un-parameterised generics (e.g. `typing.List` with no
                # `[…]`) have no args — fall back to the origin class.
                _type = args[0] if args else origin
            else:
                _type = origin
        if isinstance(_type, str):
            if "_getitem_(" in _type:
                _type = _undo_safe_mode_getitem(_type)
            if "[" in _type or "|" in _type or "." in _type:
                try:
                    real = _string_to_type(_type, cls)
                except (NameError, TypeError, SyntaxError, AttributeError):
                    real = None
                if real is not None:
                    # Re-enter so origin-unwrapping (Union/Annotated/list)
                    # runs on the freshly-constructed real type.
                    return cls._resolve_class(real, is_item=is_item)
            return cls._lookup_class(_type)
        elif isinstance(_type, ForwardRef):
            return cls._resolve_class(_type.__forward_arg__)
        else:
            from .loader import _without_metaclass

            # safe-mode code calls this too, and a metaclass creates classes
            # with whatever namespace it's given
            return _without_metaclass(_type)

    @classmethod
    def _lookup_class(cls, qname: str) -> type:
        """Look up a class by its fully-qualified name in the scope of the current class"""
        from .loader import is_safe_name, safe_guarded_getattr

        names = qname.split(".")
        # find the root of the qname
        name = names.pop(0)
        if not is_safe_name(name):
            raise NameError(f'"{name}" is not allowed in a type name')
        if cls._globals:
            _globals = cls._globals
        else:
            _globals = {}
        _locals = cls._namespace or {}
        obj = _locals.get(name, _globals.get(name))
        modules = global_state.modules if global_state.safe_mode else sys.modules
        if obj is None:
            # handle the cases where we hackily import and alias submodules
            # in order to mirror tosca type names
            _module_name = cls.__module__
            if _module_name == "tosca.builtin_types":
                _module_name = "tosca"
            elif _module_name == "unfurl.tosca_plugins.tosca_ext":
                _module_name = "unfurl"
            if _module_name != "builtins" and _module_name in modules:
                obj = getattr(modules[_module_name], name, None)
        if obj is None:
            if name == cls.__name__:
                obj = cls
            elif name in modules:
                if not names:
                    raise TypeError(f"{qname} is a module, not a class")
                obj = modules[name]
            else:
                # Fall back to Python builtins for unqualified names like
                # `object`, `int`, `str`, etc. — these are valid type
                # annotations (e.g. `command: object`) `__builtins__`
                # is the module when imported normally and the module's
                # `__dict__` when exec'd in restricted mode — handle both.
                obj = (
                    __builtins__.get(name)
                    if isinstance(__builtins__, dict)
                    else getattr(__builtins__, name, None)
                )
                if not isinstance(obj, type):
                    # these are the real builtins, so never `eval` or `open`
                    obj = None
                if obj is None:
                    if name != qname:
                        unresolved_name = "{name} of {qname}"
                    else:
                        unresolved_name = name
                    raise NameError(
                        f"{unresolved_name} not found in {cls.__name__}'s scope"
                    )
        while names:
            name = names.pop(0)
            obj = safe_guarded_getattr(obj, name, None)
            if obj is None:
                raise AttributeError(f"can't find {name} in {qname}")
        return cls._resolve_class(obj)


T = TypeVar("T")


class DataConstraint(ToscaObject, Generic[T]):
    """
    Base class for :tosca_spec:`TOSCA property constraints <_Toc50125233>`. There's a DataConstraint subclass with the same name as each of those constraints.

    These can be passed as `Property` and `Attribute` field specifiers or as a Python type annotations.
    """

    def __init__(self, constraint: T):
        self.constraint = constraint

    def to_yaml(self, dict_cls=dict) -> Optional[Dict]:
        return {self.__class__.__name__: to_tosca_value(self.constraint)}

    def apply_constraint(self, val: Optional[T]) -> bool:
        assert isinstance(val, FieldProjection), val
        val.apply_constraint(self)
        return True


class equal(DataConstraint[T]):
    pass


class greater_than(DataConstraint[T]):
    pass


class greater_or_equal(DataConstraint[T]):
    pass


class less_than(DataConstraint[T]):
    pass


class less_or_equal(DataConstraint[T]):
    pass


class in_range(DataConstraint[T]):
    def __init__(self, min: T, max: T):
        self.constraint = [min, max]  # type: ignore


class valid_values(DataConstraint[T]):
    pass


class length(DataConstraint[int]):
    def apply_constraint(self, val: Optional[typing.Sized]) -> bool:  # type: ignore[override]
        return super().apply_constraint(val)  # type: ignore[arg-type]


class min_length(DataConstraint[int]):
    def apply_constraint(self, val: Optional[typing.Sized]) -> bool:  # type: ignore[override]
        return super().apply_constraint(val)  # type: ignore[arg-type]


class max_length(DataConstraint[int]):
    def apply_constraint(self, val: Optional[typing.Sized]) -> bool:  # type: ignore[override]
        return super().apply_constraint(val)  # type: ignore[arg-type]


class version(DataConstraint[T]):
    pass


class pattern(DataConstraint[T]):
    pass


class schema(DataConstraint[T]):
    pass


class Namespace(types.SimpleNamespace):
    @classmethod
    def get_defs(cls) -> Dict[str, Any]:
        ignore = ("__doc__", "__module__", "__dict__", "__weakref__", "_tosca_name")
        defs = {k: v for k, v in cls.__dict__.items() if k not in ignore}
        defs["__name__"] = cls.__module__
        if cls.__module__ in sys.modules:
            mod = sys.modules[cls.__module__]
            if hasattr(mod, "__file__"):
                defs["__file__"] = mod.__file__
        return defs

    @classmethod
    def set_name(cls, obj, name):
        parent_name = getattr(cls, "_tosca_name", cls.__name__)
        obj._name = parent_name + "." + name

    @classmethod
    def to_yaml(cls, converter: "PythonToYaml") -> None:
        if __name__ != cls.__module__:  # must be subclass
            converter._namespace2yaml(cls.get_defs())


class ServiceTemplate(Namespace):
    @classmethod
    def set_name(cls, obj, name):
        obj._name = name


class DeploymentBlueprint(Namespace):
    _fields = ("_cloud", "_title", "_description", "_visibility")

    @classmethod
    def set_name(cls, obj, name):
        obj._name = name

    @classmethod
    def get_defs(cls) -> Dict[str, Any]:
        ignore = (
            "to_yaml",
            "_fields",
            "get_defs",
            "__doc__",
            "__module__",
            "__dict__",
            "__weakref__",
            "_tosca_name",
        )
        return {k: v for k, v in cls.__dict__.items() if k not in ignore + cls._fields}

    @classmethod
    def to_yaml(cls, converter: "PythonToYaml") -> None:
        name = cls.__dict__.get("_tosca_name", cls.__name__)
        if name == "DeploymentBlueprint":  # must be subclass
            return
        blueprints = converter.sections.setdefault(
            "deployment_blueprints", converter.yaml_cls()
        )
        blueprint = blueprints[name] = converter.yaml_cls()
        for fieldname in cls._fields:
            field = cls.__dict__.get(fieldname)
            if field:
                if fieldname == "_cloud" and hasattr(field, "tosca_type_name"):
                    field = field.tosca_type_name()
                blueprint[fieldname[1:]] = field
        converter.topology_templates.append(blueprint)
        converter._namespace2yaml(cls.get_defs())
        converter.topology_templates.pop()


F = TypeVar("F", bound=Callable[..., Any], covariant=False)


class OperationFunc(Protocol):
    __name__: str
    operation_name: str
    apply_to: Optional[Sequence[str]]
    timeout: Optional[float]
    operation_host: Optional[str]
    environment: Optional[Dict[str, str]]
    dependencies: Optional[List[Union[str, Dict[str, Any]]]]
    outputs: Optional[Dict[str, Optional[str]]]
    entry_state: Optional[str]
    invoke: Optional[str]
    metadata: Optional[Dict[str, JsonType]]


@overload
def operation(
    func: Union["ArtifactEntity", None] = None,
    *,
    name="",
    apply_to: Optional[Sequence[str]] = None,
    timeout: Optional[float] = None,
    operation_host: Optional[str] = None,
    environment: Optional[Dict[str, str]] = None,
    dependencies: Optional[List[Union[str, Dict[str, Any]]]] = None,
    outputs: Optional[Dict[str, Optional[str]]] = None,
    entry_state: Optional[str] = None,
    invoke: Optional[str] = None,
    metadata: Optional[Dict[str, JsonType]] = None,
) -> Callable: ...


@overload
def operation(func: F) -> F: ...


def operation(
    func: Union[F, "ArtifactEntity", None] = None,
    *,
    name="",
    apply_to: Optional[Sequence[str]] = None,
    timeout: Optional[float] = None,
    operation_host: Optional[str] = None,
    environment: Optional[Dict[str, str]] = None,
    dependencies: Optional[List[Union[str, Dict[str, Any]]]] = None,
    outputs: Optional[Dict[str, Optional[str]]] = None,
    entry_state: Optional[str] = None,
    invoke: Optional[str] = None,
    metadata: Optional[Dict[str, JsonType]] = None,
) -> Union[F, Callable[[F], F]]:
    """Function decorator that marks a function or methods as a TOSCA operation.

    Args:
        name (str, optional): Name of the TOSCA operation. Defaults to the name of the method.
        apply_to (Sequence[str], optional): List of TOSCA operations to apply this method to. If omitted, match by the operation name.
        timeout (float, optional): Timeout for the operation (in seconds). Defaults to None.
        operation_host (str, optional): The name of host where this operation will be executed. Defaults to None.
        environment (Dict[str, str], optional): A map of environment variables to use while executing the operation. Defaults to None.
        dependencies (List[Union[str, Dict[str, Any]]], optional): List of artifacts this operation depends on. Defaults to None.
        outputs (Dict[str, str], optional): TOSCA outputs mapping. Defaults to None.
        entry_state (str, optional): Node state required to invoke this operation. Defaults to None.
        invoke (str, optional): Name of operation to delegate this operation to. Defaults to None.
        metadata (Dict[str, JSON], optional): Dictionary of metadata to associate with the operation. Defaults to None.

    This example marks a method a implementing the ``create`` and ``delete`` operations on the ``Standard`` TOSCA interface.

    .. code-block:: python

        @operation(apply_to=["Standard.create", "Standard.delete"])
        def default(self):
            return self.my_artifact.execute()

    If you wish to declare an abstract operation on a custom interface without specifying its signature, assign ``operation()`` directly, for example:

    .. code-block:: python

        class MyInterface(tosca.interfaces.Root):
            my_operation = operation()
            "Invoke this method to perform my_operation"

    This will avoid static type-check errors when subclasses declare a method implementing the operation.

    You can also use it to create an operation from an Artifact without having to define a method.

    .. code-block:: python

        # set the "configure" operation on "my_node" with the given artifact as its implementation.
        my_node = MyNode().set_operation(operation(ShellExecutable("configure", command="./script.sh {{ SELF.prop }}")))
    """

    def decorator_operation(func_: F) -> F:
        func = cast(OperationFunc, func_)
        func.operation_name = name or func.__name__
        func.apply_to = apply_to
        func.timeout = timeout
        func.operation_host = operation_host
        func.environment = environment
        func.dependencies = dependencies
        func.outputs = outputs
        func.entry_state = entry_state
        func.invoke = invoke
        func.metadata = metadata
        return func_

    if isinstance(func, ArtifactEntity):
        if not name:
            name = func._name

        def wrapper(*args, **kwargs):
            return func

        wrapper.__name__ = name
        return decorator_operation(wrapper)  # type:ignore[arg-type]
    elif func:  # when used as decorator without "()", i.e. @operation
        return decorator_operation(func)
    # when used as @operation() or op = operation():
    return decorator_operation


class NodeTemplateDirective(str, Enum):
    "Enum of Node Template :tosca_spec:`directives<_Toc50125217>`."

    select = "select"
    "Match the node with an instance in an `external ensemble <External ensembles>`."

    substitute = "substitute"
    "Replace this node with a nested topology using `Substitution Mappings`."

    default = "default"
    "Ignore this template if one with the same name is defined in the root topology."

    dependent = "dependent"
    "Exclude from plan if not referenced by other templates."

    conditional = "conditional"
    "Silently exclude from plan if one of its requirements is not met."

    virtual = "virtual"
    "Don't instantiate."

    check = "check"
    "Run check operation before deploying."

    discover = "discover"
    "Discover this template (instead of create)."

    protected = "protected"
    "Block instance from deletion."

    def __str__(self) -> str:
        return self.value


class tosca_timestamp(str):
    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({super().__repr__()})"


class tosca_version(str):
    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({super().__repr__()})"


#  see constraints.PROPERTY_TYPES
TOSCA_SIMPLE_TYPES: Dict[str, str] = dict(
    integer="int",
    string="str",
    boolean="bool",
    float="float",
    number="float",
    timestamp="tosca_timestamp",
    map="Dict",
    list="List",
    version="tosca_version",
    any="object",
    range="Tuple[int, int]",
)
TOSCA_SIMPLE_TYPES.update(
    {
        "scalar-unit.size": "Size",
        "scalar-unit.frequency": "Frequency",
        "scalar-unit.time": "Time",
        "scalar-unit.bitrate": "Bitrate",
    }
)

PYTHON_TO_TOSCA_TYPES = {v: k for k, v in TOSCA_SIMPLE_TYPES.items()}
PYTHON_TO_TOSCA_TYPES.update(
    {
        "Tuple": "range",
        "tuple": "range",
        "dict": "map",
        "list": "list",
        "EvalData": "any",
    }
)

TOSCA_SHORT_NAMES = {
    "PortDef": "tosca.datatypes.network.PortDef",
    "PortSpec": "tosca.datatypes.network.PortSpec",
}


def _to_union(types):
    if len(types) == 3:
        return Union[types[0], types[1], types[2]]
    elif len(types) == 2:
        return Union[types[0], types[1]]
    else:
        return ForwardRef(types[0])


def _get_type_name(_type):
    # work-around _SpecialType limitations in older Python versions
    return getattr(_type, "__name__", getattr(_type, "_name", ""))


class _GetItemUndoTransformer(ast.NodeTransformer):
    """Reverse RestrictedPython's ``_getitem_(X, Y)`` rewrite back to
    the ``X[Y]`` subscript form, recursively. ``ast.parse`` here is
    parse-only — we never compile or eval the result, just turn it back
    into a string for our own structural matching."""

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "_getitem_"
            and len(node.args) == 2
            and not node.keywords
        ):
            return ast.copy_location(
                ast.Subscript(
                    value=node.args[0],
                    slice=node.args[1],
                    ctx=ast.Load(),
                ),
                node,
            )
        return node


def _undo_safe_mode_getitem(s: str) -> str:
    """If `s` contains any ``_getitem_(X, Y)`` calls (RestrictedPython's
    subscript rewrite, captured verbatim under ``from __future__ import
    annotations``), rewrite them recursively to ``X[Y]`` form so the
    type-resolution layer sees the original syntax. Returns `s`
    unchanged if it doesn't parse as an expression."""
    if "_getitem_(" not in s:
        return s
    try:
        tree = ast.parse(s, mode="eval")
    except SyntaxError:
        return s
    tree = _GetItemUndoTransformer().visit(tree)
    ast.fix_missing_locations(tree)
    return ast.unparse(tree.body)


def _peel_optional_string(s: str) -> Tuple[bool, str]:
    """If `s` is a top-level ``Union[..., None]`` / ``Optional[...]``
    expression (possibly with nested generics), peel off the optional
    wrapper and return ``(True, inner)``; otherwise ``(False, s)``.

    Uses ast to be depth-aware — naive comma splitting would mis-split
    on nested generics like ``Union[Dict[str, int], None]``."""
    if not s.startswith(("Union[", "Optional[")):
        return False, s
    try:
        expr = ast.parse(s, mode="eval").body
    except SyntaxError:
        return False, s
    if not (isinstance(expr, ast.Subscript) and isinstance(expr.value, ast.Name)):
        return False, s
    container = expr.value.id
    slc = expr.slice
    if container == "Optional":
        return True, ast.unparse(slc)
    if container != "Union":
        return False, s
    args = slc.elts if isinstance(slc, ast.Tuple) else [slc]
    non_none = [
        a for a in args if not (isinstance(a, ast.Constant) and a.value is None)
    ]
    is_optional = len(non_none) < len(args)
    if not non_none:
        return is_optional, "None"
    if len(non_none) == 1:
        return is_optional, ast.unparse(non_none[0])
    return is_optional, "Union[" + ", ".join(ast.unparse(a) for a in non_none) + "]"


class _AnnotationResolver(ast.NodeVisitor):
    """Walk an annotation expression AST and resolve each ``Name`` to a
    real type via ``cls._lookup_class``. Handles ``Subscript`` (generic
    parametrisation like ``Dict[str, int]``), ``BinOp BitOr`` (PEP-604
    ``A | None``), ``Attribute`` (dotted names like ``typing.Union``),
    nested ``Tuple`` and ``List`` slices (e.g. ``Callable[[A], B]``),
    and ``Constant`` (literal ``None``).

    Pure structural walk: ``ast.parse`` is invoked in ``mode='eval'``
    elsewhere but is *never* compiled or executed; we evaluate the tree
    manually using only ``_lookup_class``/``safe_guarded_getattr``/``__class_getitem__``,
    so names and attributes follow the safe-mode rules even outside safe mode.
    """

    def __init__(self, cls):
        self.cls = cls

    def visit(self, node: ast.AST) -> Any:
        method = "visit_" + type(node).__name__
        visitor = getattr(self, method, self.generic_visit)
        return visitor(node)

    def generic_visit(self, node: ast.AST) -> Any:
        raise NameError(f"unsupported annotation AST node: {type(node).__name__}")

    def visit_Name(self, node: ast.Name) -> Any:
        return self.cls._lookup_class(node.id)

    def visit_Constant(self, node: ast.Constant) -> Any:
        return node.value

    def visit_Attribute(self, node: ast.Attribute) -> Any:
        from .loader import safe_guarded_getattr

        base = self.visit(node.value)
        return safe_guarded_getattr(base, node.attr)

    def visit_Tuple(self, node: ast.Tuple) -> Any:
        return tuple(self.visit(e) for e in node.elts)

    def visit_List(self, node: ast.List) -> Any:
        # `Callable[[A, B], C]` carries the arg list as ast.List
        return [self.visit(e) for e in node.elts]

    def visit_Subscript(self, node: ast.Subscript) -> Any:
        container = self.visit(node.value)
        slc = node.slice
        if isinstance(slc, ast.Tuple):
            return container[tuple(self.visit(e) for e in slc.elts)]
        return container[self.visit(slc)]

    def visit_BinOp(self, node: ast.BinOp) -> Any:
        if not isinstance(node.op, ast.BitOr):
            raise NameError(
                f"unsupported binop in annotation: {type(node.op).__name__}"
            )
        return Union[self.visit(node.left), self.visit(node.right)]

    def visit_Call(self, node: ast.Call) -> Any:
        # Handle TOSCA constraints inside Annotated like `Annotated[int, (greater_than(0),)]`
        # appears as a Call AST node when the surrounding annotation is
        # a PEP-563 string. Resolving the callee goes through
        # `_lookup_class` (name resolution only — no __import__) so the
        # blast radius is bounded to names already in the annotation's
        # scope, which is the same set that eager (non-PEP-563)
        # evaluation would invoke at class-definition time.
        func = self.visit(node.func)
        args = [self.visit(a) for a in node.args]
        kwargs = {
            kw.arg: self.visit(kw.value) for kw in node.keywords if kw.arg is not None
        }
        return func(*args, **kwargs)


def _string_to_type(s: str, cls) -> Any:
    """Resolve an annotation string to a real type object using ``cls``'s
    name-resolution scope.

    Reverses RestrictedPython's ``_getitem_`` rewrite first when present,
    then parses (`mode='eval'`) and walks the AST through
    ``_AnnotationResolver``. The result is a constructed type (e.g. ``Dict[str, int]``)
    that downstream ``get_origin``/``get_args`` handle normally.
    """
    if "_getitem_(" in s:
        s = _undo_safe_mode_getitem(s)
    node = ast.parse(s, mode="eval").body
    return _AnnotationResolver(cls).visit(node)


def get_optional_type(_type) -> Tuple[bool, Any]:
    # if not optional return false, type
    # else return true, type or type
    if isinstance(_type, ForwardRef):
        _type = _type.__forward_arg__
    if isinstance(_type, str):
        _type = _undo_safe_mode_getitem(_type)
        is_optional, inner = _peel_optional_string(_type)
        if is_optional or inner != _type:
            return is_optional, _to_union([inner])
        union = [t.strip() for t in _type.split("|")]
        try:
            union.remove("None")
            return True, _to_union(union)
        except ValueError:
            return False, _to_union(union)
    args = get_args(_type)
    origin = get_origin(_type)
    if (
        origin
        and _get_type_name(origin) in ["Union", "UnionType"]
        and type(None) in args
    ):
        _types = [arg for arg in args if arg is not type(None)]
        if not _types:
            return True, type(None)
        elif len(_types) > 1:  # return origin type
            return True, _type
        else:
            return True, _types[0]
    return False, _type


Collection_Types = (list, collections.abc.Sequence, dict)


class TypeInfo(NamedTuple):
    optional: bool
    # keep in sync with collection_types:
    collection: Optional[Union[Type[tuple], Type[list], Type[dict]]]
    types: tuple
    metadata: Any

    def is_sequence(self):
        return self.collection in (tuple, list)

    @property
    def simple_types(self) -> tuple:
        def get_simple_type(t):
            origin = get_origin(t)
            if origin:
                t = origin
            if issubclass(t, ValueType):
                return t.simple_type()
            return t

        return tuple(get_simple_type(t) for t in self.types)

    @property
    def type(self) -> type:
        types = self.types
        if not types:
            return object

        if len(types) == 1:
            return types[0]

        # Get the MRO (Method Resolution Order) of the first type
        common_bases = list((get_origin(types[0]) or types[0]).__mro__)

        # For each subsequent type, keep only bases that are also in its MRO
        for type_cls in types[1:]:
            type_mro = (get_origin(type_cls) or type_cls).__mro__
            common_bases = [base for base in common_bases if base in type_mro]

        # Return the most specific common base (first in the filtered MRO)
        return common_bases[0] if common_bases else object

    def instance_check(self, value: Any) -> bool:
        if self.optional and value is None:
            return True
        if self.collection:
            if isinstance(value, Collection_Types):
                if isinstance(value, dict):
                    iter: typing.Iterable = value.values()
                else:
                    iter = value
                for item in iter:
                    if not isinstance(item, self.simple_types):
                        return False
                return True
            return False
        elif isinstance(value, self.simple_types):
            return True
        elif self.types == (EvalData,):
            return True
        return False


def pytype_to_tosca_type(_type, as_str=False) -> TypeInfo:
    optional, _type = get_optional_type(_type)
    origin = get_origin(_type)
    if origin is Annotated:
        metadata = _type.__metadata__[0]
        _type = get_args(_type)[0]
    else:
        metadata = None
    origin = get_origin(_type)
    if origin is Literal:
        # Map `Literal["a", "b"]` to a `valid_values` constraint on the
        # shared type of the literal values. Mixed-type literals (rare)
        # fall back to `object` so the constraint is the only check.
        literal_values = list(get_args(_type))
        value_types = {type(v) for v in literal_values}
        shared: type = value_types.pop() if len(value_types) == 1 else object
        valid_values_constraint = valid_values(literal_values)
        if metadata is None:
            metadata = [valid_values_constraint]
        else:
            metadata = list(metadata) + [valid_values_constraint]
        types_tuple = (shared.__name__,) if as_str else (shared,)
        return TypeInfo(optional, None, types_tuple, metadata)
    collection: Optional[Union[Type[tuple], Type[list], Type[dict]]] = None
    if origin == collections.abc.Sequence:
        collection = list
    elif origin in Collection_Types:
        collection = origin
    elif isinstance(_type, type):
        if issubclass(_type, dict):
            collection = dict
    if collection:
        args = get_args(_type)
        if args:
            _type = get_args(_type)[1 if origin is dict else 0]
        else:
            _type = Any
        origin = get_origin(_type)
        if origin is Annotated:
            metadata = _type.__metadata__[0]
            _type = get_args(_type)[0]
        if isinstance(_type, type) and issubclass(_type, dict):
            _type = dict  # in case it's a TypedDict (because they don't support isinstance())
    if isinstance(_type, ForwardRef):
        types: tuple = tuple(
            ForwardRef(t.strip()) for t in _type.__forward_arg__.split("|")
        )
    elif _get_type_name(origin) in ["Union", "UnionType"]:
        types = get_args(_type)
    else:
        types = (_type,)

    def to_str(_type):
        if isinstance(_type, ForwardRef):
            return _type.__forward_arg__
        elif not isinstance(_type, str):
            return _type.__name__
        else:
            return _type

    if as_str:
        types = tuple(to_str(t) for t in types)
    else:
        types = tuple(object if t == Any else t for t in types)
    return TypeInfo(optional, collection, types, metadata)


def to_tosca_value(obj, dict_cls=dict):
    if isinstance(obj, dict):
        return dict_cls((k, to_tosca_value(v, dict_cls)) for k, v in obj.items())
    elif isinstance(obj, (tuple, list)):
        return [to_tosca_value(v, dict_cls) for v in obj]
    else:
        to_yaml = getattr(obj, "to_yaml", None)
        if to_yaml:  # e.g. datatypes, _Scalar
            return to_yaml(dict_cls)
        else:
            # XXX coerce to compatible json type or raise error
            return obj


def metadata_to_yaml(metadata: Mapping):
    return yaml_cls(metadata)


class ToscaFieldType(Enum):
    # value corresponds to its section in a node template
    property = "properties"
    attribute = "attributes"
    capability = "capabilities"
    requirement = "requirements"
    artifact = "artifacts"
    builtin = ""


class _REQUIRED_TYPE:
    __slots__ = ()


REQUIRED: Any = _REQUIRED_TYPE()


MISSING = dataclasses.MISSING


class _DEFAULT_TYPE:
    __slots__ = ()


DEFAULT: Any = _DEFAULT_TYPE()


class _CONSTRAINED_TYPE:
    __slots__ = ()


CONSTRAINED: Any = _CONSTRAINED_TYPE()


class _SUBSTITUTE_TYPE:
    __slots__ = ()


SUBSTITUTE: Any = _SUBSTITUTE_TYPE()

PATCH: str = "~patch~"

_T = TypeVar("_T")


def placeholder(cls: Type[_T]) -> _T:
    "Returns None but makes the type checker happy."
    return cast(_T, None)


class _Tosca_Field(dataclasses.Field, Generic[_T]):
    title = None
    relationship: Union[str, Type["Relationship"], None] = None
    capability: Union[str, Type["CapabilityEntity"], None] = None
    node: Union[str, Type["Node"], None] = None
    node_filter: Optional[Dict[str, Any]] = None
    valid_source_types: Optional[List[str]] = None
    super_field: Optional["_Tosca_Field"] = None

    def __init__(
        self,
        field_type: Optional[ToscaFieldType],
        default=dataclasses.MISSING,
        default_factory=dataclasses.MISSING,
        name: str = "",
        metadata: Optional[Dict[str, Any]] = None,
        title: str = "",
        status: str = "",
        constraints: Optional[List[DataConstraint]] = None,
        options: Optional["Options"] = None,
        declare_attribute: bool = False,
        owner: Optional[Type["_ToscaType"]] = None,
        mapping: Union[None, str, List[str]] = None,
    ):
        if metadata is None:
            metadata = {}
        _default_factory = default_factory
        if default is dataclasses.MISSING:
            if default_factory is not dataclasses.MISSING:
                default = DEFAULT
            else:
                default = REQUIRED
        args = [
            self,
            default,
            dataclasses.MISSING,  # always set factory to missing
            field_type != ToscaFieldType.attribute,  # init
            True,  # repr
            None,  # hash
            True,  # compare
            metadata or {},
        ]
        if sys.version_info.minor > 9:
            args.append(True)  # kw_only
        if sys.version_info.minor > 13:
            args.append(None)  # doc
        dataclasses.Field.__init__(*args)
        self._default_factory = _default_factory
        self.owner = owner
        self._tosca_field_type = field_type
        self._tosca_name = name
        # note self.name and self.type are set later (in dataclasses._get_field)
        self.description: Optional[str] = None  # set in _shared_cls_to_yaml
        self.title = title
        self.status = status
        self.declare_attribute = declare_attribute
        self.constraints: List[DataConstraint] = constraints or []
        if options:
            options.set_options(self)
        self.deferred_property_assignments: Dict[str, Any] = {}
        self._type_info: Optional[TypeInfo] = None
        self.owner_type: Optional[Type["_ToscaType"]] = None
        self.mapping = mapping

    def __eq__(self, other: Any) -> bool:
        if self is other:
            return True

        if not isinstance(other, _Tosca_Field):
            return NotImplemented

        return (
            self.name == other.name
            and self.owner == other.owner
            and self.metadata == other.metadata
            and self.title == other.title
            and self.status == other.status
            and self.constraints == other.constraints
            and self.declare_attribute == other.declare_attribute
            and self.default == other.default
            and self._default_factory == other._default_factory
            and self.mapping == other.mapping
            and self.relationship == other.relationship
            and self.capability == other.capability
            and self.node == other.node
            and self.node_filter == other.node_filter
            and self.valid_source_types == other.valid_source_types
            and self.super_field == other.super_field
        )

    def __hash__(self) -> int:
        # Only include immutable and hashable fields
        return hash(
            (
                self.name,
                self.owner,
                self.title,
                self.status,
                self.declare_attribute,
                self._default_factory,
                self.relationship,
                self.capability,
                self.node,
                tuple(self.valid_source_types) if self.valid_source_types else None,
            )
        )

    def has_node_filter(self) -> bool:
        return bool(
            self.node_filter
            or (self.super_field and self.super_field.has_node_filter())
        )

    def has_node(self) -> bool:
        return bool(
            self.node
            or isinstance(self.default, Node)
            or (self.super_field and self.super_field.has_node())
        )

    def has_capability(self) -> bool:
        return bool(
            self.capability
            or isinstance(self.default, CapabilityEntity)
            or (self.super_field and self.super_field.has_capability())
        )

    def has_relationship(self) -> bool:
        return bool(
            self.relationship
            or isinstance(self.default, Relationship)
            or (self.super_field and self.super_field.has_relationship())
        )

    def set_constraint(self, val):
        if not global_state._in_process_class:
            # called via _class_init
            if isinstance(val, EvalData) or has_function(val):
                if self.tosca_field_type in [
                    ToscaFieldType.capability,
                    ToscaFieldType.artifact,
                ]:
                    raise AttributeError(
                        "can not set {val} on {self}: {self._tosca_field_type} attributes can't be references"
                    )
                if self.tosca_field_type == ToscaFieldType.requirement:
                    # if requirement and value is a Ref, set a node filter
                    self.add_node_filter(val)
                    return
        # val is a concrete value or self is a property or attribute
        # either way, set the default
        self._set_default(val)

    def set_property_constraint(self, name: str, val: Any):
        # if self is a requirement, name is a property on the target node or the relationship
        if (
            not global_state._in_process_class
            and self.tosca_field_type == ToscaFieldType.requirement
        ):
            # this called via _class_init
            # if requirement, set a node filter (val can be Ref or concrete value)
            self.add_node_filter(val, name)
            return

        # if self is a capability or artifact, name is a property on the capability or artifact
        # if self is property or attribute, name is a field on the value (which must be a datatype or map)
        if (not self.has_explicit_default_value()) or isinstance(
            self.default, EvalData
        ):
            # there's no value to set the attribute on!
            raise AttributeError(
                f"can not set value for {name} on {self}: property constraints require a concrete default value, not {type(self.default)}"
            )
        elif self.default is DEFAULT:
            # default exists but not created until object initialization
            # so we have to set this property later
            self.deferred_property_assignments[name] = val
        else:
            # XXX validate name is valid property and that val is compatible type
            # XXX mark default as a constraint
            # XXX default is shared across template instances and subtypes -- what about mutable values like dicts and basically all Toscatypes?
            setattr(self.default, name, val)

    def has_explicit_default_value(self) -> bool:
        return self.default not in [MISSING, REQUIRED, CONSTRAINED, SUBSTITUTE, DEFAULT]

    def _validate_name_is_property(self, name):
        # ensure that the give field name refers to a property or attribute
        assert self._tosca_field_type == ToscaFieldType.requirement
        ti = self.get_type_info_checked()
        if not ti:
            logger.warning(
                f"Could't check property {name} on {self.name}, unable to resolve type."
            )
            return
        # XXX ti.types[0] might not be a node type!
        field = ti.type.__dataclass_fields__.get(name)  # type: ignore
        if not field:
            # in _class_init() __dataclass_fields__ aren't set yet and the class attribute is the field
            field = getattr(ti.type, name, None)
            if not isinstance(field, _Tosca_Field):
                logger.warning(f"Property {name} is not present on {ti.type}")
                return
        if field.tosca_field_type not in [
            ToscaFieldType.property,
            ToscaFieldType.attribute,
            ToscaFieldType.builtin,
        ]:
            raise ValueError(
                f'{ti.types} Can not set "{name}" on {self}: "{name}" is a {field.tosca_field_type.name}, not a TOSCA property'
            )

    def add_node_filter(
        self,
        val,
        prop_name: Optional[str] = None,
        embedded: Optional[str] = None,
        artifact: bool = False,
    ):
        assert self._tosca_field_type == ToscaFieldType.requirement
        if self.node_filter is None:
            self.node_filter = {}
        self._set_node_filter_constraint(
            self.node_filter, val, prop_name, embedded, artifact
        )

    def _set_node_filter_constraint(
        self,
        root_node_filter: dict,
        val,
        prop_name: Optional[str] = None,
        embedded: Optional[str] = None,
        artifact: bool = False,
    ):
        if embedded:
            assert prop_name
            key = "artifacts" if artifact else "capabilities"
            cap_filters = root_node_filter.setdefault(key, [])
            for cap_filter in cap_filters:
                if list(cap_filter)[0] == embedded:
                    node_filter = cap_filter[embedded]
                    break
            else:
                node_filter = {}
                cap_filters.append({embedded: node_filter})
        else:
            node_filter = root_node_filter
        if prop_name is not None:
            if not embedded:
                self._validate_name_is_property(prop_name)
            prop_filters = node_filter.setdefault("properties", [])
            if isinstance(val, EvalData):
                val = val.set_start("$SOURCE")
            elif isinstance(val, DataConstraint):
                val = val.to_yaml()
            else:
                # XXX validate that val is compatible type
                val = {
                    "q": val
                }  # quote the value to distinguish from built-in tosca node_filters
            prop_filters.append({prop_name: val})
        else:
            match_filters = root_node_filter.setdefault("match", [])
            if isinstance(val, _DataclassType) and issubclass(val, ToscaType):
                # its a DataType class
                val = dict(get_nodes_of_type=val.tosca_type_name())
            else:
                # XXX if val is a node, create ref:
                # val = EvalData({"eval": "::"+ val._name})
                assert isinstance(val, EvalData), val
                val = val.as_expr
            if val not in match_filters:
                match_filters.append(val)

    def _set_default(self, val):
        if isinstance(val, DataConstraint):
            if self.tosca_field_type not in [
                ToscaFieldType.property,
                ToscaFieldType.attribute,
            ]:
                raise ValueError(
                    "Value constraints can not be assigned to a TOSCA "
                    + self.tosca_field_type.name
                )
            else:
                self.constraints.append(val)
        else:
            # XXX we can be smarter based on val type, e.g. node or relationship template and merge with the existing default values
            # XXX validate that val is compatible type
            # XXX mark default as a constraint
            # XXX default is shared across template instances and subtypes -- what about mutable values like dicts and basically all Toscatypes?
            self.default = val
            self.default_factory = MISSING

    def as_ref_expr(self) -> str:
        if self.tosca_field_type in [
            ToscaFieldType.property,
            ToscaFieldType.attribute,
        ]:
            return self.tosca_name
        elif self.tosca_field_type == ToscaFieldType.requirement:
            return ".targets::" + self.tosca_name
            # but if accessing the relationship template, need to use the form below
        elif self.name == "_target":  # special case
            return ".target"
        else:
            assert self.tosca_field_type
            return f".{self.tosca_field_type.value}::[.name={self.tosca_name}]"

    def _resolve_class(self, _type):
        assert self.owner, (self, _type)
        return self.owner._resolve_class(_type)

    @staticmethod
    def find_type_info(owner: Type["_ToscaType"], _type) -> TypeInfo:
        # Mirror the pre-resolve in pytype_to_tosca_schema
        if isinstance(_type, ForwardRef):
            arg: Optional[str] = _type.__forward_arg__
        elif isinstance(_type, str):
            arg = _type
        else:
            arg = None
        if arg and ("_getitem_(" in arg or "[" in arg or "|" in arg or "." in arg):
            try:
                _type = _string_to_type(arg, owner)
            except (NameError, TypeError, SyntaxError, AttributeError):
                pass
        type_info = pytype_to_tosca_type(_type)
        types = tuple(owner._resolve_class(t, True) for t in type_info.types)
        return type_info._replace(types=types)

    def get_type_info(self) -> TypeInfo:
        if not self._type_info:
            assert self.owner
            self._type_info = self.find_type_info(self.owner, self.type)
        return self._type_info

    def get_type_info_checked(self) -> Optional[TypeInfo]:
        try:
            return self.get_type_info()
        except NameError as e:
            logger.warning("error while converting python to yaml: " + str(e))
            return None

    def guess_field_type(self) -> ToscaFieldType:
        type_info = self.get_type_info()
        has_capability = False
        field_type = ToscaFieldType.property
        for _type in type_info.types:
            if not isinstance(_type, type):
                continue
            if issubclass(_type, Node) or issubclass(_type, Relationship):
                field_type = ToscaFieldType.requirement
                break
            elif issubclass(_type, ArtifactEntity):
                field_type = ToscaFieldType.artifact
                break
            elif issubclass(_type, CapabilityEntity):
                has_capability = True
        else:
            if has_capability:
                field_type = ToscaFieldType.capability
        return field_type

    @property
    def tosca_field_type(self) -> ToscaFieldType:
        if self._tosca_field_type is None:
            self._tosca_field_type = self.guess_field_type()
        return self._tosca_field_type

    @property
    def tosca_name(self) -> str:
        return self._tosca_name or self.name

    @property
    def section(self) -> str:
        return self.tosca_field_type.value

    def _get_default_from_factory(self, obj=None) -> Any:
        factory = self._default_factory
        if factory is dataclasses.MISSING:
            if self.has_explicit_default_value():
                return self.default
            type_info = self.get_type_info()
            if self._tosca_field_type == ToscaFieldType.requirement:
                for t in type_info.simple_types:
                    if issubclass(t, Node):
                        factory = t
                        break
                else:
                    factory = type_info.types[0]
            else:
                factory = type_info.collection or type_info.type
        elif hasattr(factory, "_is_template_function"):
            return factory(_DataclassTypeProxy(self.owner, obj))  # type: ignore
        return factory()

    def to_yaml(
        self,
        converter: Optional["PythonToYaml"],
        template: Optional["ToscaType"] = None,
    ) -> dict:
        if self.tosca_field_type == ToscaFieldType.property:
            field_def = self._to_property_yaml()
        elif self.tosca_field_type == ToscaFieldType.attribute:
            field_def = self._to_attribute_yaml()
        elif self.tosca_field_type == ToscaFieldType.requirement:
            field_def = self._to_requirement_yaml(converter, template)
        elif self.tosca_field_type == ToscaFieldType.capability:
            field_def = self._to_capability_yaml()
        elif self.tosca_field_type == ToscaFieldType.artifact:
            field_def = self._to_artifact_yaml(converter)
        elif self.name == "_target":  # _target handled in _to_requirement_yaml
            return {}
        elif self.name in [
            "_targets",
            "_members",
        ]:
            return {
                self.tosca_name: [
                    t.tosca_type_name() for t in self.get_type_info().types
                ]
            }
        elif self.tosca_field_type == ToscaFieldType.builtin:
            return {}
        else:
            assert False, self
        # note: description needs to be set when parsing ast
        if self.description:
            field_def["description"] = self.description
        if self.metadata:
            field_def.setdefault("metadata", {}).update(metadata_to_yaml(self.metadata))
        return {self.tosca_name: field_def}

    def _get_occurrences(self):
        occurrences = [1, 1]
        info = self.get_type_info_checked()
        if not info:
            return occurrences
        if info.optional or self.default == ():
            occurrences[0] = 0
        if info.collection is list:
            occurrences[1] = "UNBOUNDED"  # type: ignore
        return occurrences

    def _add_occurrences(self, field_def: dict, default=(1, 1)) -> None:
        occurrences = self._get_occurrences()
        if occurrences != list(default):
            field_def["occurrences"] = occurrences

    def _resolve_toscaname(self, candidate: Union[str, Type["ToscaType"]]) -> str:
        if isinstance(candidate, str):
            try:
                candidate = self._resolve_class(candidate)
            except (NameError, AttributeError):
                return candidate  # type: ignore # assume it's a tosca type name
        return candidate.tosca_type_name()  # type: ignore

    def _add_constraints_yaml(
        self,
        req_def: Dict[str, Any],
        always_include_type_constraints: bool,
    ) -> None:
        # adding the requirement types directly to a template causes the solver to match based on the type
        # so setting always_include_type_constraints to True forces that
        if self.node:
            req_def["node"] = self._resolve_toscaname(self.node)
        if self.capability:
            req_def["capability"] = self._resolve_toscaname(self.capability)
        if self.relationship:
            req_def["relationship"] = self._resolve_toscaname(self.relationship)
        info = self.get_type_info_checked()
        if info and (
            always_include_type_constraints
            or not self.super_field
            or self.super_field.get_type_info_checked() != info
        ):
            target_typeinfo = None
            # don't override node templates unless always_include_type_constraints is set
            set_node_type = "node" not in req_def and (
                always_include_type_constraints or not self.has_node()
            )
            for _type in info.types:
                if issubclass(_type, Relationship):
                    if (
                        not self.has_relationship()
                    ):  # don't override relationship templates
                        req_def["relationship"] = _type.tosca_type_name()
                    target_field = _type.__dataclass_fields__.get("_target")
                    target_typeinfo = cast(
                        _Tosca_Field, target_field
                    ).get_type_info_checked()
                elif issubclass(_type, CapabilityEntity):
                    if not self.has_capability():  # don't override capability names
                        req_def["capability"] = _type.tosca_type_name()
                elif issubclass(_type, Node):
                    if set_node_type:
                        req_def["node"] = _type.tosca_type_name()
            if target_typeinfo and "node" not in req_def and set_node_type:
                # fallback to the relationship's target's type if it's not just "Node"
                node_type_name = target_typeinfo.type.tosca_type_name()  # type: ignore
                if node_type_name != Node.__name__:
                    req_def["node"] = node_type_name
        if self.node_filter:
            req_def["node_filter"] = to_tosca_value(self.node_filter)

    def _to_requirement_yaml(
        self,
        converter: Optional["PythonToYaml"],
        template: Optional["ToscaType"] = None,
    ) -> Dict[str, Any]:
        req_def: Dict[str, Any] = yaml_cls()
        if template:
            value = template.__dict__[self.name]  # skip __getattribute__
        else:
            value = self.default
        self._add_constraints_yaml(
            req_def,
            bool(template and value is CONSTRAINED and not self.has_node_filter()),
        )
        if converter:
            if value not in [MISSING, CONSTRAINED, SUBSTITUTE, REQUIRED, DEFAULT]:
                # if value is None or () only set if we're overriding an explicit default
                if value or (
                    self.super_field
                    and (
                        (
                            self.super_field.has_explicit_default_value()
                            and self.super_field.default
                        )
                        or self.super_field.has_node_filter()
                    )
                ):
                    # XXX handle when value is a sequence
                    converter.set_requirement_value(req_def, self, value, self.name)
        if self.super_field:
            default_occurrences = self.super_field._get_occurrences()
        else:
            default_occurrences = [1, 1]
        self._add_occurrences(req_def, default_occurrences)
        return req_def

    def _to_capability_yaml(self) -> Dict[str, Any]:
        info = self.get_type_info_checked()
        if not info:
            return yaml_cls()
        _type = info.type
        assert issubclass(_type, _ToscaType), (self, info.type)
        cap_def: dict = yaml_cls(type=_type.tosca_type_name())
        if self.super_field:
            default_occurrences = self.super_field._get_occurrences()
        else:
            default_occurrences = [1, 1]
        self._add_occurrences(cap_def, default_occurrences)
        # XXX if self.default or self.default_factory: save properties
        if self.valid_source_types:  # is not None: XXX only set to [] if declared
            cap_def["valid_source_types"] = self.valid_source_types
        return cap_def

    def _get_default_value(self):
        if self.default == DEFAULT:
            return self._get_default_from_factory()
        elif self.default not in [MISSING, REQUIRED, CONSTRAINED, SUBSTITUTE]:
            return self.default
        if self.default_factory and self.default_factory is not dataclasses.MISSING:
            if hasattr(self.default_factory, "_is_template_function"):
                return self.default_factory(_DataclassTypeProxy(self.owner))  # type: ignore
            return self.default_factory()
        else:
            return dataclasses.MISSING

    def _to_artifact_yaml(self, converter: Optional["PythonToYaml"]) -> Dict[str, Any]:
        default = self._get_default_value()
        if default and default is not dataclasses.MISSING:
            return default.to_template_yaml(converter)
        info = self.get_type_info_checked()
        if not info:
            return yaml_cls()
        _type = info.type
        assert issubclass(_type, _ToscaType), (self, type)
        type_only_def: dict = yaml_cls(type=_type.tosca_type_name())
        return type_only_def

    def pytype_to_tosca_schema(self, _type) -> Tuple[dict, bool]:
        # Strings reach us when `from __future__ import annotations` is
        # in effect (PEP 563 stores `__annotations__` as raw source) and
        # `ForwardRef`s reach us via the older runtime-evaluated path.
        # In either case, a string carrying a generic / PEP-604 / dotted
        # / safe-mode-rewritten annotation needs to be pre-resolved to a
        # real type so pytype_to_tosca_type's collection-extraction code
        # paths see the proper origin/args.
        if isinstance(_type, ForwardRef):
            arg: Optional[str] = _type.__forward_arg__
        elif isinstance(_type, str):
            arg = _type
        else:
            arg = None
        if (
            arg
            and self.owner is not None
            and ("_getitem_(" in arg or "[" in arg or "|" in arg or "." in arg)
        ):
            try:
                _type = _string_to_type(arg, self.owner)
            except (NameError, TypeError, SyntaxError, AttributeError):
                pass  # leave as-is; let downstream surface the error
        info = pytype_to_tosca_type(_type)
        _type = info.type
        schema: Dict[str, Any] = {}
        if info.collection is dict:
            tosca_type = "map"
        elif info.collection is list:
            tosca_type = "list"
        elif info.type is Any or _get_type_name(info.type) == "Any":
            tosca_type = "any"
        else:
            _type = self._resolve_class(info.type)
            if _type is Any or str(_type) == "typing.Any":
                tosca_type = "any"
            else:
                tosca_type = PYTHON_TO_TOSCA_TYPES.get(_get_type_name(_type), "")
            if not tosca_type:  # it must be a datatype
                if not issubclass(_type, _BaseDataType):
                    raise TypeError(f"unrecognized value type: {_type}")
                tosca_type = _type.tosca_type_name()
                metadata = _type._get_property_metadata()
                if metadata:
                    schema["metadata"] = metadata
        schema["type"] = tosca_type
        if info.collection:
            entry_schema = self.pytype_to_tosca_schema(_type)[0]
            if len(entry_schema) > 1 or entry_schema["type"] != "any":
                schema["entry_schema"] = entry_schema
        if info.metadata:
            # An unresolved name in the annotation (e.g. a constraint whose
            # import is missing) is deferred to a ForwardRef rather than
            # raising. Dropping it silently yields an empty constraint list and
            # a type that validates anything, so surface it instead.
            for c in info.metadata:
                if isinstance(c, ForwardRef):
                    raise NameError(
                        f"can't resolve {c.__forward_arg__} in the type annotation"
                        f" for {self.name}: is its import missing?"
                    )
            schema["constraints"] = [
                c.to_yaml() for c in info.metadata if isinstance(c, DataConstraint)
            ]
        return schema, info.optional

    def _to_attribute_yaml(self) -> dict:
        # self.type is from __annotations__
        prop_def, optional = self.pytype_to_tosca_schema(self.type)
        if self.constraints:
            prop_def.setdefault("constraints", []).extend(
                c.to_yaml() for c in self.constraints
            )
        default_field = self.owner._default_key if self.owner else "default"
        default = self._get_default_value()
        if default is not None and default is not dataclasses.MISSING:
            # only set the default to null if required (not optional)
            prop_def[default_field] = to_tosca_value(default)
        if self.title:
            prop_def["title"] = self.title
        if self.status:
            prop_def["status"] = self.status
        if self.mapping:  # outputs only
            prop_def["mapping"] = self.mapping
        return prop_def

    def _to_property_yaml(self) -> dict:
        # self.type is from __annotations__
        prop_def, optional = self.pytype_to_tosca_schema(self.type)
        if optional:  # omit if required is True (the default)
            prop_def["required"] = False
        if self.constraints:
            prop_def.setdefault("constraints", []).extend(
                c.to_yaml() for c in self.constraints
            )
        default_field = self.owner._default_key if self.owner else "default"
        default = self._get_default_value()
        if default is not dataclasses.MISSING:
            if default is not None or not optional:
                # only set the default to null when if property is required
                prop_def[default_field] = to_tosca_value(default)
        if self.title:
            prop_def["title"] = self.title
        if self.status:
            prop_def["status"] = self.status
        return prop_def

    @staticmethod
    def infer_field(owner_class, name, value):
        if isinstance(value, _Tosca_Field):
            value.name = name
            if not value.type:
                # try to deduce type
                if value.has_explicit_default_value() and not isinstance(
                    value.default, EvalData
                ):
                    value.type = type(value.default)
                elif isinstance(value._default_factory, type):  # its a ctor
                    value.type = value._default_factory
            return value
        field = _Tosca_Field[_T](None, owner=owner_class, default=value)
        field.name = name
        if isinstance(value, FieldProjection):
            field.type = value.field.type
            field._tosca_field_type = value.field._tosca_field_type
        elif isinstance(value, (type(None), type(()), EvalData)):
            field.type = object
        else:
            field.type = type(value)
        return field


_EvalDataExpr = Union[str, None, Dict[str, Any], List[Any]]


class _GetName:
    # use this to lazily evaluate a template's name because might not be set correctly until yaml generation time.
    def __init__(self, obj: "ToscaType"):
        self.obj = obj

    def __str__(self) -> str:
        if self.obj._type_name in _TopologyParameter.type_names:
            return f"::root::{self.obj._type_name}"
        if isinstance(self.obj, _OwnedToscaType):
            return self.obj.get_embedded_name() or self.obj._name or "???"
        return self.obj._name or "???"


def has_function(obj: object, seen=None) -> bool:
    if seen is None:
        seen = set()
    if id(obj) in seen:
        return False
    else:
        seen.add(id(obj))
    if isinstance(obj, EvalData) or functions.is_function(obj):
        return True
    elif isinstance(obj, collections.abc.Mapping):
        return any(has_function(i, seen) for i in obj.values())
    elif isinstance(obj, (collections.abc.MutableSequence, tuple)):
        return any(has_function(i, seen) for i in obj)
    return False


class EvalData:
    "An internal wrapper around JSON/YAML data that may contain TOSCA functions or `eval expressions` and will be evaluated at runtime."

    _template_section: str = ""

    def __init__(
        self,
        expr: Union["EvalData", _EvalDataExpr, Callable],
        path: Optional[List[Union[str, _GetName]]] = None,
    ):
        if isinstance(expr, EvalData):
            expr = expr.expr
        elif callable(expr):
            if hasattr(expr, "_is_template_function"):
                expr = cast(EvalData, expr(None)).expr
            else:
                expr = {"eval": dict(computed=f"{expr.__module__}:{expr.__qualname__}")}
        self._expr: _EvalDataExpr = expr
        self._path = path
        self._foreach = None
        # NB: need to update FieldProjection.__setattr__ if adding an attribute here

    @property
    def as_expr(self) -> _EvalDataExpr:
        if not self._path:
            expr = self._expr
        else:
            expr = {"eval": "::".join([str(segment) for segment in self._path])}
        if self._foreach is not None:
            if isinstance(expr, dict):
                expr["foreach"] = self._foreach
            else:
                raise ValueError(f"cannot set foreach on {expr}")
        return expr

    def to_yaml(self, dict_cls=None):
        return to_tosca_value(self.expr, dict_cls or yaml_cls)

    @property
    def expr(self) -> _EvalDataExpr:
        try:
            from unfurl.result import serialize_value

            return serialize_value(self.as_expr)
        except ImportError:
            return self.as_expr  # in case this package is used outside of unfurl

    def as_ref(self, options=None):
        from unfurl.result import serialize_value

        if options:
            return serialize_value(self.expr, **options)
        return serialize_value(self.expr)

    def set_start(self, root: str) -> Self:
        # set source if expr is relative
        if self._path:
            # leading empty string means absolute path ("::".join(_path))
            if self._path[0] != "":
                new = copy.copy(self)
                new._path = copy.copy(new._path)
                assert new._path
                new._path.insert(0, root)
                return new
        elif isinstance(self._expr, dict):
            expr = self._expr.get("eval")
            if expr and isinstance(expr, str) and expr[0] not in ["$", ":"]:
                new = copy.copy(self)
                new._expr = copy.copy(self._expr)
                new._expr["eval"] = root + "::" + expr
                return new
        return self

    def __getattr__(self, key) -> Optional["EvalData"]:
        key = str(key)
        if key.startswith("__"):
            raise AttributeError(key)
        new = self._project(key)
        if not new:
            raise AttributeError(f"cannot access {key} on {self}")
        return new

    def __getitem__(self, key) -> Self:
        if isinstance(self._expr, (dict, list)) and "eval" not in self._expr:
            # data with embedded expression, only return a EvalData if the resolved item has an expression
            val = self._expr[key]
            if has_function(val):
                return EvalData(val)  # type: ignore
            return val
        new = self._project(str(key))
        if not new:
            raise KeyError(key)
        return new

    def _project(self, key: str):
        if self._path:
            new = copy.copy(self)
            new._path = copy.copy(new._path)
            assert new._path
            new._path.append(key)
            return new
        elif isinstance(self._expr, dict):
            expr = self._expr.get("eval")
            new = copy.copy(self)
            new._expr = copy.copy(self._expr)
            if isinstance(expr, str):
                new._expr["eval"] = expr + "::" + key
            elif isinstance(expr, dict) and "select" not in expr:
                new._expr["select"] = key
            else:
                return None
            return new
        return None

    def set_foreach(self, foreach):
        self._foreach = foreach

    def map(self, func: "EvalData") -> "EvalData":
        # return a copy of self with a  "foreach" clause added
        # that applies ``func`` to each item.
        # assumes ``func`` is an expression function that takes one argument and sets that argument to ``$item``.
        if (
            isinstance(func.expr, dict)
            and functions.is_function(func.expr)
            and isinstance(self.expr, dict)
            and functions.is_function(self.expr)
        ):
            ref = copy.deepcopy(self.expr)
            map_expr = copy.deepcopy(func.expr)
            inner = map_expr and map_expr["eval"]
            if isinstance(inner, dict):
                name = next(iter(inner))  # assume first key is the function name
                inner[name] = {"eval": "$item"}
                ref["foreach"] = map_expr
                return EvalData(ref)
        raise ValueError(f"cannot map {self.expr} with {func.expr}")

    def _op(self, op, other) -> "EvalData":
        return EvalData({"eval": {op: [self, other]}})

    def __add__(self, other) -> "EvalData":
        return self._op("add", other)

    def __sub__(self, other) -> "EvalData":
        return self._op("sub", other)

    def __mul__(self, other) -> "EvalData":
        return self._op("mul", other)

    def __truediv__(self, other) -> "EvalData":
        return self._op("truediv", other)

    def __floordiv__(self, other) -> "EvalData":
        return self._op("floordiv", other)

    def __mod__(self, other) -> "EvalData":
        return self._op("mod", other)

    def __str__(self) -> str:
        """Represent this as a jinja2 expression so we can embed expressions in f-strings"""
        expr = self.expr
        if isinstance(expr, dict):
            expr = expr.get("eval")
            if isinstance(expr, str):
                jinja = f"'{expr}' | eval"
            else:
                jinja = f"{self.expr} | map_value"
            return "{{ " + jinja + " }}"
        elif isinstance(expr, list):
            return "{{ " + str(expr) + "| map_value }}"
        return str(expr or "")

    def __repr__(self):
        return f"EvalData({self.expr})"

    # note: we need this to prevent dataclasses error on 3.11+: mutable default for field
    def __hash__(self) -> int:
        return hash(str(self.expr))

    def __eq__(self, __value: object) -> bool:
        expr = self.expr
        if isinstance(__value, type(expr)):
            return expr == __value
        elif isinstance(__value, EvalData):
            return expr == __value.expr
        return False


_Ref = EvalData


def Eval(value: Any) -> Any:
    "Use this function to specify that a value is or contains a TOSCA function or eval expressions. For example, for property default values."
    if global_state.mode == "runtime":
        return value
    else:
        return EvalData(value)


# XXX class RefList(Ref)


class _TemplateRef:
    def __init__(self, name: str):
        self.name = name

    def to_yaml(self, *ignore) -> str:
        # assume this will be used in contexts where the template is referenced by name
        return self.name


class FieldProjection(EvalData):
    """An `EvalData` subclass that references a TOSCA field or a projection off a tosca field (i.e. a field reference from a field reference). These are generally invisible to user code but during "parse" mode, `ToscaType` attribute references return these "under the hood" but we use `type punning <https://en.wikipedia.org/wiki/Type_punning>`_ so that a Python static type checker won't know this, allowing user code to operate on them as if they were the concrete values declared on the class. Since field projections are used to generate the YAML that a TOSCA orchestrator consumes, a Python type checker can catch validation errors before a blueprint is deployed.

    You can explicitly get a `FieldProjection` using `get_ref`"""

    # created by _DataclassTypeProxy, invoked via _class_init
    # and ToscaType.__getattribute__
    # and by _FieldDescriptor.__get__

    def __init__(
        self, field: _Tosca_Field, parent: Optional["FieldProjection"] = None, obj=None
    ):
        # currently don't support projections that are requirements
        expr = field.as_ref_expr()
        if parent and isinstance(parent.expr, dict) and "eval" in parent.expr:
            # XXX map to tosca name but we can't do this now because it might be too early to resolve the attribute's type
            expr = parent.expr["eval"] + "::" + expr
        if obj:
            super().__init__(None, ["", _GetName(obj), expr])
        else:
            super().__init__(dict(eval=expr))
        self.field = field
        self.parent = parent
        self.obj = obj

    def __getattr__(self, name) -> Optional["EvalData"]:
        if name.startswith("__"):
            raise AttributeError(name)
        if name in ["_name", "tosca_name"]:
            return self._project(".name")
        # unfortunately _class_init is called during class construction type
        # so _resolve_class might not work with forward references defined in the same module
        try:
            ti = self.field.get_type_info()
        except NameError:
            # couldn't resolve the type
            # XXX if current field type isn't a requirement we can assume name is property
            raise AttributeError(
                f'Can\'t project "{name}" from "{self}": Could not resolve {self.type}'
            )
        cls = ti.type
        if not issubclass(cls, ToscaType):
            # we're a regular value, project as EvalData
            return super().__getattr__(name)
        if global_state._operation_proxy:
            proxied = global_state._operation_proxy.handleattr(self, name)
            if proxied is not MISSING:  # handled
                return proxied
        field = cls.__dataclass_fields__.get(name)
        if not field:
            # __dataclass_fields__ might not be updated yet, do a regular getattr
            field = getattr(cls, name)
        if not isinstance(field, _Tosca_Field):
            raise AttributeError(f"{cls} has no field '{name}'")
        return FieldProjection(field, self)

    def __setattr__(self, name, val):
        if name in [
            "_expr",
            "_path",
            "_foreach",
            "field",
            "parent",
            "tosca_name",
            "obj",
        ]:
            object.__setattr__(self, name, val)
            return

        if self.obj:
            raise ValueError(
                f'"{self.field.name}" is a type constraint, can not be modified by individual templates'
            )

        if self.parent:
            if self.parent.field.tosca_field_type == ToscaFieldType.requirement:
                self.set_requirement_constraint(val, name, None, False)
            else:
                raise ValueError(
                    f"Can't set {name} on {self}: Only one level of field projection currently supported"
                )
        else:
            self.field.set_property_constraint(name, val)

    def __delattr__(self, name):
        raise AttributeError(name)

    def get_requirement_filter(self, tosca_name: str):
        """
        node_filter:
            requirements:
              - host:
                  description: A compute instance with at least 2000 MB of RAM memory.
        """
        if self.parent:
            if self.parent.field.tosca_field_type == ToscaFieldType.requirement:
                node_filter = self.parent.get_requirement_filter(self.field.tosca_name)
            else:
                raise ValueError(
                    f"Can't create a requirement_filter on {self}: Only one level of field projection currently supported"
                )
        else:
            if self.field.node_filter is None:
                self.field.node_filter = {}
            node_filter = self.field.node_filter
        req_filters = node_filter.setdefault("requirements", [])
        for req_filter in req_filters:
            if tosca_name in req_filter:
                return req_filter[tosca_name].setdefault("node_filter", {})
        req_filter = {}
        req_filters.append({tosca_name: {"node_filter": req_filter}})
        return req_filter

    @property
    def tosca_name(self):
        return self.field.tosca_name

    def set_requirement_constraint(
        self, val, name, embedded: Optional[str], artifact: bool
    ):
        assert self.field.tosca_field_type == ToscaFieldType.requirement
        if self.parent:
            node_filter = self.parent.get_requirement_filter(self.field.tosca_name)
            self.field._set_node_filter_constraint(node_filter, val, name)
        else:
            self.field.add_node_filter(val, name, embedded, artifact)

    def apply_constraint(self, c: DataConstraint):
        if self.field.tosca_field_type in [
            ToscaFieldType.property,
            ToscaFieldType.attribute,
            ToscaFieldType.builtin,
        ]:
            if self.parent and self.parent.field.tosca_field_type in (
                ToscaFieldType.capability,
                ToscaFieldType.artifact,
            ):
                embedded = self.parent.field.tosca_name
                parent = self.parent.parent
                embedded_type = self.parent.field.tosca_field_type
                if (
                    not parent
                    or parent.field.tosca_field_type != ToscaFieldType.requirement
                ):
                    raise ValueError(
                        f"Can not create node filter with {embedded_type.name} '{embedded}', expression doesn't reference a requirement."
                    )
            else:
                parent = self.parent
                embedded = None
                embedded_type = None
            if parent and parent.field.tosca_field_type == ToscaFieldType.requirement:
                parent.set_requirement_constraint(
                    c,
                    self.field.tosca_name,
                    embedded,
                    embedded_type == ToscaFieldType.artifact,
                )
            else:
                self.field.constraints.append(c)
        else:
            raise ValueError(
                "Value constraints can not be assigned to a TOSCA "
                + self.field.tosca_field_type.name
            )


def get_annotations(o):
    # return __annotations__ (but not on base classes)
    # see https://docs.python.org/3/howto/annotations.html
    if sys.version_info.minor > 13:
        import annotationlib

        return annotationlib.get_annotations(o, format=annotationlib.Format.FORWARDREF)
    elif sys.version_info.minor > 9:
        # this calls eval
        return inspect.get_annotations(o)  # type: ignore
    elif isinstance(o, type):
        return o.__dict__.get("__annotations__", {})
    else:
        return getattr(o, "__annotations__", {})


class _DataclassTypeProxy:
    # this is wraps the data type class passed to _class_init
    # we need this to because __setattr__ and __set__ descriptors don't work on cls attributes
    # (and __set_name__ isn't called after class initialization)

    def __init__(self, cls, obj=None):
        self.cls = cls
        self._obj = obj

    def __getattr__(self, name):
        # we need to check the base class's __dataclass_fields__ first
        fields = getattr(self.cls, "__dataclass_fields__", {})
        if name in ("_name", "tosca_name"):
            return EvalData(dict(eval=".name"))
        val = fields.get(name)
        if not val:
            # but our __dataclass_fields__ isn't updated yet, do a regular getattr
            val = getattr(self._obj or self.cls, name)
        if isinstance(val, _Tosca_Field):
            return FieldProjection(val, None)
        return val

    def __setattr__(self, name, val):
        if name == "cls" or name == "_obj":
            object.__setattr__(self, name, val)
        elif not hasattr(self.cls, name):
            setattr(self.cls, name, val)
        else:
            attr = getattr(self.cls, name)
            if isinstance(attr, _Tosca_Field):
                attr.set_constraint(val)
            else:
                setattr(self.cls, name, val)


def is_data_field(obj) -> bool:
    # exclude Input and Output classes
    return (
        not callable(obj)
        and not inspect.ismethoddescriptor(obj)
        and not inspect.isdatadescriptor(obj)
    )


def _find_base_field(cls: type, name: str) -> Optional[_Tosca_Field]:
    for base in cls.__bases__:
        base_field = getattr(base, "__dataclass_fields__", {}).get(name)
        if isinstance(base_field, _Tosca_Field):
            return base_field
    return None


def _make_dataclass(cls):
    kw = dict(
        init=True,
        repr=True,
        eq=True,
        order=False,
        unsafe_hash=True,
        frozen=False,
    )
    if sys.version_info.minor > 9:
        kw["match_args"] = True
        kw["kw_only"] = True
        kw["slots"] = False
    if sys.version_info.minor > 10:
        kw["weakref_slot"] = False
    # we need _Tosca_Fields not dataclasses.Fields
    # so for any declarations of tosca fields (properties, requirements, etc)
    # missing a _Tosca_Fields, set one before calling _process_class()
    previous_mode = global_state.mode
    global_state.mode = "parse"
    global_state._in_process_class = True
    try:
        annotations = get_annotations(cls)
        if annotations:
            for name, annotation in annotations.items():
                if annotation is Callable or annotation == "Callable":
                    continue
                if name[0] != "_" or name in [
                    "_target",
                    "_targets",
                    "_members",
                    "_version",
                ]:
                    field = None
                    default = getattr(cls, name, REQUIRED)
                    if cls._handle_builtin_field(name, default, annotation):
                        continue
                    base_field = _find_base_field(cls, name)
                    if not isinstance(default, dataclasses.Field):
                        if base_field:
                            field = _Tosca_Field(
                                base_field._tosca_field_type,
                                default,
                                name=base_field._tosca_name,
                                owner=cls,
                            )
                        else:
                            if default is not REQUIRED and name not in cls.__dict__:
                                # attribute is defined on a base class but its not a tosca field
                                # XXX maybe allow default if its compatible with the annotation?
                                default = REQUIRED  # so don't use it as the default
                                # (and the type checker should flag this if the types aren't compatible)
                            # XXX or not InitVar or ClassVar
                            field = _Tosca_Field(None, default, owner=cls)
                        setattr(cls, name, field)
                    elif isinstance(default, _Tosca_Field):
                        default.owner = cls
                        field = default
                    if field:
                        field.name = name
                        field.type = annotation
                        field.super_field = base_field
                        cls._post_field_init(field)
        else:
            annotations = {}
            cls.__annotations__ = annotations
        if (
            cls.__module__ != __name__
        ):  # if class is in a different module than this file
            updated = False
            for name, value in cls.__dict__.items():
                if name[0] != "_" and name not in annotations and is_data_field(value):
                    _field = cls._handle_builtin_field(name, value, None)
                    if _field:
                        annotations[name] = _field.type
                        updated = True
                        continue
                    base_field = _find_base_field(cls, name)
                    if isinstance(value, _Tosca_Field):
                        value.owner = cls
                        field = value
                        value = field.default
                    elif base_field:
                        field = _Tosca_Field(
                            base_field._tosca_field_type,
                            value,
                            owner=cls,
                        )
                    else:
                        # for unannotated class attributes try to infer if they are TOSCA fields
                        field = _Tosca_Field.infer_field(cls, name, value)
                    if field:
                        if not field.type:
                            if base_field:
                                field.type = base_field.type
                            else:
                                field.type = _Tosca_Field.infer_field(
                                    cls, name, value
                                ).type
                        annotations[name] = field.type
                        updated = True
                        field.super_field = base_field
                        cls._post_field_init(field)
                        setattr(cls, name, field)
            if updated:
                cls.__annotations__ = annotations

        _class_init = cls.__dict__.get("_class_init")
        if _class_init:
            global_state._in_process_class = False
            # _class_init should be a classmethod descriptor
            _class_init.__get__(None, _DataclassTypeProxy(cls))()
            global_state._in_process_class = True
        if not getattr(cls, "__doc__"):
            cls.__doc__ = " "  # suppress dataclass doc string generation
        assert (
            cls.__module__ in sys.modules
        ), cls.__module__  # _process_class checks this
        if cls._dataclass_args:
            kw.update(cls._dataclass_args)
        cls = dataclasses._process_class(cls, **kw)  # type: ignore
        # note: _process_class replaces each field with its default value (or deletes the attribute)
        # replace those with _FieldDescriptors to allow class level attribute access to be customized
        for name in annotations:
            if name[0] != "_":
                field = cls.__dataclass_fields__.get(name)
                if field and isinstance(field, _Tosca_Field):
                    setattr(cls, name, _FieldDescriptor(field))
    finally:
        global_state._in_process_class = False
        global_state.mode = previous_mode
    return cls


_PT = TypeVar("_PT", bound="ToscaType")


class InstanceProxy(Generic[_PT]):
    """
    Base class for integrating with an TOSCA orchestrator.
    Subclasses of this class can impersonate ToscaTypes and proxy values from the equivalent instances managed by the orchestrator.
    """

    _cls: Type[_PT]
    _obj: Optional[_PT]

    def __str__(self):
        return f"<{self.__class__.__name__} of {self._cls} at {hex(id(self))}>"

    def __repr__(self):
        return f"<{self.__class__.__name__} of {self._cls} at {hex(id(self))}>"

    def _getattr(self, name):
        val = getattr(self._obj or self._cls, name)
        if callable(val):
            if isinstance(val, types.MethodType) and val.__self__ is self._obj:
                # so we can call with proxy as self
                val = val.__func__
            elif (
                isinstance(val, functools.partial)
                and val.args
                and val.args[0] is self._obj
            ):
                val = val.func
            else:
                return val
            # should have been set by _invoke() earlier in the call stack.
            assert global_state.context
            return functools.partial(val, self)
        return val


class _DataclassType(type):
    def __set_name__(self, owner, name):
        # only on the class declared in the Namespace, not one it names that
        # another module declared and shares; module names needn't be unique,
        # so a class keeps the first
        if (
            issubclass(owner, Namespace)
            and self.__module__ == owner.__module__
            and self.__qualname__ == f"{owner.__qualname__}.{self.__name__}"
            and "_namespace" not in self.__dict__
        ):
            self._namespace = owner.get_defs()

    def __new__(cls, name, bases, dct):
        x = super().__new__(cls, name, bases, dct)
        x = _make_dataclass(x)
        x.register_type(dct.get("_type_name", name))  # type: ignore
        return x

    def __instancecheck__(cls, inst) -> bool:
        """Implement isinstance(inst, cls)."""
        if isinstance(inst, InstanceProxy):
            return issubclass(inst._cls, cls)
        return type.__instancecheck__(cls, inst)

    def __subclasscheck__(cls, sub: type) -> bool:
        """Implement issubclass(sub, cls)."""
        if sub is None:
            return False
        try:
            if issubclass(sub, InstanceProxy):
                sub = sub._cls
        except Exception:  # sub is not a class
            logging.error(f"subclasscheck {sub} for {cls} failed: {type(sub)}")
            return False
        return type.__subclasscheck__(cls, sub)


class _Tosca_Fields_Getter:
    def __get__(self, obj, objtype=None) -> List[_Tosca_Field]:
        # only get the fields explicitly declared on the obj or class
        target = obj or objtype
        annotations = get_annotations(target)
        return [
            f
            for f in dataclasses.fields(target)
            if isinstance(f, _Tosca_Field) and f.name in annotations
        ]


class _FieldDescriptor:
    """Set on _ToscaTypes to allow class level attribute access to be customized"""

    def __init__(self, field: _Tosca_Field):
        self.field = field
        if callable(self.field.default):
            raise ValueError(f"bad default for {self.field.name}")

    def __get__(self, obj, obj_type: type):
        if obj or global_state._in_process_class:
            return self.field.default
        else:  # attribute access on the class
            projection = FieldProjection(self.field, None)
            # XXX add validation key to eval to assert one result only
            if issubclass(obj_type, ToscaType):
                if obj_type._type_name == TopologyInputs._type_name:
                    projection._expr = dict(get_input=self.field.tosca_name)
                else:
                    if obj_type._type_name == TopologyOutputs._type_name:
                        selector = "root::outputs"
                    else:
                        selector = f"[.type={obj_type.tosca_type_name()}]"
                    projection._path = [
                        "",
                        selector,
                        self.field.as_ref_expr(),
                    ]
            elif issubclass(obj_type, ToscaInputs):
                projection._expr = dict(eval="$inputs::" + self.field.tosca_name)
            return projection


def field(
    *,
    default=dataclasses.MISSING,
    default_factory=dataclasses.MISSING,
    kw_only=dataclasses.MISSING,
    name="",
    builtin=True,
    compare=True,
    owner: Optional[Type["_ToscaType"]] = None,
    ClassVar=False,
) -> Any:
    kw: Dict[str, Any] = dict(
        default=default, default_factory=default_factory, compare=compare
    )
    if sys.version_info.minor > 9:
        kw["kw_only"] = kw_only
        if default is REQUIRED:
            # we don't need this default placeholder set if Python supports kw_only fields
            kw["default"] = dataclasses.MISSING
    elif default == MISSING and default_factory == MISSING:
        # we need this dummy value because this argument can't be marked as keyword only on older Pythons
        # and this parameter probably will come after one without a default value
        kw["default"] = REQUIRED
    if builtin:
        field: _Tosca_Field = _Tosca_Field(
            ToscaFieldType.builtin, default, default_factory, name, owner=owner
        )
        if ClassVar and sys.version_info.minor > 9:
            field.kw_only = MISSING  # type: ignore
        return field
    return dataclasses.field(**kw)


@dataclass_transform(
    kw_only_default=True,
    field_specifiers=(
        Attribute,
        Property,
        Capability,
        Requirement,
        Artifact,
        field,
        dataclasses.field,
        Computed,
        Output,
    ),
)
class _ToscaType(ToscaObject, metaclass=_DataclassType):
    # we need this intermediate type because the base class with the @dataclass_transform can't specify fields
    # NB: _name needs to come first for python < 3.10, so we can't set any non-classvars here

    # list of _ToscaFields explicitly declared on the class or object (not inherited)
    explicit_tosca_fields = _Tosca_Fields_Getter()

    # see RestrictedPython/Guards.py
    _guarded_writes: ClassVar[bool] = True
    _dataclass_args: ClassVar[Optional[Dict[str, bool]]] = None

    # subtypes can registry themselves, so we can map TOSCA type names to a class
    _all_types: ClassVar[Dict[str, Type["_ToscaType"]]] = {}
    _metadata_key: ClassVar[str] = ""
    _instance_fields: Dict[str, _Tosca_Field] = dataclasses.field(
        default_factory=dict, init=False
    )
    _builtin_fields: ClassVar[Sequence[str]] = ("_version",)

    _initialized: bool = dataclasses.field(
        default=False, init=False, repr=False, compare=False
    )

    @classmethod
    def register_type(cls, type_name):
        if global_state.safe_mode:
            return
        cls._all_types[type_name] = cls

    @classmethod
    def get_field_from_tosca_name(
        cls, tosca_name, tosca_type: ToscaFieldType
    ) -> Optional[_Tosca_Field]:
        for field in cls.__dataclass_fields__.values():  # type: ignore
            if (
                isinstance(field, _Tosca_Field)
                and field.tosca_name == tosca_name
                and field.tosca_field_type == tosca_type
            ):
                return field
        return None

    @classmethod
    def _post_field_init(cls, field: _Tosca_Field) -> _Tosca_Field:
        return field

    @classmethod
    def _handle_builtin_field(
        cls, name: str, default: Any, annotation: Optional[Any]
    ) -> Optional[dataclasses.Field]:
        return None

    def __setattr__(self, name: str, value: Any) -> None:
        # XXX enable after working around internal attributes being set
        # if (
        #     global_state.mode == "runtime"
        #     and getattr(self, '_initialized', False)
        #     and __name != "_instance_fields"
        # ):
        #     # in runtime mode, the proxy will set the attribute on the instance, so this shouldn't happen
        #     raise dataclasses.FrozenInstanceError(
        #         f"Templates can not be modified at runtime ({__name})."
        #     )
        if name[0] != "_":
            if isinstance(value, _Tosca_Field):
                value = self._set_instance_field(name, value)
                value.name = name
                value.owner = self.__class__
                value = value.default
            elif self._initialized:
                field = self.get_instance_field(name)
                if not field and is_data_field(value):
                    field = _Tosca_Field.infer_field(self.__class__, name, value)
                    field.init = False
                    self._instance_fields[name] = self._post_field_init(field)
                elif not isinstance(field, _Tosca_Field):
                    field = None
                if self._set_value(field, value, name):
                    return
        return super().__setattr__(name, value)

    def _set_instance_field(self, name: str, field: _Tosca_Field):
        field = self._post_field_init(field)
        field.name = name
        assert not field.owner, "do not reuse a field with more than one instance"
        field.owner = self.__class__
        t_field = object.__getattribute__(self, "__dataclass_fields__").get(name)
        field.super_field = t_field
        if not field.type:
            if t_field:  # replacing a class field
                field.type = t_field.type
            else:
                # sets the field's type
                _Tosca_Field.infer_field(field.owner, name, field)
        self._instance_fields[name] = field
        return field

    def __delattr__(self, __name: str) -> None:
        if global_state.mode == "runtime" and getattr(self, "_initialized", False):
            # in runtime mode, the proxy will delete the attribute on the instance, so this shouldn't happen
            raise dataclasses.FrozenInstanceError(
                f"Templates can not be modified at runtime."
            )
        return super().__delattr__(__name)

    def __copy__(self) -> Self:
        result = type(self).__new__(type(self))
        result.__dict__.update(self.__dict__)
        # _instance_fields track new attributes alongside __dict__ so we don't want to share that
        result._instance_fields = dict(self._instance_fields)
        result._defaults = dict(self._defaults)
        return result

    @property
    def is_patch(self) -> bool:
        return False

    def _enforce_required_fields(self) -> bool:
        return global_state._enforce_required_fields and not self.is_patch

    def has_default(self, ref: Any) -> bool:
        """Return True if the attribute has its default value from the class definition or hasn't been set at all.

        Args:
            ref (str | FieldProjection): Either the name of the field, or, for more type safety, a reference to the field (e.g. ``MyType.my_prop``).
        """
        field, name = _get_field_from_prop_ref(ref)
        if field:
            if field.owner and not isinstance(self, field.owner):
                raise TypeError("wrong owner")
        else:
            field = object.__getattribute__(self, "__dataclass_fields__").get(name)
            if not field:
                return True  # not even set apparently
        val = object.__getattribute__(self, field.name)
        # this works because _ToscaField.__init__ sets field.default to DEFAULT if field.default_factory is set
        has_default = val is field.default or val is DEFAULT or val is CONSTRAINED
        if has_default:
            instance_field = self._instance_fields.get(field.name)
            if instance_field and instance_field._default_factory is not MISSING:
                return False
        return has_default

    def get_ref(self, ref: Any) -> FieldProjection:
        """Return a reference to a field. Raises ``AttributeError`` if the field doesn't exist and ``TypeError`` if the FieldProjection is for a different class than ``self``.

        Args:
            ref (str | FieldProjection): Either the name of the field, or, for more type safety, a reference to the field (e.g. ``MyType.my_prop``).

        Returns:
            FieldProjection
        """
        field: Optional[dataclasses.Field]
        field, name = _get_field_from_prop_ref(ref)
        if field:
            if field.owner and not isinstance(self, field.owner):
                raise TypeError("wrong owner")
        else:
            field = self.get_instance_field(name)
        if field and isinstance(field, _Tosca_Field):
            return FieldProjection(field, obj=self)
        raise AttributeError(str(name))

    def _template_init(self) -> None:
        """
        User-defined callback invoked when the template object is initialized. Define this method in your subclass in lieu of ``__init__`` or ``__post_init__``.
        Compared to `_class_init`, it is invoked for each template instead of during class definition.

        You can set the default value of fields in your class definition to ``DEFAULT`` to indicate they will be assigned a value in the ``_template_init`` method. If they are not set in ``_template_init``, they will be set to their default value automatically.

        You can check if a field has its default value by calling `has_default`
        (e.g. if the field wasn't specified as keyword argument when creating the template).

        .. code-block:: python

          class Example(tosca.nodes.Root):
              # DEFAULT will create new object per instance (here a Compute node template).
              # A runtime error will be raised if the type can't be created with default values.
              host: tosca.nodes.Compute = tosca.DEFAULT

              def _template_init(self) -> None:
                  if self.has_default("host"):
                    # only set if the template didn't specify a host when it was created
                    self.host = tosca.nodes.Compute(mem_size=4 * GB)

                  # or (better, enables static type checking that the field has been declared):
                  if self.has_default(self.__class__.host):
                     self.host = tosca.nodes.Compute(mem_size=4 * GB)
        """

    def _remove_patches(self) -> Dict[str, "ToscaType"]:
        # replace patch objects passed to __init__() with the field's default value
        # this should only be called at the beginning of _post_init
        patches = {}
        for field in object.__getattribute__(self, "__dataclass_fields__").values():
            if not field.name.startswith("_"):
                val = object.__getattribute__(self, field.name)
                if isinstance(val, ToscaType) and val.is_patch:
                    patches[field.name] = val
                    object.__setattr__(self, field.name, field.default)
        return patches

    def __post_init__(self) -> None:
        with set_evaluation_mode("parse"):
            self._defaults: Dict[str, Any] = {}
            if self.is_patch:
                return
            patches = self._remove_patches()
            if not self.is_patch:
                self._template_init()  # user hook to initialize the template

            # internal bookkeeping:
            # add missing values, apply patches, and set ownership
            fields = object.__getattribute__(self, "__dataclass_fields__")
            if self._instance_fields:
                fields = dict(fields, **self._instance_fields)
            for field in fields.values():
                if field.name[0] == "_":
                    continue
                val = object.__getattribute__(self, field.name)
                if not isinstance(field, _Tosca_Field):
                    self._set_value(None, val, field.name)
                    continue
                patch = patches.get(field.name)
                if (
                    (val is REQUIRED or val is MISSING)
                    and field._tosca_field_type != ToscaFieldType.attribute
                    and not field.declare_attribute
                    and not patch
                ):
                    # a required field wasn't set
                    if self._enforce_required_fields():
                        # on Python < 3.10 we set this to workaround the lack of keyword only fields
                        raise ValueError(
                            f'Keyword argument was missing: {field.name} on "{self}".'
                        )
                else:  # update if it wasn't initialize or set by _template_init()
                    self._set_value(field, val, field.name, patch)
            self._initialized = True

    def _new_from_patch(self, patch: "ToscaType") -> "ToscaType":
        assert patch.is_patch, patch
        # preserve PATCH-ness or use patch name
        p_name = PATCH if self.is_patch else patch._name[len(PATCH) :]
        ctor, extra = {}, {}
        for name, (field, v) in patch._get_instance_field_values():
            if field.init:
                ctor[name] = v
            else:
                extra[name] = v
        obj = patch.__class__(p_name, **ctor)
        for name, v in extra.items():
            setattr(obj, name, v)
        return obj

    def _merge(
        self, val: "ToscaType", override: "_ToscaType", shared: bool
    ) -> "_ToscaType":
        # apply explicitly set attribute on override to val
        if shared:
            val = copy.copy(val)
            if not val.is_patch:
                # set name to "" or patch name
                val._name = getattr(override, "_name", PATCH)[len(PATCH) :]
        # note: get_instance_field_values() skips fields with the default value, even if it was explicitly assigned
        for field, override_val in object.__getattribute__(
            override, "get_instance_field_values"
        )().values():
            if isinstance(override_val, ToscaType) and override_val.is_patch:
                base = object.__getattribute__(val, field.name)
                if isinstance(base, ToscaType):
                    shared_field = field.default is base
                    override_val = self._merge(
                        base, override_val, shared or shared_field
                    )
                else:
                    override_val = self._new_from_patch(override_val)
            setattr(val, field.name, override_val)
        return val

    def _set_value(
        self,
        field: Optional[_Tosca_Field],
        val: Any,
        name: str,
        partial: Optional["ToscaType"] = None,
    ) -> bool:
        was_set = False
        if not field:
            if val in [DEFAULT, CONSTRAINED, SUBSTITUTE]:
                raise ValueError(
                    "Undeclared attribute %s can not be set to %s" % (name, val)
                )
        elif val is DEFAULT:
            # we need to implement copy on write for mutable properties, attributes, capabilities and artifacts (via FieldProjection)
            # for requirements, the object always will have their own template
            val = field._get_default_from_factory(self)
            self._defaults[name] = field._get_default_from_factory(self)
            super().__setattr__(name, val)
            was_set = True
            # note: if val is CONSTRAINED, __getattribute__ returns a FieldProjection
        if partial:
            if isinstance(val, ToscaType):
                shared = field.default is val if field else False
                merged = self._merge(val, partial, shared)
            else:
                merged = self._new_from_patch(partial)
            if merged is not val:
                super().__setattr__(name, merged)
                val = merged
                was_set = True
        if isinstance(val, ToscaType):
            val._set_parent(self, name)
        elif (
            isinstance(val, FieldProjection)
            and isinstance(self, _OwnedToscaType)
            and val.field.owner
            and issubclass(val.field.owner, Node)
        ):
            # if a relative field projection from a node template, assume its the parent
            val = val.set_start(".owner")
            super().__setattr__(name, val)
            was_set = True
        return was_set

    def get_instance_field(self, name) -> Optional[dataclasses.Field]:
        "Return the given field for this template, including fields from directly assigned to the template."
        field = self._instance_fields.get(name)
        if field:
            return field
        else:
            return object.__getattribute__(self, "__dataclass_fields__").get(name)

    @classmethod
    def _class_set_config_spec(cls, kw: dict, target) -> dict:
        return kw

    def _set_config_spec_(self, kw: dict, target) -> dict:
        return self._class_set_config_spec(kw, target)

    def _set_parent(self, parent: "_ToscaType", name: str):
        pass

    _default_key: ClassVar[str] = "default"

    def get_instance_field_values(self) -> Dict[str, Tuple[_Tosca_Field, Any]]:
        """Get a map of the TOSCA field values that were directly assigned on this template (not on its type).
        Returns a dict of the field name to (field, value) tuples where value is the assigned value."""
        return dict(self._get_instance_field_values())

    def _get_instance_field_values(
        self,
    ) -> Iterator[Tuple[str, Tuple[_Tosca_Field, Any]]]:
        # Get a map of the TOSCA fields that were directly assigned on this template (not on its type).
        class_fields = object.__getattribute__(self, "__dataclass_fields__")
        _defaults = object.__getattribute__(self, "_defaults")  # set in __post_init__
        for name, value in self.__dict__.items():
            field = self._instance_fields.get(name)
            if not field:
                field = class_fields.get(name)
                if field:
                    # skip class fields if the template's value hasn't changed
                    # except for requirements with DEFAULT, we don't want those templates shared
                    # (but not properties, capabilities, attributes, artifacts because they don't create separate instances in the plan)
                    if isinstance(field, _Tosca_Field):
                        # don't include field if was set to the type's default value
                        if (
                            field.default is DEFAULT
                            and field.tosca_field_type != ToscaFieldType.requirement
                            and value == _defaults.get(name)
                            and not self.is_patch  # if patch, must have been explicitly set
                        ):
                            continue
                        if field.default == value:
                            continue
            if field and not isinstance(field, _Tosca_Field):
                continue  # not a tosca field (e.g. special field like artifact's built-in fields)
            if (
                isinstance(value, FieldProjection)
                and value.field.owner == self.__class__
            ):  # yield the field projection (which is EvalData)
                yield name, (field or value.field, value)
            # skip inference for methods and attributes starting with "_"
            elif not field and name[0] != "_" and is_data_field(value):
                # attribute is not part of class definition, try to deduce from the value's type
                field = _Tosca_Field.infer_field(self.__class__, name, value)
                field.init = False
                self._instance_fields[name] = self._post_field_init(field)
                yield name, (field, value)
            elif field:
                yield name, (field, value)
            # otherwise skip, it's not a tosca field


class ToscaInputs(_ToscaType):
    "Base class for defining TOSCA operation inputs."

    _metadata_key: ClassVar[str] = "input_match"

    @classmethod
    def _cls_to_yaml(cls, converter: "PythonToYaml") -> dict:
        dict_cls = converter and converter.yaml_cls or yaml_cls
        body: Dict[str, Any] = dict_cls()
        for field in cls.explicit_tosca_fields:
            assert field.name, field
            item = field.to_yaml(converter)
            body.update(item)
        return body

    @classmethod
    def _post_field_init(cls, field: _Tosca_Field) -> _Tosca_Field:
        field.owner_type = ToscaInputs
        return field

    @classmethod
    def get_input_fields(cls) -> Iterable[_Tosca_Field]:
        for field in cls.__dataclass_fields__.values():
            # only include fields declared on a ToscaInput subtype, not inherited
            if (
                isinstance(field, _Tosca_Field)
                and field.owner
                and field.owner_type is ToscaInputs
            ):
                yield field

    @staticmethod
    def _get_inputs(*args: "ToscaInputs", **kw):
        inputs = yaml_cls()
        for arg in args:
            assert isinstance(arg, ToscaInputs), arg
            # XXX only get fields on tosca input classes
            for field in arg.get_input_fields():
                val = getattr(arg, field.name, dataclasses.MISSING)
                if val != dataclasses.MISSING and val != REQUIRED:
                    # XXX what about constrained or default?
                    if val is not None or field.default is REQUIRED:
                        # only set field with None if the field is required
                        if val != field.default:
                            # don't set if matches default
                            inputs[field.tosca_name] = val
        inputs.update(kw)
        return inputs

    def to_yaml(self, dict_cls=yaml_cls):
        body = dict_cls()
        for field in dataclasses.fields(self):
            if isinstance(field, _Tosca_Field):
                input_def = field.to_yaml(None)
                input_def[field.tosca_name]["default"] = getattr(self, field.name)
                body.update(input_def)
        return body


class ToscaOutputs(_ToscaType):
    "Base class for defining TOSCA operation outputs."

    _metadata_key: ClassVar[str] = "output_match"

    @classmethod
    def _post_field_init(cls, field: _Tosca_Field) -> _Tosca_Field:
        field.owner_type = ToscaOutputs
        field._tosca_field_type = ToscaFieldType.attribute
        return field

    def to_yaml(self, dict_cls=dict):
        body = dict_cls()
        for field, value in self.get_instance_field_values().values():
            body[field.tosca_name] = to_tosca_value(value, dict_cls)
        return body


class anymethod:
    def __init__(self, func: Callable, keyword=None):
        self.func = func
        self.keyword = keyword

    def __get__(self, obj, objtype) -> Callable:
        if self.keyword:
            return functools.partial(self.func, **{self.keyword: obj or objtype})
        else:
            return functools.partial(self.func, obj or objtype)


def _get_field(cls_or_obj, name):
    if not isinstance(cls_or_obj, type):
        return cls_or_obj.get_instance_field(name)
    else:
        return cls_or_obj.__dataclass_fields__.get(name)  # type: ignore


def _search(
    prop_ref: Any,
    axis: str,
    cls_or_obj=None,
) -> EvalData:
    field, req_name = _get_field_from_prop_ref(prop_ref)
    if not field and cls_or_obj:
        field = _get_field(cls_or_obj, prop_ref)
    if field:
        key = field.as_ref_expr()
    else:
        key = req_name  # no field was provided, assume its just a regular property
    prefix = _get_expr_prefix(cls_or_obj)
    expr = prefix + [axis, key]
    if field:
        ref = FieldProjection(field)
        ref._path = expr
        return ref
    else:
        return EvalData(None, expr)


def _find_template(
    axis: str,
    tt: Optional[Type[_PT]] = None,
    cls_or_obj=None,
) -> Optional[_PT]:
    path = _get_expr_prefix(cls_or_obj)
    path.append(axis)
    if tt:
        if isinstance(tt, str):
            type_name = tt
        else:
            type_name = tt.tosca_type_name()
        path.append(f"[.type={type_name}]")
    return EvalData(None, path)  # type: ignore


def find_configured_by(
    field_name: _T,
    cls_or_obj=None,
) -> _T:
    """
    find_configured_by(field_name: str | FieldProjection)

    Transitively search for ``field_name`` along the ``.configured_by`` axis (see `Special keys`) and return the first match.

    For example:

    .. code-block:: python

        class A(Node):
          pass

        class B(Node):
          url: str
          connects_to: A = tosca.Requirement(relationship=unfurl.relationships.Configures)

        a = A()
        b = B(connects_to=a, url="https://example.com")

        >>> a.find_configured_by(B.url)
        "https://example.com"

    If called during class definition this will return an eval expression.
    If called as a classmethod or as a free function it will evaluate in the current context.

    Args:
        field_name (str | FieldProjection): Either the name of the field, or for a more type safety, a reference to the field (e.g. ``B.url`` in the example above).

    Returns:
        Any: The value of the referenced field
    """
    return cast(_T, _search(field_name, ".configured_by", cls_or_obj))


def find_hosted_on(
    field_name: _T,
    cls_or_obj=None,
) -> _T:
    """
    find_hosted_on(field_name: str | FieldProjection)

    Transitively search for ``field_name`` along the ``.hosted_on`` axis (see `Special keys`) and return the first match.

    .. code-block:: python

        class A(Node):
          url: str

        class B(Node):
          host: A = tosca.Requirement(relationship=tosca.relationships.HostedOn)

        a = A(url="https://example.com")
        b = B(host=a)

        >>> b.find_hosted_on(A.url)
        "https://example.com"

    If called during class definition this will return an eval expression.
    If called as a classmethod or as a free function it will evaluate in the current context.

    Args:
        field_name (str | FieldProjection): Either the name of the field, or for a more type safety, a reference to the field (e.g. ``A.url`` in the example above).

    Returns:
        Any: The value of the referenced field
    """
    return cast(_T, _search(field_name, ".hosted_on", cls_or_obj))


def from_owner(
    field_name: _T,
    cls_or_obj=None,
) -> _T:
    """
    from_owner(field_name: str | FieldProjection)

    Return ``field_name`` on the ``.owner`` of the template (see `Special keys`).

    .. code-block:: python

        class App(Node):
          name: str
          my_artifact: MyArtifact = MyArtifact(app_name=from_owner("name")))

        a = App(name="foo")
        assert a.my_artifact.app_name == a.name
        # also available as a method:
        assert a.my_artifact.from_owner(App.name) == a.name


    If called during class definition this will return an eval expression.
    If called as a classmethod or as a free function it will use the current context's instance.
    If the template instance is an embedded template (an artifact, a relationship, a data entity, or a capability),
    the field will be evaluated on the node template the template is embedded in, otherwise it will be evaluated on the template itself.

    Args:
        field_name (str | FieldProjection): Either the name of the field, or for a more type safety, a reference to the field (e.g. ``A.url`` in the example above).

    Returns:
        Any: The value of the referenced field
    """
    return cast(_T, _search(field_name, ".owner", cls_or_obj))


class ToscaType(_ToscaType):
    """Base class for TOSCA type definitions.

    ToscaTypes are Python `dataclasses <https://docs.python.org/3/library/dataclasses.html>`_ with custom `fields <https://docs.python.org/3/library/dataclasses.html#dataclasses.field>`_ that
    correspond to TOSCA's field types including `properties <tosca.Property>`, `requirements <tosca.Requirement>`, `capabilities <tosca.Capability>`, and `artifacts <tosca.Artifact>`. You don't need to use Python's dataclass decorators or functions directly.

    Any public field (i.e. not starting with a "_") will be included in the TOSCA YAML for the template, using the field's type annotation to deduce which TOSCA (e.g. Nodes are treated as requirements, Artifacts are treated as artifacts, etc. defaulting to TOSCA properties). This can be customized using `TOSCA Field Specifiers`.

    .. code-block:: python

      class Example(tosca.nodes.Root):
          # Node type, so it's a TOSCA requirement
          host: tosca.nodes.Compute

          # an artifact
          shellScript: tosca.artifacts.ImplementationBash

          # other types default to TOSCA properties
          location: str

          # use the field specifies to customize
          dns: str = Property(constraints=[max_length(20)], options=sensitive)

          # ignored, starts with "_"
          _internal: str

    When your Python code is first executed, e.g. when it is imported into a TOSCA service template, it executes in `"parse" mode <global_state_mode>`, to prepare the object so it can be translated to TOSCA YAML.

    In parse mode, user code accessing TOSCA fields may appear to return concrete values but actually (thanks to `type punning <https://en.wikipedia.org/wiki/Type_punning>`_) they are returning `FieldProjection` object that are used to record the relationships needed to generate the TOSCA YAML consumed by the orchestrator.

    When the orchestrator is executing methods defined on ToscaType objects invoked when running TOSCA operations, through `tosca.Computed` properties, and via the `Self <Job Variables>` variable in Jinja2 templates. In that context the `global_state_mode` will be set to "runtime" mode. In runtime mode, the object proxies the instance created from the TOSCA template -- the values of its TOSCA fields will be corresponding the values on the instance.
    """

    # NB: _name needs to come first for python < 3.10
    _name: str = field(default="", kw_only=False, builtin=False)
    _type_name: ClassVar[str] = ""
    _template_section: ClassVar[str] = ""

    _type_metadata: ClassVar[Optional[Dict[str, JsonType]]] = None
    """Metadata to add to the type definition. (The type's description is set by the class' docstring.)"""
    _metadata: Dict[str, JsonType] = dataclasses.field(default_factory=dict)
    """Metadata to add to the template."""
    _description: str = dataclasses.field(default="")
    """Description to add to the template."""
    _version: ClassVar[Optional[tosca_version]] = field(
        default=None, kw_only=MISSING, name="version", ClassVar=True
    )
    """version of this TOSCA type"""

    @classmethod
    def _handle_builtin_field(
        cls, name: str, default: Any, annotation: Optional[Any]
    ) -> Optional[dataclasses.Field]:
        # if this is a derived class
        if cls.__module__ != __name__ and name == "_version":
            assert name in cls.__dataclass_fields__, (
                name,
                cls,
                list(cls.__dataclass_fields__),
            )
            field = cls.__dataclass_fields__[name]
            field.owner = cls
            return field
        return None

    @property
    def tosca_name(self) -> str:
        return self._name

    @property
    def is_patch(self) -> bool:
        return self._name.startswith(PATCH)

    @classmethod
    def _post_field_init(cls, field: _Tosca_Field) -> _Tosca_Field:
        # declare this again so ToscaInput and ToscaOutput._post_field_init is not called on ToscaType subclasses subtype those classes via multiple inheritance
        return field

    def set_inputs(self, *args: "ToscaInputs", **kw: Dict[str, Any]):
        """
        Set the inputs for the current operation.
        Call this inside of an operation method if the operations inputs need to be set at runtime time.
        """
        self._inputs = ToscaInputs._get_inputs(*args, **kw)

    def clear_inputs(self) -> Optional[Dict[str, Any]]:
        """
        Clear the inputs for the current operation.

        Returns the inputs that were set before clearing them.
        """
        if hasattr(self, "_inputs"):
            inputs = self._inputs
            self._inputs = None
            return inputs
        return None

    def _enforce_required_fields(self):
        if "__templateref" in self._metadata:
            return False
        return super()._enforce_required_fields()

    if not typing.TYPE_CHECKING:

        def __getattribute__(self, name: str):
            """Customizes attribute access. In parse mode, accessing a attribute that is a TOSCA field will return a `FieldProjection` instead of its value if any of the following are true:

            * the field hasn't been initialized yet (e.g. its value is ``DEFAULT``, ``REQUIRED``, ``CONSTRAINED``, or ``SUBSTITUTE``)

            * the field is a TOSCA `Attribute` (as their values are set at runtime)

            * the value is `EvalData`

            * the value is a `ToscaType` object set directly on the class the definition.
            """
            return object.__getattribute__(self, "_ToscaType__getattr")(name)

    def __getattr(self, name):
        if global_state._operation_proxy:
            proxied = global_state._operation_proxy.handleattr(self, name)
            if proxied is not MISSING:  # not handled
                return proxied
        val = object.__getattribute__(self, name)
        if not name.startswith("_") and (
            global_state.mode == "parse" or global_state.mode == "spec"
        ):
            # during topology construction if the value isn't a concrete value owned by the template
            # return an eval expression pointing to the template field instead of the value
            t_field = object.__getattribute__(self, "get_instance_field")(name)
            if isinstance(t_field, _Tosca_Field):
                if (
                    val in [DEFAULT, MISSING, REQUIRED, CONSTRAINED, SUBSTITUTE]
                    or t_field.tosca_field_type == ToscaFieldType.attribute
                    or isinstance(val, EvalData)
                    # or its a mutable value or tosca object set on the class:
                    or (
                        t_field.default is val
                        and val is not None
                        and t_field.tosca_field_type
                        not in (ToscaFieldType.property, ToscaFieldType.builtin)
                        and t_field not in self._instance_fields
                    )
                ):
                    return FieldProjection(t_field, obj=self)
            if isinstance(val, ToscaType) and not val.is_patch:
                val._set_parent(self, name)
        return val

    def patch(self, patch: Self) -> None:
        """Update this template with the given `patch object <template customization and patching>`."""
        self._merge(self, patch, False)

    def register_template(self, current_module: str, name: str) -> Self:
        # _all_templates is used unfurl.dsl.find_template()
        from . import loader

        obj = self
        name = self._name or name
        if not global_state.safe_mode:
            if loader.import_resolver and current_module in global_state.modules:
                # used patched version if set
                patched = loader.import_resolver.patch_template(
                    global_state.modules[current_module], name
                )
                if patched:
                    obj = patched
        global_state._all_templates.setdefault(self._template_section, {})[
            (current_module, self._name or name)
        ] = obj
        return obj

    def set_operation(
        self,
        op: Callable[Concatenate[Self, ...], Any],
        name: Optional[Union[str, Callable[Concatenate[Self, ...], Any]]] = None,
    ) -> Self:
        """
        Assign the given :std:ref:`TOSCA operation<operation>` to this TOSCA object.
        TOSCA allows operations to be defined directly on templates.

        Args:
          op: A function implements the operation. It should looks like a method, i.e. accepts ``Self`` as the first argument.
              Using the `tosca.operation` function decorator is recommended but not required.
          name: The TOSCA operation name. If omitted, ``op``'s :py:func:`operation_name<tosca.operation>` or the op's function name is used.

        Returns Self to allow chaining.
        """
        # for type safety, ``name`` can be a ref to a method e.g my_node_type.configure
        if callable(name):
            name = cast(str, getattr(name, "operation_name", op.__name__))
        elif not name:
            name = cast(str, getattr(op, "operation_name", op.__name__))
        # we invoke methods through a proxy during yaml generation and at runtime so we don't need to worry
        # that this function will not receive self because are assigning it directly to the object here.
        setattr(self, name, op)
        return self

    def __set_name__(self, owner: type, name: str) -> None:
        # called when a template is created (but not when assigned) as a default value in ToscaType class or Namespace
        if not self._name:
            if issubclass(owner, Namespace):
                owner.set_name(self, name)
            else:
                self._name = name

    @classmethod
    def set_to_property_source(cls, requirement: Any, property: Any) -> None:
        """
        Sets the given requirement to the TOSCA template that provided the value of "property".

        For example, if ``A.property = B.property``
        then ``A.set_to_property_source("requirement", "property")``
        will create a node filter for ``A.requirement`` that selects ``B``.

        The requirement and property have to be defined on the same class.
        The method should be called from ``_class_init(cls)``.

        Args:
            requirement (FieldProjection or str): name of the requirement field
            property (FieldProjection or str): name of the property field

        Raises:
            TypeError: If ``requirement`` or ``property`` are missing from ``cls``.

        The requirement and property names can also be strings, e.g.:

        ``cls.set_to_property_source("requirement", "property")``

        Note that ``cls.set_to_property_source(cls.requirement, cls.property)``

        is equivalent to:

        ``cls.requirement = cls.property``  if called within ``_class_init(cls)``,

        but using this method will avoid static type checker complaints.
        """
        if isinstance(requirement, str):
            requirement = getattr(_DataclassTypeProxy(cls), requirement)
        if isinstance(requirement, FieldProjection):
            requirement = requirement.field
        if isinstance(requirement, _Tosca_Field):
            if requirement.owner != cls:
                raise ValueError(f"Field {requirement} isn't owned by {cls}")
            if isinstance(property, str):
                property = getattr(_DataclassTypeProxy(cls), property)
            if not isinstance(property, FieldProjection):
                raise TypeError(
                    f"{property} isn't a TOSCA field -- this method should be called from _class_init()"
                )
            return requirement.set_constraint(property)
        raise TypeError(
            f"{requirement} isn't a TOSCA field -- this method should be called from _class_init()"
        )

    if typing.TYPE_CHECKING:
        # trick the type checker to support both class and instance method calls
        @classmethod
        def find_configured_by(
            cls,
            prop_ref: _T,
        ) -> _T:
            return cast(_T, None)

    else:
        find_configured_by = anymethod(find_configured_by, keyword="cls_or_obj")

    if typing.TYPE_CHECKING:
        # trick the type checker to support both class and instance method calls
        @classmethod
        def find_hosted_on(
            cls,
            prop_ref: _T,
        ) -> _T:
            return cast(_T, None)

    else:
        find_hosted_on = anymethod(find_hosted_on, keyword="cls_or_obj")

    if typing.TYPE_CHECKING:
        # trick the type checker to support both class and instance method calls
        @classmethod
        def from_owner(
            cls,
            prop_ref: _T,
        ) -> _T:
            return cast(_T, None)

    else:
        from_owner = anymethod(from_owner, keyword="cls_or_obj")

    @classmethod
    def _get_parameter_and_explicit_fields(cls):
        for b in cls.__bases__:
            if issubclass(b, _ToscaType) and not issubclass(b, ToscaType):
                # include fields from directly inherited input and output classes
                # because they are not inherited at the tosca level
                for f in dataclasses.fields(b):  # type: ignore
                    if isinstance(f, _Tosca_Field):
                        yield b, f
        # include directly inherited parameters fields
        for f in cls.explicit_tosca_fields:
            yield cls, f

    def to_yaml(self, dict_cls=dict) -> Any:
        return self._name

    if typing.TYPE_CHECKING:

        @classmethod
        def get_field(cls, name) -> Optional[dataclasses.Field]:
            return None

    else:
        get_field = anymethod(_get_field)

    _find_template = anymethod(_find_template, keyword="cls_or_obj")

    def to_template_yaml(self, converter: "PythonToYaml") -> dict:
        # TOSCA templates can add requirements, capabilities and operations that are not defined on the type
        # so we need to look for _ToscaFields and operation function in the object's __dict__ and generate yaml for them too
        dict_cls = converter.yaml_cls
        body = dict_cls(type=self.tosca_type_name())
        if self._description and self._description.strip():
            body["description"] = self._description.strip()
        if self._metadata:
            body["metadata"] = metadata_to_yaml(self._metadata)
        instance_values = self.get_instance_field_values()
        for field, value in instance_values.values():
            if value is SUBSTITUTE:
                continue  # supplied by the substituting topology
            if field.section == "requirements":
                if field.name in self._instance_fields:
                    # requirement was set directly on the instance
                    req = field.to_yaml(converter, self)
                    if req[field.tosca_name]:
                        body.setdefault("requirements", []).append(req)
                elif value is CONSTRAINED:
                    # requirement with node types if class doesn't have a node_filter
                    if not field.has_node_filter():
                        req_def: Dict[str, Any] = dict_cls()
                        field._add_constraints_yaml(req_def, True)
                        body.setdefault("requirements", []).append(
                            {field.tosca_name: req_def}
                        )
                elif value:
                    if not isinstance(value, (list, tuple)):
                        value = [value]
                    for i, item in enumerate(value):
                        req = dict_cls()
                        shorthand = converter.set_requirement_value(
                            req,
                            field,
                            item,
                            self._name + "_" + field.name + (str(i) if i else ""),
                        )
                        if shorthand or req:
                            body.setdefault("requirements", []).append(
                                {field.tosca_name: shorthand or req}
                            )
                else:
                    # explicitly set node to null if class requirement has node or a node filter
                    if field.has_node_filter() or field.has_explicit_default_value():
                        body.setdefault("requirements", []).append(
                            {field.tosca_name: None}
                        )
            elif field.section in ["capabilities", "artifacts"]:
                if value:
                    assert isinstance(value, (CapabilityEntity, ArtifactEntity))
                    tpl = value.to_template_yaml(converter)
                    body.setdefault(field.section, {})[field.tosca_name] = tpl
            elif field.section in ["properties", "attributes"]:
                if has_function(value) or field.get_type_info().instance_check(value):
                    body.setdefault(field.section, {})[field.tosca_name] = (
                        to_tosca_value(value, dict_cls)
                    )
                else:
                    # exclude fields with values of unexpected type (e.g None or REQUIRED)
                    msg = f'{field.tosca_field_type.name} "{field.name}" on "{self._name or type(self)}"\'s  value has wrong type: it\'s a {type(value)}, not a {field.type}: {value}'
                    if value in [None, DEFAULT, MISSING, REQUIRED, CONSTRAINED]:
                        logger.debug("Skipping: " + msg)
                    else:
                        raise TypeError(msg)
            elif field.section:
                assert False, "unexpected section in {field}"

        for field in self.__dataclass_fields__.values():
            if (
                field.default is CONSTRAINED
                and isinstance(field, _Tosca_Field)
                and field.section == "requirements"
                and not field.has_node_filter()
                and field.name not in instance_values
            ):
                # having a requirement with a node type declared on the template directs the solver to match by type
                # and here the template hasn't set a value and the field (class) default is CONSTRAINED
                # without any node filter constraints, so we set the type constraint by rendering the requirement now.
                body.setdefault("requirements", []).append(field.to_yaml(converter))

        # this only adds interfaces defined directly on this object
        interfaces = converter._interfaces_yaml(self, self.__class__)
        if interfaces:
            body["interfaces"] = interfaces

        return body


class _TopologyParameter(ToscaType):
    _type_section: ClassVar[str] = "topology_template"

    @classmethod
    def _cls_to_yaml(cls, converter: "PythonToYaml") -> dict:
        dict_cls = converter and converter.yaml_cls or yaml_cls
        body: Dict[str, Any] = dict_cls()
        for f_cls, field in cls._get_parameter_and_explicit_fields():
            assert field.name, field
            if f_cls._docstrings:
                field.description = f_cls._docstrings.get(field.name)
            item = field.to_yaml(converter)
            body.update(item)
        if body:
            return {cls._type_name: body}
        else:
            return {}

    def to_yaml(self, dict_cls=dict):
        body = dict_cls()
        for field, value in self.get_instance_field_values().values():
            body[field.tosca_name] = to_tosca_value(value, dict_cls)
        return body

    type_names = (
        "inputs",
        "outputs",
    )


class TopologyInputs(_TopologyParameter):
    """Base class for defining topology template inputs.
    When converting to YAML, TopologyInputs subclass definitions will be rendered as the `inputs section <Inputs>` of the topology template.
    TopologyInputs subclass objects will be rendered as the `input_values section <Topology Inputs>` of the service template.
    """

    _type_name: ClassVar[str] = "inputs"
    _template_section: ClassVar[str] = "input_values"


class TopologyOutputs(_TopologyParameter):
    """Base class for defining topology template outputs.
    When converting to YAML, TopologyOutputs subclass definitions will be rendered asthe `outputs section <topology_outputs>` of the topology template."""

    _type_name: ClassVar[str] = "outputs"
    _default_key: ClassVar[str] = "value"


_TT = TypeVar("_TT", bound="Node")


def substitute_node(node_type: Type[_TT], _name: str = "", **kw) -> _TT:
    directives = kw.pop("_directives", [])
    if NodeTemplateDirective.substitute not in directives:
        directives.append(NodeTemplateDirective.substitute)
    return node_type(_name, _directives=directives, **kw)


def select_node(node_type: Type[_TT], _name: str = "", **kw) -> _TT:
    directives = kw.pop("_directives", [])
    if NodeTemplateDirective.select not in directives:
        directives.append(NodeTemplateDirective.select)
    return node_type(_name, _directives=directives, **kw)


# set requirement_name to the types the type checker will see,
# e.g. Foo.my_requirement: T
def find_required_by(
    requirement_name: Union[str, "CapabilityEntity", "Node", "Relationship"],
    expected_type: Union[Type[_TT], None] = None,
    cls_or_obj=None,
) -> _TT:
    """
    find_required_by(requirement_name: str | FieldProjection, expected_type: Type[Node] | None = None)

    Finds the node template with a requirement named ``requirement_name`` whose value is this template.

    For example:

    .. code-block:: python

        class A(Node):
          pass

        class B(Node):
          connects_to: A

        a = A()
        b = B(connects_to=a)

        >>> a.find_required_by(B.connects_to, B)
        b

    If no match is found, or more than one match is found, an error is raised.
    If 0 or more matches are expected, use `find_all_required_by`.

    If called during class definition this will return an eval expression.
    If called as a classmethod or as a free function it will evaluate in the current context.

    For example, to expand on the example above:

    .. code-block:: python

      class A(Node):
        parent: B = find_required_by(B.connects_to, B)

    ``parent`` will default to an eval expression.

    Args:
        requirement_name (str | FieldProjection): Either the name of the req, or for a more type safety, a reference to the requirement (e.g. ``B.connects_to`` in the example above).
        expected_type (Node, optional): The expected type of the node template will be returned. If provided, enables static typing and runtime validation of the return value.

    Returns:
        Node: The node template that is targeting this template via the requirement.
    """

    source_field, req_name = _get_field_from_prop_ref(requirement_name)
    if not source_field and expected_type:
        field = expected_type.get_field(req_name)
        if not field:
            raise TypeError(f"{expected_type} doesn't have a field named {req_name}")
        if isinstance(field, _Tosca_Field):
            source_field = field
        else:
            raise TypeError(f"Field {req_name} on {expected_type} is not a requirement")
        req_name = source_field.tosca_name
    cls = None
    if source_field:
        if source_field.tosca_field_type != ToscaFieldType.requirement:
            raise TypeError(f"Field {req_name} is not a requirement")
        if (
            expected_type
            and source_field.owner
            and not issubclass(source_field.owner, expected_type)
        ):
            raise TypeError(
                f"{expected_type} doesn't match the requirement's owner {source_field.owner}"
            )
        if cls_or_obj:
            if not isinstance(cls_or_obj, type):
                cls = cls_or_obj.__class__
            else:
                cls = cls_or_obj
            if not issubclass(cls, source_field.get_type_info().types):
                raise TypeError(
                    f"{req_name}'s type is incompatible with {cls} -- wrong requirement?"
                )
    prefix = _get_expr_prefix(cls_or_obj)
    # XXX elif Relationship
    expr = prefix + [".sources", req_name]
    if not expected_type:
        ref = EvalData(None, expr)
    else:
        dummy: _Tosca_Field = _Tosca_Field(
            ToscaFieldType.requirement, name="_required_by", owner=cls
        )
        dummy.type = expected_type
        ref = FieldProjection(dummy)
        ref._path = expr
    return cast(_TT, ref)


def _get_field_from_prop_ref(requirement_name) -> Tuple[Optional[_Tosca_Field], str]:
    if isinstance(requirement_name, FieldProjection):
        source_field = requirement_name.field
        req_name = requirement_name.field.tosca_name
    elif isinstance(requirement_name, str):
        req_name = requirement_name
        source_field = None
    elif isinstance(requirement_name, _Tosca_Field):
        req_name = requirement_name.tosca_name
        source_field = requirement_name
    else:
        raise TypeError(
            f'"{property}" is not TOSCA field -- this method should be called in "parse" mode only'
        )
    return source_field, req_name


def _get_expr_prefix(
    cls_or_obj: Union[None, ToscaType, Type[ToscaType]],
) -> List[Union[str, _GetName]]:
    if cls_or_obj and isinstance(cls_or_obj, ToscaType):
        return ["", _GetName(cls_or_obj)]
    # XXX elif isinstance(cls_or_obj, type):  return f"*[.type={cls_or_obj._tosca_typename}]::"
    return []


def find_all_required_by(
    requirement_name: Union[str, "CapabilityEntity", "Node", "Relationship"],
    expected_type: Union[Type[_TT], None] = None,
    cls_or_obj=None,
) -> List[_TT]:
    """
    find_all_required_by(requirement_name: str | FieldProjection, expected_type: Type[Node] | None = None)

    Behaves the same as `find_required_by` but returns a list of all the matches found.
    If no match is found, return an empty list.

    Args:
        requirement_name (str | FieldProjection): Either the name of the req, or for a more type safety, a reference to the requirement (e.g. ``B.connects_to`` in the example above).
        expected_type (Node, optional): The expected type of the node template will be returned. If provided, enables static typing and runtime validation of the return value.

    Returns:
        List[tosca.Node]:
    """
    ref = cast(EvalData, find_required_by(requirement_name, expected_type, cls_or_obj))
    ref.set_foreach("$true")
    return cast(List[_TT], ref)


class Node(ToscaType):
    "A TOSCA node template."

    _type_section: ClassVar[str] = "node_types"
    _template_section: ClassVar[str] = "node_templates"

    _directives: List[str] = field(default_factory=list, builtin=False)
    "List of this node template's TOSCA directives"

    _node_filter: Optional[Dict[str, Any]] = None
    "Optional node_filter to use when 'select' directive is set."

    @classmethod
    def _cls_to_yaml(cls, converter: "PythonToYaml") -> dict:
        yaml = converter._shared_cls_to_yaml(cls)
        return yaml

    def __post_init__(self) -> None:
        self._directives = self._get_directives()
        super().__post_init__()

    def _get_directives(self) -> List[str]:
        'Returns ``_directives``, adding "substitute" if a field is set to `SUBSTITUTE`.'
        if NodeTemplateDirective.substitute not in self._directives and any(
            val is SUBSTITUTE for val in self.__dict__.values()
        ):
            return self._directives + [NodeTemplateDirective.substitute.value]
        return self._directives

    def _enforce_required_fields(self):
        for directive in self._directives:
            if directive in ("select", "substitute", "partial"):
                return False
        return super()._enforce_required_fields()

    def to_template_yaml(self, converter: "PythonToYaml") -> dict:
        tpl = super().to_template_yaml(converter)
        directives = self._get_directives()
        if directives:
            tpl["directives"] = directives
        if self._node_filter:
            tpl["node_filter"] = to_tosca_value(self._node_filter)
        return tpl

    def find_artifact(self, name_or_tpl) -> Optional["ArtifactEntity"]:
        if isinstance(name_or_tpl, str):
            field = self.get_field_from_tosca_name(name_or_tpl, ToscaFieldType.artifact)
            if field:
                return getattr(self, field.name)
        return None  # XXX

    def substitute(self, _name: str = "", **overrides) -> Self:
        """
        Create a new node template with a "substitute" directive.

        For example:

        .. code-block:: python

          from tosca_repositories import nested

          substitution_node = nested.__root__.substitute(property="override", db=DB())
        """
        return substitute_node(type(self), _name=_name, **overrides)

    if typing.TYPE_CHECKING:
        # trick the type checker to support both class and instance method calls
        @classmethod
        def find_required_by(
            cls,
            source_attr: Union[str, "Node", FieldProjection, None],
            expected_type: Union[Type[_T], None] = None,
        ) -> _T:
            return cast(_T, None)

    else:
        find_required_by = anymethod(find_required_by, keyword="cls_or_obj")

    if typing.TYPE_CHECKING:
        # trick the type checker to support both class and instance method calls
        @classmethod
        def find_all_required_by(
            cls,
            source_attr: Union[str, "Node", FieldProjection, None],
            expected_type: Union[Type[_T], None] = None,
        ) -> List[_T]:
            return cast(List[_T], None)

    else:
        find_all_required_by = anymethod(find_all_required_by, keyword="cls_or_obj")


NodeType = Node


class _OwnedToscaType(ToscaType):
    _local_name: Optional[str] = field(default=None, compare=False, builtin=False)
    _node: Optional[Node] = dataclasses.field(default=None, compare=False, repr=False)
    "The node template that owns this template, if any. Internal, don't set this directly."

    def _set_parent(self, parent: "_ToscaType", name: str):
        # only set once
        if not self._local_name and isinstance(parent, Node):
            self._node = parent
            self._local_name = name

    def get_embedded_name(self) -> str:
        if self._node:
            return f"{self._node._name}::{self._local_name}"
        return self._name


class _BaseDataType(ToscaObject):
    @classmethod
    def _get_property_metadata(cls) -> Optional[Dict[str, Any]]:
        return None

    @classmethod
    def get_tosca_datatype(cls):
        from .python2yaml import PythonToYaml

        custom_defs = cls._cls_to_yaml(PythonToYaml({}))
        return ToscaParserDataType(cls.tosca_type_name(), custom_defs)

    @classmethod
    def _cls_to_yaml(cls, converter: "PythonToYaml") -> dict:
        return {}


class ValueType(_BaseDataType):
    "ValueTypes are user-defined TOSCA data types that are derived from simple TOSCA datatypes, as opposed to complex TOSCA data types."

    # we need this because this class isn't derived from ToscaType:
    _template_section: ClassVar[str] = "data_types"
    _type_section: ClassVar[str] = "data_types"
    _constraints: ClassVar[Optional[List[dict]]] = None

    @classmethod
    def simple_type(cls) -> type:
        "The Python type that this data type is derived from."
        for c in cls.__mro__:
            if c.__name__ in PYTHON_TO_TOSCA_TYPES:
                return c
        raise TypeError("ValueType must be derived from a simple type.")

    @classmethod
    def simple_tosca_type(cls) -> str:
        "The TOSCA simple type that this data types is derived from."
        return PYTHON_TO_TOSCA_TYPES[cls.simple_type().__name__]

    def to_yaml(self, dict_cls=dict):
        # find the simple type this is derived from and convert value to that type
        return self.simple_type()(self)

    @classmethod
    def _cls_to_yaml(cls, converter: "PythonToYaml") -> dict:
        dict_cls = converter and converter.yaml_cls or yaml_cls
        body: Dict[str, Any] = dict_cls()
        body[cls.tosca_type_name()] = dict_cls()
        doc = cls.__doc__ and cls.__doc__.strip()
        if doc:
            body[cls.tosca_type_name()]["description"] = doc
        body[cls.tosca_type_name()]["type"] = cls.simple_tosca_type()
        if cls._constraints:
            body[cls.tosca_type_name()]["constraints"] = to_tosca_value(
                cls._constraints
            )
        return body


class DataEntity(_BaseDataType, _OwnedToscaType):
    "A complex TOSCA data type."

    _type_section: ClassVar[str] = "data_types"

    @classmethod
    def _cls_to_yaml(cls, converter: "PythonToYaml") -> dict:
        yaml = converter._shared_cls_to_yaml(cls)
        return yaml

    def to_yaml(self, dict_cls=dict):
        body = dict_cls()
        for field, value in self.get_instance_field_values().values():
            body[field.tosca_name] = to_tosca_value(value, dict_cls)
        return body


DataType = DataEntity  # deprecated


class OpenDataEntity(DataEntity):
    "Properties don't need to be declared with TOSCA data types derived from this class."

    _type_metadata = dict(additionalProperties=True)

    def __init__(self, _name="", **kw):
        extra = {}
        for k in list(kw):
            if k[0] != "_":
                extra[k] = kw.pop(k)
        super().__init__(_name, **kw)
        for k, v in extra.items():
            setattr(self, k, v)

    def extend(self, **kw) -> Self:
        "Add undeclared properties to the data type."
        for k, v in kw.items():
            setattr(self, k, v)
        return self


OpenDataType = OpenDataEntity  # deprecated


class CapabilityEntity(_OwnedToscaType):
    """A TOSCA capability template."""

    _type_section: ClassVar[str] = "capability_types"

    @classmethod
    def _cls_to_yaml(cls, converter: "PythonToYaml") -> dict:
        return converter._shared_cls_to_yaml(cls)

    def to_template_yaml(self, converter: "PythonToYaml") -> dict:
        tpl = super().to_template_yaml(converter)
        del tpl["type"]
        return tpl

    def get_embedded_name(self) -> str:
        if self._node:
            return f"{self._node._name}::.capabilities::[.name={self._local_name}]"
        return self._name


CapabilityType = CapabilityEntity


class Relationship(_OwnedToscaType):
    """A TOSCA relationship template."""

    # the "owner" of the relationship is its source node
    _type_section: ClassVar[str] = "relationship_types"
    _template_section: ClassVar[str] = "relationship_templates"
    _valid_target_types: ClassVar[Optional[List[Type[CapabilityEntity]]]] = None
    _default_for: Optional[
        Union[str, CapabilityEntity, Node, Type[CapabilityEntity], Type[Node]]
    ] = field(default=None, builtin=False)
    _target: Node = field(default=None, builtin=True)
    "The node template this relationship is targeting."

    @classmethod
    def _cls_to_yaml(cls, converter: "PythonToYaml") -> dict:
        yaml = converter._shared_cls_to_yaml(cls)
        # only use _valid_target_types if declared directly
        _valid_target_types = cls.__dict__.get("_valid_target_types")
        if _valid_target_types:
            # a derived class declared concrete types
            target_types = [t.tosca_type_name() for t in _valid_target_types]
            yaml[cls.tosca_type_name()]["valid_target_types"] = target_types
        return yaml

    def __set_name__(self, owner, name):
        pass  # override super implementation -- we don't want to set the name, an empty name indicates template is inline

    def to_template_yaml(self, converter: "PythonToYaml") -> dict:
        tpl = super().to_template_yaml(converter)
        if self._default_for:
            if isinstance(self._default_for, _DataclassType):
                _default_for = self._default_for.tosca_type_name()
            elif isinstance(self._default_for, ToscaType):
                _default_for = self._default_for._name
            else:
                _default_for = self._default_for
            tpl["default_for"] = _default_for
        return tpl

    def __getitem__(self, target: Node) -> Self:
        if self._target:
            return dataclasses.replace(self, _target=target)  # type: ignore
        self._target = target
        return self

    def get_embedded_name(self) -> str:
        if self._node:
            return f"{self._node._name}::.requirements::[.name={self._local_name}]"
        return self._name


RelationshipType = Relationship  # deprecated


class Interface(ToscaObject):
    """
    Base class for defining custom TOSCA `Interface Types`. Each public method (without a leading "_") corresponds to a TOSCA `tosca.operation`.  TOSCA types such as `Nodes <Node>` use multiple inheritance to implement interface operations.
    """

    # "Note: Interface types are not derived from ToscaType"
    _type_name: ClassVar[str] = ""
    "Set this in the class definition if the TOSCA type name is different from the class name."
    _type_section: ClassVar[str] = "interface_types"
    _template_section: ClassVar[str] = "interface_types"
    _type_metadata: ClassVar[Optional[Dict[str, JsonType]]] = None
    "Set this in the class definition to set metadata for the TOSCA interface type."
    _interface_requirements: ClassVar[Optional[List[str]]] = None
    "Set this in the class definition to include as the `requirements <Extensions>` key on the TOSCA YAML ``interface`` declarations (an Unfurl extension for specifying the :std:ref:`connections` that its operations need to function)."

    @classmethod
    def _cls_to_yaml(cls, converter: "PythonToYaml") -> dict:
        body: Dict[str, Any] = converter.yaml_cls()
        tosca_type_name = cls.tosca_type_name()
        doc = cls.__doc__ and cls.__doc__.strip()
        if doc:
            body["description"] = doc
        if cls._type_metadata:
            body["metadata"] = metadata_to_yaml(cls._type_metadata)

        for name, obj in cls.__dict__.items():
            # add empty operations
            if name[0] != "_" and converter.is_operation(obj):
                doc = obj.__doc__ and obj.__doc__.strip()
                if doc:
                    op = converter.yaml_cls(description=doc)
                else:
                    op = None
                op_name = getattr(obj, "operation_name", name)
                body.setdefault("operations", converter.yaml_cls())[op_name] = op
            elif isinstance(obj, _DataclassType) and issubclass(obj, ToscaInputs):
                body["inputs"] = obj._cls_to_yaml(converter)
        # _interfaces_yaml returns {short name: body} for the interface:
        implementation_yaml = converter._interfaces_yaml(None, cls)
        if not implementation_yaml:
            if not body:
                return implementation_yaml  # return empty dict to skip
            return {tosca_type_name: body}
        else:
            implementation_body = next(iter(implementation_yaml.values()))
            implementation_body.pop("type", None)
            converter.set_bases(cls, body)
            body.update(implementation_body)
            return {tosca_type_name: body}


InterfaceType = Interface  # deprecated


class ArtifactEntity(_OwnedToscaType):
    """A TOSCA artifact template."""

    _type_section: ClassVar[str] = "artifact_types"
    _mime_type: ClassVar[Optional[str]] = None
    _file_ext: ClassVar[Optional[List[str]]] = None
    _builtin_fields: ClassVar[Sequence[str]] = (
        "file",
        "repository",
        "deploy_path",
        "version",
        "checksum",
        "checksum_algorithm",
        "permissions",
        "intent",
        "target",
        "order",
        "contents",
        "dependencies",
    )
    file: str = field(default="")
    repository: Optional[str] = field(default=None)
    deploy_path: Optional[str] = field(default=None)
    version: Optional[str] = field(default=None)
    checksum: Optional[str] = field(default=None)
    checksum_algorithm: Optional[str] = field(default=None)
    permissions: Optional[str] = field(default=None)
    intent: Optional[str] = field(default=None)
    target: Optional[str] = field(default=None)
    order: Optional[int] = field(default=None)
    contents: Optional[str] = field(default=None)
    dependencies: Optional[List[Union[str, Dict[str, str]]]] = field(default=None)

    @classmethod
    def _handle_builtin_field(
        cls, name: str, default: Any, annotation: Optional[Any]
    ) -> Optional[dataclasses.Field]:
        bfield = super()._handle_builtin_field(name, default, annotation)
        if bfield:
            return bfield
        if name in cls._builtin_fields:
            if cls.__module__ != __name__:  # this is a derived class
                if isinstance(default, _Tosca_Field):
                    assert (
                        default._tosca_field_type is None
                        or default._tosca_field_type == ToscaFieldType.property
                    )
                    if default._default_factory is not dataclasses.MISSING:
                        if hasattr(default._default_factory, "_is_template_function"):
                            factory = lambda: default._default_factory(  # type: ignore
                                _DataclassTypeProxy(cls)
                            )
                        else:
                            factory = default._default_factory
                        _field = field(default_factory=factory)
                    else:
                        _field = field(default=default.default)
                else:
                    if isinstance(default, dataclasses.Field):
                        _field = default
                    else:
                        _field = field(default=default)
                if annotation is not None:
                    field_type = annotation
                else:
                    # use the builtin field's type
                    field_type = cls.__dataclass_fields__[name].type
                    assert field_type
                _field.name = name
                _field.type = field_type
                if isinstance(_field, _Tosca_Field):
                    _field.owner = cls
                setattr(cls, name, _field)
                return _field
        return None

    @classmethod
    def _cls_to_yaml(cls, converter: "PythonToYaml") -> dict:
        yaml = converter._shared_cls_to_yaml(cls)
        if cls._mime_type:
            yaml[cls.tosca_type_name()]["mime_type"] = cls._mime_type
        if cls._file_ext:
            yaml[cls.tosca_type_name()]["file_ext"] = cls._file_ext
        return yaml

    def to_template_yaml(self, converter: "PythonToYaml") -> dict:
        converter._global_artifacts.pop(id(self), None)
        tpl = super().to_template_yaml(converter)
        for field in self._builtin_fields:
            val = getattr(self, field, None)
            if val is not None:
                tpl[field] = to_tosca_value(val)
        return tpl

    def to_yaml(self, dict_cls=dict) -> Optional[Dict]:
        return dict_cls(get_artifact=["SELF", self._name or self._local_name])

    def get_embedded_name(self) -> str:
        if self._node:
            return f"{self._node._name}::.artifacts::{self._local_name}"
        return self._name

    def execute(self, *args, **kwargs) -> Optional["ToscaOutputs"]:
        # add a catch all here so if a subtype doesn't define an execute method,
        # we can treat that as untyped, allowing any input to be set
        return None


ArtifactType = ArtifactEntity  # deprecated


class Policy(ToscaType):
    """A TOSCA policy template."""

    _type_section: ClassVar[str] = "policy_types"
    _template_section: ClassVar[str] = "policies"
    _targets: Sequence[Union[Node, "Group"]] = field(
        default=(), builtin=True, name="targets"
    )

    @classmethod
    def _cls_to_yaml(cls, converter: "PythonToYaml") -> dict:
        return converter._shared_cls_to_yaml(cls)

    def to_template_yaml(self, converter: "PythonToYaml") -> dict:
        tpl = super().to_template_yaml(converter)
        if self._targets:
            tpl["targets"] = to_tosca_value(self._targets)
        return tpl


PolicyType = Policy  # deprecated


class Group(ToscaType):
    """A TOSCA group template."""

    _type_section: ClassVar[str] = "group_types"
    _template_section: ClassVar[str] = "groups"
    _members: Sequence[Union[Node, "Group"]] = field(
        default=(), builtin=True, name="members"
    )

    @classmethod
    def _cls_to_yaml(cls, converter: "PythonToYaml") -> dict:
        return converter._shared_cls_to_yaml(cls)

    def to_template_yaml(self, converter: "PythonToYaml") -> dict:
        tpl = super().to_template_yaml(converter)
        if self._members:
            tpl["members"] = to_tosca_value(self._members)
        return tpl


GroupType = Group  # deprecated
