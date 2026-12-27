# Copyright (c) 2023 Adam Souzis
# SPDX-License-Identifier: MIT
import contextlib
import sys
import os.path
import logging
import traceback
from pathlib import Path
from importlib.abc import Loader
from importlib.machinery import ModuleSpec, PathFinder
from importlib.util import spec_from_file_location, spec_from_loader, module_from_spec
import weakref
from contextvars import ContextVar
from typing_extensions import TypeGuard
from contextlib import contextmanager
from typing import (
    Any,
    Callable,
    Dict,
    Generator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    Type,
    runtime_checkable,
    TypeVar,
    Union,
)
from abc import ABCMeta
from types import (
    BuiltinMethodType,
    CodeType,
    FrameType,
    MethodType,
    ModuleType,
    resolve_bases,
)
import importlib._bootstrap
from _ast import AnnAssign, Assign, ClassDef, Expr
from ast import Constant, Name
import ast
import builtins
import dis
import functools
import string
import _string
from toscaparser.imports import ImportResolver
from . import reads
from RestrictedPython import CompileResult
from RestrictedPython import RestrictingNodeTransformer
from RestrictedPython import safe_builtins
from RestrictedPython.transformer import (
    ALLOWED_FUNC_NAMES,
    FORBIDDEN_FUNC_NAMES,
    INSPECT_ATTRIBUTES,
)
from RestrictedPython.Guards import (
    guarded_iter_unpack_sequence,
    guarded_unpack_sequence,
)

from . import Namespace, global_state, safe_mode

logger = logging.getLogger("tosca")

PRINT_AST_SRC = os.getenv("UNFURL_TEST_PRINT_AST_SRC")
FORCE_SAFE_MODE = os.getenv("UNFURL_TEST_SAFE_LOADER")
SKIP_LOADER = os.getenv("UNFURL_TEST_SKIP_LOADER") != "no" and (
    os.getenv("UNFURL_TEST_SKIP_LOADER")
)

# python standard library modules matches those added to utility_builtins
ALLOWED_MODULES = (
    "unfurl",
    "typing",
    "typing_extensions",
    "tosca",
    "tosca.scalars",
    "random",
    "math",
    "string",
    "datetime",
    "urllib.parse",
    "re",
    "base64",
    "os.path",
)

# XXX have the unfurl package set these:
ALLOWED_PRIVATE_PACKAGES = (
    "unfurl.tosca_plugins",
    "unfurl.configurators.templates",
)

# the modules of the unfurl package that safe mode exposes, with
# ALLOWED_PRIVATE_PACKAGES' submodules; unfurl.dsl.get_allowed_modules reads this
EXPOSED_PACKAGES = (
    "unfurl.tosca_plugins",
    "unfurl.tosca_plugins.cloudmap_defs",
    "unfurl.configurators",
    "unfurl.configurators.templates",
)

# the host's runtime: safe-mode code reads their objects only through an API
# that tosca, an exposed module or its own code declares
_HOST_PACKAGES = ("unfurl", "toscaparser", "ansible", "jinja2")

# what code that reads an object only as data may still call; the template
# sandbox in unfurl.support uses these too
MAPPING_READ_METHODS = frozenset(("get", "items", "keys", "values"))
SEQUENCE_READ_METHODS = frozenset(("count", "index"))

__os_path_safe__ = (
    "normcase",
    "isabs",
    "join",
    "splitdrive",
    "splitroot",
    "split",
    "splitext",
    "basename",
    "dirname",
    "commonprefix",
    "normpath",
    "abspath",
    "supports_unicode_filenames",
    "relpath",
    "commonpath",
)

_STRING_SAFE = (
    "Template",
    "ascii_letters",
    "ascii_lowercase",
    "ascii_uppercase",
    "capwords",
    "digits",
    "hexdigits",
    "octdigits",
    "printable",
    "punctuation",
    "whitespace",
)

# the names safe-mode DSL in this repository and yaml2python's output use,
# and other common annotations; never ones that evaluate strings or return
# `type` (`get_origin`). Of those that set attributes on what they decorate,
# only `dataclass_transform`, which the DSL uses: only type checkers read it
_TYPING_SAFE = (
    "AbstractSet",
    "Annotated",
    "Any",
    "AnyStr",
    "assert_never",
    "assert_type",
    "AsyncGenerator",
    "AsyncIterable",
    "AsyncIterator",
    "Awaitable",
    "BinaryIO",
    "Callable",
    "cast",
    "ChainMap",
    "ClassVar",
    "Collection",
    "Concatenate",
    "Container",
    "Coroutine",
    "Counter",
    "dataclass_transform",
    "DefaultDict",
    "Deque",
    "Dict",
    "Doc",
    "Final",
    "FrozenSet",
    "Generator",
    "Generic",
    "get_args",
    "Hashable",
    "IO",
    "is_typeddict",
    "ItemsView",
    "Iterable",
    "Iterator",
    "KeysView",
    "List",
    "Literal",
    "LiteralString",
    "Mapping",
    "Match",
    "MutableMapping",
    "MutableSequence",
    "MutableSet",
    "NamedTuple",
    "Never",
    "NewType",
    "NoReturn",
    "NotRequired",
    "Optional",
    "OrderedDict",
    "overload",
    "ParamSpec",
    "ParamSpecArgs",
    "ParamSpecKwargs",
    "Pattern",
    "Protocol",
    "ReadOnly",
    "Required",
    "reveal_type",
    "Reversible",
    "Self",
    "Sequence",
    "Set",
    "Sized",
    "SupportsAbs",
    "SupportsBytes",
    "SupportsComplex",
    "SupportsFloat",
    "SupportsIndex",
    "SupportsInt",
    "SupportsRound",
    "Text",
    "TextIO",
    "Tuple",
    "Type",
    "TYPE_CHECKING",
    "TypeAlias",
    "TypeAliasType",
    "TypedDict",
    "TypeGuard",
    "TypeIs",
    "TypeVar",
    "TypeVarTuple",
    "Union",
    "Unpack",
    "ValuesView",
)

# what safe mode exposes of these modules, instead of `__safe__` or `__all__`
_SAFE_NAMES: Dict[str, Tuple[str, ...]] = {
    "os.path": __os_path_safe__,
    "string": _STRING_SAFE,
    "typing": _TYPING_SAFE,
    "typing_extensions": _TYPING_SAFE,
}


def _exposed_names(name: str, module: ModuleType) -> Tuple[str, ...]:
    """The names of ``module`` that safe mode exposes as module ``name``."""
    listed = _SAFE_NAMES.get(name)
    if listed is None:
        return tuple(getattr(module, "__safe__", getattr(module, "__all__", ())))
    # skip what this Python's version of the module lacks, or `import *` fails
    return tuple(n for n in listed if hasattr(module, n))


def get_allowed_modules(packages=()) -> Dict[str, ModuleType]:
    # make sure these ALLOWED_MODULES have been imported
    import re, base64, math, string, datetime, urllib.parse, random

    allowed: Dict[str, ModuleType] = {}
    for name in ALLOWED_MODULES + packages:
        if name in sys.modules:
            first, sep, last = name.partition(".")
            allowed[name] = ImmutableModule(name, sys.modules[name])
            if sep:
                if first in ALLOWED_MODULES:
                    allowed[first] = ImmutableModule(first, sys.modules[first])
                else:
                    kw = {last: allowed[name]}
                    allowed[first] = DeniedModule(first, (), **kw)

    for name in packages:
        # set sub packages as attributes now to prevent Python's import machinery
        # from loading different copy that won't have the sandbox leaf module set.
        first, sep, last = name.partition(".")
        parts = name.split(".")
        if len(parts) == 1:
            continue
        if len(parts) == 2:
            ImmutableModule._ImmutableModule__set_sub_module(  # type: ignore[attr-defined]
                allowed[parts[0]], parts[1], allowed[name]
            )
        else:
            assert len(parts) == 3
            ImmutableModule._ImmutableModule__set_sub_module(  # type: ignore[attr-defined]
                allowed[parts[0] + "." + parts[1]], parts[2], allowed[name]
            )
    return allowed


