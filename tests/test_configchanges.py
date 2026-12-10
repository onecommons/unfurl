import unittest
import pytest
import logging
import os
import json
import re
import traceback
from click.testing import CliRunner
from unfurl.__main__ import cli, _latestJobs
from unfurl import configurator
from unfurl.configurator import Configurator, TaskView
from unfurl.job import JobOptions, Runner
from unfurl.plan import DeployPlan
from unfurl.result import get_digest
from unfurl.support import Status
from unfurl.yamlmanifest import YamlManifest
from .test_k8s_digest import make_vault
from .utils import init_project, run_job_cmd


version1 = """
  apiVersion: unfurl/v1alpha1
  kind: Ensemble
  spec:
    service_template:
      types:
        nodes.Test:
          derived_from: tosca.nodes.Root
          interfaces:
           Standard:
            operations:
              create:
                implementation: Template
                inputs:
                  done:
                    status: ok
      topology_template:
        node_templates:
          node2: 
            type: nodes.Test
          node1:
            type: tosca.nodes.Root
            properties:
              outputVar: unset
            interfaces:
             Standard:
              operations:
                create:
                  implementation: Template
                configure:
                  implementation: Template
                  inputs:
                    input1:
                      get_env: envvar1
                    done:
                      status: ok
                      result:
                        outputVar: "{{ inputs.input1 }}"
                    resultTemplate: |
                      - name: .self
                        attributes:
                          outputVar: "{{ outputVar }}"
  changes: [] # add so changes are saved here
"""


class SpecChangeConfigurator(Configurator):
    def run(self, task):
        assert self.can_run(task)
        # access the property through task.vars to test that accesses are also tracked that way
        prop = task.vars["SELF"]["testProperty"]
        yield task.done(True, outputs=dict(prop=prop))


class DiscoverConfigurator(Configurator):
    def run(self, task: TaskView):
        task.target.attributes["testProperty"] = "changed"
        return True

spec = """\
tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  test.nodes.TestPropertyChange:
    derived_from: tosca.nodes.SoftwareComponent
    properties:
      testProperty:
        type: string
        default: %s
    interfaces:
      Standard:
        operations:
          configure:
            implementation:
              className: SpecChange
      Install:
        operations:
          discover:
            implementation:
              className: Discover
"""

specChangeManifest = """\
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    imports:
      - file: spec.yaml
        repository: spec
    topology_template:
      node_templates:
        node1:
          type: test.nodes.TestPropertyChange
changes: [] # add so changes are saved here
"""

inputChangeManifest = """\
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    topology_template:
      inputs:
        test:
          type: string
          default: "default"
      outputs:
        test_output:
          value: {get_property: [node1, testProperty]}
      node_templates:
        node1:
          type: tosca.nodes.SoftwareComponent
          properties:
            testProperty: {get_input: test}
          interfaces:
            Standard:
              operations:
                configure:
                  implementation:
                    className: SpecChange

changes: [] # add so changes are saved here
"""

projectManifest = """\
apiVersion: unfurl/v1alpha1
kind: Project
+?include-local: local/unfurl.yaml
environments:
  defaults:
    inputs:
      test: %s
"""


