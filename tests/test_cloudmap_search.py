"""Searching a cloudmap."""

import json
from pathlib import Path
from typing import Any, Dict, List, Sequence, Set, Tuple
import click
from click.testing import CliRunner
import pytest
from unfurl.__main__ import cli
from unfurl.util import API_VERSION
from ruamel.yaml import YAML
from unfurl.cloudmap import (
    CloudMapDB,
)

from tests.cloudmap_utils import (
    GRAPH_CASES_FIXTURE,
)


SEARCH_PROJECT = """
apiVersion: unfurl/v1.0.0
kind: Project
environments:
  defaults:
    cloudmaps:
      repositories:
        cloudmap:
          url: {url}
          backend: python
"""


_ODOO_ENSEMBLE = "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml"


_ODOO_TEMPLATE = "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template"


_PIPELINES = [
    f"git://unfurl.cloud/{project}.git#:.gitlab-ci.yml"
    for project in (
        "feb20a/dashboard",
        "onecommons/blueprints/odoo",
        "onecommons/std",
        "onecommons/unfurl-types",
    )
]


def _search(tmp_path: Path, *args: str) -> Tuple[int, str]:
    """``unfurl cloudmap search`` on the project in ``tmp_path``, whose cloudmap is a
    copy of ``expected_cloudmap.yaml``: its exit code and unstyled output."""
    project = tmp_path / "project"
    if not project.exists():
        fixture = Path(__file__).parent / "fixtures" / "expected_cloudmap.yaml"
        (tmp_path / "cloudmap.yaml").write_text(fixture.read_text())
        project.mkdir()
        (project / "unfurl.yaml").write_text(
            SEARCH_PROJECT.format(url=tmp_path / "cloudmap.yaml")
        )
    result = CliRunner().invoke(
        cli, ["--home", "", "cloudmap", "search", "--project", str(project), *args]
    )
    # rich-click styles its errors when GITHUB_ACTIONS is set
    return result.exit_code, click.unstyle(result.output)


@pytest.mark.parametrize(
    "args, keys",
    [
        (
            ["--kind", "artifacts", "--type", "cloudmap.artifacts.GitLabPipeline"],
            [("artifacts", key) for key in _PIPELINES],
        ),
        (
            ["--kind", "artifacts", "--filter", "/metadata/title=Odoo"],
            [("artifacts", _ODOO_ENSEMBLE), ("artifacts", _ODOO_TEMPLATE)],
        ),
        (
            ["--exists", "/metadata/spdx_licenses"],
            [
                ("repositories", "git://unfurl.cloud/onecommons/std.git"),
                ("repositories", "git://unfurl.cloud/onecommons/unfurl-types.git"),
            ],
        ),
        (
            ["--kind", "artifacts", "--text", "odoo"],
            [
                ("artifacts", _ODOO_ENSEMBLE),
                # by its key alone
                ("artifacts", "git://unfurl.cloud/onecommons/blueprints/odoo.git#:.gitlab-ci.yml"),
                ("artifacts", _ODOO_TEMPLATE),
                ("artifacts", "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest"),
                ("artifacts", "pkg:oci/odoo?repository_url=docker.io/library/odoo&tag=18"),
            ],
        ),
        (
            ["--type", "Odoo@unfurl.cloud/onecommons/blueprints/odoo"],
            [("services", "https://example.com/oodo")],
        ),
        (
            [
                "--kind",
                "artifacts",
                "--type",
                "cloudmap.artifacts.oci.Image",
                "--type",
                "cloudmap.artifacts.GitLabPipeline",
            ],
            [("artifacts", key) for key in _PIPELINES]
            + [
                ("artifacts", "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest"),
                ("artifacts", "pkg:oci/odoo?repository_url=docker.io/library/odoo&tag=18"),
            ],
        ),
        (["--text", "no such text"], []),
        (
            ["--key", _ODOO_ENSEMBLE],
            [("artifacts", _ODOO_ENSEMBLE), ("instantiations", _ODOO_ENSEMBLE)],
        ),
        (["--kind", "instantiations", "--key", _ODOO_ENSEMBLE], [("instantiations", _ODOO_ENSEMBLE)]),
        (["--key", "git://unfurl.cloud/nosuch.git"], []),
        (
            ["--any", "/private=true,/metadata/topics=library"],
            [
                ("repositories", "git://unfurl.cloud/feb20a/dashboard.git"),
                ("repositories", "git://unfurl.cloud/onecommons/std.git"),
            ],
        ),
        (
            [
                "--kind",
                "repositories",
                "--any",
                "/private=true,/metadata/topics=library",
                "--any",
                "/metadata/topics",
            ],
            [("repositories", "git://unfurl.cloud/onecommons/std.git")],
        ),
    ],
)
def test_search_on_the_command_line(
    tmp_path: Path, args: List[str], keys: List[Tuple[str, str]]
) -> None:
    code, output = _search(tmp_path, *args, "--output", "json")
    assert code == 0, output
    doc = json.loads(output)
    assert (doc["apiVersion"], doc["kind"]) == (API_VERSION, "CloudMap")
    found = [
        (section, key)
        for section, records in doc.items()
        if isinstance(records, dict)
        for key in records
    ]
    assert found == keys


