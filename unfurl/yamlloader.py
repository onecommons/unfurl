# Copyright (c) 2020 Adam Souzis
# SPDX-License-Identifier: MIT
import fnmatch
from functools import partial
import io
import threading
from concurrent.futures import Future
import os.path
from pathlib import Path
import sys
import codecs
import json
import os
from types import ModuleType
from contextlib import contextmanager
from typing import (
    Iterable,
    Iterator,
    Any,
    Mapping,
    Callable,
    Optional,
    Sequence,
    TextIO,
    Union,
    Tuple,
    Type,
    List,
    cast,
    TYPE_CHECKING,
    Dict,
    NamedTuple,
    overload,
)
from typing_extensions import Literal
import urllib
import urllib.request
from urllib.parse import unquote, urljoin, urlparse, urlsplit
import ssl
import certifi
import git
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.nodes import ScalarNode
from ruamel.yaml.representer import RepresenterError, SafeRepresenter
from ruamel.yaml.constructor import ConstructorError

from .lock import Lock

from .util import (
    JsonValue,
    UnfurlBadDocumentError,
    UnfurlSchemaError,
    path_startswith,
    to_bytes,
    to_text,
    sensitive_str,
    sensitive_bytes,
    sensitive_dict,
    sensitive_list,
    unique_name,
    wrap_sensitive_value,
    UnfurlError,
    find_schema_errors,
    get_base_dir,
)
from .merge import (
    patch_dict,
    expand_doc,
    make_map_with_base,
    find_anchor,
    lookup_path,
    _cache_anchors,
    restore_includes,
    Includes,
    Path as MergePath,
)
from .repo import (
    Repo,
    RepoView,
    add_user_to_url,
    normalize_git_url_hard,
    sanitize_url,
    split_git_url,
    memoized_remote_tags,
)
from .packages import (
    Package,
    PackageSpec,
    ProxiedRepo,
    UnfurlPackageUpdateNeeded,
    extract_package,
    find_canonical,
    get_package_from_url,
    get_package_id_from_url,
    resolve_package,
    is_semver,
    normalize_url,
    version_from_tag,
)
from . import DEFAULT_CLOUD_SERVER

from .logs import getLogger
from toscaparser.common.exception import URLException, ExceptionCollector
from toscaparser.utils.gettextutils import _
import toscaparser.imports
import tosca.loader
from tosca import WritePolicy, yaml_path_for, python_path_for
from toscaparser.repositories import Repository
from toscaparser.elements.interfaces import OperationDef

from ansible.parsing.vault import VaultLib, VaultSecret
from ansible.parsing.yaml.objects import AnsibleMapping, AnsibleUnicode, AnsibleSequence
from ansible.parsing.yaml.dumper import AnsibleDumper
from ruamel.yaml.scalarstring import (
    DoubleQuotedScalarString,
    FoldedScalarString,
    LiteralScalarString,
    PlainScalarString,
    SingleQuotedScalarString,
)
from toscaparser.elements.portspectype import PortSpec
import yaml as pyyaml
from .result import quoted_dict
from ansible.utils.unsafe_proxy import AnsibleUnsafeText, AnsibleUnsafeBytes
from time import perf_counter
from jinja2.runtime import DebugUndefined

from .util import validate_tosca_def

if TYPE_CHECKING:
    from .manifest import Manifest
    from .localenv import LocalEnv

logger = getLogger("unfurl")

try:
    from .solver import solve_topology
except ImportError:
    solve_topology = None  # type: ignore
    logger.warning(
        "Failed to import the unfurl._rust extension, topology inference is disabled."
    )
    logger.debug("solver import error:", exc_info=True)

yaml_perf = 0.0

CLEARTEXT_VAULT = VaultLib(secrets=[("cleartext", b"")])


_warned_no_rust_loader = False


def rust_yaml_enabled() -> bool:
    """Whether loads go through the Rust loader: unless ``UNFURL_RUST_YAML=0``,
    when ``unfurl._rust`` is built with it. Warns once per process when the
    extension lacks the loader."""
    global _warned_no_rust_loader
    if os.getenv("UNFURL_RUST_YAML") == "0":
        return False
    try:
        from . import _rust

        present = hasattr(_rust, "load_yaml")
    except ImportError:
        present = False
    if not present:
        if not _warned_no_rust_loader:
            _warned_no_rust_loader = True
            logger.warning(
                "Loading YAML with ruamel: the unfurl._rust extension lacks the Rust "
                "YAML loader; rebuild it (python setup.py build_rust)"
            )
        return False
    return True


FileStamps = Dict[str, Optional[Tuple[int, int]]]
"""Files' modification times and sizes, or None for a file that doesn't exist."""


def stamp_files(paths: Iterable[str]) -> FileStamps:
    stamps: FileStamps = {}
    for path in paths:
        try:
            info = os.stat(path)
        except OSError:
            stamps[path] = None
        else:
            stamps[path] = (info.st_mtime_ns, info.st_size)
    return stamps


def files_changed(stamps: FileStamps) -> bool:
    """Whether a file was changed, created or deleted since ``stamp_files()``."""
    return stamp_files(stamps) != stamps


def _is_generated(path: str) -> bool:
    """Whether the file at ``path`` was generated, as a conversion from Python is."""
    try:
        with open(path) as f:
            return WritePolicy.is_auto_generated(f.read(len("# Generated by ")))
    except OSError:
        return False


def is_inside(path: str, root: str) -> bool:
    """Whether ``path`` resolves to somewhere inside ``root``."""
    root = root.rstrip("/")
    if root.endswith(("/.unfurl", "/_unfurl")) and not os.path.exists(
        os.path.join(root, ".git")
    ):
        # a project kept in its repository's .unfurl directory can reach the
        # rest of the repository; a working tree named _unfurl is its own top
        root = os.path.dirname(root)

    # Accept if either the un-resolved (abspath) form or the symlink-resolved
    # (realpath) form of `path` is inside `root`. Comparing abspaths preserves
    # the case where a symlink inside the project points outside it (user
    # intent: still inside). Comparing realpaths handles cases like macOS
    # /tmp vs /private/tmp where one side is a symlink to the other.
    full_path = os.path.join(root, path)  # if path is absolute, root is ignored
    for resolver in (os.path.abspath, os.path.realpath):
        if not os.path.relpath(resolver(full_path), resolver(root)).startswith(".."):
            return True
    return False


_DECLINED = object()


def _rust_tags(constructor) -> Dict[str, Callable[[str], object]]:
    """The functions the Rust loader calls for tagged scalars: today's vault
    constructors and ruamel's timestamp constructor, on ``constructor``."""

    def node(tag: str, text: str) -> ScalarNode:
        return ScalarNode(tag, text)

    return {
        "!vault": lambda text: construct_vault(constructor, node("!vault", text)),
        "!vault-json": lambda text: construct_vaultjson(
            constructor, node("!vault-json", text)
        ),
        "!vault-binary": lambda text: construct_vaultbinary(
            constructor, node("!vault-binary", text)
        ),
        "!!timestamp": lambda text: constructor.construct_yaml_timestamp(
            node("tag:yaml.org,2002:timestamp", text)
        ),
    }


def _load_with_rust(
    yaml, text: str, path: Optional[str], expand_aliases: bool = False
) -> object:
    """``text`` loaded by the Rust loader, as ruamel would load it, or
    ``_DECLINED`` when it isn't enabled (``UNFURL_RUST_YAML=1``) or declines
    the document. ``expand_aliases`` copies each alias's value in place and
    applies ``<<``, instead of declining; a document that's saved can't use it."""
    if not rust_yaml_enabled():
        return _DECLINED
    from ._rust import YamlUnsupported, load_yaml as rust_load_yaml

    try:
        return rust_load_yaml(
            text,
            path,
            CommentedMap,
            CommentedSeq,
            _rust_tags(yaml.constructor),
            expand_aliases,
        )
    except YamlUnsupported as e:
        reason, detail = (list(e.args) + ["", ""])[:2]
        logger.debug(
            "loading %s with ruamel: the Rust loader declined it (%s: %s)",
            path,
            reason,
            detail,
        )
        return _DECLINED


def _parse_for_save(text: str) -> CommentedMap:
    """ruamel's round-trip tree for ``text``, with vault values left redacted
    rather than decrypted a second time."""
    vault = UnfurlVaultLib(secrets=None)
    vault.skip_decode = True
    doc = make_yaml(vault).load(io.StringIO(text))
    if not isinstance(doc, CommentedMap):
        # the Rust loader gave a mapping for this text, so ruamel should too
        raise UnfurlError(
            f"expected a mapping parsing for a save, found {type(doc).__name__}"
        )
    return doc


def _reorder_like(tree: object, model: object) -> None:
    """Put each mapping's keys in ``tree`` in the order of ``model``'s, as a
    tree replaced wholesale would have them; patch_dict keeps a key where it
    was and appends new ones. Moving a key keeps its comments: ruamel keeps
    them by key in ``ca.items``."""
    if isinstance(tree, CommentedMap) and isinstance(model, Mapping):
        order = [key for key in model if key in tree]
        if list(tree)[: len(order)] != order:
            for key in order:
                tree.move_to_end(key)
        for key in order:
            _reorder_like(tree[key], model[key])
    elif isinstance(tree, list) and isinstance(model, list):
        for item, model_item in zip(tree, model):
            _reorder_like(item, model_item)


def _parse_in_background(text: str) -> "Future[CommentedMap]":
    """``_parse_for_save(text)`` on a daemon thread."""
    future: "Future[CommentedMap]" = Future()

    def run() -> None:
        try:
            future.set_result(_parse_for_save(text))
        except BaseException as e:
            future.set_exception(e)

    threading.Thread(target=run, name="unfurl-save-parse", daemon=True).start()
    return future


