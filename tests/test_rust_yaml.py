"""`unfurl._rust.load_yaml` against Unfurl's ruamel loader (`make_yaml()`).

The Rust loader must give the values ruamel gives, so a document loaded by
one can be patched into a tree loaded by the other without rewriting
anything. Vault values go through fake constructors: nothing is decrypted.
"""

import io
import os
import re
import subprocess
import warnings
from collections.abc import Mapping
from typing import Callable, Dict, List, Tuple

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


# What ruamel keeps on its ScalarString, ScalarInt and ScalarFloat values
FORMAT_ATTRIBUTES = (
    "_width",
    "_underscore",
    "_prec",
    "_m_sign",
    "_m_lead0",
    "_exp",
    "_e_width",
    "_e_sign",
    "fold_pos",
    "comment",
)


def format_attributes(value: object) -> Dict[str, object]:
    return {a: getattr(value, a) for a in FORMAT_ATTRIBUTES if hasattr(value, a)}


def assert_same(ours: object, theirs: object, path: str = "") -> None:
    """`theirs` (Rust) holds the values, exact types, formatting and key
    order of `ours` (ruamel)."""
    assert type(theirs) is type(ours), (path, type(ours), type(theirs))
    if isinstance(ours, Mapping):
        assert list(ours) == list(theirs), path
        assert [type(k) for k in ours] == [type(k) for k in theirs], path
        for key in ours:
            assert_same(ours[key], theirs[key], f"{path}/{key}")
    elif isinstance(ours, list):
        assert len(ours) == len(theirs), path
        for i, (a, b) in enumerate(zip(ours, theirs)):
            assert_same(a, b, f"{path}/{i}")
    else:
        assert ours == theirs, path
        assert format_attributes(ours) == format_attributes(theirs), path


def read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


@pytest.mark.parametrize("name", ["scalars.yaml", "yaml11_directive.yaml"])
def test_fixtures_load_as_ruamel_loads_them(name):
    text = read(os.path.join(FIXTURES, name))
    assert_same(ruamel_load(text), rust_load(text))


def example_files() -> List[str]:
    """The YAML files under tests/examples that git tracks."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.yaml"],
        cwd=EXAMPLES,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return sorted(os.path.join(EXAMPLES, name) for name in listed.split("\0") if name)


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
    assert compared >= 25, compared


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


FORMATTED = """\
"q": "Foo@example.com/types:foo.py"
'k': 'single'
plain: x
lit: |-
  a
   b
fold: >
  one
  two

  three
   four
  five
