# SPDX-License-Identifier: MIT
# Copyright (c) 2020 Adam Souzis
import logging
import os
import re
import sys
import tempfile
from typing import Dict, Optional, Union, TYPE_CHECKING

from importlib.metadata import version as _dist_version, PackageNotFoundError

from . import logs


# We need to initialize logging before any logger is created
logs.initialize_logging()


def __version__(include_prerelease: bool = False) -> str:
    # the version recorded in the installed distribution metadata,
    # set at build time by setuptools-scm (e.g. "1.2.0" or "1.2.1.dev859")
    try:
        v = _dist_version("unfurl")
    except PackageNotFoundError:
        v = "0.0.0"
    if include_prerelease:
        # full version, appends .devNNN for builds after the last release tag
        return v
    else:  # semver only (last release): strip .devNNN and any +local build tag
        return v.split("+", 1)[0].split(".dev", 1)[0]


# setuptools-scm writes PEP 440 versions: a tag v1.3.0-beta.1 becomes "1.3.0b1"
# and later commits "1.3.0b2.dev5", which semver parsers reject
_PEP440_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:(a|b|rc)(\d+))?(?:\.dev(\d+))?")


def _semver_parts(ver: str) -> Optional[re.Match]:
    return _PEP440_RE.match(ver.split("+", 1)[0])


def semver_version() -> str:
    "The installed version as a semver, e.g. 1.3.0b2 as 1.3.0-b2, without any .devNNN."
    ver = __version__()
    m = _semver_parts(ver)
    if not m or not m.group(4):
        return ver
    major, minor, patch, pre, pre_n = m.group(1, 2, 3, 4, 5)
    return f"{major}.{minor}.{patch}-{pre}{pre_n}"


def semver_prerelease(ver: Optional[str] = None) -> str:
    if ver is None:
        ver = __version__(True)
    m = _semver_parts(ver)
    if not m:
        return ver.split("+", 1)[0]
    major, minor, patch, pre, pre_n, dev = m.groups()
    if not dev:
        return f"{major}.{minor}.{patch}-{pre}{pre_n}" if pre else ver.split("+", 1)[0]
    if pre:
        return f"{major}.{minor}.{patch}-{pre}{pre_n}.dev.{dev}"
    # bump the patch version to indicate upcoming release and append pre-release version
    return f"{major}.{minor}.{int(patch) + 1}-dev.{dev}"


def version_tuple(v: Union[None, str] = None) -> tuple:
    "Convert a semver version string into a comparable 3 or 4 item tuple."
    if v is None:
        v = __version__(True)
    m = _semver_parts(v)
    if m and m.group(4):
        v = semver_prerelease(v)
    if "-" in v:  # its a semver with a pre-release version
        v, sep, prerelease = v.partition("-")
        semver = version_tuple(v)
        prerelease, sep, build_id = prerelease.partition("+")
        # decrement patch version and add prerelease as an int so it compares properly with released version
        pre_n = re.search(r"\d+", prerelease)
        return semver[0:2] + (semver[2] - 1, int(pre_n.group(0)) if pre_n else 0)
    elif "+" in v:
        v, sep, build_id = v.partition("+")
    return tuple(int(x.lstrip("dev") or 0) for x in v.split("."))


def is_version_unreleased(v: Union[None, str] = None) -> bool:
    return len(version_tuple(v)) > 3


_vendor_dir = os.path.join(os.path.abspath(os.path.dirname(__file__)), "vendor")
sys.path.insert(0, _vendor_dir)
_vendor_dir2 = os.path.join(_vendor_dir, "tosca", "vendor")
sys.path.insert(0, _vendor_dir2)

_tosca_types = [
    "nodes",
    "capabilities",
    "relationships",
    "interfaces",
    "datatypes",
    "artifacts",
    "groups",
]
__safe__ = _tosca_types


