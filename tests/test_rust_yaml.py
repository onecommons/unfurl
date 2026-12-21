"""`unfurl._rust.load_yaml` against Unfurl's ruamel loader (`make_yaml()`).

The Rust loader must give the values ruamel gives, so a document loaded by
one can be patched into a tree loaded by the other without rewriting
anything. Vault values go through fake constructors: nothing is decrypted.
"""

import datetime
import io
import os
import warnings
from collections.abc import Mapping, Sequence
from typing import Callable, Dict, List

import pytest

import unfurl  # noqa: F401  (before ansible, which yamlloader imports)
from unfurl import _rust
from unfurl.yamlloader import make_yaml
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.nodes import ScalarNode

FIXTURES = os.path.join(
    os.path.dirname(__file__), "..", "rust", "merge", "tests", "fixtures", "yaml12"
)
EXAMPLES = os.path.join(os.path.dirname(__file__), "examples")
VAULT_TAGS = ("!vault", "!vault-json", "!vault-binary")

pytestmark = pytest.mark.skipif(
    not hasattr(_rust, "load_yaml"), reason="unfurl._rust built without the yaml feature"
)


class Vault:
    """A vault value as its tag and ciphertext, never decrypted."""

    def __init__(self, tag: str, text: str) -> None:
        self.tag = tag
        self.text = text

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Vault) and (self.tag, self.text) == (other.tag, other.text)

    def __repr__(self) -> str:
        return f"Vault({self.tag})"


def ruamel_loader():
    yaml = make_yaml()
    for tag in VAULT_TAGS:
        yaml.constructor.add_constructor(
            tag, lambda constructor, node, tag=tag: Vault(tag, node.value)
        )
    return yaml


def tags_for(yaml, calls: List[str]) -> Dict[str, Callable[[str], object]]:
    """Fake vault constructors that record their text, and ruamel's own
    timestamp constructor."""

    def vault(tag: str) -> Callable[[str], object]:
        def construct(text: str) -> object:
            calls.append(text)
            return Vault(tag, text)

        return construct

    def timestamp(text: str) -> object:
        node = ScalarNode("tag:yaml.org,2002:timestamp", text)
        return yaml.constructor.construct_yaml_timestamp(node)

    tags: Dict[str, Callable[[str], object]] = {tag: vault(tag) for tag in VAULT_TAGS}
    tags["!!timestamp"] = timestamp
    return tags


def rust_load(text: str, path: str = "doc.yaml", sequence=CommentedSeq, calls=None):
    yaml = ruamel_loader()
    return _rust.load_yaml(
        text, path, CommentedMap, sequence, tags_for(yaml, [] if calls is None else calls)
    )


def ruamel_load(text: str):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return ruamel_loader().load(io.StringIO(text))


def kind(value: object) -> str:
    """A value's kind, ignoring ruamel's subclasses (ScalarInt is an int)."""
    for name, types in (
        ("bool", bool),
        ("int", int),
        ("float", float),
        ("str", str),
        ("datetime", datetime.datetime),
        ("date", datetime.date),
        ("vault", Vault),
        ("mapping", Mapping),
    ):
        if isinstance(value, types):
            return name
    if value is None:
        return "null"
    if isinstance(value, Sequence):
        return "list"
    return type(value).__name__


def assert_same(ours: object, theirs: object, path: str = "") -> None:
    """`theirs` (Rust) holds the values, kinds and key order of `ours` (ruamel)."""
    assert kind(ours) == kind(theirs), path
    if isinstance(ours, Mapping):
        assert type(theirs) is type(ours), path
        assert list(ours) == list(theirs), path
        for key in ours:
            assert_same(ours[key], theirs[key], f"{path}/{key}")
    elif isinstance(ours, list):
        assert type(theirs) is type(ours), path
        assert len(ours) == len(theirs), path
        for i, (a, b) in enumerate(zip(ours, theirs)):
            assert_same(a, b, f"{path}/{i}")
    else:
        assert ours == theirs, path


def read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


