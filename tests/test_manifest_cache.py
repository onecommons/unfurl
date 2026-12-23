"""When a changed file stops an ensemble being loaded from the manifest cache."""

import io
import os
import pickle
import sys
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

import pytest
import tosca
from click.testing import CliRunner

from unfurl.job import JobOptions, Runner, create_job
from unfurl.localenv import LocalEnv
from unfurl.planrequests import TaskRequest, create_task_request
from unfurl.testing import init_project
from unfurl.util import UnfurlError
from unfurl.yamlloader import make_yaml
from unfurl.yamlmanifest import YamlManifest

# like a project made with `unfurl init`: its root is the "spec" repository, the
# blueprint is included from it and ensemble.py imports modules from both
ENSEMBLE_YAML = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
+include-blueprint:
  file: ensemble-template.yaml
  repository: spec
spec:
  service_template:
    +?include: ensemble.py
    metadata:
      in_ensemble: one
"""

TEMPLATE_YAML = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    metadata:
      in_template: one
"""

ENSEMBLE_PY = """\
import tosca
import tosca_repositories.spec.spec_module as spec_module
from tosca_repositories.spec.spec_types import Shared
from .lib import HELPER, LIB


class Thing(tosca.nodes.Root):
    ensemble: str
    lib: str
    helper: str
    spec: str
    more: str


thing = Thing(
    "thing",
    ensemble="one",
    lib=LIB,
    helper=HELPER,
    spec=spec_module.SPEC,
    more=spec_module.MORE,
)
shared = Shared("shared")
"""

SPEC_TYPES_PY = """\
import tosca


class Shared(tosca.nodes.Root):
    label: str = 'one'

    def _mode(self) -> str:
        return tosca.global_state_mode()

    mode: str = tosca.Computed(factory=_mode)
"""

FILES = {
    "ensemble/ensemble.yaml": ENSEMBLE_YAML,
    "ensemble-template.yaml": TEMPLATE_YAML,
    "ensemble/ensemble.py": ENSEMBLE_PY,
    "ensemble/lib.py": "from .helper import HELPER\n\nLIB = 'one'\n",
    "ensemble/helper.py": "HELPER = 'one'\n",
    "spec_module.py": "from .more import MORE\n\nSPEC = 'one'\n",
    "more.py": "MORE = 'one'\n",
    # a type, so ensemble.py's conversion imports this module's conversion
    "spec_types.py": SPEC_TYPES_PY,
}

# the value each file sets
VALUES = {
    "ensemble/ensemble.yaml": "in_ensemble",
    "ensemble-template.yaml": "in_template",
    "ensemble/ensemble.py": "ensemble",
    "ensemble/lib.py": "lib",
    "ensemble/helper.py": "helper",
    "spec_module.py": "spec",
    "more.py": "more",
    "spec_types.py": "shared",
}


def _forget_modules() -> None:
    for name in list(sys.modules):
        if name.startswith(("service_template", "tosca_repositories.spec")):
            sys.modules.pop(name, None)


@pytest.fixture
def project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[Path]:
    """A project whose ensemble.py is converted as ``request.param`` says, returning its ensemble's path."""
    conversions = getattr(request, "param", "pycache")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "abort")
    monkeypatch.setattr(sys, "pycache_prefix", None)
    monkeypatch.setattr(sys, "dont_write_bytecode", conversions == "beside")
    init_project(CliRunner(), env=dict(UNFURL_HOME=""))
    for name, content in FILES.items():
        (tmp_path / name).write_text(content)
    if conversions == "pycache":
        (tmp_path / "__pycache__").mkdir(exist_ok=True)
        (tmp_path / "ensemble" / "__pycache__").mkdir(exist_ok=True)
    _forget_modules()
    yield tmp_path / "ensemble" / "ensemble.yaml"
    _forget_modules()


@pytest.fixture
def restored(monkeypatch: pytest.MonkeyPatch) -> List[Optional[YamlManifest]]:
    """What each load got from the cache: the manifest, or None if the cache wasn't used."""
    results: List[Optional[YamlManifest]] = []
    restore = YamlManifest.restore_from_pickle

    def spy(pickle_path: str, local_env: LocalEnv) -> Optional[YamlManifest]:
        results.append(restore(pickle_path, local_env))
        return results[-1]

    monkeypatch.setattr(YamlManifest, "restore_from_pickle", staticmethod(spy))
    return results