class DefaultNames:
    SpecDirectory = "spec"
    EnsembleDirectory = "ensemble"
    Ensemble = "ensemble.yaml"
    EnsembleTemplate = "ensemble-template.yaml"
    ServiceTemplate = "service_template.yaml"
    LocalConfig = "unfurl.yaml"
    SecretsConfig = "secrets.yaml"
    HomeDirectory = ".unfurl_home"
    JobsLog = "jobs.tsv"
    ProjectDirectory = "_unfurl"
    HiddenProjectDirectory = ".unfurl"
    LocalConfigTemplate = ".unfurl-local-template.yaml"
    InputsTemplate = "inputs-template.yaml"

    def __init__(self, **names: Optional[str]) -> None:
        self.__dict__.update({name: value for name, value in names.items() if value})


DEFAULT_CLOUD_SERVER = "https://unfurl.cloud"


def get_home_config_path(homepath: Union[None, str]) -> Union[None, str]:
    # if homepath is explicitly it overrides UNFURL_HOME
    # (set it to empty string to disable the homepath)
    # otherwise use UNFURL_HOME or the default location
    if homepath is None:
        if "UNFURL_HOME" in os.environ:
            homepath = os.getenv("UNFURL_HOME")
        else:
            homepath = os.path.join("~", DefaultNames.HomeDirectory)
    if homepath:
        homepath = os.path.expanduser(homepath)
        if not os.path.exists(homepath):
            isdir = not homepath.endswith(".yml") and not homepath.endswith(".yaml")
        else:
            isdir = os.path.isdir(homepath)
        if isdir:
            return os.path.abspath(os.path.join(homepath, DefaultNames.LocalConfig))
        else:
            return os.path.abspath(homepath)
    return None


__all__ = [
    "DefaultNames",
    "get_home_config_path",
    "is_version_unreleased",
    "version_tuple",
    # same as _tosca_types (but __all__ can't be an expression):
    "nodes",
    "capabilities",
    "relationships",
    "interfaces",
    "datatypes",
    "artifacts",
    "groups",
]

### Ansible initialization
if "ANSIBLE_CONFIG" not in os.environ:
    os.environ["ANSIBLE_CONFIG"] = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "configurators", "ansible.cfg")
    )
    if "ANSIBLE_LOCAL_TEMP" not in os.environ:
        # Ansible makes a directory here for every process and removes it only
        # on a clean exit, so put leftovers where the OS cleans up, not ~/.ansible/tmp
        os.environ["ANSIBLE_LOCAL_TEMP"] = tempfile.gettempdir()
try:
    import ansible
except ImportError:
    pass
else:
    import ansible.constants as C

    if "ANSIBLE_NOCOWS" not in os.environ:
        C.ANSIBLE_NOCOWS = 1
    if "ANSIBLE_JINJA2_NATIVE" not in os.environ:
        C.DEFAULT_JINJA2_NATIVE = 1

    import ansible.utils.display

    ansible.utils.display.logger = logging.getLogger("unfurl.ansible")
    display = ansible.utils.display.Display()

    # Display is a singleton which we can't subclass so monkey patch instead
    _super_display = ansible.utils.display.Display.display

    def _display(
        self: ansible.utils.display.Display.display,
        msg: str,
        color: Union[None, str] = None,
        stderr: bool = False,
        screen_only: bool = False,
        log_only: bool = True,
        newline: bool = True,
        **kw,
    ) -> Union[None, ansible.utils.display.Display]:
        if screen_only:
            return None
        return _super_display(
            self, msg, color, stderr, screen_only, log_only, newline, **kw
        )

    ansible.utils.display.Display.display = _display

    from ansible.plugins.loader import filter_loader, lookup_loader

    lookup_loader.add_directory(os.path.abspath(os.path.dirname(__file__)), True)
    filter_loader.add_directory(os.path.abspath(os.path.dirname(__file__)), True)

# these need to be imported after DEFAULT_JINJA2_NATIVE is set:

from .tosca_plugins.tosca_ext import nodes
from .tosca_plugins.tosca_ext import interfaces
from .tosca_plugins.tosca_ext import relationships
from .tosca_plugins.tosca_ext import capabilities
from .tosca_plugins.tosca_ext import datatypes
from .tosca_plugins.tosca_ext import artifacts
from .tosca_plugins.tosca_ext import groups
