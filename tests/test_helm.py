import base64
import json
import os
import os.path
import subprocess
import sys
import threading
import unittest
from functools import partial
from pathlib import Path
import shutil
import urllib.request
from click.testing import CliRunner
import pytest

from unfurl.__main__ import cli
from unfurl.job import JobOptions, Runner
from unfurl.yamlmanifest import YamlManifest
from unfurl.localenv import LocalEnv
from unfurl.manifest import ChangeRecordRecord
from unfurl.runtime import EntityInstance
from typing import Tuple
from .utils import init_project

# http://localhost:8000/fixtures/helmrepo
@unittest.skipIf("helm" in os.getenv("UNFURL_TEST_SKIP", ""), "UNFURL_TEST_SKIP set")
class HelmTest(unittest.TestCase):
    def setUp(self):
        self.maxDiff = None
        path = os.path.join(
            os.path.dirname(__file__), "examples", "helm-simple-ensemble.yaml"
        )
        with open(path) as f:
            self.manifest = f.read()

        server_address = ("", 8010)
        directory = os.path.dirname(__file__)
        try:
            from http.server import HTTPServer, SimpleHTTPRequestHandler

            handler = partial(SimpleHTTPRequestHandler, directory=directory)
            self.httpd = HTTPServer(server_address, handler)
        except:  # address might still be in use
            self.httpd = None
            return

        t = threading.Thread(name="http_thread", target=self.httpd.serve_forever)
        t.daemon = True
        t.start()

    def tearDown(self):
        if self.httpd:
            self.httpd.socket.close()

    def test_deploy(self):
        # make sure this works
        f = urllib.request.urlopen("http://localhost:8010/fixtures/helmrepo/index.yaml")
        f.close()

        runner = Runner(YamlManifest(self.manifest))
        run1 = runner.run(JobOptions(verbose=3, startTime=1))
        assert not run1.unexpectedAbort, run1.unexpectedAbort.get_stack_trace()
        mysql_release = runner.manifest.rootResource.find_resource("mysql_release")
        query = ".::.requirements::[.name=host]::.target::name"
        res = mysql_release.query(query)
        assert res == "unfurl-helm-unittest"
        
        # runner.manifest.save_job(run1)
        # print(run1.out.getvalue())

        summary = run1.json_summary()
        # print(run1.json_summary(True))
        # print(run1._json_plan_summary(True))

        self.assertEqual(summary["job"], {
                    "id": "A01110000000",
                    "status": "ok",
                    "total": 3,
                    "ok": 3,
                    "error": 0,
                    "unknown": 0,
                    "skipped": 0,
                    "changed": 3,
                    })
        self.assertEqual([t for t in summary["tasks"] if t["status"]], [
                    {
                        "status": "ok",
                        "target": "stable_repo",
                        "operation": "configure",
                        "template": "stable_repo",
                        "type": "unfurl.nodes.HelmRepository",
                        "targetStatus": "ok",
                        "targetState": "configured",
                        "changed": True,
                        "configurator": "unfurl.configurators.shell.ShellConfigurator",
                        "priority": "required",
                        "reason": "add",
                    },
                    {
                        "status": "ok",
                        "target": "k8sNamespace",
                        "operation": "configure",
                        "template": "k8sNamespace",
                        "type": "unfurl.nodes.K8sNamespace",
                        "targetStatus": "ok",
                        "targetState": "configured",
                        "changed": True,
                        "configurator": "unfurl.configurators.k8s.ResourceConfigurator",
                        "priority": "required",
                        "reason": "add",
                    },
                    {
                        "status": "ok",
                        "target": "mysql_release",
                        "operation": "configure",
                        "template": "mysql_release",
                        "type": "unfurl.nodes.HelmRelease",
                        "targetStatus": "ok",
                        "targetState": "configured",
                        "changed": True,
                        "configurator": "unfurl.configurators.shell.ShellConfigurator",
                        "priority": "required",
                        "reason": "add",
                    },
                ])
        assert all(task.get("targetStatus") == "ok" for task in summary["tasks"]), summary[
            "tasks"
        ]
        # runner.manifest.dump()

    def test_undeploy(self):
        ###########################################
        #### WARNING test_undeploy() will not succeed if called individually because test_deploy
        #### installs the chart repo in a tox's tmp directly and will be deleted after the test run
        #### so test_undeploy will not find it
        ###########################################

        # note! if tests fail may need to run:
        #      helm uninstall mysql-test -n unfurl-helm-unittest
        #  and kubectl delete namespace unfurl-helm-unittest

        cli_runner = CliRunner()
        with cli_runner.isolated_filesystem():
            src_path = os.path.join(
                os.path.dirname(__file__), "examples", "helm-simple-ensemble.yaml"
            )
            path = init_project(cli_runner, src_path)
            # init_project creates home at "./unfurl_home"
            runner = Runner(
                YamlManifest(localEnv=LocalEnv(path, homePath="./unfurl_home"))
            )
            run = runner.run(JobOptions(workflow="check", startTime=2))
            assert not run.unexpectedAbort, run.unexpectedAbort.get_stack_trace()
            # print("check")
            # print(run._json_plan_summary(True))
            # print(runner.manifest.status_summary())
            # print(run.json_summary(True))
            summary = run.json_summary()
            tasks = summary.pop("tasks")
            external = summary["external_jobs"][0]
            # the helm tool is checked, and installed with asdf only when the
            # check didn't find the pinned version on the PATH (CI installs it)
            helm_tasks = [
                t for t in external["tasks"]
                if t["target"] == "__artifact__helm-artifacts--helm"
                or (t["target"] == "install" and t["type"] == "artifact.AsdfTool")
            ]
            helm_checks = [t for t in helm_tasks if t["operation"] == "check"]
            assert [t["status"] for t in helm_checks] == ["ok", "ok"], helm_tasks
            found = helm_checks[-1]["targetStatus"] == "ok"
            helm_installs = [t["status"] for t in helm_tasks if t["operation"] == "configure"]
            assert helm_installs == ([] if found else ["ok", "ok"]), helm_tasks
            external["tasks"] = [t for t in external["tasks"] if t not in helm_tasks]
            job = external.pop("job")
            assert job["status"] == "ok" and job["error"] == 0, job
            assert job["total"] == len(helm_tasks) + len(external["tasks"]), job
            self.assertEqual(summary, {
                    "external_jobs": [
                        {
                            "ensemble": summary["external_jobs"][0]["ensemble"],
                            "outputs": {},
                            "tasks": [
                                { 'changed': True,
                                  'configurator': 'unfurl.configurators.DelegateConfigurator',
                                  'operation': 'check',
                                  'priority': 'required',
                                  'reason': 'check',
                                  'status': 'ok',
                                  'target': '__artifact__configurator-artifacts--kubernetes.core',
                                  'targetState': 'started',
                                  'targetStatus': 'ok',
                                  'template': '__artifact__configurator-artifacts--kubernetes.core',
                                  'type': 'unfurl.nodes.ArtifactInstaller'},
                               {'changed': True,
                                'configurator': 'unfurl.configurators.shell.ShellConfigurator',
                                'operation': 'check',
                                'priority': 'required',
                                'reason': 'subtask: for check: Install.check',
                                'status': 'ok',
                                'target': 'install',
                                'targetState': 'started',
                                'targetStatus': 'ok',
                                'template': 'install',
                                'type': 'artifact.AnsibleCollection'}
                            ],
                        }
                    ],
                    "job": {
                        "id": "A01120000000",
                        "status": "ok",
                        "total": 3,
                        "ok": 3,
                        "error": 0,
                        "unknown": 0,
                        "skipped": 0,
                        "changed": 3,
                    },
                    "outputs": {}
            })
            self.assertEqual([t for t in tasks if t["status"]],
                [
                    {
                        "status": "ok",
                        "target": "stable_repo",
                        "operation": "check",
                        "template": "stable_repo",
                        "type": "unfurl.nodes.HelmRepository",
                        "targetStatus": "ok",
                        "targetState": "started",
                        "changed": True,
                        "configurator": "unfurl.configurators.shell.ShellConfigurator",
                        "priority": "required",
                        "reason": "check",
                    },
                    {
                        "status": "ok",
                        "target": "k8sNamespace",
                        "operation": "check",
                        "template": "k8sNamespace",
                        "type": "unfurl.nodes.K8sNamespace",
                        "targetStatus": "ok",
                        "targetState": "started",
                        "changed": True,
                        "configurator": "unfurl.configurators.k8s.ResourceConfigurator",
                        "priority": "required",
                        "reason": "check",
                    },
                    {
                        "status": "ok",
                        "target": "mysql_release",
                        "operation": "check",
                        "template": "mysql_release",
                        "type": "unfurl.nodes.HelmRelease",
                        "targetStatus": "ok",
                        "targetState": "started",
                        "changed": True,
                        "configurator": "unfurl.configurators.shell.ShellConfigurator",
                        "priority": "required",
                        "reason": "check",
                    },
                ], tasks)

            # reuse the same runner because the manifest's status has been updated
            run2 = runner.run(
                JobOptions(workflow="undeploy", startTime=3, destroyunmanaged=True)
            )
            assert not run2.unexpectedAbort, run2.unexpectedAbort.get_stack_trace()
            # print("undeploy")
            # print(runner.manifest.status_summary())
            # print(run2.json_summary(True))
            summary2 = run2.json_summary()

            # note: this test relies on stable_repo being place in the helm cache by test_deploy()
            # comment out the repository requirement to run this test standalone
            # assert all(
            #     task["targetStatus"] == "absent" for task in summary2["tasks"]
            # ), list(summary2["tasks"])
            self.assertEqual(
                {
                    "job": {
                        "id": "A01130000000",
                        "status": "ok",
                        "total": 3,
                        "ok": 3,
                        "error": 0,
                        "unknown": 0,
                        "skipped": 0,
                        "changed": 3,
                    },
                    "outputs": {},
                    "tasks": [
                        {
                            "status": "ok",
                            "target": "mysql_release",
                            "operation": "delete",
                            "template": "mysql_release",
                            "type": "unfurl.nodes.HelmRelease",
                            "targetStatus": "absent",
                            "targetState": "deleted",
                            "changed": True,
                            "configurator": "unfurl.configurators.shell.ShellConfigurator",
                            "priority": "required",
                            "reason": "undeploy",
                        },
                        {
                            "status": "ok",
                            "target": "stable_repo",
                            "operation": "delete",
                            "template": "stable_repo",
                            "type": "unfurl.nodes.HelmRepository",
                            "targetStatus": "absent",
                            "targetState": "deleted",
                            "changed": True,
                            "configurator": "unfurl.configurators.shell.ShellConfigurator",
                            "priority": "required",
                            "reason": "undeploy",
                        },
                        {
                            "status": "ok",
                            "target": "k8sNamespace",
                            "operation": "delete",
                            "template": "k8sNamespace",
                            "type": "unfurl.nodes.K8sNamespace",
                            "targetStatus": "absent",
                            "targetState": "deleted",
                            "changed": True,
                            "configurator": "unfurl.configurators.k8s.ResourceConfigurator",
                            "priority": "required",
                            "reason": "undeploy",
                        },
                    ],
                },
                summary2,
            )