def _load(ensemble: Path, readonly: bool = False) -> YamlManifest:
    _forget_modules()
    return LocalEnv(
        str(ensemble),
        homePath="",
        overrides=dict(UNFURL_SKIP_UPSTREAM_CHECK=True),
        readonly=readonly,
    ).get_manifest()


def _values(manifest: YamlManifest) -> Dict[str, str]:
    assert manifest.tosca
    thing = manifest.tosca.get_template("thing")
    assert thing
    values = {name: thing.properties[name] for name in ("ensemble", "lib", "helper", "spec", "more")}
    shared = manifest.tosca.get_template("shared")
    assert shared
    values["shared"] = shared.properties["label"]
    metadata = manifest.manifest.expanded["spec"]["service_template"]["metadata"]
    values.update((name, metadata[name]) for name in ("in_ensemble", "in_template"))
    return values


def _edit(path: Path, root: Path) -> None:
    """Change "one" to "two", keeping the size, and give it a time after every file the loads wrote."""
    path.write_text(path.read_text().replace("one", "two"))
    later = max(
        os.stat(os.path.join(d, f)).st_mtime_ns for d, _, files in os.walk(root) for f in files
    ) + 1_000_000_000
    os.utime(path, ns=(later, later))


@pytest.mark.parametrize("project", ["pycache", "beside"], indirect=True)
@pytest.mark.parametrize("changed", list(FILES))
def test_a_changed_file_stops_the_cache_being_used(
    project: Path, restored: List[Optional[YamlManifest]], changed: str
) -> None:
    """``project`` names where ensemble.py's conversion goes: ``__pycache__``, or beside it
    when bytecode isn't written, where it isn't saved since ensemble.yaml is the manifest."""
    first = _load(project)
    assert set(_values(first).values()) == {"one"}
    first._save_cache()  # as a job does
    assert _load(project) is restored[-1], "an unchanged project should use the cache"

    _edit(project.parent.parent / changed, project.parent.parent)
    manifest = _load(project)
    assert restored[-1] is None, f"the cache was used after {changed} changed"
    assert _values(manifest)[VALUES[changed]] == "two"


def test_a_regenerated_conversion_doesnt_stop_the_cache_being_used(
    project: Path, restored: List[Optional[YamlManifest]]
) -> None:
    """Another ensemble's load can regenerate a conversion this one imports, from the same sources."""
    root = project.parent.parent
    _load(project)._save_cache()
    conversion = root / "__pycache__" / "spec_types.yaml"
    assert conversion.exists()
    later = conversion.stat().st_mtime_ns + 1_000_000_000
    os.utime(conversion, ns=(later, later))
    assert _load(project) is restored[-1]


def test_an_edit_doesnt_regenerate_the_conversions_that_dont_depend_on_it(
    project: Path,
) -> None:
    root = project.parent.parent
    _load(project)
    conversion = root / "__pycache__" / "spec_types.yaml"
    written = conversion.stat().st_mtime_ns
    _edit(root / "ensemble" / "ensemble.py", root)
    assert _values(_load(project))["ensemble"] == "two"
    assert conversion.stat().st_mtime_ns == written, "spec_types.py's conversion was regenerated"


def test_an_invalidated_cache_is_saved_again_by_a_load_that_doesnt_save(
    project: Path, restored: List[Optional[YamlManifest]]
) -> None:
    _load(project)._save_cache()
    _edit(project.parent.parent / "more.py", project.parent.parent)
    assert _load(project) is not restored[-1]
    # a read-only command doesn't save the manifest, but it can save the cache it couldn't use
    manifest = _load(project)
    assert manifest is restored[-1], "the next load should use the cache the last one saved"
    assert _values(manifest)["more"] == "two"


@pytest.mark.parametrize("anchors", [False, True])
def test_a_cache_saved_by_a_readonly_load_can_be_deployed(
    project: Path, restored: List[Optional[YamlManifest]], anchors: bool
) -> None:
    text = "# the ensemble\n" + ENSEMBLE_YAML.replace(
        "in_ensemble: one", "in_ensemble: one  # a comment"
    )
    if anchors:
        text += "dsl:\n  base: &base\n    a: 1\n  same: *base\n"
    project.write_text(text)
    _load(project)._save_cache()
    _edit(project.parent.parent / "more.py", project.parent.parent)
    assert _load(project, readonly=True).manifest.readonly  # saves the cache again
    assert restored[-1] is None

    manifest = _load(project)
    assert manifest is restored[-1], "the deploy should use the cache"
    job = Runner(manifest).run(JobOptions(skip_save=False, startTime=1))
    assert job and not job.unexpectedAbort, job and job.unexpectedAbort
    saved = project.read_text()
    assert "status:" in saved and saved != text
    for line in text.splitlines():
        assert line in saved.splitlines()

    # and the cache the deploy saved is readonly for a readonly command
    manifest = _load(project, readonly=True)
    assert manifest is restored[-1]
    with pytest.raises(UnfurlError, match="set to readonly"):
        manifest.manifest.save()