def get_module_path(module) -> str:
    if getattr(module, "__spec__", None) and module.__spec__.origin:
        # __file__ can be wrong
        return module.__spec__.origin
    elif getattr(module, "__file__", ""):
        return module.__file__
    else:
        assert hasattr(module, "__path__")
        module_path = module.__path__
        try:
            module_path = module_path[0]
        except TypeError:
            # _NamespacePath missing __getitem__ on older Pythons
            module_path = module_path._path[0]  # type: ignore
        return module_path


def _get_file_module_spec(fullname, origin_path, modules):
    if os.path.isfile(origin_path + ".py"):
        # XXX check if yaml also exists and is newer than py and py is autogenerated return yaml
        origin_path += ".py"
    else:
        if os.path.isfile(origin_path + ".yaml"):
            origin_path += ".yaml"
        else:
            return None
    assert os.path.isfile(origin_path), origin_path
    loader = ToscaYamlLoader(fullname, origin_path, modules)
    # typeshed's LoaderProtocol still requires load_module(), which 3.15
    # removed from importlib.abc.Loader: https://github.com/python/typeshed/pull/16859
    return spec_from_loader(fullname, loader, origin=origin_path)  # type: ignore[arg-type]


def _get_dir_module_spec(fullname, repo_path, modules):
    init_path = os.path.join(repo_path, "__init__.py")
    if os.path.exists(init_path):
        loader = ToscaYamlLoader(fullname, init_path, modules)
        return spec_from_file_location(
            fullname,
            init_path,
            loader=loader,  # type: ignore[arg-type]  # see _get_file_module_spec()
            submodule_search_locations=[repo_path],
        )
    else:
        return ModuleSpec(fullname, None, origin=repo_path, is_package=True)


class RepositoryFinder(PathFinder):
    "Place on sys.meta_path to enable finding modules in tosca repositories"

    @classmethod
    def find_spec(
        cls, fullname: str, path=None, target=None, modules=None
    ) -> Optional[ModuleSpec]:
        # path is a list with a path to the parent package or None if no parent
        names = fullname.split(".")
        if names[0] == "tosca_repositories":
            if len(names) == 1:
                return ModuleSpec(fullname, None, is_package=True)
            import_resolver = current_resolver()
            if import_resolver:
                # this may clone a repository
                repo_path = import_resolver.find_repository_path(names[1])
            else:
                # assume already created
                repo_path = os.path.join(
                    current_scope().base_dir, "tosca_repositories", names[1]
                )
            if repo_path:
                if len(names) == 2:
                    if os.path.exists(repo_path):
                        return _get_dir_module_spec(fullname, repo_path, modules)
                    else:
                        logger.error(
                            f"Can't load module {fullname}: {repo_path} doesn't exist"
                        )
                        return None
                else:
                    if SKIP_LOADER:
                        return None
                    origin_path = os.path.join(repo_path, *names[2:])
                    if os.path.isdir(origin_path) and not os.path.isfile(
                        origin_path + ".py"
                    ):
                        return _get_dir_module_spec(fullname, origin_path, modules)
                    return _get_file_module_spec(fullname, origin_path, modules)
            else:
                logger.error(
                    f"Can't load module {fullname}: have you declared a repository for {names[1]}?"
                )
        # XXX special case service-template.yaml as service_template ?
        elif names[0] == "service_template":
            if path:
                try:
                    dir_path = path[0]
                except TypeError:
                    # _NamespacePath missing __getitem__ on older Pythons
                    dir_path = path._path[0]  # type: ignore
            else:
                dir_path = current_base_dir()
            if len(names) == 1:
                return _get_dir_module_spec(fullname, dir_path, modules)
            else:
                if SKIP_LOADER:
                    return None
                origin_path = os.path.join(dir_path, *names[1:])
                if os.path.isdir(origin_path) and not os.path.isfile(
                    origin_path + ".py"
                ):
                    return ModuleSpec(
                        fullname, None, origin=origin_path, is_package=True
                    )
                return _get_file_module_spec(fullname, origin_path, modules)
                # return PathFinder.find_spec(fullname, [dir_path], target)

        #     filepath = os.path.join(dir_path, "service_template.yaml")
        #     # XXX look for service-template.yaml or ensemble-template.yaml files
        #     loader = ToscaYamlLoader(fullname, filepath)
        #     return spec_from_file_location(
        #         fullname, filepath, loader=loader, submodule_search_locations=path
        #     )  # type: ignore
        return None


class ToscaYamlLoader(Loader):
    """Loads a Yaml service template and converts it to Python"""

    def __init__(self, full_name, filepath, modules=None, safe_mode=None):
        self.full_name: str = full_name
        self.filepath: str = filepath
        self.modules: Optional[dict] = modules
        # Explicit override for safe_mode. If None, fall back to the
        # current resolver's get_safe_mode() or global_state.safe_mode.
        self.safe_mode: Optional[bool] = safe_mode

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        with _executing(self.full_name):
            self._exec_module(module)

    def _exec_module(self, module):
        # parse to TOSCA template and convert to python
        path = Path(self.filepath)
        if path.suffix in loader_details[1]:
            from .yaml2python import yaml_to_python

            python_filepath = str(path.parent / (path.stem + ".py"))
            try:
                src = yaml_to_python(
                    self.filepath, python_filepath, import_resolver=current_resolver()
                )
            except Exception:
                logger.error(f"Error parsing {self.filepath}", exc_info=True)
                return
        else:
            python_filepath = str(path)
            with open(path) as f:
                src = f.read()
        if self.safe_mode is not None:
            safe_mode = self.safe_mode
        else:
            import_resolver = current_resolver()
            safe_mode = (
                import_resolver.get_safe_mode()
                if import_resolver
                else global_state.safe_mode
            )
        module.__dict__["__file__"] = python_filepath
        if python_filepath.endswith("__init__.py"):
            path = path.parent
        for i in range(self.full_name.count(".")):
            path = path.parent
        restricted_exec(
            src, vars(module), str(path), self.full_name, self.modules, safe_mode
        )


def _not_in_safe_mode(module_name: str, name: str) -> str:
    return (
        f"{module_name}.{name} isn't available in safe mode"
        ' (use "if not tosca.safe_mode()" to skip this code there)'
    )


class ImmutableModule(ModuleType):
    """Immutable wrapper around allowed modules.
    This is only securely immutable when accessed through safe mode, otherwise it's trivial to circumvent."""

    __always_safe__ = (
        "__safe__",
        "__all__",
        "__name__",
        "__qualname__",
        "__package__",
        "__file__",
        "__root__",
        "__module__",
    )

    def __init__(self, name, module):
        super().__init__(name)
        object.__setattr__(self, "__module", module)
        object.__setattr__(self, "__sub_modules__", {})
        exposed = _exposed_names(name, module)
        object.__setattr__(self, "__exposed", frozenset(exposed))
        object.__setattr__(self, "__exported", tuple(sorted(exposed)))

    def __getattribute__(self, __name: str) -> Any:
        mod_name = super().__getattribute__("__name__")
        module = super().__getattribute__("__module")
        if __name in ("__all__", "__safe__") and mod_name in _SAFE_NAMES:
            # so `import *` imports only the exposed names
            return super().__getattribute__("__exported")
        if (
            __name in ImmutableModule.__always_safe__
            or __name in super().__getattribute__("__exposed")
            or mod_name == "math"
        ):
            # only allow access to public attributes
            # special case "math", it doesn't have __all__
            return getattr(module, __name)
        else:
            try:
                return super().__getattribute__("__sub_modules__")[__name]
            except KeyError:
                if __name in vars(module):
                    raise AttributeError(_not_in_safe_mode(mod_name, __name)) from None
                raise AttributeError(
                    f"module {mod_name!r} has no attribute {__name!r}"
                ) from None

    def __set_sub_module(self, name, v):  # called as _ImmutableModule__set_sub_module
        super().__getattribute__("__sub_modules__")[name] = v
        object.__setattr__(self, name, v)

    def __setattr__(self, name, v):
        raise AttributeError(name)

    def __delattr__(self, name):
        raise AttributeError(name)


