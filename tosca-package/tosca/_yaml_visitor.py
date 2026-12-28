# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""The TOSCA YAML for a DSL module's types, templates, namespaces and fields."""

import functools
import re
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    List,
    Mapping,
    Optional,
    Type,
    Union,
)

from . import _tosca
from ._tosca import (
    CONSTRAINED,
    DEFAULT,
    MISSING,
    REQUIRED,
    SUBSTITUTE,
    ArtifactEntity,
    CapabilityEntity,
    DataEntity,
    DeploymentBlueprint,
    Group,
    Interface,
    Namespace,
    Node,
    Policy,
    Relationship,
    ToscaFieldType,
    ToscaInputs,
    ToscaObject,
    ToscaType,
    ValueType,
    _BaseDataType,
    _DataclassType,
    _Tosca_Field,
    _TopologyParameter,
    _ToscaType,
    _blueprint_defs,
    _explicit_tosca_fields,
    _namespace_defs,
    _parameter_and_explicit_fields,
    _simple_tosca_type,
    _tosca_bases,
    metadata_to_yaml,
    to_tosca_value,
)


def requirement_node_name(owner: ToscaType, field: _Tosca_Field, index: int = 0) -> str:
    """The template name of an unnamed node that ``owner``'s requirement ``field`` is set to."""
    if field.name in owner._instance_fields:
        return field.name
    return owner._name + "_" + field.name + (str(index) if index else "")