def test_search_prints_yaml_text_and_at_most_its_limit(tmp_path: Path) -> None:
    pipelines = ["--kind", "artifacts", "--type", "cloudmap.artifacts.GitLabPipeline"]
    code, output = _search(tmp_path, *pipelines, "--output", "json")
    as_json = json.loads(output)
    code, output = _search(tmp_path, *pipelines, "--output", "yaml")
    assert code == 0, output
    assert YAML(typ="safe").load(output) == as_json

    code, output = _search(tmp_path, *pipelines)
    assert code == 0, output
    for key in _PIPELINES:
        assert key in output
    code, output = _search(tmp_path, "--text", "no such text")
    assert code == 0 and "No records match." in output

    code, output = _search(tmp_path, *pipelines, "--limit", "2", "--output", "json")
    assert code == 0, output
    limited = json.loads(output)["artifacts"]
    assert len(limited) == 2 and set(limited) <= set(_PIPELINES)


def test_a_text_matches_the_key_and_data_keys() -> None:
    """``text`` matches a record's key and its map keys with a character
    outside ``[A-Za-z0-9_]``, as git-sync's index does; not a field name, a
    label, or a key of the record's own ``type``."""
    from unfurl.cloudmap.db import _record_matcher

    key = "git://example.com/org/quokka.git"
    record = {
        "type": {"cloudmap.artifacts.Zebrafinch": None},
        "dependencies": {
            "implementation_requirements": {"Pangolin@unfurl.cloud/onecommons/std": None}
        },
        "references": {
            "git://example.com/org/narwhal.git#:pkg.yaml": {
                "cloudmap.artifacts.Package": {"vintagefield": "1.0"}
            }
        },
        "metadata": {"discovery": {"sources": {"git://example.com/org/okapi.git": None}}},
        "tags": [{"Axolotl.Thing": 1}],
        "the_labelled": {"plain_label": 2},
    }
    found = [
        "quokka",
        "org/quo",
        "PANGOLIN@unfurl",
        "narwhal.git#:pkg",
        "okapi",
        "axolotl.thing",
        "artifacts.package",
    ]
    missed = [
        "zebrafinch",
        "implementation_req",
        "the_labelled",
        "plain_label",
        "dependencies",
        "vintagefield",
    ]
    for text in found + missed:
        matcher = _record_matcher({}, (), (), text=text)
        assert matcher is not None
        assert matcher("artifacts", key, record) == (text in found), text


