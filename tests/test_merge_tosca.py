"""``merge: tosca`` in an include: a template's requirements replace the included ones with the same name."""

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from git import Repo

from unfurl.job import JobOptions, Runner
from unfurl.localenv import LocalEnv
from unfurl.merge import merge_tosca_template
from unfurl.server.endpoints import _apply_ensemble_patch
from unfurl.server.redacted import Encrypter
from unfurl.support import Status
from unfurl.to_json import to_deployment
from unfurl.util import UnfurlError
from unfurl.yamlmanifest import YamlManifest

SERVICE_TEMPLATE = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  Plugin:
    derived_from: tosca.nodes.Root
    interfaces:
      Standard:
        operations:
          configure: echo plugin
  Cache:
    derived_from: tosca.nodes.Root
  Site:
    derived_from: tosca.nodes.Root
    properties:
      title: {type: string}
      theme: {type: string}
    requirements:
      - db: {node: Plugin, occurrences: [0, 1]}
      - cache: {node: Cache, occurrences: [0, 1]}
      - plugin: {node: Plugin, occurrences: [0, UNBOUNDED]}
    interfaces:
      Standard:
        operations:
          configure: echo site
topology_template:
  node_templates:
    site:
      type: Site
      properties: {title: blueprint, theme: blueprint}
      requirements:
        - db: main_db
        - cache: {node: Cache, metadata: {from: blueprint}}
        - plugin: {node: shop, metadata: {from: blueprint}}
    main_db: {type: Plugin}
    shop: {type: Plugin, directives: [default]}
    seo: {type: Plugin}
    forms: {type: Plugin}
"""

INCLUDE_BLUEPRINT = """
+include-blueprint:
  file: blueprint.yaml
{merge}
spec:
  service_template:
    topology_template:
      node_templates:
        site:
          properties: {{title: mine}}
{requirements}
"""

INCLUDE_SERVICE_TEMPLATE = """
spec:
  service_template:
    +include:
      file: service_template.yaml
    {merge}
    topology_template:
      node_templates:
        site:
          properties: {{title: mine}}
{requirements}
"""

Requirements = List[Tuple[str, Optional[str], bool]]


def _write(
    path: Path,
    requirements: Optional[str],
    merge: str = "merge: tosca",
    ensemble: str = INCLUDE_BLUEPRINT,
) -> None:
    if not (path / ".git").exists():
        Repo.init(path).index.commit("initial")
    (path / "unfurl.yaml").write_text("apiVersion: unfurl/v1.0.0\nkind: Project\n")
    (path / "service_template.yaml").write_text(SERVICE_TEMPLATE)
    (path / "blueprint.yaml").write_text(
        "spec:\n  service_template:\n"
        + "".join(f"    {line}\n" for line in SERVICE_TEMPLATE.splitlines())
    )
    text = ensemble.format(
        merge="  " + merge,
        requirements=requirements and f"          requirements: {requirements}" or "",
    )
    (path / "ensemble.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Ensemble\n" + text
    )


def _load(path: Path) -> YamlManifest:
    return YamlManifest(localEnv=LocalEnv(str(path / "ensemble.yaml")))


def _site(manifest: YamlManifest) -> Dict[str, Any]:
    assert manifest.tosca
    site = manifest.tosca.get_template("site")
    assert site
    return site.toscaEntityTemplate.entity_tpl


def _requirements(manifest: YamlManifest) -> Requirements:
    """The name and target of each of the site's requirements, and if it has the blueprint's metadata."""
    found: Requirements = []
    for requirement in _site(manifest).get("requirements") or []:
        for name, value in requirement.items():
            if isinstance(value, str):
                value = {"node": value}
            found.append(
                (name, value.get("node"), "from" in (value.get("metadata") or {}))
            )
    return found


DB = ("db", "main_db", False)
CACHE = ("cache", "Cache", True)
SHOP = ("plugin", "shop", True)


@pytest.fixture(autouse=True)
def no_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNFURL_HOME", "")


@pytest.mark.parametrize(
    "ensemble",
    [INCLUDE_BLUEPRINT, INCLUDE_SERVICE_TEMPLATE],
    ids=["blueprint", "service_template"],
)
@pytest.mark.parametrize(
    "requirements,expected",
    [
        (None, [DB, CACHE, SHOP]),
        ("[]", [DB, CACHE, SHOP]),
        ("[plugin: seo]", [DB, CACHE, ("plugin", "seo", True)]),
        (
            "[{plugin: seo}, {plugin: forms}]",
            [DB, CACHE, ("plugin", "seo", False), ("plugin", "forms", False)],
        ),
        (
            "[{plugin: seo}, {plugin: {node: shop}}]",
            [DB, CACHE, ("plugin", "seo", False), SHOP],
        ),
        ("[{+%: append, plugin: seo}]", [DB, CACHE, ("plugin", "seo", True)]),
        ("[plugin: {+%: whiteout}]", [DB, CACHE]),
        ("[{db: {+%: whiteout}}, {plugin: {+%: whiteout}}]", [CACHE]),
        ("[missing: {+%: whiteout}]", [DB, CACHE, SHOP]),
    ],
    ids=[
        "none",
        "empty",
        "changed",
        "several",
        "added",
        "append",
        "removed",
        "removed two",
        "removed nothing",
    ],
)
def test_the_ensembles_requirements_replace_the_blueprints(
    tmp_path: Path,
    ensemble: str,
    requirements: Optional[str],
    expected: Requirements,
) -> None:
    _write(tmp_path, requirements, ensemble=ensemble)
    manifest = _load(tmp_path)
    assert _requirements(manifest) == expected
    assert _site(manifest)["properties"] == {"title": "mine", "theme": "blueprint"}


@pytest.mark.parametrize(
    "requirements,expected",
    [
        ("[]", [DB, CACHE, SHOP]),
        ("[plugin: seo]", [DB, CACHE, ("plugin", "seo", False)]),
        (
            "[{plugin: seo}, {plugin: forms}]",
            [DB, CACHE, SHOP, ("plugin", "seo", False), ("plugin", "forms", False)],
        ),
    ],
)
def test_without_the_setting_requirements_are_added_to_the_blueprints(
    tmp_path: Path, requirements: str, expected: Requirements
) -> None:
    _write(tmp_path, requirements, merge="")
    assert _requirements(_load(tmp_path)) == expected


def test_merging_changes_neither_template() -> None:
    old = {"requirements": [{"db": {"node": "a", "metadata": {"x": 1}}}]}
    new = {"requirements": [{"db": {"metadata": {"y": 2}}}]}
    merged = merge_tosca_template("site", old, new)
    assert merged == {
        "requirements": [{"db": {"node": "a", "metadata": {"x": 1, "y": 2}}}]
    }
    assert old == {"requirements": [{"db": {"node": "a", "metadata": {"x": 1}}}]}
    assert new == {"requirements": [{"db": {"metadata": {"y": 2}}}]}


@pytest.mark.parametrize("item", ["{db: a, plugin: b}", "{}", "db"])
def test_a_malformed_requirement_is_an_error(tmp_path: Path, item: str) -> None:
    _write(tmp_path, f"[{item}]")
    with pytest.raises(UnfurlError, match="must be a map with one key"):
        _load(tmp_path)


def _save(path: Path, *plugins: str, db: bool = True, cache: str = "") -> object:
    """Save the site's requirements as /update_ensemble does, and return them as they are in the file."""
    manifest = _load(path)
    dependencies = [{"name": "plugin", "match": name} for name in plugins]
    if db:
        dependencies.insert(0, {"name": "db", "match": "main_db"})
    if cache:
        dependencies.append({"name": "cache", "match": cache})
    patch = {
        "__typename": "ResourceTemplate",
        "name": "site",
        "type": "Site",
        "dependencies": dependencies,
    }
    _apply_ensemble_patch([patch], manifest, Encrypter(lambda: None))
    manifest.manifest.save()
    topology = manifest.manifest.config["spec"]["service_template"]["topology_template"]
    return topology["node_templates"]["site"].get("requirements")