class ConfigChangeTest(unittest.TestCase):
    def test_config_change(self):
        """
        Test changing a configuration causes it to be rerun.
        """
        runner = CliRunner()
        with runner.isolated_filesystem():
            # override home so to avoid interferring with other tests
            result = runner.invoke(cli, ["--home", "./unfurl_home", "init", "--mono"])

            # uncomment this to see output:
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            assert os.path.isdir("./unfurl_home"), "home project not created"
            assert os.path.isfile(
                "./unfurl_home/unfurl.yaml"
            ), "home unfurl.yaml not created"

            with open("ensemble/ensemble.yaml", "w") as f:
                f.write(version1)
            args = [
                #  "-vvv",
                "--home",
                "./unfurl_home",
                "deploy",
                "--starttime=1",
                "--dirty=ok",
                "--commit",
                "--jobexitcode",
                "degraded",
            ]
            envVars = dict(envvar1="1")
            result = runner.invoke(cli, args, env=envVars)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)
            # print("result.output", result.exit_code, result.output)
            changes = {":::node1": {"outputVar": "1"}}
            assert _latestJobs
            job = _latestJobs[-1]
            assert changes == job.manifest.manifest.config["changes"][2]["changes"]

            assert _latestJobs
            job = _latestJobs[-1]
            summary = job.json_summary()
            # print("deployed")
            # print(json.dumps(summary, indent=2))
            # print(job.out.getvalue())
            self.assertEqual(
                {
                    "id": "A01110000000",
                    "status": "ok",
                    "total": 3,
                    "ok": 3,
                    "error": 0,
                    "unknown": 0,
                    "skipped": 0,
                    "changed": 2,
                },
                summary["job"],
            )

            result = runner.invoke(cli, args, env=envVars)
            # print("result.output1", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)

            # Nothing changed so no jobs should run
            assert _latestJobs
            job = _latestJobs[-1]
            summary = job.json_summary()
            # print("no change")
            # print(json.dumps(summary, indent=2))
            # print(job.out.getvalue())
            # with open("ensemble/jobs.tsv") as f:
            #     print(f.read())
            self.assertEqual(
                {
                    "id": "A01110GC0000",
                    "status": "ok",
                    "total": 1,
                    "ok": 0,
                    "error": 0,
                    "unknown": 0,
                    "skipped": 1,
                    "changed": 0,
                },
                summary["job"],
            )

            # change the environment variable that an input depends on
            # this should trigger the configuration operation to be rerun

            envVars["envvar1"] = "2"
            result = runner.invoke(cli, args, env=envVars)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)
            # print("result.output2", result.exit_code, result.output)

            assert _latestJobs
            job = _latestJobs[-1]
            summary = job.json_summary()
            # print("reconfigure")
            # print(json.dumps(summary, indent=2))
            # print(job.out.getvalue())
            self.assertEqual(
                {
                    "id": "A01110GC0000",
                    "status": "ok",
                    "total": 1,
                    "ok": 1,
                    "error": 0,
                    "unknown": 0,
                    "skipped": 0,
                    "changed": 1,
                },
                summary["job"],
            )
            self.assertEqual("reconfigure", summary["tasks"][0]["reason"])
            changes2 = {":::node1": {"outputVar": "2"}}
            assert changes2 == job.manifest.manifest.config["changes"][-1]["changes"]

    def test_spec_change(self):
        """
        Test changing a node template causes it to be rerun.
        """
        runner = CliRunner()
        with runner.isolated_filesystem():
            result = runner.invoke(cli, ["--home", "./unfurl_home", "init", "--mono"])
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )

            with open("ensemble/ensemble.yaml", "w") as f:
                f.write(specChangeManifest)
            with open("spec.yaml", "w") as f:
                f.write(spec % "A")
            args = [
                #  "-vvv",
                "--home",
                "./unfurl_home",
                "deploy",
                "--starttime=1",
                "--jobexitcode",
                "degraded",
            ]
            result = runner.invoke(cli, args)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)
            # print("result.output 1", result.exit_code, result.output)
            # changes = {":::node1": {"outputVar": "1"}}
            assert _latestJobs
            job = _latestJobs[-1]
            changes = job.manifest.manifest.config["changes"][0]
            assert changes["outputs"]["prop"] == "A"
            assert changes["digestKeys"] == ":::node1::testProperty"
            assert changes["digestValue"] == "6dcd4ce23d88e2ee9568ba546c007c63d9131c1b"

            assert _latestJobs
            job = _latestJobs[-1]
            summary = job.json_summary()
            # print("deployed")
            # print(json.dumps(summary, indent=2))
            # print(job.out.getvalue())
            self.assertEqual(
                {
                    "id": "A01110000000",
                    "status": "ok",
                    "total": 1,
                    "ok": 1,
                    "error": 0,
                    "unknown": 0,
                    "skipped": 0,
                    "changed": 1,
                },
                summary["job"],
            )

            # update the property in the spec
            # this should trigger the configuration operation to be rerun
            with open("spec.yaml", "w") as f:
                f.write(spec % "B")

            result = runner.invoke(cli, args)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)
            # print("result.output 2", result.exit_code, result.output)

            assert _latestJobs
            job = _latestJobs[-1]
            summary = job.json_summary()
            # print("reconfigure")
            # print(json.dumps(summary, indent=2))
            # print(job.out.getvalue())
            self.assertEqual(
                {
                    "id": "A01110GC0000",
                    "status": "ok",
                    "total": 1,
                    "ok": 1,
                    "error": 0,
                    "unknown": 0,
                    "skipped": 0,
                    "changed": 0,
                },
                summary["job"],
            )
            self.assertEqual("reconfigure", summary["tasks"][0]["reason"])
            changes = job.manifest.manifest.config["changes"][1]
            assert changes["outputs"]["prop"] == "B"
            assert changes["digestKeys"] == ":::node1::testProperty"
            assert changes["digestValue"] == "ae4f281df5a5d0ff3cad6371f76d5c29b6d953ec"

            discover_args = [
                #  "-vvv",
                "--home",
                "./unfurl_home",
                "discover",
            ]
            result, job, summary = run_job_cmd(runner, discover_args, starttime=2)
            assert (
                job.manifest.manifest.config["changes"][2]["digestPut"]
                == ":::node1::testProperty"
            )
            assert job.manifest.rootResource.find_instance("node1").customized == 'A01120000001'
            # print("ddd", job.manifest.manifest.config["status"])

            # shouldn't run reconfigure because customized is set now
            result, job, summary = run_job_cmd(runner, args, starttime=3)
            assert job.manifest.rootResource.find_instance("node1").customized == 'A01120000001'
            summary = job.json_summary()
            assert summary["job"]["total"] == 0

            # use --change-detection=always to ignore "customized" setting
            result, job, summary = run_job_cmd(runner, args + ['--change-detection', 'always'], starttime=4)
            summary = job.json_summary()
            assert summary["job"]["total"] == 1
            assert "reconfigure" == summary["tasks"][0]["reason"]