@pytest.mark.parametrize("self_first", [True, False])
def test_a_type_term_matches_as_git_sync_does(self_first: bool) -> None:
    """``<:`` and ``:>`` match a string, an array element or an object key at
    the path that is one of the names or, through ``extends``, a subtype or a
    supertype of one: git-sync's ``find_records_by_type_closure`` cases. An
    older record's ``extends`` lists the type itself first; a newer one's
    doesn't."""
    from unfurl.cloudmap.db import _record_matcher

    ancestors = {
        "Top": [],
        "Mid": ["Top"],
        # not flattened: Leaf reaches Top through Mid
        "Leaf": ["Mid"],
    }
    types: Dict[str, Any] = {
        name: {"extends": ([name] if self_first else []) + parents}
        for name, parents in ancestors.items()
    }
    types.update({"Cyc1": {"extends": ["Cyc2"]}, "Cyc2": {"extends": ["Cyc1"]}})
    things: Dict[str, Any] = {
        "string": {"type": {"Leaf": {}}, "reqs": "Mid"},
        "array": {"reqs": ["Leaf", 3]},
        "object": {"reqs": {"Top": None}},
        "nested": {"reqs": [{"Mid": 1}]},
        "number": {"reqs": 5},
        "missing": {},
        "unknown": {"reqs": {"Nowhere": None}},
        "cycle": {"reqs": "Cyc1"},
        "scalar": "Mid",
        "root": {"type": {"Top": {}}},
    }

    def found(
        filters: Sequence[str] = (),
        any: Sequence[str] = (),
        type_names: Sequence[str] = (),
    ) -> Set[str]:
        matcher = _record_matcher(types, type_names, filters, any_exprs=any)
        assert matcher is not None
        return {
            key for key, record in things.items() if matcher("artifacts", key, record)
        }

    cases = [
        ("/reqs<:Mid", {"string", "array"}),
        ("/reqs<:Top", {"string", "array", "object"}),
        ("/reqs:>Mid", {"string", "object"}),
        ("/reqs:>Leaf", {"string", "array", "object"}),
        ("/reqs:>Nowhere", {"unknown"}),
        ("/reqs<:Cyc2", {"cycle"}),
        ("/reqs:>Cyc1", {"cycle"}),
        ('/reqs<:["Leaf","Nowhere"]', {"array", "unknown"}),
    ]
    for expr, expected in cases:
        assert found([expr]) == expected, expr
        assert found(["!" + expr]) == set(things) - expected, expr
    assert found(any=["/reqs:>Mid"]) == {"string", "object"}
    assert found(type_names=["Top"]) == {"root", "string"}
    for bad in ("/reqs<:[]", "/reqs<:[1]", '/reqs:>["Top"]x', "!/reqs!=Top"):
        with pytest.raises(ValueError):
            _record_matcher(types, (), [bad])


def test_a_key_term_matches_the_key_or_a_versions_key() -> None:
    """``$key`` compares the record's key, or one of its versions' keys, as
    text with ``=``, ``!=`` and ``^=``; its negation matches a record none of
    whose keys does. ``/$key`` is a member named ``$key``."""
    from unfurl.cloudmap.db import _record_matcher

    records: Dict[Tuple[str, str], Any] = {
        ("artifacts", "pkg:npm/lib"): {"versions": {"@1.0": {}}, "marker": 1},
        ("artifacts", "key%x"): {"$key": "inside"},
        ("artifacts", "key_y"): {},
        ("artifacts", "keyAz"): {},
        ("artifacts", "Key%z"): {},
        ("artifacts", "42"): {},
        ("types", "Foo@unfurl.cloud/x"): {"versions": {"#v2": {}}},
    }

    def found(filters: Sequence[str] = (), any: Sequence[str] = ()) -> Set[str]:
        matcher = _record_matcher({}, (), filters, any_exprs=any)
        assert matcher is not None
        return {key for (section, key), r in records.items() if matcher(section, key, r)}

    everything = {key for _, key in records}
    lib = "pkg:npm/lib"
    cases = [
        (f"$key={lib}", {lib}),
        ("$key=pkg:npm/lib@1.0", {lib}),
        ('"$key"="pkg:npm/lib@1.0"', {lib}),
        ("$key^=pkg:npm/lib@1", {lib}),
        ("$key=pkg:npm/lib@2.0", set()),
        ("$key=Foo@unfurl.cloud/x#v2", {"Foo@unfurl.cloud/x"}),
        ("$key=42", {"42"}),
        ("$key^=key%", {"key%x"}),
        ("$key^=key_", {"key_y"}),
        ("$key^=key", {"key%x", "key_y", "keyAz"}),
        ("$key^=", everything),
    ]
    for expr, expected in cases:
        assert found([expr]) == expected, expr
        negated = expr.replace("=", "!=", 1) if "^=" not in expr else "!" + expr
        assert found([negated]) == everything - expected, negated
        assert found(["!" + expr]) == everything - expected, expr
    assert found(["$key!=pkg:npm/lib@1.0"]) == everything - {lib}, "none of its keys"
    assert found(["/$key=inside"]) == {"key%x"}, "a member named $key"
    assert found(any=["$key^=key%,$key^=key_"]) == {"key%x", "key_y"}
    assert found(any=["/marker,$key^=Key"]) == {lib, "Key%z"}
    assert found(["$key^=key", "$key!=key_y"]) == {"key%x", "keyAz"}
    assert found(["$key^=key"], any=["/$key,$key=keyAz"]) == {"key%x", "keyAz"}
    for bad in ("$key", "!$key", " $key ", "!$key!=x", "$key<:T", "$key:>T"):
        with pytest.raises(ValueError):
            _record_matcher({}, (), [bad])
    with pytest.raises(ValueError):
        _record_matcher({}, (), (), any_exprs=["/marker,$key"])


