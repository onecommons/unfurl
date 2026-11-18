# Copyright (c) 2020 Adam Souzis
# SPDX-License-Identifier: MIT
import io
from typing import Callable, Dict
from unfurl.eval import Ref, map_value
from unfurl.projectpaths import _abspath, _getdir
from unfurl.tosca_plugins.functions import (
    scalar,
    to_dns_label,
    to_googlecloud_label,
    to_kubernetes_label,
    to_label,
)
from unfurl.util import which, wrap_sensitive_value, to_text, to_native, escape_chars
from unfurl.result import InertValue
from jinja2 import pass_context
from unfurl.yamlloader import cleartext_yaml
from ansible.errors import AnsibleFilterError


def _ref(refContext, ref, *args, **vars):
    trace = vars.pop("trace", None)
    wantList = vars.pop("wantList", False)
    return Ref(ref, trace=trace, vars=vars).resolve(refContext, wantList=wantList)


@pass_context
def ref(context, ref, *args, **vars):
    return _ref(context["__unfurl"], ref, *args, **vars)


def _map_value(refContext, ref, **vars):
    if vars:
        refContext = refContext.copy(vars=vars)
    return map_value(ref, refContext)


@pass_context
def map_value_filter(context, ref, **vars):
    return _map_value(context["__unfurl"], ref, **vars)


@pass_context
def abspath(context, path, relativeTo=None, mkdir=False):
    """
    {{ 'foo' | abspath }}

    or

    {{ 'foo' | abspath('local') }}
    """
    refContext = context["__unfurl"]
    external = _abspath(refContext, path, relativeTo, mkdir)
    refContext.add_external_reference(external)
    return external.get()


@pass_context
def get_dir(context, relativeTo, mkdir=False):
    refContext = context["__unfurl"]
    filepath = _getdir(refContext, relativeTo, mkdir)
    refContext.add_external_reference(filepath)
    return filepath.get()


def _inert(refContext, val, substitute=True):
    external = InertValue(val, substitute)
    refContext.add_external_reference(external)
    return external.get()


@pass_context
def inert(context, val, substitute=True):
    return _inert(context["__unfurl"], val, substitute)


def to_yaml(a, *args, **kw):
    """Override ansible's built-in filter so we use our own yaml object"""
    default_flow_style = kw.pop("default_flow_style", None)  # XXX
    try:
        output = io.StringIO()
        cleartext_yaml.dump(a, output)
        transformed = output.getvalue()
    except Exception as e:
        raise AnsibleFilterError("to_yaml - %s" % to_native(e), orig_exc=e)
    return to_text(transformed)


# XXX
# def to_nice_yaml(context, a, indent=4, *args, **kw):
#     transformed = yaml.dump(
#         a,
#         Dumper=AnsibleDumper,
#         indent=indent,
#         allow_unicode=True,
#         default_flow_style=False,
#         **kw
#     )
#     return to_text(transformed)

SAFE_FILTERS = {
    "ref": ref,
    "eval": ref,
    "mapValue": map_value_filter,
    "map_value": map_value_filter,
    "sensitive": wrap_sensitive_value,
    "inert": inert,
    "to_label": to_label,
    "to_dns_label": to_dns_label,
    "to_kubernetes_label": to_kubernetes_label,
    "to_googlecloud_label": to_googlecloud_label,
    "scalar": scalar,
    "to_yaml": to_yaml,
    "escape_chars": escape_chars,
}

# the SAFE_FILTERS that evaluate with a context, taking it as their first argument
CONTEXT_FILTERS: Dict[str, Callable] = {
    "ref": _ref,
    "eval": _ref,
    "mapValue": _map_value,
    "map_value": _map_value,
    "inert": _inert,
}

ALL_FILTERS = dict(
    SAFE_FILTERS,
    **{
        "abspath": abspath,
        "get_dir": get_dir,
        "which": which,
    },
)


class FilterModule:
    def filters(self):
        return ALL_FILTERS