def test_topology_input_change():
    "Test that changing the value of an input cause dependent tasks to be rerun"
    cli_runner = CliRunner()
    with cli_runner.isolated_filesystem():
        init_project(
            cli_runner,
            args=["init", "--mono"],
        )
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(inputChangeManifest)

        # check that 1 task ran and output == 'default'
        result, job, summary = run_job_cmd(cli_runner, starttime=1)

        last_op = DeployPlan.is_last_workflow_op(None, job.plan_requests[0].children[0])
        assert last_op == "configure"

        # print(job.json_summary(pretty=True))
        # in particular, check outputs and changed
        assert summary == {
          "job": {
            "id": "A01110000000",
            "status": "ok",
            "total": 1,
            "ok": 1,
            "error": 0,
            "unknown": 0,
            "skipped": 0,
            "changed": 1
          },
          "outputs": {
            "test_output": "default"
          },
          "tasks": [
            {
              "status": "ok",
              "target": "node1",
              "operation": "configure",
              "template": "node1",
              "type": "tosca.nodes.SoftwareComponent",
              "targetStatus": "ok",
              "targetState": "configured",
              "changed": True,
              "configurator": "tests.test_configchanges.SpecChangeConfigurator",
              "priority": "required",
              "reason": "add"
            }
          ]
        }        

        # no changes, nothing to do
        result, job, summary = run_job_cmd(cli_runner, starttime=2)
        assert summary["job"]["skipped"] == 1
        assert summary["job"]["total"] == 1
        assert summary["outputs"]["test_output"] == "default"

        # add input and run again
        input_value = "set_in_project"
        with open("unfurl.yaml", "w") as f:
            f.write(projectManifest % input_value)
        result, job, summary = run_job_cmd(cli_runner, starttime=3)
        assert summary["job"]["total"] == 1
        assert summary["outputs"]["test_output"] == input_value

        # change input and run again
        input_value = "set_in_project2"
        with open("unfurl.yaml", "w") as f:
            f.write(projectManifest % input_value)
        result, job, summary = run_job_cmd(cli_runner, starttime=4)
        assert summary["job"]["total"] == 1
        assert summary["outputs"]["test_output"] == input_value

        # no changes, nothing to do
        result, job, summary = run_job_cmd(cli_runner, starttime=5)
        assert summary["job"]["skipped"] == 1
        assert summary["job"]["total"] == 1
        assert summary["outputs"]["test_output"] == input_value


class ReadsValuesFirstConfigurator(Configurator):
    def run(self, task):
        assert task.inputs["values"]
        assert task.inputs["flag"]
        yield task.done(True, False)


TEMPLATE_ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      Provider:
        derived_from: tosca:Root
        properties:
          settings: {type: map}
      Release:
        derived_from: tosca:Root
        interfaces:
          Standard:
            operations:
              configure:
                implementation: ReadsValuesFirst
                inputs:
                  # not sensitive, but evaluates the key
                  flag: {eval: {if: "::provider::settings::key", then: {q: "yes"}, else: {q: "no"}}}
                  values: {eval: {template: "{% set s = '::provider::settings' | eval %}project: {{ s.project }}"}}
    topology_template:
      node_templates:
        provider:
          type: Provider
          properties:
            settings:
              project: {get_env: TEST_PROJECT}
              key: {eval: {sensitive: {get_env: TEST_KEY}}}
        release: {type: Release}