def test_a_wildcard_matches_any_member_or_element() -> None:
    """A ``*`` segment steps into every member of an object and every element
    of an array; a term matches if it matches at any of them, and its
    negation if it matches at none. In a quoted path, ``*`` is a member
    named ``*``."""
    from unfurl.cloudmap.db import _record_matcher

    def branch(status: Any) -> Dict[str, Any]:
        return {"branches": {"main": {"status": status}}}

    records: Dict[str, Any] = {
        "w1": {"upstream_refs": {"r1": branch("ahead"), "r2": branch("behind")}},
        "w2": {
            "upstream_refs": {
                "r1": {
                    "branches": {
                        "main": {"status": "diverged"},
                        "x": {"status": ["ahead"]},
                    }
                }
            }
        },
        "w3": {"upstream_refs": {"*": branch("even")}},
        "w4": {"upstream_refs": [branch("ahead")]},
        "w5": {"upstream_refs": "ahead"},
        "w6": {"flags": {"a": True, "b": None, "n": 5}},
    }

    def found(
        filters: Sequence[str] = (),
        any: Sequence[str] = (),
        exists: Sequence[str] = (),
    ) -> Set[str]:
        matcher = _record_matcher({}, (), filters, exists, any_exprs=any)
        assert matcher is not None
        return {key for key, r in records.items() if matcher("artifacts", key, r)}

    everything = set(records)
    status = "/upstream_refs/*/branches/*/status"
    cases = [
        (f"{status}=ahead", {"w1", "w2", "w4"}),
        (f"{status}^=div", {"w2"}),
        (f"{status}=even", {"w3"}),
        ("/upstream_refs/*/branches", {"w1", "w2", "w3", "w4"}),
        ("/upstream_refs/*", {"w1", "w2", "w3", "w4"}),
        ("/*=ahead", {"w5"}),
        ('"/upstream_refs/*/branches/main/status"=even', {"w3"}),
        ('"/upstream_refs/*/branches/main/status"=ahead', set()),
        ("/flags/*=true", {"w6"}),
        ("/flags/*=null", {"w6"}),
        ("/flags/*=5", {"w6"}),
        ("/flags/*=false", set()),
    ]
    for expr, expected in cases:
        assert found([expr]) == expected, expr
        assert found(["!" + expr]) == everything - expected, expr
    assert found([f"{status}!=ahead"]) == everything - {"w1", "w2", "w4"}
    assert found(exists=["/upstream_refs/*/branches"]) == {"w1", "w2", "w3", "w4"}
    assert found(any=[f"{status}=ahead,{status}=diverged"]) == {"w1", "w2", "w4"}
    assert found([f"{status}=ahead"], any=["$key=w4,$key=w2"]) == {"w2", "w4"}
    for bad in ("/flags/*=[1]", '/flags/*=["a"]', "/flags/*<:T", "!/flags/*:>T"):
        with pytest.raises(ValueError, match="with `\\*`"):
            _record_matcher({}, (), [bad])
    assert found(['"/flags/*"=[1]']) == set(), "a quoted `*` is a member"