def test_helm_env_exists():
    cli_runner = CliRunner()
    with cli_runner.isolated_filesystem():
        path = os.path.join(
            os.path.dirname(__file__), "examples", "helm-simple-ensemble.yaml"
        )
        shutil.copy(path, ".")
        runner = Runner(YamlManifest(path="helm-simple-ensemble.yaml"))
        runner.run(JobOptions(planOnly=True, skip_local_install=True))
        assert runner.rendered
        config_task = [req.task for req in runner.rendered[0]][-1]
        # check that the environment is set when forwarding operations with implementation "invoke" key
        assert "+HELM_KUBECONTEXT" in config_task.configSpec.environment


UPGRADE_ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: configurators/templates/helm.yaml
    topology_template:
      node_templates:
        ns:
          type: unfurl.nodes.K8sNamespace
          properties: {name: %s}
        release:
          type: unfurl.nodes.HelmRelease
          requirements: [{host: ns}]
          properties:
            chart: %s
            release_name: upgrade-test
            chart_values: %s
          interfaces:
            Standard:
              operations:
                configure:
                  inputs: {flags: %s}
"""


def write_chart(path: Path, version: str) -> Path:
    (path / "templates").mkdir(parents=True)
    (path / "Chart.yaml").write_text(f"apiVersion: v2\nname: demo\nversion: {version}\n")
    (path / "values.yaml").write_text(f"default: from-{version}\n")
    (path / "templates" / "configmap.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: upgrade-test}\n"
        "data: {{ .Values | toJson }}\n"
    )
    return path


@unittest.skipIf("helm" in os.getenv("UNFURL_TEST_SKIP", ""), "UNFURL_TEST_SKIP set")
@pytest.mark.parametrize("reset", [False, True])
def test_upgrade_uses_the_new_charts_defaults(tmp_path, monkeypatch, reset):
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.chdir(tmp_path)
    # its own, because the other test's can still be terminating
    namespace = f"unfurl-helm-upgrade-{'reset' if reset else 'reuse'}"
    ensemble = tmp_path / "ensemble.yaml"
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    old = write_chart(tmp_path / "v1", "1.0.0")
    new = write_chart(tmp_path / "v2", "2.0.0")

    def run(command: str) -> None:
        args = [command, "--approve", "--dirty=ok", "--jobexitcode=error", "ensemble.yaml"]
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 0, result.output

    def helm(*args: str) -> str:
        return subprocess.check_output(["helm", *args, "--namespace", namespace], text=True)

    try:
        ensemble.write_text(UPGRADE_ENSEMBLE % (namespace, old, "{kept: a, removed: b}", "{}"))
        run("deploy")
        # set outside of Unfurl, with the flag Unfurl used to pass
        helm("upgrade", "upgrade-test", str(old), "--reuse-values", "--set", "by_hand=c")

        flags = "{reset-values: null}" if reset else "{}"
        text = ensemble.read_text()
        for before, after in (
            (str(old), str(new)),
            ("{kept: a, removed: b}", "{kept: a2}"),
            ("{flags: {}}", "{flags: %s}" % flags),
        ):
            assert before in text
            text = text.replace(before, after)
        ensemble.write_text(text)
        run("deploy")
        values = json.loads(helm("get", "values", "upgrade-test", "--all", "-o", "json"))
        expected = dict(default="from-2.0.0", kept="a2")
        if not reset:
            expected.update(removed="b", by_hand="c")
        assert values == expected
    finally:
        run("undeploy")


FAKE_HELM = r"""#!/usr/bin/env python3
# Like real helm, every upgrade makes a new revision.
# The chart's default image and its Secret's value are read from chart.json beside this script.
import base64, json, os, sys