ints: [007, 1_000, 0x1f, 0x1F, 0o17, 0b0101, 10]
floats: [-1.50e+3, 01.5, 1E3, .5, 2.0]
flow: {"k1": 1, 'k2': "v", k3: '3'}
"""


def test_formatted_scalars_have_ruamels_types():
    ours, theirs = ruamel_load(FORMATTED), rust_load(FORMATTED)
    assert_same(ours, theirs)
    assert type(theirs["fold"]).__name__ == "FoldedScalarString"
    assert type(theirs["ints"][2]).__name__ == "HexInt"
    assert type(list(theirs)[0]).__name__ == "DoubleQuotedScalarString"


NUMBER_SPELLINGS = """
0x1F -0x1F +0x1f 0x_1f 0x1f_ 0x0f 0o7 +0o7 -0o17 0o07 0b1_0_ 0b_1 -0b101
0b0011 +1 -1 1_000_ 1_000 -1_0 007 -007 +007 0_7 00 0_0 -0 1. -.5 +.5e1 1e3
1.5E-03 0.0 -0.0 00.50 1_0.5 1.5_0 .5 +1.0 -1.e5 1.0e+10 0.000_1
6.8523015e+5 685.230_15e+03 1:30 1:30.5
""".split()


@pytest.mark.parametrize("directive", ["", "%YAML 1.1\n---\n"])
def test_number_spellings_have_ruamels_types(directive):
    for spelling in NUMBER_SPELLINGS:
        text = f"{directive}v: {spelling}\n"
        assert_same(ruamel_load(text), rust_load(text), spelling)


def test_a_copied_quoted_key_saves_as_valid_yaml(monkeypatch):
    """A key or value of a JSON cloud map copied into its flow mapping (as
    the cloud map's record `name`) stays quoted when saved: written plain,
    `{name: Foo@example.com/types:foo.py}` doesn't load with libyaml."""
    from ruamel.yaml import YAML

    from unfurl.yamlloader import YamlConfig

    name = "Foo@example.com/types:foo.py"
    monkeypatch.setenv("UNFURL_RUST_YAML", "1")
    source = "git://example.com/types.git#v1:foo.py"
    config = YamlConfig(
        '{"types": {"%s": {"kind": "component", "source": "%s"}}}' % (name, source),
        validate=False,
    )
    assert config._source_text is not None
    for key, record in config.config["types"].items():
        record["name"] = key
        record["url"] = record["source"]
    out = io.StringIO()
    config.dump(out)
    saved = out.getvalue()
    assert saved.startswith("{"), "the save keeps the flow style"
    expected = {
        "types": {
            name: {"kind": "component", "source": source, "name": name, "url": source}
        }
    }
    assert YAML(typ="safe").load(saved) == expected
    import yaml

    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    assert yaml.load(saved, Loader=loader) == expected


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


# ----------------------------------------------------------------------
# Saved documents (UNFURL_RUST_YAML=1): the working tree is Rust's, and a
# save patches ruamel's tree of the loaded text, so the file comes out as a
# ruamel-only run writes it.
# ----------------------------------------------------------------------

ENSEMBLE = """\
# an ensemble with comments and formatting a save has to keep
apiVersion: unfurl/v1.0.0
kind: Ensemble
metadata:
  uri: 'https://example.com/ensemble'  # single quotes
spec:
  service_template:
    topology_template:
      node_templates:
        node1:
          type: tosca.nodes.Root
          properties:
            hex: 0x1F
            big: 1_000
            note: |
              a block
              scalar
          interfaces:
            Standard:
              configure:
                implementation:
                  className: unfurl.configurators.TemplateConfigurator
"""

ALIASED = ENSEMBLE.replace(
    "            hex: 0x1F\n", "            hex: &hex 0x1F\n            same: *hex\n"
)


def clock_free(saved: str) -> str:
    """``saved`` with the job's wall-clock times masked: the only bytes two
    runs of the same job differ in."""
    return re.sub(r"\b\d{4}(-\d{2}){5}-\d{6}\b", "<time>", saved)


def deploy(text: str, rust: bool, monkeypatch) -> Tuple[str, bool]:
    """The ensemble a deploy job saves, loaded with or without the Rust loader."""
    from unfurl.job import JobOptions, Runner
    from unfurl.yamlmanifest import YamlManifest

    monkeypatch.setenv("UNFURL_RUST_YAML", "1" if rust else "0")
    manifest = YamlManifest(text)
    job = Runner(manifest).run(JobOptions(startTime=1, skip_save="never"))
    assert not job.unexpectedAbort, job.unexpectedAbort.get_stack_trace()
    return clock_free(job.out.getvalue()), manifest.manifest._source_text is not None


def test_a_rust_loaded_deploy_saves_what_ruamel_saves(monkeypatch):
    ruamel_out, rust_used = deploy(ENSEMBLE, False, monkeypatch)
    assert not rust_used
    rust_out, rust_used = deploy(ENSEMBLE, True, monkeypatch)
    assert rust_used
    assert "status:" in rust_out  # the job saved something
    assert rust_out == ruamel_out
    for kept in ("# an ensemble with comments", "'https://example.com/ensemble'  # single quotes", "0x1F", "1_000", "note: |"):
        assert kept in rust_out, kept


def test_an_aliased_ensemble_falls_back_to_ruamel(monkeypatch):
    ruamel_out, _ = deploy(ALIASED, False, monkeypatch)
    rust_out, rust_used = deploy(ALIASED, True, monkeypatch)
    assert not rust_used  # anchors decline: ruamel keeps the shared object
    assert rust_out == ruamel_out
    assert "&hex 0x1F" in rust_out and "*hex" in rust_out


def test_a_job_parses_for_its_save_in_the_background(monkeypatch):
    import unfurl.yamlloader as yamlloader

    started: List[str] = []
    real = yamlloader._parse_in_background

    def recording(text: str):
        started.append(text)
        return real(text)

    monkeypatch.setattr(yamlloader, "_parse_in_background", recording)
    saved, rust_used = deploy(ENSEMBLE, True, monkeypatch)
    assert rust_used
    assert started == [ENSEMBLE]  # once, from the job, before its save
    assert "# an ensemble with comments" in saved


def test_a_config_restored_from_the_cache_saves_the_same_bytes(monkeypatch):
    """The manifest cache drops the save tree; the next save rebuilds it from
    the kept text and writes what a save without the cache writes."""
    import pickle

    from unfurl.yamlloader import YamlConfig

    def edited_save(config: YamlConfig) -> str:
        config.config["metadata"]["aliases"] = ["edited"]
        out = io.StringIO()
        config.dump(out)
        return out.getvalue()

    monkeypatch.setenv("UNFURL_RUST_YAML", "0")
    expected = edited_save(YamlConfig(ENSEMBLE, validate=False))

    monkeypatch.setenv("UNFURL_RUST_YAML", "1")
    config = YamlConfig(ENSEMBLE, validate=False)
    assert config._source_text is not None
    config.dump(io.StringIO())  # a save before the cache is written
    assert config._save_tree is not None
    restored = pickle.loads(pickle.dumps(config))
    assert restored._save_tree is None and restored._source_text == ENSEMBLE
    assert edited_save(restored) == expected
    assert edited_save(config) == expected


# ----------------------------------------------------------------------
# Never-saved loads (TOSCA imports, generated conversions): anchors and
# aliases load as copies and `<<` merges in ruamel's key order.
# ----------------------------------------------------------------------


def test_expand_aliases_loads_shared_nodes_as_ruamel_does():
    text = read(os.path.join(FIXTURES, "shared.yaml"))
    yaml = ruamel_loader()
    theirs = _rust.load_yaml(text, "doc.yaml", CommentedMap, CommentedSeq, tags_for(yaml, []), True)
    assert_same(ruamel_load(text), theirs)
    # copies, not shared: an edit through one alias doesn't reach the other
    theirs["op1"]["environment"]["A"] = 2
    assert theirs["op2"]["environment"]["A"] == 1
    with pytest.raises(_rust.YamlUnsupported):
        rust_load(text)  # a load that may be saved still declines


def test_imports_with_anchors_load_with_rust(monkeypatch):
    from unfurl.yamlloader import load_yaml, yaml

    text = "env: &env {A: 1}\nop: {environment: *env}\n"
    monkeypatch.setenv("UNFURL_RUST_YAML", "1")
    doc = load_yaml(yaml, text, "import.yaml", may_save=False)
    assert doc == {"env": {"A": 1}, "op": {"environment": {"A": 1}}}
    assert doc["env"].yaml_anchor() is None  # built by Rust, not ruamel
    assert load_yaml(yaml, text, "ensemble.yaml")["env"].yaml_anchor().value == "env"


def test_conversions_are_written_without_anchors():
    from tosca import python2yaml
    from unfurl.yamlloader import yaml

    shared = ["a", "b"]
    doc = {"x": {"requirements": shared}, "y": {"requirements": shared}}
    out = io.StringIO()
    python2yaml._conversion_dumper()(doc, out)
    assert "&" not in out.getvalue() and "*" not in out.getvalue()
    assert ruamel_load(out.getvalue()) == doc
    # the shared instance still writes the anchors of documents it saves
    out = io.StringIO()
    yaml.dump(doc, out)
    assert "&id001" in out.getvalue()


def test_an_included_conversion_loads_with_rust(monkeypatch):
    """A `+include` of a Python file loads its generated YAML, which is never
    written back, so the Rust loader takes it although includes may be saved."""
    from unfurl.localenv import LocalEnv

    loaded: List[str] = []
    real = _rust.load_yaml

    def recording(text, path, *args):
        result = real(text, path, *args)
        loaded.append(str(path))
        return result

    def expanded_template(rust: bool) -> object:
        monkeypatch.setenv("UNFURL_RUST_YAML", "1" if rust else "0")
        local = LocalEnv(os.path.join(EXAMPLES, "dsl-ensemble.yaml"))
        manifest = local.get_manifest(skip_validation=True, safe_mode=True)
        return manifest.manifest.expanded["spec"]["service_template"]

    expected = expanded_template(False)
    monkeypatch.setattr(_rust, "load_yaml", recording)
    assert expanded_template(True) == expected
    assert any(
        os.path.join("__pycache__", "dsl_relationships.yaml") in path for path in loaded
    ), loaded


def test_readonly_loads_read_what_writable_loads_read(monkeypatch):
    """A readonly load gives the writable path's YAML 1.2 values and ruamel's
    types, through the Rust loader by default and ruamel with it off."""
    from unfurl.yamlloader import load_yaml, yaml

    text = "a: yes\nb: 010\nc: &x {k: 1}\nd: *x\n"
    monkeypatch.delenv("UNFURL_RUST_YAML", raising=False)
    readonly = load_yaml(yaml, text, "r.yaml", readonly=True)
    assert readonly == ruamel_load(text) == {"a": "yes", "b": 10, "c": {"k": 1}, "d": {"k": 1}}
    assert type(readonly) is CommentedMap
    assert readonly["c"].yaml_anchor() is None  # Rust's tree: aliases are copies
    # a file or url response may give bytes
    assert load_yaml(yaml, io.BytesIO(b"a: yes\n"), "r.yaml", readonly=True) == {"a": "yes"}
    # a document Rust declines falls back to ruamel
    tagged = load_yaml(yaml, "a: !custom x\n", "r.yaml", readonly=True)
    assert type(tagged) is CommentedMap

    monkeypatch.setenv("UNFURL_RUST_YAML", "0")
    readonly = load_yaml(yaml, text, "r.yaml", readonly=True)
    assert readonly == {"a": "yes", "b": 10, "c": {"k": 1}, "d": {"k": 1}}
    assert type(readonly) is CommentedMap
    assert readonly["c"].yaml_anchor() is not None  # ruamel's tree


def test_ansible_loads_its_own_vault_values():
    """Unfurl doesn't replace the ``!vault`` constructor of Ansible's loader,
    which Ansible uses for the inventories and playbooks Unfurl hands it."""
    import unfurl.yamlloader  # noqa: F401
    from ansible.parsing.dataloader import DataLoader
    from ansible.parsing.vault import VaultLib, VaultSecret

    secrets = [("default", VaultSecret(b"password"))]
    ciphertext = VaultLib(secrets).encrypt("hello").decode()
    loader = DataLoader()
    loader.set_vault_secrets(secrets)
    doc = loader.load("a: !vault |\n" + "".join(f"  {line}\n" for line in ciphertext.splitlines()))
    assert str(doc["a"]) == "hello"


def test_a_decline_logs_its_reason_and_detail_at_debug(monkeypatch, caplog):
    import logging

    from unfurl.yamlloader import load_yaml, yaml

    monkeypatch.setenv("UNFURL_RUST_YAML", "1")
    with caplog.at_level(logging.DEBUG, logger="unfurl"):
        load_yaml(yaml, "a: !custom x\n", "declined.yaml", may_save=False)
    declines = [r for r in caplog.records if "declined it" in r.getMessage()]
    assert len(declines) == 1 and declines[0].levelno == logging.DEBUG
    assert "declined.yaml" in declines[0].getMessage()
    assert "tag: !custom" in declines[0].getMessage()  # reason and detail


def test_a_build_without_the_loader_warns_once(monkeypatch, caplog):
    import logging

    import unfurl.yamlloader as yamlloader

    monkeypatch.delenv("UNFURL_RUST_YAML", raising=False)
    monkeypatch.delattr(_rust, "load_yaml")
    monkeypatch.setattr(yamlloader, "_warned_no_rust_loader", False)
    with caplog.at_level(logging.WARNING, logger="unfurl"):
        for _ in range(2):
            doc = yamlloader.load_yaml(yamlloader.yaml, "a: yes\n", "x.yaml", may_save=False)
            assert doc == {"a": "yes"}  # ruamel
    warnings = [r for r in caplog.records if "lacks the Rust YAML loader" in r.getMessage()]
    assert len(warnings) == 1 and warnings[0].levelno == logging.WARNING


def test_a_replaced_mapping_saves_in_its_new_key_order(monkeypatch):
    """A job replaces `lastJob` wholesale; patch_dict keeps an existing key
    where it was, so the save puts the keys back in the working tree's order,
    as a ruamel-only save writes them, keeping the comments on the keys."""
    from unfurl.yamlloader import YamlConfig

    text = (
        "apiVersion: unfurl/v1.0.0\n"
        "kind: Ensemble\n"
        "lastJob:  # the last job\n"
        "  readyState:  # its ready state\n"
        "    local: ok\n"
        "  workDone: 1\n"
        "items:\n"
        "- b: 1\n"
        "  a: 2\n"
    )

    def save(rust: bool) -> str:
        monkeypatch.setenv("UNFURL_RUST_YAML", "1" if rust else "0")
        config = YamlConfig(text, validate=False)
        assert (config._source_text is not None) == rust
        config.config["lastJob"]["readyState"] = {"effective": "ok", "local": "ok"}
        # equal to the old item, so patch_dict keeps the old one, in its order
        config.config["items"] = [{"a": 2, "b": 1}]
        out = io.StringIO()
        config.dump(out)
        return out.getvalue()

    saved = save(True)
    assert saved == save(False)
    assert "  readyState:  # its ready state\n    effective: ok\n    local: ok\n" in saved
    assert saved.endswith("items:\n- a: 2\n  b: 1\n")