def test_a_prefix_wildcard_matches_the_keys_with_the_prefix() -> None:
    """A ``<prefix>*`` segment steps into the members of an object whose key
    starts with the prefix, after ``~1`` and ``~0`` unescape, compared
    exactly; not into an array. A ``*`` elsewhere in an unquoted segment is
    an error; in a quoted path it is part of a key."""
    from unfurl.cloudmap.db import _record_matcher

    prod, staging = "git://unfurl.cloud/a", "git://staging.unfurl.cloud/b"

    def branch(status: str) -> Dict[str, Any]:
        return {"branches": {"main": {"status": status}}}

    records: Dict[str, Any] = {
        "p1": {"upstream_refs": {prod: branch("ahead"), staging: branch("diverged")}},
        "p2": {"upstream_refs": {staging: branch("ahead")}},
        "p3": {"upstream_refs": {"git://unfurl.cloud/": branch("diverged")}},
        "p4": {"weird": {'a%_"\\.x': 1, "a%Zx": 2, 'A%_"\\.y': 3, "a*": 7, "~/k": 8}},
        "p5": {"upstream_refs": [{"git://unfurl.cloud/c": branch("ahead")}]},
    }

    def found(filters: Sequence[str] = (), any: Sequence[str] = ()) -> Set[str]:
        matcher = _record_matcher({}, (), filters, any_exprs=any)
        assert matcher is not None
        return {key for key, r in records.items() if matcher("artifacts", key, r)}

    everything = set(records)
    unfurl_cloud = "/upstream_refs/git:~1~1unfurl.cloud~1*/branches/*/status"
    cases = [
        (f"{unfurl_cloud}=ahead", {"p1"}),
        (f"{unfurl_cloud}=diverged", {"p3"}),
        (f"{unfurl_cloud}^=div", {"p3"}),
        ("/upstream_refs/git:~1~1*/branches/*/status=ahead", {"p1", "p2"}),
        ("/upstream_refs/git:~1~1unfurl.cloud~1*", {"p1", "p3"}),
        ("/upstream_refs/0*", set()),
        ('/weird/a%_"\\.*=1', {"p4"}),
        ('/weird/a%_"\\.*=2', set()),
        ('/weird/a%_"\\.*=3', set()),
        ("/weird/a*=7", {"p4"}),
        ("/weird/~0~1*=8", {"p4"}),
        ('"/weird/a*"=7', {"p4"}),
        ('"/weird/a*"=1', set()),
    ]
    for expr, expected in cases:
        assert found([expr]) == expected, expr
        assert found(["!" + expr]) == everything - expected, expr
    assert found(any=[f"{unfurl_cloud}=ahead,{unfurl_cloud}=diverged"]) == {"p1", "p3"}
    for bad in ("/a/b*c=1", "/a/*b=1", "/a/**=1", "/x*=[1]", "/x*<:T", '"/\\\\x"=1'):
        with pytest.raises(ValueError):
            _record_matcher({}, (), [bad])
    with pytest.raises(ValueError):
        _record_matcher({}, (), (), ["/a/b*c"])


def test_search_finds_a_record_by_its_key(tmp_path: Path) -> None:
    code, output = _search(tmp_path, "--text", "example.com/OODO", "--output", "json")
    assert code == 0, output
    doc = json.loads(output)
    assert {s: list(r) for s, r in doc.items() if isinstance(r, dict)} == {
        "services": ["https://example.com/oodo"],
        "instantiations": [
            "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/"
            "onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml"
        ],
    }


def test_search_finds_the_record_holding_a_version_at_a_key() -> None:
    db = CloudMapDB(str(GRAPH_CASES_FIXTURE))
    for kind in ("", "artifacts"):
        found = [r.key for r in db.search(kind=kind, key="pkg:npm/lib@1.0")]
        assert found == ["pkg:npm/lib"], kind
    assert list(db.search(kind="components", key="pkg:npm/lib@1.0")) == []
    assert list(db.search(key="pkg:npm/lib@2.0")) == []

    from unfurl.cloudmap.db import _record_matcher

    # the server matches the raw document, where an unquoted version isn't a string
    matches = _record_matcher({}, (), (), key="pkg:npm/lib@1.0")
    assert matches is not None
    assert not matches("artifacts", "pkg:npm/lib", {"versions": {1.0: {}}})
    assert matches("artifacts", "pkg:npm/lib", {"versions": {1.0: {}, "@1.0": {}}})


def test_search_reads_the_file_path_names(tmp_path: Path) -> None:
    other = tmp_path / "other.yaml"
    other.write_text(
        json.dumps(
            {
                **CloudMapDB.make_empty_cloudmap(),
                "repositories": {"git://example.com/only/in-other.git": {"path": "x"}},
            }
        )
    )
    code, output = _search(tmp_path, "--path", str(other), "--output", "json")
    assert code == 0, output
    assert list(json.loads(output)["repositories"]) == ["git://example.com/only/in-other.git"]


@pytest.mark.parametrize(
    "args, message",
    [
        (["--filter", '/metadata/title={"a": 1}'], "filter value can't be an object"),
        (["--any", "/private=[1,"], "is not valid JSON"),
        (["--text", "ab"], "needs 3 letters or digits in a row"),
        (["--kind", "nonsense"], "'nonsense' is not one of"),
    ],
)
def test_search_refuses_what_the_endpoint_would(
    tmp_path: Path, args: List[str], message: str
) -> None:
    code, output = _search(tmp_path, *args)
    assert code == 2 and message in output, output


