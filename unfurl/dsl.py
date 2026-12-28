# Copyright (c) 2023 Adam Souzis
# SPDX-License-Identifier: MIT
"""
Binding between Unfurl's runtime and the TOSCA Python DSL.
"""
#  We need a way to map class and templates in defined in the Python DSL to the instances
#  created when running a job and have the DSL objects reflect those values.
#
# Design constraints

# * class and template may exist for types and templates defined in yaml but haven't been loaded
# * tosca names don't necessarily map to a module
# * untrusted python code needs to be partitioned so definitions don't intermingle
# * we only need to register class and template when running jobs (which requires trust)
# * util.register_class is global so will not be partitioned but is only used when running jobs (which requires trust)

# Implementation

# * don't register types and templates in safe mode
# * template names need to be per module (assumes module maps to a topology)
# * instead of register configurator class just generate key that maps to function on the "class: module:class.method"
# * ConfiguratorSpec.create() uses that key to create a DslMethodConfigurator
# * use the same mechanism to enable calling methods on objs and expose that as a "computed" expression function.
# * TODO? special case tosca and unfurl packages to load modules as needed

import contextlib
import functools
import inspect
import io
import json
import os
from pathlib import Path
import importlib
import pprint
import re
import types
from typing import (
    Any,
    Callable,
    ContextManager,
    Dict,
    Generator,
    Generic,
    List,
    MutableMapping,
    MutableSequence,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    Type,
    TypeVar,
    Union,
    cast,
    TYPE_CHECKING,
)
from typing_extensions import TypedDict
import tosca
from tosca import (
    InstanceProxy,
    ToscaInputs,
    ToscaOutputs,
    ToscaType,
    DataEntity,
    ToscaFieldType,
    TypeInfo,
    is_newer_than,
    python_path_for,
    yaml_path_for,
)
import tosca.loader
from tosca._tosca import (
    _Tosca_Field,
    ArtifactEntity,
    Node,
    global_state,
    FieldProjection,
    EvalData,
    _get_field_from_prop_ref,
)
from .logs import getLogger, sensitive
from .eval import RefContext, _map_value, set_eval_func, Ref
from .result import Result, Results, ResultsItem, ResultsMap, CollectionProxy
from .runtime import (
    ArtifactInstance,
    CapabilityInstance,
    EntityInstance,
    NodeInstance,
    RelationshipInstance,
)
from .spec import (
    ArtifactSpec,
    EntitySpec,
    NodeSpec,
    RelationshipSpec,
    PolicySpec,
    GroupSpec,
)
from .merge import copy as copy_map
from .support import Status
from .repo import RepoView
from .util import UnfurlError, UnfurlTaskError, get_base_dir
from tosca.reads import OutsideRead, reads_of
from tosca.python2yaml import (
    DEPENDENCIES_FORMAT,
    _OperationProxy,
    python_src_to_yaml_obj,
    WritePolicy,
    _write_yaml,
)
from .configurator import Configurator, ConfiguratorResult, TaskView
import sys

if TYPE_CHECKING:
    from .manifest import Manifest
    from .yamlloader import ImportResolver, ImportResolver_Context

logger = getLogger("unfurl")


def import_module(module_name: str) -> types.ModuleType:
    """Make sure tosca mode is 'parse' when importimg a module."""
    with tosca.set_evaluation_mode("parse"):
        return importlib.import_module(module_name)


_N = TypeVar("_N", bound=tosca.Namespace)

_warned_edited_yaml: Set[str] = set()


def is_python_file_newer(
    yaml_contents: str,
    path: str,
    repo_view: Optional[RepoView],
    base_dir: str,
    safe_mode: bool = False,
) -> Optional[str]:
    yaml_path = Path(path)
    python_path = yaml_path.parent / (yaml_path.stem + ".py")
    if not WritePolicy.is_auto_generated(yaml_contents):  # or don't overwrite
        return None
    if not python_path.exists():
        return None
    if is_newer_than(path, python_path) and _was_converted_as(
        yaml_contents, path, str(python_path), repo_view, base_dir, safe_mode
    ):
        return ""  # skip if yaml file is newer
    # only overwrite if the yaml file wasn't modified by another process
    if not WritePolicy.ok_to_modify_auto_generated(yaml_contents, path):
        abs_path = os.path.abspath(path)
        if abs_path not in _warned_edited_yaml:
            _warned_edited_yaml.add(abs_path)
            logger.warning(
                'Using %s, which was edited after it was generated from %s; the newer %s is ignored. '
                'Delete %s or change its header to "overwrite ok" to regenerate it.',
                path,
                python_path.name,
                python_path,
                yaml_path.name,
            )
        return None
    return str(python_path)


def _dependencies_path(yaml_path: str) -> Optional[str]:
    """Where the dependencies of the conversion at ``yaml_path`` are recorded, or None
    if it isn't in a ``__pycache__`` directory (which is never committed)."""
    if not python_path_for(Path(yaml_path)):
        return None
    return yaml_path[: -len(".yaml")] + ".deps.json"


class ConversionRecord(TypedDict, total=False):
    """What a conversion's dependencies file records."""

    format: int
    unfurl: str
    sources: List[str]
    repositories: Dict[str, str]
    reads_outside: bool