class DeniedModule(ModuleType):
    """
    A dummy module that defers raising ImportError until the module is accessed.
    This allows unsafe import statements in the global scope as long as access is never attempted during sandbox execution.
    """

    def __init__(self, name, fromlist, **kw):
        super().__init__(name)
        object.__getattribute__(self, "__dict__").update(kw)
        object.__getattribute__(self, "__dict__")["__fromlist__"] = fromlist

    def __getattribute__(self, __name: str) -> Any:
        if __name == "path" or __name == "parse":
            # for os.path and urlib.parse in allowed modules
            return object.__getattribute__(self, __name)

        name = object.__getattribute__(self, "__name__")
        fromlist = object.__getattribute__(self, "__fromlist__")
        if fromlist and __name in fromlist:
            # the import machinery will try to access attributes on the fromlist
            # pretend it is a DeniedModule to defer ImportErrors until access
            return DeniedModule(__name, (), __package__=name)
        package = object.__getattribute__(self, "__package__")
        full_name = f"{package}.{name}" if package else name
        raise ImportError(_not_in_safe_mode(full_name, __name), name=name)

    def __call__(self, *args, **kwargs):
        raise ImportError(
            f"Denied module {object.__getattribute__(self, '__name__')} is not callable"
        )

    def __setattr__(self, name, v):
        raise AttributeError(name)

    def __delattr__(self, name):
        raise AttributeError(name)


def load_private_module(base_dir: str, modules: Dict[str, ModuleType], name: str):
    parent, sep, last = name.rpartition(".")
    if parent and parent not in modules:
        load_private_module(base_dir, modules, parent)
    if name in modules:
        # cf. "Crazy side-effects!" in _bootstrap.py (e.g. parent could have imported child)
        return modules[name]
    if name.startswith("tosca_repositories") or name.startswith("service_template"):
        spec = RepositoryFinder.find_spec(name, [base_dir])
        if not spec:
            raise ModuleNotFoundError(
                f"No module named {name} (base: {base_dir})", name=name
            )
    else:
        if parent:
            parent_path = get_module_path(modules[parent])
            if os.path.isfile(parent_path):
                parent_path = os.path.dirname(parent_path)
            origin_path = os.path.join(parent_path, last)
        else:
            origin_path = os.path.join(base_dir, name.replace(".", "/"))
        if name in ALLOWED_PRIVATE_PACKAGES:
            spec = ModuleSpec(name, None, origin=origin_path, is_package=True)
        else:
            if os.path.isdir(origin_path) and not os.path.isfile(origin_path + ".py"):
                spec = ModuleSpec(name, None, origin=origin_path, is_package=True)
            else:
                origin_path += ".py"
                if not os.path.isfile(origin_path):
                    raise ModuleNotFoundError(
                        f"No module named {name} at {origin_path}", name=name
                    )
                loader = ToscaYamlLoader(name, origin_path, modules)
                # see _get_file_module_spec()
                spec = spec_from_loader(name, loader, origin=origin_path)  # type: ignore[arg-type]
                assert spec and spec.loader
    module = module_from_spec(spec)
    modules[name] = module
    if spec.loader:
        try:
            assert spec.loader.__class__.__name__ in (
                "_NamespaceLoader",
                "NamespaceLoader",
                "ToscaYamlLoader",
            ), f"unexpected loader {spec.loader}"
            spec.loader.exec_module(module)
        except:
            del modules[name]
            raise
    if parent:
        # Set the module as an attribute on its parent.
        parent_module = modules[parent]
        child = name.rpartition(".")[2]
        if not hasattr(parent_module, child):
            if isinstance(parent_module, ImmutableModule):
                ImmutableModule._ImmutableModule__set_sub_module(  # type: ignore[attr-defined]
                    parent_module, child, module
                )
            else:
                try:
                    setattr(parent_module, child, module)
                except AttributeError:
                    msg = f"Cannot set an attribute on {parent!r} for child module {child!r}"
                    logger.warning(msg)
    return module


def _check_fromlist(module: ModuleType, fromlist):
    # note: allowed modules aren't lazily checked like denied modules and so will raise ImportError in safe mode
    if fromlist:
        module_name = object.__getattribute__(module, "__name__")
        if isinstance(module, ImmutableModule):
            allowed = object.__getattribute__(module, "__exposed")
        else:
            allowed = frozenset(_exposed_names(module_name, module))
        for name in fromlist:
            if (
                name != "*" and name not in allowed
            ):  # and name not in _second_level_packages:
                raise ImportError(
                    _not_in_safe_mode(module_name, name),
                    name=module_name,
                )


def _load_or_deny_module(name, ALLOWED_MODULES, modules):
    if name in modules:
        return modules[name]
    if name in ALLOWED_MODULES:
        module = importlib.import_module(name)
        module = ImmutableModule(name, module)
        modules[name] = module
    else:
        # don't add to modules because fromlist varies
        module = DeniedModule(name, ())
    return module


def __safe_import__(
    base_dir: str,
    ALLOWED_MODULES: Sequence[str],
    modules: Dict[str, ModuleType],
    name: str,
    globals=None,
    locals=None,
    fromlist=(),
    level=0,
):
    parts = name.split(".")
    assert modules is not sys.modules
    if level == 0:
        if name in modules:
            if not fromlist:
                return modules[parts[0]]
            module = modules[name]
            if parts[0] == "tosca_repositories" or name in ALLOWED_PRIVATE_PACKAGES:
                for from_name in fromlist:
                    if from_name != "*" and not hasattr(module, from_name):
                        # e.g. from tosca_repositories.repo import module
                        load_private_module(base_dir, modules, name + "." + from_name)
            if name in ALLOWED_MODULES:
                _check_fromlist(module, fromlist)
            # otherwise a privately loaded or DeniedModule, don't need to validate fromlist besides *
            elif "*" in fromlist:
                _validate_star(module)
            # XXX if DeniedModule, update its __fromlist__ to defer ImportError
            return module
        if name in ALLOWED_MODULES:  # allowed but need to be made ImmutableModule
            if len(parts) > 1:
                first = _load_or_deny_module(parts[0], ALLOWED_MODULES, modules)
                last = ImmutableModule(name, importlib.import_module(name))
                _check_fromlist(last, fromlist)
                modules[name] = last
                # we don't need to worry about _handle_fromlist here because we don't allow importing submodules
                return last if fromlist else first
            else:
                module = ImmutableModule(name, importlib.import_module(name))
                _check_fromlist(module, fromlist)
                modules[name] = module
                return module
        elif name not in ALLOWED_PRIVATE_PACKAGES and parts[0] != "tosca_repositories":
            package_name, sep, module_name = name.rpartition(".")
            # check if module is in an allowed package
            if package_name not in ALLOWED_PRIVATE_PACKAGES:
                if fromlist:
                    return DeniedModule(name, fromlist)
                else:
                    return _load_or_deny_module(parts[0], ALLOWED_MODULES, modules)
            # not denied, so fall through to load_private_module() below
    else:
        # relative import so load_private_module
        package = globals["__package__"] if globals else None
        importlib._bootstrap._sanity_check(name, package, level)  # type: ignore[attr-defined]
        name = importlib._bootstrap._resolve_name(name, package, level)  # type: ignore[attr-defined]

    # load user code in our restricted environment
    module = load_private_module(base_dir, modules, name)
    if fromlist:
        if "*" in fromlist:
            _validate_star(module)
        # see https://github.com/python/cpython/blob/3.11/Lib/importlib/_bootstrap.py#L1207
        importlib._bootstrap._handle_fromlist(  # type: ignore[attr-defined]
            module, fromlist, lambda name: load_private_module(base_dir, modules, name)
        )
        if "*" in fromlist:
            # again: the submodules that __all__ names can change it
            _validate_star(module)
    elif len(parts) > 1:
        return load_private_module(base_dir, modules, parts[0])
    return module