@pytest.mark.parametrize("tag", ["", "!!omap"])
def test_a_pickled_document_keeps_its_comments(tag: str) -> None:
    text = f"""\
# the document
base: &base
  a: 1  # a comment
same: *base
merged:
  <<: *base
  b: 2
nested: {tag}
{"- c: 1  # in an ordered map" if tag else "  c: 1  # nested"}
"""
    doc = make_yaml().load(text)
    expected = io.StringIO()
    make_yaml().dump(doc, expected)
    assert expected.getvalue().count("#") == 3
    pickled = io.StringIO()
    make_yaml().dump(pickle.loads(pickle.dumps(doc)), pickled)
    assert pickled.getvalue() == expected.getvalue()


OTHER_ENSEMBLE = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      node_templates:
        remote:
          type: tosca.nodes.Root
          metadata:
            label: one
"""


def test_a_changed_external_ensemble_stops_the_cache_being_used(
    project: Path, restored: List[Optional[YamlManifest]]
) -> None:
    other = project.parent.parent / "other" / "ensemble.yaml"
    other.parent.mkdir()
    other.write_text(OTHER_ENSEMBLE)
    project.write_text(
        project.read_text()
        + "environment:\n  external:\n    other:\n      instance: root\n      manifest:\n        file: ../other/ensemble.yaml\n"
    )

    def label(manifest: YamlManifest) -> str:
        externals = [external for external, _ in manifest._importedManifests.values()]
        assert len(externals) == 1, externals
        assert externals[0].tosca
        remote = externals[0].tosca.get_template("remote")
        assert remote
        return remote.toscaEntityTemplate.entity_tpl["metadata"]["label"]

    first = _load(project)
    assert label(first) == "one"
    first._save_cache()
    assert _load(project) is restored[-1]

    _edit(other, project.parent.parent)
    manifest = _load(project)
    assert restored[-1] is None, "the cache was used after the external ensemble changed"
    assert label(manifest) == "two"


def test_a_restored_manifest_runs_python_in_runtime_mode(
    project: Path,
    restored: List[Optional[YamlManifest]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _load(project)._save_cache()
    # a new process starts in "parse" mode, which a load from YAML ends
    monkeypatch.setattr(tosca.global_state, "mode", "parse")
    manifest = _load(project)
    assert manifest is restored[-1]
    assert Runner(manifest).run(JobOptions(planOnly=True, skip_save=True))
    assert manifest.rootResource
    shared = manifest.rootResource.find_instance("shared")
    assert shared and shared.attributes["mode"] == "runtime"



# the namespace's tasks connect to "used"; "unused" is another cluster's connection
INLINE_CONNECTION_ENSEMBLE = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: tosca_plugins/k8s.yaml
    topology_template:
      node_templates:
        used:
          type: unfurl.nodes.K8sCluster
          directives: [discover]
          requirements:
            - default_connection:
                relationship:
                  type: unfurl.relationships.ConnectsTo.K8sCluster
                  default_for: SELF
                  properties: {api_server: "https://used.example", token: fake-used-token}
        unused:
          type: unfurl.nodes.K8sCluster
          directives: [discover]
          requirements:
            - default_connection:
                relationship:
                  type: unfurl.relationships.ConnectsTo.K8sCluster
                  default_for: SELF
                  properties: {api_server: "https://unused.example", token: fake-unused-token, insecure: true}
        ns:
          type: unfurl.nodes.K8sNamespace
          requirements: [{host: used}]
          properties: {name: ns}
"""


def _environs(manifest: YamlManifest) -> Tuple[Dict[str, str], Dict[str, str]]:
    """The Kubernetes variables in the root's environment and that of a task on the namespace."""
    assert manifest.rootResource
    ns = manifest.rootResource.find_instance("ns")
    assert ns
    job = create_job(manifest, JobOptions(skip_save=True, skip_local_install=True))
    request = create_task_request(job.jobOptions, "Standard.configure", ns, "test")
    assert isinstance(request, TaskRequest)
    task = job.create_task(request.configSpec, ns)
    def kube(env: Dict[str, str]) -> Dict[str, str]:
        return {name: value for name, value in env.items() if name.startswith(("KUBE", "HELM_"))}

    return kube(manifest.rootResource.environ), kube(task.get_environment(False))