def load_yaml(yaml, stream, path=None, readonly: bool = False, may_save: bool = True):
    """Parse ``stream``. ``may_save=False`` says the document is never written
    back, so it can be loaded without ruamel's round-trip tree, as a
    ``readonly`` load is. Those go through the Rust loader when it's enabled;
    everything else, and anything it declines, through ruamel."""
    global yaml_perf
    start_time = perf_counter()
    rust_first = (readonly or not may_save) and rust_yaml_enabled()
    doc: object = _DECLINED
    if rust_first:
        if not isinstance(stream, str):
            stream = stream.read()  # a file or a url's response
            if isinstance(stream, bytes):
                stream = stream.decode("utf-8")
        doc = _load_with_rust(
            yaml, stream, path, expand_aliases=readonly or not may_save
        )
    if doc is _DECLINED:
        if path and isinstance(stream, str):
            stream = io.StringIO(stream)
            stream.name = path
        doc = yaml.load(stream)
    yaml_perf += perf_counter() - start_time
    return doc


def _use_clear_text(vault):
    clear_id = CLEARTEXT_VAULT.secrets[0][0]
    return vault.secrets and all(s[0] == clear_id for s in vault.secrets)


def represent_undefined(dumper, data):
    msg = f"cannot represent an object: <{data}> of type {type(data)}"
    if isinstance(data, DebugUndefined):
        return dumper.represent_scalar("tag:yaml.org,2002:str", repr(msg))
    else:
        raise RepresenterError(msg)


class UndecryptedStr(str):
    """What an encrypted value loads as if it isn't decrypted: the text
    ``<<REDACTED>>``, with the encrypted text to save it with."""

    tag: str
    encrypted: str

    def __new__(cls, tag: str, encrypted: str) -> "UndecryptedStr":
        self = super().__new__(cls, sensitive_str.redacted_str)
        self.tag = tag
        self.encrypted = encrypted
        return self

    def __reduce__(self) -> Tuple[Type["UndecryptedStr"], Tuple[str, str]]:
        return UndecryptedStr, (self.tag, self.encrypted)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, UndecryptedStr):
            return self.encrypted == other.encrypted
        return super().__eq__(other)

    def __ne__(self, other: object) -> bool:
        return not self == other

    __hash__ = str.__hash__


def represent_undecrypted(dumper, data):
    if getattr(dumper.vault, "skip_decode", False):
        return dumper.represent_scalar(data.tag, data.encrypted, style="|")
    return SafeRepresenter.represent_str(dumper, str(data))


def _represent_sensitive(dumper, data, tag):
    if dumper.vault.secrets:
        b_ciphertext = dumper.vault.encrypt(data)
        return dumper.represent_scalar(tag, b_ciphertext.decode(), style="|")
    else:
        return dumper.represent_scalar(
            "tag:yaml.org,2002:str", sensitive_str.redacted_str
        )


def represent_sensitive_str(dumper, data):
    if _use_clear_text(dumper.vault):
        return SafeRepresenter.represent_str(dumper, data)
    return _represent_sensitive(dumper, data, "!vault")


def represent_sensitive_list(dumper, data):
    if _use_clear_text(dumper.vault):
        return SafeRepresenter.represent_list(dumper, data)
    return _represent_sensitive(dumper, json.dumps(data, sort_keys=True), "!vault-json")


def represent_sensitive_dict(dumper, data):
    if _use_clear_text(dumper.vault):
        return SafeRepresenter.represent_dict(dumper, data)
    return _represent_sensitive(dumper, json.dumps(data, sort_keys=True), "!vault-json")


def represent_sensitive_bytes(dumper, data):
    if _use_clear_text(dumper.vault):
        return SafeRepresenter.represent_binary(dumper, data)
    return _represent_sensitive(dumper, data, "!vault-binary")


def _construct_vault(constructor, node, tag):
    value = constructor.construct_scalar(node)
    if getattr(constructor.vault, "skip_decode", False):
        return UndecryptedStr(tag, value)
    if not constructor.vault.secrets:
        raise ConstructorError(
            context=None,
            context_mark=None,
            problem=f"found {tag} but no vault password provided",
            problem_mark=node.start_mark,
            note=None,
        )
    return value


def construct_vault(constructor, node):
    value = _construct_vault(constructor, node, "!vault")
    if isinstance(value, UndecryptedStr):
        return value
    cleartext = to_text(constructor.vault.decrypt(value))
    return sensitive_str(cleartext)


def construct_vaultjson(constructor, node):
    value = _construct_vault(constructor, node, "!vault-json")
    if isinstance(value, UndecryptedStr):
        return value
    cleartext = to_text(constructor.vault.decrypt(value))
    return wrap_sensitive_value(json.loads(cleartext))


def construct_vaultbinary(constructor, node):
    value = _construct_vault(constructor, node, "!vault-binary")
    if isinstance(value, UndecryptedStr):
        return value
    cleartext = constructor.vault.decrypt(value)
    return sensitive_bytes(cleartext)




def _represent_string(style: Optional[str]) -> Callable[[AnsibleDumper, str], pyyaml.ScalarNode]:
    """Write a string in ``style``, or a multi-line one double-quoted."""

    def represent(dumper: AnsibleDumper, data: str) -> pyyaml.ScalarNode:
        chosen = style if style is not None or "\n" not in data else '"'
        # libyaml's emitter only takes an exact str
        return dumper.represent_scalar("tag:yaml.org,2002:str", str.__str__(data), style=chosen)

    return represent


# Ansible's dumper can't represent these, so registering them only replaces an error
for _scalar_cls, _style in (
    (PlainScalarString, None),
    (DoubleQuotedScalarString, '"'),
    (SingleQuotedScalarString, "'"),
    (LiteralScalarString, "|"),
    (FoldedScalarString, ">"),
):
    AnsibleDumper.add_representer(_scalar_cls, _represent_string(_style))
for _map_cls in (quoted_dict, PortSpec):
    AnsibleDumper.add_representer(_map_cls, AnsibleDumper.represent_dict)


class TemplateYamlDumper(AnsibleDumper):
    """The dumper for templates' yaml filters: multi-line strings double-quoted, sensitive values in clear text."""


for _str_cls in (str, AnsibleUnsafeText, sensitive_str, UndecryptedStr):
    TemplateYamlDumper.add_representer(_str_cls, _represent_string(None))
TemplateYamlDumper.add_representer(sensitive_dict, AnsibleDumper.represent_dict)
TemplateYamlDumper.add_representer(sensitive_list, AnsibleDumper.represent_list)


class _ReusableYAML(YAML):
    """A YAML object that can still dump after a dump failed."""

    def dump_all(self, documents, stream, *, transform=None):
        try:
            return super().dump_all(documents, stream, transform=transform)
        except BaseException:
            # ruamel.yaml only resets these when a dump succeeds
            self._output = None
            self._context_manager = None
            for name in ("_serializer", "_emitter"):
                self.__dict__.pop(name, None)
            self.representer.represented_objects = {}
            self.representer.object_keeper = []
            self.representer.alias_key = None
            raise


def make_yaml(vault=None):
    if not vault:
        vault = VaultLib(secrets=None)
    yaml = _ReusableYAML()
    yaml.preserve_quotes = True  # type:ignore[assignment]

    # monkey patch for better error message
    yaml.representer.represent_undefined = represent_undefined
    yaml.representer.add_representer(None, represent_undefined)

    yaml.constructor.vault = vault
    yaml.constructor.add_constructor("!vault", construct_vault)
    yaml.constructor.add_constructor("!vault-json", construct_vaultjson)
    yaml.constructor.add_constructor("!vault-binary", construct_vaultbinary)

    yaml.representer.vault = vault
    # write out <<REDACTED>> or encrypt depending on vault.secrets
    yaml.representer.add_representer(sensitive_str, represent_sensitive_str)
    yaml.representer.add_representer(sensitive_dict, represent_sensitive_dict)
    yaml.representer.add_representer(sensitive_list, represent_sensitive_list)
    yaml.representer.add_representer(sensitive_bytes, represent_sensitive_bytes)
    yaml.representer.add_representer(UndecryptedStr, represent_undecrypted)

    yaml.representer.add_representer(AnsibleUnsafeText, SafeRepresenter.represent_str)
    yaml.representer.add_representer(
        AnsibleUnsafeBytes, SafeRepresenter.represent_binary
    )
    yaml.representer.add_representer(AnsibleUnicode, SafeRepresenter.represent_str)
    yaml.representer.add_representer(AnsibleSequence, SafeRepresenter.represent_list)
    yaml.representer.add_representer(AnsibleMapping, SafeRepresenter.represent_dict)
    return yaml


yaml = make_yaml()
cleartext_yaml = make_yaml(CLEARTEXT_VAULT)


class UnfurlVaultLib(VaultLib):
    skip_decode = False


def make_vault_lib(
    passwordBytes: Union[str, bytes], vaultId="default"
) -> Optional[VaultLib]:
    if passwordBytes:
        if isinstance(passwordBytes, str):
            passwordBytes = to_bytes(passwordBytes)
        vault_secrets = [(vaultId, VaultSecret(passwordBytes))]
        return VaultLib(secrets=vault_secrets)
    return None


def make_vault_lib_ex(secrets: List[Tuple[str, Union[str, bytes]]]) -> VaultLib:
    vault_secrets = []
    for vaultId, passwordBytes in secrets:
        if isinstance(passwordBytes, str):
            passwordBytes = to_bytes(passwordBytes)
        vault_secrets.append((vaultId, VaultSecret(passwordBytes)))
    return VaultLib(secrets=vault_secrets)


def urlopen(url):
    return urllib.request.urlopen(
        url, context=ssl.create_default_context(cafile=certifi.where())
    )