def _validate_star(module):
    # ok if there's no __all__ because default * will exclude names that start with "_"
    names = tuple(getattr(module, "__all__", ()))
    for name in names:
        if not _may_bind(name):
            raise ImportError(
                f"Import of * from {module.__name__} is not permitted: it binds {name!r}",
                name=module.__name__,
            )
    safe = getattr(module, "__safe__", None)
    if safe is not None:
        if set(safe) != set(names):
            raise ImportError(
                f'Import of * from {module.__name__} is not permitted, its "__all__" does not match its "__safe__" attribute.',
                name=module.__name__,
            )


def doc_str(node):
    if isinstance(node, Expr):
        if isinstance(node.value, Constant) and isinstance(node.value.value, str):
            return node.value.value
    return None


def get_descriptions(body):
    doc_strings = {}
    current_name = None
    for node in body:
        if (
            isinstance(node, Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], Name)
        ):
            current_name = node.targets[0].id
            continue
        elif isinstance(node, AnnAssign) and isinstance(node.target, Name):
            current_name = node.target.id
            continue
        elif current_name and doc_str(node):
            doc_strings[current_name] = doc_str(node)
        current_name = None
    return doc_strings


def default_guarded_getattr(ob, name):
    value = getattr(ob, name)
    if isinstance(ob, ModuleType) and not isinstance(value, ModuleType):
        reads.record_attribute(ob, name, __os_path_safe__, sys._getframe(1))
    return value


def _guarded_name(module: str, name: str, value: object) -> object:
    """``value``, after recording it if it's what ``from module import name`` got: the name can be a
    parameter or another variable instead."""
    imported = getattr(sys.modules.get(module), name, None)
    if value is imported and not isinstance(value, ModuleType):
        reads.record_read(module, name, __os_path_safe__, sys._getframe(1))
    return value


def default_guarded_getitem(ob, index):
    # No restrictions.
    return ob[index]


def default_guarded_getiter(ob):
    # No restrictions.
    return ob


def default_guarded_write(ob):
    # No restrictions.
    return ob


def default_guarded_apply(func, *args, **kws):
    return func(*args, **kws)


# safe-mode code reads these but never binds them: isinstance() falls back to
# `__class__`, and the others say which module declared a class, and where
# the module is and which package it imports from
_READ_ONLY_NAMES = frozenset(
    {"__class__", "__module__", "__qualname__", "__name__", "__file__", "__package__"}
)


def _may_bind(name: object) -> bool:
    """Whether safe-mode code may bind ``name``."""
    # an exact str: is_safe_name() calls methods a subclass overrides
    return type(name) is str and name not in _READ_ONLY_NAMES and is_safe_name(name)


def is_safe_name(name: str) -> bool:
    """Whether safe-mode code may use ``name`` as a variable or attribute name."""
    if not name or name in FORBIDDEN_FUNC_NAMES:
        return False
    if name in ALLOWED_FUNC_NAMES:
        return True
    if name[0] == "_" and "__" in name:
        return False  # dunder names, private methods, and private method backdoor
    if name.startswith("_abc_") or name in ("_namespace", "_globals", "register_type"):
        # an ABC's registry and caches, the names a DSL class resolves types
        # with, and the type registry's writer: classes share them across modules
        return False
    if name == "get_tosca_datatype":
        # it returns a TOSCA parser type, which holds state the process shares
        return False
    # the guards compiled code calls, like `_getattr_`
    return not (len(name) > 1 and name[0] == "_" and name[-1] == "_")


_MISSING = object()

# their classes' `evaluate*` methods evaluate strings
_EVALUATING_MODULES = frozenset({"annotationlib", "typing", "typing_extensions"})


def _evaluates(ob: object, name: str) -> bool:
    if not name.lstrip("_").startswith("evaluate"):
        return False
    cls = ob if isinstance(ob, type) else type(ob)
    return getattr(cls, "__module__", "") in _EVALUATING_MODULES


def _is_metaclass(value: object) -> bool:
    """Whether ``value`` is ``type`` or another metaclass: calling one creates
    a class with whatever namespace it's given."""
    # type() first: isinstance() alone falls back to `__class__`, which a
    # DeniedModule raises on
    return (
        issubclass(type(value), type)
        and isinstance(value, type)
        and issubclass(value, type)
    )


@contextmanager
def _defining_sandboxed_class() -> Generator[None, None, None]:
    """Keeps a class that safe-mode code creates from registering its type."""
    defining = global_state.defining_sandboxed_class
    global_state.defining_sandboxed_class = True
    try:
        yield
    finally:
        global_state.defining_sandboxed_class = defining


class _SafeTypeMeta(type):
    """The metaclass of safe mode's ``type``: ``isinstance`` and ``issubclass``
    answer as for ``type``, and calling it creates classes only within the
    names safe mode allows."""

    def __call__(cls, *args: object, **kwargs: object) -> type:
        if kwargs:
            raise TypeError("type() takes no keyword arguments in safe mode")
        if len(args) == 1:
            return _without_metaclass(type(args[0]))
        if len(args) != 3:
            raise TypeError("type() takes 1 or 3 arguments")
        name, bases, namespace = args
        if not (
            type(name) is str
            and isinstance(bases, tuple)
            and isinstance(namespace, dict)
        ):
            raise TypeError(
                "type(name, bases, namespace) takes a str, a tuple and a dict"
            )
        attributes = dict(namespace)
        for key in attributes:
            if not _may_bind(key):
                raise TypeError(f"a class can't define {key!r} in safe mode")
        _check_bases(bases)
        module = _caller_module()
        if module:
            # type() takes it from its caller's frame, which is this one
            attributes.setdefault("__module__", module)
        with _defining_sandboxed_class():
            created = _sandboxed(type(name, bases, attributes))
        return _not_a_metaclass(created)

    def __instancecheck__(cls, instance: object) -> bool:
        return isinstance(instance, type)

    def __subclasscheck__(cls, subclass: type) -> bool:
        return subclass is cls or issubclass(subclass, type)


class SafeType(metaclass=_SafeTypeMeta):
    """``type`` for safe-mode code: safe mode returns it in place of any
    metaclass, and ``type(name, bases, namespace)`` refuses names safe mode
    denies."""

    def __class_getitem__(cls, item: object) -> object:
        # not in Python 3.8, which tosca-package still supports
        from types import GenericAlias

        return GenericAlias(cls, item)


SafeType.__name__ = SafeType.__qualname__ = "type"
SafeType.__module__ = "builtins"

V = TypeVar("V")


def _without_metaclass(value: V) -> Union[V, Type[SafeType]]:
    """``value``, or ``SafeType`` in place of a metaclass, which creates
    classes with whatever namespace it's given."""
    return SafeType if _is_metaclass(value) else value


def _caller_module() -> Optional[str]:
    """The ``__name__`` of the innermost caller outside this module: a starred
    call reaches ``type()`` through ``_apply_``, which is in it."""
    frame: Optional[FrameType] = sys._getframe(1)
    while frame is not None and frame.f_globals.get("__name__") == __name__:
        frame = frame.f_back
    return frame.f_globals.get("__name__") if frame is not None else None