"""


def test_a_value_that_is_only_sensitive_when_checked(monkeypatch, caplog):
    """The task evaluates the template before the key, and the check evaluates the key first."""

    def deploy(ensemble):
        job = Runner(YamlManifest(ensemble)).run(JobOptions())
        assert not job.unexpectedAbort, job.unexpectedAbort
        assert job.status == Status.ok, job.summary()
        return job.out.getvalue(), [t.target.name for t in job.workDone.values() if t.result]

    monkeypatch.setenv("TEST_PROJECT", "one")
    monkeypatch.setenv("TEST_KEY", "made-up-secret")
    saved, ran = deploy(TEMPLATE_ENSEMBLE)
    assert ran == ["release"]
    assert "digestKeys: flag,values" in saved
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        assert deploy(saved)[1] == []
    # its text was digested when the task ran, so the record already has this digest
    assert get_digest("project: one") not in caplog.text

    monkeypatch.setenv("TEST_PROJECT", "two")
    with caplog.at_level(logging.DEBUG):
        assert deploy(saved)[1] == ["release"]
    assert "made-up-secret" not in caplog.text


PROJECTED_ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    node_types:
      Zone:
        derived_from: tosca:Root
        properties:
          provider:
            type: map
            metadata: {sensitive: true}
      Prov:
        derived_from: tosca:Root
        properties:
          stanza: {type: map}
      Release:
        derived_from: tosca:Root
        interfaces:
          Standard:
            operations:
              configure:
                implementation: Template
                inputs:
                  run: "{{ '::prov::stanza' | eval | to_json }}"
    topology_template:
      node_templates:
        zone:
          type: Zone
          properties:
            provider: {project: {get_env: TEST_PROJECT}, credentials_file: /made/up.json}
        prov:
          type: Prov
          properties:
            stanza:
              project: {eval: "::zone::provider::project"}
              name: {get_env: TEST_NAME}
        release: {type: Release}
"""
PASSWORD = "made-up-password"


def deploy_projected(ensemble, password=PASSWORD):
    job = Runner(YamlManifest(ensemble, vault=make_vault(password))).run(JobOptions())
    assert not job.unexpectedAbort, job.unexpectedAbort
    assert job.status == Status.ok, job.summary()
    return job.out.getvalue(), [t.target.name for t in job.workDone.values() if t.result]


def test_a_partly_sensitive_map_is_compared_redacted(monkeypatch):
    """A map holding a key read from a sensitive map is digested with that key redacted."""
    monkeypatch.setenv("TEST_PROJECT", "one")
    monkeypatch.setenv("TEST_NAME", "first")
    saved, ran = deploy_projected(PROJECTED_ENSEMBLE)
    assert ran == ["release"]
    assert "digestKeys: run,:::prov::stanza" in saved
    # still named as not compared: its secret isn't
    assert "digestSecretKeys: run,:::prov::stanza,:::zone::provider" in saved
    assert deploy_projected(saved)[1] == []

    # a rotated secret isn't a change to the task's configuration
    monkeypatch.setenv("TEST_PROJECT", "two")
    assert deploy_projected(saved)[1] == []

    monkeypatch.setenv("TEST_NAME", "second")
    assert deploy_projected(saved)[1] == ["release"]


def test_without_a_vault_password_a_partly_sensitive_map_is_left_out(monkeypatch):
    monkeypatch.setenv("TEST_PROJECT", "one")
    monkeypatch.setenv("TEST_NAME", "first")
    saved, ran = deploy_projected(PROJECTED_ENSEMBLE, None)
    assert "digestKeys: ''" in saved
    assert "digestSecretKeys: run,:::prov::stanza,:::zone::provider" in saved


def test_a_record_that_left_out_a_partly_sensitive_map(monkeypatch):
    """Records saved before partly sensitive maps were compared don't rerun the task."""
    monkeypatch.setenv("TEST_PROJECT", "one")
    monkeypatch.setenv("TEST_NAME", "first")
    with monkeypatch.context() as m:
        m.setattr(configurator, "redact_partly_sensitive", lambda value: None)
        saved, ran = deploy_projected(PROJECTED_ENSEMBLE)
    assert "digestKeys: run\n" in saved
    assert deploy_projected(saved)[1] == []


