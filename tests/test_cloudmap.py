"""The tests whose expected results this file's __main__ block regenerates, and the integration
tests that share test_create's project. The other cloudmap tests are in test_cloudmap_*.py."""

import json
import os
import io
import re
from click.testing import CliRunner
import pytest
from unfurl.util import change_cwd
from ruamel.yaml import YAML
from unfurl.testing import init_project, run_cmd, run_job_cmd
from unfurl.cloudmap import (
    CloudMapDB,
)

from tests.cloudmap_utils import (
    OpenStore,
    EXPECTED_CLOUDMAP_FIXTURE,
    expected_cloudmap,
    GRAPH_CASES_FIXTURE,
)


GRAPH_CASES = [
    ("cloudmap_graph_cases.json", ""),
    (
        "cloudmap_graph_cases_template.json",
        "git://example.com/org/app.git#:ensemble-template.yaml",
    ),
]


def _capture_graph(db: CloudMapDB, start_url: str = "") -> str:
    """Capture cloudmap_graph_console output as plain text (no color/markup)."""
    from unfurl.reporting import cloudmap_graph_console
    from rich.console import Console
    from io import StringIO

    buf = StringIO()
    console = Console(file=buf, force_terminal=False, no_color=True, width=200)
    cloudmap_graph_console(db, start_url, console=console)
    return buf.getvalue()


def main():
    """Update this file in-place.

    Usage:
        python tests/test_cloudmap.py                  # regenerate expected graph outputs
        python tests/test_cloudmap.py cloudmap.yaml    # update expected_cloudmap.yaml from file contents

    To rebuild "expected_cloudmap" run test_create with $UNFURL_TEST_TMPDIR set, the cloudmap.yaml path will look like:
    $UNFURL_TEST_TMPDIR/tmpkjk37eir/project/cloudmap/cloudmap.yaml
    """
    import json
    import re
    import sys
    from pathlib import Path

    src = Path(__file__).read_text()

    if len(sys.argv) > 1:
        # `expected_cloudmap` is read from this fixture, so updating it is the
        # whole job -- no source rewriting needed.
        cloudmap_file = Path(sys.argv[1])
        EXPECTED_CLOUDMAP_FIXTURE.write_text(cloudmap_file.read_text())
        print(f"expected_cloudmap.yaml: updated from {cloudmap_file}")
        print("now re-run without arguments to regenerate the graph fixtures")
    else:
        # Regenerate expected graph outputs from expected_cloudmap
        fixture_dir = Path(__file__).parent / "fixtures"
        fixture_dir.mkdir(exist_ok=True)
        cloudmap_fixture = EXPECTED_CLOUDMAP_FIXTURE
        db = CloudMapDB(str(cloudmap_fixture))

        graphs = {
            "expected_full_graph": _capture_graph(db),
            "expected_artifact_graph": _capture_graph(
                db,
                "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template",
            ),
            "expected_dual_record_graph": _capture_graph(
                db,
                "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml",
            ),
        }

        # Regenerate JSON graph fixtures
        from unfurl.reporting import cloudmap_graph_json

        for name, start_url in [
            ("cloudmap_graph.json", None),
            (
                "cloudmap_graph_artifact.json",
                "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template",
            ),
            (
                "cloudmap_graph_dual.json",
                "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml",
            ),
        ]:
            result = cloudmap_graph_json(db, start_url)
            fixture_path = fixture_dir / name
            fixture_path.write_text(json.dumps(result, indent=2) + "\n")
            print(f"{name}: updated ({fixture_path})")

        cases_db = CloudMapDB(str(GRAPH_CASES_FIXTURE))
        for name, start_url in GRAPH_CASES:
            fixture_path = fixture_dir / name
            result = cloudmap_graph_json(cases_db, start_url)
            fixture_path.write_text(json.dumps(result, indent=2) + "\n")
            print(f"{name}: updated ({fixture_path})")

        for name, value in graphs.items():
            pattern = rf'({re.escape(name)} = """\\)\n.*?(?=""")'
            replacement = f'{name} = """\\\n{value}'
            src, count = re.subn(pattern, replacement, src, flags=re.DOTALL)
            status = "updated" if count else "NOT FOUND"
            print(f"{name}: {status}")

        Path(__file__).write_text(src)
        print(f"\nUpdated {Path(__file__).name}")


if __name__ == "__main__":
    main()


UNFURL_TEST_CLOUDMAP_URL = os.getenv("UNFURL_TEST_CLOUDMAP_URL")


# Mark to skip integration tests if UNFURL_TEST_CLOUDMAP_URL not set
skip_integration = pytest.mark.skipif(
    not UNFURL_TEST_CLOUDMAP_URL,
    reason="need UNFURL_TEST_CLOUDMAP_URL set to run integration test",
)


# XXX more tests:
# add readonly public test of --import (doesn't need UNFURL_TEST_CLOUDMAP_URL)
# add local test: unfurl cloudmap sync local --clone-root local-repos
# add commit in local repo and add a project to upstream cloudmap
# verify that sync updates testProvider properly (and delete the created project)

unfurl_yaml = """
apiVersion: unfurl/v1.0.0
kind: Project
environments:
  defaults:
    repositories:
      cloudmap:
        # this is needed for the configurator
        # we need the "#:." make it clear this is a git url
        url: file:../cloudmap#:.
    cloudmaps:
      repositories:
        cloudmap:
          # the other tests need a regular file url, luckily we can set url here too
          url: file:../cloudmap
          clone_root: ../repos
      hosts:
        testProvider:
          type: gitlab
          url:
            get_env: UNFURL_TEST_CLOUDMAP_URL
          canonical_url: https://unfurl.cloud
"""


ensemble_yaml = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    node_types:
      CloudMapExporter:
        derived_from: tosca.nodes.Root
        interfaces:
          Standard:
            operations:
              configure:
                implementation: CloudMap
                inputs:
                  host:
                    url:
                      get_env: UNFURL_TEST_CLOUDMAP_URL
                  cloudmap: cloudmap
                  namespace: feb20a

    topology_template:
      node_templates:
        cloudmap_exporter:
          type: CloudMapExporter