def _check_bases(bases: Tuple[object, ...]) -> None:
    """Raise if a class with ``bases`` would be a metaclass, extend ``SafeType``
    or extend a class of the host's runtime: checked before the class exists, so
    its body can't keep it."""
    for base in resolve_bases(bases):
        if _is_metaclass(base) or (
            issubclass(type(base), type)
            and isinstance(base, type)
            and SafeType in base.__mro__
        ):
            raise TypeError("a class can't extend type in safe mode")
        if (
            issubclass(type(base), type)
            and isinstance(base, type)
            and _has_host_class(base)
        ):
            raise TypeError(f"a class can't extend {base.__qualname__} in safe mode")


def _not_a_metaclass(cls: type) -> type:
    """``cls``, a class safe-mode code just created; raise if it's a
    metaclass or extends ``SafeType``."""
    if _is_metaclass(cls) or SafeType in cls.__mro__:
        raise TypeError("a class can't extend type in safe mode")
    return cls


def _guarded_build_class(
    func: Callable[[], object], name: str, *bases: object, **kwargs: object
) -> type:
    """``__build_class__`` for safe-mode code, which runs each class
    statement: the class can't be a metaclass, and its type doesn't register."""
    # RestrictedPython passes every class statement its `__metaclass__`, `type`
    if kwargs.get("metaclass", type) is not type:
        raise TypeError("a class can't name its metaclass in safe mode")
    _check_bases(bases)
    with _defining_sandboxed_class():
        cls = _sandboxed(builtins.__build_class__(func, name, *bases, **kwargs))
    return _not_a_metaclass(cls)


def _is_abc_registry_method(value: object) -> bool:
    """Whether ``value`` is ``ABCMeta.register`` or ``_dump_registry``, bound or not."""
    if type(value) is MethodType:
        value = value.__func__
    # every ABC safe-mode code reaches has an ancestor the process shares, and
    # a class registered with an ABC is a virtual subclass of its ancestors too
    return value is ABCMeta.register or value is ABCMeta._dump_registry


def from_packages(cls: type, packages: Tuple[str, ...]) -> bool:
    """Whether ``cls`` was defined in a module of one of ``packages``."""
    module = vars(cls).get("__module__")
    return isinstance(module, str) and module.partition(".")[0] in packages


def is_read_method(cls: type, name: str) -> bool:
    """Whether ``name`` is a read-only method of ``cls``, a mapping or a sequence."""
    if issubclass(cls, Mapping):
        return name in MAPPING_READ_METHODS
    return name in SEQUENCE_READ_METHODS and issubclass(cls, Sequence)


_PRIVATE_PACKAGE_PREFIXES = tuple(name + "." for name in ALLOWED_PRIVATE_PACKAGES)

# the classes safe-mode code created
_sandboxed_classes: "weakref.WeakSet[type]" = weakref.WeakSet()

# whether a class's MRO holds a class of the host's runtime
_host_mros: "weakref.WeakKeyDictionary[type, bool]" = weakref.WeakKeyDictionary()


def _sandboxed(cls: type) -> type:
    _sandboxed_classes.add(cls)
    return cls


def _exposed_module(module: str) -> bool:
    return module in EXPOSED_PACKAGES or module.startswith(_PRIVATE_PACKAGE_PREFIXES)


def _is_host_class(cls: type) -> bool:
    """Whether ``cls`` is part of the host's runtime: from one of its packages,
    outside the modules safe mode exposes, and not created by safe-mode code."""
    if not from_packages(cls, _HOST_PACKAGES):
        return False
    return (
        not _exposed_module(vars(cls)["__module__"]) and cls not in _sandboxed_classes
    )


def _has_host_class(cls: type) -> bool:
    """Whether a class in ``cls``'s MRO is part of the host's runtime."""
    try:
        found = _host_mros.get(cls)
    except TypeError:  # unhashable
        return any(_is_host_class(base) for base in cls.__mro__)
    if found is None:
        found = _host_mros[cls] = any(_is_host_class(base) for base in cls.__mro__)
    return found


def _declares_api(cls: type) -> bool:
    """Whether safe-mode code may read the names ``cls`` declares on a host
    object: ``cls`` is from tosca, a module safe mode exposes, or safe-mode code."""
    module = vars(cls).get("__module__")
    if not isinstance(module, str):
        return False
    return (
        module.partition(".")[0] == "tosca"
        or _exposed_module(module)
        or cls in _sandboxed_classes
    )


def _declared(mro: Sequence[type], name: str) -> bool:
    return any(name in vars(base) for base in mro if _declares_api(base))


def _proxied_class(cls: type) -> Optional[type]:
    """The DSL class that a proxy of class ``cls`` stands for, if it's one."""
    for base in cls.__mro__:
        proxied = vars(base).get("_cls")
        if proxied is not None:
            return proxied if isinstance(proxied, type) else None
    return None


class _Super(Protocol):
    """A ``super`` object's attributes, which typeshed doesn't describe."""

    __self__: object
    __thisclass__: type


def _is_super(ob: object) -> TypeGuard[_Super]:
    return type(ob) is super


def _refuses_host_attribute(ob: object, name: str) -> bool:
    """Whether safe-mode code may not read ``name`` on ``ob``, an object of the
    host's runtime or one looked up through such a class. On one, it reads only
    a name that tosca, an exposed module or its own code declares, a proxy's DSL
    fields and methods, and a mapping's or sequence's read-only methods."""
    after: Optional[type] = None
    subject = ob
    if _is_super(ob):
        # super(C, obj) looks the name up after C in obj's MRO
        subject, after = ob.__self__, ob.__thisclass__
    # type() first: isinstance() alone reads `__class__`, which a DeniedModule raises on
    if issubclass(type(subject), type) and isinstance(subject, type):
        cls, is_instance = subject, False
    else:
        cls, is_instance = type(subject), True
    if not _has_host_class(cls) or (is_instance and issubclass(cls, (str, bytes))):
        return False
    mro = cls.__mro__
    if after in mro:
        mro = mro[mro.index(after) + 1 :]
    if _declared(mro, name) or (is_instance and is_read_method(cls, name)):
        return False
    proxied = _proxied_class(cls)
    if proxied is not None and (
        name in getattr(proxied, "__dataclass_fields__", {})
        or _declared(proxied.__mro__, name)
    ):
        return False
    return True


def sandbox_getattr(ob: object, name: str, default: object = _MISSING) -> Any:
    """``getattr`` for safe-mode code, which is also its ``_getattr_``: like
    :func:`safe_guarded_getattr`, and it reads an object of the host's runtime
    only through the API :func:`_refuses_host_attribute` allows."""
    if type(name) is str and _refuses_host_attribute(ob, name):
        raise AttributeError(f'"{name}" is not accessible in safe mode')
    return safe_guarded_getattr(ob, name, default)


def safe_guarded_getattr(ob: object, name: str, default: object = _MISSING) -> Any:
    """``getattr`` with safe mode's guards on names and values.

    Raises AttributeError, even with a ``default``, for a name the compile-time
    policy denies, a frame or code attribute, a typing object's ``evaluate``
    methods, or an ABC's registry methods. It returns
    ``SafeType`` in place of a metaclass, such as ``__class__`` of a class,
    and in place of ``str``'s own ``format`` and ``format_map``, ones that
    look up fields with :func:`sandbox_getattr`.
    """
    if type(name) is not str:
        raise TypeError("attribute name must be a string")
    if not is_safe_name(name) or name in INSPECT_ATTRIBUTES or _evaluates(ob, name):
        raise AttributeError(f'"{name}" is not accessible in safe mode')
    value = getattr(ob, name) if default is _MISSING else getattr(ob, name, default)
    if _is_abc_registry_method(value):
        raise AttributeError(f'"{name}" is not accessible in safe mode')
    return _safe_formatting(_without_metaclass(value))