def get_tags_from_proxy(
    url: str, pattern: str = "*", proxy_url=None
) -> Optional[List[str]]:
    base_url = ProxiedRepo.get_proxy_url(url)
    if not base_url:
        return None

    try:
        logger.debug(
            "Getting remote tags from proxy for: %s",
            url,
        )
        proxy = f"{base_url}@v/list"
        tags = urlopen(proxy).read().decode("utf8").splitlines()
        if pattern != "*":
            tags = [tag for tag in tags if fnmatch.fnmatch(tag, pattern)]

        def version_sort(tag):
            version = tag.partition("-")
            # sort so tags with pre-release string go before those without
            return (version[0], not version[1], version[2])

        tags.sort(key=version_sort, reverse=True)
        return tags
    except Exception as err:
        logger.warning(
            "Couldn't get remote tags from proxy for package %s: %s",
            url,
            err,
        )
        return None


def _resolve_fragment(document: Any, fragment: str) -> Any:
    """Resolve a JSON pointer fragment within a document.

    This replaces the deprecated RefResolver.resolve_fragment() method.
    Navigates through nested dictionaries/lists using the fragment path.

    Args:
        document: The document to navigate (dict or list)
        fragment: A path like "definitions/foo" or "items/0"

    Returns:
        The value at the fragment path

    Raises:
        KeyError: If the path doesn't exist
    """
    # based on deprecated jsonschema.RefResolver.resolve_fragment
    # Split the fragment path and navigate through the document
    fragment = fragment.lstrip("/")

    if not fragment:
        return document

    # Resolve via path
    parts = unquote(fragment).split("/")
    for part in parts:
        part = part.replace("~1", "/").replace("~0", "~")

        if isinstance(document, Sequence):
            try:
                part = int(part)  # type: ignore
            except ValueError:
                pass
        try:
            document = document[part]
        except (KeyError, IndexError, TypeError, LookupError):
            raise KeyError(
                f"Unresolvable JSON pointer: {fragment!r}",
            )

    return document


# context for the resolved url or local path: is_file, repo_view, base url or path, file_name
ImportResolver_Context = Tuple[bool, Optional[RepoView], str, str]


def match_namespace(packages: str, namespace_id: str):
    for p in packages.split():
        if fnmatch.fnmatch(namespace_id, p):
            start, sep, end = p.partition("*")
            return start or "global"
    return ""


