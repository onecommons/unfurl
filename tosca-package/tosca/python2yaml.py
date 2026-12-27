# Copyright (c) 2023 Adam Souzis
# SPDX-License-Identifier: MIT
import dataclasses
from contextlib import nullcontext
import inspect
import io
import itertools
import json
from types import ModuleType
import sys
import os.path
import types
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Tuple,
    Type,
    Union,
    Set,
    TextIO,
)
from typing_extensions import Self
import logging
from pathlib import Path
from toscaparser import topology_template

from ._tosca import (
    _TopologyParameter,
    ToscaFieldType,
    ToscaObject,
    to_tosca_value,
    ArtifactEntity,
    _DataclassType,
    _OwnedToscaType,
    _ToscaType,
    ToscaType,
    ToscaInputs,
    ToscaOutputs,
    Relationship,
    Node,
    Group,
    Policy,
    CapabilityType,
    global_state,
    FieldProjection,
    InstanceProxy,
    ValueType,
    _Tosca_Field,
    EvalData,
    Namespace,
    Interface,
)
from .loader import (
    _clear_private_modules,
    _is_shared_class,
    restricted_exec,
    get_module_path,
    get_allowed_modules,
)
from . import PATCH, WritePolicy, Repository, yaml_path_for
from .reads import keep_reads, record_reads
from ._yaml_visitor import YamlVisitor, requirement_node_name

logger = logging.getLogger("tosca")

GLOBAL_ARTIFACTS_TEMPLATE_NAME = "__global_artifacts"


def _is_private_global(name: str) -> bool:
    return name.startswith("_") and name != "__root__"


def _requirement_nodes(node: Node) -> Iterator[Tuple[_Tosca_Field, int, Node]]:
    """Yield (field, index, target) for each node that ``node``'s requirements were set to."""
    for field, value in node.get_instance_field_values().values():
        if field.tosca_field_type != ToscaFieldType.requirement:
            continue
        items = value if isinstance(value, (list, tuple)) else [value]
        for index, target in enumerate(items):
            if isinstance(target, Relationship):
                target = target._target
            if isinstance(target, CapabilityType):
                target = target._node
            if isinstance(target, Node):
                yield field, index, target


def _requirement_targets(nodes: Iterable[Node]) -> Set[int]:
    """The ids of the nodes that the requirements of ``nodes``, or of the nodes they target, were set to."""
    targets: Set[int] = set()
    pending = list(nodes)
    while pending:
        for _, _, target in _requirement_nodes(pending.pop()):
            if id(target) not in targets:
                targets.add(id(target))
                pending.append(target)
    return targets