"""


SAVE_TMP = os.getenv("UNFURL_TEST_TMPDIR")


@pytest.fixture(scope="module")
def runner():
    runner = CliRunner()
    with runner.isolated_filesystem(SAVE_TMP) as test_dir:
        if SAVE_TMP:
            print("saving to", test_dir)
        os.system("git init cloudmap")
        with change_cwd("cloudmap"):
            with open("README", "w") as foo:
                foo.write("empty")
            os.system("git add README")
            os.system("git commit -m'initial commit'")
            # switch branches so we can push to main later
            os.system("git checkout -b ignore")

        os.makedirs("repos")
        init_project(
            runner,
            args=["init", "--mono", "--var", "vaultid", "", "project"],
            env=dict(UNFURL_HOME=""),
        )
        with change_cwd("project"):
            # Create a mock deployment
            with open("unfurl.yaml", "w") as f:
                f.write(unfurl_yaml)

            yield runner


# the namespace the test imports; the repositories outside it are developed
# elsewhere (see PINNED_COMMITS)
TEST_NAMESPACE = "git://unfurl.cloud/feb20a/"


UPSTREAM_IMAGE_PREFIXES = ("pkg:oci/", "https://registry-1.docker.io/")


def _without_upstream_refs(cloudmap: str) -> str:
    """The cloudmap without the branches and tags of repositories outside the
    test's namespace, and the build of upstream container images, which change
    as those repositories are developed and those images rebuilt."""
    yaml = YAML()
    doc = yaml.load(cloudmap)
    for url, repository in doc["repositories"].items():
        if not url.startswith(TEST_NAMESPACE):
            repository.pop("branches", None)
            repository.pop("tags", None)
    for section in doc.values():
        if not isinstance(section, dict):
            continue
        for key, entry in section.items():
            if str(key).startswith(UPSTREAM_IMAGE_PREFIXES) and isinstance(entry, dict):
                for field in ("digest", "source", "source_revision"):
                    entry.pop(field, None)
                for field in ("created", "source_url", "source_revision"):
                    (entry.get("metadata") or {}).pop(field, None)
    out = io.StringIO()
    yaml.dump(doc, out)
    # only upstream images have sha256 digests, also in the keys that name their blobs
    return re.sub(r"sha256:[0-9a-f]{64}", "sha256:<digest>", out.getvalue())


# the commits the fixture's analyses of the repositories outside the test's
# namespace read, so their later development doesn't change it
PINNED_COMMITS = {
    "git://unfurl.cloud/onecommons/blueprints/odoo.git": "8279fdbfc6add61bed98dfe7feff74f77d7ecea4",
    "git://unfurl.cloud/onecommons/std.git": "62919a4ef1ff39b6b008472065f96c3792c39270",
}


@pytest.fixture
def pinned_commits(monkeypatch: pytest.MonkeyPatch) -> None:
    from unfurl.cloudmap import Directory

    maybe_analyze = Directory.maybe_analyze

    def analyze_pinned(self, repo_info, repo, previous_contains, paths=None):
        commit = PINNED_COMMITS.get(repo_info.url)
        if commit:
            repo.repo.git.checkout(commit)
        return maybe_analyze(self, repo_info, repo, previous_contains, paths)

    monkeypatch.setattr(Directory, "maybe_analyze", analyze_pinned)


@skip_integration
def test_create(runner: CliRunner, caplog, monkeypatch, pinned_commits):
    from unfurl.cloudmap import provenance

    monkeypatch.setattr(provenance, "_now", lambda: "2026-01-01T00:00:00Z")
    # the release built-in analyses record, whatever is installed
    monkeypatch.setattr(provenance, "_release", lambda: "1.3.0b5")
    run_cmd(
        runner,
        ["--home", ""]
        + "cloudmap sync testProvider --commit --namespace feb20a".split(),
        print_result=True,
    )
    with change_cwd("cloudmap"):
        with open("cloudmap.yaml") as f:
            cloudmap = f.read()
            assert _without_upstream_refs(cloudmap) == _without_upstream_refs(
                expected_cloudmap
            )
        assert not os.system("git push origin main")

    assert "importing group feb20a" in caplog.text
    assert "importing group feb20a/feb20b" in caplog.text
    assert "syncing to feb20a" in caplog.text
    assert (
        "committed: Update hosts/testProvider with latest from testProvider/feb20a"
        in caplog.text
    )
    assert 'nothing to commit for "synced to testProvider"' in caplog.text


def _without_userinfo(url: str) -> str:
    """``url`` without its ``user:password@``."""
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.port:
        host += f":{parts.port}"
    return urlunsplit(parts._replace(netloc=host))


@skip_integration
def test_sync(runner, caplog, pinned_commits):
    # run again, should be a no op
    run_cmd(
        runner,
        ["--home", ""]
        + "cloudmap sync testProvider --commit --namespace feb20a".split(),
    )
    assert UNFURL_TEST_CLOUDMAP_URL
    for msg in [
        "found git repo git://unfurl.cloud/feb20a/dashboard.git",
        'nothing to commit for "Update hosts/testProvider with latest from testProvider/feb20a"',
        "syncing to feb20a",
        # the remote's url carries no credentials: they go through git's
        # credential helper
        f"skipping push: no change detected on branch testProvider/main for {_without_userinfo(UNFURL_TEST_CLOUDMAP_URL)}/feb20a/dashboard.git",
        'nothing to commit for "synced to testProvider"',
    ]:
        assert msg in caplog.text


@skip_integration
def test_configurator(runner, caplog):
    """Test using CloudMapConfigurator from an ensemble"""
    assert UNFURL_TEST_CLOUDMAP_URL
    # run configurator (exports to cloud)
    with open("ensemble.yaml", "w") as f:
        f.write(ensemble_yaml)

    result, job, summary = run_job_cmd(
        runner,
        ["--home", "", "deploy", "ensemble.yaml"],
    )
    expected = {
        "job": {
            "id": "A01110000000",
            "status": "ok",
            "total": 1,
            "ok": 1,
            "error": 0,
            "unknown": 0,
            "skipped": 0,
            "changed": 1,
        },
        "outputs": {},
        "tasks": [
            {
                "status": "ok",
                "target": "cloudmap_exporter",
                "operation": "configure",
                "template": "cloudmap_exporter",
                "type": "CloudMapExporter",
                "targetStatus": "ok",
                "targetState": "configured",
                "changed": True,
                "configurator": "unfurl.cloudmap.CloudMapConfigurator",
                "priority": "required",
                "reason": "add",
            }
        ],
    }
    assert summary == expected
    result, job, summary = run_job_cmd(
        runner,
        ["--home", "", "deploy", "ensemble.yaml"],
    )
    # no change
    expected["job"]["id"] = "A01110GC0000"
    expected["job"]["changed"] = 0
    expected["job"]["ok"] = 0
    expected["job"]["skipped"] = 1
    expected["tasks"][0]["reason"] = "reconfigure"
    expected["tasks"][0]["status"] = None
    expected["tasks"][0]["changed"] = False
    assert summary == expected


# fmt: off
expected_full_graph = """\
CloudMap
├── Repositories
│   ├── Repository git://unfurl.cloud/feb20a/dashboard.git
│   │   └── contains
│   │       ├── Artifact git://unfurl.cloud/feb20a/dashboard.git#:.gitlab-ci.yml
│   │       │   │        (cloudmap.artifacts.GitLabPipeline)
│   │       │   └── repository
│   │       │       └── Repository git://unfurl.cloud/feb20a/dashboard.git [seen]
│   │       ├── Artifact git://unfurl.cloud/feb20a/dashboard.git#:ensemble/ensemble.yaml
│   │       │   │        (cloudmap.artifacts.unfurl.Ensemble)
│   │       │   ├── references
│   │       │   │   └── Artifact git://unfurl.cloud/onecommons/std.git#v1.1.1:.
│   │       │   │       │        (cloudmap.artifacts.unfurl.Package v1.1.1)
│   │       │   │       └── repository
│   │       │   │           └── Repository git://unfurl.cloud/onecommons/std.git
│   │       │   │               └── contains
│   │       │   │                   ├── Artifact git://unfurl.cloud/onecommons/std.git#:.devcontainer/Containerfile
│   │       │   │                   │   │        (cloudmap.artifacts.Containerfile)
│   │       │   │                   │   └── repository
│   │       │   │                   │       └── Repository git://unfurl.cloud/onecommons/std.git [seen]
│   │       │   │                   ├── Artifact git://unfurl.cloud/onecommons/std.git#:.gitlab-ci.yml
│   │       │   │                   │   │        (cloudmap.artifacts.GitLabPipeline)
│   │       │   │                   │   └── repository
│   │       │   │                   │       └── Repository git://unfurl.cloud/onecommons/std.git [seen]
│   │       │   │                   └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
│   │       │   │                       │        (cloudmap.artifacts.tosca.TypeLibrary)
│   │       │   │                       └── repository
│   │       │   │                           └── Repository git://unfurl.cloud/onecommons/std.git [seen]
│   │       │   └── repository
│   │       │       └── Repository git://unfurl.cloud/feb20a/dashboard.git [seen]
│   │       ├── Instantiation git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│   │       │   │             (cloudmap.artifacts.unfurl.Ensemble)
│   │       │   ├── source
│   │       │   │   └── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│   │       │   │       │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1)
│   │       │   │       ├── references
│   │       │   │       │   ├── Artifact git://unfurl.cloud/onecommons/unfurl-types#v0.7.7:.
│   │       │   │       │   │   │        (cloudmap.artifacts.unfurl.Package v0.7.7)
│   │       │   │       │   │   └── repository
│   │       │   │       │   │       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git
│   │       │   │       │   │           └── contains
│   │       │   │       │   │               ├── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:.gitlab-ci.yml
│   │       │   │       │   │               │   │        (cloudmap.artifacts.GitLabPipeline)
│   │       │   │       │   │               │   └── repository
│   │       │   │       │   │               │       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git [seen]
│   │       │   │       │   │               └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
│   │       │   │       │   │                   │        (cloudmap.artifacts.tosca.TypeLibrary)
│   │       │   │       │   │                   └── repository
│   │       │   │       │   │                       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git [seen]
│   │       │   │       │   └── Artifact pkg:oci/odoo?repository_url=docker.io/library/odoo&tag=18
│   │       │   │       │       │        (cloudmap.artifacts.oci.Image)
│   │       │   │       │       └── instantiated_by
│   │       │   │       │           └── Instantiation https://registry-1.docker.io/v2/library/odoo/blobs/sha256:a0a7d0250d274084ba2850987f8a82eea9d9c36cfdf1bf8c8ba5fc3986abc685
│   │       │   │       │               │             (cloudmap.artifacts.InTotoAttestation, cloudmap.artifacts.SpdxDocument)
│   │       │   │       │               ├── source
│   │       │   │       │               │   └── https://github.com/odoo/docker.git#5e49be1d5df773e6d07df0b51eee54fde8091c56:18.0 [missing]
│   │       │   │       │               └── instantiated
│   │       │   │       │                   └── Artifact pkg:oci/odoo?repository_url=docker.io/library/odoo&tag=18
│   │       │   │       │                       │        (cloudmap.artifacts.oci.Image) [seen]
│   │       │   │       ├── dependencies
│   │       │   │       │   ├── Database: PostgresDB@unfurl.cloud/onecommons/unfurl-types
│   │       │   │       │   │   └── extends
│   │       │   │       │   │       └── SqlDB@unfurl.cloud/onecommons/unfurl-types
│   │       │   │       │   ├── aws: unfurl.relationships.ConnectsTo.AWSAccount
│   │       │   │       │   │   └── extends
│   │       │   │       │   │       └── unfurl.relationships.ConnectsTo.CloudAccount
│   │       │   │       │   └── gcp: unfurl.relationships.ConnectsTo.GoogleCloudProject
│   │       │   │       │       └── extends
│   │       │   │       │           └── unfurl.relationships.ConnectsTo.CloudAccount
│   │       │   │       ├── instantiates
│   │       │   │       │   └── the_app: Odoo@unfurl.cloud/onecommons/blueprints/odoo
│   │       │   │       │       ├── extends
│   │       │   │       │       │   └── unfurl.nodes.SoftwareService@unfurl.cloud/onecommons/unfurl-types
│   │       │   │       │       └── source
│   │       │   │       │           └── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│   │       │   │       │               │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1) [seen]
│   │       │   │       └── repository
│   │       │   │           └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git
│   │       │   │               └── contains
│   │       │   │                   ├── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:.gitlab-ci.yml
│   │       │   │                   │   │        (cloudmap.artifacts.GitLabPipeline)
│   │       │   │                   │   └── repository
│   │       │   │                   │       └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git [seen]
│   │       │   │                   ├── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│   │       │   │                   │   │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1, tosca.artifacts.File) [seen]
│   │       │   │                   └── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:unfurl.yaml
│   │       │   │                       │        (cloudmap.artifacts.unfurl.Project)
│   │       │   │                       └── repository
│   │       │   │                           └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git [seen]
│   │       │   ├── instantiated
│   │       │   │   └── Service https://example.com/oodo
│   │       │   │       │       (Odoo@unfurl.cloud/onecommons/blueprints/odoo)
│   │       │   │       └── instantiated_by
│   │       │   │           ├── Instantiation git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│   │       │   │           │   │             (cloudmap.artifacts.unfurl.Ensemble) [seen]
│   │       │   │           └── Artifact git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│   │       │   │               │        Odoo (cloudmap.artifacts.unfurl.Ensemble v0.1)
│   │       │   │               ├── references
│   │       │   │               │   ├── Artifact git://unfurl.cloud/onecommons/std.git#v1.1.1:.
│   │       │   │               │   │   │        (cloudmap.artifacts.unfurl.Package v1.1.1) [seen]
│   │       │   │               │   └── Artifact pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest
│   │       │   │               │       │        (cloudmap.artifacts.oci.Image)
│   │       │   │               ├── dependencies
│   │       │   │               │   ├── aws: unfurl.relationships.ConnectsTo.AWSAccount
│   │       │   │               │   ├── gcp: unfurl.relationships.ConnectsTo.GoogleCloudProject
│   │       │   │               │   └── odoo-aws-1: unfurl.relationships.ConnectsTo.AWSAccount
│   │       │   │               ├── instantiates
│   │       │   │               │   └── the_app: Odoo@unfurl.cloud/onecommons/blueprints/odoo
│   │       │   │               └── repository
│   │       │   │                   └── Repository git://unfurl.cloud/feb20a/dashboard.git [seen]
│   │       │   └── inputs
│   │       │       ├── Artifact git://unfurl.cloud/onecommons/std.git#v1.1.1:.
│   │       │       │   │        (cloudmap.artifacts.unfurl.Package v1.1.1) [seen]
│   │       │       ├── Artifact pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest
│   │       │       │   │        (cloudmap.artifacts.oci.Image) [seen]
│   │       │       └── implementation_requirements: unfurl.relationships.ConnectsTo.AWSAccount
│   │       └── Artifact git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│   │           │        Odoo (cloudmap.artifacts.unfurl.Ensemble) [seen]
│   ├── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git [seen]
│   ├── Repository git://unfurl.cloud/onecommons/std.git [seen]
│   └── Repository git://unfurl.cloud/onecommons/unfurl-types.git [seen]
├── Artifacts
│   ├── Artifact git://unfurl.cloud/feb20a/dashboard.git#:.gitlab-ci.yml
│   │   │        (cloudmap.artifacts.GitLabPipeline) [seen]
│   ├── Artifact git://unfurl.cloud/feb20a/dashboard.git#:ensemble/ensemble.yaml
│   │   │        (cloudmap.artifacts.unfurl.Ensemble) [seen]
│   ├── Artifact git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│   │   │        Odoo (cloudmap.artifacts.unfurl.Ensemble v0.1) [seen]
│   ├── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:.gitlab-ci.yml
│   │   │        (cloudmap.artifacts.GitLabPipeline) [seen]
│   ├── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│   │   │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1) [seen]
│   ├── Artifact git://unfurl.cloud/onecommons/std.git#:.devcontainer/Containerfile
│   │   │        (cloudmap.artifacts.Containerfile) [seen]
│   ├── Artifact git://unfurl.cloud/onecommons/std.git#:.gitlab-ci.yml
│   │   │        (cloudmap.artifacts.GitLabPipeline) [seen]
│   ├── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
│   │   │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
│   ├── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:.gitlab-ci.yml
│   │   │        (cloudmap.artifacts.GitLabPipeline) [seen]
│   ├── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
│   │   │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
│   ├── Artifact pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest
│   │   │        (cloudmap.artifacts.oci.Image) [seen]
│   └── Artifact pkg:oci/odoo?repository_url=docker.io/library/odoo&tag=18
│       │        (cloudmap.artifacts.oci.Image) [seen]
├── Instantiations
│   ├── Instantiation git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│   │   │             (cloudmap.artifacts.unfurl.Ensemble) [seen]
│   └── Instantiation https://registry-1.docker.io/v2/library/odoo/blobs/sha256:a0a7d0250d274084ba2850987f8a82eea9d9c36cfdf1bf8c8ba5fc3986abc685
│       │             (cloudmap.artifacts.InTotoAttestation, cloudmap.artifacts.SpdxDocument) [seen]
├── Services
│   └── Service https://example.com/oodo
│       │       (Odoo@unfurl.cloud/onecommons/blueprints/odoo) [seen]
└── Types
    ├── Type AMIBootImage@unfurl.cloud/onecommons/std:aws/compute
    │   ├── extends
    │   │   └── BootImage@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type APIServiceApp@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── _ContainerAppBase@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AWSMetadata@unfurl.cloud/onecommons/std:aws/compute
    │   ├── extends
    │   │   └── tosca.nodes.Root
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AWSRedis@unfurl.cloud/onecommons/std:aws/db
    │   ├── extends
    │   │   └── Redis@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AWSRedis@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── Redis@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AcmeCertIssuer@unfurl.cloud/onecommons/std:k8s
    │   ├── extends
    │   │   └── unfurl.nodes.K8sResource@unfurl:tosca_plugins/k8s
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AcmeGoogleCloudDNSSolver@unfurl.cloud/onecommons/std:k8s
    │   ├── extends
    │   │   └── AcmeDnsSolver@unfurl.cloud/onecommons/std:k8s
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AcmeHttpSolver@unfurl.cloud/onecommons/std:k8s
    │   ├── extends
    │   │   └── AcmeCertSolver@unfurl.cloud/onecommons/std:k8s
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AtlasService@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── MongoDB@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AtlasService@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── MongoDB@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AwsRdsMariaDB@unfurl.cloud/onecommons/std:aws/db
    │   ├── extends
    │   │   └── MySQLDB@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AwsRdsMariaDB@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── MySQLDB@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AwsRdsMySQL@unfurl.cloud/onecommons/std:aws/db
    │   ├── extends
    │   │   └── MySQLDB@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AwsRdsMySQL@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── MySQLDB@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AwsRdsPostgres@unfurl.cloud/onecommons/std:aws/db
    │   ├── extends
    │   │   └── PostgresDB@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AwsRdsPostgres@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── PostgresDB@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AwsVolume@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── tosca.nodes.BlockStorage
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AwsVolumeAttachment@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── tosca.relationships.AttachesTo
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AzureBootImage@unfurl.cloud/onecommons/std:azure/compute
    │   ├── extends
    │   │   └── BootImage@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AzureCompute@unfurl.cloud/onecommons/std:azure/compute
    │   ├── extends
    │   │   └── Compute@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AzureDNSZone@unfurl.cloud/onecommons/std:dns_services
    │   ├── extends
    │   │   └── unfurl.nodes.DNSZone@unfurl:configurators/templates/dns
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AzureDNSZone@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.DNSZone@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type AzurePublicIP@unfurl.cloud/onecommons/std:azure/compute
    │   ├── extends
    │   │   └── FloatingIP@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type CloudFlareDNSZone@unfurl.cloud/onecommons/std:dns_services
    │   ├── extends
    │   │   └── unfurl.nodes.DNSZone@unfurl:configurators/templates/dns
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type CloudFlareDNSZone@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.DNSZone@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type CloudInitGenerator@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── tosca.nodes.Root
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type ConnectsTo.AzureEnvironment@unfurl.cloud/onecommons/std:azure/compute
    │   ├── extends
    │   │   └── unfurl.relationships.ConnectsTo.Azure
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type ConnectsTo.AzureEnvironment@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.relationships.ConnectsTo.Azure
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type ConnectsTo.DigitalOceanEnvironment@unfurl.cloud/onecommons/std:digitalocean/compute
    │   ├── extends
    │   │   └── unfurl.relationships.ConnectsTo.DigitalOcean
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type ConnectsTo.DigitalOceanEnvironment@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.relationships.ConnectsTo.DigitalOcean
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type ContainerApp@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── _ContainerAppBase@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type DigitalOceanCompute@unfurl.cloud/onecommons/std:digitalocean/compute
    │   ├── extends
    │   │   └── Compute@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type DigitalOceanDNSZone@unfurl.cloud/onecommons/std:dns_services
    │   ├── extends
    │   │   └── unfurl.nodes.DNSZone@unfurl:configurators/templates/dns
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type DigitalOceanDNSZone@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.DNSZone@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type EBSVolume@unfurl.cloud/onecommons/std:aws/compute
    │   ├── extends
    │   │   └── Volume@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type EBSVolumeAttachment@unfurl.cloud/onecommons/std:aws/compute
    │   ├── extends
    │   │   └── VolumeAttachment@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type EC2Compute@unfurl.cloud/onecommons/std:aws/compute
    │   ├── extends
    │   │   └── Compute@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type EC2PublicIP@unfurl.cloud/onecommons/std:aws/compute
    │   ├── extends
    │   │   └── FloatingIP@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type ExternalDNS@unfurl.cloud/onecommons/std:k8s
    │   ├── extends
    │   │   └── unfurl.nodes.HelmRelease@unfurl:configurators/templates/helm
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GCPBootImage@unfurl.cloud/onecommons/std:gcp/compute
    │   ├── extends
    │   │   └── BootImage@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GCPComputeAddress@unfurl.cloud/onecommons/std:gcp/compute
    │   ├── extends
    │   │   └── FloatingIP@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GCPComputeInstance@unfurl.cloud/onecommons/std:gcp/compute
    │   ├── extends
    │   │   └── Compute@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GCPMetadata@unfurl.cloud/onecommons/std:gcp/compute
    │   ├── extends
    │   │   └── tosca.nodes.Root
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GenericComputeInstance@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── Compute@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GenericContainerImageRepository@unfurl.cloud/onecommons/std:image_sources
    │   ├── extends
    │   │   └── ContainerImageRepository@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GenericContainerImageRepository@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── ContainerImageRepository@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GenericContainerService@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── ContainerService@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GenericContainerService@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.ContainerService@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GenericRedis@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── Redis@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GenericRedis@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── Redis@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GenericSMTPServer@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── SMTPServer@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GenericSMTPServer@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── SMTPServer@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GithubMirroredRepoImageSource@unfurl.cloud/onecommons/std:image_sources
    │   ├── extends
    │   │   └── MirroredRepoImageSource@unfurl.cloud/onecommons/std:image_sources
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GithubMirroredRepoImageSource@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── MirroredRepoImageSource@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GoogleCloudDNSZone@unfurl.cloud/onecommons/std:dns_services
    │   ├── extends
    │   │   └── unfurl.nodes.DNSZone@unfurl:configurators/templates/dns
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GoogleCloudDNSZone@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.DNSZone@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GoogleCloudExternalDNSProvider@unfurl.cloud/onecommons/std:k8s
    │   ├── extends
    │   │   └── ExternalDNSProvider@unfurl.cloud/onecommons/std:k8s
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GoogleComputeDisk@unfurl.cloud/onecommons/std:gcp/compute
    │   ├── extends
    │   │   └── Volume@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GoogleComputeDiskAttachment@unfurl.cloud/onecommons/std:gcp/compute
    │   ├── extends
    │   │   └── VolumeAttachment@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GoogleRedis@unfurl.cloud/onecommons/std:gcp/db
    │   ├── extends
    │   │   └── Redis@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GoogleRedis@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── Redis@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GoogleSQLStorageMySQL@unfurl.cloud/onecommons/std:gcp/db
    │   ├── extends
    │   │   └── MySQLDB@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GoogleSQLStorageMySQL@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── MySQLDB@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GoogleSQLStoragePostgres@unfurl.cloud/onecommons/std:gcp/db
    │   ├── extends
    │   │   └── PostgresDB@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GoogleSQLStoragePostgres@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── PostgresDB@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GoogleVolume@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── tosca.nodes.BlockStorage
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type GoogleVolumeAttachment@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── tosca.relationships.AttachesTo
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type HttpsProxyContainerComputeHost@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── ContainerComputeHost@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type KubernetesIngressController@unfurl.cloud/onecommons/std:k8s
    │   ├── extends
    │   │   └── tosca.nodes.Root
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type KubernetesIngressController@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── tosca.nodes.Root
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type LocalContainerHost@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── tosca.nodes.Container.Application.Docker
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type LocalImageRepoSource@unfurl.cloud/onecommons/std:image_sources
    │   ├── extends
    │   │   └── __LocalImageRepoSource@unfurl.cloud/onecommons/std:image_sources
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type LocalImageRepoSource@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── __LocalImageRepoSource@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type MariaDBInstance@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── MySQLDB@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type MariaDBInstance@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── MySQLDB@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type MongoDBInstance@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── MongoDB@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type MongoDBInstance@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── MongoDB@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type MongoDBWebApp@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── WebApp@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type Odoo@unfurl.cloud/onecommons/blueprints/odoo [seen]
    ├── Type PostgresDB@unfurl.cloud/onecommons/unfurl-types [seen]
    ├── Type PostgresDBInstance@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── PostgresDB@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type PostgresDBInstance@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── PostgresDB@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type PrivateContainerComputeHost@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── ContainerComputeHost@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type PrivateK8sContainerHost@unfurl.cloud/onecommons/std:k8s
    │   ├── extends
    │   │   └── K8sContainerHost@unfurl.cloud/onecommons/std:k8s
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type PublicContainerComputeHost@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── ContainerComputeHost@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type PublicK8sContainerHost@unfurl.cloud/onecommons/std:k8s
    │   ├── extends
    │   │   └── K8sContainerHost@unfurl.cloud/onecommons/std:k8s
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type RFC2136ExternalDNSProvider@unfurl.cloud/onecommons/std:k8s
    │   ├── extends
    │   │   └── ExternalDNSProvider@unfurl.cloud/onecommons/std:k8s
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type RackspaceDNSZone@unfurl.cloud/onecommons/std:dns_services
    │   ├── extends
    │   │   └── unfurl.nodes.DNSZone@unfurl:configurators/templates/dns
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type RackspaceDNSZone@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.DNSZone@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type RedisInstance@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── Redis@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type RedisInstance@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── Redis@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type Route53DNSZone@unfurl.cloud/onecommons/std:dns_services
    │   ├── extends
    │   │   └── unfurl.nodes.DNSZone@unfurl:configurators/templates/dns
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type Route53DNSZone@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.DNSZone@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type SQLWebApp@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── WebApp@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type SendGrid@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── SMTPServer@unfurl.cloud/onecommons/std:generic_types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type SendGrid@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── SMTPServer@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type UnfurlCNamedDNSZone@unfurl.cloud/onecommons/std:dns_services
    │   ├── extends
    │   │   └── UnfurlUserDNSZone@unfurl.cloud/onecommons/std:dns_services
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type UnfurlCNamedDNSZone@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── UnfurlUserDNSZone@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type UnfurlCloudAPIDefinition@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── unfurl.nodes.K8sResource@unfurl:tosca_plugins/k8s
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type UnfurlCloudMirroredRepoImageSource@unfurl.cloud/onecommons/std:image_sources
    │   ├── extends
    │   │   └── MirroredRepoImageSource@unfurl.cloud/onecommons/std:image_sources
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type UnfurlCloudMirroredRepoImageSource@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── MirroredRepoImageSource@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type UnfurlGoogleCloudServiceAccount@unfurl.cloud/onecommons/std:gcp/compute
    │   ├── extends
    │   │   └── tosca.nodes.Root
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type UnfurlGoogleCloudServiceAccount@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── tosca.nodes.Root
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type UnfurlUserDNSZone@unfurl.cloud/onecommons/std:dns_services
    │   ├── extends
    │   │   └── unfurl.nodes.DNSZone@unfurl:configurators/templates/dns
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type VolumeAttachment@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── tosca.relationships.AttachesTo
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.AMIBootImage@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.BootImage@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.APIServiceApp@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.ContainerApp@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.AWSMetadata@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── tosca.nodes.Root
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.AzureBootImage@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.BootImage@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.AzureCompute@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.Compute@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.AzurePublicIP@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.FloatingIP@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.DigitalOceanCompute@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.Compute@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.DockerComputeHost@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.ContainerComputeHost@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.EC2Compute@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.Compute@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.EC2PublicIP@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.FloatingIP@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.GCPBootImage@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.BootImage@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.GCPComputeAddress@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.FloatingIP@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.GCPComputeInstance@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.Compute@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.GCPMetadata@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── tosca.nodes.Root
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.GoogleCloudFolder@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.GoogleCloudResource@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.GoogleCloudOrganization@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.GoogleCloudResource@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.GoogleCloudProject@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.CloudAccount
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.GoogleCloudServiceKey@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.GoogleCloudObject@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.K8sCluster@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes._K8sResourceHost@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.K8sJobResource@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.K8sResource@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.K8sNamespace@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes._K8sResourceHost@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.K8sSecretResource@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.K8sResource@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.LocalDockerHost@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.Container.Application.Docker@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.MongoDBWebApp@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.WebApp@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.PublicK8sContainerHost@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.K8sContainerHost@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.SQLWebApp@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.WebApp@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.TraefikDockerComputeHost@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.HttpsProxyContainerComputeHost@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.nodes.UnfurlCloudAPIDefinition@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── unfurl.nodes.K8sResource@unfurl.cloud/onecommons/unfurl-types
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.relationships.ConfiguredBy@unfurl.cloud/onecommons/std:generic_types
    │   ├── extends
    │   │   └── tosca.relationships.Root
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.relationships.ConfiguredBy@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── tosca.relationships.Root
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    ├── Type unfurl.relationships.ConnectsTo.AWSAccount [seen]
    ├── Type unfurl.relationships.ConnectsTo.GoogleCloudProject [seen]
    ├── Type unfurl.relationships.ConnectsTo.K8sCluster@unfurl.cloud/onecommons/unfurl-types
    │   ├── extends
    │   │   └── tosca.relationships.ConnectsTo
    │   └── source
    │       └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
    │           │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
    └── Type unfurl.relationships.DNSRecords@unfurl.cloud/onecommons/unfurl-types
        ├── extends
        │   └── tosca.relationships.Root
        └── source
            └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
                │        (cloudmap.artifacts.tosca.TypeLibrary) [seen]