class ImportResolver(toscaparser.imports.ImportResolver):
    """
    This class is used to resolve imports and artifacts by the YAML TOSCA parser and by the Python import loader.

    Each imported service template can contain TOSCA repository definitions and its corresponding namespace maintains a list of repositories in its scope,
    so it is okay if imports declare different repositories with the same name.

    However, Python package names are global to the app so Python imports like ``tosca_repositories.<repository name>`` will resolve to the latest TOSCA repository registered with that name.
    Therefore, it is recommended that public blueprints give repositories unique names.
    """

    # actually clone of repositories happens in _resolve_repo_to_path()

    _safe_mode: bool = False

    def __init__(
        self,
        manifest: "Manifest",
        ignoreFileNotFound=False,
        expand=False,
        config: Optional[Dict[str, Any]] = None,
        local_env: Optional["LocalEnv"] = None,
    ):
        self.manifest = manifest
        self.ignoreFileNotFound = ignoreFileNotFound
        self.yamlloader = manifest.loader if manifest else None
        self.expand = expand
        self.config = config or {}
        self._local_env = local_env
        if manifest:
            assert not local_env
            self.solve_topology = self._solve_topology
        else:
            self.solve_topology = solve_topology
        self.readonly = bool(self.local_env and self.local_env.readonly)
        self.importslist: Optional[List[Union[str, Dict]]] = None
        # memo for _find_repoview_from_path; keyed by (id(manifest.repositories), base)
        self._repoview_by_path_cache: Dict[Tuple[int, str], Optional[RepoView]] = {}

    def _solve_topology(self, topology_template):
        assert self.manifest
        if solve_topology is not None:
            constrain_required = not is_semver(
                self.manifest.apiVersion[len("unfurl/") :]
            )  # original version needs this
            return solve_topology(
                topology_template, self.manifest.resolve_select, constrain_required
            )
        else:
            for node_template in topology_template.node_templates.values():
                if "select" in node_template.directives:
                    self.manifest.resolve_select(node_template)

    GLOBAL_NAMESPACE_PACKAGES = os.getenv(
        "UNFURL_GLOBAL_NAMESPACE_PACKAGES",
        "unfurl.cloud/onecommons/unfurl-types* gitlab.com/onecommons/unfurl-types*",
    )

    @property
    def local_env(self) -> Optional["LocalEnv"]:
        return self.manifest.localEnv if self.manifest else self._local_env

    def __getstate__(self):
        state = self.__dict__.copy()
        state["yamlloader"] = None
        state["_local_env"] = None
        return state

    def get_safe_mode(self) -> bool:
        return tosca.loader.get_safe_mode(
            (self.manifest and self.manifest.safe_mode) or self._safe_mode
        )

    @contextmanager
    def in_safe_mode(self) -> Iterator[None]:
        saved, self._safe_mode = self._safe_mode, True
        try:
            yield
        finally:
            self._safe_mode = saved

    def load_imports(
        self,
        importsLoader: toscaparser.imports.ImportsLoader,
        importslist: List[Union[str, Dict]],
    ):
        try:
            self.importslist = importslist
            while True:
                try:
                    return super().load_imports(importsLoader, importslist)
                except UnfurlPackageUpdateNeeded:
                    pass  # reload
        finally:
            self.importslist = None

    def find_matching_node(self, relTpl, req_name, req_def):
        if self.manifest and self.manifest.tosca:
            return self.manifest.tosca.find_matching_node(relTpl, req_name, req_def)
        else:
            return super().find_matching_node(relTpl, req_name, req_def)

    def find_implementation(self, op: OperationDef) -> Optional[Dict[str, Any]]:
        from .planrequests import _get_config_spec_args_from_implementation
        from . import (
            configurators,
        )  # need to import configurators to get short names  # noqa: F401
        from .spec import NodeSpec

        inputs = op.inputs if op.inputs is not None else {}
        node = None
        if self.manifest:
            if not op._source:
                op._source = self.manifest.get_base_dir()
            if self.manifest.tosca and self.manifest.tosca.topology:
                if op.node_template:
                    node_template = op.node_template
                else:
                    ntype = op.ntype.type if op.ntype else "tosca:Root"
                    topology = self.manifest.tosca.topology.topology_template
                    nname = f"_{ntype}"
                    node_template = topology.add_node_template(
                        nname, dict(type=ntype, imported="ignore")
                    )
                    del topology.node_templates[nname]
                node = NodeSpec(node_template, self.manifest.tosca.topology)
        kw = _get_config_spec_args_from_implementation(
            op,
            inputs,
            node,
            None,
            False,
            self.get_safe_mode(),
            False,
            root=self.manifest.rootResource if self.manifest else None,
        )
        if kw and kw.get("load_error"):
            return None
        return cast(Optional[Dict[str, Any]], kw)

    def _match_repoview(
        self, name: str, tpl: Optional[Dict[str, Any]]
    ) -> Optional[RepoView]:
        if not self.manifest:
            return None
        if tpl:  # match by url
            # normalize_git_url_hard removes the fragment
            url = tpl["url"]
            package = get_package_from_url(url)
            if package:
                PackageSpec.update_package(self.manifest.package_specs, package)
                url = package.url
            url = normalize_git_url_hard(url)
        else:
            url = None
        candidate = None
        for repo_name, repo_view in self.manifest.repositories.items():
            if url:  # match by url
                if url == normalize_git_url_hard(repo_view.url):
                    # XXX repo_view.revision == tpl.get("revision")
                    candidate = repo_view
            if candidate or not url:
                if repo_name == name or repo_view.python_name == name:
                    break
        else:
            if candidate:  # use candidate even though name didn't match
                repo_view = candidate
            else:
                return None  # no match
        self._resolve_repoview(repo_view)
        return repo_view

    def find_repository_path(
        self,
        name: str,
        tpl: Optional[Dict[str, Any]] = None,
        base_path: Optional[str] = None,
    ) -> Optional[str]:
        "Called by tosca.loader to resolve the location of tosca_repositories python packages"
        repo_view = self._match_repoview(name, tpl)
        if not repo_view:
            return self._check_existing_tosca_repository_path(name, base_path, tpl)

        return self._get_link_to_repo(repo_view, base_path, name)

    def _check_existing_tosca_repository_path(
        self, name: str, base_path: Optional[str], tpl: Optional[Dict[str, Any]]
    ) -> Optional[str]:
        service_template_basedir = base_path or (self.manifest and self.manifest.project_base_path) or None
        if not service_template_basedir:
            return None
        path = os.path.join(service_template_basedir, "tosca_repositories", name)
        if os.path.isdir(path):
            logger.debug(
                "Could not find a repository for '%s', using existing path: %s",
                name,
                path,
            )
            return path
        logger.warning("Could not find a repository for '%s' (%s)", name, tpl)
        return None

    def patch_template(
        self,
        module: ModuleType,
        template_name: str,
        patch: Optional[tosca.ToscaType] = None,
    ) -> Optional[tosca.ToscaType]:
        if not self.manifest:
            return None
        if patch:
            obj = getattr(module, template_name)
            if not isinstance(obj, tosca.ToscaType):
                return None
            obj.patch(patch)
            # use os.path.realpath() to resolve symlinks
            self.manifest._patched_templates[
                (os.path.realpath(tosca.loader.get_module_path(module))), template_name
            ] = obj
            return obj
        else:
            # use os.path.realpath() to resolve symlinks
            key = (
                os.path.realpath(tosca.loader.get_module_path(module)),
                template_name,
            )
            return self.manifest._patched_templates.get(key)

    def _get_link_to_repo(
        self, repo_view: RepoView, base_path: Optional[str], name: str = ""
    ) -> Optional[str]:
        project_base_path = self.manifest.project_base_path
        # this will clone the repo if needed:
        self._resolve_repo_to_path(repo_view, project_base_path, "")
        assert repo_view.repo
        # # XXX this will use the wrong RepoView if url has path fragment
        if not repo_view.name:
            repo_view.repository.name = name
        local_env = self.manifest.localEnv
        # the ensemble's own copy is linked from its folder, so the shared link is left alone
        ensemble_link_base = local_env and local_env.link_base_for(repo_view.repo)
        link_name, target_path = repo_view.get_link(
            ensemble_link_base or base_path or project_base_path
        )
        if link_name:
            return target_path
        return None

    @overload
    def get_repository(
        self, name: str, tpl: None, unique: Literal[False] = False
    ) -> Optional[Repository]: ...

    @overload
    def get_repository(
        self, name: str, tpl: dict, unique: bool = False
    ) -> Repository: ...

    def get_repository(
        self, name: str, tpl: Optional[dict] = None, unique: bool = False
    ) -> Optional[Repository]:
        # this is called by ToscaTemplate.repositories getter
        # may modify tpl
        if self.manifest:
            if not unique and name in self.manifest.repositories:
                # don't create another Repository instance
                return self.manifest.repositories[name].repository
            else:
                name = unique_name(name, self.manifest.repositories)

        if tpl is None:
            return None

        return self._create_repository(name, tpl)

    def _create_repository(self, name: str, tpl: dict) -> Repository:
        # called by add_repository() and get_repository()
        if not name:
            raise UnfurlError(
                f'invalid repository "{name}": definition {tpl} is type {type(tpl)}, not a map or string'
            )
        if isinstance(tpl, dict):
            if "url" in tpl:
                url = tpl["url"]
                if (
                    "://" not in url and "@" in url
                ):  # scp style used by git: user@server:project.git
                    # convert to ssh://user@server/project.git
                    url = "ssh://" + url.replace(":", "/", 1)
                tpl["url"] = url

            if tpl.get("credential") and not self.get_safe_mode():
                credential = tpl["credential"]
                # support expressions to resolve credential secrets
                if self.manifest and self.manifest.rootResource:
                    from .eval import map_value

                    tpl["credential"] = map_value(
                        credential, self.manifest.rootResource
                    )
                elif self.local_env:
                    # we're including or importing before we finished initializing
                    context = self.local_env.get_context(self.config.get("environment"))
                    tpl["credential"] = self.local_env.map_value(
                        credential, cast(dict, context.get("variables"))
                    )
                tpl["credential"] = wrap_sensitive_value(tpl["credential"])
        elif isinstance(tpl, str):
            tpl = dict(url=tpl)
        else:
            raise UnfurlError(
                f'invalid repository "{name}": definition {tpl} is type {type(tpl)}, not a map or string'
            )
        return Repository(name, tpl)

    def _compare_repository_urls(self, r_url: str, url: str) -> Tuple[bool, str, str]:
        # return True if urls are equivalent, False otherwise
        if r_url != url:
            r_url = normalize_url(r_url)
            url = normalize_url(url)
            if r_url != url:
                return False, r_url, url
        return True, "", ""

    def add_repository(self, name: str, tpl: dict) -> Repository:
        # called by tosca.Repository.__init__() register itself
        if not self.manifest:
            return self.get_repository(name, tpl)
        repo: Optional[RepoView] = self.manifest.repositories.get(name)
        if repo:
            eq, existing_url, new_url = self._compare_repository_urls(
                repo.repository.url, tpl["url"]
            )
            if eq:
                return repo.repository
            # url doesn't match, rename existing before its replaced
            if existing_url not in self.manifest.repositories:
                self.manifest.repositories[existing_url] = repo
                logger.warning("replacing repository %s with %s", name, new_url)
                logger.debug(
                    "renaming existing repository %s to %s", name, existing_url
                )
        repository = self._create_repository(name, tpl)
        self.manifest.repositories[name] = RepoView(repository, None, "")
        logger.debug("adding repository %s", name)
        return repository

    def get_repository_url(
        self,
        importsLoader,
        repository_name,
        source_info: Optional[toscaparser.imports.SourceInfo] = None,
    ) -> str:
        # if source_info is provided, return a namespace id, otherwise return the url or file path for the repository or ensemble root
        if repository_name:
            if self.manifest and repository_name not in importsLoader.repositories:
                importsLoader.repositories[repository_name] = (
                    self.manifest.repositories[repository_name].repository.tpl
                )
            url = super().get_repository_url(importsLoader, repository_name)
        else:
            if self.manifest:
                if self.manifest.repo:
                    url = self.manifest.repo.get_url_with_path(
                        self.manifest.get_base_dir(), True
                    )
                else:
                    url = self.manifest.path or ""
            else:
                url = ""
        if source_info:
            return self._get_namespace_from_source_info(url, source_info)
        else:
            return url

    def _get_namespace_from_source_info(
        self, url, source_info: toscaparser.imports.SourceInfo
    ) -> str:
        # url is ignored if source_info has a path that can be resolved to a repository, otherwise url is used as the namespace id
        # may update source_info with "file" and "namespace_uri"
        from .graphql import get_namespace_id

        path = source_info["path"]
        if path and not toscaparser.imports.is_url(path):
            # handle case were type was ?include-d not imported
            repo_view = self._find_repoview_from_path(path)
            if repo_view:
                url = repo_view.url
                relfile = os.path.normpath(
                    Path(source_info["path"]).relative_to(repo_view.working_dir)
                )
                if relfile != ".":
                    source_info["file"] = relfile
        namespace_id = get_namespace_id(url, source_info)
        if self.manifest and self.manifest.package_specs:
            canonical = urlparse(DEFAULT_CLOUD_SERVER).hostname
            if canonical:
                namespace_id = find_canonical(
                    self.manifest.package_specs, canonical, namespace_id
                )

        explicit_namespace = match_namespace(
            self.GLOBAL_NAMESPACE_PACKAGES, namespace_id
        )
        if explicit_namespace:
            namespace_id = explicit_namespace
            source_info["namespace_uri"] = explicit_namespace
        return namespace_id

    confine_user_paths = True

    def _has_path_escaped_relative(self, path, repository_name="") -> bool:
        if not self.confine_user_paths:
            return False
        if os.path.normpath(path).startswith("..") or os.path.isabs(path):
            msg = f'Path not allowed outside of repository {repository_name}: "{path}"'
            ExceptionCollector.appendException(ImportError(msg))
            return True
        else:
            return False

    def _is_local_repository_allowed(self, path: str) -> bool:
        """Whether an absolute local repository path is acceptable in safe mode.

        A repository has to live in the project by default. The server
        overrides this: when it is configured with a local ``UNFURL_CLOUD_SERVER``
        the repositories it serves legitimately sit outside the checkout.

        Implementations must report the reason for a refusal through
        ``ExceptionCollector``, as ``_has_path_escaped_project`` does.
        """
        return not self._has_path_escaped_project(path)

    def _has_path_escaped_base(self, path: str, base: Optional[str]) -> bool:
        if not self.confine_user_paths:
            return False
        if not base:
            # can be None if resolve_url() is called through the API or for a repository url
            return self._has_path_escaped_project(path)
        if is_inside(path, base):
            return False
        msg = f'Path not allowed outside of repository or document root "{os.path.abspath(base)}": "{path}"'
        ExceptionCollector.appendException(ImportError(msg))
        return True

    def _in_place_path(self, repo_view: RepoView, base: str) -> str:
        """The directory a ``#HEAD`` package rule set ``repo_view`` to use in place, or "" (always "" in safe mode)."""
        if not repo_view.package or self.get_safe_mode():
            return ""
        path = repo_view.package.local_path
        if path:
            return os.path.abspath(os.path.join(base, path))
        return ""

    def _has_path_escaped_project(self, path) -> bool:
        if not self.confine_user_paths:
            return False

        # user supplied path can't be outside of the project or the home project.
        if self.local_env and self.local_env.project:
            if is_inside(path, os.path.dirname(__file__)):
                # special case for built-in "unfurl" repository
                return False
            if not is_inside(path, self.local_env.project.projectRoot) and (
                not self.local_env.homeProject
                or not is_inside(path, self.local_env.homeProject.projectRoot)
            ):
                msg = f'Path "{os.path.abspath(path)}" not allowed outside of project: "{self.local_env.project.projectRoot}"'
                if self.local_env.homeProject:
                    msg += (
                        f' or home project: "{self.local_env.homeProject.projectRoot}"'
                    )
                ExceptionCollector.appendException(ImportError(msg))
                return True
        return False

    def _find_repoview_by_url(self, git_url: str) -> Optional[RepoView]:
        """Find an already resolved repository by its current or its declared url."""
        if not self.manifest:
            return None
        normalized = normalize_git_url_hard(git_url)
        candidate = None
        for repo_view in self.manifest.repositories.values():
            urls = [repo_view.url]
            if repo_view.original_url:
                urls.append(repo_view.original_url)
            if not any(
                normalize_git_url_hard(split_git_url(u)[0]) == normalized for u in urls
            ):
                continue
            if repo_view.repo:
                return repo_view
            candidate = repo_view  # keep looking for one that was cloned
        return candidate

    def _find_repoview(self, url: str) -> RepoView:
        git_url, path, revision = split_git_url(url)  # we only support git urls
        assert self.local_env
        repo_view, resolved_url, exact = self.local_env._find_repo(git_url, revision)
        if repo_view is None:
            # a package rule may have rewritten the url this was cloned from
            found = self._find_repoview_by_url(git_url)
            if found is not None:
                return found
            # repo wasn't not found, resolved_url is the git_url (with credentials possibly applied)
            # create new RepoView for this url
            name = Repo.get_path_for_git_repo(resolved_url, name_only=True)
            repository = self.get_repository(name, dict(url=resolved_url), True)
            repo_view = RepoView(repository, None)
        return repo_view

    def _resolve_repo_to_path(
        self,
        repo_view: RepoView,
        base: str,
        file_name: str,
    ) -> str:
        # XXX lock_to_commit not implemented, currently used to indicate the lock have a tag
        # commit = repo_view.package.lock_to_commit if repo_view.package else ""
        bare = False  # not supported yet
        in_place = "" if repo_view.repo else self._in_place_path(repo_view, base)
        if in_place:
            in_place_repo = Repo.find_containing_repo(in_place)
            if in_place_repo:
                repo_view.repo = in_place_repo
                repo_view.path = os.path.relpath(in_place, in_place_repo.working_dir)
                if repo_view.path == ".":
                    repo_view.path = ""
        if not repo_view.repo:
            # calls LocalEnv.find_or_create_working_dir()
            # XXX coalesce repoviews
            if self.manifest:
                repo, _created = self.manifest.find_or_clone_repo(repo_view, base)
            else:
                repo = None
            if repo:
                repo_view.repo = repo
            else:
                raise UnfurlError(
                    "Could not resolve git URL: " + repo_view.as_git_url(True)
                )
        assert repo_view.repo
        file_path = repo_view.path
        if bare:
            path = self._get_bare_path(repo_view.repo, file_path, repo_view.revision)
        else:
            path = os.path.join(
                repo_view.repo.working_dir, file_path, file_name or ""
            ).rstrip("/")
        return path

    def get_remote_tags(self, url, pattern="*") -> Optional[List[str]]:
        if self.local_env:
            if self.local_env.overrides.get("UNFURL_SKIP_UPSTREAM_CHECK"):
                repo = self.local_env.find_repo(url)
                if repo:
                    # skip the remote if the repo exists, but go by the version
                    # tag it's at, if find_latest_semver_from_repo would take it
                    tag = repo.current_tag
                    if tag and version_from_tag(tag, pattern.rstrip("*")):
                        return [tag]
                    return None
        elif os.getenv("UNFURL_SKIP_UPSTREAM_CHECK"):
            return None
        # apply credentials to url like find_repo_from_git_url() does
        if self.manifest and self.manifest.repo:
            candidate_parts = urlsplit(self.manifest.repo.url)
            password = candidate_parts.password
            username = candidate_parts.username
        else:
            password = ""
            username = ""
            candidate_parts = None
        if password and username:
            url_parts = urlsplit(url)
            assert candidate_parts
            if (
                candidate_parts.hostname == url_parts.hostname
                and candidate_parts.port == url_parts.port
            ):
                # rewrite url to add credentials
                url = add_user_to_url(url, username, password)
        else:
            tags = get_tags_from_proxy(url, pattern)
            if tags is not None:
                return tags
        return memoized_remote_tags(url, pattern="*")

    def _moved_by_package_rule(self, repo_view: RepoView) -> bool:
        """Whether a package rule gives ``repo_view``, whose package isn't resolved yet, another url."""
        if repo_view.package is not None or not self.manifest:
            return False
        package_id, url, revision = get_package_id_from_url(repo_view.url)
        if not package_id:
            return False
        package = Package(package_id, url or "", revision)
        return any(
            spec.url and spec.matches(package) for spec in self.manifest.package_specs
        )

    def _find_repoview_from_path(self, base: str) -> Optional[RepoView]:
        assert base
        if not self.manifest:
            return None
        # Memoize per-resolver: this function is called once per TOSCA import
        # (~1000s of times for a large export), almost always with a few
        # repeated base paths.  Include the repositories dict id so the cache
        # auto-invalidates if the manifest swaps in a new dict (which does
        # happen during some loads).
        cache_key = (id(self.manifest.repositories), base)
        if cache_key in self._repoview_by_path_cache:
            return self._repoview_by_path_cache[cache_key]

        nearest = ""
        candidate = None
        for repo_view in self.manifest.repositories.values():
            if not repo_view.repo:
                if self.local_env and not self._moved_by_package_rule(repo_view):
                    # the declared revision, as the package's isn't resolved yet
                    revision = repo_view.revision_tag or repo_view.repository.revision
                    found, _, exact = self.local_env._find_repo(
                        repo_view.url, revision or None
                    )
                    # a copy at another revision is left for find_or_clone_repo()
                    if found and exact:
                        repo_view.repo = found.repo
            wd = repo_view.working_dir
            if not wd:
                continue
            if path_startswith(base, wd) and len(wd) > len(nearest):
                nearest = wd
                candidate = repo_view

        self._repoview_by_path_cache[cache_key] = candidate
        return candidate

    def _get_repo_view_for_repository(
        self,
        importsLoader: toscaparser.imports.ImportsLoader,
        repository_name: str,
    ) -> RepoView:
        existing = repo_view = self.manifest.repositories.get(repository_name)
        tpl = importsLoader.repositories.get(repository_name)
        new_url = ""
        if repo_view and tpl:
            eq, existing_url, new_url = self._compare_repository_urls(
                repo_view.repository.url, tpl["url"]
            )
            if not eq:  # check if we already added this as normalized
                repo_view = self.manifest.repositories.get(new_url)
        if not repo_view and tpl:
            repo_view = RepoView(
                self._create_repository(repository_name, tpl), None, ""
            )
            if new_url:
                self.manifest.repositories[new_url] = repo_view

        assert repo_view
        self._resolve_repoview(repo_view)  # apply package rules (idempotent)
        if existing:
            # compare again after applying package rules
            eq, normalized, _ = self._compare_repository_urls(
                repo_view.repository.url, existing.repository.url
            )
            if not eq and normalized not in self.manifest.repositories:
                # still not equal, use normalized as its name to avoid replacing existing
                self.manifest.repositories[normalized] = repo_view
                logger.debug(
                    "adding repository %s as %s to avoid replacing existing repository",
                    repository_name,
                    normalized,
                )
        else:
            self.manifest.repositories[repository_name] = repo_view
            logger.debug("adding repository %s while resolving url", repository_name)

        return repo_view

    def resolve_url(
        self,
        importsLoader: toscaparser.imports.ImportsLoader,
        base: str,
        file_name: str,
        repository_name: Optional[str],
    ) -> Tuple[Optional[str], Optional[ImportResolver_Context]]:
        """
        Resolve from a file path relative to its base or repository to an url or absolute path, along with a context.
        Called by the ImportsLoader which passes its result to load_yaml()

        base is either doc base or the repository URL. If the repository URL was a relative path, it has been resolved against the document base.
        file_name might be a relative or an absolute path

        Returns a tuple of (url_or_path, context). Absolute paths include the file name; urls won't.
        If it fails, it returns (None, None).
        """
        if toscaparser.imports.is_url(file_name):
            # Not supported: declare a repository for it instead. Rejected
            # here rather than left to fall through, because `base` (the
            # document's directory) does not apply to an url and joining
            # them yields "<doc_base>/https://example.com/types.yaml".
            msg = f'Import "{file_name}" can not be an url, declare a repository for it instead'
            ExceptionCollector.appendException(ImportError(msg))
            return None, None
        if repository_name:
            if self._has_path_escaped_relative(file_name, repository_name):
                # file_name can't be ".." or an absolute path
                return None, None
            repo_view = self._get_repo_view_for_repository(
                importsLoader, repository_name
            )
            repository_path = toscaparser.imports.normalize_path(repo_view.url)
            if not toscaparser.imports.is_url(repository_path):
                # the repository url is a local path we only want to allow those to stay in the project
                if not os.path.isabs(repository_path):
                    repository_path = os.path.join(base, repository_path)
                if self._in_place_path(repo_view, base):
                    return self._resolve_file_path(
                        repository_path, repository_path, file_name, repo_view
                    )
                # None here means its root is the project
                return self._resolve_file_path(None, repository_path, file_name)
            if self._safe_mode:
                # we can have git urls that point to local git repos
                # in safe mode, we want to make sure they don't escape the project either
                # partition on "#" to find the path (otherwise normalize_path() will treat them like an url)
                repository_path = toscaparser.imports.normalize_path(
                    repo_view.url.partition("#")[0]
                )
                if not toscaparser.imports.is_url(repository_path):
                    # the repository url is a local path
                    repository_path = os.path.join(base, repository_path)
                    if not self._is_local_repository_allowed(repository_path):
                        return None, None
        else:
            if toscaparser.imports.is_url(base):
                # a direct reference to an URL, either a direct url reference in a TOSCA import or through the API
                # (currently this shouldn't happen)
                repo_view = self._find_repoview(base)
                assert repo_view
                self._resolve_repoview(repo_view)  # apply package rules (idempotent)
            else:
                # repository_root is either the path of root template,
                # the repository url if relative to a repository,
                # or None if called through the API
                return self._resolve_file_path(
                    importsLoader.repository_root, base, file_name
                )

        repo_view.add_file_ref(file_name)
        # tosca-parser only names it in messages; loading goes through repo_view,
        # which keeps the credentials
        return sanitize_url(repo_view.url, False), (False, repo_view, base, file_name)

    def _resolve_file_path(
        self,
        repository_root: Optional[str],
        base: str,
        file_name: str,
        repo_view: Optional[RepoView] = None,
    ) -> Tuple[Optional[str], Optional[ImportResolver_Context]]:
        assert base or os.path.isabs(
            file_name
        ), f"{file_name} isn't absolute and base isn't set"
        url = os.path.join(base, file_name)
        if repository_root and toscaparser.imports.is_url(repository_root):
            # we're resolving a path inside a repository: the clone the
            # manifest loaded it from, which a package rule may have chosen
            root_view = self._find_repoview_by_url(split_git_url(repository_root)[0])
            if root_view is None or not root_view.repo:
                root_view = self._find_repoview(repository_root)
            if root_view.repo:  # so we must have resolved it before
                repository_root = root_view.working_dir
            else:
                repo = Repo.find_containing_repo(url)
                # with no repository to confine to, fall back to the project
                repository_root = repo.working_dir if repo else None
        if self._has_path_escaped_base(url, repository_root):
            return None, None
        return url, (True, repo_view, base, file_name)

    def _resolve_repoview(self, repo_view: RepoView) -> None:
        if repo_view.package is not None:
            return
        package = extract_package(repo_view)
        if not package:
            return
        locked = self.config.get("lock")  # top-level section of ensemble
        if locked:
            lock_dict = Lock.find_package(locked, self.manifest, package)
        else:
            lock_dict = None
        # need to resolve if its a package
        # if repoview.repository references a package, set the repository's url
        # and register this reference with the package
        # might raise error if version conflict
        resolve_package(
            repo_view,
            self.manifest.packages,
            self.manifest.package_specs,
            self.get_remote_tags,
            lock_dict,
        )

    def resolves_files_in(self, repository_name: str) -> bool:
        """Whether resolve_to_local_path() gives a local path for a file in
        the repository named ``repository_name``."""
        return True

    def resolve_to_local_path(
        self, base_dir, file_name, repository_name, repositories=None
    ) -> Tuple[Optional[str], Optional[str]]:
        # this should only be called during deploy time when an operation needs direct access to directories in the repository
        # (see ArtifactSpec.get_path_and_fragment)
        if repository_name and repositories is None:
            rv = self.manifest.repositories.get(repository_name)
            if rv:
                repository_tpl = rv.repository.tpl
                repositories = {repository_name: repository_tpl}
            else:
                repositories = (
                    self.manifest.tosca
                    and self.manifest.tosca.template.tpl.get("repositories")
                    or {}
                )
                if repository_name not in repositories:
                    return None, None
        else:
            repositories = {}
        loader = toscaparser.imports.ImportsLoader(
            None, base_dir, repositories=repositories, resolver=self
        )
        tpl = dict(file=file_name, repository=repository_name)
        url_info = loader.resolve_import(tpl)
        if url_info:
            base, url, fragment, ctx = url_info
            is_file, repo_view, base, file_name = cast(ImportResolver_Context, ctx)
            if is_file:
                # already a path
                return url, fragment
            else:
                # clone git repository if necessary
                assert repo_view  # if url must
                return (
                    self._really_resolve_to_local_path(repo_view, base, file_name),
                    fragment,
                )
        return None, None

    def _really_resolve_to_local_path(
        self,
        repo_view: RepoView,
        base: str,
        file_name: str,
    ) -> str:
        return self._resolve_repo_to_path(repo_view, base, file_name)

    def _get_bare_path(self, repo, filePath, revision):
        # # XXX support empty filePath or when filePath is a directory -- need to checkout the tree
        path = repo.working_dir
        if not filePath:
            raise UnfurlError(
                f"local repository for '{path}' can not checkout revision '{revision}'"
            )
        elif repo.repo.rev_parse(revision + ":" + filePath).type != "blob":
            raise UnfurlError(
                f"can't retrieve '{filePath}' with revision '{revision}' from local repository for '{path}'"
            )
        url = "git-ref:" + repo.url
        return f"{url}#{revision}:{filePath}"

    def _open(self, path: str, isFile: bool) -> Tuple[Optional[TextIO], bool]:
        ok_to_show = True
        if path.startswith("git-ref:"):
            # XXX we need both the commit and revision if we don't have the full git repo
            url, filePath, revision = split_git_url(path[len("git-ref:") :])
            repo_view = self._find_repoview(url)
            if not repo_view.gitrepo:
                raise UnfurlError("Could not resolve " + path)
            bdata = repo_view.gitrepo.show(filePath, revision, stdout_as_string=False)
            if self.yamlloader:
                # ok_to_show if bdata was cleartext otherwise it was encrypted
                bdata, ok_to_show = self.yamlloader._decrypt_if_vault_data(
                    bdata, filePath
                )
            return io.StringIO(codecs.decode(bdata)), ok_to_show
        else:
            try:
                if isFile:
                    ignoreFileNotFound = self.ignoreFileNotFound
                    if ignoreFileNotFound and not os.path.isfile(path):
                        return None, ok_to_show

                    if self.yamlloader:
                        # ok_to_show if contents was cleartext otherwise it was encrypted
                        contents, ok_to_show = self.yamlloader._get_file_contents(path)
                        f: TextIO = io.StringIO(codecs.decode(contents))
                    else:
                        f = open(path, encoding="utf-8")
                else:
                    f = urlopen(path)
                return f, ok_to_show
            except FileNotFoundError:
                raise
            except urllib.error.URLError as e:
                if hasattr(e, "reason"):
                    msg = _(
                        (
                            'Failed to reach server "%(path)s". Reason is: '
                            + "%(reason)s."
                        )
                    ) % {"path": path, "reason": e.reason}
                    ExceptionCollector.appendException(URLException(what=msg))
                    return None, ok_to_show
                elif hasattr(e, "code"):
                    msg = _(
                        (
                            'The server "%(path)s" couldn\'t fulfill the request. '
                            + 'Error code: "%(code)s".'
                        )
                    ) % {
                        "path": path,
                        "code": e.code,  # type: ignore
                    }
                    ExceptionCollector.appendException(URLException(what=msg))
                    return None, ok_to_show
                else:
                    raise

    def load_yaml(
        self,
        path: str,
        fragment: Optional[str],
        ctx: ImportResolver_Context,
    ) -> Tuple[Any, bool]:
        # Called by the ImportsLoader with the resolved path or url
        # ctx is set by self.resolve_url()
        is_file, repo_view, base, file_name = ctx
        if not is_file:
            # clone git repository if necessary
            assert repo_view  # urls must have a repo_view
            path = self._resolve_repo_to_path(repo_view, base, file_name)
            is_file = True
            base = repo_view.working_dir
        return self._really_load_yaml(path, is_file, fragment, repo_view, base)

    def _convert_to_yaml(
        self,
        contents: str,
        path: str,
        repo_view: Optional[RepoView],
        base_dir: str,
        original_python_path="",
        yaml_dict=dict,
    ):
        from .dsl import (
            _template_module_root,
            convert_to_yaml,
            dependencies_changed,
            maybe_reconvert,
            read_dependencies,
            is_yaml_file_newer,
            record_module_root,
        )

        yaml_path = ""
        if original_python_path:
            if is_yaml_file_newer(
                contents,
                path,
                original_python_path,
                repo_view,
                base_dir,
                self.get_safe_mode(),
            ):
                # yaml was autogenerated and newer, use that
                recorded = read_dependencies(path)
                if not dependencies_changed(path, recorded, self):
                    logger.debug(
                        "Using previously generated yaml instead of converting python: %s",
                        path,
                    )
                    if self.manifest:
                        if recorded.get("reads_outside"):  # only reused in safe mode
                            self.manifest.disable_cache(path)
                        module_name = WritePolicy.generated_module_name(contents)
                        record_module_root(self.manifest, module_name, base_dir)
                    # a conversion is regenerated, never written back
                    return load_yaml(yaml, contents, path, self.readonly, may_save=False)
                logger.debug(
                    "What %s was generated from changed after it, regenerating it",
                    path,
                )
            else:
                logger.trace("YAML location is older or not autogenerated, regenerating yaml from python: %s", path)
            # regenerate it from the python source
            yaml_path = path
            path = original_python_path
            f, cacheable = self._open(path, True)
            if f is None:
                return None
            assert cacheable
            with f:
                contents = f.read()

        if path.endswith(".py"):
            if not yaml_path:
                yaml_path = str(yaml_path_for(Path(path)))
            return convert_to_yaml(self, contents, path, repo_view, base_dir, yaml_path, yaml_dict)

        # contents and path is yaml but it might be old yaml that was generated from a python file, so check if we should reconvert it
        doc = maybe_reconvert(self, contents, path, repo_view, base_dir)
        if doc is not None:
            return doc
        else:
            module_name = WritePolicy.generated_module_name(contents)
            root = _template_module_root(module_name, os.path.dirname(path))
            if self.manifest and root:
                record_module_root(self.manifest, module_name, root)
            # self.expand is set for TOSCA imports, which are never saved; a
            # document include (`+include`) is loaded unexpanded and may be
            return load_yaml(
                yaml, contents, path, self.readonly, may_save=not self.expand
            )

    def _really_load_yaml(
        self,
        path: str,
        isFile: bool,
        fragment: Optional[str],
        repo_view: Optional[RepoView],
        base_dir: str,
    ) -> Tuple[Any, bool]:
        originalPath = path
        try:
            logger.trace(
                "attempting to load YAML %s: %s", "file" if isFile else "url", path
            )
            original_python_path = ""
            yaml_path = ""
            if isFile:
                if path.endswith(".yaml") and not os.path.isfile(path):
                    py_path = path[: -len(".yaml")] + ".py"
                    if os.path.isfile(py_path):
                        logger.verbose(
                            "%s is missing but %s was found, attempting to convert to yaml.",
                            path,
                            py_path,
                        )
                        path = py_path  # try to convert dsl py to yaml
                if path.endswith(".py"):
                    yaml_path = path[: -len(".py")] + ".yaml"
                    # the YAML next to it can be something else, like an ensemble.yaml beside an ensemble.py
                    if os.path.isfile(yaml_path) and _is_generated(yaml_path):
                        cache_yaml_path = yaml_path
                    else:
                        # check pycache location
                        cache_yaml_path = str(yaml_path_for(Path(path)))
                    if os.path.isfile(cache_yaml_path):
                        original_python_path = path
                        path = cache_yaml_path  # try to use previously converted yaml
                elif path.endswith(".yaml"):
                    source_path = python_path_for(Path(path))
                    if source_path:
                        # path is a cached conversion, treat it as if it were next to its source
                        yaml_path = str(source_path.with_suffix(".yaml"))
                        if os.path.isfile(path):
                            original_python_path = str(source_path)
                        else:
                            path = str(source_path)
            f, cacheable = self._open(path, isFile)
            if f is None:
                return None, cacheable
            # use yaml_path for base dir because the real path might be in a cache location that isn't relative to the original source file
            base_path = get_base_dir(yaml_path or path)
            with f:
                contents = f.read()
                yaml_dict = CommentedMap
                if toscaparser.imports.is_url(base_dir):
                    base_dir = base_path
                doc = self._convert_to_yaml(
                    contents, path, repo_view, base_dir, original_python_path, yaml_dict
                )
                if isinstance(doc, yaml_dict):
                    if self.expand:
                        # self.expand is true when doing a TOSCA import (see Manifest._load_spec())
                        doc = YamlConfig(
                            doc,
                            base_path,  # needs this as base_dir
                            loadHook=partial(
                                self.manifest.load_yaml_include,
                                repository_root=base_dir,
                            ),
                            readonly=self.readonly,
                        ).expanded
                    # set yaml_path instead of real path because the real path might be in a cache location that isn't relative to the original source file
                    doc.path = yaml_path or path
                    doc.base_dir = base_path
                    check_schema = True
                    if (
                        self.manifest
                        and self.manifest.tosca
                        and "no_jsonschema_check" in self.manifest.tosca.validation_mode
                    ):
                        check_schema = False
                    if check_schema and self.importslist:
                        error = validate_tosca_def(doc, "import")
                        if error:
                            raise_error = True
                            if self.manifest:
                                raise_error = self.manifest.validate
                            if raise_error:
                                raise error
                            else:
                                logger.warning(
                                    "TOSCA validation error in imported document %s: %s",
                                    path,
                                    error,
                                )

            if fragment and doc:
                return _resolve_fragment(doc, fragment), cacheable
            else:
                return doc, cacheable
        except Exception:
            if path != originalPath:
                msg = f'Could not load "{path}" (originally "{originalPath}")'
            else:
                msg = f'Could not load "{path}"'
            raise UnfurlError(msg, True)