args = sys.argv[1:]
if args[:1] == ["version"]:
    print("v3.22.1+gfake")
    sys.exit(0)
here = os.path.dirname(os.path.abspath(__file__))
if args[0] != "upgrade":
    sys.exit(1)
chart = json.load(open(os.path.join(here, "chart.json")))
state_path = os.path.join(here, "revisions.json")
revisions = json.load(open(state_path)) if os.path.exists(state_path) else {}
name = args[2]
revision = revisions.get(name, 0) + 1
if "--dry-run" not in args:
    revisions[name] = revision
    json.dump(revisions, open(state_path, "w"))
values = open(args[args.index("--values") + 1]).read()
secret = chart["secret"]
encoded = base64.b64encode(secret.encode()).decode()
docs = [
    dict(
        apiVersion="v1",
        kind="Secret",
        metadata=dict(name=name, namespace="fake-ns"),
        data=dict(password=encoded),
        stringData=dict(password=secret),
    ),
    dict(
        apiVersion="v1",
        kind="ConfigMap",
        metadata=dict(name=name, namespace="fake-ns"),
        data=dict(values=values),
    ),
    dict(
        apiVersion="apps/v1",
        kind="Deployment",
        metadata=dict(name=name, namespace="fake-ns"),
        spec=dict(template=dict(spec=dict(containers=[dict(name="app", image=chart["image"])]))),
    ),
]
release = dict(
    name=name,
    version=revision,
    info=dict(status="deployed"),
    chart=dict(metadata=dict(name="demo", version="1.0.0")),
    manifest="".join("---\n" + json.dumps(doc) + "\n" for doc in docs),
)
print(json.dumps(release))
"""

FAKE_HELM_ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: configurators/templates/helm.yaml
    topology_template:
      node_templates:
        release:
          type: unfurl.nodes.HelmRelease
          properties:
            chart: fake/chart
            release_name: fake-release
            record_resources: %s
            chart_values: {tag: %s}
"""