class PythonToYaml(YamlVisitor):
    def __init__(
        self,
        namespace: dict,
        yaml_cls=dict,
        docstrings=None,
        safe_mode=False,
        modules=None,
        write_policy=WritePolicy.never,
        import_resolver=None,
        save_imports=True,
    ):
        self.globals = namespace
        # use dict because python sets don't preserve insertion order
        self.imports: Dict[Tuple[str, Path], bool] = {}
        # the source files of the modules imported for their TOSCA types: what the
        # converted YAML depends on, including templates their classes created
        self.dependencies: Dict[str, bool] = {}
        self.repos: Dict[str, Path] = {}
        self.yaml_cls = yaml_cls
        self.topology_templates = [yaml_cls()]
        self.sections: Dict[str, Any] = yaml_cls(
            tosca_definitions_version="tosca_simple_unfurl_1_0_0",
            topology_template=self.topology_templates[0],
        )
        self.docstrings = docstrings or {}
        self.safe_mode = safe_mode
        if modules is None:
            self.modules = {} if safe_mode else sys.modules
        else:
            self.modules = modules
        self.write_policy = write_policy
        self.save_imports = save_imports
        self.import_resolver = import_resolver
        self.templates: List[ToscaType] = []
        self.current_module = None
        self._global_artifacts: Dict[int, ArtifactEntity] = {}
        # ids of the private globals named after the requirement that targets them
        self._requirement_named: Set[int] = set()

    def find_yaml_import(
        self, module_name: str
    ) -> Tuple[Optional[ModuleType], Optional[Path]]:
        "Find the given Python module and corresponding yaml file path"
        # Python import should already have happened
        module = self.modules.get(module_name)
        if not module:
            return None, None
        path = module.__file__
        assert path
        dirname, filename = os.path.split(path)
        before, sep, remainder = filename.rpartition(".")
        glob = before.replace("_", "?") + ".y*l"
        for p in Path(dirname).glob(glob):
            if p.suffix in [".yaml", ".yml"]:
                return module, p
        converted = yaml_path_for(Path(path))
        if self._is_current_conversion(converted, path):
            return module, converted
        return module, None

    def _is_current_conversion(self, converted: Path, source: str) -> bool:
        """Whether ``converted`` was generated from ``source`` after it and the modules it depends on last changed:
        those its dependencies file records, or else every loaded blueprint module."""
        try:
            with open(converted) as f:
                if not WritePolicy.is_auto_generated(f.read(len("# Generated by "))):
                    return False
        except OSError:
            return False
        recorded = _recorded_sources(converted)
        if recorded is None:
            recorded = _blueprint_sources(self.modules)
        sources = [source, *recorded]
        return all(
            os.path.exists(s) and os.stat(converted).st_mtime_ns > os.stat(s).st_mtime_ns
            for s in sources
        )

    def _set_repository_for_module(
        self, module_name: str, path: Path
    ) -> Tuple[str, Optional[Path]]:
        parts = module_name.split(".")
        if parts[0] == "tosca_repositories":
            root_package = parts[0] + "." + parts[1]
            repo_name = parts[1]
        else:
            root_package = parts[0]
            repo_name = parts[0]
        root_module = self.modules.get(root_package)
        if not root_module:
            return "", None
        root_path = root_module.__file__
        if not root_path:
            root_path = get_module_path(root_module)
            repo_path = Path(root_path)
        else:
            repo_path = Path(root_path).parent
        if repo_name != "unfurl":
            self.repos[repo_name] = repo_path
        try:
            return repo_name, path.relative_to(repo_path)
        except ValueError:
            return repo_name, None

    @staticmethod
    def _add_type(t, types_used):
        for b in t.__mro__:
            if b is ToscaType:
                break
            if not b.__module__.startswith("tosca."):
                types_used.setdefault(b.__module__, {})[b.__name__] = b

    def module2yaml(self, include_types=False) -> dict:
        # module contents will have been set to self.globals
        mode = global_state.mode
        safe_mode = global_state.safe_mode
        try:
            global_state.mode = "yaml"
            global_state.safe_mode = self.safe_mode
            self._namespace2yaml(self.globals)
            if include_types:
                types_used: dict = {}
                for t in self.templates:
                    if t.__class__.__name__ not in self.globals:
                        self._add_type(t.__class__, types_used)
                    for name, field in itertools.chain(
                        t._instance_fields.items(), t.__dataclass_fields__.items()
                    ):
                        if isinstance(field, _Tosca_Field):
                            ti = field.get_type_info_checked()
                            if (
                                ti
                                and isinstance(ti.type, type)
                                and issubclass(ti.type, ToscaType)
                            ):
                                _type = ti.type
                                if _type.__name__ not in self.globals:
                                    self._add_type(_type, types_used)
                for module_name, classes in types_used.items():
                    if module_name == self.globals["__name__"]:
                        self._namespace2yaml(classes)
        finally:
            global_state.mode = mode
            global_state.safe_mode = safe_mode
        self.add_repositories_and_imports()
        self._add_global_artifacts()
        return self.sections

    def add_repositories_and_imports(self) -> None:
        imports = []
        repositories = {}
        for repo, p in self.imports:
            _import = dict(file=str(p))
            if repo and repo != "service_template":
                _import["repository"] = repo
                if repo != "unfurl":
                    if not self.import_resolver:
                        repositories[repo] = dict(url=self.repos[repo].as_uri())
                    else:
                        repository = self.import_resolver.get_repository(repo, None)
                        if repository:
                            repositories[repo] = repository.tpl
                        else:
                            # the repository wasn't found, but don't add it here (this is probably an error)
                            logger.warning(
                                f"Added an import in {repo} but could not find {repo} in {list(self.import_resolver.manifest.repositories)}."
                            )
            imports.append(_import)
        if repositories:
            self.sections.setdefault("repositories", {}).update(repositories)
        if imports:
            self.sections.setdefault("imports", []).extend(imports)

    def add_template(
        self,
        obj: ToscaType,
        name: str,
        referenced: bool,
    ) -> str:
        name = obj._name or name
        assert not name.startswith(PATCH)
        if "__templateref" in obj._metadata:
            return name
        for topology_section in reversed(self.topology_templates):
            assert obj._template_section
            section = topology_section.get(obj._template_section)
            if section and name in section:
                return name
            if not referenced:
                # only do a shallow search unless we're adding because of a requirement reference
                break
        section = self.topology_templates[-1].setdefault(
            obj._template_section, self.yaml_cls()
        )
        assert name
        module_name = self.current_module
        if module_name:
            obj = ToscaType.register_template(obj, module_name, name)
        section[name] = obj  # placeholder to prevent circular references
        section[name] = self.template_yaml(obj)
        if (
            referenced
            and isinstance(obj, Node)
            and (not obj._name or id(obj) in self._requirement_named)
        ):
            # add "dependent" directive to anonymous, inline templates
            directives = section[name].setdefault("directives", [])
            if "dependent" not in directives:
                directives.append("dependent")
            obj._name = name
        if module_name:
            section[name].setdefault("metadata", {})["module"] = module_name
            if obj.__class__.__module__ != module_name:
                current_module_path = self.globals.get("__file__")
                self._import_module(current_module_path, obj.__class__.__module__)
        self.templates.append(obj)
        return name

    def set_requirement_value(
        self, req: dict, field: _Tosca_Field, value, default_node_name: str
    ):
        node = None
        if value is None:
            req["node"] = None  # explicitly set empty
        elif isinstance(value, Node):
            node = value
        elif isinstance(value, CapabilityType):
            if value._local_name:
                node = value._node
                req["capability"] = value._local_name
            else:
                req["capability"] = value.tosca_type_name()
        elif isinstance(value, Relationship):
            if value._name:  # named, not inline
                rel: Union[str, dict] = self.add_template(value, "", True)
            else:  # inline
                rel = self.template_yaml(value)
            req["relationship"] = rel
            if isinstance(value._target, Node):
                node = value._target
            elif isinstance(value._target, CapabilityType):  # type: ignore  # XXX
                node = value._target._node
                req["capability"] = value._target._local_name
        elif isinstance(value, EvalData):
            node_filter = req["node_filter"] = {}
            field._set_node_filter_constraint(node_filter, value)
        else:
            raise TypeError(
                f'Invalid value for requirement: "{value}" ({type(value)}) on {field.name}"'
            )
        if node:
            node_name = self.add_template(node, default_node_name, True)
            req["node"] = node_name
            if len(req) == 1:
                return node_name
        return None

    def _imported_module2yaml(self, module: ModuleType) -> Path:
        path = Path(get_module_path(module))
        yaml_path = yaml_path_for(path)
        if not self.save_imports:
            return yaml_path
        if module.__name__.startswith("unfurl"):
            logger.debug(
                "skipping saving imported python module as YAML: "
                "not converting built-in module: %s",
                module.__name__,
            )
            return yaml_path
        if not self.write_policy.can_overwrite(str(path), str(yaml_path)):
            logger.info(
                "skipping saving imported python module as YAML %s: %s",
                yaml_path,
                self.write_policy.deny_message(),
            )
            return yaml_path

        # skip leading / and parts corresponding to the module name
        base_dir = "/".join(path.parts[1 : -len(module.__name__.split("."))])
        with open(path) as sf:
            src = sf.read()
        namespace: dict = dict(__file__=str(path))
        # this runs the module again, but not the calls that others made to its functions
        with keep_reads(str(path)):
            yaml_dict = python_src_to_yaml_obj(
                src,
                namespace,
                base_dir,
                module.__name__,
                self.yaml_cls,
                self.safe_mode,
                self.modules,
                self.write_policy,
                self.import_resolver,
            )
        _write_yaml(
            self.write_policy,
            yaml_dict,
            str(path),
            str(yaml_path),
            module.__name__,
            self.safe_mode,
        )
        logger.info("saving imported python module as YAML at %s", yaml_path)
        return yaml_path

    def add_alias(self, name, type_obj: Type[ToscaType]):
        return {
            name: {
                "derived_from": type_obj.tosca_type_name(),
                "metadata": {"alias": True},
            }
        }

    def _set_globals(self, cls: Type[ToscaObject]) -> None:
        # every conversion in the process uses a shared class
        if not _is_shared_class(cls):
            cls._globals = self.globals

    def _type2yaml(self, name: str, obj: Type[ToscaType], seen) -> None:
        section = obj._type_section
        if id(obj) in seen:
            if name != "__root__" and section != "topology_template":
                # name is a alias referenced, treat as subtype in TOSCA
                as_yaml = self.add_alias(name, obj)
            else:
                return
        else:
            seen.add(id(obj))
            self._set_globals(obj)
            _docstrings = self.docstrings.get(name)
            if isinstance(_docstrings, dict):
                obj._docstrings = _docstrings  # type: ignore
            as_yaml = self.type_yaml(obj)
        if as_yaml:
            self.sections.setdefault(section, self.yaml_cls()).update(as_yaml)

    def _namespace2yaml(self, namespace):
        current_module = self.current_module = self.globals.get(
            "__name__", "builtins"
        )  # exec() adds to builtins
        module_path = self.globals.get("__file__")
        description = self.globals.get("__doc__")
        if description and description.strip():
            self.sections["description"] = description.strip()
        topology_sections = self.topology_templates[-1]
        if not isinstance(namespace, dict):
            names = getattr(namespace, "__all__", None)
            if names is None:
                names = dir(namespace)
            namespace = {name: getattr(namespace, name) for name in names}

        seen: Set[int] = set()
        private_templates: Dict[str, ToscaType] = {}
        for name, obj in namespace.items():
            if isinstance(obj, (ModuleType, InstanceProxy)):
                continue
            if (
                isinstance(obj, (Node, Group, Policy, Repository, ArtifactEntity))
                and not obj._name
            ):
                if isinstance(obj, Node) and _is_private_global(name):
                    # e.g. a loop variable: the template keeps the name a requirement gives it
                    private_templates[name] = obj
                else:
                    obj._name = name
            if isinstance(obj, ArtifactEntity):
                self._global_artifacts[id(obj)] = obj
            if isinstance(obj, type) and issubclass(obj, (ToscaInputs, ToscaOutputs)):
                # these aren't written out as types, so _type2yaml won't set this
                # before a node type or an operation uses their fields
                _docstrings = self.docstrings.get(name)
                if isinstance(_docstrings, dict):
                    obj._docstrings = _docstrings
        if private_templates:
            self._name_private_templates(namespace, private_templates)
        for name, obj in namespace.items():
            if isinstance(obj, ModuleType):
                continue
            if isinstance(obj, type) and issubclass(obj, Namespace):
                self.namespace_yaml(obj)
                continue
            if name in ["dsl_definitions", "tosca_metadata"]:
                self.sections[name.lstrip("tosca_")] = obj
                continue
            module_name: str = getattr(obj, "__module__", "")
            if isinstance(obj, _DataclassType) and issubclass(obj, ToscaType):
                # this is a class not an instance
                section = obj._type_section  # type: ignore
                if (
                    module_name
                    and module_name != current_module
                    and section != "topology_template"
                ):
                    self._import_module(module_path, module_name)
                    continue
                self._type2yaml(name, obj, seen)
                if name == "__root__":
                    topology_sections.setdefault(
                        "substitution_mappings", self.yaml_cls()
                    ).update(dict(node_type=obj.tosca_type_name()))
            elif isinstance(obj, ToscaType) and not isinstance(obj, _TopologyParameter):
                # XXX this will render any templates that were imported into this namespace from another module
                # fix by checking if registered? but we still need to copy since we don't know it was modified locally.. so just remove "default" directive from imported template
                # skip embedded templates that are unnamed (e.g. relationship templates), they are included inline where they are referenced
                if (
                    (
                        isinstance(obj, (Node, Group, Policy))
                        or obj._name
                        or getattr(
                            obj, "_default_for", None
                        )  # include default Relationships
                    )
                    and not isinstance(obj, InstanceProxy)
                    and not obj.is_patch
                ):
                    if not obj._template_section:
                        if not isinstance(obj, _OwnedToscaType):
                            logger.warning(
                                "Can't add template '%s', to topology_template, %s isn't a standalone TOSCA type",
                                name,
                                obj._type_section,
                            )
                        continue
                    if id(obj) in self._requirement_named:
                        continue  # the requirement that targets it adds it
                    self._set_globals(obj.__class__)
                    self.add_template(obj, name, False)
                    if name == "__root__":
                        topology_sections.setdefault(
                            "substitution_mappings", self.yaml_cls()
                        ).update(dict(node=obj._name or name))
            else:
                section = getattr(obj, "_template_section", "")
                if section:
                    if (
                        section not in ("repositories", "input_values")
                        and module_name
                        and module_name != current_module
                    ):
                        self._import_module(module_path, module_name)
                        continue
                    if isinstance(obj, type):
                        if issubclass(obj, (ValueType, Interface)):
                            self._set_globals(obj)
                            _docstrings = self.docstrings.get(name)
                            if isinstance(_docstrings, dict):
                                obj._docstrings = _docstrings  # type: ignore
                            as_yaml = self.type_yaml(obj)
                            self.sections.setdefault(section, self.yaml_cls()).update(
                                as_yaml
                            )
                    elif isinstance(obj, ValueType):
                        pass  # a value, which nothing defines in the YAML
                    elif not isinstance(obj, (Repository, _TopologyParameter)):
                        logger.warning(
                            'Not converting "%s" to YAML: only a Repository or topology parameter can add to "%s"',
                            name,
                            section,
                        )
                    else:
                        parent = self.sections
                        if section in topology_template.SECTIONS:
                            parent = topology_sections
                        parent.setdefault(section, self.yaml_cls()).update(
                            obj.to_yaml(self.yaml_cls)
                        )
                        if (
                            isinstance(obj, _TopologyParameter)
                            and obj._type_section == "topology_template"
                        ):
                            self._type2yaml(obj.__class__.__name__, obj.__class__, seen)

    def _name_private_templates(
        self, namespace: dict, private_templates: Dict[str, ToscaType]
    ) -> None:
        """Name the ``_``-prefixed template globals: after the first requirement that targets them, otherwise after the global."""
        owners = [
            obj
            for obj in namespace.values()
            if isinstance(obj, Node)
            and not isinstance(obj, InstanceProxy)
            and not obj.is_patch
        ]
        targets = _requirement_targets(owners)
        for name, obj in private_templates.items():
            if id(obj) not in targets and not obj._name:
                obj._name = name
        unnamed = {id(obj) for obj in private_templates.values() if not obj._name}
        visited: Set[int] = set()
        pending = [owner for owner in reversed(owners) if owner._name]
        while pending:
            owner = pending.pop()
            if id(owner) in visited:
                continue
            visited.add(id(owner))
            children = []
            for field, index, target in _requirement_nodes(owner):
                if id(target) in unnamed and not target._name:
                    target._name = requirement_node_name(owner, field, index)
                    self._requirement_named.add(id(target))
                children.append(target)
            pending.extend(reversed(children))

    def _add_global_artifacts(self) -> None:
        if not self._global_artifacts:
            return
        try:
            import unfurl
        except ImportError:
            return
        obj = unfurl.nodes.LocalRepository(GLOBAL_ARTIFACTS_TEMPLATE_NAME)
        for artifact in self._global_artifacts.values():
            setattr(obj, artifact._name, artifact)
        self.add_template(obj, "", False)

    def _import_module(self, module_path: Optional[str], module_name: str) -> None:
        # note: should only be called for modules with tosca objects we need to convert to yaml
        current_module = self.current_module
        if (
            module_name.startswith("tosca.")
            or module_name == "unfurl.tosca_plugins.tosca_ext"
        ):
            return  # skip built-in modules, we don't need to generate import yaml
        if not module_path:
            logger.warning(
                f"can't import {module_name}: current module {current_module} doesn't have a path"
            )
            return
        # logger.debug(
        #     f"adding import statement to {current_module} in {module_name} at {path}"
        # )
        # this type was imported from another module
        # instead of converting the type, add an import if missing
        module, yaml_path = self.find_yaml_import(module_name)
        if module:
            source = get_module_path(module)
            if source and source.endswith(".py"):
                self.dependencies[os.path.realpath(source)] = True
        if not yaml_path:
            if module:
                #  its a TOSCA object but no yaml file found, convert to yaml now
                yaml_path = self._imported_module2yaml(module)
            else:
                logger.warning(
                    f"Import of {module_name} in {current_module} failed, module wasn't loaded."
                )
                return
        if yaml_path:
            try:
                module_dir = Path(os.path.dirname(module_path))
                if yaml_path.is_absolute():
                    import_path = yaml_path.relative_to(module_dir)
                else:
                    import_path = module_dir / yaml_path
                _key = ("", import_path)
                if (
                    module_name.startswith("tosca_repositories.")
                    and "tosca_repositories" not in yaml_path.parts
                ):
                    # module is a repository but it looks like yaml_path points directly to the symlink dest,
                    # add the repository and prefer the symlink path
                    ns, repo_path = self._set_repository_for_module(
                        module_name, yaml_path
                    )
                    if repo_path:
                        _key = (ns, repo_path)
                if _key not in self.imports:
                    self.imports[_key] = True
                    logger.debug(
                        f'"{current_module}" is importing "{module_name}": located at "{import_path}", relative to "{module_path}"'
                    )
            except ValueError:
                # not a subpath of the current module, add a repository
                ns, repo_path = self._set_repository_for_module(module_name, yaml_path)
                if repo_path:
                    _key = (ns, repo_path)
                    if _key not in self.imports:
                        self.imports[_key] = True
                        logger.debug(
                            f'"{current_module}" is importing "{module_name}" in package "{ns}": located at "{repo_path}""'
                        )
                else:
                    if ns:
                        logger.warning(
                            f"import look up in {current_module} failed, {yaml_path} is not in the subpath of {module_path} for {module_name} in package {ns}",
                        )
                    else:
                        logger.warning(
                            f"import look up in {current_module} failed, can't find {module_name}",
                        )

    def _interfaces_yaml(
        self,
        obj: Optional["ToscaObject"],
        cls: Type["ToscaObject"],
    ) -> Dict[str, dict]:
        # interfaces are inherited
        cls_or_self = obj or cls
        dict_cls = self.yaml_cls
        interfaces = {}
        interface_ops = {}
        direct_bases: List[str] = []
        for c in cls.__mro__:
            if not issubclass(c, ToscaObject) or c._type_section != "interface_types":
                continue  # only include Interface classes
            name = c.tosca_type_name()
            shortname = name.split(".")[-1]
            i_def: Dict[str, Any] = {}
            if shortname not in [
                "Standard",
                "Configure",
                "Install",
            ] or cls_or_self.tosca_type_name().startswith("tosca.interfaces"):
                # built-in interfaces don't need their type declared
                i_def["type"] = name
            if cls_or_self._interface_requirements:
                i_def["requirements"] = cls_or_self._interface_requirements
            default_inputs = getattr(cls_or_self, f"_{shortname}_default_inputs", None)
            if default_inputs:
                i_def["inputs"] = to_tosca_value(default_inputs, dict_cls)
            interfaces[shortname] = i_def
            if c in cls.__bases__:
                direct_bases.append(shortname)
            for methodname in c.__dict__:
                if methodname[0] == "_":
                    continue
                interface_ops[methodname] = i_def
                interface_ops[shortname + "." + methodname] = i_def
        self._find_operations(obj, cls, interface_ops, interfaces)
        # filter out interfaces with no operations declared unless the interface was directly inherited
        return dict_cls(
            (k, v)
            for k, v in interfaces.items()
            if k == "defaults"
            or (v and k in direct_bases)
            or v.get("operations")
            or v.get("inputs")
            or v.get("outputs")
        )

    @staticmethod
    def is_operation(operation) -> bool:
        # exclude Input and Output classes
        return callable(operation) and not isinstance(operation, _DataclassType)

    def _find_operations(
        self,
        obj: Optional["ToscaObject"],
        cls: Type["ToscaObject"],
        interface_ops,
        interfaces,
    ) -> None:
        cls_or_self = obj or cls
        for methodname, operation in cls_or_self.__dict__.copy().items():
            if methodname[0] == "_":
                continue
            if self.is_operation(operation):
                apply_to = getattr(operation, "apply_to", None)
                if apply_to is not None:
                    for name in apply_to:
                        interface = interface_ops.get(name)
                        if interface is not None:
                            # set to null to so they use the default operation
                            interface.setdefault("operations", {})[
                                name.split(".")[-1]
                            ] = None
                    interfaces["defaults"] = self._operation2yaml(obj, cls, operation)
                else:
                    name = (
                        getattr(operation, "operation_name", methodname) or methodname
                    )
                    interface = interface_ops.get(name)
                    if interface is not None:
                        op_def = self._operation2yaml(obj, cls, operation)
                        if (
                            operation.__name__ == "decorator_operation"
                            and cls._docstrings
                        ):  # hack for op = operation() usage
                            description = cls._docstrings.get(methodname)
                            if (
                                description
                                and description.strip()
                                and isinstance(op_def, dict)
                            ):
                                op_def["description"] = description.strip()
                        interface.setdefault("operations", {})[name] = op_def or None

    def _operation2yaml(
        self,
        obj: Optional["ToscaObject"],
        cls: Type["ToscaObject"],
        operation,
    ):
        dict_cls = self.yaml_cls
        if self.safe_mode:
            # safe mode skips adding operation implementation because it executes operations to generate the yaml
            return dict_cls(implementation="safe_mode")
        op_def: Dict[str, Any] = dict_cls()
        outputs = getattr(operation, "outputs", None) or {}
        if (
            operation.__name__ == "decorator_operation"
        ):  # hack for op = operation() usage
            implementation = dict_cls()
        else:
            implementation = self._execute_operation(
                obj, cls, operation, op_def, outputs
            )
            if implementation == "not_implemented":
                return implementation
        if outputs:
            op_def["outputs"] = outputs

        preconditions = getattr(operation, "preconditions", None)
        if preconditions is not None:
            implementation["preconditions"] = preconditions
        for key in ("operation_host", "environment", "timeout", "dependencies"):
            impl_val = getattr(operation, key, None)
            if impl_val is not None:
                if key == "dependencies":
                    implementation["dependencies"] = [
                        self._dependency2yaml(d) for d in impl_val
                    ]
                else:
                    implementation[key] = impl_val
        if implementation:
            op_def["implementation"] = to_tosca_value(implementation, dict_cls)
        description = getattr(operation, "__doc__", "")
        if description and description.strip():
            op_def["description"] = description.strip()
        for key in ("entry_state", "invoke", "metadata"):
            impl_val = getattr(operation, key, None)
            if impl_val is not None:
                if op_def.get(key):
                    op_def[key].update(impl_val)
                else:
                    op_def[key] = to_tosca_value(impl_val, dict_cls)
        return op_def

    @staticmethod
    def _dependency2yaml(
        dependency: Union[str, Dict[str, Any], ArtifactEntity, FieldProjection],
    ) -> Union[str, Dict[str, Any], FieldProjection]:
        if isinstance(dependency, ArtifactEntity):
            return dependency._name
        # a reference to an artifact declared on a template, e.g. kube_artifacts.kubectl
        if (
            isinstance(dependency, FieldProjection)
            and dependency.field.tosca_field_type == ToscaFieldType.artifact
        ):
            return dependency.field.tosca_name
        return dependency

    def _execute_operation(
        self,
        obj: Optional["ToscaObject"],
        cls: Type["ToscaObject"],
        operation,
        op_def,
        outputs,
    ):
        cls_or_self = obj or cls
        dict_cls = self.yaml_cls
        sig = inspect.signature(operation)
        args: Dict[str, Any] = {}
        kwargs: Dict[str, Any] = {}
        poxy = _OperationProxy()
        try:
            args, kwargs = _get_parameters(obj, cls, sig)
            global_state._operation_proxy = poxy
            result = operation(*list(args.values()), **kwargs)
        except Exception:
            logger.debug(
                f"Couldn't execute {operation} on {cls_or_self} at parse time, falling back to render time execution (here's the stack trace):",
                exc_info=True,
            )
            className = f"{operation.__module__}:{operation.__qualname__}:parse"
            result = None
            # if this operation can't be executed while converting to yaml
            # it is the responsibility of the operation to instantiate a configurator with its inputs set
            # or instantiate a similar callable (see DslMethodConfigurator.render())
            implementation = dict_cls(className=className)
        else:
            implementation = dict_cls()
            type_proxy = args.get("self")
            if type_proxy and type_proxy._needs_runtime:
                implementation["className"] = (
                    f"{operation.__module__}:{operation.__qualname__}:parse"
                )
        finally:
            global_state._operation_proxy = None
        if result is NotImplemented:
            return "not_implemented"

        # we need the inputs from the execute call and the artifact that called it
        # that comes from either the proxy if an obj or type proxy if a cls
        # the outputs come either the return value or the signature return annotation
        # implementation is the return value or from the proxy

        if isinstance(result, ToscaOutputs):
            _set_outputs(outputs, self, op_def, result)
            result = poxy._artifact_executed
        else:
            ret_cls = _get_toscaoutputs(cls_or_self, sig.return_annotation)
            if ret_cls:
                _set_outputs(outputs, self, op_def, ret_cls)
            if not result:  # no return value
                if not implementation:  # if not already set
                    result = poxy._artifact_executed

        if implementation:
            pass  # already set, we're going to rerun the operation again and process the result then
        elif isinstance(result, ArtifactEntity):
            self._global_artifacts.pop(id(result), None)
            if _is_abstract_executable_artifact(result):
                primary = dict(type=result.tosca_type_name())
            else:
                primary = self.template_yaml(result)
            implementation = dict_cls(primary=primary)
        elif isinstance(result, FieldProjection):
            # assume it's to an artifact
            implementation = dict_cls(primary=result.field.name)
        elif isinstance(result, _ArtifactProxy):
            implementation = dict_cls(primary=result.name_or_tpl)
        elif isinstance(result, types.FunctionType):
            if inspect.isgeneratorfunction(result):
                action = "render"
            else:
                action = "run"
            className = f"{result.__module__}:{result.__qualname__}:{action}"
            implementation = dict_cls(className=className)
        elif result:  # with unfurl this should be a Configurator
            className = f"{result.__class__.__module__}.{result.__class__.__name__}"
            implementation = dict_cls(className=className)

        if hasattr(result, "_inputs"):
            inputs = result._inputs
        else:
            inputs = poxy._inputs

        if inputs:
            op_def["inputs"] = to_tosca_value(inputs, dict_cls)
            if poxy._artifact_executed:
                op_def.setdefault("metadata", {})["arguments"] = list(inputs)
        args.update(kwargs)
        if args:
            _set_input_defs(op_def, sig, args, self)
        return implementation