def _files_loaded_from(path: str) -> List[str]:
    """The files that decide what loading ``path`` returns."""
    from .dsl import conversion_sources, read_dependencies

    sources = conversion_sources(path)
    if sources:
        converted = str(yaml_path_for(Path(sources[0])))
        if read_dependencies(converted).get("reads_outside"):
            return [path, converted, *sources]
    if python_path_for(Path(path)) and _is_generated(path):
        return sources  # it's rewritten even when nothing changed
    return [path, *sources]


class SimpleCacheResolver(ImportResolver):
    def set_cache(self, path, val, files: Optional[FileStamps] = None):
        # what a file loads as depends on the mode
        self.manifest.cache[(self.get_safe_mode(), path)] = (val, 0, files or {})

    def get_cached(self, doc_key) -> Tuple[Any, FileStamps]:
        """The parsed document, or None, and the files it was loaded from."""
        cache = self.manifest.cache
        doc_key = (self.get_safe_mode(), doc_key)
        cached = cache.get(doc_key)
        if not cached:
            return None, {}
        val, count, files = cached
        cache[doc_key] = (val, count + 1, files)
        return val, files

    def get_cache(self, doc_key):
        return self.get_cached(doc_key)[0]

    def load_yaml(
        self,
        path: str,
        fragment: Optional[str],
        ctx: ImportResolver_Context,
    ) -> Tuple[Any, bool]:
        is_file, repo_view, base, file_name = ctx
        if not is_file:
            # clone git repository if necessary
            assert repo_view  # urls must have a repo_view
            path = self._resolve_repo_to_path(repo_view, base, file_name)
        from .dsl import conversion_sources

        doc, files = self.get_cached((path, fragment))
        if doc is None:
            files = stamp_files(_files_loaded_from(path))
            doc, cacheable = self._really_load_yaml(
                path, True, fragment, repo_view, base
            )
            if cacheable:
                # converting a file can find more sources
                files = {**stamp_files(_files_loaded_from(path)), **files}
                self.set_cache((path, fragment), doc, files)
            # Record mtime for cache invalidation (even if not cacheable)
            if os.path.isfile(path):
                if not (python_path_for(Path(path)) and _is_generated(path)):
                    # a conversion in __pycache__ is watched through its sources: it's
                    # rewritten whenever it's regenerated, even when nothing changed
                    self.manifest.cache_mtimes[path] = os.path.getmtime(path)
                for source in conversion_sources(path):
                    if os.path.isfile(source):
                        self.manifest.cache_mtimes.setdefault(
                            source, os.path.getmtime(source)
                        )
        else:
            cacheable = True
        if self.manifest.localEnv:
            self.manifest.localEnv.add_files_read(files)
        return doc, cacheable