def sandbox_hasattr(ob: object, name: str) -> bool:
    """``hasattr`` for safe-mode code."""
    try:
        sandbox_getattr(ob, name)
    except AttributeError:
        return False
    return True


class _SafeFormatter(string.Formatter):
    """Formats like ``str.format``, looking up the attributes a field names
    with :func:`safe_guarded_getattr`."""

    def get_field(
        self, field_name: str, args: Sequence[Any], kwargs: Mapping[str, Any]
    ) -> Any:
        first, rest = _string.formatter_field_name_split(field_name)
        obj = self.get_value(first, args, kwargs)
        for is_attr, key in rest:
            obj = sandbox_getattr(obj, key) if is_attr else obj[key]
        return obj, first


_safe_formatter = _SafeFormatter()


def _safe_format(template: str, *args: object, **kwargs: object) -> str:
    return _safe_formatter.vformat(template, args, kwargs)


def _safe_format_map(template: str, mapping: Mapping[str, object]) -> str:
    return _safe_formatter.vformat(template, (), mapping)


def _safe_formatting(value: object) -> object:
    """``value``, or a safe formatter if it is ``str.format`` or
    ``str.format_map``, bound or not."""
    if value is str.format:
        return _safe_format
    if value is str.format_map:
        return _safe_format_map
    if type(value) is BuiltinMethodType:
        bound = value.__self__
        if issubclass(type(bound), str) and isinstance(bound, str):
            if value.__name__ == "format":
                return functools.partial(_safe_format, bound)
            if value.__name__ == "format_map":
                return functools.partial(_safe_format_map, bound)
    return value


def _writable(name: str) -> str:
    if name.startswith("__") or not is_safe_name(name) or name in INSPECT_ATTRIBUTES:
        raise AttributeError(f'"{name}" can not be set in safe mode')
    return name


@runtime_checkable
class _SupportsSetItem(Protocol):
    def __setitem__(self, key: object, value: object, /) -> None: ...


@runtime_checkable
class _SupportsDelItem(Protocol):
    def __delitem__(self, key: object, /) -> None: ...


def _is_host_object(ob: object) -> bool:
    cls = type(ob)
    return _has_host_class(cls) and not issubclass(cls, (str, bytes))


def _refuse_host_items(ob: object) -> None:
    if _is_host_object(ob):
        raise TypeError(
            f"'{type(ob).__name__}' object's items can not be changed in safe mode"
        )


class _GuardedWrite:
    """What safe-mode code sets and deletes an object's attributes and items
    through. It changes nothing on an object of the host's runtime."""

    __slots__ = ("__ob",)
    __ob: object

    def __init__(self, ob: object) -> None:
        object.__setattr__(self, "_GuardedWrite__ob", ob)

    def __setattr__(self, name: str, value: object) -> None:
        ob = self.__ob
        if _is_host_object(ob):
            raise AttributeError(f'"{name}" can not be set in safe mode')
        setattr(ob, _writable(name), value)

    def __delattr__(self, name: str) -> None:
        if _is_host_object(self.__ob):
            raise AttributeError(f'"{name}" can not be deleted in safe mode')
        delattr(self.__ob, _writable(name))

    def __setitem__(self, key: object, value: object) -> None:
        ob = self.__ob
        _refuse_host_items(ob)
        if not isinstance(ob, _SupportsSetItem):
            raise TypeError(
                f"'{type(ob).__name__}' object does not support item assignment"
            )
        ob[key] = value

    def __delitem__(self, key: object) -> None:
        ob = self.__ob
        _refuse_host_items(ob)
        if not isinstance(ob, _SupportsDelItem):
            raise TypeError(
                f"'{type(ob).__name__}' object does not support item deletion"
            )
        del ob[key]


def _defined_in(ob: object, modules: Mapping[str, ModuleType]) -> bool:
    """Whether safe-mode code run as one of ``modules`` defined ``ob``."""
    name = getattr(ob, "__module__", None)
    if not isinstance(name, str) or name.partition(".")[0] in ALLOWED_MODULES:
        return False
    module = modules.get(name)
    return isinstance(module, ModuleType) and not isinstance(
        module, (ImmutableModule, DeniedModule)
    )


def safe_guarded_write(ob: object, modules: Mapping[str, ModuleType]) -> object:
    """``_write_`` for safe-mode code, with the ``modules`` it runs with.

    Raises TypeError for a class, function or Namespace that code outside
    the sandbox defined: those are shared by the whole process.
    """
    if (callable(ob) or isinstance(ob, Namespace)) and not _defined_in(ob, modules):
        raise TypeError(
            f"Modifying objects in {getattr(ob, '__module__', None)} is not permitted: {ob}, {type(ob)}"
        )
    if type(ob) in (dict, list):
        # they have no attributes to set
        return ob
    return _GuardedWrite(ob)


# XXX
# _inplacevar_:  'n += 1' becomes 'n = _inplacevar_("+=", n, 1)'


class ToscaDslNodeTransformer(RestrictingNodeTransformer):
    def __init__(self, errors=None, warnings=None, used_names=None):
        super().__init__(errors, warnings, used_names)
        self._outside_names: Dict[ast.AST, Tuple[str, str]] = {}

    def visit_Module(self, node: ast.Module) -> Any:
        self._outside_names = self._find_outside_names(node)
        return super().visit_Module(node)

    def _find_outside_names(self, tree: ast.Module) -> Dict[ast.AST, Tuple[str, str]]:
        return reads.outside_names(tree, __os_path_safe__)

    def visit_Name(self, node: ast.Name) -> Any:
        visited = super().visit_Name(node)
        if node not in self._outside_names:
            return visited
        origin = [ast.Constant(value) for value in self._outside_names[node]]
        call = ast.Call(ast.Name("_name_", ast.Load()), [*origin, node], [])
        return ast.fix_missing_locations(ast.copy_location(call, node))

    def _name_ok(self, node, name) -> bool:
        return True

    def error(self, node, info):
        # visit_Attribute() checks names inline instead of calling check_name()
        # so we have to do the name check this way:
        if 'invalid attribute name because it starts with "_"' in info:
            if self._name_ok(node, node.attr):
                return
        super().error(node, info)

    def check_name(self, node, name, allow_magic_methods=False):
        if name is None:
            return
        if not self._name_ok(node, name):
            self.error(node, f'"{name}" is an invalid variable name"')

    def check_import_names(self, node):
        return self.node_contents_visit(node)

    def visit(self, node):
        if PRINT_AST_SRC and not ":top" in self.used_names:
            self.used_names[":top"] = node
        v = super().visit(node)
        return v

    def visit_Constant(self, node):
        # allow `...`
        return self.node_contents_visit(node)

    def visit_Ellipsis(self, node):
        # allow `...`
        # replaced by Constant in 3.8
        return self.node_contents_visit(node)

    def visit_AnnAssign(self, node: AnnAssign) -> Any:
        # missing in RestrictingNodeTransformer
        # this doesn't need the logic that is in visit_Assign
        # because it doesn't have a "targets" attribute,
        # and node.target: Name | Attribute | Subscript
        return self.node_contents_visit(node)

    # new Python 3.12 nodes
    def visit_TypeAlias(self, node) -> Any:
        # missing in RestrictingNodeTransformer
        return self.node_contents_visit(node)

    def visit_TypeVar(self, node) -> Any:
        # missing in RestrictingNodeTransformer
        self.check_name(node, node.name)
        return self.node_contents_visit(node)

    def visit_TypeVarTuple(self, node) -> Any:
        # missing in RestrictingNodeTransformer
        self.check_name(node, node.name)
        return self.node_contents_visit(node)

    def visit_ParamSpec(self, node) -> Any:
        # missing in RestrictingNodeTransformer
        self.check_name(node, node.name)
        return self.node_contents_visit(node)

    def visit_ClassDef(self, node: ClassDef) -> Any:
        # find attribute docs in this class definition
        doc_strings = get_descriptions(node.body)
        self.used_names[node.name + ":doc_strings"] = doc_strings
        return super().visit_ClassDef(node)