def _stub_method(self):
    "A stub."


# a stub's body (a docstring, `pass` or `...`) compiles to 6 bytes on 3.14, 8 on 3.15
_STUB_CODE_SIZE = len(_stub_method.__code__.co_code)


def _is_abstract_executable_artifact(a: ArtifactEntity) -> bool:
    try:
        import unfurl
    except ImportError:
        return False
    if not isinstance(a, unfurl.interfaces.Executable):
        return False
    if getattr(a, "className", None):
        return False
    func = a.execute
    if not callable(func):
        return True
    if func.__name__ == "decorator_operation":
        return True  # = operation()
    if hasattr(func, "__code__"):
        return len(func.__code__.co_code) <= _STUB_CODE_SIZE
    return False


def _get_toscaoutputs(
    cls_or_self: Union["ToscaObject", Type["ToscaObject"]], ret_val: Any
) -> Optional[Type["ToscaOutputs"]]:
    if ret_val is not inspect.Parameter.empty:
        ret_cls = cls_or_self._resolve_class(ret_val)
        if isinstance(ret_cls, type) and issubclass(ret_cls, ToscaOutputs):
            return ret_cls
    return None


def _get_parameters(
    obj: Optional["ToscaObject"], cls: Type["ToscaObject"], sig: inspect.Signature
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    cls_or_self = obj or cls
    vargs: Dict[str, Any] = {}
    kwargs: Dict[str, Any] = {}
    args = vargs
    for name, parameter in sig.parameters.items():
        if name == "self":
            args[name] = _ToscaTypeProxy(obj, cls)
            continue
        if parameter.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        if parameter.kind == inspect.Parameter.KEYWORD_ONLY:
            args = kwargs
        if parameter.default is not inspect.Parameter.empty:
            args[name] = parameter.default
        elif parameter.annotation is not inspect.Parameter.empty:
            param_cls = cls_or_self._resolve_class(parameter.annotation)
            if isinstance(param_cls, type) and issubclass(param_cls, _ToscaType):
                # set to ToscaType class so attribute access returns FieldProjections
                args[name] = param_cls
            else:
                args[name] = None  # EvalData(dict(eval="$inputs::" + name))
    return vargs, kwargs


def _set_description(
    field: _Tosca_Field, owner: Union[ToscaObject, Type[ToscaObject]]
) -> None:
    """Set ``field``'s description from its docstring in ``owner``, the class that declares it."""
    if owner._docstrings and not field.description:
        field.description = owner._docstrings.get(field.name)


def _set_output(outputs: dict, field: _Tosca_Field, converter) -> None:
    output_def = converter.field_yaml(field)
    if field.tosca_name in outputs:  # preserve the attribute mapping
        output_def[field.tosca_name]["mapping"] = outputs[field.tosca_name]
    outputs.update(output_def)


def _set_outputs(
    outputs: dict,
    converter,
    op_def,
    tosca_outputs: Union[Type["ToscaOutputs"], "ToscaOutputs"],
) -> None:
    op_def.setdefault("metadata", {}).setdefault(ToscaOutputs._metadata_key, []).append(
        tosca_outputs.tosca_type_name()
    )
    for d_field in dataclasses.fields(tosca_outputs):
        if isinstance(d_field, _Tosca_Field):
            _set_description(d_field, tosca_outputs)
            _set_output(outputs, d_field, converter)


def _set_input_def(inputs: dict, field: _Tosca_Field, converter):
    input_def = converter.field_yaml(field)
    if field.tosca_name in inputs:
        input_def[field.tosca_name]["default"] = inputs[field.tosca_name]
    inputs.update(input_def)


def _set_input_defs(
    op_def: dict, sig: inspect.Signature, args: dict, converter
) -> None:
    inputs = op_def.get("inputs", {})
    self = None
    for name, value in args.items():
        if name == "self":
            self = value
            continue
        if isinstance(value, ToscaInputs) or (
            isinstance(value, type) and issubclass(value, ToscaInputs)
        ):
            # set metadata for matching properties
            op_def.setdefault("metadata", {}).setdefault(
                ToscaInputs._metadata_key, []
            ).append(value.tosca_type_name())
            for d_field in dataclasses.fields(value):
                if isinstance(d_field, _Tosca_Field):
                    _set_description(d_field, value)
                    _set_input_def(inputs, d_field, converter)
        else:
            parameter = sig.parameters[name]
            if parameter.default == inspect.Parameter.empty:
                default = dataclasses.MISSING
            else:
                default = parameter.default
            if parameter.annotation is not inspect.Parameter.empty:
                assert self, parameter
                field: _Tosca_Field = _Tosca_Field(
                    ToscaFieldType.property, default, name=name, owner=self
                )
                field.type = parameter.annotation
            else:
                field = _Tosca_Field.infer_field(self, name, default)
            _set_input_def(inputs, field, converter)
    if inputs:
        op_def["inputs"] = inputs


class _ArtifactProxy:
    def __init__(
        self,
        name_or_tpl,
        named: bool,
    ):
        self.name_or_tpl = name_or_tpl
        self.named = named

    def execute(self, *args: ToscaInputs, **kw) -> Self:
        assert global_state._operation_proxy
        global_state._operation_proxy._artifact_executed = self
        return global_state._operation_proxy.execute(*args, **kw)

    def set_inputs(self, *args: "ToscaInputs", **kw):
        assert global_state._operation_proxy
        global_state._operation_proxy._artifact_executed = self
        return global_state._operation_proxy.execute(*args, **kw)

    def to_yaml(self, dict_cls=dict) -> Optional[Dict]:
        if not self.named:
            return dict_cls(get_artifact=["ANON", self.name_or_tpl])
        return dict_cls(get_artifact=["SELF", self.name_or_tpl])


class _ToscaTypeProxy(InstanceProxy):
    """
    Stand-in for ToscaTypes when generating yaml.
    """

    # Only used as a substitution for self when invoking an operation method.

    def __init__(self, obj: Optional["ToscaObject"], cls: Type["ToscaObject"]):
        self._cls_or_self = obj or cls
        self._cls = cls
        self._needs_runtime: Optional[bool] = None

    def __getattr__(self, name):
        return self.getattr(self._cls_or_self, name)

    def getattr(self, _cls_or_self, name):
        attr = getattr(_cls_or_self, name)
        if isinstance(attr, FieldProjection):
            attr._path = [".", attr.field.as_ref_expr()]
        return attr

    def __setattr__(self, name, val):
        if name not in ("_cls_or_self", "_cls", "_needs_runtime"):
            self._needs_runtime = True
        object.__setattr__(self, name, val)

    def find_artifact(self, name_or_tpl):
        return _ArtifactProxy(name_or_tpl, False)

    def set_inputs(self, *args, **kw):
        self._needs_runtime = True


class _OperationProxy:
    # intercept calls to execute when executing an operation, collects arguments as inputs (without default arguments)
    _artifact_executed: Union[None, _ArtifactProxy, FieldProjection, ToscaType] = None
    _inputs = None

    def execute(self, *args: ToscaInputs, **kw) -> None:
        ti_args = []
        kwargs = {}
        sig = self.get_execute_signature()
        if sig:
            # if plain values are passed as positional args, we need to know the signature to get the argument name
            bound = sig.bind(*args, **kw)
            for name, parameter in sig.parameters.items():
                if name in bound.arguments and parameter.kind in [
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                ]:
                    val = bound.arguments[name]
                    if isinstance(val, ToscaInputs):
                        ti_args.append(val)
                    else:
                        kwargs[name] = val
            kwargs.update(kw)
        else:
            ti_args = args  # type: ignore
            kwargs = kw
        self._inputs = ToscaInputs._get_inputs(*ti_args, **kwargs)
        return None

    def get_artifact_name(self) -> Optional[str]:
        if isinstance(self._artifact_executed, ArtifactEntity):
            return self._artifact_executed._name
        elif isinstance(self._artifact_executed, _ArtifactProxy) and isinstance(
            self._artifact_executed.name_or_tpl, str
        ):
            return self._artifact_executed.name_or_tpl
        # note: we don't have instance if _artifact_executed is a FieldProjection so we can't get the name
        return None

    def get_execute_signature(self) -> Optional[inspect.Signature]:
        obj: Any = None
        if isinstance(self._artifact_executed, ArtifactEntity):
            obj = self._artifact_executed
        elif isinstance(self._artifact_executed, FieldProjection):
            obj = self._artifact_executed.field.owner
        if obj:
            # disable method interception
            saved = global_state._operation_proxy
            global_state._operation_proxy = None
            try:
                execute = getattr(obj, "execute", None)
            finally:
                global_state._operation_proxy = saved
            if execute:
                return inspect.signature(execute)
        return None

    def handleattr(
        self, field_or_obj: Union[_ArtifactProxy, FieldProjection, ToscaType], name
    ):
        if name in ["execute", "set_inputs"]:
            self._artifact_executed = field_or_obj
            return self.execute
        return dataclasses.MISSING


# the format of the dependencies file Unfurl writes beside a conversion in __pycache__
# 2: all the blueprint modules that were loaded, not only those with TOSCA types
# 3: the conversion's header says if it was made in safe mode
# 4: if the blueprint reads something outside it
DEPENDENCIES_FORMAT = 4


def _recorded_sources(converted: Path) -> Optional[List[str]]:
    """The sources the dependencies file beside ``converted`` records, or None if there's none in this format."""
    try:
        with open(converted.with_name(converted.stem + ".deps.json")) as f:
            recorded = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(recorded, dict) or recorded.get("format") != DEPENDENCIES_FORMAT:
        return None
    return list(recorded.get("sources") or [])


def _blueprint_sources(modules: Mapping[str, ModuleType]) -> List[str]:
    """The source files of the loaded modules that belong to a project or a repository."""
    sources: Dict[str, bool] = {}
    for name, module in list(modules.items()):
        if name.startswith(("service_template.", "tosca_repositories.")):
            spec = getattr(module, "__spec__", None)
            source = (spec and spec.origin) or getattr(module, "__file__", None)
            if isinstance(source, str) and source.endswith(".py"):
                sources[os.path.realpath(source)] = True
    return list(sources)


def python_src_to_yaml_obj(
    python_src: str,
    namespace: Optional[Dict[str, Any]] = None,
    base_dir: str = "",
    full_name: str = "service_template",
    yaml_cls=dict,
    safe_mode: bool = False,
    modules=None,
    write_policy=WritePolicy.never,
    import_resolver=None,
    dependencies: Optional[List[str]] = None,
    save_imports: bool = True,
) -> dict:
    """Convert ``python_src`` to a TOSCA YAML document and, with ``save_imports``, convert and save
    the modules it imports that have no YAML yet. If ``dependencies`` is given, the
    source files of the blueprint modules loaded by then are appended to it, which can include
    modules that another conversion imported."""
    if modules is None:
        if safe_mode:
            modules = get_allowed_modules()
        else:
            _clear_private_modules()
            modules = sys.modules
    global_state.modules = modules
    if namespace is None:
        namespace = {}
    result = restricted_exec(
        python_src, namespace, base_dir, full_name, modules, safe_mode
    )
    doc_strings = {
        n[: -len(":doc_strings")]: ds
        for n, ds in result.used_names.items()
        if n.endswith(":doc_strings")
    }
    converter = PythonToYaml(
        namespace,
        yaml_cls,
        doc_strings,
        safe_mode,
        modules,
        write_policy,
        import_resolver,
        save_imports,
    )
    with nullcontext() if safe_mode else record_reads():
        yaml_dict = converter.module2yaml()
    if dependencies is not None:
        dependencies.extend(
            dict.fromkeys([*converter.dependencies, *_blueprint_sources(modules)])
        )
    return yaml_dict


def python_to_yaml(
    src_path: str,
    dest_path: Optional[str] = None,
    overwrite="auto",
    safe_mode: bool = False,
    modules=None,
) -> Optional[dict]:
    write_policy = WritePolicy[overwrite]
    if dest_path and not write_policy.can_overwrite(src_path, dest_path):
        logger.info(
            "not saving YAML file at %s: %s", dest_path, write_policy.deny_message()
        )
        return None
    with open(src_path) as f:
        python_src = f.read()
    src_path = os.path.abspath(src_path)
    base_dir = os.path.abspath(os.getcwd())
    module_name = os.path.splitext(os.path.relpath(src_path, base_dir))[0].replace(
        "/", "."
    )
    # add to sys.path so relative imports work
    sys.path.insert(0, base_dir)
    try:
        namespace: dict = dict(__file__=src_path)
        tosca_tpl = python_src_to_yaml_obj(
            python_src,
            namespace,
            base_dir,
            full_name=module_name,
            write_policy=write_policy,
            safe_mode=safe_mode,
            modules=modules,
        )
    finally:
        try:
            sys.path.pop(sys.path.index(base_dir))
        except ValueError:
            pass
    _write_yaml(write_policy, tosca_tpl, src_path, dest_path, module_name, safe_mode)
    if dest_path:
        logger.info("converted Python to YAML at %s", dest_path)
    return tosca_tpl


def _write_yaml(
    write_policy: WritePolicy,
    tosca_tpl: dict,
    src_path: str,
    dest_path: Optional[str] = None,
    module_name: str = "",
    safe_mode: bool = False,
):
    dump = _conversion_dumper()
    prologue = write_policy.generate_comment(
        "tosca.python2yaml", src_path, module_name, safe_mode
    )
    if dest_path:
        output = io.StringIO()
        dump(tosca_tpl, output)
        with open(dest_path, "w") as f:
            f.write(prologue)
            f.write(output.getvalue())
    else:
        print(prologue)
        dump(tosca_tpl, sys.stdout)


_conversion_dump: Optional[Callable[[dict, TextIO], None]] = None


def _conversion_dumper() -> Callable[[dict, TextIO], None]:
    """Dumps a conversion as Unfurl's YAML instance does (PyYAML's without
    Unfurl), but writes an object that appears twice in full both times
    instead of as an anchor and alias, so loading the file needs no anchors."""
    global _conversion_dump
    if _conversion_dump is None:
        try:
            from unfurl import yamlloader
        except ImportError:
            import yaml as pyyaml

            class NoAliasDumper(pyyaml.Dumper):
                def ignore_aliases(self, data: object) -> bool:
                    return True

            def dump_pyyaml(doc: dict, out: TextIO) -> None:
                pyyaml.dump(doc, out, Dumper=NoAliasDumper)

            _conversion_dump = dump_pyyaml
        else:
            # not the shared instance: it re-emits the anchors of documents
            # it loaded and saves
            converter = yamlloader.make_yaml()
            converter.representer.ignore_aliases = lambda data: True
            _conversion_dump = converter.dump
    return _conversion_dump