def test_a_restored_manifest_has_the_environment_of_a_load(
    project: Path,
    restored: List[Optional[YamlManifest]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A node template's inline connection sets environment variables only for the tasks it's available to."""
    for name in list(os.environ):
        if name.startswith(("KUBE", "HELM_")):
            monkeypatch.delenv(name)
    project.write_text(INLINE_CONNECTION_ENSEMBLE)
    first = _load(project)
    # instantiate the templates, then save the cache as a deploy does
    assert Runner(first).run(JobOptions(planOnly=True, skip_save=True))
    root_env, task_env = _environs(first)
    assert not root_env
    assert task_env["KUBE_HOST"] == "https://used.example"
    assert "KUBE_INSECURE" not in task_env
    first._save_cache()

    manifest = _load(project)
    assert manifest is restored[-1]
    assert _environs(manifest) == (root_env, task_env)


def test_the_cache_is_readable_only_by_its_owner(project: Path) -> None:
    """A cache file written before the owner-only mode was set gets it on the next save."""
    pickle_path = Path(YamlManifest.get_manifest_cache_path(str(project)))
    pickle_path.parent.mkdir(exist_ok=True)
    pickle_path.write_bytes(b"")
    pickle_path.chmod(0o644)
    _load(project)._save_cache()
    assert pickle_path.stat().st_size
    assert pickle_path.stat().st_mode & 0o777 == 0o600


SHARED_BLUEPRINT = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    topology_template:
      inputs:
        domain:
          type: string
"""

BLUEPRINT_ENSEMBLE = """\
apiVersion: unfurl/v1.0.0
kind: Ensemble
+include-blueprint:
  file: ../shared-template.yaml
"""

# staging's environment and prod's external are the outer project's; prod's inputs are its folder's project
OUTER_PROJECT_YAML = """\
apiVersion: unfurl/v1.0.0
kind: Project
+?include-local: local/unfurl.yaml
environments:
  staging:
    inputs:
      domain: staging.example
      tag: one
  prod:
    external:
      staging:
        instance: root
        manifest:
          file: staging/ensemble.yaml
ensembles:
  - file: staging/ensemble.yaml
    environment: staging
  - file: prod/ensemble.yaml
    environment: prod
"""

PROD_PROJECT_YAML = """\
apiVersion: unfurl/v1.0.0
kind: Project
default_environment: prod
environments:
  prod:
    inputs:
      domain: prod.example
ensembles:
  - file: ensemble.yaml
    environment: prod
"""

STAGING_PROJECT_YAML = """\
apiVersion: unfurl/v1.0.0
kind: Project
environments: {}
ensembles:
  - file: ensemble.yaml
    environment: staging
"""


def test_an_external_ensembles_project_doesnt_replace_the_environment(
    project: Path, restored: List[Optional[YamlManifest]]
) -> None:
    """prod imports staging; a blueprint they share requires an input each environment sets.
    A change to staging's environment invalidates prod's cache only after restoring staging
    made staging's folder project the outer project's parent."""
    root = project.parent.parent
    (root / "shared-template.yaml").write_text(SHARED_BLUEPRINT)
    (root / "unfurl.yaml").write_text(OUTER_PROJECT_YAML)
    for name, project_yaml in (("staging", STAGING_PROJECT_YAML), ("prod", PROD_PROJECT_YAML)):
        (root / name).mkdir()
        (root / name / "ensemble.yaml").write_text(BLUEPRINT_ENSEMBLE)
        (root / name / "unfurl.yaml").write_text(project_yaml)
    prod = root / "prod" / "ensemble.yaml"

    def domains(manifest: YamlManifest) -> Tuple[str, str]:
        externals = [external for external, _ in manifest._importedManifests.values()]
        assert len(externals) == 1, externals
        return (
            manifest.manifest.expanded["spec"]["inputs"]["domain"],
            externals[0].manifest.expanded["spec"]["inputs"]["domain"],
        )

    first = _load(prod)
    assert domains(first) == ("prod.example", "staging.example")
    first._save_cache()
    assert _load(prod) is restored[-1]

    _edit(root / "unfurl.yaml", root)
    manifest = _load(prod)
    assert restored[-1] is None, "the cache was used after staging's environment changed"
    assert domains(manifest) == ("prod.example", "staging.example")
    assert manifest.localEnv
    assert manifest.localEnv.get_context()["inputs"]["domain"] == "prod.example"