def _edit_blueprint(path: Path, old: str, new: str) -> None:
    for name in ("blueprint.yaml", "service_template.yaml"):
        text = (path / name).read_text()
        assert text.count(old) == 1
        (path / name).write_text(text.replace(old, new))


SEO = ("plugin", "seo", False)
FORMS = ("plugin", "forms", False)
REMOVED = {"+%": "whiteout"}


@pytest.mark.parametrize(
    "ensemble",
    [INCLUDE_BLUEPRINT, INCLUDE_SERVICE_TEMPLATE],
    ids=["blueprint", "service_template"],
)
def test_saving_removes_the_blueprints_matches(tmp_path: Path, ensemble: str) -> None:
    """No template matches the site's "cache", so clients leave it out of what they save."""
    _write(tmp_path, None, ensemble=ensemble)
    _save(tmp_path, "seo", "forms")
    assert _requirements(_load(tmp_path)) == [CACHE, DB, SEO, FORMS]
    for _ in range(2):  # saving again keeps them removed
        removed = [{"db": REMOVED}, {"plugin": REMOVED}]
        assert _save(tmp_path, db=False) == removed
        assert _requirements(_load(tmp_path)) == [CACHE]
    assert _save(tmp_path, "seo", db=False) == [
        {"plugin": {"node": "seo"}},
        {"db": REMOVED},
    ]
    assert _requirements(_load(tmp_path)) == [CACHE, ("plugin", "seo", True)]


def test_a_saved_template_inherits_what_the_blueprint_adds_later(
    tmp_path: Path,
) -> None:
    _write(tmp_path, None)
    cache = "cache: {node: Cache, metadata: {from: blueprint}}"
    _edit_blueprint(tmp_path, f"- {cache}", "- plugin: forms")
    _save(tmp_path, "seo", "forms")
    assert _requirements(_load(tmp_path)) == [DB, SEO, FORMS]
    _edit_blueprint(tmp_path, "- plugin: forms", f"- {cache}")
    assert _requirements(_load(tmp_path)) == [CACHE, DB, SEO, FORMS]