class YamlVisitor:
    """Writes the TOSCA YAML for DSL types, templates, namespaces and fields.

    It dispatches on tosca's own base classes and calls tosca's own helpers,
    so a DSL class has nothing to override but ``tosca_type_name``."""

    yaml_cls: Type[dict]
    sections: Dict[str, Any]
    topology_templates: List[dict]
    _global_artifacts: Dict[int, ArtifactEntity]
    current_module: Optional[str]
    globals: Dict[str, Any]

    if TYPE_CHECKING:

        def add_template(self, obj: ToscaType, name: str, referenced: bool) -> str: ...

        def set_requirement_value(
            self, req: dict, field: _Tosca_Field, value, default_node_name: str
        ): ...

        def _interfaces_yaml(
            self, obj: Optional[ToscaObject], cls: Type[ToscaObject]
        ) -> Dict[str, dict]: ...

        def _import_module(
            self, module_path: Optional[str], module_name: str
        ) -> None: ...

        def _namespace2yaml(self, namespace) -> None: ...

        @staticmethod
        def is_operation(operation) -> bool: ...

    def type_yaml(self, cls: Type[ToscaObject]) -> dict:
        """The YAML for type ``cls``, as the first of tosca's kinds in its MRO writes it."""
        # .dispatch() returns Callable[..., dict], so this call isn't argument-checked
        return _type_yaml.dispatch(cls)(self, cls)

    def template_yaml(self, obj: ToscaType) -> dict:
        """The YAML for template ``obj``, as its most derived of tosca's kinds writes it."""
        # a template written here isn't also one of the module's global artifacts
        self._global_artifacts.pop(id(obj), None)
        return _template_yaml(obj, self)

    def namespace_yaml(self, ns: Type[Namespace]) -> None:
        """Adds namespace ``ns``'s definitions."""
        if issubclass(ns, DeploymentBlueprint):
            self._deployment_blueprint_yaml(ns)
        elif ns.__module__ != _tosca.__name__:  # not tosca's own
            self._namespace2yaml(_namespace_defs(ns))

    def field_yaml(
        self, field: _Tosca_Field, template: Optional[ToscaType] = None
    ) -> dict:
        """``{tosca_name: definition}`` for ``field``, as set on ``template`` if given."""
        if field.tosca_field_type == ToscaFieldType.requirement:
            return field.definition_yaml(self._requirement_yaml(field, template))
        if field.tosca_field_type == ToscaFieldType.artifact:
            return field.definition_yaml(self._artifact_yaml(field))
        definition = field.definition_yaml()
        if field.tosca_field_type == ToscaFieldType.capability:
            cap_def = definition[field.tosca_name]
            default = field.get_capability_default()
            if isinstance(default, CapabilityEntity):
                cap_def.update(self.template_yaml(default))
            if default:
                cap_def["type"] = default.tosca_type_name()
        return definition

    def set_bases(self, t_cls: Type[ToscaObject], body: dict) -> dict:
        """Sets ``derived_from`` in ``body`` for ``t_cls``'s TOSCA bases, and returns their fields."""
        tosca_name = t_cls.tosca_type_name()
        bases: Union[list, str] = [
            b.tosca_type_name()
            for b in _tosca_bases(t_cls)
            if b.tosca_type_name() != tosca_name
        ]
        super_fields = {}
        if bases:
            if len(bases) == 1:
                bases = bases[0]
            body["derived_from"] = bases
            for b in _tosca_bases(t_cls):
                if issubclass(b, ToscaType):
                    if b.__module__ != self.current_module:
                        module_path = self.globals.get("__file__")
                        self._import_module(module_path, b.__module__)
                    super_fields.update(b.__dataclass_fields__)
        return super_fields

    def _requirement_yaml(
        self, field: _Tosca_Field, template: Optional[ToscaType]
    ) -> Dict[str, Any]:
        if template:
            value = template.__dict__[field.name]  # skip __getattribute__
        else:
            value = field.default
        req_def = field._requirement_constraints_yaml(
            bool(template and value is CONSTRAINED), self.yaml_cls
        )
        if value not in [MISSING, CONSTRAINED, SUBSTITUTE, REQUIRED, DEFAULT]:
            # if value is None or () only set if we're overriding an explicit default
            super_field = field.super_field
            if value or (
                super_field
                and (
                    (super_field.has_explicit_default_value() and super_field.default)
                    or super_field.has_node_filter()
                )
            ):
                # XXX handle when value is a sequence
                self.set_requirement_value(
                    req_def,
                    field,
                    value,
                    requirement_node_name(template, field) if template else field.name,
                )
        field._add_requirement_occurrences(req_def)
        return req_def

    def _artifact_yaml(self, field: _Tosca_Field) -> Dict[str, Any]:
        default = field._get_default_value()
        if default and default is not MISSING:
            return self.template_yaml(default)
        return field._artifact_type_def(self.yaml_cls)

    # types

    def _shared_type_yaml(self, cls: Type[ToscaType]) -> dict:
        # XXX version
        dict_cls = self.yaml_cls
        body: Dict[str, Any] = dict_cls()
        self.set_bases(cls, body)
        tosca_name = cls.tosca_type_name()
        doc = cls.__doc__ and cls.__doc__.strip()
        if doc:
            body["description"] = doc
        if cls._version:
            body["version"] = str(cls._version)
        if cls._type_metadata:
            body["metadata"] = metadata_to_yaml(cls._type_metadata)
        for f_cls, field in _parameter_and_explicit_fields(cls):
            assert field.name, field
            if f_cls._docstrings:
                field.description = f_cls._docstrings.get(field.name)
            item = self.field_yaml(field)
            if item:
                if field.section == "requirements":
                    body.setdefault("requirements", []).append(item)
                elif not field.section:  # _target
                    body.update(item)
                else:  # properties, attribute, capabilities, artifacts
                    if f_cls is not cls and f_cls._metadata_key:
                        # its an inherited input or output, set metadata to will be treated as an input when invoking an operation
                        item[field.tosca_name].setdefault("metadata", {})[
                            f_cls._metadata_key
                        ] = f_cls.__name__
                    body.setdefault(field.section, {}).update(item)
                    if field.declare_attribute:
                        # a property that is also declared as an attribute
                        item = {field.tosca_name: field._to_attribute_yaml()}
                        body.setdefault("attributes", {}).update(item)
        interfaces = self._interfaces_yaml(None, cls)
        if interfaces:
            body["interfaces"] = interfaces

        if not body:  # skip this
            return dict_cls()
        tpl = dict_cls({tosca_name: body})
        return tpl

    def _no_type_yaml(self, cls: Type[_BaseDataType]) -> dict:
        return {}

    def _inputs_type_yaml(self, cls: Type[ToscaInputs]) -> dict:
        body: Dict[str, Any] = self.yaml_cls()
        for field in _explicit_tosca_fields(cls):
            assert field.name, field
            item = self.field_yaml(field)
            body.update(item)
        return body

    def _topology_parameter_type_yaml(self, cls: Type[_TopologyParameter]) -> dict:
        body: Dict[str, Any] = self.yaml_cls()
        for f_cls, field in _parameter_and_explicit_fields(cls):
            assert field.name, field
            if f_cls._docstrings:
                field.description = f_cls._docstrings.get(field.name)
            item = self.field_yaml(field)
            body.update(item)
        if body:
            return {cls._type_name: body}
        else:
            return {}

    def _value_type_yaml(self, cls: Type[ValueType]) -> dict:
        dict_cls = self.yaml_cls
        tosca_name = cls.tosca_type_name()
        body: Dict[str, Any] = dict_cls()
        body[tosca_name] = dict_cls()
        doc = cls.__doc__ and cls.__doc__.strip()
        if doc:
            body[tosca_name]["description"] = doc
        # TOSCA derives a data type from a simple type, or from another value type
        if not self.set_bases(cls, body[tosca_name]):
            body[tosca_name].setdefault("derived_from", _simple_tosca_type(cls))
        if cls._constraints:
            body[tosca_name]["constraints"] = to_tosca_value(cls._constraints)
        return body

    def _relationship_type_yaml(self, cls: Type[Relationship]) -> dict:
        yaml = self._shared_type_yaml(cls)
        # only use _valid_target_types if declared directly
        _valid_target_types = cls.__dict__.get("_valid_target_types")
        if _valid_target_types:
            # a derived class declared concrete types
            target_types = [t.tosca_type_name() for t in _valid_target_types]
            self._type_body(yaml, cls)["valid_target_types"] = target_types
        return yaml

    def _artifact_type_yaml(self, cls: Type[ArtifactEntity]) -> dict:
        yaml = self._shared_type_yaml(cls)
        if cls._mime_type:
            self._type_body(yaml, cls)["mime_type"] = cls._mime_type
        if cls._file_ext:
            self._type_body(yaml, cls)["file_ext"] = cls._file_ext
        return yaml

    def _type_body(self, yaml: dict, cls: Type[ToscaObject]) -> dict:
        """``cls``'s entry in ``yaml``, added if missing."""
        return yaml.setdefault(cls.tosca_type_name(), self.yaml_cls())

    def _interface_type_yaml(self, cls: Type[Interface]) -> dict:
        body: Dict[str, Any] = self.yaml_cls()
        tosca_type_name = cls.tosca_type_name()
        doc = cls.__doc__ and cls.__doc__.strip()
        if doc:
            body["description"] = doc
        if cls._type_metadata:
            body["metadata"] = metadata_to_yaml(cls._type_metadata)

        for name, obj in cls.__dict__.items():
            # add empty operations
            if name[0] != "_" and self.is_operation(obj):
                doc = obj.__doc__ and obj.__doc__.strip()
                if doc:
                    op = self.yaml_cls(description=doc)
                else:
                    op = None
                op_name = getattr(obj, "operation_name", name)
                body.setdefault("operations", self.yaml_cls())[op_name] = op
            elif isinstance(obj, _DataclassType) and issubclass(obj, ToscaInputs):
                body["inputs"] = self.type_yaml(obj)
        # _interfaces_yaml returns {short name: body} for the interface:
        implementation_yaml = self._interfaces_yaml(None, cls)
        if not implementation_yaml:
            if not body:
                return implementation_yaml  # return empty dict to skip
            return {tosca_type_name: body}
        else:
            implementation_body = next(iter(implementation_yaml.values()))
            implementation_body.pop("type", None)
            self.set_bases(cls, body)
            body.update(implementation_body)
            return {tosca_type_name: body}

    # templates

    def _base_template_yaml(self, obj: ToscaType) -> dict:
        """The YAML every template has, which each kind of template extends."""
        # TOSCA templates can add requirements, capabilities and operations that are not defined on the type
        # so we need to look for _ToscaFields and operation function in the object's __dict__ and generate yaml for them too
        dict_cls = self.yaml_cls
        body = dict_cls(type=obj.tosca_type_name())
        if obj._description and obj._description.strip():
            body["description"] = obj._description.strip()
        if obj._metadata:
            body["metadata"] = metadata_to_yaml(obj._metadata)
        instance_values = dict(_ToscaType._get_instance_field_values(obj))
        for field, value in instance_values.values():
            if value is SUBSTITUTE:
                continue  # supplied by the substituting topology
            if field.section == "requirements":
                if field.name in obj._instance_fields:
                    # requirement was set directly on the instance
                    req = self.field_yaml(field, obj)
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
                        shorthand = self.set_requirement_value(
                            req,
                            field,
                            item,
                            requirement_node_name(obj, field, i),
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
                    tpl = self.template_yaml(value)
                    body.setdefault(field.section, {})[field.tosca_name] = tpl
            elif field.section in ["properties", "attributes"]:
                if _tosca.has_function(value) or field.get_type_info().instance_check(
                    value
                ):
                    yaml_value = to_tosca_value(value, dict_cls)
                    nested = _nested_expression(yaml_value)
                    if nested:
                        raise ValueError(
                            f'{field.tosca_field_type.name} "{field.name}" on "{obj._name or type(obj)}" puts an'
                            f" expression inside another {{{{ }}}}, which Jinja can't parse: {nested!r}. Formatting"
                            " a field in an f-string gives its expression as {{ ... }}; inside your own {{ }},"
                            " format it with tosca.embed_jinja_expr() instead, which gives the bare expression."
                        )
                    body.setdefault(field.section, {})[field.tosca_name] = yaml_value
                else:
                    # exclude fields with values of unexpected type (e.g None or REQUIRED)
                    msg = f'{field.tosca_field_type.name} "{field.name}" on "{obj._name or type(obj)}"\'s  value has wrong type: it\'s a {type(value)}, not a {field.type}: {value}'
                    if value in [None, DEFAULT, MISSING, REQUIRED, CONSTRAINED]:
                        _tosca.logger.debug("Skipping: " + msg)
                    else:
                        raise TypeError(msg)
            elif field.section:
                assert False, f"unexpected section in {field}"

        for field in obj.__dataclass_fields__.values():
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
                body.setdefault("requirements", []).append(self.field_yaml(field))

        # this only adds interfaces defined directly on this object
        interfaces = self._interfaces_yaml(obj, type(obj))
        if interfaces:
            body["interfaces"] = interfaces

        return body

    # namespaces

    def _deployment_blueprint_yaml(self, ns: Type[DeploymentBlueprint]) -> None:
        name = ns.__dict__.get("_tosca_name", ns.__name__)
        if name == "DeploymentBlueprint":  # must be subclass
            return
        blueprints = self.sections.setdefault("deployment_blueprints", self.yaml_cls())
        blueprint = blueprints[name] = self.yaml_cls()
        for fieldname in ns._fields:
            field = ns.__dict__.get(fieldname)
            if field:
                if fieldname == "_cloud" and hasattr(field, "tosca_type_name"):
                    field = field.tosca_type_name()
                blueprint[fieldname[1:]] = field
        self.topology_templates.append(blueprint)
        self._namespace2yaml(_blueprint_defs(ns))
        self.topology_templates.pop()


def _unknown_type_yaml(visitor: YamlVisitor, cls: Type[ToscaObject]) -> dict:
    raise TypeError(f"{cls.__name__} isn't a TOSCA type")


# keyed by tosca's own classes: dispatch(cls) finds the first one in cls's MRO
_type_yaml = functools.singledispatch(_unknown_type_yaml)
_type_yaml.register(ToscaInputs, YamlVisitor._inputs_type_yaml)
_type_yaml.register(_TopologyParameter, YamlVisitor._topology_parameter_type_yaml)
_type_yaml.register(Node, YamlVisitor._shared_type_yaml)
_type_yaml.register(_BaseDataType, YamlVisitor._no_type_yaml)
_type_yaml.register(ValueType, YamlVisitor._value_type_yaml)
_type_yaml.register(DataEntity, YamlVisitor._shared_type_yaml)
_type_yaml.register(CapabilityEntity, YamlVisitor._shared_type_yaml)
_type_yaml.register(Relationship, YamlVisitor._relationship_type_yaml)
_type_yaml.register(Interface, YamlVisitor._interface_type_yaml)
_type_yaml.register(ArtifactEntity, YamlVisitor._artifact_type_yaml)
_type_yaml.register(Policy, YamlVisitor._shared_type_yaml)
_type_yaml.register(Group, YamlVisitor._shared_type_yaml)


# the expression EvalData.__str__ writes when a field is formatted into a string
_GENERATED_EXPRESSION = re.compile(r"\{\{ (?:(?!\{\{|\}\}).)*?\|\s*(?:eval|map_value) \}\}")


def _nested_expression(value: Any) -> Optional[str]:
    """A string in ``value`` with a generated expression inside another ``{{ }}``, or None.

    Only the DSL's own expressions count, so Jinja that writes braces on purpose
    (``{{ '{{' }}``) isn't mistaken for one."""
    if isinstance(value, str):
        for match in _GENERATED_EXPRESSION.finditer(value):
            before = value[: match.start()]
            if before.count("{{") > before.count("}}"):
                return value
        return None
    if isinstance(value, Mapping):
        value = list(value.values())
    if isinstance(value, (list, tuple)):
        for item in value:
            nested = _nested_expression(item)
            if nested:
                return nested
    return None


@functools.singledispatch
def _template_yaml(obj: object, visitor: YamlVisitor) -> dict:
    raise TypeError(f"{type(obj).__name__} isn't a TOSCA template")


@_template_yaml.register
def _(obj: ToscaType, visitor: YamlVisitor) -> dict:
    return visitor._base_template_yaml(obj)


@_template_yaml.register
def _(obj: Node, visitor: YamlVisitor) -> dict:
    tpl = visitor._base_template_yaml(obj)
    directives = Node._get_directives(obj)
    if directives:
        tpl["directives"] = [str(directive) for directive in directives]
    if obj._node_filter:
        tpl["node_filter"] = to_tosca_value(obj._node_filter)
    return tpl


@_template_yaml.register
def _(obj: CapabilityEntity, visitor: YamlVisitor) -> dict:
    tpl = visitor._base_template_yaml(obj)
    del tpl["type"]
    return tpl


@_template_yaml.register
def _(obj: Relationship, visitor: YamlVisitor) -> dict:
    tpl = visitor._base_template_yaml(obj)
    if obj._default_for:
        _default_for: str
        if isinstance(obj._default_for, _DataclassType):
            _default_for = obj._default_for.tosca_type_name()
        elif isinstance(obj._default_for, ToscaType):
            _default_for = obj._default_for._name
        else:
            _default_for = obj._default_for
        tpl["default_for"] = _default_for
    return tpl


@_template_yaml.register
def _(obj: ArtifactEntity, visitor: YamlVisitor) -> dict:
    tpl = visitor._base_template_yaml(obj)
    for field in obj._builtin_fields:
        val = getattr(obj, field, None)
        if val is not None:
            tpl[field] = to_tosca_value(val)
    return tpl


@_template_yaml.register
def _(obj: Policy, visitor: YamlVisitor) -> dict:
    tpl = visitor._base_template_yaml(obj)
    if obj._targets:
        tpl["targets"] = to_tosca_value(obj._targets)
    return tpl


@_template_yaml.register
def _(obj: Group, visitor: YamlVisitor) -> dict:
    tpl = visitor._base_template_yaml(obj)
    if obj._members:
        tpl["members"] = to_tosca_value(obj._members)
    return tpl