def read_dependencies(yaml_path: str) -> ConversionRecord:
    """What's recorded about the conversion at ``yaml_path``: empty if nothing is."""
    deps_path = _dependencies_path(yaml_path)
    if not deps_path:
        return {}
    try:
        with open(deps_path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _source_repositories(
    import_resolver: "ImportResolver", sources: List[str]
) -> Dict[str, str]:
    """The repositories whose copies hold ``sources``: each name with its copy's folder."""
    manifest = import_resolver.manifest
    if not manifest:
        return {}
    copies: Dict[str, str] = {}
    for name, repo_view in manifest.repositories.items():
        # skip the entries keyed by url, which can't be resolved by name, and unfurl,
        # the installed package, which the version recorded covers
        if name in ("self", "project", "unfurl") or "/" in name or ":" in name:
            continue
        url = repo_view.repository.url or ""
        if url.startswith(("file:", "git-local:", "/")):
            continue  # a local folder, not a copy of a remote repository at a revision
        if repo_view.working_dir:
            copies[name] = os.path.realpath(repo_view.working_dir)
    found: Dict[str, str] = {}
    for source in sources:
        matches = [
            (len(folder), name, folder)
            for name, folder in copies.items()
            if source.startswith(folder + os.sep)
        ]
        if matches:
            _, name, folder = max(matches)  # the deepest: a copy can be inside "spec"
            found[name] = folder
    return found


def _write_dependencies(
    yaml_path: str,
    sources: List[str],
    repositories: Dict[str, str],
    reads_outside: bool,
) -> None:
    deps_path = _dependencies_path(yaml_path)
    if not deps_path:
        return
    from . import __version__

    with open(deps_path, "w") as f:
        json.dump(
            dict(
                format=DEPENDENCIES_FORMAT,
                unfurl=__version__(True),
                sources=sources,
                repositories=repositories,
                reads_outside=reads_outside,
            ),
            f,
            indent=1,
        )


def conversion_sources(path: str) -> List[str]:
    """The Python files that ``path``, a Python file or the YAML generated from one, was converted from."""
    python_path = Path(path)
    if python_path.suffix == ".yaml":
        python_path = python_path_for(python_path) or python_path.with_suffix(".py")
    if python_path.suffix != ".py" or not python_path.is_file():
        return []
    sources = [str(python_path)]
    return sources + (read_dependencies(str(yaml_path_for(python_path))).get("sources") or [])


def dependencies_changed(
    yaml_path: str,
    recorded: ConversionRecord,
    import_resolver: Optional["ImportResolver"] = None,
    ignore_reads: bool = False,
) -> bool:
    """Whether what the conversion cached at ``yaml_path`` was generated from changed
    after it, besides its own source: a blueprint module that was loaded (its code can
    create templates and its values can be used in them), the copy of a repository it
    came from, or the version of unfurl that converted it. What a blueprint reads from outside
    counts as changed, except in safe mode, which can't read it, or with ``ignore_reads``.
    Only for a conversion in ``__pycache__``, where they're recorded: ``recorded`` is what
    ``read_dependencies()`` returns."""
    if not _dependencies_path(yaml_path):
        return False
    from . import __version__

    if recorded.get("format") != DEPENDENCIES_FORMAT:
        return True  # or converted before they were recorded
    if recorded.get("unfurl") != __version__(True):
        return True
    if recorded.get("reads_outside") and not ignore_reads:
        if not import_resolver or not import_resolver.get_safe_mode():
            return True
    repositories = recorded.get("repositories")
    if repositories is None:
        return True  # recorded before the repositories were
    if import_resolver is not None:
        for name, folder in repositories.items():
            # resolving it now checks out the revision this load wants, so a change
            # shows in the sources' times below; a different copy is a change too
            try:
                resolved = import_resolver.find_repository_path(name)
            except UnfurlError:
                return True  # converting it again reports the error if it needs the repository
            if not resolved or os.path.realpath(resolved) != folder:
                return True
    for source in recorded.get("sources") or []:
        if not os.path.exists(source) or not is_newer_than(yaml_path, source):
            return True
    return False


def is_yaml_file_newer(
    yaml_contents: str,
    yaml_path: str,
    python_path: str,
    repo_view: Optional[RepoView],
    base_dir: str,
    safe_mode: bool,
) -> bool:
    if not WritePolicy.is_auto_generated(yaml_contents):
        return False  # don't use yaml
    return is_newer_than(yaml_path, python_path) and _was_converted_as(
        yaml_contents, yaml_path, python_path, repo_view, base_dir, safe_mode
    )


def _was_converted_as(
    yaml_contents: str,
    yaml_path: str,
    python_path: str,
    repo_view: Optional[RepoView],
    base_dir: str,
    safe_mode: bool,
) -> bool:
    """Whether ``convert_to_yaml()`` would convert ``python_path`` as the same module now, and what the YAML leaves out in safe mode isn't needed."""
    if not WritePolicy.ok_to_modify_auto_generated(yaml_contents, yaml_path):
        return True  # edited after it was generated, so keep it
    try:
        module_name = get_module_name(python_path, repo_view, base_dir)
    except ValueError:
        return True  # outside base_dir, so it can't be regenerated
    if not safe_mode and WritePolicy.generated_in_safe_mode(yaml_contents):
        return False
    return WritePolicy.generated_module_name(yaml_contents) == module_name


def maybe_reconvert(
    import_resolver: "ImportResolver",
    yaml_contents: str,
    path: str,
    repo_view: Optional[RepoView],
    base_dir: str,
) -> Optional[dict]:
    "If the YAML was generated from a Python file, regenerate if Python file is newer."
    # path is a yaml file
    python_path = is_python_file_newer(
        yaml_contents, path, repo_view, base_dir, import_resolver.get_safe_mode()
    )
    if not python_path:
        return None
    # reconstruct context
    # file_name is not used if is_file is True
    ctx: ImportResolver_Context = (
        True,
        repo_view,
        base_dir,
        "",
    )
    # use import resolver to load the python file so we go through its cache
    # it will call convert_to_yaml() if it wasn't cached
    tosca_tpl, cacheable = import_resolver.load_yaml(python_path, None, ctx)
    return tosca_tpl


def get_allowed_modules():
    # import packages that can be referenced in safe mode
    import unfurl.tosca_plugins
    import unfurl.tosca_plugins.cloudmap_defs
    import unfurl.configurators
    import unfurl.configurators.templates

    return tosca.loader.get_allowed_modules(tosca.loader.EXPOSED_PACKAGES)


def get_module_name(path: str, repo_view: Optional[RepoView], base_dir: str) -> str:
    """The name of the module that ``convert_to_yaml()`` converts the Python file at ``path`` as."""
    path = os.path.abspath(path)
    # the built-in "unfurl" repository can resolve without a repo_view
    unfurl_dir = Path(__file__).parent
    if Path(path).is_relative_to(unfurl_dir):
        relpath = ".".join(Path(get_base_dir(path)).relative_to(unfurl_dir).parts)
        package = "unfurl." + relpath if relpath else "unfurl"
        return package + "." + Path(path).stem
    if repo_view and repo_view.repository:
        if repo_view.repo:
            root_path = repo_view.working_dir
        else:
            root_path = base_dir
        package_path = Path(get_base_dir(path)).relative_to(root_path)
        relpath = str(package_path).strip("/").replace("/", ".").strip(".")
        if repo_view.repository.name == "unfurl":
            package = "unfurl"
        else:
            name = re.sub(r"\W", "_", repo_view.repository.name)
            assert name.isidentifier(), name
            package = "tosca_repositories." + name
    else:
        package_path = Path(get_base_dir(path)).relative_to(base_dir)
        relpath = str(package_path).replace("/", ".").strip(".")
        package = "service_template"
    if relpath:
        package += "." + relpath
    return package + "." + Path(path).stem


_warned_reads: Set[str] = set()


def _warn_about_reads(reads: List[OutsideRead]) -> None:
    by_file: Dict[str, List[str]] = {}
    for read in reads:
        by_file.setdefault(read.path, []).append(f"{read.name} (line {read.line})")
    for path, names in by_file.items():
        if path not in _warned_reads:
            _warned_reads.add(path)
            logger.warning(
                "%s calls %s when it is imported, so its generated TOSCA template cannot be cached.",
                path,
                ", ".join(names),
            )


def _changed_since_conversion(
    path: str, yaml_path: str, import_resolver: "ImportResolver"
) -> bool:
    """Whether ``path``, or something it's converted from, changed after ``yaml_path`` was saved."""
    return (
        not os.path.isfile(yaml_path)
        or not is_newer_than(yaml_path, path)
        or dependencies_changed(
            yaml_path, read_dependencies(yaml_path), import_resolver, ignore_reads=True
        )
    )


def convert_to_yaml(
    import_resolver: "ImportResolver",
    contents: str,
    path: str,
    repo_view: Optional[RepoView],
    base_dir: str,
    yaml_path: str,
    yaml_dict=dict,
) -> dict:
    from ruamel.yaml.comments import CommentedMap

    from .yamlloader import yaml

    tosca._tosca.yaml_cls = yaml_dict
    path = os.path.abspath(path)
    namespace: Dict[str, Any] = dict(__file__=path)
    logger.trace(
        f"converting Python to YAML: {path} {'in ' + repo_view.repository.name if repo_view and repo_view.repository else ''} (base: {base_dir})"
    )
    module_name = get_module_name(path, repo_view, base_dir)
    record_module_root(import_resolver.manifest, module_name, base_dir)
    safe_mode = import_resolver.get_safe_mode()
    write_policy = WritePolicy[os.getenv("UNFURL_OVERWRITE_POLICY") or "auto"]
    if import_resolver.manifest.modules is None:
        import_resolver.manifest.modules = get_allowed_modules()
    dependencies: List[str] = []
    safe_mode_error = ""
    check_safe_mode = (
        not safe_mode
        and tosca.loader.FORCE_SAFE_MODE != "never"
        and not module_name.startswith("unfurl.")
        and _changed_since_conversion(path, yaml_path, import_resolver)
    )
    with tosca.loader.using_resolver(import_resolver, base_dir):
        yaml_src = python_src_to_yaml_obj(
            contents,
            namespace,
            base_dir,
            module_name,
            CommentedMap,
            safe_mode,
            # if not safe_mode then __import__ is used, which updates sys.modules
            import_resolver.manifest.modules if safe_mode else sys.modules,
            write_policy,
            import_resolver,
            dependencies,
        )
        if check_safe_mode:
            with import_resolver.in_safe_mode():
                safe_mode_error = tosca.loader.safe_mode_error(
                    contents,
                    path,
                    base_dir,
                    module_name,
                    import_resolver.manifest.modules,
                    import_resolver,
                )
    if safe_mode_error:
        logger.warning("The GUI can't load %s", safe_mode_error)
    reads = [] if safe_mode else reads_of([path, *dependencies])
    if reads:
        _warn_about_reads(reads)
        import_resolver.manifest.disable_cache(yaml_path)
    # the dependencies file isn't written if the conversion isn't saved
    cache_mtimes = import_resolver.manifest.cache_mtimes
    for dependency in dependencies:
        if os.path.isfile(dependency):
            cache_mtimes.setdefault(dependency, os.path.getmtime(dependency))
    if write_policy.can_overwrite(path, yaml_path):
        _write_yaml(write_policy, yaml_src, path, yaml_path, module_name, safe_mode)
        source = os.path.realpath(path)
        recorded = [d for d in dependencies if d != source]
        _write_dependencies(
            yaml_path,
            recorded,
            _source_repositories(import_resolver, recorded),
            bool(reads),
        )
    logger.verbose("Saving imported python module as YAML at %s", yaml_path)
    if os.getenv("UNFURL_TEST_PRINT_YAML_SRC"):
        output = io.StringIO()
        yaml.dump(yaml_src, output)
        logger.debug(
            "converted %s to:\n%s",
            path,
            output.getvalue(),
            extra=dict(truncate=0),
        )
    return yaml_src


def find_template(template: EntitySpec) -> Optional[ToscaType]:
    if isinstance(template, NodeSpec):
        section = "node_templates"
    elif isinstance(template, RelationshipSpec):
        section = "relationship_templates"
    elif isinstance(template, PolicySpec):
        section = "policies"
    elif isinstance(template, GroupSpec):
        section = "groups"
    else:
        return None
    module_name = template.metadata.get("module")
    obj = None
    if module_name:
        obj = global_state._all_templates.get(section, {}).get(
            (module_name, template.name)
        )  # type: ignore
        if not obj:
            try:
                module = _import_template_module(module_name, template)
                # try again, hopefully template was loaded
                obj = global_state._all_templates.get(section, {}).get(
                    (module_name, template.name)
                )  # type: ignore
                if not obj and not getattr(module, "__file__", None):
                    origin = module.__spec__ and module.__spec__.origin
                    _warn_import_failed(
                        module_name,
                        template.base_dir,
                        f"it resolved to a directory, not a file ({origin})",
                    )
            except ImportError as e:
                _warn_import_failed(module_name, template.base_dir, str(e))
    return cast(Optional[ToscaType], obj)


def load_template_module(template: EntitySpec) -> None:
    """Import the module that defined ``template``, unless in safe mode."""
    resolver = template.spec.import_resolver if template.spec else None
    if resolver.get_safe_mode() if resolver else tosca.safe_mode():
        return
    find_template(template)


_warned_import_failed: Set[Tuple[str, str]] = set()


def _warn_import_failed(module_name: str, source_dir: str, reason: str) -> None:
    if (module_name, source_dir) not in _warned_import_failed:
        _warned_import_failed.add((module_name, source_dir))
        logger.warning(
            "Can't load the TOSCA templates defined in module %s (from %s): %s",
            module_name,
            source_dir,
            reason,
        )


def _template_module_root(module_name: str, source_dir: str) -> Optional[str]:
    """The directory that ``service_template`` stood for when ``module_name`` was converted from a file in ``source_dir``."""
    names = module_name.split(".")
    if (
        names[0] != "service_template"
        or len(names) < 2
        or not os.path.isdir(source_dir)
    ):
        return None
    root = Path(source_dir)
    for package in reversed(names[1:-1]):
        if root.name != package:
            return None
        root = root.parent
    origin = root.joinpath(*names[1:])
    if not any(
        origin.with_name(origin.name + ext).is_file() for ext in (".py", ".yaml")
    ):
        return None
    return str(root)


def record_module_root(manifest: "Manifest", module_name: str, root: str) -> None:
    """Record the directory a converted ``service_template.*`` module was named relative to."""
    if module_name.startswith("service_template."):
        manifest.module_roots[module_name] = os.path.abspath(root)


def _import_template_module(module_name: str, template: EntitySpec) -> types.ModuleType:
    """Import the module a template was defined in, finding ``service_template.*`` modules where they were converted."""
    resolver = template.spec.import_resolver if template.spec else None
    manifest = resolver and resolver.manifest
    # the file that set the template's module isn't always where the template came from
    root = (manifest and manifest.module_roots.get(module_name)) or (
        _template_module_root(module_name, template.base_dir)
    )
    with _template_resolver_scope(resolver):
        if root is None:
            return import_module(module_name)
        with tosca.loader.service_template_root(root):
            return import_module(module_name)


def _template_resolver_scope(
    resolver: Optional["ImportResolver"],
) -> ContextManager[None]:
    """Scope ``resolver`` with its manifest's project base path, unless it's already current."""
    manifest = resolver and resolver.manifest
    if not resolver or not manifest or tosca.loader.current_resolver() is resolver:
        return contextlib.nullcontext()
    return tosca.loader.using_resolver(resolver, manifest.project_base_path)


def _import_context_module(module_name: str, ctx: RefContext) -> types.ModuleType:
    """Import ``module_name`` as the template of the instance being evaluated would."""
    template = getattr(ctx.currentResource, "template", None)
    if isinstance(template, EntitySpec):
        return _import_template_module(module_name, template)
    return import_module(module_name)


def proxy_instance(
    instance: EntityInstance, cls: Optional[Type[ToscaType]], context: RefContext
):
    cached = instance.proxy._context if instance.proxy else None
    # another task's proxy would evaluate in that task, even with equal vars
    if cached and cached.vars == context.vars and cached.task is context.task:
        # XXX better comparison of contexts
        return instance.proxy
    if instance.parent and isinstance(instance, (ArtifactInstance, CapabilityInstance)):
        obj = None
        owner = find_template(instance.parent.template)
        if owner:
            if cls and issubclass(cls, Node):  # class is the owner node
                # this happens when references to the owner's methods are parsed to computed eval expressions in yaml
                return proxy_instance(instance.parent, owner.__class__, context)
            field_type = ToscaFieldType(
                instance.parentRelation[1:]
            )  # strip leading '_'
            field = owner.get_field_from_tosca_name(instance.template.name, field_type)
            if field:
                obj = getattr(owner, field.name)
    else:
        obj = find_template(instance.template)
    if obj:
        found_cls: Optional[Type[ToscaType]] = obj.__class__
    else:
        # if target is subtype of cls, use the subtype
        found_cls = cast(
            Optional[Type[ToscaType]],
            ToscaType._all__types.get(instance.template.type, cls),
        )
        if not found_cls:
            return None
        # the instance was defined in yaml so has no python obj, create one now
        # since we proxy to the instance, we don't need to worry about setting its fields
        previous_required = global_state._enforce_required_fields
        previous_mode = global_state.mode
        previous_skip = global_state._skip_template_init
        try:
            global_state._enforce_required_fields = False
            global_state.mode = "parse"
            # it's created with its name alone: a _template_init that reads its fields
            # would fail, and what it creates would never be used
            global_state._skip_template_init = True
            metadata = instance.template.toscaEntityTemplate.entity_tpl.get("metadata")
            module_name = metadata and metadata.get("module")
            if (
                cls or module_name
            ):  # don't force creation if cls was None and template wasn't dsl defined
                obj = found_cls(instance.template.name)  # type:ignore
            if module_name and obj:
                obj.register_template(module_name, instance.template.name)
        except Exception as e:
            logger.error(
                "failed to create TOSCA DSL object for proxy %s",
                instance.template.name,
                # exc_info=e,
                stack_info=True,
            )
            return None
        finally:
            global_state._enforce_required_fields = previous_required
            global_state.mode = previous_mode
            global_state._skip_template_init = previous_skip

    if not cls and not obj:
        return None
    proxy = get_proxy_class(found_cls)(instance, obj, context)
    instance.proxy = proxy
    return proxy


class _SpecFields(NamedTuple):
    """The fields of a task's configSpec that running its operation changes."""

    inputs: Dict[str, Any]
    artifact: Optional[ArtifactSpec]
    className: str
    arguments: Optional[List[str]]


class DslMethodConfigurator(Configurator):
    def __init__(self, cls: Type[ToscaType], func: Callable, action: str):
        self.cls = cls
        self.func = func
        self._returned_func: Optional[Callable] = None  # run() invokes it
        self.action = action
        self.configurator: Optional[Configurator] = None
        self._generator: Optional[Generator] = None
        self._executed = False  # the operation was invoked
        self._spec_before: Optional[_SpecFields] = None

    def _execute_artifact(self, task: TaskView):
        assert task._artifact
        artifact = proxy_instance(
            task._artifact, self.cls, task._artifact.attributes.context
        )
        assert artifact
        assert issubclass(self.cls, ArtifactEntity)
        sig = inspect.signature(self.cls.execute)
        args = []
        kwargs = {}
        arguments = task.inputs["arguments"]
        for name, parameter in sig.parameters.items():
            if name == "self":
                continue
            if (
                parameter.annotation is not inspect.Parameter.empty
                and (param_cls := self.cls._resolve_class(parameter.annotation))
                and isinstance(param_cls, type)
                and issubclass(param_cls, ToscaInputs)
            ):  # execute() can have ToscaInputs parameters
                ctor_args = {}
                for field in param_cls.get_input_fields():
                    if field.name in arguments:
                        ctor_args[field.name] = arguments[field.name]
                ti_input = param_cls(**ctor_args)
                if parameter.kind == inspect.Parameter.POSITIONAL_ONLY:
                    args.append(ti_input)
                else:
                    kwargs[name] = ti_input
            elif name in arguments:
                if parameter.kind == inspect.Parameter.POSITIONAL_ONLY:
                    args.append(arguments[name])
                else:
                    kwargs[name] = arguments[name]
        # updates the artifact and sets inputs
        # XXX: handle return value, in particular a callable
        artifact._invoke(self.cls.execute, *args, **kwargs)
        self._set_artifact(task, getattr(artifact, "_inputs", None), task._artifact)
        assert self.configurator

    def _execute_operation(self, task: TaskView) -> None:
        if self._executed:
            return
        self._executed = True
        spec = task.configSpec
        if self._spec_before is None:
            self._spec_before = _SpecFields(
                spec.inputs, spec.artifact, spec.className, spec.arguments
            )
            # the operation adds to these, which can be its template's own
            spec.inputs = copy_map(spec.inputs)
        if self.action == "execute":  # execute the implementation artifact
            self._execute_artifact(task)
        if self.action == "render" or self.action == "parse":
            # the operation couldn't be evaluated at yaml generation time, run it now
            obj = proxy_instance(task.target, self.cls, task.inputs.context)
            execute_proxy = _OperationProxy()
            try:
                global_state._operation_proxy = execute_proxy
                # XXX pass task
                result = obj._invoke(self.func)
            finally:
                global_state._operation_proxy = None

            if isinstance(result, Generator):
                self._generator = result
            elif isinstance(result, Configurator):
                self.configurator = result
                # task.inputs get reset after render phase
                # so we need to set configSpec.inputs in order to preserve them for run()
                task.configSpec.inputs.update(result._inputs)
                # regenerate task.inputs:
                task._inputs = None
                task.inputs
            elif callable(result):
                self._returned_func = result  # invoke during run()
            elif execute_proxy._artifact_executed:
                name = execute_proxy.get_artifact_name()
                artifact = task.target.artifacts.get(name)
                if not artifact:
                    raise UnfurlTaskError(
                        task,
                        f"Implementation artifacts set during render must be declared on node template: {execute_proxy._artifact_executed}",
                    )
                self._set_artifact(task, execute_proxy._inputs, artifact)
                assert self.configurator
            elif result is not None:
                raise UnfurlError(
                    f"unsupported configurator type: {type(result)} {result and result._obj} {result and result._cls}"
                )
            if obj and getattr(obj, "_inputs", None):
                task.configSpec.inputs.update(obj.clear_inputs())
                # regenerate task.inputs:
                task._inputs = None
                task.inputs

    def check_digest(self, task: "TaskView", changeset) -> bool:
        self._execute_operation(task)
        if self.configurator:
            return self.configurator.check_digest(task, changeset)
        else:
            return super().check_digest(task, changeset)

    def _discard(self, task: TaskView) -> None:
        """Undo running the operation, so the next render runs it again."""
        if not self._executed:
            return
        self.configurator = None
        self._returned_func = None
        assert self._spec_before
        spec = task.configSpec
        spec.inputs = copy_map(self._spec_before.inputs)
        spec.artifact = self._spec_before.artifact
        spec.className = self._spec_before.className
        spec.arguments = self._spec_before.arguments
        task._inputs = None
        task._execute_op = None
        generator, self._generator = self._generator, None
        self._executed = False
        if generator:
            generator.close()

    def render(self, task: TaskView) -> Any:
        self._execute_operation(task)
        if self._generator:
            # render the yielded configurator
            result = self._generator.send(None)
            assert isinstance(
                result, Configurator
            ), "Only yielding configurators is currently support"
            return result
        elif self.configurator:
            return self.configurator.render(task)
        return super().render(task)

    def _set_artifact(self, task: TaskView, _inputs, artifact):
        task.configSpec.artifact = artifact.template
        task.configSpec.className = artifact.attributes.get("className")
        if _inputs:
            task.configSpec.inputs.update(_inputs)
            task.configSpec.arguments = list(_inputs)
        self.configurator = task.configSpec.create(
            task.job.manifest.module_roots if task.job else None
        )
        # regenerate task.inputs
        task._inputs = None
        task.inputs

    def _is_generator(self) -> bool:
        # Note: this needs to called after configurator is set in render()
        if self._generator:
            return True
        if self.configurator:
            return self.configurator._is_generator()
        return inspect.isgeneratorfunction(self._returned_func or self.func)

    def run(
        self, task: "TaskView"
    ) -> Union[Generator, ConfiguratorResult, "Status", bool, ToscaOutputs]:
        # XXX
        # if self._generator:
        #     # XXX render in render() with subtask, assign subtask to yield'd TaskRequest
        #     subtask = yield task.create_sub_task(task.configSpec)
        #     assert subtask
        #     outputs = self._generator.send(subtask.outputs)
        #     yield task.done(outputs=outputs)
        #     return
        # XXX live artifact.execute() should return a configurator with _inputs set
        if task.dry_run and not self.can_dry_run(task):
            # can_dry_run() said yes before render ran the operation
            task.logger.warning("Simulating task: it doesn't support dry run.")
            return task.done(True, modified=task.configSpec.operation != "check")
        if self.configurator:
            return self.configurator.run(task)
        if issubclass(self.cls, ArtifactEntity):
            # self.func is method on the implementation artifact
            assert task._artifact
            obj = proxy_instance(
                task._artifact, self.cls, task._artifact.attributes.context
            )
        else:
            obj = proxy_instance(task.target, self.cls, task.inputs.context)
        return obj._invoke(self._returned_func or self.func, task)

    def can_dry_run(self, task: "TaskView") -> bool:
        if self.configurator:
            return self.configurator.can_dry_run(task)
        func = self._returned_func or self.func
        if (
            not self._executed
            and self.action in ("render", "parse", "execute")
            and not hasattr(func, "can_dry_run")
        ):
            # render runs the operation, then run() asks what it returned
            return True
        can_dry_run = getattr(func, "can_dry_run", False)
        if callable(can_dry_run):
            return can_dry_run(task)  # type: ignore
        return can_dry_run


def eval_computed(arg, ctx: RefContext):
    """
    eval:
       computed: mod:class.computed_property

    or

    eval:
      computed: mod:func
    """
    if isinstance(arg, list):
        arg, args = arg[0], arg[1:]
    else:
        args = []
    if len(ctx.kw) > 1:
        kw = {k: v for k, v in ctx.kw.items() if k != "computed"}
    else:
        kw = {}
    parts = arg.split(":")
    method = ""
    if len(parts) == 3:
        module_name, qualname, method = parts
    else:
        module_name, qualname = parts
    module = _import_context_module(module_name, ctx)
    names = qualname.split(".")
    attr_name = names.pop(0)
    cls = getattr(module, attr_name)
    if names:
        while names:
            func = getattr(cls, names.pop(0))
            if names:
                cls = func
        proxy = proxy_instance(cast(EntityInstance, ctx.currentResource), cls, ctx)
        return proxy._invoke(func, *args, **kw)
    elif method == "method":
        proxy = proxy_instance(cast(EntityInstance, ctx.currentResource), None, ctx)
        return proxy._invoke(cls, *args, **kw)
    else:
        return cls(*args, **kw)


set_eval_func("computed", eval_computed)


def eval_validate(arg, ctx: RefContext):
    """
    eval:
       validate: mod:class.method

    or

    eval:
       computed: mod:func
    """
    module_name, sep, qualname = arg.partition(":")
    module = _import_context_module(module_name, ctx)
    cls_name, sep, func_name = qualname.rpartition(".")
    if cls_name:
        cls = getattr(module, cls_name)
        func = getattr(cls, func_name)
        proxy = proxy_instance(cast(EntityInstance, ctx.currentResource), cls, ctx)
        return proxy._invoke(func, ctx.vars["value"])
    else:
        return getattr(module, func_name)(ctx.vars["value"])


set_eval_func("validate", eval_validate)


def _is_saved_as(simple_type: type, value: Any) -> bool:
    """Whether YAML represents ``simple_type`` with a value of a more basic type, like this one."""
    if issubclass(simple_type, str):
        return isinstance(value, str)
    if issubclass(simple_type, float):
        return isinstance(value, int) and not isinstance(value, bool)
    if issubclass(simple_type, tuple):
        return isinstance(value, MutableSequence)
    return False


def _to_yaml_value(val: Any) -> Any:
    if isinstance(val, tosca.ToscaObject):
        return val.to_yaml(tosca.yaml_cls)
    if isinstance(val, tuple):
        return list(val)
    return val


def _record_read(values: object, key: Any) -> None:
    """Record a rendering template's read of ``values[key]`` on that template's tracker."""
    if not isinstance(values, Results):
        return
    # a cached proxy's values can be from an earlier render, with that render's tracker
    ctx = global_state.context
    if isinstance(ctx, RefContext) and ctx.referenced.rendering:
        tracker = ctx.referenced
    elif values.context.referenced.rendering:
        tracker = values.context.referenced
    else:
        return
    item = values._attributes[key]
    if not isinstance(item, Result):
        # not read yet, so record the map rather than miss the read
        tracker.add_result_reference(None, Result(values))
    elif not isinstance(item.resolved, Results):  # a map or list records its own items
        tracker.add_result_reference(str(key), item)


class ProxyCollection(CollectionProxy):
    """
    For proxying lists and maps set on a ToscaType template to a value usable by the runtime.
    It will create proxies of Tosca datatypes on demand.
    """

    def __init__(self, collection, type_info: tosca.TypeInfo):
        self._values = collection
        self._type_info = type_info
        self._cache: Dict[str, Any] = {}

    def __getitem__(self, key):
        if key in self._cache:
            return self._cache[key]
        val = self._values[key]
        _record_read(self._values, key)
        prop_type = self._type_info.type
        if issubclass(prop_type, tosca.DataEntity):
            proxy = get_proxy_class(prop_type, DataTypeProxyBase)(val)
            self._cache[key] = proxy
            return proxy
        return val

    def __setitem__(self, key, val):
        # unwrap proxied datatypes
        if isinstance(val, (DataTypeProxyBase, ProxyCollection)):
            self._cache[key] = val
            val = val._values
        else:
            val = _to_yaml_value(val)
            self._cache.pop(key, None)
        self._values[key] = val

    def __delitem__(self, key):
        del self._values[key]
        self._cache.pop(key, None)

    def __len__(self):
        return len(self._values)

    def __getattr__(self, name):
        return getattr(self._values, name)


class ProxyMap(ProxyCollection, MutableMapping):
    def __iter__(self):
        return iter(self._values)


class ProxyList(ProxyCollection, MutableSequence):
    def insert(self, index, val):
        # unwrap proxied datatypes
        if isinstance(val, (DataTypeProxyBase, ProxyCollection)):
            val = val._values
        else:
            val = _to_yaml_value(val)
        self._values.insert(index, val)


def _proxy_prop(
    type_info: tosca.TypeInfo,
    value: Any,
    obj: Optional[ToscaType] = None,
    name: Optional[str] = None,
) -> Any:
    # converts a value set on an instance to one usable when globalstate.mode == "runtime"
    if value is None:
        return value
    prop_type = type_info.type
    # the "or ..." expressions handle union types
    if type_info.collection is dict or (
        dict in type_info.types and isinstance(value, MutableMapping)
    ):
        return ProxyMap(value, type_info)
    elif type_info.collection is list or (
        list in type_info.types and isinstance(value, MutableSequence)
    ):
        return ProxyList(value, type_info)
    elif issubclass(prop_type, tosca.DataEntity):
        if isinstance(value, MutableMapping):
            return get_proxy_class(prop_type, DataTypeProxyBase)(value, obj)
        elif isinstance(value, (type(None), prop_type)):
            return value
        else:
            raise TypeError(
                f"can't convert value to {prop_type}: {value}"
                + (f" for property {name}" if name else "")
            )
    elif not type_info.instance_check(value):
        for simple_type in type_info.simple_types:
            if _is_saved_as(simple_type, value):
                return value if isinstance(value, sensitive) else simple_type(value)
        raise TypeError(
            f"value of type {type(value)} is not type {prop_type}: {value}"
            + (f" for property {name}" if name else "")
        )
    return value


def _proxy_eval_result(
    value: Any, _context, Expected: Union[None, type, tosca.TypeInfo] = None
) -> Any:
    # convert a value obtained from an eval expression to one usable when globalstate.mode == "runtime"
    if isinstance(value, EntityInstance):
        if not Expected:
            ExpectedToscaType = tosca.ToscaType
        elif isinstance(Expected, tosca.TypeInfo):
            ExpectedToscaType = cast(Type[ToscaType], Expected.type)
        elif issubclass(Expected, tosca.ToscaType):
            ExpectedToscaType = Expected
        else:
            raise TypeError(f"expected value to be of type {Expected}")
        return proxy_instance(value, ExpectedToscaType, _context)
    elif Expected:
        if not isinstance(Expected, tosca.TypeInfo):
            Expected = tosca.pytype_to_tosca_type(Expected)
        return _proxy_prop(Expected, value)
    else:
        return value


PT = TypeVar("PT", bound="ToscaType")
_PT = TypeVar("_PT", bound="ToscaType")

T = TypeVar("T")


class Cache:
    def __init__(self, ctx: RefContext) -> None:
        self.context = ctx
        self._cache: Dict[str, ResultsItem] = {}

    def __getitem__(self, key) -> Any:
        item = self._cache[key]
        if item.last_computed < self.context.referenced.change_count:
            raise KeyError(key)
        return item.resolved

    def __setitem__(self, key, value):
        self._cache[key] = ResultsItem(value, seen=self.context.referenced.change_count)


class InstanceProxyBase(InstanceProxy, Generic[PT]):
    """
    Stand-in for a ToscaType template during runtime that proxy values from the instance.
    """

    _cls: Type[PT]
    _obj: Optional[PT]

    def __init__(
        self, instance: EntityInstance, obj: Optional[PT], context: RefContext
    ):
        self._instance = instance
        # templates can have attributes assigned directly to it so see if we have the template
        self._obj = obj
        self._context = context.copy(instance)
        self._cache = Cache(self._context)
        # when calling into python code context won't have the basedir for the location of the code
        # (since its not imported as yaml). So set it now.
        if self._cls.__module__ in sys.modules:
            path = getattr(sys.modules[self._cls.__module__], "__file__", __file__)
            if path:
                self._context.base_dir = os.path.dirname(path)

    def __eq__(self, other):
        if self is other:
            return True
        if isinstance(other, InstanceProxyBase):
            if self._instance:
                return self._instance == other._instance
            elif self._obj and not other._instance:
                return self._obj == other._obj
        elif self._obj is other:
            return True
        return False

    def _get_field(self, name):
        if self._obj:
            return self._obj.get_instance_field(name)
        else:
            return self._cls.__dataclass_fields__.get(name)

    def _invoke(self, func, *args, **kwargs):
        saved_context = global_state.context
        global_state.context = self._context.copy(self._instance)
        try:
            return func(self, *args, **kwargs)
        finally:
            global_state.context = saved_context

    def __str__(self):
        if self._obj:
            return str(self._obj)
        else:
            return self._cls.__str__(self)  # type: ignore

    def find_required_by(
        self,
        requirement: Union[str, FieldProjection],
        Expected: Optional[Type[tosca.Node]] = None,
    ) -> tosca.Node:
        """
        Runtime version of Node (and RelationshipType)'s find_required_by, executes the eval expression returned by that method.
        """
        ref = cast(Type[tosca.Node], self._obj or self._cls).find_required_by(
            requirement, Expected
        )
        assert isinstance(ref, EvalData)  # actually it will be a EvalData
        expected = Expected or tosca.nodes.Root
        return self._execute_resolve_one(ref, expected)

    def _find_template(
        self, axis: str, Expected: Optional[Type[_PT]] = None
    ) -> Optional[_PT]:
        ref = (self._obj or self._cls)._find_template(axis, Expected)
        assert isinstance(ref, EvalData)  # actually it will be a EvalData
        expected = Expected or tosca.nodes.Root
        return self._execute_resolve_one(ref, expected)

    def _execute_resolve_one(
        self,
        ref: EvalData,
        Expected: Union[None, type, tosca.TypeInfo] = None,
    ) -> Any:
        """
        Runtime version of Node (and RelationshipType)'s find_required_by, executes the eval expression returned by that method.
        """
        result = _map_value(ref.expr, self._context)
        if Expected and not isinstance(Expected, tosca.TypeInfo):
            Expected = tosca.pytype_to_tosca_type(Expected)
        if result is None:
            if Expected and not cast(tosca.TypeInfo, Expected).optional:
                raise UnfurlError(f"No results found for {ref.expr}")
            return result
        if isinstance(result, MutableMapping):
            if Expected and not cast(tosca.TypeInfo, Expected).is_sequence():
                # if item is not expected to be a list then the expression unexpectedly returned more than one match
                # emulate eval expression's matchfirst (?) semantics
                result = result[0]
        return _proxy_eval_result(result, self._context, Expected)

    def _search(self, prop_ref: T, search_func: Callable) -> T:
        field, prop_name = _get_field_from_prop_ref(prop_ref)
        if not field:
            field = self._get_field(prop_name)
        ref = search_func(
            field or prop_name,
            cls_or_obj=cast(Type[tosca.Node], self._obj or self._cls),
        )
        if field:
            _type = field.get_type_info_checked()
        else:
            _type = None
        if _type and _type.is_sequence():
            return cast(
                T,
                self._execute_resolve_all(cast(EvalData, ref), _type.type),
            )
        else:
            return cast(T, self._execute_resolve_one(cast(EvalData, ref), _type))

    def find_configured_by(
        self,
        prop_ref: T,
    ) -> T:
        return self._search(prop_ref, tosca.find_configured_by)

    def find_hosted_on(
        self,
        prop_ref: T,
    ) -> T:
        return self._search(prop_ref, tosca.find_hosted_on)

    def from_owner(
        self,
        prop_ref: T,
    ) -> T:
        return self._search(prop_ref, tosca.from_owner)

    def find_all_required_by(
        self,
        requirement: Union[str, FieldProjection],
        Expected: Optional[Type[tosca.Node]] = None,
    ) -> List[tosca.Node]:
        """
        Runtime version of Node (and RelationshipType)'s find_all_required_by, executes the eval expression returned by that method.
        """
        ref = cast(Type[tosca.Node], self._obj or self._cls).find_required_by(
            requirement, Expected
        )
        return self._execute_resolve_all(
            cast(EvalData, ref), Expected or tosca.nodes.Root
        )

    def _execute_resolve_all(
        self,
        ref: EvalData,
        Expected: Union[None, type, tosca.TypeInfo],
    ) -> List[Any]:
        result = Ref(cast(Union[str, dict], ref.expr)).resolve(self._context)
        return [_proxy_eval_result(item, self._context, Expected) for item in result]

    if not TYPE_CHECKING:

        def __getattr__(self, name):
            return self._getattr(name)

    def _proxy_requirement(
        self, field: _Tosca_Field, type_info: TypeInfo, rel: RelationshipInstance
    ) -> Optional["InstanceProxyBase"]:
        # choose the right type to proxy from the field.type (if union)
        req_spec = cast(RelationshipSpec, rel.template).requirement
        has_relationship_template = req_spec and req_spec.has_relationship_template()
        instance: Optional[EntityInstance] = None
        reltype = None
        captype = None
        nodetype = None
        for t in type_info.types:
            if issubclass(t, tosca.Relationship):
                reltype = t
            elif issubclass(t, tosca.CapabilityEntity):
                captype = t
            elif issubclass(t, tosca.Node):
                nodetype = t
        if has_relationship_template and reltype:
            instance = rel
            cls = reltype
        elif captype:
            instance = rel.capability
            cls = captype
        else:
            instance = rel.target
            cls = nodetype
        if instance:
            return proxy_instance(instance, cls, self._context)
        return None

    def _proxy_requirements(
        self, field: _Tosca_Field, rels: List[RelationshipInstance]
    ):
        type_info = field.get_type_info()
        proxies = list(
            filter(
                None, [self._proxy_requirement(field, type_info, rel) for rel in rels]
            )
        )
        if len(proxies) <= 1 and not type_info.collection:
            val = proxies[0] if proxies else None
        else:
            val = proxies  # type: ignore
        self._cache[field.name] = val
        return val

    def __setattr__(self, name, val):
        #  you shouldn't be able to modify the dsl at this point (there probably isn't even an object to modify)
        #  so only modify the instance
        if name in ("_instance", "_obj", "_cache", "_context"):
            object.__setattr__(self, name, val)
            return
        field = self._get_field(name)
        if isinstance(val, (DataTypeProxyBase, ProxyCollection)):
            val = val._values
        else:
            val = _to_yaml_value(val)
        attr_name = field.tosca_name if isinstance(field, _Tosca_Field) else name
        self._instance.attributes[attr_name] = val

    # XXX
    # def __delattr__(self, __name: str) -> None:
    #     return None

    def _getattr(self, name):
        # if the attribute refers to a instance field, return the value from the instance
        # otherwise try to get the value from the obj, if set, or from the cls
        # note that when accessing viva instance.attributes, any evaluation of expressions
        # will be done via the yaml generated from python using the instance's attribute manager context.
        field = self._get_field(name)
        try:
            val = self._cache[name]
        except KeyError:
            pass
        else:
            if isinstance(field, _Tosca_Field) and field.tosca_field_type in (
                ToscaFieldType.property,
                ToscaFieldType.attribute,
            ):
                attributes = self._instance.attributes
                if (
                    attributes.context.referenced.rendering
                    and field.tosca_name in attributes
                ):
                    # record the read for the template, on the current attribute manager's tracker
                    attributes._getresult(field.tosca_name)
            return val
        if not field or not isinstance(field, _Tosca_Field):
            if name in ["_name", "_metadata", "_directives"]:
                # XXX other special attributes
                return getattr(self._instance.template, name[1:])
                # elif if name[0] == "_": not self._obj
                # return getattr(self.instance, name.lstrip("_")) or getattr(
                #     self.instance.template.type_definition, name.lstrip("_")
                # )
            elif hasattr(self._obj or self._cls, name):
                return super()._getattr(name)
            elif name in self._instance.attributes:  # untyped properties
                return self._instance.attributes[name]
        else:
            if field.tosca_field_type in (
                ToscaFieldType.property,
                ToscaFieldType.attribute,
            ):
                # self._context._trace=2
                # self._instance.attributes.context._trace=2
                type_info = field.get_type_info()
                if (
                    type_info.optional
                    and field.tosca_name not in self._instance.attributes
                ):
                    val = None  # don't raise KeyError if the property isn't required
                else:
                    val = _proxy_prop(
                        type_info,
                        self._instance.attributes[field.tosca_name],
                        getattr(self._obj, name) if self._obj else None,
                        name,
                    )
                self._cache[name] = val
                return val
            elif field.tosca_field_type == ToscaFieldType.requirement:
                instance = cast(NodeInstance, self._instance)
                # the instance of a named relationship template that targets a node is named after the template
                templates = {
                    id(req.relationship)
                    for req in instance.template.requirements
                    if req.name == field.tosca_name
                }
                rels = [
                    rel
                    for rel in instance.requirements
                    if rel.name == field.tosca_name or id(rel.template) in templates
                ]
                return self._proxy_requirements(field, rels)
            elif field.tosca_field_type == ToscaFieldType.artifact:
                artifact = cast(NodeInstance, self._instance).artifacts.get(
                    field.tosca_name
                )
                if artifact:
                    proxy = proxy_instance(
                        artifact, field.get_type_info().type, self._context
                    )
                    self._cache[field.name] = proxy
                    return proxy
                return None
            elif field.tosca_field_type == ToscaFieldType.capability:
                type_info = field.get_type_info()
                capabilities = cast(NodeInstance, self._instance).get_capabilities(
                    field.tosca_name
                )
                proxies = [
                    proxy_instance(cap, type_info.type, self._context)
                    for cap in capabilities
                ]
                if len(proxies) <= 1 and not type_info.collection:
                    proxies = proxies[0] if proxies else None  # type: ignore
                self._cache[field.name] = proxies
                return proxies
            elif name in self._cls._builtin_fields:
                assert field
                val = _proxy_prop(
                    _Tosca_Field.find_type_info(self._cls, field.type),
                    self._instance.attributes[name],
                    getattr(self._obj, name) if self._obj else None,
                    name,
                )
                self._cache[name] = val
                return val
        raise AttributeError(name)


_proxies: Dict[type, type] = {}


def get_proxy_class(cls, base: type = InstanceProxyBase):
    # we need to create a real subclass for issubclass() to work
    # (InstanceProxyBase[_cls] returns typing._GenericAlias, not a real subclass)
    if cls not in _proxies:

        class _P(base):
            _cls = cls

        _proxies[cls] = _P
        return _P
    return _proxies[cls]


DT = TypeVar("DT", bound="DataEntity")


class DataTypeProxyBase(InstanceProxy, Generic[DT]):
    def __init__(self, values, obj: Optional[DT] = None):
        self._values = values
        self._cache: Dict[str, Any] = {}
        self._obj = obj

    def __str__(self):
        values = self._values
        if isinstance(values, ResultsMap) and values.context.referenced.rendering:
            # a template rendering this reads every value it shows
            values.context.referenced.add_result_reference(None, Result(values))
        return f"<{self._cls.__name__}({values})>"

    if not TYPE_CHECKING:

        def __getattr__(self, name):
            return self._getattr(name)

    def __setattr__(self, name, val):
        if name in ("_values", "_obj", "_cache"):
            object.__setattr__(self, name, val)
            return
        if isinstance(val, (DataTypeProxyBase, ProxyCollection)):
            val = val._values
            self._cache[name] = val
        else:
            self._cache.pop(name, None)
            val = _to_yaml_value(val)
        self._values[name] = val

    def to_yaml(self, dict_cls=dict):
        return dict_cls(self._values)

    def _getattr(self, name):
        if name in self._cache:
            _record_read(self._values, name)
            return self._cache[name]
        field = self._cls.__dataclass_fields__.get(name)
        if isinstance(field, _Tosca_Field):
            if name not in self._values:
                default = field._get_default_value()
                if default is tosca.MISSING:
                    raise AttributeError(name)
                if isinstance(default, tosca.ToscaObject):  # e.g. a dataentity
                    default = default.to_yaml(tosca.yaml_cls)
                if default is None:
                    return None  # storing it would make the whole value look modified
                # store it so that changes made to it are kept
                self._values[name] = default
            proxy = _proxy_prop(field.get_type_info(), self._values[name])
            _record_read(self._values, name)
            self._cache[name] = proxy
            return proxy
        elif hasattr(self._obj or self._cls, name):
            # XXX if val is method, proxy and set context
            return super()._getattr(name)
        elif name in self._values:  # untyped properties
            _record_read(self._values, name)
            return self._values[name]
        raise AttributeError(name)