@pytest.mark.parametrize("name", ["scalars.yaml", "yaml11_directive.yaml"])
def test_fixtures_load_as_ruamel_loads_them(name):
    text = read(os.path.join(FIXTURES, name))
    assert_same(ruamel_load(text), rust_load(text))


def example_files() -> List[str]:
    """The YAML under tests/examples, not following symlinks: tosca_repositories
    links back into it."""
    return sorted(
        os.path.join(dirpath, name)
        for dirpath, _, names in os.walk(EXAMPLES)
        for name in names
        if name.endswith(".yaml")
    )


def test_examples_load_as_ruamel_loads_them():
    compared = 0
    for path in example_files():
        text = read(path)
        try:
            ours = ruamel_load(text)
        except Exception:
            continue  # ruamel itself refuses it
        try:
            theirs = rust_load(text, path)
        except _rust.YamlUnsupported:
            continue
        assert_same(ours, theirs, os.path.basename(path))
        compared += 1
    assert compared >= 100, compared


def test_timestamps_equal_ruamels():
    text = "a: 2024-01-02\nb: 2001-12-14t21:59:43.10-05:00\nc: 2001-12-14 21:59:43\n"
    ours, theirs = ruamel_load(text), rust_load(text)
    for key in "abc":
        assert type(theirs[key]) is type(ours[key])
        assert theirs[key] == ours[key]
        assert getattr(theirs[key], "_yaml", None) == getattr(ours[key], "_yaml", None)


def test_vault_constructors_get_the_ciphertext():
    text = (
        "plain: x\n"
        "secret: !vault |\n  $ANSIBLE_VAULT;1.1;AES256\n  6162\n"
        "data: !vault-json |\n  $ANSIBLE_VAULT;1.1;AES256\n  6364\n"
    )
    calls: List[str] = []
    theirs = rust_load(text, calls=calls)
    assert calls == ["$ANSIBLE_VAULT;1.1;AES256\n6162\n", "$ANSIBLE_VAULT;1.1;AES256\n6364\n"]
    assert theirs["secret"] == Vault("!vault", calls[0])
    assert theirs["data"] == Vault("!vault-json", calls[1])
    assert_same(ruamel_load(text), theirs)


def test_sequences_are_plain_lists_without_a_sequence_type():
    loaded = rust_load("a: [1, [2]]\n", sequence=None)
    assert type(loaded["a"]) is list and type(loaded["a"][1]) is list
    assert type(rust_load("a: [1]\n")["a"]) is CommentedSeq


@pytest.mark.parametrize(
    "reason",
    [
        "anchor",
        "complex-key",
        "duplicate-key",
        "merge-key",
        "multiple-documents",
        "non-string-key",
        "tag",
        "value",
        "yaml-version",
    ],
)
def test_declined_documents_raise_with_the_reason(reason):
    with pytest.raises(_rust.YamlUnsupported) as caught:
        rust_load(read(os.path.join(FIXTURES, f"declined_{reason}.yaml")))
    assert caught.value.args[0] == reason
    assert isinstance(caught.value, ValueError)


def test_a_yaml_error_declines_as_parse():
    with pytest.raises(_rust.YamlUnsupported) as caught:
        rust_load("a: [1, 2\n")
    assert caught.value.args[0] == "parse"


def test_a_bad_timestamp_declines():
    # It matches the timestamp pattern, but ruamel's constructor raises.
    with pytest.raises(_rust.YamlUnsupported) as caught:
        rust_load("a: 2024-13-45\n")
    assert caught.value.args[0] == "construct"
    assert isinstance(caught.value.__cause__, ValueError)


def test_a_failing_or_missing_tag_constructor_declines():
    def refuse(text: str) -> object:
        raise RuntimeError("no vault password")

    with pytest.raises(_rust.YamlUnsupported) as caught:
        _rust.load_yaml("a: !vault x\n", "doc.yaml", CommentedMap, None, {"!vault": refuse})
    assert caught.value.args[0] == "construct"
    assert isinstance(caught.value.__cause__, RuntimeError)
    with pytest.raises(_rust.YamlUnsupported) as caught:
        _rust.load_yaml("a: !vault x\n", "doc.yaml", CommentedMap, None, {})
    assert caught.value.args[0] == "tag"