ALLOWED_FUNC_NAMES = (
    ALLOWED_FUNC_NAMES
    | frozenset(ImmutableModule.__always_safe__)
    | frozenset(["__class__"])
)


class SafeToscaDslNodeTransformer(ToscaDslNodeTransformer):
    def _find_outside_names(self, tree: ast.Module) -> Dict[ast.AST, Tuple[str, str]]:
        return {}  # safe mode refuses to use them

    def _name_ok(self, node, name: str) -> bool:
        if isinstance(node, (ast.Attribute, ast.Name)) and isinstance(
            node.ctx, ast.Load
        ):
            return is_safe_name(name)
        return _may_bind(name)

    def check_import_names(self, node):
        if (
            isinstance(node, ast.ImportFrom)
            and len(node.names) == 1
            and node.names[0].name == "*"
        ):
            return self.node_contents_visit(node)
        else:
            # import * is not allowed (to avoid rebinding attacks)
            return RestrictingNodeTransformer.check_import_names(self, node)


loader_details = ToscaYamlLoader, [".yaml", ".yml"]


class ResolverScope(NamedTuple):
    resolver: Optional[ImportResolver]
    base_dir: str
    service_template_root: str


_DEFAULT_SCOPE = ResolverScope(None, "", "")
_resolver_scope: ContextVar[ResolverScope] = ContextVar(
    "tosca_resolver_scope", default=_DEFAULT_SCOPE
)
# the base dir the loaded private modules were imported relative to
_modules_basedir = ""


def current_scope() -> ResolverScope:
    """The import resolver scope in effect."""
    return _resolver_scope.get()


def current_resolver() -> Optional[ImportResolver]:
    """The import resolver in effect, if any."""
    return _resolver_scope.get().resolver


def current_base_dir() -> str:
    """The directory ``service_template`` imports resolve against."""
    scope = _resolver_scope.get()
    return scope.service_template_root or scope.base_dir

# modules being converted or executed, innermost last
_executing_modules: List[str] = []


@contextmanager
def _executing(full_name: str) -> Generator[None, None, None]:
    _executing_modules.append(full_name)
    try:
        yield
    finally:
        _executing_modules.pop()


def _private_modules() -> Dict[str, ModuleType]:
    return {
        name: module
        for name, module in sys.modules.items()
        if name.startswith(("service_template", "tosca_repositories"))
    }


def _clear_private_modules() -> None:
    for name in list(sys.modules):
        if name.startswith(("service_template", "tosca_repositories")):
            # a nested conversion can't remove a module whose import hasn't finished
            if any(
                executing == name or executing.startswith(name + ".")
                for executing in _executing_modules
            ):
                continue
            del sys.modules[name]


@contextmanager
def preserve_modules() -> Generator[None, None, None]:
    """Restore the private modules loaded on entry."""
    global _modules_basedir
    saved_basedir = _modules_basedir
    modules = _private_modules()
    try:
        yield
    finally:
        _clear_private_modules()
        sys.modules.update(modules)
        _modules_basedir = saved_basedir


@contextmanager
def service_template_root(base_dir: str) -> Generator[None, None, None]:
    """Resolve ``service_template.*`` imports against ``base_dir`` without unloading the modules already imported."""
    token = _resolver_scope.set(
        _resolver_scope.get()._replace(service_template_root=base_dir)
    )
    try:
        yield
    finally:
        _resolver_scope.reset(token)


def _install_finder() -> None:
    if not any(isinstance(finder, RepositoryFinder) for finder in sys.meta_path):
        sys.meta_path.insert(0, RepositoryFinder())


@contextmanager
def using_resolver(
    resolver: Optional[ImportResolver], base_dir: str
) -> Generator[None, None, None]:
    """Resolve imports with ``resolver`` and ``base_dir``, unloading the private modules imported relative to another base dir."""
    global _modules_basedir
    _install_finder()
    outer = _resolver_scope.get()
    if outer.resolver is resolver and outer.base_dir == base_dir:
        yield
        return
    saved_basedir = _modules_basedir
    saved_modules: Optional[Dict[str, ModuleType]] = None
    if _modules_basedir and _modules_basedir != base_dir:
        saved_modules = _private_modules()
        _clear_private_modules()
    _modules_basedir = base_dir
    token = _resolver_scope.set(ResolverScope(resolver, base_dir, ""))
    try:
        yield
    finally:
        _resolver_scope.reset(token)
        if saved_modules is not None and outer.base_dir:
            _clear_private_modules()
            sys.modules.update(saved_modules)
            _modules_basedir = saved_basedir


def _is_shared_class(cls: type) -> bool:
    """Whether ``cls`` is a tosca or unfurl class that every conversion in the process uses."""
    if cls.__module__.partition(".")[0] not in ("tosca", "unfurl"):
        return False
    module = sys.modules.get(cls.__module__)
    if module is None:
        return False
    # not a copy that a safe-mode conversion loaded for itself
    namespace = vars(module)
    for name in cls.__qualname__.split("."):
        found = namespace.get(name)
        namespace = getattr(found, "__dict__", {})
    return found is cls


class PrintCollector:
    # based on RestrictedPython/PrintCollector.py but make it actually print something
    """Collect written text, and return it when called."""

    def __init__(self, _getattr_=None):
        self.txt = []
        self._getattr_ = _getattr_

    def write(self, text):
        self.txt.append(text)

    def __call__(self):
        # not sure when this called?
        return "".join(self.txt)

    def _call_print(self, *objects, **kwargs):
        if kwargs.get("file") is not None:
            # print() calls these, so the code has to be allowed to
            self._getattr_(kwargs["file"], "write")
            if kwargs.get("flush"):
                self._getattr_(kwargs["file"], "flush")
        if not global_state.discard_prints:
            print(*objects, **kwargs)


def get_safe_mode(current_safe_mode: Optional[bool] = None) -> bool:
    if FORCE_SAFE_MODE == "never":
        return False
    if current_safe_mode is None:
        current_safe_mode = safe_mode()
    return bool(FORCE_SAFE_MODE) or current_safe_mode


def _compile_restricted(
    python_src: str, policy: Type[RestrictingNodeTransformer]
) -> CompileResult:
    """Compile `python_src` as ``compile_restricted_exec()`` does."""
    # compile_restricted_exec() ignores dont_inherit, so its code inherits the
    # future imports of RestrictedPython's compile.py. 8.4 added
    # `from __future__ import annotations` there, which turns the DSL's
    # annotations into strings of the rewritten source.
    errors: List[str] = []
    warnings: List[str] = []
    used_names: Dict[str, bool] = {}
    try:
        tree = ast.parse(python_src, "<string>", "exec")
    except (TypeError, ValueError) as e:
        errors.append(str(e))
    except SyntaxError as e:
        statement = e.text.strip() if e.text else None
        errors.append(
            f"Line {e.lineno}: {e.__class__.__name__}: {e.msg}"
            f" at statement: {statement!r}"
        )
    if errors:
        return CompileResult(None, tuple(errors), warnings, used_names)
    policy(errors, warnings, used_names).visit(tree)
    code = None if errors else compile(tree, "<string>", "exec", dont_inherit=True)
    return CompileResult(code, tuple(errors), warnings, used_names)