@pytest.mark.parametrize("password", [PASSWORD, None])
def test_a_record_saved_before_a_projected_key_was_sensitive(monkeypatch, password):
    """A key read from a sensitive map is now sensitive; a map holding it was digested in plain text."""
    monkeypatch.setenv("TEST_PROJECT", "one")
    monkeypatch.setenv("TEST_NAME", "first")
    saved, ran = deploy_projected(PROJECTED_ENSEMBLE, password)
    assert ran == ["release"]
    plain = get_digest({"project": "one", "name": "first"})
    old = "\n".join(
        line
        for line in saved.splitlines()
        if not line.lstrip().startswith(("digestKeys:", "digestValue:", "digestParts:", "digestSecretKeys:"))
    ).replace(
        "  digestPut:",
        f"  digestKeys: :::prov::stanza\n  digestValue: {plain}\n"
        "  digestSecretKeys: run,:::zone::provider\n  digestPut:",
    )
    assert f"digestValue: {plain}" in old
    assert deploy_projected(old, password)[1] == []

    monkeypatch.setenv("TEST_PROJECT", "two")
    assert deploy_projected(old, password)[1] == ["release"]


def test_a_template_that_renders_a_partly_sensitive_map(monkeypatch):
    """Its result is sensitive as a whole, so it's compared by its source."""
    monkeypatch.setenv("TEST_PROJECT", "one")
    monkeypatch.setenv("TEST_NAME", "first")
    ensemble = PROJECTED_ENSEMBLE.replace(" | to_json }}", " }}")
    saved, ran = deploy_projected(ensemble)
    assert ran == ["release"]
    assert "run: !vault-json" in saved
    assert "digestKeys: run" in saved
    assert deploy_projected(saved)[1] == []


TWO_PROJECTED_ENSEMBLE = PROJECTED_ENSEMBLE.replace(
    "run: \"{{ '::prov::stanza' | eval | to_json }}\"",
    "run: \"{{ '::prov::stanza' | eval | to_json }}{{ '::prov2::stanza' | eval | to_json }}\"",
).replace(
    "        release: {type: Release}",
    """        prov2:
          type: Prov
          properties:
            stanza:
              project: {eval: "::zone::provider::project"}
              name: {get_env: TEST_NAME2}
        release: {type: Release}""",
)


def _rewrite_digests(saved: str, replace: dict) -> str:
    """Replace some keys' digests in the last change record, as an older version saved them."""
    keys = re.search(r"^  digestKeys: (.*)$", saved, re.M).group(1).split(",")
    values_line = re.search(r"^    values: (.*)$", saved, re.M)
    values = values_line.group(1).split(",")
    for key, digest in replace.items():
        values[keys.index(key)] = digest
    saved = saved.replace(values_line.group(0), "    values: " + ",".join(values))
    saved = re.sub(
        r"^  digestValue: .*$", f"  digestValue: {get_digest(values)}", saved, flags=re.M
    )
    parts = ",".join(configurator._short_digest(d) for d in values)
    return re.sub(r"^  digestParts: .*$", f"  digestParts: {parts}", saved, flags=re.M)


def _ran_and_changed(ensemble):
    job = Runner(YamlManifest(ensemble, vault=make_vault(PASSWORD))).run(JobOptions())
    assert job.status == Status.ok, job.summary()
    return {
        t.target.name: getattr(t, "_changed_keys", None)
        for t in job.workDone.values()
        if t.result
    }


def test_a_record_with_keys_saved_by_different_versions(monkeypatch):
    """One key was digested in plain text, before its value was sensitive; another redacted."""
    monkeypatch.setenv("TEST_PROJECT", "one")
    monkeypatch.setenv("TEST_NAME", "first")
    monkeypatch.setenv("TEST_NAME2", "other")
    saved, ran = deploy_projected(TWO_PROJECTED_ENSEMBLE)
    assert "digestKeys: run,:::prov::stanza,:::prov2::stanza" in saved
    plain = get_digest({"project": "one", "name": "first"})
    old = _rewrite_digests(saved, {":::prov::stanza": plain})
    assert old != saved
    assert _ran_and_changed(old) == {}

    monkeypatch.setenv("TEST_NAME2", "changed")
    assert _ran_and_changed(old) == {"release": [":::prov2::stanza"]}


def test_a_record_whose_parts_match_but_its_digest_doesnt(monkeypatch):
    """The parts are short, so a match on each part is confirmed with the full digest."""
    monkeypatch.setenv("TEST_PROJECT", "one")
    monkeypatch.setenv("TEST_NAME", "first")
    monkeypatch.setenv("TEST_NAME2", "other")
    saved, ran = deploy_projected(TWO_PROJECTED_ENSEMBLE)
    plain = get_digest({"project": "one", "name": "first"})
    old = _rewrite_digests(saved, {":::prov::stanza": plain})
    old = re.sub(r"^  digestValue: .*$", f"  digestValue: {get_digest('x')}", old, flags=re.M)
    assert _ran_and_changed(old) == {"release": []}