def test_search_prints_a_tree_for_each_record_found(tmp_path: Path) -> None:
    """Not for the instantiation at an artifact's url too."""
    code, output = _search(
        tmp_path, "--kind", "artifacts", "--filter", "/metadata/title=Odoo"
    )
    assert code == 0, output
    # a root's long url wraps onto lines of its own, which don't start with a kind
    kinds = ("Artifact ", "Instantiation ")
    roots = [line for line in output.splitlines() if line.startswith(kinds)]
    assert [root.split()[0] for root in roots] == ["Artifact", "Artifact"]
    assert _ODOO_ENSEMBLE in roots[0] or _ODOO_ENSEMBLE[:60] in roots[0]


# the --analyze value each URL got, in the last _analyze
modes: Dict[str, str] = {}


def _analyze(tmp_path: Path, monkeypatch, *args: str) -> Tuple[int, str, List[str]]:
    """``unfurl cloudmap analyze`` on the project ``_search`` makes, recording
    the URLs it would analyze instead of analyzing them."""
    from unfurl.cloudmap import CloudMap

    _search(tmp_path)  # makes the project
    analyzed: List[str] = []
    modes.clear()

    def analyze_url(self, url, analyze="default"):
        analyzed.append(url)
        modes[url] = analyze
        return None

    monkeypatch.setattr(CloudMap, "analyze_url", analyze_url)
    project = tmp_path / "project"
    result = CliRunner().invoke(
        cli, ["--home", "", "cloudmap", "analyze", "--project", str(project), *args]
    )
    return result.exit_code, click.unstyle(result.output), analyzed


def test_analyze_selects_records_as_search_does(tmp_path: Path, monkeypatch):
    prefix = "git://unfurl.cloud/onecommons/"
    code, output, analyzed = _analyze(
        tmp_path, monkeypatch, "--kind", "repositories", "--filter", f"$key^={prefix}"
    )
    assert code == 0, output
    fixture = CloudMapDB(str(tmp_path / "cloudmap.yaml"))
    expected = sorted(k for k in fixture.repositories if k.startswith(prefix))
    assert expected and sorted(analyzed) == expected
    # selected records are already there, so they're analyzed again by default
    assert set(modes.values()) == {"yes"}


def test_analyze_keeps_an_explicit_mode_for_a_selection(tmp_path: Path, monkeypatch):
    code, output, analyzed = _analyze(
        tmp_path, monkeypatch, "--analyze", "save-only", "--kind", "repositories"
    )
    assert code == 0, output
    assert analyzed and set(modes.values()) == {"save-only"}


def test_analyze_takes_urls_with_a_selection_but_not_type_names(
    tmp_path: Path, monkeypatch
):
    """Types are keyed by name, which isn't a URL to analyze."""
    code, output, analyzed = _analyze(
        tmp_path, monkeypatch, "https://example.com/given", "--text", "unfurl-types"
    )
    assert code == 0, output
    assert analyzed[0] == "https://example.com/given"
    # a URL given keeps analyze's default
    assert modes["https://example.com/given"] == "default"
    assert len(analyzed) > 1
    assert all("://" in url or url.startswith("pkg:") for url in analyzed)


def test_analyze_needs_urls_or_a_selection(tmp_path: Path, monkeypatch):
    code, output, analyzed = _analyze(tmp_path, monkeypatch)
    assert code == 2
    assert "give URLs, or options that select records" in output
    assert not analyzed


def test_analyze_says_when_a_selection_matches_nothing(tmp_path: Path, monkeypatch):
    code, output, analyzed = _analyze(
        tmp_path, monkeypatch, "--filter", "$key^=git://nowhere.example/"
    )
    assert code == 0, output
    assert "No records match." in output
    assert not analyzed


def test_a_records_commit_subject_fits_a_git_host():
    from unfurl.cloudmap import records_subject

    assert records_subject("Analyze", ["git://unfurl.cloud/a/b.git"]) == (
        "Analyze git://unfurl.cloud/a/b.git"
    )
    assert records_subject("Analyze", ["a", "b"]) == "Analyze 2 records"
    long = records_subject("Add", ["git://unfurl.cloud/x/" + "y" * 100])
    assert len(long) == 72 and long.endswith("…")