class LoadIncludeAction:
    def __init__(
        self, directive: str, check_include: bool = False, get_key: Optional[str] = None
    ):
        self.directive = directive
        self.get_key = get_key
        # check_include is called to see check if the include exists
        self.check_include = check_include


class FileValue(NamedTuple):
    """A value in a file that a config loaded, before the config's files are merged."""

    position: MergePath
    """Where the config includes the file, or () for the config's own file."""
    file: str
    """A path or url. It ends with "#" and the fragment, if only a part of the file is included."""
    value: JsonValue


class YamlConfig:
    # set when the Rust loader loaded the document: its text, parsed with
    # ruamel only to save (see `_tree_to_dump()`); class defaults so cached
    # instances pickled before these existed still load
    _source_text: Optional[str] = None
    _save_tree: Optional[CommentedMap] = None
    _save_parse: "Optional[Future[CommentedMap]]" = None
    _included: Sequence[FileValue] = ()
    _missing_includes: Sequence[str] = ()

    def __init__(
        self,
        config=None,
        path=None,
        validate=True,
        schema=None,
        loadHook=None,
        vault=None,
        readonly=False,
        safe_mode=False,
    ):
        err_msg = "Unable to parse yaml configuration"
        try:
            self._yaml = None
            self.vault = vault
            # when set, `load_yaml` refuses documents outside `get_base_dir()`
            # and refuses remote ones outright -- see there
            self.safe_mode = bool(safe_mode)
            self.path = None
            self.schema = schema
            self.readonly = bool(readonly)
            self.file_size = None
            self.saved = False
            if path:
                self.path = os.path.abspath(path)
                err_msg = f"Unable to load yaml config at {self.path}"
                if os.path.isfile(self.path):
                    statinfo = os.stat(self.path)
                    # st_mtime is unreliable so use file_size as a good-enough proxy
                    # to detect the file changing out from under us
                    self.file_size = statinfo.st_size
                    with open(self.path, "r") as f:
                        config = f.read()
                # otherwise use default config
            else:
                self.path = None

            if isinstance(config, str):
                self.config: dict = self._load_text(config)
            elif isinstance(config, dict):
                self.config = CommentedMap(config.items())
            else:
                self.config = cast(dict, config)
            if not isinstance(self.config, dict):
                raise UnfurlBadDocumentError(
                    f'{err_msg}: invalid YAML document with contents: "{self.config}"'
                )

            # schema should include defaults but can't validate because it doesn't understand includes
            # but should work most of time
            setattr(self.config, "loadTemplate", self.load_include)
            self.loadHook = loadHook
            self.baseDirs = [self.get_base_dir()]
            while True:
                try:
                    self.includes, self.expanded = self._expand()
                except UnfurlPackageUpdateNeeded:
                    pass  # reload
                else:
                    break
            skip_validation = not validate or "no_jsonschema_check" in (
                os.getenv("UNFURL_VALIDATION_MODE") or ""
            )
            self.valid = True
            if not skip_validation:
                errors = schema and self.validate(self.expanded)
                if errors:
                    (message, schemaErrors) = errors
                    raise UnfurlSchemaError(
                        err_msg + ": JSON Schema validation failed: " + message,
                        errors,
                        self.config,
                    )
        except UnfurlBadDocumentError:
            raise
        except Exception:
            raise UnfurlBadDocumentError(err_msg, saveStack=True)

    def _load_text(self, text: str) -> dict:
        """The document in ``text``. One the Rust loader takes keeps ``text`` for
        ruamel to parse when it's saved. A readonly config loads the same way:
        a cached manifest can be restored as writable."""
        doc = _load_with_rust(self.yaml, text, self.path)
        if isinstance(doc, CommentedMap):
            self._source_text = text
            return doc
        return load_yaml(self.yaml, text, self.path)

    def start_save_parse(self) -> None:
        """Start ruamel's parse of the kept text on a thread, for a save to come."""
        if (
            self._source_text is not None
            and self._save_tree is None
            and not self._save_parse
        ):
            self._save_parse = _parse_in_background(self._source_text)

    def _tree_to_dump(self) -> dict:
        """The tree to dump: the loaded one, or for a document the Rust loader
        took, ruamel's tree of its text patched to match it, so comments and
        formatting survive where nothing changed."""
        if self._source_text is None:
            return self.config
        tree = self._save_tree
        if tree is None:
            future, self._save_parse = self._save_parse, None
            tree = future.result() if future else _parse_for_save(self._source_text)
        patch_dict(tree, self.config)  # in place
        _reorder_like(tree, self.config)
        self._save_tree = tree
        return tree

    def clone(self, validate: bool = True) -> "YamlConfig":
        # reloads the config
        return YamlConfig(
            self.config,
            self.path,
            validate,
            self.schema,
            self.loadHook,
            self.vault,
            self.readonly,
            self.safe_mode,
        )

    def _expand(self) -> Tuple[Includes, Mapping]:
        find_anchor(self.config, None)  # create _anchorCache
        self._cachedDocIncludes: Dict[str, Tuple[str, dict, str]] = {}
        self._included = []
        return expand_doc(
            self.config,
            cls=make_map_with_base(self.config, self.baseDirs[0], CommentedMap),
        )

    def expand_includes(self, *paths: Tuple[str, ...]) -> Mapping:
        """Return what the document includes at ``paths``, without the document's own values."""
        includes: dict = {}
        for path in paths:
            doc = lookup_path(self.config, path)
            current = includes
            for key in path:
                current = current.setdefault(key, {})
            current.update((k, v) for k, v in (doc or {}).items() if k.startswith("+"))
        cls = make_map_with_base(self.config, self.baseDirs[0], CommentedMap)
        return expand_doc(self.config, includes, cls)[1]

    def load_yaml(
        self, path: str, baseDir=None, warnWhenNotFound=False
    ) -> Tuple[str, Optional[dict]]:
        url = urlsplit(path)
        if url.scheme.startswith("http") and url.netloc:  # looks like an absolute url
            if self.safe_mode:
                raise UnfurlError(
                    f"can not load a remote document in safe mode: {path}"
                )
            fragment = url.fragment
            logger.trace("attempting to load YAML url: %s", path)
            try:
                f = urlopen(path)
            except urllib.error.URLError:
                if warnWhenNotFound:
                    logger.warning(f"document include {path} could not be retrieved")
                    return path, None
                raise
        else:
            path, sep, fragment = path.partition("#")
            path = os.path.abspath(os.path.join(baseDir or self.get_base_dir(), path))
            # Checked against this document's own directory, not the caller's
            # `baseDir`: a nested include pushes each included file's
            # directory onto `baseDirs`, so honouring that would let a chain
            # of includes walk out of the project one level at a time.
            if self.safe_mode and not is_inside(path, self.get_base_dir()):
                raise UnfurlError(
                    f"can not load document outside of {self.get_base_dir()} in safe mode: {path}"
                )
            if warnWhenNotFound and not os.path.isfile(path):
                logger.warning(
                    f"document include {path} does not exist (base: {baseDir})"
                )
                return path, None
            logger.trace("attempting to load YAML file: %s", path)
            f = open(path, "r")

        with f:
            config = load_yaml(self.yaml, f, path, self.readonly)
        if fragment and config:
            return path, _resolve_fragment(config, fragment)
        return path, config

    def get_base_dir(self) -> str:
        if self.path:
            return get_base_dir(self.path)
        else:
            return "."

    def restore_includes(self, changed) -> None:
        restore_includes(self.includes, self.config, changed, cls=CommentedMap)

    def dump(self, out=sys.stdout) -> None:
        try:
            self.yaml.dump(self._tree_to_dump(), out)
        except Exception:
            raise UnfurlError(f"Error saving {self.path}", True)

    def config_file_changed(self) -> bool:
        if self.path:
            # st_mtime is unreliable so use file_size as a good-enough proxy
            # to detect the file changing out from under us
            if self.file_size:
                statinfo = os.stat(self.path)
                if statinfo.st_size != self.file_size:
                    return True
        return False

    def save(self) -> io.StringIO:
        if self.readonly:
            raise UnfurlError(f'Can not save "{self.path}", it is set to readonly')
        output = io.StringIO()
        self.dump(output)
        if self.path:
            if self.config_file_changed():
                raise UnfurlError(
                    f'Not saving "{self.path}", it was unexpectedly modified after it was loaded'
                )
            with open(self.path, "w") as f:
                f.write(output.getvalue())
            statinfo = os.stat(self.path)
            self.file_size = statinfo.st_size
            self.saved = True
        return output

    @property
    def yaml(self) -> YAML:
        if not self._yaml:
            self._yaml = make_yaml(self.vault)
        return self._yaml

    def __getstate__(self):
        state = self.__dict__.copy()
        state["_yaml"] = None
        state["loadHook"] = None
        state["vault"] = None  # VaultLib can't be pickled
        state["_save_parse"] = None  # a thread's future
        state["_save_tree"] = None  # rebuilt from the kept text by the next save
        return state

    def validate(self, config):
        if isinstance(self.schema, str):
            # assume its a file path
            path = self.schema
            with open(path) as fp:
                self.schema = json.load(fp)
        else:
            path = None
        return find_schema_errors(config, self.schema, path)

    def search_includes(
        self,
        key: Optional[str] = None,
        pathPrefix: Optional[str] = None,
        directive: Optional[str] = None,
    ) -> Union[Tuple[None, None], Tuple[str, dict]]:
        for k in self._cachedDocIncludes:
            path, template, extra = self._cachedDocIncludes[k]
            candidate = True
            if directive is not None:
                candidate = extra.lstrip("-") == directive.lstrip("-")
            if pathPrefix is not None:
                candidate = path.startswith(pathPrefix)
            if candidate and key is not None:
                candidate = key in template
            if candidate:
                return k, template
        return None, None

    def get_files(self) -> List[str]:
        """The local files this was loaded from, and the optional includes that don't exist."""
        included = [path for path, _, _ in self._cachedDocIncludes.values()]
        files = [self.path] if self.path else []
        for path in included:
            if "://" not in path:
                files.extend(_files_loaded_from(path))
        return [*files, *self._missing_includes]

    def save_include(self, key: str) -> None:
        path, template, directive = self._cachedDocIncludes[key]
        if self.readonly:
            raise UnfurlError(
                f'Can not save include at "{path}", config "{self.path}" is readonly'
            )
        output = io.StringIO()
        try:
            self.yaml.dump(template, output)
        except Exception:
            raise UnfurlError(f"Error saving include {path}", True)
        with open(path, "w") as f:
            f.write(output.getvalue())

    def load_include(
        self,
        templatePath,
        warnWhenNotFound=False,
        expanded=None,
        check_or_path=False,
        directive="",
    ):
        if check_or_path and isinstance(check_or_path, bool):
            # called by merge.has_template
            if self.loadHook:
                return self.loadHook(
                    self,
                    templatePath,
                    self.baseDirs[-1],
                    warnWhenNotFound,
                    expanded,
                    LoadIncludeAction(directive, check_include=True),
                )
            else:
                return True

        if templatePath == self.baseDirs[-1]:  # pop hack
            self.baseDirs.pop()
            return

        if isinstance(templatePath, dict):
            value = templatePath.get("merge")
            if "file" not in templatePath:
                raise UnfurlError(
                    f"`file` key missing from document include: {templatePath}"
                )
            key = templatePath["file"]
            when = templatePath.get("when")
            if when and not os.getenv(when):
                return value, None, ""
        else:
            value = None
            key = templatePath

        if not isinstance(key, str):
            raise UnfurlError(f"Invalid include: {key}")

        if self.loadHook:
            # give loadHook a chance to transform the key
            key = self.loadHook(
                self,
                templatePath,
                self.baseDirs[-1],
                warnWhenNotFound,
                expanded,
                LoadIncludeAction(directive, get_key=key),
            )
            if not key:
                return value, None, ""

        if key in self._cachedDocIncludes:
            path, _template, directive = self._cachedDocIncludes[key]
            self._add_included(check_or_path or (), path, key, _template)
            baseDir = os.path.dirname(path)
            self.baseDirs.append(baseDir)
            return value, _template, baseDir

        baseDir = self.baseDirs[-1]
        try:
            if self.loadHook:
                path, template = self.loadHook(
                    self, templatePath, baseDir, warnWhenNotFound, expanded, None
                )
            else:
                path, template = self.load_yaml(key, baseDir, warnWhenNotFound)
        except Exception:
            msg = f"unable to load document include: {templatePath} (base: {baseDir})"
            raise UnfurlError(msg, True)
        if template is None:
            if "://" not in key:
                missing = os.path.join(baseDir, key.partition("#")[0])
                self._missing_includes = [*self._missing_includes, missing]
            return value, template, baseDir

        if path.startswith("http"):  # its an url, don't change baseDir
            newBaseDir = baseDir
        else:
            newBaseDir = os.path.dirname(path)
        if isinstance(template, dict):
            template.base_dir = newBaseDir  # type: ignore
        _cache_anchors(self.config._anchorCache, template)  # type: ignore
        self.baseDirs.append(newBaseDir)

        self._cachedDocIncludes[key] = (path, template, directive)
        self._add_included(check_or_path or (), path, key, template)
        return value, template, newBaseDir

    def _add_included(self, position: MergePath, path: str, key: str, template: JsonValue) -> None:
        fragment = key.partition("#")[2]
        file = f"{path}#{fragment}" if fragment else path
        self._included = [*self._included, FileValue(position, file, template)]

    def find_values(self, *keys: str) -> Iterator[FileValue]:
        """The value at ``keys`` in this config's own file and in each file it includes."""
        for position, file, value in [FileValue((), self.path or "", self.config), *self._included]:
            if keys[: len(position)] != tuple(position):
                continue
            for key in keys[len(position) :]:
                if not isinstance(value, dict) or key not in value:
                    break
                value = value[key]
            else:
                yield FileValue(position, file, value)