"""


expected_artifact_graph = """\
Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1)
├── references
│   ├── Artifact git://unfurl.cloud/onecommons/unfurl-types#v0.7.7:.
│   │   │        (cloudmap.artifacts.unfurl.Package v0.7.7)
│   │   └── repository
│   │       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git
│   │           └── contains
│   │               ├── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:.gitlab-ci.yml
│   │               │   │        (cloudmap.artifacts.GitLabPipeline)
│   │               │   └── repository
│   │               │       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git [seen]
│   │               └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
│   │                   │        (cloudmap.artifacts.tosca.TypeLibrary)
│   │                   └── repository
│   │                       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git [seen]
│   └── Artifact pkg:oci/odoo?repository_url=docker.io/library/odoo&tag=18
│       │        (cloudmap.artifacts.oci.Image)
│       └── instantiated_by
│           └── Instantiation https://registry-1.docker.io/v2/library/odoo/blobs/sha256:a0a7d0250d274084ba2850987f8a82eea9d9c36cfdf1bf8c8ba5fc3986abc685
│               │             (cloudmap.artifacts.InTotoAttestation, cloudmap.artifacts.SpdxDocument)
│               ├── source
│               │   └── https://github.com/odoo/docker.git#5e49be1d5df773e6d07df0b51eee54fde8091c56:18.0 [missing]
│               └── instantiated
│                   └── Artifact pkg:oci/odoo?repository_url=docker.io/library/odoo&tag=18
│                       │        (cloudmap.artifacts.oci.Image) [seen]
├── dependencies
│   ├── Database: PostgresDB@unfurl.cloud/onecommons/unfurl-types
│   │   └── extends
│   │       └── SqlDB@unfurl.cloud/onecommons/unfurl-types
│   ├── aws: unfurl.relationships.ConnectsTo.AWSAccount
│   │   └── extends
│   │       └── unfurl.relationships.ConnectsTo.CloudAccount
│   └── gcp: unfurl.relationships.ConnectsTo.GoogleCloudProject
│       └── extends
│           └── unfurl.relationships.ConnectsTo.CloudAccount
├── instantiates
│   └── the_app: Odoo@unfurl.cloud/onecommons/blueprints/odoo
│       ├── extends
│       │   └── unfurl.nodes.SoftwareService@unfurl.cloud/onecommons/unfurl-types
│       └── source
│           └── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│               │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1) [seen]
└── repository
    └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git
        └── contains
            ├── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:.gitlab-ci.yml
            │   │        (cloudmap.artifacts.GitLabPipeline)
            │   └── repository
            │       └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git [seen]
            ├── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
            │   │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1, tosca.artifacts.File) [seen]
            └── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:unfurl.yaml
                │        (cloudmap.artifacts.unfurl.Project)
                └── repository
                    └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git [seen]
