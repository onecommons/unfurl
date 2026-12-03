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