def _blueprint_lines(error: BaseException) -> List[Tuple[str, int]]:
    """The files and lines of blueprint code in the error's traceback, the innermost last."""
    return [
        (frame.f_globals.get("__file__") or "", line)
        for frame, line in traceback.walk_tb(error.__traceback__)
        if "_getattr_" in frame.f_globals
    ]


def safe_mode_error(
    python_src: str,
    path: str,
    base_dir: str,
    full_name: str,
    modules: Dict[str, ModuleType],
    import_resolver: Optional[ImportResolver] = None,
) -> str:
    """Why safe mode can't convert the file at ``path``, or "". The conversion isn't saved, and the
    modules, templates and types already loaded stay as they are."""
    from ._tosca import _ToscaType
    from .python2yaml import python_src_to_yaml_obj

    saved = (global_state.modules, global_state._all_templates)
    saved_types = dict(_ToscaType._all__types)
    saved_modules = dict(modules)
    global_state._all_templates = {}
    global_state.discard_prints = True  # the normal conversion printed it
    previously_disabled = logger.disabled
    logger.disabled = True  # the caller reports the error
    try:
        python_src_to_yaml_obj(
            python_src,
            dict(__file__=path),
            base_dir,
            full_name,
            safe_mode=True,
            modules=modules,
            import_resolver=import_resolver,
            save_imports=False,
        )
    except Exception as error:
        # drop modules whose import didn't finish
        modules.clear()
        modules.update(saved_modules)
        lines = _blueprint_lines(error)
        if not lines:
            return f"{path}: {error}"
        source, line = lines[-1]
        imported_by = "" if source == path else f"{path}: "
        return f"{imported_by}{source}, line {line}: {error}"
    finally:
        logger.disabled = previously_disabled
        global_state.discard_prints = False
        global_state.modules, global_state._all_templates = saved
        _ToscaType._all__types.clear()
        _ToscaType._all__types.update(saved_types)
    return ""


def restricted_exec(
    python_src: str,
    namespace,
    base_dir: str,
    full_name="service_template",
    modules=None,
    safe_mode=False,
) -> CompileResult:
    # package is the full name of module
    # path is base_dir to the root of the package
    safe_mode = get_safe_mode(safe_mode)
    package, sep, module_name = full_name.rpartition(".")
    if modules is None:
        modules = global_state.modules if safe_mode else sys.modules

    if namespace is None:
        namespace = {}
    tosca_builtins = safe_builtins.copy()
    # https://docs.python.org/3/library/functions.html?highlight=__import__#import__
    safe_import = lambda *args: __safe_import__(
        base_dir, ALLOWED_MODULES, modules, *args
    )
    tosca_builtins["__import__"] = safe_import if safe_mode else __import__
    # add back the safe builtins missing from safe_builtins (in safe mode,
    # getattr and hasattr are guarded), only exclude the following:
    # "aiter", "anext", "breakpoint", "compile", "delattr", "dir", "eval", "exec", "exit", "quit", "print"
    # "globals", "locals", "open", input, setattr, vars, license, copyright, help, credits
    for name in [
        "NotImplemented",
        "all",
        "any",
        "ascii",
        "bin",
        "bytearray",
        "classmethod",
        "dict",
        "enumerate",
        "filter",
        "format",
        "frozenset",
        "getattr",
        "hasattr",
        "iter",
        "list",
        "map",
        "max",
        "memoryview",
        "min",
        "next",
        "object",
        "property",
        "reversed",
        "set",
        "staticmethod",
        "sum",
        "super",
        "type",
    ]:
        tosca_builtins[name] = getattr(builtins, name)
    getattr_: Callable[[object, str], Any] = default_guarded_getattr
    if safe_mode:
        getattr_ = sandbox_getattr
        tosca_builtins["getattr"] = sandbox_getattr
        tosca_builtins["hasattr"] = sandbox_hasattr
        tosca_builtins["type"] = SafeType
        tosca_builtins["__build_class__"] = _guarded_build_class
    namespace.update(
        {
            "_getattr_": getattr_,
            "_name_": _guarded_name,
            "_getitem_": default_guarded_getitem,
            "_getiter_": default_guarded_getiter,
            "_apply_": default_guarded_apply,
            "_write_": (
                functools.partial(safe_guarded_write, modules=modules)
                if safe_mode
                else default_guarded_write
            ),
            "_print_": PrintCollector,
            "__metaclass__": type,
            "_iter_unpack_sequence_": guarded_iter_unpack_sequence,
            "_unpack_sequence_": guarded_unpack_sequence,
        }
    )
    namespace["__builtins__"] = tosca_builtins
    namespace["__name__"] = full_name
    if base_dir and "__file__" not in namespace:
        # try to guess file path from module name
        if full_name.startswith("service_template."):
            # assume service_template is just our dummy package
            module_name = full_name[len("service_template.") :]
        else:
            module_name = full_name
        namespace["__file__"] = (
            os.path.join(base_dir, module_name.lstrip(".").replace(".", "/")) + ".py"
        )
    if package and "__package__" not in namespace:
        namespace["__package__"] = package
    policy = SafeToscaDslNodeTransformer if safe_mode else ToscaDslNodeTransformer
    # print(python_src)
    result = _compile_restricted(python_src, policy)
    if PRINT_AST_SRC and sys.version_info.minor >= 9:
        c_ast = result.used_names[":top"]
        print(ast.unparse(c_ast))  # type: ignore
    if result.errors:
        file_name = namespace.get("__file__", full_name)
        raise SyntaxError(file_name + " " + "\n".join(result.errors))
    if full_name not in modules:
        temp_module = ModuleType(full_name)
        temp_module.__dict__.update(namespace)
        if full_name == "service_template":
            temp_module.__path__ = [current_scope().base_dir]
        modules[full_name] = temp_module
    else:
        temp_module = modules[full_name]
        temp_module.__dict__.update(namespace)
    remove_temp_module = False
    if full_name not in sys.modules:
        # dataclass._process_class() might assume the current module is in sys.modules
        # so to make it happy add a dummy one if its missing
        sys.modules[full_name] = temp_module
        remove_temp_module = True
    if not safe_mode:
        reads.forget_reads(temp_module.__dict__.get("__file__") or "")
    previous_safe_mode = global_state.safe_mode
    previous_mode = global_state.mode
    _executing_modules.append(full_name)
    try:
        global_state.safe_mode = safe_mode
        global_state.mode = "parse"
        global_state.modules = modules
        code: Union[str, CodeType]
        if SKIP_LOADER:
            code = python_src
        else:
            assert result.code, "compiling only fails with errors, raised above"
            code = result.code
        if temp_module:
            with contextlib.nullcontext() if safe_mode else reads.record_reads():
                exec(code, temp_module.__dict__)
            namespace.update(temp_module.__dict__)
        else:
            exec(code, namespace)
    except Exception as e:
        # the lines of this module in the traceback, the innermost last
        lines = [
            line
            for frame, line in traceback.walk_tb(e.__traceback__)
            if frame.f_globals is temp_module.__dict__
        ]
        if not SKIP_LOADER and lines:
            instructions = ""
            if sys.version_info >= (3, 11):
                instructions = "\n".join(
                    f"{instr.opname:20} {instr.argrepr}"
                    for instr in dis.get_instructions(code)  # type: ignore
                    if instr.positions and instr.positions.lineno == lines[0]
                )
            logger.error(
                "Error executing module %s (%s, line %s): %s\n%s",
                full_name,
                namespace.get("__file__"),
                lines[-1],
                e,
                instructions,
            )
        raise
    finally:
        _executing_modules.pop()
        global_state.safe_mode = previous_safe_mode
        global_state.mode = previous_mode
        if remove_temp_module:
            del sys.modules[full_name]
    return result