@pytest.mark.parametrize("record_resources", [True, False])
def test_configure_is_changed_if_the_deployed_manifest_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_resources: bool
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    helm = bin_dir / "helm"
    helm.write_text(FAKE_HELM.replace("/usr/bin/env python3", sys.executable))
    helm.chmod(0o755)
    chart = bin_dir / "chart.json"
    secrets = ["first-plaintext-secret", "second-plaintext-secret"]

    def set_chart(image: str, secret: str) -> None:
        chart.write_text(json.dumps(dict(image=image, secret=secret)))

    set_chart("app:1", secrets[0])
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    # keep the project's asdf paths, which can hold a real helm, off PATH
    monkeypatch.setenv("ASDF_DATA_DIR", str(tmp_path / "asdf"))
    monkeypatch.setenv("HELM_KUBECONTEXT", "fake")
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    ensemble = tmp_path / "ensemble.yaml"
    ensemble.write_text(FAKE_HELM_ENSEMBLE % (record_resources, "a"))

    def deploy(*options: str) -> Tuple[EntityInstance, ChangeRecordRecord]:
        args = ["deploy", "--approve", "--dirty=ok", "--jobexitcode=error", "--skip-local-install"]
        result = CliRunner().invoke(cli, [*args, *options, "ensemble.yaml"])
        assert result.exit_code == 0, result.output
        manifest = YamlManifest(path=str(ensemble))
        release = manifest.rootResource.find_resource("release")
        assert release
        change = manifest.find_last_operation(release, "configure")
        assert change
        return release, change

    def rerun() -> Tuple[EntityInstance, ChangeRecordRecord]:
        return deploy("--force", "--instance=release")

    def assert_no_plaintext_secrets() -> None:
        for path in [ensemble, tmp_path / "jobs.tsv", *(tmp_path / "changes").iterdir()]:
            text = path.read_text()
            for secret in secrets:
                assert secret not in text, path
                assert base64.b64encode(secret.encode()).decode() not in text, path

    release, first = deploy()
    assert str(first.changed) == "True"
    assert_no_plaintext_secrets()

    ensemble.write_text(ensemble.read_text().replace("{tag: a}", "{tag: b}"))
    release, upgrade = deploy()
    assert upgrade.changeId != first.changeId
    assert release.last_config_change == upgrade.changeId
    assert str(upgrade.changed) == "True"
    digest = release.attributes["manifest_digest"]

    release, same = rerun()
    assert same.changeId != upgrade.changeId
    assert json.loads((bin_dir / "revisions.json").read_text())["fake-release"] == 3
    assert str(same.changed) == "False"
    assert release.attributes["manifest_digest"] == digest

    # Secrets' data isn't digested
    set_chart("app:1", secrets[1])
    release, same = rerun()
    assert str(same.changed) == "False"
    assert release.attributes["manifest_digest"] == digest

    # the chart's default changed, the user's values didn't
    set_chart("app:2", secrets[1])
    release, image = rerun()
    assert release.last_config_change == image.changeId
    assert str(image.changed) == "True"
    assert release.attributes["manifest_digest"] != digest

    assert_no_plaintext_secrets()