"""


# URL that exists as both an Artifact and an Instantiation -- instantiation tree first
expected_dual_record_graph = """\
Instantiation git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│             (cloudmap.artifacts.unfurl.Ensemble)
├── source
│   └── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│       │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1)
│       ├── references
│       │   ├── Artifact git://unfurl.cloud/onecommons/unfurl-types#v0.7.7:.
│       │   │   │        (cloudmap.artifacts.unfurl.Package v0.7.7)
│       │   │   └── repository
│       │   │       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git
│       │   │           └── contains
│       │   │               ├── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:.gitlab-ci.yml
│       │   │               │   │        (cloudmap.artifacts.GitLabPipeline)
│       │   │               │   └── repository
│       │   │               │       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git [seen]
│       │   │               └── Artifact git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml
│       │   │                   │        (cloudmap.artifacts.tosca.TypeLibrary)
│       │   │                   └── repository
│       │   │                       └── Repository git://unfurl.cloud/onecommons/unfurl-types.git [seen]
│       │   └── Artifact pkg:oci/odoo?repository_url=docker.io/library/odoo&tag=18
│       │       │        (cloudmap.artifacts.oci.Image)
│       │       └── instantiated_by
│       │           └── Instantiation https://registry-1.docker.io/v2/library/odoo/blobs/sha256:a0a7d0250d274084ba2850987f8a82eea9d9c36cfdf1bf8c8ba5fc3986abc685
│       │               │             (cloudmap.artifacts.InTotoAttestation, cloudmap.artifacts.SpdxDocument)
│       │               ├── source
│       │               │   └── https://github.com/odoo/docker.git#5e49be1d5df773e6d07df0b51eee54fde8091c56:18.0 [missing]
│       │               └── instantiated
│       │                   └── Artifact pkg:oci/odoo?repository_url=docker.io/library/odoo&tag=18
│       │                       │        (cloudmap.artifacts.oci.Image) [seen]
│       ├── dependencies
│       │   ├── Database: PostgresDB@unfurl.cloud/onecommons/unfurl-types
│       │   │   └── extends
│       │   │       └── SqlDB@unfurl.cloud/onecommons/unfurl-types
│       │   ├── aws: unfurl.relationships.ConnectsTo.AWSAccount
│       │   │   └── extends
│       │   │       └── unfurl.relationships.ConnectsTo.CloudAccount
│       │   └── gcp: unfurl.relationships.ConnectsTo.GoogleCloudProject
│       │       └── extends
│       │           └── unfurl.relationships.ConnectsTo.CloudAccount
│       ├── instantiates
│       │   └── the_app: Odoo@unfurl.cloud/onecommons/blueprints/odoo
│       │       ├── extends
│       │       │   └── unfurl.nodes.SoftwareService@unfurl.cloud/onecommons/unfurl-types
│       │       └── source
│       │           └── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│       │               │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1) [seen]
│       └── repository
│           └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git
│               └── contains
│                   ├── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:.gitlab-ci.yml
│                   │   │        (cloudmap.artifacts.GitLabPipeline)
│                   │   └── repository
│                   │       └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git [seen]
│                   ├── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template
│                   │   │        Odoo (cloudmap.artifacts.tosca.ServiceTemplate v0.1, tosca.artifacts.File) [seen]
│                   └── Artifact git://unfurl.cloud/onecommons/blueprints/odoo.git#:unfurl.yaml
│                       │        (cloudmap.artifacts.unfurl.Project)
│                       └── repository
│                           └── Repository git://unfurl.cloud/onecommons/blueprints/odoo.git [seen]
├── instantiated
│   └── Service https://example.com/oodo
│       │       (Odoo@unfurl.cloud/onecommons/blueprints/odoo)
│       └── instantiated_by
│           ├── Instantiation git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│           │   │             (cloudmap.artifacts.unfurl.Ensemble) [seen]
│           └── Artifact git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│               │        Odoo (cloudmap.artifacts.unfurl.Ensemble v0.1) [seen]
└── inputs
    ├── Artifact git://unfurl.cloud/onecommons/std.git#v1.1.1:.
    │   │        (cloudmap.artifacts.unfurl.Package v1.1.1)
    │   └── repository
    │       └── Repository git://unfurl.cloud/onecommons/std.git
    │           └── contains
    │               ├── Artifact git://unfurl.cloud/onecommons/std.git#:.devcontainer/Containerfile
    │               │   │        (cloudmap.artifacts.Containerfile)
    │               │   └── repository
    │               │       └── Repository git://unfurl.cloud/onecommons/std.git [seen]
    │               ├── Artifact git://unfurl.cloud/onecommons/std.git#:.gitlab-ci.yml
    │               │   │        (cloudmap.artifacts.GitLabPipeline)
    │               │   └── repository
    │               │       └── Repository git://unfurl.cloud/onecommons/std.git [seen]
    │               └── Artifact git://unfurl.cloud/onecommons/std.git#:dummy-ensemble.yaml
    │                   │        (cloudmap.artifacts.tosca.TypeLibrary)
    │                   └── repository
    │                       └── Repository git://unfurl.cloud/onecommons/std.git [seen]
    ├── Artifact pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest
    │   │        (cloudmap.artifacts.oci.Image)
    └── implementation_requirements: unfurl.relationships.ConnectsTo.AWSAccount