def test_a_removal_the_blueprint_no_longer_needs(tmp_path: Path) -> None:
    _write(tmp_path, None)
    assert _save(tmp_path) == [{"db": {"node": "main_db"}}, {"plugin": REMOVED}]
    _edit_blueprint(tmp_path, "- plugin: {node: shop, metadata: {from: blueprint}}", "")
    assert _requirements(_load(tmp_path)) == [CACHE, DB]
    assert _save(tmp_path) == [{"db": {"node": "main_db"}}]


def test_a_removal_in_a_template_the_blueprint_does_not_have(tmp_path: Path) -> None:
    _write(tmp_path, "[{db: main_db}, {plugin: {+%: whiteout}}]")
    ensemble = tmp_path / "ensemble.yaml"
    text = ensemble.read_text().replace(
        "        site:\n", "        other:\n          type: Site\n"
    )
    ensemble.write_text(text.replace("{title: mine}", "{title: mine, theme: mine}"))
    manifest = _load(tmp_path)
    assert manifest.tosca
    other = manifest.tosca.get_template("other")
    assert other and other.toscaEntityTemplate.entity_tpl["requirements"] == [
        {"db": "main_db"}
    ]


def test_a_template_only_the_ensemble_has_is_saved_without_removals(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "[{plugin: seo}]")
    ensemble = tmp_path / "ensemble.yaml"
    _edit_blueprint(tmp_path, "    site:\n", "    other:\n")
    text = ensemble.read_text().replace(
        "        site:\n", "        site:\n          type: Site\n"
    )
    ensemble.write_text(text.replace("{title: mine}", "{title: mine, theme: mine}"))
    assert _save(tmp_path, db=False) == []


def test_saving_a_match_for_a_requirement_the_blueprint_left_open(
    tmp_path: Path,
) -> None:
    _write(tmp_path, None)
    assert _save(tmp_path, "shop", cache="redis") == [
        {"db": {"node": "main_db"}},
        {"plugin": {"node": "shop"}},
        {"cache": {"node": "redis"}},
    ]


def test_saving_without_the_setting_is_unchanged(tmp_path: Path) -> None:
    _write(tmp_path, None, merge="")
    assert _save(tmp_path, db=False) is None
    assert _save(tmp_path, "seo", db=False) == [{"plugin": {"node": "seo"}}]


def test_a_removed_match_is_not_deployed(tmp_path: Path) -> None:
    _write(tmp_path, None)
    _save(tmp_path, "seo", "forms")
    job = Runner(_load(tmp_path)).run(JobOptions(startTime=1))
    assert job and job.status == Status.ok, job and job.summary()
    assert "shop" not in {task.target.name for task in job.workDone.values()}
    exported = to_deployment(LocalEnv(str(tmp_path / "ensemble.yaml")))
    connections = exported["Resource"]["site"]["connections"]
    assert [c["match"] for c in connections if c["name"] == "plugin"] == [
        "seo",
        "forms",
    ]
    # the job saved the ensemble's own requirements, not the merged ones
    assert _requirements(_load(tmp_path)) == [CACHE, DB, SEO, FORMS]
    assert "shop" not in (tmp_path / "ensemble.yaml").read_text()


def test_saving_a_deployment_blueprints_template(tmp_path: Path) -> None:
    _write(tmp_path, None)
    template = "{type: Site, requirements: [{db: main_db}, {plugin: shop}]}"
    with (tmp_path / "blueprint.yaml").open("a") as f:
        f.write(
            "  deployment_blueprints:\n    prod:\n      resource_templates:\n"
            f"        site: {template}\n"
        )
    manifest = _load(tmp_path)
    site = {"name": "site", "type": "Site", "dependencies": []}
    patch = {
        "__typename": "DeploymentTemplate",
        "name": "prod",
        "ResourceTemplate": {"site": site},
    }
    _apply_ensemble_patch([patch], manifest, Encrypter(lambda: None))
    manifest.manifest.save()
    manifest = _load(tmp_path)
    saved, expanded = (
        doc["spec"]["deployment_blueprints"]["prod"]["resource_templates"]["site"]
        for doc in (manifest.manifest.config, manifest.manifest.expanded)
    )
    assert saved["requirements"] == [{"db": REMOVED}, {"plugin": REMOVED}]
    assert expanded["requirements"] == []


def test_saving_keeps_the_blueprints_default_connections(tmp_path: Path) -> None:
    """The export leaves default connections out, so clients can't save them."""
    _write(tmp_path, None)
    connection = (
        "- connection: {node: seo, relationship: "
        "{type: tosca.relationships.ConnectsTo, default_for: ANY}}\n"
    )
    _edit_blueprint(tmp_path, "- db: main_db", connection.strip())
    exported = to_deployment(LocalEnv(str(tmp_path / "ensemble.yaml")))
    dependencies = exported["ResourceTemplate"]["site"]["dependencies"]
    assert "connection" not in [d["name"] for d in dependencies]
    _save(tmp_path, "forms")
    assert _requirements(_load(tmp_path))[0] == ("connection", "seo", False)
