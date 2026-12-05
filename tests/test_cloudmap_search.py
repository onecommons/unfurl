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
            + [("artifacts", "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest")],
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
    roots = [line for line in output.splitlines() if line[:1].isalpha()]
    assert [root.split()[0] for root in roots] == ["Artifact", "Artifact"]
    assert _ODOO_ENSEMBLE in roots[0] or _ODOO_ENSEMBLE[:60] in roots[0]