Artifact git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
│        Odoo (cloudmap.artifacts.unfurl.Ensemble v0.1)
├── references
│   ├── Artifact git://unfurl.cloud/onecommons/std.git#v1.1.1:.
│   │   │        (cloudmap.artifacts.unfurl.Package v1.1.1) [seen]
│   └── Artifact pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest
│       │        (cloudmap.artifacts.oci.Image) [seen]
├── dependencies
│   ├── aws: unfurl.relationships.ConnectsTo.AWSAccount
│   ├── gcp: unfurl.relationships.ConnectsTo.GoogleCloudProject
│   └── odoo-aws-1: unfurl.relationships.ConnectsTo.AWSAccount
├── instantiates
│   └── the_app: Odoo@unfurl.cloud/onecommons/blueprints/odoo
└── repository
    └── Repository git://unfurl.cloud/feb20a/dashboard.git
        └── contains
            ├── Artifact git://unfurl.cloud/feb20a/dashboard.git#:.gitlab-ci.yml
            │   │        (cloudmap.artifacts.GitLabPipeline)
            │   └── repository
            │       └── Repository git://unfurl.cloud/feb20a/dashboard.git [seen]
            ├── Artifact git://unfurl.cloud/feb20a/dashboard.git#:ensemble/ensemble.yaml
            │   │        (cloudmap.artifacts.unfurl.Ensemble)
            │   ├── references
            │   │   └── Artifact git://unfurl.cloud/onecommons/std.git#v1.1.1:.
            │   │       │        (cloudmap.artifacts.unfurl.Package v1.1.1) [seen]
            │   └── repository
            │       └── Repository git://unfurl.cloud/feb20a/dashboard.git [seen]
            ├── Instantiation git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
            │   │             (cloudmap.artifacts.unfurl.Ensemble) [seen]
            └── Artifact git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml
                │        Odoo (cloudmap.artifacts.unfurl.Ensemble) [seen]
"""
# fmt: on


def test_cloudmap_graph(tmp_path, open_store: OpenStore):
    """Test cloudmap_graph_console renders the expected tree from expected_cloudmap."""
    cloudmap_path = tmp_path / "cloudmap.yaml"
    cloudmap_path.write_text(expected_cloudmap)
    db = open_store(str(cloudmap_path))

    assert _capture_graph(db) == expected_full_graph

    assert (
        _capture_graph(
            db,
            "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template",
        )
        == expected_artifact_graph
    )

    # URL present in both artifacts and instantiations — shows both trees
    assert (
        _capture_graph(
            db,
            "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml",
        )
        == expected_dual_record_graph
    )

    assert "Record not found" in _capture_graph(db, "nonexistent://url")


def test_cloudmap_graph_json(tmp_path, open_store: OpenStore):
    """Test cloudmap_graph_json returns the expected JSON structure."""
    import json
    from pathlib import Path

    from unfurl.reporting import cloudmap_graph_json

    cloudmap_path = tmp_path / "cloudmap.yaml"
    cloudmap_path.write_text(expected_cloudmap)
    db = open_store(str(cloudmap_path))

    # Single artifact query
    fixture_dir = Path(__file__).parent / "fixtures"
    result = cloudmap_graph_json(
        db,
        "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template",
    )
    expected_artifact = json.loads(
        (fixture_dir / "cloudmap_graph_artifact.json").read_text()
    )
    assert result == expected_artifact

    # URL present in both artifacts and instantiations — shows both trees
    dual_result = cloudmap_graph_json(
        db,
        "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml",
    )
    expected_dual = json.loads((fixture_dir / "cloudmap_graph_dual.json").read_text())
    assert dual_result == expected_dual

    # Not found
    assert cloudmap_graph_json(db, "nonexistent://url") == {
        "error": "Record not found: nonexistent://url",
    }

    # Full graph: compare against saved fixture
    full = cloudmap_graph_json(db)
    expected_full = json.loads((fixture_dir / "cloudmap_graph.json").read_text())
    assert full == expected_full


@pytest.mark.parametrize("name, start_url", GRAPH_CASES)
def test_cloudmap_graph_cases(name: str, start_url: str) -> None:
    """The graphs of ``graph_cases_cloudmap.yaml`` match their fixtures."""
    from unfurl.reporting import cloudmap_graph_json

    db = CloudMapDB(str(GRAPH_CASES_FIXTURE))
    expected = json.loads((GRAPH_CASES_FIXTURE.parent / name).read_text())
    assert cloudmap_graph_json(db, start_url) == expected
